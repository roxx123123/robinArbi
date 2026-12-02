import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from funding_arbi.env import load_local_env
from funding_arbi.spot import balances, hyperliquid_account as hl, presentation


class HyperliquidAccountTests(unittest.TestCase):
    def test_env_loads_master_address(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {}, clear=True):
            p=Path(d)/'.env'
            p.write_text("HYPERLIQUID_WALLET_ADDRESS='0x"+'1'*40+"'\n")
            load_local_env(p)
            self.assertTrue(balances.configured('hyperliquid'))

    def test_agent_secret_is_not_an_account_address(self):
        with patch.dict(os.environ, {'HYPERLIQUID_API_SECRET':'secret'}, clear=True), patch.object(hl,'info') as query:
            r=hl.fetch()
            self.assertEqual(r['status'],'error')
            query.assert_not_called()

    def test_unified_holdings_use_token_identity_and_do_not_double_count_perps(self):
        responses=['unifiedAccount', {'balances':[
            {'coin':'USDC','token':0,'total':'100','hold':'20'},
            {'coin':'SAME','token':8,'total':'2','hold':'0'},
            {'coin':'USDC','token':9,'total':'999','hold':'0'}]},
            {'universe':[{'tokens':[8,0],'name':'@8'}]},
            {'time':1000,'levels':[[{'px':'3'}],[]]}]
        with patch.dict(os.environ,{'HYPERLIQUID_WALLET_ADDRESS':'0x'+'1'*40},clear=True), \
             patch.object(hl,'info',side_effect=responses) as query, patch.object(hl.sources,'now_ms',return_value=1000):
            r=hl.fetch()
        self.assertEqual(r['valuation']['value'],'106')
        self.assertEqual(r['valuation']['unpriced'],['9'])
        self.assertIsNone(r['valuation']['usdt'])
        self.assertIsNone(r['rows'][0]['available'])
        self.assertNotIn('clearinghouseState',[c.args[0] for c in query.call_args_list])
        balances.value_accounts([r],[],1000,{})
        self.assertEqual(r['valuation']['value'],'106')
        text=presentation.render([],'2026-12-02',assets=[r,dict(venue='binance',status='ok',valuation={'usdt':'50'})])
        self.assertIn('106.00 USDC',text)
        self.assertIn('总计 USDT',text)
        self.assertNotIn('156.00',text)

    def test_failed_response_not_silently_zero_or_secret(self):
        with patch.dict(os.environ,{'HYPERLIQUID_WALLET_ADDRESS':'0x'+'1'*40},clear=True), \
             patch.object(hl,'info',side_effect=RuntimeError('secret address')):
            r=hl.fetch()
        self.assertEqual(r['status'],'error')
        self.assertNotIn('secret',json.dumps(r))
        self.assertNotIn('valuation',r)

    def test_unsupported_portfolio_mode_is_not_reported_as_complete(self):
        with patch.dict(os.environ,{'HYPERLIQUID_WALLET_ADDRESS':'0x'+'1'*40},clear=True), \
             patch.object(hl,'info',return_value='portfolioMargin'):
            self.assertEqual(hl.fetch()['status'],'error')

    def test_only_unsigned_info_requests(self):
        with patch.object(hl,'urlopen',return_value=io.BytesIO(b'{}')) as send:
            hl.info('spotClearinghouseState',user='0x'+'1'*40)
        request=send.call_args.args[0]
        self.assertEqual(request.full_url,'https://api.hyperliquid.xyz/info')
        self.assertEqual(json.loads(request.data)['type'],'spotClearinghouseState')
        self.assertNotIn('signature',json.loads(request.data))
        with self.assertRaises(ValueError): hl.info('order')
