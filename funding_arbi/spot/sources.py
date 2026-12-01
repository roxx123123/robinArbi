"""Public spot data adapters; indexed AMM prices are explicitly indicative."""
import json
import os
import threading
import time
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

VENUES = ('binance', 'okx', 'bybit', 'bitget', 'gate', 'kucoin', 'mexc',
          'kraken', 'hyperliquid', 'aster', 'lighter', 'uniswap',
          'pancakeswap', 'raydium', 'orca', 'curve', 'jupiter')
DEXES = {
    'uniswap': [('eth', 'uniswap_v3'), ('arbitrum', 'uniswap_v3_arbitrum'), ('base', 'uniswap-v3-base')],
    'pancakeswap': [('bsc', 'pancakeswap-v3-bsc')],
    'raydium': [('solana', 'raydium'), ('solana', 'raydium-clmm')],
    'orca': [('solana', 'orca')], 'curve': [('eth', 'curve')],
}
URLS = {
    'binance': 'https://api.binance.com/api/v3/ticker/bookTicker',
    'okx': 'https://www.okx.com/api/v5/market/tickers?instType=SPOT',
    'bybit': 'https://api.bybit.com/v5/market/tickers?category=spot',
    'bitget': 'https://api.bitget.com/api/v2/spot/market/tickers',
    'gate': 'https://api.gateio.ws/api/v4/spot/tickers',
    'kucoin': 'https://api.kucoin.com/api/v1/market/allTickers',
    'mexc': 'https://api.mexc.com/api/v3/ticker/bookTicker',
    'kraken': 'https://api.kraken.com/0/public/Ticker',
    'aster': 'https://sapi.asterdex.com/api/v3/ticker/bookTicker',
}
_gecko_lock = threading.Lock()
_gecko_next = 0.0
_gecko_backoff = 60
_dex_fallback_cache = {}


def now_ms():
    return time.time_ns() // 1_000_000


def request(url, body=None, headers=None):
    """Only callers below choose public data endpoints; redact URL on errors."""
    req = Request(url, data=json.dumps(body).encode() if body is not None else None,
                  headers={'User-Agent': 'funding-arbi/spot-monitor',
                           'Content-Type': 'application/json', **(headers or {})})
    try:
        with urlopen(req, timeout=12) as response:
            data = json.load(response)
    except HTTPError as exc:
        raise RuntimeError('HTTP {} (rate limits/access may restrict coverage)'.format(exc.code)) from None
    if isinstance(data, dict):
        if 'retCode' in data and data['retCode'] != 0:
            raise RuntimeError('API retCode {}'.format(data['retCode']))
        if 'code' in data and str(data['code']) not in ('0', '00000', '200', '200000'):
            raise RuntimeError('API code {}'.format(data['code']))
        if data.get('error'):
            raise RuntimeError('API returned error')
    return data


def positive(value):
    try:
        d = Decimal(str(value))
        return str(d) if d.is_finite() and d > 0 else None
    except (InvalidOperation, ValueError):
        return None


def split_symbol(symbol):
    for quote in ('USDT', 'USDC'):
        if symbol.endswith(quote):
            return symbol[:-len(quote)].rstrip('-_/'), quote
    return None, None


def row(venue, market, base, quote, bid, ask, bid_size=None, ask_size=None,
        source_ms=None, kind='book_top', **extra):
    bid, ask = positive(bid), positive(ask)
    if not base or quote not in ('USDT', 'USDC') or not bid or not ask:
        return None
    if kind == 'book_top' and Decimal(bid) > Decimal(ask):
        return None
    return dict(venue=venue, market=market, base=base, quote=quote, bid=bid, ask=ask,
                bid_size=positive(bid_size), ask_size=positive(ask_size),
                source_ms=int(source_ms) if source_ms else None, received_ms=now_ms(),
                kind=kind, **extra)


