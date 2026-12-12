from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import urllib.request
from dataclasses import asdict
from datetime import datetime

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, Query, Response
from pydantic import BaseModel, Field
from typing import Optional, Literal
from fastapi.responses import HTMLResponse, PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from .collector import Collector
from .config_api import router as config_router
from .firewall_api import router as firewall_router
from .business_flows import router as business_router
from .config_management import tracked_backup, get_schedule, apply_daily_schedule, restore_token
from . import config_watch
from .incidents import store as incident_store
from .incidents.api import router as incident_router
from .incidents.view import pages as incident_pages
from .inventory import load_inventory, inventory_status
from .inventory_runtime import InventoryRuntime, interval_seconds as inventory_refresh_interval
from .lifecycle import can_collect, policy as lifecycle_policy, prometheus_inventory
from .health import network_health, prometheus_health
from .health_view import HEALTH_PAGE
from .nautobot import NautobotClient, NautobotError
from .metrics import NAUTOBOT_SYNC_SUCCESS, NAUTOBOT_SYNC_LAST_SUCCESS, NAUTOBOT_SYNC_DURATION, NAUTOBOT_SYNC_UPDATED
from .panos_traffic import refresh_traffic, STORE as PA_TRAFFIC, INTERVAL as PA_TRAFFIC_INTERVAL, overlay_interfaces
from .panos_evidence import attach_policy, refresh_policy, policy_status, verify_flow
from .tools_view import TOOLS_PAGE
from .discovery_api import router as discovery_router
from .monitoring import router as monitoring_router
from .parser import normalize_mac
from .settings import load_settings
from .snapshots import collect_and_snapshot, compare_latest
from .topology import build_snapshot, find_path, load_layout, load_snapshot, save_layout, save_snapshot

settings = load_settings()
devices = load_inventory()
active_inventory_status = inventory_status()
collector = Collector(settings, devices)
inventory_runtime = InventoryRuntime(collector,active_inventory_status)
scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")
interface_sync_task: asyncio.Task[None] | None = None
interface_sync_status = {"status": "not_run", "last_attempt_at": None,
                         "last_success_at": None, "updated_interfaces": 0,
                         "failed_devices": [], "error": None}
logger = logging.getLogger(__name__)
MRTG_TELEMETRY_METRICS_URL = os.getenv("AIOPS_TELEGRAF_METRICS_URL", "http://telegraf:9273/metrics")
MRTG_TELEMETRY_CACHE: dict[tuple[str, str, str], tuple[float, float]] = {}

app = FastAPI(title="EVE AIOps Agent", version="0.1.0")
app.include_router(config_router(settings,lambda: apply_daily_schedule(scheduler,_config_backup_once)))
app.include_router(firewall_router(settings))
app.include_router(business_router())
app.include_router(discovery_router(settings,collector))


incidents_enabled = os.getenv("AIOPS_INCIDENTS_ENABLED", "").lower() == "true"
incident_archiver = None
if incidents_enabled:
    app.include_router(incident_pages())
    app.include_router(incident_router(lambda: collector.snapshot()[0]))


def _hour_minute(value: str) -> tuple[int, int]:
    hour, minute = value.split(":", maxsplit=1)
    return int(hour), int(minute)


async def _collect_loop_once() -> None:
    global interface_sync_task, incident_archiver
    await asyncio.to_thread(collector.collect_all)
    design = None
    if settings.nautobot_url and settings.nautobot_token:
        try:
            design = await asyncio.to_thread(
                NautobotClient(settings.nautobot_url, settings.nautobot_token, max(30.0, settings.nautobot_timeout_seconds)).topology
            )
        except NautobotError:
            # Runtime topology remains usable when Nautobot is temporarily down.
            design = None
    current,results=collector.snapshot()
    # Retain lifecycle nodes even if the Nautobot topology read fails. No
    # design links are inferred from inventory metadata or stale results.
    design = design or {}
    design_rows = {r['id']:r for r in design.get('devices',[])}
    design['devices'] = [{**design_rows.get(d.id,{}), 'id':d.id, 'name':d.name,
                          'host':d.host, 'site':d.site, 'role':d.role, 'platform':d.platform,
                          **lifecycle_policy(d)} for d in current]
    snapshot = await asyncio.to_thread(build_snapshot, results, design, load_snapshot())
    await asyncio.to_thread(save_snapshot, snapshot)
    if incidents_enabled:
        if incident_archiver is None or incident_archiver.done():
            incident_archiver = asyncio.create_task(_archive_incident_snapshot(snapshot))
        else:
            logger.warning("Incident archive busy: skipped revision %s", snapshot.observed_at)
    if settings.nautobot_url and settings.nautobot_token:
        if interface_sync_task is None or interface_sync_task.done():
            interface_sync_task = asyncio.create_task(_sync_interfaces_background())


async def _archive_incident_snapshot(snapshot):
    try:
        await asyncio.to_thread(incident_store.archive, snapshot)
    except Exception as exc:
        logger.error("Incident archive failed (%s)", type(exc).__name__)


async def _inventory_refresh_once() -> None:
    await asyncio.to_thread(inventory_runtime.refresh)


async def _sync_interfaces_background() -> None:
    started = time.time()
    interface_sync_status.update(status="running", last_attempt_at=started, error=None, failed_devices=[])
    try:
        updated = await asyncio.to_thread(
            NautobotClient(settings.nautobot_url or "", settings.nautobot_token or "", max(30.0, settings.nautobot_timeout_seconds)).sync_interface_states,
            list(collector.snapshot()[1].values()),
        )
        completed = time.time()
        interface_sync_status.update(status="ok", last_success_at=completed, updated_interfaces=updated)
        NAUTOBOT_SYNC_SUCCESS.set(1)
        NAUTOBOT_SYNC_LAST_SUCCESS.set(completed)
        NAUTOBOT_SYNC_UPDATED.set(updated)
    except Exception as exc:
        # Surface sink failures without stopping collection or exposing response payloads.
        updated = getattr(exc, "updated", 0)
        interface_sync_status.update(status="error", error=type(exc).__name__,
                                     updated_interfaces=updated, failed_devices=getattr(exc, "failed_devices", []))
        NAUTOBOT_SYNC_SUCCESS.set(0)
        NAUTOBOT_SYNC_UPDATED.set(updated)
        logger.warning("Nautobot interface sync failed (%s); %s interfaces updated", type(exc).__name__, updated)
    finally:
        NAUTOBOT_SYNC_DURATION.set(time.time() - started)


