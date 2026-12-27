"""套利的两本目录：卡带（柜台）和菜谱。只读静态数据与节点配置，不碰游戏、不碰存档。

卡带：柜台列表每张卡带两行字，标题「剧情游戏卡1」和卡名「血骑士」。两行都给选卡节点认，读到哪行都能点中，
列表停得偏一点、其中一行被切掉也不要紧。标题的写法在这里，卡名的写法取自 ② 的选卡节点（Arbitrage_Buy_Select_*）。

菜谱：从运行时料理队列发现菜谱，并生成补做所需的局部禁用与清计数清单。get_node_data 返回的整节点不能直接回灌；
只构造局部 enabled 覆盖与清计数清单，菜单路线和出口由 Pipeline 维护。
"""

from collections import Counter
from dataclasses import dataclass, replace
from functools import lru_cache
import json
from pathlib import Path, PurePosixPath
import re
import unicodedata

from utils import mfaalog
from utils.name_i18n import canon


CATALOG_FILE = Path(__file__).resolve().parents[1] / "data" / "arbitrage_shop_catalog.json"


def load_purchase_catalog():
    return json.loads(CATALOG_FILE.read_text(encoding="utf-8"))["cartridges"]


# 2026-12-03 游戏更新把原活动游戏卡 1/2/3/5/7 并成角色游戏卡 13～17，价目表与柜台都按新编号写；
# 只认一对上下限，8～12 也算合法（价目表里未见过）。「活动游戏卡」类保留给更新前留下的行情缓存。
CARD_RULES = {
    "number_ranges": {"story": [1, 19], "character": [1, 17], "event": [1, 7], "manager": []},
    "type_labels": {"story": "剧情游戏卡", "character": "角色游戏卡",
                    "event": "活动游戏卡", "manager": "店长游戏卡"},
    "type_patterns": {
        "story": [r"[剧劇]情[游遊][戏戲]卡(?:[带帶])?", r"故事[游遊][戏戲]卡(?:[带帶])?"],
        "character": [r"角色[游遊][戏戲]卡(?:[带帶])?"],
        "event": [r"活[动動][游遊][戏戲]卡(?:[带帶])?"],
        "manager": [r"店[长長][游遊][戏戲]卡(?:[带帶])?"],
    },
}


def _clean(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or ""))


def valid_number(number, kind, cfg):
    if not re.fullmatch(r"[1-9][0-9]?", number or ""):
        return False
    ranges = cfg["number_ranges"]
    choices = [ranges.get(kind, [])] if kind else list(ranges.values())
    return any(pair and pair[0] <= int(number) <= pair[1] for pair in choices)


def cartridge_identity(raw, cfg=None):
    """Resolve a complete display label to its language-independent type and number."""
    cfg = cfg if cfg is not None else CARD_RULES
    text = _clean(raw)
    identities = set()
    for kind, patterns in cfg["type_patterns"].items():
        for pattern in patterns:
            match = re.fullmatch(r"(?:" + pattern + r")(?P<cartridge_number>[0-9]+)", text)
            if match and valid_number(match["cartridge_number"], kind, cfg):
                identities.add((kind, match["cartridge_number"]))
    return next(iter(identities)) if len(identities) == 1 else None


def cartridge_expected(raw, cfg=None):
    """Return all supported display rules; never dispatch an unknown or invalid cartridge."""
    cfg = cfg if cfg is not None else CARD_RULES
    identity = cartridge_identity(raw, cfg)
    if identity is None:
        raise ValueError(f"卡带类型或编号未确认: {raw}")
    kind, number = identity
    return list(dict.fromkeys(
        r"(?:" + pattern + r")(?<!\d)" + number + r"(?!\d)"
        for pattern in cfg["type_patterns"][kind]
    ))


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
    return f"{(cfg or CARD_RULES)['type_labels'][kind]}{number + 12 if short[0] == 'E' else number}"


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


COOKING_HUBS = ("Arbitrage_Cooking_MenuEnter", "Arbitrage_Cooking_Page1")
_ITEM_NAMES = Path(__file__).resolve().parents[1] / "data" / "bd2_item_names_i18n.json"


def _template_recipe_name(stem):
    """「料理_<菜名>」或同一道菜的变体图「料理_<菜名>_<数字>」都取<菜名>（PC 包的 _10 变体）。"""
    name = stem.removeprefix("料理_")
    base, sep, suffix = name.rpartition("_")
    if sep and base and suffix.isascii() and suffix.isdigit():
        name = base
    return canon(name)


