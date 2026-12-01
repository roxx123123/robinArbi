import contextlib
import io
import unittest
from unittest.mock import patch

from funding_arbi.market_monitor import best_window, display, fetch_market, matching_pairs


class MarketTests(unittest.TestCase):
    def row(self, exchange, symbol, asset='BTC', rate='0.001', next_ms=3600000):
        return dict(exchange=exchange, symbol=symbol, asset=asset, quote='USDT',
                    rate=rate, next_ms=next_ms, interval_ms=3600000,
                    mark='100', source_ms=1000, received_ms=1000)

    def test_no_fuzzy_or_scaled_matching(self):
        rows = [self.row('binance','BTCUSDT'), self.row('hyperliquid','BTC'),
                self.row('binance','1000PEPEUSDT','1000PEPE'),
                self.row('hyperliquid','kPEPE','kPEPE')]
        pairs,rejected=matching_pairs(rows,1000)
        self.assertEqual(len(pairs),1)
        self.assertEqual(rejected,[])

    def test_expired_or_stale_rows_cannot_rank(self):
        row=self.row('binance','BTCUSDT')
        row['source_ms']=0
        pairs,rejected=matching_pairs([row,self.row('hyperliquid','BTC')],100000)
        self.assertEqual(pairs,[])
        self.assertEqual(len(rejected),2)

    def test_four_hour_vs_hourly_window(self):
        b=self.row('binance','BTCUSDT',rate='0.01',next_ms=4*3600000)
        b['interval_ms']=4*3600000
        h=self.row('hyperliquid','BTC',rate='0.001')
        result=best_window((b,h),1000,horizon_hours=3,buffer_ms=100)
        self.assertEqual(result['long_exchange'],'binance')
        self.assertEqual(result['gross_per_10000'],'30.000')
        self.assertEqual(len(result['events']),3)
        self.assertFalse(result['executable'])
        self.assertIsNone(result['net_pnl'])

    def test_negative_rate_direction(self):
        b=self.row('binance','BTCUSDT',rate='-0.01')
        h=self.row('hyperliquid','BTC',rate='0.001')
        result=best_window((b,h),1000,horizon_hours=1,buffer_ms=100)
        self.assertEqual(result['long_exchange'],'binance')
        self.assertEqual(result['gross_per_10000'],'110.000')

    def test_one_dex_failure_preserves_other_markets(self):
        def fake_hl(dex):
            if dex=='xyz': raise RuntimeError('network down')
            return [self.row('hyperliquid','BTC')]
        with patch('funding_arbi.market_monitor.binance_market',return_value=[self.row('binance','BTCUSDT')]), \
             patch('funding_arbi.market_monitor.hl_dex',side_effect=fake_hl), \
             patch('funding_arbi.market_monitor.Client._request',return_value=[None,{'name':'xyz'}]):
            rows,errors=fetch_market()
        self.assertEqual(len(rows),2)
        self.assertEqual(errors[0]['scope'],'hyperliquid:xyz')


if __name__=='__main__':
    unittest.main()
