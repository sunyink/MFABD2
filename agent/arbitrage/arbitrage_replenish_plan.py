"""补买计划：配方与商店参考目录、每份料理让多少利润、该买哪些。纯计算，不产生可直接执行的交易。"""

from copy import deepcopy
from datetime import date
import json
from pathlib import Path

from utils.name_i18n import canon


DATA_FILE = Path(__file__).resolve().parents[1] / "data" / "arbitrage_replenish.json"
PURCHASE_DISCOUNT_PERCENT = 60
# 制作一份消耗的天赋神药瓶数按星级查表，不等于星级（2026-11-05 游戏内实测）。
TONIC_BOTTLES_BY_LEVEL = {1: 1, 2: 2, 3: 5, 4: 7, 5: 10}


def _positive(value, label):
    if type(value) is not int or value <= 0:
        raise ValueError(f"{label}必须是正整数")


def discounted_purchase_price(original_price):
    """普通商品按约定砍价60%，先将单价向下取整，再乘购买数量。"""
    _positive(original_price, "商品原价")
    return original_price * (100 - PURCHASE_DISCOUNT_PERCENT) // 100


def load_replenish_data(path=DATA_FILE):
    with Path(path).open(encoding="utf-8") as stream:
        data = json.load(stream)
    if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise ValueError("补买资料版本不支持")
    _positive(data.get("tonic_unit_price"), "神药参考单价")
    for key in ("recipes", "materials", "shops"):
        values = data.get(key)
        if not isinstance(values, dict) or not values or any(
            not isinstance(name, str) or not name.strip() or not isinstance(value, dict)
            for name, value in values.items()
        ):
            raise ValueError(f"补买资料{key}格式错误")
    for name, recipe in data["recipes"].items():
        _positive(recipe.get("level"), f"{name}星级")
        if recipe["level"] > 5:
            raise ValueError(f"{name}星级超出范围")
        _positive(recipe.get("peak_reference"), f"{name}峰值参考")
        ingredients = recipe.get("ingredients")
        if not isinstance(ingredients, dict) or not ingredients or not ingredients.keys() <= data["materials"].keys():
            raise ValueError(f"{name}配方不完整")
        for material, count in ingredients.items():
            _positive(count, f"{name}/{material}用量")
    for name, material in data["materials"].items():
        _positive(material.get("peak_reference"), f"{name}峰值参考")
    for name, shop in data["shops"].items():
        items = shop.get("items")
        if not isinstance(items, dict) or not items:
            raise ValueError(f"{name}采购目录为空")
        for material, item in items.items():
            if material not in data["materials"] or not isinstance(item, dict):
                raise ValueError(f"{name}包含未知材料")
            _positive(item.get("price_reference"), f"{name}/{material}参考价格")
            _positive(item.get("daily_limit_reference"), f"{name}/{material}参考供给")
    return data


DEFAULT_PROFIT_SURRENDER_PERCENT = 10


def validate_profit_surrender_percent(value):
    if type(value) is not int or not 0 <= value <= 100:
        raise ValueError("补买利润让出比例必须为0～100的整数")
    return value


