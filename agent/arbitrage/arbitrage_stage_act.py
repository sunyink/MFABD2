"""五阶段的显式入口：开关与路线、③ 的准备与收尾、按需仓检、本轮小结。"""

from collections import OrderedDict
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from maa.agent.agent_server import AgentServer
from maa.custom_action import CustomAction

from action.bag_scan import profile_names, run_bag_scan, unknown_text
from action.cartridge_lib import MarkCompleteAction
from utils import inventory_store as store, mfaalog
from utils.account_sync import sync_from_context
from utils.inventory_store import moment_of
from utils.persistent_store import PersistentStore
from . import arbitrage_round
from .arbitrage_catalog import discover_recipe_entries
from .arbitrage_common import node_enabled
from .arbitrage_cooking_act import get_cooking_scan_start
from .arbitrage_replenish_plan import DEFAULT_PROFIT_SURRENDER_PERCENT, load_replenish_data, validate_profit_surrender_percent
from .arbitrage_sale_plan import trust_since
from .pricelist.pricelist_store import slim_market_history


STAGES = ("Arbitrage_PreSell_Entry", "Arbitrage_BuyItem", "Arbitrage_Cooking",
          "Arbitrage_SellItem", "Arbitrage_SellMaterials")


# —— ③ 的仓检适配：缺读数的食材交给通用背包仓检，再按旧形状写本轮汇总 latest.bag ——


_BAG_RUNS = OrderedDict()


def get_bag_scan_run(task_id):
    """当前进程本任务最后一次仓检的编号；无本次扫描时不能消费旧存档汇总。"""
    return _BAG_RUNS.get(task_id)


def forget_bag_run(task_id):
    _BAG_RUNS.pop(task_id, None)


def register_bag_run(task_id, run_id):
    _BAG_RUNS[task_id] = run_id
    _BAG_RUNS.move_to_end(task_id)
    while len(_BAG_RUNS) > 16:
        _BAG_RUNS.popitem(last=False)


def bag_catalog(context) -> dict[str, str]:
    """通用仓检能盘点的食材：规范名 → 空串（沿用旧的字典形状）。物品表里的食材都能盘点，没有图标的靠点开读名。"""
    return dict.fromkeys(profile_names("ingredients"), "")


def pending_materials(catalog: dict, items: dict, since: datetime | None) -> list[str]:
    """只复用 since 之后读到、还没被作废的精确量；since 为 None（单独运行背包）就全部重查。

    since 由调用方定。没时区的读数时刻不猜，当作要重查。
    """
    pending = []
    for name in catalog:
        fact = items.get(name, {})
        quantity = fact.get("quantity")
        seen = moment_of(fact.get("quantity_observed_at"))
        if not (since is not None and fact.get("quantity_status") == "known"
                and isinstance(quantity, int) and not isinstance(quantity, bool) and quantity >= 0
                and seen is not None and seen > since):
            pending.append(name)
    return pending


def bag_summary(task_id, run_id, observed_at, required, pending, catalog, scan):
    """把通用仓检的结果折成补买读口认的旧形状；scan 为 None 表示本轮不需要进包。"""
    pending = set(pending)
    read = sorted(set((scan or {}).get("quantities") or {}) & pending)
    absent = sorted(set((scan or {}).get("absent") or []) & pending)
    errors = {name: "template_missing" for name in sorted(pending - catalog.keys())}
    if scan is not None:
        errors.update({name: reason for name, reason in (scan.get("unknown") or {}).items() if name in pending})
        if not scan.get("executed", True):
            errors["scan"] = scan.get("error") or "not_executed"
        elif scan.get("error"):
            errors["scan"] = scan["error"]
    unknown = sorted(pending - set(read) - set(absent))
    return {
        "observed_at": observed_at, "complete": not unknown,
        "read_item_names": read, "absent_item_names": absent, "unknown_item_names": unknown,
        "reused_item_names": sorted(set(required) - pending), "errors": errors,
        "pages_scanned": int((scan or {}).get("pages") or 0), "task_id": task_id, "run_id": run_id,
        "scan_id": (scan or {}).get("scan_id"),
    }


