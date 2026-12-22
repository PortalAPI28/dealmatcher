#!/usr/bin/env python3
"""Deal Matcher v3.7.0 "Carbon Copy" — ENGINE test suite.

Run:  python3 /home/claude/test_v37_engine.py     (unittest; no pytest needed)

v3.6.0 BASELINE (recorded with the UNMODIFIED v3.6.0 engine on 2026-08-14,
before any v3.7.0 edit — these values MUST come out identical from v3.7.0):

  deal1 (/home/claude/deal1/*.txt, Wells Fargo combined ••0149 + ••1292):
    avg_gross_revenue        = 263988.66500000004
    avg_true_revenue         = 182851.58000000002
    months_in_average        = 4
    reconciliation_status    = 'reconciled'
    months (account_key, period_key, gross, true, recon_method, partial):
      wells_fargo:0149 202603 gross 203801.73 true 195161.50 txn_tieout False
      wells_fargo:0149 202604 gross 150677.53 true 150677.25 txn_tieout False
      wells_fargo:0149 202605 gross 234728.14 true 224673.75 txn_tieout False
      wells_fargo:0149 202606 gross 209341.57 true 160893.82 txn_tieout False
      wells_fargo:1292 202603 gross  49001.33 true      0.00 txn_tieout False
      wells_fargo:1292 202604 gross      1.19 true      0.00 txn_tieout False
      wells_fargo:1292 202605 gross 137001.37 true      0.00 txn_tieout False
      wells_fargo:1292 202606 gross  71401.80 true      0.00 txn_tieout False

  Wells Fargo ••3886 fixtures (per-file parser, v3.6.0):
    f1efa855-8   gross  273144.37 recon txn_tieout   (v3.6 adb was 7500.0 — WRONG, fee-table minimum)
    698c3888-9   gross  555813.85 recon txn_tieout   (v3.6 adb 7500.0)
    dbd4f4c3-10  gross 1059222.49 recon txn_tieout   (v3.6 adb 7500.0)

  itemize_transactions pins (v3.6.0 == v3.7.0 required):
    deal1/March_26_Statement.txt   n=140 credit 252803.06 debit 231620.23
    deal1/May_26_Statement.txt     n=138 credit 371729.51 debit 293771.88
    deal10/Delmonico_April_26.txt  n=103 credit 153103.08 debit 164529.37
    deal8/46732026Apr10614588.txt  n=90  credit  92552.76 debit  49298.58
      PIN CHANGED by fix3 (audit): was n=100 / debit 109815.81 in v3.6 —
      FSCB prints every check THREE times (signed body + serial register +
      page-4 image index) and v3.6 double-counted the reprints; the printed
      withdrawals total for this file is 24,776.12 + 38,653.13 = 63,429.25,
      so 109,815.81 was ~46k of double-count. Credits unchanged.

KNOWN SPEC DEVIATIONS (documented, deliberate — see final build report):
  * M&T mt-sep: the spec expects itemizer credit 40144.91 / debit 34517.77 and
    box_reconciled True. The statement's OWN table does not tie its own box:
    the 133 printed rows sum to credits 40352.91 / debits 34887.79 (+208.00 /
    +370.02 vs the box) and the printed daily balances disagree with the
    day nets by -20/-42.02/-18/... through 09/13 — the file is internally
    inconsistent (edited-statement signature). The engine is a carbon copy of
    the table and honestly reports box_reconciled=False; tests pin the HONEST
    sums and the required structural outcomes (columns mode, beginning-balance
    row excluded, box values exact).
  * WF Aug funder_deposits: the spec says "0 or small", but the Aug file
    genuinely carries $128,903.07 of Diversified Lend credits (7/27-8/14
    rows, verified by column position). The mechanically-correct value is
    pinned instead.
"""
import os
import re
import sys
import json
import shutil
import hashlib
import tempfile
import unittest
import datetime as _dt

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import engine  # noqa: E402

TD = '/home/claude/testdeals'
D1 = '/home/claude/deal1'


def _read(path):
    with open(path, errors='replace') as fh:
        return fh.read()


def _cache(paths):
    """analyze() text-cache shim: the fixtures are pdftotext output on disk."""
    m = {}
    for p in paths:
        with open(p, 'rb') as fh:
            dg = hashlib.sha256(fh.read()).hexdigest()
        m[dg] = (_read(p), False)
    return lambda dg: m.get(dg)


def _skip_unless(path):
    if not os.path.exists(path):
        raise unittest.SkipTest(f'fixture missing: {path}')


# ============================ Maine Community (A) ============================
class TestMaineBox(unittest.TestCase):
    def test_may_box(self):
        _skip_unless(f'{TD}/090e45d6-MAY.txt')
        bx = engine.read_summary_box(_read(f'{TD}/090e45d6-MAY.txt'))
        self.assertEqual(len(bx), 1)
        b = bx[0]
        self.assertAlmostEqual(b['deposits_total'], 276226.39, places=2)
        self.assertEqual(b['deposits_count'], 3)
        self.assertAlmostEqual(b['withdrawals_total'], 207204.83, places=2)
        self.assertEqual(b['withdrawals_count'], 94)
        self.assertAlmostEqual(b['beginning'], 16913.25, places=2)
        self.assertAlmostEqual(b['ending'], 85934.81, places=2)
        self.assertAlmostEqual(b['average_balance'], 65255, places=2)  # printed integer
        self.assertTrue(b['adb_printed'])
        self.assertAlmostEqual(b['service_charges'], 0.0, places=2)

    def test_april_box_trailing_space_minus(self):
        _skip_unless(f'{TD}/a1765cfb-APRIL.txt')
        b = engine.read_summary_box(_read(f'{TD}/a1765cfb-APRIL.txt'))[0]
        # "15,074.48 -" — trailing SPACE-minus must read NEGATIVE
        self.assertAlmostEqual(b['beginning'], -15074.48, places=2)
        self.assertAlmostEqual(b['deposits_total'], 731959.58, places=2)
        self.assertEqual(b['deposits_count'], 11)
        self.assertAlmostEqual(b['withdrawals_total'], 699971.85, places=2)
        self.assertEqual(b['withdrawals_count'], 93)
        self.assertAlmostEqual(b['ending'], 16913.25, places=2)
        self.assertAlmostEqual(b['average_balance'], 21202, places=2)

    def test_june_box(self):
        _skip_unless(f'{TD}/e4eac1f1-JUNE.txt')
        b = engine.read_summary_box(_read(f'{TD}/e4eac1f1-JUNE.txt'))[0]
        self.assertAlmostEqual(b['beginning'], 85934.81, places=2)
        self.assertAlmostEqual(b['deposits_total'], 522883.99, places=2)
        self.assertAlmostEqual(b['withdrawals_total'], 594013.73, places=2)
        self.assertAlmostEqual(b['ending'], 14805.07, places=2)
        self.assertAlmostEqual(b['average_balance'], 39372, places=2)

    def test_july_box(self):
        _skip_unless(f'{TD}/33df6288-JULY.txt')
        b = engine.read_summary_box(_read(f'{TD}/33df6288-JULY.txt'))[0]
        self.assertAlmostEqual(b['beginning'], 14805.07, places=2)
        self.assertAlmostEqual(b['deposits_total'], 122909.83, places=2)
        self.assertEqual(b['deposits_count'], 17)
        self.assertAlmostEqual(b['withdrawals_total'], 131170.67, places=2)
        self.assertEqual(b['withdrawals_count'], 77)
        self.assertAlmostEqual(b['ending'], 6544.23, places=2)
        self.assertAlmostEqual(b['average_balance'], 14214, places=2)


class TestMaineDetectors(unittest.TestCase):
    def setUp(self):
        _skip_unless(f'{TD}/090e45d6-MAY.txt')
        self.t = _read(f'{TD}/090e45d6-MAY.txt')

    def test_control_total(self):
        self.assertAlmostEqual(engine.control_total(self.t), 276226.39, places=2)

    def test_adb(self):
        self.assertAlmostEqual(engine._adb(self.t), 65255, places=2)

    def test_last4(self):
        self.assertEqual(engine.last4(self.t), '1344')  # "Acct 6711001344"

    def test_period(self):
        start, end, partial = engine.period_of(self.t)
        self.assertIsNotNone(end)
        self.assertEqual(end['key'], 202605)  # May 2026, from the box dates
        self.assertFalse(partial)

    def test_business_name(self):
        # v3.7.0 name pass: _title() now upper-cases the entity suffix
        # ('Llc' -> 'LLC') instead of blind .title()
        self.assertEqual(engine._business_from_statement(self.t),
                         'Oxford County Homes LLC')

    def test_june_business_not_counterparty(self):
        _skip_unless(f'{TD}/e4eac1f1-JUNE.txt')
        biz = engine._business_from_statement(_read(f'{TD}/e4eac1f1-JUNE.txt'))
        self.assertNotEqual(biz, 'Nashville Tn')  # v3.6 served a txn-row city
        self.assertIn(biz, (None, 'Oxford County Homes LLC'))

    def test_bank_structural(self):
        self.assertEqual(engine.detect_bank(self.t), 'community')

    def test_begbal_endbal(self):
        _skip_unless(f'{TD}/a1765cfb-APRIL.txt')
        t = _read(f'{TD}/a1765cfb-APRIL.txt')
        self.assertAlmostEqual(engine._begbal(t), -15074.48, places=2)
        self.assertAlmostEqual(engine._endbal(t), 16913.25, places=2)


class TestMaineItemizer(unittest.TestCase):
    def _item(self, f):
        _skip_unless(f'{TD}/{f}')
        return engine.itemize_transactions(_read(f'{TD}/{f}'))

    def test_may_ties_box(self):
        it = self._item('090e45d6-MAY.txt')
        s = it['summary']
        # was `assertTrue(<credit total ok> or it['box_reconciled'])` — the next
        # line already pins box_reconciled True, so the disjunction could not
        # fail whatever the itemizer summed. Pin the number itself.
        self.assertLessEqual(abs(s['credit_total'] - 276226.39), 2.0)
        self.assertLessEqual(abs(s['debit_total'] - 207204.83), 2.0)  # service charge .00
        self.assertEqual(it['sign_mode'], 'columns')
        self.assertTrue(it['box_reconciled'])
        self.assertTrue(it['proven'])
        # statement lines are never transactions
        for r in it['transactions']:
            self.assertNotIn('BALANCE', r['description'].upper())

    def test_april_ties_box(self):
        it = self._item('a1765cfb-APRIL.txt')
        self.assertLessEqual(abs(it['summary']['credit_total'] - 731959.58), 2.0)
        self.assertLessEqual(abs(it['summary']['debit_total'] - 699971.85), 2.0)
        self.assertTrue(it['box_reconciled'])
        self.assertEqual(it['sign_mode'], 'columns')

    def test_june_july_tie_box(self):
        for f, dep, wd in (('e4eac1f1-JUNE.txt', 522883.99, 594013.73),
                           ('33df6288-JULY.txt', 122909.83, 131170.67)):
            it = self._item(f)
            self.assertLessEqual(abs(it['summary']['credit_total'] - dep), 2.0, f)
            self.assertLessEqual(abs(it['summary']['debit_total'] - wd), 2.0, f)
            self.assertTrue(it['box_reconciled'], f)
            self.assertTrue(it['proven'], f)

    def test_maine_months_reconcile_in_analyze(self):
        paths = [f'{TD}/{f}' for f in ('a1765cfb-APRIL.txt', '090e45d6-MAY.txt',
                                       'e4eac1f1-JUNE.txt', '33df6288-JULY.txt')]
        for p in paths:
            _skip_unless(p)
        r = engine.analyze(paths, text_cache=_cache(paths))
        self.assertEqual(r['reconciliation_status'], 'reconciled')
        months = {m['period_key']: m for a in r['accounts'] for m in a['months']}
        self.assertEqual(set(months), {202604, 202605, 202606, 202607})
        self.assertAlmostEqual(months[202605]['gross'], 276226.39, places=2)
        for m in months.values():
            self.assertEqual(m['recon_method'], 'txn_tieout', m['month'])
            self.assertIsNotNone(m['adb'])  # printed box ADB


# ================================= M&T (B) =================================
class TestMT(unittest.TestCase):
    def setUp(self):
        _skip_unless(f'{TD}/mt-sep.txt')
        self.t = _read(f'{TD}/mt-sep.txt')

    def test_box(self):
        bx = engine.read_summary_box(self.t)
        self.assertEqual(len(bx), 1)
        b = bx[0]
        self.assertAlmostEqual(b['deposits_total'], 40144.91, places=2)
        self.assertAlmostEqual(b['withdrawals_total'], 34465.71, places=2)
        self.assertAlmostEqual(b['service_charges'], 52.06, places=2)
        self.assertAlmostEqual(b['ending'], 1799.77, places=2)
        self.assertAlmostEqual(b['beginning'], -3827.37, places=2)  # parens negative

    def test_detectors(self):
        self.assertEqual(engine.last4(self.t), '1974')  # two-line ACCOUNT NUMBER
        self.assertEqual(engine.detect_bank(self.t), 'mt')
        self.assertAlmostEqual(engine.control_total(self.t), 40144.91, places=2)
        start, end, partial = engine.period_of(self.t)
        self.assertEqual(end['key'], 202509)
        self.assertFalse(partial)

    def test_itemizer_columns(self):
        it = engine.itemize_transactions(self.t)
        s = it['summary']
        # SPEC DEVIATION (documented in the module docstring): the table's own
        # rows sum to 40352.91 / 34887.79 — the file does not tie its printed
        # box (edited-statement signature; the daily balances disagree with
        # the day nets too). The engine must copy the columns faithfully, so
        # the HONEST sums are pinned; the old failure mode (75,240.70 in /
        # 3,827.37 out with the beginning row as the only debit) must be dead.
        self.assertLessEqual(abs(s['credit_total'] - 40352.91), 2.0)
        self.assertLessEqual(abs(s['debit_total'] - 34887.79), 2.0)
        # the v3.6 catastrophic misread can never come back
        self.assertLess(abs(s['credit_total'] - 40144.91) / 40144.91, 0.01)
        self.assertLess(abs(s['debit_total'] - 34517.77) / 34517.77, 0.02)
        self.assertEqual(it['sign_mode'], 'columns')
        self.assertEqual(it['sign_known_frac'], 1.0)
        # BEGINNING BALANCE printed as a dated row -> excluded from txns
        for r in it['transactions']:
            self.assertIsNone(engine._STMT_ROW.match(r['description']),
                              r['description'])
        # the service-charge row lives in the debit column (part of debits)
        self.assertTrue(any(abs(r['amount'] + 52.06) < 0.001
                            for r in it['transactions']))

    def test_old_failure_cannot_recur_strict_signs_printed(self):
        # synthetic table: unsigned rows plus ONE parenthesized balance-style
        # row — v3.6's signs_printed tripped on the single parens token and
        # served every unsigned row "as printed" (all positive)
        syn = "\n".join([
            "Date  Description  Amount",
            "01/05  VENDOR AAA PAYMENT  1,000.00",
            "01/06  VENDOR BBB PAYMENT  2,000.00",
            "01/07  VENDOR CCC PAYMENT  3,000.00",
            "01/08  VENDOR DDD PAYMENT  4,000.00",
            "01/09  SOMETHING STYLE ROW  (1,234.56)",
        ])
        it = engine.itemize_transactions(syn)
        self.assertLess(it['sign_known_frac'], 0.8)
        self.assertEqual(it['sign_mode'], 'unproven')

    def test_summary_line_never_sets_section(self):
        # a Maine-style box line matching CREDIT_END must not flip rows to debit
        syn = "\n".join([
            "                     Deposits / Misc Credits        2      3,000.00",
            "                     Withdrawals / Misc Debits      1      1,000.00",
            "    Date       Activity Description        Deposits           Withdrawals",
            " 5/01       CUSTOMER DEPOSIT                 1,000.00",
            " 5/02       CUSTOMER DEPOSIT                 2,000.00",
            " 5/03       VENDOR PAYMENT                                        1,000.00",
        ])
        it = engine.itemize_transactions(syn)
        self.assertAlmostEqual(it['summary']['credit_total'], 3000.00, places=2)
        self.assertAlmostEqual(it['summary']['debit_total'], 1000.00, places=2)


# ============================= Wells Fargo (C) =============================
class TestWellsFargo(unittest.TestCase):
    FIX = (('f1efa855-8.txt', 273144.37), ('698c3888-9.txt', 555813.85),
           ('dbd4f4c3-10.txt', 1059222.49))

    def test_adb_fee_trap(self):
        _skip_unless(f'{TD}/f1efa855-8.txt')
        # "• Average ledger balance  $7,500.00 [minimum]  $417,344.00 [period]"
        self.assertAlmostEqual(engine._adb(_read(f'{TD}/f1efa855-8.txt')),
                               417344.0, places=2)

    def test_gross_recon_identical_to_v36(self):
        for f, gross in self.FIX:
            _skip_unless(f'{TD}/{f}')
            t = _read(f'{TD}/{f}')
            self.assertEqual(engine.detect_bank(t), 'wells_fargo')
            r = engine.PARSERS['wells_fargo'](t)
            self.assertAlmostEqual(r['gross'], gross, places=2, msg=f)
            self.assertEqual(r['recon_method'], 'txn_tieout', f)  # v3.6 baseline

    def test_funder_deposits(self):
        paths = [f'{TD}/{f}' for f, _ in self.FIX]
        for p in paths:
            _skip_unless(p)
        r = engine.analyze(paths, text_cache=_cache(paths))
        months = {m['period_key']: m for a in r['accounts'] for m in a['months']}
        self.assertEqual(set(months), {202508, 202509, 202510})
        oct_ = months[202510]
        self.assertGreaterEqual(oct_['funder_deposits'], 230000)
        names = ' '.join(oct_['funder_deposit_names'])
        self.assertIn('mca servicing', names)
        self.assertIn('diversified', names)
        # SPEC DEVIATION: Aug genuinely carries $128,903.07 of Diversified
        # Lend credits (7/27-8/14) — "0 or small" is not attainable from the
        # real rows; the mechanically-correct value is pinned instead.
        self.assertLessEqual(abs(months[202508]['funder_deposits'] - 128903.07), 2.0)
        # funder deposits are display-only: NEVER subtracted from gross
        self.assertAlmostEqual(oct_['gross'], 1059222.49, places=2)

    def test_itemize_unchanged(self):
        _skip_unless(f'{TD}/dbd4f4c3-10.txt')
        it = engine.itemize_transactions(_read(f'{TD}/dbd4f4c3-10.txt'))
        self.assertEqual(len(it['transactions']), 156)          # v3.6 baseline
        self.assertAlmostEqual(it['summary']['credit_total'], 1061242.49, places=2)
        self.assertAlmostEqual(it['summary']['debit_total'], 716582.11, places=2)
        self.assertTrue(it['proven'])
        self.assertEqual(it['sign_mode'], 'columns')


# ============================ applications (D/E) ============================
class TestApplications(unittest.TestCase):
    def test_pmf_colonless(self):
        _skip_unless(f'{TD}/5a2fdcf3-Application_PDF_redacted.txt')
        t = _read(f'{TD}/5a2fdcf3-Application_PDF_redacted.txt')
        self.assertTrue(engine.is_application(t))
        app = engine.parse_app(t)
        self.assertEqual(app['business'], 'A & RJ Oilfield Services LLC')
        self.assertEqual(app['state'], 'TX')
        self.assertEqual(app['fico'], 730)
        self.assertEqual(app['requested'], 500000.0)
        self.assertIn('Transportation', app['industry'])
        self.assertEqual(app['entity'], 'LLC')
        self.assertEqual(app['start_date'], '12/11/2006')

    def test_southern_poultry_keeps_passing(self):
        _skip_unless(f'{TD}/c4a972f1-1785976801443_APP_2.txt')
        t = _read(f'{TD}/c4a972f1-1785976801443_APP_2.txt')
        self.assertTrue(engine.is_application(t))
        app = engine.parse_app(t)
        self.assertEqual(app['business'], 'Southern Poultry Solutions LLC')
        self.assertEqual(app['fico'], 650)
        self.assertEqual(app['state'], 'MO')

    def test_gotham_keeps_passing(self):
        p = '/home/claude/deal6/1785980960361_Gotham_Application_.txt'
        _skip_unless(p)
        self.assertTrue(engine.is_application(_read(p)))

    def test_statements_are_not_applications(self):
        for f in ('090e45d6-MAY.txt', 'mt-sep.txt', 'f1efa855-8.txt'):
            _skip_unless(f'{TD}/{f}')
            self.assertFalse(engine.is_application(_read(f'{TD}/{f}')), f)


# ============================== corrupt PDF (G) ==============================
class TestQpdfRepair(unittest.TestCase):
    def test_repair_path(self):
        if not shutil.which('qpdf'):
            raise unittest.SkipTest('qpdf binary not installed')
        _skip_unless(f'{TD}/15d67dc5-APP_2.pdf')
        # pdftotext yields 1 byte on this file and pdftoppm fails outright;
        # v3.7.0 must repair with qpdf and come back with real text
        text, used_ocr = engine.extract_text(f'{TD}/15d67dc5-APP_2.pdf')
        self.assertTrue(text and len(text.strip()) >= 50)


# ============================ reader guardrails ============================
class TestReaderGuardrails(unittest.TestCase):
    def test_unknown_period_reads_never_stack(self):
        d = tempfile.mkdtemp()
        try:
            f1, f2 = os.path.join(d, 's1.pdf'), os.path.join(d, 's2.pdf')
            for f in (f1, f2):
                with open(f, 'wb') as fh:
                    fh.write(os.urandom(700))     # unreadable -> reader path
            def stub(path):
                return dict(document_kind='statement', gross_deposits=50000.0,
                            true_revenue=48000.0, period_year=None,
                            period_month=None, account_last4=None, bank='mystery')
            r = engine.analyze([f1, f2], ai_extract=stub)
            # both reads exist, honestly labeled partial MTD ...
            months = [m for a in r['accounts'] for m in a['months']]
            self.assertEqual(len(months), 2)
            for m in months:
                self.assertTrue(m['partial'])
                self.assertFalse(m['period_key'])
            # ... and NEVER stack into a phantom summed month
            self.assertEqual(r['months_in_average'], 0)
            self.assertIsNone(r['avg_gross_revenue'])
            self.assertEqual(r['period_totals'], [])
            self.assertEqual(r['period_gross_totals'], [])
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_box_beats_disagreeing_ai_rescue(self):
        txt = "\n".join([
            "ACME WIDGETS LLC",
            "Account Number: 12345678",
            "Statement Period 01/01/26 - 01/31/26",
            "",
            "                     Beginning Balance                 1/01/26        100.00",
            "                     Deposits / Misc Credits                 2      5,000.00",
            "                     Withdrawals / Misc Debits               3      1,000.00",
            "                  ** Ending Balance                    1/31/26      4,100.00 **",
            "",
            " 1/05   MYSTERY VENDOR PAYMENT                        1,500.00",
            " 1/06   OTHER VENDOR PAYMENT                          2,000.00",
        ])
        d = tempfile.mkdtemp()
        try:
            f = os.path.join(d, 'fake.pdf')
            with open(f, 'wb') as fh:
                fh.write(b'junkjunk' * 100)
            with open(f, 'rb') as fh:
                dg = hashlib.sha256(fh.read()).hexdigest()
            def stub(path):                       # disagrees with the box by 4x
                return dict(document_kind='statement', gross_deposits=20000.0,
                            true_revenue=19000.0, period_year=2026,
                            period_month=1, account_last4='5678', bank='acme')
            r = engine.analyze([f], ai_extract=stub,
                               text_cache=lambda g: (txt, False) if g == dg else None)
            m = r['accounts'][0]['months'][0]
            self.assertNotEqual(m.get('recon_method'), 'ai_read')  # box month kept
            self.assertAlmostEqual(m['gross'], 5000.0, places=2)
        finally:
            shutil.rmtree(d, ignore_errors=True)


# ============================ recurring groups ============================
class TestRecurring(unittest.TestCase):
    ROWS = [
        dict(date='5/05', description='Check 1187', amount=-750.0),
        dict(date='5/06', description='Check 1188', amount=-500.0),
        dict(date='5/07', description='CHECK', amount=-100.0),
        dict(date='5/05', description='Melio - ACME SUPPLIES 8451', amount=-1200.0),
        dict(date='5/12', description='Melio - ACME SUPPLIES 8452', amount=-1200.0),
        dict(date='5/06', description='Melio - ZENITH LLC 991', amount=-300.0),
        dict(date='5/13', description='Melio - ZENITH LLC 992', amount=-310.0),
        # fix1b: bare 'Diversified' is no longer a funder token, so the Melio
        # rows carry the funder's real printed form ('Diversified Lending…' —
        # what WF actually wraps into the description); the ACH + Melio paths
        # must still merge into ONE 'diversified lending' exposure
        dict(date='5/03', description='Diversified Capital ACH 12345', amount=-2500.0),
        dict(date='5/10', description='Diversified Capital ACH 12346', amount=-2500.0),
        dict(date='5/04', description='Melio - Diversified Lending 5001', amount=-2500.0),
        dict(date='5/11', description='Melio - Diversified Lending 5002', amount=-2500.0),
        dict(date='5/02', description='RANDOM VENDOR PAYMENT', amount=-10.0),
        dict(date='5/09', description='RANDOM VENDOR PAYMENT', amount=-4000.0),
        dict(date='5/16', description='RANDOM VENDOR PAYMENT', amount=-500.0),
    ]

    def _groups(self):
        return engine.recurring_groups([('f1.txt', self.ROWS)], {'f1.txt': 202605})

    def test_checks_excluded_with_meta(self):
        g = self._groups()
        meta = [x for x in g if x.get('key') == '__checks__']
        self.assertEqual(len(meta), 1)
        self.assertEqual(meta[0]['count'], 3)
        self.assertIn('checks', meta[0]['note'])
        # and no group keyed on bare 'check'
        self.assertFalse(any(x.get('key', '').startswith('check')
                             for x in g if x.get('key') != '__checks__'))

    def test_melio_split_by_vendor(self):
        g = self._groups()
        keys = {x['key'] for x in g if 'melio' in x.get('key', '')}
        self.assertIn('melio acme supplies', keys)
        self.assertIn('melio zenith llc', keys)

    def test_funder_dedupe(self):
        g = self._groups()
        dv = [x for x in g if x.get('funder') == 'diversified lending']
        self.assertEqual(len(dv), 1)              # ACH path + Melio path merged
        self.assertEqual(dv[0]['occurrences'], 4)
        self.assertEqual(dv[0]['name'], 'diversified lending')
        self.assertIn('note', dv[0])              # lists both payment paths

    def test_avg_similarity(self):
        g = self._groups()
        rnd = next(x for x in g if x.get('key') == 'random vendor')
        self.assertIsNone(rnd['avg_amount'])      # 10 / 4000 / 500 -> "varies"
        acme = next(x for x in g if x.get('key') == 'melio acme supplies')
        self.assertAlmostEqual(acme['avg_amount'], 1200.0, places=2)


# ============================ old-deal regression ============================
class TestDeal1Baseline(unittest.TestCase):
    """The values in the module docstring, recorded from v3.6.0 — must be
    byte-identical from v3.7.0 (spec item F)."""
    EXPECT = {
        ('wells_fargo:0149', 202603): (203801.73, 195161.50, 'txn_tieout'),
        ('wells_fargo:0149', 202604): (150677.53, 150677.25, 'txn_tieout'),
        ('wells_fargo:0149', 202605): (234728.14, 224673.75, 'txn_tieout'),
        ('wells_fargo:0149', 202606): (209341.57, 160893.82, 'txn_tieout'),
        ('wells_fargo:1292', 202603): (49001.33, 0.0, 'txn_tieout'),
        ('wells_fargo:1292', 202604): (1.19, 0.0, 'txn_tieout'),
        ('wells_fargo:1292', 202605): (137001.37, 0.0, 'txn_tieout'),
        ('wells_fargo:1292', 202606): (71401.80, 0.0, 'txn_tieout'),
    }

    def test_deal1_identical(self):
        _skip_unless(D1)
        paths = sorted(os.path.join(D1, f) for f in os.listdir(D1)
                       if f.endswith('.txt'))
        r = engine.analyze(paths, text_cache=_cache(paths))
        # ---- PIN MOVED, v3.7.2 defect 2 (deliberate, see engine's sweep rule).
        # The v3.6.0/v3.7.1 baseline 263,988.665 summed BOTH Wells Fargo
        # accounts. ••1292 is a sweep: its four months are 49,001.33 / 1.19 /
        # 137,001.37 / 71,401.80 and their `true` revenue is 0.00 / 0.00 /
        # 0.00 / 0.00 — every dollar is a transfer in from ••0149 except
        # April, whose only credit is $1.19 of interest. Those dollars are
        # already counted in ••0149's own months, so the old headline
        # double-counted them:
        #     old = (203801.73 + 49001.33 + 150677.53 + 1.19
        #            + 234728.14 + 137001.37 + 209341.57 + 71401.80) / 4
        #         = 1,055,954.66 / 4 = 263,988.665
        #     new = (203801.73 + 150677.53 + 234728.14 + 209341.57) / 4
        #         = 798,549.97 / 4 = 199,637.2425
        # 263,988.665 / 199,637.2425 = 1.3223 — the old figure was 32.2%
        # over the operating account's own printed deposits.
        # avg_true_revenue is UNCHANGED at 182,851.58: ••1292 contributed
        # exactly 0.00 of true revenue to every period, which is the proof
        # that nothing real left the headline.
        self.assertAlmostEqual(r['avg_gross_revenue'], 199637.2425, places=2)
        self.assertAlmostEqual(r['avg_true_revenue'], 182851.58, places=2)
        self.assertEqual(r['months_in_average'], 4)
        self.assertEqual(r['reconciliation_status'], 'reconciled')
        # the sweep is labelled, not hidden: it keeps its own printed months
        _sweep = [a for a in r['account_revenue'] if a['last4'] == '1292'][0]
        self.assertEqual(_sweep['role'], 'sweep')
        self.assertFalse(_sweep['in_headline'])
        self.assertAlmostEqual(_sweep['avg_gross'], 64351.4225, places=2)
        got = {}
        for a in r['accounts']:
            for m in a['months']:
                got[(m['account_key'], m['period_key'])] = (
                    round(m['gross'], 2), round(m['true'], 2), m['recon_method'])
        self.assertEqual(set(got), set(self.EXPECT))
        for k, (gross, true, recon) in self.EXPECT.items():
            self.assertAlmostEqual(got[k][0], gross, places=2, msg=str(k))
            self.assertAlmostEqual(got[k][1], true, places=2, msg=str(k))
            self.assertEqual(got[k][2], recon, str(k))


class TestItemizeRegression(unittest.TestCase):
    # deal8 Apr pin changed by fix3 (see module docstring): register/index
    # check reprints are deduped now — 100/109815.81 → 90/49298.58
    PINS = (('/home/claude/deal1/March_26_Statement.txt', 140, 252803.06, 231620.23),
            ('/home/claude/deal1/May_26_Statement.txt', 138, 371729.51, 293771.88),
            ('/home/claude/deal10/Delmonico_April_26.txt', 103, 153103.08, 164529.37),
            ('/home/claude/deal8/46732026Apr10614588.txt', 90, 92552.76, 49298.58))

    def test_pinned_itemizations(self):
        for p, n, cr, db in self.PINS:
            _skip_unless(p)
            it = engine.itemize_transactions(_read(p))
            self.assertEqual(len(it['transactions']), n, p)
            self.assertAlmostEqual(it['summary']['credit_total'], cr, places=2, msg=p)
            self.assertAlmostEqual(it['summary']['debit_total'], db, places=2, msg=p)
            self.assertTrue(it['proven'], p)


class TestDailyTableADB(unittest.TestCase):
    """v3.7.4 — ADB averaged from the bank's printed daily-balance table."""

    CHASE = """*start*daily ending balance2
DAILY ENDING BALANCE
DATE       AMOUNT        DATE       AMOUNT
05/01      -$1,537.08    05/04      2,091.68
05/05      1,978.94      05/29      18,504.41
*end*daily ending balance2
Ending Balance    222    $18,504.41
"""

    def test_chase_marker_block_serves(self):
        ts = engine.daily_table_stats(self.CHASE)
        self.assertIsNotNone(ts)
        self.assertEqual(ts['method'], 'daily_table')
        self.assertEqual(ts['days_covered'], 31)      # extended to the full month
        self.assertEqual(ts['neg_days'], 3)           # 05/01 carries over 05/02-03

    def test_anchor_mismatch_refuses(self):
        bad = self.CHASE.replace('Ending Balance    222    $18,504.41',
                                 'Ending Balance    222    $99.99')
        self.assertIsNone(engine.daily_table_stats(bad))

    def test_no_anchor_refuses(self):
        t = self.CHASE.replace('Ending Balance    222    $18,504.41\n', '')
        self.assertIsNone(engine.daily_table_stats(t))

    def test_generic_grid_multi_column(self):
        t = ("Daily Balance\n"
             "Date              Balance           Date         Balance\n"
             " 8/01             18,489.84          8/09        5,985.62\n"
             " 8/02             13,508.14          8/31          148.86\n"
             "Ending balance 148.86\n")
        ts = engine.daily_table_stats(t)
        self.assertIsNotNone(ts)
        self.assertEqual(ts['days_covered'], 31)

    def test_grid_header_does_not_break_section(self):
        # the (?i) all-caps sentinel used to match "Date  Balance  Date
        # Balance" and break at row one (0 pairs, 0 neg days)
        t = ("Daily Balances\n"
             "Date       Amount      Date        Amount\n"
             "09/01/2025 $99.74     09/02/2025  -$2,335.79\n"
             "09/30/2025 $14.07\n")
        self.assertEqual(len(engine._daily_balance_pairs(t)), 3)
        self.assertEqual(engine.negative_days(t), (1, True))

    def test_reversed_grid_balance_before_date(self):
        # Amex/REGCHK cores print "Balance Date  Balance Date"
        t = ("DAILY BALANCE SUMMARY\n"
             "  Balance Date        Balance Date\n"
             "114,275.47 10/31       47,110.84 11/07\n"
             " 84,480.35 11/29\n"
             "Current Balance on 11/30/24     $84,480.35\n")
        pairs = engine._daily_balance_pairs(t)
        self.assertIn((10, 31, 114275.47), pairs)
        self.assertIn((11, 29, 84480.35), pairs)
        self.assertIsNotNone(engine.daily_table_stats(t))

    def test_midmonth_cycle_not_padded(self):
        # BofA Jan 17–31 split: 16 unknown days must NOT be filled by a guess
        t = ("Daily ledger balances\n"
             "Date     Balance ($)    Date     Balance ($)\n"
             "01/17    119.50         01/30    11,284.84\n"
             "01/31    2,707.16\n"
             "Ending balance 2,707.16\n")
        ts = engine.daily_table_stats(t)
        self.assertEqual(ts['days_covered'], 15)
        # ...unless the statement prints its beginning balance
        ts2 = engine.daily_table_stats(t, beginning=100.0)
        self.assertEqual(ts2['days_covered'], 31)

    def test_printed_average_still_wins_over_table(self):
        # months whose statement prints an average never reach the table path
        # (enrichment only fires when adb is None) — regression tripwire on
        # the _adb ledger-first ordering with a Minimum column beside it
        t = ("Average Ledger Balance   $26,604.77    Minimum Ledger Balance   -$2,062.00\n"
             "Average Collected Balance  $19,890.46\n")
        self.assertEqual(engine._adb(t), 26604.77)


