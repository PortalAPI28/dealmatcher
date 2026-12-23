#!/usr/bin/env python3
"""
The deal page (3.9.0): turns one stored deal into the single sheet on screen.

build(deal, groups, lenders, answers, marks) -> plain dict the page draws as is.

Nothing here reads a PDF or writes to the database. The engine copies what the
statements print; this file applies Paulie's own rules, works out what still
needs a person's eye, and puts the lenders in order. Every wording a person sees
on the sheet lives here, so it can be tested without a browser.

PAULIE'S RULES (his words, Dec 22 2026):
  * under $25,000 a month is a stop
  * trucking and real estate are stops
  * open six months or less is a stop; 6 to 12 months: send if the rest is clean
  * an online-only bank: ask him first
  * judgments, past defaults and background are not in the statements, so the
    rep still checks those
"""
import re
import matcher

MIN_REVENUE = 25000
MIN_MONTHS_OPEN = 6           # a stop at this many full months or fewer
YOUNG_UNTIL = 12
BEST = 5

MONTHS = ['', 'January', 'February', 'March', 'April', 'May', 'June', 'July',
          'August', 'September', 'October', 'November', 'December']

STOP_INDUSTRY = (
    ('Trucking', re.compile(r'(?i)\b(truck(?:ing|er|s)?|freight|haul(?:ing|age|er)?|drayage|'
                            r'motor carrier|owner[- ]operator|semi[- ]?trailer)\b')),
    ('Real estate', re.compile(r'(?i)\b(real estate|realt(?:y|or)s?|house flip\w*|fix (?:and|&) flip)\b')))
MAYBE_INDUSTRY = (
    ('trucking', re.compile(r'(?i)\b(logistics|transport(?:ation)?|courier|carrier|dispatch\w*|moving)\b')),
    ('real estate', re.compile(r'(?i)\b(property (?:management|manager)|brokerage|land develop\w*|leasing)\b')))
# a towing yard or a truck repair shop is not a trucking company
NOT_TRUCKING = re.compile(r'(?i)\b(truck (?:repair|parts|wash|stop|dealer|sales|accessor\w*)|food truck)\b')

_ADVANCEY = re.compile(r'(?i)\b(advance|funding|capital|financ\w*|lend\w*|mca|merchant cash)\b')
_NOT_ADVANCE = re.compile(
    r'(?i)\b(capital ?one|insur\w*|crcardpmt|credit ?crd|payroll|leas(?:e|ing)|mortgage|sba|eidl|'
    r'auto financ\w*|toyota|honda|ford|tax|utility|irs|wire transfer to|transfer (?:from|to))\b')

def money(n):
    n = float(n or 0)
    return ('-' if n < 0 else '') + '${:,.0f}'.format(abs(round(n)))

def cents(n):
    n = float(n or 0)
    s = '${:,.2f}'.format(abs(n))
    return ('-' if n < 0 else '') + (s[:-3] if s.endswith('.00') else s)

def ordinal(n):
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"

def period_name(pk, year=False):
    try:
        y, m = divmod(int(pk), 100)
        return MONTHS[m] + (f' {y}' if year else '')
    except Exception:
        return 'An undated month'

def open_for(months):
    if months is None:
        return None
    y, m = divmod(int(months), 12)
    parts = ([f"{y} year{'s' if y != 1 else ''}"] if y else []) + \
            ([f"{m} month{'s' if m != 1 else ''}"] if m or not y else [])
    return ' '.join(parts)

def join(xs):
    xs = [str(x) for x in xs]
    return xs[0] if len(xs) == 1 else ', '.join(xs[:-1]) + ' and ' + xs[-1] if xs else ''

def tidy(name):
    """'Panther Rock Capital Llc' -> 'Panther Rock Capital LLC'"""
    s = re.sub(r'\b(Llc|Lp|Llp|Usa|Na|Sq|Ii|Iii|Mcaf|Mca|Cfg)\b', lambda m: m.group(1).upper(), str(name or ''))
    return re.sub(r'(?<=\w )(Of|And|The|For)\b', lambda m: m.group(1).lower(), s).strip()

