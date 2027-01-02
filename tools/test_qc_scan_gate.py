"""Offline checks for the per-run category scan gate and probe completion routing.

背景：Collect_FeatureSwitch_StoryPack / _CharacterPack /
_EvenPack 上游写死 max_hit:1 —— 一个 task 内每个分类**只能进入一次**。那唯一一次
若被空跑浪费(停止任务时脚本正在进卡带、重跑后残留载入态，分支空等 15s 就退栈)，
本轮该类再也进不去，调度器只能落到还没用过的活动分支(实测 10:46:49 直接去活动)。

修法三部分，本测试各锁一层：
  1. 静态接线：三个分支 max_hit==3 + CheckTag(QC_*_Scanned)；触底和滑动上限
     共用 PackScan_End，只更新本轮标记，不写完成存档；Mark 节点必须带
     「快速卡带列表开着」前置判据(否则 2026-10-07 那个「列表没开→空滑→误判触底」
     的 bug 会升级成整类跳过)；两个任务入口先检查通信，Reset 节点挂在采集流程首位
     (每周模式先经 Collect_OnlyOnce_Switch 检查本周期)。
  2. 状态机：用 agent/recognition/counter.py 的**真实** CheckTag/UpdateTag/ResetTag
     跑准入判定，回归四个场景。
  3. max_hit 封顶：第 4 次不再进入(防死循环)。
  4. 2026-10-11 名单维护链 + 目标选择器：调度器只执行；排除 → 自选采集范围(全局) / 调试直采 汇到
     Collect_PackType_Select，它按「运行态启用的具名卡带 − 本周已完成」关掉没活的类别入口。
  5. 探针入口先初始化本类收尾，具名卡身份读成功载荷；每周一次在成功打标并禁用后停止。
  6. 2026-12-03 游戏更新：卡带列表新增「每周奖励」页签（本周没采完的卡都在这页，剧情、角色混排），
     活动游戏卡并入角色页签、活动页签取消。普通采集只扫每周奖励；剧情、角色两个入口默认关闭，
     只在调试直采时由 interface 打开（已完成的卡不在每周奖励页）；活动页签已取消，整条链已删除。
     12-10：原活动卡节点 Collect_Pack_Event_1..5 改名 Collect_Pack_Character_13..17（游戏里的新编号），
     界面的「活动游戏卡」三个输入框并进角色输入框。

跑法(仓库根):  python -m unittest tools.test_qc_scan_gate
"""

import importlib.util
import copy
import json
import re
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = "assets/resource/base/pipeline/Collect_Launcher.json"

# (分支节点, 本轮扫描标记, 分类准备节点, 置位节点)
BRANCHES = [
    ("Collect_FeatureSwitch_WeeklyPack", "QC_Weekly_Scanned",
     "Collect_WeeklyPack_PrepareScan", "Collect_QC_Scan_Mark_Weekly"),
    ("Collect_FeatureSwitch_StoryPack", "QC_Story_Scanned",
     "Collect_StoryPack_PrepareScan", "Collect_QC_Scan_Mark_Story"),
    ("Collect_FeatureSwitch_CharacterPack", "QC_Char_Scanned",
     "Collect_CharacterPack_PrepareScan", "Collect_QC_Scan_Mark_Character"),
]
# 各分支对应的页签节点（与 BRANCHES 同序）
SELECT_TYPES = [
    "Collect_QuickCart_SelectType_WeeklyPack",
    "Collect_QuickCart_SelectType_StoryPack",
    "Collect_QuickCart_SelectType_CharacterPack",
]
# 普通采集走每周奖励；剧情、角色只给调试直采
DEBUG_ONLY = ("Collect_FeatureSwitch_StoryPack", "Collect_FeatureSwitch_CharacterPack")
# 2026-12-03 活动页签取消，整条链已删除
RETIRED = (
    "Collect_FeatureSwitch_EvenPack",
    "Collect_EventPack_PrepareScan",
    "Collect_QuickCart_SelectType_EventPack",
    "Collect_QuickCart_EventPack_OcrCheck",
    "Collect_QC_Scan_Mark_Event",
)
INTERFACE = "assets/interface.json"

ENTRIES = ["Collect_StartGame_HomePage", "Collect_StartGame_HomePage_OnlyOnce"]
PACK_NAME_RE = re.compile(r"^Collect_Pack_(Story|Character)_\d+$")
# 12-03 改版并入角色页签的原活动卡：夏日骑士、恶梦之冬、海滨天使、记忆边缘、戏水女王
FORMER_EVENT = range(13, 18)


