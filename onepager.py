"""
Underwriter one-pager: a single branded PDF page of the deal read, built from a
stored submission - ready to attach to a lender submission email.
"""
import io, datetime
from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch
from reportlab.lib.colors import HexColor
from reportlab.lib import colors
from reportlab.platypus import (SimpleDocTemplate, Table, TableStyle, Paragraph,
                                Spacer, HRFlowable)
from reportlab.lib.styles import ParagraphStyle

NAVY = HexColor('#111a2e')
ACCENT = HexColor('#4f7cff')
GREEN = HexColor('#1d9e6f')
AMBER = HexColor('#b98a1d')
RED = HexColor('#c0392b')
MUTED = HexColor('#5a6478')
LINE = HexColor('#d8dce6')

S_TITLE = ParagraphStyle('t', fontName='Helvetica-Bold', fontSize=17, textColor=NAVY)
S_SUB = ParagraphStyle('s', fontName='Helvetica', fontSize=9, textColor=MUTED)
S_H = ParagraphStyle('h', fontName='Helvetica-Bold', fontSize=10.5, textColor=NAVY,
                     spaceBefore=10, spaceAfter=4)
S_TXT = ParagraphStyle('x', fontName='Helvetica', fontSize=8.5, textColor=NAVY, leading=11.5)
S_FLAG = ParagraphStyle('f', fontName='Helvetica', fontSize=8.5, textColor=MUTED, leading=11.5)

def _money(v):
    return '—' if v is None else '${:,.0f}'.format(v)

def _tib(m):
    return '—' if m is None else f'{int(m)//12}y {int(m)%12}m'

