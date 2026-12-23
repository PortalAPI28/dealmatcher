"""
Deal Matcher API.

  POST /analyze                   multipart files[] -> deal read + lender matches (logged)
  GET  /submissions               recent submissions (the training log)
  GET  /submissions/<id>          full stored result + corrections + feedback
  POST /submissions/<id>/correct  structured underwriter corrections (feedback loop)
  POST /submissions/<id>/feedback extraction verdict and/or learned rule
                                  {verdict?:'ok'|'bad'|'dismiss', scope?, sha?, note?,
                                   rule?:{kind:'funder_confirm'|'funder_block', key, note?}}
  GET  /rules                     learned rules (Training view) — rich objects
  DELETE /rules                   remove one learned rule {kind, key}
  DELETE /submissions/<id>        remove a deal + its training rows (Vault right-click)
  GET  /stats                     flywheel metrics + what to build next
  POST /replay                    re-run the CURRENT parser over stored text and diff
  GET  /lenders                   the lender criteria set being matched against
  GET  /files/<sha>.pdf           stored original statement (side-by-side viewer)
  GET  /submissions/<id>/transactions       itemized rows for one file (?sha= | ?filename=)
  POST /submissions/<id>/transactions/pull  on-demand deeper read of a scan  {sha}
  GET  /submissions/<id>/recurring          by-month recurring-debit groups (v3.5.0)
  POST /submissions/<id>/recurring/mark     rep's call on one group
                                            {key, mark:'mca'|'not_mca'|'dismiss'|null}
  POST /submissions/<id>/edits              instant-save rep edits (v3.7.0)
                                            {position?: str|null, ui_prefs?: object}
  GET  /auth/ms/login             302 to Microsoft sign-in (v3.8.0)
  GET  /auth/ms/callback          Microsoft redirects back here; sets the user cookie
  POST /auth/logout               clears the sign-in cookies
  GET  /admin/overview            master dashboard data (admins only)
  POST /submissions/<id>/owner    assign a deal to a rep (admins only) {email, name?}
  POST /submissions/<id>/files    add late statements; the deal re-reads in place (v3.8.1)
  GET  /submissions/<id>/page     the one-page deal sheet (v3.9.0)
  POST /submissions/<id>/answer   answer one question on the sheet {key, value|null}
  GET  /health

Auth: set API_TOKEN in the environment to require  Authorization: Bearer <token>
      (left open only when API_TOKEN is unset, for local testing).

v3.8.0 sign-in model:
  * Microsoft work accounts (the company's own tenant) sign in via OAuth at
    /auth/ms/login -> /auth/ms/callback; identity rides an HMAC-signed
    'dm_user' cookie for 180 days. Set MS_CLIENT_ID / MS_CLIENT_SECRET /
    MS_TENANT in the environment to enable.
  * ADMIN_EMAILS (comma-separated, default paul@gothamcapitalfunding.com)
    names the admins: they see every rep's deals, the master dashboard, and
    may reassign deal owners.
  * The access code keeps working as a shared 'Team' identity: code sessions
    see the team bucket (their own deals + legacy pre-3.8 deals), never a
    signed-in rep's deals.
  * Every signed-in rep sees ONLY their own deals; deals are stamped with
    their owner at analyze time.
"""
import os, re, json, copy, tempfile, shutil, traceback, uuid, logging, hmac, hashlib, time
import threading, gc, base64
from flask import Flask, request, jsonify, g, send_file, redirect
from flask_cors import CORS

import engine, matcher, db, ai_fallback, dealpage

MAX_MB = int(os.environ.get("MAX_UPLOAD_MB", "60"))
MAX_FILES = int(os.environ.get("MAX_FILES", "30"))
API_TOKEN = os.environ.get("API_TOKEN", "").strip()
ALLOWED_ORIGINS = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "*").split(",") if o.strip()]
LENDERS_PATH = os.environ.get("LENDERS_PATH", os.path.join(os.path.dirname(__file__), "lenders.json"))

# v3.7.8b: a deploy-visible stamp SEPARATE from the reading-engine version.
# The memory/server fixes live in app.py / Dockerfile / render.yaml and never
# touch engine.py, so /health's "engine" field could not tell two deploys
# apart. This one changes with every server-side release.
APP_BUILD = "3.9.0"

# ---- v3.8.0: Microsoft sign-in + roles ----
# The tenant-specific authorize endpoint is the access gate: only accounts in
# the company's own Microsoft tenant can complete sign-in, so every
# @gothamcapitalfunding.com work account works with no per-rep list to keep.
MS_CLIENT_ID = os.environ.get('MS_CLIENT_ID', '').strip()
MS_CLIENT_SECRET = os.environ.get('MS_CLIENT_SECRET', '').strip()
MS_TENANT = os.environ.get('MS_TENANT', '').strip()      # tenant ID or primary domain
ADMIN_EMAILS = {e.strip().lower()
                for e in os.environ.get('ADMIN_EMAILS',
                                        'paul@gothamcapitalfunding.com').split(',')
                if e.strip()}

def _ms_configured():
    return bool(MS_CLIENT_ID and MS_CLIENT_SECRET and MS_TENANT)

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = MAX_MB * 1024 * 1024
CORS(app, origins=ALLOWED_ORIGINS, allow_headers=["Authorization", "Content-Type"],
     methods=["GET", "POST", "DELETE", "OPTIONS"])
logging.basicConfig(level=logging.INFO)

try:
    LENDERS = matcher.load_lenders(LENDERS_PATH)
except Exception:
    LENDERS = []
    logging.exception("could not load lenders.json — matching disabled")

OPEN_PATHS = {'/health', '/', '/login'}   # the UI page itself is public; the API is not
COOKIE_NAME = 'dm_auth'
USER_COOKIE = 'dm_user'                   # v3.8.0: signed Microsoft identity
USER_COOKIE_DAYS = 180

def _cookie_sig():
    """Deterministic session value derived from the access code - no server-side
    session store, and rotating API_TOKEN instantly logs every device out."""
    return hmac.new(API_TOKEN.encode(), b'dm-auth-v1', hashlib.sha256).hexdigest()

# ---- v3.8.0: the signed identity cookie ----
# Value: base64url(json {e:email, n:name, t:issued-at}) + '.' + hmac. Keyed off
# API_TOKEN like the code cookie, so rotating the access code still logs every
# device out — Microsoft sessions included.
def _user_key():
    return hmac.new((API_TOKEN or 'dm-local').encode(), b'dm-user-v1',
                    hashlib.sha256).digest()

def _sign_user(email, name):
    payload = base64.urlsafe_b64encode(json.dumps(
        {'e': email, 'n': name, 't': int(time.time())},
        separators=(',', ':')).encode()).decode().rstrip('=')
    sig = hmac.new(_user_key(), payload.encode(), hashlib.sha256).hexdigest()
    return payload + '.' + sig

