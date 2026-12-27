"""Multi-objective build scoring, hard feasibility gates, and Top-N diversity selection."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from poe2_engine import official_credit as _official_credit
from poe2_engine.config import BudgetTier
from poe2_engine.data_extractor import GemInfo, load_game_constants
from poe2_engine.pob_runtime import EvaluationResult


def delivery_buffs(stats) -> set[str]:
    """Only automate a linked, reserved curse selected by the active PoB calculation."""
    buffs = {str(b).lower() for b in (getattr(stats, "active_buffs", None) or ())}
    if "blasphemy" in buffs and (
        getattr(stats, "cannot_apply_curses", False)
        or getattr(stats, "spirit_unreserved", 0) < 0
        or not any(name.lower() in buffs for name in getattr(stats, "blasphemy_curses", ()))
    ):
        buffs.discard("blasphemy")
    return buffs


PLAYSTYLE_ALIASES: dict[str, str] = {
    "sc": "softcore",
    "softcore": "softcore",
    "zoom": "softcore",
    # Legacy aliases: Balanced was merged into Softcore in v3.0
    "balanced": "softcore",
    "default": "softcore",
    "standard": "softcore",
    "hc": "hardcore",
    "hardcore": "hardcore",
}

PLAYSTYLE_INFO: dict[str, dict[str, str]] = {
    "softcore": {
        "label": "Softcore",
        "short": "Fast XP-Safe Farming & Boss Burst (≥98% Juiced T15, competent slam dodging)",
        "tooltip": "Optimizes for fast, comfortable Juiced T15 farming (XP-safe survival) and fast Pinnacle boss kills. Uses the same combat mechanics as Hardcore, expects competent mechanical dodging on big telegraphs, and rewards offence, crowd control, mobility, and defensive layers together.",
    },
    "hardcore": {
        "label": "Hardcore",
        "short": "Zero-Death Certified (explicit missed-dodge & recovery stress tests, all scenarios)",
        "tooltip": "Uses the same combat simulation as Softcore but enforces zero observed deaths across all dangerous map scenarios and Pinnacle encounters, plus deterministic missed-dodge + recovery stress tests.",
    },
}


def normalize_playstyle(playstyle: str | None) -> str:
    """Normalize playstyle aliases ('sc', 'softcore', 'hc', 'hardcore', legacy 'balanced') to canonical key."""
    if not playstyle:
        return "softcore"
    key = str(playstyle).strip().lower()
    if key not in PLAYSTYLE_ALIASES:
        raise ValueError(f"Unknown playstyle '{playstyle}'. Valid: softcore (sc), hardcore (hc)")
    return PLAYSTYLE_ALIASES[key]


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


def lasting_share(stats: Any) -> float:
    """Share of the damage that burns on while the player does something else."""
    total = float(getattr(stats, "effective_dps", 0.0) or 0.0)
    return max(0.0, min(1.0, float(getattr(stats, "total_dot_dps", 0.0) or 0.0) / total)) if total > 0 else 0.0


# Attack times until Oil Barrage can be used again: a start of 3.5, then an end animation stretched to 10 whose first
# 19.8% cannot be cancelled (client: spit.atl and channel_end_duration_as_%_of_use_time). A held button does not repeat.
OIL_BARRAGE_START, OIL_BARRAGE_USE = 3.5, 5.5


def realized_cycle_dps_multiplier(main_gem: GemInfo | None, pob_speed: float, lasting: float = 0.0) -> float:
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

    # 1. Hexblast: Curse cast (0.7s) + activation delay (1.5s) + 50% of Lv20 curse duration (7.4s / 2 = 3.70s) + Hexblast cast
    if mlow == "hexblast" or "half of the duration has expired" in desc_low:
        min_cycle_s = (0.7 + base_ct) / cast_spd_mult + 1.5 + 3.70
        return min(1.0, (1.0 / max(0.5, min_cycle_s)) / spd)

    # 2. Lightning Warp: requires 1 Ball Lightning (1.0s base) per Lightning Warp (0.5s base) on healthy targets
    if mlow == "lightning warp" or "ball lightning" in desc_low:
        return min(1.0, base_ct / (1.0 + base_ct))

    # 3. Corpse-only skills (Detonate Dead, Volatile Dead, Bitter Dead, Decompose, etc.):
    #    Unearth consumes corpses in PoE2 (it does NOT create them), so corpse-only skills have 0 lone-boss cycle!
    from .rotation_optimizer import requires_corpse as _req_corpse
    if _req_corpse(main_gem):
        return 0.0

    # Oil Barrage: three shots per use. PoB counts one shot per attack.
    if mlow == "oil barrage":
        return 3 / OIL_BARRAGE_USE

    # Orb of Storms: a single orb that fires a bolt every four seconds. Rule orb_of_storms_cast_trigger pays no other bolt.
    if mlow == "orb of storms":
        return min(1.0, 0.25 / spd)

    # 4b. Plasma Blast: mandatory ~2.0s unscalable full-charge window + shot/reload cycle in PoE2
    #     (PoB2 1.0 currently divides AverageDamage by raw Crossbow attack rate without the charge period.)
    if mlow == "plasma blast" or "lengthy charging period to fire" in desc_low:
        min_cycle_s = 2.0 + (1.0 / spd)
        return min(1.0, (1.0 / max(0.5, min_cycle_s)) / spd)

    # 4c. Cooldown-gated Trap / Hazard skills whose secondary detonation sub-skill omits the parent throw cooldown in PoB2
    gem_cd = float(getattr(main_gem, "cooldown", 0.0) or (6.0 if "trap" in tags else 0.0))
    if gem_cd > 0.0 and not ({"TrapTool", "Trap"} & set(getattr(main_gem, "weapon_types", None) or ())) and ("trap" in tags or spd > (1.5 / gem_cd)):
        return min(1.0, (1.0 / gem_cd) / spd)

    # 4d. Channel-release stage skills (Flameblast 0.6s end anim after ChannelTime, Snipe timed bow release, Worldcutter):
    #     engine_bridge.lua already divides TotalDPS by PoB2 ChannelTime; here account for the 0.60s release animation lock.
    if mlow == "flameblast":
        stages = max(1, int(getattr(main_gem, "max_stages", 10) or 10))
        chan_s = max(0.49, stages / spd)  # PoE2 1.0.1 base_minimum_channel_time_ms = 490
        rate = min(1.0, chan_s / (chan_s + 0.60))
        return rate + (1.0 - rate) * lasting  # the Ignite outlasts the release
    if mlow in ("snipe", "worldcutter") or ("channelling" in tags and "stages" in tags and "sustained" not in tags):
        min_cycle_s = (3.0 / spd) + 0.60
        return min(1.0, (1.0 / max(0.6, min_cycle_s)) / spd)

    # 5. Patch-agnostic Glory / Combo / 3-Charge 'conditional' finishers
    #    (Exempt persistent totems like Spell Totem / Ancestral Warrior Totem which fire continuously once summoned.)
    if "conditional" in tags and "totem" not in tags:
        return 0.35

    # 6. Patch-agnostic PoE2 'payoff' skills (require setup ailment/freeze/shock before payoff)
    if "payoff" in tags:
        return 0.72

    return 1.0


# PoE2 1.0.1 Crossbow *AmmoPlayer gems that lack MirageArcherCanUse on their primary GrantedEffect.
_MIRAGE_INCOMPATIBLE_CROSSBOW_GEMS = frozenset({
    "armour piercing rounds",
    "compose requiem",
    "fragmentation rounds",
    "galvanic rounds",
    "galvanic shards",
    "graven stakes",
    "ice shards",
    "incendiary shot",
    "shockburst rounds",
    "shockburst shards",
})


def _mirage_deadeye_ceiling_multiplier(stats: Any, group_witnesses: Any = None) -> float:
    """Conservative experimental ceiling for Mirage Deadeye from a non-empty secondary-skill witness.

    Never pays on an empty Mirage Deadeye socket group and never blindly multiplies main-skill DPS by 1.25x.
    Uses `1 + (secondary_witness_dps * min(1, duration / cooldown)) / main_effective_dps` when a non-empty
    Mirage Deadeye socket group with witnessed secondary DPS is present; returns `1.0` otherwise.
    """
    main_dps = float(getattr(stats, "effective_dps", 0.0) or 0.0)
    if main_dps <= 0.0:
        return 1.0
    witnesses = group_witnesses if group_witnesses is not None else getattr(stats, "group_witnesses", None)
    if not witnesses:
        return 1.0
    best_added_dps = 0.0
    for w in witnesses:
        if getattr(w, "enabled", True) is False:
            continue
        gem_low = str(getattr(w, "gem_name", "") or "").strip().lower()
        lbl_low = str(getattr(w, "label", "") or "").strip().lower()
        gems = [str(g).strip() for g in (getattr(w, "gems", None) or ()) if str(g).strip()]
        gems_low = [g.lower() for g in gems]
        is_md = gem_low == "mirage deadeye" or lbl_low.startswith("mirage deadeye") or "mirage deadeye" in gems_low
        if not is_md:
            continue
        # Reject empty Mirage Deadeye groups and incompatible primary-lacking *AmmoPlayer crossbow gems.
        payload_gems = [g for g in gems_low if g != "mirage deadeye"]
        if not payload_gems or any(g in _MIRAGE_INCOMPATIBLE_CROSSBOW_GEMS for g in payload_gems):
            continue
        sec_dps = float(getattr(w, "own_dps", 0.0) or 0.0)
        if sec_dps <= 0.0:
            continue
        dur = float(getattr(w, "duration", 0.0) or 0.0)
        cd = float(getattr(w, "cooldown", 0.0) or 0.0)
        uptime = min(1.0, dur / cd) if (dur > 0.0 and cd > 0.0) else 0.50  # Lv20 client baseline: 5s / 10s
        best_added_dps = max(best_added_dps, sec_dps * uptime)
    if best_added_dps <= 0.0:
        return 1.0
    return 1.0 + (best_added_dps / main_dps)


def _mirage_archer_ceiling_multiplier(stats: Any, group_witnesses: Any = None) -> float:
    """Conservative experimental ceiling for Projected Mirage / Mirage Archer from a non-empty secondary witness.

    Zero on empty Mirage groups, zero when Blink replaces Dodge Roll, never applied to map packs,
    and never blindly multiplies main-skill DPS by 1.28x.
    """
    main_dps = float(getattr(stats, "effective_dps", 0.0) or 0.0)
    if main_dps <= 0.0:
        return 1.0
    buffs_low = {str(b).lower() for b in (getattr(stats, "active_buffs", None) or ())}
    if "blink" in buffs_low:
        return 1.0
    witnesses = group_witnesses if group_witnesses is not None else getattr(stats, "group_witnesses", None)
    if not witnesses:
        return 1.0
    best_added_dps = 0.0
    for w in witnesses:
        if getattr(w, "enabled", True) is False:
            continue
        ge_id = str(getattr(w, "granted_effect_id", "") or "").strip()
        gem_id = str(getattr(w, "gem_id", "") or "").strip()
        gem_low = str(getattr(w, "gem_name", "") or "").strip().lower()
        lbl_low = str(getattr(w, "label", "") or "").strip().lower()
        gems = [str(g).strip() for g in (getattr(w, "gems", None) or ()) if str(g).strip()]
        gems_low = [g.lower() for g in gems]
        is_ma = (
            ge_id == "MetaMirageArcherPlayer"
            or gem_id == "Metadata/Items/Gems/SkillGemMirageArcher"
            or gem_low in ("mirage archer", "projected mirage")
            or lbl_low.startswith(("mirage archer", "projected mirage"))
            or "mirage archer" in gems_low
            or "projected mirage" in gems_low
        )
        if not is_ma:
            continue
        # Reject empty Projected Mirage groups and incompatible primary-lacking *AmmoPlayer crossbow gems.
        payload_gems = [g for g in gems_low if g not in ("mirage archer", "projected mirage")]
        if not payload_gems or any(g in _MIRAGE_INCOMPATIBLE_CROSSBOW_GEMS for g in payload_gems):
            continue
        sec_dps = float(getattr(w, "own_dps", 0.0) or 0.0)
        if sec_dps <= 0.0:
            continue
        dur = float(getattr(w, "duration", 0.0) or 0.0)
        cd = float(getattr(w, "cooldown", 0.0) or 0.0)
        uptime = min(1.0, dur / cd) if (dur > 0.0 and cd > 0.0) else 0.60  # Lv20 Q0 client baseline: 6.0s / 10.0s
        best_added_dps = max(best_added_dps, sec_dps * uptime)
    if best_added_dps <= 0.0:
        return 1.0
    return 1.0 + (best_added_dps / main_dps)


def _fire_spell_on_hit_ceiling_multiplier(
    main_gem: GemInfo | None,
    stats: Any,
    group_witnesses: Any = None,
) -> float:
    """Conservative experimental ceiling for Fire Spell on Melee Hit (`MetaCastFireSpellOnHitPlayer`).

    Requires an actual melee attack activator AND a non-empty `MetaCastFireSpellOnHitPlayer` witness
    with a triggered Fire Spell (`trigger_rate > 0`, `own_dps > 0`). Zero on empty/non-melee groups,
    never applied to map packs, and never blindly multiplies main-skill DPS by 1.15x.
    """
    main_dps = float(getattr(stats, "effective_dps", 0.0) or 0.0)
    if main_dps <= 0.0:
        return 1.0
    # PoE2 1.0.1 ActiveSkill#1004 (`Fire Spell on Melee Hit`) & CalcTriggers.lua:389: melee attacks ONLY.
    m_tags = {str(t).lower() for t in (getattr(main_gem, "tags", None) or ())} if main_gem is not None else set()
    s_flags = getattr(stats, "skill_flags", None) or {}
    is_melee_attack = (
        ("melee" in m_tags and "attack" in m_tags)
        or (bool(s_flags.get("melee")) and bool(s_flags.get("attack")))
    )
    if not is_melee_attack:
        return 1.0
    witnesses = group_witnesses if group_witnesses is not None else getattr(stats, "group_witnesses", None)
    if not witnesses:
        return 1.0
    best_added_dps = 0.0
    for w in witnesses:
        if getattr(w, "enabled", True) is False:
            continue
        ge_id = str(getattr(w, "granted_effect_id", "") or "").strip()
        gem_id = str(getattr(w, "gem_id", "") or "").strip()
        gem_low = str(getattr(w, "gem_name", "") or "").strip().lower()
        lbl_low = str(getattr(w, "label", "") or "").strip().lower()
        gems = [str(g).strip() for g in (getattr(w, "gems", None) or ()) if str(g).strip()]
        gems_low = [g.lower() for g in gems]
        is_fsoh = (
            ge_id == "MetaCastFireSpellOnHitPlayer"
            or gem_id == "Metadata/Items/Gems/SkillGemCastFireSpellOnHit"
            or gem_low in ("fire spell on hit", "fire spell on melee hit")
            or lbl_low.startswith(("fire spell on hit", "fire spell on melee hit"))
            or "fire spell on hit" in gems_low
            or "fire spell on melee hit" in gems_low
        )
        if not is_fsoh:
            continue
        # Reject empty groups (must contain a socketed Fire Spell alongside the meta gem).
        if len(gems_low) < 2 or not any(g not in ("fire spell on hit", "fire spell on melee hit") for g in gems_low):
            continue
        trig_rate = float(getattr(w, "trigger_rate", 0.0) or 0.0)
        if trig_rate <= 0.0:
            continue
        own_dps = float(getattr(w, "own_dps", 0.0) or 0.0)
        avg_dmg = float(getattr(w, "average_damage", 0.0) or 0.0)
        if own_dps <= 0.0 and avg_dmg <= 0.0:
            continue
        if own_dps > 0.0 and avg_dmg > 0.0:
            added = min(own_dps, avg_dmg * trig_rate)
        elif own_dps > 0.0:
            added = own_dps
        else:
            added = avg_dmg * trig_rate
        best_added_dps = max(best_added_dps, added)
    if best_added_dps <= 0.0:
        return 1.0
    return 1.0 + (best_added_dps / main_dps)


def honest_meta_dps_multiplier(
    main_gem: GemInfo | None,
    stats: Any,
    group_witnesses: Any = None,
    *,
    for_pack: bool = False,
) -> float:
    """Apply conservative, data-driven uptime/trigger multipliers for PoB2-unthrottled Meta/Mirage skills.

    - Projected Mirage / Mirage Deadeye / Fire Spell on Melee Hit are exported with includeInFullDPS=False;
      experimental credit uses non-empty secondary/triggered witnesses on bosses only (never map packs).
    - Cast on Critical / Cast on Elemental Ailment throttle PoB2's self-cast payload DPS by actual
      crit / ailment readiness so low-crit or low-ailment builds cannot cheat CoC/CoEA Comet DPS.
    """
    mult = 1.0
    # PoB2 #2589+ natively computes PoE2 Meta Energy / SkillTriggerRate throttling; skip legacy
    # manual crit/ailment throttling when PoB2 already reported a real trigger rate.
    native_trig_rate = float(getattr(stats, "skill_trigger_rate", 0.0) or 0.0)
    if main_gem is not None and native_trig_rate <= 0.0:
        mlow = main_gem.name.lower()
        if mlow == "cast on critical":
            crit_c = max(0.0, float(getattr(stats, "crit_chance", 0.0) or 0.0))
            mult *= min(1.0, max(0.20, crit_c / 35.0))
        elif mlow == "cast on elemental ailment":
            ail_c = max(
                float(getattr(stats, "shock_chance", 0.0) or 0.0),
                float(getattr(stats, "ignite_chance", 0.0) or 0.0),
                float(getattr(stats, "freeze_chance", 0.0) or 0.0),
            )
            mult *= min(1.0, max(0.25, ail_c / 40.0))

    buffs_low = {str(b).lower() for b in (getattr(stats, "active_buffs", None) or [])}
    # Each of these is an uptime estimate gated by its registry rule (boss scope only, never map packs).
    from .official_credit import allowed

    def _name_credit(rule_id: str, actor: str, amount: float) -> bool:
        return allowed(rule_id, "uptime_multiplier", actor=actor, action="boss_dps", amount=amount, source="scoring")

    if not for_pack:
        if "mirage archer" in buffs_low or "projected mirage" in buffs_low:
            ma_ceiling = _mirage_archer_ceiling_multiplier(stats, group_witnesses)
            if ma_ceiling > 1.0 and _name_credit("mirage_archer_uptime_credit", "Projected Mirage", ma_ceiling):
                mult *= ma_ceiling
        if "mirage deadeye" in buffs_low:
            md_ceiling = _mirage_deadeye_ceiling_multiplier(stats, group_witnesses)
            if md_ceiling > 1.0 and _name_credit("mirage_deadeye_uptime_credit", "Mirage Deadeye", md_ceiling):
                mult *= md_ceiling
        if "fire spell on hit" in buffs_low or "fire spell on melee hit" in buffs_low or any(
            getattr(w, "granted_effect_id", "") == "MetaCastFireSpellOnHitPlayer"
            for w in (group_witnesses if group_witnesses is not None else getattr(stats, "group_witnesses", None) or ())
        ):
            fsoh_ceiling = _fire_spell_on_hit_ceiling_multiplier(main_gem, stats, group_witnesses)
            if fsoh_ceiling > 1.0 and _name_credit("fire_spell_on_hit_trigger_credit", "Fire Spell on Melee Hit", fsoh_ceiling):
                mult *= fsoh_ceiling
        # PoE2 Shard Scavenger (GE[431], SS[540], shard_scavenger.lua): consuming Freeze, Shock, Ignite,
        # or Fully Broken Armour on a Crossbow build grants a 3.0 s zero-bolt-consumption buff on a
        # 6.05 s @L20 internal cooldown (absolute Q0 uptime ceiling = 3.0 / 6.05 = 49.59%, boss only).
        if "shard scavenger" in buffs_low and main_gem is not None:
            fr_rate = float(getattr(stats, "firing_rate", 0.0) or 0.0)
            eff_spd = float(getattr(stats, "speed", 0.0) or 0.0)
            rel_t = float(getattr(stats, "reload_time", 0.0) or 0.0)
            dlow = (main_gem.description or "").lower()
            from poe2_engine.skill_profiles import get_skill_profile

            payoff_c = get_skill_profile(None, main_gem).payoff_condition
            wits_ss = group_witnesses if group_witnesses is not None else getattr(stats, "group_witnesses", None) or ()
            consumes_state = (
                payoff_c in ("freeze", "shock", "ignite", "armour_break")
                or bool(getattr(stats, "consumes_freeze", False))
                or any(
                    p in dlow
                    for p in (
                        "consumes freeze", "consume freeze", "frozen enemy",
                        "consumes shock", "consumes ignite",
                        "fully broken armour", "broken armour", "consumes armour",
                    )
                )
                or any(
                    getattr(w, "consumes_freeze", False)
                    or getattr(w, "consumes_shock", False)
                    or getattr(w, "consumes_ignite", False)
                    or getattr(w, "consumes_armour_break", False)
                    for w in wits_ss
                )
            )
            if consumes_state and rel_t > 0.0 and fr_rate > eff_spd > 0.0:
                reload_lift = min(0.65, (fr_rate / eff_spd) - 1.0)
                q0_ceiling = 3.0 / 6.05
                ss_mult = 1.0 + q0_ceiling * reload_lift
                if _name_credit("shard_scavenger_reload_lift", "Shard Scavenger", ss_mult):
                    mult *= ss_mult
    return mult


def life_flask_rate(stats: Any) -> float:
    """Life per second of the worn flask over a fight of a minute, without new charges."""
    if getattr(stats, "recovery_flasks", None) is None:
        return 0.0
    from .sim import _recovery_flask

    flask = _recovery_flask(stats, "life")
    return min(flask.amount / flask.duration, flask.amount * flask.capacity / flask.cost / 60.0)


def score_evaluation(
    result: EvaluationResult,
    tier: BudgetTier,
    main_gem: GemInfo,
    estimated_divines: float,
    campaign_mode: bool = False,
    combo_rotation_mult: float = 1.0,
    playstyle: str = "softcore",
) -> BuildScore:
    """Compute hard constraints + multi-objective scores from honest PoB2 stats."""
    ps = normalize_playstyle(playstyle)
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

    chaos_floor = tier.target_min_chaos_res
    chaos_weight = 0.12
    if ps == "hardcore":
        chaos_floor = min(75.0, max(chaos_floor + 20.0, 45.0))
        chaos_weight = 0.55
    is_chaos_immune = (
        bool(getattr(s, "chaos_immune", False))
        or float(getattr(s, "chaos_max_hit", 0.0) or 0.0) >= 1e8
    )
    if not campaign_mode and not is_chaos_immune and s.chaos_res < chaos_floor:
        short = chaos_floor - s.chaos_res
        violations.append(f"Chaos Res {s.chaos_res:.0f}% < {chaos_floor:.0f}%")
        penalty += short * chaos_weight

    if s.spirit_unreserved < 0:
        violations.append(f"Spirit over-reserved ({s.spirit_unreserved:.0f})")
        penalty += abs(s.spirit_unreserved) * 1.5

    # Standing out-of-combat sustain: never promote builds that passively bleed out in town/between packs (e.g. Eternal Rage + Berserk degen)
    if s.life > 1.0 and s.life_regen < -1.0:
        violations.append(f"Net standing Life degen ({s.life_regen:.0f}/s)")
        penalty += min(95.0, 25.0 + abs(s.life_regen) * 0.5)
    if s.energy_shield > 10.0 and s.es_regen < -1.0:
        violations.append(f"Net standing ES degen ({s.es_regen:.0f}/s)")
        penalty += min(95.0, 25.0 + abs(s.es_regen) * 0.5)

    attr_short_total = 0.0
    attr_slope_pen = 0.0
    for aname, have, req in (
        ("Str", s.str_val, s.req_str),
        ("Dex", s.dex_val, s.req_dex),
        ("Int", s.int_val, s.req_int),
    ):
        if req > have:
            short = req - have
            violations.append(f"{aname} {have:.0f} < req {req:.0f}")
            attr_short_total += short
            attr_slope_pen += short * 2.5 + max(0.0, short - 15.0) * 1.5
    if attr_short_total > 0.0:
        # Hard feasibility gate: an illegal build that cannot equip its gear or cast its skills
        # must never outrank a legal build, while preserving a steep gradient for SA/repair.
        attr_base_gate = 45.0 if campaign_mode else 110.0
        penalty += attr_base_gate + attr_slope_pen

    from poe2_engine.rotation_optimizer import merged_ignite, shotgun_overlap_factor, with_all_parts

    s, combo_rotation_mult = with_all_parts(s, main_gem, getattr(result, "group_witnesses", None), combo_rotation_mult)
    sg_overlap = shotgun_overlap_factor(
        s.projectile_count,
        can_shotgun=bool(not getattr(s, "projectiles_not_fired", False) and (getattr(s, "can_shotgun", False) or s.skill_flags.get("merging"))),
        projectiles_not_fired=bool(getattr(s, "projectiles_not_fired", False)),
        spread_std_dev=float(getattr(s, "spread_std_dev", 0.0) or 0.0),
        target="pinnacle",
        main_gem=main_gem,
    )
    raw_skill_cycle = realized_cycle_dps_multiplier(main_gem, s.speed, lasting_share(s))
    # Avoid double-penalizing 'payoff' skills when either firing regular unfrozen projectiles or using exact witnessed duty cycle
    if (
        main_gem is not None
        and "payoff" in set(main_gem.tags)
        and raw_skill_cycle == 0.72
        and (
            (not getattr(s, "projectiles_not_fired", False) and bool(getattr(s, "can_shotgun", False)))
            or float(combo_rotation_mult) != 1.0
        )
    ):
        raw_skill_cycle = 1.0
    if s.skill_flags.get("paid_contact_cycle"):
        raw_skill_cycle = sg_overlap = 1.0  # as in the simulator, the measured cycle holds both
    dot_dps_score = max(0.0, min(s.effective_dps, max(0.0, float(getattr(s, "total_dot_dps", 0.0) or 0.0) - merged_ignite(s, sg_overlap))))
    hit_dps_score = max(0.0, s.effective_dps - dot_dps_score)
    spd_after_hit = float(getattr(s, "speed_after_hit", 1.0) or 1.0)
    if spd_after_hit < 0.9999:
        from .official_credit import allowed as _score_allowed
        if not _score_allowed("not_hit_recently_share", "gaps", actor="of Ulaman", action="score_dps", source="scoring"):
            hit_dps_score *= max(0.25, spd_after_hit)
    shotgun_adjusted_dps = hit_dps_score * sg_overlap + dot_dps_score
    cycle_mult = (
        raw_skill_cycle
        * max(0.0, min(1.0, float(combo_rotation_mult)))
        * honest_meta_dps_multiplier(main_gem, s, group_witnesses=getattr(result, "group_witnesses", None))
    )
    realized_dps = shotgun_adjusted_dps * cycle_mult

    if s.effective_dps <= 1.0:
        violations.append("Zero effective DPS (skill/weapon mismatch or unconfigured)")
        penalty += 250.0
    elif not campaign_mode and realized_dps < tier.target_min_dps * 0.05:
        floor_dps = tier.target_min_dps * 0.05
        violations.append(f"Very low DPS {realized_dps:.0f} < {floor_dps:.0f}")
        penalty += 60.0 * (1.0 - realized_dps / max(1.0, floor_dps))

    mom_frac = min(1.0, max(0.0, float(getattr(s, "mind_over_matter_pct", 0.0) or 0.0) / 100.0))
    unreserved_mana = max(0.0, float(getattr(s, "mana_unreserved", 0.0) or 0.0))
    # Anti-synergy check: Chaos Inoculation (1 Life) + Mind Over Matter WITHOUT Eldritch Battery (ES > 100).
    # In PoE2, Damage hits Energy Shield BEFORE Mana/Life, so MoM behind 1 Life protects 0 ES while halving Mana Recovery Rate!
    is_ci_mom_no_eb = bool(getattr(s, "chaos_immune", False) and mom_frac >= 0.50 and s.energy_shield > 100.0)
    is_infernal_flame_mom = bool(getattr(s, "has_infernal_flame", False) and mom_frac >= 0.50)
    if is_infernal_flame_mom:
        mom_mana = 0.0
        violations.append("Infernal Flame + Mind Over Matter removes Mana pool while halving recovery")
        penalty += 42.0
    elif is_ci_mom_no_eb:
        mom_mana = 0.0
        violations.append("CI + Mind Over Matter without Eldritch Battery halves Mana Recovery to protect 1 Life")
        penalty += 38.0
    else:
        mom_mana = 0.0 if getattr(s, "has_infernal_flame", False) else (unreserved_mana * mom_frac)
    # Lethal CI + ES-Bypass check (e.g. Heavy Buffer '5% of Damage taken bypasses Energy Shield' with 1 Life -> PhysMaxHit = 20, TotalEHP = 54!)
    if is_chaos_immune and s.life <= 1.5 and s.energy_shield >= 1000.0 and s.phys_max_hit < 250.0:
        violations.append(f"Lethal ES-bypass with Chaos Inoculation (PhysMaxHit {s.phys_max_hit:.0f} with 1 Life)")
        penalty += 180.0
    # Match sim.py _effective_max_life: use unreserved Life when positive and <= max Life (e.g. Beidat's Gaze/Will).
    raw_life = float(s.life)
    lu = float(getattr(s, "life_unreserved", 0.0) or 0.0)
    eff_life = lu if 0.0 < lu <= raw_life else raw_life
    pool = eff_life + s.energy_shield + mom_mana
    min_pool = 200.0 if campaign_mode else (3000.0 if ps == "hardcore" else 1800.0)
    if pool < min_pool:
        violations.append(f"Low Effective Pool ({pool:.0f} < {min_pool:.0f})")
        short_frac = (min_pool - pool) / max(1.0, min_pool)
        penalty += (60.0 if ps == "hardcore" else 35.0) * (0.4 + 0.6 * short_frac)

    gc = load_game_constants()
    deflect_chance_cap = float(gc.get("deflectChanceCap", 95.0))
    base_deflect_eff = float(gc.get("baseDeflectEffect", 40.0))
    max_deflect_eff = float(gc.get("maxDeflectEffect", 100.0))
    base_es_delay = float(gc.get("baseEsRechargeDelay", 4.0))

    # Honest Stagger Defense (e.g. Chronomancer Phased Form 30% / 4s delayed hit):
    # PoB2's raw phys_max_hit / min_ele_max_hit / total_ehp overstate survival by 1 / (1 - stagger_pct)
    # before the delayed echo lands. Cap raw PoB stagger inflation to a modest honest credit here
    # while letting sim.py reward genuine stagger + recovery survival in real time.
    stagger_frac = min(0.75, max(0.0, float(getattr(s, "stagger_delay_pct", 0.0) or 0.0) / 100.0))
    if stagger_frac > 0.0:
        if bool(getattr(s, "stagger_is_dot", False)):
            honest_stagger_red = min(0.12, stagger_frac * 0.40)
        else:
            honest_stagger_red = min(0.10, stagger_frac * 0.25)
        stagger_adj = (1.0 - stagger_frac) / max(0.75, 1.0 - honest_stagger_red)
    else:
        stagger_adj = 1.0

    # PoE2 Deflection is ALREADY inside PoB2 TotalEHP; do NOT double-count Evade/Block RNG toward Max Hit!
    # In Hardcore, Max Hit floors are strictly un-deflected (no RNG bypass). In Balanced/Softcore, allow a
    # modest reliability-weighted Deflection factor using live PoB2 caps (`constants.json`).
    deflect_eff = float(s.deflect_effect) if float(getattr(s, "deflect_effect", 0.0) or 0.0) > 0.0 else base_deflect_eff
    eff_deflect_chance = float(s.deflect_after_hit) if getattr(s, "deflect_after_hit", None) is not None else float(s.deflect_chance)
    deflect_frac = (min(deflect_chance_cap, max(0.0, eff_deflect_chance)) / 100.0) * (
        min(max_deflect_eff, max(0.0, deflect_eff)) / 100.0
    )
    deflect_rel = 0.0 if ps == "hardcore" else 0.55
    deflect_mh_mult = 1.0 / max(0.65, 1.0 - deflect_frac * deflect_rel)
    eff_phys_max_hit = s.phys_max_hit * stagger_adj * deflect_mh_mult
    eff_ele_max_hit = s.min_ele_max_hit * stagger_adj * deflect_mh_mult
    eff_total_ehp = s.total_ehp * stagger_adj
    if s.evasion_after_hit != 1.0 or s.damage_taken_after_hit != 1.0:
        # Total EHP and Max Hit against repeated hits meet the character after a hit (BeenHitRecently / DeflectedRecently).
        # Strip temporary pre-hit reductions (Vow of Naoma -20%, Mods[10816] -35%, Bait and Switch AlwaysDeflect).
        from .sim import _HitRecently
        evade = min(0.95, max(0.0, s.evade_chance / 100.0))
        after = _HitRecently(s, evade, 0.0).hit
        eff_total_ehp *= (1.0 - evade) / max(0.05, 1.0 - after[0]) / max(0.05, after[2])
        if after[2] > 1.0:
            eff_phys_max_hit /= after[2]
            eff_ele_max_hit /= after[2]
    if is_ci_mom_no_eb and pool > 0.0:
        # Strip phantom Mana-behind-1-Life inflation from PoB2 MaxHit / TotalEHP on non-EB CI builds
        raw_pool_with_mana = max(pool, eff_life + s.energy_shield + unreserved_mana * mom_frac)
        ci_mom_strip = min(1.0, pool / max(1.0, raw_pool_with_mana))
        eff_phys_max_hit *= ci_mom_strip
        eff_ele_max_hit *= ci_mom_strip
        eff_total_ehp *= ci_mom_strip

    # Enfeeble: PoB2 gives it nothing in TotalEHP or MaxHitTaken. Temporal Chains does not change the size of a hit.
    # Check per-curse `blasphemy_curses` so manual Enfeeble does NOT inherit unrelated Blasphemy delivery,
    # and apply SupportBlasphemyPlayer's -41% less Curse Effect (0.59x @ L20) when Blasphemy-delivered.
    buffs_low_sc = delivery_buffs(s)
    blasp_curses_sc = {
        str(c).strip().lower() for c in (getattr(s, "blasphemy_curses", None) or ()) if c
    }
    if not getattr(s, "cannot_apply_curses", False):
        if "enfeeble" in buffs_low_sc:
            enf_via_blasp = ("blasphemy" in buffs_low_sc) and (
                ("enfeeble" in blasp_curses_sc) or (not blasp_curses_sc)
            )
            def_curse_up = (
                0.59
                if enf_via_blasp
                else (0.75 if "hand of chayula" in buffs_low_sc else 0.45)
            )
            enf_mh_mult = 1.0 / max(0.75, 1.0 - 0.11 * def_curse_up)
            eff_phys_max_hit *= enf_mh_mult
            eff_ele_max_hit *= enf_mh_mult
            eff_total_ehp *= (1.0 + 0.16 * def_curse_up)

    if not campaign_mode:
        # Guardrail Max Hit floors: let combat sim evaluate Evasion/Block/Deflect/Freeze/Range honestly
        # while catching paper-thin builds early in Softcore and enforcing strict margins in Hardcore.
        # In sim.py, HC stress tests a 5,000 raw heavy phys hit at 80% pool (needs >= 6,250 phys max hit).
        mh_mult_phys = 1.45 if ps == "hardcore" else 0.55
        mh_mult_ele = 1.25 if ps == "hardcore" else 0.55
        phys_pen_w = 95.0 if ps == "hardcore" else 18.0
        ele_pen_w = 60.0 if ps == "hardcore" else 14.0
        target_phys = tier.target_min_phys_max_hit * mh_mult_phys
        target_ele = tier.target_min_ele_max_hit * mh_mult_ele
        if eff_phys_max_hit < target_phys:
            ratio = (target_phys - eff_phys_max_hit) / max(1.0, target_phys)
            violations.append(f"Phys Max Hit {s.phys_max_hit:.0f} (eff {eff_phys_max_hit:.0f}) < {target_phys:.0f}")
            penalty += (ratio + 0.6 * ratio * ratio) * phys_pen_w
        if eff_ele_max_hit < target_ele:
            ratio = (target_ele - eff_ele_max_hit) / max(1.0, target_ele)
            violations.append(f"Ele Max Hit {s.min_ele_max_hit:.0f} (eff {eff_ele_max_hit:.0f}) < {target_ele:.0f}")
            penalty += (ratio + 0.6 * ratio * ratio) * ele_pen_w

    # --- Normalized Objective Scores (log-scaled so neither DPS nor EHP dominates blindly) ---
    ref_dps = max(100.0, 2000.0 if campaign_mode else tier.target_min_dps)
    dps_score = 45.0 * math.log10(1.0 + max(0.0, realized_dps) / (ref_dps * 0.05))

    ref_ehp = max(200.0, 1500.0 if campaign_mode else tier.target_min_ehp)
    worst_max_hit = min(max(1.0, eff_phys_max_hit), max(1.0, eff_ele_max_hit))
    ehp_term = 30.0 * math.log10(1.0 + max(0.0, eff_total_ehp) / (ref_ehp * 0.1))
    max_hit_term = 25.0 * math.log10(1.0 + worst_max_hit / (ref_ehp * 0.05))
    defense_score = ehp_term + max_hit_term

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

    # Real PoE2 Sustain scoring: life/ES recovery (regen + leech + on-hit + smooth ES recharge) & mana ratio
    delay_val = float(s.es_recharge_delay if s.es_recharge_delay > 0 else base_es_delay)
    max_credit_delay = base_es_delay + 0.5
    if delay_val <= max_credit_delay:
        # Smoothly scale credit from 0.30 (<=1.5s) through baseline `baseEsRechargeDelay` to 0.10 at +0.5s
        span = max(0.5, max_credit_delay - 1.5)
        recharge_credit = max(0.10, min(0.30, 0.30 - (max(1.5, delay_val) - 1.5) * (0.20 / span)))
    else:
        recharge_credit = 0.0
    hp_recovery = (
        max(0.0, s.life_regen)
        + max(0.0, s.life_leech_rate)
        + max(0.0, s.life_on_hit_rate)
        + (max(0.0, getattr(s, "life_recharge", 0.0)) * recharge_credit if getattr(s, "es_recharge_applies_to_life", False) else 0.0)
        + max(0.0, s.es_regen)
        + max(0.0, s.es_leech_rate)
        + (max(0.0, s.es_recharge_rate) * recharge_credit if getattr(s, "es_recharge_applies_to_es", True) else 0.0)
    )
    mana_recovery = max(0.0, s.mana_regen) + max(0.0, s.mana_leech_rate) + max(0.0, s.mana_on_hit_rate)
    # Duration Chaos DoTs refresh every ~3-4s; active PoE2 1.0 totems with placement_share pay every slam/cast cost (mirrors sim.py:2409).
    # Continuous channelled DoT beams (e.g. Soul Extraction) are NOT passive refresh cadences!
    is_refresh_cadence = ("totem" in tags) or (
        s.total_dot_dps > s.effective_dps * 0.55 and "duration" in tags and "channelling" not in tags
    )
    eff_cast_rate = (
        min(0.45, max(0.2, s.speed))
        if is_refresh_cadence and not float(getattr(s, "placement_share", 0.0) or 0.0)
        else max(0.2, s.speed)
    )
    skip_mana_cost = bool(getattr(s, "blood_magic", False) or getattr(s, "has_infernal_flame", False))
    mana_burn = 0.0 if skip_mana_cost else s.effective_mana_drain_per_sec(eff_cast_rate)
    mana_ratio = 1.0 if mana_burn <= 1.0 else min(1.5, mana_recovery / mana_burn)
    on_kill_recovery = max(0.0, s.life_on_kill) + max(0.0, s.es_on_kill) + max(0.0, s.mana_on_kill)

    sustain_bonus = (
        min(8.0, math.log10(1.0 + hp_recovery) * 3.2)
        + min(6.0, mana_ratio * 4.5)
        + min(3.0, math.log10(1.0 + on_kill_recovery) * 1.8)
    )
    if not campaign_mode and mana_burn > 10.0 and mana_ratio < 0.65:
        mild_short = 0.65 - mana_ratio
        severe_short = max(0.0, 0.35 - mana_ratio)
        penalty += mild_short * 16.0 + severe_short * 48.0
        if mana_ratio < 0.35:
            violations.append(
                f"Severe Mana Deficit ({mana_recovery:.0f}/{mana_burn:.0f} mana/s = {mana_ratio * 100:.0f}%)"
            )

    # Life-cost vs Life-loss & ES-sacrifice sustain check:
    # - True Life COSTS (Atalui's Bloodletting / Lifetap / Blood Magic / LifePercentCost) are uncastable on 1-Life CI
    #   and Lich Eternal Life (PoE2 1.0.0c).
    # - Event Horizon 3% Life Loss is NOT a Life cost (prevented by Eternal Life while ES > 0), whereas its 3% ES Loss
    #   and Eldritch Empowerment's 5% ES Sacrifice MUST be charged in `es_burn_total`.
    eternal_life_lc = bool(getattr(s, "eternal_life", False) and s.energy_shield > 100.0)
    life_cost_total = (
        s.effective_life_cost_per_sec(eff_cast_rate)
        if hasattr(s, "effective_life_cost_per_sec")
        else s.effective_life_drain_per_sec(eff_cast_rate)
    )
    life_loss_total = (
        0.0
        if eternal_life_lc
        else (s.life_loss_per_sec(eff_cast_rate) if hasattr(s, "life_loss_per_sec") else 0.0)
    )
    life_burn_total = life_cost_total + life_loss_total
    es_loss_total = s.es_loss_per_sec(eff_cast_rate) if hasattr(s, "es_loss_per_sec") else 0.0
    es_burn_total = s.effective_es_drain_per_sec(eff_cast_rate) + s.es_sacrifice_per_sec(eff_cast_rate) + es_loss_total
    if not campaign_mode and ps == "hardcore":
        is_ci_hc = bool(getattr(s, "chaos_immune", False) or s.life <= 10.0)
        hc_cont_rec = (
            max(0.0, s.es_regen)
            + max(0.0, s.es_leech_rate)
            + (
                0.0
                if is_ci_hc
                else (
                    (0.0 if getattr(s, "no_life_flask_recovery", False) else max(0.0, s.life_regen))
                    + max(0.0, s.life_leech_rate)
                    + max(0.0, s.life_on_hit_rate)
                )
            )
        )
        hc_es_rech = (
            max(0.0, s.es_recharge_rate) * 0.20
            if (delay_val <= 4.5 and getattr(s, "es_recharge_applies_to_es", True))
            else 0.0
        )
        hc_net_rec = hc_cont_rec + hc_es_rech - life_burn_total - es_burn_total
        # Mirrors sim.py reduced-recovery (-38%) floor: 95/s / 0.62 ~= 153/s sustained recovery
        if hc_net_rec < 155.0:
            rec_ratio = (155.0 - hc_net_rec) / 155.0
            penalty += min(55.0, rec_ratio * 42.0)
            if hc_net_rec < 80.0:
                violations.append(f"Low HC Sustained Recovery ({hc_net_rec:.0f}/s < 155/s)")
    life_cost_cast = life_cost_total / max(0.2, eff_cast_rate)
    life_drain_cast = life_burn_total / max(0.2, eff_cast_rate)
    is_ci_lc = bool(getattr(s, "chaos_immune", False) or s.life <= 10.0)
    if life_cost_cast > 0.5 and is_ci_lc:
        penalty += 220.0
        violations.append("Uncastable Life-cost skill on 1-Life CI build")
    elif life_cost_cast > 0.5 and eternal_life_lc:
        # PoE2 1.0.0c fix: skills with Life costs cannot be used while Lich Eternal Life prevents paying the Life cost!
        penalty += 220.0
        violations.append("Uncastable Life-cost skill under Eternal Life (1.0.0c)")
    elif life_drain_cast > 0.5 and not is_ci_lc and not eternal_life_lc:
        life_burn = life_burn_total
        life_rec = (
            max(0.0, s.life_regen)
            + max(0.0, s.life_leech_rate)
            + max(0.0, s.life_on_hit_rate)
            + life_flask_rate(s)
        )
        net_life_drain = life_burn - life_rec
        if life_burn > 5.0 and life_rec < 0.5 * life_burn:
            # Match verifier.py:1153 unfunded_life_cost_drain gate so Blood Price / Life-cost uniques
            # cannot slip past scoring on 0-regen / 0-leech builds.
            drain_frac = max(0.0, net_life_drain) / max(100.0, eff_life)
            penalty += min(160.0, 45.0 + drain_frac * 220.0)
            violations.append(
                f"Unfunded Life Cost Drain ({life_rec:.0f}/{life_burn:.0f} life/s)"
            )
        else:
            free_life_drain = 0.0 if ps == "hardcore" else max(25.0, eff_life * 0.10)
            if net_life_drain > free_life_drain:
                drain_frac = net_life_drain / max(100.0, eff_life)
                penalty += min(140.0, (25.0 if ps == "hardcore" else 15.0) + drain_frac * (260.0 if ps == "hardcore" else 220.0))
                if drain_frac >= (0.05 if ps == "hardcore" else 0.22):
                    violations.append(
                        f"Unsustainable Life Cost ({life_rec:.0f}/{life_burn:.0f} life/s)"
                    )

    # Action-Economy & QoL Automation incentive:
    # Self-cast curses suffer cast lock + 1.5s ground activation delay (3.0s with Whispers of Doom) and 0% white-pack uptime;
    # Blasphemy and Hand of Chayula eliminate button bloat and pack setup friction.
    # Do NOT award Blasphemy QoL credit for unverified Temporal Chains while `temporal_chains_slow` is uncredited!
    _tc_qol_ok = _official_credit.allowed("temporal_chains_slow", "share_packs")
    _known_curses_sc = {
        "despair", "elemental weakness", "vulnerability", "flammability",
        "conductivity", "hypothermia", "enfeeble",
    } | ({"temporal chains"} if _tc_qol_ok else set())
    credited_blasp_curses = (
        {c for c in blasp_curses_sc if c in _known_curses_sc}
        if blasp_curses_sc
        else (buffs_low_sc & _known_curses_sc)
    )
    n_equipped_curses = 0 if s.cannot_apply_curses else len(buffs_low_sc & _known_curses_sc)
    automation_qol_bonus = 0.0
    if "blasphemy" in buffs_low_sc and credited_blasp_curses:
        automation_qol_bonus += 7.5 if len(credited_blasp_curses) >= 2 else 5.5
    elif "hand of chayula" in buffs_low_sc:
        automation_qol_bonus += 4.5
    elif n_equipped_curses >= 1:
        automation_qol_bonus -= 5.0 if n_equipped_curses >= 2 else 2.0
    if "weaver's trap" in buffs_low_sc or "called shots" in buffs_low_sc:
        automation_qol_bonus += 3.0
    if "scrap collector" in buffs_low_sc:
        automation_qol_bonus += 2.5

    qol_score = max(0.0, clear_bonus + speed_bonus + sustain_bonus + automation_qol_bonus)

    if ps == "hardcore":
        overall = (dps_score * 0.28 + defense_score * 0.60 + qol_score * 0.12) - penalty
    else:
        overall = (dps_score * 0.60 + defense_score * 0.20 + qol_score * 0.20) - penalty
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


def joint_fitness(calculation: float, simulation: float, *, valid: bool = True) -> float:
    """Population selection objective. Research scenarios cannot modify these weights."""
    score = round(0.45 * calculation + 0.55 * simulation, 2)
    return score if valid else round(min(score * 0.15, 5.0), 2)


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
