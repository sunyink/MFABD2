"""仓检后的单次补充阶段：计划、补买、必要补做；最终出售仍由原Hub派发。"""

from collections import Counter, OrderedDict
from copy import deepcopy
import json

from maa.agent.agent_server import AgentServer
from maa.custom_action import CustomAction

from .arbitrage_buy_precise import parse_money
from .arbitrage_replenish_buy import ensure_shop, execute_replenish_purchases
from .arbitrage_replenish_cook import execute_replenish_cooking
from .arbitrage_flow import (cooking_stage_active, forget_cooking_done, replenish_budget, replenish_profit_surrender,
                             replenishment_entries)
from .bag_stock import get_bag_scan_run
from arbitrage import arbitrage_market, arbitrage_round
from utils import arbitrage_store as store, mfaalog
from utils.account_sync import sync_from_context
from utils.arbitrage_replenish_data import discounted_purchase_price, load_replenish_data
from utils.arbitrage_replenish_plan import build_replenish_plan
from utils.arbitrage_replenish_profit import DEFAULT_PROFIT_SURRENDER_PERCENT, validate_profit_surrender_percent
from utils.arbitrage_purchase_lists import completed_purchase_items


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
    day = store.market_day()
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
    if store.market_day() != day:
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