def _read_user_cookie():
    """{'e','n','t'} when the dm_user cookie verifies and hasn't aged out."""
    raw = request.cookies.get(USER_COOKIE, '')
    if not raw or '.' not in raw:
        return None
    payload, _, sig = raw.rpartition('.')
    want = hmac.new(_user_key(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, want):
        return None
    try:
        d = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
        if not d.get('e'):
            return None
        if time.time() - float(d.get('t') or 0) > USER_COOKIE_DAYS * 24 * 3600:
            return None
        return d
    except Exception:
        return None

def _identity():
    """Who is making this request, resolved once per request.

    -> dict(email, name, role: 'admin'|'rep'|'team', scope) where scope is the
    db-layer visibility filter: None = everything, 'team' = the access-code
    bucket + legacy unowned, an email = that rep only. A Microsoft sign-in
    outranks a code cookie present on the same browser; the Bearer token (an
    API client — Paulie's own tooling) and a no-token local install both act
    as admin, which keeps every pre-3.8 caller working unchanged."""
    if getattr(g, '_ident', None):
        return g._ident
    ident = None
    u = _read_user_cookie()
    if u:
        email = str(u['e']).strip().lower()
        role = 'admin' if email in ADMIN_EMAILS else 'rep'
        ident = dict(email=email, name=u.get('n') or email.split('@')[0],
                     role=role, scope=(None if role == 'admin' else email))
    if ident is None:
        sent = (request.headers.get('Authorization') or '').replace('Bearer ', '').strip()
        if API_TOKEN and sent and hmac.compare_digest(sent, API_TOKEN):
            ident = dict(email=None, name='API', role='admin', scope=None)
    if ident is None and API_TOKEN and hmac.compare_digest(
            request.cookies.get(COOKIE_NAME, ''), _cookie_sig()):
        ident = dict(email='team', name='Team', role='team', scope='team')
    if ident is None:
        # only reachable when API_TOKEN is unset (local dev / tests): open, unscoped
        ident = dict(email=None, name=None, role='admin', scope=None)
    g._ident = ident
    return ident

def _scope_for_request():
    """The db visibility filter for THIS request. Admins may view as one rep
    via ?rep=<email>|team (the master dashboard drill-in); everyone else gets
    their own scope, whatever query params they send."""
    ident = _identity()
    if ident['role'] == 'admin':
        rep = (request.args.get('rep') or '').strip().lower()
        if rep and rep not in ('all', '*'):
            return rep                    # 'team' or a rep's email
        return None
    return ident['scope']

def _deal_guard(sid):
    """None when this viewer may see the deal; a 404 response otherwise.
    A rep probing another rep's deal ids learns nothing — not even existence."""
    if db.visible_to(sid, _scope_for_request()):
        return None
    return jsonify(error='not found'), 404

def _require_admin():
    """None for admins; 403 for everyone else."""
    if _identity()['role'] == 'admin':
        return None
    return jsonify(error='forbidden'), 403

def _owner_for(ident):
    """(owner_email, owner_name) a new deal is stamped with, from the analyzing
    identity: signed-in reps and admins own by email, code sessions share
    'team', tokenless local installs stay unowned (pre-3.8 behavior)."""
    if ident.get('email') and ident['role'] in ('admin', 'rep'):
        return ident['email'], ident.get('name')
    if ident['role'] == 'team':
        return 'team', 'Team'
    return None, None

@app.before_request
def _auth():
    if request.method == 'OPTIONS' or request.path in OPEN_PATHS \
            or request.path.startswith('/auth/'):
        return None
    if not API_TOKEN:
        return None                      # unset = open (local dev only)
    sent = (request.headers.get('Authorization') or '').replace('Bearer ', '').strip()
    if sent and hmac.compare_digest(sent, API_TOKEN):
        return None                      # API clients (curl/Postman) still use Bearer
    if _read_user_cookie():
        return None                      # Microsoft sign-in (v3.8.0)
    if hmac.compare_digest(request.cookies.get(COOKIE_NAME, ''), _cookie_sig()):
        return None                      # browsers use the login cookie
    return jsonify(error='unauthorized'), 401

@app.post("/login")
def login():
    """Trade the access code for a long-lived HttpOnly cookie (the lock screen).
    v3.8.0: a code session is the shared 'Team' identity — rep level, never admin."""
    body = request.get_json(force=True, silent=True) or {}
    code = str(body.get('code') or '').strip()
    if not API_TOKEN:
        return {"ok": True, "note": "auth disabled"}
    if not code or not hmac.compare_digest(code, API_TOKEN):
        time.sleep(0.4)                  # blunt brute-force attempts
        return jsonify(error='wrong access code'), 401
    resp = jsonify(ok=True)
    resp.set_cookie(COOKIE_NAME, _cookie_sig(), max_age=180*24*3600,
                    httponly=True, secure=request.is_secure, samesite='Lax')
    return resp

# ---- v3.8.0: Microsoft sign-in (OAuth 2.0 authorization-code flow) ----
_MS_STATE_MAX_AGE = 600                  # seconds a sign-in attempt may take

def _ms_redirect_uri():
    # Render terminates TLS in front of us; honor the forwarded proto so the
    # registered redirect URI is always the public https URL.
    proto = request.headers.get('X-Forwarded-Proto', request.scheme)
    return f"{proto}://{request.host}/auth/ms/callback"

def _ms_state():
    raw = f"{int(time.time())}.{uuid.uuid4().hex}"
    sig = hmac.new(_user_key(), raw.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{raw}.{sig}"

def _ms_state_ok(state):
    try:
        ts, nonce, sig = (state or '').split('.')
        want = hmac.new(_user_key(), f"{ts}.{nonce}".encode(),
                        hashlib.sha256).hexdigest()[:32]
        return (hmac.compare_digest(sig, want)
                and time.time() - int(ts) <= _MS_STATE_MAX_AGE)
    except Exception:
        return False

def _ms_exchange(code, redirect_uri):
    """code -> {'email','name'} via the tenant token endpoint + Microsoft Graph.
    Split out (and import-light) so tests can exercise the callback with a fake.
    Returns None on any failure; never raises."""
    import urllib.request, urllib.parse
    try:
        tok_req = urllib.request.Request(
            f"https://login.microsoftonline.com/{urllib.parse.quote(MS_TENANT)}/oauth2/v2.0/token",
            data=urllib.parse.urlencode({
                'client_id': MS_CLIENT_ID, 'client_secret': MS_CLIENT_SECRET,
                'grant_type': 'authorization_code', 'code': code,
                'redirect_uri': redirect_uri,
                'scope': 'openid profile email User.Read'}).encode(),
            headers={'Content-Type': 'application/x-www-form-urlencoded'})
        with urllib.request.urlopen(tok_req, timeout=20) as r:
            tok = json.loads(r.read().decode())
        access = tok.get('access_token')
        if not access:
            return None
        me_req = urllib.request.Request(
            "https://graph.microsoft.com/v1.0/me",
            headers={'Authorization': f'Bearer {access}'})
        with urllib.request.urlopen(me_req, timeout=20) as r:
            prof = json.loads(r.read().decode())
        email = (prof.get('mail') or prof.get('userPrincipalName') or '').strip().lower()
        if not email or '@' not in email:
            return None
        return dict(email=email, name=(prof.get('displayName') or '').strip() or None)
    except Exception:
        logging.exception("Microsoft sign-in exchange failed")
        return None

@app.get("/auth/ms/login")
def ms_login():
    if not _ms_configured():
        return redirect('/#ms=unconfigured')
    import urllib.parse
    q = urllib.parse.urlencode({
        'client_id': MS_CLIENT_ID, 'response_type': 'code',
        'redirect_uri': _ms_redirect_uri(), 'response_mode': 'query',
        'scope': 'openid profile email User.Read', 'state': _ms_state()})
    return redirect(
        f"https://login.microsoftonline.com/{urllib.parse.quote(MS_TENANT)}"
        f"/oauth2/v2.0/authorize?{q}")

@app.get("/auth/ms/callback")
def ms_callback():
    if not _ms_configured():
        return redirect('/#ms=unconfigured')
    if request.args.get('error'):
        # the tenant refused the account (wrong tenant, consent denied, …)
        logging.warning("Microsoft sign-in refused: %s", request.args.get('error'))
        return redirect('/#ms=denied')
    if not _ms_state_ok(request.args.get('state')):
        return redirect('/#ms=denied')
    code = request.args.get('code') or ''
    user = _ms_exchange(code, _ms_redirect_uri()) if code else None
    if not user:
        return redirect('/#ms=denied')
    # v3.8.1: the rep directory — email + display name recorded on every
    # sign-in, so names shown anywhere in the app always match the account
    try:
        db.upsert_user(user['email'], user.get('name'))
    except Exception:
        pass
    resp = redirect('/')
    resp.set_cookie(USER_COOKIE, _sign_user(user['email'], user.get('name')),
                    max_age=USER_COOKIE_DAYS*24*3600, httponly=True,
                    secure=request.is_secure, samesite='Lax')
    return resp

@app.post("/auth/logout")
def logout():
    """Sign out this browser: clears both the Microsoft identity and the
    access-code cookie."""
    resp = jsonify(ok=True)
    resp.delete_cookie(USER_COOKIE)
    resp.delete_cookie(COOKIE_NAME)
    return resp

@app.get("/me")
def me():
    """Auth probe for the UI - 401 here means show the lock screen.
    v3.8.0: also says WHO is signed in, so the UI can show the user chip,
    scope its views, and reveal the admin dashboard to admins only."""
    ident = _identity()
    # v3.8.1: sessions signed in before the rep directory existed still carry
    # the name in their cookie — record it here so their deals resolve too
    if ident.get('email') and ident['role'] in ('admin', 'rep'):
        try:
            db.upsert_user(ident['email'], ident.get('name'))
        except Exception:
            pass
    return {"ok": True,
            "user": dict(email=ident['email'], name=ident['name'],
                         role=ident['role'], admin=(ident['role'] == 'admin')),
            "ms_login": _ms_configured()}

@app.errorhandler(413)
def _too_big(e):
    return jsonify(error=f'upload exceeds the {MAX_MB}MB limit'), 413

@app.get("/")
def home():
    """Serve the web UI from the same service - one URL, no CORS, private repo OK."""
    return send_file(os.path.join(os.path.dirname(__file__), "index.html"))

@app.get("/health")
def health():
    return {"ok": True, "service": "dealmatcher",
            "engine": engine.ENGINE_VERSION, "build": APP_BUILD,
            "lenders": len(LENDERS),
            "auth_required": bool(API_TOKEN),
            "ms_login": _ms_configured(),      # the lock screen shows the button only when true
            "ai_fallback": ai_fallback.available(),
            # v3.9.0: the KIND of the last failed scan read ("AuthenticationError",
            # "cut off"), never its text - so a silent reader can be diagnosed
            "scan_reader_last_problem": ai_fallback.LAST_PROBLEM}

def _safe_name(name):
    base = os.path.basename(name or 'file.pdf').replace('\\', '_')
    base = ''.join(ch for ch in base if ch.isalnum() or ch in ' ._-()')
    return base[:120] or 'file.pdf'

def _ai_read_cached(path):
    """ai_fallback.extract with a file-fingerprint cache: the first API read of a
    file is stored; every later upload of the identical bytes returns the stored
    answer. Re-running a deal can never produce a different number than last time."""
    try:
        h = hashlib.sha256()
        with open(path, 'rb') as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b''):
                h.update(chunk)
        sha = h.hexdigest()
    except Exception:
        return ai_fallback.extract(path)          # unhashable file: read uncached
    key = f"{sha}:{ai_fallback.MODEL}:{ai_fallback.PROMPT_VERSION}"
    hit = db.get_ai_read(key)
    if hit is not None:
        return hit
    out = ai_fallback.extract(path)
    if out:
        db.put_ai_read(key, sha, ai_fallback.MODEL, out)
    return out

def _noting_misses(missed):
    """v3.9.0: the scan reader, remembering which files it gave nothing for. All
    five Whitehall Hotel scans came back empty and nothing on screen said so."""
    def read(path):
        out = _ai_read_cached(path)
        if not out:
            missed.append(os.path.basename(path))
        return out
    return read

# ---------------------------------------------------------------------------
# v3.7.1 — honest revenue at the API layer
#
# Paulie 2026-08-14: "it's okay to honestly report that you couldn't read the
# PDF … as long as it's accurate most of the time."  Engine 3.7.0 publishes an
# average ONLY for months it can stand behind (revenue_evidence[]) and names
# the months it can't (revenue_gaps[]); months_in_average == 0 now always means
# avg_gross_revenue is None.  Two rules follow HERE, at the boundary:
#
#   1. lenders are never matched off a revenue nobody can vouch for — matcher.py
#      falls back to avg_true_revenue, which is exactly the figure the UI is
#      suppressing, so it is blanked before the deal reaches the matcher;
#   2. no printed artefact (one-pager, Home row) may quote a figure the screen
#      is suppressing.
#
# Every helper is a no-op on a payload that predates the honesty keys, so a
# v3.6-shaped submission keeps its v3.6 behaviour byte for byte.
# NOTE: matcher.py and engine.py are owned by other agents — nothing below
# edits them; the gating lives entirely in this module.
# ---------------------------------------------------------------------------
_HON_KEYS = ('revenue_gaps', 'revenue_evidence', 'revenue_complete',
             'multi_account', 'account_revenue', 'account_conflict',
             'revenue_history')

def _honest_payload(result):
    """True once the engine speaks the revenue-integrity vocabulary at all."""
    return isinstance(result, dict) and any(result.get(k) is not None for k in _HON_KEYS)

def _revenue_backed(result):
    """True when this deal carries an average monthly revenue the engine stands
    behind.  On a pre-3.7 payload this is the old behaviour (gross, else the
    netted figure), so nothing about an existing deal changes."""
    if not isinstance(result, dict):
        return True
    if result.get('avg_gross_revenue') is not None:
        return True
    if _honest_payload(result):
        return False                       # the engine spoke, and published nothing
    return result.get('avg_true_revenue') is not None

def _gap_periods(result):
    """The period keys the engine could not publish, as comparable strings."""
    out = set()
    for g in (result.get('revenue_gaps') or []):
        if isinstance(g, dict) and g.get('period') not in (None, ''):
            out.add(str(g['period']).strip().lower())
    return out

def _honest_for_print(result):
    """The submission as the SCREEN shows it: any figure the engine can't stand
    behind is blanked, so the one-pager can never print what the UI suppresses.
    Returns the original object untouched on a pre-3.7 payload."""
    if not _honest_payload(result):
        return result
    out = copy.deepcopy(result)
    if not _revenue_backed(out):
        out['avg_gross_revenue'] = None
        out['avg_true_revenue'] = None
        out['avg_true_revenue_complete_periods'] = None
    gaps = _gap_periods(out)
    if gaps:
        for a in (out.get('accounts') or []):
            # let the PDF re-average over what survives instead of quoting a
            # precomputed figure that included an unbacked month
            a['avg_gross'] = None
            for m in (a.get('months') or []):
                if str(m.get('period_key')).strip().lower() in gaps:
                    m['gross'] = m['recon_sum'] = m['true'] = None
    return out

# v3.7.8: one deal is read at a time. A single deal already fans out inside —
# page-image conversion + OCR subprocesses + parallel statement reads — and two
# deals doing that at once is exactly what ran the 2GB instance out of memory
# mid-run ("running out of firepower"). Concurrent submissions now wait their
# turn at this gate; each finishes at full speed. Raise ANALYZE_CONCURRENCY in
# Render's Environment tab only after moving to a bigger instance.
_ANALYZE_GATE = threading.BoundedSemaphore(
    max(1, int(os.environ.get('ANALYZE_CONCURRENCY', '1') or 1)))

@app.post("/analyze")
def analyze():
    files = request.files.getlist("files")
    if not files:
        return jsonify(error="No files uploaded (send multipart field 'files')."), 400
    if len(files) > MAX_FILES:
        return jsonify(error=f"Too many files (max {MAX_FILES})."), 400

    rid = uuid.uuid4().hex[:12]
    tmp = tempfile.mkdtemp(prefix='dm_')
    paths, meta = [], {}
    gate_held = False
    try:
        for f in files:
            name = _safe_name(f.filename)
            p = os.path.join(tmp, f"{len(paths):02d}_{name}")
            f.save(p)
            with open(p, 'rb') as fh:
                magic = fh.read(5)
            if not magic.startswith(b'%PDF'):
                return jsonify(error=f"'{name}' is not a PDF."), 400
            paths.append(p)
            meta[os.path.basename(p)] = name

        # v3.0 — ONE reading pipeline (Paulie's call, 2026-08-10):
        #   * text cache: no file is ever extracted/OCR'd twice (flywheel lookup)
        #   * scans go straight to the reader, in parallel — no local OCR
        #   * the deterministic parser is the VERIFIER: where it ties out, the
        #     month is "verified"; everywhere else "auto-read" (every bank works)
        #   * every reader result is cached by file fingerprint: identical bytes
        #     always return identical answers, forever
        # the gate opens only for the heavy read — file receipt/validation above
        # stays instant even while another deal is being processed
        _ANALYZE_GATE.acquire()
        gate_held = True
        ai_on = ai_fallback.available()
        # v3.4.0: rep-taught rules are read fresh on EVERY analyze — teaching in
        # the UI changes the very next deal, no rebuild, no redeploy
        rules = db.get_rules_keys()
        missed = []
        result = engine.analyze(
            paths,
            ai_extract=(_noting_misses(missed) if ai_on else None),
            text_cache=db.get_text_by_hash,
            learned_rules=rules)
        result['learned_rules_applied'] = rules   # lets the UI show 'taught' state
        result['reader_failed'] = [meta.get(x, x) for x in missed]
        # engine returns per-file text/ocr/kind/bank so we never re-extract (v1 ran
        # the full OCR pass a SECOND time here - scanned deals took 2x as long)
        recs = result.pop('_file_records', [])
        # show the user's ORIGINAL filenames everywhere, not our 00_-prefixed copies
        for r in recs:
            r['filename'] = meta.get(r['filename'], r['filename'])
        for acct in result.get('accounts', []):
            for m in acct.get('months', []):
                m['file'] = meta.get(m['file'], m['file'])
        for coll in (result.get('unreadable_files', []), result.get('unreconciled_files', []),
                     # v3.7.1: the honest-gap rows name a file to the REP — it must be
                     # the name they uploaded, never our 00_-prefixed working copy
                     result.get('revenue_gaps') or [], result.get('revenue_history') or [],
                     # v3.7.3 item 6: these rep-facing rows name files too
                     result.get('multi_period_files') or [],
                     result.get('deposit_count_sources') or [],
                     result.get('credits_to_check') or []):
            for u in coll:
                if isinstance(u, dict) and u.get('file'):
                    u['file'] = meta.get(u['file'], u['file'])
        # v3.7.3 item 6: ignored_accounts carries a LIST of files per entry,
        # and application_file is a bare filename
        for u in result.get('ignored_accounts') or []:
            if isinstance(u, dict) and u.get('files'):
                u['files'] = [meta.get(x, x) for x in u['files']]
        if result.get('application_file'):
            result['application_file'] = meta.get(result['application_file'],
                                                  result['application_file'])

        # ---- v3.2.0: keep the originals so the transaction view can open the
        # statement beside its rows (retention approved by Paulie 2026-08-12).
        # Best-effort: a full disk must never fail the analyze itself.
        try:
            for p in paths:
                h = hashlib.sha256()
                with open(p, 'rb') as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b''):
                        h.update(chunk)
                db.save_pdf(h.hexdigest(), p)
        except Exception:
            logging.exception("[%s] could not store originals", rid)
        # which files the UI can offer a transaction view for (no text — the
        # stored text stays server-side; the table is fetched per file on click)
        result['files'] = [dict(filename=r.get('filename'), sha256=r.get('sha256'),
                                kind=r.get('kind'), ocr=bool(r.get('ocr')),
                                pdf=(db.pdf_path(r.get('sha256')) is not None))
                           for r in recs]

        # ---- lender matching closes the loop ----
        # Matching runs ONLY when an application was uploaded. Statements alone
        # still get the full breakdown, but industry/TIB/FICO/state live on the
        # app, so matching without it is guesswork (Paulie's call, 2026-08-06).
        match_result = None
        has_app = bool(result.get('application_file'))
        if not has_app:
            result['matching_skipped'] = 'no_application'
        # v3.7.1: a revenue nobody can vouch for never reaches the matcher.
        # matcher.deal_from_analysis() falls back to avg_true_revenue — the very
        # figure the UI is suppressing — so it is blanked here instead, which
        # makes every revenue criterion read 'unknown' (and profile_complete
        # False) rather than quietly passing on a number we can't defend.
        rev_backed = _revenue_backed(result)
        if not rev_backed:
            result['revenue_unverified'] = True
        if LENDERS and has_app:
            deal = matcher.deal_from_analysis(result)
            if not rev_backed:
                deal['monthly_revenue'] = None
            if request.form.get('position'):
                try:
                    deal['position'] = int(request.form['position'])
                except ValueError:
                    pass
            match_result = matcher.match(deal, LENDERS)
            if not rev_backed and isinstance(match_result, dict):
                match_result['revenue_unverified'] = True
                match_result['profile_complete'] = False
                if 'monthly_revenue' not in (match_result.get('unknown_fields') or []):
                    match_result.setdefault('unknown_fields', []).append('monthly_revenue')
            result['deal_profile'] = deal
            result['matches'] = match_result

        # ---- persist everything (the flywheel) ----
        try:
            # v3.8.0: stamp who analyzed the deal. Signed-in reps (and admins)
            # own their deals by email; access-code sessions share the 'team'
            # bucket; tokenless local installs stay unowned (legacy behavior).
            _owner_email, _owner_name = _owner_for(_identity())
            # v3.9.0: the very same files again is the same deal. It used to be
            # saved a second time (First Street Wine shows twice); now the deal
            # already stored is re-read in place and keeps its number, its
            # answers and its edits.
            again = db.find_same_files([r.get('sha256') for r in recs
                                        if r.get('kind') != 'duplicate'], _owner_email)
            if again and db.update_submission_result(again, result, recs, match_result):
                result['submission_id'] = again
                result['repeat_upload'] = True
            else:
                result['submission_id'] = db.save_submission(
                    result, recs, match_result,
                    owner_email=_owner_email, owner_name=_owner_name)
            result['owner_email'] = _owner_email
        except Exception:
            logging.exception("[%s] persistence failed", rid)
            result['submission_id'] = None
            result.setdefault('warnings', []).append('result not saved to the training store')
        return jsonify(result)
    except Exception as e:
        logging.exception("[%s] analyze failed", rid)
        return jsonify(error="processing failed", request_id=rid), 500
    finally:
        if gate_held:
            _ANALYZE_GATE.release()
        shutil.rmtree(tmp, ignore_errors=True)
        # a deal run touches big transient buffers (page images, per-file text,
        # reader payloads) — collect promptly so the next run starts clean
        gc.collect()

