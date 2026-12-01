"""Persistent market inventory and identity evidence; never a live price source."""
import json
from .networks import network


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS catalog_markets(
            venue TEXT, market TEXT, base TEXT, quote TEXT,
            chain TEXT NOT NULL, token_id TEXT NOT NULL, source TEXT,
            first_seen_ms INTEGER, last_seen_ms INTEGER,
            PRIMARY KEY(venue, market, chain, token_id));
        CREATE TABLE IF NOT EXISTS catalog_currencies(
            venue TEXT, coin TEXT, name TEXT, checked_ms INTEGER, error TEXT,
            PRIMARY KEY(venue, coin));
        CREATE TABLE IF NOT EXISTS catalog_networks(
            venue TEXT, coin TEXT, network TEXT, chain TEXT, contract TEXT,
            identity TEXT, denomination TEXT, deposit INTEGER, withdraw INTEGER,
            checked_ms INTEGER, source TEXT);
        CREATE INDEX IF NOT EXISTS catalog_identity
            ON catalog_networks(chain, identity);
        CREATE INDEX IF NOT EXISTS catalog_currency
            ON catalog_networks(venue, coin);
        CREATE TABLE IF NOT EXISTS catalog_network_cache(
            venue TEXT, coin TEXT NOT NULL, checked_ms INTEGER, payload TEXT,
            PRIMARY KEY(venue, coin));
        CREATE VIEW IF NOT EXISTS catalog_asset_map AS
            SELECT m.venue,m.market,m.base,m.quote,n.chain,n.contract,n.identity,
                   n.denomination,n.deposit,n.withdraw,n.checked_ms,c.error,
                   m.last_seen_ms,n.source
            FROM catalog_markets m JOIN catalog_networks n
              ON m.venue=n.venue AND m.base=n.coin
            JOIN catalog_currencies c ON n.venue=c.venue AND n.coin=c.coin
            WHERE m.token_id=''
            UNION ALL
            SELECT venue,market,base,quote,chain,token_id,token_id,
                   '1',NULL,NULL,last_seen_ms,'protocol_transfer_unverified',
                   last_seen_ms,source
            FROM catalog_markets WHERE chain<>'' AND token_id<>'';
    """)


def restore_cache(db, cache, now, ttl):
    """Only unexpired successful snapshots may suppress a new API request."""
    for venue, coin, checked, payload in db.execute(
            'SELECT venue,coin,checked_ms,payload FROM catalog_network_cache'):
        if not 0 <= now-checked < ttl*1000:
            continue
        item = json.loads(payload)
        if item.get('error') or any(m.get('error') for m in item['coins'].values()):
            continue
        key = (venue, coin or None)
        if key not in cache or cache[key]['checked_ms'] < checked:
            cache[key] = item


def save(db, rows, metadata, cache):
    """Run on the scan thread, keeping SQLite connections out of worker threads."""
    with db:
        for r in rows:
            raw_chain, token = r.get('chain') or '', r.get('token_id') or ''
            n = network(r['base'], raw_chain, token.split('_',1)[-1]) if raw_chain and token else {}
            chain = n.get('chain') or ''
            identity = n.get('identity') or token
            db.execute("""
                INSERT INTO catalog_markets VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(venue,market,chain,token_id) DO UPDATE SET
                  base=excluded.base,quote=excluded.quote,source=excluded.source,
                  last_seen_ms=excluded.last_seen_ms
            """, (r['venue'],r['market'],r['base'],r['quote'],chain,
                  identity,r.get('data_source') or r['kind'],
                  r['received_ms'],r['received_ms']))
        for (venue, coin), m in metadata.items():
            db.execute('INSERT OR REPLACE INTO catalog_currencies VALUES(?,?,?,?,?)',
                       (venue,coin,m.get('name'),m['checked_ms'],m.get('error')))
            # Replace the complete latest snapshot, including failures. Old identities
            # must not remain silently active after a contract migration or API failure.
            db.execute('DELETE FROM catalog_networks WHERE venue=? AND coin=?',(venue,coin))
            for n in m.get('networks',[]):
                db.execute('INSERT INTO catalog_networks VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                           (venue,coin,n.get('network'),n.get('chain'),n.get('contract'),
                            n.get('identity'),n.get('denomination'),n.get('deposit'),n.get('withdraw'),
                            m['checked_ms'],'venue_currency_api' if not m.get('error') else m['error']))
        for (venue, coin), item in cache.items():
            db.execute('INSERT OR REPLACE INTO catalog_network_cache VALUES(?,?,?,?)',
                       (venue,coin or '',item['checked_ms'],json.dumps(item)))
