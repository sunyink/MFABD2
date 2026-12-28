"""实扫行情的存档：按天存进所有账号共用的共享存档，同一天复用。"""

import copy

from utils.inventory_store import _LOCK, arbitrage_root, dict_child, list_child, utc_now
from utils.name_i18n import canon
from utils.persistent_store import SharedStore
from ..arbitrage_calendar import market_day


MARKET_PARSER_VERSION = 8
MARKET_RETENTION_DAYS = 62


def _trim_mapping(mapping: dict, limit: int) -> None:
    for key in sorted(mapping)[:-limit]:
        del mapping[key]


def _trim_list(items: list, limit: int) -> None:
    if len(items) > limit:
        del items[:-limit]


def _normalized_market_items(items: list[dict]) -> list[dict]:
    normalized = {}
    optional = (
        "base_price",
        "name_confirmed",
        "price_read_basis",
        "current_price",
        "peak_price",
        "current_rate",
        "peak_rate",
        "max_price_basis",
        "target_cartridge",
        "cart_score",
        "cart_conflict",
        "alt_cartridge",
        "current_cartridge",
        "current_cartridge_raw",
        "monthly_cartridge",
        "cartridge_read_basis",
    )
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get("name", "")).strip()
        name = canon(raw_name)
        if not name:
            continue
        saved = {"name": name, "is_max_price": bool(item.get("is_max_price"))}
        observed_name = item.get("raw_name") or raw_name
        if observed_name != name:
            saved["raw_name"] = observed_name
        for key in optional:
            if key in item and item[key] not in (None, ""):
                saved[key] = copy.deepcopy(item[key])
        normalized[name] = saved
    return list(normalized.values())


def get_market_snapshot(day: str | None = None) -> dict | None:
    """读取当天完整且由当前解析器生成的共享行情；旧版上下行择优缓存需重扫。

    名称或金额没确认的行不使整份作废：记在 unconfirmed_names／unconfirmed_prices，各消费方逐行跳过
    （按 name_confirmed、price_read_basis；出售目标与补买价格都不采用），一行没读准不至于停掉整轮。
    """
    with _LOCK:
        data = SharedStore.load()
        days = dict_child(dict_child(arbitrage_root(data), "market"), "days")
        snapshot = days.get(day or market_day())
        if (not isinstance(snapshot, dict) or not snapshot.get("complete")
                or snapshot.get("parser_version") != MARKET_PARSER_VERSION):
            return None
        return copy.deepcopy(snapshot)


def slim_market_history() -> bool:
    """去掉旧存档里每行行情带着的识别明细，只留结果；确实去掉了东西才返回 True。

    明细是当年排查识别用的，攒两个月有三十多兆，每次读写存档都要多花几秒。现在的存档不再写它，去过一次就没有了。
    """
    evidence = {"name_evidence", "price_evidence", "cartridge_evidence"}
    with _LOCK:
        data = SharedStore.load()
        days = dict_child(dict_child(arbitrage_root(data), "market"), "days")
        heavy = [item for snapshot in days.values() if isinstance(snapshot, dict)
                 for item in snapshot.get("items") or [] if isinstance(item, dict) and evidence & item.keys()]
        for item in heavy:
            for key in evidence & item.keys():
                del item[key]
        return bool(heavy) and bool(SharedStore.save(data))


def save_market_snapshot(scan: dict, day: str | None = None) -> bool:
    """保存所有物品视图里的当天行情；完整缓存不会被失败重扫覆盖。"""
    observed_at = scan.get("observed_at") or utc_now()
    snapshot = {
        # day：进店那一刻的价目表日（店里的表过了 0 点不退出重进就不换，游戏 bug）。没给时按开扫时刻；新的一天按缺失重扫。
        "day": day or market_day(observed_at),
        "parser_version": MARKET_PARSER_VERSION,
        "observed_at": observed_at,
        "scope": "all_sellable_items",
        "complete": bool(scan.get("complete")),
        "termination_reason": scan.get("termination_reason", "unknown"),
        "pages_scanned": int(scan.get("pages_scanned", 0)),
        "items": _normalized_market_items(scan.get("items") or []),
        "cartridges_complete": bool(scan.get("cartridges_complete", False)),
        "unconfirmed_cartridges": list(scan.get("unconfirmed_cartridges") or []),
        "names_complete": bool(scan.get("names_complete", True)),
        "prices_complete": bool(scan.get("prices_complete", True)),
        "unconfirmed_names": list(scan.get("unconfirmed_names") or []),
        "unconfirmed_prices": list(scan.get("unconfirmed_prices") or []),
    }
    with _LOCK:
        data = SharedStore.load()
        market = dict_child(arbitrage_root(data), "market")
        days = dict_child(market, "days")
        previous = days.get(snapshot["day"])
        previous_usable = (isinstance(previous, dict) and previous.get("complete")
                           and previous.get("parser_version") == MARKET_PARSER_VERSION)
        if snapshot["complete"] or not previous_usable:
            days[snapshot["day"]] = snapshot
        attempts = list_child(market, "attempts")
        attempts.append({
            "day": snapshot["day"],
            "observed_at": snapshot["observed_at"],
            "complete": snapshot["complete"],
            "termination_reason": snapshot["termination_reason"],
            "pages_scanned": snapshot["pages_scanned"],
            "item_count": len(snapshot["items"]),
        })
        _trim_mapping(days, MARKET_RETENTION_DAYS)
        _trim_list(attempts, MARKET_RETENTION_DAYS * 3)
        return bool(SharedStore.save(data))
