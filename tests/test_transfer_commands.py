import sqlite3
import unittest
from funding_arbi.transfer_commands import parse_command,initialize,accept_update


class TransferCommandTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        initialize(self.db)
        self.update={'message':{'message_id':1,'date':1000,
                                'chat':{'id':123,'type':'private'},
                                'from':{'id':123,'is_bot':False},
                                'text':'/transfer binance okx USDT 100 arb'}}

    def tearDown(self):
        self.db.close()

    def accept(self):
        return accept_update(self.db,self.update,allowed_chat_id=123,allowed_user_id=123,now=1001)

    def test_draft_never_means_route_verified_or_execution_authorized(self):
        request=self.accept()
        self.assertEqual(request['state'],'AWAITING_PREFLIGHT')
        self.assertEqual(request['intent']['chain'],'arbitrum')
        self.assertFalse(request['intent']['identity_verified'])
        self.assertFalse(request['intent']['execution_enabled'])

    def test_duplicate_update_returns_same_request_even_after_restart(self):
        first=self.accept()
        initialize(self.db)
        self.assertEqual(self.accept()['id'],first['id'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM transfer_requests').fetchone()[0],1)

    def test_invalid_parameters_and_implicit_network_are_rejected(self):
        for command in ('/transfer binance okx USDT all arb',
                        '/transfer binance okx USDT 1e3 arb',
                        '/transfer binance okx USDT -1 arb',
                        '/transfer binance binance USDT 1 arb',
                        '/transfer mexc okx USDT 1 arb',
                        '/transfer binance okx USDT 1 unknown',
                        '/transfer binance okx USDT 1',
                        '/transfer binance okx USDT 1 arb arbitrary-address'):
            with self.subTest(command=command),self.assertRaises(ValueError):
                parse_command(command)

    def test_wrong_user_forwarded_group_and_old_message_rejected(self):
        m=self.update['message']
        m['from']['id']=456
        with self.assertRaises(ValueError):self.accept()
        m['from']['id']=123
        m['forward_origin']={}
        with self.assertRaises(ValueError):self.accept()
        del m['forward_origin']
        m['chat']['type']='group'
        with self.assertRaises(ValueError):self.accept()
        m['chat']['type']='private';m['date']=100
        with self.assertRaises(ValueError):self.accept()
        self.assertEqual(self.db.execute('SELECT count(*) FROM transfer_requests').fetchone()[0],0)

    def test_changed_duplicate_intent_rejected(self):
        self.accept()
        self.update['message']['text']='/transfer binance okx USDT 200 arb'
        with self.assertRaises(ValueError):self.accept()


if __name__=='__main__':unittest.main()
