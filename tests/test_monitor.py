import json
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from funding_arbi import Client
from funding_arbi.monitor import Store, annualize, long_term, normalize_book, short_term, validate, vwap


class MonitorTests(unittest.TestCase):
    def test_simple_apr_uses_duration_and_preserves_sign(self):
        self.assertEqual(annualize('0.0001', 8*3600000), D('0.1095'))
        self.assertEqual(annualize('-0.03', 30*86400000), D('-0.365'))
        self.assertEqual(annualize('0.0001', 3600000), D('0.876'))
        with self.assertRaises(ValueError):
            annualize('0.01', 0)

    def config(self):
        config = json.loads(Path('configs/natgas.json').read_text())
        config.update(quantity='1', exit_buffer_ms=100, horizon_hours=1)
        return config

    def observation(self, funding_time, rate):
        return {'exchange': 'binance', 'symbol': 'X', 'received_at_ms': 1000,
                'quantity_multiplier': '1',
                'raw_book': {'E': 1000, 'bids': [['99', '10']], 'asks': [['101', '10']]},
                'snapshot': {'received_at_ms': 1000, 'source_time_ms': 1000,
                             'funding_time_ms': funding_time, 'interval_ms': 3600000,
                             'funding_rate': rate, 'mark_price': '100', 'index_price': '100'}}

    def test_vwap_and_insufficient_depth(self):
        self.assertEqual(vwap([(D(10), D(2)), (D(12), D(2))], D(3)), D(32)/3)
        with self.assertRaises(ValueError):
            vwap([(D(10), D(2))], D(3))

    def test_okx_sizes_are_converted_to_base(self):
        book = normalize_book('okx', {'ts': '1000', 'bids': [['99','10','0','1']],
                                     'asks': [['101','20','0','1']]}, '0.01')
        self.assertEqual(book['bids'][0][1], D('0.10'))

    def test_window_cashflow_directions_and_missing_fees(self):
        result = short_term([self.observation(4000, '0.02'), self.observation(2000, '0.01')],
                            self.config(), 1000)
        window = next(x for x in result['windows'] if x['exit_ms']==2100 and x['long_leg']==0)
        self.assertEqual(D(window['static_funding_quote']), D(1))
        self.assertIsNone(window['scenario_net_after_budget'])
        opposite = next(x for x in result['windows'] if x['exit_ms']==2100 and x['long_leg']==1)
        self.assertEqual(D(opposite['static_funding_quote']), D(-1))

    def test_costs_count_all_four_fills(self):
        config = self.config()
        for leg in config['legs']:
            leg['fee_rate'] = '0.001'
        config['basis_risk_budget_quote'] = '0.5'
        result = short_term([self.observation(4000, '0.02'), self.observation(2000, '0.01')], config, 1000)
        w = next(x for x in result['windows'] if x['exit_ms']==2100 and x['long_leg']==0)
        self.assertEqual(D(w['roundtrip_fees_quote']), D('0.4'))
        self.assertEqual(D(w['current_roundtrip_spread_cost']), D('4'))
        self.assertEqual(D(w['scenario_net_after_budget']), D('-3.9'))

    def test_expired_schedule_and_stale_book_block_windows(self):
        result = short_term([self.observation(900, '0.1'), self.observation(2000,'0')], self.config(),1000)
        self.assertEqual(result['windows'], [])
        self.assertIn('expired_or_invalid_funding_schedule', result['reasons'])
        result = short_term([self.observation(999999,'0'),self.observation(999999,'0')],self.config(),100000)
        self.assertIn('stale_or_future_timestamp',result['reasons'])

    def test_empty_history_not_zero_return(self):
        rows = long_term([[], []], 10000000000)
        self.assertTrue(all(x['status']=='insufficient_data' for x in rows))
        self.assertTrue(all(x['cumulative_rate_spread'] is None for x in rows))

    def test_history_dedup_snapshots_append(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(str(Path(directory)/'monitor.db'))
            observation = self.observation(2000,'0')
            event = {'exchange':'binance','symbol':'X','funding_time_ms':500,'funding_rate':'0.1'}
            store.save(observation,[event]); store.save(observation,[event])
            self.assertEqual(len(store.history({'exchange':'binance','symbol':'X'},0,1000)),1)
            self.assertEqual(store.db.execute('SELECT count(*) FROM observations').fetchone()[0],2)
            store.db.close()

    def test_hip3_snapshot_uses_named_dex(self):
        client=Client('hyperliquid')
        with patch.object(client,'_request',return_value=[{'universe':[{'name':'xyz:NATGAS'}]},
                [{'funding':'0.001','markPx':'3','oraclePx':'3'}]]) as request:
            client.snapshot('xyz:NATGAS')
        self.assertEqual(request.call_args.kwargs['body']['dex'],'xyz')

    def test_invalid_config(self):
        config=self.config(); config['quantity']='NaN'
        with self.assertRaises(ValueError): validate(config)


if __name__ == '__main__':
    unittest.main()