@app.get("/api/nautobot/sync")
def nautobot_sync_status() -> dict:
    return {**interface_sync_status, "enabled": bool(settings.nautobot_url and settings.nautobot_token)}


async def _pa_policy_once() -> None:
    await asyncio.to_thread(refresh_policy, settings)


async def _pa_traffic_once() -> None:
    await asyncio.to_thread(refresh_traffic, settings)


@app.get("/api/pa/interface-traffic")
def pa_interface_traffic() -> dict:
    return PA_TRAFFIC.snapshot()


async def _config_backup_once() -> None:
    try:
        plan=await asyncio.to_thread(get_schedule)
        if plan['enabled']:
            await asyncio.to_thread(tracked_backup,settings,plan['devices'],actor='scheduler',source='daily')
    except Exception as exc:
        logger.warning("Configuration backup failed (%s)", type(exc).__name__)


async def _config_watch_once() -> None:
    try:
        await asyncio.to_thread(config_watch.run_once, settings)
    except Exception as exc:
        logger.warning("Configuration watch failed (%s)", type(exc).__name__)


async def _snapshot_once() -> None:
    await asyncio.to_thread(collect_and_snapshot, settings, collector)


async def _compare_once() -> None:
    await asyncio.to_thread(compare_latest, settings)


@app.on_event("startup")
async def startup() -> None:
    if incidents_enabled:
        await asyncio.to_thread(incident_store.initialize)
    from .firewall_execution import recover_interrupted
    await asyncio.to_thread(recover_interrupted)
    from .discovery import recover as recover_discovery
    await asyncio.to_thread(recover_discovery)
    settings.snapshots_path.mkdir(parents=True, exist_ok=True)
    settings.reports_path.mkdir(parents=True, exist_ok=True)
    scheduler.add_job(_inventory_refresh_once,'interval',seconds=inventory_refresh_interval(),
                      id='inventory_refresh',replace_existing=True,max_instances=1,coalesce=True)
    scheduler.add_job(
        _collect_loop_once,
        "interval",
        seconds=settings.collector_interval_seconds,
        id="collect_metrics",
        replace_existing=True,
        next_run_time=datetime.now(),
    )

    snap_hour, snap_minute = _hour_minute(settings.snapshot_time)
    scheduler.add_job(
        _snapshot_once,
        "cron",
        hour=snap_hour,
        minute=snap_minute,
        id="daily_snapshot",
        replace_existing=True,
    )

    compare_hour, compare_minute = _hour_minute(settings.compare_time)
    scheduler.add_job(
        _compare_once,
        "cron",
        hour=compare_hour,
        minute=compare_minute,
        id="daily_compare",
        replace_existing=True,
    )
    scheduler.add_job(_pa_policy_once, "interval", seconds=300, id="collect_pa_policy",
                      replace_existing=True, max_instances=1, next_run_time=datetime.now())
    scheduler.add_job(_pa_traffic_once, "interval", seconds=PA_TRAFFIC_INTERVAL, id="collect_pa_traffic",
                      replace_existing=True, max_instances=1, next_run_time=datetime.now())
    await asyncio.to_thread(restore_token)
    apply_daily_schedule(scheduler,_config_backup_once)
    if config_watch.enabled():
        scheduler.add_job(_config_watch_once, "interval", seconds=config_watch.interval_seconds(),
                          id="config_watch", replace_existing=True, max_instances=1, coalesce=True,
                          next_run_time=datetime.now())
    scheduler.start()


@app.on_event("shutdown")
async def shutdown() -> None:
    scheduler.shutdown(wait=False)
    if incident_archiver:
        await incident_archiver


@app.get("/healthz", response_class=PlainTextResponse)
def healthz() -> str:
    return "ok"


@app.get("/metrics")
def prometheus_metrics() -> Response:
    return Response(generate_latest() + prometheus_health(health_score()) + prometheus_inventory(collector.snapshot()[0]), media_type=CONTENT_TYPE_LATEST)


@app.get("/api/inventory/status")
def active_inventory() -> dict:
    return inventory_runtime.snapshot()


@app.get("/api/health/score")
def health_score(site: str = "all") -> dict:
    current,results=collector.snapshot()
    return network_health(current, results, load_snapshot(), site,
                          ttl=int(os.getenv("AIOPS_TOPOLOGY_TTL_SECONDS", "600")))


app.include_router(monitoring_router(collector, health_score, inventory_runtime.snapshot, incidents_enabled))


@app.get("/health", response_class=HTMLResponse)
def health_page() -> str:
    return HEALTH_PAGE


@app.get("/state")
def structured_state() -> dict[str, object]:
    return {
        "devices": [
            {
                "name": result.device.name,
                "host": result.device.host,
                "role": result.device.role,
                "site": result.device.site,
                "ok": result.ok,
                "error": result.error,
                "duration_seconds": result.duration_seconds,
                "hardware": asdict(result.hardware),
                "hardware_components": [asdict(component) for component in result.hardware_components],
                "tcam_resources": [asdict(resource) for resource in result.tcam_resources],
                "resources": asdict(result.resources),
                "firewall_metrics": result.firewall_metrics,
                "id": result.device.id,
                "routes": result.routes,
                "collected_at": result.collected_at,
                "dataset_status": result.dataset_status,
                "interfaces": overlay_interfaces(result.device, result.interfaces),
                "mac_table": [asdict(entry) for entry in result.mac_table],
                "arp_table": [asdict(entry) for entry in result.arp_table],
                "lldp_neighbors": [asdict(neighbor) for neighbor in result.lldp_neighbors],
                "route_summary": [asdict(entry) for entry in result.route_summary],
                "bgp": [asdict(neighbor) for neighbor in result.bgp],
                "ospf": [asdict(neighbor) for neighbor in result.ospf],
                "vxlan": [asdict(peer) for peer in result.nve],
                "structured_commands": sorted(result.structured_outputs.keys()),
            }
            for result in sorted(collector.snapshot()[1].values(), key=lambda item: item.device.name)
        ]
    }


