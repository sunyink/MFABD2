"""Pure N-equipment powder planner; no inventory writes or game actions.

The versioned request carries inventory facts plus optional user limits. One
model chooses recipes, hunting runs, tonic purchase and a mixed upgrade split
(at most two adjacent levels). Every returned plan is re-accounted with integer
quantities and whole hunting runs.
"""

from copy import deepcopy
from dataclasses import dataclass

from .equip_data import (
    FARMABLE_MATERIALS, GOLD_BY_LEVEL, GOLD_PER_RUN, MATERIALS, MATERIALS_PER_RUN, MAX_LEVEL,
    MODEL_VERSION, POWDER_BY_LEVEL, RECIPES, RESOURCES, RICE_PER_RUN, STEP_GOLD, TONIC_PRICE,
)
from .equip_solver import SearchBudget, branch_integral

SCHEMA_VERSION = 2
LIMIT_KEYS = ("rice", "gold", "tonic", "equipment")
FARM_TARGETS = ("gold",) + FARMABLE_MATERIALS
# Hunting splits promising at most this much more powder are not explored (their bound is still
# reported): leaf rounding itself can trail by about one +9 item, so finer search buys nothing.
SEARCH_TOLERANCE = POWDER_BY_LEVEL[-1]
ASSUMPTIONS = ("reference_hunting_yields", "tonic_unit_price_45", "deterministic_upgrade_cost",
               "all_listed_recipes_unlocked_unless_restricted")


def _count(value, label):
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a known nonnegative integer")
    return value


def _object(request, key, allowed, required):
    value = request.get(key) or {}
    if not isinstance(value, dict):
        raise ValueError(f"{key} must be an object")
    keys = set(value)
    if keys - set(allowed) or (required and keys != set(allowed)):
        raise ValueError(f"{key} must contain {'exactly' if required else 'only'} {', '.join(allowed)}")
    return value


def validate_request(request):
    """Return a normalised copy. Unknown, missing, fractional or abbreviated counts are rejected."""
    if not isinstance(request, dict):
        raise ValueError("request must be an object")
    allowed = {"schema_version", "stock", "limits", "reserve", "buy_tonic", "target_level", "recipes"}
    if "schema_version" not in request or "stock" not in request or request.keys() - allowed:
        raise ValueError("request has missing or unknown fields")
    if type(request["schema_version"]) is not int or request["schema_version"] != SCHEMA_VERSION:
        raise ValueError(f"schema_version must be {SCHEMA_VERSION}")
    stock = _object(request, "stock", MATERIALS + RESOURCES, True)
    limits = _object(request, "limits", LIMIT_KEYS, False)
    reserve = _object(request, "reserve", MATERIALS, False)
    normal = {
        "schema_version": SCHEMA_VERSION,
        "stock": {key: _count(stock[key], f"stock.{key}") for key in MATERIALS + RESOURCES},
        "limits": {key: None if limits.get(key) is None else _count(limits[key], f"limits.{key}")
                   for key in LIMIT_KEYS},
        "reserve": {key: _count(reserve.get(key, 0), f"reserve.{key}") for key in MATERIALS},
        "buy_tonic": request.get("buy_tonic", True),
        "target_level": request.get("target_level"),
        "recipes": request.get("recipes"),
    }
    if type(normal["buy_tonic"]) is not bool:
        raise ValueError("buy_tonic must be true or false")
    level = normal["target_level"]
    if level is not None and (type(level) is not int or not 0 <= level <= MAX_LEVEL):
        raise ValueError(f"target_level must be null or an integer from 0 through {MAX_LEVEL}")
    keys = normal["recipes"]
    if keys is not None:
        known = {recipe.key for recipe in RECIPES}
        if (not isinstance(keys, list) or any(type(k) is not str or k not in known for k in keys)
                or len(set(keys)) != len(keys)):
            raise ValueError("recipes must be null or a list of distinct recipe keys")
        normal["recipes"] = list(keys)
    return deepcopy(normal)


@dataclass(frozen=True)
class _Budget:
    """What the plan may spend: stock above reserves, capped by user limits."""
    stock: dict
    available: tuple    # per MATERIALS, above reserve
    runs: int
    gold: int
    tonic: int
    buy_tonic: bool
    equipment: int | None
    level: int | None
    recipes: tuple      # indices into RECIPES


