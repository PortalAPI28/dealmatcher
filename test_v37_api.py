#!/usr/bin/env python3
"""v3.7.0 "Carbon Copy" backend API tests — app.py + db.py only.

Covers:
  * migration idempotence (position + ui_prefs guarded ALTERs, init twice)
  * POST /submissions/<sid>/edits round-trip (position + ui_prefs persist and
    appear in GET /submissions/<sid> and /home deal rows)
  * auth: /edits rejected without a Bearer token when API_TOKEN is set
  * recurring 'dismiss' mark round-trip via /recurring/mark (dismiss then
    null restores); dismissed groups still returned with dismissed:true;
    '__checks__' meta entries pass through untouched
  * _servable honest mode: box_reconciled serves; box-present-but-unproven
    serves with sign_mode='unproven' and box totals in the summary; cached
    payloads without box keys get honest defaults backfilled

Engine-independent by design: the itemizer is monkeypatched where box fields
are needed, so the suite passes against both the v3.6 and v3.7 engine.
No network calls anywhere.
"""
import os, sys, json, tempfile

TMP = tempfile.mkdtemp(prefix='v37test_')
os.environ['DEALMATCHER_DB'] = os.path.join(TMP, 'test.db')
os.environ['DEALMATCHER_PDF_DIR'] = os.path.join(TMP, 'pdfs')
os.environ.pop('ANTHROPIC_API_KEY', None)
os.environ.pop('API_TOKEN', None)
os.environ.pop('AI_FALLBACK_MODEL', None)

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

client = appmod.app.test_client()

# ---------------------------------------------------------------------------
# (0) migration idempotence — _conn() runs the guarded ALTERs on EVERY call;
# opening the DB repeatedly must neither raise nor duplicate columns
# ---------------------------------------------------------------------------
for _ in range(3):
    c = db._conn()
    c.close()
c = db._conn()
cols = [r[1] for r in c.execute("PRAGMA table_info(submissions)").fetchall()]
c.close()
check('migration adds position column once', cols.count('position') == 1, str(cols))
check('migration adds ui_prefs column once', cols.count('ui_prefs') == 1, str(cols))
check('archived migration still present', cols.count('archived') == 1, str(cols))

# ---------------------------------------------------------------------------
# (1) /edits round-trip — position + ui_prefs persist and ride the payloads
# ---------------------------------------------------------------------------
res = dict(engine_version=engine.ENGINE_VERSION,
           application=dict(business='Edit Corp'), accounts=[])
sid = db.save_submission(res, [], None)

re1 = client.post(f'/submissions/{sid}/edits',
                  json=dict(position='2nd — Forward paying off', bogus_key=123))
j1 = re1.get_json()
check('edits sets position (unknown keys ignored)',
      re1.status_code == 200 and j1 == dict(ok=True,
                                            position='2nd — Forward paying off',
                                            ui_prefs=None), str(j1))
re2 = client.post(f'/submissions/{sid}/edits',
                  json=dict(ui_prefs=dict(excl_funder=True)))
j2 = re2.get_json()
check('edits sets ui_prefs without touching position',
      re2.status_code == 200 and j2 == dict(ok=True,
                                            position='2nd — Forward paying off',
                                            ui_prefs=dict(excl_funder=True)), str(j2))
sub = client.get(f'/submissions/{sid}').get_json()
check('GET submission carries position + parsed ui_prefs',
      sub.get('position') == '2nd — Forward paying off'
      and sub.get('ui_prefs') == dict(excl_funder=True),
      str({k: sub.get(k) for k in ('position', 'ui_prefs')}))
jh = client.get('/home').get_json()
deal = next((d for d in jh.get('deals') or [] if d['sid'] == sid), None)
check('/home deal row carries position (only)',
      deal is not None and deal.get('position') == '2nd — Forward paying off'
      and 'ui_prefs' not in deal, str(deal))
check('/home position_unset clears when position text set',
      deal is not None and deal['flags']['position_unset'] is False,
      str(deal and deal['flags']))
re3 = client.post(f'/submissions/{sid}/edits', json=dict(position=None))
j3 = re3.get_json()
check('edits position null clears (ui_prefs untouched)',
      re3.status_code == 200 and j3 == dict(ok=True, position=None,
                                            ui_prefs=dict(excl_funder=True)), str(j3))
check('cleared position gone from GET submission',
      client.get(f'/submissions/{sid}').get_json().get('position') is None)
check('edits 400 on empty body',
      client.post(f'/submissions/{sid}/edits', json=dict()).status_code == 400)
check('edits 400 on non-object ui_prefs',
      client.post(f'/submissions/{sid}/edits',
                  json=dict(ui_prefs='nope')).status_code == 400)
check('edits 404 unknown submission',
      client.post('/submissions/999999/edits',
                  json=dict(position='1st')).status_code == 404)
# audit: a position change lands in the corrections log (like feedback, stored)
corr = client.get(f'/submissions/{sid}').get_json().get('corrections') or []
check('position edits audit-logged as corrections',
      any(x.get('field_path') == 'position' for x in corr), str(corr))
# db helper wrappers
check('set_position wrapper', db.set_position(sid, '1st') is True
      and db.get_edits(sid)['position'] == '1st')
check('set_ui_prefs wrapper accepts json string',
      db.set_ui_prefs(sid, '{"a": 1}') is True
      and db.get_edits(sid)['ui_prefs'] == {'a': 1})
check('get_edits unknown sid None', db.get_edits(999999) is None)

# ---------------------------------------------------------------------------
# (2) auth — with API_TOKEN set, /edits (and every data route) needs Bearer
# ---------------------------------------------------------------------------
appmod.API_TOKEN = 'v37-test-token'
try:
    ra = client.post(f'/submissions/{sid}/edits', json=dict(position='x'))
    check('edits 401 without token', ra.status_code == 401, str(ra.status_code))
    rb = client.post(f'/submissions/{sid}/edits', json=dict(position='3rd'),
                     headers={'Authorization': 'Bearer v37-test-token'})
    check('edits 200 with Bearer token', rb.status_code == 200
          and rb.get_json().get('position') == '3rd', str(rb.get_json()))
    rc = client.post(f'/submissions/{sid}/recurring/mark',
                     json=dict(key='k', mark='dismiss'))
    check('recurring mark 401 without token', rc.status_code == 401)
