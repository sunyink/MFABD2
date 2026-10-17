"""Independent enumeration, known uniform-level cases and planner boundary tests.

Run: python -B -m unittest tools.test_equip_plan -v
No Maa library, device, account storage or network is used. One optional test
cross-checks against SciPy's HiGHS and is skipped when SciPy is not installed.
"""

from copy import deepcopy
from fractions import Fraction
from functools import lru_cache
import itertools
import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
from utils.equip_plan import build_material_plan, validate_request
from utils.equip_solver import SearchBudget, branch_integral, linear_maximise

MATERIAL_KEYS = ("leather", "cloth", "peat", "wood", "iron")
# Separate oracle constants, including the two dominated recipes the planner drops.
# Order: leather, cloth, peat, wood, iron, tonic.
ORACLE_RECIPES = ((0, 0, 3, 0, 3, 3), (3, 0, 0, 3, 0, 3), (3, 0, 0, 0, 3, 3), (0, 3, 0, 3, 0, 3),
                  (4, 0, 0, 4, 0, 5), (4, 4, 0, 0, 0, 5), (0, 0, 4, 4, 0, 5), (0, 4, 4, 0, 0, 5),
                  (4, 0, 4, 0, 0, 5), (4, 4, 0, 0, 0, 5))
ORACLE_KEYS = ("mercenary_sword", "mercenary_staff", "mercenary_armor", "mercenary_robe", "mercenary_helmet",
               "mercenary_circlet", "mercenary_ring", "mercenary_necklace", "mercenary_gloves",
               "mercenary_bracelet")
ORACLE_COST = (0, 15, 35, 60, 93, 135, 203, 290, 402, 608)
RUN_GOLD, RUN_MATERIAL, RUN_RICE, TONIC_GOLD = 44000, 490, 6, 45
HUNTABLE = ("wood", "peat", "cloth", "leather")


def request(*, leather=0, cloth=0, peat=0, wood=0, iron=0, rice=0, gold=0, tonic=0, reserve=None,
            limits=None, level=None, buy=True, recipes=None):
    return {"schema_version": 2,
            "stock": dict(leather=leather, cloth=cloth, peat=peat, wood=wood, iron=iron,
                          rice=rice, gold=gold, tonic=tonic),
            "limits": limits or {}, "reserve": reserve or {}, "buy_tonic": buy,
            "target_level": level, "recipes": recipes}


@lru_cache(maxsize=None)
def most_powder(items, gold):
    """Best powder when each of `items` picks its own level; no two-level shortcut assumed."""
    if items == 0:
        return 0
    gold = min(gold, ORACLE_COST[-1] * items)
    return max(level + 3 + most_powder(items - 1, gold - cost)
               for level, cost in enumerate(ORACLE_COST) if cost <= gold)


def effective(stock, cap):
    return stock if cap is None else min(stock, cap)


