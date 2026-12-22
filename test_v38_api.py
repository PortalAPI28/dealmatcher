#!/usr/bin/env python3
"""v3.8.0 backend tests — Microsoft sign-in, roles, and per-rep deal scoping.

Covers:
  * migration idempotence: owner_email / owner_name guarded ALTERs (init twice)
  * save_submission owner stamping + email normalization
  * db scoping: list_submissions / home_data / visible_to under None|'team'|email
  * admin_overview shape (one card per owner, shared Team card)
  * identity resolution: code cookie = team, signed dm_user cookie = rep/admin,
    Bearer = admin, tampered/expired cookies rejected
  * /me shapes for every identity
  * per-deal access enforcement: a rep gets 404 (never 403 — existence hidden)
    on another rep's deal across every per-deal route
  * admin view-as (?rep=) on /home and /submissions
  * /admin/overview 403 for non-admins
  * POST /submissions/<id>/owner: admin-only, validation, 'team', null clears
  * Microsoft OAuth: /auth/ms/login redirect (configured + unconfigured),
    state round-trip, callback with a MOCKED token exchange sets the identity
    cookie, bad state / provider error / failed exchange -> #ms=denied
  * /auth/logout clears both cookies
  * _owner_for mapping (what analyze stamps on a new deal)

No network calls anywhere: the Microsoft exchange is monkeypatched.
"""
import os, sys, json, tempfile

TMP = tempfile.mkdtemp(prefix='v38test_')
os.environ['DEALMATCHER_DB'] = os.path.join(TMP, 'test.db')
os.environ['DEALMATCHER_PDF_DIR'] = os.path.join(TMP, 'pdfs')
os.environ.pop('ANTHROPIC_API_KEY', None)
os.environ.pop('AI_FALLBACK_MODEL', None)
os.environ['API_TOKEN'] = 'v38-test-code'
os.environ['ADMIN_EMAILS'] = 'paul@gothamcapitalfunding.com'
os.environ['MS_CLIENT_ID'] = 'client-id-test'
os.environ['MS_CLIENT_SECRET'] = 'client-secret-test'
os.environ['MS_TENANT'] = 'gothamcapitalfunding.com'

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import engine, db
import app as appmod

PASS = FAIL = 0
def check(name, ok, detail=''):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"PASS {name}")
    else:
        FAIL += 1
        print(f"FAIL {name}  {detail}")

ADMIN = 'paul@gothamcapitalfunding.com'
REP1 = 'rep1@gothamcapitalfunding.com'
REP2 = 'rep2@gothamcapitalfunding.com'

# ---------------------------------------------------------------------------
# (0) migration idempotence — owner columns added once, ever
# ---------------------------------------------------------------------------
for _ in range(3):
    db._conn().close()
c = db._conn()
cols = [r[1] for r in c.execute("PRAGMA table_info(submissions)").fetchall()]
c.close()
check('owner_email column added once', cols.count('owner_email') == 1, str(cols))
check('owner_name column added once', cols.count('owner_name') == 1, str(cols))
check('pre-3.8 columns intact', all(cols.count(x) == 1 for x in ('archived', 'position', 'ui_prefs')))

# ---------------------------------------------------------------------------
# (1) save_submission owner stamping + db scoping
# ---------------------------------------------------------------------------
s_rep1 = db.save_submission({'application': {'business': 'Alpha LLC'}, 'avg_true_revenue': 100.0},
                            owner_email='Rep1@GothamCapitalFunding.com', owner_name='Rep One')
s_rep2 = db.save_submission({'application': {'business': 'Beta LLC'}, 'avg_true_revenue': 200.0},
                            owner_email=REP2, owner_name='Rep Two')
s_none = db.save_submission({'application': {'business': 'Legacy LLC'}})
s_team = db.save_submission({'application': {'business': 'Delta LLC'}}, owner_email='team', owner_name='Team')
s_admin = db.save_submission({'application': {'business': 'Pauls Deal LLC'}},
                             owner_email=ADMIN, owner_name='Paul Fusco')

check('owner email lowercased on save', db.owner_of(s_rep1)['email'] == REP1, db.owner_of(s_rep1))
check('legacy deal has no owner', db.owner_of(s_none) == dict(email=None, name=None))
check('owner_of unknown sid is None', db.owner_of(999999) is None)

