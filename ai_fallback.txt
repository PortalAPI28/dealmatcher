"""
Claude API fallback — fires ONLY when the deterministic parser fails outright:
a file with no extractable text (even after OCR), or a statement whose credit
section doesn't tie to the bank's printed total (mismatch / total not found).

The deterministic parser stays primary: $0 per document, penny-accurate,
replay-stable. This fallback spends a few cents ONLY on the files the parser
can't handle, and every AI read is labeled "AI read — verify" in the UI and
stored distinctly in the training DB (never silently mixed with tied-out reads).

Enable by setting ANTHROPIC_API_KEY in the environment (Render → Environment).
Optional: AI_FALLBACK_MODEL (default claude-sonnet-5).
"""
import os, json, base64, logging, tempfile

MODEL = os.environ.get('AI_FALLBACK_MODEL', 'claude-sonnet-5')
MAX_PDF_MB = 25          # API document limit safety margin
PROMPT_VERSION = 5       # bump when PROMPT changes -> invalidates the read cache

LAST_PROBLEM = None      # v3.9.0: the kind of the last failed scan read, for /health

def _key():
    return os.environ.get('ANTHROPIC_API_KEY', '').strip()

def available():
    if not _key():
        return False
    try:
        import anthropic  # noqa: F401
        return True
    except ImportError:
        logging.warning("ANTHROPIC_API_KEY set but the 'anthropic' package is missing")
        return False

PROMPT = """You are reading ONE month of a business bank statement for MCA underwriting.
Return ONLY a JSON object (no prose, no markdown) with exactly these keys — use null
for anything the statement does not show:

{
 "document_kind": "statement",             // "statement" | "application" | "other" - look first!
 "bank": "short lowercase bank id, underscores, OMIT the word bank (e.g. wells_fargo, comerica, citizens, german_american)",
 "business_name": "the LEGAL business name as printed on the statement (the customer, never the bank); null if not shown",
 "account_last4": "last 4 digits of the account number - DIGITS ONLY, no dashes or masks",
 "state": "two-letter US state of the BUSINESS address on the statement (e.g. RI), null if not shown",
 "period_year": 2026, "period_month": 3,
 "partial": false,                        // true only for month-to-date / incomplete periods
 "gross_deposits": 0.0,                   // the bank's own printed total deposits/credits
 "internal_transfers_in": 0.0,            // transfers from the business's OWN other accounts
 "returns_and_reversals": 0.0,            // returned/reversed deposit credits
 "interest": 0.0,
 "wires_in": 0.0,                         // incoming third-party wires (these ARE revenue)
 "true_revenue": 0.0,                     // gross - internal transfers - returns - interest
 "deposit_count": 0,
 "ending_balance": 0.0, "beginning_balance": 0.0,
 "average_daily_balance": 0.0,            // only if the bank prints it
 "negative_days": 0,                      // days the LEDGER balance was below zero; null if no daily balance section
 "nsf_count": 0,                          // actual NSF/returned-item FEE events, not disclosure text
 "control_total_found": true,             // whether the bank prints a deposits total you used for gross_deposits
 "recurring_withdrawals": [               // repeated SAME-amount debits (daily/weekly pulls, e.g. MCA payments)
   {"amount": 0.0, "occurrences": 0, "payee": ""}],
 "advance_funders_seen": [],              // ONLY MCA/advance/funding companies debiting the account.
                                          // NOT credit-card payments (Capital One, Amex), NOT processors
                                          // (Intuit, PayPal), NOT payroll/utilities. One entry per company:
                                          // "Mulligan Funding" and "Mulligan Funding Payments" are ONE company.
 "transfer_counterparty_accounts": [],    // last-4 digits (strings) of OTHER account numbers referenced in
                                          // transfer lines, e.g. "TRANSFER FROM ... ACCOUNT XXXX3699" -> "3699",
                                          // "Online Transfer From Mma ...5419" -> "5419". Empty if none.
 "incoming_wires": [                      // every incoming WIRE, and any ACH credit from an advance/funding
   {"date": "07/13", "name": "", "amount": 0.0}]  // company (e.g. "Fox Funding") — sender name AS PRINTED,
                                          // date MM/DD, amount. Ordinary card settlements do NOT belong here.
}

If the document is a LOAN APPLICATION or anything that is not a bank statement,
return only {"document_kind": "application"} or {"document_kind": "other"}.

Rules: incoming third-party wires and lump sums COUNT in true_revenue (only internal
transfers, returns/reversals, and interest are excluded). Amounts are positive numbers.
If the file holds multiple accounts, report the account with the most deposit activity.

ACCURACY RULES — these override speed:
1. gross_deposits must be the bank's OWN printed total for deposits/credits (the number
   printed in the account summary), never your own sum of transaction lines.
2. YOUR MATH MUST TIE: true_revenue must exactly equal
   gross_deposits - internal_transfers_in - returns_and_reversals - interest.
   Compute each component from the statement, then derive true_revenue from them.
3. A credit is an internal transfer ONLY if the line says it came from another account
   of the same business (transfer / ICS / sweep). Wires and payments from OTHER
   companies are revenue, not transfers.
4. If you cannot find a printed deposits total, set control_total_found to false and
   report your best sum — do not invent a total.
5. average_daily_balance MUST be null unless the statement literally prints an average
   balance figure. NEVER report 0.0 as a placeholder for "not shown".
6. Online-banking exports / account-history / month-to-date views: period_year and
   period_month are the month the export's OWN date range ENDS in, partial is true,
   and gross_deposits is null unless a total is actually printed — never invent one.
"""

