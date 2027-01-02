"""赛季活动 15 战「认战斗按钮」与「打输以后」的离线检查。

1. 识别词：「战斗」按钮的正则放过图标误读、挡住「快速战斗／自动战斗」；普通页标题认得出掉了「一」的繁体。
2. 接线：战斗模块的输赢出口都先看调用方锚点；15 战入口设战败锚点，魔兽两个入口把两个锚点清掉；
   新节点引用到的节点、模板图都存在。
3. 界面：选项是一个开关，只翻「改打三星关」的入口节点；默认关＝停下来（与加选项之前一样不动剩下的 AP），
   关着时后面几步一步都走不到。
4. PC 覆盖包：all_of 是整组替换，项数与接口名要和 base 对得上；按钮框与阈值落在 12-30 实机量到的数之间。
5. 免费 AP：没加购与加购后两种排版都读得到，读不到免费 AP 就不许点「战斗」（否则会扣加购的）。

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
OPTION = "赛季活动打输以后-停下|改打三星关"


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
        self.assertEqual(
            BASE["SeasonEvent_Refight_Battle"]["anchor"],
            {"BattleVictory": "SeasonEvent_Refight_Back", "BattleDefeat": "SeasonEvent_Refight_Lost"},
        )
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
            if name in map(target_name, BASE[name].get("next", [])):
                self.assertIn("max_hit", BASE[name], name)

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


class FreeApTest(unittest.TestCase):
    """右上角 AP：没加购是「0/5」，加购过是「0/5 +5」、整体往左挪（2027-01-02 两端实拍）。一个框罩住两种，只看斜杠前一位数。"""

    # 实际读到过的字：加购后常和 +N 连成一段，货币尾数、AP 图标偶尔粘在前面，正上方是倒计时
    TEXTS = {
        "用完": ("0/5", "0/5 +4", "0/5+5", "7,5000/5"),
        "还有": ("1/5", "5/5", "5/5+5", "25/5"),
        "都不是": ("+5", "7,500", "20:52", "10:55"),
    }
    # 「N/5」三个字的左右边（没加购、+5、+10，末一个按位移推）；货币数字的右边
    SPANS = {"base": ((1145, 1170), (1103, 1129), (1092, 1118)), "pc": ((1167, 1189), (1131, 1155), (1123, 1145))}
    CURRENCY = {"base": 1093, "pc": 1124}

    @staticmethod
    def guard(nodes):
        """续战前「免费 AP 还有」那一项。"""
        return next(s for s in nodes["SeasonEvent_Refight_Battle"]["all_of"] if isinstance(s, dict) and s["recognition"] == "OCR")

    def test_texts(self):
        full, empty = (BASE[f"SeasonEvent_Battle_Recon_AP_{n}"]["expected"] for n in ("Full", "Empty"))
        for expected, want in ((empty, self.TEXTS["用完"]), (self.guard(BASE)["expected"], self.TEXTS["还有"])):
            hits = [t for group in self.TEXTS.values() for t in group if any(re.search(e, t) for e in expected)]
            self.assertEqual(hits, list(want))
        self.assertEqual([t for t in self.TEXTS["还有"] if re.search(full[0], t)], ["5/5", "5/5+5", "25/5"])
        self.assertEqual(self.guard(PC)["expected"], self.guard(BASE)["expected"])

    def test_one_box_covers_both_layouts(self):
        for pack, nodes in (("base", BASE), ("pc", PC)):
            rois = [nodes[f"SeasonEvent_Battle_Recon_AP_{n}"]["roi"] for n in ("Full", "Empty")] + [self.guard(nodes)["roi"]]
            self.assertEqual(rois, rois[:1] * 3, pack)
            x, _, w, _ = rois[0]
            for left, right in self.SPANS[pack]:
                self.assertTrue(x <= left and right <= x + w, pack)
            self.assertGreaterEqual(x, self.CURRENCY[pack] - 4, pack)  # 罩进货币数字就会粘成「2725/5」
        # 框比字大，要开检测自己找字；只识别时有一期的 1/5 会读成 175
        for node in (BASE["SeasonEvent_Battle_Recon_AP_Full"], BASE["SeasonEvent_Battle_Recon_AP_Empty"], self.guard(BASE), self.guard(PC)):
            self.assertNotIn("only_rec", node)

    def test_checked_again_after_picking(self):
        # 每打完一回都跳回最新一关、要重新选关：选完先看 AP，再决定扫还是打
        self.assertEqual(BASE["SeasonEvent_Defeat_PickStar"]["next"][0], "SeasonEvent_Refight_Done")


class OptionTest(unittest.TestCase):
    def test_switch_only_opens_fallback(self):
        task = next(t for t in UI["task"] if t["entry"] == "Event_HomePage")
        self.assertIn(OPTION, task["option"])
        option = UI["option"][OPTION]
        self.assertEqual((option["type"], option["default_case"]), ("switch", "No"))
        overrides = {case["name"]: case["pipeline_override"] for case in option["cases"]}
        self.assertEqual(overrides, {"No": {}, "Yes": {"SeasonEvent_Defeat_Fallback": {"enabled": True}}})
        # 两个节点认的是同一行字，开着时要轮得到 Fallback，它就得排在前面
        order = BASE["SeasonEvent_Defeat_Back"]["next"]
        self.assertEqual(order[:2], ["SeasonEvent_Defeat_Fallback", "SeasonEvent_Defeat_Stop"])

    def test_off_cannot_reach_fallback(self):
        # 关着时从战败出口沿 next 走，碰不到选关、续战、换难度任何一步：哪次识别漏了也不会动剩下的 AP
        self.assertEqual(self.reachable(opened=False), {"SeasonEvent_Defeat_Back", "SeasonEvent_Defeat_Stop"})
        self.assertEqual(self.reachable(opened=True), set(NEW))

    @staticmethod
    def reachable(opened):
        """从战败出口沿 next 和锚点能走到的新节点；opened=False 时按节点自己写的 enabled 走。"""
        seen, todo = set(), ["SeasonEvent_Defeat_Back"]
        while todo:
            name = todo.pop()
            if name in seen or name not in NEW or not (opened or BASE[name].get("enabled", True)):
                continue
            seen.add(name)
            todo += map(target_name, BASE[name].get("next", []))
            todo += BASE[name].get("anchor", {}).values()
        return seen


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
