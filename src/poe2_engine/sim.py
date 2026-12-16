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
from dataclasses import dataclass, field
from typing import Any

from poe2_engine.data_extractor import GemInfo, load_game_constants
from poe2_engine.pob_runtime import BuildStats, EvaluationResult
from poe2_engine.scoring import honest_meta_dps_multiplier, normalize_playstyle, realized_cycle_dps_multiplier


def _monster_accuracy(level: int, fallback: float) -> float:
    """Resolve monster accuracy for `level` from live-extracted `constants.json`."""
    acc_map = load_game_constants().get("monsterAccuracyByLevel") or {}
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


@dataclass(frozen=True)
class MapProfile:
    name: str
    num_packs: int
    mobs_per_pack: int
    mob_hp: float
    num_rares: int
    rare_hp: float
    distance_between_packs: float  # meters between packs; PoE2 base moveSpeedMod 1.0 = 3.7 m/s
    pack_dps_incoming: float
    rare_burst_hit: float
    boss_profile: BossProfile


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
    ),
    "map_boss_t10": BossProfile(
        name="T10 Waystone Boss",
        hp=950_000.0,
        hit_interval=1.35,
        base_phys_hit=1_150.0,
        base_ele_hit=1_850.0,
        base_chaos_hit=500.0,
        slam_interval=6.2,
        slam_phys=3_100.0,
        slam_ele=6_200.0,
        slam_chaos=1_250.0,
        timeout_seconds=90.0,
        phases=1,
        enemy_accuracy=_monster_accuracy(74, 1580.0),
        enemy_level=74,
    ),
    "map_boss_t15": BossProfile(
        name="T15 Waystone Boss",
        hp=1_800_000.0,
        hit_interval=1.25,
        base_phys_hit=1_600.0,
        base_ele_hit=2_400.0,
        base_chaos_hit=700.0,
        slam_interval=6.0,
        slam_phys=4_500.0,
        slam_ele=8_500.0,
        slam_chaos=1_800.0,
        timeout_seconds=90.0,
        phases=2,
        enemy_accuracy=_monster_accuracy(79, 1893.0),
        enemy_level=79,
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
    ),
}

MAP_PROFILES: dict[str, MapProfile] = {
    "waystone_t1": MapProfile(
        name="T1 Early Waystone",
        num_packs=35,
        mobs_per_pack=7,
        mob_hp=8_500.0,
        num_rares=3,
        rare_hp=75_000.0,
        distance_between_packs=13.0,
        pack_dps_incoming=450.0,
        rare_burst_hit=2_200.0,
        boss_profile=BossProfile(
            name="T1 Map Boss",
            hp=320_000.0,
            hit_interval=1.4,
            base_phys_hit=900.0,
            base_ele_hit=1_400.0,
            base_chaos_hit=400.0,
            slam_interval=6.5,
            slam_phys=2_400.0,
            slam_ele=4_500.0,
            slam_chaos=900.0,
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
        pack_dps_incoming=880.0,
        rare_burst_hit=3_400.0,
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
        pack_dps_incoming=1_180.0,
        rare_burst_hit=4_300.0,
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
        pack_dps_incoming=1_450.0,
        rare_burst_hit=5_200.0,
        boss_profile=BOSS_PROFILES["map_boss_t15"],
    ),
}


@dataclass
class BossSimReport:
    encounter_name: str
    runs: int
    kill_rate: float           # 0..1
    survival_rate: float       # 0..1
    avg_ttk_seconds: float
    realized_dps: float
    mana_uptime: float         # 0..1
    one_shot_deaths: int
    attrition_deaths: int
    boss_score: float


@dataclass
class MapSimReport:
    map_name: str
    runs: int
    completion_rate: float     # 0..1
    survival_rate: float       # 0..1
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


@dataclass
class SimSuiteReport:
    pinnacle_boss: BossSimReport
    t15_map: MapSimReport
    combined_sim_score: float
    bosser_sim_score: float
    mapper_sim_score: float
    tank_sim_score: float
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pinnacle_boss": {
                "encounter": self.pinnacle_boss.encounter_name,
                "kill_rate": self.pinnacle_boss.kill_rate,
                "survival_rate": self.pinnacle_boss.survival_rate,
                "avg_ttk_s": self.pinnacle_boss.avg_ttk_seconds,
                "realized_dps": self.pinnacle_boss.realized_dps,
                "mana_uptime": self.pinnacle_boss.mana_uptime,
                "one_shot_deaths": self.pinnacle_boss.one_shot_deaths,
                "boss_score": self.pinnacle_boss.boss_score,
            },
            "t15_map": {
                "map": self.t15_map.map_name,
                "completion_rate": self.t15_map.completion_rate,
                "survival_rate": self.t15_map.survival_rate,
                "avg_clear_s": self.t15_map.avg_clear_seconds,
                "maps_per_hour": self.t15_map.maps_per_hour,
                "coverage_factor": self.t15_map.coverage_factor,
                "map_score": self.t15_map.map_score,
            },
            "combined_sim_score": self.combined_sim_score,
            "bosser_sim_score": self.bosser_sim_score,
            "mapper_sim_score": self.mapper_sim_score,
            "tank_sim_score": self.tank_sim_score,
            "notes": self.notes,
        }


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
    if raw_dmg <= 0:
        return 0.0
    if max_hit_taken <= 1.0:
        return pool * 2.0
    gc = load_game_constants()
    armour_ratio = max(1.0, float(gc.get("armourRatio", 10.0)))
    max_pdr = min(1.0, max(0.0, float(gc.get("maxPlayerPDR", 90.0)) / 100.0))
    if is_phys and armour > 0.0:
        # PoE2 exact concave Armour mitigation: A / (A + armourRatio * raw) capped at maxPlayerPDR
        pdr_mh = min(max_pdr, armour / (armour + armour_ratio * max_hit_taken))
        pdr_raw = min(max_pdr, armour / (armour + armour_ratio * raw_dmg))
        other_mult = pool / max(1.0, max_hit_taken * (1.0 - pdr_mh))
        return raw_dmg * (1.0 - pdr_raw) * other_mult
    if is_ele and armour > 0.0 and armour_applies_to_ele_pct > 0.0:
        eff_armour = armour * (max(0.0, armour_applies_to_ele_pct) / 100.0)
        res_mult = max(0.05, 1.0 - min(90.0, ele_res) / 100.0)
        pdr_mh = min(max_pdr, eff_armour / (eff_armour + armour_ratio * max_hit_taken * res_mult))
        pdr_raw = min(max_pdr, eff_armour / (eff_armour + armour_ratio * raw_dmg * res_mult))
        other_mult = pool / max(1.0, max_hit_taken * (1.0 - pdr_mh))
        return raw_dmg * (1.0 - pdr_raw) * other_mult
    return (raw_dmg / max_hit_taken) * pool


def _evasion_avoid_prob(
    evasion: float,
    enemy_accuracy: float | None = None,
    pob_evade_chance: float = 0.0,
) -> float:
    """Compute PoE2 evasion chance using live `evadeChanceCap` and `monsterAccuracyByLevel`."""
    gc = load_game_constants()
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
    gc = load_game_constants()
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
    gc = load_game_constants()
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


def _apply_hit_damage(
    dmg_val: float,
    cur_es: float,
    cur_mana: float,
    cur_life: float,
    mom_frac: float = 0.0,
    is_chaos: bool = False,
    chaos_immune: bool = False,
    eternal_life: bool = False,
) -> tuple[float, float, float, float]:
    """Apply post-mitigation hit damage to ES -> Mana (MoM) -> Life.

    Chaos damage removes `chaosEsDamageMult`x as much Energy Shield (2x in PoE2 0.5)
    unless the character is Chaos Immune (CI).
    """
    if dmg_val <= 0.0 or (is_chaos and chaos_immune):
        return cur_es, cur_mana, cur_life, 0.0
    if cur_es > 0.0:
        if is_chaos:
            chaos_es_mult = max(1.0, float(load_game_constants().get("chaosEsDamageMult", 2.0)))
            es_loss = min(cur_es, dmg_val * chaos_es_mult)
            cur_es -= es_loss
            rem = max(0.0, dmg_val - es_loss / chaos_es_mult)
        else:
            es_loss = min(cur_es, dmg_val)
            cur_es -= es_loss
            rem = max(0.0, dmg_val - es_loss)
    else:
        rem = dmg_val
    if rem <= 0.0:
        return cur_es, cur_mana, cur_life, 0.0
    if mom_frac > 0.0 and cur_mana > 0.0:
        mana_abs = min(cur_mana, rem * mom_frac)
        cur_mana -= mana_abs
        rem -= mana_abs
    if rem > 0.0 and not (eternal_life and cur_es > 0.0):
        cur_life -= rem
        return cur_es, cur_mana, cur_life, rem
    return cur_es, cur_mana, cur_life, 0.0


def _skill_coverage_factor(
    gem: GemInfo | None,
    aoe_mod: float = 1.0,
    stats: BuildStats | None = None,
) -> float:
    """Estimate how many mobs in a pack a skill effectively hits per cast/attack (1.5 .. 11.0).

    Uses live PoB2 AoE, ProjectileCount, ChainMax, PierceCount, ForkCountMax, and Herald explosion
    buffs (Herald of Ice / Thunder / Ash) so genuine screen-clearing mappers separate cleanly from
    single-target skills.
    """
    if gem is None:
        base = 3.5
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

    # Live PoB2 projectile / chain / pierce / fork clear multipliers
    if stats is not None:
        extra_proj = max(0.0, float(stats.projectile_count or 1.0) - 1.0)
        if extra_proj > 0.0:
            base += min(3.5, extra_proj * 0.75)
        if float(stats.chain_count or 0.0) > 0.0:
            base += min(3.0, float(stats.chain_count) * 0.85)
        if float(stats.pierce_count or 0.0) > 0.0:
            base += min(2.5, min(5.0, float(stats.pierce_count)) * 0.55)
        if float(stats.fork_count or 0.0) > 0.0:
            base += min(2.0, float(stats.fork_count) * 1.1)

        # Herald pack-clear explosions / auto-chaining stragglers / bleed & poison prolif
        # Strictly gated on matching PoB2 damage output / ailment capability so mismatched Heralds get 0 fake clear!
        buffs_low = {b.lower() for b in (stats.active_buffs or [])}
        herald_bonus = 0.0
        has_cold_out = float(getattr(stats, "cold_dps", 0.0) or 0.0) > 0.0 or float(getattr(stats, "freeze_buildup_avg", 0.0) or 0.0) > 0.0 or ("cold" in set(gem.tags) if gem else False)
        has_light_out = float(getattr(stats, "lightning_dps", 0.0) or 0.0) > 0.0 or float(getattr(stats, "shock_chance", 0.0) or 0.0) > 0.0 or ("lightning" in set(gem.tags) if gem else False)
        has_fire_phys_out = (float(getattr(stats, "fire_dps", 0.0) or 0.0) + float(getattr(stats, "physical_dps", 0.0) or 0.0)) > 0.0 or float(getattr(stats, "ignite_chance", 0.0) or 0.0) > 0.0 or bool(set(gem.tags) & {"fire", "physical"} if gem else False)
        has_bleed_out = float(getattr(stats, "bleed_dps", 0.0) or 0.0) > 0.0 or float(getattr(stats, "bleed_chance", 0.0) or 0.0) > 0.0
        has_poison_out = float(getattr(stats, "poison_dps", 0.0) or 0.0) > 0.0 or float(getattr(stats, "poison_chance", 0.0) or 0.0) > 0.0
        if "herald of ice" in buffs_low and has_cold_out:
            herald_bonus += 2.5
        if "herald of thunder" in buffs_low and has_light_out:
            herald_bonus += 1.8
        if "herald of ash" in buffs_low and has_fire_phys_out:
            herald_bonus += 1.6
        if "herald of blood" in buffs_low and has_bleed_out:
            herald_bonus += 2.2
        if ("herald of plague" in buffs_low or "plague bearer" in buffs_low) and has_poison_out:
            herald_bonus += 2.4
        if "contagion" in buffs_low:
            herald_bonus += 2.6
        base += min(4.0, herald_bonus)

    aoe_scale = 1.0 + max(-0.2, min(0.65, (aoe_mod - 1.0) * 0.55))
    return min(11.0, max(1.5, base * aoe_scale))


