"""Exact bit-for-bit parity tests and benchmarks for the native C simulation kernel (`sim_native.py`).

Tests:
  1. Exact CPython MT19937 parity over 100,000 consecutive `random()`, `uniform()`, and `randrange()` draws,
     plus `py_rng_to_mt_state` / `mt_state_to_py_rng` round-trip sync.
  2. Runtime fallback via `POE2_DISABLE_NATIVE_SIM=1` and unsupported feature sentinels.
  3. Kernel A: exact bit-for-bit parity of `uses_to_kill_c`, `whole_uses_c`, and `hit_and_burn_c`.
  4. Kernel B: exact bit-for-bit parity of `boss_trial_loop_c` against `sim.simulate_boss_encounter`
     across 25+ diverse builds, mechanics, and all 5 scripted Pinnacle ladder bosses.
  5. Kernel C: exact bit-for-bit parity of `prepare_map_run_native` / `run_map_packs_and_rares_c`
     against `sim.simulate_map_run` across 15+ map builds, scenarios, and rolled `map_device` plans.
"""

from __future__ import annotations

import math
import os
import random
from dataclasses import replace
from typing import Any

import pytest

from poe2_engine import pinnacle as ash
from poe2_engine import sim, sim_native

pytestmark = pytest.mark.skipif(
    not sim_native.is_available() and not os.environ.get("POE2_REQUIRE_NATIVE_SIM"),
    reason="native _sim_kernel library not built or disabled via POE2_DISABLE_NATIVE_SIM",
)
from poe2_engine.combat_mechanics import CompoundingBurn
from poe2_engine.data_extractor import GemInfo
from poe2_engine.map_device import workload
from poe2_engine.pob_runtime import BuildStats
from poe2_engine.scoring import delivery_buffs, honest_meta_dps_multiplier, normalize_playstyle


def _make_stats(**kw: object) -> BuildStats:
    base: dict[str, object] = dict(
        total_dps=0.0, combined_dps=0.0, full_dps=0.0, total_dot_dps=0.0,
        average_damage=180_000.0, speed=2.0, hit_chance=100.0, crit_chance=30.0,
        crit_multiplier=3.2, effective_dps=450_000.0,
        life=3000.0, energy_shield=0.0, mana=900.0, mana_unreserved=700.0,
        mana_cost=24.0, mana_regen=90.0, life_regen=150.0, life_leech_rate=250.0,
        total_ehp=35000.0,
        phys_max_hit=5000.0, fire_max_hit=15000.0, cold_max_hit=15000.0,
        lightning_max_hit=15000.0, min_ele_max_hit=15000.0, chaos_max_hit=5000.0,
        fire_res=75.0, cold_res=75.0, lightning_res=75.0, chaos_res=45.0,
        armour=6000.0, evasion=0.0, block_chance=0.0,
        str_val=160.0, dex_val=160.0, int_val=160.0,
        req_str=80.0, req_dex=80.0, req_int=80.0,
        spirit=160.0, spirit_unreserved=10.0,
        move_speed_mod=1.30,
        physical_dps=450_000.0,
    )
    base.update(kw)
    if "min_ele_max_hit" in kw:
        emh = float(kw["min_ele_max_hit"])  # type: ignore[arg-type]
        base.setdefault("fire_max_hit", emh)
        base.setdefault("cold_max_hit", emh)
        base.setdefault("lightning_max_hit", emh)
    if float(base["total_dps"]) <= 0.0:  # type: ignore[arg-type]
        base["total_dps"] = base["effective_dps"]
        base["combined_dps"] = base["effective_dps"]
        base["full_dps"] = base["effective_dps"]
    return BuildStats(**base)  # type: ignore[arg-type]


def _make_gem(name: str, tags: tuple[str, ...] = ("attack", "projectile"), desc: str = "") -> GemInfo:
    return GemInfo(
        id=name.replace(" ", ""),
        game_id="Metadata/Items/Gems/" + name.replace(" ", ""),
        name=name,
        granted_effect_id=name.replace(" ", "") + "Player",
        gem_type="Active",
        tier=1,
        req_level=1,
        req_str=0,
        req_dex=0,
        req_int=0,
        natural_max_level=20,
        tags=list(tags),
        weapon_types=[],
        cast_time=1.0,
        is_support=False,
        is_spirit=False,
        spirit_cost=0,
        description=desc,
    )


