# BUILD — v3.7.2 "Carbon Copy", corpus-hardened + field-audited (2026-08-15)

The design of record for the current engine. Written after the build, from what the
code actually does and what 218 real deals proved about it.

---

## 1. The principle

Deal Matcher is a **placement engine, not an underwriter** (Paulie, 2026-08-14):

> "It's supposed to be a carbon copy... Printed as the bank prints it. The summary, the
> by-month averages, totals, balances etc. were all supposed to be as they are printed on
> the respective bank statement... It's not our job to underwrite."

and, on what to do when a document defeats us:

> "It does not have to be picture perfect, it's okay to have the Pull Transactions as a
> fallback, and to honestly report that you couldn't read the PDF etc. — as long as it's
> accurate most of the time it's okay."

Those two sentences are the whole specification:

1. **Copy what the bank prints.** The statement's own printed summary block is the month.
2. **Never publish a figure the document doesn't back.** An honest gap plus the Pull
   Transactions fallback beats a confident wrong number, every time.

Everything below is machinery in service of those two rules.

---

## 2. What the engine reads, in order of trust

### 2.1 The printed summary box — the source of truth
`read_summary_box(text)` finds the block every bank prints: beginning balance, total
deposits/credits (and the components some banks split them into — other credits,
electronic credits, interest), total withdrawals/debits (and its components — checks,
electronic, ATM, card, service charges), ending balance, average balance.

