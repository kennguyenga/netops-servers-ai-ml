"""
Active simulator for interactive demos.

Replaces the playback worker. Instead of pre-generating a 4-hour sim and
playing it back, this runs in wall-clock time and applies anomalies ONLY
when the user injects them through the UI.

Design:
  - Background thread ticks every `sample_interval_s` wall-seconds
  - Each tick, produces one baseline Sample per link, then applies any
    active injections that target that link
  - Injections are held in a thread-safe dict, removable via clear()
  - Paused state freezes sample generation

Injection schema:
    {
        "id": "inj_7",                   # server-assigned
        "anomaly": "ddos_syn",           # one of ANOMALIES
        "link_id": "leaf1-spine2",
        "severity": 0.8,                 # 0.0 - 1.0
        "started_at": "2026-04-21T...",  # wall-clock ISO
        "duration_s": 120,               # 0 = until cleared
        "sibling_link": "leaf1-spine1",  # auto-set for link_down
    }
"""
from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from .simulator import (
    ANOMALY_FUNCS, ANOMALIES, LEAVES, SPINES,
    Sample, ServerSample, Server,
    apply_sibling_shift, baseline_sample, baseline_server_sample,
    build_links, build_servers, SERVER_ANOMALY_FUNCS,
)
from .orchestrator import Orchestrator


log = logging.getLogger(__name__)


@dataclass
class Injection:
    id: str
    anomaly: str
    link_id: str             # kept for backward compat; for server anomalies, holds the server_id
    severity: float
    started_at: str
    duration_s: int            # 0 = indefinite
    sibling_link: Optional[str] = None
    target_type: str = "link"  # "link" | "server"

    def is_active(self, now: datetime) -> bool:
        if self.duration_s == 0:
            return True
        started = datetime.fromisoformat(self.started_at)
        if started.tzinfo is None:
            started = started.replace(tzinfo=now.tzinfo) if now.tzinfo else started
        return (now - started).total_seconds() < self.duration_s