_NUM_FIELDS = ('fico', 'tib_months', 'monthly_revenue', 'negative_days', 'nsf',
               'deposits', 'requested', 'position')

def _coerce_deal(deal):
    """Hand-entered JSON may carry '650' or '$50k' - coerce instead of 500ing."""
    out = dict(deal)
    for k in _NUM_FIELDS:
        v = out.get(k)
        if isinstance(v, str):
            s = v.replace('$', '').replace(',', '').strip().lower()
            mult = 1000 if s.endswith('k') else 1
            s = s.rstrip('k')
            try:
                out[k] = float(s) * mult if '.' in s else int(float(s) * mult)
            except ValueError:
                out[k] = None
    return out

@app.post("/submissions/<int:sid>/files")
def add_files(sid):
    """v3.8.1 — add late statements to a deal that's already submitted.

    The flagged ••transfer accounts (or any statement that arrives after the
    fact) get dropped here and the WHOLE deal is re-read in place: stored
    originals + the new files run through the same pipeline as /analyze, so
    cross-account transfer netting, missing-account flags, months, ADBs and
    lender matching all come out right — under the same deal number, same
    owner. Stored files re-read for free (text cache by fingerprint); only
    the new files cost anything. Corrections, position, marks, feedback and
    to-dos survive untouched (they live in their own tables and re-fold).

    Accepts multipart files[] -> the full refreshed submission payload."""
    guard = _deal_guard(sid)
    if guard:
        return guard
    files = request.files.getlist("files")
    # v3.9.0: ?again=1 re-reads the stored files with today's reader, no upload
    if not files and request.args.get('again') != '1':
        return jsonify(error="No files uploaded (send multipart field 'files')."), 400
    if len(files) > MAX_FILES:
        return jsonify(error=f"Too many files (max {MAX_FILES})."), 400
    stored = db.stored_files_for_deal(sid)
    if not stored:
        # a pre-v3.2 relic with no stored files: a re-read would silently
        # REPLACE the whole deal with just the new statements — refuse instead
        return jsonify(error=("This deal can't take added statements — it was run before "
                              "originals were kept. Run it as a new deal with all the files "
                              "instead.")), 409
    # every original this deal was read from must still be on disk — otherwise
    # months could silently vanish from the re-read, which is never acceptable
    missing = [f['filename'] for f in stored
               if f.get('kind') in ('application', 'statement', 'statement_ai')
               and not (f.get('sha256') and db.pdf_path(f['sha256']))]
    if missing:
        return jsonify(error=("This deal can't take added statements — the original copies of "
                              + ", ".join(missing[:3])
                              + (" and more" if len(missing) > 3 else "")
                              + " aren't stored (it was run on an older version). "
                              "Run it as a new deal with all the files instead.")), 409

    rid = uuid.uuid4().hex[:12]
    tmp = tempfile.mkdtemp(prefix='dm_add_')
    paths, meta, new_paths = [], {}, []
    gate_held = False
    try:
        for f in stored:                       # the deal's existing originals
            p0 = f.get('sha256') and db.pdf_path(f['sha256'])
            if not p0:
                continue                       # non-essential kind with no copy
            name = _safe_name(f['filename'])
            p = os.path.join(tmp, f"{len(paths):02d}_{name}")
            shutil.copyfile(p0, p)
            paths.append(p)
            meta[os.path.basename(p)] = f['filename']
        for f in files:                        # the late arrivals
            name = _safe_name(f.filename)
            p = os.path.join(tmp, f"{len(paths):02d}_{name}")
            f.save(p)
            with open(p, 'rb') as fh:
                magic = fh.read(5)
            if not magic.startswith(b'%PDF'):
                return jsonify(error=f"'{name}' is not a PDF."), 400
            paths.append(p)
            new_paths.append(p)
            meta[os.path.basename(p)] = name

        _ANALYZE_GATE.acquire()
        gate_held = True
        ai_on = ai_fallback.available()
        rules = db.get_rules_keys()
        missed = []
        result = engine.analyze(
            paths,
            ai_extract=(_noting_misses(missed) if ai_on else None),
            text_cache=db.get_text_by_hash,
            learned_rules=rules)
        result['learned_rules_applied'] = rules
        result['reader_failed'] = [meta.get(x, x) for x in missed]
        recs = result.pop('_file_records', [])
        for r in recs:
            r['filename'] = meta.get(r['filename'], r['filename'])
        for acct in result.get('accounts', []):
            for m in acct.get('months', []):
                m['file'] = meta.get(m['file'], m['file'])
        for coll in (result.get('unreadable_files', []), result.get('unreconciled_files', []),
                     result.get('revenue_gaps') or [], result.get('revenue_history') or [],
                     result.get('multi_period_files') or [],
                     result.get('deposit_count_sources') or [],
                     result.get('credits_to_check') or []):
            for u in coll:
                if isinstance(u, dict) and u.get('file'):
                    u['file'] = meta.get(u['file'], u['file'])
        for u in result.get('ignored_accounts') or []:
            if isinstance(u, dict) and u.get('files'):
                u['files'] = [meta.get(x, x) for x in u['files']]
        if result.get('application_file'):
            result['application_file'] = meta.get(result['application_file'],
                                                  result['application_file'])
        # keep the new originals for the side-by-side viewer (best-effort)
        try:
            for p in new_paths:
                h = hashlib.sha256()
                with open(p, 'rb') as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b''):
                        h.update(chunk)
                db.save_pdf(h.hexdigest(), p)
        except Exception:
            logging.exception("[%s] could not store added originals", rid)
        result['files'] = [dict(filename=r.get('filename'), sha256=r.get('sha256'),
                                kind=r.get('kind'), ocr=bool(r.get('ocr')),
                                pdf=(db.pdf_path(r.get('sha256')) is not None))
                           for r in recs]

        # lender matching, exactly as /analyze does it
        match_result = None
        has_app = bool(result.get('application_file'))
        if not has_app:
            result['matching_skipped'] = 'no_application'
        rev_backed = _revenue_backed(result)
        if not rev_backed:
            result['revenue_unverified'] = True
        if LENDERS and has_app:
            deal = matcher.deal_from_analysis(result)
            if not rev_backed:
                deal['monthly_revenue'] = None
            match_result = matcher.match(deal, LENDERS)
            if not rev_backed and isinstance(match_result, dict):
                match_result['revenue_unverified'] = True
                match_result['profile_complete'] = False
                if 'monthly_revenue' not in (match_result.get('unknown_fields') or []):
                    match_result.setdefault('unknown_fields', []).append('monthly_revenue')
            result['deal_profile'] = deal
            result['matches'] = match_result

        if not db.update_submission_result(sid, result, recs, match_result):
            return jsonify(error='not found'), 404
        # answer with the STORED read-back (corrections re-folded, position and
        # ui_prefs riding along) so the UI re-renders the deal exactly as a
        # Vault open would show it
        out = db.get_submission(sid)
        if out is None:
            return jsonify(error='not found'), 404
        out['submission_id'] = sid
        out['owner'] = db.owner_of(sid)
        out['files_added'] = len(new_paths)
        return jsonify(out)
    except Exception:
        logging.exception("[%s] add-files failed", rid)
        return jsonify(error="processing failed", request_id=rid), 500
    finally:
        if gate_held:
            _ANALYZE_GATE.release()
        shutil.rmtree(tmp, ignore_errors=True)
        gc.collect()

