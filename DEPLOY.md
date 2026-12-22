# Going live — GitHub + Render, step by step

The whole app (page + brain) runs as ONE Render service. You never touch a terminal.

---

## Already live? Updating is one step

Your site redeploys itself whenever the GitHub repo changes:

1. On github.com open your `dealmatcher` repo → **Add file → Upload files**.
2. Drag in the replacement file(s) → **Commit changes**.
3. Render rebuilds automatically (~5 min) and flips back to **Live**.
4. Hard-refresh the app page once (**Ctrl+Shift+R** / **Cmd+Shift+R**) so your
   browser drops its cached copy.

---

## First-time setup

### Part 1 — Put the code on GitHub (5 min)

1. Unzip **dealmatcher-v1.zip**. You'll see a folder of files
   (app.py, engine.py, ai_fallback.py, index.html, lenders.json, Dockerfile,
   render.yaml, …).
2. github.com → **+** → **New repository** → name `dealmatcher` → **Private** → Create.
3. On the empty repo page click **"uploading an existing file"**, drag ALL the
   files in (the files, not the folder), **Commit changes**.

### Part 2 — Launch it on Render (10 min, mostly waiting)

1. render.com → sign in with GitHub → **New +** → **Blueprint**.
2. Pick the `dealmatcher` repo → **Connect** → name the blueprint `dealmatcher`,
   branch `main`, path blank → **Deploy**.
3. Render reads `render.yaml`: one service (Standard instance) + a 5 GB disk for
   the training database. First build takes 5–10 minutes.
   (If a build is "blocked — out of pipeline minutes", raise the $0 spend limit
   in workspace Settings → Build Pipeline.)

### Part 3 — Get your access code (2 min)

1. dealmatcher service → **Environment** tab → reveal **API_TOKEN** — that's the
   team access code. Change it to something memorable if you like; changing it
   instantly logs every device out.

### Part 4 — Use it (1 min)

1. Open the service URL — **that URL is the app.** Enter the code once at the
   lock screen (remembered ~6 months per device).
2. Zero-typing link for reps: `https://YOUR-URL/#code=YOURCODE`
3. Drag in an application + statements → **Analyze deal**. Statements without an
   application → full breakdown + a flag; matching waits for the app.

### Optional — Claude AI assist (recommended)

Environment tab → Add `ANTHROPIC_API_KEY` (console.anthropic.com → API Keys).
One pipeline (v3.0): every bank in the country is supported day one. Scanned
files go straight to the reader (no OCR grinding), multiple files are read at
once, and every read is cached by file fingerprint — the same file always
returns the same stored numbers, forever, and no file is ever extracted twice.
The penny-accurate parser runs as the VERIFIER: months it ties out show
"verified"; everything else shows "auto-read" with the bank's printed total.
Reads are checked against their own math. Without the key the app still runs
fully deterministic (slower on scans).

## The machine learns from day one

Every submission is stored. Fix any wrong number in the Month Inspector and hit
**Save** — that correction is remembered forever and sharpens future reads.
The **Stats** tab shows deals processed, verification rate, banks seen, and
where the reader struggles most. The **Deal Vault** reopens any past deal
exactly as it looked.

## If something looks wrong

- **Lock screen rejects the code** → compare against API_TOKEN (case-sensitive,
  watch for trailing spaces).
- **502/504 during analyze** → very large scanned deal; try fewer files at once.
- **Build failed** → the last red line of the Render build log says why; send it
  to me.
- **Cut someone off** → change API_TOKEN; every device logs out on restart.

## Costs

Render Standard instance ($25/mo) + ~$1.25/mo for the 5 GB disk. GitHub free.
AI assist costs pennies per scanned/rescued file on your Anthropic key; digital
statements cost $0.
