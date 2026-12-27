"""库存的统一读写入口：账号存档里 arbitrage.inventory 只由这里读写（位置是历史原因，不迁移）。

套利、背包仓检、记账、代币商店、刷粉、吸取掉落都从这里进。逐项数量走 set/invalidate，流程事实只进事件流；
热档的事件攒够了由 inventory_archive 归进冷档。
"""

import copy
import threading
from datetime import datetime, timezone

from . import mfaalog
from .inventory_archive import commit_inventory, inventory_facts
from .name_i18n import canon
from .persistent_store import PersistentStore


SCHEMA_VERSION = 2
_LOCK = threading.RLock()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def moment_of(text) -> datetime | None:
    """utc_now 写下的时刻文字 → 带时区的 datetime；解析不了、没有时区的返回 None（没时区的时刻不猜）。"""
    try:
        value = datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None
    return value if value.tzinfo is not None else None


def dict_child(parent: dict, key: str) -> dict:
    value = parent.get(key)
    if not isinstance(value, dict):
        value = {}
        parent[key] = value
    return value


def list_child(parent: dict, key: str) -> list:
    value = parent.get(key)
    if not isinstance(value, list):
        value = []
        parent[key] = value
    return value


def arbitrage_root(data: dict) -> dict:
    root = dict_child(data, "arbitrage")
    root["schema_version"] = SCHEMA_VERSION
    return root


def _inventory(data: dict) -> dict:
    inventory = dict_child(arbitrage_root(data), "inventory")
    inventory["schema_version"] = SCHEMA_VERSION
    dict_child(inventory, "items")
    latest = dict_child(inventory, "latest")
    dict_child(latest, "cooking")
    # observations 是 v1 留下的完整观察历史。保留已有内容以免升级时丢资料，
    # 但 v2 不再追加大块 OCR 明细；最新状态走 latest，历史只追加紧凑 events。
    list_child(inventory, "observations")
    list_child(inventory, "events")
    return inventory


def _save_inventory(data: dict, names=(), *, force=False) -> bool:
    inventory = _inventory(data)
    inventory["events"][-1]["item_facts"] = inventory_facts(inventory["items"], names)
    return commit_inventory(data, inventory, PersistentStore, force=force)


def save_cooking_stock_observation(record: dict) -> bool:
    """保存料理菜单业务状态；OCR 候选等排错明细由识别 details 承担。"""
    observed_at = record.get("observed_at") or utc_now()
    with _LOCK:
        data = PersistentStore.load()
        inventory = _inventory(data)
        current = inventory["items"]
        readable_items = []
        material_names = []
        for material in record.get("materials") or []:
            if not isinstance(material, dict):
                continue
            name = canon(str(material.get("name") or "").strip())
            if name and name not in material_names:
                material_names.append(name)
            quantity = material.get("stock")
            if not name or not isinstance(quantity, int) or isinstance(quantity, bool) or quantity < 0:
                continue
            fact = dict_child(current, name)
            fact.update({
                "quantity": quantity,
                "quantity_status": "known",
                "quantity_observed_at": observed_at,
                "quantity_source": "cooking_menu",
                "present": quantity > 0,
            })
            readable_items.append(name)

        recipe = canon(str(record.get("recipe") or "").strip())
        attempt = {
            "last_attempt_at": observed_at,
            "complete": bool(record.get("complete")),
            "selected_count": record.get("selected_count"),
            "material_names": material_names,
            "readable_item_names": readable_items,
        }
        latest = dict_child(inventory, "latest")
        if recipe:
            cooking = dict_child(latest, "cooking")
            previous = cooking.get(recipe)
            if attempt["complete"]:
                attempt["last_complete_at"] = observed_at
            elif isinstance(previous, dict) and previous.get("last_complete_at"):
                attempt["last_complete_at"] = previous["last_complete_at"]
            cooking[recipe] = attempt
        else:
            # 菜名没读出来时没有安全的 recipe key；只留最近一次未知尝试的状态。
            latest["cooking_unknown"] = attempt

        inventory["events"].append({
            "kind": "cooking_stock",
            "observed_at": observed_at,
            "recipe": recipe or None,
            "complete": attempt["complete"],
            "readable_item_names": readable_items,
            "quantities": {name: current[name]["quantity"] for name in readable_items},
            "unreadable_item_names": [name for name in material_names if name not in readable_items],
            "error_count": len(record.get("errors") or []),
        })
        return _save_inventory(data, readable_items)


