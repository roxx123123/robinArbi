"""Bulk market discovery and continuous read-only funding radar."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from decimal import Decimal
import json
import sys
import time

from .clients import Client, now_ms
from .terminal import print_table
from .monitor import DAY, annualize, decimal, long_term

HOUR = 3600000


def binance_market():
    client = Client('binance')
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(client._request, path) for path in
                   ['/fapi/v1/exchangeInfo', '/fapi/v1/premiumIndex', '/fapi/v1/fundingInfo']]
        metadata, contexts, adjustments = [f.result() for f in futures]
    instruments = {x['symbol']: x for x in metadata['symbols']
                   if x['contractType'] in ('PERPETUAL', 'TRADIFI_PERPETUAL') and x['status'] == 'TRADING'}
    adjustments = {x['symbol']: x for x in adjustments}
    received = now_ms()
    rows = []
    for context in contexts:
        symbol = context['symbol']
        if symbol not in instruments:
            continue
        instrument = instruments[symbol]
        adjustment = adjustments.get(symbol)
        rows.append(dict(exchange='binance', symbol=symbol, asset=instrument['baseAsset'],
                         quote=instrument['quoteAsset'], dex='', rate=context['lastFundingRate'],
                         interval_ms=int(adjustment['fundingIntervalHours'] if adjustment else 8)*HOUR,
                         next_ms=int(context['nextFundingTime']), mark=context['markPrice'],
                         source_ms=int(context['time']), received_ms=received,
                         interval_source='fundingInfo' if adjustment else 'documented_default',
                         raw={'instrument': instrument, 'context': context, 'adjustment': adjustment}))
    return rows


def hl_dex(dex):
    client = Client('hyperliquid')
    metadata, contexts = client._request(body={'type': 'metaAndAssetCtxs', 'dex': dex})
    received = now_ms()
    if len(metadata['universe']) != len(contexts):
        raise ValueError('Metadata/context length mismatch: '+dex)
    return [dict(exchange='hyperliquid', symbol=m['name'], asset=m['name'].split(':')[-1],
                 dex=dex, quote='collateral_index:'+str(metadata.get('collateralToken', 0)),
                 rate=c['funding'], interval_ms=HOUR, next_ms=(received//HOUR+1)*HOUR,
                 mark=c['markPx'], source_ms=None, received_ms=received,
                 funding_time_source='inferred_from_local_clock',
                 raw={'instrument': m, 'context': c, 'collateralToken': metadata.get('collateralToken')})
            for m,c in zip(metadata['universe'], contexts) if not m.get('isDelisted', False)]


def fetch_market():
    rows, errors = [], []
    with ThreadPoolExecutor(max_workers=3) as pool:
        pending = {pool.submit(binance_market): 'binance', pool.submit(hl_dex, ''): 'hyperliquid:native'}
        try:
            dexs = Client('hyperliquid')._request(body={'type': 'perpDexs'})
            for dex in dexs:
                if dex:
                    pending[pool.submit(hl_dex, dex['name'])] = 'hyperliquid:'+dex['name']
        except Exception as exc:
            errors.append({'scope': 'dex_discovery', 'error': str(exc)})
        for future in as_completed(pending):
            try:
                rows.extend(future.result())
            except Exception as exc:
                errors.append({'scope': pending[future], 'error': str(exc)})
    return rows, errors


def matching_pairs(rows, current, max_age_ms=60000):
    """Exact names only. These are research candidates, not verified hedges."""
    valid, rejected = [], []
    for row in rows:
        try:
            stamp = row['source_ms'] if row['source_ms'] is not None else row['received_ms']
            if not 0 <= current-stamp <= max_age_ms:
                raise ValueError('stale_or_future_data')
            if row['next_ms'] <= current or row['interval_ms'] <= 0 or decimal(row['mark']) <= 0:
                raise ValueError('invalid_or_expired_schedule')
            decimal(row['rate'])
            valid.append(row)
        except (ValueError, KeyError, ArithmeticError) as exc:
            rejected.append({'symbol': row['symbol'], 'exchange': row['exchange'], 'reason': str(exc)})
    binance = {}
    for row in valid:
        # Other quotes are collected but not compared assuming USD parity.
        if row['exchange']=='binance' and row['quote'] in ('USDT','USDC','USD1'):
            binance.setdefault(row['asset'], []).append(row)
    pairs = [(b,h) for h in valid if h['exchange']=='hyperliquid'
             for b in binance.get(h['asset'], [])]
    return sorted(pairs, key=lambda p:(p[0]['symbol'],p[1]['symbol'])), rejected


def pair_id(pair):
    return pair[0]['symbol']+' / '+pair[1]['symbol']


def best_window(pair, current, horizon_hours=8, buffer_ms=120000):
    events = []
    for i,row in enumerate(pair):
        stamp = row['next_ms']
        while stamp <= current+horizon_hours*HOUR:
            events.append((stamp,i,decimal(row['rate'])))
            stamp += row['interval_ms']
    best = None
    exits = {t-buffer_ms for t,_,_ in events} | {t+buffer_ms for t,_,_ in events}
    for exit_ms in sorted(exits):
        if not current < exit_ms <= current+horizon_hours*HOUR:
            continue
        if any(abs(exit_ms-t)<buffer_ms for t,_,_ in events):
            continue
        included = [(t,i,r) for t,i,r in events if current<t<exit_ms]
        if not included:
            continue
        totals = [sum((r for _,i,r in included if i==j), Decimal(0)) for j in [0,1]]
        long_idx = 0 if totals[1]>=totals[0] else 1
        spread = abs(totals[1]-totals[0])
        if spread <= 0:
            continue
        if best is None or spread>decimal(best['gross_rate_spread']):
            best = dict(pair=pair_id(pair), long_exchange=pair[long_idx]['exchange'],
                        long_symbol=pair[long_idx]['symbol'], short_exchange=pair[1-long_idx]['exchange'],
                        short_symbol=pair[1-long_idx]['symbol'], exit_ms=exit_ms,
                        gross_rate_spread=str(spread), gross_per_10000=str(spread*10000),
                        gross_apr=str(annualize(spread, exit_ms-current)),
                        annualization_duration_ms=exit_ms-current,
                        venue_aprs=[str(annualize(x['rate'], x['interval_ms'])) for x in pair],
                        rates=[x['rate'] for x in pair], intervals_hours=[x['interval_ms']/HOUR for x in pair],
                        next_times_ms=[x['next_ms'] for x in pair],
                        mark_basis_fraction=str(decimal(pair[1]['mark'])/decimal(pair[0]['mark'])-1),
                        events=[{'time_ms':t,'leg':i,'rate':str(r)} for t,i,r in included],
                        status='unverified_observation', net_pnl=None, executable=False)
    return best


def update_history(pair, store, days, cursors):
    errors = []
    end = now_ms()
    for row in pair:
        key=(row['exchange'],row['symbol'])
        start=cursors.get(key, end-days*DAY)
        try:
            events=Client(row['exchange']).funding_history(row['symbol'],start,end)
            with store.db:
                store.db.executemany('INSERT OR REPLACE INTO funding VALUES(?,?,?,?)',
                    [(e['exchange'],e['symbol'],e['funding_time_ms'],json.dumps(e)) for e in events])
            cursors[key]=end-DAY
        except Exception as exc:
            errors.append({'scope':'history:'+':'.join(key),'error':str(exc)})
    return errors


def report_for(rows, errors, store):
    current=now_ms()
    pairs,rejected=matching_pairs(rows,current)
    short=[]
    long=[]
    for pair in pairs:
        candidate=best_window(pair,current)
        if candidate:
            short.append(candidate)
        histories=[store.history(row,current-90*DAY,current) for row in pair]
        # Long-term ordering is historical 30-day carry only, never current APR.
        metrics=[m for m in long_term(histories,current) if m['days']==30]
        for metric in metrics:
            if metric['status']=='observation' and metric['cumulative_rate_spread'] is not None:
                if decimal(metric['cumulative_rate_spread'])>0:
                    long.append(dict(pair=pair_id(pair), metric=metric,
                        long_exchange=pair[metric['long_leg']]['exchange'],
                        status='historical_funding_only_not_stable_income'))
    short.sort(key=lambda x:decimal(x['gross_rate_spread']),reverse=True)
    long.sort(key=lambda x:decimal(x['metric']['cumulative_rate_spread']),reverse=True)
    return dict(created_at_ms=current, mode='read_only_all_market',
                counts={'binance':sum(x['exchange']=='binance' for x in rows),
                        'hyperliquid':sum(x['exchange']=='hyperliquid' for x in rows),
                        'matched_pairs':len(pairs),'short_candidates':len(short),
                        'long_candidates_with_30d_boundaries':len(long)},
                errors=errors, rejected=rejected, short_term=short[:10],long_term=long[:10],
                limitations=['Exact ticker match only; identity, multiplier and reference contract unverified',
                             'HIP-3 collateral varies; values are USD-equivalent rate proxies',
                             'Gross funding only: no orderbook, fees, future basis or profitability validation',
                             'Future rates held constant; no stable income claim',
                             'No fuzzy aliases or automatic 1000/k unit conversion']), pairs


def display(report, clear=True):
    if clear and sys.stdout.isatty():
        print('\033[2J\033[H',end='')
    stamp=datetime.fromtimestamp(report['created_at_ms']/1000,timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
    c=report['counts']
    print(f"{stamp} | Binance {c['binance']} | HL {c['hyperliquid']} | 同名候选 {c['matched_pairs']}")
    print('短期毛资金费窗口 Top 10（365天单利年化；单腿名义本金口径，不含费用/基差）')
    short_rows = []
    for rank,row in enumerate(report['short_term'],1):
        rates=[f"{decimal(r)*100:.2f}%" for r in row['venue_aprs']]
        exit_time=datetime.fromtimestamp(row['exit_ms']/1000,timezone.utc).strftime('%m-%d %H:%M')
        direction = 'B → HL' if row['long_exchange']=='binance' else 'HL → B'
        short_rows.append([rank, row['pair'], direction, rates[0], rates[1],
                           exit_time, f"{decimal(row['gross_apr'])*100:.2f}%"])
    print_table(['排名', '合约对', '多 → 空', 'Binance APR', 'HL APR', '退出 UTC', '窗口 APR'],
                short_rows, right_align=(0, 3, 4, 6))
    print('B = Binance，HL = Hyperliquid')
    if not report['short_term']:
        print('暂无有效候选；检查覆盖和查询错误。')
    print('\n长期候选 Top 10（历史30天折算单利年化，未验证基差/稳定性）')
    long_rows = []
    for rank,row in enumerate(report['long_term'],1):
        metric=row['metric']
        long_rows.append([rank, row['pair'], row['long_exchange'],
                          f"{decimal(metric['annualized_rate_spread'])*100:.2f}%",
                          metric['longest_negative_run_observed_days']])
    print_table(['排名', '合约对', '做多平台', '历史 APR', '最长负收益日'],
                long_rows, right_align=(0, 3, 4))
    if not report['long_term']:
        print('历史证据不足，正在分批补齐；不使用实时费率冒充长期收益。')
    for error in report['errors']:
        print('查询失败/局部覆盖：'+json.dumps(error,ensure_ascii=False))
    print(f"剔除过期/无效数据 {len(report['rejected'])} 条。年化不可视为可持续收益，非保证金收益率。名称匹配未证明可对冲。Ctrl+C 停止。",flush=True)


def run_market(store, days, rounds, interval, output):
    cursors={}
    rotation=0
    iteration=0
    with store.db:
        store.db.execute('CREATE TABLE IF NOT EXISTS market_scans '
                         '(id INTEGER PRIMARY KEY, created_ms INTEGER, payload TEXT)')
    try:
        while rounds==0 or iteration<rounds:
            started=time.monotonic()
            print('正在获取 Binance / Hyperliquid 全市场费率…',flush=True)
            rows,errors=fetch_market()
            with store.db:
                store.db.execute('INSERT INTO market_scans(created_ms,payload) VALUES(?,?)',
                                 (now_ms(),json.dumps({'rows':rows,'errors':errors})))
            report,pairs=report_for(rows,errors,store)
            # Show live rates before potentially slow historical backfill.
            display(report)
            store.report(report)
            output.parent.mkdir(parents=True,exist_ok=True)
            temporary=output.with_suffix(output.suffix+'.tmp')
            temporary.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
            temporary.replace(output)
            if pairs:
                history_errors=update_history(pairs[rotation%len(pairs)],store,days,cursors)
                rotation+=1
                if history_errors:
                    print('历史补齐：'+json.dumps(history_errors,ensure_ascii=False),flush=True)
            iteration+=1
            if rounds==0 or iteration<rounds:
                time.sleep(max(0,interval-(time.monotonic()-started)))
    except KeyboardInterrupt:
        print('\n监控已停止，已采集数据已保留。',flush=True)
