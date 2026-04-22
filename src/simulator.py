"""
Datacenter fabric simulator.

Streams realistic per-interface telemetry and injects labeled anomalies:
  ddos_syn, ddos_amp, link_down, congestion, silent_loss, microburst

The sibling-link shift (congestion caused by a neighbor's failure) is
emitted as a labeled "congestion" sample so a model has to use topology
context to infer root cause — this is deliberate.

Use:
    sim = Simulator(seed=42)
    for sample in sim.stream(minutes=60, interval_s=10):
        do_something(sample)

Or produce a batch CSV:
    samples, incidents = sim.batch(minutes=60, interval_s=10)
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta
from typing import Iterator, Optional, Callable


SPINES = ["spine1", "spine2"]
LEAVES = ["leaf1", "leaf2", "leaf3", "leaf4"]

# Multi-site hierarchy
SITES = ["dc-east", "dc-west", "dc-eu"]
EDGES_PER_SITE = ["edge1", "edge2"]
TRANSITS = ["transit-att", "transit-tata"]    # upstream providers

# Server hardware catalog
SERVERS_PER_LEAF = 2      # 2 per leaf x 4 leaves x 3 sites = 24 servers
HARDWARE = [
    {"vendor": "dell", "model": "PowerEdge R750",   "cores": 64, "ram_gb": 1024, "nic_gbps": 25},
    {"vendor": "hpe",  "model": "ProLiant DL380",   "cores": 64, "ram_gb": 1024, "nic_gbps": 25},
    {"vendor": "ibm",  "model": "Power S1022",      "cores": 24, "ram_gb": 512,  "nic_gbps": 25},
]
OS_CHOICES = [
    {"family": "rhel",   "version": "9.3"},
    {"family": "ubuntu", "version": "22.04"},
]

ANOMALIES = (
    # intra-DC (fabric)
    "ddos_syn", "ddos_amp", "link_down", "congestion",
    "silent_loss", "microburst",
    # WAN / edge
    "bgp_flap", "transit_blackhole", "wan_latency",
    "policer_drop", "asymmetric_routing",
    # Server-level
    "cpu_saturation", "memory_pressure", "disk_full",
    "nic_flap", "kernel_panic", "high_context_switches",
    "security_denial_storm",
)

LINK_TYPES = ("leaf_spine", "dc_edge", "wan", "transit")


@dataclass
class Sample:
    timestamp: str
    link_id: str
    leaf: str                            # for fabric links; blank otherwise
    spine: str                           # for fabric links; blank otherwise
    # volume
    bytes_in_mbps: float
    bytes_out_mbps: float
    packets_in_pps: float
    packets_out_pps: float
    avg_pkt_size_bytes: float
    flow_count: int
    # protocol mix / entropy
    syn_rate_pps: float
    ack_rate_pps: float
    fin_rate_pps: float
    src_ip_entropy: float
    dst_port_entropy: float
    tcp_udp_ratio: float
    # path quality
    rtt_ms: float
    jitter_ms: float
    packet_loss_pct: float
    retransmit_rate_pct: float
    # device health
    cpu_util_pct: float
    mem_util_pct: float
    queue_depth_pct: float
    # control plane
    link_up: int
    bgp_flaps_5min: int
    icmp_unreach_pps: float
    # label
    anomaly: str
    severity: float
    # NEW — topology context (optional for backwards compat)
    site: str = ""                       # "dc-east" / "dc-west" / "dc-eu" / "wan"
    link_type: str = "leaf_spine"        # one of LINK_TYPES
    endpoint_a: str = ""                 # generalized endpoints for non-fabric links
    endpoint_b: str = ""
    bgp_updates_per_s: float = 0.0       # for detecting BGP flap storms
    prefix_reachability_pct: float = 100.0  # % of advertised prefixes reachable


@dataclass
class Server:
    """Hardware inventory — static per-deploy."""
    server_id: str        # "dc-east/leaf1/srv01"
    site: str             # "dc-east"
    leaf: str             # "leaf1"
    rack_position: int    # 1..SERVERS_PER_LEAF
    vendor: str           # "dell" | "hpe" | "ibm"
    model: str            # "PowerEdge R750"
    os_family: str        # "rhel" | "ubuntu"
    os_version: str       # "9.3"
    cores: int
    ram_gb: int
    nic_gbps: int


@dataclass
class ServerSample:
    """One telemetry sample per server per tick. Same cadence as link samples."""
    timestamp: str
    server_id: str
    # compute
    cpu_util_pct: float
    load_avg_1m: float
    context_switches_per_s: float
    # memory
    mem_used_pct: float
    swap_used_pct: float
    oom_kills_5min: int
    # disk
    disk_used_pct: float
    disk_io_wait_ms: float
    disk_errors_5min: int
    # network (from the server's perspective — complements the leaf's view)
    nic_rx_mbps: float
    nic_tx_mbps: float
    nic_errors_5min: int
    nic_flaps_5min: int
    tcp_retrans_rate: float
    tcp_listen_drops: int
    # processes
    process_count: int
    zombie_count: int
    # health / security
    reachable: int        # 1=responding to ICMP from leaf, 0=silent
    security_denials_5min: int  # SELinux or AppArmor
    # inventory for easy join
    site: str
    leaf: str
    vendor: str
    os_family: str
    # label
    anomaly: str
    severity: float


@dataclass
class Scenario:
    start: datetime
    end: datetime
    anomaly: str
    target_link: str
    severity: float = 0.8
    sibling_link: Optional[str] = None


# ---------------------------------------------------------------------------
# Topology & baseline traffic
# ---------------------------------------------------------------------------
def build_links(rng: random.Random) -> list[dict]:
    """Build the full multi-site topology.

    Per site:
      - 4 leaves × 2 spines        = 8 fabric links
      - 2 spines × 2 edges         = 4 core→edge links
    Cross-site:
      - Each edge connects to 1 transit provider
      - DC-to-DC WAN links (ring: east↔west, west↔eu, eu↔east)
    """
    links: list[dict] = []

    # 1. Intra-DC fabric — per site
    for site in SITES:
        for leaf in LEAVES:
            for spine in SPINES:
                links.append({
                    "link_id": f"{site}/{leaf}-{spine}",
                    "leaf": leaf, "spine": spine,
                    "site": site,
                    "link_type": "leaf_spine",
                    "endpoint_a": f"{site}/{spine}",
                    "endpoint_b": f"{site}/{leaf}",
                    "capacity_gbps": 100.0,
                    "baseline_util": rng.uniform(0.15, 0.35),
                })

        # 2. DC core → edge (each spine connects to each edge router)
        for spine in SPINES:
            for edge in EDGES_PER_SITE:
                links.append({
                    "link_id": f"{site}/{spine}-{edge}",
                    "leaf": "", "spine": spine,
                    "site": site,
                    "link_type": "dc_edge",
                    "endpoint_a": f"{site}/{spine}",
                    "endpoint_b": f"{site}/{edge}",
                    "capacity_gbps": 400.0,     # north-south is fatter
                    "baseline_util": rng.uniform(0.20, 0.40),
                })

        # 3. Transit uplinks — each edge to one transit provider (alternating)
        for i, edge in enumerate(EDGES_PER_SITE):
            transit = TRANSITS[i % len(TRANSITS)]
            links.append({
                "link_id": f"{site}/{edge}-{transit}",
                "leaf": "", "spine": "",
                "site": site,
                "link_type": "transit",
                "endpoint_a": f"{site}/{edge}",
                "endpoint_b": transit,
                "capacity_gbps": 100.0,
                "baseline_util": rng.uniform(0.10, 0.30),
            })

    # 4. WAN backbone — ring between sites (full mesh would be 3 links for 3 sites,
    # ring also gives 3 links and is how most backbones are built)
    wan_pairs = [("dc-east", "dc-west"), ("dc-west", "dc-eu"), ("dc-eu", "dc-east")]
    for a, b in wan_pairs:
        links.append({
            "link_id": f"wan/{a}-{b}",
            "leaf": "", "spine": "",
            "site": "wan",
            "link_type": "wan",
            "endpoint_a": a,
            "endpoint_b": b,
            "capacity_gbps": 200.0,
            "baseline_util": rng.uniform(0.25, 0.50),
        })

    return links


def build_servers(rng: random.Random) -> list[Server]:
    """Build the server inventory.

    For each leaf, we attach SERVERS_PER_LEAF servers with a deterministic
    (but mixed) hardware + OS distribution. Uses a per-leaf seed so the
    inventory is stable across restarts.
    """
    servers: list[Server] = []
    for site in SITES:
        for leaf in LEAVES:
            # Use a stable hash across Python runs (zlib.crc32 is deterministic,
            # unlike built-in hash() which is randomized via PYTHONHASHSEED).
            import zlib
            leaf_seed = zlib.crc32(f"{site}/{leaf}".encode()) & 0xFFFF_FFFF
            leaf_rng = random.Random(leaf_seed)
            for pos in range(1, SERVERS_PER_LEAF + 1):
                hw = leaf_rng.choice(HARDWARE)
                os_ = leaf_rng.choice(OS_CHOICES)
                vendor = hw["vendor"]
                servers.append(Server(
                    server_id=f"{site}/{leaf}/srv{pos:02d}-{vendor}",
                    site=site, leaf=leaf,
                    rack_position=pos,
                    vendor=vendor, model=hw["model"],
                    os_family=os_["family"], os_version=os_["version"],
                    cores=hw["cores"], ram_gb=hw["ram_gb"],
                    nic_gbps=hw["nic_gbps"],
                ))
    return servers


def baseline_server_sample(
    t: datetime, srv: Server, rng: random.Random,
) -> ServerSample:
    """Healthy baseline telemetry for one server.

    Baselines vary slightly by vendor (Power servers run hotter on CPU but
    cooler on ctx-switches in our model) to add realism. Diurnal pattern
    applies to load-generating metrics but not to memory/disk which accumulate.
    """
    diurnal_factor = diurnal(t)
    # CPU baseline: 10-30% depending on diurnal
    cpu = max(5.0, min(95.0, rng.uniform(12, 28) * diurnal_factor))
    load_1m = cpu / 100 * srv.cores * rng.uniform(0.6, 1.1)
    ctx = rng.uniform(4000, 12000) * diurnal_factor
    if srv.vendor == "ibm":       # Power10 has fewer cores but higher per-core throughput
        ctx *= 0.6
        load_1m *= 1.3

    mem = rng.uniform(40, 65)
    swap = rng.uniform(0, 3)
    disk = rng.uniform(35, 75)

    nic_rx = rng.uniform(800, 2500) * diurnal_factor
    nic_tx = rng.uniform(400, 1800) * diurnal_factor

    return ServerSample(
        timestamp=t.isoformat(),
        server_id=srv.server_id,
        cpu_util_pct=round(cpu, 1),
        load_avg_1m=round(load_1m, 2),
        context_switches_per_s=round(ctx, 0),
        mem_used_pct=round(mem, 1),
        swap_used_pct=round(swap, 2),
        oom_kills_5min=0,
        disk_used_pct=round(disk, 1),
        disk_io_wait_ms=round(rng.uniform(0.5, 3.5), 2),
        disk_errors_5min=0,
        nic_rx_mbps=round(nic_rx, 1),
        nic_tx_mbps=round(nic_tx, 1),
        nic_errors_5min=0,
        nic_flaps_5min=0,
        tcp_retrans_rate=round(rng.uniform(0.05, 0.4), 3),
        tcp_listen_drops=0,
        process_count=int(rng.gauss(340, 40)),
        zombie_count=0,
        reachable=1,
        security_denials_5min=0,
        site=srv.site, leaf=srv.leaf,
        vendor=srv.vendor, os_family=srv.os_family,
        anomaly="normal", severity=0.0,
    )


# ---------- Server-level anomaly transforms ----------

def apply_cpu_saturation(s: ServerSample, sev: float) -> ServerSample:
    s.cpu_util_pct = min(99.9, 85 + 14 * sev)
    s.load_avg_1m *= 3 + 5 * sev   # load climbs faster than CPU — queued processes
    s.context_switches_per_s *= 2 + 3 * sev
    s.tcp_retrans_rate += 0.3 * sev
    s.anomaly, s.severity = "cpu_saturation", round(sev, 2)
    return s


def apply_memory_pressure(s: ServerSample, sev: float) -> ServerSample:
    s.mem_used_pct = min(99.5, 90 + 9 * sev)
    s.swap_used_pct = min(99, 30 + 60 * sev)
    s.oom_kills_5min = int(1 + 8 * sev)
    s.context_switches_per_s *= 1.5 + sev   # kernel thrashing
    s.disk_io_wait_ms += 30 * sev            # swap churn on disk
    s.anomaly, s.severity = "memory_pressure", round(sev, 2)
    return s


def apply_disk_full(s: ServerSample, sev: float) -> ServerSample:
    s.disk_used_pct = min(99.9, 92 + 7 * sev)
    s.disk_io_wait_ms = 50 + 100 * sev
    s.disk_errors_5min = int(sev * 15)
    s.tcp_retrans_rate += 2 * sev   # app-level impact: log writes stall, responses delayed
    s.anomaly, s.severity = "disk_full", round(sev, 2)
    return s


def apply_nic_flap(s: ServerSample, sev: float) -> ServerSample:
    s.nic_flaps_5min = int(3 + 12 * sev)
    s.nic_errors_5min = int(50 + 500 * sev)
    s.nic_rx_mbps *= max(0.3, 1 - sev)    # throughput drops during flaps
    s.nic_tx_mbps *= max(0.3, 1 - sev)
    s.tcp_retrans_rate += 4 * sev
    s.anomaly, s.severity = "nic_flap", round(sev, 2)
    return s


def apply_kernel_panic(s: ServerSample, sev: float) -> ServerSample:
    """Kernel panic: host stops responding entirely.
    All network and process counters zero out; reachable=0."""
    s.reachable = 0
    s.cpu_util_pct = 0.0
    s.load_avg_1m = 0.0
    s.context_switches_per_s = 0
    s.mem_used_pct = 0.0
    s.swap_used_pct = 0.0
    s.nic_rx_mbps = 0.0
    s.nic_tx_mbps = 0.0
    s.process_count = 0
    s.tcp_retrans_rate = 0.0
    s.anomaly, s.severity = "kernel_panic", round(sev, 2)
    return s


def apply_high_context_switches(s: ServerSample, sev: float) -> ServerSample:
    """Runaway context switching without CPU load — classic 'thundering herd'
    or badly-configured thread pool. CPU looks fine, but the box is actually
    doing nothing useful."""
    s.context_switches_per_s = 100_000 + 400_000 * sev
    s.cpu_util_pct = min(70, s.cpu_util_pct + 20 * sev)  # some CPU rise but not saturation
    s.load_avg_1m *= 2 + 2 * sev
    s.anomaly, s.severity = "high_context_switches", round(sev, 2)
    return s


def apply_security_denial_storm(s: ServerSample, sev: float) -> ServerSample:
    """SELinux or AppArmor is denying syscalls en masse. Usually a
    misconfigured deployment or an actual compromise attempt."""
    s.security_denials_5min = int(20 + 200 * sev)
    # Only rhel has SELinux enforcing; ubuntu has apparmor; either triggers this
    s.anomaly, s.severity = "security_denial_storm", round(sev, 2)
    return s


SERVER_ANOMALY_FUNCS: dict[str, Callable[[ServerSample, float], ServerSample]] = {
    "cpu_saturation": apply_cpu_saturation,
    "memory_pressure": apply_memory_pressure,
    "disk_full": apply_disk_full,
    "nic_flap": apply_nic_flap,
    "kernel_panic": apply_kernel_panic,
    "high_context_switches": apply_high_context_switches,
    "security_denial_storm": apply_security_denial_storm,
}


def diurnal(t: datetime) -> float:
    h = t.hour + t.minute / 60.0
    return 0.9 + 0.4 * math.cos((h - 14) / 24 * 2 * math.pi)


def baseline_sample(t: datetime, link: dict, rng: random.Random) -> Sample:
    util = max(0.05, min(link["baseline_util"] * diurnal(t) * rng.uniform(0.9, 1.1), 0.9))
    mbps_in = link["capacity_gbps"] * 1000 * util * rng.uniform(0.8, 1.0)
    mbps_out = link["capacity_gbps"] * 1000 * util * rng.uniform(0.8, 1.0)
    avg_pkt = rng.uniform(600, 900)
    pps_in = (mbps_in * 1e6 / 8) / avg_pkt
    pps_out = (mbps_out * 1e6 / 8) / avg_pkt
    flows = max(100, int(rng.gauss(8000, 1500) * util))

    # Link-type affects RTT baseline — WAN has real propagation delay
    link_type = link.get("link_type", "leaf_spine")
    if link_type == "wan":
        base_rtt = rng.uniform(15, 40)       # transcontinental
    elif link_type == "transit":
        base_rtt = rng.uniform(3, 10)
    elif link_type == "dc_edge":
        base_rtt = rng.uniform(0.5, 1.5)
    else:
        base_rtt = rng.uniform(0.15, 0.60)   # intra-fabric

    return Sample(
        timestamp=t.isoformat(),
        link_id=link["link_id"],
        leaf=link.get("leaf", ""),
        spine=link.get("spine", ""),
        bytes_in_mbps=round(mbps_in, 2),
        bytes_out_mbps=round(mbps_out, 2),
        packets_in_pps=round(pps_in, 0),
        packets_out_pps=round(pps_out, 0),
        avg_pkt_size_bytes=round(avg_pkt, 1),
        flow_count=flows,
        syn_rate_pps=round(pps_in * rng.uniform(0.02, 0.05), 0),
        ack_rate_pps=round(pps_in * rng.uniform(0.55, 0.70), 0),
        fin_rate_pps=round(pps_in * rng.uniform(0.01, 0.03), 0),
        src_ip_entropy=round(rng.uniform(9.5, 11.5), 2),
        dst_port_entropy=round(rng.uniform(6.0, 8.5), 2),
        tcp_udp_ratio=round(rng.uniform(3.0, 6.0), 2),
        rtt_ms=round(base_rtt, 3),
        jitter_ms=round(rng.uniform(0.01, 0.08), 3),
        packet_loss_pct=round(rng.uniform(0.0, 0.02), 4),
        retransmit_rate_pct=round(rng.uniform(0.05, 0.25), 3),
        cpu_util_pct=round(rng.uniform(15, 35), 1),
        mem_util_pct=round(rng.uniform(40, 55), 1),
        queue_depth_pct=round(rng.uniform(2, 15), 1),
        link_up=1,
        bgp_flaps_5min=0,
        icmp_unreach_pps=round(rng.uniform(0, 2), 2),
        anomaly="normal",
        severity=0.0,
        site=link.get("site", ""),
        link_type=link_type,
        endpoint_a=link.get("endpoint_a", ""),
        endpoint_b=link.get("endpoint_b", ""),
        bgp_updates_per_s=round(rng.uniform(0.0, 0.5), 2),
        prefix_reachability_pct=100.0,
    )


# ---------------------------------------------------------------------------
# Anomaly transforms
# ---------------------------------------------------------------------------
def apply_ddos_syn(s: Sample, sev: float) -> Sample:
    s.packets_in_pps *= 1 + 15 * sev
    s.avg_pkt_size_bytes = max(64, 64 + (s.avg_pkt_size_bytes - 64) * (1 - sev))
    s.bytes_in_mbps *= 1 + 2 * sev
    s.flow_count = int(s.flow_count * (1 + 20 * sev))
    s.syn_rate_pps = s.packets_in_pps * min(0.85, 0.05 + 0.8 * sev)
    s.ack_rate_pps *= 1 - 0.5 * sev
    s.src_ip_entropy = min(15.0, s.src_ip_entropy + 3 * sev)
    s.dst_port_entropy = max(1.0, s.dst_port_entropy - 4 * sev)
    s.cpu_util_pct = min(99, s.cpu_util_pct + 40 * sev)
    s.queue_depth_pct = min(99, s.queue_depth_pct + 50 * sev)
    s.retransmit_rate_pct += 2 * sev
    s.anomaly, s.severity = "ddos_syn", round(sev, 2)
    return s


def apply_ddos_amp(s: Sample, sev: float) -> Sample:
    s.bytes_in_mbps *= 1 + 20 * sev
    s.packets_in_pps *= 1 + 4 * sev
    s.avg_pkt_size_bytes = min(1500, s.avg_pkt_size_bytes + 600 * sev)
    s.tcp_udp_ratio = max(0.1, s.tcp_udp_ratio * (1 - 0.9 * sev))
    s.src_ip_entropy = max(3.0, s.src_ip_entropy - 4 * sev)
    s.dst_port_entropy = max(1.0, s.dst_port_entropy - 3 * sev)
    s.queue_depth_pct = min(99, s.queue_depth_pct + 60 * sev)
    s.packet_loss_pct += 2 * sev
    s.rtt_ms += 5 * sev
    s.anomaly, s.severity = "ddos_amp", round(sev, 2)
    return s


def apply_link_down(s: Sample, sev: float) -> Sample:
    s.link_up = 0
    s.bytes_in_mbps = s.bytes_out_mbps = 0.0
    s.packets_in_pps = s.packets_out_pps = 0.0
    s.flow_count = 0
    s.syn_rate_pps = s.ack_rate_pps = s.fin_rate_pps = 0
    s.queue_depth_pct = 0
    s.bgp_flaps_5min = random.randint(2, 8)
    s.icmp_unreach_pps = random.uniform(50, 500)
    s.anomaly, s.severity = "link_down", 1.0
    return s


def apply_sibling_shift(s: Sample, sev: float) -> Sample:
    """Traffic absorbed from a failed sibling — labeled congestion, root
    cause is the sibling's link_down (model must correlate across links)."""
    s.bytes_in_mbps *= 1 + 0.9 * sev
    s.bytes_out_mbps *= 1 + 0.9 * sev
    s.packets_in_pps *= 1 + 0.9 * sev
    s.packets_out_pps *= 1 + 0.9 * sev
    s.queue_depth_pct = min(99, s.queue_depth_pct + 40 * sev)
    s.rtt_ms += 2 * sev
    s.jitter_ms += 1 * sev
    s.packet_loss_pct += 0.5 * sev
    s.anomaly, s.severity = "congestion", round(sev, 2)
    return s