check('scope=email filters to that rep',
      [d['id'] for d in db.list_submissions(scope=REP1)] == [s_rep1])
check("scope='team' = team + legacy unowned",
      sorted(d['id'] for d in db.list_submissions(scope='team')) == sorted([s_none, s_team]))
check('scope=None sees everything', len(db.list_submissions()) == 5)
check('list rows carry owner columns',
      db.list_submissions(scope=REP1)[0]['owner_email'] == REP1)

check('visible_to own deal', db.visible_to(s_rep1, REP1))
check('visible_to blocks other rep', not db.visible_to(s_rep1, REP2))
check('visible_to team sees legacy', db.visible_to(s_none, 'team'))
check('visible_to team blocked from rep deal', not db.visible_to(s_rep2, 'team'))
check('visible_to admin scope sees all', db.visible_to(s_rep1, None) and db.visible_to(s_none, None))
check('visible_to unknown sid False', not db.visible_to(999999, None))

h = db.home_data(57, scope=REP2)
check('home_data scoped deals', [d['sid'] for d in h['deals']] == [s_rep2])
check('home_data scoped stats', h['stats']['active'] == 1)
check('home_data activity never leaks other reps',
      all(a['sid'] in (None, s_rep2) for a in h['activity']), h['activity'])
ht = db.home_data(57, scope='team')
check('home_data team bucket', sorted(d['sid'] for d in ht['deals']) == sorted([s_none, s_team]))
check('home_data unscoped unchanged', db.home_data(57)['stats']['active'] == 5)
check('home rows carry owner', db.home_data(57)['deals'][0].get('owner_email') is not None)

ov = db.admin_overview(57)
emails = {r['email'] for r in ov['reps']}
check('admin_overview one card per owner', emails == {REP1, REP2, ADMIN, 'team'}, emails)
tc = [r for r in ov['reps'] if r['is_team']][0]
check('team card aggregates code+legacy', tc['active'] == 2 and tc['name'] == 'Team')
check('admin_overview team stats', ov['stats']['active'] == 5)

check('set_owner reassigns', db.set_owner(s_none, REP1, 'Rep One')
      and db.owner_of(s_none)['email'] == REP1)
check('set_owner clears with None', db.set_owner(s_none, None)
      and db.owner_of(s_none) == dict(email=None, name=None))
check('set_owner unknown sid False', not db.set_owner(999999, REP1))

# ---------------------------------------------------------------------------
# (2) identities and cookies
# ---------------------------------------------------------------------------
app = appmod.app
def client_for(email=None, name=None, code=False):
    cl = app.test_client()
    if email:
        cl.set_cookie('dm_user', appmod._sign_user(email, name))
    if code:
        cl.post('/login', json={'code': 'v38-test-code'})
    return cl

anon = app.test_client()
team = client_for(code=True)
rep1 = client_for(REP1, 'Rep One')
rep2 = client_for(REP2, 'Rep Two')
admin = client_for(ADMIN, 'Paul Fusco')

check('anonymous is 401', anon.get('/me').status_code == 401)
check('health is open + says ms_login', anon.get('/health').get_json().get('ms_login') is True)

j = team.get('/me').get_json()
check('/me team shape', j['ok'] and j['user'] == dict(email='team', name='Team', role='team', admin=False), j)
j = rep1.get('/me').get_json()
check('/me rep shape', j['user'] == dict(email=REP1, name='Rep One', role='rep', admin=False), j)
j = admin.get('/me').get_json()
check('/me admin shape', j['user']['admin'] is True and j['user']['role'] == 'admin', j)

tampered = app.test_client()
tampered.set_cookie('dm_user', appmod._sign_user(REP1, 'X')[:-4] + 'beef')
check('tampered cookie rejected', tampered.get('/me').status_code == 401)

import time as _time
old_payload = appmod._sign_user(REP1, 'Old')
# forge an aged-out cookie by signing a payload with an ancient timestamp
import base64 as _b64, hmac as _hmac, hashlib as _hl
pay = _b64.urlsafe_b64encode(json.dumps({'e': REP1, 'n': 'Old', 't': 1000}).encode()).decode().rstrip('=')
sig = _hmac.new(appmod._user_key(), pay.encode(), _hl.sha256).hexdigest()
expired = app.test_client()
expired.set_cookie('dm_user', pay + '.' + sig)
check('expired cookie rejected', expired.get('/me').status_code == 401)

