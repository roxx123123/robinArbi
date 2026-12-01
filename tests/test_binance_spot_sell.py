import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from funding_arbi import binance_spot_sell as s


class SellTests(unittest.TestCase):
    def setUp(self):
        self.asset=dict(asset='ETH',free='1.23456',locked='0')
        self.instrument=dict(symbol='ETHUSDT',baseAsset='ETH',quoteAsset='USDT',status='TRADING',
                             isSpotTradingAllowed=True,orderTypes=['LIMIT_MAKER'],
                             related_symbols=['ETHUSDT','ETHUSDC'],
                             filters=[dict(filterType='LOT_SIZE',minQty='0.001',maxQty='100',stepSize='0.001'),
                                      dict(filterType='PRICE_FILTER',minPrice='0.01',maxPrice='1000000',tickSize='0.01'),
                                      dict(filterType='MIN_NOTIONAL',minNotional='5')])
        self.book=dict(symbol='ETHUSDT',bidPrice='1999',askPrice='2000',askQty='10')
        self.order=s.make_order(self.asset,self.instrument,self.book,set())
        self.plan=dict(can_trade=True,orders=[self.order],skipped=[])

    def fake(self,path,params=None,**kwargs):
        if path=='/api/v3/account':return dict(canTrade=True,balances=[self.asset])
        if path=='/api/v3/openOrders':return []
        if path=='/api/v3/ticker/bookTicker':return self.book
        if kwargs.get('submit'):
            return dict(orderId=1,clientOrderId=params['newClientOrderId'],status='NEW')
        raise AssertionError(path)

    def test_floor_quantity_and_exact_ask1(self):
        self.assertEqual(self.order['quantity'],'1.234')
        self.assertEqual(self.order['price'],'2000')
        self.assertEqual(self.order['remainder'],'0.00056')
        self.assertEqual(self.order['type'],'LIMIT_MAKER')

    def test_skip_usdt_dust_existing_orders_and_unavailable_market(self):
        cases=[(dict(self.asset,asset='USDT'),self.instrument,set()),
               (dict(self.asset,free='0.001'),self.instrument,set()),
               (self.asset,self.instrument,{'ETH'}),(self.asset,None,set()),
               (self.asset,dict(self.instrument,status='BREAK'),set())]
        for asset,instrument,occupied in cases:
            with self.subTest(asset=asset),self.assertRaises(ValueError):
                s.make_order(asset,instrument,self.book,occupied)

    def test_price_tick_max_notional_and_empty_book(self):
        with self.assertRaises(ValueError):
            s.make_order(self.asset,self.instrument,dict(self.book,askPrice='2000.001'),set())
        with self.assertRaises(ValueError):
            s.make_order(self.asset,self.instrument,dict(self.book,askQty='0'),set())
        self.instrument['filters'].append(dict(filterType='NOTIONAL',minNotional='5',maxNotional='100'))
        with self.assertRaises(ValueError):s.make_order(self.asset,self.instrument,self.book,set())

    def test_intent_durable_before_post_and_same_batch_never_reused(self):
        with tempfile.TemporaryDirectory() as tmp:
            def fake(path,params=None,**kwargs):
                if kwargs.get('submit'):
                    journal=json.loads((Path(tmp)/'batch.json').read_text())
                    self.assertEqual(journal['orders'][0]['state'],'SUBMITTING')
                    self.assertEqual(params['side'],'SELL')
                    self.assertEqual(params['type'],'LIMIT_MAKER')
                    self.assertNotIn('timeInForce',params)
                return self.fake(path,params,**kwargs)
            with patch.object(s,'request',side_effect=fake) as api:
                result=s.submit_batch(self.plan,{'ETH':self.instrument},tmp,'batch')
                self.assertEqual(result['orders'][0]['state'],'SUBMITTED')
                before=api.call_count
                with self.assertRaises(FileExistsError):s.submit_batch(self.plan,{'ETH':self.instrument},tmp,'batch')
                self.assertEqual(api.call_count,before)

    def test_timeout_stops_batch_and_does_not_retry(self):
        plan=dict(self.plan,orders=[self.order,dict(self.order)])
        def fake(path,params=None,**kwargs):
            if kwargs.get('submit'):raise s.UnknownOrder('timeout')
            return self.fake(path,params,**kwargs)
        with tempfile.TemporaryDirectory() as tmp,patch.object(s,'request',side_effect=fake) as api:
            result=s.submit_batch(plan,{'ETH':self.instrument},tmp,'batch')
            self.assertEqual([o['state'] for o in result['orders']],['UNKNOWN','NOT_SENT'])
            self.assertEqual(sum(bool(c.kwargs.get('submit')) for c in api.call_args_list),1)
            with patch.object(s,'request',return_value={'status':'NEW','orderId':1,'symbol':'ETHUSDT','clientOrderId':'ss_batch_0'}) as read:
                s.status(tmp,'batch')
            self.assertEqual(read.call_count,1)
            self.assertFalse(read.call_args.kwargs.get('submit'))

    def test_unknown_batch_blocks_new_label_until_order_is_confirmed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'old.json'
            s.save(path,dict(batch='old',orders=[dict(symbol='ETHUSDT',client_order_id='ss_old_0',state='UNKNOWN')]))
            with patch.object(s,'request') as api,self.assertRaises(s.APIError):
                s.submit_batch(self.plan,{'ETH':self.instrument},tmp,'new')
            api.assert_not_called()
            with patch.object(s,'request',return_value={'status':'FILLED','orderId':42,'symbol':'ETHUSDT','clientOrderId':'ss_old_0'}):
                s.status(tmp,'old')
            self.assertEqual(json.loads(path.read_text())['orders'][0]['state'],'SUBMITTED')

    def test_new_open_order_on_other_quote_blocks_asset(self):
        def fake(path,params=None,**kwargs):
            if path=='/api/v3/openOrders':return [{'symbol':'ETHUSDC'}]
            return self.fake(path,params,**kwargs)
        with tempfile.TemporaryDirectory() as tmp,patch.object(s,'request',side_effect=fake) as api:
            result=s.submit_batch(self.plan,{'ETH':self.instrument},tmp,'batch')
        self.assertEqual(result['orders'][0]['state'],'SKIPPED')
        self.assertFalse(any(c.kwargs.get('submit') for c in api.call_args_list))

    def test_http_timeout_and_5xx_unknown_rejection_explicit_and_redacted(self):
        params=dict(symbol='ETHUSDT',side='SELL',type='LIMIT_MAKER',newClientOrderId='id')
        for status,code,error in [(504,-1007,s.UnknownOrder),(500,-2010,s.UnknownOrder),(400,-2010,s.APIError)]:
            exc=HTTPError('secret-url',status,'',{},io.BytesIO(json.dumps({'code':code,'msg':'secret'}).encode()))
            with self.subTest(status=status),patch.dict(os.environ,{'BINANCE_API_KEY':'key','BINANCE_API_SECRET':'secret'}), \
                 patch.object(s,'urlopen',side_effect=exc),self.assertRaises(error) as caught:
                s.request('/api/v3/order',params,signed=True,submit=True)
            self.assertNotIn('secret',str(caught.exception))

    def test_write_request_is_post_and_only_maker_sell(self):
        params=dict(symbol='ETHUSDT',side='SELL',type='LIMIT_MAKER',newClientOrderId='id',price='2000',quantity='1')
        with patch.dict(os.environ,{'BINANCE_API_KEY':'key','BINANCE_API_SECRET':'secret'}), \
             patch.object(s,'urlopen',return_value=io.BytesIO(b'{"orderId":1,"clientOrderId":"id"}')) as send:
            s.request('/api/v3/order',params,signed=True,submit=True)
        req=send.call_args.args[0]
        self.assertEqual(req.get_method(),'POST')
        self.assertNotIn('signature',req.full_url)
        self.assertIn(b'type=LIMIT_MAKER',req.data)
        with self.assertRaises(ValueError):
            s.request('/api/v3/order',dict(params,type='MARKET'),signed=True,submit=True)

    def test_default_cli_preview_has_no_submission(self):
        with tempfile.TemporaryDirectory() as tmp,patch('sys.argv',['sell','--journal-dir',tmp]), \
             patch.object(s,'snapshot',return_value=(self.plan,{'ETH':self.instrument})), \
             patch.object(s,'load_local_env'),patch.object(s,'submit_batch') as submit,patch('builtins.print'):
            s.main()
            self.assertTrue((Path(tmp)/'preview.json').exists())
            submit.assert_not_called()

    def test_bad_batch_cannot_overwrite_preview_or_escape_directory(self):
        for value in ('preview','../file','x'*21):
            with self.assertRaises(ValueError):s.batch_path('data',value)


if __name__=='__main__':unittest.main()