finally:
    appmod.API_TOKEN = ''

# ---------------------------------------------------------------------------
# (3) dismiss mark round-trip via /recurring — dismissed groups STILL returned
# with dismissed:true; null restores; '__checks__' meta passes through
# ---------------------------------------------------------------------------
res_r = dict(engine_version=engine.ENGINE_VERSION,
             application=dict(business='Recurring LLC'),
             accounts=[dict(months=[dict(file='jun.pdf', period_key=202606)])])
SHA_R = '11' * 32
sid_r = db.save_submission(res_r,
                           [dict(filename='jun.pdf', sha256=SHA_R, bytes=10,
                                 kind='statement', bank='generic', ocr=False,
                                 text=None)], None)
# cached det table so /recurring has rows without needing engine text parsing
db.put_txn_read(f"{SHA_R}:det:{appmod.DET_ITEMIZER_VERSION}", SHA_R, 'parsed',
                dict(status='ok', method='parsed', transactions=[
                    dict(date='06/03', description='ACME FUNDING LLC', amount=-500.0,
                         balance=None, page=1),
                    dict(date='06/10', description='ACME FUNDING LLC', amount=-500.0,
                         balance=None, page=1),
                    dict(date='06/17', description='ACME FUNDING LLC', amount=-500.0,
                         balance=None, page=1)]))
rg = client.get(f'/submissions/{sid_r}/recurring')
jg = rg.get_json()
groups = [g for g in jg.get('groups') or [] if g.get('key') != '__checks__']
check('recurring group present with mark null',
      rg.status_code == 200 and len(groups) >= 1 and groups[0].get('mark') is None,
      str(jg)[:300])
gkey = groups[0]['key']
rm = client.post(f'/submissions/{sid_r}/recurring/mark',
                 json=dict(key=gkey, mark='dismiss'))
check('mark dismiss accepted', rm.status_code == 200 and rm.get_json() == {'ok': True},
      str(rm.get_json()))
check('dismiss stored in db', db.get_recurring_marks(sid_r).get(gkey) == 'dismiss')
jg2 = client.get(f'/submissions/{sid_r}/recurring').get_json()
g2 = next((g for g in jg2['groups'] if g.get('key') == gkey), None)
check('dismissed group STILL returned, flagged',
      g2 is not None and g2.get('mark') == 'dismiss' and g2.get('dismissed') is True,
      str(g2))
rn = client.post(f'/submissions/{sid_r}/recurring/mark', json=dict(key=gkey, mark=None))
check('mark null restores', rn.status_code == 200
      and db.get_recurring_marks(sid_r).get(gkey) is None)
jg3 = client.get(f'/submissions/{sid_r}/recurring').get_json()
g3 = next((g for g in jg3['groups'] if g.get('key') == gkey), None)
check('restored group loses dismissed flag',
      g3 is not None and g3.get('mark') is None and 'dismissed' not in g3, str(g3))
check('mca / not_mca still accepted',
      client.post(f'/submissions/{sid_r}/recurring/mark',
                  json=dict(key=gkey, mark='mca')).status_code == 200
      and client.post(f'/submissions/{sid_r}/recurring/mark',
                      json=dict(key=gkey, mark='not_mca')).status_code == 200)
check('bogus mark rejected 400',
      client.post(f'/submissions/{sid_r}/recurring/mark',
                  json=dict(key=gkey, mark='bogus')).status_code == 400)
check('missing key rejected 400',
      client.post(f'/submissions/{sid_r}/recurring/mark',
                  json=dict(mark='dismiss')).status_code == 400)

# '__checks__' meta pass-through: fake an engine that emits the v3.7 meta entry
_orig_groups = engine.recurring_groups
def _fake_groups(file_tables, months_by_file, learned_rules=None, summary_rows=None):
    return [dict(key='acme funding llc', name='ACME FUNDING LLC', funder=None,
                 avg_amount=500.0, occurrences=3, frequency='weekly',
                 months={'202606': dict(count=3, total=1500.0)},
                 first_seen='202606', last_seen='202606', active=True,
                 source='table'),
            dict(key='__checks__', count=7, note='7 checks this period — see Transactions')]
engine.recurring_groups = _fake_groups
try:
    jgm = client.get(f'/submissions/{sid_r}/recurring').get_json()
    meta = next((g for g in jgm['groups'] if g.get('key') == '__checks__'), None)
    check('__checks__ meta passed through unchanged',
          meta == dict(key='__checks__', count=7,
                       note='7 checks this period — see Transactions'), str(meta))
    norm = next((g for g in jgm['groups'] if g.get('key') == 'acme funding llc'), None)
    check('normal group still gets its mark alongside meta',
          norm is not None and norm.get('mark') == 'not_mca', str(norm))
finally:
    engine.recurring_groups = _orig_groups

# ---------------------------------------------------------------------------
# (4) _servable + honest mode
# ---------------------------------------------------------------------------
ROWS = [dict(date='06/01', description='DEP', amount=100.0, balance=None, page=1),
        dict(date='06/02', description='WD', amount=50.0, balance=None, page=1)]
check('_servable: box_reconciled alone serves',
      appmod._servable(dict(transactions=ROWS, proven=False, sign_known_frac=0.0,
                            box_reconciled=True)) is True)
check('_servable: proven still serves',
      appmod._servable(dict(transactions=ROWS, proven=True)) is True)
check('_servable: unproven box-less still NOT servable',
      appmod._servable(dict(transactions=ROWS, proven=False, sign_known_frac=0.0,
                            box=dict(deposits_total=1.0))) is False)