def apply_congestion(s: Sample, sev: float) -> Sample:
    s.bytes_in_mbps *= 1 + 0.6 * sev
    s.queue_depth_pct = min(99, s.queue_depth_pct + 60 * sev)
    s.rtt_ms += 8 * sev
    s.jitter_ms += 2 * sev
    s.packet_loss_pct += 1.5 * sev
    s.retransmit_rate_pct += 3 * sev
    s.anomaly, s.severity = "congestion", round(sev, 2)
    return s


def apply_silent_loss(s: Sample, sev: float) -> Sample:
    """Volume normal, loss + retransmits elevated. Must not change pps/bps."""
    s.packet_loss_pct += 3 * sev
    s.retransmit_rate_pct += 5 * sev
    s.jitter_ms += 0.5 * sev
    s.rtt_ms += 1 * sev
    s.anomaly, s.severity = "silent_loss", round(sev, 2)
    return s


def apply_microburst(s: Sample, sev: float) -> Sample:
    s.bytes_in_mbps *= 1 + 8 * sev
    s.packets_in_pps *= 1 + 8 * sev
    s.queue_depth_pct = min(99, s.queue_depth_pct + 70 * sev)
    s.packet_loss_pct += 0.3 * sev
    s.anomaly, s.severity = "microburst", round(sev, 2)
    return s


