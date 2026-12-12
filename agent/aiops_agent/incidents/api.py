import difflib
import hashlib
import json
import os
import secrets
from threading import BoundedSemaphore

from fastapi import APIRouter, Depends, Header, HTTPException, Query

from ..lifecycle import can_collect
from . import model
from .detail import build
from .store import database


def display_lines(block):
    # Config history provides ordered CLI commands or ordered XML values.
    return [("  " * len(row.get("path", [])) + row["command"]) if isinstance(row, dict) else str(row)
            for row in block or []]


def authorize(authorization: str = Header(default="")):
    token = os.getenv("AIOPS_INCIDENT_TOKEN")
    if not token or not secrets.compare_digest(authorization.encode(), ("Bearer " + token).encode()):
        raise HTTPException(401, "Lab incident access required")


def router(current_devices):
    api = APIRouter(dependencies=[Depends(authorize)])
    slot = BoundedSemaphore(1)

    def visible():
        return {d.id for d in current_devices() if d.site == "lab" and d.id and can_collect(d)}

    @api.get("/api/events")
    def events(limit: int = Query(default=100, ge=1, le=500)):
        ids = visible()
        if not ids:
            return []
        marks = ",".join("?" for _ in ids)
        with database() as db:
            return [dict(r) for r in db.execute(
                f"SELECT * FROM events WHERE device IN ({marks}) ORDER BY stamp DESC,id LIMIT ?", (*ids, limit))]

    @api.get("/api/incidents")
    def incidents(limit: int = Query(default=100, ge=1, le=500)):
        names = {d.id: d.name for d in current_devices() if d.site == "lab" and d.id and can_collect(d)}
        if not names:
            return []
        marks = ",".join("?" for _ in names)
        with database() as db:
            return [{**dict(r), "device_name": names[r["device"]]} for r in db.execute(
                f"SELECT * FROM events WHERE kind='bgp_down' AND device IN ({marks}) ORDER BY stamp DESC,id LIMIT ?",
                (*names, limit))]

    def report_for(incident_id):
        ids = visible()
        with database() as db:
            anchor = db.execute("SELECT * FROM events WHERE id=? AND kind='bgp_down'", (incident_id,)).fetchone()
            if not anchor or anchor["device"] not in ids:
                raise HTTPException(404, "Incident not found")
            report = build(db, dict(anchor), ids)
        revision = hashlib.sha256(json.dumps(report, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return {**report, "model_status": model.model_status(), "evidence_revision": revision}

    @api.get("/api/incidents/{incident_id}")
    def detail(incident_id: str):
        report = report_for(incident_id)
        for change in report["config"].get("changes", []):
            change["public_diff"] = list(difflib.unified_diff(
                display_lines(change["before"]), display_lines(change["after"]), n=2, lineterm=""))[2:]
        return report

    @api.post("/api/incidents/{incident_id}/analyses")
    def analysis(incident_id: str, evidence_revision: str | None = None):
        report = report_for(incident_id)
        if evidence_revision is not None and evidence_revision != report["evidence_revision"]:
            raise HTTPException(409, "Incident evidence has changed")
        if not slot.acquire(blocking=False):
            raise HTTPException(429, "Local model busy")
        try:
            return model.analyze(report)
        except (ValueError, OSError, KeyError, IndexError, TypeError):
            raise HTTPException(502, "Local inference unavailable or invalid output") from None
        finally:
            slot.release()

    return api