check('_servable: sign_known_frac 0.8 serves',
      appmod._servable(dict(transactions=ROWS, proven=False,
                            sign_known_frac=0.8)) is True)
check('_servable: no rows never serves',
      appmod._servable(dict(transactions=[], proven=True, box_reconciled=True)) is False)

# honest mode end-to-end: itemizer returns rows + box, nothing proven -> the
# endpoint SERVES with sign_mode='unproven' and the BOX totals, not a gate
LONGTEXT = ('Miscellaneous Debits & Credits\n' + 'x' * 300)
SHA_H = '22' * 32
sid_h = db.save_submission(dict(engine_version=engine.ENGINE_VERSION,
                                application=dict(business='Honest Inc'), accounts=[]),
                           [dict(filename='maine_may.pdf', sha256=SHA_H, bytes=10,
                                 kind='statement', bank='community', ocr=False,
                                 text=LONGTEXT)], None)
BOX = dict(beginning=16913.25, deposits_total=276226.39, deposits_count=3,
           withdrawals_total=207204.83, withdrawals_count=94,
           service_charges=None, ending=85934.81, average_balance=65255.0,
           adb_printed=True)
FAKE_R = dict(transactions=[
                  dict(date='05/02', description='NINJATRANSFERS.COM', amount=-428705.22,
                       balance=None, page=1)] * 3,
              summary=dict(credit_total=0.0, debit_total=1286115.66, count=3),
              verification=dict(tie=None, control_total=None, delta=None),
              chain=dict(status='no_balances', break_index=None, note=None),
              sign_corrections=0, sign_known_frac=0.0, proven=False,
              box=BOX, box_reconciled=False, sign_mode='unproven')
_orig_item = engine.itemize_transactions
engine.itemize_transactions = lambda text, expected_gross=None: json.loads(json.dumps(FAKE_R))
try:
    rh = client.get(f'/submissions/{sid_h}/transactions?filename=maine_may.pdf')
    jhx = rh.get_json()
    check('honest mode SERVES instead of needs_pull',
          rh.status_code == 200 and jhx.get('status') == 'ok'
          and jhx.get('method') == 'parsed', str(jhx)[:200])
    check('honest mode sign_mode unproven', jhx.get('sign_mode') == 'unproven')
    check('honest mode summary = the box totals',
          jhx.get('summary', {}).get('credit_total') == 276226.39
          and jhx.get('summary', {}).get('debit_total') == 207204.83, str(jhx.get('summary')))
    check('honest mode carries the box + a note for the UI',
          jhx.get('box', {}).get('ending') == 85934.81 and bool(jhx.get('note')),
          str(jhx.get('box')))
    check('honest mode never claims verified', jhx.get('verified') is False)
    check('honest mode payload cached',
          (db.get_txn_read(f"{SHA_H}:det:{appmod.DET_ITEMIZER_VERSION}") or {})
          .get('sign_mode') == 'unproven')
    # second GET comes from cache and keeps the honest shape
    jc = client.get(f'/submissions/{sid_h}/transactions?filename=maine_may.pdf').get_json()
    check('cached honest mode identical',
          jc.get('sign_mode') == 'unproven'
          and jc.get('summary', {}).get('credit_total') == 276226.39, str(jc)[:200])

    # box_reconciled serves as a normal (non-honest) table
    FAKE_OK = dict(FAKE_R, box_reconciled=True, proven=True, sign_mode='columns',
                   summary=dict(credit_total=276226.39, debit_total=207204.83, count=3))
    SHA_B = '33' * 32
    sid_b = db.save_submission(dict(engine_version=engine.ENGINE_VERSION, accounts=[]),
                               [dict(filename='maine_jun.pdf', sha256=SHA_B, bytes=10,
                                     kind='statement', bank='community', ocr=False,
                                     text=LONGTEXT)], None)
    engine.itemize_transactions = lambda text, expected_gross=None: json.loads(json.dumps(FAKE_OK))
    jb = client.get(f'/submissions/{sid_b}/transactions?filename=maine_jun.pdf').get_json()
    check('box_reconciled serves with its own sign_mode',
          jb.get('status') == 'ok' and jb.get('sign_mode') == 'columns'
          and jb.get('box_reconciled') is True, str(jb)[:200])

    # no box + unproven: the old needs_pull gate stays
    FAKE_GATE = dict(FAKE_R)
    FAKE_GATE.pop('box'); FAKE_GATE.pop('box_reconciled'); FAKE_GATE.pop('sign_mode')
    SHA_G = '44' * 32
    sid_g = db.save_submission(dict(engine_version=engine.ENGINE_VERSION, accounts=[]),
                               [dict(filename='portal.pdf', sha256=SHA_G, bytes=10,
                                     kind='statement', bank='us_bank', ocr=False,
                                     text=LONGTEXT)], None)
    engine.itemize_transactions = lambda text, expected_gross=None: json.loads(json.dumps(FAKE_GATE))
    jgx = client.get(f'/submissions/{sid_g}/transactions?filename=portal.pdf').get_json()
    check('boxless unproven still gates needs_pull',
          jgx.get('status') == 'needs_pull' and jgx.get('reason') == 'unproven', str(jgx))
finally:
    engine.itemize_transactions = _orig_item

# a v3.6-era cached payload (no box keys) is served with honest defaults
SHA_OLD = '55' * 32
sid_old = db.save_submission(dict(engine_version=engine.ENGINE_VERSION, accounts=[]),
                             [dict(filename='old.pdf', sha256=SHA_OLD, bytes=10,
                                   kind='statement', bank='generic', ocr=False,
                                   text=None)], None)
db.put_txn_read(f"{SHA_OLD}:det:{appmod.DET_ITEMIZER_VERSION}", SHA_OLD, 'parsed',
                dict(status='ok', method='parsed', verified=True, transactions=ROWS,
                     summary=dict(credit_total=100.0, debit_total=50.0, count=2)))
