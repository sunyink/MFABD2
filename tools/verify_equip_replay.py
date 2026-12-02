"""刷粉操作器记账的离线重放：求解器说做得成的方案，操作器按自己的顺序做，会不会中途停、会不会动到保留量。

操作器的 run / execute / ensure_* / cover / buy_tonic / consume / book 一行不改，只把画面换成一个小模拟器
（账号实际持有多少；游戏不知道保留量，只按实际持有限制一批最多做几件）。狩猎与买药也是替身：
执行时改模拟器里的数，演练时只回「按做了算」的数——与真代码的演练一致。

库存取求解器用例 tools/fixtures/equip_plan/cases.json 的 150 组，每组 × 保留量三种（用例自带 / 默认 500 万·1 万·10 万 /
三项都比库存高一点）× 买不买神药 × 米饭（不开 / 600 / 12,000）。执行全跑；演练每 5 组取 1 组（环境变量
EQUIP_REPLAY_FULL=1 时也全跑，约多 25 秒）。

执行查三件事：不停；金币、原木全程不低于（截过的）保留量；做完各样的数与方案的 plan.remaining 逐项相等。
演练查一件事：走得完（游戏给的件数上限不够时按上限核，不停）。
来历：2026-12-01 全分支评审时写的脚本（priv doc/agent/equip/data/2026-12-01-operator-replay），用户要求收进来常驻。
需要 maa 包（3.11 venv）。直接运行：
    python -B tools/verify_equip_replay.py -v
"""

import copy
import json
import os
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
from action.equip_tonic import TonicStop  # noqa: E402
from utils.equip_data import GOLD_BY_LEVEL, MATERIALS, RECIPE_BY_KEY  # noqa: E402
from utils.equip_plan import _plan, validate_request  # noqa: E402

FARM = {"gold": 44_000, "wood": 490, "rice_per_run": 6}
PRICE = 45
FULL = os.environ.get("EQUIP_REPLAY_FULL") == "1"
QUIET = SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None, debug=lambda *a, **k: None,
                        error=lambda *a, **k: None)


