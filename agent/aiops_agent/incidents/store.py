"""Durable lab observations and event-time projections. All timestamps in SQLite are UTC."""
import json
import os
import sqlite3
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from time import time


@contextmanager
def database():
    path = Path(os.getenv("AIOPS_INCIDENT_DB", "/app/data/incidents/events.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            yield db
    finally:
        db.close()


def initialize():
    with database() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS revisions (stamp REAL PRIMARY KEY, projection TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY, device TEXT NOT NULL, stamp REAL NOT NULL,
                received REAL NOT NULL, kind TEXT NOT NULL, port TEXT, vrf TEXT, peer TEXT);
            CREATE INDEX IF NOT EXISTS events_by_device ON events(device,stamp);
            CREATE INDEX IF NOT EXISTS incidents_by_type ON events(kind,stamp);
            CREATE TABLE IF NOT EXISTS config_samples (
                device_id TEXT NOT NULL, observed_at REAL NOT NULL, version_id TEXT NOT NULL,
                PRIMARY KEY(device_id, observed_at));
            CREATE TABLE IF NOT EXISTS worker_state (name TEXT PRIMARY KEY, value INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS analyses (
                job_id TEXT PRIMARY KEY, incident_id TEXT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
                remote_id TEXT, created_at REAL NOT NULL, evidence_revision TEXT NOT NULL,
                model_id TEXT NOT NULL, elapsed_ms INTEGER NOT NULL,
                advice TEXT NOT NULL, evidence TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS analyses_by_incident ON analyses(incident_id,created_at);
            CREATE INDEX IF NOT EXISTS analyses_by_age ON analyses(created_at);
            CREATE TABLE IF NOT EXISTS feedback (
                job_id TEXT NOT NULL REFERENCES analyses(job_id) ON DELETE CASCADE,
                reviewer TEXT NOT NULL, created_at REAL NOT NULL,
                verdict TEXT NOT NULL CHECK (verdict IN ('helpful', 'not_helpful')),
                reason TEXT NOT NULL,
                PRIMARY KEY(job_id,reviewer)
            );
        """)
        if db.execute("PRAGMA user_version").fetchone()[0] == 0:
            db.execute("PRAGMA user_version=1")


def archive(snapshot):
    devices = snapshot.devices
    lab = {d["id"] for d in devices if d["site"] == "lab" and d["monitoring_enabled"]}
    # Retain only unambiguous names, including collisions outside the permitted site.
    names = Counter(d["name"].casefold() for d in devices)
    hosts = Counter(d["host"] for d in devices)
    identity = [
        {k: d[k] for k in ("id", "name", "host", "datasets")}
        for d in devices if d["id"] in lab and d["platform"] == "arista_eos"
        and names[d["name"].casefold()] == 1 and hosts[d["host"]] == 1
    ]
    projection = {
        "observed_at": snapshot.observed_at,
        "devices": identity,
        "routes": [r for r in snapshot.routes if r["device_id"] in lab],
        "links": [r for r in snapshot.links if {r["from_id"], r["to_id"]} <= lab],
    }
    stamp = datetime.fromisoformat(snapshot.observed_at).timestamp()
    with database() as db:
        db.execute("INSERT OR IGNORE INTO revisions VALUES (?,?)", (stamp, json.dumps(projection)))
        db.execute("DELETE FROM revisions WHERE stamp < ?", (stamp - 14 * 86400,))
        db.execute("DELETE FROM config_samples WHERE observed_at < ?", (stamp - 14 * 86400,))
        db.execute("DELETE FROM analyses WHERE created_at < ?", (stamp - 90 * 86400,))
        db.execute("""DELETE FROM events WHERE received < ? AND NOT EXISTS
                      (SELECT 1 FROM analyses WHERE incident_id=events.id)""", (stamp - 14 * 86400,))


def record_config_sample(device_id, observation):
    with database() as db:
        db.execute("INSERT OR IGNORE INTO config_samples VALUES (?,?,?)",
                   (device_id, observation["last_observed_at"], observation["version_id"]))


def revision(db, at):
    row = db.execute("SELECT projection FROM revisions WHERE stamp<=? ORDER BY stamp DESC LIMIT 1",
                     (at,)).fetchone()
    return json.loads(row[0]) if row else None


def save_analysis(report, evidence, advice, elapsed_ms):
    topology = report["topology"]
    with database() as db:
        db.execute("""INSERT INTO analyses
                      (job_id,incident_id,remote_id,created_at,evidence_revision,model_id,elapsed_ms,advice,evidence)
                      VALUES (?,?,?,?,?,?,?,?,?)""",
                   (advice["job_id"], report["id"], topology["remote_device_id"] if topology else None,
                    time(), report["evidence_revision"], advice["model_id"], elapsed_ms,
                    json.dumps(advice, ensure_ascii=False), json.dumps(evidence, ensure_ascii=False)))


def record_feedback(db, job_id, reviewer, verdict, reason):
    db.execute("""INSERT INTO feedback VALUES (?,?,?,?,?)
                  ON CONFLICT(job_id,reviewer) DO NOTHING""", (job_id, reviewer, time(), verdict, reason))
    row = db.execute("SELECT * FROM feedback WHERE job_id=? AND reviewer=?", (job_id, reviewer)).fetchone()
    if (row["verdict"], row["reason"]) != (verdict, reason):
        return None
    return dict(row)
