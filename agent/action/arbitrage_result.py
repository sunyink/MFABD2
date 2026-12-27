import json
import re
import unicodedata
from datetime import datetime, timezone
from maa.custom_action import CustomAction
from maa.context import Context
from maa.agent.agent_server import AgentServer
from arbitrage.arbitrage_calendar import PEAK_PERCENT
from arbitrage.arbitrage_catalog import card_index, card_key, card_title, words_for_label
from arbitrage.arbitrage_market import today as today_market
from arbitrage.arbitrage_round import calendar_refuted, lock_card, locked_cards, note
from arbitrage.arbitrage_sale_plan import next_stop
from utils import mfaalog
from utils.account_sync import sync_from_context
from utils.arbitrage_store import (
    get_inventory_items,
    get_market_snapshot,
    market_day,
    save_market_snapshot,
)
from utils.arbitrage_recipe_catalog import recipe_item_names
from utils.arbitrage_sale_skip import known_within, trust_since
from utils.name_i18n import canon
from utils.arbitrage_sale_state import LOCKED_REASON, MISSING_REASON, UNSEEN_REASON
from utils.arbitrage_pricelist import (
    read_name as _read_item_name,
    read_prices as _read_prices,
    load_config as _load_price_cfg,
    confirm_prices as _confirm_prices,
    price_issues as _price_issues,
    money_value as _parse_money_value,
)
from utils.arbitrage_price_grid import (
    LABEL_NODE as _COL_LABEL,
    digits_only as _base_digits,
    draw_rows as _draw_price_rows,
    in_cell as _in_cell,
    join_cell as _join_cell,
    load_patterns as _load_label_patterns,
    stacked_rates as _stacked_rates,
)
from utils.arbitrage_material_policy import read_material_reserve_policy
from utils.arbitrage_cartridge import (
    DEFAULT_CONFIG as _RESCUE_CFG,
    RESCUE_NODE as _RESCUE_NODE,
    classify_type as _classify_cart_type,
    cartridge_identity as _cart_identity,
    load_config as _load_rescue_cfg,
    read_current as _read_cartridge,
    rescue_tail_num as _rescue_tail_num,
)
from action.arbitrage_sell_batch import execute_sale_item

# ==========================================
# 三列各自窄 roi OCR(#Q2.5,2026-07-24)：名/价/卡带在各自节点的 roi 内分别识别。
# 窄 roi 让小字(卡带尾号)可靠——大 roi 整表 OCR 会漏检小数字(07-24实录:活動卡的号
# 在整表 ReadList 里检不出,单独窄 roi 一放大就认出)。roi 由各节点 JSON 承载,
# run_recognition 自动生效,故不再需要 get_node_data 读列带、也无需 cx 过滤分列。
# ==========================================
_COL_NAME = "Arbitrage_Sell_Col_Name"
_COL_AMOUNT = "Arbitrage_Sell_Col_Amount"
_COL_PRICE = "Arbitrage_Sell_Col_Price"
_COL_CART = "Arbitrage_Sell_Col_Cart"
_SELL_ITEM_LIST = "Arbitrage_Sell_Item_ListTraverse"
_SELL_ITEM_OCR = "Agt_<Sell_Item>_Ocr"
_SELL_ITEM_OCR_SCORE = "Agt_<Sell_Item>_OcrScore"
_SELL_ITEM_TEMPLATE = "Agt_<Sell_Item>_Tmp"
_SELL_NAME_SLOTS = "Agt_SellList_NameSlot"
_SELL_QUANTITY = "Arbitrage_Sell_Item_Quantity"
_OPEN_SHOP = "Arbitrage_Sale_EnsureShop"        # 打开出售页，走到 _SHOP_READY 才算就绪
_SHOP_READY = "Arbitrage_Sale_Shop_PostOcr"

# ==========================================
# 分行(2026-10-22,PR #536 重构)：价目表每个商品占两行
#   上子行 = 今天的实际行情(溢价率/该去哪个卡带卖) —— 与商品名、「当前」同高
#   下子行 = 该商品每月最高价日的行情(仅供比对,不可当目标) —— 与金币+基础价、「每月N日」同高
# 行骨架只认中间标签列的「当前」，其后那个框即本件「每月」；线画在两框空隙正中，切出格子。
# 名字只取上格，下格的金币与基础价无论读成什么都不进名称识别器(#536 的 `è`、半行 `XT`)。
# 07-24 曾因语言依赖弃用标签；名称词表本就只认简繁，正则放在标签节点 attach，扩语言时改那里。
# ==========================================
# 溢价率取两三位数+%:排除OCR把装饰符读成"4"/"A"的噪声,并吃'18120%'粘连(取靠%的三位)
RE_PCT = re.compile(r'(\d{2,3})\s*%')
SCORE_MIN = 0.6      # 卡带选中组组分低于此=低置信,打WRN(实录错读曾得0.51,正确读数更高,#B)
SALE_RETRIES = 2     # 每个阶段最多几样东西能排到队尾再试一次
SHOP_REPAIRS = 3     # 每个阶段最多重新打开几次出售页；再多说明不是偶然，收工走人
PAGE_NUDGES = 2      # 每次扫描最多几页可以原地微调位置后重读；超出即以不完整结束,不从头重扫


