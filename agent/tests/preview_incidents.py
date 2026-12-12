"""Serve the production incident page with two controlled, isolated replay observations."""
import argparse
import os
import tempfile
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


def preview_app():
    store.initialize()
    case, frames = seed("baseline")
    # Share the interface observations, RIB, LLDP and config. Only the BGP VRF
    # changes in the counterexample, so the operator can compare like with like.
    _, alternative = load_inputs("wrong_vrf")
    red = [{**r, "id": "red-" + r["id"]} for r in loki_rows(alternative) if "%BGP-" in r["message"]]
    with store.database() as db:
        for row in loki_rows(frames) + red:
            if worker.insert(db, row, case["devices"], set()) != "inserted":
                raise RuntimeError("Could not seed lab observation")
    app = FastAPI()
    app.include_router(pages(replay=True))
    devices = [SimpleNamespace(**d) for d in case["devices"]]
    app.include_router(router(lambda: devices))
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--with-qwen", action="store_true", help="Use the configured model for synthetic incidents")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="eve-incident-ui-") as tmp, patch.dict(os.environ, {
        "AIOPS_CONFIG_HISTORY_PATH": str(Path(tmp) / "history"), "AIOPS_INCIDENT_DB": str(Path(tmp) / "events.db"),
        "AIOPS_INCIDENT_TOKEN": "lab-replay", "AIOPS_CLOCK_ERROR_MS": "100",
        **({} if args.with_qwen else {"AIOPS_QWEN_BASE_URL": "", "AIOPS_QWEN_MODEL": ""}),
    }):
        print(f"Synthetic lab review: http://127.0.0.1:{args.port}/incidents#leaf-102 (token: lab-replay)", flush=True)
        uvicorn.run(preview_app(), host="127.0.0.1", port=args.port)
