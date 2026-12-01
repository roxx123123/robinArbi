import unittest
from unittest.mock import patch
from funding_arbi.transfer_commands import parse_command
from funding_arbi.transfer_preflight import evaluate, preflight, read_private


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.intent=parse_command('/transfer binance okx USDT 100 arb')
        self.contract='0x'+'a'*40
        self.src=[dict(coin='USDT',free='200',networkList=[
            dict(network='ARBITRUM',contractAddress=self.contract,withdrawEnable=True,depositEnable=True,
                 withdrawFee='1',withdrawMin='10',withdrawMax='10000',withdrawIntegerMultiple='0.01',
                 denomination=1,busy=False,withdrawTag=False)])]
        self.dst={'data':[dict(ccy='USDT',chain='USDT-Arbitrum',ctAddr=self.contract,
                               canDep=True,canWd=True,minDep='1')]}
        self.address={'data':[dict(ccy='USDT',chain='USDT-Arbitrum',addr='0x'+'b'*40,to='6',ctAddr='aaaaaa')]}
        self.perms=dict(enableWithdrawals=True,ipRestrict=True)

    def run_preview(self):
        return evaluate(self.intent,self.src,self.dst,self.address,self.perms,1000000)

    def test_success_is_only_preview_with_explicit_unverified_checks(self):
        result=self.run_preview()
        self.assertEqual(result['status'],'PREVIEW_ONLY')
        self.assertTrue(result['identity_verified'])
        self.assertFalse(result['execution_enabled'])
        self.assertEqual(result['estimated_arrival_lower'],'99')
        self.assertEqual(result['required_balance_upper'],'101')
        self.assertTrue(result['unverified'])
        self.assertEqual(result['expires_ms'],1120000)

    def test_okx_arbitrum_one_alias_matches_binance_arbitrum(self):
        self.dst['data'][0]['chain']='USDT-Arbitrum One'
        self.address['data'][0]['chain']='USDT-Arbitrum One'
        result=self.run_preview()
        self.assertTrue(result['identity_verified'])
        self.assertEqual(result['destination_network'],'USDT-Arbitrum One')
        self.assertEqual(result['status'],'PREVIEW_ONLY')

    def test_contract_suffix_cannot_override_full_contract_mismatch(self):
        self.dst['data'][0]['ctAddr']='0x'+'c'*34+'a'*6
        result=self.run_preview()
        self.assertEqual(result['status'],'BLOCKED')
        self.assertFalse(result['identity_verified'])

    def test_multiple_selected_addresses_block(self):
        self.address['data'][0]['selected']=True
        other=dict(self.address['data'][0],addr='0x'+'c'*40,selected=True)
        self.address['data'].append(other)
        self.assertIn('目标所选链充值地址缺失或不唯一',self.run_preview()['blockers'])

    def test_current_selected_address_preferred_but_whitelist_still_unverified(self):
        self.address['data'][0]['selected']=True
        self.address['data'].append(dict(self.address['data'][0],addr='0x'+'c'*40,selected=False))
        r=self.run_preview()
        self.assertEqual(r['destination_address'],'0x'+'b'*40)
        self.assertIn('selected=true',r['address_selection'])
        self.assertIn('收款地址白名单及账户绑定',r['unverified'])

    def test_missing_memo_and_insufficient_balance_block(self):
        self.src[0]['networkList'][0]['withdrawTag']=True
        self.src[0]['free']='100'
        r=self.run_preview()
        self.assertIn('缺少必需的 memo/tag',r['blockers'])
        self.assertIn('源可用余额不足以覆盖数量及手续费预留',r['blockers'])

    def test_closed_route_precision_and_permissions(self):
        self.dst['data'][0]['canDep']=False
        self.src[0]['networkList'][0]['withdrawIntegerMultiple']='3'
        self.perms['enableWithdrawals']=False
        r=self.run_preview()
        self.assertEqual(r['status'],'BLOCKED')
        self.assertTrue(any('充值关闭' in b for b in r['blockers']))
        self.assertIn('数量不符合提币步长',r['blockers'])
        self.assertTrue(any('提现权限' in b for b in r['blockers']))

    def test_missing_fee_never_defaults_to_zero(self):
        del self.src[0]['networkList'][0]['withdrawFee']
        r=self.run_preview()
        self.assertEqual(r['status'],'BLOCKED')
        self.assertNotIn('fee',r)

    def test_no_write_endpoint_and_other_route_rejected_without_network(self):
        with self.assertRaises(ValueError):
            read_private('binance','/sapi/v1/capital/withdraw/apply')
        intent=parse_command('/transfer okx binance USDT 100 arb')
        with patch('funding_arbi.transfer_preflight.networks.signed_currencies') as api:
            self.assertEqual(preflight(intent)['status'],'BLOCKED')
        api.assert_not_called()


if __name__=='__main__':unittest.main()