@app.get("/api/devices")
def devices_api() -> list[dict[str, object]]:
    """Current inventory, including administratively paused and pending assets."""
    devices, results = collector.snapshot()
    rows = []
    for device in sorted(devices,key=lambda d:d.name):
        result = results.get(device.name)
        lifecycle = lifecycle_policy(device)
        rows.append(dict(device=device.name,id=device.id,host=device.host,role=device.role,site=device.site,
                         up=result.ok if result else None,
                         error=result.error if result else ('not_collected' if lifecycle['monitoring_enabled'] else 'administratively_disabled'),
                         duration_seconds=result.duration_seconds if result else None,**lifecycle))
    return rows


@app.get("/api/interfaces")
def interfaces_api(
    device: str | None = Query(default=None),
    state: str = Query(default="all", pattern="^(all|up|down)$"),
) -> list[dict[str, object]]:
    """Return interface state without requiring a device login."""
    rows: list[dict[str, object]] = []
    for result in collector.snapshot()[1].values():
        if device and result.device.name != device:
            continue
        for interface in result.interfaces:
            oper_up = interface.get("oper_up")
            if state == "up" and oper_up is not True:
                continue
            if state == "down" and oper_up is not False:
                continue
            rows.append(
                {
                    "device": result.device.name,
                    "host": result.device.host,
                    "role": result.device.role,
                    "site": result.device.site,
                    "interface": interface.get("name"),
                    "admin_up": interface.get("admin_up"),
                    "oper_up": oper_up,
                    "description": interface.get("description", ""),
                    "speed_bps": interface.get("speed_bps"),
                    "device_up": result.ok,
                    "collection_error": result.error,
                }
            )
    return sorted(rows, key=lambda item: (str(item["device"]), str(item["interface"])))


@app.post("/collect", response_class=PlainTextResponse)
async def collect_now() -> str:
    await _collect_loop_once()
    return "collection complete"


@app.post("/snapshot", response_class=PlainTextResponse)
async def snapshot_now() -> str:
    path = await asyncio.to_thread(collect_and_snapshot, settings, collector)
    return f"snapshot written: {path}"


@app.post("/compare", response_class=PlainTextResponse)
async def compare_now() -> str:
    path = await asyncio.to_thread(compare_latest, settings)
    return f"report written: {path}" if path else "not enough snapshots to compare"


@app.get("/tools", response_class=HTMLResponse)
def tools_view() -> str:
    return TOOLS_PAGE


