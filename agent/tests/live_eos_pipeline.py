"""Run the synthetic case over loopback TCP with real Vector and Loki executables."""
import argparse
import json
import os
import socket
import subprocess
import tempfile
import time
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

from aiops_agent.incidents import store, worker
from test_incident_pipeline import GOLD, seed, service

ROOT = Path(__file__).resolve().parents[2]


def available_ports(count):
    with ExitStack() as stack:
        sockets = [stack.enter_context(closing(socket.socket())) for _ in range(count)]
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in sockets]


def start(stack, name, command, path):
    log = stack.enter_context((path / f"{name}.log").open("w"))
    proc = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
    def stop():
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    stack.callback(stop)
    return proc


def run(args, directory):
    http, grpc, tcp = available_ports(3)
    root = Path(directory)
    os.environ.update({
        "LOKI_BIND": "127.0.0.1", "LOKI_PORT": str(http), "LOKI_GRPC_PORT": str(grpc),
        "LOKI_DATA": str(root / "loki"), "SYSLOG_LISTEN": f"127.0.0.1:{tcp}",
        "VECTOR_DATA_DIR": str(root / "vector"), "AIOPS_LOKI_URL": f"http://127.0.0.1:{http}",
        "AIOPS_INCIDENT_DB": str(root / "events.sqlite3"), "AIOPS_CONFIG_HISTORY_PATH": str(root / "history"),
        "AIOPS_INCIDENT_TOKEN": "synthetic-test", "AIOPS_SYSLOG_RELAYS": "127.0.0.1",
        "AIOPS_CLOCK_ERROR_MS": "100", "AIOPS_QWEN_BASE_URL": "", "AIOPS_QWEN_MODEL": "",
    })
    (root / "vector").mkdir()
    store.initialize()
    case, frames = seed(args.variant, datetime.now(timezone.utc).isoformat())
    with ExitStack() as stack:
        loki = start(stack, "loki", [args.loki, "-config.expand-env=true",
                     f"-config.file={ROOT}/deploy/incidents/loki.yaml"], root)
        vector = start(stack, "vector", [args.vector, "-c", str(ROOT / "deploy/incidents/vector.yaml")], root)
        deadline = time.monotonic() + 100
        while time.monotonic() < deadline:
            if loki.poll() is not None or vector.poll() is not None:
                raise RuntimeError("Log component exited during startup")
            try:
                with build_opener(ProxyHandler({})).open(os.environ["AIOPS_LOKI_URL"] + "/ready", timeout=1):
                    pass
                with socket.create_connection(("127.0.0.1", tcp), timeout=1) as sock:
                    sock.sendall("".join(f["frame"] + "\n" for f in frames).encode())
                break
            except OSError:
                time.sleep(0.3)
        else:
            raise TimeoutError("Loopback services not ready")
        client = service(case)
        while time.monotonic() < deadline:
            worker.poll()
            events = client.get("/api/events").json()
            if len(events) >= len(frames):
                anchor, = client.get("/api/incidents").json()
                detail = client.get("/api/incidents/" + anchor["id"]).json()
                fields = ("mapping", "order", "recovery", "config_review")
                assert [detail[k] for k in fields] == GOLD["variants"][args.variant], detail
                assert [r[1:] for r in detail["primary_timeline"]] == [r[1:] for r in GOLD["primary_timeline"]]
                assert len(events) == 5
                assert detail["model_status"] == "not_configured"
                print(json.dumps({"variant": args.variant, "received": len(events), **{k: detail[k] for k in fields},
                                  "remote_port": detail["remote_port"], "model_status": detail["model_status"]}))
                return
            time.sleep(0.5)
        raise TimeoutError("Expected five EOS events through Vector and Loki")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--loki", required=True)
    parser.add_argument("--vector", required=True)
    parser.add_argument("--variant", choices=["baseline", "wrong_vrf"], default="baseline")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="eve-syslog-") as tmp:
        try:
            run(args, tmp)
        except Exception:
            for log in Path(tmp).glob("*.log"):
                print(log.name, log.read_text()[-5000:])
            raise