def enumerate_optimum(req):
    """Brute force over farm choice (at most one run), every recipe vector and level split."""
    stock, limits = req["stock"], req["limits"]
    reserve = {k: req["reserve"].get(k, 0) for k in MATERIAL_KEYS}
    runs = effective(stock["rice"], limits.get("rice")) // RUN_RICE
    assert runs <= 1, "oracle enumerates at most one hunting run"
    allowed = [i for i, key in enumerate(ORACLE_KEYS) if req["recipes"] is None or key in req["recipes"]]
    owned_tonic = effective(stock["tonic"], limits.get("tonic"))
    best = 0
    for farm in (None,) + (("gold",) + HUNTABLE if runs else ()):
        available = [max(0, stock[k] - reserve[k]) + (RUN_MATERIAL if farm == k else 0) for k in MATERIAL_KEYS]
        gold = effective(stock["gold"], limits.get("gold")) + (RUN_GOLD if farm == "gold" else 0)

        def visit(position, left, items, tonic):
            nonlocal best
            if position == len(allowed):
                purchased = max(0, tonic - owned_tonic)
                if purchased and not req["buy_tonic"]:
                    return
                cap = limits.get("equipment")
                if cap is not None and items > cap:
                    return
                budget = gold - purchased * TONIC_GOLD
                if budget < 0:
                    return
                level = req["target_level"]
                if level is None:
                    powder = most_powder(items, budget)
                else:
                    powder = (level + 3) * items if ORACLE_COST[level] * items <= budget else -1
                best = max(best, powder)
                return
            recipe = ORACLE_RECIPES[allowed[position]]
            most = min(left[i] // recipe[i] for i in range(5) if recipe[i])
            for n in range(most + 1):
                visit(position + 1, [left[i] - n * recipe[i] for i in range(5)], items + n, tonic + n * recipe[5])

        visit(0, available, 0, 0)
    return best


class RationalSolverTests(unittest.TestCase):
    def test_fractional_relaxation(self):
        score, values = linear_maximise([[2, 1], [1, 2]], [4, 4], [1, 1], SearchBudget())
        self.assertEqual(score, Fraction(8, 3))
        self.assertEqual(values, (Fraction(4, 3), Fraction(4, 3)))

    def test_negative_rhs_and_redundant_equalities(self):
        score, values = linear_maximise([[-1], [1], [1], [-1]], [-3, 3, 3, -3], [-2], SearchBudget())
        self.assertEqual((score, values), (-6, (3,)))

    def test_infeasible_and_unbounded(self):
        self.assertIsNone(linear_maximise([[1], [-1]], [1, -2], [1], SearchBudget()))
        with self.assertRaisesRegex(ValueError, "unbounded"):
            linear_maximise([[-1]], [0], [1], SearchBudget())

    def test_branching_is_exact_when_every_variable_is_integral(self):
        rng = random.Random(17)
        for case in range(60):
            a = [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
            b = [rng.randrange(1, 5) for _ in range(3)]
            for _ in range(3):
                a.append([rng.randrange(-3, 5) for _ in range(3)])
                b.append(rng.randrange(0, 12))
            objective = [rng.randrange(-3, 6) for _ in range(3)]
            candidates = [x for x in itertools.product(*(range(cap + 1) for cap in b[:3]))
                          if all(sum(c * v for c, v in zip(row, x)) <= cap for row, cap in zip(a, b))]
            expected = max(sum(c * v for c, v in zip(objective, x)) for x in candidates)
            found = branch_integral(a, b, objective, (0, 1, 2),
                                    lambda v: (sum(c * int(x) for c, x in zip(objective, v)), v),
                                    budget=SearchBudget(seconds=5))
            with self.subTest(case=case):
                self.assertTrue(found.complete)
                self.assertEqual((found.score, found.bound), (expected, expected))

    def test_partial_integrality_keeps_unresolved_leaf_bound(self):
        # max x + y, x + y <= 2.5, x integral; the leaf only manages x itself.
        found = branch_integral([[2, 2]], [5], [1, 1], (0,), lambda v: (int(v[0]), None),
                                budget=SearchBudget())
        self.assertEqual(found.score, 2)
        self.assertEqual(found.bound, 2)
        found = branch_integral([[2, 2]], [5], [1, 1], (1,), lambda v: (0, None), budget=SearchBudget())
        self.assertEqual((found.score, found.bound), (0, 2))

    def test_budget_stop_reports_open_bound(self):
        found = branch_integral([[2, 2]], [5], [1, 1], (0,), lambda v: (0, None),
                                budget=SearchBudget(max_nodes=1))
        self.assertFalse(found.complete)
        self.assertEqual(found.reason, "node_limit")
        self.assertEqual(found.bound, 2)


class AccountedCase(unittest.TestCase):
    def assert_accounted(self, req, result):
        """Re-account the plan with the oracle constants and the documented limit semantics."""
        plan, stock, limits = result["plan"], req["stock"], req.get("limits") or {}
        reserve = {k: (req.get("reserve") or {}).get(k, 0) for k in MATERIAL_KEYS}
        counts = [plan["recipes"][key] for key in ORACLE_KEYS]
        items = sum(counts)
        usage = {k: sum(r[i] * c for r, c in zip(ORACLE_RECIPES, counts)) for i, k in enumerate(MATERIAL_KEYS)}
        tonic = sum(r[5] * c for r, c in zip(ORACLE_RECIPES, counts))
        runs = plan["farm_runs"]
        self.assertEqual(plan["equipment_count"], items)
        self.assertEqual(plan["materials_used"], usage)
        self.assertEqual(plan["tonic"]["used"], tonic)
        self.assertEqual(runs.get("iron", 0), 0)
        self.assertLessEqual(sum(runs.values()) * RUN_RICE, effective(stock["rice"], limits.get("rice")))
        self.assertEqual(plan["rice_used"], sum(runs.values()) * RUN_RICE)
        for key in MATERIAL_KEYS:
            final = stock[key] + runs.get(key, 0) * RUN_MATERIAL - usage[key]
            self.assertEqual(plan["remaining"][key], final)
            self.assertGreaterEqual(final, min(stock[key], reserve[key]), key)
        purchased = max(0, tonic - effective(stock["tonic"], limits.get("tonic")))
        self.assertEqual(plan["tonic"]["purchased"], purchased)
        if not req.get("buy_tonic", True):
            self.assertEqual(purchased, 0)
        if limits.get("equipment") is not None:
            self.assertLessEqual(items, limits["equipment"])
        levels = plan["levels"]
        self.assertEqual(sum(row["count"] for row in levels), items)
        self.assertLessEqual(len(levels), 2)
        if len(levels) == 2:
            self.assertEqual(levels[0]["level"], levels[1]["level"] + 1)
        if req.get("target_level") is not None and items:
            self.assertEqual(levels, [{"level": req["target_level"], "count": items}])
        upgrade = sum(ORACLE_COST[row["level"]] * row["count"] for row in levels)
        spent = upgrade + purchased * TONIC_GOLD
        self.assertEqual(plan["gold"], {"upgrade": upgrade, "tonic": purchased * TONIC_GOLD, "spent": spent,
                                        "farmed": runs["gold"] * RUN_GOLD})
        self.assertLessEqual(spent, effective(stock["gold"], limits.get("gold")) + runs["gold"] * RUN_GOLD)
        self.assertEqual(plan["remaining"]["gold"], stock["gold"] + runs["gold"] * RUN_GOLD - spent)
        self.assertEqual(plan["remaining"]["rice"], stock["rice"] - plan["rice_used"])
        self.assertEqual(plan["remaining"]["tonic"], stock["tonic"] + purchased - tonic)
        self.assertEqual(plan["powder"], sum((row["level"] + 3) * row["count"] for row in levels))
        if result["upper_bound"] is not None:
            self.assertEqual(result["gap"], result["upper_bound"] - plan["powder"])
            self.assertEqual(result["proven_optimal"], result["gap"] == 0)


class PlannerTests(AccountedCase):
    def check_against_oracle(self, req):
        result = build_material_plan(req)
        self.assert_accounted(req, result)
        expected = enumerate_optimum(req)
        self.assertLessEqual(result["plan"]["powder"], expected)
        self.assertGreaterEqual(result["upper_bound"], expected)
        return result["plan"]["powder"] == expected

    def test_known_uniform_cases(self):
        # Small cases at a single upgrade level.
        for req, powder in ((request(peat=30, iron=30, gold=100000, tonic=30), 120),
                            (request(peat=3, iron=3, gold=134), 0),
                            (request(peat=3, iron=3, gold=135), 3),
                            (request(leather=3, wood=3, gold=15, tonic=3), 4),
                            (request(peat=3, iron=3, rice=6), 12)):
            with self.subTest(req=req):
                result = build_material_plan(req)
                self.assertEqual(result["plan"]["powder"], powder)
                self.assert_accounted(req, result)

    def test_balanced_example_mixed_beats_uniform(self):
        req = json.loads((ROOT / "docs/examples/equip-stock.json").read_text(encoding="utf-8"))
        mixed = build_material_plan(req)
        self.assert_accounted(req, mixed)
        # Exact optimum 5943 was confirmed with HiGHS (mip gap 0); the uniform best is +6/5841.
        self.assertEqual((mixed["plan"]["powder"], mixed["plan"]["equipment_count"]), (5943, 686))
        self.assertEqual([row["level"] for row in mixed["plan"]["levels"]], [6, 5])
        req["target_level"] = 6
        uniform = build_material_plan(req)
        self.assert_accounted(req, uniform)
        self.assertEqual((uniform["plan"]["powder"], uniform["plan"]["equipment_count"]), (5841, 649))
        self.assertEqual(uniform["plan"]["tonic"]["purchased"], 1247)
        self.assertEqual(uniform["plan"]["remaining"]["gold"], 138)

    def test_fractional_farming_is_not_counted(self):
        # Rounding a fractional hunt must not create powder: only one run is real.
        result = build_material_plan(request(peat=3, iron=3, rice=6))
        self.assertEqual(result["plan"]["powder"], 12)
        self.assertEqual(result["plan"]["farm_runs"]["gold"], 1)

    def test_small_stocks_against_enumeration(self):
        rng = random.Random(101)
        hits = 0
        for case in range(30):
            values = [rng.randrange(0, 13) for _ in range(5)]
            req = request(**dict(zip(MATERIAL_KEYS, values)), gold=rng.choice((0, 150, 900, 4000, 20000)),
                          tonic=rng.randrange(0, 25), reserve={"wood": rng.randrange(0, 6)},
                          level=None if case % 3 else case % 10, buy=case % 4 != 1)
            with self.subTest(case=case, req=req):
                hits += self.check_against_oracle(req)
        self.assertGreaterEqual(hits, 29)

    def test_one_hunting_run_against_enumeration(self):
        rng = random.Random(490)
        hits = 0
        for case in range(16):
            values = [rng.randrange(0, 9) for _ in range(5)]
            req = request(**dict(zip(MATERIAL_KEYS, values)), rice=rng.randrange(6, 12),
                          gold=rng.choice((0, 300, 3000)), tonic=rng.randrange(0, 12),
                          reserve={"wood": rng.randrange(0, 4)}, level=None if case % 2 else case % 10)
            with self.subTest(case=case, req=req):
                hits += self.check_against_oracle(req)
        self.assertGreaterEqual(hits, 15)

    def test_mixed_split_matches_per_item_level_choice(self):
        # Many items, gold for only part of the upgrades: the split must equal the per-item optimum.
        for gold in (0, 14, 15, 299, 1000, 4321, 12000):
            req = request(peat=30, iron=30, gold=gold, tonic=30)
            result = build_material_plan(req)
            with self.subTest(gold=gold):
                self.assert_accounted(req, result)
                self.assertEqual(result["plan"]["powder"], most_powder(10, gold))

    def test_limits_cap_rice_gold_tonic_and_items(self):
        base = dict(leather=1000, cloth=1000, peat=1000, wood=1000, iron=1000, rice=12, gold=100000, tonic=1000)
        no_rice = request(**base, limits={"rice": 0})
        result = build_material_plan(no_rice)
        self.assertEqual(result["plan"]["rice_used"], 0)
        self.assert_accounted(no_rice, result)
        # A limit above stock falls back to the stock reading.
        self.assertEqual(build_material_plan(request(**base, limits={"rice": 600}))["plan"],
                         build_material_plan(request(**base))["plan"])
        for limits in ({"gold": 30000}, {"tonic": 100}, {"equipment": 300}, {"gold": 0, "rice": 0}):
            req = request(**base, limits=limits)
            with self.subTest(limits=limits):
                self.assert_accounted(req, build_material_plan(req))

    def test_buying_tonic_can_be_disabled(self):
        req = request(peat=30, iron=30, gold=100000, tonic=12, buy=False)
        result = build_material_plan(req)
        self.assertEqual((result["plan"]["equipment_count"], result["plan"]["tonic"]["purchased"]), (4, 0))
        self.assert_accounted(req, result)

    def test_reserve_never_spends_below_the_lower_of_stock_and_reserve(self):
        self.assertEqual(build_material_plan(request(wood=3, leather=3, gold=1000, tonic=3,
                                                     reserve={"wood": 3}))["plan"]["powder"], 0)
        # Stock already under the reserve: nothing fails and no rice merely tops it up...
        req = request(wood=100, rice=6, gold=1000, tonic=3, reserve={"wood": 500})
        result = build_material_plan(req)
        self.assertEqual(result["plan"]["rice_used"], 0)
        self.assert_accounted(req, result)
        # ...but hunted wood may feed crafting as long as the final stock is no lower than before.
        req = request(wood=100, leather=3, rice=6, gold=1000, tonic=3, reserve={"wood": 500})
        result = build_material_plan(req)
        self.assertEqual((result["plan"]["farm_runs"]["wood"], result["plan"]["powder"]), (1, 12))
        self.assertEqual(result["plan"]["remaining"]["wood"], 587)
        self.assert_accounted(req, result)

    def test_iron_has_no_hunting_route(self):
        result = build_material_plan(request(peat=3, rice=6, level=0))
        self.assertEqual(result["plan"]["equipment_count"], 0)

    def test_recipe_restriction(self):
        req = request(leather=40, cloth=40, peat=40, wood=40, iron=40, gold=100000, tonic=100,
                      recipes=["mercenary_helmet", "mercenary_bracelet"])
        result = build_material_plan(req)
        used = {k for k, v in result["plan"]["recipes"].items() if v}
        self.assertLessEqual(used, {"mercenary_helmet", "mercenary_bracelet"})
        self.assertEqual(result["plan"]["equipment_count"], 10)
        self.assert_accounted(req, result)
        self.assertEqual(build_material_plan(request(peat=30, iron=30, gold=999, recipes=[]))["plan"]["powder"], 0)

    def test_fixed_level_and_rice_remainder(self):
        for rice, count in ((5, 0), (6, 1), (11, 1)):
            req = request(peat=3, iron=3, rice=rice, level=7)
            result = build_material_plan(req)
            self.assertEqual(result["plan"]["equipment_count"], count)
            self.assertEqual(result["plan"]["remaining"]["rice"], rice - count * 6)
            self.assert_accounted(req, result)

    def test_search_limit_keeps_valid_plan_without_false_proof(self):
        req = request(leather=46663, cloth=15892, peat=10499, wood=37146, iron=37992, rice=35, gold=10000000,
                      tonic=99815)
        for kwargs in (dict(max_nodes=1), dict(max_nodes=3)):
            result = build_material_plan(req, **kwargs)
            with self.subTest(**kwargs):
                self.assert_accounted(req, result)
                if result["upper_bound"] is None:
                    self.assertFalse(result["proven_optimal"])

    def test_input_unchanged_and_result_detached(self):
        req = request(peat=3, iron=3, gold=1000, tonic=3)
        before = deepcopy(req)
        result = build_material_plan(req)
        self.assertEqual(req, before)
        result["request"]["stock"]["wood"] = 999
        self.assertEqual(req, before)

    def test_invalid_counts_and_fields(self):
        for bad in (None, True, -1, 1.0, "1", "1.1M", float("inf")):
            req = request()
            req["stock"]["wood"] = bad
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                build_material_plan(req)
        for mutate in (lambda r: r["stock"].pop("wood"), lambda r: r["stock"].update(soil=0),
                       lambda r: r["limits"].update(rice=-1), lambda r: r["limits"].update(rice=True),
                       lambda r: r["limits"].update(time=1), lambda r: r["reserve"].update(rice=1),
                       lambda r: r.update(schema_version=1), lambda r: r.update(schema_version=True),
                       lambda r: r.update(target_level=10), lambda r: r.update(target_level=True),
                       lambda r: r.update(buy_tonic=1), lambda r: r.update(recipes=["unknown"]),
                       lambda r: r.update(recipes=["mercenary_sword", "mercenary_sword"]),
                       lambda r: r.update(recipes="mercenary_sword"), lambda r: r.update(mode="exact"),
                       lambda r: r.pop("stock")):
            req = request()
            mutate(req)
            with self.assertRaises(ValueError):
                validate_request(req)
        req = request()
        req["limits"] = None
        req["reserve"] = None
        self.assertEqual(validate_request(req)["limits"]["rice"], None)
        for kwargs in (dict(max_nodes=0), dict(max_nodes=True), dict(seconds=float("nan")), dict(seconds=0)):
            with self.subTest(**kwargs), self.assertRaises(ValueError):
                build_material_plan(request(), **kwargs)

    def test_cli_valid_invalid_and_duplicate_json(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "input.json"
            for text, expected in ((json.dumps(request()), 0), ('{"schema_version":2,"schema_version":2}', 2),
                                   (json.dumps({"schema_version": 1}), 2)):
                path.write_text(text, encoding="utf-8")
                run = subprocess.run([sys.executable, "-B", str(ROOT / "tools/equip_plan.py"), str(path)],
                                     capture_output=True, text=True)
                self.assertEqual(run.returncode, expected, run.stderr)
                json.loads(run.stdout if expected == 0 else run.stderr)


try:
    import numpy
    from scipy.optimize import Bounds, LinearConstraint, milp
except ImportError:
    milp = None


def highs_optimum(req):
    """Third, independent formulation: per-level item counts n_L instead of a step variable."""
    stock, limits = req["stock"], req["limits"]
    recipes = [r for r, key in zip(ORACLE_RECIPES, ORACLE_KEYS) if req["recipes"] is None or key in req["recipes"]]
    nr, farm = len(recipes), ("gold",) + HUNTABLE
    size = nr + len(farm) + 1 + 10      # recipes, runs, bought tonic, items per level
    rows, caps = [], []

    def add(entries, cap):
        row = numpy.zeros(size)
        for index, value in entries:
            row[index] += value
        rows.append(row)
        caps.append(cap)

    for i, key in enumerate(MATERIAL_KEYS):
        entries = [(j, r[i]) for j, r in enumerate(recipes)]
        if key in HUNTABLE:
            entries.append((nr + farm.index(key), -RUN_MATERIAL))
        add(entries, max(0, stock[key] - req["reserve"].get(key, 0)))
    add([(nr + k, 1) for k in range(len(farm))], effective(stock["rice"], limits.get("rice")) // RUN_RICE)
    buy = nr + len(farm)
    add([(j, r[5]) for j, r in enumerate(recipes)] + [(buy, -1)], effective(stock["tonic"], limits.get("tonic")))
    if not req["buy_tonic"]:
        add([(buy, 1)], 0)
    level = [buy + 1 + k for k in range(10)]
    add([(level[k], ORACLE_COST[k]) for k in range(10)] + [(buy, TONIC_GOLD), (nr, -RUN_GOLD)],
        effective(stock["gold"], limits.get("gold")))
    add([(j, 1) for j in range(nr)] + [(level[k], -1) for k in range(10)], 0)
    add([(j, -1) for j in range(nr)] + [(level[k], 1) for k in range(10)], 0)
    if req["target_level"] is not None:
        add([(level[k], 1) for k in range(10) if k != req["target_level"]], 0)
    objective = numpy.zeros(size)
    for k in range(10):
        objective[level[k]] = -(k + 3)
    # presolve off: SciPy 1.15.3's HiGHS reported a feasible case of this model as infeasible with it on.
    out = milp(objective, constraints=LinearConstraint(numpy.array(rows), -numpy.inf, numpy.array(caps)),
               integrality=numpy.ones(size), bounds=Bounds(0, numpy.inf),
               options={"disp": False, "mip_rel_gap": 0, "presolve": False, "time_limit": 60})
    if out.fun is None:
        raise AssertionError(f"HiGHS gave no solution: {out.message}")
    return round(-out.fun)


@unittest.skipIf(milp is None, "SciPy is not installed")
class HighsCrossCheck(AccountedCase):
    def test_medium_random_cases(self):
        rng = random.Random(20261017)
        hits = 0
        for case in range(40):
            scale = rng.choice((300, 3000, 50000))
            values = [0 if rng.random() < 0.15 else rng.randrange(scale) for _ in range(5)]
            req = request(**dict(zip(MATERIAL_KEYS, values)), rice=rng.choice((0, 6, 30, 120)),
                          gold=rng.choice((0, 50000, 2000000, 10000000)), tonic=rng.randrange(scale * 2),
                          reserve={"wood": rng.randrange(values[3] + 1) if case % 3 == 0 else 0},
                          limits={"rice": rng.choice((None, 0, 24))}, buy=case % 5 != 0,
                          level=None if case % 4 else rng.randrange(10))
            result = build_material_plan(req)
            expected = highs_optimum(validate_request(req))
            with self.subTest(case=case, req=req):
                self.assert_accounted(req, result)
                self.assertGreaterEqual(result["upper_bound"], expected)
            # HiGHS is a reference, not ground truth: on another seed it reported 243 where the
            # planner's 246 re-accounts cleanly and meets its own exact LP bound.
            hits += result["plan"]["powder"] >= expected
        self.assertGreaterEqual(hits, 38)


if __name__ == "__main__":
    unittest.main()
