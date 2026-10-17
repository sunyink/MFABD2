"""N-equipment planning facts.

Recipes, cumulative upgrade gold and decompose yields follow the game's
equipment tables; hunting yields and the tonic price are assumed values.
Sources and assumptions: docs/equipment-planning.md.
"""

from dataclasses import dataclass


MODEL_VERSION = "n-equipment-v2-2026-10-17"
MATERIALS = ("leather", "cloth", "peat", "wood", "iron")
# Iron has no hunting route.
FARMABLE_MATERIALS = ("wood", "peat", "cloth", "leather")
RESOURCES = ("rice", "gold", "tonic")
MAX_LEVEL = 9
GOLD_BY_LEVEL = (0, 15, 35, 60, 93, 135, 203, 290, 402, 608)
POWDER_BY_LEVEL = tuple(range(3, 13))
# Gold for one item from +k to +k+1; nondecreasing, so mixed plans need at most two adjacent levels.
STEP_GOLD = tuple(b - a for a, b in zip(GOLD_BY_LEVEL, GOLD_BY_LEVEL[1:]))
RICE_PER_RUN = 6
MATERIALS_PER_RUN = 490
GOLD_PER_RUN = 44000
TONIC_PRICE = 45


@dataclass(frozen=True)
class Recipe:
    key: str
    name: str
    materials: tuple[int, ...]
    tonic: int
    talent: int


# Materials follow MATERIALS. talent is the required talent level for the recipe.
RECIPES = (
    Recipe("mercenary_sword", "佣兵剑", (0, 0, 3, 0, 3), 3, 1),
    Recipe("mercenary_staff", "佣兵手杖", (3, 0, 0, 3, 0), 3, 1),
    Recipe("mercenary_armor", "佣兵盔甲", (3, 0, 0, 0, 3), 3, 1),
    Recipe("mercenary_robe", "佣兵长袍", (0, 3, 0, 3, 0), 3, 1),
    Recipe("mercenary_helmet", "佣兵头盔", (4, 0, 0, 4, 0), 5, 2),
    Recipe("mercenary_circlet", "佣兵环饰", (4, 4, 0, 0, 0), 5, 2),
    Recipe("mercenary_ring", "佣兵戒指", (0, 0, 4, 4, 0), 5, 2),
    Recipe("mercenary_necklace", "佣兵项链", (0, 4, 4, 0, 0), 5, 2),
    Recipe("mercenary_gloves", "佣兵手套", (4, 0, 4, 0, 0), 5, 2),
    Recipe("mercenary_bracelet", "佣兵手环", (4, 4, 0, 0, 0), 5, 2),
)
