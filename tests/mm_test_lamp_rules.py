# -*- coding: utf-8 -*-
"""2026-12-15 用户交回的可编辑报灯规则表：说明表 / 判灯数据表 / 实际判灯 三向一致。

旧档位守门用例已按用户授权废弃；这里直接从 LAMP_RULE_TABLE 读档位做数据驱动校验。
"""
import re
import sys
import unittest
from html import unescape
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import monitor
import monitor_rules
import page_assets

LAMP_LEVEL = {'红灯': 'red', '黄灯': 'yellow', '白灯': 'gray',
              '仅文字': 'green', '无提示': 'green', '': 'green'}
GROUPS = ('position', 'focus', 'other')


def plain(text):
    return unescape(re.sub(r'<[^>]+>', '', text)).strip()


def table_rows(table=page_assets.LAMP_RULE_TABLE):
    """把规则表 20 个技术条件展开成 (side, high, low, 三列档位)。"""
    body = re.search(r'<tbody>(.*?)</tbody>', table, re.S).group(1)
    rows = []
    for source in re.findall(r'<tr\b[^>]*>(.*?)</tr>', body, re.S)[:20]:
        cells = re.findall(r'<td\b([^>]*)>(.*?)</td>', source, re.S)
        condition = plain(cells[0][1])
        n = int(re.search(r'RSI ([0-3])条', condition)[1])
        high = n if '超买' in condition else 0
        low = n if '超卖' in condition else 0
        side = '上轨' if '布林上轨' in condition else '下轨' if '布林下轨' in condition else None
        lamps = []
        for attrs, content in cells[1:]:
            span = re.search(r'\bcolspan="(\d+)"', attrs)
            lamps.extend([plain(content)] * (int(span[1]) if span else 1))
        assert len(lamps) == 3, condition
        rows.append((condition, (side, high, low), tuple(lamps)))
    assert len(rows) == 20
    return rows


