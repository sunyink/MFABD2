"""出售：主控（卖什么、去哪、失败怎么办），和单样出售的记录、柜台内查找与续批。点击「出售」只由 Pipeline 执行。"""

import json
from copy import deepcopy
from uuid import uuid4

from maa.agent.agent_server import AgentServer
from maa.context import Context
from maa.custom_action import CustomAction

from utils import inventory_store as store, mfaalog
from utils.account_sync import sync_from_context
from utils.inventory_store import get_inventory_items
from utils.name_i18n import canon
from utils.ocr_item_name import has_unconfirmed_item_name
from utils.persistent_store import PersistentStore
from . import arbitrage_gold_act as gold, arbitrage_quantity_act as quantity, arbitrage_round
from .arbitrage_calendar import PEAK_PERCENT, market_day
from .arbitrage_catalog import (
    card_index, card_key, card_title, cartridge_identity as _cart_identity, recipe_item_names, words_for_label,
)
from .arbitrage_market import log_peaks, today as today_market
from .arbitrage_policy import read_material_reserve_policy
from .arbitrage_round import calendar_refuted, lock_card, locked_cards, note
from .arbitrage_sale_plan import known_within, next_stop, trust_since
from .arbitrage_sale_state import (
    LOCKED_REASON, MISSING_REASON, UNSEEN_REASON, SaleBatch, get_batch, put_batch, take_batch,
)


_SELL_ITEM_LIST = "Arbitrage_Sell_Item_ListTraverse"
_SELL_ITEM_OCR = "Agt_<Sell_Item>_Ocr"
_SELL_ITEM_OCR_SCORE = "Agt_<Sell_Item>_OcrScore"
_SELL_ITEM_TEMPLATE = "Agt_<Sell_Item>_Tmp"
_SELL_NAME_SLOTS = "Agt_SellList_NameSlot"
_OPEN_SHOP = "Arbitrage_Sale_EnsureShop"        # 打开出售页，走到 _SHOP_READY 才算就绪
_SHOP_READY = "Arbitrage_Sale_Shop_PostOcr"
_SORTED = "Agt_SellList_Sorted"                 # 出售列表的排序今天确认过
_SORT_CHECK = "Arbitrage_ItemList_Sorting_Entry"  # 去确认排序的入口，任务内限一次
SCORE_MIN = 0.6      # 卡带选中组组分低于此=低置信,打WRN(实录错读曾得0.51,正确读数更高,#B)
SALE_RETRIES = 2     # 每个阶段最多几样东西能排到队尾再试一次
SHOP_REPAIRS = 3     # 每个阶段最多重新打开几次出售页；再多说明不是偶然，收工走人


# 卖出验证(2026-08-06 改)：金币不再由主控在派发前后自测,改由链内 A/B 两个动作节点测量,
# 主控只取结论 —— 时序契约见 arbitrage_gold_act.py。主控那对读数跨越整条出售链,时间窗长且看不见
# 链条内部走到哪一步、卖了几件;链内测点贴着出售动作,还能覆盖连续出售的多件累计。
# run_task 成功只证明框架返回；实际成交由报价等额金币证据或一次库存回读确认。
def _sell_item_override(context: Context, item_name: str, *, name_slots: bool = True) -> dict:
    """商品全名OCR按置信度择优，未命中才试模板；不改变卡带匹配顺序。

    出售列表按类型标签逐卡读名字框（name_slots）；精准补买的购买列表版式不同，关掉。
    """
    param = {"node": _SELL_ITEM_OCR, "item_name": canon(item_name)}
    if name_slots:
        param["name_slots"] = _SELL_NAME_SLOTS
    result = {
        # Name correction must run before target filtering; exact expected words
        # otherwise discard mixed-script/one-character candidates in native OCR.
        _SELL_ITEM_OCR: {"expected": []},
        _SELL_ITEM_OCR_SCORE: {"custom_recognition": "OCRItemName", "custom_recognition_param": param},
        _SELL_ITEM_LIST: {"any_of": [_SELL_ITEM_OCR_SCORE]},
    }
    try:
        node = context.get_node_object(_SELL_ITEM_TEMPLATE)
        attach = getattr(node, "attach", None) or {}
        templates = attach.get("templates", {})
        matched = [value for key, value in templates.items() if canon(key) == canon(item_name)]
        if len(matched) != 1:
            return result
        paths = matched[0]
        paths = [paths] if isinstance(paths, str) else paths
        if (not isinstance(paths, list) or not paths
                or any(not isinstance(path, str) or not path.strip() for path in paths)):
            raise ValueError("模板配置必须是非空路径或路径列表")
        result[_SELL_ITEM_TEMPLATE] = {"template": list(paths)}
        result[_SELL_ITEM_LIST]["any_of"].append(_SELL_ITEM_TEMPLATE)
    except Exception as exc:
        mfaalog.warning(f"[Arbitrage] [{item_name}] 出售模板配置不可用，仅使用OCR: {exc}")
    return result


