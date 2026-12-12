"""Exercise production ingestion, historical selection, config store and HTTP routes."""
from copy import deepcopy
from io import BytesIO
import json
import os
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiops_agent import config_history
from aiops_agent.incidents import model, store, worker
from aiops_agent.incidents.api import router
from aiops_agent.incidents.detail import removed_peer_binding
from replay_eos_uplink import FIXTURE, load_inputs, replay

GOLD = json.loads((FIXTURE / "expected.json").read_text())


def seed(name, received_at=None):
    case, frames = load_inputs(name)
    bundle = replay(name)
    leaf = SimpleNamespace(**case["devices"][0], platform="arista_eos")
    for item in case["config_observations"]:
        raw = (FIXTURE / item["file"]).read_text()
        with patch.object(config_history.time, "time", return_value=datetime.fromisoformat(item["observed_at"]).timestamp()):
            config_history.record_backup(leaf, raw, exercise_id=case["case_id"])
    topo = bundle["topology"]
    # Pre-fault inventory can identify logs even when the LLDP/RIB run is late.
    store.archive(SimpleNamespace(**{**topo, "observed_at": "2026-12-11T09:39:00Z", "routes": [], "links": []}))
    store.archive(SimpleNamespace(**topo))
    if received_at:
        store.archive(SimpleNamespace(**{**topo, "observed_at": received_at, "routes": [], "links": []}))
    return case, frames


def service(case):
    app = FastAPI()
    devices = [SimpleNamespace(**d) for d in case["devices"]]
    app.include_router(router(lambda: devices))
    return TestClient(app, headers={"Authorization": "Bearer synthetic-test"})


def loki_rows(frames):
    records = []
    for f in frames:
        _, stamp, hostname, _, _, _, _, message = f["frame"].split(" ", 7)
        records.append({**f, "device_time": stamp, "hostname": hostname, "message": message})
    return records


def sampling_check(report, mode):
    refs = [report["config"][side]["fingerprint"] for side in ("before", "after")]
    if mode == "json_schema":
        refs = [f"E{report['evidence_ids'].index(ref) + 1}" for ref in refs]
    return {"text": "两份快照仅接口描述不同，两次采样之间的配置变更仍待查，请核对配置审计记录。",
            "evidence_ids": refs}


class PipelineTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {
            "AIOPS_CONFIG_HISTORY_PATH": tmp + "/history", "AIOPS_INCIDENT_DB": tmp + "/events.sqlite3",
            "AIOPS_INCIDENT_TOKEN": "synthetic-test", "AIOPS_QWEN_BASE_URL": "", "AIOPS_QWEN_MODEL": "",
            "AIOPS_SYSLOG_RELAYS": "",
        }))
        store.initialize()

    def run_case(self, name):
        case, frames = seed(name)
        rows = loki_rows(frames)
        now = int(datetime.fromisoformat("2026-12-11T09:43:00Z").timestamp()) * worker.NANO

        def read(start, end, limit):
            return [r for r in rows if start <= int(datetime.fromisoformat(r["received_at"]).timestamp() * worker.NANO) <= end][:limit]
        for _ in range(7):
            worker.poll(read, now)
        client = service(case)
        with patch.dict(os.environ, {"AIOPS_CLOCK_ERROR_MS": str(case["clock_error_ms"])}):
            response = client.get("/api/incidents/leaf-102")
        self.assertEqual(response.status_code, 200, response.text)
        report = response.json()
        self.assertEqual([report[k] for k in ("mapping", "order", "recovery", "config_review")],
                         GOLD["variants"][name])
        self.assertEqual(report["primary_timeline"], GOLD["primary_timeline"][:3 if name == "missing_bgp_up" else 4])
        self.assertEqual(len(client.get("/api/incidents").json()), 1)
        self.assertEqual(report["config"]["observations"][0]["observed_at"],
                         datetime.fromisoformat(case["config_observations"][0]["observed_at"]).timestamp())
        if report["mapping"] == "supported":
            self.assertEqual(report["remote_port"], "Ethernet5")
            self.assertEqual([r["id"] for r in report["corroborating_logs"]], ["spine-201"])
        else:
            self.assertFalse(report["mapping_evidence_ids"])
        self.assertEqual(client.post("/api/incidents/leaf-102/analyses").json(), {"status": "not_configured"})
        return client

    def test_baseline_and_access(self):
        client = self.run_case("baseline")
        self.assertEqual(client.get("/api/incidents", headers={"Authorization": ""}).status_code, 401)
        self.assertEqual(client.get("/api/incidents/spine-201").status_code, 404)

    def test_wrong_vrf(self):
        self.run_case("wrong_vrf")

    def test_cross_vrf_causal_verdict_is_checked_before_publication(self):
        client = self.run_case("wrong_vrf")
        path = "/api/incidents/leaf-102/analyses"
        report = client.get("/api/incidents/leaf-102").json()
        route = report["mapping_context"]["other_routes"][0]["id"]
        original = "VRF RED 邻居可能经由其他端口连接，接口中断导致 BGP 中断仅为时间巧合。"
        for mode in ("json_schema", "prompt"):
            with self.subTest(mode=mode), patch.dict(os.environ, {
                "AIOPS_QWEN_BASE_URL": "http://localhost/v1", "AIOPS_QWEN_MODEL": "stub",
                "AIOPS_QWEN_OUTPUT_MODE": mode,
            }):
                ref = f"E{report['evidence_ids'].index(route) + 1}" if mode == "json_schema" else route
                def reply(conclusion, check="请查 RED 路由表。", evidence_id=ref):
                    def cite(text):
                        return {"text": text, "evidence_ids": [ref]}
                    advice = {"facts": [cite("同期存在 BLUE 路由。")],
                              "hypotheses": [{"text": conclusion, "evidence_ids": [evidence_id]}],
                              "counterevidence": [], "missing_evidence": ["RED 实际出接口。"],
                              "next_checks": [cite(check), sampling_check(report, mode)]}
                    return {"choices": [{"message": {"content": json.dumps(advice)}}]}
                valid = model.CROSS_VRF_ASSESSMENT
                history = client.get(path).json()
                bad_ref = next(r for r in report["evidence_ids"] if r != route)
                if mode == "json_schema":
                    bad_ref = f"E{report['evidence_ids'].index(bad_ref) + 1}"
                for invalid in (reply(original), reply(valid, "核查接口，两者没有因果关系。"),
                                reply(valid, "Ethernet1 中断导致 RED 的 BGP 会话断开。"),
                                reply("Ethernet1 导致 BGP 中断，但因果关系待查。"),
                                reply(valid, evidence_id=bad_ref)):
                    with patch.object(model, "complete", return_value=invalid) as infer:
                        self.assertEqual(client.post(path).status_code, 502)
                        self.assertEqual(infer.call_count, 2)
                    self.assertEqual(client.get(path).json(), history)
                with patch.object(model, "complete", side_effect=[reply(original), reply(valid)]) as infer:
                    corrected = client.post(path)
                self.assertEqual(corrected.status_code, 200)
                self.assertEqual(infer.call_count, 2)
                self.assertEqual(corrected.json()["hypotheses"][0], {"text": valid, "evidence_ids": [route]})
                self.assertEqual(len(client.get(path).json()), len(history) + 1)

    def test_description_only_checks_are_cited_and_do_not_rule_out_intervening_changes(self):
        client = self.run_case("baseline")
        url = "/api/incidents/leaf-102/analyses"
        report = client.get("/api/incidents/leaf-102").json()
        for mode in ("json_schema", "prompt"):
            with self.subTest(mode=mode), patch.dict(os.environ, {
                "AIOPS_QWEN_BASE_URL": "http://localhost/v1", "AIOPS_QWEN_MODEL": "stub",
                "AIOPS_QWEN_OUTPUT_MODE": mode,
            }):
                check = sampling_check(report, mode)
                def reply(text, check_item, hypothesis=None):
                    cite = {"text": text, "evidence_ids": check["evidence_ids"]}
                    advice = {"facts": [cite], "next_checks": [check_item],
                              "hypotheses": [{**cite, "text": hypothesis}] if hypothesis else [],
                              "counterevidence": [cite], "missing_evidence": []}
                    return {"choices": [{"message": {"content": json.dumps(advice)}}]}
                good = "两次采样点可见的差异仅在接口描述。"
                initial = client.get(url).json()
                for bad in (reply("配置采样仅显示接口描述变更，无功能性配置改动。", check),
                            reply("故障窗口内未发生配置变更。", check),
                            reply(good, check, "光模块损坏导致 BGP 中断。"),
                            reply(good, {**check, "text": "核对接口错误计数。"}),
                            reply(good, {**check, "evidence_ids": check["evidence_ids"][:1]})):
                    with patch.object(model, "complete", return_value=bad) as infer:
                        self.assertEqual(client.post(url).status_code, 502)
                        self.assertEqual(infer.call_count, 2)
                    self.assertEqual(client.get(url).json(), initial)
                with patch.object(model, "complete", side_effect=[bad, reply(good, check)]):
                    result = client.post(url)
                self.assertEqual(result.status_code, 200)
                self.assertEqual(set(result.json()["next_checks"][0]["evidence_ids"]),
                                 {report["config"][side]["fingerprint"] for side in ("before", "after")})

    def test_future_snapshot(self):
        self.run_case("future_snapshot")

    def test_competing_config(self):
        client = self.run_case("peer_removed")
        url = "/api/incidents/leaf-102"
        report = client.get(url).json()
        cfg = report["config"]
        change, = cfg["changes"]
        self.assertIn("-    neighbor 192.0.2.1 remote-as 65101", change["public_diff"])
        self.assertFalse(removed_peer_binding(cfg, "RED", report["neighbor"]))
        self.assertFalse(removed_peer_binding(cfg, "BLUE", "192.0.2.2"))
        modified = deepcopy(cfg)
        modified["changes"][0]["after"].append({**change["before"][-1], "command": "neighbor 192.0.2.1 remote-as 65200"})
        self.assertFalse(removed_peer_binding(modified, "BLUE", report["neighbor"]))
        refs = [cfg[side]["fingerprint"] for side in ("before", "after")]
        for mode in ("prompt", "json_schema"):
            with self.subTest(mode=mode), patch.dict(os.environ, {
                "AIOPS_QWEN_BASE_URL": "http://localhost/v1", "AIOPS_QWEN_MODEL": "stub",
                "AIOPS_QWEN_OUTPUT_MODE": mode,
            }):
                labels = [f"E{report['evidence_ids'].index(ref) + 1}" for ref in refs] if mode == "json_schema" else refs
                finding = {"text": cfg["peer_assessment"], "evidence_ids": labels}
                check = {"text": "核对配置提交记录和接口日志。", "evidence_ids": labels}
                good = {"facts": [finding], "counterevidence": [finding], "hypotheses": [],
                        "missing_evidence": [], "next_checks": [check]}
                invalid = [
                    {**good, "counterevidence": []},
                    {**good, "counterevidence": [{**finding, "evidence_ids": labels[:1]}]},
                    {**good, "hypotheses": [{**check, "text": "配置删除导致 BGP 中断。"}]},
                    {**good, "hypotheses": [{**check, "text": "光模块已经损坏。"}]},
                    {**good, "next_checks": [{**check, "text": "检查接口。"}]},
                ]
                history = client.get(url + "/analyses").json()
                for sample in invalid:
                    with patch.object(model, "complete", return_value={"choices": [{"message": {"content": json.dumps(sample)}}]}):
                        self.assertEqual(client.post(url + "/analyses").status_code, 502)
                self.assertEqual(client.get(url + "/analyses").json(), history)
                with patch.object(model, "complete", return_value={"choices": [{"message": {"content": json.dumps(good)}}]}):
                    result = client.post(url + "/analyses").json()
                self.assertEqual(result["counterevidence"][0]["evidence_ids"], refs)

    def test_clock_overlap(self):
        self.run_case("clock_overlap")

    def test_partial_recovery(self):
        self.run_case("missing_bgp_up")

    def test_retry(self):
        self.run_case("reordered_retry")

    def test_untrusted_sender_and_unchanged_checkpoint_on_failure(self):
        case, frames = seed("baseline")
        row = {**loki_rows(frames)[0], "sender": "203.0.113.30"}
        with store.database() as db:
            self.assertEqual(worker.insert(db, row, case["devices"], set()), "unbound")
        with self.assertRaises(TimeoutError):
            worker.poll(lambda *args: (_ for _ in ()).throw(TimeoutError()))
        with store.database() as db:
            self.assertIsNone(db.execute("SELECT value FROM worker_state").fetchone())

    def test_model_adapter_and_rejected_evidence(self):
        client = self.run_case("baseline")
        report = client.get("/api/incidents/leaf-102").json()
        item = {"text": "核对该接口的同期日志。", "evidence_ids": ["leaf-101"]}
        advice = {"facts": [item], "next_checks": [item, sampling_check(report, "prompt")], "hypotheses": [],
                  "counterevidence": [], "missing_evidence": []}
        def reply():
            return BytesIO(json.dumps({"model": "stub", "choices": [{"message": {
                "content": json.dumps(advice)}}]}).encode())
        with patch.dict(os.environ, {"AIOPS_QWEN_BASE_URL": "http://localhost:9999/v1",
                                     "AIOPS_QWEN_MODEL": "stub", "AIOPS_QWEN_OUTPUT_MODE": "prompt"}), patch.object(model, "build_opener") as opener:
            opener.return_value.open.return_value = reply()
            self.assertEqual(model.analyze(report)["model_id"], "stub")
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, "http://localhost:9999/v1/chat/completions")
            self.assertEqual(json.loads(request.data)["model"], "stub")
            self.assertNotIn("response_format", json.loads(request.data))
            with patch.dict(os.environ, {"AIOPS_QWEN_OUTPUT_MODE": "json_schema"}):
                advice["next_checks"][1] = sampling_check(report, "json_schema")
                item["evidence_ids"] = ["E1"]
                opener.return_value.open.return_value = reply()
                advice_result = model.analyze(report)
                self.assertEqual(advice_result["facts_source"], "observations")
                self.assertEqual(advice_result["next_checks"][0]["evidence_ids"], [report["evidence_ids"][0]])
                self.assertTrue(any("lab-leaf-a" in f["text"] and "Ethernet1" in f["text"] for f in advice_result["facts"]))
                constrained = json.loads(opener.return_value.open.call_args.args[0].data)
                spec = constrained["response_format"]["json_schema"]["schema"]
                citation_ids = spec["$defs"]["Citation"]["properties"]["evidence_ids"]
                self.assertEqual(citation_ids["items"]["enum"], [f"E{i}" for i in range(1, len(report["evidence_ids"]) + 1)])
                advice["counterevidence"] = [{**item, "text": "采样仅见描述变化，不支持。"}]
                invalid = reply()
                advice["counterevidence"][0]["text"] = "采样仅见描述变化，配置致因缺乏支持。"
                opener.return_value.open.side_effect = [invalid, reply()]
                self.assertEqual(model.analyze(report)["counterevidence"][0]["text"], advice["counterevidence"][0]["text"])
                item["evidence_ids"] = ["E9999"]
                opener.return_value.open.side_effect = [reply(), reply()]
                with self.assertRaises(KeyError):
                    model.analyze(report)
            item["evidence_ids"] = ["unrelated"]
            opener.return_value.open.side_effect = [reply(), reply()]
            with self.assertRaises(ValueError):
                model.analyze(report)

    def test_watcher_brackets_incident_when_ordinary_samples_are_absent(self):
        client = self.run_case("baseline")
        cfg = client.get("/api/incidents/leaf-102").json()["config"]
        for obs in cfg["observations"]:
            store.record_config_sample(GOLD["device_id"], {
                "version_id": obs["version_id"], "last_observed_at": obs["observed_at"]})
        with config_history.connect() as db:
            db.execute("DELETE FROM backup_observations")
        cfg = client.get("/api/incidents/leaf-102").json()["config"]
        self.assertEqual(cfg["review"], "description_only")
        self.assertEqual([r["source"] for r in cfg["observations"]], ["drift_watch"] * 2)

    def test_saturated_timestamp_retains_watermark(self):
        with self.assertRaisesRegex(ValueError, "Saturated Loki timestamp"):
            list(worker.pages(10, 10, lambda *_: [{}, {}], limit=2))
