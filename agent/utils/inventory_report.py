"""库存记账：从账制表——某一个游戏日的报表模型。

纯函数，只吃账（inventory_ledger.build_ledger 的结果），不回头看凭证、不读写文件。
归日：一日的账只算到当天最后一盘——期初是当天第一盘，期末是当天最后一盘，各列只收这两盘之间的区间。
下一个游戏日的盘点还没来时只能记账（期中）；来了就结账（期末），结账用的就是最后一次记账的数，不拿次日的读数改它（U76）。
结转：结账定稿的表带一份期末余额（balance），每样东西一行，当天没读到的沿用上一张表的数。下一日的期初是它自己第一盘
读到的数，与上日期末的差额（隔夜那一段的变化、没读准后来补上的）全部记成期初调整，定稿的表不回头改（U75）。
"""

from .inventory_ledger import CURRENCY_SCOPE, EXCHANGE, POWDER, SUSPECT_MIN, items_until, ts
from .ledger_rules import ALL_SCOPES, NEEDS, game_day as _game_day

SCHEMA = "ledger-report/2"
KIND_LABEL = {"daily": "日常", "collect": "吸取", "shop": "商店", "exchange": "商店兑换", "powder": "刷粉", "outside": "期间外",
              "mixed": "混合", "later": "次日以后"}
GROUPS = (("money", "货币票券"), ("ingredient", "存货 · 食材"), ("dish", "存货 · 料理"), ("growth", "养成材料"),
          ("other", "其他"))
GROUP_OF = {"currency": "money", "ticket": "money", "ingredient": "ingredient", "dish": "dish", "growth": "growth",
            "craft": "growth"}
VALUED = ("ingredient", "dish")
GOLD = "金币"
TONIC = "天赋神药"
POWDER_ITEM = "精炼粉末"
# 「七、刷粉」逐样列的东西：得到的粉、两样货币、五种装备制作材料。
POWDER_ROWS = (POWDER_ITEM, GOLD, TONIC, "普通皮革", "普通布料", "泥炭", "原木", "铁矿石")
REASONS = {"unknown": "中间有盘点没读到它", "unread": "中间有盘点没读到顶栏", "out_of_scope": "中间的盘点不扫这一科目",
           "missed": "中间有盘点没盘完", "suspect_zero": "中间那次盘点把它判成了 0，前后读数相同，按漏读处理"}


def _unit(prices, scan, name):
    if not prices:
        return None
    row = (prices.get(scan["scan_id"]) or {}).get(name)
    return row if isinstance(row, dict) and type(row.get("unit")) is int else None


def _balance_row(quantity, at, price=None) -> dict:
    """期末余额里的一行：数量、读到它的那次盘点的时刻，有单价时带上单价。"""
    row = {"quantity": quantity, "at": at}
    if price:
        row["unit"] = price["unit"]
    return row


def _ledger_prior(ledger, first, prices) -> dict:
    """手上没有上一张定稿的表时，从账里推它会写的期末余额：上一日最后一盘为止，每样东西最后一次读到的数。

    只看到上一日最后一盘为止的账（items_until），与那张表定稿时看到的一样。
    """
    scans = ledger["scans"]
    if first <= 0:
        return {}
    result = {}
    for name, entry in items_until(ledger, first - 1).items():
        index, quantity = entry["readings"][-1]
        valued = prices is not None and GROUP_OF.get(entry["category"], "other") in VALUED
        result[name] = _balance_row(quantity, scans[index]["at"], _unit(prices, scans[index], name) if valued else None)
    return result


def _gap_reason(name, entry, origin, today) -> str:
    """上日期末与本日第一次读到的数不一样，是哪一种。today：本日里排在它第一次读数之前、没读到它的那几次盘点。

    本日第一盘就读到了（today 为空）是最平常的一种：差额就是隔夜那一段的变化。否则还并进了本日开头的一截，
    按没读到的原因分，口径同 inventory_ledger._chains。
    """
    doubted = {miss["scan"] for miss in entry.get("suspect") or ()}
    scope = entry.get("scope")
    if origin in doubted or any(scan["id"] in doubted for scan in today):
        return "suspect_zero"   # 上一张表上的 0（或本日开头的 0）夹在两次相同的读数之间：漏读
    if not today:
        return "overnight"
    if any(name in scan["unknown"] for scan in today):
        return "unknown"
    if scope == CURRENCY_SCOPE:
        return "unread"
    return "out_of_scope" if all(scope not in scan["scope"] for scan in today) else "missed"


def _items(ledger, chains, first, prices, prior):
    """逐物品：当天的期初、各列变动、跨区间合并、期末，以及（给了单价时）量价分解。

    chains：只看到当天最后一盘为止的读数链（items_until）。期初是当天第一次读到的数，期末是当天最后一次读到的数。
    上日期末看 prior——上一张定稿表的期末余额 {物品: {"quantity", "at", "unit"}}，不回头翻更早的凭证（U75）；
    它与本日期初的差额记成期初调整，单列，不进各列与损益（U67-1、U76）。
    """
    scans, intervals = ledger["scans"], ledger["intervals"]
    by_time = {scan["at"]: index for index, scan in enumerate(scans)}
    rows, unread = [], []
    for name, entry in chains.items():
        readings = [(index, quantity) for index, quantity in entry["readings"] if index >= first]
        if not readings:
            unread.append(name)
            continue
        pieces = [piece for piece in entry["pieces"] if piece["from"] >= first]
        opening_at, opening = readings[0]
        carried = prior.get(name)   # 上日期末；与本日期初对得上就没有要调整的
        if carried is not None and carried["quantity"] == opening:
            carried = None
        closing_at, closing = (pieces[-1]["to"], pieces[-1]["close"]) if pieces else readings[-1]
        group = GROUP_OF.get(entry["category"], "other")
        valued = group in VALUED and prices is not None
        price_open = _unit(prices, scans[opening_at], name) if valued else None
        price = _unit(prices, scans[closing_at], name) if valued else None
        deltas, spans, flows, reval, priced = {}, [], {}, 0, valued and price_open is not None and price is not None
        for piece in pieces:
            span = range(piece["from"], piece["to"])
            kinds = _owners(intervals, span, entry.get("scope"), name)
            before, after = (_unit(prices, scans[piece["from"]], name), _unit(prices, scans[piece["to"]], name)) \
                if valued else (None, None)
            priced = priced and before is not None and after is not None
            delta = piece["delta"]
            split = _bar_share(intervals, span, name) if entry.get("scope") == CURRENCY_SCOPE else None
            if split is not None:   # 兑换与套利同一段：顶栏这两样按兑换前后的读数先拆给兑换，余下的照常归
                deltas[EXCHANGE] = deltas.get(EXCHANGE, 0) + split
                delta -= split
            flow = delta * after["unit"] if priced else None
            if priced:
                reval += piece["open"] * (after["unit"] - before["unit"])
            if len(kinds) == 1:
                deltas[kinds[0]] = deltas.get(kinds[0], 0) + delta
                if priced:
                    flows[kinds[0]] = flows.get(kinds[0], 0) + flow
            elif delta:   # 合起来没变的不列：各段无从分开，也没有可列的数
                spans.append({"cols": kinds, "delta": delta, "from": scans[piece["from"]]["id"],
                              "to": scans[piece["to"]]["id"], "reason": piece.get("reason") or "cross_day",
                              "flow": flow})
        value = None
        if priced:
            value = {"opening": opening * price_open["unit"], "closing": closing * price["unit"], "flows": flows,
                     "spans": sum(span["flow"] for span in spans), "reval": reval, "adjust": 0}
        elif valued and not opening and not closing and carried is None \
                and not any(piece["open"] or piece["close"] for piece in pieces):
            priced = True   # 一直是 0 的东西没有单价也不碍事：估值就是 0，不必提醒
            value = {"opening": 0, "closing": 0, "flows": {}, "spans": 0, "reval": 0, "adjust": 0}
        adjust, gaps, origin = None, [], None
        if carried is not None:
            # 上次读到它的那一盘：还在这次装载的凭证里就按下标取中间的盘点，否则按时刻取。
            source = by_time.get(carried.get("at"))
            if source is not None:
                origin, gaps = scans[source]["id"], scans[source + 1:opening_at]
            else:
                since = ts(carried.get("at"))
                gaps = [scan for scan in scans[:opening_at] if since is None or scan["ts"] > since]
            today = scans[first:opening_at]   # 本日里排在它第一次读数之前的盘点
            worth, unit_before = None, None
            if value is not None and price_open is not None:
                # 期初的估值按调整后的期初；与上日期末的估值之差就是调整的金额（含两次单价之差）。
                unit_before = {"unit": carried["unit"]} if type(carried.get("unit")) is int else price_open
                worth = value["adjust"] = value["opening"] - carried["quantity"] * unit_before["unit"]
            adjust = {"before": carried["quantity"], "before_at": origin, "before_time": carried.get("at"),
                      "price_before": unit_before, "delta": opening - carried["quantity"],
                      "reason": _gap_reason(name, entry, origin, today),
                      "missing_at": [scan["id"] for scan in gaps], "value": worth}
        # 疑似漏读的 0 是按全部历史认的；只报落在本日各段（含期初调整那一段）中间的，别的日子不再带出。
        inside = {scans[index]["id"] for piece in pieces for index in range(piece["from"] + 1, piece["to"])}
        inside |= {scan["id"] for scan in gaps} | ({origin} if origin else set())
        suspect = [miss for miss in entry.get("suspect") or [] if miss["scan"] in inside]
        # 一大笔库存在一段里清零、这一段又没有它的出售或制作记录：多半是盘点漏读，提醒但不改数。
        emptied = next((piece["open"] for piece in pieces
                        if piece["to"] - piece["from"] == 1 and piece["open"] >= SUSPECT_MIN and piece["close"] == 0
                        and name not in intervals[piece["from"]]["book"]["sales"]
                        and not intervals[piece["from"]]["book"]["cooked"]), None)
        rows.append({
            "name": name, "category": entry["category"], "group": group, "kind": entry.get("kind"),
            "scope": entry.get("scope"), "opening": opening, "closing": closing, "total": closing - opening,
            "opening_at": scans[opening_at]["id"], "closing_at": scans[closing_at]["id"],
            "deltas": deltas, "spans": spans, "price": price, "price_open": price_open, "value": value,
            "unpriced": valued and not priced, "emptied": emptied, "suspect": suspect,
            "adjust": adjust})
    return rows, sorted(unread)