def save_cooking_made(record: dict) -> bool:
    """记一次料理制作：制作前后的成品持有数与选的份数。

    做后持有数 = 做前 + 份数（consistent）才同时更新该料理的库存事实；对不上的只记事件，
    库存留着制作前的作废（未知），出售时到柜台再核对——没核过的数可能是没刷新的旧数，写成已知 0 会让 ④ 不去卖。
    """
    observed_at = record.get("observed_at") or utc_now()
    recipe = canon(str(record.get("recipe") or "").strip())
    after = record.get("owned_after")
    with _LOCK:
        data = PersistentStore.load()
        inventory = _inventory(data)
        names = []
        if recipe and record.get("consistent") and type(after) is int and after >= 0:
            fact = dict_child(inventory["items"], recipe)
            fact.update({
                "quantity": after,
                "quantity_status": "known",
                "quantity_observed_at": observed_at,
                "quantity_source": "cooking_detail",
                "present": after > 0,
            })
            names.append(recipe)
        inventory["events"].append({
            "kind": "cooking_made",
            "started_at": record.get("started_at"),
            "observed_at": observed_at,
            "recipe": recipe or None,
            "recipe_after": record.get("recipe_after"),
            "selected_count": record.get("selected_count"),
            "owned_before": record.get("owned_before"),
            "owned_after": after,
            "made": record.get("made"),
            "consistent": bool(record.get("consistent")),
        })
        return _save_inventory(data, names)


def set_inventory_quantities(quantities: dict[str, int], reason: str,
                             reference: dict | None = None) -> bool:
    """用执行后可确认的绝对数量覆盖当前库存，并留一条审计事件。"""
    observed_at = utc_now()
    normalized = {}
    for raw_name, quantity in quantities.items():
        name = canon(str(raw_name).strip())
        if not name or not isinstance(quantity, int) or isinstance(quantity, bool) or quantity < 0:
            continue
        normalized[name] = quantity
    if not normalized:
        return True

    with _LOCK:
        data = PersistentStore.load()
        inventory = _inventory(data)
        current = inventory["items"]
        for name, quantity in normalized.items():
            fact = dict_child(current, name)
            fact.update({
                "quantity": quantity,
                "quantity_status": "known",
                "quantity_observed_at": observed_at,
                "quantity_source": reason,
                "present": quantity > 0,
            })
        event = {
            "kind": "inventory_set",
            "observed_at": observed_at,
            "reason": reason,
            "quantities": normalized,
        }
        if reference:
            event["reference"] = copy.deepcopy(reference)
        inventory["events"].append(event)
        return _save_inventory(data, normalized)


def get_inventory_items() -> dict:
    """读取当前账号逐物品库存的副本，未知状态由调用方显式处理。"""
    with _LOCK:
        return copy.deepcopy(_inventory(PersistentStore.load())["items"])


