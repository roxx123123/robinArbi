"""Historical entry-basis study, NOT a realized settlement backtest."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal as D
import json
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen
from funding_arbi import Client


def ms(date):
    return int(datetime.fromisoformat(date).replace(tzinfo=timezone.utc).timestamp()*1000)


def study(job):
    asset, month = job
    entry=ms(f'2026-{month:02d}-01T00:00:00')
    expiry=ms('2026-09-25T08:00:00' if month<=9 else '2026-12-25T08:00:00')
    suffix='260925' if month<=9 else '261225'
    symbol=asset+'USDT'
    params={'symbol':symbol,'interval':'1m','startTime':entry,'endTime':entry+59999,'limit':1}
    url='https://data-api.binance.vision/api/v3/klines?'+urlencode(params)
    with urlopen(url,timeout=20) as response: spot=json.load(response)
    params['symbol']=symbol+'_'+suffix
    future=Client('binance')._request('/fapi/v1/klines',params)
    if not spot or not future: raise ValueError('Missing candle '+str(job))
    s,f=spot[0],future[0]
    if s[0]!=entry or f[0]!=entry or D(s[5])<=0 or D(f[5])<=0:
        raise ValueError('Timestamp/volume check failed '+str(job))
    S,F=D(s[4]),D(f[4]);basis=F/S-1
    days=D(expiry-entry-60000)/D(86400000)
    return {'asset':asset,'entry_utc':f'2026-{month:02d}-01T00:01:00Z',
            'contract':params['symbol'],'expiry_ms':expiry,'days':str(days),
            'spot_close':str(S),'futures_close':str(F),'entry_basis':str(basis),
            'notional_gross_apr':str(basis*365/days),
            'capital_gross_apr_40pct_deployed':str(basis*D('.4')*365/days),
            'capital_scenario_apr_after_12usd_cost':str((basis*4000-12)/10000*365/days),
            'scenario_profit_after_12usd_cost':str(basis*4000-12),
            'raw_spot':s,'raw_future':f}

if __name__=='__main__':
    with ThreadPoolExecutor(max_workers=3) as pool:
        rows=list(pool.map(study,[(a,m) for m in range(7,12) for a in ['BTC','ETH']]))
    settlements={a:Client('binance')._request('/futures/data/delivery-price',{'pair':a+'USDT'}) for a in ['BTC','ETH']}
    result={'method':'Entry candle close basis; assumes exit spot equals delivery index. No verified September settlement or historical executable quotes; not realized PnL.',
            'capital':10000,'spot_notional':4000,'margin':4000,'reserve':2000,
            'cost_assumption_usd':12,'rows':rows,'delivery_api_response':settlements}
    p=Path('data/research/delivery_basis_history.json');p.parent.mkdir(parents=True,exist_ok=True)
    p.write_text(json.dumps(result,indent=2))
    for r in rows:
        print(r['asset'],r['entry_utc'],r['spot_close'],r['futures_close'],
              'days',round(D(r['days']),2),'basis%',round(D(r['entry_basis'])*100,3),
              'nominalAPR%',round(D(r['notional_gross_apr'])*100,2),
              'capitalNetAPR%',round(D(r['capital_scenario_apr_after_12usd_cost'])*100,2),
              'profit',round(D(r['scenario_profit_after_12usd_cost']),2))