def _columns(day_intervals, scans_by_id):
    cols = {}

    def column(key):
        return cols.setdefault(key, {"key": key, "label": KIND_LABEL[key], "runs": 0, "minutes": 0, "flags": [], "scopes": [],
                                     "intervals": []})

    for interval in day_intervals:
        exchange = interval.get("exchange") or {}
        if exchange.get("combined"):
            # 兑换与套利同一段：另开「商店兑换」一列（排在商店前面，兑换先做），它只收 B 类与拆出来的金币、天赋神药。
            col = column(EXCHANGE)
            col["runs"] += 1
            col["intervals"].append(interval["id"])
            col["flags"] = sorted(set(col["flags"]) | (set(interval["flags"]) & {"unanchored", "unsettled", "cross_day"}))
            col["scopes"] = list(NEEDS[EXCHANGE])
            col["split"] = True   # 这一列有从套利段里拆出来的部分；只有兑换的段整段归它
        col = column(interval["kind"])
        col["runs"] += 1
        col["minutes"] += interval["minutes"]
        col["intervals"].append(interval["id"])
        col["flags"] = sorted(set(col["flags"]) | (set(interval["flags"]) - ({"unanchored"} if exchange.get("combined") else set())))
        both = set(scans_by_id[interval["from"]]["scope"]) & set(scans_by_id[interval["to"]]["scope"])
        col["scopes"] = list(NEEDS[EXCHANGE]) if interval["kind"] == EXCHANGE else sorted(set(col["scopes"]) | both)
    return list(cols.values())


def _owners(intervals, span, scope, name=None) -> list:
    """一笔变化（物品链上的一段，跨 span 这几个区间）归哪几列。兑换与套利同一段时按类别拆：B 类归兑换，其余归商店。
    B 类有一段归了兑换时，同一笔里吸取、套利那几段不算数——它们按设计不动 B（NEEDS 里没有这一类），这一笔整笔归兑换：
    B 只在开头与收尾盘，从上一次读到它到套利收尾之间动它的只有兑换（代币商店接入计划 §2.2、§3）。
    刷粉那一段只动它开始时读过的那几样（材料、精炼粉末、顶栏货币）：别的东西跨过它的一笔里，这一段不算数。"""
    owners = []
    for index in span:
        interval = intervals[index]
        kind = interval["kind"]
        if kind == POWDER and name not in (interval.get("tracked") or ()):
            continue
        if kind == "shop" and (interval.get("exchange") or {}).get("combined") and scope in NEEDS[EXCHANGE]:
            kind = EXCHANGE
        owners.append(kind)
    if EXCHANGE in owners and scope in NEEDS[EXCHANGE]:
        owners = [kind for kind in owners if kind == EXCHANGE or kind not in NEEDS or scope in NEEDS[kind]]
    return list(dict.fromkeys(owners)) or [POWDER]


def _bar_share(intervals, span, name):
    """顶栏货币在兑换与套利同一段里拆给兑换的那部分（兑换前后两次顶栏读数之差）；这一笔不经过这样的段、或两次读数缺了这一样，返回 None。"""
    shares = [interval["exchange"]["split"][name] for interval in (intervals[index] for index in span)
              if (interval.get("exchange") or {}).get("combined") and name in interval["exchange"]["split"]]
    return sum(shares) if shares else None


def _merge_books(day_intervals, kind="shop"):
    book = {"sales": {}, "replenish": {}, "cooked": {}, "unconfirmed": 0}
    stray = []
    for interval in day_intervals:
        source = interval["book"]
        if interval["kind"] != kind:
            if source["sales"] or source["replenish"] or source["cooked"]:
                stray.append(interval["id"])
            continue
        book["unconfirmed"] += source["unconfirmed"]
        for section in ("sales", "replenish", "cooked"):
            for name, row in source[section].items():
                target = book[section].setdefault(name, dict.fromkeys(row, 0))
                for key, value in row.items():
                    target[key] += value
    return book, stray


def _shop_tonic(item, book, cookbook):
    """商店的天赋神药：盘点净额 + 做菜用量（份数 × 星级瓶数）= 余额项，平时只剩砍价花掉的几瓶（不为正）。

    配方表没给瓶数（cookbook 无 tonic）或本段没有神药读数时不核，返回 None；有菜查不到瓶数时 rest 为 None、列出菜名。"""
    bottles = (cookbook or {}).get("tonic")
    net = (item or {}).get("deltas", {}).get("shop")
    if not bottles or net is None:
        return None
    missing = sorted(dish for dish in book["cooked"] if dish not in bottles)
    used = sum(bottles[dish] * row["made"] for dish, row in book["cooked"].items() if dish in bottles)
    return {"net": net, "used": used, "rest": None if missing else net + used, "missing": missing}