# ---- v3.2.0: full-statement itemization for the transaction table. Fired ON
# DEMAND only (Paulie 2026-08-12): scans are itemized when the rep clicks "pull
# transactions", never automatically — most tables are never opened and the
# full read costs real tokens.
TXN_PROMPT_VERSION = 4   # bump when TXN_PROMPT changes -> invalidates the txn read cache
                         # (4 = v3.5.0 Sonnet 5 + chunked long-statement reads)

TXN_PROMPT = """You are itemizing EVERY transaction in ONE business bank statement.
Read the FULL statement, every page. Return ONLY a JSON object (no prose, no markdown):

{
 "document_kind": "statement",     // "statement" | "application" | "other" - look first!
 "transactions": [
   {"date": "MM/DD",               // the transaction date as printed on THAT line
    "description": "as printed, condensed",
    "amount": -0.0,                // SIGNED: deposits/credits POSITIVE, withdrawals/checks/fees/debits NEGATIVE
    "balance": 0.0,                // the running balance printed on that line; null if the layout has no balance column
    "page": 1,                     // the PDF page number the line appears on
    "pending": false}],            // true ONLY for rows inside a PENDING section (not yet posted)
 "beginning_balance": 0.0,
 "ending_balance": 0.0
}

Rules:
- EVERY transaction in the statement, in the order printed. Do not summarize,
  do not skip small items, do not invent rows that are not printed.
- ONE output row per printed line — NEVER merge two lines, even when the same
  company appears twice (a company can both deposit AND withdraw in the same
  statement; those are separate rows). date, amount, and balance must all be
  copied from the SAME printed line — copy each date EXACTLY as printed, never
  shift or infer a date from a nearby line.
- Preserve the document's own printed order even when it lists newest first.
- Amounts are SIGNED numbers: credits positive, debits negative.
- balance is the running balance AS PRINTED on that exact line; null when the
  statement does not print one there. Rows in a PENDING section get
  pending: true and balance null.
- Online-banking / portal exports often print amounts WITHOUT signs. Infer each
  sign from the description type (withdrawal / check / fee / purchase / payment
  -> NEGATIVE; deposit / credit / refund -> POSITIVE) and, when running balances
  are shown, confirm against the balance movement between rows.

If the document is a LOAN APPLICATION or anything that is not a bank statement,
return only {"document_kind": "application"} or {"document_kind": "other"}.
"""

CHUNK_PAGE_LIMIT = 8     # statements longer than this are read in chunks
CHUNK_PAGES = 6          # pages per chunk PDF

