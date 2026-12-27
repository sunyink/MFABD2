"""③ 仓检之后的补买补做：按计划去柜台补买、必要时补做；最终出售仍由总调度派发。"""

import json
from collections import Counter, OrderedDict
from copy import deepcopy

from maa.agent.agent_server import AgentServer
from maa.custom_action import CustomAction

from utils import inventory_store as store, mfaalog
from utils.account_sync import sync_from_context
from utils.name_i18n import canon
from . import arbitrage_market, arbitrage_round
from .arbitrage_calendar import market_day
from .arbitrage_catalog import REPLENISH_END, build_replenish_selection, discover_recipe_entries
from .arbitrage_cooking_act import get_cooking_stock
from .arbitrage_precise_act import execute_buy, parse_money
from .arbitrage_purchase_list import completed_purchase_items
from .arbitrage_replenish_plan import (
    DEFAULT_PROFIT_SURRENDER_PERCENT, build_replenish_plan, discounted_purchase_price, load_replenish_data,
    order_purchase_requests, revalidate_requests, validate_profit_surrender_percent,
)
from .arbitrage_stage_act import (
    cooking_stage_active, forget_cooking_done, get_bag_scan_run, replenish_budget, replenish_profit_surrender, replenishment_entries,
)


def _integer(value, label, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError(f"{label}必须为大于等于{minimum}的整数")
    return value


def _requests(plan):
    if not isinstance(plan, dict) or plan.get("status") != "planned" or plan.get("day") != market_day():
        raise ValueError("补买计划不是当前日的有效计划")
    _integer(plan.get("budget"), "本轮预算")
    if not isinstance(plan.get("requests"), list) or not isinstance(plan.get("input_quantities"), dict):
        raise ValueError("补买计划缺少请求或输入库存")
    for name, value in plan["input_quantities"].items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("计划库存名称无效")
        _integer(value, "计划库存")
    merged = {}
    for row in plan["requests"]:
        if not isinstance(row, dict):
            raise ValueError("补买请求不是对象")
        for field in ("shop_name", "item_name"):
            if not isinstance(row.get(field), str) or not row[field].strip():
                raise ValueError(f"补买请求缺少{field}")
        name = canon(row["item_name"].strip())
        shop = row["shop_name"].strip()
        target = _integer(row.get("target"), "目标量")
        budget = _integer(row.get("budget"), "请求预算")
        price = _integer(row.get("max_unit_price"), "单价上限", 1)
        if name not in plan["input_quantities"]:
            raise ValueError(f"补买材料没有已确认的计划库存: {name}")
        if not target or not budget:
            continue
        key = (shop, name)
        if key not in merged:
            merged[key] = {"shop_name": shop, "item_name": name, "target": 0, "budget": 0,
                           "max_unit_price": price, "uses": []}
        current = merged[key]
        if current["max_unit_price"] != price:
            raise ValueError(f"同柜台同材料出现不同单价上限: {key}")
        current["target"] += target
        current["budget"] += budget
        if current["target"] > 99999:
            raise ValueError("合并请求超过单批上限99999")
        uses = row.get("uses", [])
        if not isinstance(uses, list):
            raise ValueError("补买用途必须为列表")
        for use in uses:
            if not isinstance(use, dict) or not isinstance(use.get("recipe"), str) or not use["recipe"]:
                raise ValueError("补买用途缺少菜谱")
            _integer(use.get("quantity"), "用途数量", 1)
        if uses and sum(use["quantity"] for use in uses) != target:
            raise ValueError("补买用途合计与目标量不同")
        current["uses"].extend(deepcopy(uses))
    if sum(row["budget"] for row in merged.values()) > plan["budget"]:
        raise ValueError("请求累计预算超过本轮预算")
    if "profit_surrender_percent" in plan:
        validate_profit_surrender_percent(plan["profit_surrender_percent"])
        bases = {row["recipe"] for row in plan.get("allocations", [])
                 if row.get("kind") == "replenish" and row.get("profit_basis")}
        if any(not row["uses"] or any(use["recipe"] not in bases for use in row["uses"]) for row in merged.values()):
            raise ValueError("补买请求缺少每份料理的利润计算依据")
    return order_purchase_requests(list(merged.values()))


def ensure_shop(context):
    """沿用调用方的进店锚点恢复商店；返回或失败均保留选路供再次调用。"""
    if context.tasker.stopping:
        raise RuntimeError("任务已停止")
    if not context.get_anchor("Replenish_ShopEntry"):
        raise RuntimeError("调用方未设置商店恢复入口")
    local = context.clone()
    if not local.clear_hit_count("Arbitrage_Sell_Item_Cancel"):
        raise RuntimeError("无法重置商店子页关闭计数")
    patch = {
        "Arbitrage_Merchant_Egress": {"next": ["Arbitrage_Replenish_ShopReady"]},
    }
    result = local.run_task("Arbitrage_Replenish_EnsureShop", patch)
    if (result is None or not result.status.succeeded
            or not any(node.name == "Arbitrage_Replenish_ShopReady" for node in result.nodes)):
        raise RuntimeError("未确认商店列表，停止本轮补买")


def _receipt(result, request):
    """金币确认本批选量；库存与店余为购前实读量加减成交量，非购后实读。"""
    amount = _integer(result.get("actual_quantity"), "实买量", 1)
    spent = _integer(result.get("actual_spent"), "实付金额", 1)
    before = _integer(result.get("owned"), "购前拥有量")
    after = _integer(result.get("owned_after"), "购后拥有量")
    unit = _integer(result.get("unit_price"), "实际单价", 1)
    available = _integer(result.get("available"), "购前店余")
    remaining = _integer(result.get("remaining_stock"), "购后店余")
    gold_before = _integer(result.get("gold"), "购前金币")
    gold_after = _integer(result.get("gold_after"), "购后金币")
    selected = _integer(result.get("selected"), "本批选量", 1)
    quoted = _integer(result.get("quoted_total"), "本批报价", 1)
    if (amount > request["target"] or spent > request["budget"] or unit > request["max_unit_price"]
            or ("expected_owned" in request and before != request["expected_owned"])
            or after - before != amount or available - remaining != amount
            or gold_before - gold_after != spent or amount * unit != spent or amount != selected or spent != quoted
            or result.get("inventory_source") != "gold_confirmed"
            or result.get("remaining_stock_source") != "calculated"):
        raise ValueError("补买回报与库存、店余、金币或预算不一致")
    return amount, spent, after


def execute_replenish_purchases(context, plan, *, bag_run_id, dry_run=True):
    """P4入口；bag_run_id必须由当前任务get_bag_scan_run取得，不能从旧存档猜。

    未知成交仅占用本批预算、作废受影响材料旧量；页面恢复后继续下一笔。
    purchased只累计金币确认的买入；原料理目标不变，未尝试供给可重新分配并扩列。
    """
    if type(dry_run) is not bool:
        raise ValueError("dry_run必须为布尔值")
    requests = _requests(plan)
    report = {"status": "empty", "day": plan["day"], "bag_run_id": bag_run_id,
              "budget": plan["budget"], "confirmed_spend": 0,
              "remaining_budget": plan["budget"], "purchased": {}, "inventory_after": {}, "results": [],
              "unconfirmed_count": 0, "uncertain_budget": 0, "failed_count": 0,
              "unfilled_uses": [], "shop_observations": [], "pending_requests": deepcopy(requests)}
    if not requests:
        return report
    if not sync_from_context(context, where="ArbitrageReplenishBuy"):
        report.update(status="stopped", reason="account_sync_failed")
        return report
    try:
        current = store.get_replenish_inventory(bag_run_id)["quantities"]
    except Exception as exc:
        report.update(status="stopped", reason="inventory_context_changed", inventory_error=str(exc))
        return report
    changed = [name for name, value in plan["input_quantities"].items() if current.get(name) != value]
    if changed:
        report.update(status="stale_plan", changed_items=changed)
        return report
    try:
        if not context.set_anchor("Replenish_ShopEntry", "Arbitrage_Merchant_Entry"):
            raise RuntimeError("补买进店入口设置失败")
        ensure_shop(context)
    except Exception as exc:
        report.update(status="stopped", reason=str(exc))
        return report

    def invalidate(name, source, detail=None):
        # 后续同材料不再比对已作废的旧量，以购买子页实读拥有量重新起账。
        current.pop(name, None)
        report["inventory_after"].pop(name, None)
        try:
            store.get_replenish_inventory(bag_run_id)
            if not store.invalidate_inventory_quantities([name], source, detail):
                raise RuntimeError("库存作废写入失败")
        except Exception as exc:
            report.setdefault("inventory_errors", []).append(str(exc))
            return False
        return True

    confirmed, blocked, attempted = {}, set(), set()
    reported_adjustments = set()
    goals = {}
    for row in requests:
        for use in row["uses"]:
            key = (use["recipe"], row["item_name"])
            goals[key] = goals.get(key, 0) + use["quantity"]

    def update_unfilled():
        report["unfilled_uses"] = [
            {"recipe": recipe, "item_name": item, "quantity": missing}
            for (recipe, item), target in goals.items()
            if (missing := target - sum(lot["quantity"] for lot in confirmed.get(recipe, []))) > 0]

    while True:
        if context.tasker.stopping:
            report.update(status="stopped", reason="task_stopping")
            return report
        if market_day() != plan["day"]:
            report.update(status="expired", reason="market_day_changed")
            return report
        if not dry_run and "profit_surrender_percent" in plan:
            pending, decisions = revalidate_requests(plan, requests, confirmed, blocked,
                                                     report["remaining_budget"], attempted=attempted)
            requests = _requests({**plan, "requests": pending})
            for decision in decisions:
                signature = (decision["recipe"], decision["before"], decision["after"],
                             decision["detail"].get("reason"), tuple(decision["added_shops"]))
                if signature in reported_adjustments:
                    continue
                reported_adjustments.add(signature)
                report.setdefault("profit_adjustments", []).append(decision)
                reasons = {"purchase_unconfirmed": "相关成交或库存未确认",
                           "insufficient_supply_or_budget": "剩余供给或预算不足以凑齐一份",
                           "nonpositive_purchase_gain": "预计已无正收益",
                           "profit_surrender_exceeded": "每份补买溢价超过允许让出金额，不再派发更高价柜台",
                           "no_admissible_increment": "剩余供给、预算或价格限制下无可执行增量"}
                reason = reasons.get(decision["detail"].get("reason"), "按剩余缺口、预算和每份利润限制重新分配")
                added = "；候补柜台：" + "、".join(decision["added_shops"]) if decision["added_shops"] else ""
                mfaalog.info(f"[ReplenishBuy] [{decision['recipe']}] 成交变化后重新核算：{reason}；"
                             f"后续{decision['material']}由{decision['before']}个调整为{decision['after']}个{added}")
            update_unfilled()
        report["pending_requests"] = deepcopy(requests)
        if not requests:
            break
        try:
            latest = store.get_replenish_inventory(bag_run_id)["quantities"]
            changed = [name for name, value in current.items() if latest.get(name) != value]
            if changed:
                report.update(status="stale_plan", changed_items=changed)
                return report
        except Exception as exc:
            report.update(status="stopped", reason="inventory_context_changed", inventory_error=str(exc))
            return report
        original = requests.pop(0)
        key = (original["shop_name"], original["item_name"])
        if key in attempted:
            raise ValueError(f"补买重复派发柜台商品: {key}")
        attempted.add(key)
        request = {**original, "budget": min(original["budget"], report["remaining_budget"]), "dry_run": dry_run}
        if original["item_name"] in current:
            request["expected_owned"] = current[original["item_name"]]
        if not request["budget"]:
            report.update(status="partial", reason="budget_exhausted")
            mfaalog.warning("[ReplenishBuy] 本轮可用预算已用尽，跳过余下采购，继续计划补做")
            return report
        mfaalog.info(f"[ReplenishBuy] 第{len(attempted)}笔 [{request['shop_name']}] "
                     f"{request['item_name']}最多{request['target']}个，单价上限{request['max_unit_price']}，预算{request['budget']}")
        try:
            result = execute_buy(context, request)
            if not isinstance(result, dict):
                raise ValueError("补买执行器没有返回结构化结果")
        except Exception as exc:
            result = {"status": "unknown", "reason": str(exc), "return_ok": False}
        status = result.get("status")
        amount = spent = 0
        if status in ("prepared", "skipped", "not_found", "rejected", "stale") and any(
            type(result.get(key)) is not int or result[key] != 0 for key in ("actual_quantity", "actual_spent")
        ):
            result = {**result, "status": "unknown", "actual_quantity": None, "actual_spent": None,
                      "reason": "未交易状态没有明确的零成交回报"}
            status = "unknown"
        if not dry_run and status in ("confirmed", "partial"):
            try:
                amount, spent, after = _receipt(result, request)
            except (ValueError, TypeError) as exc:
                result = {**result, "status": "unknown", "actual_quantity": None, "actual_spent": None,
                          "reason": str(exc)}
                status = "unknown"
        if amount:
            remaining = amount
            for use in original["uses"]:
                assigned = min(remaining, use["quantity"])
                remaining -= assigned
                if assigned:
                    confirmed.setdefault(use["recipe"], []).append({"quantity": assigned, "unit_price": result["unit_price"]})
            update_unfilled()
        try:
            store.get_replenish_inventory(bag_run_id)
        except Exception as exc:
            # 保留旧任务已经拿到的回报，但绝不写入切换后的账号。
            report["results"].append({"request": deepcopy(request), "result": result})
            report["pending_requests"] = deepcopy(requests)
            report["confirmed_spend"] += spent
            report["remaining_budget"] -= spent
            if status == "unknown" and not dry_run:
                report["unconfirmed_count"] += 1
            report.update(status="stopped", reason="inventory_context_changed", inventory_error=str(exc))
            return report
        allowed = {"prepared", "skipped", "not_found", "rejected", "stale"} if dry_run else {
            "confirmed", "partial", "skipped", "not_found", "rejected", "stale"}
        if status not in allowed:
            result = {**result, "status": "unknown"}
            status = "unknown"
            if not dry_run:
                report["unconfirmed_count"] += 1
                quoted = result.get("quoted_total")
                reserved = quoted if type(quoted) is int and 0 < quoted <= request["budget"] else request["budget"]
                report["uncertain_budget"] += reserved
                report["remaining_budget"] -= reserved
                invalidate(request["item_name"], "replenish_purchase_unknown",
                           {"shop_name": request["shop_name"], "result": result})
            amount = spent = 0
        report["results"].append({"request": deepcopy(request), "result": result})
        report["pending_requests"] = deepcopy(requests)
        if status not in ("prepared", "confirmed"):
            report["failed_count"] += 1
        label = {"prepared": "仅调数", "confirmed": "购买成功", "partial": "部分买入", "skipped": "跳过",
                 "not_found": "未找到", "rejected": "未购买", "stale": "库存已变化，本项跳过"}.get(status, "成交未确认")
        detail = f"确认买入{amount}，确认支出{spent}" if status in allowed else "本笔数量与支出未计入确认合计"
        if amount:
            detail = f"确认单价{result['unit_price']}，" + detail
        message = (f"[ReplenishBuy] [{request['shop_name']}] {request['item_name']}：{label}；{detail}"
                   + (f"；{result['reason']}" if result.get("reason") else ""))
        (mfaalog.info if status in ("prepared", "confirmed", "partial") else mfaalog.warning)(message)
        # 只有购前零成交的实读余量能当商店观察；购后推算量不写成实测观察。
        remaining_stock = result.get("available") if not amount and status in allowed else None
        unit_price = result.get("unit_price")
        if type(remaining_stock) is int and remaining_stock >= 0 and type(unit_price) is int and unit_price > 0:
            report["shop_observations"].append({"day": plan["day"], "shop_name": request["shop_name"],
                                                "item_name": request["item_name"], "remaining": remaining_stock,
                                                "unit_price": unit_price})
        if status == "stale" and not dry_run:
            invalidate(request["item_name"], "replenish_purchase_stale")
        if amount:
            report["confirmed_spend"] += spent
            report["remaining_budget"] -= spent
            name = request["item_name"]
            report["purchased"][name] = report["purchased"].get(name, 0) + amount
            try:
                # 再核对账号仍持有同一个仓检标识，避免向另一账号写入本批收据。
                store.get_replenish_inventory(bag_run_id)
                if not store.set_inventory_quantities({request["item_name"]: after}, "replenish_purchase", {
                    "bag_run_id": bag_run_id, "shop_name": request["shop_name"],
                    "actual_quantity": amount, "actual_spent": spent, "inventory_source": "gold_confirmed"}):
                    raise RuntimeError("确认购买后的库存写入失败")
            except Exception as exc:
                result["inventory_error"] = str(exc)
                report["failed_count"] += 1
                invalidate(name, "replenish_purchase_write_failed")
                mfaalog.warning(f"[ReplenishBuy] [{name}] 已确认买入但库存记账失败：{exc}；继续下一项")
            else:
                current[name] = after
                report["inventory_after"][name] = after
        if not dry_run:
            wallet = result.get("gold_after") if amount else result.get("gold") if status in allowed else None
            if type(wallet) is int and wallet >= 0:
                report["remaining_budget"] = min(report["remaining_budget"], wallet)
            if status in ("unknown", "stale") or result.get("inventory_error"):
                blocked.update(use["recipe"] for row in [original, *requests]
                               if row["item_name"] == original["item_name"] for use in row["uses"])
                blocked.update(row["recipe"] for row in plan.get("allocations", [])
                               if row.get("profit_basis", {}).get("material") == original["item_name"])
            update_unfilled()
        if context.tasker.stopping:
            report.update(status="stopped", reason="task_stopping")
            return report
        if result.get("return_ok") is False:
            try:
                if not context.set_anchor("Replenish_ShopEntry", "Arbitrage_Merchant_Entry"):
                    raise RuntimeError("补买恢复入口设置失败")
                ensure_shop(context)
            except Exception as exc:
                report.update(status="stopped", reason=f"购买后页面无法恢复：{exc}")
                return report
        # 跨刷新保留已确认成交，但取消余下旧日计划及补做。
        if market_day() != plan["day"]:
            report.update(status="expired", reason="market_day_changed")
            return report
    incomplete = (bool(report["unfilled_uses"]) or report["unconfirmed_count"]
                  or any(row["result"].get("inventory_error") for row in report["results"])
                  or (not goals and report["failed_count"]))
    report["status"] = "prepared" if dry_run else "partial" if incomplete else "completed"
    return report


_START = "Arbitrage_Cooking_Replenish_Run"
_MENU = "Arbitrage_Cooking_Menu_Reset_SubOut"
_UNLIMITED = 2 ** 32 - 1


def select_cooking_targets(entries, planned_names):
    """只检查预定料理当前仍可执行，不按购买结果或记账库存重新筛选。"""
    if not isinstance(planned_names, (list, tuple)) or any(
            not isinstance(name, str) or not name.strip() for name in planned_names):
        raise ValueError("计划补做名单必须为料理名称列表")
    lookup = {entry.name: entry for entry in entries}
    result = {"status": "skipped", "targets": [], "skipped": {}}
    for name in dict.fromkeys(canon(name) for name in planned_names):
        entry = lookup.get(name)
        if entry is None or not entry.enabled or entry.reason:
            result["skipped"][name] = "recipe_disabled_or_unresolved"
        else:
            result["targets"].append(name)
    result["status"] = "planned" if result["targets"] else "skipped"
    return result


def _active(node):
    return node.get("enabled", True) and node.get("max_hit", _UNLIMITED) != 0


def execute_replenish_cooking(context, planned_names, *, day, bag_run_id, callback_task_id):
    """P5入口。started=True且returned=False时，调用者不得盲目回Hub继续出售。

    completed只表示目标队列已遍历且返回料理菜单，不声称已做出指定份数。
    不回灌整节点、不追加仓检；制作前作废与短缺采集沿用原链。
    """
    report = {"status": "skipped", "started": False, "returned": None, "targets": [], "visited": [],
              "selected": [], "observations": []}
    if type(callback_task_id) is not int or callback_task_id <= 0:
        return {**report, "status": "stopped", "reason": "invalid_callback_task_id"}
    if day != market_day():
        return {**report, "reason": "plan_day_changed"}
    if not planned_names:
        return report
    if context.tasker.stopping:
        return {**report, "status": "stopped", "reason": "task_stopping"}
    if not sync_from_context(context, where="ArbitrageReplenishCook"):
        return {**report, "status": "stopped", "reason": "account_sync_failed"}
    try:
        store.get_replenish_inventory(bag_run_id)
        entries = discover_recipe_entries(context)
        planned = select_cooking_targets(entries, planned_names)
        report.update(planned)
        selection = build_replenish_selection(entries, planned["targets"])
        if not selection.recipes:
            return report
        start = context.get_node_data(_START)
        if not isinstance(start, dict) or not _active(start):
            return {**report, "status": "skipped", "reason": "cooking_entry_disabled"}
        local = context.clone()
        overrides = dict(selection.pipeline_override)
        resets = list(selection.clear_hit_nodes)
        # 保留资源包原有菜单路径；清理实际可达菜单和目标料理的命中计数。
        # clone隔离节点覆盖但共享命中计数，只在启动前清理一次。
        for node_name in (_START,):
            node = context.get_node_data(node_name)
            if isinstance(node, dict) and _active(node) and 0 < node.get("max_hit", _UNLIMITED) < _UNLIMITED:
                resets.append(node_name)
        for node in dict.fromkeys(resets):
            if not local.clear_hit_count(node):
                raise RuntimeError(f"无法清除补做入口计数: {node}")
    except Exception as exc:
        return {**report, "status": "stopped", "reason": str(exc)}
    mfaalog.info("[ReplenishCook] 本轮补做：" + "、".join(report["targets"]))
    report.update(status="incomplete", started=True, returned=False)
    try:
        # Agent callbacks keep the outer task id; run_task returns a different child id.
        # Exclude observations already recorded by the first cooking pass in this task.
        previous_observations = get_cooking_stock(callback_task_id)
        report["observation_task_id"] = callback_task_id
        try:
            detail = local.run_task(_START, overrides)
        finally:
            report["observations"] = [row for row in get_cooking_stock(callback_task_id)
                                      if row not in previous_observations]
        if detail is not None:
            report["task_id"] = detail.task_id
            nodes = detail.nodes
            names = {node.name for node in nodes}
            completed = {node.name for node in nodes if node.completed}
            report["visited"] = [entry.name for entry in selection.recipes if entry.entry in names]
            selected = {node.name for node in nodes if node.action is not None and node.action.success}
            report["selected"] = [entry.name for entry in selection.recipes if selected.intersection(entry.selectors)]
            report["queue_completed"] = bool(detail.status.succeeded and REPLENISH_END in completed
                                              and len(report["visited"]) == len(selection.recipes))
        if context.tasker.stopping:
            return {**report, "status": "stopped", "reason": "task_stopping"}
        image = local.tasker.controller.post_screencap().wait().get()
        if image is None or not image.size:
            raise RuntimeError("补做收尾截图失败")
        returned = local.run_recognition(_MENU, image)
        report["returned"] = bool(returned is not None and returned.hit)
        if report.get("queue_completed") and report["returned"]:
            report["status"] = "completed"
        else:
            report["reason"] = "cooking_queue_or_return_unconfirmed"
    except Exception as exc:
        report["reason"] = str(exc)
    return report


_RESULTS = OrderedDict()


def _log_profit_decisions(plan):
    percent = plan["profit_surrender_percent"]
    def amount(value):
        return f"{value:.2f}".rstrip("0").rstrip(".")
    for row in plan["allocations"] + plan["skipped"]:
        if "premium_cost" not in row:
            continue
        base = row["base_gain_per_portion"]
        premium = row["premium_cost"] / row["portions"]
        text = (f"[Replenish] [{row['recipe']}] 每份基准多赚{base}，允许让出{percent}%="
                f"{amount(base * percent / 100)}，预计每份补买溢价{amount(premium)}金币")
        if row.get("reason") == "profit_surrender_exceeded":
            text += "；超过利润让出比例，跳过补买"
        else:
            text += f"；预计每份剩余多赚{amount(row['estimated_gain'] / row['portions'])}金币"
        mfaalog.info(text)


def _summary(report):
    purchases = report.get("purchases", {})
    cooking = report.get("cooking", {})
    counts = Counter(row["result"].get("status") for row in purchases.get("results", []))
    skipped = sum(counts[name] for name in ("skipped", "not_found", "rejected", "stale"))
    status = {"completed": "本轮完成", "partial": "本轮结束", "prepared": "仅调数结束",
              "skipped": "本轮跳过", "stopped": "本轮停止"}.get(report["status"], "本轮结束")
    parts = [f"[Replenish] {status}"]
    if report.get("reason"):
        parts.append(report["reason"])
    if purchases.get("results"):
        parts.append(f"购买成功{counts['confirmed']}笔，部分买入{counts['partial']}笔，跳过{skipped}笔")
    if purchases.get("pending_requests"):
        parts.append(f"未执行{len(purchases['pending_requests'])}笔")
    parts.append(f"已确认支出={purchases.get('confirmed_spend', 0)}金币")
    if purchases.get("unconfirmed_count"):
        parts.append(f"另有{purchases['unconfirmed_count']}笔未核对成功，总支出未完全确认")
    planned = report.get("plan", {}).get("cook_today_candidates", [])
    if not planned:
        parts.append("计划无补做" if "plan" in report else "未安排补做")
    elif cooking.get("started"):
        parts.append(f"计划补做{len(planned)}项，实际选择{len(cooking.get('selected', []))}项")
    else:
        parts.append(f"计划补做{len(planned)}项，本轮未启动")
    if cooking.get("reason"):
        parts.append(f"补做说明：{cooking['reason']}")
    return "；".join(parts)


def get_replenish_result(task_id):
    """只返回本进程最近任务的回报副本，不从旧存档恢复交易指令。"""
    return deepcopy(_RESULTS.get(task_id))


def _enabled(context, name):
    node = context.get_node_data(name)
    if not isinstance(node, dict):
        raise ValueError(f"补充阶段所需节点不可读: {name}")
    return node.get("enabled", True) and node.get("max_hit", 2 ** 32 - 1) != 0


def _gold(context):
    """已确认商店列表后连续两帧核对金币；不使用旧存档金币或倍率。"""
    values = []
    for _ in range(2):
        if context.tasker.stopping:
            raise RuntimeError("任务已停止")
        image = context.tasker.controller.post_screencap().wait().get()
        if image is None or not image.size:
            raise RuntimeError("补买预算截图失败")
        result = context.run_recognition("Agt_BuyQuantity_Gold_Ocr", image)
        if result is None or not result.hit:
            raise RuntimeError("补买预算金币未读清")
        texts = [item.get("text", "") if isinstance(item, dict) else item.text
                 for item in result.filtered_results]
        values.append(parse_money(texts))
    if values[0] != values[1]:
        raise RuntimeError("补买预算金币读数仍在变化")
    return values[0]


def run_replenishment(context, task_id, config):
    """return_ok 为假表示半路停下：外层据此不记本周③完成，后面的阶段照跑；内部不调用自身。"""
    report = {"status": "skipped", "return_ok": True, "task_id": task_id}
    if not isinstance(config, dict):
        raise ValueError("补充主控参数必须为对象")
    budget = config.get("budget")
    percent = validate_profit_surrender_percent(config.get("profit_surrender_percent", DEFAULT_PROFIT_SURRENDER_PERCENT))
    dry_run = config.get("dry_run", False)
    if budget is not None and (type(budget) is not int or budget < 0):
        raise ValueError("补买预算必须为非负整数或null（使用当前金币）")
    if type(dry_run) is not bool:
        raise ValueError("dry_run必须为布尔值")
    if context.tasker.stopping:
        return {**report, "status": "stopped", "return_ok": False, "reason": "task_stopping"}
    if not sync_from_context(context, where="ArbitrageReplenishController"):
        return {**report, "status": "stopped", "return_ok": False, "reason": "账号同步失败"}
    if not cooking_stage_active(task_id) or not _enabled(context, "Arbitrage_Cooking_Replenish"):
        return {**report, "reason": "本轮料理阶段未执行或补买关闭"}
    if budget == 0:
        return {**report, "reason": "补买预算为0"}
    bag_run_id = get_bag_scan_run(task_id)
    if not bag_run_id:
        return {**report, "reason": "没有本任务仓检记录"}
    inventory = store.get_replenish_inventory(bag_run_id)["quantities"]
    if not inventory:
        return {**report, "reason": "没有本轮可用库存"}
    entries = replenishment_entries(context, task_id)
    sell_names = {entry.name for entry in entries if entry.enabled and entry.name}
    if not sell_names:
        return {**report, "reason": "没有可补做料理"}
    if arbitrage_market.scanning(context):
        prepared = context.run_task(arbitrage_market.SCAN_NODE)
        if prepared is None or not prepared.status.succeeded:
            return {**report, "status": "stopped", "return_ok": False, "reason": "补买行情准备失败"}
    day = market_day()
    market = arbitrage_market.today(context, day)
    if market is None:
        return {**report, "reason": "今日完整行情不可用"}
    supply = load_replenish_data()
    try:
        purchased_items = completed_purchase_items(task_id, day)
    except Exception as exc:
        purchased_items = set()
        mfaalog.warning(f"[Replenish] 常规已购依据不可用：{exc}；按库存和商店现场继续补买")
    if purchased_items:
        mfaalog.info(f"[Replenish] 按本轮最终采购名单排除已购供给：{len(purchased_items)}组柜台商品")
    # 仅用有限供给总额筛是否有需求；有请求后才进店，以实读金币重算正式预算。
    ceiling = sum(discounted_purchase_price(item["price_reference"]) * min(item["daily_limit_reference"], 99999)
                  for shop in supply["shops"].values() for item in shop["items"].values())
    plan = build_replenish_plan(entries, inventory, market, supply, day=day,
                                budget=ceiling if budget is None else budget, sell_names=sell_names,
                                purchased_items=purchased_items, profit_surrender_percent=percent)
    report.update(day=day, bag_run_id=bag_run_id, plan=plan)
    if not plan["requests"]:
        _log_profit_decisions(plan)
        mfaalog.info("[Replenish] 本轮无需补买")
        return {**report, "reason": "没有符合条件的补买需求"}
    # 确定要买、进店之前过一次换日切点（U82-2）：上一次记账盘点之后跨过了 09:00 KST，补买用的是新一天的限购，
    # 先盘一次把两天切开；没跨日它什么都不做。盘完人可能在主页或箱庭，下面的 ensure_shop 照常回店。
    context.run_task("Ledger_Cutoff_Shop")
    # 行情准备可能覆盖过入口；回到补买业务时明确恢复折扣商店选路。
    if not context.set_anchor("Replenish_ShopEntry", "Arbitrage_Merchant_Entry"):
        raise RuntimeError("补买预算进店入口设置失败")
    ensure_shop(context)
    available_gold = _gold(context)
    if market_day() != day:
        return {**report, "reason": "日期已刷新，旧日计划取消"}
    inventory = store.get_replenish_inventory(bag_run_id)["quantities"]
    plan = build_replenish_plan(entries, inventory, market, supply, day=day,
                                budget=available_gold if budget is None else min(budget, available_gold),
                                sell_names=sell_names, purchased_items=purchased_items, profit_surrender_percent=percent)
    report["plan"] = plan
    planned_cooking = tuple(plan["cook_today_candidates"])
    _log_profit_decisions(plan)
    if plan["requests"]:
        mfaalog.info("[Replenish] 本轮补买计划（按原价减60%限价，数量与金额为预计值）：\n" + "\n".join(
            f"[{row['shop_name']}] {row['item_name']} × {row['target']}，单价{row['max_unit_price']}，预计{row['budget']}金币"
            for row in plan["requests"]) + f"\n预计合计{plan['estimated_spend']}金币，本轮预算{plan['budget']}金币；"
            + "计划补做：" + ("、".join(planned_cooking) or "无"))
    else:
        mfaalog.info("[Replenish] 本轮无需补买：当前金币预算下没有可执行采购")
    bought = execute_replenish_purchases(context, plan, bag_run_id=bag_run_id, dry_run=dry_run)
    report["purchases"] = bought
    if bought["status"] == "expired":
        return {**report, "status": "skipped", "reason": "日期已刷新，取消余下旧日补买与补做"}
    if bought["status"] not in ("completed", "partial", "prepared", "empty"):
        return {**report, "status": "stopped", "return_ok": False, "reason": "补买结果未完整确认"}
    if dry_run:
        return {**report, "status": "prepared", "reason": "只调数已结束，未购买或补做"}
    cooked = execute_replenish_cooking(context, planned_cooking, day=day,
                                       bag_run_id=bag_run_id, callback_task_id=task_id)
    report["cooking"] = cooked
    if cooked["status"] == "stopped" or (cooked.get("started") and not cooked.get("returned")):
        return {**report, "status": "stopped", "return_ok": False, "reason": "补做收尾未确认"}
    report["status"] = "partial" if bought["status"] == "partial" or cooked["status"] == "incomplete" else "completed"
    return report


@AgentServer.custom_action("ArbitrageReplenishController")
class ArbitrageReplenishController(CustomAction):
    def run(self, context, argv):
        task_id = argv.task_detail.task_id
        try:
            raw = argv.custom_action_param
            config = raw if isinstance(raw, dict) else json.loads(str(raw))
            config = {**config, "budget": replenish_budget(context),
                      "profit_surrender_percent": replenish_profit_surrender(context)}
            report = run_replenishment(context, task_id, config)
        except Exception as exc:
            report = {"status": "stopped", "return_ok": False, "reason": str(exc), "task_id": task_id}
        _RESULTS[task_id] = report
        _RESULTS.move_to_end(task_id)
        while len(_RESULTS) > 16:
            _RESULTS.popitem(last=False)
        text = _summary(report)
        (mfaalog.info if report["return_ok"] else mfaalog.warning)(text)
        if not report["return_ok"]:
            forget_cooking_done(task_id)
            if not context.tasker.stopping:
                arbitrage_round.note("③料理", f"缺料补买补做没做完：{report.get('reason') or '原因不明'}")
        return report["return_ok"]