def _shop(items, book, cookbook):
    """商店账实核对：盘点净额 − 已记账（补买、出售）− 推算（制作）= 余额项（常规采购）。"""
    recipes = (cookbook or {}).get("recipes") or {}
    purchasable = (cookbook or {}).get("purchasable")
    by_name = {item["name"]: item for item in items}
    used, basis = {}, {}
    for dish, row in book["cooked"].items():
        for name, amount in (recipes.get(dish) or {}).items():
            used[name] = used.get(name, 0) + amount * row["made"]
            basis.setdefault(name, []).append(f"{dish} {row['made']} 份 × {amount}")
    names = set(book["sales"]) | set(book["replenish"]) | set(book["cooked"]) | set(used) | {
        item["name"] for item in items if item["group"] in VALUED and item["deltas"].get("shop")}
    rows = []
    for name in names:
        item = by_name.get(name)
        net = item["deltas"].get("shop") if item else None
        bought = book["replenish"].get(name, {}).get("quantity", 0)
        sold = book["sales"].get(name, {}).get("quantity", 0)
        made = book["cooked"].get(name, {}).get("made", 0)
        cooking = made - used.get(name, 0)
        residual = None if net is None else net - bought + sold - cooking
        notes = list(basis.get(name, ()))
        mismatch = False
        if name in book["cooked"]:
            row = book["cooked"][name]
            derived = None if net is None else net + sold
            notes.append(f"成品：记下制作 {made} 份" + ("" if derived is None else f"，两头读数加卖出推得 {derived} 份"))
            if row["inconsistent"]:
                notes.append(f"另有 {row['inconsistent']} 次制作读数对不上，未计入")
            mismatch = derived is not None and derived != made and not row["inconsistent"]
        elif purchasable is not None and name not in purchasable and residual:
            notes.append("不可购买，余额项应为 0")
            mismatch = True
        if bought:
            notes.append(f"补买 {bought}（花费 {book['replenish'][name]['spent']:,}）")
        if not (net or bought or sold or cooking or notes):
            continue   # 柜台上确认过「没有可卖的」也会留一条数量为 0 的出售记录：没有任何数可列，不占一行
        # 数量金额式（11-27 用户定）：出售、补买的金额是逐笔记下的成交金额，物品一侧，与金币行正负相反；其余按本日单价折算。
        price = (item or {}).get("price")
        sale = book["sales"].get(name) or {}
        rows.append({"name": name, "net": net, "replenish": bought or None, "sales": -sold if sold else None,
                     "cooking": cooking or None, "residual": residual, "mismatch": mismatch,
                     "dish": name in recipes or name in book["cooked"], "basis": "；".join(notes),
                     "unit": price["unit"] if price else None,
                     "sales_gold": -sale["gold"] if sold and not sale.get("unknown") else None,
                     "replenish_gold": book["replenish"][name]["spent"] if bought else None})
    rows.sort(key=lambda row: (not row["dish"], -abs(row["net"] or 0), row["name"]))
    gold = by_name.get(GOLD)
    net = gold["deltas"].get("shop") if gold else None
    sales = sum(row["gold"] for row in book["sales"].values())
    spent = sum(row["spent"] for row in book["replenish"].values())
    residual = None if net is None else net - sales + spent
    unknown = sorted(name for name, row in book["sales"].items() if row.get("unknown"))
    tonic = _shop_tonic(by_name.get(TONIC), book, cookbook)
    # 余额项只该是常规采购：它只花钱，不会为正；有出售没核到金币时，余额项里混着那几笔收入，也不能叫常规采购。
    # 天赋神药在商店里只会被做菜、砍价用掉；扣掉做菜用量还多出来，说明有别的进账（12-17：无折扣店一键购买连带买了神药），
    # 余额项里混着买它的钱，同样不能叫常规采购。
    extra = tonic is not None and tonic["rest"] is not None and tonic["rest"] > 0
    return {"gold": {"net": net, "sales": sales, "replenish": -spent, "residual": residual,
                     "unconfirmed_sales": book["unconfirmed"],
                     "carried": sum(row.get("carried", 0) for row in book["sales"].values()),
                     "unknown_sales": unknown, "tonic": tonic,
                     "regular": residual is not None and residual <= 0 and not unknown and not extra},
            "rows": rows, "cooked": [{"recipe": dish, **row} for dish, row in sorted(book["cooked"].items())],
            "mismatch": [row["name"] for row in rows if row["mismatch"]]}


def _by_card(ledger, chains, first, day_intervals, prices):
    """吸取分卡产出：各张卡带列它自己那几次进卡读到的数量，盘点与读数的差单列「卡带未知」；同一天同一张卡合成一行。

    一样东西在吸取段里的一笔变化（它物品链上的一段，可能跨几段吸取）：各卡照读到的数列，多了少了都不缩放；
    这笔减去各卡读数之和归「卡带未知」，可正可负——走路碰到的、没读到的、吸完却没记录的卡，说不清是哪张卡的就不替它分（U60）。
    盘点没给出变化的东西（不扫、没读准、跨到别的段）只有读数，单列、不估值。当天没有吸取段返回 None。
    """
    scans = ledger["scans"]
    collects = {first + offset: interval for offset, interval in enumerate(day_intervals) if interval["kind"] == "collect"}
    if not collects:
        return None
    cards, reads, full = {}, {}, {}

    def row(card):
        return cards.setdefault(card, {"card": card, "visits": 0, "complete": 0, "points": 0, "unread": 0, "stuck": 0,
                                       "finished": False, "items": {}, "worth": {}, "read_only": {}})

    for index, interval in collects.items():
        for card in interval["cards"] or ():
            row(card)["finished"] = True
        visits, named = interval.get("loot") or [], set()
        for visit in visits:
            target = row(visit["card"])
            target["visits"] += 1
            target["complete"] += visit["end"] == "complete"
            for key in ("points", "unread", "stuck"):
                target[key] += visit[key]
            named.add(visit["card"])
            for name, count in visit["items"].items():
                bucket = reads.setdefault((index, name), {})
                bucket[visit["card"]] = bucket.get(visit["card"], 0) + count
        # 这一段吸完的卡是不是都有掉落记录：只用来在页面上说明「卡带未知」里有没有整张卡的产出，不影响怎么分。
        full[index] = bool(visits) and interval["cards"] is not None and set(interval["cards"]) <= named

    def worth(name, quantity, scan):
        if prices is None:
            return None
        if name == GOLD:
            return quantity
        group = GROUP_OF.get(str((chains.get(name) or {}).get("category") or "other"), "other")
        unit = _unit(prices, scan, name) if group in VALUED else None
        return None if unit is None else quantity * unit["unit"]

    def add(target, name, quantity, value):
        target["items"][name] = target["items"].get(name, 0) + quantity
        known = target["worth"].get(name, 0)
        target["worth"][name] = None if value is None or known is None else known + value

    rest, used = {"card": None, "items": {}, "worth": {}}, set()
    for name, entry in chains.items():
        for piece in entry["pieces"]:
            span = range(piece["from"], piece["to"])
            if not all(index in collects for index in span):
                continue
            share = {}
            for index in span:
                used.add((index, name))
                for card, count in reads.get((index, name), {}).items():
                    share[card] = share.get(card, 0) + count
            closing = scans[piece["to"]]
            for card, quantity in share.items():
                if quantity:
                    add(row(card), name, quantity, worth(name, quantity, closing))
            left = piece["delta"] - sum(share.values())   # 盘点与读数的差，可正可负
            if left:
                add(rest, name, left, worth(name, left, closing))
    for (index, name), share in reads.items():
        if (index, name) not in used:
            for card, count in share.items():
                target = row(card)
                target["read_only"][name] = target["read_only"].get(name, 0) + count

    def listed(target):
        items = [{"name": name, "quantity": quantity, "value": target["worth"].get(name)}
                 for name, quantity in target["items"].items() if quantity]
        items.sort(key=lambda item: (item["name"] != GOLD, -(item["value"] or 0), -item["quantity"], item["name"]))
        values = [item["value"] for item in items]
        return items, (None if prices is None else sum(value for value in values if value is not None)), \
            sorted(item["name"] for item in items if item["value"] is None and prices is not None)

    rows = []
    for target in cards.values():
        items, value, unpriced = listed(target)
        rows.append({key: target[key] for key in ("card", "visits", "complete", "points", "unread", "stuck", "finished")}
                    | {"recorded": target["visits"] > 0, "items": items, "value": value, "unpriced": unpriced,
                       "read_only": [{"name": name, "quantity": quantity}
                                     for name, quantity in sorted(target["read_only"].items(), key=lambda pair: -pair[1])]})
    rows.sort(key=lambda row: (not row["recorded"], row["card"] is None, -(row["value"] or 0),
                               -sum(item["quantity"] for item in row["items"]), str(row["card"])))
    items, value, unpriced = listed(rest)
    return {"rows": rows, "unallocated": {"items": items, "value": value, "unpriced": unpriced},
            "runs": len(collects), "recorded": sum(bool(interval.get("loot")) for interval in collects.values()),
            "covered": sum(full.values())}


def _by_card_check(items, by_card):
    """C8：逐物品，各卡读到 + 卡带未知 = 表一的吸取列。"""
    allocated = {}
    for row in by_card["rows"] + [by_card["unallocated"]]:
        for entry in row["items"]:
            allocated[entry["name"]] = allocated.get(entry["name"], 0) + entry["quantity"]
    column = {item["name"]: item["deltas"].get("collect") or 0 for item in items}
    broken = sorted(name for name in set(allocated) | set(column) if allocated.get(name, 0) != column.get(name, 0))
    return {"name": "C8 各卡读到 + 卡带未知 = 吸取列（逐物品）", "ok": not broken,
            "detail": f"{len(by_card['rows'])} 张卡" if not broken else "不平：" + "、".join(broken[:8])}


