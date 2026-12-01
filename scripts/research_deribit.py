"""Public option quotes, historical prints and settlement stress; no fill backtest.
Run from repository root: python3 -m scripts.research_deribit
"""
import json
import math
from datetime import datetime, timezone, timedelta
from pathlib import Path
from funding_arbi.deribit import DeribitClient
from funding_arbi.clients import APIError, now_ms

OUT = Path('data/research/deribit')


def save(name, value):
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / (name + '.json')).write_text(json.dumps(value, indent=2))


def fee(spot, premium):
    return min(spot * 0.0003, premium * 0.125)


def put_pnl(strike, premium, final, amount):
    return amount * (premium - max(strike - final, 0))


def main():
    c = DeribitClient()
    instruments = c.instruments()
    summaries = c.summary()
    save('instruments', instruments)
    save('summaries', summaries)
    summary = {x['instrument_name']: x for x in summaries}
    report = {'retrieved_ms': now_ms(), 'capital_usdc': 10000,
              'method': 'Current bid quotes and historical print scenarios, NOT executable backtest. '
                        'Annualized premium is maximum expiry profit, not expected return. '
                        'USDC and USD index distinction retained; no liquidation-path model.',
              'quotes': [], 'stress': {}, 'historical_print_scenarios': [], 'errors': []}
    for asset in ('BTC', 'ETH'):
        options = [x for x in instruments if x['base_currency'] == asset
                   and x['option_type'] == 'put' and x['instrument_type'] == 'linear'
                   and x['settlement_currency'] == 'USDC']
        for days, low, high in ((7, 4, 14), (30, 21, 45), (60, 46, 90)):
            expiries = sorted({x['expiration_timestamp'] for x in options
                               if low <= (x['expiration_timestamp']-report['retrieved_ms'])/86400000 <= high})
            if not expiries:
                report['errors'].append({'asset': asset, 'target_days': days,
                                         'error': 'No expiry in requested tenor band'})
                continue
            expiry = min(expiries, key=lambda x: abs((x-report['retrieved_ms'])/86400000-days))
            group = [x for x in options if x['expiration_timestamp'] == expiry]
            for otm in (0.1, 0.2):
                eligible = [x for x in group if summary.get(x['instrument_name'], {}).get('underlying_price')]
                inst = min(eligible, key=lambda x: abs(x['strike']/summary[x['instrument_name']]['underlying_price']-(1-otm)))
                book = c.orderbook(inst['instrument_name'])
                save(inst['instrument_name'], book)
                if not book['bids']:
                    report['errors'].append({'symbol': inst['instrument_name'], 'error': 'No bids'})
                    continue
                bid, depth = book['bids'][0]
                spot, strike = book['index_price'], inst['strike']
                dte = (expiry-book['timestamp'])/86400000
                step = inst['min_trade_amount']
                # Reserve at most half the account for the strike liability.
                quantity = math.floor(5000/strike/step + 1e-10)*step
                qty = min(quantity, math.floor(depth/step + 1e-10)*step)
                net = (bid-fee(spot, bid))*qty
                r = {'asset': asset, 'symbol': inst['instrument_name'], 'target_days': days,
                     'target_otm': otm, 'dte': dte, 'strike': strike, 'index': spot,
                     'bid': bid, 'ask': book['best_ask_price'], 'bid_amount': depth,
                     'delta': book['greeks']['delta'], 'mark_iv': book['mark_iv'],
                     'amount_base': qty, 'strike_reserve': strike*qty,
                     'net_premium_usdc': net,
                     'max_profit_apr_total_capital': net/10000*365/dte,
                     'break_even': strike-bid+fee(spot,bid),
                     'expiry_pnl_usdc_ex_delivery_fee': {
                         str(drop): put_pnl(strike,bid,spot*(1-drop),qty)-fee(spot,bid)*qty
                         for drop in (0,0.1,0.2,0.3,0.5)},
                     'quote_timestamp': book['timestamp']}
                # Same-expiry lower-strike long put; separate-leg bid/ask, no combo discount.
                lower = [x for x in group if x['strike'] < strike]
                if lower:
                    hedge = min(lower,key=lambda x: abs(x['strike']-strike*0.9))
                    hb = c.orderbook(hedge['instrument_name'])
                    save(hedge['instrument_name'], hb)
                    if hb['asks']:
                        ask, ask_amount = hb['asks'][0]
                        credit = bid-ask-fee(spot,bid)-fee(spot,ask)
                        width = strike-hedge['strike']
                        # Cap expiry loss to $200, retain remaining capital as buffer.
                        if 0 < credit < width:
                            sq = math.floor(min(200/(width-credit),depth,ask_amount)/step+1e-10)*step
                            r['put_credit_spread'] = {'long_symbol': hedge['instrument_name'],
                                'long_strike': hedge['strike'], 'long_ask': ask,
                                'net_credit_per_base': credit, 'amount_base': sq,
                                'max_profit_usdc': credit*sq,
                                'max_loss_usdc_ex_delivery_fee': (width-credit)*sq,
                                'max_profit_apr_total_capital': credit*sq/10000*365/dte}
                report['quotes'].append(r)
                print(asset,days,otm,inst['instrument_name'],'APR',round(r['max_profit_apr_total_capital']*100,2), flush=True)
        # Daily settled index, not intraday mark-to-market drawdown.
        for index in (asset.lower()+'_usd', asset.lower()+'_usdc'):
            data = c.deliveries(index, 100)
            save(index+'_deliveries', data)
            rows = sorted(data['data'], key=lambda x:x['date'])
            if index.endswith('_usd'):
                prices = [x['delivery_price'] for x in rows]
                peak = prices[0]
                dd = 0
                for price in prices:
                    peak = max(peak,price)
                    dd = min(dd,price/peak-1)
                report['stress'][asset] = {'start': rows[0]['date'], 'end': rows[-1]['date'],
                    'count': len(rows), 'max_daily_sample_drawdown': dd,
                    'worst_rolling_return': {str(n): min(prices[i]/prices[i-n]-1 for i in range(n,len(prices)))
                                             for n in (7,30,60)}}
            else:
                deliveries = {x['date']:x['delivery_price'] for x in rows}
        # Predefined three expiries and entry 28 days earlier, strike rounded DOWN.
        # First ordinary sell print within 24h: conditional scenario, not a fill claim.
        for expiry_day in ('2026-09-25','2026-10-30','2026-11-20'):
            expiry_dt = datetime.fromisoformat(expiry_day).replace(hour=8,tzinfo=timezone.utc)
            entry = expiry_dt-timedelta(days=28)
            if entry.date().isoformat() not in deliveries or expiry_day not in deliveries:
                report['errors'].append({'asset':asset,'expiry':expiry_day,'error':'Missing USDC delivery index'})
                continue
            initial = deliveries[entry.date().isoformat()]
            for otm in (0.1,0.2):
                increment = 1000 if asset=='BTC' else 50
                strike = math.floor(initial*(1-otm)/increment)*increment
                name = f'{asset}_USDC-{expiry_dt.day}{expiry_dt.strftime("%b%y").upper()}-{strike}-P'
                start = int(entry.timestamp()*1000)
                item = {'asset':asset,'symbol':name,'target_otm':otm,'entry_index':initial,
                        'entry_start':entry.isoformat(),'expiry':expiry_day,'strike':strike}
                try:
                    trades = c.trades(name,start,start+86400000-1)
                    save('history_'+name,trades)
                    ordinary = [t for t in trades if t['direction']=='sell' and not any(t.get(k) for k in
                                ('block_trade_id','block_rfq_id','combo_id','combo_trade_id','block_delayed','liquidation'))]
                    item['trade_count'] = len(trades)
                    if ordinary:
                        t = ordinary[0]
                        final = deliveries[expiry_day]
                        gross = put_pnl(strike,t['price'],final,1)
                        entry_fee = fee(t['index_price'], t['price'])
                        # Current standard fee scenario, not verified historical account fee.
                        delivery_fee = min(final*.00015,max(strike-final,0)*.125)
                        item.update({'selected_trade':t,'settlement':final,
                            'gross_return_on_strike':gross/strike,
                            'net_return_on_strike_fee_scenario':(gross-entry_fee-delivery_fee)/strike,
                            'capital_5000_net_pnl_fee_scenario':(gross-entry_fee-delivery_fee)/strike*5000})
                    else:
                        item['status'] = 'No qualifying sell print; no inferred execution'
                except APIError as exc:
                    item['status'] = str(exc)
                report['historical_print_scenarios'].append(item)
                print('history',name,item.get('net_return_on_strike_fee_scenario',item.get('status')),flush=True)
    save('report',report)


if __name__=='__main__':
    main()
