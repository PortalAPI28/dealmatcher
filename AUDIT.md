# v1 Audit — what was wrong and what changed

An adversarial review (9 parallel agents: 2 on the code, 7 re-reading all 62 lender
guideline PDFs) found **20 engine defects and ~90 lender-data gaps**. Everything below
was verified against real sample deals, then fixed and re-tested.

---

## Critical extraction bugs (silent, wrong-number class)

| # | Bug | Real impact | Fix |
|---|---|---|---|
| 1 | OCR result was discarded whenever the garbled text layer was *longer* | **All 7 scanned Comerica statements returned nothing** — a whole deal reduced to zeros | Choose text by *quality*, never length |
| 2 | Bank detected by scanning the whole document | An Amex statement naming "COMERICA BANK" as a wire counterparty parsed as Comerica → **revenue overstated 271%** ($333k vs $90k) | Detect from the header region only |
| 3 | Account number grabbed a counterparty/card mask before the real one | One Amex account split into **three** phantom accounts (7443 / 6044 / 2073 instead of 6767) | Issuer patterns first, header-region priority |
| 4 | Amount taken as the last money token on a row | On balance-carrying layouts that's the *running balance* — a $50 transfer read as $1,197 (**transfers overstated 235%**) | Detect a balance column; take the amount by position |
| 5 | Combined statements: only the first account parsed | **$112,185 dropped** across one 4-month deal; June reported the smaller account and discarded the larger | Split into one record per account, assigning every line |
| 6 | `Ending balance` regex stopped at the first digit | Wrong or null on **20 of 71** files — Chase reported the *lowest daily balance* as the ending balance (off by $214,931) | Rewritten, tolerant of interleaved counts/dates |
| 7 | `recon` was `gross is not None` for 7 of 10 parsers | **30 statements reported "reconciled" having verified nothing** — a doctored statement would pass | Every parser now sums credits independently; honest 4-state label |
| 8 | Comerica gross required *both* electronic **and** paper deposits | A month with no paper deposits lost **$277,330** | `or`, not `and` |
| 9 | PNC control total never matched (wrapped label grid) | All 3 PNC statements produced **no data** | Positional grid parser |
| 10 | `avg_true_revenue` averaged account-*months*, not months | Southern Poultry understated **20%** ($529,765 vs $662,206); a 2-account deal would be off 50% | Aggregate per period, then average |
| 11 | Duplicate files counted twice | The repeated May statement double-counted that month | SHA-256 + soft (account, period, gross) dedupe |
| 12 | `_f()` stripped the minus sign | An overdrawn month (−$63.27) read as **+$63.27**; Comerica's −$745.30 vanished | Sign-preserving parser |
| 13 | `reconciled = all([])` → `True` | A submission with **zero** statements displayed the green "everything reconciles" badge | Tri-state: `reconciled` / `unreconciled` / `no_statements` |
| 14 | Credit keywords scanned the entire document | NSF *fee* summary rows and *pending* blocks were netted out of revenue (phantom $288 on PNC) | Slice to the deposits/credits section |
| 15 | `period_of` crashed on a DD/MM date | `IndexError` killed the whole run | Bounds-checked |
| 16 | Only the first application kept; extras became phantom statements | 4 of 5 app PDFs became fake `????` accounts and forced "unreconciled" | Applications always consumed, never parsed as statements |
| 17 | ADB missed `Average ledger balance:` (colon) | Blank on **every** BofA deal | Fixed |
| 18 | Chase negative days returned `None` when the balance *was* negative | "no negative days" and "unknown" were indistinguishable | Ledger-based count with a `known` flag |
| 19 | NSF counting matched disclosure prose | An Amex deal reported **160 NSFs** | Only dated rows or a printed count |
| 20 | Empty industry matched every lender's prohibited list | A deal with no application **declined 35 of 57 lenders** on a phantom match | Unknown industry can never conflict |

---

## Lender data — deep re-read of all 62 source PDFs

No cross-contamination remained (the earlier Amsterdam/Bitty mix-up is confirmed fixed).
The remaining issues were **missing** and **incomplete** criteria:

**High severity — would misroute deals, now fixed**
* **Merit BF** — California is an auto-decline and was missing entirely from no-fund states
* **Rapid Finance** — product-specific state exclusions absent (Loans: NJ/MT/NV/RI/VT/ND/SD; MCAs: CT/VA)
* **Wall** — Texas paused; per-industry TIB/FICO/revenue matrix (19 industries) and 1st-position-only limits captured
* **GFE, Capybara** — Puerto Rico missing; **eFinancialTree** — Texas / South Florida missing
* **Libertas** — its RBF product was mislabeled a Reverse Consolidation
* **Fundworks** — Trucking and Used Auto belong in *prohibited*, not restricted
* **IOU** — 2 prohibited industries missing from a 68-line list
* **Fyncap / Capital Domain** — 16-row higher-risk industry matrices had only 4 rows captured
* **Cobalt** — a third high-risk tier ($150k/2yr) was absent
* **Kalamata** — 600 FICO/1yr applies only to ≤12-month terms (675/4yr above that); SELECT's per-position revenue floors added
* **Credibly** — its state list applies to the WCL product only, not all products (was a blanket filter)
* **Greenbox** — two high-risk industry rows and the Canada tables added

