# Deploying NetOps-AI to Render.com

This project ships with a `render.yaml` blueprint — zero manual configuration.
Push to GitHub, connect the repo in Render, done.

## Prerequisites

- A GitHub (or GitLab / Bitbucket) account
- A Render account — sign up free at [render.com](https://render.com)
- Optional: an Anthropic API key if you want real Claude diagnoses instead
  of the rule-based fallback (the system works either way)

## Step 1 — Push the project to GitHub

From the project root:

```bash
git init
git add .
git commit -m "Initial commit"
# Create a repo on github.com, then:
git remote add origin https://github.com/<you>/netops-ai.git
git branch -M main
git push -u origin main
```

## Step 2 — Deploy on Render

1. Go to [dashboard.render.com](https://dashboard.render.com) and click **New → Blueprint**
2. Connect your GitHub account if you haven't already, then select the repo
3. Render reads `render.yaml` and proposes one service named `netops-ai`. Click **Apply**
4. If you want real Claude, Render prompts for `ANTHROPIC_API_KEY` (marked `sync: false` in the blueprint so it's never stored in git). Paste your key. Otherwise leave it blank
5. Click **Create Blueprint Instance**

First build takes ~3-4 minutes (pip install + first boot including classifier training).

## Step 3 — Open the dashboard

Render gives you a URL like `https://netops-ai-xxxx.onrender.com`. Open it and
you should see the **Global view** — three DC boxes (dc-east, dc-west, dc-eu),
the WAN ring between them, and two transit peers at top. Status bar shows
`45/45` links up, `0` open incidents, `llm: fallback` (or `llm: claude` if you
set the API key).

Try the canonical demo:
1. Pick `ddos_syn`, target `dc-east/leaf1-spine2`, severity 0.85, inject
2. Pick `link_down`, target `dc-eu/leaf3-spine2`, severity 1.0, inject
3. Watch dc-east's box turn red with "1 alert" and dc-eu's box turn red with "2 alerts"
4. Click `dc-eu` → click **Expand Fabric** → see the failed link (red dashed) and its sibling absorbing traffic (yellow)
5. Right panel shows 3 incidents, including the agent's sibling-correlation diagnosis

## What happens on first boot

The lifespan hook runs these one-time setup tasks before the web server accepts
traffic:

1. **Seeds the RAG store** — 10 post-mortems → `data/incidents.pkl` (~1s)
2. **Trains the classifier** — generates ~65K labeled windows × 75 features, fits RandomForest → `data/classifier.pkl` (~45s)
3. **Starts the active simulator** — background thread producing baseline telemetry for all 45 links every 2 wall-seconds, idle until you inject

**Cold-start total: ~60 seconds** on Render's free tier CPU.

Render's health check hits `/api/status`, which returns HTTP 200 throughout
boot (with `{"ready": false}` while warming up, then full status once ready).
The service is marked healthy once HTTP is responding, so the `~60s` cold
start doesn't trigger a health check failure.

On subsequent boots both pickles are already on disk and startup drops to
~2 seconds — **but see the free-tier caveat below**.

## Free-tier caveats

Render's free web-service tier has two quirks that matter:

**1. The service sleeps after 15 minutes of inactivity.** When someone visits
after the idle window, Render cold-starts (~60s). Because free-tier services
don't have persistent disks, the pickled files are wiped on every wake, so
the classifier retrains each time. Fine for a demo, annoying for anything else.

**Workarounds:**
- Upgrade to the $7/mo Starter plan — always-on, persistent disk available
- Ping `/api/status` every 10 min from an uptime monitor (UptimeRobot, cron-job.org) to keep warm
- Swap SQLite for a free Render Postgres so incident history survives restarts (see Extension below)

**2. No persistent disk on free tier.** SQLite (`data/netops.db`) lives in the
container filesystem and is wiped on every deploy and every wake. For the
interactive demo this is fine because the simulator regenerates telemetry on
every boot and the DB starts fresh each time.

**3. Memory limit: 512 MB.** The default classifier training config is
specifically tuned to fit: 6 runs × 90 minutes of simulated data, 120 trees
with depth capped at 20. Peak training memory is ~353 MB — safe but tight.
If you see OOM kills in Render's logs during build, reduce `n_runs` further
in `scripts/train_classifier.py`.

## Enabling real Claude

If you didn't add `ANTHROPIC_API_KEY` during initial deploy:

1. Go to your service in the Render dashboard → **Environment**
2. Add environment variable `ANTHROPIC_API_KEY` with your key as the value
3. Click **Save** — Render triggers a redeploy automatically

The status bar on the dashboard switches from `llm: fallback` to `llm: claude`
once the new deploy finishes. Each incident diagnosis then goes through real
Claude with 4 tools (`get_metrics`, `get_topology`, `get_neighbor_state`,
`query_incident_history`). Diagnosis latency jumps from ~100ms to ~2-5s per
incident because of the tool-use loop, but the quality is noticeably better
on the correlation cases.

## Tuning the simulator

Edit `src/api.py` in the `lifespan()` function:

```python
sim = ActiveSimulator(orch, sample_interval_s=2.0, detect_every_n_ticks=5)
```

- `sample_interval_s=2.0` — how often each link produces a new sample. Lower = more responsive charts, more DB writes.
- `detect_every_n_ticks=5` — detection passes every N ticks. Default 5 × 2s = detection every 10s.

Push to main; Render auto-deploys on every push.

## Extending to production-grade storage

When you outgrow SQLite and want real persistence on Render:

1. Provision a free Render PostgreSQL database from the dashboard
2. Render injects `DATABASE_URL` as an env var automatically
3. Rewrite `src/storage.py` to use psycopg2 against that URL (the `Store` interface stays identical — ~50 lines of SQL translation)
4. Switch the free-tier web service to paid Starter if you want it always-on

## Custom domain

Free tier allows custom domains. In your service's **Settings → Custom Domains**,
add yours and set a CNAME record pointing at the `*.onrender.com` hostname.
Render issues a free Let's Encrypt cert automatically.

## Logs and metrics

- Dashboard **Logs** tab shows uvicorn output in real-time — useful for debugging tool-use loops
- Dashboard **Metrics** tab shows CPU, memory, request rate (free tier: past 24h; paid: longer)
- The app logs every detection and every tool call, so you can watch the agent's reasoning live during a deploy

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Build fails: "No matching distribution" | Python version mismatch | Check `.python-version` is `3.11.9`; Render respects this file |
| Deploy succeeds but `/` returns 502 | Classifier training hit memory limit | Reduce `n_runs` in `scripts/train_classifier.py` from 6 to 4, or upgrade to Starter |
| Dashboard stuck on "warming up..." | Lifespan hook crashed — check **Logs** | Usually a missing dep; verify `requirements.txt` matches what you installed locally |
| Status shows 0/0 links | Simulator thread didn't start | Check logs for exceptions in `active_sim.py`; usually a schema mismatch after pulling changes — delete and redeploy |
| Incidents never appear | No anomalies injected yet | Click Inject in the control bar — baseline traffic is normal by design |
| Encoding glitches (`Ã—`, `â€¢`) | Browser cached old dashboard | Hard-refresh: Ctrl+Shift+R (Cmd+Shift+R on Mac) |