@app.post("/match")
def match_only():
    """Match a hand-entered deal profile without uploading documents."""
    deal = _coerce_deal(request.get_json(force=True, silent=True) or {})
    if not LENDERS:
        return jsonify(error='lender data unavailable'), 503
    return jsonify(matcher.match(deal, LENDERS))

# ---- Home dashboard (v3.6.0): the rep's landing page — active deals, the
# week's stats, what needs attention, and the latest activity, in ONE call.
# Auth-protected like every data route (deliberately NOT in OPEN_PATHS).
# FRONTEND CONTRACT (the UI codes against exactly this):
#   GET /home -> {status:'ok',
#     deals:[{sid, business, created_at, months, avg_monthly_revenue,
#             qualify:{n,total}, positions, flags:{position_unset,
#             missing_statements, needs_pull}, archived, last_activity}],
#     stats:{active, deals_this_week, avg_revenue, avg_qualify},
#     attention:[{sid, business, text, kind}],
#     activity:[{when, sid, business, text}]}
def _home_honesty(data):
    """v3.7.1: a Home row must not quote an average the deal itself suppresses.
    db.home_data() takes avg_gross_revenue, else avg_true_revenue — the second
    half of that fallback is exactly what the honesty contract retires. Rows
    whose deal has no backed revenue come back with avg_monthly_revenue=None
    (the UI already renders that as '—') plus revenue_unverified:true.
    Best-effort throughout: any failure leaves the payload exactly as built."""
    try:
        deals = [d for d in (data.get('deals') or []) if isinstance(d, dict)]
        sids = [d['sid'] for d in deals if d.get('sid') is not None]
        if not sids:
            return data
        backed = {}
        c = db._conn()
        try:
            q = ("SELECT id, result_json FROM submissions WHERE id IN (%s)"
                 % ",".join("?" * len(sids)))
            for sid, rj in c.execute(q, sids):
                try:
                    backed[sid] = _revenue_backed(json.loads(rj) if rj else {})
                except Exception:
                    backed[sid] = True
        finally:
            c.close()
        for d in deals:
            if backed.get(d.get('sid'), True) is False:
                d['avg_monthly_revenue'] = None
                d['revenue_unverified'] = True
    except Exception:
        logging.exception("home honesty pass failed")
    return data

