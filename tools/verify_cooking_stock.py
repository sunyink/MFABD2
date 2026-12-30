"""料理短缺采集回归检查；可用 --images <截图...> 运行原生识别，不连接游戏。

运行：.venv/Scripts/python tools/verify_cooking_stock.py [--images ...]
截图需为 1280x720 料理详情页。回放只执行采集节点，清空其后续动作。
"""

import argparse
import copy
import importlib
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
from maa.library import Library

Library.version()  # 在导入 maa.agent 前固定为本地 MaaFramework 模式。
# 单进程回放用 Resource 注册动作，避免装饰器提前把库切到 AgentServer 模式。
action_decorator = patch("maa.agent.agent_server.AgentServer.custom_action", return_value=lambda cls: cls)
recognition_decorator = patch("maa.agent.agent_server.AgentServer.custom_recognition", return_value=lambda cls: cls)
with action_decorator, recognition_decorator:
    stock = importlib.import_module("arbitrage.arbitrage_cooking_act")

PIPELINE = json.loads((ROOT / "assets/resource/base/pipeline/Arbitrage.json").read_text(encoding="utf-8"))
ENTRY = "Arbitrage_Cooking_MaterialInsufficient"
PARAMS = PIPELINE[ENTRY]["custom_action_param"]


class FakeContext:
    def __init__(self, texts=None):
        self.texts = texts or {}
        self.next_reco_id = 1

    def get_node_object(self, name):
        node = PIPELINE[name]
        return SimpleNamespace(attach=node.get("attach", {}),
                               recognition=SimpleNamespace(param=SimpleNamespace(roi=node["roi"])))

    def run_recognition(self, name, image, pipeline_override=None):
        reco_id = self.next_reco_id
        self.next_reco_id += 1
        if name in PARAMS["presence_nodes"]:
            return SimpleNamespace(hit=PARAMS["presence_nodes"].index(name) < 3, reco_id=reco_id)
        texts = self.texts.get(name, [])
        return SimpleNamespace(hit=bool(texts), reco_id=reco_id,
                               filtered_results=[SimpleNamespace(text=t) for t in texts])


