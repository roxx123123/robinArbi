import json
import unittest
from unittest.mock import Mock, patch
from funding_arbi.action_backend import Backend
from funding_arbi.telegram_actions import ActionError, DEFAULT_POLICY, parse


class BackendTests(unittest.TestCase):
    def setup_trade(self):
        b=Backend();ex=Mock();b.clients['binance']=ex
        ex.has={'fetchTradingFee':True}
        ex.market.return_value={'spot':True,'active':True,'id':'ETHUSDT','base':'ETH','quote':'USDT','limits':{}}
        ex.amount_to_precision.side_effect=lambda s,q:q
        ex.price_to_precision.side_effect=lambda s,p:p
        ex.fetch_order_book.return_value={'bids':[['100','5']],'asks':[['101','5']]}
        ex.fetch_trading_fee.return_value={'maker':'0.001'}
        ex.fetch_balance.return_value={'free':{'USDT':'1000','ETH':'10'}}
        return b,ex
    def test_exact_quote_and_no_market_fallback(self):
        b,ex=self.setup_trade();i=parse('/buy binance ETH/USDT 0.1 bid1')
        p=b.preview(i,DEFAULT_POLICY)
        self.assertEqual(p['price'],'100')
        ex.fetch_order_book.return_value={'bids':[['99','1']],'asks':[['100','1']]}
        with self.assertRaises(ActionError):b.validate(i,p,DEFAULT_POLICY)
        ex.create_order.assert_not_called()
    def test_precision_and_balance_are_not_silently_adjusted(self):
        b,ex=self.setup_trade();i=parse('/sell binance ETH/USDT 0.1 ask1')
        ex.amount_to_precision.return_value='0.09';ex.amount_to_precision.side_effect=None
        with self.assertRaises(ActionError):b.preview(i,DEFAULT_POLICY)
        ex.amount_to_precision.side_effect=lambda s,q:q
        ex.fetch_balance.return_value={'free':{'ETH':'0'}}
        with self.assertRaises(ActionError):b.preview(i,DEFAULT_POLICY)
    def test_submit_does_not_retry(self):
        b,ex=self.setup_trade();i=parse('/buy binance ETH/USDT 0.1 bid1');p=b.preview(i,DEFAULT_POLICY)
        ex.create_order.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):b.submit(i,p,'a'*32)
        self.assertIsNone(b.armed)
        ex.create_order.assert_called_once()
        self.assertEqual(ex.create_order.call_args.args[1],'limit')
        self.assertTrue(ex.create_order.call_args.args[-1]['postOnly'])
    def test_transfer_without_pinned_route_never_queries_or_writes(self):
        b=Backend()
        with patch.object(b,'client') as client,self.assertRaises(ActionError):
            b.preview(parse('/transfer bybit okx USDT 10 arbitrum'),DEFAULT_POLICY)
        client.assert_not_called()
    def test_transport_gate_blocks_side_effects_and_second_write(self):
        try: import ccxt
        except ImportError:self.skipTest('optional execution dependencies not installed')
        b=Backend()
        with patch.object(ccxt.binance,'fetch',return_value={}):
            ex=b.client('binance')
            with self.assertRaises(ActionError):ex.fetch('https://api.binance.com/api/v3/order','POST')
            b.armed='trade'
            ex.fetch('https://api.binance.com/api/v3/order','POST')
            with self.assertRaises(ActionError):ex.fetch('https://api.binance.com/api/v3/order','POST')
        with patch.object(ccxt.hyperliquid,'fetch',return_value={}):
            h=b.client('hyperliquid')
            self.assertTrue(h.handle_builder_fee_approval())
            self.assertFalse(h.options['approvedBuilderFee'])
            self.assertTrue(h.set_ref())
            b.armed='trade'
            with self.assertRaises(ActionError):h.fetch('https://api.hyperliquid.xyz/exchange','POST',body=json.dumps({'action':{'type':'approveBuilderFee'}}))
            with self.assertRaises(ActionError):h.fetch('https://api.hyperliquid.xyz/exchange','POST',body=json.dumps({'action':{'type':'order','builder':{'f':0}}}))

    def test_transfer_rechecks_full_identity_address_and_fee(self):
        b=Backend();src,dst=Mock(),Mock();b.clients={'bybit':src,'okx':dst}
        contract='0x'+'1'*40;address='0x'+'2'*40
        route=dict(source='bybit',destination='okx',asset='USDT',chain='arbitrum',
                   contract=contract,address=address,tag=None,max_fee='0.3',
                   source_network='ARBONE',destination_network='ARBONE',
                   whitelist_verified=True,travel_rule_verified=True)
        cfg=dict(DEFAULT_POLICY,routes=[route])
        n=dict(network='ARBI',chain='arbitrum',contract=contract,identity=contract,
               denomination='1',withdraw=True,deposit=True,withdraw_fee='0.1',
               fee_rate='0',withdraw_min='1',deposit_min='1')
        src.fetch_currencies.return_value={'USDT':{'networks':{'ARBONE':{'id':'ARBI'}}}}
        src.fetch_balance.return_value={'free':{'USDT':'100'}}
        dst.fetch_deposit_address.return_value={'address':address,'tag':None,'network':'ARBONE'}
        intent=parse('/transfer bybit okx USDT 10 arbitrum')
        with patch('funding_arbi.action_backend.networks.fetch',return_value={'USDT':{'networks':[n]}}):
            plan=b.preview(intent,cfg)
            self.assertEqual(plan['net_arrival_lower'],'9.9')
            self.assertEqual(plan['params']['accountType'],'FUND')
            dst.fetch_deposit_address.return_value['address']='0x'+'3'*40
            with self.assertRaises(ActionError):b.validate(intent,plan,cfg)
            src.withdraw.assert_not_called()
        bad=dict(n,contract='0x'+'4'*40,identity='0x'+'4'*40)
        with patch('funding_arbi.action_backend.networks.fetch',side_effect=[{'USDT':{'networks':[n]}},{'USDT':{'networks':[bad]}}]):
            with self.assertRaises(ActionError):b.preview(intent,cfg)
