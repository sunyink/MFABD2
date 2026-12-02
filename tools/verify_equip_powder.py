"""刷粉前后读数与执行记录的回归：开始 / 结束各读什么、存什么，powder_run 两条凭证带什么，记账做账认不认得出这一段。

仓检、顶栏读数、回箱庭都用替身，存档写内存，不连游戏；方案求解的用例在 test_equip_plan.py。
需要 maa 包（3.11 venv）。导入 action 包时把各注册装饰器换成原样放行，本机没有 Agent 客户端也能跑。直接运行：
    python -B tools/verify_equip_powder.py -v
"""

import copy
from datetime import datetime, timedelta, timezone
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
    from action import equip_powder as powder  # noqa: E402
from utils import arbitrage_store as store  # noqa: E402
from utils import inventory_report_output as output  # noqa: E402
from utils import equip_history, inventory_store, task_journal  # noqa: E402
from utils.equip_data import GOLD_BY_LEVEL, POWDER_BY_LEVEL  # noqa: E402
from utils.inventory_ledger import build_ledger  # noqa: E402
from utils.inventory_report import build_report  # noqa: E402

START = datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc)   # 游戏日 12-01 的 12:00 KST
MATERIALS = tuple(powder.MATERIAL_NAMES.values())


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


class Screen:
    """能回箱庭的假画面：记下跑过哪些复位任务。"""

    def __init__(self, stopping=False):
        self.tasker = SimpleNamespace(stopping=stopping)
        self.ran = []

    def clone(self):
        return self

    def clear_hit_count(self, node):
        return True

    def run_task(self, entry, override=None):
        self.ran.append(entry)
        nodes = [SimpleNamespace(name=entry)] + ([SimpleNamespace(name=powder.IN_SANDBOX)] if entry == powder.TO_SANDBOX else [])
        return SimpleNamespace(status=SimpleNamespace(succeeded=True), nodes=nodes)


def argv(task_id=301, entry="EquipPowder_Entry"):
    return SimpleNamespace(task_detail=SimpleNamespace(task_id=task_id, entry=entry), custom_action_param="{}",
                           node_name="EquipPowder_Plan")


def plan_result(items=2000, level=5, bought=0):
    return {"request": {"mode": "conserve", "level": level},
            "plan": {"batches": [{"recipe": "mercenary_sword", "level": level, "count": items}],
                     "powder": items * POWDER_BY_LEVEL[level], "gold": {"upgrade": items * GOLD_BY_LEVEL[level]},
                     "tonic": {"used": items * 3, "purchased": bought}}}


class Summary:
    """操作器的替身：只交出这次做掉的数。"""

    def __init__(self, items=2000, level=5, bought=0, hunts=None):
        self.made = {"batches": 1, "items": items, "gold": items * GOLD_BY_LEVEL[level], "tonic": items * 3,
                     "powder": items * POWDER_BY_LEVEL[level],
                     "materials": {**dict.fromkeys(MATERIALS, 0), "泥炭": items * 3, "铁矿石": items * 3}}
        self.bought, self.hunts = {"bottles": bought, "gold": bought * 45}, hunts or {}

    def summary(self):
        return {"made": copy.deepcopy(self.made), "tonic_bought": dict(self.bought), "hunts": copy.deepcopy(self.hunts)}


