# NetOps-AI — Message Flow

End-to-end request tracing from "user clicks Inject" to "incident visible
in UI with diagnosis and suggested actions."

## 1. Inject → detect → diagnose → act

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant UI as Dashboard
    participant API as FastAPI
    participant SIM as Active Sim
    participant ORCH as Orchestrator
    participant DET as Detectors
    participant AGENT as LLM Agent
    participant RAG as Incident KB
    participant ACT as Actuators
    participant DB as SQLite

    User->>UI: click "Inject"
    UI->>API: POST /api/inject
    API->>SIM: sim.inject(anomaly, link, severity, dur)
    SIM-->>API: {injection_id, ...}
    API-->>UI: 200 OK
    UI-->>User: chip appears in control bar

    loop every 2s (sim tick)
        SIM->>SIM: sample 45 links<br/>apply active injections
        SIM->>DB: insert_many(samples)
    end

    loop every 10s (orchestrator tick)
        ORCH->>DB: read last 30s window
        DB-->>ORCH: samples_by_link
        ORCH->>DET: detect(samples)
        DET-->>ORCH: [Detection(...)]
        ORCH->>ORCH: dedupe + cooldown

        loop for each new detection
            ORCH->>AGENT: diagnose(detection)

            Note over AGENT: Tool-use loop<br/>(2-3 rounds typical)

            AGENT->>ORCH: tool call: get_metrics(link_id)
            ORCH->>DB: SELECT window
            DB-->>ORCH: stats
            ORCH-->>AGENT: metrics

            AGENT->>ORCH: tool call: get_neighbor_state(link_id)
            ORCH->>DB: SELECT latest per sibling
            DB-->>ORCH: sibling states
            ORCH-->>AGENT: neighbors

            AGENT->>RAG: query_incident_history("syn flood")
            RAG-->>AGENT: top-3 past incidents

            AGENT-->>ORCH: Diagnosis {<br/>  root_cause,<br/>  evidence,<br/>  correlated_links,<br/>  suggested_actions,<br/>  references<br/>}

            ORCH->>DB: save incident + actions

            loop for each suggested action
                alt action is read-only (investigate)
                    ORCH->>ACT: execute
                    ACT-->>ORCH: ActionResult(executed)
                else action is destructive
                    ORCH->>ORCH: mark pending_approval
                end
            end
        end
    end

    loop every 2.5s (UI poll)
        UI->>API: GET /api/status
        UI->>API: GET /api/incidents
        UI->>API: GET /api/links/latest
        UI->>API: GET /api/injections
        API->>DB: SELECT ...
        DB-->>API: rows
        API-->>UI: JSON
        UI-->>User: re-render topology + incidents
    end

    User->>UI: click yellow "rate_limit" action
    UI->>API: POST /api/incidents/{id}/approve
    API->>ACT: execute pending actions
    ACT->>DB: update action.status = executed
    API-->>UI: 200 OK
```

## 2. Key timings

| Event | Latency |
|---|---|
| Sim tick interval | 2s |
| Orchestrator tick interval | 10s |
| UI poll interval | 2.5s |
| First incident visible after injection | 12-15s |
| LLM diagnosis (rule-based fallback) | ~100ms |
| LLM diagnosis (real Claude with tool loop) | 2-5s |

## 3. Drill-down navigation flow

```mermaid
stateDiagram-v2
    [*] --> Global

    Global: Global view<br/>3 DC boxes + WAN ring + transits
    Site: Site view (e.g. dc-east)<br/>transits → edges → spines → fabric summary
    Fabric: Fabric view<br/>2 spines × 4 leaves with 8 links

    Global --> Site: click a DC box
    Site --> Fabric: click "Expand Fabric"
    Site --> Global: click "Global" in breadcrumb
    Fabric --> Site: click site name in breadcrumb
    Fabric --> Global: click "Global" in breadcrumb

    note right of Site
        Level 1 shows all tiers above the fabric.
        Individual links clickable (edge-to-spine,
        transit uplinks, etc.)
    end note

    note right of Fabric
        Level 2 shows the full spine/leaf mesh.
        Click any link to see its 60s telemetry
        in the sparklines panel.
    end note
```

## 4. The sibling-correlation scenario

The canonical demo. When a fabric link fails, its sibling absorbs the
shifted traffic and becomes congested. A naive pipeline would diagnose
them as two independent incidents. The agent correlates.

```mermaid
sequenceDiagram
    autonumber
    User->>SIM: inject link_down on dc-eu/leaf3-spine2

    par Both symptoms manifest simultaneously
        SIM->>DB: leaf3-spine2: link_up=0, BGP flaps
    and
        SIM->>DB: leaf3-spine1: queue↑, rtt↑, loss↑<br/>(absorbing shifted traffic)
    end

    Note over DET: Orchestrator tick fires

    DET->>ORCH: Detection A: link_down on leaf3-spine2
    DET->>ORCH: Detection B: congestion on leaf3-spine1

    par Two diagnoses in parallel
        ORCH->>AGENT: diagnose(A: link_down)
        AGENT->>AGENT: RAG → INC-1103
        AGENT-->>ORCH: "Physical link failure"<br/>actions: [bgp_drain, investigate]
    and
        ORCH->>AGENT: diagnose(B: congestion)
        AGENT->>ORCH: get_neighbor_state(leaf3-spine1)
        ORCH-->>AGENT: {leaf3-spine2: {link_up: 0}}
        Note over AGENT: Sees sibling is DOWN!<br/>Reframes diagnosis
        AGENT-->>ORCH: "Traffic shift from failed link<br/>dc-eu/leaf3-spine2 (not originated locally)"<br/>correlated: [leaf3-spine2]<br/>actions: [investigate dc-eu/leaf3-spine2]
    end

    Note over UI: UI shows 2 incidents.<br/>Incident B's action points at Incident A's link —<br/>the real culprit, not the symptom.
```

**Without the agent**, the recommended action for incident B would be
`ecn_mark` (treat the congestion). **With the agent**, the action is
`investigate leaf3-spine2` (fix the real problem). Different diagnosis,
different action — that's what the LLM contributes.

## 5. Error paths

**Agent timeout / API error:** The agent's `_call_claude()` method has
a 6-iteration cap on the tool-use loop. If that's exceeded, or the
Anthropic API fails, the orchestrator falls through to `_fallback_diagnosis()`
which produces the same JSON schema using deterministic rules. This is
why the system works identically with or without an API key — the UI
status bar just shows `llm: claude` vs `llm: fallback`.

**Detector divergence:** If the rule detector and ML detector disagree,
the rule detector wins (it's the source of truth for known signatures).
`_dedupe()` keeps whichever fired first within a 60-second cooldown
window per (link_id, label) pair.

**Duplicate injections:** The injection queue is keyed by injection ID,
not link ID. Multiple injections on the same link compose additively
in severity, with the most-recent winning for the `anomaly` label. The
"Clear all" button removes every active injection; the × on each chip
removes one.

**Database contention:** SQLite with `check_same_thread=False` plus a
module-level lock on writes. The sim thread writes ~45 rows every 2s.
The orchestrator and API read. No conflicts observed in testing.