@app.get("/topology", response_class=HTMLResponse)
def topology_view() -> str:
    """Render the normalized topology snapshot as a browser graph."""
    return """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>AI Networking Topology</title>
<style>
body{margin:0;background:#f5f7fa;color:#17202a;font:14px system-ui,sans-serif}header{padding:16px 22px;background:#17202a;color:#fff;display:flex;justify-content:space-between;align-items:center}h1{font-size:20px;margin:0}button{padding:8px 14px;border:0;border-radius:5px;background:#2f80ed;color:#fff;cursor:pointer}main{padding:16px}.meta{margin-bottom:10px;color:#52606d}.legend{display:flex;gap:14px;margin:8px 0}.legend span:before{content:"";display:inline-block;width:11px;height:11px;border-radius:50%;margin-right:5px;background:#27ae60}.legend .down:before{background:#eb5757}.legend .unknown:before{background:#f2c94c}svg{width:100%;height:calc(100vh - 145px);min-height:500px;background:#fff;border:1px solid #d9e2ec;border-radius:8px}.link{stroke:#9aa5b1;stroke-width:2}.link.evpn{stroke:#9b51e0;stroke-dasharray:7 5}.node{stroke:#fff;stroke-width:2}.node.selected{stroke:#2f80ed;stroke-width:5}.label{font-size:12px;fill:#17202a;text-anchor:middle}.iface{font-size:10px;fill:#52606d;text-anchor:middle}.link-label{font-size:10px;fill:#34495e;text-anchor:middle;paint-order:stroke;stroke:#fff;stroke-width:4px}.empty{padding:40px;text-align:center;color:#52606d}
</style></head><body><header><h1>AI Networking Topology</h1><div><button onclick="load()">Refresh</button> <button onclick="savePositions()">Save layout</button></div></header><main><div id="meta" class="meta">Loading...</div><label style="display:inline-flex;gap:6px;align-items:center;margin-bottom:8px"><input id="showInterfaces" type="checkbox" checked onchange="render()"> Show interface labels</label><div id="deviceInfo" class="meta" style="min-height:20px"></div><div class="legend"><span>Device up</span><span class="down">Device down</span><span class="unknown">Design only / not collected</span></div><svg id="graph" viewBox="0 0 1200 700" preserveAspectRatio="xMidYMid meet"></svg></main>
<script>
let topology={nodes:[],links:[],positions:{},observedAt:''}, dragged=null, selected=new Set(), selecting=null, raf=0;
async function load(){
  const meta=document.getElementById('meta'),svg=document.getElementById('graph');
  try { const response=await fetch('/api/topology',{cache:'no-store'}), data=await response.json();
    if(data.status!=='ok'){meta.textContent='Topology snapshot unavailable';return;}
    // Manual data refresh preserves the positions currently being edited.
    if(dragged||selecting)return;
    const positions=Object.fromEntries((data.devices||[]).map(node=>[node.name,topology.positions[node.name]||data.layout?.[node.name]]));
    topology={nodes:data.devices||[],links:(data.links||[]).filter(link=>link.type==='physical'&&link.confirmation==='confirmed'&&link.freshness==='fresh'),positions,observedAt:data.observed_at||''};
    const cols=Math.max(1,Math.ceil(Math.sqrt(topology.nodes.length))),dx=1100/cols,dy=500/Math.max(1,Math.ceil(topology.nodes.length/cols));
    topology.nodes.forEach((node,i)=>{topology.positions[node.name] ||= {x:60+(i%cols)*dx,y:110+Math.floor(i/cols)*dy};});
    selected=new Set([...selected].filter(name=>Object.hasOwn(topology.positions,name)));
    render(); meta.textContent=`${topology.nodes.length} devices · ${topology.links.length} confirmed links · ${(data.links||[]).filter(l=>l.confirmation!=='confirmed').length} candidates (hidden) · observed ${topology.observedAt}`;
  } catch(error){meta.textContent='Failed to load topology: '+error;}
}
function render(){
  const svg=document.getElementById('graph'), p=topology.positions, escv=esc; let out='';
  topology.links.forEach((link,i)=>{const a=p[link.from],b=p[link.to];if(!a||!b)return;const label=(link.local_interface||'?')+' ↔ '+(link.remote_interface||'?');const showIf=document.getElementById('showInterfaces')?.checked!==false;out+=`<line data-link="${i}" class="link ${link.type==='evpn_vxlan'?'evpn':''}" x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}"/><text class="link-label" style="display:${showIf?'block':'none'}" x="${(a.x+b.x)/2}" y="${(a.y+b.y)/2-5}">${escv(label)}</text><title>${escv(link.from)}:${escv(link.local_interface||'')} → ${escv(link.to)}:${escv(link.remote_interface||'')} (${escv(link.type||'link')})</title>`;});
  topology.nodes.forEach(node=>{const q=p[node.name],color=node.up===true&&node.freshness==='fresh'?'#27ae60':node.up===true||node.error==='not_collected'?'#f2c94c':'#eb5757';out+=`<g data-node="${escv(node.name)}"><circle class="node ${selected.has(node.name)?'selected':''}" cx="${q.x}" cy="${q.y}" r="22" fill="${color}"/><text class="label" x="${q.x}" y="${q.y+42}">${escv(node.name)}</text><text class="iface" x="${q.x}" y="${q.y+57}">${escv(node.role||'')} · ${escv(node.site||'')}</text><title>${escv(node.name)}\n${node.up?'up':'down'}${node.error?' · '+escv(node.error):''}</title></g>`;});
  svg.innerHTML=out;
  svg.querySelectorAll('[data-node]').forEach(group=>{group.addEventListener('pointerdown',startDrag);group.addEventListener('pointerenter',()=>showInfo(group.dataset.node));group.addEventListener('pointerleave',()=>{document.getElementById('deviceInfo').textContent='';});});
}
function updateVisuals(){
  const svg=document.getElementById('graph'), p=topology.positions;
  svg.querySelectorAll('[data-node]').forEach(group=>{const q=p[group.dataset.node];group.querySelector('circle').setAttribute('cx',q.x);group.querySelector('circle').setAttribute('cy',q.y);group.querySelector('.label').setAttribute('x',q.x);group.querySelector('.label').setAttribute('y',q.y+42);group.querySelector('.iface').setAttribute('x',q.x);group.querySelector('.iface').setAttribute('y',q.y+57);});
  svg.querySelectorAll('.link-label').forEach(label=>{const link=topology.links[Number(label.dataset.link||0)],a=p[link.from],b=p[link.to];if(a&&b){label.setAttribute('x',(a.x+b.x)/2);label.setAttribute('y',(a.y+b.y)/2-5);}});svg.querySelectorAll('[data-link]').forEach(line=>{const link=topology.links[Number(line.dataset.link)],a=p[link.from],b=p[link.to];if(a&&b){line.setAttribute('x1',a.x);line.setAttribute('y1',a.y);line.setAttribute('x2',b.x);line.setAttribute('y2',b.y);}});
}
function startDrag(event){event.preventDefault();event.stopPropagation();const name=event.currentTarget.dataset.node;if(!selected.has(name)){selected.clear();selected.add(name);render();}const svg=document.getElementById('graph'),box=svg.getBoundingClientRect();dragged={name,pointerId:event.pointerId,lastX:event.clientX,lastY:event.clientY,box};event.currentTarget.setPointerCapture(event.pointerId);event.currentTarget.addEventListener('pointermove',drag);event.currentTarget.addEventListener('pointerup',endDrag,{once:true});event.currentTarget.addEventListener('pointercancel',endDrag,{once:true});}
function showInfo(name){const n=topology.nodes.find(x=>x.name===name);if(n)document.getElementById('deviceInfo').textContent=`${n.name} · ${n.host||'-'} · ${n.platform||'-'} · ${n.role||'-'} · ${n.site||'-'} · ${n.up?(n.freshness==='fresh'?'UP':'STALE'):'DOWN'} · last success ${n.last_success_at||'-'}${n.error?' · '+n.error:''}`;}
function startBox(event){if(event.target.closest('[data-node]'))return;const svg=document.getElementById('graph'),box=svg.getBoundingClientRect();selecting={x:(event.clientX-box.left)*1200/box.width,y:(event.clientY-box.top)*700/box.height,box};svg.setPointerCapture(event.pointerId);svg.addEventListener('pointermove',boxMove);svg.addEventListener('pointerup',endBox,{once:true});}
function boxMove(event){if(!selecting)return;const r=document.getElementById('graph').getBoundingClientRect(),x=(event.clientX-r.left)*1200/r.width,y=(event.clientY-r.top)*700/r.height;const x1=Math.min(selecting.x,x),x2=Math.max(selecting.x,x),y1=Math.min(selecting.y,y),y2=Math.max(selecting.y,y);selected.clear();topology.nodes.forEach(n=>{const q=topology.positions[n.name];if(q.x>=x1&&q.x<=x2&&q.y>=y1&&q.y<=y2)selected.add(n.name);});render();}
function endBox(){selecting=null;}
function drag(event){if(!dragged||event.pointerId!==dragged.pointerId)return;const svg=document.getElementById('graph'),box=svg.getBoundingClientRect();const dx=(event.clientX-dragged.lastX)*1200/box.width,dy=(event.clientY-dragged.lastY)*700/box.height;selected.forEach(n=>{const q=topology.positions[n];q.x=Math.max(25,Math.min(1175,q.x+dx));q.y=Math.max(25,Math.min(675,q.y+dy));});dragged.lastX=event.clientX;dragged.lastY=event.clientY;if(!raf)raf=requestAnimationFrame(()=>{updateVisuals();raf=0;});}
function endDrag(){dragged=null;}
async function savePositions(){const response=await fetch('/api/topology/layout',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(topology.positions)});document.getElementById('meta').textContent=response.ok?'Layout saved':'Failed to save layout';}
function esc(value){return String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
document.getElementById('graph').addEventListener('pointerdown',startBox);load();
</script></body></html>"""


@app.get("/tools/mac")
def mac_lookup(query: str, device: str = "all", vrf: str = "all") -> dict[str, object]:
    return _lookup_mac(query, device_filter=device, vrf_filter=vrf)