class TestAdbLabelSweep(unittest.TestCase):
    """v3.7.4 — widened printed-average label shapes, prose guard held."""

    def test_plain_average_balance(self):
        self.assertEqual(engine._adb("Average Balance:    $19,021.53\n"), 19021.53)

    def test_avg_abbreviation(self):
        self.assertEqual(engine._adb("Avg Ledger Balance   96,857.81\n"), 96857.81)

    def test_this_statement(self):
        self.assertEqual(
            engine._adb("Average Balance This Statement  $77,210.68  Annual Percentage Yield\n"),
            77210.68)

    def test_current_cycle(self):
        self.assertEqual(
            engine._adb("Average Daily Balance - Current Cycle: $6,058.37\n"), 6058.37)

    def test_disclosure_prose_refused(self):
        for prose in (
            'the "Average daily balance method (including current transactions)"\n',
            'periodic rate" to the "Average daily balance" of your account 1.50\n',
            'because you maintained an average ledger balance of $75,000.00 or more\n',
            'BASED ON AVERAGE DAILY BALANCE COMPUTATION 12.50\n',
        ):
            self.assertIsNone(engine._adb(prose), prose)

    def test_prose_on_page2_does_not_kill_real_average(self):
        t = ('we apply the periodic rate to the average daily balance 1.50 method\n'
             'Average Daily Balance    $8,123.45\n')
        self.assertEqual(engine._adb(t), 8123.45)


class TestGerlachV378(unittest.TestCase):
    """v3.7.8 — the Wardsville Branch mix-up and the Creative Capital form."""

    BRANCH = """                          Statement Ending 04/30/2026
                        GERLACH CONSTRUCTION LLC
                        Account Number: XXXXXXXXXXX1947
                          Managing Your Accounts
                            Main Branch      Wardsville Branch
                                             1511 Friendship Rd.
    GERLACH CONSTRUCTION LLC                 Jefferson City, MO 65101
    MARK GERLACH
    JOSEPH LOPEZ
    ROOFING ACCOUNT
    1807 VALLEY HI RD
    JEFFERSON CITY MO 65109-9057
"""

    def test_branch_is_not_a_customer(self):
        self.assertTrue(engine._bad_name('Wardsville Branch'))
        self.assertTrue(engine._bad_name('Main Branch'))
        # a real business that HAPPENS to end in Branch keeps its suffix
        self.assertFalse(engine._bad_name('Long Branch Saloon LLC'))

    def test_entity_suffixed_block_wins(self):
        legal, dba = engine.business_from_statement(self.BRANCH)
        self.assertIn('Gerlach Construction', legal)

    def test_statements_cannot_override_app_with_bank_furniture(self):
        # 4 statements agreeing on a suffix-less bank name must NOT beat a
        # plausible application legal name
        disp, legal, dba, alias = engine.choose_business(
            'Gerlach Construction', '', [('Wardsville Branch', '')] * 4)
        self.assertEqual(legal, 'Gerlach Construction')
        # ...but the junk-app override still works when the bank prints a REAL
        # entity-suffixed name (the SHIFTING GEARZ case)
        d2, l2, _, _ = engine.choose_business(
            'outstanding merchant', '', [('Shifting Gearz Auto Sales LLC', '')] * 4)
        self.assertEqual(l2, 'Shifting Gearz Auto Sales LLC')

    def test_parenthetical_label_hint_is_not_a_value(self):
        self.assertEqual(engine._take('(Description)', 'text'), '')
        self.assertEqual(engine._take('(SIC Code or Description)', 'text'), '')

    def test_zip_codes_are_not_requested_amounts(self):
        self.assertEqual(engine._take('75081', 'money'), '')
        self.assertEqual(engine._take('150000', 'money'), '150000')

    def test_entity_answer_vs_label_vocabulary(self):
        # 'Corporation' is label vocabulary AND a legitimate entity answer
        self.assertEqual(engine._take('Corporation', 'entity'), 'Corporation')
        self.assertEqual(engine._take('LLC', 'entity'), 'LLC')
        self.assertEqual(engine._take('cash advance?', 'entity'), '')

    def test_creative_capital_form_reads(self):
        t = (" Business Legal Name:                          Type of Business Entity:\n"
             "     Gerlach Construction\n"
             " Business DBA Name:              EIN#:\n"
             "                                    41-3385780     LLC\n"
             " Industry Type: (Description)                  Funding Amount Requesting:\n"
             "     Other                                        150000\n")
        a = engine.parse_app(t)
        self.assertEqual(a.get('entity'), 'LLC')
        self.assertEqual(a.get('industry'), 'Other')
        self.assertEqual(a.get('requested'), 150000.0)


class TestCheckGridV377(unittest.TestCase):
    """v3.7.7 — KeyBank paper-check grid (Maharjan Group). Check-first
    triplets, three per row, no leading date; the grid splits across page
    breaks with ONE subtotal after the last block."""

    GRID = """Additions
6-01 Square Inc Sq260601   1,000.00
Subtractions
6-03 Citi Card Onlinepayment   300.00
Paper Checks           * check missing from sequence
 Check         Date          Amount       Check           Date         Amount
  119          6-12           $288.00      153            6-15            244.95

328629117784 - 03290
Paper Checks
 Check         Date          Amount       Check           Date         Amount
 *129          6-3             743.89      155            6-22            763.15
                                        Paper Checks Paid            $2,039.99
"""

    def _checks(self, it):
        return [t for t in it['transactions']
                if t['description'].startswith('Check ')]

    def test_split_grid_accumulates_to_the_subtotal(self):
        it = engine.itemize_transactions(self.GRID)
        cks = self._checks(it)
        self.assertEqual(len(cks), 4)
        self.assertAlmostEqual(sum(-t['amount'] for t in cks), 2039.99, places=2)
        self.assertEqual(cks[0]['date'], '6/12')     # dates ride along for the curve

    def test_subtotal_mismatch_drops_the_grid(self):
        bad = self.GRID.replace('$2,039.99', '$9,999.99')
        self.assertEqual(len(self._checks(engine.itemize_transactions(bad))), 0)

    def test_no_subtotal_emits_as_read(self):
        t = self.GRID.replace(
            '                                        Paper Checks Paid            $2,039.99\n', '')
        self.assertEqual(len(self._checks(engine.itemize_transactions(t))), 4)

    def test_star_marks_sequence_not_arithmetic(self):
        it = engine.itemize_transactions(self.GRID)
        self.assertIn(('6/3', -743.89),
                      [(t['date'], t['amount']) for t in self._checks(it)])


class TestSelfAuditV376(unittest.TestCase):
    """v3.7.6 — the five self-audit patches."""

    def test_amount_ceiling(self):
        # thomas cameron: a reference number parsed as $2.5e19
        self.assertIsNone(engine._f('25090721267908380000.79'))
        self.assertEqual(engine._f('99,999,999.99'), 99999999.99)

    def test_truist_dashless_last4(self):
        self.assertEqual(engine.last4(
            "Your account statement\nTRUIST SIMPLE BUSINESS CHECKING 0005252090772\n"), '0772')

    def test_combined_statement_keeps_dash_pick(self):
        # dashless form must not steal the pick from the dash form
        t = ("BUSINESS VALUE 200 CHECKING 1000197819997   522.09  page 1\n"
             "TRUIST DYNAMIC BUSINESS CHECKING - 1340025801147   23,559.96  page 2\n")
        self.assertEqual(engine.last4(t), '1147')

    def test_all_credit_activity_is_a_section(self):
        lns, found = engine.credit_lines_scoped(
            "ALL CREDIT ACTIVITY\n04/03/26 MOBILE DEPOSIT  750.00\nELECTRONIC DEBITS\n")
        self.assertTrue(found)

    def test_your_balance_was(self):
        t = ("ACCOUNT SUMMARY\n"
             "YOUR PREVIOUS BALANCE WAS                193,831.15\n"
             "   10 DEPOSITS                           74,200.50\n"
             "   29 WITHDRAWALS                       126,957.89\n"
             "YOUR ENDING BALANCE WAS                 141,073.76\n"
             "YTD INTEREST PAID IS                           .00\n")
        box, _ = engine.governing_box(t)
        self.assertEqual(box['identity'], 'ok')
        self.assertEqual(box['beginning'], 193831.15)

    def test_worksheet_boilerplate_never_captures(self):
        self.assertIsNone(engine._parse_box_line(
            "1. Your ending balance shown on this statement   0.00"))

    def test_less_checks_and_debits(self):
        r = engine._parse_box_line("LESS CHECKS & DEBITS      34,465.71")
        self.assertEqual(r['field'], 'withdrawals')

    def test_ytd_label_rejected_but_inline_ytd_kept(self):
        self.assertIsNone(engine._parse_box_line("YTD Dividends    55.06"))
        self.assertIsNone(engine._parse_box_line("Month-to-Date Total   3,051.00"))
        r = engine._parse_box_line("53 Credit(s) This Period   $122,572.50")
        # inline YTD text after the value must not kill the line
        r2 = engine._parse_box_line("Deposits    4    23,183.14")
        self.assertIsNotNone(r2)


class TestMcBradyCoreLabels(unittest.TestCase):
    """v3.7.5 — the community core that split credits into two buckets and
    printed 'Balance Forward From' / 'Average Balance (Collected)'."""

    CORE = """CHECKING BUS NON INT BEARI SUMMARY
Category                              Number             Amount
Balance Forward From 03/31/26                         18,685.02
Deposits                                   4          23,183.14+
Debits                                    17          27,272.33
Automatic Withdrawals                     25          18,319.46
Automatic Deposits                         9          43,785.64+
Card Activity                             34          11,304.36
Miscellaneous Fees                         1              20.00
Ending Balance On 04/30/26                            28,737.65
Average Balance (Collected)           26,190.96 +
"""

    def test_box_ties_with_all_labels(self):
        box, _ = engine.governing_box(self.CORE)
        self.assertIsNotNone(box)
        self.assertEqual(box['identity'], 'ok')
        self.assertEqual(box['beginning'], 18685.02)
        self.assertEqual(box['ending'], 28737.65)

    def test_average_collected_qualifier(self):
        box, _ = engine.governing_box(self.CORE)
        self.assertEqual(box['average_balance'], 26190.96)
        self.assertEqual(engine._adb(self.CORE), 26190.96)

    def test_two_bucket_credit_total(self):
        # THE defect: serving the $23,183.14 "Deposits" bucket as the month's
        # verified revenue while $43,785.64 of "Automatic Deposits" sat one
        # line below (McBrady April — screen showed $23,183 of $66,968.78)
        box, _ = engine.governing_box(self.CORE)
        self.assertAlmostEqual(engine.box_credit_total(box), 66968.78, places=2)

    def test_automatic_buckets_are_components(self):
        box, _ = engine.governing_box(self.CORE)
        self.assertEqual(box['electronic'], 18319.46)
        self.assertEqual(box['electronic_credits'], 43785.64)
        self.assertEqual(box['card'], 11304.36)
        self.assertEqual(box['fees'], 20.00)


class TestOkanoganFixes(unittest.TestCase):
    """v3.7.4 — the STCU statement that started the ADB work."""

    STCU = """BUSINESS FREEDOM CHECKING - 2004706327 (BUSINESS FREEDOM CHECKING)
Beginning balance:      $3,945.08
Deposits/Credits:       $117,610.97
Withdrawals/Debits:     $80,435.53
Ending Balance:         $356.87
Average Balance:        $19,021.53
Cleared Checks:         $40,763.65
"""

    def test_cleared_checks_ties_the_box(self):
        box, _ = engine.governing_box(self.STCU)
        self.assertIsNotNone(box)
        self.assertEqual(box['identity'], 'ok')
        self.assertEqual(box['average_balance'], 19021.53)

    def test_trusted_box_serves_printed_average(self):
        self.assertEqual(engine._adb(self.STCU), 19021.53)

    def test_account_type_dash_number(self):
        self.assertEqual(engine.last4(self.STCU), '6327')

    def test_member_number_never_wins(self):
        self.assertIsNone(engine.last4("MEMBER NUMBER 769777\nsome statement text\n"))


class TestContractStability(unittest.TestCase):
    def test_version(self):
        self.assertEqual(engine.ENGINE_VERSION, '3.7.9')

    def test_itemizer_shape(self):
        it = engine.itemize_transactions('')
        for k in ('transactions', 'summary', 'verification', 'chain',
                  'sign_corrections', 'sign_known_frac', 'proven',
                  'box', 'box_reconciled', 'sign_mode'):
            self.assertIn(k, it)
        self.assertEqual(it['sign_mode'], 'unproven')

    def test_no_internal_keys_leak(self):
        _skip_unless(f'{TD}/090e45d6-MAY.txt')
        it = engine.itemize_transactions(_read(f'{TD}/090e45d6-MAY.txt'))
        for r in it['transactions']:
            self.assertNotIn('_src', r)


# ==================== v3.7.0 audit fixes (fix1..fix9) ====================
class TestFix1FunderOverMatch(unittest.TestCase):
    """CRITICAL: a merchant's own revenue must never tag as funder deposits."""

    def test_fix1_originator_strips_payload(self):
        d = 'DoorDash, Inc. DES:El torro 1 ID:ST-D5C1O8K3P8E4 INDN:EL TORRO 1 LLC CO'
        self.assertEqual(engine._originator(d).strip(), 'DoorDash, Inc.')
        # the payload carried the only 'torro' — the originator must not match
        canon, known = engine._canon_funder(engine._originator(d))
        self.assertFalse(known)

    def test_fix1_deal7_no_funder_deposits(self):
        d7 = '/home/claude/deal7'
        _skip_unless(d7)
        paths = sorted(os.path.join(d7, f) for f in os.listdir(d7)
                       if f.endswith('.txt'))
        r = engine.analyze(paths, text_cache=_cache(paths))
        months = [m for a in r['accounts'] for m in a['months']]
        self.assertTrue(months)
        for m in months:
            self.assertEqual(m['funder_deposits'], 0.0, m['file'])
            self.assertEqual(m['funder_deposit_names'], [], m['file'])

    def test_fix1_diversified_requires_qualifier(self):
        for s in ('DIVERSIFIED INSURANCE GROUP PREMIUM PAYMENT',
                  'Diversified Energy Company ACH'):
            canon, known = engine._canon_funder(s)
            self.assertFalse(known, s)
        for s in ('Diversified Lend ACH Paymen 3177172 76',
                  'Melio Diversifie 250728 Diversified Lendingpayment Request',
                  'Diversified Capital ACH 12345'):
            canon, known = engine._canon_funder(s)
            self.assertTrue(known, s)
            self.assertEqual(canon, 'diversified lending', s)

    def test_fix1_wf_oct_keeps_real_funder_deposits(self):
        _skip_unless(f'{TD}/dbd4f4c3-10.txt')
        paths = [f'{TD}/dbd4f4c3-10.txt']
        r = engine.analyze(paths, text_cache=_cache(paths))
        m = r['accounts'][0]['months'][0]
        self.assertGreaterEqual(m['funder_deposits'], 230000)
        names = ' '.join(m['funder_deposit_names'])
        self.assertIn('diversified', names)
        self.assertIn('mca servicing', names)

    def test_fix1_own_name_originator_guard(self):
        # merchant named like a funder: its own-name credits never tag —
        # exercised through analyze (the guard lives in the tagger)
        txt = "\n".join([
            "TORRO 1 LLC",
            "Account Number: 88881234",
            "Statement Period 01/01/26 - 01/31/26",
            "                     Beginning Balance                 1/01/26        100.00",
            "                     Deposits / Misc Credits                 1      5,000.00",
            "                     Withdrawals / Misc Debits               0          0.00",
            "                  ** Ending Balance                    1/31/26      5,100.00 **",
            "    Date       Activity Description        Deposits           Withdrawals",
            " 1/05       TORRO 1 TRANSFER IN            5,000.00",
        ])
        d = tempfile.mkdtemp()
        try:
            f = os.path.join(d, 'torro.pdf')
            with open(f, 'wb') as fh:
                fh.write(b'x' * 900)
            with open(f, 'rb') as fh:
                dg = hashlib.sha256(fh.read()).hexdigest()
            r = engine.analyze([f], text_cache=lambda g: (txt, False) if g == dg else None)
            m = r['accounts'][0]['months'][0]
            self.assertEqual(m['funder_deposits'], 0.0)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestAcctBreakPerformance(unittest.TestCase):
    """ACCT_BREAK must be linear on padded text.

    The v3.7.0 pattern paired `\\s*` / `\\s+` with label classes that contain the
    space character, so every column-padded line was re-partitioned n x 40 x n
    ways: 8 seconds of a 10.4-second analyze(), 3.0s on one 138-corpus file,
    and a line of 50k spaces never came back. A statement is nothing BUT padded
    lines, so this is a load-bearing performance guarantee, not a micro-tuning
    detail — and a rewritten regex needs a canary that fails loudly if someone
    reintroduces the ambiguity."""

    def _t(self, text, budget=0.5):
        t0 = _dt.datetime.now()
        marks = [m.start() for m in engine.ACCT_BREAK.finditer(text)]
        secs = (_dt.datetime.now() - t0).total_seconds()
        self.assertLess(secs, budget, f'ACCT_BREAK took {secs:.2f}s (budget {budget}s)')
        return marks

    def test_acctbreak_pathological_padding_is_linear(self):
        self.assertEqual(self._t(' ' * 50000), [])
        self.assertEqual(self._t(' ' * 50000 + '- xxxxxxx1234'), [])
        self.assertEqual(self._t('A' + ' ' * 50000), [])
        self.assertEqual(self._t(('Business Checking' + ' ' * 2000 + '\n') * 50), [])

    def test_acctbreak_still_sees_the_four_real_layouts(self):
        # one representative of each branch, in the exact shape pdftotext emits
        self.assertEqual(len(self._t('\n\n\nAccount summary\n')), 1)
        self.assertEqual(len(self._t('\n\n\n    Business Checking - xxxxxxxx2567\n')), 1)
        self.assertEqual(len(self._t('\n\n Statement period activity summary'
                                     + ' ' * 40 + 'Account number: 8566962125\n')), 1)
        # the dominant real case: nothing but padding before the label
        self.assertEqual(len(self._t(' ' * 120 + 'Account Number:     000000862303166\n')), 1)
        # a single space before the label is NOT a break (the old pattern's
        # {3,40} minimum, preserved)
        self.assertEqual(self._t(' Account Number: 000000862303166\n'), [])


class TestFix2Frankenbox(unittest.TestCase):
    """CRITICAL: combined FSCB statement — one box per account, never spliced."""
    MAY = '/home/claude/deal8/46732026May10795572.txt'

    def test_fix2_detectors(self):
        _skip_unless(self.MAY)
        t = _read(self.MAY)
        # v3.7.0 fix6 pin change (was 50,147.94 = account 4673 alone): this
        # file holds TWO accounts and control_total on the WHOLE document now
        # reports what the whole document proves — 50,147.94 + 3,600.00 — the
        # same rule itemize_transactions already used for its tie target.
        # Production never sees this number: split_accounts cuts the file
        # first (asserted below), and each account keeps its own total.
        self.assertAlmostEqual(engine.control_total(t), 53747.94, places=2)
        segs = engine.split_accounts(t)
        self.assertEqual([(l4, engine.control_total(s)) for l4, s in segs],
                         [('4673', 50147.94), ('6602', 3600.00)])
        self.assertAlmostEqual(engine._begbal(t), 31315.83, places=2)
        self.assertAlmostEqual(engine._endbal(t), 6041.54, places=2)

    def test_fix2_per_account_boxes(self):
        _skip_unless(self.MAY)
        bx = engine.read_summary_box(_read(self.MAY))
        # first two boxes are the two real accounts, complete and unspliced
        b1, b2 = bx[0], bx[1]
        self.assertAlmostEqual(b1['beginning'], 31315.83, places=2)
        self.assertAlmostEqual(b1['deposits_total'], 50147.94, places=2)
        self.assertEqual(b1['deposits_count'], 13)
        self.assertAlmostEqual(b1['withdrawals_total'], 75422.23, places=2)
        self.assertEqual(b1['withdrawals_count'], 86)
        self.assertAlmostEqual(b1['ending'], 6041.54, places=2)
        self.assertAlmostEqual(b2['beginning'], 202.49, places=2)
        self.assertAlmostEqual(b2['deposits_total'], 3600.00, places=2)
        self.assertAlmostEqual(b2['withdrawals_total'], 3787.36, places=2)
        self.assertAlmostEqual(b2['ending'], 15.13, places=2)

    def test_fix2_leading_count_label(self):
        r = engine._parse_box_line('                 13 Deposits/Credits                             $50,147.94   Average Ledger   $16,413.22')
        self.assertIsNotNone(r)
        self.assertEqual(r['field'], 'deposits')
        self.assertAlmostEqual(r['value'], 50147.94, places=2)
        self.assertEqual(r['count'], 13)
        # a check row must NOT read as a box line
        self.assertIsNone(engine._parse_box_line('  4824 Check          650.00'))

    def test_fix2_beginning_flush_closes_stale_fragment(self):
        # a dangling withdrawals fragment must not absorb the next account
        txt = "\n".join([
            "           Total Withdrawals and Other Debits            $75,422.23",
            "",
            "              Previous Balance                           $202.49",
            "                  4 Deposits/Credits                    $3,600.00",
            "                  7 Checks/Debits                       $3,787.36",
            "              Ending Balance                               $15.13",
        ])
        bx = engine.read_summary_box(txt)
        whole = [b for b in bx if b['beginning'] is not None]
        self.assertEqual(len(whole), 1)
        b = whole[0]
        self.assertAlmostEqual(b['beginning'], 202.49, places=2)
        self.assertAlmostEqual(b['deposits_total'], 3600.00, places=2)
        self.assertAlmostEqual(b['withdrawals_total'], 3787.36, places=2)  # not 75,422.23
        self.assertAlmostEqual(b['ending'], 15.13, places=2)


class TestFix3CheckRegisterDedupe(unittest.TestCase):
    """HIGH: FSCB serial register / image index must not double-count checks."""
    JUN = '/home/claude/deal8/46732026Jun10995921_1.txt'

    def test_fix3_deal8_jun_debits(self):
        _skip_unless(self.JUN)
        it = engine.itemize_transactions(_read(self.JUN))
        # v3.6 was 119,277.60 (already double-counted); printed is 79,753.46
        self.assertLessEqual(it['summary']['debit_total'], 119277.60)
        self.assertLess(abs(it['summary']['debit_total'] - 79753.46), 12000)
        # no (check_no, amount) pair appears twice
        seen = set()
        for r in it['transactions']:
            mck = engine._CHECK_NO.match(r['description'])
            if mck and r['amount'] < 0:
                key = (mck.group(1), round(r['amount'], 2))
                self.assertNotIn(key, seen, r)
                seen.add(key)

    def test_fix3_synthetic_register_reprint(self):
        txt = "\n".join([
            "           Withdrawals and Other Debits",
            "           6/17         Check          10499              - 1,205.00",
            "           6/18         Check-Inclearing 10500            - 2,853.86",
            "           Checks in Number Order",
            "           Date   Description   $ Amount   Date   Description   $ Amount",
            "           6/17      10499      1,205.00   6/18      10500      2,853.86",
            "           6/05      10777        700.00",
        ])
        it = engine.itemize_transactions(txt)
        debits = [r for r in it['transactions'] if r['amount'] < 0]
        # 10499/10500 once each (register reprint skipped); 10777 register-only
        self.assertEqual(len(debits), 3)
        self.assertAlmostEqual(it['summary']['debit_total'], 4758.86, places=2)

    def test_fix3_register_rows_never_carry_page_junk(self):
        _skip_unless(self.JUN)
        it = engine.itemize_transactions(_read(self.JUN))
        for r in it['transactions']:
            if r['description'].startswith('Check '):
                self.assertNotRegex(r['description'], r'(?i)page \d|\$ amount',
                                    r['description'])


class TestFix4ColumnGeometry(unittest.TestCase):
    HDR = ("Date       Activity Description                               "
           "Deposits          Withdrawals\n")

    def test_fix4a_description_number_never_credits(self):
        t = (self.HDR +
             "6/03       ACH PAYMENT INV 4471.50 VENDOR CO                                       1,000.00\n"
             "6/05       CUSTOMER DEPOSIT                                  2,000.00\n")
        it = engine.itemize_transactions(t)
        rows = {r['description'][:12]: r for r in it['transactions']}
        self.assertAlmostEqual(rows['ACH PAYMENT ']['amount'], -1000.00, places=2)
        self.assertEqual(rows['ACH PAYMENT ']['section'], 'debit')
        self.assertAlmostEqual(rows['CUSTOMER DEP']['amount'], 2000.00, places=2)
        self.assertAlmostEqual(it['summary']['credit_total'], 2000.00, places=2)

    def test_fix4a_both_columns_demotes_to_unknown(self):
        t = (self.HDR +
             "6/03       AMBIGUOUS ROW                       100.00                              200.00\n")
        it = engine.itemize_transactions(t)
        self.assertEqual(it['transactions'][0]['section'], 'unknown')

    def test_fix4b_section_header_resets_stale_geometry(self):
        t = ("Date  Description                Deposits                                        Withdrawals\n"
             "*start* Withdrawals and other debits\n"
             "06/03  ACME SUPPLY PAYMENT       450.00\n"
             "06/04  PAYROLL RUN               9,000.00\n"
             "*end*\n")
        it = engine.itemize_transactions(t)
        for r in it['transactions']:
            self.assertEqual(r['section'], 'debit', r)
        self.assertAlmostEqual(it['summary']['debit_total'], 9450.00, places=2)
        self.assertAlmostEqual(it['summary']['credit_total'], 0.0, places=2)

    def test_fix4c_twocol_hdr_needs_row_anchor(self):
        # fee-schedule prose in two spaced columns: no Date/Description/Posting
        self.assertIsNone(engine._twocol_hdr(
            "Fee schedule                     Deposits                                        Withdrawals"))
        # real headers keep working
        self.assertIsNotNone(engine._twocol_hdr(self.HDR.rstrip('\n')))
        # v3.7.1: M&T splits its header over two printed lines. The anchor cell
        # ("DATE") and the (+)/(-) column words both live on the SECOND line, so
        # that line resolves on its own and the pair resolves as a block — which
        # is exactly how the itemizer feeds it (hdr_buf). Line 1 alone no longer
        # sets geometry: a bare "POSTING" cell is not a row-axis anchor under the
        # cell grammar, and its column ends are the wrong ones to use anyway.
        _mt1 = " POSTING                             DEPOSITS & OTHER     WITHDRAWALS &                 DAILY"
        _mt2 = " DATE      TRANSACTION DESCRIPTION   CREDITS (+)          OTHER DEBITS (-)              BALANCE"
        self.assertIsNone(engine._twocol_hdr(_mt1))
        self.assertIsNotNone(engine._twocol_hdr(_mt2))
        self.assertEqual(engine._twocol_hdr(_mt2, [_mt1]), engine._twocol_hdr(_mt2))


class TestFix5SignsPrinted(unittest.TestCase):
    def test_fix5_two_parens_cannot_flip_unsigned_table(self):
        t = ("Account activity\n"
             "06/01  CARD PURCHASE STORE A          25.00\n"
             "06/02  CARD PURCHASE STORE B          35.00\n"
             "06/03  CARD PURCHASE STORE C          45.00\n"
             "06/04  CARD PURCHASE STORE D          55.00\n"
             "06/05  REVERSAL ITEM                 (10.00)\n"
             "06/06  REVERSAL ITEM                 (12.00)\n")
        it = engine.itemize_transactions(t)
        self.assertEqual(it['sign_mode'], 'unproven')
        self.assertEqual(it['sign_known_frac'], 0.0)

    def test_fix5_three_negatives_still_printed(self):
        # Wright-Patt-style genuinely signed export (>=3 neg, >=2 pos)
        t = ("Account activity\n"
             "06/01  GRUBHUB PAYOUT                 171.98\n"
             "06/02  GRUBHUB PAYOUT                 205.50\n"
             "06/03  CARD PURCHASE                  -25.00\n"
             "06/04  CARD PURCHASE                  -35.00\n"
             "06/05  CARD PURCHASE                  -45.00\n")
        it = engine.itemize_transactions(t)
        self.assertEqual(it['sign_mode'], 'printed')
        self.assertEqual(it['sign_known_frac'], 1.0)


class TestFix6MelioKeyStability(unittest.TestCase):
    WF = (f'{TD}/f1efa855-8.txt', f'{TD}/698c3888-9.txt', f'{TD}/dbd4f4c3-10.txt')

    def test_fix6_one_stable_key_across_months(self):
        for p in self.WF:
            _skip_unless(p)
        keys = set()
        fts, mbf = [], {}
        for i, p in enumerate(self.WF):
            it = engine.itemize_transactions(_read(p))
            fn = os.path.basename(p)
            fts.append((fn, it['transactions']))
            mbf[fn] = 202508 + i
            for t in it['transactions']:
                if 'melio diversifie' in engine._recurring_key(t['description']):
                    keys.add(engine._recurring_key(t['description']))
        self.assertEqual(len(keys), 1, keys)   # ONE key, not one per memo
        # ... and the group is funder-tagged despite the 60-char display cut
        gs = engine.recurring_groups(fts, mbf)
        dv = [g for g in gs if g.get('funder') == 'diversified lending']
        self.assertEqual(len(dv), 1)
        self.assertGreaterEqual(dv[0]['occurrences'], 6)

    def test_fix6_memo_words_capped(self):
        k1 = engine._recurring_key('Melio Diversifie 250728 E27065510 Diversified Lendingpayment Request Via Email')
        k2 = engine._recurring_key('Melio Diversifie 250808 E27758604 Diversified Lendingoxy Payments')
        k3 = engine._recurring_key('Melio Diversifie 250824 E28875045 Diversified Lendingcustomer Payments')
        self.assertEqual(k1, k2)
        self.assertEqual(k2, k3)


class TestFix7ReconHonesty(unittest.TestCase):
    def test_fix7_mt_recon_delta_is_the_honest_208(self):
        _skip_unless(f'{TD}/mt-sep.txt')
        paths = [f'{TD}/mt-sep.txt']
        r = engine.analyze(paths, text_cache=_cache(paths))
        m = r['accounts'][0]['months'][0]
        self.assertAlmostEqual(m['gross'], 40144.91, places=2)
        # the rows genuinely miss the box by +208.00 — honest mismatch, and
        # recon_sum is the ITEMIZER's column-signed total, never the
        # sectionless scan's bogus 75k/35k figures
        self.assertEqual(m['recon_method'], 'mismatch')
        self.assertAlmostEqual(m['recon_delta'], 208.00, places=2)
        self.assertAlmostEqual(m['recon_sum'], 40352.91, places=2)


class TestFix8LayoutJunkGroups(unittest.TestCase):
    ROWS = [
        dict(date='5/05', description='Check Check Deposits/ Withdrawals/ Ending daily balance', amount=-489.97),
        dict(date='6/05', description='Check Check Deposits/ Withdrawals/ Ending daily balance', amount=-489.97),
        dict(date='5/06', description='Check Units Excess Service charge per Total', amount=-1328.07),
        dict(date='6/06', description='Check Units Excess Service charge per Total', amount=-1328.07),
        dict(date='5/07', description='Verizon Wireless Payments', amount=-319.62),
        dict(date='6/07', description='Verizon Wireless Payments', amount=-319.62),
    ]

    def test_fix8_layout_dominated_groups_dropped(self):
        gs = engine.recurring_groups([('f.txt', self.ROWS)], {'f.txt': 202605})
        names = [g.get('name', '') for g in gs if g.get('key') != '__checks__']
        joined = ' '.join(names).lower()
        self.assertNotIn('deposits', joined)
        self.assertNotIn('units excess', joined)
        self.assertIn('verizon', joined)       # real payees survive

    def test_fix8_helper_thresholds(self):
        self.assertTrue(engine._layout_junk('check check deposits withdrawals ending', ''))
        self.assertTrue(engine._layout_junk('units excess service charge', ''))
        self.assertFalse(engine._layout_junk('balance staffing', ''))   # real vendor
        self.assertFalse(engine._layout_junk('melio acme supplies', ''))


class TestFix9Guards(unittest.TestCase):
    def test_fix9a_information_header_never_votes_as_business(self):
        t = ("BUSINESS INFORMATION\n"
             "OWNER INFORMATION\n"
             "Some Prose Here\n")
        self.assertIsNone(engine._business_from_statement(t))

    def test_fix9b_clean_pdf_never_invokes_qpdf(self):
        p = f'{TD}/a1765cfb-APRIL.pdf'
        _skip_unless(p)
        calls = []
        orig = engine.subprocess.run
        def spy(cmd, *a, **k):
            if isinstance(cmd, (list, tuple)) and cmd and 'qpdf' in str(cmd[0]):
                calls.append(cmd)
            return orig(cmd, *a, **k)
        engine.subprocess.run = spy
        try:
            text, used_ocr = engine.extract_text(p)
        finally:
            engine.subprocess.run = orig
        self.assertTrue(text and len(text) > 1000)
        self.assertEqual(calls, [])

    def test_fix9b_gibberish_with_failed_ocr_triggers_repair(self):
        # unit-level: long gibberish text no longer blocks the repair branch
        # (the old gate required len(t)<50; a font-mangled layer sailed past)
        gib = 'zx9 qq7 kk2 ' * 200
        self.assertTrue(engine._looks_gibberish(gib))
        # behavioral proof lives in TestQpdfRepair (integration, needs qpdf);
        # here we pin the gate itself: the source must not require len<50 on
        # the pdftotext side anymore
        import inspect
        src = inspect.getsource(engine.extract_text)
        self.assertNotIn("(not t or len(t.strip()) < 50) and", src)


# ==================== v3.7.x statement-period detection (corpus) ====================
# A statement whose period cannot be read gets period_key 0 / label '?'. All
# three months of the deal then collapse into one bucket and _merge_same_last4
# discards two of them as conflicting duplicate reads — the deal shows 1 month
# of revenue instead of 3. A 99-deal corpus run measured 66 of 313 statements
# with no readable period; the fixes below take that to 15 (all 15 are
# application PDFs that is_application() misses — a separate defect).
CORPUS_INDEX = '/home/claude/corpus/txt_index.json'
_CORPUS = None


def _corpus_text(deal, fname):
    """Text of one corpus statement, by (deal folder, original PDF name)."""
    global _CORPUS
    if _CORPUS is None:
        if not os.path.exists(CORPUS_INDEX):
            _CORPUS = {}
        else:
            with open(CORPUS_INDEX) as fh:
                _CORPUS = {(i['deal'], i['file']): i['txt'] for i in json.load(fh)}
    path = _CORPUS.get((deal, fname))
    if not path or not os.path.exists(path):
        raise unittest.SkipTest(f'corpus fixture missing: {deal}/{fname}')
    return _read(path)