def load_counter():
    """用 stub 加载 agent/recognition/counter.py(真实 CheckTag/UpdateTag/ResetTag)。"""
    stubs = {}
    for name in ("maa", "maa.custom_recognition", "maa.custom_action",
                 "maa.agent", "maa.agent.agent_server"):
        stubs[name] = types.ModuleType(name)
    stubs["maa.agent.agent_server"].AgentServer = types.SimpleNamespace(
        custom_recognition=lambda _n: (lambda cls: cls),
        custom_action=lambda _n: (lambda cls: cls),
    )

    class _FakeReco:
        AnalyzeArg = types.SimpleNamespace
        AnalyzeResult = types.SimpleNamespace

    class _FakeAction:
        RunArg = types.SimpleNamespace

    stubs["maa.custom_recognition"].CustomRecognition = _FakeReco
    stubs["maa.custom_action"].CustomAction = _FakeAction
    utils = types.ModuleType("utils")
    utils.mfaalog = types.SimpleNamespace(
        info=lambda *a, **k: None, debug=lambda *a, **k: None,
        warning=lambda *a, **k: None, error=lambda *a, **k: None,
    )
    stubs["utils"] = utils
    with patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location(
            "counter_under_test", ROOT / "agent/recognition/counter.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules["counter_under_test"] = module
        try:
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop("counter_under_test", None)
    return module


def load_launcher():
    with open(ROOT / LAUNCHER, "r", encoding="utf-8") as f:
        return json.load(f)


# ------------------------------------------------------------------ 静态接线
class StaticWiringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = load_launcher()

    def test_branch_max_hit_is_three(self):
        """根因修复:每个分类本轮最多可进 3 次(不是上游的 1 次)。"""
        for name, _tag, _setup, _mark in BRANCHES:
            with self.subTest(node=name):
                self.assertEqual(self.d[name].get("max_hit"), 3)

    def test_branch_has_scanned_gate(self):
        """每个分支带 CheckTag(本轮已扫过则不再命中)，tag 名一对一。"""
        for name, tag, _setup, _mark in BRANCHES:
            with self.subTest(node=name):
                node = self.d[name]
                self.assertEqual(node.get("recognition"), "Custom")
                self.assertEqual(node.get("custom_recognition"), "CheckTag")
                param = node["custom_recognition_param"]
                self.assertEqual(param.get("tag"), tag)
                self.assertEqual(param.get("max"), 1)

    def test_hit_gate_tags_are_distinct(self):
        """三个 tag 不能重名，否则一类的扫描会封死别类。"""
        tags = [t for _n, t, _s, _m in BRANCHES]
        self.assertEqual(len(tags), len(set(tags)))

    def test_scan_exits_only_mark_current_round(self):
        """触底和达到滑动上限共用本类出口，收尾只更新本轮标记，不写周完成记录。"""
        for (name, _tag, setup, mark), select_type in zip(BRANCHES, SELECT_TYPES):
            with self.subTest(node=setup):
                self.assertEqual(self.d[name]["next"], ["[JumpBack]Global_QuickCart_MenuReset", setup])
                self.assertEqual(
                    self.d[name]["anchor"],
                    {"PackScan_End": "", "PackScan_Reselect": "", "PackScan_ReselectExit": ""},
                )
                self.assertEqual(self.d[setup]["anchor"], {"PackScan_End": mark, "PackScan_Reselect": setup})
                self.assertEqual(self.d[setup].get("recognition", "DirectHit"), "DirectHit")
                self.assertNotIn("custom_action", self.d[setup])
                self.assertEqual(self.d[setup]["next"][0], select_type)
                self.assertEqual(self.d[mark]["custom_action"], "UpdateTag")
                self.assertNotIn("next", self.d[mark])
        for exit_node in ("Collect_LocatePack_Swip_VerifyOpen", "Collect_PackScroll_Limit"):
            with self.subTest(node=exit_node):
                self.assertEqual(self.d[exit_node]["next"], ["[Anchor]PackScan_End"])
                self.assertNotIn("custom_action", self.d[exit_node])

    def test_card_return_resets_to_weekly_tab(self):
        """2026-12-04:成功收尾自己调出列表，游戏会选中当前卡所在类别；回 Prepare 时先复位到每周奖励再续扫。"""
        entry_name = "Collect_PackScan_WeeklyReset"
        tag = "QC_Weekly_TabSet"
        prepare = self.d["Collect_PackScan_Prepare"]
        self.assertEqual(prepare["next"][0], f"[JumpBack]{entry_name}")
        self.assertIn("Collect_PackScan_ListReady", prepare["next"])

        entry = self.d[entry_name]
        self.assertIs(entry.get("enabled"), True)
        self.assertEqual(entry["recognition"], "And")
        gate, list_open = entry["all_of"]
        self.assertEqual(gate["custom_recognition"], "CheckTag")
        self.assertEqual(gate["custom_recognition_param"], {"tag": tag, "max": 1})
        self.assertEqual(list_open, "Global_QuickCart_MenuReset_Ocr")
        # 自身也置闸门：即便色核失败，这一轮也不会反复命中
        self.assertEqual(entry["custom_action_param"], {"tag": tag, "value": 1})
        self.assertEqual(entry["anchor"], {"PackScan_ReselectExit": "Collect_PackScan_ReselectDone"})
        self.assertEqual(entry["next"], ["Collect_WeeklyPack_PrepareScan"])

        # 首次选页签、重开列表点回、本组复位都经过每周奖励色核，由它置闸门
        check = self.d["Collect_QuickCart_WeeklyPack_OcrCheck"]
        self.assertEqual(check["custom_action"], "UpdateTag")
        self.assertEqual(check["custom_action_param"], {"tag": tag, "value": 1})
        # 进卡清闸门
        self.assertIn(tag, self.d["Collect_Pack_Prepare"]["custom_action_param"]["tags"])

        option = json.loads((ROOT / INTERFACE).read_text(encoding="utf-8"))["option"]["采集卡带调试直采"]
        cases = {c["name"]: c["pipeline_override"] for c in option["cases"]}
        self.assertEqual(cases["No"][entry_name], {"enabled": True})
        self.assertEqual(cases["Yes"][entry_name], {"enabled": False})

    def test_reopen_list_reselects_current_category(self):
        """重开列表后经本类准备节点点回页签；色核由退出锚点退栈，不推左端、目标滑动预算归零（12-04 用户裁决）。"""
        open_list = self.d["Collect_PackScan_OpenList"]
        # 回入锚不能加 [JumpBack]：准备节点必中，退栈回来会再次命中而死循环。
        self.assertEqual(
            open_list["next"],
            [
                "[JumpBack]Global_QuickCart_MenuReset",
                "[Anchor]PackScan_Reselect",
                "Global_QuickCart_MenuReset_Ocr",
            ],
        )
        # 退出锚只在重开列表时设；设在色核自身会在同一拍生效，正常开扫也会退栈。
        self.assertEqual(open_list["anchor"], {"PackScan_ReselectExit": "Collect_PackScan_ReselectDone"})
        done = self.d["Collect_PackScan_ReselectDone"]
        self.assertEqual(done.get("recognition", "DirectHit"), "DirectHit")
        self.assertNotIn("next", done)
        # 游戏重开列表会滚到当前卡，左边的卡已处理过；按旧预算再补滑会漏掉中间的卡，所以重选后预算归零。
        self.assertEqual(done["custom_action"], "RestorePipeline")
        self.assertEqual(done["custom_action_param"], {"target": "Collect_PackScroll_Restore"})
        self.assertEqual(done["anchor"], {"PackScroll_Next": "Collect_PackScroll_ToPage2"})

        budget = self.d["Collect_PackScan_ResetBudget"]
        self.assertEqual(budget["custom_action"], "RestorePipeline")
        self.assertEqual(budget["custom_action_param"], {"target": "Collect_PackScroll_Restore"})
        self.assertEqual(budget["anchor"], {"PackScroll_Next": "Collect_PackScroll_ToPage2"})
        self.assertEqual(budget["next"], ["Collect_FirstBootPack"])

        for pack in ("WeeklyPack", "StoryPack", "CharacterPack"):
            with self.subTest(pack=pack):
                check = self.d[f"Collect_QuickCart_{pack}_OcrCheck"]
                # 重选页签先走退出锚退栈；首次选页签才推左端（游戏开列表、切页签会自动滚到当前所在的卡）。
                # 色核不动画面；每周奖励色核只额外置复位闸门标签
                if pack == "WeeklyPack":
                    self.assertEqual(check["custom_action"], "UpdateTag")
                else:
                    self.assertNotIn("action", check)
                self.assertNotIn("anchor", check)
                self.assertEqual(check["next"], ["[Anchor]PackScan_ReselectExit", "Collect_PackScroll_ToLeftEnd"])

        to_left = self.d["Collect_PackScroll_ToLeftEnd"]
        self.assertEqual(to_left["action"], "Swipe")
        # 列表往右划才是回到左端；连划次数要覆盖一整页签的卡（每次约 8 张）。
        self.assertLess(to_left["begin"][0], to_left["end"][0])
        self.assertGreaterEqual(to_left.get("repeat", 1), 3)
        self.assertNotIn("anchor", to_left)
        # 推左端只在首次开扫：之后直接初始化本类扫描。
        self.assertEqual(to_left["next"], ["Collect_PackScan_ResetBudget"])

    def test_card_exit_guards_1204(self):
        """12-04 ADB 试跑：S18 回程子菜单点不动要回箱庭重试；重叠三角只在区域地图上认，失败收尾退栈后不许在卡带列表上误点。"""
        nav = json.loads((ROOT / "assets/resource/base/pipeline/Collect_Navigation.json").read_text(encoding="utf-8"))
        # 神殿回阵：寻路指定旅館（就在儿童房），不让通用寻路挑到同在神殿的艾琳，也不翻导航地图点别页的阵（用户 12-04 更正）
        ret = nav["Collect_S18_ReturnOnce"]
        self.assertEqual(ret["next"], ["Collect_QuickMove_Entry"])
        self.assertEqual(
            ret["anchor"],
            {
                "QuickMove_Target": "Collect_QuickMove_ToInn",
                "QuickMove_Success": "Collect_S18_Return_AtInn",
                "QuickMove_Failure": "Collect_S18_Abort",
            },
        )
        # 到旅馆后交通用旅馆后段；子菜单点不动回 Arrived_OnFoot 原地重开，不再快速移动，计次先清零
        at_inn = nav["Collect_S18_Return_AtInn"]
        self.assertEqual(at_inn["next"], ["Collect_WayPoint_Arrived_OnFoot"])
        self.assertEqual(at_inn["anchor"].get("IntSubMenu_ErrReturn"), "Collect_WayPoint_Arrived_OnFoot")
        self.assertEqual(at_inn["anchor"].get("QuickMove_Success"), "")
        self.assertIn("Collect_WayPoint_Arrived_OnFoot", at_inn["custom_action_param"]["node_name"])
        for gone in ("Collect_S18_Return_OpenMap", "Collect_S18_Return_PageRight", "Collect_S18_Return_Nursery"):
            self.assertNotIn(gone, nav)
        # 进卡清掉上一张卡留下的重试去处
        self.assertEqual(self.d["Collect_Pack_Click"]["anchor"].get("IntSubMenu_ErrReturn"), "")

        ov = nav["Collect_ClickTelepor_Abnormal_Overlap"]
        self.assertEqual(ov["recognition"], "And")
        # 三角特征太泛，另借区域地图标题「移动魔法阵」正向限定在传送地图上（用户 12-04 改）
        self.assertEqual(ov["all_of"], ["Rec_Collect_OverlapArrow_Tpl", "Collect_OperationsMain_ToAreaMap"])
        # PC 只换模板，换到 Rec_ 上；覆盖包里本节点不能再写 template（And 不认）
        pc = json.loads((ROOT / "assets/resource/pc/pipeline/Collect_Navigation.json").read_text(encoding="utf-8"))
        self.assertNotIn("template", pc["Collect_ClickTelepor_Abnormal_Overlap"])
        self.assertIn("template", pc["Rec_Collect_OverlapArrow_Tpl"])

    def test_only_once_stops_after_success_and_disable(self):
        """单卡模式仍先写完成记录、落盘这张卡的掉落、禁用当前卡，随后才写每周一次记录并停止。"""
        navigation = json.loads((ROOT / "assets/resource/base/pipeline/Collect_Navigation.json").read_text(encoding="utf-8"))
        patches = self.d["Collect_OnlyOnce_Switch"]["custom_action_param"]["patches"]
        self.assertNotIn("Collect_PackEnd_Ck", patches)
        # 掉落要在禁用当前卡（清锚 CurrentCollectPack）之前落盘，否则读不到卡名。
        self.assertEqual(navigation["Collect_PackEnd_Ck"]["next"], ["Collect_PackEnd_FeedCard"])
        self.assertEqual(navigation["Collect_PackEnd_FeedCard"]["next"], ["Collect_PackEnd_Disable"])
        self.assertEqual(patches["Collect_PackEnd_Disable"]["next"], ["Collect_PackEnd_Ck_OnlyOnce"])
        self.assertEqual(navigation["Collect_PackEnd_Ck_OnlyOnce"]["next"], ["Collect_PackEnd_Ck_OnlyOnce_StopTask"])
        self.assertEqual(navigation["Collect_PackEnd_Ck_OnlyOnce_StopTask"]["action"], "StopTask")
        self.assertNotIn("Collect_PackEnd_Failed", patches)

    def test_mark_nodes_require_quickcart_open(self):
        """★关键护栏:置位必须有「快速卡带列表开着」前置判据。

        2026-10-07 实测过「复位链退栈到定位链、人在箱庭而列表没开」时 SmartSwipe
        会在箱庭画面上误判触底。若此时也打标记 ⇒ 整类跳过 ⇒ 漏采。
        """
        for _name, tag, _setup, mark in BRANCHES:
            with self.subTest(node=mark):
                node = self.d[mark]
                self.assertEqual(node.get("recognition"), "Or")
                self.assertIn("Collect_QuickCart_Menu", node.get("any_of", []))
                self.assertEqual(node.get("custom_action"), "UpdateTag")
                self.assertEqual(node["custom_action_param"].get("tag"), tag)
                self.assertEqual(node["custom_action_param"].get("value"), 1)

    def test_reset_node_shape(self):
        """清零节点:各分支 tag 齐全 + max_hit 1(一轮只清一次，不洗掉新打的标记)。"""
        node = self.d["Collect_QC_Scan_Reset"]
        self.assertEqual(node.get("custom_action"), "ResetTag")
        self.assertEqual(sorted(node["custom_action_param"]["tags"]),
                         sorted(t for _n, t, _s, _m in BRANCHES))
        self.assertEqual(node.get("max_hit"), 1)

    def test_reset_hooked_on_both_entries(self):
        """两个任务入口(完整 / 单章)都必须清零 —— TAG_STORE 不随停止任务重置。"""
        for entry in ENTRIES:
            with self.subTest(entry=entry):
                nxt = self.d[entry].get("next", [])
                self.assertEqual(nxt[0], "Env_AgentLost_Stop")
                if entry == "Collect_StartGame_HomePage_OnlyOnce":
                    self.assertEqual(nxt[1:], ["Collect_OnlyOnce_Switch"])
                    nxt = self.d["Collect_OnlyOnce_Switch"].get("next", [])
                else:
                    nxt = nxt[1:]
                self.assertEqual(nxt[:2], ["[JumpBack]Collect_QC_Scan_Reset",
                                           "[JumpBack]Collect_RunTags_Reset"])

    def test_reset_also_on_sandplay(self):
        self.assertIn("[JumpBack]Collect_QC_Scan_Reset",
                      self.d["Collect_Sandplay"].get("next", []))

    # ---------------------------------------------------- 恒命中节点护栏
    def test_no_always_hit_node_as_jumpback_target(self):
        """恒命中节点(DirectHit / Or[Collect_QuickCart_Menu])不能当 [JumpBack] 目标。

        它们是 11:54 死循环的直接成因:MaaFW 在 jump_back 返回后会重跑父节点整个 next
        列表，恒命中 ⇒ 无限执行(且 UpdateTag 的 value 是**累加**，tag 会失控)。
        """
        for name, node in self.d.items():
            for item in (node.get("next") or []):
                if not item.startswith("[JumpBack]"):
                    continue
                target = self.d.get(item[len("[JumpBack]"):])
                if not isinstance(target, dict):
                    continue
                with self.subTest(parent=name, target=item):
                    if target.get("recognition") == "DirectHit":
                        self.fail(f"{item} 是 DirectHit，当 JumpBack 目标会死循环")
                    if target.get("recognition") == "Or":
                        self.assertNotIn("Collect_QuickCart_Menu", target.get("any_of", []),
                                         f"{item} 在列表开着时恒命中，当 JumpBack 目标会死循环")

    # ------------------------------------------- 2026-10-11 名单维护链 + 目标选择器
    def test_dispatcher_only_dispatches(self):
        """调度器只管执行:清一色 [JumpBack] 进各类入口，末位普通跳转到出口。

        要不要进某类由目标选择器提前关掉入口决定，调度器里不再挂判据闸(旧 Skip/Pending 双调度已拆除)。
        """
        self.assertEqual(self.d["Collect_QuickCart_Menu"]["next"], [
            "[JumpBack]Collect_QC_RewardSwitch_Off_Click",
            "[JumpBack]Collect_FeatureSwitch_WeeklyPack",
            "[JumpBack]Collect_FeatureSwitch_StoryPack",
            "[JumpBack]Collect_FeatureSwitch_CharacterPack",
            "[JumpBack]Collect_FeatureSwitch_ManagerPack",
            "Collect_QC_All_Done",
        ])

    def test_weekly_is_the_only_default_category(self):
        """2026-12-03:普通采集只扫每周奖励；剧情、角色默认关、调试直采才开；活动页签链已删除。"""
        self.assertIs(self.d["Collect_FeatureSwitch_WeeklyPack"].get("enabled"), True)
        for name in DEBUG_ONLY:
            with self.subTest(node=name):
                self.assertIs(self.d[name].get("enabled"), False)
        for name in RETIRED:
            with self.subTest(retired=name):
                self.assertNotIn(name, self.d)

        option = json.loads((ROOT / INTERFACE).read_text(encoding="utf-8"))["option"]["采集卡带调试直采"]
        cases = {c["name"]: c["pipeline_override"] for c in option["cases"]}
        self.assertEqual(cases["Yes"]["Collect_FeatureSwitch_WeeklyPack"], {"enabled": False})
        self.assertEqual(cases["No"]["Collect_FeatureSwitch_WeeklyPack"], {"enabled": True})
        for name in DEBUG_ONLY:
            with self.subTest(node=name):
                self.assertEqual(cases["Yes"][name], {"enabled": True})
                self.assertEqual(cases["No"][name], {"enabled": False})

    def test_exit_node_shape(self):
        """出口不设 max_hit；先到库存记账的吸取正常结束位置，再停任务。

        盘完必须停：盘完还在吸的那部分变化没有记账标记，会被算进下一个任务。
        """
        node = self.d["Collect_QC_All_Done"]
        self.assertEqual(node.get("recognition"), "DirectHit")
        self.assertNotIn("max_hit", node)
        self.assertEqual(node.get("next"), ["[JumpBack]Ledger_End_Collect", "Collect_QC_All_Done_Stop"])
        self.assertEqual(self.d["Collect_QC_All_Done_Stop"].get("action"), "StopTask")
        self.assertNotIn("next", self.d["Collect_QC_All_Done_Stop"])

    def test_dispatcher_is_entered_once_from_the_top(self):
        """出口后面接停任务的前提：调度器不会在卡带链内部被重入。

        从调度器出发沿 next / on_error 走遍 base 的全部节点（锚点按 JSON 里登记过的目标展开），回不到它；
        除目标选择器外没有别的管路边进调度器。以后若改成可重入，这条会先红，出口就得跟着改。
        """
        nodes = {}
        for path in (ROOT / "assets/resource/base/pipeline").glob("*.json"):
            for name, node in json.loads(path.read_text(encoding="utf-8")).items():
                if isinstance(node, dict):
                    nodes[name] = node
        anchors = {}
        for name, node in nodes.items():
            value = node.get("anchor")
            if isinstance(value, dict):
                for key, target in value.items():
                    if target:
                        anchors.setdefault(key, set()).add(target)
            elif isinstance(value, (str, list)):
                for key in ([value] if isinstance(value, str) else value):
                    anchors.setdefault(key, set()).add(name)

        def targets(name):
            out = []
            for field in ("next", "on_error"):
                value = nodes[name].get(field) or []
                for item in ([value] if isinstance(value, str) else value):
                    bare = re.sub(r"^(\[[A-Za-z]+\])+", "", item)
                    out.extend(sorted(anchors.get(bare, ())) if "[Anchor]" in item else [bare])
            return out

        dispatcher = "Collect_QuickCart_Menu"
        callers = sorted(name for name in nodes if dispatcher in targets(name))
        self.assertEqual(callers, ["Collect_PackType_Select"])
        seen, stack = set(), targets(dispatcher)
        while stack:
            name = stack.pop()
            self.assertNotEqual(name, dispatcher, "调度器能从自己的下游回到自己")
            if name in seen or name not in nodes:
                continue
            seen.add(name)
            stack.extend(targets(name))
        self.assertGreater(len(seen), 500)

    def test_list_chain_wiring(self):
        """Sandplay → 调试(默认关) 或 屏蔽 → 指定，两条路都汇到目标选择器，再进调度器。"""
        nxt = self.d["Collect_Sandplay"]["next"]
        self.assertLess(nxt.index("Collect_DebugList_User"), nxt.index("Collect_BlackList_User"))
        self.assertIs(self.d["Collect_DebugList_User"].get("enabled"), False)
        self.assertEqual(self.d["Collect_BlackList_User"]["next"], ["Collect_WhiteList_User"])
        for node in ("Collect_WhiteList_User", "Collect_DebugList_User"):
            with self.subTest(node=node):
                self.assertEqual(self.d[node]["next"], ["Collect_PackType_Select"])
        self.assertEqual(self.d["Collect_PackType_Select"]["next"],
                         ["Collect_QuickCart_Menu", "[JumpBack]Global_QuickCart_MenuReset"])

    def test_selector_types_match_nodes(self):
        """目标选择器的对照表:每类入口都在调度器里，前缀能枚举到具名卡带节点。"""
        types_ = self.d["Collect_PackType_Select"]["custom_action_param"]["types"]
        menu = self.d["Collect_QuickCart_Menu"]["next"]
        for t in types_:
            with self.subTest(type=t["label"]):
                self.assertIn(f"[JumpBack]{t['switch']}", menu)
                prefixes = t["pack_prefix"] if isinstance(t["pack_prefix"], list) else [t["pack_prefix"]]
                for prefix in prefixes:
                    self.assertTrue(any(k.startswith(prefix) and k[len(prefix):].isdigit() for k in self.d))
        self.assertEqual({t["switch"] for t in types_}, {n for n, _t, _s, _m in BRANCHES})
        # 每周奖励页混排全部具名卡，前缀必须覆盖三种节点
        weekly = next(t for t in types_ if t["switch"] == "Collect_FeatureSwitch_WeeklyPack")
        self.assertEqual(sorted(weekly["pack_prefix"]), ["Collect_Pack_Character_", "Collect_Pack_Story_"])

    def test_former_event_cards_renamed_to_character_13_17(self):
        """原活动卡用游戏里的新编号：节点、自指锚点、完成记录卡名都是 Character_13..17，Event 名字不再出现。"""
        names = {13: "夏日骑士", 14: "恶梦之冬", 15: "海滨天使", 16: "记忆边缘", 17: "戏水女王"}
        for n, title in names.items():
            node_name = f"Collect_Pack_Character_{n}"
            with self.subTest(node=node_name):
                node = self.d[node_name]
                self.assertEqual(node["template"], [f"Cartridges/Q_vp{n - 12}.png"])
                self.assertEqual(node["anchor"]["Pack_Click"], node_name)
                self.assertEqual(node["anchor"]["CurrentCollectPack"], node_name)
                card = node["custom_action_param"]["patch"]["custom_action_param"]["card_name"]
                self.assertEqual(card, f"Character_{n}_{title}")
        self.assertFalse([k for k in self.d if k.startswith("Collect_Pack_Event_")])
        self.assertNotIn("EventPack", json.dumps(self.d["Collect_BlackList_User"], ensure_ascii=False))

    def test_old_gate_chain_removed(self):
        for name in ("Collect_QC_Skip_Story", "Collect_QC_Skip_Character",
                     "Collect_QC_Char_Pending", "Collect_QC_Event_Pending",
                     "Collect_ForceList_Apply"):
            with self.subTest(node=name):
                self.assertNotIn(name, self.d)


# ------------------------------------------------------------------ 目标选择器
def load_selector(done_cards, sync_ok=True):
    """用 stub 加载 agent/action/pack_type_select.py。

    done_cards: 本周已完成的卡名集合，喂给假的 CooldownManager。
    调试名单读取使用真实 utils.collect_config；存档与账号同步替身均不接触本机数据。
    """
    stubs = {}
    for name in ("maa", "maa.agent", "maa.agent.agent_server", "maa.context", "maa.custom_action",
                 "utils", "utils.account_sync",
                 "action", "action.cartridge_lib"):
        stubs[name] = types.ModuleType(name)
    stubs["action"].__path__ = []
    stubs["utils"].__path__ = [str(ROOT / "agent/utils")]
    stubs["maa.agent.agent_server"].AgentServer = types.SimpleNamespace(
        custom_action=lambda _n: (lambda cls: cls))
    stubs["maa.context"].Context = object

    class _FakeAction:
        RunArg = types.SimpleNamespace
        RunResult = types.SimpleNamespace

    stubs["maa.custom_action"].CustomAction = _FakeAction
    stubs["utils"].mfaalog = types.SimpleNamespace(
        info=lambda *a, **k: None, debug=lambda *a, **k: None,
        warning=lambda *a, **k: None, error=lambda *a, **k: None,
    )
    stubs["utils.account_sync"].sync_from_context = lambda _c, where="": sync_ok

    def check_availability(params):
        return all(t["card_name"] in done_cards for t in params["targets"])

    stubs["action.cartridge_lib"].manager = types.SimpleNamespace(check_availability=check_availability)

    with patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location(
            "action.pack_type_select", ROOT / "agent/action/pack_type_select.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules["action.pack_type_select"] = module
        spec.loader.exec_module(module)
    return module


class FakeContext:
    """get_node_data 返回与 MaaFw 5.12.2 实测一致的 V2 归一化结构(探针见 priv _Work/2026-10-11-pr543-overview)。"""

    def __init__(self, launcher, disabled=(), debug_map=None, broken=(), attach=None):
        self.launcher = launcher
        self.disabled = set(disabled)
        self.broken = set(broken)
        self.debug_enabled = debug_map is not None
        self.attach = dict(attach or {})
        if debug_map is not None:
            self.attach.setdefault("Collect_DebugList_User", {
                key: ",".join(str(n) for n in sorted(numbers)) for key, numbers in debug_map.items()
            })
        self.patches = {}
        self.tasker = types.SimpleNamespace(resource=types.SimpleNamespace(node_list=list(launcher)))

    def get_node_object(self, name):
        return types.SimpleNamespace(attach=self.attach.get(name, {}))

    def get_node_data(self, name):
        node = self.launcher[name]
        enabled = node.get("enabled", True)
        if name == "Collect_DebugList_User" and self.debug_enabled:
            enabled = True
        enabled = enabled and name not in self.disabled
        enabled = self.patches.get(name, {}).get("enabled", enabled)
        if name in self.broken:
            return {"enabled": enabled, "recognition": {"type": "And", "param": {}}}
        subs = []
        for sub in node.get("all_of", []):
            if isinstance(sub, dict):
                param = {k: v for k, v in sub.items() if k != "recognition"}
                subs.append({"type": sub.get("recognition"), "param": param})
        action = node.get("action")
        if not isinstance(action, dict):
            action = {
                "type": action,
                "param": {key: node[key] for key in ("custom_action", "custom_action_param") if key in node},
            }
        return {
            "enabled": enabled,
            "recognition": {"type": "And", "param": {"all_of": subs}},
            "action": action,
        }

    def override_pipeline(self, patches):
        self.patches.update(patches)


def card_names(launcher, prefix):
    selector = load_selector(set())
    context = FakeContext(launcher)
    out = {}
    for name in launcher:
        if name.startswith(prefix) and name[len(prefix):].isdigit():
            out[int(name[len(prefix):])] = selector.card_name_of(context.get_node_data(name))
    return out


class CollectConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.selector = load_selector(set())

    @staticmethod
    def _metadata(params):
        return {"action": {"type": "Custom", "param": {
            "custom_action": "PatchPipeline", "custom_action_param": params,
        }}}

    @staticmethod
    def _completion(card="Story_01_血骑士"):
        return {"action": "Custom", "custom_action": "MarkComplete",
                "custom_action_param": {"card_name": card, "cycle_type": "g_weekly"}}

    def test_name_from_success_payload_in_both_patch_forms(self):
        """成功载荷是单卡身份来源；兼容单目标、多目标和逐节点补丁。"""
        payload = self._completion()
        cases = [
            {"target": "Collect_PackEnd_Ck", "patch": payload},
            {"target": ["Collect_PackEnd_Ck", "Extra"], "patch": payload},
            {"patches": {"Collect_PackEnd_Ck": payload, "Other": {"enabled": False}}},
        ]
        for params in cases:
            with self.subTest(params=params):
                data = self._metadata(params)
                before = copy.deepcopy(data)
                self.assertEqual(self.selector.card_name_of(data), "Story_01_血骑士")
                self.assertEqual(data, before)

    def test_missing_or_ambiguous_name_is_not_a_completed_card(self):
        """不猜其他动作、其他出口或畸形载荷，留给选择器保留类别。"""
        payload = self._completion()
        cases = [
            {}, {"target": "Other", "patch": payload}, {"patches": []},
            {"target": "Collect_PackEnd_Ck", "patch": payload, "patches": {}},
            {"target": "Collect_PackEnd_Ck", "patch": self._completion("")},
            {"target": "Collect_PackEnd_Ck", "patch": self._completion(123)},
            {"target": "Collect_PackEnd_Ck", "patch": {"custom_action_param": {"card_name": "wrong"}}},
        ]
        for params in cases:
            with self.subTest(params=params):
                self.assertIsNone(self.selector.card_name_of(self._metadata(params)))
        for data in (None, [], {"recognition": {"param": {"all_of": []}}}):
            self.assertIsNone(self.selector.card_name_of(data))

    def test_current_named_cards_all_have_success_metadata(self):
        launcher = load_launcher()
        context = FakeContext(launcher)
        names = [name for name in launcher if PACK_NAME_RE.match(name)]
        self.assertTrue(names)
        for name in names:
            with self.subTest(node=name):
                self.assertEqual(launcher[name]["recognition"], "TemplateMatch")
                self.assertNotIn("all_of", launcher[name])
                self.assertIsInstance(self.selector.card_name_of(context.get_node_data(name)), str)

    def test_debug_list_read_isolated_and_disabled_residue_ignored(self):
        """启用才读取名单；空类、残留 attach 和不同账号的上下文不会相互放行。"""
        launcher = load_launcher()
        configured = {"StoryPack": "1,3~5", "CharacterPack": "14，16"}
        disabled = FakeContext(launcher, attach={"Collect_DebugList_User": configured})
        self.assertEqual(self.selector.debug_list_numbers(disabled), {})
        first = FakeContext(launcher, debug_map={}, attach={"Collect_DebugList_User": configured})
        self.assertEqual(self.selector.debug_list_numbers(first), {"StoryPack": {1, 3, 4, 5}, "CharacterPack": {14, 16}})
        second = FakeContext(launcher, debug_map={"CharacterPack": {3, 13}})
        numbers = self.selector.debug_list_numbers(second)
        self.assertTrue(self.selector.card_in_debug_list("Character_3_美丽无望", numbers))
        self.assertTrue(self.selector.card_in_debug_list("Character_13_夏日骑士", numbers))
        # 12-10 以前的旧卡名不再对应任何输入框
        self.assertFalse(self.selector.card_in_debug_list("Event_1_夏日骑士", numbers))
        self.assertFalse(self.selector.card_in_debug_list("Story_03_雾之叹息", numbers))
        self.assertFalse(self.selector.card_in_debug_list("Unknown_3", numbers))

    def test_debug_list_read_failure_returns_empty(self):
        context = types.SimpleNamespace(get_node_data=lambda _n: None)
        self.assertEqual(self.selector.debug_list_numbers(context), {})


class SelectorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = load_launcher()
        cls.node = cls.d["Collect_PackType_Select"]
        cls.story = card_names(cls.d, "Collect_Pack_Story_")
        cls.char = card_names(cls.d, "Collect_Pack_Character_")
        cls.event = {n: c for n, c in cls.char.items() if n in FORMER_EVENT}

    def _run(self, done, sync_ok=True, **ctx):
        module = load_selector(set(done), sync_ok=sync_ok)
        context = FakeContext(self.d, **ctx)
        argv = types.SimpleNamespace(custom_action_param=json.dumps(self.node["custom_action_param"]))
        result = module.PackTypeSelect().run(context, argv)
        return result, context.patches

    def test_default_story_and_event_pending(self):
        """角色页签(含原活动卡)全部已完成 -> 只关角色；剧情有未完成 -> 剧情与每周奖励保留。"""
        done = [c for n, c in self.char.items() if n <= 7] + list(self.event.values())
        _r, patches = self._run(done=done)
        self.assertEqual(patches, {"Collect_FeatureSwitch_CharacterPack": {"enabled": False}})

    def test_former_event_card_keeps_character_open(self):
        """原活动卡并入角色页签:角色 1~7 完成但原活动卡还有未完成 -> 角色类不关。"""
        _r, patches = self._run(done=[c for n, c in self.char.items() if n <= 7])
        self.assertEqual(patches, {})

    def test_weekly_closes_only_when_everything_done(self):
        """每周奖励页混排全部具名卡:全部完成才关；剩一张没完成就保留。"""
        all_done = list(self.story.values()) + list(self.char.values()) + list(self.event.values())
        _r, patches = self._run(done=all_done)
        self.assertEqual(patches.get("Collect_FeatureSwitch_WeeklyPack"), {"enabled": False})
        _r, patches = self._run(done=all_done[1:])
        self.assertNotIn("Collect_FeatureSwitch_WeeklyPack", patches)

    def test_legacy_category_marks_do_not_close_pending_types(self):
        """旧存档里的类别标记可以留存；没有单卡完成记录时，三类仍需检查。"""
        _r, patches = self._run(done=[
            "Pack_Story_SimpleDone", "Pack_Character_SimpleDone", "Pack_Event_SimpleDone",
        ])
        self.assertEqual(patches, {})

    def test_blacklisted_undone_card_does_not_keep_type_open(self):
        """★用户的例子:角色 1~6(及原活动卡)已完成，7 未完成但被屏蔽 -> 角色整类不进。"""
        done = [c for n, c in self.char.items() if n <= 6] + list(self.event.values())
        _r, patches = self._run(done=done, disabled={"Collect_Pack_Character_7"})
        self.assertIn("Collect_FeatureSwitch_CharacterPack", patches)
        _r, patches = self._run(done=done)
        self.assertNotIn("Collect_FeatureSwitch_CharacterPack", patches)

    def test_type_with_no_enabled_card_is_closed(self):
        """角色与原活动卡全被名单关掉 -> 角色整类不进；剧情仍有卡，每周奖励保留。"""
        disabled = {f"Collect_Pack_Character_{n}" for n in self.char}
        _r, patches = self._run(done=[], disabled=disabled)
        self.assertEqual(patches, {"Collect_FeatureSwitch_CharacterPack": {"enabled": False}})

    def test_debug_card_keeps_type_open_even_if_done(self):
        """调试名单内的卡即使本周已完成也算待采。"""
        all_done = list(self.story.values()) + list(self.char.values()) + list(self.event.values())
        _r, patches = self._run(done=all_done, debug_map={"StoryPack": {3}})
        self.assertNotIn("Collect_FeatureSwitch_StoryPack", patches)
        self.assertIn("Collect_FeatureSwitch_CharacterPack", patches)

    def test_disabled_debug_with_stale_list_does_not_keep_type_open(self):
        all_done = list(self.story.values()) + list(self.char.values()) + list(self.event.values())
        _r, patches = self._run(done=all_done, attach={"Collect_DebugList_User": {"StoryPack": "3"}})
        self.assertIn("Collect_FeatureSwitch_StoryPack", patches)

    def test_unreadable_card_name_keeps_type_open(self):
        """读不到卡名就不关该类(宁可多扫，不可漏采)。"""
        all_done = list(self.story.values()) + list(self.char.values()) + list(self.event.values())
        _r, patches = self._run(done=all_done, broken={"Collect_Pack_Character_14"})
        self.assertNotIn("Collect_FeatureSwitch_CharacterPack", patches)
        self.assertNotIn("Collect_FeatureSwitch_WeeklyPack", patches)
        self.assertIn("Collect_FeatureSwitch_StoryPack", patches)

    def test_sync_failure_stops_without_patching(self):
        result, patches = self._run(done=[], sync_ok=False)
        self.assertFalse(result.success)
        self.assertEqual(patches, {})


# ------------------------------------------------------------------ 范围 / 调试名单
def load_list_patch():
    """用 stub 加载 agent/action/string_processor.py(真实 utils/num_list.py)。"""
    stubs = {}
    for name in ("maa", "maa.agent", "maa.agent.agent_server", "maa.context", "maa.custom_action", "utils"):
        stubs[name] = types.ModuleType(name)
    stubs["maa.agent.agent_server"].AgentServer = types.SimpleNamespace(
        custom_action=lambda _n: (lambda cls: cls))
    stubs["maa.context"].Context = object

    class _FakeAction:
        RunArg = types.SimpleNamespace
        RunResult = types.SimpleNamespace

    stubs["maa.custom_action"].CustomAction = _FakeAction
    stubs["utils"].mfaalog = types.SimpleNamespace(
        info=lambda *a, **k: None, debug=lambda *a, **k: None,
        warning=lambda *a, **k: None, error=lambda *a, **k: None,
    )
    with patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location("utils.num_list", ROOT / "agent/utils/num_list.py")
        num_list = importlib.util.module_from_spec(spec)
        sys.modules["utils.num_list"] = num_list
        spec.loader.exec_module(num_list)
        spec = importlib.util.spec_from_file_location(
            "string_processor_under_test", ROOT / "agent/action/string_processor.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class ListPatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = load_launcher()
        cls.sp = load_list_patch()
        cls.packs = sorted(k for k in cls.d if PACK_NAME_RE.match(k))

    def _run(self, action, node, attach, **ctx):
        context = FakeContext(self.d, attach={node: attach}, **ctx)
        argv = types.SimpleNamespace(custom_action_param=json.dumps({"node_name": node}))
        getattr(self.sp, action)().run(context, argv)
        return context

    def test_range_is_global(self):
        """自选采集范围全局生效:只填剧情 3 -> 剧情其余、角色、活动全部关闭。"""
        ctx = self._run("WhiteListPatch", "Collect_WhiteList_User", {"StoryPack": "3"})
        on = [k for k in self.packs if ctx.get_node_data(k)["enabled"]]
        self.assertEqual(on, ["Collect_Pack_Story_3"])
        self.assertEqual(ctx.patches["Collect_Pack_Unnamed"], {"enabled": False}, "没有具名节点的新卡也在范围外")

    def test_range_accepts_former_event_cards_as_character_13_17(self):
        """原活动卡按游戏里的新编号填在角色框里：只填角色 13、15 -> 只留这两张。"""
        ctx = self._run("WhiteListPatch", "Collect_WhiteList_User", {"CharacterPack": "13,15"})
        on = [k for k in self.packs if ctx.get_node_data(k)["enabled"]]
        self.assertEqual(on, ["Collect_Pack_Character_13", "Collect_Pack_Character_15"])

    def test_empty_or_invalid_range_means_off(self):
        """开着却没有有效编号 -> 视为没开，一个节点都不动(否则会一张都不采)。"""
        for attach in ({}, {"StoryPack": "", "CharacterPack": " "}, {"CharacterPack": "99"}):
            with self.subTest(attach=attach):
                ctx = self._run("WhiteListPatch", "Collect_WhiteList_User", attach)
                self.assertEqual(ctx.patches, {})

    def test_range_never_enables(self):
        """范围只做减法:填了默认不支持的剧情 20、或已被排除的卡，也不会被打开。"""
        ctx = self._run("WhiteListPatch", "Collect_WhiteList_User", {"StoryPack": "5,20"},
                        disabled={"Collect_Pack_Story_5"})
        self.assertNotIn(True, [v.get("enabled") for v in ctx.patches.values()])
        self.assertFalse(ctx.get_node_data("Collect_Pack_Story_20")["enabled"])
        self.assertFalse(ctx.get_node_data("Collect_Pack_Story_5")["enabled"])

    def test_debug_opens_listed_closes_rest(self):
        """调试:名单内启用(含默认不支持的剧情 20)，其余具名卡带与无名卡兜底全部关闭。"""
        ctx = self._run("DebugListPatch", "Collect_DebugList_User", {"StoryPack": "20"})
        on = [k for k in self.packs if ctx.get_node_data(k)["enabled"]]
        self.assertEqual(on, ["Collect_Pack_Story_20"])
        self.assertEqual(ctx.patches["Collect_Pack_Unnamed"], {"enabled": False})

    def test_range_then_selector(self):
        """串联:范围只填剧情 3(未完成) -> 目标选择器保留剧情与每周奖励，角色(含原活动卡)因无启用卡带整类关闭。"""
        ctx = self._run("WhiteListPatch", "Collect_WhiteList_User", {"StoryPack": "3"})
        node = self.d["Collect_PackType_Select"]
        argv = types.SimpleNamespace(custom_action_param=json.dumps(node["custom_action_param"]))
        load_selector(set()).PackTypeSelect().run(ctx, argv)
        self.assertNotIn("Collect_FeatureSwitch_StoryPack", ctx.patches)
        self.assertNotIn("Collect_FeatureSwitch_WeeklyPack", ctx.patches)
        self.assertEqual(ctx.patches["Collect_FeatureSwitch_CharacterPack"], {"enabled": False})


# ------------------------------------------------------------------ 状态机
class GateStateMachineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = load_counter()
        cls.d = load_launcher()

    def setUp(self):
        # 每例清空真实 TAG_STORE，避免用例互相污染
        self.c.TAG_STORE.clear()
        self.hits = {}

    def _check_tag(self, tag, max_val):
        reco = self.c.CheckTag()
        argv = types.SimpleNamespace(
            custom_recognition_param=json.dumps({"tag": tag, "max": max_val}))
        return reco.analyze(None, argv) is not None

    def _update_tag(self, tag, value=1):
        act = self.c.UpdateTag()
        argv = types.SimpleNamespace(
            custom_action_param=json.dumps({"tag": tag, "value": value}))
        return act.run(None, argv)

    def test_card_return_weekly_gate(self):
        """采完回列表复位闸门:初选后关、进卡清零后开、复位入口与色核各 +1 后再关。"""
        tag = "QC_Weekly_TabSet"
        self._update_tag(tag)                      # 首次选中每周奖励(色核)
        self.assertFalse(self._check_tag(tag, 1))
        self.c.ResetTag().run(None, types.SimpleNamespace(
            custom_action_param=json.dumps({"tags": [tag]})))  # 进卡(Collect_Pack_Prepare)
        self.assertTrue(self._check_tag(tag, 1))
        self._update_tag(tag)                      # 复位入口自身
        self.assertFalse(self._check_tag(tag, 1))
        self._update_tag(tag)                      # 色核
        self.assertFalse(self._check_tag(tag, 1))

    def _reset_all(self):
        act = self.c.ResetTag()
        argv = types.SimpleNamespace(
            custom_action_param=json.dumps({"tags": [t for _n, t, _s, _m in BRANCHES]}))
        return act.run(None, argv)

    def _admit(self, node, tag):
        """复刻框架语义:候选 = 未到 max_hit 且 recognition 命中。"""
        max_hit = self.d[node]["max_hit"]
        if self.hits.get(node, 0) >= max_hit:
            return False
        ok = self._check_tag(tag, 1)
        if ok:
            self.hits[node] = self.hits.get(node, 0) + 1
        return ok

    def _touchdown(self, mark_node, tag, quickcart_open):
        """触底:列表开着才置位(Or[Collect_QuickCart_Menu] 前置判据)。"""
        if not quickcart_open:
            return False
        return self._update_tag(tag)

    def test_first_round_all_branches_admitted(self):
        """首轮三类标记都是 0 ⇒ 剧情分支可进(修复前空跑一次就再也进不去)。"""
        for node, tag, _setup, _mark in BRANCHES:
            with self.subTest(node=node):
                self.assertTrue(self._admit(node, tag))

    def test_after_real_touchdown_story_not_reentered(self):
        """剧情正常扫完一轮(列表开着触底)⇒ 置位 ⇒ 不再进入，落到下一类。"""
        node, tag, _setup, mark = BRANCHES[0]
        self.assertTrue(self._admit(node, tag))
        self.assertTrue(self._touchdown(mark, tag, quickcart_open=True))
        self.assertFalse(self._admit(node, tag))
        # 角色/活动不受剧情标记影响
        self.assertTrue(self._admit(BRANCHES[1][0], BRANCHES[1][1]))

    def test_bogus_touchdown_does_not_lock_the_class(self):
        """★列表没开的误触底(2026-10-07 已知 bug)不打标记 ⇒ 本类仍可进入。"""
        node, tag, _setup, mark = BRANCHES[0]
        self.assertTrue(self._admit(node, tag))
        self.assertFalse(self._touchdown(mark, tag, quickcart_open=False))
        self.assertTrue(self._admit(node, tag), "误触底不应封死本类")

    def test_new_round_reset_clears_marks(self):
        """新一轮入口 Reset 后标记归零 ⇒ 剧情重新可进(停止重跑场景)。"""
        node, tag, _setup, mark = BRANCHES[0]
        self.assertTrue(self._admit(node, tag))
        self.assertTrue(self._touchdown(mark, tag, quickcart_open=True))
        self.assertFalse(self._admit(node, tag))
        self._reset_all()
        self.assertTrue(self._admit(node, tag))

    def test_max_hit_caps_at_three(self):
        """就算一直没触底，同一类最多进 3 次 ⇒ 不会无限重扫(防死循环)。"""
        node, tag, _setup, _mark = BRANCHES[0]
        self.assertEqual([self._admit(node, tag) for _ in range(4)],
                         [True, True, True, False])


if __name__ == "__main__":
    unittest.main()
