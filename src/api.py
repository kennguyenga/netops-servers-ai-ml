"""
FastAPI web layer — interactive mode.

Endpoints:
  GET  /                              dashboard HTML
  GET  /api/status                    system status
  GET  /api/topology                  fabric topology (for the UI dropdown)
  GET  /api/links/latest              latest per-link state
  GET  /api/metrics/{link_id}?n=60    time-series for a single link
  GET  /api/incidents                 incident list
  GET  /api/incidents/{id}            single incident detail
  POST /api/incidents/{id}/approve    approve pending actions

Interactive control:
  GET  /api/injections                list active injections
  POST /api/inject                    inject anomaly: {anomaly, link_id, severity, duration_s}
  POST /api/clear                     clear all (or one: {injection_id})
  POST /api/pause                     pause baseline generation
  POST /api/resume                    resume

Run locally:
    uvicorn src.api:app --reload --host 127.0.0.1 --port 8000
"""
from __future__ import annotations

import json
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from .active_sim import ActiveSimulator
from .actuators import approve_and_execute, auto_approve_all
from .orchestrator import Orchestrator
from .simulator import ANOMALIES


log = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")


# Globals
orch: Orchestrator | None = None
sim: ActiveSimulator | None = None
_started_at: float = 0.0


@asynccontextmanager
async def lifespan(app: FastAPI):
    global orch, sim, _started_at
    _started_at = time.time()

    # Seed + train if missing
    from scripts.seed_incidents import seed as seed_incidents
    if not Path("data/incidents.pkl").exists():
        log.info("Seeding incident store...")
        seed_incidents()
    if not Path("data/classifier.pkl").exists():
        log.info("Training classifier (one-time, ~30s)...")
        from scripts.train_classifier import train_and_save
        train_and_save()

    # Fresh DB every boot for interactive mode (predictable UX)
    db_path = Path("data/netops.db")
    if db_path.exists():
        db_path.unlink()

    orch = Orchestrator(window_seconds=60)
    log.info(f"LLM agent: {'claude' if orch.agent.has_real_llm() else 'fallback'}")
    log.info(f"ML detector: {'loaded' if orch.ml.is_ready() else 'missing'}")
    log.info(f"RAG store: {len(orch.incidents.items)} incidents")

    sim = ActiveSimulator(orch, sample_interval_s=2.0, detect_every_n_ticks=5)
    sim.start()

    yield

    if sim:
        sim.stop()


app = FastAPI(title="NetOps-AI", lifespan=lifespan)


# ----------------------------------------------------------------------------
# Status & topology
# ----------------------------------------------------------------------------
@app.get("/api/status")
def status():
    if not orch or not sim:
        return {"ready": False}
    latest = orch.store.latest_per_link()
    up = sum(1 for r in latest if int(r["link_up"]) == 1)
    down = len(latest) - up
    # Server health summary
    servers_latest = orch.store.latest_per_server()
    servers_up = sum(1 for r in servers_latest if int(r.get("reachable", 1)) == 1)
    servers_total = len(sim.servers)
    servers_down = servers_total - servers_up
    return {
        "ready": True,
        "llm_mode": "claude" if orch.agent.has_real_llm() else "fallback",
        "ml_ready": orch.ml.is_ready(),
        "rag_size": len(orch.incidents.items),
        "wall_uptime_s": int(time.time() - _started_at),
        "links_up": up,
        "links_down": down,
        "servers_up": servers_up,
        "servers_down": servers_down,
        "servers_total": servers_total,
        "open_incidents": len(orch.store.open_incidents()),
        "active_injections": len(sim.active_injections()),
        "paused": sim.is_paused,
    }


@app.get("/api/topology")
def topology():
    if not sim:
        return {"links": [], "servers": [], "anomalies": [],
                "link_anomalies": [], "server_anomalies": []}
    from .simulator import SERVER_ANOMALY_FUNCS
    server_anoms = list(SERVER_ANOMALY_FUNCS.keys())
    link_anoms = [a for a in ANOMALIES if a not in server_anoms]
    return {
        "links": sim.link_ids(),
        "servers": sim.server_ids(),
        "anomalies": list(ANOMALIES),
        "link_anomalies": link_anoms,
        "server_anomalies": server_anoms,
    }


