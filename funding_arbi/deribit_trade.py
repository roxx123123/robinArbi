"""One-shot USDC put maker orders; preview by default, no automatic repricing."""
import argparse
import json
import os
import re
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .clients import APIError, now_ms
from .deribit import DeribitClient
from .env import load_local_env


class OrderOutcomeUnknown(APIError):
    """The exchange may have accepted the request. Reconcile; do not resend."""


def positive(value, name):
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(name + ' must be a positive finite number') from exc
    if not number.is_finite() or number <= 0:
        raise ValueError(name + ' must be a positive finite number')
    return number


def validate_label(label):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', label):
        raise ValueError('label must be 1-64 letters, digits, underscores or hyphens')


class DeribitTrader:
    def __init__(self, network='testnet', timeout=20):
        if network not in ('testnet', 'mainnet'):
            raise ValueError('network must be testnet or mainnet')
        self.network = network
        self.base = ('https://test.deribit.com' if network == 'testnet'
                     else 'https://www.deribit.com') + '/api/v2/'
        self.public = DeribitClient(timeout)
        self.public.LIVE = self.base + 'public/'
        self.timeout = timeout
        self.token = None

    def _rpc(self, method, params, mutation=False):
        """Never retry writes, including timeout, HTTP failures and auth expiry."""
        headers = {'Content-Type': 'application/json', 'User-Agent': 'funding-arbi/0.1'}
        if method.startswith('private/'):
            if not self.token:
                raise APIError('Authentication required')
            headers['Authorization'] = 'Bearer ' + self.token
        request_id = now_ms()
        body = {'jsonrpc': '2.0', 'id': request_id, 'method': method, 'params': params}
        req = Request(self.base + method, data=json.dumps(body).encode(), headers=headers)
        try:
            with urlopen(req, timeout=self.timeout) as response:
                result = json.load(response)
        except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
            # Do not echo bodies, credentials, bearer tokens or request headers.
            error = OrderOutcomeUnknown if mutation else APIError
            raise error('Deribit request failed; ' +
                        ('outcome unknown, query label/order before any new order'
                         if mutation else 'check connectivity and API credentials')) from exc
        if result.get('id') != request_id or result.get('jsonrpc') != '2.0':
            error = OrderOutcomeUnknown if mutation else APIError
            raise error('Invalid RPC response; reconcile any submitted order')
        if 'error' in result:
            raise APIError('Deribit rejected request, code=' + str(result['error'].get('code')))
        if 'result' not in result:
            error = OrderOutcomeUnknown if mutation else APIError
            raise error('Missing RPC result; reconcile any submitted order')
        return result['result']

    def authenticate(self):
        prefix = 'DERIBIT_' + self.network.upper()
        client_id = os.environ.get(prefix + '_CLIENT_ID')
        secret = os.environ.get(prefix + '_CLIENT_SECRET')
        if not client_id or not secret:
            raise ValueError(f'Set {prefix}_CLIENT_ID and {prefix}_CLIENT_SECRET')
        response = self._rpc('public/auth', {'grant_type': 'client_credentials',
                             'client_id': client_id, 'client_secret': secret})
        token = response.get('access_token')
        if not isinstance(token, str) or not token:
            raise APIError('Missing access token')
        self.token = token

    def preview(self, symbol, amount, label):
        validate_label(label)
        quantity = positive(amount, 'amount')
        inst = self.public._request('get_instrument', {'instrument_name': symbol})
        if (inst.get('instrument_name') != symbol or inst.get('kind') != 'option'
                or inst.get('option_type') != 'put' or inst.get('instrument_type') != 'linear'
                or inst.get('settlement_currency') != 'USDC' or inst.get('quote_currency') != 'USDC'
                or not inst.get('is_active') or inst['expiration_timestamp'] <= now_ms()):
            raise ValueError('Require an active, unexpired USDC linear put')
        step = positive(inst['min_trade_amount'], 'min_trade_amount')
        if quantity < step or quantity % step:
            raise ValueError(f'amount must be a multiple of {step} base coins')
        book = self.public.orderbook(symbol)
        age = now_ms() - book['timestamp']
        if book.get('instrument_name') != symbol or book.get('state') != 'open':
            raise ValueError('Instrument book is not open')
        if age < -2000 or age > 10000:
            raise ValueError('Book timestamp is stale or local clock is out of sync')
        if not book.get('asks'):
            raise ValueError('No ask1; refusing to substitute bid or mark')
        ask = positive(book['asks'][0][0], 'ask1')
        positive(book['asks'][0][1], 'ask1 size')
        if book.get('bids') and ask <= Decimal(str(book['bids'][0][0])):
            raise ValueError('Crossed order book')
        tick = positive(inst['tick_size'], 'tick_size')
        for tier in sorted(inst.get('tick_size_steps', []), key=lambda x: x['above_price']):
            if ask > Decimal(str(tier['above_price'])):
                tick = positive(tier['tick_size'], 'tick_size')
        if ask % tick:
            raise ValueError('ask1 does not match current price tick')
        params = {'instrument_name': symbol, 'amount': float(quantity),
                  'type': 'limit', 'price': float(ask), 'time_in_force': 'good_til_cancelled',
                  'post_only': True, 'reject_post_only': True, 'reduce_only': False, 'label': label}
        return {'network': self.network, 'mode': 'preview', 'book_timestamp': book['timestamp'],
                'amount_unit': inst['base_currency'], 'quote_currency': 'USDC',
                'contract_size': inst['contract_size'], 'min_trade_amount': str(step),
                'ask1': str(ask), 'ask1_existing_amount': book['asks'][0][1],
                'gross_premium_if_fully_filled': str(ask * quantity),
                'strike_liability': str(Decimal(str(inst['strike'])) * quantity),
                'params': params}

    def sell_ask(self, symbol, amount, label, journal_dir=Path('data/orders/deribit')):
        validate_label(label)
        journal_dir = Path(journal_dir) / self.network
        journal_dir.mkdir(parents=True, exist_ok=True)
        path = journal_dir / (label + '.json')
        if path.exists():
            raise ValueError('Label already recorded; query state instead of resubmitting')
        self.authenticate()
        existing = self.state(label)
        if existing:
            raise ValueError('Label already exists on exchange; refusing duplicate order')
        plan = self.preview(symbol, amount, label)
        plan['mode'] = 'submission_intent'
        # Exclusive creation prevents concurrent local processes using the same label.
        with path.open('x', encoding='utf-8') as file:
            json.dump(plan, file, indent=2)
            file.flush()
            os.fsync(file.fileno())
        try:
            if now_ms() - plan['book_timestamp'] > 10000:
                raise APIError('Quote expired before submission; no order sent')
            result = self._rpc('private/sell', plan['params'], mutation=True)
            if not isinstance(result, dict) or not result.get('order', {}).get('order_id'):
                raise OrderOutcomeUnknown('No order ID returned; query label before any new order')
            plan.update(mode='submitted', result=result)
        except OrderOutcomeUnknown:
            plan['mode'] = 'unknown'
            self._save(path, plan)
            raise
        except APIError:
            plan['mode'] = 'rejected_or_not_sent'
            self._save(path, plan)
            raise
        self._save(path, plan)
        return plan

    @staticmethod
    def _save(path, plan):
        temp = path.with_suffix('.tmp')
        temp.write_text(json.dumps(plan, indent=2), encoding='utf-8')
        temp.replace(path)

    def state(self, label):
        validate_label(label)
        return self._rpc('private/get_order_state_by_label', {'currency': 'USDC', 'label': label})

    def cancel(self, order_id):
        if not order_id:
            raise ValueError('order_id required')
        return self._rpc('private/cancel', {'order_id': order_id}, mutation=True)