def apply_bgp_flap(s: Sample, sev: float) -> Sample:
    """BGP flap storm: high update rate, oscillating reachability, some
    prefix churn. Volume may be normal — this is a control-plane event."""
    s.bgp_updates_per_s = 50 + 200 * sev          # normal ~0.5, flap ~50-250
    s.bgp_flaps_5min = int(3 + 15 * sev)
    s.prefix_reachability_pct = 100 - 30 * sev    # some prefixes missing
    s.retransmit_rate_pct += 2 * sev              # sessions re-establishing
    s.rtt_ms += 5 * sev                           # route selection churn
    s.anomaly, s.severity = "bgp_flap", round(sev, 2)
    return s


def apply_transit_blackhole(s: Sample, sev: float) -> Sample:
    """Transit announces prefixes but silently drops packets. Classic ops
    nightmare: BGP looks healthy, packets disappear. Look for:
      - volume steady (BGP still forwarding)
      - loss% very high
      - retransmits elevated
      - reachability degraded
    """
    s.packet_loss_pct += 15 * sev                  # massive loss
    s.retransmit_rate_pct += 12 * sev
    s.prefix_reachability_pct = 100 - 40 * sev
    # Volume stays "normal" — packets ingress, never egress
    s.bytes_out_mbps *= (1 - 0.7 * sev)
    s.packets_out_pps *= (1 - 0.7 * sev)
    s.anomaly, s.severity = "transit_blackhole", round(sev, 2)
    return s


