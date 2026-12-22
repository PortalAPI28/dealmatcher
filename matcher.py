#!/usr/bin/env python3
"""
Lender matching engine.

match(deal, lenders) -> lenders bucketed as:
    QUALIFIES        - meets every criterion (restricted industry -> "extra docs" flag)
    WORTH SUBMITTING - shy in one or two criteria
    HAIL MARY        - shy in several
    DECLINED         - hard stop (prohibited industry, or under minimum time-in-business)

Rules per Gotham's underwriting policy:
  * HARD declines only: prohibited industry, under min TIB.
  * State mismatch is SOFT (routes to a bucket, never a hard decline).
  * NSF and negative days are separate checks - each lender is judged only on the
    metric its own guideline actually states.
  * Evaluated PER PRODUCT, then grouped under the lender (a deal can clear a
    lender's MCA but miss its LOC).
"""
import json, re

QUALIFIES, WORTH, HAIL, DECLINED = 'qualifies', 'worth_submitting', 'hail_mary', 'declined'

# ----------------------------- industry matching -----------------------------
INDUSTRY_SYNONYMS = {
    'trucking': ['truck', 'trucking', 'freight', 'hauling', 'carrier', 'logistics', 'transportation', 'moving', 'courier'],
    # granular construction sub-types: a fire-sprinkler contractor must NOT hard-decline
    # under a lender's "Home Builders" or "Roofing" ban (verified false declines at 9 lenders)
    'construction': ['construction', 'contractor', 'contracting', 'builder', 'remodel', 'concrete',
                     'framing', 'excavat', 'masonry', 'drywall', 'paving', 'general contractor'],
    'roofing': ['roofing', 'roofer'],
    'fire protection': ['fire protection', 'fire sprinkler', 'sprinkler', 'fire suppression', 'fire alarm'],
    'specialty trade': ['hvac', 'plumbing', 'plumber', 'electrical contractor', 'electrician'],
    'auto sales': ['auto sales', 'car dealer', 'auto dealer', 'used car', 'used auto', 'new auto', 'vehicle sales',
                   'automobile dealer', 'motor sales'],
    'auto repair': ['auto repair', 'mechanic', 'body shop', 'collision', 'tire', 'automotive repair'],
    'restaurant': ['restaurant', 'cafe', 'diner', 'food service', 'catering', 'pizzeria', 'grill', 'bakery', 'bar '],
    'retail': ['retail', 'store', 'shop', 'boutique', 'merchandise'],
    # veterinary and home-health get their OWN tags: a medical practice was being declined
    # under "Veterinary Offices" bans at lenders whose #1 preferred industry is Medical
    'medical': ['medical', 'doctor', 'dental', 'dentist', 'clinic', 'physician',
                'pharmacy', 'chiropract', 'urgent care'],
    'veterinary': ['veterinar'],
    'home healthcare': ['home health'],
    'healthcare facility': ['healthcare', 'health care', 'assisted living', 'nursing home', 'hospice'],
    'law firm': ['law firm', 'lawyer', 'attorney', 'legal service', 'law office'],
    'real estate': ['real estate', 'realty', 'property management', 'brokerage', 'realtor', 'fix and flip', 'house flip'],
    'financial services': ['financial service', 'financial consult', 'investment', 'broker', 'lending', 'mortgage',
                           'insurance agen', 'tax prep', 'accounting', 'bookkeep', 'credit repair'],
    'cannabis': ['cannabis', 'marijuana', 'cbd', 'dispensary', 'hemp'],
    'adult entertainment': ['adult entertainment', 'strip club', 'escort', 'pornograph'],
    'gambling': ['gambling', 'casino', 'lottery', 'gaming', 'betting'],
    'bail bonds': ['bail bond'],
    'non-profit': ['non-profit', 'nonprofit', 'not-for-profit', 'charity', '501c'],
    'religious': ['church', 'religious', 'temple', 'ministry', 'synagogue', 'mosque', 'place of worship'],
    'gas station': ['gas station', 'fuel', 'petroleum', 'service station'],
    'staffing': ['staffing', 'recruit', 'temp agency', 'employment agency'],
    'travel': ['travel agen', 'tour operator'],
    'pawn': ['pawn'],
    'check cashing': ['check cashing', 'money service', 'money transmit', 'currency exchange'],
    'collection agency': ['collection agenc', 'debt collect'],
    'solar': ['solar'],
    'manufacturing': ['manufactur', 'fabricat', 'machining', 'industrial', 'steel', 'wire rope',
                      'metal fabric', 'sheet metal'],
    'precious metals': ['precious metal', 'gold buy', 'silver buy', 'bullion', 'coin deal'],
    'wholesale': ['wholesale', 'distribut'],
    'salon': ['salon', 'nail', 'barber', 'spa ', 'beauty'],
    'landscaping': ['landscap', 'lawn care', 'tree service'],
    'firearms': ['firearm', 'gun shop', 'ammunition', 'weapon'],
    'agriculture': ['farm', 'agricultur', 'poultry', 'livestock', 'ranch', 'crop'],
    'cell phone': ['wireless store', 'cell phone', 'phone store', 'mobile store'],
    'jewelry': ['jewel'],
    'childcare': ['daycare', 'day care', 'childcare', 'child care', 'preschool'],
    'trucking factored': ['factored', 'factoring'],
    'vape': ['vape', 'smoke shop', 'tobacco'],
    'fitness': ['gym', 'fitness', 'personal train'],
    'hotel': ['hotel', 'motel', 'hospitality', 'lodging'],
}