# 卖出验证(2026-08-06 改)：金币不再由主控在派发前后自测,改由链内 A/B 两个动作节点测量,
# 主控只取结论 —— 时序契约见 gold_verify.py。主控那对读数跨越整条出售链,时间窗长且看不见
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


def _verdict_rank(verdict) -> int:
    """跨候选比"哪个结论更强"。数越大越强,同强度保留先到的那个。

    2(卖成了) > 1(确凿没卖成) > 0(B 跑了但读数缺一端) > -1(B 压根没执行)。

    要点在于**只升不降**:候选 1 读到确凿的「没卖出」、候选 2 的 B 却没跑成时,不能让
    后者的空结论抹掉前者 —— 否则这项漏进"无法判断",汇总还会误报「全部无法验证」。
    """
    if verdict is None:
        return -1
    delta = verdict.get("delta")
    if delta is None:
        return 0
    return 2 if delta > 0 else 1


# 当前和月度卡带按位置分别读取。金额因取整相等不代表两行是同一个柜台。
def _cart_group(dets) -> tuple:
    """区域内先按行、再按横向位置拼接，支持类型和编号换行。"""
    dets = sorted(dets, key=lambda t: t["cy"])
    if not dets:
        return "", 0.0
    lines = []
    for det in dets:
        if lines and abs(det["cy"] - lines[-1][0]["cy"]) < min(det["h"], lines[-1][0]["h"]) / 2:
            lines[-1].append(det)
        else:
            lines.append([det])
    raw = "".join(t["text"] for line in lines for t in sorted(line, key=lambda t: t["cx"]))
    text = re.sub(r'[^\w一-龥]', '', raw)
    return text, min(t["score"] for t in dets)


# ==========================================
# 尾号救援：缺号或编号换行时，在当前区域内改变裁剪边界，only_rec跳过检测直接读编号。
# ROI沿用类型框右对齐的宽/窄及纵向偏移配置，限定在当前区域并去重。
# 至少两个不同裁剪读到相同编号才接受；9/19等分歧不按置信度选胜者。
# ==========================================
# 扫描翻页的硬上界。业务可用节点的 custom_action_param 传 max_scan_pages 覆盖,
# 但不允许无限翻 —— 见 run() 里三层终止条件的说明。
_MAX_SCAN_PAGES_DEFAULT = 30

_MODE_SELL = "sell"
_MODE_PREVIEW_ALL = "preview_all"
_VALID_MODES = {_MODE_SELL, _MODE_PREVIEW_ALL}


def _tail_num(s: str) -> str:
    """整串尾部连续数字(尾号);无则空串。"""
    m = re.search(r'(\d+)\s*$', s)
    return m.group(1) if m else ""


def _money_token_value(text: str) -> int | None:
    """价目表整数金额：允许边缘图标杂字，不合并多个数字段或猜测残缺数字。"""
    return _parse_money_value(text)


def _max_price_verdict(top_money: set[int], bot_money: set[int],
                       top_pct: set[str], bot_pct: set[str]) -> tuple[bool, str]:
    """金额证据优先；两侧金额都读到但矛盾时，不允许溢价率把它覆盖。"""
    if top_money and bot_money:
        if len(top_money) != 1 or len(bot_money) != 1:
            return False, "unconfirmed_amount"
        return top_money == bot_money, "amount"
    if top_pct and bot_pct:
        return bool(top_pct & bot_pct), "rate_fallback"
    return False, "unreadable"


