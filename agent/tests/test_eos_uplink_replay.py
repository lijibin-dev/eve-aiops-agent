"""Offline evidence checks and black-box acceptance for the phase-one lab case."""

import json
import os
import unittest
from datetime import datetime, timedelta
from ipaddress import ip_address, ip_network
from pathlib import Path

from aiops_agent.model import stable_id
from replay_eos_uplink import FIXTURE, VARIANTS, replay

GOLD = json.loads((FIXTURE / "expected.json").read_text())


class ReplayEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = replay()

    def test_four_primary_frames_and_independent_peer_witness(self):
        packet = self.base
        senders = {d["host"]: d for d in packet["inventory"]}
        leaf = [f for f in packet["frames"] if senders[f["sender"]]["id"] == GOLD["device_id"]]
        self.assertEqual(len(leaf), 4)
        for frame, (ref, transition, stamp) in zip(leaf, GOLD["primary_timeline"], strict=True):
            _, timestamp, hostname, _, _, _, _, message = frame["frame"].split(" ", 7)
            self.assertEqual((frame["id"], timestamp, hostname), (ref, stamp, "lab-leaf-a"))
            if transition.startswith("interface_"):
                self.assertIn(GOLD["local_port"], message)
                self.assertTrue(message.endswith(transition.removeprefix("interface_")))
            else:
                self.assertIn(f"peer {GOLD['peer']} (VRF {GOLD['vrf']} ", message)
                self.assertTrue(message.endswith("Idle" if transition == "bgp_down" else "Established"))
        witness, = [f for f in packet["frames"] if f["id"] == GOLD["corroborating_log_id"]]
        self.assertEqual(senders[witness["sender"]]["id"], GOLD["remote_device_id"])
        self.assertIn(GOLD["remote_port"], witness["frame"])

    def test_observed_peer_route_and_lldp_bind_same_interface(self):
        packet = self.base
        peer, = packet["bgp_observation"]["peers"]
        self.assertEqual((peer["neighbor"], peer["vrf"], peer["afi_safi"], peer["session_state"]),
                         (GOLD["peer"], GOLD["vrf"], GOLD["afi"], "Estab"))
        topo = packet["topology"]
        route, = topo["routes"]
        self.assertEqual((route["device_id"], route["vrf"], route["protocol"]),
                         (GOLD["device_id"], GOLD["vrf"], "connected"))
        self.assertIn(ip_address(peer["neighbor"]), ip_network(route["prefix"]))
        link, = topo["links"]
        self.assertEqual((link["type"], link["confirmation"]), ("physical", "confirmed"))
        local_id = stable_id("interface", GOLD["device_id"], GOLD["local_port"])
        remote_id = stable_id("interface", GOLD["remote_device_id"], GOLD["remote_port"])
        self.assertEqual({link["local_interface_id"], link["remote_interface_id"]}, {local_id, remote_id})
        self.assertEqual(route["interface_id"], local_id)
        self.assertEqual({e["observed_by"] for e in link["evidence"]},
                         {GOLD["device_id"], GOLD["remote_device_id"]})
        down = datetime.fromisoformat(GOLD["primary_timeline"][0][2])
        for row in (link, route):
            age = down - datetime.fromisoformat(row["last_success_at"])
            self.assertGreaterEqual(age, timedelta(0))
            self.assertLessEqual(age, timedelta(seconds=row["ttl_seconds"]))
            self.assertEqual(row["freshness"], "fresh")

    def test_two_real_config_versions_bracket_event_and_only_description_differs(self):
        cfg = self.base["config"]
        before, after = map(datetime.fromisoformat, cfg["observed_at"])
        self.assertLess(before, datetime.fromisoformat(GOLD["primary_timeline"][0][2]))
        self.assertGreater(after, datetime.fromisoformat(GOLD["primary_timeline"][-1][2]))
        self.assertNotEqual(cfg["before_fingerprint"], cfg["after_fingerprint"])
        change, = cfg["changes"]
        self.assertEqual(change["context"], "interface Ethernet1")
        changed = {r["command"] for r in change["before"]} ^ {r["command"] for r in change["after"]}
        self.assertEqual(changed, {"description uplink to spine", "description uplink to lab-spine-a"})

    def test_replay_is_repeatable_and_gold_is_outside_input(self):
        self.assertEqual(self.base, replay())
        self.assertEqual(set(VARIANTS), set(GOLD["variants"]))
        self.assertNotIn("primary_timeline", self.base)
        self.assertNotIn("hypotheses", self.base)
        self.assertTrue(all(d["site"] == "lab" for d in self.base["inventory"]))

    def test_retry_keeps_original_observation_identity(self):
        frames = replay("reordered_retry")["frames"]
        self.assertNotEqual(frames, self.base["frames"])
        self.assertEqual(len(frames), len(self.base["frames"]) + 1)
        self.assertEqual({f["id"]: f for f in frames}, {f["id"]: f for f in self.base["frames"]})

    def test_same_ip_different_vrf_cannot_use_blue_route(self):
        packet = replay("wrong_vrf")
        self.assertEqual({r["vrf"] for r in packet["topology"]["routes"]}, {"BLUE"})
        for f in packet["frames"]:
            if "%BGP" in f["frame"]:
                self.assertIn("peer 192.0.2.1 (VRF RED", f["frame"])

    def test_uncertain_order_and_future_snapshot(self):
        down, peer_down = [datetime.fromisoformat(row[2]) for row in GOLD["primary_timeline"][:2]]
        skew = timedelta(milliseconds=replay("clock_overlap")["clock_error_ms"])
        self.assertGreaterEqual(down + skew, peer_down - skew)
        late = replay("future_snapshot")
        self.assertGreater(datetime.fromisoformat(late["topology"]["observed_at"]), down)

    def test_partial_recovery_and_competing_config(self):
        partial = replay("missing_bgp_up")
        self.assertNotIn("leaf-104", [f["id"] for f in partial["frames"]])
        diff = replay("peer_removed")["config"]["changes"]
        change, = [c for c in diff if c["category"] == "bgp"]
        command = "neighbor 192.0.2.1 remote-as 65101"
        self.assertIn(command, [r["command"] for r in change["before"]])
        self.assertNotIn(command, [r["command"] for r in change["after"]])