def apply_wan_latency(s: Sample, sev: float) -> Sample:
    """WAN circuit degradation or path reroute onto a longer backup.
    Latency jumps, jitter rises, volume unaffected."""
    s.rtt_ms += 30 * sev                           # +30ms is a big deal on WAN
    s.jitter_ms += 4 * sev
    s.retransmit_rate_pct += 1 * sev
    s.anomaly, s.severity = "wan_latency", round(sev, 2)
    return s


def apply_policer_drop(s: Sample, sev: float) -> Sample:
    """Edge policer is dropping legitimate traffic because it was configured
    too aggressively (or an attack pushed volume past the policer threshold).
    Symptoms: high loss, byte rate capped, queue NOT elevated (drops at ingress)."""
    s.packet_loss_pct += 8 * sev
    s.retransmit_rate_pct += 5 * sev
    s.bytes_in_mbps = min(s.bytes_in_mbps, 80000)  # capped at policer
    # Queue stays low — policer drops before queuing
    s.anomaly, s.severity = "policer_drop", round(sev, 2)
    return s


def apply_asymmetric_routing(s: Sample, sev: float) -> Sample:
    """Forward and return paths differ. Breaks stateful firewalls and causes
    retransmit storms. Packets_in and packets_out diverge significantly."""
    s.packets_out_pps *= (1 - 0.5 * sev)           # return path elsewhere
    s.bytes_out_mbps *= (1 - 0.5 * sev)
    s.retransmit_rate_pct += 8 * sev
    s.packet_loss_pct += 1 * sev
    s.anomaly, s.severity = "asymmetric_routing", round(sev, 2)
    return s