def clean_payee(name):
    """'WEEKLY SQ ADVANCE Date Page 5 of 14 ACCOUNT #' -> 'Weekly SQ Advance'"""
    s = re.split(r'(?i)\s+(?:date page|id #|id trace|trace\b|id\b|des:|account #)', str(name or ''))[0]
    s = re.sub(r'(?i)^(?:business to business ach debit\s*-\s*|payment\s+|debits?\s+|ach\s+|purchase\s+)', '', s)
    s = re.sub(r'(?:\s+(?:PPD|CCD|WEB|CTX|TEL))+$', '', re.sub(r'\s+', ' ', s)).strip(' -#*,.')
    if s and (s == s.upper() or s == s.lower()):
        s = ' '.join(w if len(w) <= 3 and w.isupper() and w not in ('THE', 'AND') else w.capitalize()
                     for w in s.split())
    return tidy(s)[:48] or 'Unnamed payee'

_PER = {'daily': 'a day', 'weekly': 'a week', 'biweekly': 'every two weeks',
        'monthly': 'a month', 'irregular': 'each time'}

def credit_key(c):
    return f"credit:{c.get('period')}:{c.get('date')}:{c.get('amount')}"

def _num(v):
    try:
        return float(str(v).replace('$', '').replace(',', ''))
    except (TypeError, ValueError):
        return None

# ------------------------------- advances -------------------------------------
def _advances(groups, marks, latest_full):
    """-> (advances on the books, pulls to ask about, other steady pulls)"""
    merged = {}
    for g in groups or []:
        if not isinstance(g, dict) or g.get('key') == '__checks__':
            continue
        nm = clean_payee(g.get('funder') or g.get('name'))
        h = merged.setdefault(nm.lower(), dict(name=nm, keys=[], n=0, amounts=[], freq=None,
                                               last=0, funder=False, mark=None, months={}, steady=None))
        h['keys'].append(g.get('key'))
        h['n'] += g.get('occurrences') or 0
        if g.get('avg_amount'):
            h['amounts'].append((g.get('occurrences') or 1, g['avg_amount']))
        for pk, e in (g.get('months') or {}).items():
            h['months'][pk] = h['months'].get(pk, 0) + (e.get('count') or 0)
            h['last'] = max(h['last'], int(pk))
        h['funder'] = h['funder'] or bool(g.get('funder'))
        if g.get('cadence') and g.get('usual_amount'):
            h['steady'] = (g['cadence'], g['usual_amount'])
        h['mark'] = h['mark'] or marks.get(g.get('key'))
    on, ask, steady = [], [], []
    for h in merged.values():
        mx = max(h['months'].values() or [0])
        h['freq'] = ('daily' if mx >= 12 else 'weekly' if mx >= 3 else 'biweekly' if mx == 2
                     else 'monthly' if len(h['months']) >= 2 else 'irregular')
        h['amount'] = max(h['amounts'])[1] if h['amounts'] else None
        h['active'] = bool(not latest_full or h['last'] >= latest_full)
        h['pays'] = (f"{cents(h['amount'])} {_PER[h['freq']]}" if h['amount']
                     else f"{h['n']} payments, amounts vary")
        if h['mark'] in ('not_mca', 'dismiss'):
            continue
        if h['mark'] == 'mca' or h['funder']:
            on.append(h)
        elif (_ADVANCEY.search(h['name']) and not _NOT_ADVANCE.search(h['name'])
              and h['n'] >= 3 and (h['amount'] or 0) >= 100):
            ask.append(h)
        elif (h['steady'] and h['active'] and h['steady'][1] >= 100
              and not _NOT_ADVANCE.search(h['name'])):
            # the same amount every week or every day, to a name nobody knows:
            # listed, so an advance under an odd name is never silent
            h['pays'] = f"{cents(h['steady'][1])} {_PER[h['steady'][0]]}"
            steady.append(h)
    on.sort(key=lambda h: (not h['active'], -(h['amount'] or 0)))
    steady.sort(key=lambda h: -h['steady'][1])
    return on, ask, steady[:5]

