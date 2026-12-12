"""A08. Measure the incident API with fixed synthetic evidence and a 500-token model budget."""
import argparse
import hashlib
import json
import math
import os
import sys
import tempfile
from pathlib import Path
from time import monotonic
from unittest.mock import patch
from urllib.request import ProxyHandler, build_opener

from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from aiops_agent.incidents import model
from preview_incidents import preview_app


def sample(client, incident):
    url = "/api/incidents/" + incident
    detail = client.get(url)
    detail.raise_for_status()
    report = detail.json()
    # Supply the same underlying evidence in structured form for the ~2k input
    # workload. These are synthetic records. No padding or expected answer.
    expected = ("RED", "unproven") if incident == "red-leaf-102" else ("BLUE", "supported")
    if (report["vrf"], report["mapping"]) != expected:
        raise ValueError("Unexpected fixture association")
    context = {"topology": report["topology"], "mapping_context": report["mapping_context"],
               "config_changes": report["config"]["changes"]}
    supplement = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
    attempts = []
    original = model.complete

    def measure(base, headers, payload):
        system, user = payload["messages"]
        messages = [{**system, "content": system["content"] + " 限500个输出token，每组只写一条简短完整的中文结论，只用E编号引用。"},
                    {**user, "content": user["content"] + "\n归档采样明细\n" + supplement}]
        fixed = {**payload, "messages": messages, "max_tokens": 500}
        digest = hashlib.sha256(json.dumps(fixed, sort_keys=True).encode()).hexdigest()
        record = {"request_sha256": digest}
        attempts.append(record)
        start = monotonic()
        try:
            response = original(base, headers, fixed)
            usage = response.get("usage") or {}
            record.update(model=response.get("model"), input_tokens=usage.get("prompt_tokens"),
                          output_tokens=usage.get("completion_tokens"),
                          finish_reason=response["choices"][0].get("finish_reason"))
            return response
        finally:
            record["elapsed_s"] = round(monotonic() - start, 3)

    start = monotonic()
    with patch.object(model, "complete", measure):
        res = client.post(url + "/analyses", params={"evidence_revision": report["evidence_revision"]})
    elapsed = round(monotonic() - start, 3)
    body = res.json()
    return {"incident": incident, "http": res.status_code, "ready": body.get("status") == "ready",
            "elapsed_s": elapsed, "attempts": attempts, "analysis": body}


def queue_counters():
    """Read cumulative scheduler wait for the configured deployment only."""
    url = os.environ["AIOPS_QWEN_BASE_URL"].rstrip("/").removesuffix("/v1") + "/metrics"
    with build_opener(ProxyHandler({}), model.NoRedirect()).open(url, timeout=10) as response:
        metrics = response.read(4 * 1024 * 1024 + 1)
    if len(metrics) > 4 * 1024 * 1024:
        raise ValueError("Metrics payload too large")
    names = ("vllm:request_queue_time_seconds_count", "vllm:request_queue_time_seconds_sum")
    totals = {}
    for family in text_string_to_metric_families(metrics.decode()):
        for point in family.samples:
            if point.name in names and point.labels.get("model_name") == os.environ["AIOPS_QWEN_MODEL"]:
                totals[point.name] = totals.get(point.name, 0) + point.value
    if not all(name in totals for name in names):
        raise ValueError("Missing model-specific queue counters")
    return tuple(totals[name] for name in names)


def read_counters():
    try:
        return queue_counters()
    except (OSError, ValueError) as exc:
        print(f"Queue measurement unavailable ({type(exc).__name__})", file=sys.stderr)
        return None


def queue_delta(before, after, attempts):
    if before is None or after is None:
        return {"counter_requests": None, "scheduler_wait_s": None}
    count = after[0] - before[0]
    seconds = after[1] - before[1]
    return {"counter_requests": count,
            "scheduler_wait_s": round(seconds, 6) if count == attempts and seconds >= 0 else None}


def summarize(rows):
    successful = sorted(row["elapsed_s"] for row in rows if row["ready"])
    hashes = {row["attempts"][0]["request_sha256"] for row in rows if row["attempts"]}
    return {"submitted": len(rows), "ready": len(successful), "failed": len(rows) - len(successful),
            "distinct_initial_requests": len(hashes),
            "p50_s": successful[math.ceil(.50 * len(successful)) - 1] if successful else None,
            "p95_s": successful[math.ceil(.95 * len(successful)) - 1] if successful else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--red-runs", type=int, default=1, help="Number of independent cross-VRF controls")
    parser.add_argument("--output", type=Path, required=True, help="New JSONL file, one record per HTTP request")
    parser.add_argument("--queue-metrics", action="store_true", help="Read vLLM queue counters between samples")
    args = parser.parse_args()
    if min(args.runs, args.red_runs) < 1 or model.model_status() != "configured":
        parser.error("Supply a positive run count and configure the local model")
    with args.output.open("x", encoding="utf-8") as output, tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
        "AIOPS_INCIDENT_DB": tmp + "/events.db", "AIOPS_CONFIG_HISTORY_PATH": tmp + "/history",
        "AIOPS_INCIDENT_TOKEN": "lab-replay", "AIOPS_INCIDENT_OPERATOR_TOKENS": "{}",
        "AIOPS_CLOCK_ERROR_MS": "100", "AIOPS_QWEN_OUTPUT_MODE": "json_schema",
    }), TestClient(preview_app(), headers={"Authorization": "Bearer lab-replay"}) as client:
        rows = []
        before = read_counters() if args.queue_metrics else None
        for incident in ["leaf-102"] * args.runs + ["red-leaf-102"] * args.red_runs:
            row = sample(client, incident)
            if args.queue_metrics:
                after = read_counters()
                row.update(queue_delta(before, after, len(row["attempts"])))
                before = after
            rows.append(row)
            output.write(json.dumps(row, ensure_ascii=False) + "\n")
            output.flush()
            print(incident, len(rows), row["http"], row["elapsed_s"], flush=True)
        blue, red = summarize(rows[:args.runs]), summarize(rows[args.runs:])
        print(json.dumps({"BLUE": blue, "RED": red}))
        if blue["failed"] or red["failed"] or blue["distinct_initial_requests"] != 1 or blue["p95_s"] > 60:
            sys.exit(1)
        if any(a.get("input_tokens") is None or a.get("output_tokens") is None or a["output_tokens"] > 500
               for row in rows for a in row["attempts"]):
            sys.exit(1)
        if args.queue_metrics and any(row["scheduler_wait_s"] is None for row in rows):
            sys.exit(1)


if __name__ == "__main__":
    main()