def main():
    parser = argparse.ArgumentParser(description='Deribit USDC sell-put at ask1, post-only')
    parser.add_argument('action', choices=['sell', 'state', 'cancel'])
    parser.add_argument('--network', choices=['testnet', 'mainnet'], default='testnet')
    parser.add_argument('--symbol')
    parser.add_argument('--amount', help='Underlying coin amount, e.g. 7 means 7 ETH')
    parser.add_argument('--label', help='Unique intent label; reuse only for state lookup')
    parser.add_argument('--order-id')
    parser.add_argument('--submit', action='store_true', help='Send sell or cancel; otherwise preview')
    args = parser.parse_args()
    if args.action == 'sell' and not all((args.symbol, args.amount, args.label)):
        parser.error('sell requires --symbol, --amount and --label')
    if args.action == 'state' and not args.label:
        parser.error('state requires --label')
    if args.action == 'cancel' and not args.order_id:
        parser.error('cancel requires --order-id')
    try:
        load_local_env()
        trader = DeribitTrader(args.network)
        if args.action == 'sell':
            result = (trader.sell_ask(args.symbol, args.amount, args.label) if args.submit
                      else trader.preview(args.symbol, args.amount, args.label))
        elif args.action == 'state':
            trader.authenticate()
            result = trader.state(args.label)
        elif args.submit:
            trader.authenticate()
            result = trader.cancel(args.order_id)
        else:
            result = {'network': args.network, 'mode': 'preview',
                      'action': 'cancel', 'order_id': args.order_id}
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (APIError, ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
