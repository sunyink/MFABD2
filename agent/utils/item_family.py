"""周年族：物品表里名字只差周年数的一组目录物品（1、1.5、2、3 周年服装选择券是一族，3 周年 5★服装抽抽乐券自成一族）。

游戏每逢周年出一批新券，名字就是旧券换个周年数（12-11 起见到的「3.5周年5★服装抽抽乐券」），物品表跟不上。
读到的名字把周年数当通配、其余部分对上某一族，就按那一族的成员认：规范名是兄弟的简体名换上读到的数，
科目、种类、扫描类型都跟兄弟走（用户 12-13：「改成通配让它纳入进来」）。

- 简繁各对各的：繁体读到的按繁体那一族去对，规范名一律取兄弟的简体名，不做字形转换。
- 容一个字：繁体客户端的 OCR 会把个别字读成简体（裝→装），同长、只差一个字、又只像一族的照认；周年数那一位不算。
- 只从目录物品（profile 不是 other）里归族：投票券、兑换所硬币这类目录外的周年物品不收（背包仓检设计 §11 第 11 条）。
  名单里还没有、又不成族的周年物品，周年数不是物品表里已有的，按目录外认（stranger）；周年数是已有的（多半是目录物品
  读错了两个字以上），不认目录外，交给相近名去挡——已有的周年数从物品表现算，物品表更新后不用手改。

背包仓检读名（agent/action/bag_scan.py）与报表定科目（inventory_report_output.load_catalog）共用这一份；不 import maa。
"""

import re

from .ocr_item_name import clean

# 周年数：前面不能紧挨着数字或小数点（「23年8月」「2025年」不是周年），后面紧跟「周年 / 週年」。
NUMBER = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)(?=[周週]年)")
SLOT = "\0"     # 族名里周年数的占位


def _family(value):
    """名字里恰好有一个周年数时，换成占位后的族名；否则 None。"""
    return NUMBER.sub(SLOT, value) if len(NUMBER.findall(value)) == 1 else None


def build(items) -> dict:
    """{族名: 兄弟}：每个带周年数的目录物品，简体名、繁体名各出一个族名（clean 后），指向它自己。"""
    table = {}
    for item in items:
        if item.get("profile") == "other":
            continue
        for key in ("cn", "tw"):
            family = _family(clean(item.get(key) or ""))
            if family is not None:
                table.setdefault(family, item)
    return table


def member(text, table) -> dict | None:
    """读到的名字是不是某一族的成员：{"name": 规范名（简体）, "item": 兄弟}；不是返回 None。"""
    value = clean(text)
    family = _family(value)
    if family is None or not table:
        return None
    sibling = table.get(family)
    if sibling is None:
        # 容一个字：同长、只差一个字、差的不是周年数那一位；对上的几个键得是同一族（简体名模板相同）
        slot = family.index(SLOT)
        close = {}
        for key, item in table.items():
            if len(key) != len(family) or key.find(SLOT) != slot:
                continue
            if sum(a != b for a, b in zip(key, family)) == 1:
                close[NUMBER.sub(SLOT, item["cn"])] = item
        if len(close) != 1:
            return None
        sibling = next(iter(close.values()))
    number = NUMBER.search(value).group(1)
    return {"name": NUMBER.sub(number, sibling["cn"], count=1), "item": sibling}


def numbers(items) -> frozenset:
    """物品表里目录物品已有的周年数（"1"、"1.5"……）。"""
    return frozenset(match for item in items if item.get("profile") != "other"
                     for key in ("cn", "tw") for match in NUMBER.findall(clean(item.get(key) or "")))


def stranger(text, table, known) -> bool:
    """名单外的周年物品：名字里恰好一个周年数、不是物品表已有的（known = numbers(...)），也不是哪一族的成员。"""
    value = clean(text)
    found = NUMBER.findall(value)
    return len(found) == 1 and found[0] not in known and member(value, table) is None


__all__ = ["NUMBER", "build", "member", "numbers", "stranger"]
