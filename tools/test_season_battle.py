"""赛季活动 15 战「认战斗按钮」与「打输以后」的离线检查。

1. 识别词：「战斗」按钮的正则放过图标误读、挡住「快速战斗／自动战斗」；普通页标题认得出掉了「一」的繁体。
2. 接线：战斗模块的输赢出口都先看调用方锚点；15 战入口设战败锚点，魔兽两个入口把两个锚点清掉；
   新节点引用到的节点、模板图都存在。
3. 界面：选项只开关「停下来」那个节点，默认停下来（与加选项之前一样不动剩下的 AP）。
4. PC 覆盖包：all_of 是整组替换，项数与接口名要和 base 对得上；按钮框与阈值落在 12-30 实机量到的数之间。

跑法(仓库根):  python -m unittest tools.test_season_battle
"""

import json
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RES = ROOT / "assets/resource"


def load_bundle(pack):
    nodes = {}
    for f in sorted((RES / pack / "pipeline").glob("*.json")):
        nodes.update(json.loads(f.read_text(encoding="utf-8")))
    return nodes


BASE = load_bundle("base")
PC = json.loads((RES / "pc/pipeline/EventBattle.json").read_text(encoding="utf-8"))
UI = json.loads((ROOT / "assets/interface.json").read_text(encoding="utf-8"), strict=False)
NEW = [n for n in BASE if n.startswith(("SeasonEvent_Defeat_", "SeasonEvent_Refight_"))]
OPTION = "赛季活动打输以后"


def hit(node, text):
    return any(re.search(p, text) for p in BASE[node]["expected"])


def target_name(entry):
    return re.sub(r"^(\[JumpBack\]|\[Anchor\])+", "", entry)


def walk(reco):
    """逐层列出识别里的子项：节点名原样给出，内联识别给出 dict。"""
    for sub in [*reco.get("all_of", []), *reco.get("any_of", [])]:
        yield sub
        if isinstance(sub, dict):
            yield from walk(sub)


class ExpectedTest(unittest.TestCase):
    def test_battle_button(self):
        for text in ("战斗", "战斗1", "X战斗1", "戰鬥1", "戰鬥"):
            self.assertTrue(hit("SeasonEvent_NormlBattle", text), text)
        for text in ("快速战斗", "自动战斗", "快速戰鬥", "自動進行", "角色", "OFF"):
            self.assertFalse(hit("SeasonEvent_NormlBattle", text), text)

    def test_battle_button_reads_whole_row(self):
        # 只识别不检测（only_rec）时框里只能有这几个字，拉宽后必须关掉
        self.assertNotIn("only_rec", BASE["SeasonEvent_NormlBattle"])
        x, _, w, _ = BASE["SeasonEvent_NormlBattle"]["roi"]
        for left, right in ((890, 931), (970, 1047), (936, 1013), (1033, 1116)):  # 四种位置（12-30 ADB 实测）
            self.assertTrue(x <= left and right <= x + w)

    def test_normal_title(self):
        for text in ("普通战斗", "一般戰鬥", "般戰鬥"):
            self.assertTrue(hit("Rec_EnterlBattle_IsNomarl", text), text)
        for text in ("挑战战斗", "挑戰戰鬥"):
            self.assertFalse(hit("Rec_EnterlBattle_IsNomarl", text), text)


