"""Regression, accounting and boundary tests for the two-mode powder planner.

tools/fixtures/equip_plan/cases.json holds requests with the most powder and the fewest hunting runs an integer
program (HiGHS) finds under the same rules. It is computed offline and independently of the planner.

Run: python -B -m unittest tools.test_equip_plan -v
No Maa library, device, account storage or network is used.
"""

from copy import deepcopy
from functools import lru_cache
import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
from utils.equip_plan import build_powder_plan, recommend, validate_request

# Separate oracle constants. Materials: leather, cloth, peat, wood, iron.
MATERIAL_KEYS = ("leather", "cloth", "peat", "wood", "iron")
ORACLE_RECIPES = {
    "mercenary_sword": ((0, 0, 3, 0, 3), 3), "mercenary_armor": ((3, 0, 0, 0, 3), 3),
    "mercenary_robe": ((0, 3, 0, 3, 0), 3), "mercenary_staff": ((3, 0, 0, 3, 0), 3),
    "mercenary_gloves": ((4, 0, 4, 0, 0), 5), "mercenary_circlet": ((4, 4, 0, 0, 0), 5),
    "mercenary_necklace": ((0, 4, 4, 0, 0), 5), "mercenary_ring": ((0, 0, 4, 4, 0), 5),
}
RING = "mercenary_ring"
WITH_RING = [key for key in ORACLE_RECIPES]
ORACLE_COST = (0, 15, 35, 60, 93, 135, 203, 290, 402, 608)
DEFAULT_RESERVE = {"gold": 5_000_000, "wood": 10_000, "tonic": 100_000}

# Account A (save 0, read 2026-11-28) and B (save 2, read 2026-11-20) from the planning notes.
STOCK_A = dict(leather=1743203, cloth=2201284, peat=2161485, wood=402672, iron=1181990, gold=236667401, tonic=1683424)
STOCK_B = dict(leather=68896, cloth=77666, peat=34188, wood=45318, iron=63978, gold=49205409, tonic=443373)


def request(stock, mode: str | None = "deep", level=None, reserve=None, **extra):
    body = {"schema_version": 3, "stock": dict(stock), "mode": mode}
    if level is not None:
        body["level"] = level
    if reserve is not None:
        body["reserve"] = reserve
    body.update(extra)
    return body


def random_stock(rng, scale):
    return {key: rng.randrange(scale) for key in MATERIAL_KEYS} | {
        "gold": rng.randrange(scale * 300), "tonic": rng.randrange(scale * 3)}