jo = client.get(f'/submissions/{sid_old}/transactions?filename=old.pdf').get_json()
check('old cached payload gains box defaults',
      jo.get('status') == 'ok' and jo.get('box') is None
      and jo.get('box_reconciled') is False and jo.get('sign_mode') is None,
      str({k: jo.get(k) for k in ('box', 'box_reconciled', 'sign_mode')}))

# ---------------------------------------------------------------------------
# (6) audit fixes F1-F5
# ---------------------------------------------------------------------------
# F1: a HIGH-frac (servable) table whose sums CONTRADICT the printed box must
# serve HONEST MODE (box totals) and cache the honest payload — the M&T case:
# all rows guessed credit -> $75,240.70 in / $3,827.37 out vs the printed
# 40,144.91 / 34,465.71 + 52.06.
MT_BOX = dict(beginning=-3827.37, deposits_total=40144.91, deposits_count=None,
              withdrawals_total=34465.71, withdrawals_count=None,
              service_charges=52.06, ending=1799.77, average_balance=None,
              adb_printed=False)
FAKE_CONTRA = dict(transactions=[dict(date='09/0%d' % (i + 1), description='ROW %d' % i,
                                      amount=1000.0, balance=None, page=1)
                                 for i in range(4)],
                   summary=dict(credit_total=75240.70, debit_total=3827.37, count=4),
                   verification=dict(tie=None, control_total=None, delta=None),
                   chain=dict(status='no_balances', break_index=None, note=None),
                   sign_corrections=0, sign_known_frac=1.0, proven=False,
                   box=MT_BOX, box_reconciled=False, sign_mode='sections')
SHA_C = '66' * 32
sid_c = db.save_submission(dict(engine_version=engine.ENGINE_VERSION, accounts=[]),
                           [dict(filename='mt_sep.pdf', sha256=SHA_C, bytes=10,
                                 kind='statement', bank='mt', ocr=False,
                                 text=LONGTEXT)], None)
_orig_item2 = engine.itemize_transactions
engine.itemize_transactions = lambda text, expected_gross=None: json.loads(json.dumps(FAKE_CONTRA))
try:
    jf1 = client.get(f'/submissions/{sid_c}/transactions?filename=mt_sep.pdf').get_json()
    check('F1 box-contradicted servable table demoted to honest mode',
          jf1.get('status') == 'ok' and jf1.get('sign_mode') == 'unproven',
          str({k: jf1.get(k) for k in ('status', 'sign_mode')}))
    check('F1 honest totals = box (debits incl. service charges)',
          jf1.get('summary', {}).get('credit_total') == 40144.91
          and jf1.get('summary', {}).get('debit_total') == 34517.77,
          str(jf1.get('summary')))
    check('F1 never claims verified', jf1.get('verified') is False and bool(jf1.get('note')))
    cached = db.get_txn_read(f"{SHA_C}:det:{appmod.DET_ITEMIZER_VERSION}") or {}
    check('F1 CACHED payload is the honest one',
          cached.get('sign_mode') == 'unproven'
          and cached.get('summary', {}).get('credit_total') == 40144.91
          and cached.get('summary', {}).get('debit_total') == 34517.77,
          str(cached.get('summary')))

    # within tolerance (< max($2, 0.5%)) the servable table serves NORMALLY
    FAKE_NEAR = json.loads(json.dumps(FAKE_CONTRA))
    FAKE_NEAR['summary'] = dict(credit_total=40144.00, debit_total=34517.00, count=4)
    SHA_N = '77' * 32
    sid_n = db.save_submission(dict(engine_version=engine.ENGINE_VERSION, accounts=[]),
                               [dict(filename='mt_near.pdf', sha256=SHA_N, bytes=10,
                                     kind='statement', bank='mt', ocr=False,
                                     text=LONGTEXT)], None)
    engine.itemize_transactions = lambda text, expected_gross=None: json.loads(json.dumps(FAKE_NEAR))
    jn1 = client.get(f'/submissions/{sid_n}/transactions?filename=mt_near.pdf').get_json()
    check('F1 within-tolerance table still serves as signed',
          jn1.get('status') == 'ok' and jn1.get('sign_mode') == 'sections'
          and jn1.get('summary', {}).get('credit_total') == 40144.00, str(jn1)[:200])

    # proven results are exempt from the guard even when totals differ
    FAKE_PROVEN = json.loads(json.dumps(FAKE_CONTRA))
    FAKE_PROVEN['proven'] = True
    SHA_P = '88' * 32
    sid_p = db.save_submission(dict(engine_version=engine.ENGINE_VERSION, accounts=[]),
                               [dict(filename='mt_prov.pdf', sha256=SHA_P, bytes=10,
                                     kind='statement', bank='mt', ocr=False,
                                     text=LONGTEXT)], None)
    engine.itemize_transactions = lambda text, expected_gross=None: json.loads(json.dumps(FAKE_PROVEN))
    jp1 = client.get(f'/submissions/{sid_p}/transactions?filename=mt_prov.pdf').get_json()
    check('F1 proven exempt from the contradiction guard',
          jp1.get('status') == 'ok' and jp1.get('sign_mode') == 'sections',
          str({k: jp1.get(k) for k in ('status', 'sign_mode')}))
finally:
    engine.itemize_transactions = _orig_item2
# _box_contradicts unit edges
check('F1 unit: boxless never contradicts',
      appmod._box_contradicts(dict(summary=dict(credit_total=1.0)), None) is False)
check('F1 unit: box_reconciled never contradicts',
      appmod._box_contradicts(dict(box_reconciled=True,
                                   summary=dict(credit_total=99.0)),
                              dict(deposits_total=1.0)) is False)
check('F1 unit: missing totals never contradict',
      appmod._box_contradicts(dict(summary=dict(credit_total=None)),
                              dict(deposits_total=1.0, withdrawals_total=None)) is False)