**Normalization**
* All state values converted to two-letter codes (Lifetime and Ocean stored "Puerto Rico"/"Texas" as full names, which no code-based filter would ever match)
* `position_tag` field added to every lender for you to fill in
* NSF and negative-day limits confirmed as separate fields on all 92 products

---

## Result on the sample corpus

| | before | after |
|---|---|---|
| statements with a gross figure | 41 | **51** |
| genuinely tied to the bank's own total | 11 | **37** |
| falsely reported "reconciled" | 30 | **0** |
| exceptions | 0 | 0 |

Remaining 4 without a control total are month-to-date / activity exports — correctly
labelled `no_control_total` rather than guessed. One `mismatch` is a real $0-activity
account flagged for review.

---

## New in v1 (beyond fixes)

* **Lender matching wired in** — `/analyze` now returns Qualifies / Worth Submitting /
  Hail Mary / Declined with a per-criterion reason for every lender.
* **Real training flywheel** — `files` (extracted text), `statements` (queryable per
  account-month), `corrections` (field-level, append-only), plus `/stats`, `/replay`
  and a JSONL corpus export. Replay verified stable: re-parsing stored text reproduces
  stored results exactly.
* **Security** — bearer-token auth, 60 MB / 30-file caps, PDF magic-byte check, scoped
  CORS, no tracebacks leaked to clients.
* **Front end** — real upload progress, 15-minute timeout, correct non-JSON error
  handling, HTTPS auto-upgrade with a mixed-content warning, XSS escaping, per-statement
  detail table with inline correction saving.

---

# Fable pass (2026-08-06) — audit of Opus 5's build → engine 2.1.0

