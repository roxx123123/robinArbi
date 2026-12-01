"""Asset route evidence and explicitly conditional, three-leg cost scenarios."""
from decimal import Decimal as D, InvalidOperation
from . import networks
from .engine import consume


def number(value):
    try:
        n = D(str(value))
        return n if n.is_finite() and n >= 0 else None
    except InvalidOperation:
        return None


def transfer(path, quantity):
    b, s = path['buy'], path['sell']
    fixed, rate = number(b.get('withdraw_fee')), number(b.get('fee_rate'))
    if fixed is None or rate is None or rate >= 1: return None
    minimum, maximum = number(b.get('withdraw_min')), number(b.get('withdraw_max'))
    if minimum is not None and quantity < minimum: return None
    if maximum is not None and maximum > 0 and quantity > maximum: return None
    fee = fixed + quantity * rate
    arrived = quantity - fee
    deposit_min = number(s.get('deposit_min'))
    if arrived <= 0 or (deposit_min is not None and arrived < deposit_min): return None
    return arrived, fee


def best_transfer(route, quantity):
    choices = [(p, transfer(p, quantity)) for p in route['paths']]
    choices = [(p, x) for p, x in choices if x]
    return max(choices, key=lambda x: x[1][0]) if choices else None


def enrich(c, metadata, books, config, now, fee_data=None):
    c = dict(c)
    buy, sell, coin, stable = c['buy']['venue'], c['sell']['venue'], c['asset'], c['quote']
    ttl = config['network_cache_seconds']
    c['networks'] = {side: metadata.get((v, coin)) for side, v in (('buy', buy), ('sell', sell))}
    for side in ('buy', 'sell'):
        row = c[side]
        if row.get('chain') and row.get('token_id') and not (c['networks'][side] or {}).get('networks'):
            # An indexed pool's token contract is evidence of identity, not CEX deposit support.
            address = row['token_id'].split('_', 1)[-1]
            n = networks.network(coin, row['chain'], address, deposit=None, withdraw=None,
                                 denomination='1', memo=None)
            c['networks'][side] = dict(networks=[n], checked_ms=row['received_ms'],
                                       error='protocol_transfer_unverified')
    c['identity_paths'] = networks.identity_paths(c['networks']['buy'], c['networks']['sell'], now, ttl)
    c['asset_route'] = networks.compatible(c['networks']['buy'], c['networks']['sell'], now, ttl)
    # The old all-inclusive fee scenario cannot establish a transferable asset.
    c['cost_scenario_profit'] = None
    c['costs'] = dict(buy_fee_quote=None, asset_withdraw_fee_base=None,
                      sell_fee_quote=None, funding_fee_quote=None, return_fee_quote=None)
    c['net_after_transfer'] = None
    c['cost_notes'] = []
    c['funding_route'] = c['return_route'] = dict(status='unknown', paths=[], reason='funding_venue_not_configured')
    if c['asset_route']['status'] == 'blocked':
        c['status'] = 'route_blocked'
    if c['asset_route']['status'] == 'network_verified':
        c['reasons'] = [r for r in c['reasons'] if r not in ('identity_unverified', 'transfer_route_unverified')]
        c['reasons'].append('network_snapshot_only_account_limits_unverified')
    funding = config.get('funding_venue')
    if funding:
        c['funding_route'] = (dict(status='same_venue', paths=[]) if funding == buy else
            networks.compatible(metadata.get((funding, stable)), metadata.get((buy, stable)), now, ttl))
        c['return_route'] = (dict(status='same_venue', paths=[]) if funding == sell else
            networks.compatible(metadata.get((sell, stable)), metadata.get((funding, stable)), now, ttl))
    if fee_data is None:
        c['trading_fees'] = {side: dict(buy_taker=config['fee_rates'].get(v), sell_taker=config['fee_rates'].get(v),
                             source='manual_legacy', checked_ms=now)
                             for side,v in (('buy',buy),('sell',sell))}
    else:
        c['trading_fees'] = {side: fee_data.get((c[side]['venue'],c[side]['market']),
                             dict(buy_taker=None,sell_taker=None,source='not_queried',checked_ms=None))
                             for side in ('buy','sell')}
    f1 = number(c['trading_fees']['buy']['buy_taker'])
    f2 = number(c['trading_fees']['sell']['sell_taker'])
    if c.get('base_quantity') and c['asset_route']['paths']:
        preview = best_transfer(c['asset_route'], D(c['base_quantity']))
        if preview:
            c['costs']['asset_withdraw_fee_base'] = str(preview[1][1])
            c['asset_route']['selected'] = preview[0]
    if not funding or f1 is None or f2 is None or not c['depth_checked']:
        c['cost_notes'].append('funding_venue_fees_or_depth_missing')
        return c
    budget = D(c['budget'])
    incoming = (None, (budget, D(0))) if funding == buy else best_transfer(c['funding_route'], budget)
    if not incoming:
        c['cost_notes'].append('funding_route_fee_or_amount_unverified')
        return c
    b = books[(buy, c['buy']['market'])]
    s = books[(sell, c['sell']['market'])]
    # Scenario: buy fee is taken in base, sell fee in quote, no discount token.
    acquired = consume(b['asks'], incoming[1][0], True)
    if not acquired: return c
    buy_fee_base = acquired[0] * f1
    outgoing = best_transfer(c['asset_route'], acquired[0] - buy_fee_base)
    if not outgoing:
        c['cost_notes'].append('asset_fee_or_transfer_amount_unverified')
        return c
    sold = consume(s['bids'], outgoing[1][0])
    if not sold: return c
    sell_fee = sold[1] * f2
    proceeds = sold[1] - sell_fee
    returned = (None, (proceeds, D(0))) if funding == sell else best_transfer(c['return_route'], proceeds)
    c['asset_route']['selected'] = outgoing[0]
    c['costs'].update(buy_fee_quote=str(incoming[1][0] * f1),
                      asset_withdraw_fee_base=str(outgoing[1][1]), sell_fee_quote=str(sell_fee),
                      funding_fee_quote=str(incoming[1][1]))
    if not returned:
        c['cost_notes'].append('return_route_fee_or_amount_unverified')
        return c
    c['costs']['return_fee_quote'] = str(returned[1][1])
    c['net_after_transfer'] = str(returned[1][0] - budget)
    c['funding_route']['selected'] = incoming[0]
    c['return_route']['selected'] = returned[0]
    reserve = number(config.get('transport_risk_fraction'))
    if reserve is not None:
        c['cost_scenario_profit'] = str(returned[1][0] - budget - budget * reserve)
    if D(c['cost_scenario_profit'] if c['cost_scenario_profit'] is not None else c['net_after_transfer']) <= 0:
        c['status'] = 'cost_rejected'
    c['cost_notes'].append('scenario_only_no_deposit_tax_assumed_rounding_account_limits_and_future_prices_unverified')
    return c


def alert_eligible(c, config):
    return (c['status'] == 'observation' and
            (not config['alert_depth_only'] or c.get('depth_checked')) and
            (not config.get('alert_require_network', True) or
             c.get('asset_route', {}).get('status') == 'network_verified'))