@app.get("/api/topology")
def topology_api() -> dict[str, object]:
    """Return the persisted normalized topology v1 snapshot."""
    snapshot = load_snapshot()
    if snapshot is None:
        return {"status": "unavailable", "devices": [], "interfaces": [], "links": [], "endpoints": []}
    return {"status": "ok", "observed_at": snapshot.observed_at, "devices": snapshot.devices,
            "interfaces": snapshot.interfaces, "links": snapshot.links, "endpoints": snapshot.endpoints,
            "layout": load_layout(), "schema_version": snapshot.schema_version,
            "vrfs": snapshot.vrfs, "routes": snapshot.routes, "warnings": snapshot.warnings}


@app.get("/api/topology/layout")
def topology_layout_get() -> dict[str, object]:
    return {"layout": load_layout()}


@app.put("/api/topology/layout")
def topology_layout_put(payload: dict[str, dict[str, float]]) -> dict[str, object]:
    layout = {str(name): {"x": float(value["x"]), "y": float(value["y"])} for name, value in payload.items()
              if isinstance(value, dict) and "x" in value and "y" in value}
    save_layout(layout)
    return {"status": "ok", "layout": layout}


@app.get("/tools/path")
@app.get("/api/path")
def normalized_path_lookup(src: str, dst: str, vrf: str = "all",
                           src_device: str = "all", dst_device: str = "all",
                           src_vrf: str = "all", dst_vrf: str = "all",
                           site: str = "all",
                           analysis: str = Query("routing", pattern="^(routing|flow)$"),
                           protocol: str = Query("any", pattern="^(any|tcp|udp|icmp|icmpv6)$"),
                           source_port: Optional[int] = Query(None, ge=0, le=65535),
                           destination_port: Optional[int] = Query(None, ge=0, le=65535),
                           application: Optional[str] = Query(None, max_length=128),
                           ingress_interface: Optional[str] = Query(None, max_length=128),
                           mode: str = Query("auto", pattern="^(auto|physical|routed)$")) -> dict[str, object]:
    """Shared engine; new-connection analysis is explicit and legacy routing remains valid."""
    snapshot = load_snapshot()
    if snapshot is None:
        return {"status": "unavailable", "source": {}, "destination": {}, "path": [], "paths": [],
                "warnings": ["topology snapshot is not available"]}
    if analysis == "flow":
        snapshot = attach_policy(snapshot)
    return find_path(snapshot, src, dst, vrf, src_device=src_device, dst_device=dst_device,
                     src_vrf=src_vrf, dst_vrf=dst_vrf, mode=mode, site=site, analysis=analysis,
                     protocol=protocol, source_port=source_port, destination_port=destination_port,
                     application=application, ingress_interface=ingress_interface)


class FlowInput(BaseModel):
    source_ip: str = Field(max_length=64)
    destination_ip: str = Field(max_length=64)
    protocol: Literal["tcp", "udp", "icmp", "icmpv6"]
    source_port: Optional[int] = Field(default=None, ge=0, le=65535)
    destination_port: Optional[int] = Field(default=None, ge=0, le=65535)
    application: Optional[str] = Field(default=None, max_length=128)


class PAVerifyRequest(BaseModel):
    device_id: str = Field(max_length=64)
    flow: FlowInput
    ingress: str = Field(max_length=128)
    vsys: str = Field(max_length=128)
    from_zone: str = Field(max_length=128)
    to_zone: str = Field(max_length=128)
    original_to_zone: str = Field(max_length=128)
    config_digest: str = Field(max_length=64)


@app.get("/api/pa/policy-status")
def pa_policy_status() -> dict:
    return policy_status()


@app.post("/api/pa/verify")
async def pa_verify(request: PAVerifyRequest) -> dict:
    return await asyncio.to_thread(verify_flow, settings, request.model_dump())


@app.get("/api/routes")
def routes_api(device: str = "all", vrf: str = "all", prefix: str = "all", site: str = "all") -> dict[str, object]:
    snapshot = load_snapshot()
    if snapshot is None:
        return {"status": "unavailable", "routes": []}
    allowed = {d["id"] for d in snapshot.devices if site == "all" or d.get("site") == site}
    rows = [r for r in snapshot.routes
            if r["device_id"] in allowed and (device == "all" or device in {r["device"], r["device_id"]})
            and (vrf == "all" or vrf in {r["vrf"], r["vrf_id"]})
            and (prefix == "all" or prefix == r["prefix"])]
    return {"status": "ok", "observed_at": snapshot.observed_at, "routes": rows}


@app.get("/api/topology/anomalies")
def topology_anomalies() -> dict[str, object]:
    """Expose actionable topology freshness and link/interface anomalies."""
    snapshot = load_snapshot()
    if snapshot is None:
        return {"status": "unavailable", "anomalies": ["topology snapshot is not available"]}
    anomalies: list[dict[str, object]] = []
    for device in snapshot.devices:
        if not device.get("up"):
            anomalies.append({"type": "device_down", "device": device.get("name"), "detail": device.get("error")})
    for interface in snapshot.interfaces:
        if interface.get("admin_up") and interface.get("oper_up") is False:
            anomalies.append({"type": "interface_down", "device": interface.get("device"), "interface": interface.get("name")})
    for link in snapshot.links:
        if link.get("confirmation") != "confirmed" or link.get("freshness") != "fresh":
            anomalies.append({"type": "unconfirmed_link" if link.get("confirmation") != "confirmed" else "stale_link",
                              "link_id": link["id"], "from": link["from"], "to": link["to"]})
    return {"status": "ok", "observed_at": snapshot.observed_at, "anomalies": anomalies, "warnings": snapshot.warnings}


@app.get("/tools/options")
def tools_options(site: str = "all") -> dict[str, object]:
    snapshot = load_snapshot()
    inventory = snapshot.devices if snapshot else [asdict(d) for d in collector.snapshot()[0]]
    selected = [d for d in inventory if site == "all" or d.get("site") == site]
    ids = {d.get("id") for d in selected}
    return {
        "devices": sorted(d["name"] for d in selected),
        "sites": sorted({d["site"] for d in inventory if d.get("site")}),
        "vrfs": sorted({v["name"] for v in snapshot.vrfs if v["name"] != "unknown" and v["device_id"] in ids}) if snapshot else [],
    }


