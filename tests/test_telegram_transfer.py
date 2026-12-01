import json
import sqlite3
import unittest
from unittest.mock import patch
from funding_arbi import telegram_transfer as tg


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:');tg.initialize(self.db,42)
        self.update={'update_id':10,'message':{'message_id':5,'date':1000,
            'chat':{'id':123,'type':'private'},'from':{'id':123,'is_bot':False},
            'text':'/transfer binance okx USDT 100 arb'}}
        self.preview=dict(intent=tg.parse_command(self.update['message']['text']),
                          checked_ms=1000000,expires_ms=1120000,status='PREVIEW_ONLY',
                          execution_enabled=False,identity_verified=True,blockers=[],unverified=['待核验'])

    def tearDown(self):self.db.close()

    def test_persist_before_offset_and_duplicate_only_preflight_once(self):
        tg.enqueue(self.db,[self.update])
        self.assertEqual(self.db.execute("SELECT value FROM tg_transfer_meta WHERE key='offset'").fetchone()[0],'11')
        self.assertEqual(self.db.execute('SELECT count(*) FROM tg_transfer_inbox').fetchone()[0],1)
        with patch.object(tg,'preflight',return_value=self.preview) as pre,patch.object(tg,'telegram') as send, \
             patch.object(tg.time,'time',return_value=1001),patch.object(tg.time,'sleep'):
            tg.process(self.db,'token',123,123)
            tg.enqueue(self.db,[self.update])
            tg.process(self.db,'token',123,123)
        pre.assert_called_once();send.assert_called_once()
        self.assertEqual(self.db.execute('SELECT state FROM transfer_requests').fetchone()[0],'PREVIEW_ONLY')

    def test_retry_reply_without_rerunning_preflight(self):
        tg.enqueue(self.db,[self.update])
        with patch.object(tg,'preflight',return_value=self.preview) as pre, \
             patch.object(tg,'telegram',side_effect=RuntimeError('offline')),patch.object(tg.time,'time',return_value=1001):
            with self.assertRaises(RuntimeError):tg.process(self.db,'token',123,123)
        pre.assert_called_once()
        tg.initialize(self.db,42)
        with patch.object(tg,'preflight') as pre,patch.object(tg,'telegram') as send,patch.object(tg.time,'sleep'):
            tg.process(self.db,'token',123,123)
        pre.assert_not_called();send.assert_called_once()

    def test_other_user_ignored_without_reply_or_query(self):
        self.update['message']['from']['id']=456
        tg.enqueue(self.db,[self.update])
        with patch.object(tg,'preflight') as pre,patch.object(tg,'telegram') as send:
            tg.process(self.db,'token',123,123)
        pre.assert_not_called();send.assert_not_called()

    def test_confirm_cannot_submit_and_expired_commands_cannot_query(self):
        self.update['message']['text']='/confirm something'
        self.assertIn('不支持 /confirm',tg.handle(self.db,self.update,123,123,1001))
        self.update['message']['text']='/transfer binance okx USDT 100 arb'
        with patch.object(tg,'preflight') as pre,self.assertRaises(ValueError):
            tg.handle(self.db,self.update,123,123,1201)
        pre.assert_not_called()

    def test_database_cannot_switch_bot(self):
        with self.assertRaises(ValueError):tg.initialize(self.db,99)

    def test_expired_status_labeled_not_recomputed(self):
        with patch.object(tg,'preflight',return_value=self.preview):
            tg.handle(self.db,self.update,123,123,1001)
        rid=self.db.execute('SELECT id FROM transfer_requests').fetchone()[0]
        self.update['message'].update(text='/status '+rid,date=1300,message_id=6)
        self.assertIn('已过期',tg.handle(self.db,self.update,123,123,1301))


if __name__=='__main__':unittest.main()
