"""Token-ranked tables and notification cadence, independent of terminal platform."""
from collections import defaultdict, Counter
from decimal import Decimal as D
from datetime import datetime, timezone, timedelta
from ..terminal import display_width
from .networks import short_address


def net(c):
    value = c.get('cost_scenario_profit')
    return value if value is not None else c.get('net_after_transfer')


def rank(c):
    value = net(c)
    return (value is not None, D(value)/D(c['budget']) if value is not None else D(c['spread']))


def good(c, config):
    value = net(c)
    return (c['status'] == 'observation' and c.get('depth_checked') and
            c.get('asset_route', {}).get('status') == 'network_verified' and
            value is not None and D(value) > 0 and D(c['budget']) > 0 and
            D(value)/D(c['budget']) >= D(str(config['urgent_min_return'])))


def top_tokens(candidates):
    groups = defaultdict(list)
    identities = {}
    for c in candidates:
        if c['status'] != 'observation' or not c.get('depth_checked'): continue
        route = c.get('asset_route', {})
        if route.get('status') != 'network_verified' or not route.get('paths'): continue
        if net(c) is not None and D(net(c)) <= 0: continue
        # Do not merge unrelated tokens sharing a ticker. Deterministic identity key.
        p = route.get('selected') or min(route['paths'], key=lambda p: (p['chain'], p['buy']['identity']))
        key = p['chain'] + ':' + p['buy']['identity']
        identities[key] = p
        groups[key].append(c)
    result = []
    for key, paths in groups.items():
        paths.sort(key=rank, reverse=True)
        p = identities[key]
        result.append(dict(token_key=key, token=paths[0]['asset'], chain=p['chain'],
                           contract=p['contract'], paths=paths))
    result.sort(key=lambda g: rank(g['paths'][0]), reverse=True)
    return result[:5]


def watch_reason(c):
    route = c.get('asset_route', {})
    reasons = c.get('reasons', [])
    labels = {side: ('买入所 ' if side == 'buy' else '卖出所 ')+c[side]['venue']
              for side in ('buy','sell')}
    pair = labels['buy']+' / '+labels['sell']+'：'
    if c['status'] == 'cost_rejected': return pair+'成本后无收益'
    if route.get('status') != 'network_verified':
        details = []
        for side in ('buy','sell'):
            m = c.get('networks', {}).get(side) or {}
            error = m.get('error')
            reason = None
            if error and error.startswith('read_only_credentials_missing'):
                reason = '缺少只读 API 凭据'
            elif error:
                reason = {'metadata_request_failed':'网络元数据查询失败',
                          'network_adapter_unavailable':'尚未接入充提网络接口',
                          'coin_metadata_missing':'接口未返回该币种网络资料',
                          'protocol_transfer_unverified':'链与合约已取得，协议转账验证尚未实现'}.get(error,'网络元数据查询异常')
            elif not m.get('networks'):
                reason = '缺少网络元数据'
            if reason: details.append(labels[side]+'：'+reason)
        for p in c.get('identity_paths', []):
            chain = p['chain']
            for side, field, action in (('buy','withdraw','提币'),('sell','deposit','充值')):
                n = p[side]
                if n.get(field) is False:
                    details.append(labels[side]+'：'+chain+' '+action+'关闭')
                elif n.get(field) is None:
                    details.append(labels[side]+'：'+chain+' '+action+'状态未返回')
                if side == 'buy' and n.get('busy'):
                    details.append(labels[side]+'：'+chain+' 提币网络拥堵')
        if details: return '；'.join(dict.fromkeys(details))
        reason = {'contract_mismatch':'同链完整合约不匹配',
                  'no_common_verified_chain':'没有已确认的共同链',
                  'withdraw_or_deposit_unavailable':'充提链路不可用',
                  'contract_missing':'缺少完整合约身份',
                  'metadata_missing_or_stale':'网络资料缺失或过期，需要重新查询'}.get(
                      route.get('reason'),'链或合约证据不足')
        return pair+reason
    if 'insufficient_depth' in reasons: return pair+'双边盘口深度不足以完成配置金额'
    if 'spread_disappeared_on_refresh' in reasons: return pair+'盘口复查后价差低于门槛'
    if 'depth_stale' in reasons: return pair+'盘口数据已过期'
    if 'depth_skew' in reasons: return pair+'双边盘口时间差过大'
    if not c.get('depth_checked'): return pair+'双边盘口数据未齐或尚未复查'
    if net(c) is None: return pair+'完整成本未齐，无法计算净收益'
    return pair+'排名未进入主榜'