_COOKING_RUNS = OrderedDict()
_NORMAL_COMPLETED = OrderedDict()


def cooking_stage_active(task_id):
    return task_id in _COOKING_RUNS and _COOKING_RUNS[task_id] == PersistentStore._current_account_id


def _reuse_since(task_id):
    """③ 补查认哪之后读到的数：本次运行最近一次记账盘点的开始，没开记账就本任务开始（同 ①④⑤ 的出售跳过）。

    做菜前已作废这道配方用到的材料，② 买后已作废名单商品（U66），这之后还标着已知的数就是准的；
    没做菜时不必把配方材料全部重读（试跑10）。拿不到（任务起止没接上）时退回这轮做菜的开始。
    """
    try:
        since = trust_since()
    except Exception as exc:
        mfaalog.warning(f"[③仓检] 本轮盘点时刻读不到({exc})，只认做菜开始之后的读数")
        since = None
    if since is not None:
        return since
    return store.moment_of(get_cooking_scan_start(task_id))


def replenishment_entries(context, task_id):
    """按本轮已遍历且仍获准的料理补查、补买，不要求成功点进配方或做出成品。"""
    completed = _NORMAL_COMPLETED.get(task_id, {})
    if completed.get("account_id") != PersistentStore._current_account_id:
        return []
    visited = completed.get("visited_entries", set())
    return [replace(entry, enabled=entry.enabled and entry.entry in visited)
            for entry in discover_recipe_entries(context)]


@AgentServer.custom_action("ArbitrageCookingFinish")
class ArbitrageCookingFinish(CustomAction):
    def run(self, context, argv):
        if not sync_from_context(context, where="ArbitrageCookingFinish"):
            return False
        task_id = argv.task_detail.task_id
        if not cooking_stage_active(task_id):
            return False
        if argv.node_name == "Arbitrage_Cooking_ERREND":
            # 缺料时选择节点可能因颜色条件不符而完全不执行；入口已遍历仍须查料。
            # 不以completed/action.success判断入口：后继识别失败不撤销这次遍历。
            visited = {node.name for node in argv.task_detail.nodes
                       if node.name.startswith("Arbitrage_Cooking_") and node.name.endswith("_Entry")}
            _NORMAL_COMPLETED[task_id] = {"account_id": PersistentStore._current_account_id,
                                        "visited_entries": visited}
            while len(_NORMAL_COMPLETED) > 16:
                _NORMAL_COMPLETED.popitem(last=False)
            return True
        if (_NORMAL_COMPLETED.get(task_id, {}).get("account_id") != PersistentStore._current_account_id
                or task_id not in _NORMAL_COMPLETED):
            mfaalog.error("[③料理] 未到达常规制作出口，不写入本周完成记录")
            return False
        return MarkCompleteAction().run(context, argv)


def forget_cooking_done(task_id):
    """补买补做没做完时撤回「常规制作走完了」：收尾就不会把本周③记成完成，下次照跑。"""
    _NORMAL_COMPLETED.pop(task_id, None)


def _patch(context, nodes):
    if not context.override_pipeline(nodes):
        raise RuntimeError("阶段路线设置失败")


def replenish_budget(context):
    """None使用钱包余额；0明确没有预算。关闭上限时忽略隐藏输入。"""
    flags = context.get_node_object("Arbitrage_Cooking_Replenish").attach
    if type(flags.get("limit_budget")) is not bool:
        raise ValueError("补买支出上限开关必须为布尔")
    if not flags["limit_budget"]:
        return None
    value = flags.get("budget")
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is not int or value < 0:
        raise ValueError("补买支出上限必须为非负整数")
    return value


def replenish_profit_surrender(context):
    flags = context.get_node_object("Arbitrage_Cooking_Replenish").attach
    value = flags.get("profit_surrender_percent", DEFAULT_PROFIT_SURRENDER_PERCENT)
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    return validate_profit_surrender_percent(value)


