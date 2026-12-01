import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from funding_arbi.spot import catalog, networks, sources


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        catalog.initialize(self.db)
        self.now=1000000
        self.row=sources.row('bitget','AIUSDT','AI','USDT','1','2')
        self.row['received_ms']=self.now
        self.meta=dict(name='AI',checked_ms=self.now,error=None,networks=[
            networks.network('AI','ETH','0x'+'a'*40,denomination='1',deposit=True,withdraw=False)])

    def tearDown(self):
        self.db.close()

    def test_markets_and_full_identity_survive_upserts(self):
        catalog.save(self.db,[self.row],{('bitget','AI'):self.meta},{})
        later=dict(self.row,received_ms=self.now+100)
        catalog.save(self.db,[later],{('bitget','AI'):self.meta},{})
        row=self.db.execute('SELECT first_seen_ms,last_seen_ms FROM catalog_markets').fetchone()
        self.assertEqual(row,(self.now,self.now+100))
        mapped=self.db.execute('SELECT chain,identity,deposit,withdraw FROM catalog_asset_map').fetchone()
        self.assertEqual(mapped,('ethereum','0x'+'a'*40,1,0))

    def test_contract_change_and_failed_refresh_do_not_leave_active_old_mapping(self):
        catalog.save(self.db,[self.row],{('bitget','AI'):self.meta},{})
        self.meta['networks'][0]=networks.network('AI','ETH','0x'+'b'*40)
        catalog.save(self.db,[],{('bitget','AI'):self.meta},{})
        self.assertEqual(self.db.execute('SELECT identity FROM catalog_networks').fetchall(),[('0x'+'b'*40,)])
        catalog.save(self.db,[],{('bitget','AI'):dict(checked_ms=self.now,error='metadata_request_failed',networks=[])},{})
        self.assertEqual(self.db.execute('SELECT count(*) FROM catalog_asset_map').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT error FROM catalog_currencies').fetchone()[0],'metadata_request_failed')

    def test_restart_only_restores_fresh_successful_cache(self):
        cache={('bitget',None):dict(coins={'AI':self.meta},checked_ms=self.now,error=None)}
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'catalog.sqlite3'
            db=sqlite3.connect(path);catalog.initialize(db)
            catalog.save(db,[self.row],{('bitget','AI'):self.meta},cache);db.close()
            db=sqlite3.connect(path)
            restored={}
            catalog.restore_cache(db,restored,self.now+1,300)
            self.assertEqual(restored,cache)
            restored={}
            catalog.restore_cache(db,restored,self.now+300000,300)
            self.assertEqual(restored,{})
            cache[('bitget',None)]['coins']['AI']['error']='read_only_credentials_missing'
            catalog.save(db,[],{},cache)
            catalog.restore_cache(db,restored,self.now+1,300)
            self.assertEqual(restored,{})
            db.close()

    def test_scan_catalogs_market_even_without_price_opportunity(self):
        from funding_arbi.spot_monitor import scan, load_config
        config=load_config(None)
        config.update(venues=['bitget'],depth_candidates=0)
        result=dict(rows=[self.row],errors=[],scope='test')
        with patch.object(sources,'fetch',return_value=result), \
             patch.object(sources,'now_ms',return_value=self.now), \
             patch.object(networks,'collect',return_value={('bitget','AI'):self.meta}) as collect:
            report,_=scan(config,self.db)
        self.assertEqual(report['total_candidates'],0)
        self.assertIn(('bitget','AI'),collect.call_args[0][0])
        self.assertEqual(self.db.execute('SELECT count(*) FROM catalog_asset_map').fetchone()[0],1)

    def test_dex_market_retains_identity_without_claiming_transfer_support(self):
        row=dict(self.row,venue='uniswap',market='pool',chain='eth',token_id='eth_0x'+'A'*40,kind='indexed_price')
        catalog.save(self.db,[row],{}, {})
        mapped=self.db.execute('SELECT chain,identity,deposit,withdraw,error FROM catalog_asset_map').fetchone()
        self.assertEqual(mapped,('ethereum','0x'+'a'*40,None,None,'protocol_transfer_unverified'))


if __name__=='__main__': unittest.main()