bearer = app.test_client()
j = bearer.get('/me', headers={'Authorization': 'Bearer v38-test-code'}).get_json()
check('bearer acts as admin', j['user']['admin'] is True, j)

check('ms sign-in outranks code cookie on one browser',
      client_for(REP1, 'Rep One', code=True).get('/me').get_json()['user']['role'] == 'rep')

# ---------------------------------------------------------------------------
# (3) per-deal access enforcement — 404, never 403 (existence hidden)
# ---------------------------------------------------------------------------
check('rep reads own deal', rep1.get(f'/submissions/{s_rep1}').status_code == 200)
check('own deal payload carries owner',
      rep1.get(f'/submissions/{s_rep1}').get_json()['owner']['email'] == REP1)
for name, resp in [
    ('GET /submissions/<id>', rep2.get(f'/submissions/{s_rep1}')),
    ('DELETE /submissions/<id>', rep2.delete(f'/submissions/{s_rep1}')),
    ('POST /correct', rep2.post(f'/submissions/{s_rep1}/correct',
                                json={'field_path': 'x', 'old_value': 1, 'new_value': 2})),
    ('POST /feedback', rep2.post(f'/submissions/{s_rep1}/feedback', json={'verdict': 'ok'})),
    ('POST /archive', rep2.post(f'/submissions/{s_rep1}/archive', json={'archived': True})),
    ('POST /edits', rep2.post(f'/submissions/{s_rep1}/edits', json={'position': '2nd'})),
    ('GET /transactions', rep2.get(f'/submissions/{s_rep1}/transactions')),
    ('POST /transactions/pull', rep2.post(f'/submissions/{s_rep1}/transactions/pull', json={})),
    ('GET /recurring', rep2.get(f'/submissions/{s_rep1}/recurring')),
    ('POST /recurring/mark', rep2.post(f'/submissions/{s_rep1}/recurring/mark',
                                       json={'key': 'k', 'mark': 'mca'})),
    ('GET /onepager.pdf', rep2.get(f'/submissions/{s_rep1}/onepager.pdf')),
]:
    check(f'rep blocked on other rep: {name}', resp.status_code == 404, resp.status_code)
check('deal untouched after blocked attempts',
      db.owner_of(s_rep1)['email'] == REP1 and rep1.get(f'/submissions/{s_rep1}').status_code == 200)

check('team blocked from rep deal', team.get(f'/submissions/{s_rep1}').status_code == 404)
check('team reads team deal', team.get(f'/submissions/{s_team}').status_code == 200)
check('admin reads any deal', admin.get(f'/submissions/{s_rep1}').status_code == 200)

# scoped lists
check('rep list scoped', [d['id'] for d in rep1.get('/submissions').get_json()] == [s_rep1])
check('team list scoped', sorted(d['id'] for d in team.get('/submissions').get_json()) == sorted([s_none, s_team]))
check('admin list sees all', len(admin.get('/submissions').get_json()) == 5)
check('admin view-as rep', [d['id'] for d in admin.get(f'/submissions?rep={REP2}').get_json()] == [s_rep2])
check('admin view-as team', sorted(d['id'] for d in admin.get('/submissions?rep=team').get_json()) == sorted([s_none, s_team]))
check("rep can't smuggle ?rep=", [d['id'] for d in rep1.get(f'/submissions?rep={REP2}').get_json()] == [s_rep1])

jh = rep1.get('/home').get_json()
check('/home scoped for rep', [d['sid'] for d in jh['deals']] == [s_rep1])
jh = admin.get(f'/home?rep={REP1}').get_json()
check('/home admin view-as', [d['sid'] for d in jh['deals']] == [s_rep1])

# ---------------------------------------------------------------------------
# (4) admin surface
# ---------------------------------------------------------------------------
check('/admin/overview admin ok', admin.get('/admin/overview').status_code == 200)
check('/admin/overview rep 403', rep1.get('/admin/overview').status_code == 403)
check('/admin/overview team 403', team.get('/admin/overview').status_code == 403)
jo = admin.get('/admin/overview').get_json()
check('/admin/overview shape', jo['status'] == 'ok' and {r['email'] for r in jo['reps']} >= {REP1, REP2, 'team'})

check('owner assign admin-only (rep)', rep1.post(f'/submissions/{s_none}/owner',
                                                 json={'email': REP1}).status_code == 403)
