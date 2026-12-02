"""Read-only currency metadata. Unknown networks never establish identity."""
import base64
from datetime import datetime, timezone
import hashlib
import hmac
import os
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode, quote

from . import sources

ALIASES = {
    'ethereum': ('ETH', 'ERC20', 'ETHEREUM'),
    'bsc': ('BSC', 'BEP20', 'BEP20(BSC)', 'BNBSMARTCHAIN'),
    'arbitrum': ('ARBITRUM', 'ARBI', 'ARBONE', 'ARB', 'ARBITRUMONE', 'ARBITRUM ONE', 'ARBITRUM ONE(ARB)'),
    'base': ('BASE',), 'optimism': ('OP', 'OPTIMISM'),
    'polygon': ('MATIC', 'POLYGON', 'POLYGONPOS'),
    'solana': ('SOL', 'SOLANA'), 'tron': ('TRX', 'TRC20', 'TRON'),
    'bitcoin': ('BTC', 'BITCOIN'), 'avalanche_c': ('AVAXC', 'AVAXCCHAIN', 'AVAX-C'),
    'gensyn': ('GENSYN',), 'sui': ('SUI',), 'aptos': ('APT','APTOS'),
    'ton': ('TON',), 'near': ('NEAR',), 'sei': ('SEI',), 'sonic': ('SONIC',),
    'linea': ('LINEA',), 'mantle': ('MANTLE','MNT'),
}
NATIVE = {'ethereum': 'ETH', 'bsc': 'BNB', 'bitcoin': 'BTC', 'solana': 'SOL', 'tron': 'TRX', 'arbitrum': 'ETH', 'base': 'ETH',
          'optimism': 'ETH', 'linea': 'ETH', 'sui': 'SUI', 'aptos': 'APT', 'near': 'NEAR', 'ton': 'TON'}
BULK = ('binance', 'mexc', 'bitget', 'okx', 'bybit', 'kucoin', 'gate')
_cache = {}


def chain_id(raw):
    value = str(raw or '').strip().upper()
    return next((k for k, names in ALIASES.items() if value in names), None)


def flag(value):
    if value is True or value in ('true', '1'): return True
    if value is False or value in ('false', '0'): return False
    return None


def network(coin, raw, contract=None, **fields):
    chain = chain_id(raw)
    address = (contract or '').strip()
    # EVM addresses are case insensitive; Solana/Tron identifiers are not.
    identity = address.lower() if re.fullmatch(r'0x[0-9a-fA-F]{40}', address) else address
    if not address and NATIVE.get(chain) == coin:
        identity = 'native:' + coin
    return dict(network=raw, chain=chain, contract=address or None,
                identity=identity or None, **fields)