def watch_tokens(candidates, primary):
    excluded = {g['token_key'] for g in primary}
    groups, identities = defaultdict(list), {}
    for c in candidates:
        if c['status'] == 'price_anomaly' or D(c['spread']) <= 0:
            continue
        route = c.get('asset_route', {})
        paths = c.get('identity_paths', route.get('paths', []) if route.get('status') == 'network_verified' else [])
        if not paths:
            continue
        p = route.get('selected') or min(paths, key=lambda p: (p['chain'], p['buy']['identity']))
        key = p['chain'] + ':' + p['buy']['identity']
        if key in excluded:
            continue
        identities[key] = p
        groups[key].append(c)
    result = []
    for key, paths in groups.items():
        paths.sort(key=rank,reverse=True)
        p = identities[key]
        result.append(dict(token_key=key, token=paths[0]['asset'], chain=p['chain'],
                           contract=p['contract'], paths=paths, observation_only=True))
    result.sort(key=lambda g:rank(g['paths'][0]),reverse=True)
    return result[:5]


def diagnostics(candidates, config):
    reasons = Counter()
    missing_credentials, unavailable = set(), set()
    for c in candidates:
        metadata = c.get('networks', {})
        errors = []
        for side in ('buy','sell'):
            m = metadata.get(side)
            error = (m or {}).get('error')
            errors.append(error)
            if error and error.startswith('read_only_credentials_missing'):
                missing_credentials.add(c[side]['venue'])
            if error == 'network_adapter_unavailable':
                unavailable.add(c[side]['venue'])
        if c['status'] == 'price_anomaly':
            reason = '异常价差'
        elif c.get('asset_route', {}).get('status') == 'blocked':
            reason = '网络/合约不通或充提关闭'
        elif c.get('asset_route', {}).get('status') != 'network_verified':
            if any(e and e.startswith('read_only_credentials_missing') for e in errors):
                reason = '缺少只读凭据'
            elif any(not metadata.get(side) for side in ('buy','sell')):
                reason = '网络尚未查询'
            elif 'network_adapter_unavailable' in errors:
                reason = '网络接口尚未适配'
            else:
                reason = '网络证据不足或查询失败'
        elif c['status'] == 'cost_rejected':
            reason = '成本后无正收益'
        elif c['status'] != 'observation' or not c.get('depth_checked'):
            if 'insufficient_depth' in c.get('reasons',[]):
                reason = '盘口深度不足'
            elif 'spread_disappeared_on_refresh' in c.get('reasons',[]):
                reason = '复查后价差消失'
            else:
                reason = '盘口未通过/未复查'
        else:
            reason = '可进入榜单'
        reasons[reason] += 1
    return dict(candidate_count=len(candidates), network_candidate_limit=None,
                network_verified=sum(c.get('asset_route', {}).get('status') == 'network_verified' for c in candidates),
                depth_checked=sum(bool(c.get('depth_checked')) for c in candidates),
                missing_credentials=sorted(missing_credentials), unsupported_venues=sorted(unavailable),
                reasons=dict(reasons))


def table(headers, rows):
    cells = [headers] + [[str(x) for x in row] for row in rows]
    widths = [max(display_width(r[i]) for r in cells) for i in range(len(headers))]
    def line(row):
        return ' | '.join(x + ' '*(widths[i]-display_width(x)) for i,x in enumerate(row))
    return '\n'.join([line(cells[0]), '-+-'.join('-'*w for w in widths)] + [line(r) for r in cells[1:]])


def fee_label(c, side):
    f = c.get('trading_fees', {}).get(side, {})
    value = f.get(side+'_taker')
    if value is None: return '?'
    source = 'API' if f.get('source') == 'account_api' else '估'
    return '{:.3f}%{}'.format(D(value)*100, source)


VENUE_LABELS = {'binance':'BN', 'okx':'OKX', 'mexc':'MX', 'gate':'GT', 'kucoin':'KC',
                'bitget':'BG', 'bybit':'BY', 'kraken':'KR', 'hyperliquid':'HL', 'aster':'AST', 'lighter':'LT'}
CHAIN_LABELS = {'ethereum':'ETH','bsc':'BSC','arbitrum':'ARB','solana':'SOL','optimism':'OP',
                'polygon':'POL','bitcoin':'BTC','avalanche_c':'AVAX-C'}


def venue(name):
    return VENUE_LABELS.get(name,name)


def path_label(c):
    return venue(c['buy']['venue'])+'>'+venue(c['sell']['venue'])