def _canon(text):
    """Map free text to canonical industry tags."""
    if not text:
        return set()
    s = str(text).lower()
    tags = set()
    for tag, kws in INDUSTRY_SYNONYMS.items():
        for kw in kws:
            if kw in s:
                tags.add(tag)
                break
    return tags

CONSTRUCTION_ADJACENT = {'fire protection', 'roofing', 'specialty trade'}

def industry_conflict(deal_industry, lender_list, deal_position=None):
    """Return the matching lender industry entry if the deal's industry is in the list.

    An UNKNOWN industry can never conflict — v1 logic did `deal_text in entry`, and an
    empty string is a substring of everything, so a deal with no application declined
    35 of 57 lenders on a phantom industry match.

    Position-qualified bans like "Construction (1st Position)" only fire when the deal
    actually is (or might be) 1st position."""
    ds = (deal_industry or '').lower().strip()
    if len(ds) < 3:
        return None
    dt = _canon(deal_industry)
    for entry in lender_list or []:
        e_low = str(entry).lower()
        pm = re.search(r'\(?\s*(\d+)(?:st|nd|rd|th)\s+position', e_low)
        if pm and deal_position is not None and deal_position != int(pm.group(1)):
            continue                       # ban is scoped to a position this deal isn't in
        if dt & _canon(entry):
            return entry
        base = re.sub(r'[^a-z ]', '', e_low).strip()
        if len(base) > 4 and (base in ds or (len(ds) > 4 and ds in base)):
            return entry
    return None

def construction_adjacent_caution(deal_industry, lender_list):
    """A SPECIALTY trade (fire protection, roofing, HVAC...) vs a lender's GENERIC
    'Construction' ban is ambiguous — some lenders include specialty trades, some don't.
    Surface it as a soft caution instead of a hard decline or a silent pass."""
    dt = _canon(deal_industry)
    if not (dt & CONSTRUCTION_ADJACENT) or 'construction' in dt:
        return None
    for entry in lender_list or []:
        if 'construction' in _canon(entry):
            return entry
    return None

_ORD_WORDS = {'first': 1, 'second': 2, 'third': 3, 'fourth': 4, 'fifth': 5,
              'sixth': 6, 'seventh': 7, 'eighth': 8, 'ninth': 9, 'tenth': 10}

def parse_positions(raw):
    """Parse '2nd-8th', 'First and second positions only', 'Do not fund past 2nd',
    '2nd Position+' into an inclusive (min, max) range. None when unparseable."""
    if not raw:
        return None
    low = str(raw).lower()
    nums = [int(n) for n in re.findall(r'(\d+)\s*(?:st|nd|rd|th)\b', low)]
    nums += [v for w, v in _ORD_WORDS.items() if re.search(r'\b' + w + r'\b', low)]
    if not nums:
        return None
    mn, mx = min(nums), max(nums)
    if re.search(r'(?:do not|don.t|no)\s+(?:fund\s+)?past', low):
        return (1, mx)
    if re.search(r'\bno 1st\b|\bno first\b', low):
        mn = max(mn, 2)
    if re.search(r'\+|&\s*up\b|and up\b|or (?:higher|later|up)\b', low):
        mx = 12
    if len(set(nums)) == 1 and mx < 12:
        # a single stated position ("1st position", "3rd Position") is exact
        return (mn, mn) if not re.search(r'\+|up\b', low) else (mn, 12)
    return (mn, mx)

# ----------------------------- criterion evaluation -----------------------------
def _miss(label, need, have, severity, detail):
    return dict(criterion=label, required=need, actual=have, severity=severity, detail=detail)

