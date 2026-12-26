"""库存记账位置动作回归：留什么标记、盘点带什么触发位置、货币读数挂哪次盘点，以及出错时不打断流程。

盘点、货币读数、账号同步都用替身，存档写内存，不连游戏。规则本身的用例在 verify_ledger_rules.py。
需要 maa 包（3.11 venv）。导入 action 包时把各注册装饰器换成原样放行，本机没有 Agent 客户端也能跑。直接运行：
    python -B tools/verify_ledger_point.py -v
"""

import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
from maa.library import Library  # noqa: E402

Library.version()  # 在导入 maa.agent 前固定为本地 MaaFramework 模式。
from maa.agent.agent_server import AgentServer  # noqa: E402


def _keep(*args, **kwargs):
    return lambda cls: cls


with patch.object(AgentServer, "custom_action", _keep), patch.object(AgentServer, "custom_recognition", _keep), \
        patch.object(AgentServer, "tasker_sink", _keep), patch.object(AgentServer, "context_sink", _keep), \
        patch.object(AgentServer, "_set_api_properties", lambda *args, **kwargs: None):
    from action import ledger_point as point  # noqa: E402
    from action import token_shop  # noqa: E402
from utils import arbitrage_store as store  # noqa: E402
from utils import ledger_config, task_journal  # noqa: E402
from utils.ledger_rules import ALL_SCOPES  # noqa: E402

T0 = 1_763_208_000.0   # 2025-11-15 12:00 UTC
REAL_REPORT = point._report


class MemoryAccountStore:
    data = {}
    _current_account_id = "7"

    @classmethod
    def load(cls):
        return copy.deepcopy(cls.data)

    @classmethod
    def save(cls, data):
        cls.data = copy.deepcopy(data)
        return True


class NoConfig:
    def get_node_object(self, name):
        raise KeyError(name)


class Roaming(NoConfig):
    """收尾位置读货币时会换页面：记下跑了哪些复位任务。"""

    def __init__(self, stopping=False):
        self.tasker = SimpleNamespace(stopping=stopping)
        self.ran = []

    def clone(self):
        return self

    def run_task(self, entry, override=None):
        self.ran.append(entry)
        return SimpleNamespace(status=SimpleNamespace(succeeded=True))


def argv(mark, kind, task_id, entry, node="Ledger_Node"):
    param = {"mark": mark} if kind is None else {"mark": mark, "type": kind}
    return SimpleNamespace(custom_action_param=json.dumps(param, ensure_ascii=False), node_name=node,
                           task_detail=SimpleNamespace(task_id=task_id, entry=entry))