ANOMALY_FUNCS: dict[str, Callable[[Sample, float], Sample]] = {
    "ddos_syn": apply_ddos_syn,
    "ddos_amp": apply_ddos_amp,
    "link_down": apply_link_down,
    "congestion": apply_congestion,
    "silent_loss": apply_silent_loss,
    "microburst": apply_microburst,
    "bgp_flap": apply_bgp_flap,
    "transit_blackhole": apply_transit_blackhole,
    "wan_latency": apply_wan_latency,
    "policer_drop": apply_policer_drop,
    "asymmetric_routing": apply_asymmetric_routing,
}


# ---------------------------------------------------------------------------
# Scenario scheduler
# ---------------------------------------------------------------------------
def build_scenarios(
    start: datetime, end: datetime, links: list[dict], rng: random.Random,
) -> list[Scenario]:
    scenarios: list[Scenario] = []
    window = (end - start).total_seconds()

    def rand_window(min_s: int, max_s: int,
                    earliest_offset: float = 300,
                    latest_offset: Optional[float] = None) -> tuple[datetime, datetime]:
        dur = rng.randint(min_s, max_s)
        upper = latest_offset if latest_offset is not None else max(earliest_offset + 1, window - dur - 300)
        offset = rng.uniform(earliest_offset, upper)
        s = start + timedelta(seconds=offset)
        return s, s + timedelta(seconds=dur)

    # SYN flood — fires early so demos show an incident within ~1-2 minutes
    # of sim time (≈15 wall-seconds at 8x playback speed)
    s, e = rand_window(300, 600, earliest_offset=60, latest_offset=240)
    scenarios.append(Scenario(s, e, "ddos_syn", rng.choice(links)["link_id"],
                              severity=rng.uniform(0.6, 1.0)))
    # Amplification
    s, e = rand_window(180, 360)
    scenarios.append(Scenario(s, e, "ddos_amp", rng.choice(links)["link_id"],
                              severity=rng.uniform(0.5, 0.9)))
    # Link down + sibling shift
    s, e = rand_window(240, 480)
    leaf = rng.choice(LEAVES)
    leaf_links = [l for l in links if l["leaf"] == leaf]
    down, sib = rng.sample(leaf_links, 2)
    scenarios.append(Scenario(s, e, "link_down", down["link_id"],
                              severity=1.0, sibling_link=sib["link_id"]))
    # Congestion
    s, e = rand_window(300, 900)
    scenarios.append(Scenario(s, e, "congestion", rng.choice(links)["link_id"],
                              severity=rng.uniform(0.4, 0.9)))
    # Silent loss
    s, e = rand_window(600, 1800)
    scenarios.append(Scenario(s, e, "silent_loss", rng.choice(links)["link_id"],
                              severity=rng.uniform(0.3, 0.7)))
    # Microburst
    s, e = rand_window(10, 30)
    scenarios.append(Scenario(s, e, "microburst", rng.choice(links)["link_id"],
                              severity=rng.uniform(0.7, 1.0)))
    return scenarios