@app.get("/api/topology/global")
def topology_global():
    """Level 0: global view. Returns the 3 DC sites, WAN mesh, transit peers."""
    from .simulator import SITES, TRANSITS
    if not sim:
        return {"sites": [], "wan_links": [], "transits": []}
    # Aggregate site health from all its links
    latest = {r["link_id"]: r for r in orch.store.latest_per_link()}
    sites = []
    for s in SITES:
        site_links = [l for lid, l in latest.items() if l.get("site") == s]
        up = sum(1 for l in site_links if int(l.get("link_up", 1)) == 1)
        total = len(site_links)
        anomalies = [l for l in site_links if l.get("anomaly") and l["anomaly"] != "normal"]
        worst = "normal"
        for l in anomalies:
            a = l["anomaly"]
            if a in ("ddos_syn", "ddos_amp", "link_down", "transit_blackhole"):
                worst = a; break
            if worst == "normal":
                worst = a
        sites.append({
            "id": s, "links_up": up, "links_total": total,
            "anomaly_count": len(anomalies), "worst": worst,
        })
    # WAN links (site="wan")
    wan_links = []
    for lid, l in latest.items():
        if l.get("site") == "wan":
            wan_links.append({
                "link_id": lid,
                "endpoint_a": l.get("endpoint_a", ""),
                "endpoint_b": l.get("endpoint_b", ""),
                "link_up": int(l.get("link_up", 1)),
                "bytes_in_mbps": round(float(l.get("bytes_in_mbps", 0)), 0),
                "rtt_ms": round(float(l.get("rtt_ms", 0)), 2),
                "anomaly": l.get("anomaly", "normal"),
            })
    # Transit peers — derived from link_type=transit
    transits = sorted(set(TRANSITS))
    return {"sites": sites, "wan_links": wan_links, "transits": transits}


@app.get("/api/topology/site/{site}")
def topology_site(site: str):
    """Level 1: one DC — 2 edges + 2 spines + fabric summary."""
    from .simulator import EDGES_PER_SITE
    if not orch:
        return {"site": site, "edges": [], "spine_summary": [], "edge_uplinks": []}
    latest = {r["link_id"]: r for r in orch.store.latest_per_link()}
    # Edge uplinks (transit)
    edge_uplinks = []
    for lid, l in latest.items():
        if l.get("site") == site and l.get("link_type") == "transit":
            edge_uplinks.append({
                "link_id": lid,
                "endpoint_a": l.get("endpoint_a", ""),
                "endpoint_b": l.get("endpoint_b", ""),
                "link_up": int(l.get("link_up", 1)),
                "bytes_in_mbps": round(float(l.get("bytes_in_mbps", 0)), 0),
                "anomaly": l.get("anomaly", "normal"),
            })
    # Spine-edge links (dc_edge)
    core_links = []
    for lid, l in latest.items():
        if l.get("site") == site and l.get("link_type") == "dc_edge":
            core_links.append({
                "link_id": lid,
                "endpoint_a": l.get("endpoint_a", ""),
                "endpoint_b": l.get("endpoint_b", ""),
                "link_up": int(l.get("link_up", 1)),
                "bytes_in_mbps": round(float(l.get("bytes_in_mbps", 0)), 0),
                "anomaly": l.get("anomaly", "normal"),
            })
    # Fabric summary
    fabric_links = [l for lid, l in latest.items()
                    if l.get("site") == site and l.get("link_type") == "leaf_spine"]
    fabric_up = sum(1 for l in fabric_links if int(l.get("link_up", 1)) == 1)
    fabric_anom = sum(1 for l in fabric_links if l.get("anomaly", "normal") != "normal")
    return {
        "site": site,
        "edges": EDGES_PER_SITE,
        "core_links": core_links,
        "edge_uplinks": edge_uplinks,
        "fabric_summary": {
            "total": len(fabric_links),
            "up": fabric_up,
            "anomalies": fabric_anom,
        },
    }


@app.get("/api/topology/fabric/{site}")
def topology_fabric(site: str):
    """Level 2: full spine/leaf fabric for one DC."""
    if not orch:
        return {"site": site, "links": []}
    latest = {r["link_id"]: r for r in orch.store.latest_per_link()}
    fabric = []
    for lid, l in latest.items():
        if l.get("site") == site and l.get("link_type") == "leaf_spine":
            fabric.append({
                "link_id": lid,
                "leaf": l.get("leaf", ""),
                "spine": l.get("spine", ""),
                "link_up": int(l.get("link_up", 1)),
                "bytes_in_mbps": round(float(l.get("bytes_in_mbps", 0)), 0),
                "packets_in_pps": round(float(l.get("packets_in_pps", 0)), 0),
                "rtt_ms": round(float(l.get("rtt_ms", 0)), 2),
                "packet_loss_pct": round(float(l.get("packet_loss_pct", 0)), 2),
                "queue_depth_pct": round(float(l.get("queue_depth_pct", 0)), 1),
                "anomaly": l.get("anomaly", "normal"),
            })
    return {"site": site, "links": fabric}


