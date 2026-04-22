"""
Orchestrator.

Wires the pieces together:

  simulator -> storage -> [rule + ml detectors] -> LLM agent -> actuators

Two modes:
  - `run_historical`: batch mode over a simulated time range. Good for
    evaluating detection accuracy and agent quality end-to-end.
  - `run_live`: streaming mode. Ingests samples as they're produced,
    runs detection every N seconds on the latest window, triggers
    the agent on new incidents.
"""
from __future__ import annotations

import json
import logging
from collections import defaultdict, deque
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

from .simulator import Simulator, Sample, SPINES, LEAVES
from .storage import Store
from .detector import RuleDetector, MLDetector, Detection
from .features import prompt_summary
from .incident_store import IncidentStore
from .llm_agent import LLMAgent, AgentContext
from .actuators import approve_and_execute, auto_approve_readonly, ActionResult


log = logging.getLogger(__name__)


class Orchestrator:
    def __init__(
        self,
        db_path: str = "data/netops.db",
        model_path: str = "data/classifier.pkl",
        incidents_path: str = "data/incidents.pkl",
        window_seconds: int = 60,
        approver: Optional[Callable[[dict], bool]] = auto_approve_readonly,
    ):
        self.store = Store(db_path)
        self.rules = RuleDetector()
        self.ml = MLDetector(model_path)
        self.incidents = IncidentStore(incidents_path)
        self.window_seconds = window_seconds
        self.approver = approver

        # track open incidents by link so we don't re-fire on every tick
        self._open_by_link: dict[str, int] = {}
        # cooldown: (link_id, label) -> earliest_next_fire_ts
        # Prevents re-firing on transient events (microbursts) that
        # resolve between ticks but recur shortly after.
        self._cooldown: dict[tuple[str, str], str] = {}
        self._cooldown_seconds = 120
        # current tick's "now" — used by tools to avoid peeking at future data
        self._now: Optional[str] = None

        # agent is built once; tools bind to this instance
        self.agent = LLMAgent(self._build_agent_context())

    # ------------------------------------------------------------------
    # Tool implementations exposed to the LLM
    # ------------------------------------------------------------------
    def _build_agent_context(self) -> AgentContext:
        return AgentContext(
            get_metrics=self._tool_get_metrics,
            get_topology=self._tool_get_topology,
            get_neighbor_state=self._tool_get_neighbor_state,
            get_server_state=self._tool_get_server_state,
            get_rack_servers=self._tool_get_rack_servers,
            incident_store=self.incidents,
        )

    def _tool_get_metrics(self, link_id: str, start: str, end: str) -> dict:
        rows = self.store.window(start, end, link_id)
        if not rows:
            return {"link_id": link_id, "samples": 0, "summary": None}
        summary: dict[str, float] = {}
        for col in ("bytes_in_mbps", "packets_in_pps", "avg_pkt_size_bytes",
                    "syn_rate_pps", "src_ip_entropy", "rtt_ms",
                    "packet_loss_pct", "queue_depth_pct"):
            vals = [float(r[col]) for r in rows]
            summary[f"{col}_mean"] = round(sum(vals) / len(vals), 3)
            summary[f"{col}_max"] = round(max(vals), 3)
        summary["link_up_latest"] = int(rows[-1]["link_up"])
        return {"link_id": link_id, "samples": len(rows), "summary": summary}

    def _tool_get_topology(self, link_id: str) -> dict:
        """Return topology context for a link. Handles the new three-tier
        format where link_ids include a site prefix:
          "dc-east/leaf1-spine2"   fabric link
          "dc-east/spine1-edge1"   DC core to edge
          "dc-east/edge1-transit-att"  transit uplink
          "wan/dc-east-dc-west"    WAN backbone
        """
        # WAN link: no siblings in the classic sense
        if link_id.startswith("wan/"):
            return {"site": "wan", "link_type": "wan",
                    "siblings": [], "redundant_paths": 0}

        if "/" not in link_id:
            # legacy / unknown — best effort
            return {"siblings": [], "redundant_paths": 0}

        site, rest = link_id.split("/", 1)
        parts = rest.split("-")
        # Fabric: leafN-spineM
        if len(parts) == 2 and parts[0].startswith("leaf") and parts[1].startswith("spine"):
            leaf, spine = parts
            siblings = [f"{site}/{leaf}-{s}" for s in SPINES if s != spine]
            return {"site": site, "link_type": "leaf_spine",
                    "leaf": leaf, "spine": spine,
                    "siblings": siblings, "redundant_paths": len(siblings)}
        # DC edge: spineN-edgeM
        if len(parts) == 2 and parts[0].startswith("spine") and parts[1].startswith("edge"):
            spine, edge = parts
            # Siblings = other spine→edge paths (multiple redundant uplinks)
            siblings = [f"{site}/{s}-{e}" for s in SPINES for e in ("edge1", "edge2")
                        if f"{s}-{e}" != f"{spine}-{edge}"]
            return {"site": site, "link_type": "dc_edge",
                    "spine": spine, "edge": edge,
                    "siblings": siblings, "redundant_paths": len(siblings)}
        # Transit: edgeN-transit-xxx
        if len(parts) >= 2 and parts[0].startswith("edge"):
            edge = parts[0]
            transit = "-".join(parts[1:])
            # Sibling transit uplink from the same site
            return {"site": site, "link_type": "transit",
                    "edge": edge, "transit": transit,
                    "siblings": [], "redundant_paths": 0}
        return {"site": site, "siblings": [], "redundant_paths": 0}

    def _tool_get_neighbor_state(self, link_id: str) -> dict:
        topo = self._tool_get_topology(link_id)
        # Respect the current tick's "now" so historical queries don't
        # peek at data from after the incident
        latest = {r["link_id"]: r for r in self.store.latest_per_link(as_of=self._now)}
        out = {}
        for sib in topo["siblings"]:
            r = latest.get(sib, {})
            if r:
                out[sib] = {
                    "link_up": int(r["link_up"]),
                    "bytes_in_mbps": float(r["bytes_in_mbps"]),
                    "queue_depth_pct": float(r["queue_depth_pct"]),
                    "packet_loss_pct": float(r["packet_loss_pct"]),
                    "timestamp": r["timestamp"],
                }
        return out

    def _tool_get_server_state(self, server_id: str) -> dict:
        """Return latest telemetry snapshot for a server."""
        latest = {r["server_id"]: r for r in self.store.latest_per_server(as_of=self._now)}
        r = latest.get(server_id)
        if not r:
            return {"server_id": server_id, "found": False}
        return {
            "server_id": server_id,
            "found": True,
            "vendor": r.get("vendor"),
            "os_family": r.get("os_family"),
            "cpu_util_pct": float(r.get("cpu_util_pct", 0)),
            "mem_used_pct": float(r.get("mem_used_pct", 0)),
            "swap_used_pct": float(r.get("swap_used_pct", 0)),
            "disk_used_pct": float(r.get("disk_used_pct", 0)),
            "disk_io_wait_ms": float(r.get("disk_io_wait_ms", 0)),
            "oom_kills_5min": int(r.get("oom_kills_5min", 0)),
            "nic_flaps_5min": int(r.get("nic_flaps_5min", 0)),
            "reachable": int(r.get("reachable", 1)),
            "tcp_retrans_rate": float(r.get("tcp_retrans_rate", 0)),
            "security_denials_5min": int(r.get("security_denials_5min", 0)),
            "anomaly": r.get("anomaly", "normal"),
            "timestamp": r.get("timestamp"),
        }

    def _tool_get_rack_servers(self, link_id: str) -> list[dict]:
        """Return the servers hanging off a given leaf. Accepts a fabric
        link_id ('site/leafN-spineM') or the leaf itself ('site/leafN').
        Used by the agent to correlate a network symptom with server issues
        in the same rack."""
        site = ""
        leaf = ""
        if "/" in link_id:
            site, rest = link_id.split("/", 1)
            # If rest is "leafN-spineM", extract just the leaf
            leaf = rest.split("-")[0] if rest.startswith("leaf") else rest
        if not leaf.startswith("leaf"):
            return []
        latest = {r["server_id"]: r for r in self.store.latest_per_server(as_of=self._now)}
        out = []
        for sid, r in latest.items():
            if r.get("site") == site and r.get("leaf") == leaf:
                out.append({
                    "server_id": sid,
                    "vendor": r.get("vendor"),
                    "os_family": r.get("os_family"),
                    "anomaly": r.get("anomaly", "normal"),
                    "cpu_util_pct": float(r.get("cpu_util_pct", 0)),
                    "mem_used_pct": float(r.get("mem_used_pct", 0)),
                    "disk_used_pct": float(r.get("disk_used_pct", 0)),
                    "reachable": int(r.get("reachable", 1)),
                })
        return out

    # ------------------------------------------------------------------
    # Detection tick
    # ------------------------------------------------------------------
    def tick(self, end_ts: str) -> list[dict]:
        """Run a single detection pass over the last `window_seconds`
        ending at `end_ts`. Returns a list of new incidents processed."""
        self._now = end_ts
        end = datetime.fromisoformat(end_ts)
        start = end - timedelta(seconds=self.window_seconds)
        start_ts = start.isoformat()

        rows = self.store.window(start_ts, end_ts)
        by_link: dict[str, list[dict]] = defaultdict(list)
        for r in rows:
            by_link[r["link_id"]].append(r)

        # Server samples over the same window
        by_server = self.store.all_server_samples_window(start_ts, end_ts)

        if not rows and not by_server:
            return []

        # 1. Run detectors — network + server
        rule_dets = self.rules.detect(by_link) if by_link else []
        ml_dets = self.ml.detect(by_link) if (by_link and self.ml.is_ready()) else []
        server_rule_dets = self.rules.detect_servers(by_server) if by_server else []
        # Tag server detections so downstream knows
        for d in server_rule_dets:
            d.source = "rule"   # keep source, but the label space identifies them
        all_dets = self._dedupe(rule_dets + ml_dets + server_rule_dets)

        # 2. For each new detection, run the LLM agent
        processed: list[dict] = []
        for det in all_dets:
            if self._open_by_link.get(det.link_id):
                continue   # already have an open incident on this link
            cd_key = (det.link_id, det.label)
            cd_until = self._cooldown.get(cd_key)
            if cd_until and det.timestamp < cd_until:
                continue   # same class recently fired on this link — skip

            incident_id = self.store.create_incident(
                detected_at=det.timestamp, link_id=det.link_id,
                label=det.label, confidence=det.confidence,
                severity=det.severity, detector=det.source,
                evidence=det.evidence,
            )
            self._open_by_link[det.link_id] = incident_id
            # set cooldown — same (link, label) won't fire again for N seconds
            cd_end = (datetime.fromisoformat(det.timestamp)
                      + timedelta(seconds=self._cooldown_seconds)).isoformat()
            self._cooldown[cd_key] = cd_end

            summary = prompt_summary(rows)
            diagnosis = self.agent.diagnose(det, summary)

            # 3. Execute suggested actions (subject to approval)
            executed: list[ActionResult] = []
            for action_spec in diagnosis.get("suggested_actions", []):
                result = approve_and_execute(action_spec, self.approver)
                executed.append(result)

            self.store.update_incident(
                incident_id,
                diagnosis=diagnosis,
                actions=[asdict(a) for a in executed],
            )
            processed.append({
                "incident_id": incident_id,
                "detection": asdict(det),
                "diagnosis": diagnosis,
                "actions": [asdict(a) for a in executed],
            })

            # Log the whole thing in a readable way
            self._log_incident(det, diagnosis, executed)

        # 4. Resolve incidents whose underlying anomaly has cleared
        self._resolve_if_cleared(by_link, end_ts)

        return processed

    def _dedupe(self, detections: list[Detection]) -> list[Detection]:
        """Prefer rule detections over ML; one detection per link."""
        seen: dict[str, Detection] = {}
        for d in detections:
            prev = seen.get(d.link_id)
            if prev is None:
                seen[d.link_id] = d
            elif d.source == "rule" and prev.source == "ml":
                seen[d.link_id] = d
            elif d.confidence > prev.confidence and d.source == prev.source:
                seen[d.link_id] = d
        return list(seen.values())

    def _resolve_if_cleared(self, by_link: dict[str, list[dict]], end_ts: str) -> None:
        """If the latest sample on a link is back to normal, close the incident."""
        for link_id, rows in by_link.items():
            if link_id not in self._open_by_link:
                continue
            if rows[-1]["anomaly"] == "normal" and int(rows[-1]["link_up"]) == 1:
                inc_id = self._open_by_link.pop(link_id)
                self.store.update_incident(inc_id, resolved_at=end_ts)
                log.info(f"Resolved incident {inc_id} on {link_id}")

    def _log_incident(
        self, det: Detection, diag: dict, actions: list[ActionResult],
    ) -> None:
        print(f"\n{'=' * 72}")
        print(f"INCIDENT  {det.timestamp}  {det.link_id}  {det.label}  "
              f"(conf={det.confidence:.2f}, src={det.source})")
        print(f"  root cause: {diag.get('root_cause', 'unknown')}")
        if diag.get("correlated_links"):
            print(f"  correlated: {diag['correlated_links']}")
        print(f"  evidence:")
        for e in diag.get("evidence", []):
            print(f"    - {e}")
        print(f"  actions:")
        for a in actions:
            print(f"    - [{a.status:<18}] {a.action}: {a.detail}")
        if diag.get("references_past_incidents"):
            print(f"  rag: {diag['references_past_incidents']}")

    # ------------------------------------------------------------------
    # Run modes
    # ------------------------------------------------------------------
    def run_historical(
        self, minutes: int = 60, interval_s: int = 10, seed: int = 42,
    ) -> dict:
        sim = Simulator(seed=seed)
        samples, scenarios = sim.batch(minutes=minutes, interval_s=interval_s)
        self.store.insert_many(samples)
        log.info(f"Ingested {len(samples)} samples")

        # Tick the orchestrator at the same cadence the detector would run
        tick_interval = self.window_seconds // 2 or interval_s
        timestamps = sorted({s.timestamp for s in samples})
        processed_total = []
        for i, ts in enumerate(timestamps):
            if i % max(1, tick_interval // interval_s) != 0:
                continue
            processed_total.extend(self.tick(ts))

        return {
            "samples_ingested": len(samples),
            "scenarios_injected": len(scenarios),
            "incidents_processed": len(processed_total),
            "incidents": processed_total,
        }
