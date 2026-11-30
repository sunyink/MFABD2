"""Powder plans for N equipment: two modes over one cost ladder. Nothing here touches the game.

Cash is gold above its reserve. Tonics in stock above their reserve are used first; the rest are
bought at the tonic price. Materials only limit how many items can be made ("slots"): a
three-tonic item takes 3 iron or 3 wood, five-tonic items pair peat, cloth and leather 4 + 4.

conserve  For accounts short of gold: spread wide, cheapest powder first. New three-tonic items
          to +3, then +4, then +5, then new five-tonic items to +5, never past the chosen level
          (+4 stops after the +4 step and leaves five-tonic items alone).
deep      For accounts whose gold keeps piling up: every item goes straight to the chosen level,
          three-tonic items first. Material that cash cannot cover is left for the next run
          rather than made shallow, since a decomposed item cannot be upgraded later.

Each step takes as many units as cash allows; a step not taken in full ends the plan.
"""

from copy import deepcopy

from .equip_data import (
    BATCH_MAX, DEFAULT_LEVEL, DEFAULT_RESERVE, FIVE_TONIC, GOLD_BY_LEVEL, GOLD_PER_RUN, MATERIALS, MODE_LEVELS,
    MODEL_VERSION, POWDER_BY_LEVEL, RECIPE_BY_KEY, RESOURCES, RICE_PER_RUN, STEP_GOLD, THREE_TONIC, TONIC_PRICE,
    WOOD_PER_RUN,
)

SCHEMA_VERSION = 3
COUNT_KEYS = MATERIALS + RESOURCES
ASSUMPTIONS = ("tonic_buyable_without_limit", "auto_decompose_fixed_upgrade_price",
               "five_tonic_recipes_unlocked_unless_disabled")
# Advice thresholds: proposals from 2026-11-29, not yet confirmed.
ADVICE_CONSERVE_BELOW = 1       # surplus ratio below this: conserve +4
ADVICE_DEEP_FROM = 2            # from this on: deep; in between: conserve +5
ADVICE_WEEKS = 26               # deep: the deepest level whose backlog clears within this many weeks
GROUPS = {"three": (THREE_TONIC, 3), "five": (FIVE_TONIC, 5)}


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


def validate_request(request, *, need_mode=True):
    """Return a normalised copy. Unknown, missing, fractional or abbreviated counts are rejected."""
    if not isinstance(request, dict):
        raise ValueError("request must be an object")
    allowed = {"schema_version", "stock", "reserve", "mode", "level", "tonic_price", "buy_tonic", "allow_five",
               "farm"}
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
        "farm": _farm(request.get("farm"), stock),
    })


def _clamp(value, low, high):
    return max(low, min(high, value))