def _skill_boss_uptime_factor(main_gem: GemInfo | None, pob_speed: float = 1.5) -> float:
    """Delegate to exact PoE2 cycle-time DPS multiplier (cast times, curse expiry, setup windows)."""
    return realized_cycle_dps_multiplier(main_gem, pob_speed)


def simulate_boss_encounter(
    stats: BuildStats,
    profile: BossProfile | str = "pinnacle_boss",
    runs: int = 12,
    seed: int = 1337,
    main_gem: GemInfo | None = None,
    combo_rotation_mult: float = 1.0,
    playstyle: str = "balanced",
    has_life_remnants: bool = False,
) -> BossSimReport:
    """Run Monte Carlo tick-by-tick PoE2 boss combat simulations."""
    ps = normalize_playstyle(playstyle)
    extra_portals = 1 if ps == "softcore" else 0
    boss = BOSS_PROFILES[profile] if isinstance(profile, str) else profile
    rng = random.Random(seed)

    gc = load_game_constants()
    deflect_cap = min(1.0, max(0.0, float(gc.get("deflectChanceCap", 95.0)) / 100.0))
    base_deflect_eff = float(gc.get("baseDeflectEffect", 40.0))
    max_deflect_eff = float(gc.get("maxDeflectEffect", 100.0))
    base_es_delay = float(gc.get("baseEsRechargeDelay", 4.0))
    boss_acc = _monster_accuracy(boss.enemy_level, boss.enemy_accuracy)

    dt = 0.25
    max_life = max(1.0, stats.life)
    max_es = max(0.0, stats.energy_shield)
    mom_frac = min(1.0, max(0.0, float(getattr(stats, "mind_over_matter_pct", 0.0) or 0.0) / 100.0))
    unreserved_mana = max(0.0, float(getattr(stats, "mana_unreserved", 0.0) or 0.0))
    max_mana = unreserved_mana
    pool = max_life + max_es + (max_mana * mom_frac)
    evade_p = _evasion_avoid_prob(stats.evasion, enemy_accuracy=boss_acc, pob_evade_chance=stats.evade_chance)
    block_p, spell_block_p, dmg_taken_on_block = _effective_block_probs(stats)
    deflect_p = min(deflect_cap, max(0.0, stats.deflect_chance / 100.0))
    deflect_eff = float(stats.deflect_effect) if float(getattr(stats, "deflect_effect", 0.0) or 0.0) > 0.0 else base_deflect_eff
    deflect_mult = max(0.0, 1.0 - max(0.0, min(max_deflect_eff, deflect_eff)) / 100.0)
    armour_ele_pct = max(0.0, float(getattr(stats, "armour_applies_to_ele_pct", 0.0) or 0.0))
    min_ele_res = min(stats.fire_res, stats.cold_res, stats.lightning_res)
    chaos_immune = bool(getattr(stats, "chaos_immune", False))

    buffs_low = {b.lower() for b in (stats.active_buffs or [])}
    has_ghost_dance = "ghost dance" in buffs_low
    has_convalescence = "convalescence" in buffs_low
    has_mana_remnants = "mana remnants" in buffs_low
    has_life_remnants = bool(has_life_remnants or "life remnants" in buffs_low)
    has_time_of_need = "time of need" in buffs_low
    has_alchemist_boon = "alchemist's boon" in buffs_low
    meta_dps_mult = honest_meta_dps_multiplier(main_gem, stats)
    boss_curse_up = (
        0.0
        if getattr(stats, "cannot_apply_curses", False)
        else (1.0 if "blasphemy" in buffs_low else (0.88 if "hand of chayula" in buffs_low else 0.72))
    )
    has_temp_chains_boss = boss_curse_up > 0.0 and "temporal chains" in buffs_low
    has_enfeeble_boss = boss_curse_up > 0.0 and "enfeeble" in buffs_low
    boss_interval_mult = (1.0 + 0.15 * boss_curse_up) if has_temp_chains_boss else 1.0
    enfeeble_boss_dmg_mult = (1.0 - 0.11 * boss_curse_up) if has_enfeeble_boss else 1.0

    es_delay_cfg = max(0.5, min(10.0, stats.es_recharge_delay if stats.es_recharge_delay > 0 else base_es_delay))
    es_recharge_ps = max(0.0, stats.es_recharge_rate) if getattr(stats, "es_recharge_applies_to_es", True) else 0.0
    life_recharge_ps = max(0.0, getattr(stats, "life_recharge", 0.0)) if getattr(stats, "es_recharge_applies_to_life", False) else 0.0
    es_cap = max_es  # PoE2 0.5 Grim Feast no longer grants ES overflow
    blood_magic = bool(getattr(stats, "blood_magic", False))
    eternal_life = bool(getattr(stats, "eternal_life", False))
    eternal_youth = bool(
        getattr(stats, "eternal_youth", False)
        or (getattr(stats, "es_recharge_applies_to_life", False) and not getattr(stats, "es_recharge_applies_to_es", True))
    )
    life_flask_total = 1104.0 * (0.5 if eternal_youth else 1.0)  # Ultimate Life Flask @ 20q over 3.0s (7 uses)
    mana_flask_total = 372.0                                     # Ultimate Mana Flask @ 20q over 3.0s (7 uses)
    es_sac_frac = max(0.0, float(getattr(stats, "es_sacrifice_pct_on_cast", 0.0) or 0.0) / 100.0)
    self_ignite_dps = (
        (max_life + max_es) * 0.15 * max(0.10, 1.0 - min(90.0, stats.fire_res) / 100.0) * min(1.0, max(0.0, stats.crit_chance) / 25.0)
        if getattr(stats, "self_ignite_on_crit", False) and stats.crit_chance >= 5.0
        else 0.0
    )
    has_infernal_flame = bool(getattr(stats, "has_infernal_flame", False))
    max_infernal_flame = max(20.0, 2.0 * max(float(stats.mana or 0.0), unreserved_mana))
    can_trigger_remnants = (stats.crit_chance >= 5.0) or (
        max(stats.shock_chance, stats.ignite_chance, stats.freeze_chance) >= 10.0
    )
    remnant_hit_p = min(
        1.0,
        max(stats.crit_chance, stats.shock_chance, stats.ignite_chance, stats.freeze_chance) / 100.0,
    )

    # Dodge-roll avoidance on telegraphed slams + realistic kiting/positioning avoidance on normal swings
    tc_dodge_bonus = (0.05 * boss_curse_up) if has_temp_chains_boss else 0.0
    slam_dodge_p = 0.0 if stats.cannot_dodge_roll else min(0.85, max(0.35, 0.50 + (stats.move_speed_mod - 1.0) * 0.55 + tc_dodge_bonus))
    stagger_pct = max(0.0, min(75.0, float(stats.stagger_delay_pct or 0.0)))
    stagger_delay_s = max(0.5, float(stats.stagger_delay_seconds or 0.0)) if stagger_pct > 0 else 0.0
    stagger_echo_ratio = (stagger_pct / max(1.0, 100.0 - stagger_pct)) if stagger_pct > 0 else 0.0
    stagger_is_dot = bool(stats.stagger_is_dot)
    mg_tags = set(main_gem.tags) if main_gem is not None else set()
    ms_bonus = max(0.0, stats.move_speed_mod - 1.0) * 0.35
    if "minion" in mg_tags or "totem" in mg_tags:
        kite_avoid_p = min(0.68, 0.50 + ms_bonus)
    elif "melee" in mg_tags and "projectile" not in mg_tags:
        kite_avoid_p = min(0.42, 0.22 + ms_bonus * 0.85)
    else:
        kite_avoid_p = min(0.58, 0.38 + ms_bonus)

    kills = 0
    survivals = 0
    one_shot_deaths = 0
    attrition_deaths = 0
    total_ttk = 0.0
    total_realized_dps = 0.0
    total_mana_uptime = 0.0
    total_dmg_progress = 0.0

    phys_mh = max(1.0, stats.phys_max_hit)
    ele_mh = max(1.0, stats.min_ele_max_hit)
    chaos_mh = float(stats.chaos_max_hit) if float(stats.chaos_max_hit or 0.0) > 1.0 else min(phys_mh, ele_mh)

    for _ in range(runs):
        boss_hp = boss.hp
        life = max_life
        es = max_es
        mana = max_mana
        infernal_flame = 0.0
        infernal_idle_timer = 0.0
        life_flask_charges = 0.0 if stats.no_life_flask_recovery else 70.0  # 7 uses @ 10 charges/use
        mana_flask_charges = 70.0                                          # 7 uses @ 10 charges/use
        life_flask_timer = 0.0
        mana_flask_timer = 0.0
        es_recharge_delay = 0.0
        delayed_hits: list[tuple[float, float]] = []      # (due_t, echo_dmg) for Phased Form-style delayed hits
        stagger_dots: list[tuple[float, float]] = []      # (end_t, dps_rate) for Grasping Wounds-style delayed DoT

        # Active PoE2 0.5 Spirit defensive layer timers
        ghost_shrouds = 3 if has_ghost_dance else 0
        ghost_shroud_timer = 0.0
        ghost_regen_timer = 0.0
        conv_cd = 0.0
        conv_uninterruptible = 0.0
        ton_timer = 0.0
        mana_remnant_cd = 0.0

        # PoE2 0.5 Boss CC buildup: Freeze 4.0s / Heavy Stun 2.0s / Electrocute 5.0s with +500% escalating threshold
        cc_buildup = 0.0
        cc_procs = 0
        cc_threshold = 1.0
        boss_cc_timer = 0.0
        mg_desc_low = (main_gem.description or "").lower() if main_gem is not None else ""
        has_electrocute = ("electrocute" in buffs_low) or ("electrocute" in mg_desc_low)
        has_freeze = (stats.freeze_chance >= 15.0) or ("cold" in mg_tags)
        has_heavy_stun = "slam" in mg_tags
        if has_electrocute:
            cc_duration_s = 5.0
            cc_rate_per_s = 0.065
        elif has_freeze:
            cc_duration_s = 4.0
            cc_rate_per_s = 0.085 if stats.freeze_chance >= 30.0 else 0.065
        elif has_heavy_stun:
            cc_duration_s = 2.0
            cc_rate_per_s = 0.060
        else:
            cc_duration_s = 0.0
            cc_rate_per_s = 0.0

        t = 0.0
        eff_boss_hit_interval = boss.hit_interval * boss_interval_mult
        eff_boss_slam_interval = boss.slam_interval * boss_interval_mult
        next_hit = eff_boss_hit_interval
        next_slam = eff_boss_slam_interval
        if boss.phase_thresholds:
            phase_breaks = [boss.hp * frac for frac in boss.phase_thresholds]
        else:
            phase_breaks = [boss.hp * (1.0 - p / boss.phases) for p in range(1, boss.phases)]
        phase_stall = 0.0

        active_ticks = 0
        mana_ok_ticks = 0
        damage_dealt = 0.0
        dead = False
        had_death = False
        portals_left = extra_portals

        while t < boss.timeout_seconds and boss_hp > 0 and not dead:
            t += dt
            if conv_uninterruptible > 0.0:
                conv_uninterruptible = max(0.0, conv_uninterruptible - dt)
            elif conv_cd > 0.0:
                # PoE2 0.5 Convalescence: 30.0s cooldown does not recover while active
                conv_cd = max(0.0, conv_cd - dt)
            if mana_remnant_cd > 0.0:
                mana_remnant_cd = max(0.0, mana_remnant_cd - dt)

            # Ghost Dance (PoE2 0.5): max 3 shrouds, gain 1 every 10.1s (Lv20)
            if has_ghost_dance:
                ghost_shroud_timer += dt
                if ghost_shroud_timer >= 10.1:
                    ghost_shroud_timer -= 10.1
                    ghost_shrouds = min(3, ghost_shrouds + 1)

            # Time of Need (PoE2 0.5): flat 628 Life every 8.1s (Lv20)
            if has_time_of_need and not stats.no_life_flask_recovery:
                ton_timer += dt
                if ton_timer >= 8.1:
                    ton_timer -= 8.1
                    life = min(max_life, life + 628.0)

            # Alchemist's Boon (PoE2 0.5): 14 flask charges/min (Lv20)
            if has_alchemist_boon:
                charge_gain = (14.0 / 60.0) * dt
                if not stats.no_life_flask_recovery:
                    life_flask_charges = min(70.0, life_flask_charges + charge_gain)
                mana_flask_charges = min(70.0, mana_flask_charges + charge_gain)

            # Active Life/Mana Flask recovery over 3.0s
            if life_flask_timer > 0.0 and not stats.no_life_flask_recovery:
                step = min(dt, life_flask_timer)
                life = min(max_life, life + (life_flask_total / 3.0) * step)
                life_flask_timer = max(0.0, life_flask_timer - dt)
            if mana_flask_timer > 0.0 and not blood_magic and not has_infernal_flame:
                step = min(dt, mana_flask_timer)
                mana = min(max_mana, mana + (mana_flask_total / 3.0) * step)
                mana_flask_timer = max(0.0, mana_flask_timer - dt)

            # Phase transition invulnerability window (2.5s)
            if phase_stall > 0:
                phase_stall -= dt
                # Pyromantic Pact decays 25%/s after 2.0s idle
                if has_infernal_flame:
                    infernal_idle_timer += dt
                    if infernal_idle_timer >= 2.0 and infernal_flame > 0.0:
                        infernal_flame = max(0.0, infernal_flame - max_infernal_flame * 0.25 * dt)
            else:
                active_ticks += 1
                # Mana / Blood Magic / LifeCost / ES Sacrifice / Infernal Flame consumption
                is_passive_tick = ("totem" in mg_tags) or (stats.total_dot_dps > stats.effective_dps * 0.55 and "duration" in mg_tags)
                eff_cast_spd = min(0.45, max(0.2, stats.speed)) if is_passive_tick else max(0.2, stats.speed)
                casts_this_tick = eff_cast_spd * dt
                xbow_clip_boss = (
                    max(1.0, float(getattr(stats, "bolt_count", 1.0) or 1.0))
                    if float(getattr(stats, "reload_time", 0.0) or 0.0) > 0.0
                    else 1.0
                )
                raw_skill_cost = stats.effective_mana_drain_per_sec(eff_cast_spd, xbow_clip_boss) * dt
                # Pyromantic Pact generates Infernal Flame INSTEAD of spending Mana
                mana_needed = 0.0 if (blood_magic or has_infernal_flame) else raw_skill_cost
                mana_gain = (
                    max(0.0, stats.mana_regen)
                    + max(0.0, stats.mana_leech_rate)
                    + max(0.0, stats.mana_on_hit_rate)
                ) * dt
                mana = min(max_mana, mana + mana_gain)

                # Mana Remnants (PoE2 0.5): flat 281 Mana on crit/elemental ailment (2.0s CD)
                if has_mana_remnants and can_trigger_remnants and mana_remnant_cd <= 0.0 and not has_infernal_flame:
                    proc_p = 1.0 - (1.0 - remnant_hit_p) ** max(0.25, casts_this_tick)
                    if rng.random() < proc_p:
                        mana = min(max_mana, mana + 281.0)
                        mana_remnant_cd = 2.0

                # Blood Mage Life Remnants: drops life globes on crit (~2.0s ICD, restores ~18% max life + overflow up to 1.5x)
                if has_life_remnants and not chaos_immune and stats.crit_chance >= 5.0:
                    crit_p_rem = min(1.0, max(0.0, stats.crit_chance) / 100.0)
                    rem_rate = min(0.55, crit_p_rem * max(0.5, stats.speed) * 0.45)
                    life = min(max_life * 1.35, life + max_life * 0.18 * rem_rate * dt)

                if (
                    not blood_magic
                    and not has_infernal_flame
                    and mana_needed > 0.1
                    and mana < max(mana_needed, max_mana * 0.30)
                    and mana_flask_timer <= 0.0
                    and mana_flask_charges >= 10.0
                ):
                    mana_flask_charges -= 10.0
                    mana_flask_timer = 3.0
                    # Apply first tick immediately so emergency mana sip can fund this cast
                    step = min(dt, mana_flask_timer)
                    mana = min(max_mana, mana + (mana_flask_total / 3.0) * step)
                    mana_flask_timer = max(0.0, mana_flask_timer - dt)

                if mana >= mana_needed or mana_needed <= 0.1:
                    if mana_needed > 0.0:
                        mana = max(0.0, mana - mana_needed)
                    mana_ok_ticks += 1
                    from poe2_engine.rotation_optimizer import barricade_overlap_factor as _bar_ov_boss, shotgun_overlap_factor as _sg_ov_boss

                    sg_boss = _sg_ov_boss(
                        stats.projectile_count,
                        can_shotgun=bool(not getattr(stats, "projectiles_not_fired", False) and (getattr(stats, "can_shotgun", False) or stats.skill_flags.get("merging"))),
                        projectiles_not_fired=bool(getattr(stats, "projectiles_not_fired", False)),
                        spread_std_dev=float(getattr(stats, "spread_std_dev", 0.0) or 0.0),
                        target="pinnacle",
                        main_gem=main_gem,
                    ) * _bar_ov_boss(
                        main_gem,
                        area_of_effect_mod=float(getattr(stats, "area_of_effect_mod", 1.0) or 1.0),
                        shattered=(float(combo_rotation_mult) < 0.999),
                        target="pinnacle",
                        skill_flags=getattr(stats, "skill_flags", None),
                    )
                    sk_up_boss = _skill_boss_uptime_factor(main_gem, stats.speed)
                    if (
                        main_gem is not None
                        and "payoff" in set(main_gem.tags)
                        and sk_up_boss == 0.72
                        and (
                            (not getattr(stats, "projectiles_not_fired", False) and bool(getattr(stats, "can_shotgun", False)))
                            or float(combo_rotation_mult) != 1.0
                        )
                    ):
                        sk_up_boss = 1.0
                    cadence = sk_up_boss * max(0.02, min(1.0, float(combo_rotation_mult)))
                    base_up = 0.94 if is_passive_tick else (0.84 + max(0.0, stats.move_speed_mod - 1.0) * 0.25)
                    uptime = min(0.97, base_up) * cadence
                    dmg = max(0.0, stats.effective_dps * sg_boss * meta_dps_mult) * dt * uptime * rng.uniform(0.92, 1.08)
                    boss_hp -= dmg
                    damage_dealt += dmg
                    # Pay Blood Magic / Sanguimancy LifeCost, Eldritch Empowerment ES sacrifice, Grinning Immolation & Pyromantic Pact
                    life_spend_ps = stats.effective_life_drain_per_sec(eff_cast_spd, xbow_clip_boss)
                    if life_spend_ps > 0.0 and not (eternal_life and es > 0.0):
                        life -= life_spend_ps * dt * uptime
                    if es_sac_frac > 0.0 and es > 0.0:
                        es = max(0.0, es - max_es * es_sac_frac * casts_this_tick * uptime)
                    if self_ignite_dps > 0.0:
                        es, mana, life, _ = _apply_hit_damage(
                            self_ignite_dps * dt, es, mana, life, mom_frac=mom_frac, eternal_life=eternal_life
                        )
                    if has_infernal_flame:
                        flame_gain = raw_skill_cost * uptime
                        if flame_gain > 0.0:
                            infernal_flame += flame_gain
                            infernal_idle_timer = 0.0
                            if infernal_flame >= max_infernal_flame:
                                infernal_flame = 0.0
                                nuke = (max_life + max_es) * max(0.10, 1.0 - min(90.0, stats.fire_res) / 100.0)
                                es, mana, life, _ = _apply_hit_damage(
                                    nuke, es, mana, life, mom_frac=mom_frac, eternal_life=eternal_life
                                )
                        else:
                            infernal_idle_timer += dt
                            if infernal_idle_timer >= 2.0 and infernal_flame > 0.0:
                                infernal_flame = max(0.0, infernal_flame - max_infernal_flame * 0.25 * dt)
                    # Active-hit sustain: Life Leech, Life On Hit, ES Leech
                    life = min(max_life, life + (max(0.0, stats.life_leech_rate) + max(0.0, stats.life_on_hit_rate)) * dt * uptime)
                    if max_es > 0 and stats.es_leech_rate > 0:
                        es = min(es_cap, es + stats.es_leech_rate * dt * uptime)
                else:
                    # Partial attack/cast while waiting for mana regen
                    ratio = mana / max(1e-6, mana_needed)
                    mana = 0.0
                    dmg = max(0.0, stats.effective_dps * meta_dps_mult) * dt * 0.65 * ratio
                    boss_hp -= dmg
                    damage_dealt += dmg
                    life = min(max_life, life + (max(0.0, stats.life_leech_rate) + max(0.0, stats.life_on_hit_rate)) * dt * 0.65 * ratio)

                # Advance Freeze (4s) / Heavy Stun (2s) / Electrocute (5s) buildup with escalating boss threshold
                if cc_rate_per_s > 0.0 and boss_cc_timer <= 0.0 and boss_hp > 0:
                    cc_buildup += cc_rate_per_s * dt
                    if cc_buildup >= cc_threshold:
                        cc_buildup = 0.0
                        boss_cc_timer = cc_duration_s
                        cc_procs += 1
                        cc_threshold = 1.0 + 5.0 * cc_procs
                elif boss_cc_timer > 0.0:
                    boss_cc_timer = max(0.0, boss_cc_timer - dt)

                # Check phase transition triggers
                while phase_breaks and boss_hp <= phase_breaks[0]:
                    phase_breaks.pop(0)
                    phase_stall = 2.5

            # Passive Recovery (Life Regen + Life Recharge for Eternal Youth + ES Regen + Ghost Dance ES Regen + PoB2 ES Recharge + Convalescence)
            if not stats.no_life_flask_recovery:
                life = min(max_life, life + max(0.0, stats.life_regen) * dt)
            if life_recharge_ps > 0.0 and es_recharge_delay <= 0.0:
                life = min(max_life, life + life_recharge_ps * dt)
            if max_es > 0:
                if stats.es_regen > 0:
                    es = min(es_cap, es + stats.es_regen * dt)
                if ghost_regen_timer > 0.0:
                    step = min(dt, ghost_regen_timer)
                    es = min(es_cap, es + (stats.evasion * 0.02) * step)
                    ghost_regen_timer = max(0.0, ghost_regen_timer - dt)
                # Trigger Convalescence (30.0s CD / 3.95s uninterruptible recharge) when ES dips below 45%
                if has_convalescence and conv_cd <= 0.0 and conv_uninterruptible <= 0.0 and es < max_es * 0.45:
                    conv_cd = 30.0
                    conv_uninterruptible = 3.95
                    es_recharge_delay = 0.0
                if es_recharge_delay > 0 and conv_uninterruptible <= 0:
                    es_recharge_delay -= dt
                elif es_recharge_ps > 0.0:
                    es = min(max_es, es + es_recharge_ps * dt)
            elif es_recharge_delay > 0:
                es_recharge_delay -= dt

            # Resolve due delayed-damage stagger hits (e.g. Phased Form 4s echo) & delayed DoT (e.g. Grasping Wounds)
            if delayed_hits:
                still_pending: list[tuple[float, float]] = []
                for due_t, echo_dmg in delayed_hits:
                    if t >= due_t:
                        if conv_uninterruptible <= 0:
                            es_recharge_delay = es_delay_cfg
                        es, mana, life, _ = _apply_hit_damage(
                            echo_dmg, es, mana, life, mom_frac=mom_frac, eternal_life=eternal_life
                        )
                    else:
                        still_pending.append((due_t, echo_dmg))
                delayed_hits = still_pending
            if stagger_dots:
                active_dots: list[tuple[float, float]] = []
                dot_tick = 0.0
                for end_t, rate in stagger_dots:
                    if t <= end_t:
                        dot_tick += rate * dt
                        active_dots.append((end_t, rate))
                stagger_dots = active_dots
                if dot_tick > 0.0 and not (eternal_life and es > 0.0):
                    if mom_frac > 0.0 and mana > 0.0:
                        mana_abs = min(mana, dot_tick * mom_frac)
                        mana -= mana_abs
                        dot_tick -= mana_abs
                    life -= dot_tick
            if life <= 0:
                had_death = True
                attrition_deaths += 1
                if portals_left > 0:
                    portals_left -= 1
                    t += 8.0
                    life = max_life
                    es = max_es
                    mana = max_mana
                    infernal_flame = 0.0
                    infernal_idle_timer = 0.0
                    life_flask_charges = 0.0 if stats.no_life_flask_recovery else 70.0
                    mana_flask_charges = 70.0
                    life_flask_timer = 0.0
                    mana_flask_timer = 0.0
                    es_recharge_delay = 0.0
                    ghost_regen_timer = 0.0
                    delayed_hits.clear()
                    stagger_dots.clear()
                    continue
                dead = True
                break

            # Emergency life flask (Ultimate Life Flask 1104 over 3s, halved by Eternal Youth; disabled by Vaal Pact)
            if (
                not stats.no_life_flask_recovery
                and life < max_life * 0.60
                and life_flask_timer <= 0.0
                and life_flask_charges >= 10.0
            ):
                life_flask_charges -= 10.0
                life_flask_timer = 3.0

            # Incoming normal boss hit (one damage type per swing, skipped during invulnerable phases or Frozen/Stunned window)
            if t >= next_hit and boss_hp > 0 and phase_stall <= 0 and boss_cc_timer <= 0.0:
                next_hit += eff_boss_hit_interval * rng.uniform(0.85, 1.15)
                if rng.random() > kite_avoid_p and rng.random() > evade_p:
                    roll = rng.random()
                    is_phys_hit = roll < 0.45
                    is_ele_hit = 0.45 <= roll < 0.85
                    is_chaos_hit = roll >= 0.85
                    eff_block_p = block_p if is_phys_hit else spell_block_p
                    block_mult = 1.0
                    if eff_block_p > 0.0 and rng.random() < eff_block_p:
                        block_mult = dmg_taken_on_block  # 0.0 normally, 0.20 on Turtle Charm
                    if block_mult > 0.0:
                        if is_phys_hit:
                            raw_hit = boss.base_phys_hit * enfeeble_boss_dmg_mult * rng.uniform(0.8, 1.2) * block_mult
                        elif is_ele_hit:
                            raw_hit = boss.base_ele_hit * enfeeble_boss_dmg_mult * rng.uniform(0.8, 1.2) * block_mult
                        else:
                            raw_hit = 0.0 if chaos_immune else boss.base_chaos_hit * enfeeble_boss_dmg_mult * rng.uniform(0.8, 1.2) * block_mult
                        # PoE2 0.5 order: Deflection applies BEFORE Armour
                        if raw_hit > 0.0 and deflect_p > 0.0 and rng.random() < deflect_p:
                            raw_hit *= deflect_mult
                        if raw_hit <= 0.0:
                            hit_dmg = 0.0
                        elif is_phys_hit:
                            hit_dmg = _mitigated_damage(raw_hit, phys_mh, pool, armour=stats.armour, is_phys=True)
                        elif is_ele_hit:
                            hit_dmg = _mitigated_damage(
                                raw_hit, ele_mh, pool, armour=stats.armour, is_ele=True,
                                armour_applies_to_ele_pct=armour_ele_pct, ele_res=min_ele_res,
                            )
                        else:
                            hit_dmg = _mitigated_damage(raw_hit, chaos_mh, pool)
                        if hit_dmg > 0.0:
                            if conv_uninterruptible <= 0:
                                es_recharge_delay = es_delay_cfg
                            es, mana, life, life_loss = _apply_hit_damage(
                                hit_dmg, es, mana, life, mom_frac=mom_frac,
                                is_chaos=is_chaos_hit, chaos_immune=chaos_immune, eternal_life=eternal_life,
                            )
                            if life > 0 and stagger_echo_ratio > 0.0:
                                if stagger_is_dot and life_loss > 0.0:
                                    stagger_dots.append((t + stagger_delay_s, (life_loss * stagger_echo_ratio) / stagger_delay_s))
                                elif not stagger_is_dot:
                                    delayed_hits.append((t + stagger_delay_s, hit_dmg * stagger_echo_ratio))
                            # Ghost Dance (PoE2 0.5): losing a shroud grants 2% of Evasion as ES regen/s for 4.0s
                            if life > 0 and has_ghost_dance and ghost_shrouds > 0 and max_es > 0:
                                ghost_shrouds -= 1
                                ghost_regen_timer = 4.0
                        if life <= 0:
                            had_death = True
                            if hit_dmg >= pool * 0.85:
                                one_shot_deaths += 1
                            else:
                                attrition_deaths += 1
                            if portals_left > 0:
                                portals_left -= 1
                                t += 8.0  # Softcore portal re-entry time penalty
                                life = max_life
                                es = max_es
                                mana = max_mana
                                infernal_flame = 0.0
                                infernal_idle_timer = 0.0
                                life_flask_charges = 0.0 if stats.no_life_flask_recovery else 70.0
                                mana_flask_charges = 70.0
                                life_flask_timer = 0.0
                                mana_flask_timer = 0.0
                                es_recharge_delay = 0.0
                                ghost_regen_timer = 0.0
                                delayed_hits.clear()
                                stagger_dots.clear()
                            else:
                                dead = True

            # Incoming telegraphed heavy slam (un-evadable & un-blockable; Deflection applies BEFORE Armour)
            if not dead and t >= next_slam and boss_hp > 0 and phase_stall <= 0 and boss_cc_timer <= 0.0:
                next_slam += eff_boss_slam_interval * rng.uniform(0.9, 1.15)
                if rng.random() > slam_dodge_p:
                    sroll = rng.random()
                    is_phys_slam = sroll < 0.45
                    is_ele_slam = 0.45 <= sroll < 0.85
                    is_chaos_slam = sroll >= 0.85
                    if is_phys_slam:
                        raw_slam = boss.slam_phys * enfeeble_boss_dmg_mult * rng.uniform(0.85, 1.15)
                    elif is_ele_slam:
                        raw_slam = boss.slam_ele * enfeeble_boss_dmg_mult * rng.uniform(0.85, 1.15)
                    else:
                        raw_slam = 0.0 if chaos_immune else boss.slam_chaos * enfeeble_boss_dmg_mult * rng.uniform(0.85, 1.15)
                    # PoE2 0.5 order: Deflection applies BEFORE Armour
                    if raw_slam > 0.0 and deflect_p > 0.0 and rng.random() < deflect_p:
                        raw_slam *= deflect_mult
                    if raw_slam <= 0.0:
                        slam_dmg = 0.0
                    elif is_phys_slam:
                        slam_dmg = _mitigated_damage(raw_slam, phys_mh, pool, armour=stats.armour, is_phys=True)
                    elif is_ele_slam:
                        slam_dmg = _mitigated_damage(
                            raw_slam, ele_mh, pool, armour=stats.armour, is_ele=True,
                            armour_applies_to_ele_pct=armour_ele_pct, ele_res=min_ele_res,
                        )
                    else:
                        slam_dmg = _mitigated_damage(raw_slam, chaos_mh, pool)
                    if slam_dmg > 0.0:
                        if conv_uninterruptible <= 0:
                            es_recharge_delay = es_delay_cfg
                        es, mana, life, slam_life_loss = _apply_hit_damage(
                            slam_dmg, es, mana, life, mom_frac=mom_frac,
                            is_chaos=is_chaos_slam, chaos_immune=chaos_immune, eternal_life=eternal_life,
                        )
                        if life > 0 and stagger_echo_ratio > 0.0:
                            if stagger_is_dot and slam_life_loss > 0.0:
                                stagger_dots.append((t + stagger_delay_s, (slam_life_loss * stagger_echo_ratio) / stagger_delay_s))
                            elif not stagger_is_dot:
                                delayed_hits.append((t + stagger_delay_s, slam_dmg * stagger_echo_ratio))
                        if life > 0 and has_ghost_dance and ghost_shrouds > 0 and max_es > 0:
                            ghost_shrouds -= 1
                            ghost_regen_timer = 4.0
                    if life <= 0:
                        had_death = True
                        if slam_dmg >= pool * 0.75:
                            one_shot_deaths += 1
                        else:
                            attrition_deaths += 1
                        if portals_left > 0:
                            portals_left -= 1
                            t += 8.0  # Softcore portal re-entry time penalty
                            life = max_life
                            es = max_es
                            mana = max_mana
                            infernal_flame = 0.0
                            infernal_idle_timer = 0.0
                            life_flask_charges = 0.0 if stats.no_life_flask_recovery else 70.0
                            mana_flask_charges = 70.0
                            life_flask_timer = 0.0
                            mana_flask_timer = 0.0
                            es_recharge_delay = 0.0
                            ghost_regen_timer = 0.0
                            delayed_hits.clear()
                            stagger_dots.clear()
                        else:
                            dead = True

        if not dead and not had_death:
            survivals += 1
        if boss_hp <= 0 and not dead:
            kills += 1
            total_ttk += t
        else:
            total_ttk += boss.timeout_seconds

        total_realized_dps += damage_dealt / max(dt, t)
        total_mana_uptime += mana_ok_ticks / max(1, active_ticks)
        total_dmg_progress += min(1.0, damage_dealt / max(1.0, boss.hp))

    kill_rate = kills / runs
    survival_rate = survivals / runs
    avg_ttk = total_ttk / runs
    realized_dps = total_realized_dps / runs
    mana_uptime = total_mana_uptime / runs
    avg_progress = total_dmg_progress / runs

    # 0..100 Boss Score combining kill reliability, HP progress gradient, TTK speed, survival, and mana sustain
    speed_component = 40.0 * math.exp(-avg_ttk / 45.0) * (0.25 + 0.75 * avg_progress)
    progress_component = 20.0 * avg_progress
    reliability_component = 25.0 * kill_rate + 10.0 * survival_rate * (0.2 + 0.8 * avg_progress)
    sustain_component = 10.0 * mana_uptime * (0.2 + 0.8 * avg_progress)
    boss_score = round(speed_component + progress_component + reliability_component + sustain_component, 2)

    return BossSimReport(
        encounter_name=boss.name,
        runs=runs,
        kill_rate=round(kill_rate, 3),
        survival_rate=round(survival_rate, 3),
        avg_ttk_seconds=round(avg_ttk, 2),
        realized_dps=round(realized_dps, 1),
        mana_uptime=round(mana_uptime, 3),
        one_shot_deaths=one_shot_deaths,
        attrition_deaths=attrition_deaths,
        boss_score=boss_score,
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

    buffs_low = {b.lower() for b in (stats.active_buffs or [])}
    has_ghost_dance = "ghost dance" in buffs_low
    has_convalescence = "convalescence" in buffs_low
    has_blink = "blink" in buffs_low
    has_herald_clear = any(
        h in buffs_low
        for h in ("herald of ice", "herald of thunder", "herald of ash", "herald of blood", "herald of plague")
    )

    gc = load_game_constants()
    base_move_speed = max(1.0, float(gc.get("baseMoveSpeed", 3.7)))
    deflect_cap = min(1.0, max(0.0, float(gc.get("deflectChanceCap", 95.0)) / 100.0))
    base_deflect_eff = float(gc.get("baseDeflectEffect", 40.0))
    max_deflect_eff = float(gc.get("maxDeflectEffect", 100.0))
    base_es_delay = float(gc.get("baseEsRechargeDelay", 4.0))

    coverage = _skill_coverage_factor(pack_gem, aoe_mod=stats.area_of_effect_mod, stats=stats)
    move_mps = max(2.0, base_move_speed * max(0.6, stats.move_speed_mod))
    if pack_gem and "travel" in pack_gem.tags:
        move_mps *= 1.12
    if has_blink:
        move_mps *= 1.22

    evade_p = _level_aware_evasion_avoid_prob(
        stats, eff_level, accuracy_base=acc_base, pob_evade_enemy_level=pob_evade_enemy_level
    )
    evade_p_boss = _level_aware_evasion_avoid_prob(
        b_stats, eff_level, accuracy_base=acc_base, pob_evade_enemy_level=pob_evade_enemy_level
    )

    max_life = max(1.0, stats.life)
    max_es = max(0.0, stats.energy_shield)
    mom_frac = min(1.0, max(0.0, float(getattr(stats, "mind_over_matter_pct", 0.0) or 0.0) / 100.0))
    max_mana = max(0.0, float(getattr(stats, "mana_unreserved", 0.0) or 0.0))
    pool = max_life + max_es + (max_mana * mom_frac)

    block_p, spell_block_p, dmg_taken_on_block = _effective_block_probs(stats)
    avg_block_p = 0.5 * (block_p + spell_block_p)
    deflect_p = min(deflect_cap, max(0.0, stats.deflect_chance / 100.0))
    deflect_eff = float(stats.deflect_effect) if float(getattr(stats, "deflect_effect", 0.0) or 0.0) > 0.0 else base_deflect_eff
    deflect_mult = max(0.0, 1.0 - max(0.0, min(max_deflect_eff, deflect_eff)) / 100.0)
    armour_ele_pct = max(0.0, float(getattr(stats, "armour_applies_to_ele_pct", 0.0) or 0.0))
    min_ele_res = min(stats.fire_res, stats.cold_res, stats.lightning_res)
    chaos_immune = bool(getattr(stats, "chaos_immune", False))
    eternal_life = bool(getattr(stats, "eternal_life", False))
    eternal_youth = bool(
        getattr(stats, "eternal_youth", False)
        or (getattr(stats, "es_recharge_applies_to_life", False) and not getattr(stats, "es_recharge_applies_to_es", True))
    )
    life_flask_total = 1104.0 * (0.5 if eternal_youth else 1.0) * player_rec_mult
    mana_flask_total = 372.0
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

    from poe2_engine.rotation_optimizer import barricade_overlap_factor as _bar_ov, shotgun_overlap_factor as _sg_ov

    sg_pack = _sg_ov(
        stats.projectile_count,
        can_shotgun=bool(not getattr(stats, "projectiles_not_fired", False) and (getattr(stats, "can_shotgun", False) or stats.skill_flags.get("merging"))),
        projectiles_not_fired=bool(getattr(stats, "projectiles_not_fired", False)),
        spread_std_dev=float(getattr(stats, "spread_std_dev", 0.0) or 0.0),
        target="pack",
        main_gem=pack_gem,
    ) * _bar_ov(
        pack_gem,
        area_of_effect_mod=float(getattr(stats, "area_of_effect_mod", 1.0) or 1.0),
        shattered=(float(combo_rotation_mult) < 0.999),
        target="pack",
        skill_flags=getattr(stats, "skill_flags", None),
    )
    pack_rot = 1.0 if clear_gem is not None else max(0.45, min(1.0, max(float(combo_rotation_mult), 0.65 if getattr(stats, "consumes_freeze", False) else 0.0)))
    sk_up_pack = _skill_boss_uptime_factor(pack_gem, stats.speed)
    if pack_gem is not None and "payoff" in set(pack_gem.tags) and sk_up_pack == 0.72 and not getattr(stats, "projectiles_not_fired", False):
        sk_up_pack = 1.0
    meta_dps_pack = honest_meta_dps_multiplier(pack_gem, stats)
    _off_curses_map = {"despair", "elemental weakness", "vulnerability", "flammability", "conductivity", "hypothermia"}
    has_blasphemy_map = "blasphemy" in buffs_low and not getattr(stats, "cannot_apply_curses", False)
    has_hoc_map = "hand of chayula" in buffs_low and not getattr(stats, "cannot_apply_curses", False)
    has_off_curse_map = bool(buffs_low & _off_curses_map) and not getattr(stats, "cannot_apply_curses", False)
    pack_curse_factor = 1.0 if (not has_off_curse_map or has_blasphemy_map) else (0.92 if has_hoc_map else 0.82)
    delivered_pack_dps = max(
        1.0,
        stats.effective_dps * sg_pack * meta_dps_pack * sk_up_pack * pack_rot * pack_curse_factor * pack_res_mult,
    )

    sg_boss = _sg_ov(
        b_stats.projectile_count,
        can_shotgun=bool(not getattr(b_stats, "projectiles_not_fired", False) and (getattr(b_stats, "can_shotgun", False) or b_stats.skill_flags.get("merging"))),
        projectiles_not_fired=bool(getattr(b_stats, "projectiles_not_fired", False)),
        spread_std_dev=float(getattr(b_stats, "spread_std_dev", 0.0) or 0.0),
        target="pinnacle",
        main_gem=main_gem,
    )
    sk_up_boss = _skill_boss_uptime_factor(main_gem, b_stats.speed)
    meta_dps_boss = honest_meta_dps_multiplier(main_gem, b_stats)
    boss_cadence = sk_up_boss * max(0.02, min(1.0, float(combo_rotation_mult)))
    delivered_boss_dps = max(1.0, b_stats.effective_dps * sg_boss * meta_dps_boss * boss_cadence * boss_res_mult)

    pack_min_clear_s = 0.32 if has_blasphemy_map else 0.35
    if coverage >= 6.5 and (stats.speed >= 2.0 or has_herald_clear):
        fast_cut = min(0.17, (coverage - 5.5) * 0.025 + (0.06 if has_herald_clear else 0.0))
        pack_min_clear_s = max(0.18, 0.35 - fast_cut)

    eff_overlap = min(1.0, max(0.0, float(overlap)))
    xbow_clip = (
        max(1.0, float(getattr(stats, "bolt_count", 1.0) or 1.0))
        if float(getattr(stats, "reload_time", 0.0) or 0.0) > 0.0
        else 1.0
    )
    xbow_clip_boss = (
        max(1.0, float(getattr(b_stats, "bolt_count", 1.0) or 1.0))
        if float(getattr(b_stats, "reload_time", 0.0) or 0.0) > 0.0
        else 1.0
    )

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

    for _ in range(runs):
        life = max_life
        es = max_es
        mana = max_mana
        life_flask_charges = 0.0 if stats.no_life_flask_recovery else 70.0
        mana_flask_charges = 70.0
        es_recharge_delay = 0.0
        ghost_shrouds = 3 if has_ghost_dance else 0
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
            st_kind = str(step["kind"])
            groups = step.get("enemies") or []
            walk_s = float(step.get("incoming_m") or 0.0) / move_mps

            # 1. Simulated travel clock BEFORE node contact (no free full resets!)
            if walk_s > 0.0:
                if has_ghost_dance:
                    ghost_shroud_timer += walk_s
                    while ghost_shroud_timer >= 10.1:
                        ghost_shroud_timer -= 10.1
                        ghost_shrouds = min(3, ghost_shrouds + 1)
                if not chaos_immune and not stats.no_life_flask_recovery:
                    life = min(max_life, life + max(0.0, stats.life_regen) * player_rec_mult * walk_s)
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
                        life = min(max_life, life + life_recharge_ps * rech_win)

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
                b_elapsed = 0.0
                b_timeout = 90.0
                b_hit_interval = max(0.75, 1.35 / monster_speed_mult)
                b_slam_interval = max(3.5, 6.0 / monster_speed_mult)
                next_b_hit = b_hit_interval
                next_b_slam = b_slam_interval
                slam_dodge_p = 0.0 if b_stats.cannot_dodge_roll else min(0.85, max(0.35, 0.50 + (b_stats.move_speed_mod - 1.0) * 0.55))

                while b_elapsed < b_timeout and boss_hp > 0.0 and not dead:
                    b_elapsed += dt
                    clock_s += dt
                    run_boss_s += dt
                    casts_dt = max(0.2, b_stats.speed) * dt
                    cost_dt = 0.0 if (blood_magic or has_infernal_flame) else b_stats.effective_mana_drain_per_sec(max(0.2, b_stats.speed), xbow_clip_boss) * dt
                    if max_mana > 0.0 and not blood_magic and not has_infernal_flame:
                        mana = min(
                            max_mana,
                            mana + (max(0.0, b_stats.mana_regen) + max(0.0, b_stats.mana_leech_rate) + max(0.0, b_stats.mana_on_hit_rate)) * dt,
                        )
                        if cost_dt > 0.1 and mana < max(cost_dt, max_mana * 0.25) and mana_flask_charges >= 10.0:
                            mana_flask_charges -= 10.0
                            mana = min(max_mana, mana + (mana_flask_total / 3.0) * min(3.0, dt * 4.0))

                    if cost_dt <= 0.1 or mana >= cost_dt:
                        if cost_dt > 0.0:
                            mana = max(0.0, mana - cost_dt)
                        dmg_tick = delivered_boss_dps * dt * 0.88 * rng.uniform(0.94, 1.06)
                        act_ratio = 1.0
                    else:
                        total_mana_starved += 1
                        act_ratio = max(0.15, mana / max(1e-6, cost_dt))
                        mana = 0.0
                        dmg_tick = delivered_boss_dps * dt * 0.60 * act_ratio

                    boss_hp -= dmg_tick
                    if not chaos_immune:
                        if not stats.no_life_flask_recovery:
                            life = min(max_life, life + max(0.0, b_stats.life_regen) * player_rec_mult * dt)
                        life = min(
                            max_life,
                            life + (max(0.0, b_stats.life_leech_rate) + max(0.0, b_stats.life_on_hit_rate)) * player_rec_mult * dt * act_ratio,
                        )
                    if max_es > 0.0:
                        if b_stats.es_regen > 0.0:
                            es = min(max_es, es + max(0.0, b_stats.es_regen) * player_rec_mult * dt)
                        if b_stats.es_leech_rate > 0.0:
                            es = min(max_es, es + max(0.0, b_stats.es_leech_rate) * player_rec_mult * dt * act_ratio)
                        if es_recharge_delay > 0.0:
                            es_recharge_delay = max(0.0, es_recharge_delay - dt)
                        elif es_recharge_ps > 0.0:
                            es = min(max_es, es + es_recharge_ps * dt)

                    if not stats.no_life_flask_recovery and not chaos_immune and life < max_life * 0.60 and life_flask_charges >= 10.0:
                        life_flask_charges -= 10.0
                        life = min(max_life, life + life_flask_total * 0.45)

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
                            life = max_life
                            es = max_es
                            mana = max_mana
                            life_flask_charges = 0.0 if stats.no_life_flask_recovery else 70.0
                            mana_flask_charges = 70.0
                            es_recharge_delay = 0.0
                        else:
                            dead = True
                            break

                if not dead and boss_hp <= 0.0:
                    boss_killed = True
                    boss_defeat_at = clock_s
                    if not chaos_immune and not stats.no_life_flask_recovery:
                        life = min(max_life, life + max(0.0, b_stats.life_on_kill) * player_rec_mult)
                        life_flask_charges = min(70.0, life_flask_charges + 10.0)
                    if max_es > 0.0:
                        es = min(max_es, es + max(0.0, b_stats.es_on_kill) * player_rec_mult)
                    if max_mana > 0.0 and not blood_magic and not has_infernal_flame:
                        mana = min(max_mana, mana + max(0.0, b_stats.mana_on_kill))
                        mana_flask_charges = min(70.0, mana_flask_charges + 10.0)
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
                est_dur = max(floor_step, (work / delivered_pack_dps) * rng.uniform(0.90, 1.10))

                # Action cost & mana starvation check BEFORE completing kills
                casts_step = max(1.0, max(0.2, stats.speed) * est_dur)
                per_use_need = (max(0.0, stats.mana_cost) / xbow_clip) * casts_step
                chan_need = stats.effective_mana_drain_per_sec(max(0.2, stats.speed), xbow_clip) * est_dur
                mana_need = 0.0 if (blood_magic or has_infernal_flame) else max(per_use_need, chan_need)
                if max_mana > 0.0 and not blood_magic and not has_infernal_flame:
                    mana_avail = min(
                        max_mana,
                        mana + (max(0.0, stats.mana_regen) + max(0.0, stats.mana_leech_rate) + max(0.0, stats.mana_on_hit_rate)) * est_dur,
                    )
                    if mana_need > mana_avail and mana_flask_charges >= 10.0:
                        mana_flask_charges -= 10.0
                        mana_avail = min(max_mana, mana_avail + mana_flask_total * min(1.0, (est_dur + 0.5) / 3.0))
                    if mana_need > mana_avail + 1e-6:
                        total_mana_starved += 1
                        throttle = max(0.30, mana_avail / max(1e-6, mana_need))
                        duration = est_dur / throttle
                        mana = 0.0
                    else:
                        duration = est_dur
                        mana = max(0.0, mana_avail - mana_need)
                else:
                    duration = est_dur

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
                        (0.0 if chaos_immune else _mitigated_damage(raw_contact, chaos_mh, pool))
                        if is_chaos_c
                        else _mitigated_damage(raw_contact, min(phys_mh, ele_mh), pool, armour=stats.armour, is_phys=True)
                    )
                    if mit_c > 0.0:
                        es_recharge_delay = es_delay_cfg
                        es, mana, life, _ = _apply_hit_damage(
                            mit_c, es, mana, life, mom_frac=mom_frac,
                            is_chaos=is_chaos_c, chaos_immune=chaos_immune, eternal_life=eternal_life,
                        )
                        if life > 0.0 and has_ghost_dance and ghost_shrouds > 0 and max_es > 0.0:
                            ghost_shrouds -= 1
                            es = min(max_es, es + (stats.evasion * 0.02) * player_rec_mult * min(4.0, duration))

                # Additional rare burst swing if rare contact lasts > 1.0s
                if life > 0.0 and st_kind == "rare" and duration > 1.0 and rng.random() > evade_p:
                    rare_grp = next((g for g in groups if g["rarity"] == "rare"), groups[0])
                    is_phys_r = rng.random() < 0.55
                    r_blk = block_p if is_phys_r else spell_block_p
                    r_blk_m = dmg_taken_on_block if (r_blk > 0.0 and rng.random() < r_blk) else 1.0
                    if r_blk_m > 0.0:
                        raw_r = float(rare_grp["attack_test_max"]) * 3.1 * shock_mult * r_blk_m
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

                if life <= 0.0:
                    had_death = True
                    if portals_left > 0:
                        portals_left -= 1
                        clock_s += 10.0
                        life = max_life
                        es = max_es
                        mana = max_mana
                        life_flask_charges = 0.0 if stats.no_life_flask_recovery else 70.0
                        mana_flask_charges = 70.0
                        es_recharge_delay = 0.0
                    else:
                        dead = True
                        break

                # Active-combat + actual on-kill recovery (only credited after surviving the contact!)
                if not chaos_immune:
                    life_gain = (
                        (0.0 if stats.no_life_flask_recovery else max(0.0, stats.life_regen) * duration)
                        + (max(0.0, stats.life_leech_rate) + max(0.0, stats.life_on_hit_rate)) * duration
                        + (0.0 if stats.no_life_flask_recovery else max(0.0, stats.life_on_kill) * enemy_count)
                    ) * player_rec_mult
                    life = min(max_life, life + life_gain)
                    if not stats.no_life_flask_recovery:
                        charge_gain = sum(
                            int(g["count"]) * (5.0 if g["rarity"] == "rare" else 2.0 if g["rarity"] == "magic" else 0.8)
                            for g in groups
                        )
                        life_flask_charges = min(70.0, life_flask_charges + charge_gain)
                        if life < max_life * 0.65 and life_flask_charges >= 10.0:
                            life_flask_charges -= 10.0
                            life = min(max_life, life + life_flask_total * min(1.0, (duration + 1.5) / 3.0))
                if max_es > 0.0:
                    es_gain = (
                        max(0.0, stats.es_regen) * duration
                        + max(0.0, stats.es_leech_rate) * duration
                        + max(0.0, stats.es_on_kill) * enemy_count
                    ) * player_rec_mult
                    es = min(max_es, es + es_gain)
                if max_mana > 0.0 and not blood_magic and not has_infernal_flame:
                    mana = min(max_mana, mana + max(0.0, stats.mana_on_kill) * enemy_count)
                    m_charge_gain = sum(
                        int(g["count"]) * (5.0 if g["rarity"] == "rare" else 2.0 if g["rarity"] == "magic" else 0.8)
                        for g in groups
                    )
                    mana_flask_charges = min(70.0, mana_flask_charges + m_charge_gain)
                    if mana < max_mana * 0.45 and mana_flask_charges >= 10.0:
                        mana_flask_charges -= 10.0
                        mana = min(max_mana, mana + mana_flask_total * min(1.0, (duration + 1.5) / 3.0))

                if st_kind == "rare" and st_idx <= req_idx:
                    req_rares_killed += 1
                    last_req_rare_at = clock_s

            # 3. Objective milestone check (`required_through` = later of boss and final required rare)
            if st_idx == req_idx and not dead and boss_killed and req_rares_killed >= required_rares_total:
                objective_done = True
                objective_at = clock_s
                if stop_at_objective:
                    break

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
    raw_completed_mph = (completions / (total_elapsed_s / 3600.0)) if total_elapsed_s > 0.0 else 0.0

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