def evaluate_product(deal, lender, product):
    """Return (hard_fail_reason | None, [misses], [notes], checks).

    checks: {criterion: {status, required, actual}} for the why-not matrix -
    status is 'pass' | 'fail' | 'hard' | 'caution' | 'unknown' (deal value missing)
    | 'n/a' (this lender/product doesn't state the criterion)."""
    misses, notes = [], []
    checks = {}
    def _chk(label, status, required=None, actual=None):
        checks[label] = dict(status=status, required=required, actual=actual)
    fico = deal.get('fico')
    tib = deal.get('tib_months')
    rev = deal.get('monthly_revenue')
    negd = deal.get('negative_days')
    nsf = deal.get('nsf')
    deps = deal.get('deposits')
    state = (deal.get('state') or '').upper()
    req = deal.get('requested')
    pos = deal.get('position')

    # ---------- HARD: prohibited industry ----------
    hit = industry_conflict(deal.get('industry'), lender.get('prohibited_industries'), pos)
    if hit:
        _chk('Industry', 'hard', f'not {hit}', deal.get('industry'))
        return f'Prohibited industry: {hit}', [], [], checks
    if lender.get('prohibited_industries'):
        _chk('Industry', 'pass' if deal.get('industry') else 'unknown',
             'not on prohibited list', deal.get('industry'))
    else:
        _chk('Industry', 'n/a')

    # ---------- HARD: minimum time in business ----------
    need_tib = product.get('min_tib_months')
    if need_tib and tib is not None and tib < need_tib:
        _chk('Time in business', 'hard', f'{need_tib}mo min', tib)
        return (f'Time in business {tib}mo is under the {need_tib}mo minimum'), [], [], checks
    _chk('Time in business',
         ('n/a' if not need_tib else ('unknown' if tib is None else 'pass')),
         (f'{need_tib}mo min' if need_tib else None), tib)

    # ---------- restricted industry -> allowed, flag extra docs ----------
    rhit = industry_conflict(deal.get('industry'), lender.get('restricted_industries'), pos)
    if rhit:
        notes.append(f'Restricted industry ({rhit}) — additional documents likely required')
        _chk('Industry', 'caution', f'restricted: {rhit}', deal.get('industry'))

    # ---------- SOFT: specialty trade vs a generic Construction ban ----------
    chit = construction_adjacent_caution(deal.get('industry'), lender.get('prohibited_industries'))
    if chit:
        misses.append(_miss('Industry', f'no generic construction ({chit})', deal.get('industry'),
                            'major', f'specialty trade may fall under this lender\'s "{chit}" ban — confirm'))
        _chk('Industry', 'caution', f'generic "{chit}" ban', deal.get('industry'))

    # ---------- SOFT: state ----------
    if state and state in (lender.get('prohibited_states') or []):
        misses.append(_miss('State', f'does not fund {state}', state, 'major',
                            f'{lender["lender"]} does not currently fund {state}'))
        _chk('State', 'fail', f'not {state}', state)
    else:
        _chk('State',
             ('n/a' if not lender.get('prohibited_states') else ('unknown' if not state else 'pass')),
             'not on no-fund list', state or None)

    # ---------- SOFT: FICO ----------
    need = product.get('min_fico')
    if need and fico is not None and fico < need:
        gap = need - fico
        misses.append(_miss('FICO', need, fico, 'minor' if gap <= 25 else 'major',
                            f'{gap} points under the {need} minimum'))
        _chk('FICO', 'fail', need, fico)
    else:
        _chk('FICO', ('n/a' if not need else ('unknown' if fico is None else 'pass')), need, fico)

    # ---------- SOFT: revenue ----------
    need = product.get('min_monthly_revenue')
    if need and rev is not None and rev < need:
        short = (need - rev) / need
        misses.append(_miss('Monthly revenue', need, round(rev),
                            'minor' if short <= 0.20 else 'major',
                            f'{short*100:.0f}% under the ${need:,.0f} minimum'))
        _chk('Revenue', 'fail', need, round(rev))
    else:
        _chk('Revenue', ('n/a' if not need else ('unknown' if rev is None else 'pass')),
             need, (round(rev) if rev is not None else None))

    # ---------- SOFT: negative days (only if this lender states one) ----------
    need = product.get('max_negative_days_per_month')
    if need is not None and negd is not None and negd > need:
        over = negd - need
        misses.append(_miss('Negative days', f'max {need}', negd,
                            'minor' if over <= 2 else 'major', f'{over} over the limit'))
        _chk('Neg days', 'fail', f'max {need}', negd)
    else:
        _chk('Neg days', ('n/a' if need is None else ('unknown' if negd is None else 'pass')),
             (f'max {need}' if need is not None else None), negd)

    # ---------- SOFT: NSFs (only if this lender states one) ----------
    need = product.get('max_nsf_per_month')
    if need is not None and nsf is not None and nsf > need:
        over = nsf - need
        misses.append(_miss('NSFs', f'max {need}', nsf,
                            'minor' if over <= 2 else 'major', f'{over} over the limit'))
        _chk('NSFs', 'fail', f'max {need}', nsf)
    else:
        _chk('NSFs', ('n/a' if need is None else ('unknown' if nsf is None else 'pass')),
             (f'max {need}' if need is not None else None), nsf)

    # ---------- SOFT: deposit count ----------
    need = product.get('min_deposits_per_month')
    if need and deps is not None and deps < need:
        misses.append(_miss('Deposits/month', need, round(deps),
                            'minor' if need - deps <= 2 else 'major',
                            f'{need - deps:.0f} fewer than required'))
        _chk('Deposits', 'fail', need, round(deps))
    else:
        _chk('Deposits', ('n/a' if not need else ('unknown' if deps is None else 'pass')),
             need, (round(deps) if deps is not None else None))

    # ---------- SOFT: funding range ----------
    lo, hi = product.get('min_funding'), product.get('max_funding')
    fund_status = 'n/a' if not (lo or hi) else ('unknown' if not req else 'pass')
    if req:
        if lo and req < lo:
            misses.append(_miss('Funding size', f'min ${lo:,.0f}', req, 'minor',
                                f'request is below this lender\'s ${lo:,.0f} floor'))
            fund_status = 'fail'
        if hi and req > hi:
            over = (req - hi) / hi
            misses.append(_miss('Funding size', f'max ${hi:,.0f}', req,
                                'minor' if over <= 0.25 else 'major',
                                f'request exceeds the ${hi:,.0f} cap'))
            fund_status = 'fail'
    if lo or hi:
        _chk('Funding', fund_status,
             ' - '.join(f'${x:,.0f}' for x in (lo, hi) if x), req)
    else:
        _chk('Funding', 'n/a')

    # ---------- SOFT: position ----------
    # Paulie's position_tag overrides; otherwise the guideline's own positions_raw is
    # parsed. (Opus's regex took the FIRST number, so '1st-3rd' meant max=1 and the
    # whole check was dead anyway because every tag was null.)
    rng = parse_positions(lender.get('position_tag')) or parse_positions(product.get('positions_raw'))
    if pos and rng:
        mn, mx = rng
        if pos > mx:
            misses.append(_miss('Position', f'positions {mn}-{mx}', pos,
                                'minor' if pos - mx == 1 else 'major',
                                f'deal position {pos} is past this product\'s max ({mx})'))
            _chk('Position', 'fail', f'{mn}-{mx}', pos)
        elif pos < mn:
            misses.append(_miss('Position', f'positions {mn}-{mx}', pos, 'major',
                                f'this product starts at position {mn} (no {pos}{"st" if pos==1 else "nd" if pos==2 else "rd" if pos==3 else "th"} positions)'))
            _chk('Position', 'fail', f'{mn}-{mx}', pos)
        else:
            _chk('Position', 'pass', f'{mn}-{mx}', pos)
    else:
        _chk('Position', ('n/a' if not rng else 'unknown'),
             (f'{rng[0]}-{rng[1]}' if rng else None), pos)
    return None, misses, notes, checks