@app.get("/api/topology/rack/{site}/{leaf}")
def topology_rack(site: str, leaf: str):
    """Level 3: all servers hanging off one leaf switch."""
    if not orch or not sim:
        return {"site": site, "leaf": leaf, "servers": []}

    # Static inventory from the simulator
    inventory = {s.server_id: s for s in sim.servers}
    latest = {r["server_id"]: r for r in orch.store.latest_per_server()}

    servers = []
    for sid, srv in inventory.items():
        if srv.site != site or srv.leaf != leaf:
            continue
        r = latest.get(sid, {})
        servers.append({
            "server_id": sid,
            "rack_position": srv.rack_position,
            "vendor": srv.vendor,
            "model": srv.model,
            "os_family": srv.os_family,
            "os_version": srv.os_version,
            "cores": srv.cores,
            "ram_gb": srv.ram_gb,
            # Live state
            "cpu_util_pct": round(float(r.get("cpu_util_pct", 0)), 1),
            "mem_used_pct": round(float(r.get("mem_used_pct", 0)), 1),
            "disk_used_pct": round(float(r.get("disk_used_pct", 0)), 1),
            "swap_used_pct": round(float(r.get("swap_used_pct", 0)), 1),
            "reachable": int(r.get("reachable", 1)),
            "anomaly": r.get("anomaly", "normal"),
        })
    return {"site": site, "leaf": leaf, "servers": sorted(servers, key=lambda s: s["rack_position"])}


@app.get("/api/servers/inventory")
def servers_inventory():
    """Full static server inventory — for UI dropdowns and diagrams."""
    if not sim:
        return []
    return [
        {"server_id": s.server_id, "site": s.site, "leaf": s.leaf,
         "vendor": s.vendor, "model": s.model,
         "os_family": s.os_family, "os_version": s.os_version}
        for s in sim.servers
    ]


@app.get("/api/servers/latest")
def servers_latest():
    """Latest telemetry sample for every server — for the global/rack view."""
    if not orch:
        return []
    return orch.store.latest_per_server()


@app.get("/api/servers/{server_id:path}/metrics")
def server_metrics(server_id: str, n: int = 60):
    """Time-series for a single server — for sparklines."""
    if not orch:
        return []
    n = max(1, min(n, 500))
    rows = orch.store.conn.execute(
        "SELECT * FROM server_samples WHERE server_id = ? ORDER BY timestamp DESC LIMIT ?",
        [server_id, n],
    ).fetchall()
    return [dict(r) for r in reversed(rows)]


# ----------------------------------------------------------------------------
# Telemetry
# ----------------------------------------------------------------------------
@app.get("/api/links/latest")
def latest_links():
    if not orch:
        return []
    latest = orch.store.latest_per_link()
    return [_serialize_sample(r) for r in latest]


@app.get("/api/metrics/{link_id:path}")
def link_metrics(link_id: str, n: int = 60):
    """Return the last N samples for a link — for sparkline charts."""
    if not orch:
        return []
    n = max(1, min(n, 500))
    rows = orch.store.conn.execute(
        "SELECT * FROM samples WHERE link_id = ? ORDER BY timestamp DESC LIMIT ?",
        [link_id, n],
    ).fetchall()
    return [_serialize_sample(r) for r in reversed(rows)]


def _serialize_sample(r) -> dict:
    return {
        "link_id": r["link_id"],
        "leaf": r["leaf"],
        "spine": r["spine"],
        "timestamp": r["timestamp"],
        "link_up": int(r["link_up"]),
        "bytes_in_mbps": round(float(r["bytes_in_mbps"]), 0),
        "packets_in_pps": round(float(r["packets_in_pps"]), 0),
        "avg_pkt_size_bytes": round(float(r["avg_pkt_size_bytes"]), 0),
        "syn_rate_pps": round(float(r["syn_rate_pps"]), 0),
        "src_ip_entropy": round(float(r["src_ip_entropy"]), 2),
        "rtt_ms": round(float(r["rtt_ms"]), 2),
        "packet_loss_pct": round(float(r["packet_loss_pct"]), 2),
        "queue_depth_pct": round(float(r["queue_depth_pct"]), 1),
        "bgp_flaps_5min": int(r["bgp_flaps_5min"]),
        "anomaly": r["anomaly"],
    }


