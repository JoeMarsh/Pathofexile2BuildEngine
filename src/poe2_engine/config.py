"""Configuration, paths, honest PoB2 presets, and budget tiers."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _resolve_pob_root(project_root: Path) -> Path:
    """Resolve `vendor/PathOfBuilding-PoE2`, falling back cleanly to parent git checkout in worktrees."""
    env_override = os.environ.get("POE2_POB_ROOT", "").strip()
    if env_override:
        p = Path(env_override).resolve()
        if (p / "src").exists():
            return p
    direct = project_root / "vendor" / "PathOfBuilding-PoE2"
    if (direct / "src").exists():
        return direct
    for ancestor in project_root.parents:
        cand = ancestor / "vendor" / "PathOfBuilding-PoE2"
        if (cand / "src").exists():
            return cand
    return direct


POB_ROOT = _resolve_pob_root(PROJECT_ROOT)
POB_SRC = POB_ROOT / "src"
POB_RUNTIME = POB_ROOT / "runtime"
_REPO_LUA_BRIDGE = PROJECT_ROOT / "lua" / "engine_bridge.lua"
_PKG_LUA_BRIDGE = Path(__file__).resolve().parent / "lua" / "engine_bridge.lua"
LUA_BRIDGE_PATH = _REPO_LUA_BRIDGE if _REPO_LUA_BRIDGE.exists() else _PKG_LUA_BRIDGE

# POE2_DATA_DIR moves every default mutable path (cache, feedback, experience, output) to a private
# folder. Use it to keep a test run or a rehearsal away from the checkout's live data.
DATA_DIR = Path(os.environ["POE2_DATA_DIR"]).resolve() if os.environ.get("POE2_DATA_DIR", "").strip() else PROJECT_ROOT / "data"
CACHE_DIR = DATA_DIR / "cache"
OUTPUT_DIR = DATA_DIR / "output"


def get_max_weapon_set_points(cache_dir: Path = CACHE_DIR) -> int:
    """Return PoE2 max Weapon Set passive points from live-extracted `constants.json`."""
    try:
        from poe2_engine.data_extractor import load_game_constants
        return max(0, int(load_game_constants(cache_dir).get("maxWeaponSetPoints", 24)))
    except ImportError:
        # Circular-import-safe fallback when `config.py` is imported mid-initialization by `data_extractor.py`
        const_path = Path(cache_dir) / "constants.json"
        if const_path.exists():
            try:
                raw = json.loads(const_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and raw.get("maxWeaponSetPoints") is not None:
                    return max(0, int(raw["maxWeaponSetPoints"]))
            except Exception:
                pass
        return 24


_MAX_WEAPON_SET_POINTS: int = get_max_weapon_set_points()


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
    weapon_set_points: int = _MAX_WEAPON_SET_POINTS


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
        target_min_phys_max_hit=2500.0,
        target_min_ele_max_hit=8000.0,
        target_min_ehp=16000.0,
        target_min_dps=45000.0,
        allow_uniques=False,
        max_uniques=0,
        max_unique_divines=0.0,
        is_ssf=True,
        weapon_set_points=_MAX_WEAPON_SET_POINTS,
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
        target_min_phys_max_hit=2500.0,
        target_min_ele_max_hit=8000.0,
        target_min_ehp=12500.0,
        target_min_dps=30000.0,
        allow_uniques=True,
        max_uniques=99,
        max_unique_divines=0.35,
        is_ssf=False,
        weapon_set_points=_MAX_WEAPON_SET_POINTS,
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
        target_min_phys_max_hit=2800.0,
        target_min_ele_max_hit=9500.0,
        target_min_ehp=14000.0,
        target_min_dps=40000.0,
        allow_uniques=True,
        max_uniques=99,
        max_unique_divines=1.2,
        is_ssf=False,
        weapon_set_points=_MAX_WEAPON_SET_POINTS,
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
        target_min_phys_max_hit=3500.0,
        target_min_ele_max_hit=12000.0,
        target_min_ehp=24000.0,
        target_min_dps=150000.0,
        allow_uniques=True,
        max_uniques=99,
        max_unique_divines=16.0,
        is_ssf=False,
        weapon_set_points=_MAX_WEAPON_SET_POINTS,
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
        target_min_phys_max_hit=4500.0,
        target_min_ele_max_hit=15000.0,
        target_min_ehp=35000.0,
        target_min_dps=350000.0,
        allow_uniques=True,
        max_uniques=99,
        max_unique_divines=150.0,
        is_ssf=False,
        weapon_set_points=_MAX_WEAPON_SET_POINTS,
    ),
    "endgame_ssf": BudgetTier(
        name="endgame_ssf",
        max_divines=0.0,
        rare_tier="mid",
        gem_level=20,
        gem_quality=20,
        support_slots=5,
        character_level=95,
        ascendancy_points=8,
        target_min_ele_res=75.0,
        target_min_chaos_res=45.0,
        target_min_phys_max_hit=4000.0,
        target_min_ele_max_hit=13500.0,
        target_min_ehp=28000.0,
        target_min_dps=250000.0,
        allow_uniques=False,
        max_uniques=0,
        max_unique_divines=0.0,
        is_ssf=True,
        weapon_set_points=_MAX_WEAPON_SET_POINTS,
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

# PoB2 campaign quest rewards with defaultState=true in Data/QuestRewards.lua & Modules/ConfigOptions.lua
# (key = "quest" + Description + Area + Info, min_level = AreaLevel)
_CAMPAIGN_QUEST_REWARD_LEVELS: tuple[tuple[str, int], ...] = (
    ("questAct 1ClearfellBeira", 2),                               # +10% Cold Res
    ("questAct 1FreythornKing In The Mists", 11),                  # +30 Spirit
    ("questAct 1Ogham ManorCandlemass", 15),                       # +20 max Life
    ("questAct 2Spires of DesharSisters of Garukhan Shrine", 30),  # +10% Lightning Res
    ("questAct 3Azak BogIgnagduk", 36),                            # +30 Spirit
    ("questAct 3Jiquani's MachinariumBlackjaw", 37),               # +10% Fire Res
    ("questAct 4Eye of HinekoraSilent Hall", 51),                  # 5% inc max Mana
    ("questInterlude 2Khari CrossingMolten Shrine", 61),           # 5% inc max Life
    ("questInterlude 3Kriar VillageLythara", 61),                  # +40 Spirit
)


def campaign_config_for_level(level: int) -> dict[str, Any]:
    """Return an honest PoB2 campaign/early-maps config for `level`.

    Sets the act-appropriate `resistancePenalty` (0 A1 / -10 A2 / -20 A3 / -30 A4 /
    -40 Interludes / -50 Early Maps / -60 Endgame) instead of PoB2's default -60%,
    and explicitly disables PoB2 campaign quest reward checkboxes below their AreaLevel.
    """
    lvl = max(1, int(level))
    if lvl <= 16:
        res_pen = 0
    elif lvl <= 32:
        res_pen = -10
    elif lvl <= 44:
        res_pen = -20
    elif lvl <= 55:
        res_pen = -30
    elif lvl <= 64:
        res_pen = -40
    elif lvl <= 74:
        res_pen = -50
    else:
        res_pen = -60

    cfg: dict[str, Any] = {
        **HONEST_CAMPAIGN_CONFIG,
        "resistancePenalty": res_pen,
    }
    for quest_key, min_lvl in _CAMPAIGN_QUEST_REWARD_LEVELS:
        if lvl < min_lvl:
            cfg[quest_key] = False
    return cfg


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


# PoE2 0.5 checkpoints: passive_points = (level - 1) + earned campaign quest points (24 total by Lv64)
# Gem levels capped strictly to legal PoE2 level requirements (Lv11 <= 45, Lv15 <= 65)
LEVELING_CHECKPOINTS: list[LevelingCheckpoint] = [
    LevelingCheckpoint(14, "Act 1 Boss", 10, 5, 2, 17, 0, "campaign_early", 14),
    LevelingCheckpoint(28, "Act 2 Boss", 22, 8, 3, 33, 2, "campaign_early", 28),
    LevelingCheckpoint(45, "Act 4–6 Campaign", 41, 11, 3, 56, 4, "campaign_mid", 45),
    LevelingCheckpoint(65, "Early Maps (T1)", 58, 15, 4, 88, 6, "starter", 65),
    LevelingCheckpoint(80, "Mid Maps (T10)", 72, 18, 4, 103, 6, "starter", 74),
    LevelingCheckpoint(92, "Endgame Pinnacle", 90, 20, 5, 115, 8, "mid", 82),
]
