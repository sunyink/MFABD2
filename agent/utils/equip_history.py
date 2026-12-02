"""刷粉推荐档位要的每周进账：一段时间首尾两次读数的差额，加回这段时间刷粉自己花掉的。

纯函数，不读写文件、不依赖框架；凭证与定稿日表由调用方读好传进来。

历史线分两级，每样东西（金币与五种材料）各取各的首端：
1. 日常的期末数（优先）：库存记账定稿日表的期末余额；没有定稿表的日子，从账里取那天最后一次读到的数。
2. 刷粉自己的前后读数（退路）：每次刷粉开始、结束存下的盘点与顶栏读数，不看记账开没开都有。
首端是相隔 MIN_DAYS 天以上、MAX_DAYS 天以内最早的一个点；末端是这次刷粉的开始读数。
每周净进 = (末端 − 首端 + 这段时间各次刷粉净花掉的) ÷ 周数。刷粉净花取它前后两次读数之差（狩猎得到的已在里面抵掉）；
中途停下、没有结束读数的那次，取它记下的做掉、买进与狩猎所得；连记录都没有、或有一步做没做成说不准（狩猎没等到奖励页、
点了「强化」没等到结果框），那几样就算不出，不给数。
"""

from datetime import datetime, timezone

from .inventory_ledger import CURRENCY, SUSPECT_MIN, _powder_rows, ts

DAY = 86400.0
MIN_DAYS, MAX_DAYS = 7, 56
# 刷粉前后的盘点：现在的标签是「刷粉开始」「刷粉结束」，12-01 之前只有开始那次、标签「刷粉」；都带同一个备注。
POWDER_NOTE = "EquipPowder"
POWDER_LABELS = ("刷粉", "刷粉开始", "刷粉结束")


def day_of(seconds: float) -> str:
    """游戏日（09:00 KST 换日，正好是 UTC 日期）。"""
    return datetime.fromtimestamp(seconds, timezone.utc).date().isoformat()


def _add(points: dict, name, at, quantity) -> None:
    if at is not None and type(quantity) is int and quantity >= 0:
        points.setdefault(name, {})[at] = quantity   # 同一个读数被后面的表沿用时只算一次


def daily_points(balances, ledger=None) -> dict:
    """日常的期末数 → {名字: [(读到它的时刻, 数量)]}，按时刻排。

    balances：{游戏日: 定稿日表的期末余额 {名字: {"quantity", "at"}}}。
    ledger：做账的结果（inventory_ledger.build_ledger）。给了就补上没有定稿表的日子——每个游戏日每样东西最后一次读到的数。
    """
    points = {}
    for rows in (balances or {}).values():
        for name, row in (rows or {}).items():
            if isinstance(row, dict):
                _add(points, name, ts(row.get("at")), row.get("quantity"))
    if ledger:
        scans = ledger["scans"]
        for name, entry in ledger["items"].items():
            last = {}
            for index, quantity in entry["readings"]:
                if scans[index]["day"] not in (balances or {}):
                    last[scans[index]["day"]] = (scans[index]["ts"], quantity)
            for at, quantity in last.values():
                _add(points, name, at, quantity)
    return {name: sorted(rows.items()) for name, rows in points.items()}


def powder_scans(vouchers) -> dict:
    """刷粉前后的读数：{盘点编号: {"at": 盘完的时刻, "readings": {名字: 数}}}。判 0 的记 0；挂在它名下的顶栏读数并进去。"""
    scans = {}
    for event in vouchers:
        if event.get("kind") != "inventory_scan" or not (
                event.get("note") == POWDER_NOTE or event.get("label") in POWDER_LABELS):
            continue
        at = ts(event.get("finished_at"))
        if at is None or isinstance(event.get("origin"), dict):
            continue
        readings = {name: quantity for name, quantity in (event.get("quantities") or {}).items()
                    if type(quantity) is int and quantity >= 0}
        readings.update(dict.fromkeys(event.get("absent") or (), 0))
        scans[event.get("scan_id")] = {"at": at, "readings": readings}
    for event in vouchers:
        scan = scans.get(event.get("scan_id")) if event.get("kind") == "currency_reading" else None
        if scan is not None:
            for name, field in CURRENCY:
                if type(event.get(field)) is int:
                    scan["readings"][name] = event[field]
    return scans


def powder_points(scans) -> dict:
    """刷粉前后的读数当历史线用：{名字: [(时刻, 数量)]}。"""
    points = {}
    for scan in scans.values():
        for name, quantity in scan["readings"].items():
            _add(points, name, scan["at"], quantity)
    return {name: sorted(rows.items()) for name, rows in points.items()}


