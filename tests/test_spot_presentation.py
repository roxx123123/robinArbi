import io
import hashlib
import json
import unittest
from unittest.mock import patch

from funding_arbi.spot import presentation as p
from funding_arbi.spot.engine import connect, update_alerts
from funding_arbi.spot_monitor import load_config, queue_summary, bundle_events, deliver_telegram, alert_messages, telegram_html


class PresentationTests(unittest.TestCase):
    def setUp(self):
        self.cfg=load_config(None)
        self.now=1000000

    def candidate(self, token='ETH', sell='b', profit='10', contract=None):
        address=contract or '0x'+hashlib.sha256(token.encode()).hexdigest()[:40]
        n=dict(chain='ethereum',network='ETH',contract=address,identity=address,deposit=True,withdraw=True)
        route=dict(chain='ethereum',contract=address,buy=n,sell=n)
        return dict(key=token+sell+address,asset=token,quote='USDT',buy={'venue':'a'},sell={'venue':sell},
                    budget='1000',spread='.1',depth_checked=True,status='observation',cost_scenario_profit=profit,
                    net_after_transfer=profit,asset_route={'status':'network_verified','paths':[route]},
                    networks={'buy':{'networks':[n]},'sell':{'networks':[n]}},identity_paths=[route],costs={})

    def test_top5_by_net_return_not_gross(self):
        items=[self.candidate('T'+str(i),profit=str(i)) for i in range(1,8)]
        groups=p.top_tokens(items)
        self.assertEqual([g['token'] for g in groups],['T7','T6','T5','T4','T3'])

    def test_token_collects_all_paths_sorted(self):
        groups=p.top_tokens([self.candidate(sell='b',profit='5'),self.candidate(sell='c',profit='10')])
        self.assertEqual(len(groups),1)
        self.assertEqual([c['sell']['venue'] for c in groups[0]['paths']],['c','b'])

    def test_same_ticker_different_contracts_remain_separate(self):
        groups=p.top_tokens([self.candidate(),self.candidate(contract='0x'+'b'*40)])
        self.assertEqual(len(groups),2)
        self.assertNotEqual(groups[0]['token_key'],groups[1]['token_key'])

    def test_unknown_net_last_and_unknown_network_excluded(self):
        unknown=self.candidate('UNK',profit=None);unknown['spread']='.9'
        blocked=self.candidate('BAD',profit='100');blocked['asset_route']['status']='unknown'
        groups=p.top_tokens([unknown,blocked,self.candidate()])
        self.assertEqual([g['token'] for g in groups],['ETH','UNK'])
        self.assertFalse(p.good(unknown,self.cfg))

    def test_return_ratio_not_absolute_amount(self):
        a=self.candidate('A',profit='20');a['budget']='10000'
        b=self.candidate('B',profit='10')
        self.assertEqual(p.top_tokens([a,b])[0]['token'],'B')

    def test_good_threshold_first_scan(self):
        c=self.candidate(profit='5')
        self.assertTrue(p.good(c,self.cfg))
        db=connect(':memory:')
        self.assertEqual(len(update_alerts(db,[c],dict(self.cfg,confirm_rounds=1),self.now)),1)
        c['cost_scenario_profit']='4.99'
        self.assertFalse(p.good(c,self.cfg))
        db.close()

    def test_watchlist_excludes_primary_tokens_and_limits_five(self):
        primary=p.top_tokens([self.candidate()])
        others=[]
        for i in range(7):
            c=self.candidate('T'+str(i),profit=None)
            c['spread']=str((i+1)/100)
            c['asset_route']['status']='unknown'
            others.append(c)
        watch=p.watch_tokens([self.candidate(sell='other')]+others,primary)
        self.assertEqual([g['token'] for g in watch],['T6','T5','T4','T3','T2'])
        self.assertTrue(all(g['observation_only'] for g in watch))

    def test_watchlist_separates_same_name_different_contracts(self):
        a=self.candidate('AI',sell='b',profit=None)
        b=self.candidate('AI',sell='c',profit=None,contract='0x'+'b'*40)
        a['asset_route']['status']=b['asset_route']['status']='unknown'
        groups=p.watch_tokens([a,b],[])
        self.assertEqual(len(groups),2)
        self.assertEqual(len(groups[0]['paths']),1)
        text=p.render([],'2026-11-27T00:00:00+00:00',watchlist=groups)
        self.assertIn('一、已核验套利路径',text)
        self.assertIn('二、其他关注 Top 5',text)
        self.assertNotIn('同名观察组',text)
        self.assertIn('按链及完整合约分组',text)
        self.assertIn('买入所 a / 卖出所 b：链或合约证据不足',text)
        self.assertFalse(p.good(a,self.cfg))

    def test_aliases_group_by_contract_and_exclude_from_watchlist(self):
        a=self.candidate('OLD')
        b=self.candidate('NEW',contract=a['asset_route']['paths'][0]['contract'])
        self.assertEqual(len(p.top_tokens([a,b])),1)
        self.assertEqual(len(p.watch_tokens([a,b],[])),1)
        self.assertEqual(p.watch_tokens([b],p.top_tokens([a])),[])

    def test_same_ticker_other_contract_not_excluded_by_primary(self):
        a=self.candidate('AI')
        b=self.candidate('AI',contract='0x'+'b'*40)
        self.assertEqual(len(p.watch_tokens([b],p.top_tokens([a]))),1)

    def test_same_contract_different_chains_separate(self):
        a=self.candidate()
        b=self.candidate()
        b['asset_route']['paths'][0]['chain']='base'
        self.assertEqual(len(p.top_tokens([a,b])),2)
        self.assertEqual(len(p.watch_tokens([a,b],[])),2)

    def test_known_deposit_closed_not_hidden_by_unknown_other_chain(self):
        c=self.candidate('ZKL')
        c['asset_route']={'status':'unknown','paths':[],'reason':'withdraw_or_deposit_unavailable'}
        c['identity_paths'][0]['sell']=dict(c['identity_paths'][0]['sell'],deposit=False)
        self.assertEqual(p.watch_reason(c),'卖出所 b：ethereum 充值关闭')
        c['identity_paths'][0]['sell']['deposit']=None
        self.assertEqual(p.watch_reason(c),'卖出所 b：ethereum 充值状态未返回')

    def test_reasons_name_each_venue_and_chain(self):
        c=self.candidate('ZKL',sell='gate')
        c['buy']['venue']='bitget'
        c['asset_route']['status']='unknown'
        path=c['identity_paths'][0]
        path['buy']=dict(path['buy'],withdraw=False)
        path['sell']=dict(path['sell'],deposit=False)
        reason=p.watch_reason(c)
        self.assertIn('买入所 bitget：ethereum 提币关闭',reason)
        self.assertIn('卖出所 gate：ethereum 充值关闭',reason)
        text=p.render([],'2026-11-27',watchlist=p.watch_tokens([c],[]))
        self.assertIn(reason,text)
        self.assertIn('见 1',text)

    def test_missing_credentials_and_request_failure_identify_venue(self):
        c=self.candidate(sell='gate')
        c['buy']['venue']='binance'
        c['asset_route']={'status':'unknown','paths':[]}
        c['identity_paths']=[]
        c['networks']={'buy':{'error':'read_only_credentials_missing'},
                       'sell':{'error':'metadata_request_failed'}}
        reason=p.watch_reason(c)
        self.assertIn('买入所 binance：缺少只读 API 凭据',reason)
        self.assertIn('卖出所 gate：网络元数据查询失败',reason)

    def test_identity_unknown_or_mismatched_excluded_from_watchlist(self):
        a=self.candidate('AI')
        a['identity_paths']=[]
        a['asset_route']={'status':'unknown','paths':[]}
        b=self.candidate('AI')
        b['identity_paths']=[]
        b['asset_route']={'status':'blocked','paths':[],'reason':'contract_mismatch'}
        self.assertEqual(p.watch_tokens([a,b],[]),[])

    def test_watchlist_excludes_anomalies_and_nonpositive_spreads(self):
        a=self.candidate('BAD');a['status']='price_anomaly'
        b=self.candidate('NEG');b['spread']='-.01'
        self.assertEqual(p.watch_tokens([a,b],[]),[])

    def test_summary_queue_preserves_both_sections(self):
        db=connect(':memory:')
        r=self.report();r['watchlist_top5']=p.watch_tokens([self.candidate('AI',profit=None)],[])
        queue_summary(db,r)
        stored=json.loads(db.execute('SELECT payload FROM alerts').fetchone()[0])
        self.assertEqual(stored['report']['watchlist_top5'][0]['token'],'AI')
        db.close()

    def test_periodic_due_without_waiting_five_minutes(self):
        self.assertTrue(p.due(None,0,300))
        self.assertFalse(p.due(0,299,300))
        self.assertTrue(p.due(0,300,300))
        self.assertFalse(p.due(250,300,300))

    def report(self,groups=None):
        return dict(top5=groups or [],at_ms=self.now,at_utc='2026-11-27',coverage=[])

    def test_empty_summary_is_sent_and_html_escaped(self):
        db=connect(':memory:');self.cfg['telegram']=True
        r=self.report();r['at_utc']='<bad&>'
        queue_summary(db,r)
        with patch.dict('os.environ',{'TELEGRAM_BOT_TOKEN':'token','TELEGRAM_CHAT_ID':'1'}), \
             patch('funding_arbi.spot_monitor.urlopen',side_effect=lambda *a,**k:io.BytesIO(b'{"ok":true}')) as send, \
             patch('funding_arbi.spot_monitor.time.sleep'):
            self.assertEqual(deliver_telegram(db,self.cfg,self.now,{}),[])
        body=json.loads(send.call_args[0][0].data)
        self.assertEqual(body['parse_mode'],'HTML')
        self.assertIn('&lt;bad&amp;&gt;',body['text'])
        self.assertIn('暂无',body['text'])
        db.close()

    def test_new_summary_obsoletes_old_and_urgent_bundles(self):
        db=connect(':memory:')
        queue_summary(db,self.report());queue_summary(db,self.report())
        self.assertEqual(db.execute("SELECT count(*) FROM alerts WHERE delivery='pending'").fetchone()[0],1)
        a,b=self.candidate(sell='b'),self.candidate(sell='c')
        events=update_alerts(db,[a,b],dict(self.cfg,confirm_rounds=1),self.now)
        bundle_events(db,events,p.top_tokens([a,b]))
        self.assertEqual(db.execute("SELECT count(*) FROM alerts WHERE delivery='pending'").fetchone()[0],1)
        self.assertEqual(db.execute("SELECT count(*) FROM alerts WHERE delivery='bundled'").fetchone()[0],1)
        db.close()

    def test_bundle_survives_one_path_disappearing(self):
        db=connect(':memory:');self.cfg['telegram']=True
        a,b=self.candidate(sell='b'),self.candidate(sell='c')
        events=update_alerts(db,[a,b],dict(self.cfg,confirm_rounds=1),self.now)
        bundle_events(db,events,p.top_tokens([a,b]))
        with patch.dict('os.environ',{'TELEGRAM_BOT_TOKEN':'token','TELEGRAM_CHAT_ID':'1'}), \
             patch('funding_arbi.spot_monitor.urlopen',side_effect=lambda *a,**k:io.BytesIO(b'{"ok":true}')) as send, \
             patch('funding_arbi.spot_monitor.time.sleep'):
            deliver_telegram(db,self.cfg,self.now,{b['key']:b})
        self.assertTrue(any('a&gt;c' in json.loads(call[0][0].data)['text'] for call in send.call_args_list))
        self.assertEqual(db.execute('SELECT delivery FROM alerts WHERE id=?',(events[0]['id'],)).fetchone()[0],'sent')
        db.close()

    def test_three_messages_keep_sections_separate_even_when_empty(self):
        report=self.report(p.top_tokens([self.candidate()]))
        report['assets']=[dict(venue='binance',status='ok',rows=[],valuation=dict(usdt='123.45'))]
        report['watchlist_top5']=p.watch_tokens([self.candidate('AI')],[])
        parts=list(alert_messages(dict(kind='summary',report=report)))
        self.assertEqual(len(parts),3)
        self.assertIn('1/3 账户价值',parts[0])
        self.assertIn('123.45',parts[0])
        self.assertNotIn('套利路径',parts[0])
        self.assertIn('2/3 已核验套利路径',parts[1])
        self.assertNotIn('其他关注',parts[1])
        self.assertIn('3/3 其他关注 Top 5',parts[2])
        self.assertNotIn('账户资产',parts[2])
        empty=list(alert_messages(dict(kind='summary',report=self.report())))
        self.assertEqual(len(empty),3)
        self.assertIn('暂无通过核验',empty[1])
        self.assertIn('暂无其他候选',empty[2])

    def test_message_styles_use_safe_html_and_colored_section_icons(self):
        report=self.report(p.top_tokens([self.candidate()]))
        parts=list(alert_messages(dict(kind='summary',report=report)))
        self.assertTrue(parts[0].startswith('🔵'))
        self.assertTrue(parts[1].startswith('🟢'))
        self.assertTrue(parts[2].startswith('🟡'))
        styled=telegram_html(parts[1])
        self.assertIn('<b>🟢',styled)
        self.assertIn('<b>💰 收益</b>',styled)
        self.assertIn('<b>🔗 网络与合约</b>',styled)
        self.assertIn('<pre>',styled)
        self.assertIn('<i>',styled)
        self.assertNotIn('<script>',telegram_html('title\n<script>&'))
        self.assertIn('&lt;script&gt;&amp;',telegram_html('title\n<script>&'))

    def test_token_titles_have_symbol_and_watch_subtitles_have_no_emoji(self):
        report=self.report()
        report['watchlist_top5']=p.watch_tokens([self.candidate('DIN')],[])
        parts=list(alert_messages(dict(kind='summary',report=report)))
        text=parts[2]
        self.assertIn('◆ 1. DIN · ETH',text)
        self.assertIn('候选路径',text)
        self.assertIn('未入选原因',text)
        self.assertNotIn('📍',text)
        self.assertNotIn('⚠️',text)
        styled=telegram_html(text)
        self.assertIn('<b>◆ 1. DIN · ETH</b>',styled)
        self.assertIn('<b>候选路径</b>',styled)
        self.assertIn('<b>未入选原因</b>',styled)

    def test_long_section_continues_under_its_own_heading(self):
        groups=p.top_tokens([self.candidate(sell='venue'+str(i)) for i in range(60)])
        parts=list(alert_messages(dict(kind='summary',report=self.report(groups))))
        self.assertGreater(len(parts),3)
        self.assertTrue(all(len(part)<=1800 for part in parts))
        self.assertTrue(all('2/3 已核验套利路径' in part for part in parts[1:-1]))
        self.assertIn('venue59','\n'.join(parts))

    def test_long_table_chunks_keep_all_paths(self):
        text=p.render(p.top_tokens([self.candidate(sell='venue'+str(i)) for i in range(60)]),'now')
        parts=list(p.chunks(text))
        self.assertGreater(len(parts),1)
        self.assertTrue(all(len(s)<=2800 for s in parts))
        self.assertIn('venue59','\n'.join(parts))


if __name__=='__main__': unittest.main()
