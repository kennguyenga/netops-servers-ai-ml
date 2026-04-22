# NetOps-AI

**LLM-assisted incident diagnosis for multi-site datacenter networks.**

Simulates a 3-DC fabric with WAN backbone, injects 11 classes of realistic
anomalies through a web UI, detects them with rules + ML, diagnoses them
with an LLM agent grounded in past incidents via RAG, and proposes
mitigations through a human-in-the-loop approval gate.

Runs end-to-end on a laptop with zero external services. Drop in an
Anthropic API key to replace the rule-based fallback with real Claude.

![NetOps-AI global view showing three datacenters with alerts, WAN backbone, and live incidents panel](docs/screenshots/01-global.png)

---

## Why this exists

Network operators get paged and spend most of their time on three questions:
1. **What broke?** — detection
2. **Why?** — root cause, usually requires correlating across links and sites
3. **What do I do?** — remediation

Traditional monitoring answers #1. NetOps-AI uses classical ML for detection,
an LLM with tool access for #2 and #3, and keeps a human in the loop for
anything destructive.

The canonical example: when a fabric link fails, its sibling absorbs the
shifted traffic and looks "congested." A naive detector recommends ECN
marking (wrong). The agent calls `get_neighbor_state`, sees the sibling
is down, and correctly recommends investigating the real culprit.

## Architecture

![Architecture diagram](docs/diagrams/architecture.png)

Five loosely-coupled layers. Each has one job and one interface — you can
replace any layer without touching the others.

| Layer | Files | Swap with |
|---|---|---|
| **Observation** | `simulator.py`, `active_sim.py` | gNMI, sFlow, IPFIX |
| **Storage** | `storage.py` | TimescaleDB, Postgres |
| **Detection** | `detector.py`, `features.py` | XGBoost, LSTM |
| **Reasoning** | `llm_agent.py`, `incident_store.py` | Bedrock, vLLM, Ollama |
| **Action** | `actuators.py` | NETCONF/gNMI + BGP |

Full design: **[docs/HLD.md](docs/HLD.md)** · message flow: **[docs/MESSAGE_FLOW.md](docs/MESSAGE_FLOW.md)**

## Topology

**Network**: 3 datacenters × (8 fabric + 4 core-edge + 2 transit) + 3 WAN backbone = **45 links**

**Compute**: 24 servers (2 per leaf × 4 leaves × 3 DCs) with mixed hardware
and OS for realism:

- **Dell PowerEdge R750** · **HPE ProLiant DL380** · **IBM Power S1022**
- **RHEL 9.3** · **Ubuntu 22.04**

Each server reports OS-level telemetry (CPU, memory, disk, NIC, TCP, SELinux/AppArmor)
alongside the network telemetry from the fabric. Anomalies at either layer
flow through the same detect → diagnose → act pipeline, and the agent
correlates across layers when a network symptom is caused by a host-level issue.

![Topology diagram](docs/diagrams/topology.png)

## Quick start

```bash
git clone https://github.com/YOUR-USERNAME/netops-ai
cd netops-ai
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn src.api:app --host 127.0.0.1 --port 8000
```