_PLAIN = {'the', 'and', 'llc', 'inc', 'corp', 'ltd', 'capital', 'funding', 'financial', 'group',
          'business', 'services', 'service', 'company', 'bank', 'advance', 'merchant', 'cash'}

def _paid_back(credit, on):
    """The advance on the books that this credit came from, or None: the same
    name put money in and is taking steady payments out."""
    words = {w for w in re.findall(r'[a-z]{4,}', str(credit.get('name') or '').lower()) if w not in _PLAIN}
    for h in on:
        if h['active'] and words & set(re.findall(r'[a-z]{4,}', h['name'].lower())):
            return h
    return None

# ------------------------------- lenders --------------------------------------
def _lender_row(r):
    c = r.get('checks') or {}
    best = next((p for p in r.get('products') or [] if p.get('product') == r.get('best_product')
                 and p.get('bucket') == r.get('bucket')), (r.get('products') or [{}])[0])
    met = sum(1 for v in c.values() if v.get('status') == 'pass')
    said = sum(1 for v in c.values() if v.get('status') not in ('n/a', None))
    cap = best.get('max_funding')
    bits = []
    if cap:
        bits.append(f'Up to {money(cap)}')
    need = (c.get('Revenue') or {}).get('required')
    if need:
        bits.append(f'wants {money(need)} a month')
    fico = (c.get('FICO') or {}).get('required')
    if fico:
        bits.append(f'credit from {fico}')
    why = ', '.join(bits)
    return dict(name=r['lender'], met=met, said=said, cap=cap or 0,
                why=(why[0].upper() + why[1:] + '.') if why else 'Its guide states no limits.',
                emails=r.get('submission_emails') or [],
                extra_docs=any('Restricted industry' in n for n in r.get('notes') or []),
                misses=[_miss_line(m) for m in r.get('misses') or []])

def _miss_line(m):
    k, need, have = m.get('criterion'), m.get('required'), m.get('actual')
    if k == 'FICO':
        return f'wants credit from {need}, and this is {have}'
    if k == 'Monthly revenue':
        return f'wants {money(need)} a month, and this is {money(have)}'
    if k == 'State':
        return f"doesn't fund in {have}"
    if k == 'Negative days':
        return f"allows {str(need).replace('max ', '')} negative days a month, and the worst month has {have}"
    if k == 'NSFs':
        return f"allows {str(need).replace('max ', '')} returned payments a month, and this has {have}"
    if k == 'Deposits/month':
        return f'wants {need} deposits a month, and this has {have}'
    if k == 'Funding size':
        lo = str(need).startswith('min')
        return f"{'starts at' if lo else 'stops at'} {str(need)[4:]}, and this asks for {money(have)}"
    if k == 'Position':
        lo, _, hi = str(need).replace('positions ', '').partition('-')
        takes = (f'takes {ordinal(int(lo))} position only' if lo == hi or not hi
                 else f'takes {ordinal(int(lo))} position and later' if int(hi) >= 12
                 else f'takes {ordinal(int(lo))} to {ordinal(int(hi))} position')
        return f"{takes}, and this would be {ordinal(have)}"
    if k == 'Industry':
        return 'may not take this industry, so ask first'
    return str(m.get('detail') or k)

def rank_lenders(match):
    """Most of its own rules met first, then the highest funding limit."""
    key = lambda r: (-r['met'], -r['cap'], r['name'].lower())
    fit = sorted((_lender_row(r) for r in match.get('qualifies') or []), key=key)
    close = sorted((_lender_row(r) for r in match.get('worth_submitting') or [] if r.get('misses')),
                   key=lambda r: (len(r['misses']),) + key(r))
    return fit, close

