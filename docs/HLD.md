# NetOps-AI — High-Level Design

## 1. Problem statement

Network operators at a multi-datacenter deployment get paged when something
breaks. They spend most of their time on three questions:

1. **What broke?** — detection
2. **Why did it break?** — root cause (often requires correlating across
   multiple links and sites)
3. **What should I do about it?** — remediation

Traditional monitoring answers #1. The operator answers #2 and #3 under
pressure, mentally stitching together 5-10 dashboards.

**NetOps-AI uses an LLM with tool access to answer #2 and #3**, grounded
in actual telemetry and past incidents, then proposes actions that a human
approves before anything runs. Classical ML handles detection, the LLM
handles reasoning, and humans stay in the loop for anything destructive.

## 2. System architecture

```mermaid
flowchart TB
    UI["Web Dashboard<br/>3-level drill-down<br/>inject · approve · inspect"]
    API["REST API<br/>FastAPI"]

    subgraph "1. Observation"
        SIM["Active simulator<br/>45 links / 2s tick<br/>injection queue"]
    end

    subgraph "2. Storage"
        DB[("SQLite<br/>time-series<br/>+ incidents")]
    end

    subgraph "3. Detection"
        RULE["Rule detector<br/>thresholds"]
        ML["ML detector<br/>RandomForest"]
        DEDUPE["Dedupe +<br/>cooldown"]
    end

    subgraph "4. Reasoning"
        AGENT["LLM agent<br/>tool-using"]
        RAG[("Incident KB<br/>TF-IDF")]
    end

    subgraph "5. Action"
        ACT["Actuators<br/>mocked"]
        GATE{"Human<br/>approval"}
    end

    ORCH["Orchestrator<br/>tick every 10s"]

    UI --> API
    API --> SIM
    API --> DB
    SIM --> DB
    DB --> RULE
    DB --> ML
    RULE --> DEDUPE
    ML --> DEDUPE
    DEDUPE --> AGENT
    RAG -.retrieves.-> AGENT
    AGENT -.tool calls.-> DB
    AGENT --> ACT
    ACT --> GATE
    GATE -->|investigate| EXEC["Execute<br/>(log line)"]
    GATE -.pending.-> PENDING["Pending queue"]
    ORCH -.drives.-> DEDUPE
    ORCH -.drives.-> AGENT
    ORCH -.drives.-> ACT
    API -.poll.-> DB
```

### Why split this way?

Each layer has one job and one interface. You can replace any layer without
touching the others:

| Layer | Files | Job | Swap with |
|---|---|---|---|
| 1. Observation | `simulator.py`, `active_sim.py` | Produce telemetry | gNMI, sFlow, IPFIX |
| 2. Storage | `storage.py` | Time-series + incidents | TimescaleDB, Postgres |
| 3. Detection | `detector.py`, `features.py` | Classify samples | XGBoost, LSTM |
| 4. Reasoning | `llm_agent.py`, `incident_store.py` | Diagnose root cause | Bedrock, vLLM, Ollama |
| 5. Action | `actuators.py` | Execute mitigations | NETCONF/gNMI + BGP |

The storage layer is the contract between producers and consumers —
everything else treats links as opaque IDs.

## 3. Topology model

Three datacenters connected by a WAN backbone ring, each with two edge
routers uplinking to two upstream transit providers. Inside each DC is a
classical 2-spine × 4-leaf fabric.

```mermaid
flowchart TB
    T1["transit-att"]
    T2["transit-tata"]

    subgraph DC1["dc-east"]
        E1A["edge1"] & E1B["edge2"]
        S1A["spine1"] & S1B["spine2"]
        L1A["leaf1"] & L1B["leaf2"] & L1C["leaf3"] & L1D["leaf4"]
        E1A --- S1A & S1B
        E1B --- S1A & S1B
        S1A --- L1A & L1B & L1C & L1D
        S1B --- L1A & L1B & L1C & L1D
    end

    subgraph DC2["dc-west"]
        E2A["edge1"] & E2B["edge2"]
    end

    subgraph DC3["dc-eu"]
        E3A["edge1"] & E3B["edge2"]
    end

    T1 --- E1A
    T1 --- E2A
    T1 --- E3A
    T2 --- E1B
    T2 --- E2B
    T2 --- E3B

    DC1 <-.WAN.-> DC2
    DC2 <-.WAN.-> DC3
    DC3 <-.WAN.-> DC1
```

**Link counts: 45 total**
- Per site: 8 fabric + 4 core-edge + 2 transit = 14
- × 3 sites = 42
- + 3 WAN backbone ring links = 45

**Link ID format:**
| Link | Example |
|---|---|
| Fabric (leaf-spine) | `dc-east/leaf1-spine2` |
| Core (spine-edge) | `dc-east/spine1-edge1` |
| Transit uplink | `dc-east/edge1-transit-att` |
| WAN backbone | `wan/dc-east-dc-west` |

## 4. Anomaly catalog

11 types spanning all three tiers. Each has a distinctive **combination**
of features (not a single threshold), which is what makes detection work.