def cex_rows(venue, data, metadata=None):
    stamp = None
    if venue == 'okx':
        records = data['data']
    elif venue == 'bybit':
        records, stamp = data['result']['list'], data.get('time')
    elif venue == 'bitget':
        records = data['data']
    elif venue == 'kucoin':
        records, stamp = data['data']['ticker'], data['data']['time']
    elif venue == 'kraken':
        records = [dict(x, symbol=k) for k, x in data['result'].items()]
    else:
        records = data
    result = []
    for x in records:
        market = x.get('symbol', x.get('instId', x.get('currency_pair')))
        if not market or market.startswith('TEST'):
            continue
        if venue == 'kraken':
            meta = (metadata or {}).get(market, {})
            if meta.get('status') != 'online':
                continue
            name = meta.get('wsname', '')
            base, quote = name.split('/') if '/' in name else (None, None)
            # Official Kraken symbol alias, not a general fuzzy token mapping.
            base = 'BTC' if base == 'XBT' else base
            values = (x['b'][0], x['a'][0], x['b'][2], x['a'][2], None)
        else:
            base, quote = split_symbol(market)
            fields = {
                'okx': ('bidPx', 'askPx', 'bidSz', 'askSz', 'ts'),
                'bybit': ('bid1Price', 'ask1Price', 'bid1Size', 'ask1Size', 'time'),
                'bitget': ('bidPr', 'askPr', 'bidSz', 'askSz', 'ts'),
                'gate': ('highest_bid', 'lowest_ask', '_missing', '_missing', '_missing'),
                'kucoin': ('buy', 'sell', 'bestBidSize', 'bestAskSize', '_missing'),
            }.get(venue, ('bidPrice', 'askPrice', 'bidQty', 'askQty', 'time'))
            values = tuple(x.get(f) for f in fields)
        r = row(venue, market, base, quote, *values[:4], source_ms=values[4] or stamp)
        if r:
            result.append(r)
    return result


def gecko_request(url):
    global _gecko_next, _gecko_backoff
    with _gecko_lock:
        delay = max(0, _gecko_next - time.monotonic())
        if delay > 3:
            raise RuntimeError('GeckoTerminal cooling down after rate limit')
        time.sleep(delay)
        _gecko_next = time.monotonic() + 2.5
        try:
            data = request(url)
            _gecko_backoff = 60
            return data
        except RuntimeError as exc:
            if '429' in str(exc):
                _gecko_next = time.monotonic() + _gecko_backoff
                _gecko_backoff = min(600, _gecko_backoff * 2)
            raise


def dex_rows(venue, chain, data):
    tokens = {x['id']: x['attributes'] for x in data.get('included', []) if x['type'] == 'token'}
    rows = []
    for x in data.get('data', []):
        a, rel = x['attributes'], x['relationships']
        base_id, quote_id = (rel[k]['data']['id'] for k in ('base_token', 'quote_token'))
        b, q = tokens.get(base_id, {}), tokens.get(quote_id, {})
        price = a.get('base_token_price_quote_token')
        base, quote = b.get('symbol'), q.get('symbol')
        if base in ('USDT', 'USDC') and quote not in ('USDT', 'USDC') and positive(price):
            base, quote, base_id, quote_id = quote, base, quote_id, base_id
            price = str(1 / Decimal(price))
        r = row(venue, chain + ':' + a['address'], base, quote, price, price,
                kind='indexed_price', chain=chain, token_id=base_id, quote_token_id=quote_id,
                liquidity_usd=a.get('reserve_in_usd'), pool=a['address'])
        if r:
            rows.append(r)
    return rows


def fallback_dex_rows(venue, data, received):
    rows = []
    allowed = {chain for chain, dex in DEXES[venue]}
    for pair in data.get('pairs') or []:
        chain = {'ethereum':'eth'}.get(pair.get('chainId'), pair.get('chainId'))
        if pair.get('dexId') != venue or chain not in allowed:
            continue
        b, q = pair['baseToken'], pair['quoteToken']
        base, quote = b['symbol'], q['symbol']
        address, quote_address = b['address'], q['address']
        price = positive(pair.get('priceNative'))
        if not price: continue
        if base in ('USDT','USDC') and quote not in ('USDT','USDC'):
            base, quote, address, quote_address = quote, base, quote_address, address
            price = str(1 / Decimal(price))
        r = row(venue, chain+':'+pair['pairAddress'], base, quote, price, price,
                kind='indexed_price', chain=chain, token_id=chain+'_'+address,
                quote_token_id=chain+'_'+quote_address, pool=pair['pairAddress'],
                liquidity_usd=(pair.get('liquidity') or {}).get('usd'), data_source='dexscreener_search_sample')
        if r:
            r['received_ms'] = received
            rows.append(r)
    return rows


