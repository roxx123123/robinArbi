"""Read-only account fee lookup; public fees are explicitly estimated fallbacks."""
import base64
import hashlib
import hmac
import json
import os
import time
import threading
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal as D
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from . import sources

_kraken_lock = threading.Lock()
_cache = {}
_public_cache = {}
# Global-site regular-account baseline snapshots, not account entitlements.
BASE = {
    'binance': ('0.001', 'https://www.binance.com/en/fee/trading'),
    'bybit': ('0.001', 'https://www.bybit.com/en/help-center/article/Bybit-Spot-Fees-Explained'),
    'gate': ('0.001', 'https://www.gate.com/announcements/article/50390'),
    'okx': ('0.001', 'https://www.okx.com/fees'),
    'kraken': ('0.008', 'https://www.kraken.com/pro/fees'),
    'hyperliquid': ('0.0007', 'https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees'),
}
PATHS = {
    'binance': ('https://api.binance.com', '/api/v3/account/commission'),
    'mexc': ('https://api.mexc.com', '/api/v3/tradeFee'),
    'okx': ('https://www.okx.com', '/api/v5/account/trade-fee'),
    'bybit': ('https://api.bybit.com', '/v5/account/fee-rate'),
    'bitget': ('https://api.bitget.com', '/api/v2/common/trade-rate'),
    'kucoin': ('https://api.kucoin.com', '/api/v1/trade-fees'),
    'gate': ('https://api.gateio.ws', '/api/v4/wallet/fee'),
    'kraken': ('https://api.kraken.com', '/0/private/TradeVolume'),
}


def rate(value):
    n = D(str(value))
    if not n.is_finite() or not 0 <= n < 1:
        raise ValueError('invalid_fee_rate')
    return n


def private(venue, market):
    if venue not in PATHS: raise ValueError('account_fee_adapter_unavailable')
    key, secret = (os.environ.get(venue.upper()+x) for x in ('_API_KEY', '_API_SECRET'))
    if not key or not secret: raise ValueError('read_only_credentials_missing')
    host, path = PATHS[venue]
    stamp = str(sources.now_ms())
    params = {'symbol': market}
    if venue == 'okx': params = dict(instType='SPOT', instId=market)
    if venue == 'bybit': params = dict(category='spot', symbol=market)
    if venue == 'bitget': params = dict(symbol=market, businessType='spot')
    if venue == 'kucoin': params = dict(symbols=market)
    if venue == 'gate': params = dict(currency_pair=market)
    query = urlencode(params)
    def sha(message, digest=hashlib.sha256):
        return hmac.new(secret.encode(), message.encode(), digest).digest()
    if venue in ('binance', 'mexc'):
        query = urlencode(dict(params, timestamp=stamp, recvWindow=5000))
        query += '&signature=' + sha(query).hex()
        headers = {'X-MBX-APIKEY' if venue == 'binance' else 'X-MEXC-APIKEY': key}
    elif venue == 'bybit':
        headers = {'X-BAPI-API-KEY':key, 'X-BAPI-TIMESTAMP':stamp, 'X-BAPI-RECV-WINDOW':'5000',
                   'X-BAPI-SIGN':sha(stamp+key+'5000'+query).hex()}
    elif venue in ('okx', 'bitget', 'kucoin'):
        passphrase = os.environ.get(venue.upper()+'_API_PASSPHRASE')
        if not passphrase: raise ValueError('read_only_credentials_missing')
        prefix = {'okx':'OK-ACCESS-', 'bitget':'ACCESS-', 'kucoin':'KC-API-'}[venue]
        if venue == 'okx': stamp = datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
        signature = base64.b64encode(sha(stamp+'GET'+path+'?'+query)).decode()
        if venue == 'kucoin': passphrase = base64.b64encode(sha(passphrase)).decode()
        headers = {prefix+'KEY':key, prefix+'SIGN':signature, prefix+'TIMESTAMP':stamp, prefix+'PASSPHRASE':passphrase}
        if venue == 'kucoin': headers['KC-API-KEY-VERSION']='2'
    elif venue == 'gate':
        stamp = str(int(time.time()))
        signature = sha('\n'.join(('GET',path,query,hashlib.sha512(b'').hexdigest(),stamp)),hashlib.sha512).hex()
        headers = {'KEY':key,'Timestamp':stamp,'SIGN':signature}
    else:
        # Kraken uses POST even for this read-only fee/volume query.
        nonce = str(time.time_ns())
        body = urlencode(dict(nonce=nonce, pair=market, fee_info='true')).encode()
        digest = hashlib.sha256(nonce.encode()+body).digest()
        signature = base64.b64encode(hmac.new(base64.b64decode(secret),path.encode()+digest,hashlib.sha512).digest()).decode()
        req = Request(host+path, data=body, headers={'API-Key':key,'API-Sign':signature,
                                                    'Content-Type':'application/x-www-form-urlencoded'})
        with urlopen(req,timeout=12) as response: return json.load(response)
    return sources.request(host+path+'?'+query,headers=headers)


