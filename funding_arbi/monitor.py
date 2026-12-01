"""Read-only paired funding monitor. All opportunities are research observations."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import time

from .clients import Client, now_ms
from .terminal import print_table

D = Decimal
DAY = 86400000


def decimal(value):
    result = D(str(value))
    if not result.is_finite():
        raise ValueError('Non-finite number')
    return result


def annualize(rate, duration_ms):
    """Simple 365-day APR as a decimal fraction, not compounded APY."""
    if duration_ms <= 0:
        raise ValueError("Annualization duration must be positive")
    return decimal(rate) * (365 * DAY) / decimal(duration_ms)


def validate(config):
    if len(config['legs']) != 2 or decimal(config['quantity']) <= 0:
        raise ValueError('Require two legs and positive base quantity')
    identities = [(x['exchange'], x['symbol']) for x in config['legs']]
    if len(set(identities)) != 2:
        raise ValueError('Require distinct instruments')
    for leg in config['legs']:
        Client(leg['exchange'])
        if leg.get('fee_rate') is not None and decimal(leg['fee_rate']) < 0:
            raise ValueError('fee_rate must be nonnegative')
    if config.get('basis_risk_budget_quote') is not None:
        if decimal(config['basis_risk_budget_quote']) < 0:
            raise ValueError('Risk budget must be nonnegative')
    for key in ['max_data_age_ms', 'max_book_skew_ms', 'exit_buffer_ms', 'horizon_hours']:
        if not isinstance(config[key], int) or config[key] <= 0:
            raise ValueError(key + ' must be a positive integer')
    if config['horizon_hours'] > 24:
        raise ValueError('horizon_hours must not exceed 24')


class Store:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS funding (
                exchange TEXT, symbol TEXT, event_ms INTEGER, payload TEXT,
                PRIMARY KEY(exchange, symbol, event_ms));
            CREATE TABLE IF NOT EXISTS observations (
                id INTEGER PRIMARY KEY, received_ms INTEGER, exchange TEXT,
                symbol TEXT, payload TEXT);
            CREATE TABLE IF NOT EXISTS reports (
                id INTEGER PRIMARY KEY, created_ms INTEGER, payload TEXT);
        ''')

    def save(self, observation, events):
        with self.db:
            self.db.execute('INSERT INTO observations(received_ms,exchange,symbol,payload) VALUES(?,?,?,?)',
                            (observation['received_at_ms'], observation['exchange'],
                             observation['symbol'], json.dumps(observation)))
            self.db.executemany('INSERT OR REPLACE INTO funding VALUES(?,?,?,?)',
                                [(e['exchange'], e['symbol'], e['funding_time_ms'], json.dumps(e))
                                 for e in events])

    def history(self, leg, start, end):
        return [json.loads(r[0]) for r in self.db.execute(
            'SELECT payload FROM funding WHERE exchange=? AND symbol=? AND event_ms>=? '
            'AND event_ms<=? ORDER BY event_ms',
            (leg['exchange'], leg['symbol'], start, end))]

    def report(self, report):
        with self.db:
            self.db.execute('INSERT INTO reports(created_ms,payload) VALUES(?,?)',
                            (report['created_at_ms'], json.dumps(report)))


def normalize_book(exchange, raw, multiplier='1'):
    factor = decimal(multiplier)
    if factor <= 0:
        raise ValueError('Invalid contract multiplier')
    if exchange == 'hyperliquid':
        bids, asks = [[(x['px'], x['sz']) for x in side] for side in raw['levels']]
        stamp = raw['time']
    else:
        bids, asks = raw['bids'], raw['asks']
        stamp = raw['ts'] if exchange == 'okx' else raw['E']
    def levels(rows, reverse):
        values = [(decimal(x[0]), decimal(x[1]) * factor) for x in rows]
        return sorted([(p, q) for p, q in values if p > 0 and q > 0], reverse=reverse)
    bids, asks = levels(bids, True), levels(asks, False)
    if not bids or not asks or bids[0][0] >= asks[0][0]:
        raise ValueError('Empty or crossed orderbook')
    return {'bids': bids, 'asks': asks, 'time_ms': int(stamp)}


def vwap(levels, quantity):
    remaining, total = quantity, D(0)
    for price, size in levels:
        taken = min(remaining, size)
        total += taken * price
        remaining -= taken
        if remaining == 0:
            return total / quantity
    raise ValueError('Insufficient orderbook depth')


def collect(leg, start, end):
    client = Client(leg['exchange'])
    snapshot = client.snapshot(leg['symbol'])
    raw = client.orderbook(leg['symbol'])
    multiplier = '1'
    if leg['exchange'] == 'okx':
        instrument = next(x for x in client.instruments() if x['instId'] == leg['symbol'])
        if instrument['ctValCcy'] != instrument['instFamily'].split('-')[0]:
            raise ValueError('Unsupported OKX contract value currency')
        multiplier = str(decimal(instrument['ctVal']) * decimal(instrument.get('ctMult') or '1'))
    observation = dict(exchange=leg['exchange'], symbol=leg['symbol'], snapshot=snapshot,
                       raw_book=raw, quantity_multiplier=multiplier, received_at_ms=now_ms())
    # History failure must not discard a successfully collected market observation.
    try:
        events = client.funding_history(leg['symbol'], start, end)
        observation['history_error'] = None
    except Exception as exc:
        events = []
        observation['history_error'] = str(exc)
    return observation, events


def long_term(histories, current):
    results = []
    for days in [7, 30, 90]:
        start = current - days * DAY
        rows = [[x for x in h if start <= x['funding_time_ms'] <= current] for h in histories]
        coverage = []
        for events in rows:
            times = sorted(x['funding_time_ms'] for x in events)
            coverage.append(dict(count=len(times), first_ms=times[0] if times else None,
                                 last_ms=times[-1] if times else None,
                                 max_gap_ms=max((b-a for a,b in zip(times,times[1:])), default=None)))
        # Boundary proximity alone never establishes full historical coverage.
        sufficient = all(c['count'] >= 2 and c['first_ms'] <= start + DAY
                         and c['last_ms'] >= current - DAY for c in coverage)
        sums = [sum((decimal(x['funding_rate']) for x in h), D(0)) for h in rows]
        for long_idx in [0, 1]:
            short_idx = 1 - long_idx
            daily = []
            run_lengths = []
            streak = 0
            for day in range((start // DAY) + 1, current // DAY):
                values = [[x for x in h if x['funding_time_ms'] // DAY == day] for h in rows]
                # Do not equate missing events with zero funding.
                if all(values):
                    totals = [sum((decimal(x['funding_rate']) for x in h), D(0)) for h in values]
                    value = totals[short_idx] - totals[long_idx]
                    daily.append(value)
                    streak = streak + 1 if value < 0 else 0
                    run_lengths.append(streak)
                else:
                    streak = 0
            longest = max(run_lengths, default=0)
            positives = [x for x in daily if x > 0]
            results.append(dict(days=days, long_leg=long_idx, short_leg=short_idx,
                status='observation' if sufficient else 'insufficient_data', coverage=coverage,
                cumulative_rate_spread=str(sums[short_idx]-sums[long_idx]) if all(rows) else None,
                annualized_rate_spread=str(annualize(sums[short_idx]-sums[long_idx], days*DAY)) if all(rows) else None,
                observed_full_days=len(daily), positive_day_fraction=sum(x>0 for x in daily)/len(daily) if daily else None,
                longest_negative_run_observed_days=longest if daily else None,
                worst_observed_day=str(min(daily)) if daily else None,
                largest_positive_day_share=str(max(positives)/sum(positives)) if positives else None,
                limitations=['Fixed-notional funding proxy, not PnL',
                             'Intraday gaps and historical schedules not verified',
                             'Missing dates interrupt evidence; no long-term eligibility inferred']))
    return results


def short_term(observations, config, current):
    reasons = []
    snapshots = [o['snapshot'] for o in observations]
    books = [normalize_book(o['exchange'], o['raw_book'], o['quantity_multiplier']) for o in observations]
    for snapshot, book in zip(snapshots, books):
        for stamp in [snapshot['received_at_ms'], snapshot.get('source_time_ms'), book['time_ms']]:
            if stamp is not None and not 0 <= current - stamp <= config['max_data_age_ms']:
                reasons.append('stale_or_future_timestamp')
        if snapshot['funding_time_ms'] <= current or snapshot['interval_ms'] <= 0:
            reasons.append('expired_or_invalid_funding_schedule')
    if abs(books[0]['time_ms']-books[1]['time_ms']) > config['max_book_skew_ms']:
        reasons.append('orderbooks_not_synchronized')
    if reasons:
        return {'status': 'insufficient_data', 'reasons': sorted(set(reasons)), 'windows': []}
    quantity = decimal(config['quantity'])
    prices = [dict(buy=vwap(b['asks'], quantity), sell=vwap(b['bids'], quantity)) for b in books]
    horizon = current + config['horizon_hours'] * 3600000
    buffer = config['exit_buffer_ms']
    events = []
    for i, snapshot in enumerate(snapshots):
        stamp = snapshot['funding_time_ms']
        basis = snapshot['index_price'] if observations[i]['exchange'] == 'hyperliquid' else snapshot['mark_price']
        while stamp <= horizon:
            events.append(dict(leg=i, time_ms=stamp, rate=snapshot['funding_rate'],
                               notional=str(quantity * decimal(basis)),
                               estimate='current_rate_and_price_held_constant'))
            stamp += snapshot['interval_ms']
    candidates = {e['time_ms'] + buffer for e in events} | {e['time_ms'] - buffer for e in events}
    windows = []
    fees_known = all(x.get('fee_rate') is not None for x in config['legs'])
    risk = config.get('basis_risk_budget_quote')
    for exit_ms in sorted(candidates):
        if exit_ms <= current or exit_ms > horizon:
            continue
        if any(abs(exit_ms-e['time_ms']) < buffer for e in events):
            continue
        included = [e for e in events if current < e['time_ms'] < exit_ms]
        if not included:
            continue
        for long_idx in [0, 1]:
            flows = [dict(e, cashflow=str(decimal(e['notional'])*decimal(e['rate'])*
                                         (-1 if e['leg']==long_idx else 1))) for e in included]
            funding = sum((decimal(e['cashflow']) for e in flows), D(0))
            friction = quantity * sum((p['buy']-p['sell'] for p in prices), D(0))
            fees = sum((quantity*(p['buy']+p['sell'])*decimal(l['fee_rate'])
                        for p,l in zip(prices,config['legs'])), D(0)) if fees_known else None
            net = funding-friction-fees-decimal(risk) if fees is not None and risk is not None else None
            windows.append(dict(long_leg=long_idx, short_leg=1-long_idx, exit_ms=exit_ms,
                funding_events=flows, static_funding_quote=str(funding),
                annualization_notional=str(quantity*decimal(snapshots[long_idx]['mark_price'])),
                annualization_duration_ms=exit_ms-current,
                gross_apr=str(annualize(funding/(quantity*decimal(snapshots[long_idx]['mark_price'])), exit_ms-current)),
                scenario_net_apr=str(annualize(net/(quantity*decimal(snapshots[long_idx]['mark_price'])), exit_ms-current)) if net is not None else None,
                current_roundtrip_spread_cost=str(friction), roundtrip_fees_quote=str(fees) if fees is not None else None,
                scenario_net_after_budget=str(net) if net is not None else None,
                entry_basis=str(prices[1-long_idx]['sell']-prices[long_idx]['buy']),
                status='observation', executable=False))
    windows.sort(key=lambda w: decimal(w['scenario_net_after_budget'] or w['static_funding_quote']), reverse=True)
    return dict(status='observation', windows=windows, reasons=[
        'Static scenario, not a forecast', 'Future exit basis unknown',
        'Contract qualification and account execution capability not established',
        'USD approximation: USDT/USDC treated at parity',
        'Missing fee or risk budget leaves scenario net null' if not fees_known or risk is None else 'Risk budget supplied by user'])



def display_top10(report):
    short = report['short_term']
    windows = short['windows'][:10]
    print(f"短期机会 Top {len(windows)} / {short.get('total_windows', len(short['windows']))}"
          f" · {short['status']} · 365天单利年化，分母为做多腿入场标记名义本金")
    table_rows = []
    for rank, window in enumerate(windows, 1):
        legs = report['config']['legs']
        long_leg, short_leg = legs[window['long_leg']], legs[window['short_leg']]
        direction = (f"{long_leg['exchange']}:{long_leg['symbol']} → "
                     f"{short_leg['exchange']}:{short_leg['symbol']}")
        exit_time = datetime.fromtimestamp(window['exit_ms']/1000, timezone.utc).strftime('%m-%d %H:%M:%S')
        funding = f"{decimal(window['gross_apr'])*100:.2f}%"
        net = window['scenario_net_apr']
        net_text = f"{decimal(net)*100:.2f}%" if net is not None else '未配置费用/风险预算'
        table_rows.append([rank, direction, exit_time, funding, net_text])
    print_table(['排名', '做多 → 做空', '退出时间 UTC', '毛年化 APR', '净情景年化 APR'],
                table_rows, right_align=(0, 3, 4))
    if not windows:
        print('暂无有效窗口：' + '; '.join(short.get('reasons', [])))
    if report['errors']:
        print('查询错误：' + json.dumps(report['errors'], ensure_ascii=False))
    print('按净收益情景排序；未配置时按毛资金费排序。年化不是可持续收益或保证金收益率；仅供观察。', flush=True)


def run(config, store, days, rounds, interval, output):
    validate(config)
    cursors = [None, None]
    for iteration in range(rounds):
        current = now_ms()
        start = current - days * DAY
        observations = []
        errors = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(collect, leg, cursors[i] or start, current)
                       for i, leg in enumerate(config['legs'])]
            for i, future in enumerate(futures):
                try:
                    observation, events = future.result()
                    store.save(observation, events)
                    observations.append(observation)
                    if observation['history_error']:
                        errors.append({'leg': i, 'history_error': observation['history_error']})
                    else:
                        cursors[i] = current - DAY  # overlap catches late settlement records
                except Exception as exc:
                    observations.append(None)
                    errors.append({'leg': i, 'error': str(exc)})
        report_time = now_ms()
        histories = [store.history(leg, report_time - 90*DAY, report_time) for leg in config['legs']]
        try:
            short = short_term(observations, config, report_time) if all(observations) else {
                'status': 'insufficient_data', 'windows': [], 'reasons': ['collection_failed']}
        except (ValueError, KeyError) as exc:
            short = {'status': 'insufficient_data', 'windows': [], 'reasons': [str(exc)]}
        report = dict(created_at_ms=report_time, name=config['name'], config=config,
                      mode='read_only', errors=errors, long_term=long_term(histories, report_time),
                      short_term=short)
        store.report(report)
        report['short_term'] = dict(short, total_windows=len(short['windows']),
                                    windows=short['windows'][:10])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
        display_top10(report)
        if iteration + 1 < rounds:
            time.sleep(interval)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, help='Optional: monitor one configured pair instead of all markets')
    parser.add_argument('--db', default='data/monitor.sqlite3')
    parser.add_argument('--output', type=Path, default=Path('data/monitor_report.json'))
    parser.add_argument('--history-days', type=int, default=90)
    parser.add_argument('--rounds', type=int, default=0, help='0: continuously (all-market mode)')
    parser.add_argument('--interval', type=int, default=60)
    args = parser.parse_args()
    if not 1 <= args.history_days <= 90 or args.rounds < 0 or args.interval < 10:
        parser.error('history-days: 1..90, rounds >= 0, interval >= 10 seconds')
    store = Store(args.db)
    try:
        if args.config:
            run(json.loads(args.config.read_text()), store, args.history_days, args.rounds or 1, args.interval, args.output)
        else:
            from .market_monitor import run_market
            run_market(store, args.history_days, args.rounds, args.interval, args.output)
    finally:
        store.db.close()


if __name__ == '__main__':
    main()