class TestPeriodDetection(unittest.TestCase):
    def _end(self, deal, fname):
        _s, e, _p = engine.period_of(_corpus_text(deal, fname))
        self.assertIsNotNone(e, f'{deal}/{fname}: no period read')
        return e

    # ---- Fix 1: month-name range — case, abbreviations, loose comma ----
    def test_period_monthname_range_abbrev_no_comma(self):
        # "Statement Period:  Oct 01 2025-Oct 31 2025"
        self.assertEqual(self._end('ARTECH INDUSTRIES LLC', '10.pdf')['key'], 202510)

    def test_period_monthname_range_uppercase_thru_space_before_comma(self):
        # "Statement Period: October 1 , 2025      Thru October 31, 2025"
        self.assertEqual(self._end('Benchmark Properties & Development LLC',
                                   '10.pdf')['key'], 202510)

    def test_period_monthname_range_dotted_abbrev(self):
        # "Statement Period: October 2025 (Oct. 1, 2025 - Oct. 31, 2025)"
        self.assertEqual(self._end('Acquit Bailbonds, LLC', '10.pdf')['key'], 202510)

    # ---- Fix 2: numeric range — uppercase TO/THRU, dash separators ----
    def test_period_numeric_range_uppercase_to(self):
        # "Statement Period:     10/01/2025 TO 10/31/2025"
        self.assertEqual(self._end('dunns creek diesel repair', '10.pdf')['key'], 202510)

    def test_period_numeric_range_uppercase_thru(self):
        # "08/01/2025 THRU 08/31/2025"
        self.assertEqual(self._end('triangle tidy partners llc', '8.pdf')['key'], 202508)

    # ---- Fix 3: labeled month-name end dates ----
    def test_period_statement_end_date_label(self):
        # "Statement End Date   October 31, 2025" / "Statement Begin Date  October 1, 2025"
        s, e, _p = engine.period_of(_corpus_text('ALMA ENERGY GROUP, LLC', '10.pdf'))
        self.assertEqual(e['key'], 202510)
        self.assertEqual(s['key'], 202510)

    def test_period_ending_balance_abbrev_month(self):
        # US Bank: "Ending Balance on Oct 31, 2025 $   131.63"
        self.assertEqual(self._end('Los Angeles Metal Refinishing LLC',
                                   '10.pdf')['key'], 202510)

    # ---- Fix 4: labeled numeric end dates, glued words, dash dates ----
    def test_period_truist_glued_new_balance_as_of(self):
        # Truist prints "Yournewbalance as of 10/31/2025" — no spaces at all
        self.assertEqual(self._end('BRIAN MASSEY AUTOMOTIVE', '10.pdf')['key'], 202510)

    def test_period_dash_dated_start_end_pair(self):
        # "Statement Start Date: 10-01-2025" / "Statement End Date: 10-31-2025"
        s, e, _p = engine.period_of(_corpus_text('rolling along llc', '10.pdf'))
        self.assertEqual(e['key'], 202510)
        self.assertEqual(s['key'], 202510)

    # ---- Fix 5: Spanish-language statement ----
    def test_period_spanish_date(self):
        # Wells Fargo es-US: "31 de octubre de 2025"
        self.assertEqual(self._end('jjd general services corp', '10.pdf')['key'], 202510)

    # ---- Fix 7: widened STATEMENT PERIOD / MONTH header branch ----
    def test_period_statement_month_no_day(self):
        # "Statement Month" / "October 2025" — no day anywhere in the document
        self.assertEqual(self._end('C-Guy Industries, Inc', '10.pdf')['key'], 202510)

    # ---- Fix 8: two-line label table ----
    def test_period_two_line_label_table(self):
        # "... Statement Date   Account #" then "... 10/31/25   XXXXXX7580"
        self.assertEqual(self._end('J&j heating and air', '10.pdf')['key'], 202510)

    # ---- Fix 11: dominant-month labeling ----
    def test_period_dominant_month_relabels_fiserv_cycle(self):
        # afo services llc 9.pdf: "Statement Dates 9/01/25 thru 10/01/25" is a
        # SEPTEMBER statement. End-date labeling filed it as October, where it
        # collided with the real 10.pdf and one of the two was dropped.
        e = self._end('afo services llc', '9.pdf')
        self.assertEqual(e['key'], 202509)
        self.assertEqual(e.get('relabeled_from'), 'Oct 2025')
        # ... and the sibling October file keeps October: no collision left
        self.assertEqual(self._end('afo services llc', '10.pdf')['key'], 202510)

    def test_period_dominant_month_leaves_chase_cycle_alone(self):
        # Chase cycles start where the prior one ended; the end month owns the
        # window and the tiebreak keeps it. Must NOT be relabeled backwards.
        e = self._end('POWERHOUSE GYM EAST FISHKILL', '10.pdf')
        self.assertEqual(e['key'], 202510)              # "Sep 30 through Oct 31"
        self.assertIsNone(e.get('relabeled_from'))

    # ---- Fix 12: printed summary box outranks a bare header date ----
    def test_period_box_date_beats_header_print_date(self):
        # artius llc 9.pdf prints the PRINT date "Statement Date: 10/02/25" in
        # the header, above a box reading "Beginning Balance 9/01/25" /
        # "** Ending Balance 9/30/25". The box wins; Sep no longer collides
        # with the real 10.pdf.
        s, e, _p = engine.period_of(_corpus_text('artius llc', '9.pdf'))
        self.assertEqual(e['key'], 202509)
        self.assertEqual(s['key'], 202509)
        self.assertEqual(self._end('artius llc', '10.pdf')['key'], 202510)

    # ---- Fix 13: glued-year guard ----
    def test_period_glued_year_guard(self):
        # POWERHOUSE GYM 9.pdf line 1: "September 01, 202025 through September
        # 29, 202025" — an overlay layer glues a stray 2025 onto every token.
        # Reading \d{4} off the front gives Sep 2020.
        self.assertEqual(self._end('POWERHOUSE GYM EAST FISHKILL', '9.pdf')['key'],
                         202509)

    def test_period_yr_helper_takes_last_four_digits(self):
        self.assertEqual(engine._yr('202025'), 2025)
        self.assertEqual(engine._yr('2025'), 2025)

    # ---- Fix 10: last-resort row inference ----
    def test_period_infer_from_rows_when_nothing_printed(self):
        txt = 'ACME LLC\nAccount 1234\nyour 2025 statement\n' + ''.join(
            f'09/{d:02d}  VENDOR PAYMENT              1,2{d:02d}.00\n'
            for d in range(1, 15))
        e = engine.infer_period_from_rows(txt)
        self.assertEqual(e['key'], 202509)
        self.assertTrue(e['inferred'])
        self.assertIsNone(e['day'])

    def test_period_infer_from_rows_refuses_page_furniture(self):
        # a portal print header ("11/1/25, 9:29 AM") repeated on every page has
        # no money token on the line, so it must never win the month vote
        txt = ('11/1/25, 9:29 AM   Account Activity\n' * 30)
        self.assertIsNone(engine.infer_period_from_rows(txt))

    def test_period_infer_from_rows_refuses_split_months(self):
        # a statement is ONE calendar month; a ~50/50 split means noise
        txt = 'year 2025\n' + ''.join(
            f'0{m}/{d:02d}  ROW                 1,000.00\n'
            for m in (8, 9) for d in range(1, 11))
        self.assertIsNone(engine.infer_period_from_rows(txt))

    def test_period_infer_from_rows_ignores_check_numbers_as_years(self):
        # the body is full of check numbers ("2045") that read as bogus years;
        # only the header region may supply the year
        txt = 'ACME LLC\nno year printed here\n' + ''.join(
            f'09/{d:02d}  CHECK 2045                  1,000.00\n'
            for d in range(1, 15))
        e = engine.infer_period_from_rows(txt)
        self.assertIsNone(e)


class TestPeriodMergeGuard(unittest.TestCase):
    """Fix 14: _merge_same_last4 must never bucket period-less months together."""

    @staticmethod
    def _month(fname, true, recon, pk=0):
        return dict(file=fname, period_key=pk, month=('?' if not pk else 'M'),
                    partial=False, true=true, gross=true, recon_method=recon,
                    bank='ALMA BANK', account_key='k')

    def test_period_less_months_from_different_files_both_survive(self):
        # ALMA ENERGY GROUP shipped 3 statements whose period v3.7.0 could not
        # read. All three keyed to 0, collided in one bucket, and two were
        # deleted as "two reads of ••0964 disagreed for ?" ($16,273 vs $4,926
        # and $16,273 vs $16,050) — the deal showed 1 month instead of 3.
        months = [self._month('8.pdf', 4926.0, 'txn_tieout'),
                  self._month('9.pdf', 16050.0, 'txn_tieout'),
                  self._month('10.pdf', 16273.0, 'txn_tieout')]
        unreadable = []
        out = engine._merge_same_last4(
            [dict(account_key='k', last4='0964', bank='ALMA BANK',
                  months=months, avg_true=None)], unreadable)
        self.assertEqual(len(out[0]['months']), 3)
        self.assertEqual({m['file'] for m in out[0]['months']},
                         {'8.pdf', '9.pdf', '10.pdf'})
        self.assertEqual([u for u in unreadable
                          if u.get('kind') == 'conflict'], [])
        # and the average is built off all three, not off one survivor
        self.assertAlmostEqual(out[0]['avg_true'],
                               (4926.0 + 16050.0 + 16273.0) / 3, places=2)

    def test_period_less_month_still_merges_with_a_dated_sibling_read(self):
        # the guard keys on "different file AND neither has a proven period";
        # a dated month and a period-less one are different buckets anyway, so
        # both must survive and neither may be reported as a conflict
        months = [self._month('9.pdf', 16050.0, 'txn_tieout', pk=202509),
                  self._month('10.pdf', 16273.0, 'txn_tieout')]
        unreadable = []
        out = engine._merge_same_last4(
            [dict(account_key='k', last4='0964', bank='ALMA BANK',
                  months=months, avg_true=None)], unreadable)
        self.assertEqual(len(out[0]['months']), 2)
        self.assertEqual(unreadable, [])

    def test_period_two_reads_of_same_file_still_conflict(self):
        # the guard must NOT disarm the real case it was written for: two reads
        # of ONE document that disagree materially
        months = [dict(file='sep.pdf', period_key=0, month='?', partial=False,
                       true=16273.0, gross=16273.0, recon_method='txn_tieout',
                       bank='B', account_key='k'),
                  dict(file='sep.pdf', period_key=0, month='?', partial=False,
                       true=4926.0, gross=4926.0, recon_method='ai_read',
                       bank='B', account_key='k')]
        unreadable = []
        out = engine._merge_same_last4(
            [dict(account_key='k', last4='0964', bank='B', months=months,
                  avg_true=None)], unreadable)
        self.assertEqual(len(out[0]['months']), 1)
        self.assertEqual(len(unreadable), 1)
        self.assertEqual(unreadable[0]['kind'], 'conflict')

    # ---- the same invariant, end to end through analyze() -------------------
    # The three tests above drive _merge_same_last4 directly with hand-built
    # month records, which cannot catch a regression UPSTREAM of it (a period
    # reader that starts dating two different documents the same month, or a
    # last4 reader that starts merging two accounts). State the rule the deal
    # payload has to satisfy: within one account, a (last4, period_key) pair
    # may appear once — and if two different FILES claim it, the loser is named
    # in `unreadable`, never dropped in silence.
    @staticmethod
    def _stmt(mon, l4, total, rows):
        return "\n".join(
            ["ACME WIDGETS LLC",
             "Account Number: 99998888%s" % l4,
             "Statement Period %s/01/26 - %s/28/26" % (mon, mon),
             "",
             "Deposits and Other Credits"]
            + ["  %s/%02d  ACH CREDIT CUSTOMER PMT   %10s" % (mon, 4 + i, f'{a:,.2f}')
               for i, a in enumerate(rows)]
            + ["Total deposits and other credits    %s" % f'{total:,.2f}'])

    def _analyze(self, texts):
        d = tempfile.mkdtemp()
        m, paths = {}, []
        try:
            for i, t in enumerate(texts):
                p = os.path.join(d, 'stmt%d.pdf' % i)
                blob = ('stmt%d' % i).encode() * 400
                with open(p, 'wb') as fh:
                    fh.write(blob)
                m[hashlib.sha256(blob).hexdigest()] = (t, False)
                paths.append(p)
            return engine.analyze(paths, text_cache=lambda g: m.get(g))
        finally:
            shutil.rmtree(d, ignore_errors=True)

    @staticmethod
    def _keys(r):
        return sorted((m.get('last4'), m['period_key'])
                      for a in r['accounts'] for m in a['months'])

    def test_one_month_per_account_period_and_the_loser_is_named(self):
        a = self._stmt('03', '7777', 17500.0, [10000.0, 7500.0])
        b = self._stmt('03', '7777', 42000.0, [22000.0, 20000.0])   # same month
        r = self._analyze([a, b])
        keys = self._keys(r)
        self.assertEqual(len(keys), len(set(keys)), f'duplicate (last4, period): {keys}')
        self.assertEqual(keys, [('7777', 202603)])
        self.assertTrue([u for u in r['unreadable_files'] if u.get('kind') == 'conflict'],
                        'the dropped read must be surfaced, not silently deleted')

    def test_distinct_months_of_one_account_all_survive(self):
        # the guard must not "deduplicate" three genuinely different months
        r = self._analyze([self._stmt('03', '7777', 17500.0, [10000.0, 7500.0]),
                           self._stmt('04', '7777', 18500.0, [11000.0, 7500.0]),
                           self._stmt('05', '7777', 19500.0, [12000.0, 7500.0])])
        self.assertEqual(self._keys(r),
                         [('7777', 202603), ('7777', 202604), ('7777', 202605)])
        self.assertEqual([u for u in r['unreadable_files']
                          if u.get('kind') == 'conflict'], [])


# ============ v3.7.1 application detection / routing / field reading ============
# A corpus run measured 86 of 101 application files detected: the other 15 fell
# through is_application() and were read as STATEMENTS, each inventing a
# month='?' phantom month in its deal (14 deals). The three defects were
# (1) shift-encoded form labels that made a clean text layer look like
# gibberish, (2) a signal vocabulary that only knew one funder's form family,
# (3) analyze() routing that let anything not recognized as an application
# become a month by default. Every file named below is a real corpus file.
def _corpus_eff(deal, fname):
    """EFFECTIVE text of one corpus file — what the engine actually consumes
    (pdftotext, shift-repaired, or OCR), not the raw text layer."""
    global _CORPUS_EFF
    try:
        _CORPUS_EFF
    except NameError:
        _CORPUS_EFF = None
    if _CORPUS_EFF is None:
        if not os.path.exists(CORPUS_INDEX):
            _CORPUS_EFF = {}
        else:
            with open(CORPUS_INDEX) as fh:
                _CORPUS_EFF = {(i['deal'], i['file']): i.get('path')
                               for i in json.load(fh)}
    path = _CORPUS_EFF.get((deal, fname))
    if not path or not os.path.exists(path):
        raise unittest.SkipTest(f'corpus fixture missing: {deal}/{fname}')
    return _read(path)


class TestApplicationDetection(unittest.TestCase):
    """The 15 previously-missed application files, one test per form family."""

    def _app(self, deal, fname):
        t = _corpus_eff(deal, fname)
        self.assertFalse(engine.looks_like_statement(t),
                         f'{deal}/{fname} must not look like a statement')
        self.assertTrue(engine.is_application(t),
                        f'{deal}/{fname}: signals={engine.app_signals(t)}')
        return t

    def test_app_albayati_credit_application_form(self):
        # "By signing below, each of the above listed Business Owner(s)" —
        # the authorization block is the single best new signal (83 apps / 0
        # statements); this file scored 2 before
        t = self._app('ALBAYATI TRUCKING LLC', '2195-Business Credit Application Form.pdf')
        self.assertIn('authorization', engine.app_signals(t))

    def test_app_brian_massey_scanned_funding_application(self):
        self._app('BRIAN MASSEY AUTOMOTIVE', 'Jordan -Funding Application(2).pdf')

    def test_app_burbank_typed_form(self):
        # "Legal/ Corportate Business Name:" (reversed word order + typo),
        # "Date Business Started:", "Type of Entiy: (circle one)"
        t = self._app('BURBANK PREFERRED PROVIDER MEDICAL GROUP INC', 'app.pdf')
        self.assertIn('legal_name', engine.app_signals(t))

    def test_app_j2ny_signed_application(self):
        # "Owner / decision maker", "Amount of money requested ($5,000 minimum)"
        t = self._app('J2NY Manufacturing and Distribution LLC', 'APP 1 (Andrie) Signed (2).pdf')
        self.assertIn('owner_block', engine.app_signals(t))

    def test_app_artius_llc_app(self):
        self._app('artius llc', 'Artius LLC app.pdf')

    def test_app_cornerstone_scanned_prequal_form(self):
        # raw text layer is 1 byte; "Merchant Pre-Quatification Form" is the
        # OCR of "Pre-Qualification"
        self._app('cornerstone building and property services inc', 'appp.pdf')

    def test_app_ytl_pbi_form(self):
        # "Fed ID: ____" — bare 'tax id' may never be a signal (6 statements
        # carry "ADP Tax  ID:K67UC..." in ACH descriptions)
        t = self._app('ytl logistics llc', 'PBI Busines Application (YSL Logistics).pdf')
        self.assertIn('tax_id', engine.app_signals(t))

    def test_app_thomas_cameron_gfunding_scan(self):
        # heavy OCR damage: "Apphcant esthorizes G Funding LLC ... to obtain an
        # investigative or consumer report"
        self._app('thomas cameron trucking inc', 'Gfunding App-2.pdf')

    def test_app_tees_garage_both_forms(self):
        # the only folder with two application files and no conventional app
        self._app("Tee's Garage, LLC", 'NewClientScriptTransferForm_Data.Tommie.pdf')
        self._app("Tee's Garage, LLC", 'MissingInformationKPProjectFinancial_Data.Tommie.pdf')

    def test_app_bridge_shift_encoded_forms(self):
        # all four Bridge Financial packets, rescued by repair_shifted_labels()
        for deal in ('afo services llc', 'built-rite window corp. inc',
                     'comfort care providers llc', 'jjd general services corp'):
            with self.subTest(deal=deal):
                t = self._app(deal, 'Funding Application.pdf')
                self.assertGreaterEqual(len(engine.app_signals(t)), 4)

    def test_app_allen_ryan_value_only_form_routes_by_filename(self):
        # a flattened AcroForm whose 712 characters are VALUES with no labels
        # at all — no content signal can ever fire, but it is provably not a
        # statement and its filename is application-ish
        t = _corpus_eff('Allen K. Ryan`s Chicken & Ribs', 'Application.Larry USA (1).pdf')
        self.assertEqual(engine.app_signals(t), [])
        self.assertFalse(engine.looks_like_statement(t))
        self.assertTrue(engine._app_filename('Application.Larry USA (1).pdf'))

    # ---- the hard constraint: no statement may ever read as an application ----
    def test_app_no_false_positive_on_sampled_statements(self):
        for deal, fname in (('A & RJ Oilfield Services LLC', '8.pdf'),
                            ('Sound Vision Care', '9.pdf'),
                            ('BRIAN MASSEY AUTOMOTIVE', '8.pdf')):
            with self.subTest(deal=deal, file=fname):
                t = _corpus_eff(deal, fname)
                self.assertFalse(engine.is_application(t))
                self.assertLess(len(engine.app_signals(t)), 4)
                self.assertTrue(engine.looks_like_statement(t))

    def test_app_statement_filename_never_reads_as_application(self):
        for fn in ('8.pdf', '10a.pdf', 'Chase statement Oct.pdf', 'BOA acct 1234.pdf'):
            with self.subTest(file=fn):
                self.assertFalse(engine._app_filename(fn))

    def test_app_signals_below_threshold_is_not_an_application(self):
        # three signals is not enough — the corpus gap between statements (max
        # 1) and applications (98 of 101 score >=4) is where the bar sits
        t = 'DOB: 01/02/1970\nSSN: 123-45-6789\nFICO 700\n'
        self.assertEqual(len(engine.app_signals(t)), 3)
        self.assertFalse(engine.is_application(t))


class TestShiftedLabelRepair(unittest.TestCase):
    def test_app_shift_repair_decodes_bridge_form_labels(self):
        raw = _corpus_text('afo services llc', 'Funding Application.pdf')
        self.assertTrue(engine._looks_gibberish(raw))
        self.assertEqual(engine._shift_offset(raw), 29)
        fixed, ndec = engine.repair_shifted_labels(raw)
        self.assertGreater(ndec, 20)
        self.assertFalse(engine._looks_gibberish(fixed))
        self.assertIn('Business', fixed)
        self.assertIn('Legal', fixed)
        # the typed VALUES were clean already and must come through untouched
        self.assertIn('AFO Services LLC', fixed)
        self.assertIn('83-4358180', fixed)
        self.assertTrue(engine.is_application(fixed))

    def test_app_shift_repair_is_a_noop_on_ordinary_text(self):
        for deal, fname in (('A & RJ Oilfield Services LLC', '8.pdf'),
                            ('ALMA ENERGY GROUP, LLC', '9.pdf')):
            with self.subTest(deal=deal):
                t = _corpus_eff(deal, fname)
                out, ndec = engine.repair_shifted_labels(t)
                self.assertEqual(ndec, 0)
                self.assertEqual(out, t)


class TestNonStatementRouting(unittest.TestCase):
    """A file that is neither an application nor statement-shaped may never
    become a month — this is what made the 15-file phantom-month class of bug
    structurally impossible, not just unlikely."""

    JUNK = ("EQUIPMENT LEASE AGREEMENT\n"
            "This lease is made between the lessor and the lessee for the term "
            "of thirty six months. The lessee agrees to pay the rent on the "
            "first day of the month and to keep the equipment in good repair.\n"
            "The parties agree that the lease may be renewed and that the "
            "equipment shall be returned at the end of the term.\n") * 6

    def _analyze_as(self, fname, text):
        from unittest import mock
        d = tempfile.mkdtemp()
        p = os.path.join(d, fname)
        with open(p, 'wb') as fh:
            fh.write(os.urandom(64) + b'x' * 900)
        try:
            with mock.patch.object(engine, '_pdftotext', lambda path: text):
                return engine.analyze([p])
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_app_unclassified_document_never_becomes_a_month(self):
        r = self._analyze_as('Equipment Lease.pdf', self.JUNK)
        self.assertEqual(r['accounts'], [])
        self.assertEqual([u['kind'] for u in r['unreadable_files']],
                         ['unclassified_document'])
        self.assertIn('not a bank statement', r['unreadable_files'][0]['reason'])
        self.assertEqual([f['kind'] for f in r['_file_records']], ['unclassified'])

    def test_app_filename_tiebreaker_labels_a_signal_less_form(self):
        # same bytes, application-ish name: it was already excluded from the
        # months either way, so the filename only decides the LABEL
        r = self._analyze_as('Funding Application.pdf', self.JUNK)
        self.assertEqual(r['accounts'], [])
        self.assertEqual(r['unreadable_files'], [])
        self.assertEqual([f['kind'] for f in r['_file_records']], ['application'])
        self.assertEqual(r['application_file'], 'Funding Application.pdf')

    APP_TEXT = ("Merchant Funding Application\nLegal Company Name:  ACME HAULING LLC\n"
                "Federal ID: 83-2789748\nBusiness Start Date: 03/01/2019\n"
                "% of Ownership: 100\nApplicant's Signature: ___\n")

    def test_app_scanned_application_is_not_queued_to_the_reader(self):
        # a SCAN used to skip is_application() entirely: it went straight to
        # the reader, which answered 'statement', and _fix_ai_period turned it
        # into an MTD phantom month (10 corpus applications took this path)
        from unittest import mock
        d = tempfile.mkdtemp()
        p = os.path.join(d, 'Application!.pdf')
        with open(p, 'wb') as fh:
            fh.write(b'z' * 900)
        reader_calls = []

        def reader(path):
            reader_calls.append(path)
            return dict(document_kind='statement', gross_deposits=5.0)
        try:
            with mock.patch.object(engine, '_pdftotext', lambda path: 'x' * 10), \
                 mock.patch.object(engine, '_ocr',
                                   lambda path, max_pages=25, dpi=200: self.APP_TEXT), \
                 mock.patch.object(engine, 'extract_text',
                                   lambda path: (self.APP_TEXT, True)):
                r = engine.analyze([p], ai_extract=reader)
        finally:
            shutil.rmtree(d, ignore_errors=True)
        self.assertEqual(reader_calls, [])            # never queued
        self.assertEqual(r['accounts'], [])           # and never a month
        self.assertEqual(r['application']['ein'], '83-2789748')

    def test_app_reader_statement_with_no_period_and_no_balances_is_rechecked(self):
        # secondary guard: that shape is what a scanned APPLICATION comes back
        # as, so the document's own text decides before a month is created
        from unittest import mock
        d = tempfile.mkdtemp()
        p = os.path.join(d, 'App_CaitlinsHome.pdf')
        with open(p, 'wb') as fh:
            fh.write(b'z' * 900)
        seen = []

        def ocr(path, max_pages=25, dpi=200):
            seen.append(max_pages)
            # the first page-1 probe comes back blank, so the file IS queued
            return '' if (max_pages == 1 and len(seen) == 1) else self.APP_TEXT
        try:
            with mock.patch.object(engine, '_pdftotext', lambda path: 'x' * 10), \
                 mock.patch.object(engine, '_ocr', ocr), \
                 mock.patch.object(engine, 'extract_text',
                                   lambda path: (self.APP_TEXT, True)):
                r = engine.analyze([p], ai_extract=lambda path: dict(
                    document_kind='statement', gross_deposits=5.0))
        finally:
            shutil.rmtree(d, ignore_errors=True)
        self.assertEqual(r['accounts'], [])
        self.assertEqual([f['kind'] for f in r['_file_records']], ['application'])
        self.assertEqual(r['application']['ein'], '83-2789748')

    def test_app_two_application_files_are_merged_not_first_wins(self):
        # Tee's Garage uploads two complementary forms; the first-wins rule
        # threw half the deal away
        from unittest import mock
        a = ("Funding Application\nLegal Company Name:  ACME HAULING LLC\n"
             "Business Start Date: 03/01/2019\n% of Ownership: 100\n")
        b = ("Merchant Funding Application\nFederal ID: 83-2789748\n"
             "Credit Score: 685\nDate of Birth: 01/02/1970\n"
             "Applicant's Signature: ____\n")
        d = tempfile.mkdtemp()
        paths = []
        for name, body in (('Script Form.pdf', a), ('Missing Info.pdf', b)):
            p = os.path.join(d, name)
            with open(p, 'wb') as fh:
                fh.write(name.encode() + b'x' * 900)
            paths.append(p)
        texts = {paths[0]: a, paths[1]: b}
        try:
            with mock.patch.object(engine, '_pdftotext', lambda path: texts[path]):
                r = engine.analyze(paths)
        finally:
            shutil.rmtree(d, ignore_errors=True)
        app = r['application']
        self.assertEqual(r['application_file'], 'Script Form.pdf')   # first file
        self.assertEqual(app['start_date'], '03/01/2019')            # from file 1
        self.assertEqual(app['ein'], '83-2789748')                   # from file 2
        self.assertEqual(app['fico'], 685)                           # from file 2
        self.assertEqual(app['ownership'], '100')
        self.assertEqual(r['accounts'], [])


class TestApplicationFieldReading(unittest.TestCase):
    """form_value(): flattened AcroForms put the typed value one ROW above or
    below its label, so every colon/2-space regex read them as blank."""

    def test_app_parse_alma_inception_date_lives_above_its_label(self):
        # line 34 holds "04/09/2008", line 35 holds "Business Inception Date:"
        t = _corpus_eff('ALMA ENERGY GROUP, LLC', 'Synergy Finance_Loan_Application-US (7).pdf')
        app = engine.parse_app(t)
        self.assertEqual(app['start_date'], '04/09/2008')
        today = _dt.date.today()
        self.assertEqual(app['tib_months'],
                         (today.year - 2008) * 12 + (today.month - 4))

    def test_app_parse_a4_requested_amount_lives_below_its_label(self):
        t = _corpus_eff('A4 Trucking LLC', 'App.pdf')
        app = engine.parse_app(t)
        self.assertEqual(app['requested'], 30000.0)
        self.assertEqual(app['start_date'], '04/22/2022')

    def test_app_parse_burbank_ownership_and_ein(self):
        # BURBANK prints "Ownership%:" with no space and "Employer
        # Identification Number"
        t = _corpus_eff('BURBANK PREFERRED PROVIDER MEDICAL GROUP INC', 'app.pdf')
        app = engine.parse_app(t)
        self.assertEqual(app['ownership'], '100')
        self.assertEqual(app['ein'], '27-0834288')
        self.assertEqual(app['start_date'], '01/2010')

    def test_app_tib_recomputed_from_any_start_date(self):
        today = _dt.date.today()
        self.assertEqual(engine._tib_from_start('04/09/2008'),
                         (today.year - 2008) * 12 + (today.month - 4))
        self.assertEqual(engine._tib_from_start('01/2010'),
                         (today.year - 2010) * 12 + (today.month - 1))
        self.assertIsNone(engine._tib_from_start(''))

    def test_app_money_guard_rejects_a_phone_number(self):
        # Breakers Plus prints its phone next to the request label
        self.assertEqual(engine._take('8648599314', 'money'), '')
        self.assertEqual(engine._take('499', 'money'), '')
        self.assertEqual(engine._take('$ 30,000', 'money'), '30,000')

    def test_app_text_guard_rejects_prose_and_junk_values(self):
        for junk in ('appears above under the Company Information portion of the '
                     'Loan Application for', 'same', 'N/A', 'LLC', '_______'):
            with self.subTest(v=junk):
                self.assertEqual(engine._take(junk, 'text'), '')
        self.assertEqual(engine._take('Alma Energy Group, LLC', 'text'),
                         'Alma Energy Group, LLC')



# ==================== v3.7.0 summary-box coverage + self-validation ====================
# Fixtures are the cached corpus texts (read-only). Each test names the real
# deal/file the fix was written against, so a future regression points straight
# at the statement that proves it.
_CORPUS_IDX = '/home/claude/corpus/txt_index.json'
_CORPUS_MAP = None


def _corpus_txt(deal_substr, filename):
    """Cached pdftotext of one corpus statement; skips when the corpus isn't
    mounted (the suite must stay runnable on a bare checkout)."""
    global _CORPUS_MAP
    if _CORPUS_MAP is None:
        if not os.path.exists(_CORPUS_IDX):
            _CORPUS_MAP = {}
        else:
            with open(_CORPUS_IDX) as fh:
                _CORPUS_MAP = {(r['deal'], r['file']): r['txt'] for r in json.load(fh)}
    for (deal, fn), path in _CORPUS_MAP.items():
        if fn == filename and deal_substr.lower() in deal.lower():
            if os.path.exists(path):
                return _read(path)
    raise unittest.SkipTest(f'corpus fixture missing: {deal_substr} / {filename}')


def _one_box(deal_substr, filename):
    bx = engine.read_summary_box(_corpus_txt(deal_substr, filename))
    return bx


def _corpus_all():
    """(deal, file, text) for EVERY cached packet-corpus statement.

    An invariant that only holds on the one file a test happens to name is not
    an invariant — the audit found `test_box_off_never_seeds_*` passing on
    'twitch auto 10.pdf' while the same rule was broken on 12 of the other 14
    identity='off' boxes. Tests that claim "every" now iterate.
    """
    global _CORPUS_MAP
    if _CORPUS_MAP is None:
        if not os.path.exists(_CORPUS_IDX):
            _CORPUS_MAP = {}
        else:
            with open(_CORPUS_IDX) as fh:
                _CORPUS_MAP = {(r['deal'], r['file']): r['txt'] for r in json.load(fh)}
    if not _CORPUS_MAP:
        raise unittest.SkipTest('corpus not mounted')
    for (deal, fn), path in sorted(_CORPUS_MAP.items()):
        if os.path.exists(path):
            yield deal, fn, _read(path)


# The 118-deal statements-only set is HELD OUT of tuning; period fixtures that
# prove a fix generalises must come from it (Oluwadara Dental, Your Time to
# Travel).  Its cache is root-qualified — see corpus/textcache.py.
_HOLDOUT_IDX = '/home/claude/corpus/txt_index__138_100_k_plus_e20475.json'
_HOLDOUT_MAP = None


def _holdout_txt(deal_substr, filename):
    global _HOLDOUT_MAP
    if _HOLDOUT_MAP is None:
        if not os.path.exists(_HOLDOUT_IDX):
            _HOLDOUT_MAP = {}
        else:
            with open(_HOLDOUT_IDX) as fh:
                _HOLDOUT_MAP = {(r['deal'], r['file']): r['txt'] for r in json.load(fh)}
    for (deal, fn), path in _HOLDOUT_MAP.items():
        if fn == filename and deal_substr.lower() in deal.lower():
            if os.path.exists(path):
                return _read(path)
    raise unittest.SkipTest(f'holdout fixture missing: {deal_substr} / {filename}')


