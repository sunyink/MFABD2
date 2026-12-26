"""买卖共用的白字整行报价解析；不拼接 OCR 块或推算划线原价。数量与金额的写法统一用 ocr_read.GROUPED。"""

import re

from .ocr_read import GROUPED, clean, grouped_int


def parse_money(texts, cost=False):
    values = set()
    for raw in texts:
        text = clean(raw)
        if cost:
            text = re.sub(r"^(?:" + GROUPED + r")?[个個]", "", text)
        if re.fullmatch(GROUPED, text):
            values.add(grouped_int(text))
    if len(values) != 1:
        raise ValueError(f"金额没有唯一完整读数: {texts!r}")
    return values.pop()


def parse_quote(items):
    texts = [item if isinstance(item, str) else item.get("text", "")
             if isinstance(item, dict) else getattr(item, "text", "") for item in items]
    if len(texts) != 1:
        raise ValueError(f"报价应为单条整行识别结果: {texts!r}")
    match = re.fullmatch(r"(" + GROUPED + r")[个個](" + GROUPED + r")\+?", clean(texts[0]))
    if match is None:
        raise ValueError(f"报价整行格式不符（数量+个+金额）: {texts!r}")
    quantity = grouped_int(match[1])
    if quantity < 1:
        raise ValueError("选量必须大于0")
    return quantity, parse_money([match[2]])
