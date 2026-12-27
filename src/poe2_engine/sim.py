"""PoE2 Boss & Waystone Map Combat Simulator driven by Headless PoB2 stats.

Simulates tick-by-tick combat encounters (Pinnacle Boss, T15 Map Boss, Juiced Waystone Map)
to capture real gameplay performance that static PoB sheet DPS misses:
- Mana/life/ES sustain & flask consumption over sustained fights
- Telegraphed slam one-shot risk vs exact PoB2 Phys/Ele/Chaos Max Hit Taken
- Pack-to-pack clear coverage (AoE / projectile / chain / minion vs single-target)
- Movement speed travel overhead & Maps/Hour throughput
"""

from __future__ import annotations

import math
import random
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import lru_cache, wraps
from typing import Any

from poe2_engine.data_extractor import GemInfo, load_game_constants, requires_mana_fuel_spending
from poe2_engine.pob_runtime import BuildStats, EvaluationResult
from poe2_engine import pinnacle as ash
from . import combat_mechanics as _combat_mechanics
from . import map_device as _map_device

_DEFAULT_RANDOM = random.Random
_DEFAULT_MAP_WORKLOAD = _map_device.workload
from . import official_credit as _official_credit
from . import rotation_optimizer as _rotation_optimizer
from . import sim_native
from .research_search import applying, pack_pattern
from .skill_geometry import (AIMED_BURSTS, AROUND_PLAYER, FIRST_MONSTER_BURSTS, LEAPS_TO_A_PLACE, PACK_FROM_PLAYER_M,
                             PIERCING_PARTS, PROJECTILE_PARTS, SCATTERED_IMPACTS, SLAM_CONTACT_M, TOAD_BURST)
from poe2_engine.scoring import (OIL_BARRAGE_START, delivery_buffs, honest_meta_dps_multiplier, lasting_share,
                                 normalize_playstyle, realized_cycle_dps_multiplier)
from .toads import FIRST_BURST

SIM_VERSION = "v3.39"
ENCOUNTER_RULES_VERSION = "v3.39"

EXECUTION_PROFILES: dict[str, float] = {
    "inexperienced": 0.68,
    "competent": 0.86,
    "experienced": 0.93,
    "forced_mistake": 0.0,
}


_active_constants: ContextVar[dict[str, Any] | None] = ContextVar("sim_constants", default=None)


def _recover_life(stats, life, maximum, net_gain, leech=0.):
    """Combined encounter step. Only the leech component can cross full life.

    Ordinary recovery never erases life already banked. For coarse intervals
    charge the full-life penalty on the surplus only. Discrete rotation hits
    have their own rate snapshot and transfer a priced budget.
    """
    target = life + net_gain
    if target <= maximum:
        return target
    hi = maximum if maximum > life else life
    ordinary = hi if hi < target else target
    if leech <= 0.0 or not stats.life_leech_overflow:
        return ordinary
    diff = target - ordinary
    if stats.paid_overflow_fraction is not None:
        scaled = leech * stats.paid_overflow_fraction
        extra = scaled if scaled < diff else diff
        res = ordinary + extra
    else:
        extra = leech if leech < diff else diff
        res = ordinary + extra * stats.life_leech_full_factor
    cap = 1.5 * maximum
    return cap if res > cap else res


LIFE_REMNANT = 410.0  # Life of one Remnant at skill level 20. A hit leaves one at most every 3 seconds, a kill 25% of the time.
LIFE_REMNANT_ON_KILL = 0.25


def _life_remnants_picked_up(stats) -> float:
    """Remnants that a Blood Mage picks up for each second of a map, or 0 while no film count is proven."""
    rule = "life_remnants_in_maps"
    if (getattr(stats, "chaos_immune", False) or "Sanguimancy" not in (stats.allocated_asc_notables or ())
            or not _official_credit.allowed(rule, "map_collection")):
        return 0.0
    return _official_credit.cautious_rate(rule)


def _with_life_remnants(life: float, maximum: float, rate: float, seconds: float, kills: float, recovery: float) -> float:
    """Remnants heal up to 1.5 times maximum Life, and there are never more of them than kills leave behind.

    `recovery` is the map's own factor. No film shows whether it lowers a Remnant, so it does here.
    """
    a = rate * seconds
    b = LIFE_REMNANT_ON_KILL * kills
    picked = a if a < b else b
    cap = 1.5 * maximum
    hi = cap if cap > life else life
    nxt = life + LIFE_REMNANT * recovery * picked
    return hi if nxt > hi else nxt


def _pools_run_low(es: float, max_es: float, life: float, max_life: float) -> bool:
    """Shield and Life together are under 45% of full.

    Life above the maximum does not count: with it a player who banks Life never stopped for the shield, ran on without
    one and died more often than without the recovery.
    """
    return es + min(max_life, max(0.0, life)) < 0.45 * (max_es + max_life)


LEECH_DAMAGE_LIMIT = 40_000.0  # "Hits that deal more than 40,000 total damage are treated as though they only dealt 40,000 damage"


class _RunningLeech:
    """Leech after the last hit on a target that died. It lasts a second or until its pool is full, so it bridges the way
    to the next one. Only one instance runs at a time, hence nothing is added while the next hit is less than that away.
    A hit leeches from no more life than the monster had."""

    __slots__ = ("rates", "left", "hit", "runs")

    def __init__(self, stats: BuildStats, use_s: float = 0.0):
        rl = stats.running_leech
        if not rl:
            self.rates = {}
            self.left = {}
            self.hit = min(LEECH_DAMAGE_LIMIT, stats.average_damage)
            self.runs = False
            return
        self.rates = {k: rate for k, (rate, _) in rl.items()}
        between = max(1.0 / max(0.05, stats.speed), use_s / stats.hits_per_use())
        self.left = {k: max(0.0, seconds - between) for k, (_, seconds) in rl.items()}
        self.hit = min(LEECH_DAMAGE_LIMIT, stats.average_damage)
        self.runs = any(self.left.values()) and _official_credit.allowed(
            "leech_outlives_its_target", "after_kill", actor="Leech", action="kill", amount=max(self.rates.values()),
            unit="per_second", source="sim")

    def after(self, key: str, *gaps: float) -> float:
        """Recovery of the `key` pool in the pauses that follow the last hit of a use."""
        if not self.runs:
            return 0.0
        left = self.left.get(key, 0.0)
        if not left:
            return 0.0
        if len(gaps) == 1:
            g = gaps[0]
            return self.rates[key] * (left if left < g else g)
        total = 0.0
        for g in gaps:
            total += left if left < g else g
        return self.rates[key] * total

    def share(self, life: float) -> float:
        """Share of a full leech that a monster with so much life gives.

        Always bounded by monster life while `leech_outlives_its_target/overkill` is unverified,
        decoupled from `self.runs` (`after_kill`) so Official mode never leaks overkill leech.
        """
        if self.hit > 0:
            r = life / self.hit
            return r if r < 1.0 else 1.0
        return 1.0


_DEFAULT_RUNNING_LEECH_AFTER = _RunningLeech.after
_DEFAULT_RUNNING_LEECH_SHARE = _RunningLeech.share


def _constants():
    current = _active_constants.get()
    return load_game_constants() if current is None else current


def _snapshot_constants(func):
    """Keep a consistent game revision through nested fights, rechecking the file between simulations."""
    @wraps(func)
    def run(*args, **kwargs):
        if _active_constants.get() is not None:
            return func(*args, **kwargs)
        token = _active_constants.set(load_game_constants())
        try:
            return func(*args, **kwargs)
        finally:
            _active_constants.reset(token)
    return run


def _monster_accuracy(level: int, fallback: float) -> float:
    """Resolve monster accuracy for `level` from live-extracted `constants.json`."""
    acc_map = _constants().get("monsterAccuracyByLevel") or {}
    val = acc_map.get(str(level))
    return float(val) if val is not None else fallback


@dataclass(frozen=True)
class BossProfile:
    name: str
    hp: float
    hit_interval: float
    base_phys_hit: float
    base_ele_hit: float
    base_chaos_hit: float
    slam_interval: float
    slam_phys: float
    slam_ele: float
    slam_chaos: float
    timeout_seconds: float
    phases: int = 1
    phase_thresholds: tuple[float, ...] = ()
    enemy_accuracy: float = 2114.0
    enemy_level: int = 82
    scripted_post_phase_attack: bool = False
    mobility_uptime_melee: float = 1.0
    mobility_uptime_ranged: float = 1.0
    arena_dot_dps: float = 0.0
    retries_allowed: int = 1
    survivable_heavy_phys: float = 5_000.0
    survivable_heavy_ele: float = 12_000.0
    survivable_heavy_chaos: float = 3_800.0
    script: str = ""  # key of a scripted fight in pinnacle.py. The hit fields above are then unused


def _scripted(key: str) -> BossProfile:
    """Profile of a ladder boss. Its attacks come from the script."""
    s = ash.script(key)
    return BossProfile(
        name=s.name, hp=s.hp, hit_interval=2.0, base_phys_hit=0.0, base_ele_hit=0.0, base_chaos_hit=0.0,
        slam_interval=6.0, slam_phys=0.0, slam_ele=0.0, slam_chaos=0.0, timeout_seconds=300.0,
        phases=1 if s.threshold is None else 2, phase_thresholds=() if s.threshold is None else (s.threshold,),
        enemy_accuracy=_monster_accuracy(s.level, 2114.0), enemy_level=s.level, retries_allowed=s.revives, script=key,
    )


@dataclass(frozen=True)
class MapScenario:
    id: str
    label: str
    weight: float
    route_area: str
    pack_density_mult: float = 1.0
    range_compression: float = 1.0
    monster_speed_mult: float = 1.0
    monster_dmg_mult: float = 1.0
    rare_hp_mult: float = 1.0
    recovery_mult: float = 1.0
    extra_ele_res: float = 0.0
    shock_ground_p: float = 0.0
    ambush_p: float = 0.05
    ground_hazard_p: float = 0.10
    dangerous_for_hc: bool = False


T15_MAP_SCENARIOS: tuple[MapScenario, ...] = (
    MapScenario(
        id="dense_open",
        label="Dense Open Maps",
        weight=0.25,
        route_area="MapHeadland",
        pack_density_mult=1.20,
        range_compression=1.00,
        monster_speed_mult=1.00,
        monster_dmg_mult=1.00,
        rare_hp_mult=1.00,
        recovery_mult=1.00,
        extra_ele_res=0.0,
        shock_ground_p=0.0,
        ambush_p=0.04,
        ground_hazard_p=0.08,
        dangerous_for_hc=False,
    ),
    MapScenario(
        id="tight_corridors",
        label="Tight Corridors & Rooms",
        weight=0.20,
        route_area="MapBloodwood",
        pack_density_mult=1.00,
        range_compression=0.45,
        monster_speed_mult=1.05,
        monster_dmg_mult=1.05,
        rare_hp_mult=1.00,
        recovery_mult=1.00,
        extra_ele_res=0.0,
        shock_ground_p=0.0,
        ambush_p=0.16,
        ground_hazard_p=0.10,
        dangerous_for_hc=True,
    ),
    MapScenario(
        id="fast_aggressive",
        label="Fast Aggressive Monsters",
        weight=0.15,
        route_area="MapSnowfall",
        pack_density_mult=1.05,
        range_compression=0.70,
        monster_speed_mult=1.22,
        monster_dmg_mult=1.08,
        rare_hp_mult=1.00,
        recovery_mult=1.00,
        extra_ele_res=0.0,
        shock_ground_p=0.0,
        ambush_p=0.12,
        ground_hazard_p=0.08,
        dangerous_for_hc=True,
    ),
    MapScenario(
        id="tanky_rares",
        label="Tanky Rares",
        weight=0.15,
        route_area="MapHeadland",
        pack_density_mult=1.00,
        range_compression=0.90,
        monster_speed_mult=1.04,
        monster_dmg_mult=1.05,
        rare_hp_mult=1.55,
        recovery_mult=1.00,
        extra_ele_res=25.0,
        shock_ground_p=0.0,
        ambush_p=0.05,
        ground_hazard_p=0.08,
        dangerous_for_hc=True,
    ),
    MapScenario(
        id="reduced_recovery",
        label="Reduced Recovery Maps",
        weight=0.10,
        route_area="MapSnowfall",
        pack_density_mult=1.00,
        range_compression=0.85,
        monster_speed_mult=1.04,
        monster_dmg_mult=1.05,
        rare_hp_mult=1.10,
        recovery_mult=0.62,
        extra_ele_res=15.0,
        shock_ground_p=0.0,
        ambush_p=0.06,
        ground_hazard_p=0.24,
        dangerous_for_hc=True,
    ),
    MapScenario(
        id="dangerous_mods",
        label="Dangerous Damage Modifiers",
        weight=0.10,
        route_area="MapBloodwood",
        pack_density_mult=1.05,
        range_compression=0.80,
        monster_speed_mult=1.12,
        monster_dmg_mult=1.22,
        rare_hp_mult=1.20,
        recovery_mult=0.90,
        extra_ele_res=20.0,
        shock_ground_p=0.18,
        ambush_p=0.08,
        ground_hazard_p=0.12,
        dangerous_for_hc=True,
    ),
    MapScenario(
        id="ground_hazards",
        label="Ground Effects & Residual Hazards",
        weight=0.05,
        route_area="MapSnowfall",
        pack_density_mult=1.00,
        range_compression=0.85,
        monster_speed_mult=1.04,
        monster_dmg_mult=1.05,
        rare_hp_mult=1.05,
        recovery_mult=0.88,
        extra_ele_res=0.0,
        shock_ground_p=0.12,
        ambush_p=0.06,
        ground_hazard_p=0.48,
        dangerous_for_hc=True,
    ),
)


@dataclass(frozen=True)
class MapProfile:
    name: str
    num_packs: int
    mobs_per_pack: int
    mob_hp: float
    num_rares: int
    rare_hp: float
    distance_between_packs: float  # meters between packs; PoE2 base moveSpeedMod 1.0 = 3.7 m/s
    pack_hit: float  # a physical hit of an ordinary monster
    rare_burst_hit: float  # the largest skill of a rare monster, or the burst of one of its modifiers
    boss_profile: BossProfile


# Ladder bosses start 17 to 19 attacks a minute on 1.0 film, slams included, and one filmed map boss at most 18. With this
# interval the engine's map boss does the same. Four filmed map bosses hit the player 5 times in 185 seconds.
MAP_BOSS_HIT_SECONDS = 4.3


BOSS_PROFILES: dict[str, BossProfile] = {
    "campaign_boss": BossProfile(
        name="Campaign Act Boss",
        hp=120_000.0,
        hit_interval=1.6,
        base_phys_hit=350.0,
        base_ele_hit=450.0,
        base_chaos_hit=120.0,
        slam_interval=7.0,
        slam_phys=900.0,
        slam_ele=1_100.0,
        slam_chaos=250.0,
        timeout_seconds=90.0,
        phases=1,
        enemy_accuracy=800.0,
        enemy_level=45,
        retries_allowed=2,
        survivable_heavy_phys=800.0,
        survivable_heavy_ele=1_000.0,
        survivable_heavy_chaos=250.0,
    ),
    "map_boss_t10": BossProfile(
        name="T10 Waystone Boss",
        hp=950_000.0,
        hit_interval=MAP_BOSS_HIT_SECONDS,
        base_phys_hit=460.0,
        base_ele_hit=740.0,
        base_chaos_hit=200.0,
        slam_interval=6.2,
        slam_phys=1_240.0,
        slam_ele=2_480.0,
        slam_chaos=500.0,
        timeout_seconds=90.0,
        phases=1,
        enemy_accuracy=_monster_accuracy(74, 1580.0),
        enemy_level=74,
        retries_allowed=1,
        survivable_heavy_phys=2_800.0,
        survivable_heavy_ele=5_800.0,
        survivable_heavy_chaos=1_200.0,
    ),
    "map_boss_t15": BossProfile(
        name="T15 Waystone Boss",
        hp=1_800_000.0,
        # Client, 94 map bosses at level 79: the median skill hits for 709, the largest for 1,764 (median) to 4,290 (mean).
        hit_interval=MAP_BOSS_HIT_SECONDS,
        base_phys_hit=640.0,
        base_ele_hit=960.0,
        base_chaos_hit=280.0,
        slam_interval=6.0,
        slam_phys=1_800.0,
        slam_ele=3_400.0,
        slam_chaos=720.0,
        timeout_seconds=90.0,
        phases=2,
        phase_thresholds=(0.50,),
        enemy_accuracy=_monster_accuracy(79, 1893.0),
        enemy_level=79,
        retries_allowed=1,
        survivable_heavy_phys=4_000.0,
        survivable_heavy_ele=8_000.0,
        survivable_heavy_chaos=1_700.0,
    ),
    "pinnacle_boss": BossProfile(
        name="Pinnacle Boss",
        hp=5_040_000.0,
        hit_interval=2.13,
        base_phys_hit=2_600.0,
        base_ele_hit=5_200.0,
        base_chaos_hit=1_800.0,
        slam_interval=6.0,
        slam_phys=6_800.0,
        slam_ele=18_000.0,
        slam_chaos=4_200.0,
        timeout_seconds=120.0,
        phases=2,
        phase_thresholds=(0.55,),
        enemy_accuracy=_monster_accuracy(82, 2114.0),
        enemy_level=82,
        retries_allowed=1,
        survivable_heavy_phys=5_000.0,
        survivable_heavy_ele=12_000.0,
        survivable_heavy_chaos=3_800.0,
    ),
    "pinnacle_arbiter": BossProfile(
        name="The Arbiter of Ash (Lv 82)",
        hp=ash.HP,
        hit_interval=2.15,
        base_phys_hit=ash.SWORD[1].phys,
        base_ele_hit=ash.OPENING[0].fire,
        base_chaos_hit=0.0,
        slam_interval=6.2,
        slam_phys=ash.SWORD[0].phys,
        slam_ele=ash.OPENING[2].fire,
        slam_chaos=0.0,
        timeout_seconds=300.0,
        phases=2,
        phase_thresholds=(ash.THRESHOLD,),
        enemy_accuracy=_monster_accuracy(82, 2114.0),
        enemy_level=ash.LEVEL,
        scripted_post_phase_attack=True,
        script="ash",
        retries_allowed=ash.REVIVES,
        survivable_heavy_phys=5_000.0,
        survivable_heavy_ele=15_500.0,
        survivable_heavy_chaos=3_800.0,
    ),
    "ladder_hask": _scripted("hask"),
    "ladder_sevira": _scripted("sevira"),
    "ladder_xesht": _scripted("xesht"),
    "ladder_divinity": _scripted("divinity"),
}

# The boss ladder, easiest first. The order is how often 257 saved builds won on the first try (docs/research/
# boss-ladder.md). Every rung is fought and reported on its own.
PINNACLE_SUITE_KEYS: tuple[str, ...] = (
    "ladder_hask",
    "ladder_sevira",
    "ladder_xesht",
    "ladder_divinity",
    "pinnacle_arbiter",
)


@dataclass(frozen=True)
class Minimum:
    """What a build of one budget must beat to qualify. Harder rungs and maps show how far it can go."""
    rungs: int
    maps: tuple[str, ...]


# Budgets without an entry fight the single map and boss of their own tier (`TIER_SIM_BENCHMARKS`).
QUALIFYING_MINIMUM: dict[str, Minimum] = {
    "mid": Minimum(1, ("basic", "standard")),
    "mid_game": Minimum(1, ("basic", "standard")),
    "endgame": Minimum(2, ("basic", "standard", "juiced")),
    "endgame_ssf": Minimum(2, ("basic", "standard", "juiced")),
}
# Map difficulty, easiest first. "Full" lacks rare monster modifiers and second bosses, so it is a lower bound.
MAP_LADDER: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("semi", ("basic", "standard")), ("juiced", ("juiced",)), ("full", ("heavy", "stress")))
MAP_PASS_DEATHLESS, MAP_PASS_COMPLETION = 0.975, 0.95
LADDER_PASS_FIRST_ATTEMPT = 0.88
# No boss has a real time limit. Past five minutes a kill is not worth reporting.
LADDER_TIMEOUT_SECONDS = 300.0
# Mean damage needed per boss in the four-boss suite of v3.8. Kill times count relative to it, so a slow
# kill of a long fight is not worth less than a fast kill of a short one at the same damage.
LADDER_REFERENCE_DAMAGE = 7_350_000.0

# Monsters of 148 maps in the client, weighted by their packs. Rarity adds life and no damage.
MONSTER_SPEED, MONSTER_NOTICES, MONSTER_REACH = 3.2, 10.5, 1.5  # metres per second, and metres
MELEE_SHARE, PHYSICAL_SHARE, ELEMENTAL_SHARE = 0.64, 0.85, 0.13  # of the monsters, of their skills
_RANGED_SHARE = 1.0 - MELEE_SHARE
ELEMENTAL_HIT = 1.84  # against a physical one at level 79
MAGIC_LIFE = 2.48
# One attack takes 1.56 seconds. How long monsters wait in between is not in the client, a fifth is an assumption.
MONSTER_ATTACKS = 0.8 / 1.56

MAP_PROFILES: dict[str, MapProfile] = {
    "waystone_t1": MapProfile(
        name="T1 Early Waystone",
        num_packs=35,
        mobs_per_pack=7,
        mob_hp=8_500.0,
        num_rares=3,
        rare_hp=75_000.0,
        distance_between_packs=13.0,
        pack_hit=235.0,
        rare_burst_hit=800.0,
        boss_profile=BossProfile(
            name="T1 Map Boss",
            hp=320_000.0,
            hit_interval=MAP_BOSS_HIT_SECONDS,
            base_phys_hit=360.0,
            base_ele_hit=560.0,
            base_chaos_hit=160.0,
            slam_interval=6.5,
            slam_phys=960.0,
            slam_ele=1_800.0,
            slam_chaos=360.0,
            timeout_seconds=90.0,
            phases=1,
            enemy_accuracy=_monster_accuracy(65, 1114.0),
            enemy_level=65,
        ),
    ),
    "waystone_t10": MapProfile(
        name="T10 Mid Waystone",
        num_packs=45,
        mobs_per_pack=8,
        mob_hp=19_500.0,
        num_rares=4,
        rare_hp=175_000.0,
        distance_between_packs=13.0,
        pack_hit=340.0,
        rare_burst_hit=1_050.0,
        boss_profile=BOSS_PROFILES["map_boss_t10"],
    ),
    "waystone_t15": MapProfile(
        name="T15 Waystone",
        num_packs=50,
        mobs_per_pack=8,
        mob_hp=29_000.0,
        num_rares=5,
        rare_hp=260_000.0,
        distance_between_packs=13.0,
        pack_hit=415.0,
        rare_burst_hit=1_300.0,
        boss_profile=BOSS_PROFILES["map_boss_t15"],
    ),
    "waystone_t15_juiced": MapProfile(
        name="Juiced T15 Waystone",
        num_packs=55,
        mobs_per_pack=9,
        mob_hp=38_000.0,
        num_rares=6,
        rare_hp=340_000.0,
        distance_between_packs=13.0,
        pack_hit=510.0,
        rare_burst_hit=1_570.0,
        boss_profile=BOSS_PROFILES["map_boss_t15"],
    ),
}


@dataclass
class HardcoreStressReport:
    passed: bool
    margin_score: float             # 0..100 defensive margin under deterministic worst-case stress
    worst_remaining_pool_pct: float
    failed_checks: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class BossSimReport:
    encounter_name: str
    runs: int
    kill_rate: float           # 0..1 (including permitted encounter retries)
    survival_rate: float       # 0..1 (deathless runs / total runs)
    avg_ttk_seconds: float     # successful kill time (never polluted by 120s failed timeouts unless 0 kills)
    realized_dps: float
    mana_uptime: float         # 0..1
    one_shot_deaths: int
    attrition_deaths: int
    boss_score: float
    kill_ttk_seconds: float = 0.0
    first_attempt_rate: float = 0.0
    deathless_rate: float = 0.0
    kills_per_hour: float = 0.0
    per_encounter: dict[str, dict[str, Any]] = field(default_factory=dict)
    elapsed_combat_seconds: float = 0.0
    damage_required: float = 0.0
    kill_efficiency: float | None = None  # mean over the ladder

    def __post_init__(self) -> None:
        if self.kill_ttk_seconds <= 0.0:
            self.kill_ttk_seconds = self.avg_ttk_seconds
        if self.deathless_rate == 0.0 and self.survival_rate > 0.0 and self.kill_rate > 0.0:
            self.deathless_rate = self.survival_rate


@dataclass(frozen=True)
class PackClearOption:
    """Candidate clearing mode for white/magic T15 packs (`best(main, partner_standalone, combo)`)."""

    mode: str  # "main" | "partner" | "combo"
    gem: GemInfo | None
    stats: BuildStats
    combo_rotation_mult: float = 1.0
    geometry: Any | None = None
    label: str = ""
    action_delay_s: float = 0.0
    partner_geometry: Any | None = None
    partner_hit_share: float = 0.0
    shatter_group_index: int = 0

    def eligible_for_clear(self) -> bool:
        if (_rotation_optimizer.requires_wall_shatter(self.gem, self.geometry)
                or _rotation_optimizer.requires_crystal_break(self.gem)):
            return self.mode == "combo" and self.shatter_group_index > 1
        if (_rotation_optimizer.is_pure_multi_ailment_consumer(self.gem, self.stats)
                or _rotation_optimizer.is_living_bomb_skill(self.gem)):
            return float(self.combo_rotation_mult or 0.0) > 0.0
        return True


@dataclass
class MapSimReport:
    map_name: str
    runs: int
    completion_rate: float     # 0..1
    survival_rate: float       # 0..1 (strictly 0-death runs)
    avg_clear_seconds: float
    maps_per_hour: float
    pack_clear_seconds: float
    travel_seconds: float
    boss_seconds: float
    coverage_factor: float
    map_score: float
    completed_maps_per_elapsed_hour: float | None = None
    boss_defeat_seconds: float | None = None
    last_required_rare_seconds: float | None = None
    objective_seconds: float | None = None
    full_route_seconds: float | None = None
    effective_enemy_level: int | None = None
    effective_enemy_accuracy: float | None = None
    effective_evade_prob: float | None = None
    mana_starved_contacts: int = 0
    route_id: str | None = None
    stop_at_objective: bool = False
    deathless_rate: float = 0.0
    xp_efficiency_factor: float = 1.0
    per_scenario: dict[str, dict[str, Any]] = field(default_factory=dict)
    all_hc_scenarios_passed: bool = True
    required_deathless_rate: float | None = None  # in the maps that decide qualification
    first_failure_counts: dict[str, int] = field(default_factory=dict)
    elapsed_seconds: float = 0.0
    selected_pack_mode: str = ""
    selected_pack_skill: str = ""

    def __post_init__(self) -> None:
        if self.deathless_rate == 0.0 and self.survival_rate > 0.0 and self.completion_rate > 0.0:
            self.deathless_rate = self.survival_rate


@dataclass
class SimSuiteReport:
    pinnacle_boss: BossSimReport
    t15_map: MapSimReport
    combined_sim_score: float
    bosser_sim_score: float
    mapper_sim_score: float
    tank_sim_score: float
    notes: list[str] = field(default_factory=list)
    hc_stress: HardcoreStressReport | None = None
    sim_version: str = SIM_VERSION

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "sim_version": self.sim_version,
            "pinnacle_boss": {
                "encounter": self.pinnacle_boss.encounter_name,
                "kill_rate": self.pinnacle_boss.kill_rate,
                "first_attempt_rate": self.pinnacle_boss.first_attempt_rate,
                "deathless_rate": self.pinnacle_boss.deathless_rate,
                "survival_rate": self.pinnacle_boss.survival_rate,
                "avg_ttk_s": self.pinnacle_boss.avg_ttk_seconds,
                "kill_ttk_s": self.pinnacle_boss.kill_ttk_seconds,
                "kills_per_hour": self.pinnacle_boss.kills_per_hour,
                "realized_dps": self.pinnacle_boss.realized_dps,
                "mana_uptime": self.pinnacle_boss.mana_uptime,
                "one_shot_deaths": self.pinnacle_boss.one_shot_deaths,
                "attrition_deaths": self.pinnacle_boss.attrition_deaths,
                "boss_score": self.pinnacle_boss.boss_score,
                "per_encounter": self.pinnacle_boss.per_encounter,
            },
            "t15_map": {
                "map": self.t15_map.map_name,
                "completion_rate": self.t15_map.completion_rate,
                "survival_rate": self.t15_map.survival_rate,
                "deathless_rate": self.t15_map.deathless_rate,
                "xp_efficiency_factor": self.t15_map.xp_efficiency_factor,
                "avg_clear_s": self.t15_map.avg_clear_seconds,
                "maps_per_hour": self.t15_map.maps_per_hour,
                "completed_maps_per_elapsed_hour": self.t15_map.completed_maps_per_elapsed_hour,
                "coverage_factor": self.t15_map.coverage_factor,
                "map_score": self.t15_map.map_score,
                "all_hc_scenarios_passed": self.t15_map.all_hc_scenarios_passed,
                "first_failure_counts": self.t15_map.first_failure_counts,
                "mana_starved_contacts": self.t15_map.mana_starved_contacts,
                "per_scenario": self.t15_map.per_scenario,
            },
            "combined_sim_score": self.combined_sim_score,
            "bosser_sim_score": self.bosser_sim_score,
            "mapper_sim_score": self.mapper_sim_score,
            "tank_sim_score": self.tank_sim_score,
            "notes": self.notes,
        }
        if self.hc_stress is not None:
            out["hc_stress"] = {
                "passed": self.hc_stress.passed,
                "margin_score": self.hc_stress.margin_score,
                "worst_remaining_pool_pct": self.hc_stress.worst_remaining_pool_pct,
                "failed_checks": list(self.hc_stress.failed_checks),
                "details": dict(self.hc_stress.details),
            }
        return out


RECENTLY_SECONDS = 4.0


class _HitRecently:
    """Evasion, Deflection and damage taken before and after a hit. "Recently" is four seconds (client keyword).

    Path of Building shows a character that nobody has hit. Hyrri's Ire doubles its Evasion only in that state.
    """

    __slots__ = ("calm", "hit", "until")

    def __init__(self, stats: BuildStats, evade_p: float, deflect_p: float):
        self.calm = evade_p, deflect_p, 1.0
        share = max(0.0, stats.evasion_after_hit)
        cap = min(1.0, max(0.0, float(_constants().get("evadeChanceCap", 95.0)) / 100.0))
        if share != 1.0 and 0.0 < evade_p < cap:
            # evade_p = cap * evasion / (evasion + 4 * accuracy), so the accuracy follows from the shown chance.
            evade_p = cap * share / (share + cap / evade_p - 1.0)
        after = stats.deflect_after_hit
        self.hit = evade_p, deflect_p if after is None else max(0.0, after / 100.0), stats.damage_taken_after_hit
        self.until = -math.inf

    def at(self, now: float) -> tuple[float, float, float]:
        """Chance to evade, chance to deflect and share of the damage taken for a hit at this time."""
        return self.hit if now < self.until else self.calm

    def landed(self, now: float) -> None:
        self.until = now + RECENTLY_SECONDS


def _additional_deflect_chance(stats: BuildStats) -> float:
    """Only roll Deflection that PoB has not applied to MaximumHitTaken.

    CalcDefence already includes guaranteed Deflection in
    AfterReductionTakenHitMulti for every damage type. Lucky rolls can
    exceed the ordinary rating cap, so use the final PoB chance directly.
    """
    return max(0.0, stats.deflect_chance / 100.0) if stats.deflect_chance < 100 else 0.0


# Flask charges for a kill at base monster Power 1. The client gives half the monster's Power for a normal kill, its
# whole Power for a magic one and twice its Power for rares and uniques. Magic counts Power twice, rare five times,
# and a unique always has 20. The registry rule `recovery_flask_charge_income` holds the sources.
FLASK_CHARGES = {"normal": 0.5, "magic": 2.0, "rare": 10.0, "unique": 40.0}


@dataclass(frozen=True)
class RecoveryFlask:
    capacity: float
    cost: float
    duration: float
    amount: float
    gain: float
    instant: float = 0.
    regen: float = 0.  # verified charges per second from belts and passives (excludes Alchemist's Boon)
    lasts: bool = False  # keeps recovering after the resource is full
    alchemists_boon_regen: float = 0.  # gem-scaled Alchemist's Boon charges/s (gated by alchemists_boon_passive_charge_income)

    def fraction(self, seconds):
        if seconds <= 0.0:
            return self.instant
        r = seconds / self.duration
        if r > 1.0:
            r = 1.0
        return self.instant + (1 - self.instant) * r


def _recovery_flask(stats, kind):
    data = getattr(stats, "recovery_flasks", None)
    if data is None:
        # Old snapshots predate item witnesses. Preserve the old unrolled
        # quality-only estimate. A witnessed empty slot must stay empty.
        return RecoveryFlask(75, 10, 3, 1104 if kind == "life" else 372, 1)
    row = data.get(kind) or {}
    amount = row.get("amount", 0)
    if (not amount or row.get("unique") or row.get("cost", 0) <= 0
            or (kind == "life" and stats.no_life_flask_recovery)
            or (kind == "mana" and (stats.blood_magic or stats.has_infernal_flame))):
        return RecoveryFlask(0, math.inf, 3, 0, 0)
    boon_regen = max(0.0, float(row.get("alchemistsBoonRegen", data.get("alchemistsBoonRegen", 0.0)) or 0.0))
    return RecoveryFlask(row["capacity"], row["cost"], max(.01, row["duration"]), amount,
                         row["gain"], min(1., row.get("instant", 0) / amount), max(0., row.get("regen", 0)),
                         bool(row.get("lasts")), boon_regen)


# Since 0.4.0 bosses take reduced damage once they turn on the player, and the reduction fades. GGG gave no numbers. On 1.0
# film, first uses against three bosses fit a seventh of the damage at first contact and all of it after four seconds.
FRESH_BOSS_DAMAGE = 0.14
FRESH_BOSS_SECONDS = 4.25


def _fresh_boss(seconds: float) -> float:
    """Share of the damage a boss takes this long after the fight began."""
    if seconds >= FRESH_BOSS_SECONDS:
        return 1.0
    return FRESH_BOSS_DAMAGE + (1.0 - FRESH_BOSS_DAMAGE) * seconds / FRESH_BOSS_SECONDS


_DEFAULT_FRESH_BOSS = _fresh_boss


def _life_payment(stats: BuildStats, every_use: bool = False) -> tuple[float, float]:
    """First use and sustained drain. A burst pays once, not per strike."""
    first = max(0.0, stats.life_cost) + (max(0.0, stats.mana_cost) if stats.blood_magic else 0.0)
    return first, stats.effective_life_drain_per_sec(max(0.2, stats.speed), every_use)


def _mitigated_damage(
    raw_dmg: float,
    max_hit_taken: float,
    pool: float,
    armour: float = 0.0,
    is_phys: bool = False,
    is_ele: bool = False,
    armour_applies_to_ele_pct: float = 0.0,
    ele_res: float = 75.0,
) -> float:
    """Convert raw incoming hit to effective pool damage using PoB2's Max Hit Taken and PoE2's exact concave Armour curve.

    Calibrated to equal `pool` when `raw_dmg == max_hit_taken`, while faithfully preserving
    PoE2's concave Armour formula `A / (A + 10 * raw)` (stronger on small hits, dropping off
    on big slams > `max_hit_taken`) and optional `ArmourAppliesToElemental` mitigation.
    """
    return _prepare_mitigation(
        max_hit_taken, pool, armour, is_phys, is_ele, armour_applies_to_ele_pct, ele_res,
    )(raw_dmg)


def _prepare_mitigation(
    max_hit_taken: float,
    pool: float,
    armour: float = 0.0,
    is_phys: bool = False,
    is_ele: bool = False,
    armour_applies_to_ele_pct: float = 0.0,
    ele_res: float = 75.0,
):
    """Calibrate once per defence snapshot. Only the raw-hit curve varies per hit."""
    if max_hit_taken <= 1.0:
        return lambda raw: 0.0 if raw <= 0 else pool * 2.0
    if armour <= 0 or not (is_phys or (is_ele and armour_applies_to_ele_pct > 0)):
        return lambda raw: 0.0 if raw <= 0 else (raw / max_hit_taken) * pool
    gc = _constants()
    armour_ratio = max(1.0, float(gc.get("armourRatio", 10.0)))
    max_pdr = min(1.0, max(0.0, float(gc.get("maxPlayerPDR", 90.0)) / 100.0))
    if is_phys:
        res_mult = 1.0
    else:
        armour *= armour_applies_to_ele_pct / 100.0
        res_mult = max(0.05, 1.0 - min(90.0, ele_res) / 100.0)
    # Keep resistance multiplication last for identical rounding to the single-hit formula.
    pdr_mh = min(max_pdr, armour / (armour + armour_ratio * max_hit_taken * res_mult))
    other_mult = pool / max(1.0, max_hit_taken * (1.0 - pdr_mh))

    def mitigate(raw):
        if raw <= 0:
            return 0.0
        pdr = armour / (armour + armour_ratio * raw * res_mult)
        return raw * (1.0 - (pdr if pdr < max_pdr else max_pdr)) * other_mult

    return mitigate


_DEFAULT_PREPARE_MITIGATION = _prepare_mitigation


def _evasion_avoid_prob(
    evasion: float,
    enemy_accuracy: float | None = None,
    pob_evade_chance: float = 0.0,
) -> float:
    """Compute PoE2 evasion chance using live `evadeChanceCap` and `monsterAccuracyByLevel`."""
    gc = _constants()
    evade_cap = min(1.0, max(0.0, float(gc.get("evadeChanceCap", 95.0)) / 100.0))
    if pob_evade_chance > 0.0:
        return min(evade_cap, max(0.0, pob_evade_chance / 100.0))
    if evasion <= 0:
        return 0.0
    acc = float(enemy_accuracy) if enemy_accuracy is not None else _monster_accuracy(82, 2114.0)
    return min(evade_cap, evade_cap * evasion / (evasion + 4.0 * max(1.0, acc)))


def _level_aware_evasion_avoid_prob(
    stats: BuildStats,
    effective_level: int,
    accuracy_base: float | None = None,
    pob_evade_enemy_level: int | None = None,
) -> float:
    """Compute PoB2-exact evasion chance against `effective_level` without letting a cached Lv 79/82 evade % mask it."""
    ks_low = {str(k).lower() for k in (getattr(stats, "allocated_keystones", None) or ())}
    if "unwavering stance" in ks_low:
        return 0.0
    gc = _constants()
    evade_cap = min(1.0, max(0.0, float(gc.get("evadeChanceCap", 95.0)) / 100.0))
    if pob_evade_enemy_level is not None and int(pob_evade_enemy_level) == int(effective_level) and stats.evade_chance > 0.0:
        return min(evade_cap, max(0.0, float(stats.evade_chance) / 100.0))
    evasion = max(0.0, float(stats.evasion or 0.0))
    if evasion <= 0.0:
        return 0.0
    base_acc = (
        float(accuracy_base)
        if accuracy_base is not None
        else _monster_accuracy(int(effective_level), 1893.0)
    )
    buffs_low = {str(b).lower() for b in (stats.active_buffs or ())}
    if bool(getattr(stats, "can_blind", False)) or "blind" in buffs_low:
        base_acc = float(math.floor(base_acc * 0.80))
    # PoB2 CalcDefence.lua:45 monsterHitChance(evasion, accuracy)
    raw_hit_pct = (1.0 - (evade_cap * evasion) / (evasion + 4.0 * max(1.0, base_acc))) * 100.0
    hit_pct = max(5, min(100, round(raw_hit_pct)))
    return min(evade_cap, max(0.0, (100.0 - float(hit_pct)) / 100.0))


def _effective_block_probs(stats: BuildStats) -> tuple[float, float, float]:
    """Return (attack_block_p, spell_block_p, dmg_taken_on_block_frac) using live `baseBlockCap`.

    Default Block cap is `baseBlockCap` (50% in PoE2 0.5); only builds exceeding it
    (e.g. Turtle Charm / unique) can reach up to 75%, with Turtle Charm applying 20% damage taken on block.
    """
    gc = _constants()
    base_block_cap_pct = float(gc.get("baseBlockCap", 50.0))
    base_block_cap = min(1.0, max(0.0, base_block_cap_pct / 100.0))
    overcap_max = max(base_block_cap, 0.75)
    raw_atk = max(0.0, float(stats.block_chance or 0.0))
    raw_spell = max(0.0, float(getattr(stats, "spell_block_chance", 0.0) or 0.0))
    atk_cap = overcap_max if raw_atk > base_block_cap_pct else base_block_cap
    spell_cap = overcap_max if raw_spell > base_block_cap_pct else base_block_cap
    atk_p = min(atk_cap, raw_atk / 100.0)
    spell_p = min(spell_cap, raw_spell / 100.0) if raw_spell > 0.0 else atk_p
    dmg_taken_on_block = min(1.0, max(0.0, float(getattr(stats, "damage_taken_on_block", 0.0) or 0.0) / 100.0))
    if dmg_taken_on_block <= 0.0 and any(
        "turtle charm" in str(n).lower() for n in (getattr(stats, "allocated_asc_notables", None) or [])
    ):
        dmg_taken_on_block = 0.20
    return atk_p, spell_p, dmg_taken_on_block


def _effective_max_life(stats: BuildStats) -> float:
    """Use unreserved Life when PoB2 reports a positive reservation-reduced pool (e.g. Beidat's Will)."""
    raw_life = float(stats.life)
    lu = float(getattr(stats, "life_unreserved", 0.0) or 0.0)
    if 0.0 < lu <= raw_life:
        return max(1.0, lu)
    return max(1.0, raw_life)


def _chaos_hit_pool(stats: BuildStats, pool: float) -> float:
    """PoB ChaosMaximumHitTaken already prices ES at its reduced chaos capacity.

    Undo that scale when deriving post-resistance damage. The actual extra ES
    loss still happens in _apply_hit_damage, including spillover to life.
    """
    if stats.chaos_max_hit <= 1 or getattr(stats, "chaos_not_double_es_damage", False):
        return pool
    mult = max(1.0, float(_constants().get("chaosEsDamageMult", 2.0)))
    return pool - max(0.0, stats.energy_shield) * (1.0 - 1.0 / mult)


def _apply_hit_damage(
    dmg_val: float,
    cur_es: float,
    cur_mana: float,
    cur_life: float,
    mom_frac: float = 0.0,
    is_chaos: bool = False,
    chaos_immune: bool = False,
    eternal_life: bool = False,
    chaos_not_double_es_damage: bool = False,
    _chaos_es_mult: float | None = None,
) -> tuple[float, float, float, float]:
    """Apply post-mitigation hit damage to ES -> Mana (MoM) -> Life.

    Chaos damage removes `chaosEsDamageMult`x as much Energy Shield (2x in PoE2 0.5)
    unless the character is Chaos Immune (CI).
    """
    if dmg_val <= 0.0 or (is_chaos and chaos_immune):
        return cur_es, cur_mana, cur_life, 0.0
    if cur_es > 0.0:
        if is_chaos and not chaos_not_double_es_damage:
            if _chaos_es_mult is None:
                _m = float(_constants().get("chaosEsDamageMult", 2.0))
                chaos_es_mult = _m if _m > 1.0 else 1.0
            else:
                chaos_es_mult = _chaos_es_mult
            scaled = dmg_val * chaos_es_mult
            es_loss = cur_es if cur_es < scaled else scaled
            cur_es -= es_loss
            rem = dmg_val - es_loss / chaos_es_mult
            if rem < 0.0:
                rem = 0.0
        else:
            es_loss = cur_es if cur_es < dmg_val else dmg_val
            cur_es -= es_loss
            rem = dmg_val - es_loss
            if rem < 0.0:
                rem = 0.0
    else:
        rem = dmg_val
    if rem <= 0.0:
        return cur_es, cur_mana, cur_life, 0.0
    if mom_frac > 0.0 and cur_mana > 0.0:
        m_req = rem * mom_frac
        mana_abs = cur_mana if cur_mana < m_req else m_req
        cur_mana -= mana_abs
        rem -= mana_abs
    if rem > 0.0 and not (eternal_life and cur_es > 0.0):
        cur_life -= rem
        return cur_es, cur_mana, cur_life, rem
    return cur_es, cur_mana, cur_life, 0.0


_DEFAULT_APPLY_HIT_DAMAGE = _apply_hit_damage


def _corrupted_blood(life: float, max_life: float, lost: float, debuff: float, inflicted: float) -> tuple[float, float]:
    """Client keyword: a loss of Life takes the same amount once more and uses that much of the debuff up.

    The debuff holds at most half the maximum Life. Damage over time and recovery above the maximum also remove it, which
    is left out.
    """
    pos_lost = lost if lost > 0.0 else 0.0
    extra = debuff if debuff < pos_lost else pos_lost
    half = max_life / 2
    nxt = debuff - extra + inflicted
    return life - extra, (half if half < nxt else nxt)


@lru_cache(maxsize=1024)
def _pack_intersection(waves, segments, front, near, placement, center_x=4.5, center_y=0.):
    """Equal-area quadrature over the standard 3.2 m pack, 4.5 m ahead.

    One sample can intersect multiple cells but counts once. The forward
    half-disc and all-around proximity region approximate wall direction.
    """
    hits = 0
    for i in range(512):
        r = 3.2 * math.sqrt((i + .5) / 512)
        angle = i * 2.399963229728653
        x, y = center_x + r * math.cos(angle), center_y + r * math.sin(angle)
        if waves:
            hits += any((x - cx)**2 + y*y <= rad*rad for cx, rad in waves)
        else:
            hits += any((x - placement - cx)**2 + (y - cy)**2 <=
                        (front if x >= placement + cx else near)**2 for cx, cy, _ in segments)
    return hits / 512


def _pack_option_coverage(opt):
    primary = _skill_coverage_factor(opt.gem, opt.stats.area_of_effect_mod, opt.stats, opt.geometry)
    if opt.mode != "combo" or not opt.partner_geometry or not 0 < opt.partner_hit_share < 1:
        return primary
    # Allocate existing damage between footprints. Never apply the entire
    # paid rotation to every enemy touched by either constituent.
    partner = _skill_coverage_factor(None, opt.partner_geometry.aoe_mod, None, opt.partner_geometry)
    return primary + opt.partner_hit_share * (partner - primary)


def _clip_cold_params(stats: BuildStats) -> tuple[float, float]:
    """Return `(window_s, clip_cycle_s)` for `_cold_clip` (4s Rapid Clip vs 8s Fresh Clip, plus full-clip firing time)."""
    parts = getattr(stats, "clip_parts", None) or ()
    wins = [float(w) for w, _ in parts if float(w) > 0.0]
    window = min(wins) if wins else 8.0
    rate = float(getattr(stats, "firing_rate", 0.0) or 0.0)
    raw_size = max(0.0, float(getattr(stats, "bolt_count", 0.0) or 0.0))
    eff_size = float(getattr(stats, "effective_bolt_count", 0.0) or 0.0)
    if eff_size <= 0.0 and raw_size > 0.0:
        no_consume = min(99.0, max(0.0, float(getattr(stats, "chance_to_not_consume_ammo", 0.0) or 0.0)))
        eff_size = raw_size / max(0.01, 1.0 - no_consume / 100.0)
    cycle_s = (eff_size / rate) if (eff_size > 0.0 and rate > 0.0) else 0.0
    return window, cycle_s


def _cold_clip(
    seconds: float,
    gap: float,
    bonus: float,
    window: float = 0.0,
    clip_cycle_s: float = 0.0,
) -> float:
    """Fight time when only bolts fired lately were reloaded lately, respecting 4s Rapid Clip vs 8s Fresh Clip expiry."""
    if bonus <= 0.0 or seconds <= 0.0 or gap <= 0.0:
        return seconds
    full = seconds * (1.0 + bonus)
    b = gap - full
    t_share = (math.sqrt(b * b + 4.0 * (1.0 + bonus) * full * gap) - b) / (2.0 * (1.0 + bonus))
    if window <= 0.0:
        return t_share
    if clip_cycle_s > 0.0:
        t_cold = full if full <= clip_cycle_s else clip_cycle_s + (full - clip_cycle_s) / (1.0 + bonus)
    else:
        t_cold = full
    if t_cold <= t_share:
        return t_share
    carry = 1.0 - gap / window
    if carry <= 0.0:
        return t_cold
    return carry * t_share + (1.0 - carry) * t_cold


def _clip_head_start_allowed() -> bool:
    return bool(_official_credit.allowed(
        "clip_support_firing_share",
        "opening_reload",
        actor="Crossbow Clip",
        action="boss_start",
        source="sim",
    ))


class _ClipClock:
    """Fires and reloads one clip after the other, for supports that count the bolts reloaded in the last seconds.

    Official mode starts cold (`reloads = []`) rather than crediting an unverified pre-fight full-clip reload
    (`clip_support_firing_share`), accounts for `ChanceToNotConsumeAmmo` (`EffectiveBoltCount`) so reload frequency
    never inflates `more / steady > 1.0`, and prunes reload history by window time rather than `[-12:]`.
    """

    HEAD_START = 1.0
    __slots__ = (
        "size", "ammo", "rate", "reload", "parts", "_parts_scaled",
        "steady", "firing_share", "consume_factor", "head_start", "_max_window",
        "_half_size", "time", "reloading", "reloads",
    )

    def __init__(self, stats: BuildStats, *, head_start: bool | None = None) -> None:
        raw_size = max(1.0, float(stats.bolt_count))
        eff_size = float(getattr(stats, "effective_bolt_count", 0.0) or 0.0)
        if eff_size < raw_size:
            no_consume = min(99.0, max(0.0, float(getattr(stats, "chance_to_not_consume_ammo", 0.0) or 0.0)))
            eff_size = raw_size / max(0.01, 1.0 - no_consume / 100.0) if no_consume > 0.0 else raw_size
        self.size = self.ammo = raw_size
        self._half_size = 0.5 * raw_size
        self.consume_factor = raw_size / eff_size
        self.rate, self.reload = stats.firing_rate, stats.effective_reload_time or stats.reload_time
        self.parts = stats.clip_parts
        self._parts_scaled = tuple((window, percent / 100.0) for window, percent in stats.clip_parts)
        self._max_window = max((float(w) for w, _ in self._parts_scaled), default=8.0)
        self.steady = 1.0 + stats.clip_bonus
        self.firing_share = eff_size / self.rate / (eff_size / self.rate + self.reload)
        self.head_start = _clip_head_start_allowed() if head_start is None else bool(head_start)
        self.time, self.reloading = 0.0, 0.0
        self.reloads = [(-self.HEAD_START, self.size)] if self.head_start else []

    @classmethod
    def of(cls, stats: BuildStats) -> _ClipClock | None:
        return cls(stats) if stats.clip_bonus > 0 and stats.clip_parts and stats.firing_rate > 0 else None

    def advance(self, dt: float, firing: float) -> float:
        """Damage in this step relative to steady fire. `firing` is the share of the step in which the player shoots."""
        total = 0.0
        step_dt = dt / 4.0
        time = self.time
        reloading = self.reloading
        ammo = self.ammo
        size = self.size
        half_size = self._half_size
        reload_t = self.reload
        reloads = self.reloads
        parts_scaled = self._parts_scaled
        max_window = self._max_window
        steady = self.steady
        firing_share = self.firing_share
        ammo_drain = self.rate * step_dt * firing * self.consume_factor if firing > 0.0 else 0.0
        for _ in range(4):
            time += step_dt
            if reloading > 0.0:
                reloading -= step_dt
                if reloading <= 0.0:
                    reloads.append((time, size - ammo))
                    ammo = size
                continue
            if firing <= 0.0:
                if ammo < half_size:  # a pause is used to reload
                    reloading = reload_t
                continue
            more = 1.0
            for window, pct_scale in parts_scaled:
                s = 0.0
                for at, n in reloads:
                    if time - at < window:
                        s += n
                more *= 1.0 + pct_scale * s
            total += more / steady / firing_share / 4.0
            ammo -= ammo_drain
            if ammo <= 0.0:
                ammo, reloading = 0.0, reload_t
        if reloads:
            reloads = [item for item in reloads if time - item[0] < max_window]
            if len(reloads) > 64:
                reloads = reloads[-64:]
        self.reloads = reloads
        self.time = time
        self.reloading = reloading
        self.ammo = ammo
        return total


# One release holds the whole damage of these skills. Client texts: "charge ... before releasing" or "release to". A dodge
# roll cancels skills, and Plasma Blast "cannot be fired at all unless fully charged", so it starts again. Nothing says
# yet what the others do with a charge that a roll interrupts. Losing half of it is the middle: 0 to 1.3 points either way.
CHARGED_SKILLS = frozenset({"Flameblast", "Snipe", "Plasma Blast", "Perfect Strike", "Supercharged Slam",
                            "Detonating Arrow", "Worldcutter", "Crushing Earth", "Perfect Squall", "Gathering Storm"})
CHARGE_LOST = {"Plasma Blast": 1.0}
CHARGE_LOST_ELSEWHERE = 0.5
_STAGED_RELEASE_DIVISORS: dict[str, float] = {
    "Flameblast": 10.0,
    "Supercharged Slam": 3.0,
    "Detonating Arrow": 4.0,
    "Worldcutter": 3.0,
    "Crushing Earth": 4.0,
}


def _mean_smaller(limit: int, uses: int, chance: float) -> float:
    """Mean of the smaller of `limit` and the number of successes in so many tries."""
    if chance >= 1.0:
        return float(min(limit, uses))
    p, missing = (1.0 - chance) ** uses, 0.0
    for n in range(min(limit, uses + 1)):
        missing += (limit - n) * p
        p *= (uses - n) / (n + 1) * chance / (1.0 - chance)
    return limit - missing


def _uses_per_second(gem: GemInfo | None, stats: BuildStats) -> float:
    """Staged channel-release skills list stage-tick speed, while only the release hits."""
    div = _STAGED_RELEASE_DIVISORS.get(getattr(gem, "name", ""), 1.0)
    return stats.release_speed or stats.speed / div


class _UseClock:
    """Counts the uses of a skill in a boss fight, for damage that does not flow evenly.

    Ignite, Poison and Bleeding start when the first use lands and burn on while the player dodges. The strongest of those
    from the last seconds count, so they grow with the number of uses. Nothing hurts an immune boss, and what burns runs
    out meanwhile. A charged skill deals its Hit when it is released.
    """

    __slots__ = (
        "rate", "crit", "bonus", "lost", "dt", "ailments",
        "chance", "limit", "steps", "each", "many", "ordinary", "rolls",
        "_mean", "_rate_dt", "_crit_hit", "_rolls_denom",
        "rng", "_rand", "part", "total", "critical", "now",
        "_recent_new", "_recent_crit", "_ring_idx",
    )

    def __init__(self, gem: GemInfo | None, stats: BuildStats, ailments: float, charged: bool, dt: float) -> None:
        self.rate = max(0.005, _uses_per_second(gem, stats))
        self.crit, self.bonus = min(1.0, max(0.0, stats.crit_chance / 100.0)), max(1.0, stats.crit_multiplier) - 1.0
        if charged:
            if gem.name in CHARGE_LOST:
                self.lost = CHARGE_LOST[gem.name]
            elif _official_credit.allowed(
                "charge_lost_to_a_dodge", "partial_charge_kept", actor=gem.name, source="sim",
            ):
                self.lost = CHARGE_LOST_ELSEWHERE
            else:
                self.lost = 1.0
        else:
            self.lost = 0.0
        self.dt, self.ailments = dt, ailments > 0
        self._mean = 1.0 + self.crit * self.bonus
        self._rate_dt = self.rate * dt
        self._crit_hit = 1.0 + self.bonus
        self._rolls_denom = 1.0
        self.chance = 1.0
        self.limit = 1
        self.steps = 1
        self.each = 1
        self.many = 0.0
        self.ordinary = 0.0
        self.rolls = 0.0
        self._recent_new: list[int] | None = None
        self._recent_crit: list[int] | None = None
        self._ring_idx = 0
        if not self.ailments:
            return
        _, chance, limit = max(((stats.ignite_dps, stats.ignite_chance, 1), (stats.bleed_dps, stats.bleed_chance, 1),
                                (stats.poison_dps, stats.poison_chance, stats.poison_stacks_max)), key=lambda kind: kind[0])
        self.chance, self.limit = min(1.0, (chance or 100.0) / 100.0), max(1, round(limit))
        self.steps = max(1, round(stats.ailment_seconds / dt))
        self.each = stats.poisons_per_use if stats.poison_dps > max(stats.ignite_dps, stats.bleed_dps) else 1
        self.many = many = self.rate * stats.ailment_seconds * self.each
        mean = self._mean
        if many <= 1.0:  # each one runs out before the next, and the price is that of the time it burns
            self.ordinary, self.chance, self.rolls = 1.0 / many / mean, 1.0, 0.0
            return
        self._rolls_denom = 1.0 - 1.0 / many
        self.ordinary = min(1.0, stats.first_ailment_dps / ailments) / mean
        at = lambda n: self.strength(_mean_smaller(self.limit, n, self.chance), _mean_smaller(self.limit, n, self.chance * self.crit))
        # Better rolls among many uses make up the rest of the price.
        self.rolls = 0.0
        self.rolls = 1.0 / (at(int(many)) * (1.0 - many % 1) + at(int(many) + 1) * (many % 1)) - 1.0
        if stats.first_ailment_dps >= ailments:  # seldom inflicted, so the price is below what one of them burns for
            self.ordinary, self.rolls = self.ordinary * (1.0 + self.rolls), 0.0

    def begin(self, rng: random.Random) -> None:
        """A new fight."""
        self.rng = rng
        self._rand = rng.random
        self.part = 0.0
        self.total = 0
        self.critical = 0
        self.now = 0.0
        if self.ailments:
            self._recent_new = [0] * self.steps
            self._recent_crit = [0] * self.steps
            self._ring_idx = 0
        else:
            self._recent_new = None
            self._recent_crit = None

    def strength(self, burning: float, critical: float) -> float:
        """The ailments of so many uses, relative to those of steady use."""
        more = 1.0 + self.rolls * (1.0 - 1.0 / burning) / self._rolls_denom if self.rolls and burning > 1 else 1.0
        lim = self.limit
        b_cap = lim if lim < burning else burning
        c_cap = lim if lim < critical else critical
        return self.ordinary * more * (b_cap + self.bonus * c_cap)

    def advance(self, share: float, target: bool = True) -> tuple[float, float]:
        """Damage of Hits and of ailments in this step, relative to steady use. `share` is the time spent attacking."""
        if share:
            part = self.part + self.rate * share * self.dt
            landed = int(part)
            self.part = part - landed
        else:
            landed = 0
        if not self.ailments:
            if not landed or not target:
                return 0.0, 0.0
            rand = self._rand
            crit_p = self.crit
            crit_hit = self._crit_hit
            hits = 0.0
            for _ in range(landed):
                if rand() < crit_p:
                    hits += crit_hit
                else:
                    hits += 1.0
            return hits / self._mean / self._rate_dt, 0.0

        if not landed or not target:
            idx = self._ring_idx
            r_new = self._recent_new
            gone = r_new[idx]
            next_idx = idx + 1
            self._ring_idx = 0 if next_idx == self.steps else next_idx
            if not gone:
                return 0.0, (self.now if target else 0.0)
            r_crit = self._recent_crit
            gone_critical = r_crit[idx]
            r_new[idx] = 0
            r_crit[idx] = 0
            burns = self.now
            total = self.total - gone
            crit_total = self.critical - gone_critical
            self.total = total
            self.critical = crit_total
            rolls = self.rolls
            more = 1.0 + rolls * (1.0 - 1.0 / total) / self._rolls_denom if rolls and total > 1 else 1.0
            lim = self.limit
            b_cap = lim if lim < total else total
            c_cap = lim if lim < crit_total else crit_total
            now = self.ordinary * more * (b_cap + self.bonus * c_cap)
            self.now = now
            return 0.0, (0.5 * (burns + now) if target else 0.0)

        rand = self._rand
        crit_p = self.crit
        crit_hit = self._crit_hit
        chance = self.chance
        each = self.each
        hits = 0.0
        new = 0
        critical = 0
        if chance >= 1.0:
            for _ in range(landed):
                if rand() < crit_p:
                    hits += crit_hit
                    critical += each
                else:
                    hits += 1.0
                new += each
        else:
            for _ in range(landed):
                is_crit = rand() < crit_p
                if is_crit:
                    hits += crit_hit
                else:
                    hits += 1.0
                if rand() < chance:
                    new += each
                    if is_crit:
                        critical += each

        idx = self._ring_idx
        r_new = self._recent_new
        r_crit = self._recent_crit
        gone = r_new[idx]
        gone_critical = r_crit[idx]
        r_new[idx] = new
        r_crit[idx] = critical
        next_idx = idx + 1
        self._ring_idx = 0 if next_idx == self.steps else next_idx

        burns = self.now
        if new or gone:
            total = self.total + new - gone
            crit_total = self.critical + critical - gone_critical
            self.total = total
            self.critical = crit_total
            rolls = self.rolls
            more = 1.0 + rolls * (1.0 - 1.0 / total) / self._rolls_denom if rolls and total > 1 else 1.0
            lim = self.limit
            b_cap = lim if lim < total else total
            c_cap = lim if lim < crit_total else crit_total
            now = self.ordinary * more * (b_cap + self.bonus * c_cap)
            self.now = now
        else:
            now = burns
        return hits / self._mean / self._rate_dt, 0.5 * (burns + now)

    def interrupt(self) -> None:
        """A dodge roll."""
        self.part *= 1.0 - self.lost


def _projectiles_overlap(stats: BuildStats) -> bool:
    """Whether several projectiles of one use can hit the same monster."""
    return not stats.projectiles_not_fired and bool(stats.can_shotgun or stats.skill_flags.get("merging"))


# Angles of the client's cones, for skills whose shape carries only a radius.
_CONE_DEG = {"IncendiaryShotAmmoPlayer": 220.0, "PermafrostBoltsAmmoPlayer": 40.0, "UnearthPlayer": 40.0}

# Skills whose first radius is a length in the client's text ("Cone length", "Wave length"), starting at the player.
# A cone carries its angle. A line carries how many times its second radius it is wide. The client gives an angle for
# Conductive Runes only. The others are assumed.
_LENGTHS = {
    "StormWavePlayer": ("line", 1.0), "WolfCrossSlashPlayer": ("line", 1.0), "WindSerpentsFuryPlayer": ("line", 1.0),
    "PrimalStrikesPlayer": ("line", 1.0), "RainOfSteelPlayer": ("line", 1.0), "EntanglePlayer": ("line", 2.0),
    "GaleStrikePlayer": ("cone", 60.0), "WaveOfFrostPlayer": ("cone", 60.0), "WingBlastPlayer": ("cone", 60.0),
    "LightningConduitPlayer": ("cone", 60.0), "SpearfieldPlayer": ("cone", 60.0), "BonespearFieldPlayer": ("cone", 60.0),
    "ConductiveRunesPlayer": ("cone", 80.0), "FallingThunderPlayer": ("cone", 90.0),
}


def _army_damage(stats: BuildStats | None) -> bool:
    """Whether the priced damage is that of all Minions together."""
    return stats is not None and stats.minion_hit_dps > 0 and stats.minion_speed > 0 and stats.average_damage <= 0


def _pack_range(geometry: Any) -> float:
    """How far from a pack the player attacks. The reach of a burst around him is counted from near the pack's middle, so
    a wide one does not let him stand further away as well."""
    reach = max(0.0, float(getattr(geometry, "range_m", 0.0) or 0.0))
    around = getattr(geometry, "granted_effect_id", "") in AROUND_PLAYER
    return min(reach, PACK_FROM_PLAYER_M) if around else reach


def _burst_reach(radius_m: float, angle: float = 360.0) -> float:
    """Monsters one burst takes a share of a pack from: 8 over the uses until the pack is dead, counted on packs of two
    clusters. A burst wider than the monster it hits gains one and a quarter monsters per metre."""
    return 1.0 + 1.25 * radius_m * math.sqrt(angle / 360.0)


# Metres around the player, and the monsters that a burst with this radius takes.
_AROUND_REACH = ((1.2, 1.86), (1.6, 1.93), (2.0, 2.06), (2.5, 2.24), (3.2, 2.55), (4.0, 2.97), (5.0, 3.75), (6.0, 4.75),
                 (7.0, 5.95), (8.0, 6.97), (9.0, 7.65), (10.0, 8.0))


# Monsters one Ice Shot takes with 1, 2, 3 and 5 arrows, counted like the bursts above. An arrow stops at the first monster
# and sprays seven shards from there, 135 degrees wide and 4.5 m far, each of which stops at the next monster. Every
# monster counts once. "first": an arrow that chains, forks or pierces sprays at its first hit only, all that is proven.
# "each": it sprays at every hit (registry rule ice_shot_spray_at_every_hit). Keys are chains, forks and pierced monsters.
_ICE_SHOT_ARROWS = (1, 2, 3, 5)
_ICE_SHOT_PLAIN = (2.61, 3.43, 4.21, 5.16)
_ICE_SHOT_REACH = {
    "first": {("chain", 1): (2.82, 3.56, 4.29, 5.27), ("chain", 2): (3.48, 4.03, 5.27, 6.15), ("chain", 3): (4.0, 4.75, 6.15, 6.76),
              ("fork", 1): (2.67, 3.5, 4.25, 5.22), ("pierce", 1): _ICE_SHOT_PLAIN, ("pierce", 2): (2.84, 3.72, 4.95, 6.4),
              ("pierce", 3): (3.2, 4.0, 5.93, 7.5)},
    "each": {("chain", 1): (3.87, 4.8, 6.4, 7.16), ("chain", 2): (4.21, 5.93, 7.16, 7.38), ("chain", 3): (4.71, 6.76, 7.38, 7.38),
             ("fork", 1): (3.72, 5.27, 6.49, 7.06), ("pierce", 1): (3.2, 4.17, 5.65, 6.96), ("pierce", 2): (3.45, 4.8, 6.58, 7.62),
             ("pierce", 3): (3.81, 5.0, 6.76, 7.87)},
}


def _ice_shot_reach(arrows: float, chain: int, fork: bool, pierce: int, chained: float = 1.0, forked: float = 1.0,
                    spray: str = "first") -> float:
    """Monsters one Ice Shot takes of a pack of eight. Several links share what is left of the pack."""
    def at(row: tuple[float, ...]) -> float:
        for (low, a), (high, b) in zip(zip(_ICE_SHOT_ARROWS, row), list(zip(_ICE_SHOT_ARROWS, row))[1:]):
            if arrows <= high:
                return a + (b - a) * max(0.0, arrows - low) / (high - low)
        return row[-1]
    plain = at(_ICE_SHOT_PLAIN)
    left = 1.0
    for link, count, share in (("chain", chain, chained), ("fork", int(fork), forked), ("pierce", pierce, 1.0)):
        if count > 0:
            left *= 1.0 - share * (at(_ICE_SHOT_REACH[spray][link, min(3, count)]) - plain) / (8.0 - plain)
    return 8.0 - (8.0 - plain) * left


def _around_reach(radius_m: float) -> float:
    """Monsters one burst around the player takes: 8 over the uses until the pack is dead, like every other burst. Counted
    on the monsters of 58 filmed 1.0 fights. The first burst takes more than that, the last ones find one or two."""
    low = _AROUND_REACH[0]
    for high in _AROUND_REACH:
        if radius_m <= high[0]:
            return low[1] + (high[1] - low[1]) * max(0.0, radius_m - low[0]) / max(1e-9, high[0] - low[0])
        low = high
    return low[1]


def _slam_reach(radius_m: float) -> float:
    """Monsters one slam in front of the player takes: 8 over the uses until the pack is dead. Counted on the monsters
    of 58 filmed 1.0 fights with the contact points of the client. The player turns and steps for the best place and
    melee monsters walk up to him. Up to a radius of 3 m, contacts 0.7 to 1.9 m ahead differ by less than 15%."""
    return 1.5 + 0.57 * radius_m


def _first_met_reach(radius_m: float) -> float:
    """Monsters one Fireball, Poisonburst Arrow or Snipe takes. It bursts at the first monster on its way, at the edge of
    the pack, so it takes fewer than a burst that is put on the best place. Counted like the slams: 2.1 at 1.2 m, 2.6 at
    1.7 m, 3.1 at 2.3 m, 3.2 to 3.3 at 2.4 m."""
    return 1.0 + 0.93 * radius_m


def _rolling_reach(radius_m: float) -> float:
    """Monsters one Rolling Magma takes, if one impact kills. Counted like the slams, for 4 to 8 impacts in a line. The
    film (https://www.youtube.com/watch?v=Xj3ueb5Dzb8, 0:43) shows bounces of 1.3 to 2.2 m, and any from 1.0 to 2.5 m give
    the same count: 3.2 at 1.1 m, 3.7 at 1.4 m, 4.3 at 1.8 m, 4.8 at 2.1 m."""
    return 1.75 + 1.42 * radius_m


def _length_reach(shape: tuple[str, float], length_m: float, second_m: float) -> float:
    """Monsters that a cone or a line from the player takes of a pack: the share of the pack's disc that it covers,
    counted on packs of two clusters like the bursts."""
    kind, size = shape
    area = length_m * length_m * math.radians(size) / 2 if kind == "cone" else length_m * second_m * size
    return 1.0 + 5.5 * min(1.0, area / (math.pi * 3.2 * 3.2))


# These bolts pierce a pack and explode only when they hit terrain. A wide one meets about two monsters of eight, counted
# on the same packs.
_BURSTS_ON_TERRAIN = {"FrostboltPlayer", "PlasmaBlastPlayer", "PlasmaBlastAmmoPlayer"}
PIERCED_IN_A_PACK = 2.2

PACK_LIFE, POISON_SECONDS = 29_000.0, 4.0  # an ordinary monster of a T15 map, and 1.0.1 BasePoisonDuration (`GC[78]`)


def _spread_reach(gem: GemInfo | None, stats: BuildStats, own: float) -> float:
    """Monsters that splash and Herald of Plague add to the `own` ones of a use, counted on packs of two clusters.

    Gated behind `official_credit.allowed("herald_ailment_triggers", "pack_burst")` so unverified spread rules
    earn zero Official-mode credit. Checks single-poison damage (`first_poison_dps` / `first_ailment_dps`) over
    actual poison duration (`ailment_seconds` or 4.0 s `GC[78]`).
    """
    buffs = {b.lower() for b in stats.active_buffs or ()}
    notables = {n.lower() for n in getattr(stats, "allocated_asc_notables", None) or ()}
    tags = {t.lower() for t in gem.tags} if gem is not None else set()
    radius = 0.0
    if "strike" in tags and "totem" not in tags and (
            getattr(stats, "strikes_deal_splash", False) or notables & {"weapon mastery: ruin", "tribal fury"}
            or any("splash" in b for b in buffs)):
        if _official_credit.allowed(
            "herald_ailment_triggers", "pack_burst", actor="Strike Splash", action="clear", unit="monsters",
        ):
            radius += 1.5
    if "herald of plague" in buffs and stats.poison_dps > 0.0:
        single_poison = (
            float(getattr(stats, "first_poison_dps", 0.0) or 0.0)
            or (
                float(stats.first_ailment_dps)
                if float(stats.first_ailment_dps or 0.0) > 0.0
                and float(stats.ignite_dps or 0.0) <= 0.0
                and float(stats.bleed_dps or 0.0) <= 0.0
                else float(stats.poison_dps)
            )
        )
        p_dur = float(stats.ailment_seconds or 0.0) if float(stats.ailment_seconds or 0.0) > 0.0 else POISON_SECONDS
        if single_poison * p_dur >= PACK_LIFE and _official_credit.allowed(
            "herald_ailment_triggers", "pack_burst", actor="Herald of Plague", action="clear", unit="monsters",
        ):
            radius += 1.8
    return 1.25 * radius * max(0.0, 8.0 - own) / 7.0


# Fallback Shockwave/Wave hit ratio when live Preview StatSet 2 (`SunderShockwavePlayer`) is not witnessed:
# 1.0.1 bare Armour-mitigated ratio is 0.281-0.295 (and StatSet 2 omits melee=true).
SHOCKWAVE_DAMAGE = 0.28


def _cascade_reach(fraction: float, stats: BuildStats | None) -> float:
    """Monsters Sunder takes per use of a pack of 8 in two clusters, from the share of the pack area its wave covers.

    Up to seven monsters in each area release a shockwave on those around them. It adds those that it can kill.
    """
    root = math.sqrt(fraction)
    wave, both = 8.4 * root - 2.0, 11.6 * root - 3.1
    if stats is None or both <= wave or not _official_credit.allowed("sunder_cascade_contact", "shockwave_kills", actor="Sunder",
                                                                     action="clear", amount=both - wave, unit="monsters"):
        return max(1.0, wave)
    witnessed_sw = float(getattr(stats, "shockwave_average_damage", 0.0) or 0.0)
    if witnessed_sw > 0.0:
        shockwave_hit = witnessed_sw
    else:
        # Use single Wave Hit damage (excluding DoT / Aftershock / FullDPS inflation).
        avg_hit = float(getattr(stats, "average_damage", 0.0) or 0.0)
        if avg_hit > 0.0:
            wave_hit = avg_hit
        else:
            hit_dps = max(0.0, float(stats.effective_dps or 0.0) - max(0.0, float(getattr(stats, "total_dot_dps", 0.0) or 0.0)))
            wave_hit = hit_dps / max(0.1, float(stats.speed or 0.0))
        shockwave_hit = SHOCKWAVE_DAMAGE * wave_hit
    return max(1.0, wave + (both - wave) * min(1.0, shockwave_hit / PACK_LIFE))


def _skill_coverage_factor(
    gem: GemInfo | None,
    aoe_mod: float = 1.0,
    stats: BuildStats | None = None,
    geometry: Any | None = None,
) -> float:
    """Estimate how many mobs in a pack a skill effectively hits per cast/attack (1.0 .. 11.0).

    When `geometry` (`ResolvedSkillGeometry`) is provided, derives pack intersection directly
    from real PoE2 1.0 skill geometry (radii, cascade steps, wall arc length, projectile count,
    chain/pierce/fork, bounces, summon counts) against a canonical R=3.2m T15 pack disc.
    Falls back to live PoB2 tag/stat heuristics when `geometry is None`.
    """
    # A chained or forked hit often deals less (Chain III 40%, Fork 30%), so it kills less of the pack.
    chained, forked = (min(1.0, stats.chained_damage), min(1.0, stats.forked_damage)) if stats is not None else (1.0, 1.0)
    minion_chained = (
        min(1.0, float(getattr(stats, "minion_chained_damage", 1.0) or 1.0))
        if stats is not None
        else 1.0
    )
    used_geometry = False
    if geometry is not None and str(getattr(geometry, "archetype", "") or ""):
        used_geometry = True
        arch = str(getattr(geometry, "archetype", "") or "")
        geo_aoe = max(0.1, float(getattr(geometry, "aoe_mod", 1.0) or 1.0))
        aoe_ratio_sqrt = math.sqrt(max(0.25, float(aoe_mod or 1.0)) / geo_aoe) if aoe_mod and abs(float(aoe_mod) - geo_aoe) > 1e-3 else 1.0
        rad = max(0.0, float(getattr(geometry, "radius_m", 0.0) or 0.0)) * aoe_ratio_sqrt
        sec_rad = max(0.0, float(getattr(geometry, "secondary_radius_m", 0.0) or 0.0)) * aoe_ratio_sqrt
        step_rad = max(0.0, float(getattr(geometry, "step_radius_m", 0.0) or 0.0)) * aoe_ratio_sqrt
        # Wall maximum length is NOT scaled by AoE modifiers in PoE2 (only by Fortress / Ahn's Citadel).
        wall_len = max(0.0, float(getattr(geometry, "wall_length_m", 0.0) or 0.0))
        range_m = max(0.0, float(getattr(geometry, "range_m", 0.0) or 0.0))
        cascade_steps = max(0, int(getattr(geometry, "cascade_steps", 0) or 0))
        shockwave_cap = max(0, int(getattr(geometry, "shockwave_cap", 0) or 0))
        fissure_count = max(0, int(getattr(geometry, "fissure_count", 0) or 0))
        proj = max(1, int(getattr(geometry, "projectiles", 1) or 1))
        chain = max(0, int(getattr(geometry, "chain", 0) or 0))
        pierce = max(0, int(getattr(geometry, "pierce", 0) or 0))
        fork = bool(getattr(geometry, "fork", False))
        bounces = max(0, int(getattr(geometry, "bounces", 0) or 0))
        summon_count = max(0, int(getattr(geometry, "summon_count", 0) or 0))
        hits_per_charge = max(0, int(getattr(geometry, "hits_per_charge", 0) or 0))
        secondary = getattr(geometry, "secondary", None)
        if stats is not None:
            proj = max(proj, int(round(float(stats.projectile_count or 1.0))))
            chain = max(chain, int(round(float(stats.chain_count or 0.0))))
            pierce = max(pierce, int(round(float(stats.pierce_count or 0.0))))
            fork = fork or (float(stats.fork_count or 0.0) > 0.0)
            if _projectiles_overlap(stats):
                proj = 1  # priced as several hits on one monster, so they cannot reach others as well
        effect = getattr(geometry, "granted_effect_id", "")
        if effect in AIMED_BURSTS:
            sec_rad, secondary = 0.0, None
            if effect == "OilBarragePlayer":
                proj = 1
        elif effect in PROJECTILE_PARTS and (rad <= 0.0 or effect == "StormLancePlayer" or (
                effect == "GlacialLancePlayer" and rad < sec_rad and not (
                    stats is not None and stats.use_setup_seconds > 0
                    and _official_credit.allowed(
                        "pack_reach_per_use", "charged_lance_explosion",
                        actor="Glacial Lance", action="clear", source="sim",
                    )
                ))):
            # Without a live radius the calculator prices the part that has no area. The spear of a Glacial Lance reports its
            # Chilling radius and every part of a Storm Lance the reach of its zaps. A lance whose uses each carry the refill
            # of their Frenzy Charge is paid its explosion and reaches as far.
            arch, rad, sec_rad, secondary = "straight_projectile", 0.0, 0.0, None
            if getattr(geometry, "can_shotgun", False):
                proj = 1  # fragments that merge on one monster, also when a partner is asked without its stats
        elif effect in SCATTERED_IMPACTS:
            arch, sec_rad, secondary, proj = "straight_projectile", 0.0, None, 1

        a_pack = math.pi * 3.2 * 3.2  # Canonical T15 pack disc (R=3.2m, ~32.17 m^2)
        pattern = None
        if arch in ("fissure_line", "wall_arc") and getattr(geometry, "granted_effect_id", ""):
            pattern = pack_pattern(geometry, aoe_ratio_sqrt)
        if pattern:
            fraction = _pack_intersection(
                tuple(map(tuple, pattern.get("waves", ()))), tuple(map(tuple, pattern.get("segments", ()))),
                pattern.get("frontM", 0), pattern.get("nearM", 0), min(4.5, range_m))
            base = (_cascade_reach(fraction, stats) if pattern["kind"] == "cascade"
                    else 2.0 + 4.8 * fraction**.82)
        elif (rad or sec_rad) > 0.0 and getattr(geometry, "granted_effect_id", "") in _LENGTHS:
            # Quality can widen a line, so the live second radius goes first (and Primal Strikes puts length in sec_rad).
            length_m = rad or sec_rad
            second = float(getattr(stats, "secondary_area_radius_m", 0.0) or 0.0) or sec_rad
            base = _length_reach(_LENGTHS[geometry.granted_effect_id], length_m, second)
            if proj > 1:
                base += min(3.4, (proj - 1) * 0.72)  # the bolts of a Falling Thunder that spends Power Charges
        elif getattr(geometry, "granted_effect_id", "") == "BladePlungePlayer":
            # Its fissures run in all directions and only trigger blades. The hit is the "Plunge damage radius".
            base = _burst_reach(float(getattr(stats, "secondary_area_radius_m", 0.0) or 0.0) or sec_rad)
        elif arch == "fissure_line":
            if cascade_steps > 0:
                eff_step_w = max(0.9, rad or step_rad * 0.70 or 1.2)
                eff_len = min(9.5, max(3.5, range_m or (cascade_steps * max(0.9, step_rad * 0.65))))
                line_frac = min(1.0, (eff_len * (2.0 * eff_step_w) * 0.62) / a_pack)
                base = 2.1 + 5.3 * (line_frac ** 0.78)
                if shockwave_cap > 0:
                    base += min(1.6, shockwave_cap * 0.16)
            else:
                n_fiss = max(1, fissure_count)
                eff_w = max(1.1, rad or 1.4)
                line_frac = min(1.0, (n_fiss * eff_w * 3.8) / a_pack)
                base = 2.2 + 4.8 * (line_frac ** 0.80)
        elif arch == "wall_arc":
            eff_len = max(2.2, wall_len or 4.5)
            eff_blast = max(1.2, rad or sec_rad or 1.6)
            strip_frac = min(1.0, (eff_len * eff_blast * 1.55) / a_pack)
            base = 2.0 + 4.8 * (strip_frac ** 0.82)
        elif rad > 0.0 and getattr(geometry, "granted_effect_id", "") in AROUND_PLAYER:
            reach, walked = rad, 0.0
            if geometry.granted_effect_id == "BoneCagePlayer":
                # Its spikes burst where the ring is touched. Walk-in credit requires `bone_cage_walk_in` verification.
                reach = rad + sec_rad
                if _official_credit.allowed(
                    "burst_around_player_contact", "bone_cage_walk_in",
                    actor="Bone Cage", action="clear", source="sim",
                ):
                    uses = (stats.speed if stats is not None else 0.0) or geometry.attack_rate or 1.0
                    walked = MONSTER_SPEED * min(1.6, 1.0 / uses)
            base = _around_reach(reach + 0.3 * walked)  # counted: of each metre they walk, 0.3 m count as reach
        elif (rad or sec_rad) > 0.0 and getattr(geometry, "granted_effect_id", "") in SLAM_CONTACT_M:
            base = _slam_reach(rad or sec_rad)
        elif rad > 0.0 and (effect in LEAPS_TO_A_PLACE or effect in ("CometPlayer", TOAD_BURST)):
            base = _burst_reach(rad)
        elif arch in ("slam_aoe", "nova_ring", "sky_drop", "ground_hazard"):
            if getattr(geometry, "granted_effect_id", "") in ("FirestormPlayer", "IcestormPlayer", "RainOfArrowsPlayer"):
                # The damage is what one enemy takes from bolts all over the storm, so count the enemies in the storm.
                rad, sec_rad, proj = max(rad, sec_rad), 0.0, 1
            eff_r = max(1.0, rad or sec_rad or 2.0)
            area = math.pi * eff_r * eff_r + (0.35 * math.pi * sec_rad * sec_rad if sec_rad > 0.0 else 0.0)
            area_ratio = area / a_pack
            disc_frac = min(1.0, area_ratio)
            # Beyond a single canonical R=3.2m pack disc, extra AoE clips spread stragglers/adjacent packs
            spillover = min(2.0, max(0.0, area_ratio - 1.0) * 1.05)
            base = 2.0 + 5.2 * (disc_frac ** 0.75) + spillover
            if proj > 1:
                base += min(2.0, (proj - 1) * 0.45)
        elif rad > 0.0 and effect == "RollingMagmaPlayer":
            if _official_credit.allowed(
                "pack_reach_per_use", "rolling_magma_bounces",
                actor="Rolling Magma", action="clear", source="sim",
            ):
                base = _rolling_reach(rad)
            else:
                base = _burst_reach(rad)
        elif arch == "ballistic_grenade":
            eff_r = max(1.3, rad or 1.8)
            single_frac = min(0.90, (math.pi * eff_r * eff_r) / a_pack)
            eff_impacts = min(5.0, float(proj) * (1.0 + 0.35 * bounces))
            union_frac = 1.0 - ((1.0 - 0.68 * single_frac) ** eff_impacts)
            base = 2.2 + 5.6 * union_frac
        elif arch == "charge_slam":
            eff_r = max(1.4, rad, sec_rad)
            # Sweeps an entry path and lands terminal slam at pack edge/interior
            disc_frac = min(1.0, (math.pi * eff_r * eff_r * 0.78 + 3.2) / a_pack)
            base = 2.0 + 4.6 * (disc_frac ** 0.80)
        elif arch == "leap_travel":
            eff_r = max(1.4, rad or 2.0)
            disc_frac = min(1.0, (math.pi * eff_r * eff_r) / a_pack)
            base = 2.0 + 4.6 * (disc_frac ** 0.80)
        elif effect == "IceShotPlayer":
            _ice_spray = (
                "each"
                if _official_credit.allowed(
                    "ice_shot_spray_at_every_hit", "further_spray",
                    actor="Ice Shot", action="clear", source="sim",
                )
                else "first"
            )
            base = _ice_shot_reach(proj, chain, fork, pierce, chained, forked, spray=_ice_spray)
        elif effect == "ExsanguinatePlayer":
            # 3 independent tendrils (4 @ Q20) in a 145-deg cone out to 6.0 m, each chaining 2+ times (4.0 m jump).
            tendril_hits = float(proj) * (1.0 + chain * 0.85 * chained)
            base = min(7.6, 1.0 + 6.5 * (1.0 - math.exp(-tendril_hits / 4.2)))
        elif arch == "straight_projectile":
            # A bolt hits one monster. Only its explosion, more bolts, chains or a line of monsters add others.
            kind = secondary.get("kind") if isinstance(secondary, dict) else None
            if effect in _BURSTS_ON_TERRAIN or effect in PIERCING_PARTS and not max(rad, sec_rad):
                base = PIERCED_IN_A_PACK
            elif effect in FIRST_MONSTER_BURSTS:
                base = _first_met_reach(max(rad, sec_rad))
            elif kind == "split_bolts":
                base = 1.0
            elif effect == "BallLightningPlayer":
                # Do NOT use sec_rad (2.6 m Fire-Infused explosion); base Ball Lightning pulse radius is 1.8 m.
                base = _burst_reach(rad, _CONE_DEG.get(effect, 360.0))
            else:
                base = _burst_reach(max(rad, sec_rad), _CONE_DEG.get(effect, 360.0))
                if effect == "OilBarragePlayer" and stats is not None:
                    single_hit = float(getattr(stats, "average_damage", 0.0) or 0.0)
                    if single_hit <= 0.0 and float(getattr(stats, "effective_dps", 0.0) or 0.0) > 0.0:
                        single_hit = float(stats.effective_dps) / max(0.1, float(stats.speed or 1.0))
                    if 0.0 < single_hit < PACK_LIFE and not _official_credit.allowed(
                        "pack_reach_per_use", "oil_barrage_weak_shots",
                        actor="Oil Barrage", action="clear", source="sim",
                    ):
                        shots_needed = PACK_LIFE / single_hit
                        base = max(1.0, base * max(0.55, min(1.0, 1.0 - 0.175 * (shots_needed - 1.0))))
            if proj > 1:
                base += min(3.4, (proj - 1) * 0.72)
            if chain > 0:
                base += min(5.5, chain * 0.85) * chained
            if pierce > 0 and effect not in _BURSTS_ON_TERRAIN and (effect not in PIERCING_PARTS or max(rad, sec_rad)):
                base += 0.5
            if fork:
                base += 1.2 * forked
            sec_proj = max(0, int(secondary.get("count", secondary.get("projectiles", 0)) or 0)) if kind else 0
            if kind == "split_bolts":
                base += 0.3 * sec_proj
            elif kind and kind != "explosion":
                base += min(1.8, 0.85 + sec_proj * 0.18)
        elif arch == "channel_beam":
            eff_r = max(1.2, rad or 1.8)
            spread = float(getattr(geometry, "spread_deg", 0.0) or 0.0)
            if spread > 0.0:
                base = _burst_reach(eff_r, spread)
            else:
                base = 2.6 + min(3.8, (eff_r / 3.2) * 2.2 + (min(10.0, range_m) / 10.0) * 1.4)
        elif arch == "totem_summon":
            totems = max(1, summon_count)
            eff_r = max(1.0, rad or 1.6)
            base = 3.6 + min(2.8, (totems - 1) * 0.90 + (eff_r / 3.2) * 1.4)
        elif arch == "minion_pack":
            # The damage is the whole army's, so count only what one attack hits.
            effect = getattr(geometry, "granted_effect_id", "")
            if _army_damage(stats) and effect != "RavenousSwarmPlayer":
                base = _burst_reach(stats.minion_area_radius / 10.0) + min(5.5, stats.minion_chains * 0.85) * minion_chained
            else:
                base = _burst_reach(rad, _CONE_DEG.get(effect, 360.0))
        elif arch == "flicker_blink":
            hits = max(2, hits_per_charge or 3)
            base = 3.2 + min(3.2, hits * 0.65)
        else:
            # melee_strike_step and generic narrow hits
            base = _burst_reach(rad) if rad > 0.0 else 1.75
            if proj > 1:
                base += min(2.5, (proj - 1) * 0.60)
            if chain > 0:
                base += min(2.5, chain * 0.75) * chained
    elif gem is None:
        base = 3.5
    elif _army_damage(stats):
        base = _burst_reach(stats.minion_area_radius / 10.0) + min(5.5, stats.minion_chains * 0.85) * minion_chained
    else:
        tags = set(gem.tags)
        cov = 2.0
        if "area" in tags or "nova" in tags or ("meta" in tags and ("totem" in tags or "trigger" in tags)):
            cov += 2.8
        if "projectile" in tags:
            cov += 2.0
        if "chaining" in tags:
            cov += 2.6
        if "slam" in tags:
            cov += 1.6
        if "grenade" in tags:
            cov += 2.0
        if "minion" in tags:
            cov += 3.2
        if "strike" in tags and "area" not in tags and "projectile" not in tags:
            cov = min(cov, 2.2)
        base = cov

    # Live PoB2 projectile / chain / pierce / fork clear multipliers (fallback path only; geometry already includes them)
    if stats is not None:
        if not used_geometry:
            extra_proj = 0.0 if _projectiles_overlap(stats) else max(0.0, float(stats.projectile_count or 1.0) - 1.0)
            if extra_proj > 0.0:
                base += min(3.5, extra_proj * 0.75)
            if float(stats.chain_count or 0.0) > 0.0:
                base += min(3.0, float(stats.chain_count) * 0.85) * chained
            if float(stats.pierce_count or 0.0) > 0.0:
                base += min(2.5, min(5.0, float(stats.pierce_count)) * 0.55)
            if float(stats.fork_count or 0.0) > 0.0:
                base += min(2.0, float(stats.fork_count) * 1.1) * forked

        base += _spread_reach(gem, stats, base)
        if stats.companion_share > 0:  # Skeletons beside the main skill do not share its reach
            base += (_burst_reach(stats.companion_area) - base) * stats.companion_share

    if used_geometry or _army_damage(stats):
        return min(11.0, max(1.0, base))
    aoe_scale = 1.0 + max(-0.2, min(0.65, (aoe_mod - 1.0) * 0.55))
    return min(11.0, max(1.0, base * aoe_scale))


def _opening_burn(burn: Any) -> Any:
    """A new fight of a compounding burn. The simulator's own pool pays for the fuel."""
    if burn is None:
        return None
    fight = burn.fight()
    fight.regen = 0.0
    return fight


def _map_burn(gem: Any, *stats: Any) -> Any:
    """The compounding burn that `gem` deals in a map, or None for any other skill."""
    if gem is None or not requires_mana_fuel_spending(gem):
        return None
    return next((s.burn for s in stats if s is not None and s.burn is not None), None)


def _with_burn(
    evaluation: EvaluationResult,
    main_gem: GemInfo | None,
    share: float,
    *,
    one_button: bool = False,
) -> tuple[BuildStats, float]:
    """Give Incinerate its real damage over time, and charge its share of a full burn if the caller has not."""
    stats = evaluation.stats
    if main_gem is None or stats.burn is not None or not requires_mana_fuel_spending(main_gem):
        return stats, share
    if one_button:
        return stats, 0.0 if (share >= 1.0 and stats.ignite_dps > 0 and stats.effective_dps >= 0.9 * stats.ignite_dps) else share
    burn = _combat_mechanics.compounding_burn(
        stats, getattr(evaluation, "group_witnesses", None) or (),
        _rotation_optimizer.SUSTAINED_BOSS_HORIZON_SECONDS, _rotation_optimizer.WEAPON_OR_SKILL_SWAP_SECONDS,
    )
    if share >= 1.0 and stats.ignite_dps > 0 and stats.effective_dps >= 0.9 * stats.ignite_dps:
        share = burn.mean / _combat_mechanics.BURN_FULL if burn else 0.0
    return replace(stats, burn=burn), share


def _skill_boss_uptime_factor(main_gem: GemInfo | None, stats: BuildStats, hits_only: bool = False) -> float:
    """Delegate to exact PoE2 cycle-time DPS multiplier (cast times, curse expiry, setup windows)."""
    return realized_cycle_dps_multiplier(main_gem, stats.speed, 0.0 if hits_only else lasting_share(stats))


def _skill_pack_uptime_factor(
    gem: GemInfo | None,
    stats: BuildStats,
    *,
    hits_only: bool = False,
    has_hitting_partner: bool | None = None,
) -> float:
    """The same against a pack. Living Bomb/Untether deal 0 damage on plant and require a hitting partner;
    Kelari's Malediction (`CorpseBeetlesPlayer`) is capped by its 900 ms corpse consumption rate (2 / 0.9 = 2.22/s)
    rather than PoB2's 12 beetles/s limit."""
    share = _skill_boss_uptime_factor(gem, stats, hits_only=hits_only)
    if _rotation_optimizer.is_living_bomb_skill(gem):
        if has_hitting_partner is False:
            return 0.0
        share /= 1.0 + 1.5 * max(0.25, stats.speed)
    if gem is not None and getattr(gem, "granted_effect_id", "") == "CorpseBeetlesPlayer":
        beetle_lim = max(1.0, float(getattr(stats, "active_minion_limit", 0.0) or 12.0))
        beetle_rate_cap = 2.0 / 0.9  # 2 beetles per corpse consumed every 900 ms @ L20 (after first_corpse_seconds)
        return min(1.0, beetle_rate_cap / beetle_lim) * stats.pack_share
    return share * stats.pack_share


def _is_offensive_melee_travel(geometry: Any, tags: set[str] | None = None, action_t: float = 0.0) -> bool:
    """Classify offensive melee-commitment travel skills (charge_slam, flicker_blink, slow/melee leap_travel).

    These commit the character into melee range on a locked trajectory and MUST NOT receive
    evasive mobility dodge credit or skip melee exposure.
    """
    arch = str(getattr(geometry, "archetype", "") or "")
    if arch in ("charge_slam", "flicker_blink"):
        return True
    if arch == "leap_travel":
        air_t = max(0.0, float(getattr(geometry, "air_time_s", 0.0) or 0.0))
        lunge_m = max(0.0, float(getattr(geometry, "lunge_m", 0.0) or 0.0))
        tset = tags or set()
        return air_t >= 0.45 or action_t >= 1.15 or lunge_m > 0.0 or bool(tset & {"melee", "slam"})
    return False


def _credited_backflip_m(geometry: Any) -> float:
    """The aggregate simulator has no per-cast aim or conditional jump witness."""
    if getattr(geometry, "backflip_trigger_m", 0) or getattr(geometry, "backflip_m", 0):
        if not _official_credit.allowed("comet_close_cast_control", "", actor="backflip", source="sim"):
            return 0.0
    return max(0.0, float(getattr(geometry, "backflip_displacement_m", None) or 0.0))


def _single_skill_dodge_profile(
    stats: BuildStats,
    main_gem: GemInfo | None,
    *,
    execution_profile: str = "competent",
    geometry: Any | None = None,
    charge_apart: bool = False,
) -> tuple[float, float]:
    mg_tags = set(main_gem.tags) if main_gem is not None else set()
    mlow = main_gem.name.lower() if main_gem is not None else ""
    desc_low = (main_gem.description or "").lower() if main_gem is not None else ""
    buffs_low = {b.lower() for b in (stats.active_buffs or [])}
    ms_mod = float(stats.move_speed_mod or 1.0)

    if geometry is not None and str(getattr(geometry, "archetype", "") or ""):
        arch = str(getattr(geometry, "archetype", "") or "")
        travel = str(getattr(geometry, "travel", "") or "")
        geo_move_mult = max(0.0, float(getattr(geometry, "move_mult", 1.0) or 0.0))
        backflip_m = _credited_backflip_m(geometry)
        lunge_m = max(0.0, float(getattr(geometry, "lunge_m", 0.0) or 0.0))
        range_m = max(0.0, float(getattr(geometry, "range_m", 0.0) or 0.0))
        air_time_s = max(0.0, float(getattr(geometry, "air_time_s", 0.0) or 0.0))
        fall_delay_s = max(0.0, float(getattr(geometry, "fall_delay_s", 0.0) or 0.0))
        min_chan_s = max(0.0, float(getattr(geometry, "min_channel_s", 0.0) or 0.0))
        action_t = float(geometry.effective_action_time_s(move_speed_mod=ms_mod, engage_dist_m=3.5))
        is_off_travel = _is_offensive_melee_travel(geometry, mg_tags, action_t=action_t)
        is_evasive_backflip = (not is_off_travel) and backflip_m >= 0.8
        is_evasive_blink = (not is_off_travel) and (travel == "blink" and arch != "flicker_blink")
        is_evasive_leap = (not is_off_travel) and (arch == "leap_travel" or travel == "leap")
        blink_enabled = ("blink" in buffs_low) and float(getattr(stats, "blink_cooldown", 0.0) or 0.0) > 0.0
        has_blink_buff = blink_enabled and _blink_credit("dodge_adjustment", 0.03)

        is_passive_dmg = (
            arch in ("minion_pack", "totem_summon")
            or (main_gem is not None and (("minion" in mg_tags) or ("totem" in mg_tags)))
            or (stats.total_dot_dps > stats.effective_dps * 0.55 and float(getattr(geometry, "duration_s", 0.0) or 0.0) >= 2.0)
        )
        mobile_channel = (
            bool(getattr(geometry, "is_channel", False))
            and not is_off_travel
            and (geo_move_mult >= 0.25 or stats.moving_skill_speed > 0.0)
        )
        if mobile_channel and stats.moving_skill_speed > 0.0:
            ms_mod = float(stats.moving_skill_speed)
        is_stationary_channel = bool(getattr(geometry, "is_channel", False)) and not mobile_channel and not is_off_travel

        if is_passive_dmg:
            dodge_pause_s = 0.10
        elif is_stationary_channel and not charge_apart:
            dodge_pause_s = min(1.40, max(0.95, 0.90 + min_chan_s * 0.45))
        else:
            dodge_pause_s = max(0.30, min(0.78, 0.65 - max(0.0, ms_mod - 1.0) * 0.35))
            if (not is_off_travel) and geo_move_mult >= 0.45 and travel != "lunge":
                dodge_pause_s = max(0.24, dodge_pause_s - min(0.12, (geo_move_mult - 0.35) * 0.16))
            if is_evasive_backflip:
                dodge_pause_s = max(0.22, dodge_pause_s - 0.08)
            lock_t = action_t + air_time_s * 0.40 + fall_delay_s * 0.20
            if lock_t > 0.85:
                dodge_pause_s = min(0.98, dodge_pause_s + min(0.24, (lock_t - 0.85) * 0.22))
            if is_off_travel:
                dodge_pause_s = min(1.05, dodge_pause_s + 0.10)

        if stats.cannot_dodge_roll or execution_profile == "forced_mistake":
            return 0.0, dodge_pause_s

        base_p = EXECUTION_PROFILES.get(execution_profile, 0.86)
        ms_adj = max(-0.08, min(0.08, (ms_mod - 1.0) * 0.20))
        travel_adj = 0.0
        if is_off_travel:
            if arch in ("charge_slam", "flicker_blink"):
                travel_adj -= 0.05
            else:
                travel_adj -= 0.04 + (0.02 if air_time_s >= 0.55 else 0.0)
        else:
            if is_evasive_backflip:
                travel_adj += 0.05
            elif is_evasive_blink:
                travel_adj += 0.04
            elif is_evasive_leap:
                travel_adj += 0.03
            elif travel == "lunge" and 0.0 < range_m <= 3.5 and lunge_m >= 0.5:
                travel_adj -= 0.02
        if has_blink_buff and not is_evasive_blink:
            travel_adj += 0.03

        commit_pen = 0.0
        if is_stationary_channel:
            commit_pen += 0.08
        elif not is_passive_dmg:
            eff_commit = action_t + air_time_s * 0.50 + fall_delay_s * 0.25
            if eff_commit > 0.85:
                commit_pen += min(0.08, (eff_commit - 0.85) * 0.08)
        # Melee exposure: offensive melee-commitment travel NEVER skips melee exposure!
        if not is_passive_dmg and not is_evasive_backflip and (is_off_travel or (0.0 < range_m <= 2.8)):
            commit_pen += 0.04
        # Mobile strafing while acting only helps non-offensive-travel skills
        if not is_passive_dmg and not is_off_travel and geo_move_mult >= 0.50 and travel != "lunge":
            commit_pen = max(0.0, commit_pen - min(0.03, (geo_move_mult - 0.40) * 0.05))
        dodge_p = max(0.50, min(0.96, base_p + ms_adj + travel_adj - commit_pen))
        return dodge_p, dodge_pause_s

    is_passive_dmg = (
        ("minion" in mg_tags)
        or ("totem" in mg_tags)
        or (stats.total_dot_dps > stats.effective_dps * 0.55 and "duration" in mg_tags)
    )
    # PoB exposes this speed only for skills usable while moving. A sustained
    # mobile attack still pays melee exposure and an ordinary dodge interruption.
    mobile_channel = {"channelling", "sustained"} <= mg_tags and stats.moving_skill_speed > 0
    if mobile_channel:
        ms_mod = stats.moving_skill_speed
    is_melee_travel = ("travel" in mg_tags) and bool(mg_tags & {"melee", "slam"})
    is_stationary_channel = (
        ("channelling" in mg_tags and "travel" not in mg_tags and not mobile_channel)
        or "lengthy charging" in desc_low
        or mlow in ("flameblast", "plasma blast", "snipe")
    )
    # Offensive melee travel skills (e.g. Stampede, Shield Charge, Leap Slam, Flicker Strike)
    # do NOT skip melee exposure and do NOT receive evasive travel dodge credit.
    is_pure_melee = is_melee_travel or (("melee" in mg_tags) and not (mg_tags & {"projectile", "slam"}))
    blink_enabled = ("blink" in buffs_low) and float(getattr(stats, "blink_cooldown", 0.0) or 0.0) > 0.0
    has_evasive_travel = ((blink_enabled and _blink_credit("evasive_travel", 1.0))
                          or (("travel" in mg_tags) and not is_melee_travel))

    # Dodging costs DPS uptime depending on whether the build keeps dealing damage while moving
    if is_passive_dmg:
        dodge_pause_s = 0.10
    elif is_stationary_channel and not charge_apart:
        dodge_pause_s = 1.15
    else:
        dodge_pause_s = max(0.35, min(0.75, 0.65 - max(0.0, ms_mod - 1.0) * 0.35))
        if is_melee_travel:
            dodge_pause_s = min(0.95, dodge_pause_s + 0.10)

    if stats.cannot_dodge_roll or execution_profile == "forced_mistake":
        return 0.0, dodge_pause_s

    base_p = EXECUTION_PROFILES.get(execution_profile, 0.86)
    ms_adj = max(-0.08, min(0.08, (ms_mod - 1.0) * 0.20))
    travel_adj = 0.03 if has_evasive_travel else (-0.04 if is_melee_travel else 0.0)
    commit_pen = 0.0
    if is_stationary_channel:
        commit_pen += 0.08
    elif not is_passive_dmg and float(stats.speed or 1.0) < 0.80:
        commit_pen += 0.05
    if is_pure_melee:
        commit_pen += 0.03

    dodge_p = max(0.50, min(0.96, base_p + ms_adj + travel_adj - commit_pen))
    return dodge_p, dodge_pause_s


def _build_telegraph_dodge_profile(
    stats: BuildStats,
    main_gem: GemInfo | None,
    *,
    execution_profile: str = "competent",
    geometry: Any | None = None,
    partner_geometry: Any | None = None,
    charge_apart: bool = False,
) -> tuple[float, float]:
    """Compute (telegraph_dodge_prob, dodge_dps_pause_seconds) using the SAME player execution baseline
    for Softcore and Hardcore, modified strictly by the build's real mobility & action commitment.
    With `charge_apart` the pause holds the way only, and the caller counts the charge that a dodge interrupts."""
    main_p, main_pause = _single_skill_dodge_profile(
        stats, main_gem,
        execution_profile=execution_profile, geometry=geometry, charge_apart=charge_apart,
    )
    if partner_geometry is None or not str(getattr(partner_geometry, "archetype", "") or ""):
        return main_p, main_pause
    part_p, part_pause = _single_skill_dodge_profile(
        stats, None,
        execution_profile=execution_profile, geometry=partner_geometry,
    )
    if stats.cannot_dodge_roll or execution_profile == "forced_mistake":
        return 0.0, round(0.55 * main_pause + 0.45 * part_pause, 4)
    # In a 2-button boss rotation, an offensive-commitment partner exposes the player on its action share.
    dodge_p = (0.50 * main_p + 0.50 * part_p) if part_p < main_p else (0.65 * main_p + 0.35 * part_p)
    dodge_pause_s = 0.55 * main_pause + 0.45 * part_pause
    return max(0.50, min(0.96, dodge_p)), dodge_pause_s


# PoE2 1.0.1 BlinkPlayer (GE#427, SS#536) Lv20 constants: 3.5s base CD, 4.9m distance, 0.70s base cast time.
BLINK_COOLDOWN = 3.5
BLINK_TRAVEL_DISTANCE_M = 4.9
BLINK_BASE_CAST_TIME_S = 0.70


def _blink_map_move_speed_mult(stats: BuildStats, base_move_speed: float = 3.7) -> float:
    """PoE2 1.0.1 kinematic upper bound for Blink inter-pack traversal speed.

    Post-cast cooldown cycle ratio: (d_blink + v * cd) / (v * (cd + t_cast)).
    Returns 1.0 when Blink is disabled (blink_cooldown <= 0) or walking is at least as fast.
    """
    cd = float(getattr(stats, "blink_cooldown", 0.0) or 0.0)
    if cd <= 0.0:
        return 1.0
    v = max(2.0, float(base_move_speed) * max(0.6, float(getattr(stats, "move_speed_mod", 1.0) or 1.0)))
    t_cast = float(getattr(stats, "blink_cast_time", 0.0) or 0.0)
    if t_cast <= 0.0:
        t_cast = BLINK_BASE_CAST_TIME_S
    d_blink = float(getattr(stats, "blink_travel_distance", 0.0) or 0.0)
    if d_blink <= 0.0:
        d_blink = BLINK_TRAVEL_DISTANCE_M
    ratio = (d_blink + v * cd) / (v * (cd + t_cast))
    return max(1.0, ratio)


def _blink_credit(component: str, amount: float) -> bool:
    """A Blink gem name is not a use schedule. Official runs get no travel or dodge credit from it."""
    return _official_credit.allowed("blink_roll_availability", component, actor="Blink", action="reposition", amount=amount,
                                    source="sim")


def _ghost_dance_params(
    has_ghost_dance: bool,
    stats: BuildStats,
    cooldown_mult: float = 1.0,
) -> tuple[float, int, bool]:
    """Return `(interval_s, cap, timer_runs_at_cap)` for Ghost Dance.

    Reads the gem-level + CDR interval (`ghost_shroud_interval`) and stack cap (`ghost_shroud_cap`)
    witnessed by PoB2 (falling back to L20 `10.1 s` / `3` shrouds for synthetic `BuildStats`),
    divides by Waystone `Less Cooldown Recovery Rate` (`cooldown_mult`), and pauses the shroud timer
    at cap in Official mode unless `ghost_dance_shroud_recovery/loss_and_timer` is allowed.
    """
    base_interval = float(getattr(stats, "ghost_shroud_interval", 0.0) or 0.0)
    if base_interval <= 0.0:
        base_interval = 10.1
    cd_m = float(cooldown_mult) if cooldown_mult and cooldown_mult > 0.0 else 1.0
    if cd_m < 0.25:
        cd_m = 0.25
    interval = base_interval / cd_m
    cap = int(getattr(stats, "ghost_shroud_cap", 0) or 0)
    if cap <= 0:
        cap = 3
    if not has_ghost_dance:
        return interval, cap, False
    runs_at_cap = _official_credit.allowed(
        "ghost_dance_shroud_recovery",
        "loss_and_timer",
        actor="Ghost Dance",
        action="cap_timer",
        source="sim",
    )
    return interval, cap, runs_at_cap


def _opening_shrouds(has_ghost_dance, carry=None, cap: int = 3):
    """Shrouds held on entry. Carried state is used as given. Otherwise the stock is unknown, so
    official runs start at zero and earn shrouds at the client interval."""
    if carry is not None and "ghost_shrouds" in carry:
        return int(carry["ghost_shrouds"])
    if not has_ghost_dance:
        return 0
    shroud_cap = int(cap) if cap and cap > 0 else 3
    full = _official_credit.allowed(
        "ghost_dance_shroud_recovery", "opening_stock", actor="Ghost Dance", action="encounter_start",
        amount=float(shroud_cap), unit="shrouds", source="sim",
    )
    return shroud_cap if full else 0


@dataclass(frozen=True)
class ConvalescenceProbe:
    """Explicit, isolated mana-only encounter replay. Never supplied by build scoring.

    Use the granted action's effective outputs, including CastRate rather
    than cooldown-limited Speed. A reservation name alone cannot authorize it.
    """
    mana_cost: float
    cast_rate: float
    duration: float
    cooldown: float
    legal_reservation: bool
    enabled_action: bool
    life_cost: float = 0.0
    es_cost: float = 0.0

    def available(self, stats: BuildStats) -> bool:
        return (self.legal_reservation and self.enabled_action
                and self.life_cost == self.es_cost == 0
                and stats.spirit_unreserved >= 0
                and not (stats.blood_magic or stats.has_infernal_flame)
                and any(b.lower() == "convalescence" for b in stats.active_buffs or ())
                and all(math.isfinite(x) and x > 0
                        for x in (self.mana_cost, self.cast_rate, self.duration, self.cooldown)))


# SupportBlasphemyPlayer L20 applies -41% less Curse Effect (`Stats[16094] = -41` -> 0.59x magnitude).
_BLASPHEMY_CURSE_EFFECT_MULT = 0.59
_UNTARGETABLE_MINION_NAMES: frozenset[str] = frozenset({"ravenous swarm", "mist raven"})
_SINGLE_STATIONARY_TOTEM_NAMES: frozenset[str] = frozenset({"dark effigy", "mortar cannon", "spell totem"})
_LONE_COMPANION_NAMES: frozenset[str] = frozenset({"tamed companion", "wild protector"})


def _curse_effective_uptime(
    stats: BuildStats,
    buffs_low: set[str] | frozenset[str],
    curse_name: str,
    *,
    aura_up: float,
    hoc_up: float,
    hand_up: float,
) -> tuple[float, bool]:
    """Return `(effective_uptime_times_effect, via_blasphemy)` for one specific curse.

    Checks `stats.blasphemy_curses` per-curse so an unrelated Blasphemy aura (e.g. Blasphemy +
    Temporal Chains under Whispers of Doom) never inflates a manual curse, and multiplies
    Blasphemy-delivered curses by SupportBlasphemyPlayer's L20 -41% less Curse Effect (`0.59x`).
    """
    if getattr(stats, "cannot_apply_curses", False) or curse_name not in buffs_low:
        return 0.0, False
    blasp_list = {
        str(c).strip().lower() for c in (getattr(stats, "blasphemy_curses", None) or ()) if c
    }
    via_blasp = ("blasphemy" in buffs_low) and ((curse_name in blasp_list) or (not blasp_list))
    if via_blasp:
        return aura_up * _BLASPHEMY_CURSE_EFFECT_MULT, True
    if "hand of chayula" in buffs_low:
        return hoc_up, False
    return hand_up, False


def _has_credited_blasphemy_qol(stats: BuildStats, buffs_low: set[str] | frozenset[str]) -> bool:
    """Return True when Blasphemy automates at least one credited curse (not unverified Temporal Chains alone)."""
    if getattr(stats, "cannot_apply_curses", False) or "blasphemy" not in buffs_low:
        return False
    tc_ok = _official_credit.allowed("temporal_chains_slow", "share_packs")
    credited = _ACTIVE_OFFENSIVE_CURSES | {"enfeeble"} | ({"temporal chains"} if tc_ok else set())
    blasp_list = {
        str(c).strip().lower() for c in (getattr(stats, "blasphemy_curses", None) or ()) if c
    }
    if blasp_list:
        return bool(blasp_list & credited)
    return bool(buffs_low & credited)


def _is_eligible_meatshield(
    gem: GemInfo | None,
    stats: BuildStats,
    buffs_low: set[str] | frozenset[str],
    tags: set[str],
) -> bool:
    """Return True only for targetable multi-body minion armies or taunting/multi totems.

    Excludes untargetable minions (`Ravenous Swarm`, `Mist Raven`, `MinionsAreUndamagable`),
    single stationary non-taunting totems (`Dark Effigy`, `Mortar Cannon`, `Spell Totem`),
    and lone `count <= 1` Companions (`Tamed Companion`, `Wild Protector`).
    """
    gem_name_low = str(getattr(gem, "name", "") or "").strip().lower() if gem is not None else ""
    desc_low = str(getattr(gem, "description", "") or "").strip().lower() if gem is not None else ""
    gem_stypes = set(getattr(gem, "skill_types", ()) or ()) if gem is not None else set()
    is_untargetable = (
        gem_name_low in _UNTARGETABLE_MINION_NAMES
        or "MinionsAreUndamagable" in gem_stypes
        or "untargetable" in desc_low
        or "undamageable" in desc_low
    )
    is_lone_companion = (
        (gem_name_low in _LONE_COMPANION_NAMES or "companion" in tags)
        and int(getattr(stats, "active_minion_limit", 0) or 0) <= 1
    )
    has_totem_taunt = ("taunt" in desc_low) or any("taunt" in b for b in buffs_low)
    is_single_non_taunting_totem = (
        "totem" in tags
        and not has_totem_taunt
        and (gem_name_low in _SINGLE_STATIONARY_TOTEM_NAMES or float(getattr(stats, "active_totem_limit", 0.0) or 0.0) <= 1.0)
    )
    return (
        (("minion" in tags) and not is_untargetable and not is_lone_companion)
        or (("totem" in tags) and not is_single_non_taunting_totem)
    )


class _PreparedBossSetup:
    """Build-invariant boss encounter parameters shared across encounters in a single suite."""

    __slots__ = (
        "stats", "main_gem", "ps", "dt",
        "base_deflect_eff", "max_deflect_eff", "base_es_delay", "chaos_es_mult",
        "max_life", "max_life_overleech", "max_es", "mom_frac", "unreserved_mana", "max_mana",
        "pool", "chaos_pool", "normal_chaos_es",
        "block_p", "spell_block_p", "dmg_taken_on_block",
        "deflect_p", "deflect_eff", "deflect_mult",
        "armour_ele_pct", "default_min_ele_res", "chaos_res_frac", "chaos_immune",
        "buffs_low", "has_ghost_dance", "ghost_shroud_base_interval", "ghost_shroud_cap", "ghost_timer_runs_at_cap",
        "conv", "remnant_rule",
        "has_life_remnants", "has_time_of_need", "has_alchemist_boon",
        "meta_dps_mult", "base_boss_interval_mult", "base_enfeeble_dmg_mult",
        "es_delay_cfg", "es_recharge_base", "life_recharge_base", "es_cap",
        "blood_magic", "eternal_life", "eternal_youth",
        "lf", "mf", "lf_regen", "mf_regen", "life_flask_base", "mana_flask_total",
        "es_cost_drain_ps", "self_ignite_dps", "has_infernal_flame", "max_infernal_flame",
        "charged", "ailments", "has_blink", "blink_cd",
        "slam_dodge_p", "dodge_pause_s",
        "stagger_pct", "stagger_delay_s", "stagger_echo_ratio", "stagger_is_dot",
        "is_passive_dmg", "is_melee_boss", "kite_avoid_p",
        "casts_this_tick", "es_sacrifice_ps", "es_loss_ps", "raw_skill_cost", "mana_needed",
        "pays_es", "es_pause", "base_uptime_no_mob",
        "life_spend_ps", "hit_dps_boss", "arena_chaos_mult",
        "mana_gain", "upkeep", "burn", "mana_flask_at", "life_flask_at", "mana_flask_rate",
        "damage_tick", "ailment_tick", "flows", "uses", "life_remnant_gain",
        "phys_mh", "chaos_mh", "phys_taken", "chaos_taken",
        "cc_duration_s", "cc_rate_per_s",
        "no_life_flask_recovery", "life_regen_pos", "es_regen_val", "es_leech_val",
        "life_gain_base", "life_leech_val", "life_leech_overflow",
        "evasion_ghost_base", "es_sac_thresh", "es_sac_div", "fire_nuke_mult", "crit_chance",
        "evade_cache", "ele_cache", "opening_shrouds_no_carry", "native_cache", "clips",
    )

    def __init__(
        self,
        stats: BuildStats,
        main_gem: GemInfo | None,
        combo_rotation_mult: float,
        ps: str,
        has_life_remnants: bool,
        execution_profile: str,
        conv_probe: ConvalescenceProbe | None,
        main_geometry: Any | None,
        partner_geometry: Any | None,
        group_witnesses: Any | None = None,
    ) -> None:
        self.stats = stats
        self.main_gem = main_gem
        self.ps = ps
        gc = _constants()
        self.base_deflect_eff = float(gc.get("baseDeflectEffect", 40.0))
        self.max_deflect_eff = float(gc.get("maxDeflectEffect", 100.0))
        self.base_es_delay = float(gc.get("baseEsRechargeDelay", 4.0))
        _cm = float(gc.get("chaosEsDamageMult", 2.0))
        self.chaos_es_mult = _cm if _cm > 1.0 else 1.0

        dt = 0.25
        self.dt = dt
        max_life = _effective_max_life(stats)
        max_es = max(0.0, stats.energy_shield)
        mom_frac = min(1.0, max(0.0, float(getattr(stats, "mind_over_matter_pct", 0.0) or 0.0) / 100.0))
        unreserved_mana = max(0.0, float(getattr(stats, "mana_unreserved", 0.0) or 0.0))
        max_mana = unreserved_mana
        pool = max_life + max_es + (max_mana * mom_frac)
        chaos_pool = _chaos_hit_pool(stats, pool)
        normal_chaos_es = getattr(stats, "chaos_not_double_es_damage", False)
        self.max_life = max_life
        self.max_life_overleech = max_life * (1.5 if stats.life_leech_overflow else 1.0)
        self.max_es = max_es
        self.mom_frac = mom_frac
        self.unreserved_mana = unreserved_mana
        self.max_mana = max_mana
        self.pool = pool
        self.chaos_pool = chaos_pool
        self.normal_chaos_es = normal_chaos_es

        self.block_p, self.spell_block_p, self.dmg_taken_on_block = _effective_block_probs(stats)
        deflect_p = _additional_deflect_chance(stats)
        self.deflect_p = deflect_p
        deflect_eff = float(stats.deflect_effect) if float(getattr(stats, "deflect_effect", 0.0) or 0.0) > 0.0 else self.base_deflect_eff
        self.deflect_eff = deflect_eff
        self.deflect_mult = max(0.0, 1.0 - max(0.0, min(self.max_deflect_eff, deflect_eff)) / 100.0)
        self.armour_ele_pct = max(0.0, float(getattr(stats, "armour_applies_to_ele_pct", 0.0) or 0.0))
        self.default_min_ele_res = min(stats.fire_res, stats.cold_res, stats.lightning_res)
        chaos_res_frac = min(0.90, max(-0.60, float(stats.chaos_res) / 100.0))
        chaos_immune = bool(getattr(stats, "chaos_immune", False))
        self.chaos_res_frac = chaos_res_frac
        self.chaos_immune = chaos_immune

        buffs_low = delivery_buffs(stats)
        self.buffs_low = buffs_low
        self.has_ghost_dance = "ghost dance" in buffs_low
        self.ghost_shroud_base_interval, self.ghost_shroud_cap, self.ghost_timer_runs_at_cap = _ghost_dance_params(
            self.has_ghost_dance, stats, 1.0
        )
        conv = conv_probe
        if conv is not None and not conv.available(stats):
            conv = None
        self.conv = conv
        remnant_rule = getattr(stats, "mana_remnants", None)
        if remnant_rule and not _combat_mechanics.training_verified("mana_remnants_boss_collection"):
            remnant_rule = None
        self.remnant_rule = remnant_rule
        has_life_remnants = bool(has_life_remnants or "life remnants" in buffs_low)
        self.has_life_remnants = has_life_remnants
        self.has_time_of_need = "time of need" in buffs_low
        meta_dps_mult = honest_meta_dps_multiplier(main_gem, stats, group_witnesses=group_witnesses)
        self.meta_dps_mult = meta_dps_mult
        tc_boss_eff, tc_boss_blasp = _curse_effective_uptime(
            stats, buffs_low, "temporal chains", aura_up=1.0, hoc_up=0.88, hand_up=0.72
        )
        has_temp_chains_boss = (
            tc_boss_eff > 0.0
            and _official_credit.allowed("temporal_chains_slow", "share_by_hand_boss")
            and (
                (not tc_boss_blasp)
                or _official_credit.allowed("blasphemy_aura_exit", "ranged_uptime")
            )
        )
        enf_boss_eff, _enf_boss_blasp = _curse_effective_uptime(
            stats, buffs_low, "enfeeble", aura_up=1.0, hoc_up=0.88, hand_up=0.72
        )
        self.base_boss_interval_mult = (1.0 + 0.15 * tc_boss_eff) if has_temp_chains_boss else 1.0
        self.base_enfeeble_dmg_mult = (1.0 - 0.11 * enf_boss_eff) if enf_boss_eff > 0.0 else 1.0

        self.es_delay_cfg = max(0.5, min(10.0, stats.es_recharge_delay if stats.es_recharge_delay > 0 else self.base_es_delay))
        self.es_recharge_base = max(0.0, stats.es_recharge_rate) if getattr(stats, "es_recharge_applies_to_es", True) else 0.0
        self.life_recharge_base = max(0.0, getattr(stats, "life_recharge", 0.0)) if getattr(stats, "es_recharge_applies_to_life", False) else 0.0
        self.es_cap = max_es  # PoE2 0.5 Grim Feast no longer grants ES overflow
        blood_magic = bool(getattr(stats, "blood_magic", False))
        eternal_life = bool(getattr(stats, "eternal_life", False))
        eternal_youth = bool(
            getattr(stats, "eternal_youth", False)
            or (getattr(stats, "es_recharge_applies_to_life", False) and not getattr(stats, "es_recharge_applies_to_es", True))
        )
        self.blood_magic = blood_magic
        self.eternal_life = eternal_life
        self.eternal_youth = eternal_youth
        lf = _recovery_flask(stats, "life")
        mf = _recovery_flask(stats, "mana")
        self.lf = lf
        self.mf = mf
        boon_present = ("alchemist's boon" in buffs_low) or (lf.alchemists_boon_regen > 0.0) or (mf.alchemists_boon_regen > 0.0)
        self.has_alchemist_boon = boon_present and _official_credit.allowed(
            "alchemists_boon_passive_charge_income", "income")
        self.lf_regen = lf.regen + (lf.alchemists_boon_regen if self.has_alchemist_boon else 0.0)
        self.mf_regen = mf.regen + (mf.alchemists_boon_regen if self.has_alchemist_boon else 0.0)
        self.life_flask_base = lf.amount * (0.5 if eternal_youth else 1.0)
        self.mana_flask_total = mf.amount
        self.es_cost_drain_ps = stats.effective_es_drain_per_sec(max(0.2, stats.speed))
        self.self_ignite_dps = (
            (max_life + max_es) * 0.15 * max(0.10, 1.0 - min(90.0, stats.fire_res) / 100.0) * min(1.0, max(0.0, stats.crit_chance) / 25.0)
            if getattr(stats, "self_ignite_on_crit", False) and stats.crit_chance >= 5.0
            else 0.0
        )
        has_infernal_flame = bool(getattr(stats, "has_infernal_flame", False))
        self.has_infernal_flame = has_infernal_flame
        self.max_infernal_flame = max(20.0, 2.0 * max(float(stats.mana or 0.0), unreserved_mana))

        # What burns on by itself has a clock of its own. The rest of the damage needs the player at work.
        charged = main_gem is not None and main_gem.name in CHARGED_SKILLS and stats.speed > 0.05
        ailments = 0.0
        if stats.burn is None and min(stats.first_ailment_dps, stats.ailment_seconds) > 0 and stats.speed > 0.05:
            ailments = max(0.0, min(stats.ailment_dps, stats.total_dot_dps, stats.effective_dps))
        working = replace(stats, total_dot_dps=stats.total_dot_dps - ailments) if ailments else stats
        self.charged = charged
        self.ailments = ailments
        # Same competent player execution across SC & HC, adjusted by build mobility & attack commitment
        self.blink_cd = max(0.0, float(getattr(stats, "blink_cooldown", 0.0) or 0.0))
        self.has_blink = ("blink" in {str(b).lower() for b in (stats.active_buffs or ())}) and self.blink_cd > 0.0
        self.slam_dodge_p, self.dodge_pause_s = _build_telegraph_dodge_profile(
            working, main_gem,
            execution_profile=execution_profile, geometry=main_geometry, partner_geometry=partner_geometry,
            charge_apart=charged,
        )
        stagger_pct = max(0.0, min(75.0, float(stats.stagger_delay_pct or 0.0)))
        self.stagger_pct = stagger_pct
        self.stagger_delay_s = max(0.5, float(stats.stagger_delay_seconds or 0.0)) if stagger_pct > 0 else 0.0
        self.stagger_echo_ratio = (stagger_pct / max(1.0, 100.0 - stagger_pct)) if stagger_pct > 0 else 0.0
        self.stagger_is_dot = bool(stats.stagger_is_dot)
        mg_tags = set(main_gem.tags) if main_gem is not None else set()
        self.is_passive_dmg = (
            ("minion" in mg_tags)
            or ("totem" in mg_tags)
            or (
                working.total_dot_dps > stats.effective_dps * 0.55
                and "duration" in mg_tags
                and "channelling" not in mg_tags
                and stats.burn is None
            )
        )
        ms_bonus = max(0.0, stats.move_speed_mod - 1.0) * 0.35
        boss_meatshield_ok = (
            _is_eligible_meatshield(main_gem, stats, buffs_low, mg_tags)
            and _official_credit.allowed(
                "minion_deaths_in_boss_fights",
                "boss_target_share",
                actor=main_gem.name if main_gem is not None else "Minion",
                source="sim",
            )
        )
        ranged_kite_fallback = min(0.58, 0.38 + ms_bonus)

        def _boss_kite_and_melee(geo: Any, tags: set[str]) -> tuple[bool, float]:
            g_arch = str(getattr(geo, "archetype", "") or "")
            g_travel = str(getattr(geo, "travel", "") or "")
            g_range = max(0.0, float(getattr(geo, "range_m", 0.0) or 0.0))
            g_move_m = max(0.0, float(getattr(geo, "move_mult", 1.0) or 0.0))
            g_backflip = _credited_backflip_m(geo)
            g_off_travel = _is_offensive_melee_travel(geo, tags)
            g_melee = g_off_travel or (
                g_arch not in ("minion_pack", "totem_summon") and 0.0 < g_range <= 3.5
            )
            if g_arch in ("minion_pack", "totem_summon"):
                return False, (min(0.68, 0.50 + ms_bonus) if boss_meatshield_ok else ranged_kite_fallback)
            if g_off_travel:
                return True, max(0.14, min(0.36, 0.18 + ms_bonus * 0.75))
            range_frac = max(0.0, min(1.0, (g_range - 2.0) / 7.0))
            base_kite = 0.22 + 0.18 * range_frac
            if g_backflip >= 0.8 or (g_travel == "blink" and g_arch != "flicker_blink"):
                base_kite += 0.06
            if g_move_m >= 0.45 and g_travel != "lunge":
                base_kite += min(0.04, (g_move_m - 0.40) * 0.06)
            return g_melee, max(0.16, min(0.62, base_kite + ms_bonus * (0.85 if g_range <= 3.0 else 1.0)))

        if main_geometry is not None and str(getattr(main_geometry, "archetype", "") or ""):
            is_melee_boss, kite_avoid_p = _boss_kite_and_melee(main_geometry, mg_tags)
        elif "minion" in mg_tags or "totem" in mg_tags:
            is_melee_boss = False
            kite_avoid_p = min(0.68, 0.50 + ms_bonus) if boss_meatshield_ok else ranged_kite_fallback
        elif ("melee" in mg_tags) and ("projectile" not in mg_tags):
            is_melee_boss = True
            kite_avoid_p = min(0.42, 0.22 + ms_bonus * 0.85)
        else:
            is_melee_boss = False
            kite_avoid_p = ranged_kite_fallback

        if partner_geometry is not None and str(getattr(partner_geometry, "archetype", "") or ""):
            p_melee, p_kite = _boss_kite_and_melee(partner_geometry, set())
            if _is_offensive_melee_travel(partner_geometry, set()):
                is_melee_boss = True
                kite_avoid_p = min(kite_avoid_p, 0.50 * kite_avoid_p + 0.50 * p_kite)
            else:
                is_melee_boss = is_melee_boss or p_melee
                if (getattr(main_geometry, "granted_effect_id", "") == "ShieldWallPlayer"
                        and partner_geometry.archetype == "fissure_line"):
                    kite_avoid_p = min(kite_avoid_p, p_kite)
                else:
                    kite_avoid_p = 0.60 * kite_avoid_p + 0.40 * p_kite

        self.is_melee_boss = is_melee_boss
        self.kite_avoid_p = kite_avoid_p

        sg_boss = _rotation_optimizer.shotgun_overlap_factor(
            stats.projectile_count,
            can_shotgun=bool(not getattr(stats, "projectiles_not_fired", False) and (getattr(stats, "can_shotgun", False) or stats.skill_flags.get("merging"))),
            projectiles_not_fired=bool(getattr(stats, "projectiles_not_fired", False)),
            spread_std_dev=float(getattr(stats, "spread_std_dev", 0.0) or 0.0),
            target="pinnacle",
            main_gem=main_gem,
        )
        sk_up_boss = _skill_boss_uptime_factor(main_gem, stats, hits_only=ailments > 0)
        if (
            main_gem is not None
            and "payoff" in mg_tags
            and sk_up_boss == 0.72
            and (
                (not getattr(stats, "projectiles_not_fired", False) and bool(getattr(stats, "can_shotgun", False)))
                or float(combo_rotation_mult) != 1.0
            )
        ):
            sk_up_boss = 1.0
        cadence = sk_up_boss * max(0.0, min(1.0, float(combo_rotation_mult)))
        if stats.skill_flags.get("paid_contact_cycle"):
            sg_boss = cadence = 1.0
        is_passive_tick = ("totem" in mg_tags) or (
            working.total_dot_dps > stats.effective_dps * 0.55
            and "duration" in mg_tags
            and "channelling" not in mg_tags
            and stats.burn is None
        )
        eff_cast_spd = min(0.45, max(0.2, stats.speed)) if is_passive_tick and not stats.placement_share else max(0.2, stats.speed)
        self.casts_this_tick = eff_cast_spd * dt
        self.es_sacrifice_ps = stats.es_sacrifice_per_sec(eff_cast_spd)
        self.es_loss_ps = stats.es_loss_per_sec(eff_cast_spd) if hasattr(stats, "es_loss_per_sec") else 0.0
        raw_skill_cost = stats.effective_mana_drain_per_sec(eff_cast_spd) * dt
        self.raw_skill_cost = raw_skill_cost
        mana_needed = 0.0 if (blood_magic or has_infernal_flame) else raw_skill_cost
        self.mana_needed = mana_needed
        base_up = 0.94 if is_passive_tick else (0.84 + max(0.0, stats.move_speed_mod - 1.0) * 0.25)
        pays_es = stats.es_cost > 0 or stats.es_per_second_cost > 0
        self.pays_es = pays_es
        if pays_es:
            cadence = min(1.0, cadence / max(0.01, stats.es_share))
            self.es_pause = max(1.0, _rotation_optimizer.energy_shield_plan(stats)[1])
        else:
            self.es_pause = 0.0
        self.base_uptime_no_mob = min(0.97, base_up) * cadence
        self.life_spend_ps = stats.effective_life_drain_per_sec(eff_cast_spd)
        m_ign = _rotation_optimizer.merged_ignite(stats, sg_boss)
        dot_dps_boss = max(0.0, min(stats.effective_dps, max(0.0, stats.total_dot_dps - m_ign)))
        hit_dps_boss = max(0.0, stats.effective_dps - dot_dps_boss)
        _spd_after_hit = float(getattr(stats, "speed_after_hit", 1.0) or 1.0)
        if _spd_after_hit < 0.9999 and not _official_credit.allowed(
            "not_hit_recently_share", "gaps", actor="of Ulaman", action="boss_dps", source="sim",
        ):
            hit_dps_boss *= max(0.25, _spd_after_hit)
        self.hit_dps_boss = hit_dps_boss
        delivered_dps_base = max(0.0, (hit_dps_boss * sg_boss + dot_dps_boss) * meta_dps_mult)

        merged = min(ailments, m_ign)
        ailments_base = min(delivered_dps_base, (ailments - merged + merged * sg_boss) * meta_dps_mult)
        delivered_dps_base -= ailments_base

        self.arena_chaos_mult = 0.0 if chaos_immune else max(0.10, 1.0 - chaos_res_frac)

        mana_gain = (max(0.0, stats.mana_regen) + max(0.0, stats.mana_leech_rate)
                     + max(0.0, stats.mana_on_hit_rate)) * dt
        if blood_magic or has_infernal_flame:
            upkeep = 0.0
        elif stats.burn:
            # Only exclude the upkeep already paid by Incinerate's own fuel spender; keep other Curse/Offering upkeep!
            sp_upkeep = float(getattr(stats.burn, "spender_upkeep_mana", 0.0) or 0.0)
            upkeep = max(0.0, stats.upkeep_mana - sp_upkeep) * dt
        else:
            upkeep = stats.upkeep_mana * dt
        mana_gain -= upkeep
        self.mana_gain = mana_gain
        self.upkeep = upkeep
        burn = stats.burn
        self.burn = burn
        self.mana_flask_at = max(mana_needed, max_mana * 0.30, burn.cost if burn else 0.0)
        self.life_flask_at = max_life * 0.60
        self.mana_flask_rate = self.mana_flask_total * (1 - mf.instant) / mf.duration
        self.damage_tick = delivered_dps_base * dt
        self.ailment_tick = ailments_base * dt
        self.flows = 0.0 if charged else 1.0
        self.uses = _UseClock(main_gem, stats, ailments, charged, dt) if ailments or charged else None
        life_remnant_gain = 0.0
        _eff_dps_lr = float(getattr(stats, "effective_dps", 0.0) or 0.0)
        _tot_dps_lr = float(getattr(stats, "total_dps", 0.0) or 0.0)
        _dot_dps_lr = float(getattr(stats, "total_dot_dps", 0.0) or 0.0)
        _has_hit_dmg = _tot_dps_lr > 0.0 or (_eff_dps_lr > 0.0 and _dot_dps_lr < _eff_dps_lr)
        _can_hit_remnants = (
            not stats.skill_flags.get("fakeHit")
            and _has_hit_dmg
            and not (mg_tags & {"minion", "totem", "trap"})
        )
        if (
            has_life_remnants
            and not chaos_immune
            and stats.hit_chance > 0
            and _can_hit_remnants
            and _combat_mechanics.training_verified("life_remnants_collection")
            and _official_credit.allowed(
                "life_remnants_collection", "boss_collection", actor="Life Remnants", source="sim"
            )
        ):
            life_remnant_gain = LIFE_REMNANT / 3.0 * _official_credit.cautious_rate("life_remnants_collection") * dt
        self.life_remnant_gain = life_remnant_gain

        phys_mh = max(1.0, stats.phys_max_hit)
        ele_mh_fallback = max(1.0, stats.min_ele_max_hit)
        chaos_mh = float(stats.chaos_max_hit) if float(stats.chaos_max_hit or 0.0) > 1.0 else min(phys_mh, ele_mh_fallback)
        self.phys_mh = phys_mh
        self.chaos_mh = chaos_mh
        self.phys_taken = _prepare_mitigation(phys_mh, pool, armour=stats.armour, is_phys=True)
        self.chaos_taken = _prepare_mitigation(chaos_mh, chaos_pool) if float(stats.chaos_max_hit or 0.0) > 1.0 else None

        freeze_buildup = max(
            float(getattr(stats, "freeze_buildup_avg", 0.0) or 0.0),
            float(getattr(stats, "freeze_chance", 0.0) or 0.0),
        )
        electrocute_buildup = float(getattr(stats, "electrocute_buildup_avg", 0.0) or 0.0)
        heavy_stun_buildup = float(getattr(stats, "heavy_stun_buildup_avg", 0.0) or 0.0)
        has_electrocute = (not getattr(stats, "cannot_electrocute", False)) and electrocute_buildup >= 10.0
        has_freeze = (
            not stats.cannot_freeze
            and (not stats.cold_cannot_freeze or stats.lightning_can_freeze)
            and freeze_buildup >= 15.0
        )
        has_heavy_stun = (not getattr(stats, "cannot_stun", False)) and heavy_stun_buildup >= 15.0
        if has_electrocute:
            self.cc_duration_s = 5.0
            self.cc_rate_per_s = 0.065
        elif has_freeze:
            self.cc_duration_s = 4.0
            self.cc_rate_per_s = 0.085 if stats.freeze_chance >= 30.0 else 0.065
        elif has_heavy_stun:
            self.cc_duration_s = 2.0
            self.cc_rate_per_s = 0.060
        else:
            self.cc_duration_s = 0.0
            self.cc_rate_per_s = 0.0

        self.no_life_flask_recovery = bool(stats.no_life_flask_recovery)
        self.life_regen_pos = max(0.0, stats.life_regen)
        self.es_regen_val = stats.es_regen
        self.es_leech_val = stats.es_leech_rate
        self.life_gain_base = max(0.0, stats.life_leech_rate) + max(0.0, stats.life_on_hit_rate)
        self.life_leech_val = stats.life_leech_rate
        self.life_leech_overflow = bool(stats.life_leech_overflow)
        self.evasion_ghost_base = stats.evasion * 0.02
        self.es_sac_thresh = max_es * stats.es_sacrifice_pct_on_cast / 100
        self.es_sac_div = 1 + stats.es_sacrifice_more / 100
        self.fire_nuke_mult = max(0.10, 1.0 - min(90.0, stats.fire_res) / 100.0)
        self.crit_chance = stats.crit_chance
        self.evade_cache: dict[float, tuple[tuple[float, float, float], tuple[float, float, float]]] = {}
        self.ele_cache: dict[str, tuple[float, Any]] = {}
        self.opening_shrouds_no_carry: int | None = None
        self.native_cache: dict[tuple[Any, ...], Any] = {}
        self.clips = _ClipClock.of(stats)

    def get_evade(self, boss_acc: float) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
        cached = self.evade_cache.get(boss_acc)
        if cached is None:
            evade_p = _evasion_avoid_prob(self.stats.evasion, enemy_accuracy=boss_acc, pob_evade_chance=self.stats.evade_chance)
            rh = _HitRecently(self.stats, evade_p, self.deflect_p)
            cached = (rh.calm, rh.hit)
            self.evade_cache[boss_acc] = cached
        return cached

    def get_ele(self, ele_key: str) -> tuple[float, Any, Any]:
        cached = self.ele_cache.get(ele_key)
        if cached is None:
            st = self.stats
            if ele_key:
                min_ele_res = getattr(st, f"{ele_key}_res")
                typed_mh = getattr(st, f"{ele_key}_max_hit")
                ele_mh = max(1.0, typed_mh if typed_mh > 0 else st.min_ele_max_hit)
            else:
                min_ele_res = self.default_min_ele_res
                ele_mh = max(1.0, st.min_ele_max_hit)
            ele_taken = _prepare_mitigation(ele_mh, self.pool, armour=st.armour, is_ele=True,
                                            armour_applies_to_ele_pct=self.armour_ele_pct, ele_res=min_ele_res)
            chaos_taken = self.chaos_taken
            if chaos_taken is None:
                cmh = self.phys_mh if self.phys_mh < ele_mh else ele_mh
                chaos_taken = _prepare_mitigation(cmh, self.chaos_pool)
            cached = (min_ele_res, ele_taken, chaos_taken)
            self.ele_cache[ele_key] = cached
        return cached


@_snapshot_constants
def simulate_boss_encounter(
    stats: BuildStats,
    profile: BossProfile | str = "pinnacle_boss",
    runs: int = 12,
    seed: int = 1337,
    main_gem: GemInfo | None = None,
    combo_rotation_mult: float = 1.0,
    playstyle: str = "softcore",
    has_life_remnants: bool = False,
    *,
    execution_profile: str = "competent",
    initial_state: dict[str, float] | None = None,
    _convalescence_probe: ConvalescenceProbe | None = None,
    extra_portals_override: int | None = None,
    recovery_mult: float = 1.0,
    damage_mult: float = 1.0,
    monster_speed_mult: float = 1.0,
    cooldown_mult: float = 1.0,
    stop_on_death: bool = False,
    main_geometry: Any | None = None,
    partner_geometry: Any | None = None,
    group_witnesses: Any | None = None,
    _prepared: _PreparedBossSetup | None = None,
    _native_ok: bool | None = None,
) -> BossSimReport:
    """Run Monte Carlo tick-by-tick PoE2 boss combat simulations (v3: paused active clocks, build-adjusted dodging, separate Kill TTK)."""
    boss = BOSS_PROFILES[profile] if isinstance(profile, str) else profile
    script = ash.script(boss.script)
    damage_required = boss.hp if script is None else ash.damage_to_kill() if boss.script == "ash" else script.damage_to_kill()
    prep = _prepared
    if prep is None:
        ps = normalize_playstyle(playstyle)
        prep = _PreparedBossSetup(
            stats, main_gem, combo_rotation_mult, ps, has_life_remnants,
            execution_profile, _convalescence_probe, main_geometry, partner_geometry,
            group_witnesses=group_witnesses,
        )
    else:
        ps = prep.ps
    if extra_portals_override is not None:
        _ep = int(extra_portals_override)
        extra_portals = _ep if _ep > 0 else 0
    else:
        extra_portals = int(boss.retries_allowed) if ps == "softcore" else 0
    std_rng = random.Random is _DEFAULT_RANDOM
    rec_m = float(recovery_mult)
    if rec_m < 0.10:
        rec_m = 0.10
    dmg_m = float(damage_mult)
    if dmg_m < 0.25:
        dmg_m = 0.25
    mspd_m = float(monster_speed_mult)
    if mspd_m < 0.50:
        mspd_m = 0.50

    boss_acc = _monster_accuracy(boss.enemy_level, boss.enemy_accuracy)
    rh_calm, rh_hit = prep.get_evade(boss_acc)
    rh_calm_ev, rh_calm_def, rh_calm_t = rh_calm
    rh_hit_ev, rh_hit_def, rh_hit_t = rh_hit
    min_ele_res, ele_taken, chaos_taken = prep.get_ele(script.ele if script else "")

    dt = prep.dt
    max_life = prep.max_life
    max_life_15 = max_life * 1.5
    max_life_overleech = prep.max_life_overleech
    max_es = prep.max_es
    mom_frac = prep.mom_frac
    max_mana = prep.max_mana
    max_mana_15 = 1.5 * max_mana
    pool = prep.pool
    normal_chaos_es = prep.normal_chaos_es
    chaos_es_mult = prep.chaos_es_mult
    block_p = prep.block_p
    spell_block_p = prep.spell_block_p
    dmg_taken_on_block = prep.dmg_taken_on_block
    deflect_mult = prep.deflect_mult
    chaos_immune = prep.chaos_immune
    has_ghost_dance = prep.has_ghost_dance
    cd_m = float(cooldown_mult) if cooldown_mult and cooldown_mult > 0.0 else 1.0
    if cd_m < 0.25:
        cd_m = 0.25
    ghost_shroud_interval = prep.ghost_shroud_base_interval / cd_m
    ghost_shroud_cap = prep.ghost_shroud_cap
    ghost_timer_runs_at_cap = prep.ghost_timer_runs_at_cap
    conv = prep.conv
    remnant_rule = prep.remnant_rule
    has_time_of_need = prep.has_time_of_need
    has_alchemist_boon = prep.has_alchemist_boon
    boss_interval_mult = prep.base_boss_interval_mult / mspd_m
    enfeeble_boss_dmg_mult = prep.base_enfeeble_dmg_mult * dmg_m
    es_delay_cfg = prep.es_delay_cfg
    es_recharge_ps = prep.es_recharge_base * rec_m
    es_recharge_tick = es_recharge_ps * dt
    life_recharge_ps = prep.life_recharge_base * rec_m
    life_recharge_tick = life_recharge_ps * dt
    es_cap = prep.es_cap
    blood_magic = prep.blood_magic
    eternal_life = prep.eternal_life
    lf = prep.lf
    mf = prep.mf
    lf_capacity = lf.capacity
    lf_cost = lf.cost
    lf_duration = lf.duration
    lf_gain = lf.gain
    lf_regen = prep.lf_regen
    lf_instant = lf.instant
    lf_lasts = lf.lasts
    mf_capacity = mf.capacity
    mf_cost = mf.cost
    mf_duration = mf.duration
    mf_gain = mf.gain
    mf_regen = prep.mf_regen
    mf_instant = mf.instant
    mf_lasts = mf.lasts
    life_flask_total = prep.life_flask_base * rec_m
    life_flask_instant_amt = prep.life_flask_base * lf_instant
    mana_flask_total = prep.mana_flask_total
    es_cost_drain_ps = prep.es_cost_drain_ps
    es_cost_drain_tick = es_cost_drain_ps * dt
    self_ignite_dps = prep.self_ignite_dps
    self_ignite_tick = self_ignite_dps * dt
    has_infernal_flame = prep.has_infernal_flame
    max_infernal_flame = prep.max_infernal_flame
    has_blink = prep.has_blink
    blink_cd = prep.blink_cd
    slam_dodge_p = prep.slam_dodge_p
    dodge_pause_s = prep.dodge_pause_s
    stagger_delay_s = prep.stagger_delay_s
    stagger_echo_ratio = prep.stagger_echo_ratio
    stagger_is_dot = prep.stagger_is_dot
    is_passive_dmg = prep.is_passive_dmg
    kite_avoid_p = prep.kite_avoid_p
    casts_this_tick = prep.casts_this_tick
    es_sacrifice_ps = prep.es_sacrifice_ps
    es_sacrifice_tick = es_sacrifice_ps * dt
    es_loss_ps = prep.es_loss_ps
    es_loss_tick = es_loss_ps * dt
    conv_early_end_resumes_cd = bool(
        conv is not None
        and _official_credit.allowed(
            "convalescence_recharge_end", "cooldown_after_early_end",
            actor="Convalescence", source="sim",
        )
    )
    raw_skill_cost = prep.raw_skill_cost
    mana_needed = prep.mana_needed
    pays_es = prep.pays_es
    es_pause = prep.es_pause
    mob_up = boss.mobility_uptime_melee if prep.is_melee_boss else boss.mobility_uptime_ranged
    if is_passive_dmg and mob_up < 0.96:
        mob_up = 0.96
    base_uptime = prep.base_uptime_no_mob * mob_up
    life_spend_ps = prep.life_spend_ps
    life_spend_tick = life_spend_ps * dt
    hit_dps_boss = prep.hit_dps_boss
    no_life_flask_recovery = prep.no_life_flask_recovery
    ton_heal = 628.0 * rec_m
    has_flask_regen = bool(lf_regen or mf_regen)
    if has_flask_regen:
        lf_tick_gain = lf_regen * dt
        mf_tick_gain = mf_regen * dt
    else:
        lf_tick_gain = mf_tick_gain = 0.0

    # Arena sustained DoT mitigation (70% Ele / 30% Chaos)
    _ele_res_c = 90.0 if min_ele_res > 90.0 else min_ele_res
    _aem = 1.0 - _ele_res_c / 100.0
    arena_ele_mult = _aem if _aem > 0.10 else 0.10
    arena_dot_eff_ps = boss.arena_dot_dps * dmg_m * (0.70 * arena_ele_mult + 0.30 * prep.arena_chaos_mult)
    arena_tick = arena_dot_eff_ps * dt

    mana_gain = prep.mana_gain
    upkeep = prep.upkeep
    burn = prep.burn
    mana_flask_at = prep.mana_flask_at
    life_flask_at = prep.life_flask_at
    life_flask_rate = life_flask_total * (1 - lf_instant) / lf_duration
    mana_flask_rate = prep.mana_flask_rate
    life_regen_tick = 0.0 if no_life_flask_recovery else prep.life_regen_pos * rec_m * dt
    es_regen_tick = prep.es_regen_val * rec_m * dt
    es_leech_tick = prep.es_leech_val * rec_m * dt
    life_gain_tick = prep.life_gain_base * rec_m * dt
    leech_tick = prep.life_leech_val * rec_m * dt
    can_overleech = prep.life_leech_overflow and leech_tick > 0.0
    damage_tick = prep.damage_tick
    ailment_tick = prep.ailment_tick
    flows = prep.flows
    uses = prep.uses
    life_remnant_gain = prep.life_remnant_gain
    phys_taken = prep.phys_taken
    cc_duration_s = prep.cc_duration_s
    cc_rate_per_s = prep.cc_rate_per_s
    cc_step = cc_rate_per_s * dt
    ghost_es_rate = prep.evasion_ghost_base * rec_m
    es_sac_thresh = prep.es_sac_thresh
    es_sac_div = prep.es_sac_div
    fire_nuke = (max_life + max_es) * prep.fire_nuke_mult
    crit_chance = prep.crit_chance

    boss_hp_full = boss.hp
    boss_timeout = boss.timeout_seconds
    boss_base_phys = boss.base_phys_hit
    boss_base_ele = boss.base_ele_hit
    boss_base_chaos = boss.base_chaos_hit
    boss_slam_phys = boss.slam_phys
    boss_slam_ele = boss.slam_ele
    boss_slam_chaos = boss.slam_chaos
    boss_post_phase = boss.scripted_post_phase_attack
    eff_boss_hit_interval = boss.hit_interval * boss_interval_mult
    eff_boss_slam_interval = boss.slam_interval * boss_interval_mult
    pool_85 = pool * 0.85
    pool_75 = pool * 0.75
    es_45 = max_es * 0.45
    mana_ok_thresh = mana_needed if mana_needed > 1e-6 else 1e-6
    capped_base_uptime = base_uptime if base_uptime < 0.65 else 0.65
    can_use_mana_flask = (not blood_magic) and (not has_infernal_flame)
    can_use_mana_flask_cond = can_use_mana_flask and (mana_needed > 0.1 or upkeep > 0.0 or burn is not None)
    use_inline_fresh_boss = _fresh_boss is _DEFAULT_FRESH_BOSS
    apply_hit = _apply_hit_damage
    use_inline_hit = apply_hit is _DEFAULT_APPLY_HIT_DAMAGE
    if boss.phase_thresholds:
        phase_breaks_template = tuple(boss_hp_full * frac for frac in boss.phase_thresholds)
    else:
        phase_breaks_template = tuple(boss_hp_full * (1.0 - p / boss.phases) for p in range(1, boss.phases))
    walk_lo, walk_hi = ash.WALK
    walk_span = walk_hi - walk_lo
    walk_chance = ash.WALK_CHANCE

    if runs > 0 and prep.opening_shrouds_no_carry is None:
        prep.opening_shrouds_no_carry = _opening_shrouds(has_ghost_dance, cap=ghost_shroud_cap)
    reset_ghost_shrouds = prep.opening_shrouds_no_carry if prep.opening_shrouds_no_carry is not None else 0
    if initial_state is not None and "ghost_shrouds" in initial_state:
        init_shrouds = int(initial_state["ghost_shrouds"])
    elif runs > 0:
        init_shrouds = reset_ghost_shrouds
    else:
        init_shrouds = 0

    kills = 0
    first_attempt_kills = 0
    survivals = 0
    one_shot_deaths = 0
    attrition_deaths = 0
    total_kill_ttk = 0.0
    total_elapsed_all = 0.0
    elapsed_combat = 0.0
    total_realized_dps = 0.0
    total_mana_uptime = 0.0
    total_dmg_progress = 0.0
    completed_runs = 0
    carry = initial_state or {}
    carry_ghost_shroud_timer = float(carry.get("ghost_shroud_timer", 0.0))
    carry_ghost_regen_timer = float(carry.get("ghost_regen_timer", 0.0))
    carry_conv_uninterruptible = float(carry.get("conv_uninterruptible", 0.0)) if conv else 0.0
    carry_ton_timer = float(carry.get("ton_timer", 0.0))
    if initial_state is not None:
        _il = float(initial_state.get("life", max_life))
        if _il < 1.0:
            _il = 1.0
        init_life = max_life_overleech if _il > max_life_overleech else _il
        _ie = float(initial_state.get("es", max_es))
        init_es = 0.0 if _ie < 0.0 else (max_es if _ie > max_es else _ie)
        _im = float(initial_state.get("mana", max_mana))
        init_mana = 0.0 if _im < 0.0 else (max_mana if _im > max_mana else _im)
        if no_life_flask_recovery:
            init_lf_charges = 0.0
        else:
            _ilf = float(initial_state.get("life_flask_charges", lf_capacity))
            init_lf_charges = 0.0 if _ilf < 0.0 else (lf_capacity if _ilf > lf_capacity else _ilf)
        _imf = float(initial_state.get("mana_flask_charges", mf_capacity))
        init_mf_charges = 0.0 if _imf < 0.0 else (mf_capacity if _imf > mf_capacity else _imf)
        _ied = float(initial_state.get("es_recharge_delay", 0.0))
        init_es_delay = _ied if _ied > 0.0 else 0.0
        _icd = float(initial_state.get("conv_cd", 0.0))
        init_conv_cd = _icd if _icd > 0.0 else 0.0
    else:
        init_life = max_life
        init_es = max_es
        init_mana = max_mana
        init_lf_charges = 0.0 if no_life_flask_recovery else lf_capacity
        init_mf_charges = mf_capacity
        init_es_delay = 0.0
        init_conv_cd = 0.0

    _nat_runs = runs
    if (
        runs > 0
        and std_rng
        and use_inline_fresh_boss
        and use_inline_hit
        and _prepare_mitigation is _DEFAULT_PREPARE_MITIGATION
        and _RunningLeech.after is _DEFAULT_RUNNING_LEECH_AFTER
        and _RunningLeech.share is _DEFAULT_RUNNING_LEECH_SHARE
        and (_native_ok if _native_ok is not None else sim_native.is_available())
    ):
        _nat_key = (
            id(script), boss.enemy_level, boss.enemy_accuracy,
            boss.phases, boss.phase_thresholds,
            boss.mobility_uptime_melee, boss.mobility_uptime_ranged,
            boss.timeout_seconds, boss.hit_interval, boss.slam_interval,
            boss.base_phys_hit, boss.slam_phys, boss.arena_dot_dps,
            boss.scripted_post_phase_attack, conv_early_end_resumes_cd,
        )
        _nat_prep = prep.native_cache.get(_nat_key)
        if _nat_prep is None:
            _nat_prep = sim_native.prepare_boss_from_prepared(
                prep, boss, script, damage_required,
                rec_m=rec_m, dmg_m=dmg_m, mspd_m=mspd_m, boss_acc=boss_acc,
                gc=_constants(),
                opening_shrouds_default=reset_ghost_shrouds,
                cooldown_mult=cd_m,
                clips=prep.clips,
                conv_early_end_resumes_cd=conv_early_end_resumes_cd,
                _checked=True,
            )
            prep.native_cache[_nat_key] = _nat_prep if _nat_prep is not None else False
        elif _nat_prep:
            _nat_prep.update_dynamic(boss, damage_required, rec_m, dmg_m, mspd_m, cooldown_mult=cd_m)
        if _nat_prep:
            _nat_out = sim_native.run_prepared_boss_c(
                _nat_prep, runs=runs, seed=seed,
                extra_portals=extra_portals, stop_on_death=stop_on_death,
                initial_state=initial_state,
                _checked=True,
            )
            if _nat_out is not None:
                (kills, first_attempt_kills, survivals, one_shot_deaths, attrition_deaths,
                 total_kill_ttk, total_elapsed_all, elapsed_combat, total_realized_dps,
                 total_mana_uptime, total_dmg_progress, completed_runs) = _nat_out
                _nat_runs = 0

    if _nat_runs > 0:
        rng = random.Random(seed)
        std_rng = type(rng) is _DEFAULT_RANDOM
        rand = rng.random
        rng_uniform = rng.uniform
        remnant_rng = random.Random(f"remnants-{seed}") if remnant_rule else None
        use_rng = random.Random(f"uses-{seed}") if uses is not None else None

    for _ in range(_nat_runs):
        recent_until = -math.inf
        completed_runs += 1
        boss_hp = boss_hp_full
        life = init_life
        es = init_es
        mana = init_mana
        life_flask_charges = init_lf_charges
        mana_flask_charges = init_mf_charges
        es_recharge_delay = init_es_delay
        ghost_shrouds = init_shrouds
        conv_cd = init_conv_cd
        infernal_flame = 0.0
        infernal_idle_timer = 0.0
        life_flask_timer = 0.0
        mana_flask_timer = 0.0
        corrupted = 0.0  # Corrupted Blood: life lost to a hit is lost once more while it lasts
        delayed_hits: list[tuple[float, float]] = []
        stagger_dots: list[tuple[float, float]] = []

        ghost_shroud_timer = carry_ghost_shroud_timer
        ghost_regen_timer = carry_ghost_regen_timer
        conv_uninterruptible = carry_conv_uninterruptible
        conv_cd_pause = carry_conv_uninterruptible
        conv_cast = 0.0
        ton_timer = carry_ton_timer
        remnants = _combat_mechanics.ManaRemnantCycle(remnant_rule, crit_chance) if remnant_rule and not has_infernal_flame and not blood_magic else None
        dodge_pause_timer = 0.0
        dodge_ready = 0.0
        es_rest = 0.0

        cc_buildup = 0.0
        cc_procs = 0
        cc_threshold = 1.0
        boss_cc_timer = 0.0

        t = 0.0
        active_t = 0.0  # Separate active combat clock: pauses during invulnerability & CC!
        next_hit = eff_boss_hit_interval * (0.85 + (1.15 - 0.85) * rand() if std_rng else rng_uniform(0.85, 1.15))
        next_slam = eff_boss_slam_interval * (0.90 + (1.10 - 0.90) * rand() if std_rng else rng_uniform(0.90, 1.10))
        # Script state. The arena clock counts seconds of this attempt and pauses with crowd control.
        arena_t = 0.0
        corridor_at = chain_at = arena_hit_at = away_at = math.inf
        away_timer = 0.0
        had_corridor = False
        barrage = script.chain if script else None

        actions = ()
        ready_at: dict = {}
        landing: list = []
        next_action = 0.0

        if script:
            def _begin(action) -> None:
                nonlocal next_action
                for m in action.hits:
                    landing.append((active_t + m.windup * boss_interval_mult, m))
                walk = (walk_lo + walk_span * rand() if std_rng else rng_uniform(walk_lo, walk_hi)) if rand() < walk_chance else 0.0
                next_action = active_t + (action.busy + walk) * boss_interval_mult

            def _script_opening() -> None:
                nonlocal actions, ready_at, next_action, landing, next_hit, next_slam, arena_t
                nonlocal corridor_at, chain_at, arena_hit_at, away_at, away_timer, had_corridor
                actions, ready_at, landing = script.opening, {}, []
                next_action = active_t
                if script.beam:  # always first, and then on its normal cooldown
                    ready_at[actions.index(script.beam)] = active_t + script.beam.cooldown
                    _begin(script.beam)
                next_hit = next_slam = math.inf
                arena_t = 0.0
                chain_at = arena_hit_at = away_at = math.inf
                away_timer = 0.0
                had_corridor = script.corridor is not None and rand() < script.corridor.chance
                corridor_at = script.corridor_at if had_corridor else math.inf

            def _start_barrage(which) -> None:
                nonlocal barrage, arena_hit_at
                barrage = which
                if rand() >= slam_dodge_p:
                    arena_hit_at = arena_t + which.windup + which.spacing * rng.randrange(which.count)

            _script_opening()

        phase_breaks = list(phase_breaks_template)
        phase_stall = 0.0
        pending_post_phase_scripted = False

        active_ticks = 0
        mana_ok_ticks = 0
        damage_dealt = 0.0
        attempt_from = best_attempt = met_at = 0.0
        dead = False
        had_death = False
        portals_left = extra_portals
        burning, clips = _opening_burn(burn), _ClipClock.of(stats)
        if uses is not None:
            uses.begin(use_rng)

        def _portal_reset() -> None:
            nonlocal burning, clips
            nonlocal portals_left, t, life, es, mana, infernal_flame, infernal_idle_timer
            nonlocal life_flask_charges, mana_flask_charges, life_flask_timer, mana_flask_timer
            nonlocal es_recharge_delay, ghost_shrouds, ghost_shroud_timer, ghost_regen_timer, dodge_pause_timer, dead
            nonlocal conv_cast, conv_uninterruptible, conv_cd_pause, es_rest, corrupted
            nonlocal boss_hp, phase_breaks, phase_stall, pending_post_phase_scripted
            nonlocal boss_cc_timer, cc_buildup, cc_procs, cc_threshold, attempt_from, best_attempt, met_at
            if portals_left > 0:
                portals_left -= 1
                # A retry meets a new boss. GGG's 0.2.0 notes: "you must still kill the boss from full life".
                _att = damage_dealt - attempt_from
                if _att > best_attempt:
                    best_attempt = _att
                attempt_from = damage_dealt
                boss_hp = boss_hp_full
                phase_breaks = list(phase_breaks_template)
                phase_stall = boss_cc_timer = cc_buildup = 0.0
                pending_post_phase_scripted = False
                cc_procs = 0
                cc_threshold = 1.0
                if script:
                    _script_opening()
                burning, clips = _opening_burn(burn), _ClipClock.of(stats)
                if uses is not None:
                    uses.begin(use_rng)
                t += 10.0  # Portal re-entry time penalty
                met_at = t
                life = max_life
                es = max_es
                mana = max_mana
                infernal_flame = 0.0
                infernal_idle_timer = 0.0
                life_flask_charges = 0.0 if no_life_flask_recovery else lf_capacity
                mana_flask_charges = mf_capacity
                life_flask_timer = 0.0
                mana_flask_timer = 0.0
                es_recharge_delay = 0.0
                ghost_shrouds = reset_ghost_shrouds
                ghost_shroud_timer = 0.0
                ghost_regen_timer = 0.0
                conv_cast = conv_uninterruptible = conv_cd_pause = es_rest = 0.0
                dodge_pause_timer = 0.0
                corrupted = 0.0
                delayed_hits.clear()
                stagger_dots.clear()
            else:
                dead = True

        while t < boss_timeout and boss_hp > 0 and not dead:
            t += dt
            if conv_uninterruptible > 0.0:
                conv_uninterruptible -= dt
                if conv_uninterruptible < 0.0:
                    conv_uninterruptible = 0.0
            if conv_cd_pause > 0.0:
                conv_cd_pause -= dt
                if conv_cd_pause < 0.0:
                    conv_cd_pause = 0.0
            elif conv_cd > 0.0:
                conv_cd -= dt
                if conv_cd < 0.0:
                    conv_cd = 0.0
            if remnants:
                remnants.advance(dt)
            if script and boss_cc_timer <= 0.0:
                arena_t += dt
                if arena_t >= corridor_at:
                    chain_at = corridor_at + script.chain_after
                    corridor_at = math.inf
                    phase_stall += script.corridor.immune  # also extends a phase change that is under way
                    _start_barrage(script.corridor)
                elif arena_t >= chain_at:
                    chain_at = math.inf
                    if actions is script.opening:
                        phase_stall += script.chain.immune
                        _start_barrage(script.chain)

            if has_ghost_dance:
                if ghost_shrouds < ghost_shroud_cap:
                    ghost_shroud_timer += dt
                    if ghost_shroud_timer >= ghost_shroud_interval:
                        ghost_shroud_timer -= ghost_shroud_interval
                        ghost_shrouds += 1
                        if ghost_shrouds >= ghost_shroud_cap and not ghost_timer_runs_at_cap:
                            ghost_shroud_timer = 0.0
                elif ghost_timer_runs_at_cap:
                    ghost_shroud_timer += dt
                    if ghost_shroud_timer >= ghost_shroud_interval:
                        ghost_shroud_timer -= ghost_shroud_interval

            if has_time_of_need and not no_life_flask_recovery:
                ton_timer += dt
                if ton_timer >= 8.1:
                    ton_timer -= 8.1
                    _hi = max_life if max_life > life else life
                    life += ton_heal
                    if life > _hi:
                        life = _hi

            if has_flask_regen:
                if not no_life_flask_recovery:
                    life_flask_charges += lf_tick_gain
                    if life_flask_charges > lf_capacity:
                        life_flask_charges = lf_capacity
                mana_flask_charges += mf_tick_gain
                if mana_flask_charges > mf_capacity:
                    mana_flask_charges = mf_capacity

            if life_flask_timer > 0.0 and not no_life_flask_recovery:
                step = dt if dt < life_flask_timer else life_flask_timer
                if life < max_life:
                    life += life_flask_rate * step
                    if life > max_life:
                        life = max_life
                if life < max_life or lf_lasts:
                    life_flask_timer -= dt
                    if life_flask_timer < 0.0:
                        life_flask_timer = 0.0
                else:
                    life_flask_timer = 0.0
            if mana_flask_timer > 0.0 and can_use_mana_flask:
                step = dt if dt < mana_flask_timer else mana_flask_timer
                if mana < max_mana:
                    mana += mana_flask_rate * step
                    if mana > max_mana:
                        mana = max_mana
                if mana < max_mana or mf_lasts:
                    mana_flask_timer -= dt
                    if mana_flask_timer < 0.0:
                        mana_flask_timer = 0.0
                else:
                    mana_flask_timer = 0.0

            # Sustained arena hazard DoT (tests recovery & sustain even during phases)
            if arena_dot_eff_ps > 0.0:
                if es <= 0.0 and mom_frac == 0.0:
                    life -= arena_tick
                elif use_inline_hit:
                    if es > 0.0:
                        _el = es if es < arena_tick else arena_tick
                        es -= _el
                        _rem = arena_tick - _el
                        if _rem < 0.0:
                            _rem = 0.0
                    else:
                        _rem = arena_tick
                    if _rem > 0.0:
                        if mom_frac > 0.0 and mana > 0.0:
                            _mr = _rem * mom_frac
                            _ma = mana if mana < _mr else _mr
                            mana -= _ma
                            _rem -= _ma
                        if _rem > 0.0 and not (eternal_life and es > 0.0):
                            life -= _rem
                else:
                    es, mana, life, _ = apply_hit(
                        arena_tick, es, mana, life, mom_frac, False, False, eternal_life, False, chaos_es_mult,
                    )
                if life <= 0.0:
                    had_death = True
                    attrition_deaths += 1
                    _portal_reset()
                    continue

            if (conv is not None and conv_cd <= 0.0 and conv_cast <= 0.0
                    and conv_uninterruptible <= 0.0 and dodge_pause_timer <= 0
                    and es < es_45 and es_recharge_ps > 0 and mana >= conv.mana_cost):
                mana -= conv.mana_cost
                conv_cast = 1.0 / conv.cast_rate

            # Phase transition invulnerability pauses the boss action clock.
            if phase_stall > 0.0:
                phase_stall -= dt
                if phase_stall < 0.0:
                    phase_stall = 0.0
                if clips is not None:
                    clips.advance(dt, 0.0)
                if uses is not None:
                    uses.advance(0.0, False)
                if burning is not None:  # the player refuels
                    burning.mana = mana
                    burning.advance(dt, target=False)
                    mana = burning.mana
                if has_infernal_flame:
                    infernal_idle_timer += dt
                    if infernal_idle_timer >= 2.0 and infernal_flame > 0.0:
                        infernal_flame -= max_infernal_flame * 0.25 * dt
                        if infernal_flame < 0.0:
                            infernal_flame = 0.0
                if phase_stall <= 0.0 and pending_post_phase_scripted:
                    pending_post_phase_scripted = False
                    # Explicitly scripted post-phase telegraph 1.0s after phase ends
                    if not script:
                        _ns = active_t + 1.0
                        if _ns < next_slam:
                            next_slam = _ns
            else:
                active_ticks += 1
                if boss_cc_timer <= 0.0:
                    active_t += dt

                # Dodging DPS-uptime loss while repositioning
                dodge_dps_scale = 1.0
                if dodge_pause_timer > 0.0:
                    dodge_pause_timer -= dt
                    if dodge_pause_timer < 0.0:
                        dodge_pause_timer = 0.0
                    dodge_dps_scale = 0.90 if is_passive_dmg else 0.0
                if conv_cast > 0:
                    dodge_dps_scale = 0.0
                away = False
                if script:
                    away_at -= dt
                    if away_at <= 0.0:
                        away_at = math.inf
                        away_timer = script.away
                    if away_timer > 0.0:
                        away_timer -= dt
                        dodge_dps_scale = 0.0
                        away = True

                # Ordinary recovery cannot increase or consume banked overflow.
                if mana_gain < 0.0:
                    mana += mana_gain
                    if mana < 0.0:
                        mana = 0.0
                elif mana < max_mana:
                    mana += mana_gain
                    if mana >= max_mana:
                        mana = max_mana

                if life_remnant_gain and dodge_dps_scale > 0.0:
                    _hi = max_life_15 if max_life_15 > life else life
                    life += life_remnant_gain
                    if life > _hi:
                        life = _hi

                if (
                    can_use_mana_flask_cond
                    and mana < mana_flask_at
                    and mana_flask_timer <= 0.0
                    and mana_flask_charges >= mf_cost
                ):
                    mana_flask_charges -= mf_cost
                    mana_flask_timer = mf_duration
                    mana += mf_instant * mana_flask_total
                    if mana > max_mana:
                        mana = max_mana
                    step = dt if dt < mana_flask_timer else mana_flask_timer
                    mana += mana_flask_rate * step
                    if mana > max_mana:
                        mana = max_mana
                    if mana < max_mana or mf_lasts:
                        mana_flask_timer -= dt
                        if mana_flask_timer < 0.0:
                            mana_flask_timer = 0.0
                    else:
                        mana_flask_timer = 0.0

                if use_inline_fresh_boss:
                    _ef = t - met_at
                    ramp = 1.0 if _ef >= FRESH_BOSS_SECONDS else FRESH_BOSS_DAMAGE + (1.0 - FRESH_BOSS_DAMAGE) * _ef / FRESH_BOSS_SECONDS
                else:
                    ramp = _fresh_boss(t - met_at)
                working_share = 0.0
                es_sac_paid = es_sacrifice_ps > 0.0 and es >= es_sac_thresh
                if es_sacrifice_ps > 0.0 and not es_sac_paid:
                    # The bonus belongs to spells whose sacrifice was fully made.
                    ramp /= es_sac_div
                if burning is not None:
                    # A dodge ends the channel, and the last Ignite burns on. The price holds the average burn.
                    burning.mana = mana
                    ramp *= burning.advance(dt, free=away or dodge_dps_scale > 0.0, target=not away) / burn.mean
                    mana = burning.mana
                    dodge_dps_scale = 0.0 if away else 1.0

                if clips is not None:
                    ramp *= clips.advance(dt, 0.0 if away else base_uptime * dodge_dps_scale)
                if pays_es:
                    # The skill stops when the pool cannot pay it, and the player waits for the recharge.
                    if es_rest > 0.0:
                        es_rest = es_rest - dt if es < max_es else 0.0
                        dodge_dps_scale = 0.0
                    elif es < es_cost_drain_tick:
                        es_rest = es_pause
                        dodge_dps_scale = 0.0

                if dodge_dps_scale <= 0.0:
                    mana_ok_ticks += 1
                elif mana >= mana_needed or mana_needed <= 0.1:
                    if mana_needed > 0.0:
                        mana -= mana_needed
                        if mana < 0.0:
                            mana = 0.0
                    mana_ok_ticks += 1
                    uptime = base_uptime * dodge_dps_scale
                    if life_spend_ps > 0.0 and eternal_life and es > 0.0:
                        # PoE2 1.0.0c: cannot pay Life cost while Eternal Life locks Life above 0 ES
                        dmg = 0.0
                    else:
                        working_share = uptime
                        _roll_dmg = 0.92 + (1.08 - 0.92) * rand() if std_rng else rng_uniform(0.92, 1.08)
                        dmg = flows * damage_tick * uptime * ramp * _roll_dmg
                        boss_hp -= dmg
                        damage_dealt += dmg
                        if remnants and hit_dps_boss > 0:
                            gain = remnants.paid_hits(casts_this_tick * uptime, remnant_rng)
                            _hi = max_mana_15 if max_mana_15 > mana else mana
                            mana += gain
                            if mana > _hi:
                                mana = _hi
                        if life_spend_ps > 0.0:
                            life -= life_spend_tick * uptime
                    if es_sac_paid:
                        es -= es_sacrifice_tick * uptime
                        if es < 0.0:
                            es = 0.0
                    if es_loss_ps > 0.0:
                        es -= es_loss_tick * uptime
                        if es < 0.0:
                            es = 0.0
                    if es_cost_drain_ps > 0.0 and es > 0.0:
                        es -= es_cost_drain_tick * uptime
                        if es < 0.0:
                            es = 0.0
                        if pays_es:
                            es_recharge_delay = es_delay_cfg
                    if self_ignite_dps > 0.0:
                        if use_inline_hit:
                            if es > 0.0:
                                _el = es if es < self_ignite_tick else self_ignite_tick
                                es -= _el
                                _rem = self_ignite_tick - _el
                                if _rem < 0.0:
                                    _rem = 0.0
                            else:
                                _rem = self_ignite_tick
                            if _rem > 0.0:
                                if mom_frac > 0.0 and mana > 0.0:
                                    _mr = _rem * mom_frac
                                    _ma = mana if mana < _mr else _mr
                                    mana -= _ma
                                    _rem -= _ma
                                if _rem > 0.0 and not (eternal_life and es > 0.0):
                                    life -= _rem
                        else:
                            es, mana, life, _ = apply_hit(
                                self_ignite_tick, es, mana, life, mom_frac, False, False, eternal_life, False, chaos_es_mult,
                            )
                    if has_infernal_flame:
                        flame_gain = raw_skill_cost * uptime
                        if flame_gain > 0.0:
                            infernal_flame += flame_gain
                            infernal_idle_timer = 0.0
                            if infernal_flame >= max_infernal_flame:
                                infernal_flame = 0.0
                                es, mana, life, _ = apply_hit(
                                    fire_nuke, es, mana, life, mom_frac, False, False, eternal_life, False, chaos_es_mult,
                                )
                        else:
                            infernal_idle_timer += dt
                            if infernal_idle_timer >= 2.0 and infernal_flame > 0.0:
                                infernal_flame -= max_infernal_flame * 0.25 * dt
                                if infernal_flame < 0.0:
                                    infernal_flame = 0.0
                    if can_overleech:
                        life = _recover_life(stats, life, max_life, life_gain_tick * uptime, leech_tick * uptime)
                    elif life < max_life:
                        life += life_gain_tick * uptime
                        if life > max_life:
                            life = max_life
                    if max_es > 0 and es_leech_tick > 0:
                        es += es_leech_tick * uptime
                        if es > es_cap:
                            es = es_cap
                else:
                    ratio = mana / mana_ok_thresh
                    mana = 0.0
                    # Too little mana for every cast never pays more than enough of it would.
                    uptime = capped_base_uptime * ratio * dodge_dps_scale
                    working_share = uptime
                    dmg = flows * damage_tick * uptime * ramp
                    boss_hp -= dmg
                    damage_dealt += dmg
                    life = _recover_life(stats, life, max_life,
                                         life_gain_tick * uptime, leech_tick * uptime)

                if uses is not None:
                    hits, burns = uses.advance(working_share, not away)
                    dmg = ((1.0 - flows) * damage_tick * hits + ailment_tick * burns) * ramp
                    boss_hp -= dmg
                    damage_dealt += dmg

                # Advance boss CC buildup scaled by active `working_share` (0 when OOM, Eternal-Life locked, or dodging)
                if cc_rate_per_s > 0.0 and boss_cc_timer <= 0.0 and boss_hp > 0 and working_share > 0.0:
                    cc_buildup += cc_step * working_share
                    if cc_buildup >= cc_threshold:
                        cc_buildup = 0.0
                        boss_cc_timer = cc_duration_s
                        cc_procs += 1
                        cc_threshold = 1.0 + 5.0 * cc_procs
                elif boss_cc_timer > 0.0:
                    boss_cc_timer -= dt
                    if boss_cc_timer < 0.0:
                        boss_cc_timer = 0.0

                # Check mandatory scripted phase transitions
                while phase_breaks and boss_hp <= phase_breaks[0]:
                    phase_breaks.pop(0)
                    phase_stall = 2.5
                    if script:
                        # Life refills to full, so damage past the threshold is lost and cannot kill.
                        boss_hp = boss_hp_full
                        phase_stall = script.downtime
                        boss_cc_timer = 0.0
                        actions, ready_at, landing = script.later, {}, []
                        next_action = active_t
                        if script.away:
                            away_at = script.away_within * rand() if std_rng else rng_uniform(0.0, script.away_within)
                        else:
                            away_at = math.inf
                        if script.chain and not had_corridor and rand() < script.chain.chance:
                            _start_barrage(script.chain)
                    if boss_post_phase and not phase_breaks:
                        pending_post_phase_scripted = True

            # Passive recovery
            if life < max_life:
                life += life_regen_tick
                if life >= max_life:
                    life = max_life
            if life_recharge_ps > 0.0 and es_recharge_delay <= 0.0:
                _hi = max_life if max_life > life else life
                life += life_recharge_tick
                if life > _hi:
                    life = _hi
            if max_es > 0:
                if es_regen_tick > 0:
                    es += es_regen_tick
                    if es > es_cap:
                        es = es_cap
                if ghost_regen_timer > 0.0:
                    step = dt if dt < ghost_regen_timer else ghost_regen_timer
                    es += ghost_es_rate * step
                    if es > es_cap:
                        es = es_cap
                    ghost_regen_timer -= dt
                    if ghost_regen_timer < 0.0:
                        ghost_regen_timer = 0.0
                if es_recharge_delay > 0 and conv_uninterruptible <= 0:
                    es_recharge_delay -= dt
                elif es_recharge_ps > 0.0:
                    es += es_recharge_tick
                    if es > max_es:
                        es = max_es
                if conv_cast > 0:
                    conv_cast -= dt
                    if conv_cast <= 0.0:
                        conv_cast = 0.0
                        if conv is not None:
                            conv_cd = conv.cooldown
                            conv_uninterruptible = conv.duration
                            conv_cd_pause = conv.duration
                            es_recharge_delay = 0.0
                if es >= max_es:
                    conv_uninterruptible = 0.0
                    if conv_early_end_resumes_cd:
                        conv_cd_pause = 0.0
            elif es_recharge_delay > 0:
                es_recharge_delay -= dt

            # Resolve due delayed-damage stagger hits & DoTs (monotonically ordered by due/end time)
            if delayed_hits and t >= delayed_hits[0][0]:
                still_pending: list[tuple[float, float]] = []
                for due_t, echo_dmg in delayed_hits:
                    if t >= due_t:
                        if conv_uninterruptible <= 0:
                            es_recharge_delay = es_delay_cfg
                        es, mana, life, _ = apply_hit(
                            echo_dmg, es, mana, life, mom_frac, False, False, eternal_life, False, chaos_es_mult,
                        )
                    else:
                        still_pending.append((due_t, echo_dmg))
                delayed_hits = still_pending
            if stagger_dots:
                if t > stagger_dots[0][0]:
                    stagger_dots = [d for d in stagger_dots if t <= d[0]]
                if stagger_dots:
                    dot_tick = 0.0
                    for _, rate in stagger_dots:
                        dot_tick += rate * dt
                    if dot_tick > 0.0 and not (eternal_life and es > 0.0):
                        if mom_frac > 0.0 and mana > 0.0:
                            _mr = dot_tick * mom_frac
                            mana_abs = mana if mana < _mr else _mr
                            mana -= mana_abs
                            dot_tick -= mana_abs
                        life -= dot_tick
            if life <= 0.0:
                had_death = True
                attrition_deaths += 1
                _portal_reset()
                continue

            # Emergency life flask
            if (
                not no_life_flask_recovery
                and life < life_flask_at
                and life_flask_timer <= 0.0
                and life_flask_charges >= lf_cost
            ):
                life_flask_charges -= lf_cost
                life_flask_timer = lf_duration
                _hi = max_life if max_life > life else life
                life += life_flask_instant_amt
                if life > _hi:
                    life = _hi

            # Incoming normal boss hit (scheduled on paused active_t!)
            # A scripted boss picks its next attack when the current one ends, and the hits land at their own
            # times. Both clocks pause with the boss during CC and transformation.
            if script:
                next_hit = next_slam = math.inf
                able = boss_hp > 0 and phase_stall <= 0 and boss_cc_timer <= 0
                if able and active_t >= next_action:
                    action = ash.choose_action(actions, ready_at, active_t, rng)
                    if action:
                        _begin(action)
                if able and landing:
                    if len(landing) == 1:
                        due = landing[0]
                        if due[0] <= active_t:
                            landing.pop()
                            move = due[1]
                            if move.heavy:
                                next_slam = active_t
                            else:
                                next_hit = active_t
                    else:
                        due_idx = 0
                        due = landing[0]
                        due_t = due[0]
                        for _li in range(1, len(landing)):
                            _cand = landing[_li]
                            if _cand[0] < due_t:
                                due_t = _cand[0]
                                due = _cand
                                due_idx = _li
                        if due_t <= active_t:
                            del landing[due_idx]
                            move = due[1]
                            if move.heavy:
                                next_slam = active_t
                            else:
                                next_hit = active_t
            if active_t >= next_hit and boss_hp > 0 and phase_stall <= 0 and boss_cc_timer <= 0.0:
                next_hit = active_t + eff_boss_hit_interval * (0.85 + (1.15 - 0.85) * rand() if std_rng else rng_uniform(0.85, 1.15))
                if active_t < recent_until:
                    evade_p, deflect_p, state_taken = rh_hit_ev, rh_hit_def, rh_hit_t
                else:
                    evade_p, deflect_p, state_taken = rh_calm_ev, rh_calm_def, rh_calm_t
                if rand() > kite_avoid_p and rand() > evade_p:
                    recent_until = active_t + RECENTLY_SECONDS
                    roll = (0. if move.phys else .5) if script else rand()
                    is_phys_hit = roll < 0.45
                    is_ele_hit = 0.45 <= roll < 0.85
                    is_chaos_hit = roll >= 0.85
                    eff_block_p = block_p if is_phys_hit else spell_block_p
                    block_mult = 1.0
                    if eff_block_p > 0.0 and rand() < eff_block_p:
                        block_mult = dmg_taken_on_block
                    if block_mult > 0.0:
                        if script:
                            raw_hit = (move.phys + move.ele) * enfeeble_boss_dmg_mult * (0.8 + (1.2 - 0.8) * rand() if std_rng else rng_uniform(.8, 1.2)) * block_mult
                        elif is_phys_hit:
                            raw_hit = boss_base_phys * enfeeble_boss_dmg_mult * (0.8 + (1.2 - 0.8) * rand() if std_rng else rng_uniform(0.8, 1.2)) * block_mult
                        elif is_ele_hit:
                            raw_hit = boss_base_ele * enfeeble_boss_dmg_mult * (0.8 + (1.2 - 0.8) * rand() if std_rng else rng_uniform(0.8, 1.2)) * block_mult
                        else:
                            raw_hit = 0.0 if chaos_immune else boss_base_chaos * enfeeble_boss_dmg_mult * (0.8 + (1.2 - 0.8) * rand() if std_rng else rng_uniform(0.8, 1.2)) * block_mult
                        if raw_hit > 0.0 and deflect_p > 0.0 and rand() < deflect_p:
                            raw_hit *= deflect_mult
                        if raw_hit <= 0.0:
                            hit_dmg = 0.0
                        elif script and move.phys > 0.0 and move.ele > 0.0:
                            scale = raw_hit / (move.phys + move.ele)
                            hit_dmg = phys_taken(move.phys * scale) + ele_taken(move.ele * scale)
                        elif is_phys_hit:
                            hit_dmg = phys_taken(raw_hit)
                        elif is_ele_hit:
                            hit_dmg = ele_taken(raw_hit)
                        else:
                            hit_dmg = chaos_taken(raw_hit)
                        hit_dmg *= state_taken
                        if hit_dmg > 0.0:
                            if conv_uninterruptible <= 0:
                                es_recharge_delay = es_delay_cfg
                            es, mana, life, life_loss = apply_hit(
                                hit_dmg, es, mana, life, mom_frac,
                                is_chaos_hit, chaos_immune, eternal_life, normal_chaos_es, chaos_es_mult,
                            )
                            if script:
                                life, corrupted = _corrupted_blood(life, max_life, life_loss, corrupted, move.blood * hit_dmg)
                            if life > 0 and stagger_echo_ratio > 0.0:
                                if stagger_is_dot and life_loss > 0.0:
                                    stagger_dots.append((t + stagger_delay_s, (life_loss * stagger_echo_ratio) / stagger_delay_s))
                                elif not stagger_is_dot:
                                    delayed_hits.append((t + stagger_delay_s, hit_dmg * stagger_echo_ratio))
                            if life > 0 and has_ghost_dance and ghost_shrouds > 0 and max_es > 0:
                                ghost_shrouds -= 1
                                ghost_regen_timer = 4.0
                        if life <= 0.0:
                            had_death = True
                            if hit_dmg >= pool_85:
                                one_shot_deaths += 1
                            else:
                                attrition_deaths += 1
                            _portal_reset()

            # Incoming telegraphed heavy slam (scheduled on paused active_t; dodging incurs DPS-uptime pause!)
            # A barrage lands on its own clock, also while the boss is immune. Its position check was already made.
            arena_due = boss_hp > 0 and arena_t >= arena_hit_at
            if not dead and (arena_due or (active_t >= next_slam and boss_hp > 0 and phase_stall <= 0
                                           and boss_cc_timer <= 0.0)):
                next_slam = active_t + eff_boss_slam_interval * (0.90 + (1.15 - 0.90) * rand() if std_rng else rng_uniform(0.90, 1.15))
                if arena_due:
                    arena_hit_at = math.inf
                    move = barrage
                if not arena_due and active_t >= dodge_ready and rand() < slam_dodge_p and not (script and move.sure):
                    if has_blink:
                        dodge_ready = active_t + blink_cd
                    # Successful mechanical dodge — pays honest repositioning uptime cost
                    if dodge_pause_s > dodge_pause_timer:
                        dodge_pause_timer = dodge_pause_s
                    if uses is not None:
                        uses.interrupt()
                else:
                    if active_t < recent_until:
                        evade_p, deflect_p, state_taken = rh_hit_ev, rh_hit_def, rh_hit_t
                    else:
                        evade_p, deflect_p, state_taken = rh_calm_ev, rh_calm_def, rh_calm_t
                    recent_until = active_t + RECENTLY_SECONDS
                    sroll = rand()
                    is_phys_slam = sroll < 0.45
                    is_ele_slam = 0.45 <= sroll < 0.85
                    is_chaos_slam = sroll >= 0.85
                    if script:
                        is_chaos_slam = False
                        raw_slam = (move.phys + move.ele) * enfeeble_boss_dmg_mult * (0.8 + (1.2 - 0.8) * rand() if std_rng else rng_uniform(.8, 1.2))
                    elif is_phys_slam:
                        raw_slam = boss_slam_phys * enfeeble_boss_dmg_mult * (0.85 + (1.15 - 0.85) * rand() if std_rng else rng_uniform(0.85, 1.15))
                    elif is_ele_slam:
                        raw_slam = boss_slam_ele * enfeeble_boss_dmg_mult * (0.85 + (1.15 - 0.85) * rand() if std_rng else rng_uniform(0.85, 1.15))
                    else:
                        raw_slam = 0.0 if chaos_immune else boss_slam_chaos * enfeeble_boss_dmg_mult * (0.85 + (1.15 - 0.85) * rand() if std_rng else rng_uniform(0.85, 1.15))
                    if raw_slam > 0.0 and deflect_p > 0.0 and rand() < deflect_p:
                        raw_slam *= deflect_mult
                    if raw_slam <= 0.0:
                        slam_dmg = 0.0
                    elif script:
                        # Mixed slam is one hit with one deflect roll.
                        scale = raw_slam / (move.phys + move.ele)
                        slam_dmg = phys_taken(move.phys * scale) + ele_taken(move.ele * scale)
                    elif is_phys_slam:
                        slam_dmg = phys_taken(raw_slam)
                    elif is_ele_slam:
                        slam_dmg = ele_taken(raw_slam)
                    else:
                        slam_dmg = chaos_taken(raw_slam)
                    slam_dmg *= state_taken
                    if slam_dmg > 0.0:
                        if conv_uninterruptible <= 0:
                            es_recharge_delay = es_delay_cfg
                        es, mana, life, slam_life_loss = apply_hit(
                            slam_dmg, es, mana, life, mom_frac,
                            is_chaos_slam, chaos_immune, eternal_life, normal_chaos_es, chaos_es_mult,
                        )
                        if script:
                            life, corrupted = _corrupted_blood(
                                life, max_life, slam_life_loss, corrupted, getattr(move, "blood", 0.0) * slam_dmg)
                        if life > 0 and stagger_echo_ratio > 0.0:
                            if stagger_is_dot and slam_life_loss > 0.0:
                                stagger_dots.append((t + stagger_delay_s, (slam_life_loss * stagger_echo_ratio) / stagger_delay_s))
                            elif not stagger_is_dot:
                                delayed_hits.append((t + stagger_delay_s, slam_dmg * stagger_echo_ratio))
                        if life > 0 and has_ghost_dance and ghost_shrouds > 0 and max_es > 0:
                            ghost_shrouds -= 1
                            ghost_regen_timer = 4.0
                    if life <= 0.0:
                        had_death = True
                        if slam_dmg >= pool_75:
                            one_shot_deaths += 1
                        else:
                            attrition_deaths += 1
                        _portal_reset()

        if not dead and not had_death:
            survivals += 1
        if boss_hp <= 0.0 and not dead:
            kills += 1
            if not had_death:
                first_attempt_kills += 1
            total_kill_ttk += t
            total_elapsed_all += t + 6.0  # ~6s arena reset / loot overhead between kills
        else:
            total_elapsed_all += (t if t > 25.0 else 25.0) + 15.0  # failed attempt time + reset cost

        elapsed_combat += t
        total_realized_dps += damage_dealt / (t if t > dt else dt)
        total_mana_uptime += mana_ok_ticks / (active_ticks if active_ticks > 1 else 1)
        _att = damage_dealt - attempt_from
        _prog = (_att if _att > best_attempt else best_attempt) / (damage_required if damage_required > 1.0 else 1.0)
        total_dmg_progress += _prog if _prog < 1.0 else 1.0

        if stop_on_death and had_death:
            break

    denom = completed_runs if completed_runs > 1 else 1
    kill_rate = kills / denom
    first_attempt_rate = first_attempt_kills / denom
    survival_rate = survivals / denom
    # Deathless KILL rate: a 0-kill timeout must report 0.0 deathless, never 1.0!
    deathless_rate = first_attempt_rate
    # Successful kill time ONLY — never distorted by 120s failure timeouts unless 0 kills!
    kill_ttk = (total_kill_ttk / kills) if kills > 0 else boss_timeout
    kills_per_hour = (kills / (total_elapsed_all / 3600.0)) if total_elapsed_all > 0.0 else 0.0
    realized_dps = total_realized_dps / denom
    mana_uptime = total_mana_uptime / denom
    avg_progress = total_dmg_progress / denom

    # 0..100 Boss Score: fast kill efficiency + first-attempt reliability + mana sustain
    ttk_decay = (28.0 if ps == "softcore" else 42.0) * (damage_required / LADDER_REFERENCE_DAMAGE if script else 1.0)
    speed_component = 42.0 * math.exp(-kill_ttk / ttk_decay) * (0.15 + 0.85 * kill_rate)
    progress_component = 16.0 * avg_progress
    if ps == "hardcore":
        reliability_component = 12.0 * kill_rate + 24.0 * survival_rate * (0.2 + 0.8 * avg_progress)
    else:
        reliability_component = 20.0 * kill_rate + 14.0 * first_attempt_rate * (0.2 + 0.8 * avg_progress)
    sustain_component = 8.0 * mana_uptime * (0.2 + 0.8 * avg_progress)
    _bs = speed_component + progress_component + reliability_component + sustain_component
    boss_score = round(_bs if _bs < 100.0 else 100.0, 2)

    return BossSimReport(
        encounter_name=boss.name,
        elapsed_combat_seconds=elapsed_combat,
        runs=completed_runs,
        kill_rate=round(kill_rate, 3),
        survival_rate=round(survival_rate, 3),
        avg_ttk_seconds=round(kill_ttk, 2),
        realized_dps=round(realized_dps, 1),
        mana_uptime=round(mana_uptime, 3),
        one_shot_deaths=one_shot_deaths,
        attrition_deaths=attrition_deaths,
        boss_score=boss_score,
        kill_ttk_seconds=round(kill_ttk, 2),
        first_attempt_rate=round(first_attempt_rate, 3),
        deathless_rate=round(deathless_rate, 3),
        kills_per_hour=round(kills_per_hour, 1),
        damage_required=float(damage_required),
    )


_DEFAULT_SIMULATE_BOSS_ENCOUNTER = simulate_boss_encounter


def kill_efficiency(rep: BossSimReport, playstyle: str) -> float:
    """0 to 1. How fast and how often a ladder boss dies, with the time counted per damage needed."""
    decay = (26.0 if playstyle == "softcore" else 40.0) * rep.damage_required / LADDER_REFERENCE_DAMAGE
    return math.exp(-rep.kill_ttk_seconds / max(1.0, decay)) * (0.15 + 0.85 * rep.kill_rate)


@_snapshot_constants
def simulate_pinnacle_suite(
    stats: BuildStats,
    runs: int = 12,
    seed: int = 1337,
    main_gem: GemInfo | None = None,
    combo_rotation_mult: float = 1.0,
    playstyle: str = "softcore",
    has_life_remnants: bool = False,
    *,
    execution_profile: str = "competent",
    stop_on_death: bool = False,
    minimum_rungs: int = 2,
    main_geometry: Any | None = None,
    partner_geometry: Any | None = None,
    group_witnesses: Any | None = None,
) -> BossSimReport:
    """Fight every rung of the boss ladder and report each one.

    With `stop_on_death` only the rungs needed to qualify end the run. A death on a harder rung is a result.
    """
    ps = normalize_playstyle(playstyle)
    n_profs = len(PINNACLE_SUITE_KEYS)
    base_per = max(1, runs // n_profs)
    rem = max(0, runs - base_per * n_profs)

    use_prepared = simulate_boss_encounter is _DEFAULT_SIMULATE_BOSS_ENCOUNTER
    native_ok = sim_native.is_available() if use_prepared else False
    prepared_boss = (
        _PreparedBossSetup(
            stats, main_gem, combo_rotation_mult, ps, has_life_remnants,
            execution_profile, None, main_geometry, partner_geometry,
            group_witnesses=group_witnesses,
        )
        if use_prepared
        else None
    )

    reports: list[tuple[str, BossSimReport]] = []
    for idx, pkey in enumerate(PINNACLE_SUITE_KEYS):
        p_runs = base_per + (1 if idx < rem else 0)
        if use_prepared:
            rep = simulate_boss_encounter(
                stats,
                pkey,
                runs=p_runs,
                seed=seed + idx * 7919,
                main_gem=main_gem,
                combo_rotation_mult=combo_rotation_mult,
                playstyle=ps,
                has_life_remnants=has_life_remnants,
                execution_profile=execution_profile,
                stop_on_death=stop_on_death and idx < minimum_rungs,
                main_geometry=main_geometry,
                partner_geometry=partner_geometry,
                _prepared=prepared_boss,
                _native_ok=native_ok,
            )
        else:
            rep = simulate_boss_encounter(
                stats,
                pkey,
                runs=p_runs,
                seed=seed + idx * 7919,
                main_gem=main_gem,
                combo_rotation_mult=combo_rotation_mult,
                playstyle=ps,
                has_life_remnants=has_life_remnants,
                execution_profile=execution_profile,
                stop_on_death=stop_on_death and idx < minimum_rungs,
                main_geometry=main_geometry,
                partner_geometry=partner_geometry,
            )
        reports.append((pkey, rep))
        if stop_on_death and idx < minimum_rungs and (rep.survival_rate < 1.0 or rep.one_shot_deaths > 0 or rep.attrition_deaths > 0):
            break

    total_runs = sum(r.runs for _, r in reports)
    if total_runs <= 0:
        return simulate_boss_encounter(stats, "pinnacle_boss", runs=max(1, runs), seed=seed, main_gem=main_gem, playstyle=ps)

    w_kill = sum(r.kill_rate * r.runs for _, r in reports) / total_runs
    w_first = sum(r.first_attempt_rate * r.runs for _, r in reports) / total_runs
    w_deathless = sum(r.deathless_rate * r.runs for _, r in reports) / total_runs
    w_dps = sum(r.realized_dps * r.runs for _, r in reports) / total_runs
    w_mana = sum(r.mana_uptime * r.runs for _, r in reports) / total_runs
    w_score = sum(r.boss_score * r.runs for _, r in reports) / total_runs
    w_kph = sum(r.kills_per_hour * r.runs for _, r in reports) / total_runs
    tot_1s = sum(r.one_shot_deaths for _, r in reports)
    tot_att = sum(r.attrition_deaths for _, r in reports)

    # Weighted successful kill TTK across profiles with actual kills
    kill_weight_sum = sum(r.kill_rate * r.runs for _, r in reports)
    if kill_weight_sum > 0.0:
        w_ttk = sum(r.kill_ttk_seconds * (r.kill_rate * r.runs) for _, r in reports) / kill_weight_sum
    else:
        w_ttk = LADDER_TIMEOUT_SECONDS

    per_enc = {
        pkey: {
            "name": r.encounter_name,
            "runs": r.runs,
            "kill_rate": r.kill_rate,
            "first_attempt_rate": r.first_attempt_rate,
            "deathless_rate": r.deathless_rate,
            "kill_ttk_s": r.kill_ttk_seconds,
            "kills_per_hour": r.kills_per_hour,
            "one_shot_deaths": r.one_shot_deaths,
            "attrition_deaths": r.attrition_deaths,
            "mana_uptime": r.mana_uptime,
            "damage_required": r.damage_required,
            "boss_score": r.boss_score,
        }
        for pkey, r in reports
    }

    return BossSimReport(
        encounter_name=f"Boss ladder ({n_profs} fights)",
        runs=total_runs,
        kill_rate=round(w_kill, 3),
        survival_rate=round(w_deathless, 3),
        avg_ttk_seconds=round(w_ttk, 2),
        realized_dps=round(w_dps, 1),
        mana_uptime=round(w_mana, 3),
        one_shot_deaths=tot_1s,
        attrition_deaths=tot_att,
        boss_score=round(w_score, 2),
        kill_ttk_seconds=round(w_ttk, 2),
        first_attempt_rate=round(w_first, 3),
        deathless_rate=round(w_deathless, 3),
        kills_per_hour=round(w_kph, 1),
        per_encounter=per_enc,
        kill_efficiency=round(sum(kill_efficiency(r, ps) for _, r in reports) / n_profs, 4),
    )


def ladder_result(per_encounter: dict[str, dict[str, Any]] | None, minimum: int = 2) -> dict[str, Any]:
    """Which rungs a build beats, and how far it gets without missing one."""
    rows = per_encounter or {}
    beaten = [k for k in PINNACLE_SUITE_KEYS
              if k in rows and rows[k]["first_attempt_rate"] >= LADDER_PASS_FIRST_ATTEMPT]
    reached = 0
    for k in PINNACLE_SUITE_KEYS:
        if k not in beaten:
            break
        reached += 1
    return {
        "rungs": len(PINNACLE_SUITE_KEYS), "reached": reached, "minimum": minimum, "beaten": beaten,
        "qualifies": reached >= minimum, "hardest": BOSS_PROFILES[beaten[-1]].name if beaten else None,
    }


def map_rates(per_scenario: dict[str, dict[str, Any]] | None, presets: tuple[str, ...]) -> dict[str, Any]:
    """Weighted results over the maps of some presets."""
    rows = [v for v in (per_scenario or {}).values() if v.get("preset") in presets]
    weight = sum(v["weight"] for v in rows)
    mean = lambda k: round(sum(v[k] * v["weight"] for v in rows) / weight, 4) if weight else 0.0
    return {"runs": sum(v["runs"] for v in rows), "deathless_rate": mean("deathless_rate"),
            "completion_rate": mean("completion_rate"), "maps_per_hour": mean("maps_per_hour")}


def map_ladder_result(per_scenario: dict[str, dict[str, Any]] | None) -> dict[str, Any]:
    """Results per map difficulty, and the hardest one reached without missing an easier one."""
    levels = {name: map_rates(per_scenario, presets) for name, presets in MAP_LADDER}
    reached = None
    for name, row in levels.items():
        if not row["runs"] or row["deathless_rate"] < MAP_PASS_DEATHLESS or row["completion_rate"] < MAP_PASS_COMPLETION:
            break
        reached = name
    return {"levels": levels, "reached": reached}


def pinnacle_suite_life_and_immunity() -> tuple[float, float]:
    """Mean damage needed and mean shortest immune time per kill across the suite."""
    scripts = [ash.script(BOSS_PROFILES[k].script) for k in PINNACLE_SUITE_KEYS]
    rows = [(s.damage_to_kill(), s.downtime) for s in scripts]
    return sum(r[0] for r in rows) / len(rows), sum(r[1] for r in rows) / len(rows)


@_snapshot_constants
def run_deterministic_hc_stress_test(
    stats: BuildStats,
    main_gem: GemInfo | None = None,
    *,
    tier_name: str = "endgame",
) -> HardcoreStressReport:
    """Cheap (<1ms) deterministic worst-case Hardcore mistake & recovery stress suite.

    Tests explicitly what happens when a player makes a mistake WITHOUT favorable RNG:
    1. Forced missed survivable Pinnacle heavy attack starting at 80% resources with 0 Evade / 0 Block / 0 Deflect,
       followed by 2.1s recovery + a normal follow-up boss swing (also un-avoided).
    2. Shocked-ground dangerous-mod juiced rare burst at 90% resources with 0 Evade / 0 Block / 0 Deflect.
    3. Reduced-recovery (-38%) ground hazard attrition check + capped resistances + resource sustain floor.
    """
    tkey = str(tier_name or "endgame").lower()
    if tkey in ("ssf", "super_budget", "starter", "league_start"):
        boss_ref = BOSS_PROFILES["map_boss_t10"]
        rare_phys_raw, rare_ele_raw = 3_600.0, 6_000.0
        min_chaos_floor = 10.0
    elif tkey in ("mid", "mid_game"):
        boss_ref = BOSS_PROFILES["map_boss_t15"]
        rare_phys_raw, rare_ele_raw = 4_600.0, 7_500.0
        min_chaos_floor = 30.0
    else:
        boss_ref = BOSS_PROFILES["pinnacle_boss"]
        rare_phys_raw, rare_ele_raw = 4_800.0, 8_800.0
        min_chaos_floor = 45.0

    max_life = _effective_max_life(stats)
    max_es = max(0.0, float(stats.energy_shield))
    mom_frac = min(1.0, max(0.0, float(getattr(stats, "mind_over_matter_pct", 0.0) or 0.0) / 100.0))
    max_mana = max(0.0, float(getattr(stats, "mana_unreserved", 0.0) or 0.0))
    pool = max_life + max_es + (max_mana * mom_frac)
    chaos_pool = _chaos_hit_pool(stats, pool)
    normal_chaos_es = getattr(stats, "chaos_not_double_es_damage", False)
    phys_mh = max(1.0, float(stats.phys_max_hit))
    ele_mh = max(1.0, float(stats.min_ele_max_hit))
    chaos_mh = float(stats.chaos_max_hit) if float(stats.chaos_max_hit or 0.0) > 1.0 else min(phys_mh, ele_mh)
    armour_ele_pct = max(0.0, float(getattr(stats, "armour_applies_to_ele_pct", 0.0) or 0.0))
    min_ele_res = min(stats.fire_res, stats.cold_res, stats.lightning_res)
    chaos_immune = bool(getattr(stats, "chaos_immune", False)) or chaos_mh >= 1e8
    eternal_life = bool(getattr(stats, "eternal_life", False))
    eternal_youth = bool(
        getattr(stats, "eternal_youth", False)
        or (getattr(stats, "es_recharge_applies_to_life", False) and not getattr(stats, "es_recharge_applies_to_es", True))
    )
    stagger_pct = max(0.0, min(75.0, float(stats.stagger_delay_pct or 0.0)))
    stagger_echo_ratio = (stagger_pct / max(1.0, 100.0 - stagger_pct)) if stagger_pct > 0 else 0.0

    buffs_low = {b.lower() for b in (stats.active_buffs or [])}
    enfeeble_m = 0.89 if ("enfeeble" in buffs_low and not getattr(stats, "cannot_apply_curses", False)) else 1.0
    life_upfront, life_spend_ps = _life_payment(stats)

    # This stress check has no earned Convalescence action or protection history.
    stress_flask = _recovery_flask(stats, "life")
    life_flask_2s = stress_flask.amount * (0.5 if eternal_youth else 1.0) * stress_flask.fraction(2.1)
    life_rec_2s = (
        (0.0 if stats.no_life_flask_recovery else max(0.0, stats.life_regen) * 2.1)
        + (max(0.0, stats.life_leech_rate) + max(0.0, stats.life_on_hit_rate)) * 1.4
        + life_flask_2s
    )
    es_rech_rate = max(0.0, stats.es_recharge_rate) if getattr(stats, "es_recharge_applies_to_es", True) else 0.0
    es_rec_2s = max(0.0, stats.es_regen) * 2.1 + max(0.0, stats.es_leech_rate) * 1.4
    natural_recharge_s = max(0.0, 2.1 - float(stats.es_recharge_delay or 4.0))

    failed: list[str] = []
    worst_rem_pct = 100.0
    details: dict[str, Any] = {}

    # 1. Forced missed heavy boss attacks @ 80% resources, 0 evade/block/deflect + 2.1s recovery + normal follow-up hit
    heavy_probes = [
        ("phys", boss_ref.survivable_heavy_phys * enfeeble_m, boss_ref.base_phys_hit * enfeeble_m),
        ("ele", boss_ref.survivable_heavy_ele * enfeeble_m, boss_ref.base_ele_hit * enfeeble_m),
    ]
    if not chaos_immune:
        heavy_probes.append(("chaos", boss_ref.survivable_heavy_chaos * enfeeble_m, boss_ref.base_chaos_hit * enfeeble_m))

    for kind, heavy_raw, followup_raw in heavy_probes:
        cur_l, cur_e, cur_m = max_life * 0.80, max_es * 0.80, max_mana * 0.80
        if kind == "phys":
            dmg1 = _mitigated_damage(heavy_raw, phys_mh, pool, armour=stats.armour, is_phys=True)
            dmg2 = _mitigated_damage(followup_raw, phys_mh, pool, armour=stats.armour, is_phys=True)
        elif kind == "ele":
            dmg1 = _mitigated_damage(heavy_raw, ele_mh, pool, armour=stats.armour, is_ele=True, armour_applies_to_ele_pct=armour_ele_pct, ele_res=min_ele_res)
            dmg2 = _mitigated_damage(followup_raw, ele_mh, pool, armour=stats.armour, is_ele=True, armour_applies_to_ele_pct=armour_ele_pct, ele_res=min_ele_res)
        else:
            dmg1 = _mitigated_damage(heavy_raw, chaos_mh, chaos_pool)
            dmg2 = _mitigated_damage(followup_raw, chaos_mh, chaos_pool)
        cur_e, cur_m, cur_l, _ = _apply_hit_damage(
            dmg1, cur_e, cur_m, cur_l, mom_frac=mom_frac, is_chaos=(kind == "chaos"), chaos_immune=chaos_immune,
            chaos_not_double_es_damage=normal_chaos_es, eternal_life=eternal_life,
        )
        rem_after_1 = ((cur_l + cur_e + cur_m * mom_frac) / max(1.0, pool)) * 100.0 if cur_l > 0.0 else -10.0
        survived_1 = cur_l > 0.0
        if not survived_1:
            failed.append(f"missed_{kind}_heavy_oneshot")
            worst_rem_pct = min(worst_rem_pct, rem_after_1)
            details[f"heavy_{kind}_rem_pct"] = round(rem_after_1, 1)
            continue
        # 2.1s recovery window + stagger echo + follow-up normal boss swing
        if not chaos_immune:
            cur_l = min(max_life, max(1.0, cur_l + life_rec_2s - max(life_upfront, life_spend_ps * 1.4)))
        if max_es > 0.0:
            cur_e = min(max_es, cur_e + es_rec_2s + es_rech_rate * natural_recharge_s)
        if stagger_echo_ratio > 0.0:
            cur_e, cur_m, cur_l, _ = _apply_hit_damage(
                dmg1 * stagger_echo_ratio, cur_e, cur_m, cur_l, mom_frac=mom_frac, eternal_life=eternal_life
            )
        # Follow-up swing lands at 2.1 s (strictly inside the 4.0 s Recently window after dmg1),
        # so "if you haven't been Hit/Deflected Recently" reductions (Vow of Naoma, Bait and Switch) are GONE!
        dmg2_after = dmg2 * max(1.0, float(getattr(stats, "damage_taken_after_hit", 1.0) or 1.0))
        cur_e, cur_m, cur_l, _ = _apply_hit_damage(
            dmg2_after, cur_e, cur_m, cur_l, mom_frac=mom_frac, is_chaos=(kind == "chaos"), chaos_immune=chaos_immune,
            chaos_not_double_es_damage=normal_chaos_es, eternal_life=eternal_life,
        )
        rem_after_2 = ((cur_l + cur_e + cur_m * mom_frac) / max(1.0, pool)) * 100.0 if cur_l > 0.0 else -10.0
        worst_rem_pct = min(worst_rem_pct, rem_after_1, rem_after_2)
        details[f"heavy_{kind}_rem_pct"] = round(min(rem_after_1, rem_after_2), 1)
        if cur_l <= 0.0:
            failed.append(f"missed_{kind}_recovery_followup_death")

    # 2. Dangerous-mod shocked juiced rare burst @ 90% pool, 0 evade/block/deflect
    for rkind, rraw in (("phys", rare_phys_raw * enfeeble_m), ("ele", rare_ele_raw * enfeeble_m)):
        rl, re_es, rm = max_life * 0.90, max_es * 0.90, max_mana * 0.90
        rdmg = (
            _mitigated_damage(rraw, phys_mh, pool, armour=stats.armour, is_phys=True)
            if rkind == "phys"
            else _mitigated_damage(rraw, ele_mh, pool, armour=stats.armour, is_ele=True, armour_applies_to_ele_pct=armour_ele_pct, ele_res=min_ele_res)
        )
        re_es, rm, rl, _ = _apply_hit_damage(rdmg, re_es, rm, rl, mom_frac=mom_frac, chaos_immune=chaos_immune, eternal_life=eternal_life)
        r_rem = ((rl + re_es + rm * mom_frac) / max(1.0, pool)) * 100.0 if rl > 0.0 else -10.0
        worst_rem_pct = min(worst_rem_pct, r_rem)
        details[f"rare_{rkind}_rem_pct"] = round(r_rem, 1)
        if rl <= 0.0:
            failed.append(f"juiced_rare_{rkind}_oneshot")

    # 3. Resistance, degen & reduced-recovery sustain checks
    if min_ele_res < 75.0:
        failed.append(f"uncapped_ele_res_{min_ele_res:.0f}")
    if not chaos_immune and stats.chaos_res < min_chaos_floor:
        failed.append(f"low_chaos_res_{stats.chaos_res:.0f}")
    es_cost_drain_ps = stats.effective_es_drain_per_sec(max(0.2, stats.speed))
    if stats.life > 1.0 and (stats.life_regen < -1.0 or ("covenant of ghorr" in buffs_low and stats.life_regen < 0.05 * max_life)):
        failed.append("standing_life_degen")
    if stats.energy_shield > 10.0 and (stats.es_regen < -1.0 or ("covenant of k'tash" in buffs_low and stats.es_regen < 0.05 * max_es)):
        failed.append("standing_es_degen")
    # The sustained recovery check has no shroud-loss timeline. Ghost Dance
    # recovery belongs to the event simulation, not this passive floor.
    has_ton = "time of need" in buffs_low
    es_delay_val = float(stats.es_recharge_delay if stats.es_recharge_delay > 0 else 4.0)
    ton_ps = (628.0 / 8.1) if (has_ton and not stats.no_life_flask_recovery and not chaos_immune) else 0.0
    cont_rec = (
        max(0.0, stats.es_regen)
        + max(0.0, stats.es_leech_rate)
        + (0.0 if chaos_immune else (
            (0.0 if stats.no_life_flask_recovery else max(0.0, stats.life_regen))
            + max(0.0, stats.life_leech_rate)
            + max(0.0, stats.life_on_hit_rate)
        ))
    )
    active_rec = cont_rec + ton_ps
    # Only genuine continuous recovery (never burst Convalescence, Ghost Dance, or Life-only Time of Need on CI)
    # may unlock passive natural ES recharge when recharge delay > 2.5s.
    natural = (
        max(0.08, 0.28 - max(0.0, es_delay_val - 2.0) * 0.06)
        if (es_delay_val <= 2.5 or (es_delay_val <= 4.5 and cont_rec >= 50.0))
        else 0.0
    )
    es_rech_credit = es_rech_rate * natural
    # Honest sustained Life Flask emergency buffer (only when Life Flask is usable & not CI)
    flask_sustain_ps = 0.0 if (not stress_flask.amount or stats.no_life_flask_recovery or chaos_immune or max_life <= 10.0) else (65.0 if eternal_youth else 130.0)
    rec_under_red = (active_rec + es_rech_credit) * 0.62 - life_spend_ps - es_cost_drain_ps
    details["life_spend_ps"] = round(life_spend_ps, 1)
    details["es_spend_ps"] = round(es_cost_drain_ps, 1)
    details["reduced_recovery_ps"] = round(rec_under_red, 1)
    # Require real sustained recovery (>= 95/s non-flask or >= 150/s incl. flask emergency sustain)
    if rec_under_red < 95.0 and (rec_under_red + flask_sustain_ps * 0.62) < 150.0:
        failed.append(f"weak_reduced_recovery_{rec_under_red:.0f}ps")

    # Margin score 0..100
    if not failed:
        margin_score = round(min(100.0, max(50.0, 55.0 + worst_rem_pct * 0.85)), 2)
    else:
        margin_score = round(max(0.0, 45.0 - 15.0 * len(failed) + min(0.0, worst_rem_pct) * 0.5), 2)

    return HardcoreStressReport(
        passed=(len(failed) == 0),
        margin_score=margin_score,
        worst_remaining_pool_pct=round(worst_rem_pct, 1),
        failed_checks=failed,
        details=details,
    )


_DEFAULT_INTERLEAVED_ROUTE_BY_PROFILE: dict[str, str] = {
    "waystone_t1": "t1-MapBloomingField-compact",
    "waystone_t10": "t10-MapGreenhouse-compact",
    "waystone_t15": "t15-MapHeadland-compact",
    "waystone_t15_juiced": "t15_juiced-MapHeadland-compact",
}


def _resolve_interleaved_route(
    profile: MapProfile | str,
    interleaved_route: dict[str, Any] | str | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load an expanded Waystone route dict and its scenario `manual_only` modifiers."""
    if isinstance(interleaved_route, dict):
        return interleaved_route, {}
    from poe2_engine.waystone_map_benchmark import load_waystone_map_pack

    wpack = load_waystone_map_pack()
    if isinstance(interleaved_route, str) and interleaved_route.strip():
        route = wpack.route_by_id(interleaved_route.strip())
    else:
        prof_key = profile if isinstance(profile, str) else "waystone_t15"
        route_id = _DEFAULT_INTERLEAVED_ROUTE_BY_PROFILE.get(prof_key, "t15-MapHeadland-compact")
        route = wpack.route_by_id(route_id)
    scen = wpack.scenario_by_id(str(route.get("scenario", "t15")))
    return route, dict(scen.get("manual_only") or {})


@dataclass
class RouteTotals:
    """Unrounded counters for pooling routes of different lengths and difficulty."""
    attempts: int = 0
    completions: int = 0
    deathless: int = 0
    elapsed: float = 0.0
    combat: float = 0.0
    travel: float = 0.0
    boss: float = 0.0
    cleared_hp: float = 0.0

    @property
    def maps_per_hour(self):
        return 3600 * self.completions / self.elapsed if self.elapsed else 0.0

    @property
    def mapping_dps(self):
        return self.cleared_hp / self.combat if self.combat else 0.0


@dataclass(frozen=True)
class RoutePayment:
    """Cost of a complete use and any additional drain during a held action."""
    uses_per_second: float
    mana: float
    life: float
    mana_drain: float = 0.0
    life_drain: float = 0.0

    def cost(self, seconds: float) -> tuple[float, float]:
        # A short contact still starts an action. Only a held skill can
        # release early and pay a fraction of its full channel drain.
        uses = max(1.0, self.uses_per_second * seconds)
        return (self.mana * uses + self.mana_drain * seconds,
                self.life * uses + self.life_drain * seconds)


@_snapshot_constants
def _simulate_interleaved_waystone_route(
    stats: BuildStats,
    route: dict[str, Any],
    *,
    main_gem: GemInfo | None = None,
    runs: int = 8,
    seed: int = 4242,
    boss_stats: BuildStats | None = None,
    combo_rotation_mult: float = 1.0,
    clear_gem: GemInfo | None = None,
    playstyle: str = "balanced",
    stop_at_objective: bool = True,
    pob_evade_enemy_level: int | None = None,
    scenario_modifiers: dict[str, Any] | None = None,
    stats_already_adjusted_for_mods: bool = False,
    overlap: float = 0.0,
    rotation_accounted: bool = False,
    totals: RouteTotals | None = None,
    pack_payment: RoutePayment | None = None,
    boss_payment: RoutePayment | None = None,
    pack_geometry: Any | None = None,
    group_witnesses: Any | None = None,
) -> MapSimReport:
    """Opt-in interleaved Waystone route simulator (`MAPPING.md` line 89).

    Follows `route['steps']` in index order (`return`, `pack`, `magic`, `rare`, `boss`, `cleanup`,
    `optional`), using effective monster level & accuracy, carrying Life/ES/Mana/Flasks/cooldowns
    continuously across steps without refilling at the boss, tracking `boss_defeat_seconds`,
    `last_required_rare_seconds`, and `objective_seconds` (`required_through`), and reporting raw
    `completed_maps_per_elapsed_hour` separately from weighted `maps_per_hour`.
    """
    ps = normalize_playstyle(playstyle)
    rng = random.Random(seed)
    pack_gem = clear_gem if clear_gem is not None else main_gem
    b_stats = boss_stats or stats

    eff_level = int(route.get("level", 79))
    acc_base = float(route.get("accuracy_base") or _monster_accuracy(eff_level, 1893.0))
    req_idx = int(route.get("required_through") or len(route.get("steps") or ()))
    mods = dict(scenario_modifiers or {})

    # Separate combat-model modifiers (`t15_juiced` manual_only); never re-applied if already baked into stats
    monster_speed_mult = 1.0 + float(mods.get("monster_attack_cast_move_pct", 0.0) or 0.0) / 100.0
    player_rec_mult = max(0.05, 1.0 + float(mods.get("player_life_es_recovery_pct", 0.0) or 0.0) / 100.0)
    player_flask_charges_mult = max(0.0, 1.0 + float(mods.get("player_flask_charges_gained_pct", 0.0) or 0.0) / 100.0)
    flask_carry_fractions_route = bool(_official_credit.allowed(
        "recovery_flask_charge_income", "fractions_and_reduced_gain",
        actor="Flask", action="kill_charges", source="sim",
    ))
    extra_ele_res = 0.0 if stats_already_adjusted_for_mods else float(mods.get("monster_additional_elemental_resist_pct", 0.0) or 0.0)
    shocked_patches = float(mods.get("shocked_ground_patches_per_100_tiles", 0.0) or 0.0)
    shock_ground_p = min(0.35, shocked_patches * 0.02) if shocked_patches > 0.0 else 0.0

    def _ele_res_dps_mult(st: BuildStats) -> float:
        if extra_ele_res <= 0.0:
            return 1.0
        shares = st.damage_shares() if hasattr(st, "damage_shares") else {}
        e_share = float(shares.get("fire", 0.0)) + float(shares.get("cold", 0.0)) + float(shares.get("lightning", 0.0))
        if e_share <= 0.0:
            tot = max(1e-6, st.physical_dps + st.fire_dps + st.cold_dps + st.lightning_dps + st.chaos_dps)
            e_share = (st.fire_dps + st.cold_dps + st.lightning_dps) / tot if tot > 1e-3 else 0.0
        if e_share <= 0.0:
            return 1.0
        base_m = 0.70  # standard map monster elemental res 30%
        juiced_m = max(0.25, 1.0 - min(75.0, 30.0 + extra_ele_res) / 100.0)
        return max(0.20, (1.0 - e_share) + e_share * (juiced_m / base_m))

    pack_res_mult = _ele_res_dps_mult(stats)
    boss_res_mult = _ele_res_dps_mult(b_stats)

    buffs_low = delivery_buffs(stats)
    has_ghost_dance = "ghost dance" in buffs_low
    has_blink = ("blink" in buffs_low) and float(getattr(stats, "blink_cooldown", 0.0) or 0.0) > 0.0

    gc = _constants()
    base_move_speed = max(1.0, float(gc.get("baseMoveSpeed", 3.7)))
    base_deflect_eff = float(gc.get("baseDeflectEffect", 40.0))
    max_deflect_eff = float(gc.get("maxDeflectEffect", 100.0))
    base_es_delay = float(gc.get("baseEsRechargeDelay", 4.0))

    coverage = _skill_coverage_factor(pack_gem, aoe_mod=stats.area_of_effect_mod, stats=stats, geometry=pack_geometry)
    move_mps = max(2.0, base_move_speed * max(0.6, stats.move_speed_mod))
    if pack_gem and "travel" in pack_gem.tags:
        move_mps *= 1.12
    if has_blink:
        _blink_mult = _blink_map_move_speed_mult(stats, base_move_speed=base_move_speed)
        if _blink_mult > 1.0 and _blink_credit("map_move_speed", _blink_mult):
            move_mps *= _blink_mult

    evade_p = _level_aware_evasion_avoid_prob(
        stats, eff_level, accuracy_base=acc_base, pob_evade_enemy_level=pob_evade_enemy_level
    )
    evade_p_boss = _level_aware_evasion_avoid_prob(
        b_stats, eff_level, accuracy_base=acc_base,
        pob_evade_enemy_level=None if rotation_accounted else pob_evade_enemy_level,
    )

    max_life = _effective_max_life(stats)
    max_es = max(0.0, stats.energy_shield)
    mom_frac = min(1.0, max(0.0, float(getattr(stats, "mind_over_matter_pct", 0.0) or 0.0) / 100.0))
    max_mana = max(0.0, float(getattr(stats, "mana_unreserved", 0.0) or 0.0))
    pool = max_life + max_es + (max_mana * mom_frac)
    chaos_pool = _chaos_hit_pool(stats, pool)
    normal_chaos_es = getattr(stats, "chaos_not_double_es_damage", False)

    block_p, spell_block_p, dmg_taken_on_block = _effective_block_probs(stats)
    avg_block_p = 0.5 * (block_p + spell_block_p)
    deflect_p = _additional_deflect_chance(stats)
    deflect_eff = float(stats.deflect_effect) if float(getattr(stats, "deflect_effect", 0.0) or 0.0) > 0.0 else base_deflect_eff
    deflect_mult = max(0.0, 1.0 - max(0.0, min(max_deflect_eff, deflect_eff)) / 100.0)
    armour_ele_pct = max(0.0, float(getattr(stats, "armour_applies_to_ele_pct", 0.0) or 0.0))
    min_ele_res = min(stats.fire_res, stats.cold_res, stats.lightning_res)
    chaos_immune = bool(getattr(stats, "chaos_immune", False))
    remnants_ps = _life_remnants_picked_up(stats)
    eternal_life = bool(getattr(stats, "eternal_life", False))
    eternal_youth = bool(
        getattr(stats, "eternal_youth", False)
        or (getattr(stats, "es_recharge_applies_to_life", False) and not getattr(stats, "es_recharge_applies_to_es", True))
    )
    lf = _recovery_flask(stats, "life")
    mf = _recovery_flask(stats, "mana")
    boon_present_route = ("alchemist's boon" in buffs_low) or (lf.alchemists_boon_regen > 0.0) or (mf.alchemists_boon_regen > 0.0)
    has_alchemist_boon_route = boon_present_route and _official_credit.allowed("alchemists_boon_passive_charge_income", "income")
    lf_regen_route = lf.regen + (lf.alchemists_boon_regen if has_alchemist_boon_route else 0.0)
    mf_regen_route = mf.regen + (mf.alchemists_boon_regen if has_alchemist_boon_route else 0.0)
    life_flask_base_route = lf.amount * (0.5 if eternal_youth else 1.0)
    life_flask_total = life_flask_base_route * player_rec_mult
    mana_flask_total = mf.amount
    pack_es_sac_ps = stats.es_sacrifice_per_sec(max(0.2, stats.speed))
    pack_es_loss_ps = stats.es_loss_per_sec(max(0.2, stats.speed)) if hasattr(stats, "es_loss_per_sec") else 0.0
    pack_es_sac_thresh = max_es * float(getattr(stats, "es_sacrifice_pct_on_cast", 0.0) or 0.0) / 100.0
    pack_es_sac_div = 1.0 + float(getattr(stats, "es_sacrifice_more", 0.0) or 0.0) / 100.0
    boss_es_sac_ps = b_stats.es_sacrifice_per_sec(max(0.2, b_stats.speed))
    boss_es_loss_ps = b_stats.es_loss_per_sec(max(0.2, b_stats.speed)) if hasattr(b_stats, "es_loss_per_sec") else 0.0
    boss_es_sac_thresh = max_es * float(getattr(b_stats, "es_sacrifice_pct_on_cast", 0.0) or 0.0) / 100.0
    boss_es_sac_div = 1.0 + float(getattr(b_stats, "es_sacrifice_more", 0.0) or 0.0) / 100.0
    blood_magic = bool(getattr(stats, "blood_magic", False))
    has_infernal_flame = bool(getattr(stats, "has_infernal_flame", False))
    es_delay_cfg = max(0.5, min(10.0, stats.es_recharge_delay if stats.es_recharge_delay > 0 else base_es_delay))
    es_recharge_ps = (
        max(0.0, stats.es_recharge_rate) * player_rec_mult
        if getattr(stats, "es_recharge_applies_to_es", True)
        else 0.0
    )
    life_recharge_ps = (
        max(0.0, getattr(stats, "life_recharge", 0.0)) * player_rec_mult
        if getattr(stats, "es_recharge_applies_to_life", False)
        else 0.0
    )
    phys_mh = max(1.0, stats.phys_max_hit)
    ele_mh = max(1.0, stats.min_ele_max_hit)
    chaos_mh = float(stats.chaos_max_hit) if float(stats.chaos_max_hit or 0.0) > 1.0 else min(phys_mh, ele_mh)

    sg_pack = _rotation_optimizer.overlap_gain(stats, _rotation_optimizer.shotgun_overlap_factor(
        stats.projectile_count,
        can_shotgun=bool(not getattr(stats, "projectiles_not_fired", False) and (getattr(stats, "can_shotgun", False) or stats.skill_flags.get("merging"))),
        projectiles_not_fired=bool(getattr(stats, "projectiles_not_fired", False)),
        spread_std_dev=float(getattr(stats, "spread_std_dev", 0.0) or 0.0),
        target="pack",
        main_gem=pack_gem,
    )) * _rotation_optimizer.timed_release_factor(pack_gem, stats, "pack")
    if clear_gem is not None:
        pack_rot = 1.0
    elif (_rotation_optimizer.is_pure_multi_ailment_consumer(pack_gem, stats)
          or _rotation_optimizer.is_living_bomb_skill(pack_gem)) and float(combo_rotation_mult or 0.0) <= 0.0:
        pack_rot = 0.0
    else:
        pack_rot = max(0.45, min(1.0, max(float(combo_rotation_mult), 0.65 if getattr(stats, "consumes_freeze", False) else 0.0)))
    _lb_partner_ok: bool | None = None
    if _rotation_optimizer.is_living_bomb_skill(pack_gem):
        if clear_gem is not None:
            _lb_partner_ok = False
        elif group_witnesses is not None:
            _lb_partner_ok = bool(_rotation_optimizer._manual_hits(group_witnesses))
        else:
            _lb_partner_ok = float(combo_rotation_mult or 0.0) > 0.0 and bool(stats.skill_flags.get("paid_contact_cycle"))
    sk_up_pack = _skill_pack_uptime_factor(pack_gem, stats, has_hitting_partner=_lb_partner_ok)
    if pack_gem is not None and "payoff" in set(pack_gem.tags) and sk_up_pack == 0.72 and not getattr(stats, "projectiles_not_fired", False):
        sk_up_pack = 1.0
    meta_dps_pack = honest_meta_dps_multiplier(pack_gem, stats, for_pack=True)
    has_blasphemy_map = "blasphemy" in buffs_low and not getattr(stats, "cannot_apply_curses", False)
    pack_curse_factor = _pack_curse_factor(stats, buffs_low)
    delivered_pack_dps = max(
        1.0,
        stats.effective_dps * sg_pack * meta_dps_pack * sk_up_pack * pack_rot * pack_curse_factor * pack_res_mult,
    )

    sg_boss = _rotation_optimizer.overlap_gain(b_stats, _rotation_optimizer.shotgun_overlap_factor(
        b_stats.projectile_count,
        can_shotgun=bool(not getattr(b_stats, "projectiles_not_fired", False) and (getattr(b_stats, "can_shotgun", False) or b_stats.skill_flags.get("merging"))),
        projectiles_not_fired=bool(getattr(b_stats, "projectiles_not_fired", False)),
        spread_std_dev=float(getattr(b_stats, "spread_std_dev", 0.0) or 0.0),
        target="pinnacle",
        main_gem=main_gem,
    ))
    sk_up_boss = _skill_boss_uptime_factor(main_gem, b_stats)
    meta_dps_boss = honest_meta_dps_multiplier(main_gem, b_stats, group_witnesses=group_witnesses)
    boss_cadence = sk_up_boss * max(0.0, min(1.0, float(combo_rotation_mult)))
    delivered_boss_dps = max(1.0, b_stats.effective_dps * sg_boss * meta_dps_boss * boss_cadence * boss_res_mult)
    if rotation_accounted or stats.skill_flags.get("paid_contact_cycle"):
        # Candidate probes already paid for setup and single-target projectile overlap.
        # Mana is simulated on the route and only pack hits receive area coverage.
        delivered_pack_dps = max(1.0, stats.effective_dps * stats.pack_share * pack_curse_factor * pack_res_mult * meta_dps_pack)
        delivered_boss_dps = max(1.0, b_stats.effective_dps * boss_res_mult * meta_dps_boss)

    pack_burn = _map_burn(clear_gem or main_gem, stats, boss_stats)
    pack_min_clear_s = 0.32 if has_blasphemy_map else 0.35
    if coverage >= 6.5 and stats.speed >= 2.0:
        fast_cut = min(0.17, (coverage - 5.5) * 0.025)
        pack_min_clear_s = max(0.18, 0.35 - fast_cut)

    eff_overlap = min(1.0, max(0.0, float(overlap)))
    use_time = 0.0
    if rotation_accounted and pack_gem and not set(pack_gem.tags) & {"minion", "totem", "trigger", "meta"}:
        if stats.speed > 0:
            use_time = 1.0 / _uses_per_second(pack_gem, stats)

    steps = list(route.get("steps") or [])
    required_rares_total = sum(1 for st in steps if st["kind"] == "rare" and int(st["index"]) <= req_idx)

    completions = 0
    survivals = 0
    total_elapsed_s = 0.0
    total_pack_s = 0.0
    total_travel_s = 0.0
    total_boss_s = 0.0
    total_boss_defeat_s = 0.0
    boss_defeat_count = 0
    total_last_rare_s = 0.0
    last_rare_count = 0
    total_objective_s = 0.0
    total_full_route_s = 0.0
    total_mana_starved = 0
    raw_seconds = 0.0
    cleared_hp = 0.0

    for run_idx in range(runs):
        life = max_life
        es = max_es
        mana = max_mana
        life_flask_charges = 0.0 if stats.no_life_flask_recovery else lf.capacity
        mana_flask_charges = mf.capacity
        es_recharge_delay = 0.0
        route_gd_interval, route_gd_cap, route_gd_runs_at_cap = _ghost_dance_params(has_ghost_dance, stats, 1.0)
        ghost_shrouds = _opening_shrouds(has_ghost_dance, cap=route_gd_cap)
        ghost_shroud_timer = 0.0

        dead = False
        had_death = False
        portals_left = 1 if ps == "softcore" else 0
        clock_s = 0.0
        run_travel_s = 0.0
        run_pack_s = 0.0
        run_boss_s = 0.0
        boss_killed = False
        req_rares_killed = 0
        boss_defeat_at: float | None = None
        last_req_rare_at: float | None = None
        objective_at: float | None = None
        objective_done = False

        for step in steps:
            if dead:
                break
            st_idx = int(step["index"])
            if rotation_accounted:
                # Extra rare swings on a slow setup must not change subsequent pack rolls.
                rng.seed(seed + 1009 * run_idx + st_idx)
            st_kind = str(step["kind"])
            groups = step.get("enemies") or []
            walk_s = float(step.get("incoming_m") or 0.0) / move_mps

            # 1. Simulated travel clock BEFORE node contact (no free full resets!)
            if walk_s > 0.0:
                if has_ghost_dance:
                    if ghost_shrouds < route_gd_cap:
                        ghost_shroud_timer += walk_s
                        while ghost_shroud_timer >= route_gd_interval:
                            ghost_shroud_timer -= route_gd_interval
                            if ghost_shrouds < route_gd_cap:
                                ghost_shrouds += 1
                                if ghost_shrouds >= route_gd_cap and not route_gd_runs_at_cap:
                                    ghost_shroud_timer = 0.0
                                    break
                    elif route_gd_runs_at_cap:
                        ghost_shroud_timer += walk_s
                        while ghost_shroud_timer >= route_gd_interval:
                            ghost_shroud_timer -= route_gd_interval
                if not chaos_immune and not stats.no_life_flask_recovery:
                    life = min(max(max_life, life), life + max(0.0, stats.life_regen) * player_rec_mult * walk_s)
                if max_es > 0.0 and stats.es_regen > 0.0:
                    es = min(max_es, es + max(0.0, stats.es_regen) * player_rec_mult * walk_s)
                if max_mana > 0.0 and not blood_magic and not has_infernal_flame:
                    mana = min(max_mana, mana + max(0.0, stats.mana_regen) * walk_s)
                rech_win = max(0.0, walk_s - es_recharge_delay)
                es_recharge_delay = max(0.0, es_recharge_delay - walk_s)
                if rech_win > 0.0:
                    if max_es > 0.0 and es_recharge_ps > 0.0:
                        es = min(max_es, es + es_recharge_ps * rech_win)
                    if not chaos_immune and life_recharge_ps > 0.0:
                        life = min(max(max_life, life), life + life_recharge_ps * rech_win)

            if st_kind == "return" or not groups:
                run_travel_s += walk_s
                clock_s += walk_s
                continue

            shock_mult = 1.20 if (shock_ground_p > 0.0 and rng.random() < shock_ground_p) else 1.0

            # 2A. Interleaved Map Boss step (carries exact Life/ES/Mana/Flasks without auto-refilling!)
            if st_kind == "boss":
                run_travel_s += walk_s
                clock_s += walk_s
                boss_hp = sum(float(g["life"]) * int(g["count"]) for g in groups)
                b_atk_min = max((float(g["attack_test_min"]) for g in groups), default=450.0)
                b_atk_max = max((float(g["attack_test_max"]) for g in groups), default=750.0)
                dt = 0.25
                boss_hp_full = boss_hp
                b_elapsed = 0.0
                paid_seconds = 0.0
                paid_mana = paid_life = 0.0
                b_timeout = 90.0
                b_hit_interval = max(0.75, MAP_BOSS_HIT_SECONDS / monster_speed_mult)
                b_slam_interval = max(3.5, 6.0 / monster_speed_mult)
                next_b_hit = b_hit_interval
                next_b_slam = b_slam_interval
                slam_dodge_p = 0.0 if b_stats.cannot_dodge_roll else min(0.85, max(0.35, 0.50 + (b_stats.move_speed_mod - 1.0) * 0.55))

                while b_elapsed < b_timeout and boss_hp > 0.0 and not dead:
                    b_elapsed += dt
                    clock_s += dt
                    run_boss_s += dt
                    if boss_payment:
                        # Pay the opening action once, then only incremental costs.
                        mana_due, _ = boss_payment.cost(paid_seconds + dt)
                        cost_dt = max(0.0, mana_due - paid_mana)
                    else:
                        cost_dt = 0.0 if (blood_magic or has_infernal_flame) else b_stats.effective_mana_drain_per_sec(max(0.2, b_stats.speed)) * dt
                    if max_mana > 0.0 and not blood_magic and not has_infernal_flame:
                        mana = min(
                            max_mana,
                            mana + (max(0.0, b_stats.mana_regen) + max(0.0, b_stats.mana_leech_rate) + max(0.0, b_stats.mana_on_hit_rate)) * dt,
                        )
                        if cost_dt > 0.1 and mana < max(cost_dt, max_mana * 0.25) and mana_flask_charges >= mf.cost:
                            mana_flask_charges -= mf.cost
                            mana = min(max_mana, mana + mana_flask_total * mf.fraction(dt * 4))

                    if boss_payment:
                        paid_mana += min(cost_dt, mana)
                    if cost_dt <= 0.1 or mana >= cost_dt:
                        if cost_dt > 0.0:
                            mana = max(0.0, mana - cost_dt)
                        dmg_tick = delivered_boss_dps * dt * 0.88 * rng.uniform(0.94, 1.06)
                        act_ratio = 1.0
                    else:
                        total_mana_starved += 1
                        act_ratio = max(0.15, mana / max(1e-6, cost_dt))
                        mana = 0.0
                        dmg_tick = delivered_boss_dps * dt * 0.88 * act_ratio  # act_ratio already is the paid share

                    b_es_sac_paid = boss_es_sac_ps > 0.0 and es >= boss_es_sac_thresh
                    if boss_es_sac_ps > 0.0 and boss_es_sac_div > 1.0 and not b_es_sac_paid:
                        dmg_tick /= boss_es_sac_div
                    dmg_tick *= _fresh_boss(b_elapsed)
                    boss_hp -= dmg_tick
                    if max_es > 0.0:
                        if b_es_sac_paid:
                            es = max(0.0, es - boss_es_sac_ps * dt * act_ratio)
                        if boss_es_loss_ps > 0.0:
                            es = max(0.0, es - boss_es_loss_ps * dt * act_ratio)
                    if boss_payment:
                        paid_seconds += dt * act_ratio
                        _, life_due = boss_payment.cost(paid_seconds)
                        life = max(1.0, life - (life_due - paid_life))
                        paid_life = life_due
                    if not chaos_immune:
                        if not stats.no_life_flask_recovery:
                            life = min(max(max_life, life), life + max(0.0, b_stats.life_regen) * player_rec_mult * dt)
                        life = _recover_life(b_stats, life, max_life,
                            (max(0.0, b_stats.life_leech_rate) + max(0.0, b_stats.life_on_hit_rate)) * player_rec_mult * dt * act_ratio,
                            b_stats.life_leech_rate * player_rec_mult * dt * act_ratio)
                    if max_es > 0.0:
                        if b_stats.es_regen > 0.0:
                            es = min(max_es, es + max(0.0, b_stats.es_regen) * player_rec_mult * dt)
                        if b_stats.es_leech_rate > 0.0:
                            es = min(max_es, es + max(0.0, b_stats.es_leech_rate) * player_rec_mult * dt * act_ratio)
                        if es_recharge_delay > 0.0:
                            es_recharge_delay = max(0.0, es_recharge_delay - dt)
                        elif es_recharge_ps > 0.0:
                            es = min(max_es, es + es_recharge_ps * dt)

                    if not stats.no_life_flask_recovery and not chaos_immune and life < max_life * 0.60 and life_flask_charges >= lf.cost:
                        life_flask_charges -= lf.cost
                        _lf_heal = life_flask_base_route * lf.instant + life_flask_total * (1.0 - lf.instant) * 0.45
                        life = min(max(max_life, life), life + _lf_heal)

                    # Boss normal attack probe from extracted actor damage range
                    if boss_hp > 0.0 and b_elapsed >= next_b_hit:
                        next_b_hit += b_hit_interval * rng.uniform(0.85, 1.15)
                        if rng.random() > 0.35 and rng.random() > evade_p_boss:
                            is_phys_b = rng.random() < 0.55
                            b_blk = block_p if is_phys_b else spell_block_p
                            blk_m = dmg_taken_on_block if (b_blk > 0.0 and rng.random() < b_blk) else 1.0
                            if blk_m > 0.0:
                                raw_b = rng.uniform(b_atk_min, b_atk_max) * 2.2 * shock_mult * blk_m
                                if deflect_p > 0.0 and rng.random() < deflect_p:
                                    raw_b *= deflect_mult
                                hit_b = (
                                    _mitigated_damage(raw_b, phys_mh, pool, armour=b_stats.armour, is_phys=True)
                                    if is_phys_b
                                    else _mitigated_damage(
                                        raw_b * 1.35, ele_mh, pool, armour=b_stats.armour, is_ele=True,
                                        armour_applies_to_ele_pct=armour_ele_pct, ele_res=min_ele_res,
                                    )
                                )
                                if hit_b > 0.0:
                                    es_recharge_delay = es_delay_cfg
                                    es, mana, life, _ = _apply_hit_damage(
                                        hit_b, es, mana, life, mom_frac=mom_frac,
                                        chaos_immune=chaos_immune, eternal_life=eternal_life,
                                    )

                    # Boss heavy slam probe
                    if boss_hp > 0.0 and life > 0.0 and b_elapsed >= next_b_slam:
                        next_b_slam += b_slam_interval * rng.uniform(0.90, 1.15)
                        if rng.random() > slam_dodge_p:
                            raw_s = b_atk_max * 4.2 * shock_mult
                            if deflect_p > 0.0 and rng.random() < deflect_p:
                                raw_s *= deflect_mult
                            slam_b = _mitigated_damage(raw_s, phys_mh, pool, armour=b_stats.armour, is_phys=True)
                            if slam_b > 0.0:
                                es_recharge_delay = es_delay_cfg
                                es, mana, life, _ = _apply_hit_damage(
                                    slam_b, es, mana, life, mom_frac=mom_frac,
                                    chaos_immune=chaos_immune, eternal_life=eternal_life,
                                )

                    if life <= 0.0:
                        had_death = True
                        if portals_left > 0:
                            portals_left -= 1
                            clock_s += 10.0
                            run_boss_s += 10.0
                            # GGG boss-reset rule & boss_start_damage_reduction: a portal retry meets a fresh full-HP boss!
                            boss_hp = boss_hp_full
                            b_elapsed = 0.0
                            paid_seconds = 0.0
                            paid_mana = paid_life = 0.0
                            next_b_hit = b_hit_interval * rng.uniform(0.7, 1.1)
                            next_b_slam = b_slam_interval * rng.uniform(0.8, 1.15)
                            life = max_life
                            es = max_es
                            mana = max_mana
                            life_flask_charges = 0.0 if stats.no_life_flask_recovery else lf.capacity
                            mana_flask_charges = mf.capacity
                            es_recharge_delay = 0.0
                        else:
                            dead = True
                            break

                if not dead and boss_hp <= 0.0:
                    boss_killed = True
                    boss_defeat_at = clock_s
                    if not chaos_immune and not stats.no_life_flask_recovery:
                        life = min(max(max_life, life), life + max(0.0, b_stats.life_on_kill) * player_rec_mult)
                        _b_linc = lf.gain * FLASK_CHARGES["unique"] * player_flask_charges_mult
                        if not flask_carry_fractions_route:
                            _b_linc = math.floor(_b_linc)
                        life_flask_charges = min(lf.capacity, life_flask_charges + _b_linc)
                    if max_es > 0.0:
                        es = min(max_es, es + max(0.0, b_stats.es_on_kill) * player_rec_mult)
                    if max_mana > 0.0 and not blood_magic and not has_infernal_flame:
                        mana = min(max_mana, mana + max(0.0, b_stats.mana_on_kill))
                        _b_minc = mf.gain * FLASK_CHARGES["unique"] * player_flask_charges_mult
                        if not flask_carry_fractions_route:
                            _b_minc = math.floor(_b_minc)
                        mana_flask_charges = min(mf.capacity, mana_flask_charges + _b_minc)
                elif not dead:
                    # Timed out on boss
                    dead = True
                    break

            # 2B. Interleaved Pack / Magic / Rare contact step
            else:
                hp = sum(float(g["life"]) * int(g["count"]) for g in groups)
                biggest = max((float(g["life"]) for g in groups), default=0.0)
                work = max(biggest, hp / max(1.0, coverage))
                floor_step = max(0.50, pack_min_clear_s) if st_kind == "rare" else pack_min_clear_s
                if use_time:
                    targets = sum(int(g["count"]) for g in groups)
                    floor_step = max(floor_step, use_time * max(1.0, targets / coverage))
                p_es_sac_paid = pack_es_sac_ps > 0.0 and es >= pack_es_sac_thresh
                eff_contact_dps = (
                    max(1.0, delivered_pack_dps / pack_es_sac_div)
                    if (pack_es_sac_ps > 0.0 and pack_es_sac_div > 1.0 and not p_es_sac_paid)
                    else delivered_pack_dps
                )
                work_s = (work / eff_contact_dps) * rng.uniform(0.90, 1.10)
                est_dur = max(floor_step, work_s if pack_burn is None else pack_burn.fresh_target(work_s))

                # Action cost & mana starvation check BEFORE completing kills
                if pack_payment:
                    mana_need, life_need = pack_payment.cost(est_dur)
                    life = max(1.0, life - min(life_need, pack_payment.life))
                else:
                    casts_step = max(1.0, max(0.2, stats.speed) * est_dur)
                    per_use_need = max(0.0, stats.mana_cost) * casts_step
                    chan_need = stats.effective_mana_drain_per_sec(max(0.2, stats.speed)) * est_dur
                    mana_need = 0.0 if (blood_magic or has_infernal_flame) else max(per_use_need, chan_need)
                if max_mana > 0.0 and not blood_magic and not has_infernal_flame:
                    mana_avail = mana + (max(0.0, stats.mana_regen) + max(0.0, stats.mana_leech_rate)
                                         + max(0.0, stats.mana_on_hit_rate)) * est_dur
                    if mana_need > mana_avail and mana_flask_charges >= mf.cost:
                        mana_flask_charges -= mf.cost
                        mana_avail += mana_flask_total * mf.fraction(est_dur + .5)
                    if mana_need > mana_avail + 1e-6:
                        total_mana_starved += 1
                        throttle = max(0.30, mana_avail / max(1e-6, mana_need))
                        duration = est_dur / throttle
                        mana = 0.0
                    else:
                        duration = est_dur
                        mana = min(max_mana, max(0.0, mana_avail - mana_need))
                else:
                    duration = est_dur
                if duration > 90.0:  # the time limit of its boss
                    clock_s += 90.0
                    dead = True
                    break

                step_overlap = eff_overlap * min(walk_s, duration)
                run_travel_s += walk_s
                run_pack_s += duration
                clock_s += walk_s + duration - step_overlap

                # Incoming contact damage from spawned enemy groups
                enemy_count = sum(int(g["count"]) for g in groups)
                avg_atk = sum(0.5 * (float(g["attack_test_min"]) + float(g["attack_test_max"])) * int(g["count"]) for g in groups) / max(1, enemy_count)
                if rng.random() > evade_p * 0.75:
                    raw_contact = avg_atk * min(4.5, 0.55 * math.sqrt(enemy_count)) * min(duration, 2.8) * monster_speed_mult * shock_mult
                    raw_contact *= 1.0 - avg_block_p * 0.5 * (1.0 - dmg_taken_on_block)
                    if deflect_p > 0.0:
                        raw_contact *= (1.0 - deflect_p) + deflect_p * deflect_mult
                    is_chaos_c = rng.random() < 0.12
                    mit_c = (
                        (0.0 if chaos_immune else _mitigated_damage(raw_contact, chaos_mh, chaos_pool))
                        if is_chaos_c
                        else _mitigated_damage(raw_contact, min(phys_mh, ele_mh), pool, armour=stats.armour, is_phys=True)
                    )
                    if mit_c > 0.0:
                        es_recharge_delay = es_delay_cfg
                        es, mana, life, _ = _apply_hit_damage(
                            mit_c, es, mana, life, mom_frac=mom_frac,
                            is_chaos=is_chaos_c, chaos_immune=chaos_immune,
                            chaos_not_double_es_damage=normal_chaos_es, eternal_life=eternal_life,
                        )
                        if life > 0.0 and has_ghost_dance and ghost_shrouds > 0 and max_es > 0.0:
                            ghost_shrouds -= 1
                            es = min(max_es, es + (stats.evasion * 0.02) * player_rec_mult * min(4.0, duration))

                # Variable randomized rare attack schedule (no artificial 1.0s DPS cutoff!)
                if life > 0.0 and st_kind == "rare":
                    rare_grp = next((g for g in groups if g["rarity"] == "rare"), groups[0])
                    r_atk_t = rng.uniform(0.25, 1.30) / max(0.5, monster_speed_mult)
                    while r_atk_t < duration and life > 0.0:
                        if rng.random() > evade_p:
                            is_phys_r = rng.random() < 0.55
                            r_blk = block_p if is_phys_r else spell_block_p
                            r_blk_m = dmg_taken_on_block if (r_blk > 0.0 and rng.random() < r_blk) else 1.0
                            if r_blk_m > 0.0:
                                is_heavy_r = rng.random() < 0.45
                                mult_r = 3.1 if is_heavy_r else 1.85
                                raw_r = float(rare_grp["attack_test_max"]) * mult_r * shock_mult * r_blk_m
                                if deflect_p > 0.0 and rng.random() < deflect_p:
                                    raw_r *= deflect_mult
                                mit_r = (
                                    _mitigated_damage(raw_r, phys_mh, pool, armour=stats.armour, is_phys=True)
                                    if is_phys_r
                                    else _mitigated_damage(
                                        raw_r * 1.25, ele_mh, pool, armour=stats.armour, is_ele=True,
                                        armour_applies_to_ele_pct=armour_ele_pct, ele_res=min_ele_res,
                                    )
                                )
                                if mit_r > 0.0:
                                    es_recharge_delay = es_delay_cfg
                                    es, mana, life, _ = _apply_hit_damage(
                                        mit_r, es, mana, life, mom_frac=mom_frac,
                                        chaos_immune=chaos_immune, eternal_life=eternal_life,
                                    )
                        r_atk_t += rng.uniform(1.15, 1.75) / max(0.5, monster_speed_mult)

                if life <= 0.0:
                    had_death = True
                    if portals_left > 0:
                        portals_left -= 1
                        clock_s += 10.0
                        life = max_life
                        es = max_es
                        mana = max_mana
                        life_flask_charges = 0.0 if stats.no_life_flask_recovery else lf.capacity
                        mana_flask_charges = mf.capacity
                        es_recharge_delay = 0.0
                    else:
                        dead = True
                        break

                # No overkill credit, no HP for a contact lost on the last portal.
                cleared_hp += hp
                # Active-combat + actual on-kill recovery (only credited after surviving the contact!)
                if not chaos_immune:
                    life_gain = (
                        (0.0 if stats.no_life_flask_recovery else max(0.0, stats.life_regen) * duration)
                        + (max(0.0, stats.life_leech_rate) + max(0.0, stats.life_on_hit_rate)) * duration
                        + (0.0 if stats.no_life_flask_recovery else max(0.0, stats.life_on_kill) * enemy_count)
                    ) * player_rec_mult
                    if pack_payment:
                        life_gain = max(1.0 - life, life_gain - max(0.0, life_need - pack_payment.life))
                    life = _recover_life(stats, life, max_life, life_gain, stats.life_leech_rate * duration * player_rec_mult)
                    if remnants_ps:
                        life = _with_life_remnants(life, max_life, remnants_ps, duration, enemy_count, player_rec_mult)
                    if not stats.no_life_flask_recovery:
                        charge_gain = sum(int(g["count"]) * FLASK_CHARGES.get(g["rarity"], 0.5) for g in groups) * player_flask_charges_mult
                        _linc = lf.gain * charge_gain
                        if not flask_carry_fractions_route:
                            _linc = math.floor(_linc)
                        life_flask_charges = min(lf.capacity, life_flask_charges + _linc + lf_regen_route * duration)
                        if life < max_life * 0.65 and life_flask_charges >= lf.cost:
                            life_flask_charges -= lf.cost
                            _grad_f = min(1.0, (duration + 1.5) / lf.duration) if lf.duration > 0 else 1.0
                            _lf_heal = life_flask_base_route * lf.instant + life_flask_total * (1.0 - lf.instant) * _grad_f
                            life = min(max(max_life, life), life + _lf_heal)
                if max_es > 0.0:
                    if p_es_sac_paid:
                        es = max(0.0, es - pack_es_sac_ps * duration)
                    if pack_es_loss_ps > 0.0:
                        es = max(0.0, es - pack_es_loss_ps * duration)
                    es_gain = (
                        max(0.0, stats.es_regen) * duration
                        + max(0.0, stats.es_leech_rate) * duration
                        + max(0.0, stats.es_on_kill) * enemy_count
                    ) * player_rec_mult
                    es = min(max_es, es + es_gain)
                if max_mana > 0.0 and not blood_magic and not has_infernal_flame:
                    mana = min(max_mana, mana + max(0.0, stats.mana_on_kill) * enemy_count)
                    m_charge_gain = sum(int(g["count"]) * FLASK_CHARGES.get(g["rarity"], 0.5) for g in groups) * player_flask_charges_mult
                    _minc = mf.gain * m_charge_gain
                    if not flask_carry_fractions_route:
                        _minc = math.floor(_minc)
                    mana_flask_charges = min(mf.capacity, mana_flask_charges + _minc + mf_regen_route * duration)
                    if mana < max_mana * 0.45 and mana_flask_charges >= mf.cost:
                        mana_flask_charges -= mf.cost
                        mana = min(max_mana, mana + mana_flask_total * mf.fraction(duration + 1.5))

                if st_kind == "rare" and st_idx <= req_idx:
                    req_rares_killed += 1
                    last_req_rare_at = clock_s

            # 3. Objective milestone check (`required_through` = later of boss and final required rare)
            if st_idx == req_idx and not dead and boss_killed and req_rares_killed >= required_rares_total:
                objective_done = True
                objective_at = clock_s
                if stop_at_objective:
                    break

        raw_seconds += clock_s
        if not dead and not had_death and objective_done:
            survivals += 1
        if not dead and objective_done:
            completions += 1
        else:
            # Unfinished run accrues failed-objective penalty for weighted maps_per_hour, while raw elapsed rate stays unpadded
            clock_s += 90.0

        if boss_defeat_at is not None:
            total_boss_defeat_s += boss_defeat_at
            boss_defeat_count += 1
        if last_req_rare_at is not None:
            total_last_rare_s += last_req_rare_at
            last_rare_count += 1
        total_objective_s += float(objective_at if objective_at is not None else clock_s)
        total_full_route_s += clock_s
        total_elapsed_s += clock_s
        total_pack_s += run_pack_s
        total_travel_s += run_travel_s
        total_boss_s += run_boss_s

    avg_clear = total_elapsed_s / max(1, runs)
    completion_rate = completions / max(1, runs)
    survival_rate = survivals / max(1, runs)
    weighted_mph = (3600.0 / max(30.0, avg_clear)) * (0.25 + 0.75 * completion_rate)
    raw_completed_mph = (3600 * completions / raw_seconds) if raw_seconds > 0.0 else 0.0
    if totals is not None:
        totals.attempts += runs
        totals.completions += completions
        totals.deathless += survivals
        totals.elapsed += raw_seconds
        totals.combat += total_pack_s
        totals.travel += total_travel_s
        totals.boss += total_boss_s
        totals.cleared_hp += cleared_hp

    speed_score = min(65.0, 2.2 * min(22.0, weighted_mph) + 1.1 * max(0.0, weighted_mph - 22.0))
    if ps == "softcore":
        reliability_score = 27.0 * completion_rate + 8.0 * survival_rate
    elif ps == "hardcore":
        reliability_score = 15.0 * completion_rate + 20.0 * survival_rate
    else:
        reliability_score = 22.0 * completion_rate + 13.0 * survival_rate
    map_score = round(min(100.0, speed_score + reliability_score), 2)

    return MapSimReport(
        map_name=str(route.get("id") or route.get("area_id") or "Waystone Route"),
        runs=runs,
        completion_rate=round(completion_rate, 3),
        survival_rate=round(survival_rate, 3),
        avg_clear_seconds=round(avg_clear, 1),
        maps_per_hour=round(weighted_mph, 1),
        pack_clear_seconds=round(total_pack_s / max(1, runs), 1),
        travel_seconds=round(total_travel_s / max(1, runs), 1),
        boss_seconds=round(total_boss_s / max(1, runs), 1),
        coverage_factor=round(coverage, 2),
        map_score=map_score,
        completed_maps_per_elapsed_hour=round(raw_completed_mph, 2),
        boss_defeat_seconds=round(total_boss_defeat_s / boss_defeat_count, 2) if boss_defeat_count > 0 else None,
        last_required_rare_seconds=round(total_last_rare_s / last_rare_count, 2) if last_rare_count > 0 else None,
        objective_seconds=round(total_objective_s / max(1, runs), 2),
        full_route_seconds=round(total_full_route_s / max(1, runs), 2),
        effective_enemy_level=eff_level,
        effective_enemy_accuracy=acc_base,
        effective_evade_prob=round(evade_p, 4),
        mana_starved_contacts=total_mana_starved,
        route_id=str(route.get("id") or ""),
        stop_at_objective=stop_at_objective,
    )


def frozen_shares(stats: BuildStats, tags) -> tuple[float, float]:
    """Share of a normal pack and of a rare monster's fight that a build with real Freeze buildup spends Frozen."""
    fb = max(
        float(getattr(stats, "freeze_buildup_avg", 0.0) or 0.0),
        float(getattr(stats, "freeze_chance", 0.0) or 0.0),
    )
    if stats.cannot_freeze or (stats.cold_cannot_freeze and not stats.lightning_can_freeze) or fb < 15.0:
        return 0.0, 0.0
    return min(0.78, 0.56 + min(0.22, fb / 220.0)), min(0.45, 0.28 + min(0.17, fb / 300.0))


def _compute_exposure_profile(
    stats: BuildStats,
    pack_gem: GemInfo | None,
    coverage: float,
    *,
    geometry: Any | None = None,
) -> dict[str, float]:
    """Compute data-driven pack/rare combat exposure metrics from real PoB2 stats and gem tags.

    Models offence & crowd control as legitimate defensive layers:
    - `first_hit_s`: time from pack engagement to first damaging hit (windup + charge/delay + projectile travel).
    - `init_cov_frac`: fraction of pack covered by the initial volley / explosion.
    - `cc_pack_frac` / `cc_rare_frac`: early neutralization from Freeze, Electrocute and Heavy Stun. Minion/Totem aggro asks its rule.
    - `range_buffer_s`: time until melee monsters have closed in (compressed in tight corridors).
    """
    tags = set(pack_gem.tags) if pack_gem is not None else set()
    mlow = pack_gem.name.lower() if pack_gem is not None else ""
    desc_low = (pack_gem.description or "").lower() if pack_gem is not None else ""
    buffs_low = {b.lower() for b in (stats.active_buffs or [])}
    action_speed = getattr(stats, "minion_speed", 0.0) if "minion" in tags else 0.0
    spd = max(0.35, float(action_speed or stats.speed or 1.2))

    # 1. Time to first damage (separates instant/fast attacks from charge-up or delayed detonators)
    if geometry is not None and str(getattr(geometry, "archetype", "") or ""):
        g_arch = str(getattr(geometry, "archetype", "") or "")
        g_travel = str(getattr(geometry, "travel", "") or "")
        eff_t = float(geometry.effective_action_time_s(move_speed_mod=float(stats.move_speed_mod or 1.0), engage_dist_m=4.5))
        if g_arch in ("charge_slam", "leap_travel"):
            windup = min(1.80, eff_t * 0.85)
        elif g_arch in ("minion_pack", "totem_summon"):
            windup = max(0.08, min(0.60, eff_t * 0.35))
        else:
            windup = min(1.25, eff_t * 0.50)
        fall_d = max(0.0, float(getattr(geometry, "fall_delay_s", 0.0) or 0.0))
        fuse_d = max(0.0, float(getattr(geometry, "fuse_s", 0.0) or 0.0))
        wall_d = max(0.0, float(getattr(geometry, "wall_delay_s", 0.0) or 0.0))
        chan_d = max(0.0, float(getattr(geometry, "min_channel_s", 0.0) or 0.0)) * 0.65
        proj_spd = max(0.0, float(getattr(geometry, "proj_speed_mps", 0.0) or 0.0))
        g_range = max(0.0, float(getattr(geometry, "range_m", 0.0) or 0.0))
        flight_d = min(0.35, min(7.0, max(2.5, g_range or 6.0)) / proj_spd) if proj_spd > 1.0 else 0.0
        curse_wait = 1.40 if (mlow == "hexblast" or "half of the duration has expired" in desc_low) else 0.0
        first_hit_s = max(0.08, windup + fall_d + fuse_d + wall_d + chan_d + flight_d + curse_wait)
    else:
        windup = min(1.10, 0.45 / spd)
        is_charge_release = (
            ("channelling" in tags and "sustained" not in tags and "travel" not in tags)
            or "lengthy charging" in desc_low
            or mlow in ("plasma blast", "snipe", "flameblast")
        )
        if mlow == "hexblast" or "half of the duration has expired" in desc_low:
            extra_delay = 1.40
        elif is_charge_release:
            extra_delay = 0.80
        elif mlow in ("lightning warp", "detonate dead", "living bomb", "untether"):
            extra_delay = 0.45
        elif "minion" in tags or "totem" in tags:
            extra_delay = -0.10
        elif "projectile" in tags:
            extra_delay = 0.14
        else:
            extra_delay = 0.05
        first_hit_s = max(0.08, windup + extra_delay)

    # 2. Initial pack coverage fraction
    init_cov_frac = min(0.98, max(0.25, coverage / 8.5))

    # 3. Early crowd-control / meatshield neutralization (require real buildup, not bare tags/strings!)
    cc_pack_layers: list[float] = []
    cc_rare_layers: list[float] = []
    f_p, f_r = frozen_shares(stats, tags)
    if f_p:
        cc_pack_layers.append(f_p)
        cc_rare_layers.append(f_r)
    if (not getattr(stats, "cannot_electrocute", False)) and float(getattr(stats, "electrocute_buildup_avg", 0.0) or 0.0) >= 10.0:
        cc_pack_layers.append(0.62)
        cc_rare_layers.append(0.36)
    if (not getattr(stats, "cannot_stun", False)) and float(getattr(stats, "heavy_stun_buildup_avg", 0.0) or 0.0) >= 15.0:
        cc_pack_layers.append(0.40)
        cc_rare_layers.append(0.22)
    eligible_meatshield_army = _is_eligible_meatshield(pack_gem, stats, buffs_low, tags)
    if eligible_meatshield_army and _official_credit.allowed("army_draws_pack_attacks", "share_of_attacks"):
        cc_pack_layers.append(0.50)
        cc_rare_layers.append(0.30)

    cc_pack_rem = 1.0
    for f in cc_pack_layers:
        cc_pack_rem *= (1.0 - f)
    cc_rare_rem = 1.0
    for f in cc_rare_layers:
        cc_rare_rem *= (1.0 - f)
    cc_pack_frac = min(0.84, 1.0 - cc_pack_rem)
    cc_rare_frac = min(0.55, 1.0 - cc_rare_rem)

    # 4. Engagement distance buffer before melee mobs reach the player
    if geometry is not None and str(getattr(geometry, "archetype", "") or ""):
        g_arch = str(getattr(geometry, "archetype", "") or "")
        g_travel = str(getattr(geometry, "travel", "") or "")
        if g_travel in ("charge", "leap", "flicker"):
            range_buffer_s = 0.0
        else:
            g_range = _pack_range(geometry)
            g_lunge = max(0.0, float(getattr(geometry, "lunge_m", 0.0) or 0.0))
            g_backflip = _credited_backflip_m(geometry)
            standoff_m = max(0.0, g_range - g_lunge + g_backflip * 0.85)
            if g_arch in ("minion_pack", "totem_summon"):
                standoff_m = max(standoff_m, 9.0)
            range_buffer_s = _closing_seconds(standoff_m)
    else:
        is_long_range = bool(tags & {"projectile", "chaining", "minion", "totem"}) or (
            "spell" in tags and "area" in tags and "melee" not in tags
        )
        is_medium_range = ("area" in tags or "slam" in tags or "nova" in tags or "travel" in tags) and not is_long_range
        if is_long_range:
            range_buffer_s = _closing_seconds(9.0)
        elif is_medium_range:
            range_buffer_s = _closing_seconds(5.0)
        else:
            range_buffer_s = 0.0

    return {
        "first_hit_s": first_hit_s,
        "init_cov_frac": init_cov_frac,
        "cc_pack_frac": cc_pack_frac,
        "cc_rare_frac": cc_rare_frac,
        "range_buffer_s": range_buffer_s,
    }


def _lv95_xp_efficiency(deathless_rate: float) -> float:
    """PoE2 Lv 95 net XP retention under the -10% XP death penalty (~18 juiced T15 maps = 10% XP bar)."""
    death_prob = max(0.0, min(1.0, 1.0 - float(deathless_rate)))
    return round(max(0.0, 1.0 - death_prob * 18.0), 3)


@dataclass
class _PackSetup:
    """Inputs shared by a single suite. Options and their stats stay alive throughout."""
    options: dict = field(default_factory=dict)
    contacts: dict = field(default_factory=dict)
    coverage: dict = field(default_factory=dict)
    exposure: dict = field(default_factory=dict)
    map_prepared: dict = field(default_factory=dict)
    boss_prepared: dict = field(default_factory=dict)
    valid_options: dict = field(default_factory=dict)


TRIGGERED = 37  # PoB2 SkillType.Triggered enum (1.0.1 client ActiveSkillType RID is 33)


def _only_triggered(gem: GemInfo) -> bool:
    """True only for skills the player does not directly cast/throw/attack (purely triggered or persistent auto-triggers).

    Traps, Warcries, Attacks with a triggered child (Viper Strike, Blade of Night), and player-cast Spells with a
    triggered child (Geyser, Shard of Winter, Arohongui's Bloodmoon, Curtain Call) are still performed by the player
    and MUST pay whole uses and fresh-pack / fresh-rare burn time!
    """
    if "trigger" not in gem.tags:
        return False
    return TRIGGERED in gem.skill_types or "persistent" in gem.tags or "meta" in gem.tags


def _use_seconds(gem: GemInfo | None, stats: BuildStats, share: float) -> float:
    """Seconds from one use to the next at that share of the listed rate, or 0 where others do the clearing.
    For Minions a use is the attack of any of them."""
    if gem is not None and share > 0 and _army_damage(stats) and gem.name != "Ravenous Swarm":
        return stats.minion_hit_dps / stats.minion_speed / max(1.0, stats.effective_dps * share)
    if (gem is None or stats.speed <= 0.05 or share <= 0 or stats.skill_flags.get("paid_contact_cycle")
            or set(gem.tags) & {"minion", "totem", "meta"} or _only_triggered(gem)):
        return 0.0
    # Oil Barrage's speed is that of one of three shots.
    return (3.0 if getattr(gem, "name", "") == "Oil Barrage" else 1.0) / (_uses_per_second(gem, stats) * share)


@lru_cache(maxsize=8192)
def _uses_to_kill(life: float, crit: float, bonus: float, rolls: int = 1) -> float:
    """Mean number of whole uses until a monster dies. `life` counts the mean damage of a use. Each of its `rolls` Hits
    can be a critical one, which deals `bonus` more."""
    if crit <= 0.0 or bonus <= 0.0 or life > 25.0:
        return float(math.ceil(life - 1e-6))
    ordinary, total, uses = 1.0 / (1.0 + crit * bonus) / rolls, 1.0, 1
    while uses * rolls * ordinary < life - 1e-6:  # with fewer criticals than this the monster still stands
        fewer = math.ceil(((life - 1e-6) / ordinary - uses * rolls) / bonus)
        total += sum(_critical_hits(uses * rolls, crit)[:fewer])
        uses += 1
    return total


@lru_cache(maxsize=8192)
def _critical_hits(hits: int, crit: float) -> tuple[float, ...]:
    """Chance that 0, 1, 2, ... of these Hits are critical."""
    return tuple(math.comb(hits, k) * crit**k * (1.0 - crit) ** (hits - k) for k in range(hits + 1))


def _whole_uses(first: float, use: float, life: float, hit: float, reaches: float, runs: bool = False,
                crit: tuple[float, float, int] = (0.0, 0.0, 1)) -> float:
    """Shortest time to clear a pack with whole uses. What a use does beyond a monster's life is lost, and each use
    reaches only a part of the pack, 1 / `reaches`. Damage over time that `runs` kills no monster on arrival. `hit` is
    a mean, `crit` comes from `_crits`."""
    if life <= 0.0:
        return first
    ratio = life / hit
    r = reaches if reaches > 1.0 else 1.0
    if runs:
        uses = math.ceil(ratio - 1e-6)
        return first + (r * uses - 1.0) * use + (ratio - uses + 1) * use
    c_chance, c_bonus, c_rolls = crit
    rounded = round(ratio, 3)
    if c_chance <= 0.0 or c_bonus <= 0.0 or rounded > 25.0:
        uses = float(math.ceil(rounded - 1e-6))
    else:
        uses = _uses_to_kill(rounded, c_chance, c_bonus, c_rolls)
    return first + (r * uses - 1.0) * use


def _crits(gem: GemInfo | None, stats: BuildStats, overlap: float = 1.0) -> tuple[float, float, int]:
    """Chance of a critical Hit, what it deals more than an ordinary one, and the rolls on one monster in one use.

    A skill rolls once for a use, a Sustained one "independently each time they damage enemies" (client keyword), which
    comes close to the mean. Projectiles of a player roll one by one, but merged ones are a single Hit. The criticals of
    Minions are not the player's."""
    tags = set(gem.tags) if gem is not None else set()
    if _army_damage(stats) or "sustained" in tags:
        return 0.0, 0.0, 1
    rolls = 1 if "merging" in tags or stats.skill_flags.get("merging") else max(1, round(overlap))
    return min(1.0, max(0.0, stats.crit_chance / 100.0)), max(1.0, stats.crit_multiplier) - 1.0, rolls


def _only_runs(stats: BuildStats) -> bool:
    """A skill whose whole damage is its own damage over time."""
    return stats.total_dps <= 1.0 and stats.ailment_dps <= 0.0 and stats.total_dot_dps > 1.0 and not _army_damage(stats)


def first_corpse_seconds(stats: BuildStats) -> float:
    """Until the main skill has killed one ordinary monster, for a skill that needs a Corpse in every pack."""
    use = 1.0 / stats.speed if stats.speed > 0.05 else 0.0
    return max(0.35, use, PACK_LIFE / max(1.0, stats.effective_dps))


FRESH_USES = 40


def _fresh_burn(stats: BuildStats, overlap: float) -> tuple[float, list[float]] | None:
    """How a skill kills a monster that does not burn yet: the share of its damage that Hits deal, and what its Ignite,
    Poison or Bleeding deals after 1, 2, ... uses, as a share of the whole damage per second. None without any.

    Only the strongest Ignite or Bleeding counts, so each further use is another chance of a critical one. A monster waits
    longer for an ordinary burn than it saves with a critical one, so the mean is that of the waiting times. Poisons of
    different uses add up to a limit."""
    total, first = stats.ailment_dps, stats.first_ailment_dps
    if min(total, first, stats.effective_dps, stats.ailment_seconds) <= 0 or stats.burn is not None:
        return None
    share = min(1.0, total / stats.effective_dps * _rotation_optimizer.ignite_growth(stats, overlap) / max(0.01, overlap))
    crit, bonus = min(1.0, max(0.0, stats.crit_chance / 100.0)), max(1.0, stats.crit_multiplier)
    ordinary = first / (1.0 + crit * (bonus - 1.0)) / total * share
    none = [(1.0 - crit) ** uses for uses in range(1, FRESH_USES + 1)]
    if stats.poison_dps > 0:
        first_poison = float(getattr(stats, "first_poison_dps", 0.0) or 0.0)
        if first_poison > 0.0:
            poison = min(1.0, max(0.0, first_poison / first))
        else:
            # Avoid subtracting steady overlapping ignite_dps + bleed_dps from single-use `first`:
            # use Poison's share of total steady ailment DPS so hybrid Ignite/Bleed+Poison does not clamp to 0!
            steady_ail = stats.ignite_dps + stats.bleed_dps + stats.poison_dps
            poison = min(1.0, max(0.0, stats.poison_dps / steady_ail)) if steady_ail > 0.0 else 0.0
    else:
        poison = 0.0
    limit, chance = max(1, round(stats.poison_stacks_max)), min(1.0, (stats.poison_chance or 100.0) / 100.0)
    strongest = [ordinary / (miss + (1.0 - miss) / bonus) for miss in none]
    together = [strongest[0] * _mean_smaller(limit, uses * stats.poisons_per_use, chance) for uses in range(1, FRESH_USES + 1)]
    return 1.0 - share, [min(share, one + poison * max(0.0, many - one)) for one, many in zip(strongest, together)]


def _hit_and_burn(first: float, use: float, life: float, hit: float, burns: list[float], lasts: float,
                  reaches: float, least: float = 0.0, crit: tuple[float, float, int] = (0.0, 0.0, 1),
                  *, _native_ok: bool | None = None) -> tuple[float, float]:
    """Like `_whole_uses` for a skill that also sets monsters alight. The Hits count when they land, the burn needs its
    time, but all monsters burn at once. A monster that took no critical Hit has more life left and the weaker burn, so
    the wait is the mean over the number of criticals. The attacks take at least `least`. Returns the time until the
    last monster is dead and the time spent attacking."""
    if life <= 0.0:
        m = first if first > least else least
        return m, m
    if _native_ok is None:
        _hb_c = sim_native.hit_and_burn_c(first, use, life, hit, burns, lasts, reaches, least, crit)
    elif _native_ok:
        _hb_c = sim_native.hit_and_burn_c(first, use, life, hit, burns, lasts, reaches, least, crit, _checked=True)
    else:
        _hb_c = None
    if _hb_c is not None:
        return _hb_c
    best = attack = math.inf
    reaches = reaches if reaches > 1.0 else 1.0
    top = burns[-1]
    chance, bonus, rolls = crit
    one_plus_bonus = 1.0 + bonus
    ordinary = hit / (1.0 + chance * bonus) / rolls
    # Fewer uses cannot kill, not even with the strongest burn.
    uses = math.ceil((life - top * (lasts - use)) / (hit + top * use) - 1e-6)
    if uses < 1:
        uses = 1
    step_dt = use if use < lasts else lasts
    if uses <= 1:
        burnt = 0.0
    elif uses == 2:
        burnt = burns[0] * step_dt
    else:
        burnt = sum(burns[:uses - 1]) * step_dt  # before the last use lands
    n_burns = len(burns)
    has_crit = chance > 0.0
    while uses <= n_burns:
        busy = first + (reaches * uses - 1.0) * use
        if busy >= best:
            break
        n_rolls = uses * rolls
        burn_u = burns[uses - 1]
        rem0 = life - n_rolls * ordinary - burnt
        if rem0 > 0.0:
            probs = _critical_hits(n_rolls, chance)
            none = probs[0]
            weakest = burn_u * (none + (1.0 - none) / one_plus_bonus)
            if has_crit:
                some_sum = 0.0
                for k in range(1, len(probs)):
                    rem = life - (n_rolls + k * bonus) * ordinary - burnt
                    if rem <= 0.0:
                        break
                    some_sum += probs[k] * rem
                wait = (none * rem0 + some_sum / one_plus_bonus) / weakest
            else:
                wait = (none * rem0) / weakest
        else:
            wait = 0.0
        if wait <= lasts:
            total_t = busy + wait
            if total_t >= best:
                break
            best, attack = total_t, busy
        burnt += burn_u * step_dt
        uses += 1
    if best == math.inf:
        best = attack = _whole_uses(first, use, life, hit + top * use, reaches,
                                    crit=(chance, bonus * hit / (hit + top * use), rolls))
    if hit > 0.0 and (best > first + (reaches - 1.0) * use or life < hit * 0.001):
        plain = _whole_uses(first, use, life, hit, reaches, crit=crit)
        if plain < best:
            best = attack = plain  # who took a critical Hit is dead, only the others are hit again
    res_best = best if best > least else least
    res_atk = attack if attack > least else least
    return res_best, (res_best if res_best < res_atk else res_atk)


def _closing_seconds(standoff_m: float) -> float:
    """Until monsters that fight in melee reach a player who attacks from this distance."""
    return max(0.0, min(standoff_m, MONSTER_NOTICES) - MONSTER_REACH) / MONSTER_SPEED


def _pack_attacks(monsters: float, melee_s: float, ranged_s: float) -> float:
    """Attacks of a pack in these seconds of contact. In a large pack not all find room, so it grows with the root."""
    return math.sqrt(8.0 * monsters) * MONSTER_ATTACKS * (MELEE_SHARE * melee_s + (1.0 - MELEE_SHARE) * ranged_s)


def _attackers_left(first_hit: float, seconds: float, reaches: float) -> float:
    """Mean share of a pack that is still alive while it is cleared. A skill that reaches only a part of the pack at a
    time, 1 / `reaches`, kills one part after the other. One that reaches all of it kills them all at the end."""
    if reaches <= 1.0 or seconds <= first_hit:
        return 1.0
    return 1.0 - (0.5 - 0.5 / reaches) * (1.0 - first_hit / seconds)


def _uses_on_pack(attack_s: float, first: float, stats: BuildStats) -> int:
    """Whole uses in the seconds of attacking a pack, the first strike of which lands at `first`. For skills that need a
    setup before every use. PoB lists the rate of the strikes, and a use is several of them."""
    strikes = (attack_s - first) * stats.speed + 1.0
    return max(1, math.ceil(strikes / stats.hits_per_use() - 1e-6))


def _first_clear_seconds(gem, stats: BuildStats, coverage: float, geometry, delay: float, mode: str) -> float:
    """Shortest time a skill needs on a pack: a curse has to expire, a charge has to fill, a setup has to be paid.
    Quick skills that cover the screen go down to 0.18 seconds."""
    buffs_low = delivery_buffs(stats)
    blasp_list = {str(c).strip().lower() for c in (getattr(stats, "blasphemy_curses", None) or ()) if c}
    has_blasp_off = (
        "blasphemy" in buffs_low
        and not getattr(stats, "cannot_apply_curses", False)
        and (bool(blasp_list & _ACTIVE_OFFENSIVE_CURSES) if blasp_list else bool(buffs_low & _ACTIVE_OFFENSIVE_CURSES))
    )
    seconds = 0.32 if has_blasp_off else 0.35
    if coverage >= 6.5 and stats.speed >= 2.0:
        seconds = max(0.18, 0.35 - min(0.17, (coverage - 5.5) * 0.025))
    if gem is not None:
        name, tags, text = gem.name.lower(), set(gem.tags), (gem.description or "").lower()
        if name == "hexblast" or "half of the duration has expired" in text:
            seconds = 3.2
        elif (("channelling" in tags and "sustained" not in tags and "travel" not in tags)
                or "lengthy charging" in text or name in ("plasma blast", "snipe", "flameblast")):
            seconds = 1.45
        elif name in ("lightning warp", "detonate dead", "living bomb", "untether"):
            seconds = 1.05  # setup and detonation
        elif stats.skill_flags.get("toads"):
            seconds = FIRST_BURST
    arch = str(getattr(geometry, "archetype", "") or "") if geometry is not None else ""
    if arch:
        action = float(geometry.effective_action_time_s(move_speed_mod=float(stats.move_speed_mod or 1.0), engage_dist_m=4.5))
        lands = (max(0.0, float(getattr(geometry, "fall_delay_s", 0.0) or 0.0)) * 0.55
                 + max(0.0, float(getattr(geometry, "fuse_s", 0.0) or 0.0)) * 0.50
                 + max(0.0, float(getattr(geometry, "wall_delay_s", 0.0) or 0.0)) * 0.50)
        if arch in ("charge_slam", "leap_travel"):
            seconds = max(seconds, min(3.5, action * 0.85 + lands))
        elif arch not in ("minion_pack", "totem_summon"):
            seconds = max(seconds, min(3.5, action * 0.65 + lands))
    if gem is not None and gem.name == "Oil Barrage" and stats.speed > 0:
        seconds = max(seconds, OIL_BARRAGE_START / stats.speed)
    seconds = seconds + delay if _rotation_optimizer.requires_corpse(gem) else max(seconds, float(delay or 0.0))
    if mode == "combo" and not stats.skill_flags.get("paid_contact_cycle"):
        seconds = max(seconds, 0.75)  # two buttons, unless the speed already holds both
    return seconds


def _cooldown_clear_seconds(gem, stats: BuildStats, walk_s: float) -> float:
    """A main skill with a long cooldown cannot clear packs faster than it comes back, less the walk between them."""
    if (gem is None or set(gem.tags) & {"minion", "totem", "meta"} or _only_triggered(gem) or not 0.0 < stats.speed < 0.70
            or stats.release_speed):  # a charge takes long because of its attack time, not because of a cooldown
        return 0.0
    interval = 1.0 / max(0.08, stats.speed)
    return min(7.5, max(interval - walk_s, interval * (0.72 if stats.speed < 0.35 else 0.50)))


_ACTIVE_OFFENSIVE_CURSES = frozenset({
    "despair", "elemental weakness", "vulnerability", "flammability", "conductivity", "hypothermia",
})


def _hand_curse_on_packs(stats) -> float:
    """What a pack takes of damage that counts a hand-cast curse. Nobody curses each pack by hand.

    - Full un-discounted curse (`curse_by_hand == False`): `0.82` takes out the full curse bonus (~22% avg).
    - Boss-discounted curse (`curse_by_hand == True`, `manual_curse_boss_uptime = 0.49`): `0.90` takes out
      the remaining 49% manual curse shred so unstripped white packs never keep free boss-curse DPS.
    """
    return 0.90 if getattr(stats, "curse_by_hand", False) else 0.82


def _pack_curse_factor(stats, buffs_low: set[str] | frozenset[str]) -> float:
    """Discount manual offensive curses on white packs while checking `blasphemy_curses` per-curse.

    A build running `Blasphemy (Enfeeble)` plus a manual `Despair` or `Elemental Weakness` still discounts
    the manual offensive curse rather than getting `1.0` globally from `"blasphemy" in buffs_low`.
    """
    if getattr(stats, "cannot_apply_curses", False):
        return 1.0
    off_active = buffs_low & _ACTIVE_OFFENSIVE_CURSES
    if not off_active:
        return 1.0
    blasp_list = {str(c).strip().lower() for c in (getattr(stats, "blasphemy_curses", None) or ()) if c}
    if blasp_list:
        manual_off = off_active - blasp_list
        if not manual_off:
            return 1.0
    elif "blasphemy" in buffs_low:
        return 1.0
    if "hand of chayula" in buffs_low:
        return 0.92
    return _hand_curse_on_packs(stats)


def _prepare_clear_option(opt):
    """Price invariant skill mechanics once. Resistances and pack size vary per map."""
    st = opt.stats

    gem = opt.gem
    buffs_low = delivery_buffs(st)
    cov = _pack_option_coverage(opt)
    sg = _rotation_optimizer.overlap_gain(st, _rotation_optimizer.shotgun_overlap_factor(
        st.projectile_count,
        can_shotgun=bool(not getattr(st, "projectiles_not_fired", False) and (getattr(st, "can_shotgun", False) or st.skill_flags.get("merging"))),
        projectiles_not_fired=bool(getattr(st, "projectiles_not_fired", False)),
        spread_std_dev=float(getattr(st, "spread_std_dev", 0.0) or 0.0),
        target="pack",
        main_gem=gem,
    )) * _rotation_optimizer.timed_release_factor(gem, st, "pack")
    if (_rotation_optimizer.is_pure_multi_ailment_consumer(gem, st)
            or _rotation_optimizer.is_living_bomb_skill(gem)) and float(opt.combo_rotation_mult or 0.0) <= 0.0:
        rot = 0.0
    else:
        rot = 1.0 if opt.mode in ("partner", "main") else max(0.45, min(1.0, float(opt.combo_rotation_mult or 1.0)))
    _opt_lb_ok = (float(opt.combo_rotation_mult or 0.0) > 0.0) if _rotation_optimizer.is_living_bomb_skill(gem) else None
    sk_up = _skill_pack_uptime_factor(gem, st, has_hitting_partner=_opt_lb_ok)
    sk_up_hits = _skill_pack_uptime_factor(gem, st, hits_only=True, has_hitting_partner=_opt_lb_ok)
    if gem is not None and "payoff" in set(gem.tags) and sk_up == 0.72 and not getattr(st, "projectiles_not_fired", False):
        sk_up = 1.0
        sk_up_hits = 1.0
    meta_m = honest_meta_dps_multiplier(gem, st, for_pack=True)
    if st.skill_flags.get("paid_contact_cycle"):
        dps = max(1.0, st.effective_dps * meta_m)
    else:
        dps = max(1.0, st.effective_dps * sg * meta_m * sk_up * rot)
    curse_f = _pack_curse_factor(st, buffs_low)
    min_s = _first_clear_seconds(gem, st, cov, opt.geometry, opt.action_delay_s, opt.mode)
    exp = _compute_exposure_profile(st, gem, cov, geometry=opt.geometry)
    # Pass hit-only uptime into `_use_seconds` so lasting Ignite on Flameblast never erases the 0.60s release lock!
    use_s = _use_seconds(gem, st, sk_up_hits * rot)
    fresh = _fresh_burn(st, sg)
    crits = _crits(gem, st, sg)
    only_runs = _only_runs(st)
    ele = st.fire_dps + st.cold_dps + st.lightning_dps
    tot = st.physical_dps + ele + st.chaos_dps
    unres_mana = max(0.0, float(getattr(st, "mana_unreserved", 0.0) or 0.0))
    uses_mana = unres_mana > 0.0 and not getattr(st, "blood_magic", False) and not getattr(st, "has_infernal_flame", False)
    m_drain_ps = st.effective_mana_drain_per_sec(max(0.2, st.speed), every_use=True) if uses_mana else 0.0
    m_income = (max(0.0, st.mana_regen) + max(0.0, st.mana_leech_rate) + max(0.0, st.mana_on_hit_rate)) if uses_mana else 0.0
    first_hit = exp["first_hit_s"] + max(0.0, float(opt.action_delay_s or 0.0)) * 0.5 + st.use_setup_seconds
    return (cov, dps, curse_f, min_s, exp, use_s, fresh, sk_up * rot, sg,
            crits, only_runs, ele, tot, unres_mana, uses_mana, m_drain_ps, m_income, first_hit)


def _select_best_pack_clear_option(
    options: list[PackClearOption] | tuple[PackClearOption, ...],
    mp: MapProfile,
    scenario: MapScenario | None,
    playstyle: str,
    setup: _PackSetup | None = None,
) -> PackClearOption | None:
    """Select `best(main_pack_clear, partner_standalone_clear, combo_clear)` for white/magic T15 packs.

    Evaluates each valid option's canonical pack clear time (DPS x coverage, mana sustain,
    and action/detonation delay) plus incoming exposure risk (higher weight on Hardcore).
    Rares and Map Bosses continue to use `rare_stats` and `boss_stats` independently.
    """
    if setup is not None:
        vkey = tuple(id(opt) for opt in options)
        valid = setup.valid_options.get(vkey)
        if valid is None:
            valid = [opt for opt in options if opt is not None and opt.stats is not None
                     and float(opt.stats.effective_dps or 0.0) > 1.0 and opt.eligible_for_clear()]
            setup.valid_options[vkey] = valid
    else:
        valid = [opt for opt in options if opt is not None and opt.stats is not None
                 and float(opt.stats.effective_dps or 0.0) > 1.0 and opt.eligible_for_clear()]
    if not valid:
        return None
    if len(valid) == 1:
        return valid[0]

    sc_extra_res = float(scenario.extra_ele_res) if scenario is not None else 0.0
    sc_range_comp = float(scenario.range_compression) if scenario is not None else 1.0
    sc_mspd = float(scenario.monster_speed_mult) if scenario is not None else 1.0
    pack_hp = mp.mob_hp * mp.mobs_per_pack
    mobs = mp.mobs_per_pack
    mob_hp = mp.mob_hp
    dist = mp.distance_between_packs
    risk_w = 0.45 if playstyle == "hardcore" else 0.18
    _bs = float(_constants().get("baseMoveSpeed", 3.7))
    base_speed = _bs if _bs > 1.0 else 1.0
    best_opt: PackClearOption | None = None
    best_cost = math.inf
    for opt in valid:
        st = opt.stats
        prepared = setup.options.get(id(opt)) if setup else None
        if prepared is None:
            prepared = _prepare_clear_option(opt)
            if setup:
                setup.options[id(opt)] = prepared
        (cov, dps, curse_f, min_s, exp, use_s, fresh, used, sg,
         crits, only_runs, ele, tot, unres_mana, uses_mana, m_drain_ps, m_income, first_hit) = prepared
        if opt.mode != "partner":
            _ms = st.move_speed_mod if st.move_speed_mod > 0.6 else 0.6
            _mv = base_speed * _ms
            _cd = _cooldown_clear_seconds(opt.gem, st, dist / (_mv if _mv > 2.0 else 2.0))
            if _cd > min_s:
                min_s = _cd
        if sc_extra_res > 0.0 and tot > 1.0:
            _jm = 1.0 - (30.0 + sc_extra_res) / 100.0
            juiced_m = 0.25 if _jm < 0.25 else _jm
            _rm = 1.0 - ele / tot * (1.0 - juiced_m / 0.70)
            dps *= 0.25 if _rm < 0.25 else _rm
        _epd = dps * curse_f * (mobs if mobs < cov else cov)
        eff_pack_dps = _epd if _epd > 1.0 else 1.0

        _raw_cl = pack_hp / eff_pack_dps
        est_clear = min_s if min_s > _raw_cl else _raw_cl
        attack_s = None
        if use_s and fresh:
            rate = dps * curse_f
            scale = rate / used
            est_clear, attack_s = _hit_and_burn(min_s, use_s, mob_hp, rate * use_s * fresh[0],
                                                [scale * share for share in fresh[1]], st.ailment_seconds,
                                                mobs / cov, est_clear * fresh[0], crits)
        elif use_s:
            _w = _whole_uses(min_s, use_s, mob_hp, dps * curse_f * use_s, mobs / cov, only_runs, crits)
            if _w > est_clear:
                est_clear = _w
        uses = 0
        if st.use_setup_seconds:
            attack_s = attack_s or est_clear
            uses = _uses_on_pack(attack_s, min_s, st)
            est_clear += uses * st.use_setup_seconds

        # Account for mana starvation throttle on the pack contact
        if uses_mana:
            m_need = uses * st.mana_cost if uses else m_drain_ps * (attack_s or est_clear)
            m_avail = unres_mana * 0.5 + m_income * est_clear
            if m_need > m_avail + 1e-6:
                _thr = m_avail / (m_need if m_need > 1e-6 else 1e-6)
                est_clear = est_clear / (0.28 if _thr < 0.28 else _thr)

        range_buf = exp["range_buffer_s"] * sc_range_comp / sc_mspd
        neutralize = first_hit + (1.0 - exp["init_cov_frac"]) * 0.45 * est_clear
        _m1 = (est_clear if est_clear < neutralize else neutralize) - range_buf
        _cl = neutralize if neutralize > range_buf else range_buf
        _m2 = est_clear - _cl
        melee_w = (_m1 if _m1 > 0.0 else 0.0) + (_m2 if _m2 > 0.0 else 0.0) * (1.0 - exp["cc_pack_frac"] * 0.86)
        _r1 = neutralize * 0.75
        if est_clear < _r1:
            _r1 = est_clear
        _r2 = est_clear - neutralize
        ranged_w = (_r1 if _r1 > 0.0 else 0.0) + (_r2 if _r2 > 0.0 else 0.0) * (1.0 - exp["cc_pack_frac"] * 0.73)
        exp_hits = _pack_attacks(mobs, melee_w, ranged_w) * sc_mspd * _attackers_left(
            first_hit, est_clear, mobs / cov)
        cost = est_clear + risk_w * exp_hits
        if cost < best_cost:
            best_cost = cost
            best_opt = opt
    return best_opt



def _next_pack_fraction(geometry, gap, lateral):
    """Fraction of the next pack inside the same attack, including aim offset."""
    if not geometry or not getattr(geometry, "granted_effect_id", ""):
        return 0.
    reach = geometry.range_m
    if lateral and applying("waystone_adjacent_pack_exposure"):
        lateral = 0.
    if geometry.archetype == "straight_projectile":
        # A piercing line still has to reach the other group. Chain uses a
        # short hop from the hit enemy. These bounds are encounter estimates.
        through = geometry.pierce != 0 and reach >= 4.5 + gap - 3.2 and lateral < 3.2
        hops = geometry.chain if math.hypot(gap, lateral) <= 6 else 0
        return min(1., geometry.projectiles * (int(through) + hops) / 8)
    if gap > reach + geometry.radius_m + 3.2:
        return 0.
    shape = pack_pattern(geometry)
    if shape:
        return _pack_intersection(tuple(map(tuple, shape.get("waves", ()))),
                                  tuple(map(tuple, shape.get("segments", ()))),
                                  shape.get("frontM", 0), shape.get("nearM", 0),
                                  min(4.5, reach), 4.5 + gap, lateral)
    # A targeted burst lands on the first pack. Range alone isn't piercing.
    if geometry.archetype in ("sky_drop", "ballistic_grenade", "slam_aoe", "nova_ring"):
        eff_id = getattr(geometry, "granted_effect_id", "")
        if geometry.archetype == "nova_ring" or eff_id in AROUND_PLAYER:
            centre = 0.0
        elif eff_id in SLAM_CONTACT_M:
            centre = SLAM_CONTACT_M[eff_id]
        else:
            centre = min(reach, 4.5)
        return _pack_intersection(((centre, geometry.radius_m),), (), 0, 0, 0, 4.5 + gap, lateral)
    return 0.


IRRADIATED_LIFE = 31_065 / 24_852
IRRADIATED_DAMAGE = 333.78 / 324.19  # Misc.lua monsterDamageTable[80] / monsterDamageTable[79] (+2.96%)


def _replace_boss_profile_hits(
    bp: BossProfile,
    hp: float,
    base_ele_hit: float,
    base_chaos_hit: float,
    slam_ele: float,
    slam_chaos: float,
    *,
    base_phys_hit: float | None = None,
    slam_phys: float | None = None,
    enemy_accuracy: float | None = None,
    enemy_level: int | None = None,
) -> BossProfile:
    return BossProfile(
        bp.name, hp, bp.hit_interval,
        bp.base_phys_hit if base_phys_hit is None else base_phys_hit,
        base_ele_hit, base_chaos_hit,
        bp.slam_interval,
        bp.slam_phys if slam_phys is None else slam_phys,
        slam_ele, slam_chaos, bp.timeout_seconds,
        bp.phases, bp.phase_thresholds,
        bp.enemy_accuracy if enemy_accuracy is None else enemy_accuracy,
        bp.enemy_level if enemy_level is None else enemy_level,
        bp.scripted_post_phase_attack, bp.mobility_uptime_melee, bp.mobility_uptime_ranged,
        bp.arena_dot_dps, bp.retries_allowed, bp.survivable_heavy_phys,
        bp.survivable_heavy_ele, bp.survivable_heavy_chaos, bp.script,
    )


def _device_profile(plan, scenario):
    e = plan["effects"]
    base = MAP_PROFILES["waystone_t15"]
    # Encounter estimates, independent of player damage. Potency is a proxy
    # for durability, never a blanket multiplier on player rewards.
    # Irradiated means one monster level more, once: Lv80 has +25% life, +2.96% damage, and Lv80 accuracy.
    is_irr = bool(plan["irradiated"])
    hp = e["life"] * e["potency"] * (IRRADIATED_LIFE if is_irr else 1.0)
    dmg_m = IRRADIATED_DAMAGE if is_irr else 1.0
    bp = base.boss_profile
    irr_lvl = bp.enemy_level + (1 if is_irr else 0)
    irr_acc = _monster_accuracy(irr_lvl, bp.enemy_accuracy) if is_irr else bp.enemy_accuracy
    boss = _replace_boss_profile_hits(
        bp, bp.hp * hp * (1 + .12 * plan["overseers"] + .08 * e["bossMods"]),
        bp.base_ele_hit * dmg_m, bp.base_chaos_hit * dmg_m,
        bp.slam_ele * dmg_m, bp.slam_chaos * dmg_m,
        base_phys_hit=bp.base_phys_hit * dmg_m,
        slam_phys=bp.slam_phys * dmg_m,
        enemy_accuracy=irr_acc,
        enemy_level=irr_lvl,
    )
    mp = MapProfile(
        "T15 " + plan["preset"], len(plan["packs"]),
        round(base.mobs_per_pack * e["pack"]), base.mob_hp * hp,
        plan["rares"], base.rare_hp * hp,
        base.distance_between_packs, base.pack_hit * dmg_m, base.rare_burst_hit * dmg_m, boss,
    )
    sc = MapScenario(
        scenario.id, scenario.label, scenario.weight, scenario.route_area,
        1, scenario.range_compression, e["speed"], e["damage"],
        1 + .12 * e["rarity"], e["recovery"], e["resistance"],
        .24 if e["shock"] else 0, scenario.ambush_p,
        .22 if e["burn"] else .04, scenario.dangerous_for_hc,
    )
    return mp, sc


def _res_inputs(st: BuildStats, is_attack: bool) -> tuple[float, float, float, float, float, bool, bool, float, float, float]:
    ele = st.fire_dps + st.cold_dps + st.lightning_dps
    raw_total = st.physical_dps + ele + st.chaos_dps
    total_1 = raw_total if raw_total > 1.0 else 1.0
    phys_25 = st.physical_dps * .25
    non_chaos = 1 - st.chaos_dps / total_1
    has_cd = st.skill_cooldown > 0
    cd_den = st.speed * st.skill_cooldown
    if cd_den < .001:
        cd_den = .001
    _c = st.crit_chance / 100
    crit = 1. if _c > 1. else _c
    _b = st.crit_multiplier - 1
    bonus = (_b if _b > 0. else 0.) * crit
    return ele, raw_total, total_1, phys_25, non_chaos, is_attack, has_cd, cd_den, bonus, 1 + bonus


def _calc_res_mult(
    rin: tuple[float, float, float, float, float, bool, bool, float, float, float],
    device: dict | None,
    sc_extra_res: float,
) -> float:
    ele, raw_total, total_1, phys_25, non_chaos, is_attack, has_cd, cd_den, bonus, one_plus_bonus = rin
    if device:
        output = 1 - (ele * sc_extra_res / 70 + phys_25 * device["armour"]) / total_1
        output /= 1 + device["shield"] * non_chaos
        if is_attack:
            output *= 1 - .15 * device["evasion"]
        if has_cd:
            _r = device["cooldown"] / cd_den
            output *= 1. if _r > 1. else _r
        output *= 1 - device["critDefence"] * bonus / one_plus_bonus
        _out = output * (1 - .1 * device["enfeeble"]) * (1 - .08 * device["slow"])
        return .1 if _out < .1 else _out
    if sc_extra_res <= 0.0 or raw_total <= 1.0:
        return 1.0
    _jm = 1.0 - (30.0 + sc_extra_res) / 100.0
    juiced_m = 0.25 if _jm < 0.25 else _jm
    _rm = 1.0 - ele / raw_total * (1.0 - juiced_m / 0.70)
    return 0.25 if _rm < 0.25 else _rm


class _PreparedRareBundle:
    """Invariant rare-fight parameters for a map option (either with or without rare_stats swap)."""

    __slots__ = (
        "rare_source", "rare_drain", "rare_income",
        "rare_range_buffer_base", "rare_first_hit", "cc_rare_frac",
        "rare_dodge", "rare_pause",
        "rare_upfront", "rare_life_drain", "rare_sacrifice", "rare_es_sac_thresh", "rare_es_sac_div", "rare_es_drain", "rare_pays_es",
        "rare_burn", "rare_use_s", "rare_fresh", "rare_crits",
        "rare_life_income", "rare_es_leech", "rare_mana_regen",
        "rare_leech", "rare_leech_runs",
        "rare_clip_bonus", "rare_clip_window", "rare_clip_cycle_s",
        "rare_ailment_seconds", "rare_life_leech_rate",
        "rare_life_on_kill", "rare_es_on_kill", "rare_mana_on_kill",
        "last_rare_dps", "last_rare_fresh_hit", "last_rare_fresh_burns",
    )

    def __init__(
        self,
        mprep: _PreparedMapOption,
        use_rare: bool,
        rare_stats: BuildStats | None,
        main_gem: GemInfo | None,
        clear_gem: GemInfo | None,
        boss_stats: BuildStats | None,
        main_geometry: Any | None,
    ) -> None:
        rare_source = rare_stats if use_rare and rare_stats is not None else mprep.stats
        self.rare_source = rare_source
        self.rare_drain = (
            0.0
            if (rare_source.blood_magic or rare_source.has_infernal_flame)
            else rare_source.effective_mana_drain_per_sec(max(0.2, rare_source.speed))
        )
        self.rare_income = (
            max(0.0, rare_source.mana_regen)
            + max(0.0, rare_source.mana_leech_rate)
            + max(0.0, rare_source.mana_on_hit_rate)
        )
        rare_gem = main_gem if (use_rare and rare_stats is not None) else mprep.pack_gem
        rare_geometry = main_geometry if (use_rare and rare_stats is not None) else mprep.pack_geometry
        rare_exposure = (
            _compute_exposure_profile(rare_source, rare_gem, mprep.coverage, geometry=rare_geometry)
            if (use_rare and rare_stats is not None)
            else mprep.exp_prof
        )
        self.rare_range_buffer_base = rare_exposure["range_buffer_s"]
        self.rare_first_hit = rare_exposure["first_hit_s"]
        self.cc_rare_frac = rare_exposure["cc_rare_frac"]
        self.rare_dodge, self.rare_pause = _build_telegraph_dodge_profile(
            rare_source, rare_gem, geometry=rare_geometry,
        )
        self.rare_upfront, self.rare_life_drain = _life_payment(rare_source)
        _rare_spd = max(0.2, rare_source.speed)
        self.rare_sacrifice = rare_source.es_sacrifice_per_sec(_rare_spd)
        self.rare_es_sac_thresh = mprep.max_es * float(getattr(rare_source, "es_sacrifice_pct_on_cast", 0.0) or 0.0) / 100.0
        self.rare_es_sac_div = 1.0 + float(getattr(rare_source, "es_sacrifice_more", 0.0) or 0.0) / 100.0
        _rare_es_loss = rare_source.es_loss_per_sec(_rare_spd) if hasattr(rare_source, "es_loss_per_sec") else 0.0
        self.rare_es_drain = rare_source.effective_es_drain_per_sec(_rare_spd) + self.rare_sacrifice + _rare_es_loss
        self.rare_pays_es = rare_source.es_cost > 0 or rare_source.es_per_second_cost > 0
        self.rare_burn = _map_burn(main_gem if (use_rare and rare_stats is not None) else clear_gem or main_gem, boss_stats, mprep.stats)
        rare_use_s = _use_seconds(rare_gem, rare_source, 1.0) if self.rare_burn is None else 0.0
        self.rare_use_s = rare_use_s
        self.rare_fresh = _fresh_burn(rare_source, 1.0) if rare_use_s else None
        self.rare_crits = _crits(rare_gem, rare_source)
        self.rare_life_income = max(0.0, rare_source.life_leech_rate) + max(0.0, rare_source.life_on_hit_rate)
        self.rare_es_leech = max(0.0, rare_source.es_leech_rate)
        self.rare_mana_regen = max(0.0, rare_source.mana_regen)
        self.rare_leech = _RunningLeech(rare_source, rare_use_s)
        self.rare_leech_runs = self.rare_leech.runs
        self.rare_clip_bonus = rare_source.clip_bonus
        self.rare_clip_window, self.rare_clip_cycle_s = _clip_cold_params(rare_source)
        self.rare_ailment_seconds = rare_source.ailment_seconds
        self.rare_life_leech_rate = rare_source.life_leech_rate
        self.rare_life_on_kill = max(0.0, rare_source.life_on_kill)
        self.rare_es_on_kill = max(0.0, rare_source.es_on_kill)
        self.rare_mana_on_kill = max(0.0, rare_source.mana_on_kill)
        self.last_rare_dps = -1.0
        self.last_rare_fresh_hit = 0.0
        self.last_rare_fresh_burns: list[float] | None = None


class _PreparedMapOption:
    """Build-invariant map clear parameters shared across all maps in a single suite."""

    __slots__ = (
        "stats", "pack_gem", "pack_geometry", "selected_pack_mode", "selected_pack_skill",
        "buffs_low", "has_ghost_dance", "ghost_shroud_base_interval", "ghost_shroud_cap", "ghost_timer_runs_at_cap",
        "conv", "has_blink", "has_time_of_need", "has_alchemist_boon",
        "base_move_speed", "chaos_es_mult", "evade_cap", "map_acc",
        "coverage", "base_move_mps", "p_name_low", "engage_dist_mult",
        "max_life", "max_es", "mom_frac", "max_mana", "pool", "chaos_pool", "normal_chaos_es",
        "base_evade_p", "block_p", "spell_block_p", "dmg_taken_on_block",
        "deflect_p", "deflect_mult", "base_rh_calm", "base_rh_hit",
        "evasion_after_share", "deflect_after_val", "dmg_taken_after_hit",
        "armour_ele_pct", "min_ele_res", "chaos_immune", "remnants_ps",
        "eternal_life", "eternal_youth", "lf", "mf", "lf_regen", "mf_regen", "life_flask_total", "mana_flask_total",
        "blood_magic", "has_infernal_flame", "es_delay_cfg", "es_recharge_map_ps",
        "life_recharge_map_ps", "es_cap", "meta_dps_mult",
        "phys_mh", "ele_mh", "chaos_mh", "phys_damage", "ele_damage", "chaos_damage", "life_only",
        "sg_pack", "pack_rot", "sk_up_pack", "sk_up_times_rot", "base_eff_dps",
        "has_off_curse_map", "base_pack_curse_factor", "base_tc_curse_up", "base_enf_curse_up",
        "has_temp_chains_buff", "tc_via_blasphemy", "temp_chains_allowed", "has_enfeeble_buff",
        "base_pack_min_clear_s", "needs_cooldown_check",
        "exp_prof", "use_setup_s", "first_hit_s", "init_cov_frac", "base_cc_pack_frac",
        "range_buffer_base", "neutralize_rate",
        "ele_res_mult", "chaos_res_mult", "mana_drain_ps_map",
        "pack_upfront", "pack_life_drain", "pack_sacrifice", "pack_es_drain", "pack_pays_es",
        "pack_use_s", "pack_burn", "pack_runs", "pack_crits", "pack_fresh",
        "uses_mana", "mana_regen", "mana_kill", "pack_mana_income",
        "passive_life_regen", "life_kill", "es_regen", "es_leech", "es_kill",
        "pack_leech", "pack_leech_runs",
        "has_stagger", "stagger_pct", "prevented_ratio", "stagger_seconds", "stagger_is_dot",
        "is_attack_pack", "res_in_stats", "res_in_boss", "res_in_rare", "res_in_single",
        "single_rare_fallback", "rare_bundles", "opening_shrouds",
        "stats_armour", "stats_clip_bonus", "stats_clip_window", "stats_clip_cycle_s",
        "stats_ailment_seconds", "stats_mana_cost",
        "stats_speed", "stats_hits_per_use",
        "stats_mana_leech_pos", "stats_life_leech_pos", "stats_life_on_hit_pos",
        "stats_evasion_002", "stats_no_life_flask", "stats_life_leech_overflow",
        "pack_sac_thresh", "pack_sac_div", "es_rest_eligible", "low_pool_thresh",
        "last_pack_burn_scale", "last_fresh_burns",
    )

    def __init__(
        self,
        stats: BuildStats,
        main_gem: GemInfo | None,
        clear_gem: GemInfo | None,
        boss_stats: BuildStats | None,
        rare_stats: BuildStats | None,
        combo_rotation_mult: float,
        pack_gem: GemInfo | None,
        pack_geometry: Any | None,
        pack_action_delay_s: float,
        selected_pack_mode: str,
        conv_probe: ConvalescenceProbe | None,
        chosen_pack: PackClearOption | None,
        option_key: int,
        setup: _PackSetup,
        map_enemy_level: int,
        map_enemy_acc: float,
    ) -> None:
        self.stats = stats
        self.pack_gem = pack_gem
        self.pack_geometry = pack_geometry
        self.selected_pack_mode = selected_pack_mode
        self.selected_pack_skill = pack_gem.name if pack_gem is not None else ""

        buffs_low = delivery_buffs(stats)
        self.buffs_low = buffs_low
        self.has_ghost_dance = "ghost dance" in buffs_low
        self.ghost_shroud_base_interval, self.ghost_shroud_cap, self.ghost_timer_runs_at_cap = _ghost_dance_params(
            self.has_ghost_dance, stats, 1.0
        )
        conv = conv_probe
        if conv is not None and not conv.available(stats):
            conv = None
        self.conv = conv
        has_blink = ("blink" in buffs_low) and float(getattr(stats, "blink_cooldown", 0.0) or 0.0) > 0.0
        self.has_blink = has_blink
        self.has_time_of_need = "time of need" in buffs_low

        gc = _constants()
        base_move_speed = max(1.0, float(gc.get("baseMoveSpeed", 3.7)))
        base_deflect_eff = float(gc.get("baseDeflectEffect", 40.0))
        max_deflect_eff = float(gc.get("maxDeflectEffect", 100.0))
        base_es_delay = float(gc.get("baseEsRechargeDelay", 4.0))
        _cm = float(gc.get("chaosEsDamageMult", 2.0))
        self.chaos_es_mult = _cm if _cm > 1.0 else 1.0
        self.evade_cap = min(1.0, max(0.0, float(gc.get("evadeChanceCap", 95.0)) / 100.0))
        self.base_move_speed = base_move_speed
        map_acc = _monster_accuracy(map_enemy_level, map_enemy_acc)
        self.map_acc = map_acc

        if option_key not in setup.coverage:
            if option_key in setup.options:
                setup.coverage[option_key] = setup.options[option_key][0]
            elif chosen_pack:
                setup.coverage[option_key] = _pack_option_coverage(chosen_pack)
            else:
                setup.coverage[option_key] = _skill_coverage_factor(
                    pack_gem, aoe_mod=stats.area_of_effect_mod, stats=stats, geometry=pack_geometry)
        coverage = setup.coverage[option_key]
        self.coverage = coverage

        move_mps = max(2.0, base_move_speed * max(0.6, stats.move_speed_mod))
        p_name_low = pack_gem.name.strip().lower() if pack_gem is not None else ""
        self.p_name_low = p_name_low
        is_teleport_strike = p_name_low in ("flicker strike", "eviscerate")
        teleport_travel_credited = is_teleport_strike and _official_credit.allowed(
            "teleport_strike_map_travel", "travel")
        # Neither Eviscerate nor Flicker Strike carries the Travel tag in PoE2 1.0.1.
        # Do NOT stack a 1.12x move-speed boost on top of engage_dist_mult for teleport strikes.
        if pack_gem and "travel" in pack_gem.tags:
            move_mps *= 1.12
        if has_blink:
            _blink_mult = _blink_map_move_speed_mult(stats, base_move_speed=base_move_speed)
            if _blink_mult > 1.0 and _blink_credit("map_move_speed", _blink_mult):
                move_mps *= _blink_mult
        self.base_move_mps = move_mps

        if pack_geometry is not None and str(getattr(pack_geometry, "archetype", "") or ""):
            p_arch = str(getattr(pack_geometry, "archetype", "") or "")
            p_travel = str(getattr(pack_geometry, "travel", "") or "")
            p_range = _pack_range(pack_geometry)
            if is_teleport_strike or (p_arch == "flicker_blink" and p_name_low != "blink"):
                if teleport_travel_credited:
                    # Eviscerate consumes all Frenzy Charges per pack and ends at 0 charges,
                    # so experimental credit is strictly bounded vs Flicker Strike's 0-charge jump.
                    engage_dist_mult = 0.92 if p_name_low == "eviscerate" else 0.85
                else:
                    # Official mode: teleport strikes earn zero inter-pack distance shortcut (never via range_m >= 7.0).
                    engage_dist_mult = 1.04
            elif p_travel in ("charge", "leap"):
                engage_dist_mult = 0.96
            elif p_arch in ("minion_pack", "totem_summon") or p_range >= 7.0:
                engage_dist_mult = 0.78 if coverage >= 7.5 else 0.85
            elif p_range <= 2.4:
                engage_dist_mult = 1.04
            else:
                engage_dist_mult = max(0.84, min(1.02, 1.04 - (p_range - 2.4) * 0.038))
        else:
            ptags_move = set(pack_gem.tags) if pack_gem is not None else set()
            is_ranged_clear = bool(ptags_move & {"projectile", "chaining", "minion", "totem"}) or (
                "spell" in ptags_move and "area" in ptags_move and "melee" not in ptags_move
            )
            is_pure_melee = (
                "melee" in ptags_move
                and not (ptags_move & {"projectile", "travel", "slam"})
                and "area" not in ptags_move
                and not teleport_travel_credited
            )
            if is_teleport_strike:
                if teleport_travel_credited:
                    engage_dist_mult = 0.92 if p_name_low == "eviscerate" else 0.85
                else:
                    engage_dist_mult = 1.04
            elif is_ranged_clear:
                engage_dist_mult = 0.78 if coverage >= 7.5 else 0.85
            elif is_pure_melee:
                engage_dist_mult = 1.04
            else:
                engage_dist_mult = 1.0
        self.engage_dist_mult = engage_dist_mult

        max_life = _effective_max_life(stats)
        max_es = max(0.0, stats.energy_shield)
        mom_frac = min(1.0, max(0.0, float(getattr(stats, "mind_over_matter_pct", 0.0) or 0.0) / 100.0))
        max_mana = max(0.0, float(getattr(stats, "mana_unreserved", 0.0) or 0.0))
        pool = max_life + max_es + (max_mana * mom_frac)
        chaos_pool = _chaos_hit_pool(stats, pool)
        normal_chaos_es = getattr(stats, "chaos_not_double_es_damage", False)
        self.max_life = max_life
        self.max_es = max_es
        self.mom_frac = mom_frac
        self.max_mana = max_mana
        self.pool = pool
        self.chaos_pool = chaos_pool
        self.normal_chaos_es = normal_chaos_es

        base_evade_p = _evasion_avoid_prob(stats.evasion, enemy_accuracy=map_acc, pob_evade_chance=stats.evade_chance)
        self.base_evade_p = base_evade_p
        self.block_p, self.spell_block_p, self.dmg_taken_on_block = _effective_block_probs(stats)
        deflect_p = _additional_deflect_chance(stats)
        self.deflect_p = deflect_p
        rh = _HitRecently(stats, base_evade_p, deflect_p)
        self.base_rh_calm = rh.calm
        self.base_rh_hit = rh.hit
        self.evasion_after_share = max(0.0, stats.evasion_after_hit)
        self.deflect_after_val = deflect_p if stats.deflect_after_hit is None else max(0.0, stats.deflect_after_hit / 100.0)
        self.dmg_taken_after_hit = stats.damage_taken_after_hit
        deflect_eff = float(stats.deflect_effect) if float(getattr(stats, "deflect_effect", 0.0) or 0.0) > 0.0 else base_deflect_eff
        self.deflect_mult = max(0.0, 1.0 - max(0.0, min(max_deflect_eff, deflect_eff)) / 100.0)
        armour_ele_pct = max(0.0, float(getattr(stats, "armour_applies_to_ele_pct", 0.0) or 0.0))
        min_ele_res = min(stats.fire_res, stats.cold_res, stats.lightning_res)
        chaos_immune = bool(getattr(stats, "chaos_immune", False))
        self.armour_ele_pct = armour_ele_pct
        self.min_ele_res = min_ele_res
        self.chaos_immune = chaos_immune
        self.remnants_ps = _life_remnants_picked_up(stats)
        self.eternal_life = bool(getattr(stats, "eternal_life", False))
        eternal_youth = bool(
            getattr(stats, "eternal_youth", False)
            or (getattr(stats, "es_recharge_applies_to_life", False) and not getattr(stats, "es_recharge_applies_to_es", True))
        )
        self.eternal_youth = eternal_youth
        lf = _recovery_flask(stats, "life")
        mf = _recovery_flask(stats, "mana")
        self.lf = lf
        self.mf = mf
        boon_present_map = ("alchemist's boon" in buffs_low) or (lf.alchemists_boon_regen > 0.0) or (mf.alchemists_boon_regen > 0.0)
        self.has_alchemist_boon = boon_present_map and _official_credit.allowed(
            "alchemists_boon_passive_charge_income", "income")
        self.lf_regen = lf.regen + (lf.alchemists_boon_regen if self.has_alchemist_boon else 0.0)
        self.mf_regen = mf.regen + (mf.alchemists_boon_regen if self.has_alchemist_boon else 0.0)
        self.life_flask_total = lf.amount * (0.5 if eternal_youth else 1.0)
        self.mana_flask_total = mf.amount
        blood_magic = bool(getattr(stats, "blood_magic", False))
        has_infernal_flame = bool(getattr(stats, "has_infernal_flame", False))
        self.blood_magic = blood_magic
        self.has_infernal_flame = has_infernal_flame
        self.es_delay_cfg = max(0.5, min(10.0, stats.es_recharge_delay if stats.es_recharge_delay > 0 else base_es_delay))
        es_recharge_map_ps = max(0.0, stats.es_recharge_rate) if getattr(stats, "es_recharge_applies_to_es", True) else 0.0
        self.es_recharge_map_ps = es_recharge_map_ps
        self.life_recharge_map_ps = max(0.0, getattr(stats, "life_recharge", 0.0)) if getattr(stats, "es_recharge_applies_to_life", False) else 0.0
        self.es_cap = max_es
        meta_dps_mult = honest_meta_dps_multiplier(pack_gem, stats, for_pack=True)
        self.meta_dps_mult = meta_dps_mult

        phys_mh = max(1.0, stats.phys_max_hit)
        ele_mh = max(1.0, stats.min_ele_max_hit)
        chaos_mh = float(stats.chaos_max_hit) if float(stats.chaos_max_hit or 0.0) > 1.0 else min(phys_mh, ele_mh)
        self.phys_mh = phys_mh
        self.ele_mh = ele_mh
        self.chaos_mh = chaos_mh
        self.phys_damage = _prepare_mitigation(phys_mh, pool, stats.armour, is_phys=True)
        self.ele_damage = _prepare_mitigation(
            ele_mh, pool, stats.armour, is_ele=True,
            armour_applies_to_ele_pct=armour_ele_pct, ele_res=min_ele_res,
        )
        self.chaos_damage = _prepare_mitigation(chaos_mh, chaos_pool)
        self.life_only = max_es == 0.0 and mom_frac == 0.0 and not chaos_immune

        sg_pack = _rotation_optimizer.overlap_gain(stats, _rotation_optimizer.shotgun_overlap_factor(
            stats.projectile_count,
            can_shotgun=bool(not getattr(stats, "projectiles_not_fired", False) and (getattr(stats, "can_shotgun", False) or stats.skill_flags.get("merging"))),
            projectiles_not_fired=bool(getattr(stats, "projectiles_not_fired", False)),
            spread_std_dev=float(getattr(stats, "spread_std_dev", 0.0) or 0.0),
            target="pack",
            main_gem=pack_gem,
        )) * _rotation_optimizer.timed_release_factor(pack_gem, stats, "pack")
        if clear_gem is not None:
            pack_rot = 1.0
        elif (_rotation_optimizer.is_pure_multi_ailment_consumer(pack_gem, stats)
              or _rotation_optimizer.is_living_bomb_skill(pack_gem)) and float(combo_rotation_mult or 0.0) <= 0.0:
            pack_rot = 0.0
        else:
            pack_rot = max(0.45, min(1.0, max(float(combo_rotation_mult), 0.65 if getattr(stats, "consumes_freeze", False) else 0.0)))
        _lb_ok: bool | None = None
        if _rotation_optimizer.is_living_bomb_skill(pack_gem):
            _lb_ok = bool(
                (chosen_pack is not None and chosen_pack.mode == "combo" and chosen_pack.shatter_group_index > 1)
                or (clear_gem is None and float(combo_rotation_mult or 0.0) > 0.0 and bool(stats.skill_flags.get("paid_contact_cycle")))
            )
        sk_up_pack = _skill_pack_uptime_factor(pack_gem, stats, has_hitting_partner=_lb_ok)
        if pack_gem is not None and "payoff" in set(pack_gem.tags) and sk_up_pack == 0.72 and not getattr(stats, "projectiles_not_fired", False):
            sk_up_pack = 1.0
        base_eff_dps = max(1.0, stats.effective_dps * sg_pack * meta_dps_mult * sk_up_pack * pack_rot)
        if stats.skill_flags.get("paid_contact_cycle"):
            base_eff_dps = max(1.0, stats.effective_dps * meta_dps_mult)
        _map_spd_after_hit = float(getattr(stats, "speed_after_hit", 1.0) or 1.0)
        if _map_spd_after_hit < 0.9999 and not _official_credit.allowed(
            "not_hit_recently_share", "gaps", actor="of Ulaman", action="map_dps", source="sim",
        ):
            base_eff_dps = max(1.0, base_eff_dps * max(0.25, _map_spd_after_hit))
        self.sg_pack = sg_pack
        self.pack_rot = pack_rot
        self.sk_up_pack = sk_up_pack
        self.sk_up_times_rot = sk_up_pack * pack_rot
        self.base_eff_dps = base_eff_dps

        has_off_curse_map = bool(buffs_low & _ACTIVE_OFFENSIVE_CURSES) and not getattr(stats, "cannot_apply_curses", False)
        self.has_off_curse_map = has_off_curse_map
        self.base_pack_curse_factor = _pack_curse_factor(stats, buffs_low)
        tc_map_eff, tc_map_blasp = _curse_effective_uptime(
            stats, buffs_low, "temporal chains", aura_up=1.0, hoc_up=0.75, hand_up=0.30
        )
        enf_map_eff, _enf_map_blasp = _curse_effective_uptime(
            stats, buffs_low, "enfeeble", aura_up=1.0, hoc_up=0.75, hand_up=0.30
        )
        self.base_tc_curse_up = tc_map_eff
        self.base_enf_curse_up = enf_map_eff
        self.has_temp_chains_buff = tc_map_eff > 0.0
        self.tc_via_blasphemy = tc_map_blasp
        self.temp_chains_allowed: bool | None = None
        self.has_enfeeble_buff = enf_map_eff > 0.0

        self.base_pack_min_clear_s = _first_clear_seconds(pack_gem, stats, coverage, pack_geometry, pack_action_delay_s, selected_pack_mode)
        self.needs_cooldown_check = (
            clear_gem is None
            and pack_gem is not None
            and not (set(pack_gem.tags) & {"minion", "totem", "meta"})
            and not _only_triggered(pack_gem)
            and 0.0 < stats.speed < 0.70
            and not stats.release_speed
        )

        if option_key not in setup.exposure:
            setup.exposure[option_key] = _compute_exposure_profile(
                stats, pack_gem, coverage, geometry=pack_geometry)
        exp_prof = setup.exposure[option_key]
        self.exp_prof = exp_prof
        self.use_setup_s = stats.use_setup_seconds
        self.first_hit_s = exp_prof["first_hit_s"] + stats.use_setup_seconds
        self.init_cov_frac = exp_prof["init_cov_frac"]
        self.base_cc_pack_frac = exp_prof["cc_pack_frac"]
        self.range_buffer_base = exp_prof["range_buffer_s"]
        self.neutralize_rate = (1.0 - self.init_cov_frac) * 0.45

        chaos_res_frac = min(0.90, max(-0.60, float(stats.chaos_res) / 100.0))
        self.ele_res_mult = max(0.10, 1.0 - min(90.0, min_ele_res) / 100.0)
        self.chaos_res_mult = 0.0 if chaos_immune else max(0.10, 1.0 - chaos_res_frac)
        self.mana_drain_ps_map = 0.0 if (blood_magic or has_infernal_flame) else stats.effective_mana_drain_per_sec(
            max(0.2, stats.speed), every_use=True)

        self.pack_upfront, self.pack_life_drain = _life_payment(stats, every_use=True)
        _pack_spd = max(0.2, stats.speed)
        self.pack_sacrifice = stats.es_sacrifice_per_sec(_pack_spd)
        _pack_es_loss = stats.es_loss_per_sec(_pack_spd) if hasattr(stats, "es_loss_per_sec") else 0.0
        self.pack_es_drain = stats.effective_es_drain_per_sec(_pack_spd, every_use=True) + self.pack_sacrifice + _pack_es_loss
        self.pack_pays_es = stats.es_cost > 0 or stats.es_per_second_cost > 0

        pack_use_s = _use_seconds(pack_gem, stats, sk_up_pack * pack_rot)
        self.pack_use_s = pack_use_s
        self.pack_burn = _map_burn(clear_gem or main_gem, stats, boss_stats)
        self.pack_runs = _only_runs(stats)
        self.pack_crits = _crits(pack_gem, stats, sg_pack)
        self.pack_fresh = _fresh_burn(stats, sg_pack) if pack_use_s and self.pack_burn is None else None
        self.uses_mana = max_mana > 0.0 and not blood_magic and not has_infernal_flame
        self.mana_regen = max(0.0, stats.mana_regen)
        self.mana_kill = max(0.0, stats.mana_on_kill)
        self.pack_mana_income = self.mana_regen + max(0.0, stats.mana_leech_rate) + max(0.0, stats.mana_on_hit_rate)
        self.passive_life_regen = 0.0 if stats.no_life_flask_recovery else max(0.0, stats.life_regen)
        self.life_kill = 0.0 if stats.no_life_flask_recovery else max(0.0, stats.life_on_kill)
        self.es_regen = max(0.0, stats.es_regen)
        self.es_leech = max(0.0, stats.es_leech_rate)
        self.es_kill = max(0.0, stats.es_on_kill)
        self.pack_leech = _RunningLeech(stats, pack_use_s)
        self.pack_leech_runs = self.pack_leech.runs

        stagger_pct = max(0.0, min(75.0, stats.stagger_delay_pct))
        self.stagger_pct = stagger_pct
        self.has_stagger = stagger_pct > 0.0
        self.prevented_ratio = stagger_pct / (100.0 - stagger_pct) if stagger_pct > 0.0 else 0.0
        self.stagger_seconds = max(0.5, stats.stagger_delay_seconds) if stagger_pct > 0.0 else 0.5
        self.stagger_is_dot = bool(stats.stagger_is_dot)

        is_attack_pack = bool(pack_gem and "attack" in {t.lower() for t in pack_gem.tags})
        self.is_attack_pack = is_attack_pack
        self.res_in_stats = _res_inputs(stats, is_attack_pack)
        self.res_in_boss = _res_inputs(boss_stats, is_attack_pack) if (boss_stats is not None and boss_stats is not stats) else self.res_in_stats
        self.res_in_rare = _res_inputs(rare_stats, is_attack_pack) if rare_stats is not None else None
        if rare_stats is not None and (main_gem is None or (clear_gem and clear_gem.name != main_gem.name)):
            single = _rotation_optimizer.rare_rotation_stats(stats, pack_gem, pack_rot)
            self.single_rare_fallback = single
            self.res_in_single = _res_inputs(single, is_attack_pack)
        else:
            self.single_rare_fallback = None
            self.res_in_single = None

        self.rare_bundles: dict[bool, _PreparedRareBundle] = {}
        self.opening_shrouds: int | None = None
        self.stats_armour = stats.armour
        self.stats_clip_bonus = stats.clip_bonus
        self.stats_clip_window, self.stats_clip_cycle_s = _clip_cold_params(stats)
        self.stats_ailment_seconds = stats.ailment_seconds
        self.stats_mana_cost = stats.mana_cost
        self.stats_speed = stats.speed
        self.stats_hits_per_use = stats.hits_per_use()
        self.stats_mana_leech_pos = max(0.0, stats.mana_leech_rate)
        self.stats_life_leech_pos = max(0.0, stats.life_leech_rate)
        self.stats_life_on_hit_pos = max(0.0, stats.life_on_hit_rate)
        self.stats_evasion_002 = stats.evasion * 0.02
        self.stats_no_life_flask = bool(stats.no_life_flask_recovery)
        self.stats_life_leech_overflow = bool(stats.life_leech_overflow)
        self.pack_sac_thresh = max_es * stats.es_sacrifice_pct_on_cast / 100
        self.pack_sac_div = 1 + stats.es_sacrifice_more / 100
        self.es_rest_eligible = es_recharge_map_ps > 0.0 and max_es >= max_life * 0.8
        self.low_pool_thresh = 0.45 * (max_es + max_life)
        self.last_pack_burn_scale = -1.0
        self.last_fresh_burns: list[float] | None = None


@_snapshot_constants
def simulate_map_run(
    stats: BuildStats,
    main_gem: GemInfo | None = None,
    profile: MapProfile | str = "waystone_t15_juiced",
    runs: int = 8,
    seed: int = 4242,
    boss_stats: BuildStats | None = None,
    combo_rotation_mult: float = 1.0,
    clear_gem: GemInfo | None = None,
    playstyle: str = "softcore",
    *,
    rare_stats: BuildStats | None = None,
    interleaved: bool = False,
    interleaved_route: dict[str, Any] | str | None = None,
    stop_at_objective: bool = True,
    pob_evade_enemy_level: int | None = None,
    scenario_modifiers: dict[str, Any] | None = None,
    stats_already_adjusted_for_mods: bool = False,
    overlap: float = 0.0,
    scenario: MapScenario | None = None,
    map_plan: dict | None = None,
    stop_on_death: bool = False,
    main_geometry: Any | None = None,
    clear_geometry: Any | None = None,
    partner_geometry: Any | None = None,
    pack_clear_options: list[PackClearOption] | tuple[PackClearOption, ...] | None = None,
    group_witnesses: Any | None = None,
    _setup: _PackSetup | None = None,
    _convalescence_probe: ConvalescenceProbe | None = None,
    _native_ok: bool | None = None,
) -> MapSimReport:
    """Simulate full PoE2 Waystone map clear (v3: exposure-based discrete hits, variable rare timings,
    immediate death checks, continuous resources into map boss, single portal budget, real Lv 95 XP curve)."""
    if map_plan and (interleaved or interleaved_route is not None):
        raise ValueError("Choose one route source")
    if interleaved or interleaved_route is not None:
        route_doc, auto_mods = _resolve_interleaved_route(profile, interleaved_route)
        eff_mods = scenario_modifiers if scenario_modifiers is not None else auto_mods
        return _simulate_interleaved_waystone_route(
            stats,
            route_doc,
            main_gem=main_gem,
            runs=runs,
            seed=seed,
            boss_stats=boss_stats,
            combo_rotation_mult=combo_rotation_mult,
            clear_gem=clear_gem,
            playstyle=playstyle,
            stop_at_objective=stop_at_objective,
            pob_evade_enemy_level=pob_evade_enemy_level,
            scenario_modifiers=eff_mods,
            stats_already_adjusted_for_mods=stats_already_adjusted_for_mods,
            overlap=overlap,
            pack_geometry=clear_geometry if clear_gem is not None else main_geometry,
            group_witnesses=group_witnesses,
        )
    ps = normalize_playstyle(playstyle)
    mp = MAP_PROFILES[profile] if isinstance(profile, str) else profile
    device = map_plan["effects"] if map_plan else None
    if map_plan:
        if stats_already_adjusted_for_mods or scenario_modifiers:
            raise ValueError("Cannot apply two map modifier sources")
        mp, scenario = _device_profile(map_plan, scenario or MapScenario("device", "T15", 1, "MapHeadland"))
    std_rng = random.Random is _DEFAULT_RANDOM
    rng = None
    roll = None
    rng_uniform = None
    pack_geometry: Any | None = clear_geometry if clear_gem is not None else main_geometry
    _direct_pack_gem = clear_gem if clear_gem is not None else main_gem
    pack_action_delay_s = (
        first_corpse_seconds(boss_stats or stats)
        if _rotation_optimizer.requires_corpse(_direct_pack_gem)
        else 0.0
    )
    selected_pack_mode = "partner" if (clear_gem is not None and main_gem is not None and clear_gem.name != main_gem.name) else "main"
    setup = _setup or _PackSetup()
    chosen_pack = None
    if pack_clear_options:
        chosen_pack = _select_best_pack_clear_option(pack_clear_options, mp, scenario, ps, setup)
        if chosen_pack is not None:
            stats = chosen_pack.stats
            selected_pack_mode = chosen_pack.mode
            pack_geometry = chosen_pack.geometry
            pack_action_delay_s = max(0.0, float(chosen_pack.action_delay_s or 0.0))
            if chosen_pack.mode == "partner" and chosen_pack.gem is not None:
                clear_gem = chosen_pack.gem
            elif chosen_pack.mode == "main":
                clear_gem = None
            else:
                clear_gem = None
                combo_rotation_mult = chosen_pack.combo_rotation_mult
    pack_gem = clear_gem if clear_gem is not None else main_gem
    if chosen_pack is None and _rotation_optimizer.requires_wall_shatter(pack_gem, pack_geometry):
        # Never fall back to raw placement DPS when no eligible option survives.
        return MapSimReport(mp.name, runs, 0., 0., 0., 0., 0., 0., 0., 0., 0.,
                            all_hc_scenarios_passed=False, selected_pack_mode="unavailable",
                            first_failure_counts={"missing_paid_wall_shatter": runs})

    # Scenario modifiers (defaults to neutral juiced map when single scenario not specified)
    if scenario is not None:
        sc_density = float(scenario.pack_density_mult)
        sc_range_comp = float(scenario.range_compression)
        sc_mspd = float(scenario.monster_speed_mult)
        sc_mdmg = float(scenario.monster_dmg_mult)
        sc_rare_hp = float(scenario.rare_hp_mult)
        sc_rec = float(scenario.recovery_mult)
        sc_extra_res = float(scenario.extra_ele_res)
        sc_shock_p = float(scenario.shock_ground_p)
        sc_ambush_p = float(scenario.ambush_p)
        sc_ground_p = float(scenario.ground_hazard_p)
    else:
        sc_density = sc_range_comp = sc_mspd = sc_mdmg = sc_rare_hp = sc_rec = 1.0
        sc_extra_res = 0.0
        sc_shock_p = 0.04
        sc_ambush_p = 0.06
        sc_ground_p = 0.12

    option_key = id(chosen_pack)
    mkey = (
        option_key, id(stats), id(pack_gem), id(main_gem), id(clear_gem),
        id(boss_stats), id(rare_stats), combo_rotation_mult,
        id(pack_geometry), id(main_geometry), pack_action_delay_s,
        selected_pack_mode, id(_convalescence_probe),
        mp.boss_profile.enemy_level, mp.boss_profile.enemy_accuracy,
    )
    mprep = setup.map_prepared.get(mkey)
    if mprep is None:
        mprep = _PreparedMapOption(
            stats, main_gem, clear_gem, boss_stats, rare_stats, combo_rotation_mult,
            pack_gem, pack_geometry, pack_action_delay_s, selected_pack_mode,
            _convalescence_probe, chosen_pack, option_key, setup,
            mp.boss_profile.enemy_level, mp.boss_profile.enemy_accuracy,
        )
        setup.map_prepared[mkey] = mprep

    selected_pack_skill = mprep.selected_pack_skill
    has_ghost_dance = mprep.has_ghost_dance
    map_cd_mult = float(device["cooldown"]) if (device and float(device.get("cooldown", 1.0) or 1.0) > 0.0) else 1.0
    if map_cd_mult < 0.25:
        map_cd_mult = 0.25
    ghost_shroud_interval = mprep.ghost_shroud_base_interval / map_cd_mult
    ghost_shroud_cap = mprep.ghost_shroud_cap
    ghost_timer_runs_at_cap = mprep.ghost_timer_runs_at_cap
    conv = mprep.conv
    has_time_of_need = mprep.has_time_of_need
    coverage = mprep.coverage
    move_mps = mprep.base_move_mps
    p_name_low = mprep.p_name_low
    eff_pack_dist = mp.distance_between_packs * mprep.engage_dist_mult

    max_life = mprep.max_life
    max_es = mprep.max_es
    mom_frac = mprep.mom_frac
    max_mana = mprep.max_mana
    normal_chaos_es = mprep.normal_chaos_es
    chaos_es_mult = mprep.chaos_es_mult
    block_p = mprep.block_p
    spell_block_p = mprep.spell_block_p
    dmg_taken_on_block = mprep.dmg_taken_on_block
    deflect_p = mprep.deflect_p
    deflect_mult = mprep.deflect_mult
    min_ele_res = mprep.min_ele_res
    chaos_immune = mprep.chaos_immune
    remnants_ps = mprep.remnants_ps
    eternal_life = mprep.eternal_life
    lf = mprep.lf
    mf = mprep.mf
    lf_capacity = lf.capacity
    lf_cost = lf.cost
    lf_duration = lf.duration
    lf_gain = lf.gain
    lf_regen = mprep.lf_regen
    lf_instant = lf.instant
    lf_lasts = lf.lasts
    mf_capacity = mf.capacity
    mf_cost = mf.cost
    mf_gain = mf.gain
    mf_regen = mprep.mf_regen
    life_flask_total = mprep.life_flask_total
    mana_flask_total = mprep.mana_flask_total
    es_delay_cfg = mprep.es_delay_cfg
    es_recharge_map_ps = mprep.es_recharge_map_ps
    life_recharge_map_ps = mprep.life_recharge_map_ps
    es_cap = mprep.es_cap
    phys_damage = mprep.phys_damage
    ele_damage = mprep.ele_damage
    chaos_damage = mprep.chaos_damage
    life_only = mprep.life_only

    if device:
        acc_mod = device["accuracy"]
        if acc_mod:
            evade_p = mprep.base_evade_p / (1 + acc_mod * (1 - mprep.base_evade_p))
            rh_calm_ev, rh_calm_def, rh_calm_t = evade_p, deflect_p, 1.0
            ev_after = evade_p
            if mprep.evasion_after_share != 1.0 and 0.0 < evade_p < mprep.evade_cap:
                ev_after = mprep.evade_cap * mprep.evasion_after_share / (mprep.evasion_after_share + mprep.evade_cap / evade_p - 1.0)
            rh_hit_ev, rh_hit_def, rh_hit_t = ev_after, mprep.deflect_after_val, mprep.dmg_taken_after_hit
        else:
            rh_calm_ev, rh_calm_def, rh_calm_t = mprep.base_rh_calm
            rh_hit_ev, rh_hit_def, rh_hit_t = mprep.base_rh_hit
        move_mps *= 1 - .1 * device["slow"] - .2 * device["chill"]
    else:
        rh_calm_ev, rh_calm_def, rh_calm_t = mprep.base_rh_calm
        rh_hit_ev, rh_hit_def, rh_hit_t = mprep.base_rh_hit

    ele_res_dps_mult = _calc_res_mult(mprep.res_in_stats, device, sc_extra_res)
    eff_dps = mprep.base_eff_dps * ele_res_dps_mult
    if eff_dps < 1.0:
        eff_dps = 1.0

    pack_curse_factor = mprep.base_pack_curse_factor
    curse_loss_scale = (1.0 - device["curseLoss"]) if device else 1.0
    tc_curse_up = mprep.base_tc_curse_up * curse_loss_scale
    enf_curse_up = mprep.base_enf_curse_up * curse_loss_scale
    pack_inc_dmg_mult = 1.0
    rare_inc_dmg_mult = 1.0
    if mprep.has_temp_chains_buff and tc_curse_up > 0.0:
        tc_ok = mprep.temp_chains_allowed
        if tc_ok is None:
            tc_ok = _official_credit.allowed("temporal_chains_slow", "share_packs") and (
                (not mprep.tc_via_blasphemy)
                or _official_credit.allowed("blasphemy_aura_exit", "ranged_uptime")
            )
            mprep.temp_chains_allowed = tc_ok
        if tc_ok:
            pack_inc_dmg_mult *= (1.0 - 0.22 * tc_curse_up)
            rare_inc_dmg_mult *= (1.0 - 0.16 * tc_curse_up)
    if mprep.has_enfeeble_buff and enf_curse_up > 0.0:
        pack_inc_dmg_mult *= (1.0 - 0.21 * enf_curse_up)
        rare_inc_dmg_mult *= (1.0 - 0.18 * enf_curse_up)

    pack_min_clear_s = mprep.base_pack_min_clear_s
    if mprep.needs_cooldown_check:
        _cd = _cooldown_clear_seconds(pack_gem, stats, eff_pack_dist / (move_mps if move_mps > 1.0 else 1.0))
        if _cd > pack_min_clear_s:
            pack_min_clear_s = _cd

    use_setup_s = mprep.use_setup_s
    first_hit_s = mprep.first_hit_s
    cc_pack_frac = mprep.base_cc_pack_frac
    if device:
        _th = device["threshold"]
        _sth = device["stunThreshold"]
        cc_pack_frac /= 1 + (_th if _th > _sth else _sth)
        if mprep.has_off_curse_map:
            pack_curse_factor *= 1 - .15 * device["curseLoss"]
    eff_range_buf = mprep.range_buffer_base * sc_range_comp / sc_mspd
    ele_res_mult = mprep.ele_res_mult
    chaos_res_mult = mprep.chaos_res_mult
    mana_drain_ps_map = mprep.mana_drain_ps_map

    fallback = eff_dps
    use_rare = rare_stats is not None
    if rare_stats is not None:
        if mprep.single_rare_fallback is not None:
            _fb = mprep.single_rare_fallback.effective_dps * _calc_res_mult(mprep.res_in_single, device, sc_extra_res)
            fallback = _fb if _fb > 1.0 else 1.0
            rare_scaled = rare_stats.effective_dps * _calc_res_mult(mprep.res_in_rare, device, sc_extra_res)
            if rare_scaled <= fallback:
                use_rare = False
            else:
                rare_dps = rare_scaled if rare_scaled > 1.0 else 1.0
        else:
            rare_scaled = rare_stats.effective_dps * _calc_res_mult(mprep.res_in_rare, device, sc_extra_res)
            rare_dps = rare_scaled if rare_scaled > 1.0 else 1.0
    if not use_rare:
        rare_dps = fallback

    rbundle = mprep.rare_bundles.get(use_rare)
    if rbundle is None:
        rbundle = _PreparedRareBundle(
            mprep, use_rare, rare_stats, main_gem, clear_gem, boss_stats, main_geometry,
        )
        mprep.rare_bundles[use_rare] = rbundle

    rare_source = rbundle.rare_source
    rare_drain = rbundle.rare_drain
    rare_income = rbundle.rare_income
    rare_range_buffer = rbundle.rare_range_buffer_base * sc_range_comp
    rare_first_hit = rbundle.rare_first_hit
    cc_rare_frac = rbundle.cc_rare_frac
    rare_dodge = rbundle.rare_dodge
    rare_pause = rbundle.rare_pause
    rare_upfront = rbundle.rare_upfront
    rare_life_drain = rbundle.rare_life_drain
    rare_sacrifice = rbundle.rare_sacrifice
    rare_es_sac_thresh = rbundle.rare_es_sac_thresh
    rare_es_sac_div = rbundle.rare_es_sac_div
    rare_es_drain = rbundle.rare_es_drain
    conv_early_end_resumes_cd_map = bool(
        conv is not None
        and _official_credit.allowed(
            "convalescence_recharge_end", "cooldown_after_early_end",
            actor="Convalescence", source="sim",
        )
    )
    flask_carry_fractions_map = bool(
        _official_credit.allowed(
            "recovery_flask_charge_income", "fractions_and_reduced_gain",
            actor="Flask", action="kill_charges", source="sim",
        )
    )
    rare_pays_es = rbundle.rare_pays_es
    rare_burn = rbundle.rare_burn
    rare_use_s = rbundle.rare_use_s
    rare_fresh = rbundle.rare_fresh
    rare_crits = rbundle.rare_crits
    rare_life_income = rbundle.rare_life_income
    rare_es_leech = rbundle.rare_es_leech
    rare_mana_regen = rbundle.rare_mana_regen
    rare_leech = rbundle.rare_leech
    rare_leech_runs = rbundle.rare_leech_runs
    rare_clip_bonus = rbundle.rare_clip_bonus
    rare_clip_window = rbundle.rare_clip_window
    rare_clip_cycle_s = rbundle.rare_clip_cycle_s
    rare_ailment_seconds = rbundle.rare_ailment_seconds
    rare_life_leech_rate = rbundle.rare_life_leech_rate
    rare_life_on_kill = rbundle.rare_life_on_kill
    rare_es_on_kill = rbundle.rare_es_on_kill
    rare_mana_on_kill = rbundle.rare_mana_on_kill

    eff_num_packs = int(round(mp.num_packs * sc_density))
    if eff_num_packs < 10:
        eff_num_packs = 10
    pack_upfront = mprep.pack_upfront
    pack_life_drain = mprep.pack_life_drain
    pack_sacrifice = mprep.pack_sacrifice
    pack_es_drain = mprep.pack_es_drain
    pack_pays_es = mprep.pack_pays_es
    completed_runs = 0
    total_mana_starved = 0
    total_raw_elapsed = 0.0
    first_failures = {"pack": 0, "ground": 0, "rare": 0, "boss_death": 0, "boss_timeout": 0}
    completions = 0
    survivals = 0
    total_time = 0.0
    total_pack_time = 0.0
    total_travel_time = 0.0
    total_boss_time = 0.0

    flask_mult = device["flask"] if device else 1.0
    # Without a planned route, use the 15% share of magic packs that plans start from.
    flask_gain = flask_mult * (0.85 * FLASK_CHARGES["normal"] + 0.15 * FLASK_CHARGES["magic"])
    boss_profile = mp.boss_profile
    boss_damage = sc_mdmg
    if device:
        extra = device["extra"]
        ele_loss = device["penetration"] + device["maxLoss"] * (min_ele_res >= 75) + 5 * device["weakness"]
        _ed = 100 - min_ele_res
        ele_amp = 1 + ele_loss / (10. if _ed < 10. else _ed)
        add_ele = extra["Fire"] + extra["Cold"] + extra["Lightning"]
        add_chaos = extra["Chaos"]
        bp = boss_profile
        raw_h_bp = bp.base_phys_hit + bp.base_ele_hit + bp.base_chaos_hit
        eh = (bp.base_ele_hit + raw_h_bp * add_ele) * ele_amp
        ch = bp.base_chaos_hit + raw_h_bp * add_chaos
        raw_s_bp = bp.slam_phys + bp.slam_ele + bp.slam_chaos
        esl = (bp.slam_ele + raw_s_bp * add_ele) * ele_amp
        csl = bp.slam_chaos + raw_s_bp * add_chaos
        boss_res_mult = _calc_res_mult(mprep.res_in_boss, device, sc_extra_res)
        boss_profile = _replace_boss_profile_hits(bp, bp.hp / boss_res_mult, eh, ch, esl, csl)
        boss_damage *= 1 + device["critChance"] * device["critBonus"]
        next_contact = setup.contacts.setdefault((option_key, sc_range_comp), {})
        packs_list = map_plan["packs"]
        for q in packs_list[1:]:
            key = (q["gap"], q["lateral"])
            if key not in next_contact:
                frac = _next_pack_fraction(pack_geometry, *key)
                if chosen_pack and chosen_pack.mode == "combo" and chosen_pack.partner_hit_share:
                    frac += chosen_pack.partner_hit_share * (_next_pack_fraction(chosen_pack.partner_geometry, *key) - frac)
                next_contact[key] = frac * sc_range_comp
        pressure_mult = 1 + .06 * device["stun"] + .05 * device["ailments"]
        crit_chance = device["critChance"]
        crit_mult = 1 + device["critBonus"]
        break_armour = device["armourBreak"] * mprep.stats_armour
        ele_extra = add_ele * ele_res_mult * ele_amp
        phys_extra = ele_extra + .12 * device["bleed"]
        chaos_extra = add_chaos + .18 * device["poison"]
        flask_gain_normal = flask_mult * FLASK_CHARGES["normal"]
        flask_gain_magic = flask_mult * FLASK_CHARGES["magic"]
    else:
        packs_list = None
        next_contact = None
        ele_amp = pressure_mult = crit_mult = 1.0
        crit_chance = break_armour = ele_extra = phys_extra = chaos_extra = 0.0
        flask_gain_normal = flask_gain_magic = flask_gain

    mana_charge_loss = mf_gain * flask_gain < 0.0
    life_charge_loss = lf_gain * flask_gain < 0.0
    travel_scale = 13 * move_mps
    neutralize_rate = mprep.neutralize_rate
    single_mob_raw = mp.pack_hit * pack_inc_dmg_mult * sc_mdmg
    pack_base_dps = eff_dps * pack_curse_factor
    pack_use_s = mprep.pack_use_s
    pack_use_hit = pack_base_dps * pack_use_s
    pack_burn = mprep.pack_burn
    pack_runs = mprep.pack_runs
    pack_crits = mprep.pack_crits
    pack_fresh = mprep.pack_fresh
    if pack_fresh:
        fresh_hit = pack_use_hit * pack_fresh[0]
        pack_burn_scale = pack_base_dps / mprep.sk_up_times_rot
        if pack_burn_scale == mprep.last_pack_burn_scale and mprep.last_fresh_burns is not None:
            fresh_burns = mprep.last_fresh_burns
        else:
            fresh_burns = [pack_burn_scale * share for share in pack_fresh[1]]
            mprep.last_pack_burn_scale = pack_burn_scale
            mprep.last_fresh_burns = fresh_burns
    else:
        fresh_hit = 0.0
        fresh_burns = None
    if rare_fresh:
        if rare_dps == rbundle.last_rare_dps and rbundle.last_rare_fresh_burns is not None:
            rare_fresh_hit = rbundle.last_rare_fresh_hit
            rare_fresh_burns = rbundle.last_rare_fresh_burns
        else:
            rare_fresh_hit = rare_dps * rare_use_s * rare_fresh[0]
            rare_fresh_burns = [rare_dps * share for share in rare_fresh[1]]
            rbundle.last_rare_dps = rare_dps
            rbundle.last_rare_fresh_hit = rare_fresh_hit
            rbundle.last_rare_fresh_burns = rare_fresh_burns
    else:
        rare_fresh_hit = 0.0
        rare_fresh_burns = None

    uses_mana = mprep.uses_mana
    mana_regen = mprep.mana_regen
    mana_kill = mprep.mana_kill
    pack_mana_income = mprep.pack_mana_income
    passive_life_regen = mprep.passive_life_regen
    life_kill = mprep.life_kill
    es_regen = mprep.es_regen
    es_leech = mprep.es_leech
    es_kill = mprep.es_kill
    pack_leech = mprep.pack_leech
    pack_leech_runs = mprep.pack_leech_runs
    has_stagger = mprep.has_stagger
    prevented_ratio = mprep.prevented_ratio
    stagger_seconds = mprep.stagger_seconds
    stagger_is_dot = mprep.stagger_is_dot
    stats_armour = mprep.stats_armour
    stats_clip_bonus = mprep.stats_clip_bonus
    stats_clip_window = mprep.stats_clip_window
    stats_clip_cycle_s = mprep.stats_clip_cycle_s
    stats_ailment_seconds = mprep.stats_ailment_seconds
    stats_mana_cost = mprep.stats_mana_cost
    stats_speed = mprep.stats_speed
    stats_hits_per_use = mprep.stats_hits_per_use
    stats_mana_leech_pos = mprep.stats_mana_leech_pos
    stats_life_leech_pos = mprep.stats_life_leech_pos
    stats_life_on_hit_pos = mprep.stats_life_on_hit_pos
    stats_evasion_002 = mprep.stats_evasion_002
    stats_no_life_flask = mprep.stats_no_life_flask
    stats_life_leech_overflow = mprep.stats_life_leech_overflow
    pack_sac_thresh = mprep.pack_sac_thresh
    pack_sac_div = mprep.pack_sac_div
    es_rest_eligible = mprep.es_rest_eligible
    low_pool_thresh = mprep.low_pool_thresh
    max_life_65 = max_life * 0.65
    max_life_40 = max_life * 0.40
    max_es_45 = max_es * 0.45
    g_base_part1 = (mp.pack_hit * 1.2) * sc_mdmg
    g_res_part = 0.65 * ele_res_mult + 0.35 * chaos_res_mult
    mob_hp_base = mp.mob_hp
    rare_hp_scaled = mp.rare_hp * sc_rare_hp
    rare_burst_hit = mp.rare_burst_hit
    boss_timeout_s = mp.boss_profile.timeout_seconds
    num_rares = mp.num_rares
    mobs_default = mp.mobs_per_pack
    phys_plus_ele_share = PHYSICAL_SHARE + ELEMENTAL_SHARE
    apply_hit = _apply_hit_damage
    apply_hit_is_default = apply_hit is _DEFAULT_APPLY_HIT_DAMAGE
    can_use_boss_prep = simulate_boss_encounter is _DEFAULT_SIMULATE_BOSS_ENCOUNTER
    boss_stats_eff = boss_stats or stats

    owed = 0.0
    stagger_rem: list[float] = []
    stagger_rate: list[float] = []
    recent_until = -math.inf
    ghost_regen_timer = 0.0

    def _push_stagger(lost_amt: float) -> None:
        nonlocal owed
        amt = lost_amt * prevented_ratio
        rate = amt / stagger_seconds
        if len(stagger_rem) < 64:
            stagger_rem.append(stagger_seconds)
            stagger_rate.append(rate)
        else:
            stagger_rate[63] += amt / stagger_rem[63]
        owed += amt

    def _apply_discrete_hit(
        raw_base: float,
        is_phys: bool,
        is_ele: bool,
        is_chaos: bool,
        cur_es: float,
        cur_mana: float,
        cur_life: float,
        cur_shrouds: int,
        cur_es_delay: float,
        shock_mult: float,
        h_clock: float,
    ) -> tuple[float, float, float, int, float]:
        nonlocal ghost_regen_timer, recent_until, owed
        if h_clock < recent_until:
            ev_p, def_p, st_t = rh_hit_ev, rh_hit_def, rh_hit_t
        else:
            ev_p, def_p, st_t = rh_calm_ev, rh_calm_def, rh_calm_t
        if roll() < ev_p:
            return cur_es, cur_mana, cur_life, cur_shrouds, cur_es_delay
        recent_until = h_clock + RECENTLY_SECONDS
        blk_p = block_p if is_phys else spell_block_p
        blk_m = dmg_taken_on_block if (blk_p > 0.0 and roll() < blk_p) else 1.0
        if blk_m <= 0.0:
            return cur_es, cur_mana, cur_life, cur_shrouds, cur_es_delay
        raw_h = raw_base * shock_mult * blk_m
        if device and roll() < crit_chance:
            raw_h *= crit_mult
        if not device and is_chaos and chaos_immune:
            raw_h = 0.0
        if raw_h <= 0.0:
            return cur_es, cur_mana, cur_life, cur_shrouds, cur_es_delay
        # PoE2 order: Deflection BEFORE Armour
        if def_p > 0.0 and roll() < def_p:
            raw_h *= deflect_mult
        mit_h = (phys_damage(raw_h) if is_phys else ele_damage(raw_h) if is_ele else chaos_damage(raw_h)) * st_t
        if has_stagger:
            orig_es, orig_mana, orig_life = cur_es, cur_mana, cur_life
        if device:
            if is_phys and break_armour:
                mit_h *= 1 + break_armour / (stats_armour + 10 * raw_h)
            if is_ele:
                mit_h *= ele_amp
            base_chaos = mit_h if is_chaos and not chaos_immune else 0
            if is_chaos:
                mit_h = 0
            # Expected ailment damage is a proxy, not a second attack or block roll.
            mit_h += raw_h * (phys_extra if is_phys else ele_extra)
            chaos_part = base_chaos + raw_h * chaos_extra * chaos_res_mult
            if chaos_part > 0:
                cur_es_delay = es_delay_cfg
                if life_only:
                    cur_life -= chaos_part
                elif apply_hit_is_default:
                    if not chaos_immune:
                        if cur_es > 0.0:
                            if not normal_chaos_es:
                                _sc = chaos_part * chaos_es_mult
                                _el = cur_es if cur_es < _sc else _sc
                                cur_es -= _el
                                _rem = chaos_part - _el / chaos_es_mult
                                if _rem < 0.0:
                                    _rem = 0.0
                            else:
                                _el = cur_es if cur_es < chaos_part else chaos_part
                                cur_es -= _el
                                _rem = chaos_part - _el
                                if _rem < 0.0:
                                    _rem = 0.0
                        else:
                            _rem = chaos_part
                        if _rem > 0.0:
                            if mom_frac > 0.0 and cur_mana > 0.0:
                                _mr = _rem * mom_frac
                                _ma = cur_mana if cur_mana < _mr else _mr
                                cur_mana -= _ma
                                _rem -= _ma
                            if _rem > 0.0 and not (eternal_life and cur_es > 0.0):
                                cur_life -= _rem
                else:
                    cur_es, cur_mana, cur_life, _ = apply_hit(
                        chaos_part, cur_es, cur_mana, cur_life, mom_frac,
                        True, chaos_immune, eternal_life, normal_chaos_es, chaos_es_mult,
                    )
        if mit_h > 0.0:
            if life_only:
                cur_life -= mit_h
                cur_es_delay = es_delay_cfg
            else:
                cur_es_delay = es_delay_cfg
                if apply_hit_is_default:
                    _ic = is_chaos and not device
                    if not (_ic and chaos_immune):
                        if cur_es > 0.0:
                            if _ic and not normal_chaos_es:
                                _sc = mit_h * chaos_es_mult
                                _el = cur_es if cur_es < _sc else _sc
                                cur_es -= _el
                                _rem = mit_h - _el / chaos_es_mult
                                if _rem < 0.0:
                                    _rem = 0.0
                            else:
                                _el = cur_es if cur_es < mit_h else mit_h
                                cur_es -= _el
                                _rem = mit_h - _el
                                if _rem < 0.0:
                                    _rem = 0.0
                        else:
                            _rem = mit_h
                        if _rem > 0.0:
                            if mom_frac > 0.0 and cur_mana > 0.0:
                                _mr = _rem * mom_frac
                                _ma = cur_mana if cur_mana < _mr else _mr
                                cur_mana -= _ma
                                _rem -= _ma
                            if _rem > 0.0 and not (eternal_life and cur_es > 0.0):
                                cur_life -= _rem
                else:
                    cur_es, cur_mana, cur_life, _ = apply_hit(
                        mit_h, cur_es, cur_mana, cur_life, mom_frac,
                        is_chaos and not device, chaos_immune, eternal_life, normal_chaos_es, chaos_es_mult,
                    )
                if cur_life > 0.0 and has_ghost_dance and cur_shrouds > 0 and max_es > 0.0:
                    cur_shrouds -= 1
                    # Ghost Dance is timed regeneration while a shroud was lost
                    # Recently. Further hits refresh the same four-second window.
                    ghost_regen_timer = 4.0
        if has_stagger and cur_life > 0.0:
            lost = orig_life - cur_life
            if not stagger_is_dot:
                lost += orig_es - cur_es + orig_mana - cur_mana
            if lost > 0.0:
                _push_stagger(lost)
        return cur_es, cur_mana, cur_life, cur_shrouds, cur_es_delay

    def _pay_prevented(seconds: float) -> None:
        nonlocal owed, es, mana, life
        due = 0.0
        kept_n = 0
        rem_total = 0.0
        for si in range(len(stagger_rem)):
            r = stagger_rem[si]
            rt = stagger_rate[si]
            take = seconds if seconds < r else r
            due += rt * take
            rem = r - take
            if rem > 1e-9:
                stagger_rem[kept_n] = rem
                stagger_rate[kept_n] = rt
                kept_n += 1
                rem_total += rt * rem
        del stagger_rem[kept_n:]
        del stagger_rate[kept_n:]
        owed = rem_total if kept_n > 0 else 0.0
        if stagger_is_dot and eternal_life and es > 0.0:
            return
        kept, energy = (0.0, es) if stagger_is_dot else (es, 0.0)
        if apply_hit_is_default:
            if due > 0.0:
                if kept > 0.0:
                    _el = kept if kept < due else due
                    kept -= _el
                    _rem = due - _el
                    if _rem < 0.0:
                        _rem = 0.0
                else:
                    _rem = due
                if _rem > 0.0:
                    if mom_frac > 0.0 and mana > 0.0:
                        _mr = _rem * mom_frac
                        _ma = mana if mana < _mr else _mr
                        mana -= _ma
                        _rem -= _ma
                    if _rem > 0.0 and not (eternal_life and kept > 0.0):
                        life -= _rem
        else:
            kept, mana, life, _ = apply_hit(due, kept, mana, life, mom_frac, False, False, eternal_life, False, chaos_es_mult)
        es = kept + energy

    if runs > 0 and mprep.opening_shrouds is None:
        mprep.opening_shrouds = _opening_shrouds(has_ghost_dance, cap=ghost_shroud_cap)
    init_shrouds = mprep.opening_shrouds or 0

    _map_nat = None
    _map_rng_c = None
    _native_avail = _native_ok if _native_ok is not None else sim_native.is_available()
    if (
        runs > 0
        and apply_hit_is_default
        and std_rng
        and _prepare_mitigation is _DEFAULT_PREPARE_MITIGATION
        and _RunningLeech.after is _DEFAULT_RUNNING_LEECH_AFTER
        and _RunningLeech.share is _DEFAULT_RUNNING_LEECH_SHARE
        and _native_avail
    ):
        _init_portals_c = (map_plan["revives"] if map_plan else 1) if ps == "softcore" else 0
        _rh_proxy = type("_RH", (), {"calm": (rh_calm_ev, rh_calm_def, rh_calm_t), "hit": (rh_hit_ev, rh_hit_def, rh_hit_t)})()
        _map_nat = sim_native.prepare_map_run_native(
            p_name_low=p_name_low,
            mp=mp,
            eff_num_packs=eff_num_packs,
            map_plan=map_plan,
            next_contact=next_contact,
            device=device,
            init_portals_left=_init_portals_c,
            init_ghost_shrouds=init_shrouds,
            conv=conv,
            eff_pack_dist=eff_pack_dist,
            move_mps=move_mps,
            travel_scale=travel_scale,
            coverage=coverage,
            sc_mspd=sc_mspd,
            sc_mdmg=sc_mdmg,
            sc_rare_hp=sc_rare_hp,
            sc_rec=sc_rec,
            sc_shock_p=sc_shock_p,
            sc_ambush_p=sc_ambush_p,
            sc_ground_p=sc_ground_p,
            stats=stats,
            rare_source=rare_source,
            max_life=max_life,
            max_es=max_es,
            es_cap=es_cap,
            max_mana=max_mana,
            pool=mprep.pool,
            chaos_pool=mprep.chaos_pool,
            mom_frac=mom_frac,
            gc=_constants(),
            chaos_es_mult=chaos_es_mult,
            phys_mh=mprep.phys_mh,
            ele_mh=mprep.ele_mh,
            chaos_mh=mprep.chaos_mh,
            armour_ele_pct=mprep.armour_ele_pct,
            min_ele_res=min_ele_res,
            recent_hit=_rh_proxy,
            block_p=block_p,
            spell_block_p=spell_block_p,
            dmg_taken_on_block=dmg_taken_on_block,
            deflect_mult=deflect_mult,
            pressure_mult=pressure_mult,
            crit_chance=crit_chance,
            crit_mult=crit_mult,
            break_armour=break_armour,
            ele_amp=ele_amp,
            ele_extra=ele_extra,
            phys_extra=phys_extra,
            chaos_extra=chaos_extra,
            ele_res_mult=ele_res_mult,
            chaos_res_mult=chaos_res_mult,
            eff_dps=eff_dps,
            pack_curse_factor=pack_curse_factor,
            pack_base_dps=pack_base_dps,
            pack_min_clear_s=pack_min_clear_s,
            first_hit_s=first_hit_s,
            neutralize_rate=neutralize_rate,
            cc_pack_frac=cc_pack_frac,
            eff_range_buf=eff_range_buf,
            single_mob_raw=single_mob_raw,
            use_setup_s=use_setup_s,
            pack_use_s=pack_use_s,
            pack_use_hit=pack_use_hit,
            pack_runs=pack_runs,
            pack_crits=pack_crits,
            pack_fresh=pack_fresh,
            fresh_hit=fresh_hit,
            fresh_burns=fresh_burns,
            pack_burn=pack_burn,
            mana_drain_ps_map=mana_drain_ps_map,
            pack_upfront=pack_upfront,
            pack_life_drain=pack_life_drain,
            pack_sacrifice=pack_sacrifice,
            pack_es_drain=pack_es_drain,
            pack_pays_es=pack_pays_es,
            uses_mana=uses_mana,
            mana_regen=mana_regen,
            mana_kill=mana_kill,
            pack_mana_income=pack_mana_income,
            passive_life_regen=passive_life_regen,
            life_kill=life_kill,
            es_regen=es_regen,
            es_leech=es_leech,
            es_kill=es_kill,
            es_delay_cfg=es_delay_cfg,
            es_recharge_map_ps=es_recharge_map_ps,
            life_recharge_map_ps=life_recharge_map_ps,
            remnants_ps=remnants_ps,
            pack_leech=pack_leech,
            rare_leech=rare_leech,
            flask_mult=flask_mult,
            flask_gain_default=flask_gain,
            mana_charge_loss=mana_charge_loss,
            life_charge_loss=life_charge_loss,
            lf=lf,
            mf=mf,
            life_flask_total=life_flask_total,
            mana_flask_total=mana_flask_total,
            rare_dps=rare_dps,
            rare_drain=rare_drain,
            rare_income=rare_income,
            rare_range_buffer=rare_range_buffer,
            rare_first_hit=rare_first_hit,
            cc_rare_frac=cc_rare_frac,
            rare_dodge=rare_dodge,
            rare_pause=rare_pause,
            rare_inc_dmg_mult=rare_inc_dmg_mult,
            rare_upfront=rare_upfront,
            rare_life_drain=rare_life_drain,
            rare_sacrifice=rare_sacrifice,
            rare_es_sac_thresh=rare_es_sac_thresh,
            rare_es_sac_div=rare_es_sac_div,
            rare_es_drain=rare_es_drain,
            conv_early_end_resumes_cd=conv_early_end_resumes_cd_map,
            flask_carry_fractions=flask_carry_fractions_map,
            rare_use_s=rare_use_s,
            rare_crits=rare_crits,
            rare_fresh=rare_fresh,
            rare_burn=rare_burn,
            rare_life_income=rare_life_income,
            rare_es_leech=rare_es_leech,
            rare_mana_regen=rare_mana_regen,
            stagger_pct=mprep.stagger_pct,
            life_only=life_only,
            chaos_immune=chaos_immune,
            normal_chaos_es=normal_chaos_es,
            eternal_life=eternal_life,
            has_ghost_dance=has_ghost_dance,
            has_time_of_need=has_time_of_need,
            ghost_shroud_interval=ghost_shroud_interval,
            ghost_shroud_cap=ghost_shroud_cap,
            ghost_timer_runs_at_cap=ghost_timer_runs_at_cap,
            _checked=True,
        )
        if _map_nat is not None:
            _map_rng_c = sim_native.seed_mt_state(seed)

    if _map_nat is None:
        rng = random.Random(seed)
        std_rng = type(rng) is _DEFAULT_RANDOM
        roll = rng.random
        rng_uniform = rng.uniform

    for run_idx in range(runs):
        recent_until = -math.inf
        completed_runs += 1
        owed = 0.0
        stagger_rem.clear()
        stagger_rate.clear()
        life = max_life
        es = max_es
        mana = max_mana
        ghost_shrouds = init_shrouds
        ghost_shroud_timer = 0.0
        conv_cd_map = 0.0
        conv_active = 0.0
        conv_cd_pause_map = 0.0
        ghost_regen_timer = 0.0
        es_recharge_delay = 0.0
        ton_timer_map = 0.0
        life_flask_charges = 0.0 if stats_no_life_flask else lf_capacity
        mana_flask_charges = mf_capacity
        dead = False
        had_death = False
        # Single unified portal pool across ENTIRE map + map boss (0 for HC; 1 total for SC completion only, never deathless!)
        map_portals_left = 1 if ps == "softcore" else 0
        if map_plan and ps == "softcore":
            map_portals_left = map_plan["revives"]
        portal_penalty_t = 0.0

        def _give_up() -> float:
            """A build that needs longer for one pack or rare than it has for the boss fails the map there."""
            nonlocal dead
            dead = True
            if not had_death:
                first_failures["boss_timeout"] += 1
            return boss_timeout_s

        def _handle_map_death(cause: str) -> bool:
            """Return True if run continues via portal retry, False if run is dead."""
            nonlocal had_death, map_portals_left, portal_penalty_t, life, es, mana, owed
            nonlocal life_flask_charges, mana_flask_charges, es_recharge_delay, dead
            nonlocal ghost_shrouds, ghost_shroud_timer, ghost_regen_timer, conv_active, conv_cd_pause_map
            if not had_death:
                first_failures[cause] += 1
            had_death = True
            owed = 0.0
            stagger_rem.clear()
            stagger_rate.clear()
            if map_portals_left > 0:
                map_portals_left -= 1
                portal_penalty_t += 12.0
                life = max_life
                es = max_es
                mana = max_mana
                life_flask_charges = 0.0 if stats_no_life_flask else lf_capacity
                mana_flask_charges = mf_capacity
                es_recharge_delay = 0.0
                ghost_shrouds = init_shrouds
                ghost_shroud_timer = 0.0
                ghost_regen_timer = 0.0
                conv_active = 0.0
                conv_cd_pause_map = 0.0
                return True
            dead = True
            return False

        # 1. Travel time across all packs
        step_travel = eff_pack_dist / move_mps
        travel_t = 0.0

        # 2. Pack clearing (exposure-based discrete hits + imperfect hazards; death check BEFORE recovery!)
        pack_t = 0.0
        _map_used_native = False
        if _map_nat is not None:
            _mr = sim_native.run_map_packs_and_rares_c(_map_nat, _map_rng_c, _checked=True)
            if _mr is not None:
                life = float(_mr.life)
                es = float(_mr.es)
                mana = float(_mr.mana)
                life_flask_charges = float(_mr.life_flask_charges)
                mana_flask_charges = float(_mr.mana_flask_charges)
                es_recharge_delay = float(_mr.es_recharge_delay)
                ghost_shrouds = int(_mr.ghost_shrouds)
                map_portals_left = int(_mr.map_portals_left)
                ghost_shroud_timer = float(_mr.ghost_shroud_timer)
                ghost_regen_timer = float(_mr.ghost_regen_timer)
                conv_cd_map = float(_mr.conv_cd_map)
                conv_active = float(_mr.conv_active)
                ton_timer_map = float(_mr.ton_timer_map)
                travel_t = float(_mr.travel_t)
                pack_t = float(_mr.pack_t)
                portal_penalty_t = float(_mr.portal_penalty_t)
                dead = bool(_mr.dead)
                had_death = bool(_mr.had_death)
                total_mana_starved += int(_mr.mana_starved_contacts)
                if _mr.first_failure_code:
                    first_failures[sim_native.MAP_FAILURE_CAUSES[int(_mr.first_failure_code)]] += 1
                _map_used_native = True
        if not _map_used_native and rng is None:
            rng = random.Random(seed)
            std_rng = type(rng) is _DEFAULT_RANDOM
            roll = rng.random
            rng_uniform = rng.uniform
        carry = 0.
        mobs = mobs_default
        pressure = 1.
        n_packs_list = len(packs_list) if packs_list is not None else 0
        for idx in range(0 if _map_used_native else eff_num_packs):
            quality = 1.
            contact = 0.
            if packs_list is not None:
                q = packs_list[idx]
                mobs = q["count"]
                step_travel = eff_pack_dist * q["gap"] / travel_scale
                if q["magic"]:
                    quality = MAGIC_LIFE
                    flask_gain = flask_gain_magic
                    pressure = 1.25 * pressure_mult
                else:
                    flask_gain = flask_gain_normal
                    pressure = pressure_mult
                if idx + 1 < n_packs_list:
                    nxt = packs_list[idx + 1]
                    _ngap = nxt["gap"]
                    contact = next_contact[_ngap, nxt["lateral"]]
                    _prox = (7 - _ngap) / 7
                    pressure += .5 * (contact if contact > _prox else _prox) * nxt["count"] / 8
            travel_t += step_travel
            effective_pack_dps = pack_base_dps * (mobs if mobs < coverage else coverage)
            if pack_sacrifice > 0.0 and es < pack_sac_thresh:
                effective_pack_dps /= pack_sac_div
            pack_hp = mob_hp_base * mobs * quality * (.85 + (1.15 - .85) * roll()) - carry
            if pack_hp < 0.:
                pack_hp = 0.
            carry = 0.
            if p_name_low == "ravenous swarm":
                clear_s = _rotation_optimizer.swarm_pack_seconds(
                    stats, pack_t, pack_hp, pack_base_dps, coverage, mobs,
                )
            else:
                raw_cl = pack_hp / effective_pack_dps
                clear_s = (
                    _cold_clip(raw_cl, step_travel, stats_clip_bonus, stats_clip_window, stats_clip_cycle_s)
                    if stats_clip_bonus > 0.0
                    else raw_cl
                )
                if pack_burn is not None:
                    clear_s = pack_burn.fresh_target(clear_s)
            est_clear = clear_s if clear_s > pack_min_clear_s else pack_min_clear_s
            attack_s = None
            if pack_fresh:
                est_clear, attack_s = _hit_and_burn(pack_min_clear_s, pack_use_s, pack_hp / mobs, fresh_hit, fresh_burns,
                                                    stats_ailment_seconds, mobs / coverage, est_clear * pack_fresh[0],
                                                    pack_crits)
            elif pack_use_s:
                whole = _whole_uses(pack_min_clear_s, pack_use_s, pack_hp / mobs, pack_use_hit, mobs / coverage, pack_runs, pack_crits)
                if whole > est_clear:
                    est_clear = whole
            if attack_s is None:
                attack_s = est_clear
            if use_setup_s:
                _u = math.ceil(((attack_s - pack_min_clear_s) * stats_speed + 1.0) / stats_hits_per_use - 1e-6)
                uses = _u if _u > 1 else 1
                est_clear += uses * use_setup_s
            leeched = pack_leech.share(pack_hp / mobs)
            if pack_leech_runs:
                pauses = (step_travel + use_setup_s, *[use_setup_s] * int(uses - 1)) if use_setup_s else (step_travel,)

            # Mana sustain check BEFORE completing pack kills (mana-starved builds slow down & stay exposed!)
            t_clear = est_clear
            if uses_mana:
                mana_need = uses * stats_mana_cost if use_setup_s else mana_drain_ps_map * attack_s
                # Cap stored mana, not the cumulative recovery spent while attacking.
                mana_avail = mana + (pack_mana_income - (1.0 - leeched) * stats_mana_leech_pos) * est_clear
                if mana_need > mana_avail and mana_flask_charges >= mf_cost:
                    mana_flask_charges -= mf_cost
                    mana_avail += mana_flask_total * mf.fraction(est_clear + step_travel)
                if mana_need > mana_avail + 1e-6:
                    total_mana_starved += 1
                    _thr = mana_avail / (mana_need if mana_need > 1e-6 else 1e-6)
                    t_clear = est_clear / (0.28 if _thr < 0.28 else _thr)
                    mana = 0.0
                else:
                    mana = mana_avail - mana_need
                    if mana < 0.0:
                        mana = 0.0
                    elif mana > max_mana:
                        mana = max_mana

            if t_clear > boss_timeout_s:
                pack_t += _give_up()
                break
            if contact:
                # Only collateral damage during paid attacks. Cap by the exposed
                # share of the next pack. Award kills and recovery on arrival once.
                _cap_mob = mob_hp_base * (.85 if not nxt["magic"] else MAGIC_LIFE * .85)
                _dmg_mob = attack_s * pack_base_dps
                carry = contact * nxt["count"] * (_cap_mob if _cap_mob < _dmg_mob else _dmg_mob)
            # Pay the opening cast before any leech or on-kill recovery.
            # A life cost alone cannot kill. Price further uses over the
            # active portion, excluding movement and mana downtime.
            if pack_upfront or life < 1.0:
                life -= pack_upfront
                if life < 1.0:
                    life = 1.0
            if use_setup_s:
                extra_spend = (uses - 1) * pack_upfront
            elif pack_life_drain:
                _es = pack_life_drain * attack_s - pack_upfront
                extra_spend = _es if _es > 0.0 else 0.0
            else:
                extra_spend = 0.0
            pack_t += t_clear
            shock_m = 1.20 if (sc_shock_p > 0.0 and roll() < sc_shock_p) else 1.0

            # Compute exposure windows (separating time-to-neutralize from time-to-finish-clearing!)
            cc_active_p = 0.0 if roll() < 0.14 else cc_pack_frac  # 14% failed-CC roll prevents 100% CC immunity
            neutralize_s = first_hit_s + neutralize_rate * t_clear
            tail = t_clear - neutralize_s if t_clear > neutralize_s else 0.0
            melee_start = (t_clear if t_clear < neutralize_s else neutralize_s) - eff_range_buf
            ranged_start = neutralize_s * 0.75
            if ranged_start > t_clear:
                ranged_start = t_clear
            # Until they have closed in, monsters that fight in melee hit nobody, before the turning point or after it.
            closing = neutralize_s if neutralize_s > eff_range_buf else eff_range_buf
            melee_tail = t_clear - closing if t_clear > closing else 0.0
            melee_win = (melee_start if melee_start > 0.0 else 0.0) + melee_tail * (1.0 - cc_active_p)
            ranged_win = (ranged_start if ranged_start > 0.0 else 0.0) + tail * (1.0 - cc_active_p * 0.85)

            # Expected discrete pack attacks during exposure
            exp_hits = math.sqrt(8.0 * mobs) * MONSTER_ATTACKS * (MELEE_SHARE * melee_win + _RANGED_SHARE * ranged_win) * sc_mspd * pressure
            if mobs > coverage and t_clear > first_hit_s:
                _reaches = mobs / coverage
                exp_hits *= 1.0 - (0.5 - 0.5 / _reaches) * (1.0 - first_hit_s / t_clear)
            n_hits = int(exp_hits)
            if roll() < exp_hits - n_hits:
                n_hits += 1
            # Imperfect-condition events: stray projectile already in flight or ambush from behind
            if roll() < 0.055:
                n_hits += 1  # stray projectile in flight
            if roll() < sc_ambush_p:
                n_hits += 1 + (1 if roll() < 0.35 else 0)  # corridor / flank ambush
            if n_hits > 9:
                n_hits = 9

            # A recharge that already runs, or whose delay ends here, goes on until the first hit.
            before = t_clear / (n_hits + 1)
            if before > es_recharge_delay and not pack_pays_es:
                gain_s = (before - es_recharge_delay) * sc_rec
                es += es_recharge_map_ps * gain_s
                if es > es_cap:
                    es = es_cap
                if life_recharge_map_ps > 0.0 and not chaos_immune:
                    _nl = life + life_recharge_map_ps * gain_s
                    if _nl > max_life:
                        _nl = max_life
                    if _nl > life:
                        life = _nl
            waiting = es_recharge_delay - before if es_recharge_delay > before else 0.0
            es_recharge_delay = -1.0  # stays negative if no hit lands
            if n_hits:
                _base_clock = travel_t + pack_t - t_clear
                for _h in range(n_hits):
                    h_clock = _base_clock + before * (_h + 1)
                    hroll = roll()
                    is_p = hroll < PHYSICAL_SHARE
                    is_e = PHYSICAL_SHARE <= hroll < phys_plus_ele_share
                    is_c = hroll >= phys_plus_ele_share
                    raw_base = single_mob_raw * (ELEMENTAL_HIT if is_e else 1.0) * (.75 + (1.30 - .75) * roll())
                    if h_clock < recent_until:
                        ev_p, def_p, st_t = rh_hit_ev, rh_hit_def, rh_hit_t
                    else:
                        ev_p, def_p, st_t = rh_calm_ev, rh_calm_def, rh_calm_t
                    if roll() < ev_p:
                        continue
                    recent_until = h_clock + RECENTLY_SECONDS
                    blk_p = block_p if is_p else spell_block_p
                    blk_m = dmg_taken_on_block if (blk_p > 0.0 and roll() < blk_p) else 1.0
                    if blk_m <= 0.0:
                        continue
                    raw_h = raw_base * shock_m * blk_m
                    if device and roll() < crit_chance:
                        raw_h *= crit_mult
                    if not device and is_c and chaos_immune:
                        raw_h = 0.0
                    if raw_h <= 0.0:
                        continue
                    if def_p > 0.0 and roll() < def_p:
                        raw_h *= deflect_mult
                    mit_h = (phys_damage(raw_h) if is_p else ele_damage(raw_h) if is_e else chaos_damage(raw_h)) * st_t
                    if has_stagger:
                        orig_es, orig_mana, orig_life = es, mana, life
                    if device:
                        if is_p and break_armour:
                            mit_h *= 1 + break_armour / (stats_armour + 10 * raw_h)
                        if is_e:
                            mit_h *= ele_amp
                        base_chaos = mit_h if is_c and not chaos_immune else 0
                        if is_c:
                            mit_h = 0
                        mit_h += raw_h * (phys_extra if is_p else ele_extra)
                        chaos_part = base_chaos + raw_h * chaos_extra * chaos_res_mult
                        if chaos_part > 0:
                            es_recharge_delay = es_delay_cfg
                            if life_only:
                                life -= chaos_part
                            elif apply_hit_is_default:
                                if not chaos_immune:
                                    if es > 0.0:
                                        if not normal_chaos_es:
                                            _sc = chaos_part * chaos_es_mult
                                            _el = es if es < _sc else _sc
                                            es -= _el
                                            _rem = chaos_part - _el / chaos_es_mult
                                            if _rem < 0.0:
                                                _rem = 0.0
                                        else:
                                            _el = es if es < chaos_part else chaos_part
                                            es -= _el
                                            _rem = chaos_part - _el
                                            if _rem < 0.0:
                                                _rem = 0.0
                                    else:
                                        _rem = chaos_part
                                    if _rem > 0.0:
                                        if mom_frac > 0.0 and mana > 0.0:
                                            _mr = _rem * mom_frac
                                            _ma = mana if mana < _mr else _mr
                                            mana -= _ma
                                            _rem -= _ma
                                        if _rem > 0.0 and not (eternal_life and es > 0.0):
                                            life -= _rem
                            else:
                                es, mana, life, _ = apply_hit(
                                    chaos_part, es, mana, life, mom_frac,
                                    True, chaos_immune, eternal_life, normal_chaos_es, chaos_es_mult,
                                )
                    if mit_h > 0.0:
                        if life_only:
                            life -= mit_h
                            es_recharge_delay = es_delay_cfg
                        else:
                            es_recharge_delay = es_delay_cfg
                            if apply_hit_is_default:
                                _ic = is_c and not device
                                if not (_ic and chaos_immune):
                                    if es > 0.0:
                                        if _ic and not normal_chaos_es:
                                            _sc = mit_h * chaos_es_mult
                                            _el = es if es < _sc else _sc
                                            es -= _el
                                            _rem = mit_h - _el / chaos_es_mult
                                            if _rem < 0.0:
                                                _rem = 0.0
                                        else:
                                            _el = es if es < mit_h else mit_h
                                            es -= _el
                                            _rem = mit_h - _el
                                            if _rem < 0.0:
                                                _rem = 0.0
                                    else:
                                        _rem = mit_h
                                    if _rem > 0.0:
                                        if mom_frac > 0.0 and mana > 0.0:
                                            _mr = _rem * mom_frac
                                            _ma = mana if mana < _mr else _mr
                                            mana -= _ma
                                            _rem -= _ma
                                        if _rem > 0.0 and not (eternal_life and es > 0.0):
                                            life -= _rem
                            else:
                                es, mana, life, _ = apply_hit(
                                    mit_h, es, mana, life, mom_frac,
                                    is_c and not device, chaos_immune, eternal_life, normal_chaos_es, chaos_es_mult,
                                )
                            if life > 0.0 and has_ghost_dance and ghost_shrouds > 0 and max_es > 0.0:
                                ghost_shrouds -= 1
                                ghost_regen_timer = 4.0
                    if has_stagger and life > 0.0:
                        lost = orig_life - life
                        if not stagger_is_dot:
                            lost += orig_es - es + orig_mana - mana
                        if lost > 0.0:
                            _push_stagger(lost)
                    if life <= 0.0:
                        if not _handle_map_death("pack"):
                            break
                if dead:
                    break
            # The recharge delay runs from the last hit, also while the rest of the pack dies. Hits are spread evenly.
            quiet = before
            if es_recharge_delay < 0.0:
                es_recharge_delay, quiet = waiting, t_clear - before

            # Residual ground effect / on-death hazard (tests actual recovery even on 1-shot clearers!)
            if roll() < sc_ground_p:
                g_raw = g_base_part1 * shock_m * g_res_part * 1.35
                if g_raw > 0.0:
                    es_recharge_delay, quiet = es_delay_cfg, 0.0
                    es, mana, life, _ = apply_hit(
                        g_raw, es, mana, life, mom_frac, False, chaos_immune, eternal_life, False, chaos_es_mult,
                    )
                    if life <= 0.0:
                        if not _handle_map_death("ground"):
                            break
            if dead:
                break

            if pack_es_drain > 0.0 and max_es > 0.0:
                es -= pack_es_drain * attack_s
                if es < 0.0:
                    es = 0.0
                if pack_pays_es:
                    es_recharge_delay, quiet = es_delay_cfg, 0.0

            # ONLY AFTER SURVIVING CONTACT: honest active + between-pack travel recovery!
            dt_step = t_clear + step_travel
            if uses_mana:
                if mana_flask_charges < mf_capacity or mana_charge_loss:
                    _m_inc = mf_gain * mobs * flask_gain
                    if not flask_carry_fractions_map:
                        _m_inc = math.floor(_m_inc)
                    mana_flask_charges += _m_inc + mf_regen * dt_step
                    if mana_flask_charges > mf_capacity:
                        mana_flask_charges = mf_capacity
                if mana < max_mana:
                    mana_gain = mana_regen * step_travel + mana_kill * mobs + (leeched * pack_leech.after("mana", *pauses) if pack_leech_runs else 0.0)
                    mana += mana_gain
                    if mana > max_mana:
                        mana = max_mana
            if has_ghost_dance:
                if ghost_shrouds < ghost_shroud_cap:
                    ghost_shroud_timer += dt_step
                    while ghost_shroud_timer >= ghost_shroud_interval:
                        ghost_shroud_timer -= ghost_shroud_interval
                        if ghost_shrouds < ghost_shroud_cap:
                            ghost_shrouds += 1
                            if ghost_shrouds >= ghost_shroud_cap and not ghost_timer_runs_at_cap:
                                ghost_shroud_timer = 0.0
                                break
                elif ghost_timer_runs_at_cap:
                    ghost_shroud_timer += dt_step
                    while ghost_shroud_timer >= ghost_shroud_interval:
                        ghost_shroud_timer -= ghost_shroud_interval
            if has_time_of_need and not stats_no_life_flask:
                ton_timer_map += dt_step
                while ton_timer_map >= 8.1:
                    ton_timer_map -= 8.1
                    _hi = max_life if max_life > life else life
                    life += 628.0 * sc_rec
                    if life > _hi:
                        life = _hi
            _cd_w = dt_step - conv_cd_pause_map
            if _cd_w > 0.0 and conv_cd_map > 0.0:
                conv_cd_map -= _cd_w
                if conv_cd_map < 0.0:
                    conv_cd_map = 0.0
            if conv_cd_pause_map > 0.0:
                conv_cd_pause_map -= dt_step
                if conv_cd_pause_map < 0.0:
                    conv_cd_pause_map = 0.0
            if conv_active > 0.0:
                conv_active -= dt_step
                if conv_active < 0.0:
                    conv_active = 0.0

            _rw = quiet + step_travel - es_recharge_delay
            rech_win_step = _rw if _rw > 0.0 else 0.0
            es_recharge_delay = es_recharge_delay - quiet - step_travel
            if es_recharge_delay < 0.0:
                es_recharge_delay = 0.0

            if not chaos_immune:
                life_leech = leeched * (stats_life_leech_pos * attack_s + (pack_leech.after("life", *pauses) if pack_leech_runs else 0.0))
                life_gain = (
                    passive_life_regen * (t_clear + step_travel * 0.65)
                    + stats_life_on_hit_pos * attack_s + life_leech
                    + life_kill * mobs
                    + life_recharge_map_ps * rech_win_step
                ) * sc_rec
                if stats_life_leech_overflow:
                    life = _recover_life(stats, life, max_life, life_gain - extra_spend, life_leech * sc_rec)
                else:
                    _tgt = life + (life_gain - extra_spend)
                    if _tgt <= max_life:
                        life = _tgt
                    else:
                        _hi = max_life if max_life > life else life
                        life = _hi if _hi < _tgt else _tgt
                if life < 1.0:
                    life = 1.0
                if remnants_ps:
                    life = _with_life_remnants(life, max_life, remnants_ps, dt_step, mobs, sc_rec)
                if not stats_no_life_flask:
                    if life_flask_charges < lf_capacity or life_charge_loss:
                        _l_inc = lf_gain * mobs * flask_gain
                        if not flask_carry_fractions_map:
                            _l_inc = math.floor(_l_inc)
                        life_flask_charges += _l_inc + lf_regen * dt_step
                        if life_flask_charges > lf_capacity:
                            life_flask_charges = lf_capacity
                    if life < max_life_65 and life_flask_charges >= lf_cost:
                        life_flask_charges -= lf_cost
                        _hi = max_life if max_life > life else life
                        _grad_f = (dt_step / lf_duration) if dt_step < lf_duration else 1.0
                        _lf_heal = life_flask_total * lf_instant + life_flask_total * (1.0 - lf_instant) * _grad_f * sc_rec
                        life += _lf_heal
                        if life > _hi:
                            life = _hi
                if life < max_life_40 and life_recharge_map_ps > 0.0:
                    stall_l = (es_recharge_delay if es_recharge_delay > 0.0 else 0.0) + 1.0
                    travel_t += stall_l
                    es_recharge_delay = 0.0
                    _hi = max_life if max_life > life else life
                    life += life_recharge_map_ps * sc_rec * 1.0
                    if life > _hi:
                        life = _hi
            if max_es > 0.0:
                _gt = dt_step if dt_step < ghost_regen_timer else ghost_regen_timer
                es_gain = (
                    stats_evasion_002 * _gt
                    + es_regen * dt_step
                    + leeched * (es_leech * attack_s + (pack_leech.after("es", *pauses) if pack_leech_runs else 0.0))
                    + es_kill * mobs
                    + es_recharge_map_ps * rech_win_step
                ) * sc_rec
                es += es_gain
                if es > es_cap:
                    es = es_cap
                ghost_regen_timer -= dt_step
                if ghost_regen_timer < 0.0:
                    ghost_regen_timer = 0.0
                if es_rest_eligible and es < max_es and es + (max_life if life > max_life else (life if life > 0.0 else 0.0)) < low_pool_thresh:
                    # Honest kite/pause to recharge ES to safe threshold (pays full delay + 2.2s travel time!)
                    stall_es = (es_recharge_delay if es_recharge_delay > 0.0 else 0.0) + 2.2
                    travel_t += stall_es
                    es_recharge_delay = 0.0
                    es += es_recharge_map_ps * sc_rec * 2.2
                    if es > es_cap:
                        es = es_cap
            if owed > 0.0:
                _pay_prevented(dt_step)
                if life <= 0.0 and not _handle_map_death("pack"):
                    break

        # 3. Rare monsters (variable randomized attack timings — NO hard 1.2s / 355k DPS cliff!)
        if not dead and not _map_used_native:
            rare_gap_denom = eff_num_packs if eff_num_packs > 1 else 1
            for _ in range(num_rares):
                r_hp = rare_hp_scaled * (0.85 + (1.25 - 0.85) * roll() if std_rng else rng_uniform(0.85, 1.25))
                eff_rare_dps = rare_dps
                if rare_sacrifice > 0.0 and rare_es_sac_div > 1.0 and es < rare_es_sac_thresh:
                    eff_rare_dps = eff_rare_dps / rare_es_sac_div
                    if eff_rare_dps < 1.0:
                        eff_rare_dps = 1.0
                _raw_r = r_hp / eff_rare_dps
                est_rare = (
                    _cold_clip(_raw_r, travel_t / rare_gap_denom, rare_clip_bonus, rare_clip_window, rare_clip_cycle_s)
                    if rare_clip_bonus > 0.0
                    else _raw_r
                )
                if rare_burn is not None:
                    est_rare = rare_burn.fresh_target(est_rare)
                if rare_fresh:
                    _r_scale = eff_rare_dps / rare_dps if rare_dps > 0.0 else 1.0
                    _rf_hit = rare_fresh_hit * _r_scale
                    _rf_burns = [b * _r_scale for b in rare_fresh_burns] if _r_scale != 1.0 else rare_fresh_burns
                    _hb = _hit_and_burn(0.35, rare_use_s, r_hp, _rf_hit, _rf_burns,
                                        rare_ailment_seconds, 1.0, 0.0, rare_crits)[0]
                    if _hb > est_rare:
                        est_rare = _hb
                if est_rare < 0.35:
                    est_rare = 0.35
                t_rare = est_rare
                mana_flask_used = 0.0
                if max_mana > 0.0 and rare_drain > 0.1:
                    need = rare_drain * est_rare
                    available = mana + rare_income * est_rare
                    if need > available and mana_flask_charges >= mf_cost:
                        mana_flask_charges -= mf_cost
                        mana_flask_used = mana_flask_total * mf.fraction(est_rare)
                        available += mana_flask_used
                    if need > available + 1e-6:
                        total_mana_starved += 1
                        _rthr = available / need
                        t_rare = est_rare / (0.28 if _rthr < 0.28 else _rthr)
                if rare_pays_es and max_es > 0.0 and rare_es_drain > 0.1:
                    es_need = rare_es_drain * est_rare
                    es_avail = es + (es_regen + es_leech) * sc_rec * est_rare
                    if es_need > es_avail + 1e-6:
                        es_short = es_need - es_avail
                        es_rech_rate = es_recharge_map_ps * sc_rec
                        if es_rech_rate > 1.0:
                            t_es = est_rare + es_delay_cfg + es_short / es_rech_rate
                        else:
                            _ethr = es_avail / es_need
                            t_es = est_rare / (0.28 if _ethr < 0.28 else _ethr)
                        if t_es > t_rare:
                            t_rare = t_es
                if t_rare > boss_timeout_s:
                    pack_t += _give_up()
                    break

                # Long fights can span several recharge delays. Apply recovery only
                # for elapsed time between swings, never after a lethal hit.
                net_mana = (rare_income - rare_drain) * est_rare / t_rare + mana_flask_used / t_rare
                life -= rare_upfront
                if life < 1.0:
                    life = 1.0
                _elps = rare_life_drain * est_rare - rare_upfront
                extra_life_ps = (_elps if _elps > 0.0 else 0.0) / t_rare
                attack_fraction = est_rare / t_rare
                pause_until = 0.0
                flask_left = 0.0
                elapsed = 0.0

                def _advance_rare(until: float) -> None:
                    nonlocal life, es, mana, elapsed, es_recharge_delay, conv_cd_map
                    nonlocal ghost_shrouds, ghost_shroud_timer, ton_timer_map
                    nonlocal life_flask_charges, flask_left, ghost_regen_timer, conv_active, conv_cd_pause_map
                    dt = until - elapsed
                    _pr = pause_until - elapsed
                    if _pr < 0.0:
                        _pr = 0.0
                    resting = dt if dt < _pr else _pr
                    attacking = dt - resting
                    elapsed = until
                    if rare_es_drain > 0.0 and attacking > 0.0 and max_es > 0.0:
                        es -= rare_es_drain * attacking * attack_fraction
                        if es < 0.0:
                            es = 0.0
                        if rare_pays_es and es_delay_cfg > es_recharge_delay:
                            es_recharge_delay = es_delay_cfg
                    _rs = dt - es_recharge_delay
                    recharge_s = _rs if _rs > 0.0 else 0.0
                    es_recharge_delay -= dt
                    if es_recharge_delay < 0.0:
                        es_recharge_delay = 0.0
                    _cd_d = dt - conv_cd_pause_map
                    if _cd_d > 0.0:
                        conv_cd_map -= _cd_d
                        if conv_cd_map < 0.0:
                            conv_cd_map = 0.0
                    conv_cd_pause_map -= dt
                    if conv_cd_pause_map < 0.0:
                        conv_cd_pause_map = 0.0
                    conv_active -= dt
                    if conv_active < 0.0:
                        conv_active = 0.0
                    if has_ghost_dance:
                        if ghost_shrouds < ghost_shroud_cap:
                            ghost_shroud_timer += dt
                            while ghost_shroud_timer >= ghost_shroud_interval:
                                ghost_shroud_timer -= ghost_shroud_interval
                                if ghost_shrouds < ghost_shroud_cap:
                                    ghost_shrouds += 1
                                    if ghost_shrouds >= ghost_shroud_cap and not ghost_timer_runs_at_cap:
                                        ghost_shroud_timer = 0.0
                                        break
                        elif ghost_timer_runs_at_cap:
                            ghost_shroud_timer += dt
                            while ghost_shroud_timer >= ghost_shroud_interval:
                                ghost_shroud_timer -= ghost_shroud_interval
                    if not chaos_immune:
                        life_gain = rare_life_income * attacking * attack_fraction
                        life_gain += life_recharge_map_ps * recharge_s
                        inst_gain = 0.0
                        if not stats_no_life_flask:
                            life_gain += passive_life_regen * dt
                            if has_time_of_need:
                                ton_timer_map += dt
                                while ton_timer_map >= 8.1:
                                    ton_timer_map -= 8.1
                                    life_gain += 628.0
                            if life < max_life_65 and life_flask_charges >= lf_cost and flask_left <= 0.0:
                                life_flask_charges -= lf_cost
                                flask_left = lf_duration
                                inst_gain += life_flask_total * lf_instant
                            _fl = dt if dt < flask_left else flask_left
                            life_gain += life_flask_total * (1 - lf_instant) * _fl / lf_duration
                            flask_left -= dt
                            if flask_left < 0.0:
                                flask_left = 0.0
                        life = _recover_life(rare_source, life, max_life, inst_gain + life_gain * sc_rec - extra_life_ps * attacking,
                                             rare_life_leech_rate * attacking * attack_fraction * sc_rec)
                        if life < 1.0:
                            life = 1.0
                        if life >= max_life and not lf_lasts:
                            flask_left = 0.0
                    if max_es > 0.0:
                        es_gain = es_regen * dt + rare_es_leech * attacking * attack_fraction
                        _gt = dt if dt < ghost_regen_timer else ghost_regen_timer
                        es_gain += stats_evasion_002 * _gt
                        ghost_regen_timer -= dt
                        if ghost_regen_timer < 0.0:
                            ghost_regen_timer = 0.0
                        es += (es_gain + es_recharge_map_ps * recharge_s) * sc_rec
                        if es > es_cap:
                            es = es_cap
                        if es >= es_cap:
                            conv_active = 0.0
                            if conv_early_end_resumes_cd_map:
                                conv_cd_pause_map = 0.0
                    if max_mana > 0.0:
                        mana += net_mana * attacking + rare_mana_regen * resting
                        if mana < 0.0:
                            mana = 0.0
                        elif mana > max_mana:
                            mana = max_mana
                    if owed > 0.0:
                        _pay_prevented(dt)

                shock_r = 1.20 if (sc_shock_p > 0.0 and roll() < sc_shock_p) else 1.0
                # Randomized first-attack timing (fast attacks possible even vs high-DPS builds!)
                cc_rare_eff = 0.0 if roll() < 0.22 else cc_rare_frac
                first_atk_t = ((0.24 + (1.28 - 0.24) * roll() if std_rng else rng_uniform(0.24, 1.28)) + rare_range_buffer * 0.55) / sc_mspd
                atk_t = first_atk_t
                swing_idx = 0
                while atk_t < t_rare and not dead:
                    _advance_rare(atk_t)
                    if life <= 0.0 and not _handle_map_death("rare"):
                        break
                    # CC can suppress a rare swing after first hit lands
                    if atk_t > rare_first_hit and cc_rare_eff > 0.0 and roll() < cc_rare_eff:
                        atk_t += (1.20 + (1.75 - 1.20) * roll() if std_rng else rng_uniform(1.20, 1.75)) / sc_mspd
                        swing_idx += 1
                        continue
                    rroll = roll()
                    is_p = rroll < 0.45
                    is_e = 0.45 <= rroll < 0.85
                    is_c = rroll >= 0.85
                    # Heavy burst roll (28% on first fast swing, 50% on prolonged fights)
                    is_heavy = roll() < (0.28 if swing_idx == 0 else 0.50)
                    if (swing_idx > 0 and is_heavy and rare_dodge > 0 and atk_t >= pause_until
                            and roll() < rare_dodge):
                        # Dodging costs time. The rare keeps attacking during
                        # that interval, and the player cannot leech through it.
                        pause_until = atk_t + rare_pause
                        t_rare += rare_pause
                        atk_t += (1.15 + (1.75 - 1.15) * roll() if std_rng else rng_uniform(1.15, 1.75)) / sc_mspd
                        swing_idx += 1
                        continue
                    hit_scale = (1.0 if is_heavy else 0.4) * (1.20 if is_e else (0.68 if is_c else 1.0))
                    raw_r = rare_burst_hit * hit_scale * rare_inc_dmg_mult * sc_mdmg * (0.82 + (1.18 - 0.82) * roll() if std_rng else rng_uniform(0.82, 1.18))
                    h_clock = travel_t + pack_t + atk_t
                    es, mana, life, ghost_shrouds, es_recharge_delay = _apply_discrete_hit(
                        raw_r, is_p, is_e, is_c, es, mana, life, ghost_shrouds, es_recharge_delay, shock_r, h_clock
                    )
                    if life <= 0.0:
                        if not _handle_map_death("rare"):
                            break
                    elif conv_active > 0.0:
                        es_recharge_delay = 0.0
                    elif (conv is not None and conv_cd_map <= 0 and es < max_es_45
                          and es_recharge_map_ps > 0 and mana >= conv.mana_cost and atk_t >= pause_until):
                        mana -= conv.mana_cost
                        cast_seconds = 1.0 / conv.cast_rate
                        pause_until = atk_t + cast_seconds
                        t_rare += cast_seconds
                        _advance_rare(pause_until)
                        if life <= 0.0:
                            if not _handle_map_death("rare"):
                                break
                        else:
                            conv_cd_map = conv.cooldown
                            conv_active = conv.duration if es < max_es else 0.0
                            conv_cd_pause_map = conv.duration if (es < max_es or not conv_early_end_resumes_cd_map) else 0.0
                            es_recharge_delay = 0.0
                    atk_t += (1.15 + (1.75 - 1.15) * roll() if std_rng else rng_uniform(1.15, 1.75)) / sc_mspd
                    swing_idx += 1
                if dead:
                    pack_t += elapsed
                    break
                _advance_rare(t_rare)
                pack_t += t_rare
                if life <= 0.0 and not _handle_map_death("rare"):
                    break
                travel_t += step_travel
                _rwr = step_travel - es_recharge_delay
                rech_win_r = _rwr if _rwr > 0.0 else 0.0
                es_recharge_delay -= step_travel
                if es_recharge_delay < 0.0:
                    es_recharge_delay = 0.0
                _cdr = step_travel - conv_cd_pause_map
                if _cdr > 0.0:
                    conv_cd_map -= _cdr
                    if conv_cd_map < 0.0:
                        conv_cd_map = 0.0
                conv_cd_pause_map -= step_travel
                if conv_cd_pause_map < 0.0:
                    conv_cd_pause_map = 0.0
                conv_active -= step_travel
                if conv_active < 0.0:
                    conv_active = 0.0
                if has_ghost_dance:
                    if ghost_shrouds < ghost_shroud_cap:
                        ghost_shroud_timer += step_travel
                        while ghost_shroud_timer >= ghost_shroud_interval:
                            ghost_shroud_timer -= ghost_shroud_interval
                            if ghost_shrouds < ghost_shroud_cap:
                                ghost_shrouds += 1
                                if ghost_shrouds >= ghost_shroud_cap and not ghost_timer_runs_at_cap:
                                    ghost_shroud_timer = 0.0
                                    break
                    elif ghost_timer_runs_at_cap:
                        ghost_shroud_timer += step_travel
                        while ghost_shroud_timer >= ghost_shroud_interval:
                            ghost_shroud_timer -= ghost_shroud_interval
                if not chaos_immune:
                    life_gain = life_recharge_map_ps * rech_win_r + (rare_leech.after("life", step_travel) if rare_leech_runs else 0.0)
                    inst_r = 0.0
                    if not stats_no_life_flask:
                        life_gain += passive_life_regen * step_travel + rare_life_on_kill
                        _rl_inc = lf_gain * FLASK_CHARGES["rare"] * flask_mult
                        if not flask_carry_fractions_map:
                            _rl_inc = math.floor(_rl_inc)
                        life_flask_charges += _rl_inc
                        if life_flask_charges > lf_capacity:
                            life_flask_charges = lf_capacity
                        if life < max_life_65 and life_flask_charges >= lf_cost and flask_left <= 0.0:
                            life_flask_charges -= lf_cost
                            flask_left = lf_duration
                            inst_r += life_flask_total * lf_instant
                        _fl = step_travel if step_travel < flask_left else flask_left
                        life_gain += life_flask_total * (1 - lf_instant) * _fl / lf_duration
                    _hi = max_life if max_life > life else life
                    life += inst_r + life_gain * sc_rec
                    if life > _hi:
                        life = _hi
                if max_es > 0.0:
                    es_gain = es_regen * step_travel + rare_es_on_kill + (rare_leech.after("es", step_travel) if rare_leech_runs else 0.0)
                    _gt = step_travel if step_travel < ghost_regen_timer else ghost_regen_timer
                    es_gain += stats_evasion_002 * _gt
                    ghost_regen_timer -= step_travel
                    if ghost_regen_timer < 0.0:
                        ghost_regen_timer = 0.0
                    es += (es_gain + es_recharge_map_ps * rech_win_r) * sc_rec
                    if es > es_cap:
                        es = es_cap
                    if es >= es_cap:
                        conv_active = 0.0
                        if conv_early_end_resumes_cd_map:
                            conv_cd_pause_map = 0.0
                    if es_rest_eligible and es < max_es and es + (max_life if life > max_life else (life if life > 0.0 else 0.0)) < low_pool_thresh:
                        stall_rare_es = (es_recharge_delay if es_recharge_delay > 0.0 else 0.0) + 2.2
                        travel_t += stall_rare_es
                        es_recharge_delay = 0.0
                        es += es_recharge_map_ps * sc_rec * 2.2
                        if es > es_cap:
                            es = es_cap
                if owed > 0.0:
                    _pay_prevented(step_travel)
                    if life <= 0.0 and not _handle_map_death("rare"):
                        break
                if uses_mana:
                    _rm_inc = mf_gain * FLASK_CHARGES["rare"] * flask_mult
                    if not flask_carry_fractions_map:
                        _rm_inc = math.floor(_rm_inc)
                    mana_flask_charges += _rm_inc
                    if mana_flask_charges > mf_capacity:
                        mana_flask_charges = mf_capacity
                    mana_gain = (mana_regen * step_travel + rare_mana_on_kill
                                 + (rare_leech.after("mana", step_travel) if rare_leech_runs else 0.0))
                    mana += mana_gain
                    if mana > max_mana:
                        mana = max_mana

        # 4. Map Boss encounter with CONTINUOUS carried-over resources & remaining unified portal budget!
        boss_t = 0.0
        if not dead:
            carried_state = {
                "life": life,
                "es": es,
                "mana": mana,
                "life_flask_charges": life_flask_charges,
                "mana_flask_charges": mana_flask_charges,
                "es_recharge_delay": es_recharge_delay,
                "ghost_shrouds": float(ghost_shrouds),
                "conv_cd": conv_cd_map,
                "ghost_shroud_timer": ghost_shroud_timer,
                "ghost_regen_timer": ghost_regen_timer,
                "conv_uninterruptible": conv_active,
                "ton_timer": ton_timer_map,
            }
            if can_use_boss_prep:
                bkey = (
                    id(boss_stats_eff), id(main_gem), combo_rotation_mult, ps,
                    id(conv), id(main_geometry), id(partner_geometry), id(group_witnesses),
                )
                bprep = setup.boss_prepared.get(bkey)
                if bprep is None:
                    bprep = _PreparedBossSetup(
                        boss_stats_eff, main_gem, combo_rotation_mult, ps, False,
                        "competent", conv, main_geometry, partner_geometry,
                        group_witnesses=group_witnesses,
                    )
                    setup.boss_prepared[bkey] = bprep
                b_rep = simulate_boss_encounter(
                    boss_stats_eff, boss_profile, runs=1, seed=seed + run_idx * 31,
                    main_gem=main_gem, combo_rotation_mult=combo_rotation_mult,
                    playstyle=ps,
                    initial_state=carried_state,
                    _convalescence_probe=conv,
                    extra_portals_override=map_portals_left,
                    recovery_mult=sc_rec,
                    damage_mult=boss_damage,
                    monster_speed_mult=sc_mspd,
                    cooldown_mult=map_cd_mult,
                    main_geometry=main_geometry,
                    partner_geometry=partner_geometry,
                    group_witnesses=group_witnesses,
                    _prepared=bprep,
                    _native_ok=_native_avail,
                )
            else:
                b_rep = simulate_boss_encounter(
                    boss_stats_eff, boss_profile, runs=1, seed=seed + run_idx * 31,
                    main_gem=main_gem, combo_rotation_mult=combo_rotation_mult,
                    playstyle=ps,
                    initial_state=carried_state,
                    _convalescence_probe=conv,
                    extra_portals_override=map_portals_left,
                    recovery_mult=sc_rec,
                    damage_mult=boss_damage,
                    monster_speed_mult=sc_mspd,
                    cooldown_mult=map_cd_mult,
                    main_geometry=main_geometry,
                    partner_geometry=partner_geometry,
                    group_witnesses=group_witnesses,
                )
            boss_t = b_rep.elapsed_combat_seconds
            boss_died = (
                (getattr(b_rep, "one_shot_deaths", 0) + getattr(b_rep, "attrition_deaths", 0)) > 0
                or getattr(b_rep, "survival_rate", b_rep.deathless_rate) < 1.0
            )
            if not had_death:
                if boss_died:
                    first_failures["boss_death"] += 1
                elif not b_rep.kill_rate:
                    first_failures["boss_timeout"] += 1
            if boss_died:
                had_death = True
                dead = True
            if b_rep.kill_rate > 0.0:
                completions += 1

        if not dead and not had_death:
            survivals += 1

        raw_run_elapsed = travel_t + pack_t + boss_t + portal_penalty_t
        total_raw_elapsed += raw_run_elapsed
        if dead:
            boss_t += boss_timeout_s
        run_total = travel_t + pack_t + boss_t + portal_penalty_t
        total_time += run_total
        total_pack_time += pack_t
        total_travel_time += travel_t
        total_boss_time += boss_t

        if stop_on_death and had_death:
            break

    denom = completed_runs if completed_runs > 1 else 1
    avg_clear = total_time / denom
    completion_rate = completions / denom
    deathless_rate = survivals / denom
    maps_per_hour = (3600.0 / (avg_clear if avg_clear > 30.0 else 30.0)) * (0.25 + 0.75 * completion_rate)
    raw_completed_mph = (completions / (total_raw_elapsed / 3600.0)) if total_raw_elapsed > 0.0 else 0.0
    xp_eff = _lv95_xp_efficiency(deathless_rate)

    # 0..100 Map Score: speed + XP-safe deathless reliability
    speed_score = min(65.0, 2.2 * min(22.0, maps_per_hour) + 1.1 * max(0.0, maps_per_hour - 22.0))
    if ps == "hardcore":
        reliability_score = 10.0 * completion_rate + 25.0 * deathless_rate
    else:
        # Softcore rewards both completion speed and Lv 95 XP-safe deathless mapping!
        reliability_score = 13.0 * completion_rate + 14.0 * deathless_rate + 8.0 * xp_eff
    map_score = round(min(100.0, speed_score + reliability_score), 2)

    return MapSimReport(
        map_name=scenario.label if scenario is not None else mp.name,
        runs=completed_runs,
        completion_rate=round(completion_rate, 3),
        survival_rate=round(deathless_rate, 3),
        avg_clear_seconds=round(avg_clear, 1),
        maps_per_hour=round(maps_per_hour, 1),
        pack_clear_seconds=round(total_pack_time / denom, 1),
        travel_seconds=round(total_travel_time / denom, 1),
        boss_seconds=round(total_boss_time / denom, 1),
        coverage_factor=round(coverage, 2),
        map_score=map_score,
        completed_maps_per_elapsed_hour=round(raw_completed_mph, 2),
        mana_starved_contacts=total_mana_starved,
        deathless_rate=round(deathless_rate, 3),
        xp_efficiency_factor=xp_eff,
        all_hc_scenarios_passed=(deathless_rate >= 1.0),
        first_failure_counts=first_failures,
        elapsed_seconds=total_raw_elapsed,
        selected_pack_mode=selected_pack_mode,
        selected_pack_skill=selected_pack_skill,
    )


_DEFAULT_SIMULATE_MAP_RUN = simulate_map_run


def _select_pack_options_for_suite(
    valid: list[PackClearOption],
    wl: sim_native.StaticMapSuiteWorkload,
    dist: float,
    ps: str,
    setup: _PackSetup,
) -> tuple[list[PackClearOption], list[int] | None]:
    """Select the exact best `PackClearOption` per job in a suite with invariant hoisting + memoization."""
    if len(valid) == 1:
        return [valid[0]], None

    risk_w = 0.45 if ps == "hardcore" else 0.18
    _bs = float(_constants().get("baseMoveSpeed", 3.7))
    base_speed = _bs if _bs > 1.0 else 1.0

    # Precompute option-level invariants once (same order as `_select_best_pack_clear_option`).
    opt_preps = []
    for opt in valid:
        st = opt.stats
        prepared = setup.options.get(id(opt))
        if prepared is None:
            prepared = _prepare_clear_option(opt)
            setup.options[id(opt)] = prepared
        (cov, dps, curse_f, min_s, exp, use_s, fresh, used, sg,
         crits, only_runs, ele, tot, unres_mana, uses_mana, m_drain_ps, m_income, first_hit) = prepared
        if opt.mode != "partner":
            _ms = st.move_speed_mod if st.move_speed_mod > 0.6 else 0.6
            _mv = base_speed * _ms
            _cd = _cooldown_clear_seconds(opt.gem, st, dist / (_mv if _mv > 2.0 else 2.0))
            if _cd > min_s:
                min_s = _cd
        opt_preps.append((
            opt, st, cov, dps, curse_f, min_s,
            exp["range_buffer_s"], exp["init_cov_frac"], exp["cc_pack_frac"],
            use_s, fresh, used, crits, only_runs, ele, tot,
            unres_mana, uses_mana, m_drain_ps, m_income, first_hit,
        ))

    memo: dict[tuple[float, int, float, float, float], PackClearOption] = {}
    chosen_map: dict[int, int] = {}
    chosen_list: list[PackClearOption] = []
    opt_indices: list[int] = []

    for inp in wl.select_inputs:
        best_opt = memo.get(inp)
        if best_opt is None:
            mob_hp, mobs, sc_extra_res, sc_range_comp, sc_mspd = inp
            pack_hp = mob_hp * mobs
            best_cost = math.inf
            for (opt, st, cov, dps, curse_f, min_s,
                 range_buf_base, init_cov_frac, cc_pack_frac,
                 use_s, fresh, used, crits, only_runs, ele, tot,
                 unres_mana, uses_mana, m_drain_ps, m_income, first_hit) in opt_preps:
                eff_dps = dps
                if sc_extra_res > 0.0 and tot > 1.0:
                    _jm = 1.0 - (30.0 + sc_extra_res) / 100.0
                    juiced_m = 0.25 if _jm < 0.25 else _jm
                    _rm = 1.0 - ele / tot * (1.0 - juiced_m / 0.70)
                    eff_dps *= 0.25 if _rm < 0.25 else _rm
                _epd = eff_dps * curse_f * (mobs if mobs < cov else cov)
                eff_pack_dps = _epd if _epd > 1.0 else 1.0

                _raw_cl = pack_hp / eff_pack_dps
                est_clear = min_s if min_s > _raw_cl else _raw_cl
                attack_s = None
                if use_s and fresh:
                    rate = eff_dps * curse_f
                    scale = rate / used
                    est_clear, attack_s = _hit_and_burn(
                        min_s, use_s, mob_hp, rate * use_s * fresh[0],
                        [scale * share for share in fresh[1]], st.ailment_seconds,
                        mobs / cov, est_clear * fresh[0], crits, _native_ok=True,
                    )
                elif use_s:
                    _w = _whole_uses(min_s, use_s, mob_hp, eff_dps * curse_f * use_s, mobs / cov, only_runs, crits)
                    if _w > est_clear:
                        est_clear = _w
                uses = 0
                if st.use_setup_seconds:
                    attack_s = attack_s or est_clear
                    uses = _uses_on_pack(attack_s, min_s, st)
                    est_clear += uses * st.use_setup_seconds

                if uses_mana:
                    m_need = uses * st.mana_cost if uses else m_drain_ps * (attack_s or est_clear)
                    m_avail = unres_mana * 0.5 + m_income * est_clear
                    if m_need > m_avail + 1e-6:
                        _thr = m_avail / (m_need if m_need > 1e-6 else 1e-6)
                        est_clear = est_clear / (0.28 if _thr < 0.28 else _thr)

                range_buf = range_buf_base * sc_range_comp / sc_mspd
                neutralize = first_hit + (1.0 - init_cov_frac) * 0.45 * est_clear
                _m1 = (est_clear if est_clear < neutralize else neutralize) - range_buf
                _cl = neutralize if neutralize > range_buf else range_buf
                _m2 = est_clear - _cl
                melee_w = (_m1 if _m1 > 0.0 else 0.0) + (_m2 if _m2 > 0.0 else 0.0) * (1.0 - cc_pack_frac * 0.86)
                _r1 = neutralize * 0.75
                if est_clear < _r1:
                    _r1 = est_clear
                _r2 = est_clear - neutralize
                ranged_w = (_r1 if _r1 > 0.0 else 0.0) + (_r2 if _r2 > 0.0 else 0.0) * (1.0 - cc_pack_frac * 0.73)
                exp_hits = _pack_attacks(mobs, melee_w, ranged_w) * sc_mspd * _attackers_left(
                    first_hit, est_clear, mobs / cov)
                cost = est_clear + risk_w * exp_hits
                if cost < best_cost:
                    best_cost = cost
                    best_opt = opt
            memo[inp] = best_opt  # type: ignore[assignment]
        oid = id(best_opt)
        idx = chosen_map.get(oid)
        if idx is None:
            idx = len(chosen_list)
            chosen_map[oid] = idx
            chosen_list.append(best_opt)  # type: ignore[arg-type]
        opt_indices.append(idx)

    return chosen_list, (None if len(chosen_list) == 1 else opt_indices)


def _run_map_suite_native_batch(
    stats: BuildStats,
    main_gem: GemInfo | None,
    profile: MapProfile | str,
    runs: int,
    seed: int,
    boss_stats: BuildStats | None,
    combo_rotation_mult: float,
    clear_gem: GemInfo | None,
    ps: str,
    rare_stats: BuildStats | None,
    stop_on_death: bool,
    required_maps: tuple[str, ...],
    main_geometry: Any | None,
    clear_geometry: Any | None,
    partner_geometry: Any | None,
    pack_clear_options: list[PackClearOption] | tuple[PackClearOption, ...] | None,
    alloc: list[tuple[MapScenario, int]],
    generated: bool,
    group_witnesses: Any | None = None,
) -> MapSimReport | None:
    """Execute the full `simulate_map_suite` in a single C `run_map_suite_c` call."""
    base_mp = MAP_PROFILES["waystone_t15"] if generated else (
        MAP_PROFILES[profile] if isinstance(profile, str) else profile
    )
    bp_base = base_mp.boss_profile
    if bp_base.script:
        return None

    if generated:
        wl = sim_native.get_static_waystone_workload(
            runs, alloc, base_mp, _map_device.workload, IRRADIATED_LIFE, id(T15_MAP_SCENARIOS),
        )
    else:
        wl = sim_native.build_explicit_suite_workload(alloc, base_mp)
    if wl is None or wl.n_jobs <= 0:
        return None

    # Verify seed arithmetic stays within int64.
    max_seed_span = (wl.n_jobs + 8) * 7 * 4099 + max(1, runs) * 31
    if seed < -0x7FFFFFFFFFFFFFFF + max_seed_span or seed > 0x7FFFFFFFFFFFFFFF - max_seed_span:
        return None

    setup = _PackSetup()
    chosen_list: list[PackClearOption | None]
    opt_indices: list[int] | None
    if pack_clear_options:
        valid = [
            opt for opt in pack_clear_options
            if opt is not None and opt.stats is not None
            and float(opt.stats.effective_dps or 0.0) > 1.0 and opt.eligible_for_clear()
        ]
        if not valid:
            chosen_list = [None]
            opt_indices = None
        else:
            sel_opts, opt_indices = _select_pack_options_for_suite(
                valid, wl, base_mp.distance_between_packs, ps, setup,
            )
            chosen_list = list(sel_opts)
    else:
        chosen_list = [None]
        opt_indices = None

    gc = _constants()
    boss_acc = _monster_accuracy(bp_base.enemy_level, bp_base.enemy_accuracy)
    boss_tpl_map: dict[tuple[Any, ...], int] = {}
    boss_templates: list[sim_native.BossSuiteTemplateC] = []
    option_templates: list[sim_native.MapOptionTemplateC] = []
    opt0_cov = 3.0
    opt0_mode = ""
    opt0_skill = ""

    for oidx, chosen_pack in enumerate(chosen_list):
        opt_stats = stats
        opt_clear_gem = clear_gem
        opt_combo_rot = combo_rotation_mult
        opt_pack_geom: Any | None = clear_geometry if clear_gem is not None else main_geometry
        opt_delay = 0.0
        opt_mode = "partner" if (clear_gem is not None and main_gem is not None and clear_gem.name != main_gem.name) else "main"
        if chosen_pack is not None:
            opt_stats = chosen_pack.stats
            opt_mode = chosen_pack.mode
            opt_pack_geom = chosen_pack.geometry
            opt_delay = max(0.0, float(chosen_pack.action_delay_s or 0.0))
            if chosen_pack.mode == "partner" and chosen_pack.gem is not None:
                opt_clear_gem = chosen_pack.gem
            elif chosen_pack.mode == "main":
                opt_clear_gem = None
            else:
                opt_clear_gem = None
                opt_combo_rot = chosen_pack.combo_rotation_mult
        opt_pack_gem = opt_clear_gem if opt_clear_gem is not None else main_gem
        if chosen_pack is None and _rotation_optimizer.requires_wall_shatter(opt_pack_gem, opt_pack_geom):
            return None

        option_key = id(chosen_pack)
        mprep = _PreparedMapOption(
            opt_stats, main_gem, opt_clear_gem, boss_stats, rare_stats, opt_combo_rot,
            opt_pack_gem, opt_pack_geom, opt_delay, opt_mode,
            None, chosen_pack, option_key, setup,
            bp_base.enemy_level, bp_base.enemy_accuracy,
        )
        if mprep.p_name_low == "ravenous swarm":
            return None

        if oidx == 0:
            opt0_cov = mprep.coverage
            opt0_mode = mprep.selected_pack_mode
            opt0_skill = mprep.selected_pack_skill

        tc_active = False
        if mprep.has_temp_chains_buff and mprep.base_tc_curse_up > 0.0:
            tc_ok = mprep.temp_chains_allowed
            if tc_ok is None:
                tc_ok = _official_credit.allowed("temporal_chains_slow", "share_packs") and (
                    (not mprep.tc_via_blasphemy)
                    or _official_credit.allowed("blasphemy_aura_exit", "ranged_uptime")
                )
                mprep.temp_chains_allowed = tc_ok
            tc_active = bool(tc_ok)

        # Construct only the rare bundle(s) actually reachable for this option.
        if rare_stats is None:
            needed_rares: tuple[bool, ...] = (False,)
        elif mprep.single_rare_fallback is None:
            needed_rares = (True,)
        else:
            seen_r: set[bool] = set()
            s_dps = mprep.single_rare_fallback.effective_dps
            r_dps = rare_stats.effective_dps
            rin_s = mprep.res_in_single
            rin_r = mprep.res_in_rare
            for j in range(wl.n_jobs):
                if opt_indices is not None and opt_indices[j] != oidx:
                    continue
                dev_d = wl.device_dicts[j]
                ex_r = wl.extra_res_list[j]
                fb = s_dps * _calc_res_mult(rin_s, dev_d, ex_r)
                if fb < 1.0:
                    fb = 1.0
                r_sc = r_dps * _calc_res_mult(rin_r, dev_d, ex_r)
                seen_r.add(r_sc > fb)
                if len(seen_r) == 2:
                    break
            needed_rares = tuple(sorted(seen_r)) if seen_r else (True,)

        rbundles: dict[bool, _PreparedRareBundle] = {}
        for ur in needed_rares:
            rbundles[ur] = _PreparedRareBundle(
                mprep, ur, rare_stats, main_gem, opt_clear_gem, boss_stats, main_geometry,
            )

        next_contact_base: list[float] = []
        if wl.unique_gl_pairs:
            for key in wl.unique_gl_pairs:
                frac = _next_pack_fraction(opt_pack_geom, *key)
                if chosen_pack and chosen_pack.mode == "combo" and chosen_pack.partner_hit_share:
                    frac += chosen_pack.partner_hit_share * (
                        _next_pack_fraction(chosen_pack.partner_geometry, *key) - frac
                    )
                next_contact_base.append(frac)

        init_shrouds = _opening_shrouds(mprep.has_ghost_dance, cap=mprep.ghost_shroud_cap)
        _conv_early_end_suite = bool(
            mprep.conv is not None
            and _official_credit.allowed(
                "convalescence_recharge_end", "cooldown_after_early_end",
                actor="Convalescence", source="sim",
            )
        )
        _flask_carry_suite = bool(
            _official_credit.allowed(
                "recovery_flask_charge_income", "fractions_and_reduced_gain",
                actor="Flask", action="kill_charges", source="sim",
            )
        )

        boss_stats_eff = boss_stats or opt_stats
        bkey = (
            id(boss_stats_eff), id(main_gem), opt_combo_rot, ps,
            id(mprep.conv), id(main_geometry), id(partner_geometry), id(group_witnesses),
            _conv_early_end_suite,
        )
        btpl_idx = boss_tpl_map.get(bkey)
        if btpl_idx is None:
            bprep = _PreparedBossSetup(
                boss_stats_eff, main_gem, opt_combo_rot, ps, False,
                "competent", mprep.conv, main_geometry, partner_geometry,
                group_witnesses=group_witnesses,
            )
            btpl = sim_native.pack_boss_suite_template(
                bprep,
                bp_base,
                boss_acc=boss_acc,
                gc=gc,
                opening_shrouds_default=init_shrouds,
                clips=bprep.clips,
                conv_early_end_resumes_cd=_conv_early_end_suite,
            )
            if btpl is None:
                return None
            btpl_idx = len(boss_templates)
            boss_tpl_map[bkey] = btpl_idx
            boss_templates.append(btpl)

        otpl = sim_native.pack_map_option_template(
            mprep,
            rbundles,
            next_contact_base,
            rare_stats=rare_stats,
            tc_active=tc_active,
            init_shrouds=init_shrouds,
            gc=gc,
            boss_tpl_idx=btpl_idx,
            conv_early_end_resumes_cd=_conv_early_end_suite,
            flask_carry_fractions=_flask_carry_suite,
        )
        if otpl is None:
            return None
        option_templates.append(otpl)

    req_mask = 1 << 5
    req_set = set(required_maps)
    for name in req_set:
        code = sim_native.PRESET_CODES.get(name)
        if code is not None:
            req_mask |= (1 << code)

    res = sim_native.run_map_suite_c(
        option_templates,
        boss_templates,
        wl,
        opt_indices,
        base_seed=seed,
        is_softcore=(ps == "softcore"),
        stop_on_death=stop_on_death,
        required_preset_mask=req_mask,
        _checked=True,
    )
    if res is None:
        return None
    out_jobs, n_completed = res

    per_scen: dict[str, dict[str, Any]] = {}
    all_hc_ok = True
    is_hc = ps == "hardcore"

    weights: list[float] = []
    w_comp_terms: list[float] = []
    w_death_terms: list[float] = []
    w_clear_terms: list[float] = []
    w_mph_terms: list[float] = []
    w_elap_terms: list[float] = []
    w_pack_terms: list[float] = []
    w_travel_terms: list[float] = []
    w_boss_terms: list[float] = []
    elapsed_terms: list[float] = []

    total_runs = 0
    tot_mana_starved = 0
    tot_fp = tot_fg = tot_fr = tot_fbd = tot_fbt = 0
    job_meta = wl.job_meta

    for j in range(n_completed):
        (c_runs, comps, survs, starved, fp, fg, fr, fbd, fbt, _pad,
         tot_t, pack_t, trav_t, boss_t, elap) = out_jobs[j]
        meta = job_meta[j]
        sc_id = meta[0]
        sc_label = meta[1]
        w = meta[2]

        if c_runs <= 1:
            denom = 1
            comp_f = 1.0 if comps else 0.0
            death_f = 1.0 if survs else 0.0
            comp_r = comp_f
            death_r = death_f
            avg_clear = tot_t
            xp_e = death_f
            elap_per_run = elap
            pack_r = round(pack_t, 1)
            travel_r = round(trav_t, 1)
            boss_r = round(boss_t, 1)
        else:
            denom = c_runs
            comp_f = comps / denom
            death_f = survs / denom
            comp_r = round(comp_f, 3)
            death_r = round(death_f, 3)
            avg_clear = tot_t / denom
            xp_e = _lv95_xp_efficiency(death_f)
            elap_per_run = elap / denom
            pack_r = round(pack_t / denom, 1)
            travel_r = round(trav_t / denom, 1)
            boss_r = round(boss_t / denom, 1)

        mph = (3600.0 / (avg_clear if avg_clear > 30.0 else 30.0)) * (0.25 + 0.75 * comp_f)
        sp_sc = 2.2 * (22.0 if mph > 22.0 else mph) + 1.1 * (mph - 22.0 if mph > 22.0 else 0.0)
        if sp_sc > 65.0:
            sp_sc = 65.0
        if is_hc:
            rel_sc = 10.0 * comp_f + 25.0 * death_f
        else:
            rel_sc = 13.0 * comp_f + 14.0 * death_f + 8.0 * xp_e
        ms_val = sp_sc + rel_sc
        m_score = round(100.0 if ms_val > 100.0 else ms_val, 2)

        avg_clear_r = round(avg_clear, 1)
        mph_r = round(mph, 1)

        tot_fp += fp
        tot_fg += fg
        tot_fr += fr
        tot_fbd += fbd
        tot_fbt += fbt
        total_runs += c_runs
        tot_mana_starved += starved

        weights.append(w)
        w_comp_terms.append(comp_r * w)
        w_death_terms.append(death_r * w)
        w_clear_terms.append(avg_clear_r * w)
        w_mph_terms.append(mph_r * w)
        w_elap_terms.append(elap_per_run * w)
        w_pack_terms.append(pack_r * w)
        w_travel_terms.append(travel_r * w)
        w_boss_terms.append(boss_r * w)
        elapsed_terms.append(elap)

        ff = {
            "pack": fp,
            "ground": fg,
            "rare": fr,
            "boss_death": fbd,
            "boss_timeout": fbt,
        }
        if generated:
            preset = meta[3]
            dang_hc = preset != "basic" and preset in req_set
            if dang_hc and death_r < 1.0:
                all_hc_ok = False
            per_scen[sc_id] = {
                "label": sc_label,
                "weight": w,
                "runs": c_runs,
                "completion_rate": comp_r,
                "deathless_rate": death_r,
                "maps_per_hour": mph_r,
                "map_score": m_score,
                "dangerous_for_hc": dang_hc,
                "hc_passed": death_r >= 1.0,
                "first_failure_counts": ff,
                "mana_starved_contacts": starved,
                "preset": preset,
                "mods": meta[4],
                "tablets": list(meta[5]),
                "affixes": list(meta[6]),
                "atlas": meta[7],
                "packs": meta[8],
                "rares": meta[9],
                "outcome": "deathless" if death_r == 1 else ("died" if fbt == 0 else "timeout"),
            }
        else:
            dang_hc = bool(meta[10])
            if dang_hc and death_r < 1.0:
                all_hc_ok = False
            per_scen[sc_id] = {
                "label": sc_label,
                "weight": w,
                "runs": c_runs,
                "completion_rate": comp_r,
                "deathless_rate": death_r,
                "maps_per_hour": mph_r,
                "map_score": m_score,
                "dangerous_for_hc": dang_hc,
                "hc_passed": death_r >= 1.0,
                "first_failure_counts": ff,
                "mana_starved_contacts": starved,
            }

    w_sum = sum(weights) or 1.0
    w_comp = sum(w_comp_terms) / w_sum
    w_deathless = sum(w_death_terms) / w_sum
    w_clear = sum(w_clear_terms) / w_sum
    w_mph = sum(w_mph_terms) / w_sum
    avg_elapsed = sum(w_elap_terms) / w_sum
    w_raw_mph = 3600.0 * w_comp / avg_elapsed if avg_elapsed else 0.0
    if generated:
        w_mph = w_raw_mph
    w_pack = sum(w_pack_terms) / w_sum
    w_travel = sum(w_travel_terms) / w_sum
    w_boss = sum(w_boss_terms) / w_sum
    w_cov = round(opt0_cov, 2) if n_completed > 0 else 3.0
    xp_eff = _lv95_xp_efficiency(w_deathless)

    speed_score = min(65.0, 2.2 * min(22.0, w_mph) + 1.1 * max(0.0, w_mph - 22.0))
    if is_hc:
        reliability_score = 10.0 * w_comp + 25.0 * w_deathless
        needed = map_rates(per_scen, required_maps)["deathless_rate"] if generated else w_deathless
        reliability_score = max(0.0, reliability_score - 15.0 * min(1.0, (1.0 - needed) / 0.03))
    else:
        reliability_score = 13.0 * w_comp + 14.0 * w_deathless + 8.0 * xp_eff
    map_score = round(min(100.0, speed_score + reliability_score), 2)

    return MapSimReport(
        map_name="T15 Waystone & Tablet Suite" if generated else "Juiced T15 Suite (7 Scenarios)",
        runs=total_runs,
        completion_rate=round(w_comp, 3),
        survival_rate=round(w_deathless, 3),
        avg_clear_seconds=round(w_clear, 1),
        maps_per_hour=round(w_mph, 1),
        pack_clear_seconds=round(w_pack, 1),
        travel_seconds=round(w_travel, 1),
        boss_seconds=round(w_boss, 1),
        coverage_factor=round(w_cov, 2),
        map_score=map_score,
        completed_maps_per_elapsed_hour=round(w_raw_mph, 2),
        elapsed_seconds=sum(elapsed_terms),
        mana_starved_contacts=tot_mana_starved,
        deathless_rate=round(w_deathless, 3),
        xp_efficiency_factor=xp_eff,
        per_scenario=per_scen,
        required_deathless_rate=map_rates(per_scen, required_maps)["deathless_rate"] if generated else None,
        all_hc_scenarios_passed=all_hc_ok,
        first_failure_counts={
            "pack": tot_fp,
            "ground": tot_fg,
            "rare": tot_fr,
            "boss_death": tot_fbd,
            "boss_timeout": tot_fbt,
        } if n_completed > 0 else {},
        selected_pack_mode=opt0_mode if n_completed > 0 else "",
        selected_pack_skill=opt0_skill if n_completed > 0 else "",
    )


@_snapshot_constants
def simulate_map_suite(
    stats: BuildStats,
    main_gem: GemInfo | None = None,
    profile: MapProfile | str = "waystone_t15_juiced",
    runs: int = 14,
    seed: int = 4242,
    boss_stats: BuildStats | None = None,
    combo_rotation_mult: float = 1.0,
    clear_gem: GemInfo | None = None,
    playstyle: str = "softcore",
    *,
    rare_stats: BuildStats | None = None,
    stop_on_death: bool = False,
    required_maps: tuple[str, ...] = ("basic", "standard", "juiced"),
    main_geometry: Any | None = None,
    clear_geometry: Any | None = None,
    partner_geometry: Any | None = None,
    pack_clear_options: list[PackClearOption] | tuple[PackClearOption, ...] | None = None,
    group_witnesses: Any | None = None,
) -> MapSimReport:
    """Use shared rolled workloads at endgame. Keep explicit test profiles literal.

    A hardcore run ends at the first death in a map the build must survive to qualify. Deaths in harder
    maps are results and do not end it.
    """
    ps = normalize_playstyle(playstyle)
    n_scen = len(T15_MAP_SCENARIOS)
    # Allocate runs proportional to scenario weights while giving every scenario >= 1 run when runs >= n_scen
    alloc: list[tuple[MapScenario, int]] = []
    if runs >= n_scen:
        raw_counts = [max(1, int(round(runs * sc.weight))) for sc in T15_MAP_SCENARIOS]
        diff = runs - sum(raw_counts)
        idx = 0
        while diff != 0:
            if diff > 0:
                raw_counts[idx % n_scen] += 1
                diff -= 1
            elif raw_counts[idx % n_scen] > 1:
                raw_counts[idx % n_scen] -= 1
                diff += 1
            idx += 1
        alloc = list(zip(T15_MAP_SCENARIOS, raw_counts))
    else:
        # Low-budget screening (e.g. 6 runs): sample scenarios by cumulative weight deterministically
        chosen_counts = [0] * n_scen
        for k in range(max(1, runs)):
            chosen_counts[k % n_scen] += 1
        alloc = [(sc, c) for sc, c in zip(T15_MAP_SCENARIOS, chosen_counts) if c > 0]

    per_scen: dict[str, dict[str, Any]] = {}
    reps: list[tuple[MapScenario, MapSimReport]] = []
    all_hc_ok = True
    generated = profile == "waystone_t15_juiced"
    native_ok = sim_native.is_available()
    use_default_map_run = simulate_map_run is _DEFAULT_SIMULATE_MAP_RUN
    if (
        native_ok
        and use_default_map_run
        and simulate_boss_encounter is _DEFAULT_SIMULATE_BOSS_ENCOUNTER
        and _apply_hit_damage is _DEFAULT_APPLY_HIT_DAMAGE
        and _fresh_boss is _DEFAULT_FRESH_BOSS
        and _prepare_mitigation is _DEFAULT_PREPARE_MITIGATION
        and _RunningLeech.after is _DEFAULT_RUNNING_LEECH_AFTER
        and _RunningLeech.share is _DEFAULT_RUNNING_LEECH_SHARE
        and random.Random is _DEFAULT_RANDOM
        and isinstance(seed, int)
        and not isinstance(seed, bool)
        and (not generated or _map_device.workload is _DEFAULT_MAP_WORKLOAD)
    ):
        batch_rep = _run_map_suite_native_batch(
            stats, main_gem, profile, runs, seed, boss_stats, combo_rotation_mult,
            clear_gem, ps, rare_stats, stop_on_death, required_maps,
            main_geometry, clear_geometry, partner_geometry, pack_clear_options,
            alloc, generated, group_witnesses=group_witnesses,
        )
        if batch_rep is not None:
            return batch_rep
    jobs = []
    workload_fn = _map_device.workload
    for idx, (sc, count) in enumerate(alloc):
        if generated:
            w_each = sc.weight / count
            for repeat in range(count):
                plan = workload_fn(idx, repeat)
                preset = plan["preset"]
                key = f"{preset}-{plan['seed']}"
                job = MapScenario(
                    key, f"T15 {preset} · {sc.route_area}", w_each, sc.route_area,
                    sc.pack_density_mult, sc.range_compression, sc.monster_speed_mult,
                    sc.monster_dmg_mult, sc.rare_hp_mult, sc.recovery_mult, sc.extra_ele_res,
                    sc.shock_ground_p, sc.ambush_p, sc.ground_hazard_p,
                    preset != "basic" and preset in required_maps,
                )
                jobs.append((plan["seed"], job, 1, plan))
        else:
            jobs.append((idx, sc, count, None))
    setup = _PackSetup()
    for s_idx, sc, sc_runs, plan in jobs:
        if use_default_map_run:
            rep = simulate_map_run(
                stats,
                rare_stats=rare_stats,
                main_gem=main_gem,
                profile=profile,
                runs=sc_runs,
                seed=seed + s_idx * 4099,
                boss_stats=boss_stats,
                combo_rotation_mult=combo_rotation_mult,
                clear_gem=clear_gem,
                playstyle=ps,
                scenario=sc,
                map_plan=plan,
                _setup=setup,
                _native_ok=native_ok,
                stop_on_death=stop_on_death,
                main_geometry=main_geometry,
                clear_geometry=clear_geometry,
                partner_geometry=partner_geometry,
                pack_clear_options=pack_clear_options,
                group_witnesses=group_witnesses,
            )
        else:
            rep = simulate_map_run(
                stats,
                rare_stats=rare_stats,
                main_gem=main_gem,
                profile=profile,
                runs=sc_runs,
                seed=seed + s_idx * 4099,
                boss_stats=boss_stats,
                combo_rotation_mult=combo_rotation_mult,
                clear_gem=clear_gem,
                playstyle=ps,
                scenario=sc,
                map_plan=plan,
                _setup=setup,
                stop_on_death=stop_on_death,
                main_geometry=main_geometry,
                clear_geometry=clear_geometry,
                partner_geometry=partner_geometry,
                pack_clear_options=pack_clear_options,
                group_witnesses=group_witnesses,
            )
        reps.append((sc, rep))
        if sc.dangerous_for_hc and rep.deathless_rate < 1.0:
            all_hc_ok = False
        per_scen[sc.id] = {
            "label": sc.label,
            "weight": sc.weight,
            "runs": rep.runs,
            "completion_rate": rep.completion_rate,
            "deathless_rate": rep.deathless_rate,
            "maps_per_hour": rep.maps_per_hour,
            "map_score": rep.map_score,
            "dangerous_for_hc": sc.dangerous_for_hc,
            "hc_passed": rep.deathless_rate >= 1.0,
            "first_failure_counts": rep.first_failure_counts,
            "mana_starved_contacts": rep.mana_starved_contacts,
        }
        if plan:
            per_scen[sc.id].update(
                preset=plan["preset"], mods=plan["labels"], tablets=[t["kind"] for t in plan["tablets"]],
                affixes=[r["id"] for r in plan["mods"] + plan["bonus"]],
                atlas=plan["atlas"], packs=len(plan["packs"]), rares=plan["rares"],
                outcome="deathless" if rep.deathless_rate == 1 else "died" if rep.first_failure_counts.get("boss_timeout", 0) == 0 else "timeout",
            )
        if stop_on_death and rep.deathless_rate < 1.0 and (plan is None or plan["preset"] in required_maps):
            break

    w_sum = sum(sc.weight for sc, _ in reps) or 1.0
    total_runs = sum(r.runs for _, r in reps)
    w_comp = sum(r.completion_rate * sc.weight for sc, r in reps) / w_sum
    w_deathless = sum(r.deathless_rate * sc.weight for sc, r in reps) / w_sum
    w_clear = sum(r.avg_clear_seconds * sc.weight for sc, r in reps) / w_sum
    w_mph = sum(r.maps_per_hour * sc.weight for sc, r in reps) / w_sum
    # Weight completions and elapsed seconds separately. A failed map still costs time.
    avg_elapsed = sum(r.elapsed_seconds / max(1, r.runs) * sc.weight for sc, r in reps) / w_sum
    w_raw_mph = 3600.0 * w_comp / avg_elapsed if avg_elapsed else 0.0
    if generated:
        # Failed maps cost elapsed time and yield no completion. Averaging
        # per-run rates would reward a quick death over a slow clear.
        w_mph = w_raw_mph
    w_pack = sum(r.pack_clear_seconds * sc.weight for sc, r in reps) / w_sum
    w_travel = sum(r.travel_seconds * sc.weight for sc, r in reps) / w_sum
    w_boss = sum(r.boss_seconds * sc.weight for sc, r in reps) / w_sum
    w_cov = reps[0][1].coverage_factor if reps else 3.0
    tot_mana_starved = sum(r.mana_starved_contacts for _, r in reps)
    xp_eff = _lv95_xp_efficiency(w_deathless)

    speed_score = min(65.0, 2.2 * min(22.0, w_mph) + 1.1 * max(0.0, w_mph - 22.0))
    if ps == "hardcore":
        reliability_score = 10.0 * w_comp + 25.0 * w_deathless
        needed = map_rates(per_scen, required_maps)["deathless_rate"] if generated else w_deathless
        reliability_score = max(0.0, reliability_score - 15.0 * min(1.0, (1.0 - needed) / 0.03))
    else:
        reliability_score = 13.0 * w_comp + 14.0 * w_deathless + 8.0 * xp_eff
    map_score = round(min(100.0, speed_score + reliability_score), 2)

    return MapSimReport(
        map_name="T15 Waystone & Tablet Suite" if generated else "Juiced T15 Suite (7 Scenarios)",
        runs=total_runs,
        completion_rate=round(w_comp, 3),
        survival_rate=round(w_deathless, 3),
        avg_clear_seconds=round(w_clear, 1),
        maps_per_hour=round(w_mph, 1),
        pack_clear_seconds=round(w_pack, 1),
        travel_seconds=round(w_travel, 1),
        boss_seconds=round(w_boss, 1),
        coverage_factor=round(w_cov, 2),
        map_score=map_score,
        completed_maps_per_elapsed_hour=round(w_raw_mph, 2),
        elapsed_seconds=sum(r.elapsed_seconds for _, r in reps),
        mana_starved_contacts=tot_mana_starved,
        deathless_rate=round(w_deathless, 3),
        xp_efficiency_factor=xp_eff,
        per_scenario=per_scen,
        required_deathless_rate=map_rates(per_scen, required_maps)["deathless_rate"] if generated else None,
        all_hc_scenarios_passed=all_hc_ok,
        first_failure_counts={
            cause: sum(r.first_failure_counts.get(cause, 0) for _, r in reps)
            for cause in reps[0][1].first_failure_counts
        } if reps else {},
        selected_pack_mode=reps[0][1].selected_pack_mode if reps else "",
        selected_pack_skill=reps[0][1].selected_pack_skill if reps else "",
    )


TIER_SIM_BENCHMARKS: dict[str, tuple[str, str]] = {
    "ssf": ("map_boss_t10", "waystone_t10"),
    "super_budget": ("map_boss_t10", "waystone_t10"),
    "starter": ("map_boss_t10", "waystone_t10"),
    "league_start": ("map_boss_t10", "waystone_t10"),
    "mid": ("pinnacle_boss", "waystone_t15_juiced"),
    "mid_game": ("pinnacle_boss", "waystone_t15_juiced"),
    "endgame": ("pinnacle_boss", "waystone_t15_juiced"),
    "endgame_ssf": ("pinnacle_boss", "waystone_t15_juiced"),
}


@_snapshot_constants
def simulate_build_suite(
    evaluation: EvaluationResult,
    main_gem: GemInfo | None = None,
    boss_runs: int = 10,
    map_runs: int = 6,
    seed: int = 2026,
    map_evaluation: EvaluationResult | None = None,
    combo_rotation_mult: float = 1.0,
    clear_gem: GemInfo | None = None,
    playstyle: str = "softcore",
    tier_name: str = "endgame",
    *,
    rare_stats: BuildStats | None = None,
    interleaved_maps: bool = False,
    interleaved_route: dict[str, Any] | str | None = None,
    pob_evade_enemy_level: int | None = None,
    execution_profile: str = "competent",
    stop_on_death: bool = False,
    main_geometry: Any | None = None,
    clear_geometry: Any | None = None,
    partner_geometry: Any | None = None,
    pack_clear_options: list[PackClearOption] | tuple[PackClearOption, ...] | None = None,
) -> SimSuiteReport:
    """Run tier-matched Boss (Weapon Set 1) & Waystone Map (Weapon Set 2 / Clear Skill if present) simulations."""
    ps = normalize_playstyle(playstyle)
    tkey = str(tier_name or "endgame").lower()
    boss_prof_key, map_prof_key = TIER_SIM_BENCHMARKS.get(tkey, ("pinnacle_boss", "waystone_t15_juiced"))
    boss_s, combo_rotation_mult = _with_burn(evaluation, main_gem, combo_rotation_mult)
    map_s = map_evaluation.stats if (map_evaluation and map_evaluation.ok) else boss_s
    boss_s, combo_rotation_mult = _rotation_optimizer.with_all_parts(
        boss_s, main_gem, getattr(evaluation, "group_witnesses", None), combo_rotation_mult)
    is_blood_mage = (getattr(evaluation, "ascendancy_name", "") or "").strip().lower() == "blood mage"
    minimum = QUALIFYING_MINIMUM.get(tkey)
    use_multi_suite = minimum is not None and (not interleaved_maps) and (interleaved_route is None)

    if rare_stats is None and map_evaluation is not None and map_evaluation.ok:
        rare_stats = _rotation_optimizer.rare_rotation_stats(boss_s, main_gem, combo_rotation_mult)
    if use_multi_suite:
        pinnacle = simulate_pinnacle_suite(
            boss_s, runs=boss_runs, seed=seed, main_gem=main_gem,
            combo_rotation_mult=combo_rotation_mult, playstyle=ps,
            has_life_remnants=is_blood_mage,
            execution_profile=execution_profile,
            stop_on_death=stop_on_death, minimum_rungs=minimum.rungs,
            main_geometry=main_geometry,
            partner_geometry=partner_geometry,
            group_witnesses=getattr(evaluation, "group_witnesses", None),
        )
        t15_map = simulate_map_suite(
            map_s, main_gem=main_gem, profile=map_prof_key, runs=map_runs, required_maps=minimum.maps,
            rare_stats=rare_stats,
            seed=seed + 101, boss_stats=boss_s, combo_rotation_mult=combo_rotation_mult,
            clear_gem=clear_gem, playstyle=ps,
            stop_on_death=stop_on_death,
            main_geometry=main_geometry,
            clear_geometry=clear_geometry,
            partner_geometry=partner_geometry,
            pack_clear_options=pack_clear_options,
            group_witnesses=getattr(evaluation, "group_witnesses", None),
        )
    else:
        pinnacle = simulate_boss_encounter(
            boss_s, boss_prof_key, runs=boss_runs, seed=seed, main_gem=main_gem,
            combo_rotation_mult=combo_rotation_mult, playstyle=ps,
            has_life_remnants=is_blood_mage,
            execution_profile=execution_profile,
            stop_on_death=stop_on_death,
            main_geometry=main_geometry,
            partner_geometry=partner_geometry,
            group_witnesses=getattr(evaluation, "group_witnesses", None),
        )
        t15_map = simulate_map_run(
            map_s, main_gem=main_gem, profile=map_prof_key, runs=map_runs,
            rare_stats=rare_stats,
            seed=seed + 101, boss_stats=boss_s, combo_rotation_mult=combo_rotation_mult,
            clear_gem=clear_gem, playstyle=ps,
            interleaved=interleaved_maps,
            interleaved_route=interleaved_route,
            pob_evade_enemy_level=pob_evade_enemy_level,
            stop_on_death=stop_on_death,
            main_geometry=main_geometry,
            clear_geometry=clear_geometry,
            partner_geometry=partner_geometry,
            pack_clear_options=pack_clear_options,
            group_witnesses=getattr(evaluation, "group_witnesses", None),
        )

    hc_stress = run_deterministic_hc_stress_test(boss_s, main_gem=main_gem, tier_name=tkey)

    # 6 explicit component scores (0..100 each)
    map_clear_eff = min(100.0, 3.0 * min(22.0, t15_map.maps_per_hour) + 1.9 * max(0.0, t15_map.maps_per_hour - 22.0)) * (0.20 + 0.80 * t15_map.completion_rate)
    ttk_decay = 26.0 if ps == "softcore" else 40.0
    boss_kill_eff = (
        100.0 * pinnacle.kill_efficiency if pinnacle.kill_efficiency is not None
        else min(100.0, 100.0 * math.exp(-pinnacle.kill_ttk_seconds / ttk_decay) * (0.15 + 0.85 * pinnacle.kill_rate))
    )
    # Mapping survivability: Lv 95 XP-safe curve in SC; strict zero-death + per-scenario pass in HC
    # Qualification allows hardcore no death at all. The score reaches the full penalty at 3% deaths instead, or one
    # unlucky map in 280 would move a build by 28 points and the search would follow luck.
    needed = t15_map.required_deathless_rate if t15_map.required_deathless_rate is not None else t15_map.deathless_rate
    hc_map_shortfall = min(1.0, (1.0 - needed) / 0.03)
    if ps == "hardcore":
        map_surv_score = 100.0 * t15_map.deathless_rate * (1.0 - 0.4 * hc_map_shortfall)
        boss_surv_score = 0.55 * (100.0 * pinnacle.deathless_rate) + 0.45 * hc_stress.margin_score
    else:
        map_surv_score = 55.0 * t15_map.deathless_rate + 45.0 * t15_map.xp_efficiency_factor
        boss_surv_score = 55.0 * pinnacle.first_attempt_rate + 45.0 * pinnacle.kill_rate

    # Recovery & sustain stability (mana uptime + low map mana-starvation + real recovery margin)
    starve_rate = min(1.0, float(t15_map.mana_starved_contacts) / max(1.0, float(t15_map.runs) * 30.0))
    sustain_score = max(0.0, min(100.0, 70.0 * pinnacle.mana_uptime + 30.0 * (1.0 - starve_rate)))

    # Mobility & QoL (move speed, coverage, zero-button curse automation)
    buffs_low = delivery_buffs(map_s)
    ms_qol = min(50.0, max(0.0, (float(map_s.move_speed_mod or 1.0) - 0.90) * 90.0))
    cov_qol = min(40.0, max(0.0, (t15_map.coverage_factor - 1.5) * 6.0))
    auto_qol = 10.0 if (_has_credited_blasphemy_qol(map_s, buffs_low) or "hand of chayula" in buffs_low) else 5.0
    qol_sim_score = min(100.0, ms_qol + cov_qol + auto_qol)

    # Separate role ratings (always preserved so great mappers / bossers / tanks stay visible!)
    bosser_sim = pinnacle.boss_score
    mapper_sim = t15_map.map_score
    tank_sim = round(
        0.35 * (100.0 * pinnacle.deathless_rate)
        + 0.30 * (100.0 * t15_map.deathless_rate)
        + 0.35 * hc_stress.margin_score,
        2,
    )

    if ps == "hardcore":
        hc_base = (
            0.15 * map_clear_eff
            + 0.15 * boss_kill_eff
            + 0.25 * map_surv_score
            + 0.25 * boss_surv_score
            + 0.10 * sustain_score
            + 0.10 * qol_sim_score
        )
        hc_pen = (
            (22.0 if not hc_stress.passed else 0.0)
            + 18.0 * hc_map_shortfall
            + 38.0 * max(0.0, 1.0 - t15_map.deathless_rate)
            + 30.0 * max(0.0, 1.0 - pinnacle.deathless_rate)
            + 18.0 * (pinnacle.one_shot_deaths / max(1, pinnacle.runs))
        )
        combined = round(max(0.0, min(100.0, hc_base - hc_pen)), 2)
    else:
        sc_base = (
            0.30 * map_clear_eff
            + 0.30 * boss_kill_eff
            + 0.15 * map_surv_score
            + 0.10 * boss_surv_score
            + 0.05 * sustain_score
            + 0.10 * qol_sim_score
        )
        # Softcore Lv 95 XP-stall guardrail: penalize builds whose juiced T15 deathless rate drops below ~95%
        sc_pen = 0.0
        if t15_map.deathless_rate < 0.95:
            sc_pen += (0.95 - t15_map.deathless_rate) * 55.0
        if pinnacle.kill_rate < 0.85:
            sc_pen += (0.85 - pinnacle.kill_rate) * 30.0
        if pinnacle.mana_uptime < 0.85:
            sc_pen += (0.85 - pinnacle.mana_uptime) * 28.0
        combined = round(max(0.0, min(100.0, sc_base - sc_pen)), 2)

    notes: list[str] = []
    if pinnacle.one_shot_deaths > 0:
        notes.append(f"Telegraphed slam deaths ({pinnacle.one_shot_deaths} over {pinnacle.runs} runs)")
    if pinnacle.attrition_deaths > 0:
        notes.append(f"Boss attrition deaths ({pinnacle.attrition_deaths} over {pinnacle.runs} runs)")
    if pinnacle.mana_uptime < 0.90:
        notes.append(f"Mana sustain bottleneck ({pinnacle.mana_uptime * 100:.0f}% uptime)")
    if t15_map.deathless_rate < 0.95:
        notes.append(f"Lv 95 XP risk in juiced T15 ({t15_map.deathless_rate * 100:.1f}% deathless)")
    if ps == "hardcore" and not hc_stress.passed:
        notes.append(f"HC deterministic stress failed: {', '.join(hc_stress.failed_checks[:3])}")
    if t15_map.coverage_factor <= 2.5:
        notes.append("Low AoE/clear coverage slows pack clearing")
    if boss_s.stagger_delay_pct > 0:
        kind = "delayed DoT" if boss_s.stagger_is_dot else "delayed echo hit"
        notes.append(f"Stagger mechanic active: {boss_s.stagger_delay_pct:.0f}% {kind} after {boss_s.stagger_delay_seconds:.1f}s")
    if boss_s.cannot_dodge_roll:
        notes.append("Dodge Roll disabled by keystone (0% slam dodge avoidance)")
    if boss_s.deflect_chance >= 15.0:
        notes.append(f"Deflection active ({boss_s.deflect_chance:.0f}% chance, {boss_s.deflect_effect:.0f}% less hit dmg)")
    if boss_s.life_leech_rate > 50 or boss_s.mana_leech_rate > 20:
        notes.append(f"Leech sustain: {boss_s.life_leech_rate:.0f} Life/s, {boss_s.mana_leech_rate:.0f} Mana/s")
    if map_evaluation and map_evaluation.ok and map_evaluation.weapon_set2_used > 0:
        notes.append(f"Dual Weapon-Set Tree active (Set 1 Boss / Set 2 Map: {map_s.area_of_effect_mod:.2f}x AoE, {map_s.move_speed_mod*100:.0f}% MS)")
    if not notes:
        notes.append("Smooth boss sustain and XP-safe juiced T15 clear")

    return SimSuiteReport(
        pinnacle_boss=pinnacle,
        t15_map=t15_map,
        combined_sim_score=combined,
        bosser_sim_score=bosser_sim,
        mapper_sim_score=mapper_sim,
        tank_sim_score=tank_sim,
        notes=notes,
        hc_stress=hc_stress,
        sim_version=SIM_VERSION,
    )