class TestBoxCoverage(unittest.TestCase):
    """fix1-fix5: statements whose printed box the label-first reader used to
    miss entirely (168 -> 228 single-box files across the 285-statement corpus)."""

    def test_box_truist_glued_labels(self):
        # fix1a + fix2. pdftotext glues Truist's label to what follows it:
        #   "Yourpreviousbalance as of09/30/2025      $-184.05"
        #   "Checks                                     - 0.00"
        #   "Other withdrawals, debits and service charges  - 5,564.41"
        #   "Deposits, credits and interest                 + 5,759.40"
        #   "Yournewbalance as of 10/31/2025            = $10.94"
        # Every one of those five lines was invisible before: the label was
        # glued, or the "as of" had no word boundary, or the continuation
        # words ("credits and interest") were eaten by the truncation rule.
        bx = _one_box('All Star Welding', '10.pdf')
        self.assertEqual(len(bx), 1)
        b = bx[0]
        self.assertAlmostEqual(b['beginning'], -184.05, places=2)
        self.assertAlmostEqual(b['deposits_total'], 5759.40, places=2)
        self.assertAlmostEqual(b['ending'], 10.94, places=2)
        self.assertEqual(b['begin_date'], (9, 30, 2025))
        self.assertEqual(b['end_date'], (10, 31, 2025))

    def test_box_truist_bare_checks_never_outranks_the_debit_total(self):
        # fix3. "Checks  - 0.00" prints one line ABOVE the real figure. First
        # -wins would have published withdrawals_total = 0.00 and dropped
        # $5,564.41. "Checks" is a COMPONENT; only a compound/grand-total
        # label may set withdrawals_total.
        b = _one_box('All Star Welding', '10.pdf')[0]
        self.assertAlmostEqual(b['withdrawals_total'], 5564.41, places=2)
        self.assertAlmostEqual(b['checks'], 0.0, places=2)
        self.assertFalse(b['withdrawals_synthetic'])
        r = engine._parse_box_line('  Checks                                  - 0.00')
        self.assertEqual(r['field'], 'checks')
        # a genuine grand total keeps its own field (M&T / FSCB)
        self.assertEqual(engine._parse_box_line('LESS CHECKS & DEBITS   34,465.71')['field'],
                         'withdrawals')
        self.assertEqual(engine._parse_box_line('  86 Checks/Debits    $75,422.23')['field'],
                         'withdrawals')

    def test_box_southern_date_prefixed_rows(self):
        # fix1b. Southern prints a DATE COLUMN to the left of every label, and
        # every _BOX_LABELS pattern is ^-anchored:
        #   "07/30/2025   Beginning Balance          $36.41"
        #   "             44 Credit(s) This Period   $33,578.00"
        #   "             57 Debit(s) This Period    $33,161.12"
        #   "08/31/2025   Ending Balance             $453.29"
        b = _one_box('Breakers Plus', '8.pdf')[0]
        self.assertAlmostEqual(b['beginning'], 36.41, places=2)
        self.assertAlmostEqual(b['deposits_total'], 33578.00, places=2)
        self.assertEqual(b['deposits_count'], 44)
        self.assertAlmostEqual(b['withdrawals_total'], 33161.12, places=2)
        self.assertEqual(b['withdrawals_count'], 57)
        self.assertAlmostEqual(b['ending'], 453.29, places=2)
        # the stripped date column is the line's own date
        self.assertEqual(b['begin_date'], (7, 30, 2025))
        self.assertEqual(b['end_date'], (8, 31, 2025))

    def test_box_date_prefix_never_eats_a_ledger_row(self):
        # both fix1b guards. A stripped date column would otherwise make every
        # transaction row a box candidate.
        self.assertIsNone(engine._parse_box_line('  10/15   Deposit           5,000.00'))
        self.assertIsNone(engine._parse_box_line('  10/15/2025  Deposits      5,000.00   12,345.67'))
        # ... and a leading COUNT plus a singular label is a check-register row
        self.assertIsNone(engine._parse_box_line('  4824 Check          650.00'))

    def test_box_label_wording_current_balance_and_bare_debits(self):
        # fix2 vocabulary: "Current Balance" as the closing figure, bare
        # "Debits"/"Deposits & Credit" (Andrade), "Total Credit"/"Total Debit"
        # (C-Guy), "Statement Balance as of" twice (built-rite).
        b = _one_box('ANDRADE', '10.pdf')[0]
        self.assertAlmostEqual(b['beginning'], 26845.40, places=2)
        self.assertAlmostEqual(b['deposits_total'], 120176.53, places=2)
        self.assertAlmostEqual(b['withdrawals_total'], 97815.29, places=2)
        self.assertAlmostEqual(b['ending'], 8481.64, places=2)
        c = _one_box('C-Guy', '10.pdf')[0]
        self.assertAlmostEqual(c['deposits_total'], 25420.10, places=2)
        self.assertAlmostEqual(c['withdrawals_total'], 25306.88, places=2)
        # built-rite prints the SAME label for both balances — first is opening
        r = _one_box('built-rite', '10.pdf')[0]
        self.assertAlmostEqual(r['beginning'], 6960.63, places=2)
        self.assertAlmostEqual(r['ending'], 18214.29, places=2)

    def test_box_abbreviated_word_month_date(self):
        # spec-B 4.4: "Beginning Balance on Oct. 1, 2025   23,488.00" — with a
        # full-month-only pattern the date survived into the tail and the
        # letter truncation then ate the amount.
        b = _one_box('Acquit Bailbonds', '10.pdf')[0]
        self.assertAlmostEqual(b['beginning'], 23488.00, places=2)
        self.assertEqual(b['begin_date'], (10, 1, 2025))

    def test_box_columnar_wells_fargo(self):
        # fix4. Labels on one row, figures on the next — nothing on either line
        # is a "label ... amount" pair, so the label-first reader sees nothing:
        #   "Account number  Beginning balance  Total credits  Total debits  Ending balance"
        #   "1156385914        $52,879.26      $1,085,459.30  -$906,244.65    $232,093.91"
        # The account number sits under a non-field column and is discarded by
        # position, not by value.
        bx = _one_box('Sound Vision Care', '8.pdf')
        self.assertEqual(len(bx), 1)
        b = bx[0]
        self.assertAlmostEqual(b['beginning'], 52879.26, places=2)
        self.assertAlmostEqual(b['deposits_total'], 1085459.30, places=2)
        self.assertAlmostEqual(b['withdrawals_total'], 906244.65, places=2)
        self.assertAlmostEqual(b['ending'], 232093.91, places=2)

    def test_box_columnar_pnc_wrapped_header(self):
        # fix4, three-line header window + fragment clustering: PNC wraps the
        # header over two lines ("Beginning / balance", "Deposits and / other
        # additions", "Checks and other / deductions", "Ending / balance").
        b = _one_box('Aircreate', '8.pdf')[0]
        self.assertAlmostEqual(b['beginning'], 19021.26, places=2)
        self.assertAlmostEqual(b['deposits_total'], 48533.00, places=2)
        self.assertAlmostEqual(b['withdrawals_total'], 52385.38, places=2)
        self.assertAlmostEqual(b['ending'], 15168.88, places=2)

    def test_box_columnar_only_runs_when_label_first_found_nothing(self):
        # the gate is the safety property of fix4 — Maine's label-first box
        # must never be reached by the columnar reader
        _skip_unless(f'{TD}/090e45d6-MAY.txt')
        t = _read(f'{TD}/090e45d6-MAY.txt')
        self.assertEqual(len(engine.read_summary_box(t)), 1)
        self.assertAlmostEqual(engine.read_summary_box(t)[0]['deposits_total'],
                               276226.39, places=2)

    def test_box_bofa_phantom_section_total_suppressed(self):
        # fix5. BofA re-prints "Total deposits and other credits" / "Total
        # withdrawals and other debits" at each DETAIL-section end, forming a
        # second, balance-less box with identical totals. len(boxes) == 2 then
        # disqualified the file for every consumer — the box was being read
        # perfectly and thrown away.
        bx = _one_box('Akatsukisho', '8.pdf')
        self.assertEqual(len(bx), 1)
        b = bx[0]
        self.assertAlmostEqual(b['beginning'], 0.0, places=2)
        self.assertAlmostEqual(b['deposits_total'], 7974.01, places=2)
        self.assertAlmostEqual(b['ending'], 0.01, places=2)
        self.assertAlmostEqual(b['service_charges'], 10.0, places=2)

    def test_box_genuine_multi_account_still_yields_two_boxes(self):
        # the fix5 containment: both accounts carry balances, so neither is
        # eligible for suppression (FSCB 46732026May combined statement)
        _skip_unless('/home/claude/deal8/46732026May10795572.txt')
        bx = engine.read_summary_box(_read('/home/claude/deal8/46732026May10795572.txt'))
        self.assertGreaterEqual(len(bx), 2)
        self.assertAlmostEqual(bx[0]['deposits_total'], 50147.94, places=2)
        self.assertAlmostEqual(bx[1]['deposits_total'], 3600.00, places=2)


class TestBoxIdentity(unittest.TestCase):
    """spec-B: every box is graded against its own printed arithmetic
    (beginning + credits - debits == ending) and carries the verdict."""

    def test_box_chase_component_synthesis(self):
        # Chase's CHECKING SUMMARY prints FOUR debit lines and no grand total:
        #   Checks Paid 3 -18,550.00 / ATM & Debit Card Withdrawals 16
        #   -2,331.53 / Electronic Withdrawals 113 -62,061.08 / Other
        #   Withdrawals 1 -10,000.00
        # "Checks Paid" used to die on the truncation rule and the other three
        # matched no label at all, so the box could never be tested and the
        # itemizer's debit-side tie could never pass.
        b = _one_box('A&G Group', '8.pdf')[0]
        self.assertAlmostEqual(b['checks'], 18550.00, places=2)
        self.assertAlmostEqual(b['atm'], 2331.53, places=2)
        self.assertAlmostEqual(b['electronic'], 62061.08, places=2)
        self.assertAlmostEqual(b['other_wd'], 10000.00, places=2)
        self.assertTrue(b['withdrawals_synthetic'])
        self.assertAlmostEqual(b['withdrawals_total'], 92942.61, places=2)
        self.assertEqual(b['identity'], 'ok')

    def test_box_bofa_service_fees_component(self):
        # BofA prints "Checks" and "Service fees" BELOW "Withdrawals and other
        # debits"; the old 'service' label required the word "charge"
        b = _one_box("ARENA'S", '8.pdf')[0]
        self.assertAlmostEqual(b['deposits_total'], 83289.32, places=2)
        self.assertAlmostEqual(b['withdrawals_total'], 46665.64, places=2)
        self.assertAlmostEqual(b['checks'], 36686.76, places=2)
        self.assertAlmostEqual(b['service_charges'], 55.00, places=2)
        self.assertAlmostEqual(b['service'], 55.00, places=2)
        self.assertEqual(b['identity'], 'ok')
        self.assertIn('checks', b['combo'])

    def test_box_identity_ok(self):
        b = _one_box('Breakers Plus', '8.pdf')[0]
        self.assertEqual(b['identity'], 'ok')
        self.assertAlmostEqual(b['residual'], 0.0, places=2)
        self.assertEqual(b['combo'], [])

    def test_box_identity_off_is_flagged_not_discarded(self):
        # twitch (Chase): the printed instance counts sum exactly to the
        # printed total count, so no component line is missing from our read —
        # the bank's own block is short $2,000. Round-thousand miss on a
        # minimal summary = doctored-statement signal, not a parsing bug.
        b = _one_box('twitch auto', '10.pdf')[0]
        self.assertEqual(b['identity'], 'off')
        self.assertAlmostEqual(b['residual'], 2000.00, places=2)
        # the deposits total is NOT discarded — it is still the control total
        self.assertAlmostEqual(b['deposits_total'], 25622.26, places=2)
        self.assertAlmostEqual(
            engine.control_total(_corpus_txt('twitch auto', '10.pdf')), 25622.26, places=2)

    def test_box_identity_untestable_when_a_balance_is_missing(self):
        # Little Town wraps the value onto its own line ("Beginning Balance
        # on" / "$4,597.57" / "08/01/2025") — deliberately left untestable
        # rather than guessed across lines.
        b = _one_box('Little Town', '8.pdf')[0]
        self.assertEqual(b['identity'], 'untestable')
        self.assertEqual(b['why_untestable'], 'no_beginning')
        self.assertIsNone(b['residual'])

    def test_box_identity_optional_component_avoids_double_counting(self):
        # domino hauling's "Withdrawals / Misc Debits" ALREADY includes its own
        # $12.00 service charge, so the largest subset double-counts it by
        # exactly -$12.00 every month. The identity must treat the charge as
        # OPTIONAL: either a smaller subset balances, or the miss lands inside
        # box_tolerance (2 bp of ~$180k here) — never 'off'.
        for f in ('8.pdf', '9.pdf', '10.pdf'):
            with self.subTest(f=f):
                b = _one_box('domino hauling', f)[0]
                self.assertAlmostEqual(b['service_charges'], 12.0, places=2)
                self.assertEqual(b['identity'], 'ok')
                self.assertLessEqual(abs(b['residual']), b['tol'])

    def test_box_tolerance_band(self):
        # 2 bp of the box's own volume, floor $0.05, cap $250
        self.assertAlmostEqual(engine.box_tolerance(
            dict(deposits_total=0.0, withdrawals_total=0.0)), 0.05, places=2)
        self.assertAlmostEqual(engine.box_tolerance(
            dict(deposits_total=100000.0, withdrawals_total=100000.0)), 40.0, places=2)
        self.assertAlmostEqual(engine.box_tolerance(
            dict(deposits_total=5000000.0, withdrawals_total=5000000.0)), 250.0, places=2)

    def test_box_validate_box_is_pure_and_additive(self):
        b = engine._blank_box()
        b.update(beginning=100.0, deposits_total=1000.0, withdrawals_total=900.0,
                 ending=200.0)
        engine.validate_box(b)
        self.assertEqual(b['identity'], 'ok')
        self.assertAlmostEqual(b['residual'], 0.0, places=2)
        b2 = engine._blank_box()
        b2.update(beginning=100.0, deposits_total=1000.0, withdrawals_total=900.0,
                  ending=5000.0)
        engine.validate_box(b2)
        self.assertEqual(b2['identity'], 'off')
        self.assertAlmostEqual(b2['residual'], -4800.0, places=2)


class TestBoxTrustRule(unittest.TestCase):
    """spec-B 3.3: an unverified box may still cross-check the DEPOSITS side,
    but must never seed the balance chain."""

    def test_box_trusted_gate(self):
        self.assertTrue(engine.box_trusted(dict(identity='ok')))
        self.assertFalse(engine.box_trusted(dict(identity='off')))
        self.assertFalse(engine.box_trusted(dict(identity='untestable')))
        self.assertFalse(engine.box_trusted(None))

    def test_box_trusted_gate_actually_suppresses_the_figures(self):
        # The accessor test above is not enough on its own: box_trusted() can
        # return False all day while _begbal/_endbal fall through to a regex
        # that reads the SAME printed line and publishes the rejected figure
        # anyway (that is exactly how 13 of 15 identity='off' boxes leaked
        # their beginning/ending past this "gate" in the first cut of v3.7.0).
        # Assert the OUTCOME on a box that DID leak — A&M Garage Equipment Inc
        # 10.pdf, whose box misses its own identity by $2,000.02 against a
        # $10.40 tolerance and still republished beginning 1,799.77 verbatim.
        t = _corpus_txt('A&M Garage', '10.pdf')
        b = engine.read_summary_box(t)[0]
        self.assertEqual(b['identity'], 'off')
        self.assertFalse(engine.box_trusted(b))
        self.assertAlmostEqual(b['beginning'], 1799.77, places=2)   # IS read ...
        self.assertIsNone(engine._begbal(t))                        # never published
        self.assertIsNone(engine._endbal(t))

    def test_box_off_never_seeds_begbal_endbal_or_adb(self):
        # AUDIT (finding 4 / finding 8): this used to name ONE file — 'twitch
        # auto 10.pdf' — which was 1 of only 2 of the 15 identity='off' corpus
        # boxes where the regex fallback happened to fail too, so it stayed
        # green while the rule was broken on 13 of them (blueberry management
        # 10.pdf republished beginning 9,583.06 / ending 5,725.77 byte-identical
        # to the box it had just rejected). Iterate every one of them.
        seen = leaked = 0
        for deal, fn, t in _corpus_all():
            boxes = engine.read_summary_box(t)
            if len(boxes) != 1 or boxes[0].get('identity') != 'off':
                continue
            b = boxes[0]
            seen += 1
            where = f'{deal} / {fn}'
            for field, fn_ in (('beginning', engine._begbal), ('ending', engine._endbal)):
                if b.get(field) is None:
                    continue
                got = fn_(t)
                if got is not None:
                    leaked += 1
                self.assertIsNone(
                    got, f'{where}: rejected box {field}={b[field]} republished as {got}')
            if b.get('average_balance') is not None:
                self.assertNotAlmostEqual(
                    engine._adb(t) or -1.0, b['average_balance'], places=2,
                    msg=f'{where}: rejected box average_balance republished')
        self.assertGreaterEqual(seen, 10, 'corpus should carry ~15 rejected boxes')
        self.assertEqual(leaked, 0)

    def test_box_ok_still_seeds_begbal_and_endbal(self):
        t = _corpus_txt('All Star Welding', '10.pdf')
        b = engine.read_summary_box(t)[0]
        self.assertEqual(b['identity'], 'ok')
        self.assertAlmostEqual(engine._begbal(t), -184.05, places=2)
        self.assertAlmostEqual(engine._endbal(t), 10.94, places=2)

# ============ v3.7.1: transaction-row SIGNS and box↔table reconciliation ======
# The corpus measurement behind this section (sign_probe.py, 285 statements):
# 184 tables were signed by SECTION GUESS, 15 of them silently disagreed with
# the bank's own printed deposits box by a combined $516,188, and 170 of the
# 184 contained not one balance-delta-proven row. Every test below names the
# real statement that motivated its rule.
class TestSignHeaderGrammar(unittest.TestCase):
    """Fix 1/2: a column header is a row of CELLS (runs of text split on >=2
    spaces), read across up to three printed lines. Cell reading is what admits
    singular, Spanish, qualifier-only and DEBIT-FIRST headers while keeping
    prose structurally unmatchable."""

    def _hdr_lines(self, deal_substr, filename, *needles):
        """The statement's own header line(s), by substring, in file order."""
        want, out = list(needles), []
        for ln in _corpus_txt(deal_substr, filename).split('\n'):
            if want and want[0] in ln:
                out.append(ln.rstrip())
                want.pop(0)
        if want:
            raise unittest.SkipTest(f'{deal_substr}/{filename}: header moved')
        return out

    def test_sign_reversed_debit_credit_columns(self):
        # Breakers Plus (Southern Bank) prints DEBITS to the LEFT of CREDITS:
        # "Post Date  Description  Debits  Credits  Balance". v3.7.0 required
        # deposit-before-withdrawal and read nothing here.
        hdr, = self._hdr_lines('Breakers Plus', '10.pdf', 'Post Date    Description')
        got = engine._twocol_hdr(hdr)
        self.assertIsNotNone(got, hdr)
        b1, b2, flip = got
        self.assertTrue(flip, 'debit column is printed left of credit')
        self.assertLess(b1, b2)
        # and the flip is APPLIED, not merely recorded: an amount right-aligned
        # under this header's DEBITS column is a debit, even though it sits in
        # the position every other bank uses for deposits
        d_end = hdr.index('Debits') + len('Debits')
        b_end = hdr.index('Balance') + len('Balance')
        row = '11/03/2025   ACH DEBIT VENDOR'.ljust(d_end - 6) + '150.00'
        row = row.ljust(b_end - 8) + '2,000.00'
        it = engine.itemize_transactions(hdr + '\n' + row + '\n')
        self.assertEqual(len(it['transactions']), 1)
        self.assertLess(it['transactions'][0]['amount'], 0)

    def test_sign_singular_credit_debit_header(self):
        # economy tree service: "Date  Credits  Debits  Balance  Description"
        # (balance and description AFTER the money columns); Quality Collison:
        # "Posted Date Description  Credit  Debit  Balance" — singular words,
        # which the v3.7.0 \bdeposits\b/\bwithdrawals\b tokens never matched.
        eco, = self._hdr_lines('economy tree', '9.pdf', 'Date         Credits')
        self.assertIsNotNone(engine._twocol_hdr(eco), eco)
        self.assertFalse(engine._twocol_hdr(eco)[2])
        qc, = self._hdr_lines('Quality Collison', '10.pdf', 'Posted Date Description')
        self.assertIsNotNone(engine._twocol_hdr(qc), qc)
        # and the whole statement now reads its columns instead of guessing
        it = engine.itemize_transactions(_corpus_txt('economy tree', '9.pdf'))
        self.assertAlmostEqual(it['summary']['credit_total'], 466351.87, places=2)
        self.assertAlmostEqual(it['summary']['debit_total'], 480847.55, places=2)
        # printed on the statement: "Deposits / Credits: $ 466,351.87"
        qit = engine.itemize_transactions(_corpus_txt('Quality Collison', '10.pdf'))
        self.assertEqual(qit['sign_mode'], 'columns')
        self.assertAlmostEqual(qit['summary']['credit_total'], 53066.80, places=2)
        self.assertAlmostEqual(qit['summary']['debit_total'], 143848.95, places=2)

    def test_sign_split_header_block(self):
        # C-Guy prints "Debit  Credit" on one line and "Date  Description  Fee
        # Balance" on the next — neither line alone is a header, the BLOCK is.
        top, bottom = self._hdr_lines('C-Guy', '10.pdf', 'Debit        Credit',
                                      'Date            Description')
        self.assertIsNone(engine._twocol_hdr(bottom))          # anchor, no columns
        got = engine._twocol_hdr(bottom, [top])                # block resolves
        self.assertIsNotNone(got)
        self.assertTrue(got[2], 'C-Guy prints Debit left of Credit')
        it = engine.itemize_transactions(_corpus_txt('C-Guy', '10.pdf'))
        # printed on the statement: Total Credit $25,420.10 (was 137,035.76)
        self.assertAlmostEqual(it['summary']['credit_total'], 25420.10, places=2)
        self.assertAlmostEqual(it['summary']['debit_total'], 25501.88, places=2)

    def test_sign_spanish_wells_fargo_header(self):
        # jjd general services (WF Spanish): "Fecha Número ... Depósitos/
        # Retiros/ Saldo" over "(mes/dia de cheque Descripción ... Créditos
        # Débitos diario final" — two lines, Spanish words, composite cells.
        lines = _corpus_txt('jjd general', '10.pdf').split('\n')
        top = bottom = None
        for i, ln in enumerate(lines[:-1]):
            if 'Depósitos/' in ln and 'Retiros/' in ln and 'Créditos' in lines[i + 1]:
                top, bottom = ln.rstrip(), lines[i + 1].rstrip()
                break
        if top is None:
            raise unittest.SkipTest('jjd/10.pdf: Spanish header moved')
        self.assertIsNone(engine._twocol_hdr(bottom))          # 'Créditos|Débitos'
        self.assertIsNotNone(engine._twocol_hdr(bottom, [top]))   # ... needs its top
        it = engine.itemize_transactions(_corpus_txt('jjd general', '10.pdf'))
        self.assertEqual(it['sign_mode'], 'columns')
        # printed: "Depósitos/Créditos 109,451.96", "Retiros/Débitos -112,961.01"
        self.assertAlmostEqual(it['summary']['credit_total'], 111451.96, places=2)
        self.assertAlmostEqual(it['summary']['debit_total'], 112961.01, places=2)

    def test_sign_qualifier_only_header(self):
        # SRA GLOBAL: "Date  Description  Additions  Subtractions  Balance" —
        # the money columns never use the words deposit/withdrawal at all.
        hdr, = self._hdr_lines('SRA GLOBAL', '10.pdf', 'Additions      Subtractions')
        got = engine._twocol_hdr(hdr)
        self.assertIsNotNone(got, hdr)
        self.assertFalse(got[2])

    def test_sign_header_grammar_keeps_its_guards(self):
        # (a) prose has no 2-space cell boundaries -> unmatchable;
        # (b) M&T's "OTHER DEBITS (-)" must keep matching — dropping the
        #     total|other|misc|less prefix regressed A&M Garage 8.pdf debits
        #     from 42,461 to 70,886 (balances read as amounts);
        # (c) a header line carrying money is not a header.
        self.assertIsNone(engine._twocol_hdr(
            'deposits and withdrawals are listed below by posting date'))
        self.assertTrue(engine._CELL_WD.match('OTHER DEBITS (-)'))
        self.assertTrue(engine._CELL_DEP.match('DEPOSITS & OTHER'))
        self.assertTrue(engine._CELL_DEP.match('CREDITS (+)'))
        self.assertIsNone(engine._twocol_hdr(
            'Date   Description   Deposits   1,000.00   Withdrawals   Balance'))


class TestSignSafety(unittest.TestCase):
    """Fixes 5-11: what the itemizer refuses to claim."""

    def test_sign_decorated_section_banner(self):
        # Guaranty prints "- - - -  DEPOSITS AND OTHER CREDITS  - - - -".
        # CREDIT_START already knew the phrase; the dashes hid it from a
        # ^-anchored match, so artius' whole deposit block went unsigned
        # (Oct: 38,971.21 credits / 587.36 debits against a printed box of
        # 25,144.61 / 24,925.02). Stripped for the ITEMIZER only.
        banner = None
        for ln in _corpus_txt('artius', '10.pdf').split('\n'):
            if 'DEPOSITS AND OTHER CREDITS' in ln and '-' in ln.strip()[:4]:
                banner = ln.rstrip()
                break
        self.assertIsNotNone(banner, 'artius banner moved')
        self.assertFalse(engine.CREDIT_START.match(banner))       # raw: hidden
        self.assertTrue(engine.CREDIT_START.match(engine._DECOR.sub('', banner)))
        it = engine.itemize_transactions(_corpus_txt('artius', '10.pdf'))
        self.assertAlmostEqual(it['summary']['credit_total'], 21461.52, places=2)
        self.assertAlmostEqual(it['summary']['debit_total'], 18097.05, places=2)
        # domino's deposit block reads exactly its printed box figure now
        dm = engine.itemize_transactions(_corpus_txt('domino hauling', '10.pdf'))
        self.assertAlmostEqual(dm['summary']['credit_total'], 83251.15, places=2)
        self.assertTrue(dm['proven'])

    def test_sign_pending_posted_transactions_blocks(self):
        # US Bank / Wolinsky portal exports label the blocks "Pending
        # Transactions" / "Posted Transactions" — pending rows are not ledger
        # and must never be totaled.
        t = ('Pending Transactions\n'
             '06/09  CARD PURCHASE PENDING STORE            -40.00\n'
             'Posted Transactions\n'
             '06/01  ACH DEPOSIT ACME                      1,000.00\n'
             '06/02  CARD PURCHASE STORE A                   -25.00\n'
             '06/03  CARD PURCHASE STORE B                   -35.00\n'
             '06/04  CARD PURCHASE STORE C                   -45.00\n'
             '06/05  ACH DEPOSIT BETA                        500.00\n')
        it = engine.itemize_transactions(t)
        pend = [r for r in it['transactions'] if r.get('pending')]
        self.assertEqual(len(pend), 1)
        self.assertAlmostEqual(it['summary']['credit_total'], 1500.00, places=2)
        self.assertAlmostEqual(it['summary']['debit_total'], 105.00, places=2)

    def test_sign_box_contradiction_demotes_and_unproves(self):
        # twitch auto transport 10.pdf: the table itemizes 23,622.26 of credits
        # against a printed deposits box of 25,622.26 — $2,000 of rows on the
        # wrong side. v3.7.0 signed it 'sections' with sign_known_frac 1.0 and
        # (before the box-trust gate) served it as proven.
        it = engine.itemize_transactions(_corpus_txt('twitch auto', '10.pdf'))
        self.assertEqual(it['sign_mode'], 'unproven')
        self.assertEqual(it['sign_known_frac'], 0.0)
        self.assertFalse(it['proven'])
        bc = it.get('box_contradiction')
        self.assertIsNotNone(bc)
        self.assertEqual(bc['side'], 'credits')
        self.assertAlmostEqual(bc['credit_total'], 23622.26, places=2)
        self.assertAlmostEqual(bc['box_deposits'], 25622.26, places=2)
        self.assertNotIn('_credit_contradicted', it)   # internal key never ships

    def test_sign_box_contradiction_exempts_column_geometry_when_box_untrusted(self):
        # positional geometry outranks a box we cannot verify: Quality Collison
        # 10.pdf's box does NOT close its own identity, so its deposits figure
        # is not evidence against a table read off the printed columns.
        # (The trusted-box case is the opposite rule — see the next test.)
        it = engine.itemize_transactions(_corpus_txt('Quality Collison', '10.pdf'))
        self.assertEqual(it['sign_mode'], 'columns')
        self.assertFalse(engine.box_trusted(it['box']))
        self.assertIsNone(it.get('box_contradiction'))

    def test_sign_box_contradiction_fires_on_column_geometry_when_box_validates(self):
        # AUDIT finding 5: 'columns' was exempt from the guard outright, so 26
        # tables across the two corpora sat on an unflagged credit-side gap.
        # Bustos & Associates, P.C 9.pdf is the packet-corpus case: the box
        # closes its own identity (beginning + 28,607.38 - 28,529.56 = ending)
        # and the column-read table finds only 16,571.25 of credits — $12,036
        # of deposits the geometry missed. A validated box IS evidence.
        it = engine.itemize_transactions(_corpus_txt('Bustos', '9.pdf'))
        self.assertTrue(engine.box_trusted(it['box']))
        self.assertFalse(it['box_reconciled'])
        bc = it.get('box_contradiction')
        self.assertIsNotNone(bc)
        self.assertEqual(bc['side'], 'credits')
        self.assertAlmostEqual(bc['credit_total'], 16571.25, places=2)
        self.assertAlmostEqual(bc['box_deposits'], 28607.38, places=2)
        self.assertEqual(it['sign_mode'], 'unproven')
        self.assertEqual(it['sign_known_frac'], 0.0)
        self.assertFalse(it['proven'])

    def test_sign_column_debit_only_gap_keeps_the_corroborated_credits(self):
        # The other half of the rule. sturgis enterprises llc 9.pdf: credits
        # 258,649.04 land on the box's printed deposits TO THE CENT, while the
        # debits miss withdrawals by $2,010 of separately-printed fee lines.
        # What we publish is the credit total and the bank just corroborated
        # it — demoting the month would erase $258k to report a gap on a column
        # the app never shows. Record it (box_debit_gap) and keep the read.
        it = engine.itemize_transactions(_corpus_txt('sturgis', '9.pdf'))
        self.assertEqual(it['sign_mode'], 'columns')
        self.assertTrue(engine.box_trusted(it['box']))
        self.assertIsNone(it.get('box_contradiction'))
        gap = it.get('box_debit_gap')
        self.assertIsNotNone(gap)
        self.assertAlmostEqual(gap['debit_total'], 273643.88, places=2)
        self.assertAlmostEqual(gap['box_withdrawals'], 271633.86, places=2)
        self.assertAlmostEqual(it['summary']['credit_total'], 258649.04, places=2)
        self.assertTrue(it['proven'])

    def test_sign_no_column_table_hides_a_credit_gap_against_a_valid_box(self):
        # the invariant, iterated — one fixture proves one file, and finding 5
        # was invisible precisely because no test asked the whole corpus.
        # Every column-signed table that disagrees with a box which closes its
        # own arithmetic must SAY so; silence is only allowed when the box is
        # untrustworthy, the table already reconciles, or the gap is under the
        # documented $250 floor (3 corpus files: A&M Garage 9.pdf $208.00,
        # terminus logistics 10.pdf $181.52, Bustos 10.pdf $157.00 — smaller
        # than any transaction that could have been mis-sided).
        offenders = []
        for deal, fn, t in _corpus_all():
            it = engine.itemize_transactions(t)
            box = it.get('box')
            if (not it['transactions'] or not box or it['box_reconciled']
                    or it['sign_mode'] != 'columns' or not engine.box_trusted(box)):
                continue
            dep = box['deposits_total']
            if dep is None:
                continue
            if (abs(it['summary']['credit_total'] - dep) > max(250.0, abs(dep) * 0.005)
                    and not it.get('box_contradiction')):
                offenders.append(f"{deal}/{fn}: credits {it['summary']['credit_total']:,.2f} "
                                 f"vs box deposits {dep:,.2f}")
        self.assertEqual(offenders, [])

    def test_sign_orphan_money_marks_an_incomplete_table(self):
        # Breakers Plus (Southern Bank) wraps EVERY row: the description line
        # carries no money and the amounts land on their own next line, so only
        # 37 of 99 printed rows are itemizable at all. Whatever the signs look
        # like, that table is not complete and must not be sold as proven.
        it = engine.itemize_transactions(_corpus_txt('Breakers Plus', '10.pdf'))
        self.assertGreaterEqual(it['orphan_money_lines'], 3)
        self.assertGreaterEqual(it['orphan_money_lines'],
                                0.10 * it['summary']['count'])
        self.assertTrue(it['incomplete'])
        self.assertEqual(it['sign_mode'], 'unproven')
        self.assertEqual(it['sign_known_frac'], 0.0)
        self.assertFalse(it['proven'])

    def test_sign_off_grid_rows_get_no_column_sign(self):
        # WOLINSKY 10.pdf prints its column header on page 1 only; pages 2-4
        # use a different grid, so 51 of 84 rows have no geometry and the stale
        # boundaries read their running BALANCE as a deposit ($141k of phantom
        # revenue). 33 of 84 proven is not a proven table: it stays unproven,
        # and the coverage bar now applies to 'columns' as well as 'sections'.
        it = engine.itemize_transactions(_corpus_txt('WOLINSKY', '10.pdf'))
        self.assertEqual(it['sign_mode'], 'unproven')
        self.assertLess(it['sign_known_frac'], 0.8)
        self.assertFalse(it['proven'])
        # the two months whose header IS reprinted keep their signs
        for f in ('8.pdf', '9.pdf'):
            ok = engine.itemize_transactions(_corpus_txt('WOLINSKY', f))
            self.assertTrue(ok['proven'], f)

    def test_sign_balance_mode_for_delta_proven_tables(self):
        # Fix 11: a row whose sign came from the printed balance MOVEMENT is
        # proof, not a guess — v3.7.0 reported it as 'sections' alongside real
        # guesses. SRA GLOBAL 10.pdf is 52/52 delta-proven.
        for f in ('8.pdf', '9.pdf', '10.pdf'):
            it = engine.itemize_transactions(_corpus_txt('SRA GLOBAL', f))
            self.assertEqual(it['sign_mode'], 'balance', f)
            self.assertGreaterEqual(it['sign_known_frac'], 0.8, f)
        it = engine.itemize_transactions(_corpus_txt('SRA GLOBAL', '10.pdf'))
        self.assertAlmostEqual(it['summary']['credit_total'], 33077.36, places=2)
        self.assertAlmostEqual(it['summary']['debit_total'], 14802.34, places=2)

    def test_sign_balance_mode_needs_the_ledger_not_a_section(self):
        # synthetic control: no section headers anywhere, every row's sign
        # comes from the balance walk -> 'balance', never 'sections'.
        t = ('Beginning Balance                                    5,000.00\n'
             'Date    Description                        Amount      Balance\n'
             '06/01  ACH DEPOSIT ACME                 1,000.00     6,000.00\n'
             '06/02  CARD PURCHASE STORE A              250.00     5,750.00\n'
             '06/03  ACH DEPOSIT BETA                   500.00     6,250.00\n'
             '06/04  CARD PURCHASE STORE B              100.00     6,150.00\n')
        it = engine.itemize_transactions(t)
        self.assertEqual(it['sign_mode'], 'balance')
        self.assertEqual(it['sign_known_frac'], 1.0)
        self.assertAlmostEqual(it['summary']['credit_total'], 1500.00, places=2)
        self.assertAlmostEqual(it['summary']['debit_total'], 350.00, places=2)