def amount(value):
    if value is None: return '—'
    n = D(value)
    return '{:.4g}'.format(n) if abs(n)<1 else '{:.2f}'.format(n)


def render(groups, at_utc, title='5分钟汇总', coverage=None, diagnostics=None, watchlist=None, assets=None):
    try:
        stamp = datetime.fromisoformat(at_utc).astimezone(timezone(timedelta(hours=8))).strftime('%m-%d %H:%M SGT')
    except ValueError:
        stamp = at_utc
    urgent = title.startswith('机会即时')
    lines = [('⚡ 机会提醒' if urgent else '📊 现货套利')+' · '+stamp]
    if assets is not None:
        multi_currency = any(a.get('valuation', {}).get('currency') == 'USDC' for a in assets)
        lines.append('\n账户资产汇总 · '+('按币种汇总' if multi_currency else 'USDT'))
        usdc_total, usdc_valued = D(0), False
        asset_rows, total, valued, errors = [], D(0), False, []
        for account in assets:
            valuation = account.get('valuation', {})
            if account['status'] == 'ok' and valuation.get('currency') == 'USDC':
                value = valuation.get('value')
                if value is not None:
                    usdc_total += D(value)
                    usdc_valued = True
                asset_rows.append([account['venue'],format(D(value),'.2f')+' USDC' if value is not None else '—'])
                continue
            value = valuation.get('usdt')
            if account['status'] != 'ok':
                value = None
                errors.append(account['venue']+'：'+account['error'])
            if value is not None:
                total += D(value)
                valued = True
            asset_rows.append([account['venue'],format(D(value),'.2f')+(' USDT' if multi_currency else '') if value is not None else '—'])
        if assets:
            asset_rows.append(['总计 USDT' if multi_currency else '总计',format(total,'.2f') if valued else '—'])
            if usdc_valued:
                asset_rows.append(['总计 USDC',format(usdc_total,'.2f')])
            lines.append(table(['交易所','账户价值'],asset_rows))
            lines.append('已接入持仓按行情估值，未扣负债。')
            lines.extend(errors)
        else:
            lines.append('未配置交易所 API')
    if coverage is not None:
        available = sum(x.get('markets',0)>0 for x in coverage)
        lines.append('有行情 {}/{} 所 · 入榜 {} Token'.format(available,len(coverage),len(groups)))
    if diagnostics:
        d = diagnostics
        lines.append('价差候选 {} 条 → 身份及充提通过 {} 条 → 主榜路径 {} 条'.format(d['candidate_count'],d['network_verified'],
                                                               sum(len(g['paths']) for g in groups)))
    lines.append('\n一、已核验套利路径')
    if not groups:
        lines.append('暂无通过核验的套利路径')
        if diagnostics:
            d = diagnostics
            if d['missing_credentials']:
                lines.append('待配置 API：'+', '.join(venue(v) for v in d['missing_credentials']))
            blocked = d['reasons'].get('网络/合约不通或充提关闭',0)
            if blocked: lines.append('已排除：{} 条链/合约不通或充提关闭'.format(blocked))
            for reason in ('复查后价差消失','盘口深度不足','盘口未通过/未复查'):
                if d['reasons'].get(reason): lines.append('{}：{} 条'.format(reason,d['reasons'][reason]))
    if coverage:
        dex = [x for x in coverage if x['venue'] in ('uniswap','pancakeswap','raydium','orca','curve')]
        fallback = sum('fallback DexScreener' in x.get('scope','') and x.get('markets',0)>0 for x in dex)
        missing = sum(x.get('markets',0)==0 for x in dex)
        if fallback or missing:
            lines.append('DEX：{} 个使用备用索引 · {} 个缺数据'.format(fallback,missing))
    used = set()
    for i,g in enumerate(groups,1):
        lines.append('\n◆ {}. {} · {}'.format(i,g['token'],CHAIN_LABELS.get(g['chain'],g['chain'])))
        lines.append(short_address(g['contract']))
        rows = []
        for c in g['paths']:
            value = net(c)
            rows.append([path_label(c), '{:.2f}%'.format(D(value)/D(c['budget'])*100) if value is not None else '待核费',
                         amount(value)+' '+c['quote'] if value is not None else '—'])
            used.update((c['buy']['venue'],c['sell']['venue']))
        lines.append('💰 收益')
        lines.append(table(['买入>卖出','净收益率','净额'],rows))
        for c in g['paths']:
            basis = '含风险预留' if c.get('cost_scenario_profit') is not None else '未计运输风险' if net(c) is not None else '成本未齐'
            lines.append('{} · 本金 {} {} · {}'.format(path_label(c),amount(c['budget']),c['quote'],basis))
            lines.append('taker 买 {} / 卖 {}'.format(fee_label(c,'buy'),fee_label(c,'sell')))
            selected = c['asset_route'].get('selected')
            if selected:
                lines.append('转币链：'+CHAIN_LABELS.get(selected['chain'],selected['chain']))
        cost_rows = []
        for c in g['paths']:
            costs = c.get('costs',{})
            cost_rows.append([path_label(c),amount(costs.get('buy_fee_quote'))+'/'+amount(costs.get('sell_fee_quote')),
                              amount(costs.get('asset_withdraw_fee_base')),
                              amount(costs.get('funding_fee_quote'))+'/'+amount(costs.get('return_fee_quote'))])
        lines.append('🧾 费用')
        lines.append(table(['路径','买/卖费','提币费¹','转U/归集'],cost_rows))
        venues = {}
        for c in g['paths']:
            for side in ('buy','sell'):
                venues[c[side]['venue']] = c.get('networks',{}).get(side)
        network_rows = []
        def state(value): return '开' if value is True else '关' if value is False else '?'
        for v,m in sorted(venues.items()):
            for n in (m or {}).get('networks',[]):
                chain = CHAIN_LABELS.get(n.get('chain'),n.get('network') or '?')
                if len(chain)>12: chain=chain[:10]+'…'
                network_rows.append([venue(v)+'/'+chain,short_address(n.get('contract')),state(n.get('deposit'))+'/'+state(n.get('withdraw'))])
        lines.append('🔗 网络与合约')
        lines.append(table(['场所/链','合约','充/提'],network_rows))
    if watchlist is not None:
        lines.append('\n二、其他关注 Top 5')
        lines.append('仅列同链同币候选；净收益优先，未知按毛价差排序。')
        if not watchlist:
            lines.append('暂无其他候选')
        for i,g in enumerate(watchlist,1):
            lines.append('\n◆ {}. {} · {}'.format(i,g['token'],CHAIN_LABELS.get(g['chain'],g['chain'])))
            lines.append(short_address(g['contract']))
            rows = []
            venues = {}
            reason_lines = []
            for index,c in enumerate(g['paths'],1):
                value = net(c)
                metric = '{:.2f}%净'.format(D(value)/D(c['budget'])*100) if value is not None else '{:.2f}%毛'.format(D(c['spread'])*100)
                rows.append([path_label(c),c['quote'],metric,'见 '+str(index)])
                reason_lines.append('{}. {}'.format(index,watch_reason(c)))
                used.update((c['buy']['venue'],c['sell']['venue']))
                for side in ('buy','sell'):
                    venues[c[side]['venue']] = c.get('networks',{}).get(side)
            lines.append('候选路径')
            lines.append(table(['观察路径','报价','收益/价差','原因'],rows))
            lines.append('未入选原因')
            lines.extend(reason_lines)
            network_rows = []
            for v,m in sorted(venues.items()):
                nets = (m or {}).get('networks',[])
                if not nets: network_rows.append([venue(v),'待核验','—'])
                for n in nets:
                    chain = CHAIN_LABELS.get(n.get('chain'),n.get('network') or '?')
                    network_rows.append([venue(v),chain[:12],short_address(n.get('contract'))])
            lines.append('🔗 网络与合约')
            lines.append(table(['场所','网络','合约'],network_rows))
        lines.append('毛=未扣费价差；净=成本情景收益。')
        lines.append('按链及完整合约分组；身份未知不入榜，观察组不报警。')
    if used or (diagnostics and diagnostics['missing_credentials']):
        used.update((diagnostics or {}).get('missing_credentials',[]))
        labels = [venue(v)+'='+v for v in sorted(used) if venue(v)!=v]
        for start in range(0,len(labels),3): lines.append(' · '.join(labels[start:start+3]))
    if groups:
        lines.append('¹提币费为Token数量，其余费用为报价币。')
        lines.append('API=账户费率；估=公开估算。卖价未锁定。')
    else:
        lines.append('继续扫描 · 无新机会约5分钟后汇总')
    return '\n'.join(lines)


def due(last_output, now, interval):
    return last_output is None or now-last_output >= interval


def chunks(text, limit=1800):
    """Keep tables on line boundaries where possible; Telegram uses preformatted HTML."""
    while len(text) > limit:
        end = text.rfind('\n',0,limit+1)
        if end <= 0: end = limit
        yield text[:end]
        text = text[end:].lstrip('\n')
    if text: yield text
