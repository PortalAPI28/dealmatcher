# BUILD v3.8.0 — Microsoft sign-in, per-rep deals, admin dashboard, the new Summary

Approved scope (Paulie, 2026-08-21): Microsoft sign-in for the whole company,
Paul@gothamcapitalfunding.com as the ONLY admin, deals separated by rep with a
master admin dashboard per the Aug-14 mockup, the Summary page rebuilt to the
approved "mockup 1" layout, and the access code kept as a rep-level fallback.
Engine untouched — reading stays exactly v3.7.9.

---

## 1. Who can do what

| Identity | How they sign in | What they see |
|---|---|---|
| **Admin** (Paul) | Microsoft account listed in `ADMIN_EMAILS` | Everything: master dashboard, every rep's deals, deal assignment |
| **Rep** | Any @gothamcapitalfunding.com Microsoft account | ONLY their own deals — Home, Vault, tabs, activity, all scoped |
| **Team** (access code) | The shared code, unchanged | The shared team bucket: code-session deals + pre-3.8 deals |

Rules that fall out of that:
- A rep asking for another rep's deal gets **404 — not 403** — so deal IDs
  don't even confirm existence across reps.
- Admin status comes from the `ADMIN_EMAILS` environment variable (default
  `paul@gothamcapitalfunding.com`), so a second admin later is a Render edit,
  not a code change.
- The code is rep-level by design: it can never see a signed-in rep's deals
  and never reaches the admin dashboard.
- Sign-in works for every account in the company's own Microsoft tenant — the
  tenant-restricted OAuth endpoint IS the access list, so there is no per-rep
  roster to maintain.
- Legacy deals (analyzed before 3.8.0) have no owner: admins and code sessions
  see them; an admin can right-click-assign them to a rep from the Vault.

## 2. How sign-in works (db + server)

**Database (`db.py`).** Two guarded ALTERs add `owner_email` / `owner_name`
to submissions (same zero-migration-risk pattern as archived/position).
Every read path takes a `scope`: `None` = everything (admin, and every
pre-3.8 caller unchanged), `'team'` = code bucket + legacy unowned, an email
= that rep only. `save_submission` stamps the analyzing identity;
`set_owner`/`owner_of`/`visible_to` handle assignment and access checks;
`admin_overview()` aggregates one card per rep for the master dashboard.
Activity feeds are scoped through the same rule so a rep's Recent Activity can
never name another rep's business. Taught lender rules stay shared — they are
team training, not deal data.

**Server (`app.py`).** OAuth 2.0 authorization-code flow against the
company's tenant:

- `GET /auth/ms/login` → 302 to
  `login.microsoftonline.com/<tenant>/oauth2/v2.0/authorize` with a signed,
  10-minute state value (no server-side session store).
- `GET /auth/ms/callback` → validates state, exchanges the code at the tenant
  token endpoint, reads the person's name + email from Microsoft Graph
  (`User.Read` — nothing else), and sets `dm_user`: an HMAC-signed, HttpOnly,
  180-day identity cookie. Failures never error-page — they bounce to the
  lock screen with a plain-language note (`#ms=denied` / `#ms=unconfigured`).
- `POST /auth/logout` clears both the Microsoft and code cookies.
- `/me` now answers **who** is signed in (`user: {email, name, role, admin}`),
  and `/health` says whether the Microsoft button should show (`ms_login`).
- Every per-deal route checks `visible_to` first; `/home` and `/submissions`
  are scope-filtered; admins can view as one rep via `?rep=` (the master
  dashboard drill-in). `POST /submissions/<id>/owner` (admin-only) assigns.
- The identity cookie is keyed off `API_TOKEN`, so rotating the access code
  still signs every device out — Microsoft sessions included.
- `APP_BUILD` = "3.8.0". Unconfigured servers (no MS_* vars) behave exactly
  like v3.7.9 plus the new scoping (all-cookie sessions = team).

Environment (all optional — the app runs without them):
`MS_CLIENT_ID`, `MS_CLIENT_SECRET`, `MS_TENANT` (see **MS-SETUP.md** for the
click-by-click GoDaddy-aware setup), `ADMIN_EMAILS`.

## 3. The interface

**Lock screen** — "Sign in with Microsoft" appears above the access-code box
whenever the server is configured; a refused account gets "it needs to be a
Gotham Capital work account" with the code still available below.