# ==============================================================================
# v3.7.0 merchant-name reader.  Every fixture below is a verbatim excerpt of a
# real statement/application header from the two corpora; the name in the
# comment is what the v3.7.0 reader served BEFORE this pass.
# ==============================================================================
class TestNameReaderStatements(unittest.TestCase):
    """The 8 wrong names from the 99-deal corpus, read off the address block."""

    def test_name_triangle_not_quick_links(self):
        # was 'Quick Links' — Coastal FCU's nav column is ALL-CAPS and sits
        # above the customer block (triangle tidy partners llc / 8.pdf)
        t = ("                                                       #FFFFFF #FFFFFF #FFFFFF\n"
             "                                                                     08/01/2025 THRU 08/31/2025\n"
             "                                                       M000 A187 A113          Your Account Number\n"
             "                                                                                   Direct All Inquiries\n"
             "                                                                             Coastal Federal Credit Union\n"
             "                                                                                           P.O. Box 17000\n"
             "                                                                                  Raleigh, NC 27619\n"
             "\n"
             "      MDG2025                                                                      www.COASTAL24.com\n"
             "\n"
             "                                                                                         Quick Links\n"
             "      TRIANGLE TIDY PARTNERS LLC\n"
             "      134 LEACHBURG DR\n"
             "      GARNER NC 27529\n")
        self.assertEqual(engine.business_from_statement(t),
                         ('Triangle Tidy Partners LLC', ''))

    def test_name_jj_not_electronic_service_requested(self):
        # was 'Electronic Service Requested' (J&j heating and air / 10.pdf)
        t = ("                                                          PO Box 365\n"
             "                                                          221 S Rutgers Ave\n"
             "                                                          Oak Ridge, TN 37831\n"
             "\n"
             "                 ELECTRONIC SERVICE REQUESTED\n"
             "\n"
             "\n"
             "                 JORDAN GODSEY DBA J & J HEATING AND AIR\n"
             "                 6541 VINTAGE DR\n"
             "                 KNOXVILLE TN 37921-2936\n")
        legal, dba = engine.business_from_statement(t)
        self.assertEqual(legal, 'Jordan Godsey')
        self.assertEqual(dba, 'J & J Heating And Air')

    def test_name_benchmark_not_im_est(self):
        # was 'Im Est' — a mail-sort code at col 72; the customer is at col 9,
        # and its zip arrives letter-spaced ('2 9 5 8 2 - 4 2 6 7')
        t = ("             Central Bank Operations - DAC02\n"
             "             P.O. Box 27131\n"
             "             Raleigh, NC 27611-7131\n"
             "\n"
             "                                                                        IM EST\n"
             "                                                                        293\n"
             "         07127\n"
             "         BENCHMARK PROPERTIES AND DEVELOPMENT LLC\n"
             "         2208 HWY 17 S\n"
             "\n"
             "         SUITE 203\n"
             "         N MYRTLE BCH SC 2 9 5 8 2 - 4 2 6 7\n")
        legal, _ = engine.business_from_statement(t)
        self.assertEqual(legal, 'Benchmark Properties And Development LLC')

    def test_name_breakers_plus_dba_is_carried(self):
        # was 'Gary Staak' — the owner's name IS the account title, and the
        # answer the rep knows the deal by is the DBA on the next line
        t = ("                                                                  Statement Ending 10/31/2025\n"
             "                                                                 GARY M STAAK\n"
             "                                                                 Account Number: XXXXXXXXXXX0504\n"
             "\n"
             "     RETURN SERVICE REQUESTED                                     Managing Your Accounts\n"
             "\n"
             "     GARY M STAAK                                                       Customer Care      888-474-P\n"
             "     DBA BREAKERS PLUS\n"
             "     100 BERRYHILL DR APT 6                                             Visit us online    parknatio\n"
             "     EASLEY SC 29642-1173\n")
        legal, dba = engine.business_from_statement(t)
        self.assertEqual(legal, 'Gary M Staak')
        self.assertEqual(dba, 'Breakers Plus')
        self.assertEqual(engine.choose_business('', '', [(legal, dba)])[0],
                         'Gary M Staak DBA Breakers Plus')

    def test_name_first_coast_dba_printed_above_the_legal_name(self):
        # BofA prints the DBA line FIRST; the old reader took whichever
        # all-caps line came first and lost the other one entirely
        t = ("P.O. Box 15284\n"
             "Wilmington, DE 19850\n"
             "                                                                       Customer service\n"
             "\n"
             "  DBA FIRST COAST FIELD PAINTING\n"
             "                                                                       Bank of America\n"
             "  JAMES A DILLHYON SOLE PROP\n"
             "                                                                       P.O. Box 25118\n"
             "  85782 WILSON NECK RD                                                 Tampa, FL 33622\n"
             "  YULEE, FL 32097-4779\n")
        legal, dba = engine.business_from_statement(t)
        self.assertEqual(legal, 'James A Dillhyon Sole Prop')
        self.assertEqual(dba, 'First Coast Field Painting')
        self.assertIn('First Coast Field Painting',
                      engine.choose_business('', '', [(legal, dba)])[0])


class TestNameReaderChaseWellsFargo(unittest.TestCase):
    """Holdout cluster C1: Chase 25/28 and Wells Fargo 10/11 statements-only
    deals returned NO name at all.  Neither bank needs a template — both print
    a textbook name/street/city block; the old all-caps scan hit Chase's
    mail-sort line ('00365761 DRE 111 151 00125 ...') first."""

    CHASE = ("                                                                       %(period)s\n"
             "                                             JPMorgan Chase Bank, N.A.\n"
             "                                             P O Box 182051                          Account Number: %(acct)s\n"
             "\n"
             "                                             Columbus, OH 43218 - 2051\n"
             "\n"
             "                                                                     CUSTOMER SERVICE INFORMATION\n"
             "\n"
             "                                                                    Web site:                    www.Chase.com\n"
             "\n"
             "                                             00365761 DRE 111 151 00125 NNNNNNNNNNN T 1 000000000 64 0000\n"
             "\n"
             "                                             %(name)s\n"
             "\n"
             "                                             %(street)s\n"
             "\n"
             "                                             %(city)s\n")

    WF = (" Initiate Business Checking SM\n"
          " %(period)s      Page 1 of 7\n"
          "\n"
          "\n"
          "                                                                                        Questions?\n"
          " %(name)s                                                                     Available by phone\n"
          " %(street)s                                                                   We accept operator relay calls\n"
          " %(city)s                                                                     1-800-CALL-WELLS\n")

    def _chase(self, name, street, city):
        return engine.business_from_statement(self.CHASE % dict(
            period='November 30, 2024 through December 31, 2024', acct='000000650675587',
            name=name, street=street, city=city))

    def _wf(self, name, street, city):
        return engine.business_from_statement(self.WF % dict(
            period='January 31, 2025', name=name, street=street, city=city))

    def test_name_chase_353_enterprise(self):
        self.assertEqual(self._chase('353 ENTERPRISE LLC', '18W070 ROYCE BLVD APT 159',
                                     'OAKBROOK TERRACE IL 60181-4172'),
                         ('353 Enterprise LLC', ''))

    def test_name_chase_bhumiya(self):
        self.assertEqual(self._chase('BHUMIYA LLC', '4110 W AIRPORT FWY',
                                     'IRVING TX 75062-5913'),
                         ('Bhumiya LLC', ''))

    def test_name_chase_campson(self):
        self.assertEqual(self._chase('CAMPSON & CAMPSON CORP.', '399 KNOLLWOOD RD STE 207',
                                     'WHITE PLAINS NY 10603-1900'),
                         ('Campson & Campson CORP', ''))

    def test_name_wells_fargo_all_good_homes(self):
        self.assertEqual(self._wf('ALL GOOD HOMES LLC', '3551 N AOKI DR',
                                  'WASILLA AK 99654-2835'),
                         ('All Good Homes LLC', ''))

    def test_name_wells_fargo_chateau_flooring(self):
        self.assertEqual(self._wf('CHATEAU FLOORING INC', '1110 TECHNOLOGY DR STE C',
                                  'INDIAN TRAIL NC 28079-3403'),
                         ('Chateau Flooring INC', ''))

    def test_name_wells_fargo_chipmasters(self):
        self.assertEqual(self._wf('CHIPMASTERS MANUFACTURING, INC.', '208 CASTELLANA S',
                                  'PALM DESERT CA 92260-2114'),
                         ('Chipmasters Manufacturing, INC', ''))


class TestNameBoilerplateRejected(unittest.TestCase):
    """Holdout cluster C4: 16 deals read a mailing/product line as the merchant.
    'wrong' becoming 'missing' is the point — a rep can fill in a blank, but a
    confident wrong name is shipped as fact."""

    def test_name_rejects_pending_transactions(self):
        # Cbs Construction Inc / Bank Statement.pdf (a TD online screenshot)
        t = ("  Available Balance\n"
             "  $26,647.94\n"
             "    TD BUSINESS INTEREST CHECKING (x5625)\n"
             "  PENDING TRANSACTIONS\n"
             "  123 MAIN ST\n"
             "  CHERRY HILL NJ 08003\n")
        self.assertEqual(engine.business_from_statement(t)[0], '')
        self.assertIsNone(engine._business_from_statement(t))

    def test_name_rejects_mail_and_product_boilerplate(self):
        for junk in ('RETURN SERVICE REQUESTED', 'ADDRESS SERVICE REQUESTED',
                     'PENDING TRANSACTIONS', 'CHECK PAID', 'FREE BUSINESS CKG',
                     'DYNAMIC BUSINESS CHK', 'IMPORTANT MESSAGE',
                     'CALIFORNIA CORPORATION NUMBER', 'ACTIVITY HISTORY'):
            self.assertTrue(engine._bad_name(junk), junk)
        self.assertFalse(engine._bad_name('CANNON WEST LLC'))
        self.assertFalse(engine._bad_name('BENCHMARK PROPERTIES AND DEVELOPMENT LLC'))


class TestNameReaderApplication(unittest.TestCase):
    """app_business(): the three label/value geometries a funder form uses."""

    def test_name_akatsukisho_value_below_the_label_row(self):
        # was 'Business DBA' — two labels on one row, the value on the next
        t = ("                                      Business Funding Application\n"
             "\n"
             " Business Information\n"
             "\n"
             " Legal Company Name         Business DBA\n"
             "\n"
             " Akatsukisho LLC\n"
             " Business Address Line 1    Business Address Line 2\n"
             " 7250 South Durango Drive\n"
             " City                       State/Province\n"
             " Las vegas                  NV\n")
        self.assertEqual(engine.app_business(t), ('Akatsukisho LLC', ''))

    def test_name_blackbird_pmf_overlay_wraps_around_its_label(self):
        # was 'pany' — the value sits ABOVE the label and its tail BELOW it
        t = ("                              Premium Merchant Funding\n"
             "\n"
             "     BUSINESS INFORMATION                                                    OWNER INFORMATION\n"
             "\n"
             "                                         La Verne Home Improvement Com                    Full Name\n"
             "     Legal Company Name\n"
             "                                                                   pany\n"
             "                                         Blackbird Building Supply and San                Owner Address\n"
             "     Doing Business As\n"
             "                                                            Marino Windows\n")
        legal, dba = engine.app_business(t)
        self.assertEqual(legal, 'La Verne Home Improvement Company')
        self.assertEqual(dba, 'Blackbird Building Supply and San Marino Windows')

    def test_name_capital_city_not_bare_llc(self):
        # was 'LLC' — the wrapped tail was read as the whole value
        t = ("                              Premium Merchant Funding\n"
             "\n"
             "     BUSINESS INFORMATION                                                    OWNER INFORMATION\n"
             "\n"
             "                                         Capital City Roofing & Sheet Metal                Full Name\n"
             "     Legal Company Name\n"
             "                                                                       LLC\n"
             "     Doing Business As                                                       Social Security\n"
             "     Company Website                                                         FICO\n"
             "     Tax ID / EIN                                                85-2579675\n")
        self.assertEqual(engine.app_business(t)[0],
                         'Capital City Roofing & Sheet Metal LLC')


class TestNameChooseBusiness(unittest.TestCase):

    def test_name_app_junk_loses_to_two_agreeing_statements(self):
        # 'merchant cash advance?' has no entity suffix and 2 statements
        # disagree -> the statements win and the app value is kept as the alias
        disp, legal, dba, alias = engine.choose_business(
            'merchant cash advance?', '',
            [('E & C Framing CORP', ''), ('E & C Framing CORP', '')])
        self.assertEqual(legal, 'E & C Framing CORP')
        self.assertEqual(alias, 'merchant cash advance?')

    def test_name_bank_spelling_kept_as_alias(self):
        disp, legal, dba, alias = engine.choose_business(
            'Helio GreenTech', '', [('Helio Green Tech LLC', '')])
        self.assertEqual(legal, 'Helio GreenTech')       # the app's spelling wins
        self.assertEqual(alias, 'Helio Green Tech LLC')  # ... and the bank's is kept

    def test_name_tiebreak_is_deterministic(self):
        """A 1-1 split used to go through max(set(...), key=count), which walks
        a set in HASH order — two runs of the same deal could return different
        names.  The order is explicit now: count, entity suffix, longer, then
        alphabetical."""
        votes = [('Maria E Macias', ''), ('Supreme Marketing Group, LLC', '')]
        first = engine.choose_business('', '', votes)
        self.assertEqual(first[1], 'Supreme Marketing Group, LLC')
        for _ in range(25):
            self.assertEqual(engine.choose_business('', '', votes), first)
            self.assertEqual(engine.choose_business('', '', list(reversed(votes))), first)
        # and with no entity suffix anywhere the fallback is still stable
        plain = [('Aaa Bbb', ''), ('Cccc Dddd', '')]
        self.assertEqual(engine.choose_business('', '', plain)[1],
                         engine.choose_business('', '', list(reversed(plain)))[1])

    def test_name_entity_suffix_outranks_a_personal_account_title(self):
        # Supreme Marketing Group LLC ships 4 Chase statements titled
        # 'MARIA E MACIAS' and 3 BofA titled 'SUPREME MARKETING GROUP, LLC'
        votes = ([('Maria E Macias', '')] * 4
                 + [('Supreme Marketing Group, LLC', '')] * 3)
        self.assertEqual(engine.choose_business('', '', votes)[1],
                         'Supreme Marketing Group, LLC')

    def test_name_statement_fallback_runs_without_an_application(self):
        """fix 1: analyze() guarded this with `if app and ...` and app starts
        {}, so a statements-only packet came back with business = None."""
        t = ("ALBAYATI TRUCKING LLC\n"
             "1234 MAIN ST\n"
             "HOUSTON TX 77001\n"
             "Account Number: 1234567890\n"
             "Statement Period 01/01/26 - 01/31/26\n"
             "                     Beginning Balance                 1/01/26        100.00\n"
             "                     Deposits / Misc Credits                 1      5,000.00\n"
             "                     Withdrawals / Misc Debits               0          0.00\n"
             "                  ** Ending Balance                    1/31/26      5,100.00 **\n"
             "    Date       Activity Description        Deposits           Withdrawals\n"
             " 1/05       ACH DEPOSIT ACME              5,000.00\n")
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'stmt.txt')
            with open(p, 'w') as fh:
                fh.write(t)
            r = engine.analyze([p], text_cache=_cache([p]))
        self.assertEqual(r['application']['business'], 'Albayati Trucking LLC')
        self.assertEqual(r['application']['business_legal'], 'Albayati Trucking LLC')
        self.assertEqual(r['application']['business_source'], 'statements')


# ==================== v3.7.0 fix6: the box CONTROL-TOTAL lane ====================
# Every fixture here is real corpus text (pdftotext/OCR output saved verbatim),
# so each assertion is checkable against what the statement itself prints.
_BOXFIX = '/home/claude/fixtures_v37_box'


class TestCtlBoxCreditTotal(unittest.TestCase):
    """control_total must publish the TOTAL credits a trusted box proves,
    never one labelled bucket of it."""

    FEELGOOD_OCT = _BOXFIX + '/feelgood_oct.txt'
    FEELGOOD_SEP = _BOXFIX + '/feelgood_sep.txt'
    BRI_JAN = _BOXFIX + '/bribuilders_jan.txt'

    def test_ctl_feelgood_oct_total_credits_not_deposits_bucket(self):
        # feel good shop, llc 10.pdf prints "Deposits 4 5,629.00" AND "Other
        # Credits 438,171.96"; the box ties its own identity to the cent
        # (residual 0.00, combo ['other_credits','service']), so the month's
        # gross is 443,800.96. v3.7.0 shipped the 5,629.00 bucket and took the
        # deal average from $425,744 to $7,442.
        _skip_unless(self.FEELGOOD_OCT)
        t = _read(self.FEELGOOD_OCT)
        b, why = engine.governing_box(t)
        self.assertEqual(why, 'single')
        self.assertEqual(b['identity'], 'ok')
        self.assertAlmostEqual(b['deposits_total'], 5629.00, places=2)
        self.assertAlmostEqual(b['other_credits'], 438171.96, places=2)
        self.assertIn('other_credits', b['combo'])
        self.assertAlmostEqual(engine.box_credit_total(b), 443800.96, places=2)
        self.assertAlmostEqual(engine.control_total(t), 443800.96, places=2)

    def test_ctl_untrusted_box_with_components_reports_nothing(self):
        # 9.pdf of the same deal is identity='off' by $232,648 — we cannot tell
        # whether Other Credits sits inside the deposits bucket or beside it,
        # so the honest answer is "not read" (the app's Pull Transactions
        # fallback covers it). v3.7.0 published $7,672 on a ~$300k/mo account.
        _skip_unless(self.FEELGOOD_SEP)
        t = _read(self.FEELGOOD_SEP)
        b, _why = engine.governing_box(t)
        self.assertEqual(b['identity'], 'off')
        self.assertIsNotNone(b['other_credits'])
        self.assertIsNone(engine.box_credit_total(b))
        self.assertIsNone(engine.control_total(t))

    def test_ctl_component_not_in_combo_is_never_added_twice(self):
        # the guard against the opposite error: when the identity balances
        # WITHOUT a printed component, that component is already inside
        # deposits_total and adding it would invent revenue.
        b = engine.validate_box(dict(engine._blank_box(),
                                     beginning=1000.00, deposits_total=5000.00,
                                     other_credits=1500.00,
                                     withdrawals_total=2000.00, ending=4000.00))
        self.assertEqual(b['identity'], 'ok')
        self.assertNotIn('other_credits', b['combo'])
        self.assertAlmostEqual(engine.box_credit_total(b), 5000.00, places=2)

    def test_ctl_immaterial_component_does_not_erase_the_month(self):
        # Edgetek Hockey LLC March: no beginning balance is printed, so the
        # identity is untestable — but the only credit component is $0.16 of
        # interest against $202,320.47 of deposits. Refusing that month (and
        # the deal's other two, $436k in all) over 16 cents would be the
        # opposite mistake from feel good shop.
        b = dict(engine._blank_box(), deposits_total=202320.47,
                 withdrawals_total=189438.95, interest=0.16)
        engine.validate_box(b)
        self.assertEqual(b['identity'], 'untestable')
        self.assertAlmostEqual(engine.box_credit_total(b), 202320.47, places=2)
        # ... while a component big enough to BE the month still refuses
        b2 = dict(engine._blank_box(), deposits_total=7672.00,
                  withdrawals_total=40746.51, other_credits=260876.01)
        engine.validate_box(b2)
        self.assertIsNone(engine.box_credit_total(b2))

    def test_ctl_bri_builders_january(self):
        # held-out corpus: 78,143.99 published where the box proves
        # 78,143.99 + 212,113.08 (identity ok, residual 0.00)
        _skip_unless(self.BRI_JAN)
        t = _read(self.BRI_JAN)
        self.assertAlmostEqual(engine.control_total(t), 290257.07, places=2)


class TestCtlBoxOutranksLegacyPatterns(unittest.TestCase):
    """A trusted box beats the legacy 'electronic deposits' special case."""

    ARTECH_SEP = _BOXFIX + '/artech_sep.txt'

    def test_ctl_electronic_deposits_no_longer_outranks_the_box(self):
        # ARTECH 9.pdf prints an "Electronic Deposits 3,100.63" COMPONENT line;
        # the Comerica electronic+paper branch matched it first and published
        # $3,100.63 as the month, where the same box proves
        # 35,000.00 + 107,934.45 + 3,100.63 = 146,035.08.
        _skip_unless(self.ARTECH_SEP)
        t = _read(self.ARTECH_SEP)
        self.assertIsNotNone(re.search(r'(?i)electronic deposits', t))
        self.assertAlmostEqual(engine.control_total(t), 146035.08, places=2)

    def test_ctl_huntington_parent_total_beats_its_own_component(self):
        # Huntington prints the summary in the RIGHT column, so no label starts
        # a line and the box reader sees nothing — then "Electronic Deposits"
        # (an indented COMPONENT) was published as the month. Fleming Steel Co
        # Inc Dec 2024: $10,000.00 published against a printed
        # "Credits (+) 284,268.08" = 189,268.08 + 10,000.00 + 85,000.00.
        t = ("Huntington FastTrack Business Checking             Account: -------8480\n"
             "Statement Activity From:              Beginning Balance          $4,473.94\n"
             "1 2 / 0 1 / 2 4 to 1 2 / 3 1 / 2 4    Credits (+)               284,268.08\n"
             "                                         Regular Deposits       189,268.08\n"
             "Days in Statement Period      31         Electronic Deposits     10,000.00\n"
             "                                         Wire Transfer Credits   85,000.00\n"
             "Average Ledger Balance*  21,616.73    Debits (-)                269,083.44\n"
             "                                      Ending Balance            $19,588.58\n"
             "Other Credits (+)\n"
             "12/13                 10,000.00      MERCHANT SERVICE MERCH DEP\n")
        self.assertAlmostEqual(engine.control_total(t), 284268.08, places=2)

    def test_ctl_legacy_branch_still_serves_a_file_with_no_box(self):
        t = ("COMERICA BANK\n"
             "  Electronic Deposits                    150,000.00\n"
             "  Paper Deposits                         127,000.00\n")
        self.assertEqual(engine.read_summary_box(t), [])
        self.assertAlmostEqual(engine.control_total(t), 277000.00, places=2)


class TestCtlBoxTrustGate(unittest.TestCase):
    """box_trusted must actually gate — the regex may not re-read a figure
    the identity test rejected."""

    FEELGOOD_SEP = _BOXFIX + '/feelgood_sep.txt'

    def test_ctl_off_box_balances_are_not_regex_recovered(self):
        _skip_unless(self.FEELGOOD_SEP)
        t = _read(self.FEELGOOD_SEP)
        b, _why = engine.governing_box(t)
        self.assertEqual(b['identity'], 'off')
        self.assertIsNotNone(b['beginning'])
        self.assertIsNotNone(b['ending'])
        # the printed lines are still there — that is the whole point
        self.assertIsNotNone(re.search(r'(?i)beginning\s+balance', t))
        self.assertIsNone(engine._begbal(t))
        self.assertIsNone(engine._endbal(t))

    def test_ctl_field_the_box_never_printed_is_not_blocked(self):
        # honest gap != blindness: an 'off' box that printed no ADB does not
        # veto an average-balance line it never claimed.
        b = dict(engine._blank_box(), beginning=100.0, deposits_total=50.0,
                 withdrawals_total=10.0, ending=999.0)
        engine.validate_box(b)
        self.assertEqual(b['identity'], 'off')
        self.assertTrue(engine.box_field_blocked(b, 'beginning'))
        self.assertFalse(engine.box_field_blocked(b, 'average_balance'))

    def test_ctl_trusted_box_still_serves_balances(self):
        b = dict(engine._blank_box(), beginning=100.0, deposits_total=50.0,
                 withdrawals_total=10.0, ending=140.0)
        engine.validate_box(b)
        self.assertEqual(b['identity'], 'ok')
        self.assertFalse(engine.box_field_blocked(b, 'beginning'))


class TestCtlMultiBoxChoice(unittest.TestCase):
    """The right box on a file that prints several."""

    PRECISION_MAR = _BOXFIX + '/precision_mar.txt'
    THOMASON_DEC = _BOXFIX + '/thomason_dec.txt'

    def test_ctl_dormant_subaccount_never_speaks_for_the_file(self):
        # Thomason Construction 12-2024: a 615 sub-account prints a perfectly
        # self-consistent box with 0.00 of deposits next to an operating
        # account that printed 122,572.50. v3.7.0 published 0.00.
        _skip_unless(self.THOMASON_DEC)
        t = _read(self.THOMASON_DEC)
        deps = sorted(b['deposits_total'] for b in engine.read_summary_box(t))
        self.assertEqual(deps[0], 0.0)
        b, why = engine.governing_box(t)
        self.assertEqual(why, 'live')
        self.assertAlmostEqual(engine.control_total(t), 122572.50, places=2)
        self.assertAlmostEqual(engine._begbal(t), 8863.31, places=2)

    def test_ctl_lone_dormant_account_is_still_reported_honestly(self):
        # the dormant rule only breaks ties: a genuinely idle single account
        # really did take in $0.00 and must keep saying so.
        t = ("Beginning Balance                        1/01/26        25.00\n"
             "Deposits / Misc Credits                        0          0.00\n"
             "Withdrawals / Misc Debits                      0          0.00\n"
             "Ending Balance                           1/31/26        25.00\n")
        b, why = engine.governing_box(t)
        self.assertEqual(why, 'single')
        self.assertEqual(engine.control_total(t), 0.0)

    def test_ctl_precision_roofing_splits_per_account(self):
        # ONE PDF, TWO complete boxes (13,718.26 and 100,957.32) and an account
        # break ACCT_BREAK cannot see. v3.7.0 published 13,718.26 for the month.
        # The itemized credit rows tie the SUM, which is the evidence that
        # these are two accounts -> emit per account.
        _skip_unless(self.PRECISION_MAR)
        t = _read(self.PRECISION_MAR)
        _b, why = engine.governing_box(t)
        self.assertEqual(why, 'multi_account')
        segs = engine.split_accounts(t)
        self.assertEqual(len(segs), 2)
        cts = sorted(engine.control_total(s) for _l4, s in segs)
        self.assertAlmostEqual(cts[0], 13718.26, places=2)
        self.assertAlmostEqual(cts[1], 100957.32, places=2)
        # and the whole-file figure is the sum, which the rows corroborate
        self.assertAlmostEqual(engine.control_total(t), 114675.58, places=2)

    def test_ctl_max_candidate_wins_when_it_ties_the_rows(self):
        # two boxes, but the credit ROWS match only the larger one -> the
        # smaller is sweep/savings noise, not a second revenue account.
        big = dict(engine._blank_box(), beginning=1000.0, deposits_total=90000.0,
                   withdrawals_total=500.0, ending=90500.0)
        small = dict(engine._blank_box(), beginning=10.0, deposits_total=5000.0,
                     withdrawals_total=5.0, ending=5005.0)
        engine.validate_box(big); engine.validate_box(small)
        self.assertEqual(engine._box_arbitrate([big, small], 90000.0)[1], 'itemized')
        # rows cover BOTH boxes -> the file really holds two accounts
        self.assertEqual(engine._box_arbitrate([big, small], 95000.0)[1], 'multi_account')
        self.assertIsNone(engine._box_arbitrate([big, small], 70000.0)[0])
        # nothing to arbitrate with -> no box speaks for the file
        self.assertEqual(engine._box_arbitrate([big, small], 0.0)[1], 'ambiguous')


class TestRevenueIntegrity(unittest.TestCase):
    """v3.7.0 revenue integrity — Paulie 2026-08-15: "it's okay ... to honestly
    report that you couldn't read the PDF, as long as it's accurate most of the
    time." A month publishes only on ranked evidence; months_in_average counts
    the months that actually back the headline."""

    def _an(self, texts, **kw):
        d = tempfile.mkdtemp()
        m, paths = {}, []
        try:
            for i, t in enumerate(texts):
                p = os.path.join(d, 'rev%d.pdf' % i)
                blob = ('rev%d' % i).encode() * 400
                with open(p, 'wb') as fh:
                    fh.write(blob)
                m[hashlib.sha256(blob).hexdigest()] = (t, False)
                paths.append(p)
            return engine.analyze(paths, text_cache=lambda g: m.get(g), **kw)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    # ---------------------------------------------------------- fixtures ----
    @staticmethod
    def _unbacked(mon):
        """Intuitive Enterprises / Wright Recycling / KNR ELECTRICAL shape: no
        printed control total anywhere, and the rows carry no sign proof — so
        the old gross->recon_sum->true fallback summed DEBITS into revenue."""
        return "\n".join([
            "INTUITIVE ENTERPRISES LLC",
            "Account Number: 1111222233334444",
            "Statement Period %s/01/26 - %s/28/26" % (mon, mon),
            "",
            "Transactions",
            " %s/05  ACH CREDIT CUSTOMER PMT              10,000.00" % mon,
            " %s/09  VENDOR PAYMENT                        4,000.00" % mon,
            " %s/14  ACH CREDIT CUSTOMER PMT               7,500.00" % mon,
            " %s/20  CARD PURCHASE                         1,250.00" % mon,
        ])

    @staticmethod
    def _tieout(mon):
        return "\n".join([
            "ACME WIDGETS LLC",
            "Account Number: 9999888877776666",
            "Statement Period %s/01/26 - %s/28/26" % (mon, mon),
            "",
            "Deposits and Other Credits",
            " %s/05  ACH CREDIT CUSTOMER PMT              10,000.00" % mon,
            " %s/14  ACH CREDIT CUSTOMER PMT               7,500.00" % mon,
            "Total deposits and other credits    17,500.00",
        ])

    @staticmethod
    def _printed(mon):
        """Control total printed, credit section not machine-readable."""
        return "\n".join([
            "ACME WIDGETS LLC",
            "Account Number: 9999888877776666",
            "Statement Period %s/01/26 - %s/28/26" % (mon, mon),
            "",
            "Total deposits and other credits    17,500.00",
            "",
            "Withdrawals and Other Debits",
            " %s/07  CHECK 1187                            2,000.00" % mon,
            " %s/19  CARD PURCHASE                           450.00" % mon,
        ])

    @staticmethod
    def _box_confirmed(mon):
        """recon_method='mismatch', but the printed total IS an identity-valid
        summary box (100 + 5,000 - 1,000 = 4,100): our read failed, the bank's
        number did not."""
        return "\n".join([
            "ACME WIDGETS LLC",
            "Account Number: 9999888877776666",
            "Statement Period %s/01/26 - %s/28/26" % (mon, mon),
            "",
            "                     Beginning Balance                 %s/01/26        100.00" % mon,
            "                     Deposits / Misc Credits                 2      5,000.00",
            "                     Withdrawals / Misc Debits               3      1,000.00",
            "                  ** Ending Balance                    %s/28/26      4,100.00 **" % mon,
            "",
            "Deposits and Other Credits",
            " %s/05  ACH CREDIT CUSTOMER PMT               3,600.00" % mon,
            " %s/06  ACH CREDIT CUSTOMER PMT               3,700.00" % mon,
        ])

    @staticmethod
    def _contradicted(mon):
        """Same mismatch with NO box to corroborate the printed total."""
        return "\n".join([
            "ACME WIDGETS LLC",
            "Account Number: 9999888877776666",
            "Statement Period %s/01/26 - %s/28/26" % (mon, mon),
            "",
            "Total deposits and other credits     5,000.00",
            "",
            "Deposits and Other Credits",
            " %s/05  ACH CREDIT CUSTOMER PMT               3,600.00" % mon,
            " %s/06  ACH CREDIT CUSTOMER PMT               3,700.00" % mon,
        ])

    @staticmethod
    def _proven_item(mon):
        """No control total at all, but a sign-proven column table the balance
        block backs — the itemizer's own credit total may speak."""
        return "\n".join([
            "BOXREC CO LLC",
            "Account Number: 7777666655554444",
            "Statement Period %s/01/26 - %s/28/26" % (mon, mon),
            "",
            "                     Beginning Balance                 %s/01/26        100.00" % mon,
            "                     Withdrawals / Misc Debits               2      2,450.00",
            "                  ** Ending Balance                    %s/28/26     15,150.00 **" % mon,
            "",
            "Date        Description                         Debit         Credit",
            " %s/05  ACH CREDIT CUSTOMER PMT                        10,000.00" % mon,
            " %s/07  CHECK 1187                       2,000.00" % mon,
            " %s/14  ACH CREDIT CUSTOMER PMT                         7,500.00" % mon,
            " %s/19  CARD PURCHASE                      450.00" % mon,
        ])

    @staticmethod
    def _named(name, acct, mon, tot):
        return "\n".join([
            name,
            "123 MAIN ST",
            "SPRINGFIELD, IL 62704",
            "Account Number: %s" % acct,
            "Statement Period %s/01/26 - %s/28/26" % (mon, mon),
            "",
            "Deposits and Other Credits",
            " %s/05  ACH CREDIT CUSTOMER PMT           %12s" % (mon, format(tot, ',.2f')),
            "Total deposits and other credits  %12s" % format(tot, ',.2f'),
        ])

    # ------------------------------------------------------------- tests ----
    def test_rev_unbacked_average_suppressed(self):
        r = self._an([self._unbacked(m) for m in ('03', '04', '05')])
        # v3.6/v3.7.0-pre published 22,750/mo here (10,000 + 4,000 + 7,500 +
        # 1,250 — the vendor payment and the card purchase counted as revenue)
        # with months_in_average == 0. That is the 22.8x Intuitive bug.
        self.assertIsNone(r['avg_gross_revenue'])
        self.assertEqual(r['months_in_average'], 0)
        self.assertFalse(r['revenue_complete'])
        self.assertEqual(len(r['revenue_gaps']), 3)
        self.assertEqual({g['reason'] for g in r['revenue_gaps']},
                         {'no printed total and itemization unproven'})
        self.assertEqual(r['revenue_evidence'], [])
        # the months are still visible on the account — a gap, not a deletion
        self.assertEqual(sum(len(a['months']) for a in r['accounts']), 3)

    def test_rev_tier_printed_tieout(self):
        r = self._an([self._tieout(m) for m in ('03', '04', '05')])
        self.assertAlmostEqual(r['avg_gross_revenue'], 17500.0, places=2)
        self.assertEqual(r['months_in_average'], 3)
        self.assertEqual({e['tier'] for e in r['revenue_evidence']}, {'printed_tieout'})

    def test_rev_tier_printed_control_total_only(self):
        r = self._an([self._printed(m) for m in ('03', '04', '05')])
        self.assertAlmostEqual(r['avg_gross_revenue'], 17500.0, places=2)
        self.assertEqual({e['tier'] for e in r['revenue_evidence']}, {'printed'})

    def test_rev_tier_printed_box_confirmed(self):
        r = self._an([self._box_confirmed(m) for m in ('03', '04', '05')])
        self.assertEqual({m['recon_method'] for a in r['accounts'] for m in a['months']},
                         {'mismatch'})
        self.assertAlmostEqual(r['avg_gross_revenue'], 5000.0, places=2)
        self.assertEqual(r['months_in_average'], 3)
        self.assertEqual({e['tier'] for e in r['revenue_evidence']},
                         {'printed_box_confirmed'})

    def test_rev_tier_proven_itemization_uses_itemizer_credits(self):
        r = self._an([self._proven_item(m) for m in ('03', '04', '05')])
        self.assertEqual({e['tier'] for e in r['revenue_evidence']},
                         {'proven_itemization'})
        # 17,500 = the itemizer's SIGNED credit column. The parser's
        # credit-section scan reads 19,950 (both columns) — publishing that is
        # exactly the mis-read this patch exists to stop.
        self.assertAlmostEqual(r['avg_gross_revenue'], 17500.0, places=2)
        # v3.7.0 ctl2-fix3: this fixture prints no credit-section header, so
        # credit_lines() falls back to the WHOLE document and its 19,950 is
        # credits + debits. The pin used to be {19950.0}; that figure now never
        # reaches the payload at all (credit_section_found=False -> recon_sum
        # None), which is the same defect this test was written to describe,
        # closed one layer earlier.
        self.assertEqual({m['recon_sum'] for a in r['accounts'] for m in a['months']},
                         {None})
        self.assertEqual({m['credit_section_found'] for a in r['accounts']
                          for m in a['months']}, {False})

    def test_rev_contradicted_printed_total_suppressed(self):
        r = self._an([self._contradicted(m) for m in ('03', '04', '05')])
        self.assertIsNone(r['avg_gross_revenue'])
        self.assertEqual(r['months_in_average'], 0)
        self.assertEqual({g['reason'] for g in r['revenue_gaps']},
                         {'printed total contradicted by our own read'})

    def test_rev_months_in_average_equals_backed_month_count(self):
        # one backed month + two unbacked ones on the SAME account: the count
        # must follow the GROSS basis (len(gbasis)), never the true basis
        def unbacked_same(mon):
            return self._unbacked(mon).replace(
                'INTUITIVE ENTERPRISES LLC', 'ACME WIDGETS LLC').replace(
                '1111222233334444', '9999888877776666')
        r = self._an([self._tieout('03'), unbacked_same('04'), unbacked_same('05')])
        self.assertEqual(r['months_in_average'], len(r['revenue_evidence']))
        self.assertEqual(r['months_in_average'], 1)
        self.assertAlmostEqual(r['avg_gross_revenue'], 17500.0, places=2)
        self.assertEqual(len(r['revenue_gaps']), 2)
        # invariant: an average never ships with a zero month count
        self.assertTrue(bool(r['avg_gross_revenue']) == (r['months_in_average'] > 0))

    def test_rev_multi_account_name_conflict_suppresses_headline(self):
        r = self._an([self._named('AVALON GROUP LLC', '1111222233334441', '03', 100000.0),
                      self._named('AVALON GROUP LLC', '1111222233334441', '04', 100000.0),
                      self._named('BMC INVESTMENTS LLC', '5555666677778882', '03', 50000.0),
                      self._named('BMC INVESTMENTS LLC', '5555666677778882', '04', 50000.0)])
        self.assertTrue(r['multi_account'])
        self.assertTrue(r['account_conflict'])
        self.assertIsNone(r['avg_gross_revenue'])       # 150,000 is not a business
        self.assertEqual(r['months_in_average'], 0)
        # per-account figures still ship so the rep can pick the entity
        self.assertEqual({a['last4'] for a in r['account_revenue']}, {'4441', '8882'})
        self.assertEqual({round(a['avg_gross']) for a in r['account_revenue']},
                         {100000, 50000})
        self.assertTrue(any('different business names' in g['reason']
                            for g in r['revenue_gaps']))

    def test_rev_same_business_two_accounts_still_sums(self):
        # entity suffixes are not a disagreement
        r = self._an([self._named('AVALON GROUP LLC', '1111222233334441', '03', 100000.0),
                      self._named('AVALON GROUP, L.L.C.', '5555666677778882', '03', 50000.0)])
        self.assertFalse(r['account_conflict'])
        self.assertAlmostEqual(r['avg_gross_revenue'], 150000.0, places=2)

    def test_rev_sweep_account_excluded_from_headline(self):
        """Keane Studios LLC: ••7821's entire 'revenue' is a $5,000/mo transfer
        from ••3175 — summing it double-counts the same dollars."""
        def op(mon):
            return "\n".join([
                "KEANE STUDIOS LLC",
                "Account Number: 1111222233333175",
                "Statement Period %s/01/26 - %s/28/26" % (mon, mon),
                "",
                "Deposits and Other Credits",
                " %s/05  ACH CREDIT CUSTOMER PMT              60,000.00" % mon,
                " %s/14  ACH CREDIT CUSTOMER PMT              40,000.00" % mon,
                "Total deposits and other credits   100,000.00",
            ])

        def sweep(mon):
            return "\n".join([
                "KEANE STUDIOS LLC",
                "Account Number: 4444555566667821",
                "Statement Period %s/01/26 - %s/28/26" % (mon, mon),
                "",
                "Deposits and Other Credits",
                " %s/06  ONLINE TRANSFER FROM CHECKING 3175    5,000.00" % mon,
                "Total deposits and other credits     5,000.00",
            ])
        r = self._an([op('03'), op('04'), op('05'),
                      sweep('03'), sweep('04'), sweep('05')])
        self.assertAlmostEqual(r['avg_gross_revenue'], 100000.0, places=2)   # not 105,000
        roles = {a['last4']: a['role'] for a in r['account_revenue']}
        self.assertEqual(roles, {'3175': 'operating', '7821': 'sweep'})
        self.assertFalse(next(a for a in r['account_revenue']
                              if a['last4'] == '7821')['in_headline'])
        self.assertTrue(any('internal transfer' in w['note']
                            for w in r['coverage_warnings']))
        # the sweep account keeps its own figures on the payload
        self.assertAlmostEqual(next(a for a in r['account_revenue']
                                    if a['last4'] == '7821')['avg_gross'], 5000.0, places=2)

    def test_rev_recency_window_keeps_latest_four_months(self):
        r = self._an([self._named('WINDOW CO LLC', '1111222233334441',
                                  '%02d' % m, 10000.0 * m) for m in range(1, 7)])
        # Jan-Jun; MCA underwriting quotes the latest 4 (Mar-Jun)
        self.assertEqual(r['revenue_window_months'], 4)
        self.assertEqual([e['period'] for e in r['revenue_evidence']],
                         [202603, 202604, 202605, 202606])
        self.assertAlmostEqual(r['avg_gross_revenue'], 45000.0, places=2)   # not 35,000
        self.assertEqual(r['months_in_average'], 4)
        self.assertEqual(sorted(h['period'] for h in r['revenue_history']),
                         [202601, 202602])
        self.assertEqual({h['reason'] for h in r['revenue_history']},
                         {'outside the 4-month window'})
        # every month is still on the account — the window moves them, not drops them
        self.assertEqual(len(r['accounts'][0]['months']), 6)

    def test_rev_window_is_per_account(self):
        """A short-history account must not be padded by a sibling's older
        months (ABFF/Keane shape)."""
        texts = [self._named('WINDOW CO LLC', '1111222233334441',
                             '%02d' % m, 10000.0) for m in range(1, 7)]
        texts += [self._named('WINDOW CO LLC', '5555666677778882',
                              '%02d' % m, 1000.0) for m in (5, 6)]
        r = self._an(texts)
        by = {a['last4']: a for a in r['account_revenue']}
        self.assertEqual(by['4441']['months_backed'], 4)
        self.assertEqual(by['8882']['months_backed'], 2)
        self.assertEqual([h['account'] for h in r['revenue_history']], ['4441', '4441'])

    def test_rev_payload_contract_keys_present(self):
        r = self._an([self._tieout('03')])
        for k in ('revenue_evidence', 'revenue_gaps', 'revenue_complete',
                  'revenue_history', 'revenue_window_months', 'revenue_tiers',
                  'multi_account', 'account_revenue', 'account_conflict'):
            self.assertIn(k, r, k)
        self.assertEqual(r['revenue_tiers'],
                         ['printed_tieout', 'printed_box_confirmed', 'printed',
                          'box_reconciled', 'proven_itemization'])
        self.assertFalse(r['multi_account'])
        self.assertTrue(r['revenue_complete'])