def _cart_groups(carts):
    """纯编号连接邻近类型；保留原框，以类型框的位置决定整组归属。"""
    groups = [[d] for d in carts if re.search(r'[^\W\d_]', d['text'])]
    orphans = []
    for number in sorted(carts, key=lambda d: (d['cy'], d['cx'])):
        if not re.fullmatch(r'\s*[0-9]+\s*', number['text']):
            continue
        candidates = []
        for group in groups:
            typed = group[0]
            dy = number['cy'] - typed['cy']
            overlap = min(number['x'] + number['w'], typed['x'] + typed['w']) - max(number['x'], typed['x'])
            same_line = (abs(dy) <= min(number['h'], typed['h']) / 2
                         and typed['x'] + typed['w'] - number['w'] / 4 <= number['x']
                         <= typed['x'] + typed['w'] + typed['h'])
            wrapped = (min(number['h'], typed['h']) / 2 < dy <= 1.5 * typed['h']
                       and overlap > 0)
            if same_line or wrapped:
                candidates.append((abs(dy), group))
        candidates.sort(key=lambda pair: pair[0])
        if (not candidates or len(candidates) > 1 and candidates[0][0] == candidates[1][0]
                or len(candidates[0][1]) != 1 or _tail_num(candidates[0][1][0]['text'])):
            orphans.append(number)
            continue
        candidates[0][1].append(number)
    return groups, orphans


def _cart_cells(carts, top, split_y, bottom, column_roi):
    """先拼类型/编号，再按类型中心落入本行上格(当前)/下格(月度)；裁剪边界独立保留完整编号。"""
    x, y, w, h = column_roi
    upper = max(y, top)
    lower = min(y + h, bottom)
    if not upper < split_y < lower:
        return [], [], None
    groups, orphans = _cart_groups(carts)
    day_groups = [g for g in groups if upper <= g[0]['cy'] < split_y]
    month_groups = [g for g in groups if split_y <= g[0]['cy'] < lower]
    # 中线负责文字归属；月度类型顶部才是编号复核不能越过的下界。
    crop_bottom = min(g[0]['y'] for g in month_groups) if month_groups else split_y
    next_types = [g[0]['y'] for g in groups if g[0]['cy'] >= lower]
    month_bottom = min(next_types) if next_types else y + h
    if crop_bottom <= upper:
        return [], [], None
    current = [d for g in day_groups for d in g if d['y'] + d['h'] <= crop_bottom]
    monthly = [d for g in month_groups for d in g if d['y'] + d['h'] <= month_bottom]
    if not day_groups:
        current = [d for d in orphans if upper <= d['cy'] < split_y]
    return current, monthly, (x, upper, x + w, crop_bottom)


def _current_cart(dets, context, screenshot, cfg, bounds, label):
    """Compatibility entry for standalone cartridge checks."""
    return _read_cartridge(dets, context, screenshot, cfg, bounds, label)[:3]


def _scan_key(item):
    """Dedup and repeated-page key. An unconfirmed name may be a placeholder or another item's
    name, so that row is told apart by its own reads instead."""
    if item.get("name_confirmed", True):
        return canon(item["name"])
    return ("?", item.get("raw_name") or "", item.get("current_price"), item.get("current_rate"),
            item.get("peak_price"), item.get("peak_rate"))


def _merge_cartridge_observation(saved, fresh):
    """Merge compatible observations, preserving conflicts and earlier good reads."""
    if saved.get("cart_conflict"):
        return
    if fresh.get("cart_conflict"):
        saved.update(target_cartridge="", current_cartridge="", alt_cartridge="", cart_conflict=True,
                     cartridge_read_basis="observation_conflict",
                     cartridge_evidence=fresh.get("cartridge_evidence", {}))
        return
    for field in ("current_price", "peak_price", "current_rate", "peak_rate"):
        if saved.get(field) is not None and fresh.get(field) is not None and saved[field] != fresh[field]:
            saved.update(price_read_basis="observation_conflict", is_max_price=False,
                         max_price_basis="unconfirmed_amount")
            return
    if saved.get("price_read_basis") != "observation_conflict":
        for field in ("base_price", "current_price", "peak_price", "current_rate", "peak_rate"):
            if saved.get(field) is None and fresh.get(field) is not None:
                saved[field] = fresh[field]
        if fresh.get("price_read_basis") in ("initial_consistent", "local_rescue", "merged_consistent"):
            if not _price_issues(saved):
                saved.update(price_read_basis="merged_consistent", price_evidence=fresh.get("price_evidence", {}))
                _confirm_prices(saved)
    def signature(item):
        raw = item.get("target_cartridge", "")
        kind, complete = _classify_cart_type(raw)
        number = _tail_num(raw)
        return (kind, number) if kind and complete and number else None
    old, new = signature(saved), signature(fresh)
    if not new:
        return
    if old and old != new:
        saved.update(target_cartridge="", current_cartridge="", alt_cartridge="",
                     cart_conflict=True, cartridge_read_basis="observation_conflict")
        return
    if old:
        return
    for field in ("target_cartridge", "current_cartridge", "current_cartridge_raw", "cart_score",
                  "cartridge_read_basis", "cartridge_evidence"):
        if field in fresh:
            saved[field] = fresh[field]


