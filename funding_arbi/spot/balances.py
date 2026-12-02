"""Read-only account snapshots. No valuation, transfers, or trading."""
import base64
import hashlib
import hmac
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal as D
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from . import sources

ENDPOINTS = {
    'binance': ('https://api.binance.com', '/api/v3/account', {}),
    'okx': ('https://www.okx.com', '/api/v5/account/balance', {}),
    'bybit': ('https://api.bybit.com', '/v5/account/wallet-balance', {'accountType':'UNIFIED'}),
    'gate': ('https://api.gateio.ws', '/api/v4/spot/accounts', {}),
    'kucoin': ('https://api.kucoin.com', '/api/v1/accounts', {}),
    'bitget': ('https://api.bitget.com', '/api/v2/spot/account/assets', {}),
}
SCOPES = {'binance':'现货', 'okx':'交易账户', 'bybit':'统一账户',
          'gate':'现货', 'kucoin':'现货/资金', 'bitget':'现货'}


class BalanceError(Exception):
    pass


def configured(venue):
    if venue == 'hyperliquid' and os.environ.get('HYPERLIQUID_WALLET_ADDRESS'):
        return True
    return any(os.environ.get(venue.upper()+suffix) for suffix in
               ('_API_KEY','_API_SECRET','_API_PASSPHRASE'))