def parse(venue, payload):
    result = {}
    items = payload.get('data', []) if venue == 'bitget' else payload
    if venue == 'bybit': items = payload['result']['rows']
    if venue == 'okx':
        grouped = {}
        for n in payload['data']:
            grouped.setdefault(n['ccy'], dict(coin=n['ccy'], name=n.get('name'), chains=[]))['chains'].append(n)
        items = list(grouped.values())
    if venue == 'kucoin': items = payload['data'] if isinstance(payload['data'], list) else [payload['data']]
    if venue == 'gate':
        if isinstance(payload, list):
            items = []
            for asset in payload:
                chains = [dict(chain=n.get('name'), contract_address=n.get('addr'),
                               is_disabled=1 if asset.get('delisted') else 0,
                               is_deposit_disabled=0 if n.get('deposit_disabled') is False else 1,
                               is_withdraw_disabled=0 if n.get('withdraw_disabled') is False and not n.get('withdraw_delayed') else 1)
                          for n in asset.get('chains', [])]
                items.append(dict(coin=asset['currency'], name=asset.get('name'), chains=chains))
        else:
            items = [dict(coin=payload['coin'], chains=payload['chains'])]
    for item in items:
        coin = item.get('coin', item.get('currency'))
        nets = []
        for n in (item.get('networkList', item.get('chains')) or []):
            if venue in ('binance', 'mexc'):
                raw = n.get('netWork') or n.get('network')
                x = network(coin, raw, n.get('contractAddress', n.get('contract')),
                    deposit=flag(n.get('depositEnable')), withdraw=flag(n.get('withdrawEnable')),
                    withdraw_fee=n.get('withdrawFee'), fee_rate='0', withdraw_min=n.get('withdrawMin'),
                    withdraw_max=n.get('withdrawMax'), deposit_min=n.get('depositDust'),
                    confirmations=n.get('minConfirm'), unlock_confirmations=n.get('unLockConfirm'),
                    memo=flag(n.get('withdrawTag')), tips=n.get('depositTips') or n.get('specialTips'),
                    denomination=str(n.get('denomination', 1)), busy=n.get('busy', False))
            elif venue == 'okx':
                raw = n.get('chain', '').removeprefix(coin + '-')
                x = network(coin, raw, n.get('ctAddr'), deposit=flag(n.get('canDep')),
                    withdraw=flag(n.get('canWd')), withdraw_fee=n.get('fee'),
                    fee_rate=n.get('burningFeeRate') or '0', withdraw_min=n.get('minWd'),
                    withdraw_max=n.get('maxWd'), deposit_min=n.get('minDep'),
                    confirmations=n.get('minDepArrivalConfirm'), memo=flag(n.get('needTag')),
                    denomination='1', busy=False)
            elif venue == 'bybit':
                x = network(coin, n.get('chain'), n.get('contractAddress'),
                    deposit=flag(n.get('chainDeposit')), withdraw=flag(n.get('chainWithdraw')),
                    withdraw_fee=n.get('withdrawFee'), fee_rate=n.get('withdrawPercentageFee'),
                    withdraw_min=n.get('withdrawMin'), withdraw_max=n.get('withdrawMax'),
                    deposit_min=n.get('depositMin'), confirmations=n.get('confirmation'),
                    memo=None, denomination='1', busy=False)
            elif venue == 'bitget':
                x = network(coin, n.get('chain'), n.get('contractAddress'),
                    deposit=flag(n.get('rechargeable')), withdraw=flag(n.get('withdrawable')),
                    withdraw_fee=n.get('withdrawFee'), fee_rate=n.get('extraWithdrawFee'),
                    withdraw_min=n.get('minWithdrawAmount'), deposit_min=n.get('minDepositAmount'),
                    confirmations=n.get('depositConfirm'), memo=flag(n.get('needTag')),
                    denomination='1', busy=n.get('congestion') == 'congested')
            elif venue == 'kucoin':
                x = network(coin, n.get('chainId') or n.get('chainName'), n.get('contractAddress'),
                    deposit=flag(n.get('isDepositEnabled')), withdraw=flag(n.get('isWithdrawEnabled')),
                    withdraw_fee=n.get('withdrawalMinFee'), fee_rate=n.get('withdrawFeeRate'),
                    withdraw_min=n.get('withdrawalMinSize'), withdraw_max=n.get('maxWithdraw'),
                    deposit_min=n.get('depositMinSize'), confirmations=n.get('confirms'),
                    memo=flag(n.get('needTag')), denomination='1', busy=False)
            else:
                x = network(coin, n.get('chain'), n.get('contract_address'),
                    deposit=(n.get('is_deposit_disabled') == 0 and n.get('is_disabled') == 0),
                    withdraw=(n.get('is_withdraw_disabled') == 0 and n.get('is_disabled') == 0),
                    withdraw_fee=None, fee_rate=None, withdraw_min=n.get('withdraw_amount_min'),
                    confirmations=None, memo=bool(n['is_tag']) if 'is_tag' in n else None,
                    denomination='1', busy=False)
            nets.append(x)
        result[coin] = dict(networks=nets, name=item.get('fullName') or item.get('name') or item.get('Name'))
    return result


