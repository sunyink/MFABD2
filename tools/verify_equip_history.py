"""刷粉推荐档位的每周进账回归：历史线怎么取（日常的期末数优先、刷粉自己的读数作退路）、首端怎么挑、
这段时间刷粉自己的进出怎么加回，以及什么时候算不出。

只测纯函数（agent/utils/equip_history.py），不需要 maa、不连游戏。直接运行：
    python -B tools/verify_equip_history.py -v
"""

from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "tools"))
from utils import equip_history as history  # noqa: E402
import verify_inventory_report as books  # noqa: E402

NOW = datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc).timestamp()
DAY = history.DAY
NAMES = {"gold": "金币", "leather": "普通皮革", "cloth": "普通布料", "peat": "泥炭", "wood": "原木", "iron": "铁矿石"}
STOCK = {"gold": 50_000_000, "leather": 70_000, "cloth": 80_000, "peat": 34_000, "wood": 45_000, "iron": 64_000}


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


def balance(days_ago, **quantities):
    """一张定稿日表的期末余额：这几样都在 days_ago 天前读到。没给的按现在的库存减去「每天 1000」算。"""
    at = NOW - days_ago * DAY
    rows = {NAMES[key]: {"quantity": quantities.get(key, STOCK[key] - int(days_ago * 1000)), "at": iso(at)} for key in NAMES}
    return {history.day_of(at): rows}


def scan(scan_id, days_ago, label="刷粉开始", gold=None, **quantities):
    """刷粉前后的一次读数：盘点（不带 origin）与挂在它名下的顶栏读数。"""
    at = NOW - days_ago * DAY
    events = [{"kind": "inventory_scan", "scan_id": scan_id, "label": label, "note": "EquipPowder",
               "started_at": iso(at - 30), "finished_at": iso(at), "scope": ["B", "C"],
               "quantities": {NAMES[key]: value for key, value in quantities.items() if value},
               "absent": [NAMES[key] for key, value in quantities.items() if value == 0], "unknown": {}}]
    if gold is not None:
        events.append({"kind": "currency_reading", "scan_id": scan_id, "label": label, "observed_at": iso(at + 5),
                       "gold": gold, "tonic": 400_000, "diamond": 100})
    return events


def run(run_id, opened, closed=None, outcome="done", ledger=True, **summary):
    """一次执行的两条 powder_run；outcome 为 None 时只有开始那条（进程中途没了）。"""
    events = [{"kind": "powder_run", "run": run_id, "phase": "begin", "at": iso(NOW), "ledger": ledger, "scan_id": opened,
               "session": "s", "task": {"entry": "EquipPowder_Entry", "task_id": 1}}]
    if outcome is not None:
        events.append({"kind": "powder_run", "run": run_id, "phase": "end", "at": iso(NOW), "outcome": outcome,
                       "scan_id": closed, "made": summary.get("made", {}), "tonic_bought": summary.get("bought", {}),
                       "hunts": summary.get("hunts", {})})
    return events


def income(balances=None, vouchers=(), stock=STOCK, ledger=None):
    scans = history.powder_scans(vouchers)
    return history.weekly_income(NOW, stock, NAMES, history.daily_points(balances or {}, ledger),
                                 history.powder_points(scans), history.powder_runs(vouchers, scans))


