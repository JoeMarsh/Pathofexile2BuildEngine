"""Multi-objective build scoring, hard feasibility gates, and Top-N diversity selection."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from poe2_engine.config import BudgetTier
from poe2_engine.data_extractor import GemInfo
from poe2_engine.pob_runtime import EvaluationResult


@dataclass
class BuildScore:
    overall: float
    bosser: float
    mapper: float
    tank: float
    budget_efficiency: float
    feasible: bool
    violations: list[str] = field(default_factory=list)
    dps_score: float = 0.0
    defense_score: float = 0.0
    qol_score: float = 0.0


def realized_cycle_dps_multiplier(main_gem: GemInfo | None, pob_speed: float) -> float:
    """Compute true rotation-cycle DPS multiplier from PoE2 skill cast times and activation windows.

    PoB2 computes raw DPS as `AverageDamage * speed`, assuming you can chain-cast a payoff skill
    continuously at its cast speed. For skills with mandatory setup casts, activation delays, or
    expiry windows (Hexblast 50% curse expiry, Lightning Warp + Ball Lightning, Detonate Dead +
    Unearth, Living Bomb seed detonation), returns `real_cycle_rate / pob_speed` (<= 1.0).
    """
    if main_gem is None:
        return 1.0
    spd = max(0.25, float(pob_speed or 1.0))
    mlow = main_gem.name.lower()
    tags = set(main_gem.tags)
    desc_low = (main_gem.description or "").lower()
    base_ct = max(0.2, float(main_gem.cast_time or 0.75))
    cast_spd_mult = max(0.5, spd * base_ct)

    # 1. Hexblast: Curse cast (0.7s) + activation delay (1.5s) + 50% of curse duration (~1.95s even with reduced duration) + Hexblast cast
    if mlow == "hexblast" or "half of the duration has expired" in desc_low:
        min_cycle_s = (0.7 + base_ct) / cast_spd_mult + 1.5 + 1.95
        return min(1.0, (1.0 / max(0.5, min_cycle_s)) / spd)

    # 2. Lightning Warp: requires 1 Ball Lightning (1.0s base) per Lightning Warp (0.5s base) on healthy targets
    if mlow == "lightning warp" or "ball lightning" in desc_low:
        return min(1.0, base_ct / (1.0 + base_ct))

    # 3. Detonate Dead: requires 1 Unearth (0.95s base) per Detonate Dead (0.80s base) on bosses
    if mlow == "detonate dead" or ("corpse" in desc_low and "detonator" in tags):
        return min(1.0, base_ct / (0.95 + base_ct))

    # 4. Living Bomb: Limit 1 seed + threshold damage detonation (~1.5s detonation window + seed cast)
    if mlow == "living bomb" or "plant a seed of fire" in desc_low:
        min_cycle_s = (base_ct / cast_spd_mult) + 1.5
        return min(1.0, (1.0 / max(0.5, min_cycle_s)) / spd)

    # 5. Patch-agnostic Glory / Combo / 3-Charge 'conditional' finishers
    if "conditional" in tags:
        return 0.35

    # 6. Patch-agnostic PoE2 'payoff' skills (require setup ailment/freeze/shock before payoff)
    if "payoff" in tags:
        return 0.72

    return 1.0


def score_evaluation(
    result: EvaluationResult,
    tier: BudgetTier,
    main_gem: GemInfo,
    estimated_divines: float,
    campaign_mode: bool = False,
    combo_rotation_mult: float = 1.0,
) -> BuildScore:
    """Compute hard constraints + multi-objective scores from honest PoB2 stats."""
    if not result.ok:
        return BuildScore(
            overall=-1e6,
            bosser=-1e6,
            mapper=-1e6,
            tank=-1e6,
            budget_efficiency=-1e6,
            feasible=False,
            violations=[f"Evaluation error: {result.error}"],
        )

    s = result.stats
    violations: list[str] = []
    penalty = 0.0

    # --- Hard Constraints ---
    min_ele_res = 20.0 if campaign_mode else tier.target_min_ele_res
    for rname, rval in (("Fire", s.fire_res), ("Cold", s.cold_res), ("Lightning", s.lightning_res)):
        if rval < min_ele_res:
            short = min_ele_res - rval
            violations.append(f"{rname} Res {rval:.0f}% < {min_ele_res:.0f}%")
            penalty += short * 0.6

    if not campaign_mode and s.chaos_res < tier.target_min_chaos_res:
        short = tier.target_min_chaos_res - s.chaos_res
        violations.append(f"Chaos Res {s.chaos_res:.0f}% < {tier.target_min_chaos_res:.0f}%")
        penalty += short * 0.25

    if s.spirit_unreserved < 0:
        violations.append(f"Spirit over-reserved ({s.spirit_unreserved:.0f})")
        penalty += abs(s.spirit_unreserved) * 1.5

    for aname, have, req in (
        ("Str", s.str_val, s.req_str),
        ("Dex", s.dex_val, s.req_dex),
        ("Int", s.int_val, s.req_int),
    ):
        if req > have:
            short = req - have
            violations.append(f"{aname} {have:.0f} < req {req:.0f}")
            penalty += short * 0.8

    cycle_mult = realized_cycle_dps_multiplier(main_gem, s.speed) * max(0.2, min(1.0, float(combo_rotation_mult)))
    realized_dps = s.effective_dps * cycle_mult

    if s.effective_dps <= 1.0:
        violations.append("Zero effective DPS (skill/weapon mismatch or unconfigured)")
        penalty += 250.0
    elif not campaign_mode and realized_dps < tier.target_min_dps * 0.05:
        floor_dps = tier.target_min_dps * 0.05
        violations.append(f"Very low DPS {realized_dps:.0f} < {floor_dps:.0f}")
        penalty += 60.0 * (1.0 - realized_dps / max(1.0, floor_dps))

    pool = s.life + s.energy_shield
    if pool < (200.0 if campaign_mode else 1500.0):
        violations.append(f"Low Life+ES pool ({pool:.0f})")
        penalty += 40.0

    # PoE2 Deflection reduces incoming hit damage by deflect_effect% (typically 40% -> 1.67x deflected max hit).
    # Compute a conservative reliability-weighted Effective Max Hit so Life+Evasion+Deflection builds are scored
    # fairly alongside ES+Life pools while still penalizing true glass cannons.
    deflect_frac = (min(100.0, max(0.0, s.deflect_chance)) / 100.0) * (min(60.0, max(0.0, s.deflect_effect)) / 100.0)
    avoid_bonus = 1.0 + min(0.15, (min(85.0, max(0.0, s.evade_chance)) + min(75.0, max(0.0, s.block_chance))) / 600.0)
    deflect_mh_mult = (1.0 / max(0.55, 1.0 - deflect_frac * 0.90)) * avoid_bonus
    eff_phys_max_hit = s.phys_max_hit * deflect_mh_mult
    eff_ele_max_hit = s.min_ele_max_hit * deflect_mh_mult

    if not campaign_mode:
        if eff_phys_max_hit < tier.target_min_phys_max_hit:
            ratio = (tier.target_min_phys_max_hit - eff_phys_max_hit) / tier.target_min_phys_max_hit
            violations.append(f"Phys Max Hit {s.phys_max_hit:.0f} (eff {eff_phys_max_hit:.0f}) < {tier.target_min_phys_max_hit:.0f}")
            penalty += ratio * 30.0
        if eff_ele_max_hit < tier.target_min_ele_max_hit:
            ratio = (tier.target_min_ele_max_hit - eff_ele_max_hit) / tier.target_min_ele_max_hit
            violations.append(f"Ele Max Hit {s.min_ele_max_hit:.0f} (eff {eff_ele_max_hit:.0f}) < {tier.target_min_ele_max_hit:.0f}")
            penalty += ratio * 25.0

    # --- Normalized Objective Scores (log-scaled so neither DPS nor EHP dominates blindly) ---
    ref_dps = max(100.0, 2000.0 if campaign_mode else tier.target_min_dps)
    dps_score = 45.0 * math.log10(1.0 + max(0.0, realized_dps) / (ref_dps * 0.05))

    ref_ehp = max(200.0, 1500.0 if campaign_mode else tier.target_min_ehp)
    worst_max_hit = min(max(1.0, eff_phys_max_hit), max(1.0, eff_ele_max_hit))
    ehp_term = 30.0 * math.log10(1.0 + max(0.0, s.total_ehp) / (ref_ehp * 0.1))
    max_hit_term = 25.0 * math.log10(1.0 + worst_max_hit / (ref_ehp * 0.05))
    deflect_term = min(6.0, (max(0.0, s.deflect_chance) / 100.0) * (max(0.0, s.deflect_effect) / 40.0) * 8.0)
    defense_score = ehp_term + max_hit_term + deflect_term

    # Clear / QoL / Sustain proxy
    tags = set(main_gem.tags)
    clear_bonus = 0.0
    if "projectile" in tags:
        clear_bonus += 5.0
    if "area" in tags or "nova" in tags:
        clear_bonus += 5.0
    if "chaining" in tags:
        clear_bonus += 4.0
    if "minion" in tags:
        clear_bonus += 4.0
    if "travel" in tags:
        clear_bonus += 2.0
    if s.area_of_effect_mod > 1.05:
        clear_bonus += min(5.0, (s.area_of_effect_mod - 1.0) * 8.0)
    speed_bonus = min(15.0, max(0.0, (s.move_speed_mod - 0.9) * 35.0)) + min(10.0, math.log10(1.0 + s.speed) * 10.0)

    # Real PoE2 Sustain scoring: life/ES recovery (regen + leech + on-hit + fast ES recharge) & mana ratio
    hp_recovery = (
        max(0.0, s.life_regen)
        + max(0.0, s.life_leech_rate)
        + max(0.0, s.life_on_hit_rate)
        + max(0.0, s.es_regen)
        + max(0.0, s.es_leech_rate)
        + (max(0.0, s.es_recharge_rate) * 0.25 if s.es_recharge_delay <= 3.0 else 0.0)
    )
    mana_recovery = max(0.0, s.mana_regen) + max(0.0, s.mana_leech_rate) + max(0.0, s.mana_on_hit_rate)
    mana_burn = max(0.0, s.mana_cost) * max(0.2, s.speed)
    mana_ratio = 1.0 if mana_burn <= 1.0 else min(1.5, mana_recovery / mana_burn)
    on_kill_recovery = max(0.0, s.life_on_kill) + max(0.0, s.es_on_kill) + max(0.0, s.mana_on_kill)

    sustain_bonus = (
        min(8.0, math.log10(1.0 + hp_recovery) * 3.2)
        + min(6.0, mana_ratio * 4.5)
        + min(3.0, math.log10(1.0 + on_kill_recovery) * 1.8)
    )
    if not campaign_mode and mana_burn > 10.0 and mana_ratio < 0.65:
        penalty += (0.65 - mana_ratio) * 12.0

    qol_score = clear_bonus + speed_bonus + sustain_bonus

    overall = (dps_score * 0.48 + defense_score * 0.37 + qol_score * 0.15) - penalty
    bosser = (dps_score * 0.62 + max_hit_term * 1.15 + ehp_term * 0.25) - penalty
    mapper = (dps_score * 0.38 + defense_score * 0.22 + qol_score * 1.25) - penalty
    tank = (defense_score * 0.78 + dps_score * 0.22) - penalty
    budget_eff = overall / math.log2(2.0 + max(0.0, estimated_divines))

    return BuildScore(
        overall=round(overall, 2),
        bosser=round(bosser, 2),
        mapper=round(mapper, 2),
        tank=round(tank, 2),
        budget_efficiency=round(budget_eff, 2),
        feasible=len(violations) == 0,
        violations=violations,
        dps_score=round(dps_score, 2),
        defense_score=round(defense_score, 2),
        qol_score=round(qol_score, 2),
    )


def select_diverse_top_n(
    candidates: list[dict[str, Any]],
    top_n: int = 5,
) -> list[dict[str, Any]]:
    """Quality-Diversity selection: return Top N builds across distinct (Ascendancy, Skill) niches."""
    if not candidates:
        return []

    # Sort all by overall score descending, breaking ties by effective DPS
    ordered = sorted(
        candidates,
        key=lambda c: (c["score"].overall, c["eval"].stats.effective_dps),
        reverse=True,
    )

    selected: list[dict[str, Any]] = []
    used_pairs: set[tuple[str, str]] = set()

    # Deduplicate only exact (Ascendancy, Main Skill) pairs — never hide a strong skill on other ascendancies
    # or other skills on a strong ascendancy.
    for c in ordered:
        if len(selected) >= top_n:
            break
        pair = (c["ascendancy"].name, c["main_gem"].name)
        if pair not in used_pairs:
            selected.append(c)
            used_pairs.add(pair)

    # Tag each winner with ALL category badges it genuinely won (#1 across selected builds)
    niche_labels = [
        ("overall", "Top All-Rounder"),
        ("bosser", "Top Bosser"),
        ("mapper", "Top Mapper"),
        ("tank", "Tankiest"),
        ("budget_efficiency", "Best Value"),
    ]
    won_badges: dict[int, list[str]] = {}
    for attr, label in niche_labels:
        best_i = max(range(len(selected)), key=lambda idx: getattr(selected[idx]["score"], attr))
        won_badges.setdefault(best_i, []).append(label)
    for idx, c in enumerate(selected):
        c["rank"] = idx + 1
        c["niche"] = ", ".join(won_badges[idx]) if idx in won_badges else "Top Archetype"

    return selected
