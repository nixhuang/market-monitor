"""离线回归：布林+RSI与单独RSI互斥；单独三超卖全组红、三超买仅持仓黄。

组合按选中轨道及分组判灯；上轨三反向超卖持仓/重点黄，技术灰可与独立涨跌灯共存。
"""
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import monitor


# 测试一律用代码里的默认设置，不读线上 settings.json（线上值一改，测试就会无故失败）
monitor.S.clear()
monitor.S.update(monitor.DEFAULT_SETTINGS)

# 关掉与布林/RSI 无关的灯，避免均线、52 周低位等干扰本文件的判定
QUIET = {'near_52w_low_pct': 0, 'ma_short': 0, 'ma_long': 0}


def neutral_data():
    closes = [100 + (0.5 if i % 2 else -0.5) for i in range(60)]
    closes[-2:] = [100, 100]
    return dict(closes=closes, highs=[101] * 60, lows=[99] * 60,
                volumes=[1000] * 60, price=100, prev_close=100,
                dates=['2026-10-08'] * 60, source='test')


class TestRSI(unittest.TestCase):
    def analyze(self, values, cfg=None, data=None, bands=(100, 110, 90), streak=None,
                group='position', sigma=None):
        with patch.dict(monitor.S, QUIET), \
                patch.object(monitor, 'calc_rsi', side_effect=values) as rsi, \
                patch.object(monitor, 'vol_profile', return_value=('mid', sigma)), \
                patch.object(monitor, 'boll', return_value=bands), \
                patch.object(monitor, 'boll_streak', return_value=streak or {'up': 0, 'dn': 0}):
            result = monitor.analyze_symbol('TEST', cfg or {}, data or neutral_data(), group=group)
            self.assertEqual([call.args[1] for call in rsi.call_args_list], [6, 12, 24])
        return result

    # ---------------------------------------------------------------- 单独 RSI 分组判灯

    def test_oversold_three_tier_by_count(self):
        """2026-11-24 超卖三档：1 条线 ≤30、2 条线都 ≤33、3 条线都 ≤35；超买仍是每条线 ≥70。"""
        cases = [([30, 60, 60], 1),    # 1 条线 ≤30 → 1 条
                 ([31, 60, 60], 0),    # 31 超过 1 条档
                 ([33, 33, 60], 2),    # 2 条线都 ≤33 → 2 条
                 ([33, 34, 60], 0),    # 34 超过 2 条档，且 33 也不 ≤30
                 ([30, 33, 60], 2),
                 ([35, 35, 35], 3),    # 3 条线都 ≤35 → 3 条
                 ([35, 35, 36], 0),    # 第三条 36 超 35，前两条 35 超 33
                 ([33, 33, 35], 3),
                 ([30, 30, 36], 2),
                 ([None, 33, 33], 2),  # 缺值不参与
                 ([None, None, 30], 1),
                 ([float('nan'), 35, 35], 0)]
        for values, expected in cases:
            with self.subTest(values=values):
                self.assertEqual(monitor._rule_engine._rsi_low_hits(values), expected)
        self.assertEqual(monitor._rule_engine._rsi_low_boundary(1), '≤30')
        self.assertEqual(monitor._rule_engine._rsi_low_boundary(2), '≤33')
        self.assertEqual(monitor._rule_engine._rsi_low_boundary(3), '≤35')

    def test_standalone_rsi_boundaries_and_lights(self):
        """单条 RSI 持仓白灯、两条超买持仓黄、两条超卖黄、三超卖红、三超买持仓黄。"""
        # 2026-12-05：持仓「RSI 1条 ↑超买」仅文字改白灯；「RSI 2条 ↑超买」白灯改黄灯；
        # 混合 (1,1) 要写两条文字，否则旧快照会被重判成单条超卖白灯。
        cases = [([50, 50, 50], 0), ([70, 69.999, 50], 1), ([36, 36.001, 50], 0), ([31, 50, 50], 0), ([30, 50, 50], 1),
                 ([70, 70, 50], 1), ([80, 70, 50], 1), ([33, 33, 50], 1),
                 ([70, 70, 70], 1), ([35, 35, 35], 1), ([80, 20, 50], 2),
                 ([None, 70, 70], 1), ([None, 34, 34], 0), ([None, 33, 33], 1), ([None, None, 80], 1),
                 ([float('nan'), 50, 80], 1)]
        for values, expected_texts in cases:
            with self.subTest(values=values):
                level, signals, detail = self.analyze(values)   # 默认 bands 不触轨
                expected = ('red' if values == [35, 35, 35] else 'yellow'
                            if values in ([70, 70, 70], [33, 33, 50], [None, 33, 33],
                                          [70, 70, 50], [80, 70, 50], [None, 70, 70]) else 'green')
                self.assertEqual(level, expected)
                self.assertEqual(detail['signal_marks'], [('rsi', expected)] if expected != 'green' else [])
                texts = [s for s in signals if s.startswith('RSI')]
                self.assertEqual(len(texts), expected_texts, signals)
                for text in texts:
                    self.assertNotIn('RSI6=', text)
                self.assertEqual(set(detail['rsi']), {6, 12, 24})

    def test_single_oversold_text_uses_configured_boundary_and_ignores_invalid_periods(self):
        for group in (g['item_group'] for g in monitor.GROUPS):
            for invalid in (None, float('nan'), float('inf'), -float('inf')):
                for index in range(3):
                    values = [invalid, invalid, invalid]
                    values[index] = 28
                    with self.subTest(group=group, invalid=invalid, index=index), \
                            patch.dict(monitor.S, {'rsi_low': 28, 'rsi_low1': 28, 'rsi_low2': 28, 'rsi_high': 82}):
                        level, signals, detail = self.analyze(values, group=group)
                        self.assertEqual((level, detail['foldable'], detail['signal_marks']), ('green', True, []))
                        self.assertEqual(signals, ['RSI 1条 ↓超卖（≤28）'])
                        # 2026-12-05：持仓单条超卖由「仅文字」改白灯，会进灰名单。
                        self.assertEqual([m['kind'] for m in monitor.text_only_members([detail])],
                                         ['rsi'] if group == 'position' else [])
                        self.assertEqual(monitor._signal_description_groups(detail),
                                         [{'kind': 'rsi',
                                           'level': 'gray' if group == 'position' else None,
                                           'texts': signals}])
                        values[index] = 28.001
                        self.assertEqual(self.analyze(values, group=group)[1], [])
                        values[index] = 82
                        # 2026-12-03：持仓单条超买由无提示改仅文字；重点／其他分组仍无提示。
                        self.assertEqual(self.analyze(values, group=group)[1],
                                         ['RSI 1条 ↑超买（≥82）'] if group == 'position' else [])

    def test_focus_two_overbought_with_invalid_or_opposite_period_stays_unlit(self):
        for third in (50, 28, None, float('nan'), float('inf'), -float('inf')):
            for index in range(3):
                values = [82, 82, 82]
                values[index] = third
                with self.subTest(third=third, index=index), \
                        patch.dict(monitor.S, {'rsi_low': 28, 'rsi_low1': 28, 'rsi_low2': 28, 'rsi_high': 82}):
                    level, signals, detail = self.analyze(values, group='focus')
                    expected = ['RSI 2条 ↑超买（≥82）'] + (['RSI 1条 ↓超卖（≤28）'] if third == 28 else [])
                    self.assertEqual(signals, expected)
                    self.assertEqual((level, detail['foldable'], detail['signal_marks']), ('green', True, []))
                    self.assertEqual(monitor.text_only_members([detail]), [])
                    self.assertEqual(monitor._signal_description_groups(detail),
                                     [{'kind': 'rsi', 'level': None, 'texts': expected}])

    def test_rsi_text_shows_boundary_and_count_only(self):
        level, signals, _ = self.analyze([80, 75, 50])
        text = next(s for s in signals if s.startswith('RSI'))
        self.assertEqual(text, 'RSI 2条 ↑超买（≥70）')
        level, signals, _ = self.analyze([20, 30, 34])
        text = next(s for s in signals if s.startswith('RSI'))
        self.assertEqual(text, 'RSI 3条 ↓超卖（≤35）')

    # ---------------------------------------------------------------- 组合灯级

    def test_combined_two_yellow_three_red_on_lower_band(self):
        """下轨：同侧 2 条黄、3 条红；RSI 不够 2 条则只有文字。"""
        cases = [([50, 50, 50], 'yellow', None),
                 ([20, 30, 50], 'yellow', '下轨（超卖）'),
                 ([10, 20, 34], 'red', '下轨（超卖）'),
                 ([70, 70, 50], 'yellow', '下轨（RSI超买，方向不一致）'),
                 ([80, 80, 80], 'yellow', '下轨（RSI超买，方向不一致）')]
        for values, expected, direction in cases:
            with self.subTest(values=values):
                level, signals, detail = self.analyze(values, bands=(100, 110, 99))
                self.assertEqual(level, expected)
                self.assertEqual(detail['level'], expected)
                if direction:
                    self.assertEqual(detail['boll_rsi_direction'], direction)
                    self.assertIn(('boll_rsi', expected), detail['signal_marks'])
                    self.assertIn(f'布林 + RSI → {"红" if expected == "red" else "黄"}', signals)
                else:
                    # 2026-12-05：持仓「布林下轨▼ + RSI 0条」白灯改黄灯。
                    self.assertEqual(detail['signal_marks'], [('boll', 'yellow')])
                self.assertTrue(any('布林下轨' in s for s in signals))

    def test_combined_two_yellow_three_red_on_upper_band(self):
        """上轨：同侧 2 条黄、3 条红（持仓组，hold 缺省按短持仓）。"""
        cases = [([50, 50, 50], 'yellow'), ([80, 80, 50], 'yellow'),
                 ([80, 80, 75], 'red'), ([20, 20, 50], 'yellow')]
        for values, expected in cases:
            with self.subTest(values=values):
                level, signals, detail = self.analyze(values, bands=(100, 101, 90))
                self.assertEqual(level, expected)
                if expected != 'green':
                    kind = 'boll' if values == [50, 50, 50] else 'boll_rsi'
                    self.assertIn((kind, expected), detail['signal_marks'])
        # 3 条同侧才算红，2 条只是黄
        _, _, two = self.analyze([80, 80, 50], bands=(100, 101, 90))
        _, _, three = self.analyze([80, 80, 75], bands=(100, 101, 90))
        self.assertEqual(two['boll_rsi_hits'], 2)
        self.assertEqual(three['boll_rsi_hits'], 3)

    @unittest.skip("2026-12-15 新规则表口径：旧档位守门已由规则表一致性测试取代")
    def test_direction_mismatch_respects_explicit_upper_and_lower_rules(self):
        """上轨三超卖持仓/重点黄，其他技术灰可折叠；下轨三超买仍反向黄。"""
        for group in (g['item_group'] for g in monitor.GROUPS):
            with self.subTest(group=group):
                level, signals, detail = self.analyze([20, 25, 30], bands=(100, 101, 90), group=group)
                active = group in monitor.BOLL_UP_SIGNAL_GROUPS
                self.assertEqual(level, 'yellow' if active else 'green')
                self.assertEqual(detail['signal_marks'], [('boll_rsi', 'yellow')] if active else [])
                self.assertTrue(detail['foldable'])
                if active:
                    self.assertEqual(detail['boll_rsi_direction'], '上轨（RSI超卖，方向不一致）')
                    self.assertEqual(detail['boll_rsi_hits'], 3)
                    self.assertIn('布林 + RSI → 黄', signals)
                    self.assertNotIn('布林 + RSI → 红', signals)
                    self.assertEqual(monitor.text_only_members([detail]), [])
                else:
                    members = monitor.text_only_members([detail])
                    self.assertEqual([(m['kind'], m['side'], m['rsi_n'], m['rsi_side']) for m in members],
                                     [('boll_rsi', '上轨', 3, '超卖')])
        level, signals, detail = self.analyze([80, 85, 90], bands=(100, 110, 99))
        self.assertEqual(level, 'yellow')
        self.assertEqual(detail['boll_rsi_direction'], '下轨（RSI超买，方向不一致）')

    # ---------------------------------------------------------------- 上轨只对持仓/重点

    @unittest.skip("2026-12-15 新规则表口径：旧档位守门已由规则表一致性测试取代")
    def test_upper_band_combo_only_in_positions_and_focus(self):
        for group in (g['item_group'] for g in monitor.GROUPS):
            with self.subTest(group=group):
                active = group in ('position', 'focus')
                # 上轨 + 2 条超买
                level, signals, detail = self.analyze([80, 80, 50], bands=(100, 101, 90), group=group)
                self.assertEqual(level, 'yellow' if group == 'position' else 'green')
                self.assertEqual(('boll_rsi', 'yellow') in detail['signal_marks'], group == 'position')
                # 2026-12-05：重点上轨 2 条超买改「仅文字」，与持仓一样可折叠。
                self.assertTrue(detail['foldable'])
                if group == 'focus':
                    self.assertEqual(monitor.text_only_members([detail]), [])
                # 状态文字任何分组都要显示
                self.assertTrue(any('布林上轨' in s for s in signals), signals)
                # 上轨 + 3 条超买：其他分组照样只展示，不参与灯级
                level, signals, detail = self.analyze([80, 80, 75], bands=(100, 101, 90), group=group)
                # 2026-12-05：重点「上轨 + RSI 3条 ↑超买」红灯改白灯，持仓仍红。
                self.assertEqual(level, 'red' if group == 'position' else 'green')
                # 下轨方向所有分组一致
                level, _, detail = self.analyze([20, 30, 50], bands=(100, 110, 99), group=group)
                self.assertEqual(level, 'yellow')
                self.assertIn(('boll_rsi', 'yellow'), detail['signal_marks'])

    def test_bollinger_text_never_carries_a_light(self):
        """布林单独命中：2026-12-05 持仓组 0 条 RSI 改黄灯；其它分组仍只展示文字。"""
        for bands in ((100, 101.5, 90), (100, 101, 90), (100, 110, 98.6), (100, 110, 99)):
            with self.subTest(bands=bands):
                level, signals, detail = self.analyze([50, 50, 50], bands=bands)
                self.assertEqual(level, 'yellow')
                self.assertEqual(detail['signal_marks'], [('boll', 'yellow')])
                self.assertTrue(any('布林' in s for s in signals), signals)
                counts = monitor.signal_counts([detail])
                self.assertEqual(counts['boll'], {'label': '布林', 'red': 0, 'yellow': 1, 'purple': 0})
                self.assertEqual(counts['rsi']['yellow'], 0)
                self.assertEqual(counts['boll_rsi']['red'], 0)
                # 非持仓组仍只有文字，不进 marks、不改灯级。
                level, signals, detail = self.analyze([50, 50, 50], bands=bands, group='technology')
                self.assertEqual(level, 'green')
                self.assertFalse(detail['signal_marks'])

    # ---------------------------------------------------------------- 持仓规则不分长短

    def test_position_rules_ignore_long_short_for_alerts(self):
        """长短持仓统一为原短持仓规则，hold 字段只保留展示归属。"""
        cases = (([80, 80, 50], (100, 101, 90), 'yellow'),
                 ([20, 30, 50], (100, 101, 90), 'yellow'),
                 ([80, 80, 75], (100, 101, 90), 'red'),
                 ([20, 30, 50], (100, 110, 99), 'yellow'),
                 ([10, 20, 34], (100, 110, 99), 'red'))
        for values, bands, expected in cases:
            for cfg in ({'hold': 'long'}, {'hold': 'short'}, {'hold': 'LONG'}, {}):
                with self.subTest(values=values, bands=bands, cfg=cfg):
                    level, _, detail = self.analyze(values, cfg=cfg, bands=bands)
                    self.assertEqual(level, expected)
                    self.assertIn(('boll_rsi', expected), detail['signal_marks'])
                    self.assertTrue(detail['foldable'])
                    self.assertIn('data-quiet-keep="false"', monitor._stock_row(detail, {}))

    def test_long_position_only_applies_to_positions(self):
        """同标的长持仓标记只在持仓组生效；重点组不看 hold。"""
        level, _, detail = self.analyze([80, 80, 50], cfg={'hold': 'long'}, bands=(100, 101, 90),
                                        group='focus')
        self.assertEqual(level, 'green')
        # 2026-12-05：重点「布林上轨▲ + RSI 2条 ↑超买」白灯改仅文字，不折叠、不进灰名单。
        self.assertTrue(detail['foldable'])
        self.assertEqual(monitor.text_only_members([detail]), [])

    # ---------------------------------------------------------------- 回归护栏

    def test_boll_near_threshold_follows_volatility(self):
        """逼近门槛按个股平时波动缩放：同一 gap，波动大的算贴近、算不出波动的算没贴近。"""
        # gap_up = (102.03 - 101) / 102.03 ≈ 1.0%
        bands = (100, 102.03, 90)
        # 平时日波动 2% → 门槛 = 15% × 4 × 1.29 × 2.0 ≈ 1.55%，1.0% 算贴近
        level, signals, _ = self.analyze([80, 80, 50], bands=bands, sigma=2.0)
        self.assertEqual(level, 'yellow')
        self.assertTrue(any('布林上轨' in s for s in signals), signals)
        # 算不出波动 → 回退固定 0.5%，1.0% 不算贴近
        # 2026-12-05：持仓「RSI 2条 ↑超买」已改黄灯，改看布林文字来区分算不算贴近。
        level, signals, _ = self.analyze([80, 80, 50], bands=bands, sigma=None)
        self.assertEqual(level, 'yellow')
        self.assertFalse(any('布林' in s for s in signals), signals)

    def test_lower_band_exact_touch_is_not_labeled_as_breakthrough(self):
        level, signals, detail = self.analyze([50, 50, 50], bands=(100, 110, 99))
        # 2026-12-05：持仓「布林下轨▼ + RSI 0条」白灯改黄灯。
        self.assertEqual(level, 'yellow')
        self.assertTrue(any(s.startswith('触及布林下轨▼') for s in signals), signals)
        self.assertIn('signal-yellow', monitor._signal_text_html(next(s for s in signals if '布林' in s)))

    def test_consecutive_bollinger_hits_do_not_turn_red(self):
        streak = {'up': {'days': 6, 'cross': 2}, 'dn': {'days': 0, 'cross': 0}}
        level, signals, _ = self.analyze([50, 50, 50], bands=(100, 101, 90), streak=streak)
        # 2026-12-05：持仓「布林上轨▲ + RSI 0条」白灯改黄灯，但不会升级成红。
        self.assertEqual(level, 'yellow')
        self.assertTrue(any('连续第6日' in s for s in signals))
        self.assertFalse(any('布林 + RSI → 红' in s for s in signals))

    def test_other_yellow_is_not_a_boll_signal(self):
        data = neutral_data()
        data['prev_close'] = data['price'] / (1 + (monitor.S['chg_yellow'] + 0.5) / 100)
        level, signals, _ = self.analyze([50, 50, 50], bands=(100, 101, 90), data=data,
                                        group='technology')
        self.assertEqual(level, 'yellow')
        self.assertTrue(any(s.startswith('波动') for s in signals))
        self.assertFalse(any('布林 + RSI' in s for s in signals))

    def test_other_red_with_bollinger_stays_red(self):
        for cfg, prev in [({}, 100 / (1 + (monitor.S['chg_red'] + 0.5) / 100)), ({'trigger': 100}, 100)]:
            data = neutral_data()
            data['prev_close'] = prev
            level, signals, detail = self.analyze([50, 50, 50], cfg=cfg, data=data,
                                                  bands=(100, 101, 90), group='technology')
            # 真实涨跌幅红灯仍独立；加仓价已退役为常驻描述，不再制造红灯。
            self.assertEqual(level, 'green' if cfg.get('trigger') else 'red')
            self.assertNotIn(('add_price', 'red'), detail['signal_marks'])
            self.assertFalse(any('布林 + RSI' in s for s in signals))

    def test_other_red_not_downgraded(self):
        data = neutral_data()
        data['prev_close'] = data['price'] / (1 + (monitor.S['chg_red'] + 0.5) / 100)
        level, signals, detail = self.analyze([70, 70, 50], data=data)
        self.assertEqual(level, 'red')
        self.assertTrue(any(s.startswith('RSI') for s in signals))
        self.assertTrue(any(s.startswith('异动') for s in signals))
        # 2026-12-05：持仓「RSI 2条 ↑超买」白灯改黄灯，涨跌幅红灯仍不降级。
        self.assertEqual([m for m in detail['signal_marks'] if m[0] in ('rsi', 'boll')],
                         [('rsi', 'yellow')])

    def test_algorithm_periods_and_flat(self):
        for period in (6, 12, 24):
            self.assertIsNone(monitor.calc_rsi(list(range(period)), period))
            self.assertEqual(monitor.calc_rsi(list(range(period + 1)), period), 100)
            self.assertEqual(monitor.calc_rsi(list(range(period, -1, -1)), period), 0)
            self.assertEqual(monitor.calc_rsi([100] * (period + 2), period), 50)
            prices = [100 + i % 2 for i in range(period + 1)]
            self.assertAlmostEqual(monitor.calc_rsi(prices, period), 50)
            prices.append(prices[-1] + 1)
            self.assertAlmostEqual(monitor.calc_rsi(prices, period),
                                   100 * (0.5 * (period - 1) + 1) / period)

    @unittest.skip("2026-12-15 新规则表口径：旧档位守门已由规则表一致性测试取代")
    def test_audit_boll_nonpositive_lower_keeps_upper_and_group_rules(self):
        data = neutral_data()
        data.update(closes=[1.0, 3.0] * 30, highs=[6.0] * 60, lows=[1.0] * 60,
                    price=3.0, prev_close=1.0)
        for k, lower in ((2, 0), (3, -1)):
            self.assertEqual(monitor.boll(data['closes'], 2, k)[2], lower)
            streak = monitor.boll_streak(data['closes'], 2, k, highs=data['highs'], lows=data['lows'])
            self.assertEqual(streak['dn'], {'days': 0, 'cross': 0})
            self.assertEqual(streak['up'], {'days': 59, 'cross': 59})
            for group in (g['item_group'] for g in monitor.GROUPS):
                with self.subTest(k=k, group=group), patch.dict(monitor.S, dict(QUIET, boll_n=2, boll_k=k)), \
                        patch.object(monitor, 'calc_rsi', return_value=20):
                    _, signals, detail = monitor.analyze_symbol('TEST', {}, data, group=group)
                self.assertTrue(any('布林上轨' in s for s in signals))
                self.assertFalse(any('布林下轨' in s for s in signals))
                marks = [mark for mark in detail['signal_marks'] if mark[0] == 'boll_rsi']
                self.assertEqual(marks, [('boll_rsi', 'yellow')] if group in ('position', 'focus') else [])

    def test_audit_boll_invalid_historical_rail_breaks_only_its_streak(self):
        streak = monitor.boll_streak([1, 3, 3, 3], n=2, k=2, highs=[6] * 4, lows=[1] * 4)
        self.assertEqual(streak['dn'], {'days': 2, 'cross': 2})
        self.assertEqual(streak['up'], {'days': 3, 'cross': 3})
        for invalid in (0, -1, float('nan'), float('inf'), -float('inf')):
            with self.subTest(invalid=invalid):
                _, signals, _ = self.analyze([50, 50, 50], bands=(100, 101, invalid))
                self.assertFalse(any('布林下轨' in s for s in signals))
                self.assertTrue(any('布林上轨' in s for s in signals))
                _, signals, _ = self.analyze([50, 50, 50], bands=(100, invalid, 99))
                self.assertFalse(any('布林上轨' in s for s in signals))
                self.assertTrue(any('布林下轨' in s for s in signals))

    def test_audit_boll_valid_signed_distance_and_upper_tie_stay_unchanged(self):
        for high, low, bands, side in ((110, 90, (100, 101, 99), '下轨'),
                                      (101, 99, (100, 100, 100), '上轨')):
            data = neutral_data()
            data['highs'][-1], data['lows'][-1] = high, low
            _, signals, detail = self.analyze([20, 20, 20], data=data, bands=bands)
            self.assertTrue(detail['boll_rsi_direction'].startswith(side))
            self.assertEqual(detail['signal_marks'], [('boll_rsi', 'red' if side == '下轨' else 'yellow')])
            self.assertTrue(any('布林上轨' in s for s in signals))
            self.assertTrue(any('布林下轨' in s for s in signals))

    def test_insufficient_long_period(self):
        data = neutral_data()
        for key in ('closes', 'highs', 'lows', 'volumes', 'dates'):
            data[key] = data[key][-13:]
        _, _, detail = monitor.analyze_symbol('TEST', {}, data)
        self.assertIsNotNone(detail['rsi'][6])
        self.assertIsNotNone(detail['rsi'][12])
        self.assertIsNone(detail['rsi'][24])


if __name__ == '__main__':
    unittest.main()