def _task_ok(detail) -> bool:
    """run_task 的返回值判成败。

    它返回 Optional[TaskDetail],而 **TaskDetail 对象恒为真值** —— 直接 `if detail`
    只测得出"任务提没提上去",测不出"它跑成没跑成"。本文件已因此栽过两次(翻页段把
    TaskDetail 当 bool 导致"滑不动"完全不可见;派发段 `elif sell_result` 让失败分支
    几乎不可达),故收成一处,新代码一律走这里。
    """
    return detail is not None and detail.status.succeeded


def _load_recipe_names() -> frozenset:
    """料理类别名录（arbitrage_catalog 那一份，这里不另读文件）；读不到时返回空集。

    空集对 ①④ 是没东西可卖——宁可不卖也不猜类别；对 ⑤ 只是少了「不是料理」这层排除，材料直卖资格表照常把关。
    读不成不记住，下一次出售再读；每次出售只调一次，报错也只报一行。
    """
    try:
        return recipe_item_names()
    except Exception as exc:
        mfaalog.error(f"[Arbitrage] ❌ 料理类别名录加载失败({exc})：①④本轮不卖料理，⑤不再按名录排除料理")
        return frozenset()


def _reason(outcome) -> str:
    """这一样没卖成的原因：主控给的，或最后一批留下的。"""
    return outcome.get("reason") or (outcome.get("batches") or [{}])[-1].get("reason") or "没取得结果"


def _action_params(argv) -> dict:
    """解析动作参数；卖哪一类写错了绝不猜。"""
    raw = getattr(argv, "custom_action_param", None)
    if not raw:
        return {}
    params = raw if isinstance(raw, dict) else json.loads(str(raw))
    if not isinstance(params, dict):
        raise ValueError("custom_action_param 必须是对象")
    if params.get("mode", "sell") != "sell":
        raise ValueError(f"mode={params['mode']!r} 非法，出售主控只负责出售")
    if params.get("sale_scope", "recipes") not in ("recipes", "materials"):
        raise ValueError("sale_scope必须为recipes或materials")
    return params