def build(result):
    """result: the stored submission dict (engine output + matches). Returns PDF bytes."""
    app = result.get('application') or {}
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter,
                            leftMargin=0.65*inch, rightMargin=0.65*inch,
                            topMargin=0.55*inch, bottomMargin=0.5*inch)
    el = []

    # ---- header ----
    biz = app.get('business') or '(no application on file)'
    hdr = Table([[Paragraph('<font color="#4f7cff"><b>GOTHAM CAPITAL FUNDING</b></font>  ·  Deal One-Pager', S_SUB),
                  Paragraph(datetime.date.today().strftime('%B %d, %Y'), S_SUB)]],
                colWidths=[5.2*inch, 2.0*inch])
    hdr.setStyle(TableStyle([('ALIGN', (1, 0), (1, 0), 'RIGHT'),
                             ('LEFTPADDING', (0, 0), (-1, -1), 0),
                             ('RIGHTPADDING', (0, 0), (-1, -1), 0)]))
    el += [hdr, Spacer(1, 2), Paragraph(biz, S_TITLE),
           Spacer(1, 6), HRFlowable(width='100%', color=ACCENT, thickness=1.6), Spacer(1, 8)]

    # ---- deal profile grid ----
    dp = result.get('deal_profile') or {}
    S_VAL = ParagraphStyle('v', fontName='Helvetica-Bold', fontSize=10.5, textColor=NAVY, leading=12)
    prof = [['FICO', 'Time in business', 'Industry', 'State', 'Position', 'Requested'],
            [str(app.get('fico') or '—'), _tib(app.get('tib_months')),
             Paragraph(str(app.get('industry') or '—'), S_VAL), str(app.get('state') or '—'),
             str(dp.get('position') or '—'), _money(app.get('requested'))]]
    t = Table(prof, colWidths=[0.75*inch, 1.15*inch, 2.35*inch, 0.65*inch, 0.85*inch, 1.15*inch])
    t.setStyle(TableStyle([
        ('FONT', (0, 0), (-1, 0), 'Helvetica', 7), ('TEXTCOLOR', (0, 0), (-1, 0), MUTED),
        ('FONT', (0, 1), (-1, 1), 'Helvetica-Bold', 10.5), ('TEXTCOLOR', (0, 1), (-1, 1), NAVY),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 1), ('LEFTPADDING', (0, 0), (-1, -1), 0)]))
    el += [t, Spacer(1, 4)]

    gross_avg = (result.get('avg_gross_revenue') if result.get('avg_gross_revenue') is not None
                 else result.get('avg_true_revenue'))
    stats = [['Avg monthly revenue', 'Avg daily balance', 'Negative days (max)', 'NSFs (avg)', 'Reconciliation'],
             [_money(gross_avg), _money(result.get('avg_daily_balance')),
              str(result.get('max_negative_days') if result.get('max_negative_days') is not None else '—'),
              (str(round(result['avg_nsf'])) if result.get('avg_nsf') is not None else '—'),
              {'reconciled': 'TIED OUT', 'unreconciled': 'REVIEW', 'no_statements': '—'}.get(
                  result.get('reconciliation_status'), '—')]]
    t = Table(stats, colWidths=[1.44*inch]*5)
    recon_color = GREEN if result.get('reconciliation_status') == 'reconciled' else AMBER
    t.setStyle(TableStyle([
        ('FONT', (0, 0), (-1, 0), 'Helvetica', 7), ('TEXTCOLOR', (0, 0), (-1, 0), MUTED),
        ('FONT', (0, 1), (-1, 1), 'Helvetica-Bold', 10.5), ('TEXTCOLOR', (0, 1), (-1, 1), NAVY),
        ('TEXTCOLOR', (0, 1), (0, 1), GREEN), ('TEXTCOLOR', (4, 1), (4, 1), recon_color),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 1), ('LEFTPADDING', (0, 0), (-1, -1), 0)]))
    el += [t, Spacer(1, 2)]

    # ---- revenue table (period x account + combined) ----
    # v2.6.0: cells are the bank's PRINTED monthly totals (falling back to our
    # line-by-line sum, then net) — the number the industry quotes; netting is
    # itemized in the flags below.
    def _gval(m):
        if m.get('gross') is not None:
            return m['gross']
        if m.get('recon_sum') is not None:
            return m['recon_sum']
        return m.get('true')
    accts = result.get('accounts') or []
    if accts:
        el.append(Paragraph('Monthly Deposits by Account', S_H))
        periods = sorted({m['period_key'] for a in accts for m in a['months']})
        plabel = {m['period_key']: m['month'] for a in accts for m in a['months']}
        head = ['Period'] + [f"••{a.get('last4') or '?'} ({a.get('bank') or '?'})" for a in accts] + \
               (['Combined'] if len(accts) > 1 else [])
        rows = [head]
        partial_combined = False
        for pk in periods:
            row, vals, held = [plabel.get(pk, pk)], [], False
            for a in accts:
                mo = next((m for m in a['months'] if m['period_key'] == pk), None)
                v = _gval(mo) if mo else None
                row.append(_money(v) + (' *' if mo and mo.get('partial') else ''))
                if v is None:
                    # either this account has no statement for the period, or
                    # the engine could not stand behind the month and blanked
                    # it. Both mean the combined total is not the whole month.
                    held = held or bool(mo)
                else:
                    vals.append(v)
            if len(accts) > 1:
                # v3.7.0: a month with nothing publishable prints a DASH, never
                # $0. This is a rep-facing document that goes to a lender under
                # our name — an invented $0 month reads as a dead month and
                # kills the deal, and it is a number no bank ever printed.
                if not vals:
                    row.append('—')
                else:
                    partial_combined = partial_combined or held
                    row.append(_money(sum(vals)) + (' †' if held else ''))
            rows.append(row)
        def _gavg(a):
            vals = [g for g in (_gval(m) for m in a['months'] if not m.get('partial')) if g is not None]
            return (sum(vals) / len(vals)) if vals else None
        avg = ['Average'] + [_money(a.get('avg_gross') if a.get('avg_gross') is not None else _gavg(a))
                             for a in accts] + \
              ([_money(gross_avg)] if len(accts) > 1 else [])
        rows.append(avg)
        w = 6.9 / (len(head))
        t = Table(rows, colWidths=[w*inch]*len(head))
        t.setStyle(TableStyle([
            ('FONT', (0, 0), (-1, 0), 'Helvetica-Bold', 7.5), ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('BACKGROUND', (0, 0), (-1, 0), NAVY),
            ('FONT', (0, 1), (-1, -1), 'Helvetica', 8.5),
            ('FONT', (0, -1), (-1, -1), 'Helvetica-Bold', 8.5),
            ('LINEBELOW', (0, 0), (-1, -2), 0.4, LINE),
            ('LINEABOVE', (0, -1), (-1, -1), 0.8, ACCENT),
            ('ALIGN', (1, 0), (-1, -1), 'RIGHT'),
            ('TOPPADDING', (0, 0), (-1, -1), 3.5), ('BOTTOMPADDING', (0, 0), (-1, -1), 3.5)]))
        note = ('* month-to-date / partial period (excluded from averages). '
                'Figures are the bank\'s printed monthly deposit totals; '
                'internal transfers are itemized in the flags below. '
                'A dash (—) is a month this statement does not prove — it is not zero.')
        if partial_combined:
            note += (' † combined total omits an account whose month could not be '
                     'proven, so it is a floor, not the full month.')
        el += [t, Paragraph(note, S_FLAG)]

    # ---- flags ----
    flags = []
    st = result.get('reconciliation_status')
    _ngap = len([g for g in (result.get('revenue_gaps') or []) if isinstance(g, dict)])
    if st == 'reconciled' and not _ngap:
        flags.append('Every statement ties to its bank\'s printed totals.')
    elif st == 'reconciled':
        # never claim a clean sweep on a page that also prints dashes
        flags.append(f'Every statement that reconciled ties to its bank\'s printed '
                     f'totals; {_ngap} month(s) below could not be stood behind.')
    else:
        _nun = len(result.get('unreconciled_files') or [])
        # v3.7.3 item 7 — "0 statements did not fully reconcile" is a sentence
        # that only confuses the lender reading it; say nothing when zero
        if _nun:
            flags.append(f'{_nun} statement{"" if _nun == 1 else "s"} did not fully '
                         f'reconcile — see notes.')
    adv = result.get('existing_advances') or {}
    if adv.get('named') or adv.get('recurring_debits'):
        nm = ', '.join(adv.get('named') or []) or 'unnamed'
        rec = ', '.join(f"${r['amount']:,.0f}x{r['occurrences']}" for r in (adv.get('recurring_debits') or [])[:3])
        flags.append(f'Existing advance signals: {nm}{(" · recurring debits " + rec) if rec else ""}'
                     f'{" (confirmed)" if adv.get("confirmed") else ""}')
    madv = (result.get('deal_profile') or {}).get('advances') or []
    if madv:
        parts = []
        for r in madv:
            fr = {'daily': 'day', 'weekly': 'wk', 'monthly': 'mo'}.get(r.get('frequency'), 'wk')
            s = r.get('funder') or 'unnamed'
            if r.get('payment'):
                s += f" ${float(r['payment']):,.0f}/{fr}"
            if r.get('balance'):
                try:
                    s += f" (bal ~${float(r['balance']):,.0f})"
                except (TypeError, ValueError):
                    pass
            parts.append(s)
        flags.append('Open advances (rep-confirmed): ' + ', '.join(parts))
    ttr = (result.get('total_internal_transfers')
           if result.get('total_internal_transfers') is not None
           else round(sum(m.get('transfers') or 0 for a in accts for m in a['months']), 2))
    if ttr:
        _net = result.get('avg_true_revenue')
        flags.append(f'{_money(ttr)} of the deposits were transfers between the business\'s own accounts'
                     + (f' — revenue after netting ≈ {_money(_net)}/mo.' if _net is not None
                        else ' — the netted monthly figure is not published because the '
                             'months behind it are not fully proven.'))
    wd = result.get('wires_detail') or []
    for w in [x for x in wd if x.get('funder')][:4]:
        flags.append(f"{(w.get('funder') or '').title()} sent {_money(w.get('amount'))}"
                     f"{(' on ' + w['date']) if w.get('date') else ''} — reads like an advance being funded.")
    ow = [x for x in wd if not x.get('funder')]
    if ow:
        flags.append('Incoming wires/direct credits: ' + ', '.join(
            f"{w.get('name') or 'unknown'} {_money(w.get('amount'))}{(' on ' + w['date']) if w.get('date') else ''}"
            for w in ow[:4]) + (f' (+{len(ow)-4} more)' if len(ow) > 4 else '') + '.')
    wires = sum(m.get('wires') or 0 for a in accts for m in a['months'])
    if wires and not wd:
        flags.append(f'{_money(wires)} of revenue arrived as incoming third-party wires (broken out above).')
    for c in result.get('coverage_warnings') or []:
        # v3.7.3 item 2 — an entry with EMPTY missing_periods is the sweep-
        # exclusion note, not a coverage gap: print its own note text (it says
        # exactly what the statement shows), never "missing — understated"
        if c.get('missing_periods'):
            flags.append(f'Account ••{c.get("account")} missing {", ".join(c.get("missing_periods") or [])} — revenue understated.')
        elif c.get('note'):
            flags.append(f'Account ••{c.get("account")}: {c.get("note")}')
    if result.get('missing_accounts'):
        flags.append('Transfers reference unprovided account(s): ' +
                     ', '.join('••' + x for x in result['missing_accounts']))
    if result.get('matching_skipped') == 'no_application':
        flags.append('No application provided — lender matching not run.')
    # v3.7.0: every dash in the table above needs a reason on the page. The
    # screen shows these as "needs a look" with a Pull Transactions link; the
    # PDF cannot link, so it names the months and says what would settle them.
    gaps = [g for g in (result.get('revenue_gaps') or []) if isinstance(g, dict)]
    if gaps:
        def _gwhere(g):
            per = g.get('period')
            per = str(per) if per not in (None, '', 'all') else 'unknown period'
            return f"••{g.get('account') or '?'} {per}"
        shown = ', '.join(_gwhere(g) for g in gaps[:6])
        more = f' (+{len(gaps) - 6} more)' if len(gaps) > 6 else ''
        needs = sorted({str(g.get('needs')) for g in gaps if g.get('needs')})
        flags.append(f'{len(gaps)} month(s) are NOT in the averages above and print as '
                     f'a dash, not zero: {shown}{more}. '
                     + (f'Resolve by: {"; ".join(needs)}. ' if needs else '')
                     + 'Reason(s): '
                     + '; '.join(sorted({str(g.get("reason")) for g in gaps if g.get("reason")})[:3])
                     + '.')
    if result.get('avg_gross_revenue') is None and result.get('avg_true_revenue') is None:
        flags.append('No average monthly revenue is published for this deal — the '
                     'statements on file do not prove one. Any revenue figure quoted '
                     'elsewhere for this file did not come from these statements.')
    el.append(Paragraph('Flags & Signals', S_H))
    for f in flags:
        el.append(Paragraph('•  ' + f, S_TXT))

    # ---- lender matches summary ----
    m = result.get('matches')
    if m:
        c = m.get('counts') or {}
        el.append(Paragraph('Lender Match Summary', S_H))
        el.append(Paragraph(
            f'<b><font color="#1d9e6f">{c.get("qualifies", 0)} qualify</font></b> · '
            f'{c.get("worth_submitting", 0)} worth submitting · {c.get("hail_mary", 0)} hail mary · '
            f'{c.get("declined", 0)} declined', S_TXT))
        top = ', '.join(r['lender'] for r in (m.get('qualifies') or [])[:12])
        if top:
            el.append(Paragraph('Top qualified: ' + top + ('…' if c.get('qualifies', 0) > 12 else ''), S_FLAG))

    _mia = result.get('months_in_average')
    _basis = (f'{_mia} backed period(s)' if _mia else 'no backed period — averages withheld')
    el += [Spacer(1, 10), HRFlowable(width='100%', color=LINE, thickness=0.7), Spacer(1, 3),
           Paragraph(f'Submission #{result.get("submission_id", "—")} · v{result.get("engine_version", "?")} · '
                     f'{result.get("statement_count", 0)} statements · averages over {_basis} · '
                     'Generated by Deal Matcher', S_FLAG)]
    doc.build(el)
    return buf.getvalue()