def _read_pdf_chunk(client, data, prompt_text, max_tokens=32000):
    """One reader call over one (chunk) PDF: truncation retried once with a
    condensed prompt, then the RAW parsed JSON dict — or None on any failure.

    v3.5.1: the call STREAMS. At max_tokens 32000 the SDK refuses plain
    create() outright ("Streaming is required for operations that may take
    longer than 10 minutes") — it raises client-side before any request, which
    made EVERY pull fail with "could not read this statement" the moment
    v3.5.0 raised the output ceiling (Paulie, live report 2026-08-14: "failing
    on every deal saved in the vault"). stream + get_final_message returns the
    same Message shape create() did.

    v3.6.0: max_tokens is now a parameter — short statements (<=4 known pages)
    pass 12000 so the read finishes in a fraction of the time (Paulie: 30-60s
    "takes pretty long for a 4 page document"); the call ALWAYS streams either
    way, so the v3.5.1 fix can never regress."""
    def _call(p):
        with client.messages.stream(
            model=MODEL, max_tokens=max_tokens,
            messages=[{"role": "user", "content": [
                {"type": "document",
                 "source": {"type": "base64", "media_type": "application/pdf", "data": data}},
                {"type": "text", "text": p}]}]) as s:
            return s.get_final_message()
    msg = _call(prompt_text)
    if getattr(msg, 'stop_reason', None) == 'max_tokens':
        # truncated mid-JSON: one retry with tighter output, then give up
        # honestly (the app answers with the retry message)
        msg = _call(prompt_text + '\nThe statement is long: keep descriptions under 40 characters.')
        if getattr(msg, 'stop_reason', None) == 'max_tokens':
            return None
    txt = "".join(b.text for b in msg.content if getattr(b, 'type', '') == 'text')
    s, e = txt.find('{'), txt.rfind('}')
    if s < 0 or e <= s:
        return None
    return json.loads(txt[s:e + 1])

def _merge_txn_chunks(chunks, offsets):
    """PURE merge of per-chunk raw itemizations (testable without an API call):
    transactions concatenated in chunk order with page += that chunk's page
    offset, beginning_balance from the first chunk that reports one,
    ending_balance from the last, then the merged dict runs through
    _postprocess_txns ONCE (one chain verdict over the whole statement).
    Returns the postprocessed dict or None. Never raises."""
    try:
        first = next((c for c in chunks if isinstance(c, dict)), None)
        if first is None:
            return None
        dk = first.get('document_kind')
        if dk and dk != 'statement':
            return _postprocess_txns(dict(document_kind=dk))
        rows, beg, end = [], None, None
        for ch, off in zip(chunks, offsets):
            if not isinstance(ch, dict):
                continue
            for t in (ch.get('transactions') or []):
                t = dict(t)
                try:
                    t['page'] = int(t.get('page')) + int(off)
                except (TypeError, ValueError):
                    pass
                rows.append(t)
            if beg is None:
                b = ch.get('beginning_balance')
                if b is not None:
                    beg = b
            e2 = ch.get('ending_balance')
            if e2 is not None:
                end = e2
        return _postprocess_txns(dict(document_kind='statement', transactions=rows,
                                      beginning_balance=beg, ending_balance=end))
    except Exception:
        logging.exception('chunk merge failed')
        return None

