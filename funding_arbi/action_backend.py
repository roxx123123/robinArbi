"""Optional CCXT spot/maker adapter with a one-write transport gate."""
import json
import os
import time
from decimal import Decimal as D
from urllib.parse import urlparse

from .telegram_actions import ActionError, VENUES
from .spot import networks

ORDER_PATHS = {'binance':'/api/v3/order', 'okx':'/api/v5/trade/order',
               'bybit':'/v5/order/create', 'bitget':'/api/v2/spot/trade/place-order',
               'gate':'/api/v4/spot/orders', 'kucoin':'/api/v1/hf/orders',
               'kraken':'/0/private/AddOrder', 'hyperliquid':'/exchange'}
WITHDRAW_PATHS = {'binance':'/sapi/v1/capital/withdraw/apply', 'okx':'/api/v5/asset/withdrawal',
                  'bybit':'/v5/asset/withdraw/create', 'bitget':'/api/v2/spot/wallet/withdrawal',
                  'gate':'/api/v4/withdrawals', 'kucoin':'/api/v3/withdrawals'}


def dec(x):
    v=D(str(x))
    if not v.is_finite() or v<0: raise ActionError('缺少或无效的数量/价格/费用')
    return v


class Backend:
    def __init__(self):
        self.clients={}
        self.armed=None

    def client(self, venue):
        if venue not in VENUES: raise ActionError('执行平台未支持')
        if venue in self.clients: return self.clients[venue]
        import ccxt
        cfg=dict(apiKey=os.environ.get(venue.upper()+'_API_KEY'),
                 secret=os.environ.get(venue.upper()+'_API_SECRET'),
                 password=os.environ.get(venue.upper()+'_API_PASSPHRASE'),
                 enableRateLimit=True, timeout=12000,
                 options={'defaultType':'spot','maxRetriesOnFailure':0})
        if venue=='hyperliquid':
            cfg.update(walletAddress=os.environ.get('HYPERLIQUID_WALLET_ADDRESS'),
                       privateKey=os.environ.get('HYPERLIQUID_API_SECRET'))
            cfg['options'].update(builderFee=False,approvedBuilderFee=False,refSet=True)
        ex=getattr(ccxt,venue)(cfg)
        if venue=='hyperliquid':
            ex.handle_builder_fee_approval=lambda: True
            ex.set_ref=lambda: True
        original=ex.fetch
        def guarded(url,method='GET',headers=None,body=None):
            path=urlparse(url).path
            readonly = method=='GET' or method=='POST' and (
                venue=='hyperliquid' and path=='/info' or
                venue=='kraken' and path in ('/0/private/Balance','/0/private/BalanceEx',
                    '/0/private/OpenOrders','/0/private/ClosedOrders','/0/private/QueryOrders',
                    '/0/private/TradeVolume','/0/private/WithdrawStatus','/0/private/DepositAddresses'))
            if not readonly:
                allowed=ORDER_PATHS.get(venue) if self.armed=='trade' else WITHDRAW_PATHS.get(venue) if self.armed=='transfer' else None
                if method!='POST' or not allowed or path!=allowed:
                    raise ActionError('阻止非预期写接口')
                if venue=='hyperliquid':
                    action=json.loads(body)['action']
                    if action.get('type')!='order' or action.get('builder'):
                        raise ActionError('禁止额外授权、推荐码或 builder fee')
                self.armed=None  # consume before network I/O; internal retries cannot write twice
            return original(url,method,headers,body)
        ex.fetch=guarded
        self.clients[venue]=ex
        return ex

    def trade(self,i,cfg):
        ex=self.client(i['venue']); ex.load_markets()
        market=ex.market(i['symbol'])
        if market.get('spot') is not True or market.get('active') is False:
            raise ActionError('必须为已开放的现货交易对')
        qty=dec(i['quantity']); qty_text=ex.amount_to_precision(i['symbol'],str(qty))
        if dec(qty_text)!=qty or qty<=0: raise ActionError('数量不符合交易所精度，请调整后重发')
        book=ex.fetch_order_book(i['symbol'],5)
        if book.get('timestamp') and not -5000<=time.time()*1000-book['timestamp']<=90000:
            raise ActionError('盘口过期')
        bid,ask=dec(book['bids'][0][0]),dec(book['asks'][0][0])
        if bid<=0 or ask<=bid: raise ActionError('盘口无效')
        price=ask if i['price']=='ask1' else bid if i['price']=='bid1' else dec(i['price'])
        if price<=0 or (i['side']=='buy' and price>=ask) or (i['side']=='sell' and price<=bid):
            raise ActionError('限价将立即吃单；仅允许 maker 挂单')
        if dec(ex.price_to_precision(i['symbol'],str(price)))!=price: raise ActionError('价格不符合精度')
        cost=qty*price
        for field,value in (('amount',qty),('price',price),('cost',cost)):
            lim=market.get('limits',{}).get(field) or {}
            if lim.get('min') is not None and value<dec(lim['min']): raise ActionError('低于交易所最小'+field)
            if lim.get('max') is not None and value>dec(lim['max']): raise ActionError('超过交易所最大'+field)
        if cost>dec(cfg['max_order_quote']): raise ActionError('超过单笔订单限额')
        fees=ex.fetch_trading_fee(i['symbol']) if ex.has.get('fetchTradingFee') else market
        maker=fees.get('maker')
        # Negative maker rebates are not treated as spendable cash.
        if maker is None: raise ActionError('交易手续费未知，拒绝预检')
        rate=max(D(0),D(str(maker)))
        if not rate.is_finite() or rate>=1: raise ActionError('交易手续费无效')
        balance=ex.fetch_balance({'type':'spot'})
        asset=market['quote'] if i['side']=='buy' else market['base']
        required=cost*(1+rate) if i['side']=='buy' else qty*(1+rate)
        if dec(balance.get('free',{}).get(asset))<required: raise ActionError('可用余额不足（含手续费预留）')
        return dict(kind='trade',venue=i['venue'],symbol=i['symbol'],market_id=market['id'],
                    side=i['side'],quantity=str(qty),price=str(price),post_only=True,
                    quote=market['quote'],estimated_fee=str(cost*rate),budget=str(cost*(1+rate)))

    def transfer(self,i,cfg):
        src,dst,coin,chain=i['source'],i['destination'],i['asset'],i['chain']
        if src not in WITHDRAW_PATHS: raise ActionError('该来源尚无受限提现执行接口')
        routes=[r for r in cfg['routes'] if (r['source'],r['destination'],r['asset'],r['chain'])==(src,dst,coin,chain)]
        if len(routes)!=1: raise ActionError('需要在本地 execution_policy.json 配置唯一收款白名单路线')
        route=routes[0]
        if route.get('whitelist_verified') is not True or route.get('travel_rule_verified') is not True:
            raise ActionError('须先在交易所核对提现白名单及 Travel Rule，配置路线确认记录')
        now=int(time.time()*1000)
        sm=networks.fetch(src,coin).get(coin); dm=networks.fetch(dst,coin).get(coin)
        paths=networks.identity_paths(dict(sm or {},checked_ms=now,error=None),dict(dm or {},checked_ms=now,error=None),now)
        paths=[p for p in paths if p['chain']==chain]
        if len(paths)!=1: raise ActionError('缺少唯一的同链完整合约匹配')
        match=paths[0]; source,target=match['buy'],match['sell']
        if source.get('withdraw') is not True or target.get('deposit') is not True or source.get('busy'):
            raise ActionError('充提关闭、状态未知或网络拥堵')
        if match['contract']!=route.get('contract'): raise ActionError('合约与本地批准路线不一致')
        sx,dx=self.client(src),self.client(dst);sx.load_markets();dx.load_markets()
        net=route['source_network']; dest_net=route['destination_network']
        currencies=sx.fetch_currencies()
        sn=currencies[coin]['networks'][net]
        if networks.chain_id(sn['id'])!=chain: raise ActionError('提现网络映射不一致')
        addr=dx.fetch_deposit_address(coin,{'network':dest_net})
        address,tag=addr.get('address'),addr.get('tag') or None
        if address!=route.get('address') or tag!=(route.get('tag') or None):
            raise ActionError('充值地址/memo 与批准白名单不一致')
        if networks.chain_id(addr.get('network'))!=chain: raise ActionError('充值接口未确认同链网络')
        amount=dec(i['amount']);fee=dec(source.get('withdraw_fee'))
        if dec(source.get('fee_rate') or 0)!=0: raise ActionError('暂不执行比例提现费路线')
        if amount>dec(cfg['max_transfer_usdt']) or fee>dec(route['max_fee']): raise ActionError('超过转账金额或手续费上限')
        if amount<dec(source.get('withdraw_min')) or amount<=fee: raise ActionError('低于最小提现数量或手续费')
        if source.get('withdraw_max') and amount>dec(source['withdraw_max']): raise ActionError('超过提现上限')
        if target.get('deposit_min') and amount-fee<dec(target['deposit_min']): raise ActionError('净到账低于最低充值额')
        params={'network':net}
        if src=='bybit': params.update(accountType='FUND',feeType=1,forceChain=1)
        if src=='okx': params.update(dest='4',fee=str(fee))
        if src=='binance':
            tr=sx.sapiGetLocalentityQuestionnaireRequirements()
            if tr!='NIL': raise ActionError('Binance Travel Rule 需要额外流程，当前不可执行')
            params['walletType']=0
        # Withdrawal spends funding account on these venues; never auto-transfer accounts.
        bparams={'type':'funding'} if src in ('bybit','okx','kucoin') else {'type':'spot'}
        b=sx.fetch_balance(bparams)
        if dec(b.get('free',{}).get(coin))<amount+fee: raise ActionError('提现账户余额不足；不会自动划转')
        return dict(kind='transfer',source=src,destination=dst,asset=coin,chain=chain,
                    amount=str(amount),address=address,tag=tag,contract=match['contract'],
                    fee=str(fee),net_arrival_lower=str(amount-fee),budget=str(amount+fee),params=params)

    def preview(self,i,cfg):
        return self.trade(i,cfg) if i['kind']=='trade' else self.transfer(i,cfg)

    def validate(self,i,p,cfg):
        frozen=dict(i,price=p['price']) if i['kind']=='trade' else i
        current=self.preview(frozen,cfg)
        if current!=p: raise ActionError('余额/手续费/地址/规则变化，请重新预览')

    def submit(self,i,p,rid):
        ex=self.client(i['venue'] if i['kind']=='trade' else i['source'])
        self.armed=i['kind']
        try:
            if i['kind']=='trade':
                cid='0x'+rid if i['venue']=='hyperliquid' else rid[:18]
                r=ex.create_order(p['symbol'],'limit',p['side'],p['quantity'],p['price'],
                                  {'postOnly':True,'clientOrderId':cid})
            else:
                params=dict(p['params'])
                field={'binance':'withdrawOrderId','bybit':'requestId','okx':'clientId'}.get(i['source'])
                if field: params[field]=rid
                params['tag']=p['tag']
                r=ex.withdraw(p['asset'],p['amount'],p['address'],params)
            return self.clean(r)
        finally:
            self.armed=None

    @staticmethod
    def clean(r):
        return {k:r.get(k) for k in ('id','clientOrderId','symbol','status','filled','remaining','cost','txid') if r.get(k) is not None}

    def status(self,i,p,rid,previous=None):
        ex=self.client(i['venue'] if i['kind']=='trade' else i['source'])
        if i['kind']=='trade':
            cid='0x'+rid if i['venue']=='hyperliquid' else rid[:18]
            if previous and previous.get('id'):
                record=ex.fetch_order(previous['id'],p['symbol'])
                return self.clean(record) if str(record.get('id'))==str(previous['id']) and record.get('symbol')==p['symbol'] else None
            records=ex.fetch_open_orders(p['symbol'])+ex.fetch_closed_orders(p['symbol'])
            matched=[r for r in records if r.get('clientOrderId')==cid and r.get('symbol')==p['symbol']]
        else:
            records=ex.fetch_withdrawals(p['asset'])
            matched=[r for r in records if (previous and str(r.get('id'))==str(previous.get('id')) or
                     any(str((r.get('info') or {}).get(k,''))==rid for k in ('withdrawOrderId','requestId','clientId')))
                     and r.get('address')==p['address']]
        return self.clean(matched[0]) if len(matched)==1 and matched[0].get('id') else None