| Anomaly | Tier | Signature |
|---|---|---|
| `ddos_syn` | fabric | pps ↑↑↑, pkt size → 64B, syn rate ↑↑↑, src entropy ↑ |
| `ddos_amp` | fabric | bytes ↑↑↑, pkt size → 1200B, UDP-dominant, src entropy ↓ |
| `link_down` | fabric | all counters zero, link_up=0, BGP flaps |
| `congestion` | fabric | queue + rtt + loss rising together |
| `silent_loss` | fabric | loss + retransmits up, **volume normal** |
| `microburst` | fabric | brief 8× pps spike, queue fills, self-resolves |
| `bgp_flap` | edge | bgp_updates/s ↑↑, reachability oscillating |
| `transit_blackhole` | transit | loss very high, reachability down, **BGP still up** |
| `wan_latency` | WAN | rtt ↑↑, loss normal (path-length not congestion) |
| `policer_drop` | edge | loss high, **queue low** (drops at ingress) |
| `asymmetric_routing` | edge | forward/return rates diverge, retransmits spike |

## 5. The agent's tool interface

This is the layer that distinguishes NetOps-AI from normal monitoring.
A detection tells you something is wrong. It doesn't tell you why or
what to do. The agent calls tools to gather evidence, then reasons.

| Tool | Returns |
|---|---|
| `get_metrics(link_id, start, end)` | Window summary for one link |
| `get_topology(link_id)` | Leaf, spine, sibling links, redundant paths |
| `get_neighbor_state(link_id)` | Current state of sibling links |
| `query_incident_history(query, k)` | Top-k similar past incidents (RAG) |

The agent returns structured JSON:

```json
{
  "root_cause": "Traffic shift from failed link dc-eu/leaf3-spine2 (not originated locally)",
  "confidence": 0.9,
  "evidence": [
    "Sibling dc-eu/leaf3-spine2 is DOWN — likely root cause",
    "Queue depth 30% mean (peak 55%)",
    "RTT 1.40ms, loss 0.26%"
  ],
  "correlated_links": ["dc-eu/leaf3-spine2"],
  "suggested_actions": [
    {"action": "investigate", "target": "dc-eu/leaf3-spine2",
     "requires_approval": false}
  ],
  "references_past_incidents": ["INC-1199"]
}
```

## 6. The example that justifies the architecture

**Injection:** `link_down` on `dc-eu/leaf3-spine2` with severity 1.0

Two symptoms appear simultaneously:
1. That link goes to `link_up=0` with BGP flaps
2. Sibling `dc-eu/leaf3-spine1` absorbs the shifted traffic → queue fills,
   RTT rises, loss climbs. The detector labels it `congestion`.

**Naive pipeline (rules only):**
- Incident 2 on `leaf3-spine1` → "congestion, suggest ECN marking"

That diagnosis is wrong. The fix isn't ECN-marking the congested link;
it's investigating why the sibling failed.

**NetOps-AI pipeline:**
- Agent calls `get_neighbor_state("dc-eu/leaf3-spine1")`, **sees the
  sibling is DOWN**, returns: *"Traffic shift from failed link
  dc-eu/leaf3-spine2 (not originated locally)"* with action
  `investigate dc-eu/leaf3-spine2` — the real culprit.

The rules can't reach that conclusion because they don't reason about
topology. The agent can, because it has a tool that queries topology.

## 7. Dashboard drill-down (UX)

Azure Network Watcher-style hierarchical view. Breadcrumb navigation at
top, clickable nodes drill one level deeper.

```
Global > dc-east > fabric
```

**Level 0 — Global**: 3 DC boxes with alert counts, WAN ring between them,
transit peers at top. DC color and badge reflect worst anomaly inside.

**Level 1 — Site**: Transit peers → edge routers → spines → fabric
summary box with "Expand Fabric" button.

**Level 2 — Fabric**: Full 2 spines × 4 leaves with 8 curved links. Color
coding: green=healthy, yellow=anomaly, red solid=ddos, red dashed=down.
Stroke width proportional to utilization.

## 8. What the design deliberately does NOT do

**No streaming/Kafka/pub-sub.** Direct writes to SQLite are simpler and
fast enough. If you scale to 100K+ samples/sec or multi-region, put Kafka
in front of the store — the interface doesn't change.

**No autonomous remediation.** The actuators propose; humans dispose. Any
action modifying production (BGP drain, rate limit, null-route) requires
explicit approval before executing. The approval gate is a single Boolean
in the action schema.

**No agent-operated prevention.** The agent explains what happened. It
doesn't autonomously change config, modify ACLs, or touch routing. That's
the boundary, and it's the right boundary for production today.

## 9. What this gives you

- **A reference for LLM-augmented ops** — detection → evidence collection →
  reasoning → action → approval, wired end-to-end, on one laptop.
- **Labeled ground truth** — the simulator produces known anomalies, so
  you can measure detector accuracy, agent diagnosis quality, and action
  appropriateness as separate metrics.
- **A portable architecture** — the `Sample` schema maps to CIC-DDoS2019
  / CAIDA / gNMI field names cleanly.
- **A testable agent** — the 4 tool dispatchers let you unit-test agent
  behavior without a live network.
- **A safe default** — the approval gate stops the LLM from touching
  anything destructive without a human's explicit click.
