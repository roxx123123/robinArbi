import argparse
import json
import sys
from pathlib import Path

from .clients import APIError, Client, now_ms


def main():
    parser = argparse.ArgumentParser(description='Read-only perpetual market data (public mainnet)')
    parser.add_argument('action', choices=['instruments', 'snapshot', 'orderbook', 'history'])
    parser.add_argument('--exchange', choices=list(Client.URLS), required=True)
    parser.add_argument('--symbol', help='Native symbol: BTCUSDT / BTC-USDT-SWAP / BTC')
    parser.add_argument('--start-ms', type=int)
    parser.add_argument('--end-ms', type=int)
    parser.add_argument('--output', type=Path, help='Save JSON instead of printing')
    args = parser.parse_args()
    if args.action != 'instruments' and not args.symbol:
        parser.error('--symbol is required')
    if args.action == 'history' and args.start_ms is None:
        parser.error('history requires --start-ms (UTC epoch milliseconds)')
    client = Client(args.exchange)
    try:
        if args.action == 'instruments':
            result = client.instruments()
        elif args.action == 'history':
            end = args.end_ms if args.end_ms is not None else now_ms()
            result = {'exchange': args.exchange, 'symbol': args.symbol,
                      'requested_start_ms': args.start_ms, 'requested_end_ms': end,
                      'events': client.funding_history(args.symbol, args.start_ms, end),
                      'received_at_ms': now_ms(),
                      'coverage': 'exchange_available_data_only'}
        else:
            result = getattr(client, args.action)(args.symbol)
        output = json.dumps(result, ensure_ascii=False, indent=2) + '\n'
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