check('F1 unit: debit side vs withdrawals+charges',
      appmod._box_contradicts(dict(summary=dict(credit_total=100.0, debit_total=90.0)),
                              dict(deposits_total=100.0, withdrawals_total=80.0,
                                   service_charges=10.0)) is False
      and appmod._box_contradicts(dict(summary=dict(credit_total=100.0, debit_total=90.0)),
                                  dict(deposits_total=100.0, withdrawals_total=80.0,
                                       service_charges=None)) is True)

# F2: ADB edits survive reload — POST /correct then GET the submission
res_m = dict(engine_version=engine.ENGINE_VERSION,
             application=dict(business='Oxford County Homes LLC'),
             accounts=[dict(months=[
                 dict(file='apr.pdf', month='Apr 2026', period_key=202604,
                      last4='1344', adb=21202.0, adb_source='printed'),
                 dict(file='may.pdf', month='May 2026', period_key=202605,
                      last4='1344', adb=None)])])
sid_m = db.save_submission(res_m, [], None)
rc1 = client.post(f'/submissions/{sid_m}/correct',
                  json=dict(corrections=[dict(field_path='months.202605.1344.adb',
                                              old_value=None, new_value=21286)]))
check('F2 correction recorded', rc1.status_code == 200, str(rc1.get_json()))
subm = client.get(f'/submissions/{sid_m}').get_json()
mos = subm['accounts'][0]['months']
check('F2 ADB edit survives reload (adb_source edited)',
      mos[1]['adb'] == 21286.0 and mos[1]['adb_source'] == 'edited', str(mos[1]))
check('F2 untouched month keeps printed adb',
      mos[0]['adb'] == 21202.0 and mos[0]['adb_source'] == 'printed', str(mos[0]))
client.post(f'/submissions/{sid_m}/correct',
            json=dict(corrections=[dict(field_path='months.202605.1344.adb',
                                        old_value=21286, new_value=22000)]))
subm2 = client.get(f'/submissions/{sid_m}').get_json()
check('F2 latest correction wins',
      subm2['accounts'][0]['months'][1]['adb'] == 22000.0,
      str(subm2['accounts'][0]['months'][1]))
client.post(f'/submissions/{sid_m}/correct',
            json=dict(corrections=[dict(field_path='months.Apr 2026.1344.adb',
                                        old_value=21202, new_value=25000)]))
subm3 = client.get(f'/submissions/{sid_m}').get_json()
check('F2 month-label field_path also matches',
      subm3['accounts'][0]['months'][0]['adb'] == 25000.0
      and subm3['accounts'][0]['months'][0]['adb_source'] == 'edited',
      str(subm3['accounts'][0]['months'][0]))
client.post(f'/submissions/{sid_m}/correct',
            json=dict(corrections=[dict(field_path='months.202605.9999.adb',
                                        old_value=None, new_value=1.0)]))
subm4 = client.get(f'/submissions/{sid_m}').get_json()
check('F2 wrong last4 never cross-applies',
      subm4['accounts'][0]['months'][1]['adb'] == 22000.0)

# F3: /edits caps
check('F3 non-string position 400',
      client.post(f'/submissions/{sid}/edits', json=dict(position=123)).status_code == 400)
rl = client.post(f'/submissions/{sid}/edits', json=dict(position='x' * 400))
check('F3 position capped at 300 chars',
      rl.status_code == 200 and rl.get_json().get('position') == 'x' * 300,
      str(len(rl.get_json().get('position') or '')))
big = {'k%d' % i: 'v' * 50 for i in range(200)}      # ~10KB encoded
check('F3 oversize ui_prefs 400',
      client.post(f'/submissions/{sid}/edits', json=dict(ui_prefs=big)).status_code == 400)
ok_prefs = dict(excl_funder=True)
check('F3 small ui_prefs still fine',
      client.post(f'/submissions/{sid}/edits',
                  json=dict(ui_prefs=ok_prefs)).status_code == 200)

# F4: pathological JSON body -> 400, never 500
deep = '[' * 20000 + ']' * 20000
rd = client.post(f'/submissions/{sid}/edits', data=deep,
                 content_type='application/json')
check('F4 deeply nested body -> 400 not 500', rd.status_code == 400, str(rd.status_code))
rj = client.post(f'/submissions/{sid}/edits', data='[1,2,3]',
                 content_type='application/json')
check('F4 non-object JSON body -> 400', rj.status_code == 400, str(rj.status_code))

# F5: unknown sid is 404; a failing write on an EXISTING sid is 500
_orig_set = db.set_edits
db.set_edits = lambda *a, **k: False
try:
    r5 = client.post(f'/submissions/{sid}/edits', json=dict(position='x'))
    check('F5 write failure on existing sid -> 500', r5.status_code == 500,
          str(r5.status_code))
finally:
    db.set_edits = _orig_set
check('F5 unknown sid still 404',
      client.post('/submissions/999999/edits',
                  json=dict(position='x')).status_code == 404)

# ---------------------------------------------------------------------------
# (4b) v3.7.1 HONEST REVENUE — the API must hand the engine's revenue-integrity
# keys to the client untouched, must never coerce a null average to 0, and must
# never let a figure the UI suppresses reach the matcher or the one-pager.
# ---------------------------------------------------------------------------
HON_FULL = dict(
    engine_version=engine.ENGINE_VERSION,
    application=dict(business='Gap Co'), application_file='app.pdf',
    accounts=[dict(bank='chase', last4='1234', account_key='chase:1234', months=[
        dict(file='mar.pdf', month='Mar 2026', period_key=202603, gross=100000.0,
             recon_sum=100000.0, true=100000.0, partial=False),
        dict(file='apr.pdf', month='Apr 2026', period_key=202604, gross=None,
             recon_sum=90000.0, true=90000.0, partial=False)])],
    avg_gross_revenue=100000.0, avg_true_revenue=95000.0, months_in_average=1,
    revenue_complete=False,
    revenue_gaps=[dict(period=202604, account='1234', bank='chase', file='apr.pdf',
                       reason='no printed total and itemization unproven',
                       needs='rep review')],
    revenue_evidence=[dict(period=202603, total=100000.0, tier='printed_tieout',
                           accounts=['chase:1234'])],
    revenue_history=[dict(account='1234', bank='chase', period=202512, gross=80000.0,
                          tier='printed', reason='outside the 4-month window')],
    revenue_window_months=4, revenue_tiers=['printed_tieout'],
    multi_account=True, account_conflict=True,
    account_revenue=[dict(last4='1234', bank='chase', account_key='chase:1234',
                          periods=[dict(period=202603, gross=100000.0,
                                        tier='printed_tieout', in_headline=True)],
                          avg_gross=100000.0, months_backed=1,
                          name_on_statement='GAP CO LLC', role='operating',
                          in_headline=True)],
    reconciliation_status='unreconciled')
