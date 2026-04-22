"""
Time-series storage for telemetry.

SQLite with two tables:
  - samples    : raw per-interface telemetry (keyed by ts+link_id)
  - incidents  : detected/resolved anomaly events with timeline + diagnosis

For production, swap for TimescaleDB, InfluxDB, or Prometheus + a metadata
store. The query interface below is what the rest of the system depends on —
keep it stable and you can change the backend freely.

Thread-safety: we use check_same_thread=False plus a single write lock.
SQLite can handle many concurrent readers; the lock just serializes writes.
Good enough for demo-scale traffic. For production, use PostgreSQL.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import asdict
from pathlib import Path
from typing import Iterable, Optional

from .simulator import Sample


SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    timestamp TEXT NOT NULL,
    link_id TEXT NOT NULL,
    leaf TEXT NOT NULL,
    spine TEXT NOT NULL,
    bytes_in_mbps REAL, bytes_out_mbps REAL,
    packets_in_pps REAL, packets_out_pps REAL,
    avg_pkt_size_bytes REAL, flow_count INTEGER,
    syn_rate_pps REAL, ack_rate_pps REAL, fin_rate_pps REAL,
    src_ip_entropy REAL, dst_port_entropy REAL, tcp_udp_ratio REAL,
    rtt_ms REAL, jitter_ms REAL, packet_loss_pct REAL, retransmit_rate_pct REAL,
    cpu_util_pct REAL, mem_util_pct REAL, queue_depth_pct REAL,
    link_up INTEGER, bgp_flaps_5min INTEGER, icmp_unreach_pps REAL,
    anomaly TEXT, severity REAL,
    site TEXT DEFAULT '',
    link_type TEXT DEFAULT 'leaf_spine',
    endpoint_a TEXT DEFAULT '',
    endpoint_b TEXT DEFAULT '',
    bgp_updates_per_s REAL DEFAULT 0,
    prefix_reachability_pct REAL DEFAULT 100,
    PRIMARY KEY (timestamp, link_id)
);
CREATE INDEX IF NOT EXISTS idx_samples_link_ts ON samples(link_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_samples_anomaly ON samples(anomaly);
CREATE INDEX IF NOT EXISTS idx_samples_site ON samples(site);

CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    detected_at TEXT NOT NULL,
    resolved_at TEXT,
    link_id TEXT NOT NULL,        -- For server incidents, holds the server_id (kept as link_id for schema compatibility)
    label TEXT NOT NULL,
    confidence REAL,
    severity REAL,
    detector TEXT,                -- "rule" | "ml" | "ground_truth"
    evidence_json TEXT,
    diagnosis_json TEXT,          -- LLM output
    actions_json TEXT,            -- proposed/taken mitigations
    source_type TEXT DEFAULT 'link'  -- "link" | "server"
);
CREATE INDEX IF NOT EXISTS idx_incidents_link ON incidents(link_id, detected_at);

CREATE TABLE IF NOT EXISTS server_samples (
    timestamp TEXT NOT NULL,
    server_id TEXT NOT NULL,
    cpu_util_pct REAL, load_avg_1m REAL, context_switches_per_s REAL,
    mem_used_pct REAL, swap_used_pct REAL, oom_kills_5min INTEGER,
    disk_used_pct REAL, disk_io_wait_ms REAL, disk_errors_5min INTEGER,
    nic_rx_mbps REAL, nic_tx_mbps REAL,
    nic_errors_5min INTEGER, nic_flaps_5min INTEGER,
    tcp_retrans_rate REAL, tcp_listen_drops INTEGER,
    process_count INTEGER, zombie_count INTEGER,
    reachable INTEGER, security_denials_5min INTEGER,
    site TEXT, leaf TEXT, vendor TEXT, os_family TEXT,
    anomaly TEXT, severity REAL,
    PRIMARY KEY (timestamp, server_id)
);
CREATE INDEX IF NOT EXISTS idx_srv_ts ON server_samples(server_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_srv_leaf ON server_samples(leaf);
CREATE INDEX IF NOT EXISTS idx_srv_anom ON server_samples(anomaly);
"""


