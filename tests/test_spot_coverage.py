import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from funding_arbi.spot import networks, sources, presentation
from funding_arbi.spot_monitor import load_local_env, load_config, scan
from funding_arbi.terminal import display_width


class CoverageTests(unittest.TestCase):
    def test_env_loads_quoted_credentials_without_overwriting_or_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'.env'
            p.write_text("export BINANCE_API_KEY='new'\nMEXC_API_SECRET='$(echo not-executed)'\nHOME='wrong'\nTELEGRAM_CHAT_ID=123 # comment\n",encoding='utf-8-sig')
            with patch.dict(os.environ,{'BINANCE_API_KEY':'existing'},clear=True):
                load_local_env(p)
                self.assertEqual(os.environ['BINANCE_API_KEY'],'existing')
                self.assertEqual(os.environ['MEXC_API_SECRET'],'$(echo not-executed)')
                self.assertEqual(os.environ['TELEGRAM_CHAT_ID'],'123')
                self.assertNotIn('HOME',os.environ)

    def test_shared_env_loads_wallet_and_deribit_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'.env'
            p.write_text("WALLET_EVM_PRIVATE_KEY='0x-test'\nWALLET_SOLANA_PRIVATE_KEY='[1, 2, 3]'\n"
                         "DERIBIT_TESTNET_CLIENT_SECRET='test#secret'\nJUPITER_API_KEY=\n",encoding='utf-8')
            with patch.dict(os.environ,{},clear=True):
                load_local_env(p)
                self.assertEqual(os.environ['WALLET_EVM_PRIVATE_KEY'],'0x-test')
                self.assertEqual(os.environ['WALLET_SOLANA_PRIVATE_KEY'],'[1, 2, 3]')
                self.assertEqual(os.environ['DERIBIT_TESTNET_CLIENT_SECRET'],'test#secret')
                self.assertNotIn('JUPITER_API_KEY',os.environ)

    def test_env_error_does_not_echo_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'.env';p.write_text("MEXC_API_SECRET='secret-unclosed",encoding='utf-8')
            with self.assertRaisesRegex(ValueError,'^\\.env invalid quoted value at line 1$'):
                load_local_env(p)

    def test_identity_matching_independent_of_transfer_status(self):
        def meta(chain, address, **fields):
            n=networks.network('AI',chain,address,denomination='1',deposit=False,withdraw=False)
            return dict(networks=[n],checked_ms=1000,**fields)
        a=meta('ETH','0x'+'a'*40)
        b=meta('ERC20','0x'+'A'*40)
        self.assertEqual(len(networks.identity_paths(a,b,1000)),1)
        self.assertEqual(networks.compatible(a,b,1000)['status'],'blocked')
        self.assertEqual(networks.identity_paths(a,meta('BSC','0x'+'a'*40),1000),[])
        self.assertEqual(networks.identity_paths(a,meta('ETH','0x'+'b'*40),1000),[])
        self.assertEqual(networks.identity_paths(a,b,400000),[])
        self.assertEqual(networks.identity_paths(a,meta('ETH','0x'+'a'*40,error='failed'),1000),[])
        self.assertEqual(networks.identity_paths(meta('SOL','Abc'),meta('SOL','abc'),1000),[])

    def test_gate_bulk_retains_contract_and_directional_status(self):
        data=[dict(currency='AI',name='AI',delisted=False,chains=[dict(name='BSC',addr='0x'+'a'*40,
              deposit_disabled=False,withdraw_disabled=True,withdraw_delayed=False)])]
        item=networks.parse('gate',data)['AI']['networks'][0]
        self.assertTrue(item['deposit']);self.assertFalse(item['withdraw'])
        self.assertEqual(item['chain'],'bsc')
        self.assertEqual(item['contract'],'0x'+'a'*40)

    def test_kucoin_bulk_supported(self):
        data={'data':[{'currency':'AI','chains':[]},{'currency':'ETH','chains':[]}]}
        self.assertEqual(set(networks.parse('kucoin',data)),{'AI','ETH'})

    def test_all_nonanomalous_candidates_get_network_lookup(self):
        cfg=load_config(None);cfg.update(venues=['binance','bitget'],network_candidates=2,depth_candidates=0)
        now=1000000
        def fetch(v,config):
            rows=[]
            for i in range(8):
                r=sources.row(v,'T'+str(i)+'USDT','T'+str(i),'USDT',
                              '100' if v=='binance' else '102','101' if v=='binance' else '103')
                r['received_ms']=now;rows.append(r)
            return dict(rows=rows,errors=[],scope='test')
        with patch.object(sources,'fetch',side_effect=fetch),patch.object(sources,'now_ms',return_value=now), \
             patch('funding_arbi.spot_monitor.networks.collect',return_value={}) as lookup, \
             patch('funding_arbi.spot_monitor.fees.collect',return_value={}):
            scan(cfg)
        self.assertEqual(len(lookup.call_args[0][0]),16)

    def pool(self):
        return dict(chainId='solana',dexId='raydium',pairAddress='pool',priceNative='72',priceUsd='99',
                    baseToken={'symbol':'SOL','address':'mint'},quoteToken={'symbol':'USDC','address':'stable'},
                    liquidity={'usd':1000000})

    def test_dex_fallback_uses_quote_price_and_preserves_age(self):
        rows=sources.fallback_dex_rows('raydium',{'pairs':[self.pool()]},123)
        self.assertEqual(rows[0]['ask'],'72')
        self.assertEqual(rows[0]['received_ms'],123)
        self.assertEqual(rows[0]['data_source'],'dexscreener_search_sample')
        self.assertEqual(sources.fallback_dex_rows('orca',{'pairs':[self.pool()]},123),[])

    def test_dex_fallback_rejects_unconfigured_chain(self):
        p=self.pool();p['chainId']='base'
        self.assertEqual(sources.fallback_dex_rows('raydium',{'pairs':[p]},123),[])

    def test_gecko_backoff_grows_and_resets_after_success(self):
        with patch.object(sources,'_gecko_next',0),patch.object(sources,'_gecko_backoff',60), \
             patch.object(sources.time,'sleep'), patch.object(sources.time,'monotonic',return_value=0), \
             patch.object(sources,'request',side_effect=RuntimeError('HTTP 429')):
            with self.assertRaises(RuntimeError):sources.gecko_request('url')
            self.assertEqual(sources._gecko_next,60)
            self.assertEqual(sources._gecko_backoff,120)
            with patch.object(sources.time,'monotonic',return_value=61):
                with self.assertRaises(RuntimeError):sources.gecko_request('url')
                self.assertEqual(sources._gecko_next,181)
                self.assertEqual(sources._gecko_backoff,240)
            with patch.object(sources.time,'monotonic',return_value=182),patch.object(sources,'request',return_value={}):
                sources.gecko_request('url');self.assertEqual(sources._gecko_backoff,60)

    def test_empty_mobile_summary_is_short_local_time(self):
        d=dict(candidate_count=381,network_verified=0,reasons={},missing_credentials=['binance','mexc'])
        text=presentation.render([],'2026-11-27T04:11:01+00:00',coverage=[],diagnostics=d)
        self.assertIn('12:11 SGT',text)
        self.assertLessEqual(len(text.splitlines()),10)
        self.assertLessEqual(max(map(display_width,text.splitlines())),60)


if __name__=='__main__': unittest.main()
