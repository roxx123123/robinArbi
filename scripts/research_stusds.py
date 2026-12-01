"""Read-only pinned-block stUSDS/Curve research. No keys, signing or transactions."""
import json
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
from urllib.request import Request, urlopen

RPC = 'https://ethereum-rpc.publicnode.com'
VAULT = '0x99CD4Ec3f88A45940936F469E4bB72A2A701EEB9'
POOL = '0x2C7C98A3b1582D83c43987202aEFf638312478aE'
USDS = '0xdC035D45d973E3EC169d2276DDab16f1e407384F'
WAD = 10**18


def rpc(method, params):
    req = Request(RPC, data=json.dumps({'jsonrpc':'2.0','id':1,'method':method,'params':params}).encode(),
                  headers={'Content-Type':'application/json'})
    with urlopen(req, timeout=20) as response:
        result = json.load(response)
    if 'error' in result:
        raise ValueError(result['error'])
    return result['result']


def word(value):
    return format(value, '064x')


def main():
    block = rpc('eth_blockNumber', [])
    header = rpc('eth_getBlockByNumber', [block, False])
    chain = int(rpc('eth_chainId', []), 16)
    if chain != 1:
        raise ValueError('Expected Ethereum mainnet')
    selectors, calls = {}, []

    def call(address, signature, args=''):
        if signature not in selectors:
            selectors[signature] = rpc('web3_sha3', ['0x'+signature.encode().hex()])[:10]
        data = selectors[signature]+args
        result = rpc('eth_call', [{'to':address,'data':data},block])
        calls.append({'to':address,'function':signature,'args':args,'raw':result})
        return result

    def number(address, signature, args=''):
        return int(call(address,signature,args),16)

    def addr(address, signature, args=''):
        return '0x'+call(address,signature,args)[-40:]

    if addr(VAULT,'asset()').lower() != USDS.lower():
        raise ValueError('Unexpected vault asset')
    if number(VAULT,'decimals()')!=18 or number(USDS,'decimals()')!=18:
        raise ValueError('Unexpected decimals')
    coins=[addr(POOL,'coins(uint256)',word(i)) for i in (0,1)]
    if [x.lower() for x in coins]!=[USDS.lower(),VAULT.lower()]:
        raise ValueError('Unexpected Curve coin order')
    nav=D(number(VAULT,'convertToAssets(uint256)',word(WAD)))/WAD
    total=D(number(VAULT,'totalAssets()'))/WAD
    supply=D(number(VAULT,'totalSupply()'))/WAD
    rate=D(number(VAULT,'str()'))/D(10**27)
    clip=addr(VAULT,'clip()')
    stopped=number(clip,'stopped()')
    poolshares=D(number(VAULT,'balanceOf(address)',POOL[2:].rjust(64,'0')))/WAD
    withdraw=D(number(VAULT,'maxWithdraw(address)',POOL[2:].rjust(64,'0')))/WAD
    vat=addr(VAULT,'vat()');ilk=call(VAULT,'ilk()')
    raw=call(vat,'ilks(bytes32)',ilk[2:])[2:]
    fields=[int(raw[i:i+64],16) for i in range(0,len(raw),64)]
    debt=D(fields[0])*D(fields[1])/D(10**45)
    quotes=[]
    for budget in (500,1000,3000,10000):
        output=number(POOL,'get_dy(int128,int128,uint256)',word(0)+word(1)+word(budget*WAD))
        shares=D(output)/WAD
        back=number(POOL,'get_dy(int128,int128,uint256)',word(1)+word(0)+word(output))
        price=D(budget)/shares
        discount=1-price/nav
        row={'budget_usds':budget,'stusds_received':str(shares),'price_usds':str(price),
             'discount_to_accounting_nav':str(discount),
             'full_nav_recovery_return_ex_gas':str(nav/price-1),
             'reverse_quote_same_initial_state_usds':str(D(back)/WAD),
             'recovery_scenarios_pnl_usds_ex_gas':{str(h):str(shares*nav*D(h)-budget)
                                                   for h in ('1','0.95','0.90','0.80','0.50')}}
        quotes.append(row)
    result={'rpc':RPC,'chain_id':chain,'block':int(block,16),'block_hash':header['hash'],
            'block_time_utc':datetime.fromtimestamp(int(header['timestamp'],16),timezone.utc).isoformat(),
            'vault':VAULT,'pool':POOL,'nav_usds_per_share':str(nav),'total_assets_usds':str(total),
            'total_supply':str(supply),'stored_vat_debt_usds_not_fully_accrued':str(debt),
            'rate_apr_simple':str((rate-1)*31536000),'rate_apy_compounded':str(rate**31536000-1),
            'clip':clip,'clip_stopped':stopped,'pool_stusds_balance':str(poolshares),
            'pool_holder_max_withdraw_usds':str(withdraw),'quotes':quotes,'raw_calls':calls,
            'limits':['get_dy includes pool pricing/fees but excludes gas, USDT/USDC conversion and MEV.',
                      'Reverse quote uses unchanged pool state, not an exact round-trip simulation.',
                      'Accounting NAV is not guaranteed recovery. No future interest assumed.',
                      'maxWithdraw is for the Curve pool holder, not aggregate liquidity.',
                      'No wallet transaction, allowance or gas estimate; no execution guarantee.']}
    path=Path('data/research/stusds/onchain_snapshot.json');path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(result,indent=2))
    path.with_name('onchain_snapshot_{}.json'.format(result['block'])).write_text(json.dumps(result,indent=2))
    print(json.dumps({k:v for k,v in result.items() if k!='raw_calls'},indent=2))


if __name__=='__main__':
    main()
