"""今天的行情从哪来：默认查内置日期表；打开「实扫价目表」时用当天扫出来的存档。出售、补买都从这里取。"""

from utils import mfaalog
from . import arbitrage_calendar
from .arbitrage_common import node_enabled
from .pricelist.pricelist_store import get_market_snapshot


SCAN_NODE = "Arbitrage_GlobalMarket_Ensure"      # 界面开关打在这个节点的 enabled 上


def scanning(context) -> bool:
    return node_enabled(context, SCAN_NODE)


def today(context, day: str) -> dict | None:
    """当日行情；实扫还没扫成时返回 None。"""
    return get_market_snapshot(day) if scanning(context) else arbitrage_calendar.market(day)


def log_peaks(label: str, market: dict) -> None:
    names = [item["name"] for item in market["items"] if item.get("is_max_price")]
    mfaalog.info(f"[Arbitrage] 📈 {label}·今日峰值商品总览: {', '.join(names) if names else '无'}")