def dex_fallback(venue):
    cached = _dex_fallback_cache.get(venue)
    if cached and 0 <= now_ms()-cached[0] < 60000:
        return fallback_dex_rows(venue,cached[1],cached[0])
    query = venue + (' USDT' if venue == 'pancakeswap' else ' USDC')
    data = request('https://api.dexscreener.com/latest/dex/search?' + urlencode(dict(q=query)))
    received = now_ms()
    _dex_fallback_cache[venue] = (received,data)
    return fallback_dex_rows(venue,data,received)


def fetch(venue, config):
    started = now_ms()
    errors, rows, raw = [], [], []
    scope = 'all public USDT/USDC ticker markets; top of book only'
    if venue in URLS:
        d = request(URLS[venue])
        meta = request('https://api.kraken.com/0/public/AssetPairs')['result'] if venue == 'kraken' else None
        rows, raw = cex_rows(venue, d, meta), [d, meta] if meta else [d]
    elif venue in DEXES:
        scope = 'indexed pools; configured chains/versions; {} page(s) each; not swap quotes'.format(config['dex_pages'])
        for chain, dex in DEXES[venue]:
            for page in range(1, config['dex_pages'] + 1):
                try:
                    d = gecko_request('https://api.geckoterminal.com/api/v2/networks/{}/dexes/{}/pools?include=base_token,quote_token&page={}'.format(chain, dex, page))
                    raw.append(d)
                    rows.extend(dex_rows(venue, chain, d))
                except Exception as exc:
                    errors.append('{}:{}: {}'.format(chain, dex, type(exc).__name__ + ': ' + str(exc)))
                    break
        if errors:
            try:
                known = {r['market'] for r in rows}
                extra = [r for r in dex_fallback(venue) if r['market'] not in known]
                rows.extend(extra)
                scope += '; fallback DexScreener search sample (not full market)'
            except Exception:
                errors.append('DexScreener fallback unavailable')
    elif venue == 'hyperliquid':
        meta, ctx = request('https://api.hyperliquid.xyz/info', {'type': 'spotMetaAndAssetCtxs'})
        raw.append([meta, ctx])
        tokens = {t['index']: t for t in meta['tokens']}
        for m, c in zip(meta['universe'], ctx):
            b, q = (tokens[i] for i in m['tokens'])
            r = row(venue, m['name'], b['name'], q['name'], c.get('midPx'), c.get('midPx'),
                    kind='indicative_mid', token_id=b.get('tokenId'), quote_token_id=q.get('tokenId'))
            if r:
                rows.append(r)
        scope = 'all spot metadata midpoints; no perp data; not executable prices'
    elif venue == 'lighter':
        d = request('https://mainnet.zklighter.elliot.ai/api/v1/orderBookDetails')
        raw.append(d)
        for m in d.get('spot_order_book_details', []):
            if m.get('status') != 'active':
                continue
            b, q = split_symbol(m['symbol'])
            r = row(venue, str(m['market_id']), b, q, m.get('last_trade_price'), m.get('last_trade_price'), kind='last_trade')
            if r:
                rows.append(r)
        scope = 'active spot markets only; last trade indicative, not executable prices'
    elif venue == 'jupiter':
        scope = 'configured mint watchlist; two directional amount quotes; shared underlying DEX liquidity'
        headers = {'x-api-key': os.environ['JUPITER_API_KEY']} if os.environ.get('JUPITER_API_KEY') else {}
        for token in config['jupiter_tokens']:
            try:
                mint, stable = token['mint'], 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v'
                amount = int(Decimal(str(config['budget'])) * 10**6)
                def quote(a, b, qty):
                    return request('https://api.jup.ag/swap/v1/quote?' + urlencode(dict(inputMint=a, outputMint=b, amount=qty, slippageBps=50)), headers=headers)
                buy = quote(stable, mint, amount)
                sell = quote(mint, stable, int(buy['outAmount']))
                units = Decimal(buy['outAmount']) / 10**token['decimals']
                ask = Decimal(buy['inAmount']) / 10**6 / units
                bid = Decimal(sell['outAmount']) / 10**6 / units
                rows.append(row(venue, mint + '/USDC', token['symbol'], 'USDC', bid, ask,
                                units, units, kind='amount_quote', chain='solana', token_id='solana_' + mint,
                                quote_token_id='solana_' + stable, pools=[p['swapInfo']['ammKey'] for p in buy['routePlan']],
                                quote_units=str(units)))
                raw.extend([buy, sell])
            except Exception as exc:
                errors.append('{}: {}'.format(token['symbol'], type(exc).__name__ + ': ' + str(exc)))
    return dict(venue=venue, rows=[r for r in rows if r], raw=raw, errors=errors,
                started_ms=started, finished_ms=now_ms(), scope=scope)


