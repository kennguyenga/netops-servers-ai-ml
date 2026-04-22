"""
Detection layer.

Two paths:

  1. RULES  — cheap, explicit, always-on triggers. Fires on obvious
              symptoms (link_up=0, loss > threshold, queue > threshold).
              Low false-negative on critical events; high false-positive
              on borderline ones. That's the right trade — rules are the
              safety net.

  2. MODEL  — trained on the simulator's labeled output. Uses windowed
              features (mean/std/max + derived ratios). Gives us a
              calibrated probability + label, including the hard cases
              (ddos_amp vs congestion, silent_loss vs normal).

Both produce a uniform `Detection` record. The orchestrator dedupes.
"""
from __future__ import annotations

import pickle
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import numpy as np

from .features import feature_vector, feature_names


@dataclass
class Detection:
    link_id: str
    timestamp: str           # end of window
    label: str
    confidence: float
    severity: float
    source: str              # "rule" | "ml"
    evidence: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Rule-based detector
# ---------------------------------------------------------------------------
class RuleDetector:
    """Fires when the signal is unambiguous. Thresholds are tuned for the
    simulator's baseline; in production, derive them from your own baselines
    (rolling percentiles per link)."""

    def detect(self, samples_by_link: dict[str, list[dict]]) -> list[Detection]:
        detections: list[Detection] = []
        for link_id, samples in samples_by_link.items():
            if not samples:
                continue
            last = samples[-1]
            ts = last["timestamp"]

            # Link down — the one we MUST catch immediately
            if int(last["link_up"]) == 0:
                detections.append(Detection(
                    link_id=link_id, timestamp=ts, label="link_down",
                    confidence=1.0, severity=1.0, source="rule",
                    evidence={"link_up": 0, "bgp_flaps_5min": last["bgp_flaps_5min"]},
                ))
                continue

            # SYN flood rule: high pps AND tiny packets AND SYN share > 0.4
            pkts = float(last["packets_in_pps"])
            avg_pkt = float(last["avg_pkt_size_bytes"])
            syn = float(last["syn_rate_pps"])
            syn_share = syn / pkts if pkts else 0
            if pkts > 2e7 and avg_pkt < 400 and syn_share > 0.4:
                detections.append(Detection(
                    link_id=link_id, timestamp=ts, label="ddos_syn",
                    confidence=0.95, severity=min(1.0, pkts / 3e7),
                    source="rule",
                    evidence={"pps": pkts, "avg_pkt": avg_pkt, "syn_share": syn_share},
                ))
                continue

            # Silent loss rule: volume looks normal but loss > 1%
            loss = float(last["packet_loss_pct"])
            bps = float(last["bytes_in_mbps"])
            if loss > 1.0 and 5000 < bps < 60000:
                detections.append(Detection(
                    link_id=link_id, timestamp=ts, label="silent_loss",
                    confidence=0.7, severity=min(1.0, loss / 5.0),
                    source="rule",
                    evidence={"loss_pct": loss, "bytes_in_mbps": bps},
                ))
                continue

            # Congestion rule: queue AND rtt AND loss rising together
            q = float(last["queue_depth_pct"])
            rtt = float(last["rtt_ms"])
            if q > 60 and rtt > 3.0 and loss > 0.5:
                detections.append(Detection(
                    link_id=link_id, timestamp=ts, label="congestion",
                    confidence=0.8, severity=min(1.0, q / 100),
                    source="rule",
                    evidence={"queue_pct": q, "rtt_ms": rtt, "loss_pct": loss},
                ))
                continue

            # ---- WAN / control-plane rules ----
            # BGP flap storm: update rate + flap count both elevated
            bgp_ups = float(last.get("bgp_updates_per_s") or 0)
            bgp_flaps = int(last.get("bgp_flaps_5min") or 0)
            if bgp_ups > 20 or bgp_flaps > 5:
                detections.append(Detection(
                    link_id=link_id, timestamp=ts, label="bgp_flap",
                    confidence=0.9, severity=min(1.0, bgp_ups / 100.0),
                    source="rule",
                    evidence={"bgp_updates_per_s": bgp_ups, "bgp_flaps_5min": bgp_flaps},
                ))
                continue

            # Transit blackhole: extreme loss with reachability drop
            reach = float(last.get("prefix_reachability_pct") or 100)
            if loss > 8 and reach < 85:
                detections.append(Detection(
                    link_id=link_id, timestamp=ts, label="transit_blackhole",
                    confidence=0.9, severity=min(1.0, loss / 20.0),
                    source="rule",
                    evidence={"loss_pct": loss, "reachability_pct": reach},
                ))
                continue

            # WAN latency spike: only fires on WAN/transit links where
            # baseline RTT is higher. WAN baseline is 15-40ms so set
            # threshold well above (50ms) to avoid false positives.
            link_type = last.get("link_type", "leaf_spine")
            if link_type in ("wan", "transit") and rtt > 50:
                detections.append(Detection(
                    link_id=link_id, timestamp=ts, label="wan_latency",
                    confidence=0.75, severity=min(1.0, (rtt - 30) / 40),
                    source="rule",
                    evidence={"rtt_ms": rtt, "link_type": link_type},
                ))
                continue

            # Policer drop: high loss but queue is LOW (drops happen at ingress)
            if loss > 4 and q < 25 and link_type in ("dc_edge", "transit"):
                detections.append(Detection(
                    link_id=link_id, timestamp=ts, label="policer_drop",
                    confidence=0.7, severity=min(1.0, loss / 10),
                    source="rule",
                    evidence={"loss_pct": loss, "queue_pct": q, "link_type": link_type},
                ))
                continue
        return detections

    def detect_servers(self, samples_by_server: dict[str, list[dict]]) -> list[Detection]:
        """Rule-based detection for server telemetry. Returns Detection rows
        where `link_id` holds the server_id (we re-use the shape for
        schema compatibility; source_type='server' is set later)."""
        detections: list[Detection] = []
        for server_id, samples in samples_by_server.items():
            if not samples:
                continue
            last = samples[-1]
            ts = last["timestamp"]

            # 1. Kernel panic — host went silent. MUST catch first.
            if int(last.get("reachable", 1)) == 0:
                detections.append(Detection(
                    link_id=server_id, timestamp=ts, label="kernel_panic",
                    confidence=1.0, severity=1.0, source="rule",
                    evidence={"reachable": 0, "vendor": last.get("vendor", ""),
                              "os_family": last.get("os_family", "")},
                ))
                continue

            cpu = float(last.get("cpu_util_pct", 0))
            load = float(last.get("load_avg_1m", 0))
            ctx = float(last.get("context_switches_per_s", 0))
            mem = float(last.get("mem_used_pct", 0))
            swap = float(last.get("swap_used_pct", 0))
            oom = int(last.get("oom_kills_5min", 0))
            disk = float(last.get("disk_used_pct", 0))
            disk_wait = float(last.get("disk_io_wait_ms", 0))
            flaps = int(last.get("nic_flaps_5min", 0))
            denials = int(last.get("security_denials_5min", 0))

            # 2. Memory pressure — OOM kills are the strongest signal
            if oom > 0 or (mem > 93 and swap > 40):
                detections.append(Detection(
                    link_id=server_id, timestamp=ts, label="memory_pressure",
                    confidence=0.95, severity=min(1.0, mem / 100),
                    source="rule",
                    evidence={"mem_pct": mem, "swap_pct": swap, "oom_kills": oom,
                              "vendor": last.get("vendor", ""),
                              "os_family": last.get("os_family", "")},
                ))
                continue

            # 3. Disk full — high disk % + I/O wait climbing
            if disk > 93 and disk_wait > 30:
                detections.append(Detection(
                    link_id=server_id, timestamp=ts, label="disk_full",
                    confidence=0.95, severity=min(1.0, disk / 100),
                    source="rule",
                    evidence={"disk_pct": disk, "io_wait_ms": disk_wait,
                              "disk_errors": int(last.get("disk_errors_5min", 0))},
                ))
                continue

            # 4. NIC flap
            if flaps >= 3:
                detections.append(Detection(
                    link_id=server_id, timestamp=ts, label="nic_flap",
                    confidence=0.9, severity=min(1.0, flaps / 10),
                    source="rule",
                    evidence={"flaps_5min": flaps,
                              "errors_5min": int(last.get("nic_errors_5min", 0))},
                ))
                continue

            # 5. CPU saturation — sustained high CPU + load above cores
            if cpu > 88 and load > 40:    # cores assumed ~24+; load normalized externally
                detections.append(Detection(
                    link_id=server_id, timestamp=ts, label="cpu_saturation",
                    confidence=0.85, severity=min(1.0, cpu / 100),
                    source="rule",
                    evidence={"cpu_pct": cpu, "load_1m": load,
                              "ctx_switches": ctx,
                              "vendor": last.get("vendor", "")},
                ))
                continue

            # 6. High context switches — lots of ctx but CPU low
            if ctx > 80000 and cpu < 70:
                detections.append(Detection(
                    link_id=server_id, timestamp=ts, label="high_context_switches",
                    confidence=0.75, severity=min(1.0, ctx / 500_000),
                    source="rule",
                    evidence={"ctx_switches": ctx, "cpu_pct": cpu, "load_1m": load},
                ))
                continue

            # 7. Security denial storm
            if denials > 15:
                detections.append(Detection(
                    link_id=server_id, timestamp=ts, label="security_denial_storm",
                    confidence=0.85, severity=min(1.0, denials / 200),
                    source="rule",
                    evidence={"denials_5min": denials,
                              "os_family": last.get("os_family", "")},
                ))
                continue

        return detections