_TIDIED = False


def _tidy_old_records():
    """旧版留下的两样大东西，每个进程清一次：存档里每行行情的识别明细，和 debug 里那份整个存档的拷贝。

    那份拷贝三十多兆，每段出售前后重写一遍，还会跟着日志包一起打走；现在行情查日期表，不用再收集。
    """
    global _TIDIED
    if _TIDIED:
        return
    _TIDIED = True
    try:
        if slim_market_history():
            mfaalog.info("[行情] 旧行情存档里的识别明细已清掉，存档会小很多")
        copied = Path(__file__).resolve().parents[2] / "debug" / "custom.log.arbitrage_market.json.log"
        copied.unlink(missing_ok=True)
    except Exception as exc:
        mfaalog.debug(f"[行情] 旧行情记录没能清理：{exc}")


@AgentServer.custom_action("ArbitrageStagePrepare")
class ArbitrageStagePrepare(CustomAction):
    def run(self, context, argv):
        try:
            arbitrage_round.begin(argv.task_detail.task_id)
            _tidy_old_records()
            active = [index for index, name in enumerate(STAGES, 1) if node_enabled(context, name)]
            route = context.get_node_object("Agt_Arbitrage_StageConfig").attach["start_next"]
            _patch(context, {"Arbitrage_StagePrepare": {"next": ["[JumpBack]Arbitrage_Archive_Begin", *route] if active else []}})
            mfaalog.info(f"[Arbitrage] 本轮阶段：{active}" if active else "[Arbitrage] 五个阶段全部关闭，直接结束")
            return True
        except Exception as exc:
            mfaalog.error(f"[Arbitrage] 阶段配置不可读：{exc}")
            return False


@AgentServer.custom_action("ArbitrageCookingPrepare")
class ArbitrageCookingPrepare(CustomAction):
    def run(self, context, argv):
        try:
            if not sync_from_context(context, where="ArbitrageCookingPrepare"):
                return False
            task_id = argv.task_detail.task_id
            _COOKING_RUNS.pop(task_id, None)
            _NORMAL_COMPLETED.pop(task_id, None)
            entries = [entry for entry in discover_recipe_entries(context) if entry.enabled]
            if not entries:
                _patch(context, {"Arbitrage_Cooking": {"next": []}})
                mfaalog.info("[③料理] 制作名单为空，跳过制作、仓检和补买补做")
                return True
            _COOKING_RUNS[argv.task_detail.task_id] = PersistentStore._current_account_id
            _COOKING_RUNS.move_to_end(argv.task_detail.task_id)
            while len(_COOKING_RUNS) > 16:
                _COOKING_RUNS.popitem(last=False)
            replenish = node_enabled(context, "Arbitrage_Cooking_Replenish")
            need_inventory = replenish and replenish_budget(context) != 0
            _patch(context, {"Arbitrage_BagStockScan": {"enabled": need_inventory}})
            mfaalog.info(f"[③料理] 已选{len(entries)}道；缺料补买补做={'开启' if replenish else '关闭'}")
            return True
        except Exception as exc:
            mfaalog.error(f"[③料理] 准备失败：{exc}")
            return False