class HistoryLineTests(unittest.TestCase):
    def test_daily_closing_balances_give_the_weekly_income(self):
        result = income(balance(14))
        self.assertTrue(result["ok"])
        self.assertEqual(result["weekly"], dict.fromkeys(NAMES, 7000))        # 两周多了 14,000，每周 7,000
        self.assertEqual((round(result["weeks"], 2), history.day_of(result["since"])), (2.0, "2026-11-17"))
        self.assertEqual({item["source"] for item in result["items"].values()}, {"daily"})

    def test_first_point_is_the_earliest_within_eight_weeks(self):
        balances = {**balance(60), **balance(28), **balance(14), **balance(3)}
        result = income(balances)
        self.assertEqual({round(item["weeks"], 1) for item in result["items"].values()}, {4.0})   # 60 天前的太远，不用

    def test_each_item_takes_its_own_pair(self):
        balances = balance(28)
        late = balance(14)["2026-11-17"]
        balances["2026-11-03"].pop("原木")                                     # 28 天前那张表没有原木
        balances["2026-11-17"] = {"原木": late["原木"]}
        result = income(balances)
        self.assertEqual((round(result["items"]["wood"]["weeks"], 1), round(result["items"]["gold"]["weeks"], 1)), (2.0, 4.0))
        self.assertEqual((result["weekly"]["wood"], result["weekly"]["gold"]), (7000, 7000))

    def test_powder_readings_are_the_fallback(self):
        vouchers = scan("p1", 10, gold=49_000_000, leather=60_000, cloth=70_000, peat=24_000, wood=35_000, iron=54_000)
        result = income(vouchers=vouchers)
        self.assertTrue(result["ok"])
        self.assertEqual({item["source"] for item in result["items"].values()}, {"powder"})
        self.assertEqual((result["weekly"]["gold"], result["weekly"]["leather"]), (700_000, 7000))
        # 日常的期末数优先：哪怕刷粉的读数更早
        mixed = income(balance(8), vouchers + scan("p0", 40, gold=1, leather=1, cloth=1, peat=1, wood=1, iron=1))
        self.assertEqual({item["source"] for item in mixed["items"].values()}, {"daily"})

    def test_missing_item_falls_back_or_blocks(self):
        balances = balance(14)
        balances["2026-11-17"].pop("金币")                                     # 那天顶栏没读到
        blocked = income(balances)
        self.assertEqual((blocked["ok"], blocked["reason"], blocked["names"]), (False, "short", ["金币"]))
        filled = income(balances, scan("p1", 9, gold=49_100_000))
        self.assertEqual((filled["items"]["gold"]["source"], filled["items"]["wood"]["source"]), ("powder", "daily"))

    def test_less_than_a_week_gives_no_number(self):
        result = income(balance(3), scan("p1", 5, gold=1, leather=1, cloth=1, peat=1, wood=1, iron=1))
        self.assertEqual((result["ok"], result["reason"], sorted(result["names"])), (False, "short", sorted(NAMES.values())))
        self.assertEqual(round((NOW - result["at"]) / DAY), 5)                  # 最早的读数在 5 天前
        self.assertEqual(income()["at"], None)                                  # 一点历史都没有

    def test_zero_that_looks_like_a_misread_is_not_used(self):
        balances = {**balance(28, peat=0), **balance(14)}                       # 28 天前把泥炭判成了 0，现在有 34,000
        result = income(balances)
        self.assertEqual((round(result["items"]["peat"]["weeks"], 1), result["weekly"]["peat"]), (2.0, 7000))
        self.assertEqual(round(result["items"]["gold"]["weeks"], 1), 4.0)       # 别的东西照用更早的那张表
        tiny = income(balance(14, wood=0), stock={**STOCK, "wood": 60})         # 数量一直很小：0 是可信的
        self.assertEqual(tiny["weekly"]["wood"], 30)

    def test_days_without_a_final_table_come_from_the_ledger(self):
        story = books.preset_run(books.Story(start=NOW - 10 * DAY))             # 10 天前跑过一轮，之后没再记账
        ledger = story.ledger()
        points = history.daily_points({}, ledger)
        self.assertEqual(points["金币"], [(ledger["scans"][-1]["ts"], 1_192_600)])   # 那天最后一次读到的数
        self.assertEqual(points["精炼石"], [(ledger["scans"][1]["ts"], 33)])          # 养成材料最后读到是在吸取开头那一盘
        day = ledger["scans"][0]["day"]
        self.assertEqual(history.daily_points({day: {"金币": {"quantity": 5, "at": iso(NOW - 9 * DAY)}}}, ledger),
                         {"金币": [(NOW - 9 * DAY, 5)]})                        # 有定稿表的日子以表为准