class PowderRecordTests(unittest.TestCase):
    def setUp(self):
        MemoryAccountStore.data = {}
        task_journal.reset()
        self.clock = [START]
        self.bag = {"普通皮革": 70_000, "普通布料": 80_000, "泥炭": 34_000, "原木": 45_000, "铁矿石": 64_000, "精炼粉末": 500_000}
        self.money = {"gold": 50_000_000, "tonic": 400_000}
        self.unreadable, self.scans, self.reports, self.ledger = set(), [], [], True
        for target, attribute, value in (
                (store, "PersistentStore", MemoryAccountStore),
                (store, "utc_now", self.now),
                (powder, "run_bag_scan", self.fake_scan),
                (powder, "read_bar_stable", lambda context, **kwargs: self.fake_currency(context)),
                (powder, "read_top_bar", lambda context, label, here=True: (self.fake_currency(context), ["原地"])),
                (powder, "ledger_on", lambda: self.ledger),
                (powder, "refresh_report", self.reports.append),
                (powder, "trail", lambda event, **fields: None)):
            patcher = patch.object(target, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def now(self):
        self.clock[0] += timedelta(seconds=1)
        return self.clock[0].isoformat(timespec="seconds")

    def wait(self, seconds):
        self.clock[0] += timedelta(seconds=seconds)

    def fake_scan(self, context, *, label, targets, scope, note=None, origin=None):
        started = self.now()
        self.wait(15)
        seen = {name: self.bag[name] for name in targets if name not in self.unreadable}
        record = {"scan_id": f"scan{len(self.scans) + 1}", "label": label, "note": note, "started_at": started,
                  "finished_at": self.now(), "scope": list(scope), "target_count": len(targets),
                  "complete": not self.unreadable, "termination": "all_found", "pages": 7,
                  "quantities": {name: count for name, count in seen.items() if count},
                  "absent": [name for name, count in seen.items() if not count],
                  "unknown": dict.fromkeys(sorted(set(targets) & self.unreadable), "detail_unreadable")}
        if origin is not None:
            record["origin"] = origin
        self.scans.append(record)
        inventory_store.save_scan_record(record)
        return {**record, "executed": True, "returned": True}

    def fake_currency(self, context, diamond_detail=None):
        return {"observed_at": self.now(), "gold": self.money["gold"], "diamond": 678, "tonic": self.money["tonic"],
                "diamond_free": None, "diamond_paid": None, "diamond_paid_source": None,
                "icons_found": ["diamond", "gold", "tonic"], "detail_error": None, "detail_closed": None}

    def events(self, kind=None):
        events = MemoryAccountStore.data.get("arbitrage", {}).get("inventory", {}).get("events", [])
        return [event for event in events if kind is None or event.get("kind") == kind]

    def regular_scan(self):
        """记账那条链上的一次全盘（带 origin），刷粉要接在它后面。"""
        origin = {"mark": "end", "type": "shop", "node": "Ledger_End_Shop", "session": "earlier",
                  "task": {"entry": "Arbitrage_Start", "task_id": 201}}
        record = self.fake_scan(None, label="记账·商店结束", targets=list(self.bag), scope=["A", "B", "C"], origin=origin)
        inventory_store.save_currency_reading({**self.fake_currency(None), "label": "记账·商店结束", "scan_id": record["scan_id"]})
        self.wait(3600)

    def spend(self, items=2000, level=5, bought=0, hunted=0):
        """游戏里真发生的变化：做 items 把佣兵剑到 +level，自动分解。"""
        for name in ("泥炭", "铁矿石"):
            self.bag[name] -= items * 3
        self.bag["精炼粉末"] += items * POWDER_BY_LEVEL[level]
        self.money["gold"] += hunted - items * GOLD_BY_LEVEL[level] - bought * 45
        self.money["tonic"] += bought - items * 3
        self.wait(300)

    def test_opening_reading_keeps_the_top_bar_and_the_powder_count(self):
        stock, opening = powder.read_stock(Screen())
        self.assertEqual(stock, {"leather": 70_000, "cloth": 80_000, "peat": 34_000, "wood": 45_000, "iron": 64_000,
                                 "gold": 50_000_000, "tonic": 400_000})
        self.assertEqual(opening, {"scan_id": "scan1", "powder": 500_000})
        scan, = self.events("inventory_scan")
        self.assertEqual((scan["label"], scan["scope"], scan["note"], "origin" in scan), ("刷粉开始", ["B", "C"], "EquipPowder", False))
        self.assertEqual(sorted(scan["quantities"]), sorted([*MATERIALS, "精炼粉末"]))
        bar, = self.events("currency_reading")
        self.assertEqual((bar["label"], bar["scan_id"], bar["gold"], bar["tonic"]), ("刷粉开始", "scan1", 50_000_000, 400_000))
        self.assertEqual(self.events("powder_run"), [])   # 读库存不算执行：只出方案与演练不留执行记录

    def test_unread_material_stops_but_unread_powder_does_not(self):
        self.unreadable = {"精炼粉末"}
        stock, opening = powder.read_stock(Screen())
        self.assertEqual((stock["wood"], opening["powder"]), (45_000, None))
        self.unreadable = {"原木"}
        with self.assertRaises(powder.StopRun):
            powder.read_stock(Screen())
        self.bag["原木"], self.unreadable = 0, set()   # 判 0 是读到了：按 0 算
        self.assertEqual(powder.read_stock(Screen())[0]["wood"], 0)

    def test_finished_run_leaves_two_vouchers_and_one_powder_segment(self):
        self.regular_scan()
        screen = Screen()
        stock, opening = powder.read_stock(screen)
        run = powder.PowderRun(argv(), stock, opening, plan_result(bought=1000))
        begin, = self.events("powder_run")
        self.assertEqual((begin["phase"], begin["ledger"], begin["scan_id"], begin["task"], begin["session"]),
                         ("begin", True, "scan2", {"entry": "EquipPowder_Entry", "task_id": 301}, task_journal.SESSION))
        self.assertEqual((begin["setting"], begin["plan"]["items"], begin["plan"]["tonic_to_buy"]),
                         ({"mode": "conserve", "level": 5}, 2000, 1000))
        self.spend(bought=1000, hunted=88_000)
        hunts = {"gold": {"runs": 2, "rice": 12, "got": 88_000}}
        run.finish(screen, Summary(bought=1000, hunts=hunts), "done")
        self.assertEqual(screen.ran, [powder.TO_SANDBOX] * 2)                   # 开工读顶栏前、做完再读前各回一次箱庭
        end = self.events("powder_run")[-1]
        self.assertEqual((end["phase"], end["run"], end["outcome"], end["scan_id"]), ("end", begin["run"], "done", "scan3"))
        self.assertEqual((end["made"]["items"], end["made"]["materials"]["泥炭"], end["tonic_bought"], end["hunts"]),
                         (2000, 6000, {"bottles": 1000, "gold": 45_000}, hunts))
        self.assertEqual([(scan["label"], "origin" in scan) for scan in self.events("inventory_scan")[1:]],
                         [("刷粉开始", False), ("刷粉结束", False)])
        self.assertEqual([bar["scan_id"] for bar in self.events("currency_reading")], ["scan1", "scan2", "scan3"])
        self.assertEqual(self.reports, ["刷粉结束"])
        # 存下来的凭证原样拿去做账：最后一段是刷粉，两头读数之差与这次记下的操作逐样对得上
        ledger = build_ledger(self.events(), catalog=output.load_catalog(ROOT / "agent"))
        self.assertEqual([row["kind"] for row in ledger["intervals"]], ["outside", "powder"])
        self.assertEqual([(row["open"], row["close"], row["outcome"]) for row in ledger["powder_runs"]], [("S2", "S3", "done")])
        model = build_report(ledger, game_day="2026-12-01", as_of=self.now())
        section, = model["powder"]["runs"]
        self.assertEqual(section["mismatch"], [])
        self.assertEqual({row["name"]: row["diff"] for row in section["rows"]}, dict.fromkeys(
            ("精炼粉末", "金币", "天赋神药", *MATERIALS), 0))
        spent = 2000 * GOLD_BY_LEVEL[5] + 45_000 - 88_000
        self.assertEqual(model["statement"]["totals"]["investing"], -spent)
        self.assertTrue(all(check["ok"] for check in model["checks"]), model["checks"])

    def test_stopped_run_keeps_the_page_and_records_what_was_done(self):
        self.regular_scan()
        screen = Screen()
        stock, opening = powder.read_stock(screen)
        run = powder.PowderRun(argv(), stock, opening, plan_result())
        self.spend(items=500)
        run.finish(screen, Summary(items=500), "stopped", "本批已执行，但核对不上：金币扣了 1")
        self.assertEqual((screen.ran, len(self.scans)), ([powder.TO_SANDBOX], 2))   # 中途停下：只有开工那次，不补读
        end = self.events("powder_run")[-1]
        self.assertEqual((end["outcome"], end["scan_id"], end["made"]["items"]), ("stopped", None, 500))
        self.assertIn("核对不上", end["reason"])
        self.assertEqual(self.reports, ["刷粉停下"])
        ledger = build_ledger(self.events(), catalog=output.load_catalog(ROOT / "agent"))
        self.assertEqual((ledger["tail"]["types"], ledger["powder_runs"][0]["close"]), (["powder"], None))

    def test_execution_record_marks_the_task_as_touching_stock(self):
        task_journal.record("EquipPowder_Entry", 301, "start")
        task_journal.note(301, quiet=True)                                      # 开工时任务自己先说没动库存
        stock, opening = powder.read_stock(Screen())
        powder.PowderRun(argv(), stock, opening, plan_result())
        row, = task_journal.rows()
        self.assertIs(row["quiet"], False)                                     # 留了开始那条：从这里起记账当它干过活

    def test_ledger_switch_is_recorded_and_closing_never_fails_the_run(self):
        self.ledger = False
        screen = Screen(stopping=True)                                          # 做完那一刻任务被停：不再换页面去读
        stock, opening = powder.read_stock(screen)
        run = powder.PowderRun(argv(), stock, opening, plan_result())
        run.finish(screen, Summary(), "done")
        begin, end = self.events("powder_run")
        self.assertEqual((begin["ledger"], end["outcome"], end["scan_id"], screen.ran),
                         (False, "done", None, [powder.TO_SANDBOX]))                # 做完那一刻被停：只有开工那次
        # 记账关着的那次读数与记录照样在存档里，只是做账不认它
        self.assertEqual(build_ledger(self.events())["scans"], [])

    def test_operator_totals_cover_materials_tonic_and_hunts(self):
        operator = powder.PowderOperator(Screen(), {}, dry_run=False, gold_reserve=0)
        for name in ("ensure_tonic", "ensure_supply", "open_recipe", "open_popup", "ensure_auto", "set_level", "set_count"):
            setattr(operator, name, lambda *args, **kwargs: None)
        operator.set_count = lambda count: count
        operator.check_quote = lambda level, count: count * GOLD_BY_LEVEL[level]

        def execute(recipe, level, count, quote):     # 真的 execute 在结果框出来时记账，这里只留记账那一步
            cost = powder.batch_cost(recipe, level, count, quote)
            operator.book(recipe, count, cost)
            return {key: cost[key] for key in ("gold", "tonic", "powder")}

        operator.execute = execute
        operator.run([{"recipe": "mercenary_sword", "level": 5, "count": 2000},
                      {"recipe": "mercenary_ring", "level": 4, "count": 10}])
        operator.hunted["wood"] = {"runs": 3, "rice": 18, "got": 1470}
        operator.tonic = {"bought": 500, "spent": 22_500}
        summary = operator.summary()
        self.assertEqual(summary["made"], {
            "batches": 2, "items": 2010, "gold": 2000 * GOLD_BY_LEVEL[5] + 10 * GOLD_BY_LEVEL[4],
            "tonic": 2000 * 3 + 10 * 5, "powder": 2000 * POWDER_BY_LEVEL[5] + 10 * POWDER_BY_LEVEL[4],
            "materials": {"普通皮革": 0, "普通布料": 0, "泥炭": 6000 + 40, "原木": 40, "铁矿石": 6000}})
        self.assertEqual((summary["tonic_bought"], summary["hunts"]),
                         ({"bottles": 500, "gold": 22_500}, {"wood": {"runs": 3, "rice": 18, "got": 1470}}))
        rehearsal = powder.PowderOperator(Screen(), {}, dry_run=True, gold_reserve=0)
        rehearsal.tonic = {"bought": 500, "spent": 22_500}                      # 演练里「买到」的只是调了数
        self.assertEqual(rehearsal.summary()["tonic_bought"], {"bottles": 0, "gold": 0})


class OperatorTests(unittest.TestCase):
    """操作器的几处收尾（12-01 评审）：哪一批算做掉、结果框后读右上、开工前看 C4 笑脸、演练按上限核、打金币按实读、
    只出方案不算动过库存、求解器与买药同一个单价。画面全用替身。"""

    QUOTE = 2000 * GOLD_BY_LEVEL[5]
    RESULT = {"EquipPowder_Confirm": {"EquipPowder_Confirm", "EquipPowder_Result"}}
    BEFORE, AFTER = (10_000_000, 100_000), (10_000_000 - 2000 * GOLD_BY_LEVEL[5], 100_000 - 6000)
    SWORD = {"recipe": "mercenary_sword", "level": 5, "count": 2000}

    def setUp(self):
        task_journal.reset()
        patcher = patch.object(powder, "trail", lambda event, **fields: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def operator(self, bars=(), hits=None, dry_run=False):
        """bars：读右上依次读到的（金币, 神药），给异常就抛；hits：某个入口跑完命中哪些节点（默认只有它自己）。"""
        op = powder.PowderOperator(Screen(), {}, dry_run=dry_run, gold_reserve=0)
        queue, op.ran = list(bars), []

        def number(node, parse=None, subs=False):
            assert node == "Agt_EquipPowder_Bar_Ocr", node
            value = queue.pop(0)
            if isinstance(value, Exception):
                raise value
            return value

        def task(entry):
            op.ran.append(entry)
            return (hits or {}).get(entry, {entry})

        op.number, op.task, op.capture, op.cancel = number, task, lambda: None, lambda: None
        op.texts = lambda node, image: ["尝试强化2000个中的2000个", "已达到目标强化值的2000个"]
        return op

    def execute(self, op):
        return op.execute("mercenary_sword", 5, 2000, self.QUOTE)

    def test_batch_is_booked_as_soon_as_the_result_box_shows(self):
        op = self.operator([self.BEFORE, (self.AFTER[0] - 1, self.AFTER[1])], self.RESULT)
        with self.assertRaisesRegex(powder.StopRun, "本批已执行，但核对不上"):
            self.execute(op)
        self.assertEqual(op.ran, ["EquipPowder_Bar_Wait", "EquipPowder_Confirm", "EquipPowder_Bar_Wait",
                                  "EquipPowder_Result_Close"])                      # 两次读右上之前都先等
        made = op.summary()["made"]
        self.assertEqual((made["batches"], made["items"], made["gold"], made["tonic"], made["powder"]),
                         (1, 2000, self.QUOTE, 6000, 2000 * POWDER_BY_LEVEL[5]))
        self.assertEqual((made["materials"]["泥炭"], made["materials"]["铁矿石"], "unsure" in made), (6000, 6000, False))

    def test_no_result_box_leaves_the_batch_unsure(self):
        op = self.operator([self.BEFORE])                                       # 点了「强化」，3 分钟没等到结果框
        with self.assertRaisesRegex(powder.StopRun, "结果不明"):
            self.execute(op)
        made = op.summary()["made"]
        self.assertEqual(made["batches"], 0)
        self.assertEqual(made["unsure"], {"recipe": "mercenary_sword", "level": 5, "count": 2000, "gold": self.QUOTE,
                                          "tonic": 6000, "powder": 2000 * POWDER_BY_LEVEL[5],
                                          "materials": {"泥炭": 6000, "铁矿石": 6000}})

    def test_every_top_right_read_waits_first_and_gets_one_more_round(self):
        covered = powder.StopRun("右上没读全（可能被挡住）")
        op = self.operator([self.BEFORE, covered, self.AFTER], self.RESULT)
        self.assertEqual(self.execute(op), {"gold": self.QUOTE, "tonic": 6000, "powder": 2000 * POWDER_BY_LEVEL[5]})
        self.assertEqual(op.ran, ["EquipPowder_Bar_Wait", "EquipPowder_Confirm", "EquipPowder_Bar_Wait",
                                  "EquipPowder_Bar_Wait", "EquipPowder_Result_Close"])
        never = self.operator([self.BEFORE, covered, covered], self.RESULT)
        with self.assertRaisesRegex(powder.StopRun, "右上没读全"):
            self.execute(never)
        self.assertEqual((never.ran.count("EquipPowder_Bar_Wait"), never.summary()["made"]["batches"]), (3, 1))

    def test_discount_is_checked_before_anything_is_used(self):
        for dry_run, green, raised in ((False, False, powder.DiscountOff), (True, False, None), (False, True, None)):
            with self.subTest(dry_run=dry_run, green=green):
                op, asked = self.operator(dry_run=dry_run), []
                op.buyer = SimpleNamespace(weekly=lambda check_only=False: asked.append(check_only) or green)
                if raised:
                    with self.assertRaises(raised):
                        op.check_discount()
                else:
                    op.check_discount()
                self.assertEqual(asked, [dry_run])                              # 演练只看脸、不接任务
                self.assertIs(op.discount_seen, raised is None)

        def stop(*args):
            raise powder.StopRun("到这里就够了")

        # 任务主体在留开始记录之前已经看过脸（seen）的，第一批之前不再看第二次
        for to_buy, seen, expected in ((100, False, ["C4", "batch"]), (0, False, ["batch"]), (100, True, ["batch"])):
            with self.subTest(to_buy=to_buy, seen=seen):
                op, order = self.operator(), []
                op.tonic, op.discount_seen = {"to_buy": to_buy}, seen
                op.check_discount = lambda: order.append("C4")
                op.ensure_tonic = lambda recipe, count: order.append("batch")
                op.ensure_supply = stop
                with self.assertRaises(powder.StopRun):
                    op.run([self.SWORD])
                self.assertEqual(order, expected)                               # 要买药才去 C4，且在第一批之前

    def test_face_check_alone_leaves_no_run_record(self):
        """执行、要买药、拿不到绿脸：只看了脸就停的不留记录、任务行仍是 quiet；当场做完过一个每周探索（奖励已入库）的
        才留一次 0 批的记录（用户 12-02）。"""
        stock = {"leather": 0, "cloth": 0, "peat": 300, "wood": 0, "iron": 300, "gold": 10_000_000, "tonic": 0}
        configs = {powder.USER_CONFIG: {"run": "execute", "mode": "conserve", "level": 5, "gold_reserve": 0,
                                        "wood_reserve": 0, "tonic_reserve": 0, "buy_tonic": True},
                   powder.OPERATOR_CONFIG: {"recipes": {"mercenary_sword": {}}}}
        for rewarded, phases, quiet in ((False, [], True), (True, ["begin", "end"], False)):
            with self.subTest(rewarded=rewarded):
                task_journal.reset()
                task_journal.record("EquipPowder_Entry", 301, "start")
                saved = []

                def weekly(buyer, check_only=False):
                    buyer.rewarded = rewarded
                    return False                                                # 白脸，做没做任务都没变绿

                with patch.object(powder, "_attach", lambda context, node: dict(configs[node])),                         patch.object(powder, "read_stock", lambda context: (dict(stock), {"scan_id": "scan1", "powder": 0})),                         patch.object(powder, "report_advice", lambda stock, request: None),                         patch.object(powder, "save_powder_run", lambda record: saved.append(record) or True),                         patch.object(powder, "refresh_report", lambda label: None),                         patch.object(powder, "ledger_on", lambda: True),                         patch.object(powder.TonicBuyer, "weekly", weekly):
                    self.assertFalse(powder.EquipPowderPlan().run(Screen(), argv()))
                self.assertEqual([record["phase"] for record in saved], phases)
                row, = task_journal.rows()
                self.assertIs(row["quiet"], quiet)
                if saved:
                    self.assertEqual((saved[-1]["outcome"], saved[-1]["made"]["batches"]), ("stopped", 0))

    def test_back_to_sandbox_resets_both_waits_and_every_chain_resets_the_banner_wait(self):
        screen, cleared = Screen(), []
        screen.clear_hit_count = lambda node: cleared.append(node) or True
        hits = powder.to_sandbox(screen)
        self.assertEqual(cleared, ["EquipPowder_Achievement_Wait", "EquipPowder_TopBar_Wait"])
        self.assertTrue(powder.in_sandbox(hits))                                # 等满了顶栏仍读不了，但人在箱庭
        self.assertTrue(powder.in_sandbox({powder.TO_SANDBOX, "EquipPowder_TopBar_Ready"}))
        self.assertFalse(powder.in_sandbox({powder.TO_SANDBOX}))
        del cleared[:]
        op = powder.PowderOperator(screen, {}, dry_run=False, gold_reserve=0)
        op.task("EquipPowder_Hunt_Wood")                                        # 选 9 号狩猎场这条链原先漏清
        self.assertEqual(cleared, ["EquipPowder_Achievement_Wait"])

    def test_hunt_income_stays_unknown_until_it_is_read(self):
        op = powder.PowderOperator(Screen(), {}, dry_run=False, gold_reserve=0)
        op.supply = {"farm": {"gold": 44_000, "wood": 490, "rice_per_run": 6}}
        hunter, rice = op.hunter, iter([{"stored": 1000, "free": 0}])

        def read_rice():
            try:
                return next(rice)
            except StopIteration:
                raise powder.StopRun("米饭说明没打开")                             # 打完核米饭这一步停下

        hunter.select, hunter.read_rice, hunter.open_popup = lambda target: None, read_rice, lambda: None
        hunter.set_runs, hunter.gold_now = lambda runs: runs, lambda when: 1_000_000
        op.number = lambda node, parse=None, subs=False: 36
        op.task = lambda entry: {entry, "EquipPowder_Hunt_Reward"} if entry == "EquipPowder_Hunt_Go" else {entry}
        with self.assertRaisesRegex(powder.StopRun, "米饭说明没打开"):
            hunter.farm("gold", 6)
        self.assertEqual(op.hunted["gold"], {"runs": 6, "rice": 36, "got": None})   # 不拿「次数 × 固定产出」当实数

    def test_rehearsal_checks_at_the_game_cap_instead_of_stopping(self):
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                op = self.operator(dry_run=dry_run)
                op.click = lambda node, x=None: None
                op.read_count = lambda maximum=2000: 1500                       # 游戏里这批最多 1500
                if dry_run:
                    self.assertEqual(op.set_count(2000), 1500)
                else:
                    with self.assertRaisesRegex(powder.StopRun, "最多只能到 1500"):
                        op.set_count(2000)

    def test_gold_hunt_counts_what_the_top_bar_shows(self):
        # 读不到顶栏时返回估算（只给后面判缺用），存档里到账留空、估算另记（PR #621 机审：估算不能记成实收）
        cases = (((1_000_000, 1_080_000), 80_000, True, {"got": 80_000}),
                 ((1_000_000, 1_088_000), 88_000, False, {"got": 88_000}),
                 ((None, 1_080_000), 88_000, True, {"got": None, "estimate": 88_000}))
        for readings, got, warned, row in cases:
            with self.subTest(readings=readings):
                op = powder.PowderOperator(Screen(), {}, dry_run=False, gold_reserve=0)
                op.supply = {"farm": {"gold": 44_000, "wood": 490, "rice_per_run": 6}}
                hunter, ran, rice = op.hunter, [], iter([1000, 988])
                hunter.select = lambda target: None
                hunter.read_rice = lambda: {"stored": next(rice), "free": 0}
                hunter.open_popup = lambda: None
                hunter.set_runs = lambda runs: runs
                op.number = lambda node, parse=None, subs=False: 12

                def task(entry):
                    ran.append(entry)
                    extra = {powder.TO_SANDBOX: {powder.IN_SANDBOX},
                             "EquipPowder_Hunt_Go": {"EquipPowder_Hunt_Reward"}}.get(entry, set())
                    return {entry} | extra

                op.task = task
                bars = iter([None if gold is None else {"gold": gold, "tonic": 5} for gold in readings])
                warnings = []
                with patch.object(powder, "read_bar_stable", lambda context, **kwargs: next(bars)), \
                        patch.object(powder.mfaalog, "warning", warnings.append):
                    self.assertEqual(hunter.farm("gold", 2), got)
                self.assertEqual(op.hunted["gold"], {"runs": 2, "rice": 12, **row})
                self.assertEqual(op.context.ran.count(powder.TO_SANDBOX), 2)     # 打之前、打完各回一次箱庭读
                self.assertEqual(any("狩猎核对" in text for text in warnings), warned)

    def test_plan_only_does_not_count_as_touching_stock(self):
        task_journal.record("EquipPowder_Entry", 301, "start")
        configs = {powder.USER_CONFIG: {"run": "plan"}, powder.OPERATOR_CONFIG: {}}
        with patch.object(powder, "_attach", lambda context, node: dict(configs[node])), \
                patch.object(powder, "read_stock", side_effect=powder.StopRun("盘点没执行")):
            self.assertFalse(powder.EquipPowderPlan().run(Screen(), argv()))
        row, = task_journal.rows()
        self.assertIs(row["quiet"], True)

    def test_solver_gets_the_price_the_shop_will_charge(self):
        stock = {"leather": 0, "cloth": 0, "peat": 300, "wood": 0, "iron": 300, "gold": 10_000_000, "tonic": 0}
        config = {"mode": "conserve", "level": 5, "gold_reserve": 0, "wood_reserve": 0, "tonic_reserve": 0}
        self.assertNotIn("tonic_price", powder.plan_request(stock, config, ["mercenary_sword"]))
        price = powder.shop_config({"price": 50})["price"]
        request = powder.plan_request(stock, config, ["mercenary_sword"], buy_tonic=True, tonic_price=price)
        self.assertEqual(request["tonic_price"], 50)
        self.assertEqual(powder.build_powder_plan(request)["plan"]["tonic"]["price"], 50)


class AdviceTests(unittest.TestCase):
    """推荐档位接进任务：有一周以上的库存历史就在日志里给建议与依据，不够就写原因；都不拦方案。"""

    STOCK = {"leather": 70_000, "cloth": 80_000, "peat": 34_000, "wood": 45_000, "iron": 64_000,
             "gold": 50_000_000, "tonic": 400_000}
    NOW = START.timestamp()

    def setUp(self):
        self.lines, self.balances, self.vouchers = [], {}, []
        for target, attribute, value in (
                (powder, "PersistentStore", SimpleNamespace(CONFIG_DIR="store", _current_account_id="7")),
                (powder, "get_events", lambda: []),
                (powder.inventory_report_output, "load_vouchers", lambda folder, account, since=None, hot=None: self.vouchers),
                (powder.inventory_report_output, "final_balances", lambda folder, account, since=None: self.balances),
                (powder.mfaalog, "info", self.lines.append),
                (powder.mfaalog, "warning", self.lines.append),
                (powder, "trail", lambda event, **fields: None)):
            patcher = patch.object(target, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def request(self, mode="conserve", level=5):
        config = {"mode": mode, "level": level, "gold_reserve": 5_000_000, "wood_reserve": 10_000, "tonic_reserve": 100_000}
        return powder.plan_request(dict(self.STOCK), config, list(powder.KNOWN_RECIPES))

    def closing(self, days_ago, **quantities):
        """days_ago 天前的一张定稿日表：金币与五种材料的期末余额。"""
        at = datetime.fromtimestamp(self.NOW - days_ago * 86400, timezone.utc)
        self.balances[at.date().isoformat()] = {
            name: {"quantity": quantities[key], "at": at.isoformat(timespec="seconds")}
            for key, name in powder.INCOME_NAMES.items()}

    def test_advice_and_its_grounds_go_to_the_log(self):
        self.closing(28, gold=10_000_000, leather=62_000, cloth=72_000, peat=26_000, wood=37_000, iron=56_000)
        powder.report_advice(dict(self.STOCK), self.request(), now=self.NOW)
        advice, grounds = self.lines
        self.assertIn("推荐档位：尽量多粉 +", advice)                         # 每周净进 1000 万金币，材料每周才 2000
        self.assertIn("你选的是温存金币 +5，不会替你改", advice)
        for text in ("依据 11-03 起 4.0 周的库存历史（日常记账的期末数）", "每周净进金币 10,000,000", "普通皮革 2,000",
                     "铁矿石 2,000", "倍", "存货做完：+6 ", "+9 "):
            self.assertIn(text, grounds)

    def test_advice_says_it_counts_on_buying_tonic_when_buying_is_off(self):
        # PR #621 机审：关了买神药、神药又不够时，方案停在神药上，推荐却写「现在就够」——推荐是按缺的神药买来算的，写明
        self.closing(28, gold=10_000_000, leather=62_000, cloth=72_000, peat=26_000, wood=37_000, iron=56_000)
        note = "（缺的神药都按买来算，这次关着买神药）"
        for buy in (False, True):
            with self.subTest(buy=buy):
                self.lines.clear()
                powder.report_advice(dict(self.STOCK), {**self.request(), "buy_tonic": buy}, now=self.NOW)
                self.assertEqual(self.lines[1].endswith(note), not buy)

    def test_shrinking_gold_is_said_out_loud(self):
        self.closing(14, gold=60_000_000, leather=62_000, cloth=72_000, peat=26_000, wood=37_000, iron=56_000)
        powder.report_advice(dict(self.STOCK), self.request("conserve", 4), now=self.NOW)
        self.assertIn("推荐档位：温存金币 +4，与你选的一致；这段时间金币净减少", self.lines[0])
        self.assertIn("每周净进金币 -5,000,000", self.lines[1])

    def test_short_history_gives_the_reason_instead(self):
        self.closing(3, gold=49_000_000, leather=62_000, cloth=72_000, peat=26_000, wood=37_000, iron=56_000)
        powder.report_advice(dict(self.STOCK), self.request(), now=self.NOW)
        line, = self.lines
        self.assertIn("这次不给推荐档位", line)
        self.assertIn("还没有相隔 7 天以上的读数（最早的在 3 天前）", line)

    def test_failure_never_blocks_the_plan(self):
        with patch.object(powder.inventory_report_output, "load_vouchers", side_effect=OSError("读不到")):
            powder.report_advice(dict(self.STOCK), self.request(), now=self.NOW)
        line, = self.lines
        self.assertIn("推荐档位没算成（不影响方案）", line)


class ReserveCapTests(unittest.TestCase):
    """保留量高于库存：按开工时的库存全部保留；这一批不用的东西不查（12-01 PC 实跑停在「原木差 30」）。"""

    STOCK = {"leather": 1_749_812, "cloth": 2_208_331, "peat": 2_128_261, "wood": 400_970, "iron": 1_150_554,
             "gold": 236_337_767, "tonic": 1_634_702, "rice": 17_225}
    CONFIG = {"mode": "deep", "level": 8, "gold_reserve": 236_000_000, "wood_reserve": 401_000,
              "tonic_reserve": 167_000, "rice_reserve": 17_200}
    FARM = {"gold": 44_000, "wood": 490, "rice_per_run": 6}

    def test_reserve_above_stock_keeps_what_is_there(self):
        request = powder.plan_request(dict(self.STOCK), self.CONFIG, list(powder.KNOWN_RECIPES), farm=dict(self.FARM))
        self.assertEqual(request["reserve"], {"gold": 236_000_000, "wood": 400_970, "tonic": 167_000, "rice": 17_200})
        lines = []
        with patch.object(powder.mfaalog, "info", lines.append):
            powder.report_capped(self.CONFIG, request)
        line, = lines
        self.assertIn("原木保留量 401,000 高于现有 400,970", line)

    def test_missing_reserve_setting_is_an_error_not_zero(self):
        config = {k: v for k, v in self.CONFIG.items() if k != "gold_reserve"}
        with self.assertRaises(TypeError):
            powder.plan_request(dict(self.STOCK), config, list(powder.KNOWN_RECIPES))

    def operator(self, wood_reserve):
        operator = powder.PowderOperator(Screen(), {}, dry_run=False, gold_reserve=236_000_000)
        farmed = []
        operator.hunter = SimpleNamespace(farm=lambda target, runs: farmed.append((target, runs)) or runs * 44_000)
        operator.supply = {"gold": self.STOCK["gold"], "wood": self.STOCK["wood"],
                           "reserve": {"gold": 236_000_000, "wood": wood_reserve},
                           "farm": dict(self.FARM), "runs": {"gold": 4, "wood": 0}}
        return operator, farmed

    def test_sword_batch_farms_gold_and_ignores_wood_below_reserve(self):
        for wood_reserve in (400_970, 401_000):     # 截过的、没截的（开工后实读低于保留量）都不该停
            operator, farmed = self.operator(wood_reserve)
            operator.ensure_supply("mercenary_sword", 8, 1278)
            self.assertEqual(farmed, [("gold", 4)])
            self.assertEqual(operator.supply["gold"], self.STOCK["gold"] + 176_000)

    def test_wood_still_counts_when_the_batch_uses_it(self):
        operator, farmed = self.operator(400_970)
        with self.assertRaisesRegex(powder.StopRun, "原木差 30"):
            operator.cover({"wood": 30})


class ReviewFixTests(unittest.TestCase):
    """PR #621 机审落实（12-02 S42）：识别抖动不取最后一张、取消弹窗不受点按上限、买药丢账与核不上的单、
    补写开始记录、测试入口不做补给、保留量设 0 一样也不留。画面全用替身。"""

    def setUp(self):
        task_journal.reset()
        patcher = patch.object(powder, "trail", lambda event, **fields: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def operator(self, **config):
        return powder.PowderOperator(Screen(), {"read_interval_ms": 0, **config}, dry_run=False, gold_reserve=0)

    def test_hit_needs_two_agreeing_frames(self):
        for frames, expected in (((True, True), True), ((True, False, False), False), ((True, False, True), None)):
            with self.subTest(frames=frames):
                op, queue = self.operator(), iter(frames)
                op.capture = lambda: None
                op.recognize = lambda node, image: SimpleNamespace(hit=next(queue))
                if expected is None:            # 真 / 假 / 真：原先取最后一张当「真」
                    with self.assertRaisesRegex(powder.StopRun, "来回变"):
                        op.hit("Agt_EquipPowder_Hunt_Double")
                else:
                    self.assertIs(op.hit("Agt_EquipPowder_Hunt_Double"), expected)

    def test_cancel_still_clicks_after_the_batch_used_up_its_clicks(self):
        op, clicked = self.operator(max_adjustments=2), []
        op.context.run_action = lambda node, pipeline_override=None: clicked.append(node) or SimpleNamespace(success=True)
        op.adjustments, op.popup_open = 2, True
        with self.assertRaisesRegex(powder.StopRun, "点按次数超过上限"):
            op.click("Agt_EquipPowder_Count_Plus")
        closed = iter([False])
        op.hit = lambda node: next(closed)
        op.cancel()
        self.assertEqual((clicked, op.popup_open), (["Agt_EquipPowder_Cancel"], False))
        op.popup_open, op.hit = True, lambda node: True                         # 没关掉：标记留着，下次还会去关
        with self.assertRaisesRegex(powder.StopRun, "没关掉"):
            op.cancel()
        self.assertTrue(op.popup_open)

    def test_failed_cancel_does_not_hide_why_the_batch_stopped(self):
        op = self.operator()
        op.ensure_tonic = op.ensure_supply = op.open_recipe = op.open_popup = lambda *args: None
        op.ensure_auto = lambda: None

        def set_level(level):
            raise powder.StopRun("目标强化值读数越界: 99")

        def cancel():
            raise powder.StopRun("强化设置弹窗没关掉")

        op.set_level, op.cancel = set_level, cancel
        with patch.object(powder.mfaalog, "warning", lambda text: None):
            with self.assertRaisesRegex(powder.StopRun, "读数越界"):
                op.run([{"recipe": "mercenary_sword", "level": 5, "count": 10}])

    def buyer(self, orders):
        """orders：依次下单的结果，给异常就抛。"""
        buyer, queue = powder.TonicBuyer(Screen()), list(orders)
        buyer.weekly = lambda check_only=False: True
        buyer.enter_shop = lambda at_merchant=False: setattr(buyer, "in_shop", True)

        def order(request):
            value = queue.pop(0)
            if isinstance(value, Exception):
                raise value
            return {"status": "confirmed", "actual_quantity": request["target"], "actual_spent": request["target"] * 45,
                    "owned_after": 1000 + request["target"]} if value == "ok" else {"status": value}

        buyer.order = order
        return buyer

    def test_bought_tonic_is_kept_when_the_recheck_cannot_take_a_screenshot(self):
        tonic_module = sys.modules[powder.TonicBuyer.__module__]
        buyer = self.buyer(["ok"])

        def broken(context, **kwargs):
            raise RuntimeError("截图失败")

        with patch.object(tonic_module, "read_bar_stable", broken), \
                patch.object(tonic_module.mfaalog, "warning", lambda text: None):
            got = buyer.buy(100, dry_run=False, gold_budget=10 ** 6, owned=1000)
        self.assertEqual((got["bought"], got["spent"], got["bar"]), (100, 4500, None))

    def tonic_operator(self, buyer):
        op = self.operator()
        op.plan_tonic({"tonic": 1000, "gold": 10 ** 7}, 200)
        op.buyer = buyer
        op.buyer.config["order_max"] = 100
        return op

    def test_unsure_order_is_kept_and_its_gold_is_not_counted_as_known(self):
        op = self.tonic_operator(self.buyer(["ok", "unknown"]))
        with patch.object(powder.mfaalog, "info", lambda text: None):
            with self.assertRaisesRegex(powder.StopRun, "说不准"):
                op.buy_tonic("测试")
        bought = op.summary()["tonic_bought"]
        self.assertEqual(bought, {"bottles": 100, "gold": 4500, "unsure": {"bottles": 100, "gold": 4500}})
        run = {"open": {}, "close": None, "outcome": "stopped", "hunts": {}, "tonic_bought": bought,
               "made": {"gold": 0, "materials": {"泥炭": 30}}}
        self.assertIsNone(equip_history.spent(run, "gold", "金币"))            # 原先当成确定只花了 4,500
        self.assertEqual(equip_history.spent(run, "peat", "泥炭"), 30)          # 材料不受影响

    def test_orders_done_before_any_other_error_are_still_booked(self):
        op = self.tonic_operator(self.buyer(["ok", RuntimeError("识别未执行")]))
        with patch.object(powder.mfaalog, "info", lambda text: None):
            with self.assertRaisesRegex(RuntimeError, "识别未执行"):
                op.buy_tonic("测试")
        self.assertEqual(op.summary()["tonic_bought"], {"bottles": 100, "gold": 4500})

    def test_begin_record_is_written_again_at_the_end_when_it_failed(self):
        saved, results = [], iter([False, True, True])

        def save(record):
            ok = next(results)
            if ok:
                saved.append(record)
            return ok

        stock = {key: 1000 for key in ("gold", "tonic", *powder.MATERIAL_NAMES)}
        with patch.object(powder, "save_powder_run", save), patch.object(powder, "ledger_on", lambda: True), \
                patch.object(powder, "refresh_report", lambda label: None), \
                patch.object(powder.mfaalog, "warning", lambda text: None):
            run = powder.PowderRun(argv(), stock, {"scan_id": "scan1", "powder": 0}, plan_result())
            begun_at = run.begin["at"]
            run.finish(Screen(), Summary(), "stopped", "测试")
        self.assertEqual([(record["phase"], record["run"]) for record in saved], [("begin", run.run_id), ("end", run.run_id)])
        self.assertEqual(saved[0]["at"], begun_at)                               # 补写的开始那条沿用当初的时刻

    def test_test_entry_refuses_a_plan_that_needs_hunting_or_buying(self):
        stock = {"gold": 10 ** 7, "tonic": 0, "leather": 0, "cloth": 0, "peat": 30, "wood": 0, "iron": 30}
        request = {"schema_version": 3, "mode": "conserve", "level": 5, "stock": stock, "recipes": ["mercenary_sword"],
                   "reserve": dict.fromkeys(stock, 0)}
        with self.assertRaisesRegex(ValueError, "不做补给"):
            powder.parse_request({"request": request}, ["mercenary_sword"])
        enough = {**request, "stock": {**stock, "tonic": 100}}
        batches, dry_run = powder.parse_request({"request": enough}, ["mercenary_sword"])
        self.assertEqual((batches, dry_run), ([{"recipe": "mercenary_sword", "level": 5, "count": 10}], True))

    def test_zero_reserve_keeps_nothing(self):
        stock = {"gold": 10 ** 6, "tonic": 100, "leather": 0, "cloth": 0, "peat": 30, "wood": 0, "iron": 30, "rice": 50}
        config = {"mode": "conserve", "level": 5, "gold_reserve": "0", "wood_reserve": "0", "tonic_reserve": "0",
                  "rice_reserve": "0"}                                          # 界面输入框给的是字符串
        request = powder.plan_request(dict(stock), config, ["mercenary_sword"], farm={"gold": 44_000, "wood": 490,
                                                                                    "rice_per_run": 6})
        self.assertEqual(request["reserve"], {"gold": 0, "wood": 0, "tonic": 0, "rice": 0})
        lines = []
        with patch.object(powder.mfaalog, "info", lines.append):
            powder.report_capped(config, request)
        self.assertEqual(lines, [])
        remaining = powder.build_powder_plan(request)["plan"]["remaining"]
        self.assertEqual((remaining["peat"], remaining["iron"], remaining["tonic"]), (0, 0, 70))   # 10 把剑，料用光


class TraditionalTextTests(unittest.TestCase):
    """PC 繁中客户端的原文（2026-12-01 实采）也能读出数。"""

    def test_total_reads_both_counters(self):
        self.assertEqual(powder._total(["依选择顺序强化共2000件装备。"]), 2000)
        self.assertEqual(powder._total(["依選擇順序強化共2000個裝備。"]), 2000)

    def test_owned_and_runs(self):
        self.assertEqual(powder._owned(["持有17,225個+"]), 17225)
        self.assertEqual(powder._times(["狩獵2870次"]), 2870)


if __name__ == "__main__":
    unittest.main()