Two adversarial agents (code + lender-data vs the source PDFs' text) on top of a manual review.
**14 defects found and fixed, all regression-verified:**

**Wrong numbers (live)**
1. Negative-days fallback counted BofA's check register as negative days — a clean month reported **32–34**; now reads only real daily-balance ledgers / running-balance columns, deduped by date (BofA → 0, Profound MTD → its true 2).
2. NSF counter matched the letters "nsf" inside "Tra**nsf**ers" — clean Comerica months reported up to **11 NSFs**; word-boundaries fixed (→ 0).
3. Time-in-business was computed against a hardcoded "July 2026" — drifted stale monthly and TIB is a hard-decline criterion; now uses today's date.
4. Combined WF statements stopped splitting (regex `(\d{4})\b` can't match full account numbers) — the savings account **vanished** from reports; fixed and both accounts return, savings correctly netting to $0 true revenue.
5. ADB averaged account-months across different accounts; now sums per period (the business's total balance).
6. Chase "Card Purchase Return" credits counted as revenue (+$509 on one month); refund credits excluded once — and the latent double-subtraction in _chase/_wf/_online (rev − returns twice) corrected.

**Wrong lender routing (live)**
7. Industry synonyms collapsed every construction subtype into one tag — a fire-sprinkler contractor was HARD-declined by 9 lenders as "Home Builders"/"Roofing"; subtypes split (fire protection, roofing, specialty trades), generic "Construction" bans now soft cautions for specialty trades, position-qualified bans ("Construction (1st Position)") respect the deal's position. False declines → 0.
8. Veterinary/home-health tags separated from medical — a medical practice was declined under "Veterinary Offices" at a lender whose #1 preferred industry is Medical.
9. Position logic was dead code (null tags + a first-number regex) — now `positions_raw` from the guidelines is parsed ("2nd–8th", "Do not fund past 2nd", "First and second only") and per-position products are gated by the deal's position: Bizfund's 1st-position FICO-550 deal fell from a false QUALIFIES (via its 5th-position box) to hail-mary via its real 1st-position box; Ocean/Whitestone/Fuji "2nd+" rules now flag 1st-position deals.
10. Criteria-free lenders (Credibly's process-only PDF) qualified every deal as "meets all stated criteria"; now routed to Worth Submitting: "no machine-readable criteria — verify by hand."
11. Data: Idea Financial's non-profit ban promoted from prose; Fundworks NSF/neg "under 8" corrected to max 7.

**Plumbing**
12. Every scanned deal ran OCR **twice** (analyze + persistence re-extracted); analyze() now returns per-file records — half the server time, and duplicates no longer enter the training corpus twice.
13. Corrections were keyed by filename only — ambiguous for multi-account files; now keyed file+account+period. MTD exports no longer flip a whole deal to "unreconciled." Advance chips deduped across months. `/match` coerces string inputs ("$95k") instead of 500ing. Incomplete profiles (no application) are labeled instead of silently matching everything.
14. Amex incoming third-party wires are counted as revenue AND broken out (`wires` per statement + a flag) so underwriting sees the mix — pending Paulie's sign-off on the rule.

Regression: 67 statement segments across ~10 banks, **41 tie out transaction-by-transaction**, 0 exceptions, 0 falsely-reconciled; live API verified end-to-end (auth, corrections, byte-stable replay, matching) plus a clean browser run.

---

## Final change (Paulie's call, 2026-08-06): statements-only uploads

If a deal is uploaded **without a loan application**, the full statement breakdown still
runs — accounts, true revenue, ADB, negative days, NSFs, advances, per-statement detail,
all persisted to the training store — but **lender matching is skipped entirely** (no
matches, no deal profile) and a flag in Flags & Signals tells the rep to re-submit with
the application to get the lender list. Previously the deal matched anyway with an
"incomplete profile" warning; that guesswork is gone.

Verified live: statements-only → `matching_skipped: no_application`, no match card,
breakdown identical to the with-app run ($182,852 avg true, both accounts, reconciled),
submission persisted with `matcher_run=0`, replay still byte-stable (12 files, 0 changed);
with-app control run unchanged (Q43 / W12 / H2 / D0). Zero page errors in the browser.

---

## v2.2.0 (2026-08-06 evening) — access, speed, and the first feature set

**Access (Paulie: reps must never see config).** The URL/token bar is gone. First
visit shows a branded lock screen; the access code (API_TOKEN) is traded for a
180-day HttpOnly cookie via `/login` (HMAC-derived value — rotating the token
logs every device out instantly). An auto-login share link (`/#code=...`) unlocks
a device with zero typing and scrubs itself from the address bar. Bearer auth
still works for API tools. Wrong code delays 400ms to blunt brute force.

**Speed.** OCR pages now run CONCURRENTLY (tesseract subprocesses, page order
preserved) — verified byte-identical to the sequential output with a 2.6×
wall-clock speedup on a 7-page scanned Comerica statement. `OCR_WORKERS` env
tunes the pool. Deployment sized to Render Standard ($25/mo, Paulie's pick);
`WEB_WORKERS` env scales gunicorn if the instance is ever upgraded.

**Features (Paulie's picks).**
1. *Underwriter PDF one-pager* — `GET /submissions/<id>/onepager.pdf` renders a
   branded single page via reportlab; one-click button on the dashboard.
2. *Send-ready lender list* — per-tier "copy submission emails" (deduped,
   BCC-ready) + "copy deal summary" for the email body.
3. *Why-not matrix* — matcher now emits per-criterion `checks`
   (pass / fail / hard / caution / unknown / n-a with required-vs-actual) for
   every lender; collapsible 57×10 grid in the UI.

**Claude API fallback.** `ai_fallback.py` + an optional `ai_extract` hook in
`engine.analyze`. Fires ONLY when a file has no extractable text even after OCR,
or when every segment of a file fails reconciliation. AI reads are labeled,
never counted as verified, stored as `statement_ai`, excluded from replay.
Enabled by `ANTHROPIC_API_KEY`; model via `AI_FALLBACK_MODEL`.

---

## v2.3.0 (2026-08-06 night) — express lane + rep-facing language

**Express lane.** With `ANTHROPIC_API_KEY` set, SCANNED statements (garbled or
absent text layer) skip local OCR entirely and go straight to the Claude API —
30–60s instead of minutes on a 1-CPU box. Digital statements never touch it.
`AI_EXPRESS=0` reverts to fallback-only. The API also reports recurring
withdrawals + funder names so advance detection survives on scans; documents the
API identifies as applications fall back to the normal OCR path.

**Rep-facing language purge.** No AI/OCR/parser/API jargon anywhere reps look:
"needs review", "verified", "partial month"; merged missing-statement warnings;
descriptive advance lines with payee names. All honesty signals preserved.

Regression: no-hook corpus identical (23/8/1/3, 0 exceptions); digital deals
make 0 API calls even in express mode; live browser run clean, 43/12/2/0.

---

## v3.0 UI (2026-08-07) — the "Inspector" dashboard

Complete front-end rebuild on the H1-V2 mockup Paulie selected after three
rounds of clickable mockups: command bar (New Deal / Deal Vault / Stats),
per-account columns with Average + Total rows, click-a-month **Inspector** with
arrow-key walking and in-context correction fix boxes, Deal Cockpit with a
completeness meter, auto-generated Top Priorities, tiered lender matches
(Bullseye / Qualified / Worth a Shot / Hail Mary / Declined) with fit scores
derived from the matcher's per-criterion checks and rule-by-rule expansion,
clip-proof tooltips, themed drop-zone upload page, Deal Vault (reopens any
stored submission exactly as analyzed), and a live Stats view fed by /stats.
Backend unchanged except restored modules; no Full Send integration yet by
Paulie's instruction (the machine preps, a human always presses Send).

---

## v2.4.0 (2026-08-07) — identity resolution + state reader (Paulie's field reports)

**One account, one column.** Real deals (LSR Ltd 2, Chris Arruda) showed a single
account split across two columns because express-lane reads label banks freeform
("german american_bank" vs "german american"; "citizens" vs "Citizens Bank") and
sometimes mangle the last-4 ("98-6" for 9986). Every downstream symptom — phantom
"missing statements" alerts, alternating "—" months, skewed per-account averages,
duplicate bank rows in Stats — traced to that identity fragmentation. Fixes:
AI bank names canonicalized (+16-bank alias map), last-4 scrubbed to digits, a
merge pass unifies account columns sharing a last-4 (including truncated-suffix
matches like 986→9986 when months are disjoint), same-month duplicate reads keep
the stronger read, and materially disagreeing reads raise an explicit conflict
flag instead of silently splitting. Genuinely distinct accounts (different last-4s,
overlapping months) never merge — verified.

**State reader.** Deal 6's RI was on the address line only. parse_app now reads
states in layers (labeled code → labeled full name → 'City, ST zip' address line →
full name beside a zip); statements' mailing addresses + AI reads vote as a
fallback when the application yields nothing (marked state_source=statements);
the express-lane prompt now returns the business state and digits-only last-4s.

**Click-to-fill gap chips.** Missing state/FICO/industry/position render as
dashed ＋ chips in the deal header; the rep types the value, matching re-runs
instantly via /match, and the fix is stored as a correction.

## v2.5.0 (2026-08-10) — reliability over speed (Paulie's call after 3 runs → 3 totals)

**The problem.** Re-running the identical LSR deal three times returned three
different revenue totals ($324,319 / $258,663 / $275,722). Root cause: the
express lane sent scanned files straight to the API, and a model read is an
interpretation. Express-lane files also skipped every deterministic detector,
and the AI's freeform "advance companies" list went to the Alerts panel
unfiltered (Capital One card payments shown as MCA lenders; Mulligan twice).

**Fix 1 — deterministic-first.** AI_EXPRESS defaults OFF: every file runs
local OCR + the penny-accurate parser first; the API is strictly a fallback.
**Fix 2 — read cache.** Every API read stored keyed by
sha256(file):model:prompt_version (ai_reads table). Identical bytes always
return the identical stored answer.
**Fix 3 — self-audit.** The prompt demands components-first arithmetic; an
untied read is recomputed from its own components and labeled; a read with no
printed total to anchor it is labeled an estimate.
**Fix 4 — funder hygiene.** _clean_funders(): canonicalization (Mulligan
Funding Payments → mulligan funding, HIGHLANDHILLCAP → highland hill capital),
card/processor/payroll blocklist, unknowns to a "possible" bucket. FUNDERS
gains Highland Hill Capital and Avion Funding.
**Fix 5 — transfer-account detection everywhere.** Patterns for "TRANSFER FROM
PROMONTORY ICS ACCOUNT XXXX3699" / "ONLINE BANKING TRANSFER FROM 3755" styles;
the AI prompt returns transfer_counterparty_accounts.

Verified: 26/26 checks; corpus deterministic results unchanged; new transfer
patterns flag only genuine counterparty accounts; LSR sim recomputed to
$275,722 with ••3699/••3755 requested and clean funder list; 3-identical-uploads
cache test: one API call, three identical answers.

## v2.6.0 (2026-08-10) — rep-first numbers: the dashboard speaks in monthly deposits

The users are sales reps and managers deciding WHERE a deal goes, not
underwriters. The dashboard showed netted "true revenue" — a number that appears
nowhere on the statement (LSR April: statement prints $634,204, table showed
$330,290) — a trust tax on every deal. Changes (approved list): table cells +
Average/Total rows show the bank's PRINTED monthly totals; headline renamed
**Average Monthly Revenue** = average of printed totals; matching runs on that
number (fallback to net for pre-2.6 stored deals); new Alerts line totals
internal transfers in plain language; check column softened honestly
(control_total_only → "verified", AI reads → "auto-read", mismatch stays red);
Cockpit shows both numbers; one-pager shows "Monthly Deposits by Account" +
a transfers flag line; "New Deal" nav returns to the drop page. Engine adds
avg_gross_revenue, period_gross_totals, total_internal_transfers, per-account
avg_gross. "Copy for Full Send" proposed and explicitly deferred.

Verified: 45/45 checks; scope diff showed exactly 4 files changed with every
hunk on the approved list; live server deal1 gross $263,989 vs net $182,852,
matcher input = gross; UI helpers reproduce engine numbers exactly and pre-2.6
Vault deals compute the same gross client-side.

## v2.6.1 (2026-08-10) — full statements no longer mislabeled "partial month"

Chase cycles start where the prior one ended ("Feb 28 through Mar 31", "May 30
through Jun 30") and the old cross-month start-day>3 heuristic called them MTD.
Partial is now judged by WINDOW LENGTH (actual day span < 25), never month
alignment; online-banking exports ("Account History" / "Account Details"
headers) still read as partial info so a no-total portal dump can never flip a
deal to "unreconciled". Corpus census: 5 Chase-style full cycles -> full, 2
portal exports stay partial, 1 Amex web-portal export now correctly partial.
Verified on Paulie's actual PDFs: both parse as full months, tie out, count in
the average, ••9238 transfer account flagged. 45/45 regression passes.

## v2.6.2 (2026-08-10) — right-click delete in the Deal Vault

Right-clicking a Vault row shows an inline Delete/Keep confirm in the row
itself (no browser popups). Delete removes the deal AND all its stored training
rows (files, statements, corrections) via DELETE /submissions/<id> — a hard
delete by design, so junk/test runs stop polluting the Stats and the flywheel.
Verified live: deleted deal fully purged, sibling deal untouched, second delete
404s; 45/45 regression passes; UI JS node-checked.

## v3.0.0 (2026-08-10) — ONE pipeline: API-first reading + Summary-first UI (Paulie's call)

**Why.** Two reading systems ran in parallel: hand-built per-bank parsers
(penny-accurate, free, but a forever project — US Bank was the next of an
endless line of "next banks") and the API reader (universal, no templates).
Paulie's goals — every US bank supported within two weeks of the rep beta, and
an interface as legible as the original demo — are only reachable by collapsing
to one pipeline. The planned US Bank reader was cancelled as unnecessary.

**Backend.**
* analyze() rebuilt: flywheel text-cache first (sha256 lookup via db.get_text_by_hash
  — no file is ever extracted/OCR'd twice, by anyone); digital statements run the
  deterministic parser as the VERIFIER (tie-out ⇒ "verified", record stands,
  $0); every scan and every file the verifier rejects goes to the reader — IN
  PARALLEL (AI_WORKERS, default 4), with zero local OCR on scans; reader results
  remain fingerprint-cached (identical bytes ⇒ identical answers forever); if the
  reader declines a scan (e.g. a scanned application) or is unavailable, the old
  OCR path runs as fallback — the app never goes dark. AI_EXPRESS retired
  (the express lane is the architecture now); ai_express arg kept, ignored.
* No per-bank templates ever again: unknown banks work day one as "auto-read"
  with the self-audit, funder hygiene, and counterparty-account detection of
  v2.5.0 unchanged.

**UI.** Five tabs: New Deal · Summary · Analysis · Deal Vault · Stats.
Summary is the landing page after every analyze/Vault open — the original-demo
two-card layout (Deal Summary grid with click-to-fill gaps; Bank Statement
Analysis table: month/revenue/deposits/ADB/neg days + Average + verified-count
footer), a thin flags line (open advances, missing transfer accounts), a
lender-count breadcrumb ("N of 57 lenders qualify → Analysis"), and the
one-pager/copy/new-deal buttons. The Analysis tab holds the entire v2.6.2
dashboard UNCHANGED. Monthly table columns mirror Full Send's field order for
the future export (export itself deferred).

**Verified (grand replay, per Paulie's order).** 7/7 fixture deals byte-identical
old-engine vs new (every account-month: gross, net, method, partial); 68/68 real
uploaded PDFs identical old-vs-new on the deterministic path; 18/18 new-flow
tests (4 scans read in parallel in <2s with ZERO OCR calls; verified deals make
0 reader calls; weak files rescued, reader-failure keeps the honest flagged
read; scanned application routed via OCR fallback and parsed; text-cache hit
skips extraction entirely with identical results); 12/12 base regression
(corpus census still 23/14/1/3); live server: deal1 reconciled $263,989 / 45
qualify twice identically with the second run served from the text cache, USB
deal processes cleanly, one-pager renders, Vault intact; UI JS node-checked.

## v3.0.1 (2026-08-10) — double-click to edit any Summary field (Paulie's request)

Application typos happen ("$250" requested instead of "$250,000"). Every value in
the Deal Summary card — FICO, time in business, industry, state, requested,
position, entity — is now double-click editable inline. Smart parsing: "$250,000"
/ "250k" / "1.5m" for money; "14y 6m" / "3.5y" / "176" for time in business;
Enter/blur saves, Esc cancels. Each edit is stored as a correction (trains the
reader), lender matching re-runs with the fixed profile, and both Summary and
Analysis re-render in place. Empty-field single-click gap chips unchanged.
Verified: 9/9 parser cases (node, testing the shipped code verbatim), UI JS
node-checked, 12/12 base + 18/18 v3 regression re-pass.

## v3.1.0 (2026-08-10) — the Position panel: "what's on the books?" instead of a number

Reps don't know "position" — they know what advances are open. Clicking the
Position field on the Summary now opens an inline panel (no browser popups)
PRE-FILLED from the reader's detections: each recurring pull becomes a draft row
(amount + cadence guessed from pull frequency: ≥12/mo daily, ≥2.5/mo weekly,
else monthly — the raw "detected: $X pulled N×" count shown so the rep can
judge), named funders attached in order, unknown pulls left blank for the rep to
name (type-ahead against the 30-funder list, free text allowed). Fields per row:
funder / payment / frequency (daily·weekly·monthly) / current balance (optional,
stored now for future consolidation-lender matching). Position derives live from
the row count ("→ this deal is 3rd position") with a manual override.

Save stores the advance schedule on the deal, shows it in the Summary card
("2 open — Mulligan $729/mo · …"), the copy-summary text, and the one-pager
("Open advances (rep-confirmed): …"); posts corrections for deal.advances and
deal.position — each confirmed row ties a detected amount to a named funder and
cadence, the labeled data that trains the recurring-pull reader, including
funders not yet on the list; and re-runs lender matching with the new position
via the existing machinery. Click the position value any time to reopen and edit.

Verified: 9/9 panel-logic cases (node, testing the shipped code verbatim —
prefill mapping, cadence guesses, ordinals, saved-rows precedence); UI JS
node-checked; 12/12 base + 18/18 v3 regression re-pass; one-pager renders with
the new flag line.

## v3.1.1 (2026-08-10) — wires itemized in Alerts + money-market transfer accounts (Paulie's field report, First Choice NW Construction)

**Missed transfer accounts.** Chase prints "Online Transfer From Mma ...5419" —
the transfer patterns knew Chk/Sav/Acct but not money-market codes, so ••5419
and ••7271 were never requested. Pattern now covers chk/sav/sv/acct/mma/mmk/mm/cd;
the reader prompt gains the Mma example. Corpus audit: zero false positives
introduced. The real deal now flags ••4078, ••5419, ••7271, ••8596.

**Wires itemized with sender, amount, date.** New _wires_detail detector reads
the DEPOSITS side only (Chase *start* blocks / credit sections): every incoming
wire (Fedwire "B/O:" sender, trailing City-ST stripped) is itemized, and ACH
credits are included when the sender reads like an advance company. Result field
wires_detail -> Alerts now show "Incoming wires/direct credits: <name> <amt> on
<date> · …" so each is quickly verifiable against the PDF — and when the sender
is a KNOWN FUNDER, a dedicated warning fires: "<Funder> sent $X on <date> —
reads like an advance being funded into the account · confirm in the Position
panel." The reader prompt gains incoming_wires (PROMPT_VERSION 4 — cached reads
refresh once). One-pager carries the same itemization. FUNDERS list gains Fox
Funding, Funding Metrics, Expansion Capital, and the Headwaycapital variant.

Found on the real deal: THREE advances funded — Headway $3,500 (07/10, plus
$8,000/$1,000/$4,500 in Apr–May), Fox Funding $23,705 (07/13), and a $38,405
Fedwire from Funding Metrics (07/13) — none previously surfaced. Verified:
10/10 real-deal checks, 12/12 base + 18/18 v3 regression, corpus transfer-flag
audit clean, UI JS node-checked.

## v3.5.0 (2026-08-14) — the placement-engine release (Paulie's reframe: "less verifying line by line, more carbon copying what's printed")

**Why.** PenAir statements — fully digital, 300+ rows — sat behind the pull
gate for 10+ minutes and failed, while a correct free table existed in
milliseconds: the verification-as-gate design forced the expensive read exactly
when the cheap one had the goods. Verification is now a whisper, never a gate.

**Carbon-copy-first.** Digital statements always show their table instantly —
served whenever rows exist and signs are knowable (printed balances, real
sections, or a tie). "✓ matches the bank's printed total" appears only when it
does; a definitively-off ledger becomes ONE quiet amber line in Alerts ("don't
quite add up — worth a glance"), never a red banner, never "edited statement".
The pull gate survives only for scans and signless portal exports (his call:
"leave the Pull Transaction button alone as a failsafe").

**ADB reliably everywhere.** Enrichment no longer requires a verified month:
any table with printed balances yields computed ADB + negative days; pulls now
PERSIST their computed stats into the stored deal (Summary fills in after one
pull). And every month's ADB cell is double-click editable ("Users should be
able to edit ADB's in manually") — months only, the Average stays computed.

**Recurring Transactions (replaces assumption-y advance alerts).** New Analysis
card: every recurring counterparty grouped across months — avg amount,
frequency, month-by-month grid, last seen, ACTIVE vs STOPPED — with MCA Debt /
Not MCA marks (stored per deal), marked rows feeding the Position panel, and
right-click "Add Lender to Database" (learned rule, effective next analyze,
removable in Stats → Training). The alert header is now "Recurring payments to
review" and only asserts when a KNOWN funder pulled in the latest month —
stopped pulls never masquerade as current advances again.

**Reader on Sonnet 5.** Default model claude-sonnet-5 (env-overridable; ~1/3
cheaper list price, far larger output ceiling); long statements chunk into
≤6-page pieces read in parallel and merged (pypdf added) — a 19-page scan is
now ~a minute, not ten, and truncation retries per chunk instead of dying whole.

**UI smoothness.** Root cause of blank tabs found and fixed (nav side effects
wiped live view DOM); views now persist and switches only toggle visibility.
Logo/magnifying glass = home (open deal's Summary, else New Deal). To-do checks
persist per deal (locally + in the flywheel, so they survive devices);
Transactions tab remembers the selected statement per deal.

**Verified.** 317 checks green across 6 suites (98 new), incl. a
PenAir-layout synthetic (served unverified, signs balance-corrected, ADB
computed), the US Bank signless export still gating, recurring
grouping/marks/active-vs-stopped/learned-tagging, pull persistence, chunk
merging; replay vs v3.1.1 over all 7 fixture deals — revenue/recon/gross/
matching identical, enrichment-only diffs sanctioned; 42/42 browser checks
(tab round-trips, home, todo persistence, quiet line, recurring card, ADB
edits, zero page errors); live smoke on deal1 (numbers unchanged, OnDeck
weekly pulls active across 4 months in the new table, WF table served
verified, 137 rows). Real PenAir/X1 PDFs were purged from chat before this
build — layout-faithful synthetics used; re-verify on the real files when
re-attached.

## v3.5.1 (2026-08-14) — HOTFIX: every pull failing ("could not read this statement")

**Root cause (reproduced exactly).** v3.5.0 raised the reader's output ceiling
16k → 32k but kept a plain (non-streaming) call. Above ~21k the SDK refuses to
run at all — it raises "Streaming is required for operations that may take
longer than 10 minutes" CLIENT-SIDE, before any request is made — so every
pull on every deal died instantly and the UI showed "could not read this
statement — try again" (Paulie's live report: "failing on every deal saved in
the vault"). Nothing was wrong with the deals, the model, the key, or the
network; the call never left the box.

**Fix.** The transaction reader now STREAMS (stream + get_final_message —
identical message shape, no other behavior change; truncation retry and chunk
merging untouched). Verified with a faked SDK that reproduces the refusal at
32k: the old path provably dies, the new path returns rows end-to-end through
postprocess. Month-summary reads (1,200-token outputs) were never affected.

**Also.** Sentinel test added so an output-ceiling bump can never silently
reintroduce a non-streaming long call. Full regression 317 green.

Known open items (not in this hotfix, by design): the Recurring Transactions
card moves from Analysis to a Statements|Recurring toggle in the Transactions
tab (his call — "the Analysis tab is already way too cluttered"), and the
credit-union MTD export from his screenshot should SERVE instantly rather than
gate (needs the real file to fix the layout).

## v3.6.0 (2026-08-14) — Home dashboard + Transactions Overview (both approved as clickable mockups: "good to go, let her rip")

**Home — the new front door.** Clicking the logo or "Deal Matcher" lands on the
rep's own dashboard: greeting + quick stats (active deals, deals this week, avg
monthly revenue, avg lenders qualifying), the ACTIVE DEALS widget (row → that
deal's Summary; header → full-page list; status pills derived from real flags —
position unset / missing statements / needs a deeper read / ready to send;
right-click → Mark done, which archives the deal to the Vault; the Vault gains a
'done' pill and right-click Restore to Active), MY TO-DOS aggregated across
active deals (same persistence, labeled by business, click-through), NEEDS
ATTENTION (missing statements, unset positions, pending deeper reads), and
RECENT ACTIVITY (deals analyzed, corrections, notes, marks, taught rules — in
plain language). Backend: GET /home aggregation (db.home_data), POST
/submissions/<sid>/archive, archived column added via guarded ALTER (no
migration risk). Built deliberately so by-rep credentials later make this page
"your deals" per rep with zero redesign; the Master Admin Dashboard comes
separately.

**Transactions Overview.** The Transactions tab now opens on a widget dashboard
(the approved v2 mockup): ↻ Recurring Transactions (moved OUT of Analysis —
"the Analysis tab is already way too cluttered" — full marks/right-click/Add
Lender intact), 📊 Monthly Cash Flow (in/out/net/ADB/neg days per month), 📄
Statements Overview (magnifying-glass mark + ••last4, bank names removed per
Paulie), 💠 Largest Movements (top movements across loaded tables, click-through
to the exact row), and 🔍 deal-wide search. Every widget opens its full page
with ← Overview. Analysis keeps only the one-line "Recurring payments to
review →" alert, which now jumps here.

**Wright-Patt-style exports now SERVE instantly.** The itemizer learned
month-name dates ("Aug 13, 2026"), wrapped multi-line rows (description above,
trace lines below), Pending/Posted sections (pending tagged, '-' balances =
none), and — the key — printed +/− signs count as known signs, so these
layouts hit the table with zero reader cost. Found during build: the
balance-delta sign proof was FLIPPING correct printed signs on newest-first
layouts — now gated off when the file prints its own signs. The signless US
Bank portal export still gates to Pull, as decided.

**Pull tuning.** Short documents (≤4 pages) request a smaller read, cutting
the wait; long statements keep the chunked parallel reads. Streaming always
(the v3.5.1 sentinel enforces it).

**Verified.** 391 checks green across 7 suites (74 new: Wright-Patt synthetic
served with correct signs + pending tags, month-name chain parsing, max-tokens
choice, /home shapes incl. archived exclusion + attention/activity derivation,
archive round-trip); replay vs v3.1.1 over all 7 fixture deals identical
outside sanctioned enrichment; 63/63 browser checks (Home flows, Mark
done/Restore, all 84 tab-pair round-trips non-blank, Overview widgets + full
pages, magnifying glasses + no bank names, recurring marks + Add Lender,
largest-movements jump, search hand-off, Analysis card removed + alert kept),
zero page errors; live smoke: engine 3.6.0, deal1 numbers unchanged
($263,989 / $182,852), /home serves the seeded deal with flags + attention,
archive → active list empties → restore returns it.

---

## v3.7.1 — "Carbon Copy", corpus-hardened (2026-08-15)

Built and verified against **218 real deal packets** (99 application+statement packets,
119 statements-only held out) — 792 statements, no API calls, $0 to grade.

### The principle
Publish only what the bank's own statement proves. Where it can't be proven, say so
honestly and offer Pull Transactions — never a guessed number. (Paulie, 2026-08-14:
"it does not have to be picture perfect ... as long as it's accurate most of the time.")

### What changed since v3.7.0
* **Periods** — many new layouts (month-name/numeric ranges, labeled begin/end, Spanish,
  two-line label tables, column layouts); dominant-month relabeling; glued-year guard;
  notice-date rejection (a Citi wire notice was swapping Jan/Feb); ledger inference as a
  last resort; and a merge guard so an undated statement can never delete another month.
  Deals reaching 3 months: 72/100 -> 96/100 (main), 103/118 -> 106/118 (holdout).
* **Applications** — structural detection (any form, not just Gotham), shifted-glyph
  label repair, page-1 OCR triage, multi-form merge, cross-line field reader.
  Detected 86/101 -> 101/101, with 0 statements ever misread as an application.
* **Summary box** — prefix cells, component labels, withdrawals synthesis, columnar
  boxes, phantom-box suppression, and validate_box (identity ok|off|untestable).
  Boxes found 168 -> 228+; boxes passing their own arithmetic 43 -> 156.
  box_credit_total() publishes what a box PROVES (deposits + other credits + interest),
  which fixed six-figure understatements (feel good shop $5,629 -> $443,800.96).
* **Transaction signs** — cell-based column grammar (incl. reversed and Spanish
  layouts), flip support, decorated banners, orphan-row incompleteness guard, and a
  box-contradiction guard: a table that disagrees with the bank's printed totals is
  never presented as verified.
* **Revenue integrity** — evidence-tiered gross (printed_tieout > printed_box_confirmed
  > printed > box_reconciled > proven_itemization); recon_sum/true can no longer back a
  headline; months_in_average now counts BACKED months; revenue_gaps[] names what
  couldn't be read; avg_gross_revenue is None rather than fabricated. Unbacked averages:
  13 -> 0 on both corpora.
* **Business names** — address-block reader (the name sits above the street and the
  City ST ZIP line), DBA carried, company preferred over owner, deterministic vote.
  Main 54 -> 93 exact; holdout 53 -> 106 exact, missing 42 -> 4.
* **Honest UI** — "needs a look" cells with a Pull Transactions link, honest headline,
  per-account revenue, cross-entity conflict warning, one-pager prints dashes not $0,
  lenders never matched off unverified revenue.
* **Performance** — ACCT_BREAK backtracking fixed: worst file 3.0s -> 0.05s; full
  100-deal corpus 156s -> 26s.

### Verification
243 engine tests + 104 API tests green. Two independent adversarial audits; every
defect they proved is fixed (Huntington component line, credit-union check register,
whole-document credit fallback, inert box-trust gate, swapped months, column-table
contradiction exemption). Regression-gated against both corpora on every change.