**User chip** — top-right: initials, first name, an Admin tag for admins.
Click for the menu: identity, Master dashboard (admins), Sign out.

**Summary — the approved mockup-1 layout** (everyone):
- a **tab strip of recent deals** across the top — click to jump between
  active deals without digging through the Vault;
- **Deal Summary** (left) and **Flags & Signals** (right) side by side; the
  headline revenue moved into the Flags card header;
- Flags & Signals promotes what used to live in scattered footnotes:
  months-verified status, missing accounts, open advances, blank application
  fields — plus a NEW signal: an **outlier month** (any month ≥2.5× the
  average of the others, like Cvra's July) is called out before a rep quotes
  the average. Right-click training works on every flag row;
- **Bank Statement Analysis** full-width below, everything else unchanged
  (month click-through, ADB edits, funder-deposit toggle, honest gap rows,
  per-account breakdown, one-pager/copy/feedback bar).

**Admin master Home** (admins only, per the Aug-14 mockup): team stats, one
card per rep (active / this week / avg revenue / attention / last active),
plus the shared Team card, Team Activity and Across the Team. Clicking a rep
card opens **exactly that rep's dashboard** behind an amber "Viewing as
admin" bar with "← All Reps". Reps land straight on their own Home and never
see the master page (server enforces 403, not just the UI).

**Deal Vault** (admins): a Rep column, a filter-by-rep dropdown, and
right-click **Assign to rep…** (pick a known rep, Team, or type any email) —
this is also how legacy pre-3.8 deals get distributed. Reps see their own
Vault with no extra chrome.

Skipped by agreement: the aspirational "In Full Send" widget from the old
mockup (no integration exists yet).

## 4. Verification

- **test_v38_api.py — 91 new checks**: owner-column migration idempotence,
  save/scope/visible_to under every scope, admin_overview shape, identity
  resolution (code=team, signed cookie=rep/admin, Bearer=admin, tampered and
  expired cookies rejected, Microsoft outranks code on one browser), /me
  shapes, **404-not-403 enforcement across all 11 per-deal routes**, admin
  view-as, owner assignment (validation, normalization, team, clear),
  Microsoft flow end-to-end with a mocked exchange (state round-trip, denied
  paths, cookie set, unconfigured behavior), logout, `_owner_for` stamping.
- **42 live-browser checks** (headless Chromium against a seeded server):
  lock screen, code login → Team chip + scoped Home/Vault, rep session →
  scoped Home + the full new Summary (tab strip, Flags & Signals with the
  outlier row firing, big revenue, full-width bank card, matchbar), admin →
  master dashboard, rep-card drill-in with the viewing-as bar and back,
  Vault owner column + filter + the whole assign flow, sign-out. Zero page
  errors in any session.
- **Regression**: test_v37_api.py 132/132, test_v37_engine.py 241 passed
  (155 corpus-file skips — the 881-PDF corpus isn't staged in this
  workspace; engine.py is byte-identical to v3.7.9 so corpus results are
  unchanged by construction).

## 5. Files changed vs v3.7.9

| File | Change |
|---|---|
| `app.py` | Microsoft OAuth, identity cookie, roles, scoping on every route, `/admin/overview`, `/submissions/<id>/owner`, `APP_BUILD` 3.8.0 |
| `db.py` | owner columns, scoped reads, `set_owner`/`owner_of`/`visible_to`, `admin_overview` |
| `index.html` | lock-screen MS button + states, user chip, mockup-1 Summary, admin master Home + drill-in, Vault owner column/filter/assign |
| `render.yaml` | `ADMIN_EMAILS` added; MS_* documented (set in the dashboard per MS-SETUP.md) |
| `test_v38_api.py` | NEW — the 91-check suite above |
| `MS-SETUP.md` | NEW — GoDaddy-aware Microsoft registration guide |
| `BUILD-v3.8.0.md` | NEW — this document |

Byte-identical to v3.7.9: `engine.py`, `matcher.py`, `onepager.py`,
`ai_fallback.py`, `lenders.json`, `Dockerfile`, `requirements.txt`,
`test_v37_engine.py`, `test_v37_api.py`, `README.md`, `DEPLOY.md`, `AUDIT.md`.