class AccountedCase(unittest.TestCase):
    def check_accounting(self, result):
        """Recompute every total from rows with the oracle constants; hunting yields count as stock."""
        req, plan = result["request"], result["plan"]
        stock, reserve, price = dict(req["stock"]), req["reserve"], req["tonic_price"]
        farm = plan.get("farm")
        if req["farm"]:
            runs = farm["gold_runs"] + farm["wood_runs"]
            self.assertEqual(farm["rice"], runs * req["farm"]["rice_per_run"])
            self.assertLessEqual(farm["rice"], max(0, stock["rice"] - reserve["rice"]))
            self.assertEqual((farm["gold"], farm["wood"]),
                             (farm["gold_runs"] * req["farm"]["gold"], farm["wood_runs"] * req["farm"]["wood"]))
            self.assertEqual(plan["remaining"]["rice"], stock["rice"] - farm["rice"])
            stock["gold"] += farm["gold"]
            stock["wood"] += farm["wood"]
        else:
            self.assertIsNone(farm)
        used = dict.fromkeys(MATERIAL_KEYS, 0)
        tonics = powder = upgrade = 0
        for row in plan["rows"]:
            materials, tonic = ORACLE_RECIPES[row["recipe"]]
            self.assertGreater(row["count"], 0)
            self.assertEqual(row["group"], "three" if tonic == 3 else "five")
            for key, each in zip(MATERIAL_KEYS, materials):
                used[key] += each * row["count"]
            tonics += tonic * row["count"]
            powder += (3 + row["level"]) * row["count"]
            upgrade += ORACLE_COST[row["level"]] * row["count"]
        free = max(0, stock["tonic"] - reserve["tonic"])
        bought = max(0, tonics - free)
        if not req["buy_tonic"]:
            self.assertEqual(bought, 0)
        self.assertEqual(plan["materials_used"], used)
        self.assertEqual(plan["powder"], powder)
        self.assertEqual(plan["tonic"], {"used": tonics, "from_stock": tonics - bought, "purchased": bought,
                                         "price": price})
        self.assertEqual(plan["gold"]["upgrade"], upgrade)
        self.assertEqual(plan["gold"]["spent"], upgrade + bought * price)
        self.assertLessEqual(plan["gold"]["spent"], max(0, stock["gold"] - reserve["gold"]))
        for key in MATERIAL_KEYS:
            self.assertLessEqual(used[key], max(0, stock[key] - reserve[key]))
            self.assertEqual(plan["remaining"][key], stock[key] - used[key])
        self.assertEqual(plan["remaining"]["gold"], stock["gold"] - plan["gold"]["spent"])
        self.assertEqual(plan["remaining"]["tonic"], stock["tonic"] - (tonics - bought))
        self.assertEqual(plan["equipment_count"], sum(row["count"] for row in plan["rows"]))
        for group in ("three", "five"):
            made = sum(row["count"] for row in plan["rows"] if row["group"] == group)
            self.assertEqual(made, sum(entry["count"] for entry in plan["levels"][group]))
            self.assertGreaterEqual(plan["left"][group], 0)
            if group == "three":    # slots: what all the materials allow; left: what the leftovers still allow
                self.assertLessEqual(made + plan["left"][group], plan["slots"][group])
        self.assertLessEqual(plan["powder"], plan["powder_bound"])
        if plan["stopped_by"] == "materials":
            self.assertEqual(plan["left"], {"three": 0, "five": 0})
        if RING not in req["recipes"]:
            self.assertFalse(any(row["recipe"] == RING for row in plan["rows"]))
        # Batches cover the rows exactly, at most 2000 items each.
        merged = {}
        for batch in plan["batches"]:
            self.assertTrue(0 < batch["count"] <= 2000)
            key = (batch["recipe"], batch["level"])
            merged[key] = merged.get(key, 0) + batch["count"]
        self.assertEqual(merged, {(row["recipe"], row["level"]): row["count"] for row in plan["rows"]})
        self.check_shape(req, plan)

    def check_shape(self, req, plan):
        three = {e["level"]: e["count"] for e in plan["levels"]["three"]}
        five = {e["level"]: e["count"] for e in plan["levels"]["five"]}
        if req["mode"] == "deep":
            self.assertLessEqual(set(three) | set(five), {req["level"]})
            if five and RING not in req["recipes"]:     # with the ring a staff may give way to gloves + ring
                self.assertEqual(plan["left"]["three"], 0)
        else:
            self.assertLessEqual(set(three), {3, 4, 5})
            self.assertLessEqual(len(three), 2)
            if len(three) == 2:
                self.assertEqual(max(three) - min(three), 1)
            self.assertLessEqual(max(three, default=0), req["level"])
            if five:
                self.assertEqual(req["level"], 5)
                self.assertEqual(set(five), {5})
                self.assertEqual(three, {5: plan["slots"]["three"]} if plan["slots"]["three"] else {})