# ---------------------------------------------------------------------------
# ML detector (sklearn)
# ---------------------------------------------------------------------------
class MLDetector:
    """Window-based multiclass classifier. Trained offline by
    `scripts/train_classifier.py`. Falls back to a no-op if no model is
    loaded — the rule detector still runs."""

    def __init__(self, model_path: str | Path = "data/classifier.pkl"):
        self.model_path = Path(model_path)
        self.model = None
        self.classes: list[str] = []
        if self.model_path.exists():
            with self.model_path.open("rb") as f:
                bundle = pickle.load(f)
            self.model = bundle["model"]
            # Disable joblib parallel workers at predict time — spawning
            # worker pools on every predict_proba dominates runtime for
            # small single-sample predictions.
            if hasattr(self.model, "n_jobs"):
                self.model.n_jobs = 1
            self.classes = list(bundle["classes"])

    def is_ready(self) -> bool:
        return self.model is not None

    def detect(self, samples_by_link: dict[str, list[dict]]) -> list[Detection]:
        if not self.is_ready():
            return []
        detections: list[Detection] = []
        for link_id, samples in samples_by_link.items():
            if not samples:
                continue
            x = feature_vector(samples).reshape(1, -1)
            probs = self.model.predict_proba(x)[0]
            idx = int(np.argmax(probs))
            label = self.classes[idx]
            conf = float(probs[idx])
            if label == "normal" or conf < 0.55:
                continue
            top_features = self._top_contributing_features(x[0], idx)
            detections.append(Detection(
                link_id=link_id,
                timestamp=samples[-1]["timestamp"],
                label=label,
                confidence=conf,
                severity=float(samples[-1].get("severity", 0) or conf),
                source="ml",
                evidence={"top_features": top_features,
                          "class_probs": {c: round(float(p), 3) for c, p in zip(self.classes, probs)}},
            ))
        return detections

    def _top_contributing_features(self, x: np.ndarray, class_idx: int, k: int = 5) -> list[dict]:
        """Best-effort feature attribution. Works for tree ensembles; for
        other models this is a rough heuristic on magnitude."""
        names = feature_names()
        if hasattr(self.model, "feature_importances_"):
            imp = self.model.feature_importances_
            scored = sorted(zip(names, x, imp), key=lambda t: -t[2])[:k]
            return [{"name": n, "value": round(float(v), 3), "importance": round(float(i), 4)}
                    for n, v, i in scored]
        # Fallback: return top magnitudes
        scored = sorted(zip(names, x), key=lambda t: -abs(t[1]))[:k]
        return [{"name": n, "value": round(float(v), 3)} for n, v in scored]