def _action_params(argv) -> dict:
    """解析动作参数；显式写了非法 mode 时绝不回落成真实出售。"""
    raw = getattr(argv, "custom_action_param", None)
    if not raw:
        return {"mode": _MODE_SELL}
    params = raw if isinstance(raw, dict) else json.loads(str(raw))
    if not isinstance(params, dict):
        raise ValueError("custom_action_param 必须是对象")
    mode = params.get("mode", _MODE_SELL)
    if mode not in _VALID_MODES:
        raise ValueError(f"mode={mode!r} 非法，可选 {sorted(_VALID_MODES)}")
    if mode == _MODE_SELL and params.get("sale_scope", "recipes") not in ("recipes", "materials"):
        raise ValueError("sale_scope必须为recipes或materials")
    params["mode"] = mode
    return params


def _load_recipe_names() -> frozenset:
    """料理类别名录（utils.arbitrage_recipe_catalog 那一份，这里不另读文件）；读不到时返回空集。

    空集对 ①④ 是没东西可卖——宁可不卖也不猜类别；对 ⑤ 只是少了「不是料理」这层排除，材料直卖资格表照常把关。
    读不成不记住，下一次出售再读；每次出售只调一次，报错也只报一行。
    """
    try:
        return recipe_item_names()
    except Exception as exc:
        mfaalog.error(f"[Arbitrage] ❌ 料理类别名录加载失败({exc})：①④本轮不卖料理，⑤不再按名录排除料理")
        return frozenset()

def _new_scan() -> dict:
    """创建带明确覆盖语义的价目表观察。"""
    return {
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "items": [],
        "pages_scanned": 0,
        # complete 表示本次声明的扫描范围完成；是否扫完整表看 full_list_complete。
        "complete": False,
        "sale_candidates_complete": False,
        "full_list_complete": False,
        "termination_reason": "stopped",
    }


def _reason(outcome) -> str:
    """这一样没卖成的原因：主控给的，或最后一批留下的。"""
    return outcome.get("reason") or (outcome.get("batches") or [{}])[-1].get("reason") or "没取得结果"