Layouts handled: label-first (`Deposits / Misc Credits  3  276,226.39`), prefix cells
(a date column left of the label, `Plus`/`Less` operators, Truist's glued
`Yournewbalance as of10/31/2025`), count columns between label and amount, and
**columnar** boxes where the labels are one row and the figures the next (Wells Fargo,
PNC's wrapped two-line header, credit unions).

`validate_box()` then checks the box against **itself**:

    beginning + credits − debits − charges == ending      (within box_tolerance)

`box_tolerance` = 2 basis points of the box's own volume, floor $0.05, cap $250 — the
gap between genuine structural failures (all ≥ 20 bp in the corpus) and immaterial
rounding (all ≤ 1.4 bp). The verdict is stored on the box as `identity` ∈
`ok | off | untestable`, with `residual` and the `combo` of components that balanced.

**A box that fails its own arithmetic may not supply balances.** `box_trusted()` gates
`_begbal` / `_endbal` / `_adb`; `box_field_blocked()` stops the older regex path from
re-reading the very figure the box just failed on. Its deposits total may still serve as
a cross-check — a number the itemization can be compared against — but never as a
published balance.

Nine boxes in 218 deals fail identity. Every one is off by a round thousand
(±$2,000, ±$3,000) — that is the signature of a doctored statement, not a parser bug, and
the engine surfaces it rather than "fixing" it.

### 2.2 What a box *proves* vs the bucket labelled "Deposits"
`box_credit_total(b)` returns the total credits the box proves, using `validate_box`'s own
combo as the authority (a component not in the combo is already inside `deposits_total`;
adding it would invent revenue). This is the difference between publishing $5,629 and
$443,800.96 on the same statement — a real defect caught by audit on `feel good shop`.

`control_total()` consults, in order: a trusted box → `CTRL` patterns (the bank's printed
"Total deposits and additions"-style lines, plus `Credits (+)`, `N Deposits = $X`,
`Depósitos/Créditos`, `Ending totals`, `Total Deposits/Credits:`) → `CTRL_MULTI` (layouts
that print one total per share/sub-account, summed) → component totals when the summary's
own identity proves them → legacy per-bank cases (Comerica electronic+paper) last.
Ordering is load-bearing: a component line must never outrank a printed grand total.

### 2.3 The transaction table — a carbon copy that must reconcile
`itemize_transactions()` copies the rows. **Signs come from the bank, not from guesswork**,
in descending order of evidence, recorded as `sign_mode`:

| mode | meaning |
|---|---|
| `columns` | the bank prints separate Deposits / Withdrawals columns; the amount's column decides its sign (header grammar is cell-based, so reversed order, singular labels, split headers and Spanish `Depósitos/Retiros` all work) |
| `printed` | the file prints its own minus signs (≥3 explicit negatives) |
| `balance` | the running-balance movement proves each row |
| `sections` | rows inherit the section header above them — a **guess** |
| `unproven` | nothing above applies |

`box_reconciled` is True only when the copied rows tie the printed box. `sign_known_frac`
counts only rows whose sign came from real evidence.

**The contradiction guard:** when a trusted box exists and the table disagrees with it
beyond tolerance, the table is demoted (`sign_mode='unproven'`, `sign_known_frac=0`,
`box_contradiction` recorded) and a credit-side contradiction forces `proven=False`. A
column-signed table is held to the same standard when the box validates. 129 tables in
the corpus silently disagreed with their own statement before this existed.

Statement lines (`Beginning Balance`, `Ending Balance`, `Balance as of`, daily-balance
sections) are never transactions — they anchor the chain and are excluded from totals.
An `orphan_money` guard flags tables whose rows are visibly incomplete (wrapped layouts
where amounts float free of their descriptions).

### 2.4 Revenue — evidence tiers
`_gval(m)` returns `(value, tier)` and refuses to invent:

    printed_tieout          the bank's printed total, and our rows tie it
    printed_box_confirmed   the printed total, corroborated by a box that passes identity
    printed                 the bank's printed total
    box_reconciled          our itemization ties the printed box
    proven_itemization      column/printed-signed rows, proven

`recon_sum` (our own scan) and `true` can **never** back a headline on their own — that
path produced a 22.8x overstatement. `months_in_average` counts backed months only;
`avg_gross_revenue` is `None` when nothing is backed. Whatever couldn't be read is named
in `revenue_gaps[]` with a reason and what the rep should do.

`credit_lines()` has a whole-document fallback for files with no recognisable credit
section; when it fires, `credit_section_found=False` is recorded and the result may not
become revenue unless it independently ties the printed total.

### 2.5 Periods
`period_of()` reads the statement's own period: month-name and numeric ranges, labeled
begin/end pairs, Spanish dates, two-line label tables, `STATEMENT PERIOD` columns, box
dates. Then:

* `_dominant_month()` labels a cycle by the calendar month holding most of its days —
  a 9/01→10/01 cycle is September, not October (this collision silently deleted months).
* `_yr()` survives glued years (`202025`).
* Notice prose is rejected: "Effective February 28, 2025, Citi's wire transfer service…"
  is not a statement period. Where only a weak branch answered, the statement's own ledger
  (`infer_period_from_rows`) overrules it.
* `period_confidence` ∈ `labeled | weak | inferred` rides on every month.
* `_merge_same_last4()` never buckets two *different files* together just because neither
  could be dated — that guard is what stopped three statements collapsing into one.
* A month with a readable gross but no readable period is **kept** (`undated_months`),
  never silently dropped, and `reconciliation_status` can't read "reconciled" while
  revenue was discarded.

### 2.6 Applications
`is_application()` scores structural signals (legal/company name, EIN, FICO, ownership,
DOB, signature/authorization blocks, application titles, checkbox rows) and requires the
document to *not* look like a statement (`looks_like_statement()`: dated rows, control
total, summary box, bank identity markers). Filename is a last-resort tiebreaker only
after content has already excluded a statement — it can never delete a month.

`repair_shifted_labels()` decodes forms whose label glyphs are offset by a constant
(a real Bridge Financial template prints `%XVLQHVV/HJDO1DPH` for "Business Legal Name"
while the typed values are clean). `parse_app()` reads label/value pairs across cells and
lines, so flattened AcroForms extract. Multiple forms in one packet merge.

A file that is neither application nor statement becomes `unclassified_document` — it can
never become a phantom month.

### 2.7 Business name
The customer's name is **structural**: the line directly above the street address and the
`City, ST ZIP` line. `business_from_statement()` walks the address block, rejects bank
return-addresses, mail-sort codes, marketing and nav text, and returns `(legal, dba)`.
`choose_business()` prefers the application's legal name, falls back to a deterministic
majority vote across statements (tie-break: entity suffix, then length, then
lexicographic), keeps the other spelling as `business_alias`, and prefers the company over
an owner's personal name.

### 2.8 Deal-level integrity
* `multi_account` + `account_revenue[]` — per-account figures instead of a silent sum.
* `account_conflict` — the statements print different businesses; no headline until a
  human resolves it (`_same_biz` is prefix-tolerant so a field-truncated name isn't a
  false alarm).
* `revenue_window_months = 4` per account; older months ship as `revenue_history[]`.
* Sweep/transfer accounts are labelled and kept out of the headline.
* Duplicate files dedupe by content hash.

---

## 3. The app layer

* `/analyze` blanks unverified revenue **before** lender matching — lenders are never
  matched off a number the screen is suppressing.
* `/submissions/<id>/transactions` serves honest mode: rows shown as printed, totals from
  the bank's summary, an amber "as printed" badge, and no verified claim. A table that
  contradicts a trusted box can't be cached as verified (the cache write in `/recurring`
  is guarded too — it runs first and used to poison the cache).
