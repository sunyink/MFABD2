# agent/action/__init__.py

# 从当前目录(.)的 cartridge_lib 文件中导入所有内容(*)
from .cartridge_lib import *
from .pipeline_manager import *
from .smart_scroller import *
from .smart_action import *
from .ocr_decision import *
from .string_processor import *
from .pack_type_select import *
from .token_shop import *
from .account_save_checker import *
from .pc_window import *
from .startup_prepare import *
from .currency_read import *
from .bag_scan import *
from .ledger_point import *
from .clear_node_hit_count import *
# 钓鱼的代码单独在 agent/fishing/ 里（见那里的 __init__.py）；注册的入口照旧列在这里。
from fishing.fishing_play_act import *
from fishing.fishing_round_act import *
from .inventory_archive import *
# 商店套利的代码单独在 agent/arbitrage/ 里（见那里的 __init__.py）；注册的入口照旧列在这里。
from arbitrage.arbitrage_stage_act import *
from arbitrage.arbitrage_sale_act import *
from arbitrage.arbitrage_quantity_act import *
from arbitrage.arbitrage_gold_act import *
from arbitrage.arbitrage_buy_act import *
from arbitrage.arbitrage_favorite_act import *
from arbitrage.arbitrage_cooking_act import *
from arbitrage.arbitrage_precise_act import *
from arbitrage.arbitrage_replenish_act import *
from arbitrage.pricelist.pricelist_act import *
from .loot_feed import *
from .startup_prepare import *
from .equip_powder import *
from .daily_settle_stone import *
# 如果以后加了别的 action 文件，比如 battle_action.py，就在这里加一行：
# from .battle_action import *