def simulate_map_run(
    stats: BuildStats,
    main_gem: GemInfo | None = None,
    profile: MapProfile | str = "waystone_t15_juiced",
    runs: int = 8,
    seed: int = 4242,
    boss_stats: BuildStats | None = None,
    combo_rotation_mult: float = 1.0,
    clear_gem: GemInfo | None = None,
    playstyle: str = "balanced",
    *,
    interleaved: bool = False,
    interleaved_route: dict[str, Any] | str | None = None,
    stop_at_objective: bool = True,
    pob_evade_enemy_level: int | None = None,
    scenario_modifiers: dict[str, Any] | None = None,
    stats_already_adjusted_for_mods: bool = False,
    overlap: float = 0.0,
) -> MapSimReport:
    """Simulate full PoE2 Waystone map clear (pack clearing + movement + rares + map boss).

    When `boss_stats` is supplied (Weapon Set 1), pack clearing uses `stats` (Weapon Set 2)
    and optional `clear_gem` (Set-2 Clear Skill), then automatically swaps to `boss_stats` +
    `main_gem` for the Map Boss encounter!

    When `interleaved=True` or `interleaved_route` is provided (opt-in switch), runs the
    ordered step-by-step route simulator (`MAPPING.md` line 89); when disabled (default),
    preserves exact historical scores and running campaign parity.
    """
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
        )
    ps = normalize_playstyle(playstyle)
    mp = MAP_PROFILES[profile] if isinstance(profile, str) else profile
    rng = random.Random(seed)
    pack_gem = clear_gem if clear_gem is not None else main_gem

    buffs_low = {b.lower() for b in (stats.active_buffs or [])}
    has_ghost_dance = "ghost dance" in buffs_low
    has_convalescence = "convalescence" in buffs_low
    has_blink = "blink" in buffs_low
    has_herald_clear = any(
        h in buffs_low
        for h in ("herald of ice", "herald of thunder", "herald of ash", "herald of blood", "herald of plague")
    )

    gc = load_game_constants()
    base_move_speed = max(1.0, float(gc.get("baseMoveSpeed", 3.7)))
    deflect_cap = min(1.0, max(0.0, float(gc.get("deflectChanceCap", 95.0)) / 100.0))
    base_deflect_eff = float(gc.get("baseDeflectEffect", 40.0))
    max_deflect_eff = float(gc.get("maxDeflectEffect", 100.0))
    base_es_delay = float(gc.get("baseEsRechargeDelay", 4.0))
    map_acc = _monster_accuracy(79, 1893.0)

    coverage = _skill_coverage_factor(pack_gem, aoe_mod=stats.area_of_effect_mod, stats=stats)
    # PoE2 base player movement speed from live `constants.json` (3.7 m/s in 0.5)
    move_mps = max(2.0, base_move_speed * max(0.6, stats.move_speed_mod))
    if pack_gem and "travel" in pack_gem.tags:
        move_mps *= 1.12
    if has_blink:
        move_mps *= 1.22

    # Ranged / projectile / chaining / minion builds engage packs from afar while moving;
    # pure melee strikes must walk all the way into each pack.
    ptags_move = set(pack_gem.tags) if pack_gem is not None else set()
    is_ranged_clear = bool(ptags_move & {"projectile", "chaining", "minion", "totem"}) or (
        "spell" in ptags_move and "area" in ptags_move and "melee" not in ptags_move
    )
    is_pure_melee = "melee" in ptags_move and not (ptags_move & {"projectile", "travel", "slam"}) and "area" not in ptags_move
    if is_ranged_clear:
        engage_dist_mult = 0.78 if (has_herald_clear or coverage >= 7.5) else 0.85
    elif is_pure_melee:
        engage_dist_mult = 1.04
    else:
        engage_dist_mult = 0.94 if has_herald_clear else 1.0
    eff_pack_dist = mp.distance_between_packs * engage_dist_mult

    max_life = max(1.0, stats.life)
    max_es = max(0.0, stats.energy_shield)
    mom_frac = min(1.0, max(0.0, float(getattr(stats, "mind_over_matter_pct", 0.0) or 0.0) / 100.0))
    unreserved_mana = max(0.0, float(getattr(stats, "mana_unreserved", 0.0) or 0.0))
    max_mana = unreserved_mana
    pool = max_life + max_es + (max_mana * mom_frac)
    evade_p = _evasion_avoid_prob(stats.evasion, enemy_accuracy=map_acc, pob_evade_chance=stats.evade_chance)
    block_p, spell_block_p, dmg_taken_on_block = _effective_block_probs(stats)
    avg_block_p = 0.5 * (block_p + spell_block_p)
    deflect_p = min(deflect_cap, max(0.0, stats.deflect_chance / 100.0))
    deflect_eff = float(stats.deflect_effect) if float(getattr(stats, "deflect_effect", 0.0) or 0.0) > 0.0 else base_deflect_eff
    deflect_mult = max(0.0, 1.0 - max(0.0, min(max_deflect_eff, deflect_eff)) / 100.0)
    armour_ele_pct = max(0.0, float(getattr(stats, "armour_applies_to_ele_pct", 0.0) or 0.0))
    min_ele_res = min(stats.fire_res, stats.cold_res, stats.lightning_res)
    chaos_immune = bool(getattr(stats, "chaos_immune", False))
    eternal_life = bool(getattr(stats, "eternal_life", False))
    eternal_youth = bool(
        getattr(stats, "eternal_youth", False)
        or (getattr(stats, "es_recharge_applies_to_life", False) and not getattr(stats, "es_recharge_applies_to_es", True))
    )
    life_flask_total = 1104.0 * (0.5 if eternal_youth else 1.0)
    mana_flask_total = 372.0
    blood_magic = bool(getattr(stats, "blood_magic", False))
    has_infernal_flame = bool(getattr(stats, "has_infernal_flame", False))
    # Use un-avoided hit mitigation (NOT pool/total_ehp) so Evade/Block/Deflect are never double-counted!
    base_mh = max(1.0, min(max(1.0, stats.phys_max_hit), max(1.0, stats.min_ele_max_hit)))
    mit_factor = max(0.08, min(2.0, pool / base_mh))
    es_delay_cfg = max(0.5, min(10.0, stats.es_recharge_delay if stats.es_recharge_delay > 0 else base_es_delay))
    es_recharge_map_ps = max(0.0, stats.es_recharge_rate) if getattr(stats, "es_recharge_applies_to_es", True) else 0.0
    life_recharge_map_ps = max(0.0, getattr(stats, "life_recharge", 0.0)) if getattr(stats, "es_recharge_applies_to_life", False) else 0.0
    es_cap = max_es  # PoE2 0.5 Grim Feast no longer grants ES overflow
    meta_dps_mult = honest_meta_dps_multiplier(pack_gem, stats)
    phys_mh = max(1.0, stats.phys_max_hit)
    ele_mh = max(1.0, stats.min_ele_max_hit)
    chaos_mh = float(stats.chaos_max_hit) if float(stats.chaos_max_hit or 0.0) > 1.0 else min(phys_mh, ele_mh)

    completions = 0
    survivals = 0
    total_time = 0.0
    total_pack_time = 0.0
    total_travel_time = 0.0
    total_boss_time = 0.0

    from poe2_engine.rotation_optimizer import barricade_overlap_factor as _bar_ov_pack, shotgun_overlap_factor as _sg_ov_pack

    sg_pack = _sg_ov_pack(
        stats.projectile_count,
        can_shotgun=bool(not getattr(stats, "projectiles_not_fired", False) and (getattr(stats, "can_shotgun", False) or stats.skill_flags.get("merging"))),
        projectiles_not_fired=bool(getattr(stats, "projectiles_not_fired", False)),
        spread_std_dev=float(getattr(stats, "spread_std_dev", 0.0) or 0.0),
        target="pack",
        main_gem=pack_gem,
    ) * _bar_ov_pack(
        pack_gem,
        area_of_effect_mod=float(getattr(stats, "area_of_effect_mod", 1.0) or 1.0),
        shattered=(float(combo_rotation_mult) < 0.999),
        target="pack",
        skill_flags=getattr(stats, "skill_flags", None),
    )
    # Normal map mobs freeze ~50x faster than Pinnacle bosses; floor 2-button pack cadence at 0.45 when no clear_gem
    pack_rot = 1.0 if clear_gem is not None else max(0.45, min(1.0, max(float(combo_rotation_mult), 0.65 if getattr(stats, "consumes_freeze", False) else 0.0)))
    sk_up_pack = _skill_boss_uptime_factor(pack_gem, stats.speed)
    if pack_gem is not None and "payoff" in set(pack_gem.tags) and sk_up_pack == 0.72 and not getattr(stats, "projectiles_not_fired", False):
        sk_up_pack = 1.0
    eff_dps = max(1.0, stats.effective_dps * sg_pack * meta_dps_mult * sk_up_pack * pack_rot)
    # Honest white-pack curse uptime vs Blasphemy / Hand of Chayula automation:
    # PoB2 includes self-cast offensive curses in `stats.effective_dps` at 100% instant uptime,
    # whereas players do NOT stop to self-cast a 1.5s-delay curse on 55 white packs (only Rares & Bosses).
    # Blasphemy applies socketed curses immediately as a 0-button aura across all 55 packs!
    _off_curses_map = {"despair", "elemental weakness", "vulnerability", "flammability", "conductivity", "hypothermia"}
    has_blasphemy_map = "blasphemy" in buffs_low and not getattr(stats, "cannot_apply_curses", False)
    has_hoc_map = "hand of chayula" in buffs_low and not getattr(stats, "cannot_apply_curses", False)
    has_off_curse_map = bool(buffs_low & _off_curses_map) and not getattr(stats, "cannot_apply_curses", False)
    if has_off_curse_map and not has_blasphemy_map:
        pack_curse_factor = 0.92 if has_hoc_map else 0.82
    else:
        pack_curse_factor = 1.0
    map_curse_up = 0.0 if getattr(stats, "cannot_apply_curses", False) else (1.0 if has_blasphemy_map else (0.75 if has_hoc_map else 0.30))
    pack_inc_dmg_mult = 1.0
    rare_inc_dmg_mult = 1.0
    if "temporal chains" in buffs_low and map_curse_up > 0.0:
        pack_inc_dmg_mult *= (1.0 - 0.22 * map_curse_up)
        rare_inc_dmg_mult *= (1.0 - 0.16 * map_curse_up)
    if "enfeeble" in buffs_low and map_curse_up > 0.0:
        pack_inc_dmg_mult *= (1.0 - 0.21 * map_curse_up)
        rare_inc_dmg_mult *= (1.0 - 0.18 * map_curse_up)
    # Pack minimum engagement delay: Hexblast must wait on curse expiry (~3.2s), 2-button skills pay setup time,
    # heavy channelling/charge-up boss nukes (Plasma Blast, Flameblast, Snipe) pay honest charge time per pack,
    # while high-speed + high-coverage / Herald screen-clearers smoothly drop down to ~0.18s/pack!
    pack_min_clear_s = 0.32 if has_blasphemy_map else 0.35
    if coverage >= 6.5 and (stats.speed >= 2.0 or has_herald_clear):
        fast_cut = min(0.17, (coverage - 5.5) * 0.025 + (0.06 if has_herald_clear else 0.0))
        pack_min_clear_s = max(0.18, 0.35 - fast_cut)
    if pack_gem is not None:
        mlow = pack_gem.name.lower()
        ptags = set(pack_gem.tags)
        desc_low = (pack_gem.description or "").lower()
        is_charge_release = (
            ("channelling" in ptags and "sustained" not in ptags and "travel" not in ptags)
            or "lengthy charging" in desc_low
            or mlow in ("plasma blast", "snipe", "flameblast")
        )
        if mlow == "hexblast" or "half of the duration has expired" in desc_low:
            pack_min_clear_s = 3.2  # Cannot detonate pack until curse activates + 50% duration expires!
        elif is_charge_release:
            pack_min_clear_s = 1.45  # Charge-and-release channelling nuke (excludes sustained/travel channels like Incinerate/Rampage!)
        elif mlow in ("lightning warp", "detonate dead", "living bomb"):
            pack_min_clear_s = 1.05  # Two-button setup + detonation per pack
        # Data-driven cooldown bottleneck: non-minion/non-totem skills with long real PoB2 cooldowns
        # (e.g. Flameblast 10s CD -> speed ~0.2/s) cannot clear packs faster than their real cast interval!
        if (
            clear_gem is None
            and not (ptags & {"minion", "totem", "meta", "trigger"})
            and 0.0 < stats.speed < 0.70
        ):
            cast_interval = 1.0 / max(0.08, stats.speed)
            step_travel_est = eff_pack_dist / max(1.0, move_mps)
            cd_pack_floor = max(cast_interval - step_travel_est, cast_interval * (0.72 if stats.speed < 0.35 else 0.50))
            pack_min_clear_s = max(pack_min_clear_s, min(7.5, cd_pack_floor))
    rare_mh = max(1.0, min(stats.phys_max_hit, stats.min_ele_max_hit))

    for run_idx in range(runs):
        life = max_life
        es = max_es
        mana = max_mana
        ghost_shrouds = 3 if has_ghost_dance else 0
        ghost_shroud_timer = 0.0
        conv_cd_map = 0.0
        life_flask_charges = 0.0 if stats.no_life_flask_recovery else 70.0
        mana_flask_charges = 70.0
        dead = False
        had_death = False
        map_portals_left = 1 if ps == "softcore" else 0
        portal_penalty_t = 0.0

        # 1. Travel time across all packs
        travel_t = (mp.num_packs * eff_pack_dist) / move_mps

        # 2. Pack clearing (scaled by skill coverage + AoE/Proj/Chain/Herald + white-pack curse automation vs mobs per pack)
        pack_t = 0.0
        effective_pack_dps = eff_dps * pack_curse_factor * min(mp.mobs_per_pack, coverage)
        step_travel = eff_pack_dist / move_mps
        for _ in range(mp.num_packs):
            pack_hp = mp.mob_hp * mp.mobs_per_pack * rng.uniform(0.85, 1.15)
            # Respect real skill setup / expiry delay per pack even if one-shotting
            t_clear = max(pack_min_clear_s, pack_hp / effective_pack_dps)
            pack_t += t_clear
            if has_ghost_dance:
                ghost_shroud_timer += t_clear + step_travel
                while ghost_shroud_timer >= 10.1:
                    ghost_shroud_timer -= 10.1
                    ghost_shrouds = min(3, ghost_shrouds + 1)

            # Incoming pack chip damage while engaging (respects Block damage-taken, Deflection, Chaos 2x ES, MoM Mana)
            if rng.random() > evade_p * 0.7:
                is_chaos_pack = rng.random() < 0.12
                raw_chip = mp.pack_dps_incoming * pack_inc_dmg_mult * min(t_clear, 2.5) * (1.0 - avg_block_p * 0.5 * (1.0 - dmg_taken_on_block))
                if deflect_p > 0.0:
                    raw_chip *= (1.0 - deflect_p) + deflect_p * deflect_mult
                if is_chaos_pack:
                    chip = 0.0 if chaos_immune else _mitigated_damage(raw_chip, chaos_mh, pool)
                else:
                    chip = raw_chip * mit_factor
                es, mana, life, _ = _apply_hit_damage(
                    chip, es, mana, life, mom_frac=mom_frac,
                    is_chaos=is_chaos_pack, chaos_immune=chaos_immune, eternal_life=eternal_life,
                )
                if life > 0 and has_ghost_dance and ghost_shrouds > 0 and max_es > 0:
                    ghost_shrouds -= 1
                    es = min(es_cap, es + (stats.evasion * 0.02) * min(4.0, t_clear + step_travel))

            # Honest recovery while clearing & moving to next pack (no free Life/ES resets!)
            passive_life_regen = 0.0 if stats.no_life_flask_recovery else max(0.0, stats.life_regen)
            life_gain = (
                passive_life_regen * (t_clear + step_travel * 0.6)
                + (max(0.0, stats.life_leech_rate) + max(0.0, stats.life_on_hit_rate)) * t_clear
                + (0.0 if stats.no_life_flask_recovery else max(0.0, stats.life_on_kill) * mp.mobs_per_pack)
                + life_recharge_map_ps * max(0.0, step_travel - es_delay_cfg)
            )
            if conv_cd_map > 0.0:
                conv_cd_map = max(0.0, conv_cd_map - (t_clear + step_travel))
            if not chaos_immune:
                life = min(max_life, life + life_gain)
                # Refill flask charges on pack kill & sip Life Flask honestly if below 65%
                if not stats.no_life_flask_recovery:
                    life_flask_charges = min(70.0, life_flask_charges + mp.mobs_per_pack * 1.0)
                    if life < max_life * 0.65 and life_flask_charges >= 10.0:
                        life_flask_charges -= 10.0
                        life = min(max_life, life + life_flask_total * min(1.0, (t_clear + step_travel) / 3.0))
                if life < max_life * 0.40 and life_recharge_map_ps > 0.0:
                    stall_l = max(0.0, es_delay_cfg * 0.5 - step_travel) + 1.0
                    travel_t += stall_l
                    life = min(max_life, life + life_recharge_map_ps * 1.0)
            if max_es > 0:
                es_gain = (
                    max(0.0, stats.es_regen) * (t_clear + step_travel)
                    + max(0.0, stats.es_leech_rate) * t_clear
                    + max(0.0, stats.es_on_kill) * mp.mobs_per_pack
                    + es_recharge_map_ps * max(0.0, step_travel - es_delay_cfg * 0.5)
                )
                es = min(es_cap, es + es_gain)
                if es < max_es * 0.45 and has_convalescence and conv_cd_map <= 0.0 and es_recharge_map_ps > 0.0:
                    conv_cd_map = 30.0
                    es = min(es_cap, es + es_recharge_map_ps * min(3.95, t_clear + step_travel + 1.25))
                elif es < max_es * 0.40 and es_recharge_map_ps > 0.0 and max_es >= max_life * 0.8:
                    # Honest brief kite/pause before engaging next pack when ES is critically depleted on fast boots
                    stall_es = max(0.0, es_delay_cfg * 0.5 - step_travel) + 1.0
                    travel_t += stall_es
                    es = min(es_cap, es + es_recharge_map_ps * 1.0)
            if max_mana > 0.0 and not blood_magic and not has_infernal_flame:
                xbow_clip_map = (
                    max(1.0, float(getattr(stats, "bolt_count", 1.0) or 1.0))
                    if float(getattr(stats, "reload_time", 0.0) or 0.0) > 0.0
                    else 1.0
                )
                mana_spent = stats.effective_mana_drain_per_sec(max(0.2, stats.speed), xbow_clip_map) * t_clear
                mana_gain = (
                    max(0.0, stats.mana_regen) * (t_clear + step_travel)
                    + (max(0.0, stats.mana_leech_rate) + max(0.0, stats.mana_on_hit_rate)) * t_clear
                    + max(0.0, stats.mana_on_kill) * mp.mobs_per_pack
                )
                mana = min(max_mana, max(0.0, mana + mana_gain - mana_spent))
                mana_flask_charges = min(70.0, mana_flask_charges + mp.mobs_per_pack * 1.0)
                if mana < max_mana * 0.50 and mana_flask_charges >= 10.0:
                    mana_flask_charges -= 10.0
                    mana = min(max_mana, mana + mana_flask_total * min(1.0, (t_clear + step_travel) / 3.0))
            if life <= 0:
                had_death = True
                if map_portals_left > 0:
                    map_portals_left -= 1
                    portal_penalty_t += 10.0
                    life = max_life
                    es = max_es
                    mana = max_mana
                    life_flask_charges = 0.0 if stats.no_life_flask_recovery else 70.0
                    mana_flask_charges = 70.0
                else:
                    dead = True
                    break

        # 3. Rare monsters
        if not dead:
            for _ in range(mp.num_rares):
                r_hp = mp.rare_hp * rng.uniform(0.85, 1.25)
                t_rare = max(0.5, r_hp / eff_dps)
                pack_t += t_rare
                if has_ghost_dance:
                    ghost_shroud_timer += t_rare + step_travel
                    while ghost_shroud_timer >= 10.1:
                        ghost_shroud_timer -= 10.1
                        ghost_shrouds = min(3, ghost_shrouds + 1)
                if t_rare > 1.2 and rng.random() > evade_p:
                    rroll = rng.random()
                    is_phys_rare = rroll < 0.45
                    is_ele_rare = 0.45 <= rroll < 0.85
                    is_chaos_rare = rroll >= 0.85
                    eff_rare_block = block_p if is_phys_rare else spell_block_p
                    block_mult = 1.0
                    if eff_rare_block > 0.0 and rng.random() < eff_rare_block:
                        block_mult = dmg_taken_on_block
                    if block_mult > 0.0:
                        raw_burst = mp.rare_burst_hit * rare_inc_dmg_mult * rng.uniform(0.8, 1.2) * block_mult
                        if is_chaos_rare and chaos_immune:
                            raw_burst = 0.0
                        # PoE2 0.5 order: Deflection applies BEFORE Armour
                        if raw_burst > 0.0 and deflect_p > 0.0 and rng.random() < deflect_p:
                            raw_burst *= deflect_mult
                        if raw_burst <= 0.0:
                            burst = 0.0
                        elif is_phys_rare:
                            burst = _mitigated_damage(raw_burst, phys_mh, pool, armour=stats.armour, is_phys=True)
                        elif is_ele_rare:
                            burst = _mitigated_damage(
                                raw_burst, ele_mh, pool, armour=stats.armour, is_ele=True,
                                armour_applies_to_ele_pct=armour_ele_pct, ele_res=min_ele_res,
                            )
                        else:
                            burst = _mitigated_damage(raw_burst, chaos_mh, pool)
                        es, mana, life, _ = _apply_hit_damage(
                            burst, es, mana, life, mom_frac=mom_frac,
                            is_chaos=is_chaos_rare, chaos_immune=chaos_immune, eternal_life=eternal_life,
                        )
                        if life > 0 and has_ghost_dance and ghost_shrouds > 0 and max_es > 0:
                            ghost_shrouds -= 1
                            es = min(es_cap, es + (stats.evasion * 0.02) * min(4.0, t_rare + step_travel))
                        if life <= 0:
                            had_death = True
                            if map_portals_left > 0:
                                map_portals_left -= 1
                                portal_penalty_t += 10.0
                                life = max_life
                                es = max_es
                                mana = max_mana
                                life_flask_charges = 0.0 if stats.no_life_flask_recovery else 70.0
                                mana_flask_charges = 70.0
                            else:
                                dead = True
                                break
                # Honest post-rare recovery (NO free 100% ES reset or unconditional +12% Life!)
                passive_life_regen = 0.0 if stats.no_life_flask_recovery else max(0.0, stats.life_regen)
                if not chaos_immune:
                    rare_life_gain = (
                        passive_life_regen * (t_rare + step_travel)
                        + max(0.0, stats.life_leech_rate) * min(t_rare, 2.0)
                        + (0.0 if stats.no_life_flask_recovery else max(0.0, stats.life_on_kill))
                        + life_recharge_map_ps * max(0.0, step_travel - es_delay_cfg)
                    )
                    life = min(max_life, life + rare_life_gain)
                    if not stats.no_life_flask_recovery:
                        life_flask_charges = min(70.0, life_flask_charges + 5.0)
                        if life < max_life * 0.65 and life_flask_charges >= 10.0:
                            life_flask_charges -= 10.0
                            life = min(max_life, life + life_flask_total)
                if conv_cd_map > 0.0:
                    conv_cd_map = max(0.0, conv_cd_map - (t_rare + step_travel))
                if max_es > 0:
                    rare_es_gain = (
                        max(0.0, stats.es_regen) * (t_rare + step_travel)
                        + max(0.0, stats.es_leech_rate) * min(t_rare, 2.0)
                        + max(0.0, stats.es_on_kill)
                        + es_recharge_map_ps * max(0.0, step_travel - es_delay_cfg)
                    )
                    es = min(es_cap, es + rare_es_gain)
                    if es < max_es * 0.45 and has_convalescence and conv_cd_map <= 0.0 and es_recharge_map_ps > 0.0:
                        conv_cd_map = 30.0
                        es = min(es_cap, es + es_recharge_map_ps * min(3.95, t_rare + step_travel + 1.25))
                    elif es < max_es * 0.40 and es_recharge_map_ps > 0.0 and max_es >= max_life * 0.8:
                        stall_rare_es = max(0.0, es_delay_cfg * 0.5 - step_travel) + 1.0
                        travel_t += stall_rare_es
                        es = min(es_cap, es + es_recharge_map_ps * 1.0)
                if max_mana > 0.0 and not blood_magic and not has_infernal_flame:
                    mana_gain = (
                        max(0.0, stats.mana_regen) * (t_rare + step_travel)
                        + max(0.0, stats.mana_leech_rate) * min(t_rare, 2.0)
                        + max(0.0, stats.mana_on_kill)
                    )
                    mana = min(max_mana, mana + mana_gain)

        # 4. Map Boss encounter (uses Weapon Set 1 boss_stats if weapon-set swap is active)
        boss_t = 0.0
        if not dead:
            b_rep = simulate_boss_encounter(
                boss_stats or stats, mp.boss_profile, runs=1, seed=seed + run_idx * 31,
                main_gem=main_gem, combo_rotation_mult=combo_rotation_mult,
                playstyle=ps,
            )
            boss_t = b_rep.avg_ttk_seconds
            if b_rep.survival_rate <= 0.0:
                had_death = True
            if b_rep.kill_rate > 0.0:
                completions += 1
            elif b_rep.survival_rate <= 0.0:
                dead = True

        if not dead and not had_death:
            survivals += 1

        if dead:
            # Dead map runs never finish the map boss -> charge full failed-map penalty so corpses can't beat surviving mappers!
            boss_t += mp.boss_profile.timeout_seconds
        run_total = travel_t + pack_t + boss_t + portal_penalty_t
        total_time += run_total
        total_pack_time += pack_t
        total_travel_time += travel_t
        total_boss_time += boss_t

    avg_clear = total_time / runs
    completion_rate = completions / runs
    maps_per_hour = (3600.0 / max(30.0, avg_clear)) * (0.25 + 0.75 * completion_rate)
    survival_rate = survivals / runs

    # 0..100 Map Score: rewards fast Waystone speed past 25+ maps/hr (up to ~37 maps/hr) + completion/survival
    speed_score = min(65.0, 2.2 * min(22.0, maps_per_hour) + 1.1 * max(0.0, maps_per_hour - 22.0))
    if ps == "softcore":
        reliability_score = 27.0 * completion_rate + 8.0 * survival_rate
    elif ps == "hardcore":
        reliability_score = 15.0 * completion_rate + 20.0 * survival_rate
    else:
        reliability_score = 22.0 * completion_rate + 13.0 * survival_rate
    map_score = round(min(100.0, speed_score + reliability_score), 2)

    return MapSimReport(
        map_name=mp.name,
        runs=runs,
        completion_rate=round(completion_rate, 3),
        survival_rate=round(survival_rate, 3),
        avg_clear_seconds=round(avg_clear, 1),
        maps_per_hour=round(maps_per_hour, 1),
        pack_clear_seconds=round(total_pack_time / runs, 1),
        travel_seconds=round(total_travel_time / runs, 1),
        boss_seconds=round(total_boss_time / runs, 1),
        coverage_factor=round(coverage, 2),
        map_score=map_score,
    )