def _exchange_section(ledger, items, day_intervals, day, tail):
    """六、商店兑换：当天去过代币商店才有——有兑换的段、读过主页面商店的代币余额、或兑换买到的还没盘掉。
    资产表、收益表只给一行合计，明细都在这一节（用户 11-25 定）。"""
    runs = [interval for interval in day_intervals if interval.get("exchange")]
    visits = []
    for visit in ledger.get("token_visits") or ():
        at = ts(visit.get("entered_at"))
        if at is not None and _game_day(at) == day:
            visits.append({key: visit[key] for key in ("shop", "entered", "entered_at", "left", "left_at", "spent")})
    pending = EXCHANGE in (tail.get("types") or ())
    if not runs and not visits and not pending:
        return None
    order = {key: position for position, (key, _) in enumerate(GROUPS)}
    got = sorted(({"name": item["name"], "group": item["group"], "quantity": item["deltas"][EXCHANGE]}
                  for item in items if item["deltas"].get(EXCHANGE)),
                 key=lambda row: (order.get(row["group"], len(order)), row["name"] != GOLD, -abs(row["quantity"]), row["name"]))
    spans = [{"name": item["name"], "delta": span["delta"], "cols": span["cols"], "from": span["from"], "to": span["to"],
              "reason": span["reason"]} for item in items for span in item["spans"] if EXCHANGE in span["cols"]]
    return {"runs": len(runs), "combined": sum(bool(interval["exchange"]["combined"]) for interval in runs),
            "flags": sorted({flag for interval in runs for flag in interval["flags"]} & {"unanchored", "unsettled", "cross_day"}),
            "items": got, "spans": spans, "visits": visits, "pending": pending,
            "unsplit": sorted({name for interval in runs if interval["exchange"]["combined"]
                               for name in interval["exchange"]["unsplit"]})}


def _number(value) -> int:
    return value if type(value) is int else 0


def _powder_booked(run) -> dict:
    """按这次执行记下的数，各样东西该变多少：强化花的金币与神药、各配方用掉的材料、买进的神药与花的金币、狩猎所得。
    没有结束那条记录的（进程中途没了）什么都算不出；狩猎到没到账不确定的，那一样不算。"""
    if run.get("outcome") is None:
        return {}
    made, bought, hunts = run.get("made") or {}, run.get("tonic_bought") or {}, run.get("hunts") or {}
    booked = {name: -_number(amount) for name, amount in (made.get("materials") or {}).items()}
    booked[POWDER_ITEM] = _number(made.get("powder"))
    booked[GOLD] = -_number(made.get("gold")) - _number(bought.get("gold"))
    booked[TONIC] = _number(bought.get("bottles")) - _number(made.get("tonic"))
    for target, name in (("gold", GOLD), ("wood", "原木")):
        hunt = hunts.get(target)
        if not isinstance(hunt, dict):
            continue
        if type(hunt.get("got")) is int:
            booked[name] = booked.get(name, 0) + hunt["got"]
        else:
            booked.pop(name, None)
    if bought.get("unsure"):        # 点了「购买」核不上的那一单：金币与神药都算不出
        booked.pop(GOLD, None)
        booked.pop(TONIC, None)
    return booked


def _powder_section(ledger, day_scans, tail):
    """七、刷粉：这一期末尾接了刷粉才有。每执行一次一块——前后两次读数与差、这次记下的做掉 / 买进 / 打到的数、
    两边对不对得上。精炼粉末按「件数 × 每级粉数」算的只作参考，对不上不报警。"""
    by_id = {scan["id"]: scan for scan in day_scans}
    runs = []
    for run in ledger.get("powder_runs") or ():
        opened = by_id.get(run.get("open"))
        if opened is None:
            continue
        closed = by_id.get(run.get("close")) if run.get("close") else None
        booked = _powder_booked(run)
        rows = []
        for name in POWDER_ROWS:
            before = opened["readings"].get(name)
            after = closed["readings"].get(name) if closed else None
            delta = None if before is None or after is None else after - before
            expect = booked.get(name)
            rows.append({"name": name, "open": before, "close": after, "delta": delta, "booked": expect,
                         "diff": None if delta is None or expect is None else delta - expect})
        runs.append({"run": run["run"], "start": run["at"], "end": run.get("ended"), "outcome": run.get("outcome"),
                     "reason": run.get("reason"), "setting": run.get("setting") or {}, "plan": run.get("plan") or {},
                     "made": run.get("made") or {}, "tonic_bought": run.get("tonic_bought") or {},
                     "hunts": run.get("hunts") or {}, "open": opened["id"], "open_at": opened["at"],
                     "close": closed["id"] if closed else None, "close_at": closed["at"] if closed else None,
                     "rows": rows, "mismatch": [row["name"] for row in rows if row["diff"] and row["name"] != POWDER_ITEM]})
    if not runs:
        return None
    return {"runs": runs, "pending": POWDER in (tail.get("types") or ())}


def _powder_parts(powder, cash):
    """收益表里刷粉一行下面的「其中」：强化支出、买神药支出、狩猎所得，都取这几次执行记下的数；对不上的差单列。
    有哪一次没有结束记录、狩猎到没到账不确定、有一批点了「强化」没等到结果框（made.unsure）、有一单买药核不上
    （tonic_bought.unsure），就不拆。账尾还有没盘掉的刷粉（pending）也不拆：那次的数已在这几次里，现金却还没算进来，
    拆了会凭空多出一行「未分清的金币」（PR #621 机审）。"""
    runs = (powder or {}).get("runs") or ()
    if not runs or cash is None or powder.get("pending") or any(
            run["outcome"] is None or run["made"].get("unsure") or run["tonic_bought"].get("unsure") for run in runs):
        return []
    hunts = [(run["hunts"].get("gold") or {}) for run in runs if run["hunts"].get("gold")]
    if any(type(hunt.get("got")) is not int for hunt in hunts):
        return []
    upgrade = -sum(_number(run["made"].get("gold")) for run in runs)
    tonic = -sum(_number(run["tonic_bought"].get("gold")) for run in runs)
    hunted = sum(hunt["got"] for hunt in hunts)
    rest = cash - upgrade - tonic - hunted
    return [(label, value, basis) for label, value, basis in (
        ("强化支出", upgrade, "booked"), ("买神药支出", tonic, "booked"), ("狩猎所得", hunted, "booked"),
        ("未分清的金币", rest, "derived")) if value]


def _valuation(items):
    result = {}
    for group in VALUED:
        rows = [item for item in items if item["group"] == group]
        priced = [item["value"] for item in rows if item["value"]]
        flows = {}
        for value in priced:
            for col, amount in value["flows"].items():
                flows[col] = flows.get(col, 0) + amount
        result[group] = {"opening": sum(value["opening"] for value in priced),
                         "closing": sum(value["closing"] for value in priced), "flows": flows,
                         "spans": sum(value["spans"] for value in priced),
                         "reval": sum(value["reval"] for value in priced),
                         "adjust": sum(value.get("adjust", 0) for value in priced),
                         "unpriced": sorted(item["name"] for item in rows if item["unpriced"])}
    return result


