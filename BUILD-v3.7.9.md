# BUILD v3.7.9 — the Suburban Contractors audit (Paulie 2026-08-20: "check out the actual read. Audit and fix.")

## The field report

Submission #131 (Suburban Contractors LLC): a 6-file deal — three NWFCU
credit-union statements for Suburban, a 6-month combined Kollas Stables
upload, one more Kollas statement, and a scanned Ruby Capital application.
The deployed read: 0 of 3 months verified, deposit counts of 861/1417/1327,
"the bank didn't print a monthly total" on every month, ADBs from a mixed
9-account ledger, no TIB despite "Started Date: 2022-01-01" printed on the
app (it leaked into the industry field instead), no state, and a 5-account
jumble for what is really 11 accounts across two businesses.

After this build the same deal reads: **11 labeled accounts, 41 account-
months, 40 reconciled** (the one gap is honest — a savings January with
activity but no printed total), per-month ADBs on all 41, application
complete (state VA, TIB 55 months, entity LLC, industry clean), and
$2.01M of internal transfers netted out of true revenue. The remaining
deal-level headline suppression is the DESIGNED two-entities rule: Suburban
and Kollas are different businesses, so their deposits are never silently
summed — the rep picks.

## What was broken, and the fixes

**1. Amounts printed "$ 1,500.00" / "-$ 150.00" (sign and symbol separated
from the digits).** The money grammar read "-$ 150.00" as an unsigned
150.00 — every withdrawal became a positive "credit", POS purchases counted
as deposits, and the whole-document credit scan summed garbage. Fixed at
the text chokepoints (`_glue_currency` in _pdftotext, _ocr, and the cached-
text path) so every downstream reader sees one canonical form.

**2. "Total Deposits This Month" was invisible.** `_BOX_PERIOD` allowed
only "this period"; the NWFCU family prints "This Month". Widened to
period|month|cycle (+optional "statement"), label-position anchored.

**3. `NAME - # **71320` sub-account headers unknown.** ACCT_BREAK and
_MARK_L4 learned the asterisk-behind-hash mask; split_accounts now cuts the
9-sub-account NWFCU statement into 9 labeled sections, each with its own
printed totals and ledger. Dormant sub-accounts (beginning+ending printed,
no control total) ride along as their own account instead of forcing the
file whole — gated on at least one sibling proving a real control total.
Corpus bonus: AV Calibrations' Chase savings account (a real second account
the old splitter silently dropped) now appears.

**4. Multi-cycle files with only "As of July 31, 2026" headers.** A new
lowest-precedence 'asof' period grammar (end-of-line anchored, balance-label
guarded, one-grammar-per-file rule keeps every range-printing bank away from
it) lets split_periods cut the 6-month Kollas upload into 6 months. The
cycle-split evidence bar generalized: a segment passes when IT or at least
one of its account sections proves a printed control total. Ledger
enrichment (`_get_seg`/`_get_item`) re-cuts multi-cycle files the same way —
before this, all 6 Kollas months shared one 6-month segment and published
the SAME ADB six times.

**5. Internal transfers / reversals counted as revenue — with a sign-safety
gate.** New vocabulary: "Xfer From/To" masked-account forms (transfer),
"(Rejected)" and "Reverse Preauthorized Withdrawal"-style reversals
(return), and the reversal signature of a POSITIVE row that calls itself a
withdrawal/charge (NWFCU posts bounced withdrawals back as credits with the
same wording). All of it applies ONLY when the scan can trust signs
(`classify_credit(line, signed=…)`): a delimited credit section, column-
signed itemizer rows, or a whole-document ledger whose debits are
negative-dominant (>=2 negatives and >=20% of dated rows). The first cut
had no gate, and the corpus regression caught it netting ordinary DEBIT
rows off revenue on unsigned two-column layouts — Thomason would have lost
$99k/month. Ungated scans keep the pre-3.7.9 vocabulary byte-for-byte.
Also: beginning/ending-balance LEDGER rows are never credits (they were
counted as deposits by the fallback scan); "Credit Dividends" is interest;
a bank's printed deposits total that misses the section sum by EXACTLY the
returns bucket ties (banks book reversal credits outside "Total Deposits");
dormant cycles (beg==end, no rows) read as verified zero-deposit months
with ADB = the unmoved balance; true revenue floors at zero.

**6. The Ruby Capital application.** "Started Date" joined the start-date
vocabulary (label list + _LABELISH), so TIB computes from "Started Date:
2022-01-01"; the embedded-label truncation cuts "Industry: Construction
(general contractor) Started Date: …" at the glued label (colon-required,
so "Skilled Home Care" is never touched; 'Current' joined _JUNK after the
corpus caught the truncation stranding it as a fake industry); the trailing
"DBA" glued from the empty next label is stripped from the legal name; and
scanned applications get a SECOND OCR pass in auto-layout mode (psm 3) —
the statement-tuned single-block mode was dropping the entire City/State/
Zip row (no state on the deal) and misreading "LLC" as "LLO". The form-
label-count scorer picks the richer text; statements never pay the cost.

## Corpus regression (881 PDFs, both corpora, restaged from the device)

Snapshot harness: per file — period slices, account sections, and per
section gross/true/transfers/returned/recon/method/deposits/ADB/ending,
plus full parse_app on applications; baseline = deployed 3.7.8b bytes,
candidate = this build. **853 text-bearing files: 786 identical, 67
intended changes, zero regressions.** Every gross, every ADB, every split
and every recon verdict is unchanged or upgraded; every `true` change is a
verified reclassification (transfers-in, bounced payments, reversals) or
the un-inflation of a figure that already exceeded its own printed gross.
Notable gains: Caitlins 9.pdf no-total → verified $31,442.03 (ties the two
printed boxes to the penny), AV Calibrations' dropped savings account
surfaced, Full Restaurant control-only → full tie-out (the balance-row
fix), economy tree 9.pdf control-only → tie-out. The one application diff
(Vintage Harlem industry) was a truncation over-reach — fixed in-build,
now byte-identical to baseline.

## Verification

372 engine tests green (10 new: TestSuburbanV379 — masked-header split,
This-Month box label, currency gluing, xfer/reversal classification with
the sign gate, dormant cycles, as-of period split + balance-line guard,
Ruby Capital application end-to-end, truncation safety). 132 API checks
green. One deliberate contract change documented in-test: El Torro's
industry now reads the form's own "Product Sold: food" (previously
unreachable) instead of falling through to "Type of Business? Restaurant".
Suburban deal end-to-end: 11 accounts / 41 months / 40 reconciled / 41
ADBs, application complete.

Files changed vs v3.7.8b: engine.py, test_v37_engine.py, app.py
(APP_BUILD stamp only), BUILD-v3.7.9.md (new). Everything else
byte-identical.