def request(venue):
    host,path,params=ENDPOINTS[venue]
    key,secret=(os.environ.get(venue.upper()+s) for s in ('_API_KEY','_API_SECRET'))
    if not key or not secret: raise BalanceError('API Key 或 Secret 未配置完整')
    stamp=str(sources.now_ms())
    query=urlencode(params)
    def sign(message,digest=hashlib.sha256):
        return hmac.new(secret.encode(),message.encode(),digest).digest()
    if venue=='binance':
        query=urlencode(dict(timestamp=stamp,recvWindow=5000,omitZeroBalances='true'))
        query+='&signature='+sign(query).hex()
        headers={'X-MBX-APIKEY':key}
    elif venue=='bybit':
        headers={'X-BAPI-API-KEY':key,'X-BAPI-TIMESTAMP':stamp,'X-BAPI-RECV-WINDOW':'5000',
                 'X-BAPI-SIGN':sign(stamp+key+'5000'+query).hex()}
    elif venue=='gate':
        stamp=str(sources.now_ms()//1000)
        signature=sign('\n'.join(('GET',path,query,hashlib.sha512(b'').hexdigest(),stamp)),hashlib.sha512).hex()
        headers={'KEY':key,'Timestamp':stamp,'SIGN':signature}
    else:
        passphrase=os.environ.get(venue.upper()+'_API_PASSPHRASE')
        if not passphrase: raise BalanceError('API Passphrase 未配置')
        prefix={'okx':'OK-ACCESS-','kucoin':'KC-API-','bitget':'ACCESS-'}[venue]
        if venue=='okx':
            stamp=datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
        signature=base64.b64encode(sign(stamp+'GET'+path+('?' + query if query else ''))).decode()
        if venue=='kucoin': passphrase=base64.b64encode(sign(passphrase)).decode()
        headers={prefix+'KEY':key,prefix+'SIGN':signature,prefix+'TIMESTAMP':stamp,prefix+'PASSPHRASE':passphrase}
        if venue=='kucoin': headers['KC-API-KEY-VERSION']='2'
    req=Request(host+path+('?' + query if query else ''),headers={'User-Agent':'funding-arbi/spot-monitor', **headers})
    http_status=None
    try:
        with urlopen(req,timeout=12) as response: payload=json.load(response)
    except HTTPError as exc:
        http_status=exc.code
        try: payload=json.loads(exc.read())
        except Exception: raise BalanceError('HTTP '+str(http_status)) from None
    except Exception:
        raise BalanceError('网络连接失败或超时') from None
    code=payload.get('retCode',payload.get('code',payload.get('label'))) if isinstance(payload,dict) else None
    if http_status or (code is not None and str(code) not in ('0','00000','200000')):
        safe=str(code)
        if not re.fullmatch(r'[-A-Za-z0-9_]{1,48}',safe): safe='unknown'
        raise BalanceError(('HTTP '+str(http_status)+' / ' if http_status else '')+'API '+safe)
    return payload


def number(value):
    if value is None or value=='': return None
    n=D(str(value))
    if not n.is_finite(): raise ValueError('nonfinite balance')
    return n


def parse(venue, payload):
    rows=[]
    def add(coin,account,total,available=None,frozen=None,debt=None):
        values=[number(v) for v in (total,available,frozen,debt)]
        if not any(v is not None and v!=0 for v in values): return
        rows.append(dict(coin=coin,account=account,
                         **{k:str(v) if v is not None else None for k,v in
                            zip(('total','available','frozen','debt'),values)}))
    if venue=='binance':
        for x in payload['balances']:
            add(x['asset'],'现货',D(x['free'])+D(x['locked']),x['free'],x['locked'])
    elif venue=='gate':
        for x in payload:
            add(x['currency'],'现货',D(x['available'])+D(x['locked']),x['available'],x['locked'])
    elif venue=='kucoin':
        for x in payload['data']:
            if x['type'] in ('main','trade','trade_hf'):
                add(x['currency'],{'main':'资金','trade':'现货','trade_hf':'高频现货'}[x['type']],
                    x['balance'],x['available'],x['holds'])
    elif venue=='okx':
        for account in payload['data']:
            for x in account['details']:
                add(x['ccy'],'交易',x['cashBal'],x.get('availBal'),x.get('frozenBal'),x.get('liab'))
    elif venue=='bybit':
        for account in payload['result']['list']:
            for x in account['coin']:
                # Unified margin availability cannot be inferred as walletBalance-locked.
                add(x['coin'],'统一',x['walletBalance'],None,x.get('locked'),x.get('borrowAmount'))
    elif venue=='bitget':
        for x in payload['data']:
            frozen=D(x['frozen'])+D(x['locked'])
            add(x['coin'],'现货',D(x['available'])+frozen,x['available'],frozen)
    return sorted(rows,key=lambda x:(x['account'],x['coin']))


def fetch(venue):
    if venue == 'hyperliquid':
        from .hyperliquid_account import fetch as fetch_hyperliquid
        return fetch_hyperliquid()
    result=dict(venue=venue,scope=SCOPES.get(venue,'未适配'),status='error',rows=[],error=None)
    try:
        if venue not in ENDPOINTS: raise BalanceError('账户余额接口尚未适配')
        result['rows']=parse(venue,request(venue))
        result['status']='ok'
    except BalanceError as exc:
        result['error']=str(exc)
    except Exception:
        result['error']='账户响应字段不完整或格式不匹配'
    result['checked_ms']=sources.now_ms()
    return result


def collect(venues):
    selected=[v for v in venues if v!='mexc' and configured(v)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(fetch,selected))


def value_accounts(accounts, markets, now, config):
    """Indicative USDT value using fresh bids from the same venue only."""
    from .engine import fresh
    prices = {}
    for row in markets:
        if row['quote'] == 'USDT' and row['kind'] == 'book_top' and fresh(row,now,config):
            prices[(row['venue'],row['base'])] = D(row['bid'])
    for account in accounts:
        if account['venue'] == 'hyperliquid':
            continue
        total, priced, missing = D(0), 0, set()
        if account['status'] != 'ok':
            account['valuation'] = dict(usdt=None,unpriced=[],has_debt=False)
            continue
        for row in account['rows']:
            price = D(1) if row['coin']=='USDT' else prices.get((account['venue'],row['coin']))
            quantity = number(row['total'])
            if quantity == 0: continue
            if price is None or quantity is None:
                missing.add(row['coin'])
            else:
                total += quantity*price
                priced += 1
        account['valuation'] = dict(usdt=str(total) if priced or not missing else None,
                                   unpriced=sorted(missing),
                                   has_debt=any(number(r.get('debt')) not in (None,D(0)) for r in account['rows']))
    return accounts