def _capped(stock, limit):
    return stock if limit is None else min(stock, limit)


def _usable(allowed):
    """Drop recipes another allowed recipe matches or beats on every cost; powder is identical."""
    indices = [i for i, recipe in enumerate(RECIPES) if allowed is None or recipe.key in allowed]

    def covers(a, b):
        return (all(x <= y for x, y in zip(a.materials, b.materials)) and a.tonic <= b.tonic)

    kept = []
    for i in indices:
        if any(covers(RECIPES[j], RECIPES[i]) and (j < i or not covers(RECIPES[i], RECIPES[j]))
               for j in indices if j != i):
            continue
        kept.append(i)
    return tuple(kept)


def _budget(request):
    stock, limits = request["stock"], request["limits"]
    return _Budget(
        stock=stock,
        available=tuple(max(0, stock[m] - request["reserve"][m]) for m in MATERIALS),
        runs=_capped(stock["rice"], limits["rice"]) // RICE_PER_RUN,
        gold=_capped(stock["gold"], limits["gold"]),
        tonic=_capped(stock["tonic"], limits["tonic"]),
        buy_tonic=request["buy_tonic"],
        equipment=limits["equipment"],
        level=request["target_level"],
        recipes=_usable(request["recipes"]),
    )


def _steps(count, gold):
    """Most upgrade steps `gold` buys across `count` items, cheapest (lowest level) first."""
    steps = 0
    for cost in STEP_GOLD:
        if gold < count * cost:
            return steps + gold // cost
        gold -= count * cost
        steps += count
    return steps


@dataclass
class _Model:
    matrix: list
    caps: list
    objective: list
    farm: dict          # FARM_TARGETS name -> variable index


def _model(budget):
    recipes = [RECIPES[i] for i in budget.recipes]
    n = len(recipes)
    farm = {name: n + k for k, name in enumerate(FARM_TARGETS)} if budget.runs else {}
    buy = n + len(farm) if budget.buy_tonic else None
    steps = n + len(farm) + (buy is not None) if budget.level is None else None
    size = n + len(farm) + (buy is not None) + (steps is not None)
    matrix, caps = [], []

    def row(entries, cap):
        coefficients = [0] * size
        for index, value in entries:
            coefficients[index] += value
        matrix.append(coefficients)
        caps.append(cap)

    items = [(i, 1) for i in range(n)]
    for j, name in enumerate(MATERIALS):
        entries = [(i, recipe.materials[j]) for i, recipe in enumerate(recipes)]
        if name in farm:
            entries.append((farm[name], -MATERIALS_PER_RUN))
        row(entries, budget.available[j])
    if farm:
        row([(index, 1) for index in farm.values()], budget.runs)
    tonic = [(i, recipe.tonic) for i, recipe in enumerate(recipes)]
    row(tonic + ([(buy, -1)] if buy is not None else []), budget.tonic)
    extra = ([(buy, TONIC_PRICE)] if buy is not None else []) + (
        [(farm["gold"], -GOLD_PER_RUN)] if farm else [])
    if steps is None:
        row([(i, GOLD_BY_LEVEL[budget.level]) for i in range(n)] + extra, budget.gold)
        objective = [POWDER_BY_LEVEL[budget.level]] * n + [0] * (size - n)
    else:
        # Cheapest-steps upgrade cost is convex in (items, steps); one row per linear piece.
        for k, cost in enumerate(STEP_GOLD):
            row([(i, GOLD_BY_LEVEL[k] - k * cost) for i in range(n)] + [(steps, cost)] + extra, budget.gold)
        row([(i, -MAX_LEVEL) for i in range(n)] + [(steps, 1)], 0)
        objective = [POWDER_BY_LEVEL[0]] * n + [0] * (size - n)
        objective[steps] = 1
    if budget.equipment is not None:
        row(items, budget.equipment)
    return _Model(matrix, caps, objective, farm)


