"""Public, unsigned Hyperliquid holdings queries; never uses agent private keys."""
import json
import os
import re
from decimal import Decimal as D
from urllib.request import Request, urlopen

from . import sources


def info(kind, **params):
    if kind not in ('userAbstraction', 'spotClearinghouseState', 'spotMeta', 'l2Book'):
        raise ValueError('Unsupported read-only query')
    req = Request('https://api.hyperliquid.xyz/info',
                  data=json.dumps(dict(type=kind, **params)).encode(),
                  headers={'Content-Type':'application/json', 'User-Agent':'funding-arbi/spot-monitor'})
    with urlopen(req, timeout=12) as response:
        return json.load(response)


def fetch():
    result = dict(venue='hyperliquid', scope='HyperCore 持仓', status='error', rows=[], error=None)
    address = os.environ.get('HYPERLIQUID_WALLET_ADDRESS', '')
    if not re.fullmatch(r'0x[0-9a-fA-F]{40}', address):
        result['error'] = '缺少或无效的 HYPERLIQUID_WALLET_ADDRESS（需主账户地址）'
    else:
        try:
            mode = info('userAbstraction', user=address)
            result['account_mode'] = mode
            if mode not in ('unifiedAccount', 'standard', 'disabled'):
                raise ValueError('Unsupported account mode')
            result['scope'] = '统一账户持仓' if mode == 'unifiedAccount' else '现货持仓（不含独立合约账户）'
            state = info('spotClearinghouseState', user=address)
            holdings = []
            for x in state['balances']:
                total, hold = D(x['total']), D(x['hold'])
                if not total.is_finite() or not hold.is_finite(): raise ValueError('Invalid amount')
                if total:
                    holdings.append(dict(coin=x['coin'], token=x['token'], account=result['scope'],
                                         total=str(total), available=None, frozen=str(hold), debt=None))
            # Token 0 is native USDC. Resolve other tokens by index, never by ticker alias.
            meta = info('spotMeta') if any(x['token'] != 0 for x in holdings) else {'universe':[]}
            pairs = {x['tokens'][0]: x['name'] for x in meta['universe']
                     if len(x['tokens']) == 2 and x['tokens'][1] == 0}
            total, priced, missing = D(0), 0, []
            for row in holdings:
                price = D(1) if row['token'] == 0 else None
                if row['token'] in pairs:
                    try:
                        book = info('l2Book', coin=pairs[row['token']])
                        age = sources.now_ms() - int(book['time'])
                        bid = D(book['levels'][0][0]['px'])
                        if -5000 <= age <= 90000 and bid.is_finite() and bid > 0: price = bid
                    except Exception:
                        pass  # Unpriced assets are omitted, not assigned a fabricated price.
                if price is None:
                    missing.append(str(row['token']))
                else:
                    total += D(row['total'])*price
                    priced += 1
            result.update(rows=holdings, status='ok', valuation=dict(
                usdt=None, currency='USDC', value=str(total) if priced or not missing else None,
                unpriced=missing, has_debt=False))
        except Exception:
            result['error'] = 'Hyperliquid 查询失败、响应不完整或账户模式未支持'
    result['checked_ms'] = sources.now_ms()
    return result