# -------------------------------- the sheet -----------------------------------
_TIER_NOTE = {
    'printed_tieout': "The deposit lines add up to the bank's printed total.",
    'printed_box_confirmed': "This is the bank's printed total, and its opening and closing balances agree with it.",
    'printed': "This is the bank's printed total. The deposit lines weren't matched to it one by one.",
    'box_reconciled': "Added up from the deposit lines, and the statement's own summary agrees.",
    'proven_itemization': 'Added up from the deposit lines, because the bank prints no total.'}

def build(deal, groups=None, lenders=None, answers=None, marks=None, current_engine=None):
    app = deal.get('application') or {}
    ans = dict(answers or {})
    accounts = deal.get('accounts') or []
    shas = {f.get('filename'): f.get('sha256') for f in deal.get('files') or []}
    has_pdf = {f.get('filename'): bool(f.get('pdf')) for f in deal.get('files') or []}
    todo = []

    # ---- which accounts count ----
    pick = ans.get('entity')
    conflict = bool(deal.get('account_conflict'))
    sweep = {a.get('account_key') for a in accounts if a.get('role') == 'sweep'}

    # ---- months ----
    credits = deal.get('credits_to_check') or []
    by = {}
    for a in accounts:
        for m in a.get('months') or []:
            pk = m.get('period_key')
            if not pk:
                continue
            e = by.setdefault(pk, dict(period=pk, total=0.0, known=False, partial=True, so_far=0.0,
                                       tiers=[], parts=[], own=0.0, left_out=[], neg=None, nsf=None,
                                       adb=None, deposits=0, in_avg=False))
            if a.get('account_key') in sweep:
                continue
            if conflict and pick and pick != 'all' and str(a.get('last4') or 'unlabeled') != pick:
                continue
            part = dict(account=a.get('last4'), file=m.get('file'), sha=shas.get(m.get('file')),
                        pdf=has_pdf.get(m.get('file'), False),
                        total=m.get('gross_published'), tier=m.get('gross_tier'),
                        bank=tidy(m.get('bank_name')) or None)
            e['parts'].append(part)
            if m.get('partial'):
                e['so_far'] += m.get('so_far') or 0
                continue
            e['partial'] = False
            for k, src in (('neg', 'neg_days'), ('nsf', 'nsf'), ('adb', 'adb')):
                if m.get(src) is not None and (k != 'neg' or m.get('neg_days_known', True)):
                    e[k] = (e[k] or 0) + m[src]
            e['deposits'] += m.get('deposits') or 0
            if m.get('gross_published') is not None:
                e['known'] = True
                e['total'] += m['gross_published']
                e['own'] += m.get('transfers') or 0
                e['tiers'].append(m.get('gross_tier'))
                if m.get('in_headline') or (conflict and pick):
                    e['in_avg'] = True

    latest_full = max((pk for pk, e in by.items() if not e['partial']), default=0)
    advances, pulls, steady = _advances(groups, marks or {}, latest_full)

    # ---- large credits: left out until someone says they are sales ----
    for c in credits:
        e, k = by.get(c.get('period')), credit_key(c)
        if not e or not e['known']:
            continue
        back = _paid_back(c, advances)
        v = ans.get(k) or ('advance' if back else None)
        who = tidy(c.get('name')) or 'an unnamed sender'
        if v != 'sales':
            e['total'] -= c['amount']
            e['left_out'].append(dict(name=who, amount=c['amount'], decided=(v == 'advance'),
                                      back=(back['pays'] if back and not ans.get(k) else None)))
        if back and v == 'advance':
            back['funded'] = f"{money(c['amount'])} in on {c.get('date')}"

        if not v:
            todo.append(dict(key=k, period=c['period'], file=c.get('file'), sha=shas.get(c.get('file')),
                             title=f"Is this {money(c['amount'])} an advance?",
                             text=(f"It came from {who} on {c.get('date')}. "
                                   f"It's left out of revenue until you decide."),
                             options=[['advance', "It's an advance"], ['sales', "It's sales"]]))

    # ---- months nobody could confirm ----
    for g in deal.get('revenue_gaps') or []:
        if g.get('account') == 'all':
            continue
        pk, k = g.get('period'), f"gap:{g.get('period') or g.get('file')}"
        v = ans.get(k)
        n = _num(v)
        if n is not None and pk:
            e = by.setdefault(pk, dict(period=pk, total=0.0, known=False, partial=False, so_far=0.0,
                                       tiers=[], parts=[], own=0.0, left_out=[], neg=None, nsf=None,
                                       adb=None, deposits=0, in_avg=False))
            if not e.get('typed'):
                e.update(total=e['total'] + n, known=True, in_avg=True, partial=False, typed=n)
        if v is None and not pk and 'prints no period' not in str(g.get('reason')):
            # one upload holding several months, and only some could be read
            if not any(q['key'] == k for q in todo):
                todo.append(dict(key=k, file=g.get('file'), sha=shas.get(g.get('file')),
                                 title=f"Part of {g.get('file')} wasn't read",
                                 text=('It holds more than one monthly statement. Add each month as its own '
                                       'file, or carry on without the rest.'),
                                 add_files=True, options=[['skip', 'Carry on without it']]))
        elif v is None:
            nm = period_name(pk, True) if pk else 'A statement with no date'
            todo.append(dict(key=k, period=pk, file=g.get('file'), sha=shas.get(g.get('file')),
                             title=(f"What are {period_name(pk)}'s total deposits?" if pk
                                    else "One statement couldn't be dated"),
                             text=(f"{nm} couldn't be read with confidence, so it isn't in the average. "
                                   + ('Type the total the bank prints, or leave the month out.' if pk
                                      else f"It's {g.get('file')}. Add a clearer copy, or carry on without it.")),
                             input='money' if pk else None,
                             options=[['skip', 'Leave it out' if pk else 'Carry on without it']]))

    months = [by[k] for k in sorted(by) if by[k]['parts'] or by[k].get('typed')]
    counted = [m for m in months if m['known'] and m['in_avg'] and not m['partial']]
    if conflict and pick != 'all':
        counted = counted if pick else []
        counted = counted[-(deal.get('revenue_window_months') or 4):]
    revenue = sum(m['total'] for m in counted) / len(counted) if counted else None
    # a deal stored before 3.7 has no per-month evidence: keep its own average
    if revenue is None and not conflict and deal.get('revenue_evidence') is None:
        revenue = deal.get('avg_gross_revenue')
    own = sum(m['own'] for m in counted) / len(counted) if counted else 0

    if conflict and not pick:
        names = [(str(a.get('last4') or 'unlabeled'), a.get('name_on_statement')) for a in accounts
                 if a.get('account_key') not in sweep]
        todo.insert(0, dict(key='entity', title='Which business is this deal for?',
                            text='The statements print different business names, so their deposits were not added together.',
                            options=[[l4, f"{nm or 'No name'}, ending {l4}"] for l4, nm in names[:4]]
                                    + [['all', 'Add them all together']]))

    for h in pulls:
        todo.append(dict(key='pull:' + '|'.join(h['keys']), title=f"Is {h['name']} a cash advance?",
                         text=f"They paid it {h['n']} times, {h['pays']}. If it is, it adds one to the position.",
                         options=[['advance', "It's an advance"], ['no', "It's not"]]))
    active = [h for h in advances if h['active']]
    typed_pos = str(deal.get('position') or '').strip()
    mpos = re.search(r'\d+', typed_pos)
    position = int(mpos.group()) if mpos else (len(active) + 1 if groups is not None else None)

    miss = [x for x in deal.get('missing_accounts') or []]
    if miss and not ans.get('accounts'):
        one = len(miss) == 1
        todo.append(dict(key='accounts', title=(f"Do you want the statements for account {miss[0]}?" if one
                                                else f"Do you want the statements for {len(miss)} more accounts?"),
                         text=(f"Money moves between this account and {join(miss)}, and nobody sent "
                               f"{'it' if one else 'those'}."),
                         options=[['ask', 'Ask the rep'], ['skip', 'Carry on without them' if not one
                                                           else 'Carry on without it']]))
    # an account sent for some months and not others understates those months. An
    # entry with no missing months is a sweep note, not a gap (v3.7.3 item 2)
    short = [w for w in deal.get('coverage_warnings') or [] if w.get('missing_periods')]
    for w in short:
        k = f"months:{w.get('account')}"
        if not ans.get(k):
            todo.append(dict(key=k, title=f"Account {w.get('account')} is missing {join(w['missing_periods'])}",
                             text='Without it, revenue for that time comes out too low.',
                             options=[['ask', 'Ask the rep'], ['skip', 'Carry on without it']]))
    for u in deal.get('unreadable_files') or []:
        k = f"file:{u.get('file')}"
        if u.get('kind') in ('empty', 'unclassified_document') and not ans.get(k):
            todo.append(dict(key=k, file=u.get('file'), sha=shas.get(u.get('file')),
                             title=f"{u.get('file')} wasn't counted",
                             text=("It couldn't be read, so ask for a clearer copy." if u.get('kind') == 'empty'
                                   else "It doesn't look like a bank statement or an application."),
                             options=[['skip', 'Carry on without it']]))

    # ---- your rules ----
    stops = []
    ind = str(app.get('industry') or '').strip()
    has_app = bool(deal.get('application_file')) or any(app.get(k) for k in ('industry', 'fico', 'tib_months', 'requested'))
    hit = next((n for n, p in STOP_INDUSTRY if p.search(ind)), None)
    if hit == 'Trucking' and NOT_TRUCKING.search(ind):
        hit = None
    maybe = None if hit else next((n for n, p in MAYBE_INDUSTRY if p.search(ind)), None)
    if hit:
        stops.append(f'{hit} is on your no list')
    elif maybe:
        v = ans.get('industry')
        if v == 'yes':
            stops.append(f'You marked it as {maybe}, which is on your no list')
        elif not v:
            todo.append(dict(key='industry', title=f'Is this a {maybe} business?',
                             text=f'The application says "{ind}". {maybe.capitalize()} is on your no list.',
                             options=[['yes', 'Yes, so pass'], ['no', "No, it's fine"]]))
    tib = app.get('tib_months')
    tib = int(tib) if isinstance(tib, (int, float)) else None
    if tib is not None and tib <= MIN_MONTHS_OPEN:
        stops.append(f'Open {open_for(tib)}, and you want more than {MIN_MONTHS_OPEN}')
    if revenue is not None and revenue < MIN_REVENUE:
        stops.append(f'{money(revenue)} a month, and you want at least {money(MIN_REVENUE)}')
    worst = max((m['neg'] for m in months if m['neg'] is not None), default=None)
    nsfs = [m['nsf'] for m in months if m['nsf'] is not None and not m['partial']]
    nsf = round(sum(nsfs) / len(nsfs)) if nsfs else None
    if tib is not None and MIN_MONTHS_OPEN < tib < YOUNG_UNTIL and (worst or nsf):
        v = ans.get('young')
        rough = join([x for x in ((f"{worst} negative day{'s' if worst != 1 else ''} in its worst month" if worst else None),
                                  (f"{nsf} returned payment{'s' if nsf != 1 else ''} a month" if nsf else None)) if x])
        if v == 'pass':
            stops.append(f"Open {open_for(tib)}, and you decided it isn't clean enough")
        elif not v:
            todo.append(dict(key='young', title='Is this clean enough to send?',
                             text=f'It has been open {open_for(tib)}, and it shows {rough}.',
                             options=[['send', 'Yes, send it'], ['pass', 'No, pass']]))
    if any(m.get('online_only') for a in accounts for m in a.get('months') or []):
        v = ans.get('bank')
        if v == 'no':
            stops.append("It banks online only, and you said no")
        elif not v:
            todo.append(dict(key='bank', title='Is an online-only bank OK here?',
                             text='These statements come from a bank with no branches, and you like to decide those yourself.',
                             options=[['yes', "It's OK"], ['no', 'No, pass']]))

    # ---- blanks on the application ----
    blanks = []
    if not has_app:
        todo.append(dict(key='noapp', title="There's no application yet",
                         text='Lenders are matched on industry, credit and time in business. Add the application, or type them in above.',
                         add_files=True, options=[]))
    else:
        blanks = [lab for k, lab in (('industry', 'industry'), ('state', 'state'), ('fico', 'credit score'),
                                     ('tib_months', 'time in business'), ('requested', 'amount'))
                  if app.get(k) in (None, '')]
        if blanks:
            todo.append(dict(key='blanks', title=f"The application is missing {join(['the ' + b for b in blanks])}",
                             text='Click a blank box above to fill it in.', options=[]))

    # ---- lenders ----
    fit, close, total = [], [], len(lenders or [])
    mdeal = matcher.deal_from_analysis(deal)
    mdeal.update(monthly_revenue=revenue, position=position, negative_days=worst, nsf=nsf)
    if lenders and any(app.get(k) for k in ('industry', 'fico', 'tib_months')):
        fit, close = rank_lenders(matcher.match(mdeal, lenders))
    override = ans.get('override') == 'yes'
    show = bool(fit or close) and (not stops or override)

    name = app.get('business') or 'Unnamed deal'
    note = None
    if stops:
        note = f"{name}: we have to pass. {'. '.join(stops)}."
    asks = []
    if miss and ans.get('accounts') == 'ask':
        asks.append(f"Can you get the same months of statements for the {name} account{'s' if len(miss) > 1 else ''} ending {join(miss)}?")
    asks += [f"Can you get {join(w['missing_periods'])} for the {name} account ending {w.get('account')}?"
             for w in short if ans.get(f"months:{w.get('account')}") == 'ask']
    ask_note = ' '.join(asks) or None

    adbs = [m['adb'] for m in counted if m['adb'] is not None]
    deps = [m['deposits'] for m in counted if m['deposits']]
    banks = sorted({p['bank'] for m in months for p in m['parts'] if p.get('bank')})
    accts = sorted({str(p['account']) for m in months for p in m['parts'] if p.get('account')})

    out_months = []
    for m in months:
        used = m in counted
        if m.get('typed'):
            src = f"You typed {cents(m['typed'])} for this month."
        elif m['partial']:
            src = 'Part of a month, so it stays out of the average.'
        elif not m['known']:
            src = "This month couldn't be read with confidence."
        else:
            weakest = max((t for t in m['tiers'] if t), key=lambda t: list(_TIER_NOTE).index(t)
                          if t in _TIER_NOTE else 99, default=None)
            src = _TIER_NOTE.get(weakest, '')
        lines = [src] if src else []
        if m['known'] and not used and not m['partial']:
            lines.append("It's older than the months in the average.")
        for x in m['left_out']:
            lines.append(f"Leaves out {money(x['amount'])} from {x['name']}"
                         + (f", because it takes {x['back']} back." if x.get('back')
                            else ', which you marked as an advance.' if x['decided'] else ' until you decide.'))
        if m['own'] >= 1:
            lines.append(f"Includes {money(m['own'])} moved in from their own accounts.")
        files, seen = [], set()
        for p in m['parts']:
            if p['file'] not in seen:
                seen.add(p['file'])
                files.append(dict(name=p['file'], sha=p['sha'], pdf=p['pdf'], account=p['account']))
        out_months.append(dict(
            period=m['period'], name=period_name(m['period']), short=period_name(m['period'])[:3],
            total=(round(m['total'], 2) if m['known'] else None), partial=m['partial'],
            so_far=(round(m['so_far'], 2) if m['partial'] and m['so_far'] else None),
            held=round(sum(x['amount'] for x in m['left_out'] if not x['decided']), 2),
            used=used, lines=lines, files=files, negative_days=m['neg'], returned=m['nsf'],
            average_balance=m['adb'], deposits=m['deposits'] or None))

    return dict(
        id=deal.get('submission_id'), name=name, industry=ind or None, state=app.get('state') or None,
        asking=app.get('requested'), revenue=(round(revenue, 2) if revenue is not None else None),
        months_counted=len(counted), own_transfers=(round(own, 2) if own >= 1 else None),
        fico=app.get('fico'), tib_months=tib, open_for=open_for(tib),
        position=position, position_text=(typed_pos or ((ordinal(position) + (' or later' if pulls else ''))
                                     if position else None)),
        position_typed=bool(typed_pos),
        average_balance=(round(sum(adbs) / len(adbs), 2) if adbs else None),
        worst_negative_days=worst, returned_payments=nsf,
        deposits=(round(sum(deps) / len(deps)) if deps else None),
        banks=banks, accounts=accts, months=out_months,
        advances=[dict(name=h['name'], pays=h['pays'], active=h['active'], keys=h['keys'],
                       funded=h.get('funded'),
                       last=period_name(h['last']) if h['last'] else None) for h in advances],
        steady=[dict(name=h['name'], pays=h['pays'], key='pull:' + '|'.join(h['keys'])) for h in steady],
        todo=todo, stops=stops, override=override, pass_note=note, ask_note=ask_note,
        still_check="Judgments, past defaults and background aren't in the statements, so the rep still checks those.",
        lenders=(fit if show else []), close=(close if show else []), lenders_total=total,
        lenders_hidden=(len(fit) if stops and not override else 0), best=BEST,
        answered=len([k for k in ans if ans[k] is not None]),
        old_read=bool(current_engine and deal.get('engine_version') != current_engine),
        reader_missed=deal.get('reader_failed') or [])