def powder_runs(vouchers, scans=None) -> list:
    """执行过的刷粉（记账开没开都算）：[{"at": 开始读数的时刻, "open": 开始读数, "close": 结束读数或 None,
    "outcome", "made", "tonic_bought", "hunts"}]，按时刻排。开始读数找不到的那次不成行。"""
    scans = powder_scans(vouchers) if scans is None else scans
    rows = []
    for run in _powder_rows(vouchers):
        opened, closed = scans.get(run["open"]), scans.get(run["close"])
        if opened is not None:
            rows.append({"at": opened["at"], "open": opened["readings"], "close": closed["readings"] if closed else None,
                         "outcome": run["outcome"], "made": run["made"], "tonic_bought": run["tonic_bought"],
                         "hunts": run["hunts"]})
    rows.sort(key=lambda row: row["at"])
    return rows


def _number(value) -> int:
    return value if type(value) is int else 0


def spent(run, key, name):
    """一次刷粉在这样东西上净花掉多少（用掉的减去狩猎得到的）；算不出返回 None。key 是求解器的键（gold / wood / …）。"""
    before, after = run["open"].get(name), (run["close"] or {}).get(name)
    if before is not None and after is not None:
        return before - after
    if run["outcome"] is None:
        return None   # 进程中途没了：做掉多少没有记录
    made, hunt = run["made"] or {}, (run["hunts"] or {}).get(key if key in ("gold", "wood") else "")
    unsure = made.get("unsure") or {}
    if unsure and (key == "gold" or name in (unsure.get("materials") or {})):
        return None   # 点了「强化」没等到结果框：那一批做没做成说不准
    got = 0 if not hunt else hunt.get("got")
    if type(got) is not int:
        return None   # 点了「狩猎」没等到奖励页，或到账没读到实数：到没到账、到了多少不确定
    if key == "gold" and (run["tonic_bought"] or {}).get("unsure"):
        return None   # 点了「购买」核不上：那一单买没买成说不准
    if key == "gold":
        return _number(made.get("gold")) + _number((run["tonic_bought"] or {}).get("gold")) - got
    return _number((made.get("materials") or {}).get(name)) - got


def _first(points, now, latest):
    """首端：相隔 MIN_DAYS 天以上、MAX_DAYS 天以内最早的一个点。判成 0、而这样东西别的读数又不少的，多半是漏读，不拿来当首端。"""
    most = max([quantity for _, quantity in points] + [latest])
    for at, quantity in points:
        if MIN_DAYS * DAY <= now - at <= MAX_DAYS * DAY and (quantity > 0 or most < SUSPECT_MIN):
            return at, quantity
    return None


def weekly_income(now, stock, names, daily, fallback, runs) -> dict:
    """每周净进多少。now：这次刷粉开始读数的时刻（秒）；stock：{键: 这次读到的数}；names：{键: 账里的名字}，
    键是求解器的（gold 与五种材料）；daily、fallback：两级历史线 {名字: [(时刻, 数量)]}；runs：powder_runs 的结果。

    算得出：{"ok": True, "weekly": {键: 每周净进，整数，可以是负的}, "items": {键: 明细}, "since": 最早的首端时刻, "weeks": 最长的周数}。
    算不出：{"ok": False, "reason": "short" | "unknown_run", "names": 卡在哪几样, "at": 相关时刻或 None}。
    """
    items, short = {}, []
    for key, name in names.items():
        first, source = _first(daily.get(name) or [], now, stock[key]), "daily"
        if first is None:
            first, source = _first(fallback.get(name) or [], now, stock[key]), "powder"
        if first is None:
            short.append(name)
            continue
        items[key] = {"name": name, "from_at": first[0], "from": first[1], "to": stock[key], "source": source}
    if short:
        seen = [at for name in short for at, _ in (daily.get(name) or []) + (fallback.get(name) or []) if at < now]
        return {"ok": False, "reason": "short", "names": short, "at": min(seen) if seen else None}
    for key, item in items.items():
        used = 0
        for run in runs:
            if item["from_at"] <= run["at"] < now:
                cost = spent(run, key, item["name"])
                if cost is None:
                    return {"ok": False, "reason": "unknown_run", "names": [item["name"]], "at": run["at"]}
                used += cost
        weeks = (now - item["from_at"]) / (7 * DAY)
        item.update(spent=used, weeks=weeks, weekly=round((item["to"] - item["from"] + used) / weeks))
    return {"ok": True, "weekly": {key: item["weekly"] for key, item in items.items()}, "items": items,
            "since": min(item["from_at"] for item in items.values()),
            "weeks": max(item["weeks"] for item in items.values())}
