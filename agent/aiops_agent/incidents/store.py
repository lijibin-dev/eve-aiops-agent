"""Durable lab observations and event-time projections. All timestamps in SQLite are UTC."""
import json
import os
import sqlite3
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path


@contextmanager
def database():
    path = Path(os.getenv("AIOPS_INCIDENT_DB", "/app/data/incidents/events.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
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
        """)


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
        db.execute("DELETE FROM events WHERE received < ?", (stamp - 14 * 86400,))


def record_config_sample(device_id, observation):
    with database() as db:
        db.execute("INSERT OR IGNORE INTO config_samples VALUES (?,?,?)",
                   (device_id, observation["last_observed_at"], observation["version_id"]))


def revision(db, at):
    row = db.execute("SELECT projection FROM revisions WHERE stamp<=? ORDER BY stamp DESC LIMIT 1",
                     (at,)).fetchone()
    return json.loads(row[0]) if row else None
