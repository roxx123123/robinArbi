"""Public mainnet APIs only; rates and prices remain decimal strings."""
import json
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class APIError(RuntimeError):
    pass


def now_ms():
    return time.time_ns() // 1_000_000


class Client:
    URLS = {
        "binance": "https://fapi.binance.com",
        "okx": "https://www.okx.com",
        "hyperliquid": "https://api.hyperliquid.xyz",
    }

    def __init__(self, exchange, timeout=15):
        if exchange not in self.URLS:
            raise ValueError("Unknown exchange: " + exchange)
        self.exchange = exchange
        self.timeout = timeout

    def _request(self, path="/info", params=None, body=None):
        url = self.URLS[self.exchange] + path
        if params:
            url += "?" + urlencode(params)
        request = Request(url, data=json.dumps(body).encode() if body else None,
                          headers={"Content-Type": "application/json",
                                   "User-Agent": "funding-arbi/0.1"})
        try:
            with urlopen(request, timeout=self.timeout) as response:
                result = json.load(response)
        except HTTPError as exc:
            raise APIError(f"{self.exchange}: HTTP {exc.code}: "
                           f"{exc.read(500).decode(errors='replace')}") from exc
        except (URLError, TimeoutError, ValueError) as exc:
            raise APIError(f"{self.exchange}: {exc}") from exc
        if isinstance(result, dict) and "code" in result:
            if str(result["code"]) != "0":
                raise APIError(f"{self.exchange}: {result}")
            return result["data"]
        if isinstance(result, dict) and "error" in result:
            raise APIError(f"{self.exchange}: {result['error']}")
        return result

    def instruments(self, dex=""):
        """Native metadata including precision, contract size and status."""
        if self.exchange == "binance":
            return [x for x in self._request('/fapi/v1/exchangeInfo')['symbols']
                    if x['contractType'] in ('PERPETUAL', 'TRADIFI_PERPETUAL') and x['quoteAsset'] == 'USDT'
                    and x['status'] == 'TRADING']
        if self.exchange == "okx":
            return [x for x in self._request('/api/v5/public/instruments', {'instType': 'SWAP'})
                    if x['settleCcy'] == 'USDT' and x['ctType'] == 'linear'
                    and x['state'] == 'live']
        return [x for x in self._request(body={'type': 'meta', 'dex': dex})['universe']
                if not x.get('isDelisted', False)]

    def orderbook(self, symbol):
        """Native top-20 book. OKX sizes are contracts, not base units."""
        if self.exchange == "binance":
            return self._request('/fapi/v1/depth', {'symbol': symbol, 'limit': 20})
        if self.exchange == "okx":
            return self._request('/api/v5/market/books', {'instId': symbol, 'sz': 20})[0]
        return self._request(body={'type': 'l2Book', 'coin': symbol})

    def snapshot(self, symbol):
        """Funding estimate + mark/index prices; no claim of atomic observation."""
        started = now_ms()
        if self.exchange == 'binance':
            raw = self._request('/fapi/v1/premiumIndex', {'symbol': symbol})
            infos = self._request('/fapi/v1/fundingInfo')
            info = next((x for x in infos if x['symbol'] == symbol), None)
            hours = int(info['fundingIntervalHours']) if info else 8
            fields = dict(funding_rate=raw['lastFundingRate'],
                          funding_time_ms=int(raw['nextFundingTime']),
                          interval_ms=hours * 3600000,
                          interval_source='fundingInfo' if info else 'documented_default',
                          funding_time_source='exchange',
                          source_time_ms=int(raw['time']),
                          mark_price=raw['markPrice'], index_price=raw['indexPrice'],
                          settlement_currency='USDT')
            raw = {'premiumIndex': raw, 'fundingInfo': info}
        elif self.exchange == 'okx':
            raw = self._request('/api/v5/public/funding-rate', {'instId': symbol})[0]
            mark = self._request('/api/v5/public/mark-price',
                                 {'instType': 'SWAP', 'instId': symbol})[0]
            fields = dict(funding_rate=raw['fundingRate'],
                          funding_time_ms=int(raw['fundingTime']),
                          interval_ms=int(raw['nextFundingTime']) - int(raw['fundingTime']),
                          interval_source='nextFundingTime-minus-fundingTime',
                          funding_time_source='exchange', source_time_ms=int(raw['ts']),
                          mark_price=mark['markPx'], index_price=None,
                          settlement_currency='USDT')
            raw = {'funding': raw, 'mark': mark}
        else:
            meta, contexts = self._request(body={'type': 'metaAndAssetCtxs',
                                                       'dex': symbol.split(':')[0] if ':' in symbol else ''})
            matches = [(m, c) for m, c in zip(meta['universe'], contexts)
                       if m['name'] == symbol and not m.get('isDelisted', False)]
            if not matches:
                raise ValueError('Unknown active Hyperliquid symbol: ' + symbol)
            metadata, raw = matches[0]
            fields = dict(funding_rate=raw['funding'],
                          funding_time_ms=(now_ms() // 3600000 + 1) * 3600000,
                          interval_ms=3600000, interval_source='protocol_hourly',
                          funding_time_source='inferred_from_local_clock', source_time_ms=None,
                          mark_price=raw['markPx'], index_price=raw['oraclePx'],
                          settlement_currency='USDC')
            raw = {'metadata': metadata, 'context': raw}
        return dict(exchange=self.exchange, symbol=symbol, rate_kind='estimate',
                    request_started_ms=started, received_at_ms=now_ms(), raw=raw, **fields)

    def funding_history(self, symbol, start_ms, end_ms):
        """Paginated settled events in inclusive UTC millisecond range.

        An empty result is not a guarantee of historical coverage: exchanges
        impose retention limits. Original settlement timestamps are preserved.
        """
        if start_ms < 0 or end_ms <= start_ms:
            raise ValueError('Require 0 <= start_ms < end_ms')
        events = {}
        cursor = end_ms + 1 if self.exchange == 'okx' else start_ms
        while True:
            if self.exchange == 'binance':
                rows = self._request('/fapi/v1/fundingRate', {
                    'symbol': symbol, 'startTime': cursor, 'endTime': end_ms, 'limit': 1000})
            elif self.exchange == 'okx':
                rows = self._request('/api/v5/public/funding-rate-history', {
                    'instId': symbol, 'after': cursor, 'limit': 400})
            else:
                rows = self._request(body={'type': 'fundingHistory', 'coin': symbol,
                                           'startTime': cursor, 'endTime': end_ms})
            if not rows:
                break
            timestamps = []
            for row in rows:
                stamp = int(row['time'] if self.exchange == 'hyperliquid' else row['fundingTime'])
                timestamps.append(stamp)
                # OKX fundingRate may be the forecast; use the settled value.
                rate = row.get('realizedRate') if self.exchange == 'okx' else row['fundingRate']
                if rate in (None, ''):
                    raise APIError(f'{self.exchange}: missing settled funding rate')
                if start_ms <= stamp <= end_ms:
                    events[stamp] = dict(exchange=self.exchange, symbol=symbol,
                                         funding_time_ms=stamp, funding_rate=rate,
                                         rate_kind='settled', raw=row)
            if self.exchange == 'okx':
                next_cursor = min(timestamps)
                if next_cursor <= start_ms:
                    break
                if next_cursor >= cursor:
                    raise APIError('OKX history cursor did not advance')
            else:
                next_cursor = max(timestamps) + 1
                if next_cursor > end_ms:
                    break
                if next_cursor <= cursor:
                    raise APIError('History cursor did not advance')
            cursor = next_cursor
            time.sleep(0.25)
        return [events[t] for t in sorted(events)]
