"""每日结算·圣石洞穴「补短」：按仓检（库存记账）里五种圣石当天的期初数，挑最少的那种，打开它的核对与点选节点。

期初数 = 本游戏日第一次盘点读到的数；今天还没盘到的，取今天之前最后一次读到的数。
五种里有任何一种从没读到过，就不改设定（返回 False：节点弹窗提醒、走默认退栈，按游戏内当前设定，不是最高难度就不打）。
"""

import time

from maa.agent.agent_server import AgentServer
from maa.context import Context
from maa.custom_action import CustomAction

from utils import equip_history, inventory_report_output, mfaalog
from utils.inventory_ledger import build_ledger
from utils.inventory_store import get_events
from utils.persistent_store import PersistentStore

# 物品表规范名 → 属性节点后缀。顺序也是同数时的先后。
STONES = (("火圣石", "Fire"), ("水圣石", "Water"), ("风圣石", "Wind"), ("光明圣石", "Light"), ("黑暗圣石", "Dark"))
NODES = ("DailySettle_Cave_Ok_{}", "DailySettle_Cave_Pick_{}")
LOOKBACK_DAYS = 3


def opening_stock(ledger: dict, today: str) -> dict:
    """{物品名: 期初数}。今天有读数取今天第一次的，否则取今天之前最后一次的；从没读到的不列。"""
    scans = ledger.get("scans") or []
    items = ledger.get("items") or {}
    stock = {}
    for name, _ in STONES:
        readings = (items.get(name) or {}).get("readings") or []
        first_today = next((quantity for index, quantity in readings if scans[index]["day"] == today), None)
        if first_today is not None:
            stock[name] = first_today
            continue
        earlier = [(scans[index]["ts"], quantity) for index, quantity in readings if scans[index]["day"] < today]
        if earlier:
            stock[name] = max(earlier)[1]
    return stock


def pick_shortest(stock: dict) -> str | None:
    """最少的那种圣石的节点后缀；五种不全返回 None。"""
    if any(name not in stock for name, _ in STONES):
        return None
    return min(STONES, key=lambda pair: stock[pair[0]])[1]


@AgentServer.custom_action("DailySettleStoneShort")
class DailySettleStoneShort(CustomAction):
    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        try:
            folder, account = getattr(PersistentStore, "CONFIG_DIR", None), PersistentStore._current_account_id
            if folder is None:
                mfaalog.warning("[DailySettle] 补短：存档目录还没定下来，圣石洞穴按游戏内当前设定（不是最高难度就不打）")
                return False
            now = time.time()
            since = equip_history.day_of(now - LOOKBACK_DAYS * equip_history.DAY)
            vouchers = inventory_report_output.load_vouchers(folder, account, since=since, hot=get_events())
            stock = opening_stock(build_ledger(vouchers), equip_history.day_of(now))
            chosen = pick_shortest(stock)
            if chosen is None:
                missing = "、".join(name for name, _ in STONES if name not in stock)
                mfaalog.warning(f"[DailySettle] 补短：仓检没读到 {missing}（库存记账没开或还没盘过养成材料），圣石洞穴按游戏内当前设定（不是最高难度就不打）")
                return False
            context.override_pipeline({
                template.format(suffix): {"enabled": suffix == chosen}
                for _, suffix in STONES for template in NODES
            })
            listed = "、".join(f"{name} {stock[name]:,}" for name, _ in STONES)
            label = next(name for name, suffix in STONES if suffix == chosen)
            mfaalog.info(f"[DailySettle] 补短：期初 {listed}；打{label}")
            return True
        except Exception as e:
            mfaalog.error(f"[DailySettle] 补短异常：{e}")
            return False