@app.get("/home")
def home_dashboard():
    # v3.8.0: scoped to the viewer — a rep sees their own dashboard, a code
    # session the shared team bucket, an admin everything (or one rep via
    # ?rep=<email>|team, the master-dashboard drill-in).
    return jsonify(status='ok',
                   **_home_honesty(db.home_data(len(LENDERS),
                                                scope=_scope_for_request())))

# ---- v3.8.0: the master dashboard (admins only) ----
@app.get("/admin/overview")
def admin_overview():
    guard = _require_admin()
    if guard:
        return guard
    return jsonify(status='ok', **db.admin_overview(len(LENDERS)))

@app.post("/submissions/<int:sid>/owner")
def set_deal_owner(sid):
    """Assign a deal to a rep (the Vault right-click / legacy-deal cleanup).
    Admins only. Accepts {email: 'rep@…'|'team'|null, name?} -> {ok:true}."""
    guard = _require_admin()
    if guard:
        return guard
    body = request.get_json(force=True, silent=True) or {}
    email = body.get('email')
    if email is not None:
        email = str(email).strip().lower()
        if email and email != 'team' and '@' not in email:
            return jsonify(error="email must be a rep's email, 'team', or null"), 400
        email = email or None
    if not db.set_owner(sid, email, body.get('name')):
        return jsonify(error='not found'), 404
    return {"ok": True}

@app.post("/submissions/<int:sid>/archive")
def archive_submission(sid):
    """Contract: accepts {archived:bool} -> {ok:true}; 404 unknown submission.
    Archiving hides a deal from the Home dashboard; the deal and all its
    stored rows stay intact (delete stays a separate, deliberate action)."""
    guard = _deal_guard(sid)
    if guard:
        return guard
    body = request.get_json(force=True, silent=True) or {}
    if not db.set_archived(sid, bool(body.get('archived'))):
        return jsonify(error='not found'), 404
    return {"ok": True}

@app.get("/submissions")
def submissions():
    return jsonify(db.list_submissions(limit=min(int(request.args.get('limit', 100)), 500),
                                       offset=int(request.args.get('offset', 0)),
                                       scope=_scope_for_request()))

@app.get("/submissions/<int:sid>")
def submission(sid):
    guard = _deal_guard(sid)
    if guard:
        return guard
    r = db.get_submission(sid)
    if r:
        r['owner'] = db.owner_of(sid)     # v3.8.0: the Vault owner column
    return (jsonify(r) if r else (jsonify(error='not found'), 404))

@app.delete("/submissions/<int:sid>")
def delete_submission(sid):
    """Right-click delete from the Deal Vault. Removes the deal AND its stored
    training rows — for junk/test runs that would otherwise skew the stats."""
    guard = _deal_guard(sid)
    if guard:
        return guard
    if db.delete_submission(sid):
        return {"ok": True, "deleted": sid}
    return jsonify(error='not found'), 404

@app.post("/submissions/<int:sid>/correct")
def correct(sid):
    guard = _deal_guard(sid)
    if guard:
        return guard
    body = request.get_json(force=True, silent=True) or {}
    items = body.get('corrections') or ([body] if body.get('field_path') else [])
    if not items:
        return jsonify(error='send {"corrections":[{"field_path","old_value","new_value"}]}'), 400
    n = db.add_correction(sid, items, who=body.get('corrected_by'))
    if not n:
        return jsonify(error='submission not found'), 404
    return {"ok": True, "recorded": n}

_RULE_KINDS = ('funder_confirm', 'funder_block')

