import unittest
from unittest.mock import patch
from funding_arbi import Client, APIError


class FundingTests(unittest.TestCase):
    def test_okx_rate_belongs_to_funding_time_not_next_time(self):
        client = Client('okx')
        with patch.object(client, '_request', side_effect=[[
            {'fundingRate': '0.001', 'fundingTime': '1000',
             'nextFundingTime': '3601000', 'ts': '500'}], [{'markPx': '100'}]]):
            result = client.snapshot('BTC-USDT-SWAP')
        self.assertEqual(result['funding_time_ms'], 1000)
        self.assertEqual(result['interval_ms'], 3600000)
        self.assertEqual(result['rate_kind'], 'estimate')

    def test_okx_history_uses_realized_rate_and_pages_backwards(self):
        client = Client('okx')
        with patch.object(client, '_request', side_effect=[[
            {'fundingTime': '30', 'fundingRate': '0.9', 'realizedRate': '-0.01'}], [
            {'fundingTime': '20', 'fundingRate': '0.9', 'realizedRate': '0.02'},
            {'fundingTime': '5', 'fundingRate': '0.9', 'realizedRate': '0.03'}]]), patch('time.sleep'):
            result = client.funding_history('BTC-USDT-SWAP', 10, 30)
        self.assertEqual([r['funding_time_ms'] for r in result], [20, 30])
        self.assertEqual(result[-1]['funding_rate'], '-0.01')

    def test_forward_pagination_and_deduplication(self):
        client = Client('binance')
        with patch.object(client, '_request', side_effect=[[
            {'fundingTime': 10, 'fundingRate': '0.1'}], [
            {'fundingTime': 10, 'fundingRate': '0.1'},
            {'fundingTime': 20, 'fundingRate': '0.2'}], []]) as request, patch('time.sleep'):
            result = client.funding_history('BTCUSDT', 10, 30)
        self.assertEqual(len(result), 2)
        self.assertEqual(request.call_args_list[1].args[1]['startTime'], 11)

    def test_history_rejects_stuck_cursor(self):
        client = Client('hyperliquid')
        with patch.object(client, '_request', return_value=[{'time': 10, 'fundingRate': '0'}]), patch('time.sleep'):
            with self.assertRaises(APIError):
                client.funding_history('BTC', 10, 30)

    def test_binance_dynamic_interval(self):
        client = Client('binance')
        with patch.object(client, '_request', side_effect=[
            {'lastFundingRate': '0', 'nextFundingTime': 100, 'time': 10,
             'markPrice': '1', 'indexPrice': '1'},
            [{'symbol': 'BTCUSDT', 'fundingIntervalHours': 1}]]):
            self.assertEqual(client.snapshot('BTCUSDT')['interval_ms'], 3600000)


if __name__ == '__main__':
    unittest.main()
