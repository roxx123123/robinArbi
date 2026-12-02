"""Run read-only monitoring: python3 -m funding_arbi.spot_monitor."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from decimal import Decimal as D
import json
import re
import html
import os
from pathlib import Path
import sys
import time
from urllib.request import Request, urlopen

from .env import load_local_env
from .spot import sources, networks, routes, fees, presentation, catalog, balances
from .spot.engine import connect, discover, evaluate, update_alerts

DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / 'configs' / 'spot_monitor.json'


def lock_database(lock):
    if os.name == 'nt':
        import msvcrt
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def load_config(path):
    config = json.loads(DEFAULT_CONFIG.read_text(encoding='utf-8-sig'))
    if path:
        config.update(json.loads(Path(path).read_text(encoding='utf-8-sig')))
    config['venues'] = [v for v in config['venues'] if v != 'mexc']
    if config.get('funding_venue') == 'mexc':
        raise ValueError('MEXC is disabled; choose another funding_venue')
    if not config['venues'] or len(set(config['venues'])) != len(config['venues']) or set(config['venues']) - set(sources.VENUES):
        raise ValueError('venues must be a nonempty unique subset of supported venues')
    for key in ('interval_seconds', 'max_age_seconds', 'max_skew_seconds', 'dex_pages',
                'confirm_rounds', 'max_signal_gap_seconds', 'alert_cooldown_seconds',
                'telegram_max_per_round', 'alert_expiry_seconds', 'retention_hours', 'network_cache_seconds', 'fee_cache_seconds', 'summary_interval_seconds'):
        if not isinstance(config[key], (int, float)) or config[key] <= 0:
            raise ValueError(key + ' must be positive')
    for key in ('dex_pages', 'confirm_rounds', 'depth_candidates', 'telegram_max_per_round', 'network_candidates'):
        if type(config[key]) is not int or config[key] < (0 if key == 'depth_candidates' else 1):
            raise ValueError(key + ' must be an integer in range')
    for key in ('budget', 'min_spread', 'max_spread', 'min_dex_liquidity'):
        value = D(str(config[key]))
        if not value.is_finite() or value <= 0:
            raise ValueError(key + ' must be finite and positive')
    if D(str(config['max_spread'])) <= D(str(config['min_spread'])):
        raise ValueError('max_spread must exceed min_spread')
    for key in ('alert_depth_only', 'telegram', 'store_raw', 'alert_require_network'):
        if type(config[key]) is not bool:
            raise ValueError(key + ' must be boolean')
    for rate in config['fee_rates'].values():
        if not D(str(rate)).is_finite() or not 0 <= D(str(rate)) < 1:
            raise ValueError('fee rates must be in [0,1)')
    for costs in config['route_costs'].values():
        for key in ('total_quote_cost', 'price_risk_fraction'):
            if key in costs and (not D(str(costs[key])).is_finite() or D(str(costs[key])) < 0):
                raise ValueError('route costs must be finite and nonnegative')
    if config['funding_venue'] is not None and config['funding_venue'] not in sources.VENUES:
        raise ValueError('funding_venue must be a supported venue or null')
    if config['transport_risk_fraction'] is not None:
        risk = routes.number(config['transport_risk_fraction'])
        if risk is None or risk >= 1:
            raise ValueError('transport_risk_fraction must be in [0,1) or null')
    urgent = routes.number(config['urgent_min_return'])
    if urgent is None or urgent >= 1:
        raise ValueError('urgent_min_return must be in [0,1)')
    return config


def scan(config, catalog_db=None):
    assets = balances.collect(config['venues'])
    results, rows, coverage = [], [], []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(sources.fetch, venue, config): venue for venue in config['venues']}
        for future in as_completed(futures):
            venue = futures[future]
            try:
                result = future.result()
                results.append(result)
                rows.extend(result['rows'])
                coverage.append(dict(venue=venue, status=('partial' if result['rows'] else 'error') if result['errors'] else ('ok' if result['rows'] else 'empty'),
                                     markets=len(result['rows']), scope=result['scope'], errors=result['errors']))
            except Exception as exc:
                coverage.append(dict(venue=venue, status='error', markets=0,
                                     errors=[type(exc).__name__ + ': ' + str(exc)]))
    candidates, rejected = discover(rows, config, sources.now_ms())
    selected = [c for c in candidates if c['status'] == 'observation']
    pairs = {(c[side]['venue'], c['asset']) for c in selected for side in ('buy', 'sell')}
    if catalog_db is not None:
        pairs.update((r['venue'], r['base']) for r in rows if r['venue'] in networks.BULK)
    if config['funding_venue']:
        pairs.update((v, c['quote']) for c in selected
                     for v in (config['funding_venue'], c['buy']['venue'], c['sell']['venue']))
    metadata = networks.collect(pairs, sources.now_ms(), config['network_cache_seconds'])
    if catalog_db is not None:
        catalog.save(catalog_db, rows, metadata, networks._cache)
    books, depth_errors, targets = {}, [], set()
    research = [c for c in candidates if c['status'] == 'observation']
    route_states = {c['key']: networks.compatible(metadata.get((c['buy']['venue'], c['asset'])),
                    metadata.get((c['sell']['venue'], c['asset'])), sources.now_ms(),
                    config['network_cache_seconds'])['status'] for c in research}
    research = [c for c in research if route_states[c['key']] != 'blocked']
    research.sort(key=lambda c: route_states[c['key']] != 'network_verified')
    fee_data = fees.collect({(c[side]['venue'], c[side]['market']) for c in research[:config['network_candidates']]
                             for side in ('buy','sell')}, sources.now_ms(), config['fee_cache_seconds'])
    eligible = [c for c in research if c['buy']['venue'] not in sources.DEXES and
                c['sell']['venue'] not in sources.DEXES and
                c['buy']['venue'] != 'jupiter' and c['sell']['venue'] != 'jupiter']
    for c in eligible[:config['depth_candidates']]:
        targets.update((c[side]['venue'], c[side]['market']) for side in ('buy', 'sell'))
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {pool.submit(sources.orderbook, *key): key for key in targets}
        for future in as_completed(futures):
            key = futures[future]
            try:
                books[key] = future.result()
            except Exception as exc:
                depth_errors.append(dict(venue=key[0], market=key[1], error=type(exc).__name__ + ': ' + str(exc)))
    now = sources.now_ms()
    # Recheck freshness after potentially slow depth requests; never use previous-round data.
    candidates, rejected = discover(rows, config, now)
    evaluated = [routes.enrich(evaluate(c, books, config, now), metadata, books, config, now, fee_data) for c in candidates]
    evaluated.sort(key=lambda c: (c['status'] != 'observation', c['asset_route']['status'] != 'network_verified', not c['depth_checked'], -D(c['spread'])))
    balances.value_accounts(assets, rows, now, config)
    report = dict(at_ms=now, at_utc=datetime.fromtimestamp(now/1000, timezone.utc).isoformat(),
                  mode='read_only_research', executable=False, budget=str(config['budget']), assets=assets,
                  coverage=sorted(coverage, key=lambda c: config['venues'].index(c['venue'])),
                  observed_markets=len(rows), stale_rows=rejected, depth_errors=depth_errors,
                  total_candidates=len(evaluated), opportunities=evaluated,
                  top5=presentation.top_tokens(evaluated), diagnostics=presentation.diagnostics(evaluated, config))
    report['watchlist_top5'] = presentation.watch_tokens(evaluated, report['top5'])
    evidence = dict(fees=list(fee_data.values()), networks=list(metadata.values()), sources=results, books=[dict(venue=k[0], market=k[1], **v) for k, v in books.items()])
    return report, evidence


def alert_text(event):
    if event['kind'] == 'summary':
        r = event['report']
        return presentation.render(r['top5'], r['at_utc'], coverage=r['coverage'], diagnostics=r.get('diagnostics'), watchlist=r.get('watchlist_top5', []), assets=r.get('assets'))
    groups = event.get('groups') or presentation.top_tokens([event['candidate']])
    stamp = datetime.fromtimestamp(event['at_ms']/1000, timezone.utc).isoformat()
    return presentation.render(groups, stamp, '机会即时提醒 #{}'.format(event.get('id','?')),
                               watchlist=event.get('watchlist_top5', []), assets=event.get('assets'))


def alert_messages(event):
    """Render three independent sections; split long sections without mixing them."""
    if event['kind'] == 'summary':
        r = event['report']
        groups, stamp = r['top5'], r['at_utc']
        coverage, diagnostics = r.get('coverage'), r.get('diagnostics')
        assets, watchlist = r.get('assets'), r.get('watchlist_top5', [])
        title = '5分钟汇总'
    else:
        groups = event.get('groups') or presentation.top_tokens([event['candidate']])
        stamp = datetime.fromtimestamp(event['at_ms']/1000, timezone.utc).isoformat()
        coverage = diagnostics = None
        assets, watchlist = event.get('assets'), event.get('watchlist_top5', [])
        title = '机会即时提醒'
    asset_text = presentation.render([], stamp, title, assets=assets or [])
    heading, _, asset_body = asset_text.partition('\n')
    asset_body = asset_body.partition('\n一、已核验套利路径')[0].strip()
    primary = presentation.render(groups, stamp, title, coverage=coverage, diagnostics=diagnostics)
    primary_body = primary.partition('\n')[2].replace('一、已核验套利路径', '已核验套利路径', 1)
    watch = presentation.render([], stamp, title, watchlist=watchlist)
    watch_body = watch.partition('二、其他关注 Top 5')[2].strip()
    sections = [('账户价值',asset_body),('已核验套利路径',primary_body),('其他关注 Top 5',watch_body)]
    for index,(name,body) in enumerate(sections,1):
        header = '{} {}/3 {} · {}'.format(('🔵','🟢','🟡')[index-1],index,name,heading)
        parts = list(presentation.chunks(body, 1800-len(header)-60))
        for part_index,part in enumerate(parts,1):
            suffix = ' · 续 {}/{}'.format(part_index,len(parts)) if len(parts)>1 else ''
            footer = '\n\n～～～～ 本次通知结束 ～～～～' if index == 3 and part_index == len(parts) else ''
            yield header+suffix+'\n━━━━━━━━━━━━━━━━\n'+part+footer


def telegram_html(part, first=True):
    """Use supported Telegram HTML; escape all externally sourced text."""
    lines = part.splitlines()
    result, table_lines = [], []
    def flush_table():
        if table_lines:
            result.append('<pre>'+html.escape('\n'.join(table_lines))+'</pre>')
            table_lines.clear()
    for index,line in enumerate(lines):
        if ' | ' in line or re.fullmatch(r'[-+]+',line):
            table_lines.append(line)
            continue
        flush_table()
        escaped = html.escape(line)
        if (index == 0 and first) or re.match(r'^(?:◆ )?\d+\. .+ · ',line) or line.startswith(
                ('账户资产','已核验套利路径','候选路径','未入选原因','💰','🧾','🔗')):
            result.append('<b>'+escaped+'</b>')
        elif line.startswith(('已接入持仓','毛=','按链及完整合约','¹提币费','API=','仅列同链')):
            result.append('<i>'+escaped+'</i>')
        elif line.startswith('暂无'):
            result.append('ℹ️ '+escaped)
        else:
            result.append(escaped)
    flush_table()
    return '\n'.join(result)


def deliver_telegram(db, config, now, active_keys=None, watchlist=None, assets=None):
    if not config['telegram']:
        return []
    token, chat = os.environ.get('TELEGRAM_BOT_TOKEN'), os.environ.get('TELEGRAM_CHAT_ID')
    if not token or not chat:
        return ['Telegram disabled: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing']
    cutoff = now - config['alert_expiry_seconds']*1000
    db.execute("UPDATE alerts SET delivery='expired' WHERE delivery IN ('pending','failed') AND at_ms<?", (cutoff,))
    pending = db.execute("SELECT id,payload FROM alerts WHERE delivery IN ('pending','failed') ORDER BY CASE WHEN kind='summary' THEN 1 ELSE 0 END, at_ms DESC, id DESC LIMIT ?",
                         (config['telegram_max_per_round'],)).fetchall()
    errors = []
    for alert_id, payload in pending:
        event = json.loads(payload)
        event['id'] = alert_id
        if assets is not None:
            if event['kind'] == 'summary': event['report']['assets'] = assets
            else: event['assets'] = assets
        if event['kind'] == 'summary':
            if now-event['at_ms'] > config['max_age_seconds']*1000:
                db.execute("UPDATE alerts SET delivery='expired' WHERE id=?", (alert_id,))
                continue
        else:
            if watchlist is not None:
                event['watchlist_top5'] = watchlist
            wanted = set(event.get('candidate_keys', [event['candidate']['key']]))
            if isinstance(active_keys, dict):
                valid = [c for key,c in active_keys.items() if key in wanted and presentation.good(c,config)]
                if valid:
                    event['candidate'] = valid[0]
                    valid_keys = {c['key'] for c in valid}
                    event['groups'] = [g for g in presentation.top_tokens(list(active_keys.values()))
                                       if any(c['key'] in valid_keys for c in g['paths'])]
                else:
                    db.execute("UPDATE alerts SET delivery='obsolete' WHERE id=?", (alert_id,))
                    continue
            if (active_keys is not None and not wanted.intersection(active_keys)) or not routes.alert_eligible(event['candidate'], config):
                db.execute("UPDATE alerts SET delivery='obsolete' WHERE id=?", (alert_id,))
                continue
        # No token, URL or upstream response body is ever printed or persisted.
        try:
            for index, part in enumerate(alert_messages(event)):
                if index:
                    time.sleep(1.1)
                req = Request('https://api.telegram.org/bot' + token + '/sendMessage',
                              data=json.dumps(dict(chat_id=chat, text=telegram_html(part),
                                                   parse_mode='HTML')).encode(),
                              headers={'Content-Type': 'application/json'})
                with urlopen(req, timeout=10) as response:
                    result = json.load(response)
                if not result.get('ok'):
                    raise RuntimeError('Telegram rejected message')
            db.execute("UPDATE alerts SET delivery='sent' WHERE id=?", (alert_id,))
        except Exception:
            db.execute("UPDATE alerts SET delivery='failed' WHERE id=?", (alert_id,))
            errors.append('Telegram delivery failed for alert #{}; retry next round until expiry'.format(alert_id))
            break
    return errors


def display(report):
    print(presentation.render(report['top5'], report['at_utc'], coverage=report['coverage'], diagnostics=report.get('diagnostics'), watchlist=report.get('watchlist_top5', []), assets=report.get('assets')), flush=True)


def bundle_events(db, events, groups, watchlist=None, assets=None):
    if not events:
        return
    db.execute("UPDATE alerts SET delivery='obsolete' WHERE kind='summary' AND delivery IN ('pending','failed')")
    event = dict(events[0], groups=groups, watchlist_top5=watchlist or [], assets=assets,
                 candidate_keys=[e['candidate']['key'] for e in events],
                 bundled_ids=[e['id'] for e in events[1:]])
    db.execute('UPDATE alerts SET payload=? WHERE id=?', (json.dumps(event), event['id']))
    for other in events[1:]:
        db.execute("UPDATE alerts SET delivery='bundled' WHERE id=?", (other['id'],))


def queue_summary(db, report):
    db.execute("UPDATE alerts SET delivery='obsolete' WHERE kind='summary' AND delivery IN ('pending','failed')")
    event = dict(kind='summary', at_ms=report['at_ms'],
                 report={k:report[k] for k in ('top5','at_utc','coverage','diagnostics','watchlist_top5','assets') if k in report})
    cursor = db.execute('INSERT INTO alerts(at_ms,kind,payload,delivery) VALUES(?,?,?,?)',
                       (report['at_ms'], 'summary', json.dumps(event), 'pending'))
    return cursor.lastrowid


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config')
    parser.add_argument('--rounds', type=int, default=0, help='0 = continuous')
    parser.add_argument('--interval', type=float)
    parser.add_argument('--db', default='data/spot_monitor.sqlite3')
    parser.add_argument('--output', default='data/spot_monitor_report.json')
    parser.add_argument('--telegram', action='store_true', help='enable configured bot notifications')
    args = parser.parse_args()
    load_local_env()
    config = load_config(args.config)
    if args.rounds < 0 or (args.interval is not None and args.interval <= 0):
        parser.error('rounds must be nonnegative and interval positive')
    if args.interval is not None:
        config['interval_seconds'] = args.interval
    if args.telegram:
        config['telegram'] = True
    if config['telegram'] and not all(os.environ.get(x) for x in ('TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID')):
        parser.error('Telegram requires TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID environment variables')
    Path(args.db).parent.mkdir(parents=True, exist_ok=True)
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    lock = open(str(Path(args.db).resolve()) + '.lock', 'a+b')
    try:
        lock_database(lock)
    except OSError as exc:
        lock.close()
        parser.error('cannot lock database (another monitor may be running): {}'.format(exc))
    db, count = connect(args.db), 0
    catalog.initialize(db)
    catalog.restore_cache(db, networks._cache, sources.now_ms(), config['network_cache_seconds'])
    last_output = None
    try:
        while not args.rounds or count < args.rounds:
            report, evidence = scan(config, db)
            with db:
                events = update_alerts(db, [c for g in report['top5'] for c in g['paths'] if presentation.good(c, config)],
                                       dict(config, confirm_rounds=1), report['at_ms'])
                db.execute('INSERT INTO scans(at_ms,report,raw) VALUES(?,?,?)',
                           (report['at_ms'], json.dumps(report), json.dumps(evidence) if config['store_raw'] else None))
                cutoff = report['at_ms'] - config['retention_hours']*3600000
                db.execute('DELETE FROM scans WHERE at_ms<?', (cutoff,))
                db.execute('DELETE FROM signals WHERE last_seen<?', (cutoff,))
            now = time.monotonic()
            if events:
                keys = {e['candidate']['key'] for e in events}
                groups = [g for g in report['top5'] if any(c['key'] in keys for c in g['paths'])]
                with db:
                    bundle_events(db, events, groups, report['watchlist_top5'], report['assets'])
                print(presentation.render(groups, report['at_utc'], '机会即时提醒', watchlist=report['watchlist_top5'], assets=report['assets']), flush=True)
                last_output = now
            elif presentation.due(last_output, now, config['summary_interval_seconds']):
                display(report)
                if config['telegram']:
                    with db:
                        queue_summary(db, report)
                last_output = now
            with db:
                active_keys = {c['key']: c for g in report['top5'] for c in g['paths']}
                for error in deliver_telegram(db, config, sources.now_ms(), active_keys, report['watchlist_top5'], report['assets']):
                    print(error, file=sys.stderr)
            latest = {k:v for k,v in report.items() if k != 'opportunities'}
            latest['new_alert_ids'] = [e['id'] for e in events]
            output = Path(args.output)
            temp = output.with_suffix(output.suffix + '.tmp')
            temp.write_text(json.dumps(latest, ensure_ascii=False, indent=2), encoding='utf-8')
            temp.replace(output)
            count += 1
            sys.stdout.flush()
            if not args.rounds or count < args.rounds:
                time.sleep(config['interval_seconds'])
    except KeyboardInterrupt:
        print('\n已停止只读监控。')
    finally:
        db.close()
        lock.close()


if __name__ == '__main__':
    main()