@lru_cache(maxsize=1)
def recipe_item_names() -> frozenset:
    """物品表里全部料理（成品）的简体名；全项目只有这一处读。读不到时抛错，由调用方决定怎么保守处理。

    读成了才缓存（本进程只读一次、只报一次项数）；读不成不缓存，下次调用重读。
    """
    items = json.loads(_ITEM_NAMES.read_text(encoding="utf-8"))
    names = frozenset(canon(str(item["cn"]).strip()) for item in items
                      if isinstance(item, dict) and item.get("category") == "Recipe" and item.get("cn"))
    mfaalog.info(f"[Arbitrage] 📖 料理类别名录加载 {len(names)} 项")
    return names


REPLENISH_END = "Arbitrage_Cooking_Replenish_End"
COOKING_EXIT_ANCHOR = "Cooking_Exit"
_SUBMENU = "Arbitrage_Cooking_SubMenu"
_UNLIMITED = 2 ** 32 - 1


def inline_recognition(child):
    """And/Or 内联子识别在 get_node_data 里的识别部分。

    MaaFw 5.14 起导出为 {"sub_name": ..., "recognition": {"type", "param"}}，
    更早的版本把 type/param 与 sub_name 平铺在同一层。两种都认。
    """
    inner = child.get("recognition")
    return inner if isinstance(inner, dict) else child


@dataclass(frozen=True)
class RecipeEntry:
    entry: str
    selectors: tuple[str, ...]
    name: str | None
    enabled: bool
    clear_hit_nodes: tuple[str, ...]
    reason: str = ""


@dataclass(frozen=True)
class ReplenishSelection:
    recipes: tuple[RecipeEntry, ...]
    pipeline_override: dict
    clear_hit_nodes: tuple[str, ...]
    skipped: dict[str, str]


class _Reader:
    def __init__(self, context):
        self.context = context
        self.cache = {}

    def node(self, name):
        if name not in self.cache:
            data = self.context.get_node_data(name)
            if not isinstance(data, dict):
                raise ValueError(f"料理引用节点不存在或不可读: {name}")
            self.cache[name] = data
        return self.cache[name]

    def links(self, name):
        # Maa的读取接口已将JumpBack/Anchor前缀归一为属性。
        links = self.node(name).get("next", [])
        if not isinstance(links, list) or any(
            not isinstance(link, dict) or not isinstance(link.get("name"), str) for link in links
        ):
            raise ValueError(f"料理候选列表格式错误: {name}")
        if any(link.get("anchor") and link["name"] != COOKING_EXIT_ANCHOR for link in links):
            raise ValueError(f"料理候选包含未解析的动态Anchor: {name}")
        # The business entry chooses the terminal exit after recipe discovery.
        # It is not a recipe/menu edge and must not depend on a previous anchor value.
        return [link["name"] for link in links if not link.get("anchor")]

    def limited(self, names):
        return tuple(name for name in dict.fromkeys(names)
                     if 0 < self.node(name).get("max_hit", _UNLIMITED) < _UNLIMITED)

    def enabled(self, names):
        return all(self.node(name).get("enabled", True)
                   and self.node(name).get("max_hit", _UNLIMITED) != 0 for name in names)

    def recipe_names(self, recognition, visiting=()):
        if not isinstance(recognition, dict):
            raise ValueError("菜谱识别结构不可解析")
        kind = recognition.get("type")
        params = recognition.get("param", {})
        if not isinstance(params, dict):
            raise ValueError("菜谱识别参数不可解析")
        if kind == "TemplateMatch":
            paths = params.get("template", [])
            if not isinstance(paths, list) or any(not isinstance(path, str) for path in paths):
                raise ValueError("菜谱模板列表不可解析")
            names = set()
            for value in paths:
                path = PurePosixPath(value.replace("\\", "/"))
                if path.parent.as_posix() == "Shop/RecipeList" and path.stem.startswith("料理_"):
                    name = _template_recipe_name(path.stem)
                    if name:
                        names.add(name)
            return names
        if kind not in ("And", "Or"):
            return set()
        children = params.get("all_of" if kind == "And" else "any_of", [])
        if not isinstance(children, list):
            raise ValueError("菜谱组合识别不可解析")
        names = set()
        for child in children:
            if isinstance(child, str):
                if child in visiting:
                    raise ValueError(f"菜谱识别引用循环: {child}")
                names.update(self.recipe_names(self.node(child).get("recognition"), (*visiting, child)))
            elif isinstance(child, dict):
                names.update(self.recipe_names(inline_recognition(child), visiting))
            else:
                raise ValueError("菜谱子识别不可解析")
        return names


