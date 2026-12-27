"""今天的行情从哪来：默认查内置日期表；打开「实扫价目表」时用当天扫出来的存档。出售、补买都从这里取。"""

from utils import arbitrage_store as store
from utils.arbitrage_purchase_lists import node_enabled
from . import arbitrage_calendar

SCAN_NODE = "Arbitrage_GlobalMarket_Ensure"      # 界面开关打在这个节点的 enabled 上


def scanning(context) -> bool:
    return node_enabled(context, SCAN_NODE)


def today(context, day: str) -> dict | None:
    """当日行情；实扫还没扫成时返回 None。"""
    return store.get_market_snapshot(day) if scanning(context) else arbitrage_calendar.market(day)