def get_replenish_inventory(bag_run_id: str) -> dict:
    """只接受当前仓检尝试的汇总，按项取已确认量；旧存档与未知量不补成0。"""
    if not isinstance(bag_run_id, str) or not bag_run_id:
        raise ValueError("缺少当前仓检运行编号")
    with _LOCK:
        inventory = _inventory(PersistentStore.load())
        bag = inventory.get("latest", {}).get("bag", {})
        if not isinstance(bag, dict) or bag.get("run_id") != bag_run_id:
            raise ValueError("未取得当前仓检汇总")
        observed = set()
        for field in ("read_item_names", "absent_item_names", "reused_item_names"):
            observed.update(bag.get(field, []))
        unknown = set(bag.get("unknown_item_names", []))
        quantities = {}
        for name in sorted(observed - unknown):
            fact = inventory["items"].get(name, {})
            value = fact.get("quantity")
            if fact.get("quantity_status") == "known" and type(value) is int and value >= 0:
                quantities[name] = value
            else:
                unknown.add(name)
        return {"bag": copy.deepcopy(bag), "quantities": quantities, "unknown": sorted(unknown)}


def save_bag_stock_summary(record: dict) -> bool:
    """背包补查只保存覆盖情况；逐项数量通过统一 inventory_set 入口即时落盘。"""
    with _LOCK:
        data = PersistentStore.load()
        inventory = _inventory(data)
        summary = copy.deepcopy(record)
        inventory["latest"]["bag"] = summary
        inventory["events"].append({
            "kind": "bag_stock", "observed_at": summary["observed_at"],
            "complete": summary["complete"],
            "read_count": len(summary["read_item_names"]),
            "absent_count": len(summary["absent_item_names"]),
            "unknown_item_names": summary["unknown_item_names"],
        })
        return _save_inventory(data)


def invalidate_inventory_quantities(names: list[str], reason: str,
                                    reference: dict | None = None) -> bool:
    """执行已改变库存但数量未知时，作废旧数量；不把“卖过”猜成“卖光”。"""
    observed_at = utc_now()
    normalized = []
    seen = set()
    for raw_name in names:
        name = canon(str(raw_name).strip())
        if not name or name in seen:
            continue
        seen.add(name)
        normalized.append(name)
    if not normalized:
        return True

    with _LOCK:
        data = PersistentStore.load()
        inventory = _inventory(data)
        current = inventory["items"]
        for name in normalized:
            fact = dict_child(current, name)
            fact.pop("quantity", None)
            fact.pop("quantity_observed_at", None)
            fact.pop("present", None)
            fact["quantity_status"] = "unknown"
            fact["quantity_source"] = f"invalidated:{reason}"
            fact["quantity_invalidated_at"] = observed_at
        event = {
            "kind": "inventory_invalidate",
            "observed_at": observed_at,
            "reason": reason,
            "items": normalized,
        }
        if reference:
            event["reference"] = copy.deepcopy(reference)
        inventory["events"].append(event)
        return _save_inventory(data, normalized)


def apply_inventory_delta(changes: dict[str, int], reason: str, reference: dict | None = None) -> dict:
    """为购买、制作、出售预留的统一库存更新入口；未知基数只记事件，不猜当前量。"""
    observed_at = utc_now()
    result = {"applied": {}, "unknown": [], "conflicts": []}
    normalized_changes = {}
    for raw_name, delta in changes.items():
        name = canon(str(raw_name).strip())
        if not name or not isinstance(delta, int) or isinstance(delta, bool) or delta == 0:
            continue
        normalized_changes[name] = normalized_changes.get(name, 0) + delta

    with _LOCK:
        data = PersistentStore.load()
        inventory = _inventory(data)
        current = inventory["items"]
        for name, delta in normalized_changes.items():
            fact = dict_child(current, name)
            quantity = fact.get("quantity")
            if (not isinstance(quantity, int) or isinstance(quantity, bool)
                    or fact.get("quantity_status") != "known"):
                fact["quantity_status"] = "unknown"
                result["unknown"].append(name)
                continue
            new_quantity = quantity + delta
            if new_quantity < 0:
                fact.pop("quantity", None)
                fact["quantity_status"] = "unknown"
                result["conflicts"].append(name)
                continue
            fact.update({
                "quantity": new_quantity,
                "quantity_status": "known",
                "quantity_observed_at": observed_at,
                "quantity_source": f"delta:{reason}",
                "present": new_quantity > 0,
            })
            result["applied"][name] = new_quantity
        event = {
            "kind": "inventory_delta",
            "observed_at": observed_at,
            "reason": reason,
            "changes": normalized_changes,
            "result": copy.deepcopy(result),
        }
        if reference:
            event["reference"] = copy.deepcopy(reference)
        inventory["events"].append(event)
        if not _save_inventory(data, normalized_changes):
            mfaalog.error("[ArbitrageStore] 库存变化写入失败")
    return result


