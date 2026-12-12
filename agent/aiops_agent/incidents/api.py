import difflib
import hashlib
import json
import os
import secrets
import sqlite3
from threading import BoundedSemaphore
from time import monotonic
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from ..lifecycle import can_collect
from . import model, store
from .detail import build
from .store import database


def display_lines(block):
    # Config history provides ordered CLI commands or ordered XML values.
    return [("  " * len(row.get("path", [])) + row["command"]) if isinstance(row, dict) else str(row)
            for row in block or []]


class Feedback(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    job_id: str = Field(min_length=1, max_length=64)
    verdict: Literal["helpful", "not_helpful"]
    reason: str = Field(min_length=1, max_length=1000)


def public_report(report, *, historical=False):
    if "changes" not in report["config"]:
        return report
    changes = []
    for change in report["config"].get("changes", []):
        diff = list(difflib.unified_diff(
            display_lines(change["before"]), display_lines(change["after"]), n=2, lineterm=""))[2:]
        fields = {key: value for key, value in change.items() if not historical or key not in {"before", "after"}}
        changes.append({**fields, "public_diff": diff})
    return {**report, "config": {**report["config"], "changes": changes}}


def router(current_devices):
    reviewers = json.loads(os.getenv("AIOPS_INCIDENT_OPERATOR_TOKENS") or "{}")
    if (not isinstance(reviewers, dict) or any(not name.strip() or not isinstance(token, str) or not token
                                                for name, token in reviewers.items())
            or len(set(reviewers.values())) != len(reviewers)):
        raise ValueError("Invalid lab incident operator token configuration")

    def authorize(response: Response, authorization: str = Header(default="")):
        response.headers["Cache-Control"] = "no-store"
        supplied = authorization.encode()
        for name, token in reviewers.items():
            if secrets.compare_digest(supplied, ("Bearer " + token).encode()):
                return name
        shared = os.getenv("AIOPS_INCIDENT_TOKEN")
        if shared and secrets.compare_digest(supplied, ("Bearer " + shared).encode()):
            return None
        raise HTTPException(401, "Lab incident access required")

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

    def anchor_for(db, incident_id, ids):
        anchor = db.execute("SELECT * FROM events WHERE id=? AND kind='bgp_down'", (incident_id,)).fetchone()
        if not anchor or anchor["device"] not in ids:
            raise HTTPException(404, "Incident not found")
        return anchor

    def report_for(incident_id):
        ids = visible()
        with database() as db:
            report = build(db, dict(anchor_for(db, incident_id, ids)), ids)
        revision = hashlib.sha256(json.dumps(report, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return {**report, "model_status": model.model_status(), "evidence_revision": revision}

    @api.get("/api/incidents/{incident_id}")
    def detail(incident_id: str):
        return public_report(report_for(incident_id))

    summary_fields = ("job_id", "created_at", "evidence_revision", "model_id", "elapsed_ms")

    @api.get("/api/incidents/{incident_id}/analyses")
    def analysis_history(incident_id: str, limit: int = Query(default=20, ge=1, le=100)):
        ids = visible()
        with database() as db:
            anchor_for(db, incident_id, ids)
            marks = ",".join("?" for _ in ids)
            return [dict(row) for row in db.execute(
                f"""SELECT {",".join(summary_fields)} FROM analyses
                    WHERE incident_id=? AND (remote_id IS NULL OR remote_id IN ({marks}))
                    ORDER BY created_at DESC,job_id LIMIT ?""", (incident_id, *ids, limit))]

    def analysis_for(db, incident_id, job_id, ids):
        anchor_for(db, incident_id, ids)
        row = db.execute("SELECT * FROM analyses WHERE incident_id=? AND job_id=?", (incident_id, job_id)).fetchone()
        if not row or (row["remote_id"] is not None and row["remote_id"] not in ids):
            raise HTTPException(404, "Analysis not found")
        return row

    @api.get("/api/incidents/{incident_id}/analyses/{job_id}")
    def saved_analysis(incident_id: str, job_id: str, reviewer: str | None = Depends(authorize)):
        ids = visible()
        with database() as db:
            row = analysis_for(db, incident_id, job_id, ids)
            feedback = [dict(item) for item in db.execute(
                "SELECT * FROM feedback WHERE job_id=? ORDER BY created_at,reviewer", (job_id,))]
        return {**{key: row[key] for key in summary_fields},
                "advice": json.loads(row["advice"]), "evidence": json.loads(row["evidence"]),
                "feedback": feedback, "reviewer": reviewer}

    @api.post("/api/incidents/{incident_id}/feedback")
    def submit_feedback(incident_id: str, body: Feedback, reviewer: str | None = Depends(authorize)):
        if reviewer is None:
            raise HTTPException(403, "Named lab reviewer required")
        ids = visible()
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            analysis_for(db, incident_id, body.job_id, ids)
            entry = store.record_feedback(db, body.job_id, reviewer, body.verdict, body.reason)
            if entry is None:
                raise HTTPException(409, "Feedback already recorded for this reviewer and analysis")
        return entry

    @api.post("/api/incidents/{incident_id}/analyses")
    def analysis(incident_id: str, evidence_revision: str | None = None):
        report = report_for(incident_id)
        if evidence_revision is not None and evidence_revision != report["evidence_revision"]:
            raise HTTPException(409, "Incident evidence has changed")
        if not slot.acquire(blocking=False):
            raise HTTPException(429, "Local model busy")
        try:
            started = monotonic()
            advice = model.analyze(report)
            if advice["status"] == "ready":
                elapsed_ms = round((monotonic() - started) * 1000)
                evidence = public_report({k: v for k, v in report.items() if k != "model_status"}, historical=True)
                store.save_analysis(report, evidence, advice, elapsed_ms)
            return advice
        except (ValueError, OSError, KeyError, IndexError, TypeError):
            raise HTTPException(502, "Local inference unavailable or invalid output") from None
        except sqlite3.Error:
            raise HTTPException(503, "Analysis history unavailable") from None
        finally:
            slot.release()

    return api
