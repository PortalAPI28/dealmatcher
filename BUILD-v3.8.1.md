# BUILD v3.8.1 — the widget Home, one name per rep, and late statements

Scope confirmed with Paulie 2026-08-21: (1) Home rebuilt app-wide to the
approved clickable mockup in the Summary page's card language; (2) the rep-name
discrepancy fixed at the source with a sign-in directory, first names in
tables; (3) "Avg lenders qualifying" removed (replaced by the Need-attention
count); (4) add late statements to an already-submitted deal — any statement,
not just flagged accounts — with a one-row-per-deal Needs Attention whose only
action is "open →". Engine untouched — reading stays exactly v3.7.9.

---

## 1. Home, rebuilt (rep view and admin view)

Every widget now speaks the Summary page's card language: colored-dot header,
count or hint on the right, rounded card. The rigid grid is replaced by two
independent columns, so **every card ends exactly where its content ends** —
one to-do is one row tall, Recent Activity has no dead space, nothing
stretches to match its neighbor.

* **Stats row** — Active deals · Deals this week · Avg monthly revenue ·
  **Need attention**. ("Avg lenders qualifying" is gone.)
* **Active Deals** — capped at 8, newest first, with "see all N →" opening
  the existing full-page list. Right-click mark-done unchanged.
* **Needs Attention** — ONE row per deal: everything about it combined
  ("••0632, ••1326 statements missing · position not set") and a single
  **open →** to that deal's Summary, where Flags & Signals says what to do.
  The misshapen wrap-around buttons are gone.
* **Recent Activity / My To-Dos** — fixed-height rows, cards sized to content;
  the to-do checkbox and click-throughs work as before.
* **Admin master dashboard** — same card treatment: team stats, one card per
  rep + the shared Team card (avatar, full name, email, Active / This wk /
  Avg rev, attention line, last active), Team Activity **with the rep's first
  name on every entry**, and Across the Team grouped one row per deal
  ("Darnell · JD Restaurant — position not set · open →"). Rep-card drill-in
  behind the amber viewing-as bar is unchanged.

## 2. One name per rep — the sign-in directory

The field report: deals Reuben ran himself showed "Reuben Kravchuk", deals
Paul assigned showed "reuben@gothamcapitalfunding.com". Root causes: assigning
by typed email stored no name, and one assign path stored the raw email AS the
name.

The fix is structural. A `users` table records **email + display name at
every Microsoft sign-in** (the callback, and `/me` so sessions signed in
before this release heal on their next page load). Every place a rep is shown
— Vault Rep column, filter dropdown, assign menu, rep cards, Home rows, the
admin activity feed — resolves the name **from the directory by email**, and
the directory outranks whatever name happens to be stored on the deal row. So
existing inconsistent rows self-heal with no migration, and a name change in
Microsoft propagates on the rep's next sign-in.

Per Paulie's call: **tables show first names** ("Reuben"); full name + email
ride the hover, the filter, the assign menu, and the admin rep cards. A rep
who has never signed in shows a cleaned-up first name from their address
("reuben.k@…" → "Reuben") until their first sign-in replaces it. Assignments
now store the email only — names are never copied around again.

## 3. Add statements to a submitted deal

The flagged ••transfer accounts — or any late statement — no longer force a
resubmit. On any stored deal's Summary: **＋ Add statements** (also linked
straight from the missing-accounts flag row). Drop the PDFs and the WHOLE
deal re-reads **in place, under the same deal number**:

* Stored originals + new files run through the exact /analyze pipeline, so
  cross-account transfer netting, account merging, missing-account flags,
  months, ADBs and lender matching all come out right. Stored files re-read
  for free (text cache by fingerprint) — only the new statements cost time.
* Everything human survives untouched: owner, created date, corrections
  (they re-fold on read), position, ADB edits, recurring marks, feedback,
  notes, to-dos, archived state.
* Same-bytes re-adds are no-ops (no duplicate training rows). Scope enforced:
  a rep can add only to their own deals — anyone else gets the same 404 as
  every other route.
* Honest refusals: a deal whose originals aren't stored (pre-v3.2 relics, or
  a wiped disk) gets a plain-language 409 naming the files — a re-read that
  could silently drop months is never attempted.

Server: `POST /submissions/<id>/files` (multipart) → the full refreshed
payload; runs inside the analyze gate. DB: `update_submission_result()`
replaces engine-derived data only; `stored_files_for_deal()`.

## 4. Verification

* **test_v38_api.py grew 91 → 116 checks**: directory upsert/refresh/
  normalization, first-name derivation, the exact three-ways-stored name
  discrepancy resolving identically, /me + callback recording sign-ins,
  activity/attention rows carrying rep names — and the add-statements flow
  end-to-end with real synthetic PDFs through the real engine: base analyze,
  404 for other reps and code sessions, months +1 with position and owner
  surviving, summary columns updated, same-bytes no-op, no duplicate file
  rows, and both 409 guards (missing original — named; relic deal).
* **37 live-browser checks** (real Chromium against a seeded server): rep
  Home (greeting, 4 tiles, no avg-lenders, cap + see-all, grouped attention
  with open→ only, activity card measured to end within 4px of its last row),
  the FULL add-statements journey in the UI (panel, file pick, re-read, May
  appears beside April, panel closes), admin master dashboard (cards, team
  feed with names, drill-in, back), Vault first names with zero raw emails,
  filter + assign menu on directory names, live assignment. Zero page errors.
* **Regression**: test_v37_api.py 132/132; test_v37_engine.py 241 passed
  (155 corpus-file skips — corpus not staged; engine.py byte-identical to
  v3.7.9 so corpus results are unchanged by construction).

## 5. Files changed vs v3.8.0

| File | Change |
|---|---|
| `db.py` | `users` directory + resolution in every read, `update_submission_result`, `stored_files_for_deal`, activity/attention rows carry rep names |
| `app.py` | sign-in recording (callback + /me), `POST /submissions/<id>/files`, relic/missing-original guards, `APP_BUILD` 3.8.1 |
| `index.html` | widget Home (rep + admin), first-name displays, add-statements panel + flag-row link, assign menu fix (names never stored at assign time), tab-strip scrollbar hidden |
| `test_v38_api.py` | 25 new checks (directory + add-statements) |
| `BUILD-v3.8.1.md` | NEW — this document |

Byte-identical to v3.8.0: `engine.py`, `matcher.py`, `onepager.py`,
`ai_fallback.py`, `lenders.json`, `Dockerfile`, `render.yaml`,
`requirements.txt`, `test_v37_engine.py`, `test_v37_api.py`, `README.md`,
`DEPLOY.md`, `AUDIT.md`, `MS-SETUP.md`.
