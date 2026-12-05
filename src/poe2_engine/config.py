"""Configuration, paths, honest PoB2 presets, and budget tiers."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
POB_ROOT = PROJECT_ROOT / "vendor" / "PathOfBuilding-PoE2"
POB_SRC = POB_ROOT / "src"
POB_RUNTIME = POB_ROOT / "runtime"
LUA_BRIDGE_PATH = PROJECT_ROOT / "lua" / "engine_bridge.lua"

DATA_DIR = PROJECT_ROOT / "data"
CACHE_DIR = DATA_DIR / "cache"
OUTPUT_DIR = DATA_DIR / "output"


@dataclass(frozen=True)
class BudgetTier:
    name: str
    max_divines: float
    rare_tier: str  # "campaign", "ssf", "super_budget", "starter", "mid", "endgame"
    gem_level: int
    gem_quality: int
    support_slots: int
    character_level: int
    ascendancy_points: int
    target_min_ele_res: float
    target_min_chaos_res: float
    target_min_phys_max_hit: float
    target_min_ele_max_hit: float
    target_min_ehp: float
    target_min_dps: float
    allow_uniques: bool = True
    max_uniques: int = 2
    max_unique_divines: float = 10.0
    is_ssf: bool = False
    weapon_set_points: int = 16


BUDGET_TIERS: dict[str, BudgetTier] = {
    "ssf": BudgetTier(
        name="ssf",
        max_divines=0.0,
        rare_tier="ssf",
        gem_level=19,
        gem_quality=10,
        support_slots=4,
        character_level=90,
        ascendancy_points=8,
        target_min_ele_res=75.0,
        target_min_chaos_res=10.0,
        target_min_phys_max_hit=5000.0,
        target_min_ele_max_hit=14000.0,
        target_min_ehp=16000.0,
        target_min_dps=45000.0,
        allow_uniques=False,
        max_uniques=0,
        max_unique_divines=0.0,
        is_ssf=True,
        weapon_set_points=18,
    ),
    "super_budget": BudgetTier(
        name="super_budget",
        max_divines=0.5,
        rare_tier="super_budget",
        gem_level=18,
        gem_quality=0,
        support_slots=4,
        character_level=86,
        ascendancy_points=6,
        target_min_ele_res=75.0,
        target_min_chaos_res=0.0,
        target_min_phys_max_hit=4000.0,
        target_min_ele_max_hit=11000.0,
        target_min_ehp=12500.0,
        target_min_dps=30000.0,
        allow_uniques=True,
        max_uniques=99,
        max_unique_divines=0.35,
        is_ssf=False,
        weapon_set_points=14,
    ),
    "league_start": BudgetTier(
        name="league_start",
        max_divines=2.0,
        rare_tier="starter",
        gem_level=19,
        gem_quality=0,
        support_slots=4,
        character_level=88,
        ascendancy_points=6,
        target_min_ele_res=75.0,
        target_min_chaos_res=0.0,
        target_min_phys_max_hit=4500.0,
        target_min_ele_max_hit=12000.0,
        target_min_ehp=14000.0,
        target_min_dps=40000.0,
        allow_uniques=True,
        max_uniques=99,
        max_unique_divines=1.2,
        is_ssf=False,
        weapon_set_points=16,
    ),
    "mid_game": BudgetTier(
        name="mid_game",
        max_divines=25.0,
        rare_tier="mid",
        gem_level=20,
        gem_quality=20,
        support_slots=5,
        character_level=92,
        ascendancy_points=8,
        target_min_ele_res=75.0,
        target_min_chaos_res=35.0,
        target_min_phys_max_hit=7000.0,
        target_min_ele_max_hit=20000.0,
        target_min_ehp=24000.0,
        target_min_dps=150000.0,
        allow_uniques=True,
        max_uniques=99,
        max_unique_divines=16.0,
        is_ssf=False,
        weapon_set_points=20,
    ),
    "endgame": BudgetTier(
        name="endgame",
        max_divines=150.0,
        rare_tier="endgame",
        gem_level=20,
        gem_quality=20,
        support_slots=5,
        character_level=95,
        ascendancy_points=8,
        target_min_ele_res=75.0,
        target_min_chaos_res=60.0,
        target_min_phys_max_hit=10000.0,
        target_min_ele_max_hit=30000.0,
        target_min_ehp=35000.0,
        target_min_dps=350000.0,
        allow_uniques=True,
        max_uniques=99,
        max_unique_divines=150.0,
        is_ssf=False,
        weapon_set_points=24,
    ),
}


# Standardized honest PoB2 boss configuration so every build is judged fairly
HONEST_BOSS_CONFIG: dict[str, Any] = {
    "enemyIsBoss": "Pinnacle",
    "enemyLevel": 82,
    "conditionEnemyFullLife": False,
    "conditionEnemyLowLife": False,
}

HONEST_CAMPAIGN_CONFIG: dict[str, Any] = {
    "enemyIsBoss": "Boss",
}


@dataclass(frozen=True)
class LevelingCheckpoint:
    level: int
    label: str
    max_gem_req_level: int
    gem_level: int
    support_slots: int
    passive_points: int
    ascendancy_points: int
    gear_tier: str
    enemy_level: int


LEVELING_CHECKPOINTS: list[LevelingCheckpoint] = [
    LevelingCheckpoint(14, "Act 1 Boss", 10, 5, 2, 15, 0, "campaign_early", 14),
    LevelingCheckpoint(28, "Act 2 Boss", 22, 8, 3, 30, 2, "campaign_early", 28),
    LevelingCheckpoint(45, "Act 3 / Cruel", 41, 12, 3, 49, 4, "campaign_mid", 45),
    LevelingCheckpoint(65, "Early Maps (T1)", 58, 16, 4, 72, 6, "starter", 65),
    LevelingCheckpoint(80, "Mid Maps (T10)", 72, 18, 4, 90, 6, "starter", 74),
    LevelingCheckpoint(92, "Endgame Pinnacle", 90, 20, 5, 110, 8, "mid", 82),
]
