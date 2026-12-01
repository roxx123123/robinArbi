import hashlib
import hmac
import json
import os
import unittest
from decimal import Decimal as D
from unittest.mock import patch

from funding_arbi.spot import fees


class FeeTests(unittest.TestCase):
    def setUp(self):
        fees._cache.clear();fees._public_cache.clear()
        self.now=1000000

    def test_binance_directional_tax_special_no_assumed_discount(self):
        payload={'symbol':'AIUSDT','standardCommission':{'taker':'.001','buyer':'.0001','seller':'.0002'},
                 'taxCommission':{'taker':'.00001','buyer':'0','seller':'.00001'},
                 'specialCommission':{'taker':'.00002','buyer':'0','seller':'0'},
                 'discount':{'enabledForAccount':True,'enabledForSymbol':True,'discount':'.75'}}
        r=fees.parse('binance','AIUSDT',payload)
        self.assertEqual(D(r['buy_taker']),D('.00113'))
        self.assertEqual(D(r['sell_taker']),D('.00124'))
        self.assertIn('before_optional',r['note'])
        with self.assertRaises(ValueError): fees.parse('binance','BTCUSDT',payload)

    def test_account_parser_fields(self):
        cases=[('mexc',{'data':{'takerCommission':0}},'0'),
               ('bitget',{'data':{'takerFeeRate':'.002'}},'.002'),
               ('kucoin',{'data':[{'symbol':'OTHER','takerFeeRate':'.9'},{'symbol':'AI','takerFeeRate':'.001'}]},'.001'),
               ('bybit',{'result':{'list':[{'symbol':'AI','takerFeeRate':'.001'}]}},'.001'),
               ('gate',{'taker_fee':'.001'},'.001'),
               ('kraken',{'result':{'fees':{'XXBTZUSD':{'fee':'.4'}}}},'.004')]
        for v,p,want in cases:
            with self.subTest(venue=v):
                self.assertEqual(D(fees.parse(v,'AI',p)['buy_taker']),D(want))

    def test_okx_group_match_and_charge_sign(self):
        payload={'data':[{'feeGroup':[{'groupId':'1','taker':'-.001'},{'groupId':'2','taker':'-.002'}]}]}
        with patch.object(fees.sources,'request',return_value={'data':[{'groupId':'2'}]}):
            self.assertEqual(D(fees.parse('okx','AI-USDT',payload)['buy_taker']),D('.002'))
        with self.assertRaises(ValueError): fees.parse('okx','AI-USDT',{'data':[{'taker':'.001'}]})

    def test_invalid_rates_rejected_not_zero(self):
        for v in ('NaN','Infinity','-.01','1',''):
            with self.subTest(value=v), self.assertRaises(Exception): fees.rate(v)

    def test_kucoin_public_coefficient(self):
        with patch.object(fees,'public_data',return_value={'AI':{'takerFeeRate':'.001','takerCoefficient':'2'}}):
            self.assertEqual(D(fees.fallback('kucoin','AI',self.now,300)['buy_taker']),D('.002'))

    def test_actual_zero_overrides_public_fallback(self):
        with patch.object(fees,'private',return_value={'taker_fee':'0'}), \
             patch.object(fees,'fallback') as fallback, patch.object(fees.sources,'now_ms',return_value=self.now):
            r=fees.collect({('gate','AI_USDT')},self.now)
        self.assertEqual(r[('gate','AI_USDT')]['source'],'account_api')
        self.assertEqual(D(r[('gate','AI_USDT')]['buy_taker']),D(0))
        fallback.assert_not_called()

    def test_failure_falls_back_and_redacts_private_error(self):
        with patch.object(fees,'private',side_effect=RuntimeError('secret signedURL api-key')), \
             patch.object(fees.sources,'now_ms',return_value=self.now):
            r=fees.collect({('binance','AIUSDT')},self.now)[('binance','AIUSDT')]
        self.assertEqual(r['source'],'public_regular_tier_snapshot')
        self.assertEqual(D(r['buy_taker']),D('.001'))
        self.assertNotIn('secret',json.dumps(r))
        self.assertNotIn('signedURL',json.dumps(r))

    def test_cache_expires_and_refreshes_account_rate(self):
        with patch.object(fees,'private',return_value={'taker_fee':'.001'}) as query, \
             patch.object(fees.sources,'now_ms',return_value=self.now):
            fees.collect({('gate','AI_USDT')},self.now)
            fees.collect({('gate','AI_USDT')},self.now+100)
        self.assertEqual(query.call_count,1)
        with patch.object(fees,'private',return_value={'taker_fee':'.0005'}), \
             patch.object(fees.sources,'now_ms',return_value=self.now+301000):
            r=fees.collect({('gate','AI_USDT')},self.now+301000)[('gate','AI_USDT')]
        self.assertEqual(D(r['buy_taker']),D('.0005'))

    def test_unknown_dex_fee_not_assumed_zero(self):
        r=fees.fallback('uniswap','pool',self.now,300)
        self.assertIsNone(r['buy_taker'])

    def test_mexc_signature_fixed_read_path(self):
        with patch.dict(os.environ,{'MEXC_API_KEY':'key','MEXC_API_SECRET':'secret'}), \
             patch.object(fees.sources,'now_ms',return_value=self.now), \
             patch.object(fees.sources,'request',return_value={}) as request:
            fees.private('mexc','AIUSDT')
        query='symbol=AIUSDT&timestamp=1000000&recvWindow=5000'
        sig=hmac.new(b'secret',query.encode(),hashlib.sha256).hexdigest()
        self.assertEqual(request.call_args[0][0],'https://api.mexc.com/api/v3/tradeFee?'+query+'&signature='+sig)
        self.assertEqual(request.call_args[1]['headers'],{'X-MEXC-APIKEY':'key'})


if __name__=='__main__': unittest.main()
