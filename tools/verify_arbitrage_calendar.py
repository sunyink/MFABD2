"""内置日期表与出售安排：表本身完整、名字和卡带都认得、几天实扫对得上；去哪张、按什么顺序走。

倍率规则和 62 天全量核对只在 MFABD2-priv/tools/arbitrage_calendar，这里只抽几天实扫当样本。

运行：python -B tools/verify_arbitrage_calendar.py -v
"""

from datetime import date, timedelta
import json
from pathlib import Path
import re
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))

from arbitrage import arbitrage_calendar as calendar, arbitrage_catalog as catalog, arbitrage_market as market
from arbitrage import arbitrage_sale_plan as plan
from utils.name_i18n import canon

# 实扫过的几天：那天价目表上写着最高价的商品 → (卡带, 倍率)。价目表每样只列一张卡带，日期表可以更多。
SCANNED = {
    "2026-12-17": {
        "水果冰沙": ("剧情游戏卡5", 120), "凯洛养身汤": ("角色游戏卡13", 120), "米": ("剧情游戏卡5", 120), "泰瑞丝派": ("角色游戏卡1", 120),
        "土豆": ("剧情游戏卡16", 120), "小麦": ("剧情游戏卡5", 117)},
    "2026-12-25": {
        "透明沙拉": ("角色游戏卡13", 120), "鸡蛋": ("角色游戏卡1", 120), "蘑菇": ("剧情游戏卡5", 120), "巧克力面包": ("角色游戏卡13", 120),
        "流浪美食家烤肉": ("剧情游戏卡19", 120), "豆子": ("剧情游戏卡14", 118), "米": ("剧情游戏卡11", 118), "香草": ("剧情游戏卡16", 118),
        "小麦": ("剧情游戏卡1", 118)},
}