def active_scenario(
    scenarios: list[Scenario], t: datetime, link_id: str,
) -> Optional[tuple[Scenario, str]]:
    for sc in scenarios:
        if sc.start <= t <= sc.end:
            if sc.target_link == link_id:
                return sc, "target"
            if sc.sibling_link == link_id:
                return sc, "sibling"
    return None


# ---------------------------------------------------------------------------
# Simulator
# ---------------------------------------------------------------------------
class Simulator:
    def __init__(self, seed: int = 42, start: Optional[datetime] = None):
        self.rng = random.Random(seed)
        self.start_time = start or datetime(2026, 1, 15, 9, 0, 0)
        self.links = build_links(self.rng)
        self.scenarios: list[Scenario] = []

    def stream(
        self, minutes: int = 60, interval_s: int = 10,
    ) -> Iterator[Sample]:
        """Yield Samples one at a time (useful for real-time pipelines)."""
        end_time = self.start_time + timedelta(minutes=minutes)
        self.scenarios = build_scenarios(self.start_time, end_time, self.links, self.rng)
        t = self.start_time
        while t < end_time:
            for link in self.links:
                s = baseline_sample(t, link, self.rng)
                active = active_scenario(self.scenarios, t, link["link_id"])
                if active:
                    sc, role = active
                    if role == "target":
                        s = ANOMALY_FUNCS[sc.anomaly](s, sc.severity)
                    elif role == "sibling" and sc.anomaly == "link_down":
                        s = apply_sibling_shift(s, sc.severity)
                yield s
            t += timedelta(seconds=interval_s)

    def batch(
        self, minutes: int = 60, interval_s: int = 10,
    ) -> tuple[list[Sample], list[Scenario]]:
        samples = list(self.stream(minutes, interval_s))
        return samples, self.scenarios