sid_hon = db.save_submission(HON_FULL, [], None)
jh = client.get(f'/submissions/{sid_hon}').get_json()
for k in ('revenue_gaps', 'revenue_evidence', 'revenue_complete', 'revenue_history',
          'revenue_window_months', 'revenue_tiers', 'multi_account',
          'account_revenue', 'account_conflict', 'months_in_average'):
    check(f'honesty key passes through untouched: {k}',
          jh.get(k) == HON_FULL[k], f'{k}={jh.get(k)!r}')
check('gap object keeps every field the UI needs',
      set(jh['revenue_gaps'][0]) >= {'period', 'account', 'file', 'reason', 'needs'},
      str(jh['revenue_gaps'][0]))
check('evidence keeps its tier verbatim',
      jh['revenue_evidence'][0]['tier'] == 'printed_tieout', str(jh['revenue_evidence']))
check('account_revenue rides through with per-account figures',
      jh['account_revenue'][0]['avg_gross'] == 100000.0
      and jh['account_revenue'][0]['months_backed'] == 1, str(jh.get('account_revenue')))

# a NULL average must survive as null — never 0, never dropped from the payload
NULL_REV = dict(engine_version=engine.ENGINE_VERSION,
                application=dict(business='Nothing Backed'), application_file='a.pdf',
                accounts=[], avg_gross_revenue=None, avg_true_revenue=250000.0,
                months_in_average=0, revenue_complete=False,
                revenue_gaps=[dict(period=202603, account='1234', bank='chase',
                                   file='mar.pdf',
                                   reason='printed total contradicted by our own read',
                                   needs='rep review')],
                revenue_evidence=[], account_revenue=[], multi_account=False,
                account_conflict=False, revenue_history=[],
                reconciliation_status='unreconciled')
sid_nul = db.save_submission(NULL_REV, [], None)
jn = client.get(f'/submissions/{sid_nul}').get_json()
check('null avg_gross_revenue stays null (key present, not 0)',
      'avg_gross_revenue' in jn and jn['avg_gross_revenue'] is None, str(jn.get('avg_gross_revenue')))
check('months_in_average 0 rides through', jn.get('months_in_average') == 0)
check('_revenue_backed says no when the engine published nothing',
      appmod._revenue_backed(NULL_REV) is False)
check('_revenue_backed says yes on a backed deal',
      appmod._revenue_backed(HON_FULL) is True)
check('_revenue_backed keeps v3.6 behaviour on a pre-3.7 payload',
      appmod._revenue_backed(dict(avg_gross_revenue=None, avg_true_revenue=1000.0)) is True)
check('_revenue_backed: pre-3.7 payload with nothing at all is not backed',
      appmod._revenue_backed(dict(avg_gross_revenue=None, avg_true_revenue=None)) is False)

# the one-pager payload must not carry a figure the screen suppresses
hp = appmod._honest_for_print(NULL_REV)
check('one-pager payload drops the suppressed netted average',
      hp.get('avg_gross_revenue') is None and hp.get('avg_true_revenue') is None, str(hp.get('avg_true_revenue')))
check('_honest_for_print does not mutate the stored submission',
      NULL_REV.get('avg_true_revenue') == 250000.0)
hp2 = appmod._honest_for_print(HON_FULL)
gap_mo = [m for m in hp2['accounts'][0]['months'] if m['period_key'] == 202604][0]
ok_mo = [m for m in hp2['accounts'][0]['months'] if m['period_key'] == 202603][0]
check('one-pager blanks the unbacked month',
      gap_mo['gross'] is None and gap_mo['recon_sum'] is None and gap_mo['true'] is None,
      str(gap_mo))
check('one-pager keeps the backed month intact', ok_mo['gross'] == 100000.0, str(ok_mo))
check('one-pager keeps a backed headline average',
      hp2.get('avg_gross_revenue') == 100000.0, str(hp2.get('avg_gross_revenue')))
check('_honest_for_print is a no-op on a pre-3.7 payload',
      appmod._honest_for_print(dict(avg_gross_revenue=None, avg_true_revenue=5.0))
      == dict(avg_gross_revenue=None, avg_true_revenue=5.0))

# matching: an unbacked revenue is blanked before it reaches matcher.py
_deal = matcher.deal_from_analysis(NULL_REV) if 'matcher' in dir() else None
import matcher as _matcher
check('matcher WOULD have used the suppressed netted figure (why we gate)',
      _matcher.deal_from_analysis(NULL_REV).get('monthly_revenue') == 250000.0)

# /home never quotes an average the deal itself suppresses
jhome = client.get('/home').get_json()
hrow = next((x for x in (jhome.get('deals') or []) if x.get('sid') == sid_nul), None)
check('/home row exists for the unbacked deal', hrow is not None)
if hrow:
    check('/home blanks the unbacked average',
          hrow.get('avg_monthly_revenue') is None, str(hrow.get('avg_monthly_revenue')))
    check('/home flags the row as unverified', hrow.get('revenue_unverified') is True, str(hrow))