def bucket_for(misses):
    if not misses:
        return QUALIFIES
    majors = sum(1 for m in misses if m['severity'] == 'major')
    if len(misses) <= 2 and majors == 0:
        return WORTH
    if len(misses) <= 2 and majors == 1:
        return WORTH if len(misses) == 1 else HAIL
    return HAIL

RANK = {QUALIFIES: 0, WORTH: 1, HAIL: 2, DECLINED: 3}

_CRITERIA_KEYS = ('min_fico', 'min_tib_months', 'min_monthly_revenue', 'min_funding',
                  'max_funding', 'max_nsf_per_month', 'max_negative_days_per_month',
                  'min_deposits_per_month')

def _has_any_criteria(lender):
    if lender.get('prohibited_industries') or lender.get('prohibited_states'):
        return True
    return any(p.get(k) is not None for p in (lender.get('products') or []) for k in _CRITERIA_KEYS)

def match(deal, lenders):
    """deal keys: industry, state, fico, tib_months, monthly_revenue, negative_days,
    nsf, deposits, requested, position."""
    pos = deal.get('position')
    results = []
    for lender in lenders:
        products = lender.get('products') or [{}]
        # ---- per-position product gating: judge the deal by the box that COVERS its
        # position, not the lender's laxest box (a 1st-position deal was qualifying
        # through Bizfund's 5th-position criteria) ----
        if pos:
            covered = [p for p in products
                       if (parse_positions(p.get('positions_raw')) is None
                           or parse_positions(p.get('positions_raw'))[0] <= pos <= parse_positions(p.get('positions_raw'))[1])]
            eligible_products = covered or products   # nothing covers -> evaluate all;
                                                      # the position miss fires per-product
        else:
            eligible_products = products
        evaluated = []
        for p in eligible_products:
            hard, misses, notes, checks = evaluate_product(deal, lender, p)
            evaluated.append(dict(
                product=p.get('product_type') or 'General',
                bucket=DECLINED if hard else bucket_for(misses),
                hard_reason=hard, misses=misses, notes=notes, checks=checks,
                max_funding=p.get('max_funding'), term_max=p.get('term_max'),
                term_unit=p.get('term_unit'), rate=p.get('rate_or_buy_rate')))
        best = min(evaluated, key=lambda e: RANK[e['bucket']])
        bucket = best['bucket']
        reason = (best['hard_reason'] if bucket == DECLINED else
                  ('Meets all stated criteria' if not best['misses'] else
                   '; '.join(f"{m['criterion']}: {m['detail']}" for m in best['misses'])))
        # ---- criteria-free lenders (e.g. a process-only guideline PDF) must not show
        # as "meets all criteria" for every deal - route honestly ----
        if bucket == QUALIFIES and not _has_any_criteria(lender):
            bucket = WORTH
            reason = 'Guidelines contain no machine-readable criteria — worth submitting; verify by hand'
        results.append(dict(
            lender=lender['lender'],
            bucket=bucket,
            best_product=best['product'],
            reason=reason,
            notes=best['notes'],
            misses=best['misses'],
            checks=best.get('checks') or {},
            products=evaluated,
            submission_emails=lender.get('submission_emails') or [],
            position_tag=lender.get('position_tag'),
            paper_grade=lender.get('paper_grade')))
    order = {QUALIFIES: 0, WORTH: 1, HAIL: 2, DECLINED: 3}
    results.sort(key=lambda r: (order[r['bucket']], len(r['misses']), r['lender']))
    unknown = [k for k in ('industry', 'state', 'fico', 'tib_months', 'monthly_revenue', 'position')
               if deal.get(k) in (None, '')]
    return dict(
        qualifies=[r for r in results if r['bucket'] == QUALIFIES],
        worth_submitting=[r for r in results if r['bucket'] == WORTH],
        hail_mary=[r for r in results if r['bucket'] == HAIL],
        declined=[r for r in results if r['bucket'] == DECLINED],
        counts={b: sum(1 for r in results if r['bucket'] == b)
                for b in (QUALIFIES, WORTH, HAIL, DECLINED)},
        unknown_fields=unknown,
        profile_complete=not unknown)

