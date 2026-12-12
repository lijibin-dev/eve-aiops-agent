import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiops_agent.monitoring import router as monitor_router
from preview_incidents import preview_app


class IncidentPageTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "AIOPS_INCIDENT_DB": str(tmp / "incidents.db"), "AIOPS_CONFIG_HISTORY_PATH": str(tmp / "history"),
            "AIOPS_INCIDENT_TOKEN": "lab-replay",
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

    def test_monitor_links_follow_feature_switch(self):
        for enabled in (False, True):
            app = FastAPI()
            app.include_router(monitor_router(None, None, incidents_enabled=enabled))
            page = TestClient(app).get("/monitor").text
            self.assertEqual(page.count('href="/incidents"'), 2 if enabled else 0)
