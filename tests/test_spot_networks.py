import hashlib
import hmac
import json
import os
import unittest
from decimal import Decimal as D
from unittest.mock import patch

from funding_arbi.spot import networks, routes
from funding_arbi.spot.engine import connect, update_alerts
from funding_arbi.spot_monitor import alert_text, load_config


class NetworkTests(unittest.TestCase):
    def setUp(self):
        networks._cache.clear()
        self.now = 1000000
        self.cfg = load_config(None)
        self.addr = '0x' + 'a' * 40

    def meta(self, chain='BSC', addr=None, **kwargs):
        n = networks.network('AI', chain, addr or self.addr, deposit=True, withdraw=True,
                             withdraw_fee='1', fee_rate='0', withdraw_min='1', deposit_min='0',
                             denomination='1', memo=False, confirmations=10, busy=False)
        n.update(kwargs)
        return dict(networks=[n], checked_ms=self.now, error=None)

    def test_alias_and_evm_checksum_match(self):
        r=networks.compatible(self.meta('BSC'),self.meta('BEP20',self.addr.upper().replace('0X','0x')),self.now)
        self.assertEqual(r['status'],'network_verified')

    def test_same_contract_on_different_chain_is_blocked(self):
        r=networks.compatible(self.meta('BSC'),self.meta('ETH'),self.now)
        self.assertEqual(r['status'],'blocked')

    def test_full_address_not_short_prefix_suffix(self):
        other=self.addr[:12]+'b'+self.addr[13:]
        self.assertEqual(networks.short_address(other),networks.short_address(self.addr))
        self.assertEqual(networks.compatible(self.meta(),self.meta(addr=other),self.now)['reason'],'contract_mismatch')

    def test_solana_identifiers_case_sensitive(self):
        a=self.meta('SOL','Abc123');b=self.meta('SOL','abc123')
        self.assertEqual(networks.compatible(a,b,self.now)['status'],'blocked')

    def test_unknown_chain_not_equal_by_spelling(self):
        self.assertEqual(networks.compatible(self.meta('NEW'),self.meta('NEW'),self.now)['status'],'unknown')

    def test_missing_contract_and_scaled_unit_do_not_match(self):
        a=self.meta();a['networks'][0]['identity']=None
        self.assertEqual(networks.compatible(a,self.meta(),self.now)['status'],'unknown')
        self.assertEqual(networks.compatible(self.meta(denomination='1000'),self.meta(),self.now)['status'],'blocked')

    def test_directional_status_and_staleness(self):
        a=self.meta(deposit=False);b=self.meta(withdraw=False)
        self.assertEqual(networks.compatible(a,b,self.now)['status'],'network_verified')
        self.assertEqual(networks.compatible(b,a,self.now)['status'],'blocked')
        self.assertEqual(networks.compatible(a,b,self.now+300001)['status'],'unknown')
        self.assertEqual(networks.compatible(self.meta(withdraw=None),b,self.now)['status'],'unknown')

    def test_native_identity_requires_explicit_chain_asset(self):
        self.assertEqual(networks.network('BTC','BTC')['identity'],'native:BTC')
        self.assertIsNone(networks.network('AI','BTC')['identity'])

    def test_real_ai_fixture_prevents_gate_to_gensyn(self):
        gate=networks.parse('gate',{'coin':'AI','chains':[{'chain':'BSC','contract_address':'0xBDA011D7F8EC00F66C1923B049B94c67d148d8b2','is_disabled':0,'is_deposit_disabled':0,'is_withdraw_disabled':0}]})['AI']
        bitget=networks.parse('bitget',{'data':[{'coin':'AI','chains':[{'chain':'Gensyn','contractAddress':'0x4e742319f6b0fec4afa504fc8ed3ceab0fb751a2','withdrawable':'true','rechargeable':'true'}]}]})['AI']
        for m in (gate,bitget): m.update(checked_ms=self.now,error=None)
        self.assertEqual(networks.compatible(gate,bitget,self.now)['status'],'blocked')

    def test_signed_request_uses_only_fixed_read_endpoint(self):
        with patch.dict(os.environ,{'BINANCE_API_KEY':'key','BINANCE_API_SECRET':'secret'}), \
             patch.object(networks.sources,'now_ms',return_value=self.now), \
             patch.object(networks.sources,'request',return_value=[]) as request:
            networks.signed_currencies('binance')
        url=request.call_args[0][0]
        query='timestamp=1000000&recvWindow=5000'
        sig=hmac.new(b'secret',query.encode(),hashlib.sha256).hexdigest()
        self.assertEqual(url,'https://api.binance.com/sapi/v1/capital/config/getall?'+query+'&signature='+sig)
        self.assertEqual(request.call_args[1]['headers'],{'X-MBX-APIKEY':'key'})

    def test_mexc_public_contract_does_not_prove_network(self):
        data={'symbols':[{'baseAsset':'AI','fullName':'Gensyn','contractAddress':self.addr}]}
        with patch.dict(os.environ,{},clear=True), patch.object(networks.sources,'request',return_value=data):
            m=networks.fetch('mexc')['AI']
        m['checked_ms']=self.now
        self.assertEqual(m['name'],'Gensyn')
        self.assertEqual(m['networks'][0]['contract'],self.addr)
        self.assertEqual(networks.compatible(m,self.meta(),self.now)['status'],'unknown')

    def test_auth_errors_are_redacted(self):
        with patch.dict(os.environ,{'MEXC_API_KEY':'key','MEXC_API_SECRET':'secret'}), \
             patch.object(networks.sources,'request',side_effect=RuntimeError('secret signed-url')):
            with self.assertRaisesRegex(RuntimeError,'^currency_metadata_request_failed$'):
                networks.signed_currencies('mexc')

    def test_bulk_fetch_cache_and_expired_failure_do_not_reuse(self):
        pairs={('bitget','AI'),('bitget','ETH')}
        with patch.object(networks,'fetch',return_value={'AI':self.meta(),'ETH':self.meta()}) as fetch, \
             patch.object(networks.sources,'now_ms',return_value=self.now):
            networks.collect(pairs,self.now)
            networks.collect(pairs,self.now+1000)
        self.assertEqual(fetch.call_count,1)
        with patch.object(networks,'fetch',side_effect=RuntimeError('failed')), \
             patch.object(networks.sources,'now_ms',return_value=self.now+301000):
            result=networks.collect(pairs,self.now+301000)
        self.assertEqual(result[('bitget','AI')]['networks'],[])

    def test_sensitive_balances_not_saved(self):
        data=[{'coin':'AI','free':'123456','locked':'999','networkList':[{'network':'BSC','contractAddress':self.addr,'depositEnable':True,'withdrawEnable':True,'withdrawFee':'1'}]}]
        parsed=networks.parse('binance',data)
        self.assertNotIn('123456',json.dumps(parsed))
        self.assertNotIn('locked',json.dumps(parsed))

    def test_okx_bybit_normalization(self):
        okx=networks.parse('okx',{'data':[{'ccy':'AI','chain':'AI-ERC20','ctAddr':self.addr,'canDep':True,'canWd':True,'fee':'2'}]})['AI']
        bybit=networks.parse('bybit',{'result':{'rows':[{'coin':'AI','chains':[{'chain':'ETH','contractAddress':self.addr,'chainDeposit':'1','chainWithdraw':'0'}]}]}})['AI']
        for m in (okx,bybit): m.update(checked_ms=self.now,error=None)
        self.assertEqual(networks.compatible(okx,bybit,self.now)['status'],'network_verified')
        self.assertEqual(networks.compatible(bybit,okx,self.now)['status'],'blocked')

    def candidate(self):
        return dict(key='AI:USDT:a>b',asset='AI',quote='USDT',buy={'venue':'binance','market':'AIUSDT'},
                    sell={'venue':'mexc','market':'AIUSDT'},spread='.1',budget='100',base_quantity='10',
                    gross_profit='10',cost_scenario_profit='9',depth_checked=True,status='observation',
                    reasons=['identity_unverified','transfer_route_unverified'],executable=False,net_profit=None)

    def test_no_metadata_suppresses_default_alert_and_old_queue(self):
        c=routes.enrich(self.candidate(),{}, {}, self.cfg,self.now)
        self.assertFalse(routes.alert_eligible(c,self.cfg))
        self.assertFalse(routes.alert_eligible(self.candidate(),self.cfg))
        self.assertIsNone(c['cost_scenario_profit'])
        db=connect(':memory:');self.cfg['confirm_rounds']=1
        self.assertEqual(update_alerts(db,[c],self.cfg,self.now),[])
        db.close()

    def test_three_leg_costs_quantity_reduction(self):
        self.cfg.update(funding_venue='binance',fee_rates={'binance':'0.01','mexc':'0.01'},transport_risk_fraction='0.01')
        metadata={(v,c):self.meta() for v in ('binance','mexc') for c in ('AI','USDT')}
        books={('binance','AIUSDT'):{'asks':[['10','100']]},('mexc','AIUSDT'):{'bids':[['12','100']]}}
        c=routes.enrich(self.candidate(),metadata,books,self.cfg,self.now)
        # 10 AI bought, .1 AI fee, 1 AI withdrawal -> 8.9 AI sold -> 106.8 USDT.
        # Sell fee 1.068 USDT, return withdrawal 1 USDT, final 104.732.
        self.assertEqual(D(c['net_after_transfer']),D('4.732'))
        self.assertEqual(D(c['cost_scenario_profit']),D('3.732'))
        self.assertTrue(routes.alert_eligible(c,self.cfg))
        text=alert_text(dict(id=1,kind='opened',at_ms=self.now,candidate=c))
        self.assertIn('BN/BSC',text)
        self.assertIn('0xaaaaaaaa…aaaaaa',text)
        self.assertIn('开/开',text)
        self.assertFalse(c['executable'])

    def test_known_negative_costs_block_alert(self):
        self.cfg.update(funding_venue='binance',fee_rates={'binance':'0.01','mexc':'0.01'})
        metadata={(v,c):self.meta() for v in ('binance','mexc') for c in ('AI','USDT')}
        books={('binance','AIUSDT'):{'asks':[['10','100']]},('mexc','AIUSDT'):{'bids':[['10.1','100']]}}
        c=routes.enrich(self.candidate(),metadata,books,self.cfg,self.now)
        self.assertEqual(c['status'],'cost_rejected')
        self.assertFalse(routes.alert_eligible(c,self.cfg))

    def test_missing_fee_or_funding_never_zero(self):
        metadata={(v,'AI'):self.meta() for v in ('binance','mexc')}
        c=routes.enrich(self.candidate(),metadata,{},self.cfg,self.now)
        self.assertIsNone(c['net_after_transfer'])
        self.assertIsNone(c['costs']['funding_fee_quote'])

    def test_transfer_minimum_percentage_and_deposit_min(self):
        route=networks.compatible(self.meta(fee_rate='.1'),self.meta(deposit_min='9'),self.now)
        self.assertIsNone(routes.transfer(route['paths'][0],D('10')))
        route['paths'][0]['sell']['deposit_min']='0'
        self.assertEqual(routes.transfer(route['paths'][0],D('10')),(D('8'),D('2')))


if __name__ == '__main__': unittest.main()