def deal_from_analysis(result):
    """Build the matcher input from engine.analyze() output."""
    app = result.get('application') or {}
    return dict(
        industry=app.get('industry'),
        state=app.get('state'),
        fico=app.get('fico'),
        tib_months=app.get('tib_months'),
        # v2.6.0: match on the bank-printed monthly average ("monthly deposits" —
        # the number the industry quotes); full underwriting stays with the
        # lender's underwriter (Paulie's call, 2026-08-10)
        monthly_revenue=(result.get('avg_gross_revenue')
                         if result.get('avg_gross_revenue') is not None
                         else result.get('avg_true_revenue')),
        negative_days=result.get('max_negative_days'),
        nsf=(round(result['avg_nsf']) if result.get('avg_nsf') is not None else None),
        deposits=(round(result['avg_deposits']) if result.get('avg_deposits') is not None else None),
        requested=app.get('requested'),
        position=None)

def load_lenders(path):
    return json.load(open(path))

if __name__ == '__main__':
    import sys
    lenders = load_lenders(sys.argv[1] if len(sys.argv) > 1 else 'lenders.json')
    demo = dict(industry='Fire Protection Services', state='CA', fico=800, tib_months=135,
                monthly_revenue=182865, negative_days=1, nsf=1, deposits=22,
                requested=60000, position=2)
    out = match(demo, lenders)
    print(json.dumps(out['counts'], indent=1))
    for r in out['qualifies'][:10]:
        print(' Q', r['lender'], '|', r['best_product'])