# ----------------------------------------------------------------------------
# Incidents
# ----------------------------------------------------------------------------
@app.get("/api/incidents")
def list_incidents(status: str = "all", limit: int = 50):
    if not orch:
        return []
    rows = (orch.store.open_incidents() if status == "open"
            else orch.store.recent_incidents(limit=limit))
    out = []
    for r in rows:
        out.append({
            "id": r["id"],
            "detected_at": r["detected_at"],
            "resolved_at": r["resolved_at"],
            "link_id": r["link_id"],
            "label": r["label"],
            "confidence": round(float(r["confidence"] or 0), 2),
            "severity": round(float(r["severity"] or 0), 2),
            "detector": r["detector"],
            "diagnosis": json.loads(r["diagnosis_json"]) if r["diagnosis_json"] else None,
            "actions": json.loads(r["actions_json"]) if r["actions_json"] else [],
        })
    return out


@app.get("/api/incidents/{incident_id}")
def incident_detail(incident_id: int):
    if not orch:
        raise HTTPException(503, "not ready")
    rows = orch.store.conn.execute(
        "SELECT * FROM incidents WHERE id = ?", [incident_id]
    ).fetchall()
    if not rows:
        raise HTTPException(404, "not found")
    r = dict(rows[0])
    r["evidence"] = json.loads(r.pop("evidence_json") or "{}")
    r["diagnosis"] = json.loads(r.pop("diagnosis_json") or "null")
    r["actions"] = json.loads(r.pop("actions_json") or "[]")
    return r


@app.post("/api/incidents/{incident_id}/approve")
def approve_incident(incident_id: int):
    if not orch:
        raise HTTPException(503, "not ready")
    rows = orch.store.conn.execute(
        "SELECT * FROM incidents WHERE id = ?", [incident_id]
    ).fetchall()
    if not rows:
        raise HTTPException(404, "not found")
    r = dict(rows[0])
    diagnosis = json.loads(r["diagnosis_json"] or "null") or {}
    prior = json.loads(r["actions_json"] or "[]")
    new_actions = []
    for p, spec in zip(prior, diagnosis.get("suggested_actions", [])):
        if p.get("status") == "pending_approval":
            result = approve_and_execute(spec, auto_approve_all)
            new_actions.append(asdict(result))
        else:
            new_actions.append(p)
    orch.store.update_incident(incident_id, actions=new_actions)
    return {"incident_id": incident_id, "actions": new_actions}


# ----------------------------------------------------------------------------
# Injection control
# ----------------------------------------------------------------------------
class InjectRequest(BaseModel):
    anomaly: str
    link_id: str
    severity: float = Field(0.8, ge=0.0, le=1.0)
    duration_s: int = Field(120, ge=0, le=3600)


@app.post("/api/inject")
def inject(req: InjectRequest):
    if not sim:
        raise HTTPException(503, "not ready")
    try:
        inj = sim.inject(req.anomaly, req.link_id, req.severity, req.duration_s)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return asdict(inj)


@app.get("/api/injections")
def list_injections():
    if not sim:
        return []
    return [asdict(i) for i in sim.active_injections()]


class ClearRequest(BaseModel):
    injection_id: str | None = None


@app.post("/api/clear")
def clear_injections(req: ClearRequest = ClearRequest()):
    if not sim:
        raise HTTPException(503, "not ready")
    return {"cleared": sim.clear(req.injection_id)}


@app.post("/api/pause")
def pause():
    if not sim:
        raise HTTPException(503, "not ready")
    sim.pause()
    return {"paused": True}


@app.post("/api/resume")
def resume():
    if not sim:
        raise HTTPException(503, "not ready")
    sim.resume()
    return {"paused": False}


# ----------------------------------------------------------------------------
# Dashboard
# ----------------------------------------------------------------------------
DASHBOARD_HTML = Path(__file__).parent.parent / "templates" / "dashboard.html"


@app.get("/", response_class=HTMLResponse)
def dashboard():
    headers = {
        "Cache-Control": "no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
        "Expires": "0",
    }
    if DASHBOARD_HTML.exists():
        return HTMLResponse(
            content=DASHBOARD_HTML.read_text(encoding="utf-8"),
            media_type="text/html; charset=utf-8",
            headers=headers,
        )
    return HTMLResponse(
        content="<h1>NetOps-AI</h1><p>Dashboard template missing</p>",
        media_type="text/html; charset=utf-8",
        headers=headers,
    )
