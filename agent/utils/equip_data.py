"""N-equipment powder planning facts.

Recipes, cumulative upgrade gold and decompose yields follow the game's
equipment tables. The upgrade gold is the expected price: with auto-decompose
on, the game charges it as a fixed price and every item reaches its target.
Sources and assumptions: docs/equipment-planning.md.
"""

from dataclasses import dataclass


MODEL_VERSION = "n-equipment-v4-2026-11-30"
MATERIALS = ("leather", "cloth", "peat", "wood", "iron")
RESOURCES = ("gold", "tonic")
MIN_LEVEL, MAX_LEVEL = 1, 9           # the upgrade setting cannot pick +0
GOLD_BY_LEVEL = (0, 15, 35, 60, 93, 135, 203, 290, 402, 608)
POWDER_BY_LEVEL = tuple(range(3, 13))
# Gold for one item from +k to +k+1.
STEP_GOLD = tuple(b - a for a, b in zip(GOLD_BY_LEVEL, GOLD_BY_LEVEL[1:]))
TONIC_PRICE = 45                      # with good local reputation; 50 otherwise
# Quick hunting with stored rice: 6 rice a run. Gold only on double days (Goblin ruins, very hard: 22,000 × 2);
# wood from hunting ground 9 (very hard). Both depend on the account's unlocked difficulty.
RICE_PER_RUN = 6
GOLD_PER_RUN = 44000
WOOD_PER_RUN = 490
BATCH_MAX = 2000                      # items per craft in the game
DEFAULT_RESERVE = {"gold": 5_000_000, "wood": 10_000, "tonic": 100_000}
# Upgrade levels a user may pick in each mode.
MODE_LEVELS = {"conserve": (4, 5), "deep": (6, 7, 8, 9)}
DEFAULT_LEVEL = {"conserve": 5, "deep": 8}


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
RECIPE_BY_KEY = {recipe.key: recipe for recipe in RECIPES}
# Recipes the planner uses unless a request names its own list. The ring is the only way to pair peat with
# wood and may be added by a request; the helmet costs more than the staff in every material and tonic, and
# the bracelet duplicates the circlet, so neither is planned.
THREE_TONIC = ("mercenary_sword", "mercenary_armor", "mercenary_robe", "mercenary_staff")
FIVE_TONIC = ("mercenary_gloves", "mercenary_circlet", "mercenary_necklace")
OPTIONAL_RECIPES = ("mercenary_ring",)