Wait ~60 seconds for first boot (seeds 15 RAG incidents, trains classifier),
then open [http://127.0.0.1:8000](http://127.0.0.1:8000).

**To enable real Claude** (optional — the rule-based fallback works without it):

```bash
export ANTHROPIC_API_KEY=sk-ant-...    # Windows PS: $env:ANTHROPIC_API_KEY = "..."
uvicorn src.api:app --host 127.0.0.1 --port 8000
```

## Deploy to Render.com

1. Push this repo to GitHub
2. In Render: **New** → **Blueprint**, connect the repo
3. Render reads `render.yaml` automatically
4. (Optional) Add `ANTHROPIC_API_KEY` as an environment variable in the dashboard

Free tier works fine for demo use. See **[RENDER.md](RENDER.md)** for details
and limitations (sleep-on-idle, no persistent disk).

## Demo scenarios

Try these in order to see the whole system light up:

| # | Anomaly | Target | Severity | What to watch for |
|---|---|---|---|---|
| 1 | `wan_latency` | `wan/dc-east-dc-west` | 0.8 | Yellow WAN link in global view |
| 2 | `transit_blackhole` | `dc-west/edge2-transit-tata` | 0.9 | dc-west alert count goes up; drill in to see the transit uplink |
| 3 | `link_down` | `dc-eu/leaf3-spine2` | 1.0 | **2 incidents** — agent correlates sibling congestion to the failed link |
| 4 | `ddos_syn` | `dc-east/leaf1-spine2` | 0.85 | Drill into dc-east → fabric; telemetry sparklines show SYN-flood signature |
| 5 | `kernel_panic` | `dc-east/leaf1/srv01-dell` | 1.0 | Servers count drops to 23/24; drill to rack to see the dead host |
| 6 | `disk_full` | any server on `dc-east/leaf2` | 0.9 | Drill Global → dc-east → fabric → leaf2 to see the red card with 98% disk |
| 7 | **Cross-layer** — inject `silent_loss` on a leaf uplink AND `disk_full` on a server under the same leaf | | | Agent correlates: network incident's diagnosis says *"Network loss correlates with host-level issue on &lt;server&gt;"* with action pointing at the server |

### The four drill-down levels

<table>
<tr>
<td><strong>Global</strong> — 3 DCs + WAN + transits</td>
<td><strong>Site (dc-east)</strong> — transits → edges → spines → fabric</td>
<td><strong>Fabric</strong> — spine/leaf with live telemetry</td>
</tr>
<tr>
<td><img src="docs/screenshots/01-global.png" width="400"></td>
<td><img src="docs/screenshots/02-site.png" width="400"></td>
<td><img src="docs/screenshots/03-fabric.png" width="400"></td>
</tr>
</table>

## Anomaly catalog

18 types across the network and compute tiers. Each has a distinctive
**combination** of features (not one threshold), which is what makes
detection work.

**Network anomalies (11)**

| Anomaly | Tier | Signature |
|---|---|---|
| `ddos_syn` | fabric | pps ↑↑↑, pkt size → 64B, syn rate ↑↑↑, src entropy ↑ |
| `ddos_amp` | fabric | bytes ↑↑↑, pkt size → 1200B, UDP-dominant, src entropy ↓ |
| `link_down` | fabric | all counters zero, BGP flaps |
| `congestion` | fabric | queue + rtt + loss rising together |
| `silent_loss` | fabric | loss + retransmits up, **volume normal** |
| `microburst` | fabric | brief 8× pps spike, self-resolves |
| `bgp_flap` | edge | bgp_updates/s ↑↑, reachability oscillating |
| `transit_blackhole` | transit | loss very high, **BGP still up** |
| `wan_latency` | WAN | rtt ↑↑, loss normal |
| `policer_drop` | edge | loss high, **queue low** |
| `asymmetric_routing` | edge | fwd/return rates diverge |

**Server anomalies (7)**

| Anomaly | Signature |
|---|---|
| `cpu_saturation` | cpu > 90% sustained, load_avg above cores, ctx-switches ↑↑ |
| `memory_pressure` | mem > 95%, swap > 50%, OOM kills > 0 |
| `disk_full` | disk > 95%, io_wait ↑↑, disk errors accumulating |
| `nic_flap` | flaps > 3 in 5min, throughput oscillating, TCP retransmits up |
| `kernel_panic` | host silent, all counters zero, ICMP unreachable |
| `high_context_switches` | ctx > 100k/s but CPU low — classic thundering herd |
| `security_denial_storm` | SELinux/AppArmor denying syscalls en masse |

**Cross-layer correlation.** When the detector fires `silent_loss` or
`congestion` on a fabric uplink, the agent automatically checks servers
in the same rack. If any are unhealthy, the diagnosis becomes:

> *Network loss correlates with host-level issue on dc-east/leaf3/srv01-hpe*

with the action pointing at the server, not the network. This is the
payoff scenario — the agent attributes a network symptom to its real
(host-level) cause.

## Message flow

![Sequence diagram showing inject → detect → diagnose → act flow](docs/diagrams/message-flow.png)

Full detail and the sibling-correlation scenario: **[docs/MESSAGE_FLOW.md](docs/MESSAGE_FLOW.md)**

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/` | Dashboard |
| GET | `/api/status` | Ready state, LLM mode, counts |
| GET | `/api/topology/global` | Level 0 data — DCs + WAN ring |
| GET | `/api/topology/site/{site}` | Level 1 data — one DC |
| GET | `/api/topology/fabric/{site}` | Level 2 data — spine/leaf mesh |
| GET | `/api/topology/rack/{site}/{leaf}` | Level 3 data — servers under a leaf |
| GET | `/api/servers/inventory` | Full static inventory |
| GET | `/api/servers/latest` | Latest per-server telemetry |
| GET | `/api/servers/{id}/metrics?n=60` | Time-series for one server |
| GET | `/api/links/latest` | Latest sample per link |
| GET | `/api/metrics/{link_id}?n=60` | Time-series for one link |
| GET | `/api/incidents` | Incident list |
| POST | `/api/incidents/{id}/approve` | Approve pending actions |
| POST | `/api/inject` | `{anomaly, link_id, severity, duration_s}` |
| POST | `/api/clear` | Clear all injections (or one) |
| POST | `/api/pause` · `/api/resume` | Freeze / unfreeze simulator |

## Project layout

```
netops-ai/
├── src/
│   ├── simulator.py          # 45-link topology + 11 anomaly transforms
│   ├── active_sim.py         # wall-clock simulator + injection queue
│   ├── storage.py            # SQLite time-series + incidents
│   ├── features.py           # windowed feature engineering (75 features)
│   ├── detector.py           # RuleDetector + RandomForest MLDetector
│   ├── incident_store.py     # TF-IDF RAG over post-mortems
│   ├── llm_agent.py          # tool-using agent (Claude + rule fallback)
│   ├── actuators.py          # mocked mitigations + approval gate
│   ├── orchestrator.py       # tick loop + agent tool dispatch
│   └── api.py                # FastAPI endpoints + dashboard route
├── templates/dashboard.html  # 3-level drill-down UI
├── scripts/
│   ├── train_classifier.py   # generate labeled data, fit RF
│   ├── seed_incidents.py     # 10 post-mortems → data/incidents.pkl
│   └── run_demo.py           # CLI-only demo
├── docs/
│   ├── HLD.md                # high-level design
│   ├── MESSAGE_FLOW.md       # sequence diagrams + error paths
│   ├── diagrams/             # .mmd source + rendered SVG/PNG
│   └── screenshots/          # README screenshots
├── render.yaml               # Render.com blueprint
├── RENDER.md                 # deployment guide
└── requirements.txt
```

## What this deliberately does NOT do

- **No streaming/Kafka/pub-sub.** Direct SQLite writes are fast enough for
  this scale. Drop Kafka in front if you need 100K+ samples/sec.
- **No autonomous remediation.** The actuators propose; humans dispose.
  Destructive actions require explicit approval.
- **No agent-operated config changes.** The agent explains, it doesn't
  touch routing or ACLs. That's the right boundary for production today.

## Real-data paths

The `Sample` dataclass field names map cleanly to:

- **CIC-DDoS2019** — 13 labeled DDoS classes, matches the flow-feature schema
- **CAIDA 100G traces** — anonymized backbone packets
- **MAWI** — daily 15-min backbone samples since 2001
- **RouteViews / RIPE RIS** — BGP updates for link-failure studies
- **Google cluster-data / Alibaba clusterdata** — datacenter workload traces

## License

MIT