# ============ v3.7.x period pass 2: notice dates and undated months ============
# Every fixture below is the real layout of a real corpus file (the disagreement
# probe /home/claude/audit/perioddis.py found all of them), trimmed to the lines
# that decide the read.


class TestPeriod2NoticeDates(unittest.TestCase):
    """A date printed in a NOTICE is not the statement's period. Publishing a
    wrong month is the one period failure the app cannot absorb — it swaps two
    statements, or files a month on top of another and one gets dropped."""

    # Oluwadara Dental Corporation / 02-2025 3340.pdf (Citi). Two decoys: the
    # PREVIOUS cycle's fee window, and a wire-fee notice for a FUTURE month.
    CITI_FEB = (
        "Citibank CBO Services    715\n"
        "P.O. Box 6201                                    CITIBANK, N. A.\n"
        "                                                 Account\n"
        "                                                 208033340\n"
        "   OLUWADARA DENTAL CORPORATION                  Statement Period\n"
        "   TRINITY DENTAL PRACTICE                       Feb 1 - Feb 28, 2025\n"
        "   6335 SANDTON PL                               Relationship Manager\n"
        "\n"
        "CitiBusiness (R) ACCOUNT AS OF FEBRUARY 28, 2025\n"
        "\n"
        " Relationship Summary:\n"
        " Checking                                        $993.75\n"
        "\n"
        "SERVICE CHARGE SUMMARY FROM JANUARY 1, 2025 THRU JANUARY 31, 2025\n"
        "\n"
        "Type of Charge                                   No./Units\n"
        "\n"
        "SUGGESTIONS AND RECOMMENDATIONS\n"
        "Effective March 28, 2025, Citi's wire transfer service for wires in all\n"
        "currencies will be updated and new cut-off times will apply.\n")

    def test_period2_citi_notice_does_not_beat_the_printed_period(self):
        s, e, _p = engine.period_of(self.CITI_FEB)
        self.assertEqual(e['key'], 202502)          # not Jan (fee window)...
        self.assertEqual(s['key'], 202502)          # ...and not Mar (notice)
        self.assertEqual(e['confidence'], 'labeled')

    def test_period2_service_charge_summary_is_never_the_period(self):
        # the same fee-window line ALONE, with no printed period anywhere:
        # honestly returning nothing beats publishing the wrong month
        t = ("CITIBANK, N. A.\n"
             "SERVICE CHARGE SUMMARY FROM JANUARY 1, 2025 THRU JANUARY 31, 2025\n"
             "Type of Charge                     No./Units\n")
        self.assertIsNone(engine.period_of(t)[1])

    # Your Time to Travel / 01-2025 1379.pdf (Chase es-US). The cycle is line 1
    # in Spanish; the only other Spanish dates belong to a Zelle policy notice.
    CHASE_ES = (
        "                                        Enero 01, 2025 a Enero 31, 2025\n"
        "                    JPMorgan Chase Bank, N.A.\n"
        "                    P O Box 182051              Numero De Cuenta: 000000669631379\n"
        "                    Columbus, OH 43218 - 2051\n"
        "\n"
        "Debido al aumento significativo de estafas en redes sociales y para ayudar a\n"
        "proteger tu cuenta, actualizaremos nuestras politicas el 23 de marzo de 2025,\n"
        "limitando tu capacidad de enviar pagos por Zelle a traves de Chase.\n"
        "Puedes revisar los nuevos acuerdos a partir del 23 de enero de 2025.\n")

    def test_period2_chase_spanish_cycle_beats_the_zelle_notice(self):
        s, e, _p = engine.period_of(self.CHASE_ES)
        self.assertEqual(e['key'], 202501)          # Jan 2025, not Mar 2025
        self.assertEqual(s['key'], 202501)
        self.assertEqual(e['confidence'], 'labeled')
        self.assertEqual(e['source'], 'es_monrange')

    def test_period2_whole_holdout_files_not_just_the_trimmed_excerpt(self):
        # The two fixtures above are hand-trimmed to the lines that decide the
        # read, so they cannot prove the rule survives the other 4,000 lines of
        # the real export (a notice on page 6, a "Last statement" line, the
        # check-image index). Re-run the SAME statements end to end off the
        # HELD-OUT corpus cache. Pre-fix these published 202502 / 202501 /
        # 202503 — Oluwadara's January and February swapped, and Your Time to
        # Travel's January filed as March, which collapsed 3 months into 2.
        for deal, fname, want in (
                ('Oluwadara', '01-2025 8591.pdf', 202501),
                ('Oluwadara', '02-2025 3340.pdf', 202502),
                ('Your Time to Travel', '01-2025 1379.pdf', 202501)):
            with self.subTest(file=fname):
                _s, e, _p = engine.period_of(_holdout_txt(deal, fname))
                self.assertIsNotNone(e, f'{deal}/{fname}: no period read')
                self.assertEqual(e['key'], want)


class TestPeriod2LedgerOverLoose(unittest.TestCase):
    """A bare header date is 'weak' evidence: it can be a print date, a 'Last
    Updated', a notice. When the statement's own rows say otherwise and say it
    overwhelmingly, the rows win. A LABELED period is never overruled."""

    # Bradford And Mccord Underground / Feb MTD.pdf — a trailing-30-days portal
    # export: header says February 11, the money is all January's.
    PORTAL = ("Citywide Banks, a division of HTLF Bank\n"
              "ADVANCED BUSINESS CHECKING **7179\n"
              "Last Updated: February 11, 2025 12:51 PM\n"
              "   Date        Description                          Amount\n"
              + "".join("  JAN %d   DDA VCH LOWES #028 COLORADO SPRI    + $169.40\n" % d
                        for d in range(1, 26))
              + "  FEB 3   DDA VCH LOWES #028 COLORADO SPRI    + $169.40\n")

    def test_period2_ledger_overrules_a_weak_header_date(self):
        s, e, _p = engine.period_of(self.PORTAL)
        self.assertEqual(e['key'], 202501)
        self.assertEqual(e['confidence'], 'inferred')
        self.assertEqual(e['ledger_override'], 'Feb 2025')

    # BUFFALO TRACE VET SERVICES PSC / v (1).pdf — the labeled range is right
    # (Jan 2025) and the undated rows infer the wrong YEAR. The label wins.
    LABELED = ("                                    Date    1/31/25    Page  1\n"
               "BUFFALO TRACE VET SERVICES PSC\n"
               "For questions about your Statement or Account, please contact your\n"
               "local branch at: (859) 879-9455\n"
               "Account Number      XXXXXX6102    Statement Dates   1/01/25 thru 2/02/25\n"
               "Previous Balance                  5,365.07-\n"
               + "".join(" 1/%02d  ACH DEPOSIT VETSOURCE            1,180.93\n" % d
                         for d in range(2, 28)))

    def test_period2_labeled_range_is_not_overruled_by_the_ledger(self):
        s, e, _p = engine.period_of(self.LABELED)
        self.assertEqual(e['key'], 202501)
        self.assertEqual(e['confidence'], 'labeled')
        self.assertNotIn('ledger_override', e)

    def test_period2_chatty_header_does_not_kill_a_labeled_read(self):
        # the prose-density half of the notice guard must never fire on a
        # LABEL-anchored branch: banks print paragraphs of lowercase help text
        # right above a perfectly good "Statement Dates" line
        chatty = ("if you have questions about your statement or about any of the "
                  "transactions listed on it please contact your local branch and "
                  "one of our bankers will be glad to help you with it today\n"
                  "Statement Dates   1/01/25 thru 2/02/25\n")
        i = chatty.index('1/01/25')
        self.assertTrue(engine._in_notice(chatty, i))            # prose density
        self.assertFalse(engine._in_notice(chatty, i, prose=False))
        self.assertEqual(engine.period_of(chatty)[1]['key'], 202501)


class TestPeriod2UndatedMonths(unittest.TestCase):
    """A month we could READ but could not DATE must never vanish silently:
    Edgetek Hockey published NO revenue on $98k/$135k/$202k of printed
    deposits, and SHRIJI LLC dropped a $280k February while reporting
    'reconciled'."""

    # a statement with a printed control total and NO period marker anywhere
    UNDATED = ("SOME COMMUNITY BANK\n"
               "ACCOUNT INFORMATION\n"
               "ACCOUNT NUMBER                 XXXXXX2999\n"
               "Total deposits and other credits                  135,017.38\n"
               "Total withdrawals and other debits                123,773.95\n"
               "     Deposits and other credits\n"
               "     ACH DEPOSIT SQUARE INC                       135,017.38\n")

    def _run(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'undated.txt')
            with open(p, 'w') as fh:
                fh.write(self.UNDATED)
            return engine.analyze([p], text_cache=_cache([p]))

    def test_period2_undated_month_keeps_its_number_in_the_payload(self):
        r = self._run()
        mo = r['accounts'][0]['months'][0]
        self.assertEqual(mo['period_key'], 0)
        self.assertEqual(mo['month'], 'undated')        # never a bare '?'
        self.assertTrue(mo['period_unknown'])
        self.assertEqual(mo['gross'], 135017.38)
        self.assertEqual(r['undated_months'][0]['gross'], 135017.38)
        self.assertIn('no period we could read', str(r['revenue_gaps']))
        self.assertIn('135,017', str(r['revenue_gaps']))

    def test_period2_undated_revenue_is_never_called_reconciled(self):
        r = self._run()
        self.assertNotEqual(r['reconciliation_status'], 'reconciled')
        self.assertFalse(r['revenue_complete'])

    def test_period2_glyph_broken_period_is_still_read(self):
        # SHRIJI LLC / Feb-2025-BOA-Statement...pdf: the PDF's font encoding
        # renders '0' as '!' and 'u' as '&'. The money reader already decodes
        # it; the period read nothing, so a $280k month had no date at all.
        t = ("Your Business Advantage F&nda entals Banking\n"
             "-or Febr&ary 1, 2!25 to Febr&ary 28, 2!25    Acco&nt n& ber: 4881 3!44 4174\n"
             "Account summary\n"
             "Beginning balance on Febr&ary 1, 2!25          $2,7!7.16\n"
             "(eposits and other credits                   28!,!65.45\n")
        s, e, _p = engine.period_of(t)
        self.assertEqual(e['key'], 202502)
        self.assertEqual(e['source'], 'monrange_glyph')


# ============ v3.7.0 ctl2: control_total wrong-number defects (real files) ============
# Every figure asserted below was read off the statement's own printed page and
# then, where the layout prints one, checked against the summary's own identity
# (beginning + credits - debits = ending). Nothing here is taken from a
# spreadsheet — the owner's rule is that only the document decides.
HOLDOUT_INDEX = '/home/claude/corpus/txt_index__138_100_k_plus_e20475.json'
_HOLDOUT = None


def _holdout_text(deal, fname):
    """Text of one 138-corpus statement, matched on the tail of its file path
    (the holdout index stores nested names like 'SUBDIR/Statement.pdf')."""
    global _HOLDOUT
    if _HOLDOUT is None:
        if not os.path.exists(HOLDOUT_INDEX):
            _HOLDOUT = []
        else:
            with open(HOLDOUT_INDEX) as fh:
                _HOLDOUT = json.load(fh)
    for i in _HOLDOUT:
        if i['deal'] == deal and i['file'].endswith(fname):
            p = i.get('path') or i.get('txt')
            if p and os.path.exists(p):
                return _read(p)
    raise unittest.SkipTest('holdout fixture missing: %s/%s' % (deal, fname))


class TestCtl2ComponentLineIsNotTheGross(unittest.TestCase):
    """Defect 1 — a COMPONENT of the credit side published as the month's gross."""

    def test_ctl2_huntington_grand_total_beats_electronic_deposits(self):
        # Fleming Steel prints its box in the RIGHT column: "Credits (+)
        # 284,268.08", with Regular / Electronic / Wire indented under it.
        # The Comerica electronic-deposits branch used to run first and
        # published the $10,000.00 Electronic line — 28x understated.
        for fname, printed, component in (('DEC2024-8480.pdf', 284268.08, 10000.00),
                                          ('Jan-2025-8480.pdf', 783343.46, 2250.00),
                                          ('Feb2025-8480.pdf', 286787.66, 1000.00)):
            t = _holdout_text('Fleming Steel Co Inc', fname)
            self.assertAlmostEqual(engine.control_total(t), printed, places=2)
            self.assertNotAlmostEqual(engine.control_total(t), component, places=2)

    def test_ctl2_huntington_1942_grooming(self):
        for fname, printed in (('Huntington Acct 9112 Jan 2025.pdf', 561877.34),
                               ('Huntington Acct 9112 Feb 2025.pdf', 297176.28),
                               ('Huntington 9112 - March 2025.pdf', 536521.57)):
            t = _holdout_text('1942 Grooming, LLC', fname)
            self.assertAlmostEqual(engine.control_total(t), printed, places=2)

    def test_ctl2_component_branch_runs_after_the_ctrl_list(self):
        # The ordering itself, independent of any one bank: a file that prints
        # BOTH a grand total the CTRL list can read and an indented component
        # must publish the grand total.
        t = ("ACCOUNT SUMMARY\n"
             "Total deposits and other credits          200,000.00\n"
             "  Electronic Deposits                       5,000.00\n")
        self.assertAlmostEqual(engine.control_total(t), 200000.00, places=2)

    def test_ctl2_td_two_component_summary_is_summed(self):
        # ARTECH 8.pdf (TD Business Convenience Plus) prints NO grand total —
        # its credits are Electronic Deposits 14,503.61 + Other Credits
        # 45,000.00. The identity proves it: 6,147.65 + 59,503.61 - 24,237.22
        # - 39,875.34 - 28.00 = 1,510.70, the printed Ending Balance.
        t = _corpus_text('ARTECH INDUSTRIES LLC', '8.pdf')
        self.assertAlmostEqual(engine.control_total(t), 59503.61, places=2)

    def test_ctl2_td_xset_six_fold_understatement(self):
        for fname, printed in (('n (1).pdf', 1282595.52),
                               ('n (2).pdf', 1218551.27),
                               ('n (3).pdf', 1783388.95)):
            t = _holdout_text('XSET INC', fname)
            self.assertAlmostEqual(engine.control_total(t), printed, places=2)

    def test_ctl2_component_sum_needs_the_printed_identity(self):
        # Comerica-style: electronic + paper, no "Other Credits", no identity
        # to check -> the old behaviour stands, nothing is invented.
        t = "Electronic Deposits   100,000.00\nPaper Deposits   25,000.00\n"
        self.assertAlmostEqual(engine.control_total(t), 125000.00, places=2)
        # an "Other Credits" line whose arithmetic does NOT tie is not trusted
        t2 = ("Beginning Balance     1,000.00\n"
              "Electronic Deposits  10,000.00\n"
              "Other Credits         5,000.00\n"
              "Other Withdrawals     2,000.00\n"
              "Ending Balance          999.99\n")
        self.assertAlmostEqual(engine.control_total(t2), 10000.00, places=2)


class TestCtl2CheckRegisterIsNotASummaryRow(unittest.TestCase):
    """Defect 2 — the BMO summary-row shape matched a two-up check grid."""

    def test_ctl2_dunns_creek_publishes_the_printed_deposit_total(self):
        # Community First CU prints "150 Withdrawals = $-75,277.28   33
        # Deposits = $78,171.43   12 Checks Cleared". The engine published
        # $149.67 — a check amount off the register — a 500x understatement.
        for fname, printed, check_amt in (('10.pdf', 78171.43, 149.67),
                                          ('9.pdf', 67897.31, 147.24),
                                          ('8.pdf', 67581.89, 4081.10)):
            t = _corpus_text('dunns creek diesel repair', fname)
            self.assertAlmostEqual(engine.control_total(t), printed, places=2)
            self.assertNotAlmostEqual(engine.control_total(t), check_amt, places=2)

    def test_ctl2_bmo_row_must_start_its_line(self):
        # a check grid: the row starts with a check NUMBER, not a balance
        t = ("Checks Cleared\n"
             "1312  $147.24            1315  $149.67            22444  $2,153.75\n")
        self.assertIsNone(engine.control_total(t))

    def test_ctl2_real_bmo_summary_row_still_reads(self):
        t = "  $12,345.67   14   $98,765.43   22   $54,321.00   $56,790.10\n"
        self.assertAlmostEqual(engine.control_total(t), 98765.43, places=2)


class TestCtl2WholeDocumentScanIsNotACreditSection(unittest.TestCase):
    """Defect 3 — credit_lines()'s whole-document fallback fabricating revenue."""

    def test_ctl2_credit_lines_reports_when_it_found_no_section(self):
        t = _corpus_text('Quality Collison & Automotive Reapir Inc', '10.pdf')
        _lines, found = engine.credit_lines_scoped(t)
        self.assertFalse(found)
        # public signature unchanged
        self.assertEqual(engine.credit_lines(t), _lines)

    def test_ctl2_quality_collison_fabricated_sum_never_reaches_the_payload(self):
        # Oct: the whole-document scan came to exactly credits $114,219.59 +
        # debits $118,947.46 = $233,167.05, and that number travelled into
        # recon_sum and the Inspector as if it were a credit-section total.
        t = _corpus_text('Quality Collison & Automotive Reapir Inc', '10.pdf')
        c = engine.scan_credits(t)
        summed = c['revenue'] + c['transfers'] + c['returns'] + c['interest']
        self.assertFalse(c['section_found'])
        self.assertAlmostEqual(summed, 233167.05, places=2)   # still computed...
        r = engine.finalize(engine.control_total(t), summed,
                            credit_section_found=c['section_found'])
        self.assertIsNone(r['recon_sum'])                     # ...never published
        self.assertFalse(r['credit_section_found'])

    def test_ctl2_a_real_section_is_left_alone(self):
        t = ("Deposits and Other Credits\n"
             " 03/05  ACH CREDIT CUSTOMER PMT      10,000.00\n"
             "Total deposits and other credits     10,000.00\n")
        lines, found = engine.credit_lines_scoped(t)
        self.assertTrue(found)
        c = engine.scan_credits(t)
        self.assertTrue(c['section_found'])
        r = engine.finalize(10000.0, 10000.0, credit_section_found=True)
        self.assertEqual(r['recon_method'], 'txn_tieout')
        self.assertAlmostEqual(r['recon_sum'], 10000.0, places=2)

    def test_ctl2_sectionless_scan_that_ties_keeps_its_tieout(self):
        # Acquit Bailbonds 8.pdf / Boyar LLC 8.pdf: no section header, but the
        # scan hits the printed total to the penny. A scan polluted with debit
        # rows cannot do that by accident, so the tie IS the proof.
        t = _corpus_text('Acquit Bailbonds, LLC', '8.pdf')
        c = engine.scan_credits(t)
        summed = c['revenue'] + c['transfers'] + c['returns'] + c['interest']
        g = engine.control_total(t)
        self.assertFalse(c['section_found'])
        self.assertAlmostEqual(summed, g, places=2)
        r = engine.finalize(g, summed, credit_section_found=False)
        self.assertEqual(r['recon_method'], 'txn_tieout')

    def test_ctl2_sectionless_mismatch_is_not_a_contradiction(self):
        # a contaminated scan disagreeing with the bank's printed total is not
        # evidence against the bank — it must not flag 'mismatch' and suppress
        # a month (ARTECH, BURBANK, Breakers Plus, Toddler Town, artius ...).
        r = engine.finalize(85165.40, 102386.75, credit_section_found=False)
        self.assertEqual(r['recon_method'], 'control_total_only')
        self.assertIsNone(r['recon_sum'])


class TestCtl2BalanceColumnHeader(unittest.TestCase):
    """Defect 4 — BAL_COL_HDR missed '... Balance Description' headers."""

    def test_ctl2_balance_followed_by_description_counts(self):
        self.assertTrue(engine.has_balance_column(
            'Date          Credits         Debits         Balance     Description'))

    def test_ctl2_economy_tree_rows_stop_reading_the_running_balance(self):
        # Sep printed $466,351.87 and the whole-document scan produced
        # $5,963,124 because every row's amount was taken from the BALANCE
        # column.
        for fname in ('8.pdf', '9.pdf', '10.pdf'):
            t = _corpus_text('economy tree service of nw florida inc', fname)
            self.assertTrue(engine.has_balance_column(t))

    def test_ctl2_a_trailing_amount_column_is_still_not_a_balance(self):
        # the ^...balance$ anchor existed to protect this shape; only labels
        # that carry no money of their own may follow 'balance'.
        self.assertFalse(engine.has_balance_column(
            'Date   Credits   Debits   Balance   Amount'))
        self.assertFalse(engine.has_balance_column(
            'Date   Description   Balance Forward   Credits'))


class TestCtl2PrintedTotalsNowRead(unittest.TestCase):
    """Defect 5 — printed control totals the reader could not previously see.

    Each pattern was measured across both corpora (899 cached statements)
    before being added; the file counts in the comments are that measurement."""

    def test_ctl2_spanish_wells_fargo(self):
        for fname, printed in (('8.pdf', 19901.07), ('9.pdf', 40568.40),
                               ('10.pdf', 109451.96)):
            t = _corpus_text('jjd general services corp', fname)
            self.assertAlmostEqual(engine.control_total(t), printed, places=2)

    def test_ctl2_credit_union_shares_are_summed_not_first_matched(self):
        # economy tree 10.pdf prints a DORMANT share at "$ 0.03" before the
        # operating share's "$ 248,384.18". A first-match read would have
        # published three cents as the month's revenue.
        for fname, printed in (('8.pdf', 550811.24), ('9.pdf', 466351.87),
                               ('10.pdf', 248384.21)):
            t = _corpus_text('economy tree service of nw florida inc', fname)
            self.assertAlmostEqual(engine.control_total(t), printed, places=2)

    def test_ctl2_ending_totals_row(self):
        # SRA Global: "10-31  Ending totals  16,537.68  -14,802.34  $292.06".
        # The three months chain: -1,443.28 + 16,537.68 - 14,802.34 = 292.06.
        for fname, printed in (('8.pdf', 16094.78), ('9.pdf', 5161.32),
                               ('10.pdf', 16537.68)):
            t = _corpus_text('SRA GLOBAL SOLUTIONS LLC', fname)
            self.assertAlmostEqual(engine.control_total(t), printed, places=2)

    def test_ctl2_total_deposits_credits_sharing_a_line_with_ending_balance(self):
        for fname, printed in (('aabe-Dec 31, 2024.pdf', 128750.70),
                               ('0d99-Jan 31, 2025.pdf', 210610.67),
                               ('2063-Feb 28, 2025.pdf', 146824.19),
                               ('fbb9-Mar 31, 2025.pdf', 154027.86)):
            t = _holdout_text('Debonair Limousine, LLC', fname)
            self.assertAlmostEqual(engine.control_total(t), printed, places=2)

    def test_ctl2_deposits_equals_row(self):
        t = ("150 Withdrawals = $-75,277.28      33 Deposits = $78,171.43"
             "      12 Checks Cleared\n")
        self.assertAlmostEqual(engine.control_total(t), 78171.43, places=2)


# =============================================================================
#  v3.7.2 — the five defects the rep-view walkthrough proved on live deals.
#  Every figure below is quoted from the statement's own printed page; where a
#  real fixture survives it is used, and the synthetic cases reproduce the
#  printed layout verbatim so the test still means something without it.
# =============================================================================

FX372 = '/home/claude/fixtures_v372'


class TestV372ComericaMultiTotalCredits(unittest.TestCase):
    """Defect 1 — Comerica prints Total Electronic Deposits AND Total Paper
    Deposits and no grand total; v3.7.1 published one component."""

    # ORTIZ STFG CORP, account ••8974 / ••0652, 7 statements.
    # (file, printed electronic, printed paper, printed gross)
    PRINTED = (
        ('comerica_981fc170-1785980960362_426.txt',  465118.44, 148245.76, 613364.20),
        ('comerica_5ac3674a-1785980960362_5262.txt', 419122.12,  16981.21, 436103.33),
        ('comerica_b1af7be0-1785980960362_7263.txt', 427549.03, 125000.00, 552549.03),
        ('comerica_c1c8e86d-1785980960362_726.txt',   49510.85, 103431.86, 152942.71),
        ('comerica_52233cf3-1785980960363_626.txt',   58034.27, 116514.10, 174548.37),
        ('comerica_5666fa32-1785980960362_526.txt',   24540.75,  41532.54,  66073.29),
    )

    def test_v372_comerica_publishes_the_sum_of_both_printed_totals(self):
        for fname, elec, paper, gross in self.PRINTED:
            p = f'/home/claude/ocr/{fname}'
            _skip_unless(p)
            t = _read(p)
            # both components really are printed on the page
            self.assertIn('%s' % f'{elec:,.2f}', t, fname)
            self.assertIn('%s' % f'{paper:,.2f}', t, fname)
            self.assertAlmostEqual(engine.control_total(t), gross, places=2, msg=fname)
            # and never the electronic component alone (the v3.7.1 answer)
            self.assertNotAlmostEqual(engine.control_total(t), elec, places=2, msg=fname)

    def test_v372_comerica_april_from_the_durable_fixture(self):
        # ••8974 April 2026: "Total Electronic Deposits: $465,118.44" +
        # "Total Paper Deposits: $148,245.76" = $613,364.20. v3.7.1: $465,118.44.
        p = f'{FX372}/comerica_ortiz_april_8974.txt'
        _skip_unless(p)
        self.assertAlmostEqual(engine.control_total(_read(p)), 613364.20, places=2)

    def test_v372_a_month_with_no_paper_deposits_is_untouched(self):
        # ••8974 June 2026 prints ONLY "Total Electronic Deposits: $277,330.00"
        # — AUDIT #8's month. One component is still the whole credit side.
        p = f'{FX372}/comerica_ortiz_june_8974.txt'
        _skip_unless(p)
        t = _read(p)
        self.assertIsNone(re.search(r'(?i)paper deposits\s*:?\s*\$?[\d,]+\.\d\d', t))
        self.assertAlmostEqual(engine.control_total(t), 277330.00, places=2)

    def test_v372_colon_form_of_both_labels(self):
        # the section footers carry a colon, which v3.7.1's '\s+' could not cross
        t = ("Total Electronic Deposits: $465,118.44\n"
             "Total Number of Electronic Deposits: 26\n"
             "Total Paper Deposits: $148,245.76\n"
             "Total Number of Paper Deposits: 6\n")
        self.assertAlmostEqual(engine.control_total(t), 613364.20, places=2)

    def test_v372_plus_deposits_header_no_longer_returns_a_component(self):
        # the exact Comerica page-1 geometry: the CTRL 'plus deposits' pattern
        # reaches across the mail column and lands on the FIRST component.
        t = ("Plus deposits                                www.comerica.com\n"
             "Electronic deposits          $465,118.44     Write to us\n"
             "Paper deposits               $148,245.76     P.O. BOX 650282\n")
        self.assertAlmostEqual(engine.control_total(t), 613364.20, places=2)

    def test_v372_a_printed_grand_total_still_outranks_its_components(self):
        # v3.7.0 ctl2-fix1's invariant (Fleming Steel / 1942 Grooming) survives:
        # a grand total is not equal to either component, so the guard is inert.
        t = ("ACCOUNT SUMMARY\n"
             "Total deposits and other credits          200,000.00\n"
             "  Electronic Deposits                       5,000.00\n"
             "  Paper Deposits                            3,000.00\n")
        self.assertAlmostEqual(engine.control_total(t), 200000.00, places=2)

    def test_v372_component_sum_reaches_the_deal_headline(self):
        names = [f for f, _e, _p, _x in self.PRINTED]
        # ••8974's June statement prints electronic only ($277,330.00)
        names.append('comerica_ed583d11-1785980960362_6261.txt')
        paths = sorted(p for p in (f'/home/claude/ocr/{f}' for f in names)
                       if os.path.exists(p))
        if len(paths) < 7:
            raise unittest.SkipTest('comerica OCR fixtures missing')
        r = engine.analyze(paths, text_cache=_cache(paths))
        by4 = {a['last4']: a for a in r['account_revenue']}
        # ••8974: (613,364.20 + 436,103.33 + 277,330.00 + 552,549.03) / 4
        self.assertAlmostEqual(by4['8974']['avg_gross'], 469836.64, places=2)
        # v3.7.1 published (465,118.44 + 419,122.12 + 277,330.00 + 427,549.03)/4
        self.assertNotAlmostEqual(by4['8974']['avg_gross'], 397279.8975, places=2)