def extract_transactions(pdf_path):
    """Full-statement itemization by the reader. Same shape as extract():
    returns the postprocessed dict, or None on any failure. Never raises.

    v3.5.0: statements longer than CHUNK_PAGE_LIMIT pages are split into
    <=CHUNK_PAGES-page chunk PDFs and read IN PARALLEL (one call per chunk),
    then merged by _merge_txn_chunks — long statements no longer truncate."""
    try:
        if os.path.getsize(pdf_path) > MAX_PDF_MB * 1024 * 1024:
            return None
        import anthropic
        client = anthropic.Anthropic(api_key=_key())
        pages = None
        try:
            from pypdf import PdfReader
            pages = len(PdfReader(pdf_path).pages)
        except Exception:
            pages = None                          # unreadable page count: single read
        if pages and pages > CHUNK_PAGE_LIMIT:
            from pypdf import PdfReader, PdfWriter
            reader = PdfReader(pdf_path)
            tmp_paths = []
            try:
                ranges = [(i, min(i + CHUNK_PAGES, pages))
                          for i in range(0, pages, CHUNK_PAGES)]     # 0-based [a,b)
                for a, b in ranges:
                    w = PdfWriter()
                    for p in range(a, b):
                        w.add_page(reader.pages[p])
                    tf = tempfile.NamedTemporaryFile(suffix='.pdf', delete=False)
                    tmp_paths.append(tf.name)
                    with open(tf.name, 'wb') as fh:
                        w.write(fh)
                # v3.7.8: chunk bytes are encoded INSIDE each worker, not
                # pre-built for every chunk up front — a 25MB scanned statement
                # split 5 ways used to hold ~5 whole-chunk base64 strings in
                # memory at once, on top of everything else the deal run holds.
                # Two chunks in flight caps the buffers without a visible slowdown
                # (the reader call, not the encode, dominates each chunk's time).
                def _one(i):
                    a, b = ranges[i]
                    with open(tmp_paths[i], 'rb') as fh:
                        data = base64.standard_b64encode(fh.read()).decode()
                    prompt = TXN_PROMPT + (f"\nThis file is pages {a + 1}-{b} of a longer "
                                           f"statement. Itemize ONLY the rows printed on these pages.")
                    return _read_pdf_chunk(client, data, prompt, max_tokens=32000)
                from concurrent.futures import ThreadPoolExecutor
                _cw = max(1, int(os.environ.get('TXN_CHUNK_WORKERS', '2') or 2))
                with ThreadPoolExecutor(max_workers=min(_cw, len(ranges))) as ex:
                    chunks = list(ex.map(_one, range(len(ranges))))
                if any(c is None for c in chunks):
                    return None                   # a failed chunk fails the whole read
                return _merge_txn_chunks(chunks, [a for a, _ in ranges])
            finally:
                for p in tmp_paths:
                    try:
                        os.unlink(p)
                    except OSError:
                        pass
        with open(pdf_path, 'rb') as fh:
            data = base64.standard_b64encode(fh.read()).decode()
        # v3.6.0: a short statement (page count known and <=4) can't need a
        # 32k-token itemization — a smaller output ceiling makes the read
        # return in a fraction of the time. Unknown page counts keep the full
        # ceiling (never risk truncating a statement we couldn't measure).
        mt = 12000 if (pages is not None and pages <= 4) else 32000
        raw = _read_pdf_chunk(client, data, TXN_PROMPT, max_tokens=mt)
        return _postprocess_txns(raw) if raw is not None else None
    except Exception:
        logging.exception('transaction read failed for %s', os.path.basename(pdf_path))
        return None

