"""
Submission store + TRAINING FLYWHEEL.

Every document that moves through the app is captured in a form that lets a FUTURE
parser version be re-run against it (`replay`), so accuracy compounds instead of
being lost. That is the difference between a log and a flywheel.

What is stored
  submissions   one row per deal analyzed (engine version, headline numbers, status)
  files         every uploaded file: sha256, page count, OCR flag, and the REDACTED
                extracted text  <- the raw material that makes replay possible
  statements    one row per parsed account-month, fully queryable (bank, recon method,
                delta, revenue) so you can ask "show me every generic-bank statement
                that failed to reconcile" - the query that finds the next parser to write
  corrections   structured, field-level underwriter feedback (never overwritten)
  learned_rules rep-taught facts (v3.4.0: funder confirm/block) applied LIVE on the
                very next analyze - training that changes behavior with no rebuild
  bank_stats    per-bank rollup used to prioritize which bank template to build next

PII: SSNs and full account numbers are redacted from stored text (last 4 preserved).
"""
import os, sys, json, sqlite3, datetime, re, hashlib, shutil

DB_PATH = os.environ.get("DEALMATCHER_DB", "/tmp/dealmatcher.db")

# Originals live next to the DB (or wherever DEALMATCHER_PDF_DIR points) so the
# transaction view can show the statement beside its rows — retention approved
# by Paulie 2026-08-12. Files are keyed by content hash: same bytes, one copy.
PDF_DIR = os.environ.get('DEALMATCHER_PDF_DIR') or os.path.join(os.path.dirname(DB_PATH) or '.', 'pdfs')

SCHEMA = """
CREATE TABLE IF NOT EXISTS submissions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at TEXT NOT NULL,
  engine_version TEXT,
  matcher_run INTEGER DEFAULT 0,
  business TEXT, ein_hash TEXT, state TEXT, industry TEXT,
  fico INTEGER, tib_months INTEGER,
  avg_true_revenue REAL,
  statement_count INTEGER,
  banks TEXT,
  reconciliation_status TEXT,
  qualifies_count INTEGER,
  result_json TEXT
);
CREATE TABLE IF NOT EXISTS files(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL,
  filename TEXT, sha256 TEXT, bytes INTEGER,
  kind TEXT,                    -- application | statement | unreadable
  bank_detected TEXT,
  ocr_used INTEGER DEFAULT 0,
  extracted_text TEXT,          -- REDACTED; enables replay against future parsers
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS statements(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL,
  file_id INTEGER,
  filename TEXT, bank TEXT, account_key TEXT, last4 TEXT,
  period_label TEXT, period_key INTEGER, is_partial INTEGER,
  gross REAL, true_revenue REAL, transfers REAL, returned REAL,
  adb REAL, ending REAL, neg_days INTEGER, nsf INTEGER, deposits INTEGER,
  recon_ok INTEGER, recon_method TEXT, recon_delta REAL, recon_note TEXT,
  engine_version TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS corrections(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL,
  statement_id INTEGER,
  field_path TEXT NOT NULL,
  old_value TEXT, new_value TEXT,
  corrected_by TEXT, note TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS feedback(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  submission_id INTEGER NOT NULL,
  verdict TEXT NOT NULL,        -- ok | bad | dismiss  (was the extraction right?)
  scope TEXT,                   -- optional: which part the verdict is about
  sha256 TEXT,                  -- optional: the specific file judged
  note TEXT,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS learned_rules(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,           -- funder_confirm (IS an advance company) | funder_block (is NOT)
  key TEXT NOT NULL,            -- lowercase normalized name
  note TEXT,
  created_by TEXT,
  created_at TEXT,
  UNIQUE(kind,key)
);
CREATE TABLE IF NOT EXISTS ai_reads(
  cache_key TEXT PRIMARY KEY,   -- sha256(file) : model : prompt_version
  sha256 TEXT, model TEXT,
  result_json TEXT NOT NULL,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS txn_reads(
  cache_key TEXT PRIMARY KEY,   -- sha256(file) : method-or-model : version
  sha256 TEXT, method TEXT,     -- parsed (deterministic) | auto_read (reader)
  result_json TEXT NOT NULL,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS recurring_marks(
  id INTEGER PRIMARY KEY,
  submission_id INTEGER NOT NULL,
  name_key TEXT NOT NULL,       -- engine._recurring_key of the group
  mark TEXT,                    -- 'mca' | 'not_mca' (the rep's call, v3.5.0)
                                -- | 'dismiss' (waved off the card, v3.7.0)
  created_at TEXT,
  UNIQUE(submission_id, name_key)
);
CREATE TABLE IF NOT EXISTS users(
  email TEXT PRIMARY KEY,       -- lowercase; recorded at Microsoft sign-in (v3.8.1)
  name TEXT,                    -- the account's display name, refreshed each sign-in
  last_seen TEXT
);
CREATE INDEX IF NOT EXISTS ix_sub_created ON submissions(created_at);
CREATE INDEX IF NOT EXISTS ix_stmt_sub    ON statements(submission_id);
CREATE INDEX IF NOT EXISTS ix_stmt_bank   ON statements(bank, recon_ok);
CREATE INDEX IF NOT EXISTS ix_files_sub   ON files(submission_id);
CREATE INDEX IF NOT EXISTS ix_files_hash  ON files(sha256);
CREATE INDEX IF NOT EXISTS ix_corr_sub    ON corrections(submission_id);
CREATE INDEX IF NOT EXISTS ix_fb_sub      ON feedback(submission_id);
"""

# --------------------------------- PII redaction ---------------------------------
SSN_RE = re.compile(r'\b(\d{3})[-\s](\d{2})[-\s](\d{4})\b')

def redact(text):
    """Strip SSNs from stored text.

    Account numbers are deliberately NOT masked: parsing keys off them, and masking
    them changes how a replayed parser segments the document (verified — it split one
    account into two). The store therefore holds account numbers and must be treated
    as sensitive: keep the DB on an access-controlled, encrypted volume and set
    API_TOKEN so /submissions is not world-readable.
    """
    if not text:
        return text
    return SSN_RE.sub(lambda m: f'XXX-XX-{m.group(3)}', text)

def _hash(v):
    return hashlib.sha256(str(v).encode()).hexdigest()[:32] if v else None