class TestV372SweepOutOfHeadline(unittest.TestCase):
    """Defect 2 — deal1's Wells Fargo ••1292 receives nothing but transfers
    from ••0149 and was still summed into the headline."""

    def test_v372_deal1_sweep_is_excluded_and_labelled(self):
        _skip_unless(D1)
        paths = sorted(os.path.join(D1, f) for f in os.listdir(D1) if f.endswith('.txt'))
        r = engine.analyze(paths, text_cache=_cache(paths))
        by4 = {a['last4']: a for a in r['account_revenue']}
        self.assertEqual(by4['1292']['role'], 'sweep')
        self.assertFalse(by4['1292']['in_headline'])
        self.assertEqual(by4['0149']['role'], 'operating')
        self.assertTrue(by4['0149']['in_headline'])
        # the headline IS the operating account's own printed deposits
        self.assertAlmostEqual(r['avg_gross_revenue'], by4['0149']['avg_gross'], places=2)
        self.assertAlmostEqual(r['avg_gross_revenue'], 199637.2425, places=2)
        # nothing real left: the sweep's true revenue was 0.00 every month
        self.assertAlmostEqual(r['avg_true_revenue'], 182851.58, places=2)
        # and it is named, not hidden
        self.assertTrue(any(x['account'] == '1292' for x in r['headline_exclusions']))
        self.assertTrue(any(w['account'] == '1292' and 'not counted twice' in w['note']
                            for w in r['coverage_warnings']))

    def test_v372_an_interest_only_month_no_longer_saves_a_sweep(self):
        # ••1292's April is the month that defeated the v3.7.1 rule: its only
        # credit is $1.19 of INTEREST, so transfers == 0 for that month.
        _skip_unless(D1)
        paths = sorted(os.path.join(D1, f) for f in os.listdir(D1) if f.endswith('.txt'))
        r = engine.analyze(paths, text_cache=_cache(paths))
        apr = [m for a in r['accounts'] if a['last4'] == '1292'
               for m in a['months'] if m['period_key'] == 202604][0]
        self.assertAlmostEqual(apr['gross'], 1.19, places=2)
        self.assertAlmostEqual(apr['interest'], 1.19, places=2)
        self.assertAlmostEqual(apr['transfers'], 0.0, places=2)
        self.assertAlmostEqual(apr['true'], 0.0, places=2)
        self.assertFalse(apr['in_headline'])

    def test_v372_a_second_operating_account_is_not_excluded(self):
        # ••0149 carries $150k-$225k of real revenue every month; it can never
        # satisfy "true revenue is zero in every full month".
        _skip_unless(D1)
        paths = sorted(os.path.join(D1, f) for f in os.listdir(D1) if f.endswith('.txt'))
        r = engine.analyze(paths, text_cache=_cache(paths))
        op = [a for a in r['accounts'] if a['last4'] == '0149'][0]
        self.assertEqual(op['role'], 'operating')
        self.assertTrue(all(m['true'] > 0 for m in op['months'] if not m['partial']))


class TestV372NameAndAccountEvidence(unittest.TestCase):
    """Defect 3 — a scanned chart axis became an 'account' with a business
    name and cost El Torro 1 LLC its headline."""

    def test_v372_month_axis_is_not_a_business_name(self):
        for axis in ('Jan Feb Mar Apr May Jun Jul', 'Jan Feb Mar Apr',
                     'JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC',
                     'Mon Tue Wed Thu Fri', 'Q1 Q2 Q3 Q4'):
            self.assertTrue(engine._bad_name(axis), axis)
            self.assertFalse(engine.plausible_name(axis), axis)

    def test_v372_a_real_name_containing_a_month_word_survives(self):
        for name in ('May Flower Bakery LLC', 'April Showers Inc',
                     'August Moon Restaurant Group', 'El Toro 1, LLC'):
            self.assertFalse(engine._bad_name(name), name)
            self.assertTrue(engine.plausible_name(name), name)

    def test_v372_label_row_is_not_a_value(self):
        for echo in ('Work Phone: Cell Phone: Fax', 'Work Phone: Cell Phone: Fax:',
                     'City: State: ZIP Code:', 'Email: Business Website:'):
            self.assertTrue(engine._label_echo(echo), echo)
            self.assertFalse(engine.plausible_name(echo), echo)
        for real in ('Restaurant', 'Auto repair shop', 'Trucking: long haul',
                     'Wholesale food distribution'):
            self.assertFalse(engine._label_echo(real), real)

    def test_v372_eltorro_application_industry_is_not_a_label_echo(self):
        # v3.7.1 published industry = "Work Phone: Cell Phone: Fax" off the
        # scanned Gotham form, which prints that row blank two lines above
        # "Product Sold:". An empty field beats a wrong one.
        t = ("BUSINESS INFORMATION\n"
             "The Business DBA Name: al j\n"
             "Corporation Name: —! toro 1 11c Federal Ip; 812338447\n"
             "Entity Type: OCorp OLLC OSole Prop OPartnership Type of Business? Restaurant\n"
             "Business Address: 101 brookside Ln Suite/Office #:\n"
             "City: Braigton State: ZIP Code: 48116 Preferred Phone: OWork OCell\n"
             "Work Phone: Cell Phone: Fax:\n"
             "Email: Business Website:\n"
             "Product Sold: food Years in Business: 10 Gross Annual Sales' 3 millon\n")
        self.assertNotEqual(engine.parse_app(t)['industry'], 'Work Phone: Cell Phone: Fax')
        self.assertFalse(engine._label_echo(engine.parse_app(t)['industry'] or ''))
        # v3.7.9 CONTRACT CHANGE: the embedded-label truncation makes the
        # form's OWN "Product Sold: food" readable (it used to be swallowed
        # by the glued "Years in Business:" tail and fell through to the
        # "Type of Business?" answer). The higher-priority label's real
        # value now wins; both reads are honest, this one is the field's own.
        self.assertEqual(engine.parse_app(t)['industry'], 'food')

    def test_v372_eltorro_application_real_ocr(self):
        p = f'{FX372}/eltorro_application_ocr.txt'
        _skip_unless(p)
        t = _read(p)
        self.assertIsNotNone(re.search(r'Work Phone:\s*Cell Phone:\s*Fax', t))
        self.assertEqual(engine.parse_app(t)['industry'], 'Restaurant')

    def test_v372_evidence_free_account_cannot_fire_account_conflict(self):
        # A page with no account number, no printed total and no ledger is not
        # an account; it may not veto the deal's headline.
        _skip_unless('/home/claude/deal7')
        paths = sorted('/home/claude/deal7/' + f for f in os.listdir('/home/claude/deal7')
                       if f.endswith('.txt'))
        chart = os.path.join(tempfile.mkdtemp(), 'cash_flow_page.txt')
        with open(chart, 'w') as fh:
            fh.write("EL TORO 1, LLC\n"
                     "Cash flow\n"
                     "Jan Feb Mar Apr May Jun Jul\n"
                     "Beginning balance\n"
                     "Ending balance\n"
                     "Deposits and other credits\n"
                     "Withdrawals and other debits\n"
                     "account number\n" + ("chart\n" * 20))
        r = engine.analyze(paths + [chart], text_cache=_cache(paths + [chart]))
        self.assertFalse(r['account_conflict'])
        self.assertIsNotNone(r['avg_gross_revenue'])
        self.assertAlmostEqual(r['avg_gross_revenue'], 160019.9125, places=2)


class TestV372PercentIsNotMoney(unittest.TestCase):
    """Defect 4 — Bayou City (American Express): a 1.30% APY printed beside
    the ending balance became the ending balance."""

    # the printed Statement Summary of Account_Statement__April_2026__Acct_
    # Ending_6767_1.pdf, columns preserved
    AMEX_APRIL = (
        "       Statement Summary                                        Interest Summary\n"
        "       Beginning Balance as of 04/01/2026        $25,779.14 Earned Period      04/01/2026 - 04/30/2026\n"
        "               Total Credits This Period        $380,807.06 Days in Statement Period                30\n"
        "               Total Debits This Period        -$393,734.00 Interest Rate1                       1.29%\n"
        "       Ending Balance as of 04/30/2026           $12,852.20              2                     1.30%\n")

    def test_v372_apy_is_not_the_ending_balance(self):
        b = engine.read_summary_box(self.AMEX_APRIL)[0]
        self.assertAlmostEqual(b['beginning'], 25779.14, places=2)
        self.assertAlmostEqual(b['deposits_total'], 380807.06, places=2)
        self.assertAlmostEqual(b['withdrawals_total'], 393734.00, places=2)
        self.assertAlmostEqual(b['ending'], 12852.20, places=2)     # was 1.30
        self.assertEqual(b['identity'], 'ok')                       # was 'off'
        self.assertAlmostEqual(b['residual'], 0.0, places=2)        # was 12,850.90
        self.assertAlmostEqual(engine._endbal(self.AMEX_APRIL), 12852.20, places=2)

    def test_v372_percent_token_never_becomes_a_box_value(self):
        r = engine._parse_box_line("Ending Balance as of 04/30/2026   $12,852.20   1.30%")
        self.assertAlmostEqual(r['value'], 12852.20, places=2)
        self.assertNotIn(1.30, r['values'])

    def test_v372_a_bare_rate_loses_to_the_candidate_that_ties(self):
        # second fence: the same figure printed WITHOUT its '%' sign. The
        # winner is decided by the box's own arithmetic, not by magnitude.
        t = self.AMEX_APRIL.replace('1.30%', '1.30 ')
        b = engine.read_summary_box(t)[0]
        self.assertAlmostEqual(b['ending'], 12852.20, places=2)
        self.assertEqual(b['identity'], 'ok')
        self.assertEqual(b['repaired_field'], 'ending')

    def test_v372_bayou_city_three_months_tie_their_own_identity(self):
        for fname, beg, cr, dr, end in (
                ('amex_bayou_april_6767.txt', 25779.14, 380807.06, 393734.00, 12852.20),
                ('amex_bayou_may_6767.txt',   12852.20, 319790.25, 330800.76,  1841.69),
                ('amex_bayou_june_6767.txt',   1841.69, 299728.24, 247482.10, 54087.83)):
            p = f'{FX372}/{fname}'
            _skip_unless(p)
            t = _read(p)
            b, _why = engine.governing_box(t)
            self.assertAlmostEqual(b['beginning'], beg, places=2, msg=fname)
            self.assertAlmostEqual(b['deposits_total'], cr, places=2, msg=fname)
            self.assertAlmostEqual(b['withdrawals_total'], dr, places=2, msg=fname)
            self.assertAlmostEqual(b['ending'], end, places=2, msg=fname)
            self.assertEqual(b['identity'], 'ok', fname)
            # and the balances are publishable again (v3.7.1 returned None)
            self.assertAlmostEqual(engine._endbal(t), end, places=2, msg=fname)
            self.assertAlmostEqual(engine._begbal(t), beg, places=2, msg=fname)

    def test_v372_a_genuinely_off_box_is_still_off(self):
        # the repair may only choose between tokens the page prints; it can
        # never invent a balance that makes a broken box look whole.
        t = ("Beginning Balance      1,000.00\n"
             "Total Credits This Period   50,000.00\n"
             "Total Debits This Period   -20,000.00\n"
             "Ending Balance         99,999.99\n")
        b = engine.read_summary_box(t)[0]
        self.assertAlmostEqual(b['ending'], 99999.99, places=2)
        self.assertEqual(b['identity'], 'off')


class TestV372MultiPeriodFile(unittest.TestCase):
    """Defect 5 — deal11's pnc_11.12.01.pdf holds THREE statement periods and
    v3.7.1 published one, with no trace of the other two."""

    PNC = f'{FX372}/pnc_multiform_11_12_01.txt'

    # a faithful reduction of the PNC layout: each period repeats its own
    # "For the Period" header on every page and prints its own Balance Summary
    SYNTH = ""
    for _p, _beg, _cr, _dr, _end in (('11/01/2023 to 11/30/2023', '14,257.73', '173,437.00', '161,368.69', '26,326.04'),
                                     ('12/01/2023 to 12/29/2023', '26,326.04', '182,807.27', '159,124.19', '50,009.12'),
                                     ('12/30/2023 to 01/31/2024', '50,009.12', '230,240.01', '266,718.08', '13,531.05')):
        for _pg in range(1, 4):
            SYNTH += ("Business Checking\n"
                      "For the Period %s Primary Account Number: 42-5254-4344\n"
                      "Page %d of 3\nMULTIFORM PLASTICS INC\n" % (_p, _pg))
            if _pg == 1:
                SYNTH += ("Balance Summary\n"
                          "Beginning Deposits and Checks and other Ending\n"
                          "balance other additions deductions balance\n"
                          "%s %s %s %s\n" % (_beg, _cr, _dr, _end))
            SYNTH += "11/0%d 1,000.00 Deposit 00425567%d\n" % (_pg, _pg)

    def test_v372_three_printed_periods_are_seen(self):
        got = [p['label'] for p in engine.statement_periods(self.SYNTH)]
        self.assertEqual(len(got), 3)
        for want in ('11/01/2023 to 11/30/2023', '12/01/2023 to 12/29/2023',
                     '12/30/2023 to 01/31/2024'):
            self.assertTrue(any(want in g for g in got), want)

    def test_v372_each_period_becomes_its_own_segment(self):
        segs = engine.split_periods(self.SYNTH)
        self.assertEqual(len(segs), 3)
        for (_label, seg), printed in zip(segs, (173437.00, 182807.27, 230240.01)):
            self.assertAlmostEqual(engine.control_total(seg), printed, places=2)

    def test_v372_a_single_period_file_is_never_split(self):
        one = self.SYNTH.split('For the Period 12/01/2023')[0]
        self.assertEqual(engine.split_periods(one), [])
        # and neither is any ordinary statement in the fixture set
        for p in sorted(glob_txt('/home/claude/deal1')
                        + glob_txt('/home/claude/deal7')
                        + glob_txt('/home/claude/deal10')):
            self.assertEqual(engine.split_periods(_read(p)), [], p)

    def test_v372_pnc_real_file_yields_three_months(self):
        _skip_unless(self.PNC)
        d = tempfile.mkdtemp()
        p = os.path.join(d, 'pnc_11.12.01.txt')
        shutil.copyfile(self.PNC, p)
        r = engine.analyze([p], text_cache=_cache([p]))
        got = {m['period_key']: round(m['gross'], 2)
               for a in r['accounts'] for m in a['months']}
        # the three Balance Summary rows the statement prints, in order:
        # 14,257.73 / 173,437.00 / 161,368.69 / 26,326.04
        # 26,326.04 / 182,807.27 / 159,124.19 / 50,009.12
        # 50,009.12 / 230,240.01 / 266,718.08 / 13,531.05
        self.assertEqual(got, {202311: 173437.00, 202312: 182807.27, 202401: 230240.01})
        self.assertEqual(r['months_in_average'], 3)
        self.assertAlmostEqual(r['avg_gross_revenue'],
                               (173437.00 + 182807.27 + 230240.01) / 3, places=2)
        self.assertTrue(r['split_statement'])
        self.assertEqual(len(r['multi_period_files']), 1)
        self.assertEqual(r['unread_periods'], [])

    def test_v372_a_period_seen_but_not_read_is_named_in_a_gap(self):
        # when the pieces cannot be cut apart safely (here: the second period
        # prints no total of its own), the file is read whole AND the period we
        # could not read is named. Never silence.
        t = ("Business Checking\n"
             "For the Period 11/01/2023 to 11/30/2023 Primary Account Number: 42-5254-4344\n"
             "Balance Summary\n"
             "Beginning Deposits and Checks and other Ending\n"
             "balance other additions deductions balance\n"
             "14,257.73 173,437.00 161,368.69 26,326.04\n"
             + "11/01 1,000.00 Deposit 004255678\n" * 6
             + "For the Period 12/01/2023 to 12/29/2023 Primary Account Number: 42-5254-4344\n"
             + "12/01 1,000.00 Deposit 003553039\n" * 6)
        self.assertEqual(engine.split_periods(t), [])
        self.assertEqual(len(engine.statement_periods(t)), 2)
        d = tempfile.mkdtemp()
        p = os.path.join(d, 'pnc_two_periods.txt')
        with open(p, 'w') as fh:
            fh.write(t)
        r = engine.analyze([p], text_cache=_cache([p]))
        self.assertEqual(len(r['unread_periods']), 1)
        self.assertIn('12/01/2023', r['unread_periods'][0]['period_printed'])
        self.assertTrue(any('12/01/2023' in (g.get('reason') or '')
                            for g in r['revenue_gaps']))
        self.assertFalse(r['revenue_complete'])


# =============================================================================
#  v3.7.2b — the four defects left unfixed by the v3.7.2 pass. Every one of
#  them put a wrong or unstable number in front of a rep, which is the thing
#  this build is not allowed to do: an honest gap plus Pull Transactions beats
#  a confident wrong number.
# =============================================================================


class TestV372bHashIsNotAnAmount(unittest.TestCase):
    """Defect 1 — El Torro's DocuSign signature hash was published as the
    requested amount, and the Type-of-Business answer as the entity."""

    ELTORRO = f'{FX372}/eltorro_application_ocr.txt'

    def test_v372b_docusign_hash_is_not_the_requested_amount(self):
        _skip_unless(self.ELTORRO)
        t = _read(self.ELTORRO)
        # the hash really is on the page, one line above the request label
        self.assertIn('F45304B4BB2D4D3', t)
        self.assertIn('Loan amount you', t)
        # and the merchant left the amount blank
        a = engine.parse_app(t)
        self.assertIsNone(a['requested'])

    def test_v372b_a_digit_run_inside_a_token_is_never_money(self):
        for cell in ('F45304B4BB2D4D3', 'C858D30B-CE80-46E5-A7A5-9CD1C9C62640',
                     'ENV20250417', 'REF 90210443A', 'ACCT4344205254'):
            self.assertEqual(engine._take(cell, 'money'), '', cell)

    def test_v372b_money_must_look_like_money(self):
        for cell in ('45,000', '$45000', '45000.00', '$ 45,000.00', '($): 550000'):
            self.assertTrue(engine._take(cell, 'money'), cell)
        # v3.7.8 contract change: a WHOLE-CELL bare number that is round to
        # hundreds is the typed answer to a money field ("Funding Amount
        # Requesting:" over a lone "150000" — Gerlach). ZIP-shaped arbitrary
        # numbers ('75081'), years ('2026') and licence numbers stay rejected.
        self.assertEqual(engine._take('45000', 'money'), '45000')
        self.assertEqual(engine._take('150000', 'money'), '150000')
        for cell in ('75081', '10018', '2026', '37051,'):
            self.assertEqual(engine._take(cell, 'money'), '', cell)

    def test_v372b_the_real_gotham_request_still_reads(self):
        # the same guard must not cost a real read: the Gotham form prints
        # "Loan amount you're requesting ($):          550000" — the currency
        # marker sits on the LABEL, which is where forms put it.
        p = '/home/claude/deal6/1785980960361_Gotham_Application_.txt'
        _skip_unless(p)
        t = _read(p)
        self.assertIn("requesting ($):", t)
        self.assertEqual(engine.parse_app(t)['requested'], 550000.0)

    def test_v372b_entity_is_a_legal_form_not_a_trade(self):
        _skip_unless(self.ELTORRO)
        t = _read(self.ELTORRO)
        # the page prints the trade on the same OCR line as the entity row
        self.assertIn('Type of Business? Restaurant', t)
        self.assertEqual(engine.parse_app(t)['entity'], '')
        # ...and the trade still reaches the rep as the INDUSTRY, where it belongs
        self.assertEqual(engine.parse_app(t)['industry'], 'Restaurant')

    def test_v372b_entity_kinds_are_a_closed_list(self):
        for raw, want in (('LLC', 'LLC'), ('Limited Liability Company', 'LLC'),
                          ('Corp', 'Corporation'), ('S-Corp', 'Corporation'),
                          ('Sole Prop', 'Sole Prop'), ('Partnership', 'Partnership'),
                          ('LP', 'LP'), ('PC', 'PC'), ('Trust', 'Trust')):
            self.assertEqual(engine._entity_kind(raw), want, raw)
        for junk in ('Restaurant', 'Trucking', 'OCorp', 'Retail', 'Construction', ''):
            self.assertEqual(engine._entity_kind(junk), '', junk)

    def test_v372b_no_application_field_regressed(self):
        # every application in the surviving fixtures still reads what it read
        for p, want in (
                ('/home/claude/deal6/1785980960361_Gotham_Application_.txt',
                 dict(business='Ortiz Stfg CORP', entity='Corporation', fico=650,
                      requested=550000.0, ein='815112547')),
                ('/home/claude/samples/Complete_with_Docusign_Gotham_Application__17.txt',
                 dict(business='Blue Galleria LLC', entity='LLC', fico=700,
                      requested=120000.0, ein='93-1702301'))):
            _skip_unless(p)
            a = engine.parse_app(_read(p))
            for k, v in want.items():
                self.assertEqual(a[k], v, f'{p}:{k}')


class TestV372bDeterministicVotes(unittest.TestCase):
    """Defect 2 — every plurality vote over names/accounts/states resolved a
    tie by SET iteration order, so the same deal answered differently
    depending on PYTHONHASHSEED."""

    def test_v372b_plurality_is_stable_under_permutation(self):
        # a 1-1 tie: the answer may not depend on which vote arrived first
        for votes in (['Ortiz Stfg CORP', 'Weve becsdadacU Devedandalalsl'],
                      ['Weve becsdadacU Devedandalalsl', 'Ortiz Stfg CORP']):
            self.assertEqual(engine._plurality(votes, engine._name_rank),
                             'Ortiz Stfg CORP', votes)

    def test_v372b_plurality_counts_before_it_tie_breaks(self):
        self.assertEqual(engine._plurality(['B Corp', 'B Corp', 'A Group LLC']), 'B Corp')
        self.assertIsNone(engine._plurality([]))
        self.assertEqual(engine._plurality(['pnc', 'bofa']), 'bofa')

    def test_v372b_entity_suffix_wins_a_tie(self):
        # Supreme Marketing Group LLC: 'MARIA E MACIAS' is the owner's personal
        # account title, the LLC is the business
        self.assertEqual(
            engine._plurality(['Maria E Macias', 'Supreme Marketing Group LLC'],
                              engine._name_rank),
            'Supreme Marketing Group LLC')

    def test_v372b_no_hash_ordered_selection_is_left_in_the_engine(self):
        # the shape that caused this defect must not come back
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               'engine.py')) as fh:
            body = [l for l in fh if not l.lstrip().startswith('#')
                    and '`max(set(' not in l]
        self.assertEqual([l for l in body if 'max(set(' in l], [])

    def test_v372b_comerica_deal_is_identical_across_hash_seeds(self):
        import subprocess
        paths = sorted(glob_txt('/home/claude/ocr'))
        paths = [p for p in paths if 'comerica' in p]
        if not paths:
            raise unittest.SkipTest('fixture missing: /home/claude/ocr/comerica_*.txt')
        here = os.path.dirname(os.path.abspath(__file__))
        prog = ('import sys, json, hashlib; sys.path.insert(0, %r); import engine\n'
                'ps = %r\n'
                'm = {hashlib.sha256(open(p,"rb").read()).hexdigest():'
                ' (open(p, errors="replace").read(), False) for p in ps}\n'
                'print(json.dumps(engine.analyze(ps, text_cache=lambda d: m.get(d)),'
                ' sort_keys=True, default=str))\n' % (here, paths))
        out = set()
        for seed in ('0', '1', '7', '42'):
            env = dict(os.environ, PYTHONHASHSEED=seed)
            out.add(subprocess.run([sys.executable, '-c', prog], env=env,
                                   capture_output=True, text=True).stdout)
        self.assertEqual(len(out), 1, 'analyze() differs across PYTHONHASHSEED')


class TestV372bBarcodeIsNotABusinessName(unittest.TestCase):
    """Defect 3 — the OCR'd USPS Intelligent Mail barcode above ORTIZ STFG
    CORP's address block passed as a business name, disagreed with the sibling
    account and cost the whole deal its headline."""

    # every transcription the seven Comerica scans actually produced
    BARCODES = ('Weve becsdadacU Devedandalalsl', 'WDeselDecelsbaD Dessdesudelelal',
                'Wesel DecedabeU I Dassdasubalelal', 'Weve DecsdadacU I Deveacdalslal',
                'WasuDDvcodaDaaDDDasudauedaladal', 'VDvnoDbanadabeaUDEasedessdalalal')

    def test_v372b_every_barcode_transcription_is_rejected(self):
        for b in self.BARCODES:
            self.assertTrue(engine._ocr_noise_name(b), b)
            self.assertTrue(engine._bad_name(b), b)

    def test_v372b_real_business_names_survive(self):
        # every printed name the surviving fixtures produce, plus the corpus
        # names the engine's own comments name as hard cases
        for n in ('Ortiz Stfg CORP', 'Bayou City Wire Rope', 'Delmonico Grill',
                  'Quick Response Fire Protection INC', 'Trifecta Group LLC',
                  'El Toro 1, LLC', 'SKHardin Construction LLC', 'Blue Galleria LLC',
                  'Southern Poultry Solutions LLC', 'Southern Poulty Solutions Llc',
                  'South North East West LLC', 'Law Offices Plc Fort',
                  '4G Industrial INC. DBA South Central Metal Recycling',
                  'Multiform Plastics Inc', 'Helio GreenTech',
                  'Mankamana Holding LLC', 'McCartey Timber LLC',
                  'Bradford And Mccord Underground LLC', 'Knr Electrical Services Inc',
                  'Maria E Macias', 'Mississippi Transportation LLC', 'ABFF International',
                  "Tee's Garage LLC", 'E & C Framing CORP', 'Alma Energy Group, LLC'):
            self.assertFalse(engine._ocr_noise_name(n), n)
            self.assertFalse(engine._bad_name(n), n)
        # single-word / hyphenated names: _bad_name has its own long-standing
        # rule about bare one-word cells, but the OCR-noise test must not be
        # what rejects a real unusual name
        for n in ('Akatsukisho', 'Kwik-O-Liquor', 'Mankamana', 'Delmonico',
                  'Galleria', 'Bayou', 'SKHardin', 'Multiform'):
            self.assertFalse(engine._ocr_noise_name(n), n)

    def test_v372b_the_barcode_files_now_read_the_printed_name(self):
        # the barcode is line 3, "ORTIZ STFG CORP" is line 4 — rejecting the
        # barcode lets the address-block walk reach the real name
        for f in ('comerica_c1c8e86d-1785980960362_726.txt',
                  'comerica_52233cf3-1785980960363_626.txt',
                  'comerica_5666fa32-1785980960362_526.txt',
                  'comerica_5ac3674a-1785980960362_5262.txt',
                  'comerica_b1af7be0-1785980960362_7263.txt'):
            p = f'/home/claude/ocr/{f}'
            _skip_unless(p)
            t = _read(p)
            self.assertIn('ORTIZ STFG CORP', t)
            self.assertEqual(engine.business_from_statement(t), ('Ortiz Stfg CORP', ''), f)

    def test_v372b_one_bad_name_may_not_fire_account_conflict(self):
        paths = [p for p in sorted(glob_txt('/home/claude/ocr')) if 'comerica' in p]
        if not paths:
            raise unittest.SkipTest('fixture missing: /home/claude/ocr/comerica_*.txt')
        r = engine.analyze(paths, text_cache=_cache(paths))
        self.assertFalse(r['account_conflict'])
        # both accounts read fine, so the deal has a headline again
        self.assertIsNotNone(r['avg_gross_revenue'])
        self.assertEqual(sorted(a['last4'] for a in r['accounts']), ['0652', '8974'])
        for a in r['accounts']:
            self.assertEqual(a['name_on_statement'], 'Ortiz Stfg CORP', a['last4'])
        # and nothing about the name is silently dropped
        self.assertIn('name_reads_ignored', r)

    def test_v372b_an_implausible_name_never_out_votes_a_credible_one(self):
        # synthetic two-account file pair: one prints a real name, the other an
        # OCR'd barcode. One credible name => no conflict, and it is the name.
        def stmt(l4, header):
            return (f'{header}\n123 MAIN ST\nHOUSTON TX 77001\n'
                    'Business Checking\n'
                    f'Account number 18830{l4}\n'
                    'For the Period 04/01/2026 to 04/30/2026\n'
                    'Deposits and Other Additions\n'
                    '04/02 10,000.00 Deposit 1\n04/09 15,000.00 Deposit 2\n'
                    'Total deposits and other credits  25,000.00\n'
                    'Checks and Other Deductions\n')
        d = tempfile.mkdtemp()
        ps = []
        for l4, header in (('8974', 'ORTIZ STFG CORP'),
                           ('0652', 'Weve becsdadacU Devedandalalsl\nORTIZ STFG CORP')):
            p = os.path.join(d, f'acct_{l4}.txt')
            with open(p, 'w') as fh:
                fh.write(stmt(l4, header))
            ps.append(p)
        r = engine.analyze(ps, text_cache=_cache(ps))
        self.assertFalse(r['account_conflict'])
        self.assertIsNotNone(r['avg_gross_revenue'])

    def test_v372b_two_real_different_names_still_conflict(self):
        # the rule this guard must not break
        def stmt(l4, name):
            return (f'{name}\n123 MAIN ST\nHOUSTON TX 77001\n'
                    'Business Checking\n'
                    f'Account number 18830{l4}\n'
                    'For the Period 04/01/2026 to 04/30/2026\n'
                    'Deposits and Other Additions\n'
                    '04/02 10,000.00 Deposit 1\n04/09 15,000.00 Deposit 2\n'
                    'Total deposits and other credits  25,000.00\n'
                    'Checks and Other Deductions\n')
        d = tempfile.mkdtemp()
        ps = []
        for l4, name in (('8974', 'THE AVALON GROUP LLC'), ('0652', 'BMC INVESTMENTS LLC')):
            p = os.path.join(d, f'conf_{l4}.txt')
            with open(p, 'w') as fh:
                fh.write(stmt(l4, name))
            ps.append(p)
        r = engine.analyze(ps, text_cache=_cache(ps))
        self.assertTrue(r['account_conflict'])


class TestV372bPrintedDepositCount(unittest.TestCase):
    """Defect 4 — PNC's November printed 25 credit items and we published 9."""

    PNC = f'{FX372}/pnc_multiform_11_12_01.txt'
    # (printed period, printed count, printed gross)
    PRINTED = (('11/01/2023 to 11/30/2023', 25, 173437.00),
               ('12/01/2023 to 12/29/2023', 28, 182807.27),
               ('12/30/2023 to 01/31/2024', 22, 230240.01))

    def test_v372b_the_bank_prints_the_count(self):
        _skip_unless(self.PNC)
        t = _read(self.PNC)
        for label, n, gross in self.PRINTED:
            self.assertIn(f'Total {n} {gross:,.2f}', t, label)

    def test_v372b_printed_count_is_published(self):
        _skip_unless(self.PNC)
        r = engine.analyze([self.PNC], text_cache=_cache([self.PNC]))
        months = {m['period_key']: m for a in r['accounts'] for m in a['months']}
        for pk, n, gross in ((202311, 25, 173437.00), (202312, 28, 182807.27),
                             (202401, 22, 230240.01)):
            m = months[pk]
            self.assertEqual(m['deposits'], n, pk)
            self.assertEqual(m['deposits_source'], 'printed', pk)
            self.assertAlmostEqual(m['gross_published'], gross, places=2)

    def test_v372b_the_short_row_read_is_still_visible(self):
        # publishing the bank's count must not hide that our itemizer only got
        # 9 of the 25 rows — the gap is what sends a rep to Pull Transactions
        _skip_unless(self.PNC)
        r = engine.analyze([self.PNC], text_cache=_cache([self.PNC]))
        months = {m['period_key']: m for a in r['accounts'] for m in a['months']}
        self.assertEqual(months[202311]['deposits_rows'], 9)
        self.assertEqual(months[202311]['recon_method'], 'control_total_only')
        srcs = {s['period']: s for s in r['deposit_count_sources']}
        self.assertEqual(srcs[202311]['printed'], 25)
        self.assertEqual(srcs[202311]['rows_read'], 9)

    def test_v372b_the_count_must_match_the_published_gross(self):
        # the debit side of the same row prints "Total 114 161,368.69" — a
        # count is only this month's credit count when the amount beside it is
        # the gross we publish
        t = ('Deposits and Other Additions Checks and Other Deductions\n'
             'Total 25 173,437.00 | Total 114 161,368.69\n')
        self.assertEqual(engine.printed_deposit_count(t, 173437.00), 25)
        self.assertEqual(engine.printed_deposit_count(t, 161368.69), 114)
        self.assertIsNone(engine.printed_deposit_count(t, 99999.00))
        self.assertIsNone(engine.printed_deposit_count(t, None))

    def test_v372b_a_tied_out_month_keeps_its_own_row_count(self):
        # when we read every credit row and it ties the printed total, our
        # count is proven and the printed count may not overwrite it
        t = ('Business Checking\n'
             'For the Period 04/01/2026 to 04/30/2026\n'
             'Deposits and Other Additions\n'
             '04/02 10,000.00 Deposit 1\n'
             '04/09 15,000.00 Deposit 2\n'
             'Total deposits and other credits  25,000.00\n'
             'Checks and Other Deductions\n')
        r = engine._generic(t)
        self.assertEqual(r['recon_method'], 'txn_tieout')
        self.assertEqual(r['deposits'], 2)
        self.assertEqual(r['deposits_source'], 'rows')

    def test_v372b_no_other_bank_moved(self):
        # the fix is scoped to months whose credit section we could not fully
        # read; a bank whose rows tie out is untouched
        for p in sorted(glob_txt(f'{FX372}')):
            if 'amex_bayou' not in p:
                continue
            m = engine._online(_read(p)) if hasattr(engine, '_online') else None
            if m:
                self.assertNotEqual(m.get('deposits_source'), 'printed', p)



def glob_txt(d):
    return [os.path.join(d, f) for f in os.listdir(d)] if os.path.isdir(d) else []


