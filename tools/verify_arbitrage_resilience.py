"""套利「失败只影响那一样」：真实内核、真实节点链，配一家内存里的商店，不连游戏。

12-25 ADB 那轮：⑤ 卖小麦要去剧情游戏卡1，卡带列表差 24 像素没到顶也算到顶，第一张卡的标题被切掉，
一路滑到底没找到，主控随即停掉整轮，后面几样都没卖。这里逐条重演这类失败，断言其余商品和后面的阶段照跑。

替换掉的只有画面判据（按店里的状态答「认到／没认到」）和选量、金币读数；节点怎么走、限次、锚点、
退栈、出售主控与批次记账都是真的。

运行：python -B tools/verify_arbitrage_resilience.py -v
"""

from contextlib import ExitStack
from copy import deepcopy
from itertools import chain, repeat
import json
from pathlib import Path
import re
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import numpy as np
from maa.controller import CustomController
from maa.custom_action import CustomAction
from maa.custom_recognition import CustomRecognition
from maa.library import Library
from maa.resource import Resource
from maa.tasker import Tasker
from maa.toolkit import Toolkit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
Library.version()
from maa.agent.agent_server import AgentServer

with patch.object(AgentServer, "custom_action", return_value=lambda cls: cls), \
     patch.object(AgentServer, "custom_recognition", return_value=lambda cls: cls), \
     patch.object(AgentServer, "context_sink", return_value=lambda cls: cls), \
     patch.object(AgentServer, "tasker_sink", return_value=lambda cls: cls), \
     patch.object(AgentServer, "_set_api_properties"):
    from action.clear_node_hit_count import ClearNodeHitCountAction
    from action.smart_action import SmartAction
    from arbitrage import arbitrage_catalog as catalog, arbitrage_common as common, arbitrage_round, arbitrage_sale_act as controller, arbitrage_stage_act

sale = controller

PIPE = json.loads((ROOT / "assets/resource/base/pipeline/Arbitrage.json").read_text(encoding="utf-8"))
DAY = "2026-12-25"
ROW, TITLE_Y, VIEW_TOP, VIEW_BOTTOM = 75, 103, 90, 684     # 卡带列表：行距、到顶时第一张标题的 y、选卡框上下沿
CARDS = [f"剧情游戏卡{n}" for n in range(1, 20)] + [f"角色游戏卡{n}" for n in (1, 2, 3, 4, 5, 6, 7, 13, 14, 15, 16, 17)]


class Shop(CustomController):
    """一家会出岔子的店。stock 是 {商品: [卡带, 数量]}；页面：sandbox 箱庭（商人在旁）、dialog、buy、sell、lost（认不出）。"""

    def __init__(self, stock):
        super().__init__()
        self.stock = {name: list(row) for name, row in stock.items()}
        self.page, self.window, self.selected = "sell", "", ""
        self.offset = 300               # 进店时列表停在上次那张卡带附近，不在顶上
        self.short_stops = 0            # 往回滑到顶时，前几次停在差 24 像素的地方
        self.gold = 1000
        self.dead_button = set()        # 点了「出售」没有反应的商品
        self.lose_page_on = {}          # {商品: 剩余次数}：点开它时页面跳走
        self.lost_page = "lost"
        self.stuck = False              # 怎么都回不到箱庭
        self.no_merchant = False        # 箱庭里找不到商人
        self.locked = set()
        self.wrong_rate = set()         # 柜台倍率和行情对不上的商品
        self.swipes_up = 0              # 往回滑了几次
        self.sort, self.sort_known = "desc", True       # 出售列表怎么排（desc/asc/price）；今天确认过没有
        self.menu, self.menu_dead = False, 0            # 排序菜单开着没有；点图标没反应的次数
        self.sort_taps = 0                              # 点了几次「溢价率」那一行
        self.target, self.item, self.tapped = "", "", ""
        self.resets, self.sold, self.enters = 0, [], 0

    def connect(self): return True
    def request_uuid(self): return "arbitrage-resilience-offline"
    def get_features(self): return 0
    def start_app(self, *args): return True
    def stop_app(self, *args): return True
    def touch_down(self, *args): return True
    def touch_move(self, *args): return True
    def touch_up(self, *args): return True
    def click_key(self, *args): return True
    def input_text(self, *args): return True
    def key_down(self, *args): return True
    def key_up(self, *args): return True

    @property
    def in_shop(self): return self.page in ("buy", "sell") and not self.window

    def row_y(self, card):
        return TITLE_Y + ROW * CARDS.index(card) - self.offset

    def screencap(self):
        image = np.zeros((720, 1280, 3), dtype=np.uint8)
        for y in range(VIEW_TOP, VIEW_BOTTOM):          # 滑动判定要看得出列表动没动
            image[y, 150:380] = 40 + (y - TITLE_Y + self.offset) // ROW * 53 % 200
        return image

    def swipe(self, x1, y1, x2, y2, duration):
        if self.in_shop and x1 < 380:
            self.swipes_up += y2 > y1
            moved = min(max(self.offset - (y2 - y1), 0), ROW * len(CARDS) - (VIEW_BOTTOM - VIEW_TOP))
            if moved == 0 and self.offset > 24 and self.short_stops:
                self.short_stops -= 1
                moved = 24
            self.offset = moved
        return True

    def click(self, x, y):
        if self.menu:
            if 900 < x < 1110 and 100 < y < 125:        # 没选中就选中（从高到低），选中了就换升降
                self.sort_taps += 1
                self.sort = "asc" if self.sort == "desc" else "desc"
            else:
                self.menu = False
        elif self.page == "sell" and not self.window and x > 1100 and y < 60:
            self.menu, self.menu_dead = not self.menu_dead, max(self.menu_dead - 1, 0)
        elif self.window:
            if x > 700:
                self.sell()
            else:
                self.window = ""
        elif self.page == "sandbox":
            self.page = "dialog"
        elif self.page == "dialog":
            self.page, self.offset, self.selected = "buy", 300, ""
            self.enters += 1
        elif self.in_shop and x < 60:
            self.page = "sandbox"                       # 返回按钮
        elif self.in_shop and x < 200:
            self.page = "buy" if y < 150 else "sell"
        elif self.in_shop and x < 380:
            self.tapped = self.target
            if self.target not in self.locked:
                self.selected = self.target
        elif self.in_shop:
            if self.lose_page_on.get(self.item, 0):
                self.lose_page_on[self.item] -= 1
                self.page = self.lost_page
            else:
                self.window = self.item
        return True

    def sell(self):
        name, self.window = self.window, ""
        if name not in self.dead_button:
            self.gold += self.stock[name][1] * 10
            self.stock[name][1] = 0
            self.sold.append(name)

    def box(self, kind):
        """画面上有没有 kind；有就给出框。"""
        if kind == "card" and self.in_shop and self.target in CARDS:
            y = self.row_y(self.target)
            return (240, y, 90, 17) if VIEW_TOP <= y < VIEW_BOTTOM - 17 else None
        if kind == "item" and self.page == "sell" and not self.window:
            card, count = self.stock.get(self.item, ("", 0))
            return (560, 260, 60, 20) if card == self.selected and count and self.sort == "desc" else None   # 别的排法不在首屏
        fixed = {
            "shop": (self.in_shop, (112, 100, 40, 20)),
            "buy_label": (self.in_shop, (112, 100, 40, 20)),
            "sell_label": (self.in_shop, (112, 200, 40, 20)),
            "buy_ready": (self.in_shop and self.page == "buy", (120, 100, 20, 20)),
            "sell_ready": (self.in_shop and self.page == "sell", (120, 200, 20, 20)),
            "top": (self.in_shop and self.offset <= 20, (240, 103, 90, 17)),
            "near_top": (self.in_shop and self.offset <= 45, (240, 125, 60, 20)),
            "selected": (self.in_shop and self.selected == self.target, (240, 110, 90, 40)),
            "locked": (self.in_shop and self.tapped == self.target and self.target in self.locked, (200, 110, 20, 20)),
            "window": (bool(self.window), (600, 200, 60, 20)),
            "sell_button": (bool(self.window), (880, 480, 60, 20)),
            "merchant": (self.page == "sandbox" and not self.no_merchant, (640, 300, 40, 40)),
            "dialog": (self.page == "dialog", (1000, 35, 60, 20)),
            "sandbox": (self.page == "sandbox", (640, 360, 20, 20)),
            "not_sandbox": (self.page != "sandbox", (1, 1, 1, 1)),
            "back": (self.in_shop, (30, 30, 20, 20)),
            "sort_due": (not self.sort_known, (0, 0, 1, 1)),
            "sort_known": (self.sort_known, (0, 0, 1, 1)),
            "menu": (self.menu, (925, 106, 175, 14)),
            "menu_rate": (self.menu and self.sort != "price", (925, 106, 175, 14)),
            "menu_desc": (self.menu and self.sort == "desc", (925, 106, 175, 14)),
        }
        hit, box = fixed.get(kind, (False, None))
        return box if hit else None


