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
from utils import inventory_store, task_journal  # noqa: E402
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

    def run_task(self, entry, override=None):
        self.ran.append(entry)
        return SimpleNamespace(status=SimpleNamespace(succeeded=True))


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
                (powder, "read_currency", self.fake_currency),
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
        self.assertEqual(screen.ran, ["Global_ToSandBox"])                      # 做完先回箱庭再读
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
        self.assertEqual((screen.ran, len(self.scans)), ([], 2))                # 中途停下：不回箱庭、不补读
        end = self.events("powder_run")[-1]
        self.assertEqual((end["outcome"], end["scan_id"], end["made"]["items"]), ("stopped", None, 500))
        self.assertIn("核对不上", end["reason"])
        self.assertEqual(self.reports, ["刷粉停下"])
        ledger = build_ledger(self.events(), catalog=output.load_catalog(ROOT / "agent"))
        self.assertEqual((ledger["tail"]["types"], ledger["powder_runs"][0]["close"]), (["powder"], None))

    def test_ledger_switch_is_recorded_and_closing_never_fails_the_run(self):
        self.ledger = False
        screen = Screen(stopping=True)                                          # 做完那一刻任务被停：不再换页面去读
        stock, opening = powder.read_stock(screen)
        run = powder.PowderRun(argv(), stock, opening, plan_result())
        run.finish(screen, Summary(), "done")
        begin, end = self.events("powder_run")
        self.assertEqual((begin["ledger"], end["outcome"], end["scan_id"], screen.ran), (False, "done", None, []))
        # 记账关着的那次读数与记录照样在存档里，只是做账不认它
        self.assertEqual(build_ledger(self.events())["scans"], [])

    def test_operator_totals_cover_materials_tonic_and_hunts(self):
        operator = powder.PowderOperator(Screen(), {}, dry_run=False, gold_reserve=0)
        for name in ("ensure_tonic", "ensure_supply", "open_recipe", "open_popup", "ensure_auto", "set_level", "set_count"):
            setattr(operator, name, lambda *args, **kwargs: None)
        operator.check_quote = lambda level, count: count * GOLD_BY_LEVEL[level]
        operator.execute = lambda recipe, level, count, quote: {
            "gold": quote, "tonic": count * powder.RECIPE_BY_KEY[recipe].tonic, "powder": count * POWDER_BY_LEVEL[level]}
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
