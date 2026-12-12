"""Replay the selected synthetic incidents against the configured local model and emit a JSON record."""
import argparse
import json
import os
import tempfile
from pathlib import Path
from time import monotonic
from unittest.mock import patch

from fastapi.testclient import TestClient

from aiops_agent.incidents.model import model_status
from preview_incidents import preview_app


def run_case(client, incident, vrf, mapping):
    url = f"/api/incidents/{incident}"
    detail = client.get(url)
    detail.raise_for_status()
    report = detail.json()
    if (report["vrf"], report["mapping"]) != (vrf, mapping):
        raise ValueError(f"{incident}: unexpected fixture association")

    start = monotonic()
    result = client.post(url + "/analyses")
    elapsed = round(monotonic() - start, 2)
    result.raise_for_status()
    advice = result.json()
    if advice["status"] != "ready" or advice["source"] != "local_model":
        raise ValueError(f"{incident}: missing model analysis")
    if mapping == "unproven" and not advice["missing_evidence"]:
        raise ValueError(f"{incident}: missing explanation of evidence gap")
    if report["config_review"] == "description_only":
        refs = {report["config"][side]["fingerprint"] for side in ("before", "after")}
        if not any("两次采样之间的配置变更仍待查" in item["text"] and refs <= set(item["evidence_ids"])
                   for item in advice["counterevidence"] + advice["next_checks"]):
            raise ValueError(f"{incident}: missing cited configuration sampling caveat")
    if assessment := report["config"].get("peer_assessment"):
        refs = {report["config"][side]["fingerprint"] for side in ("before", "after")}
        if not any(item["text"] == assessment and refs <= set(item["evidence_ids"]) for item in advice["counterevidence"]):
            raise ValueError(f"{incident}: missing cited competing configuration explanation")
    if report["mapping_context"]["reason"] == "other_vrf_only":
        routes = {row["id"] for row in report["mapping_context"]["other_routes"]}
        if (advice.get("hypotheses_source") != "cross_vrf_evidence_rule" or len(advice["hypotheses"]) != 1
                or "因果关系待查" not in advice["hypotheses"][0]["text"]
                or not routes.intersection(advice["hypotheses"][0]["evidence_ids"])):
            raise ValueError(f"{incident}: missing cited cross-VRF assessment")
    return {"incident": incident, "vrf": vrf, "mapping": mapping, "elapsed_seconds": elapsed,
            "evidence_ids": report["evidence_ids"], "advice": advice}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--variant", choices=("baseline", "peer_removed"), default="baseline")
    args = parser.parse_args()
    if model_status() != "configured":
        raise SystemExit("Set AIOPS_QWEN_BASE_URL and AIOPS_QWEN_MODEL before running.")
    with tempfile.TemporaryDirectory(prefix="eve-qwen-review-") as tmp, patch.dict(os.environ, {
        "AIOPS_INCIDENT_DB": str(Path(tmp) / "events.db"),
        "AIOPS_CONFIG_HISTORY_PATH": str(Path(tmp) / "history"),
        "AIOPS_INCIDENT_TOKEN": "lab-replay", "AIOPS_CLOCK_ERROR_MS": "100",
    }):
        with TestClient(preview_app(args.variant), headers={"Authorization": "Bearer lab-replay"}) as client:
            rows = [run_case(client, "leaf-102", "BLUE", "supported")]
            if args.variant == "baseline":
                rows.append(run_case(client, "red-leaf-102", "RED", "unproven"))
            elif rows[0]["advice"].get("peer_assessment_source") != "config_snapshot_rule":
                raise ValueError("Missing peer-removal fixture assessment")
    print(json.dumps(rows, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