hrow2 = next((x for x in (jhome.get('deals') or []) if x.get('sid') == sid_hon), None)
check('/home keeps a backed average untouched',
      hrow2 is not None and hrow2.get('avg_monthly_revenue') == 100000.0
      and 'revenue_unverified' not in hrow2, str(hrow2))

# a deal with NO honesty keys is untouched end to end (v3.6 renders as before)
LEGACY = dict(engine_version=engine.ENGINE_VERSION, application=dict(business='Clean Co'),
              accounts=[], avg_gross_revenue=180000.0, avg_true_revenue=175000.0,
              months_in_average=3, reconciliation_status='reconciled')
sid_leg = db.save_submission(LEGACY, [], None)
jl = client.get(f'/submissions/{sid_leg}').get_json()
check('legacy deal gains no honesty keys',
      not any(k in jl for k in appmod._HON_KEYS), str([k for k in appmod._HON_KEYS if k in jl]))
check('legacy deal keeps its average', jl.get('avg_gross_revenue') == 180000.0)
check('legacy deal gains no revenue_unverified flag', 'revenue_unverified' not in jl)

# ---------------------------------------------------------------------------
# (5) /health keeps reporting the engine's own version (no hardcode)
# ---------------------------------------------------------------------------
jhh = client.get('/health').get_json()
check('/health reports engine.ENGINE_VERSION',
      jhh.get('engine') == engine.ENGINE_VERSION, str(jhh))

# ===========================================================================
# v3.7.3 — approved items 2, 3 and 7 (app/db/onepager side; items 1, 4, 5
# live in test_v37_engine.py)
# ===========================================================================
import zlib as _zlib, base64 as _b64, re as _re
import onepager as _onepager

def _pdf_text(pdf_bytes):
    """Decode the one-pager's content streams (Flate, optionally ASCII85)."""
    chunks = []
    for m in _re.finditer(rb'stream(.*?)endstream', pdf_bytes, _re.S):
        d = m.group(1).strip(b'\r\n')
        for dec in (lambda b: _zlib.decompress(b),
                    lambda b: _zlib.decompress(_b64.a85decode(b, adobe=True)),
                    lambda b: b):
            try:
                chunks.append(dec(d))
                break
            except Exception:
                continue
    return b'\n'.join(chunks)

# ---- item 2: an empty-missing_periods coverage entry (the sweep-exclusion
# note) is NOT "statements missing" anywhere a rep reads ----
SWEEP_NOTE = ('no deposit into this account is revenue - every credit is an '
              'internal transfer from another account on this deal')
RES_SWEEP = dict(engine_version=engine.ENGINE_VERSION,
                 application=dict(business='Sweep Note Co'), accounts=[],
                 coverage_warnings=[dict(account='1292', bank='wells_fargo',
                                         missing_periods=[], note=SWEEP_NOTE)])
sid_sw = db.save_submission(RES_SWEEP, [], None)
hd = db.home_data(57)
row_sw = next((d for d in hd['deals'] if d['sid'] == sid_sw), None)
check('v3.7.3 item 2: sweep-note deal is NOT flagged missing statements',
      row_sw is not None and row_sw['flags']['missing_statements'] is False, str(row_sw))
check('v3.7.3 item 2: no "statements missing" attention line for the sweep note',
      not any(a['sid'] == sid_sw and a['kind'] == 'missing_statements'
              for a in hd['attention']),
      str([a for a in hd['attention'] if a['sid'] == sid_sw]))

RES_GAP = dict(engine_version=engine.ENGINE_VERSION,
               application=dict(business='Real Gap Co'), accounts=[],
               coverage_warnings=[dict(account='0149', bank='wells_fargo',
                                       missing_periods=['Apr 2026', 'May 2026'],
                                       note='statements not provided for these months')])
sid_gap = db.save_submission(RES_GAP, [], None)
hd2 = db.home_data(57)
row_gap = next((d for d in hd2['deals'] if d['sid'] == sid_gap), None)
att_gap = next((a for a in hd2['attention']
                if a['sid'] == sid_gap and a['kind'] == 'missing_statements'), None)
check('v3.7.3 item 2: a REAL coverage gap still flags missing statements',
      row_gap is not None and row_gap['flags']['missing_statements'] is True, str(row_gap))
check('v3.7.3 item 2: the real gap still gets its attention line',
      att_gap is not None and 'Apr 2026' in att_gap['text'], str(att_gap))

# mixed: sweep note FIRST in the list, real gap second — the attention text
# must name the real gap's months, never "some months" off the sweep entry
RES_MIX = dict(engine_version=engine.ENGINE_VERSION,
               application=dict(business='Mixed Cov Co'), accounts=[],
               coverage_warnings=[
                   dict(account='1292', bank='wells_fargo', missing_periods=[],
                        note=SWEEP_NOTE),
                   dict(account='0149', bank='wells_fargo',
                        missing_periods=['Jun 2026'], note='statements not provided')])
sid_mx = db.save_submission(RES_MIX, [], None)
hd3 = db.home_data(57)
att_mx = next((a for a in hd3['attention']
               if a['sid'] == sid_mx and a['kind'] == 'missing_statements'), None)
check('v3.7.3 item 2: mixed list names the real gap, not the sweep note',
      att_mx is not None and 'Jun 2026' in att_mx['text'] and '0149' in att_mx['text'],
      str(att_mx))

# onepager: the sweep note prints ITS OWN words, never "missing — understated"
pdf_sw = _onepager.build(dict(RES_SWEEP, submission_id=sid_sw, statement_count=4,
                              reconciliation_status='reconciled'))
t_sw = _pdf_text(pdf_sw)
check('v3.7.3 item 2: onepager sweep note never reads "revenue understated"',
      b'revenue understated' not in t_sw)
check('v3.7.3 item 2: onepager prints the sweep note\'s own text',
      b'internal transfer' in t_sw)
pdf_gap = _onepager.build(dict(RES_GAP, submission_id=sid_gap, statement_count=4,
                               reconciliation_status='reconciled'))