def select_purchase(*, needed_per, owned, material_value, base_gain, offers, budget,
                    max_portions, percent, committed=()):
    """在价格档端点及比例边界选量；committed是已经确认买入、不能撤销的同配方采购。"""
    validate_profit_surrender_percent(percent)
    committed_quantity = sum(lot["quantity"] for lot in committed)
    committed_cost = sum(lot["quantity"] * lot["unit_price"] for lot in committed)
    committed_premium = sum(lot["quantity"] * max(0, lot["unit_price"] - material_value) for lot in committed)
    minimum = max(1, (owned + committed_quantity + needed_per - 1) // needed_per)
    units, premium, money = committed_quantity, committed_premium, max(0, budget - committed_cost)
    boundaries = {minimum}
    supply = []
    for offer in sorted(offers, key=lambda row: (row["unit_price"], row["shop_name"])):
        amount = min(offer["remaining"], money // offer["unit_price"])
        if not amount:
            continue
        supply.append({**offer, "remaining": amount})
        unit_premium = max(0, offer["unit_price"] - material_value)
        # 本价格档内：100*(每份用量*单价溢价*n + 截距) <= 比例*每份基准多赚*n。
        coefficient = 100 * needed_per * unit_premium - percent * base_gain
        intercept = premium - (owned + units) * unit_premium
        if coefficient:
            boundary = (-100 * intercept) // coefficient
            boundaries.update((boundary - 1, boundary, boundary + 1))
        units += amount
        premium += amount * unit_premium
        money -= amount * offer["unit_price"]
        boundary = (owned + units) // needed_per
        boundaries.update((boundary, boundary + 1))
    maximum = min(max_portions, (owned + units) // needed_per)
    if maximum < minimum or committed_cost > budget:
        return None, {"reason": "insufficient_supply_or_budget"}
    boundaries.add(maximum)
    best = rejected = None
    for portions in sorted(n for n in boundaries if minimum <= n <= maximum):
        quantity = portions * needed_per - owned - committed_quantity
        lots = []
        cost, premium = committed_cost, committed_premium
        for offer in supply:
            amount = min(quantity, offer["remaining"])
            if amount:
                lots.append({**{key: value for key, value in offer.items() if key != "remaining"}, "quantity": amount})
                cost += amount * offer["unit_price"]
                premium += amount * max(0, offer["unit_price"] - material_value)
                quantity -= amount
            if not quantity:
                break
        if quantity:
            continue
        bought = portions * needed_per - owned
        gain = portions * base_gain - (cost - bought * material_value)
        if cost > budget or gain <= 0:
            continue
        explanation = {"portions": portions, "base_gain_per_portion": base_gain, "premium_cost": premium}
        if premium * 100 > percent * portions * base_gain:
            if rejected is None or premium * rejected["portions"] < rejected["premium_cost"] * portions:
                rejected = explanation
            continue
        candidate = {**explanation, "lots": lots, "purchase_quantity": bought,
                     "estimated_purchase_cost": cost, "estimated_gain": gain}
        if best is None or (gain, portions) > (best["estimated_gain"], best["portions"]):
            best = candidate
    if best is not None:
        return best, {}
    if rejected is not None:
        return None, {"reason": "profit_surrender_exceeded", **rejected}
    return None, {"reason": "nonpositive_purchase_gain"}


def revalidate_requests(plan, requests, confirmed, blocked, remaining_budget, *, attempted=()):
    """按实际成交重分配尚未尝试的合规供给；可扩列，但不扩大原料理目标或重复进同柜台商品。"""
    source = plan.get("purchase_offers")
    if source is None:
        # 显式旧计划仅授权了请求内供给，不自行查默认目录扩列。
        source = [{"shop_name": row["shop_name"], "item_name": row["item_name"],
                   "unit_price": row["max_unit_price"], "remaining": row["target"]} for row in requests]
    pool = {(row["shop_name"], row["item_name"]): deepcopy(row) for row in source
            if (row["shop_name"], row["item_name"]) not in attempted}
    pending = {}
    money = remaining_budget
    decisions = []
    for allocation in plan["allocations"]:
        if allocation.get("kind") != "replenish":
            continue
        name = allocation["recipe"]
        basis = allocation["profit_basis"]
        paid = confirmed.get(name, [])
        paid_quantity = sum(lot["quantity"] for lot in paid)
        target = allocation["portions"] * basis["needed_per"] - basis["owned"]
        if paid_quantity >= target:
            continue
        offers = [row for row in pool.values() if row["item_name"] == basis["material"] and row["remaining"] > 0]
        previous = {row["shop_name"]: sum(use["quantity"] for use in row["uses"] if use["recipe"] == name)
                    for row in requests if any(use["recipe"] == name for use in row["uses"])}
        if name in blocked:
            candidate, detail = None, {"reason": "purchase_unconfirmed"}
        else:
            candidate, detail = select_purchase(
                needed_per=basis["needed_per"], owned=basis["owned"], material_value=basis["material_value"],
                base_gain=basis["base_gain_per_portion"], offers=offers,
                budget=money + sum(lot["quantity"] * lot["unit_price"] for lot in paid),
                max_portions=allocation["portions"], percent=plan["profit_surrender_percent"], committed=paid)
        allocated = {}
        if candidate is not None:
            for lot in candidate["lots"]:
                key = (lot["shop_name"], lot["item_name"])
                quantity = lot["quantity"]
                pool[key]["remaining"] -= quantity
                allocated[lot["shop_name"]] = quantity
                row = pending.setdefault(key, {"shop_name": key[0], "item_name": key[1], "target": 0,
                                               "max_unit_price": lot["unit_price"], "budget": 0, "uses": []})
                row["target"] += quantity
                row["budget"] += quantity * lot["unit_price"]
                row["uses"].append({"recipe": name, "quantity": quantity})
                money -= quantity * lot["unit_price"]
        if not allocated and not detail:
            detail = {"reason": "no_admissible_increment"}
        if allocated != previous or not allocated:
            decisions.append({"recipe": name, "before": sum(previous.values()), "after": sum(allocated.values()),
                              "material": basis["material"], "added_shops": sorted(allocated.keys() - previous.keys()),
                              "detail": detail or candidate})
    return list(pending.values()), decisions


_BATCH_LIMIT = 99999


def _integer(value, label, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError(f"{label}必须是大于等于{minimum}的整数")
    return value


def _name(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("物品或柜台名称无效")
    return canon(value.strip())


def order_purchase_requests(requests):
    """材料沿计划首次出现顺序；同材料严格按柜台单价从低到高执行。"""
    material_order = {}
    for row in requests:
        material_order.setdefault(row["item_name"], len(material_order))
    return sorted(requests, key=lambda row: (material_order[row["item_name"]], row["max_unit_price"], row["shop_name"]))


def _market_prices(market):
    prices, conflicts = {}, set()
    observations = {}
    for item in market.get("items", []):
        # 名称没确认的行可能是读歪的别的商品，金额没确认的价格信不过，都不拿来算补买
        if (item.get("name_confirmed") is False
                or item.get("price_read_basis") in ("unconfirmed_price", "observation_conflict")):
            continue
        name = _name(item.get("name"))
        price = item.get("peak_price")
        if name in observations and observations[name] != price:
            conflicts.add(name)
        observations[name] = price
        if type(price) is not int or price <= 0:
            continue
        prices[name] = price
    for name in conflicts:
        prices.pop(name, None)
    return prices


def _offers(data, observations, day, purchased_items):
    overrides = {}
    for row in observations:
        key = (_name(row.get("shop_name")), _name(row.get("item_name")))
        if key in overrides:
            raise ValueError(f"同柜台商品观察重复: {key}")
        overrides[key] = row
    offers = {}
    issues = []
    for shop_name, shop in data["shops"].items():
        for material, item in shop["items"].items():
            key = (shop_name, material)
            price_limit = discounted_purchase_price(item["price_reference"])
            observation = overrides.pop(key, None)
            if observation is None:
                if key in purchased_items:
                    issues.append({"shop_name": shop_name, "item_name": material,
                                   "reason": "regular_purchase_completed"})
                    continue
                price, remaining = price_limit, item["daily_limit_reference"]
                source = "discounted_reference"
            else:
                price, remaining = observation.get("unit_price"), observation.get("remaining")
                source = "observed"
                if observation.get("day") != day:
                    issues.append({"shop_name": shop_name, "item_name": material, "reason": "stale_shop_observation"})
                    continue
            if type(price) is not int or price <= 0 or type(remaining) is not int or remaining < 0:
                issues.append({"shop_name": shop_name, "item_name": material, "reason": "unreadable_shop_offer"})
                continue
            if price > price_limit:
                issues.append({"shop_name": shop_name, "item_name": material,
                               "reason": "purchase_discount_not_met", "unit_price": price,
                               "max_unit_price": price_limit})
                continue
            if remaining:
                offers[key] = {"shop_name": shop_name, "item_name": material, "unit_price": price,
                               "remaining": min(remaining, _BATCH_LIMIT), "source": source}
    issues.extend({"shop_name": shop, "item_name": item, "reason": "unknown_shop_offer"} for shop, item in overrides)
    return offers, issues


def _candidate(recipe, material, available, prices, offers, budget, tonic_price, percent):
    ingredients = recipe["ingredients"]
    needed_per = ingredients[material]
    owned = available[material]
    other_limits = [available[name] // count for name, count in ingredients.items() if name != material]
    if not other_limits:
        return None, {"reason": "no_other_material_bound"}
    bottles = TONIC_BOTTLES_BY_LEVEL[recipe["level"]]
    base_gain = prices[recipe["name"]] - sum(count * prices[name] for name, count in ingredients.items()) - bottles * tonic_price
    candidate, detail = select_purchase(
        needed_per=needed_per, owned=owned, material_value=prices[material], base_gain=base_gain,
        offers=offers, budget=budget, max_portions=min(other_limits), percent=percent)
    if candidate is None:
        return None, detail
    portions = candidate["portions"]
    stock_used = {name: (owned if name == material else portions * count) for name, count in ingredients.items()}
    candidate.update(stock_used=stock_used,
                     estimated_stock_value=sum(count * prices[name] for name, count in stock_used.items()),
                     estimated_peak_revenue=portions * prices[recipe["name"]],
                     estimated_tonic_count=portions * bottles,
                     estimated_tonic_cost=portions * bottles * tonic_price,
                     profit_basis={"material": material, "needed_per": needed_per, "owned": owned,
                                   "material_value": prices[material], "base_gain_per_portion": base_gain})
    return candidate, {}


def build_replenish_plan(entries, quantities, market, data, *, day, budget, sell_names,
                         shop_observations=(), purchased_items=(),
                         profit_surrender_percent=DEFAULT_PROFIT_SURRENDER_PERCENT):
    """按P1队列顺序规划第一版单种缺料补买。

    quantities必须来自本次有效库存读口。商店无本轮观察时按原价减60%生成候选，
    现场报价同样不得超过约定折扣价。执行层仍需复核价格/余量；max_unit_price
    锁定本次计算使用的报价。每份补买溢价不得超过基准多赚的指定比例；跨柜台合计后
    按制作份数折算，不重复让出额度。unallocated_inventory是模型预留余额，不能写回存档。
    cook_today_candidates是本轮预定补做名单，不要求今天出售；成品留待峰值日出售。
    采购结束按顺序尝试，缺料由制作链跳过。
    """
    date.fromisoformat(day)
    _integer(budget, "补买预算")
    validate_profit_surrender_percent(profit_surrender_percent)
    if isinstance(sell_names, (str, bytes)):
        raise ValueError("待售菜谱必须为名称集合")
    sell_names = {_name(name) for name in sell_names}
    available = {}
    for raw_name, value in quantities.items():
        name = _name(raw_name)
        _integer(value, f"{name}库存")
        if name in available:
            raise ValueError(f"库存别名重复: {name}")
        available[name] = value
    result = {"status": "planned", "day": day, "budget": budget, "estimated_spend": 0,
              "profit_surrender_percent": profit_surrender_percent,
              "budget_remaining": budget, "requests": [], "allocations": [], "skipped": [],
              "cook_today_candidates": [], "input_quantities": dict(available), "unallocated_inventory": dict(available)}
    if not isinstance(market, dict) or market.get("day") != day or market.get("complete") is not True:
        result.update(status="unavailable", reason="current_market_incomplete")
        return result
    prices = _market_prices(market)
    offers, result["offer_issues"] = _offers(data, shop_observations, day, set(purchased_items))
    # 保留分配前的合规供给，售罄后可在原料理目标内补位；不得从默认目录恢复已排除供给。
    result["purchase_offers"] = deepcopy(list(offers.values()))
    tonic_price = _integer(data["tonic_unit_price"], "神药参考单价", 1)
    requests = {}
    seen = set()
    for entry in entries:
        name = entry.name
        def skip(reason, **detail):
            result["skipped"].append({"recipe": name, "entry": entry.entry, "reason": reason, **detail})
        if not name or entry.reason or not entry.enabled:
            skip("recipe_not_enabled_or_resolved")
            continue
        if name in seen:
            raise ValueError(f"重复的可执行菜谱: {name}")
        seen.add(name)
        if name not in sell_names:
            skip("recipe_sale_not_permitted")
            continue
        source = data["recipes"].get(name)
        if source is None:
            skip("recipe_data_missing")
            continue
        recipe = {**source, "name": name}
        ingredients = recipe["ingredients"]
        missing = sorted(set(ingredients) - available.keys())
        if missing:
            skip("inventory_unknown", materials=missing)
            continue
        missing_prices = sorted(({name} | ingredients.keys()) - prices.keys())
        if missing_prices:
            skip("peak_price_unknown", items=missing_prices)
            continue
        tonic_cost = TONIC_BOTTLES_BY_LEVEL[recipe["level"]] * tonic_price
        if prices[name] - sum(count * prices[material] for material, count in ingredients.items()) - tonic_cost <= 0:
            skip("cooking_not_better_than_raw_sale")
            continue
        shortages = [material for material, count in ingredients.items() if available[material] < count]
        if not shortages:
            # 已经可做的菜不产生补买；预留其存量用途，避免再给后面的菜重复估算。
            portions = min(available[material] // count for material, count in ingredients.items())
            stock_used = {material: portions * count for material, count in ingredients.items()}
            for material, count in stock_used.items():
                available[material] -= count
            result["allocations"].append({"recipe": name, "kind": "existing", "portions": portions, "stock_used": stock_used})
            skip("already_craftable")
            continue
        if len(shortages) != 1:
            skip("multiple_missing_materials", materials=shortages)
            continue
        material = shortages[0]
        candidates = sorted((offer for offer in offers.values() if offer["item_name"] == material and offer["remaining"]),
                            key=lambda offer: (offer["unit_price"], offer["shop_name"]))
        if not candidates:
            skip("no_purchase_offer", material=material)
            continue
        candidate, detail = _candidate(recipe, material, available, prices, candidates, result["budget_remaining"],
                                       tonic_price, profit_surrender_percent)
        if candidate is None:
            skip(detail["reason"], material=material, **{key: value for key, value in detail.items() if key != "reason"})
            continue
        for lot in candidate["lots"]:
            key = (lot["shop_name"], material)
            offers[key]["remaining"] -= lot["quantity"]
            if key not in requests:
                requests[key] = {"shop_name": lot["shop_name"], "item_name": material, "target": 0,
                                 "max_unit_price": lot["unit_price"], "budget": 0, "quote_source": lot["source"], "uses": []}
            request = requests[key]
            request["target"] += lot["quantity"]
            request["budget"] += lot["quantity"] * lot["unit_price"]
            request["uses"].append({"recipe": name, "quantity": lot["quantity"]})
        for ingredient, count in candidate["stock_used"].items():
            available[ingredient] -= count
        result["budget_remaining"] -= candidate["estimated_purchase_cost"]
        result["allocations"].append({"recipe": name, "entry": entry.entry, "kind": "replenish", **candidate})
        result["cook_today_candidates"].append(name)
    result["requests"] = order_purchase_requests(list(requests.values()))
    result["estimated_spend"] = budget - result["budget_remaining"]
    result["unallocated_inventory"] = available
    return result
