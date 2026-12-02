import json
import sqlite3
import unittest
from unittest.mock import Mock, patch
from funding_arbi import telegram_actions as a


class ActionTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:'); a.initialize(self.db)
        self.cfg=dict(a.DEFAULT_POLICY,live=True)
        self.b=Mock();self.b.preview.return_value={'budget':'10','price':'100','kind':'trade'}
        self.b.submit.return_value={'id':'123','status':'open'}
        self.b.status.return_value=None
        self.m={'message':{'message_id':1,'date':1000,'chat':{'id':1,'type':'private'},'from':{'id':1},'text':'/buy binance ETH/USDT 0.1 bid1'}}
        self.clock=patch.object(a.time,'time',return_value=1001);self.clock.start()
    def tearDown(self): self.clock.stop();self.db.close()
    def run_command(self,text,mid=2,now=1001):
        self.m['message'].update(text=text,message_id=mid,date=now)
        return a.handle(self.db,self.m,1,1,now,self.b,self.cfg)
    def draft(self):
        self.run_command('/buy binance ETH/USDT 0.1 bid1',1)
        return self.db.execute('select id from manual_actions').fetchone()[0]
    def test_confirm_once_and_intent_saved_before_write(self):
        rid=self.draft()
        def send(*args):
            self.assertEqual(self.db.execute('select state from manual_actions').fetchone()[0],'SUBMITTING')
            return {'id':'1'}
        self.b.submit.side_effect=send
        self.run_command('/confirm '+rid)
        self.run_command('/confirm '+rid,3)
        self.b.submit.assert_called_once()
    def test_default_disabled_no_write(self):
        rid=self.draft();self.cfg['live']=False
        with self.assertRaises(ValueError):self.run_command('/confirm '+rid)
        self.b.submit.assert_not_called()
    def test_ambiguous_write_blocks_new_label(self):
        rid=self.draft();self.b.submit.side_effect=TimeoutError()
        self.assertIn('UNKNOWN',self.run_command('/confirm '+rid))
        self.run_command('/sell binance ETH/USDT 0.1 ask1',3)
        next_id=self.db.execute('select id from manual_actions where message=3').fetchone()[0]
        with self.assertRaises(ValueError):self.run_command('/confirm '+next_id,4)
        self.b.submit.assert_called_once()
    def test_expiry_repricing_and_policy_change_block(self):
        rid=self.draft()
        with self.assertRaises(ValueError):self.run_command('/confirm '+rid,now=1121)
        self.cfg['max_order_quote']='200'
        with self.assertRaises(ValueError):self.run_command('/confirm '+rid)
        self.b.submit.assert_not_called()
    def test_refresh_failure_never_submits(self):
        rid=self.draft();self.b.validate.side_effect=ValueError()
        self.assertIn('BLOCKED',self.run_command('/confirm '+rid))
        self.b.submit.assert_not_called()
    def test_auth_cancel_and_duplicate(self):
        rid=self.draft();self.run_command('/buy binance ETH/USDT 0.1 bid1',1)
        self.b.preview.assert_called_once()
        self.run_command('/cancel '+rid)
        self.run_command('/confirm '+rid,3)
        self.b.submit.assert_not_called()
        self.m['message']['from']['id']=2
        with self.assertRaises(ValueError):self.run_command('/status '+rid,4)
    def test_daily_limit_and_status_do_not_retry(self):
        rid=self.draft();self.run_command('/confirm '+rid)
        self.run_command('/status '+rid,3)
        self.b.submit.assert_called_once()
        self.run_command('/sell binance ETH/USDT 0.1 ask1',4)
        rid2=self.db.execute('select id from manual_actions where message=4').fetchone()[0]
        # Save same policy digest to isolate the daily reservation check.
        self.cfg['daily_limit']='15'
        self.db.execute('update manual_actions set policy_hash=? where id=?',(a.digest(self.cfg),rid2));self.db.commit()
        with self.assertRaises(ValueError):self.run_command('/confirm '+rid2,5)
    def test_parser_rejects_contracts_all_and_injection(self):
        for text in ('/buy binance ETH/USDT:USDT 1 bid1','/sell binance ETH/USDT all ask1','/buy binance ETH/USDT 1 NaN'):
            with self.assertRaises(ValueError):a.parse(text)
        self.assertEqual(a.parse('/transfer bybit okx USDT 10 ARBI')['chain'],'arbitrum')

    def test_recovery_only_unblocks_pre_write_checks(self):
        rid=self.draft()
        self.db.execute("update manual_actions set state='CHECKING' where id=?",(rid,));self.db.commit()
        a.recover_checks(self.db)
        self.assertEqual(self.db.execute('select state from manual_actions').fetchone()[0],'BLOCKED')
        self.db.execute("update manual_actions set state='SUBMITTING' where id=?",(rid,));self.db.commit()
        a.recover_checks(self.db)
        self.assertEqual(self.db.execute('select state from manual_actions').fetchone()[0],'SUBMITTING')
