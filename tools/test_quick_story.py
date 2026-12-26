"""快速剧情推进（独立 task「[手动]快速剧情推进」）的离线检查。

1. QuickStoryRange 的纯函数 quick_story_patches：三类编号 → 编号 OCR 的 expected；没填的类别关掉两个轮次项。
2. 静态接线：QuickStory 节点引用到的节点都存在；py 写死的节点名、interface 注入的 attach 键与 JSON 对得上；
   PC 覆盖包只覆盖 base 里已有的节点；队列六项按「困难三类 → 极难三类」排列，每项的锚点指向本行与本难度的挑卡节点。
3. 自动战斗模块：胜利出口有「离开」，战败先走调用方锚点 BattleDefeat。

跑法(仓库根):  python -m unittest tools.test_quick_story
"""

import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))

from action.string_processor import QUICK_STORY_PACKS, quick_story_patches  # noqa: E402


def load_bundle(pack):
    nodes = {}
    for f in sorted((ROOT / "assets/resource" / pack / "pipeline").glob("*.json")):
        nodes.update(json.loads(f.read_text(encoding="utf-8")))
    return nodes


BASE = load_bundle("base")
PC = json.loads((ROOT / "assets/resource/pc/pipeline/QuickStory.json").read_text(encoding="utf-8"))
QS = json.loads((ROOT / "assets/resource/base/pipeline/QuickStory.json").read_text(encoding="utf-8"))


def target_name(entry):
    return re.sub(r"^(\[JumpBack\]|\[Anchor\])+", "", entry)


class RangePatchTest(unittest.TestCase):
    def test_ranges_become_expected(self):
        patches, filled = quick_story_patches({"StoryPack": "1,3~5", "CharacterPack": "", "ShopPack": "2"})
        self.assertEqual(patches["Sub_QuickStory_StoryNum"], {"expected": ["^(?:1|3|4|5)$"]})
        self.assertEqual(patches["Sub_QuickStory_ShopNum"], {"expected": ["^(?:2)$"]})
        self.assertEqual(patches["QuickStory_Hard_Character"], {"enabled": False})
        self.assertEqual(patches["QuickStory_VeryHard_Character"], {"enabled": False})
        self.assertNotIn("Sub_QuickStory_CharacterNum", patches)
        self.assertEqual(len(filled), 2)

    def test_regex_matches_only_listed_numbers(self):
        patches, _ = quick_story_patches({"StoryPack": "1,12"})
        pattern = re.compile(patches["Sub_QuickStory_StoryNum"]["expected"][0])
        for text, hit in (("1", True), ("12", True), ("11", False), ("2", False), ("21", False), ("", False)):
            self.assertEqual(bool(pattern.search(text)), hit, text)

    def test_nothing_filled(self):
        patches, filled = quick_story_patches({"StoryPack": " ", "CharacterPack": "abc"})
        self.assertEqual(filled, [])
        self.assertTrue(all(p == {"enabled": False} for p in patches.values()))
        self.assertEqual(len(patches), 6)