@AgentServer.custom_action("ArbitrageSellController")
class ArbitrageSellController(CustomAction):
    """①④⑤ 的出售主控。

    一样没卖成只影响它自己，原因记进本轮小结；参数合法就返回成功，让节点照常去退店。
    """

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        try:
            params = _action_params(argv)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            mfaalog.error(f"[Arbitrage] ❌ 出售主控参数非法({exc})，为避免误卖已中止")
            return False

        stage = params.get("stage", "")
        mfaalog.info(f"[Arbitrage] 🚀 商店套利-出售主控器启动{f'（{stage}）' if stage else ''}")
        if not sync_from_context(context, where="ArbitrageSellController"):
            note(stage, "存档号认不出，没有出售")
            return True
        if not context.set_anchor("Replenish_ShopEntry", "Arbitrage_Merchant_NoDiscount_Entry"):
            mfaalog.debug("[Arbitrage] 出售进店入口设置失败")
        completed = self._sell(context, params)
        # 整轮出售正常收尾才清锚；子流程、停止均保留选路。
        if completed and not context.tasker.stopping:
            if not context.set_anchor("Replenish_ShopEntry", ""):
                mfaalog.debug("[Arbitrage] 出售结束后清理进店入口失败")
        return completed

    def _sell(self, context: Context, params: dict) -> bool:
        """①④ 卖料理（保留 0），⑤ 卖多余材料（按保留量）。恒返回 True：没卖成的在小结里说。"""
        stage = params.get("stage", "")
        recipes_only = params.get("sale_scope", "recipes") == "recipes"
        reserves = self._reserves(context, recipes_only, stage)
        # 收购价每天韩国时间 0 点换日。查日期表的按新的一天重排接着卖；实扫的行情只有那一天的，到此为止。
        while reserves and self._sell_day(context, reserves, recipes_only, stage):
            mfaalog.info("[Arbitrage] 🕛 过了韩国时间 0 点，按新的一天重新安排")
        return True

    @staticmethod
    def _reserves(context: Context, recipes_only: bool, stage: str) -> dict:
        """{准许卖的东西: 保留几个}；没有可卖的、设置读不到（已记账）时为空。"""
        recipes = _load_recipe_names()
        if recipes_only:
            if not recipes:
                note(stage, "料理名录读不到，没有出售料理")
            return {name: 0 for name in recipes}
        try:
            policy = read_material_reserve_policy(context)
            reserves = {name: policy.reserve_for(name) for name in policy.sale_eligible
                        if name not in recipes and policy.reserve_for(name) >= 0}
            mfaalog.info(f"[⑤材料] {policy.describe()}；仅峰值出售超过保留量的部分")
        except Exception as exc:
            note(stage, f"材料保留设置读不到（{exc}），没有出售材料")
            return {}
        if not reserves:
            mfaalog.info("[Arbitrage] 当前没有获准出售的材料")
        return reserves

    def _sell_day(self, context: Context, reserves: dict, recipes_only: bool, stage: str) -> bool:
        """按当天的行情卖一轮。返回 True 表示中途换了日、可以按新的一天再来一轮。"""
        day = market_day()
        try:
            market = today_market(context, day)
        except Exception as exc:
            market = None
            mfaalog.warning(f"[Arbitrage] 读不到今天的行情({exc})")
        if not market or not market.get("complete"):
            note(stage, "没有今天的行情，没有出售")
            return False
        from_calendar = market.get("source") == "calendar"
        if from_calendar and calendar_refuted():
            note(stage, "日期表这一轮已经和柜台对不上，没有出售；可以打开「实扫价目表」再跑一次")
            return False
        log_peaks(f"日期表 {day}" if from_calendar else "今日完整行情存档", market)
        unread = [name for name in market.get("unconfirmed_prices") or [] if canon(name) in reserves]
        if unread:
            note(stage, f"价目表上金额没读准、说不准今天是不是最高价，没有出售：{'、'.join(unread)}")

        targets = self._targets(market, reserves, stage)
        if not targets:
            # 名称未确认的行本就进不了出售目标；最坏是漏卖读歪的那件，不会卖错，提示后照常收工
            if not market.get("names_complete", True):
                mfaalog.warning(f"[Arbitrage] 有未确认商品名已跳过，未据此出售："
                                f"{', '.join(market.get('unconfirmed_names') or [])}")
            mfaalog.info("[Arbitrage] 💤 今日无符合条件的最高价商品，收工！")
            return False
        targets, skipped = self._drop_nothing_to_sell(targets, day)
        if not targets:
            mfaalog.info(f"[Arbitrage] 💤 今日峰值{'料理' if recipes_only else '材料'}都没得卖，不去柜台：{', '.join(skipped)}")
            return False
        names = [target["name"] for target in targets]
        mfaalog.info(f"[Arbitrage] 🛒 确认共 {len(targets)} 项物品待出售: {', '.join(names)}")
        if not self._open_shop(context):
            if not context.tasker.stopping:
                note(stage, f"打不开出售页，没有出售：{'、'.join(names)}")
            return False

        done = self._sell_targets(context, targets, day, stage, from_calendar)
        if done["left"] and not from_calendar:
            note(stage, f"价目表换日了（韩国时间 0 点），剩下的没卖：{'、'.join(done['left'])}")
        self._report(done, len(targets), skipped)
        return bool(done["left"]) and from_calendar

    def _targets(self, market: dict, reserves: dict, stage: str) -> list:
        """今天到最高价、又准许卖的：[{"name", "reserve", "price": 最高单价, "counters": [(卡带标题, 倍率), …]}]。"""
        targets = []
        for item in market["items"]:
            if (not item.get("is_max_price") or canon(item["name"]) not in reserves
                    or not item.get("name_confirmed", True)
                    or item.get("price_read_basis") in ("unconfirmed_price", "observation_conflict")):
                continue
            counters = item.get("counters") or self._scanned_counter(item, stage)
            if counters:
                targets.append({"name": item["name"], "reserve": reserves[canon(item["name"])],
                                "price": item.get("peak_price"), "counters": [tuple(pair) for pair in counters]})
        return targets

    def _scanned_counter(self, item: dict, stage: str) -> list:
        """实扫的一行说去哪张卡带、今天什么倍率。没读准的不派发，免得进错柜台空跑，记进小结。"""
        raw, rate = item.get("target_cartridge", ""), item.get("current_rate")
        # 旧缓存也必须解析为完整类型和有效编号；语言切换不影响柜台身份。编号有冲突的不拿月度编号或异议候选补派。
        identity = _cart_identity(raw)
        if identity is None or item.get("cart_conflict"):
            note(stage, f"{item['name']}：价目表没读准去哪张卡带"
                        f"（{item.get('cartridge_read_basis', 'unknown')}，读数「{raw}」）")
            return []
        if type(rate) is not int or not 0 < rate < 1000:
            note(stage, f"{item['name']}：价目表没读准今天的倍率")
            return []
        # 编号冲突已经阻止派发；低类型分只提示，交易条件仍在子页独立核对。
        if item.get("cart_score", 1.0) < SCORE_MIN:
            mfaalog.warning(f"[Arbitrage]   ⚠️ [{item['name']}] 卡带识别可疑(组分{item.get('cart_score', 0):.2f})，"
                            f"将在子页核对名称、价格和本批数量")
        key = card_key(*identity)
        return [(card_title(key) if key else raw, rate)]

    @staticmethod
    def _report(done: dict, total: int, skipped: list) -> None:
        if done["failed"]:
            mfaalog.warning(f"[Arbitrage] ⚠️ 本轮 {len(done['failed'])}/{total} 项未完成出售：{', '.join(done['failed'])}")
        parts = []
        if done["sold"]:
            parts.append(f"实际售出 {len(done['sold'])} 项：{', '.join(done['sold'])}")  # noqa: RUF001
        if done["failed"]:
            parts.append(f"{len(done['failed'])}项未完成出售")
        if done["empty"]:
            parts.append(f"{len(done['empty'])}项无可卖数量")
        if done["unseen"]:
            parts.append(f"{len(done['unseen'])}项{UNSEEN_REASON}（多半没货；日期表今天还没核实过，不记成库存 0）")
        if done["locked"]:
            parts.append(f"{len(done['locked'])}项{LOCKED_REASON}，已跳过")  # noqa: RUF001
        if skipped:
            parts.append(f"{len(skipped)}项没得卖、没去柜台")
        if parts:
            mfaalog.info(f"[Arbitrage] 本轮{'，'.join(parts)}")  # noqa: RUF001
        else:
            mfaalog.info(f"[Arbitrage] ➖ 本轮 {total} 项待售,一项都未及处理(多半是收到停止指令)。")

    def _sell_targets(self, context: Context, targets: list, day: str, stage: str, from_calendar: bool) -> dict:
        """逐样去卖，返回 {"sold"/"failed"/"empty"/"unseen"/"locked"/"left": [名字]}。

        按柜台列表从上到下走一趟，不必每样都先滑回顶上；没解锁的卡带记下来，有别的卡带可去就换一张。
        没卖成、又确定没点过「出售」的，最后从头找一遍再试一次；点过但金币没核上的不重来，免得卖两回。
        卖完一样人不在出售页就重新打开。存档号出问题、日期表对不上、回不去出售页时提前收工；
        left 是中途换日还没轮到的。
        """
        done = {"sold": [], "failed": [], "empty": [], "unseen": [], "locked": [], "left": []}
        queue, again = list(targets), []
        at, turn, repairs, retries = None, 0, 0, 0       # at：列表现在停在第几张卡带，不知道就 None

        def names(rows):
            return [row["name"] for row in rows]

        def give_up(reason):
            rest = "、".join(names(queue + again))
            note(stage, reason + (f"，剩下的没卖：{rest}" if rest else ""))
            done["failed"] += names(queue + again)

        while (queue or again) and not context.tasker.stopping:
            if market_day() != day:
                done["left"] = names(queue + again)
                break
            row = queue or again
            stop = next_stop(row, locked_cards(), at if queue else None)
            if stop is None:                             # 剩下的能去的卡带都没解锁
                for name in names(row):
                    done["locked"].append(name)
                    mfaalog.info(f"[Arbitrage] [{name}] {LOCKED_REASON}，已跳过")  # noqa: RUF001
                row.clear()
                continue
            target, card, rate, onward = stop
            row.remove(target)
            name, retried = target["name"], row is again
            if not retried and name not in done["sold"]:
                turn += 1
            label = "再试一次" if retried else f"正在执行 {min(turn, len(targets))}/{len(targets)}"
            mfaalog.info(f"[Arbitrage] 👉 {label}: 前往 [{card}] 售卖 [{name}]，今天倍率 {rate}%")
            outcome = self._sell_one(context, target, card, rate, onward, from_calendar)
            status, reason = outcome["status"], _reason(outcome)
            rows = outcome.get("batches") or []
            trusted = outcome.get("account_ok", True)
            at = card_index(card) if outcome["page_ok"] and reason != MISSING_REASON else None
            if outcome["actual_quantity"]:
                mfaalog.info(f"[Arbitrage] [{name}] 已确认卖出{outcome['actual_quantity']}个")
                if from_calendar:
                    self._warn_new_price(target, rows)
            if (outcome["actual_quantity"] or status == "confirmed") and name not in done["sold"]:
                done["sold"].append(name)
            if status == "skipped" and reason == LOCKED_REASON:
                lock_card(card)
                row.append(target)                       # 有别的卡带可去就换一张，没有的话由上面收尾
            elif status == "skipped" and reason == UNSEEN_REASON:
                done["unseen"].append(name)
            elif status == "skipped":
                done["empty"].append(name)
                mfaalog.info(f"[Arbitrage] [{name}] 当前无可卖数量")
            elif (status == "rejected" and trusted and not retried and retries < SALE_RETRIES
                    and not any(batch.get("mismatch") for batch in rows)):
                retries += 1
                again.append(target)
                mfaalog.warning(f"[Arbitrage] [{name}] 没卖成（{reason}），先卖别的，最后再试一次")
            elif status != "confirmed":
                done["failed"].append(name)
                unsure = any(batch.get("uncertain") for batch in rows)
                note(stage, f"{name}：{reason}" + ("，成交没核上，不再重卖" if unsure else "（试了两次）" if retried else ""))
            if not trusted:
                give_up("存档号认不出或中途变了，停止出售")
                break
            if from_calendar and calendar_refuted():
                give_up("日期表和柜台连着对不上，多半过期了，停止按表出售；可以打开「实扫价目表」再跑一次")
                break
            if (queue or again) and not outcome["page_ok"] and not context.tasker.stopping:
                repairs += 1
                mfaalog.info("[Arbitrage] 🔧 人不在出售页，重新打开后接着卖")
                if repairs > SHOP_REPAIRS or not self._open_shop(context):
                    give_up("回不到出售页")
                    break
        return done

    def _sell_one(self, context: Context, target: dict, card: str, rate: int, onward: bool, from_calendar: bool) -> dict:
        """派发一样东西：去 card，按 rate 核价。"""
        name = target["name"]
        try:
            override = _sell_item_override(context, name)
            override["Arbitrage_Sell_PackShopSwich"] = {"expected": words_for_label(context, card)}
            override["Arbitrage_Sell_Item_Price_MaxCheck"] = {"expected": f"{rate}%"}
            # 平日 117%、118% 的低价货，靠「舍去小数后等于最高价」才卖：底价一变就不一定了，所以连单价一起核。
            unit_price = target["price"] if from_calendar and rate < PEAK_PERCENT else None
            return execute_sale_item(context, name, override, reserve=target["reserve"], onward=onward,
                                     from_calendar=from_calendar, unit_price=unit_price)
        except Exception as exc:
            mfaalog.error(f"[Arbitrage] [{name}] 出售主控异常：{exc}")
            return {"status": "unknown", "actual_quantity": 0, "page_ok": False, "reason": f"出售中途出错：{exc}"}

    @staticmethod
    def _warn_new_price(target: dict, rows: list) -> None:
        """120% 那天单价和表里不同也照卖（那就是最高价），但说明游戏调过价，表该更新了。"""
        for proof in (proof for row in rows for proof in row.get("proofs") or []):
            selected, total = proof.get("selected"), proof.get("quoted_total")
            if selected and total and total != selected * target["price"]:
                mfaalog.warning(f"[Arbitrage] [{target['name']}] 柜台单价 {total / selected:g}，日期表里的最高价是 "
                                f"{target['price']}：游戏可能调过价，日期表该更新了")
                return

    @staticmethod
    def _open_shop(context: Context) -> bool:
        """打开出售页：有东西要卖才进店；卖到一半页面乱了也用它回去。"""
        detail = context.clone().run_task(_OPEN_SHOP)
        return _task_ok(detail) and any(node.name == _SHOP_READY and node.completed for node in detail.nodes)

    @staticmethod
    def _drop_nothing_to_sell(targets: list, day: str) -> tuple[list, list]:
        """没得卖的不去柜台：读到的数不超过保留量（①④ 料理保留 0，⑤ 材料按保留量，U62、U63）；
        或这一轮前面的阶段在柜台没见到、之后也没再做。

        库存记录读不到就不靠它判断，照旧去柜台核对。
        """
        reserves = {t["name"]: t["reserve"] for t in targets}
        try:
            since = trust_since()
            skipped = known_within(reserves, get_inventory_items(), since) if since else {}
        except Exception as exc:
            mfaalog.warning(f"[Arbitrage] 库存记录读不到({exc})，照旧逐家柜台核对")
            skipped = {}
        for name, (source, seen, quantity) in skipped.items():
            basis = f"（{source}，{seen.astimezone():%H:%M:%S}）"
            if quantity == 0:
                mfaalog.info(f"[Arbitrage] [{name}] 库存记录为 0{basis}，不去柜台")
            else:
                mfaalog.info(f"[Arbitrage] [{name}] 库存记录 {quantity}{basis}，不超过保留 {reserves[name]}，不去柜台")
        seen = arbitrage_round.absent_names(day)
        absent = [name for name in reserves if name not in skipped and canon(name) in seen]
        for name in absent:
            mfaalog.info(f"[Arbitrage] [{name}] 这一轮在柜台没见到，之后也没再做，不去柜台")
        gone = [*skipped, *absent]
        return [t for t in targets if t["name"] not in gone], gone