def orderbook(venue, market):
    """Return actual base-unit levels for a read-only candidate refresh."""
    if venue in ('binance', 'mexc', 'aster'):
        host = {'binance': 'https://api.binance.com', 'mexc': 'https://api.mexc.com',
                'aster': 'https://sapi.asterdex.com'}[venue]
        d = request(host + '/api/v3/depth?' + urlencode(dict(symbol=market, limit=20)))
        bids, asks, stamp = d['bids'], d['asks'], d.get('timestamp', d.get('time'))
    elif venue == 'okx':
        d = request('https://www.okx.com/api/v5/market/books?' + urlencode(dict(instId=market, sz=20)))['data'][0]
        bids, asks, stamp = d['bids'], d['asks'], d['ts']
    elif venue == 'bybit':
        d = request('https://api.bybit.com/v5/market/orderbook?' + urlencode(dict(category='spot', symbol=market, limit=50)))['result']
        bids, asks, stamp = d['b'], d['a'], d['ts']
    elif venue == 'bitget':
        d = request('https://api.bitget.com/api/v2/spot/market/orderbook?' + urlencode(dict(symbol=market, type='step0', limit=20)))['data']
        bids, asks, stamp = d['bids'], d['asks'], d['ts']
    elif venue == 'gate':
        d = request('https://api.gateio.ws/api/v4/spot/order_book?' + urlencode(dict(currency_pair=market, limit=20)))
        bids, asks, stamp = d['bids'], d['asks'], d.get('current')
    elif venue == 'kucoin':
        d = request('https://api.kucoin.com/api/v1/market/orderbook/level2_20?' + urlencode(dict(symbol=market)))['data']
        bids, asks, stamp = d['bids'], d['asks'], d['time']
    elif venue == 'kraken':
        d = next(iter(request('https://api.kraken.com/0/public/Depth?' + urlencode(dict(pair=market, count=20)))['result'].values()))
        bids, asks, stamp = d['bids'], d['asks'], None
        if errors:
            try:
                known = {r['market'] for r in rows}
                extra = [r for r in dex_fallback(venue) if r['market'] not in known]
                rows.extend(extra)
                scope += '; fallback DexScreener search sample (not full market)'
            except Exception:
                errors.append('DexScreener fallback unavailable')
    elif venue == 'hyperliquid':
        d = request('https://api.hyperliquid.xyz/info', {'type': 'l2Book', 'coin': market})
        bids, asks = ([[p['px'], p['sz']] for p in side] for side in d['levels'])
        stamp = d['time']
    elif venue == 'lighter':
        d = request('https://mainnet.zklighter.elliot.ai/api/v1/orderBookOrders?' + urlencode(dict(market_id=market, limit=50)))
        bids, asks = ([[p['price'], p['remaining_base_amount']] for p in d[side]] for side in ('bids', 'asks'))
        stamp = None
    else:
        raise ValueError('No orderbook for ' + venue)
    def levels(data, reverse):
        values = [[str(p[0]), str(p[1])] for p in data if positive(p[0]) and positive(p[1])]
        return sorted(values, key=lambda p: Decimal(p[0]), reverse=reverse)
    return dict(bids=levels(bids, True), asks=levels(asks, False),
                source_ms=int(stamp) if stamp else None, received_ms=now_ms(), raw=d)