@sim._snapshot_constants
def _run_boss_native_mirror(
    stats: BuildStats,
    profile: sim.BossProfile | str = "pinnacle_boss",
    runs: int = 12,
    seed: int = 1337,
    main_gem: GemInfo | None = None,
    combo_rotation_mult: float = 1.0,
    playstyle: str = "softcore",
    has_life_remnants: bool = False,
    *,
    execution_profile: str = "competent",
    initial_state: dict[str, float] | None = None,
    _convalescence_probe: sim.ConvalescenceProbe | None = None,
    extra_portals_override: int | None = None,
    recovery_mult: float = 1.0,
    damage_mult: float = 1.0,
    monster_speed_mult: float = 1.0,
    stop_on_death: bool = False,
    main_geometry: Any | None = None,
    partner_geometry: Any | None = None,
) -> sim.BossSimReport:
    """Exact mirror of `sim.simulate_boss_encounter` setup calling `sim_native.boss_trial_loop_c`."""
    ps = normalize_playstyle(playstyle)
    boss = sim.BOSS_PROFILES[profile] if isinstance(profile, str) else profile
    script = ash.script(boss.script)
    damage_required = boss.hp if script is None else ash.damage_to_kill() if boss.script == "ash" else script.damage_to_kill()
    extra_portals = max(0, int(extra_portals_override)) if extra_portals_override is not None else (
        int(boss.retries_allowed) if ps == "softcore" else 0
    )
    rec_m = max(0.10, float(recovery_mult))
    dmg_m = max(0.25, float(damage_mult))
    mspd_m = max(0.50, float(monster_speed_mult))

    gc = sim._constants()
    base_deflect_eff = float(gc.get("baseDeflectEffect", 40.0))
    max_deflect_eff = float(gc.get("maxDeflectEffect", 100.0))
    base_es_delay = float(gc.get("baseEsRechargeDelay", 4.0))
    boss_acc = sim._monster_accuracy(boss.enemy_level, boss.enemy_accuracy)

    dt = 0.25
    max_life = sim._effective_max_life(stats)
    max_es = max(0.0, stats.energy_shield)
    mom_frac = min(1.0, max(0.0, float(getattr(stats, "mind_over_matter_pct", 0.0) or 0.0) / 100.0))
    unreserved_mana = max(0.0, float(getattr(stats, "mana_unreserved", 0.0) or 0.0))
    max_mana = unreserved_mana
    pool = max_life + max_es + (max_mana * mom_frac)
    chaos_pool = sim._chaos_hit_pool(stats, pool)
    normal_chaos_es = getattr(stats, "chaos_not_double_es_damage", False)
    evade_p = sim._evasion_avoid_prob(stats.evasion, enemy_accuracy=boss_acc, pob_evade_chance=stats.evade_chance)
    block_p, spell_block_p, dmg_taken_on_block = sim._effective_block_probs(stats)
    deflect_p = sim._additional_deflect_chance(stats)
    recent_hit = sim._HitRecently(stats, evade_p, deflect_p)
    deflect_eff = float(stats.deflect_effect) if float(getattr(stats, "deflect_effect", 0.0) or 0.0) > 0.0 else base_deflect_eff
    deflect_mult = max(0.0, 1.0 - max(0.0, min(max_deflect_eff, deflect_eff)) / 100.0)
    armour_ele_pct = max(0.0, float(getattr(stats, "armour_applies_to_ele_pct", 0.0) or 0.0))
    min_ele_res = getattr(stats, f"{script.ele}_res") if script else min(stats.fire_res, stats.cold_res, stats.lightning_res)
    chaos_res_frac = min(0.90, max(-0.60, float(stats.chaos_res) / 100.0))
    chaos_immune = bool(getattr(stats, "chaos_immune", False))

    buffs_low = delivery_buffs(stats)
    has_ghost_dance = "ghost dance" in buffs_low
    conv = _convalescence_probe
    if conv is not None and not conv.available(stats):
        conv = None
    from poe2_engine.combat_mechanics import training_verified
    from poe2_engine.official_credit import allowed, cautious_rate
    remnant_rule = getattr(stats, "mana_remnants", None)
    if remnant_rule and not training_verified("mana_remnants_boss_collection"):
        remnant_rule = None
    has_life_remnants = bool(has_life_remnants or "life remnants" in buffs_low)
    has_time_of_need = "time of need" in buffs_low
    has_alchemist_boon = "alchemist's boon" in buffs_low and allowed("alchemists_boon_passive_charge_income", "income")
    meta_dps_mult = honest_meta_dps_multiplier(main_gem, stats)
    tc_boss_up, tc_via_blasp = sim._curse_effective_uptime(
        stats, buffs_low, "temporal chains", aura_up=1.0, hoc_up=0.88, hand_up=0.72,
    )
    has_temp_chains_boss = (
        tc_boss_up > 0.0
        and allowed("temporal_chains_slow", "share_by_hand_boss")
        and (not tc_via_blasp or allowed("blasphemy_aura_exit", "uptime"))
    )
    enf_boss_up, _ = sim._curse_effective_uptime(
        stats, buffs_low, "enfeeble", aura_up=1.0, hoc_up=0.88, hand_up=0.72,
    )
    has_enfeeble_boss = enf_boss_up > 0.0
    boss_interval_mult = ((1.0 + 0.15 * tc_boss_up) if has_temp_chains_boss else 1.0) / mspd_m
    enfeeble_boss_dmg_mult = ((1.0 - 0.11 * enf_boss_up) if has_enfeeble_boss else 1.0) * dmg_m

    es_delay_cfg = max(0.5, min(10.0, stats.es_recharge_delay if stats.es_recharge_delay > 0 else base_es_delay))
    es_recharge_ps = (max(0.0, stats.es_recharge_rate) * rec_m) if getattr(stats, "es_recharge_applies_to_es", True) else 0.0
    life_recharge_ps = (max(0.0, getattr(stats, "life_recharge", 0.0)) * rec_m) if getattr(stats, "es_recharge_applies_to_life", False) else 0.0
    es_cap = max_es
    blood_magic = bool(getattr(stats, "blood_magic", False))
    eternal_life = bool(getattr(stats, "eternal_life", False))
    eternal_youth = bool(
        getattr(stats, "eternal_youth", False)
        or (getattr(stats, "es_recharge_applies_to_life", False) and not getattr(stats, "es_recharge_applies_to_es", True))
    )
    lf = sim._recovery_flask(stats, "life")
    mf = sim._recovery_flask(stats, "mana")
    life_flask_base = lf.amount * (0.5 if eternal_youth else 1.0)
    life_flask_total = life_flask_base * rec_m
    life_flask_instant_amt = life_flask_base * lf.instant
    mana_flask_total = mf.amount
    es_cost_drain_ps = stats.effective_es_drain_per_sec(max(0.2, stats.speed))
    self_ignite_dps = (
        (max_life + max_es) * 0.15 * max(0.10, 1.0 - min(90.0, stats.fire_res) / 100.0) * min(1.0, max(0.0, stats.crit_chance) / 25.0)
        if getattr(stats, "self_ignite_on_crit", False) and stats.crit_chance >= 5.0
        else 0.0
    )
    has_infernal_flame = bool(getattr(stats, "has_infernal_flame", False))
    max_infernal_flame = max(20.0, 2.0 * max(float(stats.mana or 0.0), unreserved_mana))
    charged = main_gem is not None and main_gem.name in sim.CHARGED_SKILLS and stats.speed > 0.05
    ailments = 0.0
    if stats.burn is None and min(stats.first_ailment_dps, stats.ailment_seconds) > 0 and stats.speed > 0.05:
        ailments = max(0.0, min(stats.ailment_dps, stats.total_dot_dps, stats.effective_dps))
    working = replace(stats, total_dot_dps=stats.total_dot_dps - ailments) if ailments else stats
    blink_cd = max(0.0, float(getattr(stats, "blink_cooldown", 0.0) or 0.0))
    has_blink = ("blink" in {str(b).lower() for b in (stats.active_buffs or ())}) and blink_cd > 0.0
    slam_dodge_p, dodge_pause_s = sim._build_telegraph_dodge_profile(
        working, main_gem,
        execution_profile=execution_profile, geometry=main_geometry, partner_geometry=partner_geometry,
        charge_apart=charged,
    )
    stagger_pct = max(0.0, min(75.0, float(stats.stagger_delay_pct or 0.0)))
    stagger_delay_s = max(0.5, float(stats.stagger_delay_seconds or 0.0)) if stagger_pct > 0 else 0.0
    stagger_echo_ratio = (stagger_pct / max(1.0, 100.0 - stagger_pct)) if stagger_pct > 0 else 0.0
    stagger_is_dot = bool(stats.stagger_is_dot)
    mg_tags = set(main_gem.tags) if main_gem is not None else set()
    is_passive_dmg = (
        ("minion" in mg_tags)
        or ("totem" in mg_tags)
        or (working.total_dot_dps > stats.effective_dps * 0.55 and "duration" in mg_tags and "channelling" not in mg_tags and stats.burn is None)
    )
    ms_bonus = max(0.0, stats.move_speed_mod - 1.0) * 0.35
    boss_meatshield_ok = (
        sim._is_eligible_meatshield(main_gem, stats, buffs_low, mg_tags)
        and allowed(
            "minion_deaths_in_boss_fights",
            "boss_target_share",
            actor=main_gem.name if main_gem is not None else "Minion",
            source="sim",
        )
    )
    if "minion" in mg_tags or "totem" in mg_tags:
        is_melee_boss = False
        kite_avoid_p = min(0.68, 0.50 + ms_bonus) if boss_meatshield_ok else min(0.58, 0.38 + ms_bonus)
    elif ("melee" in mg_tags) and ("projectile" not in mg_tags):
        is_melee_boss = True
        kite_avoid_p = min(0.42, 0.22 + ms_bonus * 0.85)
    else:
        is_melee_boss = False
        kite_avoid_p = min(0.58, 0.38 + ms_bonus)

    from poe2_engine.rotation_optimizer import merged_ignite, shotgun_overlap_factor as _sg_ov_boss
    sg_boss = _sg_ov_boss(
        stats.projectile_count,
        can_shotgun=bool(not getattr(stats, "projectiles_not_fired", False) and (getattr(stats, "can_shotgun", False) or stats.skill_flags.get("merging"))),
        projectiles_not_fired=bool(getattr(stats, "projectiles_not_fired", False)),
        spread_std_dev=float(getattr(stats, "spread_std_dev", 0.0) or 0.0),
        target="pinnacle",
        main_gem=main_gem,
    )
    sk_up_boss = sim._skill_boss_uptime_factor(main_gem, stats, hits_only=ailments > 0)
    if (
        main_gem is not None and "payoff" in mg_tags and sk_up_boss == 0.72
        and ((not getattr(stats, "projectiles_not_fired", False) and bool(getattr(stats, "can_shotgun", False)))
             or float(combo_rotation_mult) != 1.0)
    ):
        sk_up_boss = 1.0
    cadence = sk_up_boss * max(0.0, min(1.0, float(combo_rotation_mult)))
    if stats.skill_flags.get("paid_contact_cycle"):
        sg_boss = cadence = 1.0
    mob_up = boss.mobility_uptime_melee if is_melee_boss else boss.mobility_uptime_ranged
    if is_passive_dmg:
        mob_up = max(mob_up, 0.96)
    is_passive_tick = ("totem" in mg_tags) or (
        working.total_dot_dps > stats.effective_dps * 0.55 and "duration" in mg_tags and "channelling" not in mg_tags and stats.burn is None
    )
    eff_cast_spd = min(0.45, max(0.2, stats.speed)) if is_passive_tick and not stats.placement_share else max(0.2, stats.speed)
    es_sacrifice_ps = stats.es_sacrifice_per_sec(eff_cast_spd)
    es_loss_ps = stats.es_loss_per_sec(eff_cast_spd) if hasattr(stats, "es_loss_per_sec") else 0.0
    conv_early_end_resumes_cd = bool(
        conv is not None
        and allowed("convalescence_recharge_end", "cooldown_after_early_end", actor="Convalescence", source="sim")
    )
    raw_skill_cost = stats.effective_mana_drain_per_sec(eff_cast_spd) * dt
    mana_needed = 0.0 if (blood_magic or has_infernal_flame) else raw_skill_cost
    base_up = 0.94 if is_passive_tick else (0.84 + max(0.0, stats.move_speed_mod - 1.0) * 0.25)
    pays_es = stats.es_cost > 0 or stats.es_per_second_cost > 0
    es_pause = 0.0
    if pays_es:
        from poe2_engine.rotation_optimizer import energy_shield_plan
        cadence = min(1.0, cadence / max(0.01, stats.es_share))
        es_pause = max(1.0, energy_shield_plan(stats)[1])
    base_uptime = min(0.97, base_up) * cadence * mob_up
    life_spend_ps = stats.effective_life_drain_per_sec(eff_cast_spd)
    dot_dps_boss = max(0.0, min(stats.effective_dps, max(0.0, stats.total_dot_dps - merged_ignite(stats, sg_boss))))
    hit_dps_boss = max(0.0, stats.effective_dps - dot_dps_boss)
    delivered_dps_base = max(0.0, (hit_dps_boss * sg_boss + dot_dps_boss) * meta_dps_mult)
    merged = min(ailments, merged_ignite(stats, sg_boss))
    ailments_base = min(delivered_dps_base, (ailments - merged + merged * sg_boss) * meta_dps_mult)
    delivered_dps_base -= ailments_base

    arena_ele_mult = max(0.10, 1.0 - min(90.0, min_ele_res) / 100.0)
    arena_chaos_mult = 0.0 if chaos_immune else max(0.10, 1.0 - chaos_res_frac)
    arena_dot_eff_ps = boss.arena_dot_dps * dmg_m * (0.70 * arena_ele_mult + 0.30 * arena_chaos_mult)
    arena_tick = arena_dot_eff_ps * dt
    mana_gain = (max(0.0, stats.mana_regen) + max(0.0, stats.mana_leech_rate) + max(0.0, stats.mana_on_hit_rate)) * dt
    upkeep = 0.0 if (blood_magic or has_infernal_flame or stats.burn) else stats.upkeep_mana * dt
    mana_gain -= upkeep
    burn = stats.burn
    mana_flask_at = max(mana_needed, max_mana * 0.30, burn.cost if burn else 0.0)
    life_flask_at = max_life * 0.60
    life_flask_rate = life_flask_total * (1 - lf.instant) / lf.duration
    mana_flask_rate = mana_flask_total * (1 - mf.instant) / mf.duration
    life_regen_tick = 0.0 if stats.no_life_flask_recovery else max(0.0, stats.life_regen) * rec_m * dt
    es_regen_tick = stats.es_regen * rec_m * dt
    es_leech_tick = stats.es_leech_rate * rec_m * dt
    life_gain_tick = (max(0.0, stats.life_leech_rate) + max(0.0, stats.life_on_hit_rate)) * rec_m * dt
    leech_tick = stats.life_leech_rate * rec_m * dt
    can_overleech = stats.life_leech_overflow and leech_tick > 0.0
    damage_tick = delivered_dps_base * dt
    ailment_tick = ailments_base * dt
    flows = 0.0 if charged else 1.0
    uses = sim._UseClock(main_gem, stats, ailments, charged, dt) if ailments or charged else None
    clips = sim._ClipClock.of(stats)
    life_remnant_gain = 0.0
    if has_life_remnants and not chaos_immune and stats.hit_chance > 0 and training_verified("life_remnants_collection"):
        life_remnant_gain = sim.LIFE_REMNANT / 3.0 * cautious_rate("life_remnants_collection") * dt

    phys_mh = max(1.0, stats.phys_max_hit)
    typed_mh = getattr(stats, f"{script.ele}_max_hit") if script else 0.0
    ele_mh = max(1.0, typed_mh if typed_mh > 0 else stats.min_ele_max_hit)
    chaos_mh = float(stats.chaos_max_hit) if float(stats.chaos_max_hit or 0.0) > 1.0 else min(phys_mh, ele_mh)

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
        cc_duration_s, cc_rate_per_s = 5.0, 0.065
    elif has_freeze:
        cc_duration_s, cc_rate_per_s = 4.0, (0.085 if stats.freeze_chance >= 30.0 else 0.065)
    elif has_heavy_stun:
        cc_duration_s, cc_rate_per_s = 2.0, 0.060
    else:
        cc_duration_s, cc_rate_per_s = 0.0, 0.0

    ghost_interval, ghost_cap, ghost_timer_runs_at_cap = sim._ghost_dance_params(has_ghost_dance, stats)
    native_out = sim_native.boss_trial_loop_c(
        runs=runs,
        seed=seed,
        boss=boss,
        script=script,
        stats=stats,
        extra_portals=extra_portals,
        stop_on_death=stop_on_death,
        damage_required=damage_required,
        dt=dt,
        max_life=max_life,
        max_es=max_es,
        es_cap=es_cap,
        max_mana=max_mana,
        pool=pool,
        chaos_pool=chaos_pool,
        mom_frac=mom_frac,
        gc=gc,
        phys_mh=phys_mh,
        ele_mh=ele_mh,
        chaos_mh=chaos_mh,
        armour_ele_pct=armour_ele_pct,
        min_ele_res=min_ele_res,
        recent_hit=recent_hit,
        block_p=block_p,
        spell_block_p=spell_block_p,
        dmg_taken_on_block=dmg_taken_on_block,
        deflect_mult=deflect_mult,
        kite_avoid_p=kite_avoid_p,
        slam_dodge_p=slam_dodge_p,
        dodge_pause_s=dodge_pause_s,
        blink_cooldown=blink_cd,
        boss_interval_mult=boss_interval_mult,
        enfeeble_boss_dmg_mult=enfeeble_boss_dmg_mult,
        arena_dot_eff_ps=arena_dot_eff_ps,
        arena_tick=arena_tick,
        rec_m=rec_m,
        es_delay_cfg=es_delay_cfg,
        es_recharge_ps=es_recharge_ps,
        life_recharge_ps=life_recharge_ps,
        mana_gain=mana_gain,
        upkeep=upkeep,
        mana_needed=mana_needed,
        raw_skill_cost=raw_skill_cost,
        mana_flask_at=mana_flask_at,
        life_flask_at=life_flask_at,
        life_flask_total=life_flask_total,
        mana_flask_total=mana_flask_total,
        life_flask_rate=life_flask_rate,
        mana_flask_rate=mana_flask_rate,
        lf=lf,
        mf=mf,
        life_regen_tick=life_regen_tick,
        es_regen_tick=es_regen_tick,
        es_leech_tick=es_leech_tick,
        life_gain_tick=life_gain_tick,
        leech_tick=leech_tick,
        can_overleech=can_overleech,
        life_remnant_gain=life_remnant_gain,
        life_spend_ps=life_spend_ps,
        es_sacrifice_ps=es_sacrifice_ps,
        es_loss_ps=es_loss_ps,
        es_cost_drain_ps=es_cost_drain_ps,
        pays_es=pays_es,
        es_pause=es_pause,
        life_flask_instant_amt=life_flask_instant_amt,
        conv_early_end_resumes_cd=conv_early_end_resumes_cd,
        self_ignite_dps=self_ignite_dps,
        max_infernal_flame=max_infernal_flame,
        conv=conv,
        base_uptime=base_uptime,
        damage_tick=damage_tick,
        ailment_tick=ailment_tick,
        flows=flows,
        cc_duration_s=cc_duration_s,
        cc_rate_per_s=cc_rate_per_s,
        stagger_delay_s=stagger_delay_s,
        stagger_echo_ratio=stagger_echo_ratio,
        stagger_is_dot=stagger_is_dot,
        chaos_immune=chaos_immune,
        normal_chaos_es=normal_chaos_es,
        eternal_life=eternal_life,
        blood_magic=blood_magic,
        has_infernal_flame=has_infernal_flame,
        has_ghost_dance=has_ghost_dance,
        has_time_of_need=has_time_of_need,
        has_alchemist_boon=has_alchemist_boon,
        has_blink=has_blink,
        is_passive_dmg=is_passive_dmg,
        opening_shrouds=sim._opening_shrouds(has_ghost_dance, initial_state, cap=ghost_cap),
        ghost_shroud_interval=ghost_interval,
        ghost_shroud_cap=ghost_cap,
        ghost_timer_runs_at_cap=ghost_timer_runs_at_cap,
        reset_ghost_shrouds=sim._opening_shrouds(has_ghost_dance, None, cap=ghost_cap),
        initial_state=initial_state,
        uses=uses,
        clips=clips,
        burn=burn,
        remnant_rule=remnant_rule,
    )
    assert native_out is not None
    (
        kills, first_attempt_kills, survivals, one_shot_deaths, attrition_deaths,
        total_kill_ttk, total_elapsed_all, elapsed_combat, total_realized_dps,
        total_mana_uptime, total_dmg_progress, completed_runs,
    ) = native_out

    denom = max(1, completed_runs)
    kill_rate = kills / denom
    first_attempt_rate = first_attempt_kills / denom
    survival_rate = survivals / denom
    deathless_rate = first_attempt_rate
    kill_ttk = (total_kill_ttk / kills) if kills > 0 else boss.timeout_seconds
    kills_per_hour = (kills / (total_elapsed_all / 3600.0)) if total_elapsed_all > 0.0 else 0.0
    realized_dps = total_realized_dps / denom
    mana_uptime = total_mana_uptime / denom
    avg_progress = total_dmg_progress / denom

    ttk_decay = (28.0 if ps == "softcore" else 42.0) * (damage_required / sim.LADDER_REFERENCE_DAMAGE if script else 1.0)
    speed_component = 42.0 * math.exp(-kill_ttk / ttk_decay) * (0.15 + 0.85 * kill_rate)
    progress_component = 16.0 * avg_progress
    if ps == "hardcore":
        reliability_component = 12.0 * kill_rate + 24.0 * survival_rate * (0.2 + 0.8 * avg_progress)
    else:
        reliability_component = 20.0 * kill_rate + 14.0 * first_attempt_rate * (0.2 + 0.8 * avg_progress)
    sustain_component = 8.0 * mana_uptime * (0.2 + 0.8 * avg_progress)
    boss_score = round(min(100.0, speed_component + progress_component + reliability_component + sustain_component), 2)

    return sim.BossSimReport(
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


@sim._snapshot_constants
def _run_map_native_mirror(
    stats: BuildStats,
    main_gem: GemInfo | None = None,
    profile: sim.MapProfile | str = "waystone_t15_juiced",
    runs: int = 8,
    seed: int = 4242,
    boss_stats: BuildStats | None = None,
    combo_rotation_mult: float = 1.0,
    clear_gem: GemInfo | None = None,
    playstyle: str = "softcore",
    *,
    rare_stats: BuildStats | None = None,
    scenario: sim.MapScenario | None = None,
    map_plan: dict[str, Any] | None = None,
    stop_on_death: bool = False,
    _convalescence_probe: sim.ConvalescenceProbe | None = None,
) -> sim.MapSimReport:
    """Exact mirror of `sim.simulate_map_run` calling `prepare_map_run_native` + `run_map_packs_and_rares_c`."""
    ps = normalize_playstyle(playstyle)
    mp = sim.MAP_PROFILES[profile] if isinstance(profile, str) else profile
    device = map_plan["effects"] if map_plan else None
    if map_plan:
        mp, scenario = sim._device_profile(map_plan, scenario or sim.MapScenario("device", "T15", 1, "MapHeadland"))
    pack_gem = clear_gem if clear_gem is not None else main_gem
    selected_pack_mode = "partner" if (clear_gem is not None and main_gem is not None and clear_gem.name != main_gem.name) else "main"
    selected_pack_skill = pack_gem.name if pack_gem is not None else ""

    sc_density = float(scenario.pack_density_mult) if scenario is not None else 1.0
    sc_range_comp = float(scenario.range_compression) if scenario is not None else 1.0
    sc_mspd = float(scenario.monster_speed_mult) if scenario is not None else 1.0
    sc_mdmg = float(scenario.monster_dmg_mult) if scenario is not None else 1.0
    sc_rare_hp = float(scenario.rare_hp_mult) if scenario is not None else 1.0
    sc_rec = float(scenario.recovery_mult) if scenario is not None else 1.0
    sc_extra_res = float(scenario.extra_ele_res) if scenario is not None else 0.0
    sc_shock_p = float(scenario.shock_ground_p) if scenario is not None else 0.04
    sc_ambush_p = float(scenario.ambush_p) if scenario is not None else 0.06
    sc_ground_p = float(scenario.ground_hazard_p) if scenario is not None else 0.12

    buffs_low = delivery_buffs(stats)
    has_ghost_dance = "ghost dance" in buffs_low
    conv = _convalescence_probe
    if conv is not None and not conv.available(stats):
        conv = None
    has_blink = ("blink" in buffs_low) and float(getattr(stats, "blink_cooldown", 0.0) or 0.0) > 0.0
    has_time_of_need = "time of need" in buffs_low

    gc = sim._constants()
    base_move_speed = max(1.0, float(gc.get("baseMoveSpeed", 3.7)))
    base_deflect_eff = float(gc.get("baseDeflectEffect", 40.0))
    max_deflect_eff = float(gc.get("maxDeflectEffect", 100.0))
    base_es_delay = float(gc.get("baseEsRechargeDelay", 4.0))
    map_acc = sim._monster_accuracy(mp.boss_profile.enemy_level, mp.boss_profile.enemy_accuracy)

    def _resistance_multiplier(st: BuildStats) -> float:
        if device:
            ele = st.fire_dps + st.cold_dps + st.lightning_dps
            total = max(1.0, st.physical_dps + ele + st.chaos_dps)
            output = 1 - (ele * sc_extra_res / 70 + st.physical_dps * 0.25 * device["armour"]) / total
            output /= 1 + device["shield"] * (1 - st.chaos_dps / total)
            if pack_gem and "attack" in {t.lower() for t in pack_gem.tags}:
                output *= 1 - 0.15 * device["evasion"]
            if st.skill_cooldown > 0:
                output *= min(1.0, device["cooldown"] / max(0.001, st.speed * st.skill_cooldown))
            crit = min(1.0, st.crit_chance / 100)
            bonus = max(0.0, st.crit_multiplier - 1) * crit
            output *= 1 - device["critDefence"] * bonus / (1 + bonus)
            return max(0.1, output * (1 - 0.1 * device["enfeeble"]) * (1 - 0.08 * device["slow"]))
        if sc_extra_res <= 0.0:
            return 1.0
        ele = st.fire_dps + st.cold_dps + st.lightning_dps
        total = st.physical_dps + ele + st.chaos_dps
        if total <= 1.0:
            return 1.0
        juiced_m = max(0.25, 1.0 - (30.0 + sc_extra_res) / 100.0)
        return max(0.25, 1.0 - ele / total * (1.0 - juiced_m / 0.70))

    ele_res_dps_mult = _resistance_multiplier(stats)
    coverage = sim._skill_coverage_factor(pack_gem, aoe_mod=stats.area_of_effect_mod, stats=stats)
    move_mps = max(2.0, base_move_speed * max(0.6, stats.move_speed_mod))
    p_name_low = pack_gem.name.strip().lower() if pack_gem is not None else ""
    from poe2_engine.official_credit import allowed
    is_teleport_strike = p_name_low in ("flicker strike", "eviscerate")
    teleport_travel_credited = is_teleport_strike and allowed("teleport_strike_map_travel", "travel")
    if pack_gem and "travel" in pack_gem.tags:
        move_mps *= 1.12
    if has_blink:
        _blink_mult = sim._blink_map_move_speed_mult(stats, base_move_speed=base_move_speed)
        if _blink_mult > 1.0 and sim._blink_credit("map_move_speed", _blink_mult):
            move_mps *= _blink_mult

    ptags_move = set(pack_gem.tags) if pack_gem is not None else set()
    is_ranged_clear = bool(ptags_move & {"projectile", "chaining", "minion", "totem"}) or (
        "spell" in ptags_move and "area" in ptags_move and "melee" not in ptags_move
    )
    is_pure_melee = (
        "melee" in ptags_move and not (ptags_move & {"projectile", "travel", "slam"})
        and "area" not in ptags_move and not teleport_travel_credited
    )
    if is_teleport_strike:
        engage_dist_mult = (0.92 if p_name_low == "eviscerate" else 0.85) if teleport_travel_credited else 1.04
    elif is_ranged_clear:
        engage_dist_mult = 0.78 if coverage >= 7.5 else 0.85
    elif is_pure_melee:
        engage_dist_mult = 1.04
    else:
        engage_dist_mult = 1.0
    eff_pack_dist = mp.distance_between_packs * engage_dist_mult

    max_life = sim._effective_max_life(stats)
    max_es = max(0.0, stats.energy_shield)
    mom_frac = min(1.0, max(0.0, float(getattr(stats, "mind_over_matter_pct", 0.0) or 0.0) / 100.0))
    unreserved_mana = max(0.0, float(getattr(stats, "mana_unreserved", 0.0) or 0.0))
    max_mana = unreserved_mana
    pool = max_life + max_es + (max_mana * mom_frac)
    chaos_pool = sim._chaos_hit_pool(stats, pool)
    normal_chaos_es = getattr(stats, "chaos_not_double_es_damage", False)
    evade_p = sim._evasion_avoid_prob(stats.evasion, enemy_accuracy=map_acc, pob_evade_chance=stats.evade_chance)
    if device:
        evade_p /= 1 + device["accuracy"] * (1 - evade_p)
        move_mps *= 1 - 0.1 * device["slow"] - 0.2 * device["chill"]
    block_p, spell_block_p, dmg_taken_on_block = sim._effective_block_probs(stats)
    deflect_p = sim._additional_deflect_chance(stats)
    recent_hit = sim._HitRecently(stats, evade_p, deflect_p)
    deflect_eff = float(stats.deflect_effect) if float(getattr(stats, "deflect_effect", 0.0) or 0.0) > 0.0 else base_deflect_eff
    deflect_mult = max(0.0, 1.0 - max(0.0, min(max_deflect_eff, deflect_eff)) / 100.0)
    armour_ele_pct = max(0.0, float(getattr(stats, "armour_applies_to_ele_pct", 0.0) or 0.0))
    min_ele_res = min(stats.fire_res, stats.cold_res, stats.lightning_res)
    chaos_immune = bool(getattr(stats, "chaos_immune", False))
    remnants_ps = sim._life_remnants_picked_up(stats)
    eternal_life = bool(getattr(stats, "eternal_life", False))
    eternal_youth = bool(
        getattr(stats, "eternal_youth", False)
        or (getattr(stats, "es_recharge_applies_to_life", False) and not getattr(stats, "es_recharge_applies_to_es", True))
    )
    lf = sim._recovery_flask(stats, "life")
    mf = sim._recovery_flask(stats, "mana")
    life_flask_total = lf.amount * (0.5 if eternal_youth else 1.0)
    mana_flask_total = mf.amount
    blood_magic = bool(getattr(stats, "blood_magic", False))
    has_infernal_flame = bool(getattr(stats, "has_infernal_flame", False))
    es_delay_cfg = max(0.5, min(10.0, stats.es_recharge_delay if stats.es_recharge_delay > 0 else base_es_delay))
    es_recharge_map_ps = max(0.0, stats.es_recharge_rate) if getattr(stats, "es_recharge_applies_to_es", True) else 0.0
    life_recharge_map_ps = max(0.0, getattr(stats, "life_recharge", 0.0)) if getattr(stats, "es_recharge_applies_to_life", False) else 0.0
    es_cap = max_es
    meta_dps_mult = honest_meta_dps_multiplier(pack_gem, stats)
    phys_mh = max(1.0, stats.phys_max_hit)
    ele_mh = max(1.0, stats.min_ele_max_hit)
    chaos_mh = float(stats.chaos_max_hit) if float(stats.chaos_max_hit or 0.0) > 1.0 else min(phys_mh, ele_mh)

    from poe2_engine.rotation_optimizer import overlap_gain, shotgun_overlap_factor as _sg_ov_pack, timed_release_factor
    sg_pack = overlap_gain(stats, _sg_ov_pack(
        stats.projectile_count,
        can_shotgun=bool(not getattr(stats, "projectiles_not_fired", False) and (getattr(stats, "can_shotgun", False) or stats.skill_flags.get("merging"))),
        projectiles_not_fired=bool(getattr(stats, "projectiles_not_fired", False)),
        spread_std_dev=float(getattr(stats, "spread_std_dev", 0.0) or 0.0),
        target="pack",
        main_gem=pack_gem,
    )) * timed_release_factor(pack_gem, stats, "pack")
    pack_rot = 1.0 if clear_gem is not None else max(0.45, min(1.0, max(float(combo_rotation_mult), 0.65 if getattr(stats, "consumes_freeze", False) else 0.0)))
    sk_up_pack = sim._skill_pack_uptime_factor(pack_gem, stats)
    if pack_gem is not None and "payoff" in set(pack_gem.tags) and sk_up_pack == 0.72 and not getattr(stats, "projectiles_not_fired", False):
        sk_up_pack = 1.0
    eff_dps = max(1.0, stats.effective_dps * sg_pack * meta_dps_mult * sk_up_pack * pack_rot)
    if stats.skill_flags.get("paid_contact_cycle"):
        eff_dps = max(1.0, stats.effective_dps * meta_dps_mult)

    _off_curses_map = {"despair", "elemental weakness", "vulnerability", "flammability", "conductivity", "hypothermia"}
    has_blasphemy_map = "blasphemy" in buffs_low and not getattr(stats, "cannot_apply_curses", False)
    has_hoc_map = "hand of chayula" in buffs_low and not getattr(stats, "cannot_apply_curses", False)
    has_off_curse_map = bool(buffs_low & _off_curses_map) and not getattr(stats, "cannot_apply_curses", False)
    pack_curse_factor = sim._pack_curse_factor(stats, buffs_low)
    map_curse_up = 0.0 if getattr(stats, "cannot_apply_curses", False) else (1.0 if has_blasphemy_map else (0.75 if has_hoc_map else 0.30))
    if device:
        map_curse_up *= 1 - device["curseLoss"]
    pack_inc_dmg_mult = 1.0
    rare_inc_dmg_mult = 1.0
    if "temporal chains" in buffs_low and map_curse_up > 0.0 and allowed("temporal_chains_slow", "share_packs"):
        pack_inc_dmg_mult *= (1.0 - 0.22 * map_curse_up)
        rare_inc_dmg_mult *= (1.0 - 0.16 * map_curse_up)
    if "enfeeble" in buffs_low and map_curse_up > 0.0:
        pack_inc_dmg_mult *= (1.0 - 0.21 * map_curse_up)
        rare_inc_dmg_mult *= (1.0 - 0.18 * map_curse_up)
    pack_min_clear_s = sim._first_clear_seconds(pack_gem, stats, coverage, None, 0.0, selected_pack_mode)
    if clear_gem is None:
        pack_min_clear_s = max(pack_min_clear_s, sim._cooldown_clear_seconds(pack_gem, stats, eff_pack_dist / max(1.0, move_mps)))
    exp_prof = sim._compute_exposure_profile(stats, pack_gem, coverage)
    use_setup_s = stats.use_setup_seconds
    first_hit_s = exp_prof["first_hit_s"] + use_setup_s
    init_cov_frac = exp_prof["init_cov_frac"]
    cc_pack_frac = exp_prof["cc_pack_frac"]
    if device:
        cc_pack_frac /= 1 + max(device["threshold"], device["stunThreshold"])
        if has_off_curse_map:
            pack_curse_factor *= 1 - 0.15 * device["curseLoss"]
    eff_range_buf = exp_prof["range_buffer_s"] * sc_range_comp / sc_mspd

    eff_dps = max(1.0, eff_dps * ele_res_dps_mult)
    chaos_res_frac = min(0.90, max(-0.60, float(stats.chaos_res) / 100.0))
    ele_res_mult = max(0.10, 1.0 - min(90.0, min_ele_res) / 100.0)
    chaos_res_mult = 0.0 if chaos_immune else max(0.10, 1.0 - chaos_res_frac)
    mana_drain_ps_map = 0.0 if (blood_magic or has_infernal_flame) else stats.effective_mana_drain_per_sec(max(0.2, stats.speed), every_use=True)
    fallback = eff_dps
    if rare_stats and (main_gem is None or (clear_gem and clear_gem.name != main_gem.name)):
        from poe2_engine.rotation_optimizer import rare_rotation_stats
        single = rare_rotation_stats(stats, pack_gem, pack_rot)
        fallback = max(1.0, single.effective_dps * _resistance_multiplier(single))
        if rare_stats.effective_dps * _resistance_multiplier(rare_stats) <= fallback:
            rare_stats = None
    rare_source = rare_stats or stats
    rare_dps = max(1.0, rare_stats.effective_dps * _resistance_multiplier(rare_stats)) if rare_stats else fallback
    rare_drain = 0.0 if (rare_source.blood_magic or rare_source.has_infernal_flame) else rare_source.effective_mana_drain_per_sec(max(0.2, rare_source.speed))
    rare_income = sum(max(0.0, v) for v in (rare_source.mana_regen, rare_source.mana_leech_rate, rare_source.mana_on_hit_rate))
    rare_gem = main_gem if rare_stats else pack_gem
    rare_exposure = sim._compute_exposure_profile(rare_source, rare_gem, coverage) if rare_stats else exp_prof
    rare_range_buffer = rare_exposure["range_buffer_s"] * sc_range_comp
    rare_first_hit = rare_exposure["first_hit_s"]
    cc_rare_frac = rare_exposure["cc_rare_frac"]
    rare_dodge, rare_pause = sim._build_telegraph_dodge_profile(rare_source, rare_gem)
    eff_num_packs = max(10, int(round(mp.num_packs * sc_density)))
    pack_upfront, pack_life_drain = sim._life_payment(stats, every_use=True)
    _p_spd = max(0.2, stats.speed)
    pack_sacrifice = stats.es_sacrifice_per_sec(_p_spd)
    _p_es_loss = stats.es_loss_per_sec(_p_spd) if hasattr(stats, "es_loss_per_sec") else 0.0
    pack_es_drain = stats.effective_es_drain_per_sec(_p_spd, every_use=True) + pack_sacrifice + _p_es_loss
    pack_pays_es = stats.es_cost > 0 or stats.es_per_second_cost > 0
    rare_upfront, rare_life_drain = sim._life_payment(rare_source)
    _r_spd = max(0.2, rare_source.speed)
    rare_sacrifice = rare_source.es_sacrifice_per_sec(_r_spd)
    rare_es_sac_thresh = max_es * float(getattr(rare_source, "es_sacrifice_pct_on_cast", 0.0) or 0.0) / 100.0
    rare_es_sac_div = 1.0 + float(getattr(rare_source, "es_sacrifice_more", 0.0) or 0.0) / 100.0
    _r_es_loss = rare_source.es_loss_per_sec(_r_spd) if hasattr(rare_source, "es_loss_per_sec") else 0.0
    rare_es_drain = rare_source.effective_es_drain_per_sec(_r_spd) + rare_sacrifice + _r_es_loss
    from poe2_engine.official_credit import allowed as _oc_allowed
    conv_early_end_resumes_cd_map = bool(
        conv is not None
        and _oc_allowed("convalescence_recharge_end", "cooldown_after_early_end", actor="Convalescence", source="sim")
    )
    flask_carry_fractions_map = bool(
        _oc_allowed("recovery_flask_charge_income", "fractions_and_reduced_gain", actor="Flask", action="kill_charges", source="sim")
    )

    flask_mult = device["flask"] if device else 1.0
    flask_gain = flask_mult * (0.85 * sim.FLASK_CHARGES["normal"] + 0.15 * sim.FLASK_CHARGES["magic"])
    boss_profile = mp.boss_profile
    boss_damage = sc_mdmg
    next_contact: dict[tuple[float, float], float] | None = None
    pressure_mult, crit_chance, crit_mult, break_armour = 1.0, 0.0, 1.0, 0.0
    ele_amp, ele_extra, phys_extra, chaos_extra = 1.0, 0.0, 0.0, 0.0
    if device:
        extra = device["extra"]
        ele_loss = device["penetration"] + device["maxLoss"] * (min_ele_res >= 75) + 5 * device["weakness"]
        ele_amp = 1 + ele_loss / max(10.0, 100 - min_ele_res)
        add_ele = sum(extra[k] for k in ("Fire", "Cold", "Lightning"))
        add_chaos = extra["Chaos"]
        bp = boss_profile
        def channels(phys, ele, chaos):
            raw = phys + ele + chaos
            return ((ele + raw * add_ele) * ele_amp, chaos + raw * add_chaos)
        eh, ch = channels(bp.base_phys_hit, bp.base_ele_hit, bp.base_chaos_hit)
        esl, csl = channels(bp.slam_phys, bp.slam_ele, bp.slam_chaos)
        boss_profile = replace(bp, hp=bp.hp / _resistance_multiplier(boss_stats or stats),
                               base_ele_hit=eh, base_chaos_hit=ch, slam_ele=esl, slam_chaos=csl)
        boss_damage *= 1 + device["critChance"] * device["critBonus"]
        next_contact = {}
        for q in map_plan["packs"][1:]:
            key = (q["gap"], q["lateral"])
            if key not in next_contact:
                next_contact[key] = sim._next_pack_fraction(None, *key) * sc_range_comp
        pressure_mult = 1 + 0.06 * device["stun"] + 0.05 * device["ailments"]
        crit_chance = device["critChance"]
        crit_mult = 1 + device["critBonus"]
        break_armour = device["armourBreak"] * stats.armour
        ele_extra = add_ele * ele_res_mult * ele_amp
        phys_extra = ele_extra + 0.12 * device["bleed"]
        chaos_extra = add_chaos + 0.18 * device["poison"]

    life_only = max_es == 0.0 and mom_frac == 0.0 and not chaos_immune
    mana_charge_loss = mf.gain * flask_gain < 0.0
    life_charge_loss = lf.gain * flask_gain < 0.0
    travel_scale = 13 * move_mps
    neutralize_rate = (1.0 - init_cov_frac) * 0.45
    single_mob_raw = mp.pack_hit * pack_inc_dmg_mult * sc_mdmg
    pack_base_dps = eff_dps * pack_curse_factor
    pack_use_s = sim._use_seconds(pack_gem, stats, sk_up_pack * pack_rot)
    pack_use_hit = pack_base_dps * pack_use_s
    pack_burn = sim._map_burn(clear_gem or main_gem, stats, boss_stats)
    pack_runs, pack_crits = sim._only_runs(stats), sim._crits(pack_gem, stats, sg_pack)
    pack_fresh = sim._fresh_burn(stats, sg_pack) if pack_use_s and pack_burn is None else None
    fresh_hit = pack_use_hit * pack_fresh[0] if pack_fresh else 0.0
    fresh_burns = [pack_base_dps / (sk_up_pack * pack_rot) * share for share in pack_fresh[1]] if pack_fresh else None
    rare_burn = sim._map_burn(main_gem if rare_stats else clear_gem or main_gem, boss_stats, stats)
    rare_use_s = sim._use_seconds(rare_gem, rare_source, 1.0) if rare_burn is None else 0.0
    rare_fresh, rare_crits = (sim._fresh_burn(rare_source, 1.0) if rare_use_s else None), sim._crits(rare_gem, rare_source)
    uses_mana = max_mana > 0.0 and not blood_magic and not has_infernal_flame
    mana_regen = max(0.0, stats.mana_regen)
    mana_kill = max(0.0, stats.mana_on_kill)
    pack_mana_income = mana_regen + max(0.0, stats.mana_leech_rate) + max(0.0, stats.mana_on_hit_rate)
    passive_life_regen = 0.0 if stats.no_life_flask_recovery else max(0.0, stats.life_regen)
    life_kill = 0.0 if stats.no_life_flask_recovery else max(0.0, stats.life_on_kill)
    es_regen = max(0.0, stats.es_regen)
    es_leech = max(0.0, stats.es_leech_rate)
    es_kill = max(0.0, stats.es_on_kill)
    rare_life_income = max(0.0, rare_source.life_leech_rate) + max(0.0, rare_source.life_on_hit_rate)
    rare_es_leech = max(0.0, rare_source.es_leech_rate)
    rare_mana_regen = max(0.0, rare_source.mana_regen)
    pack_leech, rare_leech = sim._RunningLeech(stats, pack_use_s), sim._RunningLeech(rare_source, rare_use_s)
    stagger_pct = max(0.0, min(75.0, stats.stagger_delay_pct))
    init_portals = map_plan["revives"] if (map_plan and ps == "softcore") else (1 if ps == "softcore" else 0)

    prepared = sim_native.prepare_map_run_native(
        p_name_low=p_name_low,
        mp=mp,
        eff_num_packs=eff_num_packs,
        map_plan=map_plan,
        next_contact=next_contact,
        device=device,
        init_portals_left=init_portals,
        init_ghost_shrouds=sim._opening_shrouds(has_ghost_dance),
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
        pool=pool,
        chaos_pool=chaos_pool,
        mom_frac=mom_frac,
        gc=gc,
        phys_mh=phys_mh,
        ele_mh=ele_mh,
        chaos_mh=chaos_mh,
        armour_ele_pct=armour_ele_pct,
        min_ele_res=min_ele_res,
        recent_hit=recent_hit,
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
        stagger_pct=stagger_pct,
        life_only=life_only,
        chaos_immune=chaos_immune,
        normal_chaos_es=normal_chaos_es,
        eternal_life=eternal_life,
        has_ghost_dance=has_ghost_dance,
        has_time_of_need=has_time_of_need,
    )
    assert prepared is not None
    rng_c = sim_native.seed_mt_state(seed)
    b_stats_eff = boss_stats or stats
    b_prep = sim._PreparedBossSetup(
        b_stats_eff, main_gem, combo_rotation_mult, ps, False,
        "competent", conv, None, None,
    )
    b_script = ash.script(boss_profile.script)
    b_dmg_req = boss_profile.hp if b_script is None else ash.damage_to_kill() if boss_profile.script == "ash" else b_script.damage_to_kill()
    b_acc = sim._monster_accuracy(boss_profile.enemy_level, boss_profile.enemy_accuracy)
    b_open_shrouds = sim._opening_shrouds(b_prep.has_ghost_dance)
    b_native_prep = sim_native.prepare_boss_from_prepared(
        b_prep, boss_profile, b_script, b_dmg_req,
        rec_m=max(0.10, float(sc_rec)), dmg_m=max(0.25, float(boss_damage)), mspd_m=max(0.50, float(sc_mspd)),
        boss_acc=b_acc, gc=gc, opening_shrouds_default=b_open_shrouds, clips=sim._ClipClock.of(b_stats_eff),
        conv_early_end_resumes_cd=conv_early_end_resumes_cd_map,
    )

    completions = 0
    survivals = 0
    total_time = 0.0
    total_pack_time = 0.0
    total_travel_time = 0.0
    total_boss_time = 0.0
    completed_runs = 0
    total_mana_starved = 0
    total_raw_elapsed = 0.0
    first_failures = dict.fromkeys(("pack", "ground", "rare", "boss_death", "boss_timeout"), 0)

    for run_idx in range(runs):
        completed_runs += 1
        mr = sim_native.run_map_packs_and_rares_c(prepared, rng_c)
        assert mr is not None
        total_mana_starved += int(mr.mana_starved_contacts)
        if mr.first_failure_code:
            first_failures[sim_native.MAP_FAILURE_CAUSES[int(mr.first_failure_code)]] += 1
        travel_t = float(mr.travel_t)
        pack_t = float(mr.pack_t)
        portal_penalty_t = float(mr.portal_penalty_t)
        dead = bool(mr.dead)
        had_death = bool(mr.had_death)

        boss_t = 0.0
        if not dead:
            carried_state = {
                "life": float(mr.life),
                "es": float(mr.es),
                "mana": float(mr.mana),
                "life_flask_charges": float(mr.life_flask_charges),
                "mana_flask_charges": float(mr.mana_flask_charges),
                "es_recharge_delay": float(mr.es_recharge_delay),
                "ghost_shrouds": float(mr.ghost_shrouds),
                "conv_cd": float(mr.conv_cd_map),
                "ghost_shroud_timer": float(mr.ghost_shroud_timer),
                "ghost_regen_timer": float(mr.ghost_regen_timer),
                "conv_uninterruptible": float(mr.conv_active),
                "ton_timer": float(mr.ton_timer_map),
            }
            if b_native_prep is not None:
                b_out = sim_native.run_prepared_boss_c(
                    b_native_prep, runs=1, seed=seed + run_idx * 31,
                    extra_portals=max(0, int(mr.map_portals_left)),
                    initial_state=carried_state,
                )
                assert b_out is not None
                b_kills, _, b_surv, b_1s, b_att, _, _, boss_t, _, _, _, b_done = b_out
                b_kill_rate = round(b_kills / max(1, b_done), 3)
                b_surv_rate = round(b_surv / max(1, b_done), 3)
                boss_died = (b_1s + b_att) > 0 or b_surv_rate < 1.0
            else:
                b_rep = sim.simulate_boss_encounter(
                    b_stats_eff, boss_profile, runs=1, seed=seed + run_idx * 31,
                    main_gem=main_gem, combo_rotation_mult=combo_rotation_mult,
                    playstyle=ps, initial_state=carried_state,
                    _convalescence_probe=conv, extra_portals_override=int(mr.map_portals_left),
                    recovery_mult=sc_rec, damage_mult=boss_damage, monster_speed_mult=sc_mspd,
                    _prepared=b_prep,
                )
                boss_t = b_rep.elapsed_combat_seconds
                b_kill_rate = b_rep.kill_rate
                boss_died = (b_rep.one_shot_deaths + b_rep.attrition_deaths) > 0 or b_rep.survival_rate < 1.0
            if not had_death:
                if boss_died:
                    first_failures["boss_death"] += 1
                elif not b_kill_rate:
                    first_failures["boss_timeout"] += 1
            if boss_died:
                had_death = True
                dead = True
            if b_kill_rate > 0.0:
                completions += 1

        if not dead and not had_death:
            survivals += 1
        raw_run_elapsed = travel_t + pack_t + boss_t + portal_penalty_t
        total_raw_elapsed += raw_run_elapsed
        if dead:
            boss_t += mp.boss_profile.timeout_seconds
        run_total = travel_t + pack_t + boss_t + portal_penalty_t
        total_time += run_total
        total_pack_time += pack_t
        total_travel_time += travel_t
        total_boss_time += boss_t
        if stop_on_death and had_death:
            break

    denom = max(1, completed_runs)
    avg_clear = total_time / denom
    completion_rate = completions / denom
    deathless_rate = survivals / denom
    maps_per_hour = (3600.0 / max(30.0, avg_clear)) * (0.25 + 0.75 * completion_rate)
    raw_completed_mph = (completions / (total_raw_elapsed / 3600.0)) if total_raw_elapsed > 0.0 else 0.0
    xp_eff = sim._lv95_xp_efficiency(deathless_rate)
    speed_score = min(65.0, 2.2 * min(22.0, maps_per_hour) + 1.1 * max(0.0, maps_per_hour - 22.0))
    reliability_score = (10.0 * completion_rate + 25.0 * deathless_rate) if ps == "hardcore" else (
        13.0 * completion_rate + 14.0 * deathless_rate + 8.0 * xp_eff
    )
    map_score = round(min(100.0, speed_score + reliability_score), 2)

    return sim.MapSimReport(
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


# =========================================================================
# 1. Exact MT19937 Parity Tests
# =========================================================================

@pytest.mark.parametrize("seed", [0, 1, 42, 1337, -987654321, (1 << 40) + 12345, "uses-1337"])
def test_mt19937_exact_100k_random_and_uniform_parity(seed: Any) -> None:
    assert sim_native.is_available(), f"Native DLL failed to load: {sim_native._LOAD_ERROR}"

    py_rng = random.Random(seed)
    c_rng = sim_native.MT19937Native(seed)

    # 100,000 consecutive random() draws
    c_vals = c_rng.fill_random(100_000)
    py_vals = [py_rng.random() for _ in range(100_000)]
    assert c_vals == py_vals

    # 100,000 consecutive uniform(a, b) draws
    c_unif = c_rng.fill_uniform(0.85, 1.15, 100_000)
    py_unif = [py_rng.uniform(0.85, 1.15) for _ in range(100_000)]
    assert c_unif == py_unif


def test_mt19937_exact_randrange_and_state_roundtrip() -> None:
    assert sim_native.is_available()
    py_rng = random.Random(2026)
    c_rng = sim_native.MT19937Native(2026)

    # Test randrange(n) including n=1 (critical CPython getrandbits(1) rejection edge case)
    for bound in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 12, 17, 64, 100):
        c_out = c_rng.fill_randbelow(bound, 500)
        py_out = [py_rng.randrange(bound) for _ in range(500)]
        assert c_out == py_out, f"randrange({bound}) mismatch"

    # State sync roundtrip: advance Python -> copy to C -> advance C -> copy back to Python -> continue Python
    ref_rng = random.Random(777)
    work_rng = random.Random(777)
    for _ in range(317):
        assert work_rng.random() == ref_rng.random()

    st_c = sim_native.py_rng_to_mt_state(work_rng)
    c_wrapper = sim_native.MT19937Native()
    c_wrapper.state = st_c
    for _ in range(1_500):
        assert c_wrapper.random() == ref_rng.random()

    sim_native.mt_state_to_py_rng(c_wrapper.state, work_rng)
    for _ in range(1_500):
        assert work_rng.random() == ref_rng.random()


def test_disable_env_var_and_fallback_sentinels(monkeypatch: pytest.MonkeyPatch) -> None:
    assert sim_native.is_available()
    monkeypatch.setenv("POE2_DISABLE_NATIVE_SIM", "1")
    assert not sim_native.is_available()
    assert sim_native.uses_to_kill_c(2.5, 0.3, 2.0, 1) is None
    assert sim_native.whole_uses_c(0.35, 0.5, 10000.0, 4000.0, 2.0) is None
    assert sim_native.hit_and_burn_c(0.35, 0.5, 10000.0, 4000.0, [2000.0] * 10, 4.0, 2.0) is None
    assert not sim_native.can_use_native_boss()
    assert not sim_native.can_use_native_map()

    monkeypatch.delenv("POE2_DISABLE_NATIVE_SIM")
    assert sim_native.is_available()
    # Unsupported dynamic callbacks return False cleanly
    dummy_burn = CompoundingBurn(10.0, 4.0, 500.0, 50.0, 0.05, 30.0, 0.5, mean=20.0)
    assert not sim_native.can_use_native_boss(burn=dummy_burn)
    assert not sim_native.can_use_native_boss(remnant_rule={"mana": 100, "period": 1000, "ailments": [(100, 4)]})
    assert not sim_native.can_use_native_map(p_name_low="ravenous swarm")


# =========================================================================
# 2. Kernel A: `_uses_to_kill`, `_whole_uses`, `_hit_and_burn` Parity
# =========================================================================

def test_kernel_a_hit_and_burn_exact_parity() -> None:
    assert sim_native.is_available()
    rng = random.Random(9001)

    # _uses_to_kill sweep (including rolls > 1 and hits > 67)
    for life in (0.01, 0.5, 1.0, 1.0001, 2.345, 7.89, 15.0, 24.999, 25.001, 40.0):
        for crit in (0.0, 0.05, 0.35, 0.72, 1.0):
            for bonus in (0.0, 1.5, 3.2):
                for rolls in (1, 2, 4):
                    py_v = sim._uses_to_kill(life, crit, bonus, rolls)
                    c_v = sim_native.uses_to_kill_c(life, crit, bonus, rolls)
                    assert c_v == py_v, f"uses_to_kill mismatch: {(life, crit, bonus, rolls)} py={py_v} c={c_v}"

    # _whole_uses sweep
    for runs_flag in (False, True):
        for _ in range(60):
            first = rng.uniform(0.18, 1.5)
            use = rng.uniform(0.12, 1.2)
            life = rng.uniform(0.0, 400_000.0) if rng.random() > 0.1 else 0.0
            hit = rng.uniform(5_000.0, 120_000.0)
            reaches = rng.uniform(0.5, 4.0)
            crit = (rng.uniform(0.0, 1.0), rng.uniform(0.0, 4.0), rng.choice((1, 2, 3, 5)))
            py_v = sim._whole_uses(first, use, life, hit, reaches, runs=runs_flag, crit=crit)
            c_v = sim_native.whole_uses_c(first, use, life, hit, reaches, runs=runs_flag, crit=crit)
            assert c_v == py_v

    # _hit_and_burn sweep including high uses*rolls > 67, zero hit, life<=0, fallback to _whole_uses
    for _ in range(150):
        first = rng.uniform(0.18, 1.2)
        use = rng.uniform(0.15, 1.1)
        life = 0.0 if rng.random() < 0.05 else rng.uniform(5_000.0, 1_500_000.0)
        hit = 0.0 if rng.random() < 0.1 else rng.uniform(2_000.0, 90_000.0)
        base_burn = rng.uniform(3_000.0, 60_000.0)
        burns = [base_burn * (1.0 + 0.08 * i) for i in range(40)]
        lasts = rng.uniform(1.0, 8.0)
        reaches = rng.uniform(0.8, 3.5)
        least = rng.uniform(0.0, 1.5)
        crit = (rng.uniform(0.0, 1.0), rng.uniform(0.5, 3.8), rng.choice((1, 2, 3, 4)))
        py_res = sim._hit_and_burn(first, use, life, hit, burns, lasts, reaches, least=least, crit=crit)
        c_res = sim_native.hit_and_burn_c(first, use, life, hit, burns, lasts, reaches, least=least, crit=crit)
        assert c_res == py_res, f"hit_and_burn mismatch: py={py_res} c={c_res}"


# =========================================================================
# 3. Kernel B: `boss_trial_loop_c` Bit-for-Bit Parity Across 25+ Scenarios
# =========================================================================

def _boss_scenarios() -> list[tuple[str, dict[str, Any]]]:
    bow_gem = _make_gem("Ice Shot", ("attack", "projectile", "cold"))
    slam_gem = _make_gem("Sunder", ("attack", "melee", "slam"))
    charge_gem = _make_gem("Flameblast", ("spell", "area", "channelling", "fire"))
    plasma_gem = _make_gem("Plasma Blast", ("attack", "projectile", "lightning"))
    minion_gem = _make_gem("Summon Spectre", ("spell", "minion"))
    conv_probe = sim.ConvalescenceProbe(
        mana_cost=80.0, cast_rate=2.0, duration=4.0, cooldown=12.0,
        legal_reservation=True, enabled_action=True,
    )
    arena_boss = replace(sim.BOSS_PROFILES["pinnacle_boss"], arena_dot_dps=420.0, scripted_post_phase_attack=True)

    return [
        ("01_life_armour_pinnacle", dict(
            stats=_make_stats(armour=18_000.0, armour_applies_to_ele_pct=40.0, block_chance=42.0, spell_block_chance=30.0),
            profile="pinnacle_boss", runs=20, seed=101, main_gem=slam_gem,
        )),
        ("02_ci_es_recharge", dict(
            stats=_make_stats(
                life=1.0, energy_shield=10_500.0, chaos_immune=True, chaos_max_hit=1e9,
                es_regen=180.0, es_leech_rate=240.0, es_recharge_rate=2400.0, es_recharge_delay=2.4,
                phys_max_hit=11_000.0, min_ele_max_hit=36_000.0,
            ),
            profile="pinnacle_boss", runs=20, seed=102, main_gem=bow_gem,
        )),
        ("03_mom_50_and_mana_flask", dict(
            stats=_make_stats(
                life=2400.0, mana=3500.0, mana_unreserved=3200.0, mind_over_matter_pct=50.0,
                mana_cost=45.0, mana_regen=140.0, mana_leech_rate=60.0,
                phys_max_hit=6200.0, min_ele_max_hit=19000.0,
            ),
            profile="pinnacle_boss", runs=20, seed=103, main_gem=bow_gem,
        )),
        ("04_evasion_deflect_hyrris_ire", dict(
            stats=_make_stats(
                life=2600.0, energy_shield=1400.0, evasion=26_000.0, evade_chance=76.0,
                deflect_chance=65.0, deflect_effect=48.0,
                evasion_after_hit=0.5, deflect_after_hit=28.0, damage_taken_after_hit=1.12,
                phys_max_hit=4200.0, min_ele_max_hit=15000.0,
            ),
            profile="pinnacle_boss", runs=25, seed=104, main_gem=bow_gem,
        )),
        ("05_ghost_dance_and_convalescence", dict(
            stats=_make_stats(
                life=1800.0, energy_shield=6500.0, evasion=18_000.0, evade_chance=66.0,
                es_recharge_rate=1800.0, es_recharge_delay=2.8, mana=1100.0, mana_unreserved=900.0,
                active_buffs=["Ghost Dance", "Convalescence"],
                phys_max_hit=8200.0, min_ele_max_hit=24000.0,
            ),
            profile="pinnacle_boss", runs=20, seed=105, main_gem=bow_gem,
            _convalescence_probe=conv_probe,
        )),
        ("06_stagger_delayed_echo", dict(
            stats=_make_stats(
                life=3400.0, energy_shield=1200.0, stagger_delay_pct=30.0, stagger_delay_seconds=3.0,
                stagger_is_dot=False, phys_max_hit=5600.0, min_ele_max_hit=16000.0,
            ),
            profile="pinnacle_boss", runs=20, seed=106, main_gem=slam_gem,
        )),
        ("07_stagger_delayed_dot", dict(
            stats=_make_stats(
                life=3400.0, energy_shield=1200.0, mind_over_matter_pct=25.0, mana_unreserved=1200.0,
                stagger_delay_pct=35.0, stagger_delay_seconds=4.0, stagger_is_dot=True,
                phys_max_hit=5600.0, min_ele_max_hit=16000.0,
            ),
            profile="pinnacle_boss", runs=20, seed=107, main_gem=slam_gem,
        )),
        ("08_ignite_use_clock", dict(
            stats=_make_stats(
                effective_dps=380_000.0, total_dot_dps=160_000.0, ailment_dps=160_000.0,
                first_ailment_dps=95_000.0, ailment_seconds=4.0, ignite_dps=160_000.0,
                ignite_chance=85.0, crit_chance=42.0, crit_multiplier=3.5, speed=1.6,
            ),
            profile="pinnacle_boss", runs=20, seed=108, main_gem=bow_gem,
        )),
        ("09_poison_multistack_use_clock", dict(
            stats=_make_stats(
                effective_dps=420_000.0, total_dot_dps=260_000.0, ailment_dps=260_000.0,
                first_ailment_dps=65_000.0, ailment_seconds=3.5, poison_dps=260_000.0,
                poison_chance=70.0, poison_stacks_max=8.0, poisons_per_use=2,
                crit_chance=28.0, crit_multiplier=2.8, speed=3.0,
            ),
            profile="pinnacle_boss", runs=20, seed=109, main_gem=bow_gem,
        )),
        ("10_charged_flameblast_use_clock", dict(
            stats=_make_stats(
                effective_dps=460_000.0, total_dot_dps=110_000.0, ailment_dps=110_000.0,
                first_ailment_dps=80_000.0, ailment_seconds=4.0, ignite_dps=110_000.0,
                speed=5.0, crit_chance=40.0, crit_multiplier=3.6,
            ),
            profile="pinnacle_boss", runs=20, seed=110, main_gem=charge_gem,
        )),
        ("11_charged_plasma_blast_full_reset", dict(
            stats=_make_stats(effective_dps=520_000.0, speed=0.9, release_speed=0.45, crit_chance=55.0),
            profile="pinnacle_boss", runs=20, seed=111, main_gem=plasma_gem,
        )),
        ("12_crossbow_clip_clock", dict(
            stats=_make_stats(
                effective_dps=480_000.0, bolt_count=6.0, firing_rate=4.2, reload_time=0.85,
                effective_reload_time=0.75, clip_bonus=0.35, clip_parts=[[4.0, 6.0], [8.0, 2.5]],
            ),
            profile="pinnacle_boss", runs=20, seed=112, main_gem=bow_gem,
        )),
        ("13_mana_starved_with_flask", dict(
            stats=_make_stats(
                effective_dps=500_000.0, speed=3.4, mana=600.0, mana_unreserved=320.0,
                mana_cost=72.0, mana_regen=18.0, upkeep_mana=12.0,
                recovery_flasks={
                    "life": {"capacity": 75, "cost": 15, "duration": 3.0, "amount": 1200, "gain": 1.0, "instant": 300, "regen": 0.4, "lasts": True},
                    "mana": {"capacity": 60, "cost": 10, "duration": 2.5, "amount": 480, "gain": 1.1, "instant": 120, "regen": 0.5, "lasts": False},
                },
            ),
            profile="pinnacle_boss", runs=20, seed=113, main_gem=bow_gem,
        )),
        ("14_blood_magic_overleech", dict(
            stats=_make_stats(
                blood_magic=True, life=4200.0, mana_cost=40.0, life_cost=25.0,
                life_leech_rate=600.0, life_leech_overflow=True, life_leech_full_factor=0.6,
                phys_max_hit=6400.0, min_ele_max_hit=18000.0,
            ),
            profile="pinnacle_boss", runs=20, seed=114, main_gem=slam_gem,
        )),
        ("15_paid_overflow_fraction", dict(
            stats=_make_stats(
                life=3600.0, life_leech_rate=520.0, life_leech_overflow=True,
                paid_overflow_fraction=0.55,
            ),
            profile="pinnacle_boss", runs=20, seed=115, main_gem=slam_gem,
        )),
        ("16_eternal_life_and_es", dict(
            stats=_make_stats(
                life=2200.0, energy_shield=4800.0, eternal_life=True, life_cost=0.0,
                es_recharge_rate=1200.0, es_recharge_delay=2.5,
                phys_max_hit=7500.0, min_ele_max_hit=22000.0,
            ),
            profile="pinnacle_boss", runs=20, seed=116, main_gem=bow_gem,
        )),
        ("17_eternal_youth_life_recharge", dict(
            stats=_make_stats(
                life=3800.0, energy_shield=0.0, eternal_youth=True,
                es_recharge_applies_to_es=False, es_recharge_applies_to_life=True,
                life_recharge=1100.0, es_recharge_delay=2.4,
            ),
            profile="pinnacle_boss", runs=20, seed=117, main_gem=bow_gem,
        )),
        ("18_infernal_flame_and_self_ignite", dict(
            stats=_make_stats(
                has_infernal_flame=True, self_ignite_on_crit=True, crit_chance=48.0,
                mana=450.0, mana_unreserved=450.0, mana_cost=55.0, fire_res=82.0,
                life=3600.0, energy_shield=2400.0, life_regen=350.0, es_regen=220.0,
            ),
            profile="pinnacle_boss", runs=20, seed=118, main_gem=bow_gem,
        )),
        ("19_es_cost_pause_and_sacrifice", dict(
            stats=_make_stats(
                life=2400.0, energy_shield=4500.0, es_cost=180.0, es_share=0.78,
                es_sacrifice_pct_on_cast=5.0, es_sacrifice_more=25.0,
                es_recharge_rate=1600.0, es_recharge_delay=2.2,
            ),
            profile="pinnacle_boss", runs=20, seed=119, main_gem=bow_gem,
        )),
        ("20_time_of_need_alchemist_blink_arena_dot", dict(
            stats=_make_stats(
                life=3200.0, energy_shield=1600.0, freeze_chance=38.0,
                active_buffs=["Time of Need", "Alchemist's Boon", "Blink", "Enfeeble", "Temporal Chains"],
                blink_cooldown=2.8,
            ),
            profile=arena_boss, runs=20, seed=120, main_gem=bow_gem,
        )),
        ("21_fragile_portals_and_deaths_sc", dict(
            stats=_make_stats(
                effective_dps=260_000.0, life=1650.0, energy_shield=0.0, life_regen=30.0, life_leech_rate=40.0,
                phys_max_hit=2600.0, min_ele_max_hit=6200.0, chaos_max_hit=1800.0,
                cannot_dodge_roll=True,
            ),
            profile="pinnacle_boss", runs=25, seed=121, main_gem=bow_gem,
            playstyle="softcore", extra_portals_override=2,
        )),
        ("22_hardcore_stop_on_death", dict(
            stats=_make_stats(
                effective_dps=260_000.0, life=1650.0, phys_max_hit=2600.0, min_ele_max_hit=6200.0,
                cannot_dodge_roll=True,
            ),
            profile="pinnacle_boss", runs=25, seed=122, main_gem=bow_gem,
            playstyle="hardcore", stop_on_death=True,
        )),
        ("23_minion_passive_and_carried_state", dict(
            stats=_make_stats(
                effective_dps=420_000.0, life=2800.0, energy_shield=3200.0, evasion=12000.0,
                es_recharge_rate=900.0, es_recharge_delay=2.8,
                active_buffs=["Ghost Dance", "Time of Need", "Convalescence"],
            ),
            profile="map_boss_t15", runs=15, seed=123, main_gem=minion_gem,
            _convalescence_probe=conv_probe,
            initial_state={
                "life": 1950.0, "es": 1100.0, "mana": 410.0,
                "life_flask_charges": 45.0, "mana_flask_charges": 35.0,
                "es_recharge_delay": 1.5, "ghost_shrouds": 2.0,
                "conv_cd": 3.0, "ghost_shroud_timer": 4.5, "ghost_regen_timer": 2.0,
                "conv_uninterruptible": 1.25, "ton_timer": 5.0,
            },
            recovery_mult=0.72, damage_mult=1.18, monster_speed_mult=1.12,
        )),
        # All 5 scripted Pinnacle ladder bosses
        ("24_scripted_hask", dict(
            stats=_make_stats(effective_dps=340_000.0, life=3000.0, energy_shield=1200.0, evasion=9000.0, evade_chance=50.0),
            profile="ladder_hask", runs=20, seed=201, main_gem=bow_gem,
        )),
        ("25_scripted_sevira_corrupted_blood_sure_hit", dict(
            stats=_make_stats(
                effective_dps=420_000.0, life=3200.0, energy_shield=1500.0, evasion=12000.0, evade_chance=55.0,
                deflect_chance=35.0, phys_max_hit=5200.0, min_ele_max_hit=16000.0,
            ),
            profile="ladder_sevira", runs=20, seed=202, main_gem=bow_gem,
        )),
        ("26_scripted_xesht_shared_cooldown", dict(
            stats=_make_stats(
                effective_dps=500_000.0, life=3400.0, energy_shield=2000.0, block_chance=40.0,
                phys_max_hit=5800.0, min_ele_max_hit=18000.0,
            ),
            profile="ladder_xesht", runs=20, seed=203, main_gem=slam_gem,
        )),
        ("27_scripted_divinity_two_phase", dict(
            stats=_make_stats(
                effective_dps=520_000.0, life=3200.0, energy_shield=2200.0, evasion=15000.0, evade_chance=62.0,
                phys_max_hit=5500.0, min_ele_max_hit=18000.0,
            ),
            profile="ladder_divinity", runs=20, seed=204, main_gem=bow_gem,
        )),
        ("28_scripted_arbiter_of_ash_full", dict(
            stats=_make_stats(
                effective_dps=480_000.0, life=3100.0, energy_shield=2400.0, evasion=14000.0, evade_chance=58.0,
                deflect_chance=40.0, phys_max_hit=5200.0, min_ele_max_hit=17000.0,
                total_dot_dps=90_000.0, ailment_dps=90_000.0, first_ailment_dps=55_000.0,
                ailment_seconds=4.0, ignite_dps=90_000.0,
            ),
            profile="pinnacle_arbiter", runs=25, seed=205, main_gem=bow_gem,
        )),
    ]


@pytest.mark.parametrize("name,kwargs", _boss_scenarios(), ids=lambda x: x if isinstance(x, str) else "")
def test_kernel_b_boss_exact_parity(name: str, kwargs: dict[str, Any]) -> None:
    assert sim_native.is_available()
    py_rep = sim.simulate_boss_encounter(**kwargs)
    c_rep = _run_boss_native_mirror(**kwargs)
    assert c_rep == py_rep, f"Boss parity mismatch on {name}:\n  PY: {py_rep}\n  C : {c_rep}"


# =========================================================================
# 4. Kernel C: `map_run_packs_and_rares_c` Bit-for-Bit Parity Across 15+ Scenarios
# =========================================================================

def _map_scenarios() -> list[tuple[str, dict[str, Any]]]:
    bow_gem = _make_gem("Ice Shot", ("attack", "projectile", "cold"))
    slam_gem = _make_gem("Sunder", ("attack", "melee", "slam"))
    spell_gem = _make_gem("Arc", ("spell", "chaining", "lightning"))
    incin_gem = _make_gem("Incinerate", ("spell", "channelling", "fire"), desc="Gain fuel by spending mana")
    conv_probe = sim.ConvalescenceProbe(
        mana_cost=75.0, cast_rate=2.0, duration=4.0, cooldown=12.0,
        legal_reservation=True, enabled_action=True,
    )
    plan_basic = workload(0, 0)
    plan_juiced = workload(2, 0)
    plan_heavy = workload(5, 0)
    burn_obj = CompoundingBurn(12.0, 4.0, 600.0, 60.0, 0.04, 30.0, 0.4, channel=3.0, mean=24.0)

    return [
        ("01_basic_life_armour_t15", dict(
            stats=_make_stats(effective_dps=700_000.0, armour=14_000.0, block_chance=40.0),
            main_gem=slam_gem, profile="waystone_t15_juiced", runs=10, seed=301,
        )),
        ("02_ci_es_ghost_dance_convalescence", dict(
            stats=_make_stats(
                effective_dps=550_000.0, life=1.0, energy_shield=10_000.0, chaos_immune=True, chaos_max_hit=1e9,
                evasion=18_000.0, evade_chance=68.0, deflect_chance=50.0,
                es_regen=180.0, es_leech_rate=250.0, es_recharge_rate=2400.0, es_recharge_delay=2.4,
                phys_max_hit=10_500.0, min_ele_max_hit=34_000.0,
                active_buffs=["Ghost Dance", "Convalescence"],
            ),
            main_gem=bow_gem, profile="waystone_t15_juiced", runs=10, seed=302,
            _convalescence_probe=conv_probe,
        )),
        ("03_mom_and_hyrris_ire", dict(
            stats=_make_stats(
                effective_dps=650_000.0, life=2400.0, mana=3000.0, mana_unreserved=2600.0,
                mind_over_matter_pct=50.0, evasion=22_000.0, evade_chance=72.0,
                evasion_after_hit=0.5, deflect_chance=55.0, deflect_after_hit=22.0, damage_taken_after_hit=1.15,
                phys_max_hit=5200.0, min_ele_max_hit=16_500.0,
            ),
            main_gem=bow_gem, profile="waystone_t15_juiced", runs=10, seed=303,
            scenario=sim.T15_MAP_SCENARIOS[5],  # dangerous_mods
        )),
        ("04_stagger_dot_and_echo", dict(
            stats=_make_stats(
                effective_dps=520_000.0, life=3400.0, energy_shield=1400.0,
                stagger_delay_pct=30.0, stagger_delay_seconds=3.5, stagger_is_dot=True,
                phys_max_hit=5600.0, min_ele_max_hit=17_000.0,
            ),
            main_gem=slam_gem, profile="waystone_t15_juiced", runs=10, seed=304,
            scenario=sim.T15_MAP_SCENARIOS[2],  # fast_aggressive
        )),
        ("05_stagger_echo_non_dot", dict(
            stats=_make_stats(
                effective_dps=520_000.0, life=3400.0, energy_shield=1400.0,
                stagger_delay_pct=25.0, stagger_delay_seconds=2.5, stagger_is_dot=False,
                phys_max_hit=5600.0, min_ele_max_hit=17_000.0,
            ),
            main_gem=slam_gem, profile="waystone_t15_juiced", runs=10, seed=305,
        )),
        ("06_fresh_burn_hit_and_burn_packs_and_rares", dict(
            stats=_make_stats(
                effective_dps=420_000.0, total_dot_dps=180_000.0, ailment_dps=180_000.0,
                first_ailment_dps=110_000.0, ailment_seconds=4.0, ignite_dps=180_000.0,
                ignite_chance=100.0, crit_chance=38.0, crit_multiplier=3.2, speed=1.5,
                fire_dps=420_000.0, physical_dps=0.0,
            ),
            main_gem=spell_gem, profile="waystone_t15_juiced", runs=10, seed=306,
            scenario=sim.T15_MAP_SCENARIOS[3],  # tanky_rares
        )),
        ("07_use_setup_and_running_leech", dict(
            stats=_make_stats(
                effective_dps=580_000.0, use_setup_seconds=0.45, life_cost=35.0, mana_cost=42.0,
                running_leech={"life": (260.0, 1.0), "mana": (80.0, 1.0), "es": (140.0, 1.0)},
                energy_shield=1800.0, es_leech_rate=160.0,
                life_leech_overflow=True, life_leech_full_factor=0.5,
            ),
            main_gem=slam_gem, profile="waystone_t15_juiced", runs=10, seed=307,
        )),
        ("08_mana_starved_reduced_recovery", dict(
            stats=_make_stats(
                effective_dps=650_000.0, speed=3.5, mana=650.0, mana_unreserved=380.0,
                mana_cost=68.0, mana_regen=12.0, life=3000.0, energy_shield=1200.0,
                es_recharge_rate=500.0, es_recharge_delay=3.5,
            ),
            main_gem=spell_gem, profile="waystone_t15_juiced", runs=10, seed=308,
            scenario=sim.T15_MAP_SCENARIOS[4],  # reduced_recovery
        )),
        ("09_glass_cannon_deaths_portals_sc", dict(
            stats=_make_stats(
                effective_dps=900_000.0, life=1350.0, energy_shield=0.0, life_regen=5.0, life_leech_rate=0.0,
                phys_max_hit=1400.0, min_ele_max_hit=4800.0, chaos_max_hit=1300.0, chaos_res=0.0,
            ),
            main_gem=bow_gem, profile="waystone_t15_juiced", runs=15, seed=309,
            scenario=sim.T15_MAP_SCENARIOS[6],  # ground_hazards
            playstyle="softcore",
        )),
        ("10_hardcore_stop_on_death", dict(
            stats=_make_stats(
                effective_dps=900_000.0, life=1350.0, phys_max_hit=1400.0, min_ele_max_hit=4800.0, chaos_res=0.0,
            ),
            main_gem=bow_gem, profile="waystone_t15_juiced", runs=15, seed=310,
            playstyle="hardcore", stop_on_death=True,
        )),
        ("11_es_cost_and_sacrifice_with_rest", dict(
            stats=_make_stats(
                effective_dps=480_000.0, life=1400.0, energy_shield=4800.0,
                es_cost=95.0, es_sacrifice_pct_on_cast=5.0, es_sacrifice_more=20.0,
                es_recharge_rate=1400.0, es_recharge_delay=2.4,
            ),
            main_gem=spell_gem, profile="waystone_t15_juiced", runs=10, seed=311,
        )),
        ("12_map_plan_device_basic", dict(
            stats=_make_stats(
                effective_dps=780_000.0, cold_dps=650_000.0, physical_dps=130_000.0,
                freeze_chance=40.0, projectile_count=5.0, chain_count=2.0,
                life=2800.0, energy_shield=1600.0, evasion=20_000.0, evade_chance=70.0,
                deflect_chance=55.0, active_buffs=["Ghost Dance", "Time of Need", "Enfeeble"],
                phys_max_hit=4800.0, min_ele_max_hit=16_500.0,
            ),
            main_gem=bow_gem, profile="waystone_t15_juiced", runs=5, seed=312,
            map_plan=plan_basic, scenario=sim.T15_MAP_SCENARIOS[0],
        )),
        ("13_map_plan_device_juiced_and_rare_stats", dict(
            stats=_make_stats(
                effective_dps=520_000.0, lightning_dps=520_000.0, physical_dps=0.0,
                life=3100.0, energy_shield=1800.0, armour=10_000.0, armour_applies_to_ele_pct=35.0,
                block_chance=45.0, phys_max_hit=5600.0, min_ele_max_hit=18_000.0,
                active_buffs=["Temporal Chains", "Blasphemy"],
            ),
            rare_stats=_make_stats(
                effective_dps=920_000.0, lightning_dps=920_000.0, physical_dps=0.0,
                life=3100.0, energy_shield=1800.0, armour=10_000.0,
                phys_max_hit=5600.0, min_ele_max_hit=18_000.0,
            ),
            clear_gem=spell_gem, main_gem=bow_gem,
            profile="waystone_t15_juiced", runs=5, seed=313,
            map_plan=plan_juiced, scenario=sim.T15_MAP_SCENARIOS[2],
        )),
        ("14_map_plan_device_heavy_life_only", dict(
            stats=_make_stats(
                effective_dps=620_000.0, life=4200.0, energy_shield=0.0, armour=16_000.0,
                phys_max_hit=6800.0, min_ele_max_hit=20_000.0, chaos_res=55.0,
                life_regen=220.0, life_leech_rate=350.0, life_on_kill=120.0,
            ),
            main_gem=slam_gem, profile="waystone_t15_juiced", runs=5, seed=314,
            map_plan=plan_heavy, scenario=sim.T15_MAP_SCENARIOS[5],
        )),
        ("15_compounding_burn_fresh_target", dict(
            stats=_make_stats(
                effective_dps=500_000.0, fire_dps=500_000.0, physical_dps=0.0,
                burn=burn_obj, life=3400.0, energy_shield=1600.0,
            ),
            main_gem=incin_gem, profile="waystone_t15_juiced", runs=8, seed=315,
        )),
        ("16_eternal_youth_life_recharge_stall", dict(
            stats=_make_stats(
                effective_dps=420_000.0, life=3200.0, energy_shield=0.0,
                eternal_youth=True, es_recharge_applies_to_es=False, es_recharge_applies_to_life=True,
                life_recharge=1200.0, es_recharge_delay=2.5,
                phys_max_hit=3600.0, min_ele_max_hit=11_000.0,
            ),
            main_gem=bow_gem, profile="waystone_t15_juiced", runs=10, seed=316,
            scenario=sim.T15_MAP_SCENARIOS[1],  # tight_corridors
        )),
    ]


@pytest.mark.parametrize("name,kwargs", _map_scenarios(), ids=lambda x: x if isinstance(x, str) else "")
def test_kernel_c_map_exact_parity(name: str, kwargs: dict[str, Any]) -> None:
    assert sim_native.is_available()
    py_rep = sim.simulate_map_run(**kwargs)
    c_rep = _run_map_native_mirror(**kwargs)
    assert c_rep == py_rep, f"Map parity mismatch on {name}:\n  PY: {py_rep}\n  C : {c_rep}"


def test_prepared_boss_native_reuse_parity() -> None:
    """Verify `prepare_boss_from_prepared` + `run_prepared_boss_c` matches `simulate_boss_encounter` across all 5 ladder bosses."""
    assert sim_native.is_available()
    bow_gem = _make_gem("Ice Shot", ("attack", "projectile", "cold"))
    st = _make_stats(
        effective_dps=460_000.0, total_dot_dps=90_000.0, ailment_dps=90_000.0,
        first_ailment_dps=55_000.0, ailment_seconds=4.0, ignite_dps=90_000.0,
        life=3000.0, energy_shield=2000.0, evasion=14000.0, evade_chance=60.0,
        deflect_chance=40.0, block_chance=30.0, active_buffs=["Ghost Dance", "Time of Need"],
    )
    gc = sim._constants()
    prep = sim._PreparedBossSetup(st, bow_gem, 1.0, "softcore", False, "competent", None, None, None)
    shrouds = sim._opening_shrouds(prep.has_ghost_dance)
    for idx, pkey in enumerate(sim.PINNACLE_SUITE_KEYS):
        boss = sim.BOSS_PROFILES[pkey]
        sc = ash.script(boss.script)
        dmg_req = ash.damage_to_kill() if boss.script == "ash" else sc.damage_to_kill()
        b_acc = sim._monster_accuracy(boss.enemy_level, boss.enemy_accuracy)
        nat = sim_native.prepare_boss_from_prepared(
            prep, boss, sc, dmg_req, rec_m=1.0, dmg_m=1.0, mspd_m=1.0,
            boss_acc=b_acc, gc=gc, opening_shrouds_default=shrouds, clips=sim._ClipClock.of(st),
        )
        assert nat is not None
        out = sim_native.run_prepared_boss_c(nat, runs=25, seed=1337 + idx * 7919, extra_portals=boss.retries_allowed)
        assert out is not None
        py_rep = sim.simulate_boss_encounter(st, pkey, runs=25, seed=1337 + idx * 7919, main_gem=bow_gem, _prepared=prep)
        assert out[0] == round(py_rep.kill_rate * py_rep.runs)
        assert out[1] == round(py_rep.first_attempt_rate * py_rep.runs)
        assert out[3] == py_rep.one_shot_deaths
        assert out[4] == py_rep.attrition_deaths
        assert out[7] == py_rep.elapsed_combat_seconds
        assert out[11] == py_rep.runs