SEEN = {
    "Arbitrage_Merchant_Egress": "shop",
    "Arbitrage_Buy_Button": "buy_ready",
    "Arbitrage_Buy_Button_Chg": "buy_label",
    "Arbitrage_Sell_Type_Clr": "sell_ready",
    "Arbitrage_Sell_Item_ListReset_Sell_Chg": "sell_label",
    "Arbitrage_Sell_Item_ListReset_PostOcr": "sell_ready",
    "Arbitrage_PackList_ResetEnter": "top",
    "Arbitrage_PackList_ResetLoose": "near_top",
    "Arbitrage_Sell_PackShopSwich": "card",
    "Arbitrage_Sell_PackShopSwich_Clr": "selected",
    "Arbitrage_Sell_PackShopSwich_Locked": "locked",
    "Arbitrage_ItemList_Sorting_Entry": "sort_due",
    "Arbitrage_ItemList_Sorting_Type_Not_Change": "menu",
    "Arbitrage_ItemList_Sorting_Type_Not_Enter": "menu_rate",
    "Arbitrage_ItemList_Sorting_Reverse": "menu_desc",
    "Agt_SellList_Sorted": "sort_known",
    "Arbitrage_Sell_Item_ListTraverse": "item",
    "Arbitrage_Sell_Item_SellMenu": "window",
    "Arbitrage_Sell_Item_Selling": "sell_button",
    "Arbitrage_Cooking_SubMenu": "never",
    "Arbitrage_Merchant_Ico": "merchant",
    "Arbitrage_Merchant_Dialog": "dialog",
    "Arbitrage_Merchant_Close_Ck": "never",
    "Arbitrage_HomePageOldCardMenu_Goin": "never",
    "Arbitrage_OperationsMain_Sandplay": "never",
    "Global_WaitingForLoading": "never",
    "Global_BackPageHub_Once": "back",
    "Global_ToSandBox_Enter": "sandbox",
    "Global_ToSandBox": "not_sandbox",
}
QUIET = {"pre_delay": 0, "post_delay": 0, "rate_limit": 0, "timeout": 300,
         "pre_wait_freezes": 0, "post_wait_freezes": 0}


def peak(name, card, **more):
    return {"name": name, "is_max_price": True, "target_cartridge": card, "cart_score": 1.0, "cart_conflict": False,
            "current_rate": 120, "peak_price": 10, "cartridge_read_basis": "direct", **more}


