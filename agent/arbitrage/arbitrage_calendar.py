"""内置日期表：几月几号、什么东西、去哪张卡带能卖到全月最高价。

收购倍率只由日期、商品、卡带决定，和账号无关，所以能提前算好放在 agent/data/arbitrage_calendar.json。
单价舍去小数，底价低的东西（小麦、米、豆子、香草）平日 117%、118% 就等于 120% 的单价，这些日子也收在表里。
表按韩国时间的日期查（收购价 0 点换日），没有年份。表不准也不会卖错价：到柜台仍按这里给的倍率核对，对不上就不卖。
"""

from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
from pathlib import Path

from .arbitrage_catalog import card_keys, card_title


_KST = timezone(timedelta(hours=9))


def market_day(at: str | None = None) -> str:
    """价目表日：收购价 00:00 KST 换日（游戏日是 09:00 KST，即 UTC 日期）；交易仍须子页核价。

    给 at（ISO 时刻）时取该时刻所在的价目表日，供扫描按开始读价的时刻归日。
    """
    moment = datetime.fromisoformat(at) if at else datetime.now(timezone.utc)
    return moment.astimezone(_KST).date().isoformat()


DATA_FILE = Path(__file__).resolve().parents[1] / "data" / "arbitrage_calendar.json"
PEAK_PERCENT = 120          # 全月最高价日的倍率，119 样都一样


@lru_cache(maxsize=1)
def load() -> dict:
    with DATA_FILE.open(encoding="utf-8") as stream:
        data = json.load(stream)
    if data.get("schema_version") != 1 or len(data["days"]) != 366 or not data["base_prices"]:
        raise ValueError("内置日期表版本或内容不对")
    return data


def peak_price(name: str) -> int:
    """全月最高单价。"""
    return load()["base_prices"][name] * PEAK_PERCENT // 100


def peaks(day: str) -> dict:
    """某一天（YYYY-MM-DD）能卖到最高价的：{商品: [(卡带标题, 倍率), …]}，同一样可能有几张卡带可去。"""
    titles = {key.partition(":")[0]: card_title(key) for key in card_keys()}
    return {name: [(titles[short], rate) for short, rate in counters.items()]
            for name, counters in load()["days"][day[5:]].items()}


def market(day: str) -> dict:
    """和实扫存档同样形状的当日行情，出售、补买照用。能卖的带 counters（全部可去的卡带），其余只有最高单价。"""
    today = peaks(day)
    items = []
    for name in load()["base_prices"]:
        item = {"name": name, "peak_price": peak_price(name), "is_max_price": name in today}
        if name in today:
            title, rate = today[name][0]
            item.update(counters=today[name], target_cartridge=title, current_rate=rate)
        items.append(item)
    return {"day": day, "complete": True, "source": "calendar", "items": items}