TIER_SIM_BENCHMARKS: dict[str, tuple[str, str]] = {
    "ssf": ("map_boss_t10", "waystone_t10"),
    "super_budget": ("map_boss_t10", "waystone_t10"),
    "starter": ("map_boss_t10", "waystone_t10"),
    "league_start": ("map_boss_t10", "waystone_t10"),
    "mid": ("map_boss_t15", "waystone_t15"),
    "mid_game": ("map_boss_t15", "waystone_t15"),
    "endgame": ("pinnacle_boss", "waystone_t15_juiced"),
}


def simulate_build_suite(
    evaluation: EvaluationResult,
    main_gem: GemInfo | None = None,
    boss_runs: int = 10,
    map_runs: int = 6,
    seed: int = 2026,
    map_evaluation: EvaluationResult | None = None,
    combo_rotation_mult: float = 1.0,
    clear_gem: GemInfo | None = None,
    playstyle: str = "balanced",
    tier_name: str = "endgame",
    *,
    interleaved_maps: bool = False,
    interleaved_route: dict[str, Any] | str | None = None,
    pob_evade_enemy_level: int | None = None,
) -> SimSuiteReport:
    """Run tier-matched Boss (Weapon Set 1) & Waystone Map (Weapon Set 2 / Clear Skill if present) simulations."""
    ps = normalize_playstyle(playstyle)
    boss_prof_key, map_prof_key = TIER_SIM_BENCHMARKS.get(str(tier_name or "endgame").lower(), ("pinnacle_boss", "waystone_t15_juiced"))
    boss_s = evaluation.stats
    map_s = map_evaluation.stats if (map_evaluation and map_evaluation.ok) else boss_s
    is_blood_mage = (getattr(evaluation, "ascendancy_name", "") or "").strip().lower() == "blood mage"
    pinnacle = simulate_boss_encounter(
        boss_s, boss_prof_key, runs=boss_runs, seed=seed, main_gem=main_gem,
        combo_rotation_mult=combo_rotation_mult, playstyle=ps,
        has_life_remnants=is_blood_mage,
    )
    t15_map = simulate_map_run(
        map_s, main_gem=main_gem, profile=map_prof_key, runs=map_runs,
        seed=seed + 101, boss_stats=boss_s, combo_rotation_mult=combo_rotation_mult,
        clear_gem=clear_gem, playstyle=ps,
        interleaved=interleaved_maps,
        interleaved_route=interleaved_route,
        pob_evade_enemy_level=pob_evade_enemy_level,
    )

    tank_sim = round(
        45.0 * pinnacle.survival_rate
        + 35.0 * t15_map.survival_rate
        + 20.0 * max(0.0, 1.0 - pinnacle.one_shot_deaths / max(1, pinnacle.runs)),
        2,
    )
    bosser_sim = pinnacle.boss_score
    mapper_sim = t15_map.map_score
    if ps == "softcore":
        combined = round(0.50 * bosser_sim + 0.42 * mapper_sim + 0.08 * tank_sim, 2)
    elif ps == "hardcore":
        hc_base = 0.30 * bosser_sim + 0.20 * mapper_sim + 0.50 * tank_sim
        hc_pen = (
            18.0 * (pinnacle.one_shot_deaths / max(1, pinnacle.runs))
            + 35.0 * max(0.0, 1.0 - t15_map.survival_rate)
            + 20.0 * max(0.0, 0.90 - pinnacle.survival_rate)
        )
        combined = round(max(0.0, hc_base - hc_pen), 2)
    else:
        combined = round(0.42 * bosser_sim + 0.38 * mapper_sim + 0.20 * tank_sim, 2)

    notes: list[str] = []
    if pinnacle.one_shot_deaths > 0:
        notes.append(f"One-shot risk on Pinnacle slams ({pinnacle.one_shot_deaths}/{pinnacle.runs} runs)")
    if pinnacle.attrition_deaths > 0:
        notes.append(f"Boss attrition deaths ({pinnacle.attrition_deaths}/{pinnacle.runs} runs)")
    if pinnacle.mana_uptime < 0.85:
        notes.append(f"Mana sustain bottleneck ({pinnacle.mana_uptime * 100:.0f}% uptime)")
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
        notes.append("Smooth boss sustain and reliable T15 map clear")

    return SimSuiteReport(
        pinnacle_boss=pinnacle,
        t15_map=t15_map,
        combined_sim_score=combined,
        bosser_sim_score=bosser_sim,
        mapper_sim_score=mapper_sim,
        tank_sim_score=tank_sim,
        notes=notes,
    )