_QUANTITY = "Arbitrage_Sell_Item_Quantity"
_LIST = "Arbitrage_Sell_Item_ListTraverse"
_EXIT = "Arbitrage_Sell_Item_BatchExit"
_END = "Arbitrage_Sell_Item_BatchEnd"
_FAILED = "Arbitrage_Sell_Item_BatchExitFailed"
_LOCKED = "Arbitrage_Sell_PackShopSwich_Locked"
_MISSING = "Arbitrage_Sell_Pack_Missing"


def check_scope(context, batch):
    if context.tasker.stopping:
        raise RuntimeError("出售任务已停止")
    if not sync_from_context(context, where="sale_batch"):
        raise RuntimeError("出售账号不可确认")
    if PersistentStore._current_account_id != batch.account_id:
        raise RuntimeError("出售期间账号已改变")
    if market_day() != batch.day:
        raise RuntimeError("出售期间价目表已换日，停止旧日计划")


def _batch(argv):
    raw = argv.custom_action_param
    params = raw if isinstance(raw, dict) else json.loads(raw or "{}")
    return get_batch(params.get("request_id"))


def gold_proof(detail):
    """从本次识别证据取原值，不在确认动作中再次截图读金币。"""
    raw = getattr(detail, "raw_detail", None)
    if not isinstance(raw, dict):
        raise ValueError("金币识别缺少原始证据")
    pending = [raw]
    for _ in range(32):
        if not pending:
            break
        value = pending.pop()
        if isinstance(value, dict):
            if all(key in value for key in ("before", "after", "delta", "direction")):
                return {key: value[key] for key in ("before", "after", "delta")}
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    raise ValueError("金币识别证据没有本批差额")


