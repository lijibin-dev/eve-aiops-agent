"""Import bounded receive-time windows from the internal Loki stream."""
import argparse
import ipaddress
import json
import logging
import os
import re
import time
from collections import Counter
from datetime import datetime
from urllib.parse import urlencode
from urllib.request import ProxyHandler, build_opener

from ..model import interface_name
from .store import database, initialize, revision

INTERFACE = re.compile(r"%LINEPROTO-5-UPDOWN: Line protocol on Interface (\S+), changed state to (up|down)", re.I)
BGP = re.compile(r"%BGP-5-ADJCHANGE: peer ([\d.]+) \(VRF ([\w.:-]+) AS \d+\) old state (\w+) event \w+ new state (\w+)", re.I)
NANO = 1_000_000_000


def insert(db, row, devices, relays):
    host = row["hostname"].casefold()
    matches = [d for d in devices if d["name"].casefold() == host and
               (row["sender"] == d["host"] or row["sender"] in relays)]
    if len(matches) != 1:
        return "unbound"
    port = vrf = peer = None
    stamp = datetime.fromisoformat(row["device_time"])
    received = datetime.fromisoformat(row["received_at"])
    if stamp.utcoffset() is None or received.utcoffset() is None:
        return "invalid_time"
    message = row["message"]
    if m := INTERFACE.fullmatch(message):
        port = interface_name(m[1])
        kind = "interface_" + m[2].lower()
    elif m := BGP.fullmatch(message):
        peer, vrf = str(ipaddress.IPv4Address(m[1])), m[2]
        if m[4].lower() == "established":
            kind = "bgp_established"
        elif m[3].lower() == "established":
            kind = "bgp_down"
        else:
            return "ignored"
    else:
        return "ignored"
    changed = db.execute("INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?,?,?)",
                         (row["id"], matches[0]["id"], stamp.timestamp(), received.timestamp(),
                          kind, port, vrf, peer)).rowcount
    return "inserted" if changed else "duplicate"


def query(start, end, limit):
    params = urlencode({"query": '{job="eve-lab-eos"}', "start": start, "end": end + 1,
                        "limit": limit, "direction": "forward"})
    url = os.environ["AIOPS_LOKI_URL"].rstrip("/") + "/loki/api/v1/query_range?" + params
    with build_opener(ProxyHandler({})).open(url, timeout=10) as response:
        body = response.read(8_000_001)
    if len(body) > 8_000_000:
        raise ValueError("Loki response exceeded limit")
    result = json.loads(body)
    if result["status"] != "success" or result["data"]["resultType"] != "streams":
        raise ValueError("Unexpected Loki response")
    return [json.loads(line) for stream in result["data"]["result"] for ts, line in stream["values"] if int(ts) <= end]


def pages(start, end, read, limit=1000):
    rows = read(start, end, limit)
    if len(rows) < limit:
        yield rows
    else:
        if start == end:
            raise ValueError("Saturated Loki timestamp; cursor retained")
        middle = (start + end) // 2
        yield from pages(start, middle, read, limit)
        yield from pages(middle + 1, end, read, limit)


def ingest_window(start, end, read=query):
    relays = {s.strip() for s in os.getenv("AIOPS_SYSLOG_RELAYS", "").split(",") if s.strip()}
    for batch in pages(start, end, read):
        skipped = Counter()
        with database() as db:
            valid_from = valid_until = 0
            rev = None
            for row in batch:
                try:
                    received = datetime.fromisoformat(row["received_at"]).timestamp()
                    if not valid_from <= received < valid_until:
                        rev = revision(db, received)
                        following = db.execute("SELECT min(stamp) FROM revisions WHERE stamp>?", (received,)).fetchone()[0]
                        valid_from = datetime.fromisoformat(rev["observed_at"]).timestamp() if rev else float("-inf")
                        valid_until = following if following is not None else float("inf")
                    if rev is None or received - datetime.fromisoformat(rev["observed_at"]).timestamp() > 600:
                        status = "no_inventory"
                    else:
                        status = insert(db, row, rev["devices"], relays)
                except (KeyError, ValueError, TypeError, AttributeError):
                    status = "invalid"
                if status not in {"inserted", "duplicate"}:
                    skipped[status] += 1
        if skipped:
            logging.warning("Skipped EOS observations during window: %s", dict(skipped))


def poll(read=query, now=None):
    # A short delay plus overlapping receive-time windows handles buffered delivery.
    now = time.time_ns() if now is None else now
    with database() as db:
        cursor = db.execute("SELECT value FROM worker_state WHERE name='cursor_ns'").fetchone()
    watermark = cursor[0] if cursor else now - 300 * NANO
    end = min(now - 2 * NANO, watermark + 60 * NANO)
    if end <= watermark:
        return False
    ingest_window(watermark - 120 * NANO, end, read)
    with database() as db:
        db.execute("INSERT INTO worker_state VALUES ('cursor_ns',?) ON CONFLICT(name) DO UPDATE SET value=max(value,excluded.value)", (end,))
    return end < now - 2 * NANO


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backfill", nargs=2, metavar=("START", "END"),
                        help="Replay up to 24 hours of receive time (ISO timestamps with offsets)")
    args = parser.parse_args()
    initialize()
    if args.backfill:
        begin, finish = map(datetime.fromisoformat, args.backfill)
        if not all(x.utcoffset() is not None for x in (begin, finish)) or not 0 < (finish - begin).total_seconds() <= 86400:
            parser.error("Supply an ordered receive-time interval with offsets of at most 24 hours")
        a, b = (int(x.timestamp() * NANO) for x in (begin, finish))
        for start in range(a, b, 60 * NANO):
            ingest_window(start, min(start + 60 * NANO, b) - 1)
        raise SystemExit(0)
    while True:
        try:
            backlog = poll()
        except Exception as exc:
            logging.error("Loki poll failed (%s); cursor retained", type(exc).__name__)
            backlog = False
        time.sleep(0.1 if backlog else 5)