def signed_currencies(venue):
    """Fixed read-only GET endpoints, never orders or withdrawals."""
    key, secret = (os.environ.get(venue.upper() + suffix) for suffix in ('_API_KEY', '_API_SECRET'))
    if not key or not secret:
        raise ValueError('read_only_credentials_missing')
    if venue in ('okx', 'bybit'):
        if venue == 'okx':
            passphrase = os.environ.get('OKX_API_PASSPHRASE')
            if not passphrase: raise ValueError('read_only_credentials_missing')
            path = '/api/v5/asset/currencies'
            stamp = datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
            sign = base64.b64encode(hmac.new(secret.encode(), (stamp+'GET'+path).encode(), hashlib.sha256).digest()).decode()
            url = 'https://www.okx.com' + path
            headers = {'OK-ACCESS-KEY': key, 'OK-ACCESS-SIGN': sign, 'OK-ACCESS-TIMESTAMP': stamp,
                       'OK-ACCESS-PASSPHRASE': passphrase}
        else:
            stamp = str(sources.now_ms())
            sign = hmac.new(secret.encode(), (stamp+key+'5000').encode(), hashlib.sha256).hexdigest()
            url = 'https://api.bybit.com/v5/asset/coin/query-info'
            headers = {'X-BAPI-API-KEY': key, 'X-BAPI-SIGN': sign,
                       'X-BAPI-TIMESTAMP': stamp, 'X-BAPI-RECV-WINDOW': '5000'}
        try:
            return sources.request(url, headers=headers)
        except Exception:
            raise RuntimeError('currency_metadata_request_failed') from None
    host, path, header = (
        ('https://api.binance.com', '/sapi/v1/capital/config/getall', 'X-MBX-APIKEY')
        if venue == 'binance' else
        ('https://api.mexc.com', '/api/v3/capital/config/getall', 'X-MEXC-APIKEY'))
    query = urlencode(dict(timestamp=sources.now_ms(), recvWindow=5000))
    signature = hmac.new(secret.encode(), query.encode(), hashlib.sha256).hexdigest()
    try:
        return sources.request(host + path + '?' + query + '&signature=' + signature, headers={header: key})
    except Exception:
        # Never persist signed URLs, headers, balances or upstream exception strings.
        raise RuntimeError('currency_metadata_request_failed') from None


def fetch(venue, coin=None):
    if venue == 'mexc' and not all(os.environ.get('MEXC' + suffix) for suffix in ('_API_KEY', '_API_SECRET')):
        # Public market metadata gives a project/contract clue, but no transfer network.
        data = sources.request('https://api.mexc.com/api/v3/exchangeInfo')
        result = {}
        for item in data.get('symbols', []):
            asset = item['baseAsset']
            n = network(asset, '未知（交易元数据）', item.get('contractAddress'),
                        deposit=None, withdraw=None, denomination='1')
            result[asset] = dict(name=item.get('fullName'), networks=[n],
                                 error='read_only_credentials_missing_market_metadata_only')
        return result
    if venue in ('binance', 'mexc', 'okx', 'bybit'):
        return parse(venue, signed_currencies(venue))
    if venue == 'bitget':
        return parse(venue, sources.request('https://api.bitget.com/api/v2/spot/public/coins'))
    if venue == 'kucoin':
        return parse(venue, sources.request('https://api.kucoin.com/api/v3/currencies' + ('/' + quote(coin, safe='') if coin else '')))
    if venue == 'gate':
        if coin is None:
            return parse(venue, sources.request('https://api.gateio.ws/api/v4/spot/currencies'))
        data = sources.request('https://api.gateio.ws/api/v4/wallet/currency_chains?' + urlencode(dict(currency=coin)))
        return parse(venue, dict(coin=coin, chains=data))
    raise ValueError('network_adapter_unavailable')


