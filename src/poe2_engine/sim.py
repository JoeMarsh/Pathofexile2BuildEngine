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

from poe2_engine.data_extractor import GemInfo
from poe2_engine.pob_runtime import BuildStats, EvaluationResult
from poe2_engine.scoring import honest_meta_dps_multiplier, normalize_playstyle, realized_cycle_dps_multiplier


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


@dataclass(frozen=True)
class MapProfile:
    name: str
    num_packs: int
    mobs_per_pack: int
    mob_hp: float
    num_rares: int
    rare_hp: float
    distance_between_packs: float  # abstract meters; 1.0 moveSpeedMod = 5.0 m/s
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
    ),
    "pinnacle_boss": BossProfile(
        name="Pinnacle Boss (Arbiter)",
        hp=4_000_000.0,
        hit_interval=1.25,
        base_phys_hit=2_600.0,
        base_ele_hit=5_200.0,
        base_chaos_hit=1_800.0,
        slam_interval=6.0,
        slam_phys=6_800.0,
        slam_ele=18_000.0,
        slam_chaos=4_200.0,
        timeout_seconds=120.0,
        phases=3,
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
        distance_between_packs=18.0,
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
        ),
    ),
    "waystone_t15_juiced": MapProfile(
        name="Juiced T15 Waystone",
        num_packs=55,
        mobs_per_pack=9,
        mob_hp=38_000.0,
        num_rares=6,
        rare_hp=340_000.0,
        distance_between_packs=18.0,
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


def _mitigated_damage(raw_dmg: float, max_hit_taken: float, pool: float, armour: float = 0.0, is_phys: bool = False) -> float:
    """Convert raw incoming hit to effective pool damage using PoB2's Max Hit Taken and PoE2's exact non-linear Armour formula."""
    if raw_dmg <= 0:
        return 0.0
    if max_hit_taken <= 1.0:
        return pool * 2.0
    linear_dmg = (raw_dmg / max_hit_taken) * pool
    if is_phys and armour > 0.0:
        # PoE2 exact Armour mitigation: A / (A + 10 * raw_dmg) capped at 90%
        pdr = min(0.90, armour / (armour + 10.0 * raw_dmg))
        armour_dmg = raw_dmg * (1.0 - pdr)
        return min(linear_dmg, armour_dmg)
    return linear_dmg


def _evasion_avoid_prob(evasion: float, enemy_accuracy: float = 1200.0, pob_evade_chance: float = 0.0) -> float:
    if pob_evade_chance > 0.0:
        return min(0.75, max(0.0, pob_evade_chance / 100.0))
    if evasion <= 0:
        return 0.0
    # PoE2 evasion curve approximation capped at 75%
    return min(0.75, evasion / (evasion + enemy_accuracy * 1.4))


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
        if "area" in tags or "nova" in tags:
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
        buffs_low = {b.lower() for b in (stats.active_buffs or [])}
        herald_bonus = 0.0
        if "herald of ice" in buffs_low:
            herald_bonus += 2.4
        if "herald of thunder" in buffs_low:
            herald_bonus += 1.8
        if "herald of ash" in buffs_low:
            herald_bonus += 1.6
        if "herald of blood" in buffs_low:
            herald_bonus += 2.2
        if "herald of plague" in buffs_low or "plague bearer" in buffs_low:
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
) -> BossSimReport:
    """Run Monte Carlo tick-by-tick PoE2 boss combat simulations."""
    ps = normalize_playstyle(playstyle)
    extra_portals = 1 if ps == "softcore" else 0
    boss = BOSS_PROFILES[profile] if isinstance(profile, str) else profile
    rng = random.Random(seed)

    dt = 0.25
    max_life = max(1.0, stats.life)
    max_es = max(0.0, stats.energy_shield)
    mom_frac = min(1.0, max(0.0, float(getattr(stats, "mind_over_matter_pct", 0.0) or 0.0) / 100.0))
    max_mana = max(20.0, stats.mana_unreserved if getattr(stats, "mana_unreserved", 0.0) > 0 else stats.mana)
    pool = max_life + max_es + (max_mana * mom_frac)
    evade_p = _evasion_avoid_prob(stats.evasion, pob_evade_chance=stats.evade_chance)
    block_p = min(0.75, max(0.0, stats.block_chance / 100.0))
    deflect_p = min(0.85, max(0.0, stats.deflect_chance / 100.0))
    deflect_mult = max(0.35, 1.0 - max(0.0, min(65.0, stats.deflect_effect)) / 100.0)

    buffs_low = {b.lower() for b in (stats.active_buffs or [])}
    has_ghost_dance = "ghost dance" in buffs_low
    has_convalescence = "convalescence" in buffs_low
    has_mana_remnants = "mana remnants" in buffs_low
    has_time_of_need = "time of need" in buffs_low
    has_alchemist_boon = "alchemist's boon" in buffs_low
    meta_dps_mult = honest_meta_dps_multiplier(main_gem, stats)

    es_delay_cfg = max(0.8, min(4.5, stats.es_recharge_delay if stats.es_recharge_delay > 0 else 4.0))
    es_recharge_ps = max(0.0, stats.es_recharge_rate) if getattr(stats, "es_recharge_applies_to_es", True) else 0.0
    life_recharge_ps = max(0.0, getattr(stats, "life_recharge", 0.0)) if getattr(stats, "es_recharge_applies_to_life", False) else 0.0
    es_cap = max_es  # PoE2 0.5 Grim Feast no longer grants ES overflow
    blood_magic = bool(getattr(stats, "blood_magic", False))
    eternal_life = bool(getattr(stats, "eternal_life", False))
    es_sac_frac = max(0.0, float(getattr(stats, "es_sacrifice_pct_on_cast", 0.0) or 0.0) / 100.0)
    self_ignite_dps = (
        (max_life + max_es) * 0.15 * max(0.10, 1.0 - min(90.0, stats.fire_res) / 100.0) * min(1.0, max(0.0, stats.crit_chance) / 25.0)
        if getattr(stats, "self_ignite_on_crit", False) and stats.crit_chance >= 5.0
        else 0.0
    )
    has_infernal_flame = bool(getattr(stats, "has_infernal_flame", False))

    def _apply_hit_damage(dmg_val: float, cur_es: float, cur_mana: float, cur_life: float) -> tuple[float, float, float, float]:
        if dmg_val <= 0.0:
            return cur_es, cur_mana, cur_life, 0.0
        if cur_es >= dmg_val:
            return cur_es - dmg_val, cur_mana, cur_life, 0.0
        rem = dmg_val - cur_es
        cur_es = 0.0
        if mom_frac > 0.0 and cur_mana > 0.0:
            mana_abs = min(cur_mana, rem * mom_frac)
            cur_mana -= mana_abs
            rem -= mana_abs
        cur_life -= rem
        return cur_es, cur_mana, cur_life, rem

    # Dodge-roll avoidance on telegraphed slams + realistic kiting/positioning avoidance on normal swings
    slam_dodge_p = 0.0 if stats.cannot_dodge_roll else min(0.82, max(0.35, 0.50 + (stats.move_speed_mod - 1.0) * 0.55))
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
    chaos_mh = max(1.0, stats.chaos_max_hit)

    for _ in range(runs):
        boss_hp = boss.hp
        life = max_life
        es = max_es
        mana = max_mana
        infernal_flame = 0.0
        life_flask_charges = 0 if stats.no_life_flask_recovery else 5
        mana_flask_charges = 5
        es_recharge_delay = 0.0
        delayed_hits: list[tuple[float, float]] = []      # (due_t, echo_dmg) for Phased Form-style delayed hits
        stagger_dots: list[tuple[float, float]] = []      # (end_t, dps_rate) for Grasping Wounds-style delayed DoT

        # Active PoE2 Spirit defensive layer timers
        ghost_shrouds = 4 if has_ghost_dance else 0
        ghost_shroud_timer = 0.0
        conv_cd = 0.0
        conv_uninterruptible = 0.0
        ton_timer = 0.0
        mana_remnant_timer = 0.0
        alch_timer = 0.0

        # Boss Freeze / Heavy Stun buildup window (short 3s CC burst every ~12s, NOT permanent 100% frozen!)
        cc_buildup = 0.0
        boss_cc_timer = 0.0
        has_cc_buildup = (stats.freeze_chance >= 15.0) or ("cold" in mg_tags) or ("slam" in mg_tags)
        cc_rate_per_s = 0.085 if stats.freeze_chance >= 30.0 else (0.065 if has_cc_buildup else 0.0)

        t = 0.0
        next_hit = boss.hit_interval
        next_slam = boss.slam_interval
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
            if conv_cd > 0:
                conv_cd = max(0.0, conv_cd - dt)
            if conv_uninterruptible > 0:
                conv_uninterruptible = max(0.0, conv_uninterruptible - dt)

            # Ghost Dance shroud generation (1 every 3.0s, max 4)
            if has_ghost_dance:
                ghost_shroud_timer += dt
                if ghost_shroud_timer >= 3.0:
                    ghost_shroud_timer -= 3.0
                    ghost_shrouds = min(4, ghost_shrouds + 1)

            # Time of Need periodic heal (every 8s)
            if has_time_of_need:
                ton_timer += dt
                if ton_timer >= 8.0:
                    ton_timer -= 8.0
                    life = min(max_life, life + max_life * 0.18 + 180.0)

            # Alchemist's Boon passive flask charge regeneration
            if has_alchemist_boon:
                alch_timer += dt
                if alch_timer >= 12.0:
                    alch_timer -= 12.0
                    life_flask_charges = min(5, life_flask_charges + 1)
                    mana_flask_charges = min(5, mana_flask_charges + 1)

            # Phase transition invulnerability window (2.5s)
            if phase_stall > 0:
                phase_stall -= dt
            else:
                active_ticks += 1
                # Mana / Blood Magic / LifeCost / ES Sacrifice / Infernal Flame consumption
                is_passive_tick = ("totem" in mg_tags) or (stats.total_dot_dps > stats.effective_dps * 0.55 and "duration" in mg_tags)
                eff_cast_spd = min(0.45, max(0.2, stats.speed)) if is_passive_tick else max(0.2, stats.speed)
                casts_this_tick = eff_cast_spd * dt
                mana_needed = 0.0 if blood_magic else (max(0.0, stats.mana_cost) * casts_this_tick)
                mana_gain = (
                    max(0.0, stats.mana_regen)
                    + max(0.0, stats.mana_leech_rate)
                    + max(0.0, stats.mana_on_hit_rate)
                ) * dt
                mana = min(max_mana, mana + mana_gain)

                if has_mana_remnants:
                    mana_remnant_timer += dt
                    if mana_remnant_timer >= 3.5:
                        mana_remnant_timer -= 3.5
                        mana = min(max_mana, mana + max_mana * 0.14)

                if mana < mana_needed and mana_flask_charges > 0:
                    mana = min(max_mana, mana + max_mana * 0.45)
                    mana_flask_charges -= 1

                if mana >= mana_needed or mana_needed <= 0.1:
                    mana = max(0.0, mana - mana_needed)
                    mana_ok_ticks += 1
                    cadence = _skill_boss_uptime_factor(main_gem, stats.speed) * max(0.2, min(1.0, float(combo_rotation_mult)))
                    base_up = 0.94 if is_passive_tick else (0.84 + max(0.0, stats.move_speed_mod - 1.0) * 0.25)
                    uptime = min(0.97, base_up) * cadence
                    dmg = max(0.0, stats.effective_dps * meta_dps_mult) * dt * uptime * rng.uniform(0.92, 1.08)
                    boss_hp -= dmg
                    damage_dealt += dmg
                    # Pay Blood Magic / Sanguimancy LifeCost, Eldritch Empowerment ES sacrifice, Grinning Immolation & Pyromantic Pact
                    life_spend = (max(0.0, stats.mana_cost) if blood_magic else 0.0) + max(0.0, getattr(stats, "life_cost", 0.0))
                    if life_spend > 0.0 and not (eternal_life and es > 0.0):
                        life -= life_spend * casts_this_tick * uptime
                    if es_sac_frac > 0.0 and es > 0.0:
                        es = max(0.0, es - max_es * es_sac_frac * casts_this_tick * uptime)
                    if self_ignite_dps > 0.0:
                        es, mana, life, _ = _apply_hit_damage(self_ignite_dps * dt, es, mana, life)
                    if has_infernal_flame and mana_needed > 0.0:
                        infernal_flame += mana_needed
                        if infernal_flame >= max_mana:
                            infernal_flame = 0.0
                            nuke = (max_life + max_es) * max(0.10, 1.0 - min(90.0, stats.fire_res) / 100.0)
                            es, mana, life, _ = _apply_hit_damage(nuke, es, mana, life)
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

                # Advance Freeze / Heavy Stun buildup meter while dealing damage -> brief 3.0s CC burst window
                if cc_rate_per_s > 0.0 and boss_cc_timer <= 0.0 and boss_hp > 0:
                    cc_buildup += cc_rate_per_s * dt
                    if cc_buildup >= 1.0:
                        cc_buildup = 0.0
                        boss_cc_timer = 3.0
                elif boss_cc_timer > 0.0:
                    boss_cc_timer = max(0.0, boss_cc_timer - dt)

                # Check phase transition triggers
                while phase_breaks and boss_hp <= phase_breaks[0]:
                    phase_breaks.pop(0)
                    phase_stall = 2.5

            # Passive Recovery (Life Regen + Life Recharge for Eternal Youth + ES Regen + PoB2 ES Recharge + Convalescence)
            life = min(max_life, life + max(0.0, stats.life_regen) * dt)
            if life_recharge_ps > 0.0 and es_recharge_delay <= 0.0:
                life = min(max_life, life + life_recharge_ps * dt)
            if max_es > 0:
                if stats.es_regen > 0:
                    es = min(es_cap, es + stats.es_regen * dt)
                # Trigger Convalescence when ES dips below 45%
                if has_convalescence and conv_cd <= 0 and es < max_es * 0.45:
                    conv_cd = 14.0
                    conv_uninterruptible = 3.0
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
                        if es >= echo_dmg:
                            es -= echo_dmg
                        else:
                            rem_e = echo_dmg - es
                            es = 0.0
                            life -= rem_e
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
                if dot_tick > 0.0:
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
                    life_flask_charges = 0 if stats.no_life_flask_recovery else 5
                    mana_flask_charges = 5
                    es_recharge_delay = 0.0
                    delayed_hits.clear()
                    stagger_dots.clear()
                    continue
                dead = True
                break

            # Emergency life flask (disabled if Vaal Pact / no_life_flask_recovery)
            if not stats.no_life_flask_recovery and life < max_life * 0.55 and life_flask_charges > 0:
                life = min(max_life, life + max_life * 0.45)
                life_flask_charges -= 1

            # Incoming normal boss hit (one damage type per swing, skipped during invulnerable phases or Frozen/Stunned window)
            if t >= next_hit and boss_hp > 0 and phase_stall <= 0 and boss_cc_timer <= 0.0:
                next_hit += boss.hit_interval * rng.uniform(0.85, 1.15)
                if rng.random() > kite_avoid_p and rng.random() > evade_p and rng.random() > block_p:
                    roll = rng.random()
                    if roll < 0.45:
                        hit_dmg = _mitigated_damage(boss.base_phys_hit * rng.uniform(0.8, 1.2), phys_mh, pool, armour=stats.armour, is_phys=True)
                    elif roll < 0.85:
                        hit_dmg = _mitigated_damage(boss.base_ele_hit * rng.uniform(0.8, 1.2), ele_mh, pool)
                    else:
                        hit_dmg = 0.0 if getattr(stats, "chaos_immune", False) else _mitigated_damage(boss.base_chaos_hit * rng.uniform(0.8, 1.2), chaos_mh, pool)
                    if hit_dmg > 0.0:
                        # PoE2 Deflection layer reduces hit damage taken
                        if deflect_p > 0 and rng.random() < deflect_p:
                            hit_dmg *= deflect_mult
                        if conv_uninterruptible <= 0:
                            es_recharge_delay = es_delay_cfg
                        es, mana, life, life_loss = _apply_hit_damage(hit_dmg, es, mana, life)
                        if life > 0 and stagger_echo_ratio > 0.0:
                            if stagger_is_dot and life_loss > 0.0:
                                stagger_dots.append((t + stagger_delay_s, (life_loss * stagger_echo_ratio) / stagger_delay_s))
                            elif not stagger_is_dot:
                                delayed_hits.append((t + stagger_delay_s, hit_dmg * stagger_echo_ratio))
                        # Ghost Dance triggers immediately on hit if still alive (recover ES = 5% of Evasion)
                        if life > 0 and has_ghost_dance and ghost_shrouds > 0 and max_es > 0:
                            ghost_shrouds -= 1
                            es = min(es_cap, es + max(80.0, stats.evasion * 0.055))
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
                            life_flask_charges = 0 if stats.no_life_flask_recovery else 5
                            mana_flask_charges = 5
                            es_recharge_delay = 0.0
                            delayed_hits.clear()
                            stagger_dots.clear()
                        else:
                            dead = True

            # Incoming telegraphed heavy slam (single damage-type slam tested directly against Max Hit Taken)
            if not dead and t >= next_slam and boss_hp > 0 and phase_stall <= 0 and boss_cc_timer <= 0.0:
                next_slam += boss.slam_interval * rng.uniform(0.9, 1.15)
                if rng.random() > slam_dodge_p:
                    sroll = rng.random()
                    if sroll < 0.45:
                        slam_dmg = _mitigated_damage(boss.slam_phys * rng.uniform(0.85, 1.15), phys_mh, pool, armour=stats.armour, is_phys=True)
                    elif sroll < 0.85:
                        slam_dmg = _mitigated_damage(boss.slam_ele * rng.uniform(0.85, 1.15), ele_mh, pool)
                    else:
                        slam_dmg = 0.0 if getattr(stats, "chaos_immune", False) else _mitigated_damage(boss.slam_chaos * rng.uniform(0.85, 1.15), chaos_mh, pool)
                    if slam_dmg > 0.0:
                        if deflect_p > 0 and rng.random() < deflect_p:
                            slam_dmg *= deflect_mult
                        if conv_uninterruptible <= 0:
                            es_recharge_delay = es_delay_cfg
                        es, mana, life, slam_life_loss = _apply_hit_damage(slam_dmg, es, mana, life)
                        if life > 0 and stagger_echo_ratio > 0.0:
                            if stagger_is_dot and slam_life_loss > 0.0:
                                stagger_dots.append((t + stagger_delay_s, (slam_life_loss * stagger_echo_ratio) / stagger_delay_s))
                            elif not stagger_is_dot:
                                delayed_hits.append((t + stagger_delay_s, slam_dmg * stagger_echo_ratio))
                        if life > 0 and has_ghost_dance and ghost_shrouds > 0 and max_es > 0:
                            ghost_shrouds -= 1
                            es = min(es_cap, es + max(80.0, stats.evasion * 0.055))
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
                            life_flask_charges = 0 if stats.no_life_flask_recovery else 5
                            mana_flask_charges = 5
                            es_recharge_delay = 0.0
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
) -> MapSimReport:
    """Simulate full PoE2 Waystone map clear (pack clearing + movement + rares + map boss).

    When `boss_stats` is supplied (Weapon Set 1), pack clearing uses `stats` (Weapon Set 2)
    and optional `clear_gem` (Set-2 Clear Skill), then automatically swaps to `boss_stats` +
    `main_gem` for the Map Boss encounter!
    """
    ps = normalize_playstyle(playstyle)
    mp = MAP_PROFILES[profile] if isinstance(profile, str) else profile
    rng = random.Random(seed)
    pack_gem = clear_gem if clear_gem is not None else main_gem

    buffs_low = {b.lower() for b in (stats.active_buffs or [])}
    has_ghost_dance = "ghost dance" in buffs_low
    has_grim_feast = "grim feast" in buffs_low
    has_blink = "blink" in buffs_low
    has_herald_clear = any(
        h in buffs_low
        for h in ("herald of ice", "herald of thunder", "herald of ash", "herald of blood", "herald of plague")
    )

    coverage = _skill_coverage_factor(pack_gem, aoe_mod=stats.area_of_effect_mod, stats=stats)
    move_mps = max(2.5, 5.2 * max(0.6, stats.move_speed_mod))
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
    max_mana = max(20.0, stats.mana_unreserved if getattr(stats, "mana_unreserved", 0.0) > 0 else stats.mana)
    pool = max_life + max_es + (max_mana * mom_frac)
    evade_p = _evasion_avoid_prob(stats.evasion, enemy_accuracy=950.0, pob_evade_chance=stats.evade_chance)
    block_p = min(0.75, max(0.0, stats.block_chance / 100.0))
    deflect_p = min(0.85, max(0.0, stats.deflect_chance / 100.0))
    deflect_mult = max(0.35, 1.0 - max(0.0, min(65.0, stats.deflect_effect)) / 100.0)
    # Use un-avoided hit mitigation (NOT pool/total_ehp) so Evade/Block/Deflect are never double-counted!
    base_mh = max(1.0, min(max(1.0, stats.phys_max_hit), max(1.0, stats.min_ele_max_hit)))
    mit_factor = max(0.08, min(2.0, pool / base_mh))
    es_recharge_map_ps = max(0.0, stats.es_recharge_rate) if getattr(stats, "es_recharge_applies_to_es", True) else 0.0
    es_cap = max_es  # PoE2 0.5 Grim Feast no longer grants ES overflow
    meta_dps_mult = honest_meta_dps_multiplier(pack_gem, stats)

    completions = 0
    survivals = 0
    total_time = 0.0
    total_pack_time = 0.0
    total_travel_time = 0.0
    total_boss_time = 0.0

    pack_rot = 1.0 if clear_gem is not None else max(0.2, min(1.0, float(combo_rotation_mult)))
    eff_dps = max(1.0, stats.effective_dps * meta_dps_mult * _skill_boss_uptime_factor(pack_gem, stats.speed) * pack_rot)
    # Pack minimum engagement delay: Hexblast must wait on curse expiry (~3.2s), 2-button skills pay setup time,
    # heavy channelling/charge-up boss nukes (Plasma Blast, Flameblast, Snipe) pay honest charge time per pack,
    # while high-speed + high-coverage / Herald screen-clearers smoothly drop down to ~0.18s/pack!
    pack_min_clear_s = 0.35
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
    rare_mh = max(1.0, min(stats.phys_max_hit, stats.min_ele_max_hit))

    for run_idx in range(runs):
        life = max_life
        es = max_es
        dead = False
        had_death = False
        map_portals_left = 1 if ps == "softcore" else 0
        portal_penalty_t = 0.0

        # 1. Travel time across all packs
        travel_t = (mp.num_packs * eff_pack_dist) / move_mps

        # 2. Pack clearing (scaled by skill coverage + AoE/Proj/Chain/Herald vs mobs per pack)
        pack_t = 0.0
        effective_pack_dps = eff_dps * min(mp.mobs_per_pack, coverage)
        for _ in range(mp.num_packs):
            pack_hp = mp.mob_hp * mp.mobs_per_pack * rng.uniform(0.85, 1.15)
            # Respect real skill setup / expiry delay per pack even if one-shotting
            t_clear = max(pack_min_clear_s, pack_hp / effective_pack_dps)
            pack_t += t_clear

            # Incoming pack chip damage while engaging
            if rng.random() > evade_p * 0.7:
                chip = mp.pack_dps_incoming * min(t_clear, 2.5) * mit_factor * (1.0 - block_p * 0.5)
                if deflect_p > 0:
                    chip *= (1.0 - deflect_p) + deflect_p * deflect_mult
                if es >= chip:
                    es -= chip
                else:
                    life -= (chip - es)
                    es = 0.0
                if life > 0 and has_ghost_dance and max_es > 0:
                    es = min(es_cap, es + max(60.0, stats.evasion * 0.05))
            # Recovery while clearing & moving to next pack (Regen + Leech + On-Kill + Grim Feast + ES Recharge)
            step_travel = eff_pack_dist / move_mps
            life_gain = (
                (max(0.0, stats.life_regen) + max(0.0, stats.life_leech_rate) + max(0.0, stats.life_on_hit_rate)) * (t_clear + step_travel * 0.6)
                + max(0.0, stats.life_on_kill) * mp.mobs_per_pack
                + max_life * 0.05
            )
            life = min(max_life, life + life_gain)
            if max_es > 0:
                es_gain = (
                    (max(0.0, stats.es_regen) + max(0.0, stats.es_leech_rate)) * t_clear
                    + max(0.0, stats.es_on_kill) * mp.mobs_per_pack
                    + es_recharge_map_ps * max(0.0, step_travel - stats.es_recharge_delay * 0.45)
                )
                es = min(es_cap, es + es_gain)
            if life <= 0:
                had_death = True
                if map_portals_left > 0:
                    map_portals_left -= 1
                    portal_penalty_t += 10.0
                    life = max_life
                    es = max_es
                else:
                    dead = True
                    break

        # 3. Rare monsters
        if not dead:
            for _ in range(mp.num_rares):
                r_hp = mp.rare_hp * rng.uniform(0.85, 1.25)
                t_rare = max(0.5, r_hp / eff_dps)
                pack_t += t_rare
                if t_rare > 1.2 and rng.random() > evade_p and rng.random() > block_p:
                    burst = _mitigated_damage(mp.rare_burst_hit * rng.uniform(0.8, 1.2), rare_mh, pool)
                    if deflect_p > 0 and rng.random() < deflect_p:
                        burst *= deflect_mult
                    if es >= burst:
                        es -= burst
                    else:
                        life -= (burst - es)
                        es = 0.0
                    if life <= 0:
                        had_death = True
                        if map_portals_left > 0:
                            map_portals_left -= 1
                            portal_penalty_t += 10.0
                            life = max_life
                            es = max_es
                        else:
                            dead = True
                            break
                life = min(
                    max_life,
                    life + (max(0.0, stats.life_regen) + max(0.0, stats.life_leech_rate)) * 2.0 + max(0.0, stats.life_on_kill) + max_life * 0.12,
                )
                es = min(es_cap, max(es, max_es))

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
) -> SimSuiteReport:
    """Run Pinnacle Boss (Weapon Set 1) & Juiced T15 Map (Weapon Set 2 / Clear Skill if present) simulations."""
    ps = normalize_playstyle(playstyle)
    boss_s = evaluation.stats
    map_s = map_evaluation.stats if (map_evaluation and map_evaluation.ok) else boss_s
    pinnacle = simulate_boss_encounter(
        boss_s, "pinnacle_boss", runs=boss_runs, seed=seed, main_gem=main_gem,
        combo_rotation_mult=combo_rotation_mult, playstyle=ps,
    )
    t15_map = simulate_map_run(
        map_s, main_gem=main_gem, profile="waystone_t15_juiced", runs=map_runs,
        seed=seed + 101, boss_stats=boss_s, combo_rotation_mult=combo_rotation_mult,
        clear_gem=clear_gem, playstyle=ps,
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