def _statement(items, cols, valuation, shop, powder=None):
    gold = next((item for item in items if item["name"] == GOLD), None)
    stock = None if valuation is None else {
        col["key"]: sum(valuation[group]["flows"].get(col["key"], 0) for group in VALUED) for col in cols}
    rows = []
    for col in cols:
        key = col["key"]
        # 刷粉是投资活动（U13、U86）：拿金币换装备强度，花掉的不算本日损益，单列在损益之后。
        group = "operating" if key in ("daily", "collect", "shop", EXCHANGE) else "investing" if key == POWDER else "outside"
        cash = gold["deltas"].get(key) if gold else None
        amount = None if stock is None else stock[key]
        rows.append({"group": group, "col": key, "label": {"daily": "日常任务", "collect": "地图吸取", "shop": "商店套利",
                                                            EXCHANGE: "代币商店兑换", POWDER: "刷精炼粉末",
                                                            "outside": "期间外（手动操作等）",
                                                            "mixed": "混合（未能分开）"}[key],
                     "cash": cash, "stock": amount, "basis": "counted", "part": False})
        if key == POWDER:
            for label, value, basis in _powder_parts(powder, cash):
                rows.append({"group": group, "col": key, "label": label, "cash": value, "stock": None,
                             "basis": basis, "part": True})
        if key == "shop" and shop and cash is not None:
            # 总额在前，「其中」的拆分行跟在后面（11-27 用户定，中文报表习惯）。
            money = shop["gold"]
            rest = "常规采购支出" if money.get("regular", True) else "未分清的金币（余额项）"
            for label, value, basis in (("出售收入", money["sales"], "booked"), ("补买支出", money["replenish"], "booked"),
                                        (rest, money["residual"], "derived")):
                rows.append({"group": group, "col": key, "label": label, "cash": value, "stock": None,
                             "basis": basis, "part": True})
    if valuation is not None:
        rows.append({"group": "valuation", "col": None, "label": "公允价值变动（单价调整）", "cash": 0,
                     "stock": sum(valuation[group]["reval"] for group in VALUED), "basis": "derived", "part": False})
    span_cash = sum(span["delta"] for span in gold["spans"]) if gold else 0
    span_stock = None if valuation is None else sum(valuation[group]["spans"] for group in VALUED)
    if span_cash or span_stock:
        rows.append({"group": "outside", "col": None, "label": "跨区间合并", "cash": span_cash, "stock": span_stock,
                     "basis": "counted", "part": False})
    rows.sort(key=lambda row: row["group"] == "investing")   # 投资活动排在最后（排序是稳定的，别的行次序不变）
    whole = [row for row in rows if not row["part"]]
    cash_known = [row["cash"] for row in whole if row["cash"] is not None]
    invested = [row["cash"] for row in whole if row["group"] == "investing" and row["cash"] is not None]
    totals = {"cash": sum(cash_known) if gold else None,
              "stock": None if valuation is None else sum(row["stock"] or 0 for row in whole),
              # 投资活动的现金：计入本日合计的现金列，不计入损益。没有投资活动的日子为 None。
              "investing": sum(invested) if any(row["group"] == "investing" for row in whole) else None}
    totals["profit"] = None if totals["cash"] is None else totals["cash"] - (totals["investing"] or 0) + (totals["stock"] or 0)
    stock_open = None if valuation is None else sum(valuation[group]["opening"] for group in VALUED)
    stock_close = None if valuation is None else sum(valuation[group]["closing"] for group in VALUED)

    def point(cash, amount):
        return {"cash": cash, "stock": amount, "total": None if cash is None else cash + (amount or 0)}

    others = {item["name"]: item["total"] for item in items
              if item["group"] == "money" and item["name"] != GOLD and item["total"]}
    opening = point(gold["opening"] if gold else None, stock_open)
    # 期初调整（U67-1）：上日期末 + 期初调整 = 本日期初；调整不进本日合计。
    cash_adjust = (gold["adjust"] or {}).get("delta", 0) if gold else 0
    stock_adjust = None if valuation is None else sum(valuation[group]["adjust"] for group in VALUED)
    adjustment = carried = None
    if cash_adjust or stock_adjust:
        adjustment = point(cash_adjust if gold else None, stock_adjust)
        carried = point(None if opening["cash"] is None else opening["cash"] - cash_adjust,
                        None if stock_open is None else stock_open - (stock_adjust or 0))
    return {"carried": carried, "adjustment": adjustment, "opening": opening,
            "closing": point(gold["closing"] if gold else None, stock_close),
            "rows": rows, "totals": totals, "other_currencies": others}


def _checks(items, statement, shop, day_intervals, stray, valuation):
    gold = next((item for item in items if item["name"] == GOLD), None)
    broken = [item["name"] for item in items
              if item["opening"] + sum(value for value in item["deltas"].values() if value is not None)
              + sum(span["delta"] for span in item["spans"]) != item["closing"]]
    checks = [{"name": "C1 期初 + Σ各列 + 跨区间合并 = 期末（逐物品）", "ok": not broken,
               "detail": f"{len(items)} 项" if not broken else "不平：" + "、".join(broken[:8])}]
    if gold:
        checks.append({"name": "C2 金币盘点差 = 收益表现金列合计", "ok": gold["total"] == statement["totals"]["cash"],
                       "detail": f"{gold['total']:+,} 对 {statement['totals']['cash']:+,}"})
    if shop and shop["gold"]["net"] is not None:
        money = shop["gold"]
        problems = []
        if money["unknown_sales"]:
            problems.append(f"{'、'.join(money['unknown_sales'])} 的出售没核到金币")
        if money["residual"] > 0:
            problems.append(f"余额项 {money['residual']:+,} 为正，不是常规采购")
        tonic = money.get("tonic") or {}
        if (tonic.get("rest") or 0) > 0:
            problems.append(f"天赋神药扣掉做菜用量还多了 {tonic['rest']:,} 瓶（做菜、砍价只会让它减少），"
                            "余额项里混着买它或别的进出")
        checks.append({"name": "C3 商店余额项只能是常规采购（不为正、出售都核到了金币、天赋神药没多出来）", "ok": not problems,
                       "detail": "；".join(problems) if problems else f"余额项 {money['residual']:+,}，即常规采购（推算）"})
    chained = all(left["to"] == right["from"] for left, right in zip(day_intervals, day_intervals[1:]))
    checks.append({"name": "C4 区间首尾相接", "ok": chained, "detail": f"{len(day_intervals)} 段"})
    checks.append({"name": "C5 出售、补买、制作的逐笔记录都落在商店区间里", "ok": not stray,
                   "detail": "是" if not stray else "落在别的区间：" + "、".join(stray)})
    if valuation is not None:
        change = sum(valuation[group]["closing"] - valuation[group]["opening"] for group in VALUED)
        parts = sum(sum(valuation[group]["flows"].values()) + valuation[group]["spans"] + valuation[group]["reval"]
                    for group in VALUED)
        checks.append({"name": "C6 存货估值变动 = Σ 数量变动 × 新单价 + Σ 原有数量 × 单价变动", "ok": change == parts,
                       "detail": f"{change:+,}"})
        closing, opening, profit = statement["closing"]["total"], statement["opening"]["total"], statement["totals"]["profit"]
        invested = statement["totals"].get("investing")
        if None not in (closing, opening, profit):
            checks.append({"name": "C7 期末合计 = 期初合计 + 损益" + ("" if invested is None else " + 投资活动"),
                           "ok": closing == opening + profit + (invested or 0),
                           "detail": f"{profit:+,}" + ("" if invested is None else f"，投资活动 {invested:+,}")})
    return checks