class WiringTest(unittest.TestCase):
    def test_py_node_names_exist(self):
        for key, _, num_node, items in QUICK_STORY_PACKS:
            self.assertIn(num_node, QS)
            for item in items:
                self.assertIn(item, QS)
            self.assertIn(key, QS["QuickStory_Start"]["attach"])

    def test_references_exist(self):
        anchors = {"StoryPick_Row", "StoryPick_Card", "BattleDefeat", "BackToPack"}
        sub_names = {"Label", "Button"}
        for name, node in QS.items():
            for field in ("next", "on_error"):
                for entry in node.get(field, []):
                    target = target_name(entry)
                    if entry.startswith("[Anchor]") or "[Anchor]" in entry:
                        self.assertIn(target, anchors, name)
                    else:
                        self.assertIn(target, BASE, f"{name}.{field} -> {target}")
            for sub in node.get("all_of", []):
                if isinstance(sub, str):
                    self.assertIn(sub, BASE, name)
            roi = node.get("roi")
            if isinstance(roi, str) and not roi.startswith("[Anchor]"):
                self.assertTrue(roi in BASE or roi in sub_names, f"{name}.roi -> {roi}")

    def test_pc_overrides_existing_nodes(self):
        for name in PC:
            self.assertIn(name, QS, name)

    def test_queue_order_and_anchors(self):
        items = [target_name(e) for e in QS["QuickStory_Main"]["next"][:-1]]
        expected = [f"QuickStory_{d}_{c}" for d in ("Hard", "VeryHard") for c in ("Story", "Character", "Shop")]
        self.assertEqual(items, expected)
        for item in items:
            _, diff, cat = item.split("_")
            node = QS[item]
            self.assertEqual(node["max_hit"], 1)
            self.assertEqual(node["anchor"]["StoryPick_Row"], f"QuickStory_{cat}_Row")
            self.assertEqual(node["anchor"]["StoryPick_Card"], f"QuickStory_{cat}_{diff}")
            self.assertEqual(
                node["custom_action_param"]["node_name"],
                [f"QuickStory_{cat}_{diff}", "QuickStory_Lift", "QuickStory_Rewind"],
            )
            pick = QS[f"QuickStory_{cat}_{diff}"]
            self.assertEqual(pick["all_of"][0], f"QuickStory_{cat}_Row")
            self.assertEqual(pick["all_of"][-1], f"Sub_QuickStory_{cat}Num")
            label = " ".join(pick["all_of"][1]["expected"])
            if diff == "Hard":
                self.assertIn("可进行困难难度", label)
                self.assertIn("可進行困難難度", label)
            else:
                self.assertIn("可进行极难难度", label)
                self.assertIn("可進行超困難難度", label)

    def test_lift_once_per_item_then_rewind_at_row_end(self):
        """回珍藏集会停在刚打完的卡带上：每项只第一次拖回行首；翻到行尾回行首补扫一次再结束。"""
        self.assertEqual(QS["QuickStory_Lift"]["max_hit"], 1)
        for cat in ("Story", "Character", "Shop"):
            self.assertEqual(QS[f"QuickStory_{cat}_Row"]["next"], ["QuickStory_Lift", "QuickStory_Scan"])
        self.assertEqual(QS["QuickStory_Next"]["on_error"], ["QuickStory_Rewind", "QuickStory_RowDone"])
        rewind = QS["QuickStory_Rewind"]
        self.assertEqual(rewind["max_hit"], 1)
        self.assertEqual(rewind["custom_action_param"]["node_name"], ["QuickStory_Lift"])
        self.assertEqual(rewind["next"], ["QuickStory_Lift"])

    def test_interface_injects_attach_keys(self):
        interface = json.loads((ROOT / "assets/interface.json").read_text(encoding="utf-8"), strict=False)
        option = interface["option"]["快速剧情卡带编号"]
        attach = option["pipeline_override"]["QuickStory_Start"]["attach"]
        self.assertEqual(set(attach), {key for key, *_ in QUICK_STORY_PACKS})
        names = {i["name"] for i in option["inputs"]}
        for value in attach.values():
            self.assertIn(value.strip("{}"), names)

    def test_standalone_task(self):
        """独立 task（不再挂在半自动作业下）：入口先查 Agent 通信再进 QuickStory_Start。"""
        interface = json.loads((ROOT / "assets/interface.json").read_text(encoding="utf-8"), strict=False)
        task = next(t for t in interface["task"] if t["entry"] == "QuickStory_Entry")
        self.assertEqual(task["option"], ["快速剧情卡带编号"])
        self.assertEqual(QS["QuickStory_Entry"]["next"], ["Env_AgentLost_Stop", "QuickStory_Start"])
        self.assertNotEqual(QS["QuickStory_Start"].get("enabled"), False)
        self.assertNotIn("QuickStory_Start", BASE["SemiAuto_HomePage"]["next"])
        semi = json.dumps(interface["option"]["半自动作业"], ensure_ascii=False)
        self.assertNotIn("QuickStory", semi)
        tools = next(p for p in interface["preset"] if p["name"] == "小工具")
        self.assertIn(task["name"], [t["name"] for t in tools["task"]])


class UnlockNoticeTest(unittest.TestCase):
    """打完某难度主线后第一次回主页弹「主线任务解锁／狩猎场解锁」，公共返回都要能关掉。"""

    def test_wired_into_common_returns(self):
        jump = "[JumpBack]Global_UnlockNotice_Close"
        pc_global = json.loads((ROOT / "assets/resource/pc/pipeline/Global.json").read_text(encoding="utf-8"))
        for name in ("Global_ToHomePage_Round", "Global_BackToPve_Anc", "Global_BackToPve_1#", "Global_BackToPve_2#"):
            self.assertIn(jump, BASE[name]["next"], name)
        for name in ("Global_ToHomePage_Round", "Global_BackToPve_Anc"):
            self.assertIn(jump, pc_global[name]["next"], f"pc {name}")
        self.assertIn(jump, QS["QuickStory_Shelf"]["next"])
        round_next = BASE["Global_ToHomePage_Round"]["next"]
        self.assertLess(round_next.index(jump), round_next.index("Global_ToHomePage_HomeButton"))
        node = BASE["Global_UnlockNotice_Close"]
        self.assertEqual(node["all_of"][0], "Rec_HomePage_GA_Ocr")
        self.assertGreater(node["pre_delay"], 0)


class AutoBattleTest(unittest.TestCase):
    def test_victory_leave_and_defeat_anchor(self):
        victory = BASE["AutoBattle_Settlement_Victory"]
        self.assertIn("AutoBattle_Egress_Leave", victory["next"])
        leave = [re.compile(p) for p in BASE["AutoBattle_Egress_Leave"]["expected"]]
        for text in ("离开", "離開", "雕開"):  # PC 上「離」常被读成「雕」（12-14）
            self.assertTrue(any(p.search(text) for p in leave), text)
        self.assertIn("MISSION COMPLETED", victory["expected"])
        self.assertEqual(BASE["AutoBattle_Settlement_Defeat"]["next"][0], "[Anchor]BattleDefeat")
        self.assertEqual(QS["QuickStory_Start"]["anchor"]["BattleDefeat"], "QuickStory_Defeat")
        self.assertEqual(QS["QuickStory_Defeat"]["action"], "StopTask")


if __name__ == "__main__":
    unittest.main()