@app.post("/submissions/<int:sid>/feedback")
def feedback(sid):
    """Extraction verdict from the rep — right/wrong/dismiss, one click. This is
    the flywheel's training signal (Paulie 2026-08-12: "I feel like the training
    and stored data aspect is being neglected").

    v3.4.0: the body may ALSO carry rule:{kind,key,note?} — a taught fact
    (funder_confirm / funder_block) saved to the learned-rules store and applied
    on the very next analyze, no rebuild. A rule may come with or without a
    verdict; verdict is optional when a rule is present.

    Contract (the UI codes against exactly this):
      accepts {verdict?:'ok'|'bad'|'dismiss', scope?, sha?, note?, rule?:{kind,key,note?}}
      -> {ok:true, rule_saved?:bool}"""
    guard = _deal_guard(sid)
    if guard:
        return guard
    body = request.get_json(force=True, silent=True) or {}
    verdict = str(body.get('verdict') or '').strip().lower()
    rule = body.get('rule') if isinstance(body.get('rule'), dict) else None
    if rule is not None:
        kind = str(rule.get('kind') or '').strip().lower()
        key = str(rule.get('key') or '').strip().lower()
        if kind not in _RULE_KINDS or not key:
            return jsonify(error="rule must be {\"kind\": \"funder_confirm\"|\"funder_block\", \"key\": \"name\"}"), 400
    if verdict and verdict not in ('ok', 'bad', 'dismiss'):
        return jsonify(error="send {\"verdict\": \"ok\"|\"bad\"|\"dismiss\"} and/or a rule"), 400
    if not verdict and rule is None:
        return jsonify(error="send a verdict and/or a rule"), 400
    if verdict:
        if not db.add_feedback(sid, verdict, scope=body.get('scope'),
                               sha256=body.get('sha'), note=body.get('note')):
            return jsonify(error='not found'), 404
    resp = {"ok": True}
    if rule is not None:
        resp["rule_saved"] = bool(db.add_rule(rule.get('kind'), rule.get('key'),
                                              note=rule.get('note'), who='ui'))
    return resp

@app.get("/rules")
def rules_list():
    """Learned rules for the Training view — rich objects
    {'funder_confirm':[{key,note,created_at}...], 'funder_block':[...]}.
    (engine gets the plain-keys shape internally via db.get_rules_keys)."""
    return jsonify(db.get_rules())

@app.delete("/rules")
def rules_delete():
    """Un-teach one rule: {kind, key}. Auth-protected like every data route."""
    body = request.get_json(force=True, silent=True) or {}
    if db.remove_rule(body.get('kind'), body.get('key')):
        return {"ok": True}
    return jsonify(error='rule not found'), 404

# ---- transaction view (v3.2.0): deterministic itemization for digital
# statements; scans answer needs_pull until the rep clicks "pull transactions"
# (on-demand per Paulie 2026-08-12) ----
_SHA_RE = re.compile(r'^[0-9a-fA-F]{64}$')
DET_ITEMIZER_VERSION = 6   # bump when engine.itemize_transactions changes materially
# v3.7.3: bumped 5 -> 6 — the day-grouped portal capture (item 1c) and the
# unclaimed-money honesty interlock (item 1d) change results materially, and
# the live mtd44 17-row table (a ~80-row document served confidently, missing
# a +$190,000 wire) is cached under det:5 and must never be served again.
# Old cache rows are left in place (fingerprinted), simply never matched.
# v3.7.0: bumped 4 -> 5 — the carbon-copy itemizer (column geometry, statement-line
# exclusion, strict sign honesty, box reconciliation) changes results materially, and
# v3.6-era cached tables include wrongly-signed reads (Maine all-debits, M&T all-credits)
# that must never be served again. Old cache rows are left in place (fingerprinted),
# simply never matched.
                           # (2 = v3.3.0 sign proof + proven contract;
                           #  4 = v3.5.0 sign_known_frac + carbon-copy serving)
                           # v3.7.0 note: older cached payloads may predate the
                           # box/box_reconciled/sign_mode keys — _with_box_fields
                           # backfills honest defaults on every cache hit.

def _servable(r):
    """v3.5.0 carbon-copy-first serving (Paulie 2026-08-14: "Less verifying line
    by line, more carbon copying what's printed"). A table with rows is served
    whenever ANY of: the itemization is proven; the rows reconcile to the
    statement's own printed summary box (v3.7.0 box_reconciled); >=30% of rows
    carry printed balances (the bank's own ledger is on the page); or >=80% of
    row signs come from sections/columns/balance proof. Only signless layouts
    (no balances, no sections — the US Bank portal-export case) still gate
    behind the pull — unless the printed box exists, in which case the route
    below serves honest mode instead."""
    txns = r.get('transactions') or []
    if not txns:
        return False
    if r.get('proven') is True or r.get('box_reconciled') is True:
        return True
    if sum(1 for t in txns if t.get('balance') is not None) / len(txns) >= 0.30:
        return True
    return (r.get('sign_known_frac') or 0.0) >= 0.8

def _box_of(r):
    """The itemizer's printed-summary box, defensively: dict | first of a
    list | None (older engine versions carry no box at all)."""
    box = r.get('box')
    if isinstance(box, list):
        box = box[0] if box else None
    return box if isinstance(box, dict) else None

def _with_box_fields(payload):
    """Every served transactions payload carries the v3.7.0 carbon-copy keys,
    even when the rows came from an older cached read: box, box_reconciled,
    sign_mode default to their honest 'unknown' values."""
    payload.setdefault('box', None)
    payload.setdefault('box_reconciled', False)
    payload.setdefault('sign_mode', None)
    return payload

def _box_debits_total(box):
    """The box's full debit side: withdrawals_total + service charges (M&T
    prints LESS SERVICE CHARGES as its own box line). None when unprinted."""
    wd = box.get('withdrawals_total')
    if wd is None:
        return None
    try:
        return round(float(wd) + float(box.get('service_charges') or 0), 2)
    except (TypeError, ValueError):
        return wd

def _box_contradicts(r, box):
    """v3.7.0 guard: a section/column-guessed table whose sums DISAGREE with
    the statement's own printed box must never be served as signed truth (the
    printed box is the source of truth — Paulie's carbon-copy rule). True when
    a box exists, the read is neither proven nor box-reconciled, and either
    summary total misses its box counterpart by more than max($2, 0.5%).
    Defensive throughout: missing/unparseable figures never contradict."""
    if box is None:
        return False
    if r.get('proven') is True or r.get('box_reconciled') is True:
        return False
    s = r.get('summary') or {}
    def _off(got, want):
        if got is None or want is None:
            return False
        try:
            return abs(float(got) - float(want)) > max(2.0, 0.005 * abs(float(want)))
        except (TypeError, ValueError):
            return False
    return (_off(s.get('credit_total'), box.get('deposits_total'))
            or _off(s.get('debit_total'), _box_debits_total(box)))

def _verified(r):
    """One quiet payload flag: did the math tie end to end?"""
    return bool((r.get('verification') or {}).get('tie') is True
                or (r.get('chain') or {}).get('status') == 'verified')

@app.get("/files/<sha>.pdf")
def stored_file(sha):
    """Original statement PDF for the side-by-side viewer. Auth-protected like
    every other data route (deliberately NOT in OPEN_PATHS)."""
    if not _SHA_RE.match(sha or ''):
        return jsonify(error='not found'), 404
    p = db.pdf_path(sha.lower())
    if not p:
        return jsonify(error='not found'), 404
    return send_file(p, mimetype='application/pdf', as_attachment=False,
                     download_name=f"statement_{sha[:10]}.pdf")

def _txn_payload(f, payload):
    """Every transaction response carries the file identity + viewer link, looked
    up fresh each time (the PDF may appear later via re-upload)."""
    sha = f['sha256']
    p = db.pdf_path(sha)
    payload.update(file=f['filename'], sha=sha, pdf=bool(p),
                   pdf_url=(f"/files/{sha}.pdf" if p else None))
    return jsonify(payload)