class CookingStockTests(unittest.TestCase):
    def setUp(self):
        stock._OBSERVATIONS.clear()
        stock._SCAN_STARTS.clear()

    def test_snapshot_stops_before_capture_or_save_when_account_is_unavailable(self):
        context = Mock()
        argv = SimpleNamespace(task_detail=SimpleNamespace(task_id=101))
        with patch.object(stock, "sync_from_context", return_value=False), \
                patch.object(stock, "save_cooking_stock_observation") as save:
            self.assertFalse(stock.CookingStockSnapshot().run(context, argv))
            context.tasker.controller.post_screencap.assert_not_called()
            context.run_recognition.assert_not_called()
            save.assert_not_called()
        self.assertEqual(stock._OBSERVATIONS, {})

    def test_begin_keeps_first_timestamp_within_task(self):
        boundary = stock.CookingInventoryBoundary()
        argv = SimpleNamespace(custom_action_param={"mode": "begin"},
                               task_detail=SimpleNamespace(task_id=101))
        with patch.object(stock, "utc_now", side_effect=["01", "02"]):
            self.assertTrue(boundary.run(None, argv))
            self.assertTrue(boundary.run(None, argv))
            self.assertEqual(stock.get_cooking_scan_start(101), "01")
            argv.task_detail.task_id = 102
            self.assertTrue(boundary.run(None, argv))
            self.assertEqual(stock.get_cooking_scan_start(102), "02")

    def test_recipe_materials_require_every_occupied_slot_and_clear_matches(self):
        context = FakeContext({PARAMS["page_node"]: ["拥有"]})
        candidates = [[{"name": name, "score": 0.99}]
                      for name in ("兽肉", "西蓝花", "盐")] + [[], []]
        with patch.object(stock, "_match_materials", return_value=candidates):
            self.assertEqual(stock._current_recipe_materials(context, PARAMS, object()),
                             ["兽肉", "西蓝花", "盐"])
            candidates[1] = []
            with self.assertRaisesRegex(RuntimeError, "图标未识别"):
                stock._current_recipe_materials(context, PARAMS, object())
            candidates[1] = [{"name": "西蓝花", "score": 0.99}, {"name": "白糖", "score": 0.97}]
            with self.assertRaisesRegex(RuntimeError, "歧义"):
                stock._current_recipe_materials(context, PARAMS, object())

    def test_commit_preserves_other_materials_and_later_observation_refreshes_consumed(self):
        from utils import inventory_store as store

        data = {}
        memory = Mock()
        memory.load.side_effect = lambda: copy.deepcopy(data)

        def save(value):
            data.clear()
            data.update(copy.deepcopy(value))
            return True

        memory.save.side_effect = save
        context = Mock()
        context.get_node_object.side_effect = lambda name: (
            SimpleNamespace(action=SimpleNamespace(param=SimpleNamespace(custom_action_param=PARAMS)))
            if name == ENTRY else SimpleNamespace(attach=PIPELINE[name]["attach"]))
        context.tasker.controller.post_screencap.return_value.wait.return_value.get.return_value = SimpleNamespace(size=1)
        context.run_action.return_value = SimpleNamespace(success=True)
        argv = SimpleNamespace(custom_action_param=PIPELINE["Arbitrage_Cooking_NubMenu_Doing"]["custom_action_param"],
                               task_detail=SimpleNamespace(task_id=101), box=[1, 2, 3, 4])
        with patch.object(store, "PersistentStore", memory), \
                patch.object(stock, "sync_from_context", return_value=True), \
                patch.object(stock, "_current_recipe_materials", return_value=["蜂蜜", "苹果"]) as identify:
            store.save_cooking_stock_observation({"observed_at": "01", "materials": [
                {"name": "蜂蜜", "stock": 1}, {"name": "黄油", "stock": 146339}]})
            self.assertTrue(stock.CookingInventoryBoundary().run(context, argv))
            items = store.get_inventory_items()
            self.assertEqual(items["蜂蜜"]["quantity_status"], "unknown")
            self.assertEqual(items["黄油"]["quantity"], 146339)
            self.assertEqual(items["黄油"]["quantity_observed_at"], "01")
            context.run_action.assert_called_once_with("Agt_Cooking_Commit_Click", box=argv.box)
            store.save_cooking_stock_observation({"observed_at": "02", "materials": [
                {"name": "蜂蜜", "stock": 0}, {"name": "苹果", "stock": 479072}]})
            items = store.get_inventory_items()
            self.assertEqual(items["蜂蜜"]["quantity"], 0)
            self.assertEqual(items["蜂蜜"]["quantity_observed_at"], "02")
            self.assertEqual(items["黄油"]["quantity"], 146339)
            identify.side_effect = RuntimeError("材料槽位未识别")
            self.assertTrue(stock.CookingInventoryBoundary().run(context, argv))
            self.assertTrue(all(item["quantity_status"] == "unknown"
                                for item in store.get_inventory_items().values()))
            # 作废写入失败时，不能继续制作却保留旧数量。
            store.save_cooking_stock_observation({"materials": [{"name": "蜂蜜", "stock": 8}]})
            context.run_action.reset_mock()
            memory.save.side_effect = lambda value: False
            self.assertFalse(stock.CookingInventoryBoundary().run(context, argv))
            context.run_action.assert_not_called()

    def test_commit_also_drops_the_dish_count(self):
        """做之前料理自己的旧数也作废，做完读不到「拥有」时出售不会把刚做的当成没货（U62）。"""
        from utils import inventory_store as store

        data = {}
        memory = Mock()
        memory.load.side_effect = lambda: copy.deepcopy(data)

        def save(value):
            data.clear()
            data.update(copy.deepcopy(value))
            return True

        memory.save.side_effect = save
        context = Mock()
        context.get_node_object.side_effect = lambda name: (
            SimpleNamespace(action=SimpleNamespace(param=SimpleNamespace(custom_action_param=PARAMS)))
            if name == ENTRY else SimpleNamespace(attach=PIPELINE[name]["attach"]))
        context.tasker.controller.post_screencap.return_value.wait.return_value.get.return_value = SimpleNamespace(size=1)
        context.run_action.return_value = SimpleNamespace(success=True)
        argv = SimpleNamespace(custom_action_param=PIPELINE["Arbitrage_Cooking_NubMenu_Doing"]["custom_action_param"],
                               task_detail=SimpleNamespace(task_id=103), box=[1, 2, 3, 4])
        stock._MADE_PENDING.clear()
        with patch.object(store, "PersistentStore", memory), \
                patch.object(stock, "sync_from_context", return_value=True), \
                patch.object(stock, "_current_recipe_materials", return_value=["蜂蜜"]), \
                patch.object(stock, "read_cooking_page",
                             return_value={"recipe": "香甜马卡龙", "owned": 0, "selected_count": 5}) as page:
            store.set_inventory_quantities({"香甜马卡龙": 0, "炒蘑菇": 0}, "bag_absent")
            store.save_cooking_stock_observation({"observed_at": "01", "materials": [
                {"name": "蜂蜜", "stock": 9}, {"name": "黄油", "stock": 3}]})
            stock.arbitrage_round.begin(object())
            for name in ("香甜马卡龙", "炒蘑菇"):                         # ① 在柜台没见到的
                stock.arbitrage_round.saw_absent(name, "2026-12-27")
            self.assertTrue(stock.CookingInventoryBoundary().run(context, argv))
            self.assertEqual(stock.arbitrage_round.absent_names("2026-12-27"), {"炒蘑菇"})     # 做了的 ④ 要再去看
            items = store.get_inventory_items()
            self.assertEqual(items["香甜马卡龙"]["quantity_status"], "unknown")
            self.assertEqual(items["蜂蜜"]["quantity_status"], "unknown")
            self.assertEqual((items["炒蘑菇"]["quantity"], items["黄油"]["quantity"]), (0, 3))
            self.assertEqual(stock._MADE_PENDING[103]["recipe"], "香甜马卡龙")
            self.assertEqual(context.tasker.controller.post_screencap.call_count, 1)  # 读页和认配方共用一张图
            # 菜名没读出：不知道做的是哪道，所有记着数的料理一起作废；食材照旧只动这道配方的。
            page.return_value = {"recipe": None, "owned": None, "selected_count": None}
            store.set_inventory_quantities({"香甜马卡龙": 7}, "cooking_detail")
            self.assertTrue(stock.CookingInventoryBoundary().run(context, argv))
            self.assertEqual(stock.arbitrage_round.absent_names("2026-12-27"), frozenset())
            items = store.get_inventory_items()
            self.assertEqual(items["香甜马卡龙"]["quantity_status"], "unknown")
            self.assertEqual(items["炒蘑菇"]["quantity_status"], "unknown")
            self.assertEqual(items["黄油"]["quantity"], 3)
            context.run_action.assert_called_with("Agt_Cooking_Commit_Click", box=argv.box)

    def test_numeric_reading_does_not_invent_zero_or_join_fragments(self):
        pattern = stock._NUMBER + "/" + stock._NUMBER
        self.assertEqual(stock._unique_parsed(["０／２"], pattern), (0, 2))
        self.assertEqual(stock._unique_parsed(["60,264/4"], pattern), (60264, 4))
        self.assertEqual(stock._unique_parsed(["60.264/4"], pattern), (60264, 4))  # 小逗号读成句点，整数里当千分位
        for texts in ([], ["0", "/2"], ["0/2", "8/2"], ["60.26/4"], ["0264/4"]):
            self.assertIsNone(stock._unique_parsed(texts, pattern))

    def test_task_isolation_and_latest_incomplete_observation(self):
        stock._save(1, {"recipe": "酱炒牛排", "complete": True})
        stock._save(2, {"recipe": "酱炒牛排", "complete": True})
        stock._save(1, {"recipe": "酱炒牛排", "complete": False})
        self.assertFalse(stock.get_cooking_stock(1)[0]["complete"])
        self.assertTrue(stock.get_cooking_stock(2)[0]["complete"])
        self.assertEqual(stock.get_cooking_stock(3), [])
        copy = stock.get_cooking_stock(2)
        copy.clear()
        self.assertEqual(len(stock.get_cooking_stock(2)), 1)

    def test_partial_ocr_and_empty_slots(self):
        texts = {PARAMS["recipe_node"]: ["酱炒牛排 ***", "★"], PARAMS["quantity_node"]: ["1个"]}
        for node, value in zip(PARAMS["material_nodes"], ["60264/4", "0/2", "4290/2"]):
            texts[node] = [value]
        candidates = [[{"name": name, "score": 0.99}] for name in ("兽肉", "西蓝花", "盐")] + [[], []]
        with patch.object(stock, "_match_materials", return_value=candidates):
            record = stock.collect_cooking_stock(FakeContext(texts), PARAMS, object())
            self.assertTrue(record["complete"], record)
            self.assertEqual(record["recipe"], "酱炒牛排")
            self.assertEqual(len(record["materials"]), 3)
            self.assertTrue(record["recognitions"])
            self.assertTrue(all(entry["reco_id"] is not None for entry in record["recognitions"]))
            self.assertEqual(record["materials"][1]["stock"], 0)
            texts[PARAMS["material_nodes"][1]] = []
            partial = stock.collect_cooking_stock(FakeContext(texts), PARAMS, object())
            self.assertFalse(partial["complete"])
            self.assertIsNone(partial["materials"][1]["stock"])
            self.assertEqual(partial["materials"][2]["stock"], 4290)
            texts[PARAMS["quantity_node"]] = ["10个"]
            batch = stock.collect_cooking_stock(FakeContext(texts), PARAMS, object())
            self.assertTrue(all(item["per_craft"] is None for item in batch["materials"]))

    def test_template_catalog_and_pipeline_wiring(self):
        templates = PIPELINE[PARAMS["template_node"]]["attach"]["templates"]
        self.assertEqual(len(templates), len(set(templates.values())))
        for path in templates.values():
            self.assertTrue((ROOT / "assets/resource/base/image" / path).is_file(), path)
        for node in ("Arbitrage_Cooking_SubMenu", "Arbitrage_Cooking_NubMenu_Max", "Arbitrage_Cooking_Doing_ReBack"):
            self.assertEqual(PIPELINE[node]["next"][0], ENTRY)
        for node in PARAMS["material_nodes"] + [PARAMS["recipe_node"], PARAMS["quantity_node"]]:
            self.assertNotIn("only_rec", PIPELINE[node])
            self.assertNotIn("next", PIPELINE[node])

    def test_summary_recognition_keeps_business_result_in_detail(self):
        payload = {
            "recipe": "酱炒牛排",
            "observed_at": "2026-09-08T02:00:00+00:00",
            "complete": False,
            "errors": ["slot_2:unreadable"],
            "materials": [{"name": "兽肉", "stock": 12, "match_candidates": []}],
        }
        result = stock.CookingStockSummary().analyze(
            None, SimpleNamespace(custom_recognition_param=json.dumps(payload, ensure_ascii=False))
        )
        self.assertEqual(result.detail["kind"], "cooking_stock_summary")
        self.assertEqual(result.detail["recipe"], "酱炒牛排")
        self.assertEqual(result.detail["errors"], ["slot_2:unreadable"])

    def test_summary_emitter_reuses_snapshot_and_passes_full_record(self):
        calls = []

        class SummaryContext:
            @staticmethod
            def run_recognition(name, image, pipeline_override=None):
                calls.append((name, image, pipeline_override))
                return SimpleNamespace(hit=True)

        image = SimpleNamespace(size=1)
        record = {"recipe": "recipe", "complete": True, "recognitions": [{"reco_id": 7}]}
        self.assertTrue(stock._emit_summary_detail(SummaryContext(), image, record))
        self.assertEqual(len(calls), 1)
        name, used_image, override = calls[0]
        self.assertEqual(name, stock._SUMMARY_NODE)
        self.assertIs(used_image, image)
        node = override[stock._SUMMARY_NODE]
        self.assertEqual(node["recognition"], "Custom")
        self.assertEqual(node["custom_recognition"], "CookingStockSummary")
        self.assertIs(node["custom_recognition_param"], record)

    def test_green_mask_recipes_use_single_hit_page_entries(self):
        recipes = {
            "Arbitrage_Cooking_B11": "洛克菲勒生蚝",
            "Arbitrage_Cooking_B12": "冰镇甜点",
            "Arbitrage_Cooking_B13": "炸猪排盖饭",
            "Arbitrage_Cooking_B14": "橄榄油意面",
            "Arbitrage_Cooking_B15": "汉堡排便当",
            "Arbitrage_Cooking_B16": "泰瑞丝派",
            "Arbitrage_Cooking_B17": "三明治便当",
            "Arbitrage_Cooking_B18": "手工蛋糕",
            "Arbitrage_Cooking_B19": "香甜马卡龙",
            "Arbitrage_Cooking_B20": "街头烤鸡肉串",
            "Arbitrage_Cooking_B21": "香草牛排",
        }
        menu = PIPELINE["Arbitrage_Cooking_MenuEnter"]["next"]
        for node, name in recipes.items():
            entry = f"{node}_Entry"
            self.assertIn(f"[JumpBack]{entry}", menu)
            self.assertEqual(PIPELINE[entry]["next"], [node, "[JumpBack]Arbitrage_Cooking_Swip_Page2"])
            self.assertEqual(PIPELINE[entry]["max_hit"], 1)
            data = PIPELINE[node]
            matcher = data["all_of"][0]
            self.assertTrue(matcher["green_mask"])
            self.assertEqual(matcher["template"], [f"Shop/RecipeList/料理_{name}.png"])
            self.assertTrue((ROOT / "assets/resource/base/image" / matcher["template"][0]).is_file())

    def test_recipe_pages_cover_every_selector_once(self):
        def entry_targets(hub):
            targets = []
            for ref in PIPELINE[hub]["next"]:
                entry = ref.removeprefix("[JumpBack]")
                if entry.endswith("_Entry"):
                    targets.append(PIPELINE[entry]["next"][0])
            return targets

        page_two = entry_targets("Arbitrage_Cooking_MenuEnter")
        page_one = entry_targets("Arbitrage_Cooking_Page1")
        selectors = {name for name, node in PIPELINE.items()
                     if node.get("next") == ["Arbitrage_Cooking_SubMenu"]}
        self.assertEqual(len(selectors), 25)
        self.assertEqual(len(page_two), 16)
        self.assertEqual(len(page_one), 9)
        self.assertEqual(len(page_two + page_one), len(set(page_two + page_one)))
        self.assertEqual(set(page_two + page_one), selectors)
        self.assertNotIn("Arbitrage_Cooking_A6", PIPELINE)
        for name in selectors:
            node = PIPELINE[name]
            self.assertEqual("[5级]" in node["focus"], name in page_two)
            entry = PIPELINE[f"{name}_Entry"]
            self.assertEqual(entry["max_hit"], 1)
            for template in node["all_of"][0]["template"]:
                self.assertTrue((ROOT / "assets/resource/base/image" / template).is_file(), template)
        self.assertEqual(PIPELINE["Arbitrage_Cooking_MenuEnter"]["next"][-1],
                         "[JumpBack]Arbitrage_Cooking_Page1")