@AgentServer.custom_action("ArbitrageSaleConfirmed")
class ArbitrageSaleConfirmed(CustomAction):
    def run(self, context, argv):
        batch = None
        try:
            batch = _batch(argv)
            check_scope(context, batch)
            batch.confirm(gold_proof(argv.reco_detail))
            mfaalog.info(f"[Arbitrage] [{batch.request['item_name']}] 本批报价核对通过，"
                         f"确认卖出{batch.actual_quantity}个，剩余{batch.inventory_after}个")
            return True
        except Exception as exc:
            if batch is not None:
                batch.fail(exc)
            mfaalog.warning(f"[Arbitrage] 出售金额确认异常：{exc}")
            return False


@AgentServer.custom_action("ArbitrageSaleMismatch")
class ArbitrageSaleMismatch(CustomAction):
    def run(self, context, argv):
        batch = None
        try:
            batch = _batch(argv)
            check_scope(context, batch)
            if not batch.retry():
                mfaalog.warning(f"[Arbitrage] [{batch.request['item_name']}] {batch.reason}，"
                                "成交数量未知，停止该物品")
                return False
            # 回读原库存不再依赖旧金币基准；如需补卖，开窗前会记录新基准。
            gold.clear_verdict()
            quantity.take_result(batch.request["request_id"])
            mfaalog.warning(f"[Arbitrage] [{batch.request['item_name']}] 金币差额与报价未核对，"
                            "切购买→出售回顶，只核对并补试一次")
            return True
        except Exception as exc:
            if batch is not None:
                batch.fail(exc)
            mfaalog.warning(f"[Arbitrage] 出售补试未执行：{exc}")
            return False


