#!/usr/bin/env python3
"""
Deal Matcher — universal deal extraction engine (v2).

analyze(file_paths) -> dict
  * classifies application vs statement (OCR-aware)
  * detects the ISSUING bank from the header region only (never a counterparty mention)
  * splits combined statements into one record per account
  * nets internal transfers / returns / reversals out of gross deposits
  * INDEPENDENTLY sums the credit section and ties it to the bank's own printed
    control total  ->  recon is a real check, not a tautology
  * groups by (bank, last4), dedupes identical files, aggregates PER PERIOD

Every figure is "penny-accurate or flagged".
"""
import re, os, subprocess, tempfile, shutil, hashlib
import datetime as _dt
from collections import defaultdict, Counter

ENGINE_VERSION = "3.9.1"

# ============================ text extraction + OCR ============================
# v3.7.9 — some banks (the NWFCU credit-union family) print every amount with
# a SPACE between the currency sign and the digits: "$ 1,500.00", "-$ 150.00".
# The money token grammar (_NUM) reads "-$ 150.00" as an unsigned "150.00", so
# every withdrawal on the page became a positive "credit" — POS purchases
# counted as deposits, deposit counts tripled, and the whole-document credit
# scan summed garbage (Suburban Contractors, Paulie 2026-08-20). Glued at the
# TEXT CHOKEPOINTS (pdftotext, OCR, and cached text) so every downstream
# reader — scans, boxes, itemizer, daily tables — sees one canonical form.
_CURRENCY_GAP = re.compile(r'([-−(]?\$)[ \t]{1,3}(?=[\d.])')

# v3.9.1 - one family of community-bank cores letter-spaces its section titles
# between rules: "____  D E P O S I T S   A N D   A D D I T I O N S  ____"
# (Bank Independent, Southern Rock 2026-12-23). No section pattern can match
# that, so the statement had no credit side, no debit side and no daily
# balances: the $47,500 advance wire, both weekly pulls and the negative-day
# count were all missing. The title is rewritten as "Deposits and additions".
_SPACED_TITLE = re.compile(r'(?m)^[ \t]*_*[ \t]*((?:[A-Z][ \t]+){7,}[A-Z])[ \t]*_*[ \t]*$')

def _close_spaced_title(m):
    words = re.sub(r'(?<=[A-Z])[ \t](?=[A-Z])', '', m.group(1)).split()
    return ' '.join(words).capitalize()

def _glue_currency(t):
    if not t:
        return t
    return _SPACED_TITLE.sub(_close_spaced_title, _CURRENCY_GAP.sub(r'\1', t))

def _pdftotext(pdf):
    try:
        return _glue_currency(subprocess.run(['pdftotext', '-layout', pdf, '-'],
                              capture_output=True, text=True, timeout=90).stdout)
    except Exception:
        return ''

def _quality(t):
    """0..1 — how much this looks like real statement prose (not font-mangled bytes)."""
    if not t:
        return 0.0
    low = t.lower()
    hits = sum(low.count(w) for w in
               (' the ', ' and ', 'balance', 'deposit', 'account', 'date', 'total', 'statement'))
    per_kb = hits / max(len(t) / 1000.0, 1.0)
    return min(per_kb / 4.0, 1.0)

def _looks_gibberish(t):
    if len(t) < 400:
        return True
    return _quality(t) < 0.15

_OCR_WORKERS = max(1, int(os.environ.get('OCR_WORKERS', min(4, os.cpu_count() or 1))))

def _ocr_page(path, psm='6'):
    try:
        r = subprocess.run(['tesseract', path, '-', '--psm', str(psm)],
                           capture_output=True, text=True, timeout=180)
        return r.stdout
    except Exception:
        return ''

def _ocr(pdf, max_pages=25, dpi=200, psm='6'):
    """Pages are OCR'd CONCURRENTLY (tesseract subprocesses run outside the GIL),
    then rejoined in page order - identical output to the old sequential loop,
    ~Nx faster on an N-core box. OCR_WORKERS env var overrides the pool size."""
    tmp = tempfile.mkdtemp()
    try:
        subprocess.run(['pdftoppm', '-r', str(dpi), '-png', '-f', '1', '-l', str(max_pages),
                        pdf, os.path.join(tmp, 'p')], capture_output=True, timeout=600)
        pngs = sorted(p for p in os.listdir(tmp) if p.endswith('.png'))
        if not pngs:
            return ''
        if _OCR_WORKERS == 1 or len(pngs) == 1:
            return _glue_currency("\n".join(_ocr_page(os.path.join(tmp, p), psm)
                                            for p in pngs))
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=_OCR_WORKERS) as ex:
            out = list(ex.map(lambda p: _ocr_page(p, psm),
                              (os.path.join(tmp, p) for p in pngs)))
        return _glue_currency("\n".join(out))
    except Exception:
        return ''
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

_FORM_LABELS_RE = re.compile(
    r'(?im)^[^\n]{0,60}?\b(?:business\s+name|entity\s+type|industry|city|state|'
    r'zip\s+code|full\s+name|date\s+of\s+birth|ssn|fico|ownership|'
    r'ein|home\s+address|business\s+address)\s*:')

def _form_label_count(t):
    """How many recognizable form-label lines an OCR pass captured — the
    scorer that picks between the statement-tuned and form-tuned OCR passes
    of an application (v3.7.9). More labels = fewer dropped rows."""
    return len(_FORM_LABELS_RE.findall(t or ''))

def _qpdf_repair(pdf):
    """v3.7.0: rewrite a structurally damaged PDF with qpdf. Field case
    (15d67dc5-APP_2.pdf): damaged flate streams made BOTH pdftotext and
    pdftoppm fail, so the file was declared unreadable — but `qpdf in out`
    rebuilds it. qpdf exits 3 on recoverable warnings; the only thing that
    matters is whether a usable output file exists. Returns the repaired
    path (caller deletes) or None. Never raises."""
    fd, outp = tempfile.mkstemp(suffix='.pdf')
    os.close(fd)
    try:
        subprocess.run(['qpdf', pdf, outp], capture_output=True, timeout=60)
        if os.path.exists(outp) and os.path.getsize(outp) > 500:
            return outp
    except Exception:
        pass
    try:
        os.unlink(outp)
    except OSError:
        pass
    return None

# ---- shift-encoded form labels (v3.7.1) ----------------------------------
# Field case: 'afo services llc/Funding Application.pdf' (and 3 more Bridge
# Financial "Merchant Funding Application" packets). The BLANK form is drawn
# with a subset font that carries no ToUnicode map, so pdftotext returns every
# LABEL glyph shifted by a constant +29 ('%'+29='B', 'X'+29='u' -> "%XVLQHVV"
# = "Business") while the typed-in VALUES come out perfectly clean:
#     %XVLQHVV/HJDO1DPH  AFO Services LLC     )HGHUDO7D[,'  83-4358180
# _quality() scored that 0.0 -> the file was declared gibberish and OCR
# replaced 4,733 good characters with 1,397 worse ones ("Busnes Lage Name",
# "Date of Binh 1970-0608"), so the application read nothing and became a
# phantom month. Decoding the labels rescues the file with no OCR at all.
_FORMWORD = re.compile(
    r'(?i)business|legal|name|address|city|state|zip|phone|fax|email|website|federal|tax|'
    r'merchant|type|location|product|service|financial|information|amount|requested|reason|'
    r'existing|cash|advance|balance|company|average|gross|monthly|sales|deposit|visa|master|'
    r'card|amex|processing|number|terminal|owner|principal|home|mobile|date|birth|ownership|'
    r'social|security|driver|license|landlord|mortgage|rent|reference|signature|title|entity|'
    r'corp|sole|prop|partnership|other|retail|restaurant|internet|store|front|office|start|annual')

def _shift(s, off):
    out = []
    for c in s:
        o = ord(c)
        out.append(chr(o + off) if 33 <= o <= 126 and 33 <= o + off <= 126 else c)
    return ''.join(out)

def _shift_offset(t, probe=8000):
    """One uniform offset in -40..+40 that turns >=8 tokens into form vocabulary
    and beats the undecoded count 3x. Anything less is coincidence, not a font."""
    head = t[:probe]
    base = len(_FORMWORD.findall(head))
    best_off, best_n = 0, 0
    for off in range(-40, 41):
        if off == 0:
            continue
        n = len(_FORMWORD.findall(_shift(head, off)))
        if n > best_n:
            best_off, best_n = off, n
    return best_off if (best_n >= 8 and best_n >= 3 * base + 5) else 0

def repair_shifted_labels(t):
    """Decode a uniformly shift-encoded form's LABELS, leaving values untouched.
    A token is decoded ONLY when decoding raises its form-word count, so
    "Services" is never turned into "pervices" and "AFO" / "150000" /
    "83-4358180" are left exactly as printed. Returns (text, tokens_decoded).

    Measured over the 399-file corpus: fires on 4 files, all applications, all
    offset +29, 0 of 298 statements."""
    off = _shift_offset(t)
    if not off:
        return t, 0
    out, n = [], 0
    for tok in re.split(r'(\s+)', t):
        if not tok.strip():
            out.append(tok)
            continue
        d = _shift(tok, off)
        if len(_FORMWORD.findall(d)) > len(_FORMWORD.findall(tok)):
            # the form's SPACE glyph is shifted too (0x20-29 = 0x03), so the
            # label arrives as "Business\x03Legal\x03Name" — control bytes back
            # to spaces, then split any leftover camel case
            d = re.sub(r'[\x00-\x1f]', ' ', d)
            out.append(re.sub(r'(?<=[a-z])(?=[A-Z])', ' ', d))
            n += 1
        else:
            out.append(tok)
    return ''.join(out), n

_APP_KEYS = ('business', 'industry', 'state', 'fico', 'start_date', 'requested')

def _app_fields_read(t):
    try:
        a = parse_app(t)
    except Exception:
        return 0
    return sum(1 for k in _APP_KEYS if a.get(k))

def _ocr_document(pdf):
    """Read the page as a picture; an application gets the form-tuned pass too
    (see the v3.7.9 note in extract_text)."""
    ocr = _ocr(pdf)
    if ocr and app_signals(ocr):
        ocr_form = _ocr(pdf, psm='3')
        if ocr_form and _form_label_count(ocr_form) > _form_label_count(ocr):
            ocr = ocr_form
    return ocr

def app_second_look(pdf, t):
    """-> (text, True) when reading an application as a picture finds more of
    its answers than its text layer gave, else (t, None).

    v3.9.1, Southern Rock 2026-12-23: the PDF draws its labels in a font
    shifted by 29 and the typed answers in fonts with no letter map at all.
    repair_shifted_labels() rescued the labels, so the file passed as readable
    and as an application, and every answer on it came back blank."""
    if not t or not is_application(t) or _app_fields_read(t) > 2:
        return t, None
    ocr = _ocr_document(pdf)
    if ocr and is_application(ocr) and _app_fields_read(ocr) > _app_fields_read(t):
        return ocr, True
    return t, None

def extract_text(pdf):
    """Return (text, used_ocr). Chooses by QUALITY, never by length (v1 bug: a long
    garbage font layer beat short clean OCR and silently destroyed whole deals)."""
    t = _pdftotext(pdf)
    if _looks_gibberish(t):
        # the shift probe only runs on text we were about to throw away, so it
        # costs nothing on the 387 clean corpus files (2.2s total on the 12 that
        # reach it) and can never change a file that already reads cleanly
        t2, ndec = repair_shifted_labels(t)
        if ndec:
            t = t2
    if not _looks_gibberish(t):
        t2, seen = app_second_look(pdf, t)
        return t2, bool(seen)
    ocr = _ocr_document(pdf)
    # v3.7.9 — scanned APPLICATIONS get a second OCR pass in auto-layout mode.
    # The statement-tuned single-block mode (psm 6) drops whole lines from
    # multi-column forms: on the Ruby Capital application it lost the entire
    # "City / State / Zip" row (so the deal had no state) and misread the
    # legal name's "LLC" as "LLO" (Suburban Contractors, Paulie 2026-08-20).
    # Auto layout reads forms correctly but scrambles statement tables, so it
    # only runs when the first pass already looks like an application, and the
    # richer text (more form labels recognized) wins. Applications are 1-3
    # pages — the extra pass costs a second or two, statements never pay it.
    if ocr and _quality(ocr) > _quality(t):
        return ocr, True
    # v3.7.0: pdftotext came back empty OR gibberish and OCR produced nothing
    # usable — attempt a qpdf structural repair before declaring the file
    # unreadable, then retry each engine exactly once (the 15d67dc5
    # corrupt-flate application fixture: pdftotext yields 1 byte AND pdftoppm
    # dies, so OCR is empty too). Reaching this line already means
    # _looks_gibberish(t) was True — a clean text layer returned above — so
    # the only extra gate needed is "OCR failed/empty as well"; a good clean
    # PDF can never get here and never invokes qpdf.
    if not ocr or len(ocr.strip()) < 50:
        rep = _qpdf_repair(pdf)
        if rep:
            try:
                t2 = _pdftotext(rep)
                if not _looks_gibberish(t2):
                    return t2, False
                ocr2 = _ocr(rep)
                if ocr2 and _quality(ocr2) > max(_quality(t2), _quality(t)):
                    return ocr2, True
                if t2 and len(t2.strip()) >= 50:
                    return t2, False
            finally:
                try:
                    os.unlink(rep)
                except OSError:
                    pass
    return t, False

# ================================== helpers ==================================
# sign-preserving: handles  -$1,234.56   $-1,234.56   1,234.56-   (1,234.56)
_NUM = r'\(?-?\$?-?[\d,]+\.\d{2}\)?-?'
AMT = re.compile(_NUM)

def _f(s):
    """Parse a money token, PRESERVING sign. v1 stripped '-' and turned overdrafts positive."""
    if s is None:
        return None
    s = str(s).strip()
    if s == '':
        return None
    neg = s.startswith('(') and s.endswith(')')
    if s.endswith('-'):
        neg = True
    if '-' in s:
        neg = True
    s = s.replace('(', '').replace(')', '').replace('$', '').replace(',', '').replace('-', '').replace(' ', '')
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    # v3.7.6 ceiling — thomas cameron trucking parsed a reference-number
    # token as a $2.5 × 10^19 "deposit" (empty description). No MCA statement
    # prints a nine-digit dollar figure; a token past the ceiling is not money.
    if abs(v) > 99_999_999.99:
        return None
    return -v if neg else v

def _sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()

HEADER_CHARS = 2500   # issuer identity lives at the top of page 1

# ============================== bank detection ==============================
BANK_SIGNATURES = [
    ('chase',       [r'chase\.com', r'jpmorgan chase bank', r'chase performance business', r'\*start\*deposits and additions']),
    ('wells_fargo', [r'wellsfargo\.com', r'wells fargo bank, n\.a', r'wells fargo combined statement']),
    ('bofa',        [r'bankofamerica\.com', r'bank of america, n\.a', r'bank of america\b.{0,40}business advantage']),
    ('amex_online', [r'american express', r'total credits this period']),
    ('comerica',    [r'comerica\.com', r'comerica bank\b.{0,30}(statement|p\.?o\.? box)', r'^\s*comerica']),
    ('pnc',         [r'pnc\.com', r'pnc bank,? n\.?a', r'business checking\b.{0,20}pnc']),
    ('bmo',         [r'bmo harris', r'bmo\.com', r'bmo simple business']),
    ('southern',    [r'bankwithsouthern', r'southern bank\b']),
    # v3.3.0: Truist detects from its own header ("Truist.com", "(844) 4TRUIST").
    # Without this, the last-resort whole-doc scan matched a counterparty line
    # ("ACH ... AMERICAN EXPRESS ...") and ran the wrong parser on Prime Scape.
    ('truist',      [r'truist\.com', r'4truist', r'\btruist\b']),
    # v3.7.0: M&T detects from its own product line ("M&T SIMPLE CHECKING FOR
    # BUSINESS" — the A&M Garage fixture); parsed by _generic like community.
    ('mt',          [r'm&t bank', r'mtb\.com', r'm&t simple checking']),
]

# v3.9.0 - a card-settlement row is not the bank's name. Whitehall Hotel banks at
# a community bank; its page 1 lists "SETTLEMENT AMERICAN EXPRESS 4,091.17" as a
# deposit, which matched the Amex signature, ran the Amex reader on it and
# published "$0" for every month. The same trap has now hit three layouts, so
# "American Express" only counts on a line that is not a transaction row.
_AMEX_WORD = re.compile(r'(?i)american express')
_TXN_CONTEXT = re.compile(
    r'(?i)^\s*\d{1,2}[/-]\d{1,2}\b|\b(?:settlement|pymt|proc|axp|trace|ach|des:|indn|'
    r'payment|merchant|deposit|transfer|chg\s*backs?|collection)\b|#-|\d[\d,]*\.\d{2}')

def _amex_named(region):
    return any(_AMEX_WORD.search(ln) and not _TXN_CONTEXT.search(ln)
               for ln in region.split('\n'))

def detect_bank(t):
    """Detect the ISSUER from the header region only. v1 scanned the whole document
    and matched counterparty names in transaction lines (an Amex statement mentioning
    'COMERICA BANK' as a wire counterparty was parsed as Comerica -> 271% revenue error)."""
    head = t[:HEADER_CHARS].lower()
    for bank, pats in BANK_SIGNATURES:
        for p in pats:
            if p == r'american express':
                if _amex_named(head):
                    return bank
                continue
            if re.search(p, head, re.M):
                return bank
    # structural fallbacks (whole doc, but these strings are issuer-only formatting)
    if '*start*deposits and additions' in t:
        return 'chase'
    if re.search(r'\d+\s+Credit\(s\) This Period', t):
        return 'southern'
    if re.search(r'Total Credits This Period', t):
        return 'amex_online'
    if re.search(r'\d+\s+Deposits\s*/\s*Credits', t) and re.search(r'(?i)Ave(?:rage)? (?:Ledger|Collected)', t):
        return 'community'
    # v3.7.0: community-bank structural signature — Maine's bank name exists
    # ONLY in the logo image, so the text has no name to match; the box title
    # is issuer-printed formatting, never a counterparty mention
    if re.search(r'(?i)summary of activity since your last statement', t):
        return 'community'
    low = t.lower()
    for bank, pats in BANK_SIGNATURES:          # last resort: anywhere
        for p in pats:
            if p == r'american express':
                if _amex_named(low):
                    return bank
                continue
            if re.search(p, low, re.M):
                return bank
    return 'generic'

# v3.9.0 - the bank's own printed name, for the screen. None when the statement
# never prints it in one of these two places: a guess is worse than a blank.
_BANK_NAME_PATS = (
    re.compile(r'(?im)thank you for banking with\s+([A-Z][A-Za-z&.,\' ]{3,48}?)\s*$'),
    re.compile(r'(?im)account transactions\s*-\s*([A-Z][A-Za-z&.,\' ]{3,48}?)\s*$'),
)
_BANK_LABELS = {'chase': 'Chase', 'wells_fargo': 'Wells Fargo', 'bofa': 'Bank of America',
                'amex_online': 'American Express', 'comerica': 'Comerica', 'pnc': 'PNC',
                'bmo': 'BMO', 'southern': 'Southern Bank', 'truist': 'Truist', 'mt': 'M&T Bank'}

def bank_name(text, bank=None):
    if bank in _BANK_LABELS:
        return _BANK_LABELS[bank]
    for p in _BANK_NAME_PATS:
        m = p.search(text or '')
        if m:
            return m.group(1).strip(' .,').title()
    return None

# v3.9.0 - Paulie's rule: an online-only bank is his call, not an automatic yes.
# Header only, and never on a transaction row ("TRANSFER BLUEVINE 500.00").
_ONLINE_ONLY = re.compile(
    r'(?i)\b(bluevine|mercury\.com|mercury technologies|novo platform|banknovo|novo\.co|'
    r'relayfi|relay financial|lili\.co|lili bank|northone|chime|varo|current\.com|'
    r'found\.com|grasshopper bank|ally bank|sofi|brex|rho technologies|square checking|'
    r'american express national bank|cash app)\b|^\s*(mercury|novo|relay|lili|found)\s*$')

def online_only_bank(text):
    for ln in str(text or '')[:HEADER_CHARS].split('\n'):
        m = _ONLINE_ONLY.search(ln)
        if m and not _TXN_CONTEXT.search(ln):
            return True
    return False

# ============================ account number (last4) ============================
def last4(text):
    """Issuer account patterns FIRST, header region preferred. v1 tried a bare
    X{3,}(\\d{4}) mask first and grabbed counterparty/card numbers out of the
    transaction body, splitting one account into three."""
    issuer = [
        r'(?i)account\s*(?:number|no\.?|#)\s*[:\s#]*X*[\*\.]*(\d{4})\b',
        r'(?i)account\s+ending\s*[:\s\*]*(\d{4})',
        r'(?i)primary\s+account\s+number\s*:\s*[\d-]*?(\d{4})\b',
        r'(?i)customer\s+number\s*:\s*X*(\d{4})',
        r'(?i)account\s*(?:number|no\.?|#)\s*[:\s#]*(\d[\d-]{4,})',
        # v3.9.0 - "ACCOUNT # @XXXX@03026" (Whitehall Hotel): the mask carries
        # @ signs and MORE than four digits follow it. Unread, each upload
        # became its own account, so one account showed as seven.
        r'(?i)account\s*(?:number|no\.?|#)\s*[:\s#]*[@*.]*X{2,}[@*.X-]*(\d{4,17})\b',
    ]
    for region in (text[:HEADER_CHARS], text):
        for p in issuer:
            m = re.search(p, region)
            if m:
                d = re.sub(r'\D', '', m.group(1))
                if len(d) >= 4:
                    return d[-4:]
    # v3.7.3 item 1a — the Chase-for-Business portal export prints the account
    # as "Overview / Account: BUS COMPLETE CHK (...8005)" (mtd44): a dotted
    # mask inside parens, never a bare number. The dots are what make the form
    # safe — a phone number or zip in parens has none — and an account-context
    # word (Account:/Acct/CHK/checking/savings) must sit on the same line so a
    # card mask in the transaction body ("4448 (...6863)") can never win.
    # Header region first, same policy as the issuer loop above.
    for region in (text[:HEADER_CHARS], text):
        m = re.search(r'(?i)\b(?:account|acct|chk|checking|savings)\b[^\n(]{0,40}'
                      r'\(\s*\.{2,3}\s*(\d{4})\s*\)', region)
        if m:
            return m.group(1)
    # v3.7.0 issuer forms, header region only (the body is full of
    # counterparty numbers — "PAYPAL ... ACCT 888-635-5144" must never win):
    # "Acct 6711001344" (Maine) ...
    m = re.search(r'(?i)\bAcct\.?\s*#?\s*(\d{6,})', text[:HEADER_CHARS])
    if m:
        return m.group(1)[-4:]
    # v3.7.4 — STCU prints "BUSINESS FREEDOM CHECKING - 2004706327": the
    # account TYPE, a dash, then the bare number. Header region only, and the
    # account-type word is mandatory, so "MEMBER NUMBER 769777", phone
    # numbers, and statement-period date ranges can never win. Missing this
    # split one Okanogan account into four unlabeled ones (Paulie 2026-08-18).
    # v3.7.6: dash-REQUIRED form first (keeps the primary-account choice
    # stable on combined statements — Precision Roofing lists "BUSINESS VALUE
    # 200 CHECKING 1000197819997" above "TRUIST DYNAMIC … - 1340025801147"
    # and the dashless form must not steal the pick), then dashless as a
    # fallback for Truist "TRUIST SIMPLE BUSINESS CHECKING 0005252090772"
    # (39 corpus statements carried no account number at all).
    for pat in (r'(?i)\b(?:checking|savings|money\s*market|share)\s*[-–—]\s*'
                r'(?:preferred\s+tier\s+)?(\d{6,17})\b',
                r'(?i)\b(?:checking|savings|money\s*market|share)\s+'
                r'(\d{6,17})\b'):
        m = re.search(pat, text[:HEADER_CHARS])
        if m:
            return m.group(1)[-4:]
    # ... and the two-line "ACCOUNT NUMBER" table header — M&T prints the
    # label in a header cell and the number on the LINE AFTER it
    lines = text.split('\n')
    for i, ln in enumerate(lines[:150]):
        if re.search(r'(?i)\baccount\s+number\b', ln):
            for nx in lines[i + 1:i + 3]:
                m2 = re.search(r'\b(\d{7,})\b', nx)
                if m2:
                    return m2.group(1)[-4:]
            break
    # v3.9.0: every digit after the mask, then the last four - "XXXX04471" used
    # to answer 0447
    m = re.search(r'(?i)X{3,}(\d{4,})', text[:HEADER_CHARS])   # masked, header only
    if m:
        return m.group(1)[-4:]
    return None

# ======================= statement period (from the document) =======================
MON = ['', 'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
MIDX = {m.lower(): i for i, m in enumerate(MON) if m}
_MW = r'(January|February|March|April|May|June|July|August|September|October|November|December)'

# full-or-abbreviated month word. NO leading \b on purpose: pdftotext glues the
# separator to the month ("July 30, 2025 throughAugust 31, 2025" — ART IN GOLD
# CUSTOM / 8.pdf, Chase). The mandatory "\s+DD ... YYYY" suffix is the real
# guard against matching a month abbreviation inside an ordinary word.
_MWA = (r'(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|'
        r'Jul(?:y)?|Aug(?:ust)?|Sept?(?:ember)?|Oct(?:ober)?|Nov(?:ember)?|'
        r'Dec(?:ember)?)\.?')

# Wells Fargo ships a Spanish-language statement for es-US customers; the only
# period marker on it is "31 de octubre de 2025" (jjd general services corp).
_ES_MON = {'enero': 1, 'febrero': 2, 'marzo': 3, 'abril': 4, 'mayo': 5,
           'junio': 6, 'julio': 7, 'agosto': 8, 'septiembre': 9, 'setiembre': 9,
           'octubre': 10, 'noviembre': 11, 'diciembre': 12}
_ES_RE = (r'(?i)\b(\d{1,2})\s+de\s+(enero|febrero|marzo|abril|mayo|junio|julio|'
          r'agosto|septiembre|setiembre|octubre|noviembre|diciembre)\s+de\s+(\d{4})\b')

# numeric range. (?i) is load-bearing: BMO/dunns creek print "10/01/25 TO
# 10/31/25" in caps and the case-sensitive v3.7.0 pattern never matched them.
# The [/-] class catches "10-01-2025" (rolling along llc).
_NUMRANGE = (r'(?i)\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\s*'
             r'(?:thru|through|to|-|–|—)\s*'
             r'(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b')

# month-name range. "\s*,?\s*" tolerates "October 1 , 2025" (Benchmark
# Properties, feel good shop) and "Oct 01 2025" with no comma at all (ARTECH).
_MONRANGE = (r'(?i)' + _MWA + r'\s+(\d{1,2})\s*,?\s*(\d{4,6})\s*'
             r'(?:through|thru|to|-|–|—)\s*' + _MWA +
             r'\s+(\d{1,2})\s*,?\s*(\d{4,6})')

# month-name range that prints the year ONCE, at the end: Citi's address block
# reads "Statement Period / Jan 1 - Jan 31, 2025" (Oluwadara Dental Corporation,
# all four statements). _MONRANGE requires a year on BOTH halves, so it never
# matched this, and the file fell through to a wide date sweep that picked up
# "Effective February 28, 2025, Citi's wire transfer service..." — publishing
# the January statement as February and the February one as January.
_MONRANGE_1Y = (r'(?i)' + _MWA + r'\s+(\d{1,2})\s*(?:-|–|—|to|thru|through)\s*'
                + _MWA + r'\s+(\d{1,2})\s*,\s*(\d{4})')

# Chase ships the same statement in Spanish and prints the cycle on line 1 as
# "Enero 01, 2025 a Enero 31, 2025" (Your Time to Travel / 01-2025 1379.pdf,
# Tramites De Inmigracion Usa Corp / March 2025.pdf). Without this pattern the
# only Spanish date the parser could see was the Zelle policy notice buried on
# page 2 ("a partir del 23 de marzo de 2025"), so a JANUARY statement was
# published as March and the deal lost a month (3 statements -> 2).
_ES_MW = (r'(enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|'
          r'setiembre|octubre|noviembre|diciembre)')
_ES_MONRANGE = (r'(?i)\b' + _ES_MW + r'\s+(\d{1,2})\s*,?\s*(\d{4})\s*'
                r'(?:a|al|hasta|-|–|—)\s+' + _ES_MW + r'\s+(\d{1,2})\s*,?\s*(\d{4})')

# ---- notice / disclosure prose guard (v3.7.x) --------------------------------
# Banks print DATES THAT ARE NOT THE CYCLE all over page 1-2: fee-change
# notices, policy effective dates, and — on Citi — a SERVICE CHARGE SUMMARY for
# the PREVIOUS month. Every one of those reads like a period to a bare date
# regex. Real cases this catches:
#   * "SERVICE CHARGE SUMMARY FROM JANUARY 1, 2025 THRU JANUARY 31, 2025" on
#     Oluwadara's FEBRUARY statement (and Oct-on-Nov, Feb-on-Mar)
#   * "Effective February 28, 2025, Citi's wire transfer service..." on
#     Oluwadara's JANUARY statement
#   * "actualizaremos nuestras politicas el 23 de marzo de 2025" (Chase es-US,
#     Your Time to Travel's JANUARY statement)
# The cue words are matched in the ~220 characters IMMEDIATELY BEFORE the date,
# so a labeled field ("Statement Period", "Ending Balance as of") is never hit.
_NOTICE_CUE = re.compile(
    r'(?i)(service\s+charge\s+summary\s+from|interest\s+charge\s+calculation|'
    r'\beffective\s|a\s+partir\s+del|entrar[aá]n?\s+en\s+vigor|\ben\s+vigor\b|'
    r'actualizaremos|nuestras\s+pol|pol[ií]ticas?\s|'
    r'\bwe\s+(?:will|are|will\s+be)\b|will\s+(?:no\s+longer|be\s+charged|'
    r'begin\s+charging|change|increase)|suggestions\s+and\s+recommendations|'
    r'important\s+(?:information|changes?|notice)|changes?\s+to\s+your\s+account)')
# a date sitting in a RUN OF PROSE is a sentence, not a field. Statement header
# cells are short and space-padded, so a 200-char window ahead of a real period
# field never carries this many lowercase words (measured across both corpora).
_PROSE_WORD = re.compile(r'\b[a-z]{3,}\b')
# a PDF whose font encoding renders '0' as '!' (SHRIJI LLC's February BoA
# statement: "Febr&ary 1, 2!25"). Three or more digit-adjacent '!' is a font
# defect, never punctuation.
# counted, not chained with .* — a backtracking scan of 6,000 characters is how
# ACCT_BREAK cost 8 seconds of a 10-second analyze()
_GLYPH_TOK = re.compile(r'\d![\d,]|[\d,]!\d')

def _in_notice(T, pos, look=220, prose=True):
    """True when the date at `pos` sits inside notice/disclosure prose rather
    than in a labeled statement field. `prose=False` drops the word-density
    test and keeps only the explicit cues — used by the LABEL-anchored
    branches, where a chatty header ("For questions about your Statement or
    Account, please contact your local branch at:" — BUFFALO TRACE VET) sits
    right above a perfectly good "Statement Dates 1/01/25 thru 2/02/25"."""
    back = T[max(0, pos - look):pos]
    if _NOTICE_CUE.search(back):
        return True
    return prose and len(_PROSE_WORD.findall(back)) >= 14

def _first_clean(pat, T, flags=0, prose=True):
    """First match of `pat` in `T` that is NOT inside notice prose."""
    for m in re.finditer(pat, T, flags):
        if not _in_notice(T, m.start(), prose=prose):
            return m
    return None

def _mi(word):
    """month word (full or abbreviated, with or without a trailing dot) -> 1..12"""
    return MIDX[word.lower().strip('.')[:3]]

def _yr(tok):
    """v3.7.x: a redaction/overlay layer can glue an extra pair of digits onto
    the year — POWERHOUSE GYM EAST FISHKILL / 9.pdf line 1 reads "September 01,
    202025 through September 29, 202025" (its account number renders as
    00000030229102025 for the same reason). Reading \\d{4} off the FRONT gives
    2020 and files the month five years early, quietly breaking the
    consecutive-month checks. The true year is always the LAST four digits."""
    return int(str(tok)[-4:])

def _mk(mi, yr, day=None):
    yr = int(yr)
    yr = 2000 + yr if yr < 100 else yr
    mi = int(mi)
    if not 1 <= mi <= 12:                       # v1 crashed with IndexError here
        return None
    return dict(key=yr * 100 + mi, label=f"{MON[mi]} {yr}", year=yr, month=mi, day=day)

def _dominant_month(start, end):
    """(year, month) of the calendar month that owns the most days of
    [start, end]. Ties keep the END month, so Chase's "February 28 through
    March 31" stays March. Returns None for a window that is missing/inverted
    or longer than ~2 months (not a monthly cycle)."""
    try:
        s = _dt.date(start['year'], start['month'], start.get('day') or 1)
        e = _dt.date(end['year'], end['month'], end.get('day') or 28)
    except (ValueError, KeyError, TypeError):
        return None
    if not (0 < (e - s).days < 70):
        return None
    tally, d = {}, s
    while d <= e:
        tally[(d.year, d.month)] = tally.get((d.year, d.month), 0) + 1
        d += _dt.timedelta(days=1)
    return max(tally.items(), key=lambda kv: (kv[1], kv[0] == (e.year, e.month)))[0]

# ---- last-resort period inference from the statement's own ledger rows ----
# v3.7.x FIX 16 — the indent cap was 12 spaces, which reads as "the date is the
# first column". It is — but pdftotext -layout indents a narrow ledger by
# whatever the page margin is: Edgetek Hockey's Fifth Third rows start at
# column 56 ("                    ...    01/03   1003 Square Inc   $1,298.06").
# What matters is that the date is the FIRST TOKEN on the line, so the cap is
# now just "leading whitespace"; the ^ anchor still keeps mid-line dates
# (ACH "DESC DATE:231031") out.
_ROW_DATE = re.compile(r'(?m)^[ \t]*(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?\b')
# v3.7.3 item 1b — capture the row's own 4-digit year when the layout prints
# one ("Aug 14, 2026 FEDWIRE ..." — the Chase portal export): without it the
# year fell back to a header-region sweep that had nothing to find on a
# portal print with no dated header.
_MON_ROW = re.compile(r'(?im)^[ \t]*' + _MWA + r'\s+(\d{1,2})(?:\s*,\s*(\d{4}))?\b')
_MONEY = re.compile(r'\d[\d,]*\.\d{2}\b')
# v3.7.3 item 1b — day-grouped portal tables (Chase for Business): the date
# prints ONLY on the first row of each day, so counting dated lines alone
# under-weights every busy day (mtd44: 9 Aug lines vs 8 Jul lines = 53%
# dominance and no month, while the transactions are 2:1 August). Recognized
# by the table's own header; an undated line only counts when it looks like a
# transaction FIRST line — a $-amount followed by a $-running-balance.
_DAYGRP_HDR = re.compile(r'(?im)^\s*Date\s+Description\s+Type\s+Amount\s+Balance\s*$')
_AMT_BAL_TAIL = re.compile(r'[-−(]?\s?\$\s?-?[\d,]+\.\d{2}\)?\s+-?\$\s?-?[\d,]+\.\d{2}\s*$')

def infer_period_from_rows(text, min_rows=8, dominance=0.60):
    """Derive the cycle month from the statement's own transaction rows.

    A row counts only if it (a) STARTS with a date column — the universal
    ledger layout, which keeps ACH descriptors like "DESC DATE:231031" out —
    and (b) carries a money token on the SAME line, which keeps page furniture
    out (without the money gate, triangle tidy partners llc / 10.pdf reads as
    November: 26 pages of a "11/1/25, 9:29 AM" portal print header).

    Returns a _mk() dict with day=None and ['inferred']=True, or None.
    Validated as an oracle against every corpus statement whose period the
    parser DOES read: 255 agree, 0 disagree, 43 declined.
    """
    counts, yr_on_row = {}, {}
    # v3.7.3 item 1b — day-grouped layouts (see _DAYGRP_HDR above): each
    # undated transaction first-line votes for the day-group it sits in
    day_grouped = bool(_DAYGRP_HDR.search(text))
    cur_mo = None
    for ln in text.split('\n'):
        if not _MONEY.search(ln):
            continue
        m = _ROW_DATE.match(ln)
        if m:
            mo, dy = int(m.group(1)), int(m.group(2))
            if not (1 <= mo <= 12 and 1 <= dy <= 31):
                continue
            counts[mo] = counts.get(mo, 0) + 1
            cur_mo = mo
            if m.group(3) and len(m.group(3)) == 4:       # 4-digit row year only
                y = int(m.group(3))
                yr_on_row.setdefault(mo, {})
                yr_on_row[mo][y] = yr_on_row[mo].get(y, 0) + 1
            continue
        m = _MON_ROW.match(ln)
        if m:
            mo = _mi(m.group(1))
            counts[mo] = counts.get(mo, 0) + 1
            cur_mo = mo
            if m.group(3):                                # row-printed year
                yr_on_row.setdefault(mo, {})
                yr_on_row[mo][int(m.group(3))] = yr_on_row[mo].get(int(m.group(3)), 0) + 1
            continue
        if day_grouped and cur_mo is not None and _AMT_BAL_TAIL.search(ln):
            counts[cur_mo] = counts.get(cur_mo, 0) + 1
    total = sum(counts.values())
    if total < min_rows:
        return None
    mo, n = max(counts.items(), key=lambda kv: kv[1])
    if n / total < dominance:            # a statement is ONE calendar month;
        return None                      # a 45/55 split means we read noise
    if yr_on_row.get(mo):
        yr = max(yr_on_row[mo].items(), key=lambda kv: kv[1])[0]
    else:
        now = _dt.date.today().year
        uniq = {}
        # HEADER REGION ONLY: the body is full of check numbers ("2045") and
        # reference ids that read as bogus years (Aug 2028 / Sep 2045 in test)
        for y in re.findall(r'\b(20[0-9]\d)(?!\d)', text[:2500]):
            y = int(y)
            if now - 6 <= y <= now + 1:
                uniq[y] = uniq.get(y, 0) + 1
        if not uniq:
            return None
        yr = max(uniq.items(), key=lambda kv: kv[1])[0]
        if len(uniq) > 1:
            top = sorted(uniq.values(), reverse=True)
            if top[1] > top[0] * 0.5:    # ambiguous year -> refuse to guess
                return None
    d = _mk(mo, yr)
    if d:
        d['inferred'] = True
    return d

def period_of(text):
    """(period_start, period_end, is_partial). Read from the statement's own text.

    v3.7.x: the `end` dict now carries ['confidence'] and ['source'] so callers
    can tell WHAT the month label is worth:
      'labeled'  — read off a printed period field/range (Statement Period, a
                   through-range, a labeled begin/end pair, the summary box)
      'weak'     — a single bare header date, which on some banks is the PRINT
                   date and not the cycle at all (artius llc / 9.pdf prints
                   "Statement Date: 10/02/25" on a SEPTEMBER statement)
      'inferred' — no period field anywhere; the month came from the
                   statement's own ledger rows (infer_period_from_rows)
    Nothing downstream is required to read them, but a 'weak' label is the one
    that must never be trusted over the statement's own transactions.
    """
    T = text[:6000]
    start = end = None
    conf = src = None
    # "February 28, 2026 through March 31, 2026"
    # v3.7.x FIX 1 — three independent defects, all measured on the 99-deal
    # corpus: (a) no (?i), so "Thru" never matched (Benchmark Properties,
    # feel good shop); (b) full-month-only, so "Oct 01 2025-Oct 31 2025"
    # (ARTECH INDUSTRIES) and "Oct. 1, 2025 - Oct. 31, 2025" (Acquit
    # Bailbonds) never matched; (c) "(\d{1,2}),?" disallowed the space before
    # the comma in "October 1 , 2025". 17 files gained a period.
    # v3.7.x FIX 13 — skip a range that sits in notice prose. This branch is a
    # free-floating scan (no label anchors it), so on Citi it matched "SERVICE
    # CHARGE SUMMARY FROM JANUARY 1, 2025 THRU JANUARY 31, 2025" — the fee
    # window of the PREVIOUS cycle — and published Oluwadara Dental's FEBRUARY
    # statement as January (same defect on its Nov and Mar statements).
    m = _first_clean(_MONRANGE, T)
    if m:
        start = _mk(_mi(m.group(1)), _yr(m.group(3)), int(m.group(2)))
        end = _mk(_mi(m.group(4)), _yr(m.group(6)), int(m.group(5)))
        conf, src = 'labeled', 'monrange'
    if not end:
        # v3.7.x FIX 13 — the same range in Spanish: Chase es-US prints
        # "Enero 01, 2025 a Enero 31, 2025" as line 1 of the statement.
        m = _first_clean(_ES_MONRANGE, T)
        if m:
            s_mi, e_mi = _ES_MON.get(m.group(1).lower()), _ES_MON.get(m.group(4).lower())
            if s_mi and e_mi:
                start = _mk(s_mi, m.group(3), int(m.group(2)))
                end = _mk(e_mi, m.group(6), int(m.group(5)))
                conf, src = 'labeled', 'es_monrange'
    if not end:
        # "03/01/26 thru 03/31/26"  /  "Date Range 06/27/2026 - 07/28/2026"
        # v3.7.x FIX 2 — the old pattern was case-sensitive, so every uppercase
        # "TO"/"THRU" failed: "10/01/2025 TO 10/31/2025" (dunns creek diesel),
        # "08/01/2025 THRU 08/31/2025" (triangle tidy), BMO's "10/01/25 TO
        # 10/31/25". 11 files gained a period.
        m = _first_clean(_NUMRANGE, T)
        if m:
            start = _mk(m.group(1), m.group(3), int(m.group(2)))
            end = _mk(m.group(4), m.group(6), int(m.group(5)))
            conf, src = 'labeled', 'numrange'
    if not end:
        # v3.7.x FIX 3 — labeled month-name end dates. Adds abbreviated months
        # (US Bank's "Ending Balance on Oct 31, 2025" — Los Angeles Metal
        # Refinishing), "Statement End Date" (ALMA ENERGY GROUP) and the
        # Fiserv "Last statement:" / "This statement:" pair (SRA GLOBAL).
        # ORDER MATTERS: "this statement" must sit above the bare "statement
        # date" alternative, and this whole group must stay above the loose
        # text[:400] branch below or SRA is misread.
        for p in [r'(?i)(?:through|thru)\s+' + _MWA + r'\s+(\d{1,2})\s*,?\s*(\d{4,6})',
                  r'(?i)ending\s*(?:collected\s*)?balance\s*(?:on|as\s*of)\s+' + _MWA + r'\s+(\d{1,2})\s*,?\s*(\d{4,6})',
                  r'(?i)statement\s+(?:end(?:ing)?|closing|cycle\s+end)\s+date\s*:?\s*' + _MWA + r'\s+(\d{1,2})\s*,?\s*(\d{4,6})',
                  r'(?i)this\s+statement\s*:?\s*' + _MWA + r'\s+(\d{1,2})\s*,?\s*(\d{4,6})',
                  r'(?i)statement\s+date\s*:?\s*' + _MWA + r'\s+(\d{1,2})\s*,?\s*(\d{4,6})']:
            # v3.7.x FIX 13 — cue-only notice guard. The first alternative
            # here is a BARE "thru <date>" with no label in front of it, and on
            # Citi that is the tail of "SERVICE CHARGE SUMMARY FROM JANUARY 1,
            # 2025 THRU JANUARY 31, 2025" — the PREVIOUS month's fee window,
            # printed on the February statement.
            m = _first_clean(p, T, prose=False)
            if m:
                end = _mk(_mi(m.group(1)), _yr(m.group(3)), int(m.group(2)))
                conf, src = 'labeled', 'label_mon'
                break
        if end:                                  # matching start, same order
            for p in [r'(?i)statement\s+(?:begin(?:ning)?|start)\s+date\s*:?\s*'
                      + _MWA + r'\s+(\d{1,2})\s*,?\s*(\d{4,6})',
                      r'(?i)last\s+statement\s*:?\s*' + _MWA + r'\s+(\d{1,2})\s*,?\s*(\d{4,6})']:
                ms = re.search(p, T)
                if ms:
                    start = _mk(_mi(ms.group(1)), _yr(ms.group(3)), int(ms.group(2)))
                    break
    if not end:
        # v3.3.0: Truist prints no "statement period" line at all — the cycle end
        # lives on "Your new balance as of 04/30/2026" (verified on Prime Scape).
        # Lowest priority: only fires when every older pattern found nothing.
        # v3.7.x FIX 4 — the single highest-yield character change in the whole
        # period patch is "new balance as of" -> "new\s*balance\s*as\s*of":
        # Truist's PDF has NO space between those words after pdftotext
        # ("Yournewbalance as of 10/31/2025" — BRIAN MASSEY AUTOMOTIVE, All
        # Star Welding). Also: Wells' "Endingcollectedbalance asof 10/26/25"
        # (bequest builders) and the dash-dated, two-line "Statement Start
        # Date: 10-01-2025" / "Statement End Date: 10-31-2025" pair (rolling
        # along llc) that no single range regex can span. 10 files gained.
        for p in [r'(?i)statement\s+(?:ending|date)s?\D{0,10}(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})',
                  r'(?i)statement\s+(?:end(?:ing)?|closing)\s+date\s*:?\s*(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})',
                  r'(?i)ending\s*(?:collected\s*)?balance\s*(?:on|as\s*of)\s*(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})',
                  r'(?i)new\s*balance\s*as\s*of\s*(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})',
                  # v3.7.x FIX 16 — Fifth Third/Evansville prints no period
                  # line, no "Statement Date:" and no box dates; the cycle
                  # lives on the two balance rows, "Previous Statement Balance
                  # 12/31/2024" and "Current Statement Balance 01/31/2025"
                  # (Edgetek Hockey LLC, all three statements). With no period
                  # at all its three months collapsed into period_key 0 and
                  # the deal published NO revenue — $98k/$135k/$202k of
                  # printed deposits, invisible.
                  r'(?i)current\s*statement\s*balance[^\n\d]{0,80}(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})']:
            m = re.search(p, T)
            if m:
                end = _mk(m.group(1), m.group(3), int(m.group(2)))
                conf, src = 'labeled', 'label_num'
                break
        if end:
            for p in [r'(?i)statement\s+(?:begin(?:ning)?|start)\s+date\s*:?\s*(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})',
                      r'(?i)previous\s*balance\s*as\s*of\s*(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})',
                      r'(?i)previous\s*statement\s*balance[^\n\d]{0,80}(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})']:
                ms = re.search(p, T)
                if ms:
                    start = _mk(ms.group(1), ms.group(3), int(ms.group(2)))
                    break
    if not end:
        # v3.7.x FIX 5 — Spanish-language statement (Wells Fargo es-US). On
        # jjd general services corp / 10.pdf the second line of the document is
        # "31 de octubre de 2025" and the only other period marker is
        # "Saldo final al 10/31 (mes/dia)". The "de ... de" frame is unique to
        # a Spanish date, so the false-positive risk is near zero.
        # v3.7.x FIX 13 — _first_clean: on Chase's Spanish statements every
        # "N de <mes> de YYYY" on the page belongs to the Zelle policy notice
        # ("a partir del 23 de marzo de 2025"), never to the cycle.
        m = _first_clean(_ES_RE, T)
        if m:
            end = _mk(_ES_MON[m.group(2).lower()], m.group(3), int(m.group(1)))
            conf, src = 'weak', 'es_date'
    if not end:
        # deliberately still _MW (full-month-only) and NOT _MWA: widening this
        # loose first-400-chars branch is the one change that measurably risks
        # regressions, and no corpus file needs it.
        # v3.7.x FIX 13 — and skip it when the date is inside notice prose.
        m = _first_clean(_MW + r'\s+(\d{1,2}),\s*(\d{4})', text[:400])
        if m:
            end = _mk(MIDX[m.group(1).lower()[:3]], m.group(3), int(m.group(2)))
            conf, src = 'weak', 'loose_head'
    if not end:
        # v3.7.0 (a) box-derived period: Maine prints NO period line at all —
        # the cycle window lives on the box's own "Beginning Balance 5/01/26"
        # / "** Ending Balance 5/31/26" rows (verified on Oxford County Homes)
        boxes = read_summary_box(text)
        if len(boxes) == 1 and boxes[0].get('end_date'):
            bm, bd, by = boxes[0]['end_date']
            end = _mk(bm, by, bd)
            if boxes[0].get('begin_date'):
                sm, sd, sy = boxes[0]['begin_date']
                start = _mk(sm, sy, sd)
            if end:
                conf, src = 'labeled', 'box'
    if not end:
        # v3.7.0 (b) "STATEMENT PERIOD" table header with the range on the
        # same or NEXT line (M&T prints the label in one table cell, the
        # dates in the cell below it)
        # v3.7.x FIX 7 — the inner regexes gain (?i) (BMO's "10/01/25 TO
        # 10/31/25" failed on case alone), the label set gains "month|cycle",
        # and two new sub-branches handle (i) US Bank, which prints the range
        # down a narrow right-hand column with "1010101010..." barcode rows
        # interleaved between the two dates (Los Angeles Metal Refinishing),
        # and (ii) the day-less "Statement Month" / "October 2025" form, where
        # no day appears anywhere in the document (C-Guy Industries).
        mp = re.search(r'(?i)statement\s+(?:period|month|cycle)', T)
        if mp:
            win = T[mp.end():mp.end() + 200]
            m = re.search(_NUMRANGE, win)
            if m:
                start = _mk(m.group(1), m.group(3), int(m.group(2)))
                end = _mk(m.group(4), m.group(6), int(m.group(5)))
            else:
                m = re.search(_MONRANGE, win)
                if m:
                    start = _mk(_mi(m.group(1)), _yr(m.group(3)), int(m.group(2)))
                    end = _mk(_mi(m.group(4)), _yr(m.group(6)), int(m.group(5)))
                else:
                    # v3.7.x FIX 13 — Citi prints the labeled cycle with ONE
                    # year, at the end: "Statement Period / Jan 1 - Jan 31,
                    # 2025" (Oluwadara Dental). It must be read BEFORE the wide
                    # sweep below, which used to reach past the label into the
                    # page's fee-change notice. A range that runs backwards
                    # ("Dec 26 - Jan 25, 2025") started in the prior year.
                    m1 = re.search(_MONRANGE_1Y, win)
                    if m1:
                        smi, emi, y = _mi(m1.group(1)), _mi(m1.group(3)), int(m1.group(5))
                        start = _mk(smi, y - 1 if smi > emi else y, int(m1.group(2)))
                        end = _mk(emi, y, int(m1.group(4)))
                win2 = T[mp.end():mp.end() + 900]
                if not end:
                    # v3.7.x FIX 13 — the wide sweep is the loosest read in the
                    # whole function (900 characters of anything), so notice
                    # dates are excluded here explicitly: on Oluwadara's
                    # JANUARY statement it swept up "Effective February 28,
                    # 2025, Citi's wire transfer service..." as the cycle end
                    # and published January as February.
                    ds = [mm for mm in re.finditer(_MWA + r'\s+(\d{1,2})\s*,\s*(\d{4})',
                                                   win2, re.I)
                          if not _in_notice(win2, mm.start())]
                    if len(ds) >= 2:
                        start = _mk(_mi(ds[0].group(1)), ds[0].group(3), int(ds[0].group(2)))
                        end = _mk(_mi(ds[-1].group(1)), ds[-1].group(3), int(ds[-1].group(2)))
                    elif len(ds) == 1:
                        end = _mk(_mi(ds[0].group(1)), ds[0].group(3), int(ds[0].group(2)))
                    else:
                        m = re.search(_MWA + r'\s+(\d{4})\b', win, re.I)
                        if m:
                            end = _mk(_mi(m.group(1)), m.group(2))
            if end:
                conf, src = 'labeled', 'stmt_period'
    if not end:
        # v3.7.x FIX 8 — two-line label table: the label sits in one table cell
        # and the date on the line BELOW it. J&j heating and air / 10.pdf reads
        # "221 S Rutgers Ave   Statement Date   Account #" then, on the next
        # line, "Oak Ridge, TN 37831   10/31/25   XXXXXX7580". Same shape as
        # the two-line ACCOUNT NUMBER reader above. The label line must carry
        # no date of its own, only the next 2 lines are read, only the first 80
        # lines are scanned, and this runs second-to-last — so a bank that
        # prints the label directly above the ledger cannot hijack it.
        lines = text.split('\n')
        for i, ln in enumerate(lines[:80]):
            if re.search(r'(?i)\bstatement\s+(?:date|period|ending)\b', ln) and \
               not re.search(r'\d{1,2}[/-]\d{1,2}[/-]\d{2,4}', ln):
                for nx in lines[i + 1:i + 3]:
                    m2 = re.search(r'\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b', nx)
                    if m2:
                        end = _mk(m2.group(1), m2.group(3), int(m2.group(2)))
                        conf, src = 'weak', 'twoline'
                        break
                if end:
                    break
    if not end:
        # v3.7.0 (c) LAST resort: the bare "Date:  MM/DD/YYYY" statement-date
        # header (Maine prints one) — an end-month hint only
        m = re.search(r'(?im)^\s*date:\s*(\d{1,2})/(\d{1,2})/(\d{2,4})\s*$', T)
        if m:
            end = _mk(m.group(1), m.group(3), int(m.group(2)))
            conf, src = 'weak', 'bare_date'
    if not end and len(_GLYPH_TOK.findall(T)) >= 3:
        # v3.7.x FIX 17 — a broken font encoding, not a broken statement.
        # SHRIJI LLC's February BoA PDF renders '0' as '!' and 'u' as '&':
        # "-or Febr&ary 1, 2!25 to Febr&ary 28, 2!25". The money reader already
        # decodes the digits ($280,065.45 comes out right), but the period read
        # nothing at all, so a $280k month was published with NO date. Only the
        # two substitutions needed are applied, only to a COPY used for dates,
        # and only when the '!'-for-zero signature is actually present.
        rep = T.replace('!', '0').replace('&', 'u')
        m = _first_clean(_MONRANGE, rep)
        if m:
            start = _mk(_mi(m.group(1)), _yr(m.group(3)), int(m.group(2)))
            end = _mk(_mi(m.group(4)), _yr(m.group(6)), int(m.group(5)))
            conf, src = 'labeled', 'monrange_glyph'
    if not end:
        # v3.7.x FIX 10 — absolute last resort: infer the month from the
        # statement's own ledger rows. A month with no period at all is the
        # most expensive failure in the app (all three statements collapse
        # into period_key 0 and two get dropped as conflicting duplicates), so
        # a gated guess beats nothing. No corpus file needs this once Fixes
        # 1-8 land; it is the safety net for layouts we have not seen.
        end = infer_period_from_rows(text)
        if end:
            conf, src = 'inferred', 'rows'
    if end:
        # v3.7.x FIX 12 — the bank's own printed summary box outranks a bare
        # header date. artius llc / 9.pdf (Bar Harbor/Maine) prints the PRINT
        # date in the header — "OPERATING ACCOUNT  Statement Date: 10/02/25" —
        # above a box whose own rows read "Beginning Balance 9/01/25" and
        # "** Ending Balance 9/30/25". Branch 4 answered first, so September
        # was filed as October and collided with the real 10.pdf. Gated to a
        # single unambiguous box carrying BOTH dates in a non-inverted window.
        try:
            boxes = read_summary_box(text)
        except Exception:
            boxes = []
        if len(boxes) == 1 and boxes[0].get('end_date') and boxes[0].get('begin_date'):
            bm, bd, by = boxes[0]['end_date']
            be = _mk(bm, by, bd)
            if be and be['key'] != end['key']:
                sm, sd, sy = boxes[0]['begin_date']
                bs = _mk(sm, sy, sd)
                if bs and bs['key'] <= be['key']:
                    start, end = bs, be
                    conf, src = 'labeled', 'box_override'
    # v3.7.x FIX 15 — a WEAK read is one bare header date with no label to say
    # it IS the cycle, and banks print plenty of dates that are not: print
    # dates, "Last Updated", notice dates. Cross-check it against the
    # statement's OWN ledger and let the ledger win when the ledger is
    # overwhelming (>=12 dated rows, >=75% of them in one month).
    # Bradford And Mccord Underground / "Feb MTD.pdf" is a trailing-30-days
    # portal export: the header says "Last Updated: February 11, 2025" but 97
    # of its 100 dated rows — and every dollar of revenue in the file — are
    # JANUARY's. The gate is deliberately stricter than infer_period_from_rows'
    # own (8 rows / 60%): this OVERRULES a printed date, so it must be certain.
    # A LABELED read is never touched — BUFFALO TRACE VET's "Statement Dates
    # 1/01/25 thru 2/02/25" stays January 2025 even though its undated rows
    # infer the wrong YEAR (Jan 2024).
    if end and conf == 'weak':
        led = infer_period_from_rows(text, min_rows=12, dominance=0.75)
        if led and led['key'] != end['key']:
            end = dict(led, ledger_override=end['label'])
            start, conf, src = None, 'inferred', 'rows_over_' + str(src)
    partial = False
    if start and end:
        # v2.6.1: judge partial by the WINDOW LENGTH, never by month alignment.
        # Chase cycles start where the prior one ended ("Feb 28 through Mar 31",
        # "May 30 through Jun 30") — full 31-day months that the old start-day>3
        # heuristic mislabeled as MTD. A real cycle is ~28-33 days; short = partial.
        try:
            span = (_dt.date(end['year'], end['month'], end.get('day') or 28)
                    - _dt.date(start['year'], start['month'], start.get('day') or 1)).days
            partial = span < 25
        except (ValueError, KeyError):
            partial = False
    # v3.7.x FIX 11 — label the cycle by the month that owns MOST of the
    # window, not by the end date. Fiserv/Jack Henry cores print a cycle that
    # ends on the 1st of the NEXT month: afo services llc / 9.pdf reads
    # "Statement Dates 9/01/25 thru 10/01/25" for a SEPTEMBER statement.
    # End-date labeling filed it as October, where it collided with the real
    # 10.pdf and one of the two was dropped as a conflicting duplicate read
    # ("two reads of ••1295 disagreed for Oct 2025"). Same on Crown Loyal
    # Trucking, BPC DES MOINES and Capital City Roofing. Guarded by
    # `not partial` so a short MTD window is never relabeled, and by the
    # end-month tiebreak inside _dominant_month so Chase's "Feb 28 through
    # Mar 31" keeps its March label.
    if start and end and not partial:
        cm = _dominant_month(start, end)
        if cm and (cm[0], cm[1]) != (end['year'], end['month']):
            end = dict(_mk(cm[1], cm[0], end.get('day')), relabeled_from=end['label'])
    # online-banking exports announce themselves ("Account History", "Account
    # Details") — treat as partial info even when the window spans a full month,
    # so a no-total portal dump never flips a deal to "unreconciled" (v2.6.1)
    # v3.7.3 item 1b — "Printed from <bank>" is the portal-print signature
    # (Chase for Business: "Printed from Chase for Business", mtd44), and a
    # portal print is a point-in-time export, never a closed cycle
    if re.search(r'(?i)\b(month[- ]to[- ]date|mtd|account activity|account history|'
                 r'account details|pending transactions|printed from)\b'
                 # v3.9.0 - the netteller print: "Account Transactions-<bank>"
                 # over "Current Time: 12/07/26 11:55:41 AM"
                 r'|(?i:account transactions\s*-\s*\S)|(?i:current time:\s*\d)',
                 text[:1500]):
        if not re.search(r'(?i)statement period|statement ending', text[:1500]):
            partial = True
    # v3.7.x FIX 13 — stamp the evidence tier on the answer (see docstring).
    # Set LAST so it survives the relabel/override rebuilds above.
    if end:
        end['confidence'] = conf or 'weak'
        end['source'] = src or 'unknown'
    return start, end, partial

# ==================== credit-section slicing (kills fee/debit noise) ====================
CREDIT_START = re.compile(
    r'(?im)^\s*(deposits and additions|deposits and other credits|deposits/credits|'
    r'deposits and other additions|electronic credits|deposits\b.{0,20}$|'
    r'deposits, credits and interest|'          # Truist (v3.3.0, verified on Prime Scape)
    r'all credit activity|'  # McBrady core (v3.7.6): unrecognized, its cross-sum
                             # was discarded and a one-bucket total shipped "verified"
    r'transaction history|credits\b.{0,12}$)')
CREDIT_END = re.compile(
    r'(?im)^\s*(withdrawals|checks|electronic debits|atm|debits\b|daily balance|'
    r'service (fees|charge)|fees and service|total (withdrawals|checks|debits)|'
    r'monthly service fee|account transaction fees|checks and other|'
    r'other withdrawals, debits and service charges|'   # Truist debit section (v3.3.0)
    r'total other withdrawals|'                         # Truist debit total (v3.3.0)
    r'withdrawals and other|daily ending balance)')

def credit_lines_scoped(text):
    """(lines, section_found) — the lines of the deposits/credits sections, and
    whether a real section was actually delimited.

    v3.7.0 ctl2-fix3. credit_lines() ends `return out if out else lines`: a
    statement whose credit section we do not recognise gets its ENTIRE document
    handed back, so scan_credits() sums the DEBIT rows as credits too. Quality
    Collison & Automotive Reapir 10.pdf came out at exactly $233,167.05 =
    real credits $114,219.59 + debits $118,947.46, and that figure travelled
    into the payload as `recon_sum` and into the Inspector as if it were a
    credit-section total. The whole-document scan is still worth running (it is
    the input to governing_box()'s tie-break, where over-counting is harmless
    because it only has to rank boxes), but callers now get told it is not a
    credit-section sum — see finalize()'s `credit_section_found`."""
    lines = text.split('\n')
    out, grabbing = [], False
    for ln in lines:
        if CREDIT_START.match(ln):
            grabbing = True
            continue
        if grabbing and CREDIT_END.match(ln):
            grabbing = False
            continue
        if grabbing:
            out.append(ln)
    return (out, True) if out else (lines, False)

def credit_lines(text):
    """Return only the lines inside deposits/credits sections. v1 keyword-scanned the
    whole document, so NSF-fee summary rows and pending blocks were netted out of revenue.

    Public signature unchanged (three parsers slice text with it); callers that
    need to know whether a real section was found use credit_lines_scoped()."""
    return credit_lines_scoped(text)[0]

# ==================== printed summary box (v3.7.0) ====================
# Paulie's "carbon copy" rule: the bank's own monthly summary box is the source
# of truth. Maine Community prints it label-first with a count column, NO cents
# on Average Balance, and a TRAILING SPACE-MINUS for negatives ("15,074.48 -");
# M&T prints it as a right-column table ("BEGINNING BALANCE  ($3,827.37)",
# "LESS CHECKS & DEBITS  34,465.71"). v3.6 had no reader for either, so every
# detector came back empty and whole files went to the reader as junk.
#
# The box amount grammar is DELIBERATELY separate from the global AMT/_NUM
# contract: transaction rows keep the old strict form (changing it risks
# eating check-register spacing), while box amounts must also accept
# parens, "- 716,558.07" (leading minus + space, Wells Fargo withdrawals),
# "15,074.48 -" (trailing space-minus, Maine April) and integers with no
# cents ("65,255", "21,202" — Maine's Average Balance).
_BOX_TOK = re.compile(
    r'-\s?\$?[\d,]*\.\d{2}'            # "- 716,558.07" leading minus, space ok
    r'|\(\$?[\d,]*\.\d{2}\)'           # "($3,827.37)" parens negative
    r'|\$?[\d,]*\.\d{2}(?:\s?-)?'      # "15,074.48 -" trailing space-minus / ".00"
    r'|\(\$?\d[\d,]{2,}\)'             # "(65,255)" parens integer
    r'|\$?\d[\d,]{2,}(?:\s?-)?')       # "65,255" integer, no cents printed

# v3.7.2 defect 4: a number immediately followed by '%' is a rate, not money
# (Amex "Interest Rate1  1.29%", "Annual Percentage Yield Earned ... 1.30%").
_PCT_TAIL = re.compile(r'\s?%')

def _boxf(s):
    """Parse a box amount token, preserving sign across all four negative
    styles (parens, leading minus, trailing minus, trailing space-minus)."""
    if s is None:
        return None
    s = str(s).strip()
    neg = s.startswith('(') or s.startswith('-') or s.rstrip().endswith('-')
    s = re.sub(r'[()\$,\s-]', '', s)
    if not s or s == '.':
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    return -v if neg else v

_BOX_DATE = re.compile(r'\b(\d{1,2})/(\d{1,2})/(\d{2,4})\b')

# ---- v3.7.0 box-coverage fix1a: pdftotext glues Truist's label to the word
# that follows it ("Yourpreviousbalance as of09/30/2025   $-184.05" — All Star
# Welding Fabricators / 10.pdf). Re-space the three glued words before any
# label is matched; nothing else in the corpus prints "your<word>balance". ----
_BOX_GLUE = re.compile(r'(?i)\b(your)\s*(previous|new|beginning|ending|current)\s*(balance)\b')

# ---- fix1b: cells printed to the LEFT of the label. Every _BOX_LABELS
# pattern is ^-anchored, so a left-hand column makes the whole block
# invisible: Southern prints a date column ("07/30/2025   Beginning Balance
# $36.41" — Breakers Plus / 8.pdf, 13 files), built-rite prints an operator
# column ("Plus   21 Deposits and Other Credits   140,349.99"), Truist prints
# "Your". The captured date is the line's own date when no other is found. ----
_BOX_PRE = re.compile(r'(?i)^[\s*•·]*(?:(?P<date>\d{1,2}/\d{1,2}/\d{2,4})\s+)?'
                      r'(?:(?:plus|less)\s+)?(?:your\s+)?')

# a label whose head word is SINGULAR ("Deposit", "Credit", "Debit") is only
# trusted at TRUE line start — with the date column stripped it would otherwise
# swallow ledger rows ("10/15   Deposit   5,000.00"). Guard 1 of 2 for fix1b;
# guard 2 is "a date-prefixed line carrying >1 figure is a ledger row".
_BOX_SING = re.compile(r'(?i)\b(?:deposit|credit|debit|check|addition|subtraction|deduction)$')

# ---- fix2: the label must consume its OWN continuation words. The
# "[A-Za-z] truncation" below (which protects BofA's right-hand metadata
# column) cuts the tail at the first letter, so "Deposits & Credit  +
# 120,176.53" (Andrade) used to truncate to " & " and return None. Widening
# the continuation instead of weakening the truncation keeps that column
# protected. ----
_BOX_CONT_CR = (r'(?:\s*[,/&]?\s*(?:and\s+)?(?:misc\.?\s*)?(?:other\s+)?'
                r'(?:credits?|additions?|interest|deposits?)\b)*')
_BOX_CONT_DR = (r'(?:\s*[,/&]?\s*(?:and\s+)?(?:misc\.?\s*)?(?:other\s+)?'
                r'(?:debits?|checks?|withdrawals?|subtractions?|deductions?|'
                r'service\s+charges?|interest)\b)*')
# v3.7.9 — "This Month" added: the NWFCU-style credit-union combined
# statement prints each sub-account's totals as "Total Deposits This Month" /
# "Total Withdrawals This Month" (Suburban Contractors, Paulie 2026-08-20).
# With only "this period" allowed, every one of those printed totals was
# invisible, so no month on the deal could ever verify. Label-position
# suffix only — the v3.7.6 YTD/MTD guard above it still rejects
# "Month-to-Date Total" lines outright.
_BOX_PERIOD = r'(?:\s+this\s+(?:statement\s+)?(?:period|month|cycle))?'

# ---- component fields: figures the bank prints SEPARATELY from (or instead
# of) a grand total — Chase's "CHECKING SUMMARY" prints four debit lines and
# no total, BofA's "Account summary" prints "Checks" and "Service fees" BELOW
# "Withdrawals and other debits". Capturing them is what lets validate_box()
# test the box against its own printed identity, and what gives the 66
# component-only banks a withdrawals grand total at all. ----
BOX_CREDIT_PARTS = ('other_credits', 'electronic_credits', 'interest')
BOX_DEBIT_PARTS = ('checks', 'electronic', 'atm', 'card', 'other_wd',
                   'other_debits', 'service', 'fees')
_BOX_FLAGS = ('adb_printed', 'withdrawals_synthetic',
              # v3.7.2 defect 4 — bookkeeping, not printed fields
              'beginning_alts', 'ending_alts')

# label-first patterns; each only counts when the line CARRIES an amount, so a
# bare section header ("Deposits and other credits") never reads as a box line.
# ORDER IS LOAD-BEARING — _parse_box_line returns on the FIRST match:
#   * balance labels first, so "Current Balance" never reads as a credit;
#   * 'checks' and 'card' before 'withdrawals', because "Checks Paid" (Chase)
#     and "Debit Card Withdrawals" would otherwise be eaten by the
#     withdrawals head word and then killed by the letter truncation;
#   * 'withdrawals'/'deposits' before the remaining components, because
#     Truist's "Other withdrawals, debits and service charges" is a real
#     grand total and must not be claimed by the 'other_wd' component.
_BOX_LABELS = [
    # a bare "Previous Balance" with the value on the SAME line; "was"/"on"
    # suffixes are BMO ("YOUR PREVIOUS BALANCE WAS 147,574.64" — cornerstone
    # building) and BofA ("Beginning balance on August 1, 2025").
    # the "(?!\s+(?:shown|should))" lookaheads keep the how-to-balance
    # WORKSHEET boilerplate out ("1. Your ending balance shown on this…" —
    # ARTECH/Chantal, v3.7.6): the 'your' prefix exists for BMO/cornerstone
    # "YOUR PREVIOUS BALANCE WAS 193,831.15", not reconciliation instructions.
    ('beginning', re.compile(r'(?i)^\s*\(?\s*(?:your\s+)?(?:(?:beginning|previous|opening|starting)\s+'
                             r'(?:ledger\s+)?balance(?!\s+(?:shown|should))|'
                             # v3.7.5 McBrady core: "Balance Forward From 03/31/26"
                             r'balance\s+(?:brought\s+)?forward)\)?(?:\s*[:.])?'
                             r'(?:\s+was\b)?(?:\s+(?:on|as\s+of|from)\s*)?')),
    # built-rite prints the pair as "Statement Balance as of 10/01 … 6,960.63"
    # / "as of 10/31 … 18,214.29" — first occurrence is the beginning
    ('stmtbal',   re.compile(r'(?i)^\s*statement\s+balance\s+as\s+of\b')),
    ('ending',    re.compile(r'(?i)^\s*[*\s]*(?:your\s+)?(?:ending|closing|new|current)\s+'
                             r'(?:ledger\s+)?balance\b(?!\s+(?:shown|should))(?:\s*[:.])?'
                             r'(?:\s+was\b)?(?:\s+(?:on|as\s+of)\s*)?')),
    ('average',   re.compile(r'(?i)^\s*[•·\-\*\s]*average\s+'
                             r'(?:daily\s+|ledger\s+|collected\s+|monthly\s+)?balance\b'
                             # v3.7.5: "Average Balance (Collected)  26,190.96 +"
                             r'(?:\s*\(\s*(?:collected|ledger|daily|monthly)\s*\))?')),
    # BofA calls it "Service fees"; community banks "Monthly Service Charge"
    ('service',   re.compile(r'(?i)^\s*(?:less\s+)?(?:total\s+|monthly\s+|analysis\s+)?'
                             r'service\s+(?:charges?|fees?)\b')),
    # "Checks" / "Checks Paid" is a COMPONENT, never the debit grand total —
    # Truist prints "Checks  - 0.00" one line above the real figure "Other
    # withdrawals, debits and service charges  - 5,564.41" (All Star Welding).
    # The negative lookahead keeps "CHECKS & DEBITS" / "Checks/Debits" (M&T,
    # FSCB — genuine grand totals) in 'withdrawals'. The "(?:\s+paid)?"
    # alternative is what un-blocks the 64 Chase boxes: it consumes "Paid" so
    # the letter truncation no longer eats the amount.
    # "Cleared Checks: $40,763.65" (STCU — Okanogan Valley Contracting) prints
    # checks as their OWN summary line beside "Withdrawals/Debits"; without
    # this label the identity check missed by exactly the checks amount and
    # the box's printed "Average Balance" was suppressed (Paulie 2026-08-18).
    ('checks',    re.compile(r'(?i)^\s*[*\s]*(?:total\s+|less\s+)?(?:cleared\s+)?'
                             r'checks(?:\s+(?:paid|cleared))?\b'
                             r'(?!\s*(?:/|&|,|\s+and)\s*(?:other\s+)?'
                             r'(?:debits|withdrawals|subtractions))')),
    # "Debit Card Withdrawals" starts with a withdrawals head word ("Debit"),
    # so it MUST be claimed here first or the line is lost entirely
    ('card',      re.compile(r'(?i)^\s*(?:total\s+)?(?:debit\s+)?card\s+'
                             r'(?:withdrawals|purchases|activity)\b')),
    ('withdrawals', re.compile(r'(?i)^\s*[*\s]*'
                               r'(?:other\s+withdrawals?\s*[,/&]\s*(?=debits?\b)|total\s+'
                               # v3.7.6: "LESS CHECKS & DEBITS" (A&M Garage
                               # two-column core) — a debit grand total with a
                               # "Less" prefix the label never allowed
                               r'|less\s+)*'
                               r'(?:withdrawals?|checks?|debits?|subtractions?|deductions?)\b'
                               r'(?:\(s\))?' + _BOX_CONT_DR + _BOX_PERIOD)),
    ('deposits',  re.compile(r'(?i)^\s*[*\s]*(?:total\s+)*'
                             r'(?:deposits?|credits?|additions?)\b(?:\(s\))?'
                             + _BOX_CONT_CR + _BOX_PERIOD)),
    # remaining components — none of them can start with a 'withdrawals' or
    # 'deposits' head word, so they are safe below those two
    # "automatic" is the McBrady community core's word for the same buckets
    # ("Automatic Withdrawals 25  18,319.46" / "Automatic Deposits 9
    # 43,785.64+" — v3.7.5). The deposits side is the one that MATTERS: with
    # the label unknown, the box could neither tie its identity nor see that
    # printed credits came in TWO buckets, so April served $23,183 of
    # $66,968.78 as "verified" revenue.
    ('electronic', re.compile(r'(?i)^\s*(?:total\s+)?(?:electronic|automatic)\s+'
                              r'(?:withdrawals|debits|payments)\b')),
    ('electronic_credits', re.compile(r'(?i)^\s*(?:total\s+)?(?:electronic|automatic)\s+'
                                      r'(?:deposits|credits|additions)\b')),
    # "ATM & Debit Card Withdrawals" (Chase) and "ATM, Electronic and Debit
    # Card Withdrawals" (ALMA ENERGY)
    ('atm',       re.compile(r'(?i)^\s*(?:total\s+)?atm[\w,&\s]*?\s(?:withdrawals|debits)\b')),
    ('other_wd',  re.compile(r'(?i)^\s*(?:total\s+)?other\s+'
                             r'(?:withdrawals|transactions|subtractions)\b')),
    ('other_debits',  re.compile(r'(?i)^\s*[*\s]*(?:\d{1,4}\s+)?(?:total\s+)?other\s+debits\b')),
    ('other_credits', re.compile(r'(?i)^\s*[*\s]*(?:\d{1,4}\s+)?(?:total\s+)?other\s+'
                                 r'(?:credits|additions)\b')),
    ('interest',  re.compile(r'(?i)^\s*(?:total\s+)?interest\s+(?:earned|paid|credited)\b')),
    ('fees',      re.compile(r'(?i)^\s*(?:total\s+|miscellaneous\s+)?'
                             r'fees(?:\s+and\s+other\s+withdrawals)?\b')),
]
# fields whose label may carry the count INSIDE it ("13 Deposits/Credits",
# "8 Checks", "26 Other Debits")
_BOX_LEADCOUNT = ('deposits', 'withdrawals', 'checks', 'other_debits', 'other_credits')

def _parse_box_line(ln):
    """Recognize ONE printed summary-box line. Returns
    dict(field, value, count, date, values) or None. Shared by
    read_summary_box and the itemizer's summary-line guard (a box line must
    NEVER set section state — Maine May: "Withdrawals / Misc Debits  94
    207,204.83" matched CREDIT_END and flipped every row to a debit)."""
    s = ln.rstrip()
    # 200 -> 220: Truist and the credit-union grids run long (fix1)
    if not s or len(s) > 220:
        return None
    # v3.7.6 guard: a line whose LABEL is year/month-to-date is never a
    # monthly box field ("YTD Dividends", "Month-to-Date Total"). Label
    # position only — credit-union grids print the monthly figure and a YTD
    # figure on the SAME line ("53 Credit(s) This Period $122,572.50
    # Dividends Earned YTD…", Thomason), and a whole-line reject threw away
    # the real deposits total.
    if re.match(r'(?i)^\s*[*\s]*(?:\bytd\b|year[\s-]*to[\s-]*date|'
                r'month[\s-]*to[\s-]*date)', s):
        return None
    s = _BOX_GLUE.sub(r'\1 \2 \3', s)
    pre = _BOX_PRE.match(s)
    predate = pre.group('date')
    body = s[pre.end():]
    # v3.7.0 fix2a: FSCB prints the count INSIDE the label ("13
    # Deposits/Credits  $50,147.94" / "86 Checks/Debits  $75,422.23" — the
    # 46732026May combined statement). Without it, both lines were invisible,
    # the first account's box never became valid, and its dangling fragments
    # spliced with the SECOND account's fields into one frankenbox
    # (control_total 50,147.94→3,600). A leading count is honored ONLY for
    # the total-bearing labels: "4824 Check ..." style rows must never
    # read as a box line (that would drop real check rows from the itemizer —
    # 'check' singular doesn't match the label, but stay strict anyway).
    lead = re.match(r'\s*(\d{1,4})\s+(?=[A-Za-z])', body)
    for field, pat in _BOX_LABELS:
        lead_count = None
        m = pat.match(body)
        if not m and lead and field in _BOX_LEADCOUNT:
            m = pat.match(body[lead.end():])
            if m:
                lead_count = int(lead.group(1))
        if not m:
            continue
        # fix1 guard 1: a SINGULAR head word is only trusted when it starts
        # the line unadorned. Behind a stripped date column it would swallow
        # ledger rows; behind a leading count it IS a check-register row
        # ("  4824 Check   650.00" — dropping that row from the itemizer is
        # exactly the failure fix2a's leading-count rule was written to avoid).
        # "Total Credit  $25,420.10" (C-Guy) has neither prefix and survives.
        if (predate or lead_count is not None) and _BOX_SING.search(m.group(0).rstrip('.: ')):
            return None
        tail = body[(lead.end() if lead_count is not None else 0) + m.end():]
        # the layout decorates the figure ("**", "÷", "=", "+"), never the grammar
        tail = re.sub(r'[\s*÷=+]+$', '', tail)
        date = None
        if predate:                              # Southern's left-hand date column
            mp = _BOX_DATE.match(predate)
            date = (int(mp.group(1)), int(mp.group(2)), int(mp.group(3)))
        md = _BOX_DATE.search(tail)
        if md:
            if date is None:
                date = (int(md.group(1)), int(md.group(2)), int(md.group(3)))
            tail = tail[:md.start()] + ' ' + tail[md.end():]
        else:
            # word-month dates: "Beginning balance on March 1, 2026" (BofA) and
            # the ABBREVIATED form "Beginning Balance on Oct. 1, 2025   23,488.00"
            # (Acquit Bailbonds) — with a full-month-only pattern the date is
            # not consumed and the letter truncation then eats the amount.
            mw = re.match(r'(?i)\s*[,.]?\s*' + _MWA + r'\s+(\d{1,2}),?\s*(\d{4})', tail)
            if mw:
                if date is None:
                    date = (MIDX[mw.group(1).lower()[:3]], int(mw.group(2)), int(mw.group(3)))
                tail = tail[mw.end():]
            else:
                # US Bank prints the day with no year ("Beginning Balance on
                # Oct 2"); consume it so the amount survives the truncation
                mw2 = re.match(r'(?i)\s*[,.]?\s*' + _MWA + r'\s+(\d{1,2})\b(?!\s*,?\s*\d{4})', tail)
                if mw2:
                    tail = tail[mw2.end():]
        # BofA prints a metadata column to the RIGHT of the box ("166,879.48
        # # of withdrawals/debits: 133") — v3.7.0's first cut read the count
        # 133 as the deposits total. Anything after the first letter is the
        # neighboring column, never part of this box figure.
        ma = re.search(r'[A-Za-z]', tail)
        if ma:
            tail = tail[:ma.start()]
        # v3.7.2 defect 4 — a percentage is NEVER a money value. American
        # Express prints the interest block in the column beside the summary,
        # so BAYOU CITY WIRE ROPE's April statement (Account_Statement__April
        # _2026__Acct_Ending_6767_1.pdf) reads
        #   "Ending Balance as of 04/30/2026   $12,852.20   2   1.30%"
        # — the "2" is a footnote marker and "1.30%" is the Annual Percentage
        # Yield. "the figure is the LAST money token" then made the box's
        # ending balance $1.30, its identity 'off' by a residual of $12,850.90
        # on all three months, and every balance on the deal unpublishable
        # (box_field_blocked) — a false doctored-statement signal on a
        # statement whose own arithmetic ties to the penny
        # (25,779.14 + 380,807.06 - 393,734.00 = 12,852.20).
        toks = [m.group(0) for m in _BOX_TOK.finditer(tail)
                if _boxf(m.group(0)) is not None and not _PCT_TAIL.match(tail, m.end())]
        if not toks:
            return None                          # a header/prose line, not a box line
        if predate and len(toks) > 1:
            return None                          # fix1 guard 2: amount + running balance
        value = _boxf(toks[-1])                  # the figure is the LAST money token
        count = lead_count                       # "13 Deposits/Credits" (fix2a)
        if count is not None:
            pass
        elif len(toks) >= 2 and re.fullmatch(r'\d{1,4}', toks[-2].strip()):
            count = int(toks[-2])                # "Withdrawals / Misc Debits  128  594,013.73"
        else:
            pre_s = tail[:tail.rfind(toks[-1])] if toks[-1] in tail else ''
            mc = re.search(r'(?<![\d,.])(\d{1,4})(?![\d,.])', pre_s)
            if mc:
                count = int(mc.group(1))
        return dict(field=field, value=value, count=count, date=date,
                    values=[_boxf(t) for t in toks])
    return None

def _blank_box():
    """One empty summary box. Component keys (BOX_CREDIT_PARTS /
    BOX_DEBIT_PARTS) ride alongside the published fields so validate_box can
    reconstruct the bank's own arithmetic."""
    b = dict(beginning=None, deposits_total=None, deposits_count=None,
             withdrawals_total=None, withdrawals_count=None,
             service_charges=None, ending=None, average_balance=None,
             adb_printed=False, begin_date=None, end_date=None,
             withdrawals_synthetic=False,
             # v3.7.0 fix6: line index of this box's FIRST printed field.
             # split_accounts uses it to cut a combined statement that carries
             # no parseable account-number break (Precision Roofing prints two
             # complete summary boxes and ONE account line the ACCT_BREAK
             # scanner cannot see).
             line_no=None,
             # v3.7.2 defect 4: the OTHER money tokens that shared the printed
             # beginning/ending line, so a balance the box's own arithmetic
             # rejects can lose to a better candidate ON THE SAME LINE instead
             # of poisoning the whole box (see _box_repair_balances). Never a
             # published field; kept out of filled() via _BOX_FLAGS.
             beginning_alts=None, ending_alts=None)
    for k in BOX_CREDIT_PARTS + BOX_DEBIT_PARTS:
        b[k] = None
    return b

# ---- fix4: two-row COLUMNAR summary tables. Wells Fargo, PNC and several
# credit unions print the labels on one row and the figures on the next, so
# nothing on either line looks like "label ... amount" and the label-first
# reader sees nothing at all. Runs ONLY when the label-first reader found
# nothing (see _read_summary_box_impl) — that gate is the safety property. ----
_BOX_FRAG = re.compile(r'(?i)\b(beginning|starting|previous|opening|ending|closing|new|current|'
                       r'average|balance|deposits?|credits?|additions?|withdrawals?|debits?|'
                       r'deductions?|checks?|monthly|collected|ledger|daily|other|and|total)\b')
_BOX_FRAG_FIELD = [
    ('beginning', {'beginning', 'starting', 'previous', 'opening'}),
    ('ending',    {'ending', 'closing'}),
    ('average',   {'average'}),
    ('deposits',  {'deposits', 'deposit', 'credits', 'credit', 'additions', 'addition'}),
    ('withdrawals', {'withdrawals', 'withdrawal', 'debits', 'debit',
                     'deductions', 'deduction', 'checks', 'check'}),
]
_BOX_COL_KEY = dict(beginning='beginning', ending='ending', average='average_balance',
                    deposits='deposits_total', withdrawals='withdrawals_total')

def _box_hdr_cols(lines, i, span):
    """Cluster label FRAGMENTS across `span` consecutive header lines into
    columns. Fragments (not whole labels) because PNC wraps its header over
    two lines: "Beginning / balance", "Deposits and / other additions",
    "Checks and other / deductions", "Ending / balance" (Aircreate Air Care
    8.pdf). Returns [(field, char_start, char_end)]."""
    hits = []
    for k in range(span):
        for m in _BOX_FRAG.finditer(lines[i + k]):
            hits.append([m.start(), m.end(), m.group(0).lower()])
    if not hits:
        return []
    hits.sort()
    cols, cur = [], None
    for a, b, w in hits:
        if cur and a <= cur[1] + 2:
            cur[1] = max(cur[1], b)
            cur[2].add(w)
        else:
            cur = [a, b, {w}]
            cols.append(cur)
    out = []
    for a, b, ws in cols:
        # a cluster carrying neither "balance" nor a money word is furniture
        # ("Account number" on the WF header row)
        if 'balance' not in ws and not (ws & {'deposits', 'credits', 'debits', 'withdrawals',
                                              'additions', 'deductions', 'checks'}):
            continue
        for f, keys in _BOX_FRAG_FIELD:
            if ws & keys:
                out.append((f, a, b))
                break
    seen, uniq = set(), []
    for f, a, b in out:
        if f in seen:
            continue
        seen.add(f)
        uniq.append((f, a, b))
    return uniq

def _read_columnar_box(text):
    """Read two-row columnar summary tables -> the same list-of-boxes shape as
    _read_summary_box_impl. WF / Sound Vision Care 8.pdf:

        Account number   Beginning balance  Total credits   Total debits   Ending balance
        1156385914         $52,879.26      $1,085,459.30   -$906,244.65     $232,093.91

    The account number lands under a non-field column and is discarded by
    position. A value row must RECONCILE (or carry both balances) before it is
    emitted — that plausibility gate is what kills OCR-damaged column merges
    (triangle tidy 8.pdf once produced withdrawals = $25,165,625.00)."""
    lines = text.split('\n')
    boxes = []
    i = 0
    while i < len(lines):
        best = None
        for span in (1, 2, 3):
            if i + span >= len(lines):
                break
            cols = _box_hdr_cols(lines, i, span)
            bal = sum(1 for f, a, b in cols if f in ('beginning', 'ending', 'average'))
            # >=3 fields AND at least one BALANCE field: a transaction-table
            # header ("Withdrawal | Deposit | Balance" is fine, but "Date |
            # Description | Withdrawal | Deposit" is not a summary box)
            if len(cols) >= 3 and bal >= 1 and (best is None or len(cols) > len(best[0])):
                best = (cols, span)
        if not best:
            i += 1
            continue
        cols, span = best
        j, taken, blanks = i + span, 0, 0
        while j < len(lines) and taken < 6 and blanks < 3:
            ln = lines[j]
            if not ln.strip():
                blanks += 1
                j += 1
                continue
            if re.match(r'\s*\d{1,2}\s*[/-]\s*\d{1,2}\b', ln):
                break                            # a ledger row, not the value row
            toks = [(m.start(), m.end(), m.group(0)) for m in _BOX_TOK.finditer(ln)
                    if _boxf(m.group(0)) is not None]
            if len(toks) < 2 or len(re.findall(r'[A-Za-z]', ln)) > 45:
                break
            b = _blank_box()
            got = 0
            for a, e, t in toks:
                c = (a + e) / 2.0
                pick = None
                for f, ha, hb in cols:
                    if ha - 14 <= c <= hb + 14:
                        d = 0 if ha <= c <= hb else min(abs(c - ha), abs(c - hb))
                        if pick is None or d < pick[1]:
                            pick = (f, d)
                if not pick:
                    continue
                f, v = pick[0], _boxf(t)
                key = _BOX_COL_KEY[f]
                if b[key] is None:
                    b[key] = v if f in ('beginning', 'ending', 'average') else abs(v)
                    if f == 'average':
                        b['adb_printed'] = True
                    got += 1
            ok = False
            if got >= 2 and b['deposits_total'] is not None:
                bg, dp, wd, en = (b['beginning'], b['deposits_total'],
                                  b['withdrawals_total'], b['ending'])
                if None not in (bg, dp, wd, en):
                    # service fees are booked OUTSIDE "Total debits" on several
                    # banks (partnership staffing 8.pdf is off $2.02 on $3.26M),
                    # so 1 bp of volume, floor $5 — tighter drops that file,
                    # looser lets rolling along's bogus row through
                    tol = max(5.0, 0.0001 * abs(dp))
                    ok = abs(bg + dp - wd - en) <= tol
                else:
                    ok = bg is not None and en is not None
            if ok:
                b['line_no'] = j          # value row of this columnar block
                boxes.append(b)
                taken += 1
            elif got >= 1 and boxes and b['average_balance'] is not None:
                if boxes[-1]['average_balance'] is None:
                    boxes[-1]['average_balance'] = b['average_balance']
                    boxes[-1]['adb_printed'] = True
            elif taken == 0:
                break
            j += 1
        i = max(j, i + 1)
    return boxes

def _read_summary_box_impl(text):
    """Read every printed monthly-summary box in the text -> list of dicts:
    {beginning, deposits_total, deposits_count, withdrawals_total,
     withdrawals_count, service_charges, ending, average_balance,
     adb_printed, begin_date, end_date} plus the component fields
     (BOX_CREDIT_PARTS / BOX_DEBIT_PARTS), withdrawals_synthetic, and the
     validate_box verdict (identity / residual / combo / tol).

    Generic label-first reader covering (at least) the Maine Community style
    ("Beginning Balance 5/01/26 16,913.25", "Deposits / Misc Credits 3
    276,226.39", "** Ending Balance 5/31/26 85,934.81 **", "Average Balance
    65,255") and the M&T style ("BEGINNING BALANCE ($3,827.37)", "DEPOSITS &
    CREDITS 40,144.91", "LESS CHECKS & DEBITS 34,465.71"), plus tolerant
    variants (Deposits & Other Credits / Total Deposits / Deposits/Credits).
    One dict per account section (a repeated beginning/deposits label starts
    a new box — combined statements print one box per account). A box is only
    returned when it has a deposits total AND at least one balance/withdrawal
    figure, so a stray "Total deposits" prose line never forms one.
    Deposits/withdrawals/service are stored as magnitudes; balances keep
    their sign (Maine April beginning is "15,074.48 -" = negative).
    When the label-first pass finds NOTHING, the two-row columnar reader
    (fix4) gets a turn — WF/PNC/credit-union grids print no label:value pair
    at all."""
    def _valid(b):
        return b['deposits_total'] is not None and (
            b['withdrawals_total'] is not None or b['beginning'] is not None
            or b['ending'] is not None)
    boxes, cur, last_hit = [], _blank_box(), None
    # 'line_no' is bookkeeping, not a printed field — it must stay out of
    # filled(), or the first line of a box would make every later fragment
    # look "filled" and the flush/discard logic above would invert.
    _skip = _BOX_FLAGS + ('line_no',)
    filled = lambda: any(v is not None for k, v in cur.items() if k not in _skip)
    def flush():
        nonlocal cur
        if _valid(cur):
            boxes.append(cur)
        cur = _blank_box()
    for i, ln in enumerate(text.split('\n')):
        r = _parse_box_line(ln)
        if not r:
            continue
        # a box is one tight block; a label 60+ lines later is a different
        # section. fix2b: the accumulated partial is DISCARDED here unless it
        # already formed a valid box — a stale fragment (e.g. account 1's
        # dangling "Total Withdrawals" on the FSCB combined statement) must
        # never survive to absorb the next account's fields.
        if last_hit is not None and i - last_hit > 60 and filled():
            flush()
        last_hit = i
        f, v = r['field'], r['value']
        if f == 'stmtbal':
            # built-rite: the same label prints twice, opening then closing
            f = 'beginning' if cur['beginning'] is None else 'ending'
        if f == 'beginning':
            # fix2c: a beginning label STARTS a box in every label-first
            # layout — if ANYTHING already accumulated, flush/close it first
            # (valid boxes kept, fragments dropped). FSCB field case: account
            # 1's leftover withdrawals fragment sat <60 lines above account
            # 2's "Previous Balance $202.49" and swallowed its whole box.
            if filled():
                flush()
            cur['beginning'] = v
            cur['beginning_alts'] = list(r['values'] or ())
            if r['date']:
                cur['begin_date'] = r['date']
        elif f == 'deposits':
            if cur['deposits_total'] is not None:
                flush()
            cur['deposits_total'] = abs(v)
            cur['deposits_count'] = r['count']
        elif f == 'withdrawals' and cur['withdrawals_total'] is None:
            cur['withdrawals_total'] = abs(v)
            cur['withdrawals_count'] = r['count']
        elif f == 'ending' and cur['ending'] is None:
            cur['ending'] = v
            cur['ending_alts'] = list(r['values'] or ())
            if r['date']:
                cur['end_date'] = r['date']
        elif f == 'average' and cur['average_balance'] is None:
            # WF fee-waiver trap: "• Average ledger balance  $7,500.00
            # $417,344.00" — the FIRST figure is the service threshold, the
            # SECOND ("this fee period" column) is the real ADB. The last
            # token is always the period figure in every fixture.
            cur['average_balance'] = v
            cur['adb_printed'] = True
        elif f in BOX_CREDIT_PARTS or f in BOX_DEBIT_PARTS:
            if cur.get(f) is None:
                cur[f] = abs(v)
            if f == 'service' and cur['service_charges'] is None:
                cur['service_charges'] = abs(v)   # back-compat published field
        if cur['line_no'] is None and filled():
            cur['line_no'] = i
    flush()
    # ---- fix5: suppress the phantom section-total box. BofA re-prints "Total
    # deposits and other credits" / "Total withdrawals and other debits" at
    # each detail-section end, forming a SECOND balance-less box with
    # identical totals (Akatsukisho 8.pdf). len(boxes)==2 then disqualified
    # the file for every consumer — the box was being read perfectly and then
    # thrown away. A footer-built box has no beginning, no ending and no
    # dates; requiring exact equality on the deposits total keeps genuine
    # multi-account statements (Chase, Community) at 2+ boxes. ----
    out = []
    for b in boxes:
        if (b['beginning'] is None and b['ending'] is None
                and b['begin_date'] is None and b['end_date'] is None):
            if any(a is not b and a['deposits_total'] == b['deposits_total']
                   and (a['beginning'] is not None or a['ending'] is not None)
                   for a in boxes):
                continue
        out.append(b)
    if not out:
        out = _read_columnar_box(text)
    for b in out:
        # ---- a bank that prints only components (Chase's CHECKING SUMMARY:
        # "Checks Paid 3 -18,550.00 / ATM & Debit Card Withdrawals 16
        # -2,331.53 / Electronic Withdrawals 113 -62,061.08 / Other
        # Withdrawals 1 -10,000.00" — A&G Group) still owes downstream a
        # withdrawals grand total. Service charges stay out of the sum: many
        # of those banks post the fee inside the components already, and the
        # identity search adds it back as an OPTIONAL term. ----
        if b['withdrawals_total'] is None:
            parts = [k for k in BOX_DEBIT_PARTS if k != 'service' and b.get(k) is not None]
            if parts:
                b['withdrawals_total'] = round(sum(b[k] for k in parts), 2)
                b['withdrawals_synthetic'] = True
        validate_box(b)
        _box_repair_balances(b)
    return out

def _box_repair_balances(b):
    """v3.7.2 defect 4 — when the box misses its own printed identity and the
    beginning/ending line carried MORE THAN ONE money token, let a better
    candidate on that same line win.

    'Better' is decided by the statement's own arithmetic, not by a magnitude
    guess: the swap is accepted only when it makes beginning + credits -
    debits == ending to within the box's own tolerance. That is the same proof
    validate_box already applies, so a repair can never invent a balance the
    page does not print — it only chooses between tokens the page DOES print.

    The case in hand is American Express (BAYOU CITY WIRE ROPE), which prints
    the Interest Summary in the column beside the Statement Summary:
      "Ending Balance as of 04/30/2026   $12,852.20   2   1.30%"
    The percentage rule in _parse_box_line already keeps the 1.30% APY out;
    this is the second fence, for a rate printed WITHOUT its sign (a bare
    footnote figure) or for any other neighbouring column that lands on the
    balance line. A box that already ties is never touched."""
    if not b or b.get('identity') != 'off':
        return
    tol = b.get('tol') or box_tolerance(b)
    cr, dr = b.get('deposits_total'), b.get('withdrawals_total')
    if cr is None or dr is None:
        return
    for field, altkey in (('ending', 'ending_alts'), ('beginning', 'beginning_alts')):
        alts = [v for v in (b.get(altkey) or ()) if v is not None]
        if len(alts) < 2 or b.get(field) is None:
            continue
        for cand in alts:
            if abs(cand - b[field]) <= 0.005:
                continue
            beg = cand if field == 'beginning' else b.get('beginning')
            end = cand if field == 'ending' else b.get('ending')
            if beg is None or end is None:
                continue
            if abs(beg + cr - dr - end) <= tol:
                b[field] = cand
                b['repaired_field'] = field       # v3.7.2: additive, rep-visible
                validate_box(b)
                return

import itertools                # validate_box's component-combination search

def box_tolerance(b):
    """How far the bank's own printed box may miss its own identity before we
    stop trusting its balance side: 2 bp of the box's volume, floor $0.05,
    cap $250. Every genuine structural failure in the corpus is >= $1,980 on
    <= $1M of volume (>= 20 bp); every immaterial one is <= $20 on >= $100k
    (<= 1.4 bp) — e.g. Wells Fargo's own four-figure box misses by $2.00 on
    affordable lawn 8.pdf. Two basis points separates them with an order of
    magnitude of headroom either side, and $250 is far below any lender
    threshold."""
    vol = abs(b.get('deposits_total') or 0) + abs(b.get('withdrawals_total') or 0)
    return min(250.0, max(0.05, 0.0002 * vol))

def validate_box(b, tol=None):
    """Grade a box against its OWN printed arithmetic —
    beginning + credits - debits == ending — and attach the verdict:

      identity  'ok' | 'off' | 'untestable'
      residual  signed miss in dollars (None when untestable)
      combo     the optional component set that made it balance
      tol       the tolerance used

    NEVER rejects a box. All 48 boxes that failed this test in the corpus had
    a deposits total independently corroborated by our itemized gross, so
    discarding them would throw away 48 correct revenue figures to fix a
    balance-side defect. Consumers gate by FIELD CLASS instead: deposits_total
    stays usable as a cross-check on any box, while beginning / ending /
    withdrawals_total / average_balance are only served when identity=='ok'
    (_begbal, _endbal, _adb). Nine statements in the corpus stay 'off' — all
    nine miss by a round thousand on a minimal summary, which is a
    doctored-statement signal for the rep, not a parsing bug to chase.

    v3.7.0 fix6 — the exact scope of that gate, because the first cut of it
    was inert. A field the untrusted box PRINTED is blocked outright: _begbal
    /_endbal/_adb neither serve the box value nor re-read it with a regex
    (box_field_blocked), because the regex matches the same printed line the
    identity test just rejected — 12 of 14 'off' boxes were leaking their
    beginning/ending straight back out that way. A field the box did NOT print
    is not blocked: there the regex is new evidence about a figure this box
    never claimed. The CREDIT side has its own rule — box_credit_total serves
    a total only when the identity ties, because `combo` is what says whether
    a printed component is inside deposits_total or additional to it."""
    if tol is None:
        tol = box_tolerance(b)
    b['tol'] = round(tol, 2)
    b['identity'] = 'untestable'
    b['residual'] = None
    b['combo'] = None
    if b['beginning'] is None or b['ending'] is None or b['deposits_total'] is None:
        b['why_untestable'] = ('no_beginning' if b['beginning'] is None else
                               'no_ending' if b['ending'] is None else 'no_deposits')
        return b
    debit_avail = [k for k in BOX_DEBIT_PARTS if b.get(k) is not None]
    if b.get('withdrawals_synthetic'):
        # the components are already inside withdrawals_total; only the
        # separately-printed service charge stays optional
        debit_avail = [k for k in debit_avail if k == 'service']
    if b['withdrawals_total'] is None and not debit_avail:
        b['why_untestable'] = 'no_debit_side'
        return b
    b['why_untestable'] = None
    credit_avail = [k for k in BOX_CREDIT_PARTS if b.get(k) is not None]
    base_c = b['deposits_total']
    base_d = b['withdrawals_total'] or 0.0
    opts = credit_avail + debit_avail
    best = None
    # LARGEST SUBSET FIRST: the natural reading of the printed block wins. The
    # smaller subsets only exist to model a bank whose grand total already
    # absorbs a separately-printed line — domino hauling's "Withdrawals / Misc
    # Debits" includes its own $12.00 service charge, so subtracting it again
    # would double-count (residual exactly -12.00 on all three months).
    for n in range(len(opts), -1, -1):
        for combo in itertools.combinations(opts, n):
            c = base_c + sum(b[k] for k in combo if k in BOX_CREDIT_PARTS)
            d = base_d + sum(b[k] for k in combo if k in BOX_DEBIT_PARTS)
            res = (b['beginning'] + c - d) - b['ending']
            if abs(res) <= tol:
                best = (combo, res)
                break
        if best:
            break
    if best:
        b['identity'] = 'ok'
        b['combo'] = list(best[0])
        b['residual'] = round(best[1], 2)
    else:
        b['identity'] = 'off'
        full_c = base_c + sum(b[k] for k in credit_avail)
        full_d = base_d + sum(b[k] for k in debit_avail)
        b['residual'] = round((b['beginning'] + full_c - full_d) - b['ending'], 2)
    return b

def box_trusted(b):
    """True when the box's balance side may be published. deposits_total is
    exempt (see validate_box) — this gate covers beginning / ending /
    withdrawals_total / average_balance only."""
    return bool(b) and b.get('identity') == 'ok'

# every detector (control_total, _adb, _begbal, _endbal, period_of) and the
# itemizer now consult the box, so one analyze() reads the same text many
# times — memoized (fresh copies out, so a caller mutating its box can never
# poison another detector's read)
_BOX_MEMO = {}

def read_summary_box(text):
    """See _read_summary_box_impl. Memoized; returns fresh dict copies."""
    if not text:
        return []
    k = (len(text), hash(text))
    hit = _BOX_MEMO.get(k)
    if hit is None:
        if len(_BOX_MEMO) > 32:
            _BOX_MEMO.clear()
        hit = _read_summary_box_impl(text)
        _BOX_MEMO[k] = hit
    return [dict(b) for b in hit]

def box_credit_total(b):
    """TOTAL credits the box proves for the month, or None when it proves none.

    v3.7.0 fix6 — the defect this exists to kill: `deposits_total` is only the
    bucket the bank happens to label "Deposits", NOT the month's gross. feel
    good shop, llc 10.pdf prints "Deposits 4  5,629.00" AND "Other Credits
    438,171.96"; the box ties its own identity to the cent (residual 0.00)
    with combo ['other_credits','service'], so the statement itself proves
    $443,800.96 of credits. Publishing the $5,629 bucket understated that
    month by 98.7% and dropped the deal's average from $425,744 to $7,442.
    Same shape on Benchmark Properties (all 3 months) and Bri Builders
    ($524,366 across Jan-Mar). This MIRRORS the withdrawals synthesis in
    _read_summary_box_impl: components the bank prints separately are part of
    the total, and validate_box's combination search already worked out which
    ones. Its `combo` is the authority — a component NOT in the combo is one
    the identity balanced WITHOUT, i.e. it is already inside deposits_total
    (double-counting it would invent revenue).

    When the identity does NOT tie ('off'/'untestable') and the box prints
    credit components, we cannot tell which reading the bank meant, so we
    return None and let the caller fall through to the printed control-total
    patterns. Honest absence beats a partial bucket — feel good shop 8/9.pdf
    are exactly this case (residual -$2,000 and +$232,648 on a deal that runs
    ~$300k/mo; the $9,026 and $7,672 v3.7.0 published were not the gross of
    anything)."""
    if not b:
        return None
    dep = b.get('deposits_total')
    if dep is None:
        return None
    parts = [k for k in BOX_CREDIT_PARTS if b.get(k)]
    if not parts:
        return dep
    if b.get('identity') == 'ok':
        combo = b.get('combo') or []
        return round(dep + sum(b[k] for k in combo if k in BOX_CREDIT_PARTS), 2)
    # unprovable box: refuse only when the component could actually MOVE the
    # month. Edgetek Hockey LLC prints no beginning balance (so the identity is
    # untestable) and a $0.16 interest line beside $202,320.47 of deposits —
    # inside or outside, it is the same month, and refusing it would erase
    # $436k across the deal's three statements. Same 0.5%/$2 bar finalize()
    # uses for a tie-out. feel good shop 9.pdf is the other side of the line:
    # $260,876 of Other Credits against a $7,672 deposits bucket is the whole
    # month, and which reading the bank meant is exactly what we cannot prove.
    extra = sum(b[k] for k in parts)
    if abs(extra) <= max(2.0, 0.005 * abs(dep)):
        return dep
    return None

# floor for "this box is a live account". Dormant sub-accounts print a real,
# self-consistent box whose deposits total is 0.00 (Thomason Construction),
# 0.01 (Thai Golden Rice) or 0.02 (ALLSTAR) — pennies of interest — and the
# reader used to let that box speak for a file whose operating account printed
# $122,572.50 the same month.
_BOX_DORMANT = 1.00
_BOX_PICK_MEMO = {}

def governing_box(text):
    """Pick the ONE box that speaks for this text -> (box, reason).

    reason: 'single' | 'live' | 'itemized' | 'multi_account' | 'ambiguous'
            | 'none'   (box is None for the last two)

    v3.7.0 fix6. Every detector used to require len(boxes)==1 and otherwise
    fall back to a bare regex, which on a combined statement reads whichever
    account printed its summary first — Precision Roofing published $13,718
    (the owner's small account) on a March statement whose operating account
    prints $100,957.32, and Thomason published $0.00 from a dormant 615 sub-
    account. Resolution order:

      1. drop dormant boxes (<= $1.00 of deposits) when a live one exists —
         never when it is the only box, because a genuinely dormant single
         account really did take in $0.00 and that is the honest answer;
      2. one candidate left -> it governs;
      3. otherwise ask the ITEMIZATION, which is independent of the box: if
         the largest candidate ties the credit rows within 0.5% it IS the
         file's gross (the others are sweep/savings noise); if the SUM ties,
         the file genuinely holds several accounts, so no single box governs
         and split_accounts cuts it per account;
      4. neither ties -> ambiguous, and no box may speak for the file.
    """
    boxes = read_summary_box(text)
    if not boxes:
        return None, 'none'
    if len(boxes) == 1:
        return boxes[0], 'single'
    cands = [b for b in boxes if b.get('deposits_total') is not None]
    if not cands:
        return None, 'ambiguous'
    live = [b for b in cands if abs(b['deposits_total']) > _BOX_DORMANT]
    cands = live or cands
    if len(cands) == 1:
        return cands[0], 'live'
    k = (len(text), hash(text))
    hit = _BOX_PICK_MEMO.get(k)
    if hit is None:
        sc = scan_credits(text)
        hit = round(sum(sc[x] for x in ('revenue', 'transfers', 'returns', 'interest')), 2)
        if len(_BOX_PICK_MEMO) > 32:
            _BOX_PICK_MEMO.clear()
        _BOX_PICK_MEMO[k] = hit
    return _box_arbitrate(cands, hit)

def _box_arbitrate(cands, rows):
    """governing_box's tie-break, isolated so it can be tested on its own:
    the itemized credit-row total `rows` decides between >=2 live boxes.
    0.5% is the tolerance finalize() already uses for a tie-out."""
    if not rows or rows <= 0:
        return None, 'ambiguous'
    tol = 0.005 * rows
    top = max(cands, key=lambda b: b['deposits_total'])
    if abs(top['deposits_total'] - rows) <= tol:
        return top, 'itemized'
    if abs(sum(b['deposits_total'] for b in cands) - rows) <= tol:
        return None, 'multi_account'
    return None, 'ambiguous'

def box_field_blocked(b, field):
    """True when `field` must NOT be re-read out of the raw text.

    v3.7.0 fix6 — making the box_trusted invariant real. The gate in _begbal /
    _endbal / _adb declined to serve an untrusted box's balance figure and
    then fell straight through to a regex that matched THE SAME PRINTED LINE,
    so 12 of 14 identity='off' boxes published the very number the identity
    test had just rejected. If the box printed the figure and the box is not
    trusted, the figure is not publishable by any route — the app's "Pull
    Transactions" fallback exists for exactly this, and an honest gap beats a
    number the statement's own arithmetic contradicts. A field the box never
    printed is NOT blocked: there the regex is new evidence, not a re-read."""
    return bool(b) and not box_trusted(b) and b.get(field) is not None

# ============================== primitive detectors ==============================
CTRL = [
    r'(?i)total deposits and additions\s+\$?(' + _NUM + r')',
    r'(?i)total deposits and other credits\s+\$?(' + _NUM + r')',
    # Truist prints "Total deposits, credits and interest    = $336,652.41" —
    # the "=" before the figure is part of the layout (verified on Prime Scape)
    r'(?i)total deposits, credits and interest\s*=?\s*\$?(' + _NUM + r')',
    r'(?i)total credits this period\s+\$?(' + _NUM + r')',
    r'(?i)\d+\s+credit\(s\) this period\s+\$?(' + _NUM + r')',
    r'(?i)\d+\s+deposits\s*/\s*credits\s+\$?(' + _NUM + r')',
    r'(?i)deposits and other credits\s+\$?(' + _NUM + r')',
    r'(?i)deposits/credits\s+\$?(' + _NUM + r')',
    r'(?i)deposits and other additions\s+\$?(' + _NUM + r')',
    r'(?i)plus deposits[^\d\-]{0,40}(' + _NUM + r')',
    # v3.7.0 ctl2-fix2 — Community First CU prints its month total inline on a
    # three-cell footer: "150 Withdrawals = $-75,277.28   33 Deposits =
    # $78,171.43   12 Checks Cleared" (dunns creek diesel repair 8/9/10.pdf).
    # No older pattern saw it, so the file fell all the way through to the BMO
    # summary-row fallback, which matched the CHECK REGISTER and published
    # $149.67 against a printed $78,171.43 (a 500x understatement). Reading the
    # bank positively here is what retires that fallback for this layout.
    # Corpus-wide this matches exactly those 3 files, once each, in 899.
    r'(?i)\b\d+\s+deposits?\s*=\s*\$?(' + _NUM + r')',
    # v3.7.0 ctl2-fix5 — Spanish-language Wells Fargo (jjd general services
    # corp 8/9/10.pdf): "Depósitos/Créditos    109,451.96". The English
    # 'deposits/credits' pattern above cannot see the accented label, so all 3
    # months of that deal came back with no control total at all.
    r'(?i)dep[oó]sitos\s*/\s*cr[eé]ditos\s+\$?(' + _NUM + r')',
    # v3.7.0 ctl2-fix5 — Debonair Limousine's Ending-Balance footer shares its
    # line with the deposit total: "Total Deposits/Credits: $210,610.67". The
    # colon is what the older 'deposits/credits\s+' pattern trips on.
    r'(?i)total deposits\s*/\s*credits\s*:?\s*\$?(' + _NUM + r')',
    # v3.7.0 ctl2-fix5 — SRA Global's ledger closes with a column-totals row:
    # "10-31   Ending totals   16,537.68   -14,802.34   $292.06" (additions,
    # subtractions, ending balance). The additions cell is the month's gross.
    # One occurrence per file, 3 files in 899.
    r'(?i)ending totals\s+\$?(' + _NUM + r')',
]

# Patterns where EVERY occurrence is one account's own printed total, so the
# file's gross is their SUM — the same semantic control_total already applies
# to multi-box files via governing_box()'s 'multi_account'. Kept apart from
# CTRL because CTRL takes the FIRST match, and on a multi-account credit union
# that is whatever share happens to print first.
CTRL_MULTI = [
    # v3.7.0 ctl2-fix5 — economy tree service of nw florida: a credit-union
    # statement that prints one summary per share, with a SPACE after the
    # dollar sign ("Deposits / Credits:      $ 248,384.18"). 9.pdf prints a
    # dormant share at $0.00 and the operating share at $466,351.87; a
    # first-match read would have published the dormant $0.03 of 10.pdf as the
    # month's revenue, which is why this is summed rather than added to CTRL.
    r'(?i)deposits?\s*/\s*credits\s*:\s*\$\s*(' + _NUM + r')',
]

_COMP_LBL = {
    'beginning':  r'(?im)^\s*beginning balance\s+\$?(%s)',
    'ending':     r'(?im)^\s*ending balance\s+\$?(%s)',
    'other_cr':   r'(?im)^\s*other credits\s+\$?(%s)',
    'elec_pay':   r'(?im)^\s*electronic payments\s+\$?(%s)',
    'other_wd':   r'(?im)^\s*other withdrawals\s+\$?(%s)',
    'svc':        r'(?im)^\s*service charges?\s+\$?(%s)',
}

def _component_credit_total(t, elec_paper):
    """TD Bank's ACCOUNT SUMMARY prints the month's credits as TWO components —
    "Electronic Deposits" and "Other Credits" — and no grand total.

    v3.7.0 ctl2-fix1b. The electronic/paper branch below summed only the first,
    so ARTECH INDUSTRIES 8.pdf published $14,503.61 where the summary prints
    Electronic Deposits 14,503.61 + Other Credits 45,000.00 = $59,503.61, and
    XSET INC published $212,662.52 on all three months where Other Credits is
    $1,069,933.00 — a 6x understatement on a $1.28M/month account. Same defect
    class as the Huntington component read, different bank.

    Returns the summed credit components ONLY when the summary's own printed
    arithmetic proves them: beginning + credits - (electronic payments + other
    withdrawals + service charges) == ending. That identity is what separates
    this from guessing which labels belong on the credit side, and it is why a
    Comerica file (electronic + paper, no "Other Credits" line, no identity)
    falls through to the existing behaviour untouched. Both ARTECH 8.pdf and
    all three XSET months tie it to the penny."""
    g = {}
    for k, pat in _COMP_LBL.items():
        m = re.search(pat % _NUM, t)
        g[k] = _f(m.group(1)) if m else None
    if g['other_cr'] is None or g['beginning'] is None or g['ending'] is None:
        return None
    credits = (elec_paper or 0) + g['other_cr']
    debits = sum(g[k] or 0 for k in ('elec_pay', 'other_wd', 'svc'))
    if abs(g['beginning'] + credits - debits - g['ending']) <= 0.02:
        return round(credits, 2)
    return None

# ---- v3.7.2 defect 1: a bank that prints its credit side as SEVERAL printed
# totals and no grand total. Comerica is the case in hand (ORTIZ STFG CORP,
# /home/claude/ocr/comerica_981fc170-1785980960362_426.txt, account ••8974,
# April 2026):
#
#     Plus deposits                          www.comerica.com
#     Electronic deposits      $465,118.44   Write to us
#     Paper deposits           $148,245.76   P.O. BOX 650282
#     ...
#     Total Electronic Deposits: $465,118.44
#     Total Paper Deposits: $148,245.76
#
# The month's gross is 465,118.44 + 148,245.76 = 613,364.20. v3.7.1 published
# $465,118.44 — the ELECTRONIC component alone — because the CTRL pattern
# 'plus deposits[^\d\-]{0,40}(NUM)' reaches across the "www.comerica.com"
# mail-column tail and grabs the first component, returns, and the
# electronic+paper branch further down never runs. 6 of the 7 statements in
# this deal print both components, so 6 of 7 months were short; only the June
# ••8974 file (paper deposits absent) was right by accident.
#
# The two labels carry a colon in the section footers ("Total Paper
# Deposits: $148,245.76"), which the v3.7.1 branch's '\s+' could not cross —
# that is the second half of the same defect.
_MULTI_CR_PATS = (
    r'(?i)(?:total\s+)?electronic\s+deposits\s*:?\s*\$?(' + _NUM + r')',
    r'(?i)(?:total\s+)?paper\s+deposits\s*:?\s*\$?(' + _NUM + r')',
)
# control_total() runs on every account section of every file, so the guard
# below pays for itself: one cheap scan that fails on 99% of the corpus.
_MULTI_CR_PRE = re.compile(r'(?i)paper\s+deposits')

def _multi_total_credits(t):
    """(sum, [components]) when the statement prints its credits as >= 2
    separate printed totals; (None, []) otherwise.

    Deliberately narrow: only the electronic/paper pair, which is the one
    layout in the corpus that prints two credit totals and NO grand total.
    A file that prints just one of them (the June ••8974 Comerica statement,
    $277,330.00 electronic and no paper deposits at all) returns (None, []) and
    is served by the existing single-component branch — widening this to any
    single component is exactly the mistake AUDIT #8 and v3.7.0 ctl2-fix1 were
    written to stop."""
    if not _MULTI_CR_PRE.search(t):
        return None, []                  # no paper side -> nothing to sum
    comps = []
    for pat in _MULTI_CR_PATS:
        m = re.search(pat, t)
        v = _f(m.group(1)) if m else None
        if v is not None:
            comps.append(v)
    if len(comps) < 2:
        return None, []
    return round(sum(comps), 2), comps

def control_total(t):
    """The bank's own printed gross-credits figure.

    v3.7.2 defect 1 — whatever route below produces the figure, a value that
    is one COMPONENT of a multi-total credit side is never the month's gross.
    The check runs on the result rather than inside any one branch because the
    component was reaching the rep through three different doors (the CTRL
    'plus deposits' pattern, the box, and the legacy electronic-only branch)
    and only the result is common to all three. A printed GRAND total still
    wins: it does not equal either component, so the guard does not fire —
    that is the v3.7.0 ctl2-fix1 invariant (Fleming Steel, 1942 Grooming) and
    it is preserved."""
    v = _control_total_raw(t)
    total, parts = _multi_total_credits(t)
    if total is None:
        return v
    if v is None:
        return total
    if total > v + 0.01 and any(abs(v - c) <= 0.01 for c in parts):
        return total
    return v

def _control_total_raw(t):
    """control_total's evidence ladder (v3.7.1 body, unchanged)."""
    # v3.7.0 fix6: the printed summary box is the source of truth and goes
    # FIRST (Maine's "Deposits / Misc Credits  3  276,226.39" matched NO older
    # pattern, so the whole deal went to the reader), and it reports the TOTAL
    # credits it proves, not one labelled bucket — see box_credit_total.
    # Ordering is load-bearing: the Comerica electronic/paper branch below used
    # to outrank the box and published ARTECH 9.pdf at $3,100.63 (the
    # "Electronic Deposits" component line) where the same box proves
    # $146,035.08. governing_box also settles combined statements.
    box, why = governing_box(t)
    if box is not None:
        v = box_credit_total(box)
        if v is not None:
            return v
    # a file whose several accounts each print their own box: the file's gross
    # is the sum, and the itemized credit rows independently tie it (that is
    # what 'multi_account' means — see governing_box). split_accounts then
    # cuts it so each account also stands on its own.
    if why == 'multi_account':
        vs = [box_credit_total(b) for b in read_summary_box(t)
              if abs(b.get('deposits_total') or 0) > _BOX_DORMANT]
        if vs and all(x is not None for x in vs):
            return round(sum(vs), 2)
    # v3.7.0 fix6: Huntington's two-column summary. The whole box sits in the
    # RIGHT column ("1 2 / 0 1 / 2 4 to 1 2 / 3 1 / 2 4      Credits (+)
    # 284,268.08"), so no label starts a line and the label-first reader finds
    # nothing at all — then the electronic-deposits branch below matched the
    # INDENTED component two lines down and published Fleming Steel Dec at
    # $10,000.00 against a printed $284,268.08 (Regular 189,268.08 + Electronic
    # 10,000.00 + Wire 85,000.00). Same on 1942 Grooming, where Feb published
    # $30,490.46 against a printed $536,521.57. The two-space cell boundary is
    # what keeps the per-page "Other Credits (+)" section headers out; those 6
    # files are the only matches in 881.
    m = re.search(r'(?im)(?:^|\s{2,})credits\s*\(\+\)\s+\$?(' + _NUM + r')', t)
    if m:
        v = _f(m.group(1))
        if v:
            return v
    for pat in CTRL:
        m = re.search(pat, t)
        if m:
            v = _f(m.group(1))
            if v is not None:
                return v
    for pat in CTRL_MULTI:
        vs = [_f(m.group(1)) for m in re.finditer(pat, t)]
        vs = [v for v in vs if v is not None]
        if vs:
            return round(sum(vs), 2)
    # Comerica splits electronic + paper (v1 required BOTH -> lost a $277k
    # month). Kept for files with NO readable box.
    #
    # v3.7.0 ctl2-fix1 — this branch now runs AFTER the CTRL list, not before.
    # It reads COMPONENT lines, so on any bank that prints a grand total plus
    # indented components it published the component: Fleming Steel
    # DEC2024-8480.pdf came out at $10,000.00 (the "Electronic Deposits"
    # sub-line) against a printed "Credits (+) 284,268.08", and Jan at
    # $2,250.00 against $783,343.46 — 6 months across Fleming Steel and 1942
    # Grooming, up to 348x understated. The Huntington branch above now catches
    # those two deals directly, but a component line must never outrank a
    # printed GRAND total, so the ordering itself is the fix. Comerica prints
    # electronic + paper and NO grand total, so it still lands here.
    #
    # v3.7.2 defect 1 — the labels also print WITH a colon in Comerica's
    # section footers ("Total Paper Deposits: $148,245.76"), which '\s+' could
    # not cross; the ••8974 April statement therefore lost its whole
    # $148,245.76 paper side even on the files that reach this branch.
    e = re.search(r'(?i)electronic deposits\s*:?\s*\$?(' + _NUM + r')', t)
    p = re.search(r'(?i)paper deposits\s*:?\s*\$?(' + _NUM + r')', t)
    if e or p:
        tot = (_f(e.group(1)) or 0 if e else 0) + (_f(p.group(1)) or 0 if p else 0)
        proven = _component_credit_total(t, tot)
        if proven is not None:
            return proven
        if tot:
            return tot
    # PNC wrapped-label grid: labels on one line, values on a later line
    m = re.search(r'(?i)beginning\s+deposits and\s+checks and other\s+ending', t)
    if m:
        tail = t[m.end():m.end() + 400]
        nums = [_f(x) for x in AMT.findall(tail)]
        nums = [n for n in nums if n is not None]
        if len(nums) >= 4:
            return nums[1]
    # BMO summary row: $begin  N  $deposits  N  $withdrawals ...
    #
    # v3.7.0 ctl2-fix2 — anchored to line start and fenced off from a check
    # register. Unanchored, this shape is indistinguishable from a two-up check
    # grid: Community First CU prints "1312  $147.24   1315  $149.67   22444
    # $2,153.75" under a "Checks Cleared" header, so group(2) was a CHECK
    # AMOUNT and dunns creek diesel repair published $149.67 for a month that
    # prints "33 Deposits = $78,171.43". A real summary row starts its line
    # with the beginning balance; a check-grid row starts with a check NUMBER,
    # which the ^\s*\$ anchor rejects. The register header is a second fence in
    # case a bank ever right-aligns the amount into column one. Across both
    # corpora (899 files) this branch now matches nothing and is retained only
    # for the BMO layout it was written for — those files are all served by the
    # summary box today.
    for m in re.finditer(r'(?m)^\s*\$' + _NUM + r'\s+(\d+)\s+\$(' + _NUM + r')\s+\d+\s+\$' + _NUM, t):
        head = t[max(0, m.start() - 600):m.start()]
        if re.search(r'(?i)checks? cleared|check register|checks? paid|checks in (?:serial|number) order', head):
            continue
        return _f(m.group(2))
    return None

def _adb(t):
    # v3.7.0: a printed box ADB wins (Maine "Average Balance  65,255" —
    # integer, no cents, which _NUM could never read)
    # v3.7.0 trust rule: only a box that ties its OWN printed identity may
    # serve a BALANCE-side figure (see validate_box). A box that misses by a
    # round thousand — nine statements in the corpus — still has a good
    # deposits total, but its ADB is not something we will publish.
    box, _why = governing_box(t)
    if box_trusted(box) and box['average_balance'] is not None:
        return box['average_balance']
    # fix6: and it may not come back in through the regex either — the pattern
    # below matches the SAME printed "Average ledger balance" line the box
    # already read and the identity test already rejected.
    if box_field_blocked(box, 'average_balance'):
        return None
    # v3.7.4 label sweep (Paulie 2026-08-18, "Blank too often"): 24 corpus
    # statements printed a real average the old four patterns missed. Ledger
    # variants stay FIRST — when a bank prints both ledger and collected
    # averages, the ledger figure serves (Paulie's call, noted in the UI).
    # The trailing [:*]? tolerates "Average Ledger Balance*" footnote marks;
    # "This Statement" is Amex online; "Current Cycle" is community cores;
    # "for period was" is prose-style community cores.
    pats = [r'(?i)average\s+ledger\s*(?:balance)?\s*[:*]?\s*\$?\s?(' + _NUM + r')',
            r'(?i)avg\.?\s+ledger\s+balance\s*[:*]?\s*\$?\s?(' + _NUM + r')',
            r'(?i)average\s+collected\s*(?:balance)?\s*[:*]?\s*\$?\s?(' + _NUM + r')',
            r'(?i)avg\.?\s+collected\s+balance\s*[:*]?\s*\$?\s?(' + _NUM + r')',
            r'(?i)ave\s+collected\s+balance\s*:?\s*\$?(' + _NUM + r')',
            r'(?i)average\s+(?:daily\s+)?collected\s+balance\s+for\s+'
            r'(?:the\s+)?period\s+was\s*\$?\s?(' + _NUM + r')',
            r'(?i)average\s+daily\s+(?:ledger\s+|collected\s+)?balance'
            r'(?:\s*[-–—]\s*current\s+cycle)?\s*[:*]?\s*\$?\s?(' + _NUM + r')',
            r'(?i)average\s+balance\s+this\s+statement\s*:?\s*\$?\s?(' + _NUM + r')',
            # plainest label last so a more specific variant on the same
            # statement always wins
            r'(?i)^\s*[•·\-\*\s]*average\s+balance\s*[:*]?\s+\$?\s?(' + _NUM + r')']
    # PHRASES, not bare words — "Minimum Ledger Balance" sits beside a real
    # "Average Ledger Balance" in summary grids (Western Technologies), and a
    # bare 'minimum'/'interest' guard threw away the ledger figure and served
    # collected instead. Only wording that can't appear in a summary grid
    # disqualifies a line.
    _PROSE_LINE = re.compile(r'(?i)method|periodic rate|because you|criteria|'
                             r'calculat|computation|disclosed|maintained an|'
                             r'qualify|waive|minimum required|subject to|'
                             r'per annum|\bapr\b')
    for p in pats:
        # per-MATCH iteration (v3.7.4): a disclosure-prose hit on page 2 must
        # not disqualify the real printed average further down the statement
        for m in re.finditer(p, t, re.M):
            _ls = t.rfind('\n', 0, m.start()) + 1
            _le = t.find('\n', m.end())
            _line = t[_ls:(_le if _le != -1 else len(t))]
            # disclosure prose ("Average daily balance method…", fee-waiver
            # "maintained an average ledger balance of…") never serves
            if _PROSE_LINE.search(_line):
                continue
            v = _f(m.group(1))
            if v is None:
                continue
            # v3.7.0 Wells Fargo fee-waiver trap: "How to avoid the monthly
            # service fee … • Average ledger balance  $7,500.00  $417,344.00"
            # — the first figure is the qualifying MINIMUM, the second is the
            # account's actual fee-period average. v3.6 served $7,500 as ADB.
            # Rule: two figures after the label where the first is a round
            # service threshold (<= 10,000) -> take the second; an explicit
            # "minimum required"/"this fee period" header nearby settles it.
            line_start = t.rfind('\n', 0, m.start()) + 1
            line_end = t.find('\n', m.end())
            line = t[line_start:(line_end if line_end != -1 else len(t))]
            vals = [x for x in (_f(tok) for tok in AMT.findall(line)) if x is not None]
            if len(vals) >= 2 and vals[0] == v:
                ctx = t[max(0, line_start - 400):line_start].lower()
                fee_ctx = ('how to avoid' in ctx or 'minimum required' in ctx
                           or 'this fee period' in ctx)
                if fee_ctx or (0 < v <= 10000 and v == int(v) and int(v) % 100 == 0
                               and vals[1] > v):
                    return vals[1]
            return v
    # PNC wrapped grid
    m = re.search(r'(?i)average ledger\s+average collected', t)
    if m:
        nums = [_f(x) for x in AMT.findall(t[m.end():m.end() + 200])]
        nums = [n for n in nums if n is not None]
        if nums:
            return nums[0]
    return None

def _endbal(t):
    """v1's [^\\$\\d]* stopped at the first digit, so 'Ending Balance 471 $222,423.52'
    and 'Ending balance on 4/30 $44,165.03' both failed (20/71 files wrong or null)."""
    # v3.7.0: printed box first (sign-safe across parens/trailing space-minus)
    # v3.7.0 trust rule: balance side is served only by a box that ties its
    # own printed identity (validate_box); otherwise fall through to the text
    box, _why = governing_box(t)
    if box_trusted(box) and box['ending'] is not None:
        return box['ending']
    # fix6: an untrusted box's ending balance may not sneak back in through
    # the regex — same printed line, same rejected figure (14 files).
    if box_field_blocked(box, 'ending'):
        return None
    for p in [r'(?i)ending\s+balance[^\n]{0,70}?(' + _NUM + r')\s*$',
              r'(?i)ending\s+balance[^\n]{0,70}?(' + _NUM + r')',
              r'(?i)closing\s+balance[^\n]{0,70}?(' + _NUM + r')',
              # v3.9.0: "Resulting Balance 3,877.33"
              r'(?i)resulting\s+balance[^\n\d]{0,40}?(' + _NUM + r'-?)\s*$']:
        for m in re.finditer(p, t, re.M):
            v = _f(m.group(1))
            if v is not None:
                return v
    return None

def _begbal(t):
    # v3.7.0: printed box first — Maine April prints "15,074.48 -" (trailing
    # SPACE-minus, negative) which _NUM reads as positive; the box reader is
    # the only sign-safe path for that layout
    # v3.7.0 trust rule: balance side is served only by a box that ties its
    # own printed identity (validate_box); otherwise fall through to the text
    box, _why = governing_box(t)
    if box_trusted(box) and box['beginning'] is not None:
        return box['beginning']
    # fix6: same-figure re-read block (see box_field_blocked) — this is the
    # regex that made the box_trusted gate inert on 14 'off' files.
    if box_field_blocked(box, 'beginning'):
        return None
    for p in [r'(?i)beginning\s+balance[^\n]{0,70}?(' + _NUM + r')',
              r'(?i)previous\s+balance[^\n]{0,70}?(' + _NUM + r')',
              r'(?i)opening\s+balance[^\n]{0,70}?(' + _NUM + r')',
              # v3.9.0: "Balance Last Statement 25,982.20"
              r'(?i)balance\s+last\s+statement\s+(' + _NUM + r'-?)(?=\s|$)']:
        m = re.search(p, t)
        if m:
            v = _f(m.group(1))
            if v is not None:
                return v
    return None

# ============================== classification of credits ==============================
TRANSFER_RE = re.compile(
    # v3.7.2 audit: M&T and Delmonico print masked-account transfers with no
    # "chk/sav/acct" word at all — "Transfer from XXX4673 to XXX66 02" and
    # "Transfer from x6196 to x7891". Both are a deal's own accounts moving
    # money, and neither matched, so SKHardin's headline counted $19,150 of
    # its own transfers as revenue (8.4% over) and one month published $3,600
    # of "revenue" that was 100% internal. The masked-number forms below are
    # deliberately narrow: a bare "transfer from" with no account marker still
    # does NOT match, because a third-party wire can read that way.
    r'(?i)(online transfer from|transfer from (chk|sav|acct|x+\s*\d|\*+\s*\d|#\s*\d)|'
    r'overdraft protection from|'
    r'transfer deposit|ib tr from|internal transfer|transfers? from other accounts|'
    r'online banking transfer deposit|online transfer / payment)')
RETURN_RE = re.compile(r'(?i)(reversal|refund|deposited item ret|returned item|return deposit|'
                       r'purchase return|chargeback)')
INTEREST_RE = re.compile(r'(?i)(interest (payment|paid|credit)|interest earned'
                         # v3.7.9: credit-union dividends are interest by
                         # another name ("Credit Dividends $0.01" — NWFCU)
                         r'|credit dividends?|dividends? (?:paid|earned|credit))')
SUMMARY_RE = re.compile(r'(?i)^\s*(total|subtotal|summary|year-to-date|ytd)\b')

# ---- v3.7.9 sign-gated vocabulary -------------------------------------------
# These classifications are only TRUE of a row that is provably a credit. On a
# signed ledger (NWFCU prints withdrawals as "-$150.00") a positive row worded
# "External Withdrawal …" is a bounced-withdrawal REVERSAL, and "Deposit Xfer
# From **…1320" is an internal transfer in. But on the unsigned two-column
# layouts (M&T, Fifth Third, community cores) the whole-document fallback scan
# reads DEBIT rows as positive numbers too — there the same words mean an
# ordinary withdrawal, and netting them off revenue understated deals by up to
# $99k/month (Thomason, caught by the corpus regression). classify_credit
# therefore takes `signed`: True when the caller knows positives are credits
# (a delimited credit section, column-signed itemizer rows, or a ledger whose
# debits print negative); False reproduces the pre-3.7.9 vocabulary exactly.
_XFER_V379 = re.compile(r'(?i)\bxfer (?:from|to) (?:chk|sav|acct|x+\s*\d|\*+\s*\d|#\s*\d)')
_RETURN_V379 = re.compile(r'(?i)\brejected\b|'
                          r'reverse[sd]?\s+(?:pre-?authorized|monthly|service|'
                          r'withdrawal|charge|fee)')
_DEBIT_WORDED = re.compile(r'(?i)\b(?:external\s+)?withdrawal\b|insufficient\s+funds|'
                           r'overdraft\s+charge|service\s+charge|nsf\s+charge')

def classify_credit(line, signed=True):
    if TRANSFER_RE.search(line):
        return 'transfer'
    if RETURN_RE.search(line):
        return 'return'
    if INTEREST_RE.search(line):
        return 'interest'
    if signed:
        if _XFER_V379.search(line):
            return 'transfer'
        if _RETURN_V379.search(line) or _DEBIT_WORDED.search(line):
            return 'return'
    return 'revenue'

# v3.7.0 ctl2-fix4 — the balance column does not have to be the LAST label in
# the header. economy tree service of nw florida prints "Date  Credits  Debits
# Balance  Description": because the header did not END in 'balance',
# has_balance_column() said False and _amount_from() took each row's RUNNING
# BALANCE as the transaction amount, summing a printed $466,351.87 month into
# $5,963,124. _BAL_TAIL allows only labels that carry no money of their own
# (description/memo/reference/…), so a genuine trailing amount column — the
# case the ^...balance$ anchor was protecting — still reads as no-balance.
_BAL_TAIL = (r'(?:\s*(?:description|desc\.?|details?|memo|reference|ref\.?|'
             r'transaction description|payee|narrative|notes?))*\s*$')
BAL_COL_HDR = re.compile(
    r'(deposits?|credits?|additions?|amount).{0,60}(withdrawals?|debits?|deductions?).{0,60}balance' + _BAL_TAIL
    + r'|(withdrawals?|debits?).{0,60}(deposits?|credits?).{0,50}balance' + _BAL_TAIL
    + r'|description.{0,80}(amount|credits?|deposits?).{0,50}balance' + _BAL_TAIL, re.I)

def has_balance_column(text):
    """True when transaction rows carry a running-balance column (so the LAST money
    token on a row is the balance, not the amount)."""
    for ln in text.split('\n')[:600]:
        if BAL_COL_HDR.search(ln.rstrip()):
            return True
    return False

def _amount_from(line, has_bal=False):
    """Pick the transaction AMOUNT, not the running-balance column.
    v1 always took findall()[-1]; on balance-carrying layouts that IS the balance
    (Profound MTD: a $50 transfer read as $1,197.16 -> transfers overstated 235%)."""
    vals = [v for v in (_f(x) for x in AMT.findall(line)) if v is not None]
    if not vals:
        return None
    if has_bal and len(vals) >= 2:
        return vals[-2]
    return vals[-1]

DATE_LINE = re.compile(r'^\s*\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\s')
# v3.6.0: month-name date rows ("Aug 13, 2026  GRUBHUB INC  $171.98" — the
# Wright-Patt-style export layout). Used by the ITEMIZER only, alongside
# DATE_LINE; the per-bank parsers keep their numeric-date contract untouched.
MONTH_DATE_LINE = re.compile(
    r'^\s*(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:,\s*\d{4})?\b')

def _itemizer_date_match(ln):
    """The date prefix of a transaction row: numeric (DATE_LINE) or month-name
    (MONTH_DATE_LINE). Returns the regex match or None."""
    return DATE_LINE.match(ln) or MONTH_DATE_LINE.match(ln)

_LEDGER_BAL_ROW = re.compile(r'(?i)\b(?:beginning|ending|previous|opening|closing)\s+balance\b')

def scan_credits(text, has_bal=None):
    """Independently sum the credit section by category -> enables a REAL recon check."""
    if has_bal is None:
        has_bal = has_balance_column(text)
    rev = tr = ret = intr = 0.0
    n = 0
    # ctl2-fix3: `found` is False when credit_lines fell back to the WHOLE
    # document — the totals below then include debit rows and are not a
    # credit-section sum. Reported so finalize() can refuse to publish them.
    lns, found = credit_lines_scoped(text)
    # v3.7.9 two-pass: collect rows first, so the SIGNEDNESS of the scan is
    # known before anything is classified. When the fallback scanned the
    # whole document, positives are only provably credits if the ledger
    # prints its debits negative — a handful of stray negatives (fee
    # adjustments) doesn't qualify, hence the two-part threshold.
    rows, neg, dated = [], 0, 0
    for ln in lns:
        if not DATE_LINE.match(ln) or SUMMARY_RE.match(ln):
            continue
        # a dated "Beginning Balance / Ending Balance" LEDGER row (NWFCU
        # prints them inside the transaction table with the balance in the
        # last column) is a bookmark, not a credit; its balance was being
        # summed as a deposit by the whole-document fallback scan (v3.7.9).
        if _LEDGER_BAL_ROW.search(ln):
            continue
        dated += 1
        v = _amount_from(ln, has_bal)
        if v is not None and v < 0:
            neg += 1
        if v is None or v <= 0:
            continue
        rows.append((ln, v))
    # debits DOMINATE a real signed ledger (withdrawals outnumber
    # deposits on almost every operating account), while an unsigned
    # two-column layout parses at most a few stray negatives
    signed = bool(found) or (neg >= 2 and neg >= 0.20 * max(dated, 1))
    for ln, v in rows:
        k = classify_credit(ln, signed=signed)
        if k == 'transfer':
            tr += v
        elif k == 'return':
            ret += v
        elif k == 'interest':
            intr += v
        else:
            rev += v
            n += 1
    return dict(revenue=rev, transfers=tr, returns=ret, interest=intr, count=n,
                section_found=found)

# ---- v3.7.2b defect 4: THE BANK'S OWN DEPOSIT COUNT. ------------------------
# MULTIFORM PLASTICS INC's PNC statement (fixtures_v372/pnc_multiform_11_12_01.txt,
# November) prints its credit side as a three-row table:
#     Deposits and Other Additions      Checks and Other Deductions
#     Description       Items  Amount | Description   Items  Amount
#     Deposits            10  96,159.12 | Checks         11  27,524.24
#     ATM Deposits and Additions  2  5,800.00 | ...
#     ACH Additions       13  71,477.88 | ...
#     Total               25 173,437.00 | Total        114 161,368.69
# We published deposits = 9. Two reasons, both structural: CREDIT_END's 'atm'
# clause closes the credit section at the "ATM Deposits and Additions" detail
# header (so the ATM and ACH detail rows are never scanned at all), and one
# Deposits row OCR'd its date without the slash ("1115  5,000.00  Deposit").
# Widening the section delimiters would move gross on every bank in the corpus;
# the bank prints the answer, so we read the bank.
#
# The count is only adopted when the amount printed NEXT TO it is the same
# figure we publish as the month's gross — that is what makes it this month's
# credit count and not the debit side's 114, a year-to-date figure or another
# account's. It never repairs the read: `deposits_rows` keeps our own row count
# and recon_method stays 'control_total_only' with its "partial credit-section
# read" note, so the gap is still visible where a rep and the tests can see it.
_DEP_COUNT_PATS = [
    # PNC's summary-table footer, and any "Total  N  amount" of the same shape
    r'(?im)\btotal\s+(\d{1,4})\s+\$?(' + _NUM + r')',
    # Community First CU: "150 Withdrawals = $-75,277.28  33 Deposits = $78,171.43"
    r'(?i)\b(\d{1,4})\s+deposits?\s*(?:/\s*credits)?\s*[:=]?\s*\$?(' + _NUM + r')',
    # "12 credit(s) this period    $54,000.00"
    r'(?i)\b(\d{1,4})\s+credit\(s\)[^\n\d]{0,30}\$?(' + _NUM + r')',
    # Maine Community's box row: "Deposits / Misc Credits    3    276,226.39"
    r'(?i)deposits\b[^\n\d]{0,30}(\d{1,4})\s+\$?(' + _NUM + r')',
]


_DEP_CREDIT_WORDS = re.compile(r'(?i)deposit|credit|addition|interest')

def _total_under_debit_header(text, pos, look_lines=40):
    """v3.7.3 item 4 — True when the nearest section header ABOVE `pos` is
    debit-side ONLY. The generic "Total N $amt" pattern reads the amount to
    pick the credit side, but on a penny-exact credits==debits statement the
    DEBIT table's total matches gross too, and the withdrawal item count (150)
    was adopted as the deposit count (5). A 'header' here is a money-free
    line; detail rows always carry money and are skipped. A line that names
    the credit side at all (PNC prints "Deposits and Other Additions   Checks
    and Other Deductions" side by side) is NOT debit-only and never rejects."""
    back = text[:pos].split('\n')
    back = back[:-1]                      # the match's own (partial) line
    for ln in reversed(back[-look_lines:]):
        if not ln.strip() or _MONEY.search(ln):
            continue
        if _DEP_CREDIT_WORDS.search(ln):
            return False
        if _DEBIT_SECTION.search(ln):
            return True
    return False

def printed_deposit_count(text, gross):
    """The bank's own printed count of credit items for the month, or None.

    Adopted only when the bank prints the count beside an amount equal to
    `gross`, and only when every printed candidate agrees — an ambiguous read
    is no better than no read."""
    if gross is None:
        return None
    found = set()
    for b in read_summary_box(text):
        if (b.get('deposits_count') and b.get('deposits_total') is not None
                and abs(b['deposits_total'] - gross) <= 0.01):
            found.add(int(b['deposits_count']))
    for pi, pat in enumerate(_DEP_COUNT_PATS):
        for m in re.finditer(pat, text):
            v = _f(m.group(2))
            if v is not None and abs(v - gross) <= 0.01:
                # v3.7.3 item 4 — the bare "Total N $amt" shape names no side;
                # when it sits under a debit-only section header it is the
                # WITHDRAWAL count and must never be adopted as the deposit
                # count, however exactly the amounts happen to agree
                if pi == 0 and _total_under_debit_header(text, m.start()):
                    continue
                n = int(m.group(1))
                if 0 < n <= 2000:
                    found.add(n)
    return found.pop() if len(found) == 1 else None


def finalize(gross, credit_sum, **kw):
    """Uniform reconciliation semantics for every parser.

    txn_tieout        - we independently summed the credit section and it TIES the
                        bank's printed control total  (strongest guarantee)
    control_total_only- we could not fully read the credit section, so we trust the
                        bank's printed total for gross and net keyword-matched
                        transfers/returns  (accurate gross, best-effort true)
    mismatch          - we read the section AND it disagrees  -> genuine flag

    v3.7.0 ctl2-fix3 — `credit_section_found=False` (from scan_credits, which
    gets it from credit_lines_scoped) means the credit section was never
    delimited and `credit_sum` is a WHOLE-DOCUMENT scan with the debit rows in
    it. That is not a reconciliation input by any reading: on Quality Collison
    & Automotive Reapir 10.pdf it came to exactly credits $114,219.59 + debits
    $118,947.46 = $233,167.05, and it was shipped as `recon_sum` to the payload
    and the Inspector. Such a sum is dropped here rather than compared — the
    honest classification is 'control_total_only' ("we could not read the
    credit section"), which is what this branch already exists to say. A file
    where a real section IS found is untouched.
    """
    csf = kw.get('credit_section_found', True)
    if csf is False and not (gross is not None and credit_sum
                             and abs(credit_sum - gross) <= max(2.0, abs(gross) * 0.005)):
        # ...unless it TIES the bank's independently printed total. A scan
        # polluted with debit rows cannot land within 0.5% of the credit total
        # by accident, so the tie is itself the proof that only credits were
        # read — Acquit Bailbonds 8.pdf and Boyar LLC 8.pdf are 6- and 7-row
        # statements with no section header whose scan hits the printed figure
        # to the penny, and demoting those would throw away real evidence.
        credit_sum = 0.0
    if gross is None:
        method, ok, note = 'no_control_total', False, 'bank control total not found'
    elif not credit_sum:
        method, ok, note = 'control_total_only', True, 'credit section not machine-readable'
    else:
        tol = max(2.0, abs(gross) * 0.005)
        if abs(credit_sum - gross) <= tol:
            method, ok, note = 'txn_tieout', True, None
        elif gross > 0 and credit_sum < gross * 0.6:
            method, ok, note = 'control_total_only', True, 'partial credit-section read; gross from control total'
        else:
            method, ok, note = 'mismatch', False, 'credit lines do not tie to the printed total'
    kw.update(gross=gross, recon_sum=(round(credit_sum, 2) if credit_sum else None),
              recon_method=method, recon=ok, recon_note=note,
              credit_section_found=bool(csf),
              recon_delta=(None if (gross is None or not credit_sum) else round(credit_sum - gross, 2)))
    return kw

def _returned_debits(text):
    """Bounced deposits appear on the DEBIT side; net them out of revenue."""
    tot = 0.0
    has_bal = has_balance_column(text)
    for ln in text.split('\n'):
        if SUMMARY_RE.match(ln):
            continue
        if re.search(r'(?i)deposited item ret|returned deposit|return item chargeback', ln):
            v = _amount_from(ln, has_bal)
            if v and v > 0:
                tot += v
    return tot

# ===================== transaction itemization (v3.2.0) =====================
# Powers the transaction table + side-by-side viewer. Digital statements are
# itemized deterministically here ($0, replay-stable); scans go through the
# reader ON DEMAND only (Paulie 2026-08-12 — never itemize a scan the rep
# hasn't asked to open).
_BEGBAL_LINE = re.compile(r'(?i)(beginning|previous|opening)\s+balance[^\n]{0,70}?(' + _NUM + r')')
_DEBIT_SECTION = re.compile(r'(?i)withdrawal|debit|check|fee|service charge|atm|deduction')
_BAL_SECTION = re.compile(r'(?i)daily\s+(?:ledger\s+|ending\s+)?balance')
# Truist prints its cycle-end figure as "Your new balance as of 04/30/2026 = $48,262.91"
# (never "ending balance") — used ONLY as the itemizer's weak chain anchor.
_NEWBAL_LINE = re.compile(r'(?i)new\s+balance(?:\s+as\s+of[^\n]{0,30}?)?[^\n]{0,40}?(' + _NUM + r')')
# multi-column check registers: "04/02  1828  116.35   04/16  1831  641.28   04/28  * 1835  647.35"
# (Truist prints three checks per row; one row must yield three transactions)
# v3.7.0: Maine prints the skip-sequence star AFTER the number ("1110*  12,000.00")
# — star optional on either side now — and sometimes NO number at all
# ("4/10          10,000.00" in the April register), so the number is optional
_CHECK_TUPLE = re.compile(r'(\d{1,2}/\d{1,2})\s+\*?\s*(\d{2,6})?\s*\*?\s+\$?([\d,]+\.\d{2})')
# v3.7.0 fix3: which checks were already itemized, keyed (check_no, cents).
# FSCB prints every check THREE times — signed in the debit body
# ("Check 10499 - 1,205.00" / "Check-Inclearing 10500"), again in the 2-per-row
# "Checks in Number Order" register, and once more in the page-4 image index
# ("06/17/26  10499  $1205.00") — v3.7's widened register regex emitted all of
# them (deal8 Jun debits 125,800.30 vs 79,753.46 printed). The register/index
# reprints dedupe against this set; _CHECK_NO reads the number out of a signed
# body row's description.
_CHECK_NO = re.compile(r'(?i)^\s*(?:deposited(?:\s+or)?\s+|cashed\s+|substitute\s+)*'
                       r'(?:check|chk|cheque)(?:\s*-?\s*(?:in-?clearing|paid))?'
                       r'\s*(?:number|no\.?|#)?\s*\*?\s*(\d{2,6})\b')

# ---- v3.7.0 column geometry for UNSIGNED two-column layouts ----
# Maine: "Date  Activity Description  Deposits  Withdrawals" (no balance
# column); M&T: "DEPOSITS & OTHER / CREDITS (+) | WITHDRAWALS & / OTHER
# DEBITS (-) | DAILY / BALANCE" (split across two header lines — either line
# alone carries usable anchors). Amounts on the rows are UNSIGNED; the only
# truth about the sign is WHICH COLUMN the amount sits in — same convention
# as the Wells Fargo b1/b2 code. Boundaries come from the header tokens' END
# positions because the figures right-align near them.
# ---- v3.7.1 CELL-based header reading (replaces token .search on the line) ----
# A column header is a row of CELLS separated by runs of >=2 spaces. Reading
# cells (instead of searching the raw line for 'deposits'/'withdrawals')
# (a) admits singular and Spanish wordings, (b) admits DEBIT-FIRST layouts,
# (c) admits headers split across 2-3 printed lines, and (d) makes prose
# structurally impossible to match (prose has no 2-space cell boundaries).
_CELL_DEP = re.compile(r'(?i)^(?:(?:total|other|otros?|misc\.?|less)\s+)?'
                       r'(?:dep[oó]sitos?|deposits?|cr[eé]ditos?|credits?|additions?)'
                       r'(?:\s*[/&+]\s*|\s+(?:and|y)\s+)?'
                       r'(?:(?:other|misc\.?|otros?)\s*)?'
                       r'(?:cr[eé]ditos?|credits?|additions?|amount)?'
                       r'(?:\s*\(\s*\+\s*\))?[:.]?$')
_CELL_WD = re.compile(r'(?i)^(?:(?:total|other|otros?|misc\.?|less)\s+)?'
                      r'(?:retiros?|withdrawals?|d[eé]bitos?|debits?|deductions?|subtractions?)'
                      r'(?:\s*[/&-]\s*|\s+(?:and|y)\s+)?'
                      r'(?:(?:other|misc\.?|otros?)\s*)?'
                      r'(?:d[eé]bitos?|debits?|deductions?|subtractions?|amount)?'
                      r'(?:\s*\(\s*-\s*\))?[:.]?$')
_CELL_BAL = re.compile(r'(?i)^(?:[a-z]+\s+){0,2}(?:balance|saldo)[:.]?$')
_CELL_ANCHOR = re.compile(r'(?i)^(?:posted?\s+|posting\s+|trans(?:action)?\s+|effective\s+)?'
                          r'(?:date|fecha|description|descripci[oó]n)\b')
_COL_DEP = _CELL_DEP          # kept as names for anything still importing them
_COL_WD = _CELL_WD
_COL_BAL = _CELL_BAL

def _hdr_cells(ln):
    """[(cell_text, end_offset)] — cells are runs of text separated by >=2 spaces."""
    return [(m.group().strip(), m.end())
            for m in re.finditer(r'\S(?:.*?\S)?(?=\s{2,}|$)', ln)]

def _twocol_hdr(ln, prev=()):
    """Detect an unsigned two-column table header -> (b1, b2, flip) or None.

    b2 is a sentinel (no balance column) when the header prints none; flip is
    True when the DEBIT column is printed to the LEFT of the credit column
    (Southern Bank: "Post Date  Description  Debits  Credits  Balance").
    `prev` is the itemizer's rolling buffer of the previous non-blank,
    money-free lines, so headers printed across 2-3 lines are read as one
    (Wells Fargo Spanish "Depósitos/ | Retiros/" over "Créditos | Débitos";
    C-Guy "Debit | Credit" over "Date  Description  Fee  Balance").
    Guards: no money anywhere in the header block, a Date/Description/Posting
    anchor cell must be present, and the two money columns must be >=2 columns
    apart — prose can never satisfy the cell grammar."""
    if AMT.search(ln) or len(ln) > 200 or not ln.strip():
        return None
    block = [ln]
    for p in reversed(list(prev)[-2:]):
        if not p.strip() or len(p) > 200 or AMT.search(p):
            break
        block.insert(0, p)
    dep = wd = bal = None
    anchor = False
    same_line = False
    for l in block:
        d = w = None
        for txt, end in _hdr_cells(l):
            if _CELL_ANCHOR.match(txt):
                anchor = True
            if _CELL_DEP.match(txt):
                d = end if d is None else max(d, end)
            elif _CELL_WD.match(txt):
                w = end if w is None else max(w, end)
            elif _CELL_BAL.match(txt):
                bal = end if bal is None else max(bal, end)
        if d is not None and w is not None:
            same_line = True             # a complete header line wins outright
            dep, wd = d, w
        elif not same_line:              # otherwise merge across the block
            if d is not None:
                dep = d if dep is None else max(dep, d)
            if w is not None:
                wd = w if wd is None else max(wd, w)
    if dep is None or wd is None or not anchor:
        return None
    if not same_line and len(block) == 1:
        return None
    flip = wd < dep
    lo, hi = (wd, dep) if flip else (dep, wd)
    if hi - lo < 2:
        return None
    b1 = (lo + hi) // 2
    b2 = (hi + bal) // 2 if (bal is not None and bal > hi + 1) else 10 ** 9
    return b1, b2, flip

# v3.7.0: statement lines are NEVER transactions. M&T prints "BEGINNING
# BALANCE" as a dated row in the balance column — v3.6 counted it as the
# month's only debit AND its parens tripped signs_printed, so the table
# served "as printed" with every real row positive.
# v3.7.1: banner decoration ("- - - -  DEPOSITS AND OTHER CREDITS  - - - -",
# "*** Checks Paid ***") hides a real section header from CREDIT_START/END,
# which are ^-anchored. Stripped for the ITEMIZER only — credit_lines() (and
# therefore every parser's gross) keeps the untouched contract.
_DECOR = re.compile(r'^[\s\-–—=*_.•·]+')
_ITEM_CREDIT_HDR = re.compile(r'(?i)^(?:misc\.?|miscellaneous)\s+(?:credits|deposits)\s*$'
                              r'|^deposits\s*/\s*(?:misc\.?|other)\s*credits\s*$')
_ITEM_DEBIT_HDR = re.compile(r'(?i)^(?:misc\.?|miscellaneous)\s+(?:debits|withdrawals)\s*$'
                             r'|^withdrawals\s*/\s*(?:misc\.?|other)\s*debits\s*$'
                             r'|^checks\s+paid\s*$|^other\s+debits\s*$')
_STMT_ROW = re.compile(r'(?i)^(?:(?:beginning|ending|new|previous|opening|closing|available)'
                       r'\s+balance\b|balance\s+as\s+of\b|daily\s+balance\b)')

# ---- v3.4.1: order-free chain assembly. Real field case (Beararms, US Bank
# portal export, 2026-08-12): the export lists rows newest-first in posting-date
# batches, and the reader mis-dated one row (took the 08/03 Secure Capital
# deposit's amount+balance but the 08/07 Secure Capital withdrawal's date).
# The linear walk called that "broken" — a false edited-statement alarm on a
# clean ledger. Assembly reconstructs the TRUE sequence purely from the math
# (each row's balance-before = balance − amount, rows link where one row's
# balance equals another's balance-before), so display order never matters,
# and rows whose DATE disagrees with the proven sequence get flagged
# individually instead of tripping the fraud alarm.
def _mdkey(datestr):
    s = str(datestr or '')
    m = re.search(r'(\d{1,2})[/-](\d{1,2})', s)
    if m:
        return (int(m.group(1)), int(m.group(2)))
    # v3.6.0: month-name dates ("Aug 13, 2026" / "Aug 13") — Wright-Patt-style
    # exports print no numeric MM/DD at all, so the chain helpers must read the
    # month name (Jan..Dec, long forms included) or every row looks undated.
    m = re.search(r'(?i)\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})\b', s)
    if m:
        return (MIDX[m.group(1).lower()], int(m.group(2)))
    return None

def assemble_chain(rows, beginning=None):
    """rows: [{amount, balance(may be None), date, pending?}]. Returns
    dict(ok, order(display indices oldest→newest), date_flags(display indices))
    or ok=False when no single consistent chain exists. Never raises."""
    try:
        brows = [i for i, r in enumerate(rows)
                 if r.get('balance') is not None and not r.get('pending')]
        if len(brows) < 2:
            return dict(ok=False, order=None, date_flags=[])
        cents = lambda v: int(round(v * 100))
        bal_of = {i: cents(rows[i]['balance']) for i in brows}
        prev_of = {i: cents(round(rows[i]['balance'] - rows[i]['amount'], 2)) for i in brows}
        if len(set(bal_of.values())) != len(brows):
            return dict(ok=False, order=None, date_flags=[])   # duplicate balances: ambiguous
        by_prev = {}
        for i in brows:
            by_prev.setdefault(prev_of[i], []).append(i)
        if any(len(v) > 1 for v in by_prev.values()):
            return dict(ok=False, order=None, date_flags=[])
        bal_set = set(bal_of.values())
        starts = [i for i in brows
                  if prev_of[i] not in bal_set
                  or (beginning is not None and prev_of[i] == cents(beginning))]
        if beginning is not None:
            anchored = [i for i in starts if prev_of[i] == cents(beginning)]
            if anchored:
                starts = anchored
        if len(starts) != 1:
            return dict(ok=False, order=None, date_flags=[])
        order, cur = [], starts[0]
        seen = set()
        while cur is not None and cur not in seen:
            order.append(cur)
            seen.add(cur)
            nxt = by_prev.get(bal_of[cur])
            cur = nxt[0] if nxt else None
        if len(order) != len(brows):
            return dict(ok=False, order=None, date_flags=[])
        # dates along the assembled (oldest→newest) chain should be non-decreasing;
        # rows off the longest non-decreasing subsequence are the mis-dated ones.
        keys = [(_mdkey(rows[i].get('date')) or (0, 0)) for i in order]
        months = {k[0] for k in keys if k != (0, 0)}
        if 12 in months and 1 in months:
            return dict(ok=True, order=order, date_flags=[])   # year wrap: don't guess
        import bisect
        tails, tail_idx, parent = [], [], [None] * len(keys)
        for pos, k in enumerate(keys):
            j = bisect.bisect_right(tails, k)
            if j == len(tails):
                tails.append(k); tail_idx.append(pos)
            else:
                tails[j] = k; tail_idx[j] = pos
            parent[pos] = tail_idx[j - 1] if j else None
        lis, p = set(), tail_idx[len(tails) - 1] if tails else None
        while p is not None:
            lis.add(p); p = parent[p]
        flags = [order[pos] for pos in range(len(order)) if pos not in lis]
        return dict(ok=True, order=order, date_flags=sorted(flags))
    except Exception:
        return dict(ok=False, order=None, date_flags=[])

# ---- v3.4.2: day-level chain check. Real field case (X1 LLC, US Bank full
# statement, 2026-08-13): US Bank prints a daily "Balance Summary" — one ending
# balance per day, "Balances only appear for days reflecting change" — not a
# per-row running balance. Jul 2 had TWO transactions (T-Mobile 564.18 + Check
# 1113 2,000.00); the printed Jul-2 balance (2,874.97) is after BOTH, but the
# read attached it to the first row, so the per-row walk saw 5,439.15 − 564.18
# ≠ 2,874.97 and cried "edited statement" on a penny-perfect ledger. This rung
# audits the way the bank means it: previous day's balance + the whole day's
# activity = the day's printed ending balance.
def daily_chain_check(rows, beginning=None):
    """rows: [{amount, balance(may be None), date, pending?}]. Groups by date,
    ties each day's printed ending balance to prev-day balance + day total.
    Returns dict(ok, checks, break_index) — break_index in display order.
    Never raises."""
    try:
        posted = [(i, r) for i, r in enumerate(rows) if not r.get('pending')]
        days = {}
        for i, r in posted:
            k = _mdkey(r.get('date'))
            if k is None:
                return dict(ok=False, checks=0, break_index=None)
            days.setdefault(k, []).append((i, r))
        months = {k[0] for k in days}
        if len(days) < 2 or (12 in months and 1 in months):   # year wrap: don't guess order
            return dict(ok=False, checks=0, break_index=None)
        prev, checks = beginning, 0
        acc = 0.0
        for k in sorted(days):
            drows = days[k]
            acc += sum(r['amount'] for _, r in drows)
            bals = [(i, r['balance']) for i, r in drows if r['balance'] is not None]
            if not bals:
                continue                       # no balance printed that day: keep accruing
            if prev is None:                   # first anchor: accept, start checking after
                prev, acc = bals[-1][1], 0.0
                continue
            expect = round(prev + acc, 2)
            if any(abs(b - expect) <= 0.02 for _, b in bals):
                prev, acc, checks = expect, 0.0, checks + 1
            else:
                return dict(ok=False, checks=checks, break_index=bals[0][0])
        return dict(ok=checks >= 1, checks=checks, break_index=None)
    except Exception:
        return dict(ok=False, checks=0, break_index=None)

def rechain(payload):
    """Re-judge a stored reader payload's balance chain with CURRENT logic
    (linear → order-free assembly → day-level). Reader itemizations are cached
    forever by fingerprint — the read never re-runs — but the chain verdict is
    OUR math, so it must always reflect the newest ladder (v3.4.2: an X1 pull
    cached under an older verdict kept showing a false 'edited statement' alarm
    after the logic was fixed). Mutates and returns payload. Never raises."""
    try:
        rows = payload.get('transactions') or []
        posted = [t for t in rows if not t.get('pending')]
        if not posted:
            return payload
        for t in rows:
            t.pop('date_check', None)
        beg = payload.get('beginning_balance')
        prev, acc, checks, broken_at = beg, 0.0, 0, None
        for i, t in enumerate(posted):
            acc += t['amount']
            if t.get('balance') is None:
                continue
            if prev is not None and abs(t['balance'] - (prev + acc)) > 0.02:
                broken_at = i
                break
            checks += 1 if prev is not None else 0
            prev, acc = t['balance'], 0.0
        if broken_at is None:
            end = payload.get('ending_balance')
            if checks:
                payload['chain'] = dict(status='verified', break_index=None, note=None)
            elif beg is not None and end is not None and \
                    abs(beg + sum(t['amount'] for t in posted) - end) <= 0.02:
                payload['chain'] = dict(status='verified', break_index=None, note=None)
            else:
                payload['chain'] = dict(status='no_balances', break_index=None, note=None)
            return payload
        asm = assemble_chain(posted, beginning=beg)
        if asm['ok']:
            flagged = []
            for i in asm['date_flags']:
                posted[i]['date_check'] = True
                flagged.append(rows.index(posted[i]))
            payload['chain'] = dict(
                status='verified', break_index=None, assembled=True, date_flags=flagged,
                note=('every row is proven by the ledger; the rows are shown in the '
                      'statement\'s own order'
                      + (f" — {len(flagged)} row date(s) don't match the ledger's order "
                         f"and are flagged for a look" if flagged else '')))
            return payload
        dc = daily_chain_check(posted, beginning=beg)
        if dc['ok']:
            payload['chain'] = dict(status='verified', break_index=None, daily=True,
                                    note='balances here are day-ending balances — verified day by day')
        elif dc['break_index'] is not None:
            payload['chain'] = dict(status='broken', break_index=rows.index(posted[dc['break_index']]), daily=True,
                                    note="the day's printed ending balance stops matching that day's activity here")
        else:
            payload['chain'] = dict(status='broken', break_index=rows.index(posted[broken_at]),
                                    note='the printed running balance stops matching the amounts at this row')
        return payload
    except Exception:
        return payload

# ---- v3.7.3 item 1c: day-grouped portal tables (the Chase-for-Business
# "Printed from" export, mtd44). Layout facts, verified on the real file:
#   * table header "Date Description Type Amount Balance", reprinted per page
#   * rows NEWEST-FIRST; the date prints ONLY on the first row of each day —
#     same-day rows below it have an empty date cell
#   * every transaction's FIRST line ends "<amount> <balance>", both $-marked;
#     continuation lines (wrapped descriptions) carry no money tail
#   * a "Pending" block sits ABOVE the first dated row; its rows have no date
#     and print the balance as a dash/em-dash ("_", "-", "_—", "—")
# The generic itemizer captured only the 17 date-carrying rows of a ~60-row
# document — including missing a +$190,000 FEDWIRE CREDIT — and served it as
# a confident table. This path claims every first line and inherits the
# current day's date down each block.
_DG_HDR = re.compile(r'(?im)^\s*Date\s+Description\s+(?:Type\s+)?Amount\s+Balance\s*$')
_DG_TAIL = re.compile(r'(?P<amt>[-−(]?\s?\$\s?-?[\d,]+\.\d{2}\)?)\s+'
                      r'(?P<bal>-?\$\s?-?[\d,]+\.\d{2}|[-_—–~.]{1,3})\s*$')
_DG_JUNK = re.compile(r'(?i)member\s+fdic|equal\s+opportunity|©|\bpage\s+\d+\s+of\b|'
                      r'^showing\b|^transactions?$|^uncollected\s+funds')

def _day_grouped_rows(text):
    """Collect transactions from a day-grouped portal table. Returns the txn
    list (same row shape the generic loop builds: date, description, amount
    SIGNED AS PRINTED, balance, page, section='unknown', _src=None,
    pending=True on pending-block / dash-balance rows) or None when the text
    is not this layout. Never raises — callers treat any error as None."""
    try:
        if not _DG_HDR.search(text):
            return None
        txns = []
        cur_date = None          # the day-group's printed date, e.g. "Aug 14, 2026"
        pend = False             # inside an explicit Pending block
        seen_hdr = False
        n_dated = n_inherited = 0
        paged = '\f' in text
        page = 1 if paged else None
        for raw in text.split('\n'):
            if paged and '\f' in raw:
                page += raw.count('\f')
            s = raw.strip()
            if not s:
                continue
            if _DG_HDR.match(s):
                seen_hdr = True
                continue                      # header reprints never break a block
            if not seen_hdr:
                continue                      # page furniture above the table
            m_p = re.match(r'(?i)^pending\b\s*(?:transactions?\b)?\s*', s)
            if m_p:
                pend = True
                s = s[m_p.end():].strip()
                if not s:
                    continue
            elif re.match(r'(?i)^posted\b\s*(?:transactions?\b)?\s*$', s):
                pend = False
                continue
            dm = _itemizer_date_match(s)
            mt = _DG_TAIL.search(s)
            if mt and (not dm or mt.start() > (dm.end() if dm else 0)):
                amt = _f(mt.group('amt'))
                if amt is None:
                    continue
                baltok = mt.group('bal')
                bal = _f(baltok) if '$' in baltok else None   # dash = no balance yet
                if dm:
                    cur_date = s[:dm.end()].strip().rstrip(',')
                    pend = False              # first dated row ends the pending block
                    n_dated += 1
                elif cur_date is not None and not pend and bal is not None:
                    n_inherited += 1
                desc = s[(dm.end() if dm else 0):mt.start()]
                desc = re.sub(r'\s+', ' ', desc).strip(' -—–_~"\'')
                # pending: explicit block, a dash balance, or above the first date
                is_pend = pend or bal is None or (not dm and cur_date is None)
                row = dict(date=(cur_date if not is_pend else
                                 (cur_date if dm else None)),
                           description=desc[:120], amount=round(amt, 2),
                           balance=(round(bal, 2) if (bal is not None and not is_pend)
                                    else None),
                           page=page, section='unknown', _src=None)
                if is_pend:
                    row['pending'] = True
                txns.append(row)
            elif txns and not SUMMARY_RE.match(s) and not _DG_JUNK.search(s):
                # wrapped description — belongs to the row it sits under
                d = txns[-1]['description']
                if len(d) < 120:
                    txns[-1]['description'] = (d + ' ' + re.sub(r'\s+', ' ', s)).strip()[:120]
        # the layout gate: this path only claims a table that really is
        # day-grouped — several dated rows AND several undated first lines
        # that inherited a date. Anything else falls back to the generic loop.
        if len(txns) < 8 or n_dated < 2 or n_inherited < 3:
            return None
        return txns
    except Exception:
        return None

# v3.9.1 - the letter-spaced cores wrap a row across a page break: the wire's
# sender is on page 1 and its reference on page 2, with the whole page heading
# in between. When the same section simply continues, the heading is lifted out
# so the row keeps its own words. Only these cores print this exact shape.
_CONT_TITLE = r'(?:Deposits and additions|Withdrawals and deductions)'
_CONT_TOP = re.compile(r'\n[ \t\n]*\f(?:[^\n]*\n){1,16}?[^\n]*\(Continued\)[ \t]*\n'
                       r'(?:[ \t]*\n)*(' + _CONT_TITLE + r')[ \t]*\n[ \t]*Date[ \t]+Description[^\n]*\n')

def _join_page_breaks(text):
    def fix(m):
        before = re.findall(r'(?m)^' + _CONT_TITLE + r'[ \t]*$', text[:m.start()])
        return '\n\f' if before and before[-1].strip() == m.group(1) else m.group(0)
    return _CONT_TOP.sub(fix, text)

def itemize_transactions(text, expected_gross=None):
    """Generic deterministic transaction itemizer for the transaction table.

    Returns dict(transactions=[{date, description, amount, balance, page, section}],
                 summary={credit_total, debit_total, count},
                 verification={tie, control_total, delta},
                 chain={status, break_index, note},
                 sign_corrections=N, proven=bool,
                 box=<printed summary box or None>,        # v3.7.0
                 box_reconciled=bool,                      # v3.7.0: ties the box
                 sign_mode='columns'|'balance'|'printed'|'sections'|'unproven',
                 orphan_money_lines=N,                     # v3.7.1: wrapped rows
                 incomplete=True,                          # v3.7.1: rows missing
                 box_contradiction={credit_total, box_deposits, debit_total,
                                    box_withdrawals, side},   # v3.7.1
                 box_debit_gap={debit_total, box_withdrawals, credit_total,
                                box_deposits}).               # v3.7.1
    orphan_money_lines / incomplete / box_contradiction / box_debit_gap are
    only present when they fire; 'balance' means every sign came from the printed balance
    MOVEMENT (proof, not a section guess).

    amount is SIGNED (credits positive, debits negative); balance is the printed
    running balance when the layout carries one; page is derived from pdftotext's
    form-feed page breaks; chain walks printed balances against the amounts so a
    doctored statement (amounts and balances that disagree) surfaces immediately.

    v3.3.0 verification contract (Paulie 2026-08-12, "Pull option is fine"):
    signs are PROVEN, never guessed — where rows carry printed balances, each
    row's sign is derived from the balance movement itself; `proven` is True only
    when the credits tie the printed control total, OR the balance chain
    verifies, OR the caller's expected_gross (the deal's stored monthly total)
    matches the credit sum. Unproven tables are never served — the app shows the
    pull gate instead. Never raises — any internal error returns the empty shape."""
    out = dict(transactions=[],
               summary=dict(credit_total=0.0, debit_total=0.0, count=0),
               verification=dict(tie=None, control_total=None, delta=None),
               chain=dict(status='no_balances', break_index=None, note=None),
               sign_corrections=0, sign_known_frac=0.0, proven=False,
               box=None, box_reconciled=False, sign_mode='unproven')
    try:
        if not text:
            return out
        text = _join_page_breaks(_glue_currency(text))   # stored texts may predate v3.9.1
        # v3.7.0: the file's printed summary box rides along (single-account
        # files only — a combined statement has one box per account and the
        # per-section control totals already cover it)
        _boxes = read_summary_box(text)
        box = dict(_boxes[0]) if len(_boxes) == 1 else None
        out['box'] = box
        has_bal = has_balance_column(text)
        paged = '\f' in text                     # pdftotext -layout: \f between pages
        page = 1 if paged else None
        section = None                           # 'credit' | 'debit' | 'balances' | None
        b1 = b2 = None                           # WF-style column boundaries (Credits|Debits|balance)
        flip = False                             # True: debit column left of credit
        geom2 = False                            # geometry came from _twocol_hdr
        hdr_buf = []                             # rolling multi-line header window
        txns, anchors = [], []                   # anchors: beginning-balance resets (txn index, value)
        orphan_money = 0                         # money-only lines w/ no date
        unclaimed_money = 0                      # v3.7.3 item 1d: undated lines that
                                                 # CARRY money but were never claimed as rows
        check_seen = set()                       # (check_no, cents) already itemized (fix3)
        pend = False                             # inside a 'Pending' block (v3.6.0)
        buf = []                                 # v3.6.0 wrapped-row description buffer
        # v3.7.3 item 1c — day-grouped portal tables get their own collector;
        # when it claims the file the generic loop below never runs (its rows
        # feed the SAME sign/chain/guard pipeline that follows the loop)
        _dg_rows = _day_grouped_rows(text)
        if _dg_rows is not None:
            txns = _dg_rows
        def _flush_buf():
            """Buffered undated lines were CONTINUATION of the previous row
            (they weren't claimed as the next row's description) — append them
            to it, capped at today's 120 chars. Drops silently with no row.
            fix3: never onto a register-emitted check ('Check 10504' was
            collecting 'Page 3 of 4  Date Description $ Amount' page junk —
            a register row's caption is complete by construction)."""
            if buf and txns and not txns[-1].get('_reg'):
                extra = re.sub(r'\s+', ' ', ' '.join(buf)).strip()
                if extra:
                    txns[-1]['description'] = (txns[-1]['description'] + ' ' + extra).strip()[:120]
            buf.clear()
        for raw in (text.split('\n') if _dg_rows is None else ()):
            if paged and '\f' in raw:
                page += raw.count('\f')
                hdr_buf.clear()
            ln = raw.rstrip()
            low = ln.strip().lower()
            # ---- section state ----
            if low.startswith('*start*'):        # Chase marker blocks
                _flush_buf()
                b1 = b2 = None                   # fix4b: a real section header
                if 'deposits and additions' in low:   # outranks stale geometry
                    section = 'credit'
                elif 'daily ending balance' in low:
                    section = 'balances'         # daily balances are not transactions
                else:
                    section = 'debit'            # withdrawals / atm / checks / fees blocks
                continue
            if low.startswith('*end*'):
                _flush_buf()
                section = None
                continue
            # ---- v3.6.0 Wright-Patt-style Pending/Posted blocks: the file
            # prints its own minus signs, so neither header assigns a sign —
            # 'Pending' tags the rows (not ledger yet), 'Posted' is a reset ----
            # v3.7.1: US Bank / Wolinsky portal exports print the same two
            # blocks as "Pending Transactions" / "Posted Transactions"
            if low in ('pending', 'posted', 'pending transactions', 'posted transactions'):
                _flush_buf()
                pend = low.startswith('pending')
                section = None
                continue
            # ---- v3.7.0 summary-box lines are NEVER sections or rows: Maine's
            # "Withdrawals / Misc Debits  94  207,204.83" matched CREDIT_END
            # and flipped every following row to a debit (May itemized $0 in /
            # $428,705.22 out and SERVED it). A box beginning line still
            # anchors the chain — with the sign-safe box parser, because the
            # April figure is a trailing space-minus negative. ----
            if not _itemizer_date_match(ln):
                bxl = _parse_box_line(ln)
                if bxl:
                    buf.clear()
                    if bxl['field'] == 'beginning' and bxl['value'] is not None:
                        anchors.append((len(txns), bxl['value']))
                    continue
            if 'Credits' in ln and 'Debits' in ln and 'balance' in ln:
                # positional header (same convention as _wf); recompute per page —
                # continued pages print the table at different offsets
                _flush_buf()
                c, d, b = ln.index('Credits'), ln.index('Debits'), ln.index('balance')
                if c < d < b:
                    b1, b2 = (c + d) // 2, (d + b) // 2
                continue
            # v3.7.0 unsigned two-column layouts (Maine Deposits|Withdrawals,
            # M&T CREDITS (+)|OTHER DEBITS (-)|DAILY BALANCE): geometry is
            # recomputed at every header reprint — continued pages shift
            hdr2 = _twocol_hdr(ln, hdr_buf)
            if hdr2:
                _flush_buf()
                b1, b2, flip = hdr2
                geom2 = True
                hdr_buf.clear()
                continue
            if ln.strip() and not AMT.search(ln) and not _itemizer_date_match(ln):
                hdr_buf.append(ln)
                del hdr_buf[:-2]
            if DAILY_SECTION_RE.match(ln.strip()):
                _flush_buf()
                section = 'balances'
                continue
            _lnd = _DECOR.sub('', ln)
            if CREDIT_START.match(_lnd) or _ITEM_CREDIT_HDR.match(_lnd):
                _flush_buf()
                section = 'credit'
                b1 = b2 = None                   # fix4b: real header resets geometry
                flip = False
                continue
            if CREDIT_END.match(_lnd) or _ITEM_DEBIT_HDR.match(_lnd):
                # v3.7.0: only a real section HEADER changes section state — a
                # summary line carrying a count+amount pair from the box never
                # does (the box guard above catches the labeled forms; this
                # catches count+amount variants with unrecognized labels)
                if re.search(r'\b\d{1,4}\s+\$?[\d,]+\.\d{2}\s*\**\s*$', ln):
                    buf.clear()
                    continue
                _flush_buf()
                section = ('balances' if _BAL_SECTION.search(ln.strip()[:40]) else
                           'debit' if _DEBIT_SECTION.search(ln) else None)
                # fix4b: a REAL section header (this branch is only reached
                # for headers, never for box/summary lines) starts a signed
                # region — a stale fee-schedule/table geometry from an earlier
                # page must never override it and flip the block's signs
                b1 = b2 = None
                flip = False
                continue
            mb = _BEGBAL_LINE.search(ln)
            if mb and not DATE_LINE.match(ln):
                buf.clear()
                v = _f(mb.group(2))              # chain re-anchors here (combined
                if v is not None:                # statements: each account restarts)
                    anchors.append((len(txns), v))
                continue
            # ---- transaction rows ----
            if section == 'balances':
                continue
            dm = _itemizer_date_match(ln)
            if not dm or SUMMARY_RE.match(ln):
                # ---- v3.6.0 wrapped rows: undated text can be the NEXT row's
                # description (printed above its dated line) or the PREVIOUS
                # row's continuation — buffer it; the next dated/header line
                # decides which. Blanks, totals, column headers and balance
                # lines are boundaries, never descriptions. ----
                s = ln.strip()
                if s and not AMT.sub('', s).strip(' $*.-'):
                    orphan_money += 1            # the amount of a wrapped row
                elif (s and not SUMMARY_RE.match(ln) and not BAL_COL_HDR.search(ln)
                        and not _STMT_ROW.match(s)
                        and re.search(r'[-−(]?\s?\$\s?-?[\d,]+\.\d{2}', s)):
                    # v3.7.3 item 1d — an undated line carrying a $-amount that
                    # no row will ever claim (it gets buffered as description
                    # text). One or two are wrapped-row noise; MANY of them
                    # mean the table is missing real transactions (mtd44: 40+
                    # of these vs 17 captured rows, one a $190,000 credit)
                    unclaimed_money += 1
                if (not s or SUMMARY_RE.match(ln) or BAL_COL_HDR.search(ln)
                        or re.match(r'(?i)^\s*(ending|closing|new|available)\s+balance', s)):
                    _flush_buf() if BAL_COL_HDR.search(ln) else buf.clear()
                elif len(buf) < 3:
                    buf.append(s)
                continue
            vals = [(m, _f(m.group())) for m in AMT.finditer(ln)]
            vals = [(m, v) for m, v in vals if v is not None]
            if not vals:
                # a dated line with no money on it reads like a description
                # that merely STARTS with a date — treat it as wrapped text
                if len(buf) < 3 and ln.strip():
                    buf.append(ln.strip())
                continue
            # ---- v3.7.0: a DATED statement line is still not a transaction —
            # M&T prints "09/01/2025  BEGINNING BALANCE  ($3,827.37)" as a
            # table row; a beginning-balance row anchors the chain and is
            # excluded, every other balance row is just excluded ----
            _probe = re.sub(r'\s+', ' ', AMT.sub(' ', ln[dm.end():])).strip()
            if _STMT_ROW.match(_probe):
                if re.match(r'(?i)^(beginning|previous|opening)\s+balance', _probe):
                    anchors.append((len(txns), vals[-1][1]))
                buf.clear()
                continue
            # multi-column check register (Truist prints 3 checks per row): every
            # money token on the row is its own dated check — emit one txn each.
            # v3.7.0: column geometry (b1) no longer disables this — Maine's
            # "Checks Paid" register follows its two-column table, and reading
            # a 3-check row positionally served one check as a CREDIT
            if section == 'debit':
                tuples = _CHECK_TUPLE.findall(ln)
                # fix3: a register prints its LAST row half-empty ("6/29
                # 10163*  3,714.97" — one column filled) — that row is still a
                # register check, and skipping the dedupe here left it
                # double-counted against its signed "Check-Inclearing 10163"
                # body row. Register-form = nothing but the check number and
                # skip-star around the amount.
                if (len(tuples) == 1 and len(vals) == 1
                        and re.fullmatch(r'\*?\s*\d{2,6}\s*\*?',
                                         AMT.sub(' ', ln[dm.end():]).strip() or '-')):
                    cd, cn, ca = tuples[0]
                    cv = _f(ca)
                    if cv is not None:
                        key_ = (cn, int(round(abs(cv) * 100)))
                        buf.clear()
                        if not (cn and key_ in check_seen):
                            if cn:
                                check_seen.add(key_)
                            txns.append(dict(date=cd,
                                             description=(f'Check {cn}' if cn else 'Check'),
                                             amount=round(-abs(cv), 2), balance=None,
                                             page=page, section='debit', _src='sec',
                                             _reg=True))
                        continue
                if len(tuples) >= 2:
                    # fix3: FSCB reprints checks in a serial register AND a
                    # page-4 image index after the signed debit body — every
                    # (check_no, amount) pair is emitted ONCE; reprints of an
                    # already-itemized check are skipped. A row whose tuple
                    # count mismatches its money-token count is only swallowed
                    # when every captured check is a known reprint (the image
                    # index's stray "0  $26,565.84" deposit-image entry rode
                    # in as a phantom debit otherwise); anything else falls
                    # through to the normal row path exactly as before.
                    _ck = [(cn, int(round(abs(_f(ca)) * 100)))
                           for cd, cn, ca in tuples if _f(ca) is not None]
                    all_seen = bool(_ck) and all(cn and (cn, c) in check_seen
                                                 for cn, c in _ck)
                    if len(tuples) == len(vals) or all_seen:
                        buf.clear()              # page junk is never a caption
                        for cd, cn, ca in tuples:
                            cv = _f(ca)
                            if cv is None:
                                continue
                            key_ = (cn, int(round(abs(cv) * 100)))
                            if cn and key_ in check_seen:
                                continue         # register/index reprint
                            if cn:
                                check_seen.add(key_)
                            txns.append(dict(date=cd,
                                             description=(f'Check {cn}' if cn else 'Check'),
                                             amount=round(-abs(cv), 2), balance=None,
                                             page=page, section='debit', _src='sec',
                                             _reg=True))
                        continue
            amount = balance = None
            sec = section
            src = 'sec' if section in ('credit', 'debit') else None
            # v3.7.1: a row is only judged by the column grid when it IS on that
            # grid. A continued page that does not reprint its header is often
            # printed on a different one — Wolinsky page 2 put the running
            # BALANCE where page 1 put withdrawals, and the stale geometry read
            # 51 balances as deposits (\$141k of phantom revenue). When the
            # header declares a balance column, a real row of that table puts a
            # money token to the RIGHT of b2; a multi-token row that does not is
            # off-grid and gets NO column sign.
            _ongrid = (b1 is not None
                       and (b2 >= 10 ** 9 or len(vals) < 2
                            or any(m.end() > b2 for m, _v in vals)))
            if _ongrid:
                use = vals
                if b2 >= 10 ** 9:
                    # fix4a: two-column (no balance) layouts — a decimal INSIDE
                    # the description ("ACH PAYMENT INV 4471.50 VENDOR CO",
                    # ending left of b1) must never read as the credit-column
                    # amount; the row's real figure is the RIGHTMOST money
                    # token, signed by ITS column. A genuine column figure has
                    # nothing but whitespace after it (up to the next money
                    # token or EOL); a description number is followed by more
                    # description text — drop those from column judgment.
                    use = []
                    for k, (m, v) in enumerate(vals):
                        nxt = vals[k + 1][0].start() if k + 1 < len(vals) else len(ln)
                        if re.search(r'[A-Za-z]', ln[m.end():nxt]):
                            continue             # description-embedded number
                        use.append((m, v))
                    if not use:
                        continue                 # money only inside the description
                cr = db_ = None                  # column position decides the side
                for m, v in use:
                    e = m.end()
                    if e <= b2 and v == 0:
                        continue                 # "$0.00" is an EMPTY cell, not
                    if e <= b1:                  # an amount (C-Guy prints a zero
                        cr = v                   # in the unused money column)
                    elif e <= b2:
                        db_ = v
                    else:
                        balance = v
                if flip:                         # debit column printed on the LEFT
                    cr, db_ = db_, cr
                if b2 >= 10 ** 9 and cr is not None and db_ is not None:
                    # fix4a: clean money tokens genuinely occupy BOTH amount
                    # columns — the layout can't say which side this row is,
                    # so demote to 'unknown' (printed sign) rather than guess
                    amount, sec, src = use[-1][1], 'unknown', None
                elif cr is not None:
                    amount, sec, src = abs(cr), 'credit', 'col'
                elif db_ is not None:
                    amount, sec, src = -abs(db_), 'debit', 'col'
                else:
                    continue                     # balance-only row, no transaction
            else:
                nums = [v for _, v in vals]
                if has_bal and len(nums) >= 2:   # last token = balance (same
                    balance, amt = nums[-1], nums[-2]   # convention as _amount_from)
                else:
                    amt = nums[-1]
                if sec == 'credit':
                    amount = abs(amt)
                elif sec == 'debit':
                    amount = -abs(amt)
                else:
                    amount, sec = amt, 'unknown'   # trust the printed sign
            own = re.sub(r'\s+', ' ', AMT.sub(' ', ln[dm.end():])).strip()
            # strip the '-' no-balance placeholder Wright-Patt prints (v3.6.0)
            own = own.strip(' -')
            if own:
                _flush_buf()                     # buffered lines belonged to the row above
                desc = own[:120]
            else:
                # v3.6.0 wrapped row: the dated line carries only amount(s) —
                # its description was printed on the line(s) above it
                desc = re.sub(r'\s+', ' ', ' '.join(buf)).strip()[:120]
                buf.clear()
            row = dict(date=ln[:dm.end()].strip().rstrip(','), description=desc,
                       amount=round(amount, 2),
                       balance=(round(balance, 2) if balance is not None else None),
                       page=page, section=sec, _src=src)
            if pend:
                row['pending'] = True            # not ledger yet — never chained
                row['balance'] = None
            if amount < 0:                       # fix3: signed check rows seed the
                mck = _CHECK_NO.match(desc)      # register/index dedupe set
                if mck:
                    check_seen.add((mck.group(1), int(round(abs(amount) * 100))))
            txns.append(row)
        # ---- balance-delta sign proof (v3.3.0): where consecutive rows carry
        # printed balances, the balance MOVEMENT proves each row's sign — section
        # guessing can be wrong, the ledger can't. Rows between balance-carrying
        # rows keep their section sign. ----
        bal_rows = [i for i, t in enumerate(txns) if t['balance'] is not None]
        corrected = 0
        # v3.6.0: when the file prints its OWN minus signs (both explicitly-
        # negative and non-negative amounts among the section-less rows — the
        # Wright-Patt layout), the printed signs are authoritative and the
        # delta walk below must NOT second-guess them: these exports commonly
        # list rows newest-first, where a forward delta belongs to the row
        # ABOVE, and the walk was flipping correct signs. Unsigned layouts
        # (PenAir columns and friends) keep the balance proof exactly as-is.
        # v3.7.0 STRICT (fix5): signs_printed needs >=3 explicitly negative
        # amounts AND >=2 non-negative among the section-less rows — a single
        # parenthesized balance-style row must never flip a whole unsigned
        # table to "as printed" (the M&T failure: "($3,827.37)" was the lone
        # negative, so 133 unsigned rows served as all-positive), and TWO
        # parenthesized reversal rows can't either (the a4 repro: 4 unsigned
        # debits + 2 "(10.00)" reversals served as 4 credits). A real signed
        # export (Wright-Patt: 8 minus rows, 6 plain) still qualifies.
        unk = [t for t in txns if t['section'] == 'unknown']
        _neg = sum(1 for t in unk if t['amount'] < 0)
        _pos = sum(1 for t in unk if t['amount'] >= 0)
        signs_printed = _neg >= 3 and _pos >= 2
        if len(bal_rows) >= 2 and not signs_printed:
            prev_bal = anchors[0][1] if (anchors and anchors[0][0] == 0) else None
            for i in bal_rows:
                t = txns[i]
                if prev_bal is not None:
                    delta = round(t['balance'] - prev_bal, 2)
                    if delta != 0 and abs(abs(delta) - abs(t['amount'])) <= 0.02:
                        proven_amt = round(abs(t['amount']) * (1 if delta > 0 else -1), 2)
                        if proven_amt != t['amount']:
                            corrected += 1
                            t['amount'] = proven_amt
                        # v3.5.0: a delta that matches the amount PROVES the sign
                        # either way — the row's sign is balance-proof, not a guess
                        t['section'] = 'credit' if delta > 0 else 'debit'
                        t['_src'] = 'delta'
                prev_bal = t['balance']
        # ---- v3.7.7: KeyBank paper-check GRID (Maharjan Group). The register
        # prints check-FIRST triplets, three per row, under a repeated column
        # header — " 1  4-22  $915.21  *103  4-20  1,500.00  *138  4-2  ..."
        # — and no row starts with a date, so the dated-row loop above never
        # saw a single check: the debit side read $12,326.70 short and the
        # ledger reconstruction (rightly) refused to publish an ADB from a
        # curve it knew was incomplete. The '*' marks a break in check
        # sequence, not arithmetic.
        # The grid SPLITS across page breaks (June prints two header blocks,
        # one "Paper Checks Paid" subtotal after the last) — so blocks
        # ACCUMULATE until a subtotal line flushes them: tie -> emit all,
        # miss -> drop all. A run of blocks that never meets a subtotal is
        # emitted as read (there is nothing printed to check against).
        _CKGRID_HDR = re.compile(r'(?i)^\s*(?:check\s+date\s+amount\s*){2,}$')
        _CKGRID_ROW = re.compile(r'\*?\s*(\d{1,5})\s+(\d{1,2})[-/](\d{1,2})\s+'
                                 r'\$?([\d,]+\.\d{2})')
        _lines_all = text.split('\n')
        _pending_grid = []

        def _flush_grid(rows):
            for cn, mm, dd, ca in rows:
                cv = _f(ca)
                if cv is None:
                    continue
                _k = (cn, int(round(abs(cv) * 100)))
                if cn and _k in check_seen:
                    continue
                if cn:
                    check_seen.add(_k)
                txns.append(dict(date=f'{int(mm)}/{int(dd)}',
                                 description=f'Check {cn}',
                                 amount=round(-abs(cv), 2), balance=None,
                                 page=None, section='debit', _src='sec',
                                 _reg=True))
        for _gi, _gl in enumerate(_lines_all):
            _mt = re.match(r'(?i)^\s*(?:total\s+)?(?:paper\s+)?checks\s+paid\s+'
                           r'\$?([\d,]+\.\d{2})', _gl.strip())
            if _mt and _pending_grid:
                _gsum = round(sum(_f(a) or 0 for _, _, _, a in _pending_grid), 2)
                if abs(_gsum - (_f(_mt.group(1)) or 0)) <= 0.02:
                    _flush_grid(_pending_grid)
                _pending_grid = []               # miss -> dropped, honestly
                continue
            if not _CKGRID_HDR.match(_gl):
                continue
            for _sub in _lines_all[_gi + 1:_gi + 45]:
                _s = _sub.strip()
                if not _s:
                    continue
                if re.match(r'(?i)^\s*(?:total\s+)?(?:paper\s+)?checks\s+paid\b', _s):
                    break                        # subtotal line handles the flush
                trip = _CKGRID_ROW.findall(_sub)
                residue = _CKGRID_ROW.sub('', _sub).replace('*', '').strip()
                if not trip or residue:
                    break                        # left the grid block
                _pending_grid.extend(trip)
        if _pending_grid:
            _flush_grid(_pending_grid)           # no subtotal printed anywhere
        out['sign_corrections'] = corrected
        # ---- v3.5.0 carbon-copy confidence: what fraction of rows carry a sign
        # we can stand behind? v3.7.0: ONLY (a) a positional column, (b) a real
        # section header, (c) a balance-delta proof, or (d) genuinely printed
        # signs count — provenance is tracked per row (_src), never inferred
        # after the fact. A signless export (every amount bare/positive, the
        # US Bank portal case) still counts 0 and still gates.
        out['sign_known_frac'] = (round(sum(1 for t in txns
                                            if t.get('_src') in ('col', 'sec', 'delta')
                                            or (t['section'] == 'unknown' and signs_printed))
                                        / len(txns), 4) if txns else 0.0)
        # honest sign provenance for the app layer (v3.7.0):
        # columns > balance > printed > sections > unproven
        _n_col = sum(1 for t in txns if t.get('_src') == 'col')
        _n_sec = sum(1 for t in txns if t.get('_src') in ('sec', 'delta'))
        # v3.7.1: a row whose sign came from the BALANCE MOVEMENT is the
        # strongest evidence the file carries — the ledger cannot lie about the
        # direction it moved — yet v3.7.0 lumped `_src='delta'` in with the
        # section GUESS and reported both as 'sections'. SRA GLOBAL 8/9/10.pdf
        # is the case: all 52 rows are delta-proven and the app was showing the
        # deal as sign-guessed. Count delta on its own and give it its own mode,
        # ranked just under 'columns' (positional geometry needs no anchor).
        # Ranked BELOW 'columns' on purpose so nothing that reads as 'columns'
        # today changes mode — this only relabels tables that were 'sections'.
        _n_del = sum(1 for t in txns if t.get('_src') == 'delta')
        _n_gue = _n_sec - _n_del                 # pure section guesses
        if (txns and _n_col > 0 and _n_col >= _n_sec
                and out['sign_known_frac'] >= 0.8):
            # v3.7.1: 'columns' is a CLAIM OF PROOF and needs the same coverage
            # bar 'sections' has. Wolinsky's export prints its column header on
            # page 1 only: 33 column-proven rows, then 51 rows read with no
            # geometry at all (their running BALANCE became the amount, $141k of
            # 'deposits'). A table that is 39% proven is not a proven table.
            out['sign_mode'] = 'columns'
        elif (txns and _n_del > 0 and _n_del >= _n_gue
                and out['sign_known_frac'] >= 0.8):
            out['sign_mode'] = 'balance'         # proven by the printed ledger
        elif txns and signs_printed:
            out['sign_mode'] = 'printed'
        elif txns and _n_sec > 0 and out['sign_known_frac'] >= 0.8:
            out['sign_mode'] = 'sections'
        else:
            out['sign_mode'] = 'unproven'
        # v3.7.1: a layout that prints amounts on their own line (Southern Bank
        # wraps EVERY row: "10/05/2025 XX8414 PURCHASE ..." then a bare
        # "$11.00   $881.50") itemizes only the handful of rows that happen to
        # fit on one line — 37 of 99 on Breakers Plus Oct. Such a table must
        # never be sold as complete, whatever its signs look like.
        out['orphan_money_lines'] = orphan_money
        out['unclaimed_money_lines'] = unclaimed_money      # v3.7.3 item 1d
        posted_rows = [t for t in txns if not t.get('pending')]
        credit_total = round(sum(t['amount'] for t in posted_rows if t['amount'] > 0), 2)
        debit_total = round(sum(-t['amount'] for t in posted_rows if t['amount'] < 0), 2)
        out['transactions'] = txns
        out['summary'] = dict(credit_total=credit_total, debit_total=debit_total, count=len(txns))
        # combined statements print one control total PER account — the itemized
        # rows span all of them, so the tie target is the sum across sections
        cts = [control_total(seg) for _, seg in split_accounts(text)]
        cts = [c for c in cts if c is not None]
        ct = round(sum(cts), 2) if cts else control_total(text)
        if ct is not None:
            tol = max(2.0, abs(ct) * 0.005)      # same tolerance rule finalize() uses
            out['verification'] = dict(tie=(abs(credit_total - ct) <= tol),
                                       control_total=ct,
                                       delta=round(credit_total - ct, 2))
        # ---- balance chain: printed balances must equal prior balance + amounts ----
        anchor_at = {}
        for idx, v in anchors:
            anchor_at[idx] = v
        prev, acc, checks, broken_at = None, 0.0, 0, None
        for i, t in enumerate(txns):
            if i in anchor_at:
                prev, acc = anchor_at[i], 0.0
            if t.get('pending'):
                continue                         # not ledger yet (v3.6.0)
            acc += t['amount']
            if t['balance'] is None:
                continue
            if prev is not None and abs(t['balance'] - (prev + acc)) > 0.02:
                broken_at = i                    # first break only; later rows re-sync
                break
            checks += 1 if prev is not None else 0
            prev, acc = t['balance'], 0.0
        if broken_at is not None:
            # before crying "edited statement", try order-free assembly — portal
            # exports print newest-first / batched orders the linear walk can't follow
            asm = assemble_chain(txns, beginning=(anchor_at.get(0)))
            if asm['ok']:
                for i in asm['date_flags']:
                    txns[i]['date_check'] = True
                out['chain'] = dict(
                    status='verified', break_index=None, assembled=True,
                    date_flags=asm['date_flags'],
                    note=('every row is proven by the ledger; the rows are shown in the '
                          'statement\'s own order'
                          + (f" — {len(asm['date_flags'])} row date(s) don't match the ledger's "
                             f"order and are flagged for a look" if asm['date_flags'] else '')))
            else:
                dc = daily_chain_check(txns, beginning=(anchor_at.get(0) or _begbal(text)))
                if dc['ok']:
                    out['chain'] = dict(status='verified', break_index=None, daily=True,
                                        note='balances here are day-ending balances — verified day by day')
                elif dc['break_index'] is not None:
                    out['chain'] = dict(status='broken', break_index=dc['break_index'], daily=True,
                                        note="the day's printed ending balance stops matching that day's activity here")
                else:
                    out['chain'] = dict(status='broken', break_index=broken_at,
                                        note='the printed running balance stops matching the amounts at this row')
        elif checks:
            out['chain'] = dict(status='verified', break_index=None, note=None)
        elif txns:
            # weaker anchor: beginning + all amounts should land on ending.
            # Conservative on purpose — a false fraud alarm costs more than a
            # missed one, so 'broken' needs the credit tie to have failed too.
            beg, end = _begbal(text), _endbal(text)
            if end is None:                       # Truist: "Your new balance as of ..."
                mnb = _NEWBAL_LINE.search(text)
                end = _f(mnb.group(1)) if mnb else None
            if beg is not None and end is not None:
                delta = round(beg + sum(t['amount'] for t in posted_rows) - end, 2)
                if abs(delta) <= 0.02:
                    out['chain'] = dict(status='verified', break_index=None, note=None)
                elif abs(delta) > max(2.0, abs(end) * 0.005) and out['verification']['tie'] is False:
                    out['chain'] = dict(status='broken', break_index=None,
                                        note=f'beginning balance plus activity misses the ending balance by ${abs(delta):,.2f}')
                elif abs(delta) > 0.02:
                    out['chain'] = dict(status='no_balances', break_index=None,
                                        note='beginning-to-ending check was off, but the deposit total verified — rows may span sections we could not read')
        # ---- proven: signs and totals are demonstrated, not guessed (v3.3.0).
        # True only when the credits tie the bank's printed total, OR the balance
        # chain verifies end to end, OR the caller's expected gross (the deal's
        # stored monthly total) matches the credit sum. ----
        # ---- v3.7.0 box reconciliation: the carbon copy must tie the bank's
        # own printed box — signed credits vs deposits_total AND signed debits
        # vs withdrawals_total (+ service charges, which M&T prints as its own
        # "LESS SERVICE CHARGES" line but posts inside the debit column) —
        # or beginning + net must land on ending to the penny. ----
        if box and txns:
            dep, wd = box['deposits_total'], box['withdrawals_total']
            svc = box['service_charges'] or 0.0
            tie_c = (dep is not None
                     and abs(credit_total - dep) <= max(2.0, abs(dep) * 0.005))
            wd_t = (wd + svc) if wd is not None else None
            tie_d = (wd_t is not None
                     and (abs(debit_total - wd_t) <= max(2.0, abs(wd_t) * 0.005)
                          or abs(debit_total - wd) <= max(2.0, abs(wd) * 0.005)))
            # v3.7.1: the box's own identity verdict gates reconciliation. A box
            # whose printed arithmetic does not close (validate_box identity
            # 'off'/'untestable') cannot referee anything on the BALANCE side:
            # its withdrawals_total, beginning and ending are exactly the fields
            # validate_box refuses to publish. twitch auto transport 10.pdf is
            # the case — an untrustworthy box was "reconciling" a table whose
            # credits miss the printed deposits by $2,000. deposits_total stays
            # exempt (see validate_box), so tie_c itself is computed ungated.
            ok_box = tie_c and tie_d and box_trusted(box)
            if (not ok_box and box_trusted(box)
                    and box['beginning'] is not None and box['ending'] is not None):
                ok_box = abs(box['beginning'] + credit_total - debit_total
                             - box['ending']) <= 0.01
            out['box_reconciled'] = ok_box
        # ---- v3.7.1 SAFETY: signs that only came from section guessing (or from
        # nothing) must never outrank the bank's own printed box. When the box
        # prints a deposits/withdrawals total and the table disagrees, the table
        # is demonstrably mis-signed: drop sign trust to zero and say so. ----
        if txns and orphan_money >= max(3, 0.10 * len(txns)) and not out['box_reconciled']:
            out['sign_mode'] = 'unproven'        # incomplete table, not a sign proof
            out['sign_known_frac'] = 0.0
            out['incomplete'] = True
        # ---- v3.7.3 item 1d: the honesty interlock. A table that captured
        # rows but left MANY money-bearing lines unclaimed (more than half as
        # many as the rows it kept) is missing transactions, whatever its
        # signs look like — the mtd44 shape: 17 date-carrying rows captured,
        # ~40 same-day continuation rows (one a +$190,000 wire) buffered away
        # as description text. Served confidently, that is a wrong table with
        # a straight face; marked incomplete, the app's existing honest path
        # serves box-or-nothing with the pull fallback instead. ----
        if (txns and unclaimed_money > 0.5 * len(txns)
                and not out['box_reconciled']):
            out['sign_mode'] = 'unproven'
            out['sign_known_frac'] = 0.0
            out['incomplete'] = True
        # v3.7.1: 'columns' USED to be exempt from the guard below, because when
        # the exemption was written the box reader parsed few boxes and could
        # not check its own arithmetic — a misread box would have accused a
        # correct positional table. It now self-validates (validate_box), so a
        # column-geometry table that disagrees with a box whose own identity
        # CLOSES is a real defect, not a box misparse: 26 tables in the two
        # corpora sit on a credit-side gap of up to $153k (Chateau Flooring
        # 3700 MAR 2025.pdf; Bustos & Associates 9.pdf $12,036) and said
        # nothing. Untrusted boxes keep the old exemption.
        _cols_gate = out['sign_mode'] != 'columns' or box_trusted(box)
        if box and txns and not out['box_reconciled'] and _cols_gate:
            _dep, _wd = box['deposits_total'], box['withdrawals_total']
            _svc = box['service_charges'] or 0.0
            # v3.7.1: a COLUMN-signed table gets a $250 floor under the usual
            # 0.5% band. Positional geometry already proves each row's SIDE, so
            # a small residue is the box counting something the table never
            # printed in the deposits column (interest, a reversal) — not a
            # mis-signed row, which is worth at least a transaction. M&T
            # testdeals/mt-sep.txt is the case that sets the floor: its rows
            # miss the box by $208.00 on $40,144.91 (0.52%, barely over the
            # band), and demoting it threw the month's recon_sum back to the
            # sectionless scan's bogus $75,240.70 — a rep-facing wrong number
            # in place of the honest $208 mismatch fix7 was written to publish.
            _ctol = max(2.0, abs(_dep or 0.0) * 0.005)
            if out['sign_mode'] == 'columns':
                _ctol = max(_ctol, 250.0)
            _cbad = _dep is not None and abs(credit_total - _dep) > _ctol
            # the DEBIT side of the box is only a referee when the box's own
            # arithmetic closes: withdrawals_total is one of the fields
            # validate_box refuses to publish on an identity!='ok' box, and an
            # untrustworthy one accuses a correct table. BRIAN MASSEY
            # AUTOMOTIVE 8.pdf: the box prints withdrawals 80,947.52 and misses
            # its own beginning+credits-debits=ending by $22,733, while the
            # table's 103,797.86 closes that identity to $114 — the box's
            # figure is the wrong one. deposits_total stays exempt (2 of 94
            # debit-side contradictions in the corpus ride on untrusted boxes).
            _dbad = (_wd is not None and box_trusted(box)
                     and abs(debit_total - (_wd + _svc)) > max(2.0, abs(_wd) * 0.005)
                     and abs(debit_total - _wd) > max(2.0, abs(_wd) * 0.005))
            # v3.7.1: on a COLUMN-GEOMETRY table the debit side alone is not
            # grounds for demotion when the credit side TIES the printed box —
            # what we publish is the credit total, and the bank just
            # corroborated it. sturgis enterprises 8/9/10.pdf is the case:
            # credits 96,853.77 / 258,649.04 / 307,145.37 land on the box's
            # deposits to the cent (and to $60 on Oct), while the debits miss
            # withdrawals by $1.3k-$4.1k of separately-printed fee lines.
            # Demoting those would erase $662k of corroborated revenue to
            # report a gap on a column we never publish. Record it and move on.
            if _dbad and not _cbad and out['sign_mode'] == 'columns':
                out['box_debit_gap'] = dict(
                    debit_total=debit_total, box_withdrawals=_wd,
                    credit_total=credit_total, box_deposits=_dep)
                _dbad = False
            if _cbad or _dbad:
                out['box_contradiction'] = dict(
                    credit_total=credit_total, box_deposits=_dep,
                    debit_total=debit_total, box_withdrawals=_wd,
                    side=('credits' if _cbad else 'debits'))
                out['sign_mode'] = 'unproven'
                out['sign_known_frac'] = 0.0
                if _cbad:
                    out['_credit_contradicted'] = True
        eg_ok = (expected_gross is not None
                 and abs(credit_total - expected_gross) <= max(2.0, abs(expected_gross) * 0.005))
        # a table whose CREDIT total is contradicted by the printed box can never
        # be 'proven' — whatever else ties, its credit column is wrong
        if out.pop('_credit_contradicted', False):
            out['proven'] = False
            for t in txns:
                t.pop('_src', None)
                t.pop('_reg', None)
            return out
        out['proven'] = bool(txns) and (out['verification']['tie'] is True
                                        or out['chain']['status'] == 'verified'
                                        or out['box_reconciled']
                                        or eg_ok)
        for t in txns:                           # provenance is internal only
            t.pop('_src', None)
            t.pop('_reg', None)
        return out
    except Exception:
        return dict(transactions=[],
                    summary=dict(credit_total=0.0, debit_total=0.0, count=0),
                    verification=dict(tie=None, control_total=None, delta=None),
                    chain=dict(status='no_balances', break_index=None, note=None),
                    sign_corrections=0, sign_known_frac=0.0, proven=False,
                    box=None, box_reconciled=False, sign_mode='unproven')

# ==================== ledger reconstruction (v3.3.0) ====================
def compute_ledger_stats(transactions, beginning=None, ending=None, period_days=None):
    """Reconstruct the daily ledger balance curve from itemized rows — the way
    Heron does it — so ADB and negative days exist even when the bank prints
    neither (Paulie 2026-08-12).

    Prefers printed running balances (last balance per date); otherwise walks
    beginning + cumulative signed amounts by date. ADB = mean of daily ENDING
    balances across the covered span, carrying the balance forward over days
    with no activity; period_days (e.g. the calendar month length) extends the
    span to the full period. Returns dict(adb, neg_days, days_covered,
    method='computed') or None when the curve can't be anchored (no beginning
    AND no printed balances) or a given ending disproves the reconstruction.
    Never raises."""
    try:
        rows = [t for t in (transactions or [])
                if isinstance(t, dict) and t.get('amount') is not None]
        dated = []
        for t in rows:
            m = re.match(r'\s*(\d{1,2})[/-](\d{1,2})', str(t.get('date') or ''))
            if m and 1 <= int(m.group(1)) <= 12 and 1 <= int(m.group(2)) <= 31:
                dated.append((int(m.group(1)), int(m.group(2)), t))
        if not dated:
            return None
        # map month/day to real dates (dummy year, rollover-aware: Dec -> Jan)
        months = sorted({mm for mm, _, _ in dated})
        def _key(mm, dd):
            adj = mm + 12 if (max(months) - min(months) > 6 and mm < max(months) - 6) else mm
            return _dt.date(2000 + (adj - 1) // 12, ((adj - 1) % 12) + 1, dd)
        by_day = {}
        for mm, dd, t in dated:                  # statement order preserved per day
            try:
                d = _key(mm, dd)
            except ValueError:
                continue
            e = by_day.setdefault(d, dict(s=0.0, bal=None))
            e['s'] += t['amount']
            if t.get('balance') is not None:
                e['bal'] = t['balance']          # LAST printed balance of the date
        if not by_day:
            return None
        used_printed = False
        running, curve = beginning, {}
        for d in sorted(by_day):
            e = by_day[d]
            if e['bal'] is not None:             # printed running balance wins
                running = e['bal']
                used_printed = True
            elif running is not None:
                running = round(running + e['s'], 2)
            else:
                continue                         # not anchored yet
            curve[d] = running
        if not curve:
            return None                          # no beginning AND no balances
        first, last = min(curve), max(curve)
        if (ending is not None and not used_printed
                and abs(curve[last] - ending) > 0.02):
            return None                          # reconstruction disproved by the printed ending
        vals = []
        one_month = first.month == last.month and first.year == last.year
        if period_days and beginning is not None and one_month:
            vals += [beginning] * max(0, first.day - 1)   # quiet days before the first txn
        d, prev = first, None
        while d <= last:
            if d in curve:
                prev = curve[d]
            vals.append(prev)                    # gap days carry the balance forward
            d += _dt.timedelta(days=1)
        if period_days:
            if one_month:
                vals += [vals[-1]] * max(0, int(period_days) - last.day)
            else:
                vals += [vals[-1]] * max(0, int(period_days) - len(vals))
        return dict(adb=round(sum(vals) / len(vals), 2),
                    neg_days=sum(1 for v in vals if v < 0),
                    days_covered=len(vals), method='computed')
    except Exception:
        return None

# ===================== daily-balance table -> ADB (v3.7.4) =====================
# Paulie 2026-08-18: "can we focus now on getting ADB right? ... Blank too
# often." The single biggest cluster of blanks (180+ of 776 corpus statements)
# was files where the bank PRINTS the entire day-by-day balance table — Chase's
# DAILY ENDING BALANCE block above all — and the reader was already parsing
# that table to count negative days without ever averaging it. Averaging the
# bank's own printed daily balances, carrying each balance forward over quiet
# days and spanning the full statement period, IS the average daily balance,
# from the bank's own numbers.
#
# Trust rule (same spirit as validate_box): the curve's LAST printed balance
# must tie the statement's printed ending balance to the cent, or the figure
# is not published. On the corpus that guard passed 130 of 156 blank Chase
# files immediately, refused 3 mismatches, and left 23 without an anchor —
# an honest blank beats a mis-paired grid column. Never raises.

_DAILY_PAIR = re.compile(r'(\d{1,2})[/-](\d{1,2})(?:[/-]\d{2,4})?\s+'
                         r'(-?\$?\s?\(?-?[\d,]+\.\d{2}\)?-?)')
# reversed grid ("Balance Date"): amount first, its date beside it
_DAILY_PAIR_REV = re.compile(r'(-?\$?\s?\(?-?[\d,]+\.\d{2}\)?-?)\s+'
                             r'(\d{1,2})[/-](\d{1,2})(?:[/-]\d{2,4})?')

def _daily_balance_pairs(text):
    """Collect (month, day, balance) triples from printed daily-balance tables.
    Chase marker blocks first (every token IS a daily ending balance); then
    explicit daily-balance sections (BofA 'Daily ledger balances', community
    'Daily Balances'), parsed line-by-line so multi-column grids pair each
    date with the amount printed BESIDE it."""
    pairs = []
    blocks = re.findall(r'(?is)\*start\*daily ending balance(.*?)'
                        r'\*end\*daily ending balance', text)
    for b in blocks:
        for m in _DAILY_PAIR.finditer(b):
            v = _f(m.group(3))
            if v is not None:
                pairs.append((int(m.group(1)), int(m.group(2)), v))
    if pairs:
        return pairs
    lines = text.split('\n')
    for i, ln in enumerate(lines):
        if not DAILY_SECTION_RE.match(ln.strip()):
            continue
        # Amex/REGCHK cores print the grid REVERSED — "Balance Date  Balance
        # Date" — so date-then-amount pairing would marry each date to the
        # NEXT column's balance. The column-header line settles the order.
        flipped = False
        for hd in lines[i:i + 4]:
            hl = hd.lower()
            bpos, dpos = hl.find('balance'), hl.find('date')
            if bpos != -1 and dpos != -1:
                flipped = bpos < dpos
                break
        for sub in lines[i + 1:i + 90]:
            s = sub.strip()
            # the all-caps sentinel is deliberately case-SENSITIVE: under (?i)
            # it matched the section's own lowercase column header ("Date
            # Balance   Date   Balance") and broke before reading a single row
            if re.match(r'(?:(?i:total|withdrawals|deposits and|checks|electronic|'
                        r'service|important)|[A-Z][A-Z /]{14,})$', s):
                break
            row = []
            it = (_DAILY_PAIR_REV.finditer(sub) if flipped
                  else _DAILY_PAIR.finditer(sub))
            for dm in it:
                if flipped:
                    v = _f(dm.group(1))
                    mm, dd = int(dm.group(2)), int(dm.group(3))
                else:
                    v = _f(dm.group(3))
                    mm, dd = int(dm.group(1)), int(dm.group(2))
                if v is not None:
                    row.append((mm, dd, v))
            # a grid line that pairs cleanly contributes; a line whose date
            # count and amount count disagree (extra columns between them)
            # is dropped rather than guessed
            dates_on_line = len(re.findall(r'\b\d{1,2}[/-]\d{1,2}\b', sub))
            if row and len(row) == dates_on_line:
                pairs.extend(row)
    return pairs

def daily_table_stats(text, ending=None, period_key=None, partial=False,
                      beginning=None):
    """ADB straight from the bank's printed daily-balance table.

    Returns dict(adb, neg_days, days_covered, method='daily_table') or None.
    Publishes ONLY when the table's last balance ties the printed ending
    balance (`ending`, falling back to the statement's own ending-balance
    read) within $0.02 — the table's own arithmetic anchor.

    Span rules: a balance PERSISTS, so quiet days between and after entries
    carry the last balance forward, through month-end for a whole-month
    statement. Days BEFORE the first entry are different — the balance back
    then is the period's beginning balance, which is only filled in when the
    statement prints one (or when the first entry sits within the first few
    days, where the first business day's balance is the carried beginning).
    A mid-month cycle (BofA's Jan 17–31 split) is averaged over its own span
    — padding 16 unknown days with a guess is not a carbon copy."""
    try:
        pairs = _daily_balance_pairs(text)
        if not pairs:
            return None
        if period_key and 1 <= period_key % 100 <= 12:
            want = period_key % 100
            in_month = [p for p in pairs if p[0] == want]
            # multi-period files print one table per cycle; keep this month's
            # rows when they exist (a cycle spilling a few days into the next
            # month keeps its off-month rows only if the month has none)
            if in_month:
                pairs = in_month
        months = sorted({mm for mm, _, _ in pairs})
        def _key(mm, dd):
            adj = mm + 12 if (max(months) - min(months) > 6
                              and mm < max(months) - 6) else mm
            try:
                return _dt.date(2000 + (adj - 1) // 12, ((adj - 1) % 12) + 1, dd)
            except ValueError:
                return None
        by = {}
        for mm, dd, v in pairs:                 # statement order: last wins
            d = _key(mm, dd)
            if d:
                by[d] = v
        if len(by) < 3:
            return None                          # not a table, a stray line
        first, last = min(by), max(by)
        anchor = ending if ending is not None else _endbal(text)
        if anchor is None:
            # REGCHK cores label it "Current Balance on 11/30/24"; the Chase
            # portal prints "Present balance". Anchor-only regex — this figure
            # is never published as the ending balance, it only referees the
            # table (Mini Mee Boutique, 2026-08-18).
            m = re.search(r'(?i)\b(?:current|present)\s+balance\b'
                          r'(?:\s+on\s+[\d/.-]+)?[^\n]{0,60}?'
                          r'(-?\$?\s*\(?-?[\d,]+\.\d{2}\)?-?)', text)
            if m:
                anchor = _f(m.group(1).replace(' ', ''))
        if anchor is None or abs(by[last] - anchor) > 0.02:
            return None                          # un-anchored or contradicted
        start, end = first, last
        if not partial and first.month == last.month and first.year == last.year:
            import calendar as _cal
            end = first.replace(day=_cal.monthrange(first.year, first.month)[1])
            if beginning is not None or first.day <= 5:
                start = first.replace(day=1)
        vals, prev = [], (beginning if start < first else None)
        d = start
        while d <= end:
            if d in by:
                prev = by[d]
            # before the first entry: the printed beginning balance if we have
            # one, else (first.day<=5 only) the first business day's balance
            vals.append(prev if prev is not None else by[first])
            d += _dt.timedelta(days=1)
        return dict(adb=round(sum(vals) / len(vals), 2),
                    neg_days=sum(1 for v in vals if v < 0),
                    days_covered=len(vals), method='daily_table')
    except Exception:
        return None

# ================================ negative days ================================
DAILY_SECTION_RE = re.compile(r'(?i)^\s*daily\s+(?:ledger\s+|ending\s+)?balances?\b')

def negative_days(text):
    """Count DAYS the ledger closed negative. Returns (count, known).

    Opus's fallback counted ANY trailing negative token on a date line, which swept in
    check-register debit amounts (a clean BofA month reported 32-34 'negative days')
    and counted the same day repeatedly. This version only reads (1) an explicit
    daily-balance ledger section, or (2) the running-balance column on balance-carrying
    layouts, deduped by DATE - and reports unknown rather than guessing."""
    m = re.search(r'(?i)lowest daily ending balance was\s*\$?(' + _NUM + r')', text)
    lowest = _f(m.group(1)) if m else None
    # 1) Chase marker block: every token IS a daily ending balance
    blocks = re.findall(r'(?is)\*start\*daily ending balance(.*?)\*end\*daily ending balance', text)
    if blocks:
        neg = sum(1 for b in blocks for tok in AMT.findall(b) if (_f(tok) or 0) < 0)
        return neg, True
    # 2) explicit daily-balance section (BofA "Daily ledger balances", community "Daily Balances")
    lines = text.split('\n')
    neg_dates, found = set(), False
    for i, ln in enumerate(lines):
        if DAILY_SECTION_RE.match(ln.strip()):
            found = True
            for sub in lines[i + 1:i + 90]:
                s = sub.strip()
                # v3.7.4: all-caps sentinel made case-SENSITIVE — under (?i)
                # it matched the lowercase column header ("Date  Balance  Date
                # Balance") and broke at row one, so community daily-balance
                # sections reported 0 negative days even when the printed
                # balances went negative (Breakers Plus −$2,335.79)
                if re.match(r'(?:(?i:total|withdrawals|deposits and|checks|electronic|'
                            r'service|important)|[A-Z][A-Z /]{14,})$', s):
                    break
                for dm in re.finditer(r'(\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?)\s+(' + _NUM + r')', sub):
                    v = _f(dm.group(2))
                    if v is not None and v < 0:
                        neg_dates.add(dm.group(1))
    if found:
        return len(neg_dates), True
    # 3) running-balance layouts: last token on a date line is the balance; dedupe by DATE,
    #    keeping the LAST posted balance per day
    if has_balance_column(text):
        bal_by_date = {}
        for ln in lines:
            if not DATE_LINE.match(ln):
                continue
            toks = AMT.findall(ln)
            if len(toks) >= 2:
                v = _f(toks[-1])
                if v is not None:
                    bal_by_date[ln.strip().split()[0]] = v
        if bal_by_date:
            return sum(1 for v in bal_by_date.values() if v < 0), True
    if lowest is not None:
        return (0 if lowest >= 0 else 1), True
    return 0, False

def nsf_count(text):
    """Count NSF/overdraft EVENTS. Only dated transaction rows or an explicit printed
    fee count qualify - v1-style prose scanning counted disclosure text (160 'NSFs')."""
    # \b guards required: bare 'nsf' matched the letters inside "Tra**nsf**ers", making a
    # clean Comerica month report 11 phantom NSFs off "Total Number of Transfers ...: 11"
    m = re.search(r'(?i)(?:number of )?(?:\bnsf\b|insufficient funds?|\boverdraft\b)[^\n\d]{0,40}(\d{1,3})\s*$',
                  text, re.M)
    printed = int(m.group(1)) if m else None
    n = 0
    for ln in text.split('\n'):
        if SUMMARY_RE.match(ln) or not DATE_LINE.match(ln):
            continue
        if re.search(r'(?i)(nsf\b|insufficient funds|overdraft (item )?(fee|charge)|returned item fee|'
                     r'\bod\b fee)', ln):
            n += 1
    if n:
        return n
    if printed is not None:
        return printed
    m = re.search(r'(?i)total (?:overdraft|nsf|returned) item fees?\s+\$?(' + _NUM + r')', text)
    return 1 if (m and (_f(m.group(1)) or 0) > 0) else 0

# ======================= multi-period (one file, many months) =======================
# v3.7.2 defect 5. /home/claude/deal11/pnc_11.12.01.pdf is ONE upload holding
# THREE consecutive PNC statement periods for account 42-5254-4344:
#     For the Period 11/01/2023 to 11/30/2023
#     For the Period 12/01/2023 to 12/29/2023
#     For the Period 12/30/2023 to 01/31/2024
# v3.7.1 published November only. period_of() reads text[:6000] — the first
# page — and control_total() takes the first match, so December and January
# were not merely mis-read, they left NO trace: not a month row, not a
# revenue_history entry, not a revenue_gap, not an undated_month. Silently
# losing two thirds of a deal's statements is the exact failure class this
# build exists to eliminate, so the rule is: separate them if we safely can,
# and NAME them in a gap if we cannot. Never drop a period.
_PERIOD_MARKS = (
    # PNC / Truist / credit unions: an explicitly LABELED numeric range.
    # v3.7.2d: 'statement dates' / 'statement ending' joined the alternation.
    # Community Bank is the case — Delmonico Foods prints "Statement Dates
    # 4/01/26 thru 4/30/26" in its ACCOUNT SUMMARY box and nothing else, so a
    # rep who scanned April and June into ONE PDF produced a file whose
    # statement_periods() was EMPTY: no split, no gap, and June's $246,116.71
    # was added to April's $153,103.08 and published as one "Apr 2026" of
    # $399,219.79. deal8's Community statements print the same label once per
    # account with the SAME range, so a normal file still reads as one period.
    (r'(?i)(?:for\s+the\s+period|statement\s+period|period\s+covered|for\s+period'
     r'|statement\s+dates|statement\s+ending)\s*'
     r'(?:of\s+)?:?\s*(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\s*(?:to|through|thru|-|–|—)\s*'
     r'(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})', 'num'),
    # Chase / BofA print the cycle unlabeled at the head of every statement:
    # "May 30, 2026 through June 30, 2026"
    (_MONRANGE, 'mon'),
    # v3.7.9 — the NWFCU-family page header dates the cycle with a bare
    # "As of July 31, 2026" at the END of the header line and prints no range
    # anywhere. Guards: end-of-line anchored, and the words before it must not
    # be a balance label ("Statement Balance as of 10/01" — built-rite — and
    # "Ending Balance as of 04/30/2026" — Bayou City — are box lines, not
    # cycle headers). Listed LAST: the one-grammar-per-file rule means any
    # bank that prints a real range never reaches this mark.
    (r'(?im)^(?:(?!.*balance).*?)?\bas of\s+'
     r'(january|february|march|april|may|june|july|august|september|october|'
     r'november|december)\s+(\d{1,2}),\s*(\d{4})\s*$', 'asof'),
)

def _period_mark_key(kind, g):
    """(start_key, end_key) for one printed range, or None."""
    try:
        if kind == 'num':
            s = _mk(g[0], g[2], int(g[1]))
            e = _mk(g[3], g[5], int(g[4]))
        elif kind == 'asof':
            # v3.7.9: a single as-of date IS the cycle end; start==end keeps
            # the (start_key, end_key) contract without inventing a range
            s = e = _mk(_mi(g[0]), _yr(g[2]), int(g[1]))
        else:
            s = _mk(_mi(g[0]), _yr(g[2]), int(g[1]))
            e = _mk(_mi(g[3]), _yr(g[5]), int(g[4]))
    except Exception:
        return None
    if not s or not e:
        return None
    return (s['key'], e['key'])

_PERIOD_MARK_MEMO = {}

def _period_marks(text):
    """[(pos, (start_key, end_key), printed_label)] for every printed statement
    period range, sorted by position. Memoized: statement_periods() and
    split_periods() are both called once per file and this is a full-text
    scan."""
    ck = (len(text), hash(text))
    hit = _PERIOD_MARK_MEMO.get(ck)
    if hit is not None:
        return hit
    marks = []
    for pat, kind in _PERIOD_MARKS:
        for m in re.finditer(pat, text):
            if _in_notice(text, m.start()):
                continue                       # a fee window / policy notice, not the cycle
            k = _period_mark_key(kind, m.groups())
            if k:
                # v3.7.2d: the label is rep-facing and Community pads its
                # columns ("Statement Dates 4/01/26 thru      4/30/26"), so
                # collapse the runs. Single-spaced labels (PNC, Chase) are
                # unchanged.
                marks.append((m.start(), k, ' '.join(m.group(0).split())))
        if marks:
            break                              # one grammar per file; do not mix
    marks.sort()
    if len(_PERIOD_MARK_MEMO) > 32:
        _PERIOD_MARK_MEMO.clear()
    _PERIOD_MARK_MEMO[ck] = marks
    return marks

def statement_periods(text):
    """Every DISTINCT printed statement period in this file, in the order the
    page prints them: [dict(key, label, span, pos)].

    One entry per period, not per printed occurrence — PNC repeats the range in
    the header of all seven of a period's pages."""
    out, seen = [], set()
    for pos, k, label in _period_marks(text):
        if k in seen:
            continue
        seen.add(k)
        out.append(dict(key=k[1], span=k, label=label, pos=pos))
    return out

def split_periods(text):
    """[(label, segment_text)] when this ONE file holds >= 2 printed statement
    periods that can be cut apart safely; [] otherwise.

    Three conditions, all of them evidence rather than guesswork:
      * >= 2 distinct printed ranges;
      * each range's occurrences form ONE CONTIGUOUS RUN — a statement's pages
        repeat their own header, so interleaving means the range is a
        cross-reference (a prior-period fee window, a "since your last
        statement" notice), not a second statement;
      * every resulting segment carries its own printed control total, which is
        the same bar split_accounts() already sets before it will cut a
        combined statement.
    Anything short of that returns [] and the caller says so out loud."""
    marks = _period_marks(text)
    if len({k for _p, k, _l in marks}) < 2:
        return []
    runs = []                                  # [(start_pos, key, label)]
    for pos, k, label in marks:
        if runs and runs[-1][1] == k:
            continue
        runs.append((pos, k, label))
    if len({k for _p, k, _l in runs}) != len(runs):
        return []                              # interleaved -> cross-references
    segs = []
    for i, (pos, _k, label) in enumerate(runs):
        start = 0 if i == 0 else pos
        end = runs[i + 1][0] if i + 1 < len(runs) else len(text)
        segs.append((label, text[start:end]))
    # v3.7.9 — a COMBINED-statement cycle (several sub-accounts per month,
    # NWFCU family) prints its control totals per ACCOUNT, so the whole-
    # segment control_total comes back None even though every account in the
    # slice carries one. The per-account totals are the same evidence at a
    # finer grain: a segment passes when the segment itself OR at least one
    # of its account sections proves a printed total.
    def _seg_evidence(s):
        if control_total(s) is not None:
            return True
        try:
            return any(control_total(x) is not None for _l4, x in split_accounts(s))
        except Exception:
            return False
    if any(len(s) < 400 or not _seg_evidence(s) for _l, s in segs):
        return []
    return segs

# ============================ combined-statement splitting ============================
# v3.7.1 PERFORMANCE: the old form was
#   ^(\s*)(?:...|[A-Z][A-Za-z /\-]{3,40}\s+-\s+X{3,}\d{4}|[A-Za-z ]{3,40}\s+account number...)
# whose label classes CONTAIN the space character, so on every column-padded
# line the engine re-partitioned the same whitespace run n x 40 x n ways before
# failing. pdftotext exports are nothing but padded lines: 3.0s on ONE file
# (138-100k corpus, 4e5711b42a4e / "4e57" statement), 449s to scan the 1799
# cached texts, ~8s of a 10.4s analyze(), and a line of 50k spaces never
# returned at all. Rewritten so each alternative parses ONE way:
#   * every label run is cut at its last NON-space char ((?<![ ])), so the
#     trailing padding belongs to the following \s+ and nowhere else;
#   * (?=[A-Za-z /\-]{3}) re-imposes the old {3,40} MINIMUM that stripping the
#     trailing spaces would otherwise relax;
#   * the old third branch quietly did double duty — the dominant real case is a
#     line that is PURE padding before the label ("<120 spaces>Account Number:
#     000000862303166", M&T/Chase), where the {3,40} run was itself spaces. That
#     is now its own branch, gated by a lookahead for the 3 spaces it needed.
# Verified identical: same match spans on all 1799 cached statement texts in
# both corpora (0 files differ), 449s -> 6.9s, worst file 3.049s -> 0.047s,
# 50k-space line >15s -> 15ms.
ACCT_BREAK = re.compile(
    r'(?im)^(?:'
    r'\s*(?:account summary|summary of account)'
    r'|\s*[A-Z](?=[A-Za-z /\-]{3})[A-Za-z /\-]{0,40}(?<![ ])\s+-\s+X{3,}\d{4}'
    # v3.7.9 — the NWFCU-style credit-union combined statement masks with
    # ASTERISKS behind a hash ("BUSINESS SAVINGS - # **71320", "SPARE 8
    # MELVIN JOEL DIAZ - # **70676", "#2 PAYROLL CHECKING - # **16655").
    # Names can carry digits and '#', so the name class is wider than the
    # X-mask branch's; the " - # *" literal tail keeps false starts cheap.
    r'|\s*[A-Z0-9#][A-Za-z0-9 /&.\'\-]{0,60}\s+-\s+#\s*\*{2,}\d{4,}'
    r'|\s*[A-Za-z](?=[A-Za-z ]{2})[A-Za-z ]{0,39}(?<![ ])\s+account number[:\s]+X*\d{4,}'
    r'|(?=\s*?[ ]{3}\s)\s*account number[:\s]+X*\d{4,}'
    r')')

# (\d{4,}) not (\d{4}): a FULL account number like "Account number: 1877590149" must
# match too (\d{4}\b failed mid-number), else combined WF statements never split and
# the savings account silently vanished from the report.
_MARK_L4 = re.compile(r'(?i)(?:X{3,}|ending[:\s\*]*|number[:\s#]*'
                      # v3.7.9: the "# **71320" asterisk mask (NWFCU family)
                      r'|#\s*\*{2,})(\d{4,})\b')

def split_accounts(text):
    """Return [(last4, section_text)] — one entry per DISTINCT account.

    v1 used re.search (first match only) so every account after the first on a combined
    statement was silently dropped ($112k lost across one 4-month deal). This version
    only splits when it can see >=2 distinct account numbers that each carry their own
    control total; otherwise it returns the document whole (never truncates a
    single-account statement), and it assigns EVERY byte of the document to an account
    so no transaction lines are lost.
    """
    whole = [(last4(text), text)]
    marks = []
    for m in ACCT_BREAK.finditer(text):
        window = text[m.start():m.start() + 260]
        lm = _MARK_L4.search(window)
        if lm:
            marks.append((m.start(), lm.group(1)[-4:]))
    if len(marks) < 2:
        return _split_by_box(text) or whole
    distinct = []
    for _, l4 in marks:
        if l4 not in distinct:
            distinct.append(l4)
    if len(distinct) < 2:
        return _split_by_box(text) or whole
    # assign each region to its preceding marker's account
    buckets = defaultdict(list)
    for i, (start, l4) in enumerate(marks):
        end = marks[i + 1][0] if i + 1 < len(marks) else len(text)
        buckets[l4].append(text[start:end])
    sections = [(l4, "\n".join(buckets[l4])) for l4 in distinct]
    # a real account section must have its own printed control total.
    # v3.7.9 — DORMANT sub-accounts ride along: a credit-union combined
    # statement's low-activity share prints only "Beginning Balance /
    # Ending Balance" (no deposits line, so no control total), and dropping
    # it used to either lose its bytes or, worse, force the whole file to
    # read unsplit (Kollas Stables June: one active checking + one dormant
    # savings collapsed to a single mislabeled account). A beg+end-printed
    # section is accepted as its own (dormant) account PROVIDED at least one
    # sibling carries a real control total — the split is still justified by
    # printed evidence, never by balance lines alone.
    strong = [(l4, s) for l4, s in sections if control_total(s) is not None]
    valid = [(l4, s) for l4, s in sections
             if control_total(s) is not None or _beg_end_printed(s)]
    if len(strong) >= 1 and len(valid) >= 2:
        return valid
    return _split_by_box(text) or whole

def _beg_end_printed(s):
    """True when a section prints BOTH its beginning and ending balance as
    labeled summary lines — the dormant-sub-account signature (v3.7.9)."""
    got = set()
    for ln in s.split('\n'):
        r = _parse_box_line(ln)
        if r and r['field'] in ('beginning', 'ending') and r['values']:
            got.add(r['field'])
            if len(got) == 2:
                return True
    return False

# how far ABOVE its first printed summary line we will look for the start of
# an account's block. The account header ("® TRUIST DYNAMIC BUSINESS CHECKING
# - PLUS TIER 1340025801147") sits a handful of lines above the box, and the
# walk stops the moment it sees a ledger row or a "Total ..." line, so the
# previous account's transactions and its own printed totals stay on their own
# side of the cut.
_BOX_SPLIT_LEAD = 25

def _box_block_start(lines, ln):
    """First line of the account block whose summary box begins at `ln`."""
    lo = max(0, ln - _BOX_SPLIT_LEAD)
    for j in range(ln - 1, lo - 1, -1):
        s = lines[j]
        if _itemizer_date_match(s) or SUMMARY_RE.match(s):
            return j + 1                  # previous account's ledger/total
    return lo

def _split_by_box(text):
    """Cut a combined statement whose account breaks ACCT_BREAK cannot see.

    v3.7.0 fix6. Precision Roofing Service LLC hands in one PDF per month
    holding TWO complete summary boxes (a small account and the operating
    account: March prints $13,718.26 and $100,957.32) and exactly one account
    line, so the marker scanner found <2 marks and returned the file whole —
    the reader then published the FIRST box, $13,718, as the month. Only fires
    when governing_box says 'multi_account', i.e. the itemized credit rows
    independently tie the SUM of the boxes, which is the evidence that these
    are separate accounts rather than one account summarized twice. Returns
    None (caller keeps the document whole) unless every resulting section
    carries its own control total under its own account number."""
    _b, why = governing_box(text)
    if why != 'multi_account':
        return None
    boxes = [b for b in read_summary_box(text)
             if b.get('line_no') is not None
             and abs(b.get('deposits_total') or 0) > _BOX_DORMANT]
    if len(boxes) < 2:
        return None
    lines = text.split('\n')
    cuts = sorted(b['line_no'] for b in boxes)
    starts = [0]
    for c in cuts[1:]:
        starts.append(max(starts[-1] + 1, _box_block_start(lines, c)))
    if len(starts) != len(set(starts)):
        return None
    segs = []
    for i, s in enumerate(starts):
        e = starts[i + 1] if i + 1 < len(starts) else len(lines)
        seg = "\n".join(lines[s:e])
        segs.append((last4(seg), seg))
    # downstream keys an account by last4, falling back to one shared
    # 'unknown-<file>' bucket — so two unnamed sections would collapse back
    # into each other. One unnamed section is fine; two is not.
    named = [l4 for l4, _ in segs if l4]
    if len(set(named)) != len(named) or len(named) < len(segs) - 1:
        return None                       # can't tell them apart — keep whole
    if any(control_total(s) is None for _, s in segs):
        return None
    return segs

# ---------------------- v3.7.2d defect 5(b): unlabeled cycles ----------------------
# split_periods() can only cut a file whose pages PRINT a period grammar we
# read. Five of the ten banks in the corpus print none that _PERIOD_MARKS can
# key, so statement_periods() came back empty and BOTH v3.7.2 paths — the split
# and the "we saw a period we could not read" gap — were dead code on them:
# amex_online 5/5 statements, community 8/8, southern 5/5, wells_fargo 4/4,
# generic 4/4. What that costs when a rep scans several months into one PDF:
#   * Southern Poultry (southern, ••4771): March + April in one file published
#     ONE "Mar 2026" of $1,769,431.23 against a true March of $20,503.82 —
#     April's $1,748,927.41 folded into it, an 86x inflation with nothing said.
#   * Bayou City (amex_online, ••6767): April + June published "Apr 2026"
#     $380,807.06 and June's $299,728.24 left no trace at all.
#   * Quick Response (wells_fargo, ••0149/••1292): March + April published only
#     March; April's $150,677.53 vanished.
# The signal that survives when the grammar does not is the statement's own
# arithmetic: a file carries ONE summary box per account per cycle. A normal
# single-month upload therefore prints exactly as many boxes as it has accounts
# (1/1 on Delmonico and Bayou City, 2/2 on a Wells Fargo statement that holds a
# checking and a savings account, 2/2 on deal8's Community pair). More boxes
# than accounts means more than one cycle is in the file, and the multiple says
# how many. Measured over the 113 statement-shaped texts in both corpora, zero
# single-period files trip it.
_CYCLE_MIN_SEG = 400
_CYCLE_PAGE = '\x0c'

def _cycle_block_start(lines, ln, floor):
    """First line of the CYCLE whose summary box begins at `ln`, never at or
    before `floor` (the previous cycle's last box).

    _box_block_start() is the right cut between two ACCOUNTS of one statement —
    it stops the moment it sees a ledger row or a 'Total ...' line so neither
    account eats the other's transactions. Between two STATEMENTS it stops too
    early: Quick Response's April cycle opens with a cover page ('Wells Fargo
    Combined Statement of Accounts' / 'April 30, 2026  Page 1 of 10' / the
    Summary of accounts table), and _box_block_start halts on that table's own
    'Total deposit accounts' line — so April's printed DATE stayed on March's
    side of the cut, period_of() could not date the April slice, and the split
    was refused on the one bank where the whole cycle was otherwise clean.

    A new statement always starts on a new PAGE, so walk back to the EARLIEST
    page break that has no ledger rows between it and the box block — moving
    cover-page text cannot move a dollar, and it carries the cycle's own date
    with it. No page breaks in range (some OCR text has none) leaves the
    account-style cut alone."""
    s = _box_block_start(lines, ln)
    best = s
    for j in range(s - 1, floor, -1):
        ln_j = lines[j]
        # a dated row carrying MONEY is a transaction and stays with the cycle
        # above. A dated row without money is a page header — and on Wells
        # Fargo it is the only place the cycle prints its date at all
        # ("April 30, 2026      Page 1 of 10"), so it has to be allowed to
        # cross the cut or the split can never be proved.
        if _itemizer_date_match(ln_j) and _MONEY.search(ln_j):
            break
        if _CYCLE_PAGE in ln_j:
            best = j
    return best

def split_cycles(text):
    """-> ([(month_label_or_None, segment_text)], safe_to_split)

    Cut a file that holds SEVERAL monthly cycles but prints no period grammar
    we can read. Returns ([], False) unless the box/account arithmetic above
    says there is more than one cycle here.

    `safe_to_split` is the same bar split_accounts() and split_periods()
    already set before either of them will cut a file, plus the one thing a
    per-CYCLE cut needs that a per-ACCOUNT cut does not — each slice has to
    date itself to a DIFFERENT month, because two slices claiming the same
    month would be a mis-cut publishing one cycle twice. When it is False the
    caller keeps the v3.7.1 whole-file read and names the cycles it did not
    read, which is still better than today: the rep is told a month is missing
    instead of being handed a silently doubled one."""
    boxes = [b for b in read_summary_box(text) if b.get('line_no') is not None]
    accts = split_accounts(text)
    n_acct = len(accts) or 1
    if len(boxes) <= n_acct or len(boxes) % n_acct:
        return [], False
    n_cycle = len(boxes) // n_acct
    if n_cycle < 2:
        return [], False
    lines = text.split('\n')
    cuts = sorted(b['line_no'] for b in boxes)
    # cut only between CYCLES: boxes run account-by-account inside one cycle,
    # so every n_acct'th box opens the next month's block.
    starts = [0]
    for i in range(1, n_cycle):
        s = _cycle_block_start(lines, cuts[i * n_acct],
                               max(starts[-1], cuts[i * n_acct - 1]))
        if s <= starts[-1]:
            return [], False              # blocks overlap — we cannot tell them apart
        starts.append(s)
    segs = []
    for i, s in enumerate(starts):
        e = starts[i + 1] if i + 1 < len(starts) else len(lines)
        segs.append("\n".join(lines[s:e]))
    labels = [(period_of(s)[1] or {}).get('label') for s in segs]
    safe = (all(len(s) >= _CYCLE_MIN_SEG and control_total(s) is not None for s in segs)
            and all(labels) and len(set(labels)) == len(labels))
    return list(zip(labels, segs)), safe

# ------------------- v3.7.2d defect 6: an account the page LISTS -------------------
# deal8's Community Bank statements open with a "Summary of Accounts" table
# naming THREE accounts — XXXXXX4673 and XXXXXX6602 (both Express Business
# Checking) and XXXXXX1818 COMMERCIAL LOAN $27,604.51, which also shows a
# 7.900000% rate and a "Transfer Withdrawal Acct No. 1223101818 - 1,375.00"
# payment every month. split_accounts() correctly returns only the two deposit
# accounts — a loan has no deposits and must never earn revenue — but the
# string "1818" then appeared NOWHERE in the payload: not accounts, not
# ignored_accounts, not coverage_warnings, not missing_accounts, not
# existing_advances. A rep reading the report had no way to know the statement
# itself lists a third account, so a $27.6k commercial loan with a $1,375/mo
# payment was invisible on a file we had in hand. Naming it costs nothing and
# is the honest read; counting it would be wrong.
_ACCT_LIST_HDR = re.compile(r'(?i)^\s*summary\s+of\s+accounts\b')
# "XXXXXX1818        COMMERCIAL LOAN        $27,604.51" — a masked number, a
# printed name, and the balance the table exists to show. All three are
# required: a bare masked number elsewhere on the page is a reference, not a
# row of the bank's own account table.
_ACCT_LIST_ROW = re.compile(
    r'^\s*X{3,}(\d{4})\s{2,}(\S.*?)\s{2,}-?\$?\(?-?[\d,]+\.\d\d\)?\s*$')
_ACCT_LIST_STOP = re.compile(r'(?i)^\s*(?:account\s+summary|summary\s+of\s+account)\b')
_ACCT_LIST_SPAN = 40                       # rows sit directly under the header

def summary_of_accounts(text):
    """[dict(last4, name)] — every account the statement's OWN account-summary
    table lists, in printed order. [] when the file prints no such table."""
    out, seen = [], set()
    lines = text.split('\n')
    for i, l in enumerate(lines):
        if not _ACCT_LIST_HDR.match(l):
            continue
        blanks = 0
        for j in range(i + 1, min(i + 1 + _ACCT_LIST_SPAN, len(lines))):
            row = lines[j]
            if _ACCT_LIST_STOP.match(row):
                break
            m = _ACCT_LIST_ROW.match(row)
            if m:
                blanks = 0
                l4, nm = m.group(1), ' '.join(m.group(2).split())
                if l4 not in seen:
                    seen.add(l4)
                    out.append(dict(last4=l4, name=nm))
                continue
            if not row.strip():
                blanks += 1
                if blanks >= 3 and out:
                    break                  # table ended
    return out

# names a bank prints for something that is NOT a deposit account. Kept
# rep-facing: the reason string says "loan or credit account" only when the
# bank itself said so, otherwise we claim nothing about what it is.
_LOANISH = re.compile(r'(?i)\b(loan|mortgage|line\s+of\s+credit|credit\s+line|'
                      r'credit\s+card|note|lease|installment)\b')

# ================================== parsers ==================================
def _wf(t):
    """Wells Fargo: column-position aware (Credits | Debits | Ending daily balance)."""
    lines = t.split('\n')
    try:
        si = next(i for i, l in enumerate(lines) if 'Transaction history' in l)
        ei = next(i for i, l in enumerate(lines) if re.search(r'\bTotals\b', l) and i > si)
    except StopIteration:
        return _generic(t)
    b1 = b2 = None
    blocks, cur = [], None
    for l in lines[si:ei]:
        if 'Credits' in l and 'Debits' in l and 'balance' in l:
            c, d, b = l.index('Credits'), l.index('Debits'), l.index('balance')
            b1, b2 = (c + d) // 2, (d + b) // 2
            continue
        if re.match(r'^\s*\d{1,2}/\d{1,2}\s', l):
            if cur:
                blocks.append(cur)
            cur = {'d': l, 't': l, 'b1': b1, 'b2': b2}
        elif cur:
            cur['t'] += ' ' + l.strip()
    if cur:
        blocks.append(cur)
    rev = tr = intr = cret = dret = 0.0
    dc = neg = 0
    for bk in blocks:
        b1, b2 = bk['b1'], bk['b2']
        if b1 is None:
            continue
        cr = db = None
        for m in AMT.finditer(bk['d']):
            v = _f(m.group())
            e = m.end()
            if e <= b1:
                cr = v
            elif e <= b2:
                db = v
            else:
                if v is not None and v < 0:
                    neg += 1
        tx = bk['t']
        if cr is not None and cr > 0:
            k = classify_credit(tx)
            if k == 'transfer':
                tr += cr
            elif k == 'interest':
                intr += cr
            elif k == 'return':
                cret += cr
            else:
                rev += cr
                dc += 1
        if db is not None and db > 0 and re.search(r'(?i)deposited item ret', tx):
            dret += db          # debit-side bounce: NOT part of the credit total
    gross = control_total(t)
    summed = rev + tr + intr + cret
    # rev already EXCLUDES credit-side returns (cret) via classification;
    # only debit-side bounced deposits (dret) reduce revenue further.
    return finalize(gross, summed, true=rev - dret, transfers=tr,
                    returned=cret + dret, interest=intr, deposits=dc, adb=_adb(t),
                    ending=_endbal(t), beginning=_begbal(t),
                    neg_days=neg, neg_days_known=True, nsf=nsf_count(t))

def _chase(t):
    gross = control_total(t)
    blocks = re.findall(r'\*start\*deposits and additions(.*?)\*end\*deposits and additions', t, re.S)
    # ctl2-fix3: Chase's own *start*/*end* markers ARE the credit section; when
    # they are absent we fall back to credit_lines, which may itself have
    # fallen back to the whole document (debits included) — carry that through.
    _cl, _found = credit_lines_scoped(t)
    _sect = True if blocks else _found
    body = "\n".join(blocks) if blocks else "\n".join(_cl)
    has_bal = has_balance_column(body)
    rev = tr = ret = intr = 0.0
    dc = 0
    for l in body.split('\n'):
        if not re.match(r'^\s*\d{2}/\d{2}\s', l) or SUMMARY_RE.match(l):
            continue
        v = _amount_from(l, has_bal)
        if v is None or v <= 0:
            continue
        k = classify_credit(l)
        if k == 'transfer':
            tr += v
        elif k == 'return':
            ret += v
        elif k == 'interest':
            intr += v
        else:
            rev += v
            dc += 1
    nd, known = negative_days(t)
    dret = _returned_debits(t)
    # rev already excludes credit-side returns; do not subtract them a second time
    return finalize(gross, rev + tr + ret + intr, true=rev - dret, transfers=tr,
                    returned=ret + dret, interest=intr, deposits=dc, adb=_adb(t),
                    ending=_endbal(t), beginning=_begbal(t), credit_section_found=_sect,
                    neg_days=nd, neg_days_known=known, nsf=nsf_count(t))

def _southern(t):
    gross = control_total(t)
    c = scan_credits(t)
    nd, known = negative_days(t)
    dret = _returned_debits(t)
    return finalize(gross, c['revenue'] + c['transfers'] + c['returns'] + c['interest'],
                    true=c['revenue'] - dret, transfers=c['transfers'],
                    returned=c['returns'] + dret, interest=c['interest'], deposits=c['count'],
                    adb=_adb(t), ending=_endbal(t), beginning=_begbal(t),
                    credit_section_found=c.get('section_found', True),
                    neg_days=nd, neg_days_known=known, nsf=nsf_count(t))

def _online(t):
    """Amex Business Checking / columnar online statements: amount is the FIRST money
    token on the row, balance is last. Incoming WIRES are revenue, not transfers."""
    gross = control_total(t)
    rev = tr = ret = intr = wires = 0.0
    dc = rows_read = 0
    for l in t.split('\n'):
        if not re.match(r'^\s*\d{2}/\d{2}/\d{4}\s', l) or SUMMARY_RE.match(l):
            continue
        toks = AMT.findall(l)
        if len(toks) < 2:
            continue
        v = _f(toks[0])
        rows_read += 1
        if v is None or v <= 0:
            continue
        low = l.lower()
        if 'wire transfer' in low or 'incoming' in low:
            rev += v            # third-party wires are customer payments = revenue
            wires += v          # ...but broken out so underwriters see the mix
            dc += 1
        elif TRANSFER_RE.search(l):
            tr += v
        elif RETURN_RE.search(l):
            ret += v
        elif INTEREST_RE.search(l):
            intr += v
        else:
            rev += v
            dc += 1
    if not rows_read:
        # v3.9.0 - this reader found none of the rows it knows. That is "we
        # could not read it", never "$0 of revenue": hand over to the reader
        # that works on any layout.
        return _generic(t)
    nd, known = negative_days(t)
    dret = _returned_debits(t)
    return finalize(gross, rev + tr + ret + intr, true=rev - dret, transfers=tr,
                    returned=ret + dret, interest=intr, deposits=dc, adb=_adb(t),
                    ending=_endbal(t), beginning=_begbal(t), wires=wires,
                    neg_days=nd, neg_days_known=known, nsf=nsf_count(t))

def _generic(t):
    """Any bank. Printed control total is authoritative for gross; the credit section is
    summed independently so reconciliation is a real check, not a tautology."""
    gross = control_total(t)
    c = scan_credits(t)
    summed = c['revenue'] + c['transfers'] + c['returns'] + c['interest']
    # ---- v3.7.0: unsigned two-column layouts (Maine, M&T) have no credit
    # SECTION at all, so scan_credits reads BOTH columns as credits and the
    # month flags "mismatch" -> gets shipped to the reader as junk. When the
    # file prints a summary box and the column-aware itemizer ties it, the
    # itemizer's signed credit rows ARE the credit section. ----
    if gross is not None and abs(summed - gross) > max(2.0, abs(gross) * 0.005):
        _boxes = read_summary_box(t)
        if _boxes:
            it = itemize_transactions(t)
            itc = it['summary']['credit_total']
            # fix7: when the BOX supplied the gross, the sectionless scan has
            # nothing real to sum (Maine/M&T print no credit section at all)
            # and its figure is meaningless — recon must compare the box
            # against the ITEMIZER's column-signed credits even when they
            # genuinely miss. M&T field case: the scan produced a bogus
            # $35,095.79 recon_delta on a statement whose rows miss the box
            # by exactly +208.00 — the honest, penny-level mismatch. Only a
            # sign-proven itemization (columns/printed) qualifies; the scan
            # stays the fallback when itemization is empty or unproven.
            _box_gross = (_boxes[0]['deposits_total'] if len(_boxes) == 1 else None)
            if (it.get('box_reconciled')
                    or abs(itc - gross) <= max(2.0, abs(gross) * 0.005)
                    or (_box_gross is not None and abs(_box_gross - gross) <= 0.01
                        and it['transactions']
                        and it.get('sign_mode') in ('columns', 'printed'))):
                rev = tr = ret = intr = 0.0
                n = 0
                for row in it['transactions']:
                    v = row['amount']
                    if row.get('pending') or v <= 0:
                        continue
                    k = classify_credit(row.get('description') or '')
                    if k == 'transfer':
                        tr += v
                    elif k == 'return':
                        ret += v
                    elif k == 'interest':
                        intr += v
                    else:
                        rev += v
                        n += 1
                # ctl2-fix3: the itemizer's column-SIGNED credit rows are a real
                # credit section even though no section header was delimited —
                # this is the Maine/M&T case the block above exists for.
                c = dict(revenue=rev, transfers=tr, returns=ret, interest=intr, count=n,
                         section_found=True)
                summed = rev + tr + ret + intr
    # v3.7.9 — reversal credits the bank leaves OUT of its own total: NWFCU
    # posts a bounced withdrawal back as a credit row ("… (Rejected)"), but
    # its printed "Total Deposits This Month" counts real deposits only. When
    # the section sum misses gross by EXACTLY the returns bucket, the
    # identity ties — the rows are all read and accounted, just bucketed the
    # way the bank buckets them.
    if (gross is not None and c['returns']
            and abs(summed - gross) > max(2.0, abs(gross) * 0.005)
            and abs(summed - c['returns'] - gross) <= max(2.0, abs(gross) * 0.005)):
        summed -= c['returns']
    dret = _returned_debits(t)
    nd, known = negative_days(t)
    r = finalize(gross, summed, transfers=c['transfers'], returned=c['returns'] + dret,
                 interest=c['interest'], deposits=(c['count'] or None), adb=_adb(t),
                 ending=_endbal(t), beginning=_begbal(t),
                 credit_section_found=c.get('section_found', True),
                 neg_days=nd, neg_days_known=known, nsf=nsf_count(t), generic=True)
    if r['recon_method'] == 'txn_tieout':
        r['true'] = max(0.0, c['revenue'] - dret)
    elif gross is not None:
        # v3.7.9: floored at zero — netting can only consume revenue, never
        # produce a negative one (a $6.00 fee-refund on a fully-transferred
        # account read as true = -$6.00)
        r['true'] = max(0.0, gross - c['transfers'] - c['returns'] - dret)
    else:
        r['true'] = None
    # v3.7.9 — a DORMANT cycle: no printed deposits total, no credit rows of
    # any kind, and the beginning balance IS the ending balance. Nothing
    # moved, so zero deposits is a fact read off the ledger, not a guess —
    # before this, every quiet month of a low-activity savings account
    # published a "couldn't verify" gap that was pure noise for the rep.
    if (r.get('gross') is None and not c['count'] and not c['transfers']
            and not c['returns'] and not c['interest']
            and r.get('beginning') is not None and r.get('ending') is not None
            and abs(r['beginning'] - r['ending']) <= 0.02):
        r['gross'], r['true'] = 0.0, 0.0
        r['recon'], r['recon_method'] = True, 'dormant_ledger'
        r['recon_note'] = 'no activity this cycle — beginning and ending balances match'
        if r.get('adb') is None and r['beginning'] >= 0:
            # the balance never moved: the beginning balance IS the average
            r['adb'] = r['beginning']
    # v3.7.2b defect 4 — the deposit COUNT (never the dollars: gross above is
    # already the bank's printed total either way). Our row count only stands
    # when we actually read the credit section end to end; once the read is
    # partial it is a floor, not a count, and PNC's Multiform November went out
    # as 9 against a printed 25. Both numbers are published so nothing is
    # hidden: `deposits` is what the bank prints, `deposits_rows` is what we
    # could read, and they differing IS the gap.
    r['deposits_rows'] = c['count'] or None
    r['deposits_printed'] = printed_deposit_count(t, gross)
    r['deposits_source'] = 'rows'
    if r['recon_method'] != 'txn_tieout' and r['deposits_printed']:
        if (r['deposits_rows'] or 0) != r['deposits_printed']:
            r['deposits'] = r['deposits_printed']
            r['deposits_source'] = 'printed'
    return r

PARSERS = {'wells_fargo': _wf, 'chase': _chase, 'southern': _southern, 'amex_online': _online,
           'community': _generic, 'bofa': _generic, 'bmo': _generic, 'comerica': _generic,
           'pnc': _generic, 'truist': _generic, 'mt': _generic, 'generic': _generic}

# ================================ state reading ================================
_STATE_NAMES = {
    'alabama': 'AL', 'alaska': 'AK', 'arizona': 'AZ', 'arkansas': 'AR', 'california': 'CA',
    'colorado': 'CO', 'connecticut': 'CT', 'delaware': 'DE', 'florida': 'FL', 'georgia': 'GA',
    'hawaii': 'HI', 'idaho': 'ID', 'illinois': 'IL', 'indiana': 'IN', 'iowa': 'IA',
    'kansas': 'KS', 'kentucky': 'KY', 'louisiana': 'LA', 'maine': 'ME', 'maryland': 'MD',
    'massachusetts': 'MA', 'michigan': 'MI', 'minnesota': 'MN', 'mississippi': 'MS',
    'missouri': 'MO', 'montana': 'MT', 'nebraska': 'NE', 'nevada': 'NV',
    'new hampshire': 'NH', 'new jersey': 'NJ', 'new mexico': 'NM', 'new york': 'NY',
    'north carolina': 'NC', 'north dakota': 'ND', 'ohio': 'OH', 'oklahoma': 'OK',
    'oregon': 'OR', 'pennsylvania': 'PA', 'rhode island': 'RI', 'south carolina': 'SC',
    'south dakota': 'SD', 'tennessee': 'TN', 'texas': 'TX', 'utah': 'UT', 'vermont': 'VT',
    'virginia': 'VA', 'washington': 'WA', 'west virginia': 'WV', 'wisconsin': 'WI',
    'wyoming': 'WY', 'puerto rico': 'PR', 'district of columbia': 'DC'}
_STATE_CODES = set(_STATE_NAMES.values())

def _app_state(t):
    """Layered state read: labeled code -> labeled full name -> address line
    'City, ST 02895' -> full name adjacent to a zip. (Deal 6: 'RI' was on the
    address line only and the old single-pattern read missed it entirely.)"""
    m = re.search(r'(?i)\bstate\b\s*:?\s*([A-Z]{2})\b', t)
    if m and m.group(1).upper() in _STATE_CODES:
        return m.group(1).upper()
    # v3.7.0 colon-less label-value forms: PMF prints "State of
    # Incorporation      Texas" (full name, no colon, layout gap)
    m = re.search(r'(?i)\bstate(?:\s+of\s+incorporation)?\s{2,}([A-Za-z]{2,20}(?:\s[A-Za-z]{2,20})?)', t)
    if m:
        nm = m.group(1).strip().lower()
        if nm.upper() in _STATE_CODES and len(nm) == 2:
            return nm.upper()
        for name, code in _STATE_NAMES.items():
            if nm.startswith(name):
                return code
    m = re.search(r'(?i)\bstate\b\s*:?\s*([A-Za-z ]{4,20})', t)
    if m:
        nm = m.group(1).strip().lower()
        for name, code in _STATE_NAMES.items():
            if nm.startswith(name):
                return code
    for hit in re.findall(r',\s*([A-Z]{2})[,\s]+\d{5}(?:-\d{4})?\b', t):
        if hit in _STATE_CODES:
            return hit
    for name, code in _STATE_NAMES.items():
        if re.search(r'(?i)\b' + name + r'\b[ ,]*\d{5}', t):
            return code
    return None

def _state_from_statement(t):
    """Merchant state from a statement's mailing-address block (fallback when the
    application doesn't yield one). Takes the LAST 'City, ST zip' in the header -
    the customer block usually follows the bank's own address."""
    hits = [h for h in re.findall(r',\s*([A-Z]{2})[,\s]+\d{5}(?:-\d{4})?\b', t[:2500])
            if h in _STATE_CODES]
    return hits[-1] if hits else None

# ============================ merchant legal-name reader ========================
# WHY the rewrite (v3.7.0 name pass): the previous rule here — "the leftmost
# alphabetic cell of the first ALL-CAPS line that isn't blocklisted" — is a
# CAPITALISATION test, and every bank prints something else in caps above the
# customer.  It produced all 8 wrong names on the 99-deal corpus ("Quick Links"
# for triangle tidy, "Electronic Service Requested" for J & J Heating, "Im EST"
# for Benchmark, "Gary Staak" for Breakers Plus) and 16 boilerplate reads on the
# 118-deal holdout ("Pending Transactions" for Cbs Construction, "Check Paid"
# for Wright Recycling, "Free Business Ckg" for LINDYS ON 4TH).
#
# STRUCTURE is the signal.  A US statement prints the customer block as
#       <legal name>          1-3 lines, may wrap, may carry a 'DBA ...' line
#       <street / PO box>     0-2 lines
#       <City ST ZIP>
# all left-aligned in ONE layout column.  So: find every 'City ST ZIP' cell on
# page 1, walk UP that same column past the street lines, and keep the name
# lines above it.  Measured: 99-deal corpus 54 -> 94 exact (97 counting
# business_alias) with 0 regressions; 118-deal holdout 53 -> 97 exact and
# 42 -> 6 missing, with no Chase/Wells Fargo branch needed (both banks print a
# textbook block — Chase at 353 ENTERPRISE LLC / 18W070 ROYCE BLVD APT 159 /
# OAKBROOK TERRACE IL 60181-4172, Wells Fargo the same shape).
# ------------------------------------------------------------------------------
_SPACED_A = re.compile(r'(?<![A-Za-z])((?:[A-Za-z]\s){2,}[A-Za-z])(?![A-Za-z])')
_SPACED_D = re.compile(r'(?<!\d)((?:\d\s){3,}\d)(?!\d)')


def _despace(s):
    """'ALVARADO F I N A N C I A L SVCS' -> 'ALVARADO FINANCIAL SVCS' (alvarado
    10.pdf L001, which read as 'Alvarado Svcs Llc'); 'N MYRTLE BCH SC 2 9 5 8 2
    - 4 2 6 7' -> 'SC 29582-4267' so Benchmark's city line is recognisable.
    Three letters is the threshold, not four: Carolina Air Team's OCR prints
    'CAROLINA A I R TEAM'."""
    s = _SPACED_A.sub(lambda m: m.group(1).replace(' ', ''), s)
    s = _SPACED_D.sub(lambda m: m.group(1).replace(' ', ''), s)
    s = re.sub(r'(?<=\d)\s*-\s*(?=\d)', '-', s)
    return re.sub(r'\s{2,}', ' ', s).strip()


def _nm_cells(line):
    """[(start_col, text)] — layout cells split on runs of 3+ spaces. (Named
    _nm_cells because engine already has an unrelated AcroForm _cells() that
    returns (start, end, text) triples.)"""
    out = []
    for m in re.finditer(r'\S(?:.*?\S)?(?=\s{3,}|\s*$)', line):
        t = m.group(0).strip()
        if t:
            out.append((m.start(), t))
    return out


_STREET1 = re.compile(r'(?i)^(?:\d{1,6}[A-Za-z]?\s+\S|p\.?\s?o\.?\s+box\b|post office box\b|'
                      r'(?:ste|suite|apt|unit|floor|fl|#)\s*[\w-]+\s*$)')
_STREET2 = re.compile(r'(?i)\b(st|street|ave|avenue|rd|road|blvd|dr|drive|ln|lane|way|ct|court|'
                      r'cir|circle|hwy|highway|pkwy|parkway|pl|place|ter|terrace|trl|trail|'
                      r'suite|ste|apt|unit|fwy|expy|loop|rte|route|box|plz|plaza|sq|'
                      r'n|s|e|w|ne|nw|se|sw)\b\.?')
# XSET INC's TD statement prints '400 STUART STREET / 19TH FLOOR / BOSTON MA
# 02116' — '19TH FLOOR' matches neither street pattern (the ordinal glues the
# digits to letters), so the walk kept it and served '19Th Floor' as the name.
_FLOOR = re.compile(r'(?i)^\d{1,3}(?:st|nd|rd|th)\s+(?:floor|fl|flr)\.?$')
_CITY_US = re.compile(r"(?i)^[A-Za-z][A-Za-z .'`&-]{1,28},?\s+([A-Za-z]{2})[ ,]+\d{5}(?:-\d{0,4})?\.?$")
# cornerstone prints 'MISSISSAUGA ONT CANADA  L5T 2L5'
_CITY_CA = re.compile(r"(?i)^[A-Za-z][A-Za-z .'-]{1,28}\s+[A-Z]{2,3}\s+CANADA\b")


def _is_street(c):
    c = _despace(c)
    if _FLOOR.match(c):
        return True
    return bool(_STREET1.match(c)
                and (_STREET2.search(c) or re.match(r'(?i)p\.?\s?o|ste|suite|apt|unit|#', c)))


def _is_city(c):
    """'City ST 12345', 'City, ST 12345-6789', TD's truncated 'TOMS RIVER NJ
    08755-' (built-rite), and the Canadian form."""
    c = _despace(c)
    m = _CITY_US.match(c)
    if m:
        return (not _STATE_CODES) or m.group(1).upper() in _STATE_CODES
    return bool(_CITY_CA.match(c))


# bank / boilerplate / marketing / mail-nav vocabulary — never a merchant name
_NM_BANKS = re.compile(r'(?i)jpmorgan|chase\b|wells fargo|bank of america|truist|comerica|pnc\b|'
                       r'bmo\b|american express|citizens|citibank|regions|fifth third|huntington|'
                       r'keybank|capital one|td bank|u\.?s\.? bank|\bbank\b|\bbanking\b|'
                       r'\bcredit union\b|\bf\.?s\.?b\.?\b|\bn\.?a\.?$|\bfdic\b')
_NM_JUNK = re.compile(r'(?i)^(quick links|return service requested|electronic service requested|'
                      r'address service requested|forwarding service requested|change service requested|'
                      r'managing your accounts|customer (service|care)|questions|important information|'
                      r'im est|presorted|first[- ]class|us postage|postage paid|permit no|'
                      r'para espanol|international calls|direct all inquiries|telephone banking|'
                      r'we accept|available by phone|visit us online|online:|write:|member service)\b')
_NM_BOILER = re.compile(r'(?i)\bpo box\b|\bp\.o\.\s?box\b|\bpage \d|\bpage:\b|\bstatement\b|'
                        r'\baccount\b|\bquestions\b|\bcustomer (service|care)\b|\binformation\b|'
                        r'\bchecking\b|\bsavings\b|\bbalance\b|\bsummary\b|\bcontact us\b|'
                        r'\bmember (service|fdic)\b|\bequal housing\b|\bcontinued\b|'
                        r'\bwww\.|\.com\b|\bhttp|\benclosures?\b|\binquiries\b|\bthru\b')
# Holdout cluster C4: 16 deals read a mailing/product line as the merchant.
# Every string below was actually served as a business name by the v3.7.0
# reader — 'Pending Transactions' (Cbs Construction, DG Elevator), 'Check Paid'
# (Wright Recycling), 'Free Business Ckg' / 'Dynamic Business Chk' (LINDYS ON
# 4TH), 'California corporation number' (JASMINE BEAUTY SCHOOL).  Rejecting
# them turns 'wrong' into 'missing', which is strictly safer for a rep.
_NM_STOP = re.compile(r'(?i)^(pending|posted|processed)\s+transactions?\b|'
                      r'^important\s+(message|notice|information)\b|'
                      r'^(?:scheduled|account|recent)\s+activity\b|^activity\s+history\b|'
                      r'^(?:checks?|items?)\s+paid\b|^total\s+|^daily\s+|'
                      r'\b(?:business|personal|commercial)\s+(?:ckg|chk|chking)\b|'
                      r'\bcorporation number\b|\bservice requested\b|'
                      r'^(?:free|dynamic|simple|smart|basic|premier|classic)\s+\w+\s+(?:ckg|chk|checking)\b|'
                      r'^(?:deposits?|withdrawals?|credits?|debits?|transfers?|'
                      r'overdrafts?|fees?|interest|charges?)\b')
_ENTITY = re.compile(r"(?i)(?:^|[\s,.])(l\.?l\.?c|l\.?l\.?p|inc|incorporated|corp|corporation|"
                     r"co|company|ltd|limited|p\.?l\.?l\.?c|p\.?c|l\.?p|plc|"
                     r"enterprises?|group|holdings?|trust|partners?|associates)\b\.?")
_ENTITY_END = re.compile(r"(?i)[\s,.](l\.?l\.?c|l\.?l\.?p|inc|incorporated|corp|corporation|"
                         r"company|ltd|limited|p\.?l\.?l\.?c|p\.?c|l\.?p|plc)\.?$")

# ---- v3.7.2 defect 3: a CHART AXIS is not a business name. El Torro 1 LLC's
# packet carries a scanned cash-flow page whose month axis OCR'd as one text
# cell, "Jan Feb Mar Apr May Jun Jul". That cell was accepted as the printed
# business name for a page-shaped "account", the deal then had two
# disagreeing names, account_conflict fired, avg_gross_revenue went to None
# and the rep was told "not enough verified months" — on a deal whose four
# Bank of America statements each tie "Total deposits and other credits" to
# the penny (~$160,020/mo). A run of nothing but calendar words is an axis, a
# column header or a legend; it is never a company. One calendar word among
# real ones still is ('May Flower Bakery LLC', 'April Showers Inc'). ----
_CAL_WORD = re.compile(r'(?i)^(jan(uary)?|feb(ruary)?|mar(ch)?|apr(il)?|may|jun(e)?|jul(y)?|'
                       r'aug(ust)?|sep(t|tember)?|oct(ober)?|nov(ember)?|dec(ember)?|'
                       r'mon(day)?|tue(s|sday)?|wed(nesday)?|thu(r|rs|rsday)?|fri(day)?|'
                       r'sat(urday)?|sun(day)?|ytd|mtd|qtr|q[1-4]|fy)$')

def _calendar_axis(c):
    """True when every word is a month/weekday/period label — a chart axis."""
    words = re.findall(r"[A-Za-z][A-Za-z'.\-]*", str(c or ''))
    return len(words) >= 2 and all(_CAL_WORD.match(w.strip('.')) for w in words)

# ---- v3.7.2 defect 3: a value that is really a RUN OF OTHER FIELD LABELS.
# El Torro's scanned application prints "Work Phone:  Cell Phone:  Fax:" on
# its own row with all three fields blank; the OCR flattens the columns away,
# and form_value() — hunting for the Product Sold / Type of Business value —
# took that row and published industry = "Work Phone: Cell Phone: Fax" to the
# rep. A label echo is recognisable without knowing any one form: it is two or
# more colon-separated pieces in which EVERY word is form-label vocabulary. A
# real answer ('Restaurant', 'food', 'auto repair shop') carries at least one
# word that is not. ----
_LABEL_WORD = re.compile(
    r'(?i)^(work|home|cell|mobile|office|business|personal|company|corporate|legal|owner|'
    r'owners|applicant|co-?applicant|primary|preferred|physical|mailing|billing|contact|'
    r'phone|fax|email|e-?mail|website|url|address|suite|floor|apt|unit|city|state|zip|'
    r'postal|code|country|name|dba|title|date|number|no|type|industry|product|products|'
    r'sold|service|services|offered|entity|structure|tax|federal|fed|id|ein|ssn|social|'
    r'security|score|credit|fico|ownership|percent|birth|dob|term|lease|rent|mtg|payment|'
    r'monthly|annual|gross|sales|revenue|amount|requested|balance|whom|years|in|of|or|'
    r'and|the|a|at|current|driver|licen[cs]e|property|own|website)$')

def _label_echo(v):
    """True when a candidate VALUE is just a run of other field labels."""
    s = str(v or '').strip()
    if ':' not in s and '?' not in s:
        return False
    parts = [p.strip() for p in re.split(r'[:?]', s) if p.strip()]
    if len(parts) < 2:
        return False
    toks = re.findall(r"[A-Za-z][A-Za-z'\-]*", s)
    return bool(toks) and all(_LABEL_WORD.match(w) for w in toks)


# ---- v3.7.2b defect 3: an OCR'd MAIL BARCODE is not a business name. ----
# The ORTIZ STFG CORP packet's Comerica ••0652 statements print the USPS
# Intelligent Mail barcode directly above the customer address block, and
# tesseract reads that bar field as text: line 3 of
# /home/claude/ocr/comerica_c1c8e86d-1785980960362_726.txt is
#   "Weve becsdadacU Devedandalalsl"
# with "ORTIZ STFG CORP" on line 4. The string has vowels and 2+ words, so
# _bad_name() accepted it, name_on_statement for ••0652 came back
# 'Weve becsdadacU Devedandalalsl' against ••8974's 'Ortiz Stfg CORP',
# account_conflict fired and the deal's headline went to None — on two
# accounts that both read fine. Each of the seven files prints a DIFFERENT
# barcode transcription ('WDeselDecelsbaD Dessdesudelelal',
# 'Wesel DecedabeU I Dassdasubalelal', 'WasuDDvcodaDaaDDDasudauedaladal', ...),
# so no literal blacklist can work; the judgement has to be on evidence.
#
# Three independent signals, and TWO must fire before a name is thrown away —
# one alone is a real business name often enough that rejecting on it would
# cost a rep a deal (Paulie's rule cuts both ways: 'Helio GreenTech' is a mid-
# word capital, 'Mississippi' is letter-poor, 'Akatsukisho' is in no
# dictionary — each is a genuine merchant and each scores exactly 1):
#   (1) letter-case flips mid-word, past the Mc/Mac/La/De/Van name prefixes,
#   (2) a long token drawn from an implausibly small alphabet (the barcode
#       font emits a,b,c,d,e,l,s,u over and over: 'Dessdesudelelal' is 15
#       letters over 6 distinct; the longest real corpus tokens are
#       'Transportation' 14/8 and 'International' 13/8),
#   (3) not one dictionary-plausible token in the whole string.
# Measured on every business name the surviving fixtures produce (145 texts):
# every real name scores <= 1, every one of the six barcode transcriptions
# scores >= 2.
_CASE_FLIP = re.compile(r'[a-z][A-Z]')
_NAME_PREFIX = re.compile(r"(?i)^(mc|mac|de|di|du|da|la|le|van|von|o'|d'|el|al|st)$")
_CAMEL_SPLIT = re.compile(r'(?<=[a-z])(?=[A-Z])')
# Deliberately small and business-flavoured: it only has to prove that ONE
# token of a name is a real word, and it is never on its own grounds to reject.
_NAME_WORDS = set("""
llc lc inc corp corporation incorporated company co ltd limited lp llp plc pllc pc trust
group holding holdings enterprise enterprises partners partner associates assoc industries
industrial services service solutions systems technologies technology tech consulting
construction contracting contractors builders building development developers properties
property realty real estate management managed maintenance repair repairs auto autos motors
motor truck trucking transport transportation logistics freight shipping delivery express
capital finance financial funding fund investments investment insurance agency agencies
marketing media design designs studio studios creative digital software data network
networks security systems telecom communications wireless mobile
food foods restaurant restaurants grill cafe bakery catering kitchen pizza deli market
markets grocery liquor wine beer brewing farms farm poultry produce meat seafood
health healthcare medical dental clinic pharmacy care wellness fitness gym salon spa beauty
cleaning janitorial landscaping lawn garden pool plumbing electric electrical hvac roofing
painting flooring remodeling renovation supply supplies wholesale retail store shop shops
trading traders import imports export exports distribution distributors manufacturing
metal metals steel plastics rubber glass wood lumber timber paper print printing signs
energy oil gas fuel solar power utilities mining recycling waste environmental
travel tours transport taxi limousine limo rental rentals leasing lease
law legal attorney attorneys office offices accounting tax bookkeeping payroll staffing
academy school education learning training church ministry foundation association club
north south east west central northern southern eastern western american national
international global united premier premium elite superior quality reliable trusted
first second third star stars gold golden silver diamond royal crown king queen
blue green red white black silver bright clear
city town village county state usa america
new old big little great grand best top pro professional prime advance advanced
brothers bros sons family sisters father mother
one two three four five six seven eight nine ten
and the of for with your our their his her its
""".split())


def _dictish(tok):
    """True when this token is (or contains) a real word. CamelCase is split
    first so 'GreenTech' proves itself on 'green'."""
    for part in _CAMEL_SPLIT.split(tok):
        p = re.sub(r"[^A-Za-z]", '', part).lower()
        if p in _NAME_WORDS or (p.endswith('s') and p[:-1] in _NAME_WORDS):
            return True
    return False


def _ocr_noise_name(c):
    """True when a candidate name reads like an OCR'd barcode / bar field
    rather than a printed company name. See the block comment above."""
    toks = [t for t in re.findall(r"[A-Za-z][A-Za-z'.\-]*", str(c or '')) if len(t) >= 4]
    if not toks:
        return False
    score = 0
    for t in toks:
        for m in _CASE_FLIP.finditer(t):
            if not _NAME_PREFIX.match(t[:m.start() + 1]):
                score += 1
                break                      # one flip signal per token
        letters = re.sub(r'[^A-Za-z]', '', t).lower()
        if len(letters) >= 13 and len(set(letters)) / len(letters) < 0.55:
            score += 1
    if not any(_dictish(t) for t in toks):
        score += 1
    return score >= 2


def _bad_name(c):
    """True when this layout cell cannot be a merchant's printed name."""
    c = _despace(c)
    if not c:
        return True
    if _NM_JUNK.search(c) or _NM_BOILER.search(c) or _NM_BANKS.search(c) or _NM_STOP.search(c):
        return True
    # v3.7.3 item 5 — pdftotext names invisible page elements out loud:
    # "invisible_imb_destination1" (the Intelligent Mail Barcode placeholder)
    # prints as the first line of deal9's BMO address block and was gluing
    # onto name_on_statement. A snake_case token is a PDF artifact — no bank
    # prints a customer name with underscores in it.
    if re.search(r'(?i)\binvisible_[a-z0-9_]+\b|\b[a-z][a-z0-9]*(?:_[a-z0-9]+){2,}\b', c):
        return True
    # v3.7.8 — bank FACILITY names are not customers. Mid America Bank's
    # "Managing Your Accounts" panel prints "Main Branch   Wardsville Branch /
    # 1511 Friendship Rd. / Jefferson City, MO 65101" — a perfect
    # name-over-street-over-City,ST-ZIP block, and the Gerlach Construction
    # deal shipped as "Wardsville Branch". A name ENDING in Branch/Office/
    # Banking Center with no entity suffix is the bank's address, never the
    # merchant's ("Long Branch Saloon LLC" keeps its suffix and survives).
    if (re.search(r'(?i)\b(branch|banking\s+center|main\s+office)\s*$', c)
            and not _ENTITY.search(c)):
        return True
    # v3.7.2 defect 3 — a chart axis / a run of form labels is not a name
    if _calendar_axis(c) or _label_echo(c):
        return True
    # v3.7.2b defect 3 — an OCR'd mail barcode is not a name either
    if _ocr_noise_name(c):
        return True
    words = re.findall(r"[A-Za-z][A-Za-z&'.\-]*", c)
    if not words:
        return True
    if len(re.sub(r'[^A-Za-z]', '', c)) < 4:
        return True
    if sum(ch.isdigit() for ch in c) > 3:                 # routing / mail-sort codes
        return True
    # one bare word is a name only when an entity suffix proves it ('BOYAR LLC')
    if len(words) < 2 and not _ENTITY.search(c):
        return True
    # every real business name has at least one word of 3+ letters; 'Ab Ac' is
    # what a broken-cmap PDF looks like (DG Elevator Solutions' n (2).pdf, whose
    # whole page decodes to '"#$%$&()*+)%,(-).+-./"0')
    if not any(len(w) >= 3 for w in words):
        return True
    real = [w for w in words if not re.fullmatch(
        r'(?i)(llc|inc|corp|ltd|co|pc|lp|llp|plc|pllc|incorporated|corporation|company|limited)\.?', w)]
    novowel = sum(1 for w in real if len(w) > 2 and not re.search(r'(?i)[aeiouy]', w))
    if real and novowel > len(real) / 2:                  # OCR gibberish / cipher text
        return True
    return False


def _addr_blocks(text, max_lines=90):
    """Every customer-style address block on page 1, as
    dict(cells=[name lines], col, line, city)."""
    page = text.split('\f')[0]
    lines = page.split('\n')[:max_lines]
    cols = defaultdict(list)
    for i, raw in enumerate(lines):
        cs = _nm_cells(raw)
        if not cs:
            continue
        # A city line may be broken into several cells by the layout, and the
        # trailing cells may belong to a DIFFERENT column: Citizens prints
        # 'CHERRY HILL NJ   08003-2150      Commercial Account Customer' on one
        # row (The Avalon Group 9747), so joining the WHOLE row fails and the
        # first cell alone is not a city.  Join the longest leading run that IS
        # a city and leave the rest of the row where it is.
        if len(cs) > 1 and not _is_city(cs[0][1]):
            for k in range(len(cs), 1, -1):
                j2 = _despace(' '.join(c for _, c in cs[:k]))
                if _is_city(j2):
                    cs = [(cs[0][0], j2)] + cs[k:]
                    break
        for col, c in cs:
            key = next((k for k in cols if abs(k - col) <= 2), col)
            cols[key].append((i, _despace(c)))
    blocks = []
    for key, items in cols.items():
        items.sort()
        for n, (li, c) in enumerate(items):
            if not _is_city(c):
                continue
            j = n - 1
            while j >= 0 and _is_street(items[j][1]) and li - items[j][0] <= 8:
                j -= 1                                  # skip street / PO-box / suite lines
            names, prev, skipped = [], (items[j + 1][0] if j + 1 <= n else li), 0
            while j >= 0 and len(names) < 3:
                li2, c2 = items[j]
                if prev - li2 > 5 or _is_street(c2) or _is_city(c2):
                    break
                if _bad_name(c2):
                    # skip ONE soft line ('FUEL ACCOUNT', 'OPERATING ACCOUNT',
                    # 'ATTN: ACCOUNTS PAYABLE'); hard-stop on bank/marketing
                    if (not names and skipped == 0 and not _NM_JUNK.search(c2)
                            and not _NM_BANKS.search(c2)
                            and len(re.findall(r'[A-Za-z]{2,}', c2)) <= 3):
                        skipped, prev, j = 1, li2, j - 1
                        continue
                    break
                names.insert(0, (li2, c2))
                prev, j = li2, j - 1
            if not names:
                continue
            # A bank prints its OWN return address the same way — Regions puts
            # 'Regions Bank / Bradford Creek / 8863 Highway 72 W / Madison, AL
            # 35758' above Jrm & Assoc's real block, and 'Bradford Creek' read
            # as the merchant.  The tell is the line directly above the block.
            if j >= 0 and names[0][0] - items[j][0] <= 5 and _NM_BANKS.search(items[j][1]):
                continue
            blocks.append(dict(cells=[c for _, c in names], col=key,
                               line=names[0][0], city=c))
    blocks.sort(key=lambda b: (b['line'], b['col']))
    return blocks


def _title(s):
    if not s:
        return ''
    s = re.sub(r'\s+', ' ', s).strip(' ,.')
    out = s.title() if s == s.upper() else s
    out = re.sub(r"(?<=[A-Za-z])'S\b", "'s", out)          # "Tee'S Garage" -> "Tee's"
    return re.sub(r'(?i)\b(llc|inc|corp|ltd|pc|lp|llp|plc|pllc|usa|dba|l\.l\.c)\b',
                  lambda m: m.group(0).upper(), out)


_DBA_PREFIX = re.compile(r'(?i)^(?:d/?b/?a|dba|t/?a|aka)[\s:.]+(.+)$')
_DBA_INFIX = re.compile(r'(?i)\s+(?:d/?b/?a|dba)[\s:.]+')


def _compose_block(cells):
    """['GARY M STAAK','DBA BREAKERS PLUS'] -> ('Gary M Staak','Breakers Plus').
    Wrapped legal names ('CORNERSTONE BUILDING AND PROPERTY' + 'SERVICES INC')
    are joined.  BofA prints the DBA line FIRST ('DBA FIRST COAST FIELD
    PAINTING' above 'JAMES A DILLHYON SOLE PROP') — order is irrelevant."""
    flat = []
    dba_next = False
    for c in cells:                       # 'ARTURO G GONZALEZ-ASTORGA DBA ART IN GOL'
        parts = _DBA_INFIX.split(c)
        head = parts[0]
        if dba_next:                      # previous cell ENDED with 'DBA' — this
            head = 'DBA ' + head          # cell is the DBA name (BMO/deal9:
            dba_next = False              # '4G INDUSTRIAL INC. DBA' over
                                          # 'SOUTH CENTRAL METAL RECYCLING')
        mt = re.search(r'(?i)[\s,.](?:d/?b/?a|dba)[.:]?\s*$', head)
        if mt and not parts[1:]:
            head, dba_next = head[:mt.start()].strip(), True
        flat.append(head)
        flat += ['DBA ' + p for p in parts[1:]]
    legal, dbas = '', []
    for c in flat:
        m = _DBA_PREFIX.match(c)
        if m:
            dbas.append(m.group(1).strip())
        elif dbas and not legal:
            legal = c                     # legal name printed BELOW its DBA line
        elif dbas:
            dbas[-1] += ' ' + c           # continuation of the DBA line
        elif legal:
            if _ENTITY_END.search(legal) or _ENTITY.search(c):
                continue                  # first line is already complete —
                                          # 'E & C Framing CORP' must never grow
                                          # 'Elmer Geovany Chirino Galeas'
            legal += ' ' + c              # wrapped legal name
        else:
            legal = c
    # drop truncated duplicates ('ART IN GOL' vs 'ART IN GOLD CUSTOM JEWELERS')
    keep = [d for d in dbas
            if not any(o != d and o.upper().startswith(d.upper()) for o in dbas)]
    return legal.strip(), ' '.join(dict.fromkeys(keep)).strip()


# ---- legacy header scan, kept ONLY as the no-layout fallback -----------------
# WHY it survives: an image-only statement reaches us as OCR text with no column
# structure at all — every line is one cell and 'GREELEY CO 80634 17' (the OCR
# picked up a margin artefact) is not a city line, so the address-block walk
# finds nothing.  Cannon West LLC, McCartey Timber LLC and KNR ELECTRICAL (all
# OCR, holdout) print 'CANNON WEST LLC' plainly on the 5th line and the old
# all-caps scan reads them correctly.  It runs only when the structural reader
# came back empty, and its answer goes through _bad_name()/_NM_STOP first —
# which is what kills the 'Pending Transactions' / 'Check Paid' family it used
# to emit unchecked.
_BIZ_BLOCK = re.compile(
    # 'information' covers application section headers ("Business Information" /
    # "Owner Information") — a misrouted application text must never vote a form
    # header in as the business name
    r'(?i)\bpo box\b|\bpage\b|\bstatement\b|\baccount\b|\bquestions\b|\bcustomer service\b|'
    r'\binformation\b|'
    r'\bchecking\b|\bsavings\b|\bbalance\b|\bsummary\b|\bcontact us\b|'
    # bank names must never be read as the customer
    r'truist|chase|jpmorgan|wells fargo|bank of america|comerica|pnc\b|bmo\b|'
    r'american express|citizens|citibank|regions|fifth third|huntington|keybank|'
    r'capital one|td bank|u\.?s\.? bank|\bbank\b|\bbanking\b|'
    r'^\s*\d+\s+\w+\s+(st|street|ave|avenue|rd|road|blvd|dr|drive|ln|lane|way|ct|hwy|suite|ste)\b|'
    r'[A-Za-z ]+,?\s+[A-Z]{2}\s+\d{5}')


def _biz_from_header_scan(t):
    """First ALL-CAPS cell of 2+ words that isn't bank/address/boilerplate; a
    following 'DBA ' line is appended. Returns (legal, dba)."""
    lines = t[:2500].split('\n')
    for i, raw in enumerate(lines):
        if (_itemizer_date_match(raw) or CREDIT_START.match(raw)
                or re.search(r'(?i)miscellaneous debits|account activity\b|'
                             r'transaction description', raw)):
            break                                # entered the transaction body
        cells = [c.strip() for c in re.split(r'\s{3,}', raw.strip()) if c.strip()]
        ln = next((c for c in cells if re.search(r'[A-Za-z]', c)), None)
        if not ln or len(ln) > 70 or ln != ln.upper():
            continue
        if ':' in ln:                            # "FOR INQUIRIES CALL:" label cells
            continue
        words = [w for w in re.findall(r"[A-Za-z&'.-]{2,}", ln) if any(c.isalpha() for c in w)]
        if len(words) < 2:
            continue
        if _BIZ_BLOCK.search(ln):
            continue
        if sum(c.isdigit() for c in ln) > 3:     # routing/statement-code lines
            continue
        name = ' '.join(words)
        if _bad_name(name):
            continue
        dba = ''
        nxt = lines[i + 1].strip() if i + 1 < len(lines) else ''
        nxt = re.split(r'\s{3,}', nxt)[0].strip()
        if nxt.upper().startswith('DBA '):
            dba = ' '.join(nxt.split()[1:])
        return name.title(), dba.title()
    return '', ''


def business_from_statement(text):
    """(legal, dba) read off the statement's customer address block.
    v3.7.8: ALL blocks are composed first and an entity-suffixed name beats an
    earlier suffix-less one — the customer block ("GERLACH CONSTRUCTION LLC")
    must win over whatever clean-looking block the bank printed first."""
    cands = []
    for b in _addr_blocks(text):
        legal, dba = _compose_block(b['cells'])
        if legal and not _bad_name(legal):
            cands.append((_title(legal), _title(dba)))
        elif dba and not _bad_name(dba):
            cands.append(('', _title(dba)))
    for legal, dba in cands:
        if legal and _ENTITY.search(legal):
            return legal, dba
    if cands:
        return cands[0]
    return _biz_from_header_scan(text)


def _biz_display(legal, dba):
    """The rep-facing string. The folder (= the name the rep knows the deal by)
    is frequently the DBA, not the account title — Blackbird, First Coast,
    Breakers Plus, ART IN GOLD, POWERHOUSE GYM — so both are shown."""
    if legal and dba and _norm_biz(dba) not in _norm_biz(legal):
        return '%s DBA %s' % (legal, dba)
    return legal or dba or ''


def _business_from_statement(t):
    """Back-compatible single-string read (rescore.py / the harnesses call this):
    the display name, or None."""
    legal, dba = business_from_statement(t)
    return _biz_display(legal, dba) or None


# ============================ application-form name ============================
# WHY: parse_app()'s `business` regex chain understood exactly one label
# geometry ("Label:  value" on one line) and produced 'Business DBA'
# (Akatsukisho), 'pany' (Blackbird's PMF overlay wraps 'La Verne Home
# Improvement Com' AROUND its own label), 'LLC' (Capital City) and
# 'merchant cash advance?' as business names.  Forms print the value on the
# label's line, BELOW the label row, or ABOVE it with the tail wrapped below.
_LEGAL_WORDS = (r'(?:exact\s+)?legal\s+(?:company|business)\s+name|business\s+legal\s+name|'
                r'legal\s*/\s*corporate\s+name|legal\s*/\s*co\s*rporate\s+name|'
                r'legal\s+name\s+of\s+(?:the\s+)?business|corporation\s+name|'
                r'company\s+legal\s+name|legal\s+entity\s+name|business\s+name|company\s+name|'
                r'name\s+of\s+business|merchant\s+name|'
                r'what\s+is\s+(?:the\s+)?(?:your\s+)?(?:legal\s+)?(?:business\s+)?name\s+of\s+your\s+business\??|'
                r'what\s+is\s+your\s+legal\s+business\s+name\??|'
                r'please\s+confirm\s+your\s+business\s+legal(?:\s+name)?')
_DBA_WORDS = (r'(?:business\s+)?d/?b/?a(?:\s+name)?|doing\s+business\s+as(?:\s*\(dba\))?|'
              r'trade\s+name|operating\s+name|'
              r'what\s+is\s+your\s+business\s+operating\s+name\??')
_LEGAL_LABEL = re.compile(r'(?i)^\s*(?:\d\.?\s*)?(?:%s)\s*[:\?]?\s*$' % _LEGAL_WORDS)
_LEGAL_INLINE = re.compile(r'(?i)^\s*(?:\d\.?\s*)?(?:%s)\s*[:\?]?\s{1,}(.+)$' % _LEGAL_WORDS)
_DBA_LABEL = re.compile(r'(?i)^\s*(?:\d\.?\s*)?(?:%s)\s*(?:\(if different\))?\s*[:\?]?\s*$' % _DBA_WORDS)
_DBA_INLINE = re.compile(r'(?i)^\s*(?:\d\.?\s*)?(?:%s)\s*(?:\(if different\))?\s*[:\?]?\s{1,}(.+)$' % _DBA_WORDS)
# every label word an application prints — a VALUE must never be one of these
_ANYLABEL = re.compile(
    r'(?i)^\s*(?:business|legal|company|corporation|owner|owner\'s|applicant|first|last|full|'
    r'physical|mailing|billing|home)?\s*'
    r'(name|dba|dba name|address(\s*line\s*\d)?|city|state(\s*/\s*province)?|zip(\s*/\s*postal\s*code)?|'
    r'country|phone|phone number|mobile|email|e-mail|website|url|entity type|legal entity|'
    r'federal tax id|tax id|tax id\s*/\s*ein|ein|ein/bn|ssn|social security number|'
    r'fico( score)?|credit score|ownership\s*%?|% of ownership|date of birth|dob|'
    r'business start date|years in business|industry|annual revenue|gross annual sales|'
    r'amount requested|financing amount|loan amount|use of proceeds|suite/floor|title|'
    r'state of incorporation|company website|type of business|description of business|'
    r'length of ownership|products?(\s*/\s*services)?|signature|date|information|legal structure|'
    r'business legal structure|entity structure|date business opened|monthly revenue|'
    r'average monthly revenue)\s*[:\?]?\s*$')
# a cell that OPENS with form-label vocabulary and carries no entity suffix is
# another label, never a value ('Business Legal Structure', 'City: Cleburne')
_LABEL_HEAD = re.compile(r'(?i)^(business|owner|company|corporate|legal|physical|mailing|billing|'
                         r'contact|primary|type|date|state|city|zip|email|e-mail|phone|industry|'
                         r'amount|gross|annual|use of|what|how|do you|does|is |are |social|federal|'
                         r'tax|years|ownership|credit|fico|dba|applicant|first|last|full)\b')
_URLISH = re.compile(r'(?i)https?://|www\.|@|\.com\b|\.net\b|\.org\b')
_DATEY = re.compile(r'\d{1,2}/\d{1,2}/\d{2,4}|\b(19|20)\d{2}\b|\$|\bmonday|tuesday|wednesday|'
                    r'thursday|friday|saturday|sunday\b')
_VAL_JUNK = re.compile(r'(?i)^\s*(x+|n/?a|none|same|tbd|yes|no|llc|l\.l\.c\.?|inc\.?|corp\.?|'
                       r'(?:[sc][- ]?)?corp(oration)?|sole prop(rietor)?(ship)?|'
                       r'(general |limited )?partnership|limited liability (company|partnership)|'
                       r'pllc|p\.?c\.?|ltd\.?)\b\s*(-\s*[A-Za-z ]+)?\s*$')
_PROSE = re.compile(r'(?i)\b(please|thank you|by signing|hereby|agree|authorize|applicant shall|'
                    r'information provided|complete owner)\b')


def plausible_name(v):
    """A candidate merchant name that is not a label, a date, an amount, prose,
    an address, a URL or a bare entity-type word."""
    if not v:
        return False
    v = v.strip()
    if len(re.sub(r'[^A-Za-z]', '', v)) < 4:
        return False
    if (_ANYLABEL.match(v) or _VAL_JUNK.match(v) or _URLISH.search(v) or _PROSE.search(v)
            or _DATEY.search(v) or _is_street(v) or _is_city(v)):
        return False
    # v3.7.2 defect 3 — 'Jan Feb Mar Apr May Jun Jul' (a scanned chart's month
    # axis) and 'Work Phone: Cell Phone: Fax' (a blank label row) both reached
    # the rep as printed names on the El Torro deal.
    if _calendar_axis(v) or _label_echo(v):
        return False
    # v3.7.2b defect 3 — same bar: an OCR'd barcode/bar field is not a name on
    # an application either (scanned Gotham forms carry the same mail artefacts)
    if _ocr_noise_name(v):
        return False
    if len(re.findall(r'\b[a-z]{2,}\b', v)) >= 5:          # a sentence, not a name
        return False
    if sum(ch.isdigit() for ch in v) > 3:
        return False
    words = re.findall(r"[A-Za-z][A-Za-z&'.\-]*", v)
    if len(words) < 2 and not _ENTITY.search(v):
        return False                                   # 'pany', 'Est', 'Llc'
    if _LABEL_HEAD.match(v) and not _ENTITY.search(v):
        return False
    return True


def _clean_app_val(v):
    if not v:
        return ''
    v = _despace(v).strip(' :.,/-')
    v = re.sub(r'(?i)\s*\((?:if different|dba|optional)\)\s*', ' ', v).strip()
    # An OCR'd form has no layout columns, so the NEXT field on the same printed
    # row lands inside this value: ART IN GOLD's Application!.pdf reads
    # "Legal Company Name: A + |Legal Entity: Do you have an". The form's ruled
    # line comes through as '|', and the next label still carries its colon.
    v = re.split(r'\s*\|', v)[0].strip()
    v = re.split(r'(?i)\s+(?:legal entity|entity type|landlord|title|ownership|owner name|'
                 r'e-?mail|phone|fax|address|city|state|zip|dba|doing business as|'
                 r'tax id|ein|fico|credit score)\s*:', v)[0].strip()
    v = re.sub(r'\s{2,}', ' ', v)
    if _DBA_LABEL.match(v) or _LEGAL_LABEL.match(v):
        return ''
    return v if plausible_name(v) else ''


def _cands_for_label(lines, i, col, bound):
    """Candidate value cells for a label at (line i, column col). Forms print the
    value on the SAME line (right of the label), BELOW it (label row + value
    row), or ABOVE it (PMF / DocuSign overlays)."""
    def pick(j, same=False):
        if j < 0 or j >= len(lines):
            return (None, None)
        for c0, c in _nm_cells(lines[j]):
            if (c0 <= col) if same else (c0 + 3 < col):
                continue                      # left of the label = another column
            if bound is not None and c0 >= bound:
                continue                      # belongs to the next label's column
            if _ANYLABEL.match(c) or _LEGAL_LABEL.match(c) or _DBA_LABEL.match(c):
                continue
            if len(re.sub(r'[^A-Za-z]', '', c)) >= 3:
                return (c, c0)
        return (None, None)

    def pick_any(j):
        if j < 0 or j >= len(lines):
            return (None, None)
        for c0, c in _nm_cells(lines[j]):
            if c0 + 3 < col or (bound is not None and c0 >= bound):
                continue
            if _ANYLABEL.match(c) or _LEGAL_LABEL.match(c) or _DBA_LABEL.match(c):
                continue
            if re.search(r'[A-Za-z]', c):
                return (c, c0)
        return (None, None)
    same, same_c = pick(i, same=True)
    below, below_c = pick(i + 1)
    above, above_c = pick(i - 1)
    below2, _ = pick(i + 2)
    cont, cont_c = pick_any(i + 1)
    return dict(same=same, below=below, above=above, below2=below2, cont=cont,
                col=col, above_col=above_c, below_col=cont_c)


def _apply_cont(v, cont):
    """PMF wraps a value AROUND its own label: 'La Verne Home Improvement Com'
    (above) + 'pany' (below) -> 'La Verne Home Improvement Company';
    'Capital City Roofing & Sheet Metal' + 'LLC'."""
    if not cont or len(cont) > 32 or _DATEY.search(cont) or _ANYLABEL.match(cont):
        return v
    if _URLISH.search(cont) or _is_street(cont) or _is_city(cont):
        return v
    if _VAL_JUNK.match(cont) and _ENTITY_END.search(v):
        return v          # 'Breakers Plus, LLC' + the entity-type box 'Corporation'
    # the overlay wraps mid-WORD: 'THE BLACKMON ACQUISITION G' + 'ROUP INC',
    # 'ECONOMY TREE SERVICE OF N' + 'W FLORIDA INC.', '...Com' + 'pany'
    last = re.findall(r"[A-Za-z][A-Za-z&'.\-]*", v)
    if len(cont.strip()) == 1:                     # 'Arturo G Gonzalez-Astorg' + 'a'
        return v + (cont.strip().lower() if v[-1:].islower() else cont.strip())
    midword = cont[:1].islower() or (last and len(last[-1]) == 1)
    return (v + cont) if midword else (v + ' ' + cont)


def _is_wrap(c):
    """PMF / DocuSign overlays print the value ABOVE its label and push the
    wrapped tail BELOW it, indented further right:

        col 41 |  La Verne Home Improvement Com      <- value (above)
        col  5 |  Legal Company Name                 <- label
        col 67 |                       pany          <- wrapped tail (below)

    A genuine 'value below the label' form (Akatsukisho, Powerhouse) puts the
    value at or left of the label's own column, never right of the line above."""
    return bool(c.get('above') and c.get('cont')
                and c.get('above_col') is not None and c.get('below_col') is not None
                and c['above_col'] > c['col'] + 3
                and c['below_col'] > c['above_col']
                and plausible_name(_clean_app_val(c['above'])))


def _pick_value(c, orient):
    if _is_wrap(c):
        return _apply_cont(c['above'], c['cont'])
    keys = ('same', orient, 'below', 'above', 'below2') if orient else \
           ('same', 'below', 'above', 'below2')
    seen = []
    for k in keys:
        if k in seen:
            continue
        seen.append(k)
        v = c.get(k)
        if v and plausible_name(_clean_app_val(v)):
            return _apply_cont(v, c.get('cont')) if k == 'above' else v
    return None


_OWNER_LABEL = re.compile(r"(?i)^\s*(?:owner|applicant|principal|guarantor|officer)?\s*"
                          r"(?:full name|owner name|owner/officer name|first name|last name|"
                          r"name of owner|principal name)\s*[:\?]?\s*$")


def app_owner_names(text):
    """Normalised owner/guarantor names printed on the form, read ONLY from
    unambiguous label/value geometry (value on the label's own line, or the
    line below, and right of the label). Used only to REJECT a business-name
    candidate, so a miss is safe and a false positive is not. Kept deliberately
    conservative: a greedy version that also scanned LEFT of the label (as the
    PMF overlays would need) wrongly killed the real DBA 'Grace Transitions' on
    Little Town LLC."""
    lines = text.split('\n')
    out = set()
    for i, raw in enumerate(lines):
        for col, c in _nm_cells(raw):
            m = re.match(r"(?i)^(?:owner|applicant|principal)?\s*(?:full name|owner name|"
                         r"owner/officer name)\s*[:\?]\s*(.+)$", c)
            if m:
                out.add(_norm_biz(m.group(1)))
                continue
            if not _OWNER_LABEL.match(c):
                continue
            for j in (i, i + 1):
                for v0, v in (_nm_cells(lines[j]) if 0 <= j < len(lines) else []):
                    if v0 < col or _ANYLABEL.match(v) or _OWNER_LABEL.match(v):
                        continue          # only values to the RIGHT of the label
                    if plausible_name(_clean_app_val(v)):
                        out.add(_norm_biz(v))
    return {o for o in out if o}


def app_business(text):
    """(legal, dba) from an application form."""
    lines = text.split('\n')
    found = []
    for i, raw in enumerate(lines):
        cells = _nm_cells(raw)
        for k, (col, c) in enumerate(cells):
            bound = next((c0 for c0, cc in cells[k + 1:]
                          if _ANYLABEL.match(cc) or _LEGAL_LABEL.match(cc)
                          or _DBA_LABEL.match(cc)), None)
            m = _LEGAL_INLINE.match(c)
            if m and not _ANYLABEL.match(m.group(1).strip()):
                found.append(('legal', dict(same=m.group(1).strip())))
                continue
            m = _DBA_INLINE.match(c)
            if m and not _ANYLABEL.match(m.group(1).strip()):
                found.append(('dba', dict(same=m.group(1).strip())))
                continue
            if _LEGAL_LABEL.match(c):
                found.append(('legal', _cands_for_label(lines, i, col, bound)))
            elif _DBA_LABEL.match(c):
                found.append(('dba', _cands_for_label(lines, i, col, bound)))
    # which geometry does THIS form use? decided once, from all its labels
    votes = Counter()
    for _, c in found:
        if c.get('same') or _is_wrap(c):
            continue
        a = c.get('above') and plausible_name(_clean_app_val(c['above']))
        b = c.get('below') and plausible_name(_clean_app_val(c['below']))
        if a and not b:
            votes['above'] += 1
        elif b and not a:
            votes['below'] += 1
    orient = sorted(votes.items(), key=lambda kv: (-kv[1], kv[0]))[0][0] if votes else None
    legal = dba = ''
    for kind, c in found:
        v = _clean_app_val(_pick_value(c, orient) or '')
        if kind == 'legal' and not legal:
            legal = v
        elif kind == 'dba' and not dba:
            dba = v
    if legal and dba and _norm_biz(legal) == _norm_biz(dba):
        dba = ''
    if dba and not _ENTITY.search(dba) and _norm_biz(dba) in app_owner_names(text):
        dba = ''                       # 'Stanley burdier' is the owner, not a DBA
    if not legal and not dba:
        legal, dba = _bare_form_names(text)
    return _title(legal), _title(dba)


def _bare_form_names(t):
    """Last resort for a FLATTENED form whose labels were dropped by the PDF
    export — only the typed values survive, in field order. Allen K. Ryan's
    'Application.Larry USA (1).pdf' is 712 characters with no label anywhere:
    'MOS CHICKEN AND RIBS, LLC' (L005) / 'Allen K. Ryan`s Chicken & Ribs' (L007)
    / EIN / street / city. The first two plausible names printed ABOVE the
    address block are (legal, dba). Gated hard — <=40 non-blank lines, an EIN
    and an address block — so an ordinary application can never reach it."""
    lines = [l for l in t.split('\n') if l.strip()]
    if not (3 <= len(lines) <= 40):
        return '', ''
    flat = [_despace(re.sub(r'\s{2,}', ' ', l.strip())) for l in lines]
    if not (any(re.search(r'\b\d{2}-?\d{7}\b', l) for l in lines)
            and any(_is_city(l) for l in flat)):
        return '', ''
    out = []
    for raw in t.split('\n'):
        if _is_city(_despace(re.sub(r'\s{2,}', ' ', raw.strip()))):
            break
        for _, c in _nm_cells(raw):
            c = _despace(c)
            if _is_city(c) or _is_street(c):
                return (out + ['', ''])[:2]
            if plausible_name(_clean_app_val(c)) and not _bad_name(c):
                out.append(c)
                if len(out) == 2:
                    return out
    return (out + ['', ''])[:2]


# ============================ choosing between them ============================
def _norm_biz(s):
    """Comparison form of a business name: lowercase, punctuation to spaces,
    entity suffixes dropped."""
    s = re.sub(r'[^a-z0-9 ]', ' ', str(s or '').lower())
    s = re.sub(r'\b(llc|inc|corp|corporation|ltd|co|company|the|pc|p c|lp)\b', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()


def _biz_compatible(a, b):
    a, b = _norm_biz(a), _norm_biz(b)
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    aw, bw = set(a.split()), set(b.split())
    return bool(aw and bw) and len(aw & bw) / min(len(aw), len(bw)) >= 0.5


def _completes(app, stmt):
    """True when the statement name is the application's name spelled out in
    full: every application token matches a statement token by prefix and at
    least one is a strict truncation.  'All Star Welding, Fabricators &
    Transport Inc' -> 'ALL STAR WELDING FABRICATORS AND TRANSPORTATION INC'
    (yes);  'Helio GreenTech' vs 'HELIO GREEN TECH LLC' (no — 'greentech'
    matches nothing);  'Benchmark Properties & Development' vs '... AND
    DEVELOPMENT' (no — nothing is truncated)."""
    aw, sw = _norm_biz(app).split(), _norm_biz(stmt).split()
    if not aw or not sw or len(sw) <= len(aw):
        return False
    strict = False
    for w in aw:
        hit = [s for s in sw if s.startswith(w)]
        if not hit:
            return False
        strict = strict or any(len(s) > len(w) for s in hit)
    return strict


def _plurality(values, rank=None):
    """v3.7.2b defect 2 — the ONE deterministic plurality vote.

    `max(set(values), key=values.count)` walks a SET, so whenever the top count
    is tied Python's per-process hash seed decides the winner. On the ORTIZ
    STFG CORP Comerica deal the two names each had 1 vote and the SAME upload
    returned 'Ortiz Stfg CORP' under PYTHONHASHSEED=42 and the OCR'd mail
    barcode under PYTHONHASHSEED=1 — a deal whose headline appeared or vanished
    depending on which process read it. _stmt_majority() already had an
    explicit order for the deal-level name vote; this is the same contract for
    every remaining vote (per-account name, merged bank label, merchant state).

    Order: count DESC, then whatever `rank` adds, then the value itself, so the
    answer depends only on the votes."""
    if not values:
        return None
    cnt = Counter(values)
    rank = rank or (lambda v: ())
    return sorted(cnt, key=lambda v: (-cnt[v],) + tuple(rank(v)) + (str(v),))[0]


def _name_rank(v):
    """Tie-break for printed-name votes, matching _stmt_majority(): a printed
    entity suffix first ('SUPREME MARKETING GROUP, LLC' over the owner's
    personal account title), then the longer spelling."""
    return (0 if _ENTITY.search(str(v)) else 1, -len(str(v)))


def _stmt_majority(stmt_votes):
    """(name, count, dba) — the statements' own answer.

    Two properties matter here and neither was true of the old
    `max(set(names), key=names.count)`:

    * DETERMINISM.  max() over a set walks the set in hash order, so two runs
      of the same deal could return different names whenever the top count was
      tied.  The order is now explicit: count, then an entity suffix, then the
      longer name, then alphabetical.
    * A PRINTED ENTITY SUFFIX OUTRANKS A PERSONAL ACCOUNT TITLE.  Supreme
      Marketing Group LLC uploads 4 Chase statements titled 'MARIA E MACIAS'
      (the owner's personal account) and 3 BofA statements titled 'SUPREME
      MARKETING GROUP, LLC'; a plain majority hands the rep the owner's name.
      Same shape on Oluwadara Dental Corporation (2 Citi statements titled
      'OLUWADAYO OLUWADARA').  When ANY statement prints an entity suffix, only
      those candidates are eligible."""
    cand = [v[0] for v in stmt_votes if v[0]]
    if not cand:
        return '', 0, ''
    pool = [c for c in cand if _ENTITY.search(c)] or cand
    cnt = Counter(_norm_biz(c) for c in pool)
    ranked = sorted(cnt.items(),
                    key=lambda kv: (-kv[1],
                                    not any(_ENTITY.search(c) for c in pool
                                            if _norm_biz(c) == kv[0]),
                                    -len(kv[0]), kv[0]))
    key, n = ranked[0]
    forms = sorted({c for c in pool if _norm_biz(c) == key}, key=lambda c: (-len(c), c))
    sd = sorted({v[1] for v in stmt_votes if v[1] and _norm_biz(v[0]) == key},
                key=lambda d: (-len(d), d))
    return forms[0], n, (sd[0] if sd else '')


def choose_business(app_legal, app_dba, stmt_votes):
    """stmt_votes = [(legal, dba)], one per statement file.
    Returns (display, legal, dba, alias).

    (1) the application's legal name wins when it is plausible;
    (2) 2+ statements that agree override an application value the statements
        contradict AND that carries no entity suffix (label junk, an owner's
        first name, a typo'd fragment: 'merchant cash advance?' -> E & C Framing
        CORP, 'outstanding merchant' -> SHIFTING GEARZ AUTO SALES LLC);
    (3) with no application value, the statements' majority;
    (4) a compatible-but-differently-spelled bank spelling is kept as
        business_alias so either printed name matches ('HELIO GREEN TECH LLC'
        vs the app's 'Helio GreenTech');
    (5) the DBA is always carried so either printed name matches."""
    legal, dba, alias = app_legal, app_dba, ''
    smaj, n, sdba = _stmt_majority(stmt_votes)
    if not legal and smaj:
        legal, dba = smaj, (dba or sdba)
    elif legal and smaj:
        if _biz_compatible(legal, smaj):
            if _completes(legal, smaj) and n >= 2:
                alias, legal = legal, smaj      # the bank prints the merchant's
                dba = dba or sdba               # abbreviation in full
            elif _norm_biz(smaj) != _norm_biz(legal):
                alias = smaj                    # same merchant, bank's spelling
            if sdba and len(sdba) > len(dba or ''):
                dba = sdba
        elif n >= 2 and not _ENTITY.search(legal) and _ENTITY.search(smaj):
            # v3.7.8: the override demands the statements' name carry a REAL
            # entity suffix — 4 statements agreeing on the bank's own
            # "Wardsville Branch" must not beat the application's plausible
            # "Gerlach Construction" (the junk-app cases this rule was built
            # for — E & C Framing CORP, SHIFTING GEARZ AUTO SALES LLC — are
            # all suffix-carrying and keep overriding)
            alias, legal = legal, smaj          # app value is junk / an owner name
            dba = dba or sdba
    if not legal and not dba:
        dcand = sorted({v[1] for v in stmt_votes if v[1]}, key=lambda d: (-len(d), d))
        if dcand:
            dba = dcand[0]
    return _biz_display(legal, dba), legal, dba, alias

# ============================== application parsing ==============================
# ---- flattened-AcroForm label/value reader (v3.7.1) --------------------------
# Every funder form except PMF/Synergy read as blank: these PDFs are flattened
# AcroForms, and `pdftotext -layout` puts a field's typed value one ROW above or
# below its label depending on the field's baseline, so every `label:\s*` /
# `label\s{2,}` regex misses. ALMA ENERGY (Synergy) prints:
#      7|                Alma Energy Group, LLC                 Legal Entity:
#      8|Legal Company Name :
#     34|                          04/09/2008
#     35|Business Inception Date:                               Landlord Phone:
# A4 Trucking prints the same form with the value BELOW the label. form_value()
# reads the label's own cell first, then the nearest cell above/below inside the
# label's column band — bounded on the right by the next label in the window,
# which is what rejects "Corporation" at col 98 while accepting "Alma Energy
# Group, LLC" at col 37.
_CELL = re.compile(r'\S(?:\s?\S)*')      # a "cell" = a run broken only by 2+ spaces
_LABELISH = re.compile(
    r'(?i)^\W*(legal|company|business|corporate|corporation|dba|doing business|d\.?b\.?a|'
    r'tax\s*id|federal|ein|employer|address|physical|mailing|city|state|zip|phone|fax|email|'
    r'website|entity|type|industry|product|incorporat|landlord|rent\b|own\b|inception|'
    r'start(?:ed)?\s*date|date\s*business|gross|annual|revenue|average|balance|monthly|credit\s*card|'
    r'volume|loan\s*amount|amount|requested|request|owner|first\s*name|last\s*name|middle|mi:|'
    r'social\s*security|ssn|date\s*of\s*birth|dob|home|cell|mobile|ownership|%\s*ownership|'
    r'signature|title|position|term|use\s*of\s*proceeds|years?\s*in|fico|credit\s*score|merchant|'
    r'applicant|processing|terminal|reference|partner|principal|officer|full\s*name|purpose|'
    r'reason|how\s|what\s|do\s|is\s|are\s|please|number|no\.|#)')
_VAL = {
 'date':  re.compile(r'(\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}/\d{4}|'
                     r'(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2},?\s+\d{4}|'
                     r'(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{4})', re.I),
 'money': re.compile(r'\$?\s*(\d[\d,]{2,}(?:\.\d{2})?)(?!\d)'),
 'fico':  re.compile(r'\b([3-8]\d{2})\b'),
 'ein':   re.compile(r'\b(\d{2}-?\d{7})\b'),
 'pct':   re.compile(r'\b(100|\d{1,2})\s*%?'),
}
_JUNK = re.compile(r'(?i)^(same|n/?a|none|no|yes|tbd|llc|inc|corp|the business|dia|dba|current|-+|_+|\.+|\$|x)$')
# a "value" cell that is really spillover prose or the next label
_NOTVALUE = re.compile(r'(?i)^(sole\s*prop|business\s*dba|any other|appears above|registered with|'
                       r'the business|as registered|portion of)|application|information portion')

# ---- v3.7.2b defect 1: a NUMBER IS ONLY A NUMBER WHEN IT STANDS ALONE. ------
# El Torro 1 LLC's scanned application (fixtures_v372/eltorro_application_ocr.txt)
# ends with the DocuSign signature hash on its own line, immediately above the
# request label:
#     F45304B4BB2D4D3
#     Loan amount you're requesting: (include the amount to be paid off from
#     your existing loan/advance) ($):
# form_value() searched the label's column band, _VAL['money'] found "45304"
# INSIDE the hash, and the Summary card told the rep the merchant asked for
# $45,304 — a figure that exists nowhere on the page. The merchant left the
# field blank; an empty request plus "Pull Transactions" is the honest answer.
#
# Two rules, both applied to EVERY numeric field parse_app publishes (requested
# today; gross annual sales, rent and balances the moment a reader is added for
# them) rather than to the one pattern that got caught:
#   (1) a digit run glued to letters, '#' or a hyphenated group is an
#       identifier — an envelope id, a signature hash, an account, routing or
#       reference number — never an amount;
#   (2) money has to LOOK like money: a currency marker, a thousands separator,
#       or cents. "45,000", "$45000" and "45000.00" are amounts; a bare "45304"
#       sitting in a hash is not.
def _num_is_identifier(text, s, e):
    """True when the digit run text[s:e] is part of a larger alphanumeric or
    hyphenated token (hash / envelope id / account or reference number).

    Deliberately character-by-character rather than an anchored regex: '$' and
    '\\Z' differ on a trailing newline, and the character we care about is the
    one TOUCHING the digits — a line break means the digits stand alone."""
    b1 = text[s - 1] if s >= 1 else ''
    b2 = text[s - 2] if s >= 2 else ''
    a1 = text[e] if e < len(text) else ''
    a2 = text[e + 1] if e + 1 < len(text) else ''
    if b1.isalnum() or b1 == '#':
        return True                    # "F45304...", "ID#45304"
    if b1 == '-' and b2.isdigit():
        return True                    # "42-5254-4344"
    if a1.isalpha():
        return True                    # "45304B4BB2D4D3"
    if a1 == '-' and a2.isdigit():
        return True                    # "93-1702301"
    return False


# the "($):" / "$" / "Amount ($)  " a form prints between its label and the box
# the merchant writes in. Only whitespace and label punctuation may sit between
# the marker and the digits, and only within the 40 characters before them, so
# a '$' elsewhere on the page never lends its authority to a bare number.
_MONEY_MARK = re.compile(r'\$[ \t:.,()\[\]#=_-]*\Z')


def _money_shape(num, before):
    """True when this digit run is written the way money is written: a currency
    marker on the label ("Loan amount you're requesting ($):     550000"),
    thousands separators, or cents."""
    n = num.strip().rstrip(',.')
    # a comma only counts as a thousands separator when it separates thousands:
    # the IOU guideline sheet prints "NMLS ID#: 37051," and the trailing comma
    # made a licence number look like money
    if re.fullmatch(r'\d{1,3}(?:,\d{3})+(?:\.\d{2})?', n) or re.search(r'\.\d{2}$', n):
        return True
    return bool(_MONEY_MARK.search(before[-40:]))


def _app_number_ok(kind, text, s, e):
    """The shared guard for every numeric application field."""
    if kind == 'text':
        return True
    if _num_is_identifier(text, s, e):
        return False
    if kind == 'money':
        return _money_shape(text[s:e], text[:s])
    return True

def _cells(line):
    return [(m.start(), m.end(), m.group()) for m in _CELL.finditer(line)]

def _is_label(txt):
    return bool(_LABELISH.match(txt.strip()))

def _take(seg, kind):
    """Validate one candidate value cell. The two guards are both field-proven:
    Breakers Plus prints its PHONE number next to the request label (8648599314)
    and 'bequest builders' prints 499 — neither is a funding amount — and the
    Loan Application prose "appears above under the Company Information portion
    of the Loan Application for" was being read as a business name."""
    seg = seg.strip(' \t:._')
    if not seg:
        return ''
    if kind == 'text':
        # v3.7.2 defect 3 — a whole ROW of empty labels is not a value. El
        # Torro's scanned application prints "Work Phone:  Cell Phone:  Fax:"
        # two lines above "Product Sold:", and form_value's column-band search
        # published industry = "Work Phone: Cell Phone: Fax" to the rep. The
        # test runs BEFORE the 2-space truncation because OCR has already
        # collapsed the form's columns to single spaces.
        if _label_echo(seg):
            return ''
        seg = re.sub(r'\s{2,}.*$', '', seg).strip(' .:_')
        # v3.7.9 — single-spaced OCR glues the NEXT "Label: value" pair onto
        # this value ("Industry: Construction (general contractor) Started
        # Date: 2022-01-01" published the date as part of the industry —
        # Suburban Contractors / Ruby Capital form). An interior token that
        # ends in ':' AND is label vocabulary cuts the value there. The colon
        # requirement is what keeps real values safe: "Skilled Home Care"
        # ('home' is vocabulary) has no colon and is never touched.
        for _lm in re.finditer(r'\s([A-Za-z][\w /&%.\-]{1,28}:)', seg):
            if _is_label(_lm.group(1)):
                seg = seg[:_lm.start()].strip(' .:_')
                break
        # v3.7.2 defect 3 — the tail of a QUESTION label. Gotham's form prints
        # "Type of Business? Restaurant"; the label pattern stops at the word,
        # so the '?' rode along into the rep-facing value ("? Restaurant").
        seg = seg.lstrip('?!;,-–—) \t')
        # v3.7.8 — a pure parenthetical is the label's own hint, not an answer:
        # "Industry Type: (Description)" published "(Description)" as the
        # industry (Gerlach / Creative Capital form); the real value ("Other")
        # sits in the column band below and the band search must get its turn.
        if re.fullmatch(r'\(\s*[\w /&.-]{2,30}\s*\)', seg):
            return ''
        if (len(re.findall(r'[A-Za-z]', seg)) < 3 or _JUNK.match(seg) or _is_label(seg)
                or _NOTVALUE.search(seg) or _label_echo(seg) or len(seg.split()) > 6):
            return ''
        return seg[:80]
    # v3.7.8 — a cell that is NOTHING BUT a bare digit run is the typed answer
    # to a money field ("Funding Amount Requesting:" over a lone "150000").
    # _money_shape stays for digits embedded in prose. Round-hundreds only:
    # the corpus diff caught the first cut of this rule reading ZIP CODES as
    # requested amounts ("75081" Richardson TX, "10018" Manhattan — the band
    # search wanders into the address column). People request round numbers;
    # ZIPs are arbitrary — %100 == 0 separates them cleanly.
    if kind == 'money' and re.fullmatch(r'\$?\s*\d{4,8}', seg):
        try:
            v = float(seg.lstrip('$ '))
            if 1000 <= v <= 10_000_000 and int(v) % 100 == 0:
                return seg.lstrip('$ ')
        except ValueError:
            pass
        return ''
    # v3.7.8 — entity fields answer with exactly the words _JUNK rejects
    # ("LLC", "Corp"); normalise through the closed list instead.
    if kind == 'entity':
        return _entity_kind(seg)
    # v3.7.2b defect 1 — take the first candidate in the cell that is actually a
    # NUMBER and not part of an identifier (El Torro's DocuSign hash
    # "F45304B4BB2D4D3" published $45,304 as the requested amount).
    for m in _VAL[kind].finditer(seg):
        if not _app_number_ok(kind, seg, m.start(1), m.end(1)):
            continue
        if kind == 'money':
            # unchanged from v3.7.1: an out-of-range figure ends the cell (the
            # Breakers Plus phone number, 'bequest builders' 499) — only the
            # identifier/shape guard above skips forward
            try:
                if not (1000 <= float(m.group(1).replace(',', '')) <= 10_000_000):
                    return ''
            except ValueError:
                return ''
        return m.group(1)
    return ''

def form_value(t, pats, kind='text', window=2):
    """Read a flattened AcroForm's value for any of `pats`: the tail of the
    label's own cell, else the nearest cell BELOW/ABOVE it inside the label's
    column band. Returns '' when nothing validates — an empty field is always
    better than a wrong one."""
    lines = t.split('\n')
    cl = [_cells(l) for l in lines]
    for pat in pats:
        rx = re.compile(pat, re.I)
        for i, l in enumerate(lines):
            m = rx.search(l)
            if not m:
                continue
            host = next((c for c in cl[i] if c[0] <= m.start() < c[1]), None)
            c0 = host[0] if host else m.start()
            v = _take(host[2][(m.end() - c0):] if host else l[m.end():], kind)
            if v:
                return v
            right = 10 ** 6
            for j in range(max(0, i - window), min(len(lines), i + window + 1)):
                for s, e, txt in cl[j]:
                    if s > (host[1] if host else m.end()) and _is_label(txt):
                        right = min(right, s)
            # v3.7.8 — entity answers only come from BELOW their label (the
            # above-rows sweep grabbed an 'LLC' from unrelated form text and
            # published it for two Corporation filers — Waves, ANDYMAN)
            _js = ([i + d for d in range(1, window + 1)] if kind == 'entity'
                   else [i + d for d in range(1, window + 1)]
                        + [i - d for d in range(1, window + 1)])
            for j in _js:
                if not (0 <= j < len(lines)):
                    continue
                # v3.7.8 — an entity OPTIONS row ("LLC  Corporation  Sole Prop
                # Partnership", nothing ticked in the flattened text) is not an
                # answer: the corpus diff caught the band search publishing
                # 'LLC' for e & c framing CORP. Two or more entity-kind cells
                # on one line = the form's own choices; skip the line.
                if kind == 'entity' and sum(
                        1 for _s2, _e2, _t2 in cl[j] if _entity_kind(_t2)) >= 2:
                    continue
                for s, e, txt in cl[j]:
                    # v3.7.8 — an entity ANSWER collides with label vocabulary
                    # ('Corporation' is a _LABELISH head word): a cell that IS
                    # a pure entity kind is the value, not a label (Waves —
                    # skipping it let a stray 'LLC' one row lower win)
                    if s < c0 - 3 or s >= right or (
                            _is_label(txt) and not (kind == 'entity' and _entity_kind(txt))):
                        continue
                    v = _take(txt, kind)
                    if v:
                        return v
    return ''

# label vocabulary the colon/2-space readers never had: "Legal Company Name :"
# (space BEFORE the colon — this alone broke ALMA and ANDYMAN), "Business
# Inception Date", "Loan Amount Requested", "Fed ID", "Employer Identification
# Number", "Ownership%" (no space, BURBANK), "Personal credit score (or
# approximately)" (Tee's).
P_BIZ = [r'exact legal business name\s*:?', r'legal\s*/?\s*corpor\w*\s*(?:business\s*)?name\s*:?',
         r'legal\s*(?:company|business)\s*name\s*:?', r'business\s*legal\s*name\s*:?',
         r'corporation name\s*:?', r'\blegal name\s*:?']
P_REQ = [r'loan amount requested\s*:?', r'amount requested\s*:?',
         r'requested (?:advance |funding |loan )?amount\s*:?', r'financing amount\s*:?',
         r'request amount\s*:?', r'amount of money requested', r'\bloan amount\b\s*:?',
         # Creative Capital's gerund form (Gerlach, v3.7.8)
         r'funding amount requesting\s*:?',
         r'requesting \(\$\)\s*:?', r'\bfunding amount\s*:?']
# v3.7.8 — entity labels for the form_value fallback ('Type of Business
# Entity:' with 'LLC' printed rows below in the label's column band)
P_ENT = [r'type of business entity\s*:?', r'(?:business\s+)?entity\s+type\s*:?',
         r'legal\s+entity(?:\s+type)?\s*:?', r'(?:business\s+)?legal\s+structure\s*:?',
         r'entity\s+structure\s*:?']
P_START = [r'business start date\s*:?', r'business inception date\s*:?', r'date business started\s*:?',
           r'business started\s*:?', r'inception date\s*:?', r'start(?:ed)? date\s*:?',
           r'in business since\s*:?', r'became? owner of the business']
P_FICO = [r'\bfico(?: score)?\s*:?', r'(?:personal |estimated )?credit score\s*(?:\(or approximately\)\s*)?:?']
P_EIN = [r'federal (?:tax )?id\s*(?:#|number)?\s*:?', r'\bfed id\s*:?', r'tax id\s*(?:/\s*ein)?\s*:?',
         r'employer identification\s*(?:number)?\s*(?:\(?ein\)?)?\s*:?', r'\bein\b\s*:?']
P_IND = [r'industry\s*/?\s*product sold\s*:?', r'company type\s*/\s*industry\s*:?', r'industry type\s*:?',
         r'products?\s*(?:/|and )?\s*services?\s*:?', r'product sold\s*:?', r'\bindustry\b\s*:?',
         r'type of business\s*:?', r'products sold or services offered']
P_OWN = [r'%\s*of ownership\s*:?', r'ownership\s*%\s*:?', r'%\s*ownership\s*:?',
         r'of the business do you own']

# ---- v3.7.2b defect 1: ENTITY IS A LEGAL FORM, NOT A TRADE. ----------------
# El Torro's scanned application prints the entity row as unticked checkboxes
# and the next question on the SAME OCR line:
#   "Entity Type: OCorp OLLC OSole Prop OPartnership Type of Business? Restaurant"
# so `Type of Business\?\s*([A-Za-z]+)` — a pattern meant for forms that label
# the legal form that way — published entity = "Restaurant" to the rep. Nothing
# on the page says what the entity is (no box is ticked), and "Restaurant" is
# the answer to a different question. An entity is one of a closed list or it
# is nothing; a lender's box asks for LLC / Corp / Sole Prop, never a cuisine.
_ENTITY_KINDS = [
    (r'l\.?l\.?c|limited liability|p\.?l\.?l\.?c', 'LLC'),
    (r'corp|inc\b|incorporated|s[- ]?corp|c[- ]?corp', 'Corporation'),
    (r'sole\s*prop', 'Sole Prop'),
    (r'l\.?l\.?p|general\s*partnership|partnership', 'Partnership'),
    (r'l\.?p\.?$|limited partnership', 'LP'),
    (r'p\.?c\.?$|professional corporation', 'PC'),
    (r'trust', 'Trust'),
]
_ENTITY_KINDS_C = [(re.compile(r'(?i)^\W*(?:' + p + r')', re.I), v) for p, v in _ENTITY_KINDS]


def _entity_kind(v):
    """The application's entity answer, normalised to a real entity kind — or
    '' when the form did not actually answer the question."""
    s = re.sub(r'\s+', ' ', str(v or '')).strip(' .:,-')
    if not s:
        return ''
    for rx, canon in _ENTITY_KINDS_C:
        if rx.match(s):
            return canon
    return ''


def _tib_from_start(start):
    """TIB from ANY start date we end up with (v3.7.1): TIB used to be derived
    only inside the one 'Business Start Date' branch, so every newly-read
    inception date yielded no time-in-business at all."""
    m = re.search(r'(\d{1,2})[/-](?:\d{1,2}[/-])?(\d{4})|(\d{4})-(\d{2})-\d{2}', str(start or ''))
    if not m:
        return None
    mo, yr = (int(m.group(1)), int(m.group(2))) if m.group(2) else (int(m.group(4)), int(m.group(3)))
    if not (1 <= mo <= 12):
        return None
    today = _dt.date.today()
    return max((today.year - yr) * 12 + (today.month - mo), 0)

def parse_app(t):
    def g(*ps):
        for p in ps:
            m = re.search(p, t)
            if m and m.group(1).strip():
                return m.group(1).strip()
        return ''

    def gnum(kind, *ps):
        """g() for a NUMERIC field: the same pattern list, but a match whose
        digits are part of an identifier — or, for money, that is not written
        the way money is written — is skipped rather than published.
        v3.7.2b defect 1: `Loan amount[^\\d]{0,80}([\\d,]{4,})` read '45304'
        out of El Torro's DocuSign hash 'F45304B4BB2D4D3'.

        Deliberately keeps g()'s FIRST-match-per-pattern semantics — a rejected
        match falls through to the next PATTERN, it does not go hunting for a
        second number under the same label, which would be a new read rather
        than a guard on the existing one."""
        for p in ps:
            m = re.search(p, t)
            if not m or not m.group(1).strip():
                continue
            if _app_number_ok(kind, t, m.start(1), m.end(1)):
                return m.group(1).strip()
        return ''
    # v3.7.0: colon-LESS label-value forms (the PMF application prints
    # "Business Start Date    12/11/2006" — label, 2+ spaces, value on the
    # same line, next column 3+ spaces later). Existing colon patterns always
    # try FIRST so Gotham / Southern Poultry keep reading identically.
    start = g(r'Business Start Date:\s*([\d/]+)',
              r'(?i)Business Start Date\s{2,}([\d/]+)')
    tib = None
    m = re.search(r'(\d{1,2})/(\d{1,2})/(\d{4})', start)
    if m:
        yr, mo = int(m.group(3)), int(m.group(1))
        today = _dt.date.today()          # Opus hardcoded "July 2026" - TIB drifted monthly
        tib = (today.year - yr) * 12 + (today.month - mo)
        tib = max(tib, 0)
    else:
        yb = g(r'Years in Business:\s*(\d+)', r'(?i)Years in Business\s{2,}(\d+)')
        if yb:
            tib = int(yb) * 12
    ent = _entity_kind(g(r'Entity Type:\s*([A-Za-z ]+?)\s{2,}', r'Type of Business\?\s*([A-Za-z]+)',
                         r'Entity Type:\s*(\w+)', r'(?i)Type of Business\s{2,}([A-Za-z]+)'))
    req = gnum('money', r"requesting \(\$\):\s*([\d,]+)", r"requesting.*?\(\$\):\s*([\d,]+)",
               r"Loan amount[^\d]{0,80}([\d,]{4,})",
               r'(?i)Financing Amount\s{2,}\$?\s?([\d,]+)')
    fico = gnum('fico', r'Credit Score:\s*(\d+)', r'Personal Credit Score:\s*(\d+)',
                r'(?i)\bFICO(?:\s+Score)?\s{2,}(\d{3})\b')
    # v3.7.0 name pass: the regex chain that used to live here understood one
    # label geometry ("Label:  value" on a single line) and handed back
    # 'Business DBA' (Akatsukisho prints the two labels on one row and the value
    # on the next), 'pany' (Blackbird — the PMF overlay wraps 'La Verne Home
    # Improvement Com' AROUND its own label), 'LLC' (Capital City) and
    # 'merchant cash advance?'. app_business() reads all three geometries and
    # returns the DBA too — the folder the rep knows the deal by is frequently
    # the DBA (Breakers Plus, First Coast, ART IN GOLD, POWERHOUSE GYM).
    business, business_dba = app_business(t)
    # v3.7.9 — single-spaced OCR glues the empty next label onto the name:
    # "Business Name: SUBURBAN CONTRACTORS, LLC DBA:" read the trailing
    # "DBA" as part of the legal name
    if business:
        business = re.sub(r'(?i)[\s,]+d\.?b\.?a\.?[:.]?\s*$', '', business).strip()
    if not ent and business:
        # the PMF form has no entity field at all — the legal name's own
        # suffix is the only entity evidence on the page
        if re.search(r'(?i)\bl\.?l\.?c\.?\s*$', business):
            ent = 'LLC'
        elif re.search(r'(?i)\b(inc|corp|corporation)\.?\s*$', business):
            ent = 'Corporation'
    out = dict(business=business,
               business_legal=business, business_dba=business_dba,
               ein=g(r'Federal ID:\s*([\w-]+)', r'(?i)Tax ID\s*/\s*EIN\s{2,}([\d-]+)'),
               entity=ent,
               industry=g(r'Industry\s*/\s*Product Sold:\s*(.+?)\s*$', r'Product Sold:\s*(.+?)\s{2,}',
                          r'(?im)^\s*Industry\s{2,}(.+?)(?:\s{3,}|\s*$)'),
               state=_app_state(t) or '',
               fico=int(fico) if fico.isdigit() else None,
               ownership=g(r'% Of Ownership:\s*(\d+)', r'% of Ownership:\s*(\d+)',
                           r'(?i)Ownership %\s{2,}(\d+)'),
               requested=_f(req) if req else None,
               start_date=start, tib_months=tib)
    # ---- v3.7.1: the readers above understand exactly one form family (PMF /
    # Synergy). Everything else — MM5, LivePay, Bridge, JDJ, GFunding, PBI —
    # extracted essentially nothing, so form_value() fills ONLY the fields the
    # existing readers left empty; a field they already read is never touched.
    # 'business' is deliberately NOT in this loop: the name is chosen against the
    # statement headers too, and a generic form read of it downgraded 2 corpus
    # deals (GOLDEN SAINTS "Golden Sants LLC" over the statements' correct name)
    # and produced 6 junk names ("Doing Busines —, 'orporation cash advance?").
    # P_BIZ stays available for the name reader that owns that arbitration.
    for key, pats, kind in (('requested', P_REQ, 'money'),
                            ('start_date', P_START, 'date'), ('fico', P_FICO, 'fico'),
                            ('ein', P_EIN, 'ein'), ('industry', P_IND, 'text'),
                            ('entity', P_ENT, 'entity'),      # v3.7.8 (Gerlach)
                            ('ownership', P_OWN, 'pct')):
        if out.get(key) in (None, '', 0):
            # entity values sit up to 4 rows under their label on stacked-column
            # forms ('Type of Business Entity:' … two header rows … 'LLC')
            v = form_value(t, pats, kind, window=(4 if kind == 'entity' else 2))
            if v:
                out[key] = int(v) if key == 'fico' else (_f(v) if key == 'requested' else v)
    if not out.get('tib_months') and out.get('start_date'):
        out['tib_months'] = _tib_from_start(out['start_date'])
    # v3.7.8 — when the form's entity read CONFLICTS with the legal name's own
    # suffix, the suffix wins: the Synergy template prints "Corporation" under
    # "Legal Entity:" as boilerplate even for LLC filers ("Alma Energy Group,
    # LLC" → form says Corporation). A name that ends in LLC/Inc is the
    # merchant's own filing; a pre-printed form word is not.
    _bz = str(out.get('business') or '')
    _sfx = ('LLC' if re.search(r'(?i)\bl\.?l\.?c\.?\s*$', _bz)
            else 'Corporation' if re.search(r'(?i)\b(inc|corp|corporation)\.?,?\s*$', _bz)
            else None)
    if _sfx and out.get('entity') and out['entity'] != _sfx:
        out['entity'] = _sfx
    return out

# ---- v3.7.1 application vocabulary -------------------------------------------
# Every pattern below was counted over the corpus's 298 statements; anything
# that carried statement mass was DELIBERATELY excluded and the reason is on
# the line. Bare 'dba' (50 statements), bare 'social security' / 'date of
# birth' (44 each — the privacy disclosure "...social security number, Date of
# Birth. Please..."), 'consumer reporting agenc' (52), bare 'signature' (5 —
# "POS Signature Purchase"), bare 'tax id' (6 — "ADP Tax  ID:K67UC..." in ACH
# descriptions) and 'business information' (59) are all absent on purpose.
_APP_SIGNALS = [
 ('legal_name',   r'legal\s*[/&]?\s*(?:corpor\w*\s*)?(?:company|business|corporate)\s*name|'
                  r'business\s*legal\s*name|corporation\s*name|legal\s*name\s*[:_]'),
 ('dba',          r'doing\s*business\s*as|\bd\.?b\.?a\.?\s*(?:name)?\s*[:_]|operating name'),
 ('tax_id',       r'(?:federal|fed)\s*(?:tax\s*)?i\.?d\.?\b|employer\s*identification|'
                  r'tax\s*id\s*(?:/|\bein\b|number|#)'),
 ('fico',         r'\bfico\b|credit\s*score'),
 ('ssn',          r'\bssn\s*[:#_]|\bs\.?s\.?\s*[:#]|\b\d{3}-\d{2}-\d{4}\b|social\s*security\s*number\s*[:?_]'),
 ('ownership',    r'ownership\s*%|%\s*of\s*ownership|\bof\s*ownership\b|of the business do'),
 ('dob',          r'\bdob\b|date\s*of\s*birth\s*[:_?]|date\s*of\s*birth\s+\d'),
 ('start_date',   r'business\s*start\s*date|date\s*business\s*started|years\s*in\s*business|'
                  r'business\s*started|in\s*business\s*since|business\s*inception|'
                  r'become\s+owner of the business'),
 ('app_title',    r'funding\s*application|credit\s*application|merchant\s*application|loan\s*application|'
                  r'application\s*form|pre-?qual\w+\s*form|business\s*application'),
 ('requested',    r'amount\s*requested|requested\s*(?:advance\s*|funding\s*|loan\s*)?amount|request\s*amount|'
                  r'financing\s*amount|loan\s*amount|amount\s*of\s*money\s*requested'),
 ('authorization',r"by\s*signing\s*below|investigative or consumer report|applicant\s*'?s?\s*signature|"
                  r"applicant (?:hereby )?authoriz"),
 ('owner_block',  r'owner\(?s?\)?\s*/?\s*(?:principal|officer)\s*information|merchant\s*/\s*owner|1st\s*owner|'
                  r'principal\s*information|owner\s*information|owner\s*/\s*decision\s*maker'),
 ('state_inc',    r'state\s*of\s*incorporation|use\s*of\s*proceeds'),
 ('entity_type',  r'type\s*of\s*entit|legal\s*entity|sole\s*propriet\w*[^\n]{0,80}(?:partnership|corporation|\bllc\b)'),
 ('merchant_type',r'merchant\s*type|type\s*of\s*business|industry\s*type|restaurant[^\n]{0,40}(?:wholesale|supermarket|retail)'),
 ('gross_sales',  r'gross\s*annual\s*sales|annual\s*gross|gross\s*monthly\s*sales|'
                  r'average\s*(?:gross\s*)?monthly\s*(?:sales|deposits)|gross\D{0,30}sales last year'),
 ('agent',        r'name of submitting agent|agent notes'),
 ('processing',   r'processing\s*company|number\s*of\s*terminals|landlord or mortgage'),
 ('checkbox_row', r'circle (?:one|all that apply)|check (?:one|all that apply)|'
                  r'\(select (?:one|all that apply)\)|select all that apply'),
 ('products',     r'products?\s*(?:sold|/?\s*services|and services)|services\s*offered|product\s*or\s*service'),
]
_APP_SIGNALS_C = [(n, re.compile(p, re.I)) for n, p in _APP_SIGNALS]

# a bank statement's own identity vocabulary — two distinct hits is already
# more than any of the 101 corpus applications carries
_BANK_ID = re.compile(
    r'(?i)beginning balance|ending balance|previous balance|balance forward|statement period|'
    r'statement of account|account summary|deposits and other credits|withdrawals and other debits|'
    r'total deposits|total withdrawals|account number|member fdic|equal housing lender|'
    r'daily ledger balance|available balance')

_APP_FILENAME = re.compile(
    r'(?i)(?:^|[^a-z])(app|appl|apps|appp|application|funding|lending|loan|form|script|'
    r'prequal|pre-qual|submission|signed)(?:[^a-z]|$)')
_STMT_FILENAME = re.compile(r'(?i)statement|stmt|bank|chase|wells|boa|truist|pnc|checking|acct|account')

def app_signals(t):
    """Which application-form signals this text carries. Measured over the
    corpus statements: 279/298 score 0, 19 score 1, none score 2 or more."""
    return [n for n, p in _APP_SIGNALS_C if p.search(t)]

def looks_like_statement(t):
    """Positive bank-statement identity — the safety net that makes the phantom
    month structurally impossible. 298/298 corpus statements pass, 0/101
    applications pass. A file that fails this can NEVER become a month, no
    matter what every content signal says."""
    dated = sum(1 for ln in t.split('\n') if _itemizer_date_match(ln))
    return (dated >= 5 or control_total(t) is not None
            or bool(read_summary_box(t)) or len(_BANK_ID.findall(t)) >= 2)

def _app_filename(fname):
    """Last-resort tiebreaker, legitimate ONLY after looks_like_statement() has
    already returned False — at that point the file is excluded from the months
    either way and the filename only decides how it is LABELED, so it can never
    demote a statement or delete a month. 82/101 corpus applications match,
    0/298 statements. This is the only thing that recovers Allen K. Ryan's
    'Application.Larry USA (1).pdf' — a flattened AcroForm whose 712 characters
    are values with no labels at all ("MOS CHICKEN AND RIBS, LLC / ...
    920551955 / ... 08/2009 / 150000")."""
    f = str(fname or '')
    return bool(_APP_FILENAME.search(f)) and not _STMT_FILENAME.search(f)

def is_application(t):
    s = t.lower()
    if 'exact legal business name' in s or 'corporation name:' in s:
        return True
    if 'gotham' in s and ('% of ownership' in s or 'loan amount you' in s):
        return True
    strong = sum(k in s for k in ('applicant first name', 'business start date', 'gross annual sales',
                                 '% of ownership', 'federal id:'))
    if strong >= 2 and 'statement' not in s[:200]:
        return True
    # ---- v3.7.0 structural scoring: label-value application forms WITH OR
    # WITHOUT colons. The PMF form prints "Legal Company Name   A & RJ
    # Oilfield Services LLC" (no colon anywhere) — every older trigger
    # missed it and the app became a phantom "MTD ••? Generic" statement
    # month. >=4 distinct application signals + almost no dated transaction
    # rows + no printed statement box/total = an application. ----
    sig_groups = (
        ('legal company name', 'legal business name'),
        ('doing business as',), ('corporation name',),
        (r'\btax id\b', r'\bein\b', 'federal id'),
        (r'\bfico\b',), (r'\bssn\b', 'social security'),
        ('% of ownership', 'ownership %'),
        ('date of birth',), ('business start date',), ('years in business',),
        ('funding application', 'application form'),
        ('financing amount', 'loan amount'),
        (r'\bsignature\b', r'\bsigned\b'),
    )
    def _hit(k):
        return bool(re.search(k, s)) if k.startswith('\\b') or '\\b' in k else k in s
    n_sig = sum(1 for grp in sig_groups if any(_hit(k) for k in grp))
    if n_sig >= 4:
        dated = sum(1 for ln in t.split('\n') if _itemizer_date_match(ln))
        if dated < 5 and control_total(t) is None and not read_summary_box(t):
            return True
    # ---- v3.7.1 second scorer: the rules above understand ONE form family, so
    # 15 of the corpus's 101 applications scored 0-3 and became phantom "?"
    # months (BURBANK, artius, cornerstone, ytl, thomas cameron, J2NY, the
    # Bridge forms...). app_signals() is a wider vocabulary measured to score 0
    # on 279 of the 298 corpus statements and never above 1 — the threshold of 4
    # sits in a 3-point empty gap. looks_like_statement() is the hard veto. ----
    if len(app_signals(t)) >= 4 and not looks_like_statement(t):
        return True
    return False

# v3.4.0: 'revenued' added — a real revenue-based-financing funder that showed up
# in Paulie's live Beararms run as "not on our funder list".
# v3.7.0: 'mca servicing' + 'diversified lend/capital' added — both fund into
# the A&RJ Oilfield Wells Fargo account (Oct: "MCA Servicing ...
# Fun101825860062" +$143,906; recurring "Diversified Lend ACH Paymen"
# credits) and neither was recognized, so the deposits looked like revenue
# with no stacking flag at all.
# v3.9.1: an ACH company name is 16 characters at most, so a bank prints
# "EXPANSION CAPITA" and "FORWARD FINANCIN" - the cut forms count too. 'mcaf'
# added (Southern Rock: $47,500 in on 11/05, $1,748.75 a week out from 11/12).
# v3.9.0: 'fintap' added - a weekly pull on the Whitehall Hotel statements that
# was on every page and never named.
# fix1b: NO bare 'diversified' — the word alone is an ordinary business name
# ("DIVERSIFIED INSURANCE GROUP PREMIUM", "Diversified Energy Company" are
# not funders); the funder always prints a qualifier ("Diversified Lend ACH",
# "Diversified Lending", "Diversified Capital"). Bare 'torro'/'avion' stay —
# those ARE real funder names — and the originator/own-name guards in the
# analyze() tagger handle merchants whose own name collides (deal7: DoorDash
# payouts to EL TORRO 1 LLC carried 'torro' only in the DES:/INDN: payload).
FUNDERS = (r'(?i)\b(ondeck|on deck capital|forward financing?|fundbox|kabbage|square capital|mulligan funding|'
           r'credibly|kalamata|libertas|fora financial|kapitus|rapid finance|everest business|ebf holdings|'
           r'cfg merchant|fundworks|vader|byzfunder|idea financial|parkview advance|slate advance|'
           r'headway capital|bluevine|torro|reliant funding|revenued|newco capital|lendini|samson|velocity capital|'
           r'highland ?hill ?(?:cap(?:ital)?)?|avion funding|avion|fox funding|funding metrics|expansion capital?|headwaycapital|mcaf|'
           r'mca servicing|diversified\s+lend\w*|diversified\s+capi(?:t|ta|tal)?|fintap)\b')

# ---- funder hygiene (v2.5.0): the AI's freeform "advance companies seen" list was
# passed straight to the Alerts panel, so credit-card payments ("Capital One
# Crcardpmt") showed as MCA lenders and one funder spelled two ways ("Mulligan
# Funding" / "Mulligan Funding Payments") listed twice. Every name now gets:
#   1. matched against the known-funder list -> canonical name (dedupes variants)
#   2. checked against a card/processor/payroll blocklist -> dropped entirely
#   3. anything left -> a separate "possible" bucket the UI shows as unconfirmed
_FUNDER_BLOCK = re.compile(
    r'(?i)\b(capital ?one|cap ?one|crcardpmt|credit ?crd|card ?(pmt|payment|pymt|member)|'
    r'amex|american express|chase card|citi ?card|discover|barclay|synchrony|'
    r'intuit|quickbooks|paypal|stripe|shopify|toast|clover|venmo|zelle|cash ?app|'
    r'gusto|adp|paychex|payroll|irs|us ?treasury|tax ?pmt|utility|verizon|at&t|comcast|'
    r'insurance|geico|progressive|state farm|loan ?servicing|mortgage|navient|sba ?loan|'
    r'mobile ?pmt|autopay|online ?pmt)\b')

def _canon_funder(name):
    """Known funder -> its canonical list name; card/processor noise -> None;
    unknown -> the cleaned name itself (caller shows it as unconfirmed)."""
    s = str(name or '').strip().lower()
    if not s:
        return None, False
    m = re.search(FUNDERS, s)
    if m:
        c = m.group(1).lower()
        return ('mulligan funding' if c.startswith('mulligan') else
                'highland hill capital' if c.startswith('highland') else
                'avion funding' if c.startswith('avion') else
                'on deck capital' if c == 'ondeck' else
                'headway capital' if c == 'headwaycapital' else
                'expansion capital' if c.startswith('expansion') else
                'forward financing' if c.startswith('forward') else
                # v3.7.0: "Diversified Lend" / "Diversified Lending" /
                # "Diversified Capital" are ONE funder (fix1b: bare
                # "Diversified" no longer matches — see FUNDERS)
                'diversified lending' if c.startswith('diversified') else c), True
    if _FUNDER_BLOCK.search(s):
        return None, False
    return re.sub(r'\s+', ' ', s)[:40], False

def _clean_funders(names):
    """-> (confirmed_known_funders, possible_unconfirmed_names) — both deduped."""
    confirmed, possible = set(), set()
    for n in names:
        c, known = _canon_funder(n)
        if not c:
            continue
        (confirmed if known else possible).add(c)
    possible -= confirmed
    return sorted(confirmed), sorted(possible)

# ---- learned-rule + own-name helpers (v3.4.0) ----
def _lr_norm(s):
    """Rule matching is substring-on-normalized: lowercase, collapse spaces."""
    return re.sub(r'\s+', ' ', str(s or '').lower()).strip()

_OWN_STOP = {'inc', 'llc', 'corp', 'dba', 'the'}   # entity suffixes carry no identity

def _sig_words(s):
    """Significant words of a business/sender name: lowercase, punctuation
    stripped, entity suffixes (INC/LLC/CORP/DBA/THE) dropped."""
    return [w for w in re.sub(r'[^a-z0-9 ]', ' ', str(s or '').lower()).split()
            if w not in _OWN_STOP and len(w) >= 2]

def _is_own_name(sender, business):
    """True when a wire's sender IS the merchant itself (Beararms bug: the
    business's own deposits — 'Beararms Protect', 'BEARARMS PROTECTIVE, INC.' —
    were listed as third-party incoming wires). Match: >=2 shared significant
    words, or one normalized name contains the other (min 5 chars, so a short
    fragment can't false-match)."""
    sw, bw = _sig_words(sender), _sig_words(business)
    sn, bn = ' '.join(sw), ' '.join(bw)
    if not sn or not bn:
        return False
    if len(set(sw) & set(bw)) >= 2:
        return True
    return min(len(sn), len(bn)) >= 5 and (sn in bn or bn in sn)

# fix1a: ACH descriptions carry the ORIGINATOR first, then labeled payload
# tails (DES:<company entry description> ID:<ref> INDN:<receiver name>
# CO ID:<...>). The payload names the MERCHANT, not the counterparty —
# deal7's "DoorDash, Inc. DES:El torro 1 ... INDN:EL TORRO 1 LLC" carried the
# funder token 'torro' only inside the payload, so matching the whole line
# tagged every DoorDash payout as a 'torro' funder deposit. Funder matching
# must judge the originator alone.
_ACH_PAYLOAD = re.compile(r'(?i)\b(?:des|indn|id|co\s*id|orig\s*id)\s*:')

def _originator(desc):
    """Everything before the first DES:/INDN:/ID: payload tail."""
    return _ACH_PAYLOAD.split(str(desc or ''), 1)[0]

# ---- transfer-account detection (v2.5.0): the old patterns only knew two styles
# ('IB TR FROM ACCT *1234', 'transfer from chk .1234'); LSR's BofA statements say
# 'TRANSFER FROM PROMONTORY ICS ACCOUNT XXXX3699' and 'ONLINE BANKING TRANSFER
# FROM 3755' and neither fired, so the missing-account alert never asked for them.
_XFER_PATTERNS = (
    r'IB TR (?:FROM|TO) ACCT \* ?(\d+)',
    # v3.7.9: "Deposit Xfer From *********1320" / "Withdrawal Xfer To
    # **********6431" (NWFCU family — links the deal's own sub-accounts)
    r'(?i)\bxfer\s+(?:from|to)\s+[xX*]+(\d{3,4})\b',
    r'(?i)\btransfer\s+(?:from|to)\s+[xX*]+(\d{3,4})\b',
    r'(?i)transfer (?:from|to) (?:chk|sav|sv|acct|mma|mmk|mm|cd)\s*\.*\s*(\d{3,4})\b',
    r'(?i)transfer (?:from|to)\b[^\n]{0,60}?account\s*[#:]?\s*[xX*]*(\d{3,4})\b',
    r'(?i)online (?:banking )?transfer (?:from|to)\s+[xX*]*(\d{3,4})\b',
    r'(?i)transfer (?:from|to)\b[^\n]{0,60}?[xX*]{2,}(\d{3,4})\b',
)

def _transfer_accounts(text):
    """Last-4s of OTHER accounts referenced by transfer lines in this statement."""
    found = set()
    for pat in _XFER_PATTERNS:
        for a in re.findall(pat, text):
            d = re.sub(r'\D', '', a)[-4:]
            if len(d) >= 3:
                found.add(d)
    return found

_FUNDING_NAME = re.compile(r'(?i)\b(funding|capital|advance|financ|lending)\b')

def _wires_detail(text):
    """Itemize large incoming wires + funder-style ACH credits from the DEPOSITS
    side only: [{date, name, amount, kind, funder}]. Wires always included;
    ordinary ACH credits (card settlements, receivables) only when the sender
    reads like an advance company — a credit from a known funder usually means a
    NEW advance was just funded into the account (stacking signal)."""
    blocks = re.findall(r'\*start\*deposits and additions(.*?)\*end\*deposits and additions',
                        text, re.S)
    body = "\n".join(blocks) if blocks else "\n".join(credit_lines(text))
    has_bal = has_balance_column(body)
    out = []
    for ln in body.split('\n'):
        if not DATE_LINE.match(ln) or SUMMARY_RE.match(ln):
            continue
        amt = _amount_from(ln, has_bal)
        if not amt or amt < 1000:
            continue
        date = ln.strip().split()[0]
        name = kind = None
        m = re.search(r'(?i)fedwire credit.*?b/o:\s*([A-Za-z0-9 .,&\-]{3,45})', ln)
        if m:
            name, kind = m.group(1).strip(), 'wire'
        elif re.search(r'(?i)\bwire type:\s*(?:wire|book) in\b|\bbook transfer credit\b|\bwire in\b', ln):
            m2 = re.search(r'(?i)(?:bnf=|b/o:|orig:)\s*([A-Za-z0-9 .,&\-]{3,45})', ln)
            name, kind = (m2.group(1).strip() if m2 else 'wire transfer'), 'wire'
        else:
            m = re.search(r'(?i)orig co name:\s*([A-Za-z0-9 .,&\-]{3,40}?)(?:\s{2,}|orig id|$)', ln)
            if m:
                nm = m.group(1).strip()
                canon0, known0 = _canon_funder(nm)
                if known0 or _FUNDING_NAME.search(nm):
                    name, kind = nm, 'funding'
        if not name:
            continue
        name = re.sub(r'\s+[A-Z][A-Za-z]+\s+[A-Z]{2}$', '', name).strip()   # strip trailing "City ST"
        canon, known = _canon_funder(name)
        out.append(dict(date=date, name=name[:45], amount=round(amt, 2), kind=kind,
                        funder=(canon if known else None)))
    return out[:12]

def detect_advances(text):
    """Confirm an MCA by RECURRING equal debits (the strong signal), not just a name."""
    named = {m.group(1).lower() for m in re.finditer(FUNDERS, text)}
    amounts = defaultdict(int)
    has_bal = has_balance_column(text)
    for ln in text.split('\n'):
        if not DATE_LINE.match(ln):
            continue
        if not re.search(r'(?i)(ach|debit|payment|withdrawal)', ln):
            continue
        v = _amount_from(ln, has_bal)
        if v and v > 0:
            amounts[round(v, 2)] += 1
    recurring = sorted([(a, c) for a, c in amounts.items() if c >= 3 and a >= 100],
                       key=lambda x: -x[1])[:5]
    return dict(named=sorted(named),
                recurring_debits=[{'amount': a, 'occurrences': c} for a, c in recurring],
                confirmed=bool(named and recurring))

# ==================== recurring transactions (v3.5.0) ====================
# Paulie's spec (2026-08-14): a by-month table of ALL recurring transactions the
# rep marks — "Instead of assuming". The engine copies what's printed and groups
# it; the rep decides which pulls are advances. Nothing here gates or accuses.
_RECUR_STOP = {
    'ach', 'debit', 'debits', 'withdrawal', 'withdrawals', 'electronic', 'web',
    'ppd', 'ccd', 'tel', 'pos', 'pmt', 'pymt', 'payment', 'payments', 'purchase',
    'recurring', 'preauthorized', 'preauth', 'online', 'banking', 'autopay',
    'ref', 'reference', 'trace', 'des', 'orig', 'type', 'co', 'id', 'epay',
}

# v3.7.0: a bare check row carries no counterparty — grouping "checks" as a
# recurring payee was noise; they surface as a single count note instead
# v3.7.0: a "check" row is never a recurring counterparty. Both orders exist in
# the wild — "Check 1187" (M&T/Truist) and "4824 Check" (Wells Fargo prints the
# check number FIRST), plus teller variants ("Cashed Check", "Deposited OR
# Cashed Check"). All of them collapse to the same meaningless key after digit
# stripping, which is exactly how v3.6 invented a phantom "Check · $3,800.53 ·
# daily" counterparty out of 164 unrelated checks (A&RJ, 2026-08-14).
_CHECK_ONLY = re.compile(
    r'(?i)^\s*[#*]?\s*\d*\s*\*?\s*'
    r'(?:deposited(?:\s+or)?\s+|cashed\s+|substitute\s+)*'
    r'(?:check|chk|cheque)'
    r'(?:\s*(?:number|no\.?|#))?\s*\*?\s*\d*\s*(?:paid)?\s*$')

# fix6: bill-pay memo/generic words — the vendor part of a melio/bill.com/
# ramp key must never include them (they're the free-text memo, different on
# every pull)
_MEMO_STOP = ('payment', 'payments', 'request', 'via', 'email', 'customer',
              'inv', 'invoice')

def _recurring_key(desc):
    """Normalized counterparty key for grouping recurring debits: lowercase,
    money/dates/digit-run ref ids stripped, TYPE:/CO:/ID: continuation tails
    dropped, spaces collapsed, leading up-to-4 meaningful tokens kept."""
    s = str(desc or '').lower()
    s = re.split(r'\b(?:type|co|id)\s*:', s, 1)[0]          # continuation-line tails
    s = AMT.sub(' ', s)                                     # money tokens
    s = re.sub(r'\b\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\b', ' ', s)   # dates
    s = re.sub(r'\S*\d{4,}\S*', ' ', s)                     # long digit runs
    s = re.sub(r'[^a-z0-9& ]', ' ', s)
    toks = [w for w in s.split()
            if len(w) >= 2 and not any(ch.isdigit() for ch in w)
            and w not in _RECUR_STOP]
    # v3.7.0 bill-pay split: Melio/Bill.com/Ramp pulls all share the
    # processor's prefix, so every vendor paid through them was collapsing
    # into ONE "melio" group — the key must carry the VENDOR tokens that
    # follow the processor name so different vendors split.
    # fix6: the vendor part is capped at TWO significant tokens and stops at
    # memo/generic words — WF wraps Melio's free-text memo into the
    # description and it varies every pull ('Diversified Lendingpayment
    # Request Via Email' / 'Lendingoxy Payments' / 'Lendingcustomer
    # Payments'), so one vendor was splitting into three keys per quarter
    # and the funder dedupe never saw one exposure. Memo words glued onto a
    # vendor token by the layout ('lendingpayment') are cut at the boundary.
    for i, w in enumerate(toks):
        if w in ('melio', 'billpay', 'ramp') or (w == 'bill' and i + 1 < len(toks)
                                                 and toks[i + 1] == 'com'):
            vend = []
            for x in toks[i + 1:]:
                if x == 'com':
                    continue
                if x in _MEMO_STOP:
                    break                        # the memo starts here
                for mw_ in _MEMO_STOP:
                    j = x.find(mw_)
                    if j > 0:
                        x = x[:j]                # glued memo ('lendingpayment')
                        break
                if x:
                    vend.append(x)
                if len(vend) >= 2:
                    break
            return ' '.join([w] + vend) if vend else w
    return ' '.join(toks[:4])

def _recurring_display(desc):
    """Best display form of a counterparty line: the printed text with money,
    dates, ref ids and continuation tails removed (original casing kept)."""
    s = str(desc or '')
    s = re.split(r'(?i)\b(?:type|co|id)\s*:', s, 1)[0]
    s = AMT.sub(' ', s)
    s = re.sub(r'\b\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\b', ' ', s)
    s = re.sub(r'\S*\d{4,}\S*', ' ', s)
    s = re.sub(r'\s*\d{1,3}$', '', s)               # trailing short ref digits, spaced or glued ("Capital21")
    s = re.sub(r'^[^A-Za-z]+', '', s)               # leading punctuation ("< Business to ...")
    s = re.sub(r'\s+', ' ', s).strip(' -*.')
    return s[:60]

# fix8: statement-layout words. A recurring "counterparty" whose key/display
# is mostly these is header pollution swept off a table/summary line, not a
# payee — the live WF deal grew "Check Check Deposits/ Withdrawals/ Ending
# da..." and "Check Units Excess Service charge per Total" groups this way.
_LAYOUT_WORDS = frozenset((
    'deposits', 'withdrawals', 'ending', 'beginning', 'daily', 'balance',
    'balances', 'page', 'units', 'excess', 'service', 'charge', 'charges',
    'check', 'checks', 'date', 'description', 'amount', 'total', 'per',
    'statement', 'period', 'order', 'number', 'summary'))

def _layout_junk(key, disp):
    """True when the group's identity is dominated (>60%) by statement-layout
    words — 'balance staffing' (a real vendor, 50%) survives, 'check check
    deposits withdrawals' (100%) dies."""
    toks = re.findall(r'[a-z]+', str(key or '').lower()) or \
        re.findall(r'[a-z]+', str(disp or '').lower())
    if not toks:
        return False
    return sum(1 for w in toks if w in _LAYOUT_WORDS) / len(toks) > 0.6

def _recurring_frequency(month_counts, n_months_seen):
    """'daily' when some month shows >=12 pulls, 'weekly' >=3, 'biweekly' ==2,
    'monthly' ==1 across >=2 months, else 'irregular'."""
    mx = max(month_counts) if month_counts else 0
    if mx >= 12:
        return 'daily'
    if mx >= 3:
        return 'weekly'
    if mx == 2:
        return 'biweekly'
    if mx == 1 and n_months_seen >= 2:
        return 'monthly'
    return 'irregular'

def _recurring_funder(name, key, learned_rules=None):
    """Known funder -> canonical name; else a learned funder_confirm match;
    else None (the rep marks it in the UI)."""
    canon, known = _canon_funder(name)
    if known:
        return canon
    # v3.7.0: the display name is the bank's TRUNCATED print ("Melio Diversifie
    # Diversifie" — WF cuts the line), but the grouping KEY was built from the
    # full wrapped description and still holds the funder words ("… diversified
    # lendingoxy…"). Try the key before giving up, else Diversified-via-Melio
    # shows untagged while Diversified-direct shows as a funder — one MCA
    # looking like two (Paulie, 2026-08-14).
    canon, known = _canon_funder(key)
    if known:
        return canon
    for k in ((learned_rules or {}).get('funder_confirm') or []):
        kk = _lr_norm(k)
        if kk and (kk in _lr_norm(name) or kk in _lr_norm(key)):
            return kk
    return None

def _usual(pulls):
    """-> (the amount most of these pulls share or None, 'weekly'|'daily'|None).
    pulls: [(period_key, printed date, amount)]. The cadence is read from the
    gaps between the same-amount pulls, never from how many a month holds."""
    amts = Counter(round(a, 2) for _pk, _d, a in pulls)
    if not amts:
        return None, None
    amt, n = amts.most_common(1)[0]
    if n < 2 or n < 0.5 * len(pulls):
        return None, None
    days = set()
    for pk, d, a in pulls:
        m = re.match(r'\s*(\d{1,2})[/-](\d{1,2})', str(d or ''))
        if round(a, 2) != amt or not m or not pk:
            continue
        mo, dy, yr = int(m.group(1)), int(m.group(2)), int(pk) // 100
        yr += 1 if (int(pk) % 100 == 12 and mo == 1) else -1 if (int(pk) % 100 == 1 and mo == 12) else 0
        try:
            days.add(_dt.date(yr, mo, dy))
        except ValueError:
            pass
    days = sorted(days)
    gaps = sorted((b - a).days for a, b in zip(days, days[1:]))
    if len(gaps) < 2:
        return amt, None
    mid = gaps[len(gaps) // 2]
    return amt, ('daily' if mid <= 3 else 'weekly' if 6 <= mid <= 8 else None)

def recurring_groups(file_tables, months_by_file, learned_rules=None,
                     summary_rows=None):
    """Group recurring DEBITS across a deal's transaction tables, by month.

    file_tables    [(filename, transactions)] — rows from any source (the
                   deterministic itemizer or a cached reader itemization);
                   amounts SIGNED, only negatives (debits) are grouped.
    months_by_file {filename: period_key} — which month each file covers.
    learned_rules  db.get_rules_keys() shape; funder_confirm tags unknown names.
    summary_rows   [(filename, {'payee','amount','occurrences'})] — fallback
                   month-summary pulls for files with no table (source
                   'summary'); merged into a matching table group when the
                   normalized key collides, else emitted as their own group.

    Returns a list of group dicts:
      {key, name, funder, avg_amount, occurrences, frequency,
       months: {str(period_key): {count, total}}, first_seen, last_seen,
       active, source}
    sorted funder-tagged groups first then by total pulled desc, capped at 40.
    Only groups with >=2 total occurrences OR a funder tag are kept.

    v3.7.0 (Paulie's "instead of assuming" spec, hardened):
      * bare check rows ("Check 1187") never form a group — the payee is
        unknowable from the register, so a fat "check" group was noise; a
        {key:'__checks__', count, note} meta entry is appended instead
      * groups that resolve to the SAME canonical funder merge into one
        (a funder pulling as "Diversified Capital ACH" AND through Melio
        was listing twice and double-counting the exposure conversation)
      * avg_amount only when the amounts are actually similar (max/min <= 3
        or stdev/mean <= 0.5) — an "average" over a $50 fee and a $48,000
        wire is a lie; the UI shows "varies" on None
    Never raises."""
    try:
        months_by_file = months_by_file or {}
        pks = [pk for pk in months_by_file.values() if pk]
        latest = max(pks) if pks else None
        groups = {}
        checks_n = 0
        # oldest month first so first_seen/last_seen read chronologically
        ordered = sorted(list(file_tables or []),
                         key=lambda ft: months_by_file.get(ft[0]) or 0)
        for fname, txns in ordered:
            pk = months_by_file.get(fname)
            for t in (txns or []):
                try:
                    amt = float(t.get('amount'))
                except (TypeError, ValueError):
                    continue
                if amt >= 0 or t.get('pending'):
                    continue
                if _CHECK_ONLY.match(str(t.get('description') or '')):
                    checks_n += 1                # rendered as a one-line note
                    continue
                key = _recurring_key(t.get('description'))
                if not key:
                    continue
                g = groups.setdefault(key, dict(
                    key=key, _names={}, _amts=[], occurrences=0, months={},
                    first_seen=None, last_seen=None, source='table'))
                disp = _recurring_display(t.get('description'))
                if disp:
                    g['_names'][disp] = g['_names'].get(disp, 0) + 1
                # fix6: funder evidence from the FULL printed row — the
                # display is truncated at 60 chars ("...Melio Diversifie
                # Diversifie") and the capped key drops the funder words
                # ('melio diversifie diversified'), but the raw row still
                # reads 'Diversified Lendingpayment...'. Originator-only, so
                # a DES:/INDN: payload can't plant a funder name (fix1).
                if not g.get('_hint'):
                    _hc, _hk = _canon_funder(_originator(t.get('description')))
                    if _hk:
                        g['_hint'] = _hc
                g['_amts'].append(abs(amt))
                g.setdefault('_pulls', []).append((pk, t.get('date'), abs(amt)))
                g['occurrences'] += 1
                if pk:
                    e = g['months'].setdefault(str(pk), dict(count=0, total=0.0))
                    e['count'] += 1
                    e['total'] = round(e['total'] + abs(amt), 2)
                date = str(t.get('date') or '').strip()
                if date:
                    if g['first_seen'] is None:
                        g['first_seen'] = date       # dates as printed
                    g['last_seen'] = date
        # ---- summary-source fallback (files with no table at all) ----
        for fname, rw in (summary_rows or []):
            try:
                amt = abs(float(rw.get('amount') or 0))
                occ = int(rw.get('occurrences') or 0)
            except (TypeError, ValueError):
                continue
            if amt <= 0 or occ <= 0:
                continue
            payee = str(rw.get('payee') or '').strip()
            key = _recurring_key(payee) or _lr_norm(payee)
            if not key:
                continue
            pk = months_by_file.get(fname)
            g = groups.setdefault(key, dict(
                key=key, _names={}, _amts=[], occurrences=0, months={},
                first_seen=None, last_seen=None, source='summary'))
            if payee:
                g['_names'].setdefault(payee, 0)
                g['_names'][payee] += 1
            g['_amts'].extend([amt] * occ)
            g['occurrences'] += occ
            if pk:
                e = g['months'].setdefault(str(pk), dict(count=0, total=0.0))
                e['count'] += occ
                e['total'] = round(e['total'] + amt * occ, 2)
        # ---- resolve names/funders, then MERGE same-canonical-funder groups
        # (v3.7.0): two payment paths to one funder are one exposure ----
        kept = []
        for g in groups.values():
            name = (max(g['_names'], key=g['_names'].get) if g['_names'] else g['key'])
            if _layout_junk(g['key'], name):
                continue                         # header pollution, not a payee (fix8)
            funder = _recurring_funder(name, g['key'], learned_rules) or g.get('_hint')
            if g['occurrences'] < 2 and not funder:
                continue
            g['_name'], g['_funder'] = name, funder
            kept.append(g)
        by_funder, merged = {}, []
        for g in kept:
            f = g['_funder']
            h = by_funder.get(f) if f else None
            if h is None:
                g['_paths'] = [g['_name']]
                if f:
                    by_funder[f] = g
                merged.append(g)
                continue
            h['_paths'].append(g['_name'])
            h['_amts'] += g['_amts']
            h.setdefault('_pulls', []).extend(g.get('_pulls') or [])
            h['occurrences'] += g['occurrences']
            for mk_, e in g['months'].items():
                he = h['months'].setdefault(mk_, dict(count=0, total=0.0))
                he['count'] += e['count']
                he['total'] = round(he['total'] + e['total'], 2)
            h['first_seen'] = h['first_seen'] or g['first_seen']
            h['last_seen'] = g['last_seen'] or h['last_seen']
        out = []
        for g in merged:
            counts = [e['count'] for e in g['months'].values()]
            total = round(sum(e['total'] for e in g['months'].values()), 2)
            # v3.7.0 similarity gate: an average only means something when the
            # pulls are actually alike (max/min <= 3 or stdev/mean <= 0.5)
            avg = None
            amts = g['_amts']
            if amts:
                mn, mx = min(amts), max(amts)
                mean = sum(amts) / len(amts)
                sd = (sum((x - mean) ** 2 for x in amts) / len(amts)) ** 0.5
                if mn > 0 and mean > 0 and (mx / mn <= 3 or sd / mean <= 0.5):
                    avg = round(mean, 2)
            # a $25 fee beside a $1,670 pull must not drag the payment down
            usual, cadence = _usual(g.get('_pulls') or [])
            if usual and g['_funder']:
                avg = usual
            row = dict(
                key=g['key'], funder=g['_funder'],
                name=(g['_funder'] if len(g['_paths']) > 1 else g['_name']),
                avg_amount=avg,
                occurrences=g['occurrences'],
                frequency=_recurring_frequency(counts, len(g['months'])),
                usual_amount=usual, cadence=cadence,
                months=g['months'],
                first_seen=g['first_seen'], last_seen=g['last_seen'],
                active=bool(latest and str(latest) in g['months']),
                source=g['source'],
                _total=total)
            if len(g['_paths']) > 1:             # merged: show every payment path
                row['note'] = 'paid via: ' + ' + '.join(g['_paths'])
            out.append(row)
        out.sort(key=lambda x: (x['funder'] is None, -x['_total']))
        for g in out:
            g.pop('_total', None)
        out = out[:40]
        if checks_n:
            out.append(dict(key='__checks__', count=checks_n,
                            note=f'{checks_n} checks this period — see Transactions'))
        return out
    except Exception:
        return []

# ================================ top-level analyze ================================
# --- identity normalization: one account must never split into two columns just
# because two reads label it differently ("citizens" vs "Citizens Bank", or an
# AI read returning "98-6" instead of "9986") ---
_BANK_CANON = [
    ('wells_fargo', ('wells',)), ('chase', ('chase', 'jpmorgan')),
    ('bofa', ('bank of america', 'bofa')), ('amex_online', ('amex', 'american express')),
    ('comerica', ('comerica',)), ('pnc', ('pnc',)), ('bmo', ('bmo',)),
    ('southern', ('southern',)), ('citizens', ('citizens',)), ('truist', ('truist',)),
    ('td', ('td bank',)), ('us_bank', ('us bank', 'u s bank')),
    ('regions', ('regions',)), ('fifth_third', ('fifth third',)),
    ('capital_one', ('capital one',)), ('huntington', ('huntington',)),
    ('keybank', ('keybank', 'key bank')), ('citi', ('citibank', 'citi ')),
]

def _norm_bank(name):
    s = re.sub(r'[^a-z0-9 ]', ' ', str(name or '').lower())
    for canon, kws in _BANK_CANON:
        if any(k in s for k in kws):
            return canon
    s = re.sub(r'\b(bank|banks|banking|na|n a|the|of)\b', ' ', s)
    s = re.sub(r'\s+', ' ', s).strip().replace(' ', '_')
    return s or 'unknown'

def _norm_l4(v):
    d = re.sub(r'\D', '', str(v or ''))
    return d[-4:] if len(d) >= 4 else (d or None)

_RECON_RANK = {'txn_tieout': 0, 'control_total_only': 1, 'no_control_total': 2,
               'mismatch': 3, 'ai_read': 4}

def _merge_same_last4(accounts, unreadable):
    """Merge account columns that share a last-4. Two reads of the SAME account
    (deterministic vs AI, or two AI reads with different bank labels) must land in
    one column. If both claim the same month with materially different totals,
    keep the stronger read and surface the disagreement instead of splitting."""
    by_l4 = defaultdict(list)
    for a in accounts:
        by_l4[a['last4'] or ('nol4:' + a['account_key'])].append(a)
    merged = []
    for l4k, grp in by_l4.items():
        banks = [a['bank'] for a in grp if a['bank'] and a['bank'] != 'unknown']
        # v3.7.2b defect 2 — deterministic: the merged account_key is built out
        # of this label, so a hash-order tie renamed every key in the payload
        bank = _plurality(banks) if banks else grp[0]['bank']
        key = f"{bank}:{l4k}"
        best_by_period, partials = {}, []
        for a in grp:
            for m in a['months']:
                m['bank'], m['account_key'] = bank, key
                if m.get('partial'):
                    partials.append(m)          # MTD exports coexist with full months
                    continue
                # v3.7.x FIX 14a — a month with NO proven period is NOT "the
                # same period" as another period-less month; it is a DIFFERENT
                # DOCUMENT. Keying them all to 0 made all three statements of
                # one account collide and two of them get dropped as
                # conflicting duplicate reads — the single most expensive bug
                # in the app (ALMA ENERGY, ARTECH, Benchmark, cornerstone,
                # built-rite, Acquit all lost 2 of 3 months this way).
                # Safe: best_by_period keys are never sorted or compared, they
                # are only dict keys, and `rows` is rebuilt off the month
                # record's own period_key, not off pk.
                pk = m['period_key'] or ('nokey:' + str(m['file']))
                cur = best_by_period.get(pk)
                if cur is None:
                    best_by_period[pk] = m
                    continue
                keep, drop = ((m, cur) if _RECON_RANK.get(m.get('recon_method'), 9) <
                              _RECON_RANK.get(cur.get('recon_method'), 9) else (cur, m))
                # v3.7.x FIX 14b — a conflict drop is only legitimate when the
                # two records are two reads of the SAME document (deterministic
                # vs AI), or when BOTH carry a proven period_key. Different
                # source file + no proven period is by definition two different
                # months, so keep both rather than deleting real revenue.
                _same_doc = (keep.get('file') == drop.get('file'))
                _both_dated = bool(keep.get('period_key') and drop.get('period_key'))
                if not _same_doc and not _both_dated:
                    best_by_period['nokey:' + str(drop['file'])] = drop
                    best_by_period['nokey:' + str(keep['file'])] = keep
                    continue
                if (keep.get('true') is not None and drop.get('true') is not None
                        and abs(keep['true'] - drop['true']) > max(50.0, abs(keep['true']) * 0.01)):
                    # rep-facing string: an account with no printed number must
                    # read 'unlabeled', never a raw 'nol4:' key or 'None' (v3.4.0)
                    _disp = 'unlabeled' if str(l4k).startswith('nol4:') else l4k
                    unreadable.append(dict(
                        file=drop['file'],
                        reason=(f"two reads of ••{_disp} disagreed for {keep.get('month') or 'this period'} "
                                f"(${keep['true']:,.0f} vs ${drop['true']:,.0f}) — kept the stronger read"),
                        kind='conflict'))
                best_by_period[pk] = keep
        rows = sorted(list(best_by_period.values()) + partials, key=lambda x: x['period_key'] or 0)
        full = [r for r in rows if r['true'] is not None and not r['partial']]
        merged.append(dict(account_key=key, last4=(None if str(l4k).startswith('nol4:') else l4k),
                           bank=bank, months=rows,
                           avg_true=(sum(r['true'] for r in full) / len(full)) if full else None))
    # second pass: a truncated read ('986' off a smudged scan) belongs to its full
    # sibling ('9986') - merge on suffix match, but ONLY when their months don't
    # overlap (overlap = plausibly two real accounts; leave those alone)
    changed = True
    while changed:
        changed = False
        for i in range(len(merged)):
            for j in range(len(merged)):
                if i == j:
                    continue
                a, b = merged[i], merged[j]
                la, lb = str(a['last4'] or ''), str(b['last4'] or '')
                if not la or not lb or la == lb:
                    continue
                if not (lb.endswith(la) or la.endswith(lb)):
                    continue
                if min(len(la), len(lb)) < 3:
                    continue
                if {m['period_key'] for m in a['months']} & {m['period_key'] for m in b['months']}:
                    continue
                keep, absorb = (a, b) if len(la) >= len(lb) else (b, a)
                for m in absorb['months']:
                    m['bank'], m['account_key'] = keep['bank'], keep['account_key']
                keep['months'] = sorted(keep['months'] + absorb['months'],
                                        key=lambda x: x['period_key'] or 0)
                full = [r for r in keep['months'] if r['true'] is not None and not r['partial']]
                keep['avg_true'] = (sum(r['true'] for r in full) / len(full)) if full else None
                merged.remove(absorb)
                changed = True
                break
            if changed:
                break
    return merged

def _ai_month_record(ai, fname, bank, used_ocr, start, end, partial):
    """Shape a Claude-API fallback read like a parser record — honestly labeled."""
    yr, mo = ai.get('period_year'), ai.get('period_month')
    if yr and mo:
        pk, plabel = yr * 100 + mo, _dt.date(yr, mo, 1).strftime('%b %Y')
    else:
        # v3.7.x FIX 17 — 'undated', not '?' (see the parser record below)
        pk, plabel = (end or {}).get('key', 0), (end or {}).get('label', 'undated')
    b = _norm_bank(ai.get('bank') or bank or 'unknown')
    l4 = _norm_l4(ai.get('account_last4'))
    return dict(
        gross=ai.get('gross_deposits'), true=ai.get('true_revenue'),
        transfers=ai.get('internal_transfers_in') or 0.0,
        returned=ai.get('returns_and_reversals') or 0.0,
        interest=ai.get('interest') or 0.0, wires=ai.get('wires_in') or 0.0,
        deposits=ai.get('deposit_count'),
        adb=ai.get('average_daily_balance'),
        ending=ai.get('ending_balance'), beginning=ai.get('beginning_balance'),
        neg_days=ai.get('negative_days'),
        neg_days_known=ai.get('negative_days') is not None,
        nsf=ai.get('nsf_count'),
        recon=False, recon_method='ai_read', recon_sum=None, recon_delta=None,
        recon_note=(
            "automated read — its own math didn't tie and couldn't be repaired; treat these numbers as an estimate and verify against the statement"
            if ai.get('self_audit') == 'failed' else
            "automated read — revenue recomputed from the statement's own components so the math ties; double-check before submitting"
            if ai.get('self_audit') == 'recomputed' else
            "automated read — totals not verified against the bank's printed numbers; double-check before submitting"),
        bank=b, last4=l4, file=fname, ocr=used_ocr, ai=True,
        period_key=pk, month=plabel,
        period_start=(start or {}).get('label'), period_end=plabel,
        # v3.7.x: the reader's own year/month is a read, not a printed field
        period_confidence=('read' if (yr and mo) else (end or {}).get('confidence')),
        period_source=('ai' if (yr and mo) else (end or {}).get('source')),
        period_unknown=not bool(pk),
        partial=bool(ai.get('partial')) or partial,
        account_key=f"{b}:{l4 or 'unknown-' + fname}")

def analyze(file_paths, ai_extract=None, text_cache=None, ai_express=False,
            learned_rules=None):
    """v3.0 — ONE reading pipeline, API-first (Paulie's call, 2026-08-10):

      * every file's text is looked up in the flywheel first (text_cache by
        sha256) — no file is ever extracted/OCR'd twice
      * digital statements run the deterministic parser; where it TIES OUT the
        month is "verified" and the parser record stands (penny-accurate, $0)
      * anything the parser can't verify — and every SCAN, with no local OCR at
        all — goes to the reader (ai_extract), all files IN PARALLEL; reads are
        cached upstream so identical bytes always return identical answers
      * the parser is the VERIFIER, not the gatekeeper: no per-bank templates
        are ever required again; unknown banks work day one as "auto-read"
      * no API available (ai_extract=None): the old fully-deterministic path,
        including OCR, still runs — the app never goes dark

    ai_express is accepted for backward compatibility and ignored (the express
    lane is the default architecture now).

    learned_rules (v3.4.0): dict shaped like db.get_rules_keys() —
    {'funder_confirm': [names], 'funder_block': [names]} — the rep-taught facts
    that must change behavior IMMEDIATELY, with no rebuild. Applied after
    funder cleaning and wire itemization; see the rules block below for the
    exact (deliberately limited) blast radius."""
    app, app_file = {}, None
    ai_reads = []
    stmt_states = []                   # merchant-state votes from statements/AI reads
    stmt_biznames = []                 # display-string name votes (v3.3.0; kept for callers/debug)
    stmt_bizvotes = []                 # the same votes as (legal, dba) pairs (v3.7.0 name pass)
    statements, unreadable, seen_hashes = [], [], {}
    missing, funders_named = set(), set()
    recurring_agg = defaultdict(int)   # amount -> total occurrences across ALL files
    file_records = []                  # one entry per upload; lets the caller persist
    ai_jobs = []                       # reader work, collected then run in parallel
    wires_detail = []                  # itemized wires/funder credits (v3.1.1)
    # v3.7.2 defect 5: files that print MORE THAN ONE statement period, and
    # what we did about it — split into one month each, or named in a gap.
    multi_period_files = []
    unread_periods = []
    # v3.7.2d defect 6: accounts the statement's OWN summary table names but
    # that produced no deposit segment. deal8's ••1818 COMMERCIAL LOAN is the
    # case — see summary_of_accounts().
    listed_no_segment = []

    def _absorb_app(text, fname):
        """v3.7.1: MERGE every application file in the packet instead of keeping
        only the first. Tee's Garage LLC uploads two complementary forms and no
        conventional app — NewClientScriptTransferForm carries the legal name /
        DBA / 'Mar 2019' start / '$20,000-$30,000' request / 'Auto repair shop',
        MissingInformationKPProjectFinancial carries EIN 83-2789748 / FICO 685 /
        DOB / SSN. Taking the first threw half the deal away. A field already
        filled is never overwritten; application_file stays the first file."""
        nonlocal app, app_file
        fields = parse_app(text)
        if not app:
            app, app_file = fields, fname
            return
        for k, v in fields.items():
            if v not in (None, '', 0) and app.get(k) in (None, '', 0):
                app[k] = v

    def _route_non_statement(text, used_ocr, fname, digest, fsize, ocr_flag=None):
        """A file that is NOT statement-shaped can never legitimately become a
        month (v3.7.1). It is an application when it carries any application
        signal or an application-ish filename, otherwise it is honestly parked
        as an unclassified document — never a phantom '?' month."""
        oc = used_ocr if ocr_flag is None else ocr_flag
        if app_signals(text) or _app_filename(fname):
            _absorb_app(text, fname)
            file_records.append(dict(filename=fname, sha256=digest, bytes=fsize,
                                     kind='application', bank=None, ocr=oc, text=text))
            return
        unreadable.append(dict(file=fname,
                               reason='not a bank statement — no month counted; '
                                      'please confirm this document',
                               kind='unclassified_document'))
        file_records.append(dict(filename=fname, sha256=digest, bytes=fsize,
                                 kind='unclassified', bank=None, ocr=oc, text=text))

    def _process_statement_text(text, used_ocr, path, fname, digest, fsize,
                                allow_rescue=True):
        """Deterministic read of a statement's text: detectors + parser. Queues an
        AI rescue when every segment failed verification (and rescue is allowed)."""
        nonlocal statements
        bank = detect_bank(text)
        sv = _state_from_statement(text)
        if sv:
            stmt_states.append(sv)
        b_legal, b_dba = business_from_statement(text)
        if b_legal or b_dba:
            stmt_bizvotes.append((b_legal, b_dba))
            stmt_biznames.append(_biz_display(b_legal, b_dba))
        file_records.append(dict(filename=fname, sha256=digest, bytes=fsize,
                                 kind='statement', bank=bank, ocr=used_ocr, text=text))
        adv = detect_advances(text)
        funders_named.update(adv['named'])
        for rd in adv['recurring_debits']:
            recurring_agg[rd['amount']] += rd['occurrences']
        missing.update(_transfer_accounts(text))
        for w in _wires_detail(text):
            w['file'] = fname
            wires_detail.append(w)
        start, end, partial = period_of(text)
        file_segs = []
        # ---- v3.7.2 defect 5: one upload, several statement periods.
        # deal11's pnc_11.12.01.pdf is three consecutive PNC cycles in one PDF
        # (11/01-11/30/2023, 12/01-12/29/2023, 12/30/2023-01/31/2024). Reading
        # the file whole gave November and NOTHING for the other two — not a
        # month, not a gap, not an undated read — because period_of() only
        # looks at the first page and control_total() takes the first match.
        # Split them when every piece carries its own printed total; otherwise
        # keep the v3.7.1 whole-file read and NAME the periods we did not read.
        _pslices = split_periods(text)
        _seen_periods = statement_periods(text)
        # ---- v3.7.2d defect 5(b): the same upload, on a bank that prints NO
        # period grammar we can read. split_periods() is driven entirely by
        # _PERIOD_MARKS, so on amex_online, southern, wells_fargo and the
        # generic reader statement_periods() came back empty and both branches
        # below were unreachable — a Bayou City rep who scanned April and June
        # into one PDF got "Apr 2026 $380,807.06" and June's $299,728.24 was
        # never mentioned again. split_cycles() reads the statement's own
        # box-per-account-per-cycle arithmetic instead of its wording.
        _cyc = []
        if not _pslices and len(_seen_periods) < 2:
            _cyc, _cyc_safe = split_cycles(text)
            if _cyc and _cyc_safe:
                _pslices, _cyc = _cyc, []
        if _pslices:
            multi_period_files.append(dict(
                file=fname, periods=[l for l, _s in _pslices], split=True,
                note='one upload held %d statement periods - read as %d separate months'
                     % (len(_pslices), len(_pslices))))
        elif _cyc:
            # we can SEE the extra cycles (one summary box each) but cannot cut
            # them apart safely. The whole-file read publishes the first one;
            # the rest leave the building named instead of silently merged.
            multi_period_files.append(dict(
                file=fname, periods=[l or 'undated' for l, _s in _cyc], split=False,
                note='one upload held %d monthly statements and they could not be '
                     'separated safely' % len(_cyc)))
            for _lbl, _s in _cyc[1:]:
                unread_periods.append(dict(file=fname, bank=bank, period_printed=_lbl))
        elif len(_seen_periods) > 1:
            _read_key = (end or {}).get('key')
            _lost = [p['label'] for p in _seen_periods if p['key'] != _read_key]
            multi_period_files.append(dict(
                file=fname, periods=[p['label'] for p in _seen_periods], split=False,
                note='one upload held %d statement periods and they could not be '
                     'separated safely' % len(_seen_periods)))
            for lbl in _lost:
                unread_periods.append(dict(file=fname, bank=bank, period_printed=lbl))
        for _plabel, _ptext in (_pslices or [(None, text)]):
            if _pslices:
                start, end, partial = period_of(_ptext)
            for l4, seg in split_accounts(_ptext):
                r = PARSERS.get(bank, _generic)(seg) or _generic(seg)
                r.update(dict(bank=bank, bank_name=bank_name(text, bank),
                              online_only=online_only_bank(text),
                              last4=l4, file=fname, ocr=used_ocr,
                              period_key=(end or {}).get('key', 0),
                              # v3.7.x FIX 17 — 'undated' instead of '?': the month
                              # label is rep-facing and '?' reads like a rendering
                              # bug. It also says the honest thing — we read the
                              # statement, we could not date it (Edgetek Hockey,
                              # SHRIJI's glyph-broken February) — and the app can
                              # ask for the right month instead of hiding the read.
                              month=(end or {}).get('label', 'undated'),
                              period_start=(start or {}).get('label'),
                              period_end=(end or {}).get('label'),
                              # v3.7.x: how much the month label is worth —
                              # 'labeled' (printed period field), 'weak' (a bare
                              # header date), 'inferred' (the ledger's own rows)
                              period_confidence=(end or {}).get('confidence'),
                              period_source=(end or {}).get('source'),
                              period_unknown=not bool(end),
                              partial=partial,
                              # v3.7.2: which printed period this record came
                              # from when one file held several
                              period_slice=_plabel,
                              account_key=f"{bank}:{l4 or 'unknown-' + fname}"))
                file_segs.append(r)
        # ---- v3.7.2d defect 6: the statement lists an account we produced no
        # segment for. deal8's Community statements print three accounts in
        # "Summary of Accounts" and split_accounts() rightly returns only the
        # two checking accounts — the third is a COMMERCIAL LOAN. Rightly, but
        # silently: "1818" was in no field of the payload at all. Recorded here
        # and named in ignored_accounts below; it never becomes revenue.
        _got_l4 = {s.get('last4') for s in file_segs if s.get('last4')}
        for _li in summary_of_accounts(text):
            if _li['last4'] not in _got_l4:
                listed_no_segment.append(dict(file=fname, bank=bank,
                                              last4=_li['last4'], name=_li['name']))
        # verifier verdict: a file whose every full-month segment failed to verify
        # (mismatch, or no printed total) goes to the reader; anything the parser
        # verified — or partial/MTD info — stands as-is
        #
        # v3.7.2 defect 5: a file we split into several periods is NOT sent to
        # the whole-file reader. The reader answers with ONE month per file, so
        # a rescue would collapse the split we just proved and put us back where
        # deal11 started — two periods gone.
        if (allow_rescue and ai_extract and file_segs and not _pslices
                and all(s['recon_method'] in ('mismatch', 'no_control_total')
                        and not s['partial'] for s in file_segs)):
            ai_jobs.append(dict(kind='rescue', path=path, fname=fname, bank=bank,
                                used_ocr=used_ocr, start=start, end=end,
                                partial=partial, segs=file_segs))
        statements.extend(file_segs)

    for path in file_paths:
        fname = os.path.basename(path)
        try:
            digest = _sha256(path)
            fsize = os.path.getsize(path)
        except Exception:
            digest, fsize = None, None
        if digest and digest in seen_hashes:
            unreadable.append(dict(file=fname, reason=f'duplicate of {seen_hashes[digest]}', kind='duplicate'))
            file_records.append(dict(filename=fname, sha256=digest, bytes=fsize,
                                     kind='duplicate', bank=None, ocr=False, text=None))
            continue
        if digest:
            seen_hashes[digest] = fname
        # ---- text: flywheel cache first (never extract the same bytes twice) ----
        text, used_ocr = None, False
        looked = False                           # already read as a picture this run
        if text_cache and digest:
            try:
                hit = text_cache(digest)
            except Exception:
                hit = None
            if hit and hit[0] and len(str(hit[0]).strip()) >= 200:
                # cached texts may predate the v3.7.9 currency gluing
                text, used_ocr = _glue_currency(str(hit[0])), bool(hit[1])
        if text is None:
            t0 = _pdftotext(path)
            if not _looks_gibberish(t0):
                text, used_ocr = t0, False
        if text is None:
            # ---- SCAN: no usable text layer. API-first: straight to the reader,
            # zero local OCR. Only when no reader is available (or it later
            # fails) does the OCR fallback run. ----
            # v3.7.1 page-1 triage FIRST: a scanned APPLICATION queued as a scan
            # job never reached is_application() at all — the reader answered
            # 'statement' and _fix_ai_period turned it into an 'MTD partial'
            # phantom month (10 of the corpus's 101 applications take this
            # path: ART IN GOLD 'Application!.pdf', Blue West 'APP.pdf',
            # cornerstone 'appp.pdf', Caitlins, BRIAN MASSEY, ...). One page of
            # OCR settles it: applications are 1-3 pages so page 1 always
            # carries the labels, and a statement always carries the bank's
            # identity on page 1 (the 2 gibberish corpus statements score 0
            # signals with 24 dated rows).
            # The triage only runs when there IS a reader to bypass: with no
            # reader the file already gets fully OCR'd and classified below, so
            # a page-1 probe would just be a second OCR pass for nothing.
            probe = _ocr(path, max_pages=1) if ai_extract else ''
            looked = True
            if (probe and len(probe.strip()) >= 50 and not looks_like_statement(probe)
                    and (len(app_signals(probe)) >= 4 or is_application(probe))):
                full, _full_ocr = extract_text(path)
                text = full if (full and len(full.strip()) >= 50) else probe
                used_ocr = True
            elif ai_extract:
                ai_jobs.append(dict(kind='scan', path=path, fname=fname,
                                    digest=digest, fsize=fsize))
                continue
            else:
                text, used_ocr = extract_text(path)
                if not text or len(text.strip()) < 50:
                    unreadable.append(dict(file=fname, reason="couldn't be read — please request a clearer copy", kind='empty'))
                    file_records.append(dict(filename=fname, sha256=digest, bytes=fsize,
                                             kind='unreadable', bank=None, ocr=used_ocr, text=None))
                    continue
        if is_application(text):
            # also covers a stored read: "Read it again" must not hand back the
            # same blank answers
            if not looked:
                text, _seen = app_second_look(path, text)
                used_ocr = _seen or used_ocr
            _absorb_app(text, fname)
            file_records.append(dict(filename=fname, sha256=digest, bytes=fsize,
                                     kind='application', bank=None, ocr=used_ocr, text=text))
            continue
        if not looks_like_statement(text):
            _route_non_statement(text, used_ocr, fname, digest, fsize)
            continue
        _process_statement_text(text, used_ocr, path, fname, digest, fsize)

    # ---- run every reader job IN PARALLEL (each read is cached upstream) ----
    results = []
    if ai_jobs and ai_extract:
        from concurrent.futures import ThreadPoolExecutor
        workers = max(1, min(int(os.environ.get('AI_WORKERS', '4')), len(ai_jobs)))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            results = list(ex.map(lambda j: ai_extract(j['path']), ai_jobs))
    def _fix_ai_period(rec, fname):
        """A reader month must never show '?' (v3.3.0): fall back to the file's
        own text for a period; a portal/MTD export with no findable period is
        honestly labeled 'MTD' and partial."""
        if rec.get('period_key'):
            return rec
        txt = next((fr.get('text') for fr in file_records
                    if fr.get('filename') == fname and fr.get('text')), None)
        s2, e2, p2 = period_of(txt) if txt else (None, None, False)
        if e2:
            rec['period_key'], rec['month'] = e2['key'], e2['label']
            rec['period_end'] = e2['label']
            rec['period_confidence'] = e2.get('confidence')
            rec['period_source'] = e2.get('source')
            rec['period_unknown'] = False
            if s2:
                rec['period_start'] = s2['label']
            rec['partial'] = bool(rec.get('partial') or p2)
        else:
            rec['month'] = rec['period_end'] = 'MTD'
            rec['partial'] = True
        return rec

    for j, ai in zip(ai_jobs, results):
        fname = j['fname']
        ok = bool(ai) and ai.get('document_kind', 'statement') == 'statement'
        if ok:
            if str(ai.get('state') or '').upper() in _STATE_CODES:
                stmt_states.append(str(ai['state']).upper())
            bn = str(ai.get('business_name') or '').strip()
            if bn:
                bn = bn.title() if bn == bn.upper() else bn
                stmt_biznames.append(bn)
                stmt_bizvotes.append((bn, ''))   # the reader's name is one more vote
            missing.update(x for x in (ai.get('transfer_counterparty_accounts') or []) if x)
            for rw in ai.get('recurring_withdrawals') or []:
                recurring_agg[rw['amount']] += rw['occurrences']
            funders_named.update(ai.get('advance_funders_seen') or [])
            for w in (ai.get('incoming_wires') or []):
                canon, known = _canon_funder(w.get('name'))
                wires_detail.append(dict(date=w.get('date'), name=str(w.get('name') or '')[:45],
                                         amount=w.get('amount'), kind='wire',
                                         funder=(canon if known else None), file=fname))
        if j['kind'] == 'scan':
            rec0 = _ai_month_record(ai, fname, None, False, None, None, False) if ok else None
            if (ok and not rec0.get('period_key')
                    and rec0.get('beginning') is None and rec0.get('ending') is None):
                # v3.7.1 secondary guard: a "statement" with no period AND no
                # beginning/ending balance is not a statement the reader
                # actually read — that is the exact shape a scanned application
                # comes back in. Re-classify off the document's own text before
                # letting it become an MTD month.
                probe2 = _ocr(j['path'], max_pages=1)
                if probe2 and len(probe2.strip()) >= 50 and not looks_like_statement(probe2):
                    ok = False
            if ok:
                rec = _fix_ai_period(rec0, fname)
                statements.append(rec)
                ai_reads.append(dict(file=fname, reason='scanned copy — read automatically'))
                file_records.append(dict(filename=fname, sha256=j['digest'], bytes=j['fsize'],
                                         kind='statement_ai', bank=rec['bank'], ocr=False, text=None))
            else:
                # reader declined (scanned application?) or failed -> OCR fallback
                text2, ocr2 = extract_text(j['path'])
                if text2 and len(text2.strip()) >= 50 and is_application(text2):
                    _absorb_app(text2, fname)
                    file_records.append(dict(filename=fname, sha256=j['digest'], bytes=j['fsize'],
                                             kind='application', bank=None, ocr=ocr2, text=text2))
                elif (text2 and len(text2.strip()) >= 50
                      and not looks_like_statement(text2)):
                    _route_non_statement(text2, ocr2, fname, j['digest'], j['fsize'])
                elif text2 and len(text2.strip()) >= 50:
                    _process_statement_text(text2, ocr2, j['path'], fname,
                                            j['digest'], j['fsize'], allow_rescue=False)
                else:
                    unreadable.append(dict(file=fname, reason="couldn't be read — please request a clearer copy", kind='empty'))
                    file_records.append(dict(filename=fname, sha256=j['digest'], bytes=j['fsize'],
                                             kind='unreadable', bank=None, ocr=True, text=None))
        else:   # rescue of a file the verifier rejected
            if ok:
                # v3.7.0 guardrail: when the file's own printed summary box
                # disagrees with the AI gross by >5%, the deterministic box
                # month wins — the box is the bank's own figure, the read is
                # an estimate (never let an estimate overwrite a print)
                _txt = next((fr.get('text') for fr in file_records
                             if fr.get('filename') == fname and fr.get('text')), None)
                _bxs = read_summary_box(_txt) if _txt else []
                _bdep = _bxs[0]['deposits_total'] if len(_bxs) == 1 else None
                _aig = ai.get('gross_deposits')
                if (_bdep and _aig is not None
                        and abs(_aig - _bdep) > 0.05 * abs(_bdep)):
                    for s in j['segs']:
                        s['recon_note'] = ('kept the statement\'s own printed summary total — '
                                           'an automated re-read disagreed with it and was discarded')
                else:
                    segs = j['segs']
                    statements = [s for s in statements if not any(s is x for x in segs)]
                    statements.append(_fix_ai_period(
                        _ai_month_record(ai, fname, j['bank'], j['used_ocr'],
                                         j['start'], j['end'], j['partial']), fname))
                    ai_reads.append(dict(file=fname, reason="totals didn't verify — read automatically"))
            # reader failed -> the parser's flagged read stands (honestly labeled)

    # soft dedupe: same account + period + gross
    uniq, soft = [], set()
    for s in statements:
        k = (s['account_key'], s['period_key'], round(s['gross'] or -1, 2))
        if k in soft and s['gross'] is not None:
            unreadable.append(dict(file=s['file'], reason='duplicate statement (same account/period/total)',
                                   kind='duplicate'))
            continue
        soft.add(k)
        uniq.append(s)
    statements = uniq

    # group by account
    groups = defaultdict(list)
    for s in statements:
        groups[s['account_key']].append(s)
    accounts = []
    for key, rows in groups.items():
        rows.sort(key=lambda x: x['period_key'] or 0)
        full = [r for r in rows if r['true'] is not None and not r['partial']]
        accounts.append(dict(account_key=key, last4=rows[0]['last4'], bank=rows[0]['bank'],
                             months=rows,
                             avg_true=(sum(r['true'] for r in full) / len(full)) if full else None))
    # one account, one column - regardless of how each month's read labeled it
    accounts = _merge_same_last4(accounts, unreadable)

    # ---- ledger enrichment (v3.3.0, widened v3.5.0 — Paulie 2026-08-14: "The
    # Average Daily Balances still don't populate reliably"): for EVERY month
    # whose file text exists, itemize the rows and reconstruct the daily curve.
    # When >=30% of rows carry printed balances, the curve is a carbon copy of
    # the bank's own figures — no proof gate needed. Cumulative curves (few or
    # no printed balances) keep the v3.3.0 bar: a proven itemization whose
    # balances or end-to-end chain back the walk. A printed figure is never
    # overwritten, and failure of any file never breaks the analyze. ----
    _text_by_file = {}
    for fr in file_records:
        if fr.get('text') and fr.get('kind') == 'statement':
            _text_by_file[fr['filename']] = fr['text']
    _item_cache = {}
    # v3.7.9 — a MULTI-CYCLE file (one upload holding several monthly
    # statements, split by split_periods at parse time) must be re-cut the
    # same way here: enrichment used to slice the WHOLE file by account, so
    # every month of a 6-month Kollas upload got the same 6-month segment —
    # one ADB, repeated across all six months. The slice cache mirrors the
    # parse-time cut and each month keys on (file, last4, period).
    _slice_cache = {}
    def _file_slice(fname, pk):
        """The period slice of `fname` matching period key `pk` (the whole
        text for single-cycle files)."""
        text = _text_by_file.get(fname)
        if not text:
            return None
        if fname not in _slice_cache:
            keyed = []
            try:
                for _lbl, _seg in split_periods(text) or []:
                    _p = period_of(_seg)[1]
                    keyed.append(((_p or {}).get('key'), _seg))
            except Exception:
                keyed = []
            _slice_cache[fname] = keyed
        for _k, _seg in _slice_cache[fname]:
            if _k == pk:
                return _seg
        return text
    def _get_item(m):
        """Itemize the month's own account section, cached per
        (file, last4, period). Shared by ledger enrichment AND the
        funder-deposit tagger (v3.7.0) so no file is ever itemized twice per
        analyze. Returns the itemizer dict or None."""
        text = _file_slice(m['file'], m.get('period_key'))
        if not text:
            return None
        ck = (m['file'], m.get('last4'), m.get('period_key'))
        if ck in _item_cache:
            return _item_cache[ck]
        segs = split_accounts(text)
        seg = next((s for l4, s in segs if l4 == m.get('last4')),
                   text if len(segs) == 1 else None)
        it = itemize_transactions(seg, expected_gross=m.get('gross')) if seg else None
        _item_cache[ck] = it
        return it
    # ---- v3.9.0: an activity export often prints a product code ("COM CHCK
    # 0009") and no account number, so it landed in a column of its own beside
    # the statements it continues. Balances settle it: when an export opens at
    # the exact cent another account closed on, in the same or the next month,
    # it IS that account. Zero balances prove nothing and are ignored.
    def _edges(m):
        """(opening, closing) balance of one month's ledger, or None each."""
        o, c = m.get('beginning'), m.get('ending')
        if o is None or c is None:
            rows = [t for t in ((_get_item(m) or {}).get('transactions') or [])
                    if t.get('balance') is not None and not t.get('pending')]
            if rows:
                if o is None:
                    o = round(rows[0]['balance'] - rows[0]['amount'], 2)
                if c is None:
                    c = rows[-1]['balance']
        return o, c

    def _next_or_same(a, b):
        if not a or not b:
            return False
        n = a + 1 if a % 100 < 12 else a + 89
        return b in (a, n)

    def _link_exports(accts):
        try:
            loose = [a for a in accts if not a['last4'] and a['months']
                     and all(m.get('partial') for m in a['months'])]
            if not loose or len(accts) < 2:
                return accts
            edge = {id(m): _edges(m) for a in accts for m in a['months']}
            moved = True
            while moved:
                moved = False
                for a in list(loose):
                    first = min(a['months'], key=lambda m: m.get('period_key') or 0)
                    o = edge[id(first)][0]
                    if not o:
                        continue
                    hits = [(h, m) for h in accts if h is not a for m in h['months']
                            if edge[id(m)][1] is not None and abs(edge[id(m)][1] - o) < 0.005
                            and _next_or_same(m.get('period_key'), first.get('period_key'))]
                    if len({id(h) for h, _ in hits}) != 1:
                        continue                      # nothing, or two candidates
                    host, prev = hits[0]
                    if prev.get('period_key') == first.get('period_key') and prev.get('partial'):
                        first['continues_file'] = prev['file']
                    for m in a['months']:
                        m['bank'], m['account_key'] = host['bank'], host['account_key']
                        m['linked_by'] = 'balance'
                    host['months'] = sorted(host['months'] + a['months'],
                                            key=lambda x: x['period_key'] or 0)
                    # list.remove() compares by value; drop by identity instead
                    accts = [x for x in accts if x is not a]
                    loose = [x for x in loose if x is not a]
                    moved = True
                    break
            return accts
        except Exception:
            return accts
    accounts = _link_exports(accounts)
    # a part month never joins the average, but what has come in so far is worth
    # showing. Only when the rows walk the bank's own printed balances.
    for a in accounts:
        for m in a['months']:
            if m.get('partial'):
                try:
                    it = _get_item(m) or {}
                    if it.get('proven') or (it.get('chain') or {}).get('status') == 'verified':
                        m['so_far'] = (it.get('summary') or {}).get('credit_total')
                except Exception:
                    pass

    def _get_seg(m):
        """The month's own account slice of its file text (whole file when the
        file holds a single account)."""
        text = _file_slice(m['file'], m.get('period_key'))
        if not text:
            return None
        segs = split_accounts(text)
        return next((s for l4, s in segs if l4 == m.get('last4')),
                    text if len(segs) == 1 else None)
    for a in accounts:
        for m in a['months']:
            try:
                # v3.7.4: provenance for figures that were already there — a
                # month whose ADB came off the statement's own printed average
                # is marked so the UI can say where every number came from
                if (m.get('adb') is not None and not m.get('adb_source')
                        and m.get('recon_method') != 'ai_read'):
                    m['adb_source'] = 'printed'
                if m.get('adb') is not None and m.get('neg_days_known'):
                    continue
                # v3.7.4: the bank's own printed daily-balance table comes
                # FIRST — it is the bank's curve verbatim, anchored to the
                # printed ending balance, and it costs no reconstruction.
                if m.get('adb') is None:
                    seg = _get_seg(m)
                    ts = daily_table_stats(seg, ending=m.get('ending'),
                                           period_key=m.get('period_key'),
                                           partial=bool(m.get('partial')),
                                           beginning=m.get('beginning')) if seg else None
                    if ts and ts.get('adb') is not None:
                        m['adb'], m['adb_source'] = ts['adb'], 'daily_table'
                        if not m.get('neg_days_known'):
                            m['neg_days'], m['neg_days_known'] = ts['neg_days'], True
                            m['neg_days_source'] = 'daily_table'
                if m.get('adb') is not None and m.get('neg_days_known'):
                    continue
                it = _get_item(m)
                if not it or not it.get('transactions'):
                    continue
                _rows = it['transactions']
                bal_frac = sum(1 for t in _rows if t.get('balance') is not None) / len(_rows)
                if bal_frac < 0.30:
                    # cumulative curve: keep the v3.3.0 requirement — proven
                    # itemization, backed by balances or a verified chain
                    if not it.get('proven'):
                        continue
                    has_bals = any(t['balance'] is not None for t in _rows)
                    if not has_bals and it['chain']['status'] != 'verified':
                        continue
                pd_ = None
                pk = m.get('period_key') or 0
                if not m.get('partial') and pk and 1 <= pk % 100 <= 12:
                    import calendar as _cal
                    pd_ = _cal.monthrange(pk // 100, pk % 100)[1]
                stats = compute_ledger_stats(it['transactions'], beginning=m.get('beginning'),
                                             ending=m.get('ending'), period_days=pd_)
                if not stats:
                    continue
                if m.get('adb') is None and stats['adb'] is not None:
                    m['adb'], m['adb_source'] = stats['adb'], 'computed'
                if not m.get('neg_days_known'):
                    m['neg_days'], m['neg_days_known'] = stats['neg_days'], True
                    m['neg_days_source'] = 'computed'
            except Exception:
                continue

    # ---- gross (bank-printed) figures: v2.6.0 shows reps the statement's OWN
    # monthly totals (Paulie's call 2026-08-10 — "monthly deposits" is the number
    # the industry talks in; netting detail lives in the Inspector and alerts).
    #
    # v3.7.0 REVENUE INTEGRITY (Paulie, 2026-08-15: "it does not have to be
    # picture perfect ... it's okay to honestly report that you couldn't read
    # the PDF, as long as it's accurate most of the time"). The old fallback
    # order here was gross -> recon_sum -> true, i.e. a statement that prints NO
    # control total still produced a headline out of our own unvalidated
    # credit-section sum. Three field cases, all from the 138-deal holdout:
    #   * Intuitive Enterprises LLC — 4 files, every one 'no_control_total',
    #     published $2,843,020/mo against ~$124.8K real (22.8x). The itemizer on
    #     BS1_bFile1.pdf ran sign_mode='unproven' and counted all 388 rows,
    #     debits included (credit_total 1,394,333.98 / debit_total 0.00).
    #   * Wright Recycling — same shape, 10.6x.
    #   * KNR ELECTRICAL SERVICES INC — $69,409/mo off a ONE-row read ($1,050).
    # All three shipped `months_in_average == 0` beside a published average,
    # because the COUNT came from the true basis and the NUMBER from the gross
    # basis. From here a month needs ranked evidence to publish, and
    # months_in_average counts the months that actually back the headline.
    # ----
    # Evidence tiers, strongest first. recon_sum and true NEVER back a headline
    # on their own — that fallback is exactly what published Intuitive's 22.8x.
    GROSS_TIERS = ('printed_tieout', 'printed_box_confirmed', 'printed',
                   'box_reconciled', 'proven_itemization')
    # MCA underwriting quotes 3-4 months; older months ship as revenue_history[]
    REVENUE_WINDOW_MONTHS = 4

    def _seg_for(m):
        """The month's own account section of its file (same split the ledger
        enrichment uses), or None when the text isn't available."""
        text = _text_by_file.get(m['file'])
        if not text:
            return None
        segs = split_accounts(text)
        return next((s for l4, s in segs if l4 == m.get('last4')),
                    text if len(segs) == 1 else None)

    _bcg_cache = {}

    def _box_confirms_gross(m):
        """True when the month's printed control total is corroborated by a
        summary box that ties its OWN balance identity (beginning + credits -
        debits = ending, validate_box -> identity 'ok').

        WHY this is not circular: control_total() reads deposits_total straight
        off a single box, so 'gross == box.deposits_total' proves nothing by
        itself — the IDENTITY check is the independent evidence. It is what
        separates "our itemization failed" from "the printed total is wrong":
        on Thomason Construction/12-2024 615.pdf the chosen box (a dormant
        share, 0 Credit(s) $0.00) never ties its identity, while the operating
        share's 53 Credit(s) $122,572.50 box does.

        Derived here from read_summary_box() rather than set in finalize()
        (which is where the spec wants m['box_confirms_gross'] to live) because
        the box reader is owned by another change in flight — when that lands
        and finalize() sets the flag, this reads it instead of recomputing."""
        if m.get('box_confirms_gross') is not None:
            return bool(m['box_confirms_gross'])
        g = m.get('gross')
        if g is None:
            return False
        ck = (m['file'], m.get('last4'))
        if ck in _bcg_cache:
            return _bcg_cache[ck]
        ok = False
        try:
            seg = _seg_for(m)
            for b in (read_summary_box(seg) if seg else []):
                if not box_trusted(b):
                    continue
                # v3.7.6: a multi-bucket month's gross equals the box's COMBO
                # credit total, not its "Deposits" bucket — accept either as
                # the identity-backed corroboration (McBrady class)
                for dep in (b.get('deposits_total'), box_credit_total(b)):
                    if dep is not None and abs(g - dep) <= max(2.0, 0.005 * abs(dep)):
                        ok = True
                        break
                if ok:
                    break
        except Exception:
            ok = False
        _bcg_cache[ck] = ok
        return ok

    def _gval(m):
        """Return (value, tier) for a month's GROSS figure — or (None, None)
        when nothing backs it, which is an honest gap, not a zero."""
        if m.get('gross') is not None:
            rm = m.get('recon_method')
            if rm == 'txn_tieout':
                return m['gross'], 'printed_tieout'
            if rm == 'mismatch':
                # the printed total IS the identity-validated box: our
                # itemization failed, the bank's number did not
                if _box_confirms_gross(m):
                    return m['gross'], 'printed_box_confirmed'
                return None, None            # contradicted -> not publishable
            # v3.7.6 (self-audit finding 1): a control-total-only month whose
            # summary box independently ties its identity AND matches the
            # figure is genuinely corroborated; one that rests on a lone
            # printed line is not — the UI shows the two differently now
            # ("verified" vs "the bank's printed total"), so the tier must
            # tell them apart.
            if rm == 'control_total_only' and _box_confirms_gross(m):
                return m['gross'], 'printed_box_confirmed'
            return m['gross'], 'printed'     # control_total_only / ai_read
        # no printed total: only a box-reconciled or sign-proven itemization
        # may speak. m-level flags win if a future parser sets them; otherwise
        # ask the (cached) itemizer directly.
        it = _get_item(m) or {}
        box_rec = m.get('box_reconciled', it.get('box_reconciled'))
        proven = m.get('proven', it.get('proven'))
        smode = m.get('sign_mode', it.get('sign_mode'))
        # the ITEMIZER's own signed credit total is the figure its proof
        # covers. m['recon_sum'] is the parser's credit-SECTION scan, and an
        # unsigned two-column layout (Maine, M&T) has no credit section at all
        # — that scan reads both columns, which is the mis-read this whole
        # patch exists to stop. Fall back to recon_sum only when the itemizer
        # hands back no summary.
        val = ((it.get('summary') or {}).get('credit_total')
               if it.get('summary') else None)
        if val is None and m.get('credit_section_found') is not False:
            # ctl2-fix3: recon_sum is only a candidate when a real credit
            # SECTION backed it. Where credit_lines fell back to the whole
            # document the figure is credits + debits (Quality Collison
            # 10.pdf: $114,219.59 + $118,947.46 = $233,167.05) and must never
            # become a revenue headline by any route.
            val = m.get('recon_sum')
        if val is None:
            return None, None
        if box_rec:
            return val, 'box_reconciled'
        if proven and smode in ('columns', 'printed'):
            return val, 'proven_itemization'
        return None, None

    # ---- per-month verdict. Every non-partial, period-keyed month either gets
    # a tier (publishable) or lands in revenue_gaps with a reason a rep can act
    # on. The tier is stamped onto the month so the Inspector/UI can show it.
    _GAP_REASON = {
        'contradicted': 'printed total contradicted by our own read',
        'unbacked': 'no printed total and itemization unproven',
    }
    revenue_gaps = []
    # v3.7.2 defect 5 — a printed period we SAW and could not read leaves the
    # building named. Silence is what cost deal11 two of its three PNC months.
    for up in unread_periods:
        # v3.7.2d: a cycle found by split_cycles() has no PRINTED period label
        # to quote back — the bank never printed one this reader can key, which
        # is why the file needed the box arithmetic in the first place. Say the
        # plain thing instead of quoting a blank.
        _pp = up.get('period_printed')
        revenue_gaps.append(dict(
            period=None, account='unlabeled', bank=up.get('bank'), file=up['file'],
            reason=(('this file also prints the statement period %s and we could not '
                     'read it separately - it is not in the monthly average' % _pp)
                    if _pp else
                    ('this file holds more than one monthly statement and we could '
                     'only read the first one - the rest are not in the monthly '
                     'average')),
            needs=('rep uploads that period on its own' if _pp
                   else 'rep uploads each month as its own file')))
    # v3.7.x FIX 17 — a month we could not DATE used to be skipped here
    # entirely: no tier, no gap entry, no mention anywhere. Edgetek Hockey read
    # $98k/$135k/$202k off its own statements and the deal published NO
    # revenue; SHRIJI LLC dropped a $280k February and still reported
    # 'reconciled'. An undated month can't join a per-period average (there is
    # no period to add it to), but it MUST leave the building with its number
    # attached so the app can say "we read $X for a statement we couldn't
    # date" and the rep can supply the month.
    undated_months = []
    for a in accounts:
        for m in a['months']:
            m['gross_tier'], m['gross_published'] = None, None
            if m['partial']:
                continue
            if not m['period_key']:
                v, tier = _gval(m)
                if v is None:
                    continue
                m['gross_tier'], m['gross_published'] = tier, v
                m['period_unknown'] = True
                undated_months.append(dict(
                    account=(a['last4'] or 'unlabeled'), bank=a['bank'],
                    file=m['file'], gross=round(v, 2), tier=tier))
                revenue_gaps.append(dict(
                    period=None, account=(a['last4'] or 'unlabeled'),
                    bank=a['bank'], file=m['file'],
                    reason=("read $%s but the statement prints no period we could "
                            "read - it is not in the monthly average" % f"{v:,.0f}"),
                    needs='rep confirms the month'))
                continue
            v, tier = _gval(m)
            if v is None:
                revenue_gaps.append(dict(
                    period=m['period_key'], account=(m.get('last4') or 'unlabeled'),
                    bank=m.get('bank'), file=m['file'],
                    reason=_GAP_REASON['contradicted' if m.get('gross') is not None
                                       else 'unbacked'],
                    needs='rep review'))
                continue
            m['gross_tier'], m['gross_published'] = tier, v

    # ---- FIX 3: multi-account transparency. The SUM across accounts is often
    # right (Mankamana 4 accounts, ratio 1.04) and often not (Bradford And
    # Mccord 2.64x, ABFF 2.33x) — and nothing in the payload told the rep
    # which. Two structural rules now decide whether summing is even legal:
    #   (a) sweep/transfer accounts never enter the headline. Keane Studios LLC
    #       ships 13 files that produce 26 records because every file carries a
    #       second account (••7821) whose entire "revenue" is a $5,000/mo
    #       transfer from ••3175 — summing double-counts the same dollars.
    #   (b) accounts whose statements print DIFFERENT businesses are not one
    #       business; we publish per-account figures and no headline.
    _stmt_name_by_file = {}
    for fr in file_records:
        if fr.get('kind') != 'statement' or not fr.get('text'):
            continue
        try:
            _bl, _bd = business_from_statement(fr['text'])
            _stmt_name_by_file[fr['filename']] = _biz_display(_bl, _bd) or None
        except Exception:
            _stmt_name_by_file[fr['filename']] = None

    def _nm_key(s):
        """Normalized name for the agreement test: entity suffixes and
        punctuation dropped, so 'Quick Pick Transportation Inc.' and 'Quick
        Pick Transportation LLC' are the SAME business (they are)."""
        s = re.sub(r'(?i)\b(the|llc|l\.?l\.?c|inc|incorporated|corp|corporation|'
                   r'co|company|ltd|limited|lp|llp|pllc|pc|dba)\b', ' ', str(s or '').lower())
        s = re.sub(r'[^a-z0-9 ]+', ' ', s)
        return ' '.join(s.split())

    for a in accounts:
        names = [n for n in (_stmt_name_by_file.get(m['file']) for m in a['months']) if n]
        # v3.7.2b defect 2 — deterministic tie-break (see _plurality): this vote
        # decides account_conflict, and account_conflict decides whether the
        # deal has a headline at all
        a['name_on_statement'] = _plurality(names, _name_rank)
        # sweep/savings: NO full month carries a dollar of real revenue, and
        # every printed credit dollar is accounted for as something that is not
        # revenue — an internal transfer from a sibling account, a returned
        # item, or interest.
        #
        # v3.7.2 defect 2. The v3.7.1 rule demanded transfers > 0 in EVERY
        # month, which deal1's Wells Fargo ••1292 fails on one month out of
        # four: March/May/June are pure sweeps ($49,000 / $137,000 / $71,400
        # in from ••0149) but April's only credit is a $1.19 INTEREST posting.
        # One dollar and nineteen cents of interest kept a $0-revenue account
        # in the headline and published $263,988.67/mo against the operating
        # account's own $199,637.24 — 32% overstated on a live deal, while the
        # payload simultaneously warned "the average may double-count" and
        # BUILD-v3.7.1.md §2.8 promised sweeps were kept out. Interest and
        # returned items are no more revenue than a transfer is, so the test is
        # now "true revenue is zero and >=99% of the printed credits are
        # non-revenue", which is what the promise actually says.
        #
        # A genuine second operating account is untouched: it has true > 0 in
        # at least one month (deal1's ••0149 has $150k-$225k every month), so
        # it can never satisfy the first clause. The >=99% clause is the second
        # fence: it needs the itemizer to have ACCOUNTED for the credits, so an
        # account whose zero `true` comes from a failed read stays 'operating'.
        _full = [m for m in a['months']
                 if not m['partial'] and m['period_key'] and m['gross_published'] is not None]
        _nonrev = lambda m: ((m.get('transfers') or 0) + (m.get('returned') or 0)
                             + (m.get('interest') or 0))
        _allx = bool(_full) and any(m['gross_published'] > 0 for m in _full) and all(
            m.get('true') is not None and m['true'] == 0
            and _nonrev(m) >= 0.99 * m['gross_published'] for m in _full)
        _mostx = bool(_full) and all((m.get('true') or 0) == 0 for m in _full) and (
            sum(m.get('transfers') or 0 for m in _full)
            >= 0.95 * sum(m['gross_published'] for m in _full))
        a['role'] = 'sweep' if _allx else ('sweep_suspect' if _mostx else 'operating')

    sweep_keys = {a['account_key'] for a in accounts if a['role'] == 'sweep'}
    if len(accounts) - len(sweep_keys) < 1:      # never suppress the only account
        sweep_keys = set()
        for a in accounts:
            if a['role'] == 'sweep':
                a['role'] = 'sweep_suspect'
    head_accounts = [a for a in accounts if a['account_key'] not in sweep_keys]
    def _same_biz(x, y):
        """Two printed names are the SAME business unless they really differ.
        Deliberately forgiving, because a false conflict costs a rep a whole
        deal. Measured on the 118-deal holdout, the three cases this has to
        forgive are all read damage or DBA detail, not different companies:
          * 'Bradford And Mccord Underground LLC' vs a truncated
            'Bradford And Mccord Underg' (prefix)
          * 'Knr Electrical Services Inc' vs 'Enr Electrical Services Inc'
            (one OCR'd character)
          * 'Mankamana Holding LLC DBA Kwik-O-Liquor' vs '... DBA Kwik-O-Foods'
            (one parent, two DBAs)
        What it still calls a conflict is the real thing: The Avalon Group LLC
        vs Bmc Investments LLC, EC Marketing Group vs Premier Island Brokerage,
        Supreme Marketing Group LLC vs the personal name Maria E Macias.

        v3.7.0: the truncation tolerance is TOKEN-level, not whole-string. A
        bank clips the name field at a fixed column, and the clip does not have
        to land at the end of the printed name — 'Bradford And Mccord Underg'
        happens to be a whole-string prefix of '...Underground LLC', but the
        same statement carrying a trailing DBA or a suffix after the clipped
        word is not, and the plain token-subset test then reads 'underg' as a
        DIFFERENT WORD, fires account_conflict and costs the deal its headline.
        So: every token of the shorter name must be matched by a token of the
        longer, where a token matches if it is equal OR a prefix of the other.
        4 characters is the floor for the prefix arm — below that ('co', 'mar',
        'ins') a shared opening is a coincidence, not a truncation, and
        'Maria E Macias' would start eating 'Marketing'."""
        import difflib               # local: the module header is shared code
        if x == y or x.startswith(y) or y.startswith(x):
            return True

        def _tok(p, q):
            if p == q:
                return True
            s, l = (p, q) if len(p) <= len(q) else (q, p)
            return len(s) >= 4 and l.startswith(s)

        xt, yt = x.split(), y.split()
        if xt and yt and (all(any(_tok(p, q) for q in yt) for p in xt)
                          or all(any(_tok(p, q) for q in xt) for p in yt)):
            return True
        return difflib.SequenceMatcher(None, x, y).ratio() >= 0.85

    def _account_has_evidence(a):
        """v3.7.2 defect 3 — is this actually an ACCOUNT, or a page the reader
        mis-shaped into one?

        El Torro 1 LLC's packet carries a scanned cash-flow page. It carried no
        printed account number, no printed control total and no ledger the
        itemizer could read, and it still became an 'account' — whose printed
        name read 'Jan Feb Mar Apr May Jun Jul' (the chart's month axis). Two
        disagreeing names then fired account_conflict, the headline went to
        None, and the rep was told 'not enough verified months' on a deal whose
        four Bank of America statements each tie 'Total deposits and other
        credits' to the penny at about $160,020/mo.

        An account that carries a printed last-4, or any month with a number
        behind it, is real and still votes. One with none of the three has
        nothing to disagree WITH, and may not cost a rep the deal."""
        if a.get('last4'):
            return True
        return any(m.get('gross_published') is not None or m.get('gross') is not None
                   or m.get('recon_sum') for m in a['months'])

    _evidenced = [a for a in head_accounts if _account_has_evidence(a)]
    ignored_accounts = [dict(account='unlabeled', bank=a['bank'],
                             files=sorted({m['file'] for m in a['months'] if m.get('file')}),
                             reason='no account number, no printed total and no readable '
                                    'ledger - not counted as an account')
                        for a in head_accounts if a not in _evidenced]
    # v3.7.2d defect 6 — an account the statement itself LISTS but that never
    # produced a deposit segment. deal8's Community Bank pages open with a
    # "Summary of Accounts" table naming ••4673, ••6602 and ••1818 COMMERCIAL
    # LOAN ($27,604.51 at 7.900000%, paid down $1,375.00 a month by transfer);
    # only the first two are deposit accounts, so only the first two carry
    # revenue — but "1818" used to appear in NO field of the payload, and a rep
    # could not tell from the report that the file even mentioned a third
    # account. Named here, never counted: this list is read-only transparency.
    _real_l4 = {a.get('last4') for a in accounts if a.get('last4')}
    _named_l4 = set()
    for _li in listed_no_segment:
        if _li['last4'] in _real_l4 or _li['last4'] in _named_l4:
            continue
        _named_l4.add(_li['last4'])
        _why = ('the statement lists it as "%s" - a loan or credit account, '
                'not a deposit account, so no revenue is counted for it'
                if _LOANISH.search(_li['name'] or '') else
                'the statement lists it as "%s" but prints no deposits for it '
                'here, so no revenue is counted for it')
        ignored_accounts.append(dict(
            account=_li['last4'], bank=_li['bank'],
            files=sorted({x['file'] for x in listed_no_segment
                          if x['last4'] == _li['last4'] and x.get('file')}),
            listed_name=_li['name'],
            reason=_why % _li['name']))
    # v3.7.2b defect 3(b) — a name that does not clear the plausibility bar may
    # not out-vote one that does. The ORTIZ STFG CORP packet showed why: the
    # OCR'd USPS barcode above ••0652's address block ("Weve becsdadacU
    # Devedandalalsl") disagreed with ••8974's printed 'ORTIZ STFG CORP', so
    # account_conflict fired, in_headline went False on every month and the
    # deal published no revenue at all — because of a line of bar glyphs.
    # _ocr_noise_name() now stops that string at the reader, but the same shape
    # can arrive from an AI read, which never passes through _bad_name(). So
    # the conflict test itself only counts CREDIBLE names: if one account has a
    # credible name and the other does not, the credible one is the deal's
    # name; if neither is credible there is nothing to disagree about. Two
    # credible names that really differ still conflict, which is the case this
    # rule exists for (The Avalon Group LLC vs Bmc Investments LLC).
    _credible = {a['account_key']: (a.get('name_on_statement') or '')
                 for a in _evidenced
                 if a.get('name_on_statement') and not _bad_name(a['name_on_statement'])}
    _nk = {k: _nm_key(v) for k, v in _credible.items()}
    _names = [v for v in _nk.values() if v]
    account_conflict = any(not _same_biz(x, y)
                           for i, x in enumerate(_names) for y in _names[i + 1:])
    # rep-facing, additive: the account names we refused to let vote, and why
    name_reads_ignored = [dict(account=(a['last4'] or 'unlabeled'), bank=a['bank'],
                               name=a.get('name_on_statement'),
                               reason='the printed name did not read as a company name '
                                      '- it is not counted as a disagreement')
                          for a in _evidenced
                          if a.get('name_on_statement') and a['account_key'] not in _credible]

    # ---- FIX 4: recency window, applied PER ACCOUNT so a short-history
    # account is never padded by a sibling's older months. Keane Studios (13
    # months) went 1.34x -> 0.96x of truth and ABFF International Trading (6
    # months) 2.33x -> 1.02x on the holdout; the 100-deal main corpus has no
    # deal with >4 months, so this is a no-op there.
    revenue_history = []
    for a in accounts:
        pub = sorted([m for m in a['months']
                      if not m['partial'] and m['period_key'] and m['gross_published'] is not None],
                     key=lambda m: -m['period_key'])
        keep = {id(m) for m in pub[:REVENUE_WINDOW_MONTHS]}
        for m in pub:
            m['in_headline'] = (id(m) in keep and a['account_key'] not in sweep_keys
                                and not account_conflict)
            if id(m) not in keep:
                revenue_history.append(dict(
                    account=(a['last4'] or 'unlabeled'), bank=a['bank'],
                    period=m['period_key'], gross=round(m['gross_published'], 2),
                    tier=m['gross_tier'],
                    reason='outside the %d-month window' % REVENUE_WINDOW_MONTHS))
        gv = [m['gross_published'] for m in pub[:REVENUE_WINDOW_MONTHS]]
        a['avg_gross'] = (sum(gv) / len(gv)) if gv else None
        a['months_backed'] = len(gv)

    # ---- aggregate PER PERIOD (v1 averaged account-months -> 20%+ error) ----
    # v3.7.0 guardrail: a month with NO period (period_key 0/None — an
    # unknown-period read) may never stack into the averages as a phantom
    # month; it stays visible on the account but out of every per-period sum.
    # v3.7.0 revenue integrity: BOTH bases are now the same set of months — the
    # ones that carry evidence, survive the sweep rule and sit inside the
    # window. An untiered month's `true` is no more trustworthy than its gross.
    per_period, accts_in = defaultdict(float), defaultdict(set)
    per_period_gross = defaultdict(float)
    tier_by_period = {}
    for a in head_accounts:
        for m in a['months']:
            if not m.get('in_headline'):
                continue
            per_period_gross[m['period_key']] += m['gross_published']
            accts_in[m['period_key']].add(a['account_key'])
            # a period is only as strong as its weakest contributing month
            _prev = tier_by_period.get(m['period_key'])
            if _prev is None or GROSS_TIERS.index(m['gross_tier']) > GROSS_TIERS.index(_prev):
                tier_by_period[m['period_key']] = m['gross_tier']
            if m['true'] is not None:
                per_period[m['period_key']] += m['true']
    n_accounts = len(head_accounts)
    full_periods = [k for k in per_period if len(accts_in[k]) == n_accounts]
    basis = sorted(per_period.keys())          # headline uses EVERY period we have
    avg_true = (sum(per_period[k] for k in basis) / len(basis)) if basis else None
    gbasis = sorted(per_period_gross.keys())
    # never an average with months_in_average == 0: no backed month, no number
    avg_gross = (sum(per_period_gross[k] for k in gbasis) / len(gbasis)) if gbasis else None
    revenue_evidence = [dict(period=k, total=round(per_period_gross[k], 2),
                             tier=tier_by_period.get(k),
                             accounts=sorted(accts_in[k])) for k in gbasis]
    if account_conflict:
        revenue_gaps.append(dict(
            period=None, account='all', bank=None, file=None,
            reason='the statements print different business names for these accounts '
                   '- they are not one business, so their deposits may not be summed',
            needs='rep picks the entity'))
    total_transfers = round(sum((m.get('transfers') or 0)
                                for a in accounts for m in a['months'] if not m['partial']), 2)
    avg_true_complete = ((sum(per_period[k] for k in full_periods) / len(full_periods))
                         if full_periods else None)
    account_revenue = [dict(
        last4=(a['last4'] or 'unlabeled'), bank=a['bank'],
        account_key=a['account_key'],
        periods=[dict(period=m['period_key'], gross=round(m['gross_published'], 2),
                      tier=m['gross_tier'], in_headline=bool(m.get('in_headline')))
                 for m in sorted(a['months'], key=lambda x: x['period_key'] or 0)
                 if m.get('gross_published') is not None],
        avg_gross=a['avg_gross'], months_backed=a.get('months_backed', 0),
        name_on_statement=a.get('name_on_statement'), role=a['role'],
        in_headline=(a['account_key'] not in sweep_keys and not account_conflict))
        for a in accounts]
    coverage_warnings = []
    # v3.7.2 defect 2: the rep-facing list of accounts we deliberately left OUT
    # of the headline, and why. Additive; nothing existing reads it yet.
    headline_exclusions = []
    if len(accounts) > 1:
        for a in accounts:
            if a['role'] == 'sweep':
                # v3.7.2 defect 2 — say what the statement actually shows. On
                # deal1's ••1292 three months are transfers in from ••0149 and
                # the fourth is $1.19 of interest; "every deposit is a transfer"
                # was not true of that month, and the wording is what a rep
                # reads back to a funder.
                coverage_warnings.append(dict(
                    account=(a['last4'] or 'unlabeled'), bank=a['bank'],
                    missing_periods=[],
                    note='no deposit into this account is revenue - every credit is an '
                         'internal transfer from another account on this deal, interest '
                         'or a returned item - excluded from the average so the same '
                         'dollars are not counted twice'))
                headline_exclusions.append(dict(
                    account=(a['last4'] or 'unlabeled'), bank=a['bank'],
                    role='sweep', reason='no real revenue in any full month'))
                continue
            if a['role'] == 'sweep_suspect':
                coverage_warnings.append(dict(
                    account=(a['last4'] or 'unlabeled'), bank=a['bank'],
                    missing_periods=[],
                    note='nearly every deposit into this account is an internal transfer '
                         'from another account on this deal - the average may double-count'))
    if n_accounts > 1:
        for a in head_accounts:
            have = {m['period_key'] for m in a['months'] if m['true'] is not None}
            gaps = sorted(set(basis) - have)
            if gaps:
                # v3.4.0: an account with no printed last-4 must read 'unlabeled'
                # — the live Beararms run showed "Need May, Jun, Jul for account
                # ••null" because a None last4 went straight into the JSON
                coverage_warnings.append(dict(
                    account=(a['last4'] or 'unlabeled'), bank=a['bank'],
                    missing_periods=[f"{MON[g % 100]} {g // 100}" for g in gaps if 1 <= g % 100 <= 12],
                    note=('statements not provided for these months - revenue understated'
                          if a['last4'] else
                          'statements not provided for these months - revenue understated '
                          '(this statement prints no account number)')))

    # partial (MTD) months are excluded from the health stats too - a mid-cycle export's
    # negative-day/NSF picture is incomplete and was poisoning max_negative_days
    fulls = [m for a in accounts for m in a['months'] if not m['partial']]
    # ADB = the business's TOTAL average balance per period (sum across its accounts),
    # not an average of account-months (which is neither the operating account nor the total)
    adb_by_period = defaultdict(float)
    for m in fulls:
        if m['adb'] is not None:
            adb_by_period[m['period_key']] += m['adb']
    adbs = list(adb_by_period.values())
    negs = [m['neg_days'] for m in fulls if m['neg_days_known']]
    nsfs = [m['nsf'] for m in fulls if m.get('nsf') is not None]
    deps = [m['deposits'] for m in fulls if m['deposits']]
    # v3.7.2b defect 4 — additive and rep-facing: every month whose deposit
    # COUNT is the bank's printed figure because our itemizer could not read
    # every credit row. Publishing the printed count must never quietly cover a
    # short read, so the short read is published beside it.
    deposit_count_sources = [
        dict(file=m.get('file'), period=m.get('period_key'), month=m.get('month'),
             account=(m.get('last4') or 'unlabeled'), bank=m.get('bank'),
             printed=m.get('deposits_printed'), rows_read=m.get('deposits_rows'),
             note="the bank prints %s credit items for this month; the ledger read %s "
                  "- the count is the bank's, the dollars are the bank's printed total"
                  % (m.get('deposits_printed'), m.get('deposits_rows') or 0))
        for a in accounts for m in a['months'] if m.get('deposits_source') == 'printed']
    parsed = [m for a in accounts for m in a['months']]
    # an MTD/activity export legitimately has no control total - it should show as
    # partial info, not flip the whole deal to "unreconciled"
    failed = [m for m in parsed if not m['recon']
              and m.get('recon_method') != 'ai_read'   # AI reads are flagged, not "failed"
              and not (m.get('partial') and m.get('recon_method') == 'no_control_total')]

    # state fallback: the application couldn't yield one, but the statements'
    # mailing addresses (or AI reads) can - majority vote across files
    if app and not app.get('state') and stmt_states:
        # v3.7.2b defect 2 — deterministic tie-break (see _plurality): two
        # statements printing two different states must not make the merchant's
        # state depend on the process's hash seed
        app['state'] = _plurality(stmt_states)
        app['state_source'] = 'statements'
    # ---- the business name, arbitrated across every document (v3.7.0 name
    # pass). This block used to read `if app and not app.get('business') and
    # stmt_biznames:` — and `app` is initialised to `{}` above, so on a
    # STATEMENTS-ONLY upload (no application file at all) the whole fallback was
    # dead: 14 of the 99-deal corpus's deals and every one of the 118 holdout
    # deals returned application.business = None even though the statements
    # print the name in the header (ALBAYATI TRUCKING LLC on 10.pdf L009,
    # BUILT-RITE WINDOW CORP INC on 10.pdf L004 — the old reader already had
    # them and threw them away). It runs unconditionally now. ----
    _app_legal = str((app or {}).get('business_legal') or (app or {}).get('business') or '')
    _app_dba = str((app or {}).get('business_dba') or '')
    _disp, _legal, _dba, _alias = choose_business(_app_legal, _app_dba, stmt_bizvotes)
    if _disp:
        app['business'] = _disp
        app['business_legal'] = _legal
        app['business_dba'] = _dba
        if _alias:
            # the other printed spelling ('HELIO GREEN TECH LLC' vs the app's
            # 'Helio GreenTech'); persisted so a match/dedupe on EITHER name hits
            app['business_alias'] = _alias
        if not _app_legal:
            app['business_source'] = 'statements'
    # v3.7.8 — deal-level entity sanity: parse_app applies the name-suffix
    # override only when the FORM carried a name; here the chosen legal name
    # (statements included) is known, so a form's boilerplate "Corporation"
    # can't stand against "Alma Energy Group, LLC" printed on every statement.
    _bz2 = str(app.get('business_legal') or app.get('business') or '')
    _sfx2 = ('LLC' if re.search(r'(?i)\bl\.?l\.?c\.?\s*$', _bz2)
             else 'Corporation' if re.search(r'(?i)\b(inc|corp|corporation)\.?,?\s*$', _bz2)
             else None)
    if _sfx2 and app.get('entity') and app['entity'] != _sfx2:
        app['entity'] = _sfx2

    funders_known, funders_possible = _clean_funders(funders_named)

    # ---- own-name credits (v3.4.0): once the business name is known (from the
    # app, or the statement fallback above), a wire whose sender IS the merchant
    # is its own money moving — not a third-party wire. Beararms' own deposits
    # ("Beararms Protect", "BEARARMS PROTECTIVE, INC.") were showing as incoming
    # wires. Entries keep their amount/date (marked own_name) but must never
    # carry a funder tag. ----
    # v3.7.0 name pass: test the LEGAL name and the DBA separately — the joined
    # display string ("Gary M Staak DBA Breakers Plus") is not a name any bank
    # ever prints, and _is_own_name()'s 2-shared-word rule gets noisier the
    # longer the haystack. The alias (the bank's own spelling) counts too.
    _biz_names = [n for n in (_legal, _dba, _alias, (app or {}).get('business')) if n]

    def _own_not_funder(desc, funder=None):
        """True when this line is the merchant's own money.

        The own-name test alone is not enough once the name is actually
        readable. A&RJ Oilfield's Wells Fargo October prints its $143,906
        advance as 'MCA Servicing 8003243863 251018 Fun101825860062 A Rj
        Oilfield Service' — the funder puts the MERCHANT in the payload with no
        DES:/INDN: marker, so the whole line looks like the merchant's own name
        and the credit stopped being flagged as an advance the moment fix 1
        made the name available. A named funder therefore wins, UNLESS the
        funder token is itself part of the merchant's name — which is exactly
        deal7's merchant 'TORRO 1 LLC' vs the funder 'torro'."""
        if not any(_is_own_name(desc, n) for n in _biz_names):
            return False
        if funder and not any(_is_own_name(funder, n) for n in _biz_names):
            return False
        return True

    if _biz_names:
        for w in wires_detail:
            if _own_not_funder(w.get('name'), w.get('funder')):
                w['own_name'] = True
                w['funder'] = None

    # ---- funder deposits per month (v3.7.0): credits from a known funder
    # (FUNDERS or a rep-taught funder_confirm) mean a NEW advance just landed
    # in that month — A&RJ's October "revenue" carried $143,906 of MCA
    # Servicing funding plus Diversified Lend credits with no flag. The sum
    # is DISPLAY-ONLY: it is NEVER subtracted from gross/true (the printed
    # number is the printed number); the UI offers a client-side toggle.
    # fix1a: this block deliberately runs AFTER the business-name vote above:
    # only the ORIGINATOR portion of a description is funder-matched (deal7:
    # 'torro' lived in DoorDash rows' DES:/INDN: payload and every payout
    # was tagged a funder deposit), and an originator that IS the merchant
    # itself never tags — its own money moving is not an advance. The
    # own-name test also judges the originator, NOT the full line: a real
    # funder credit legitimately prints the merchant in its INDN: receiver
    # field, and full-line matching would erase every true funder deposit. ----
    _fd_conf = [k for k in (_lr_norm(x) for x in
                            ((learned_rules or {}).get('funder_confirm') or [])) if k]
    for a in accounts:
        for m in a['months']:
            try:
                fd, fd_names = 0.0, set()
                it = _get_item(m)
                rows = (it or {}).get('transactions') or []
                if rows:
                    for t_ in rows:
                        if t_.get('pending') or (t_.get('amount') or 0) <= 0:
                            continue
                        orig = _originator(t_.get('description') or '')
                        canon, known = _canon_funder(orig)
                        if _own_not_funder(orig, canon if known else None):
                            continue             # merchant's own name: never a funder
                        if known:
                            fd += t_['amount']
                            fd_names.add(canon)
                            continue
                        _orig_norm = _lr_norm(orig)
                        for ck_ in _fd_conf:
                            if ck_ in _orig_norm:
                                fd += t_['amount']
                                fd_names.add(ck_)
                                break
                else:
                    # no itemizable text (AI-read scan): best effort from the
                    # wire/funding-credit detail the read itself produced
                    # (own-name entries had their funder tag cleared above)
                    for w in wires_detail:
                        if (w.get('file') == m['file'] and w.get('funder')
                                and not w.get('own_name')
                                and (w.get('amount') or 0) > 0):
                            fd += w['amount']
                            fd_names.add(w['funder'])
                m['funder_deposits'] = round(fd, 2)
                m['funder_deposit_names'] = sorted(fd_names)
            except Exception:
                m['funder_deposits'], m['funder_deposit_names'] = 0.0, []

    # ---- v3.9.0: large credits a person should look at before they count as
    # sales. The bank's printed total is still the headline; this list is what
    # lets the screen ASK. Two ways in: the sender reads like a funder, or it is
    # a wire worth a quarter of the whole month. Whitehall Hotel's November
    # carried a $949,750 wire from a "... Capital LLC" inside its deposits.
    credits_to_check = []
    try:
        _tag = {k for w in wires_detail if w.get('own_name') for k in [(w.get('file'), w.get('amount'))]}
        for a in accounts:
            for m in a['months']:
                if m.get('partial') or not m.get('period_key'):
                    continue
                rows = ((_get_item(m) or {}).get('transactions') or [])
                cand = [(t.get('date'), t.get('description') or '', t.get('amount') or 0, t.get('page'))
                        for t in rows if not t.get('pending')]
                if not rows:
                    cand = [(w.get('date'), 'Wire ' + str(w.get('name') or ''), w.get('amount') or 0, None)
                            for w in wires_detail if w.get('file') == m['file']]
                tot = m.get('gross') or m.get('recon_sum') or 0
                for dt, desc, amt, page in cand:
                    if amt < 5000 or (m['file'], round(amt, 2)) in _tag:
                        continue
                    if classify_credit(desc) in ('transfer', 'return', 'interest'):
                        # "Wire Transfer From" is a wire, not an own-account move
                        if not re.search(r'(?i)\bwire\b', desc):
                            continue
                    orig = _originator(desc)
                    canon, known = _canon_funder(orig)
                    if _own_not_funder(orig, canon if known else None):
                        continue
                    if _FUNDER_BLOCK.search(orig):
                        continue
                    wire = bool(re.search(r'(?i)\bwire\b', desc))
                    funderish = bool(known or _FUNDING_NAME.search(orig))
                    if not (funderish or (wire and tot and amt >= 0.25 * tot)):
                        continue
                    nm = re.sub(r'(?i)\b(incoming|domestic|wire|transfer|credit|deposit|from|type|in)\b', ' ', orig)
                    nm = re.sub(r'[#@]?\S*\d{3,}\S*', ' ', nm)
                    nm = re.sub(r'\s+', ' ', nm).strip(' -:,.')
                    _co = re.match(r'(?i)(.{2,40}?\b(?:llc|inc|corp|ltd|lp|llp))\b', nm)
                    nm = (_co.group(1) if _co else nm)[:45].title()
                    credits_to_check.append(dict(
                        file=m['file'], period=m['period_key'], month=m.get('month'),
                        account=(m.get('last4') or a['last4'] or 'unlabeled'), date=dt,
                        name=nm or None, amount=round(amt, 2), page=page,
                        funder=(canon if known else None),
                        why=('name' if funderish else 'size')))
    except Exception:
        credits_to_check = []

    # ---- learned rules (v3.4.0): rep-taught facts change THIS analyze, no
    # rebuild. Matching is substring-on-normalized (lowercase, collapsed
    # spaces). Deliberately limited blast radius:
    #   * funder_confirm moves names from the unconfirmed 'possible' bucket
    #     into 'named', and tags untagged wires whose sender contains the key
    #     (never an own-name entry — the merchant can't be its own funder)
    #   * funder_block clears names from 'possible' and clears learned wire
    #     tags — it NEVER removes a hardcoded FUNDERS hit. A rep can't
    #     accidentally unlearn Mulligan; only the maybe-buckets are teachable.
    if learned_rules:
        _conf = [k for k in (_lr_norm(x) for x in (learned_rules.get('funder_confirm') or [])) if k]
        _blk = [k for k in (_lr_norm(x) for x in (learned_rules.get('funder_block') or [])) if k]
        def _lr_match(name, key):
            n = _lr_norm(name)
            return bool(n) and (key in n or n in key)
        for ck in _conf:
            moved = [n for n in funders_possible if _lr_match(n, ck)]
            if moved:
                funders_possible = [n for n in funders_possible if n not in moved]
                funders_known = sorted(set(funders_known) | set(moved))
            for w in wires_detail:
                if (not w.get('own_name') and not w.get('funder')
                        and ck in _lr_norm(w.get('name'))):
                    w['funder'] = ck
        for bk in _blk:
            funders_possible = [n for n in funders_possible if not _lr_match(n, bk)]
            # hardcoded FUNDERS hits are immune to blocks (see comment above)
            funders_known = [n for n in funders_known
                             if re.search(FUNDERS, n) or not _lr_match(n, bk)]
            for w in wires_detail:
                if (w.get('funder') and _lr_match(w['funder'], bk)
                        and not re.search(FUNDERS, str(w['funder']))):
                    w['funder'] = None

    status = 'no_statements' if not parsed else ('reconciled' if not failed else 'unreconciled')
    # v3.7.x FIX 17 — 'reconciled' is rendered to the rep as "statements
    # verified against bank totals". A deal that read a statement's revenue and
    # then left it out of the average because it could not date the statement
    # is NOT that, whatever its per-file recon flags say: SHRIJI LLC reported
    # 'reconciled' with a $280,065 February missing from the headline.
    if status == 'reconciled' and undated_months:
        status = 'unreconciled'
    return dict(
        engine_version=ENGINE_VERSION,
        application=app, application_file=app_file,
        accounts=accounts,
        banks=sorted({a['bank'] for a in accounts}),
        statement_count=len(parsed),
        # SEMANTICS CHANGED (v3.7.0 revenue integrity): this is now the count of
        # months that BACK the published gross headline — len(gbasis), not
        # len(basis). It was the true-basis count, which is why Intuitive
        # Enterprises could ship months_in_average=0 next to a $2.8M average.
        # months_in_average == 0 now always means avg_gross_revenue is None.
        months_in_average=len(gbasis),
        avg_true_revenue=avg_true,
        avg_true_revenue_complete_periods=avg_true_complete,
        avg_gross_revenue=avg_gross,
        total_internal_transfers=total_transfers,
        coverage_warnings=coverage_warnings,
        # ---- v3.7.0 revenue-integrity contract (all additive) ----
        revenue_evidence=revenue_evidence,
        revenue_gaps=revenue_gaps,
        revenue_complete=(not revenue_gaps),
        # v3.7.x FIX 17 — statements we READ but could not DATE, with the
        # number we read. They are excluded from every period-keyed average
        # (there is no period to key them to) but never silently: this list is
        # what lets the app say "we read $280,065 for a statement we couldn't
        # date - which month is it?" instead of publishing a smaller deal.
        undated_months=undated_months,
        revenue_window_months=REVENUE_WINDOW_MONTHS,
        revenue_history=revenue_history,
        revenue_tiers=list(GROSS_TIERS),
        multi_account=(len(accounts) > 1),
        account_revenue=account_revenue,
        account_conflict=account_conflict,
        # ---- v3.7.2, all additive ----
        # defect 2: accounts deliberately left out of the headline, and why
        headline_exclusions=headline_exclusions,
        # defect 3: page-shaped "accounts" with no number, no total, no ledger
        # — recorded so the rep can see them, but they never vote on the name
        ignored_accounts=ignored_accounts,
        # v3.7.2b defect 3: printed names that failed the plausibility bar, so
        # they were not allowed to fire account_conflict
        name_reads_ignored=name_reads_ignored,
        # v3.7.2b defect 4: months whose deposit COUNT is the bank's printed
        # figure, with the number of rows we actually read beside it
        deposit_count_sources=deposit_count_sources,
        # defect 5: one upload, several printed statement periods
        multi_period_files=multi_period_files,
        unread_periods=unread_periods,
        split_statement=any(f.get('split') for f in multi_period_files),
        period_totals=[{'period': k, 'total': round(v, 2), 'complete': k in full_periods}
                       for k, v in sorted(per_period.items())],
        period_gross_totals=[{'period': k, 'total': round(v, 2), 'complete': k in full_periods}
                             for k, v in sorted(per_period_gross.items())],
        avg_daily_balance=(sum(adbs) / len(adbs)) if adbs else None,
        avg_negative_days=(sum(negs) / len(negs)) if negs else None,
        max_negative_days=(max(negs) if negs else None),
        avg_nsf=(sum(nsfs) / len(nsfs)) if nsfs else None,
        avg_deposits=(sum(deps) / len(deps)) if deps else None,
        existing_advances=dict(
            named=funders_known,
            possible=funders_possible,
            recurring_debits=[{'amount': a, 'occurrences': c}
                              for a, c in sorted(recurring_agg.items(), key=lambda x: -x[1])[:8]],
            confirmed=bool(funders_known and recurring_agg)),
        # v3.4.0 guard: nothing None/empty may reach this rep-facing list (AI
        # reads can hand back junk counterparty values)
        missing_accounts=sorted({str(x).strip() for x in missing
                                 if x is not None and str(x).strip()
                                 and str(x).strip().lower() not in ('none', 'null')}
                                - {a['last4'] for a in accounts if a['last4']}),
        wires_detail=wires_detail,
        credits_to_check=credits_to_check,          # v3.9.0
        ai_reads=ai_reads,
        unreadable_files=unreadable,
        reconciliation_status=status,
        reconciled=(status == 'reconciled'),
        unreconciled_files=[dict(file=m['file'], bank=m['bank'], period=m['month'],
                                 delta=m.get('recon_delta'), method=m.get('recon_method'))
                            for m in failed],
        _file_records=file_records,   # internal: consumed by the API for persistence
    )

if __name__ == '__main__':
    import sys, json
    print(json.dumps(analyze(sys.argv[1:]), indent=1, default=str))
