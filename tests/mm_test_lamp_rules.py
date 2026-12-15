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


def table_rows():
    """把规则表 20 个技术条件展开成 (side, high, low, 三列档位)。"""
    body = re.search(r'<tbody>(.*?)</tbody>', page_assets.LAMP_RULE_TABLE, re.S).group(1)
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
    def test_rules_table_matches_judgement_data(self):
        """说明表 20×3 格与判灯数据表逐格一致（含用户清空的格）。"""
        data = monitor_rules.TECH_LEVELS
        self.assertEqual(len(data), 20)
        for condition, key, lamps in table_rows():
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
            for condition, _, lamps in table_rows():
                row = next(r for r in re.findall(r'<tr\b[^>]*>.*?</tr>', table, re.S)
                           if '<td' in r and plain(re.search(r'<td\b[^>]*>(.*?)</td>', r, re.S)[1]) == condition)
                cells = [(attrs, plain(text)) for attrs, text in
                         re.findall(r'<td\b([^>]*)>(.*?)</td>', row, re.S)]
                got = []
                for attrs, text in cells[1:]:
                    span = re.search(r'\bcolspan="(\d+)"', attrs)
                    got.extend([text] * (int(span[1]) if span else 1))
                with self.subTest(condition=condition):
                    self.assertEqual(tuple(got), lamps)

    def test_data_only_covers_technical_combinations(self):
        """数据表只覆盖技术组合，不碰其它指标。"""
        for side, high, low in monitor_rules.TECH_LEVELS:
            self.assertIn(side, (None, '上轨', '下轨'))
            self.assertIsInstance(high, int)
            self.assertIsInstance(low, int)
            self.assertLessEqual(high + low, 3)


if __name__ == '__main__':
    unittest.main()
