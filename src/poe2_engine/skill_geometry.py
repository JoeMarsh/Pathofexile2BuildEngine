"""Authoritative PoE2 1.0 skill spatial geometry, motion, and delivery classification.

All base spatial, timing, projectile, bounce, cascade, wall, and motion values are
derived directly from the local Steam PoE2 1.0 index (`build/game-index/game.sqlite`)
with zero per-skill hardcoding.

Unit conventions across public dataclasses:
- Distances / radii / lengths: metres (`m`; client decimetres `/ 10.0`)
- Times / delays / cooldowns / durations: seconds (`s`; client milliseconds `/ 1000.0`)
- Projectile speeds: metres per second (`m/s`; client `Projectiles.ProjectileSpeed * 0.0092`)
- Angles / spreads: degrees (`deg`)
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, fields as dc_fields, replace
import json
import math
import os
from pathlib import Path
import re
try:
    import sqlite3
except ImportError:  # Pyodide / WASM stdlib unvendors sqlite3
    sqlite3 = None  # type: ignore[assignment]
import threading
from typing import Any
import warnings

from poe2_engine.game_index import APP_ID, FORMAT, normalized

PROJECTILE_SPEED_TO_MPS = 0.0092
BASE_PLAYER_MOVE_SPEED_MPS = 3.7

DELIVERY_ARCHETYPES: tuple[str, ...] = (
    "straight_projectile",
    "ballistic_grenade",
    "sky_drop",
    "melee_strike_step",
    "slam_aoe",
    "fissure_line",
    "wall_arc",
    "charge_slam",
    "leap_travel",
    "flicker_blink",
    "channel_beam",
    "nova_ring",
    "totem_summon",
    "minion_pack",
    "ground_hazard",
)
ALL_ARCHETYPES: tuple[str, ...] = (*DELIVERY_ARCHETYPES, "utility_buff")

_ROOT = Path(__file__).resolve().parents[2]
_BUNDLED_JSON_PATH = Path(__file__).resolve().parent / "skill_geometry.json"
_DEFAULT_DB_CANDIDATES: tuple[Path, ...] = (
    _ROOT / "build" / "game-index" / "game.sqlite",
)
_DEFAULT_JSON_CANDIDATES: tuple[Path, ...] = (
    _ROOT / "data" / "cache" / "skill_geometry.json",
    Path("/meta/data/cache/skill_geometry.json"),
    _BUNDLED_JSON_PATH,
)


def default_game_index_path(explicit: Path | str | None = None) -> Path:
    """Locate the local PoE2 1.0 `game.sqlite` index."""
    if explicit:
        return Path(explicit)
    for var in ("POE2_GAME_INDEX_DB", "POE2_GAME_INDEX"):
        env_path = os.environ.get(var, "").strip()
        if env_path:
            p = Path(env_path)
            if p.exists():
                return p
    for cand in _DEFAULT_DB_CANDIDATES:
        if cand.exists():
            return cand
    return _DEFAULT_DB_CANDIDATES[0]


def default_skill_geometry_json_path(explicit: Path | str | None = None) -> Path | None:
    """Locate pre-extracted `skill_geometry.json` (used by Pyodide WASM when `sqlite3` is unavailable)."""
    if explicit:
        p = Path(explicit)
        return p if p.is_file() else None
    env_path = os.environ.get("POE2_SKILL_GEOMETRY_JSON", "").strip()
    if env_path:
        p = Path(env_path)
        if p.is_file():
            return p
    for cand in _DEFAULT_JSON_CANDIDATES:
        if cand.is_file():
            return cand
    return None


# These burst around the player, says the client: "around you" (Flameblast, Bone Cage, Blade Conduit, Enervating Nova,
# Frostflame Nova, Moment of Vulnerability, Elemental Sundering, Grim Pillars, Resonating Shield, Radiance), and
# "in all directions" by how close enemies "are to you" (Ice Nova). An orb (Frost Bomb, Orb of Storms) bursts where it was put.
AROUND_PLAYER = frozenset({
    "FlameblastPlayer", "IceNovaPlayer", "BoneCagePlayer",
    "BladeConduitPlayer", "EnervatingNovaPlayer", "FrostflameNovaPlayer",
    "MomentOfVulnerabilityPlayer", "ElementalSunderingPlayer", "GrimPillarsPlayer",
    "ResonatingShieldPlayer", "RadiancePlayer",
})
# These slams burst where the weapon or paw meets the ground. The client puts that contact this many metres ahead of the
# player. He can turn and step, but he cannot put the area on the middle of a pack that he has not walked into.
SLAM_CONTACT_M = {"FuriousSlamPlayer": 0.72, "EarthquakePlayer": 0.98, "RollingSlamPlayer": 1.15,
                  "SuperchargedSlamPlayer": 1.93}
# These jump to a place up to 8 m away and burst there, so they reach what any burst aimed at a place reaches.
LEAPS_TO_A_PLACE = frozenset({"LeapSlamPlayer", "MoltenCrashPlayer"})
# The toads of Doedre's Undoing leap at a monster and burst there.
TOAD_BURST = "ChaosFrogExplosionPlayer"
# One use of these is one burst of the first radius, aimed at a place. Comet's second radius belongs to its Fire-infused
# version. All three shots of an Oil Barrage hit the same monsters, and the damage of a use already holds all three.
# The shrapnel of Molten Blast is not credited: nobody has shown how wide its cone is or what it kills.
AIMED_BURSTS = frozenset({"CometPlayer", "OilBarragePlayer", "MoltenBlastPlayer"})
# These burst at the first monster they hit, says the client: "explodes on impact" (Fireball, a perfectly timed Snipe) and
# "a burst of Poison on hit". Nothing in their data aims them at a place. Explosive Shot does carry such a flag
# (projectiles_fire_at_ground), so its burst can be put on open ground. Fireball and Explosive Shot are priced for the
# projectile, but their explosion comes with every use, at once, and hits as hard or harder, so its reach counts.
FIRST_MONSTER_BURSTS = frozenset({"FireballPlayer", "PoisonBurstArrowPlayer", "SnipePlayer"})
# These are paid for the damage of their projectile alone. The radius in the client belongs to a part that earns nothing,
# because it comes later or needs something else: the shard that a monster steps on, the bolt of the storm, the fragments
# of the lance (a Frenzy Charge), the payload of the spear, the zaps of the lodged spear, the whirlwind that somebody
# walks into and the chunks of ice (a chilled target or an Infusion). See rule own_second_part. The first three always pierce.
# So do the ten fragments of Fragmentation Rounds, whose explosion needs a Frozen target. They spread over 8 degrees and pay
# most of the volley on each monster, and that gives 1.5 to 2.9 of 8, counted like the bursts.
PIERCING_PARTS = frozenset({"GlacialLancePlayer", "ExplosiveSpearPlayer", "StormLancePlayer",
                            "FragmentationRoundsPlayer", "FragmentationRoundsAmmoPlayer"})
PROJECTILE_PARTS = PIERCING_PARTS | {"IceShardsPlayer", "IceShardsAmmoPlayer", "StormcallerArrowPlayer",
                                     "WhirlwindLancePlayer", "FrostDartsPlayer"}
# Three impacts of 0.8 m. The second radius of the client, 3.5 m, is how far they scatter and not an area of damage.
SCATTERED_IMPACTS = frozenset({"StormblastBoltsPlayer", "StormblastBoltsAmmoPlayer"})
# From the player to the middle of the pack he fights. Counted on 1.0 footage: a quarter of the monsters stand within
# 2.5 m of him at the first hit, 36% within 3.2 m, 52% within 4 m, 70% within 5 m and 84% within 6 m.
PACK_FROM_PLAYER_M = 3.5


def calc_poe2_radius_m(base_radius_m: float, aoe_mod: float = 1.0, radius_mod: float = 1.0) -> float:
    """Exact PoE2 / PoB2 `CalcOffence.lua:calcRadius` decimetre-breakpoint radius scaling."""
    if base_radius_m <= 0.0:
        return 0.0
    area_mult = max(0.05, float(aoe_mod or 1.0))
    rad_mult = max(0.05, float(radius_mod or 1.0))
    base_dm = base_radius_m * 10.0
    radius_pct = math.floor(100.0 * math.sqrt(area_mult))
    radius_pct = math.floor(radius_pct * rad_mult)
    return round(math.floor(base_dm * radius_pct / 100.0) / 10.0, 2)


def _num(val: Any, default: float = 0.0) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return default


def _attr_or_key(obj: Any, *names: str, default: Any = None) -> Any:
    if obj is None:
        return default
    is_dict = isinstance(obj, dict)
    for name in names:
        if is_dict:
            if name in obj and obj[name] is not None:
                return obj[name]
        else:
            if hasattr(obj, name):
                v = getattr(obj, name)
                if v is not None:
                    return v
    return default


def _normalize_weapon_tag(raw: str | None, skill_types: set[str], gem_tags: set[str]) -> str:
    low = (raw or "").strip().lower()
    if low:
        if "crossbow" in low:
            return "crossbow"
        if "bow" in low:
            return "bow"
        if "quarterstaff" in low or "warstaff" in low:
            return "quarterstaff"
        if "staff" in low:
            return "staff"
        if "wand" in low:
            return "wand"
        if "sceptre" in low:
            return "sceptre"
        if "spear" in low:
            return "spear"
        if "dagger" in low or "claw" in low:
            return "dagger"
        if "sword" in low:
            return "sword"
        if "shield" in low or "buckler" in low or "focus" in low:
            return "shield"
        if "two hand" in low and ("mace" in low or "axe" in low or "flail" in low):
            return "mace2h"
        if "mace" in low or "axe" in low or "flail" in low:
            return "mace1h"
        if "unarmed" in low:
            return "unarmed"
    if "CrossbowSkill" in skill_types or "CrossbowAmmoSkill" in skill_types or "Grenade" in skill_types:
        return "crossbow"
    if "Bow" in skill_types:
        return "bow"
    if "Spear" in skill_types:
        return "spear"
    if "ShieldSkill" in skill_types:
        return "shield"
    if "Palm" in skill_types:
        return "unarmed"
    if "CreatesMinion" in skill_types or "CreatesSkeletonMinion" in skill_types or "Minion" in skill_types:
        return "sceptre"
    if "Spell" in skill_types:
        return "staff"
    if "Slam" in skill_types or ("SummonsTotem" in skill_types and "Melee" in skill_types):
        return "mace2h"
    if "Melee" in skill_types:
        if "quarterstaff" in gem_tags or ("dexterity" in gem_tags and "intelligence" in gem_tags):
            return "quarterstaff"
        return "sword"
    return "staff"


def _infer_element(
    skill_types: set[str],
    primary_stats: dict[str, Any],
    archetype: str,
    eval_stats: Any = None,
) -> str:
    # Prefer live DPS elemental split when available from PoB2 EvalStats
    if eval_stats is not None:
        dps_map = {
            "physical": _num(_attr_or_key(eval_stats, "physical_dps", "physicalDPS")),
            "fire": _num(_attr_or_key(eval_stats, "fire_dps", "fireDPS")),
            "cold": _num(_attr_or_key(eval_stats, "cold_dps", "coldDPS")),
            "lightning": _num(_attr_or_key(eval_stats, "lightning_dps", "lightningDPS")),
            "chaos": _num(_attr_or_key(eval_stats, "chaos_dps", "chaosDPS")),
        }
        bleed_dps = _num(_attr_or_key(eval_stats, "bleed_dps", "bleedDPS"))
        if bleed_dps > 0.0 and bleed_dps >= max(dps_map.values(), default=0.0) * 0.45:
            return "bleed"
        best_el, best_v = max(dps_map.items(), key=lambda kv: kv[1])
        if best_v > 0.0:
            return best_el

    if archetype == "minion_pack":
        for el_type, el_name in (("Fire", "fire"), ("Cold", "cold"), ("Lightning", "lightning"), ("Chaos", "chaos")):
            if el_type in skill_types:
                return el_name
        return "minion"
    if archetype == "totem_summon":
        for el_type, el_name in (("Fire", "fire"), ("Cold", "cold"), ("Lightning", "lightning"), ("Chaos", "chaos")):
            if el_type in skill_types:
                return el_name
        return "totem"

    # Check conversion stats on primary StatSet first
    conv_checks = (
        ("active_skill_base_physical_damage_%_to_convert_to_fire", "fire"),
        ("active_skill_base_physical_damage_%_to_convert_to_cold", "cold"),
        ("active_skill_base_physical_damage_%_to_convert_to_lightning", "lightning"),
        ("active_skill_base_physical_damage_%_to_convert_to_chaos", "chaos"),
    )
    best_conv_el, best_conv_v = "", 0.0
    for stat_id, el in conv_checks:
        v = _num(primary_stats.get(stat_id))
        if v > best_conv_v:
            best_conv_v = v
            best_conv_el = el
    if best_conv_v >= 40.0:
        return best_conv_el

    for el_type, el_name in (
        ("Fire", "fire"),
        ("Cold", "cold"),
        ("Lightning", "lightning"),
        ("Chaos", "chaos"),
        ("Physical", "physical"),
        ("Nature", "primal"),
        ("Bear", "primal"),
        ("Wolf", "primal"),
        ("Wyvern", "primal"),
    ):
        if el_type in skill_types:
            return el_name
    return "physical"


def _classify_archetype(
    types: set[str],
    stats: dict[str, Any],
    *,
    action_type: str | None,
    minion_type: str | None,
    stat_set_labels: tuple[str, ...],
    is_hit: bool,
) -> str:
    """Zero-hardcoding structural delivery archetype classification from GGPK metadata."""
    act = action_type or ""
    if "SummonsTotem" in types or "base_totem_duration" in stats or "base_number_of_totems_allowed" in stats:
        return "totem_summon"
    if (
        "CreatesMinion" in types
        or "CreatesCompanion" in types
        or "CreatesSkeletonMinion" in types
        or "CreatesPackCompanion" in types
        or minion_type is not None
    ):
        return "minion_pack"
    if "Wall" in types or "wall_maximum_length" in stats:
        return "wall_arc"
    if (
        "Grenade" in types
        or stats.get("ballistic_projectiles_always_bounce") is True
        or stats.get("display_projectiles_chain_when_impacting_ground") is True
        or "magma_orb_base_bounce_range" in stats
    ):
        return "ballistic_grenade"
    if (
        "Blink" in types
        or act in ("Blink", "FlickerStrike")
        or stats.get("skill_can_flicker") is True
        or "blink_travel_distance" in stats
        or "flicker_strike_additional_flickers_from_power_charges" in stats
    ):
        return "flicker_blink"
    if (
        stats.get("display_charge_speed_is_move_speed") is True
        or "shield_charge_base_movement_speed" in stats
        or "shield_charge_extra_distance" in stats
    ):
        return "charge_slam"
    if (
        ("Travel" in types and ("Jumping" in types or "Slam" in types))
        or "leap_slam_animation_distance_threshold" in stats
    ):
        return "leap_travel"
    if (
        "comet_fall_time_ms" in stats
        or "skill_unscalable_fall_time_ms" in stats
        or "Rain" in types
        or "rain_hit_delay_ms" in stats
        or ("AreaSpell" in types and "range_backflip_conditional_distance" in stats and "Projectile" not in types)
    ):
        return "sky_drop"
    if (
        "CreatesFissure" in types
        or "sunder_wave_max_steps" in stats
        or "base_number_of_fissures" in stats
        or "number_of_branching_fissures" in stats
    ):
        return "fissure_line"
    if "Channel" in types and (
        "active_skill_cone_angle" in stats
        or "Beam" in stat_set_labels
        or not (types & {"Projectile", "Slam", "Melee", "Nova"})
    ):
        return "channel_beam"
    if (
        "Hazard" in types
        or stats.get("is_hazard") is True
        or "ThrowsTrap" in types
        or "CreatesGroundRune" in types
        or "IsTempestBell" in types
        or stats.get("is_bell_skill") is True
        or ("CreatesGroundEffect" in types and not (types & {"Projectile", "Slam", "Melee", "Nova", "Herald"}))
    ):
        return "ground_hazard"
    if "Nova" in types or "Warcry" in types or ("Orb" in types and "Projectile" not in types):
        return "nova_ring"
    if (
        "Projectile" in types
        or "CrossbowSkill" in types
        or "Bow" in types
        or stats.get("base_is_projectile") is True
        or ("RangedAttack" in types and "Melee" not in types)
    ):
        return "straight_projectile"
    if "Slam" in types:
        return "slam_aoe"
    if "Strike" in types or "Melee" in types:
        return "melee_strike_step"
    if is_hit and ("Chains" in types or "blood_tendrils_beam_count" in stats):
        # Non-projectile chaining tendrils (e.g. Exsanguinate: 3 beams, 145 deg, 2.0/6.0 m, 2 chains).
        return "straight_projectile"
    if not is_hit and bool(
        types
        & {
            "Buff",
            "Aura",
            "Meta",
            "Herald",
            "AppliesCurse",
            "Mark",
            "Guard",
            "Banner",
            "Offering",
            "Persistent",
            "HasReservation",
            "Invocation",
            "TriggersOtherSkill",
        }
    ):
        return "utility_buff"
    if "Area" in types or "AreaSpell" in types:
        if "Herald" in types or "Persistent" in types:
            return "nova_ring" if "Nova" in types else "slam_aoe"
        return "ground_hazard" if "Duration" in types and not is_hit else "slam_aoe"
    return "utility_buff"


@dataclass(frozen=True)
class StatSetGeometry:
    """Raw unscaled spatial snapshot for a single `GrantedEffectStatSets` part."""

    index: int  # 1-indexed PoB statSet index
    id: str
    label: str
    radius_m: float = 0.0
    secondary_radius_m: float = 0.0
    tertiary_radius_m: float = 0.0
    projectiles: int = 0
    spread_deg: float = 0.0
    spread_radius_m: float = 0.0
    spread_std_dev: float = 0.0
    is_terminal: bool = False
    stats: dict[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.stats is None:
            object.__setattr__(self, "stats", {})

    def to_dict(self) -> dict[str, Any]:
        # Keep only element-conversion stats needed at resolve() time to stay compact for WASM
        slim_stats = {
            k: v for k, v in (self.stats or {}).items()
            if k.startswith("active_skill_base_physical_damage_%_to_convert_to_")
        }
        d: dict[str, Any] = {"index": self.index, "id": self.id, "label": self.label}
        if self.radius_m:
            d["radius_m"] = self.radius_m
        if self.secondary_radius_m:
            d["secondary_radius_m"] = self.secondary_radius_m
        if self.tertiary_radius_m:
            d["tertiary_radius_m"] = self.tertiary_radius_m
        if self.projectiles:
            d["projectiles"] = self.projectiles
        if self.spread_deg:
            d["spread_deg"] = self.spread_deg
        if self.spread_radius_m:
            d["spread_radius_m"] = self.spread_radius_m
        if self.spread_std_dev:
            d["spread_std_dev"] = self.spread_std_dev
        if self.is_terminal:
            d["is_terminal"] = True
        if slim_stats:
            d["stats"] = slim_stats
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StatSetGeometry:
        return cls(
            index=int(data.get("index", 1)),
            id=str(data.get("id", "")),
            label=str(data.get("label", "")),
            radius_m=float(data.get("radius_m", 0.0)),
            secondary_radius_m=float(data.get("secondary_radius_m", 0.0)),
            tertiary_radius_m=float(data.get("tertiary_radius_m", 0.0)),
            projectiles=int(data.get("projectiles", 0)),
            spread_deg=float(data.get("spread_deg", 0.0)),
            spread_radius_m=float(data.get("spread_radius_m", 0.0)),
            spread_std_dev=float(data.get("spread_std_dev", 0.0)),
            is_terminal=bool(data.get("is_terminal", False)),
            stats=dict(data.get("stats") or {}),
        )


@dataclass(frozen=True)
class BaseSkillGeometry:
    """Unscaled PoE2 1.0 skill geometry extracted directly from `game.sqlite`."""

    skill_name: str
    granted_effect_id: str
    granted_effect_rid: int
    active_skill_id: str
    action_type: str
    archetype: str
    element: str
    weapon: str
    active_skill_types: tuple[str, ...]
    minion_skill_types: tuple[str, ...]
    is_hit: bool
    is_persistent: bool
    is_channel: bool
    is_crossbow_ammo: bool

    # Spatial / AoE / range (metres, degrees)
    base_radius_m: float = 0.0
    secondary_radius_m: float = 0.0
    tertiary_radius_m: float = 0.0
    base_range_m: float = 0.0
    alt_target_max_dist_m: float = 0.0
    cone_angle_deg: float = 0.0
    radius_per_stage_m: float = 0.0
    max_stages: int = 0

    # Projectiles / ballistics
    base_projectiles: int = 1
    proj_speed_mps: float = 0.0
    proj_collision_radius_m: float = 0.0
    spread_deg: float = 0.0
    spread_std_dev: float = 0.0
    pierce: int = 0
    chain: int = 0
    fork: bool = False
    bounces: int = 0
    bounce_override: str = ""
    can_shotgun: bool = False
    projectiles_fixed: bool = False

    # Cascades / fissures / walls / combo
    cascade_steps: int = 0
    step_radius_m: float = 0.0
    shockwave_cap: int = 0
    fissure_count: int = 0
    combo_steps: int = 0
    wall_length_m: float = 0.0
    wall_delay_s: float = 0.0
    wall_segments: int = 0
    wall_limit: int = 0
    object_max_life: int = 0

    # Timing / delays / motion (seconds, metres, m/s)
    cast_time_s: float = 0.0
    attack_time_s: float = 0.0
    attack_speed_mult_pct: float = 0.0
    attack_time_override_s: float = 0.0
    attack_speed_unmodifiable: bool = False
    fall_delay_s: float = 0.0
    fuse_s: float = 0.0
    cooldown_s: float = 0.0
    duration_s: float = 0.0
    min_channel_s: float = 0.0
    min_use_time_s: float = 0.0
    added_time_by_dist_s: float = 0.0
    travel: str = ""
    lunge_m: float = 0.0
    backflip_m: float = 0.0  # Legacy name for the conditional aim threshold, not travel.
    charge_speed_mps: float = 0.0
    extra_dist_m: float = 0.0
    air_time_s: float = 0.0
    move_mult: float = 1.0
    summon_count: int = 0
    hits_per_charge: int = 0
    setup_s: float = 0.0

    # Multi-statSet & secondary payload
    terminal_stat_set: int = 1
    stat_sets: tuple[StatSetGeometry, ...] = ()
    secondary: dict[str, Any] | None = None
    missing_fields: tuple[str, ...] = ()
    estimated_fields: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Serialize unscaled `BaseSkillGeometry` into a compact JSON-compatible dict."""
        out: dict[str, Any] = {}
        for f in dc_fields(self):
            val = getattr(self, f.name)
            if f.name == "stat_sets":
                if val:
                    out["stat_sets"] = [ss.to_dict() for ss in val]
            elif isinstance(val, tuple):
                if val:
                    out[f.name] = list(val)
            elif val != f.default:
                out[f.name] = val
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BaseSkillGeometry:
        """Reconstruct `BaseSkillGeometry` from a `to_dict()` payload."""
        kwargs: dict[str, Any] = {}
        tuple_fields = {"active_skill_types", "minion_skill_types", "missing_fields", "estimated_fields"}
        valid_names = {f.name for f in dc_fields(cls)}
        for k, v in data.items():
            if k not in valid_names:
                continue
            if k == "stat_sets":
                kwargs[k] = tuple(StatSetGeometry.from_dict(x) for x in (v or ()))
            elif k in tuple_fields:
                kwargs[k] = tuple(str(x) for x in (v or ()))
            else:
                kwargs[k] = v
        # Ensure required tuple fields have defaults when omitted
        kwargs.setdefault("active_skill_types", ())
        kwargs.setdefault("minion_skill_types", ())
        return cls(**kwargs)

    def resolve(
        self,
        *,
        eval_stats: Any = None,
        witness: Any = None,
        aoe_mod: float | None = None,
        speed: float | None = None,
        projectile_count: int | None = None,
        move_speed_mod: float | None = None,
        moving_skill_speed: float | None = None,
        cooldown_s: float | None = None,
        duration_s: float | None = None,
        chain: int | None = None,
        pierce: int | None = None,
        fork: bool | None = None,
        projectile_speed_mod: float | None = None,
        weapon_type: str | None = None,
        element: str | None = None,
        summon_count: int | None = None,
        wall_length_m: float | None = None,
        wall_delay_s: float | None = None,
        fissure_count: int | None = None,
        spread_std_dev: float | None = None,
    ) -> ResolvedSkillGeometry:
        """Resolve build-scaled spatial geometry by combining base GGPK values with live PoB2 stats."""
        src = witness if witness is not None else eval_stats
        types_set = set(self.active_skill_types)
        p_stats = self.stat_sets[0].stats if self.stat_sets else {}

        # Area of Effect modifier
        eff_aoe_mod = (
            _num(aoe_mod, 1.0)
            if aoe_mod is not None
            else _num(_attr_or_key(src, "area_of_effect_mod", "areaOfEffectMod", default=1.0), 1.0)
        )
        if eff_aoe_mod <= 0.0:
            eff_aoe_mod = 1.0

        # Radius scaling (exact PoE2 decimetre sqrt formula, or live PoB2 AreaOfEffectRadius when present)
        est_fields: set[str] = set(self.estimated_fields)
        base_rad = self.base_radius_m
        if base_rad <= 0.0 and self.radius_per_stage_m > 0.0 and self.max_stages > 0:
            # A stage-growing area (Flameblast) has the radius of the stages that its damage is paid for: all of them.
            base_rad = round(self.radius_per_stage_m * self.max_stages, 2)
            est_fields.add("radiusM")

        live_rad_dm = _num(_attr_or_key(src, "area_radius", "areaRadius", default=0.0), 0.0)
        if live_rad_dm > 0.0 and self.archetype != "wall_arc":
            eff_rad = round(live_rad_dm / 10.0, 2)
            est_fields.discard("radiusM")
        elif base_rad > 0.0:
            eff_rad = calc_poe2_radius_m(base_rad, eff_aoe_mod)
        else:
            eff_rad = 0.0

        eff_sec_rad = (
            calc_poe2_radius_m(self.secondary_radius_m, eff_aoe_mod)
            if self.secondary_radius_m > 0.0
            else 0.0
        )
        eff_tert_rad = (
            calc_poe2_radius_m(self.tertiary_radius_m, eff_aoe_mod)
            if self.tertiary_radius_m > 0.0
            else 0.0
        )

        # Attack / cast speed (uses/sec)
        raw_speed = (
            _num(speed, 0.0)
            if speed is not None
            else _num(_attr_or_key(src, "speed", "totem_attack_speed", "totemAttackSpeed", default=0.0), 0.0)
        )
        if raw_speed <= 0.0:
            if self.archetype == "minion_pack":
                raw_speed = _num(_attr_or_key(eval_stats, "minion_speed", "minionSpeed", default=0.0), 0.0)
            if raw_speed <= 0.0:
                if self.attack_time_s <= 0.0 and self.cast_time_s <= 0.0:
                    est_fields.add("attackRate")
                t_base = self.attack_time_s or self.cast_time_s or 1.0
                mult = 1.0 + (self.attack_speed_mult_pct / 100.0)
                raw_speed = round(max(0.1, mult / max(0.05, t_base)), 3)

        # Projectiles & chaining/pierce/fork
        live_proj = (
            _int(projectile_count, 0)
            if projectile_count is not None
            else _int(_attr_or_key(src, "projectile_count", "projectileCount", default=0), 0)
        )
        if self.archetype in ("straight_projectile", "ballistic_grenade"):
            eff_proj = max(1, live_proj if live_proj > 0 else self.base_projectiles)
            if self.projectiles_fixed and self.base_projectiles > 0:
                eff_proj = self.base_projectiles
        else:
            eff_proj = max(self.base_projectiles, live_proj) if (self.base_projectiles > 1 or live_proj > 1) else 1

        eff_chain = (
            _int(chain, 0)
            if chain is not None
            else max(self.chain, _int(_attr_or_key(src, "chain_count", "chainCount", default=0), 0))
        )
        eff_pierce = (
            _int(pierce, 0)
            if pierce is not None
            else (
                -1
                if self.pierce < 0
                else max(self.pierce, _int(_attr_or_key(src, "pierce_count", "pierceCount", default=0), 0))
            )
        )
        live_fork = _int(_attr_or_key(src, "fork_count", "forkCount", default=0), 0)
        eff_fork = bool(fork) if fork is not None else (self.fork or live_fork > 0)

        # Projectile speed scaling
        p_spd_mod = (
            _num(projectile_speed_mod, 1.0)
            if projectile_speed_mod is not None
            else _num(_attr_or_key(src, "projectile_speed_mod", "projectileSpeedMod", default=1.0), 1.0)
        )
        if p_spd_mod <= 0.0:
            p_spd_mod = 1.0
        eff_proj_spd = round(self.proj_speed_mps * p_spd_mod, 2) if self.proj_speed_mps > 0.0 else 0.0

        # Movement speed & movement multiplier while acting
        eff_ms_mod = (
            _num(move_speed_mod, 1.0)
            if move_speed_mod is not None
            else _num(_attr_or_key(eval_stats or src, "move_speed_mod", "moveSpeedMod", default=1.0), 1.0)
        )
        if eff_ms_mod <= 0.0:
            eff_ms_mod = 1.0

        live_moving_spd = (
            _num(moving_skill_speed, 0.0)
            if moving_skill_speed is not None
            else _num(_attr_or_key(src, "moving_skill_speed", "movingSkillSpeed", default=0.0), 0.0)
        )
        if live_moving_spd > 0.0 and eff_ms_mod > 0.0:
            eff_move_mult = round(max(0.0, min(1.5, live_moving_spd / eff_ms_mod)), 3)
            est_fields.discard("moveMult")
        else:
            eff_move_mult = self.move_mult

        # Cooldown & duration
        # Cooldown & duration (pick first positive live stat, falling back to base GGPK value)
        def _first_pos(obj: Any, *names: str) -> float:
            for nm in names:
                v = _num(_attr_or_key(obj, nm, default=0.0), 0.0)
                if v > 0.0:
                    return v
            return 0.0

        eff_cd = (
            _num(cooldown_s, 0.0)
            if cooldown_s is not None
            else _first_pos(src, "skill_cooldown", "skillCooldown", "cooldown")
        )
        if eff_cd <= 0.0:
            eff_cd = self.cooldown_s

        eff_dur = (
            _num(duration_s, 0.0)
            if duration_s is not None
            else _first_pos(
                src,
                "skill_duration",
                "skillDuration",
                "duration",
                "totem_duration",
                "totemDuration",
                "minion_summon_duration",
                "minionSummonDuration",
            )
        )
        if eff_dur <= 0.0:
            eff_dur = self.duration_s

        # Wall & fissure scaling
        live_wall_len_dm = _num(_attr_or_key(src, "wall_length", "wallLength", default=0.0), 0.0)
        if wall_length_m is not None:
            eff_wall_len = round(float(wall_length_m), 2)
        elif live_wall_len_dm > 0.0:
            eff_wall_len = round(live_wall_len_dm / 10.0, 2)
        else:
            eff_wall_len = self.wall_length_m

        live_wall_delay = _num(_attr_or_key(src, "wall_delay", "wallDelay", default=0.0), 0.0)
        eff_wall_delay = (
            round(float(wall_delay_s), 3)
            if wall_delay_s is not None
            else (round(live_wall_delay, 3) if live_wall_delay > 0.0 else self.wall_delay_s)
        )
        live_wall_lim = _int(_attr_or_key(src, "wall_limit", "wallLimit", default=0), 0)
        eff_wall_lim = live_wall_lim if live_wall_lim > 0 else self.wall_limit

        live_fissures = _int(_attr_or_key(src, "fissure_count", "fissureCount", default=0), 0)
        eff_fissures = (
            _int(fissure_count, 0)
            if fissure_count is not None
            else (live_fissures if live_fissures > 0 else self.fissure_count)
        )

        # Summon count
        if summon_count is not None:
            eff_summons = _int(summon_count, 0)
            est_fields.discard("summonCount")
        elif self.archetype == "totem_summon":
            live_totems = _int(_attr_or_key(eval_stats or src, "active_totem_limit", "activeTotemLimit", default=0), 0)
            if live_totems > 0:
                est_fields.discard("summonCount")
            eff_summons = max(self.summon_count, live_totems)
        elif self.archetype == "minion_pack":
            live_minions = _int(_attr_or_key(eval_stats or src, "active_minion_limit", "activeMinionLimit", default=0), 0)
            if live_minions > 0:
                est_fields.discard("summonCount")
            eff_summons = max(self.summon_count, live_minions)
        else:
            eff_summons = self.summon_count

        # Effective engage/cast range (metres)
        eff_range = self.base_range_m
        if self.archetype == "fissure_line" and self.cascade_steps > 0 and eff_rad > 0.0:
            est_fields.add("rangeM")
            step_r = self.step_radius_m * math.sqrt(eff_aoe_mod)
            lengths = [eff_rad + i * step_r for i in range(self.cascade_steps)]
            # Sunder moves on by the length of each new area (8.2 m, seen in 1.0 footage as 7.4 to 9 m). Its spacing
            # override of 90% belongs to cascade aftershocks, which no skill that creates a Fissure can have.
            corridor = sum(lengths) + lengths[-1] if self.shockwave_cap else 1.8 * sum(lengths)
            eff_range = round(max(eff_range, corridor), 2)
        elif self.archetype == "channel_beam" and self.spread_deg > 0.0 and eff_range == self.base_radius_m > 0.0:
            eff_range = eff_rad  # a cone reaches as far as its area
        elif self.archetype == "nova_ring" and eff_rad > 0.0:
            eff_range = round(max(eff_range, eff_rad), 2)
        elif self.archetype == "slam_aoe" and eff_rad > 0.0:
            eff_range = round(max(eff_range, eff_rad + self.lunge_m), 2)
        elif self.archetype == "wall_arc" and self.base_radius_m > 0.0:
            eff_range = round(max(eff_range, self.base_radius_m), 2)

        # Scaled charge speed
        eff_charge_spd = (
            round(self.charge_speed_mps * eff_ms_mod, 2) if self.charge_speed_mps > 0.0 else 0.0
        )

        # Scaled secondary payload
        eff_secondary: dict[str, Any] | None = None
        if self.secondary is not None:
            eff_secondary = dict(self.secondary)
            if self.shockwave_cap and self.cascade_steps:
                eff_secondary["kind"] = "shockwave"
            if "radiusM" in eff_secondary and eff_aoe_mod != 1.0:
                eff_secondary["radiusM"] = calc_poe2_radius_m(_num(eff_secondary["radiusM"]), eff_aoe_mod)

        # Weapon & element resolution
        raw_wep = weapon_type or _attr_or_key(
            eval_stats or src, "equipped_weapon1_type", "equippedWeapon1Type", "weaponType", default=""
        )
        eff_weapon = _normalize_weapon_tag(str(raw_wep or ""), types_set, set()) if raw_wep else self.weapon
        eff_element = element or _infer_element(types_set, p_stats, self.archetype, eval_stats=eval_stats)

        eff_spread_std = (
            _num(spread_std_dev, 0.0)
            if spread_std_dev is not None
            else max(self.spread_std_dev, _num(_attr_or_key(src, "spread_std_dev", "spreadStdDev", default=0.0), 0.0))
        )

        # Scale wall segments proportionally if wall_length was modified by supports (e.g. Fortress)
        eff_wall_segs = self.wall_segments
        if self.archetype == "wall_arc" and eff_wall_len > 0.0:
            if eff_wall_segs > 0 and self.wall_length_m > 0.0 and abs(eff_wall_len - self.wall_length_m) > 0.05:
                eff_wall_segs = max(2, int(round(eff_wall_segs * (eff_wall_len / self.wall_length_m))))
            elif eff_wall_segs <= 0:
                eff_wall_segs = max(2, int(round(eff_wall_len / 0.95)))

        return ResolvedSkillGeometry(
            skill_name=self.skill_name,
            granted_effect_id=self.granted_effect_id,
            archetype=self.archetype,
            element=eff_element,
            weapon=eff_weapon,
            base_radius_m=round(base_rad, 2),
            radius_m=round(eff_rad, 2),
            secondary_radius_m=round(eff_sec_rad, 2),
            tertiary_radius_m=round(eff_tert_rad, 2),
            aoe_mod=round(eff_aoe_mod, 3),
            range_m=round(eff_range, 2),
            attack_rate=round(raw_speed, 3),
            projectiles=eff_proj,
            proj_speed_mps=eff_proj_spd,
            spread_deg=round(self.spread_deg, 1),
            spread_std_dev=round(eff_spread_std, 2),
            pierce=eff_pierce,
            chain=eff_chain,
            fork=eff_fork,
            bounces=self.bounces,
            can_shotgun=self.can_shotgun,
            cascade_steps=self.cascade_steps,
            step_radius_m=round(self.step_radius_m * math.sqrt(eff_aoe_mod), 2) if self.step_radius_m > 0.0 else 0.0,
            shockwave_cap=self.shockwave_cap,
            fissure_count=eff_fissures,
            combo_steps=self.combo_steps,
            wall_length_m=round(eff_wall_len, 2),
            wall_delay_s=round(eff_wall_delay, 3),
            wall_segments=eff_wall_segs,
            wall_limit=eff_wall_lim,
            fall_delay_s=round(self.fall_delay_s, 3),
            # Embers / hover-cap skills hover for the whole duration of the skill before they fly off.
            # Skills with a detonation fuse scale by DetonationTime modifiers (Long Fuse I/II +50%/+70%, Short Fuse -40%/-80%).
            fuse_s=round(
                eff_dur
                if self.granted_effect_id
                in {
                    "EmberFusilladePlayer",
                    "UniqueDuskVigilTriggeredBlazingClusterPlayer",
                    "ScatteringCalamityPlayer",
                    "ShardOfWinterPlayer",
                    "ArohonguiBloodMoonPlayer",
                }
                else self.fuse_s * max(0.05, float(getattr(eval_stats, "detonation_time_mult", 1.0) or 1.0)),
                3,
            ),
            cooldown_s=round(eff_cd, 3),
            duration_s=round(eff_dur, 2),
            min_channel_s=round(self.min_channel_s, 3),
            min_use_time_s=round(self.min_use_time_s, 3),
            added_time_by_dist_s=round(self.added_time_by_dist_s, 3),
            travel=self.travel,
            lunge_m=round(self.lunge_m, 2),
            backflip_m=round(self.backflip_m, 2),
            charge_speed_mps=eff_charge_spd,
            extra_dist_m=round(self.extra_dist_m, 2),
            air_time_s=round(self.air_time_s, 3),
            move_mult=round(eff_move_mult, 3),
            is_channel=self.is_channel,
            is_persistent=self.is_persistent,
            summon_count=eff_summons,
            hits_per_charge=self.hits_per_charge,
            setup_s=round(self.setup_s, 3),
            terminal_stat_set=self.terminal_stat_set,
            stat_set_count=len(self.stat_sets),
            secondary=eff_secondary,
            estimated_fields=tuple(sorted(est_fields)),
            _base_charge_speed_mps=self.charge_speed_mps,
            _attack_time_override_s=self.attack_time_override_s,
        )


