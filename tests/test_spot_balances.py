import io
import json
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from funding_arbi.spot import balances, presentation, networks
from funding_arbi.spot.engine import connect
from funding_arbi.spot_monitor import queue_summary, alert_text


class BalanceTests(unittest.TestCase):
    def test_spot_free_and_locked_use_decimal_and_keep_dust(self):
        rows=balances.parse('binance',{'balances':[
            {'asset':'USDT','free':'1.1','locked':'2.2'},
            {'asset':'BTC','free':'0.00000001','locked':'0'},
            {'asset':'ZERO','free':'0','locked':'0'}]})
        self.assertEqual(len(rows),2)
        self.assertEqual(rows[1]['total'],'3.3')
        self.assertEqual(rows[0]['total'],'1E-8')

    def test_unified_wallet_not_assumed_available_or_net(self):
        rows=balances.parse('bybit',{'result':{'list':[{'coin':[
            {'coin':'USDT','walletBalance':'100','locked':'5','borrowAmount':'40'}]}]}})
        self.assertIsNone(rows[0]['available'])
        self.assertEqual(rows[0]['total'],'100')
        self.assertEqual(rows[0]['debt'],'40')

    def test_kucoin_account_scopes_remain_separate(self):
        rows=balances.parse('kucoin',{'data':[
            {'currency':'USDT','type':'main','balance':'10','available':'9','holds':'1'},
            {'currency':'USDT','type':'trade','balance':'20','available':'20','holds':'0'}]})
        self.assertEqual(len(rows),2)
        self.assertEqual({x['account'] for x in rows},{'资金','现货'})

    def test_request_fixed_read_only_get_and_no_empty_query_in_signature(self):
        with patch.dict(os.environ,{'OKX_API_KEY':'key','OKX_API_SECRET':'secret',
                                    'OKX_API_PASSPHRASE':'pass'},clear=True), \
             patch.object(balances,'urlopen',return_value=io.BytesIO(b'{"code":"0","data":[]}')) as send:
            balances.request('okx')
        req=send.call_args[0][0]
        self.assertEqual(req.get_method(),'GET')
        self.assertEqual(req.full_url,'https://www.okx.com/api/v5/account/balance')
        self.assertEqual(req.get_header('User-agent'),'funding-arbi/spot-monitor')
        self.assertIsNone(req.data)

    def test_failed_request_does_not_expose_signed_url_or_response_message(self):
        error=HTTPError('https://secret-url',401,'bad',{},io.BytesIO(
            b'{"code":-2015,"msg":"private secret credential"}'))
        with patch.dict(os.environ,{'BINANCE_API_KEY':'key','BINANCE_API_SECRET':'secret'},clear=True), \
             patch.object(balances,'urlopen',side_effect=error):
            result=balances.fetch('binance')
        self.assertEqual(result['status'],'error')
        self.assertEqual(result['rows'],[])
        self.assertEqual(result['error'],'HTTP 401 / API -2015')
        self.assertNotIn('secret',json.dumps(result))

    def test_okx_cash_balance_and_liability_are_separate(self):
        rows=balances.parse('okx',{'data':[{'details':[{
            'ccy':'ETH','cashBal':'3','availBal':'','frozenBal':'0','liab':'1'}]}]})
        self.assertEqual(rows[0]['total'],'3')
        self.assertEqual(rows[0]['debt'],'1')
        self.assertIsNone(rows[0]['available'])

    def test_gate_and_bitget_include_frozen_amounts(self):
        gate=balances.parse('gate',[{'currency':'USDT','available':'12','locked':'2'}])
        bitget=balances.parse('bitget',{'data':[{'coin':'USDT','available':'12','frozen':'1','locked':'2'}]})
        self.assertEqual(gate[0]['total'],'14')
        self.assertEqual(bitget[0]['total'],'15')
        self.assertEqual(bitget[0]['frozen'],'3')

    def test_missing_or_invalid_balance_is_not_zero(self):
        with patch.object(balances,'request',return_value={'balances':[{'asset':'BTC','free':'oops','locked':'0'}]}):
            result=balances.fetch('binance')
        self.assertEqual(result['status'],'error')

    def test_mexc_never_requested(self):
        with patch.dict(os.environ,{'MEXC_API_KEY':'key','MEXC_API_SECRET':'secret'},clear=True), \
             patch.object(balances,'fetch') as fetch:
            self.assertEqual(balances.collect(['mexc','binance']),[])
            fetch.assert_not_called()

    def test_assets_at_top_and_summary_queue_preserves_them(self):
        assets=[dict(venue='binance',scope='现货',status='ok',error=None,checked_ms=1000,
                     rows=[dict(coin='BTC',account='现货',total='0.01',available='0.01',frozen='0',debt=None)]),
                dict(venue='okx',scope='交易账户',status='error',error='HTTP 403',checked_ms=1000,rows=[])]
        assets[0]['valuation']=dict(usdt='650',unpriced=[])
        report=dict(top5=[],at_ms=1000,at_utc='2026-11-27',coverage=[],assets=assets)
        db=connect(':memory:')
        queue_summary(db,report)
        event=json.loads(db.execute('select payload from alerts').fetchone()[0]);db.close()
        text=alert_text(event)
        self.assertLess(text.index('账户资产'),text.index('一、已核验'))
        self.assertIn('HTTP 403',text)
        self.assertIn('650.00',text)
        self.assertIn('总计',text)
        self.assertNotIn('BTC',text)
        self.assertEqual(event['report']['assets'],assets)

    def test_valuation_does_not_mix_venues_or_assume_stablecoin_parity(self):
        from funding_arbi.spot_monitor import load_config
        account=dict(venue='binance',status='ok',rows=[
            dict(coin='USDT',total='100',debt=None),
            dict(coin='BTC',total='2',debt=None),
            dict(coin='USDC',total='50',debt=None)])
        def market(venue,base,bid,stamp=1000):
            return dict(venue=venue,base=base,quote='USDT',bid=bid,
                        kind='book_top',source_ms=stamp,received_ms=stamp)
        markets=[market('binance','BTC','100'),market('gate','USDC','1'),
                 market('binance','USDC','0.99',stamp=-100000)]
        balances.value_accounts([account],markets,1000,load_config(None))
        self.assertEqual(account['valuation']['usdt'],'300')
        self.assertEqual(account['valuation']['unpriced'],['USDC'])
        markets.append(market('binance','USDC','0.99'))
        balances.value_accounts([account],markets,1000,load_config(None))
        self.assertEqual(account['valuation']['usdt'],'349.50')
        self.assertEqual(account['valuation']['unpriced'],[])

    def test_unpriced_and_failed_accounts_not_rendered_as_zero(self):
        from funding_arbi.spot_monitor import load_config
        accounts=[dict(venue='binance',status='ok',rows=[dict(coin='XYZ',total='1')]),
                  dict(venue='okx',status='error',rows=[],error='HTTP 403')]
        balances.value_accounts(accounts,[],1000,load_config(None))
        text=presentation.render([],'2026-11-27',assets=accounts)
        self.assertNotIn('0.00',text)
        self.assertNotIn('部分统计',text)
        self.assertNotIn('缺估值行情',text)
        self.assertNotIn('未估值',text)
        self.assertIn('okx：HTTP 403',text)

    def test_compact_value_hides_unpriced_tokens_and_sums_only_priced_value(self):
        accounts=[
            dict(venue='binance',status='ok',rows=[],valuation=dict(usdt='123.45',unpriced=['XYZ'])),
            dict(venue='gate',status='ok',rows=[],valuation=dict(usdt='10',unpriced=[]))]
        text=presentation.render([],'2026-11-27',assets=accounts)
        self.assertIn('账户价值',text)
        self.assertIn('133.45',text)
        self.assertNotIn('XYZ',text)
        self.assertNotIn('未估值',text)
        self.assertNotIn('余额估值',text)
        self.assertNotIn('状态',text)

    def test_null_chain_list_does_not_break_whole_kucoin_snapshot(self):
        result=networks.parse('kucoin',{'data':[{'currency':'OLD','chains':None},
                                               {'currency':'BTC','chains':[]}]})
        self.assertEqual(set(result),{'OLD','BTC'})
        self.assertEqual(result['OLD']['networks'],[])


if __name__=='__main__': unittest.main()