* `/submissions/<id>/edits` — instant-save rep edits (position, UI prefs); ADB edits fold
  back on read so they survive a refresh.
* The one-pager prints `—`, never a fabricated `$0`, and won't claim "every statement ties"
  on a page with gaps.
* Home's aggregate revenue counts backed deals only.

## 4. The UI

Layout, tabs and navigation are unchanged from v3.6.0 by explicit instruction. What's new
is honesty, in the rep's language — never "tier", "box", "OCR", "parser" or "AI":

* a month that can't be verified reads **"needs a look"** with a Pull Transactions link;
* no verified months → **"not enough verified months"**, not `$0`;
* a quiet indicator of how each figure was established ("matches the bank's printed total");
* per-account revenue when a deal has several accounts, and a plain warning when the
  statements look like different businesses;
* URL carries deal + tab, so refresh returns you where you were.

---

## 5. How it's verified

Two corpora of real deals, graded with no API calls ($0 per run):

| | packets (99 deals) | held out (119 deals) |
|---|---|---|
| statements | 301 | 491 |
| deals reaching 3 months | 96 | 106 |
| business name exact | 93 | 106 |
| unbacked averages | 0 | 0 |
| hard errors | 0 | 0 |

The held-out corpus was staged **after** the fixes were designed and was never used to
tune them — it is the honest measure. Ground truth is what each statement itself prints;
the deal spreadsheet's revenue column was tried and discarded as unreliable.

Tooling (in `/home/claude/corpus/`, not shipped): `textcache.py`, `rescore.py`,
`diff_report.py` (regression gate, non-zero exit on any deal that got worse),
`holdout_metrics.py`.

Tests: `test_v37_engine.py` (243) + `test_v37_api.py` (104), all green. Every fix in this
build has a test bound to the real file that motivated it.

Two independent adversarial audits attacked this build; every defect they proved is fixed
— Huntington component lines published as gross, a credit-union check register matching a
BMO pattern, the whole-document credit fallback, an inert box-trust gate, swapped months
from notice dates, and column tables exempt from the contradiction guard.

---

## 6. Known limits (deliberate, not hidden)

* ~26 of 118 held-out deals publish no headline average — their statements print no total
  we can verify. They report honest gaps and offer Pull Transactions.
* A few layouts remain unread: Fulton's wrapped summary grid, some image-only scans
  without the reader enabled, one statement whose rows genuinely don't tie its own box.
* 4 held-out deals get no business name; 3 get it wrong.
* Nine boxes fail their own arithmetic by round thousands — surfaced, not silently used.
* Industry and time-in-business come from the application only; a statements-only upload
  has neither.

## 7. Not touched in this build

`matcher.py` and `lenders.json` — lender matching is unchanged by design, so this build's
risk is confined to reading. `ai_fallback.py` is unchanged; the reader stays a fallback
for scans and rescues, gated by the same honesty rules.

---

## 8. v3.7.2 — what the field walkthrough and audit changed

v3.7.1 was measured in aggregate (218 deals, two corpora) and looked clean. Then twelve
real deals were pushed through the running app and every published figure was compared to
what its statement prints. Aggregates hid twelve defects, each a single-deal shape. All
are fixed; each has a test bound to the real file that exposed it. Corrections to the
sections above are marked.

### Wrong figures (the failure mode that matters)
* **Multi-bucket credit sides.** §2.2 amended: whatever the ladder returns, a value equal
  to ONE component of a multi-total credit side is replaced by their sum. Comerica prints
  `Electronic deposits` and `Paper deposits` as separate totals; publishing one understated
  6 of 7 months (April $465,118 vs $613,364 printed). A printed GRAND total never equals a
  component, so the Huntington/Fleming ordering rule is untouched.
* **Sweep accounts.** §2.8 was aspirational, not true, in v3.7.1: the rule required a
  transfer in every month, and one month's $1.19 of interest kept a zero-revenue account in
  the headline (deal1 $263,988.67 vs $199,637.24 — 32% over). Now: excluded when `true == 0`
  in every full month AND credits are >=99% transfers/returns/interest. `avg_true_revenue`
  is unchanged by the fix, which is the proof nothing real left the headline.
  New key `headline_exclusions[]`.