class RegressionTests(AccountedCase):
    """Numbers recorded in the planning notes (2026-11-29, two-mode section)."""

    def test_account_a_slots(self):
        plan = build_powder_plan(request(STOCK_A, "deep", 6))["plan"]
        self.assertEqual(plan["slots"], {"three": 524886, "five": 566414})
        self.assertEqual(sum(row["count"] for row in plan["rows"] if row["group"] == "three"), 524886)
        self.assertAlmostEqual(plan["left"]["five"], 566414 - 293247, delta=1)    # leftovers still pair up

    def test_account_a_all_levels(self):
        expected = {  # (mode, level): (powder, five-tonic items, tonics bought, gold spent)
            ("conserve", 4): (3674202, 0, 0, 48814398),
            ("conserve", 5): (7781360, 447784, 2230154, 231667380),
            ("deep", 6): (7363197, 293247, 1457469, 231667104),
            ("deep", 7): (6799240, 155038, 766424, 231667040),
            ("deep", 8): (6143170, 33584, 159154, 231666870),
            ("deep", 9): (4572372, 0, 0, 231666848),
        }
        for (mode, level), (powder, five, bought, spent) in expected.items():
            with self.subTest(mode=mode, level=level):
                result = build_powder_plan(request(STOCK_A, mode, level))
                self.check_accounting(result)
                plan = result["plan"]
                made_five = sum(row["count"] for row in plan["rows"] if row["group"] == "five")
                self.assertEqual((plan["powder"], made_five, plan["tonic"]["purchased"], plan["gold"]["spent"]),
                                 (powder, five, bought, spent))
        self.assertEqual(build_powder_plan(request(STOCK_A, "deep", 9))["plan"]["left"]["three"], 143855)

    def test_account_b_ladder(self):
        reserve = {"wood": 0, "tonic": 0}
        conserve = build_powder_plan(request(STOCK_B, "conserve", reserve=reserve))["compare"]
        deep = build_powder_plan(request(STOCK_B, "deep", reserve=reserve))["compare"]
        self.assertEqual([(row["level"], row["powder"]) for row in conserve + deep],
                         [(4, 255024), (5, 362904), (6, 408267), (7, 453630), (8, 498993), (9, 544356)])
        self.assertEqual([round(row["gold_spent"], -4) for row in conserve + deep],
                         [3390000, 6120000, 9210000, 13160000, 18240000, 27580000])
        self.assertTrue(all(row["tonic_purchased"] == 0 for row in conserve + deep))

    def test_recommendation_for_account_a(self):
        week = 7 / 14.01
        materials = {k: int(v * week) for k, v in
                     dict(peat=20999, leather=43432, cloth=62577, wood=16753, iron=39408).items()}
        drain = 120935 * 7 / 14.03 * 45        # tonics used elsewhere, bought back at 45
        low = recommend(request(STOCK_A, None), int(15_303_436 - drain), materials)
        high = recommend(request(STOCK_A, None), int(28_897_194 - drain), materials)
        self.assertEqual(low["weekly_slots"], {"three": 9353, "five": 3125})
        self.assertEqual((low["surplus_ratio"], high["surplus_ratio"]), (3.45, 7.17))
        self.assertEqual([round(w) for w in low["weeks_to_clear"].values()], [5, 14, 30, 60, 184])
        self.assertEqual([round(w) for w in high["weeks_to_clear"].values()], [2, 5, 10, 17, 34])
        self.assertEqual(high["suggest"], {"mode": "deep", "level": 8})
        self.assertEqual(low["suggest"], {"mode": "deep", "level": 6})


@lru_cache(maxsize=None)
def best_conserve(n3, n5, cash, cap):
    """Most powder when every slot picks its own level up to `cap` (or is skipped); tonics all bought at 45."""
    if n3:
        options = [(0, 0)] + [(135 + ORACLE_COST[lv], 3 + lv) for lv in range(1, cap + 1)]
        rest = (n3 - 1, n5)
    elif n5:
        options = [(0, 0)] + [(225 + ORACLE_COST[lv], 3 + lv) for lv in range(1, cap + 1)]
        rest = (0, n5 - 1)
    else:
        return 0
    return max(powder + best_conserve(*rest, cash - cost, cap) for cost, powder in options if cost <= cash)