class Store:
    def __init__(self, path: str | Path = "data/netops.db"):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._write_lock = threading.Lock()
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # -- samples ------------------------------------------------------------
    def insert_sample(self, s: Sample) -> None:
        d = asdict(s)
        cols = ",".join(d.keys())
        placeholders = ",".join("?" * len(d))
        with self._write_lock:
            self.conn.execute(
                f"INSERT OR REPLACE INTO samples ({cols}) VALUES ({placeholders})",
                tuple(d.values()),
            )
            self.conn.commit()

    def insert_many(self, samples: Iterable[Sample]) -> int:
        samples = list(samples)
        if not samples:
            return 0
        cols = list(Sample.__dataclass_fields__.keys())
        rows = [tuple(asdict(s)[c] for c in cols) for s in samples]
        placeholders = ",".join("?" * len(cols))
        with self._write_lock:
            self.conn.executemany(
                f"INSERT OR REPLACE INTO samples ({','.join(cols)}) VALUES ({placeholders})",
                rows,
            )
            self.conn.commit()
        return len(rows)

    def window(
        self, start_ts: str, end_ts: str, link_id: Optional[str] = None,
    ) -> list[dict]:
        q = "SELECT * FROM samples WHERE timestamp BETWEEN ? AND ?"
        params: list = [start_ts, end_ts]
        if link_id:
            q += " AND link_id = ?"
            params.append(link_id)
        q += " ORDER BY timestamp"
        return [dict(r) for r in self.conn.execute(q, params).fetchall()]

    def latest_per_link(self, as_of: Optional[str] = None) -> list[dict]:
        if as_of:
            q = """
              SELECT s.* FROM samples s
              JOIN (
                SELECT link_id, MAX(timestamp) AS mx FROM samples
                WHERE timestamp <= ? GROUP BY link_id
              ) t ON s.link_id = t.link_id AND s.timestamp = t.mx
            """
            return [dict(r) for r in self.conn.execute(q, [as_of]).fetchall()]
        q = """
          SELECT s.* FROM samples s
          JOIN (
            SELECT link_id, MAX(timestamp) AS mx FROM samples GROUP BY link_id
          ) t ON s.link_id = t.link_id AND s.timestamp = t.mx
        """
        return [dict(r) for r in self.conn.execute(q).fetchall()]

    def all_link_ids(self) -> list[str]:
        rows = self.conn.execute("SELECT DISTINCT link_id FROM samples").fetchall()
        return [r["link_id"] for r in rows]

    # -- server samples -----------------------------------------------------
    def insert_server_samples(self, samples: Iterable["ServerSample"]) -> int:
        samples = list(samples)
        if not samples:
            return 0
        from .simulator import ServerSample as _SS
        cols = list(_SS.__dataclass_fields__.keys())
        rows = [tuple(asdict(s)[c] for c in cols) for s in samples]
        placeholders = ",".join("?" * len(cols))
        with self._write_lock:
            self.conn.executemany(
                f"INSERT OR REPLACE INTO server_samples ({','.join(cols)}) VALUES ({placeholders})",
                rows,
            )
            self.conn.commit()
        return len(rows)

    def latest_per_server(self, as_of: Optional[str] = None) -> list[dict]:
        if as_of:
            q = """
              SELECT s.* FROM server_samples s
              JOIN (
                SELECT server_id, MAX(timestamp) AS mx FROM server_samples
                WHERE timestamp <= ? GROUP BY server_id
              ) t ON s.server_id = t.server_id AND s.timestamp = t.mx
            """
            return [dict(r) for r in self.conn.execute(q, (as_of,)).fetchall()]
        q = """
          SELECT s.* FROM server_samples s
          JOIN (
            SELECT server_id, MAX(timestamp) AS mx FROM server_samples GROUP BY server_id
          ) t ON s.server_id = t.server_id AND s.timestamp = t.mx
        """
        return [dict(r) for r in self.conn.execute(q).fetchall()]

    def server_window(
        self, server_id: str, start_ts: str, end_ts: str,
    ) -> list[dict]:
        rows = self.conn.execute(
            """SELECT * FROM server_samples
               WHERE server_id = ? AND timestamp >= ? AND timestamp <= ?
               ORDER BY timestamp""",
            (server_id, start_ts, end_ts),
        ).fetchall()
        return [dict(r) for r in rows]

    def all_server_samples_window(
        self, start_ts: str, end_ts: str,
    ) -> dict[str, list[dict]]:
        """Return dict[server_id, list[sample]] for a time window."""
        rows = self.conn.execute(
            """SELECT * FROM server_samples
               WHERE timestamp >= ? AND timestamp <= ?
               ORDER BY server_id, timestamp""",
            (start_ts, end_ts),
        ).fetchall()
        out: dict[str, list[dict]] = {}
        for r in rows:
            out.setdefault(r["server_id"], []).append(dict(r))
        return out

    # -- incidents ----------------------------------------------------------
    def create_incident(
        self, detected_at: str, link_id: str, label: str,
        confidence: float, severity: float, detector: str,
        evidence: dict | None = None,
    ) -> int:
        with self._write_lock:
            cur = self.conn.execute(
                """INSERT INTO incidents
                   (detected_at, link_id, label, confidence, severity, detector, evidence_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (detected_at, link_id, label, confidence, severity, detector,
                 json.dumps(evidence or {})),
            )
            self.conn.commit()
            return cur.lastrowid

    def update_incident(
        self, incident_id: int, *,
        diagnosis: dict | None = None,
        actions: list[dict] | None = None,
        resolved_at: Optional[str] = None,
    ) -> None:
        sets, params = [], []
        if diagnosis is not None:
            sets.append("diagnosis_json = ?"); params.append(json.dumps(diagnosis))
        if actions is not None:
            sets.append("actions_json = ?"); params.append(json.dumps(actions))
        if resolved_at is not None:
            sets.append("resolved_at = ?"); params.append(resolved_at)
        if not sets:
            return
        params.append(incident_id)
        with self._write_lock:
            self.conn.execute(f"UPDATE incidents SET {','.join(sets)} WHERE id = ?", params)
            self.conn.commit()

    def open_incidents(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM incidents WHERE resolved_at IS NULL ORDER BY detected_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def recent_incidents(self, limit: int = 50) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM incidents ORDER BY detected_at DESC LIMIT ?", [limit]
        ).fetchall()
        return [dict(r) for r in rows]

    def close(self) -> None:
        self.conn.close()
