"""Conservative discovery, depth evaluation and persistent alert state."""
import hashlib
import json
import sqlite3
from collections import defaultdict
from decimal import Decimal as D
from itertools import permutations


def fresh(r, now, config):
    # A receipt timestamp cannot prove that an indexed price is current.
    stamp = r.get('source_ms') or r['received_ms']
    return (-5000 <= now - stamp <= config['max_age_seconds'] * 1000 and
            0 <= now - r['received_ms'] <= config['max_age_seconds'] * 1000)


def consume(levels, target, by_quote=False):
    remaining, base, quote = D(target), D(0), D(0)
    for price, size in levels:
        price, size = D(price), D(size)
        take = min(size, remaining / price if by_quote else remaining)
        base += take
        quote += take * price
        remaining -= take * price if by_quote else take
        if remaining <= D('1e-18'):
            return base, quote
    return None


def discover(rows, config, now):
    groups, rejected = defaultdict(list), 0
    for r in rows:
        if not fresh(r, now, config):
            rejected += 1
            continue
        if r['base'] in ('USDT', 'USDC'):
            continue
        if r['kind'] == 'indexed_price' and D(r.get('liquidity_usd') or '0') < D(str(config['min_dex_liquidity'])):
            continue
        groups[(r['base'], r['quote'])].append(r)
    candidates = []
    for (base, quote), group in groups.items():
        for buy, sell in permutations(group, 2):
            if buy['venue'] == sell['venue']:
                continue
            # Jupiter can reuse these very same pools: do not invent independent liquidity.
            if {buy['venue'], sell['venue']} & {'jupiter'} and {buy['venue'], sell['venue']} & {'raydium', 'orca'}:
                continue
            t1, t2 = (x.get('source_ms') or x['received_ms'] for x in (buy, sell))
            if abs(t1-t2) > config['max_skew_seconds']*1000:
                continue
            spread = D(sell['bid']) / D(buy['ask']) - 1
            if spread < D(str(config['min_spread'])):
                continue
            key = '{}:{}:{}>{}:{}'.format(base, quote, buy['venue'] + '/' + buy['market'], sell['venue'], sell['market'])
            candidates.append(dict(key=key, asset=base, quote=quote, buy=buy, sell=sell,
                                   spread=str(spread), executable=False, net_profit=None,
                                   status='price_anomaly' if spread > D(str(config['max_spread'])) else 'observation',
                                   reasons=['identity_unverified', 'transfer_route_unverified', 'future_sell_price_unlocked']))
    candidates.sort(key=lambda x: D(x['spread']), reverse=True)
    return candidates, rejected


def evaluate(candidate, books, config, now):
    c = dict(candidate)
    budget = D(str(config['budget']))
    c.update(budget=str(budget), gross_profit=None, cost_scenario_profit=None, depth_checked=False)
    buy, sell = c['buy'], c['sell']
    b = books.get((buy['venue'], buy['market']))
    s = books.get((sell['venue'], sell['market']))
    c['reasons'] = list(c['reasons'])
    if not b or not s:
        c['reasons'].append('two_sided_depth_missing')
        return c
    if not fresh(b, now, config) or not fresh(s, now, config):
        c['reasons'].append('depth_stale')
        c['status'] = 'rejected'
        return c
    bt, st = (v.get('source_ms') or v['received_ms'] for v in (b, s))
    if abs(bt-st) > config['max_skew_seconds']*1000:
        c['status'] = 'rejected'
        c['reasons'].append('depth_skew')
        return c
    acquired = consume(b['asks'], budget, True)
    sold = consume(s['bids'], acquired[0]) if acquired else None
    if not acquired or not sold:
        c['status'] = 'rejected'
        c['reasons'].append('insufficient_depth')
        return c
    gross = sold[1]-budget
    c.update(depth_checked=True, gross_profit=str(gross), spread=str(gross/budget),
             base_quantity=str(acquired[0]), buy_vwap=str(acquired[1]/acquired[0]),
             sell_vwap=str(sold[1]/sold[0]))
    if gross/budget < D(str(config['min_spread'])):
        c['status'] = 'rejected'
        c['reasons'].append('spread_disappeared_on_refresh')
    if gross/budget > D(str(config['max_spread'])):
        c['status'] = 'price_anomaly'
    fees = config.get('fee_rates', {})
    costs = config.get('route_costs', {}).get(buy['venue'] + '>' + sell['venue'], {})
    f1, f2 = fees.get(buy['venue']), fees.get(sell['venue'])
    if f1 is not None and f2 is not None and costs.get('total_quote_cost') is not None and costs.get('price_risk_fraction') is not None:
        # Explicit user assumptions in quote units; never call this locked/executable profit.
        c['cost_scenario_profit'] = str(gross-budget*D(str(f1))-sold[1]*D(str(f2))-
                                       D(str(costs['total_quote_cost']))-budget*D(str(costs['price_risk_fraction'])))
        c['reasons'].append('costs_are_user_scenario_not_verified_account_fees')
    else:
        c['reasons'].append('cost_inputs_missing')
    return c


def connect(path):
    db = sqlite3.connect(path)
    db.execute('PRAGMA journal_mode=WAL')
    db.executescript('''
        CREATE TABLE IF NOT EXISTS scans(id INTEGER PRIMARY KEY, at_ms INTEGER, report TEXT, raw TEXT);
        CREATE TABLE IF NOT EXISTS signals(key TEXT PRIMARY KEY, hits INTEGER, last_seen INTEGER, last_alert INTEGER, active INTEGER);
        CREATE TABLE IF NOT EXISTS alerts(id INTEGER PRIMARY KEY, at_ms INTEGER, kind TEXT, payload TEXT, delivery TEXT);
    ''')
    return db


def update_alerts(db, candidates, config, now):
    from .routes import alert_eligible
    events, current = [], set()
    max_gap = config['max_signal_gap_seconds']*1000
    cooldown = config['alert_cooldown_seconds']*1000
    signature = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()[:12]
    for c in candidates:
        if not alert_eligible(c, config):
            continue
        key = signature + ':' + c['key']
        current.add(key)
        old = db.execute('SELECT hits,last_seen,last_alert,active FROM signals WHERE key=?', (key,)).fetchone()
        continuous = old and 0 <= now-old[1] <= max_gap
        hits = old[0]+1 if continuous else 1
        last_alert = old[2] if old else 0
        active = old[3] if continuous else 0
        if hits >= config['confirm_rounds'] and (not last_alert or now-last_alert >= cooldown):
            kind = 'reminder' if active else 'opened'
            event = dict(kind=kind, at_ms=now, candidate=c, confirmed_rounds=hits)
            cursor = db.execute('INSERT INTO alerts(at_ms,kind,payload,delivery) VALUES(?,?,?,?)',
                                (now, kind, json.dumps(event), 'pending'))
            event['id'] = cursor.lastrowid
            events.append(event)
            last_alert, active = now, 1
        db.execute('INSERT OR REPLACE INTO signals VALUES(?,?,?,?,?)', (key, hits, now, last_alert, active))
    # Missing data is not evidence of convergence. Reset consecutive observations only.
    for (key,) in db.execute('SELECT key FROM signals').fetchall():
        if key not in current:
            db.execute('UPDATE signals SET hits=0,active=0 WHERE key=?', (key,))
    return events
