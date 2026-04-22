"""
Feature engineering.

Two outputs from the same window of samples:
  - feature_vector(samples)  -> np.array for sklearn/xgboost
  - prompt_summary(samples)  -> compact text for an LLM

Keeping these side-by-side ensures the ML classifier and the LLM see
consistent evidence.
"""
from __future__ import annotations

from collections import defaultdict
from statistics import mean, pstdev
from typing import Iterable

import numpy as np


NUMERIC_FEATURES = [
    "bytes_in_mbps", "bytes_out_mbps",
    "packets_in_pps", "packets_out_pps",
    "avg_pkt_size_bytes", "flow_count",
    "syn_rate_pps", "ack_rate_pps", "fin_rate_pps",
    "src_ip_entropy", "dst_port_entropy", "tcp_udp_ratio",
    "rtt_ms", "jitter_ms", "packet_loss_pct", "retransmit_rate_pct",
    "cpu_util_pct", "mem_util_pct", "queue_depth_pct",
    "link_up", "bgp_flaps_5min", "icmp_unreach_pps",
    "bgp_updates_per_s", "prefix_reachability_pct",
]


def feature_vector(samples: list[dict]) -> np.ndarray:
    """Collapse a window of samples on ONE link into a single feature vector
    with mean, std, max for every numeric feature. Also adds derived ratios
    that carry the signal for attack classification."""
    if not samples:
        return np.zeros(len(NUMERIC_FEATURES) * 3 + 3)

    vals = {f: np.array([float(s[f]) for s in samples]) for f in NUMERIC_FEATURES}

    parts: list[float] = []
    for f in NUMERIC_FEATURES:
        v = vals[f]
        parts.extend([float(v.mean()), float(v.std()), float(v.max())])

    # derived ratios
    pkts = vals["packets_in_pps"].mean() or 1.0
    syn_share = float(vals["syn_rate_pps"].mean() / pkts)
    ack = vals["ack_rate_pps"].mean() or 1.0
    syn_to_ack = float(vals["syn_rate_pps"].mean() / ack)
    loss_per_mbps = float(vals["packet_loss_pct"].mean() /
                          (vals["bytes_in_mbps"].mean() + 1))
    parts.extend([syn_share, syn_to_ack, loss_per_mbps])
    return np.array(parts, dtype=np.float32)


def feature_names() -> list[str]:
    names = []
    for f in NUMERIC_FEATURES:
        names.extend([f"{f}_mean", f"{f}_std", f"{f}_max"])
    names.extend(["syn_share", "syn_to_ack_ratio", "loss_per_mbps"])
    return names


def prompt_summary(samples: list[dict]) -> str:
    """Human/LLM-readable summary of a multi-link window."""
    by_link: dict[str, list[dict]] = defaultdict(list)
    for s in samples:
        by_link[s["link_id"]].append(s)

    out: list[str] = []
    for link_id, rows in sorted(by_link.items()):
        def m(f: str) -> float:
            return mean(float(r[f]) for r in rows)

        def mx(f: str) -> float:
            return max(float(r[f]) for r in rows)

        out.append(f"[{link_id}]")
        out.append(
            f"  bytes_in_mbps mean/max: {m('bytes_in_mbps'):.0f} / {mx('bytes_in_mbps'):.0f}"
            f" | pkts_in_pps mean/max: {m('packets_in_pps'):.0f} / {mx('packets_in_pps'):.0f}"
        )
        out.append(
            f"  avg_pkt: {m('avg_pkt_size_bytes'):.0f}B"
            f" | syn_rate: {m('syn_rate_pps'):.0f} pps"
            f" | src_ip_entropy: {m('src_ip_entropy'):.2f}"
            f" | tcp_udp_ratio: {m('tcp_udp_ratio'):.2f}"
        )
        out.append(
            f"  rtt: {m('rtt_ms'):.2f}ms (max {mx('rtt_ms'):.2f})"
            f" | loss: {m('packet_loss_pct'):.2f}%"
            f" | queue: {m('queue_depth_pct'):.1f}%"
            f" | link_up: {int(m('link_up'))}"
            f" | bgp_flaps: {int(mx('bgp_flaps_5min'))}"
        )
    return "\n".join(out)


def label_for_window(samples: list[dict]) -> str:
    """The majority non-normal label across the window, or 'normal'."""
    labels = [s["anomaly"] for s in samples if s["anomaly"] != "normal"]
    if not labels:
        return "normal"
    # most common non-normal
    from collections import Counter
    return Counter(labels).most_common(1)[0][0]