check('owner assign admin-only (team)', team.post(f'/submissions/{s_none}/owner',
                                                  json={'email': REP1}).status_code == 403)
check('owner assign bad email 400', admin.post(f'/submissions/{s_none}/owner',
                                               json={'email': 'not-an-email'}).status_code == 400)
check('owner assign unknown sid 404', admin.post('/submissions/999999/owner',
                                                 json={'email': REP1}).status_code == 404)
r = admin.post(f'/submissions/{s_none}/owner', json={'email': REP1.upper(), 'name': 'Rep One'})
check('owner assign works + normalizes', r.status_code == 200 and db.owner_of(s_none)['email'] == REP1)
check('assigned deal now visible to rep', rep1.get(f'/submissions/{s_none}').status_code == 200)
r = admin.post(f'/submissions/{s_none}/owner', json={'email': 'team'})
check("owner assign 'team'", r.status_code == 200 and db.owner_of(s_none)['email'] == 'team')
r = admin.post(f'/submissions/{s_none}/owner', json={'email': None})
check('owner assign null clears', r.status_code == 200 and db.owner_of(s_none)['email'] is None)

# ---------------------------------------------------------------------------
# (5) Microsoft OAuth (exchange mocked — no network)
# ---------------------------------------------------------------------------
r = anon.get('/auth/ms/login')
loc = r.headers.get('Location', '')
check('ms login redirects to tenant authorize', r.status_code == 302
      and loc.startswith('https://login.microsoftonline.com/gothamcapitalfunding.com/oauth2/v2.0/authorize')
      and 'client_id=client-id-test' in loc and 'state=' in loc, loc[:140])

import urllib.parse
state = urllib.parse.parse_qs(urllib.parse.urlsplit(loc).query)['state'][0]
check('issued state verifies', appmod._ms_state_ok(state))
check('garbage state rejected', not appmod._ms_state_ok('1.2.3') and not appmod._ms_state_ok(None))

r = anon.get(f'/auth/ms/callback?error=access_denied&state={urllib.parse.quote(state)}')
check('provider error -> denied', r.status_code == 302 and r.headers['Location'].endswith('#ms=denied'))
r = anon.get('/auth/ms/callback?code=abc&state=bogus.state.sig')
check('bad state -> denied', r.status_code == 302 and r.headers['Location'].endswith('#ms=denied'))

_real_exchange = appmod._ms_exchange
try:
    appmod._ms_exchange = lambda code, uri: (dict(email='newrep@gothamcapitalfunding.com',
                                                  name='New Rep') if code == 'good-code' else None)
    mscl = app.test_client()
    r = mscl.get(f'/auth/ms/callback?code=good-code&state={urllib.parse.quote(appmod._ms_state())}')
    check('good callback redirects home', r.status_code == 302 and r.headers['Location'].endswith('/'))
    setc = r.headers.get('Set-Cookie', '')
    check('good callback sets identity cookie', 'dm_user=' in setc and 'HttpOnly' in setc, setc[:120])
    j = mscl.get('/me').get_json()
    check('identity from mocked exchange', j['user'] == dict(email='newrep@gothamcapitalfunding.com',
                                                             name='New Rep', role='rep', admin=False), j)
    r = app.test_client().get(f'/auth/ms/callback?code=bad-code&state={urllib.parse.quote(appmod._ms_state())}')
    check('failed exchange -> denied', r.headers['Location'].endswith('#ms=denied'))
    # unconfigured server: login and callback both punt to #ms=unconfigured
    _cid = appmod.MS_CLIENT_ID
    appmod.MS_CLIENT_ID = ''
    check('unconfigured login redirect',
          anon.get('/auth/ms/login').headers['Location'].endswith('#ms=unconfigured'))
    check('unconfigured callback redirect',
          anon.get('/auth/ms/callback?code=x&state=y').headers['Location'].endswith('#ms=unconfigured'))
    appmod.MS_CLIENT_ID = _cid
finally:
    appmod._ms_exchange = _real_exchange

# logout clears both cookies
r = rep1.post('/auth/logout')
check('logout ok', r.status_code == 200 and r.get_json()['ok'] is True)
check('logout really signs out', rep1.get('/me').status_code == 401)

# ---------------------------------------------------------------------------
# (6) what analyze stamps on a new deal
# ---------------------------------------------------------------------------
check('_owner_for rep', appmod._owner_for(dict(email=REP1, name='Rep One', role='rep', scope=REP1))
      == (REP1, 'Rep One'))