_RECORD_FIELDS = (
    "scan_id", "label", "note", "started_at", "finished_at", "job_id", "profile", "scope", "target_count",
    "complete", "termination", "continuity", "pages", "quantities", "absent", "unknown", "cells", "timing_ms",
    "origin", "corner",
)


def save_scan_record(record: dict) -> dict | None:
    """保存一次带标签的扫描记录：热档按标签只留最近一次摘要，完整记录作为事件进冷档。

    数量已由逐页 set_inventory_quantities 写入；本事件不再附带 item_facts。
    返回带账号内序号 seq 的事件副本，保存失败返回 None。
    """
    label = record.get("label")
    if not isinstance(label, str) or not label.strip():
        raise ValueError("扫描记录缺少标签")
    with _LOCK:
        data = PersistentStore.load()
        inventory = _inventory(data)
        latest = inventory["latest"]
        previous = latest.get("scan_seq")
        seq = previous + 1 if type(previous) is int and previous >= 0 else 1
        latest["scan_seq"] = seq
        event = {key: copy.deepcopy(record[key]) for key in _RECORD_FIELDS if key in record}
        event.update(kind="inventory_scan", seq=seq,
                     observed_at=record.get("finished_at") or utc_now())
        dict_child(latest, "scans")[label] = {
            "scan_id": event.get("scan_id"),
            "seq": seq,
            "started_at": event.get("started_at"),
            "finished_at": event.get("finished_at"),
            "complete": bool(event.get("complete")),
            "termination": event.get("termination"),
            "read_count": len(event.get("quantities") or {}),
            "absent_count": len(event.get("absent") or []),
            "unknown_item_names": sorted(event.get("unknown") or {}),
        }
        inventory["events"].append(event)
        if not _save_inventory(data):
            return None
        return copy.deepcopy(event)


def get_events() -> list:
    """热档里的事件副本。出报表时与冷档合起来就是该账号的全部凭证。"""
    with _LOCK:
        return copy.deepcopy(_inventory(PersistentStore.load())["events"])


def get_latest_scan(label: str) -> dict | None:
    """读取某个标签最近一次扫描的摘要副本；没有则返回 None。"""
    with _LOCK:
        latest = _inventory(PersistentStore.load())["latest"]
        summary = latest.get("scans", {}).get(label) if isinstance(latest.get("scans"), dict) else None
        return copy.deepcopy(summary) if isinstance(summary, dict) else None


_CURRENCY_FIELDS = (
    "label", "observed_at", "gold", "diamond", "tonic", "diamond_free", "diamond_paid", "diamond_paid_source",
    "icons_found", "detail_error", "detail_closed", "scan_id", "origin",
)


def save_currency_reading(record: dict) -> bool:
    """保存一次顶栏货币读数（钻石、金币、天赋神药，及钻石免费 / 付费）：事件进冷档，热档 latest.currency 留最近一次。

    读不到的项为 None，原样记下，不补零。货币不是背包物品，不写进 items。
    跟着盘点读的挂 scan_id；不跟盘点的（商店兑换前后各一次）scan_id 为空、带 origin 指回读它的记账位置。
    """
    event = {key: copy.deepcopy(record.get(key)) for key in _CURRENCY_FIELDS if key != "origin" or record.get(key)}
    event["kind"] = "currency_reading"
    event["observed_at"] = event["observed_at"] or utc_now()
    with _LOCK:
        data = PersistentStore.load()
        inventory = _inventory(data)
        inventory["latest"]["currency"] = {key: value for key, value in event.items() if key != "kind"}
        inventory["events"].append(event)
        return bool(_save_inventory(data))


