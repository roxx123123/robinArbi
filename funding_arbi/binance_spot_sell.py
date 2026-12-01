"""Sell Binance spot free balances to USDT at ask1; preview by default."""
import argparse
from decimal import Decimal as D, ROUND_DOWN
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .env import load_local_env
from .spot.presentation import table
from .spot_monitor import lock_database

HOST = 'https://api.binance.com'
READ_PATHS = {'/api/v3/account','/api/v3/exchangeInfo','/api/v3/ticker/bookTicker',
              '/api/v3/openOrders','/api/v3/order'}


class APIError(Exception):
    pass


class UnknownOrder(APIError):
    pass


def number(value):
    n=D(str(value))
    if not n.is_finite() or n<0: raise ValueError('invalid nonnegative number')
    return n


def text_number(value):
    return format(value,'f')


def request(path, params=None, *, signed=False, submit=False):
    params=dict(params or {})
    if submit:
        if (path!='/api/v3/order' or params.get('side')!='SELL' or
                params.get('type')!='LIMIT_MAKER' or not signed):
            raise ValueError('Only signed LIMIT_MAKER SELL orders are allowed')
    elif path not in READ_PATHS:
        raise ValueError('Unsupported read endpoint')
    headers={'User-Agent':'funding-arbi/spot-sell'}
    if signed:
        key,secret=os.environ.get('BINANCE_API_KEY'),os.environ.get('BINANCE_API_SECRET')
        if not key or not secret: raise APIError('BINANCE_API_KEY / API_SECRET missing')
        params.update(timestamp=time.time_ns()//1000000,recvWindow=5000)
        query=urlencode(params)
        query+='&signature='+hmac.new(secret.encode(),query.encode(),hashlib.sha256).hexdigest()
        headers['X-MBX-APIKEY']=key
    else:
        query=urlencode(params)
    if submit:
        headers['Content-Type']='application/x-www-form-urlencoded'
        req=Request(HOST+path,data=query.encode(),headers=headers,method='POST')
    else:
        req=Request(HOST+path+('?' + query if query else ''),headers=headers,method='GET')
    status=200
    try:
        with urlopen(req,timeout=12) as response: payload=json.load(response)
    except HTTPError as exc:
        status=exc.code
        try:payload=json.loads(exc.read())
        except Exception:payload={}
    except Exception:
        raise (UnknownOrder if submit else APIError)('Request failed; '+('order outcome unknown' if submit else 'check network')) from None
    code=payload.get('code') if isinstance(payload,dict) else None
    if status>=400 or isinstance(code,int) and code<0:
        # Only explicit known rejection responses are treated as not accepted.
        rejected = status<500 and isinstance(code,int) and (
            code in (-1013,-1021,-1022,-2010,-2014,-2015) or -1136<=code<=-1100)
        error=UnknownOrder if submit and not rejected else APIError
        safe_code=str(code) if isinstance(code,int) else 'unknown'
        raise error('Binance HTTP {} / code {}'.format(status,safe_code))
    if submit and (not isinstance(payload,dict) or not payload.get('orderId') or
                   payload.get('clientOrderId')!=params['newClientOrderId']):
        raise UnknownOrder('Unrecognized order response; query clientOrderId')
    return payload


def make_order(balance, instrument, book, existing_assets):
    asset=balance['asset']
    if asset=='USDT': raise ValueError('已是 USDT')
    free=number(balance['free'])
    if free<=0: raise ValueError('无可用余额（冻结部分不处理）')
    if not instrument: raise ValueError('没有直接 USDT 现货交易对')
    if instrument['status']!='TRADING' or instrument.get('isSpotTradingAllowed') is not True:
        raise ValueError('现货交易未开放')
    if 'LIMIT_MAKER' not in instrument.get('orderTypes',[]):
        raise ValueError('不支持 LIMIT_MAKER')
    if asset in existing_assets: raise ValueError('该资产已有挂单，跳过')
    if not book or book.get('symbol')!=instrument['symbol']: raise ValueError('缺少对应盘口')
    bid,ask=number(book['bidPrice']),number(book['askPrice'])
    if bid<=0 or ask<=bid or number(book['askQty'])<=0: raise ValueError('盘口无效或无卖一')
    filters={f['filterType']:f for f in instrument['filters']}
    if 'LOT_SIZE' not in filters or 'PRICE_FILTER' not in filters: raise ValueError('缺少数量或价格规则')
    lot,pf=filters['LOT_SIZE'],filters['PRICE_FILTER']
    step=number(lot['stepSize'])
    if step<=0: raise ValueError('无效数量步长')
    quantity=(free/step).to_integral_value(rounding=ROUND_DOWN)*step
    if quantity<=0 or quantity<number(lot['minQty']): raise ValueError('数量不足，保留零碎资产')
    if number(lot['maxQty']) and quantity>number(lot['maxQty']): raise ValueError('超过单笔数量上限，不自动拆单')
    for key,violated in (('minPrice',lambda v:ask<v),('maxPrice',lambda v:ask>v),('tickSize',lambda v:ask%v!=0)):
        value=number(pf[key])
        if value and violated(value): raise ValueError('卖一价格不符合 PRICE_FILTER')
    notional=quantity*ask
    for kind in ('MIN_NOTIONAL','NOTIONAL'):
        f=filters.get(kind)
        if not f:continue
        if notional<number(f['minNotional']): raise ValueError('低于最小下单金额，保留零碎资产')
        if kind=='NOTIONAL' and number(f['maxNotional']) and notional>number(f['maxNotional']):
            raise ValueError('超过最大下单金额，不自动拆单')
    return dict(asset=asset,symbol=instrument['symbol'],quantity=text_number(quantity),
                price=text_number(ask),gross_usdt_if_filled=text_number(notional),
                remainder=text_number(free-quantity),side='SELL',type='LIMIT_MAKER')


def snapshot():
    account=request('/api/v3/account',{'omitZeroBalances':'true'},signed=True)
    info=request('/api/v3/exchangeInfo')
    orders=request('/api/v3/openOrders',signed=True)
    instruments={x['baseAsset']:x for x in info['symbols'] if x['quoteAsset']=='USDT'}
    symbol_assets={x['symbol']:x['baseAsset'] for x in info['symbols']}
    for asset,instrument in instruments.items():
        instrument['related_symbols']=[symbol for symbol,base in symbol_assets.items() if base==asset]
    occupied={symbol_assets.get(x['symbol']) for x in orders}
    books=request('/api/v3/ticker/bookTicker')
    books={x['symbol']:x for x in books}
    plan=dict(checked_ms=time.time_ns()//1000000,can_trade=account.get('canTrade') is True,
              orders=[],skipped=[])
    for b in account['balances']:
        try:
            if number(b['free'])==0 and number(b['locked'])==0:continue
            plan['orders'].append(make_order(b,instruments.get(b['asset']),books.get(instruments.get(b['asset'],{}).get('symbol')),occupied))
        except ValueError as exc:
            plan['skipped'].append(dict(asset=b['asset'],reason=str(exc)))
    return plan, instruments


def save(path, data):
    temp=path.with_suffix('.tmp')
    with temp.open('w',encoding='utf-8') as f:
        json.dump(data,f,ensure_ascii=False,indent=2);f.flush();os.fsync(f.fileno())
    temp.replace(path)


def batch_path(directory, batch):
    if batch.lower()=='preview' or not re.fullmatch(r'[A-Za-z0-9_-]{1,20}',batch):
        raise ValueError('batch requires 1-20 letters/digits/_/-')
    return Path(directory)/(batch+'.json')


def submit_batch(plan, instruments, directory, batch):
    path=batch_path(directory,batch);path.parent.mkdir(parents=True,exist_ok=True)
    lock=open(path.parent/'submit.lock','a+b')
    try:
        lock_database(lock)
        if not plan['can_trade']:raise APIError('Account canTrade is false')
        for previous in path.parent.glob('*.json'):
            if previous.name=='preview.json':continue
            record=json.loads(previous.read_text(encoding='utf-8'))
            if any(o.get('state') in ('SUBMITTING','UNKNOWN') for o in record.get('orders',[])):
                raise APIError('Unresolved order in batch '+record.get('batch',previous.stem)+'; use --status first')

        journal=dict(batch=batch,state='RUNNING',created_ms=time.time_ns()//1000000,
                     orders=[dict(o,state='NOT_SENT',client_order_id='ss_'+batch+'_'+str(i)) for i,o in enumerate(plan['orders'])],
                     skipped=list(plan['skipped']))
        # Exclusive file creation keeps this batch non-reusable, even after all fills.
        with path.open('x',encoding='utf-8') as f:
            json.dump(journal,f,ensure_ascii=False,indent=2);f.flush();os.fsync(f.fileno())
        for order in journal['orders']:
            try:
                account=request('/api/v3/account',{'omitZeroBalances':'true'},signed=True)
                if account.get('canTrade') is not True:raise APIError('Account trading disabled')
                balance=next((b for b in account['balances'] if b['asset']==order['asset']),None)
                if not balance: raise ValueError('资产已无余额')
                open_orders=request('/api/v3/openOrders',signed=True)
                # Any own or external open order in the base asset prevents another sell.
                related=instruments[order['asset']].get('related_symbols',[order['symbol']])
                occupied={order['asset']} if any(o['symbol'] in related for o in open_orders) else set()
                book=request('/api/v3/ticker/bookTicker',{'symbol':order['symbol']})
                quote_time=time.monotonic()
                # Never enlarge quantity beyond this run's original preview.
                balance=dict(balance,free=text_number(min(number(balance['free']),number(order['quantity']))))
                latest=make_order(balance,instruments[order['asset']],book,occupied)
                order.update(latest)
                order['state']='SUBMITTING';save(path,journal)
                if time.monotonic()-quote_time>5: raise ValueError('行情过期，未提交')
                params={k:order[k] for k in ('symbol','side','type','quantity','price')}
                params.update(newClientOrderId=order['client_order_id'],newOrderRespType='RESULT')
                result=request('/api/v3/order',params,signed=True,submit=True)
                order.update(state='SUBMITTED',result={k:result.get(k) for k in
                    ('orderId','clientOrderId','symbol','status','price','origQty','executedQty','cummulativeQuoteQty')})
                save(path,journal)
            except ValueError as exc:
                order.update(state='SKIPPED',error=str(exc));save(path,journal)
            except APIError as exc:
                order.update(state='UNKNOWN' if isinstance(exc,UnknownOrder) else 'REJECTED_OR_NOT_SENT',error=str(exc))
                journal['state']='STOPPED';save(path,journal);return journal
        journal['state']='SUBMISSION_FINISHED';save(path,journal)
        return journal
    finally:
        lock.close()


def status(directory,batch):
    path=batch_path(directory,batch)
    lock=open(path.parent/'submit.lock','a+b')
    try:
        lock_database(lock)
        journal=json.loads(path.read_text(encoding='utf-8'))
        result=dict(batch=batch,orders=[])
        changed=False
        for o in journal['orders']:
            item=dict(symbol=o['symbol'],client_order_id=o['client_order_id'],local_state=o['state'])
            if o['state'] in ('SUBMITTING','UNKNOWN','SUBMITTED'):
                try:
                    current=request('/api/v3/order',{'symbol':o['symbol'],'origClientOrderId':o['client_order_id']},signed=True)
                    if (current.get('symbol')!=o['symbol'] or current.get('clientOrderId')!=o['client_order_id']
                            or not current.get('orderId')):
                        raise APIError('Order identity not confirmed')
                    item['exchange']={k:current.get(k) for k in ('status','executedQty','cummulativeQuoteQty','origQty','price')}
                    if o['state'] in ('SUBMITTING','UNKNOWN'):
                        o.update(state='SUBMITTED',result={k:current.get(k) for k in
                            ('orderId','clientOrderId','symbol','status','price','origQty','executedQty','cummulativeQuoteQty')})
                        changed=True
                except APIError as exc:
                    item['error']=str(exc)+'; not proof that no order was accepted; do not blindly resubmit'
            result['orders'].append(item)
        if changed:save(path,journal)
        return result
    finally:
        lock.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--submit',action='store_true',help='actually submit live Binance maker sell orders')
    parser.add_argument('--batch',help='unique batch label, required with --submit or --status')
    parser.add_argument('--status',action='store_true',help='read exchange status for a saved batch')
    parser.add_argument('--journal-dir',default='data/orders/binance_spot_sell')
    args=parser.parse_args()
    if args.submit and args.status:parser.error('--submit and --status are mutually exclusive')
    if (args.submit or args.status) and not args.batch:parser.error('--batch is required')
    load_local_env()
    try:
        if args.status:
            print(json.dumps(status(args.journal_dir,args.batch),ensure_ascii=False,indent=2));return
        plan,instruments=snapshot()
        if plan['orders']:
            print(table(['币种','数量','ask1','毛额 USDT'],[[o[k] for k in ('asset','quantity','price','gross_usdt_if_filled')] for o in plan['orders']]))
        else:print('暂无可挂单资产')
        for item in plan['skipped']:print(item['asset']+'：'+item['reason'])
        if not args.submit:
            directory=Path(args.journal_dir);directory.mkdir(parents=True,exist_ok=True)
            save(directory/'preview.json',plan)
            print('仅预览，未下单；预计金额未扣手续费。执行时会重新查询余额和 ask1。')
        else:
            result=submit_batch(plan,instruments,args.journal_dir,args.batch)
            print(json.dumps(result,ensure_ascii=False,indent=2))
            print('提交完成不代表成交；使用 --status --batch 查询。')
            if result['state']=='STOPPED':raise SystemExit(1)
    except (APIError,ValueError,OSError) as exc:
        print(str(exc));raise SystemExit(1) from None


if __name__=='__main__':main()