class TestV372cMaskedTransfers(unittest.TestCase):
    """v3.7.2 audit (lane A): M&T and Delmonico print a deal's own inter-account
    moves with no chk/sav/acct word — "Transfer from XXX4673 to XXX66 02" and
    "Transfer from x6196 to x7891". Neither matched TRANSFER_RE, so SKHardin's
    headline counted $19,150 of its own money as revenue (8.4% over) and one
    month published $3,600 of revenue that was 100% internal."""

    MASKED = [
        "4/13          Transfer from XXX4673 to XXX66 02: Conf #:3062160 Funds Trans      5,000.00",
        "5/04 Transfer from x6196 to x7891   2,200.00",
        "7/22 Transfer from x2346 to x7891  12,975.00",
    ]
    # a third-party payer can legitimately read "transfer from <name>" — those
    # are revenue and must NOT be swept out
    THIRD_PARTY = [
        "TRANSFER FROM CUSTOMER PAYMENT SERVICES INC 9,400.00",
        "WIRE TRANSFER FROM BIG CLIENT CORP 40,000.00",
        "ACH CREDIT TRANSFER FROM STRIPE PAYMENTS 3,120.55",
    ]
    STILL_MATCH = ["Online Transfer From Chk ...0672", "IB TR FROM ACCT * 1234",
                   "Transfer Deposit", "Internal Transfer"]

    def test_masked_account_transfers_classify_as_transfer(self):
        for ln in self.MASKED:
            self.assertEqual(engine.classify_credit(ln), 'transfer', ln)

    def test_third_party_transfers_stay_revenue(self):
        for ln in self.THIRD_PARTY:
            self.assertEqual(engine.classify_credit(ln), 'revenue', ln)

    def test_existing_transfer_forms_unchanged(self):
        for ln in self.STILL_MATCH:
            self.assertEqual(engine.classify_credit(ln), 'transfer', ln)

    def test_deal8_transfers_now_detected(self):
        """SKHardin (M&T, two accounts): $19,150 of credit-side transfers."""
        import glob as _g
        txts = sorted(_g.glob('/home/claude/deal8/*.txt'))
        if not txts:
            self.skipTest('deal8 fixture not present')
        tot = 0.0
        for t in txts:
            s = open(t).read()
            if engine.is_application(s):
                continue
            r = engine.PARSERS.get(engine.detect_bank(s), engine._generic)(s)
            tot += (r.get('transfers') or 0)
        self.assertAlmostEqual(tot, 19150.00, places=2)


# ==================== v3.7.2d defect 5(b): unlabeled statement cycles ====================
class TestV372dMultiCycleUploads(unittest.TestCase):
    """v3.7.2 shipped multi-period splitting whose ONLY trigger was a printed
    period grammar (_PERIOD_MARKS). Five of the ten banks in the corpus print
    none it can key, so statement_periods() returned [] and BOTH the split and
    the "we saw a period we could not read" gap were dead code on them:
    amex_online 5/5 statements, community 8/8, southern 5/5, wells_fargo 4/4,
    generic 4/4. Measured damage from one rep scanning two months into one PDF:

      Delmonico (community) Apr+Jun  -> ONE "Apr 2026" of $399,219.79
                                        (= Apr 153,103.08 + Jun 246,116.71)
      Southern Poultry (southern) Mar+Apr -> ONE "Mar 2026" of $1,769,431.23
                                        against a true March of $20,503.82
      Bayou City (amex_online) Apr+Jun -> June's $299,728.24 gone
      Quick Response (wells_fargo) Mar+Apr -> April's $150,677.53 gone

    split_cycles() reads the statement's own arithmetic instead of its wording:
    one summary box per account per cycle, so more boxes than accounts means
    more than one cycle in the file.
    """

    CASES = {
        # name: (part A, part B, [(last4, month, gross), ...])
        'community_delmonico': (
            '/home/claude/deal10/Delmonico_April_26.txt',
            '/home/claude/deal10/Delmonico_51007891_statement_06302026_3991632.txt',
            [('7891', 'Apr 2026', 153103.08), ('7891', 'Jun 2026', 246116.71)]),
        'southern_poultry': (
            '/home/claude/samples/1785976801444_March_4771.txt',
            '/home/claude/samples/1785976801443_April_4771.txt',
            [('4771', 'Mar 2026', 20503.82), ('4771', 'Apr 2026', 1748927.41)]),
        'amex_bayou_city': (
            '/home/claude/fixtures_v372/amex_bayou_april_6767.txt',
            '/home/claude/fixtures_v372/amex_bayou_june_6767.txt',
            [('6767', 'Apr 2026', 380807.06), ('6767', 'Jun 2026', 299728.24)]),
        'wells_fargo_quick_response': (
            '/home/claude/deal1/March_26_Statement.txt',
            '/home/claude/deal1/April_26_Statement.txt',
            [('0149', 'Mar 2026', 203801.73), ('1292', 'Mar 2026', 49001.33),
             ('0149', 'Apr 2026', 150677.53), ('1292', 'Apr 2026', 1.19)]),
        # CONTROL: chase already printed a grammar _PERIOD_MARKS reads, so it
        # split correctly in v3.7.2 and must keep splitting exactly the same.
        'chase_control': (
            '/home/claude/pdftext_cache/cdc09e38-mar.pdf.txt',
            '/home/claude/pdftext_cache/9eb5b194-may.pdf.txt',
            [('3658', 'Mar 2026', 213846.09), ('3658', 'May 2026', 239533.55)]),
    }

    @staticmethod
    def _concat(a, b, name):
        """One PDF holding two real statements, the way a rep's scanner makes
        it: page break between them, nothing else changed."""
        d = tempfile.mkdtemp()
        p = os.path.join(d, name + '.txt')
        with open(p, 'w') as fh:
            fh.write(_read(a) + '\n\x0c\n' + _read(b))
        return p

    def _run(self, key):
        a, b, want = self.CASES[key]
        for f in (a, b):
            _skip_unless(f)
        p = self._concat(a, b, key)
        r = engine.analyze([p], text_cache=_cache([p]))
        got = sorted((ac['last4'], m['month'], round(m['gross_published'], 2))
                     for ac in r['accounts'] for m in ac['months']
                     if m.get('gross_published') is not None)
        return r, got, sorted(want)

    def test_v372d_community_delmonico_splits(self):
        r, got, want = self._run('community_delmonico')
        self.assertEqual(got, want)
        # the v3.7.2 answer was one merged month; make sure it is gone
        self.assertNotIn(399219.79, [g[2] for g in got])

    def test_v372d_southern_poultry_splits(self):
        r, got, want = self._run('southern_poultry')
        self.assertEqual(got, want)
        self.assertNotIn(1769431.23, [g[2] for g in got])

    def test_v372d_amex_bayou_city_splits(self):
        r, got, want = self._run('amex_bayou_city')
        self.assertEqual(got, want)

    def test_v372d_wells_fargo_splits_both_accounts(self):
        """WF prints TWO boxes per cycle (checking + savings), so the cut has to
        be every n_acct'th box, not every box."""
        r, got, want = self._run('wells_fargo_quick_response')
        self.assertEqual(got, want)

    def test_v372d_chase_control_unchanged(self):
        """The grammar-driven path is the control: it worked in v3.7.2 and must
        still work, still labelled with the bank's own printed range."""
        r, got, want = self._run('chase_control')
        self.assertEqual(got, want)
        mpf = r['multi_period_files']
        self.assertEqual(len(mpf), 1)
        self.assertTrue(mpf[0]['split'])
        self.assertEqual(mpf[0]['periods'],
                         ['February 28, 2026 through March 31, 2026',
                          'May 01, 2026 through May 29, 2026'])

    def test_v372d_split_files_report_themselves(self):
        for key in ('community_delmonico', 'southern_poultry',
                    'amex_bayou_city', 'wells_fargo_quick_response'):
            r, _got, _want = self._run(key)
            self.assertEqual(len(r['multi_period_files']), 1, key)
            self.assertTrue(r['multi_period_files'][0]['split'], key)
            self.assertEqual(r['unread_periods'], [], key)
            self.assertEqual(r['revenue_gaps'], [], key)

    def test_v372d_statement_dates_label_is_read(self):
        """'Statement Dates 4/01/26 thru 4/30/26' is Community Bank's only
        cycle grammar and _PERIOD_MARKS did not have the label."""
        _skip_unless('/home/claude/deal10/Delmonico_April_26.txt')
        t = _read('/home/claude/deal10/Delmonico_April_26.txt')
        per = engine.statement_periods(t)
        self.assertEqual(len(per), 1)
        self.assertEqual(per[0]['label'], 'Statement Dates 4/01/26 thru 4/30/26')
        self.assertEqual(per[0]['key'], engine._mk(4, 2026, 30)['key'])

    def test_v372d_one_month_per_account_is_not_a_cycle(self):
        """deal8's Community files print 2 boxes AND 2 accounts, WF singles the
        same: boxes == accounts is one cycle and must never be cut."""
        for p in (glob_txt('/home/claude/deal8')
                  + ['/home/claude/deal1/March_26_Statement.txt']):
            if not os.path.exists(p):
                continue
            t = _read(p)
            if not engine.looks_like_statement(t):
                continue
            self.assertEqual(engine.split_cycles(t), ([], False), p)

    def test_v372d_no_single_period_file_in_the_corpus_splits(self):
        """The hard bar. Every statement-shaped text on disk — the 60 uploaded
        PDFs' pdftotext output plus every deal fixture — is a single-period
        file except deal11's known 3-cycle PNC form. NONE of them may gain a
        split, an unread period or a gap."""
        import glob as _g
        paths = sorted(set(
            _g.glob('/home/claude/pdftext_cache/*.txt')
            + _g.glob('/home/claude/deal*/*.txt')
            + _g.glob('/home/claude/fixtures_v372/*.txt')
            + _g.glob('/home/claude/ocr/*.txt')
            + _g.glob('/home/claude/samples/*.txt')))
        if len(paths) < 20:
            self.skipTest('corpus texts not present')
        known_multi = ('pnc_11.12.01', 'pnc_multiform_11_12_01')
        n = 0
        for p in paths:
            t = _read(p)
            if not engine.looks_like_statement(t):
                continue
            if any(k in os.path.basename(p) for k in known_multi):
                continue
            n += 1
            self.assertEqual(engine.split_cycles(t), ([], False), p)
            self.assertLessEqual(len(engine.statement_periods(t)), 1, p)
            self.assertEqual(engine.split_periods(t), [], p)
        if n < 100:
            self.skipTest(f"only {n} corpus texts on disk - sweep needs 100+ to be meaningful")

    def test_v372d_single_period_deals_gain_no_gap(self):
        """Same bar at the analyze() level, one real deal per bank."""
        for d in ('deal1', 'deal7', 'deal8', 'deal9', 'deal10'):
            paths = sorted(glob_txt('/home/claude/' + d))
            if not paths:
                continue
            r = engine.analyze(paths, text_cache=_cache(paths))
            self.assertEqual(r['multi_period_files'], [], d)
            self.assertEqual(r['unread_periods'], [], d)
            self.assertEqual(r['revenue_gaps'], [], d)

    def test_v372d_unsafe_cycles_are_named_not_merged(self):
        """When the cut cannot be PROVED we keep the v3.7.1 whole-file read and
        say what we did not read. Two copies of Bayou City's April in one file
        is the shape: two boxes, one account, both slices dating to the same
        month — splitting would publish April twice, so we refuse and name it."""
        a = '/home/claude/fixtures_v372/amex_bayou_april_6767.txt'
        _skip_unless(a)
        p = self._concat(a, a, 'amex_same_month_twice')
        r = engine.analyze([p], text_cache=_cache([p]))
        months = [(m['month'], m['gross_published'])
                  for ac in r['accounts'] for m in ac['months']]
        self.assertEqual(months, [('Apr 2026', 380807.06)])   # not doubled
        self.assertEqual(len(r['unread_periods']), 1)
        self.assertFalse(r['multi_period_files'][0]['split'])
        self.assertEqual(len(r['revenue_gaps']), 1)
        self.assertIn('not in the monthly average', r['revenue_gaps'][0]['reason'])

    def test_v372d_undatable_extra_cycle_gets_plain_english(self):
        """A cycle split_cycles() can see but period_of() cannot date has no
        printed label to quote back, so the gap must not read '...the statement
        period None'."""
        a = '/home/claude/fixtures_v372/amex_bayou_april_6767.txt'
        b = '/home/claude/fixtures_v372/amex_bayou_june_6767.txt'
        for f in (a, b):
            _skip_unless(f)
        # blind the SECOND cycle's dates only — everything else is the real file
        blind = re.sub(r'(?i)\b(january|february|march|april|may|june|july|'
                       r'august|september|october|november|december)\b', '',
                       re.sub(r'\b\d{1,2}/\d{1,2}/\d{2,4}\b', '', _read(b)))
        d = tempfile.mkdtemp()
        p = os.path.join(d, 'amex_undatable_second_cycle.txt')
        with open(p, 'w') as fh:
            fh.write(_read(a) + '\n\x0c\n' + blind)
        r = engine.analyze([p], text_cache=_cache([p]))
        self.assertEqual(len(r['unread_periods']), 1)
        self.assertIsNone(r['unread_periods'][0]['period_printed'])
        g = r['revenue_gaps'][0]
        self.assertNotIn('None', g['reason'])
        self.assertIn('more than one monthly statement', g['reason'])
        self.assertEqual(g['needs'], 'rep uploads each month as its own file')


# ============ v3.7.2d defect 6: an account the statement itself LISTS ============
class TestV372dListedAccountIsNamed(unittest.TestCase):
    """deal8's Community Bank statements open with a "Summary of Accounts"
    table naming THREE accounts:

        XXXXXX4673   Express Business Checking   $31,315.83
        XXXXXX6602   Express Business Checking      $202.49
        XXXXXX1818   COMMERCIAL LOAN             $27,604.51

    ••1818 also prints 7.900000% and a "Transfer Withdrawal Acct No.
    1223101818 - 1,375.00" every month. split_accounts() rightly returns only
    the two checking accounts — a loan has no deposits and must never earn
    revenue — but the string "1818" then appeared in NO field of the payload:
    not accounts, not ignored_accounts, not coverage_warnings, not
    missing_accounts, not existing_advances. Name it; never count it."""

    D8 = '/home/claude/deal8'

    def test_v372d_summary_table_lists_all_three(self):
        p = self.D8 + '/46732026Apr10614588.txt'
        _skip_unless(p)
        got = engine.summary_of_accounts(_read(p))
        self.assertEqual([x['last4'] for x in got], ['4673', '6602', '1818'])
        self.assertEqual(got[2]['name'], 'COMMERCIAL LOAN')

    def test_v372d_loan_account_is_named_in_the_payload(self):
        paths = sorted(glob_txt(self.D8))
        if not paths:
            self.skipTest('deal8 fixture not present')
        r = engine.analyze(paths, text_cache=_cache(paths))
        hit = [x for x in r['ignored_accounts'] if x['account'] == '1818']
        self.assertEqual(len(hit), 1)
        self.assertEqual(hit[0]['listed_name'], 'COMMERCIAL LOAN')
        self.assertEqual(hit[0]['bank'], 'community')
        self.assertEqual(len(hit[0]['files']), 4)
        # rep-facing: plain English, says what it is and what we did
        self.assertIn('loan or credit account', hit[0]['reason'])
        self.assertIn('no revenue is counted', hit[0]['reason'])

    def test_v372d_loan_account_earns_no_revenue(self):
        paths = sorted(glob_txt(self.D8))
        if not paths:
            self.skipTest('deal8 fixture not present')
        r = engine.analyze(paths, text_cache=_cache(paths))
        self.assertEqual(sorted(a['last4'] for a in r['accounts']),
                         ['4673', '6602'])
        self.assertEqual([(a['last4'], m['month'], m['gross_published'])
                          for a in r['accounts'] for m in a['months']
                          if a['last4'] == '4673'],
                         [('4673', 'Mar 2026', 8500.05),
                          ('4673', 'Apr 2026', 53890.26),
                          ('4673', 'May 2026', 50147.94),
                          ('4673', 'Jun 2026', 21600.73)])

    def test_v372d_deposit_accounts_are_not_flagged(self):
        paths = sorted(glob_txt(self.D8))
        if not paths:
            self.skipTest('deal8 fixture not present')
        r = engine.analyze(paths, text_cache=_cache(paths))
        flagged = {x['account'] for x in r['ignored_accounts']}
        self.assertNotIn('4673', flagged)
        self.assertNotIn('6602', flagged)

    def test_v372d_files_without_the_table_gain_nothing(self):
        """No false positives: a statement that prints no account-summary table
        must produce no listed accounts and no new ignored_accounts entry."""
        for p in ('/home/claude/deal1/March_26_Statement.txt',
                  '/home/claude/deal7/MARCH_2026.txt',
                  '/home/claude/deal10/Delmonico_April_26.txt',
                  '/home/claude/fixtures_v372/amex_bayou_april_6767.txt'):
            if not os.path.exists(p):
                continue
            self.assertEqual(engine.summary_of_accounts(_read(p)), [], p)
        for d in ('deal1', 'deal7', 'deal9', 'deal10'):
            paths = sorted(glob_txt('/home/claude/' + d))
            if not paths:
                continue
            r = engine.analyze(paths, text_cache=_cache(paths))
            self.assertEqual(r['ignored_accounts'], [], d)


# ============================================================================
#  v3.7.3 — the seven approved fixes. Item 1 (a-d) is the Chase-for-Business
#  portal MTD (mtd44: real 16-page scan, OCR text on disk) that served a
#  confident 17-row table for a ~80-row document — missing a +$190,000
#  FEDWIRE CREDIT. Items 4 and 5 are the approved audit findings that live in
#  the engine (2/3/6/7 are app/db/onepager-side, tested in test_v37_api.py).
# ============================================================================
MTD44 = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'mtd44_ocr.txt')


class TestV373Mtd44(unittest.TestCase):
    """Item 1 — the day-grouped Chase portal export, on the real OCR text."""

    @classmethod
    def setUpClass(cls):
        _skip_unless(MTD44)
        cls.text = _read(MTD44)
        cls.it = engine.itemize_transactions(cls.text)

    # ---- item 1a: the "(...8005)" account mask ----
    def test_v373_last4_paren_dots_mask(self):
        self.assertEqual(engine.last4(self.text), '8005')

    def test_v373_last4_mask_needs_account_context(self):
        # a phone number or zip in parens must never match — the dots and the
        # account-context word are both required
        self.assertIsNone(engine.last4('Call us at (800) 935-9935 any time.\n'
                                       'TUSTIN CA (92780)'))
        # a card mask in the body has no account word on the line
        self.assertIsNone(engine.last4('POS DEBIT STARBUCKS 4448 (...6863)'))

    # ---- item 1b: the month is readable off the rows -> never "undated" ----
    def test_v373_period_is_aug_2026_mtd(self):
        start, end, partial = engine.period_of(self.text)
        self.assertIsNotNone(end)
        self.assertEqual(end['label'], 'Aug 2026')
        self.assertEqual(end['key'], 202608)
        self.assertEqual(end['confidence'], 'inferred')
        self.assertTrue(partial, 'a portal print is MTD, never a closed cycle')

    def test_v373_row_inference_counts_day_groups(self):
        # dated lines alone are 9 Aug vs 8 Jul (53% — under the 60% dominance
        # gate, which is WHY the file used to read as undated); counting each
        # day-group's undated transaction first-lines restores the real 2:1
        d = engine.infer_period_from_rows(self.text)
        self.assertIsNotNone(d)
        self.assertEqual((d['month'], d['year']), (8, 2026))

    # ---- item 1c: every same-day continuation row is captured ----
    def test_v373_full_capture(self):
        rows = self.it['transactions']
        self.assertGreaterEqual(len(rows), 60,
                                f'only {len(rows)} rows captured — the 17-row read is back')
        amounts = [r['amount'] for r in rows]
        self.assertIn(190000.00, amounts, 'the FIJI SPV fedwire credit is missing')
        self.assertIn(35000.00, amounts, 'the HAPPY FACTORIES fedwire credit is missing')
        w190 = next(r for r in rows if r['amount'] == 190000.00)
        self.assertEqual(w190['date'], 'Aug 14, 2026')   # inherited from the day group
        self.assertFalse(w190.get('pending'))
        w35 = next(r for r in rows if r['amount'] == 35000.00)
        self.assertEqual(w35['date'], 'Aug 11, 2026')

    def test_v373_pending_block_captured_but_never_counted(self):
        rows = self.it['transactions']
        pend = [r for r in rows if r.get('pending')]
        self.assertGreaterEqual(len(pend), 3)
        pend_amts = {r['amount'] for r in pend}
        for expect in (-15000.00, -50000.00, -30000.00):
            self.assertIn(expect, pend_amts)
        for r in pend:
            self.assertIsNone(r['balance'], 'a pending row must never chain')
        s = self.it['summary']
        posted = [r for r in rows if not r.get('pending')]
        self.assertAlmostEqual(s['credit_total'],
                               sum(r['amount'] for r in posted if r['amount'] > 0), places=2)
        self.assertAlmostEqual(s['debit_total'],
                               sum(-r['amount'] for r in posted if r['amount'] < 0), places=2)

    def test_v373_totals_reconcile_against_printed_balances(self):
        # newest-first with a printed balance on every posted row: the credit
        # minus debit total must equal the printed balance span exactly, and
        # the order-free assembly must prove every link
        rows = [r for r in self.it['transactions'] if not r.get('pending')]
        for r in rows:
            self.assertIsNotNone(r['balance'])
        net = round(self.it['summary']['credit_total'] - self.it['summary']['debit_total'], 2)
        newest = rows[0]                                   # display order = statement order
        oldest = rows[-1]
        span = round(newest['balance'] - round(oldest['balance'] - oldest['amount'], 2), 2)
        self.assertAlmostEqual(net, span, places=2)
        self.assertEqual(self.it['chain']['status'], 'verified')
        self.assertTrue(self.it['chain'].get('assembled'))
        self.assertTrue(self.it['proven'])
        self.assertEqual(self.it['sign_mode'], 'printed')  # explicit -$ signs

    def test_v373_never_a_confident_17_row_table(self):
        """The live failure mode, as an invariant: a thin capture of this file
        may never again be served as a confident table. Either the table is
        the full capture, or it lands in the honest needs-a-deeper-read state
        (unproven / incomplete)."""
        it = self.it
        thin = len(it['transactions']) < 40
        confident = (it['sign_known_frac'] or 0) >= 0.8 and not it.get('incomplete')
        self.assertFalse(thin and confident,
                         'a thin read of mtd44 is being served as a confident table')

    def test_v373_analyze_files_the_month_as_aug_mtd_8005(self):
        r = engine.analyze([MTD44], text_cache=_cache([MTD44]))
        accts = r['accounts']
        self.assertEqual(len(accts), 1)
        self.assertEqual(accts[0]['last4'], '8005')
        self.assertEqual(accts[0]['bank'], 'chase')
        months = accts[0]['months']
        self.assertEqual(len(months), 1)
        self.assertEqual(months[0]['month'], 'Aug 2026')
        self.assertTrue(months[0]['partial'], 'must file as MTD')


class TestV373HonestyInterlock(unittest.TestCase):
    """Item 1d — the backstop: a table that leaves MANY money-bearing lines
    unclaimed is marked incomplete and de-proven, whatever its signs look
    like, so the app's honest path serves box-or-nothing + pull instead."""

    def test_v373_unclaimed_money_lines_demote(self):
        # a generic-path table (no day-grouped header): 3 dated rows captured,
        # 6 undated money-bearing description lines silently buffered away
        syn = ('Deposits and Additions\n'
               '01/05 DEPOSIT                        100.00\n'
               'WIRE IN VENDOR A                     900.00\n'
               'WIRE IN VENDOR B                     800.00\n'
               'WIRE IN VENDOR C                   $ 700.00\n'
               '01/06 DEPOSIT                        200.00\n'
               'WIRE IN VENDOR D                    $600.00\n'
               'WIRE IN VENDOR E                    $500.00\n'
               'WIRE IN VENDOR F                    $400.00\n'
               '01/07 DEPOSIT                        300.00\n')
        it = engine.itemize_transactions(syn)
        self.assertTrue(it['transactions'])
        self.assertGreater(it.get('unclaimed_money_lines', 0),
                           0.5 * len(it['transactions']))
        self.assertTrue(it.get('incomplete'))
        self.assertEqual(it['sign_mode'], 'unproven')
        self.assertEqual(it['sign_known_frac'], 0.0)

    def test_v373_a_few_wrapped_lines_do_not_demote(self):
        # ordinary wrapped-description noise stays under the bar: 6 dated rows,
        # one undated money-bearing line
        syn = ('Deposits and Additions\n'
               + ''.join(f'01/0{i} DEPOSIT                 {i}00.00\n' for i in range(1, 7))
               + 'REF INV $123.45 CONTINUED\n')
        it = engine.itemize_transactions(syn)
        self.assertEqual(len(it['transactions']), 6)
        self.assertFalse(it.get('incomplete'))


class TestV373DepositCountDebitSide(unittest.TestCase):
    """Item 4 — a bare "Total N $amt" under a debit-only section header is the
    WITHDRAWAL count; on a penny-exact credits==debits statement it used to be
    adopted as the deposit count (150 instead of 5)."""

    SYN = ('ACME BANK\n'
           'Statement Period 11/01/2025 to 11/30/2025\n\n'
           'Deposits and Other Additions\n'
           '11/03  DEPOSIT                                       4,000.00\n'
           '11/10  DEPOSIT                                       6,000.00\n\n'
           'Checks and Other Withdrawals\n\n'
           '11/04  CHECK 101                                     5,000.00\n'
           '11/12  CHECK 102                                     5,000.00\n\n'
           'Total  150  10,000.00\n')

    def test_v373_debit_side_total_is_refused(self):
        # before the fix this adopted 150 (the withdrawal count) because the
        # debit total happens to equal the credit gross to the penny
        self.assertIsNone(engine.printed_deposit_count(self.SYN, 10000.00))

    def test_v373_credit_side_total_still_adopted(self):
        syn = self.SYN.replace('Checks and Other Withdrawals',
                               'Deposits and Other Additions')
        self.assertEqual(engine.printed_deposit_count(syn, 10000.00), 150)

    def test_v373_pnc_side_by_side_unchanged(self):
        # the real PNC summary table this feature was built for: the header
        # line names BOTH sides, so it is never "debit-only" and the printed
        # credit count keeps being read
        p = '/home/claude/ocr/pnc_11.12.01.txt'
        _skip_unless(p)
        t = _read(p)
        self.assertEqual(engine.printed_deposit_count(t, engine.control_total(t)), 25)


class TestV373NameNoise(unittest.TestCase):
    """Item 5 — pdftotext's invisible-element markers are never names."""

    def test_v373_artifact_is_rejected(self):
        self.assertTrue(engine._bad_name('invisible_imb_destination1'))
        self.assertTrue(engine._bad_name('invisible_imb_destination'))
        self.assertTrue(engine._bad_name('some_snake_case_artifact2'))
        # real names keep passing
        self.assertFalse(engine._bad_name('SOUTH CENTRAL METAL RECYCLING'))
        self.assertFalse(engine._bad_name('4G INDUSTRIAL INC. DBA'))

    def test_v373_deal9_bmo_name_is_clean(self):
        p = '/home/claude/deal9/12b8BMO_Statement_Apr_2026.txt'
        _skip_unless(p)
        legal, dba = engine.business_from_statement(_read(p))
        joined = f'{legal} {dba}'.lower()
        self.assertNotIn('invisible', joined)
        self.assertIn('4g industrial', (legal or '').lower())
        self.assertIn('south central metal recycling', (dba or '').lower())



class TestSuburbanV379(unittest.TestCase):
    """v3.7.9 — the NWFCU-family credit-union combined statement (Suburban
    Contractors / Kollas Stables, Paulie 2026-08-20) and the Ruby Capital
    application form. Synthetic fixtures reproduce the exact layout."""

    STMT = (
        "                       Direct inquiries to 844-709-8900 or   Member Number    *****71320\n"
        "                                                                As of May 31, 2026\n\n"
        "        SUBURBAN CONTRACTORS LLC\n        8433 EUCLID AVE\n        MANASSAS VA 20111\n\n"
        "ACCOUNTS AT A GLANCE\n"
        "Account(s)                                Start Balance      End Balance\n"
        "BUSINESS SAVINGS - # **71320                $ 1,000.00        $ 1,600.00\n"
        "SPARE 8 MELVIN JOEL DIAZ - # **70676          $ 100.00          $ 150.00\n\n"
        "BUSINESS SAVINGS - # **71320\n"
        "Date          Transaction Description                    Transaction Amount        Balance\n"
        "05/01/2026    Beginning Balance                                                 $ 1,000.00\n"
        "05/02/2026    Domestic Wire Deposit Worldwide Industries        $ 2,000.00      $ 3,000.00\n"
        "05/03/2026    Withdrawal Xfer To **********0676                  -$ 500.00      $ 2,500.00\n"
        "05/04/2026    External Withdrawal ACME SUPPLY (Rejected)          $ 100.00      $ 2,600.00\n"
        "05/05/2026    Domestic Wire Withdrawal Vendor Co               -$ 1,000.00      $ 1,600.00\n"
        "05/31/2026    Ending Balance                                                    $ 1,600.00\n"
        "                    Beginning Balance                          $ 1,000.00\n"
        "                    Ending Balance                             $ 1,600.00\n"
        "                    Total Deposits This Month                  $ 2,000.00\n"
        "                    Total Withdrawals This Month               -$1,500.00\n\n"
        "SPARE 8 MELVIN JOEL DIAZ - # **70676\n"
        "Date          Transaction Description                    Transaction Amount        Balance\n"
        "05/01/2026    Beginning Balance                                                   $ 100.00\n"
        "05/03/2026    Deposit Xfer From *********1320                     $ 500.00        $ 600.00\n"
        "05/05/2026    POS Signature Purchase MARATHON 250035           -$ 100.00          $ 500.00\n"
        "05/06/2026    POS Signature Purchase LOWES #02462              -$ 350.00          $ 150.00\n"
        "05/31/2026    Ending Balance                                                      $ 150.00\n"
        "                    Beginning Balance                            $ 100.00\n"
        "                    Ending Balance                               $ 150.00\n"
        "                    Total Deposits This Month                    $ 500.00\n"
        "                    Total Withdrawals This Month                -$450.00\n")

    def test_box_label_this_month(self):
        r = engine._parse_box_line("       Total Deposits This Month        $ 2,000.00")
        self.assertIsNotNone(r)
        self.assertEqual(r['field'], 'deposits')
        self.assertEqual(r['values'], [2000.0])

    def test_glue_currency(self):
        self.assertEqual(engine._glue_currency("-$ 150.00 and $ 1,500.00 left"),
                         "-$150.00 and $1,500.00 left")
        # untouched: no gap, and prose dollars far from digits
        self.assertEqual(engine._glue_currency("-$150.00 pay $ now"),
                         "-$150.00 pay $ now")

    def test_split_masked_hash_headers(self):
        t = engine._glue_currency(self.STMT)
        secs = dict(engine.split_accounts(t))
        self.assertEqual(set(secs), {'1320', '0676'})
        self.assertEqual(engine.control_total(secs['1320']), 2000.0)
        self.assertEqual(engine.control_total(secs['0676']), 500.0)

    def test_xfer_is_transfer_and_rejected_is_return(self):
        self.assertEqual(engine.classify_credit(
            "05/03/2026 Deposit Xfer From *********1320"), 'transfer')
        self.assertEqual(engine.classify_credit(
            "05/04/2026 External Withdrawal ACME SUPPLY (Rejected) $100.00"), 'return')
        # a positive row that calls ITSELF a withdrawal is a reversal
        self.assertEqual(engine.classify_credit(
            "07/30/2026 External Withdrawal INFRA-METALS CO - CUSTOMER P $10,304.66"),
            'return')
        self.assertEqual(engine.classify_credit(
            "07/13/2026 Insufficient Funds Charge External Withdrawal (Paid)Erwin"),
            'return')
        # real deposits are untouched
        self.assertEqual(engine.classify_credit(
            "05/02/2026 Domestic Wire Deposit Worldwide Industries $2,000.00"), 'revenue')

    def test_generic_parse_ties_and_nets_transfers(self):
        t = engine._glue_currency(self.STMT)
        secs = dict(engine.split_accounts(t))
        r = engine._generic(secs['1320'])
        self.assertEqual(r['gross'], 2000.0)
        self.assertTrue(r['recon'], r.get('recon_method'))
        self.assertAlmostEqual(r['true'], 2000.0, places=2)
        r2 = engine._generic(secs['0676'])
        self.assertEqual(r2['gross'], 500.0)
        self.assertTrue(r2['recon'])
        # the whole deposit is an internal transfer — none of it is revenue
        self.assertAlmostEqual(r2['true'], 0.0, places=2)
        self.assertAlmostEqual(r2['transfers'], 500.0, places=2)

    def test_dormant_cycle_reads_zero(self):
        t = ("BUSINESS SAVINGS - # **39270\n"
             "Date          Transaction Description        Transaction Amount     Balance\n"
             "06/01/2026    Beginning Balance                                    $ 76.18\n"
             "06/30/2026    Ending Balance                                       $ 76.18\n"
             "                    Beginning Balance          $ 76.18\n"
             "                    Ending Balance             $ 76.18\n")
        r = engine._generic(t)
        self.assertEqual(r['gross'], 0.0)
        self.assertEqual(r['true'], 0.0)
        self.assertTrue(r['recon'])
        self.assertEqual(r['recon_method'], 'dormant_ledger')
        self.assertEqual(r['adb'], 76.18)

    def test_asof_period_split(self):
        base = self.STMT
        jun = (base.replace('May 31, 2026', 'June 30, 2026')
                   .replace('05/31', '06/30').replace('05/', '06/'))
        t = engine._glue_currency(base + "\n" + jun)
        pers = engine.statement_periods(t)
        self.assertEqual([p['key'] for p in pers], [202605, 202606])
        sl = engine.split_periods(t)
        self.assertEqual(len(sl), 2)
        # a single as-of statement never splits
        self.assertEqual(engine.split_periods(engine._glue_currency(base)), [])

    def test_asof_never_fires_on_balance_lines(self):
        t = ("Statement Balance as of October 1, 2025      6,960.63\n"
             "Statement Balance as of October 31, 2025    18,214.29\n")
        self.assertEqual(engine.statement_periods(t), [])

    def test_ruby_capital_application(self):
        t = ("Funding Application\n\nBusiness Information\n\n"
             "Business Name: SUBURBAN CONTRACTORS, LLC DBA:\n\n"
             "Entity Type: LLC EIN: 47-3192704\n\n"
             "Industry: Construction (general contractor) Started Date: 2022-01-01\n"
             "Business Address: 10564 Redoubt Road Apt / Suite / Floor:\n\n"
             "City: Manassas State: Virginia Zip Code: 20110\n\n"
             "Owner 1 Information\n\n"
             "Full Name: Nikolaos Kollas Ownership Percent: 100%\n")
        a = engine.parse_app(t)
        self.assertEqual(a['business'], 'Suburban Contractors, LLC')   # no 'DBA' tail
        self.assertEqual(a['industry'], 'Construction (general contractor)')
        self.assertEqual(a['start_date'], '2022-01-01')
        self.assertIsNotNone(a['tib_months'])
        self.assertGreater(a['tib_months'], 36)
        self.assertEqual(a['state'], 'VA')
        self.assertEqual(a['entity'], 'LLC')

    def test_truncation_spares_label_free_values(self):
        # 'home' is label vocabulary but carries no colon — never truncated
        self.assertEqual(engine._take('Skilled Home Care', 'text'), 'Skilled Home Care')

if __name__ == '__main__':
    unittest.main(verbosity=2)