@dataclass(frozen=True)
class ResolvedSkillGeometry:
    """Build-scaled skill geometry consumed by Phase 2 (`sim.py`/`rotation_optimizer.py`) and Phase 4 (`site_exporter.py`)."""

    skill_name: str
    granted_effect_id: str
    archetype: str
    element: str
    weapon: str

    base_radius_m: float
    radius_m: float
    secondary_radius_m: float
    tertiary_radius_m: float
    aoe_mod: float
    range_m: float
    attack_rate: float

    projectiles: int = 1
    proj_speed_mps: float = 0.0
    spread_deg: float = 0.0
    spread_std_dev: float = 0.0
    pierce: int = 0
    chain: int = 0
    fork: bool = False
    bounces: int = 0
    can_shotgun: bool = False

    cascade_steps: int = 0
    step_radius_m: float = 0.0
    shockwave_cap: int = 0
    fissure_count: int = 0
    combo_steps: int = 0

    wall_length_m: float = 0.0
    wall_delay_s: float = 0.0
    wall_segments: int = 0
    wall_limit: int = 0

    fall_delay_s: float = 0.0
    fuse_s: float = 0.0
    cooldown_s: float = 0.0
    duration_s: float = 0.0
    min_channel_s: float = 0.0
    min_use_time_s: float = 0.0
    added_time_by_dist_s: float = 0.0

    travel: str = ""
    lunge_m: float = 0.0
    backflip_m: float = 0.0  # Legacy name for the conditional aim threshold, not travel.
    charge_speed_mps: float = 0.0
    extra_dist_m: float = 0.0
    air_time_s: float = 0.0
    move_mult: float = 1.0
    is_channel: bool = False
    is_persistent: bool = False
    summon_count: int = 0
    hits_per_charge: int = 0
    setup_s: float = 0.0

    terminal_stat_set: int = 1
    stat_set_count: int = 1
    secondary: dict[str, Any] | None = None
    estimated_fields: tuple[str, ...] = ()

    # Internal unscaled references for `effective_action_time_s(move_speed_mod, engage_dist_m)`
    _base_charge_speed_mps: float = 0.0
    _attack_time_override_s: float = 0.0

    # Absent measurement is distinct from a measured zero displacement.
    backflip_displacement_m: float | None = None

    @property
    def backflip_trigger_m(self) -> float:
        return self.backflip_m

    def _backflip_preview(self) -> dict[str, float]:
        fields = {}
        if self.backflip_trigger_m > 0.0:
            # Existing Lab and card clients read backflipM as the trigger.
            fields["backflipM"] = fields["backflipTriggerM"] = round(self.backflip_trigger_m, 2)
        if self.backflip_displacement_m is not None:
            fields["backflipDisplacementM"] = round(self.backflip_displacement_m, 2)
        return fields

    def effective_action_time_s(
        self,
        move_speed_mod: float = 1.0,
        engage_dist_m: float = 4.0,
    ) -> float:
        """Return realistic single-use commitment time (seconds) accounting for charge travel, leap airtime, and channel floors."""
        ms = max(0.3, float(move_speed_mod or 1.0))
        dist = max(0.0, float(engage_dist_m))
        base_t = (1.0 / self.attack_rate) if self.attack_rate > 0.0 else max(self.min_use_time_s, 0.5)

        if self.archetype == "charge_slam" or self._base_charge_speed_mps > 0.0 or self.charge_speed_mps > 0.0:
            base_spd = self._base_charge_speed_mps if self._base_charge_speed_mps > 0.0 else self.charge_speed_mps
            eff_spd = max(2.0, base_spd * ms)
            max_dist = max(2.0, self.range_m + self.extra_dist_m)
            min_charge_dist = max(2.0, self.extra_dist_m * 0.65)
            travel_dist = max(min_charge_dist, min(dist, max_dist))
            # Terminal slam / footstep windup (two footsteps or fixed 0.45s slam finish)
            windup_s = max(0.45, self._attack_time_override_s * 2.0) if self._attack_time_override_s > 0.0 else 0.45
            charge_t = (travel_dist / eff_spd) + windup_s
            return round(max(charge_t, self.min_channel_s, self.min_use_time_s, base_t), 4)

        if self.archetype == "leap_travel" or self.added_time_by_dist_s > 0.0:
            max_leap = max(1.0, self.range_m)
            dist_frac = min(1.0, dist / max_leap)
            leap_t = base_t + (self.added_time_by_dist_s * dist_frac)
            return round(max(leap_t, self.min_use_time_s, self.air_time_s), 4)

        if self.is_channel and self.min_channel_s > 0.0:
            return round(max(base_t, self.min_channel_s, self.min_use_time_s), 4)

        return round(max(base_t, self.min_use_time_s), 4)

    def to_preview_dict(
        self,
        partner: ResolvedSkillGeometry | None = None,
        partner_mech: str | None = None,
        *, include_pattern: bool = False,
    ) -> dict[str, Any]:
        """Serialize to the compact (~140-220 B) camelCase `skillGeometry` JSON contract for site export."""
        out: dict[str, Any] = {
            "archetype": self.archetype,
            "element": self.element,
            "weapon": self.weapon,
        }
        if self.attack_rate > 0.0:
            out["attackRate"] = round(self.attack_rate, 2)
        if self.range_m > 0.0:
            out["rangeM"] = round(self.range_m, 2)
        if self.radius_m > 0.0:
            out["radiusM"] = round(self.radius_m, 2)
        if self.base_radius_m > 0.0 and self.radius_m > 0.0 and abs(self.base_radius_m - self.radius_m) >= 0.25:
            out["baseRadiusM"] = round(self.base_radius_m, 2)
        if abs(self.aoe_mod - 1.0) >= 0.03:
            out["aoeMod"] = round(self.aoe_mod, 2)
        if 0.0 < self.move_mult < 0.99:
            out["moveMult"] = round(self.move_mult, 2)
        if self.is_channel:
            out["channel"] = True

        # Projectiles / ballistics
        if self.projectiles > 1:
            out["projectiles"] = int(self.projectiles)
        if self.proj_speed_mps > 0.0:
            out["projSpeedMps"] = round(self.proj_speed_mps, 1)
        if self.spread_deg > 0.0:
            out["spreadDeg"] = round(self.spread_deg, 1)
        if self.pierce != 0:
            out["pierce"] = int(self.pierce)
        if self.chain > 0:
            out["chain"] = int(self.chain)
        if self.fork:
            out["fork"] = True
        if self.bounces > 0:
            out["bounces"] = int(self.bounces)

        # Delays / cooldown / duration
        if self.fall_delay_s > 0.0:
            out["fallDelayS"] = round(self.fall_delay_s, 2)
        if self.fuse_s > 0.0:
            out["fuseS"] = round(self.fuse_s, 2)
        if self.cooldown_s > 0.0:
            out["cooldownS"] = round(self.cooldown_s, 2)
        if self.duration_s > 0.0:
            out["durationS"] = round(self.duration_s, 2)

        # Cascades / fissures / combo steps
        if self.cascade_steps > 0:
            out["cascadeSteps"] = int(self.cascade_steps)
        if self.step_radius_m > 0.0:
            out["stepRadiusM"] = round(self.step_radius_m, 2)
        if self.shockwave_cap > 0:
            out["shockwaveCap"] = int(self.shockwave_cap)
        if self.combo_steps > 1:
            out["comboSteps"] = int(self.combo_steps)

        # Walls (omit estimated wallSegments from compact JSON when wallLengthM is authoritative)
        if self.wall_length_m > 0.0:
            out["wallLengthM"] = round(self.wall_length_m, 2)
        if self.wall_delay_s > 0.0:
            out["wallDelayS"] = round(self.wall_delay_s, 2)
        if self.wall_segments > 0 and "wallSegments" not in self.estimated_fields:
            out["wallSegments"] = int(self.wall_segments)

        # Travel / motion
        if self.travel:
            out["travel"] = self.travel
        if self.lunge_m > 0.0:
            out["lungeM"] = round(self.lunge_m, 2)
        out.update(self._backflip_preview())
        if self.charge_speed_mps > 0.0:
            out["chargeSpeedMps"] = round(self.charge_speed_mps, 1)
        if self.extra_dist_m > 0.0:
            out["extraDistM"] = round(self.extra_dist_m, 1)
        if self.air_time_s > 0.0:
            out["airTimeS"] = round(self.air_time_s, 2)
        if self.hits_per_charge > 1:
            out["hitsPerCharge"] = int(self.hits_per_charge)
        if self.setup_s > 0.0:
            out["setupS"] = round(self.setup_s, 2)

        # Summons
        if self.summon_count > 0:
            out["summonCount"] = int(self.summon_count)

        # Secondary effect
        if self.secondary:
            sec = {
                k: (round(v, 2) if isinstance(v, float) else v)
                for k, v in self.secondary.items()
                if v not in (None, False, 0, 0.0, "")
            }
            if sec:
                out["secondary"] = sec

        shape = spatial_pattern(self) if include_pattern else None
        if shape:
            out["spatialPattern"] = shape
            if shape["kind"] == "cascade":
                out["secondary"] = {"kind": "shockwave", "radiusM": shape["shockwaveRadiusM"]}

        # Tag only emitted fields populated by fallback/estimate (omitted when empty)
        emitted_est = [f for f in self.estimated_fields if f in out]
        if emitted_est:
            out["estimatedFields"] = emitted_est

        # Optional partner summary (compact subset)
        if partner is not None:
            p_dict: dict[str, Any] = {
                "name": partner.skill_name,
                "archetype": partner.archetype,
                "element": partner.element,
            }
            if partner_mech:
                p_dict["mech"] = partner_mech
            if partner.attack_rate > 0.0:
                p_dict["attackRate"] = round(partner.attack_rate, 2)
            if partner.range_m > 0.0:
                p_dict["rangeM"] = round(partner.range_m, 2)
            if partner.radius_m > 0.0:
                p_dict["radiusM"] = round(partner.radius_m, 2)
            if partner.cascade_steps > 0:
                p_dict["cascadeSteps"] = int(partner.cascade_steps)
            if partner.wall_length_m > 0.0:
                p_dict["wallLengthM"] = round(partner.wall_length_m, 2)
            if partner.projectiles > 1:
                p_dict["projectiles"] = int(partner.projectiles)
            if partner.fall_delay_s > 0.0:
                p_dict["fallDelayS"] = round(partner.fall_delay_s, 2)
            if partner.fuse_s > 0.0:
                p_dict["fuseS"] = round(partner.fuse_s, 2)
            p_dict.update(partner._backflip_preview())
            if partner.travel:
                p_dict["travel"] = partner.travel
            if include_pattern and spatial_pattern(partner):
                full = partner.to_preview_dict(include_pattern=True)
                for key in ("spatialPattern", "stepRadiusM", "shockwaveCap", "secondary",
                            "lungeM", "wallDelayS", "estimatedFields"):
                    if key in full:
                        p_dict[key] = full[key]
            out["partner"] = p_dict

        return out