def as_text(p):
    """The whole sheet as plain lines, for pasting into Full Send."""
    L = [p['name'],
         f"Industry and state: {', '.join(x for x in (p['industry'], p['state']) if x) or 'not given'}",
         f"Amount requested: {money(p['asking']) if p['asking'] else 'not given'}",
         f"Average monthly revenue: {money(p['revenue']) if p['revenue'] is not None else 'not confirmed'}"]
    held = sum(m['held'] for m in p['months'])
    if held:
        L[-1] += f" (leaves out {money(held)} still to be decided)"
    for m in p['months']:
        if m['total'] is not None:
            L.append(f"{m['name']} deposits: {cents(m['total'])}" + ('' if m['used'] else ' (not in the average)'))
        elif m['so_far']:
            L.append(f"{m['name']} so far: {cents(m['so_far'])}")
    L += [f"Deposits a month: {p['deposits'] if p['deposits'] is not None else 'not read'}",
          f"Average daily balance: {money(p['average_balance']) if p['average_balance'] is not None else 'not read'}",
          f"Negative days, worst month: {p['worst_negative_days'] if p['worst_negative_days'] is not None else 'not read'}",
          f"Credit score: {p['fico'] or 'not given'}",
          f"Time in business: {p['open_for'] or 'not given'}",
          f"Position: {p['position_text'] or 'not known'}"]
    act = [a for a in p['advances'] if a['active']]
    L.append('Current advances: ' + ('; '.join(f"{a['name']}, {a['pays']}" for a in act) if act else 'none seen'))
    return '\n'.join(L)