class PolicyTests(AccountedCase):
    def test_random_stocks_account_exactly(self):
        rng = random.Random(20261129)
        for case in range(300):
            stock = random_stock(rng, rng.choice((40, 400, 40000)))
            mode = rng.choice(("conserve", "deep"))
            extra = {"buy_tonic": rng.random() < 0.8, "allow_five": rng.random() < 0.8,
                     "tonic_price": rng.choice((45, 50))}
            reserve = {key: rng.randrange(50) for key in rng.sample(list(stock), 3)}
            with self.subTest(case=case):
                result = build_powder_plan(request(stock, mode, reserve=reserve, **extra))
                self.check_accounting(result)
                row = result["compare"][case % len(result["compare"])]        # one more level of the mode
                other = build_powder_plan(request(stock, mode, row["level"], reserve=reserve, **extra))
                self.check_accounting(other)
                self.assertEqual(other["plan"]["powder"], row["powder"])

    def test_conserve_is_within_one_item_of_per_slot_enumeration(self):
        """The ladder takes cheapest powder first; leftover cash at the stopping step is worth under one item."""
        rng = random.Random(7)
        zero = {key: 0 for key in DEFAULT_RESERVE}
        for case in range(120):
            stock = dict(leather=rng.randrange(13), cloth=rng.randrange(13), peat=rng.randrange(13),
                         wood=rng.randrange(13), iron=rng.randrange(13), gold=rng.randrange(2500), tonic=0)
            for level in (4, 5):
                with self.subTest(case=case, level=level):
                    plan = build_powder_plan(request(stock, "conserve", level, reserve=zero))["plan"]
                    n5 = plan["slots"]["five"] if level == 5 else 0
                    best = best_conserve(plan["slots"]["three"], n5, stock["gold"], level)
                    self.assertLessEqual(plan["powder"], best)
                    self.assertLessEqual(best - plan["powder"], 3 + level)

    def test_deep_leaves_material_instead_of_going_shallow(self):
        plan = build_powder_plan(request(STOCK_A, "deep", 8))["plan"]
        self.assertEqual(plan["stopped_by"], "cash")
        self.assertEqual(plan["levels"]["three"], [{"level": 8, "count": 524886}])
        self.assertAlmostEqual(plan["left"]["five"], 532830, delta=1)     # whole items from what is left

    def test_conserve_plus4_never_makes_five_tonic_items(self):
        plan = build_powder_plan(request(STOCK_B, "conserve", 4, reserve={"wood": 0, "tonic": 0}))["plan"]
        self.assertEqual(plan["levels"], {"three": [{"level": 4, "count": 36432}], "five": []})
        self.assertEqual(plan["stopped_by"], "level")

    def test_conserve_partial_upgrade_splits_two_adjacent_levels(self):
        stock = dict(leather=0, cloth=0, peat=30, wood=0, iron=30, gold=10 * 195 + 4 * 33 + 10, tonic=0)
        plan = build_powder_plan(request(stock, "conserve", 5, reserve={"gold": 0, "wood": 0, "tonic": 0}))["plan"]
        self.assertEqual(plan["levels"]["three"], [{"level": 4, "count": 4}, {"level": 3, "count": 6}])
        self.assertEqual(plan["rows"], [
            {"recipe": "mercenary_sword", "name": "佣兵剑", "group": "three", "level": 4, "count": 4},
            {"recipe": "mercenary_sword", "name": "佣兵剑", "group": "three", "level": 3, "count": 6}])
        self.assertEqual(plan["gold"]["cash_left"], 10)

    def test_tonics_in_stock_are_spent_first(self):
        stock = dict(leather=0, cloth=0, peat=6, wood=0, iron=6, gold=1000, tonic=4)
        plan = build_powder_plan(request(stock, "deep", 6, reserve={"gold": 0, "wood": 0, "tonic": 0}))["plan"]
        self.assertEqual(plan["tonic"], {"used": 6, "from_stock": 4, "purchased": 2, "price": 45})
        self.assertEqual(plan["gold"]["spent"], 2 * 203 + 2 * 45)

    def test_buying_disabled_stops_on_tonics(self):
        stock = dict(leather=0, cloth=0, peat=30, wood=0, iron=30, gold=100000, tonic=10)
        result = build_powder_plan(request(stock, "deep", 6, reserve={"gold": 0, "tonic": 0}, buy_tonic=False))
        self.check_accounting(result)
        self.assertEqual(result["plan"]["equipment_count"], 3)
        self.assertEqual(result["plan"]["stopped_by"], "tonic")

    def test_buying_disabled_still_upgrades_what_was_made(self):
        stock = dict(leather=0, cloth=0, peat=300, wood=0, iron=300, gold=100000, tonic=30)
        zero = {"gold": 0, "wood": 0, "tonic": 0}
        plan = build_powder_plan(request(stock, "conserve", 5, reserve=zero, buy_tonic=False))["plan"]
        self.assertEqual(plan["levels"], {"three": [{"level": 5, "count": 10}], "five": []})
        self.assertEqual(plan["stopped_by"], "tonic")

    def test_ring_is_planned_only_on_request_and_only_where_it_adds_powder(self):
        zero = {"gold": 0, "wood": 0, "tonic": 0}
        stock = dict(leather=131764, cloth=48986, peat=81383, wood=31689, iron=29022, gold=88285574, tonic=468276,
                     rice=10956)
        plain = build_powder_plan(request(stock, "deep", 8, farm={}))["plan"]
        ringed = build_powder_plan(request(stock, "deep", 8, farm={}, recipes=WITH_RING))["plan"]
        rings = sum(row["count"] for row in ringed["rows"] if row["recipe"] == RING)
        self.assertEqual((plain["powder"], ringed["powder"], rings), (769153, 913143, 13090))
        self.assertEqual((plain["farm"]["wood_runs"], ringed["farm"]["wood_runs"]), (325, 432))
        for mode, level in (("conserve", 5), ("deep", 8)):      # account B: the ring changes nothing
            with self.subTest(mode=mode, level=level):
                self.assertEqual(build_powder_plan(request(STOCK_B, mode, level, recipes=WITH_RING))["plan"]["rows"],
                                 build_powder_plan(request(STOCK_B, mode, level))["plan"]["rows"])
        # Wood that a staff can use: conserve never gives the staff up (the extra powder would cost 67.5 a
        # grain); deep does, since that is under the price of its last upgrade step.
        tight = dict(leather=30000, cloth=0, peat=100000, wood=30000, iron=0, gold=10 ** 9, tonic=10 ** 7)
        kept = build_powder_plan(request(tight, "conserve", 5, reserve=zero, recipes=WITH_RING))["plan"]
        self.assertEqual([(row["recipe"], row["count"]) for row in kept["rows"]], [("mercenary_staff", 10000)])
        traded = build_powder_plan(request(tight, "deep", 8, reserve=zero, recipes=WITH_RING))["plan"]
        self.assertEqual({row["recipe"]: row["count"] for row in traded["rows"]},
                         {"mercenary_gloves": 7500, RING: 7500})
        self.assertEqual(traded["powder"], 165000)

    def test_ring_is_planned_next_to_recipes_that_no_staff_or_robe_could_draw_on(self):
        zero = {"gold": 0, "wood": 0, "tonic": 0}

        def made(stock, recipes):
            plan = build_powder_plan(request(stock, "conserve", 5, reserve=zero, recipes=recipes))["plan"]
            return {row["recipe"]: row["count"] for row in plan["rows"]}

        # Neither staff nor robe planned: no three-tonic item wants the wood, so ring and circlet are both made.
        small = dict(leather=4, cloth=4, peat=7, wood=4, iron=3, gold=405, tonic=13)
        self.assertEqual(made(small, ["mercenary_sword", RING, "mercenary_circlet"]),
                         {"mercenary_sword": 1, "mercenary_circlet": 1, RING: 1})
        # Staff planned, robe not: cloth cannot meet wood, so the necklace is made next to the ring...
        some = ["mercenary_staff", RING, "mercenary_necklace", "mercenary_gloves"]
        self.assertEqual(made(dict(leather=3, cloth=4, peat=12, wood=7, iron=0, gold=10 ** 6, tonic=0), some),
                         {"mercenary_staff": 1, "mercenary_necklace": 1, RING: 1})
        # ...while gloves are not, or the staff's leather and wood would go to gloves and ring.
        tight = dict(leather=30000, cloth=0, peat=100000, wood=30000, iron=0, gold=10 ** 9, tonic=10 ** 7)
        self.assertEqual(made(tight, some), {"mercenary_staff": 10000})

    def test_five_tonic_items_can_be_disabled(self):
        plan = build_powder_plan(request(STOCK_B, "deep", 9, allow_five=False))["plan"]
        self.assertEqual(plan["slots"]["five"], 0)
        self.assertEqual(plan["levels"]["five"], [])

    def test_tonic_price_is_a_parameter(self):
        stock = dict(leather=0, cloth=0, peat=3, wood=0, iron=3, gold=1000, tonic=0)
        zero = {"gold": 0, "wood": 0, "tonic": 0}
        at50 = build_powder_plan(request(stock, "deep", 6, reserve=zero, tonic_price=50))["plan"]
        self.assertEqual(at50["gold"]["spent"], 203 + 150)

    def test_reserves_default_and_hold(self):
        req = validate_request(request(STOCK_A, "deep"))
        self.assertEqual({k: req["reserve"][k] for k in DEFAULT_RESERVE}, DEFAULT_RESERVE)
        self.assertEqual(req["level"], 8)
        plan = build_powder_plan(request(STOCK_A, "conserve", 5))["plan"]
        self.assertGreaterEqual(plan["remaining"]["gold"], 5_000_000)
        self.assertGreaterEqual(plan["remaining"]["wood"], 10_000)
        self.assertGreaterEqual(plan["remaining"]["tonic"], 100_000)