class Game:
    """账号实际持有多少。游戏不知道保留量：一批最多做几件只看材料、神药与金币。"""

    def __init__(self, stock):
        self.have = dict(stock)
        self.low = dict(stock)          # 每样东西到过的最低值

    def change(self, key, delta):
        self.have[key] += delta
        if self.have[key] < 0:
            raise AssertionError(f"{key} 在游戏里成了负数")
        self.low[key] = min(self.low[key], self.have[key])

    def craft_max(self, recipe, level):
        spec = RECIPE_BY_KEY[recipe]
        limits = [self.have[m] // each for m, each in zip(MATERIALS, spec.materials) if each]
        limits += [self.have["tonic"] // spec.tonic, self.have["gold"] // GOLD_BY_LEVEL[level], 2000]
        return min(limits)


class FakeContext:
    tasker = SimpleNamespace(stopping=False)

    def clear_hit_count(self, node):
        return True


class Replay(powder.PowderOperator):
    """真的 run / execute / ensure_* / cover / buy_tonic / consume / book，画面换成模拟器。"""

    def __init__(self, game, dry_run, gold_reserve):
        super().__init__(FakeContext(), {}, dry_run, gold_reserve)
        self.game, self.now = game, {}
        self.hunter = SimpleNamespace(farm=self.farm)

    def farm(self, target, runs):
        if not self.dry_run:
            self.game.change("rice", -runs * FARM["rice_per_run"])
            self.game.change(target, runs * FARM[target])
            self.hunted[target] = {"runs": runs, "rice": runs * FARM["rice_per_run"], "got": runs * FARM[target]}
        return runs * FARM[target]

    def open_recipe(self, recipe):
        self.now["recipe"] = recipe

    def open_popup(self):
        self.popup_open = True

    def cancel(self):
        self.popup_open = False

    def ensure_auto(self):
        pass

    def set_level(self, level):
        self.now["level"] = level

    def set_count(self, count):
        """与真的 set_count 同一个口径：执行时上限不够就停，演练按上限设。"""
        maximum = self.game.craft_max(self.now["recipe"], self.now["level"])
        if maximum < count and not self.dry_run:
            raise powder.StopRun(f"制作数量最多只能到 {maximum}，本批要 {count}")
        self.now["count"] = min(count, maximum)
        return self.now["count"]

    def check_quote(self, level, count):
        return count * GOLD_BY_LEVEL[level]

    def bar(self):
        return self.game.have["gold"], self.game.have["tonic"]

    def capture(self):
        return None

    def texts(self, node, image):
        return [f"{self.now['count']}件"] * 3

    def task(self, entry):
        if entry == "EquipPowder_Confirm":
            spec, count = RECIPE_BY_KEY[self.now["recipe"]], self.now["count"]
            for m, each in zip(MATERIALS, spec.materials):
                self.game.change(m, -each * count)
            self.game.change("tonic", -spec.tonic * count)
            self.game.change("gold", -GOLD_BY_LEVEL[self.now["level"]] * count)
            return {"EquipPowder_Confirm", "EquipPowder_Result"}
        return {entry}


class FakeBuyer:
    """C4 绿脸、单价 45、一次买齐。"""

    def __init__(self, op):
        self.op, self.config, self.summary = op, {"price": PRICE}, None

    def weekly(self, check_only=False):
        return True

    def buy(self, quantity, *, dry_run, gold_budget, owned=None):
        if quantity * PRICE > gold_budget:
            raise TonicStop(f"买 {quantity} 瓶要 {quantity * PRICE}，预算只有 {gold_budget}")
        got = {"bought": 0, "spent": 0, "simulated": 0, "weekly": True, "bar": None, "orders": []}
        if dry_run:
            got["simulated"] = quantity
            return got
        self.op.game.change("gold", -quantity * PRICE)
        self.op.game.change("tonic", quantity)
        got.update(bought=quantity, spent=quantity * PRICE,
                   bar={"gold": self.op.game.have["gold"], "tonic": self.op.game.have["tonic"]})
        return got


def replay(stock, config, buy, rice, dry_run):
    """返回 (结论, 说明)：结论是 empty / ok / stop / mismatch。"""
    stock = dict(stock)
    farm = None
    if rice is not None:
        stock["rice"] = rice
        farm = dict(FARM)
    request = powder.plan_request(stock, config, list(powder.KNOWN_RECIPES), farm=farm, buy_tonic=buy, tonic_price=PRICE)
    req = validate_request(request)
    plan = _plan(req)
    if not plan["batches"]:
        return "empty", None
    game = Game({**stock, "rice": stock.get("rice", 0)})
    op = Replay(game, dry_run, request["reserve"]["gold"])
    if farm:
        op.supply = {"gold": stock["gold"], "wood": stock["wood"],
                     "reserve": {"gold": req["reserve"]["gold"], "wood": req["reserve"]["wood"]},
                     "farm": farm, "runs": {"gold": plan["farm"]["gold_runs"], "wood": plan["farm"]["wood_runs"]}}
    if plan["tonic"]["purchased"]:
        op.tonic = {"stock": stock["tonic"], "gold": stock["gold"], "to_buy": plan["tonic"]["purchased"],
                    "bought": 0, "spent": 0}
        op.buyer = FakeBuyer(op)
    try:
        op.run([{k: b[k] for k in ("recipe", "level", "count")} for b in plan["batches"]])
    except powder.StopRun as exc:
        return "stop", f"{exc} | farm={plan.get('farm')} buy={plan['tonic']['purchased']} batches={len(plan['batches'])}"
    if dry_run:
        return "ok", None
    problems = [f"{key} 低到 {game.low[key]:,}，保留量 {req['reserve'][key]:,}"
                for key in ("gold", "wood") if game.low[key] < req["reserve"][key]]
    problems += [f"{key} 做完是 {game.have[key]:,}，方案说 {plan['remaining'][key]:,}"
                 for key in (*MATERIALS, "gold", "tonic") + (("rice",) if farm else ()) if game.have[key] != plan["remaining"][key]]
    batches = op.summary()["made"]["batches"]
    if batches != len(plan["batches"]):
        problems.append(f"记下做掉 {batches} 批，方案 {len(plan['batches'])} 批")
    return ("mismatch", "；".join(problems)) if problems else ("ok", None)


def settings():
    """每组用例库存 × 保留量三种 × 买不买神药 × 米饭三种。"""
    cases = json.loads((ROOT / "tools/fixtures/equip_plan/cases.json").read_text(encoding="utf-8"))
    for index, case in enumerate(cases):
        request = case["request"]
        stock = {k: request["stock"][k] for k in (*MATERIALS, "gold", "tonic")}
        base = request.get("reserve") or {}
        reserves = (("用例自带", {k: base.get(k, 0) for k in ("gold", "wood", "tonic")}),
                    ("默认", {"gold": 5_000_000, "wood": 10_000, "tonic": 100_000}),
                    ("高于库存", {"gold": stock["gold"] + 1000, "wood": stock["wood"] + 30, "tonic": stock["tonic"] + 7}))
        for name, reserve in reserves:
            config = {"mode": request["mode"], "level": request["level"], "gold_reserve": reserve["gold"],
                      "wood_reserve": reserve["wood"], "tonic_reserve": reserve["tonic"], "rice_reserve": 0}
            for buy in (False, True):
                for rice in (None, 600, 12_000):
                    yield index, f"用例 {index} {name} {'买药' if buy else '不买'} 米饭{rice}", stock, config, buy, rice


class ReplayTests(unittest.TestCase):
    def setUp(self):
        for attribute, value in (("trail", lambda *args, **kwargs: None), ("mfaalog", QUIET)):
            patcher = patch.object(powder, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def check(self, dry_run):
        tally, failures = {}, []
        for index, label, stock, config, buy, rice in settings():
            if dry_run and not FULL and index % 5:
                continue
            verdict, note = replay(stock, copy.deepcopy(config), buy, rice, dry_run)
            tally[verdict] = tally.get(verdict, 0) + 1
            if verdict in ("stop", "mismatch"):
                failures.append(f"{label}：{note}")
        self.assertGreater(tally.get("ok", 0), 0, tally)
        self.assertEqual(failures[:5], [], f"{len(failures)} 次不对；{tally}")

    def test_execution_never_stops_dips_or_ends_elsewhere(self):
        self.check(dry_run=False)

    def test_rehearsal_walks_through_plans_that_rely_on_supplies(self):
        self.check(dry_run=True)


if __name__ == "__main__":
    unittest.main()