def collect(pairs, now, ttl=300):
    jobs = {(v, None if v in BULK else c) for v, c in pairs}
    def get(job):
        cached = _cache.get(job)
        if cached and 0 <= now - cached['checked_ms'] < ttl * 1000:
            return job, cached
        try:
            data = dict(coins=fetch(*job), error=None, checked_ms=sources.now_ms())
        except Exception as exc:
            reason = str(exc) if isinstance(exc, ValueError) else 'metadata_request_failed'
            data = dict(coins={}, error=reason, checked_ms=sources.now_ms())
        _cache[job] = data
        return job, data
    with ThreadPoolExecutor(max_workers=4) as pool:
        collected = dict(pool.map(get, sorted(jobs)))
    result = {}
    for v, c in pairs:
        data = collected[(v, None if v in BULK else c)]
        item = data['coins'].get(c, dict(networks=[], name=None))
        result[(v, c)] = dict(item, venue=v, coin=c, checked_ms=data['checked_ms'],
                              error=data['error'] or item.get('error') or (None if c in data['coins'] else 'coin_metadata_missing'))
    return result


def identity_paths(buy, sell, now, ttl=300):
    """Match fresh full asset identities independently of transfer availability."""
    if any(not m or not m.get('networks') or
           m.get('error') not in (None, 'protocol_transfer_unverified') or
           not 0 <= now-m['checked_ms'] <= ttl*1000 for m in (buy, sell)):
        return []
    paths = []
    for b in buy['networks']:
        for s in sell['networks']:
            if (b.get('chain') and b['chain'] == s.get('chain') and b.get('identity') and
                    b['identity'] == s.get('identity') and
                    b.get('denomination') == s.get('denomination')):
                paths.append(dict(chain=b['chain'], contract=b['contract'], buy=b, sell=s))
    return paths


def compatible(buy, sell, now, ttl=300):
    """Snapshot compatibility, NOT a guarantee of account withdrawal eligibility."""
    if not buy or not sell or any(not x.get('networks') or x.get('error') or not 0 <= now-x['checked_ms'] <= ttl*1000 for x in (buy, sell)):
        return dict(status='unknown', paths=[], reason='metadata_missing_or_stale')
    paths, same_chain, identity_missing, matched = [], False, False, False
    for b in buy['networks']:
        for s in sell['networks']:
            if not b['chain'] or b['chain'] != s['chain']: continue
            same_chain = True
            if not b['identity'] or not s['identity']:
                identity_missing = True
                continue
            if b['identity'] != s['identity'] or b.get('denomination') != s.get('denomination'): continue
            matched = True
            if b.get('withdraw') is None or s.get('deposit') is None:
                identity_missing = True
            if b.get('withdraw') is True and s.get('deposit') is True and not b.get('busy'):
                paths.append(dict(chain=b['chain'], contract=b['contract'], buy=b, sell=s))
    if paths: return dict(status='network_verified', paths=paths, reason='same_chain_full_contract_withdraw_deposit_open')
    if matched: reason = 'withdraw_or_deposit_unavailable'
    elif identity_missing: reason = 'contract_missing'
    elif same_chain: reason = 'contract_mismatch'
    else: reason = 'no_common_verified_chain'
    # Unknown aliases do not prove there is no shared chain.
    unknown = identity_missing or any(not n['chain'] for x in (buy, sell) for n in x['networks'])
    return dict(status='unknown' if unknown else 'blocked', paths=[], reason=reason)


def short_address(address):
    if not address: return '原生币/合约未知'
    return address if len(address) <= 18 else address[:10] + '…' + address[-6:]


def describe(meta):
    if not meta or not meta.get('networks'):
        return '网络/合约未知（{}）'.format((meta or {}).get('error') or '未查询')
    def state(x): return '开' if x is True else '关' if x is False else '?'
    return (meta.get('name') + ' | ' if meta.get('name') else '') + '; '.join('{} [{}] 充{}提{}'.format(n['network'], short_address(n['contract']),
                    state(n.get('deposit')), state(n.get('withdraw'))) for n in meta['networks'])