class LedgerPointTests(unittest.TestCase):
    def setUp(self):
        MemoryAccountStore.data = {}
        task_journal.reset()
        point._STATES.clear()
        point._CURSORS.clear()
        point._SETTINGS.clear()
        point.loot_cards.reset()
        self.scans, self.clock, self.reports, self.shown = [], [T0], [], []
        self.scan_result, self.queued = {"executed": True, "returned": True}, []
        self.currency_calls, self.currency_queue, self.sleeps = [], [], []
        ledger_config.remember_injected({})
        for target, attribute, value in (
                (store, "PersistentStore", MemoryAccountStore),
                (point, "PersistentStore", MemoryAccountStore),
                (point, "current_session", lambda: SimpleNamespace(source="injected")),
                (point, "sync_from_context", lambda context, where="", stop=True: True),
                (point, "run_bag_scan", self.fake_scan),
                (point, "read_currency", self.fake_currency),
                (point, "_report", self.fake_report),
                (point.time, "time", lambda: self.clock[0]),
                (point.time, "sleep", self.sleeps.append)):
            patcher = patch.object(target, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_scan(self, context, *, label, scope, origin, targets="all"):
        self.scans.append({"label": label, "scope": list(scope), "origin": origin, "targets": targets})
        self.clock[0] += 100
        result = self.queued.pop(0) if self.queued else self.scan_result
        if not result["executed"]:
            return {"executed": False, "returned": False, "error": "scan_not_reached"}
        return {"termination": "list_bottom", **result, "scan_id": f"scan{len(self.scans)}", "scope": list(scope)}

    def fake_report(self, label, show=False):
        self.reports.append(label)
        self.shown.append(show)

    def fake_currency(self, context, diamond_detail=None):
        self.currency_calls.append(diamond_detail)
        if self.currency_queue:
            return {**self.currency_full(), **self.currency_queue.pop(0)}
        return self.currency_full()

    @staticmethod
    def currency_full():
        return {"observed_at": "2025-11-15T12:02:00+00:00", "gold": 12345, "diamond": 678, "tonic": 9,
                "diamond_free": None, "diamond_paid": None, "diamond_paid_source": None,
                "icons_found": ["diamond", "gold", "tonic"], "detail_error": None, "detail_closed": None}

    def task(self, entry, task_id, gap=3.0):
        rows = task_journal.rows()
        if rows and rows[-1]["end"] is None:
            task_journal.record(rows[-1]["entry"], rows[-1]["task_id"], "succeeded", now=self.clock[0])
        self.clock[0] += gap
        task_journal.record(entry, task_id, "start", now=self.clock[0])
        self.clock[0] += 20

    def run_point(self, mark, kind, task_id, entry, context=None):
        ok = point.LedgerPoint().run(context or NoConfig(), argv(mark, kind, task_id, entry))
        self.clock[0] += 30
        return ok

    def events(self, kind):
        events = MemoryAccountStore.data.get("arbitrage", {}).get("inventory", {}).get("events", [])
        return [event for event in events if event.get("kind") == kind]

    def test_first_daily_leaves_mark_scans_everything_and_reads_currency(self):
        self.task("Mail_HomePage", 101)
        self.assertTrue(self.run_point("begin", "daily", 101, "Mail_HomePage"))
        mark, = self.events("ledger_mark")
        self.assertEqual((mark["mark"], mark["type"], mark["node"]), ("begin", "daily", "Ledger_Node"))
        self.assertEqual(mark["task"], {"entry": "Mail_HomePage", "task_id": 101})
        self.assertEqual(mark["session"], task_journal.SESSION)
        self.assertEqual([row["task_id"] for row in mark["tasks"]], [101])
        scan, = self.scans
        self.assertEqual(scan["scope"], list(ALL_SCOPES))
        self.assertEqual(scan["label"], "记账·日常开头")
        self.assertEqual(scan["origin"]["mark"], "begin")
        self.assertEqual(scan["origin"]["task"]["task_id"], 101)
        currency, = self.events("currency_reading")
        self.assertEqual((currency["scan_id"], currency["label"], currency["gold"]), ("scan1", "记账·日常开头", 12345))

    def test_second_daily_leaves_mark_without_scanning(self):
        self.task("Mail_HomePage", 101)
        self.run_point("begin", "daily", 101, "Mail_HomePage")
        self.task("Pass_HomePage", 102)
        self.run_point("begin", "daily", 102, "Pass_HomePage")
        self.assertEqual(len(self.scans), 1)
        marks = self.events("ledger_mark")
        self.assertEqual([mark["task"]["task_id"] for mark in marks], [101, 102])
        self.assertEqual([row["task_id"] for row in marks[1]["tasks"]], [101, 102])   # 上一条标记以来的任务起止
        self.assertIsNotNone(marks[1]["tasks"][0]["end"])

    def test_task_that_left_stock_alone_rides_along_without_a_rescan(self):
        # 刷粉只出方案：任务行上记了 quiet（task_journal.note），下一个位置不因它全盘，标记里那一行带着 quiet 给做账看
        self.task("Mail_HomePage", 101)
        self.run_point("begin", "daily", 101, "Mail_HomePage")
        self.task("EquipPowder_Entry", 102)
        task_journal.note(102, quiet=True)
        self.task("Pass_HomePage", 103)
        self.run_point("begin", "daily", 103, "Pass_HomePage")
        self.assertEqual(len(self.scans), 1)
        rows = self.events("ledger_mark")[-1]["tasks"]
        self.assertEqual([(row["task_id"], row.get("quiet")) for row in rows], [(101, None), (102, True), (103, None)])

    def test_cutoff_marks_and_scans_only_after_crossing(self):
        self.clock[0] = T0 + 12 * 3600 - 400   # T0 是 UTC 正午：离 09:00 KST 不到 7 分钟
        self.task("Arbitrage_Start", 101)
        self.run_point("begin", "shop", 101, "Arbitrage_Start")
        self.run_point("cutoff", "shop", 101, "Arbitrage_Start")          # 还没跨日：不盘、不留标记
        self.assertEqual([mark["mark"] for mark in self.events("ledger_mark")], ["begin"])
        self.clock[0] += 600
        self.run_point("cutoff", "shop", 101, "Arbitrage_Start")
        cut = self.events("ledger_mark")[-1]
        self.assertEqual((cut["mark"], cut["type"]), ("cutoff", "shop"))
        self.assertEqual((self.scans[-1]["label"], self.scans[-1]["scope"]), ("记账·商店换日切点", list(ALL_SCOPES)))
        self.assertEqual(self.scans[-1]["origin"]["mark"], "cutoff")
        self.run_point("end", "shop", 101, "Arbitrage_Start")
        self.assertEqual([scan["scope"] for scan in self.scans], [list(ALL_SCOPES), list(ALL_SCOPES), ["A"]])
        self.assertEqual([mark["mark"] for mark in self.events("ledger_mark")], ["begin", "cutoff", "end"])

    def test_token_shop_probe_leaves_no_mark_and_reads_the_top_bar(self):
        """代币商店进店前：按需补盘（这里是本次运行第一盘，全盘），不留标记；另读一次顶栏，不挂盘点、带 origin。"""
        self.task("TokenShop_Start", 101)
        self.assertTrue(self.run_point("probe", "exchange", 101, "TokenShop_Start"))
        self.assertEqual(self.events("ledger_mark"), [])
        scan, = self.scans
        self.assertEqual((scan["scope"], scan["label"], scan["origin"]["mark"]), (list(ALL_SCOPES), "记账·商店兑换开头", "probe"))
        attached, bar = self.events("currency_reading")
        self.assertEqual(attached["scan_id"], "scan1")
        self.assertEqual((bar["scan_id"], bar["origin"]["mark"], bar["origin"]["type"], bar["gold"], bar["tonic"]),
                         (None, "probe", "exchange", 12345, 9))
        self.assertEqual(self.currency_calls[-1], False)   # 顶栏那一次不点开钻石弹窗

    def test_token_shop_late_mark_never_scans(self):
        """离店后（买成过）留事后的始标记：哪怕前面没盘过也不在这里盘，结束游戏收尾时盘掉。"""
        self.task("TokenShop_Start", 101)
        self.currency_queue = [{"tonic": None}]   # 顶栏第一下没读到神药，原地再读
        self.run_point("begin", "exchange", 101, "TokenShop_Start")
        mark, = self.events("ledger_mark")
        self.assertEqual((mark["mark"], mark["type"]), ("begin", "exchange"))
        self.assertEqual(self.scans, [])
        bar, = self.events("currency_reading")
        self.assertEqual((bar["label"], bar["tonic"], bar["origin"]["mark"]), ("记账·商店兑换收尾", 9, "begin"))
        self.assertEqual(self.sleeps, [point.CURRENCY_WAIT])
        self.task("Close_HomePage", 102)
        self.run_point("queue_end", None, 102, "Close_HomePage")
        self.assertEqual(self.scans[-1]["scope"], list(ALL_SCOPES))   # 之前没有可接的盘点：收尾全盘

    def test_token_shop_probe_scan_that_did_not_return_still_reads_currency(self):
        """进店前补盘没回到原位：之后三处入口都先回主页，可以换页面——去箱庭把这一盘的货币读到，顶栏也在那里读。"""
        context = Roaming()
        self.task("TokenShop_Start", 101)
        self.scan_result = {"executed": True, "returned": False}
        self.run_point("probe", "exchange", 101, "TokenShop_Start", context)
        self.assertEqual(context.ran, ["Global_ToSandBox"])                       # 页面不明：不在原地读
        attached, bar = self.events("currency_reading")
        self.assertEqual((attached["scan_id"], attached["gold"]), ("scan1", 12345))
        self.assertEqual((bar["scan_id"], bar["origin"]["mark"], bar["gold"], bar["tonic"]), (None, "probe", 12345, 9))

    def test_token_shop_top_bar_resets_the_page_until_it_is_read(self):
        """离店后那次顶栏原地读不全：回箱庭、再回主界面各读几次（这两次读数是拆金币、神药的唯一依据）。"""
        context = Roaming()
        self.task("TokenShop_Start", 101)
        self.currency_queue = [{"gold": None}] * (point.CURRENCY_TRIES * 2) + [{"tonic": None}]
        self.run_point("begin", "exchange", 101, "TokenShop_Start", context)
        self.assertEqual(context.ran, ["Global_ToSandBox", "Global_ToHomePage"])
        bar, = self.events("currency_reading")
        self.assertEqual((bar["gold"], bar["tonic"], bar["origin"]["mark"]), (12345, 9, "begin"))
        self.assertEqual(self.currency_calls, [False] * (point.CURRENCY_TRIES * 2 + 1))   # 顶栏从不点开钻石弹窗

    def test_token_shop_top_bar_does_not_roam_when_the_task_is_stopping(self):
        context = Roaming(stopping=True)
        self.task("TokenShop_Start", 101)
        self.currency_queue = [{"gold": None}] * 10
        self.run_point("begin", "exchange", 101, "TokenShop_Start", context)
        self.assertEqual(context.ran, [])
        self.assertIsNone(self.events("currency_reading")[-1]["gold"])

    def test_k21_collect_marks_carry_the_cycle_records(self):
        MemoryAccountStore.data = {"cycles": {"Story_01_血骑士@g_weekly": "2025-11-15 20:00:00",
                                              "Daily_Mail@daily": "2025-11-15 20:01:00"}}   # 日常的完成记录不带
        self.task("Collect_StartGame_HomePage", 101)
        self.run_point("begin", "collect", 101, "Collect_StartGame_HomePage")
        self.task("Mail_HomePage", 102)
        self.run_point("begin", "daily", 102, "Mail_HomePage")
        collect, daily = self.events("ledger_mark")
        self.assertEqual(collect["cards"], {"Story_01_血骑士@g_weekly": "2025-11-15 20:00:00"})
        self.assertNotIn("cards", daily)

    def test_collect_end_hands_over_the_last_card_before_marking(self):
        self.task("Collect_StartGame_HomePage", 101)
        self.run_point("begin", "collect", 101, "Collect_StartGame_HomePage")
        task = {"entry": "Collect_StartGame_HomePage", "task_id": 101}
        point.loot_cards.enter("Story_01_血骑士", task=task, account="7", now=self.clock[0])
        point.loot_cards.add_point({"time": self.clock[0] + 5, "items": [{"name": "兽肉", "count": 12, "known": True}]},
                                   card="Story_01_血骑士", task=task)
        self.run_point("end", "collect", 101, "Collect_StartGame_HomePage")   # 次数用完，卡没吸完
        events = MemoryAccountStore.data["arbitrage"]["inventory"]["events"]
        kinds = [event["kind"] for event in events]
        self.assertLess(kinds.index("collect_loot"), len(kinds) - 1 - kinds[::-1].index("ledger_mark"))
        loot, = self.events("collect_loot")
        self.assertEqual((loot["card"], loot["end"], loot["items"], loot["task"]),
                         ("Story_01_血骑士", "task_end", {"兽肉": 12}, task))
        self.assertNotIn("account", loot)

    def test_later_position_hands_over_a_stopped_collect(self):
        task = {"entry": "Collect_StartGame_HomePage", "task_id": 101}
        point.loot_cards.enter("Story_01_血骑士", task=task, account="7", now=self.clock[0])
        point.loot_cards.add_point({"time": self.clock[0] + 5, "items": [{"name": "兽肉", "count": 3, "known": True}]},
                                   card="Story_01_血骑士", task=task)
        self.task("Mail_HomePage", 102)
        self.run_point("begin", "daily", 102, "Mail_HomePage")
        loot, = self.events("collect_loot")
        self.assertEqual(loot["end"], "later")

    def test_normal_end_mark_needs_a_begin_in_the_same_task(self):
        self.task("Mail_HomePage", 101)
        self.run_point("begin", "daily", 101, "Mail_HomePage")
        self.task("Collect_StartGame_HomePage", 102)
        self.run_point("end", "collect", 102, "Collect_StartGame_HomePage")       # 任务开头就次数已满
        self.assertEqual([mark["mark"] for mark in self.events("ledger_mark")], ["begin"])
        self.assertEqual(self.scans[-1]["scope"], ["B", "C"])                      # 仍替日常收尾
        self.task("Collect_StartGame_HomePage", 103)
        self.run_point("begin", "collect", 103, "Collect_StartGame_HomePage")
        self.run_point("end", "collect", 103, "Collect_StartGame_HomePage")
        self.assertEqual([mark["mark"] for mark in self.events("ledger_mark")], ["begin", "begin", "end"])
        self.assertEqual(self.scans[-1]["label"], "记账·吸取结束")

    def test_unconfirmed_account_writes_nothing(self):
        self.task("Mail_HomePage", 101)
        asked = []

        def unconfirmed(context, where="", stop=True):
            asked.append(stop)
            return False

        with patch.object(point, "sync_from_context", unconfirmed):
            self.assertTrue(self.run_point("begin", "daily", 101, "Mail_HomePage"))
        self.assertEqual((self.events("ledger_mark"), self.scans), ([], []))
        self.assertEqual(asked, [False])                   # 只问一声，不替所在流程停任务

    def test_k16_switch_off_does_nothing_at_all(self):
        self.task("Mail_HomePage", 101)
        ledger_config.remember_injected({"scan": "No"})
        with patch.object(point, "sync_from_context", side_effect=AssertionError("关着时不该碰账号")):
            self.assertTrue(self.run_point("begin", "daily", 101, "Mail_HomePage"))
        self.assertEqual((self.events("ledger_mark"), self.scans), ([], []))
        self.assertEqual(point._STATES, {})

    def test_vscode_without_the_config_task_does_nothing_and_says_so_once(self):
        """插件里从节点直接启动只跑那一个节点、不带选项：没跑过「⚙️ 库存记账」就不盘、不留标记，提示只说一次；
        跑过配置任务就照它下发的。"""
        ledger_config._INJECTED.clear()
        point._VSCODE_NOTED.clear()
        self.addCleanup(point._VSCODE_NOTED.clear)
        vscode, said = SimpleNamespace(source="injected", client=ledger_config.VSCODE_CLIENT), []
        with patch.object(point, "current_session", lambda: vscode), patch.object(point.mfaalog, "info", said.append):
            with patch.object(point, "sync_from_context", side_effect=AssertionError("关着时不该碰账号")):
                self.task("Mail_HomePage", 101)
                self.assertTrue(self.run_point("begin", "daily", 101, "Mail_HomePage"))
                self.assertTrue(self.run_point("end", "daily", 101, "Mail_HomePage"))
            self.assertEqual((self.events("ledger_mark"), self.scans, self.reports), ([], [], []))
            self.assertEqual(len(said), 1)
            ledger_config.remember_injected({"scan": "Yes"})           # 任务配置里排了「⚙️ 库存记账」、选 Yes
            self.task("Pass_HomePage", 102)
            self.run_point("begin", "daily", 102, "Pass_HomePage")
        self.assertEqual(len(self.events("ledger_mark")), 1)
        self.assertEqual(len(self.scans), 1)

    def test_full_range_option_scans_everything_but_only_when_the_rule_says_scan(self):
        ledger_config.remember_injected({"full": "每次全盘"})
        self.task("Arbitrage_Start", 101)
        self.run_point("begin", "shop", 101, "Arbitrage_Start")
        self.run_point("end", "shop", 101, "Arbitrage_Start")                     # 规则只要 A，选项改成全盘
        self.task("Close_HomePage", 102)
        self.run_point("queue_end", None, 102, "Close_HomePage")                  # 规则说不盘：仍不盘
        self.assertEqual([scan["scope"] for scan in self.scans], [list(ALL_SCOPES), list(ALL_SCOPES)])


    def test_report_follows_every_scan_that_ran_unless_switched_off(self):
        self.task("Mail_HomePage", 101)
        self.run_point("begin", "daily", 101, "Mail_HomePage")                    # 盘了 → 出报表
        self.task("Pass_HomePage", 102)
        self.run_point("begin", "daily", 102, "Pass_HomePage")                    # 同类型接着做，不盘 → 不出
        self.assertEqual(self.reports, ["记账·日常开头"])
        self.scan_result = {"executed": False, "returned": False}
        self.task("Arbitrage_Start", 103)
        self.run_point("begin", "shop", 103, "Arbitrage_Start")                   # 该盘但没执行 → 不出
        self.assertEqual(len(self.reports), 1)
        ledger_config.remember_injected({"report": "No"})
        self.scan_result = {"executed": True, "returned": True}
        self.run_point("end", "shop", 103, "Arbitrage_Start")                     # 报表开关关着 → 照盘、不出
        self.assertEqual((len(self.scans), len(self.reports)), (3, 1))

    def test_rerun_right_after_shop_end_resumes_the_last_run(self):
        """11-19 用户定：上一次运行刚在商店收尾盘完就重跑，本次第一个位置不再全盘；隔了一分钟以上照常全盘。"""
        def stamp(seconds):
            return datetime.fromtimestamp(seconds, timezone.utc).isoformat()

        origin = {"mark": "end", "type": "shop", "session": "old", "task": {"task_id": 9}, "node": "Ledger_End_Shop"}
        last_run = [{"kind": "ledger_mark", **origin, "recorded_at": stamp(T0 - 100)},
                    {"kind": "inventory_scan", "scan_id": "old1", "label": "记账·商店结束", "scope": ["A"],
                     "termination": "section_end", "unknown": {}, "origin": origin,
                     "finished_at": stamp(T0 - 30), "recorded_at": stamp(T0 - 30)},
                    {"kind": "currency_reading", "recorded_at": stamp(T0 - 25)}]
        with patch.object(point, "get_events", lambda: last_run):
            self.task("Arbitrage_Start", 201)
            self.run_point("begin", "shop", 201, "Arbitrage_Start")
            self.assertEqual(self.scans, [])                                         # 接着上一次的收尾盘
            self.run_point("end", "shop", 201, "Arbitrage_Start")
            self.assertEqual([scan["scope"] for scan in self.scans], [["A"]])
            point._STATES.clear()                                                    # 又一次运行，但隔得久了
            self.clock[0] += 300
            self.task("Arbitrage_Start", 301)
            self.run_point("begin", "shop", 301, "Arbitrage_Start")
            self.assertEqual(self.scans[-1]["scope"], list(ALL_SCOPES))

    def test_closing_positions_refresh_the_report_even_without_a_scan(self):
        self.task("Arbitrage_Start", 101)
        self.run_point("begin", "shop", 101, "Arbitrage_Start")
        self.run_point("end", "shop", 101, "Arbitrage_Start")
        self.task("Ledger_Settle_Manual", 102)
        self.run_point("manual", None, 102, "Ledger_Settle_Manual")               # 没有没盘掉的活动：不盘，但出一次报表
        self.assertEqual((len(self.scans), self.reports[-1], len(self.reports)), (2, "记账·手动结账", 3))
        self.task("Close_HomePage", 103)
        self.run_point("queue_end", None, 103, "Close_HomePage")
        self.assertEqual(self.shown, [False, True, True, False])                # 商店收尾盘与手动结账出完自己打开（U61、11-19）

    def test_manual_settle_opens_the_report_on_desktop_only(self):
        opened = []
        result = {"days": ["2026-11-15"], "latest": Path("Z:/报表/latest.html"), "summary": "摘要", "entry": None}
        with patch.object(point, "_report", REAL_REPORT), patch.object(point, "_open", opened.append), \
                patch.object(MemoryAccountStore, "CONFIG_DIR", "Z:/存档", create=True), \
                patch.object(point.inventory_report_output, "generate_reports", return_value=result) as generate:
            with patch.object(MemoryAccountStore, "_storage_policy", SimpleNamespace(portable_root=Path("Z:/装")),
                              create=True):
                point._report("记账·商店结束")
                point._report("记账·手动结账", show=True)
                self.assertEqual(generate.call_args.kwargs["entry_dir"], Path("Z:/装"))
            with patch.object(MemoryAccountStore, "_storage_policy", SimpleNamespace(portable_root=None), create=True):
                point._report("记账·手动结账", show=True)                          # 安卓、指定存档目录：不开
        self.assertEqual(opened, [Path("Z:/报表/latest.html")])

    def test_stock_not_fully_read_is_rescanned_once(self):
        self.queued = [{"executed": True, "returned": True,
                        "unknown": {"兽肉": "state_lost", "精炼石": "state_lost", "鸡蛋": "template_missing"}},
                       {"executed": True, "returned": True, "unknown": {}}]
        with patch.object(point, "scope_names", lambda context, scope: {"兽肉", "米", "鸡蛋"}):
            self.task("Mail_HomePage", 101)
            self.run_point("begin", "daily", 101, "Mail_HomePage")
        first, again = self.scans
        self.assertEqual((again["label"], again["scope"], again["targets"]), ("记账·日常开头·重扫", ["A"], ["兽肉"]))
        self.assertEqual(again["origin"], {**first["origin"], "retry_of": "scan1"})
        currency, = self.events("currency_reading")                              # 货币只读一次，记在原来那次名下
        self.assertEqual(currency["scan_id"], "scan1")
        self.assertEqual(point._STATES["7"].last_scan["scan_id"], "scan1")

    def test_rescan_only_for_stock_and_only_once(self):
        with patch.object(point, "scope_names", lambda context, scope: {"兽肉", "米"}):
            self.queued = [{"executed": True, "returned": True, "unknown": {"精炼石": "state_lost"}}]   # 只有养成材料没读准
            self.task("Mail_HomePage", 101)
            self.run_point("begin", "daily", 101, "Mail_HomePage")
            self.assertEqual(len(self.scans), 1)
            self.queued = [{"executed": True, "returned": True, "unknown": {"兽肉": "stopped"}}]       # 任务被停：不重扫
            self.task("Arbitrage_Start", 102)
            self.run_point("begin", "shop", 102, "Arbitrage_Start")
            self.assertEqual(len(self.scans), 2)
            self.queued = [{"executed": True, "returned": True, "unknown": {"兽肉": "state_lost"}},
                           {"executed": True, "returned": False, "unknown": {"兽肉": "state_lost"}}]
            self.run_point("end", "shop", 102, "Arbitrage_Start")
        self.assertEqual(len(self.scans), 4)                                       # 重扫还不全也只扫一次
        self.assertEqual(len(self.events("currency_reading")), 3)                  # 重扫没回到原位：收尾位置换到箱庭照样读

    def test_rescan_that_did_not_run_decides_where_we_are(self):
        """重扫没走到扫描核心（进包半路失败）时页面可能已离开原位：位置看这一趟，不沿用首趟的「已回原位」（PR #605 机审第 4 条）。"""
        self.queued = [{"executed": True, "returned": True, "unknown": {"兽肉": "state_lost"}},
                       {"executed": False}]                                         # 假盘点：没执行的一律 returned=False
        with patch.object(point, "scope_names", lambda context, scope: {"兽肉", "米"}):
            self.task("Mail_HomePage", 101)
            self.assertTrue(self.run_point("begin", "daily", 101, "Mail_HomePage"))
        self.assertEqual(len(self.scans), 2)
        self.assertEqual(self.events("currency_reading"), [])                      # 开头位置：不在原地读货币，页面交给所在流程恢复
        self.assertEqual(point._STATES["7"].last_scan["scan_id"], "scan1")          # 首趟照算盘过

    def test_report_failure_is_only_logged(self):
        with patch.object(point, "_report", REAL_REPORT), \
                patch.object(MemoryAccountStore, "CONFIG_DIR", "Z:/不存在", create=True), \
                patch.object(point.inventory_report_output, "generate_reports", side_effect=OSError("磁盘满")):
            self.task("Mail_HomePage", 101)
            self.assertTrue(self.run_point("begin", "daily", 101, "Mail_HomePage"))
        self.assertEqual(len(self.scans), 1)

    def test_scan_that_did_not_run_or_return(self):
        self.task("Mail_HomePage", 101)
        self.scan_result = {"executed": False, "returned": False}
        self.assertTrue(self.run_point("begin", "daily", 101, "Mail_HomePage"))
        self.assertEqual(self.events("currency_reading"), [])
        self.assertIsNone(point._STATES["7"].last_scan)
        self.scan_result = {"executed": True, "returned": False}                  # 盘了但没回到原位：不读货币
        self.task("Pass_HomePage", 102)
        self.run_point("begin", "daily", 102, "Pass_HomePage")
        self.assertEqual(self.events("currency_reading"), [])
        self.assertEqual(point._STATES["7"].last_scan["scan_id"], "scan2")

    def test_scan_cut_off_midway_is_not_counted(self):
        self.queued = [{"executed": True, "returned": True, "termination": "state_lost",
                        "unknown": {"精炼石": "state_lost", "金矿石": "corner_unconfirmed"}}]
        with patch.object(point, "scope_names", lambda context, scope: {"兽肉", "米"}):
            self.task("Mail_HomePage", 101)
            self.run_point("begin", "daily", 101, "Mail_HomePage")
            state = point._STATES["7"]
            self.assertIsNone(state.last_scan)                                     # 不算盘过
            self.assertEqual([item["kind"] for item in state.pending], ["daily"])  # 日常的活动还挂着
            self.assertEqual(len(self.events("currency_reading")), 1)              # 回到了原位：货币照读
            self.assertEqual(self.reports, ["记账·日常开头"])                        # 读到的那部分进了凭证：报表照出
            self.task("Collect_StartGame_HomePage", 102)
            self.run_point("begin", "collect", 102, "Collect_StartGame_HomePage")
        self.assertEqual(self.scans[-1]["scope"], list(ALL_SCOPES))                # 下一个位置接着补：全盘
        self.assertEqual(point._STATES["7"].last_scan["scan_id"], "scan2")

    def test_every_cut_off_reason_counts_as_not_scanned(self):
        for termination in ("stopped", "timeout", "state_lost", "error", "page_limit", None):
            with self.subTest(termination=termination):
                point._STATES.clear()
                self.queued = [{"executed": True, "returned": True, "termination": termination, "unknown": {}}]
                self.task("Mail_HomePage", 101)
                self.run_point("begin", "daily", 101, "Mail_HomePage")
                self.assertIsNone(point._STATES["7"].last_scan)
        for termination in ("all_found", "list_bottom", "section_end"):
            with self.subTest(termination=termination):
                point._STATES.clear()
                self.queued = [{"executed": True, "returned": True, "termination": termination,
                                "unknown": {"兽肉": "detail_unreadable"}}]               # 有没读准的照样算盘过
                self.task("Mail_HomePage", 101)
                self.run_point("begin", "daily", 101, "Mail_HomePage")
                self.assertIsNotNone(point._STATES["7"].last_scan)

    def test_stock_only_scan_cut_off_but_refilled_by_rescan_counts(self):
        with patch.object(point, "scope_names", lambda context, scope: {"兽肉", "米", "鸡蛋"}):
            self.task("Collect_StartGame_HomePage", 101)
            self.run_point("begin", "collect", 101, "Collect_StartGame_HomePage")
            self.queued = [{"executed": True, "returned": True, "termination": "state_lost",
                            "unknown": {"兽肉": "state_lost", "米": "corner_unconfirmed", "鸡蛋": "template_missing"}},
                           {"executed": True, "returned": True, "unknown": {}}]
            self.run_point("end", "collect", 101, "Collect_StartGame_HomePage")
            self.assertEqual(self.scans[-1]["targets"], ["兽肉", "米"])
            self.assertEqual(point._STATES["7"].last_scan["scan_id"], "scan2")    # 断掉的都补上了：算盘过
            self.task("Arbitrage_Start", 102)
            self.run_point("begin", "shop", 102, "Arbitrage_Start")
            self.assertEqual(len(self.scans), 3)                                   # 商店开头一盘两用
            self.queued = [{"executed": True, "returned": True, "termination": "state_lost",
                            "unknown": {"兽肉": "state_lost"}},
                           {"executed": True, "returned": True, "unknown": {"兽肉": "detail_unreadable"}}]
            self.run_point("end", "shop", 102, "Arbitrage_Start")
        self.assertEqual(point._STATES["7"].last_scan["scan_id"], "scan2")        # 重扫也没补上：不算
        self.assertEqual([item["kind"] for item in point._STATES["7"].pending], ["shop"])

    def test_closing_scan_cut_off_is_rescanned_across_all_scopes(self):
        """U69：收尾那一盘半路断了，后面没有下一盘——没走到的各类当场一起重扫一次；补齐了就算盘过。"""
        self.clock[0] = T0 + 12 * 3600 - 400                                       # 08:53 KST 进店
        with patch.object(point, "scope_names", lambda context, scope: {"兽肉", "米"}):
            self.task("Arbitrage_Start", 101)
            self.run_point("begin", "shop", 101, "Arbitrage_Start")
            self.clock[0] += 900                                                   # 收尾跨过 09:00 KST：全盘
            self.queued = [{"executed": True, "returned": True, "termination": "state_lost",
                            "unknown": {"精炼石": "state_lost", "兽肉": "state_lost", "鸡蛋": "template_missing"}},
                           {"executed": True, "returned": True, "unknown": {}}]
            self.run_point("end", "shop", 101, "Arbitrage_Start")
        whole, again = self.scans[-2:]
        self.assertEqual(whole["scope"], list(ALL_SCOPES))
        self.assertEqual((again["scope"], again["targets"]), (list(ALL_SCOPES), ["兽肉", "精炼石"]))
        self.assertEqual(again["origin"]["retry_of"], "scan2")
        self.assertEqual(point._STATES["7"].last_scan["scan_id"], "scan2")        # 补齐了：算盘过
        self.assertEqual(point._STATES["7"].pending, [])

    def test_begin_scan_cut_off_rescans_only_stock(self):
        with patch.object(point, "scope_names", lambda context, scope: {"兽肉", "米"}):
            self.queued = [{"executed": True, "returned": True, "termination": "state_lost",
                            "unknown": {"精炼石": "state_lost", "兽肉": "state_lost"}},
                           {"executed": True, "returned": True, "unknown": {}}]
            self.task("Mail_HomePage", 101)
            self.run_point("begin", "daily", 101, "Mail_HomePage")
        self.assertEqual((self.scans[-1]["scope"], self.scans[-1]["targets"]), (["A"], ["兽肉"]))   # 开头位置后面还有盘点
        self.assertIsNone(point._STATES["7"].last_scan)                             # B 没补上：不算

    def test_stopped_stock_scan_is_not_rescued_by_other_rescans(self):
        with patch.object(point, "scope_names", lambda context, scope: {"兽肉", "米"}):
            self.task("Collect_StartGame_HomePage", 101)
            self.run_point("begin", "collect", 101, "Collect_StartGame_HomePage")
            self.queued = [{"executed": True, "returned": True, "termination": "stopped",
                            "unknown": {"兽肉": "stopped", "米": "detail_unreadable"}},
                           {"executed": True, "returned": True, "unknown": {}}]
            self.run_point("end", "collect", 101, "Collect_StartGame_HomePage")
        self.assertEqual(self.scans[-1]["targets"], ["米"])                         # 被停的不重扫
        self.assertEqual(point._STATES["7"].last_scan["scan_id"], "scan1")        # 补上的不是断掉的那几样：不算

    def test_currency_missing_is_read_again_in_place(self):
        self.currency_queue = [{"gold": None, "tonic": None}, {"tonic": None, "diamond": None}]
        self.task("Mail_HomePage", 101)
        self.run_point("begin", "daily", 101, "Mail_HomePage")
        currency, = self.events("currency_reading")                               # 拼成一条，挂在这次盘点名下
        self.assertEqual((currency["gold"], currency["diamond"], currency["tonic"]), (12345, 678, 9))
        self.assertEqual((self.currency_calls, self.sleeps), ([None, False, False], [1.0, 1.0]))

    def test_begin_position_never_leaves_the_page_for_currency(self):
        self.currency_queue = [{"gold": None}] * 5
        context = Roaming()
        self.task("Mail_HomePage", 101)
        self.run_point("begin", "daily", 101, "Mail_HomePage", context)
        self.assertEqual(context.ran, [])                                          # 后面还有流程：不换页面
        currency, = self.events("currency_reading")
        self.assertIsNone(currency["gold"])
        self.assertEqual(len(self.currency_calls), point.CURRENCY_TRIES)

    def test_closing_position_goes_to_sandbox_then_home_until_currency_is_read(self):
        context = Roaming()
        self.task("Arbitrage_Start", 101)
        self.run_point("begin", "shop", 101, "Arbitrage_Start", context)
        self.currency_queue = [{"gold": None}] * (point.CURRENCY_TRIES * 2) + [{"tonic": None}]
        self.run_point("end", "shop", 101, "Arbitrage_Start", context)
        self.assertEqual(context.ran, ["Global_ToSandBox", "Global_ToHomePage"])  # 原地、箱庭都没读到金币，再回主界面
        currency = self.events("currency_reading")[-1]
        self.assertEqual((currency["scan_id"], currency["gold"], currency["tonic"]), ("scan2", 12345, 9))
        self.assertEqual(len(self.currency_calls), 1 + point.CURRENCY_TRIES * 2 + 1)

    def test_closing_scan_that_did_not_return_reads_currency_in_the_sandbox(self):
        context = Roaming()
        self.task("Arbitrage_Start", 101)
        self.run_point("begin", "shop", 101, "Arbitrage_Start", context)
        self.scan_result = {"executed": True, "returned": False}
        self.run_point("end", "shop", 101, "Arbitrage_Start", context)
        self.assertEqual(context.ran, ["Global_ToSandBox"])                       # 页面不明：不在原地读
        self.assertEqual(self.events("currency_reading")[-1]["scan_id"], "scan2")
        self.assertEqual(len(self.currency_calls), 2)

    def test_stopping_task_does_not_roam_for_currency(self):
        context = Roaming(stopping=True)
        self.task("Arbitrage_Start", 101)
        self.currency_queue = [{"gold": None}] * 10
        self.run_point("begin", "shop", 101, "Arbitrage_Start", context)
        self.run_point("end", "shop", 101, "Arbitrage_Start", context)
        self.assertEqual(context.ran, [])
        self.assertIsNone(self.events("currency_reading")[-1]["gold"])

    def test_errors_never_break_the_host_flow(self):
        self.task("Mail_HomePage", 101)
        self.assertTrue(point.LedgerPoint().run(NoConfig(), argv("pause", None, 101, "Mail_HomePage")))
        self.assertTrue(point.LedgerPoint().run(NoConfig(), argv("begin", None, 101, "Mail_HomePage")))
        with patch.object(point, "run_bag_scan", side_effect=RuntimeError("进包失败")):
            self.assertTrue(self.run_point("begin", "daily", 101, "Mail_HomePage"))
        self.assertEqual(self.scans, [])

    def test_scan_crash_still_settles_so_the_mark_pair_survives(self):
        """穿透复核第 7 条：始标记已经落盘，盘点那一段抛了错——内存里的状态照样跟上，
        同一任务到结束位置照留结束标记（这一对标记不变成「未正常结束」）、照收尾盘。"""
        self.task("Arbitrage_Start", 101)
        with patch.object(point, "run_bag_scan", side_effect=RuntimeError("进包失败")):
            self.assertTrue(self.run_point("begin", "shop", 101, "Arbitrage_Start"))
        state = point._STATES["7"]
        self.assertEqual((state.begun, [item["kind"] for item in state.pending], state.last_scan),
                         ({(101, "shop")}, ["shop"], None))
        self.run_point("end", "shop", 101, "Arbitrage_Start")
        self.assertEqual([mark["mark"] for mark in self.events("ledger_mark")], ["begin", "end"])
        self.assertEqual(self.scans[-1]["label"], "记账·商店结束")

    def test_position_tells_the_task_whether_stock_readings_still_connect(self):
        """穿透复核第 4 条：该盘而没执行，任务行上记 stock_current=False，出售与补查就不认更早的读数。"""
        def current(task_id):
            return next(row for row in task_journal.rows() if row["task_id"] == task_id).get("stock_current")

        self.task("Collect_StartGame_HomePage", 101)
        self.run_point("begin", "collect", 101, "Collect_StartGame_HomePage")     # 盘了
        self.assertIs(current(101), True)
        self.scan_result = {"executed": False, "returned": False}
        self.run_point("end", "collect", 101, "Collect_StartGame_HomePage")       # 收尾那盘没执行
        self.assertIs(current(101), False)
        self.task("Arbitrage_Start", 102)
        self.assertIsNone(current(102))                                            # 还没走到记账位置
        self.run_point("begin", "shop", 102, "Arbitrage_Start")                   # 开头的补盘也没执行
        self.assertIs(current(102), False)
        self.scan_result = {"executed": True, "returned": True}
        self.task("Arbitrage_Start", 103)
        self.run_point("begin", "shop", 103, "Arbitrage_Start")                   # 这回补上了
        self.assertIs(current(103), True)
        self.run_point("end", "shop", 103, "Arbitrage_Start")
        self.task("Arbitrage_Start", 104)
        self.run_point("begin", "shop", 104, "Arbitrage_Start")                   # 不用盘：上一次一盘两用
        self.assertEqual((len(self.scans), current(104)), (5, True))
        with patch.object(point, "run_bag_scan", side_effect=RuntimeError("进包失败")):
            self.task("Mail_HomePage", 105)
            self.run_point("begin", "daily", 105, "Mail_HomePage")                # 该盘、盘点那段出错：一样记没接上
        self.assertIs(current(105), False)

    def test_list_and_gap_come_from_the_node_and_stay_for_the_report(self):
        """穿透复核第 5 条：免记名单与连续阈值取自节点，读成一次就留着——之后节点读不到、出报表，用的都是这一份。"""
        class Config:
            def get_node_object(self, name):
                return SimpleNamespace(attach={"quiet": ["Fishing_Start"], "gap_seconds": 5})

        def passed(generate):
            return generate.call_args.kwargs["quiet"], generate.call_args.kwargs["gap"]

        result = {"days": [], "latest": None, "summary": "", "entry": None}
        with patch.object(point, "_report", REAL_REPORT), \
                patch.object(MemoryAccountStore, "CONFIG_DIR", "Z:/存档", create=True), \
                patch.object(point.inventory_report_output, "generate_reports", return_value=result) as generate:
            self.task("Arbitrage_Start", 101)
            self.run_point("begin", "shop", 101, "Arbitrage_Start")               # 节点读不到、也没读成过：内置值
            self.assertEqual(passed(generate), (point.ledger_rules.QUIET, point.ledger_rules.GAP_SECONDS))
            self.run_point("end", "shop", 101, "Arbitrage_Start")
            self.task("Fishing_Start", 102)                                        # 没接记账的任务，夹在中间
            self.task("Arbitrage_Start", 103)
            self.run_point("begin", "shop", 103, "Arbitrage_Start", Config())     # 节点说它不算活动：不用补盘
            self.assertEqual(len(self.scans), 2)
            self.run_point("end", "shop", 103, "Arbitrage_Start")                 # 这回节点读不到：沿用上一次读成的
            self.assertEqual(passed(generate), (("Fishing_Start",), 5.0))

    def test_accounts_do_not_share_state(self):
        self.task("Mail_HomePage", 101)
        self.run_point("begin", "daily", 101, "Mail_HomePage")
        self.task("Pass_HomePage", 102)
        with patch.object(MemoryAccountStore, "_current_account_id", "8"):
            self.run_point("begin", "daily", 102, "Pass_HomePage")
        self.assertEqual([scan["scope"] for scan in self.scans], [list(ALL_SCOPES), list(ALL_SCOPES)])


class LedgerConfigTests(unittest.TestCase):
    INTERFACE = {"option": {
        "记账盘点": {"type": "switch", "default_case": "Yes", "cases": [{"name": "Yes"}, {"name": "No"}]},
        "记账盘点范围": {"type": "select", "cases": [{"name": "按规则"}, {"name": "每次全盘"}]},
        "记账报表": {"type": "switch", "default_case": "Yes", "cases": [{"name": "Yes"}, {"name": "No"}]}}}

    def task(self, *options):
        return {"TaskItems": [{"entry": "Daily_HomePage", "option": [{"name": "记账盘点", "selected_case": "No"}]},
                              {"entry": ledger_config.TASK_ENTRY, "option": list(options)}]}

    def test_k20_instance_file_choices_and_defaults(self):
        parse = ledger_config.parse_instance
        self.assertEqual(parse(self.task(), self.INTERFACE), {"scan": True, "full": False, "report": True})
        self.assertEqual(parse(self.task({"name": "记账盘点", "selected_case": "No"}), self.INTERFACE)["scan"], False)
        self.assertEqual(parse(self.task({"name": "记账盘点", "index": 1}), self.INTERFACE)["scan"], False)   # 旧客户端存序号
        self.assertEqual(parse(self.task({"name": "记账盘点范围", "selected_case": "每次全盘"},
                                         {"name": "记账报表", "selected_case": "No"}), self.INTERFACE),
                         {"scan": True, "full": True, "report": False})
        # 没有这个任务、选项里是已经不存在的 case、什么都读不到：都跟默认
        self.assertEqual(parse({"TaskItems": []}, self.INTERFACE), ledger_config.DEFAULTS)
        self.assertEqual(parse(self.task({"name": "记账盘点", "selected_case": "也许"}), self.INTERFACE)["scan"], True)
        self.assertEqual(parse(None, None), ledger_config.DEFAULTS)

    def test_saved_choices_do_not_need_the_interface(self):
        """穿透复核第 6 条：interface.json 读不到时，存下的「No」照样算数；它只用来查没存过的选项默认是哪个。"""
        parse = ledger_config.parse_instance
        saved = self.task({"name": "记账盘点", "selected_case": "No"}, {"name": "记账盘点范围", "index": 1},
                          {"name": "记账报表", "index": 1, "selected_case": "No"})
        chosen = {"scan": False, "full": True, "report": False}
        self.assertEqual(parse(saved, None), chosen)
        self.assertEqual(parse(saved, lambda: self.fail("都存过了，不该去读 interface")), chosen)
        asked = []
        partly = self.task({"name": "记账盘点", "selected_case": "No"})
        self.assertEqual(parse(partly, lambda: asked.append(1)), {"scan": False, "full": False, "report": True})
        self.assertEqual(asked, [1])                                              # 有没存过的才去读，只读一次
        flipped = {"option": {"记账盘点范围": {"default_case": "每次全盘",
                                          "cases": [{"name": "按规则"}, {"name": "每次全盘"}]}}}
        self.assertEqual(parse(partly, flipped), {"scan": False, "full": True, "report": True})   # 没存过的跟 interface 的默认

    def test_instance_file_without_an_interface_beside_it(self):
        """开发时项目根没有 interface.json（它在 assets/ 下），发布包里它在安装根：哪种放法，存下的「No」都算数。"""
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "config" / "instances").mkdir(parents=True)
            (root / "config" / "instances" / "dev.json").write_text(
                json.dumps(self.task({"name": "记账盘点", "selected_case": "No"}), ensure_ascii=False), encoding="utf-8")
            session = SimpleNamespace(source="mfaa", project_root=root, instance_id="dev")
            self.assertEqual(ledger_config.ledger_options(session), {"scan": False, "full": False, "report": True})
            (root / "interface.json").write_text("{ 半截", encoding="utf-8")       # 在，但读不成
            self.assertEqual(ledger_config.ledger_options(session), {"scan": False, "full": False, "report": True})

    def test_cases_match_the_source_and_every_released_interface(self):
        """存下的 case 名与序号对着 ledger_config.CASES 认：源文件与各平台发布出去的 interface 都得是这个顺序、这个默认，
        三个选项都挂在记账任务上（MFAA 按任务把选择存进实例配置）。"""
        sys.path.insert(0, str(ROOT / "scripts"))
        import release_interface

        source = release_interface.load_source()
        documents = {"源文件": source}
        for platform in release_interface.PLATFORMS:
            documents[platform] = release_interface.build(source, release_interface.target_for(platform, announce=False))
        for label, document in documents.items():
            with self.subTest(interface=label):
                for key, name in ledger_config.OPTIONS.items():
                    option = document["option"][name]
                    self.assertEqual(tuple(case["name"] for case in option["cases"]), ledger_config.CASES[key])
                    self.assertEqual(ledger_config._default_case(document, key), option["default_case"])
                    self.assertEqual(option["default_case"] == ledger_config._ON[key], ledger_config.DEFAULTS[key])
                task, = [task for task in document["task"] if task.get("entry") == ledger_config.TASK_ENTRY]
                self.assertEqual(task["option"], list(ledger_config.OPTIONS.values()))

    def test_k20_other_clients_follow_the_config_task_or_defaults(self):
        ledger_config.remember_injected({})
        session = SimpleNamespace(source="injected")
        self.assertEqual(ledger_config.ledger_options(session), ledger_config.DEFAULTS)     # 没跑过配置任务
        ledger_config.remember_injected({"scan": "No", "full": "", "report": "Yes"})
        self.assertEqual(ledger_config.ledger_options(session), {"scan": False, "full": False, "report": True})
        ledger_config.remember_injected({})

    def test_vscode_skips_the_ledger_until_the_config_task_runs(self):
        """VS Code 插件没跑过配置任务按不盘（其余两项照默认）；跑过就和别的客户端一样。只看插件，别的客户端不受影响。"""
        self.addCleanup(ledger_config.remember_injected, {})
        ledger_config._INJECTED.clear()
        vscode = SimpleNamespace(source="injected", client=ledger_config.VSCODE_CLIENT)
        self.assertEqual(ledger_config.ledger_options(vscode), {"scan": False, "full": False, "report": True})
        self.assertTrue(ledger_config.vscode_unset(vscode))
        for other in (SimpleNamespace(source="injected", client="MXU"), SimpleNamespace(source="injected")):
            self.assertEqual(ledger_config.ledger_options(other), ledger_config.DEFAULTS)
            self.assertFalse(ledger_config.vscode_unset(other))
        ledger_config.remember_injected({})                                     # 跑过配置任务，选项都没下发
        self.assertEqual(ledger_config.ledger_options(vscode), ledger_config.DEFAULTS)
        self.assertFalse(ledger_config.vscode_unset(vscode))
        ledger_config.remember_injected({"scan": "No"})
        self.assertEqual(ledger_config.ledger_options(vscode), {"scan": False, "full": False, "report": True})
        self.assertFalse(ledger_config.vscode_unset(vscode))                    # 是选了关，不是没跑配置任务

    def test_unreadable_instance_file_keeps_last_good_then_defaults(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "config" / "instances").mkdir(parents=True)
            (root / "interface.json").write_text(json.dumps(self.INTERFACE, ensure_ascii=False), encoding="utf-8")
            path = root / "config" / "instances" / "one.json"
            session = SimpleNamespace(source="mfaa", project_root=root, instance_id="one")
            with patch.object(ledger_config.time, "sleep", lambda seconds: None):
                self.assertEqual(ledger_config.ledger_options(session), ledger_config.DEFAULTS)   # 文件还不存在
                path.write_text(json.dumps(self.task({"name": "记账盘点", "selected_case": "No"}), ensure_ascii=False),
                                encoding="utf-8")
                self.assertEqual(ledger_config.ledger_options(session)["scan"], False)
                path.write_text("{ 半截", encoding="utf-8")
                self.assertEqual(ledger_config.ledger_options(session)["scan"], False)            # 沿用上一次读成的
                bad = SimpleNamespace(source="mfaa", project_root=root, instance_id="../one")
                self.assertEqual(ledger_config.ledger_options(bad), ledger_config.DEFAULTS)