@AgentServer.custom_action("ArbitrageSellController")
class ArbitrageSellController(CustomAction):
    """出售（①④⑤）与扫价目表共用的主控。

    出售：一样没卖成只影响它自己，原因记进本轮小结；参数合法就返回成功，让节点照常去退店。
    扫价目表（preview_all）：没扫成返回失败，由 ArbitrageMarketEnsure 决定怎么办。
    """

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        try:
            params = _action_params(argv)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            mfaalog.error(f"[Arbitrage] ❌ 出售主控参数非法({exc})，为避免误卖已中止")
            return False

        mode = params["mode"]
        stage = params.get("stage", "")
        mfaalog.info(f"[Arbitrage] 🚀 商店套利-出售主控器启动(mode={mode}{f'，{stage}' if stage else ''})")
        selling = mode != _MODE_PREVIEW_ALL
        if not sync_from_context(context, where=f"ArbitrageSellController/{mode}"):
            if selling:
                note(stage, "存档号认不出，没有出售")
            return selling
        if selling and not context.set_anchor("Replenish_ShopEntry", "Arbitrage_Merchant_NoDiscount_Entry"):
            mfaalog.debug("[Arbitrage] 出售进店入口设置失败")
        completed = self._run(context, params)
        # 整轮出售正常收尾才清锚；公共行情、子流程、失败及停止均保留选路。
        if completed and selling and not context.tasker.stopping:
            if not context.set_anchor("Replenish_ShopEntry", ""):
                mfaalog.debug("[Arbitrage] 出售结束后清理进店入口失败")
        return completed

    def _run(self, context: Context, params: dict) -> bool:
        # 尾号救援可调参:JSON attach 覆盖 py 默认(缺则用默认)。每轮取副本,不写默认表。
        self._rescue_cfg = _load_rescue_cfg(context)
        self._price_cfg = _load_price_cfg(context)
        if params["mode"] == _MODE_PREVIEW_ALL:
            return self._observe_market(context, params)
        return self._sell(context, params)

    def _observe_market(self, context: Context, params: dict) -> bool:
        """扫一遍全量价目表，存成今日共享行情；今天已有完整行情就直接用。"""
        # 翻页上限:业务可传,但不允许缺省成"无限"。
        try:
            max_scan_pages = max(1, int(params.get("max_scan_pages", _MAX_SCAN_PAGES_DEFAULT)))
        except (ValueError, TypeError):
            mfaalog.error("[Arbitrage] ❌ max_scan_pages 必须是正整数，为避免无界翻页已中止")
            return False
        # ArbitrageMarketEnsure 带来进店那一刻的价目表日（店里的表过了 0 点不退店不换），复用与保存都按它。
        scan_day = params.get("market_day")
        try:
            cached = get_market_snapshot(scan_day)
        except Exception as exc:
            cached = None
            mfaalog.error(f"[Arbitrage] ⚠️ 共享行情缓存读取失败({exc})，本轮重新扫描")
        if cached is not None:
            names = [item["name"] for item in cached.get("items", []) if item.get("is_max_price")]
            mfaalog.info(
                f"[Arbitrage] ♻️ 已复用今日共享行情快照({len(names)}项)，跳过重复全量观察："
                f"{', '.join(names) if names else '无'}"
            )
            return True

        scan = self._scan_price_list(context, max_scan_pages, stop_at_non_max=False)
        self._log_peaks("全量价目表", scan)
        try:
            stored = save_market_snapshot(scan, day=scan_day)
        except Exception as exc:
            stored = False
            mfaalog.error(f"[Arbitrage] ❌ 共享行情快照写入异常({exc})")
        if stored:
            state = "完整" if scan["complete"] else "不完整"
            mfaalog.info(f"[Arbitrage] 💾 今日共享行情{state}观察已保存")
        return True

    @staticmethod
    def _log_peaks(label: str, scan: dict) -> None:
        names = [item["name"] for item in scan["items"] if item.get("is_max_price")]
        mfaalog.info(f"[Arbitrage] 📈 {label}·今日峰值商品总览: {', '.join(names) if names else '无'}")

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
        self._log_peaks(f"日期表 {day}" if from_calendar else "今日完整行情存档", market)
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
        skipped_label = "库存记录为0" if recipes_only else "库存不超过保留量"
        targets, skipped = self._drop_nothing_to_sell(targets)
        if not targets:
            what = "料理库存都记录为 0" if recipes_only else "材料库存都不超过保留量"
            mfaalog.info(f"[Arbitrage] 💤 今日峰值{what}，不去柜台：{', '.join(skipped)}")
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
        self._report(done, len(targets), skipped, skipped_label)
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
        identity = _cart_identity(raw, self._rescue_cfg)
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
        return [(card_title(key, self._rescue_cfg) if key else raw, rate)]

    @staticmethod
    def _report(done: dict, total: int, skipped: list, skipped_label: str) -> None:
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
            parts.append(f"{len(skipped)}项{skipped_label}、没去柜台")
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
            override["Arbitrage_Sell_PackShopSwich"] = {"expected": words_for_label(context, card, self._rescue_cfg)}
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
    def _drop_nothing_to_sell(targets: list) -> tuple[list, list]:
        """本轮读到的数不超过保留量的不去柜台：①④ 料理保留 0，⑤ 材料按保留量（U62、U63）。

        记录读不到就照旧每家都去。
        """
        reserves = {t["name"]: t["reserve"] for t in targets}
        try:
            since = trust_since()
            skipped = known_within(reserves, get_inventory_items(), since) if since else {}
        except Exception as exc:
            mfaalog.warning(f"[Arbitrage] 库存记录读不到({exc})，照旧逐家柜台核对")
            return targets, []
        for name, (source, seen, quantity) in skipped.items():
            basis = f"（{source}，{seen.astimezone():%H:%M:%S}）"
            if quantity == 0:
                mfaalog.info(f"[Arbitrage] [{name}] 库存记录为 0{basis}，不去柜台")
            else:
                mfaalog.info(f"[Arbitrage] [{name}] 库存记录 {quantity}{basis}，不超过保留 {reserves[name]}，不去柜台")
        return [t for t in targets if t["name"] not in skipped], list(skipped)

    def _scan_price_list(self, context: Context, max_scan_pages: int, stop_at_non_max: bool) -> dict:
        """扫描价目表，翻到与上一页内容相同即判到底。"""
        scan = _new_scan()
        seen_items = {}
        prev_page_key = None
        page_count = 1
        nudges_left = PAGE_NUDGES

        while not context.tasker.stopping:
            # 内容指纹失灵会无限翻页，硬上界把代价收敛成一次不完整观察。
            if page_count > max_scan_pages:
                scan["termination_reason"] = "max_pages"
                mfaalog.warning(
                    f"[Arbitrage] ⚠️ 已连续扫描 {max_scan_pages} 页仍未触及利润边界或页底，"
                    f"达到翻页上限强制结束。若价目表确实更长，请调大 max_scan_pages。"
                )
                break

            mfaalog.info(f"[Arbitrage] 📷 正在扫描第 {page_count} 页价目表...")
            try:
                page_results, problem, nudged = self._read_page(context, nudge=nudges_left > 0)
                nudges_left -= nudged
            except Exception as exc:
                scan["termination_reason"] = "parse_exception"
                mfaalog.error(f"[Arbitrage] ❌ 第 {page_count} 页解析异常({exc})，结束扫描")
                break
            scan["pages_scanned"] = page_count
            if problem:
                # 本页读不成立时不能据此判到底，整次扫描记为不完整，行情不会被当作可用存档
                scan["termination_reason"] = "names_unreadable" if problem == "names_unreadable" else "parse_empty"
                mfaalog.warning(f"[Arbitrage] ⚠️ 第 {page_count} 页重读后仍不成立({problem})，结束扫描，本次行情记为不完整。")
                break

            page_key = frozenset(_scan_key(item) for item in page_results)
            # The last repeated page may contain the first usable read of an item.
            for item in page_results:
                previous = seen_items.get(_scan_key(item))
                if previous is not None:
                    _merge_cartridge_observation(previous, item)
            if prev_page_key is not None and page_key == prev_page_key:
                scan["complete"] = True
                scan["sale_candidates_complete"] = True
                scan["full_list_complete"] = True
                scan["termination_reason"] = "repeated_page"
                mfaalog.info("[Arbitrage] 🛑 本页与上一页内容一致，判定价目表已到底，结束扫描。")
                break
            prev_page_key = page_key

            reached_boundary = False
            for item in page_results:
                name = item["name"]
                if stop_at_non_max and not item["is_max_price"]:
                    reached_boundary = True
                    scan["complete"] = True
                    scan["sale_candidates_complete"] = True
                    scan["termination_reason"] = "non_max_boundary"
                    mfaalog.info(f"[Arbitrage] 🛑 扫描到非最高价商品 [{name}]，已触及利润边界，停止向下扫描。")
                    break

                item_key = _scan_key(item)
                if item_key not in seen_items:
                    seen_items[item_key] = item
                    scan["items"].append(item)

            if reached_boundary:
                break

            mfaalog.info("[Arbitrage] ⏬ 下滑翻页...")
            # CustomAction callbacks need a recognition result in MaaFw 5.12.2.
            # The wrapper uses an empty on_error so actual failures stay failed.
            swip_detail = context.run_task("Agt_PriceList_Swip")
            if swip_detail is None:
                scan["termination_reason"] = "swipe_not_started"
                mfaalog.warning("[Arbitrage] ⚠️ 翻页任务未能启动（节点缺失或正在停止），停止扫描。")
                break
            if not swip_detail.status.succeeded:
                scan["termination_reason"] = "swipe_failed"
                mfaalog.warning("[Arbitrage] ⚠️ 翻页任务执行失败，停止扫描。")
                break
            page_count += 1

        missing = [item["name"] for item in scan["items"]
                   if not _tail_num(item.get("target_cartridge", "")) or item.get("cart_conflict")]
        scan["cartridges_complete"] = not missing
        scan["unconfirmed_cartridges"] = missing
        for quality, field, bad in (("names", "name_confirmed", lambda value: value is False),
                                    ("prices", "price_read_basis", lambda value: value in
                                     ("unconfirmed_price", "observation_conflict"))):
            unresolved = [item["name"] for item in scan["items"] if bad(item.get(field))]
            scan[quality + "_complete"] = not unresolved
            scan["unconfirmed_" + quality] = unresolved
            if unresolved and quality == "names":
                mfaalog.warning(f"[Arbitrage] ⚠️ 价目表有{len(unresolved)}个商品名未能确认，已跳过、不影响其余商品："
                                f"{', '.join(unresolved)}（若是新物品，请反馈以补充名称表）")
            elif unresolved:
                mfaalog.warning(f"[Arbitrage] 价目表金额未确认{len(unresolved)}项：{', '.join(unresolved)}")
        if missing:
            mfaalog.warning(f"[Arbitrage] 价目表覆盖完成={scan['complete']}，卡带未确认{len(missing)}项：{', '.join(missing)}")
        return scan

    def _read_page(self, context: Context, nudge: bool = False) -> tuple[list, str | None, bool]:
        """读一页；读不成立先重拍，仍不成立且还有额度时原地微调位置再读一次。

        偶发误读与未停稳靠重拍消化，半行错位靠微调消化；都不从头重扫，代价最多一次微调。
        返回 (结果, 问题, 是否用掉了一次微调)。
        """
        steps = ("read", "reshoot", "nudge") if nudge else ("read", "reshoot")
        for step in steps:
            if step == "nudge":
                if context.tasker.stopping:
                    break
                detail = context.run_task("Arbitrage_Swip_Calibration_Hub")
                if detail is None:
                    mfaalog.warning("[Arbitrage] 价目表位置微调未能启动，仍按当前画面重读")
            self._page_problem = None
            results = self._parse_current_page(context)
            if results and not any(item.get("name_confirmed", True) for item in results):
                # 整页没有一个确认的名字，多半是名称列整片失灵，占位名不能拿来判同页
                self._page_problem = "names_unreadable"
            elif results:
                return results, None, step == "nudge"
            if step != steps[-1]:
                follow = "重拍一次" if step == "read" else "微调位置后重读"
                mfaalog.info(f"[Arbitrage] 本页读不成立({self._page_problem or 'empty'})，{follow}")
        return [], self._page_problem or "empty", nudge and not context.tasker.stopping

    # ==========================================
    # 附：V8 图像解析引擎
    # ==========================================
    def _parse_current_page(self, context: Context) -> list:
        # 一张截图：标签列按「当前」切格，名字取上格，金额/倍率/卡带按中位线分当前与月度
        screenshot = context.tasker.controller.post_screencap().wait().get()
        # 防御:截图失败则安全退出当前页解析
        if screenshot is None:
            print("[Arbitrage] ❌ 严重错误: 底层截图获取失败 (返回 None)！跳过当前页解析。")
            self._page_problem = "screencap_none"
            return []

        # run 起始已按本轮 attach 取好副本；单测/直调本方法时回落只读默认表。
        rescue_cfg = getattr(self, "_rescue_cfg", None) or dict(_RESCUE_CFG)
        price_cfg = getattr(self, "_price_cfg", None) or _load_price_cfg(context)

        def _col(node):
            """跑某列窄 roi OCR,取 filtered → [{text,cx,cy}, ...](窄 roi 已圈好列,无需 cx 过滤分列)。"""
            reco = context.run_recognition(node, screenshot)
            out = []
            for r in (getattr(reco, "filtered_results", None) or []):
                x, y, w, h = r.box
                out.append({"text": r.text, "cx": x + w / 2, "cy": y + h / 2,
                            "x": x, "y": y, "w": w, "h": h,
                            "score": getattr(r, "score", 1.0)})
            return out

        labels = _col(_COL_LABEL)
        names = _col(_COL_NAME)
        amounts = _col(_COL_AMOUNT)
        prices = _col(_COL_PRICE)
        carts = _col(_COL_CART)
        cart_roi = list(context.get_node_object(_COL_CART).recognition.param.roi)
        price_columns = {key: list(context.get_node_object(node).recognition.param.roi)
                         for key, node in (("name", _COL_NAME), ("amount", _COL_AMOUNT), ("rate", _COL_PRICE))}
        _, list_top, _, list_height = context.get_node_object(_COL_LABEL).recognition.param.roi

        rows, problem = _draw_price_rows(labels, list_top, list_top + list_height, _load_label_patterns(context))
        if not problem:
            problem = _stacked_rates(rows, [d for d in prices if RE_PCT.search(d["text"])])
        if problem:
            # 分行不成立就不猜：整页不出结果，由扫描侧重拍一次，仍不成立记为未完整
            self._page_problem = problem
            if labels or names:
                mfaalog.warning(f"[Arbitrage] ⚠️ 价目表分行不成立({problem})，本页不解析："
                                f"{[t['text'] for t in sorted(labels, key=lambda t: t['cy'])]}")
            return []
        for t in names:
            if not any(r["top"] <= t["cy"] < r["bottom"] for r in rows):
                mfaalog.info(f"[Arbitrage] 价目表名称列文字不在任何商品格内，忽略: {t['text']}")

        def _cell_pcts(dets):
            out = set()
            for t in dets:
                m = RE_PCT.search(t["text"])
                if m:
                    out.add(m.group(1))
            return out

        def _cell_money(dets):
            """金额格内的整数集合；兼容金额与百分比粘成 `4.416120%`。"""
            return {v for v in (_money_token_value(t["text"]) for t in dets) if v is not None}

        name_x, _, name_w, _ = price_columns["name"]
        results = []
        for index, row in enumerate(rows, 1):
            top, mid, bottom, upper_end = row["top"], row["mid"], row["bottom"], row["upper_end"]
            # 名字：上格内所有框从左到右拼接；空格子按整格交给识别器重读
            joined = _join_cell(_in_cell(names, top, upper_end))
            if joined is None:
                det = {"text": "", "score": 0.0, "x": name_x, "y": round(top), "w": name_w,
                       "h": round(upper_end - top)}
            else:
                det = {**joined, "text": re.sub(r'[^\w一-龥]', '', joined["text"])}
            identity = _read_item_name(context, screenshot, det)
            name = identity["name"] or f"未读出名称@{round(top)}"
            if not identity["name"]:
                mfaalog.warning(f"[Arbitrage] 价目表第{index}行名称格没有读出文字")
            if mid is None:
                mfaalog.warning(f"[Arbitrage] 价目表末行 [{name}] 缺「每月」，月峰值不判定")

            item_data = {
                "name": name,
                "raw_name": identity["raw"],
                "name_confirmed": identity["confirmed"],
                "name_evidence": identity,
                "is_max_price": False,
                "max_price_basis": "unreadable",
                "current_price": None,
                "peak_price": None,
                "current_rate": None,
                "peak_rate": None,
                "target_cartridge": "",
                "cart_score": 0.0,
                "cart_conflict": False,
                "alt_cartridge": "",
            }

            # 金额相等才是最终满价判据。低价物品会因向下取整在 117%/118% 提前撞到峰值金额；
            # 只比溢价率会漏卖。金额列有一侧读不到时才退回旧的溢价率交集判据。
            current_dets = _in_cell(amounts, top, upper_end)
            monthly_dets = _in_cell(amounts, mid, bottom) if mid is not None else []
            current_rates = [d for d in _in_cell(prices, top, upper_end) if RE_PCT.search(d["text"])]
            monthly_rates = [d for d in _in_cell(prices, mid, bottom) if RE_PCT.search(d["text"])] if mid is not None else []
            top_money, bot_money = _cell_money(current_dets), _cell_money(monthly_dets)
            top_pct, bot_pct = _cell_pcts(current_rates), _cell_pcts(monthly_rates)
            if len(top_money) == 1:
                item_data["current_price"] = next(iter(top_money))
            if len(bot_money) == 1:
                item_data["peak_price"] = next(iter(bot_money))
            if len(top_pct) == 1:
                item_data["current_rate"] = int(next(iter(top_pct)))
            if len(bot_pct) == 1:
                item_data["peak_rate"] = int(next(iter(bot_pct)))
            # 下格的基础价位置已定，删掉金币等非数字后按整数读，只作交叉核对
            bases = _base_digits(_in_cell(names, mid, bottom)) if mid is not None else []
            # 局部救援的裁剪中心优先用实读倍率框，缺读时退到标签框
            quote_y = (sum(d["cy"] for d in current_rates) / len(current_rates) if current_rates
                       else row["current"]["cy"])
            mon_y = None
            if mid is not None:
                mon_y = (sum(d["cy"] for d in monthly_rates) / len(monthly_rates) if monthly_rates
                         else row["monthly"]["cy"])
            _read_prices(context, screenshot, item_data, current=current_dets, monthly=monthly_dets,
                         bases=bases, centers=(quote_y, mon_y), columns=price_columns, cfg=price_cfg)

            # 末行缺「每月」时上格仍完整，照读今天的卡带；被截断的月度卡带不采信
            day_dets, month_dets, bounds = _cart_cells(carts, top, mid if mid is not None else upper_end,
                                                       bottom, cart_roi)
            if mid is None:
                month_dets = []
            day_cart, day_score, basis, evidence = _read_cartridge(
                day_dets, context, screenshot, rescue_cfg, bounds, name)
            item_data["target_cartridge"] = day_cart
            item_data["current_cartridge"] = day_cart
            item_data["current_cartridge_raw"] = _cart_group(day_dets)[0]
            item_data["monthly_cartridge"] = _cart_group(month_dets)[0]
            item_data["cartridge_read_basis"] = basis
            item_data["cartridge_evidence"] = {key: value for key, value in evidence.items() if key != "attempts"}
            item_data["cart_conflict"] = evidence.get("decision_reason") in (
                "complete_crop_conflict", "inline_number_conflict")
            item_data["cart_score"] = day_score

            results.append(item_data)

        return results