@AgentServer.custom_action("ArbitrageBagScan")
class ArbitrageBagScan(CustomAction):
    """③仓检：算本轮还缺有效读数的食材，交给通用背包仓检读取，再按旧形状写本轮汇总。"""

    def run(self, context, argv):
        task_id = argv.task_detail.task_id
        forget_bag_run(task_id)
        try:
            if not sync_from_context(context, where="ArbitrageBagScan"):
                return False
            if not cooking_stage_active(task_id) or not node_enabled(context, "Arbitrage_Cooking_Replenish"):
                return True
            data = load_replenish_data()
            # 读取常规制作及材料保护之后的最终状态，不能重新开启被跳过的料理。
            entries = [entry for entry in replenishment_entries(context, task_id) if entry.enabled]
            required = {name for entry in entries if entry.name in data["recipes"]
                        for name in data["recipes"][entry.name]["ingredients"]}
            catalog = bag_catalog(context)
            since = _reuse_since(task_id)
            pending = pending_materials(dict.fromkeys(sorted(required)), store.get_inventory_items(), since)
            scan = sorted(set(pending) & catalog.keys())
            basis = f"（沿用 {since.astimezone():%H:%M:%S} 之后的读数）" if since is not None else "（没有可沿用的读数）"
            mfaalog.info(f"[③仓检] 配方需要{len(required)}项，需进背包核对{len(scan)}项{basis}")
        except Exception as exc:
            mfaalog.error(f"[③仓检] 准备失败：{exc}")
            return False
        run_id, observed_at, result = uuid4().hex, store.utc_now(), None
        register_bag_run(task_id, run_id)
        try:
            # 料理可能已消耗这些材料：开扫前先作废旧量，读不到的保持未知，不沿用旧数。
            if not store.invalidate_inventory_quantities(pending, "bag_scan_pending"):
                raise RuntimeError("待补查库存未能标记为未知")
            if scan:
                result = run_bag_scan(context, label="套利料理后补查", targets=scan)
        except Exception as exc:
            result = {"executed": False, "error": str(exc)}
            mfaalog.warning(f"[③仓检] 补查提前结束：{exc}")
        finally:
            summary = bag_summary(task_id, run_id, observed_at, required, pending, catalog, result)
            try:
                if not store.save_bag_stock_summary(summary):
                    mfaalog.error("[③仓检] 补查汇总写入失败")
            except Exception as exc:
                mfaalog.error(f"[③仓检] 补查汇总存档异常：{exc}")
        mfaalog.info(f"[③仓检] 已读 {len(summary['read_item_names'])}，确认没有 {len(summary['absent_item_names'])}，"
                     f"仍未知 {len(summary['unknown_item_names'])}，完整={summary['complete']}")
        if summary["unknown_item_names"]:
            reasons = {name: summary["errors"].get(name, "not_scanned") for name in summary["unknown_item_names"]}
            mfaalog.info(f"[③仓检] 未知（不判 0）—— {unknown_text(reasons)}")
        # 允许继续补买与出售；业务是否完整只看持久化汇总 complete，页面由下一阶段自行恢复。
        return True


@AgentServer.custom_action("ArbitrageRunSummary")
class ArbitrageRunSummary(CustomAction):
    """只打日志，恒为成功。

    py 里没做成的事当场就记了账；pipeline 自己走掉的出口由本节点的 attach 说明，不必在那些节点上挂动作：
      reached      {节点名: [阶段名, 说明]}            走到过这个节点＝这件事没做成
      must_reach   {入口节点: [收尾节点, 阶段名, 说明]}  进过入口却没到过收尾＝半路退栈了
    """

    def run(self, context, argv):
        try:
            rules = context.get_node_object(argv.node_name).attach
            visited = {node.name for node in argv.task_detail.nodes}
            for node, (stage, text) in rules.get("reached", {}).items():
                if node in visited:
                    arbitrage_round.note(stage, text)
            for entry, (end, stage, text) in rules.get("must_reach", {}).items():
                if entry in visited and end not in visited:
                    arbitrage_round.note(stage, text)
        except Exception as exc:
            mfaalog.warning(f"[Arbitrage] 小结没能核对各阶段走到哪：{exc}")
        lines = sorted(arbitrage_round.notes(), key=lambda line: line[:1])      # ①②③④⑤ 按阶段归在一起
        if lines:
            mfaalog.warning(f"[Arbitrage] 本轮小结：{len(lines)} 件事没做成，其余照常\n" + "\n".join(f"· {line}" for line in lines))
        else:
            mfaalog.info("[Arbitrage] 本轮小结：没有记到没做成的事")
        return True
