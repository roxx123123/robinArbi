import unittest
import io
from urllib.error import HTTPError
from unittest.mock import MagicMock
from unittest.mock import patch
from funding_arbi.clients import APIError
from funding_arbi.deribit import DeribitClient
from scripts.research_deribit import fee, put_pnl


class DeribitTests(unittest.TestCase):
    def test_same_timestamp_trades_survive_sequence_pagination(self):
        c = DeribitClient()
        pages = [
            {'trades': [{'trade_seq': 1, 'timestamp': 10}], 'has_more': True},
            {'trades': [{'trade_seq': 2, 'timestamp': 10},
                        {'trade_seq': 3, 'timestamp': 20}], 'has_more': True}]
        with patch.object(c, '_request', side_effect=pages) as request, patch('time.sleep'):
            rows = c.trades('BTC_USDC-X', 10, 15)
        self.assertEqual([x['trade_seq'] for x in rows], [1, 2])
        self.assertEqual(request.call_args_list[1].args[1]['start_seq'], 2)
        self.assertNotIn('start_timestamp', request.call_args_list[1].args[1])
        self.assertTrue(request.call_args_list[1].kwargs['history'])

    def test_history_stuck_cursor_is_error(self):
        c = DeribitClient()
        page = {'trades': [{'trade_seq': 1, 'timestamp': 10}], 'has_more': True}
        with patch.object(c, '_request', return_value=page), patch('time.sleep'):
            with self.assertRaises(APIError):
                c.trades('X', 0, 30)

    def test_rate_limit_retries_and_rpc_error_is_not_data(self):
        response = MagicMock()
        response.__enter__.return_value = io.StringIO('{"result": []}')
        limited = HTTPError('https://example.invalid', 429, 'limited', {}, None)
        with patch('funding_arbi.deribit.urlopen', side_effect=[limited, response]) as req, patch('time.sleep'):
            self.assertEqual(DeribitClient().instruments(), [])
            self.assertEqual(req.call_count, 2)
        response.__enter__.return_value = io.StringIO('{"error": {"code": -32602}}')
        with patch('funding_arbi.deribit.urlopen', return_value=response), patch('time.sleep'):
            with self.assertRaises(APIError):
                DeribitClient().instruments()

    def test_invalid_range(self):
        with self.assertRaises(ValueError):
            DeribitClient().trades('X', 30, 10)

    def test_put_loss_exceeds_collected_premium(self):
        self.assertEqual(put_pnl(50000, 1000, 30000, .1), -1900)
        self.assertEqual(put_pnl(50000, 1000, 60000, .1), 100)

    def test_fee_cap_uses_premium_and_underlying(self):
        self.assertAlmostEqual(fee(60000, 10), 1.25)
        self.assertAlmostEqual(fee(60000, 1000), 18)


if __name__ == '__main__':
    unittest.main()