def spatial_pattern(g, scale=1.0):
    """Local metres along/across aim. Shape placement is a practice estimate.

    Emit the exact samples consumed by the simulator for replay clients.
    """
    if g.archetype == "fissure_line" and g.cascade_steps and g.shockwave_cap and g.radius_m > 0:
        radii = [(g.radius_m + i * g.step_radius_m) * scale for i in range(g.cascade_steps)]
        centre, cells = 0., []
        for radius in radii:
            centre += radius
            cells.append([round(centre, 4), round(radius, 4)])
        return dict(kind="cascade", estimatedPlacement=True, waves=cells,
                    shockwaveRadiusM=round(g.secondary_radius_m * scale, 4),
                    sourcesPerWave=g.shockwave_cap, excludeSource=True)
    if g.archetype == "wall_arc" and g.granted_effect_id == "ShieldWallPlayer" and (g.wall_length_m or 0.0) > 0:
        from .mechanic_primitives import load_verified_interactions
        rule = load_verified_interactions().get("shield_wall_slam_shatter")
        if not rule or rule.status != "verified":
            return None
        spacing = rule.pricing_constraints.default_segment_spacing_m
        count = max(1, round(g.wall_length_m / spacing))
        cells = []
        if g.wall_length_m >= 13.0:
            # Fortress I/II (`wall_is_created_in_a_circle_instead`, ~14.0 m): closed circle, not an inflated horseshoe arc.
            circ_r = g.wall_length_m / (2.0 * math.pi)
            for i in range(count):
                step = i - (count - 1) / 2
                theta = (2.0 * math.pi * i) / count
                cells.append([round(circ_r * math.cos(theta), 4), round(circ_r * math.sin(theta), 4),
                              round(math.floor(abs(step)) * g.wall_delay_s, 4)])
        elif g.wall_length_m > 7.5:
            # Ahn's Citadel (`wall_is_created_along_a_fissure_instead`, ~11.55 m): longitudinal fissure along aim line.
            seg_step = g.wall_length_m / count
            for i in range(count):
                step = i - (count - 1) / 2
                cells.append([round(step * seg_step, 4), 0.0,
                              round(math.floor(abs(step)) * g.wall_delay_s, 4)])
        else:
            for i in range(count):
                step = i - (count - 1) / 2
                angle = step * g.wall_length_m / count / 5
                cells.append([round(5 * (math.cos(angle) - 1), 4), round(5 * math.sin(angle), 4),
                              round(math.floor(abs(step)) * g.wall_delay_s, 4)])
        return dict(kind="wall", estimatedPlacement=True, segments=cells,
                    frontM=round(g.radius_m * scale, 4), nearM=round(g.secondary_radius_m * scale, 4),
                    maxHits=rule.pricing_constraints.max_overlapping_explosions_per_target)
    return None


