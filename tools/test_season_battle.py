"""赛季活动 15 战「认战斗按钮」与「打输以后」的离线检查。

1. 识别词：「战斗」按钮的正则放过图标误读、挡住「快速战斗／自动战斗」；普通页标题认得出掉了「一」的繁体。
2. 接线：战斗模块的输赢出口都先看调用方锚点；15 战入口设战败锚点，魔兽两个入口把两个锚点清掉；
   新节点引用到的节点、模板图都存在。
3. 界面：选项是一个开关，只翻「改打三星关」的入口节点；默认关＝停下来（与加选项之前一样不动剩下的 AP），
   关着时后面几步一步都走不到。
4. PC 覆盖包：all_of 是整组替换，项数与接口名要和 base 对得上；按钮框与阈值落在 12-30 实机量到的数之间。
5. 免费 AP：没加购与加购后两种排版都读得到，读不到免费 AP 就不许点「战斗」（否则会扣加购的）。
6. 推关：没打过的关用游戏自带的自动战斗连打；「仅使用免费活动AP」开着才开打，右下还是「结束自动战斗」就等着。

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
PUSH = [n for n in BASE if n.startswith("SeasonEvent_Push_")]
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
        for name in NEW + PUSH:
            node = BASE[name]
            if "on_error" in node:  # 只有关弹窗用得着；写了就得配超时、末位留静默退栈，且不和 next 指同一处
                self.assertIn(name, ("SeasonEvent_Push_Open", "SeasonEvent_Push_Max"))
                self.assertEqual((node["on_error"][-1], node["timeout"]), ("Global_Null", 10000), name)
                self.assertFalse(set(node["on_error"]) & set(map(target_name, node["next"])), name)
            for entry in node.get("next", []):
                self.assertIn(target_name(entry), BASE, f"{name}.next -> {entry}")
            for sub in walk(node):
                if isinstance(sub, str):
                    self.assertIn(sub, BASE, name)

    def test_loops_are_bounded(self):
        # 自己接自己的点击节点必须有次数上限，点不动时不会一直点下去
        for name in NEW + PUSH:
            if name in map(target_name, BASE[name].get("next", [])):
                self.assertIn("max_hit", BASE[name], name)

    def test_clicks_are_retried(self):
        # PC 偶尔吞掉一次点击：点完还要接着走的节点，next 里都得有自己
        for name in NEW + PUSH:
            node = BASE[name]
            if name == "SeasonEvent_Push_Max":  # 没点到只是少打几场：打完 1 场回关卡页还会再来
                continue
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

    LEFT, EMPTY = (f"SeasonEvent_Battle_Recon_AP_{n}" for n in ("Left", "Empty"))

    def test_texts(self):
        for name, want in ((self.EMPTY, self.TEXTS["用完"]), (self.LEFT, self.TEXTS["还有"])):
            self.assertEqual([t for group in self.TEXTS.values() for t in group if hit(name, t)], list(want), name)

    def test_one_box_covers_both_layouts(self):
        for pack, nodes in (("base", BASE), ("pc", PC)):
            self.assertEqual(nodes[self.LEFT]["roi"], nodes[self.EMPTY]["roi"], pack)
            x, _, w, _ = nodes[self.LEFT]["roi"]
            for left, right in self.SPANS[pack]:
                self.assertTrue(x <= left and right <= x + w, pack)
            self.assertGreaterEqual(x, self.CURRENCY[pack] - 4, pack)  # 罩进货币数字就会粘成「2725/5」
        for name in (self.LEFT, self.EMPTY):  # 框比字大，要开检测自己找字；只识别时有一期的 1/5 会读成 175
            self.assertNotIn("only_rec", BASE[name])

    def test_every_fight_checks_free_ap(self):
        # 关卡页上点「战斗」的只有这两处，都要先读到还有免费 AP；PC 覆盖 all_of 时不能漏掉
        for nodes, name in ((BASE, "Event_Battle_TabAutoBattle_Battle"), (BASE, "SeasonEvent_Refight_Battle"), (PC, "SeasonEvent_Refight_Battle")):
            self.assertIn(self.LEFT, nodes[name]["all_of"], name)
        self.assertNotIn("all_of", PC.get("Event_Battle_TabAutoBattle_Battle", {}))
        # 赢了先回关卡页再看 AP：「前往下一个战斗」不管免费还是加购都照扣
        self.assertEqual(BASE["Event_Battle_TabAutoBattle_Battle"]["anchor"], {"BattleVictory": "SeasonEvent_Push_Back"})

    def test_done_only_on_stage_page(self):
        # 胜利页右上也有 AP：「返回」没点到、AP 又是 0 时，不能在胜利页上就收工
        self.assertIn({"recognition": "And", "all_of": ["Event_Battle_IsMenu", self.EMPTY]}, BASE["SeasonEvent_Refight_Done"]["any_of"])
        self.assertNotIn(self.EMPTY, BASE["SeasonEvent_Refight_Done"]["any_of"])

    def test_checked_again_after_picking(self):
        # 每打完一回都跳回最新一关、要重新选关：选完先看 AP，再决定扫还是打
        self.assertEqual(BASE["SeasonEvent_Defeat_PickStar"]["next"][0], "SeasonEvent_Refight_Done")


class PushTest(unittest.TestCase):
    """推关：游戏自带的「自动战斗」（2027-01-02 安卓实机走通；繁体取自游戏文本库，PC 打的过程没见过）。"""

    P = "SeasonEvent_Push_"
    YELLOW, GREY = "Rec_SliderSwitch_YewOn_Clr", "Rec_SliderSwitch_GryOff_Clr"

    def needs(self, name):
        """识别里要同时成立的全部子项，借用的节点也展开。"""
        for sub in BASE[name].get("all_of", []):
            yield sub
            if isinstance(sub, str):
                yield from self.needs(sub)
            else:
                yield from (s for s in walk(sub))

    def test_tried_before_old_button(self):
        for name in ("Event_Battle_TabAutoBattle_General", "Event_Battle_TabAutoBattle_Challenge"):
            self.assertEqual(BASE[name]["next"], [self.P + "Open", "Event_Battle_TabAutoBattle_Battle"], name)

    def test_toggle_read_by_label(self):
        # 胜利页右下也有「OFF」，「返回」没点到时会误认；开关底下的字只有关卡页有，弹窗盖着时变暗
        label, bright = BASE[self.P + "Open"]["all_of"]
        for text, want in (("自动战斗", True), ("自動進行", True), ("OFF", False), ("战斗1", False)):
            self.assertEqual(any(re.search(p, text) for p in label["expected"]), want, text)
        self.assertEqual((label["sub_name"], bright), ("OCR", "Sub_Ocr_Enable_Clr"))
        # 点的是字上方的开关：字框平移后要落在开关里（安卓、PC 实拍）
        dx, dy, dw, dh = BASE[self.P + "Open"]["target_offset"]
        for (x, y, w, h), (x1, y1, x2, y2) in (((1072, 664, 74, 21), (1069, 625, 1152, 662)), ((1104, 670, 63, 21), (1103, 641, 1173, 671))):
            self.assertTrue(x1 <= x + dx and y1 <= y + dy and x + dx + w + dw <= x2 and y + dy + h + dh <= y2)

    def test_fights_only_with_free_slider_on(self):
        for name in ("Max", "Start"):
            self.assertIn(self.YELLOW, list(self.needs(self.P + name)), name)
        for name in ("FreeOn", "NoFree"):  # 还是灰的才点、才取消：淡入途中两种颜色都认不到，接着等
            self.assertIn(self.GREY, list(self.needs(self.P + name)), name)
        # 开打只有一条路：弹窗 → MAX → 战斗；点不开滑块就取消，取消后不再往下走
        leads = [n for n in BASE if self.P + "Start" in map(target_name, BASE[n].get("next", []))]
        self.assertEqual(leads, [self.P + "Max", self.P + "Start"])
        self.assertEqual(BASE[self.P + "FreeOn"]["next"][-1], self.P + "NoFree")
        self.assertNotIn("next", BASE[self.P + "NoFree"])

    def test_waits_for_button_not_victory(self):
        for text in ("结束自动战斗", "結束自動進行"):
            self.assertTrue(hit(self.P + "Running", text), text)
        for text in ("自动战斗中", "返回", "前往下一个战斗", "OFF", "重新挑战"):
            self.assertFalse(hit(self.P + "Running", text), text)
        self.assertNotIn("action", BASE[self.P + "Running"])
        steps = BASE[self.P + "Start"]["next"]
        self.assertFalse({"AutoBattle_Entry", "AutoBattle_Settlement_Victory"} & set(map(target_name, steps)))
        # 收场先认；潜力锁定弹窗盖着时底下的「结束自动战斗」还读得到，要排在它前面
        order = [steps.index(s) for s in ("AutoBattle_Settlement_Defeat", self.P + "Back", "[JumpBack]AutoBattle_PotentialLock_Msg", "[JumpBack]" + self.P + "Running")]
        self.assertEqual(order, sorted(order))

    def test_start_button_text(self):
        go = BASE[self.P + "Start"]["all_of"][1]["expected"]
        for text, want in (("战斗1", True), ("戰鬥5", True), ("动进行下一场战斗。", False), ("通關後將自動進行下一場戰鬥。", False), ("取消", False)):
            self.assertEqual(any(re.search(p, text) for p in go), want, text)

    def test_boxes_cover_both_ends(self):
        # (节点, 哪一项, 安卓字框, PC 字框)；PC 的「結束自動進行」按右下角锚定、缩 1.2 倍推算
        for name, item, *boxes in (
            ("Open", 0, (1072, 664, 74, 21), (1104, 670, 63, 21)),
            ("Max", 2, (781, 283, 52, 25), (758, 308, 42, 20)),
            ("Start", 1, (664, 572, 79, 27), (661, 527, 61, 18)),
            ("Running", None, (1104, 644, 100, 20), (1133, 656, 84, 17)),
        ):
            self.assertNotIn(self.P + name, PC)
            x, y, w, h = (BASE[self.P + name] if item is None else BASE[self.P + name]["all_of"][item])["roi"]
            for bx, by, bw, bh in boxes:
                self.assertTrue(x <= bx and y <= by and bx + bw <= x + w and by + bh <= y + h, name)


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