def replay(images, negative_images):
    import numpy as np
    from PIL import Image
    from maa.controller import CustomController
    from maa.resource import Resource
    from maa.tasker import Tasker
    from maa.define import LoggingLevelEnum

    # 回放只验图像采集，不应读写开发者真实存档。
    stock.sync_from_context = lambda context, where="": True
    stock.save_cooking_stock_observation = lambda record: True

    class ScreenshotController(CustomController):
        def __init__(self, path):
            with Image.open(path) as source:
                self.image = np.asarray(source.convert("RGB"))[:, :, ::-1].copy()
            assert self.image.shape[:2] == (720, 1280)
            super().__init__()

        def connect(self):
            return True

        def request_uuid(self):
            return "cooking-stock-offline"

        def screencap(self):
            return self.image.copy()

        def reject_input(self, *args):
            raise AssertionError("Screenshot replay must never issue input")

        start_app = stop_app = click = swipe = touch_down = touch_move = touch_up = reject_input
        click_key = input_text = key_down = key_up = reject_input

    with tempfile.TemporaryDirectory(prefix="cooking-stock-verify-", ignore_cleanup_errors=True) as scratch:
        Tasker.set_log_dir(scratch)
        Tasker.set_stdout_level(LoggingLevelEnum.Off)
        resource = Resource()
        assert resource.post_bundle(ROOT / "assets/resource/base").wait().status.succeeded
        assert resource.register_custom_action("CookingStockSnapshot", stock.CookingStockSnapshot())
        assert resource.register_custom_recognition("CookingStockSummary", stock.CookingStockSummary())
        for image, should_trigger in [(path, True) for path in images] + [(path, False) for path in negative_images]:
            controller = ScreenshotController(image.resolve())
            assert controller.post_connection().wait().status.succeeded
            tasker = Tasker()
            assert tasker.bind(resource, controller)
            before = time.perf_counter()
            # 从父节点的 next 触发，验证真实候选分支；非红色画面应直接走空出口。
            result = tasker.post_task("test_cooking_stock", {
                "test_cooking_stock": {"next": [ENTRY, "test_cooking_stock_end"],
                                       "pre_delay": 0, "post_delay": 0},
                "test_cooking_stock_end": {"pre_delay": 0, "post_delay": 0},
                ENTRY: {"next": [], "on_error": [], "focus": {}},
            }).wait().get()
            assert result is not None and result.status.succeeded, image
            records = stock.get_cooking_stock(result.task_id)
            print(json.dumps({"image": image.name, "seconds": round(time.perf_counter() - before, 3),
                              "triggered": bool(records)}, ensure_ascii=False))
            if should_trigger:
                assert len(records) == 1 and records[0]["complete"], image
            else:
                assert records == [], image
        # Release native objects before cleaning up their log directory.
        del tasker, controller, resource
        Tasker.set_log_dir("")