def _notices(status, first_ever, day_intervals, day_scans, tail, checks, shop, valuation, kst, items=()):
    notices = []
    for check in checks:
        if not check["ok"]:
            notices.append({"level": "error", "text": f"自检失败：{check['name']}（{check['detail']}）"})
    for interval in day_intervals:
        span = f"{kst(interval['start'])}–{kst(interval['end'])}"
        label = KIND_LABEL[interval["kind"]]
        if interval["kind"] == "mixed":
            what = "、".join(interval["strangers"]) or "、".join(KIND_LABEL[kind] for kind in interval["types"])
            notices.append({"level": "warn", "text": f"{span} 这一段没能分开（{what}），整段单列「混合」。"
                                                     "通常是中间有一次盘点没执行。"})
        if "abnormal_end" in interval["flags"]:
            notices.append({"level": "warn", "text": f"{span} 的{label}没走到正常结束点，变化仍记在{label}列。"})
        if "unsettled" in interval["flags"]:
            notices.append({"level": "warn", "text": f"{span} 的{label}没有当场结清：收尾的盘点隔了一段才来，"
                                                     "其间的手动操作与它分不开。"})
        if "partial_scan" in interval["flags"]:
            notices.append({"level": "warn", "text": f"{span} 之间有一次盘点盘到一半就断了，没有当作边界。"})
        if "unanchored" in interval["flags"]:
            notices.append({"level": "warn", "text": f"{span} 的商店兑换之前没有紧挨着的盘点：兑换买到的与之前的手动操作分不开，"
                                                     "「商店兑换」一列里可能混着它们。"})
        exchange = interval.get("exchange") or {}
        if exchange.get("combined") and exchange["unsplit"]:
            notices.append({"level": "warn", "text": f"{span} 代币商店前后的顶栏没读全（{'、'.join(exchange['unsplit'])}）："
                                                     "这几样没能拆给商店兑换，与商店套利动的合在一起记。"})
    for position, scan in enumerate(day_scans):
        if scan["unknown"]:
            if position == 0 and not first_ever:
                how = "它们本日的期初取当天第一次读到的数，之前的变化并进期初调整。"
            elif position == len(day_scans) - 1:
                how = ("这是当天最后一盘：它们本日的期末取更早的读数，之后的变化记在下一日的期初调整。" if status == "final"
                       else "这是到目前为止最后一盘：它们的期末先取更早的读数，今天再盘到会补上。")
            else:
                how = "它们前后两段合并显示。"
            # 名单整份交给网页排（names）：以前只在句子里截前 6 个，46 项也只露 6 个名字（用户 12-13）。
            notices.append({"level": "warn", "text": f"{kst(scan['at'])} 的盘点有 {len(scan['unknown'])} 项没读准。{how}",
                            "names": list(scan["unknown"])})
        elif not scan["complete"]:
            notices.append({"level": "warn", "text": f"{kst(scan['at'])} 的盘点没盘完（{scan['termination']}）。"})
    for item in items:
        for miss in item["suspect"]:
            notices.append({"level": "warn", "text": f"{miss['scan']} 那次盘点把「{item['name']}」判成了 0，但前后两次都是 "
                                                     f"{miss['value']:,}：按漏读处理，没有计入变动。"})
        if item["emptied"]:
            notices.append({"level": "warn", "text": f"「{item['name']}」从 {item['emptied']:,} 变成了 0，这一段没有它的出售或制作记录，"
                                                     "可能是盘点漏读；当天再读到它会自动更正，隔天才读回来的记成那天的期初调整。"})
    adjusted = [item for item in items if item["adjust"]]
    if adjusted:
        # 隔夜那一段的变化是平常事；本日第一盘没读到、或上一张表上是漏读的 0，才值得提醒。
        late = [item["name"] for item in adjusted if item["adjust"]["reason"] != "overnight"]
        names = [item["name"] for item in adjusted]
        notices.append({"level": "warn" if late else "info",
                        "text": f"{len(names)} 项的本日期初与上日期末不同（{'、'.join(names[:6])}" + ("等" if len(names) > 6 else "")
                                + "）：上日最后一次读到它们之后、本日第一次读到之前的变化，差额见「期初调整」表，不计入本日各列与损益。"
                                + (f"其中 {len(late)} 项本日第一盘没读到或是漏读更正（{'、'.join(late[:6])}"
                                   + ("等" if len(late) > 6 else "") + "）。" if late else "")})
    if shop and shop["mismatch"]:
        notices.append({"level": "warn", "text": "商店推算失配：" + "、".join(shop["mismatch"][:8]) + "（见表二）。"})
    if valuation is not None:
        missing = [name for group in VALUED for name in valuation[group]["unpriced"]]
        if missing:
            notices.append({"level": "warn", "text": f"{len(missing)} 项存货没有单价，未计入估值：{'、'.join(missing[:6])}。"})
    pending = "、".join(dict.fromkeys(KIND_LABEL.get(kind, kind) for kind in tail["types"]))
    if status == "interim":
        notices.append({"level": "info", "text": "本日尚未结账：下一个游戏日的第一次盘点到来时结账，结账用的就是到那时为止最后一次记账的数。"
                        + (f"最后一次盘点之后还有没盘掉的活动（{pending}）：今天再盘到才进本日的表，否则记在下一日的期初调整。"
                           if pending else "")})
    elif pending:
        notices.append({"level": "warn", "text": f"当天最后一次盘点之后还跑过{pending}，没有再盘：这部分变化不在本日的表里，"
                                                 "记在下一日的期初调整。"})
    if first_ever:
        notices.append({"level": "info", "text": "这是有记账盘点的第一天：期初就是当天第一次盘点，此前的变化无从算起。"})
    return notices


def _quiet(chains, index) -> bool:
    """以第 index 次盘点开头的那一段里有没有东西变过：读数链上覆盖这一段的变化都是 0 才算没变；
    跨几段合起来的一笔（中间有盘点没读到它）算变过。"""
    return not any(piece["delta"] and piece["from"] <= index < piece["to"]
                   for entry in chains.values() for piece in entry["pieces"])


def _late_spend(interval) -> dict:
    """连续跨日段里换日之后的补买花费 {物品: 金币}。换日切点没拦住才会有（U82-3）：这笔花费移到次日。"""
    attach = (interval or {}).get("attach") or {}
    rows = (attach.get("book") or {}).get("replenish") or {}
    return {name: row["spent"] for name, row in rows.items() if row.get("spent")}


def _carry_of(moved) -> dict:
    return {"col": "shop", "delta": -sum(moved.values()), "items": {name: -spent for name, spent in moved.items()}}


def _with_carry(rows, moved) -> dict:
    """从账里推上日期末时，照上一张表定稿时那样带上换日后补买的花费（期末金币加回这笔，见 build_report 的 balance）。"""
    if not moved or GOLD not in rows:
        return rows
    gold = rows[GOLD]
    return {**rows, GOLD: {**gold, "quantity": gold["quantity"] + sum(moved.values()), "carry": _carry_of(moved)}}


def _move_late_spend(items, moved, col) -> None:
    """本日这边（U82-3）：换日后补买的花费不算本日的，商店一列加回这笔；期末金币因此是读数加回花费的推算数。
    买到的东西照读数留在本日。"""
    gold = next((item for item in items if item["name"] == GOLD), None)
    if not moved or gold is None:
        return
    spend = sum(moved.values())
    gold["closing"] += spend
    gold["total"] += spend
    gold["deltas"][col] = gold["deltas"].get(col, 0) + spend
    gold["moved"] = spend


def _take_carry(items, cols, carry) -> None:
    """次日这边（U82-3）：上一日换日后补买的花费记在本日商店一列的开头，期初金币取上一日期末（读数加回花费）。
    本日没跑商店也开出这一列，只装这一笔。"""
    gold = next((item for item in items if item["name"] == GOLD), None)
    if not carry or gold is None:
        return
    col, delta = carry["col"], carry["delta"]
    gold["deltas"][col] = gold["deltas"].get(col, 0) + delta
    gold["opening"] -= delta
    gold["total"] = gold["closing"] - gold["opening"]
    if gold["adjust"] is not None:   # 期初调整只剩带入之外对不上的那部分
        gold["adjust"]["delta"] -= delta
        if not gold["adjust"]["delta"]:
            gold["adjust"] = None
    gold["carry_in"] = -delta
    column = next((entry for entry in cols if entry["key"] == col), None)
    if column is None:
        column = {"key": col, "label": KIND_LABEL[col], "runs": 0, "minutes": 0, "flags": [], "scopes": list(ALL_SCOPES),
                  "intervals": []}
        cols.append(column)
    column["flags"] = sorted(set(column["flags"]) | {"carry_in"})


def _subsequent(interval, moved, labels) -> dict:
    """期后事项（U82）：并入本日的跨日段里，09:00 KST 之后到期末那一盘之间做了什么。"""
    attach = interval["attach"]
    book = attach["book"]
    return {"boundary": attach["boundary"], "closing": attach["closing"], "kind": interval["kind"],
            "tasks": [(labels or {}).get(task["entry"], task["entry"]) for task in attach["tasks"]],
            "sales": [{"name": name, "quantity": row["quantity"], "gold": row["gold"], "unknown": row["unknown"]}
                      for name, row in sorted(book["sales"].items()) if row["quantity"]],
            "cooked": [{"recipe": recipe, "made": row["made"]} for recipe, row in sorted(book["cooked"].items()) if row["made"]],
            "replenish": [{"name": name, "quantity": row["quantity"], "spent": row["spent"]}
                          for name, row in sorted(book["replenish"].items())],
            "moved": sum(moved.values()), "purchases": list(attach["purchases"]),
            "cards": sorted({visit["card"] for visit in attach["loot"] if visit.get("card")})}