def _lookup_mac(query: str, device_filter: str = "all", vrf_filter: str = "all") -> dict[str, object]:
    resolved = _resolve_endpoint(query, device_filter=device_filter, vrf_filter=vrf_filter)
    matches = resolved.get("mac_matches", [])
    arp_matches = resolved.get("arp_matches", [])
    clf_matches = [match for match in matches if match.get("role") == "clf"]
    return {
        "query": query,
        "normalized_query": resolved.get("mac") or query,
        "resolved_ip": resolved.get("ip"),
        "resolved_mac": resolved.get("mac"),
        "device_filter": _normalize_filter(device_filter),
        "vrf_filter": _normalize_filter(vrf_filter),
        "found": bool(matches or arp_matches),
        "clf_matches": clf_matches,
        "local_matches": [match for match in matches if match.get("location_type") == "local"],
        "overlay_matches": [match for match in matches if match.get("location_type") == "overlay"],
        "all_matches": matches,
        "arp_matches": arp_matches,
    }


def _resolve_endpoint(query: str, device_filter: str = "all", vrf_filter: str = "all") -> dict[str, object]:
    query = query.strip()
    normalized_device_filter = _normalize_filter(device_filter)
    normalized_vrf_filter = _normalize_filter(vrf_filter)
    ip = query if _is_ip(query) else ""
    mac = ""
    arp_matches: list[dict[str, object]] = []

    if ip:
        for result in _filtered_results(normalized_device_filter):
            for entry in result.arp_table:
                if entry.ip == ip and _matches_filter(entry.vrf, normalized_vrf_filter):
                    mac = entry.mac
                    arp_matches.append(
                        {
                            "device": result.device.name,
                            "role": result.device.role,
                            "site": result.device.site,
                            **asdict(entry),
                        }
                    )
    else:
        mac = normalize_mac(query)
        for result in _filtered_results(normalized_device_filter):
            for entry in result.arp_table:
                if entry.mac == mac:
                    arp_matches.append(
                        {
                            "device": result.device.name,
                            "role": result.device.role,
                            "site": result.device.site,
                            **asdict(entry),
                        }
                    )

    mac_matches: list[dict[str, object]] = []
    if mac:
        for result in _filtered_results(normalized_device_filter):
            for entry in result.mac_table:
                if entry.mac == mac:
                    mac_matches.append(
                        {
                            "device": result.device.name,
                            "role": result.device.role,
                            "site": result.device.site,
                            "location_type": _mac_location_type(entry.port),
                            **asdict(entry),
                        }
                    )

    return {
        "query": query,
        "device_filter": normalized_device_filter,
        "vrf_filter": normalized_vrf_filter,
        "ip": ip or None,
        "mac": mac or None,
        "arp_matches": sorted(arp_matches, key=lambda item: (item.get("vrf") != "TENANT", item["site"], item["device"], item["ip"])),
        "mac_matches": sorted(mac_matches, key=lambda item: (item["location_type"] != "local", item["site"], item["device"], item["vlan"])),
    }


def _filtered_results(device_filter: str):
    for result in collector.snapshot()[1].values():
        if _matches_filter(result.device.name, device_filter):
            yield result


def _normalize_filter(value: str | None) -> str:
    value = (value or "all").strip()
    return value if value else "all"


def _matches_filter(value: object, selected: str) -> bool:
    return selected == "all" or str(value) == selected


def _mac_location_type(port: str) -> str:
    normalized = port.lower()
    if normalized.startswith(("vx", "vxlan")):
        return "overlay"
    if normalized == "cpu":
        return "control_plane"
    return "local"


def _is_ip(value: str) -> bool:
    parts = value.split(".")
    if len(parts) != 4:
        return False
    try:
        return all(0 <= int(part) <= 255 for part in parts)
    except ValueError:
        return False


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    rows = []
    for device in collector.snapshot()[0]:
        result = collector.snapshot()[1].get(device.name)
        status = "unknown"
        detail = "collection has not run yet"
        if result:
            status = "up" if result.ok else "down"
            detail = result.error or f"{result.duration_seconds:.1f}s"
        rows.append(
            f"<tr><td>{device.site}</td><td>{device.role}</td><td>{device.name}</td>"
            f"<td>{device.host}</td><td class='{status}'>{status}</td><td>{detail}</td></tr>"
        )

    return f"""
<!doctype html>
<html>
<head>
  <title>EVE AIOps Agent</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 32px; color: #17202a; }}
    a {{ color: #075985; }}
    table {{ border-collapse: collapse; width: 100%; margin-top: 20px; }}
    th, td {{ border-bottom: 1px solid #d7dee8; padding: 10px; text-align: left; }}
    th {{ background: #f4f7fb; }}
    .up {{ color: #137333; font-weight: 700; }}
    .down {{ color: #b42318; font-weight: 700; }}
    .unknown {{ color: #6b7280; font-weight: 700; }}
  </style>
</head>
<body>
  <h1>EVE AIOps Agent</h1>
  <p><a href="/mrtg">MRTG-style interface view</a> | <a href="/metrics">Prometheus metrics</a></p>
  <table>
    <thead><tr><th>Site</th><th>Role</th><th>Device</th><th>Host</th><th>Status</th><th>Detail</th></tr></thead>
    <tbody>{''.join(rows)}</tbody>
  </table>
</body>
</html>
"""


