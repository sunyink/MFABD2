# agent/action/__init__.py

# 从当前目录(.)的 cartridge_lib 文件中导入所有内容(*)
from .cartridge_lib import *
from .pipeline_manager import *
from .smart_scroller import *
from .smart_action import *
from .ocr_decision import *
from .string_processor import *
from .pack_type_select import *
# gold_verify 必须排在 arbitrage_result 之前：后者按包内先例(pipeline_manager 引
# recognition.counter)用绝对导入引它。
from .gold_verify import *
from .arbitrage_sell_quantity import *
from .arbitrage_sell_batch import *
from .arbitrage_result import *
from .arbitrage_buy_precise import *
# token_shop 借 arbitrage_buy_precise / arbitrage_sell_quantity 的读数与调数，排在它们之后。
from .token_shop import *
from .account_save_checker import *
from .arbitrage_buy_list import *
from .shop_buy_fav_controller import *
from .pc_window import *
from .startup_prepare import *
from .cooking_stock import *
from .currency_read import *
from .bag_scan import *
from .bag_stock import *
from .ledger_point import *
from .clear_node_hit_count import *
# 钓鱼的代码单独在 agent/fishing/ 里（见那里的 __init__.py）；注册的入口照旧列在这里。
# fishing_legacy_act 是旧内核：PC 与 PlayCover 迁到新链之前还在用。
from fishing.fishing_play_act import *
from fishing.fishing_round_act import *
from fishing.fishing_legacy_act import *
from .arbitrage_flow import *
from .inventory_archive import *
from .arbitrage_replenish import *
from .loot_feed import *
from .startup_prepare import *
from .equip_powder import *
from .daily_settle_stone import *
# 如果以后加了别的 action 文件，比如 battle_action.py，就在这里加一行：
# from .battle_action import *