check('v3.7.3 item 2: onepager still prints a real gap as understated',
      b'revenue understated' in _pdf_text(pdf_gap))

# item 2, UI: the completeness score only docks entries that NAME months
_html = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          'index.html')).read()
check('v3.7.3 item 2: completeness filters empty-missing_periods entries',
      'missing_periods||[]).length' in _html, 'filter not found in index.html')

# ---- item 3: the recurring-mark activity label is three-way ----
RES_MK = dict(engine_version=engine.ENGINE_VERSION,
              application=dict(business='Marks Co'), accounts=[])
sid_mk = db.save_submission(RES_MK, [], None)
for key, mark in (('acme funding', 'mca'), ('gym dues', 'not_mca'),
                  ('coffee card', 'dismiss')):
    rmk = client.post(f'/submissions/{sid_mk}/recurring/mark',
                      json=dict(key=key, mark=mark))
    check(f'v3.7.3 item 3: mark {mark!r} accepted', rmk.status_code == 200,
          str(rmk.get_json()))
acts = [a['text'] for a in db.home_data(57)['activity']]
check("v3.7.3 item 3: 'mca' logs as marked MCA Debt",
      any(t == 'acme funding marked MCA Debt' for t in acts), str(acts))
check("v3.7.3 item 3: 'not_mca' logs as marked Not MCA",
      any(t == 'gym dues marked Not MCA' for t in acts), str(acts))
check("v3.7.3 item 3: 'dismiss' logs as dismissed — never 'marked Not MCA'",
      any(t == 'coffee card dismissed' for t in acts)
      and not any(t == 'coffee card marked Not MCA' for t in acts), str(acts))

# ---- item 7: no "engine" jargon; no zero-count reconcile line ----
RES_V = dict(engine_version=engine.ENGINE_VERSION, submission_id=9,
             application=dict(business='Version Co'), accounts=[],
             statement_count=3, reconciliation_status='unreconciled',
             unreconciled_files=[])
t_v = _pdf_text(_onepager.build(RES_V))
check('v3.7.3 item 7: onepager footer says v<version>, not "engine <version>"',
      (b'v' + engine.ENGINE_VERSION.encode()) in t_v and b'engine' not in t_v.lower(),
      t_v[max(0, t_v.find(b'Submission') - 5):t_v.find(b'Submission') + 120].decode('latin-1', 'replace'))
check('v3.7.3 item 7: zero-count "0 statements did not fully reconcile" suppressed',
      b'did not fully' not in t_v)
RES_V1 = dict(RES_V, unreconciled_files=[dict(file='sept.pdf')])
t_v1 = _pdf_text(_onepager.build(RES_V1))
check('v3.7.3 item 7: a real unreconciled count still prints',
      b'1 statement did not fully' in t_v1)
check('v3.7.3 item 7: index.html header says v<version>, not engine',
      'v${j.engine' in _html and 'engine ${j.engine' not in _html)

# ===========================================================================
# v3.7.8 — rep edits to APPLICATION fields persist everywhere (Paulie: "When I
# manually edit the business name it does not persist once I navigate away")
# ===========================================================================
RES_ED = dict(engine_version=engine.ENGINE_VERSION,
              application=dict(business='Wardsville Branch', fico=680, state='MO',
                               business_source='statements'),
              accounts=[])
sid_ed = db.save_submission(RES_ED, [], None)
red = client.post(f'/submissions/{sid_ed}/correct',
                  json=dict(corrections=[dict(field_path='application.business',
                                              old_value='Wardsville Branch',
                                              new_value='Gerlach Construction LLC')]))
check('v3.7.8 business correction recorded', red.status_code == 200, str(red.get_json()))
jed = client.get(f'/submissions/{sid_ed}').get_json()
check('v3.7.8 edited business survives reload',
      jed['application']['business'] == 'Gerlach Construction LLC',
      str(jed['application'].get('business')))
check('v3.7.8 edit outranks the statement read (source chip dropped)',
      'business_source' not in jed['application']
      and jed['application'].get('business_edited') is True, str(jed['application']))
rows_ed = client.get('/submissions?limit=50').get_json()
row_ed = next((r for r in rows_ed if r['id'] == sid_ed), None)
check('v3.7.8 Vault list shows the edited name immediately',
      row_ed is not None and row_ed['business'] == 'Gerlach Construction LLC', str(row_ed))
hrow_ed = next((d for d in (client.get('/home').get_json().get('deals') or [])
                if d['sid'] == sid_ed), None)
check('v3.7.8 Home row shows the edited name',
      hrow_ed is not None and hrow_ed['business'] == 'Gerlach Construction LLC',
      str(hrow_ed))
client.post(f'/submissions/{sid_ed}/correct',
            json=dict(corrections=[dict(field_path='application.business',
                                        old_value='Gerlach Construction LLC',
                                        new_value='Gerlach Construction')]))
check('v3.7.8 latest business edit wins',
      client.get(f'/submissions/{sid_ed}').get_json()['application']['business']
      == 'Gerlach Construction')
client.post(f'/submissions/{sid_ed}/correct',
            json=dict(corrections=[dict(field_path='application.fico',
                                        old_value=680, new_value='702')]))
jed2 = client.get(f'/submissions/{sid_ed}').get_json()
check('v3.7.8 fico edit persists (typed int)',
      jed2['application']['fico'] == 702, str(jed2['application'].get('fico')))
check('v3.7.8 other application fields untouched',
      jed2['application']['state'] == 'MO')
# a junk-typed correction can never poison the payload
client.post(f'/submissions/{sid_ed}/correct',
            json=dict(corrections=[dict(field_path='application.fico',
                                        old_value=702, new_value='not-a-number')]))
check('v3.7.8 unparseable edit is ignored, prior value kept',
      client.get(f'/submissions/{sid_ed}').get_json()['application']['fico'] == 702)

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