class AnswerTests(AccountedCase):
    """The planner against answers it had no part in: an integer program over the same rules."""

    def test_matches_integer_program(self):
        """Never more than the answer, at most one item under it, and the same number of hunting runs.

        Whole items are reached by rounding and local trades; materials come in threes and fours, so now
        and then one item's worth stays unpaired where the integer program finds a wider rearrangement.
        """
        cases = json.loads((ROOT / "tools" / "fixtures" / "equip_plan" / "cases.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(cases), 100)
        exact = 0
        for index, case in enumerate(cases):
            with self.subTest(case=index):
                result = build_powder_plan(case["request"])
                self.check_accounting(result)
                plan = result["plan"]
                farm = plan.get("farm") or {"gold_runs": 0, "wood_runs": 0}
                self.assertLessEqual(plan["powder"], case["powder"])
                self.assertLessEqual(case["powder"] - plan["powder"], 3 + plan["level"])
                self.assertEqual(farm["gold_runs"] + farm["wood_runs"], case["runs"])
                exact += plan["powder"] == case["powder"]
        self.assertGreaterEqual(exact, len(cases) * 95 // 100)

    def test_wood_rich_stock_uses_all_peat(self):
        """2026-11-30, account B with rice: iron pairs with peat so that leather is left for the staffs."""
        stock = dict(leather=73919, cloth=91019, peat=38636, wood=46316, iron=68638, gold=52583833, tonic=439105,
                     rice=13350)
        plan = build_powder_plan(request(stock, "conserve", 5, farm={}))["plan"]
        self.assertEqual((plan["powder"], plan["farm"]["gold_runs"], plan["farm"]["wood_runs"]), (542848, 0, 202))
        self.assertLess(plan["remaining"]["peat"], 3)


class FarmTests(AccountedCase):
    """Stored rice may become gold or wood runs."""

    def test_accounts_pick_the_resource_they_lack(self):
        a = build_powder_plan(request(dict(STOCK_A, rice=3000), "deep", farm={}, reserve={"rice": 0}))["plan"]
        self.assertEqual((a["farm"]["gold_runs"], a["farm"]["wood_runs"]), (500, 0))
        self.assertEqual(a["powder"], 6529138)
        b_stock = dict(leather=70053, cloth=80751, peat=34786, wood=45705, iron=64510, gold=49714629, tonic=443421)
        b = build_powder_plan(request(dict(b_stock, rice=13196), "conserve", farm={}, reserve={"rice": 0}))["plan"]
        self.assertEqual((b["farm"]["gold_runs"], b["farm"]["wood_runs"], b["farm"]["rice"]), (0, 175, 1050))
        self.assertEqual(b["powder"], 494904)
        self.assertLessEqual(b["powder_bound"] - b["powder"], 7)      # under one +5 item: nothing better exists

    def test_rice_reserve_and_no_gold_route(self):
        stock = dict(STOCK_A, rice=3000)
        kept = build_powder_plan(request(stock, "deep", farm={}, reserve={"rice": 2400}))["plan"]["farm"]
        self.assertEqual(kept["rice"], 600)
        no_gold = build_powder_plan(request(stock, "deep", farm={"gold": 0}, reserve={"rice": 0}))["plan"]["farm"]
        self.assertEqual(no_gold["gold_runs"], 0)

    def test_without_farm_rice_is_ignored(self):
        plain = build_powder_plan(request(STOCK_B, "deep"))["plan"]
        with_rice = build_powder_plan(request(dict(STOCK_B, rice=600), "deep"))["plan"]
        self.assertEqual(plain["powder"], with_rice["powder"])
        self.assertNotIn("farm", with_rice)


class HintTests(unittest.TestCase):
    def codes(self, stock, mode, level, reserve=None):
        return [h["code"] for h in build_powder_plan(request(stock, mode, level, reserve=reserve))["hints"]]

    def test_conserve_with_cash_to_spare_suggests_deep(self):
        self.assertEqual(self.codes(STOCK_B, "conserve", 5, {"wood": 0, "tonic": 0}), ["try_deep"])
        self.assertEqual(self.codes(STOCK_B, "conserve", 4, {"wood": 0, "tonic": 0}), ["raise_level"])

    def test_deep_with_cash_to_spare_suggests_raising(self):
        self.assertEqual(self.codes(STOCK_B, "deep", 8, {"wood": 0, "tonic": 0}), ["raise_level"])
        self.assertEqual(self.codes(STOCK_B, "deep", 9, {"wood": 0, "tonic": 0}), [])

    def test_deep_short_of_cash_keeps_the_rest(self):
        self.assertEqual(self.codes(STOCK_A, "deep", 8), ["rest_next_time", "lower_level"])
        self.assertEqual(self.codes(STOCK_A, "deep", 6), ["rest_next_time"])

    def test_conserve_short_of_cash_has_no_hint(self):
        self.assertEqual(self.codes(STOCK_A, "conserve", 5), [])


class InterfaceTests(unittest.TestCase):
    def test_recommend_thresholds(self):
        none = dict.fromkeys(MATERIAL_KEYS, 0)
        small = dict(STOCK_B, gold=5_000_000)
        week = dict(leather=4000, cloth=4000, peat=4000, wood=3000, iron=3000)
        idle = recommend(request(small, None), 0, week)
        self.assertEqual(idle["suggest"], {"mode": "conserve", "level": 4})
        slots = idle["weekly_slots"]
        per_week_at_5 = slots["three"] * (3 * 45 + 135) + slots["five"] * (5 * 45 + 135)
        self.assertEqual(recommend(request(small, None), int(per_week_at_5 * 1.5), week)["suggest"],
                         {"mode": "conserve", "level": 5})
        self.assertEqual(recommend(request(small, None), per_week_at_5 * 3, week)["suggest"]["mode"], "deep")
        self.assertIsNone(recommend(request(small, None), 1000, none)["surplus_ratio"])
        self.assertEqual(recommend(request(small, None), 1000, none)["suggest"]["mode"], "deep")
        # 金币不进账时一律按缺金币算：没有新进材料也不能落到「尽量多粉」（12-01 评审复现过 deep +6）
        broke = recommend(request(small, None), 0, none)
        self.assertEqual((broke["surplus_ratio"], broke["suggest"]), (None, {"mode": "conserve", "level": 4}))
        self.assertEqual(recommend(request(STOCK_A, None), 0, none)["suggest"], {"mode": "conserve", "level": 4})

    def test_input_unchanged_and_result_detached(self):
        body = request(STOCK_B, "deep", reserve={"wood": 0})
        before = deepcopy(body)
        result = build_powder_plan(body)
        self.assertEqual(body, before)
        result["request"]["stock"]["gold"] = 0
        self.assertEqual(body, before)

    def test_invalid_requests(self):
        good = request(STOCK_B, "deep")
        bad = [
            "x", {}, dict(good, schema_version=2), dict(good, extra=1), dict(good, mode="fast"),
            dict(good, mode=None), dict(good, level=5), dict(request(STOCK_B, "conserve"), level=6),
            dict(good, level=True), dict(good, tonic_price=0), dict(good, tonic_price=4.5),
            dict(good, buy_tonic="yes"), dict(good, allow_five=None), dict(good, reserve=[]),
            dict(good, recipes="mercenary_ring"), dict(good, recipes=["mercenary_helmet"]),
            dict(good, recipes=[RING, RING]), dict(good, recipes=[1]),
            dict(good, reserve={"diamond": 1}), dict(good, farm={}),
            dict(good, stock=dict(STOCK_B, rice=6), farm={"gold": -1}),
            dict(good, stock=dict(STOCK_B, rice=6), farm={"rice_per_run": 0}),
            dict(good, stock=dict(STOCK_B, rice=6), farm={"speed": 1}), dict(good, stock=dict(STOCK_B, rice=-6)),
            dict(good, stock={k: v for k, v in STOCK_B.items() if k != "iron"}),
            dict(good, stock=dict(STOCK_B, iron=-1)), dict(good, stock=dict(STOCK_B, iron=1.5)),
            dict(good, stock=dict(STOCK_B, iron="1.1M")), dict(good, stock=dict(STOCK_B, iron=True)),
            dict(good, stock=dict(STOCK_B, iron=None)),
        ]
        for case in bad:
            with self.subTest(case=case):
                with self.assertRaises(ValueError):
                    build_powder_plan(case)
        with self.assertRaises(ValueError):
            recommend(request(STOCK_B, None), -1, dict.fromkeys(MATERIAL_KEYS, 0))
        with self.assertRaises(ValueError):
            recommend(request(STOCK_B, None), 0, {"wood": 1})

    def test_cli_valid_invalid_duplicate_and_weekly(self):
        script = ROOT / "tools" / "equip_plan.py"
        example = ROOT / "docs" / "examples" / "equip-stock.json"
        run = lambda *args: subprocess.run([sys.executable, "-B", str(script), *map(str, args)],
                                           capture_output=True, text=True, encoding="utf-8")
        ok = run(example)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertGreater(json.loads(ok.stdout)["plan"]["powder"], 0)
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            (folder / "bad.json").write_text('{"schema_version": 3}', encoding="utf-8")
            (folder / "dup.json").write_text('{"schema_version": 3, "schema_version": 3}', encoding="utf-8")
            (folder / "week.json").write_text(json.dumps({"gold": 10_000_000, "materials": {
                "leather": 4000, "cloth": 4000, "peat": 4000, "wood": 3000, "iron": 3000}}), encoding="utf-8")
            for name in ("bad.json", "dup.json"):
                failed = run(folder / name)
                self.assertEqual(failed.returncode, 2)
                self.assertIn("error", json.loads(failed.stderr))
            advice = run(example, "--weekly", folder / "week.json")
            self.assertEqual(advice.returncode, 0, advice.stderr)
            self.assertIn(json.loads(advice.stdout)["suggest"]["mode"], ("conserve", "deep"))


if __name__ == "__main__":
    unittest.main()
