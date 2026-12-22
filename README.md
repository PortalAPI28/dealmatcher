# Deal Matcher v1

Drop a loan application + any number of bank statements (any bank, scanned or digital) →
get an accurate, reconciled read: deal profile + true revenue per account + flags.

## Why there's a backend (not just the GitHub page)
The parsing brain (PDF text extraction, OCR for scans, reconciliation) is Python — it can't
run inside a static GitHub page. So:

- **`index.html`** = the UI. Host it on GitHub Pages (or anywhere). Set `BACKEND_URL` at the
  top of its `<script>` to your deployed backend.
- **`app.py` + `engine_v1.py` + `db.py`** = the backend. Deploy on Render (bundled Dockerfile
  installs `poppler` + `tesseract` for OCR).

## How it reads *any* bank (the "don't upload every bank" design)
1. **Bank-specific parsers** for the common banks (Wells Fargo, Chase, Southern, Amex/online, …) — exact & fast.
2. **Generic detector** for everything else — finds the deposit control-total, balances, ADB via
   synonyms shared across core-banking software. Handles banks it's never seen.
3. **OCR front-end** auto-triggers on scanned/gibberish PDFs (Comerica, PNC, etc.).
4. **Reconciliation guardrail** on every figure: computed revenue + transfers + interest must tie
   to the bank's own printed deposit total. Result is **penny-accurate or flagged** — never
   confidently wrong.

## The database flywheel
Every submission is saved (`db.py`) with the full extracted read, banks, reconcile status, and
files. That gives you: an accuracy audit log, raw material to auto-learn new-bank fingerprints,
and an underwriter-correction endpoint (`POST /submissions/<id>/correct`) so the system sharpens
over time. Defaults to SQLite; set `DATABASE_URL`/attach a Render Disk for production persistence.

## Run locally
```
pip install -r requirements.txt
sudo apt-get install -y poppler-utils tesseract-ocr   # for OCR
python app.py            # serves on http://localhost:8000
```
Open `index.html` (BACKEND_URL defaults to localhost:8000), drop a deal, hit Analyze.

## Deploy the backend on Render
1. Push this folder to a GitHub repo.
2. Render → New → **Web Service** → pick the repo → it auto-detects the Dockerfile (or use `render.yaml`).
3. Deploy. Copy the service URL (e.g. `https://dealmatcher-v1.onrender.com`).
4. In `index.html`, set `BACKEND_URL` to that URL. Commit `index.html` to your GitHub Pages repo.
Done — drop a deal in the page and get a read.

## API
- `POST /analyze` — multipart `files[]` (app + statements) → deal JSON (also logged).
- `GET /submissions` — recent submissions (training log).
- `POST /submissions/<id>/correct` — store underwriter corrections.
- `GET /health` — ok.

## v1 scope / honest notes
- Digital-text banks parse in ~1s and reconcile. Scanned banks OCR server-side (slower, ~30–90s).
- Known banks get exact transfer/return netting; unknown banks get generic netting + reconciliation
  flag (accurate gross, best-effort true revenue — surfaced, not hidden).
- Next: broaden per-bank netting, add optional LLM fallback (set an API key) for exotic layouts,
  and mine the DB for auto-fingerprints.
