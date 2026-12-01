"""Read-only Deribit options data. Amounts retain native API units."""
import argparse
import json
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .clients import APIError, now_ms


class DeribitClient:
    LIVE = 'https://www.deribit.com/api/v2/public/'
    HISTORY = 'https://history.deribit.com/api/v2/public/'

    def __init__(self, timeout=20):
        self.timeout = timeout
        self._last_request = 0.0

    def _request(self, method, params=None, history=False):
        url = (self.HISTORY if history else self.LIVE) + method
        if params:
            url += '?' + urlencode(params)
        for attempt in range(3):
            time.sleep(max(0, 1.0 - (time.monotonic() - self._last_request)))
            self._last_request = time.monotonic()
            try:
                with urlopen(Request(url, headers={'User-Agent': 'funding-arbi/0.1'}),
                             timeout=self.timeout) as response:
                    data = json.load(response)
            except HTTPError as exc:
                if exc.code == 429 and attempt < 2:
                    time.sleep(2 ** (attempt + 1))
                    continue
                raise APIError(f'deribit: HTTP {exc.code}: '
                               f'{exc.read(500).decode(errors="replace")}') from exc
            except (URLError, TimeoutError, ValueError) as exc:
                raise APIError(f'deribit: {exc}') from exc
            if data.get('error', {}).get('code') == 10028 and attempt < 2:
                time.sleep(2 ** (attempt + 1))
                continue
            break
        if 'error' in data:
            raise APIError(f"deribit: {data['error']}")
        if 'result' not in data:
            raise APIError('deribit: missing result')
        return data['result']

    def instruments(self, currency='USDC', expired=False):
        return self._request('get_instruments', {'currency': currency, 'kind': 'option',
                                                'expired': str(expired).lower()})

    def summary(self, currency='USDC'):
        return self._request('get_book_summary_by_currency',
                             {'currency': currency, 'kind': 'option'})

    def orderbook(self, symbol):
        return self._request('get_order_book', {'instrument_name': symbol, 'depth': 20})

    def deliveries(self, index='btc_usd', count=100):
        return self._request('get_delivery_prices', {'index_name': index, 'count': count})

    def trades(self, symbol, start_ms, end_ms):
        """Inclusive time range; sequence pagination avoids same-ms trade loss.

        Historical prints are not historical executable bid/ask quotes.
        Delayed publications can change an earlier range on a subsequent fetch.
        """
        if not 0 <= start_ms < end_ms:
            raise ValueError('Require 0 <= start_ms < end_ms')
        result = {}
        cursor = None
        while True:
            params = {'instrument_name': symbol, 'count': 1000, 'sorting': 'asc'}
            if cursor is None:
                params['start_timestamp'] = start_ms
            else:
                params['start_seq'] = cursor
            page = self._request('get_last_trades_by_instrument', params, history=True)
            rows = page['trades']
            if not rows:
                if page.get('has_more'):
                    raise APIError('deribit: empty history page with has_more')
                break
            for row in rows:
                if start_ms <= row['timestamp'] <= end_ms:
                    result[row['trade_seq']] = row
            next_cursor = max(r['trade_seq'] for r in rows) + 1
            if cursor is not None and next_cursor <= cursor:
                raise APIError('deribit: history cursor did not advance')
            if not page.get('has_more') or max(r['timestamp'] for r in rows) > end_ms:
                break
            cursor = next_cursor
            time.sleep(0.2)
        return sorted(result.values(), key=lambda r: (r['timestamp'], r['trade_seq']))


def main():
    parser = argparse.ArgumentParser(description='Read-only Deribit options and history')
    parser.add_argument('action', choices=['instruments', 'summary', 'orderbook', 'trades', 'deliveries'])
    parser.add_argument('--currency', default='USDC')
    parser.add_argument('--symbol')
    parser.add_argument('--index', default='btc_usd')
    parser.add_argument('--count', type=int, default=100)
    parser.add_argument('--expired', action='store_true')
    parser.add_argument('--start-ms', type=int)
    parser.add_argument('--end-ms', type=int)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if args.action in ('orderbook', 'trades') and not args.symbol:
        parser.error('--symbol is required')
    if args.action == 'trades' and args.start_ms is None:
        parser.error('--start-ms is required')
    client = DeribitClient()
    try:
        if args.action == 'instruments':
            data = client.instruments(args.currency, args.expired)
        elif args.action == 'summary':
            data = client.summary(args.currency)
        elif args.action == 'orderbook':
            data = client.orderbook(args.symbol)
        elif args.action == 'deliveries':
            data = client.deliveries(args.index, args.count)
        else:
            data = client.trades(args.symbol, args.start_ms,
                                 args.end_ms if args.end_ms is not None else now_ms())
        output = json.dumps({'received_at_ms': now_ms(), 'action': args.action,
                             'request': {k: str(v) if isinstance(v, Path) else v
                                         for k, v in vars(args).items()},
                             'data': data}, ensure_ascii=False, indent=2) + '\n'
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(output, encoding='utf-8')
        else:
            print(output, end='')
    except (APIError, ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
