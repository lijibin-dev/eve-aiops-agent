import os
import secrets
from threading import BoundedSemaphore

from fastapi import APIRouter, Depends, Header, HTTPException, Query

from ..lifecycle import can_collect
from . import model
from .detail import build
from .store import database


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
        ids = visible()
        if not ids:
            return []
        marks = ",".join("?" for _ in ids)
        with database() as db:
            return [dict(r) for r in db.execute(
                f"SELECT * FROM events WHERE kind='bgp_down' AND device IN ({marks}) ORDER BY stamp DESC,id LIMIT ?",
                (*ids, limit))]

    @api.get("/api/incidents/{incident_id}")
    def detail(incident_id: str):
        ids = visible()
        with database() as db:
            anchor = db.execute("SELECT * FROM events WHERE id=? AND kind='bgp_down'", (incident_id,)).fetchone()
            if not anchor or anchor["device"] not in ids:
                raise HTTPException(404, "Incident not found")
            report = build(db, dict(anchor), ids)
        return {**report, "model_status": model.model_status()}

    @api.post("/api/incidents/{incident_id}/analyses")
    def analysis(incident_id: str):
        report = detail(incident_id)
        if not slot.acquire(blocking=False):
            raise HTTPException(429, "Local model busy")
        try:
            return model.analyze(report)
        except (ValueError, OSError, KeyError, IndexError, TypeError):
            raise HTTPException(502, "Local inference unavailable or invalid output") from None
        finally:
            slot.release()

    return api
