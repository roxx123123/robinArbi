import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import URLError

from funding_arbi.clients import APIError
from funding_arbi.deribit_trade import DeribitTrader, OrderOutcomeUnknown, main


class MakerOrderTests(unittest.TestCase):
    def setUp(self):
        self.trader = DeribitTrader('testnet')
        self.inst = dict(instrument_name='ETH_USDC-X-P', kind='option', option_type='put',
                         instrument_type='linear', settlement_currency='USDC', quote_currency='USDC',
                         is_active=True, expiration_timestamp=1000000, min_trade_amount=.1,
                         tick_size=.2, tick_size_steps=[{'above_price': 50, 'tick_size': 1}],
                         base_currency='ETH', contract_size=1, strike=1400)
        self.book = dict(instrument_name='ETH_USDC-X-P', state='open', timestamp=10000,
                         asks=[[41.2, 3]], bids=[[40.6, 4]])
        self.clock = patch('funding_arbi.deribit_trade.now_ms', return_value=10000)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.trader.public._request = MagicMock(return_value=self.inst)
        self.trader.public.orderbook = MagicMock(return_value=self.book)

    def preview(self, amount='7'):
        return self.trader.preview('ETH_USDC-X-P', amount, 'test-intent')

    def test_ask1_not_bid_with_strict_maker_flags(self):
        plan = self.preview()
        p = plan['params']
        self.assertEqual(p['price'], 41.2)
        self.assertEqual(p['amount'], 7)
        self.assertTrue(p['post_only'])
        self.assertTrue(p['reject_post_only'])
        self.assertEqual(p['type'], 'limit')
        self.assertEqual(plan['gross_premium_if_fully_filled'], '288.4')
        self.assertEqual(plan['strike_liability'], '9800')

    def test_reject_bad_amounts(self):
        for amount in ('0', '-1', 'NaN', 'Infinity', '.15', 'abc'):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                self.preview(amount)

    def test_no_ask_stale_crossed_and_closed_books(self):
        for changes in ({'asks': []}, {'timestamp': -1}, {'timestamp': 20000},
                        {'bids': [[42, 1]]}, {'state': 'closed'}):
            with self.subTest(changes=changes), patch.dict(self.book, changes):
                with self.assertRaises(ValueError):
                    self.preview()

    def test_price_tick_tiers_and_put_scope(self):
        for changes in ({'asks': [[51.2, 1]]}, {'asks': [[41.3, 1]]}):
            with patch.dict(self.book, changes), self.assertRaises(ValueError):
                self.preview()
        for changes in ({'option_type': 'call'}, {'settlement_currency': 'ETH'},
                        {'expiration_timestamp': 9000}, {'is_active': False}):
            with patch.dict(self.inst, changes), self.assertRaises(ValueError):
                self.preview()

    def test_submit_records_result_and_repeated_label_blocked(self):
        self.trader.authenticate = MagicMock()
        response = {'order': {'order_id': 'USDC-1', 'order_state': 'open', 'filled_amount': 0}}
        self.trader._rpc = MagicMock(side_effect=[[], response])
        with tempfile.TemporaryDirectory() as directory:
            result = self.trader.sell_ask('ETH_USDC-X-P', '7', 'test-intent', directory)
            self.assertEqual(result['mode'], 'submitted')
            self.assertEqual(self.trader._rpc.call_args.args[0], 'private/sell')
            with self.assertRaises(ValueError):
                self.trader.sell_ask('ETH_USDC-X-P', '7', 'test-intent', directory)
            self.assertEqual(self.trader._rpc.call_count, 2)

    def test_unknown_submit_persisted_and_not_retried(self):
        self.trader.authenticate = MagicMock()
        self.trader._rpc = MagicMock(side_effect=[[], OrderOutcomeUnknown('unknown')])
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(OrderOutcomeUnknown):
                self.trader.sell_ask('ETH_USDC-X-P', '7', 'test-intent', directory)
            record = json.loads((Path(directory)/'testnet/test-intent.json').read_text())
            self.assertEqual(record['mode'], 'unknown')
            self.assertEqual(self.trader._rpc.call_count, 2)

    def test_existing_exchange_label_blocks_sell(self):
        self.trader.authenticate = MagicMock()
        self.trader._rpc = MagicMock(return_value=[{'order_id': 'already-there'}])
        with tempfile.TemporaryDirectory() as directory, self.assertRaises(ValueError):
            self.trader.sell_ask('ETH_USDC-X-P', '7', 'test-intent', directory)
        self.assertEqual(self.trader._rpc.call_count, 1)

    def test_post_only_rejection_is_not_repriced(self):
        self.trader.authenticate = MagicMock()
        self.trader._rpc = MagicMock(side_effect=[[], APIError('reject_post_only')])
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(APIError):
                self.trader.sell_ask('ETH_USDC-X-P', '7', 'test-intent', directory)
            record = json.loads((Path(directory)/'testnet/test-intent.json').read_text())
            self.assertEqual(record['mode'], 'rejected_or_not_sent')
            self.assertEqual(self.trader._rpc.call_count, 2)

    def test_transport_timeout_has_no_retry_or_secret_leak(self):
        self.trader.token = 'SECRET'
        with patch('funding_arbi.deribit_trade.urlopen', side_effect=URLError('SECRET')) as request:
            with self.assertRaises(OrderOutcomeUnknown) as exc:
                self.trader._rpc('private/sell', {}, mutation=True)
            self.assertNotIn('SECRET', str(exc.exception))
            self.assertEqual(request.call_count, 1)

    def test_auth_posts_credentials_and_networks_are_separate(self):
        response = MagicMock()
        response.__enter__.return_value = io.StringIO(json.dumps(
            {'jsonrpc': '2.0', 'id': 10000, 'result': {'access_token': 'TOKEN'}}))
        with patch.dict('os.environ', {'DERIBIT_TESTNET_CLIENT_ID': 'ID',
                                      'DERIBIT_TESTNET_CLIENT_SECRET': 'SECRET'}, clear=True), \
                patch('funding_arbi.deribit_trade.urlopen', return_value=response) as request:
            self.trader.authenticate()
            req = request.call_args.args[0]
            self.assertEqual(req.full_url, 'https://test.deribit.com/api/v2/public/auth')
            self.assertNotIn('SECRET', req.full_url)
            self.assertEqual(json.loads(req.data)['params']['client_secret'], 'SECRET')
            self.assertEqual(self.trader.token, 'TOKEN')
            with self.assertRaises(ValueError):
                DeribitTrader('mainnet').authenticate()

    def test_preview_cli_does_not_authenticate_or_submit(self):
        argv = ['trade', 'sell', '--symbol', 'ETH_USDC-X-P', '--amount', '7', '--label', 'test-intent']
        with patch('sys.argv', argv), patch('funding_arbi.deribit_trade.DeribitTrader',
                                         return_value=self.trader), patch('builtins.print'), \
                patch.object(self.trader, 'authenticate') as auth, \
                patch.object(self.trader, 'sell_ask') as sell:
            self.assertEqual(main(), 0)
            auth.assert_not_called()
            sell.assert_not_called()

    def test_cancel_uses_exact_order_id(self):
        with patch.object(self.trader, '_rpc', return_value={'order_state': 'cancelled'}) as rpc:
            self.trader.cancel('USDC-123')
            rpc.assert_called_once_with('private/cancel', {'order_id': 'USDC-123'}, mutation=True)


if __name__ == '__main__':
    unittest.main()