* **Masked inter-account transfers.** `TRANSFER_RE` knew `chk|sav|acct` but not the masked
  forms banks actually print — `Transfer from XXX4673 to XXX66 02` (M&T),
  `Transfer from x6196 to x7891` (community). A deal's own money read as revenue (SKHardin
  8.4% over; one month 100% internal). A bare "transfer from <name>" still does NOT match —
  third-party payers stay revenue.
* **Percentages are not money.** `1.30%` printed beside `Ending Balance as of 04/30/2026
  $12,852.20` was read as the ending balance. Consequence was worse than the wrong number:
  three healthy statements failed their own identity and got the doctored-statement
  treatment. A box balance may now be repaired to another token on the same line ONLY when
  that makes the box's identity tie — proof, never a magnitude guess.
* **Identifier-shaped digit runs.** An application published `requested $45,304`, read out
  of the DocuSign hash `F45304B4BB2D4D3`. A published money field must now carry a currency
  marker, thousands separators or cents, and may not come from a token touching letters or
  `#`. `entity` is a closed list (LLC / Corporation / Sole Prop / Partnership / LP / PC /
  Trust) or empty — "Restaurant" belongs in `industry`.
* **Deposit counts.** §2.4 amended: when the credit section can't be read end to end, the
  month publishes the bank's PRINTED count — and only when the amount beside it equals the
  gross we publish, so the debit side's count can never be adopted. `deposits_rows`,
  `deposits_printed` and `deposits_source` ride alongside; nothing is masked.

### Silent loss (the second unacceptable failure)
* **Multi-period files.** §2.5 extended twice. v3.7.2 splits one PDF holding several
  statements into real months (PNC: 1 month -> 3, deal headline none -> $195,494.76). The
  first cut only recognised two period grammars, leaving amex / community / southern /
  wells_fargo / generic blind — a merged Southern Poultry upload read March as $1,769,431
  instead of $20,504, and a merged Wells Fargo upload lost April entirely. The trigger is
  now also structural: more printed summary boxes than accounts means more cycles than one.
  Each slice must carry its own printed control total and date to a distinct month, or the
  cycles are named in `unread_periods[]` + `revenue_gaps[]`. Zero single-period files split
  across 111 fixture texts and 41 real PDFs.
* **Accounts listed but not read.** A `Summary of Accounts` block naming a loan account
  (`XXXXXX1818 COMMERCIAL LOAN`) produced nothing anywhere in the payload. Now named in
  `ignored_accounts[]` with a rep-facing reason; it never becomes a revenue account.

### Deals wrongly blocked from publishing
* **Junk strings passing as business names.** §2.7 amended: a name made only of month or
  weekday words ("Jan Feb Mar Apr May Jun Jul" — a scanned chart axis), a label echo
  ("Work Phone: Cell Phone: Fax"), or an OCR'd USPS mail barcode
  ("Weve becsdadacU Devedandalalsl") is not a business name. Each of these had triggered
  `account_conflict` and suppressed an otherwise clean deal's headline (El Torro
  $160,019.91; the Comerica deal $551,709.41). `account_conflict` now requires a credible
  name on BOTH sides and evidence on the account (a printed last-4, a printed total, or a
  ledger). Refused reads surface in `name_reads_ignored[]`; evidence-less accounts in
  `ignored_accounts[]`.
* **Non-deterministic voting.** §2.7's "deterministic majority vote" was true only of
  `choose_business()`. The per-account name, bank-label and state votes used
  `max(set(...), key=count)`, so a tie resolved by hash order — the same deal could return a
  different name, and therefore show or hide its headline, between runs. All votes now use
  `_plurality`/`_name_rank` (count, entity suffix, length, lexicographic). Verified
  byte-identical under PYTHONHASHSEED 0/1/7/42.

### Verification
418 tests (314 engine + 104 API), all green; every fix has a test on the real file that
exposed it. The test suites now locate the app relative to themselves, so they run from the
deploy directory. Audit lanes covering wrong numbers and silent loss ran to completion;
lanes covering fix-interaction and a deployment dry-run on an existing database were NOT
run — the residual known risk in this build.

### New payload keys (v3.7.2)
`headline_exclusions[]`, `ignored_accounts[]` (with `listed_name`), `name_reads_ignored[]`,
`multi_period_files[]`, `unread_periods[]`, `split_statement`, `deposit_count_sources[]`;
month-level `period_slice`, `deposits_rows`, `deposits_printed`, `deposits_source`;
box-level `repaired_field`.

## 9. v3.7.3 — Chase-portal day grouping + six audit items (summary)