def _cross_day_notices(subsequent, overnight, kst) -> list:
    """跨日并入的两头各一句：本日期末取的是换日后那一盘、换日后做了什么；次日期初与上日期末是同一盘。"""
    notices = []
    if subsequent:
        done = []
        if subsequent["sales"]:
            count = sum(row["quantity"] for row in subsequent["sales"])
            gold = sum(row["gold"] for row in subsequent["sales"])
            done.append(f"出售 {len(subsequent['sales'])} 样共 {count:,} 个（金币 {gold:+,}）")
        if subsequent["cooked"]:
            done.append(f"做菜 {len(subsequent['cooked'])} 道")
        if subsequent["replenish"]:
            done.append(f"补买 {len(subsequent['replenish'])} 样")
        if subsequent["cards"]:
            done.append(f"吸取 {len(subsequent['cards'])} 张卡")
        running = "、".join(subsequent["tasks"])
        notices.append({"level": "info", "text": f"本日期末是换日后 {kst(subsequent['closing'])} 那一盘：09:00 之后到这一盘之间"
                        + (f"还在跑{running}" if running else "还有活动") + ("，" + "、".join(done) if done else "")
                        + "，一并记在本日（见「期后事项」）。"})
        if subsequent["moved"]:
            notices.append({"level": "info", "text": f"换日后补买花了 {subsequent['moved']:,} 金币，用的是次日的限购："
                                                     "花费移到次日的表，买到的东西留在本日；本日期末金币是读数加回这笔（推算）。"})
        if subsequent["purchases"]:
            notices.append({"level": "warn", "text": f"换日后执行过 ② 一键购买（{kst(subsequent['purchases'][0])}），用的是次日的限购；"
                                                     "金额没有逐笔记录，只能记在本日。"})
    if overnight and overnight["shared"]:
        text = f"本日期初与上日期末是同一盘（{kst(overnight['to'])}）：上日换日之后那一截记在上日的表里（期后事项）。"
        if overnight["carry"]:
            text += f"上日换日后补买的花费 {overnight['carry']:,} 金币记在本日商店一列的开头（东西在上日的表里）。"
        if overnight["purchases"]:
            text += "本日 ② 的限购有一部分在上日表里用掉了（换日后执行过一键购买）。"
        notices.append({"level": "info", "text": text})
    return notices


def build_report(ledger, *, game_day: str, as_of: str, prices=None, cookbook=None, account=None, labels=None,
                 kst=None, history_before=False, prior=None, prior_legacy=False) -> dict | None:
    """账 → 某一个游戏日的报表模型；当天没有任何记账盘点返回 None。

    prior：上一张定稿表的期末余额（它的 balance["items"]）。本日期初与它对不上的差额记成期初调整；
    不给就从账里更早的读数推（没有定稿的表可用时：头一天、离线拿整本账单算某一天）。
    结账定稿的表自己也带 balance，供下一日结转。
    prior_legacy：上一张定稿表在，但是没有余额块的旧表（11-18 之前出的），prior 因此是 None、同样从账里推。
    它定稿时还没有跨日并入（U82），期末不会是本日第一盘，本日照隔夜处理。

    prices：{盘点编号: {物品名: {"unit", "basis", "price_day"}}}，不给就只出数量。
    cookbook：{"recipes": {料理: {材料: 用量}}, "purchasable": 可在商店买到的材料}，用于商店账实核对的推算。
    labels：任务入口 → 界面上的显示名。kst：把 ISO 时刻写成页面上的时刻的函数。
    history_before：账里看不到、但更早的日子其实出过报表（只装载了近期凭证时），用来判断这是不是有盘点的第一天。
    """
    scans, intervals = ledger["scans"], ledger["intervals"]
    kst = kst or (lambda text: str(text)[11:16])
    indexes = [index for index, scan in enumerate(scans) if scan["day"] == game_day]
    if not indexes:
        return None
    first, last = indexes[0], indexes[-1]
    # 之后有更晚游戏日的盘点＝已结账。结账用的就是当天最后一盘为止的数，不拿那一盘来改它（U76）：
    # 那一盘是次日自己的期初，它与本日期末的差额记在次日的期初调整。
    final = last + 1 < len(scans)
    # 连续的跨日段（U82）：当天最后一盘到次日第一盘那一段整段归本日，次日第一盘一盘两用——既是本日期末、也是次日期初。
    attached = last < len(intervals) and intervals[last].get("attach") is not None
    end = last + 1 if attached else last   # 本日的账算到哪一盘
    # 反过来：本日第一盘是上一日的期末。上一张表若是改规则前定稿的（期末不是这一盘，或是连余额块都没有的旧表），
    # 照旧按隔夜处理。没有上一张定稿表时，上一日与本日同在这一回从账里算，并入照新规则。
    inherited = first > 0 and intervals[first - 1].get("attach") is not None and (
        not prior_legacy if prior is None else any(row.get("at") == scans[first]["at"] for row in prior.values()))
    day_scans = scans[first:end + 1]
    day_intervals = [dict(interval) for interval in intervals[first:end]]
    for interval in day_intervals:
        interval["tasks"] = [{**task, "label": (labels or {}).get(task["entry"], task["entry"])} for task in interval["tasks"]]
    scans_by_id = {scan["id"]: scan for scan in scans}
    cols = _columns(day_intervals, scans_by_id)
    carried_in = _ledger_prior(ledger, first + 1 if inherited else first, prices) if prior is None else prior
    if prior is None and inherited:
        carried_in = _with_carry(carried_in, _late_spend(intervals[first - 1]))
    chains = items_until(ledger, end)   # 只看到当天最后一盘为止
    items, unread = _items(ledger, chains, first, prices, carried_in)
    moved = _late_spend(day_intervals[-1]) if attached else {}
    _move_late_spend(items, moved, day_intervals[-1]["kind"] if attached else None)
    carry = (carried_in.get(GOLD) or {}).get("carry") if inherited else None
    _take_carry(items, cols, carry)
    # 期间外（11-27 用户定）：这一段里什么也没变就不列示——时间轴上头尾的不画（inventory_report_render._timeline），
    # 各段都没变时表里这一列也不出。有变化的照列，时间轴上画成固定宽度：灰条长短说明不了变化落在哪里。
    for position, interval in enumerate(day_intervals):
        interval["quiet"] = _quiet(chains, first + position)
    if all(interval["quiet"] for interval in day_intervals if interval["kind"] == "outside"):
        cols = [col for col in cols if col["key"] != "outside"]
    for item in items:   # 该列的区间两头都不扫它的科目 → 「不扫」；兑换那一列只收 B 类、刷粉那一列只收它读的几样，别的空着不算不扫
        item["gaps"] = [col["key"] for col in cols if col["key"] not in (EXCHANGE, POWDER) and item["deltas"].get(col["key"]) is None
                        and item["scope"] not in (None, "$") and item["scope"] not in col["scopes"]]
    changed = [item for item in items if item["total"] or item["spans"]
               or any(value for value in item["deltas"].values())]
    # 期初调整表：只列期初与上日期末对不上的；货币在前，其余按科目、调整量大小。
    order = {key: position for position, (key, _) in enumerate(GROUPS)}
    adjustments = [{"name": item["name"], "group": item["group"], "kind": item.get("kind"), "before": item["adjust"]["before"],
                    "before_at": item["adjust"]["before_at"], "before_time": item["adjust"]["before_time"],
                    "price_before": item["adjust"]["price_before"], "delta": item["adjust"]["delta"],
                    "reason": item["adjust"]["reason"], "value": item["adjust"]["value"], "opening": item["opening"],
                    "opening_at": item["opening_at"], "opening_time": scans_by_id[item["opening_at"]]["at"],
                    "price": item["price_open"]}
                   for item in sorted((item for item in items if item["adjust"]),
                                      key=lambda item: (order.get(item["group"], len(order)), item["name"] != GOLD,
                                                        -abs(item["adjust"]["delta"]), item["name"]))]
    names = {item["name"] for item in changed}
    unchanged = [item for item in items if item["name"] not in names]
    valuation = None if prices is None else _valuation(items)
    book, stray = _merge_books(day_intervals)
    # 换日后的补买（U82-3）：本日分项账留下买到的数量、扣掉花费；次日只带入花费、数量记 0——两边的金币与物品都对得上。
    for name, spent in moved.items():
        if name in book["replenish"]:
            book["replenish"][name]["spent"] -= spent
    for name, spent in ((carry or {}).get("items") or {}).items():
        row = book["replenish"].setdefault(name, {"quantity": 0, "spent": 0})
        row["spent"] -= spent   # carry 里记的是负数（次日的支出）
    has_shop = any(col["key"] == "shop" for col in cols)
    shop = _shop(items, book, cookbook) if has_shop else None
    for row in (shop or {}).get("rows", ()):
        if row["name"] in moved:   # 表二照实显示这笔补买的成交额，注明花费记在次日（U82-3）
            row["replenish_gold"] = (row["replenish_gold"] or 0) + moved[row["name"]]
            row["basis"] = "；".join(part for part in (row["basis"], "换日后补买，花费记在次日") if part)
    # 当天最后一盘之后：期中是账尾（还没盘掉的活动）；已结账的是它到次日第一盘之间那一段，不在本日的表里。
    # 并入了跨日段的，期末那一盘之后是次日自己的事，不算本日没盘掉的。
    after = intervals[last] if final and not attached else None
    tail = {"types": []} if attached else \
        {"types": list(after["types"]) + (["mixed"] if after["strangers"] else [])} if after else ledger["tail"]
    powder = _powder_section(ledger, day_scans, tail)
    statement = _statement(items, cols, valuation, shop, powder)
    checks = _checks(items, statement, shop, day_intervals, stray, valuation)
    by_card = _by_card(ledger, chains, first, day_intervals, prices)
    if by_card and by_card["recorded"]:
        checks.append(_by_card_check(items, by_card))
    status = "final" if final else "interim"
    first_ever = first == 0 and not history_before
    notices = _notices(status, first_ever, day_intervals, day_scans, tail, checks, shop, valuation, kst, items)
    for run in (powder or {}).get("runs", ()):
        if run["mismatch"]:
            notices.append({"level": "warn", "text": f"{kst(run['start'])} 那次刷粉前后的读数与它记下的操作对不上"
                                                     f"（{'、'.join(run['mismatch'])}），见「七、刷粉」。"})
    exchange = _exchange_section(ledger, items, day_intervals, game_day, tail)
    # 上日最后一盘到本日第一盘之间那一段（期初调整吞掉的主要就是它）：跑过什么，给期初调整表做说明。
    # 那一段并进了上一日的（U82），本日第一盘就是上日期末：shared 为真，期初调整里不再有它。
    before = intervals[first - 1] if first > 0 else None
    overnight = None if before is None else {
        "from": scans[first - 1]["at"], "to": scans[first]["at"], "minutes": before["minutes"], "kind": before["kind"],
        "tasks": [(labels or {}).get(task["entry"], task["entry"]) for task in before["tasks"]], "shared": inherited,
        "carry": -carry["delta"] if carry else 0,
        "purchases": list((before.get("attach") or {}).get("purchases") or ()) if inherited else []}
    subsequent = _subsequent(day_intervals[-1], moved, labels) if attached else None
    notices.extend(_cross_day_notices(subsequent, overnight, kst))
    gold = next((item for item in items if item["name"] == GOLD), None)
    collected = [item for item in items if item["group"] in VALUED and (item["deltas"].get("collect") or 0) > 0]
    kpis = {"gold_delta": gold["total"] if gold else None,
            "shop_cash": gold["deltas"].get("shop") if gold else None,
            "exchange_cash": gold["deltas"].get(EXCHANGE) if gold else None,
            "powder_cash": gold["deltas"].get(POWDER) if gold else None,
            "outside_cash": gold["deltas"].get("outside") if gold else None,
            "profit": statement["totals"]["profit"] if valuation is not None else None,
            "stock_delta": statement["totals"]["stock"],
            "collect_items": len(collected),
            "collect_top": [[item["name"], item["deltas"]["collect"]]
                            for item in sorted(collected, key=lambda item: -item["deltas"]["collect"])[:3]],
            "collect_value": None if valuation is None else sum(
                valuation[group]["flows"].get("collect", 0) for group in VALUED),
            "scans": len(day_scans), "scan_seconds": sum(scan["seconds"] for scan in day_scans),
            "warnings": sum(notice["level"] != "info" for notice in notices),
            "adjusted": sum(bool(item["adjust"]) for item in items)}
    money = sorted((item for item in items if item["group"] == "money"),
                   key=lambda item: (item["category"] != "currency", item["name"] != GOLD, item["name"]))
    assets = {"currency": [{"name": item["name"], "opening": item["opening"], "closing": item["closing"],
                            "opening_at": item["opening_at"], "closing_at": item["closing_at"]}
                           for item in money   # 货币都列；票券只列手里有的
                           if item["category"] == "currency" or item["opening"] or item["closing"]],
              "groups": [{"group": key, "label": label, "read": sum(item["group"] == key for item in items),
                          "value": None if valuation is None or key not in VALUED else {
                              "opening": valuation[key]["opening"], "closing": valuation[key]["closing"]}}
                         for key, label in GROUPS if key != "money" and any(item["group"] == key for item in items)],
              "total": {"opening": statement["opening"]["total"], "closing": statement["closing"]["total"],
                        "valued": valuation is not None}}
    # 期末余额（结转）：定稿才有。当天读到过的取它的期末；当天没读到的沿用上一张表的那一行（时刻不变，看得出是沿用）。
    balance = None
    if final:
        rows = {item["name"]: _balance_row(item["closing"], scans_by_id[item["closing_at"]]["at"], item["price"])
                for item in items}
        for name, row in carried_in.items():
            rows.setdefault(name, {key: value for key, value in row.items() if key != "carry"})   # 带入只用一次
        if moved and GOLD in rows:
            # 换日后补买的花费移到次日（U82-3）：期末金币是读数加回花费（推算），次日拿 carry 记成它商店一列的支出。
            rows[GOLD]["carry"] = _carry_of(moved)
        balance = {"as_of": scans[end]["at"], "items": dict(sorted(rows.items()))}
    cards = [card for interval in day_intervals for card in interval["cards"] or ()]
    collects = [interval for interval in day_intervals if interval["kind"] == "collect"]
    model = {
        "schema": SCHEMA, "rule_version": ledger["rule_version"], "account": account or {"hash": None, "alias": None},
        "game_day": game_day, "as_of": as_of, "status": status, "first_scan": first_ever,
        "scans": [{key: scan[key] for key in ("id", "scan_id", "seq", "at", "label", "scope", "seconds", "pages", "read",
                                              "absent", "unknown", "complete", "termination")}
                  | {"retried": scan.get("retried", 0), "powder": bool(scan.get("powder"))}
                  | {"gold": scan["readings"].get(GOLD)} for scan in day_scans],
        "segments": day_intervals, "cols": cols, "items": changed, "adjustments": adjustments,
        "unchanged": [{"name": item["name"], "group": item["group"], "quantity": item["closing"],
                       "value": item["value"]["closing"] if item["value"] else None} for item in unchanged],
        "unread": unread, "shop": shop, "valuation": valuation, "assets": assets, "statement": statement,
        "balance": balance, "overnight": overnight, "subsequent": subsequent, "exchange": exchange, "powder": powder,
        "collect": {"runs": len(collects), "cards": cards if any(interval["cards"] is not None for interval in collects)
                    else None, "abnormal": sum("abnormal_end" in interval["flags"] for interval in collects),
                    "by_card": by_card},
        "checks": checks, "notices": notices, "kpis": kpis}
    model["summary"] = summarize(model)
    return model