def parse(venue, market, payload):
    note = None
    if venue == 'binance':
        if payload.get('symbol') != market: raise ValueError('fee_symbol_mismatch')
        values = []
        for side in ('buyer','seller'):
            values.append(sum(rate(payload[group]['taker'])+rate(payload[group][side])
                              for group in ('standardCommission','specialCommission','taxCommission')))
        # No BNB balance check: do not assume fee-token discounts can be paid.
        note = 'account_rates_before_optional_fee_token_discount'
        return dict(buy_taker=str(rate(values[0])), sell_taker=str(rate(values[1])), note=note)
    if venue == 'mexc': value = payload['data']['takerCommission']
    elif venue == 'bitget': value = payload['data']['takerFeeRate']
    elif venue == 'kucoin': value = next(x for x in payload['data'] if x['symbol']==market)['takerFeeRate']
    elif venue == 'bybit': value = next(x for x in payload['result']['list'] if x['symbol']==market)['takerFeeRate']
    elif venue == 'gate': value = payload['taker_fee']
    elif venue == 'kraken':
        if payload.get('error'): raise ValueError('account_fee_request_failed')
        entries = payload['result']['fees']
        if len(entries) != 1: raise ValueError('ambiguous_fee_symbol')
        value = D(next(iter(entries.values()))['fee'])/100
    else:
        item = payload['data'][0]
        groups = item.get('feeGroup', [])
        if groups:
            instrument = sources.request('https://www.okx.com/api/v5/public/instruments?'+urlencode(dict(instType='SPOT',instId=market)))['data'][0]
            group = instrument.get('groupId')
            value = next(x['taker'] for x in groups if x['groupId']==group)
        else:
            value = item['taker'] if market.endswith('-USDT') else item['takerUSDC']
        # OKX: negative is a charge; positive is a rebate. Do not model rebates as a cost.
        value = -D(value)
    n = str(rate(value))
    return dict(buy_taker=n, sell_taker=n, note=note)


def public_data(venue, now, ttl):
    old = _public_cache.get(venue)
    if old and 0 <= now-old[0] < ttl*1000: return old[1]
    url = {'mexc':'https://api.mexc.com/api/v3/exchangeInfo',
           'bitget':'https://api.bitget.com/api/v2/spot/public/symbols',
           'kucoin':'https://api.kucoin.com/api/v1/market/allTickers'}[venue]
    data = sources.request(url)
    rows = data['symbols'] if venue=='mexc' else data['data'] if venue=='bitget' else data['data']['ticker']
    indexed = {x['symbol']:x for x in rows}
    _public_cache[venue] = (sources.now_ms(), indexed)
    return indexed


def fallback(venue, market, now, ttl):
    if venue in ('mexc','bitget','kucoin'):
        row = public_data(venue, now, ttl)[market]
        n = rate(row['takerCommission'] if venue=='mexc' else row['takerFeeRate'])
        if venue=='kucoin':
            coefficient = D(row['takerCoefficient'])
            if not coefficient.is_finite() or coefficient < 0: raise ValueError('invalid_coefficient')
            n *= coefficient
        n = rate(n)
        return dict(buy_taker=str(n), sell_taker=str(n), source='public_symbol_base', note='estimated_not_account_rate')
    if venue in BASE:
        value, url = BASE[venue]
        if venue=='binance' and market.endswith('USDC'): value='0.00095'
        return dict(buy_taker=value, sell_taker=value, source='public_regular_tier_snapshot',
                    reference=url, reference_date='2026-11-27', note='global_regular_account_estimate_no_discounts_or_promotions')
    return dict(buy_taker=None, sell_taker=None, source='unknown', note='no_verified_public_fee_fallback')


def collect(pairs, now, ttl=300):
    result = {}
    # Prime bulk public tables once; concurrent symbol lookups then reuse them.
    for venue in sorted({v for v, m in pairs} & {'mexc','bitget','kucoin'}):
        try: public_data(venue,now,ttl)
        except Exception: _public_cache[venue] = (sources.now_ms(), {})
    def get(pair):
        old = _cache.get(pair)
        if old and 0 <= now-old['checked_ms'] < ttl*1000: return pair,old
        v,m = pair
        try:
            with _kraken_lock if v == 'kraken' else nullcontext():
                payload = private(v,m)
            item = dict(parse(v,m,payload), source='account_api', error=None,
                        reference=''.join(PATHS[v]))
        except Exception as exc:
            reason = 'read_only_credentials_missing' if isinstance(exc,ValueError) and str(exc)=='read_only_credentials_missing' else 'account_fee_unavailable'
            try: item = fallback(v,m,now,ttl)
            except Exception: item = dict(buy_taker=None,sell_taker=None,source='unknown',note='public_fee_unavailable')
            item['error'] = reason
        item.update(venue=v,market=m,checked_ms=sources.now_ms())
        _cache[pair] = item
        return pair,item
    with ThreadPoolExecutor(max_workers=2) as pool:
        result.update(pool.map(get,sorted(pairs)))
    return result