@AgentServer.custom_action("ArbitrageSaleSearch")
class ArbitrageSaleSearch(CustomAction):
    """只查已确认回顶的首屏：食物材料混排、按溢价率从高到低，拥有 0 的不显示，今天到最高价的首屏没有就是没货。

    前提是排序对。今天没确认过就不下结论，当这一样没卖成，并放排序确认再来一次（下一样，或最后那次重试）。
    """

    def run(self, context, argv):
        batch = None
        try:
            batch = _batch(argv)
            check_scope(context, batch)
            image = context.tasker.controller.post_screencap().wait().get()
            if image is None or not image.size:
                raise RuntimeError("出售列表截图失败")
            ready = context.run_recognition("Agt_SellList_Ready", image)
            if ready is None or not ready.hit:
                raise RuntimeError("未确认当前柜台出售列表")
            found = context.run_recognition(_LIST, image)
            if found is None:
                raise RuntimeError("出售目标识别未执行")
            if found.hit:
                return True
            if has_unconfirmed_item_name(found.raw_detail):
                raise RuntimeError("首屏仍有商品名称未确认，不能判零")
            name, rechecking = batch.request["item_name"], batch.status == "rechecking"
            if not rechecking:                          # 正在回读的那样刚才还在首屏，不必再问排序
                in_order = context.run_recognition(_SORTED, image)
                if in_order is None or not in_order.hit:
                    context.clear_hit_count(_SORT_CHECK)
                    raise RuntimeError("出售列表的排序今天没确认成，首屏没有不等于没货")
                arbitrage_round.saw_absent(name, batch.day)
            # 按日期表来的，要等表这一轮对上过一次才记库存 0；表要是过期了，它其实排在下面。
            certain = rechecking or not batch.request.get("from_calendar") or arbitrage_round.calendar_proven()
            batch.absent(certain)
            mfaalog.info(f"[Arbitrage] [{name}] 柜台首屏没有，"
                         + ("库存为0" if certain else "日期表今天还没核实过，不记成库存0"))
            return False
        except Exception as exc:
            if batch is not None:
                batch.fail(exc)
            mfaalog.warning(f"[Arbitrage] 柜台查找失败：{exc}")
            return False