@app.get("/submissions/<int:sid>/transactions")
def transactions(sid):
    guard = _deal_guard(sid)
    if guard:
        return guard
    f = db.file_for_submission(sid, request.args.get('sha'), request.args.get('filename'))
    if not f:
        return jsonify(error='not found'), 404
    sha = f['sha256']
    key_det = f"{sha}:det:{DET_ITEMIZER_VERSION}"
    if sha:
        hit = db.get_txn_read(key_det)
        if hit:
            return _txn_payload(f, _with_box_fields(hit))
    if f.get('text') and len(f['text']) > 200:
        # the deal's stored monthly total for this file is the tie target the
        # itemizer can prove against (v3.3.0)
        expected = db.gross_for_file(sid, f.get('id'), f.get('filename'))
        r = engine.itemize_transactions(f['text'], expected_gross=expected)
        # v3.5.0 contract: carbon-copy first. The table is served whenever the
        # rows carry their own evidence (proven tie/chain, box reconciliation,
        # printed balances, or section/column/balance-proof signs) — see
        # _servable. Verification rides along as one quiet `verified` flag,
        # never a gate. Only signless layouts still answer needs_pull.
        # v3.7.0 GUARD: when the printed box CONTRADICTS the guessed sums
        # (unproven, un-reconciled, totals off by more than max($2, 0.5%)),
        # the table must not be served as signed truth — it falls through to
        # honest mode below, box totals shown, and the wrong table is never
        # cached (the M&T off-by-$208 / Maine all-debits cases).
        box = _box_of(r)
        if _servable(r) and not _box_contradicts(r, box):
            payload = _with_box_fields(dict(status='ok', method='parsed',
                                            verified=_verified(r), **r))
            if sha:
                db.put_txn_read(key_det, sha, 'parsed', payload)
            return _txn_payload(f, payload)
        # v3.7.0 HONEST MODE: rows exist and the statement prints its own
        # summary box, but no row-sign proof (not proven, not box-reconciled,
        # signs mostly unknown OR contradicted by the box). Serve anyway — the
        # table is a carbon copy of what's printed, and the TOTALS come from
        # the box itself (deposits_total in; withdrawals_total + service
        # charges out), never from guessed signs. The UI renders unsigned
        # amounts + an amber banner.
        if (r.get('transactions')) and box is not None:
            payload = _with_box_fields(dict(status='ok', method='parsed',
                                            verified=False, **r))
            payload['box'] = box
            payload['sign_mode'] = 'unproven'
            s = dict(payload.get('summary') or {})
            if box.get('deposits_total') is not None:
                s['credit_total'] = box.get('deposits_total')
            if _box_debits_total(box) is not None:
                s['debit_total'] = _box_debits_total(box)
            s.setdefault('count', len(r.get('transactions') or []))
            payload['summary'] = s
            payload['note'] = ("Deposit/withdrawal totals are the statement's own "
                               "printed summary; individual row directions could "
                               "not be confirmed for this layout.")
            if sha:
                db.put_txn_read(key_det, sha, 'parsed', payload)
            return _txn_payload(f, payload)
    if sha:
        key_ai = f"{sha}:{ai_fallback.MODEL}:txn{ai_fallback.TXN_PROMPT_VERSION}"
        hit = db.get_txn_read(key_ai)
        if hit:
            payload = engine.rechain(dict(status='ok', method='auto_read',
                                          **{k: v for k, v in hit.items()
                                             if k not in ('status', 'method')}))
            payload['verified'] = _verified(payload)
            return _txn_payload(f, payload)
    reason = 'scan' if (f.get('ocr_used') or not f.get('text')) else 'unproven'
    return _txn_payload(f, dict(status='needs_pull', reason=reason))

@app.post("/submissions/<int:sid>/transactions/pull")
def transactions_pull(sid):
    """The ON-DEMAND deeper read for scans (per Paulie 2026-08-12: itemize only
    when a rep asks — most tables are never opened)."""
    guard = _deal_guard(sid)
    if guard:
        return guard
    body = request.get_json(force=True, silent=True) or {}
    f = db.file_for_submission(sid, body.get('sha'), body.get('filename'))
    if not f:
        return jsonify(error='not found'), 404
    sha = f['sha256']
    p = db.pdf_path(sha)
    if not p:
        return jsonify(error='original file not stored — re-upload this deal to enable the transaction view'), 409
    if not ai_fallback.available():
        return jsonify(error='reading assist not configured'), 503
    key_ai = f"{sha}:{ai_fallback.MODEL}:txn{ai_fallback.TXN_PROMPT_VERSION}"
    r = db.get_txn_read(key_ai)
    if r is None:
        r = ai_fallback.extract_transactions(p)
        if not r or not r.get('transactions'):
            return jsonify(error='could not read this statement — try again'), 502
        db.put_txn_read(key_ai, sha, 'auto_read', r)
    payload = engine.rechain(dict(status='ok', method='auto_read',
                   **{k: v for k, v in r.items() if k not in ('status', 'method')}))
    payload['verified'] = _verified(payload)
    # v3.3.0: reconstruct the daily ledger from the pulled rows so the deal gets
    # ADB / negative days even when the statement prints neither
    try:
        stats = engine.compute_ledger_stats(r.get('transactions'),
                                            beginning=r.get('beginning_balance'),
                                            ending=r.get('ending_balance'))
        if stats:
            payload['computed'] = stats
            # v3.5.0: persist the computed figures into the stored submission so
            # the Summary/Analysis show ADB for this scanned month from now on
            payload['persisted'] = bool(db.update_month_stats(
                sid, f.get('filename'), stats.get('adb'), stats.get('neg_days')))
    except Exception:
        pass
    return _txn_payload(f, payload)

# ---- recurring transactions (v3.5.0): the by-month table of ALL recurring
# debits, built from whatever tables already exist ($0 — no reader calls here),
# with the rep's own mca/not_mca marks attached. Paulie 2026-08-14: "Instead of
# assuming" — the engine groups, the rep decides. ----
@app.get("/submissions/<int:sid>/recurring")
def recurring(sid):
    guard = _deal_guard(sid)
    if guard:
        return guard
    sub = db.get_submission(sid)
    if not sub:
        return jsonify(error='not found'), 404
    groups, pks, tables, n_files = _recurring_groups(sid, sub)
    return jsonify(status='ok', groups=groups,
                   latest_period=(max(pks) if pks else None),
                   coverage=dict(files_with_tables=tables, files_total=n_files))

def _recurring_groups(sid, sub):
    """-> (groups, periods, files with a table, statement files). Shared by the
    /recurring route and the deal page (v3.9.0)."""
    months_by_file = {}
    for a in sub.get('accounts') or []:
        for m in a.get('months') or []:
            if m.get('file') and m.get('period_key'):
                months_by_file.setdefault(m['file'], m['period_key'])
    stmt_files = [f for f in db.submission_files(sid)
                  if str(f.get('kind') or '').startswith('statement')]
    file_tables, summary_rows = [], []
    for f in stmt_files:
        sha, rows = f.get('sha256'), None
        # (a) deterministic itemization — cached, else computed now for files
        # with text (and cached under det:VERSION when it meets the serving bar)
        if sha:
            hit = db.get_txn_read(f"{sha}:det:{DET_ITEMIZER_VERSION}")
            if hit and hit.get('transactions'):
                rows = hit['transactions']
        if rows is None:
            fr = db.file_for_submission(sid, sha, f.get('filename'))
            text = (fr or {}).get('text')
            if text and len(text) > 200:
                try:
                    expected = db.gross_for_file(sid, fr.get('id'), fr.get('filename'))
                    r = engine.itemize_transactions(text, expected_gross=expected)
                    if r['transactions']:
                        rows = r['transactions']
                        # v3.7.0: same box-contradiction guard as /transactions.
                        # /recurring runs FIRST after every analyze (the UI
                        # prefetches it), so an unguarded write here poisoned the
                        # det cache before the rep ever opened the table — the
                        # M&T wrong-totals payload came from THIS line, not the
                        # transactions route (caught in the post-fix click-test).
                        if sha and _servable(r) and not _box_contradicts(r, _box_of(r)):
                            db.put_txn_read(f"{sha}:det:{DET_ITEMIZER_VERSION}", sha, 'parsed',
                                            dict(status='ok', method='parsed',
                                                 verified=_verified(r), **r))
                except Exception:
                    rows = None
        # (b) cached reader itemization — CURRENT txn version key only
        if rows is None and sha:
            hit = db.get_txn_read(f"{sha}:{ai_fallback.MODEL}:txn{ai_fallback.TXN_PROMPT_VERSION}")
            if hit and hit.get('transactions'):
                rows = hit['transactions']
        if rows:
            file_tables.append((f['filename'], rows))
            continue
        # (c) no table at all: the stored reader month-summary's recurring pulls
        if sha:
            ai = db.get_ai_read(f"{sha}:{ai_fallback.MODEL}:{ai_fallback.PROMPT_VERSION}")
            for rw in ((ai or {}).get('recurring_withdrawals') or []):
                summary_rows.append((f['filename'], rw))
    groups = engine.recurring_groups(file_tables, months_by_file,
                                     learned_rules=db.get_rules_keys(),
                                     summary_rows=summary_rows)
    marks = db.get_recurring_marks(sid)
    # v3.7.0: every group carries the rep's mark (mca|not_mca|dismiss|null).
    # Dismissed groups are STILL returned, flagged dismissed:true, so the UI
    # can show the restore list. The engine's '__checks__' meta entry (the
    # "N checks this period" note, when the engine emits one) passes through
    # untouched — it is a note, not a group.
    for g in groups:
        if not isinstance(g, dict) or g.get('key') == '__checks__':
            continue
        g['mark'] = marks.get(g.get('key'))
        if g['mark'] == 'dismiss':
            g['dismissed'] = True
    pks = [pk for pk in months_by_file.values() if pk]
    return groups, pks, len(file_tables), len(stmt_files)