_MARK_FIELDS = ("mark", "type", "at", "session", "task", "node", "tasks", "cards")


def save_ledger_mark(record: dict) -> bool:
    """保存一条记账标记（流程走到了某个位置）：只进事件流，不动 items 与 latest。

    标记只记事实——哪个节点、哪个任务、什么类型、什么时刻，以及上一条标记以来框架报过的任务起止；
    盘没盘、算谁的都不在这里（盘点记录自己带 origin 指回触发它的位置）。
    """
    event = {key: copy.deepcopy(record[key]) for key in _MARK_FIELDS if key in record}
    event["kind"] = "ledger_mark"
    event["observed_at"] = event.get("at") or utc_now()
    with _LOCK:
        data = PersistentStore.load()
        _inventory(data)["events"].append(event)
        return bool(_save_inventory(data))


_TOKEN_FIELDS = ("shop", "phase", "balance", "at", "session", "task")


def save_token_balance(record: dict) -> bool:
    """保存一次主页面商店的代币余额读数（进店、离店各一条，agent/action/token_shop.py 读的）：只进事件流。

    代币不是背包物品、也不是顶栏货币，只在报表「商店兑换」一节列出每家店花掉多少（代币商店接入计划 §2.4）；
    按店名记，不读代币名。读不到的余额为 None，原样记下。
    """
    event = {key: copy.deepcopy(record[key]) for key in _TOKEN_FIELDS if key in record}
    event["kind"] = "token_balance"
    event["observed_at"] = event.get("at") or utc_now()
    with _LOCK:
        data = PersistentStore.load()
        _inventory(data)["events"].append(event)
        return bool(_save_inventory(data))


_POWDER_FIELDS = ("run", "phase", "at", "session", "task", "ledger", "scan_id", "setting", "plan", "outcome", "reason",
                  "made", "tonic_bought", "hunts")


def save_powder_run(record: dict) -> bool:
    """保存刷粉一次执行的开始或结束（agent/action/equip_powder.py）：只进事件流，不动 items 与 latest。

    开始那条在动手消耗之前写：这次的编号、开始读数是哪一次盘点、当时库存记账开没开、方案摘要；
    结束那条在做完或中途停下时写：怎么结束的、结束读数是哪一次盘点（中途停下没有）、实际做掉与买进打到的数。
    两次盘点与挂在它们名下的顶栏读数照常存；做账靠这两条认出哪两次盘点是刷粉的一头一尾。
    """
    event = {key: copy.deepcopy(record[key]) for key in _POWDER_FIELDS if key in record}
    event["kind"] = "powder_run"
    event["observed_at"] = event.get("at") or utc_now()
    with _LOCK:
        data = PersistentStore.load()
        _inventory(data)["events"].append(event)
        return bool(_save_inventory(data))


_LOOT_FIELDS = ("card", "end", "session", "task", "entered_at", "first_at", "last_at", "at", "points", "items",
                "unknown", "unread", "stuck")


def save_collect_loot(record: dict) -> bool:
    """保存一次进卡的吸取掉落（每进一次卡一条，utils/loot_cards.py 交出来的）：只进事件流，不动 items 与 latest。

    数量是放技能时左侧获得列表读到的，不是库存读数；报表只拿它把吸取的盘点总数分到各张卡带上。
    """
    event = {key: copy.deepcopy(record[key]) for key in _LOOT_FIELDS if key in record}
    event["kind"] = "collect_loot"
    event["observed_at"] = event.get("at") or utc_now()
    with _LOCK:
        data = PersistentStore.load()
        _inventory(data)["events"].append(event)
        return bool(_save_inventory(data))
