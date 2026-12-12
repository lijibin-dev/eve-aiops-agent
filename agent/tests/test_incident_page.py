import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiops_agent.incidents import store
from aiops_agent.monitoring import router as monitor_router
from preview_incidents import preview_app


class IncidentPageTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "AIOPS_INCIDENT_DB": str(tmp / "incidents.db"), "AIOPS_CONFIG_HISTORY_PATH": str(tmp / "history"),
            "AIOPS_INCIDENT_TOKEN": "lab-replay",
            "AIOPS_INCIDENT_OPERATOR_TOKENS": '{"operator-a":"review-a","operator-b":"review-b"}',
        }))
        self.client = TestClient(preview_app())
        self.headers = {"Authorization": "Bearer lab-replay"}

    def test_shell_and_assets_public_data_protected(self):
        shell = self.client.get("/incidents")
        self.assertEqual(shell.status_code, 200)
        self.assertIn("no-store", shell.headers["cache-control"])
        for path in ("/incidents/ui.js", "/incidents/ui.css"):
            self.assertEqual(self.client.get(path).status_code, 200)
        for secret in ("lab-replay", "192.0.2.1", "lab-leaf-a"):
            self.assertNotIn(secret, shell.text)
        self.assertEqual(self.client.get("/api/incidents/leaf-102").status_code, 401)

    def test_replay_detail_and_vrf_exclusion(self):
        rows = self.client.get("/api/incidents", headers=self.headers).json()
        self.assertEqual({r["vrf"] for r in rows}, {"BLUE", "RED"})
        for r in rows:
            detail = self.client.get("/api/incidents/" + r["id"], headers=self.headers).json()
            self.assertEqual(detail["device_name"], "lab-leaf-a")
            diff, = detail["config"]["changes"]
            self.assertIn("-  description uplink to spine", diff["public_diff"])
            self.assertIn("+  description uplink to lab-spine-a", diff["public_diff"])
            ctx = detail["mapping_context"]
            self.assertTrue(ctx["revision_at"])
            if r["vrf"] == "BLUE":
                self.assertEqual(ctx["reason"], "supported")
                self.assertEqual(detail["remote_port"], "Ethernet5")
                self.assertEqual(len(detail["corroborating_logs"]), 1)
            else:
                self.assertEqual(ctx["reason"], "other_vrf_only")
                route, = ctx["other_routes"]
                self.assertEqual((route["vrf"], route["prefix"]), ("BLUE", "192.0.2.0/31"))
                self.assertIsNone(detail["topology"])
                self.assertIsNone(detail["remote_port"])
                self.assertEqual(detail["corroborating_logs"], [])

    def test_analysis_requires_current_evidence_when_requested(self):
        url = "/api/incidents/leaf-102"
        detail = self.client.get(url, headers=self.headers).json()
        with patch("aiops_agent.incidents.model.analyze", return_value={"status": "not_configured"}) as run:
            res = self.client.post(url + "/analyses?evidence_revision=old", headers=self.headers)
            self.assertEqual(res.status_code, 409)
            run.assert_not_called()
            res = self.client.post(url + "/analyses", headers=self.headers,
                                   params={"evidence_revision": detail["evidence_revision"]})
            self.assertEqual(res.status_code, 200)
            run.assert_called_once()

    def test_immutable_analysis_and_named_feedback(self):
        url = "/api/incidents/leaf-102"
        history = url + "/analyses"
        advice = {"status": "ready", "job_id": "job-blue", "model_id": "stub",
                  "next_checks": [{"text": "检查对端。", "evidence_ids": ["spine-201"]}]}
        with patch("aiops_agent.incidents.model.analyze", return_value=advice):
            self.assertEqual(self.client.post(history, headers=self.headers).json(), advice)

        self.assertEqual(self.client.get(history, headers=self.headers).json()[0]["job_id"], "job-blue")
        saved_url = history + "/job-blue"
        archived = self.client.get(saved_url, headers=self.headers).json()
        original = archived["evidence"]
        self.assertEqual(original["remote_port"], "Ethernet5")
        self.assertNotIn("before", original["config"]["changes"][0])
        self.assertIn("+  description uplink to lab-spine-a", original["config"]["changes"][0]["public_diff"])

        with store.database() as db:
            db.execute("DELETE FROM events WHERE id='spine-201'")
        latest = self.client.get(url, headers=self.headers).json()
        self.assertNotEqual(latest["evidence_revision"], original["evidence_revision"])
        self.assertEqual(self.client.get(saved_url, headers=self.headers).json()["evidence"], original)

        feedback = {"job_id": "job-blue", "verdict": "helpful", "reason": "端口证据可复核。"}
        review_a = {"Authorization": "Bearer review-a"}
        submit = url + "/feedback"
        self.assertEqual(self.client.post(submit, headers=self.headers, json=feedback).status_code, 403)
        self.assertEqual(self.client.post(submit, headers=review_a, json={**feedback, "reviewer": "forged"}).status_code, 422)
        self.assertEqual(self.client.post(submit, headers=review_a, json={**feedback, "reason": " "}).status_code, 422)
        self.assertEqual(self.client.post("/api/incidents/red-leaf-102/feedback", headers=review_a, json=feedback).status_code, 404)
        recorded = self.client.post(submit, headers=review_a, json=feedback).json()
        self.assertEqual(recorded["reviewer"], "operator-a")
        self.assertEqual(self.client.post(submit, headers=review_a, json=feedback).json(), recorded)
        self.assertEqual(self.client.post(submit, headers=review_a, json={**feedback, "verdict": "not_helpful"}).status_code, 409)
        review_b = {"Authorization": "Bearer review-b"}
        self.assertEqual(self.client.post(submit, headers=review_b, json=feedback).json()["reviewer"], "operator-b")

        # Restart the app using the same database, with the model disabled.
        with patch.dict(os.environ, {"AIOPS_QWEN_BASE_URL": "", "AIOPS_QWEN_MODEL": ""}):
            restarted = TestClient(preview_app())
            reopened = restarted.get(saved_url, headers=review_a).json()
        self.assertEqual(len(reopened["feedback"]), 2)
        self.assertEqual(reopened["evidence"], original)
        self.assertEqual(reopened["advice"], advice)
        self.assertEqual(restarted.get(saved_url).status_code, 401)

        # Current inventory rights also apply to past evidence.
        with store.database() as db:
            db.execute("UPDATE analyses SET remote_id='out-of-scope' WHERE job_id='job-blue'")
        self.assertEqual(restarted.get(history, headers=review_a).json(), [])
        self.assertEqual(restarted.get(saved_url, headers=review_a).status_code, 404)
        self.assertEqual(restarted.post(submit, headers=review_a, json=feedback).status_code, 404)

    def test_monitor_links_follow_feature_switch(self):
        for enabled in (False, True):
            app = FastAPI()
            app.include_router(monitor_router(None, None, incidents_enabled=enabled))
            page = TestClient(app).get("/monitor").text
            self.assertEqual(page.count('href="/incidents"'), 2 if enabled else 0)
