"""Derive an incident at the observation time, using stored evidence only."""
import os
import re
from datetime import datetime, timezone
from ipaddress import ip_address, ip_network

from .. import config_history, config_management
from ..model import stable_id
from .store import revision

WINDOW = 90


def iso(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat().replace("+00:00", "Z")


def fresh(row, stamp):
    if row.get("freshness") != "fresh" or not row.get("last_success_at"):
        return False
    age = stamp - datetime.fromisoformat(row["last_success_at"]).timestamp()
    return 0 <= age <= row["ttl_seconds"]


def physical_mapping(snapshot, event, port, at, visible):
    if not snapshot:
        return None
    peer = ip_address(event["peer"])
    # Include competing routes before choosing longest prefix. An ambiguous ECMP
    # or a more specific non-connected route must not validate a direct uplink.
    routes = [r for r in snapshot["routes"]
              if r["device_id"] == event["device"] and r["vrf"] == event["vrf"]
              and r.get("selected") and peer in ip_network(r["prefix"])]
    if not routes:
        return None
    longest = max(ip_network(r["prefix"]).prefixlen for r in routes)
    best = [r for r in routes if ip_network(r["prefix"]).prefixlen == longest]
    if len(best) != 1:
        return None
    route = best[0]
    iid = stable_id("interface", event["device"], port)
    if (route["protocol"].lower() != "connected" or route["interface_id"] != iid
            or route.get("next_hop") or not fresh(route, at)):
        return None
    links = [l for l in snapshot["links"] if iid in (l["local_interface_id"], l["remote_interface_id"])
             and l["type"] == "physical" and l["confirmation"] == "confirmed"
             and {l["from_id"], l["to_id"]} <= visible and fresh(l, at)
             and any(e["source"] == "lldp" and fresh(e, at) for e in l["evidence"])]
    if len(links) != 1:
        return None
    link = links[0]
    forward = iid == link["local_interface_id"]
    return {"route": route, "link": link, "revision_at": snapshot["observed_at"],
            "remote_device_id": link["to_id"] if forward else link["from_id"],
            "remote_port": link["remote_interface"] if forward else link["local_interface"]}


def mapping_context(snapshot, event, down, at, mapping):
    """Explain an unproven association without turning another VRF's route into proof."""
    context = {"revision_at": snapshot["observed_at"] if snapshot else None,
               "reason": "supported" if mapping else "incomplete", "other_routes": []}
    if mapping or not snapshot or not down:
        if not snapshot:
            context["reason"] = "no_snapshot"
        elif not down:
            context["reason"] = "no_unique_interface"
        return context
    peer = ip_address(event["peer"])
    routes = [r for r in snapshot["routes"] if r["device_id"] == event["device"]
              and r.get("selected") and fresh(r, at) and peer in ip_network(r["prefix"])]
    if not any(r["vrf"] == event["vrf"] for r in routes):
        iid = stable_id("interface", event["device"], down["port"])
        for route in routes:
            if route["interface_id"] == iid and route["protocol"].lower() == "connected":
                context["other_routes"].append({k: route[k] for k in ("id", "vrf", "prefix", "interface", "observed_at")})
        if context["other_routes"]:
            context["reason"] = "other_vrf_only"
    return context


def config_at(incident_db, device, first, last):
    # Choose actual observations, including same-version successes. Bound the
    # interval so an old backup cannot silently represent the fault window.
    query = """SELECT version_id,observed_at,source FROM backup_observations
               WHERE device_id=? AND status IN ('saved','unchanged')
               AND observed_at BETWEEN ? AND ? """
    with config_history.connect() as db:
        before = db.execute(query + "ORDER BY observed_at DESC,id DESC LIMIT 1",
                            (device, first - 900, first)).fetchone()
        after = db.execute(query + "ORDER BY observed_at,id LIMIT 1",
                           (device, last, last + 900)).fetchone()
    sample = """SELECT version_id,observed_at,'drift_watch' AS source FROM config_samples
                WHERE device_id=? AND observed_at BETWEEN ? AND ? """
    prior = incident_db.execute(sample + "ORDER BY observed_at DESC LIMIT 1",
                                (device, first - 900, first)).fetchone()
    later = incident_db.execute(sample + "ORDER BY observed_at LIMIT 1",
                                (device, last, last + 900)).fetchone()
    if prior and (not before or prior["observed_at"] > before["observed_at"]):
        before = prior
    if later and (not after or later["observed_at"] < after["observed_at"]):
        after = later
    if not before or not after:
        return {"review": "insufficient_observations"}
    try:
        diff = config_management.compare_versions(device, before["version_id"], after["version_id"])
    except (ValueError, OSError):
        return {"review": "unavailable_versions"}
    changes = diff["changes"]
    review = "unchanged"
    if changes:
        review = "description_only"
        for change in changes:
            if change["category"] != "interface" or change["operation"] != "modified":
                review = "competing_change"
                break
            # Preserve command order. Only description lines may differ.
            def operational_lines(side):
                return [r for r in change[side] if not r["command"].startswith("description ")]
            if operational_lines("before") != operational_lines("after"):
                review = "competing_change"
                break
    return {"review": review, "observations": [dict(before), dict(after)], **diff}


def removed_peer_binding(cfg, vrf, peer):
    """Match an explicit EOS remote-as binding in the incident peer's own VRF."""
    if cfg["review"] != "competing_change":
        return False
    scope = [] if vrf == "default" else ["vrf " + vrf]
    present = set()
    for change in cfg["changes"]:
        if change["category"] != "bgp":
            continue
        for side in ("before", "after"):
            for line in change.get(side) or []:
                if not isinstance(line, dict):
                    continue
                path = line["path"]
                if not path or not path[0].startswith("router bgp "):
                    continue
                words = line["command"].split()
                if (path[1:] == scope and len(words) == 4
                        and words[:3] == ["neighbor", peer, "remote-as"]
                        and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", words[3])):
                    present.add(side)
    return present == {"before"}


def build(db, anchor, visible):
    device, at = anchor["device"], anchor["stamp"]
    rows = [dict(r) for r in db.execute(
        "SELECT * FROM events WHERE device=? AND stamp BETWEEN ? AND ? ORDER BY stamp,id",
        (device, at - WINDOW, at + WINDOW))]
    candidates = [r for r in rows if r["kind"] == "interface_down"]
    matches = []
    for r in candidates:
        start = min(at, r["stamp"])
        match = physical_mapping(revision(db, start), anchor, r["port"], start, visible)
        if match:
            matches.append((r, match))
    # A flap that recovered before another down on the same port is a separate
    # episode. Prefer the closest preceding down over a later recurrence.
    preceding = [(r, m) for r, m in matches if r["stamp"] <= at]
    if preceding:
        matches = [preceding[-1]] if len({r["port"] for r, _ in preceding}) == 1 else []
    down, mapping = matches[0] if len(matches) == 1 else (None, None)
    if down is None and len(candidates) == 1:
        down = candidates[0]  # Display concurrent observations without asserting a mapping.
    session = [r for r in rows if (r["peer"], r["vrf"]) == (anchor["peer"], anchor["vrf"])
               and r["stamp"] > at]
    bgp_up = session[0] if session and session[0]["kind"] == "bgp_established" else None
    port_events = [r for r in rows if down and r["port"] == down["port"] and r["stamp"] > down["stamp"]]
    port_up = port_events[0] if port_events and port_events[0]["kind"] == "interface_up" else None
    primary = sorted((r for r in (down, anchor, port_up, bgp_up) if r), key=lambda r: (r["stamp"], r["id"]))
    first, last = primary[0]["stamp"], primary[-1]["stamp"]
    cfg = config_at(db, device, first, last)
    if removed_peer_binding(cfg, anchor["vrf"], anchor["peer"]):
        cfg["peer_assessment"] = (f'VRF {anchor["vrf"]} 邻居 {anchor["peer"]} 的显式 remote-as 配置在事前快照中存在，'
                                  '事后快照中未见。该差异是邻居中断的竞争解释，实际变更时刻及因果关系待查。')
    snapshot = revision(db, first)
    context = mapping_context(snapshot, anchor, down, first, mapping)
    names = {d["id"]: d["name"] for d in snapshot["devices"]} if snapshot else {}
    order = "uncertain"
    if down:
        delta = at - down["stamp"]
        bound = float(os.getenv("AIOPS_CLOCK_ERROR_MS", "3000")) / 1000
        if abs(delta) > 2 * max(0, bound):
            order = "interface_first" if delta > 0 else "bgp_first"
    witnesses = []
    refs = []
    if mapping:
        refs = [mapping["link"]["id"], mapping["route"]["id"]]
        witnesses = [dict(r) for r in db.execute(
            "SELECT * FROM events WHERE device=? AND port=? AND stamp BETWEEN ? AND ? ORDER BY stamp,id",
            (mapping["remote_device_id"], mapping["remote_port"], first - 5, last + 5))]
    evidence = [r["id"] for r in primary + witnesses] + refs
    evidence.extend(r["id"] for r in context["other_routes"])
    if "before" in cfg:
        evidence.extend([cfg["before"]["fingerprint"], cfg["after"]["fingerprint"]])
    return {"id": anchor["id"], "device_id": device, "neighbor": anchor["peer"], "vrf": anchor["vrf"],
            "mapping": "supported" if mapping else "unproven", "mapping_evidence_ids": refs,
            "local_port": down["port"] if down else None, "remote_port": mapping["remote_port"] if mapping else None,
            "order": order, "recovery": ("recovered" if port_up else "awaiting_interface") if bgp_up else "awaiting_bgp",
            "primary_timeline": [[r["id"], r["kind"], iso(r["stamp"])] for r in primary],
            "observations": primary, "corroborating_logs": witnesses, "topology": mapping,
            "mapping_context": context, "device_name": names.get(device, device),
            "config_review": cfg["review"], "config": cfg, "evidence_ids": list(dict.fromkeys(evidence))}