def _conn():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.execute("PRAGMA journal_mode=WAL")      # concurrent workers on one disk
    c.execute("PRAGMA busy_timeout=30000")
    c.executescript(SCHEMA)
    # v3.6.0: the Home dashboard's archive flag. Added via guarded ALTER so an
    # existing production DB upgrades in place with zero migration risk — the
    # statement fails ("duplicate column name") on every run after the first
    # and the error is deliberately swallowed.
    try:
        c.execute("ALTER TABLE submissions ADD COLUMN archived INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    # v3.7.0: rep edits on a stored deal — position (free text shown on the
    # Summary card) and ui_prefs (per-deal UI state, JSON string, e.g. the
    # "show revenue without funder deposits" toggle). Same guarded-ALTER
    # pattern: fails harmlessly on every run after the first.
    for _stmt in ("ALTER TABLE submissions ADD COLUMN position TEXT",
                  "ALTER TABLE submissions ADD COLUMN ui_prefs TEXT"):
        try:
            c.execute(_stmt)
        except sqlite3.OperationalError:
            pass
    # v3.8.0: per-deal ownership for Microsoft sign-in. owner_email is the
    # signed-in rep's email (lowercase), the literal 'team' for deals analyzed
    # by an access-code session, or NULL on legacy deals from before this
    # release. Legacy NULL rows are visible to admins and code sessions until
    # an admin assigns them. Same guarded-ALTER pattern as above.
    for _stmt in ("ALTER TABLE submissions ADD COLUMN owner_email TEXT",
                  "ALTER TABLE submissions ADD COLUMN owner_name TEXT"):
        try:
            c.execute(_stmt)
        except sqlite3.OperationalError:
            pass
    return c

# ------------------------- ownership scoping (v3.8.0) -------------------------
# One rule, used by every read below: scope=None means no restriction (admin,
# and every pre-3.8 caller — tests, scripts — unchanged); scope='team' means
# the shared access-code bucket PLUS legacy unowned deals; any other string is
# a rep's email and restricts to exactly that rep's deals.
def _scope_clause(scope, col='owner_email'):
    """-> (sql_fragment_starting_with_AND, params_tuple)"""
    if scope is None:
        return "", ()
    if scope == 'team':
        return f" AND (COALESCE({col},'team')='team')", ()
    return f" AND {col}=?", (str(scope).strip().lower(),)

def owner_of(sid):
    """{'email','name'} for one submission (either may be None), or None when
    the submission doesn't exist. Never raises."""
    c = _conn()
    try:
        r = c.execute("SELECT owner_email, owner_name FROM submissions WHERE id=?",
                      (sid,)).fetchone()
        return dict(email=r[0], name=r[1]) if r else None
    except Exception:
        return None
    finally:
        c.close()

def set_owner(sid, email, name=None):
    """Assign (or clear, with email=None) a deal's owner. Admin-only at the
    app layer. Returns False when the submission doesn't exist. Never raises."""
    c = _conn()
    try:
        if not c.execute("SELECT 1 FROM submissions WHERE id=?", (sid,)).fetchone():
            return False
        em = (str(email).strip().lower() or None) if email is not None else None
        nm = (str(name).strip() or None) if name is not None else None
        c.execute("UPDATE submissions SET owner_email=?, owner_name=? WHERE id=?",
                  (em, nm, sid))
        c.commit()
        return True
    except Exception:
        return False
    finally:
        c.close()

def visible_to(sid, scope):
    """True when the deal exists and this viewer's scope may see it."""
    ow = owner_of(sid)
    if ow is None:
        return False
    if scope is None:
        return True
    if scope == 'team':
        return (ow['email'] or 'team') == 'team'
    return (ow['email'] or '') == str(scope).strip().lower()

# ------------------------- the rep directory (v3.8.1) -------------------------
# One source of truth for how a rep's name is shown, everywhere. Microsoft
# sign-in records email + display name here; every read below resolves the
# shown name from THIS table by email, so "Reuben" is "Reuben" whether he ran
# the deal himself or Paul assigned it by typing his address. A rep who has
# never signed in falls back to a cleaned-up first name from the email.
def upsert_user(email, name=None):
    """Record (or refresh) a signed-in rep. Called from the Microsoft
    callback on every sign-in, so names track the account. Never raises."""
    em = str(email or '').strip().lower()
    if not em or '@' not in em:
        return False
    nm = (str(name).strip() or None) if name else None
    c = _conn()
    try:
        c.execute("""INSERT INTO users(email,name,last_seen) VALUES(?,?,?)
                     ON CONFLICT(email) DO UPDATE SET
                       name=COALESCE(excluded.name, users.name),
                       last_seen=excluded.last_seen""",
                  (em, nm, datetime.datetime.now(datetime.timezone.utc).isoformat()))
        c.commit()
        return True
    except Exception:
        return False
    finally:
        c.close()

def get_users():
    """[{email, name, first, last_seen}] — everyone who has ever signed in."""
    c = _conn()
    try:
        return [dict(email=r[0], name=r[1], first=first_name(r[0], r[1]), last_seen=r[2])
                for r in c.execute("SELECT email,name,last_seen FROM users ORDER BY email")]
    except Exception:
        return []
    finally:
        c.close()

def first_name(email, name=None):
    """The first name shown in tables. Directory/display name wins; otherwise
    a cleaned-up guess from the email's local part ('reuben.k@…' -> 'Reuben')."""
    nm = str(name or '').strip()
    if nm and '@' not in nm:
        return nm.split()[0][:1].upper() + nm.split()[0][1:]
    em = str(email or '').strip()
    if em == 'team':
        return 'Team'
    local = em.split('@')[0]
    tok = re.split(r'[._\-+0-9]+', local)
    tok = next((t for t in tok if t), local)
    return (tok[:1].upper() + tok[1:]) if tok else (em or '—')

def _name_map(c=None):
    """{email: display_name} from the directory. Best-effort."""
    own = c is None
    if own:
        c = _conn()
    try:
        return {r[0]: r[1] for r in c.execute("SELECT email,name FROM users") if r[1]}
    except Exception:
        return {}
    finally:
        if own:
            c.close()

def _resolve_owner(row, names):
    """Attach resolved owner_name/owner_first to a dict carrying owner_email.
    The directory outranks whatever name happened to be stored on the row —
    that is the whole fix for 'Reuben Kravchuk' vs 'reuben@…'."""
    em = row.get('owner_email')
    if em is None:
        row['owner_first'] = None
        return row
    nm = names.get(em) or row.get('owner_name')
    row['owner_name'] = ('Team' if em == 'team' else (nm or None))
    row['owner_first'] = first_name(em, nm)
    return row

# ------------------------------ AI read cache ------------------------------
# Determinism for API reads: a model read is an interpretation and can vary run to
# run, so the FIRST read of a file is stored and every later upload of the same
# bytes returns the stored answer — same file in, same numbers out, forever.
# (Re-running a deal three times must never produce three different totals.)
def get_ai_read(cache_key):
    c = _conn()
    try:
        r = c.execute("SELECT result_json FROM ai_reads WHERE cache_key=?", (cache_key,)).fetchone()
        return json.loads(r[0]) if r else None
    except Exception:
        return None
    finally:
        c.close()

def put_ai_read(cache_key, sha256, model, result):
    c = _conn()
    try:
        c.execute("""INSERT OR REPLACE INTO ai_reads(cache_key,sha256,model,result_json,created_at)
                     VALUES(?,?,?,?,?)""",
                  (cache_key, sha256, model, json.dumps(result, default=str),
                   datetime.datetime.now(datetime.timezone.utc).isoformat()))
        c.commit()
    except Exception:
        pass                                   # cache is best-effort, never load-bearing
    finally:
        c.close()

# ------------------------------ PDF store (v3.2.0) ------------------------------
def save_pdf(sha256, src_path):
    """Copy an uploaded original into the store. Best-effort: a failed copy must
    never fail the analyze that triggered it (the table just says needs re-upload)."""
    try:
        if not sha256 or not src_path:
            return False
        os.makedirs(PDF_DIR, exist_ok=True)
        dst = os.path.join(PDF_DIR, f"{sha256}.pdf")
        if not os.path.exists(dst):
            shutil.copyfile(src_path, dst)
        return True
    except Exception:
        return False

def pdf_path(sha256):
    """Path to the stored original, or None if we don't hold it."""
    if not sha256:
        return None
    p = os.path.join(PDF_DIR, f"{sha256}.pdf")
    return p if os.path.isfile(p) else None

# ------------------------------ txn read cache ------------------------------
# Same determinism contract as ai_reads: one itemization per unique file, ever —
# opening the same statement twice must show the same rows.
def get_txn_read(cache_key):
    c = _conn()
    try:
        r = c.execute("SELECT result_json FROM txn_reads WHERE cache_key=?", (cache_key,)).fetchone()
        return json.loads(r[0]) if r else None
    except Exception:
        return None
    finally:
        c.close()

def put_txn_read(cache_key, sha256, method, result):
    c = _conn()
    try:
        c.execute("""INSERT OR REPLACE INTO txn_reads(cache_key,sha256,method,result_json,created_at)
                     VALUES(?,?,?,?,?)""",
                  (cache_key, sha256, method, json.dumps(result, default=str),
                   datetime.datetime.now(datetime.timezone.utc).isoformat()))
        c.commit()
    except Exception:
        pass                                   # cache is best-effort, never load-bearing
    finally:
        c.close()

# ------------------------------ text cache ------------------------------
def get_text_by_hash(sha256):
    """Stored extracted text for a previously-processed IDENTICAL file — the OCR/
    text cache. The flywheel already stores every file's (redacted) text for
    replay; this lets analyze() skip extraction entirely on any file it has seen
    before, under any submission, by any rep. Returns (text, ocr_used) or None."""
    if not sha256:
        return None
    c = _conn()
    try:
        r = c.execute("""SELECT extracted_text, ocr_used FROM files
                         WHERE sha256=? AND extracted_text IS NOT NULL
                           AND LENGTH(extracted_text) > 200
                         ORDER BY id DESC LIMIT 1""", (sha256,)).fetchone()
        return (r[0], bool(r[1])) if r else None
    except Exception:
        return None
    finally:
        c.close()

# --------------------------------- write path ---------------------------------
def save_submission(result, file_records=None, match_result=None,
                    owner_email=None, owner_name=None):
    """file_records: [{filename, sha256, bytes, kind, bank, ocr, text}]

    v3.8.0: owner_email/owner_name stamp who analyzed the deal — a signed-in
    rep's email, or 'team' for access-code sessions. Omitted (None) keeps the
    pre-3.8 behavior for every existing caller."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    app = result.get('application') or {}
    c = _conn()
    try:
        cur = c.execute(
            """INSERT INTO submissions(created_at,engine_version,matcher_run,business,ein_hash,state,
               industry,fico,tib_months,avg_true_revenue,statement_count,banks,
               reconciliation_status,qualifies_count,result_json,owner_email,owner_name)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (now, result.get('engine_version'), 1 if match_result else 0,
             app.get('business'), _hash(app.get('ein')), app.get('state'), app.get('industry'),
             app.get('fico'), app.get('tib_months'), result.get('avg_true_revenue'),
             result.get('statement_count'), ",".join(result.get('banks') or []),
             result.get('reconciliation_status'),
             (match_result or {}).get('counts', {}).get('qualifies'),
             json.dumps(result, default=str),
             (str(owner_email).strip().lower() or None) if owner_email else None,
             (str(owner_name).strip() or None) if owner_name else None))
        sid = cur.lastrowid

        file_ids = {}
        for f in (file_records or []):
            fc = c.execute(
                """INSERT INTO files(submission_id,filename,sha256,bytes,kind,bank_detected,
                   ocr_used,extracted_text,created_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                (sid, f.get('filename'), f.get('sha256'), f.get('bytes'), f.get('kind'),
                 f.get('bank'), 1 if f.get('ocr') else 0, redact(f.get('text')), now))
            file_ids[f.get('filename')] = fc.lastrowid

        for acct in result.get('accounts', []):
            for m in acct.get('months', []):
                c.execute(
                    """INSERT INTO statements(submission_id,file_id,filename,bank,account_key,last4,
                       period_label,period_key,is_partial,gross,true_revenue,transfers,returned,
                       adb,ending,neg_days,nsf,deposits,recon_ok,recon_method,recon_delta,recon_note,
                       engine_version,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (sid, file_ids.get(m.get('file')), m.get('file'), m.get('bank'),
                     m.get('account_key'), m.get('last4'), m.get('month'), m.get('period_key'),
                     1 if m.get('partial') else 0, m.get('gross'), m.get('true'),
                     m.get('transfers'), m.get('returned'), m.get('adb'), m.get('ending'),
                     m.get('neg_days'), m.get('nsf'), m.get('deposits'),
                     1 if m.get('recon') else 0, m.get('recon_method'), m.get('recon_delta'),
                     m.get('recon_note'), result.get('engine_version'), now))
        c.commit()
        return sid
    finally:
        c.close()

def find_same_files(shas, owner_email=None):
    """v3.9.0: the newest deal of this owner made of exactly these files (by
    content, in any order), or None. A deal with one file more or less is a
    different upload and never matches. Never raises."""
    want = {x for x in (shas or []) if x}
    if not want or len(want) != len([x for x in (shas or [])]):
        return None                              # an unhashable file: never guess
    c = _conn()
    try:
        owner = (str(owner_email).strip().lower() or None) if owner_email else None
        for (sid,) in c.execute(
                """SELECT DISTINCT f.submission_id FROM files f JOIN submissions s
                   ON s.id=f.submission_id WHERE f.sha256=? AND s.owner_email IS ?
                   ORDER BY f.submission_id DESC""", (next(iter(want)), owner)).fetchall():
            have = {r[0] for r in c.execute(
                "SELECT sha256 FROM files WHERE submission_id=? AND kind!='duplicate'", (sid,))}
            if have == want:
                return sid
        return None
    except Exception:
        return None
    finally:
        c.close()

# ------------------- add statements to a stored deal (v3.8.1) -------------------
def update_submission_result(sid, result, file_records=None, match_result=None):
    """Replace a stored deal's READ in place — same deal number, same owner.

    Used when late statements arrive (a flagged transfer account, a missing
    month) and the whole deal is re-read over old + new files. Everything the
    ENGINE derives is replaced: the summary columns, result_json, and the
    per-month statements rows. Everything HUMAN is preserved untouched:
    created_at, owner, archived, position, ui_prefs, and the corrections /
    feedback / recurring_marks tables (corrections re-fold on every read, so
    rep edits survive the re-read automatically). File rows are appended for
    files this deal has not seen before (by content hash) — the training
    store keeps every original text. Returns True, or False when the
    submission doesn't exist. Never raises into the request path."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    app = result.get('application') or {}
    c = _conn()
    try:
        if not c.execute("SELECT 1 FROM submissions WHERE id=?", (sid,)).fetchone():
            return False
        c.execute(
            """UPDATE submissions SET engine_version=?, matcher_run=?, business=?, ein_hash=?,
                      state=?, industry=?, fico=?, tib_months=?, avg_true_revenue=?,
                      statement_count=?, banks=?, reconciliation_status=?, qualifies_count=?,
                      result_json=? WHERE id=?""",
            (result.get('engine_version'), 1 if match_result else 0,
             app.get('business'), _hash(app.get('ein')), app.get('state'), app.get('industry'),
             app.get('fico'), app.get('tib_months'), result.get('avg_true_revenue'),
             result.get('statement_count'), ",".join(result.get('banks') or []),
             result.get('reconciliation_status'),
             (match_result or {}).get('counts', {}).get('qualifies'),
             json.dumps(result, default=str), sid))
        # append only files this deal hasn't stored yet (same-bytes re-reads skip)
        seen = {r[0] for r in c.execute(
            "SELECT sha256 FROM files WHERE submission_id=? AND sha256 IS NOT NULL", (sid,))}
        file_ids = {r[1]: r[0] for r in c.execute(
            "SELECT id, filename FROM files WHERE submission_id=?", (sid,))}
        for f in (file_records or []):
            if f.get('sha256') and f['sha256'] in seen:
                continue
            fc = c.execute(
                """INSERT INTO files(submission_id,filename,sha256,bytes,kind,bank_detected,
                   ocr_used,extracted_text,created_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                (sid, f.get('filename'), f.get('sha256'), f.get('bytes'), f.get('kind'),
                 f.get('bank'), 1 if f.get('ocr') else 0, redact(f.get('text')), now))
            file_ids[f.get('filename')] = fc.lastrowid
        # the per-month rows are derived data — rebuild them from the new read
        c.execute("DELETE FROM statements WHERE submission_id=?", (sid,))
        for acct in result.get('accounts', []):
            for m in acct.get('months', []):
                c.execute(
                    """INSERT INTO statements(submission_id,file_id,filename,bank,account_key,last4,
                       period_label,period_key,is_partial,gross,true_revenue,transfers,returned,
                       adb,ending,neg_days,nsf,deposits,recon_ok,recon_method,recon_delta,recon_note,
                       engine_version,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (sid, file_ids.get(m.get('file')), m.get('file'), m.get('bank'),
                     m.get('account_key'), m.get('last4'), m.get('month'), m.get('period_key'),
                     1 if m.get('partial') else 0, m.get('gross'), m.get('true'),
                     m.get('transfers'), m.get('returned'), m.get('adb'), m.get('ending'),
                     m.get('neg_days'), m.get('nsf'), m.get('deposits'),
                     1 if m.get('recon') else 0, m.get('recon_method'), m.get('recon_delta'),
                     m.get('recon_note'), result.get('engine_version'), now))
        c.commit()
        return True
    except Exception:
        return False
    finally:
        c.close()

def stored_files_for_deal(sid):
    """[{filename, sha256, kind}] for every stored file of one deal — what the
    add-statements re-read has to bring along. Never raises."""
    c = _conn()
    try:
        return [dict(filename=r[0], sha256=r[1], kind=r[2])
                for r in c.execute("""SELECT filename, sha256, kind FROM files
                                      WHERE submission_id=? ORDER BY id""", (sid,))]
    except Exception:
        return []
    finally:
        c.close()

def add_correction(sid, corrections, who=None):
    """corrections: [{field_path, old_value, new_value, statement_id?, note?}] — append-only."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    if isinstance(corrections, dict):
        corrections = [corrections]
    c = _conn()
    try:
        exists = c.execute("SELECT 1 FROM submissions WHERE id=?", (sid,)).fetchone()
        if not exists:
            return 0
        n = 0
        for f in corrections:
            c.execute("""INSERT INTO corrections(submission_id,statement_id,field_path,old_value,
                         new_value,corrected_by,note,created_at) VALUES(?,?,?,?,?,?,?,?)""",
                      (sid, f.get('statement_id'), f.get('field_path'),
                       json.dumps(f.get('old_value'), default=str),
                       json.dumps(f.get('new_value'), default=str),
                       who or f.get('corrected_by'), f.get('note'), now))
            n += 1
            # v3.7.8 — a corrected application field must persist EVERYWHERE
            # the deal shows, immediately: the Vault list, Home rows and the
            # stats read the submissions COLUMNS, which save_submission wrote
            # once and nothing ever updated. Paulie: "When I manually edit the
            # business name it does not persist once I navigate away."
            _colmap = {'application.business': 'business', 'business': 'business',
                       'application.state': 'state', 'application.industry': 'industry',
                       'application.fico': 'fico'}
            col = _colmap.get(str(f.get('field_path') or ''))
            if col:
                try:
                    v = f.get('new_value')
                    if col == 'fico' and v is not None:
                        v = int(v)
                    c.execute(f"UPDATE submissions SET {col}=? WHERE id=?", (v, sid))
                except Exception:
                    pass
        c.commit()
        return n
    finally:
        c.close()

def add_feedback(sid, verdict, scope=None, sha256=None, note=None):
    """Rep verdict on an extraction — the training signal Paulie asked for
    ("the training and stored data aspect is being neglected", 2026-08-12).
    Append-only history like corrections; latest-wins is deliberately NOT
    enforced. v3.4.0: 'dismiss' is a valid verdict (rep waved an alert away —
    that's signal too). Scope/sha/note are stored as-is (scope is free text,
    e.g. 'alert:possible_funder:vcg'). Returns False when the submission
    doesn't exist."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    v = str(verdict or '').strip().lower()
    if v not in ('ok', 'bad', 'dismiss'):
        v = 'ok'                                   # junk verdicts coerce to ok (unchanged)
    c = _conn()
    try:
        if not c.execute("SELECT 1 FROM submissions WHERE id=?", (sid,)).fetchone():
            return False
        c.execute("""INSERT INTO feedback(submission_id,verdict,scope,sha256,note,created_at)
                     VALUES(?,?,?,?,?,?)""", (sid, v, scope, sha256, note, now))
        c.commit()
        return True
    finally:
        c.close()

def get_feedback(sid):
    """All feedback rows for a submission, newest first."""
    c = _conn()
    try:
        rows = c.execute("""SELECT verdict,scope,sha256,note,created_at FROM feedback
                            WHERE submission_id=? ORDER BY id DESC""", (sid,)).fetchall()
        return [dict(zip(['verdict', 'scope', 'sha256', 'note', 'created_at'], r)) for r in rows]
    except Exception:
        return []
    finally:
        c.close()

# ------------------------- learned rules (v3.4.0) -------------------------
# The no-rebuild training store: a rep's one-click teaching ("this IS a funder",
# "this is NOT a funder") lands here and changes the very next analyze — no code
# deploy, no rebuild. Rules are keyed by lowercase normalized name.
_RULE_KINDS = ('funder_confirm', 'funder_block')

def add_rule(kind, key, note=None, who=None):
    """INSERT OR REPLACE a learned rule. Returns False on invalid kind or
    empty key (never raises into the request path)."""
    k = str(kind or '').strip().lower()
    key = re.sub(r'\s+', ' ', str(key or '').strip().lower())
    if k not in _RULE_KINDS or not key:
        return False
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    c = _conn()
    try:
        c.execute("""INSERT OR REPLACE INTO learned_rules(kind,key,note,created_by,created_at)
                     VALUES(?,?,?,?,?)""", (k, key, note, who, now))
        c.commit()
        return True
    except Exception:
        return False
    finally:
        c.close()

def remove_rule(kind, key):
    """Delete one learned rule. True when a row was removed."""
    k = str(kind or '').strip().lower()
    key = re.sub(r'\s+', ' ', str(key or '').strip().lower())
    if k not in _RULE_KINDS or not key:
        return False
    c = _conn()
    try:
        cur = c.execute("DELETE FROM learned_rules WHERE kind=? AND key=?", (k, key))
        c.commit()
        return cur.rowcount > 0
    except Exception:
        return False
    finally:
        c.close()

def get_rules():
    """Rich rule objects for the Training view / API:
    {'funder_confirm':[{key,note,created_at}...], 'funder_block':[...]}.
    Best-effort: {} on any error (a broken rules read must never block analyze)."""
    c = _conn()
    try:
        out = {k: [] for k in _RULE_KINDS}
        for kind, key, note, created_at in c.execute(
                "SELECT kind,key,note,created_at FROM learned_rules ORDER BY key"):
            if kind in out:
                out[kind].append(dict(key=key, note=note, created_at=created_at))
        return out
    except Exception:
        return {}
    finally:
        c.close()

def get_rules_keys():
    """Plain name lists, the shape engine.analyze(learned_rules=...) wants:
    {'funder_confirm':[keys], 'funder_block':[keys]}."""
    r = get_rules() or {}
    return {k: [x['key'] for x in (r.get(k) or [])] for k in _RULE_KINDS}

def delete_submission(sid):
    """Remove a deal and ALL its stored rows (files, statements, corrections,
    feedback, recurring marks). Used by the Vault's right-click delete — meant
    for junk/test runs, which would otherwise pollute the training stats.
    Deliberate hard delete."""
    c = _conn()
    try:
        if not c.execute("SELECT 1 FROM submissions WHERE id=?", (sid,)).fetchone():
            return False
        for tbl in ('corrections', 'statements', 'files', 'feedback', 'recurring_marks'):
            c.execute(f"DELETE FROM {tbl} WHERE submission_id=?", (sid,))
        c.execute("DELETE FROM submissions WHERE id=?", (sid,))
        c.commit()
        return True
    finally:
        c.close()

# ------------------------- recurring marks (v3.5.0) -------------------------
# The rep's own call on each recurring group — "Instead of assuming" (Paulie
# 2026-08-14). mca / not_mca, one row per (submission, group key); setting None
# clears the mark. Marks ride the /recurring payload back to the UI.
def set_recurring_mark(sid, key, mark):
    """Upsert (or, with mark=None, delete) a rep's mark on a recurring group.
    Returns False when the submission doesn't exist or the key is empty."""
    key = re.sub(r'\s+', ' ', str(key or '').strip().lower())
    if not key:
        return False
    c = _conn()
    try:
        if not c.execute("SELECT 1 FROM submissions WHERE id=?", (sid,)).fetchone():
            return False
        if mark is None:
            c.execute("DELETE FROM recurring_marks WHERE submission_id=? AND name_key=?",
                      (sid, key))
        else:
            c.execute("""INSERT OR REPLACE INTO recurring_marks
                         (submission_id,name_key,mark,created_at) VALUES(?,?,?,?)""",
                      (sid, key, str(mark),
                       datetime.datetime.now(datetime.timezone.utc).isoformat()))
        c.commit()
        return True
    except Exception:
        return False
    finally:
        c.close()

def get_recurring_marks(sid):
    """{group_key: mark} for one submission. Best-effort: {} on any error."""
    c = _conn()
    try:
        return {k: m for k, m in c.execute(
            "SELECT name_key, mark FROM recurring_marks WHERE submission_id=?", (sid,))}
    except Exception:
        return {}
    finally:
        c.close()

# ------------------------- pull persistence (v3.5.0) -------------------------
def update_month_stats(sid, filename, adb, neg_days):
    """After a /transactions/pull computes ledger stats for a scanned month,
    persist them into the stored submission so the Summary/Analysis show ADB
    from then on. Fills ONLY missing figures (adb None -> 'computed'; unknown
    neg_days -> 'computed') on month rows belonging to `filename`, then
    recomputes the top-level avg_daily_balance / avg_negative_days /
    max_negative_days aggregates the same way analyze() does (ADB summed per
    period across accounts). Returns True when something was filled; False on
    a no-op (already set) or unknown submission. Never raises."""
    c = _conn()
    try:
        r = c.execute("SELECT result_json FROM submissions WHERE id=?", (sid,)).fetchone()
        if not r:
            return False
        res = json.loads(r[0])
        changed = False
        for a in res.get('accounts') or []:
            for m in a.get('months') or []:
                if m.get('file') != filename:
                    continue
                if adb is not None and m.get('adb') is None:
                    m['adb'], m['adb_source'] = adb, 'computed'
                    changed = True
                if neg_days is not None and not m.get('neg_days_known'):
                    m['neg_days'], m['neg_days_known'] = neg_days, True
                    m['neg_days_source'] = 'computed'
                    changed = True
        if not changed:
            return False
        # aggregates, recomputed exactly like analyze(): full months only,
        # ADB = per-period sum across the business's accounts, then averaged
        fulls = [m for a in (res.get('accounts') or []) for m in (a.get('months') or [])
                 if not m.get('partial')]
        adb_by_period = {}
        for m in fulls:
            if m.get('adb') is not None:
                pk = m.get('period_key')
                adb_by_period[pk] = adb_by_period.get(pk, 0.0) + m['adb']
        adbs = list(adb_by_period.values())
        negs = [m['neg_days'] for m in fulls if m.get('neg_days_known')]
        res['avg_daily_balance'] = (sum(adbs) / len(adbs)) if adbs else None
        res['avg_negative_days'] = (sum(negs) / len(negs)) if negs else None
        res['max_negative_days'] = (max(negs) if negs else None)
        c.execute("UPDATE submissions SET result_json=? WHERE id=?",
                  (json.dumps(res, default=str), sid))
        c.commit()
        return True
    except Exception:
        return False
    finally:
        c.close()

# --------------------------------- read path ---------------------------------
def list_submissions(limit=100, offset=0, scope=None):
    """scope (v3.8.0): None = everything (admin & legacy callers); 'team' =
    access-code bucket + legacy unowned; an email = that rep's deals only."""
    c = _conn()
    try:
        where, params = _scope_clause(scope)
        rows = c.execute(
            f"""SELECT id,created_at,business,state,industry,fico,avg_true_revenue,statement_count,
                      banks,reconciliation_status,qualifies_count,engine_version,archived,
                      owner_email,owner_name
               FROM submissions WHERE 1=1{where}
               ORDER BY id DESC LIMIT ? OFFSET ?""", params + (limit, offset)).fetchall()
        cols = ['id', 'created_at', 'business', 'state', 'industry', 'fico', 'avg_true_revenue',
                'statement_count', 'banks', 'reconciliation_status', 'qualifies_count', 'engine_version',
                'archived', 'owner_email', 'owner_name']
        out = [dict(zip(cols, r)) for r in rows]
        names = _name_map(c)                     # v3.8.1: directory-resolved names
        for r in out:
            r['archived'] = bool(r.get('archived'))
            _resolve_owner(r, names)
        return out
    finally:
        c.close()

# ------------------------- archive flag (v3.6.0) -------------------------
def set_archived(sid, flag):
    """Archive / unarchive one deal for the Home dashboard. Returns False when
    the submission doesn't exist. Never raises into the request path."""
    c = _conn()
    try:
        if not c.execute("SELECT 1 FROM submissions WHERE id=?", (sid,)).fetchone():
            return False
        c.execute("UPDATE submissions SET archived=? WHERE id=?",
                  (1 if flag else 0, sid))
        c.commit()
        return True
    except Exception:
        return False
    finally:
        c.close()

# ------------------------- rep edits (v3.7.0) -------------------------
# Instant-save edits on a stored deal: `position` is the rep's free-text
# position note ("+ set position" on the Summary card); `ui_prefs` is a small
# JSON object of per-deal UI state (e.g. {"excl_funder": true}). Both live on
# the submissions row (guarded ALTER above) and ride every full-submission
# payload plus the Home deal rows (position only).
_UNSET = object()

def _parse_prefs(raw):
    """ui_prefs column -> dict|None. Bad/legacy JSON degrades to None."""
    if not raw:
        return None
    try:
        v = json.loads(raw)
        return v if isinstance(v, dict) else None
    except Exception:
        return None

def set_edits(sid, position=_UNSET, ui_prefs=_UNSET):
    """Update position and/or ui_prefs on one submission. Only the arguments
    actually passed are touched (None clears). ui_prefs accepts a dict or a
    pre-encoded JSON string. Returns False when the submission doesn't exist
    or nothing was passed. Never raises into the request path."""
    if position is _UNSET and ui_prefs is _UNSET:
        return False
    c = _conn()
    try:
        if not c.execute("SELECT 1 FROM submissions WHERE id=?", (sid,)).fetchone():
            return False
        if position is not _UNSET:
            v = None if position is None else (str(position).strip() or None)
            c.execute("UPDATE submissions SET position=? WHERE id=?", (v, sid))
        if ui_prefs is not _UNSET:
            if ui_prefs is None:
                v = None
            elif isinstance(ui_prefs, str):
                v = ui_prefs
            else:
                v = json.dumps(ui_prefs, default=str)
            c.execute("UPDATE submissions SET ui_prefs=? WHERE id=?", (v, sid))
        c.commit()
        return True
    except Exception:
        return False
    finally:
        c.close()

def set_position(sid, value):
    """Convenience wrapper: set (or clear, with None) the position text."""
    return set_edits(sid, position=value)

def set_ui_prefs(sid, prefs):
    """Convenience wrapper: set (or clear, with None) the ui_prefs JSON."""
    return set_edits(sid, ui_prefs=prefs)

def get_edits(sid):
    """{position, ui_prefs} for one submission (ui_prefs parsed to a dict),
    or None when the submission doesn't exist. Best-effort, never raises."""
    c = _conn()
    try:
        r = c.execute("SELECT position, ui_prefs FROM submissions WHERE id=?",
                      (sid,)).fetchone()
        if not r:
            return None
        return dict(position=r[0], ui_prefs=_parse_prefs(r[1]))
    except Exception:
        return None
    finally:
        c.close()

# v3.7.0: the UI's ADB double-click edit POSTs /correct with field_path
# 'months.<period>.<last4>.adb'. Corrections are append-only; the stored
# result_json is never rewritten — so every full-submission read re-applies
# the LATEST adb correction per month, marking it adb_source='edited'.
_ADB_FIELD_RE = re.compile(r'^months\.([^.]+)\.([^.]+)\.adb$')

def _fold_adb_corrections(out, corrections):
    """Fold latest months.*.adb corrections into the matching account months
    (matched on period_key-or-label + last4). Mutates `out`. Never raises."""
    try:
        latest = {}
        for x in corrections or []:            # ordered by id ASC -> last write wins
            m2 = _ADB_FIELD_RE.match(str(x.get('field_path') or ''))
            if m2:
                latest[(m2.group(1), m2.group(2))] = x.get('new_value')
        for (period, last4), raw in latest.items():
            try:
                val = json.loads(raw) if isinstance(raw, str) else raw
            except Exception:
                val = raw
            try:
                val = float(val)
            except (TypeError, ValueError):
                continue
            for a in out.get('accounts') or []:
                for mo in a.get('months') or []:
                    if str(mo.get('last4')) != str(last4):
                        continue
                    if str(mo.get('period_key')) == period or str(mo.get('month')) == period:
                        mo['adb'] = val
                        mo['adb_source'] = 'edited'
                        # the UI's ✎ marker keys off adb_edited (v3.6 contract) —
                        # set both so the marker survives a reload
                        mo['adb_edited'] = True
    except Exception:
        pass

# v3.7.8 — the rep's application edits survive a reload, like ADB edits do.
# The UI's double-click edits (business name, FICO, state, industry, entity,
# requested, time in business) POST /correct with field_path
# 'application.<key>'; corrections are append-only and the stored result_json
# is never rewritten — so every full-submission read re-applies the LATEST
# correction per field. Before this, an edited business name reverted the
# moment the rep navigated away (Gerlach shipped as "Wardsville Branch" and
# couldn't even be corrected by hand).
_APP_EDIT_KEYS = {'business': str, 'business_dba': str, 'state': str,
                  'industry': str, 'entity': str, 'fico': int,
                  'requested': float, 'tib_months': int}

def _fold_app_corrections(out, corrections):
    """Fold latest application.* corrections into out['application'].
    Mutates `out`. Never raises."""
    try:
        latest = {}
        for x in corrections or []:            # ordered by id ASC -> last write wins
            fp = str(x.get('field_path') or '')
            if fp == 'business':               # legacy spelling
                fp = 'application.business'
            if not fp.startswith('application.'):
                continue
            key = fp[len('application.'):]
            if key not in _APP_EDIT_KEYS:
                continue
            raw = x.get('new_value')
            try:
                val = json.loads(raw) if isinstance(raw, str) else raw
            except Exception:
                val = raw
            if val is None or val == '':
                continue
            try:
                val = _APP_EDIT_KEYS[key](val)
            except (TypeError, ValueError):
                continue                       # junk edit: the last GOOD one stands
            latest[key] = val
        if not latest:
            return
        app = out.setdefault('application', {}) or {}
        out['application'] = app
        for key, val in latest.items():
            app[key] = val
            if key == 'business':
                # an explicit rep edit outranks the statement read — drop the
                # "from statements" chip and mark the edit for the UI
                app.pop('business_source', None)
                app['business_edited'] = True
    except Exception:
        pass

def get_submission(sid):
    c = _conn()
    try:
        r = c.execute("SELECT result_json, position, ui_prefs FROM submissions WHERE id=?",
                      (sid,)).fetchone()
        if not r:
            return None
        out = json.loads(r[0])
        # v3.7.0: the rep's stored edits ride every full-submission payload
        out['position'] = r[1]
        out['ui_prefs'] = _parse_prefs(r[2])
        out['corrections'] = [dict(zip(['field_path', 'old_value', 'new_value', 'corrected_by', 'note', 'created_at'], x))
                              for x in c.execute("""SELECT field_path,old_value,new_value,corrected_by,note,created_at
                                                    FROM corrections WHERE submission_id=? ORDER BY id""", (sid,))]
        out['feedback'] = [dict(zip(['verdict', 'scope', 'sha256', 'note', 'created_at'], x))
                           for x in c.execute("""SELECT verdict,scope,sha256,note,created_at
                                                 FROM feedback WHERE submission_id=? ORDER BY id DESC""", (sid,))]
        # rep ADB edits survive reload (v3.7.0)
        _fold_adb_corrections(out, out['corrections'])
        # rep application edits survive reload too (v3.7.8 — Gerlach)
        _fold_app_corrections(out, out['corrections'])
        return out
    finally:
        c.close()

_FILE_COLS = "id,filename,sha256,kind,ocr_used,extracted_text"

def file_for_submission(sid, sha=None, filename=None):
    """The files row the transaction view is asking about. Prefers the content
    hash (immutable) over the display filename. None when nothing matches."""
    c = _conn()
    try:
        row = None
        if sha:
            row = c.execute(f"""SELECT {_FILE_COLS} FROM files
                                WHERE submission_id=? AND sha256=? ORDER BY id LIMIT 1""",
                            (sid, sha)).fetchone()
        if row is None and filename:
            row = c.execute(f"""SELECT {_FILE_COLS} FROM files
                                WHERE submission_id=? AND filename=? ORDER BY id LIMIT 1""",
                            (sid, filename)).fetchone()
        if row is None:
            return None
        return dict(id=row[0], filename=row[1], sha256=row[2], kind=row[3],
                    ocr_used=bool(row[4]), text=row[5])
    except Exception:
        return None
    finally:
        c.close()

def gross_for_file(sid, file_id=None, filename=None):
    """Sum of the stored per-month `gross` figures for one file of a submission —
    the tie target the transaction view hands the itemizer (expected_gross).
    None when no statement rows (or no printed gross) exist for the file."""
    c = _conn()
    try:
        row = None
        if file_id:
            row = c.execute("""SELECT SUM(gross), COUNT(gross) FROM statements
                               WHERE submission_id=? AND file_id=?""", (sid, file_id)).fetchone()
        if (row is None or not row[1]) and filename:
            row = c.execute("""SELECT SUM(gross), COUNT(gross) FROM statements
                               WHERE submission_id=? AND filename=?""", (sid, filename)).fetchone()
        return row[0] if row and row[1] else None
    except Exception:
        return None
    finally:
        c.close()

def submission_files(sid):
    """File rail for the transaction view: which uploads exist, which carry
    readable text, which still have their original PDF on disk."""
    c = _conn()
    try:
        rows = c.execute("""SELECT filename, sha256, kind, ocr_used,
                                   (extracted_text IS NOT NULL AND LENGTH(extracted_text) > 0)
                            FROM files WHERE submission_id=? ORDER BY id""", (sid,)).fetchall()
        return [dict(filename=r[0], sha256=r[1], kind=r[2], ocr=bool(r[3]),
                     has_text=bool(r[4]), pdf=pdf_path(r[1]) is not None) for r in rows]
    except Exception:
        return []
    finally:
        c.close()

# ------------------------- Home dashboard (v3.6.0) -------------------------
# v3.7.0 revenue integrity. app._revenue_backed() decides, per deal, whether we
# stand behind an average monthly revenue at all; app._home_honesty() then
# blanks every Home ROW that fails it. The AGGREGATE was computed here, before
# that pass ran, so the headline "Avg monthly revenue" tile averaged in figures
# the app suppresses in the very table underneath it. The rule below is a
# faithful mirror of app._revenue_backed / app._honest_payload — and when app
# is already imported (the server case) we call ITS function, so the two can
# never drift. The local copy exists for db-only callers (tests, scripts).
_HON_KEYS = ('revenue_gaps', 'revenue_evidence', 'revenue_complete',
             'multi_account', 'account_revenue', 'account_conflict',
             'revenue_history')

def _revenue_backed(result):
    """True when this deal carries an average monthly revenue we stand behind.
    Mirror of app._revenue_backed — keep the two in step, or better, let the
    app's own function win (it does, whenever app is loaded)."""
    _app = sys.modules.get('app')
    _fn = getattr(_app, '_revenue_backed', None)
    if callable(_fn) and _fn is not _revenue_backed:
        try:
            return _fn(result)
        except Exception:
            pass
    if not isinstance(result, dict):
        return True
    if result.get('avg_gross_revenue') is not None:
        return True
    if any(result.get(k) is not None for k in _HON_KEYS):
        return False                       # the engine spoke, and published nothing
    return result.get('avg_true_revenue') is not None

def home_data(lender_total=None, scope=None):
    """Everything the rep Home page needs, in ONE call (approved mockup:
    Active Deals + stats + needs-attention + recent activity).

    scope (v3.8.0): None = every deal (admin & legacy callers, unchanged);
    'team' = access-code bucket + legacy unowned; an email = that rep only.
    Deal rows, stats, attention and per-deal activity are all restricted;
    taught lender rules stay shared (they are team training, not deal data).

    Returns dict(deals, stats, attention, activity):
      deals      NON-archived submissions, newest first, capped at 25:
                 {sid, business, created_at, months, avg_monthly_revenue
                  (gross-first, like the UI headline), qualify:{n,total},
                  positions, flags:{position_unset, missing_statements,
                  needs_pull}, archived, last_activity}
      stats      {active, deals_this_week, avg_revenue, avg_qualify}
      attention  [{sid, business, text, kind}] capped at 10 — plain language
      activity   [{when, sid, business, text}] newest 15 across submissions,
                 corrections, noted feedback, recurring marks, taught rules

    Best-effort throughout: any broken section degrades to empty instead of
    failing the page. Never raises."""
    out = dict(deals=[], stats=dict(active=0, deals_this_week=0,
                                    avg_revenue=None, avg_qualify=None,
                                    avg_revenue_deals=0, avg_revenue_unverified=0),
               attention=[], activity=[])
    backed_by_sid = {}
    c = _conn()
    try:
        _sw, _sp = _scope_clause(scope)
        _NAMES = _name_map(c)                    # v3.8.1: directory-resolved names
        try:
            import ai_fallback as _af
            _txn_key = lambda sha: f"{sha}:{_af.MODEL}:txn{_af.TXN_PROMPT_VERSION}"
        except Exception:
            _txn_key = None
        # ---- deals ----
        try:
            rows = c.execute(
                f"""SELECT id, created_at, business, qualifies_count, result_json, position,
                          owner_email, owner_name
                   FROM submissions WHERE COALESCE(archived,0)=0{_sw}
                   ORDER BY id DESC LIMIT 25""", _sp).fetchall()
            for sid, created_at, business, qn, rj, pos_text, ow_email, ow_name in rows:
                try:
                    res = json.loads(rj) if rj else {}
                except Exception:
                    res = {}
                avg_rev = (res.get('avg_gross_revenue')
                           if res.get('avg_gross_revenue') is not None
                           else res.get('avg_true_revenue'))
                backed_by_sid[sid] = _revenue_backed(res)
                position = (res.get('deal_profile') or {}).get('position')
                # v3.7.3 item 2 — a coverage_warnings entry with EMPTY
                # missing_periods is the sweep-exclusion note ("every credit is
                # an internal transfer..."), not a missing statement; it must
                # never light the "statements missing" flag on Home
                _cw_missing = [w for w in (res.get('coverage_warnings') or [])
                               if isinstance(w, dict) and w.get('missing_periods')]
                missing = bool(_cw_missing) or bool(res.get('missing_accounts'))
                # a deeper read is available when a scanned statement has no
                # stored current-version transaction table yet
                needs_pull = False
                try:
                    for fsha, in c.execute(
                            """SELECT sha256 FROM files
                               WHERE submission_id=? AND kind='statement_ai'
                                 AND sha256 IS NOT NULL""", (sid,)):
                        if _txn_key is None:
                            break
                        if not c.execute("SELECT 1 FROM txn_reads WHERE cache_key=?",
                                         (_txn_key(fsha),)).fetchone():
                            needs_pull = True
                            break
                except Exception:
                    needs_pull = False
                last = created_at
                try:
                    for tbl in ('corrections', 'feedback', 'recurring_marks'):
                        r2 = c.execute(f"""SELECT MAX(created_at) FROM {tbl}
                                           WHERE submission_id=?""", (sid,)).fetchone()
                        if r2 and r2[0] and str(r2[0]) > str(last):
                            last = r2[0]
                except Exception:
                    pass
                out['deals'].append(dict(
                    sid=sid, business=business, created_at=created_at,
                    months=res.get('months_in_average'),
                    avg_monthly_revenue=avg_rev,
                    qualify=dict(n=qn, total=lender_total),
                    positions=position,
                    # v3.7.0: the rep's own position note (submissions.position)
                    position=pos_text,
                    flags=dict(position_unset=(position is None and pos_text is None),
                               missing_statements=missing,
                               needs_pull=needs_pull),
                    archived=False, last_activity=last,
                    **_resolve_owner(dict(owner_email=ow_email, owner_name=ow_name),
                                     _NAMES)))
        except Exception:
            pass
        # ---- stats ----
        try:
            out['stats']['active'] = c.execute(
                f"SELECT COUNT(*) FROM submissions WHERE COALESCE(archived,0)=0{_sw}",
                _sp).fetchone()[0]
            week_ago = (datetime.datetime.now(datetime.timezone.utc)
                        - datetime.timedelta(days=7)).isoformat()
            out['stats']['deals_this_week'] = c.execute(
                f"""SELECT COUNT(*) FROM submissions
                   WHERE COALESCE(archived,0)=0 AND created_at >= ?{_sw}""",
                (week_ago,) + _sp).fetchone()[0]
            # only deals whose revenue the engine stands behind may enter the
            # headline tile — the same test app._home_honesty() applies to the
            # rows right under it. avg_revenue_deals / avg_revenue_unverified
            # tell the UI what the average is actually over, so the tile can
            # never read as "the average of all 25 active deals".
            revs = [d['avg_monthly_revenue'] for d in out['deals']
                    if d['avg_monthly_revenue'] is not None
                    and backed_by_sid.get(d['sid'], True)]
            qs = [d['qualify']['n'] for d in out['deals'] if d['qualify']['n'] is not None]
            out['stats']['avg_revenue'] = (round(sum(revs) / len(revs), 2) if revs else None)
            out['stats']['avg_qualify'] = (round(sum(qs) / len(qs), 1) if qs else None)
            out['stats']['avg_revenue_deals'] = len(revs)
            out['stats']['avg_revenue_unverified'] = sum(
                1 for d in out['deals'] if not backed_by_sid.get(d['sid'], True))
        except Exception:
            pass
        # ---- attention (plain language, worst first, capped at 10) ----
        try:
            for d in out['deals']:
                if len(out['attention']) >= 10:
                    break
                biz = d['business'] or f"Deal {d['sid']}"
                if d['flags']['missing_statements']:
                    try:
                        res = json.loads(c.execute(
                            "SELECT result_json FROM submissions WHERE id=?",
                            (d['sid'],)).fetchone()[0])
                    except Exception:
                        res = {}
                    # v3.7.3 item 2 — only entries that actually NAME missing
                    # months read as "statements missing"; the empty-
                    # missing_periods sweep-exclusion notes are skipped here
                    cw = [w for w in (res.get('coverage_warnings') or [])
                          if isinstance(w, dict) and w.get('missing_periods')]
                    if cw:
                        acct = str(cw[0].get('account') or 'unlabeled')
                        mos = ', '.join(cw[0].get('missing_periods') or []) or 'some months'
                        text = f"{biz} — ••{acct} {mos} statements missing"
                    else:
                        accts = ', '.join('••' + str(x) for x in (res.get('missing_accounts') or [])[:3])
                        text = f"{biz} — {accts or 'some'} statements missing"
                    out['attention'].append(dict(sid=d['sid'], business=d['business'],
                                                 owner_first=d.get('owner_first'),
                                                 text=text, kind='missing_statements'))
                if d['flags']['position_unset'] and len(out['attention']) < 10:
                    out['attention'].append(dict(sid=d['sid'], business=d['business'],
                                                 owner_first=d.get('owner_first'),
                                                 text=f"{biz} — position not set",
                                                 kind='position_unset'))
                if d['flags']['needs_pull'] and len(out['attention']) < 10:
                    out['attention'].append(dict(sid=d['sid'], business=d['business'],
                                                 owner_first=d.get('owner_first'),
                                                 text=f"{biz} — a statement needs a deeper read",
                                                 kind='needs_pull'))
        except Exception:
            pass
        # ---- activity (newest 15 across every kind of touch) ----
        acts = []
        _jw, _jp = _scope_clause(scope, col='s.owner_email')
        _ofirst = lambda em: (first_name(em, _NAMES.get(em)) if em else None)
        try:
            for sid, business, when, oem in c.execute(
                    f"""SELECT id, business, created_at, owner_email FROM submissions
                       WHERE 1=1{_sw}
                       ORDER BY id DESC LIMIT 15""", _sp):
                acts.append(dict(when=when, sid=sid, business=business, text='deal analyzed',
                                 owner_first=_ofirst(oem)))
        except Exception:
            pass
        try:
            for sid, business, fp, when, oem in c.execute(
                    f"""SELECT c2.submission_id, s.business, c2.field_path, c2.created_at, s.owner_email
                       FROM corrections c2 LEFT JOIN submissions s ON s.id=c2.submission_id
                       WHERE 1=1{_jw}
                       ORDER BY c2.id DESC LIMIT 15""", _jp):
                acts.append(dict(when=when, sid=sid, business=business,
                                 text=f"{fp or 'a figure'} corrected", owner_first=_ofirst(oem)))
        except Exception:
            pass
        try:
            for sid, business, when, oem in c.execute(
                    f"""SELECT f.submission_id, s.business, f.created_at, s.owner_email
                       FROM feedback f LEFT JOIN submissions s ON s.id=f.submission_id
                       WHERE f.note IS NOT NULL AND TRIM(f.note) <> ''{_jw}
                       ORDER BY f.id DESC LIMIT 15""", _jp):
                acts.append(dict(when=when, sid=sid, business=business, text='note left',
                                 owner_first=_ofirst(oem)))
        except Exception:
            pass
        try:
            for sid, business, name, mark, when, oem in c.execute(
                    f"""SELECT m.submission_id, s.business, m.name_key, m.mark, m.created_at, s.owner_email
                       FROM recurring_marks m LEFT JOIN submissions s ON s.id=m.submission_id
                       WHERE 1=1{_jw}
                       ORDER BY m.id DESC LIMIT 15""", _jp):
                # v3.7.3 item 3 — three-way: a dismissed card was WAVED OFF,
                # which is not the same statement as "marked Not MCA"
                label = {'mca': 'marked MCA Debt', 'not_mca': 'marked Not MCA',
                         'dismiss': 'dismissed'}.get(mark, 'updated')
                acts.append(dict(when=when, sid=sid, business=business,
                                 text=f"{name} {label}", owner_first=_ofirst(oem)))
        except Exception:
            pass
        try:
            for kind, key, when in c.execute(
                    """SELECT kind, key, created_at FROM learned_rules
                       ORDER BY id DESC LIMIT 15"""):
                text = (f"taught: {key} is a lender" if kind == 'funder_confirm'
                        else f"taught: {key} isn't a lender")
                acts.append(dict(when=when, sid=None, business=None, text=text))
        except Exception:
            pass
        acts.sort(key=lambda a: str(a.get('when') or ''), reverse=True)
        out['activity'] = acts[:15]
        return out
    except Exception:
        return out
    finally:
        c.close()

# ------------------------- admin overview (v3.8.0) -------------------------
def admin_overview(lender_total=None):
    """The master dashboard (admin-only at the app layer): one card per rep,
    team-wide stats, the team attention list and the team activity feed —
    exactly the Aug-14 admin mockup's data. Reps are discovered from the
    deals themselves (every distinct owner_email), so a new rep appears the
    moment their first deal lands; access-code + legacy unowned deals show
    as one shared 'Team' card. Best-effort throughout; never raises."""
    out = dict(reps=[], stats=dict(active=0, deals_this_week=0,
                                   avg_revenue=None, attention=0),
               attention=[], activity=[])
    try:
        c = _conn()
        try:
            owners = c.execute(
                """SELECT COALESCE(owner_email,'team'),
                          MAX(COALESCE(owner_name,'')), COUNT(*)
                   FROM submissions
                   GROUP BY COALESCE(owner_email,'team')
                   ORDER BY COUNT(*) DESC""").fetchall()
        finally:
            c.close()
        names = _name_map()                         # v3.8.1: directory names win
        team = home_data(lender_total)              # unscoped: the whole book
        out['stats']['active'] = team['stats']['active']
        out['stats']['deals_this_week'] = team['stats']['deals_this_week']
        out['stats']['avg_revenue'] = team['stats']['avg_revenue']
        out['attention'] = team['attention']
        out['stats']['attention'] = len(team['attention'])
        out['activity'] = team['activity']
        for email, name, _n in owners:
            try:
                h = home_data(lender_total, scope=email)
                last = None
                for d in h['deals']:
                    la = d.get('last_activity')
                    if la and (last is None or str(la) > str(last)):
                        last = la
                _nm = ('Team' if email == 'team'
                       else (names.get(email) or (name or None)))
                out['reps'].append(dict(
                    email=email,
                    name=_nm,
                    first=first_name(email, _nm),
                    is_team=(email == 'team'),
                    active=h['stats']['active'],
                    deals_this_week=h['stats']['deals_this_week'],
                    avg_revenue=h['stats']['avg_revenue'],
                    attention=[a['text'] for a in h['attention'][:3]],
                    attention_count=len(h['attention']),
                    last_active=last))
            except Exception:
                continue
        return out
    except Exception:
        return out

# ------------------------------ THE FLYWHEEL ------------------------------
def learning_stats():
    """What the accumulated corpus tells us to build next."""
    c = _conn()
    try:
        def q(sql, args=()):
            return c.execute(sql, args).fetchall()
        banks = [dict(bank=b, statements=n, reconciled=ok or 0,
                      tie_out=tie or 0, control_only=ctl or 0, failed=(n - (ok or 0)))
                 for b, n, ok, tie, ctl in q(
                     """SELECT bank, COUNT(*), SUM(recon_ok),
                               SUM(recon_method='txn_tieout'), SUM(recon_method='control_total_only')
                        FROM statements GROUP BY bank ORDER BY COUNT(*) DESC""")]
        totals = q("SELECT COUNT(*), SUM(recon_ok) FROM statements")[0]
        n, ok = totals[0] or 0, totals[1] or 0
        # ---- rep feedback on extractions (v3.3.0): the direct training signal.
        # A 'bad' verdict counts against every bank on that submission — it tells
        # build_next where reps are actually losing trust, not just where the
        # parser knows it was weak. ----
        fb = q("SELECT SUM(verdict='ok'), SUM(verdict='bad'), SUM(verdict='dismiss') FROM feedback")[0]
        fb_ok, fb_bad, fb_dismiss = fb[0] or 0, fb[1] or 0, fb[2] or 0
        bad_by_bank = {b: cnt for b, cnt in q(
            """SELECT st.bank, COUNT(DISTINCT f.id) FROM feedback f
               JOIN statements st ON st.submission_id = f.submission_id
               WHERE f.verdict='bad' GROUP BY st.bank""") if b}
        priorities = []
        for b in banks:
            # a bank is worth a dedicated parser when volume is real and quality is not tie-out
            weak = b['failed'] + b['control_only'] + bad_by_bank.get(b['bank'], 0)
            if weak >= 2 or (b['bank'] == 'generic' and b['statements'] >= 1):
                priorities.append(dict(bank=b['bank'], statements=b['statements'],
                                       weak_reads=weak,
                                       feedback_bad=bad_by_bank.get(b['bank'], 0),
                                       action=('write a dedicated parser' if b['bank'] == 'generic'
                                               else 'upgrade to full transaction tie-out')))
        priorities.sort(key=lambda x: -x['weak_reads'])
        corr = q("""SELECT field_path, COUNT(*) FROM corrections
                    GROUP BY field_path ORDER BY COUNT(*) DESC LIMIT 10""")
        # ---- v3.4.0: the no-rebuild training loop, surfaced. learned_rules is
        # what the reps have taught (applied live on every analyze); the
        # training_queue is every noted verdict — the human-written context a
        # reviewer works through in the Training view. ----
        rules = get_rules() or {}
        queue = [dict(zip(['submission_id', 'business', 'verdict', 'scope', 'note', 'created_at'], r))
                 for r in q("""SELECT f.submission_id, s.business, f.verdict, f.scope, f.note, f.created_at
                               FROM feedback f LEFT JOIN submissions s ON s.id = f.submission_id
                               WHERE f.note IS NOT NULL AND TRIM(f.note) <> ''
                               ORDER BY f.id DESC LIMIT 50""")]
        queue_total = q("""SELECT COUNT(*) FROM feedback
                           WHERE note IS NOT NULL AND TRIM(note) <> ''""")[0][0]
        return dict(
            submissions=q("SELECT COUNT(*) FROM submissions")[0][0],
            files=q("SELECT COUNT(*) FROM files")[0][0],
            statements=n,
            reconciled_pct=round(100.0 * ok / n, 1) if n else None,
            ocr_files=q("SELECT COUNT(*) FROM files WHERE ocr_used=1")[0][0],
            replayable_files=q("SELECT COUNT(*) FROM files WHERE extracted_text IS NOT NULL AND LENGTH(extracted_text)>200")[0][0],
            by_bank=banks,
            corrections_by_field=[dict(field=f, count=n2) for f, n2 in corr],
            extraction_feedback=dict(
                ok=fb_ok, bad=fb_bad, dismiss=fb_dismiss,
                accuracy_pct=(round(100.0 * fb_ok / (fb_ok + fb_bad), 1)
                              if (fb_ok + fb_bad) else None)),
            learned_rules=rules,
            learned_rule_counts={k: len(rules.get(k) or []) for k in _RULE_KINDS},
            training_queue=queue,
            training_queue_count=queue_total,
            build_next=priorities[:5])
    finally:
        c.close()

def replay(sid=None, limit=200):
    """Re-run the CURRENT parser over stored text and diff against what was saved.
    This is the measurable flywheel: it tells you whether a parser change actually
    improved accuracy on real historical deals, without needing the original PDFs."""
    import engine
    c = _conn()
    try:
        sql = """SELECT f.id,f.submission_id,f.filename,f.bank_detected,f.extracted_text
                 FROM files f WHERE f.kind='statement' AND f.extracted_text IS NOT NULL"""
        args = []
        if sid:
            sql += " AND f.submission_id=?"
            args.append(sid)
        sql += " LIMIT ?"
        args.append(limit)
        out = []
        for fid, s_id, fname, old_bank, text in c.execute(sql, args):
            bank = engine.detect_bank(text)
            now_rows = []
            for l4, seg in engine.split_accounts(text):
                r = engine.PARSERS.get(bank, engine._generic)(seg) or {}
                now_rows.append(dict(last4=l4, gross=r.get('gross'), true=r.get('true'),
                               recon=r.get('recon'), method=r.get('recon_method')))
            prior = c.execute("""SELECT last4,gross,true_revenue,recon_ok,recon_method
                                 FROM statements WHERE file_id=?""", (fid,)).fetchall()
            prior = [dict(last4=p[0], gross=p[1], true=p[2], recon=bool(p[3]), method=p[4]) for p in prior]
            changed = (len(now_rows) != len(prior) or
                       any(abs((a.get('true') or 0) - (b.get('true') or 0)) > 1
                           for a, b in zip(now_rows, prior)))
            out.append(dict(file_id=fid, submission_id=s_id, filename=fname,
                            bank_then=old_bank, bank_now=bank,
                            then=prior, now=now_rows, changed=changed))
        return dict(engine_version=engine.ENGINE_VERSION, files_replayed=len(out),
                    changed=sum(1 for x in out if x['changed']), results=out)
    finally:
        c.close()

def export_training_corpus(path='/tmp/corpus.jsonl'):
    """Dump every stored statement + its redacted text as JSONL — the dataset for
    building new bank templates or fine-tuning an extraction model."""
    c = _conn()
    try:
        rows = c.execute("""SELECT s.bank,s.last4,s.period_label,s.gross,s.true_revenue,s.transfers,
                                   s.returned,s.adb,s.recon_ok,s.recon_method,f.extracted_text
                            FROM statements s LEFT JOIN files f ON f.id=s.file_id""").fetchall()
        with open(path, 'w') as fh:
            for r in rows:
                fh.write(json.dumps(dict(bank=r[0], last4=r[1], period=r[2], gross=r[3],
                                         true_revenue=r[4], transfers=r[5], returned=r[6], adb=r[7],
                                         recon_ok=bool(r[8]), recon_method=r[9], text=r[10])) + "\n")
        return dict(path=path, records=len(rows))
    finally:
        c.close()