@app.get("/mrtg", response_class=HTMLResponse)
def mrtg_view() -> str:
    return """
<!doctype html>
<html>
<head>
  <title>MRTG Interface View</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>
    :root {
      color-scheme: light;
      --text: #17202a;
      --muted: #64748b;
      --line: #d7dee8;
      --panel: #ffffff;
      --bg: #f6f8fb;
      --green: #17803d;
      --blue: #2563eb;
      --red: #b42318;
      --yellow: #b7791f;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }
    header {
      position: sticky;
      top: 0;
      z-index: 3;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      padding: 18px 24px;
      background: rgba(255, 255, 255, 0.94);
      border-bottom: 1px solid var(--line);
      backdrop-filter: blur(10px);
    }
    h1 {
      margin: 0;
      font-size: 20px;
      font-weight: 700;
      letter-spacing: 0;
    }
    .toolbar {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
    }
    select, button {
      height: 34px;
      border: 1px solid #cbd5e1;
      background: #fff;
      border-radius: 6px;
      padding: 0 10px;
      color: var(--text);
      font: inherit;
    }
    button { cursor: pointer; }
    main {
      padding: 20px 24px 28px;
    }
    .statusbar {
      display: flex;
      justify-content: space-between;
      gap: 16px;
      color: var(--muted);
      font-size: 13px;
      margin-bottom: 16px;
    }
    .legend {
      display: flex;
      gap: 14px;
      align-items: center;
      flex-wrap: wrap;
    }
    .legend span {
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }
    .dot {
      width: 10px;
      height: 10px;
      border-radius: 50%;
      display: inline-block;
    }
    .grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(420px, 1fr));
      gap: 16px;
    }
    .chart {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      overflow: hidden;
      box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
    }
    .chart-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 12px 14px;
      border-bottom: 1px solid var(--line);
    }
    .title {
      min-width: 0;
      font-weight: 700;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .meta {
      display: flex;
      align-items: center;
      gap: 10px;
      color: var(--muted);
      font-size: 12px;
      white-space: nowrap;
    }
    .state {
      border-radius: 999px;
      padding: 2px 8px;
      font-weight: 700;
      color: #fff;
    }
    .state.up { background: var(--green); }
    .state.down { background: var(--red); }
    canvas {
      display: block;
      width: 100%;
      height: 220px;
    }
    .empty {
      padding: 48px 24px;
      color: var(--muted);
      text-align: center;
      background: #fff;
      border: 1px solid var(--line);
      border-radius: 8px;
    }
    @media (max-width: 640px) {
      header { align-items: flex-start; flex-direction: column; }
      main { padding: 14px; }
      .grid { grid-template-columns: 1fr; }
      canvas { height: 190px; }
    }
  </style>
</head>
<body>
  <header>
    <h1>MRTG Interface View</h1>
    <div class="toolbar">
      <select id="deviceFilter" aria-label="Device"></select>
      <button id="clearHistory" type="button">Clear History</button>
    </div>
  </header>
  <main>
    <div class="statusbar">
      <div id="summary">Loading...</div>
      <div class="legend">
        <span><i class="dot" style="background: var(--green)"></i>RX</span>
        <span><i class="dot" style="background: var(--blue)"></i>TX</span>
        <span><i class="dot" style="background: var(--red)"></i>Down</span>
      </div>
    </div>
    <section id="charts" class="grid"></section>
  </main>
  <script>
    const HISTORY_KEY = "eve-aiops-mrtg-history-v2";
    const MAX_POINTS = 120;
    const REFRESH_MS = 10000;
    const state = {
      samples: loadHistory(),
      latest: [],
      filter: localStorage.getItem("eve-aiops-mrtg-device") || "all",
    };

    const charts = document.getElementById("charts");
    const summary = document.getElementById("summary");
    const deviceFilter = document.getElementById("deviceFilter");
    document.getElementById("clearHistory").addEventListener("click", () => {
      state.samples = {};
      localStorage.removeItem(HISTORY_KEY);
      render();
    });
    deviceFilter.addEventListener("change", () => {
      state.filter = deviceFilter.value;
      localStorage.setItem("eve-aiops-mrtg-device", state.filter);
      render();
    });

    async function refresh() {
      try {
        const response = await fetch("/mrtg/data", { cache: "no-store" });
        const payload = await response.json();
        state.latest = payload.interfaces || [];
        mergeSamples(payload.timestamp, state.latest);
        saveHistory();
        updateDeviceFilter();
        render();
      } catch (error) {
        summary.textContent = "Unable to load interface data";
      }
    }

    function mergeSamples(timestamp, interfaces) {
      for (const item of interfaces) {
        const key = item.device + "::" + item.interface;
        if (!state.samples[key]) state.samples[key] = [];
        const points = state.samples[key];
        const last = points[points.length - 1];
        if (!last || last.t !== timestamp) {
          points.push({
            t: timestamp,
            rx: Number(item.rx_bps || 0),
            tx: Number(item.tx_bps || 0),
            up: Boolean(item.oper_up),
          });
          if (points.length > MAX_POINTS) points.splice(0, points.length - MAX_POINTS);
        }
      }
    }

    function updateDeviceFilter() {
      const devices = Array.from(new Set(state.latest.map(item => item.device))).sort();
      const current = deviceFilter.value || state.filter;
      deviceFilter.innerHTML = "";
      deviceFilter.append(new Option("All devices", "all"));
      for (const device of devices) deviceFilter.append(new Option(device, device));
      deviceFilter.value = devices.includes(current) ? current : "all";
      state.filter = deviceFilter.value;
    }

    function render() {
      const items = state.latest
        .filter(item => state.filter === "all" || item.device === state.filter)
        .sort((a, b) => (a.device + a.interface).localeCompare(b.device + b.interface));
      summary.textContent = `${items.length} interfaces, last refresh ${new Date().toLocaleTimeString()}`;
      charts.innerHTML = "";
      if (!items.length) {
        const empty = document.createElement("div");
        empty.className = "empty";
        empty.textContent = "No interface samples yet";
        charts.append(empty);
        return;
      }
      for (const item of items) {
        const key = item.device + "::" + item.interface;
        const card = document.createElement("article");
        card.className = "chart";
        card.innerHTML = `
          <div class="chart-head">
            <div class="title" title="${escapeHtml(item.device)} ${escapeHtml(item.interface)}">
              ${escapeHtml(item.device)} / ${escapeHtml(item.interface)}
            </div>
            <div class="meta">
              <span>RX ${formatBps(item.rx_bps)}</span>
              <span>TX ${formatBps(item.tx_bps)}</span>
              <span>${escapeHtml(item.traffic_source || "unknown")}</span>
              <span class="state ${item.oper_up ? "up" : "down"}">${item.oper_up ? "up" : "down"}</span>
            </div>
          </div>
          <canvas></canvas>
        `;
        charts.append(card);
        drawChart(card.querySelector("canvas"), state.samples[key] || []);
      }
    }

    function drawChart(canvas, points) {
      const scale = window.devicePixelRatio || 1;
      const rect = canvas.getBoundingClientRect();
      canvas.width = Math.max(1, Math.floor(rect.width * scale));
      canvas.height = Math.max(1, Math.floor(rect.height * scale));
      const ctx = canvas.getContext("2d");
      ctx.scale(scale, scale);
      const width = rect.width;
      const height = rect.height;
      const pad = { top: 18, right: 18, bottom: 28, left: 58 };
      const plotW = width - pad.left - pad.right;
      const plotH = height - pad.top - pad.bottom;
      const max = Math.max(1, ...points.flatMap(p => [p.rx, p.tx]));

      ctx.clearRect(0, 0, width, height);
      ctx.fillStyle = "#ffffff";
      ctx.fillRect(0, 0, width, height);

      ctx.strokeStyle = "#e2e8f0";
      ctx.lineWidth = 1;
      ctx.font = "12px -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif";
      ctx.fillStyle = "#64748b";
      for (let i = 0; i <= 4; i++) {
        const y = pad.top + (plotH / 4) * i;
        ctx.beginPath();
        ctx.moveTo(pad.left, y);
        ctx.lineTo(width - pad.right, y);
        ctx.stroke();
        ctx.fillText(formatBps(max * (1 - i / 4)), 10, y + 4);
      }

      drawSeries(ctx, points, "rx", "#17803d", pad, plotW, plotH, max);
      drawSeries(ctx, points, "tx", "#2563eb", pad, plotW, plotH, max);

      ctx.strokeStyle = "#94a3b8";
      ctx.beginPath();
      ctx.moveTo(pad.left, pad.top);
      ctx.lineTo(pad.left, height - pad.bottom);
      ctx.lineTo(width - pad.right, height - pad.bottom);
      ctx.stroke();
    }

    function drawSeries(ctx, points, field, color, pad, plotW, plotH, max) {
      if (!points.length) return;
      ctx.strokeStyle = color;
      ctx.lineWidth = 2;
      ctx.beginPath();
      points.forEach((point, index) => {
        const x = pad.left + (points.length === 1 ? plotW : (plotW * index) / (points.length - 1));
        const y = pad.top + plotH - (Math.max(0, point[field]) / max) * plotH;
        if (index === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.stroke();
    }

    function formatBps(value) {
      const num = Number(value || 0);
      if (num >= 1000000000) return (num / 1000000000).toFixed(2) + " Gbps";
      if (num >= 1000000) return (num / 1000000).toFixed(2) + " Mbps";
      if (num >= 1000) return (num / 1000).toFixed(2) + " Kbps";
      return Math.round(num) + " bps";
    }

    function escapeHtml(value) {
      return String(value).replace(/[&<>"']/g, ch => ({
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#39;",
      }[ch]));
    }

    function loadHistory() {
      try {
        return JSON.parse(localStorage.getItem(HISTORY_KEY) || "{}");
      } catch {
        return {};
      }
    }

    function saveHistory() {
      localStorage.setItem(HISTORY_KEY, JSON.stringify(state.samples));
    }

    refresh();
    setInterval(refresh, REFRESH_MS);
    window.addEventListener("resize", render);
  </script>
</body>
</html>
"""


