"""Serve the production incident page with synthetic EOS replay data."""
import argparse
import json
import os
import tempfile
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import uvicorn
from fastapi import FastAPI

from aiops_agent.incidents import store, worker
from aiops_agent.incidents.api import router
from aiops_agent.incidents.view import pages
from replay_eos_uplink import load_inputs
from test_incident_pipeline import loki_rows, seed


def preview_app(variant="baseline"):
    store.initialize()
    with store.database() as db:
        seeded = db.execute("SELECT 1 FROM events WHERE id='leaf-102'").fetchone()
    case, frames = load_inputs(variant) if seeded else seed(variant)
    # Share the interface observations, RIB, LLDP and config. Only the BGP VRF
    # changes in the counterexample, so the operator can compare like with like.
    rows = loki_rows(frames)
    if variant == "baseline":
        _, alternative = load_inputs("wrong_vrf")
        rows.extend({**r, "id": "red-" + r["id"]} for r in loki_rows(alternative) if "%BGP-" in r["message"])
    with store.database() as db:
        for row in rows:
            if worker.insert(db, row, case["devices"], set()) not in {"inserted", "duplicate"}:
                raise RuntimeError("Could not seed lab observation")
    app = FastAPI()
    app.include_router(pages(replay=True))
    devices = [SimpleNamespace(**d) for d in case["devices"]]
    app.include_router(router(lambda: devices))
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--variant", choices=("baseline", "peer_removed"), default="baseline")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--with-qwen", action="store_true", help="Use the configured model for synthetic incidents")
    parser.add_argument("--state-dir", type=Path, help="Reuse a directory created for the synthetic preview")
    args = parser.parse_args()
    if args.state_dir and args.variant != "baseline":
        args.state_dir = args.state_dir / args.variant
        args.state_dir.mkdir(parents=True, exist_ok=True)
    state = nullcontext(args.state_dir) if args.state_dir else tempfile.TemporaryDirectory(prefix="eve-incident-ui-")
    with state as tmp, patch.dict(os.environ, {
        "AIOPS_CONFIG_HISTORY_PATH": str(Path(tmp) / "history"), "AIOPS_INCIDENT_DB": str(Path(tmp) / "events.db"),
        "AIOPS_INCIDENT_TOKEN": "",
        "AIOPS_INCIDENT_OPERATOR_TOKENS": json.dumps({"lab-demo": "lab-replay"}),
        "AIOPS_CLOCK_ERROR_MS": "100",
        **({} if args.with_qwen else {"AIOPS_QWEN_BASE_URL": "", "AIOPS_QWEN_MODEL": ""}),
    }):
        print(f"Synthetic lab review: http://127.0.0.1:{args.port}/incidents#leaf-102 (token: lab-replay)", flush=True)
        uvicorn.run(preview_app(args.variant), host="127.0.0.1", port=args.port)