class MadeContext(FakeContext):
    """料理详情页的假画面：每次截图取下一组文字（制作前一帧、制作后若干帧）。"""

    def __init__(self, frames):
        super().__init__()
        self.frames = list(frames)
        self.index = -1
        self.texts = self.frames[0]
        self.tasker = SimpleNamespace(stopping=False, controller=SimpleNamespace(post_screencap=self._capture))

    def _capture(self):
        self.index = min(self.index + 1, len(self.frames) - 1)
        self.texts = self.frames[self.index]
        return SimpleNamespace(wait=lambda: SimpleNamespace(get=lambda: SimpleNamespace(size=1)))


def page(name="甜蜜馬卡龍 *****", owned="持有20個食物", count="450個"):
    texts = {PARAMS["recipe_node"]: [name] if name else [], stock._OWNED_NODE: [owned, "立即恢復500生命力。"] if owned else [],
             PARAMS["quantity_node"]: [count] if count else []}
    return texts


class CookingMadeTests(unittest.TestCase):
    def setUp(self):
        stock._MADE_PENDING.clear()
        patcher = patch.object(stock.time, "sleep", lambda _: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_confirm(self, frames, task_id=101):
        context = MadeContext(frames)
        # 制作前那一帧：照 CookingInventoryBoundary 的做法截图、读制作页、记下。
        image = context.tasker.controller.post_screencap().wait().get()
        stock._remember(task_id, stock.read_cooking_page(context, PARAMS, image), PARAMS)
        argv = SimpleNamespace(task_detail=SimpleNamespace(task_id=task_id))
        with patch.object(stock, "sync_from_context", return_value=True),                 patch.object(stock, "save_cooking_made", return_value=True) as save:
            self.assertTrue(stock.CookingMadeConfirm().run(context, argv))
        return save

    def test_page_reading_uses_owned_line_and_selected_count(self):
        context = MadeContext([page()])
        self.assertEqual(stock.read_cooking_page(context, PARAMS, None),
                         {"recipe": "香甜马卡龙", "owned": 20, "selected_count": 450})

    def test_misread_dish_title_snaps_to_the_dish_catalog(self):
        """试跑10：「盧戈烤山蔘串」读成「盧戈烤山蓼串」，按料理名表认回卢戈山参烤串；认不出的当没读出。"""
        context = MadeContext([page(name="盧戈烤山蓼串 ****")])
        self.assertEqual(stock.read_cooking_page(context, PARAMS, None)["recipe"], "卢戈山参烤串")
        for name in ("盧戈烤山蓼蓼 *", "料理"):
            context = MadeContext([page(name=name)])
            self.assertIsNone(stock.read_cooking_page(context, PARAMS, None)["recipe"], name)
        texts = {PARAMS["recipe_node"]: ["盧戈烤山蓼串 ****"], PARAMS["quantity_node"]: ["1个"]}
        with patch.object(stock, "_match_materials", return_value=[[] for _ in PARAMS["material_nodes"]]):
            record = stock.collect_cooking_stock(FakeContext(texts), PARAMS, object())
        self.assertEqual(record["recipe"], "卢戈山参烤串")
        self.assertNotIn("recipe_unreadable", record["errors"])

    def test_owned_increase_equal_to_selected_is_consistent(self):
        save = self.run_confirm([page(), page(owned="持有470個食物")])
        record = save.call_args[0][0]
        self.assertEqual((record["recipe"], record["owned_before"], record["owned_after"], record["made"],
                          record["consistent"]), ("香甜马卡龙", 20, 470, 450, True))

    def test_stale_frame_is_reread_until_the_count_settles(self):
        save = self.run_confirm([page(), page(), page(owned="持有470個食物")])
        self.assertEqual(save.call_args[0][0]["made"], 450)

    def test_never_settling_is_recorded_as_inconsistent(self):
        with patch.object(stock, "_MADE_SETTLE_SECONDS", 0):
            save = self.run_confirm([page(), page(owned="持有400個食物")])
        record = save.call_args[0][0]
        self.assertEqual((record["made"], record["consistent"]), (380, False))

    def test_other_recipe_after_cooking_does_not_count(self):
        with patch.object(stock, "_MADE_SETTLE_SECONDS", 0):
            save = self.run_confirm([page(), page(name="炒蘑菇 *", owned="持有5個食物")])
        record = save.call_args[0][0]
        self.assertEqual((record["recipe"], record["owned_after"], record["made"], record["consistent"],
                          record["recipe_after"]), ("香甜马卡龙", None, None, False, "炒蘑菇"))

    def test_no_pending_reading_writes_nothing(self):
        argv = SimpleNamespace(task_detail=SimpleNamespace(task_id=5))
        with patch.object(stock, "save_cooking_made") as save:
            self.assertTrue(stock.CookingMadeConfirm().run(MadeContext([page()]), argv))
        save.assert_not_called()

    def test_unreadable_before_page_still_cooks(self):
        """制作前截图坏了：这次不记做了几个，「料理」照样点（走 CookingInventoryBoundary 本身）。"""
        context = Mock()
        context.get_node_object.side_effect = lambda name: (
            SimpleNamespace(action=SimpleNamespace(param=SimpleNamespace(custom_action_param=PARAMS)))
            if name == ENTRY else SimpleNamespace(attach=PIPELINE[name]["attach"]))
        context.tasker.controller.post_screencap.side_effect = RuntimeError("截图坏了")
        context.run_action.return_value = SimpleNamespace(success=True)
        argv = SimpleNamespace(custom_action_param=PIPELINE["Arbitrage_Cooking_NubMenu_Doing"]["custom_action_param"],
                               task_detail=SimpleNamespace(task_id=9), box=[1, 2, 3, 4])
        with patch.object(stock, "sync_from_context", return_value=True), \
                patch.object(stock, "get_inventory_items", return_value={}), \
                patch.object(stock, "invalidate_inventory_quantities", return_value=True):
            self.assertTrue(stock.CookingInventoryBoundary().run(context, argv))
        self.assertNotIn(9, stock._MADE_PENDING)
        context.run_action.assert_called_once_with("Agt_Cooking_Commit_Click", box=argv.box)

    def test_store_updates_recipe_fact_and_appends_event(self):
        from utils import inventory_store

        class Memory:
            data = {}
            _current_account_id = "7"

            @classmethod
            def load(cls):
                return copy.deepcopy(cls.data)

            @classmethod
            def save(cls, data):
                cls.data = copy.deepcopy(data)
                return True

        with patch.object(inventory_store, "PersistentStore", Memory):
            self.assertTrue(inventory_store.save_cooking_made({
                "recipe": "香甜马卡龙", "selected_count": 450, "owned_before": 20, "owned_after": 470,
                "made": 450, "consistent": True, "started_at": "s", "observed_at": "2026-11-13T00:00:00+00:00"}))
        inventory = Memory.data["arbitrage"]["inventory"]
        self.assertEqual(inventory["items"]["香甜马卡龙"]["quantity"], 470)
        self.assertEqual(inventory["items"]["香甜马卡龙"]["quantity_source"], "cooking_detail")
        event = inventory["events"][-1]
        self.assertEqual((event["kind"], event["made"], event["consistent"]), ("cooking_made", 450, True))

    def test_store_keeps_dish_unknown_when_reading_does_not_match(self):
        from utils import inventory_store

        class Memory:
            data = {}
            _current_account_id = "7"

            @classmethod
            def load(cls):
                return copy.deepcopy(cls.data)

            @classmethod
            def save(cls, data):
                cls.data = copy.deepcopy(data)
                return True

        with patch.object(inventory_store, "PersistentStore", Memory):
            self.assertTrue(inventory_store.invalidate_inventory_quantities(["香甜马卡龙"], "cooking_attempt"))
            self.assertTrue(inventory_store.save_cooking_made({   # 画面没刷新：读到的还是做前的 0
                "recipe": "香甜马卡龙", "selected_count": 450, "owned_before": 0, "owned_after": 0,
                "made": 0, "consistent": False, "started_at": "s", "observed_at": "2026-11-13T00:00:00+00:00"}))
        inventory = Memory.data["arbitrage"]["inventory"]
        self.assertEqual(inventory["items"]["香甜马卡龙"]["quantity_status"], "unknown")   # 不写成已知 0
        self.assertNotIn("quantity", inventory["items"]["香甜马卡龙"])
        event = inventory["events"][-1]
        self.assertEqual((event["kind"], event["owned_after"], event["consistent"]), ("cooking_made", 0, False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--images", nargs="+", type=Path)
    parser.add_argument("--negative-images", nargs="+", type=Path, help="不应触发采集的料理详情截图")
    args = parser.parse_args()
    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(case)
                               for case in (CookingStockTests, CookingMadeTests))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        sys.exit(1)
    if args.images or args.negative_images:
        replay(args.images or [], args.negative_images or [])