class IncidentAcceptanceTests(unittest.TestCase):
    def test_incident_outputs_from_system_under_test(self):
        # Set only for an actual integration run. A missing artifact in that run fails.
        directory = os.getenv("AIOPS_UPLINK_REPORT_DIR")
        if not directory:
            self.skipTest("Waiting for incident detail/analysis exports (T4–T6)")
        for name, expected in GOLD["variants"].items():
            with self.subTest(variant=name):
                bundle = replay(name)
                report = json.loads((Path(directory) / f"{name}.json").read_text())
                self.assertEqual((report["case_id"], report["variant"]), (bundle["case_id"], name))
                self.assertEqual([report[k] for k in ("mapping", "order", "recovery", "config_review")], expected)
                timeline = list(GOLD["primary_timeline"])
                if name == "missing_bgp_up":
                    timeline.pop()
                self.assertEqual(report["primary_timeline"], timeline)
                if expected[0] == "supported":
                    self.assertEqual(report["incident_count"], GOLD["incident_count"])
                self.assertEqual(report["device_id"], GOLD["device_id"])
                self.assertEqual(report["neighbor"], GOLD["peer"])
                self.assertEqual(report["vrf"], "RED" if name == "wrong_vrf" else GOLD["vrf"])
                evidence = set(report["evidence_ids"])
                log_ids = {f["id"] for f in bundle["frames"]}
                topo = bundle["topology"]
                link, = topo["links"]
                route, = topo["routes"]
                cfg = bundle["config"]
                versions = {cfg["before_fingerprint"], cfg["after_fingerprint"]}
                self.assertTrue(log_ids | versions <= evidence)
                self.assertTrue(evidence <= log_ids | versions | {link["id"], route["id"]})
                refs = set(report["mapping_evidence_ids"])
                if expected[0] == "supported":
                    self.assertTrue({link["id"], route["id"]} <= refs <= evidence)
                    self.assertEqual(report["remote_port"], GOLD["remote_port"])
                    self.assertEqual(report["local_port"], GOLD["local_port"])
                else:
                    self.assertFalse(refs)
                analysis = report["analysis"]
                self.assertEqual(analysis["source"], "local_model")
                self.assertTrue(analysis["model_id"].strip())
                self.assertTrue(analysis["job_id"].strip())
                self.assertTrue(analysis["facts"])
                self.assertTrue(analysis["next_checks"])
                if expected[0] == "supported":
                    self.assertTrue(analysis["hypotheses"])
                if name == "peer_removed":
                    self.assertTrue(analysis["counterevidence"])
                    config_refs = {ref for item in analysis["counterevidence"] for ref in item["evidence_ids"]}
                    self.assertTrue(versions <= config_refs)
                if expected[0] == "unproven":
                    self.assertTrue(analysis["missing_evidence"])
                for item in (analysis["facts"] + analysis["hypotheses"]
                             + analysis["next_checks"] + analysis["counterevidence"]):
                    self.assertTrue(item["text"].strip())
                    self.assertTrue(item["evidence_ids"])
                    self.assertLessEqual(set(item["evidence_ids"]), evidence)


if __name__ == "__main__":
    unittest.main()
