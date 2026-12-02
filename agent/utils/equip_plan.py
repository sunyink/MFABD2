"""Powder plans for N equipment: every decision in one table, solved together. Nothing here touches the game.

A column is one way to act: make one item of a recipe at a final level, buy a tonic, hunt once for gold or
once for wood. A row is one resource: the five materials, tonics, cash, hunting runs. The plan is the mix
of columns with the most powder; ties go to the fewest hunting runs, then the lowest cost (tonics at their
price, stock included), then the leftovers that can still make the most items later. Adding a way to act
adds a column; nothing is decided in a fixed order.

Cash is gold above its reserve. Tonics in stock above their reserve are used first; the rest are bought.

conserve  For accounts short of gold: only powder at or under the level's price per grain.
          +4: three-tonic items at +3 or +4. +5: three-tonic items up to +5; five-tonic items at +5, and
          only once every three-tonic item the materials allow is made at +5.
deep      For accounts whose gold keeps piling up: every item goes straight to the chosen level.
          Material that cash cannot cover is left for the next run rather than made shallow, since a
          decomposed item cannot be upgraded later.
"""

from copy import deepcopy
from fractions import Fraction

from .equip_data import (
    BATCH_MAX, DEFAULT_LEVEL, DEFAULT_RESERVE, FIVE_TONIC, GOLD_BY_LEVEL, GOLD_PER_RUN, MATERIALS, MODE_LEVELS,
    MODEL_VERSION, OPTIONAL_RECIPES, POWDER_BY_LEVEL, RECIPE_BY_KEY, RESOURCES, RICE_PER_RUN, STEP_GOLD,
    THREE_TONIC, TONIC_PRICE, WOOD_PER_RUN,
)

SCHEMA_VERSION = 3
COUNT_KEYS = MATERIALS + RESOURCES
ASSUMPTIONS = ("tonic_buyable_without_limit", "auto_decompose_fixed_upgrade_price",
               "five_tonic_recipes_unlocked_unless_disabled")
# Advice thresholds: proposals from 2026-11-29, not yet confirmed.
ADVICE_CONSERVE_BELOW = 1       # surplus ratio below this: conserve +4
ADVICE_DEEP_FROM = 2            # from this on: deep; in between: conserve +5
ADVICE_WEEKS = 26               # deep: the deepest level whose backlog clears within this many weeks
KNOWN_RECIPES = THREE_TONIC + FIVE_TONIC + OPTIONAL_RECIPES
WOOD = MATERIALS.index("wood")
# Objective scales: one unit of a tier outweighs everything below it (powder, hunting runs, cost in gold,
# three-tonic items the leftovers still allow; five-tonic leftovers count 1).
W_POWDER, W_RUN, W_COST, W_LATER = 10 ** 43, 10 ** 33, 10 ** 18, 10 ** 7
AMPLE = 10 ** 15                # cash and tonics when only the materials are asked about


def _count(value, label):
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a known nonnegative integer")
    return value


def _counts(value, label, required):
    """Counts keyed by COUNT_KEYS (all of them when required); rice may always be added."""
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    keys = set(value) - {"rice"}
    if keys - set(COUNT_KEYS) or (required and keys != set(COUNT_KEYS)):
        raise ValueError(f"{label} must contain {'exactly' if required else 'only'} {', '.join(COUNT_KEYS)}"
                         " (plus optional rice)")
    return {key: _count(value[key], f"{label}.{key}") for key in value}