check('_owner_for admin owns by email', appmod._owner_for(dict(email=ADMIN, name='Paul', role='admin', scope=None))
      == (ADMIN, 'Paul'))
check('_owner_for team', appmod._owner_for(dict(email='team', name='Team', role='team', scope='team'))
      == ('team', 'Team'))
check('_owner_for tokenless install unowned', appmod._owner_for(dict(email=None, name=None, role='admin', scope=None))
      == (None, None))

# ===========================================================================
# v3.8.1 — the rep directory + add statements to a submitted deal
# ===========================================================================

# ---- (7) the rep directory: one source of truth for names ----
check('upsert_user records + normalizes', db.upsert_user('Reuben@GothamCapitalFunding.com', 'Reuben Kravchuk'))
check('upsert_user rejects junk', not db.upsert_user('', 'X') and not db.upsert_user('not-an-email', 'X'))
u = {x['email']: x for x in db.get_users()}
check('directory lists the rep', 'reuben@gothamcapitalfunding.com' in u
      and u['reuben@gothamcapitalfunding.com']['first'] == 'Reuben')
check('first_name from email local part', db.first_name('jo.smith-77@x.com') == 'Jo'
      and db.first_name('team') == 'Team')

# the EXACT field discrepancy: three deals for the same rep, three different
# stored names — all must display identically once the directory knows him
d_a = db.save_submission({'application': {'business': 'Da LLC'}},
                         owner_email='reuben@gothamcapitalfunding.com', owner_name='Reuben Kravchuk')
d_b = db.save_submission({'application': {'business': 'Db LLC'}},
                         owner_email='reuben@gothamcapitalfunding.com',
                         owner_name='reuben@gothamcapitalfunding.com')   # the email-as-name bug
d_c = db.save_submission({'application': {'business': 'Dc LLC'}},
                         owner_email='reuben@gothamcapitalfunding.com')  # typed assign, no name
rows = {r['id']: r for r in db.list_submissions()}
check('directory outranks stored names (list)',
      all(rows[x]['owner_name'] == 'Reuben Kravchuk' and rows[x]['owner_first'] == 'Reuben'
          for x in (d_a, d_b, d_c)), [rows[x] for x in (d_a, d_b, d_c)])
hh = db.home_data(57, scope='reuben@gothamcapitalfunding.com')
check('home rows resolve too', all(d['owner_first'] == 'Reuben' for d in hh['deals']))
ovv = db.admin_overview(57)
rr = [r for r in ovv['reps'] if r['email'] == 'reuben@gothamcapitalfunding.com'][0]
check('admin card resolves + carries first', rr['name'] == 'Reuben Kravchuk' and rr['first'] == 'Reuben')
check('name refresh on next sign-in', db.upsert_user('reuben@gothamcapitalfunding.com', 'Reuben K.')
      and db.list_submissions(scope='reuben@gothamcapitalfunding.com')[0]['owner_name'] == 'Reuben K.')
db.upsert_user('reuben@gothamcapitalfunding.com', 'Reuben Kravchuk')

# /me heals pre-directory sessions; the mocked callback records sign-ins
mecl = client_for('healme@gothamcapitalfunding.com', 'Heal Me')
mecl.get('/me')
check('/me records the signed-in rep',
      any(x['email'] == 'healme@gothamcapitalfunding.com' and x['name'] == 'Heal Me'
          for x in db.get_users()))
_real_x2 = appmod._ms_exchange
try:
    appmod._ms_exchange = lambda code, uri: dict(email='cbrep@gothamcapitalfunding.com', name='Callback Rep')
    app.test_client().get(f'/auth/ms/callback?code=x&state={urllib.parse.quote(appmod._ms_state())}')
    check('callback records the sign-in',
          any(x['email'] == 'cbrep@gothamcapitalfunding.com' and x['name'] == 'Callback Rep'
              for x in db.get_users()))
finally:
    appmod._ms_exchange = _real_x2

# activity + attention rows carry the rep (the admin Team feed)
acts = db.home_data(57)['activity']
check('activity rows carry owner_first',
      any(a.get('owner_first') == 'Reuben' for a in acts), acts[:3])