def _postprocess_txns(d):
    """Coerce and verify a raw itemization response. Split out from
    extract_transactions() so it is testable without an API call. Never raises."""
    try:
        if d.get('document_kind') and d['document_kind'] != 'statement':
            return dict(document_kind=d['document_kind'])   # caller routes it elsewhere
        rows = []
        for t in (d.get('transactions') or []):
            if len(rows) >= 400:
                break
            try:
                amt = float(t.get('amount'))
            except (TypeError, ValueError):
                continue                                    # a row without an amount is noise
            try:
                bal = float(t.get('balance'))
            except (TypeError, ValueError):
                bal = None
            try:
                pg = int(t.get('page'))
            except (TypeError, ValueError):
                pg = None
            rows.append(dict(date=str(t.get('date') or '')[:10],
                             description=' '.join(str(t.get('description') or '').split())[:120],
                             amount=round(amt, 2),
                             balance=(round(bal, 2) if bal is not None else None),
                             page=pg,
                             **({'pending': True} if t.get('pending') else {})))
        if not rows:
            return None
        def _num(v):
            try:
                return float(v)
            except (TypeError, ValueError):
                return None
        beg, end = _num(d.get('beginning_balance')), _num(d.get('ending_balance'))
        posted = [t for t in rows if not t.get('pending')]   # pending rows aren't ledger yet
        # chain walk — first linearly (fast, common case), then order-free assembly
        # via engine.assemble_chain (portal exports list newest-first, and a
        # mis-dated read must flag ONE row, not trip the edited-statement alarm)
        prev, acc, checks, broken_at = beg, 0.0, 0, None
        for i, t in enumerate(posted):
            acc += t['amount']
            if t['balance'] is None:
                continue
            if prev is not None and abs(t['balance'] - (prev + acc)) > 0.02:
                broken_at = i                               # first break only
                break
            checks += 1 if prev is not None else 0
            prev, acc = t['balance'], 0.0
        if broken_at is not None:
            asm = None
            try:
                import engine as _eng                        # lazy: engine never imports us
                asm = _eng.assemble_chain(posted, beginning=beg)
            except Exception:
                asm = None
            if asm and asm.get('ok'):
                flagged = []
                for i in asm['date_flags']:
                    posted[i]['date_check'] = True
                    flagged.append(rows.index(posted[i]))
                chain = dict(status='verified', break_index=None, assembled=True,
                             date_flags=flagged,
                             note=('every row is proven by the ledger; the rows are shown in the '
                                   'statement\'s own order'
                                   + (f" — {len(flagged)} row date(s) don't match the ledger's order "
                                      f"and are flagged for a look" if flagged else '')))
            else:
                # third rung: day-ending-balance layouts (US Bank "Balance
                # Summary" prints one balance per DAY, not per row)
                dc = None
                try:
                    import engine as _eng2
                    dc = _eng2.daily_chain_check(posted, beginning=beg)
                except Exception:
                    dc = None
                if dc and dc.get('ok'):
                    chain = dict(status='verified', break_index=None, daily=True,
                                 note='balances here are day-ending balances — verified day by day')
                elif dc and dc.get('break_index') is not None:
                    chain = dict(status='broken', break_index=rows.index(posted[dc['break_index']]), daily=True,
                                 note="the day's printed ending balance stops matching that day's activity here")
                else:
                    chain = dict(status='broken', break_index=rows.index(posted[broken_at]),
                                 note='the printed running balance stops matching the amounts at this row')
        elif checks:
            chain = dict(status='verified', break_index=None, note=None)
        elif beg is not None and end is not None and abs(beg + sum(t['amount'] for t in posted) - end) <= 0.02:
            chain = dict(status='verified', break_index=None, note=None)
        else:
            chain = dict(status='no_balances', break_index=None, note=None)
        return {'document_kind': 'statement', 'transactions': rows,
                'summary': dict(credit_total=round(sum(t['amount'] for t in posted if t['amount'] > 0), 2),
                                debit_total=round(sum(-t['amount'] for t in posted if t['amount'] < 0), 2),
                                count=len(rows)),
                'beginning_balance': beg, 'ending_balance': end,
                'chain': chain, '_model': MODEL}
    except Exception:
        logging.exception('transaction read postprocess failed')
        return None

_NUMS = ('gross_deposits', 'internal_transfers_in', 'returns_and_reversals', 'interest',
         'wires_in', 'true_revenue', 'ending_balance', 'beginning_balance',
         'average_daily_balance')

def extract(pdf_path):
    """Return the parsed field dict, or None on any failure (caller falls back to
    the deterministic result). Never raises."""
    global LAST_PROBLEM
    try:
        if os.path.getsize(pdf_path) > MAX_PDF_MB * 1024 * 1024:
            return None
        import anthropic
        client = anthropic.Anthropic(api_key=_key())
        with open(pdf_path, 'rb') as fh:
            data = base64.standard_b64encode(fh.read()).decode()
        # v3.9.0: max_tokens was 1200. The model reasons before it answers and
        # that counts against the same limit, so the JSON could be cut off or
        # never start - and a cut-off answer was dropped without a word. Streamed,
        # like the transaction read, because the ceiling is higher now.
        with client.messages.stream(
            model=MODEL, max_tokens=16000,
            messages=[{"role": "user", "content": [
                {"type": "document",
                 "source": {"type": "base64", "media_type": "application/pdf", "data": data}},
                {"type": "text", "text": PROMPT}]}]) as stream:
            msg = stream.get_final_message()
        if getattr(msg, 'stop_reason', None) in ('max_tokens', 'refusal'):
            LAST_PROBLEM = 'cut off' if msg.stop_reason == 'max_tokens' else 'declined'
            logging.warning('scan read of %s: %s', os.path.basename(pdf_path), LAST_PROBLEM)
            return None
        txt = "".join(b.text for b in msg.content if getattr(b, 'type', '') == 'text')
        s, e = txt.find('{'), txt.rfind('}')
        if s < 0 or e <= s:
            LAST_PROBLEM = 'no answer'
            logging.warning('scan read of %s: no JSON in the answer', os.path.basename(pdf_path))
            return None
        d = json.loads(txt[s:e + 1])
        return _postprocess(d)
    except Exception as exc:
        LAST_PROBLEM = type(exc).__name__
        logging.exception('AI fallback failed for %s', os.path.basename(pdf_path))
        return None