class ShopScreen:
    """主页面商店的假画面：截图恒成功；识别按节点名给结果——余额节点给一个数，别的（进店节点）认不认得到由 on_tab 定。"""

    def __init__(self, balance, on_tab=True):
        self.balance, self.on_tab, self.asked = balance, on_tab, []
        image = SimpleNamespace(size=1)
        job = SimpleNamespace(wait=lambda: SimpleNamespace(get=lambda: image))
        self.tasker = SimpleNamespace(controller=SimpleNamespace(post_screencap=lambda: job))

    def get_node_object(self, name):
        return SimpleNamespace(attach={})

    def run_recognition(self, name, image):
        self.asked.append(name)
        if name == "Agt_TokenShop_Balance_Ocr":
            return SimpleNamespace(hit=True, filtered_results=[{"text": f"{self.balance:,}", "box": [1100, 20, 60, 30]}])
        return SimpleNamespace(hit=self.on_tab, filtered_results=[])


class TokenShopBalanceTests(unittest.TestCase):
    """主页面商店进店、离店的代币余额凭证：离店时用进店节点的识别核子页签，不是本店就不记离店余额。"""

    def setUp(self):
        token_shop._ENTERED.clear()
        self.saved = []
        for target, attribute, value in (
                (token_shop, "current_session", lambda: SimpleNamespace(source="injected")),
                (token_shop, "sync_from_context", lambda context, where="", stop=True: True),
                (token_shop, "save_token_balance", lambda event: self.saved.append(event) or True),
                (token_shop.ledger_config, "ledger_options", lambda session: {"scan": True})):
            patcher = patch.object(target, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def balance(context, phase, task_id=101):
        param = {"phase": "enter", "shop": "金线"} if phase == "enter" else {"phase": "leave"}
        node = "TokenShop_GoldThread_InShop" if phase == "enter" else "TokenShop_Balance_Leave"
        args = SimpleNamespace(custom_action_param=json.dumps(param, ensure_ascii=False), node_name=node,
                               task_detail=SimpleNamespace(task_id=task_id, entry="TokenShop_Start"))
        return token_shop.TokenShopBalance().run(context, args)

    def test_leave_on_the_same_tab_records_the_balance(self):
        self.assertTrue(self.balance(ShopScreen(85_141), "enter"))
        screen = ShopScreen(82_141)
        self.assertTrue(self.balance(screen, "leave"))
        self.assertEqual([(event["shop"], event["phase"], event["balance"]) for event in self.saved],
                         [("金线", "enter", 85_141), ("金线", "leave", 82_141)])
        self.assertEqual(screen.asked, ["TokenShop_GoldThread_InShop", "Agt_TokenShop_Balance_Ocr"])

    def test_leave_on_another_tab_leaves_the_balance_empty(self):
        """回顶时切去别家没切回来：画面上的余额是别家的，记成这家的离店余额会算错花掉多少。"""
        self.balance(ShopScreen(85_141), "enter")
        screen = ShopScreen(100, on_tab=False)
        self.assertTrue(self.balance(screen, "leave"))
        self.assertEqual((self.saved[-1]["phase"], self.saved[-1]["balance"]), ("leave", None))
        self.assertEqual(screen.asked, ["TokenShop_GoldThread_InShop"])   # 不在本店就不去读余额

    def test_leave_of_another_task_does_not_borrow_the_shop(self):
        self.balance(ShopScreen(85_141), "enter", task_id=101)
        self.assertTrue(self.balance(ShopScreen(82_141), "leave", task_id=102))
        self.assertEqual([event["phase"] for event in self.saved], ["enter"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