def _ceil_div(value, unit):
    return -(-value // unit) if value > 0 else 0


def _account(budget, counts):
    """Integer accounting of a recipe vector over budget.recipes, or None if it cannot be paid for.

    Runs are derived, not chosen: the fewest whole hunts covering each material
    shortfall, then the fewest gold hunts that reach the best powder.
    """
    recipes = [RECIPES[i] for i in budget.recipes]
    usage = [sum(r.materials[j] * c for r, c in zip(recipes, counts)) for j in range(len(MATERIALS))]
    runs = dict.fromkeys(FARM_TARGETS, 0)
    for j, name in enumerate(MATERIALS):
        short = usage[j] - budget.available[j]
        if short > 0:
            if name not in runs:
                return None
            runs[name] = _ceil_div(short, MATERIALS_PER_RUN)
    spare = budget.runs - sum(runs.values())
    count = sum(counts)
    if spare < 0 or (budget.equipment is not None and count > budget.equipment):
        return None
    tonic_used = sum(r.tonic * c for r, c in zip(recipes, counts))
    purchased = max(0, tonic_used - budget.tonic)
    if purchased and not budget.buy_tonic:
        return None
    base = budget.gold - purchased * TONIC_PRICE
    if budget.level is not None:
        upgrade = count * GOLD_BY_LEVEL[budget.level]
        runs["gold"] = _ceil_div(upgrade - base, GOLD_PER_RUN)
        if runs["gold"] > spare:
            return None
        levels = {budget.level: count} if count else {}
    else:
        low = _ceil_div(-base, GOLD_PER_RUN)
        if low > spare:
            return None
        best = _steps(count, base + spare * GOLD_PER_RUN)
        high = spare
        while low < high:   # fewest gold hunts that still buy every one of those steps
            middle = (low + high) // 2
            if _steps(count, base + middle * GOLD_PER_RUN) >= best:
                high = middle
            else:
                low = middle + 1
        runs["gold"] = low
        top, extra = divmod(best, count) if count else (0, 0)
        levels = {level: number for level, number in ((top + 1, extra), (top, count - extra)) if number}
        upgrade = sum(GOLD_BY_LEVEL[level] * number for level, number in levels.items())
    farmed = runs["gold"] * GOLD_PER_RUN
    spent = upgrade + purchased * TONIC_PRICE
    stock = budget.stock
    return {
        "powder": sum(POWDER_BY_LEVEL[level] * number for level, number in levels.items()),
        "equipment_count": count,
        "levels": [{"level": level, "count": levels[level]} for level in sorted(levels, reverse=True)],
        "recipes": {recipe.key: 0 for recipe in RECIPES} | {r.key: c for r, c in zip(recipes, counts)},
        "farm_runs": runs,
        "rice_used": RICE_PER_RUN * sum(runs.values()),
        "tonic": {"used": tonic_used, "purchased": purchased},
        "gold": {"upgrade": upgrade, "tonic": purchased * TONIC_PRICE, "spent": spent, "farmed": farmed},
        "materials_used": dict(zip(MATERIALS, usage)),
        "remaining": {
            **{name: stock[name] + runs.get(name, 0) * MATERIALS_PER_RUN - usage[j]
               for j, name in enumerate(MATERIALS)},
            "rice": stock["rice"] - RICE_PER_RUN * sum(runs.values()),
            "gold": stock["gold"] + farmed - spent,
            "tonic": stock["tonic"] + purchased - tonic_used,
        },
    }


def _rank(plan):
    """More powder first; then less rice, fewer bought tonics, less gold, fewer recipe kinds, fewer items."""
    return (plan["powder"], -plan["rice_used"], -plan["tonic"]["purchased"], -plan["gold"]["spent"],
            -sum(c > 0 for c in plan["recipes"].values()), -plan["equipment_count"])


def _ranked(budget, counts):
    plan = _account(budget, counts)
    return None if plan is None else _rank(plan)


def _moves(n):
    single = [((i,), ()) for i in range(n)] + [((), (i,)) for i in range(n)]
    swap = [((i,), (j,)) for i in range(n) for j in range(n) if i != j]
    split = [((i, k), (j,)) for j in range(n) for i in range(n) for k in range(i, n) if j not in (i, k)]
    return single + swap + split


def _shift(counts, move, times):
    adds, removes = move
    shifted = list(counts)
    for i in adds:
        shifted[i] += times
    for j in removes:
        shifted[j] -= times
    return shifted if min(shifted) >= 0 else None


def _climb(counts, score):
    """Best-improvement local search over +1, -1, 1-for-1 and 2-for-1 recipe moves.

    An improving move is repeated in doubling strides while it keeps improving, so
    a start hundreds of items short does not cost hundreds of full neighbourhood scans.
    """
    counts = list(counts)
    current = score(counts)
    moves = _moves(len(counts))
    while True:
        found = None
        for move in moves:
            shifted = _shift(counts, move, 1)
            value = None if shifted is None else score(shifted)
            if value is not None and value > current and (found is None or value > found[0]):
                found = (value, shifted, move)
        if found is None:
            return current, counts
        current, counts, move = found
        stride = 2
        while (shifted := _shift(counts, move, stride)) is not None:
            value = score(shifted)
            if value is None or value <= current:
                break
            current, counts, stride = value, shifted, stride * 2


def _leaf_score(budget, model, values):
    """Powder with this node's hunting runs fixed; fast enough to call inside the local search."""
    recipes = [RECIPES[i] for i in budget.recipes]
    runs = {name: int(values[index]) for name, index in model.farm.items()}
    caps = [budget.available[j] + MATERIALS_PER_RUN * runs.get(name, 0) for j, name in enumerate(MATERIALS)]
    gold = budget.gold + GOLD_PER_RUN * (budget.runs - sum(runs.values()) + runs.get("gold", 0))

    def score(counts):
        for j, cap in enumerate(caps):
            if sum(r.materials[j] * c for r, c in zip(recipes, counts)) > cap:
                return None
        count = sum(counts)
        if budget.equipment is not None and count > budget.equipment:
            return None
        purchased = max(0, sum(r.tonic * c for r, c in zip(recipes, counts)) - budget.tonic)
        if purchased and not budget.buy_tonic:
            return None
        left = gold - purchased * TONIC_PRICE
        if budget.level is not None:
            left -= count * GOLD_BY_LEVEL[budget.level]
            return None if left < 0 else count * POWDER_BY_LEVEL[budget.level]
        return None if left < 0 else count * POWDER_BY_LEVEL[0] + _steps(count, left)
    return score


def build_material_plan(request, *, max_nodes=None, seconds=None):
    """Plan powder under the documented model; the result states how close to proven optimal it is.

    Hunting runs are branched on LP bounds. Recipe counts start from each
    integral-run LP optimum rounded down and are improved by local search, so a
    plan can sit a few powder below the reported upper bound. Nothing calls the game.
    """
    request = validate_request(request)
    budget = _budget(request)
    search = SearchBudget(2000 if max_nodes is None else max_nodes, 10.0 if seconds is None else seconds)
    zero = _account(budget, [0] * len(budget.recipes))
    plan, bound, complete, reason = zero, 0, True, "complete"
    if budget.recipes:
        model = _model(budget)
        integral = tuple(sorted(model.farm.values()))

        def leaf(values):
            score = _leaf_score(budget, model, values)
            # Rounding an LP point down keeps it payable; the empty plan is the safe fallback.
            start = [int(v) for v in values[:len(budget.recipes)]]
            if score(start) is None:
                start = [0] * len(start)
            return _climb(start, score)

        found = branch_integral(model.matrix, model.caps, model.objective, integral, leaf, budget=search,
                                tolerance=SEARCH_TOLERANCE)
        bound, complete, reason = found.bound, found.complete, found.reason
        if found.payload is not None:
            candidate = _account(budget, found.payload)
            if candidate is None:
                raise RuntimeError("internal error: leaf plan failed integer accounting")
            # Re-rank with derived runs: may add powder, then trims rice, tonic and gold at equal powder.
            _, counts = _climb(found.payload, lambda c: _ranked(budget, c))
            plan = max(candidate, _account(budget, counts), zero, key=_rank)
    if bound is not None and plan["powder"] > bound:
        raise RuntimeError("internal error: plan exceeds its proven upper bound")
    return {
        "schema_version": SCHEMA_VERSION, "model_version": MODEL_VERSION, "request": request,
        "estimate_only": True, "plan": plan,
        "upper_bound": bound, "gap": None if bound is None else bound - plan["powder"],
        "proven_optimal": bound is not None and bound == plan["powder"],
        "search": {"lp_solves": search.nodes, "complete": complete, "reason": reason},
        "assumptions": list(ASSUMPTIONS),
    }