class PowderSpendTests(unittest.TestCase):
    def test_spend_of_runs_in_between_is_added_back(self):
        before = dict(gold=49_000_000, leather=60_000, cloth=70_000, peat=30_000, wood=40_000, iron=60_000)
        after = dict(before, gold=48_000_000, peat=24_000, iron=54_000)         # 一次刷粉：金币 −100 万、泥炭与铁矿石各 −6000
        vouchers = (scan("a0", 10, **before) + scan("a1", 9.99, "刷粉结束", **after) + run("r1", "a0", "a1"))
        plain, once = income(balance(14)), income(balance(14), vouchers)
        self.assertEqual(once["items"]["gold"]["spent"], 1_000_000)
        self.assertEqual(once["weekly"]["gold"] - plain["weekly"]["gold"], 500_000)   # 两周里加回 100 万
        self.assertEqual((once["weekly"]["peat"] - plain["weekly"]["peat"], once["weekly"]["wood"]), (3000, plain["weekly"]["wood"]))
        twice = income(balance(14), vouchers + scan("b0", 5, **after) + scan("b1", 4.99, "刷粉结束", **dict(after, gold=47_500_000))
                       + run("r2", "b0", "b1"))
        self.assertEqual(twice["items"]["gold"]["spent"], 1_500_000)
        early = income(balance(8), vouchers)                                    # 那次刷粉在首端之前：不算
        self.assertEqual(early["items"]["gold"]["spent"], 0)

    def test_hunting_gains_are_already_netted(self):
        before = dict(gold=49_000_000, leather=60_000, cloth=70_000, peat=30_000, wood=40_000, iron=60_000)
        after = dict(before, gold=49_200_000, wood=40_490)                      # 打金币、打原木都比花掉的多
        result = income(balance(14), scan("a0", 10, **before) + scan("a1", 9.99, "刷粉结束", **after) + run("r1", "a0", "a1"))
        self.assertEqual((result["items"]["gold"]["spent"], result["items"]["wood"]["spent"]), (-200_000, -490))

    def test_run_that_starts_at_the_first_point_counts(self):
        """历史线退到刷粉自己的读数时，首端就是某次刷粉的开始读数：那次自己花掉的要加回。"""
        before = dict(gold=49_000_000, leather=60_000, cloth=70_000, peat=30_000, wood=40_000, iron=60_000)
        after = dict(before, gold=48_000_000)
        result = income(vouchers=scan("a0", 14, **before) + scan("a1", 13.99, "刷粉结束", **after) + run("r1", "a0", "a1"))
        self.assertEqual((result["items"]["gold"]["spent"], result["weekly"]["gold"]), (1_000_000, 1_000_000))

    def test_stopped_run_uses_what_it_recorded(self):
        before = dict(gold=49_000_000, leather=60_000, cloth=70_000, peat=30_000, wood=40_000, iron=60_000)
        summary = {"made": {"gold": 270_000, "tonic": 6000, "materials": {"泥炭": 6000, "原木": 300}},
                   "bought": {"bottles": 1000, "gold": 45_000},
                   "hunts": {"gold": {"runs": 2, "rice": 12, "got": 88_000}, "wood": {"runs": 1, "rice": 6, "got": 490}}}
        result = income(balance(14), scan("a0", 10, **before) + run("r1", "a0", None, "stopped", **summary))
        self.assertEqual(result["items"]["gold"]["spent"], 270_000 + 45_000 - 88_000)
        self.assertEqual((result["items"]["peat"]["spent"], result["items"]["wood"]["spent"], result["items"]["iron"]["spent"]),
                         (6000, 300 - 490, 0))
        unsure = dict(summary, hunts={"gold": {"runs": 2, "rice": 12, "got": None}})   # 点了「狩猎」没等到奖励页
        blocked = income(balance(14), scan("a0", 10, **before) + run("r1", "a0", None, "stopped", **unsure))
        self.assertEqual((blocked["ok"], blocked["reason"], blocked["names"]), (False, "unknown_run", ["金币"]))

    def test_batch_with_no_result_box_blocks_what_it_would_have_used(self):
        """点了「强化」没等到结果框：那一批做没做成说不准（made.unsure），它用到的金币与材料算不出；别的照算。"""
        before = dict(gold=49_000_000, leather=60_000, cloth=70_000, peat=30_000, wood=40_000, iron=60_000)
        made = {"gold": 0, "tonic": 0, "materials": {},
                "unsure": {"recipe": "mercenary_robe", "level": 5, "count": 100, "gold": 13_500, "tonic": 300,
                           "powder": 800, "materials": {"普通布料": 300, "原木": 300}}}
        vouchers = scan("a0", 10, **before) + run("r1", "a0", None, "stopped", made=made, bought={}, hunts={})
        spend = {key: history.spent(row, key, name) for row in history.powder_runs(vouchers)
                 for key, name in (("gold", "金币"), ("cloth", "普通布料"), ("wood", "原木"), ("iron", "铁矿石"))}
        self.assertEqual(spend, {"gold": None, "cloth": None, "wood": None, "iron": 0})
        result = income(balance(14), vouchers)
        self.assertEqual((result["ok"], result["reason"]), (False, "unknown_run"))

    def test_run_without_an_end_record_blocks(self):
        before = dict(gold=49_000_000, leather=60_000, cloth=70_000, peat=30_000, wood=40_000, iron=60_000)
        result = income(balance(14), scan("a0", 10, **before) + run("r1", "a0", outcome=None))
        self.assertEqual((result["ok"], result["reason"]), (False, "unknown_run"))
        self.assertEqual(history.day_of(result["at"]), "2026-11-21")
        # 记账关着的执行照样留了记录，照样要加回；只出方案的读数没有执行记录，不算刷过
        after = dict(before, gold=48_000_000)
        off = income(balance(14), scan("a0", 10, **before) + scan("a1", 9.99, "刷粉结束", **after) + run("r1", "a0", "a1", ledger=False)
                     + scan("plan", 6, **after))
        self.assertEqual((off["ok"], off["items"]["gold"]["spent"]), (True, 1_000_000))

    def test_income_can_be_negative(self):
        result = income(balance(14, gold=60_000_000))
        self.assertEqual(result["weekly"]["gold"], -5_000_000)


if __name__ == "__main__":
    unittest.main()