def _overrides(base, request):
    result = deepcopy(base)
    result.update({
        _QUANTITY: {"custom_action_param": request, "on_error": [_EXIT]},
        "Arbitrage_Sell_Item_Click": {"on_error": [_EXIT]},
        "Arbitrage_Sell_Item_SellMenu": {"on_error": [_EXIT]},
        _LIST: {**result.get(_LIST, {}), "timeout": 4000, "on_error": [_EXIT]},
    })
    for name in ("Arbitrage_Sell_Item_AmountConfirmed", "Arbitrage_Sell_Item_AmountMismatch",
                 "Arbitrage_Sell_Item_Search"):
        result.setdefault(name, {})["custom_action_param"] = {"request_id": request["request_id"]}
    # 未经本批选量注入前，金额识别绝不能沿用上一批的期望值。
    result["Arbitrage_Sell_Item_AmountConfirmed"]["custom_recognition_param"] = {
        "direction": "increase", "expected_delta": 0}
    return result


def execute_sale_item(context, item_name, base_override, *, reserve=0, target=None, onward=False,
                      from_calendar=False, unit_price=None):
    """执行同一物品的有限计划；每批一次补试由 Pipeline 旁路承担。

    onward：目标卡带就在列表当前位置或更下面，不先滑回顶上。from_calendar：倍率来自日期表，要在柜台核实。
    unit_price：给了就要求柜台单价正好是它，不是就不卖。

    返回 status：confirmed 卖完；skipped 没得卖或未解锁；rejected 没卖成但确定没点过出售，可以再试；
    unknown 点过出售、成交没核上，不能重来。page_ok 说人是不是还在出售页；
    account_ok 只在存档号认不出或中途变了时为假，调用方必须停止交易。
    """
    quantity.plan_quantity(0, reserve, target)
    if reserve == -1 or target == 0:
        return {"status": "skipped", "actual_quantity": 0, "batches": [], "page_ok": True}
    if not sync_from_context(context, where="execute_sale_item"):
        return {"status": "rejected", "actual_quantity": 0, "batches": [], "page_ok": True, "account_ok": False,
                "reason": "存档号认不出"}
    account_id, day = PersistentStore._current_account_id, market_day()
    local = context.clone()
    remaining = target
    expected_inventory = None
    total = 0
    rows = []
    entry = "Arbitrage_Sell_HUB_Onward" if onward else "Arbitrage_Sell_HUB"
    while remaining is None or remaining > 0:
        request = {"request_id": uuid4().hex, "item_name": item_name,
                   "reserve": reserve, "target": remaining, "managed_sale": True, "from_calendar": from_calendar,
                   "unit_price": unit_price}
        if expected_inventory is not None:
            request["expected_inventory"] = expected_inventory
        batch = SaleBatch(request, account_id, day)
        put_batch(batch)
        detail = None
        try:
            check_scope(local, batch)
            if not local.clear_hit_count("Arbitrage_Sell_Item_Cancel"):
                raise RuntimeError("无法重置出售子页关闭计数")
            gold.clear_verdict()
            detail = local.run_task(entry, pipeline_override=_overrides(base_override, request))
            passed = {node.name for node in detail.nodes if node.completed} if detail is not None else set()
            if batch.status == "new" and _LOCKED in passed:
                batch.locked()
            elif batch.status == "new" and _MISSING in passed:
                batch.fail(MISSING_REASON)
            if batch.status not in ("confirmed", "skipped", "rejected", "unknown"):
                batch.fail("出售链未取得本批确认结果")
        except Exception as exc:
            batch.fail(exc)
            mfaalog.warning(f"[Arbitrage] [{item_name}] 本批未完成：{exc}")
        finally:
            quantity.take_result(request["request_id"])
            take_batch(request["request_id"])
            gold.clear_verdict()
        page_ok = detail is not None and detail.status.succeeded and any(
            node.name == _END and node.completed for node in detail.nodes
        ) and not any(node.name == _FAILED for node in detail.nodes)
        row = batch.result()
        rows.append(row)
        total += row["actual_quantity"]
        # 交易记录属于原账号；账号变化时停止，不能把它写进新账号。
        if not sync_from_context(context, where="sale_result") or PersistentStore._current_account_id != account_id:
            return {"status": "unknown", "actual_quantity": total, "batches": rows, "page_ok": page_ok,
                    "account_ok": False, "reason": "出售途中存档号变了"}
        try:
            if row["uncertain"]:
                saved = store.invalidate_inventory_quantities([item_name], "sale_unconfirmed", reference=row)
            elif row["inventory_after"] is not None:
                saved = store.set_inventory_quantities({item_name: row["inventory_after"]},
                                                        "sale_confirmed", reference=row)
            else:
                saved = True
            if not saved:
                raise RuntimeError("出售后库存状态保存失败")
        except Exception as exc:
            try:
                if not store.invalidate_inventory_quantities([item_name], "sale_save_failed"):
                    mfaalog.error(f"[Arbitrage] [{item_name}] 旧库存也未能作废，需重新仓检")
            except Exception as invalidate_exc:
                mfaalog.error(f"[Arbitrage] [{item_name}] 旧库存作废异常：{invalidate_exc}")
            row["reason"] = f"{row['reason']}；{exc}" if row["reason"] else str(exc)
            mfaalog.error(f"[Arbitrage] [{item_name}] {exc}，这一样不再卖")
            return {"status": "unknown", "actual_quantity": total, "batches": rows, "page_ok": page_ok}
        if not page_ok or row["status"] != "confirmed":
            return {"status": row["status"], "actual_quantity": total, "batches": rows, "page_ok": page_ok}
        if row["actual_quantity"] <= 0 or row["inventory_after"] is None:
            raise RuntimeError("出售已确认却没有有效成交数量或库存")
        expected_inventory = row["inventory_after"]
        # 首批确认后固定本物品剩余目标；不因后续重新开窗而扩张计划。
        remaining = max(expected_inventory - reserve, 0) if remaining is None else remaining - row["actual_quantity"]
        remaining = min(remaining, max(expected_inventory - reserve, 0))
        entry = "Arbitrage_Sell_Item_Resume"
    return {"status": "confirmed", "actual_quantity": total, "batches": rows, "page_ok": True}