class SkillGeometryIndex:
    """Thread-safe read-only query engine for PoE2 1.0 skill spatial geometry.

    Supports both direct SQLite (`build/game-index/game.sqlite`) and zero-sqlite3
    pre-extracted JSON snapshots (`data/cache/skill_geometry.json`) for Pyodide WASM.
    """

    def __init__(self, db_path: Path | str | None = None, *, _json_mode: bool = False):
        self._local = threading.local()
        self._lock = threading.RLock()
        self._cache: dict[tuple[int, int], BaseSkillGeometry] = {}
        self._name_to_rid: dict[str, int] = {}
        self._loaded_lookups = False
        self._skill_type_names: dict[int, str] = {}
        self._action_type_names: dict[int, str] = {}
        self._ge_label_names: dict[int, str] = {}
        self._alt_targets: dict[int, dict[str, Any]] = {}
        self._minion_types: dict[int, dict[str, Any]] = {}
        self._bounce_overrides: dict[int, dict[str, Any]] = {}
        self._projectiles_by_tail: dict[str, dict[str, Any]] = {}
        self._gem_extra_effects: dict[int, list[int]] = {}
        self._gem_tags_by_ge: dict[int, set[str]] = {}
        self._primary_player_ge_rids: list[tuple[str, int]] = []
        self._json_skills: dict[int, BaseSkillGeometry] = {}
        self._json_mode: bool = _json_mode

        if _json_mode:
            self.db_path = Path(db_path) if db_path is not None else Path("<json>")
            self._loaded_lookups = True
            return

        if sqlite3 is None:
            raise RuntimeError("sqlite3 is not available; load SkillGeometryIndex.from_json_file() instead")
        self.db_path = default_game_index_path(db_path)
        if not self.db_path.exists():
            raise FileNotFoundError(f"Game index SQLite not found at {self.db_path}")
        self._validate_and_load_lookups()

    @property
    def is_sqlite_backed(self) -> bool:
        return not self._json_mode

    @classmethod
    def empty(cls) -> SkillGeometryIndex:
        """Return an empty zero-sqlite3 index (safe fallback when neither SQLite nor JSON exists)."""
        return cls(db_path=Path("<empty>"), _json_mode=True)

    @classmethod
    def from_json_dict(cls, payload: dict[str, Any], *, source_path: Path | str | None = None) -> SkillGeometryIndex:
        """Construct a zero-sqlite3 `SkillGeometryIndex` from a `to_json_dict()` payload."""
        idx = cls(db_path=Path(source_path) if source_path else Path("<json>"), _json_mode=True)
        for raw_skill in payload.get("skills") or ():
            geo = BaseSkillGeometry.from_dict(raw_skill)
            rid = int(geo.granted_effect_rid)
            idx._json_skills[rid] = geo
            idx._primary_player_ge_rids.append((geo.skill_name, rid))
            n_name = normalized(geo.skill_name)
            if n_name and n_name not in idx._name_to_rid:
                idx._name_to_rid[n_name] = rid
            n_id = normalized(geo.granted_effect_id)
            if n_id and n_id not in idx._name_to_rid:
                idx._name_to_rid[n_id] = rid
            n_as = normalized(geo.active_skill_id)
            if n_as and n_as not in idx._name_to_rid:
                idx._name_to_rid[n_as] = rid
        for term, rid in (payload.get("aliases") or {}).items():
            if term and term not in idx._name_to_rid and int(rid) in idx._json_skills:
                idx._name_to_rid[str(term)] = int(rid)
        return idx

    @classmethod
    def from_json_file(cls, path: Path | str) -> SkillGeometryIndex:
        """Load a pre-extracted `skill_geometry.json` snapshot without `sqlite3`."""
        p = Path(path)
        payload = json.loads(p.read_text(encoding="utf-8"))
        return cls.from_json_dict(payload, source_path=p)

    def to_json_dict(self, *, level: int = 20) -> dict[str, Any]:
        """Export all player active skills into a compact JSON-serializable snapshot for Pyodide WASM."""
        skills = self.all_player_skills(level=level)
        skill_rids = {s.granted_effect_rid for s in skills}
        aliases = {k: v for k, v in self._name_to_rid.items() if v in skill_rids}
        return {
            "schemaVersion": 1,
            "level": level,
            "skillCount": len(skills),
            "skills": [s.to_dict() for s in skills],
            "aliases": aliases,
        }

    def dump_json(self, dest: Path | str, *, level: int = 20) -> Path:
        """Write `to_json_dict()` to `dest`."""
        out_path = Path(dest)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(self.to_json_dict(level=level), separators=(",", ":"), ensure_ascii=False),
            encoding="utf-8",
        )
        return out_path

    def _conn(self) -> sqlite3.Connection:
        if self._json_mode or sqlite3 is None:
            raise RuntimeError("SQLite connection unavailable in JSON/no-sqlite3 mode")
        con = getattr(self._local, "con", None)
        if con is None:
            con = sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            self._local.con = con
        return con

    def close(self) -> None:
        con = getattr(self._local, "con", None)
        if con is not None:
            con.close()
            self._local.con = None

    def _get_row(self, table: str, rid: int | None) -> dict[str, Any] | None:
        if rid is None:
            return None
        row = self._conn().execute(
            "SELECT data FROM records WHERE source=? AND rid=?", (table, rid)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def _validate_and_load_lookups(self) -> None:
        con = self._conn()
        if con.execute("PRAGMA application_id").fetchone()[0] != APP_ID:
            raise ValueError(f"Unrecognized game index: {self.db_path}")
        if con.execute("PRAGMA user_version").fetchone()[0] != FORMAT:
            raise ValueError(f"Incompatible game index version: {self.db_path}")

        def load_table(name: str) -> dict[int, dict[str, Any]]:
            return {
                r["rid"]: json.loads(r["data"])
                for r in con.execute("SELECT rid, data FROM records WHERE source=?", (name,))
            }

        self._skill_type_names = {rid: d["Id"] for rid, d in load_table("ActiveSkillType").items() if d.get("Id")}
        self._action_type_names = {rid: d["Id"] for rid, d in load_table("ActionTypes").items() if d.get("Id")}
        self._ge_label_names = {rid: d["Id"] for rid, d in load_table("GrantedEffectLabels").items() if d.get("Id")}
        self._alt_targets = load_table("AlternateSkillTargetingBehaviours")
        self._minion_types = load_table("MinionType")
        self._bounce_overrides = load_table("BallisticBounceOverride")

        # Load Projectiles indexed by normalized tail, preferring `*Player` or non-MTX base entries
        proj_table = load_table("Projectiles")
        _mtx_tokens = ("abyssal", "divine", "stygian", "buccaneer", "vampiric", "verisium", "celestial", "aurora", "delirium", "mtx")
        for rid, prow in proj_table.items():
            pid = prow.get("Id") or ""
            if not pid:
                continue
            tail = normalized(pid.rsplit("/", 1)[-1])
            if not tail:
                continue
            low = pid.lower()
            is_bad = any(tok in low for tok in _mtx_tokens) or "monster" in low or "boss" in low
            entry = {
                "rid": rid,
                "id": pid,
                "speed_raw": prow.get("ProjectileSpeed"),
                "speed_mps": round(_num(prow.get("ProjectileSpeed")) * PROJECTILE_SPEED_TO_MPS, 3),
                "collision_radius_m": round(_num(prow.get("CollisionRadius")) / 10.0, 3),
                "use_target_location": bool(prow.get("UseTargetLocation")),
                "bounce_override_idx": prow.get("BounceOverride"),
                "_is_bad": is_bad,
            }
            existing = self._projectiles_by_tail.get(tail)
            if existing is None or (existing["_is_bad"] and not is_bad):
                self._projectiles_by_tail[tail] = entry

        # Load GemTags and GemEffects -> AdditionalGrantedEffects + primary player gem registry
        gem_tags = {
            rid: (d.get("Name") or d.get("Id") or "").lower()
            for rid, d in load_table("GemTags").items()
        }
        gem_effects = load_table("GemEffects")
        base_items = load_table("BaseItemTypes")
        ge_rows = load_table("GrantedEffects")

        for geff in gem_effects.values():
            ge_rid = geff.get("GrantedEffect")
            if ge_rid is None:
                continue
            adds = [x for x in (geff.get("AdditionalGrantedEffects") or []) if x is not None]
            if adds and ge_rid not in self._gem_extra_effects:
                self._gem_extra_effects[ge_rid] = adds
            tags = {gem_tags[t] for t in (geff.get("GemTags") or []) if t in gem_tags}
            if tags:
                self._gem_tags_by_ge.setdefault(ge_rid, set()).update(tags)

        # Build player alias index (socketable SkillGems prioritized over generic GrantedEffects)
        seen_ge: set[int] = set()
        for _, sg in sorted(load_table("SkillGems").items()):
            bit_rid = sg.get("BaseItemType")
            if bit_rid is None or bit_rid not in base_items:
                continue
            gem_name = base_items[bit_rid].get("Name") or ""
            if not gem_name or gem_name.startswith("[DNT") or gem_name.startswith("[UNUSED"):
                continue
            for geff_rid in sg.get("GemEffects") or ():
                geff = gem_effects.get(geff_rid)
                if not geff:
                    continue
                ge_rid = geff.get("GrantedEffect")
                ge = ge_rows.get(ge_rid)
                if not ge or ge.get("IsSupport"):
                    continue
                n_gem = normalized(gem_name)
                if n_gem and n_gem not in self._name_to_rid:
                    self._name_to_rid[n_gem] = ge_rid
                n_id = normalized(ge.get("Id") or "")
                if n_id and n_id not in self._name_to_rid:
                    self._name_to_rid[n_id] = ge_rid
                if ge_rid not in seen_ge:
                    seen_ge.add(ge_rid)
                    self._primary_player_ge_rids.append((gem_name, ge_rid))

        # Also map all GrantedEffects.Id directly so internal IDs & AdditionalGrantedEffects resolve
        for ge_rid, ge in ge_rows.items():
            n_id = normalized(ge.get("Id") or "")
            if n_id and n_id not in self._name_to_rid:
                self._name_to_rid[n_id] = ge_rid

        self._loaded_lookups = True

    def _resolve_ge_rid(self, skill_name_or_id: str) -> int | None:
        key = normalized(skill_name_or_id)
        if not key:
            return None
        rid = self._name_to_rid.get(key)
        if rid is not None:
            return rid
        if self._json_mode:
            return None
        con = self._conn()
        row = con.execute("SELECT effect FROM gem_aliases WHERE term=? LIMIT 1", (key,)).fetchone()
        if row:
            return int(row[0])
        rows = con.execute(
            "SELECT rid, label FROM names WHERE term=? AND source='GrantedEffects'", (key,)
        ).fetchall()
        if len(rows) == 1:
            return int(rows[0][0])
        # Prefer *Player variant when multiple display names collide (e.g. monster vs player)
        for r in rows:
            ge = self._get_row("GrantedEffects", int(r[0]))
            if ge and isinstance(ge.get("Id"), str) and ge["Id"].endswith("Player"):
                return int(r[0])
        return int(rows[0][0]) if rows else None

    def _extract_ge_raw(self, ge_rid: int, level: int) -> dict[str, Any]:
        con = self._conn()
        ge = self._get_row("GrantedEffects", ge_rid)
        if ge is None:
            raise KeyError(ge_rid)
        levels = {
            int(l): int(i)
            for l, i in con.execute("SELECT level, rid FROM effect_levels WHERE effect=?", (ge_rid,))
        }
        used_lvl = level if level in levels else (max(levels) if levels else None)
        lvl_row = self._get_row("GrantedEffectsPerLevel", levels[used_lvl]) if used_lvl is not None else None

        as_rid = ge.get("ActiveSkill")
        as_row = self._get_row("ActiveSkills", as_rid) if as_rid is not None else None

        types: list[str] = []
        minion_types: list[str] = []
        action_type = ""
        alt_target: dict[str, Any] | None = None
        if as_row:
            for tid in as_row.get("ActiveSkillTypes") or ():
                tname = self._skill_type_names.get(tid)
                if tname:
                    types.append(tname)
            for tid in as_row.get("MinionActiveSkillTypes") or ():
                tname = self._skill_type_names.get(tid)
                if tname:
                    minion_types.append(tname)
            at_idx = as_row.get("ActionType")
            if at_idx is not None:
                action_type = self._action_type_names.get(at_idx, "")
            alt_idx = as_row.get("AlternateSkillTargetingBehaviour")
            if alt_idx is not None:
                alt_target = self._alt_targets.get(alt_idx)

        minion_type_id = ""
        mt_idx = ge.get("MinionType")
        if mt_idx is not None and mt_idx in self._minion_types:
            minion_type_id = self._minion_types[mt_idx].get("Id") or ""

        stat_sets: list[StatSetGeometry] = []
        ss_rids = [ge.get("StatSet"), *(ge.get("AdditionalStatSets") or ())]
        for idx0, ss_rid in enumerate(ss_rids):
            if ss_rid is None:
                continue
            ss = self._get_row("GrantedEffectStatSets", ss_rid)
            if not ss:
                continue
            lbl_idx = ss.get("Label")
            lbl = self._ge_label_names.get(lbl_idx, "") if lbl_idx is not None else ""
            rows = con.execute(
                """
                SELECT s.name, f.low
                FROM facts f JOIN stats s ON s.rid = f.stat
                WHERE f.owner='GrantedEffectStatSets' AND f.owner_id=?
                  AND (f.level IS NULL OR f.level=?)
                ORDER BY f.rowid
                """,
                (ss_rid, used_lvl),
            ).fetchall()
            stats: dict[str, Any] = {}
            for r in rows:
                stats[r["name"]] = True if r["low"] is None else r["low"]

            rad_m = round(_num(stats.get("active_skill_base_area_of_effect_radius")) / 10.0, 2)
            sec_m = round(_num(stats.get("active_skill_base_secondary_area_of_effect_radius")) / 10.0, 2)
            tert_m = round(_num(stats.get("active_skill_base_tertiary_area_of_effect_radius")) / 10.0, 2)
            n_proj = _int(stats.get("base_number_of_projectiles"), 0)
            spr_deg = _num(
                stats.get("fixed_projectile_spread") or stats.get("total_projectile_spread_angle_override"),
                0.0,
            )
            spr_rad = round(_num(stats.get("projectile_spread_radius")) / 10.0, 2)
            spr_std = _num(stats.get("projectiles_normal_distribution_spread_standard_deviation"), 0.0)
            is_term = lbl in ("Slam", "FinalStrike", "FourthStrike", "FinalSpike", "Explosion") or (
                idx0 > 0 and stats.get("display_statset_hide_usage_stats") is True and rad_m > 0.0
            )
            stat_sets.append(
                StatSetGeometry(
                    index=idx0 + 1,
                    id=ss.get("Id") or "",
                    label=lbl,
                    radius_m=rad_m,
                    secondary_radius_m=sec_m,
                    tertiary_radius_m=tert_m,
                    projectiles=n_proj,
                    spread_deg=spr_deg,
                    spread_radius_m=spr_rad,
                    spread_std_dev=spr_std,
                    is_terminal=is_term,
                    stats=stats,
                )
            )

        return {
            "ge_rid": ge_rid,
            "ge": ge,
            "lvl_row": lvl_row,
            "as_row": as_row,
            "types": types,
            "minion_types": minion_types,
            "action_type": action_type,
            "alt_target": alt_target,
            "minion_type_id": minion_type_id,
            "stat_sets": stat_sets,
        }

    def _lookup_projectile(self, skill_name: str, ge_id: str, extra_ge_ids: list[str]) -> dict[str, Any] | None:
        cands: list[str] = []
        for raw in (ge_id, *extra_ge_ids, skill_name):
            if not raw:
                continue
            stripped = re.sub(r"(AmmoPlayer|TriggeredPlayer|Player)$", "", raw)
            cands.extend([
                normalized(raw),
                normalized(stripped + "Player"),
                normalized(stripped),
            ])
        for c in cands:
            if c and c in self._projectiles_by_tail:
                return self._projectiles_by_tail[c]
        return None

    def _build_base_geometry(self, ge_rid: int, level: int, display_name_override: str | None = None) -> BaseSkillGeometry:
        raw = self._extract_ge_raw(ge_rid, level)
        ge = raw["ge"]
        as_row = raw["as_row"]
        skill_name = display_name_override or (as_row.get("DisplayedName") if as_row else None) or ge.get("Id") or ""

        # Load any AdditionalGrantedEffects (e.g. Crossbow firing skill, Totem autonomous slam, Minion command)
        extra_bundles = [
            self._extract_ge_raw(arid, level)
            for arid in self._gem_extra_effects.get(ge_rid, ())
        ]

        types_list = list(raw["types"])
        types_set = set(types_list)
        is_crossbow_ammo = "CrossbowAmmoSkill" in types_set and bool(extra_bundles)

        # For CrossbowAmmoSkill loaders, the damaging firing skill lives in extra_bundles[0]
        eff_raw = extra_bundles[0] if is_crossbow_ammo else raw
        if is_crossbow_ammo:
            for t in eff_raw["types"]:
                if t not in types_set:
                    types_list.append(t)
                    types_set.add(t)

        # Preserve StatSet[0] as authoritative primary stats; never let secondary StatSets clobber SS0
        stat_sets: list[StatSetGeometry] = list(eff_raw["stat_sets"])
        primary_stats: dict[str, Any] = dict(stat_sets[0].stats) if stat_sets else {}
        # Union-fill ONLY missing keys from secondary statSets for classification flags (keeping SS0 values intact)
        classify_stats: dict[str, Any] = dict(primary_stats)
        for ss in stat_sets[1:]:
            for k, v in ss.stats.items():
                if k not in classify_stats:
                    classify_stats[k] = v

        # Check Hit / DoT across primary and extra effects
        extra_types: set[str] = set()
        for eb in extra_bundles:
            extra_types.update(eb["types"])
        is_hit = bool((types_set | extra_types) & {"Hit", "DamageOverTime"})
        is_persistent = bool(types_set & {"Persistent", "HasReservation", "Herald", "Aura"})
        is_channel = "Channel" in types_set

        stat_set_labels = tuple(ss.label for ss in stat_sets if ss.label)
        archetype = _classify_archetype(
            types_set,
            classify_stats,
            action_type=eff_raw["action_type"] or raw["action_type"],
            minion_type=eff_raw["minion_type_id"] or raw["minion_type_id"] or None,
            stat_set_labels=stat_set_labels,
            is_hit=is_hit,
        )

        # Resolve terminal statSet (1-indexed PoB index) for charge-slams / multi-part finishers
        terminal_ss = 1
        if len(stat_sets) >= 2:
            if archetype == "charge_slam" and stat_sets[1].radius_m > 0.0:
                terminal_ss = 2
            else:
                final_idx = _int(primary_stats.get("statset_index_for_final_animation_combo_index"), 0)
                if final_idx > 0 and final_idx < len(stat_sets):
                    terminal_ss = final_idx + 1
                elif any(ss.is_terminal for ss in stat_sets[1:]):
                    for ss in stat_sets[1:]:
                        if ss.is_terminal:
                            terminal_ss = ss.index
                            break

        # Base radii (metres) — never let SS1 overwrite SS0, except Totem/Minion inheriting from AdditionalGrantedEffects
        base_rad_m = stat_sets[0].radius_m if stat_sets else 0.0
        sec_rad_m = stat_sets[0].secondary_radius_m if stat_sets else 0.0
        tert_rad_m = stat_sets[0].tertiary_radius_m if stat_sets else 0.0
        if sec_rad_m <= 0.0:
            # A Rolling Slam is paid for the damage of its second slam, so that one's radius goes first.
            for ss in sorted(stat_sets[1:], key=lambda ss: ss.label != "DSSecondImpact"):
                if ss.secondary_radius_m > 0.0:
                    sec_rad_m = ss.secondary_radius_m
                    break
                if ss.radius_m > 0.0 and ss.radius_m != base_rad_m:
                    sec_rad_m = ss.radius_m
                    break

        # Totem / Trap inherits primary payload radius & stats from AdditionalGrantedEffects[0]
        if archetype in ("totem_summon", "ground_hazard") and extra_bundles and (
            "SummonsTotem" in types_set or "ThrowsTrap" in types_set
        ):
            eb0 = extra_bundles[0]
            if eb0["stat_sets"]:
                if base_rad_m <= 0.0 and eb0["stat_sets"][0].radius_m > 0.0:
                    base_rad_m = eb0["stat_sets"][0].radius_m
                if sec_rad_m <= 0.0 and eb0["stat_sets"][0].secondary_radius_m > 0.0:
                    sec_rad_m = eb0["stat_sets"][0].secondary_radius_m
                if base_rad_m <= 0.0 and len(eb0["stat_sets"]) > 1 and eb0["stat_sets"][1].radius_m > 0.0:
                    base_rad_m = eb0["stat_sets"][1].radius_m

        # Minion inherits command search radius if no primary radius
        minion_extra_stats: dict[str, Any] = {}
        if archetype == "minion_pack" and extra_bundles:
            eb0 = extra_bundles[0]
            if eb0["stat_sets"]:
                minion_extra_stats = eb0["stat_sets"][0].stats
                cmd_r = round(_num(minion_extra_stats.get("command_minion_target_ally_search_radius")) / 10.0, 2)
                if base_rad_m <= 0.0 and cmd_r > 0.0:
                    base_rad_m = cmd_r

        # Stage-scaling radius (e.g. Flameblast, Shard of Winter)
        radius_per_stage_m = round(
            _num(
                primary_stats.get("vaal_flameblast_radius_+_per_stage")
                or primary_stats.get("winter_fusillade_radius_+_per_stage")
            )
            / 10.0,
            2,
        )
        max_stages = _int(
            primary_stats.get("flameblast_maximum_stages")
            or primary_stats.get("winter_fusillade_maximum_number_of_stages")
            or primary_stats.get("incinerate_maximum_stages")
        )

        # Projectile metadata from `Projectiles.datc64`
        estimated: set[str] = set()
        proj_rec = self._lookup_projectile(
            skill_name,
            eff_raw["ge"].get("Id") or "",
            [eb["ge"].get("Id") or "" for eb in extra_bundles],
        )
        proj_speed_mps = proj_rec["speed_mps"] if proj_rec else 0.0
        proj_coll_m = proj_rec["collision_radius_m"] if proj_rec else 0.0
        bounce_override = ""
        bounces = 0
        if proj_rec and proj_rec.get("bounce_override_idx") is not None:
            bo = self._bounce_overrides.get(proj_rec["bounce_override_idx"])
            if bo:
                bounce_override = bo.get("Id") or ""
                b_lim = _int(bo.get("BounceLimit"), 0)
                if b_lim > 0:
                    bounces = b_lim
                else:
                    bounces = 2
                    estimated.add("bounces")
        if bounces <= 0 and (archetype == "ballistic_grenade" or primary_stats.get("ballistic_projectiles_always_bounce") is True):
            explicit_chains = _int(primary_stats.get("number_of_chains"), 0)
            if explicit_chains > 0:
                bounces = explicit_chains
            else:
                bounces = 2
                estimated.add("bounces")

        # Generic projectile speed fallback by weapon/skill class when Projectiles.datc64 uses shared ammo
        if proj_speed_mps <= 0.0 and archetype in ("straight_projectile", "ballistic_grenade"):
            if archetype == "ballistic_grenade":
                proj_speed_mps = round(800 * PROJECTILE_SPEED_TO_MPS, 3)  # standard grenade speed
                estimated.add("projSpeedMps")
            elif "Bow" in types_set:
                proj_speed_mps = round(3260 * PROJECTILE_SPEED_TO_MPS, 3)  # DefaultArrow
                estimated.add("projSpeedMps")
            elif "CrossbowSkill" in types_set or "CrossbowAmmoSkill" in types_set:
                proj_speed_mps = round(2800 * PROJECTILE_SPEED_TO_MPS, 3)  # standard bolt
                estimated.add("projSpeedMps")
            elif "Spear" in types_set:
                proj_speed_mps = round(2500 * PROJECTILE_SPEED_TO_MPS, 3)  # SpearThrow
                estimated.add("projSpeedMps")

        # Base projectiles & spread
        base_proj = _int(
            primary_stats.get("base_number_of_projectiles")
            or primary_stats.get("blood_tendrils_beam_count"),
            0,
        )
        if base_proj <= 0:
            base_proj = 1
        projectiles_fixed = primary_stats.get("number_of_projectiles_cannot_be_modified") is True
        spread_deg = _num(
            primary_stats.get("fixed_projectile_spread")
            or primary_stats.get("total_projectile_spread_angle_override")
            or primary_stats.get("active_skill_cone_angle")
            or primary_stats.get("exsanguinate_angle")
            or primary_stats.get("blood_dash_slash_cone_angle")
            or primary_stats.get("disengage_cone_angle")
            or primary_stats.get("rune_hazard_cone_angle"),
            0.0,
        )
        spread_std_dev = _num(primary_stats.get("projectiles_normal_distribution_spread_standard_deviation"), 0.0)
        cone_angle_deg = _num(
            primary_stats.get("active_skill_cone_angle")
            or primary_stats.get("exsanguinate_angle")
            or primary_stats.get("blood_dash_slash_cone_angle")
            or primary_stats.get("disengage_cone_angle"),
            0.0,
        )

        # Pierce / chain / fork / shotgun
        pierce = -1 if primary_stats.get("always_pierce") is True else 0
        if primary_stats.get("cannot_pierce") is True:
            pierce = 0
        chain = _int(primary_stats.get("number_of_chains"), 0)
        if primary_stats.get("base_projectiles_cannot_chain") is True:
            chain = 0
        fork = False
        can_shotgun = primary_stats.get("projectiles_can_shotgun") is True or "Merging" in types_set

        # Cascades / fissures / combo steps / walls
        cascade_steps = _int(
            primary_stats.get("sunder_wave_max_steps") or primary_stats.get("blood_slash_number_of_waves"),
            0,
        )
        step_radius_m = round(_num(primary_stats.get("sunder_wave_radius_+_per_step")) / 10.0, 2)
        shockwave_cap = _int(primary_stats.get("sunder_shockwave_limit_per_cascade"), 0)
        fissure_count = _int(
            primary_stats.get("base_number_of_fissures")
            or primary_stats.get("number_of_branching_fissures")
            or primary_stats.get("volcanic_fissure_base_maximum_number_of_fissures"),
            0,
        )
        combo_steps = 0
        if "PerformsFinalStrike" in types_set:
            f_idx = _int(primary_stats.get("statset_index_for_final_animation_combo_index"), 0)
            t_idx = _int(primary_stats.get("statset_index_for_third_animation_combo_index"), 0)
            if f_idx >= 2 and t_idx >= 1:
                combo_steps = 4
            elif len(stat_sets) >= 2:
                combo_steps = 3

        wall_length_m = round(_num(primary_stats.get("wall_maximum_length")) / 10.0, 2)
        wall_delay_s = round(_num(primary_stats.get("wall_expand_delay_ms")) / 1000.0, 3)
        wall_limit = _int(primary_stats.get("base_number_of_shield_walls_allowed"), 0)
        if wall_limit <= 0 and archetype == "wall_arc":
            wall_limit = 1
        object_max_life = _int(
            primary_stats.get("shield_wall_maximum_life") or primary_stats.get("frost_wall_maximum_life"),
            0,
        )
        wall_segments = 0
        if archetype == "wall_arc" and wall_length_m > 0.0:
            ss0_sec_m = stat_sets[0].secondary_radius_m if stat_sets else 0.0
            seg_w = max(0.85, ss0_sec_m * 0.85) if ss0_sec_m > 0.0 else 0.95
            wall_segments = max(2, int(round(wall_length_m / seg_w)))
            estimated.add("wallSegments")

        # Timing, delays, cooldown, duration (seconds)
        lvl_row = eff_raw["lvl_row"] or raw["lvl_row"] or {}
        cast_time_s = round(_num(eff_raw["ge"].get("CastTime")) / 1000.0, 3)
        attack_time_s = round(_num(lvl_row.get("AttackTime")) / 1000.0, 3)
        attack_speed_mult_pct = _num(lvl_row.get("AttackSpeedMultiplier"), 0.0)
        attack_time_override_s = round(_num(primary_stats.get("active_skill_base_attack_time_override")) / 1000.0, 3)
        attack_speed_unmodifiable = primary_stats.get("attack_speed_cannot_be_modified") is True
        cooldown_s = round(_num(lvl_row.get("Cooldown")) / 1000.0, 3)
        if cooldown_s <= 0.0 and raw["lvl_row"]:
            cooldown_s = round(_num(raw["lvl_row"].get("Cooldown")) / 1000.0, 3)

        fall_delay_s = round(
            _num(
                primary_stats.get("comet_fall_time_ms")
                or primary_stats.get("skill_unscalable_fall_time_ms")
                or primary_stats.get("rain_hit_delay_ms")
            )
            / 1000.0,
            3,
        )
        fuse_s = round(
            _num(
                primary_stats.get("base_skill_detonation_time")
                or primary_stats.get("explosion_delay_ms")
                or primary_stats.get("aftershock_delay_ms")
                or primary_stats.get("curse_delay_duration_ms")
                or primary_stats.get("rune_hazard_detonate_time_ms")
                or primary_stats.get("blood_boil_explosion_delay_ms")
            )
            / 1000.0,
            3,
        )
        duration_s = round(
            _num(
                primary_stats.get("base_skill_effect_duration")
                or primary_stats.get("base_totem_duration")
                or primary_stats.get("skill_jagged_ground_base_duration_ms")
            )
            / 1000.0,
            3,
        )
        min_channel_s = round(_num(primary_stats.get("base_minimum_channel_time_ms")) / 1000.0, 3)
        min_use_time_s = round(_num(primary_stats.get("skill_minimum_use_time_ms")) / 1000.0, 3)
        added_time_by_dist_s = round(_num(primary_stats.get("skill_added_attack_time_by_distance_ms")) / 1000.0, 3)

        # Motion & travel (metres, m/s)
        lunge_m = round(
            _num(
                primary_stats.get("base_melee_dash_range")
                or primary_stats.get("moving_melee_conditional_step_distance")
                or primary_stats.get("melee_conditional_step_distance")
                or primary_stats.get("blink_travel_distance")
            )
            / 10.0,
            2,
        )
        backflip_m = round(_num(primary_stats.get("range_backflip_conditional_distance")) / 10.0, 2)
        charge_speed_mps = round(_num(primary_stats.get("shield_charge_base_movement_speed")) / 10.0, 2)
        extra_dist_m = round(_num(primary_stats.get("shield_charge_extra_distance")) / 10.0, 2)
        leap_thresh_m = round(_num(primary_stats.get("leap_slam_animation_distance_threshold")) / 10.0, 2)

        travel = ""
        if archetype == "flicker_blink":
            travel = "blink"
        elif archetype == "charge_slam":
            travel = "charge"
        elif archetype == "leap_travel":
            travel = "leap"
        elif backflip_m > 0.0 and "Movement" in types_set:
            travel = "backflip"
        elif lunge_m >= 1.0 and archetype in ("melee_strike_step", "slam_aoe", "fissure_line"):
            travel = "lunge"
        elif backflip_m > 0.0:
            travel = "backflip"

        air_time_s = 0.0
        if archetype == "leap_travel":
            if min_use_time_s > 0.0:
                air_time_s = round(max(0.35, min_use_time_s), 3)
            else:
                air_time_s = round(max(0.35, added_time_by_dist_s * 0.8), 3)
                estimated.add("airTimeS")

        # Movement multiplier while performing action
        move_pen = primary_stats.get("movement_speed_+%_final_while_performing_action")
        if move_pen is not None and not isinstance(move_pen, bool):
            move_mult = round(max(0.0, 1.0 + _num(move_pen) / 100.0), 3)
        elif "UsableWhileMoving" in types_set or primary_stats.get("can_perform_skill_while_moving") is True:
            move_mult = 0.5
            estimated.add("moveMult")
        elif archetype in ("charge_slam", "leap_travel", "flicker_blink"):
            move_mult = 1.0
        else:
            move_mult = 0.0  # rooted during windup/swing

        # Summon count & burst/flicker charges
        summon_count = _int(primary_stats.get("base_number_of_totems_allowed"), 0)
        if summon_count <= 0 and archetype == "totem_summon":
            summon_count = 1
            estimated.add("summonCount")
        elif summon_count <= 0 and archetype == "minion_pack":
            explicit_init = _int(primary_stats.get("skill_desired_initial_amount"), 0)
            if explicit_init > 0:
                summon_count = explicit_init
            else:
                summon_count = 4
                estimated.add("summonCount")

        hits_per_charge = 0
        setup_s = 0.0
        flicker_extra = _int(primary_stats.get("flicker_strike_additional_flickers_from_power_charges"), 0)
        if flicker_extra > 0:
            hits_per_charge = 1 + flicker_extra
            setup_s = 0.45
            estimated.add("setupS")

        # Effective base range (metres)
        alt_max_m = round(_num((eff_raw["alt_target"] or raw["alt_target"] or {}).get("MaxDistance")) / 10.0, 2)
        proj_max_m = round(_num(primary_stats.get("projectile_maximum_range_override")) / 10.0, 2)
        totem_range_m = round(_num(primary_stats.get("base_totem_range")) / 10.0, 2)
        act_dist_m = round(_num(primary_stats.get("attack_maximum_action_distance_+")) / 10.0, 2)
        weapon_range_m = round(_num(primary_stats.get("main_hand_weapon_range_+")) / 10.0, 2)
        melee_range_plus_m = round(_num(primary_stats.get("melee_range_+")) / 10.0, 2)

        if archetype == "totem_summon":
            if totem_range_m > 0.0:
                base_range_m = totem_range_m
            elif alt_max_m > 0.0:
                base_range_m = alt_max_m
            else:
                base_range_m = 6.0
                estimated.add("rangeM")
        elif archetype == "minion_pack":
            base_range_m = 8.0 if "Projectile" in raw["minion_types"] else 5.5
            estimated.add("rangeM")
        elif archetype == "straight_projectile":
            tendril_max_m = round(
                _num(
                    primary_stats.get("exsanguinate_base_secondary_distance")
                    or primary_stats.get("exsanguinate_base_distance")
                )
                / 10.0,
                2,
            )
            if proj_max_m > 0.0:
                base_range_m = proj_max_m
            elif tendril_max_m > 0.0:
                base_range_m = tendril_max_m
            elif weapon_range_m > 0.0:
                base_range_m = weapon_range_m
            elif alt_max_m > 0.0:
                base_range_m = max(alt_max_m, 9.0)
                if alt_max_m < 9.0:
                    estimated.add("rangeM")
            else:
                base_range_m = 12.0
                estimated.add("rangeM")
        elif archetype == "ballistic_grenade":
            magma_r = round(_num(primary_stats.get("magma_orb_target_distance_absolute_maximum")) / 10.0, 2)
            if magma_r > 0.0:
                base_range_m = magma_r
            elif alt_max_m > 0.0:
                base_range_m = alt_max_m
            else:
                base_range_m = 7.5
                estimated.add("rangeM")
        elif archetype == "sky_drop":
            # Half a metre is the leeway around the cursor (Rain of Arrows, Toxic Growth), not the reach of a bow.
            if alt_max_m > 1.0:
                base_range_m = alt_max_m
            else:
                base_range_m = 7.5
                estimated.add("rangeM")
        elif archetype == "wall_arc":
            if "Spell" in types_set:
                if alt_max_m >= 6.0:
                    base_range_m = alt_max_m
                else:
                    base_range_m = 6.0
                    estimated.add("rangeM")
            elif base_rad_m > 0.0:
                base_range_m = base_rad_m
            elif alt_max_m > 0.0:
                base_range_m = alt_max_m
            else:
                base_range_m = 5.0
                estimated.add("rangeM")
        elif archetype == "charge_slam":
            if act_dist_m > 0.0:
                base_range_m = act_dist_m
            else:
                base_range_m = 4.5
                estimated.add("rangeM")
        elif archetype == "leap_travel":
            if alt_max_m > 0.0 or act_dist_m > 0.0 or leap_thresh_m > 0.0:
                base_range_m = max(alt_max_m, act_dist_m, leap_thresh_m * 2.0)
            else:
                base_range_m = 6.0
                estimated.add("rangeM")
        elif archetype == "flicker_blink":
            if alt_max_m > 0.0 or lunge_m > 0.0:
                base_range_m = max(alt_max_m, lunge_m)
            else:
                base_range_m = 6.5
                estimated.add("rangeM")
        elif archetype == "channel_beam":
            if base_rad_m > 0.0 or alt_max_m > 0.0:
                base_range_m = max(base_rad_m, alt_max_m)
            else:
                base_range_m = 5.5
                estimated.add("rangeM")
        elif archetype == "fissure_line":
            if act_dist_m > 0.0 or (cascade_steps > 0 and base_rad_m > 0.0):
                base_range_m = max(act_dist_m, base_rad_m * max(1, cascade_steps))
            else:
                base_range_m = 5.0
                estimated.add("rangeM")
        elif archetype == "ground_hazard":
            if alt_max_m > 0.0 or act_dist_m > 0.0 or base_rad_m > 0.0:
                base_range_m = max(alt_max_m, act_dist_m, base_rad_m)
            else:
                base_range_m = 6.0
                estimated.add("rangeM")
        elif archetype == "nova_ring":
            if base_rad_m > 0.0:
                base_range_m = base_rad_m
            else:
                base_range_m = 2.5
                estimated.add("rangeM")
        elif archetype == "slam_aoe":
            if base_rad_m > 0.0 or act_dist_m > 0.0:
                base_range_m = max(base_rad_m + max(0.0, lunge_m), act_dist_m)
            else:
                base_range_m = 2.5
                estimated.add("rangeM")
        elif archetype == "melee_strike_step":
            base_range_m = round(1.8 + max(0.0, melee_range_plus_m) + max(0.0, act_dist_m) * 0.5, 2)
            # Base 1.8m weapon reach is an archetype default when no weapon RangeMax is attached
            estimated.add("rangeM")
        else:
            base_range_m = max(alt_max_m, base_rad_m)

        # Secondary payload descriptor (zero skill names — purely from unconditional SS1..N or AdditionalGrantedEffects)
        # Skip conditional Infusion alternate variants (e.g. FireInfused / LightningInfused) which require infusion consumption.
        secondary: dict[str, Any] | None = None
        if len(stat_sets) >= 2:
            ss1 = stat_sets[1]
            if not ss1.label.endswith("Infused"):
                if ss1.projectiles > 1:
                    secondary = {
                        "kind": "shard_cone" if ss1.spread_deg > 0.0 else "split_bolts",
                        "count": ss1.projectiles,
                        "radiusM": ss1.spread_radius_m or ss1.radius_m or base_rad_m,
                    }
                elif ss1.secondary_radius_m > 0.0 or ss1.radius_m > 0.0:
                    sec_kind = (
                        "aftershock"
                        if ss1.label in ("Shockwave", "Slam") or "Slam" in types_set
                        else ("hazard" if "Ground" in ss1.label or "Cloud" in ss1.label else "explosion")
                    )
                    secondary = {
                        "kind": sec_kind,
                        "radiusM": ss1.secondary_radius_m or ss1.radius_m,
                    }
        elif archetype == "totem_summon" and base_rad_m > 0.0:
            secondary = {"kind": "aftershock", "radiusM": base_rad_m}
        elif archetype == "minion_pack" and "Area" in raw["minion_types"] and base_rad_m > 0.0:
            secondary = {"kind": "explosion", "radiusM": base_rad_m}

        # Flag missing spatial/timing data transparently for audit_coverage()
        missing: list[str] = []
        if is_hit and archetype not in ("utility_buff", "minion_pack"):
            has_any_rad = base_rad_m > 0.0 or sec_rad_m > 0.0 or radius_per_stage_m > 0.0 or wall_length_m > 0.0
            if not has_any_rad and archetype not in ("straight_projectile", "melee_strike_step", "flicker_blink"):
                missing.append("radius")
            elif not has_any_rad:
                missing.append("explicit_radius_stat")
            if cast_time_s <= 0.0 and attack_time_s <= 0.0 and cooldown_s <= 0.0 and attack_time_override_s <= 0.0:
                missing.append("timing")
            if archetype in ("straight_projectile", "ballistic_grenade") and proj_rec is None and "blood_tendrils_beam_count" not in primary_stats:
                missing.append("projectile_dat_row")

        gem_tags = self._gem_tags_by_ge.get(ge_rid, set())
        weapon = _normalize_weapon_tag(None, types_set, gem_tags)
        element = _infer_element(types_set, primary_stats, archetype)

        return BaseSkillGeometry(
            skill_name=skill_name,
            granted_effect_id=ge.get("Id") or "",
            granted_effect_rid=ge_rid,
            active_skill_id=(as_row.get("Id") if as_row else "") or "",
            action_type=eff_raw["action_type"] or raw["action_type"],
            archetype=archetype,
            element=element,
            weapon=weapon,
            active_skill_types=tuple(types_list),
            minion_skill_types=tuple(raw["minion_types"]),
            is_hit=is_hit,
            is_persistent=is_persistent,
            is_channel=is_channel,
            is_crossbow_ammo=is_crossbow_ammo,
            base_radius_m=round(base_rad_m, 2),
            secondary_radius_m=round(sec_rad_m, 2),
            tertiary_radius_m=round(tert_rad_m, 2),
            base_range_m=round(base_range_m, 2),
            alt_target_max_dist_m=alt_max_m,
            cone_angle_deg=round(cone_angle_deg, 1),
            radius_per_stage_m=radius_per_stage_m,
            max_stages=max_stages,
            base_projectiles=base_proj,
            proj_speed_mps=round(proj_speed_mps, 2),
            proj_collision_radius_m=round(proj_coll_m, 2),
            spread_deg=round(spread_deg, 1),
            spread_std_dev=round(spread_std_dev, 2),
            pierce=pierce,
            chain=chain,
            fork=fork,
            bounces=bounces,
            bounce_override=bounce_override,
            can_shotgun=can_shotgun,
            projectiles_fixed=projectiles_fixed,
            cascade_steps=cascade_steps,
            step_radius_m=step_radius_m,
            shockwave_cap=shockwave_cap,
            fissure_count=fissure_count,
            combo_steps=combo_steps,
            wall_length_m=wall_length_m,
            wall_delay_s=wall_delay_s,
            wall_segments=wall_segments,
            wall_limit=wall_limit,
            object_max_life=object_max_life,
            cast_time_s=cast_time_s,
            attack_time_s=attack_time_s,
            attack_speed_mult_pct=attack_speed_mult_pct,
            attack_time_override_s=attack_time_override_s,
            attack_speed_unmodifiable=attack_speed_unmodifiable,
            fall_delay_s=fall_delay_s,
            fuse_s=fuse_s,
            cooldown_s=cooldown_s,
            duration_s=duration_s,
            min_channel_s=min_channel_s,
            min_use_time_s=min_use_time_s,
            added_time_by_dist_s=added_time_by_dist_s,
            travel=travel,
            lunge_m=lunge_m,
            backflip_m=backflip_m,
            charge_speed_mps=charge_speed_mps,
            extra_dist_m=extra_dist_m,
            air_time_s=air_time_s,
            move_mult=move_mult,
            summon_count=summon_count,
            hits_per_charge=hits_per_charge,
            setup_s=setup_s,
            terminal_stat_set=terminal_ss,
            stat_sets=tuple(stat_sets),
            secondary=secondary,
            missing_fields=tuple(missing),
            estimated_fields=tuple(sorted(estimated)),
        )

    def base_geometry(self, skill_name_or_id: str, *, level: int = 20) -> BaseSkillGeometry | None:
        """Return unscaled `BaseSkillGeometry` for a gem display name or `GrantedEffects.Id`."""
        ge_rid = self._resolve_ge_rid(skill_name_or_id)
        if ge_rid is None:
            return None
        if self._json_mode:
            return self._json_skills.get(ge_rid)
        cache_key = (ge_rid, level)
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached is not None:
                return cached
        # Find canonical display name from player gems if available
        disp = None
        for gname, grid in self._primary_player_ge_rids:
            if grid == ge_rid:
                disp = gname
                break
        geo = self._build_base_geometry(ge_rid, level, display_name_override=disp)
        with self._lock:
            self._cache[cache_key] = geo
        return geo

    def resolve(
        self,
        skill_name_or_id: str,
        *,
        level: int = 20,
        eval_stats: Any = None,
        witness: Any = None,
        **overrides: Any,
    ) -> ResolvedSkillGeometry | None:
        """Return build-scaled `ResolvedSkillGeometry` for a skill."""
        base = self.base_geometry(skill_name_or_id, level=level)
        if base is None:
            return None
        return base.resolve(eval_stats=eval_stats, witness=witness, **overrides)

    def all_player_skills(self, *, level: int = 20) -> list[BaseSkillGeometry]:
        """Return `BaseSkillGeometry` for all active player skills in `SkillGems`."""
        if self._json_mode:
            return [self._json_skills[rid] for _, rid in self._primary_player_ge_rids if rid in self._json_skills]
        results: list[BaseSkillGeometry] = []
        for gname, ge_rid in self._primary_player_ge_rids:
            cache_key = (ge_rid, level)
            with self._lock:
                geo = self._cache.get(cache_key)
            if geo is None:
                geo = self._build_base_geometry(ge_rid, level, display_name_override=gname)
                with self._lock:
                    self._cache[cache_key] = geo
            results.append(geo)
        return results

    def audit_coverage(self, *, level: int = 20) -> dict[str, Any]:
        """Compute full player-skill coverage statistics and flag missing radius/travel/timing data."""
        skills = self.all_player_skills(level=level)
        by_arch = Counter(s.archetype for s in skills)
        damaging = [s for s in skills if s.is_hit and s.archetype != "utility_buff"]
        missing_radius = [
            {"name": s.skill_name, "id": s.granted_effect_id, "archetype": s.archetype}
            for s in damaging
            if "radius" in s.missing_fields
        ]
        missing_explicit_radius = [
            {"name": s.skill_name, "id": s.granted_effect_id, "archetype": s.archetype}
            for s in damaging
            if "explicit_radius_stat" in s.missing_fields
        ]
        missing_timing = [
            {"name": s.skill_name, "id": s.granted_effect_id, "archetype": s.archetype}
            for s in damaging
            if "timing" in s.missing_fields
        ]
        missing_proj_dat = [
            {"name": s.skill_name, "id": s.granted_effect_id, "archetype": s.archetype}
            for s in damaging
            if "projectile_dat_row" in s.missing_fields
        ]
        covered_radius_pct = round(
            100.0 * (len(damaging) - len(missing_radius)) / max(1, len(damaging)), 2
        )
        covered_timing_pct = round(
            100.0 * (len(damaging) - len(missing_timing)) / max(1, len(damaging)), 2
        )
        est_field_counts = Counter(
            field for s in skills for field in s.estimated_fields
        )
        skills_with_est = sum(1 for s in skills if s.estimated_fields)
        return {
            "db_path": str(self.db_path),
            "total_player_skills": len(skills),
            "damaging_skills": len(damaging),
            "utility_skills": by_arch.get("utility_buff", 0),
            "archetype_counts": dict(sorted(by_arch.items(), key=lambda kv: (-kv[1], kv[0]))),
            "archetypes_populated": sum(1 for a in DELIVERY_ARCHETYPES if by_arch.get(a, 0) > 0),
            "delivery_archetypes_total": len(DELIVERY_ARCHETYPES),
            "damaging_radius_coverage_pct": covered_radius_pct,
            "damaging_timing_coverage_pct": covered_timing_pct,
            "missing_radius_non_single_target": missing_radius,
            "missing_explicit_radius_single_target_or_proj": missing_explicit_radius,
            "missing_timing": missing_timing,
            "missing_projectile_dat_row": missing_proj_dat,
            "estimated_field_counts": dict(sorted(est_field_counts.items(), key=lambda kv: (-kv[1], kv[0]))),
            "skills_with_estimated_fields": skills_with_est,
        }


_DEFAULT_INDEX_LOCK = threading.Lock()
_DEFAULT_INDEX: SkillGeometryIndex | None = None


def get_skill_geometry_index(db_path: Path | str | None = None) -> SkillGeometryIndex:
    """Return a cached thread-safe `SkillGeometryIndex` singleton.

    Prefers `game.sqlite` when `sqlite3` and the local database are available,
    falling back automatically to pre-extracted `skill_geometry.json` (repo cache,
    Pyodide `/meta/data/cache/`, or the bundled package snapshot) and finally to an
    empty index with a one-time `RuntimeWarning` so callers never crash.
    """
    global _DEFAULT_INDEX
    if db_path is not None:
        target = Path(db_path)
        if target.suffix.lower() == ".json":
            return SkillGeometryIndex.from_json_file(target)
        return SkillGeometryIndex(target)

    with _DEFAULT_INDEX_LOCK:
        if _DEFAULT_INDEX is not None:
            return _DEFAULT_INDEX
        if sqlite3 is not None:
            target = default_game_index_path()
            if target.exists():
                idx = SkillGeometryIndex(target)
                _DEFAULT_INDEX = idx
                return idx
        json_path = default_skill_geometry_json_path()
        if json_path is not None:
            idx = SkillGeometryIndex.from_json_file(json_path)
            _DEFAULT_INDEX = idx
            return idx
        warnings.warn(
            "No skill area data found, so map results use rough guesses from gem tags. Build the game index "
            "(docs/research/local-game-index.md) or set POE2_GAME_INDEX_DB.", RuntimeWarning, stacklevel=2)
        idx = SkillGeometryIndex.empty()
        _DEFAULT_INDEX = idx
        return idx


def has_skill_area_data() -> bool:
    """Whether real skill areas are installed. Without them the map simulation guesses from gem tags."""
    return (sqlite3 is not None and default_game_index_path().exists()) or default_skill_geometry_json_path() is not None


def resolve_skill_geometry(
    skill_name_or_id: str,
    *,
    level: int = 20,
    eval_stats: Any = None,
    witness: Any = None,
    db_path: Path | str | None = None,
    **overrides: Any,
) -> ResolvedSkillGeometry | None:
    """Convenience entry point to resolve a skill's geometry from the local PoE2 1.0 index."""
    try:
        idx = get_skill_geometry_index(db_path=db_path)
    except (FileNotFoundError, ValueError, RuntimeError):
        return None
    shape = idx.resolve(skill_name_or_id, level=level, eval_stats=eval_stats, witness=witness, **overrides)
    if shape is not None and getattr(eval_stats, "skill_flags", {}).get("toads"):
        # Cast from the range of the curse, burst with the area of a toad.
        burst = idx.resolve(TOAD_BURST, level=level, eval_stats=eval_stats, **overrides)
        return replace(burst, range_m=shape.range_m) if burst is not None else None
    return shape