def _postprocess(d):
    """Coerce, sanity-check, and SELF-AUDIT a raw model response. Split out from
    extract() so the audit logic is testable without an API call."""
    try:
        if d.get('document_kind') and d['document_kind'] != 'statement':
            return dict(document_kind=d['document_kind'])   # caller routes it elsewhere
        d.setdefault('document_kind', 'statement')
        # coerce and sanity-check
        for k in _NUMS:
            v = d.get(k)
            d[k] = float(v) if isinstance(v, (int, float, str)) and str(v).strip() not in ('', 'null', 'None') else None
        for k in ('deposit_count', 'negative_days', 'nsf_count', 'period_year', 'period_month'):
            v = d.get(k)
            d[k] = int(v) if isinstance(v, (int, float)) else None
        # a 0.0 "average balance" is a placeholder, never a printed figure (v3.3.0)
        if d.get('average_daily_balance') == 0:
            d['average_daily_balance'] = None
        bn = str(d.get('business_name') or '').strip()
        d['business_name'] = None if (not bn or bn.lower() in ('none', 'null')) else bn[:60]
        if d.get('true_revenue') is None and d.get('gross_deposits') is None:
            return None
        rws = []
        for rw in (d.get('recurring_withdrawals') or [])[:8]:
            try:
                amt, occ = float(rw.get('amount') or 0), int(rw.get('occurrences') or 0)
                if amt > 0 and occ > 1:
                    rws.append(dict(amount=round(amt, 2), occurrences=occ,
                                    payee=str(rw.get('payee') or '')[:60]))
            except (TypeError, ValueError):
                continue
        d['recurring_withdrawals'] = rws
        d['advance_funders_seen'] = [str(x).strip().lower()[:60]
                                     for x in (d.get('advance_funders_seen') or [])[:8] if x]
        # transfer counterparty last-4s: digits only, so missing-account alerts can
        # fire even when a file was read by the API instead of the parser
        import re as _re
        tcs = []
        for x in (d.get('transfer_counterparty_accounts') or [])[:12]:
            dg = _re.sub(r'\D', '', str(x))[-4:]
            if len(dg) >= 3 and dg not in tcs:
                tcs.append(dg)
        d['transfer_counterparty_accounts'] = tcs
        iw = []
        for w in (d.get('incoming_wires') or [])[:8]:
            try:
                amt = float(w.get('amount') or 0)
                if amt > 0:
                    iw.append(dict(date=str(w.get('date') or '')[:10],
                                   name=str(w.get('name') or '')[:45], amount=round(amt, 2)))
            except (TypeError, ValueError):
                continue
        d['incoming_wires'] = iw
        st = str(d.get('state') or '').strip().upper()
        d['state'] = st if len(st) == 2 and st.isalpha() else None
        # ---- SELF-AUDIT: the read must tie to its own components. A model read is
        # an interpretation; forcing the arithmetic makes the interpretation testable.
        g, t = d.get('gross_deposits'), d.get('internal_transfers_in')
        r_, i_, tr = d.get('returns_and_reversals'), d.get('interest'), d.get('true_revenue')
        if g is not None:
            expect = g - (t or 0.0) - (r_ or 0.0) - (i_ or 0.0)
            if tr is None:
                d['true_revenue'], d['self_audit'] = round(expect, 2), 'recomputed'
            elif abs(expect - tr) > max(50.0, 0.01 * abs(g)):
                # its own math didn't tie -> trust the components (each is anchored to
                # a printed number) over the derived figure, and say so
                d['true_revenue'], d['self_audit'] = round(expect, 2), 'recomputed'
            else:
                d['self_audit'] = 'tied'
        elif tr is not None:
            d['self_audit'] = 'failed'      # revenue with no printed total to anchor it
        d['_model'] = MODEL
        return d
    except Exception:
        logging.exception('AI fallback postprocess failed')
        return None