Shipped 2026-08-18 (documented in that build's delivery notes): day-grouped
Chase-portal exports (date printed once per day-group; undated continuation
rows inherit the day, pending rows excluded), dotted-mask account numbers
("BUS COMPLETE CHK (...8005)"), row-date period inference for portal prints,
sweep-note coverage entries no longer render as "statements missing",
three-way dismiss labels on recurring cards, deposit-count debit-side
adoption guard, invisible-imb name artifact suppression, 00_ filename-prefix
leak fixes, "engine" wording removed from rep-facing text.
DET_ITEMIZER_VERSION 5 → 6.

## 10. v3.7.4 — "getting ADB right" (Paulie 2026-08-18: "Blank too often")

Audit first (claude/adb-audit-2026-08-18.md): of 776 corpus statements only
~51% published an average daily balance. Root causes, both reproduced on the
deployed build from Paulie's two example deals, then fixed:

**a. Daily-balance-table ADB (`daily_table_stats`, the big one).** Banks that
print no average often print the entire day-by-day balance table. The reader
already parsed those tables to count negative days; it now averages them —
the bank's own numbers, carried forward over quiet days, spanning the
statement period. Works across layouts: Chase's marked DAILY ENDING BALANCE
block, community "Daily Balances" multi-column grids (Southern, PNC "Ledger
balance" heads, BofA "Daily ledger balances"), and REVERSED grids that print
"Balance Date" (Amex-online/REGCHK cores). Trust rule, same spirit as the
summary-box identity: the table's last balance must tie the statement's
printed ending balance (or "Current/Present balance" for cores that label it
that way) within $0.02, or the figure stays blank. Span honesty: balances
persist, so quiet/trailing days carry forward through month-end; days BEFORE
the first entry are only filled from a printed beginning balance (or when the
first entry sits in the first 5 days); a mid-month split cycle (BofA Jan
17-31) is averaged over its own days, never padded. Months served this way
carry `adb_source='daily_table'` (and `neg_days_source` when the table also
settles negative days); the UI labels them "average of the bank's printed
daily balances". Corpus: +205 statements served by this path.

**b. Case-sensitivity bug in the daily-section reader (also negative days).**
The section reader's all-caps stop sentinel ran case-insensitive, so it
matched the section's own lowercase column header ("Date  Balance  Date
Balance") and stopped before reading a single row — community-bank sections
contributed nothing, and `negative_days` reported 0-known even when printed
balances went negative (Breakers Plus −$2,335.79). Sentinel now matches
actual capitals only. This corrects negative-day counts on those layouts.

**c. "Cleared Checks" box component (the Okanogan/STCU deal).** STCU prints
checks as their own summary line; the unknown label made the identity check
miss by exactly the checks amount, and the box's own printed
"Average Balance: $19,021.53" was suppressed by the fix6 rule. The label is
now a checks component; the box ties to the penny and the printed average
serves. Corpus: 3 boxes flip off → ok, zero flips the other way.

**d. Account-type-dash-number detection.** "BUSINESS FREEDOM CHECKING -
2004706327" now yields ••6327 (header region only, account-type word
mandatory — MEMBER NUMBER/phone/date ranges can never win). The Okanogan
deal goes from 4 unlabeled single-month accounts to 1 account, 4 months.

**e. Widened printed-average labels.** Real shapes from the corpus: plain
"Average Balance:", "Avg Ledger/Collected Balance", "Average Balance This
Statement", "Average Daily Balance - Current Cycle:", "Average Daily
Collected Balance", "…Balance for period was". Ledger stays ahead of
collected (Paulie's call); disclosure prose is refused by PHRASE (method /
periodic rate / computation / maintained an / minimum required …), not by
bare words — a bare-word guard threw away "Average Ledger Balance" printed
beside "Minimum Ledger Balance" (Western Technologies). Matching is
per-occurrence, so boilerplate on page 2 no longer disqualifies the real
average further down. +28 statements served.

**f. Provenance.** Months whose ADB came off a printed average are marked
`adb_source='printed'`. The UI note on every ADB cell now reads "average of
each day's ending balance, as the bank prints it" — the visible record of
the ledger-over-collected choice.

### Numbers (both corpora, 748 readable statements)
printed 292 (39%) + daily table 205 (27%) + reconstructed 58 (8%) = **74%
publish an ADB, from ~51%**; 26% stay honestly blank (no balances printed
anywhere, unproven rows, or scanned files). Regression gates: zero printed
ADBs lost or changed, box identity flips only off→ok (3), 208 engine +
123 api tests green.

## 11. v3.7.5 — the McBrady community core (Paulie 2026-08-18, second deal)

Same disease as Okanogan, different labels — plus a revenue defect the ADB
work uncovered. The "CHECKING BUS NON INT BEARI SUMMARY" core (small
community banks) prints five labels the box didn't know:
"Balance Forward From <date>" (beginning), "Automatic Withdrawals",
"Automatic Deposits", "Card Activity", "Miscellaneous Fees", and decorates
the average as "Average Balance (Collected)". With the labels unknown the
box could not tie, so the printed average was suppressed — and worse, the
credit side came in TWO buckets ("Deposits 4 … $23,183.14" + "Automatic
Deposits 9 … $43,785.64") and only the first was served: McBrady's April
showed $23,183 of $66,968.78 as "verified" revenue, ~35% of the real figure.

Fixes: the five labels (automatic → the electronic component pair, card
activity → card, miscellaneous → fees, balance-forward → beginning) and the
parenthesized qualifier on the average label. All four McBrady months now
tie to the penny, serve the printed ADB, and publish the full credit total
(Apr $66,968.78 / May $32,813.43 / Jun $92,096.78 / Jul $66,242.60 — avg
$64,530 vs the $42,209 previously on screen).

Regression (both corpora, 881 files, v3.7.4 vs v3.7.5): 5 summary blocks
flip untestable → ok, zero ADB values changed or lost, zero credit totals
changed elsewhere, 212 engine + 123 api tests green. No UI change — printed
ADBs use the existing rendering.

## 12. v3.7.6 — self-audit patch set (Paulie: "All of it is fine", 2026-08-18)

Full reader self-audit (claude/self-audit-2026-08-18.md), all five findings:

**a. Money ceiling.** A reference-number token parsed as a $2.5 × 10^19
"deposit" (thomas cameron trucking). _f() now refuses any token past
$99,999,999.99 — no MCA statement prints a nine-digit dollar figure.

**b. Truist dashless account numbers.** "TRUIST SIMPLE BUSINESS CHECKING
0005252090772" — dash-required form keeps first claim (combined-statement
primary pick stays stable; Precision Roofing), dashless form follows.
31 statements gain an account number; BTC SERVICES corrects from a masked
transaction ID (••9348) to the real account (••9355).

**c. The false-verification close (finding 1).** "ALL CREDIT ACTIVITY" is a
recognized credit section, so the independent cross-sum runs on McBrady-class
cores. Tier logic: a control-total-only month is 'printed_box_confirmed'
only when an identity-tied box corroborates the figure (deposits bucket OR
combo credit total); otherwise it stays 'printed' and the UI says so — check
column shows "printed total" (amber, with a plain-language tip) instead of
"verified", and the footnote adds "· N months use the bank's printed total
alone". A mismatch month whose figure the identity-tied box confirms renders
as verified with the story in the tip (short line-read, not a wrong number).

**d. Label pack.** "YOUR PREVIOUS/ENDING BALANCE WAS" (BMO/cornerstone —
with a lookahead so "Your ending balance shown on this…" worksheet
boilerplate can never match), "LESS CHECKS & DEBITS" (A&M Garage — both
statements' boxes now tie), and a label-position YTD/MTD guard ("YTD
Dividends", "Month-to-Date Total" can never be captured; inline "…Dividends
Earned YTD" after a real monthly figure is untouched — Thomason).
The Loyal/Bradford "Standard Monthly Service Charge / WIRE / CASH ORDERS"
lines were diagnosed as a fee-ANALYSIS schedule, not box components —
correctly left invisible.

**e. Deliberate non-changes.** Analysis-period fee schedules stay unparsed;
YTD lines stay invisible by rule rather than by luck.

### Regression (881 files, v3.7.5 → v3.7.6)
Zero box-identity flips, zero ADB/control-total/credit-sum changes, +31
account numbers, 2 corrected (BTC). McBrady end-to-end: Apr/May true
tie-outs at the full two-bucket totals; Jun/Jul box-confirmed. 220 engine +
123 api tests green.

## 13. v3.7.7 — the KeyBank paper-check grid (Maharjan Group, 2026-08-18)

Submission #92 published four verified revenue months and four blank ADBs.
KeyBank prints no average and no daily-balance table, so ADB can only come
from rebuilding the balance curve (beginning + every signed transaction).
The reader had every credit to the penny ($36,130.96 ✓ April) but the debit
side read $12,326.70 short — exactly "Paper Checks Paid". KeyBank lists
checks in a check-FIRST 3-column grid (" 1  4-22  $915.21  *103  4-20
1,500.00 …") whose rows start with a check number, not a date, so the
dated-row itemizer never saw one. The ledger reconstruction then refused to
publish an ADB from a curve it knew was missing $12K of checks — right
refusal, wrong gap.

The fix (`_CKGRID_HDR`/`_CKGRID_ROW` in the itemizer): rows under a repeated
"Check Date Amount" column header parse as dated check debits ('*' marks a
break in check sequence, not arithmetic). The grid SPLITS across page breaks
— June prints two header blocks and one subtotal after the last — so blocks
accumulate until a "Paper Checks Paid $X" line flushes them: parsed sum ties
the printed subtotal to the cent → all checks emitted; miss → all dropped,
honestly. No subtotal printed → emitted as read. Dedupe rides the existing
(check_no, cents) register set, so a check can never double-count against a
signed body row.

Verified end-to-end on the deal (pre-reset run, recorded): all four months'
debits tie the printed box to the penny, chains verify, and ADB computes —
Apr $6,158.87 / May $8,991.41 / Jun $28,912.72 / Jul $20,404.52, negative
days 0 known. Checks now appear as real dated rows in the Transactions view.

Regression: full 881-file sweep v3.7.6 vs v3.7.7 — zero box-identity flips,
zero credit/debit/ADB/chain changes anywhere (no corpus file uses this
layout; the parser fires only on the grid's exact header). 224 engine tests
green (4 new: split-grid accumulation, subtotal-mismatch drop, no-subtotal
emit, star handling). The api suite was not re-run this round — the change
is engine-itemizer-only and that suite was green on byte-identical
app/db/onepager in v3.7.6.

Files changed vs v3.7.6: engine.py, test_v37_engine.py, BUILD doc only.

## 14. v3.7.8 — the pre-ship debug pass (Paulie 2026-08-19: "Lets debug before I ship")

Three field reports, all three fixed in this release (the memory fix landed
once Paulie attached the deployed v3.7.6 zip, which carries the config files
the project store didn't have).

**a. Gerlach Construction read as "Wardsville Branch".** Mid America Bank's
"Managing Your Accounts" panel prints its branch as a perfect
name-over-street-over-City,ST-ZIP block, and it sat ahead of the customer's
own block. Four layers fixed: (1) a name ending in Branch/Banking Center/
Main Office with no entity suffix is bank furniture, never a customer
("Long Branch Saloon LLC" survives); (2) all address blocks are composed
first and an entity-suffixed name beats an earlier suffix-less one; (3) the
choose_business junk-app override now also requires the STATEMENTS' name to
carry a real entity suffix — four statements agreeing on bank furniture can
no longer beat the application's plausible "Gerlach Construction" (the
SHIFTING GEARZ / E & C Framing junk-app cases keep overriding); (4) the
Creative Capital form now reads: "(Description)" is a label hint, not an
industry (real value "Other" beneath it); "Funding Amount Requesting" over a
bare "150000" reads as requested; "Type of Business Entity" over "LLC" reads
as the entity, with a new 'entity' value kind.

Guard rails added when the corpus diff caught the first cut over-reaching:
bare-number money cells must be round to hundreds (the band search was
publishing ZIP CODES — "75081" Richardson TX — as requested amounts); entity
answers come only from BELOW their label; an options row (two-plus entity
kinds on one line) is never an answer; 'Corporation' is accepted as an
answer even though it is label vocabulary; and a form entity that conflicts
with the legal name's own suffix loses to the suffix (the Synergy template
prints "Corporation" as boilerplate for LLC filers), applied at both parse
and deal level. Net corpus effect: 13 changes, all gains or corrections —
4 real requested amounts, 8 entities (2 corrected from the earlier
boilerplate read), POWERHOUSE GYM's industry "(SIC Code or Description)" →
"Fitness". Zero name regressions across 881 files.

**b. Business-name (and application-field) edits now persist.** The UI's
double-click edits POSTed /correct and updated the screen — but nothing
folded corrections back on read (only ADB had that), and the Vault/Home
lists read the submissions COLUMNS written once at save time. Now:
`_fold_app_corrections` re-applies the latest parseable application.* edit
(business, DBA, state, industry, entity, FICO, requested, TIB) on every
full-submission read, marks `business_edited`, and drops the "from
statements" chip; `add_correction` also updates the business/state/industry/
fico columns so the Vault, Home rows and stats show the edit immediately.
Latest good edit wins; a junk-typed edit can never poison the payload.

**c. Out-of-memory restarts (2GB instance) — fixed ("running out of
firepower").** The crash log showed the instance over 2GB mid-analyze. The
math: 2 gunicorn workers × 4 threads each could take 8 deals at once, and a
SINGLE deal already fans out inside — up to 4 OCR subprocesses rendering
page images, up to 4 parallel statement reads, and the chunked itemizer
pre-building base64 buffers for EVERY chunk of a long statement before any
call went out. Four changes, no functional behavior touched:

1. *Dockerfile*: one worker by default (`-w ${WEB_WORKERS:-1}`,
   `--threads ${WEB_THREADS:-8}`) — same request throughput, half the peak
   memory — plus `--max-requests 40 --max-requests-jitter 10` so the worker
   is recycled before any slow leak can accumulate.
2. *app.py*: `_ANALYZE_GATE`, a semaphore (env `ANALYZE_CONCURRENCY`,
   default 1) around the heavy body of /analyze. One deal is processed at a
   time at full speed; simultaneous submissions queue for seconds instead of
   crashing the box together. Upload receipt/validation stays outside the
   gate, so the UI never feels it. The finally block also `gc.collect()`s so
   each run's big transient buffers are gone before the next starts.
3. *ai_fallback.py*: chunk base64 is now encoded inside each chunk worker
   instead of pre-built for all chunks up front, and chunk concurrency drops
   to 2 (env `TXN_CHUNK_WORKERS`) — the reader call dominates chunk time, so
   this is memory saved for free.
4. *render.yaml*: explicit `WEB_WORKERS=1`, `OCR_WORKERS=2`, `AI_WORKERS=2`,
   `ANALYZE_CONCURRENCY=1` — the whole memory posture visible and tunable in
   Render's Environment tab. On a future 4GB+ instance, raising these is the
   entire upgrade.

Worst-case peak drops from "8 concurrent deals × full fan-out" to one deal
with bounded fan-out — comfortably inside 2GB with the OS page cache to
spare. Deals queue briefly under simultaneous load rather than dying
mid-read.

### Verification
231 engine + 132 api tests green (9 new engine tests on the real Gerlach
layouts; 10 new api checks on edit persistence). Corpus name/app regression:
881 files, 13 intended changes, zero losses. Gerlach end-to-end: business
"Gerlach Construction", entity LLC, industry Other, requested $150,000,
FICO 680, statement name reads "Gerlach Construction LLC".

Memory-fix sanity: app.py imports clean with the gate in place; the gate
serializes two racing analyze bodies in a threaded check; ai_fallback
chunk path exercised via a stubbed reader (encoding inside workers, ≤2 in
flight). The api suite (132 checks) re-ran green against the REAL
ai_fallback module this round — no shim.

Files changed vs v3.7.7: engine.py, db.py, test_v37_engine.py,
test_v37_api.py, app.py, ai_fallback.py, Dockerfile, render.yaml, BUILD doc.

## 15. v3.7.8b — hotfix: worker recycling removed (Paulie's Render email, 2026-08-20 3:05 PM)

Field report: with the full v3.7.8 zip live since 8/19 4:09 PM, Render emailed
"HTTP health check failed (timed out after 5 seconds)" at 8/20 3:04 PM; Events
show instance failed + recovered in the same minute, and NO out-of-memory
events since the deploy (the memory posture is holding). Large deals still
died mid-run.

Root cause — my own §14c item 1: `--max-requests 40` recycling. With a SINGLE
worker, a recycle means the only listener stops accepting while it drains,
then exits, then the replacement boots — a many-second no-listener window
that fails Render's 5-second health probe. Worse, an analyze in flight when
the recycle triggers is force-killed at the 30-second graceful timeout: the
rep sees the spinner die and the deal never reaches the Vault. Forty requests
accumulate quickly under normal dashboard use, so long deals had real odds of
colliding with a recycle. The mechanism meant to prevent slow failure was
causing fast failure.

Fix: `--max-requests`/`--max-requests-jitter` removed from the Dockerfile CMD.
Leak protection remains covered by the post-analyze `gc.collect()` (§14c
item 2); the worker now restarts only on deploys. Also added `APP_BUILD`
("3.7.8b") to `/health` — a deploy stamp SEPARATE from ENGINE_VERSION, so a
server-side-only release is never again indistinguishable from its
predecessor (the exact confusion that delayed this diagnosis).

Files changed vs v3.7.8: app.py, Dockerfile, BUILD doc. Engine bytes
unchanged — /health shows engine 3.7.8, build 3.7.8b.