class WiringTest(unittest.TestCase):
    def test_battle_exits(self):
        self.assertEqual(BASE["AutoBattle_Settlement_Victory"]["next"][0], "[Anchor]BattleVictory")
        self.assertEqual(BASE["AutoBattle_Settlement_Defeat"]["next"][0], "[Anchor]BattleDefeat")
        self.assertEqual(BASE["Event_Battle_Hub"]["anchor"]["BattleDefeat"], "SeasonEvent_Defeat_Back")
        for name in ("Event_Mamono_Switch", "SeasonEvent_ReMamono_Switch"):
            anchor = BASE[name]["anchor"]
            self.assertEqual((anchor["BattleDefeat"], anchor["BattleVictory"]), ("", ""), name)
            self.assertIn("MamonoCycle_Mark", anchor)
        for target in BASE["SeasonEvent_Refight_Battle"]["anchor"].values():
            self.assertIn(target, BASE)
        for anchor in ("BattleVictory", "BattleDefeat"):
            self.assertNotIn(anchor, BASE)  # 锚点名不能与实体节点重名

    def test_references_exist(self):
        for name in NEW:
            node = BASE[name]
            self.assertNotIn("on_error", node, name)
            for entry in node.get("next", []):
                self.assertIn(target_name(entry), BASE, f"{name}.next -> {entry}")
            for sub in walk(node):
                if isinstance(sub, str):
                    self.assertIn(sub, BASE, name)

    def test_loops_are_bounded(self):
        # 自己接自己的点击节点必须有次数上限，点不动时不会一直点下去
        for name in NEW:
            node = BASE[name]
            if name in map(target_name, node.get("next", [])) and "TurnBack" not in json.dumps(node.get("any_of", "")):
                self.assertIn("max_hit", node, name)

    def test_clicks_are_retried(self):
        # PC 偶尔吞掉一次点击：点完还要接着走的节点，next 里都得有自己
        for name in NEW:
            node = BASE[name]
            if node.get("action") == "Click" and node.get("next"):
                self.assertIn(name, map(target_name, node["next"]), name)

    def test_templates_exist(self):
        for pack, nodes in (("base", BASE), ("pc", PC)):
            for name in NEW:
                node = nodes.get(name, {})
                for reco in [node, *(s for s in walk(node) if isinstance(s, dict))]:
                    for image in reco.get("template", []):
                        self.assertTrue((RES / pack / "image" / image).is_file(), f"{pack} {name} {image}")


class OptionTest(unittest.TestCase):
    def test_option_only_toggles_stop(self):
        task = next(t for t in UI["task"] if t["entry"] == "Event_HomePage")
        self.assertIn(OPTION, task["option"])
        option = UI["option"][OPTION]
        states = {}
        for case in option["cases"]:
            self.assertEqual(list(case["pipeline_override"]), ["SeasonEvent_Defeat_Stop"])
            self.assertEqual(list(case["pipeline_override"]["SeasonEvent_Defeat_Stop"]), ["enabled"])
            states[case["name"]] = case["pipeline_override"]["SeasonEvent_Defeat_Stop"]["enabled"]
        self.assertEqual(sorted(states.values()), [False, True])
        self.assertTrue(states[option["default_case"]])
        self.assertTrue(BASE["SeasonEvent_Defeat_Stop"]["enabled"])
        self.assertEqual(BASE["SeasonEvent_Defeat_Back"]["next"][0], "SeasonEvent_Defeat_Stop")


class PcOverlayTest(unittest.TestCase):
    def test_overrides_match_base(self):
        for name in (n for n in PC if n in NEW or n == "SeasonEvent_NormlBattle"):
            self.assertIn(name, BASE)
            if "all_of" in PC[name]:
                key = [s if isinstance(s, str) else (s["recognition"], s.get("sub_name")) for s in PC[name]["all_of"]]
                base = [s if isinstance(s, str) else (s["recognition"], s.get("sub_name")) for s in BASE[name]["all_of"]]
                self.assertEqual(key, base, name)

    def test_battle_button_reads_whole_row(self):
        x, _, w, _ = PC["SeasonEvent_NormlBattle"]["roi"]
        for left, right in ((840, 906), (951, 1016), (884, 948), (1006, 1069)):  # 「戰鬥」四种位置
            self.assertTrue(x <= left and right <= x + w)
        self.assertLessEqual(x, 714)  # 「快速戰鬥」最左处，切进去会只剩「戰鬥」

    def test_thresholds_between_measured(self):
        # 三星行最低 0.971，两星、灰星、底图最高 0.927；小星标三行最少 122、两行最多 92（1080p 与 720p 窗口）
        stars = (PC["SeasonEvent_Defeat_PickStar"], PC["SeasonEvent_Defeat_PickQuick"]["all_of"][-1])
        for node in stars:
            self.assertTrue(0.927 < node["threshold"] < 0.971)
        self.assertTrue(92 < PC["SeasonEvent_Refight_Battle"]["all_of"][-1]["count"] < 122)


if __name__ == "__main__":
    unittest.main()