class ResilienceTests(unittest.TestCase):
    RECIPES = ("鸡肉卷", "蘑菇汤", "草药三明治")

    def start(self, stock, *, market=True, extra_rows=(), counters=None):
        """开店：stock 是 {商品: (卡带, 数量)}，全部是今天的最高价商品。

        counters 给了就当行情来自日期表：{商品: [可去的卡带, …]}，没列的商品去它自己那张。
        """
        self.shop = Shop(stock)
        rows = [peak(name, card) for name, (card, _) in stock.items()] + list(extra_rows)
        self.market = {"complete": True, "items": rows} if market else None
        if counters is not None:
            self.market["source"] = "calendar"
            for row in rows:
                row["counters"] = [(card, 120) for card in counters.get(row["name"], [row["target_cartridge"]])]
        self.temp = tempfile.TemporaryDirectory(prefix="mfabd2-arb-resilience-", ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.assertTrue(Toolkit.init_option(self.temp.name, {"logging": False}))
        self.assertTrue(Tasker.set_save_on_error(False))
        self.resource = Resource()
        self.assertTrue(self.resource.post_bundle(ROOT / "assets/resource/base").wait().succeeded)
        self.assertTrue(self.shop.post_connection().wait().succeeded)
        self.tasker = Tasker()
        self.assertTrue(self.tasker.bind(self.resource, self.shop))
        self.addCleanup(self.resource.clear)
        self.visited, self.logs, self.cook = [], [], None
        self.register()
        self.mock()

    def register(self):
        shop, owner = self.shop, self

        class See(CustomRecognition):
            def analyze(self, context, argv):
                params = json.loads(argv.custom_recognition_param or "{}")
                if "kind" not in params:                # 金额核对的参数由批次注入，这里直接给店里的账
                    before, after = owner.gold_before, shop.gold
                    if after - before != params.get("expected_delta"):
                        return None
                    return CustomRecognition.AnalyzeResult(box=(1, 1, 1, 1), detail={
                        "before": before, "after": after, "delta": after - before, "direction": "increase"})
                box = shop.box(params["kind"])
                return CustomRecognition.AnalyzeResult(box=box, detail={}) if box else None

        class Quantity(CustomAction):
            """替代选量窗口：读店里的数，把这一批交给真实的批次记账。"""

            def run(self, context, argv):
                request = json.loads(argv.custom_action_param)
                batch = sale.get_batch(request["request_id"])
                if request["from_calendar"]:
                    arbitrage_round.rate_checked(request["item_name"] not in shop.wrong_rate)
                if request["item_name"] in shop.wrong_rate:
                    batch.fail("柜台今天的倍率是 103%，和行情对不上")
                    batch.mismatch = True
                    return False
                count = shop.stock[request["item_name"]][1]
                if batch.status == "rechecking" and not batch.reconcile(count):
                    return False
                owner.gold_before, quoted = shop.gold, count * 10
                batch.arm({"inventory": count, "selected": count, "quoted_total": quoted})
                return context.override_pipeline({"Arbitrage_Sell_Item_AmountConfirmed": {
                    "custom_recognition_param": {"direction": "increase", "expected_delta": quoted}}})

        class Reset(CustomAction):
            def run(self, context, argv):
                shop.resets += 1
                if not shop.stuck:
                    shop.page, shop.window = "sandbox", ""
                return not shop.stuck

        class Work(CustomAction):
            def run(self, context, argv):
                owner.visited.append(argv.node_name)
                shop.no_merchant = False
                if argv.node_name == "Arbitrage_Cooking" and owner.cook:
                    owner.cook()
                return True

        class Mark(CustomAction):
            def run(self, context, argv):
                shop.sort_known = True
                return True

        class Market(CustomAction):
            def run(self, context, argv):
                return owner.market is not None

        for name, action in (
            ("ClearNodeHitCount", ClearNodeHitCountAction()), ("SmartAction", SmartAction()),
            ("ArbitrageSellController", controller.ArbitrageSellController()),
            ("ArbitrageSaleSearch", sale.ArbitrageSaleSearch()),
            ("ArbitrageSaleConfirmed", sale.ArbitrageSaleConfirmed()),
            ("ArbitrageSaleMismatch", sale.ArbitrageSaleMismatch()),
            ("ArbitrageRunSummary", arbitrage_stage_act.ArbitrageRunSummary()),
            ("MarkComplete", Mark()), ("test_quantity", Quantity()), ("test_reset", Reset()), ("test_work", Work()), ("test_market", Market()),
        ):
            self.assertTrue(self.resource.register_custom_action(name, action))
        self.assertTrue(self.resource.register_custom_recognition("test_see", See()))

        nodes = {name: dict(QUIET) for name in PIPE}
        for name, kind in SEEN.items():
            nodes.setdefault(name, dict(QUIET)).update(
                recognition="Custom", custom_recognition="test_see", custom_recognition_param={"kind": kind})
        nodes["Global_ToSandBox"].update(inverse=False, action="Custom", custom_action="test_reset", next=[],
                                         on_error=["Global_ToSandBox_Stuck"])
        swipe = deepcopy(PIPE["Arbitrage_Select_Swip"]["custom_action_param"])
        swipe["settle_delay"] = 0
        swipe["proxy_override"].update(duration=1, end_hold=0, post_wait_freezes=0, pre_delay=0, post_delay=0)
        nodes["Arbitrage_Select_Swip"]["custom_action_param"] = swipe
        nodes["Arbitrage_PackList_ResetSwip"].update(duration=1, end_hold=0)
        nodes["Arbitrage_Sell_Gold_Snapshot"]["action"] = "DoNothing"
        nodes["Arbitrage_Sell_Item_Quantity"].update(custom_action="test_quantity")
        nodes["Arbitrage_Sell_Item_AmountConfirmed"].update(custom_recognition="test_see")
        nodes["Arbitrage_GlobalMarket_Ensure"].update(custom_action="test_market")
        # ②③ 只看有没有轮到，里面的流程不在这里测
        for name in ("Arbitrage_BuyItem", "Arbitrage_Cooking"):
            nodes[name].update(recognition="DirectHit", action="Custom", custom_action="test_work",
                               custom_action_param={}, next=[])
        nodes["Arbitrage_Archive_End"].update(action="Custom", custom_action="test_work", custom_action_param={},
                                              next=["Arbitrage_RunSummary"])
        nodes["Arbitrage_RunSummary"]["attach"] = {"must_reach": {}}
        self.assertTrue(self.resource.override_pipeline(nodes))

    def mock(self):
        shop, mocks = self.shop, ExitStack()
        self.addCleanup(mocks.close)
        override = controller._sell_item_override

        def aim_card(context, label, cfg=None):
            shop.target = label
            return [label]

        def aim_item(context, name, **kwargs):
            shop.item = name
            return override(context, name, **kwargs)

        policy = NS(sale_eligible={"小麦", "米", "香草"}, reserve_for=lambda name: 0, describe=lambda: "测试保留")
        for target, name, value in (
            (controller, "sync_from_context", True), (controller, "market_day", DAY),
            (controller, "trust_since", None),
            (controller, "_load_recipe_names", frozenset(self.RECIPES)),
            (controller, "read_material_reserve_policy", policy),
            (sale, "sync_from_context", True), (sale, "check_scope", None),
            (sale.store, "set_inventory_quantities", True),
        ):
            mocks.enter_context(patch.object(target, name, return_value=value))
        self.invalidated = mocks.enter_context(
            patch.object(sale.store, "invalidate_inventory_quantities", return_value=True))
        mocks.enter_context(patch.object(controller, "today_market", side_effect=lambda context, day: self.market))
        mocks.enter_context(patch.object(controller, "words_for_label", side_effect=aim_card))
        mocks.enter_context(patch.object(controller, "_sell_item_override", side_effect=aim_item))
        mocks.enter_context(patch.object(sale.PersistentStore, "_current_account_id", "test"))
        for level in ("info", "warning", "error", "debug"):
            mocks.enter_context(patch.object(controller.mfaalog, level, side_effect=self.logs.append))
        self.gold_before = shop.gold
        arbitrage_round.begin(object())

    def run_stage(self, node="Arbitrage_PreSell_Run"):
        """单跑一个阶段的出售节点（人已经在出售页）。"""
        detail = self.tasker.post_task(node).wait().get()
        self.assertTrue(detail.status.succeeded)
        return [entry.name for entry in detail.nodes if entry.name]

    def run_round(self):
        """从总调度跑完整轮，人从箱庭出发。"""
        self.shop.page = "sandbox"
        detail = self.tasker.post_task("Arbitrage_Action_Hub").wait().get()
        return detail, [entry.name for entry in detail.nodes if entry.name]

    # —— 一样东西的失败 ——

    def test_list_that_stops_short_is_scrolled_again(self):
        # 12-25 的现场：往回滑停在差 24 像素的地方，第一张卡的标题被切掉
        self.start({"鸡肉卷": ("剧情游戏卡6", 5), "蘑菇汤": ("剧情游戏卡1", 7)})
        self.shop.short_stops = 3
        self.run_stage()
        self.assertEqual(self.shop.sold, ["蘑菇汤", "鸡肉卷"])              # 按列表从上到下走
        self.assertEqual(arbitrage_round.notes(), [])

    def test_card_far_down_the_list_is_reached(self):
        self.start({"鸡肉卷": ("角色游戏卡17", 5)})
        self.run_stage()
        self.assertEqual(self.shop.sold, ["鸡肉卷"])

    def test_missing_card_does_not_stop_the_others(self):
        # 角色游戏卡 9 编号合法、列表里没有
        self.start({"鸡肉卷": ("角色游戏卡9", 5), "蘑菇汤": ("剧情游戏卡12", 7), "草药三明治": ("剧情游戏卡3", 1)})
        names = self.run_stage()
        self.assertEqual(self.shop.sold, ["草药三明治", "蘑菇汤"])
        self.assertEqual(arbitrage_round.notes(), ["①开局变现｜鸡肉卷：卡带列表里没找到目标卡带（试了两次）"])
        self.assertIn("Arbitrage_ShopOut", names)                       # 照常退店
        self.assertEqual(self.shop.page, "sandbox")
        self.invalidated.assert_not_called()

    def test_locked_card_is_skipped_without_retry(self):
        self.start({"鸡肉卷": ("剧情游戏卡18", 5), "蘑菇汤": ("剧情游戏卡2", 7)})
        self.shop.locked = {"剧情游戏卡18"}
        self.run_stage()
        self.assertEqual(self.shop.sold, ["蘑菇汤"])
        self.assertEqual(sum("前往 [剧情游戏卡18]" in line for line in self.logs), 1)
        self.assertEqual(arbitrage_round.notes(), [])

    def test_lost_page_is_reopened_and_the_item_retried(self):
        for where in ("sandbox", "lost"):                               # 被踢回箱庭；停在认不出的页面
            with self.subTest(where=where):
                self.start({"鸡肉卷": ("剧情游戏卡4", 5), "蘑菇汤": ("剧情游戏卡2", 7)})
                self.shop.lose_page_on, self.shop.lost_page = {"鸡肉卷": 1}, where
                self.run_stage()
                self.assertEqual(self.shop.sold, ["蘑菇汤", "鸡肉卷"])      # 没点过出售的排到队尾再试
                self.assertEqual(self.shop.resets, int(where == "lost"))
                self.assertEqual(arbitrage_round.notes(), [])

    def test_unverified_sale_is_never_repeated(self):
        self.start({"鸡肉卷": ("剧情游戏卡4", 5), "蘑菇汤": ("剧情游戏卡2", 7)})
        self.shop.dead_button = {"鸡肉卷"}
        self.run_stage()
        self.assertEqual(self.shop.sold, ["蘑菇汤"])
        self.assertEqual(sum("前往 [剧情游戏卡4]" in line for line in self.logs), 1)
        self.assertEqual(len(arbitrage_round.notes()), 1)
        self.assertIn("成交没核上，不再重卖", arbitrage_round.notes()[0])
        self.invalidated.assert_called_once()

    def test_unreadable_rows_only_skip_themselves(self):
        self.start({"鸡肉卷": ("剧情游戏卡4", 5)}, extra_rows=[
            peak("蘑菇汤", "剧情游戏卡", cartridge_read_basis="number_conflict"),
            peak("草药三明治", "剧情游戏卡3", price_read_basis="unconfirmed_price", is_max_price=False)])
        self.market["unconfirmed_prices"] = ["草药三明治", "海带"]
        self.run_stage()
        self.assertEqual(self.shop.sold, ["鸡肉卷"])
        notes = arbitrage_round.notes()
        self.assertTrue(notes[0].startswith("①开局变现｜价目表上金额没读准"))
        self.assertTrue(notes[0].endswith("：草药三明治"), notes[0])                             # 海带不归本阶段，不提
        self.assertTrue(notes[1].startswith("①开局变现｜蘑菇汤：价目表没读准去哪张卡带"))

    def test_unknown_account_stops_trading_without_leaving_the_shop_open(self):
        self.start({"鸡肉卷": ("剧情游戏卡4", 5), "蘑菇汤": ("剧情游戏卡2", 7)})
        # 主控开工时还认得，去卖头一样时认不出了
        with patch.object(sale, "sync_from_context", side_effect=chain([True], repeat(False))):
            names = self.run_stage()
        self.assertEqual(self.shop.sold, [])
        self.assertEqual(arbitrage_round.notes(), ["①开局变现｜蘑菇汤：存档号认不出",
                                                   "①开局变现｜存档号认不出或中途变了，停止出售，剩下的没卖：鸡肉卷"])
        self.assertIn("Arbitrage_ShopOut", names)

    def test_repairs_are_bounded(self):
        self.start({name: ("剧情游戏卡4", 5) for name in self.RECIPES})
        self.shop.lose_page_on, self.shop.lost_page = {name: 9 for name in self.RECIPES}, "sandbox"
        self.run_stage()
        self.assertEqual(self.shop.enters, controller.SHOP_REPAIRS)
        self.assertTrue(any("回不到出售页，剩下的没卖" in line for line in arbitrage_round.notes()))

    def test_market_day_change_ends_the_stage_only(self):
        # 实扫的行情只有那一天的：剩下的不卖了，交给后面的阶段重扫
        self.start({"鸡肉卷": ("剧情游戏卡4", 5), "蘑菇汤": ("剧情游戏卡2", 7)})
        with patch.object(controller, "market_day", side_effect=[DAY, DAY, DAY, "2026-12-26"]):
            names = self.run_stage()
        self.assertEqual(self.shop.sold, ["蘑菇汤"])
        self.assertEqual(arbitrage_round.notes(), ["①开局变现｜价目表换日了（韩国时间 0 点），剩下的没卖：鸡肉卷"])
        self.assertIn("Arbitrage_ShopOut", names)

    # —— 按日期表走 ——

    def test_one_trip_down_the_list_without_going_back_to_the_top(self):
        self.start({"鸡肉卷": ("角色游戏卡17", 5), "蘑菇汤": ("剧情游戏卡2", 7), "草药三明治": ("剧情游戏卡18", 1)}, counters={})
        self.run_stage()
        self.assertEqual(self.shop.sold, ["蘑菇汤", "草药三明治", "鸡肉卷"])
        self.assertEqual(self.shop.swipes_up, 1)                        # 只在开头滑回顶上一次
        self.assertTrue(arbitrage_round.calendar_proven())

    def test_nothing_to_sell_does_not_enter_the_shop(self):
        self.start({"海带": ("剧情游戏卡2", 7)}, counters={})               # 今天到价的不归 ①④⑤ 卖
        detail, names = self.run_round()
        self.assertTrue(detail.status.succeeded)
        self.assertEqual(self.shop.enters, 0)
        self.assertEqual(self.visited, ["Arbitrage_BuyItem", "Arbitrage_Cooking", "Arbitrage_Archive_End"])
        self.assertEqual(arbitrage_round.notes(), [])

    def test_items_share_a_card_when_they_can(self):
        self.start({"鸡肉卷": ("剧情游戏卡9", 5), "蘑菇汤": ("剧情游戏卡9", 7)},
                   counters={"鸡肉卷": ["剧情游戏卡3", "剧情游戏卡9"], "蘑菇汤": ["剧情游戏卡9"]})
        self.run_stage()
        self.assertEqual(sorted(self.shop.sold), sorted(["鸡肉卷", "蘑菇汤"]))
        self.assertFalse(any("前往 [剧情游戏卡3]" in line for line in self.logs))

    def test_locked_card_switches_to_another_and_is_remembered(self):
        self.start({"鸡肉卷": ("角色游戏卡2", 5), "蘑菇汤": ("剧情游戏卡17", 7)},
                   counters={"鸡肉卷": ["剧情游戏卡17", "角色游戏卡2"], "蘑菇汤": ["剧情游戏卡17"]})
        self.shop.locked = {"剧情游戏卡17"}
        self.run_stage()
        self.assertEqual(self.shop.sold, ["鸡肉卷"])
        self.assertEqual(sum("前往 [剧情游戏卡17]" in line for line in self.logs), 1)
        self.assertIn("[Arbitrage] [蘑菇汤] 目标卡带尚未解锁，已跳过", self.logs)
        self.assertEqual(arbitrage_round.locked_cards(), {"剧情游戏卡17"})
        self.assertEqual(arbitrage_round.notes(), [])

    def test_absence_is_not_zero_until_the_calendar_is_proven(self):
        # 表要是过期了，那样东西其实排在首屏下面；没核实过之前不能记成库存 0
        self.start({"鸡肉卷": ("剧情游戏卡2", 0), "蘑菇汤": ("剧情游戏卡4", 7), "草药三明治": ("剧情游戏卡6", 0)}, counters={})
        self.run_stage()
        self.assertEqual(self.shop.sold, ["蘑菇汤"])
        zeros = [call.args[0] for call in sale.store.set_inventory_quantities.call_args_list]
        self.assertNotIn({"鸡肉卷": 0}, zeros)                             # 在核实之前看的
        self.assertIn({"草药三明治": 0}, zeros)                            # 蘑菇汤的倍率对上之后看的
        self.assertTrue(any("柜台首屏没看到" in line for line in self.logs))

    def test_expired_calendar_stops_selling_by_the_table(self):
        self.start({name: (f"剧情游戏卡{2 * n + 2}", 5) for n, name in enumerate(self.RECIPES)} | {"小麦": ("剧情游戏卡1", 9)},
                   counters={})
        self.shop.wrong_rate = {*self.RECIPES, "小麦"}
        detail, names = self.run_round()
        self.assertTrue(detail.status.succeeded)
        self.assertEqual(self.shop.sold, [])
        self.assertEqual(self.visited, ["Arbitrage_BuyItem", "Arbitrage_Cooking", "Arbitrage_Archive_End"])
        self.assertEqual(sum("前往 [" in line for line in self.logs), arbitrage_round.CALENDAR_STRIKES)
        self.assertIn("可以打开「实扫价目表」", "".join(arbitrage_round.notes()))
        self.assertTrue(arbitrage_round.notes()[-1].startswith("⑤材料出售｜日期表这一轮已经和柜台对不上"))

    def test_one_odd_rate_only_skips_that_item(self):
        self.start({"鸡肉卷": ("剧情游戏卡2", 5), "蘑菇汤": ("剧情游戏卡4", 7)}, counters={})
        self.shop.wrong_rate = {"蘑菇汤"}
        self.run_stage()
        self.assertEqual(self.shop.sold, ["鸡肉卷"])
        self.assertEqual(arbitrage_round.notes(), ["①开局变现｜蘑菇汤：柜台今天的倍率是 103%，和行情对不上"])   # 不重试

    def test_only_everyday_rates_must_match_the_table_price(self):
        self.start({"鸡肉卷": ("剧情游戏卡2", 5), "蘑菇汤": ("剧情游戏卡4", 7)}, counters={})
        for row, rate, price in zip(self.market["items"], (118, 120), (10, 99)):
            row.update(counters=[(row["target_cartridge"], rate)], peak_price=price)
        with patch.object(controller, "execute_sale_item", side_effect=sale.execute_sale_item) as execute:
            self.run_stage()
        self.assertEqual([call.kwargs["unit_price"] for call in execute.call_args_list], [10, None])
        self.assertEqual(self.shop.sold, ["鸡肉卷", "蘑菇汤"])
        # 120% 那天单价和表里不同也照卖（店里每个 10），但要提醒表该更新了
        self.assertTrue(any("[蘑菇汤] 柜台单价 10，日期表里的最高价是 99" in line for line in self.logs))

    def test_new_day_is_planned_again_from_the_calendar(self):
        self.start({"鸡肉卷": ("剧情游戏卡4", 5), "蘑菇汤": ("剧情游戏卡2", 7), "草药三明治": ("剧情游戏卡6", 3)}, counters={})
        first = {**self.market, "items": self.market["items"][:2]}
        second = {**self.market, "items": self.market["items"][2:]}
        days = iter([DAY] * 3)                                         # 开工时、卖头一样时还是旧的一天，之后过了 0 点
        with patch.object(controller, "market_day", side_effect=lambda: next(days, "2026-12-26")), \
             patch.object(controller, "today_market", side_effect=lambda context, day: first if day == DAY else second):
            self.run_stage()
        self.assertEqual(self.shop.sold, ["蘑菇汤", "草药三明治"])
        self.assertEqual(arbitrage_round.notes(), [])

    # —— 柜台上没有 ——

    def test_dish_missing_in_the_first_stage_is_not_looked_for_again(self):
        # 12-27 ADB：① 看过两样都没有，④ 又跑一趟。日期表没机会核实，库存记录里也没有 0 可依据
        self.start({"鸡肉卷": ("剧情游戏卡2", 0)}, counters={})
        detail, names = self.run_round()
        self.assertTrue(detail.status.succeeded)
        self.assertEqual(self.shop.enters, 1)
        self.assertEqual(self.visited, ["Arbitrage_BuyItem", "Arbitrage_Cooking", "Arbitrage_Archive_End"])
        self.assertIn("[Arbitrage] [鸡肉卷] 这一轮在柜台没见到，之后也没再做，不去柜台", self.logs)
        self.assertIn("[Arbitrage] 💤 今日峰值料理都没得卖，不去柜台：鸡肉卷", self.logs)
        sale.store.set_inventory_quantities.assert_not_called()            # 只是不再去看，不当成库存 0 记下来
        self.assertEqual(arbitrage_round.notes(), [])

    def test_dish_made_in_between_is_looked_for_again(self):
        for read in ("鸡肉卷", None):                                     # 读出了菜名；没读出，不知道做的是哪道
            with self.subTest(read=read):
                self.start({"鸡肉卷": ("剧情游戏卡2", 0)}, counters={})

                def cook():
                    self.shop.stock["鸡肉卷"][1] = 5
                    arbitrage_round.dish_started(read)

                self.cook = cook
                self.run_round()
                self.assertEqual((self.shop.enters, self.shop.sold), (2, ["鸡肉卷"]))

    def test_making_another_dish_or_a_new_day_keeps_them_apart(self):
        arbitrage_round.begin(object())
        arbitrage_round.saw_absent("鸡肉卷", DAY)
        arbitrage_round.dish_started("蘑菇汤")
        self.assertEqual(arbitrage_round.absent_names(DAY), {"鸡肉卷"})
        self.assertEqual(arbitrage_round.absent_names("2026-12-26"), frozenset())      # 换了日，去的柜台和倍率都变了
        arbitrage_round.begin(object())
        self.assertEqual(arbitrage_round.absent_names(DAY), frozenset())

    # —— 出售列表的排序 ——

    def test_right_sort_is_only_looked_at(self):
        self.start({"鸡肉卷": ("剧情游戏卡2", 5), "蘑菇汤": ("剧情游戏卡4", 7)})
        self.shop.sort_known = False
        names = self.run_stage()
        self.assertEqual(self.shop.sold, ["鸡肉卷", "蘑菇汤"])
        self.assertEqual((self.shop.sort_taps, self.shop.sort_known, self.shop.menu), (0, True, False))
        self.assertEqual(arbitrage_round.notes(), [])

    def test_wrong_sort_is_fixed_with_one_tap(self):
        for wrong in ("asc", "price"):
            with self.subTest(wrong=wrong):
                self.start({"鸡肉卷": ("剧情游戏卡2", 5)})
                self.shop.sort, self.shop.sort_known = wrong, False
                self.run_stage()
                self.assertEqual(self.shop.sold, ["鸡肉卷"])
                self.assertEqual((self.shop.sort, self.shop.sort_taps, self.shop.sort_known), ("desc", 1, True))

    def test_missing_item_proves_nothing_until_the_sort_is_confirmed(self):
        # 菜单一直打不开，列表是反着排的：鸡肉卷有货，只是不在首屏
        self.start({"鸡肉卷": ("剧情游戏卡2", 5)})
        self.shop.sort, self.shop.sort_known, self.shop.menu_dead = "asc", False, 99
        self.run_stage()
        self.assertEqual(self.shop.sold, [])
        sale.store.set_inventory_quantities.assert_not_called()
        self.assertEqual(arbitrage_round.absent_names(DAY), frozenset())
        self.assertEqual(arbitrage_round.notes(), [
            "①开局变现｜鸡肉卷：出售列表的排序今天没确认成，首屏没有不等于没货（试了两次）"])

    def test_sort_gets_another_chance_when_something_is_missing(self):
        # 头一次菜单没打开；下一样再确认时打开了，排好之后把前面那样补卖掉
        self.start({"鸡肉卷": ("剧情游戏卡2", 5), "蘑菇汤": ("剧情游戏卡4", 7)})
        self.shop.sort, self.shop.sort_known, self.shop.menu_dead = "asc", False, 10
        self.run_stage()
        self.assertEqual(self.shop.sold, ["蘑菇汤", "鸡肉卷"])
        self.assertEqual((self.shop.sort_taps, arbitrage_round.notes()), (1, []))

    # —— 一个阶段的失败 ——

    def test_missing_market_leaves_the_other_stages_running(self):
        self.start({"鸡肉卷": ("剧情游戏卡4", 5)}, market=False)
        detail, names = self.run_round()
        self.assertTrue(detail.status.succeeded)
        self.assertEqual(self.visited, ["Arbitrage_BuyItem", "Arbitrage_Cooking", "Arbitrage_Archive_End"])
        self.assertEqual(arbitrage_round.notes(), [f"{stage}｜没有今天的行情，没有出售"
                                                   for stage in ("①开局变现", "④收尾出售", "⑤材料出售")])
        self.assertIn("Arbitrage_RunSummary", names)
        self.assertNotIn("Arbitrage_Replenish_Stop", names)

    def test_stage_that_cannot_reopen_the_shop_leaves_the_rest_running(self):
        self.start({"鸡肉卷": ("剧情游戏卡4", 5), "小麦": ("剧情游戏卡1", 9)})
        # ① 点开鸡肉卷时页面跳走，回到箱庭又找不到商人：① 到此为止；④⑤ 重新开店，各卖各的
        lost = self.shop.click

        def click(x, y):
            before = self.shop.page
            result = lost(x, y)
            self.shop.no_merchant = self.shop.no_merchant or (before == "sell" and self.shop.page == "lost")
            return result

        self.shop.lose_page_on = {"鸡肉卷": 1}
        with patch.object(self.shop, "click", side_effect=click):
            detail, names = self.run_round()
        self.assertTrue(detail.status.succeeded)
        self.assertEqual(self.visited, ["Arbitrage_BuyItem", "Arbitrage_Cooking", "Arbitrage_Archive_End"])
        self.assertEqual(self.shop.sold, ["鸡肉卷", "小麦"])
        self.assertEqual(arbitrage_round.notes(), ["①开局变现｜回不到出售页，剩下的没卖：鸡肉卷"])

    def test_shop_that_never_opens_is_reported(self):
        self.start({"鸡肉卷": ("剧情游戏卡4", 5)})
        self.shop.page, self.shop.no_merchant = "sandbox", True
        names = self.run_stage()
        self.assertEqual(arbitrage_round.notes(), ["①开局变现｜打不开出售页，没有出售：鸡肉卷"])
        self.assertIn("Global_ToSandBox_Enter", names)

    def test_unreachable_sandbox_ends_the_task(self):
        # 箱庭怎么都回不去：由公共复位自己停任务（Global_ToSandBox_Stuck），后面的阶段本来也走不了
        self.start({"鸡肉卷": ("剧情游戏卡4", 5)})
        self.shop.lose_page_on, self.shop.stuck = {"鸡肉卷": 1}, True
        detail, names = self.run_round()
        self.assertEqual(self.visited, [])
        self.assertNotIn("Arbitrage_Replenish_Stop", names)

    def test_full_round_sells_recipes_then_materials(self):
        self.start({"鸡肉卷": ("剧情游戏卡4", 5), "小麦": ("剧情游戏卡1", 9), "米": ("角色游戏卡13", 3)})
        detail, names = self.run_round()
        self.assertTrue(detail.status.succeeded)
        self.assertEqual(self.shop.sold, ["鸡肉卷", "小麦", "米"])
        self.assertEqual(arbitrage_round.notes(), [])
        self.assertTrue(any("没有记到没做成的事" in line for line in self.logs))


class SummaryTests(unittest.TestCase):
    """收尾小结：py 记的账，加上 pipeline 走过的出口。"""

    def summary(self, *visited, notes=()):
        arbitrage_round.begin(object())
        for stage, text in notes:
            arbitrage_round.note(stage, text)
        logs = []
        context = NS(get_node_object=lambda name: NS(attach=PIPE[name]["attach"]))
        argv = NS(node_name="Arbitrage_RunSummary", task_detail=NS(nodes=[NS(name=name) for name in visited]))
        with patch.object(arbitrage_stage_act.mfaalog, "warning", side_effect=logs.append), \
             patch.object(arbitrage_stage_act.mfaalog, "info", side_effect=logs.append):
            self.assertTrue(arbitrage_stage_act.ArbitrageRunSummary().run(context, argv))
        return logs[-1]

    def test_clean_round(self):
        self.assertIn("没有记到没做成的事", self.summary("Arbitrage_BuyItem", "Arbitrage_Buy_Cleanup"))

    def test_lines_are_grouped_by_stage(self):
        text = self.summary("Arbitrage_BuyItem", "Arbitrage_Buy_FullPrice_Skip", "Arbitrage_Buy_Cleanup",
                            notes=[("⑤材料出售", "小麦：没找到"), ("①开局变现", "没有今天的行情，没有出售")])
        self.assertEqual(text.splitlines(), [
            "[Arbitrage] 本轮小结：3 件事没做成，其余照常",
            "· ①开局变现｜没有今天的行情，没有出售",
            "· ②采购｜重新砍价后仍不见折扣，没有一键购买",
            "· ⑤材料出售｜小麦：没找到"])

    def test_half_way_exit_is_reported(self):
        self.assertIn("②采购｜没走到购买收尾", self.summary("Arbitrage_BuyItem", "Arbitrage_Buy_Open"))

    def test_every_node_the_summary_watches_exists(self):
        rules = PIPE["Arbitrage_RunSummary"]["attach"]
        for name in [*rules["reached"], *rules["must_reach"], *(rule[0] for rule in rules["must_reach"].values())]:
            self.assertIn(name, PIPE)

    def test_same_task_keeps_its_notes_and_a_new_task_starts_clean(self):
        arbitrage_round.begin(1)
        arbitrage_round.note("①", "甲")
        arbitrage_round.market_failed()
        arbitrage_round.begin(1)
        self.assertEqual((arbitrage_round.notes(), arbitrage_round.market_exhausted()), (["①｜甲"], False))
        arbitrage_round.market_failed()
        self.assertTrue(arbitrage_round.market_exhausted())
        arbitrage_round.begin(2)
        self.assertEqual((arbitrage_round.notes(), arbitrage_round.market_exhausted()), ([], False))


class CommonTests(unittest.TestCase):
    def test_recent_keeps_the_last_sixteen_tasks(self):
        kept = common.Recent()
        for task in range(20):
            kept[task] = str(task)
        self.assertEqual(list(kept), list(range(4, 20)))
        kept[4] = "又来"                                   # 重新写入的算最新，不会先被挤掉
        kept[20] = "20"
        self.assertEqual((4 in kept, 5 in kept, kept[4]), (True, False, "又来"))

    def test_whole_refuses_anything_but_real_integers(self):
        self.assertEqual(common.whole(3, "数量"), 3)
        for value in (True, "3", 3.0, None, -1):
            with self.assertRaisesRegex(ValueError, "数量必须是不小于0的整数"):
                common.whole(value, "数量")

    def test_settled_needs_two_equal_looks_in_a_row(self):
        def looks(*values):
            seen = iter(values)

            def look():
                value = next(seen)
                if isinstance(value, Exception):
                    raise value
                return value
            return look

        self.assertEqual(common.settled(looks(1, 2, 2), 3, 0, "还在变"), 2)
        self.assertEqual(common.settled(looks(1, ValueError("没读清"), 1, 1), 4, 0, "还在变"), 1)
        with self.assertRaisesRegex(RuntimeError, "还在变"):
            common.settled(looks(1, 2, 3), 3, 0, "还在变")
        with self.assertRaisesRegex(RuntimeError, "没读清"):
            common.settled(looks(1, 2, ValueError("没读清")), 3, 0, "还在变")
        with self.assertRaisesRegex(RuntimeError, "截图失败"):
            common.settled(looks(RuntimeError("截图失败")), 3, 0, "还在变")


class CatalogTests(unittest.TestCase):
    """选卡认两行字：标题和卡名。"""

    def setUp(self):
        self.context = NS(get_node_data=lambda name: {"recognition": {"type": PIPE[name]["recognition"], "param": {
            "expected": PIPE[name]["expected"]}}})

    def test_every_card_maps_both_ways(self):
        for key in catalog.load_purchase_catalog():
            title = catalog.card_title(key)
            with self.subTest(key=key, title=title):
                self.assertEqual(catalog.card_key(*catalog.cartridge_identity(title)), key)
                self.assertIn(title, CARDS)
        self.assertEqual(catalog.card_title("E4:记忆边缘"), "角色游戏卡16")
        self.assertEqual(catalog.card_key("event", "5"), "E4:记忆边缘")          # 12-03 之前存下的行情
        self.assertIsNone(catalog.card_key("character", "9"))

    def test_title_and_name_both_select_the_card_and_only_it(self):
        def read(words, text):
            return any(re.search(word, text) for word in words)

        for label, titles, names, others in (
            ("剧情游戏卡1", ("剧情游戏卡1", "故事遊戲卡带1"), ("血骑士", "血騎士"), ("剧情游戏卡11", "角色游戏卡1", "苍蓝魔女")),
            ("故事遊戲卡帶18", ("剧情游戏卡18", "故事遊戲卡帶18"), ("救赎", "救贖"), ("剧情游戏卡1", "剧情游戏卡8")),
            ("角色游戏卡16", ("角色遊戲卡带16",), ("记忆边缘", "記憶邊緣"), ("剧情游戏卡16", "三国同盟")),
        ):
            words = catalog.words_for_label(self.context, label)
            with self.subTest(label=label):
                for text in (*titles, *names):
                    self.assertTrue(read(words, text), text)
                for text in others:
                    self.assertFalse(read(words, text), text)
        self.assertEqual(sorted(catalog.words_for_shop(self.context, "血骑士")),
                         sorted(catalog.words_for_label(self.context, "剧情游戏卡1")))

    def test_list_counts_as_top_only_when_the_first_title_is_whole(self):
        rules = PIPE["Arbitrage_PackList_ResetEnter"]["expected"]
        for text, hit in (("剧情游戏卡1", True), ("故事遊戲卡带1", True), ("剧情游戏卡", False), ("剧情游戏卡11", False),
                          ("角色游戏卡1", False), ("血骑士", False)):
            self.assertEqual(any(re.search(rule, text) for rule in rules), hit, text)

    def test_unreadable_name_falls_back_to_title(self):
        words = catalog.words_for_label(NS(get_node_data=lambda name: None), "剧情游戏卡1")
        self.assertEqual(words, catalog.cartridge_expected("剧情游戏卡1"))
        with self.assertRaises(ValueError):
            catalog.words_for_label(self.context, "游戏卡1")


class PipelineShapeTests(unittest.TestCase):
    """静态检查：不让「一处失败停整轮」和「点了没反应一直点」再长回来。"""

    @staticmethod
    def targets(node, field):
        value = node.get(field) or []
        return [item.rsplit("]", 1)[-1] for item in ([value] if isinstance(value, str) else value)]

    def test_only_unreadable_stage_switches_stop_the_task(self):
        stops = {name for name, node in PIPE.items() if node.get("action") == "StopTask"}
        self.assertEqual(stops, {"Arbitrage_Replenish_Stop"})
        users = {name for name, node in PIPE.items()
                 if stops & {*self.targets(node, "next"), *self.targets(node, "on_error")}}
        self.assertEqual(users, {"Arbitrage_StagePrepare"})

    def test_sort_mark_is_written_and_read_under_one_name(self):
        written = PIPE["Arbitrage_ItemList_Sorting_Reverse"]["custom_action_param"]
        self.assertEqual(PIPE["Arbitrage_ItemList_Sorting_Entry"]["custom_recognition_param"], written)
        self.assertEqual(PIPE[controller._SORTED]["custom_recognition_param"], {"targets": [written], "match": "all_done"})
        self.assertIn(controller._SORT_CHECK, PIPE)

    def test_repeated_clicks_are_bounded_and_someone_resets_them(self):
        loops = {name for name, node in PIPE.items()
                 if node.get("action") == "Click" and name in (node.get("next") or [])}
        unbounded = {name for name in loops if "max_hit" not in PIPE[name]}
        self.assertEqual(unbounded, set())
        cleared = set()
        for path in (ROOT / "assets/resource/base/pipeline").glob("*.json"):
            for node in json.loads(path.read_text(encoding="utf-8")).values():
                if node.get("custom_action") == "ClearNodeHitCount":
                    names = node["custom_action_param"]["node_name"]
                    cleared.update([names] if isinstance(names, str) else names)
        once = {name for name in loops - unbounded if name not in cleared}
        # 这几处一轮里只走一两遍，上限当总额用；Menu_Reset 的上限是 50
        self.assertEqual(once, {"Arbitrage_Cooking_SetupToSkill", "Arbitrage_Cooking_Menu_Reset"} | {
            name for name in once if name.startswith(("Arbitrage_Buy_Select_", "Arbitrage_Favorit_Buy_"))})


if __name__ == "__main__":
    unittest.main()