@app.get("/mrtg/data")
def mrtg_data() -> dict[str, object]:
    interfaces = []
    telemetry_rates = _mrtg_telemetry_rates()
    for result in sorted(collector.snapshot()[1].values(), key=lambda item: item.device.name):
        for iface in result.interfaces:
            telemetry = telemetry_rates.get((result.device.name, str(iface["name"])))
            interfaces.append(
                {
                    "device": result.device.name,
                    "interface": iface["name"],
                    "admin_up": bool(iface["admin_up"]),
                    "oper_up": bool(iface["oper_up"]),
                    "rx_bps": float(telemetry.get("rx_bps") if telemetry else iface["rx_bps"] or 0),
                    "tx_bps": float(telemetry.get("tx_bps") if telemetry else iface["tx_bps"] or 0),
                    "traffic_source": "telemetry" if telemetry else "agent",
                }
            )
    return {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "interfaces": interfaces,
    }


def _mrtg_telemetry_rates() -> dict[tuple[str, str], dict[str, float]]:
    host_to_device = {device.host: device.name for device in collector.snapshot()[0]}
    counters: dict[tuple[str, str, str], float] = {}
    now = time.time()
    try:
        with urllib.request.urlopen(MRTG_TELEMETRY_METRICS_URL, timeout=3) as response:
            payload = response.read().decode("utf-8", errors="ignore")
    except Exception:
        return {}

    for line in payload.splitlines():
        metric = _parse_telegraf_interface_octet_metric(line)
        if not metric:
            continue
        source, interface, direction, value = metric
        device = host_to_device.get(source)
        if not device and ":" in source:
            device = host_to_device.get(source.rsplit(":", 1)[0])
        if not device:
            continue
        counters[(device, interface, direction)] = value

    rates: dict[tuple[str, str], dict[str, float]] = {}
    for key, value in counters.items():
        previous = MRTG_TELEMETRY_CACHE.get(key)
        MRTG_TELEMETRY_CACHE[key] = (value, now)
        if not previous:
            continue
        previous_value, previous_time = previous
        elapsed = now - previous_time
        if elapsed <= 0 or value < previous_value:
            continue
        device, interface, direction = key
        field = "rx_bps" if direction == "in" else "tx_bps"
        rates.setdefault((device, interface), {})[field] = ((value - previous_value) * 8) / elapsed
    return {
        key: value
        for key, value in rates.items()
        if "rx_bps" in value or "tx_bps" in value
    }


def _parse_telegraf_interface_octet_metric(line: str) -> tuple[str, str, str, float] | None:
    match = re.match(r"^arista_interface_counters_(in|out)_octets\{([^}]*)\}\s+([0-9.eE+-]+)$", line)
    if not match:
        return None
    labels = _parse_prometheus_labels(match.group(2))
    source = labels.get("source", "")
    interface = labels.get("name", "")
    if not source or not interface:
        return None
    try:
        value = float(match.group(3))
    except ValueError:
        return None
    return source, interface, match.group(1), value


def _parse_prometheus_labels(raw: str) -> dict[str, str]:
    labels: dict[str, str] = {}
    for key, value in re.findall(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:\\.|[^"])*)"', raw):
        labels[key] = value.replace('\\"', '"').replace("\\\\", "\\")
    return labels