class ActiveSimulator:
    def __init__(
        self,
        orch: Orchestrator,
        sample_interval_s: float = 2.0,
        detect_every_n_ticks: int = 5,
        seed: int = 42,
    ):
        self.orch = orch
        self.rng = random.Random(seed)
        self.sample_interval_s = sample_interval_s
        self.detect_every_n_ticks = detect_every_n_ticks
        self.links = build_links(self.rng)
        self.servers = build_servers(self.rng)
        self._server_ids = {s.server_id for s in self.servers}

        self._injections: dict[str, Injection] = {}
        self._inj_lock = threading.Lock()
        self._inj_counter = 0
        self._paused = False
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._tick_counter = 0

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="active-sim")
        self._thread.start()
        log.info(f"[sim] started, {self.sample_interval_s}s interval, "
                 f"detect every {self.detect_every_n_ticks} ticks")

    def stop(self) -> None:
        self._stop.set()

    # -- control -----------------------------------------------------------
    def link_ids(self) -> list[str]:
        return [l["link_id"] for l in self.links]

    def server_ids(self) -> list[str]:
        return [s.server_id for s in self.servers]

    def inject(
        self, anomaly: str, link_id: str, severity: float, duration_s: int,
    ) -> Injection:
        """Inject an anomaly. `link_id` may be a link_id or a server_id —
        we auto-detect based on whether it's in the server inventory.
        """
        if anomaly not in ANOMALIES:
            raise ValueError(f"unknown anomaly: {anomaly}")

        is_server = link_id in self._server_ids
        is_link = link_id in self.link_ids()
        if not (is_server or is_link):
            raise ValueError(f"unknown target (not a link or server): {link_id}")
        target_type = "server" if is_server else "link"

        # Sanity: server anomalies only on servers, network anomalies only on links
        if target_type == "server" and anomaly not in SERVER_ANOMALY_FUNCS:
            raise ValueError(f"anomaly '{anomaly}' is not a server-level anomaly")
        if target_type == "link" and anomaly in SERVER_ANOMALY_FUNCS:
            raise ValueError(f"anomaly '{anomaly}' is a server anomaly; target a server")

        severity = max(0.0, min(1.0, severity))

        sibling = None
        if anomaly == "link_down":
            if "/" in link_id and "-" in link_id.split("/", 1)[1]:
                site, leaf_spine = link_id.split("/", 1)
                leaf_name = leaf_spine.split("-")[0]
                for s in SPINES:
                    candidate = f"{site}/{leaf_name}-{s}"
                    if candidate != link_id and candidate in self.link_ids():
                        sibling = candidate
                        break

        with self._inj_lock:
            self._inj_counter += 1
            inj = Injection(
                id=f"inj_{self._inj_counter}",
                anomaly=anomaly,
                link_id=link_id,
                severity=severity,
                started_at=datetime.now(timezone.utc).isoformat(),
                duration_s=duration_s,
                sibling_link=sibling,
                target_type=target_type,
            )
            self._injections[inj.id] = inj
        log.info(f"[sim] inject {inj.id}: {anomaly} on {link_id} "
                 f"sev={severity:.2f} dur={duration_s}s ({target_type})")
        return inj

    def clear(self, injection_id: Optional[str] = None) -> int:
        with self._inj_lock:
            if injection_id:
                removed = 1 if self._injections.pop(injection_id, None) else 0
            else:
                removed = len(self._injections)
                self._injections.clear()
        log.info(f"[sim] cleared {removed} injection(s)")
        return removed

    def active_injections(self) -> list[Injection]:
        now = datetime.now(timezone.utc)
        with self._inj_lock:
            # also prune expired
            expired = [i.id for i in self._injections.values() if not i.is_active(now)]
            for i in expired:
                self._injections.pop(i, None)
            return list(self._injections.values())

    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        self._paused = False

    @property
    def is_paused(self) -> bool:
        return self._paused

    # -- main loop ---------------------------------------------------------
    def _run(self) -> None:
        while not self._stop.is_set():
            time.sleep(self.sample_interval_s)
            if self._paused:
                continue
            try:
                self._tick()
            except Exception as e:
                log.exception(f"[sim] tick error: {e}")

    def _tick(self) -> None:
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        active = self.active_injections()

        # Split injections by target type
        link_target_inj: dict[str, Injection] = {}
        link_sibling_inj: dict[str, Injection] = {}
        server_target_inj: dict[str, Injection] = {}
        for inj in active:
            if inj.target_type == "server":
                server_target_inj[inj.link_id] = inj   # link_id field holds server_id
            else:
                link_target_inj[inj.link_id] = inj
                if inj.anomaly == "link_down" and inj.sibling_link:
                    link_sibling_inj[inj.sibling_link] = inj

        # 1. Link samples (45 per tick)
        samples: list[Sample] = []
        for link in self.links:
            s = baseline_sample(now, link, self.rng)
            s.timestamp = now_iso
            if link["link_id"] in link_target_inj:
                inj = link_target_inj[link["link_id"]]
                transform = ANOMALY_FUNCS.get(inj.anomaly)
                if transform:
                    s = transform(s, inj.severity)
            elif link["link_id"] in link_sibling_inj:
                inj = link_sibling_inj[link["link_id"]]
                s = apply_sibling_shift(s, inj.severity)
            samples.append(s)

        self.orch.store.insert_many(samples)

        # 2. Server samples (24 per tick)
        server_samples: list[ServerSample] = []
        for srv in self.servers:
            ss = baseline_server_sample(now, srv, self.rng)
            ss.timestamp = now_iso
            if srv.server_id in server_target_inj:
                inj = server_target_inj[srv.server_id]
                transform = SERVER_ANOMALY_FUNCS.get(inj.anomaly)
                if transform:
                    ss = transform(ss, inj.severity)
            server_samples.append(ss)

        self.orch.store.insert_server_samples(server_samples)

        # Trigger detection every N ticks (don't flood the agent)
        self._tick_counter += 1
        if self._tick_counter % self.detect_every_n_ticks == 0:
            self.orch.tick(now_iso)