class CalendarTests(unittest.TestCase):
    def test_every_day_name_and_card_is_known(self):
        data = calendar.load()
        days, at = [], date(2028, 1, 1)
        while at.year == 2028:
            days.append(f"{at:%m-%d}")
            at += timedelta(days=1)
        self.assertEqual(list(data["days"]), days)
        shorts = {key.partition(":")[0] for key in catalog.card_keys()}
        for name, base in data["base_prices"].items():
            self.assertEqual(canon(name), name)
            self.assertIsInstance(base, int)
        for day, table in data["days"].items():
            for name, counters in table.items():
                self.assertIn(name, data["base_prices"])
                self.assertTrue(counters and counters.keys() <= shorts, (day, name))
                best = data["base_prices"][name] * 120 // 100
                self.assertTrue(all(data["base_prices"][name] * rate // 100 == best for rate in counters.values()), (day, name))

    def test_each_item_peaks_once_a_month(self):
        # 每样每个月有一天、一张卡带是 120%；大月小月缺那一天的除外（29～31 号）
        for name in calendar.load()["base_prices"]:
            hits = {}
            for day, table in calendar.load()["days"].items():
                for card, rate in table.get(name, {}).items():
                    if rate == 120:
                        hits.setdefault(day[:2], []).append((day[3:], card))
            self.assertEqual(len({row for rows in hits.values() for row in rows}), 1, name)
            self.assertTrue(all(len(rows) == 1 for rows in hits.values()), name)

    def test_peak_prices_match_the_replenish_reference(self):
        # 补买按最高单价算利润：两份数据调价时要一起改
        data = json.loads((ROOT / "agent/data/arbitrage_replenish.json").read_text(encoding="utf-8"))
        reference = {name: row["peak_reference"] for part in ("recipes", "materials") for name, row in data[part].items()}
        self.assertEqual({name: calendar.peak_price(name) for name in calendar.load()["base_prices"]}, reference)

    def test_scanned_days_agree(self):
        for day, rows in SCANNED.items():
            peaks = calendar.peaks(day)
            for name, (card, rate) in rows.items():
                with self.subTest(day=day, name=name):
                    self.assertIn((card, rate), peaks[name])

    def test_market_has_the_shape_sale_and_replenish_read(self):
        table = calendar.market("2026-12-27")
        self.assertEqual((table["day"], table["complete"], table["source"]), ("2026-12-27", True, "calendar"))
        rows = {row["name"]: row for row in table["items"]}
        self.assertEqual(len(rows), 119)
        self.assertEqual(rows["小麦"], {"name": "小麦", "peak_price": 7, "is_max_price": True,
                                       "counters": [("剧情游戏卡1", 117), ("剧情游戏卡10", 118)],
                                       "target_cartridge": "剧情游戏卡1", "current_rate": 117})
        self.assertEqual(rows["盐"], {"name": "盐", "peak_price": calendar.peak_price("盐"), "is_max_price": False})

    def test_switch_decides_where_the_market_comes_from(self):
        def context(enabled):
            return NS(get_node_data=lambda name: {"enabled": enabled, "max_hit": 1})

        with patch.object(market.store, "get_market_snapshot", return_value=None) as saved:
            self.assertEqual(market.today(context(False), "2026-12-27")["source"], "calendar")
            saved.assert_not_called()
            self.assertIsNone(market.today(context(True), "2026-12-27"))
        pipe = json.loads((ROOT / "assets/resource/base/pipeline/Arbitrage.json").read_text(encoding="utf-8"))
        self.assertFalse(pipe[market.SCAN_NODE]["enabled"])
        option = json.loads((ROOT / "assets/tasks/Arbitrage.json").read_text(encoding="utf-8"))["option"]["实扫价目表"]
        self.assertEqual(option["default_case"], "No")
        self.assertEqual({case["name"]: case["pipeline_override"] for case in option["cases"]},
                         {"Yes": {market.SCAN_NODE: {"enabled": True}}, "No": {market.SCAN_NODE: {"enabled": False}}})


def target(name, *cards):
    return {"name": name, "reserve": 0, "counters": [(card, 120) for card in cards]}


class SalePlanTests(unittest.TestCase):
    def route(self, targets, locked=(), at=None):
        left, stops = list(targets), []
        while (stop := plan.next_stop(left, frozenset(locked), at)) is not None:
            row, card, _, onward = stop
            stops.append((row["name"], card, onward))
            left.remove(row)
            at = catalog.card_index(card)
        return stops, [row["name"] for row in left]

    def test_cards_are_visited_from_top_to_bottom(self):
        stops, left = self.route([target("甲", "角色游戏卡13"), target("乙", "剧情游戏卡19"), target("丙", "角色游戏卡1"),
                                  target("丁", "剧情游戏卡2")])
        self.assertEqual(stops, [("丁", "剧情游戏卡2", False), ("乙", "剧情游戏卡19", True), ("丙", "角色游戏卡1", True),
                                 ("甲", "角色游戏卡13", True)])
        self.assertEqual(left, [])

    def test_flexible_items_join_cards_already_on_the_way(self):
        chosen = plan.assign([target("甲", "剧情游戏卡1", "剧情游戏卡9"), target("乙", "剧情游戏卡9")])
        self.assertEqual(chosen["甲"][0], "剧情游戏卡9")
        # 都能选时挑能顺带最多的一张；一样多就挑靠上的
        chosen = plan.assign([target("甲", "剧情游戏卡1", "剧情游戏卡9"), target("乙", "剧情游戏卡9", "剧情游戏卡12")])
        self.assertEqual({card for card, _ in chosen.values()}, {"剧情游戏卡9"})
        self.assertEqual(plan.assign([target("甲", "剧情游戏卡9", "剧情游戏卡3")])["甲"][0], "剧情游戏卡3")

    def test_locked_cards_are_avoided_or_left_over(self):
        targets = [target("甲", "剧情游戏卡17", "角色游戏卡4"), target("乙", "剧情游戏卡17")]
        stops, left = self.route(targets, locked={"剧情游戏卡17"})
        self.assertEqual(stops, [("甲", "角色游戏卡4", False)])
        self.assertEqual(left, ["乙"])
        self.assertIsNone(plan.next_stop([], frozenset(), None))

    def test_going_back_up_starts_from_the_top(self):
        self.assertFalse(plan.next_stop([target("甲", "剧情游戏卡3")], at=catalog.card_index("剧情游戏卡9"))[3])
        self.assertTrue(plan.next_stop([target("甲", "剧情游戏卡9")], at=catalog.card_index("剧情游戏卡9"))[3])

    def test_scanned_traditional_titles_keep_their_place(self):
        self.assertEqual(catalog.card_index("故事遊戲卡帶14"), catalog.card_index("剧情游戏卡14"))
        self.assertEqual(catalog.card_index("活动游戏卡5"), catalog.card_index("角色游戏卡16"))
        self.assertGreater(catalog.card_index("读不出"), catalog.card_index("角色游戏卡17"))
        self.assertTrue(re.fullmatch(r"[SRE]\d+:.+", catalog.card_keys()[0]))


if __name__ == "__main__":
    unittest.main()