def discover_recipe_entries(context, hubs=COOKING_HUBS):
    """按菜单真实候选顺序发现Entry；未知结构保留在结果里供禁用，不猜菜名。

    hubs是既有菜单分组，不是菜谱白名单。新菜谱按现有Entry→Click选择节点→
    SubMenu结构接入任一分组即可纳管；新菜单分组可通过hubs参数补充。
    """
    hubs = tuple(hubs)
    if not hubs or len(set(hubs)) != len(hubs):
        raise ValueError("料理菜单分组为空或重复")
    reader = _Reader(context)
    recipes = []
    seen_hubs = set()
    seen_entries = set()

    def visit(hub, ancestors):
        if hub in ancestors:
            raise ValueError(f"料理菜单分组引用循环: {hub}")
        if hub in seen_hubs:
            return
        seen_hubs.add(hub)
        lineage = (*ancestors, hub)
        for entry in reader.links(hub):
            if entry in hubs:
                visit(entry, lineage)
                continue
            if not entry.startswith("Arbitrage_Cooking_") or not entry.endswith("_Entry"):
                continue
            if entry in seen_entries:
                raise ValueError(f"菜谱入口重复挂接: {entry}")
            seen_entries.add(entry)
            # 已知入口必须可读；不存在时整体拒绝，不能覆盖造出一个新节点。
            reader.node(entry)
            selectors = []
            name = None
            reason = ""
            try:
                for candidate in reader.links(entry):
                    node = reader.node(candidate)
                    if node.get("action", {}).get("type") == "Click" and _SUBMENU in reader.links(candidate):
                        selectors.append(candidate)
                if len(selectors) != 1:
                    raise ValueError("未找到唯一的菜谱选择节点")
                names = reader.recipe_names(reader.node(selectors[0]).get("recognition"))
                if len(names) != 1:
                    raise ValueError("模板无法对应唯一菜谱名称")
                name = names.pop()
            except ValueError as exc:
                reason = str(exc)
            nodes = (*lineage, entry, *selectors)
            recipes.append(RecipeEntry(entry, tuple(selectors), name,
                                       reader.enabled(nodes) and not reason,
                                       reader.limited(nodes), reason))

    visit(hubs[0], ())
    if not recipes:
        raise ValueError("料理队列没有可管理的菜谱入口")
    name_counts = Counter(recipe.name for recipe in recipes if recipe.name)
    selector_counts = Counter(node for recipe in recipes for node in recipe.selectors)
    return tuple(
        replace(recipe, enabled=False, reason="菜谱名称或选择节点重复，不能唯一派发")
        if ((recipe.name and name_counts[recipe.name] > 1)
            or any(selector_counts[node] > 1 for node in recipe.selectors)) else recipe
        for recipe in recipes
    )


def build_replenish_selection(entries, target_names):
    """只产生非目标false；目标沿用用户启用状态，不恢复整节点、不执行清计数。"""
    if isinstance(target_names, (str, bytes)):
        raise ValueError("补做菜谱必须是名称列表，不能传单个字符串")
    targets = set()
    for name in target_names:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("补做菜谱名称无效")
        targets.add(canon(name.strip()))
    entries = tuple(entries)
    selected = tuple(recipe for recipe in entries if recipe.name in targets and recipe.enabled and not recipe.reason)
    selected_entries = {recipe.entry for recipe in selected}
    override = {}
    skipped = {}
    for recipe in entries:
        if recipe.entry in selected_entries:
            continue
        override[recipe.entry] = {"enabled": False}
        for node in recipe.selectors:
            override[node] = {"enabled": False}
        if recipe.reason:
            skipped[recipe.entry] = recipe.reason
        elif recipe.name in targets:
            skipped[recipe.name] = "用户禁用或菜单/入口命中上限为0"
    known = {recipe.name for recipe in entries}
    for name in sorted(targets - known):
        skipped[name] = "未在运行时料理队列中发现"
    # Shared menus remain on the original route even if all recipes on that page
    # are disabled. Reset their counts too, so that route can reach its exit.
    resets = tuple(dict.fromkeys(node for recipe in entries for node in recipe.clear_hit_nodes
                                 if recipe.entry in selected_entries or node in COOKING_HUBS))
    return ReplenishSelection(selected, override, resets, skipped)
