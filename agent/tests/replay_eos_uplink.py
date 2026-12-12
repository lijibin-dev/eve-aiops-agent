"""Offline fixture producer for the phase-one lab acceptance case."""

import argparse
import json
import os
import tempfile
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from aiops_agent import config_history, config_management, topology
from aiops_agent.bgp_baseline import parse_eos_ipv4_all_vrfs
from aiops_agent.collector import DeviceResult
from aiops_agent.inventory import Device
from aiops_agent.parser import parse_lldp_neighbors
from aiops_agent.routing import parse_routes

FIXTURE = Path(__file__).parent / "fixtures" / "incidents" / "eos_uplink_bgp"
VARIANTS = (
    "baseline", "reordered_retry", "wrong_vrf", "clock_overlap",
    "future_snapshot", "missing_bgp_up", "peer_removed",
)


def load_inputs(variant):
    if variant not in VARIANTS:
        raise ValueError(f"Unknown replay variant: {variant}")
    case = json.loads((FIXTURE / "case.json").read_text())
    frames = [json.loads(line) for line in (FIXTURE / "frames.ndjson").read_text().splitlines()]
    if variant == "reordered_retry":
        # Replay the original collector identity, including its receive time.
        frames = [frames[2], frames[0], frames[1], frames[3], frames[2], frames[4]]
    elif variant == "wrong_vrf":
        for entry in frames:
            entry["frame"] = entry["frame"].replace("VRF BLUE", "VRF RED")
    elif variant == "clock_overlap":
        case["clock_error_ms"] = 3000
    elif variant == "future_snapshot":
        case["snapshot_at"] = "2026-12-11T09:42:30Z"
    elif variant == "missing_bgp_up":
        frames = [entry for entry in frames if entry["id"] != "leaf-104"]
    if variant == "peer_removed":
        for observation in case["config_observations"]:
            if observation["file"] == "leaf-after.cfg":
                observation["file"] = "leaf-after-peer-removed.cfg"
    return case, frames


def snapshot_evidence(case, devices):
    stamp = datetime.fromisoformat(case["snapshot_at"])
    results = {}
    peers, complete = parse_eos_ipv4_all_vrfs((FIXTURE / "leaf-bgp.txt").read_text())
    if not complete:
        raise ValueError("Incomplete synthetic EOS BGP summary")
    for device in devices:
        result = DeviceResult(device, ok=True, duration_seconds=0, collected_at=stamp.isoformat())
        result.lldp_neighbors = parse_lldp_neighbors(case["lldp_tables"][device.name])
        result.dataset_status["lldp_neighbors"] = True
        if device.role == "leaf":
            result.routes = parse_routes(json.dumps(case["leaf_rib"]), device.platform)
            result.dataset_status["routes"] = True
        results[device.name] = result

    class SnapshotClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return stamp.astimezone(tz)

    with patch.object(topology, "datetime", SnapshotClock):
        snapshot = topology.build_snapshot(results)
    return asdict(snapshot), [asdict(p) for p in peers]


def config_evidence(case, leaf):
    versions = []
    observations = []
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"AIOPS_CONFIG_HISTORY_PATH": tmp}):
        for item in case["config_observations"]:
            raw = (FIXTURE / item["file"]).read_text()
            stamp = datetime.fromisoformat(item["observed_at"]).timestamp()
            with patch.object(config_history.time, "time", return_value=stamp):
                saved = config_history.record_backup(leaf, raw, exercise_id=case["case_id"])
            versions.append(saved["version_id"])
            observations.append(item["observed_at"])
        diff = config_management.compare_versions(leaf.id, *versions)
    # Ephemeral DB version UUIDs differ per run. Fingerprints identify fixture contents.
    return {
        "observed_at": observations,
        "before_fingerprint": diff["before"]["fingerprint"],
        "after_fingerprint": diff["after"]["fingerprint"],
        "changes": diff["changes"],
    }


def replay(variant="baseline"):
    case, frames = load_inputs(variant)
    devices = [
        Device(**row, platform="arista_eos", port=22, use_ssh=True, use_snmp=False)
        for row in case["devices"]
    ]
    leaf = next(device for device in devices if device.role == "leaf")
    snapshot, peers = snapshot_evidence(case, devices)
    return {
        "case_id": case["case_id"],
        "variant": variant,
        "origin": case["origin"],
        "clock_error_ms": case["clock_error_ms"],
        "inventory": case["devices"],
        "frames": frames,
        "topology": snapshot,
        "bgp_observation": {"device_id": leaf.id, "observed_at": snapshot["observed_at"], "peers": peers},
        "config": config_evidence(case, leaf),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--variant", choices=VARIANTS, default="baseline")
    parser.add_argument("--format", choices=("bundle", "syslog"), default="bundle")
    args = parser.parse_args()
    if args.format == "syslog":
        _, frames = load_inputs(args.variant)
        for entry in frames:
            print(entry["frame"])
    else:
        print(json.dumps(replay(args.variant), ensure_ascii=False, indent=2))
