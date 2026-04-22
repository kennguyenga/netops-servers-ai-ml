# Publishing NetOps-AI to GitHub and Render

Step-by-step commands to take the code from your laptop to a live public
repo + deployed Render service.

## Part 1 — GitHub

### One-time setup (skip if already done)

1. Install Git: https://git-scm.com/downloads
2. Set your name and email globally:
   ```bash
   git config --global user.name "Your Name"
   git config --global user.email "you@example.com"
   ```
3. Create a GitHub account at https://github.com
4. Create a personal access token for HTTPS push:
   - GitHub → **Settings** → **Developer settings** → **Personal access tokens** → **Tokens (classic)** → **Generate new token**
   - Scopes: check **`repo`**
   - Copy the token. You'll use it as your password when git prompts.

### Extract and initialize the repo

```bash
# Unix / macOS
tar -xzf netops-ai.tar.gz
cd netops-ai

# Windows PowerShell
tar -xzf netops-ai.tar.gz
cd netops-ai
```

### Create a remote repo on GitHub

1. Go to https://github.com/new
2. Repository name: `netops-ai` (or whatever you want)
3. **Do NOT** initialize with a README, .gitignore, or license — the code already has these
4. Choose public or private as you prefer
5. Click **Create repository**
6. Copy the URL it shows (looks like `https://github.com/YOUR-USERNAME/netops-ai.git`)

### Push the code

```bash
git init
git add .
git commit -m "Initial commit: NetOps-AI multi-site with HLD, message flow, Render blueprint"
git branch -M main
git remote add origin https://github.com/YOUR-USERNAME/netops-ai.git
git push -u origin main
```

When git prompts for username/password, use your GitHub username and the
personal access token from the setup step (not your account password).

### Verify on GitHub

Refresh your GitHub repo page. You should see:

- `README.md` rendered with screenshots and the architecture diagram
- `docs/HLD.md` and `docs/MESSAGE_FLOW.md` rendering Mermaid diagrams inline
- All source in `src/`, `scripts/`, `templates/`

If the Mermaid diagrams in `docs/HLD.md` and `docs/MESSAGE_FLOW.md` don't
render, refresh once more — GitHub's Mermaid engine is occasionally slow on
the first view.

## Part 2 — Render.com

### Connect GitHub to Render

1. Go to https://dashboard.render.com
2. If this is your first deploy: click **Get Started** and authorize Render's
   GitHub app on the repo you just created
3. If you've used Render before: **Account Settings** → **GitHub** → **Configure account** → grant access to the new repo

### Deploy from blueprint

1. Click **New +** (top right) → **Blueprint**
2. Connect your GitHub account if prompted
3. Find `netops-ai` in the repo list → click **Connect**
4. Render reads `render.yaml` and shows one service: `netops-ai`
5. On the next screen Render asks for values for any `sync: false` env vars:
   - **`ANTHROPIC_API_KEY`**: paste your Anthropic API key if you have one,
     or leave blank (the rule-based fallback works without it)
6. Click **Apply** → **Create Blueprint Instance**

### Watch the deploy

Build takes 3-4 minutes total:
- ~1 min: pip install
- ~45 sec: classifier training on first boot
- A few seconds: RAG seeding
- The rest: Render's own container warmup

Watch the **Logs** tab. You want to see lines like:
```
INFO src.api: Seeding incident store...
INFO src.api: ML detector: loaded
INFO src.api: RAG store: 10 incidents
INFO src.active_sim: [sim] started, 2.0s interval, detect every 5 ticks
INFO: Uvicorn running on http://0.0.0.0:10000
```

When the service is healthy, Render shows a URL at the top:
`https://netops-ai-xxxx.onrender.com`

Open it. You should see the multi-site dashboard with 45/45 links up.

### Free-tier reminders

- **Sleeps after 15 min idle.** First request after sleep: ~60 sec to wake.
- **No persistent disk.** Each wake regenerates the classifier and RAG pickles.
- **512 MB memory.** The tuned config fits with ~150 MB headroom.

See `RENDER.md` in the repo for tuning options and workarounds.

## Part 3 — Updating later

### Pull changes you've made locally

```bash
# From the netops-ai folder
git add .
git commit -m "describe your change"
git push
```

Render is set to `autoDeploy: true` in `render.yaml`, so every push to `main`
triggers a new deploy automatically. Watch the **Events** tab in Render for
live deploy status.

### Undo a bad deploy

In Render's dashboard: **Deploys** tab → find the previous good deploy →
click **Rollback**. Takes about 30 seconds.

## Common problems

| Problem | Fix |
|---|---|
| `git push` asks for password forever | Use a personal access token (not your account password) |
| `remote: Permission denied` | Token missing `repo` scope, or expired — regenerate on GitHub |
| README renders but no diagrams on GitHub | `docs/diagrams/*.png` must be committed. Run `git status` to see what's staged. |
| Render build fails with "ModuleNotFoundError" | `requirements.txt` incomplete — compare to what you installed locally: `pip freeze > requirements.txt` |
| Render build OOMs during classifier training | Edit `scripts/train_classifier.py`, change `n_runs=6` to `n_runs=4`, commit and push |
| Dashboard loads but shows 0 links | Check Render **Logs** for a Python traceback; usually a schema mismatch from partial deploy |
| Mermaid diagrams don't render on GitHub | GitHub rendering is occasionally slow; hard-refresh the page. If still broken after 5 min, the `.mmd` files and rendered PNGs are both in the repo as a fallback. |