# ---- (8) add statements to a submitted deal ----
import io
from reportlab.pdfgen import canvas as _cv
def _mkstmt(path, mm, beg, end):
    c2 = _cv.Canvas(path); y = 760
    for ln in ["FIRST COMMUNITY BANK",
               f"Statement Period {mm}/01/2026 - {mm}/30/2026",
               "Account Number: 87654321",
               "ACME SERVICES LLC", "123 MAIN ST", "SPRINGFIELD, VA 22150", "",
               f"Beginning Balance ${beg}", "Deposits and Additions",
               f"{mm}/05 Customer payment 2,000.00", f"{mm}/12 Customer payment 3,000.00",
               "Total Deposits and Additions $5,000.00",
               "Withdrawals and Debits", f"{mm}/20 Rent 1,500.00",
               "Total Withdrawals and Debits $1,500.00", f"Ending Balance ${end}"]:
        c2.drawString(54, y, ln); y -= 16
    c2.save()
_p1 = os.path.join(TMP, 'apr.pdf'); _mkstmt(_p1, '04', '1,000.00', '4,500.00')
_p2 = os.path.join(TMP, 'may.pdf'); _mkstmt(_p2, '05', '4,500.00', '8,000.00')
with open(_p1, 'rb') as f: _b1 = f.read()
with open(_p2, 'rb') as f: _b2 = f.read()

rep1 = client_for(REP1, 'Rep One')     # the logout test above signed the old client out
r = rep1.post('/analyze', data={'files': [(io.BytesIO(_b1), 'apr.pdf')]},
              content_type='multipart/form-data')
check('add-files: base deal analyzes', r.status_code == 200, r.get_data()[:200])
dd = r.get_json(); asid = dd['submission_id']
n0 = sum(len(a2['months']) for a2 in dd.get('accounts', []))
check('base deal owned by rep', db.owner_of(asid)['email'] == REP1)
rep1.post(f'/submissions/{asid}/edits', json={'position': '2nd'})

check('add-files 404 for other rep', rep2.post(
    f'/submissions/{asid}/files', data={'files': [(io.BytesIO(_b2), 'may.pdf')]},
    content_type='multipart/form-data').status_code == 404)
check('add-files 404 for team', team.post(
    f'/submissions/{asid}/files', data={'files': [(io.BytesIO(_b2), 'may.pdf')]},
    content_type='multipart/form-data').status_code == 404)
check('add-files 400 empty', rep1.post(f'/submissions/{asid}/files',
    data={}, content_type='multipart/form-data').status_code == 400)

r = rep1.post(f'/submissions/{asid}/files', data={'files': [(io.BytesIO(_b2), 'may.pdf')]},
              content_type='multipart/form-data')
check('add-files re-reads in place', r.status_code == 200, r.get_data()[:300])
d2 = r.get_json()
n1 = sum(len(a2['months']) for a2 in d2.get('accounts', []))
check('months grew by the new statement', n1 == n0 + 1, (n0, n1))
check('same deal number', d2['submission_id'] == asid and d2['files_added'] == 1)
check('position edit survived the re-read', d2.get('position') == '2nd', d2.get('position'))
check('owner survived the re-read', d2['owner']['email'] == REP1)
row = [x for x in db.list_submissions() if x['id'] == asid][0]
check('summary columns updated', row['statement_count'] in (2, n1), row['statement_count'])

r = rep1.post(f'/submissions/{asid}/files', data={'files': [(io.BytesIO(_b2), 'may.pdf')]},
              content_type='multipart/form-data')
d3 = r.get_json()
check('same-bytes re-add is a no-op', r.status_code == 200
      and sum(len(a2['months']) for a2 in d3.get('accounts', [])) == n1)
c = db._conn()
shas = [x[0] for x in c.execute("SELECT sha256 FROM files WHERE submission_id=?", (asid,))]
check('no duplicate file rows', len(shas) == len(set(shas)), shas)
apr_sha = [x[0] for x in c.execute(
    "SELECT sha256 FROM files WHERE submission_id=? AND filename='apr.pdf'", (asid,))][0]
c.close()
os.unlink(db.pdf_path(apr_sha))
r = rep1.post(f'/submissions/{asid}/files', data={'files': [(io.BytesIO(_b2), 'x.pdf')]},
              content_type='multipart/form-data')
check('missing-original guard 409 + names the file',
      r.status_code == 409 and 'apr.pdf' in r.get_json()['error'],
      (r.status_code, r.get_json()))

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
