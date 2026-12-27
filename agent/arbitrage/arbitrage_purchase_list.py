"""② 的采购名单：默认表与每卡带自选表的合成、本轮核实到哪、账号存档里已成功应用的收藏名单。"""

from collections import OrderedDict
import copy
import re

from utils.inventory_store import _LOCK, arbitrage_root, dict_child
from utils.name_i18n import canon
from utils.persistent_store import PersistentStore


DATA_NODE = "Arbitrage_ShopBuy_Data_Csm"
PREPARE_NODE = "Arbitrage_Buy_ListPrepare"
# 固定规则，不接受界面或节点参数覆盖；出现时只允许取消收藏。
FORCED_UNFAVORITES = frozenset({"天赋神药"})
# Earlier records could certify favorites without correcting OCR item names.
PURCHASE_NAME_VERSION = 1
_RUNS = OrderedDict()


def parse_items(raw):
    if not isinstance(raw, str):
        raise ValueError("采购默认名单必须为字符串")
    return {canon(item.strip()) for item in re.split(r"[，,;|]+", raw) if item.strip()}


def resolve_purchase_table(defaults, catalog, overrides):
    """返回可用名单和逐卡错误；配置错误既不回退默认，也不代表空自选。"""
    result, errors = {}, {}
    for cartridge, definition in catalog.items():
        try:
            available = {canon(name) for name in definition["items"]} - FORCED_UNFAVORITES
            if cartridge in overrides:
                override = overrides[cartridge]
                if not isinstance(override, dict):
                    raise ValueError("自选表不可读")
                # 兼容旧配置，但不恢复天赋神药采购。
                override = {name: value for name, value in override.items()
                            if canon(name) not in FORCED_UNFAVORITES}
                if set(override) != set(definition["items"]) - FORCED_UNFAVORITES:
                    raise ValueError("自选表与货架目录不一致")
                if any(type(value) is not bool for value in override.values()):
                    raise ValueError("自选值必须为布尔")
                selected = {canon(name) for name, value in override.items() if value}
            else:
                selected = parse_items(defaults[cartridge]) - FORCED_UNFAVORITES
            if not selected <= available:
                raise ValueError(f"采购名单包含目录外商品: {selected - available}")
            result[cartridge] = selected
        except (KeyError, TypeError, ValueError) as exc:
            errors[cartridge] = str(exc)
    return result, errors


def changed_cartridges(table, applied):
    """比较当前名称识别版本的成功清单；周周期仍由 Pipeline 决定。"""
    pending = []
    for cartridge, selected in table.items():
        previous = applied.get(cartridge, {})
        try:
            items = previous["items"]
            same = (previous.get("name_version") == PURCHASE_NAME_VERSION
                    and isinstance(items, list) and all(isinstance(item, str) for item in items)
                    and {canon(item) for item in items} == selected)
        except (KeyError, TypeError, ValueError):
            same = False
        if not same:
            pending.append(cartridge)
    return pending


def put_purchase_run(task_id, table, pending, failed_cards=None):
    _RUNS[task_id] = {"account_id": PersistentStore._current_account_id,
                      "table": table, "pending": set(pending), "failed_cards": dict(failed_cards or {}),
                      "scan_error": ""}
    _RUNS.move_to_end(task_id)
    while len(_RUNS) > 16:
        _RUNS.popitem(last=False)
    return _RUNS[task_id]


def clear_purchase_run(task_id):
    _RUNS.pop(task_id, None)


def get_purchase_run(task_id):
    value = _RUNS.get(task_id)
    if value is not None and value["account_id"] != PersistentStore._current_account_id:
        clear_purchase_run(task_id)
        raise ValueError("采购过程中账号改变，旧名单不可继续使用")
    return value


def completed_purchase_items(task_id, day):
    """仅排除本轮已确认常规采购、且收藏核实过的最终名单，不把默认表当成交。"""
    run = get_purchase_run(task_id)
    if run is None or run.get("scan_error") or run.get("completed_day") != day:
        return set()
    unverified = run["pending"] | run["failed_cards"].keys()
    return {(canon(cartridge.split(":", 1)[1]), item)
            for cartridge, items in run["table"].items() if cartridge not in unverified
            for item in items}


def get_purchase_alignments() -> dict:
    """当前账号各卡带已成功应用的收藏名单；不从共享存档借用。"""
    with _LOCK:
        rows = arbitrage_root(PersistentStore.load()).get("purchase_alignments", {})
        if not isinstance(rows, dict):
            raise ValueError("采购收藏记录格式错误")
        return copy.deepcopy(rows)


def save_purchase_alignment(cartridge: str, items) -> bool:
    """仅由收藏实际核对成功的回调调用；失败不更新该卡带基准。"""
    with _LOCK:
        data = PersistentStore.load()
        rows = dict_child(arbitrage_root(data), "purchase_alignments")
        rows[cartridge] = {"items": sorted(set(items)), "name_version": PURCHASE_NAME_VERSION}
        return bool(PersistentStore.save(data))


def invalidate_purchase_alignment(cartridge: str) -> bool:
    """重新核对前撤销旧基准，避免部分点星后失败仍复用旧成功记录。"""
    return invalidate_purchase_alignments((cartridge,))


def invalidate_purchase_alignments(cartridges) -> bool:
    """全扫前一次撤销旧清单；漏扫卡带下次仍按无记录重试。"""
    with _LOCK:
        data = PersistentStore.load()
        rows = dict_child(arbitrage_root(data), "purchase_alignments")
        stale = set(cartridges) & rows.keys()
        if not stale:
            return True
        for cartridge in stale:
            del rows[cartridge]
        return bool(PersistentStore.save(data))