def _farm(raw, stock):
    """Hunting yields per run, or None when rice is not to be spent."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) - {"gold", "wood", "rice_per_run"}:
        raise ValueError("farm must be null or an object with gold, wood, rice_per_run")
    farm = {"gold": raw.get("gold", GOLD_PER_RUN), "wood": raw.get("wood", WOOD_PER_RUN),
            "rice_per_run": raw.get("rice_per_run", RICE_PER_RUN)}
    if any(type(v) is not int or v < 0 for v in farm.values()) or farm["rice_per_run"] < 1:
        raise ValueError("farm yields must be nonnegative integers and rice_per_run positive")
    if "rice" not in stock:
        raise ValueError("stock.rice is required when farm is given")
    return farm


def _flag(request, key):
    value = request.get(key, True)
    if type(value) is not bool:
        raise ValueError(f"{key} must be true or false")
    return value


def _recipe_keys(raw):
    """Recipes a plan may use, in table order. The default leaves the optional ones out."""
    if raw is None:
        return list(THREE_TONIC + FIVE_TONIC)
    if (not isinstance(raw, list) or any(type(key) is not str for key in raw) or len(set(raw)) != len(raw)
            or set(raw) - set(KNOWN_RECIPES)):
        raise ValueError(f"recipes must be a list without repeats out of {', '.join(KNOWN_RECIPES)}")
    return [key for key in KNOWN_RECIPES if key in raw]


def validate_request(request, *, need_mode=True):
    """Return a normalised copy. Unknown, missing, fractional or abbreviated counts are rejected."""
    if not isinstance(request, dict):
        raise ValueError("request must be an object")
    allowed = {"schema_version", "stock", "reserve", "mode", "level", "tonic_price", "buy_tonic", "allow_five",
               "farm", "recipes"}
    if "schema_version" not in request or "stock" not in request or request.keys() - allowed:
        raise ValueError("request has missing or unknown fields")
    if type(request["schema_version"]) is not int or request["schema_version"] != SCHEMA_VERSION:
        raise ValueError(f"schema_version must be {SCHEMA_VERSION}")
    stock = _counts(request["stock"], "stock", True)
    given = _counts(request.get("reserve"), "reserve", False)
    mode, level = request.get("mode"), request.get("level")
    if mode is None:
        if need_mode or level is not None:
            raise ValueError("mode must be conserve or deep")
    elif mode not in MODE_LEVELS:
        raise ValueError("mode must be conserve or deep")
    elif level is None:
        level = DEFAULT_LEVEL[mode]
    elif type(level) is not int or level not in MODE_LEVELS[mode]:
        raise ValueError(f"level for {mode} must be one of {', '.join(map(str, MODE_LEVELS[mode]))}")
    price = request.get("tonic_price", TONIC_PRICE)
    if type(price) is not int or price < 1:
        raise ValueError("tonic_price must be a positive integer")
    keys = COUNT_KEYS + (("rice",) if "rice" in stock else ())
    return deepcopy({
        "schema_version": SCHEMA_VERSION,
        "stock": {key: stock[key] for key in keys},
        "reserve": {key: given.get(key, DEFAULT_RESERVE.get(key, 0)) for key in COUNT_KEYS + ("rice",)},
        "mode": mode, "level": level, "tonic_price": price,
        "buy_tonic": _flag(request, "buy_tonic"), "allow_five": _flag(request, "allow_five"),
        "farm": _farm(request.get("farm"), stock), "recipes": _recipe_keys(request.get("recipes")),
    })


def _simplex(rows, caps, goal):
    """x >= 0 maximising goal . x under rows . x <= caps (caps >= 0), in exact fractions.

    The steepest column enters; after 200 pivots the lowest-index rule takes over, which cannot cycle.
    """
    m, n = len(rows), len(goal)
    table = [[Fraction(v) for v in rows[i]] + [Fraction(int(i == k)) for k in range(m)] + [Fraction(caps[i])]
             for i in range(m)]
    price = [Fraction(-v) for v in goal] + [Fraction(0)] * (m + 1)
    basis = list(range(n, n + m))
    pivots = 0
    while True:
        if pivots < 200:
            enter = min(range(n + m), key=price.__getitem__)
        else:
            enter = next((j for j in range(n + m) if price[j] < 0), 0)
        if price[enter] >= 0:
            break
        leave = None
        for i in range(m):
            if table[i][enter] > 0:
                ratio = (table[i][-1] / table[i][enter], basis[i])
                if leave is None or ratio < leave[0]:
                    leave = (ratio, i)
        if leave is None:
            raise RuntimeError("internal error: unbounded table")
        i = leave[1]
        pivot = table[i][enter]
        table[i] = [v / pivot for v in table[i]]
        for k in range(m):
            factor = table[k][enter]
            if k != i and factor:
                table[k] = [a - factor * b for a, b in zip(table[k], table[i])]
        factor = price[enter]
        price = [a - factor * b for a, b in zip(price, table[i])]
        basis[i] = enter
        pivots += 1
    x = [Fraction(0)] * (n + m)
    for i, j in enumerate(basis):
        x[j] = table[i][-1]
    return x[:n]


class _Table:
    """One set of allowed (recipe, level) columns over the resources at hand.

    weights[j] is what one item of column j is worth to the objective. `later` lists the recipes whose
    possible future items break ties, so that what is left over still pairs up.
    """

    def __init__(self, items, weights, later, avail, cash, free, price, buy, runs=0, farm=None):
        self.items, self.weights, self.later = items, weights, later
        self.avail, self.cash, self.free, self.price, self.buy = avail, cash, free, price, buy
        self.farm = farm or {"gold": 0, "wood": 0}
        self.hunts = [kind for kind in ("gold", "wood") if runs and self.farm[kind]]
        self.runs = runs if self.hunts else 0
        at = {(recipe.key, level): j for j, (recipe, level) in enumerate(items)}
        self.step = [at.get((recipe.key, level + 1)) for recipe, level in items]

    def lp(self, hunts=None):
        """Continuous optimum: item counts, gold runs, wood runs. Given hunts are fixed, not chosen."""
        n = len(self.items)
        chosen = [] if hunts is not None else self.hunts
        gold_runs, wood_runs = hunts or (0, 0)
        at_buy = n
        at_hunt = {kind: n + self.buy + k for k, kind in enumerate(chosen)}
        at_later = n + self.buy + len(chosen)
        width = at_later + len(self.later)
        rows, caps = [], []
        for m, material in enumerate(MATERIALS):
            row = [0] * width
            for j, (recipe, _) in enumerate(self.items):
                row[j] = recipe.materials[m]
            for j, recipe in enumerate(self.later):
                row[at_later + j] = recipe.materials[m]
            cap = self.avail[material]
            if m == WOOD:
                cap += wood_runs * self.farm["wood"]
                if "wood" in at_hunt:
                    row[at_hunt["wood"]] = -self.farm["wood"]
            rows.append(row)
            caps.append(cap)
        tonic = [recipe.tonic for recipe, _ in self.items] + [0] * (width - n)
        gold = [GOLD_BY_LEVEL[level] for _, level in self.items] + [0] * (width - n)
        if self.buy:
            tonic[at_buy], gold[at_buy] = -1, self.price
        if "gold" in at_hunt:
            gold[at_hunt["gold"]] = -self.farm["gold"]
        rows += [tonic, gold]
        caps += [self.free, self.cash + gold_runs * self.farm["gold"]]
        if at_hunt:
            rows.append([int(j in at_hunt.values()) for j in range(width)])
            caps.append(self.runs)
        goal = list(self.weights) + [0] * (width - n)
        for j in at_hunt.values():
            goal[j] = -W_RUN
        for j, recipe in enumerate(self.later):
            goal[at_later + j] = W_LATER if recipe.tonic == 3 else 1
        x = _simplex(rows, caps, goal)
        return (x[:n], x[at_hunt["gold"]] if "gold" in at_hunt else gold_runs,
                x[at_hunt["wood"]] if "wood" in at_hunt else wood_runs)

    def fits(self, counts, gold_runs, wood_runs):
        used = [0] * len(MATERIALS)
        tonic = gold = 0
        for (recipe, level), count in zip(self.items, counts):
            if count:
                for m, each in enumerate(recipe.materials):
                    used[m] += each * count
                tonic += recipe.tonic * count
                gold += GOLD_BY_LEVEL[level] * count
        used[WOOD] -= wood_runs * self.farm["wood"]
        if any(used[m] > self.avail[material] for m, material in enumerate(MATERIALS)):
            return False
        short = max(0, tonic - self.free)
        if short and not self.buy:
            return False
        return gold + short * self.price <= self.cash + gold_runs * self.farm["gold"]

    def whole(self, gold_runs, wood_runs, x=None):
        """Whole items for fixed runs: the continuous optimum rounded down, then single items and single
        upgrade steps put back while they fit, the largest gain first. After that one item may be traded
        for another that scores higher, and, while there is still room for a whole item, for two others."""
        if x is None:
            x = self.lp((gold_runs, wood_runs))[0]
        counts = [int(v) for v in x]
        ceiling = sum(weight * v for weight, v in zip(self.weights, x))
        size = range(len(counts))

        def best_move(moves):
            best = None
            for adds, drop in moves:
                if drop is not None and not counts[drop]:
                    continue
                gain = sum(self.weights[j] for j in adds) - (self.weights[drop] if drop is not None else 0)
                if gain <= 0 or (best and gain <= best[0]):
                    continue
                for j in adds:
                    counts[j] += 1
                if drop is not None:
                    counts[drop] -= 1
                if self.fits(counts, gold_runs, wood_runs):
                    best = (gain, adds, drop)
                for j in adds:
                    counts[j] -= 1
                if drop is not None:
                    counts[drop] += 1
            return best

        singles = [((j,), None) for j in size] + [((up,), j) for j, up in enumerate(self.step) if up is not None]
        trades = [((add,), drop) for drop in size for add in size if add != drop]
        pairs = [((a, b), drop) for drop in size for a in size for b in range(a, len(counts)) if drop not in (a, b)]
        while True:
            move = best_move(singles) or best_move(trades)
            if move is None:
                room = ceiling - sum(weight * count for weight, count in zip(self.weights, counts))
                move = best_move(pairs) if room >= min(self.weights, default=1) else None
            if move is None:
                return counts
            for j in move[1]:
                counts[j] += 1
            if move[2] is not None:
                counts[move[2]] -= 1

    def solve(self):
        """Whole items and whole runs: (score, counts, gold runs, wood runs, powder of the continuous optimum).

        The runs come from the continuous optimum, each rounded down and up; every such pair is completed
        to whole items and the best one kept.
        """
        x, gold_runs, wood_runs = self.lp()
        bound = sum(POWDER_BY_LEVEL[level] * v for (_, level), v in zip(self.items, x))
        if not self.hunts:
            spots = [(0, 0, x)]
        else:
            spots = [(g, w, None) for g in {int(gold_runs), -int(-gold_runs // 1)}
                     for w in {int(wood_runs), -int(-wood_runs // 1)} if g + w <= self.runs]
        best = None
        for g, w, known in spots:
            counts = self.whole(g, w, known)
            score = sum(weight * count for weight, count in zip(self.weights, counts)) - W_RUN * (g + w)
            if best is None or score > best[0]:
                best = (score, counts, g, w)
        return best + (bound,)


def _capacity(recipes, avail):
    """Items the materials allow, three-tonic items first: {"three": n, "five": n}."""
    items = [(recipe, 1) for recipe in recipes]
    weights = [W_LATER if recipe.tonic == 3 else 1 for recipe in recipes]
    counts = _Table(items, weights, [], avail, AMPLE, AMPLE, 0, False).whole(0, 0)
    return {group: sum(count for recipe, count in zip(recipes, counts) if recipe.tonic == tonic)
            for group, tonic in (("three", 3), ("five", 5))}


def _column_sets(mode, level, recipes):
    """The (recipe, level) columns each candidate table may use; the best candidate is the plan.

    conserve +5 is two or three tables because five-tonic items come only after every three-tonic item is
    made: three-tonic items alone at +3 to +5; all items at +5 without wood-based five-tonic recipes; all
    items at +5 with those. Inside each table more powder never means fewer three-tonic items, so the
    rule holds without being a constraint. Mixing the last two would let a ring take the wood of a staff
    while gloves take its leather, which costs more per grain than the mode allows. So a five-tonic recipe
    shares the ring's table only when no three-tonic recipe pairs wood with one of its materials. With
    staff and robe both planned none does, and nothing is lost: wood left over next to leather or cloth
    would have made another staff or robe first.
    """
    three = [recipe for recipe in recipes if recipe.tonic == 3]
    five = [recipe for recipe in recipes if recipe.tonic == 5]
    if mode == "deep":
        return [[(recipe, level) for recipe in three + five]]
    sets = [[(recipe, lv) for recipe in three for lv in range(3, level + 1)]]
    if level == 5:
        beside_wood = {m for recipe in three if recipe.materials[WOOD] for m, n in enumerate(recipe.materials) if n}
        plain = [recipe for recipe in five if not recipe.materials[WOOD]]
        wooded = [recipe for recipe in five if recipe.materials[WOOD]
                  or not any(n and m in beside_wood for m, n in enumerate(recipe.materials))]
        for part in (plain, wooded if len(plain) < len(five) else []):
            if part:
                sets.append([(recipe, 5) for recipe in three + part])
    return sets


def _rows(group, level_counts, per_recipe):
    """Recipe x level rows; the higher levels fill recipes in order so that batches stay few."""
    rows, remaining = [], dict(per_recipe)
    for level in sorted((lv for lv, n in level_counts.items() if n), reverse=True):
        need = level_counts[level]
        for key, have in remaining.items():
            n = min(need, have)
            if n:
                rows.append({"recipe": key, "name": RECIPE_BY_KEY[key].name, "group": group,
                             "level": level, "count": n})
                remaining[key] -= n
                need -= n
    return rows


def _plan(req):
    stock, reserve, price, farm = req["stock"], req["reserve"], req["tonic_price"], req["farm"]
    mode, level = req["mode"], req["level"]
    avail = {m: max(0, stock[m] - reserve[m]) for m in MATERIALS}
    cash = max(0, stock["gold"] - reserve["gold"])
    free = max(0, stock["tonic"] - reserve["tonic"])
    runs = max(0, stock["rice"] - reserve["rice"]) // farm["rice_per_run"] if farm else 0
    recipes = [RECIPE_BY_KEY[key] for key in req["recipes"] if req["allow_five"] or RECIPE_BY_KEY[key].tonic == 3]
    best, bound = None, 0
    for items in _column_sets(mode, level, recipes):
        weights = [W_POWDER * POWDER_BY_LEVEL[lv] - W_COST * (GOLD_BY_LEVEL[lv] + price * recipe.tonic)
                   for recipe, lv in items]
        found = _Table(items, weights, recipes, avail, cash, free, price, req["buy_tonic"], runs, farm).solve()
        bound = max(bound, found[4])
        if best is None or found[0] > best[1][0]:
            best = (items, found)
    items, (_, counts, gold_runs, wood_runs, _) = best
    if farm:
        cash += gold_runs * farm["gold"]
        avail[MATERIALS[WOOD]] += wood_runs * farm["wood"]
    levels = {"three": {}, "five": {}}
    per_recipe = {"three": {}, "five": {}}
    for (recipe, lv), count in zip(items, counts):
        if count:
            group = "three" if recipe.tonic == 3 else "five"
            levels[group][lv] = levels[group].get(lv, 0) + count
            per_recipe[group][recipe.key] = per_recipe[group].get(recipe.key, 0) + count
    made_three = levels["three"]
    while mode == "conserve" and len(made_three) > 1 and max(made_three) - min(made_three) > 1:
        # Rounding can leave three levels. One item up from the lowest and one down from the highest is
        # the same powder for no more gold, so the plan keeps at most two adjacent levels.
        low, high = min(made_three), max(made_three)
        moved = min(made_three[low], made_three[high])
        for lv, change in ((low, -moved), (high, -moved), (low + 1, moved), (high - 1, moved)):
            made_three[lv] = made_three.get(lv, 0) + change
        levels["three"] = made_three = {lv: n for lv, n in made_three.items() if n}
    rows = _rows("three", levels["three"], per_recipe["three"]) + _rows("five", levels["five"], per_recipe["five"])
    used_materials = dict.fromkeys(MATERIALS, 0)
    used = 0
    for row in rows:
        recipe = RECIPE_BY_KEY[row["recipe"]]
        used += recipe.tonic * row["count"]
        for material, each in zip(MATERIALS, recipe.materials):
            used_materials[material] += each * row["count"]
    powder = sum(POWDER_BY_LEVEL[row["level"]] * row["count"] for row in rows)
    upgrade = sum(GOLD_BY_LEVEL[row["level"]] * row["count"] for row in rows)
    bought = max(0, used - free)
    spent = upgrade + bought * price
    if spent > cash or (bought and not req["buy_tonic"]) or any(used_materials[m] > avail[m] for m in MATERIALS):
        raise RuntimeError("internal error: plan failed integer accounting")
    made = {group: sum(levels[group].values()) for group in ("three", "five")}
    slots = _capacity(recipes, avail)
    left = _capacity(recipes, {m: avail[m] - used_materials[m] for m in MATERIALS})
    # What still could be done inside this mode: unmade items it would make, or upgrades below its level.
    wanted = left["three"] + (left["five"] if mode == "deep" or level == 5 else 0)
    shallow = mode == "conserve" and any(lv < level for lv in levels["three"])
    if wanted or shallow:
        need = 0 if shallow else (3 if left["three"] else 5)
        dry = not req["buy_tonic"] and free - used < need
        reason = "tonic" if dry and cash - spent >= GOLD_BY_LEVEL[level if mode == "deep" else 3] else "cash"
    else:
        reason = "level" if mode == "conserve" and level == 4 and left["five"] else "materials"
    plan = {
        "mode": mode, "level": level, "powder": powder, "equipment_count": sum(made.values()),
        "levels": {group: [{"level": lv, "count": n} for lv, n in sorted(levels[group].items(), reverse=True) if n]
                   for group in ("three", "five")},
        "rows": rows,
        "batches": [dict(row, count=min(BATCH_MAX, row["count"] - start))
                    for row in rows for start in range(0, row["count"], BATCH_MAX)],
        "tonic": {"used": used, "from_stock": min(used, free), "purchased": bought, "price": price},
        "gold": {"cash": cash, "upgrade": upgrade, "tonic": bought * price, "spent": spent, "cash_left": cash - spent},
        "cost_per_powder": round((upgrade + used * price) / powder, 2) if powder else None,
        "powder_bound": int(bound),
        "slots": slots, "left": left,
        "stopped_by": reason,
        "materials_used": used_materials,
        "remaining": {m: stock[m] + (wood_runs * farm["wood"] if farm and m == MATERIALS[WOOD] else 0)
                      - used_materials[m] for m in MATERIALS},
    }
    plan["remaining"].update(gold=stock["gold"] + (gold_runs * farm["gold"] if farm else 0) - spent,
                             tonic=stock["tonic"] - min(used, free))
    if farm:
        rice = (gold_runs + wood_runs) * farm["rice_per_run"]
        plan["farm"] = {"gold_runs": gold_runs, "wood_runs": wood_runs, "rice": rice,
                        "gold": gold_runs * farm["gold"], "wood": wood_runs * farm["wood"]}
        plan["remaining"]["rice"] = stock["rice"] - rice
    return plan


def _hints(plan):
    """Mode/level nudges shown next to a result (codes; the UI words them)."""
    mode, level, left, cash_left = plan["mode"], plan["level"], plan["left"], plan["gold"]["cash_left"]
    hints = []
    if plan["stopped_by"] in ("materials", "level") and level < 9 and cash_left >= STEP_GOLD[level]:
        if mode == "conserve" and level == 5:
            hints.append({"code": "try_deep", "mode": "deep", "level": DEFAULT_LEVEL["deep"]})
        else:
            hints.append({"code": "raise_level", "mode": mode, "level": level + 1})
    if mode == "deep" and plan["stopped_by"] in ("cash", "tonic") and left["three"] + left["five"]:
        hints.append({"code": "rest_next_time", "items": left["three"] + left["five"]})
        if level > MODE_LEVELS["deep"][0]:
            hints.append({"code": "lower_level", "mode": mode, "level": level - 1})
    return hints


def build_powder_plan(request):
    """Plan one powder run in the requested mode, with every level of that mode side by side.

    With farm given, stored rice above its reserve may become hunting runs (gold or wood); the plan's cash
    and wood already include them, and plan.farm says how many runs of each.
    """
    req = validate_request(request)
    plan = _plan(req)
    compare = []
    for level in MODE_LEVELS[req["mode"]]:
        other = plan if level == req["level"] else _plan(dict(req, level=level))
        compare.append({"level": level, "powder": other["powder"], "gold_spent": other["gold"]["spent"],
                        "tonic_purchased": other["tonic"]["purchased"], "left": other["left"],
                        "cost_per_powder": other["cost_per_powder"], "farm": other.get("farm")})
    return {
        "schema_version": SCHEMA_VERSION, "model_version": MODEL_VERSION, "request": req,
        "estimate_only": True, "plan": plan, "compare": compare, "hints": _hints(plan),
        "assumptions": list(ASSUMPTIONS),
    }


def recommend(request, weekly_gold, weekly_materials):
    """Suggest a mode and level from what the account gains per week.

    weekly_gold is net of tonics bought for other uses; weekly_materials counts new materials.
    The surplus ratio is weekly gold over the cash that a week of new materials needs at +5;
    weeks_to_clear is how long the current backlog takes at each level (None: never).
    """
    req = validate_request(request, need_mode=False)
    gold = _count(weekly_gold, "weekly_gold")
    if not isinstance(weekly_materials, dict) or set(weekly_materials) != set(MATERIALS):
        raise ValueError(f"weekly_materials must contain exactly {', '.join(MATERIALS)}")
    weekly = {m: _count(weekly_materials[m], f"weekly_materials.{m}") for m in MATERIALS}
    stock, reserve, price = req["stock"], req["reserve"], req["tonic_price"]
    recipes = [RECIPE_BY_KEY[key] for key in req["recipes"] if req["allow_five"] or RECIPE_BY_KEY[key].tonic == 3]
    slots = _capacity(recipes, {m: max(0, stock[m] - reserve[m]) for m in MATERIALS})
    weekly_slots = _capacity(recipes, weekly)
    n3, n5, w3, w5 = slots["three"], slots["five"], weekly_slots["three"], weekly_slots["five"]
    cash = max(0, stock["gold"] - reserve["gold"])
    free = max(0, stock["tonic"] - reserve["tonic"])

    def backlog(level):
        return (n3 + n5) * GOLD_BY_LEVEL[level] + price * max(0, 3 * n3 + 5 * n5 - free)

    def per_week(level):
        return w3 * (3 * price + GOLD_BY_LEVEL[level]) + w5 * (5 * price + GOLD_BY_LEVEL[level])

    weeks = {}
    for level in range(5, 10):
        need, spare = max(0, backlog(level) - cash), gold - per_week(level)
        weeks[str(level)] = 0 if not need else (round(need / spare, 1) if spare > 0 else None)
    ratio = gold / per_week(5) if per_week(5) else None
    # No gold coming in means gold is short whatever the materials do. With no new materials but some gold
    # (ratio None), materials are what runs out, so deep applies.
    if gold <= 0 or (ratio is not None and ratio < ADVICE_CONSERVE_BELOW):
        suggest = {"mode": "conserve", "level": 4}
    elif ratio is not None and ratio < ADVICE_DEEP_FROM:
        suggest = {"mode": "conserve", "level": 5}
    else:
        fits = [lv for lv in MODE_LEVELS["deep"] if weeks[str(lv)] is not None and weeks[str(lv)] <= ADVICE_WEEKS]
        suggest = {"mode": "deep", "level": max(fits) if fits else MODE_LEVELS["deep"][0]}
    return {
        "surplus_ratio": None if ratio is None else round(ratio, 2), "weeks_to_clear": weeks, "suggest": suggest,
        "thresholds": {"conserve_below": ADVICE_CONSERVE_BELOW, "deep_from": ADVICE_DEEP_FROM,
                       "weeks": ADVICE_WEEKS},
        "slots": slots, "weekly_slots": weekly_slots,
    }