def _signed(value) -> str:
    if value is None:
        return "?"
    return f"({abs(value):,})" if value < 0 else f"+{value:,}"


def summarize(model) -> str:
    """一行摘要：进日志，也写在页脚。"""
    kpis = model["kpis"]
    parts = [("⚠ 自检失败 · " if any(not check["ok"] for check in model["checks"]) else "") + model["game_day"][5:]
             + ("（未结账）" if model["status"] == "interim" else "")]
    if not model["segments"]:
        return " · ".join(parts + ["只有一次盘点，还没有可比较的变动"])
    if kpis["gold_delta"] is not None:
        inner = [f"{label} {_signed(kpis.get(key))}" for label, key in
                 (("商店", "shop_cash"), ("兑换", "exchange_cash"), ("刷粉", "powder_cash"), ("期间外", "outside_cash"))
                 if kpis.get(key)]
        parts.append(f"金币 {_signed(kpis['gold_delta'])}" + (f"（{'，'.join(inner)}）" if inner else ""))
    if kpis["profit"] is not None:
        parts.append(f"损益 {_signed(kpis['profit'])}")
    if kpis["collect_items"]:
        top = "，".join(f"{name} +{amount:,}" for name, amount in kpis["collect_top"][:1])
        parts.append(f"吸取 {kpis['collect_items']} 项" + (f"，{top}" if top else ""))
    parts.append(f"盘点 {kpis['scans']} 次 {kpis['scan_seconds'] // 60} 分")
    if kpis.get("adjusted"):
        parts.append(f"期初调整 {kpis['adjusted']} 项")
    if kpis["warnings"]:
        parts.append(f"{kpis['warnings']} 条提醒")
    return " · ".join(parts)