def _slots(available, allow_five):
    """Items the materials allow, per recipe.

    Side materials of three-tonic items come out of the bigger pile so that the leftover peat,
    cloth and leather pair up for as many five-tonic items as possible.
    """
    leather, cloth, peat, wood, iron = (available[m] for m in MATERIALS)
    by_iron, by_wood = iron // 3, wood // 3
    sword = min(_clamp((peat - leather + 3 * by_iron) // 6, 0, by_iron), peat // 3)
    armor = min(by_iron - sword, leather // 3)
    peat, leather = peat - 3 * sword, leather - 3 * armor
    robe = min(_clamp((cloth - leather + 3 * by_wood) // 6, 0, by_wood), cloth // 3)
    staff = min(by_wood - robe, leather // 3)
    cloth, leather = cloth - 3 * robe, leather - 3 * staff
    three = dict(zip(THREE_TONIC, (sword, armor, robe, staff)))
    five = dict.fromkeys(FIVE_TONIC, 0)
    if allow_five:
        p, c, lt = peat // 4, cloth // 4, leather // 4
        total, top = p + c + lt, max(p, c, lt)
        # gloves: leather + peat, circlet: leather + cloth, necklace: peat + cloth
        if top < total - top:
            pairs = [(lt + p - c) // 2, (lt + c - p) // 2, (p + c - lt) // 2]
            spare = [lt - pairs[0] - pairs[1], p - pairs[0] - pairs[2], c - pairs[1] - pairs[2]]
            # Rounding the three halves down can lose one item of total // 2; give it to a pair with spare on both sides.
            for k, (a, b) in enumerate(((0, 1), (0, 2), (1, 2))):
                if sum(pairs) < total // 2 and spare[a] and spare[b]:
                    pairs[k] += 1
                    spare[a] -= 1
                    spare[b] -= 1
        elif top == p:                  # the biggest pile pairs with all of the other two
            pairs = (lt, 0, c)
        elif top == lt:
            pairs = (p, c, 0)
        else:
            pairs = (0, lt, p)
        five = dict(zip(FIVE_TONIC, pairs))
    return three, five


def _rungs(mode, level, n3, n5):
    """(group, units, gold each, tonics each, from level, to level); from level 0 means a new item."""
    if mode == "deep":
        return [("three", n3, GOLD_BY_LEVEL[level], 3, 0, level), ("five", n5, GOLD_BY_LEVEL[level], 5, 0, level)]
    rungs = [("three", n3, GOLD_BY_LEVEL[3], 3, 0, 3)]
    rungs += [("three", n3, STEP_GOLD[to - 1], 0, to - 1, to) for to in range(4, level + 1)]
    if level == 5:
        rungs.append(("five", n5, GOLD_BY_LEVEL[5], 5, 0, 5))
    return rungs


def _largest(limit, fits):
    """Largest k in [0, limit] with fits(k), for fits monotone decreasing."""
    low, high = 0, limit
    while low < high:
        mid = (low + high + 1) // 2
        if fits(mid):
            low = mid
        else:
            high = mid - 1
    return low


def _climb(rungs, cash, free, price, buy):
    """Walk the ladder; return per-group {level: items}, tonics used, cash spent and why it stopped."""
    levels = {"three": {}, "five": {}}
    used = spent = 0

    def cost(k, gold_each, tonic_each):
        bought = max(0, used + k * tonic_each - free) - max(0, used - free)
        return k * gold_each + price * bought

    for group, units, gold_each, tonic_each, start, end in rungs:
        limit = units if buy or not tonic_each else min(units, max(0, free - used) // tonic_each)
        k = _largest(limit, lambda n: cost(n, gold_each, tonic_each) <= cash - spent)
        spent += cost(k, gold_each, tonic_each)
        used += k * tonic_each
        if start:
            levels[group][start] -= k
        levels[group][end] = levels[group].get(end, 0) + k
        if k < units:
            return levels, used, spent, "tonic" if k == limit and gold_each <= cash - spent else "cash"
    return levels, used, spent, "done"


def _spread(slots, made):
    """Share `made` items over recipes in proportion to their slots; leftovers fill in recipe order."""
    total = sum(slots.values())
    take = {key: count * made // total if total else 0 for key, count in slots.items()}
    left = made - sum(take.values())
    for key, count in slots.items():
        extra = min(left, count - take[key])
        take[key] += extra
        left -= extra
    return take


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
    stock, reserve, price = req["stock"], req["reserve"], req["tonic_price"]
    available = {m: max(0, stock[m] - reserve[m]) for m in MATERIALS}
    cash = max(0, stock["gold"] - reserve["gold"])
    free = max(0, stock["tonic"] - reserve["tonic"])
    slots = dict(zip(("three", "five"), _slots(available, req["allow_five"])))
    n3, n5 = (sum(slots[g].values()) for g in ("three", "five"))
    levels, used, spent, reason = _climb(_rungs(req["mode"], req["level"], n3, n5), cash, free, price,
                                         req["buy_tonic"])
    rows = []
    for group in ("three", "five"):
        made = sum(levels[group].values())
        rows += _rows(group, levels[group], _spread(slots[group], made))
    used_materials = dict.fromkeys(MATERIALS, 0)
    for row in rows:
        for material, each in zip(MATERIALS, RECIPE_BY_KEY[row["recipe"]].materials):
            used_materials[material] += each * row["count"]
    powder = sum(POWDER_BY_LEVEL[row["level"]] * row["count"] for row in rows)
    upgrade = sum(GOLD_BY_LEVEL[row["level"]] * row["count"] for row in rows)
    bought = max(0, used - free)
    made = {group: sum(levels[group].values()) for group in ("three", "five")}
    if reason == "done":
        reason = "level" if req["mode"] == "conserve" and req["level"] == 4 and n5 else "materials"
    if upgrade + bought * price != spent or any(used_materials[m] > available[m] for m in MATERIALS):
        raise RuntimeError("internal error: plan failed integer accounting")
    remaining = {m: stock[m] - used_materials[m] for m in MATERIALS}
    remaining.update(gold=stock["gold"] - spent, tonic=stock["tonic"] - min(used, free))
    return {
        "mode": req["mode"], "level": req["level"], "powder": powder, "equipment_count": sum(made.values()),
        "levels": {group: [{"level": lv, "count": n} for lv, n in sorted(levels[group].items(), reverse=True) if n]
                   for group in ("three", "five")},
        "rows": rows,
        "batches": [dict(row, count=min(BATCH_MAX, row["count"] - start))
                    for row in rows for start in range(0, row["count"], BATCH_MAX)],
        "tonic": {"used": used, "from_stock": min(used, free), "purchased": bought, "price": price},
        "gold": {"cash": cash, "upgrade": upgrade, "tonic": bought * price, "spent": spent, "cash_left": cash - spent},
        "cost_per_powder": round((upgrade + used * price) / powder, 2) if powder else None,
        "slots": {"three": n3, "five": n5},
        "left": {"three": n3 - made["three"], "five": n5 - made["five"]},
        "stopped_by": reason,
        "materials_used": used_materials, "remaining": remaining,
    }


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


def _farmed(req, gold_runs, wood_runs):
    """The request as if the hunting runs were already done."""
    farm, stock = req["farm"], req["stock"]
    return dict(req, stock=dict(stock, gold=stock["gold"] + gold_runs * farm["gold"],
                                wood=stock["wood"] + wood_runs * farm["wood"]))


def _powder(req):
    """Powder only: the ladder without building rows, for scanning hunting splits."""
    stock, reserve = req["stock"], req["reserve"]
    available = {m: max(0, stock[m] - reserve[m]) for m in MATERIALS}
    n3, n5 = (sum(group.values()) for group in _slots(available, req["allow_five"]))
    levels = _climb(_rungs(req["mode"], req["level"], n3, n5), max(0, stock["gold"] - reserve["gold"]),
                    max(0, stock["tonic"] - reserve["tonic"]), req["tonic_price"], req["buy_tonic"])[0]
    return sum(POWDER_BY_LEVEL[level] * n for group in levels.values() for level, n in group.items())


def _runs(req):
    """Gold and wood runs for the most powder, then the fewest runs (rice) that still reach it.

    Gold only adds cash, so for a fixed number of wood runs powder never drops as gold runs grow: the best
    split spends the rest of the budget on gold, and the fewest gold runs reaching it come by bisection.
    Wood is not monotone (robes and staffs take the cloth and leather five-tonic pairs need), so every wood
    count is scored. Each score is the closed-form ladder, about 30 µs.
    """
    farm = req["farm"]
    if not farm:
        return 0, 0
    budget = max(0, req["stock"]["rice"] - req["reserve"]["rice"]) // farm["rice_per_run"]
    gold_ok, wood_ok = farm["gold"] > 0, farm["wood"] > 0

    def score(gold_runs, wood_runs):
        return _powder(_farmed(req, gold_runs, wood_runs))

    tops = [(score(budget - w if gold_ok else 0, w), w) for w in (range(budget + 1) if wood_ok else [0])]
    best = max(powder for powder, _ in tops)
    options = []
    for powder, wood_runs in tops:
        if powder < best:
            continue
        low, high = 0, budget - wood_runs if gold_ok else 0
        while low < high:                       # fewest gold runs that still reach the best powder
            mid = (low + high) // 2
            if score(mid, wood_runs) >= best:
                high = mid
            else:
                low = mid + 1
        options.append((low + wood_runs, low, wood_runs))
    _, gold_runs, wood_runs = min(options)      # fewest runs, then fewest gold runs
    return gold_runs, wood_runs


def _plan_farmed(req):
    """_plan with the hunting runs folded into stock; the runs and rice are reported under plan.farm."""
    gold_runs, wood_runs = _runs(req)
    plan = _plan(_farmed(req, gold_runs, wood_runs) if req["farm"] else req)
    farm = req["farm"]
    if farm:
        rice = (gold_runs + wood_runs) * farm["rice_per_run"]
        plan["farm"] = {"gold_runs": gold_runs, "wood_runs": wood_runs, "rice": rice,
                        "gold": gold_runs * farm["gold"], "wood": wood_runs * farm["wood"]}
        plan["remaining"]["rice"] = req["stock"]["rice"] - rice
    return plan


def build_powder_plan(request):
    """Plan one powder run in the requested mode, with every level of that mode side by side.

    With farm given, stored rice above its reserve may become hunting runs (gold or wood); the plan's cash
    and wood already include them, and plan.farm says how many runs of each.
    """
    req = validate_request(request)
    plan = _plan_farmed(req)
    compare = []
    for level in MODE_LEVELS[req["mode"]]:
        other = plan if level == req["level"] else _plan_farmed(dict(req, level=level))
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
    n3, n5 = (sum(group.values()) for group in _slots(
        {m: max(0, stock[m] - reserve[m]) for m in MATERIALS}, req["allow_five"]))
    w3, w5 = (sum(group.values()) for group in _slots(weekly, req["allow_five"]))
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
    if ratio is not None and ratio < ADVICE_CONSERVE_BELOW:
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
        "slots": {"three": n3, "five": n5}, "weekly_slots": {"three": w3, "five": w5},
    }
