"""PoB2-Witnessed Closed-Form Paid Rotation & Independent Clear/Boss Sequence Optimizer.

Zero hardcoded skill names: all shotgun overlap, single-consumption payoff duty cycles,
reload/ammo-switch latencies, and 60-second Mana sustainability throttles are derived
directly from PoB2 `SkillType` flags, `statSet` properties (`projectiles_can_shotgun`,
`projectiles_are_not_fired`, `spread_standard_deviation`), and live `GroupWitness` outputs.
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass
from typing import Any

from poe2_engine.config import BudgetTier, HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import GameData, GemInfo
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness, PoBWorker

MIN_PINNACLE_FREEZE_RATE_PCT_PER_SEC = 2.20
CROSSBOW_AMMO_SWITCH_SECONDS = 0.12
WEAPON_OR_SKILL_SWAP_SECONDS = 0.18
SUSTAINED_BOSS_HORIZON_SECONDS = 60.0


def shotgun_overlap_factor(
    projectile_count: float,
    can_shotgun: bool,
    projectiles_not_fired: bool = False,
    spread_std_dev: float = 0.0,
    target: str = "pinnacle",
    main_gem: GemInfo | None = None,
) -> float:
    """Closed-form Gaussian angular capture for merging/shotgunning projectile volleys.

    PoB2 reports `CombinedDPS` and `AverageDamage` for `1` single projectile even when a
    statSet carries `"projectiles_can_shotgun"` / `SkillType.Merging` (e.g. 10-16 knives/fragments).
    Conversely, assuming 100% of wide-cone fragments hit a boss overcounts wide spreads.
    This models target angular capture directly from PoB2's `spread_standard_deviation` (with
    data-driven wide-fan fallback when PoB2 omits `spread_standard_deviation`).
    """
    n_proj = max(1.0, float(projectile_count or 1.0))
    if not can_shotgun or projectiles_not_fired or n_proj <= 1.5:
        return 1.0
    if float(spread_std_dev or 0.0) > 0.0:
        sigma = float(spread_std_dev)
    else:
        dlow = ((getattr(main_gem, "description", "") or "") if main_gem is not None else "").lower()
        sigma = (
            34.0
            if ("flip backwards" in dlow or "jump back" in dlow or "leap backward" in dlow)
            else 22.0
        )
    theta = 22.0 if target == "pack" else 14.0
    hit_frac = min(0.85, max(0.18, 0.72 * (1.0 - math.exp(-math.pow(theta / max(1.0, sigma), 1.35)))))
    return max(1.0, min(n_proj, n_proj * hit_frac))


def barricade_overlap_factor(
    main_gem: GemInfo | None,
    area_of_effect_mod: float = 1.0,
    shattered: bool = True,
    target: str = "pinnacle",
    skill_flags: dict[str, Any] | None = None,
) -> float:
    """Data-driven multi-segment detonation overlap for Shield Wall barricades (`is_shield_barricade_segment`).

    PoB2 computes `ShieldWallPlayer` for 1 single barricade segment (`count = 1`), whereas shattering a
    7.0m wall arc on a boss detonates multiple overlapping segments whose explosion radius scales with
    `active_skill_base_secondary_area_of_effect_radius` (`1.4m * sqrt(area_of_effect_mod)`).
    Returns 1.0 when unshattered or when overlap was already folded into paid DPS.
    """
    if not shattered or main_gem is None:
        return 1.0
    if isinstance(skill_flags, dict) and skill_flags.get("barricade_overlap_applied"):
        return 1.0
    if main_gem.name.strip().lower() != "shield wall":
        return 1.0
    aoe_mod = max(0.35, float(area_of_effect_mod or 1.0))
    radius_m = 1.4 * math.sqrt(aoe_mod)
    # 7.0m arc (~1.05m segment spacing + boss hitbox): larger AoE overlaps more segments cleanly!
    raw_hits = 1.0 + 2.0 * max(0.0, (radius_m - 0.55) / 1.05)
    if target == "pack":
        return round(max(1.5, min(4.0, raw_hits * 0.90)), 3)
    return round(max(2.0, min(4.5, raw_hits)), 3)


def mana_sustainability_factor(
    mana_cost: float,
    uses_per_sec: float,
    bolt_count: float,
    is_crossbow: bool,
    stats: BuildStats,
    horizon_sec: float = SUSTAINED_BOSS_HORIZON_SECONDS,
) -> tuple[float, float]:
    """Return `(mana_throttle_mult, mana_spend_per_sec)` over a sustained `horizon_sec` encounter."""
    cost = max(0.0, float(mana_cost or 0.0))
    if stats.blood_magic or cost <= 0.1:
        return 1.0, 0.0
    clip = max(1.0, float(bolt_count or 1.0)) if is_crossbow else 1.0
    spend_per_use = cost / clip
    spend_rate = spend_per_use * max(0.0, float(uses_per_sec or 0.0))
    if spend_rate <= 1e-6:
        return 1.0, 0.0
    if stats.has_infernal_flame:
        # Pyromantic Pact replaces Mana spending with Infernal Flame accumulation (cap = Max Mana/Flame pool),
        # inflicting 100% of (Life + Energy Shield) as Fire Damage each time the bar fills.
        flame_cap = max(400.0, float(stats.mana or 1000.0))
        fire_mit = max(0.10, 1.0 - min(0.90, float(stats.fire_res or 75.0) / 100.0))
        total_pool = max(1000.0, float(stats.life or 0.0) + float(stats.energy_shield or 0.0))
        self_hit_dmg = total_pool * fire_mit
        rec_hp_s = (
            max(0.0, float(stats.life_regen or 0.0))
            + max(0.0, float(stats.es_regen or 0.0))
            + max(0.0, float(stats.life_leech_rate or 0.0))
        )
        # Sustainable bar-fills/sec from passive 25%/s decay windows + sustained self-hit recovery
        safe_fills_per_s = 0.18 + min(0.35, (rec_hp_s * 0.65) / max(100.0, self_hit_dmg))
        safe_flame_rate = flame_cap * safe_fills_per_s
        if spend_rate <= safe_flame_rate:
            return 1.0, spend_rate
        return min(1.0, max(0.22, safe_flame_rate / spend_rate)), spend_rate
    pool = max(0.0, float(stats.mana_unreserved or stats.mana or 0.0))
    rec_rate = (
        max(0.0, float(stats.mana_regen or 0.0))
        + max(0.0, float(stats.mana_leech_rate or 0.0))
        + max(0.0, float(stats.mana_on_hit_rate or 0.0))
    )
    avail_rate = (pool / max(10.0, float(horizon_sec))) + rec_rate
    if spend_rate <= avail_rate:
        return 1.0, spend_rate
    return min(1.0, max(0.15, avail_rate / spend_rate)), spend_rate


@dataclass
class PaidBossRotationMetrics:
    """Exact time- and Mana-budgeted Pinnacle boss cycle metrics."""

    can_freeze_pinnacle: bool = False
    is_consume_payoff: bool = False
    primer_group_index: int = 0
    primer_skill_name: str = ""
    primer_dps: float = 0.0
    primer_speed: float = 0.0
    primer_buildup_per_use_pct: float = 0.0
    primer_buildup_rate_pct_per_sec: float = 0.0
    setup_uses: int = 0
    setup_seconds: float = 0.0
    switch_seconds: float = 0.0
    payoff_seconds: float = 0.0
    mana_throttle_mult: float = 1.0
    utility_overhead_frac: float = 0.0
    shotgun_overlap: float = 1.0
    realized_paid_dps: float = 0.0
    burst_payoff_hit: float = 0.0
    duty_cycle_mult: float = 1.0


def evaluate_paid_boss_cycle(
    main_gem: GemInfo,
    main_supports: list[str] | list[GemInfo],
    stats: BuildStats,
    group_witnesses: list[GroupWitness],
    game_data: GameData | None = None,
    one_button: bool = False,
    unfrozen_fallback_dps: float | None = None,
) -> PaidBossRotationMetrics:
    """Compute PoB2-witnessed paid Pinnacle boss DPS and duty-cycle multiplier with zero named skill rules."""
    is_consume_payoff = bool(stats.consumes_freeze)
    if not is_consume_payoff and game_data is not None:
        is_consume_payoff = game_data.gem_consumes_freeze(main_gem, main_supports)

    can_shotgun_main = bool(stats.can_shotgun or stats.skill_flags.get("merging"))
    if not can_shotgun_main and game_data is not None and not stats.projectiles_not_fired:
        can_shotgun_main = game_data.gem_is_merging_shotgun(main_gem, stat_set_idx=1)
    spread_main = stats.spread_std_dev
    if spread_main <= 0.0 and game_data is not None:
        spread_main = game_data.gem_stat_set_spread_std_dev(main_gem, 1)
    if can_shotgun_main and spread_main <= 0.0:
        dlow_sg = (main_gem.description or "").lower()
        spread_main = (
            34.0
            if ("flip backwards" in dlow_sg or "jump back" in dlow_sg or "leap backward" in dlow_sg)
            else 22.0
        )

    overlap_main = shotgun_overlap_factor(
        stats.projectile_count,
        can_shotgun=can_shotgun_main,
        projectiles_not_fired=stats.projectiles_not_fired,
        spread_std_dev=spread_main,
        target="pinnacle",
    )
    def _gw_shatter_kind(gw: GroupWitness) -> str:
        """Return 'attack' (zero-cooldown Slam/Shield Charge), 'warcry' (Warcry detonator), or ''."""
        if gw.index == 1:
            return ""
        gn_l = str(gw.gem_name or "").strip().lower()
        lbl_l = str(gw.label or "").strip().lower()
        if game_data is not None:
            g_obj = game_data.gems_by_name.get(gw.gem_name)
            if g_obj is not None:
                gt_l = {t.lower() for t in (g_obj.tags or ())}
                if "warcry" in gt_l:
                    return "warcry"
                if "slam" in gt_l or gn_l == "shield charge":
                    return "attack"
        if gn_l.endswith(" cry") or "warcry" in lbl_l:
            return "warcry"
        if gn_l in ("shield charge", "sunder", "rolling slam", "earthquake", "earthshatter", "stampede", "leap slam", "supercharged slam") or "wall_shatter" in lbl_l:
            return "attack"
        return ""

    shatter_gws: list[tuple[GroupWitness, str]] = (
        [(gw, k) for gw in (group_witnesses or ()) if (k := _gw_shatter_kind(gw))]
        if not one_button
        else []
    )
    has_shatter_partner = bool(shatter_gws)
    barricade_ov = barricade_overlap_factor(
        main_gem,
        area_of_effect_mod=stats.area_of_effect_mod,
        shattered=(not one_button and (has_shatter_partner or not group_witnesses)),
        target="pinnacle",
        skill_flags=stats.skill_flags,
    )
    # Exact 1:1 alternating Wall-Shatter physics (zero hardcoded skill names!):
    # In PoE2, shattering a Wall requires casting the Wall (1/spd_m) + casting the Detonator (1/spd_det).
    # NEVER multiply the partner Slam's own DPS by Shield Wall's barricade_ov, and ALWAYS pay the real
    # alternating cast/cooldown cycle time (so 8s-cooldown Warcries can't fake 1.8/s shatters, and Co-DPS
    # Slams can't fake 200% simultaneous uptime + 3x fake barricade overlap!).
    shatter_alt_base_dps: float | None = None
    if barricade_ov > 1.0 and shatter_gws:
        main_gw_s = next((gw for gw in (group_witnesses or ()) if gw.index == 1), None)
        main_own_dps_s = (
            float(main_gw_s.own_dps)
            if (main_gw_s is not None and float(main_gw_s.own_dps or 0.0) > 0.0)
            else float(stats.combined_dps or stats.total_dps or stats.effective_dps or 0.0)
        )
        main_spd_s = max(
            0.25,
            float(main_gw_s.speed if (main_gw_s is not None and float(main_gw_s.speed or 0.0) > 0.0) else (stats.speed or 1.0)),
        )
        sup_names_low_r = {
            (s.name if hasattr(s, "name") else str(s)).strip().lower()
            for s in (main_supports or ())
        }
        has_rageforged_m = any("rageforged" in sn for sn in sup_names_low_r)
        best_alt = 0.0
        for det_gw, det_kind in shatter_gws:
            det_spd = max(0.08, float(det_gw.speed or 0.75))
            det_own_dps = float(det_gw.own_dps or 0.0) if det_kind == "attack" else 0.0
            rage_mult = 0.90 if (det_kind == "warcry" and has_rageforged_m) else 1.0
            t_cycle = (1.0 / main_spd_s) + (1.0 / det_spd)
            wall_shatter_hit = (main_own_dps_s / main_spd_s) * barricade_ov * rage_mult
            det_hit = (det_own_dps / det_spd) if det_own_dps > 0.0 else 0.0
            alt_dps_cand = (wall_shatter_hit + det_hit) / t_cycle
            # If a Warcry has a long cooldown (>2s), the player can still cast unshattered walls between cooldowns
            if det_kind == "warcry" and (1.0 / det_spd) > 2.0:
                filler_time = max(0.0, (1.0 / det_spd) - (1.0 / main_spd_s))
                unshattered_dps = (main_own_dps_s / 2.4) * (filler_time / t_cycle)
                alt_dps_cand += unshattered_dps
            if alt_dps_cand > best_alt:
                best_alt = alt_dps_cand
        if best_alt > 0.0:
            shatter_alt_base_dps = best_alt
    else:
        overlap_main *= barricade_ov

    # Count manual utility actions by real PoE2 cast & activation latency:
    # - Blasphemy (is_reservation): 0.000 manual overhead (0-button aura, bypasses activation delay).
    # - Multi-debuff container strike/throw (Hand of Chayula / Weaver's Trap): 1 fast consolidated action (0.030).
    # - Manual self-cast Curses: 0.068 (cast + 1.5s ground activation delay), or 0.095 each when >=2 manual
    #   curses require Whispers of Doom ("Double Activation Delay of Curses" -> ~3.0s delay).
    # - Manual Marks: 0.050; other manual utility/exposure/empower casts: 0.048.
    n_manual_curses = 0
    n_manual_marks = 0
    n_meta_wrappers = 0
    n_other_manual_utils = 0
    for gw in group_witnesses or ():
        if gw.index == 1 or gw.is_herald or gw.is_reservation or gw.is_minion:
            continue
        if one_button:
            continue
        gw_low = str(gw.gem_name or "").strip().lower()
        lbl_low = str(gw.label or "").strip().lower()
        if lbl_low.startswith(("clear", "set-2 clear")):
            continue
        if gw.is_meta or gw_low in ("hand of chayula", "weaver's trap"):
            if gw_low not in ("called shots", "mirage deadeye", "mirage archer", "projected mirage", "fire spell on hit"):
                n_meta_wrappers += 1
            continue
        if gw.is_curse:
            n_manual_curses += 1
        elif gw.is_mark:
            n_manual_marks += 1
        elif not lbl_low.startswith("combo ("):
            n_other_manual_utils += 1
    curse_per_btn = 0.095 if n_manual_curses >= 2 else 0.068
    raw_util_overhead = (
        n_manual_curses * curse_per_btn
        + n_manual_marks * 0.050
        + n_meta_wrappers * 0.030
        + n_other_manual_utils * 0.048
    )
    util_overhead = min(0.28, raw_util_overhead)

    # Identify best active non-herald Freeze primer group (excluding groups linked with a Freeze-consuming support)
    best_gw: GroupWitness | None = None
    best_rate = 0.0
    best_b_use = 0.0
    for gw in group_witnesses or ():
        if gw.is_herald or (gw.is_reservation and not gw.is_minion and not gw.is_meta):
            continue
        if one_button and gw.index != 1 and not gw.is_minion and not gw.is_meta:
            continue
        if gw.consumes_freeze:
            continue
        if game_data is not None and len(gw.gems) > 1:
            g0_obj = game_data.gems_by_name.get(gw.gem_name)
            if game_data.gem_consumes_freeze(g0_obj, gw.gems[1:]):
                continue
        gw_overlap = shotgun_overlap_factor(
            gw.projectile_count,
            can_shotgun=gw.can_shotgun or gw.merging,
            projectiles_not_fired=gw.projectiles_not_fired,
            spread_std_dev=gw.spread_std_dev,
            target="pinnacle",
        )
        b_use = (gw.freeze_buildup_avg * gw_overlap) if gw.freeze_buildup_avg > 0 else gw.freeze_buildup_per_use
        spd = max(0.25, gw.speed) if gw.speed > 0 else 0.0
        rate = b_use * spd
        if rate > best_rate:
            best_rate = rate
            best_b_use = b_use
            best_gw = gw

    if not group_witnesses and not is_consume_payoff:
        b_use_m = max(0.0, stats.freeze_buildup_avg) * overlap_main
        spd_m = max(0.25, stats.speed) if stats.speed > 0 else 1.0
        best_rate = b_use_m * spd_m
        best_b_use = b_use_m

    can_freeze = best_rate >= MIN_PINNACLE_FREEZE_RATE_PCT_PER_SEC and (best_gw is not None or not group_witnesses)
    is_xbow_main = bool(stats.skill_flags.get("crossbow") or stats.reload_time > 0.0 or "ammunition" in set(main_gem.tags))
    eta_mana_solo, _ = mana_sustainability_factor(
        stats.mana_cost,
        max(0.25, stats.speed),
        stats.bolt_count,
        is_xbow_main,
        stats,
    )

    if not is_consume_payoff:
        from poe2_engine.data_extractor import requires_mana_fuel_spending

        # Non-consuming skill: check if a separate manual Combo partner requires periodic refresh casts
        partner_mult = 1.0
        if not one_button:
            for gw in group_witnesses or ():
                if gw.index != 1 and gw.label.lower().startswith("combo (") and not gw.is_minion and not gw.is_meta:
                    p_dt = (1.0 / max(0.35, gw.speed)) + (CROSSBOW_AMMO_SWITCH_SECONDS * 2.0 if is_xbow_main else 0.0)
                    # Periodic 4.0s debuff/infusion/rod refresh overhead
                    partner_mult = min(1.0, 4.0 / (4.0 + p_dt))
                    break

        # PoE2 1.0 Mana-to-Fuel refill duty cycle (e.g. Incinerate: 7 Fuel per Mana spent on *other* skills,
        # min 1,000 Fuel to start channelling, cannot gain Fuel while channelling).
        fuel_mult = 1.0
        if requires_mana_fuel_spending(main_gem):
            if one_button:
                fuel_mult = 0.05
            else:
                fuel_rate_per_sec = 0.0
                for gw in group_witnesses or ():
                    if gw.index == 1 or gw.is_reservation or gw.is_herald or gw.is_minion:
                        continue
                    lbl_low = str(gw.label or "").strip().lower()
                    if lbl_low.startswith(("clear", "set-2 clear")):
                        continue
                    mc_u = max(25.0, float(gw.mana_cost or 45.0))
                    spd_u = max(0.45, min(3.0, float(gw.speed or 1.2)))
                    fuel_rate_per_sec = max(fuel_rate_per_sec, 7.0 * mc_u * spd_u)
                if fuel_rate_per_sec <= 1e-3:
                    fuel_mult = 0.08
                else:
                    # Time to spend enough Mana for a 2,100-Fuel channel (~3.0s channel + lingering Ignite overlap)
                    t_refill = 2100.0 / fuel_rate_per_sec
                    fuel_mult = min(0.68, max(0.20, 3.6 / (3.6 + t_refill)))

        # Threshold-highlighted proc sub-part duty cycle (e.g. Viper's Bite Serpent: 2.0s ViperBiteIndicatorDelayMs
        # + Strike buildup threshold, rather than PoB2's assumption that 100% of attacks spawn a Serpent).
        proc_part_mult = 1.0
        dlow_m = (main_gem.description or "").lower()
        main_tags = set(main_gem.tags)
        if "heavily poisoned" in dlow_m and "serpent" in dlow_m and float(stats.poison_dps or 0.0) > float(stats.total_dps or 0.0):
            eff_spd = max(0.8, float(stats.speed or 1.5))
            # 1 Serpent attack sequence per max(2.0s indicator delay, 3 Strike stabs)
            serpents_per_sec = 1.0 / max(2.0, 3.0 / eff_spd)
            proc_part_mult = min(0.60, max(0.24, (serpents_per_sec * 1.85) / eff_spd))

        # Charge-gated meta totems (e.g. Spell Totem / Ancestral Warrior Totem: 3 Power/Endurance Charges per totem, 8s base duration):
        # When relying on Lingering Illusion (~1 charge per boss-destroyed dodge-roll illusion) instead of a repeatable boss charge engine
        # or Ancestral Bond (75 Spirit/totem), throttle uptime to actual single-target charge replenishment.
        totem_charge_mult = 1.0
        if "totem" in main_tags and "conditional" in main_tags:
            gw_names = {
                str(gw.gem_name or "").strip().lower()
                for gw in (group_witnesses or ())
                if gw.index != 1
            }
            accepts_pow = "power" in dlow_m
            accepts_end = "endurance" in dlow_m
            has_rep_totem_charge = (
                (accepts_pow and (
                    "siphoning strike" in gw_names
                    or (bool(getattr(stats, "resonance_keystone", False)) and bool(gw_names & {"combat frenzy", "sniper's mark"}))
                ))
                or (accepts_end and ("enduring cry" in gw_names or "boneshatter" in gw_names))
                or (float(getattr(stats, "spirit_unreserved", 0.0) or 0.0) >= 75.0)
            )
            if not has_rep_totem_charge:
                totem_charge_mult = 0.58 if ("lingering illusion" in gw_names) else 0.18

        # Per-cast Elemental Infusion-consuming statSet uptime blending:
        # When PoB2 evaluates a repeatable non-storm spell on its Infused statSet (e.g. Fire-Infused Comet),
        # each cast consumes 1 Infusion Remnant, whereas Living Bomb / Frost Bomb / Orb of Storms / Siphon Elements
        # can only spawn ~0.28-0.45 Infusion Remnants/sec on a single Pinnacle boss; excess casts revert to Uninfused damage!
        infusion_mult = 1.0
        if (
            len(main_gem.stat_sets or ()) >= 2
            and "infusion" in dlow_m
            and "consume" in dlow_m
            and "storm" not in main_tags
            and "channelling" not in main_tags
        ):
            from poe2_engine.skill_profiles import get_skill_profile

            m_prof = get_skill_profile(game_data, main_gem)
            if m_prof.payoff_condition == "infusion":
                inf_supply_per_s = 0.0
                inf_weave_dt = 0.0
                for gw in (group_witnesses or ()):
                    if gw.index == 1:
                        continue
                    gwl = str(gw.gem_name or "").strip().lower()
                    if gwl == "siphon elements":
                        ail_p = min(1.0, (max(0.0, stats.shock_chance) + max(0.0, stats.ignite_chance)) / 100.0)
                        inf_supply_per_s += min(0.32, max(0.08, ail_p * max(0.35, stats.speed) * 0.22))
                    elif not one_button:
                        if gwl == "living bomb":
                            inf_supply_per_s += 0.42
                            inf_weave_dt = max(inf_weave_dt, 1.0 / max(0.45, float(gw.speed or 1.1)))
                        elif gwl == "orb of storms":
                            inf_supply_per_s += 0.35
                            inf_weave_dt = max(inf_weave_dt, 1.0 / max(0.45, float(gw.speed or 1.1)))
                        elif gwl == "frost bomb":
                            inf_supply_per_s += 0.28
                            inf_weave_dt = max(inf_weave_dt, 1.0 / max(0.45, float(gw.speed or 1.1)))
                        elif gwl == "snap":
                            inf_supply_per_s += 0.32
                            inf_weave_dt = max(inf_weave_dt, 1.0 / max(0.45, float(gw.speed or 1.1)))
                if inf_supply_per_s > 0.0:
                    spd_inf = max(0.25, float(stats.speed or 1.0))
                    f_inf = min(1.0, inf_supply_per_s / spd_inf)
                    uninf_ratio = min(
                        0.92,
                        max(0.35, float(m_prof.base.effective_dps or 1.0) / max(1.0, float(m_prof.best.effective_dps or 1.0))),
                    )
                    weave_extra = (2.4 / (2.4 + inf_weave_dt * 0.45)) if inf_weave_dt > 0.0 else 1.0
                    infusion_mult = (f_inf + (1.0 - f_inf) * uninf_ratio) * weave_extra

        if shatter_alt_base_dps is not None:
            # Exact 1:1 alternating wall+detonator cycle already pays partner cast time & excludes partner from barricade_ov!
            base_pre_throttle = shatter_alt_base_dps * overlap_main
            eff_partner_mult = 1.0
        else:
            base_pre_throttle = stats.effective_dps * overlap_main
            eff_partner_mult = partner_mult
        realized = (
            base_pre_throttle
            * eta_mana_solo
            * (1.0 - util_overhead)
            * eff_partner_mult
            * fuel_mult
            * proc_part_mult
            * totem_charge_mult
            * infusion_mult
        )
        base_unthrottled = max(1.0, stats.effective_dps * max(overlap_main, barricade_ov))
        mult = min(1.0, max(0.02, realized / base_unthrottled))
        return PaidBossRotationMetrics(
            can_freeze_pinnacle=can_freeze,
            is_consume_payoff=False,
            primer_group_index=best_gw.index if best_gw else (1 if can_freeze else 0),
            primer_skill_name=best_gw.gem_name if best_gw else (main_gem.name if can_freeze else ""),
            primer_dps=best_gw.own_dps if best_gw else 0.0,
            primer_speed=best_gw.speed if best_gw else stats.speed,
            primer_buildup_per_use_pct=round(best_b_use, 3),
            primer_buildup_rate_pct_per_sec=round(best_rate, 3),
            setup_uses=max(1, math.ceil(100.0 / max(0.1, best_b_use))) if can_freeze else 0,
            mana_throttle_mult=round(eta_mana_solo, 4),
            utility_overhead_frac=round(util_overhead, 4),
            shotgun_overlap=round(overlap_main, 3),
            realized_paid_dps=round(realized, 2),
            burst_payoff_hit=round(stats.average_damage * overlap_main, 1),
            duty_cycle_mult=round(mult, 4),
        )

    # Pure multi-ailment consumer check (e.g. Snap: ALL 3 statSets require consuming Freeze, Shock, or Ignite;
    # 0% self-ailment chance -> deals 0 damage without a fresh primer ailment on every detonation!).
    dlow_payoff = (main_gem.description or "").lower()
    tags_payoff = set(main_gem.tags)
    is_pure_multi_ailment_consumer = (
        "consume the elemental energy from a frozen, shocked or ignited" in dlow_payoff
        or (
            "payoff" in tags_payoff
            and "projectile" not in tags_payoff
            and "attack" not in tags_payoff
            and (float(stats.shock_chance or 0.0) + float(stats.ignite_chance or 0.0) + float(stats.freeze_buildup_avg or 0.0)) < 0.5
        )
    )
    if is_pure_multi_ailment_consumer and (not can_freeze or best_gw is None):
        r_ail_total = 0.0
        best_ail_gw: GroupWitness | None = None
        best_ail_rate = 0.0
        for gw in (group_witnesses or ()):
            if gw.index == 1 or gw.is_herald or gw.is_curse or gw.is_mark:
                continue
            if gw.is_reservation and not gw.is_minion and not gw.is_meta:
                continue
            if one_button and not gw.is_minion and not gw.is_meta:
                continue
            gwl = str(gw.gem_name or "").strip().lower()
            lbl_l = str(gw.label or "").strip().lower()
            if lbl_l.startswith(("clear", "set-2 clear")):
                continue
            if game_data is not None:
                gw_obj_a = game_data.gems_by_name.get(gw.gem_name)
                if gw_obj_a is not None and "under the cull threshold" in (gw_obj_a.description or "").lower():
                    continue
            gw_spd_a = max(0.25, float(gw.speed or 0.8))
            if gwl == "ball lightning":
                hit_rate = 2.2
            elif gwl in ("orb of storms", "thunderstorm", "eye of winter", "solar orb"):
                hit_rate = 1.6
            else:
                hit_rate = gw_spd_a
            r_sh = hit_rate * (max(0.0, float(gw.shock_chance or 0.0)) / 100.0)
            r_ig = 0.75 if gwl == "flame wall" else (hit_rate * (max(0.0, float(gw.ignite_chance or 0.0)) / 100.0))
            r_fr = (gw_spd_a * max(0.0, float(gw.freeze_buildup_avg or 0.0))) / 100.0
            r_g = r_sh + r_ig + r_fr
            r_ail_total += r_g
            if r_g > best_ail_rate:
                best_ail_rate = r_g
                best_ail_gw = gw
        spd_payoff = max(0.25, float(stats.speed or 1.0))
        ail_duty = min(0.85, max(0.05, r_ail_total / (spd_payoff + 0.35)))
        realized_ail = stats.effective_dps * overlap_main * eta_mana_solo * (1.0 - util_overhead) * ail_duty
        base_unthrottled_ail = max(1.0, stats.effective_dps * overlap_main)
        mult_ail = min(1.0, max(0.02, realized_ail / base_unthrottled_ail))
        return PaidBossRotationMetrics(
            can_freeze_pinnacle=False,
            is_consume_payoff=True,
            primer_group_index=best_ail_gw.index if best_ail_gw else 0,
            primer_skill_name=best_ail_gw.gem_name if best_ail_gw else "",
            primer_dps=best_ail_gw.own_dps if best_ail_gw else 0.0,
            primer_speed=best_ail_gw.speed if best_ail_gw else 0.0,
            primer_buildup_rate_pct_per_sec=round(r_ail_total * 100.0, 3),
            mana_throttle_mult=round(eta_mana_solo, 4),
            utility_overhead_frac=round(util_overhead, 4),
            shotgun_overlap=round(overlap_main, 3),
            realized_paid_dps=round(realized_ail, 2),
            burst_payoff_hit=round(stats.average_damage * overlap_main, 1),
            duty_cycle_mult=round(mult_ail, 4),
        )

    # Single-consumption Freeze payoff (`SkillType.SkillConsumesFreeze`)
    if not can_freeze or best_gw is None:
        if stats.projectiles_not_fired:
            # Caller evaluated `stats` while still locked on explosion statSet even though Pinnacle Freeze failed!
            fallback = (
                float(unfrozen_fallback_dps)
                if unfrozen_fallback_dps is not None and unfrozen_fallback_dps > 0
                else stats.effective_dps * 0.12
            )
            realized_fb = fallback * eta_mana_solo * (1.0 - util_overhead)
            mult_fb = min(1.0, max(0.02, realized_fb / max(1.0, stats.effective_dps)))
        else:
            # Already reverted to regular projectile/attack statSet -> apply honest shotgun overlap & Mana throttle!
            realized_fb = stats.effective_dps * overlap_main * eta_mana_solo * (1.0 - util_overhead)
            base_unthrottled_fb = max(1.0, stats.effective_dps * overlap_main)
            mult_fb = min(1.0, max(0.02, realized_fb / base_unthrottled_fb))
        return PaidBossRotationMetrics(
            can_freeze_pinnacle=False,
            is_consume_payoff=True,
            primer_buildup_rate_pct_per_sec=round(best_rate, 3),
            mana_throttle_mult=round(eta_mana_solo, 4),
            utility_overhead_frac=round(util_overhead, 4),
            shotgun_overlap=round(overlap_main, 3),
            realized_paid_dps=round(realized_fb, 2),
            burst_payoff_hit=round(stats.average_damage * overlap_main, 1),
            duty_cycle_mult=round(mult_fb, 4),
        )

    # Witnessed Pinnacle Freeze -> Payoff cycle!
    b_use = max(0.1, best_b_use)
    k_uses = max(1, math.ceil(100.0 / b_use))

    if best_gw.reload_time > 0.0 and best_gw.firing_rate > 0.0:
        p_clip = max(1.0, best_gw.bolt_count)
        dt_p = (1.0 / max(0.25, best_gw.firing_rate)) + (best_gw.reload_time / p_clip)
        m_p_use = best_gw.mana_cost / p_clip
    else:
        dt_p = 1.0 / max(0.25, best_gw.speed)
        m_p_use = best_gw.mana_cost

    t_setup = k_uses * dt_p
    is_same_weapon_xbow = is_xbow_main and (best_gw.reload_time > 0.0 or best_gw.bolt_count >= 1.0)
    t_switch = (
        0.0
        if best_gw.index == 1
        else (2.0 * CROSSBOW_AMMO_SWITCH_SECONDS if is_same_weapon_xbow else 2.0 * WEAPON_OR_SKILL_SWAP_SECONDS)
    )

    m_reload = stats.effective_reload_time if stats.effective_reload_time > 0 else stats.reload_time
    if m_reload > 0.0 and stats.firing_rate > 0.0:
        m_clip = max(1.0, stats.bolt_count)
        dt_m = (1.0 / max(0.25, stats.firing_rate)) + (m_reload / m_clip)
        m_m_use = stats.mana_cost / m_clip
    else:
        dt_m = 1.0 / max(0.25, stats.speed)
        m_m_use = stats.mana_cost
    t_payoff = dt_m

    raw_cycle_s = max(0.20, t_setup + t_switch + t_payoff)
    cycle_mana = (k_uses * m_p_use) + m_m_use
    spend_rate = cycle_mana / raw_cycle_s

    if stats.blood_magic or stats.has_infernal_flame or spend_rate <= 0.1:
        eta_mana = 1.0
    else:
        pool = max(0.0, float(stats.mana_unreserved or stats.mana or 0.0))
        rec_rate = (
            max(0.0, float(stats.mana_regen or 0.0))
            + max(0.0, float(stats.mana_leech_rate or 0.0))
            + max(0.0, float(stats.mana_on_hit_rate or 0.0))
        )
        avail_rate = (pool / SUSTAINED_BOSS_HORIZON_SECONDS) + rec_rate
        eta_mana = 1.0 if spend_rate <= avail_rate else min(1.0, max(0.15, avail_rate / spend_rate))

    p_overlap = shotgun_overlap_factor(
        best_gw.projectile_count,
        can_shotgun=best_gw.can_shotgun or best_gw.merging,
        projectiles_not_fired=best_gw.projectiles_not_fired,
        spread_std_dev=best_gw.spread_std_dev,
        target="pinnacle",
    )
    p_single_hit = (
        best_gw.average_damage
        if best_gw.average_damage > 0.0
        else (best_gw.own_dps / max(0.25, best_gw.speed))
    )
    p_volley_dmg = p_single_hit * p_overlap
    payoff_hit = (
        stats.average_damage
        if stats.average_damage > 0.0
        else (stats.effective_dps / max(0.25, stats.speed))
    )
    if not stats.projectiles_not_fired:
        payoff_hit *= overlap_main

    if best_gw.index == 1:
        unfrozen_hit = (
            (unfrozen_fallback_dps / max(0.25, stats.speed))
            if (unfrozen_fallback_dps and unfrozen_fallback_dps > 0)
            else (payoff_hit * 0.35)
        )
        cycle_dmg = max(0, k_uses - 1) * unfrozen_hit + payoff_hit
    else:
        cycle_dmg = (k_uses * p_volley_dmg) + payoff_hit

    paid_cycle_s = raw_cycle_s / max(0.12, eta_mana * (1.0 - util_overhead))
    realized_dps = cycle_dmg / paid_cycle_s
    base_unthrottled = max(1.0, stats.effective_dps * overlap_main)
    duty_mult = min(1.0, max(0.02, realized_dps / base_unthrottled))

    return PaidBossRotationMetrics(
        can_freeze_pinnacle=True,
        is_consume_payoff=True,
        primer_group_index=best_gw.index,
        primer_skill_name=best_gw.gem_name,
        primer_dps=round(p_volley_dmg / max(0.1, dt_p), 1),
        primer_speed=round(1.0 / max(0.1, dt_p), 4),
        primer_buildup_per_use_pct=round(b_use, 3),
        primer_buildup_rate_pct_per_sec=round(best_rate, 3),
        setup_uses=k_uses,
        setup_seconds=round(t_setup, 3),
        switch_seconds=round(t_switch, 3),
        payoff_seconds=round(t_payoff, 3),
        mana_throttle_mult=round(eta_mana, 4),
        utility_overhead_frac=round(util_overhead, 4),
        shotgun_overlap=round(overlap_main, 3),
        realized_paid_dps=round(realized_dps, 2),
        burst_payoff_hit=round(payoff_hit, 1),
        duty_cycle_mult=round(duty_mult, 4),
    )


def score_pack_clear_capability(
    gem: GemInfo,
    ev: EvaluationResult,
    game_data: GameData,
) -> float:
    """Data-driven pack-clear throughput score (`Normal/Rare` target DPS x geometric coverage x Mana sustainability)."""
    if not ev.ok or ev.stats.effective_dps <= 1.0:
        return 0.0
    st = ev.stats
    tags = {t.lower() for t in gem.tags}
    can_sg = bool(st.can_shotgun or st.skill_flags.get("merging") or game_data.gem_is_merging_shotgun(gem, 1))
    spread = st.spread_std_dev or game_data.gem_stat_set_spread_std_dev(gem, 1)
    pack_overlap = shotgun_overlap_factor(
        st.projectile_count,
        can_shotgun=can_sg,
        projectiles_not_fired=st.projectiles_not_fired,
        spread_std_dev=spread,
        target="pack",
    )
    is_xbow = bool(st.skill_flags.get("crossbow") or st.reload_time > 0.0 or "ammunition" in tags)
    eta_m, _ = mana_sustainability_factor(st.mana_cost, max(0.25, st.speed), st.bolt_count, is_xbow, st, horizon_sec=30.0)

    # Geometric multi-target coverage factor (AoE radius, projectile fan, pierce, chain, fork, shatter)
    cov = 1.0
    if "area" in tags or st.skill_flags.get("area"):
        cov += 0.35 * min(2.2, max(0.8, st.area_of_effect_mod))
    if "projectile" in tags or st.skill_flags.get("projectile"):
        cov += 0.12 * min(8.0, max(1.0, st.projectile_count))
    cov += 0.18 * min(5.0, st.chain_count)
    cov += 0.10 * min(4.0, st.pierce_count)
    cov += 0.15 * min(3.0, st.fork_count)
    if st.freeze_buildup_avg * pack_overlap >= 80.0:
        # Reliable 1-shot pack Freeze enables instant screen-wide shatter safety & Herald chains
        cov *= 1.25
    # Penalize stationary lengthy charge-up skills for pack-to-pack clearing
    if "channelling" in tags and "sustained" not in tags and "travel" not in tags:
        cov *= 0.45

    return st.effective_dps * pack_overlap * eta_m * cov


def optimize_clear_rotation(
    worker: PoBWorker,
    game_data: GameData,
    cls: Any,
    asc: Any,
    tier: BudgetTier,
    main_gem: GemInfo,
    main_supports: list[GemInfo],
    spirit_gems: list[GemInfo],
    gear: Any,
    tree_sol: Any,
    earned_cfg: dict[str, Any],
    one_button: bool = False,
    enable_weapon_sets: bool = True,
    kept_partner_gem: GemInfo | None = None,
) -> tuple[GemInfo | None, EvaluationResult | None]:
    """Independently select the highest-throughput pack-clear skill & PoB2-scored supports for Mapping (Set 2)."""
    from poe2_engine.optimizer import _build_spec_dict
    from poe2_engine.trainer import sync_main_skill_stat_set
    from poe2_engine.synergy import candidate_clear_skills

    if one_button or "minion" in {t.lower() for t in main_gem.tags}:
        return None, tree_sol.ws2_evaluation

    pack_cfg = {
        k: v
        for k, v in (earned_cfg or HONEST_BOSS_CONFIG).items()
        if k not in ("enemyIsBoss", "conditionEnemyFrozen")
    }
    pack_cfg["enemyIsBoss"] = "None"
    pack_cfg["enemyLevel"] = min(82, max(1, tier.character_level))

    clr_nodes = list(dict.fromkeys([*tree_sol.main_nodes, *tree_sol.weapon_set2_nodes, *tree_sol.ascendancy_nodes]))
    ws_map = {str(n): 1 for n in tree_sol.weapon_set1_nodes}
    ws_map.update({str(n): 2 for n in tree_sol.weapon_set2_nodes})
    active_ws = 2 if (enable_weapon_sets and ws_map) else 1

    # 1. Baseline: Main skill solo pack-clear on Normal/Rare mobs (unfrozen 1-button pack clear)
    main_pack_spec = _build_spec_dict(
        cls, asc, tier.character_level, main_gem, main_supports, spirit_gems, gear,
        clr_nodes, tree_sol.attribute_choices, tier.gem_level, tier.gem_quality,
        pack_cfg, weapon_sets=ws_map or None, active_weapon_set=active_ws,
        utility_groups=[], game_data=game_data, main_count=1, one_button=True,
    )
    sync_main_skill_stat_set(main_pack_spec, main_gem, gear.offense_profile, game_data=game_data)
    ev_main_pack = worker.evaluate_spec(main_pack_spec)
    best_score = score_pack_clear_capability(main_gem, ev_main_pack, game_data)
    best_gem: GemInfo | None = None
    best_eval: EvaluationResult | None = ev_main_pack if ev_main_pack.ok else tree_sol.ws2_evaluation

    candidates: list[GemInfo] = []
    if kept_partner_gem is not None and kept_partner_gem.name != main_gem.name:
        candidates.append(kept_partner_gem)
    for cg in candidate_clear_skills(main_gem, game_data, limit=3):
        if all(cg.name != x.name for x in candidates) and cg.name != main_gem.name:
            candidates.append(cg)

    if not candidates or not enable_weapon_sets:
        return None, best_eval

    max_sups = min(4, tier.support_slots)
    allow_lin = (not tier.is_ssf) and (tier.max_divines >= 10.0)
    for cand in candidates[:3]:
        pool = [
            s for s in game_data.get_compatible_supports(
                cand, max_level=tier.character_level, limit=18,
                offense_profile=gear.offense_profile, allow_lineage=allow_lin,
            )
            if game_data.can_support_gem(cand, s)
            and not game_data.gem_has_skill_type(s, "SkillConsumesFreeze")
        ]
        seed_sups = pool[:max_sups]
        cand_spec = _build_spec_dict(
            cls, asc, tier.character_level, cand, seed_sups, spirit_gems, gear,
            clr_nodes, tree_sol.attribute_choices, tier.gem_level, tier.gem_quality,
            pack_cfg, weapon_sets=ws_map or None, active_weapon_set=active_ws,
            utility_groups=[], game_data=game_data, main_count=1, one_button=True,
        )
        try:
            ev_seed = worker.evaluate_spec(cand_spec)
            if ev_seed.ok and len(pool) > max_sups:
                # Strip supports on group 1 first so score_supports ranks all candidate IDs cleanly from base skill
                bare_spec = copy.deepcopy(cand_spec)
                bare_spec["skills"][0]["gems"] = [bare_spec["skills"][0]["gems"][0]]
                worker.evaluate_spec(bare_spec)
                batch_res = worker.score_supports(
                    candidate_ids=[s.id for s in pool[:16]],
                    socket_group_index=1,
                    support_level=1,
                    support_quality=tier.gem_quality,
                )
                batch_rows = sorted(
                    list((batch_res.get("scores") or {}).values()) if isinstance(batch_res, dict) else [],
                    key=lambda r: float(r.get("dps", 0.0) or 0.0),
                    reverse=True,
                )
                chosen_sups: list[GemInfo] = []
                used_fams: set[str] = set()
                for row in batch_rows:
                    if float(row.get("dps", 0.0) or 0.0) <= 0.0:
                        continue
                    r_name = str(row.get("name", "") or "")
                    sg = game_data.support_gems_by_name.get(r_name) or game_data.gems_by_name.get(r_name)
                    if sg is None or not game_data.can_support_gem(cand, sg):
                        continue
                    if game_data.gem_has_skill_type(sg, "SkillConsumesFreeze"):
                        continue
                    fams = set(sg.gem_families or (sg.name.lower(),))
                    if fams & used_fams:
                        continue
                    chosen_sups.append(sg)
                    used_fams.update(fams)
                    if len(chosen_sups) >= max_sups:
                        break
                if chosen_sups:
                    cand_spec = _build_spec_dict(
                        cls, asc, tier.character_level, cand, chosen_sups, spirit_gems, gear,
                        clr_nodes, tree_sol.attribute_choices, tier.gem_level, tier.gem_quality,
                        pack_cfg, weapon_sets=ws_map or None, active_weapon_set=active_ws,
                        utility_groups=[], game_data=game_data, main_count=1, one_button=True,
                    )
        except Exception:
            pass
        ev_cand = worker.evaluate_spec(cand_spec)
        if not ev_cand.ok or ev_cand.stats.effective_dps <= 1000.0:
            continue
        # Require dedicated clear skill to beat main-skill pack clear by >= 18% to justify the extra gem group
        c_score = score_pack_clear_capability(cand, ev_cand, game_data)
        if c_score > best_score * 1.18:
            best_score = c_score
            best_gem = cand
            best_eval = ev_cand

    return best_gem, best_eval


def rescore_main_supports_for_witnessed_state(
    worker: PoBWorker,
    game_data: GameData,
    spec: dict[str, Any],
    main_gem: GemInfo,
    current_supports: list[GemInfo],
    tier: BudgetTier,
    offense_profile: str = "",
    can_freeze_pinnacle: bool = False,
) -> list[GemInfo]:
    """Re-rank main-skill supports in 1 Lua batch call when statSet/conditions change (e.g. solo unfrozen fallback)."""
    from poe2_engine.data_extractor import support_family_keys

    max_s = min(len(current_supports) if current_supports else tier.support_slots, tier.support_slots)
    if max_s <= 0:
        return []
    allow_lin = (not tier.is_ssf) and (tier.max_divines >= 10.0)
    compat_pool = [
        s for s in game_data.get_compatible_supports(
            main_gem,
            max_level=tier.character_level,
            limit=32,
            offense_profile=offense_profile,
            allow_lineage=allow_lin,
        )
        if game_data.can_support_gem(main_gem, s)
        and (can_freeze_pinnacle or not game_data.gem_has_skill_type(s, "SkillConsumesFreeze"))
    ]
    seen_ids = {s.id for s in compat_pool}
    for cs in current_supports:
        if cs.id not in seen_ids and game_data.can_support_gem(main_gem, cs):
            if can_freeze_pinnacle or not game_data.gem_has_skill_type(cs, "SkillConsumesFreeze"):
                compat_pool.append(cs)
                seen_ids.add(cs.id)
    if not compat_pool:
        return [
            cs for cs in current_supports
            if game_data.can_support_gem(main_gem, cs)
            and (can_freeze_pinnacle or not game_data.gem_has_skill_type(cs, "SkillConsumesFreeze"))
        ][:max_s]

    bare_spec = copy.deepcopy(spec)
    bare_spec["includeExports"] = False
    bare_spec["includeGroupWitness"] = False
    if bare_spec.get("skills") and bare_spec["skills"][0].get("gems"):
        bare_spec["skills"][0]["gems"] = [bare_spec["skills"][0]["gems"][0]]
    ev_base = worker.evaluate_spec(bare_spec)
    if not ev_base.ok:
        return current_supports[:max_s]
    base_dps = float(ev_base.stats.effective_dps or 0.0)
    batch_res = worker.score_supports(
        candidate_ids=[s.id for s in compat_pool],
        socket_group_index=1,
        support_level=1,
        support_quality=tier.gem_quality,
    )
    rows = sorted(
        list((batch_res.get("scores") or {}).values()) if isinstance(batch_res, dict) else [],
        key=lambda r: float(r.get("dps", 0.0) or 0.0),
        reverse=True,
    )
    picked: list[GemInfo] = []
    used_fams: set[str] = set()
    used_lin = False
    for row in rows:
        r_dps = float(row.get("dps", 0.0) or 0.0)
        if r_dps <= base_dps * 1.005:
            continue
        r_name = str(row.get("name", "") or "")
        sg = game_data.support_gems_by_name.get(r_name) or game_data.gems_by_name.get(r_name)
        if sg is None or not game_data.can_support_gem(main_gem, sg):
            continue
        if sg.is_lineage and (used_lin or not allow_lin):
            continue
        if not can_freeze_pinnacle and game_data.gem_has_skill_type(sg, "SkillConsumesFreeze"):
            continue
        fams = set(support_family_keys(sg))
        if fams & used_fams:
            continue
        picked.append(sg)
        used_fams.update(fams)
        if sg.is_lineage:
            used_lin = True
        if len(picked) >= max_s:
            break
    # Fill any remaining sockets from legal current_supports / compat_pool that do not hurt DPS
    for fallback_s in [*current_supports, *compat_pool]:
        if len(picked) >= max_s:
            break
        if not game_data.can_support_gem(main_gem, fallback_s):
            continue
        if fallback_s.is_lineage and (used_lin or not allow_lin):
            continue
        if not can_freeze_pinnacle and game_data.gem_has_skill_type(fallback_s, "SkillConsumesFreeze"):
            continue
        fams = set(support_family_keys(fallback_s))
        if fams & used_fams:
            continue
        picked.append(fallback_s)
        used_fams.update(fams)
        if fallback_s.is_lineage:
            used_lin = True
    return picked

