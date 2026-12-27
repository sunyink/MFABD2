"""商店目录：卡带的编号、标题、卡名怎么对应，选卡时认哪些字。

柜台列表每张卡带两行字：标题「剧情游戏卡1」和卡名「血骑士」。两行都给选卡节点认，读到哪行都能点中，
列表停得偏一点、其中一行被切掉也不要紧。写法各只有一份：标题在 utils.arbitrage_cartridge，
卡名在 ② 的选卡节点（Arbitrage_Buy_Select_*）的 expected。
"""

from functools import lru_cache

from utils import mfaalog
from utils.arbitrage_cartridge import DEFAULT_CONFIG, cartridge_expected, cartridge_identity
from utils.arbitrage_purchase_lists import load_purchase_catalog

# 2026-12-03 游戏更新把原活动游戏卡 1/2/3/5/7 并成角色游戏卡 13～17；目录仍按 E1～E5 记。
_MERGED_EVENTS = ("1", "2", "3", "5", "7")


@lru_cache(maxsize=1)
def card_keys() -> tuple:
    """目录里的全部卡带，顺序就是柜台列表从上到下的顺序：剧情 1～19、角色 1～7、角色 13～17（E1～E5）。"""
    return tuple(load_purchase_catalog())


def card_index(title) -> int:
    """标题对应的卡带在柜台列表里排第几；认不出的排到最后。"""
    identity = cartridge_identity(title)
    key = card_key(*identity) if identity else None
    keys = card_keys()
    return keys.index(key) if key else len(keys)


def card_key(kind, number):
    """标题上的「类型＋编号」→ 目录里的卡带（如 story、1 → "S1:血骑士"）；目录里没有的返回 None。"""
    number = str(number)
    short = None
    if kind == "story":
        short = f"S{number}"
    elif kind == "character":
        short = f"E{int(number) - 12}" if int(number) > 12 else f"R{number}"
    elif kind == "event" and number in _MERGED_EVENTS:
        short = f"E{_MERGED_EVENTS.index(number) + 1}"
    return next((key for key in card_keys() if key.partition(":")[0] == short), None)


def card_title(key, cfg=None):
    """目录里的卡带 → 柜台上的标题（简体写法），card_key 的反向。"""
    short = key.partition(":")[0]
    kind, number = {"S": "story", "R": "character", "E": "character"}[short[0]], int(short[1:])
    return f"{(cfg or DEFAULT_CONFIG)['type_labels'][kind]}{number + 12 if short[0] == 'E' else number}"


def card_names(context, key):
    """卡名的匹配词，取自 ② 的选卡节点；简繁写法与 OCR 容错由资源维护。"""
    selector = load_purchase_catalog()[key]["selector"]
    node = context.get_node_data(selector)
    recognition = node.get("recognition") if isinstance(node, dict) else None
    if not isinstance(recognition, dict) or recognition.get("type") != "OCR":
        raise ValueError(f"柜台选择节点不是有效 OCR: {selector}")
    params = recognition.get("param")
    expected = params.get("expected") if isinstance(params, dict) else None
    if (not isinstance(expected, list) or not expected
            or any(not isinstance(value, str) or not value.strip() for value in expected)):
        raise ValueError(f"柜台选择节点缺少有效 expected: {selector}")
    return list(expected)


def words_for_label(context, label, cfg=None):
    """按价目表读出的卡带（「剧情游戏卡1」「故事遊戲卡帶1」）取选卡用词：标题在前、卡名在后。

    标题认不出类型或编号时抛 ValueError，不派发；卡名取不到只提醒，光靠标题也能选。
    """
    titles = cartridge_expected(label, cfg)
    try:
        key = card_key(*cartridge_identity(label, cfg))
        return titles + (card_names(context, key) if key else [])
    except Exception as exc:
        mfaalog.warning(f"[Arbitrage] [{label}] 卡名的写法取不到({exc})，只按标题选卡")
        return titles


def words_for_shop(context, shop_name, cfg=None):
    """按柜台卡名（「血骑士」）取选卡用词；目录里没有唯一对应的卡带、卡名节点无效时抛 ValueError。"""
    keys = [key for key in card_keys() if key.partition(":")[2] == shop_name.strip()]
    if len(keys) != 1:
        raise ValueError(f"柜台没有唯一对应的卡带: {shop_name}")
    names = card_names(context, keys[0])
    return cartridge_expected(card_title(keys[0], cfg), cfg) + names