# ---- the deal page (v3.9.0): one sheet per deal, drawn as is by the UI ----
def _page_for(sid):
    sub = db.get_submission(sid)
    if not sub:
        return None
    sub['submission_id'] = sid
    try:
        groups = _recurring_groups(sid, sub)[0]
    except Exception:
        logging.exception("[page] recurring groups failed sid=%s", sid)
        groups = None
    prefs = sub.get('ui_prefs') or {}
    page = dealpage.build(sub, groups, LENDERS, prefs.get('answers') or {},
                          db.get_recurring_marks(sid), engine.ENGINE_VERSION)
    page['text'] = dealpage.as_text(page)
    return page

@app.get("/submissions/<int:sid>/page")
def deal_page(sid):
    guard = _deal_guard(sid)
    if guard:
        return guard
    page = _page_for(sid)
    return jsonify(page) if page else (jsonify(error='not found'), 404)

@app.post("/submissions/<int:sid>/answer")
def deal_answer(sid):
    """{key, value} -> the refreshed page. value null takes an answer back;
    {clear:true} takes them all back."""
    guard = _deal_guard(sid)
    if guard:
        return guard
    body = request.get_json(force=True, silent=True) or {}
    if not isinstance(body, dict):
        return jsonify(error='send a JSON object'), 400
    cur = db.get_edits(sid)
    if cur is None:
        return jsonify(error='not found'), 404
    prefs = dict(cur.get('ui_prefs') or {})
    answers = dict(prefs.get('answers') or {})
    if body.get('clear') is True:
        for k in answers:
            if k.startswith('pull:'):
                for rk in k[5:].split('|'):
                    db.set_recurring_mark(sid, rk, None)
        answers = {}
    else:
        key, value = str(body.get('key') or '').strip()[:400], body.get('value')
        if not key or not (value is None or isinstance(value, (str, int, float))):
            return jsonify(error='send {"key": "...", "value": "..."|null}'), 400
        value = value[:120] if isinstance(value, str) else value
        if key.startswith('pull:'):
            mark = {'advance': 'mca', 'no': 'not_mca'}.get(value)
            for rk in key[5:].split('|'):
                db.set_recurring_mark(sid, rk, mark)
        if value is None:
            answers.pop(key, None)
        else:
            answers[key] = value
        if len(answers) > 200:
            return jsonify(error='too many answers on one deal'), 400
    prefs['answers'] = answers
    if not db.set_edits(sid, ui_prefs=prefs):
        return jsonify(error='save failed'), 500
    return jsonify(_page_for(sid))

_MARKS = ('mca', 'not_mca', 'dismiss')   # v3.7.0: 'dismiss' = rep waved the group off

@app.post("/submissions/<int:sid>/recurring/mark")
def recurring_mark(sid):
    """Contract (the UI codes against exactly this):
    accepts {key, mark:'mca'|'not_mca'|'dismiss'|null} -> {ok:true};
    404 unknown submission; 400 bad mark or missing key.
    mark null clears any prior mark (that's how a dismissed group is restored)."""
    guard = _deal_guard(sid)
    if guard:
        return guard
    body = request.get_json(force=True, silent=True) or {}
    key = str(body.get('key') or '').strip()
    mark = body.get('mark')
    if not key or (mark is not None and mark not in _MARKS):
        return jsonify(error="send {\"key\": \"<group key>\", \"mark\": \"mca\"|\"not_mca\"|\"dismiss\"|null}"), 400
    if not db.set_recurring_mark(sid, key, mark):
        return jsonify(error='not found'), 404
    return {"ok": True}

# ---- rep edits (v3.7.0): instant-save fields on a stored deal. `position` is
# the free-text position note on the Summary card; `ui_prefs` is a small JSON
# object of per-deal UI state (e.g. {"excl_funder": true} for the
# funder-deposit toggle). Auth rides the global before_request like every
# other data route. ----
@app.post("/submissions/<int:sid>/edits")
def submission_edits(sid):
    """Contract (the UI codes against exactly this):
    accepts {position?: str|null, ui_prefs?: object|null}
    -> {ok:true, position, ui_prefs} (the stored values after the write);
    404 unknown submission; 400 when neither field is present, position isn't
    a string, ui_prefs isn't an object, or ui_prefs encodes past 4KB; 500 when
    the write itself fails. Unknown keys are ignored. position stored capped
    at 300 chars."""
    guard = _deal_guard(sid)
    if guard:
        return guard
    try:
        body = request.get_json(force=True, silent=True) or {}
    except Exception:                    # pathological bodies (deep nesting etc.)
        return jsonify(error='unreadable request body'), 400
    if not isinstance(body, dict):
        return jsonify(error='send a JSON object'), 400
    kwargs = {}
    if 'position' in body:
        v = body.get('position')
        if v is not None and not isinstance(v, str):
            return jsonify(error='position must be a string'), 400
        kwargs['position'] = None if v is None else v[:300]
    if 'ui_prefs' in body:
        up = body.get('ui_prefs')
        if up is not None and not isinstance(up, dict):
            return jsonify(error='ui_prefs must be an object'), 400
        if up is not None:
            try:
                if len(json.dumps(up, default=str)) > 4096:
                    return jsonify(error='ui_prefs too large (4KB max)'), 400
            except Exception:
                return jsonify(error='ui_prefs must be an object'), 400
        kwargs['ui_prefs'] = up
    if not kwargs:
        return jsonify(error="send {\"position\": \"...\"|null} and/or {\"ui_prefs\": {...}}"), 400
    before = db.get_edits(sid)
    if before is None:
        return jsonify(error='not found'), 404
    if not db.set_edits(sid, **kwargs):
        logging.error("[edits] write failed sid=%s fields=%s", sid, sorted(kwargs))
        return jsonify(error='save failed'), 500
    # audit trail, same spirit as corrections/feedback: a position change is a
    # field-level edit and lands in the corrections log (best-effort — an audit
    # hiccup must never fail the save). ui_prefs churn (toggles) stays out of
    # the activity feed and is just logged.
    try:
        if 'position' in kwargs and kwargs['position'] != before.get('position'):
            db.add_correction(sid, [dict(field_path='position',
                                         old_value=before.get('position'),
                                         new_value=kwargs['position'])], who='ui')
    except Exception:
        logging.exception("[edits] audit failed sid=%s", sid)
    logging.info("[edits] sid=%s fields=%s", sid, sorted(kwargs))
    cur = db.get_edits(sid) or {}
    return {"ok": True, "position": cur.get('position'), "ui_prefs": cur.get('ui_prefs')}

@app.get("/submissions/<int:sid>/onepager.pdf")
def onepager_pdf(sid):
    """Branded one-page underwriter PDF for a stored submission."""
    guard = _deal_guard(sid)
    if guard:
        return guard
    r = db.get_submission(sid)
    if not r:
        return jsonify(error='not found'), 404
    import io as _io
    import onepager
    r['submission_id'] = sid
    # v3.7.1: the PDF is built from the deal as the SCREEN shows it — a month the
    # engine can't stand behind prints '—' here too, and an unbacked deal never
    # gets a headline average (onepager.py is not this agent's file to edit, so
    # the suppression happens in the payload handed to it)
    pdf = onepager.build(_honest_for_print(r))
    return send_file(_io.BytesIO(pdf), mimetype='application/pdf', as_attachment=True,
                     download_name=f"deal_{sid}_onepager.pdf")

@app.get("/stats")
def stats():
    return jsonify(db.learning_stats())

@app.post("/replay")
def replay():
    body = request.get_json(force=True, silent=True) or {}
    return jsonify(db.replay(sid=body.get('submission_id'), limit=int(body.get('limit', 200))))

@app.get("/lenders")
def lenders():
    return jsonify([dict(lender=x['lender'], products=len(x['products']),
                         prohibited_states=x.get('prohibited_states'),
                         position_tag=x.get('position_tag'),
                         prohibited_industries=len(x.get('prohibited_industries') or []))
                    for x in LENDERS])

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
