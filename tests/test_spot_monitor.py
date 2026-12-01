import json
import io
import tempfile
import subprocess
import sys
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch, Mock

from funding_arbi.spot import sources
from funding_arbi.spot.engine import connect, consume, discover, evaluate, update_alerts
from funding_arbi.spot_monitor import load_config, scan, deliver_telegram, lock_database


class SpotTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config(None)
        self.cfg.update(budget='100', min_spread='0.005', max_age_seconds=90, alert_require_network=False)
        self.now = 1000000

    def row(self, venue, bid='100', ask='101', quote='USDT', **kwargs):
        r = sources.row(venue, 'ETH'+quote, 'ETH', quote, bid, ask, '20', '20', source_ms=self.now)
        r['received_ms'] = self.now
        r.update(kwargs)
        return r

    def candidate(self):
        return discover([self.row('binance', '99', '100'), self.row('okx', '102', '103')], self.cfg, self.now)[0][0]

    def books(self, bid='102', ask='100', size='20'):
        return {(v, 'ETHUSDT'): dict(bids=[[bid,size]], asks=[[ask,size]], received_ms=self.now, source_ms=self.now)
                for v in ('binance','okx')}

    def test_mexc_removed_from_enabled_venues(self):
        self.assertEqual(len(self.cfg['venues']), 16)
        self.assertEqual(set(self.cfg['venues']), set(sources.VENUES)-{'mexc'})
        self.assertNotIn('coinbase', sources.VENUES)

    def test_no_mixing_stables_scaled_names_or_wrapped(self):
        rows = [self.row('binance', '99', '100'), self.row('okx', '102', '103', quote='USDC'),
                self.row('mexc', '105', '106', base='WETH'), self.row('gate', '106', '107', base='1000ETH')]
        self.assertEqual(discover(rows, self.cfg, self.now)[0], [])

    def test_price_direction_and_identity_not_claimed(self):
        c = self.candidate()
        self.assertEqual(c['buy']['venue'], 'binance')
        self.assertEqual(D(c['spread']), D('.02'))
        self.assertFalse(c['executable'])
        self.assertIsNone(c['net_profit'])
        self.assertIn('identity_unverified', c['reasons'])

    def test_stale_source_and_future_source_excluded(self):
        a, b = self.row('binance', '99','100'), self.row('okx','102','103')
        for stamp in (0, self.now+6000):
            a['source_ms'] = stamp or 1
            self.assertEqual(discover([a,b],self.cfg,self.now)[0], [])

    def test_cross_source_skew_excluded(self):
        a,b=self.row('binance','99','100'),self.row('okx','102','103')
        b['source_ms']-=46000
        self.assertEqual(discover([a,b],self.cfg,self.now)[0], [])

    def test_depth_walk_and_missing_depth(self):
        self.assertEqual(consume([['100','1'],['110','2']], '210', True), (D(2),D(210)))
        self.assertIsNone(consume([['100','1']], '101', True))
        c=evaluate(self.candidate(), {}, self.cfg, self.now)
        self.assertIsNone(c['gross_profit'])
        c=evaluate(self.candidate(),self.books(size='.1'),self.cfg,self.now)
        self.assertEqual(c['status'],'rejected')

    def test_refresh_removes_disappeared_spread(self):
        c=evaluate(self.candidate(),self.books(bid='99'),self.cfg,self.now)
        self.assertEqual(c['status'],'rejected')

    def test_costs_unknown_not_zero_and_scenario_not_profit(self):
        c=evaluate(self.candidate(),self.books(),self.cfg,self.now)
        self.assertEqual(D(c['gross_profit']),D(2))
        self.assertIsNone(c['cost_scenario_profit'])
        self.cfg.update(fee_rates={'binance':'.001','okx':'.001'},
                        route_costs={'binance>okx':{'total_quote_cost':'.5','price_risk_fraction':'.002'}})
        c=evaluate(self.candidate(),self.books(),self.cfg,self.now)
        self.assertEqual(D(c['cost_scenario_profit']),D('1.098'))
        self.assertIsNone(c['net_profit'])

    def test_oversized_spread_is_anomaly_not_alarm(self):
        self.cfg['alert_depth_only']=False
        c=discover([self.row('a','99','100'),self.row('b','200','201')],self.cfg,self.now)[0][0]
        db=connect(':memory:')
        self.assertEqual(update_alerts(db,[c],self.cfg,self.now),[])
        db.close()

    def test_confirmation_cooldown_restart_and_gap(self):
        c=evaluate(self.candidate(),self.books(),self.cfg,self.now)
        with tempfile.TemporaryDirectory() as tmp:
            path=str(Path(tmp)/'m.sqlite')
            db=connect(path)
            self.assertEqual(update_alerts(db,[c],self.cfg,self.now),[])
            self.assertEqual(len(update_alerts(db,[c],self.cfg,self.now+60000)),1)
            db.commit();db.close();db=connect(path)
            self.assertEqual(update_alerts(db,[c],self.cfg,self.now+120000),[])
            update_alerts(db,[],self.cfg,self.now+180000)
            self.assertEqual(update_alerts(db,[c],self.cfg,self.now+190000),[])
            db.close()

    def test_index_price_not_depth_or_net(self):
        c=self.candidate();c['buy']['kind']='indexed_price'
        c=evaluate(c,{},self.cfg,self.now)
        self.assertFalse(c['depth_checked'])
        db=connect(':memory:')
        self.cfg['confirm_rounds']=1
        self.assertEqual(update_alerts(db,[c],self.cfg,self.now),[])
        db.close()

    def test_gecko_uses_token_ratio_not_usd_and_keeps_contract(self):
        d={'included':[{'id':'chain_x','type':'token','attributes':{'symbol':'X'}},
                       {'id':'chain_u','type':'token','attributes':{'symbol':'USDT'}}],
           'data':[{'attributes':{'address':'pool','base_token_price_quote_token':'2','base_token_price_usd':'9'},
                    'relationships':{'base_token':{'data':{'id':'chain_x'}},'quote_token':{'data':{'id':'chain_u'}}}}]}
        r=sources.dex_rows('curve','eth',d)[0]
        self.assertEqual(r['ask'],'2')
        self.assertEqual(r['token_id'],'chain_x')
        self.assertEqual(r['kind'],'indexed_price')
        self.assertIsNone(r['source_ms'])

    def test_jupiter_underlying_not_independent_pair(self):
        a=self.row('jupiter','99','100');b=self.row('raydium','102','103')
        self.assertEqual(discover([a,b],self.cfg,self.now)[0],[])

    def test_cex_parsers(self):
        fixtures={
            'binance':[{'symbol':'ETHUSDT','bidPrice':'100','askPrice':'101','bidQty':'2','askQty':'3'}],
            'mexc':[{'symbol':'ETHUSDT','bidPrice':'100','askPrice':'101'}],
            'aster':[{'symbol':'TESTUSDT','bidPrice':'100','askPrice':'101'}, {'symbol':'ETHUSDT','bidPrice':'100','askPrice':'101','time':self.now}],
            'okx':{'data':[{'instId':'ETH-USDT','bidPx':'100','askPx':'101','ts':self.now}]},
            'bybit':{'result':{'list':[{'symbol':'ETHUSDT','bid1Price':'100','ask1Price':'101'}]},'time':self.now},
            'bitget':{'data':[{'symbol':'ETHUSDT','bidPr':'100','askPr':'101'}]},
            'gate':[{'currency_pair':'ETH_USDT','highest_bid':'100','lowest_ask':'101'}],
            'kucoin':{'data':{'time':self.now,'ticker':[{'symbol':'ETH-USDT','buy':'100','sell':'101'}]}},
            'kraken':{'result':{'ETHUSDT':{'a':['101','3','3'],'b':['100','2','2']}}}}
        for venue,data in fixtures.items():
            with self.subTest(venue=venue):
                rows=sources.cex_rows(venue,data,{'ETHUSDT':{'wsname':'ETH/USDT','status':'online'}})
                self.assertEqual(len(rows),1)
                self.assertEqual(rows[0]['base'],'ETH')
                self.assertEqual(rows[0]['bid'],'100')

    def test_lighter_only_spot_not_perp(self):
        d={'order_book_details':[{'symbol':'ETH','last_trade_price':100}],
           'spot_order_book_details':[{'symbol':'ETH/USDC','status':'active','market_id':42,'last_trade_price':101}]}
        with patch.object(sources,'request',return_value=d):
            r=sources.fetch('lighter',self.cfg)
        self.assertEqual(len(r['rows']),1)
        self.assertEqual(r['rows'][0]['market'],'42')

    def test_partial_failure_keeps_other_platform_no_old_rows(self):
        self.cfg.update(venues=['binance','okx'],depth_candidates=0)
        def fetch(venue, config):
            if venue=='okx': raise RuntimeError('offline')
            return dict(venue=venue,rows=[self.row(venue)],raw=[],errors=[],scope='test')
        with patch.object(sources,'fetch',side_effect=fetch),patch.object(sources,'now_ms',return_value=self.now):
            report,_=scan(self.cfg)
        self.assertEqual(report['observed_markets'],1)
        self.assertEqual(report['coverage'][1]['status'],'error')
        self.assertEqual(report['top5'],[])

    def test_telegram_failure_does_not_leak_token(self):
        db=connect(':memory:');self.cfg.update(telegram=True,confirm_rounds=1)
        c=evaluate(self.candidate(),self.books(),self.cfg,self.now)
        update_alerts(db,[c],self.cfg,self.now)
        with patch.dict('os.environ',{'TELEGRAM_BOT_TOKEN':'secret-token','TELEGRAM_CHAT_ID':'1'}), \
             patch('funding_arbi.spot_monitor.urlopen',side_effect=RuntimeError('secret-token')):
            errors=deliver_telegram(db,self.cfg,self.now)
        self.assertNotIn('secret-token',str(errors))
        self.assertEqual(db.execute('SELECT delivery FROM alerts').fetchone()[0],'failed')
        db.close()

    def test_obsolete_alert_is_not_delivered(self):
        db=connect(':memory:');self.cfg.update(telegram=True,confirm_rounds=1)
        update_alerts(db,[evaluate(self.candidate(),self.books(),self.cfg,self.now)],self.cfg,self.now)
        with patch.dict('os.environ',{'TELEGRAM_BOT_TOKEN':'token','TELEGRAM_CHAT_ID':'1'}), \
             patch('funding_arbi.spot_monitor.urlopen') as send:
            deliver_telegram(db,self.cfg,self.now,set())
        send.assert_not_called()
        self.assertEqual(db.execute('SELECT delivery FROM alerts').fetchone()[0],'obsolete')
        db.close()

    def test_telegram_success_is_not_repeated(self):
        db=connect(':memory:');self.cfg.update(telegram=True,confirm_rounds=1)
        update_alerts(db,[evaluate(self.candidate(),self.books(),self.cfg,self.now)],self.cfg,self.now)
        with patch.dict('os.environ',{'TELEGRAM_BOT_TOKEN':'token','TELEGRAM_CHAT_ID':'1'}), \
             patch('funding_arbi.spot_monitor.urlopen',side_effect=lambda *a,**k:io.BytesIO(b'{"ok":true}')) as send, \
             patch('funding_arbi.spot_monitor.time.sleep'):
            self.assertEqual(deliver_telegram(db,self.cfg,self.now),[])
            deliver_telegram(db,self.cfg,self.now+1000)
        self.assertEqual(send.call_count,3)
        self.assertEqual(db.execute('SELECT delivery FROM alerts').fetchone()[0],'sent')
        db.close()

    def test_expired_alert_is_not_delivered(self):
        db=connect(':memory:');self.cfg.update(telegram=True,confirm_rounds=1)
        update_alerts(db,[evaluate(self.candidate(),self.books(),self.cfg,self.now)],self.cfg,self.now)
        with patch.dict('os.environ',{'TELEGRAM_BOT_TOKEN':'token','TELEGRAM_CHAT_ID':'1'}), \
             patch('funding_arbi.spot_monitor.urlopen') as send:
            deliver_telegram(db,self.cfg,self.now+self.cfg['alert_expiry_seconds']*1000+1)
        send.assert_not_called()
        self.assertEqual(db.execute('SELECT delivery FROM alerts').fetchone()[0],'expired')
        db.close()

    def test_windows_database_lock_uses_first_byte(self):
        fake = Mock(LK_NBLCK=2)
        with tempfile.TemporaryFile() as lock:
            lock.write(b'placeholder')
            with patch('funding_arbi.spot_monitor.os.name', 'nt'), \
                 patch.dict('sys.modules', {'msvcrt': fake}):
                lock_database(lock)
            self.assertEqual(lock.tell(), 0)
            fake.locking.assert_called_once_with(lock.fileno(), 2, 1)

    def test_windows_lock_failure_propagates(self):
        fake = Mock(LK_NBLCK=2)
        fake.locking.side_effect = OSError('locked')
        with tempfile.TemporaryFile() as lock:
            with patch('funding_arbi.spot_monitor.os.name', 'nt'), \
                 patch.dict('sys.modules', {'msvcrt': fake}):
                with self.assertRaises(OSError):
                    lock_database(lock)

    def test_config_accepts_windows_utf8_bom_and_unicode_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'监控 配置.json'
            p.write_text(json.dumps({'budget':'250'}, ensure_ascii=False), encoding='utf-8-sig')
            self.assertEqual(load_config(p)['budget'], '250')

    def test_database_lock_excludes_other_process_and_releases(self):
        code = ("import sys; from funding_arbi.spot_monitor import lock_database; "
                "f=open(sys.argv[1], 'a+b'); lock_database(f)")
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'监控 数据.lock'
            with p.open('a+b') as lock:
                lock_database(lock)
                blocked=subprocess.run([sys.executable, '-c', code, str(p)], capture_output=True, timeout=10)
                self.assertNotEqual(blocked.returncode, 0)
            released=subprocess.run([sys.executable, '-c', code, str(p)], capture_output=True, timeout=10)
            self.assertEqual(released.returncode, 0, released.stderr.decode(errors='replace'))

    def test_bad_config_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'config.json';p.write_text(json.dumps({'budget':'NaN'}))
            with self.assertRaises(ValueError): load_config(p)


if __name__ == '__main__':
    unittest.main()