class LampRuleConsistency(unittest.TestCase):
    def test_volume_header_and_tracking(self):
        from monitor_render import _volume_clock
        from monitor_snapshot import track_signals
        self.assertEqual(_volume_clock('盘中量比 3.3×（截至 10:02 ET）', '2026-12-15').strftime('%H:%M'), '23:02')
        self.assertEqual(_volume_clock('盘中量比 3.3×（截至 10:02 ET）', '2026-07-15').strftime('%H:%M'), '22:02')
        self.assertIsNone(_volume_clock('量比 3.3×', '2026-12-15'))
        config = {'holdings.json':'same'}
        prev = {'mode':'closed','target_trade_date':'2026-12-14','data_lag':{'fresh':True},
                'summary':{'total':1,'today_prices':1},'config_files':config}
        snap = {'mode':'manual_or_config','target_trade_date':'2026-12-15','config_files':config,
                'signal_members':{'vol_ratio':{'yellow':[{'symbol':'TEST','metric':'盘中量比 3.3×（截至 10:02 ET）'}]}}}
        track_signals(snap, prev, {'TEST'})
        self.assertEqual(snap['tracking']['TEST']['vol_ratio'], ['新增',1,'','yellow','未触发','盘中量比 3.3×'])
        prev['summary']['today_prices'] = 0
        track_signals(snap, prev, {'TEST'})
        self.assertFalse(snap['tracking'])

    def test_invalid_gap(self):
        from monitor_snapshot import indicator_gaps
        d={'group':'focus','rsi':{6:40,12:50,24:60},'track_touch':[102,98],'boll_up':104,'boll_dn':96}
        self.assertNotIn('tech',indicator_gaps(d,'2026-12-15'))
        self.assertIn('tech',indicator_gaps(dict(d,boll_dn=None),'2026-12-15'))

    def test_drawdown60(self):
        from monitor_rules import _drawdown60
        data={'dates':[f'{i:03d}' for i in range(61)],'highs':[200]+[100]*59+[140]}
        self.assertAlmostEqual(_drawdown60(data,100),-28.57142857)
        self.assertEqual(_drawdown60(data,140),0)
        self.assertIsNone(_drawdown60(dict(data,highs=[100]*59),100))

    def test_target_change_uses_prior_close(self):
        from monitor_snapshot import track_signals
        prev={}
        for day,mode,prices in [('14','closed',[100,None,50,60]),('15','manual_or_config',[105,80,50,60]),('15','closed',[105,80,50,60])]:
            details={str(i):{'target':{'kind':'consensus','price':p,'failed':day=='15' and i==3,'space':day} if p else None} for i,p in enumerate(prices)}
            snap={'mode':mode,'target_trade_date':'2026-12-'+day,'signal_members':{}}
            track_signals(snap,prev,details.keys(),details=details)
            self.assertEqual(snap['target_changes'],{} if day=='14' else {'0':['100.00','105.00','consensus'],'1':[None,'80.00','consensus']})
            prev=snap

    def test_retired_deviation_info_does_not_release(self):
        from monitor_snapshot import track_signals
        prior={'track_closes':{'2026-12-14':{'rows':{'TEST|ma_dev':['ma_dev','info','▲','','偏离 +20%',3]},'valid':['TEST']}}}
        snap={'mode':'closed','target_trade_date':'2026-12-15','signal_members':{}}
        track_signals(snap,prior,{'TEST'},details={'TEST':{'ma_dev_pct':'+10%'}})
        self.assertEqual(snap['tracking'],{})
        self.assertEqual(snap['track_closes']['2026-12-15']['rows'],{})

    def test_price_volume_stop_without_release(self):
        from monitor_snapshot import track_signals
        prev = {}
        for day,active in [('07',False),('08',True),('09',True),('10',False),('11',True)]:
            signals = {k:{'yellow':[{'symbol':'TEST'}]} for k in ('chg','vol_ratio')} if active else {}
            snap = {'mode':'closed','target_trade_date':'2026-12-'+day,'signal_members':signals}
            track_signals(snap,prev,{'TEST'})
            if active:
                for kind in ('chg','vol_ratio'):
                    self.assertEqual(snap['tracking']['TEST'][kind][:2],['持续',2] if day=='09' else ['新增',1])
            else:
                self.assertEqual(snap['tracking'],{})
            prev = snap

    def test_partial_release_keeps_other_signal(self):
        from monitor_snapshot import track_signals
        prev = {}
        member={'symbol':'TEST','direction':'下轨（超卖）','boll_rsi_hits':3,'rsi_hits':'RSI 3条 ↓超卖'}
        detail={'boll_dn':100,'rsi':{6:45},'track_hits':(0,0)}
        for day,kind,low in [('07','boll_rsi',101),('08','boll_rsi',101.5),('09','rsi',104),('10',None,105)]:
            snap={'mode':'closed','target_trade_date':'2026-12-'+day,'signal_members':{kind:{'red':[member]}} if kind else {}}
            detail.update(track_touch=(110,low),track_hits=(0,3 if kind else 0))
            track_signals(snap,prev,{'TEST'},details={'TEST':detail})
            if day=='09':
                self.assertEqual(snap['tracking']['TEST']['boll'],['解除',2,'red','','下轨▼ 1.50%','下轨▼ 4.00%','boll_rsi'])
                self.assertEqual(snap['tracking']['TEST']['rsi'][:2],['变动',3])
            prev=snap
        self.assertEqual(snap['tracking']['TEST'],{'rsi':['解除',3,'red','','超卖3条','超卖0条','rsi']})

    def test_combined_streak(self):
        from monitor_snapshot import track_signals
        from snapshot_store import migrate_ages, pack
        prev, archive = {}, {}
        for day, kind, level, expected in [('07','rsi','red',None), ('08','boll_rsi','red',['变动',2]),
                ('09','rsi','yellow',['降级',1]), ('10','rsi','yellow',['持续',2]), ('11','boll_rsi','red',['升级',1])]:
            member = {'symbol':'TEST','rsi_hits':'RSI 2条 ↓超卖','direction':'下轨（超卖）','boll_rsi_hits':3}
            snap = {'mode':'closed','target_trade_date':'2026-12-'+day,'signal_members':{kind:{level:[member]}}}
            track_signals(snap,prev,{'TEST'})
            if expected:
                self.assertEqual(snap['tracking']['TEST'][kind][:2],expected)
            archive[snap['target_trade_date']] = pack(snap)
            prev = snap
        prev.pop('track_age_version')
        for base in prev['track_closes'].values():
            base['rows']['TEST|tech'][5] = 5
        migrate_ages(prev,archive)
        self.assertEqual([b['rows']['TEST|tech'][5] for b in prev['track_closes'].values()],[2,1])

    def test_tracking_conditions(self):
        from monitor_snapshot import _track_transition
        def row(k, shape, fact):
            return [k, 'yellow', shape, fact, fact, 3]
        up, down = row('ma','▲','上穿200日均线、日内触及200日均线'), row('ma','▼','跌破200日均线')
        above, below = row('ma','▲','日内触及200日均线'), row('ma','▼','日内触及200日均线')
        for a,b in [(up,above),(down,below)]:
            self.assertEqual(_track_transition(a,b),'持续')
        for a,b in [(below,up),(above,down),(above,below)]:
            self.assertEqual(_track_transition(a,b),'变动')
        for a,b in [(up,down),(down,up)]:
            self.assertEqual(_track_transition(a,b),'反转')
        for k,left,right,expected in [('boll','盘中突破上轨','逼近上轨','持续'),
            ('boll','逼近下轨 还差0.2%','逼近下轨 还差0.5%','持续'),
            ('boll','逼近下轨','跌破下轨','变动'),('rsi','RSI 1条超卖','RSI 2条超卖','变动'),
            ('rsi','RSI 2条超买','RSI 2条超卖','反转'),('vol_ratio','','','持续'),
            ('chg','','','反转'),('ma_dev','','','反转'),('low52','','','持续')]:
            self.assertEqual(_track_transition(row(k,'▲',left),row(k,'▼',right)),expected)
        self.assertEqual(_track_transition(row('boll','▲','上轨'),row('rsi','▼','RSI 2条超卖')),'反转')

    def test_white_tracking_uses_signal_not_stock_level(self):
        from monitor_snapshot import track_signals
        white = {'symbol':'TEST', 'kind':'rsi', 'level':'green', 'rsi_n':1,
                 'rsi_side':'超卖', 'detail':'RSI 1条 ↓超卖'}
        yellow = {'rsi':{'yellow':[{'symbol':'TEST','rsi_hits':'RSI 2条 ↓超卖'}]}}
        prev = {}
        for day, level, expected in [('07','yellow',None), ('08','gray','降级'),
                                     ('09','gray','持续'), ('10','yellow','升级'),
                                     ('11','gray','降级'), ('14','none','解除')]:
            snap = {'mode':'closed','target_trade_date':'2026-12-'+day,
                    'text_only':[white] if level=='gray' else [],
                    'signal_members':yellow if level=='yellow' else {}}
            track_signals(snap, prev, {'TEST'})
            if expected:
                self.assertEqual(snap['tracking']['TEST']['rsi'][:2], [expected, 5 if day=='14' else 2 if day=='09' else 1])
            prev = snap

    def test_rules_table_matches_judgement_data(self):
        """说明表 20×3 格与判灯数据表逐格一致，三列合并表示同值。"""
        data = monitor_rules.TECH_LEVELS
        rows = table_rows()
        self.assertEqual(len(data), 20)
        self.assertEqual({key for _, key, _ in rows}, set(data))
        self.assertEqual([i for i, (_, _, lamps) in enumerate(rows, 1) if len(set(lamps)) == 1],
                         [3, 4, 7, 8, 14, 16])
        for condition, key, lamps in rows:
            with self.subTest(condition=condition):
                self.assertIn(key, data)
                self.assertEqual(data[key], tuple(LAMP_LEVEL[x] for x in lamps))

    def test_judgement_matches_rules_table(self):
        """实际判灯灯级逐格等于说明表档位。"""
        for condition, (side, high, low), lamps in table_rows():
            for col, group in enumerate(GROUPS):
                with self.subTest(condition=condition, group=group):
                    self.assertEqual(
                        monitor.classify_technical_facts(group, high, low, side)['level'],
                        LAMP_LEVEL[lamps[col]])

    def test_rendered_rules_keep_same_cells(self):
        """设置页说明与首页 inert 模板里的规则表档位不漂移。"""
        for markup in (page_assets.rules_body(monitor.S, monitor._rule_constants()),
                       page_assets.rules_template(monitor.S, monitor._rule_constants())):
            table = re.search(r'<table[^>]*id="rules-lamp-table"[^>]*>.*?</table>', markup, re.S)[0]
            self.assertEqual(table_rows(table), table_rows())

    def test_drawdown_alert_and_low52_panel(self):
        """回撤标红、统计清单同一门槛；低位不再写进个股描述，也不产生状态事件。"""
        from monitor_rules import drawdown_alert
        self.assertFalse(drawdown_alert(-30.0))
        self.assertTrue(drawdown_alert(-30.1))
        self.assertFalse(drawdown_alert(None))
        from unittest.mock import patch
        date = '2026-12-15'
        d = dict(symbol='DD', group='position', level='red', price=100,
                 data_date=date, signal_marks=[('low52', 'red')],
                 signals=['触及52周新低（距低点 +2.6%）'], low52=97.4, dist_low=2.6,
                 drawdown60=-31.2,
                 range52=dict(low=97.4, high=150, scope='52周', position=4.9,
                              **{'from': '2025-12-16', 'to': date}))
        with patch.object(monitor, 'TARGET_DATE', date):
            snap = monitor.build_snapshot({}, [d], {}, group_counts={})
        self.assertEqual(snap['drawdown_hits'][0]['dd60'], '-31.2%')
        card = monitor._signal_counts_card(snap)
        self.assertIn('高/低/撤', card)
        self.assertIn('撤 -31.2%', card)
        self.assertIn('低位 -2.6%', card)
        self.assertIn('／撤 -31.2%', card)
        rail = monitor._page_renderer._range52_row(d)
        self.assertIn('range52-lo low52-hit', rail)
        self.assertIn('dd-alert', rail)
        self.assertNotIn('52周低位价', monitor._page_renderer._signals_html(d))
        self.assertIn('60日回撤 所有分组', page_assets.rules_body(monitor.S, monitor._rule_constants()))

    def test_range52_ma_dot_and_dd_only_when_alert(self):
        """2026-12-18 用户：均线价品红点贴横条下方、区间外变贴边三角，「均 n」常驻；
        60 日回撤比例只在达标报灯时出现。"""
        date = '2026-12-15'
        base = dict(symbol='DD', group='position', level='red', price=100, data_date=date,
                    signal_marks=[], signals=[],
                    range52=dict(low=80, high=150, scope='52周', position=28.6,
                                 **{'from': '2025-12-16', 'to': date}))
        rail = monitor._page_renderer._range52_row(dict(base, drawdown60=-3.0,
            ma_settings={'ma_long': 200}, ma_values={'200': 100.0}))
        self.assertNotIn('aria-hidden="true">撤 ', rail)  # aria-label 里的「回撤」说明不算
        self.assertNotIn('dd-alert', rail)
        self.assertIn('class="range52-ma"', rail)
        self.assertIn('均 100.00', rail)
        hit = monitor._page_renderer._range52_row(dict(base, drawdown60=-31.2,
            ma_settings={'ma_long': 200}, ma_values={'200': 100.0}))
        self.assertIn('撤 <span class="dd-alert">-31.2%</span>', hit)
        self.assertIn('均 100.00', hit)
        outside = monitor._page_renderer._range52_row(dict(base, drawdown60=-3.0,
            ma_settings={'ma_long': 200}, ma_values={'200': 200.0}))
        self.assertIn('range52-ma out-hi', outside)
        self.assertIn('均 200.00', outside)
        below = monitor._page_renderer._range52_row(dict(base, drawdown60=-3.0,
            ma_settings={'ma_long': 200}, ma_values={'200': 50.0}))
        self.assertIn('range52-ma out-lo', below)
        self.assertIn('长均线价 50.00', below)
        self.assertIn('.range52-ma{', page_assets.PAGE_CSS)
        self.assertIn('.range52-ma.out-lo{border-right:4px solid var(--target-high);'
                      'transform:translateX(calc(-100% - 2px))}', page_assets.PAGE_CSS)
        # 2026-12-18 定稿：区间内圆点 5px；区间外改小三角，与成本黄三角同一竖线、放在其正下方。
        self.assertIn('width:5px;height:5px;border-radius:50%', page_assets.PAGE_CSS)
        self.assertIn('top:calc(100% + 3px);border-top:3.2px solid transparent', page_assets.PAGE_CSS)
        self.assertIn('border-top:4px solid transparent;border-bottom:4px solid transparent;'
                      'right:calc(100% + 1px);border-right:5px solid var(--lamp-yellow)', page_assets.PAGE_CSS)

    def test_high52_hits_join_the_panel(self):
        """持仓股贴近52周高点按同一门槛进「高/低/撤」清单，非持仓不进。"""
        from unittest.mock import patch
        date = '2026-12-15'
        d = dict(symbol='HI', group='position', level='green', price=149.0, data_date=date,
                 signal_marks=[], drawdown60=-12,
                 range52=dict(low=90, high=150, scope='52周', position=98.3,
                              **{'from': '2025-12-16', 'to': date}))
        with patch.object(monitor, 'S', {**monitor.S, 'near_52w_low_pct': 3}):
            snap = monitor.build_snapshot({}, [d], {}, group_counts={})
            self.assertEqual(snap['high52_hits'][0]['high52_gap'], '+0.7%')
            card = monitor._signal_counts_card(snap)
            self.assertIn('高/低/撤', card)
            self.assertIn('高位 +0.7%', card)
            self.assertIn('high52-group', card)
            self.assertIn('range52-hi high52-hit', monitor._page_renderer._range52_row(d))
            d['group'] = 'technology'
            self.assertFalse(monitor.build_snapshot({}, [d], {}, group_counts={})['high52_hits'])

    def test_high_low_dd_groups_and_filter_details(self):
        """统计清单按高位/低位/回撤分组，低位+回撤只进低位组并用／连写。"""
        import json
        from html import unescape as _unescape
        date = '2026-12-15'
        def row(sym, price, group, dd, marks):
            return dict(symbol=sym, group=group, level='red', price=price, data_date=date,
                        signal_marks=marks, drawdown60=dd, low52=97.4,
                        dist_low=(price / 97.4 - 1) * 100,
                        range52=dict(low=97.4, high=150, scope='52周', position=4.9,
                                     **{'from': '2025-12-16', 'to': date}))
        rows = [row('LOWDD', 100, 'position', -31.2, [('low52', 'red')]),
                row('HI', 149, 'position', -12, []),
                row('DD', 100, 'technology', -35, [])]
        snap = monitor.build_snapshot({}, rows, {}, group_counts={})
        card = monitor._signal_counts_card(snap)
        panel = card.split('low52-extra', 1)[1].split('</details>', 1)[0]
        for label, syms in (('高位', ['HI']), ('低位', ['LOWDD']), ('回撤', ['DD'])):
            block = re.search(r'<h5>.*?' + label + r' 1 只</h5><ul>(.*?)</ul>', panel, re.S)
            self.assertIsNotNone(block)
            self.assertEqual(re.findall(r'signal-member-symbol[^>]*>([^<]+)', block[1]), syms)
        self.assertIn('低位 -2.6%', panel)
        self.assertIn('／<span class="dd-word">撤 </span><span class="dd-value">-31.2%</span>', panel)
        data = json.loads(_unescape(re.search(r'data-filter="([^"]*)"', card)[1]))
        details = {x['s']: x['d'][0]['t'] for x in data['low52']['members']}
        self.assertEqual(details, {'HI': '高位 +0.7%', 'LOWDD': '低位 -2.6%／撤 -31.2%',
                                  'DD': '撤 -35.0%'})
        rail = monitor._page_renderer._range52_row(rows[0])
        self.assertIn('range52-gap">-2.6%', rail)  # 清单低位数字与价格条左端同源

    def test_data_only_covers_technical_combinations(self):
        """数据表只覆盖技术组合，不碰其它指标。"""
        for side, high, low in monitor_rules.TECH_LEVELS:
            self.assertIn(side, (None, '上轨', '下轨'))
            self.assertIsInstance(high, int)
            self.assertIsInstance(low, int)
            self.assertLessEqual(high + low, 3)


if __name__ == '__main__':
    unittest.main()
