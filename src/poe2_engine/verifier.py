"""PoB2-Witnessed Mechanical Verifier, Closed-Form Duty-Cycle Scorer & Counterfactual Ablation Gate.

Design Principles:
1. Single Authoritative Calculator: Headless PoB2 owns all hit/DoT damage, crit, resistance/exposure,
   poise FreezeBuildupAvg, item-slot disabling, and resource recovery math. We never run a parallel
   Python combat/damage event clock that can drift by 1,000x from PoB2.
2. Zero Sticky Latches or Name-Only Cheats: Every conditional Config flag (Frozen, Shocked, Ignited,
   Power/Frenzy/Endurance Charges, Rage, Exposure, Crit Weakness, Corrosion, Full Mana) must be
   positively witnessed by live PoB2 outputs on the *currently equipped* items, keystones, and skills
   (excluding on-kill Heralds on single-target Pinnacle bosses).
3. Closed-Form Single-Consumption Payoff Duty Cycle: Single-hit Freeze-consuming payoffs
   (Fragmentation Rounds `Vs Frozen`, Glacial Lance, Snipe `Icy Blast`, Biting Frost) weight setup
   time (`k = ceil(100 / B_use)` primer volleys against 56.28x Pinnacle PoiseThreshold) against
   payoff time (`1` consumption volley on bosses) directly from PoB2's witnessed per-group buildup
   and attack speeds.
4. Actionable Counterfactual Repair Hints: Every failure emits machine-actionable `repair_hints` so
   the optimizer and Mechanics Learner can evict offending items/keystones, retarget attributes, trim
   Spirit, prune dead partners, and record learned conflicts into `discovered_mechanisms_v2.json`.
"""

from __future__ import annotations

import copy
import inspect as _inspect
import math
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any

from poe2_engine import discharge
from poe2_engine.config import BudgetTier, HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import GameData, GemInfo, support_family_keys
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness, PoBWorker
from poe2_engine.rotation_optimizer import (
    MIN_PINNACLE_FREEZE_RATE_PCT_PER_SEC,
    evaluate_paid_boss_cycle,
    shotgun_overlap_factor,
)

MIN_PINNACLE_ELECTROCUTE_RATE_PCT_PER_SEC = 5.0
MIN_PINNACLE_PIN_RATE_PCT_PER_SEC = 5.0

# Keystones that are strictly mutually exclusive or dead together in PoE2 1.0.
HARD_KEYSTONE_CONFLICTS: tuple[tuple[str, str], ...] = (
    ("chaos inoculation", "blood magic"),
    ("chaos inoculation", "eternal youth"),
    ("chaos inoculation", "pain attunement"),
    ("blood magic", "mind over matter"),
    ("blood magic", "eldritch battery"),
    ("resolute technique", "pain attunement"),
)


def _probabilistic_uptime(chance_pct: float, hits_per_sec: float, duration_sec: float) -> float:
    p = max(0.0, min(1.0, float(chance_pct or 0.0) / 100.0))
    if p <= 0.0 or hits_per_sec <= 0.0 or duration_sec <= 0.0:
        return 0.0
    expected_hits = hits_per_sec * duration_sec
    if p >= 1.0:
        # Guaranteed application still lapses when hits arrive further apart than the effect lasts.
        return min(1.0, expected_hits)
    return 1.0 - math.pow(1.0 - p, expected_hits)


def _normalize_weapon_classes(pob_weapon_type: str) -> set[str]:
    """Map a PoB2 item base type to the set of `GemInfo.weapon_types` labels it satisfies."""
    raw = (pob_weapon_type or "").strip()
    if not raw:
        return set()
    low = raw.lower()
    out = {raw}
    if low == "unarmed":
        # The gear planner calls an empty main hand Unarmed. PoB uses
        # weaponTypes["None"] for the slot. This grants no unarmed damage tag.
        out.add("None")
    elif "quarterstaff" in low or low == "staff":
        out.update({"Staff", "Quarterstaff"})
    elif "warstaff" in low:
        out.update({"Staff", "Warstaff"})
    elif "crossbow" in low:
        out.add("Crossbow")
    elif "bow" in low:
        out.add("Bow")
    elif "spear" in low:
        out.add("Spear")
    elif "talisman" in low:
        out.add("Talisman")
    elif "trap" in low:
        out.update({"Trap", "TrapTool"})
    elif "two hand mace" in low:
        out.add("Two Hand Mace")
    elif "one hand mace" in low or low == "mace":
        out.add("One Hand Mace")
    elif "two hand sword" in low:
        out.add("Two Hand Sword")
    elif "one hand sword" in low or low == "sword":
        out.add("One Hand Sword")
    elif "two hand axe" in low:
        out.add("Two Hand Axe")
    elif "one hand axe" in low or low == "axe":
        out.add("One Hand Axe")
    elif "flail" in low:
        out.add("Flail")
    elif "dagger" in low:
        out.add("Dagger")
    elif "claw" in low:
        out.add("Claw")
    elif "wand" in low:
        out.add("Wand")
    elif "sceptre" in low:
        out.add("Sceptre")
    return out


@dataclass
class FreezeDutyCycle:
    """Closed-form Pinnacle setup-vs-payoff Freeze duty cycle witnessed from PoB2."""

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
    own_mana_only: bool = False
    partner_mana: float = 0.0
    shotgun_overlap: float = 1.0
    realized_paid_dps: float = 0.0
    burst_payoff_hit: float = 0.0
    duty_cycle_mult: float = 1.0
    infusion_mana_per_use: float = 0.0
    oil_burn_dps: float = 0.0
    priced_infusion: bool = False
    shatter_group_index: int = 0


@dataclass
class VerificationReport:
    """Comprehensive, zero-handwaving mechanical verification report for a PoE2 build."""

    valid: bool
    hard_violations: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    repair_hints: list[str] = field(default_factory=list)
    witnessed_config: dict[str, Any] = field(default_factory=dict)
    suppressed_mark_buffs: list[str] = field(default_factory=list)
    freeze_duty_cycle: FreezeDutyCycle = field(default_factory=FreezeDutyCycle)
    raw_pob_dps: float = 0.0
    witnessed_effective_dps: float = 0.0
    total_ehp: float = 0.0
    partner_skill: str = ""
    partner_lift_pct: float | None = None
    detonation_cycle: BuildStats | None = None
    detonation_part: int = 0
    detonation_note: str = ""
    charge_payment: dict[str, Any] = field(default_factory=dict)
    rage_price: dict[str, Any] = field(default_factory=dict)
    xml_roundtrip_checked: bool = False
    xml_roundtrip_ok: bool = True
    dropped_slots: list[str] = field(default_factory=list)
    dropped_nodes: list[int] = field(default_factory=list)
    mismatched_curses: list[str] = field(default_factory=list)


def compute_freeze_duty_cycle(
    main_gem: GemInfo,
    main_supports: list[str] | list[GemInfo],
    stats: BuildStats,
    group_witnesses: list[GroupWitness],
    one_button: bool = False,
    game_data: GameData | None = None,
    unfrozen_fallback_dps: float | None = None,
) -> FreezeDutyCycle:
    """Compute PoB2-witnessed Pinnacle Freeze capability & paid setup-switch-reload-mana duty cycle."""
    from .official_credit import allowed as _oc_es_allowed

    filtered_gws = group_witnesses
    if group_witnesses and any(
        str(getattr(gw, "granted_effect_id", "") or "") == "ElementalStormPlayer"
        or str(gw.gem_name or "").strip().lower() == "elemental storm"
        for gw in group_witnesses
    ):
        if not _oc_es_allowed("elemental_storm_trigger_budget", "", actor="Elemental Storm", source="verifier"):
            filtered_gws = [
                gw for gw in group_witnesses
                if str(getattr(gw, "granted_effect_id", "") or "") != "ElementalStormPlayer"
                and str(gw.gem_name or "").strip().lower() != "elemental storm"
            ]
    paid = evaluate_paid_boss_cycle(
        main_gem=main_gem,
        main_supports=main_supports,
        stats=stats,
        group_witnesses=filtered_gws,
        game_data=game_data,
        one_button=one_button,
        unfrozen_fallback_dps=unfrozen_fallback_dps,
    )
    return FreezeDutyCycle(
        can_freeze_pinnacle=paid.can_freeze_pinnacle,
        is_consume_payoff=paid.is_consume_payoff,
        primer_group_index=paid.primer_group_index,
        primer_skill_name=paid.primer_skill_name,
        primer_dps=paid.primer_dps,
        primer_speed=paid.primer_speed,
        primer_buildup_per_use_pct=paid.primer_buildup_per_use_pct,
        primer_buildup_rate_pct_per_sec=paid.primer_buildup_rate_pct_per_sec,
        setup_uses=paid.setup_uses,
        setup_seconds=paid.setup_seconds,
        switch_seconds=paid.switch_seconds,
        payoff_seconds=paid.payoff_seconds,
        mana_throttle_mult=paid.mana_throttle_mult,
        own_mana_only=paid.own_mana_only,
        partner_mana=paid.partner_mana,
        shotgun_overlap=paid.shotgun_overlap,
        realized_paid_dps=paid.realized_paid_dps,
        burst_payoff_hit=paid.burst_payoff_hit,
        duty_cycle_mult=paid.duty_cycle_mult,
        priced_infusion=paid.priced_infusion,
        shatter_group_index=paid.shatter_group_index,
        infusion_mana_per_use=paid.infusion_mana_per_use,
        oil_burn_dps=paid.oil_burn_dps,
    )


ACTIVATION_BUFF_MARKS = {"Freezing Mark", "Voltaic Mark", "Sniper's Mark"}

# PoE2 1.0.1 SQLite WeaponRequirements = 61 (ItemClasses[98] = Traps): all 11 Trap skills requiring a Trap weapon.
TRAP_WEAPON_SKILLS: frozenset[str] = frozenset({
    "Shrapnel Trap",
    "Poison Trap",
    "Fire Trap",
    "Concussive Trap",
    "Freezing Trap",
    "Electrocution Trap",
    "Null Trap",
    "Cluster Trap",
    "Weaver's Trap",
    "Contingency Plan",
    "Detonate",
})

# Trap-adjacent 1.0.1 skills with WeaponRequirements = None (granted/triggered/totem).
NON_WEAPON_TRAP_SKILLS: frozenset[str] = frozenset({
    "Dart Traps",
    "Izaro's Prototype",
    "Conduit",
    "Release Toxins",
    "Ice Fragments",
})


def skill_requires_trap_weapon(gem: GemInfo | None) -> bool:
    """True if `gem` requires a Trap / TrapTool weapon in PoE2 1.0.1 (covers all 11 WeaponRequirements=61 skills)."""
    if gem is None:
        return False
    name = str(getattr(gem, "name", "") or "").strip()
    if name in NON_WEAPON_TRAP_SKILLS:
        return False
    if name in TRAP_WEAPON_SKILLS:
        return True
    wtypes = set(getattr(gem, "weapon_types", ()) or ())
    return bool("trap" in set(getattr(gem, "tags", ()) or ()) and (wtypes & {"Trap", "TrapTool"}))


def has_manual_recent_mark(
    utility_groups: list[dict[str, Any]] | None,
    group_witnesses: list[GroupWitness] | None = None,
    *,
    one_button: bool = False,
    game_data: GameData | None = None,
) -> bool:
    """True only when a genuinely manually-cast, low-cooldown (<= 4.0s) Mark is equipped.

    Excludes 1-button builds, triggered/meta containers (Called Shots, Hand of Chayula, Cast on ...),
    and Sniper's Mark (6.0s cooldown cannot sustain permanent 4.0s `conditionCastMarkRecently`).
    """
    if one_button:
        return False
    _TRIG_HOSTS = ("called shots", "hand of chayula", "pounce", "cast on ", "cast when ", "weaver's trap")
    if group_witnesses:
        for gw in group_witnesses:
            if not gw.is_mark or gw.is_meta or gw.is_reservation or (gw.trigger_rate or 0.0) > 0.0:
                continue
            gname = str(gw.gem_name or "").strip().lower()
            if not gname.endswith(" mark") or gname == "sniper's mark":
                continue
            if (gw.cooldown or 0.0) > 4.0:
                continue
            return True
        return False
    for grp in utility_groups or ():
        if not grp.get("enabled", True):
            continue
        gems = [g for g in (grp.get("gems") or ()) if g.get("enabled", True)]
        if not gems:
            continue
        lead_low = str(gems[0].get("name") or "").strip().lower()
        if any(h in lead_low for h in _TRIG_HOSTS):
            continue
        if not lead_low.endswith(" mark") or lead_low == "sniper's mark":
            continue
        if game_data is not None:
            gobj = game_data.gems_by_name.get(gems[0].get("name"))
            if gobj is not None and float(getattr(gobj, "cooldown", 0.0) or 0.0) > 4.0:
                continue
        return True
    return False


def suspend_mark_buffs(skills: list[dict[str, Any]], *, include_sniper: bool = True) -> list[dict[str, Any]]:
    """Keep the sockets, but probe without PoB's unconditional post-activation buffs."""
    targets = ACTIVATION_BUFF_MARKS if include_sniper else (ACTIVATION_BUFF_MARKS - {"Sniper's Mark"})
    suspended = []
    for group in skills:
        gems = group.get("gems")
        if not gems or not group.get("enabled", True):
            continue
        # Hand of Chayula and Called Shots carry the Mark in a later socket.
        for gem in gems:
            if (gem.get("name") in targets and gem.get("enabled", True)
                    and gem.get("enableGlobal1", True)):
                gem["enableGlobal1"] = False
                suspended.append(gem)
    return suspended


def silence_buffs(skills: list[dict[str, Any]], names: Any) -> None:
    """Switch the bonus of these gems off. Hand of Chayula and Called Shots carry the Mark in a later socket."""
    for group in skills:
        for gem in group.get("gems") or ():
            if gem.get("name") in names:
                gem["enableGlobal1"] = False


def select_bell_shockwaves(skills: list[dict[str, Any]]) -> None:
    """Strikes pay for the Bell's shockwaves. They are its third part, and the first deals no damage."""
    for gem in (g for group in skills for g in group.get("gems") or ()):
        if gem.get("name") == "Tempest Bell":
            gem["statSet"] = 3


def idle_warcries(witnesses: list[GroupWitness], payment: dict[str, Any] | None) -> set[str]:
    """Socketed warcries that the paid wall rotation never shouts.

    PoB grants the bonus of every socketed cry as if it were shouted on cooldown. A cry beside the wall is priced as one
    of its triggers. If it sets off no wall, it costs no time and no Mana, so it may not empower anything either. A cry
    of the other weapon set cannot set off the wall and pays the general share of the time instead.
    """
    wall = next((g for g in witnesses if g.index == 1), None)
    if not payment or wall is None:
        return set()
    shouted = {payment["partner"], *(n for n, times in (payment.get("extra_triggers") or {}).items() if times > 0)}
    return {g.gem_name for g in witnesses if g.warcry_cast_time > 0
            and (not wall.weapon_set or g.weapon_set in (0, wall.weapon_set))} - shouted


def _loud_warcries(skills: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The warcry gems whose bonus PoB counts."""
    return [g["gems"][0] for g in skills if g.get("enabled", True) and g.get("gems")
            and g["gems"][0].get("enabled", True) and g["gems"][0].get("enableGlobal1", True)
            and str(g["gems"][0].get("name", "")).endswith(" Cry")]


def _activation_rates(
    stats: BuildStats,
    witnesses: list[GroupWitness],
    freeze: FreezeDutyCycle,
    main_gem: GemInfo | None = None,
) -> dict[str, float]:
    from .rotation_optimizer import release_period

    def _effective_rate(gw: GroupWitness | None, raw_speed: float, gem_obj: GemInfo | None = None) -> float:
        rel = release_period(gem_obj, gw, raw_speed) if gw is not None else 0.0
        gname = str((gem_obj.name if gem_obj is not None else (gw.gem_name if gw is not None else "")) or "").strip().lower()
        if rel > 0.0:
            cycle = rel + (0.60 if gname == "flameblast" else 0.0)
            return 1.0 / cycle
        return raw_speed

    main_gw = next((gw for gw in witnesses if gw.index == 1), None)
    main_spd = _effective_rate(main_gw, stats.speed, main_gem)
    freeze_rate = freeze.primer_buildup_rate_pct_per_sec if freeze.can_freeze_pinnacle else 0.0
    electro_rate = max([stats.electrocute_buildup_avg * main_spd] + [
        gw.electrocute_buildup_per_use * _effective_rate(gw, gw.speed) for gw in witnesses
    ])
    pin_rate = max([stats.pin_buildup_avg * main_spd] + [
        gw.pin_buildup_per_use * _effective_rate(gw, gw.speed) for gw in witnesses
    ])
    return {
        "freezing mark": freeze_rate,
        "voltaic mark": electro_rate,
        "assassin's mark": max(freeze_rate, electro_rate, pin_rate),
    }


def restore_earned_mark_buffs(
    suspended: list[dict[str, Any]],
    freeze: FreezeDutyCycle,
    neutral: EvaluationResult,
    one_button: bool,
    main_gem: GemInfo | None = None,
) -> None:
    """Require independent buildup for at least 70% coverage of the ten-second buff.

    Hosted Marks (inside Hand of Chayula, Called Shots, Pounce, etc.) are additionally gated behind
    `hosted_mark_activation_buff` so Official mode grants zero unverified hosted Mark buff credit.
    """
    if not suspended or one_button:
        return
    from .official_credit import allowed as _oc_allowed

    hits = boss_witnesses(neutral.group_witnesses, one_button)
    rates = _activation_rates(neutral.stats, hits, freeze, main_gem=main_gem)
    for mark in suspended:
        mname = mark["name"]
        rate = rates.get(mname.lower())
        if rate is None:
            continue  # Sniper's Mark is one-shot consumed, never a permanent 10s activation buff
        manual_applied = any(w.is_mark and w.gem_name == mname for w in hits)
        hosted_hosts = [
            w for w in hits
            if not (w.is_mark and w.gem_name == mname) and mname in (w.gems or ())
        ]
        hosted_applied = bool(
            hosted_hosts
            and _oc_allowed(
                "hosted_mark_activation_buff", "",
                actor=hosted_hosts[0].gem_name, action=mname, source="verifier",
            )
        )
        if rate * 10 >= 70 and (manual_applied or hosted_applied):
            mark["enableGlobal1"] = True


def has_unfunded_life_cost_drain(stats: Any) -> bool:
    """True when net life-cost drain exceeds 5/s and recovery is below 50% of drain.

    Lich Eternal Life prevents Life Loss (e.g. Event Horizon) while Energy Shield > 0, so
    only true Life costs are counted when Eternal Life is active with Energy Shield.
    """
    eternal_protected = bool(getattr(stats, "eternal_life", False) and float(getattr(stats, "energy_shield", 0.0) or 0.0) > 100.0)
    if eternal_protected and hasattr(stats, "effective_life_cost_per_sec"):
        eff_life_drain = float(stats.effective_life_cost_per_sec())
    else:
        eff_life_drain = float(stats.effective_life_drain_per_sec())
    eff_life_rec = (
        max(0.0, float(getattr(stats, "life_regen", 0.0) or 0.0))
        + max(0.0, float(getattr(stats, "life_leech_rate", 0.0) or 0.0))
        + max(0.0, float(getattr(stats, "life_on_hit_rate", 0.0) or 0.0))
    )
    from .scoring import life_flask_rate

    eff_life_rec += life_flask_rate(stats)
    return eff_life_drain > 5.0 and eff_life_rec < 0.5 * eff_life_drain


def _charged_mark_source(
    utility_groups: list[dict[str, Any]] | None,
    stats: BuildStats,
    witnesses: list[GroupWitness],
    freeze: FreezeDutyCycle,
    one_button: bool,
) -> str:
    """Return a linked Mark with evidence for sustained six-second Shocked Ground."""
    if one_button:
        return ""
    for group in utility_groups or ():
        if not group.get("enabled", True) or str(group.get("label", "")).lower().strip().startswith(("clear", "set-2 clear")):
            continue
        gems = group.get("gems") or []
        if not gems or not gems[0].get("enabled", True):
            continue
        if not any(g.get("enabled", True) and str(g.get("name", "")).strip().lower() == "charged mark" for g in gems[1:]):
            continue
        mark = str(gems[0].get("name", "")).strip()
        name = mark.lower()
        # A support, another socket group, or simply casting the Mark cannot activate it.
        if not any(
            gw.is_mark and gw.gem_name.lower() == name and "charged mark" in {s.lower() for s in gw.gems}
            for gw in witnesses
        ):
            continue
        if name == "sniper's mark":
            hit_factor = stats.hit_chance / 100 if stats.skill_flags.get("attack") else 1.0
            if stats.average_damage > 0 and _probabilistic_uptime(stats.crit_chance * hit_factor, stats.speed, 6.0) >= 0.70:
                return mark
            continue
        # Being able to freeze once in a long fight doesn't sustain ground.
        # Require enough buildup to reach 100% at least once per 6 / 0.70 seconds.
        rate = _activation_rates(stats, witnesses, freeze).get(name, 0.0)
        # No heavy-stun witness for Bloodhound's Mark. Never assume a boss kill.
        if rate * 6.0 >= 70.0:
            return mark
    return ""


def periodic_wither(witnesses: list[GroupWitness], seconds: float = 60.0) -> float:
    """Mean stacks in a fresh boss window while the boss stays in the Presence (`boss_states.boss_in_presence`).

    A pulse starts after one interval. Its contribution ends at expiry,
    replacement by the tenth later pulse, or the end of the window.
    Count the strongest active source only. Unmeasured hit and entry
    applications are omitted. PoB configuration takes whole stacks.
    """
    best = 0.0
    for group in witnesses:
        period = group.wither_period
        if not (group.is_reservation and group.weapon_set != 2 and 0 < period < seconds and group.duration > 0):
            continue
        lifetime = min(group.duration, 10 * period)
        # Integrate the complete pulses and the arithmetic tail separately.
        count = math.floor(seconds / period)
        complete = math.floor((seconds - lifetime) / period)
        tail = count - complete
        area = complete * lifetime + tail * (seconds - (count + complete + 1) * period / 2)
        best = max(best, area / seconds)
    return min(10.0, best)


def boss_witnesses(witnesses: list[GroupWitness], one_button: bool) -> list[GroupWitness]:
    from .official_credit import allowed as _oc_allowed

    allow_ele_storm: bool | None = None
    out: list[GroupWitness] = []
    for gw in witnesses:
        if (gw.label or "").strip().lower().startswith(("clear", "set-2 clear")):
            continue
        if gw.is_herald:
            continue
        if gw.is_reservation and not (gw.is_minion or gw.is_meta):
            continue
        gw_ge = str(getattr(gw, "granted_effect_id", "") or "")
        gw_name_low = str(gw.gem_name or "").strip().lower()
        if gw_ge == "ElementalStormPlayer" or gw_name_low == "elemental storm":
            if allow_ele_storm is None:
                allow_ele_storm = _oc_allowed(
                    "elemental_storm_trigger_budget", "", actor="Elemental Storm", source="verifier",
                )
            if not allow_ele_storm:
                continue
        if one_button and not (
            gw.index == 1
            or (gw.is_minion and gw.skewered <= 0 and "offering" not in gw_name_low)
            or gw.is_meta
        ):
            continue
        out.append(gw)
    return out


def has_sustained_shock(stats: BuildStats, active_witnesses: list[GroupWitness]) -> bool:
    """Do the player's own hits keep a boss Shocked? Shocked Ground never does, because the boss walks off it:
    `boss_states.shocked_ground_share`."""
    return not stats.cannot_shock and any(
        _probabilistic_uptime(source.shock_chance, max(0.25, source.speed), 8.0) >= 0.70
        for source in (stats, *active_witnesses))


def witness_earned_config(
    base_config: dict[str, Any],
    main_gem: GemInfo,
    spirit_gems: list[GemInfo],
    utility_groups: list[dict[str, Any]] | None,
    stats: BuildStats,
    group_witnesses: list[GroupWitness] | None = None,
    one_button: bool = False,
    supports: list[GemInfo] | None = None,
    game_data: GameData | None = None,
) -> tuple[dict[str, Any], FreezeDutyCycle]:
    """Derive a strictly PoB2-witnessed Config dictionary with zero sticky latches or name-only cheats."""
    # Start clean from neutral HONEST_BOSS_CONFIG keys present in base_config (never inherit latched condition* flags!)
    cfg: dict[str, Any] = {
        k: v
        for k, v in (base_config or HONEST_BOSS_CONFIG).items()
        if k in ("enemyIsBoss", "enemyLevel", "enemyPhysicalReduction")
    }
    cfg.setdefault("enemyIsBoss", "Pinnacle")
    cfg.setdefault("enemyLevel", 82)
    # Allocation and colour restrictions do not establish collection.
    cfg["purpleFlameStacks"] = 0
    # Price repeated hits after the opening guarantee has been consumed.
    # Ordinary deflection remains active. Never inherit a user's recent-event flag.
    if getattr(stats, "conditional_deflect", False):
        cfg["ascDeflectedRecently"] = True
    from .gas_rotation import pustules_grow

    if not one_button and game_data is not None and pustules_grow(game_data, main_gem, group_witnesses):
        cfg["pustuleDamageTaken"] = 100

    tags = set(main_gem.tags)
    from .armour_cycle import sustained_minion_break

    mlow = main_gem.name.strip().lower()
    skill_flags = stats.skill_flags or {}
    sup_names = [s.name.strip().lower() for s in (supports or ())]
    sup_set = set(sup_names)

    # The player's capability flag cannot witness a summoned actor's hits,
    # boss armour threshold, or a consuming link/skill's reapplication cycle.
    main_consumes_break = (
        "exploit weakness" in sup_set
        or "armour implosion" in sup_set
        or mlow == "leap slam"
        or any(getattr(gw, "index", 0) == 1 and getattr(gw, "consumes_armour_break", False) for gw in (group_witnesses or ()))
    )
    can_credit_break = (
        "minion" not in tags
        and not skill_flags.get("fakeHit")
        and not main_consumes_break
        and stats.can_armour_break
    )
    spirit_names = {g.name.strip().lower() for g in (spirit_gems or ())}
    util_gem_names: set[str] = set()
    # Passive Blasphemy aura curses apply in 1-button builds too (matches optimizer.py:3033-3043).
    for grp in (utility_groups or ()):
        if grp.get("enabled", True) is False:
            continue
        lead_name = str((grp.get("gems") or [{}])[0].get("name") or "").strip().lower()
        if lead_name == "blasphemy":
            util_gem_names.update(n.lower() for n in stats.blasphemy_curses)
    if not one_button:
        from .official_credit import allowed as _oc_allowed
        allow_magus: bool | None = None
        for grp in (utility_groups or ()):
            if grp.get("enabled", True) is False:
                continue
            lead_name = str((grp.get("gems") or [{}])[0].get("name") or "").strip().lower()
            if lead_name == "blasphemy":
                continue
            if lead_name == "demon magus":
                if allow_magus is None:
                    allow_magus = _oc_allowed("demon_magus_casts_socketed_spells", "", actor="Demon Magus", source="verifier")
                if not allow_magus:
                    util_gem_names.add("demon magus")
                    continue
            grp_lbl_low = str(grp.get("label") or "").strip().lower()
            if grp_lbl_low.startswith(("clear", "set-2 clear")):
                continue
            for g in grp.get("gems", ()):
                if g.get("enabled", True) is False:
                    continue
                gn = str(g.get("name", "")).strip().lower()
                if gn.endswith(" cry") and g.get("enableGlobal1", True) is False:
                    continue  # The rotation never shouts it, see `idle_warcries`.
                if gn:
                    util_gem_names.add(gn)
    equipped_names = {mlow} | sup_set | spirit_names | util_gem_names

    # 1. Positioning (`enemyDistance = 10` for genuine melee or merging shotgun crossbows;
    #    ranged projectiles/grenades default to 35 so Close Combat II is not self-inflated).
    is_melee_or_close = (
        bool(skill_flags.get("melee"))
        or bool(skill_flags.get("merging"))
        or "melee" in tags
        or "merging" in tags
    )
    if is_melee_or_close or "Moving" not in cfg:
        # Preview reports no speed for a skill that holds the player in place (`can_perform_skill_while_moving`).
        cfg["conditionMoving"] = (bool({"minion", "totem"} & tags) or stats.moving_skill_speed > 0) and not (
            "channelling" in tags and mlow in ("incinerate", "flameblast", "snipe", "siege cascade", "plasma blast"))
    if is_melee_or_close:
        from .optimizer import engage_distance
        cfg["enemyDistance"] = engage_distance(main_gem)
    elif "projectile" in tags or "grenade" in tags or bool(skill_flags.get("projectile")):
        cfg["enemyDistance"] = 35  # never the distance of an earlier state of the build
    from .boss_states import distance_for_presence

    distance_for_presence(cfg, main_gem, stats)

    witnesses = [
        gw
        for gw in (group_witnesses or ())
        if not str(gw.label or "").strip().lower().startswith(("clear", "set-2 clear"))
    ]
    active_witnesses = boss_witnesses(witnesses, one_button)

    # 2. Witnessed Elemental & Damaging Ailments from live PoB2 outputs
    freeze_dc = compute_freeze_duty_cycle(
        main_gem, supports or sup_names, stats, witnesses, one_button=one_button, game_data=game_data
    )
    from .combat_mechanics import freeze_uptime, paid_affinity, stays_frozen
    if freeze_dc.can_freeze_pinnacle:
        cfg["conditionEnemyChilled"] = True
        if stays_frozen(stats, freeze_dc):
            cfg["conditionEnemyFrozen"] = True
            # Decouple `conditionFrozenEnemyRecently` from freeze-consuming payoffs (Biting Frost / Snap / etc.):
            # a build consuming a Freeze once per 15-30s has NOT frozen an enemy in the last 4s continuously!
            if (
                not freeze_dc.is_consume_payoff
                and not getattr(stats, "consumes_freeze", False)
                and freeze_uptime(freeze_dc.primer_buildup_rate_pct_per_sec) >= 0.70
            ):
                cfg["conditionFrozenEnemyRecently"] = True
    else:
        # Chill needs no full buildup, only hits strong enough for 30%. Frost Bomb and Ice Nova Chill with their hits too.
        # Arctic Armour can retaliate against a melee attacker. A reservation
        # supplies neither a contact on this enemy nor sustained chill.
        can_hit_chill = (
            not stats.cold_cannot_freeze
            and not stats.deal_no_elemental
            and not stats.deal_no_cold
            and not (sup_set & {"elemental focus", "elemental confluence", "elemental armament iii", "excoriate"})
            and not stats.cannot_chill
            and any(_probabilistic_uptime(gw.chill_chance, stats.minion_speed if gw.is_minion and gw.index == 1 else gw.speed,
                                          8.0) >= 0.70 for gw in active_witnesses)
        )
        if can_hit_chill:
            cfg["conditionEnemyChilled"] = True

    # Shock: witnessed >= 70% steady-state uptime over 8s Shock duration across any active non-herald group
    if has_sustained_shock(stats, active_witnesses):
        cfg["conditionEnemyShocked"] = True

    # Ignite: witnessed >= 70% steady-state uptime over 4s Ignite duration across any active non-herald group
    # (Skip main skill when main links include an ignite-blocking support such as Immolate.)
    _main_blocks_ignite = any(
        sn == "immolate" or "immolate" in sn for sn in sup_set
    )
    best_ignite_up = 0.0 if _main_blocks_ignite else _probabilistic_uptime(stats.ignite_chance, max(0.25, stats.speed), 4.0)
    for gw in active_witnesses:
        if gw.index == 1 and _main_blocks_ignite:
            continue
        best_ignite_up = max(best_ignite_up, _probabilistic_uptime(gw.ignite_chance, max(0.25, gw.speed), 4.0))
    if not stats.cannot_ignite and best_ignite_up >= 0.70:
        cfg["conditionEnemyIgnited"] = True

    # Bleed & Poison
    bleed_up = _probabilistic_uptime(stats.bleed_chance, max(0.25, stats.speed), 5.0)
    for gw in active_witnesses:
        bleed_up = max(bleed_up, _probabilistic_uptime(gw.bleed_chance, max(0.25, gw.speed), 5.0))
    if bleed_up >= 0.70 or stats.bleed_dps > 100.0:
        cfg["conditionEnemyBleeding"] = True
        if stats.can_aggravate_bleed:
            cfg["conditionBleedAggravated"] = True

    # Dark Effigy totems cannot fire their first projectile unless the target ALREADY has a Chaos DoT debuff,
    # so Dark Effigy's own gw.index == 1 witness (e.g. Snakebite/Poison) MUST NEVER self-bootstrap conditionEnemyPoisoned!
    # PoE2 1.0.1 BasePoisonDuration = 4.0s (GameConstants[78]).
    non_main_witnesses = [gw for gw in active_witnesses if gw.index != 1]
    has_chaos_dot_opener = bool(
        equipped_names & {"essence drain", "contagion", "vine arrow", "toxic growth", "poison trap", "gas arrow", "gas grenade"}
    ) or any(
        _probabilistic_uptime(gw.poison_chance, max(0.25, gw.speed), 4.0) >= 0.70
        for gw in non_main_witnesses
    )
    if mlow == "dark effigy":
        if has_chaos_dot_opener:
            poison_up_eff = max(
                [_probabilistic_uptime(gw.poison_chance, max(0.25, gw.speed), 4.0) for gw in non_main_witnesses] or [0.0]
            )
            if poison_up_eff >= 0.70:
                cfg["conditionEnemyPoisoned"] = True
    else:
        poison_up = _probabilistic_uptime(stats.poison_chance, max(0.25, stats.speed), 4.0)
        for gw in active_witnesses:
            poison_up = max(poison_up, _probabilistic_uptime(gw.poison_chance, max(0.25, gw.speed), 4.0))
        if poison_up >= 0.70 or stats.poison_dps > 100.0:
            cfg["conditionEnemyPoisoned"] = True

    # Wither & Armour Break & Corrosion
    from poe2_engine.boss_states import armour_stays_broken, boss_in_presence, boss_states

    stacks = int(periodic_wither(witnesses))
    if stacks and boss_in_presence(main_gem, stats):
        cfg["multiplierWitheredStackCount"] = stacks
    from poe2_engine.melee_discovery import applies_sundered_armour, armour_opener, witnessed_stance

    if not one_button and stats.speed > 0 and witnessed_stance(game_data, main_gem, active_witnesses):
        cfg["conditionUsedSkillFromReadyStanceRecently"] = True
    if applies_sundered_armour(main_gem):
        # The first connected hit applies the debuff and refreshes the
        # opener's duration. Only a subsequent hit benefits.
        fracture = None if one_button else armour_opener(main_gem, active_witnesses)
        if fracture and stats.speed * fracture[0].armour_break_duration > 2:
            cfg["conditionEnemyArmourBroken"] = True
            cfg["conditionEnemySunderedArmour"] = True
    elif (can_credit_break and armour_stays_broken(active_witnesses)) or sustained_minion_break(
            main_gem, stats, group_witnesses):
        cfg["conditionEnemyArmourBroken"] = True
    if stats.can_corrode:
        cfg["multiplierCorrosionStackCount"] = 4

    from .spell_delivery import above_ninety_mana
    from .rotation_optimizer import burgeon_seconds, release_period
    main_group = next((gw for gw in active_witnesses if gw.index == 1), None)
    # A charged channel hits once per release. PoB's speed counts its stages.
    # Keep `burgeon_seconds` on channel duration, while `hit_speed` includes Flameblast's 0.60s release lock.
    release = release_period(main_gem, main_group, stats.speed)
    release_cycle = (release + 0.60) if (release > 0 and mlow == "flameblast") else release
    hit_speed = 1 / release_cycle if release_cycle else max(0.25, stats.speed)
    from .official_credit import allowed as _credit_allowed
    channelled = burgeon_seconds(sup_names, release)
    if channelled is not None and _credit_allowed(
        "burgeon_channel_seconds", "whole_seconds",
        actor=main_gem.name, action="Burgeon", source="verifier",
    ):
        cfg["multiplierChannelling"] = channelled
    else:
        cfg.pop("multiplierChannelling", None)
    if above_ninety_mana(stats, tags, supports, active_witnesses, utility_groups):
        cfg["conditionAbove90Mana"] = True

    # 4. Witnessed Electrocute / Pin / Crit -> Charges (respecting Resonance & per-use charge drains!)
    best_elec_rate = max(
        [stats.electrocute_buildup_avg * hit_speed]
        + [gw.electrocute_buildup_per_use * max(0.25, gw.speed) for gw in active_witnesses]
    )
    best_pin_rate = max(
        [stats.pin_buildup_avg * hit_speed]
        + [gw.pin_buildup_per_use * max(0.25, gw.speed) for gw in active_witnesses]
    )
    can_electrocute = best_elec_rate >= MIN_PINNACLE_ELECTROCUTE_RATE_PCT_PER_SEC
    can_pin = best_pin_rate >= MIN_PINNACLE_PIN_RATE_PCT_PER_SEC
    can_proc_cf = (
        "combat frenzy" in equipped_names
        and (freeze_dc.can_freeze_pinnacle or can_electrocute or can_pin)
        and _credit_allowed(
            "combat_frenzy_supply", "charged_share",
            actor="Combat Frenzy", action=main_gem.name, source="verifier",
        )
    )
    crit_up_4s = _probabilistic_uptime(stats.crit_chance, hit_speed, 4.0)
    # snipers_mark_activation_reward cannot prove sustained charge supply.
    gen_frenzy = can_proc_cf
    from .charge_cycle import (
        independent_source, may_spend_frenzy, needs_frenzy,
        required_frenzy_charges, takes_found_frenzy, takes_found_power,
    )
    if may_spend_frenzy(game_data, main_gem):
        source = None if one_button or stats.resonance_keystone else independent_source(witnesses)
        if source and stats.frenzy_capacity > 0:
            # Every use waits for its own refill. Without the pair the skill keeps its price without charges.
            cfg["useFrenzyCharges"] = True
            cfg["overrideFrenzyCharges"] = min(stats.frenzy_capacity, source.frenzy_on_parried_consumption)
    if needs_frenzy(game_data, main_gem):
        from .charge_discovery import charge_producers
        source = independent_source(witnesses)
        min_req = required_frenzy_charges(game_data, main_gem)
        manual = (
            stats.can_parry
            and any(n.lower() in equipped_names for n in charge_producers(game_data, main_gem))
            and _credit_allowed("eviscerate_frenzy_supply", "", actor="Engage", action=main_gem.name, source="verifier")
        )
        source_enough = bool(
            source and not stats.resonance_keystone
            and stats.frenzy_capacity >= min_req
            and source.frenzy_on_parried_consumption > 0
        )
        gen_frenzy = not one_button and bool(source_enough or manual)
        if source_enough and gen_frenzy:
            # One successful setup per burst. Do not silently fill extra capacity.
            cfg["overrideFrenzyCharges"] = min(stats.frenzy_capacity, max(min_req, source.frenzy_on_parried_consumption))
    has_combo_power_chimes = "ailith's chimes" in equipped_names and (
        "melee" in tags
        or bool(skill_flags.get("melee"))
        or any(
            getattr(gw, "melee", False)
            or (
                game_data is not None
                and gw.gem_name in game_data.gems_by_name
                and "melee" in set(game_data.gems_by_name[gw.gem_name].tags)
            )
            for gw in active_witnesses
        )
    )
    from .combat_mechanics import illusion_charges
    w1_low = str(getattr(stats, "equipped_weapon1_type", "") or "").strip().lower()
    has_qstaff_for_siphon = (not w1_low) or ("quarterstaff" in w1_low)
    allow_power_supply = _credit_allowed(
        "comet_charged_payoffs", "", actor="PowerCharges", action=main_gem.name, source="verifier",
    )
    gen_power = (
        (illusion_charges(equipped_names) and allow_power_supply)
        or (
            "siphoning strike" in equipped_names
            and bool(cfg.get("conditionEnemyShocked"))
            and has_qstaff_for_siphon
            and allow_power_supply
        )
        or (
            "profane ritual" in equipped_names
            and "sacrifice" in equipped_names
            and _credit_allowed("corpse_skills_need_corpses", "", actor="Sacrifice", action="Profane Ritual", source="verifier")
        )
        or (has_combo_power_chimes and allow_power_supply)
    )
    consumes_power_every_use = takes_found_power(game_data, main_gem, supports or (), stats, equipped_names)
    consumes_frenzy_every_use = takes_found_frenzy(game_data, main_gem, supports or ())
    if stats.resonance_keystone:
        if gen_frenzy and not consumes_power_every_use:
            cfg["usePowerCharges"] = True
        if gen_power:
            cfg["useEnduranceCharges"] = True
    else:
        if gen_frenzy and not consumes_frenzy_every_use:
            cfg["useFrenzyCharges"] = True
        if gen_power and not consumes_power_every_use:
            cfg["usePowerCharges"] = True

    from .rage_pricing import snapshot_stacks
    stacks = snapshot_stacks(main_gem, stats, witnesses, game_data,
                             supports=supports or sup_names, one_button=one_button)
    if stacks:
        cfg["multiplierRage"] = stacks
    from .minion_rage import minion_ramp_stacks
    minion_stacks = minion_ramp_stacks(main_gem, stats)
    if minion_stacks:
        cfg["multiplierMinionRage"] = minion_stacks

    # 5. Capability-driven Combat States (Crossbow, Traps, Totems, Companions, Curses, Marks, Exposures, Leech)
    if bool(skill_flags.get("crossbow")) or "ammunition" in tags or stats.reload_time > 0.0:
        cfg["conditionReloadedRecently"] = True
    if bool(skill_flags.get("trap")) or "trap" in tags:
        cfg["TriggeredTrapsRecently"] = True
        cfg["conditionThrownTrapOrMineRecently"] = True
        cfg["multiplierTrapTriggeredRecently"] = min(8, max(1, int(round(3.0 * hit_speed))))
    from .totem_placement import has_paid_totem
    if has_paid_totem(
        main_gem, stats, equipped_names,
        skill_flags=skill_flags, group_witnesses=group_witnesses, game_data=game_data,
    ):
        cfg["conditionHaveTotem"] = True
        cfg["conditionSummonedTotemRecently"] = True
    if stats.have_companion or any(k in equipped_names for k in ("tamed companion", "summon squire")):
        cfg["companionInPresence"] = True

    curse_set = {
        "despair", "conductivity", "flammability", "hypothermia",
        "vulnerability", "enfeeble", "temporal chains", "elemental weakness",
    }
    if (equipped_names & curse_set) and not stats.cannot_apply_curses and "rakiata's flow" not in sup_set:
        _has_blasphemy_v = "blasphemy" in equipped_names or bool(getattr(stats, "blasphemy_curses", None))
        if _has_blasphemy_v or _credit_allowed(
            "manual_curse_boss_uptime", "uptime", actor="Curse", source="verifier"
        ):
            cfg["conditionEnemyCursed"] = True
            cfg["conditionCursedEnemyRecently"] = True
    if has_manual_recent_mark(utility_groups, group_witnesses, one_button=one_button, game_data=game_data):
        cfg["conditionCastMarkRecently"] = True
    if bool(skill_flags.get("warcry")) or "warcry" in tags or any(n.endswith(" cry") for n in equipped_names):
        cfg["conditionUsedWarcryRecently"] = True
        cfg["conditionUsedWarcryInPast8Seconds"] = True
    # Chaos Inoculation is always at Full Life (1/1 HP), which Zealot's Oath requires.
    if stats.chaos_immune and stats.life <= 1.0:
        cfg["conditionFullLife"] = True

    # Preserve/witness Trinity Resonance from live elemental damage shares so it is never silently wiped to 0.
    if "trinity" in equipped_names:
        is_trinity_proxy_or_fake = bool(tags & {"totem", "trap", "minion"}) or mlow == "flame wall"
        cfg["configResonanceCount"] = 0 if is_trinity_proxy_or_fake else paid_affinity(stats, hit_speed)

    if "flame wall" in equipped_names and ("projectile" in tags or bool(skill_flags.get("projectile"))):
        cfg["flameWallAddedDamage"] = True

    if "scavenged plating" in equipped_names and can_credit_break:
        cfg["scavengedPlatingStacks"] = 10
    if stats.life_leech_rate > 0.0:
        cfg["conditionLeeching"] = True
        cfg["conditionLeechingLife"] = True
    if stats.mana_leech_rate > 0.0 and stats.mana > 0.0:
        cfg["conditionLeeching"] = True
        cfg["conditionLeechingMana"] = True
    if stats.es_leech_rate > 0.0:
        cfg["conditionLeeching"] = True
        cfg["conditionLeechingEnergyShield"] = True
    if stats.can_impale:
        cfg["conditionImpaledRecently"] = True
    if stats.can_blind:
        cfg["conditionEnemyBlinded"] = True
    if stats.can_maim:
        cfg["conditionEnemyMaimed"] = True
    if stats.can_intimidate:
        cfg["conditionEnemyIntimidated"] = True
    if can_pin and _credit_allowed("pin_and_pacify", "boss_uptime", actor=main_gem.name, source="verifier"):
        cfg["conditionEnemyPinned"] = True
        cfg["conditionPinnedEnemyRecently"] = True
    if stats.energy_shield >= 200.0 and (stats.es_regen + stats.es_leech_rate + stats.es_recharge_rate) > 0.0:
        cfg["conditionHaveEnergyShield"] = True
    if crit_up_4s >= 0.75:
        cfg["conditionCritRecently"] = True

    asc_notables = {str(x).lower() for x in (stats.allocated_asc_notables or [])}
    boss_states(cfg, main_gem, stats, active_witnesses, hit_speed, group_witnesses)
    if "refracted infusion" in asc_notables and bool(
        equipped_names & {"frost bomb", "orb of storms", "siphon elements", "living bomb", "frost wall", "snap"}
    ):
        cfg["conditionInfusionConsumedRecently"] = True
    if mlow == "incendiary shot" and "rapid shot" in util_gem_names and not one_button:
        cfg["incendiaryShotConsumedHeat"] = True
    from .rotation_optimizer import requires_wall_shatter
    if requires_wall_shatter(main_gem) and freeze_dc.shatter_group_index > 1:
        cfg["conditionShieldWallSlammed"] = True
    if mlow == "incendiary shot":
        from .official_credit import cautious_rate as _ver_cautious_rate

        if _credit_allowed("overlap_single_ignite", "merged_hit", actor=main_gem.name, source="verifier"):
            cfg["incendiaryShotFragmentsHit"] = max(
                1, int(round(float(_ver_cautious_rate("overlap_single_ignite")) * float(stats.projectile_count or 1.0)))
            )
        else:
            cfg["incendiaryShotFragmentsHit"] = 1

    if any(n in equipped_names for n in ("inexorable critical", "inexorable critical i", "inexorable critical ii")):
        cfg["SecondsSinceInevitableCrit"] = max(1, int(round(1.0 / hit_speed)))

    from .combat_mechanics import restrict_unproven_config
    restrict_unproven_config(cfg, main_gem)
    return cfg, freeze_dc


def missing_passive_allocations(game_data, requested, actual_nodes, actual_sets):
    """Compare paid allocations, leaving special connection rules to PoB."""
    nodes = set(map(int, actual_nodes))
    sets = {int(n): int(ws) for n, ws in actual_sets.items()}
    wanted = {int(n): int(ws) for n, ws in (requested.get("weaponSets") or {}).items()}
    missing = set()
    for n in set(map(int, requested.get("nodes") or ())) | wanted.keys():
        node = game_data.nodes.get(n, {})
        if (node.get("isClassStart") or node.get("isAscendancyStart")
                or node.get("type") in ("ClassStart", "AscendClassStart")
                or (node.get("isFreeAllocate") and node.get("isGrantedPassive"))):
            continue
        if n not in nodes or sets.get(n, 0) != wanted.get(n, 0):
            missing.add(n)
    return missing


def _missing_xml_allocations(game_data, spec, xml):
    """Preview can prune an invalid branch *before* emitting an otherwise valid XML."""
    tree = ET.fromstring(xml).find("Tree")
    if tree is None:
        raise ValueError("Missing passive tree")
    index = int(tree.get("activeSpec", "1")) - 1
    specs = tree.findall("Spec")
    if not 0 <= index < len(specs):
        raise ValueError("Missing active passive tree")
    active = specs[index]
    nodes = [int(n) for n in active.attrib["nodes"].split(",") if n]
    sets = {int(n): ws for ws in (1, 2, 3) for group in active.findall(f"WeaponSet{ws}")
            for n in group.get("nodes", "").split(",") if n}
    return missing_passive_allocations(game_data, spec, nodes, sets)


def verify_build_spec(
    worker: PoBWorker,
    game_data: GameData,
    spec: dict[str, Any],
    main_gem: GemInfo,
    tier: BudgetTier | None = None,
    one_button: bool = False,
    run_partner_ablation: bool = False,
    inspect_roundtrip_xml: bool = False,
    inspection_evidence: dict | None = None,
    rotation_witness: dict | None = None,
    loaded: bool = False,
) -> VerificationReport:
    """Run full PoB2-witnessed mechanical verification, duty-cycle scoring, optional ablation & XML round-trip."""
    import re

    if rotation_witness is not None:
        rotation_witness.clear()
    if inspection_evidence is not None:
        inspection_evidence.clear()

    from poe2_engine.granted_synergies import granted_support_sockets, is_item_main_skill, item_skill_grant
    from poe2_engine.optimizer import _default_stat_set_for_gem, resolve_stat_set_conditions_from_groups

    one_button = one_button or bool(spec.get("one_button"))
    work_spec = copy.deepcopy(spec)
    # 1. Strip all conditional combat flags first so PoB2 witnesses true buildup/ailment rates cleanly
    neutral_cfg = {
        k: v
        for k, v in (work_spec.get("config") or HONEST_BOSS_CONFIG).items()
        if k in ("enemyIsBoss", "enemyLevel", "enemyPhysicalReduction", "enemyDistance")
    }
    neutral_cfg["purpleFlameStacks"] = 0
    neutral_cfg.setdefault("enemyIsBoss", "Pinnacle")
    neutral_cfg.setdefault("enemyLevel", 82)
    work_spec["config"] = neutral_cfg
    work_spec["includeGroupWitness"] = True
    work_spec["includeExports"] = False
    from .offering import missing_offering_targets

    missing = missing_offering_targets(
        game_data, work_spec.get("skills") or [], work_spec.get("activeWeaponSet", 1), work_spec.get("items"),
        nodes=work_spec.get("nodes"),
    )
    for idx in missing:
        work_spec["skills"][idx]["enabled"] = False
    suspended_marks = suspend_mark_buffs(work_spec.get("skills") or [])

    if loaded and hasattr(worker, "evaluate_skills_fast") and work_spec.get("skills"):
        ev0 = worker.evaluate_skills_fast(
            work_spec["skills"],
            int(work_spec.get("mainSocketGroup", 1) or 1),
            config=neutral_cfg,
            include_group_witness=True,
            include_exports=False,
        )
    else:
        ev0 = worker.evaluate_spec(work_spec)
    if not ev0.ok:
        return VerificationReport(
            valid=False,
            hard_violations=[f"pob_eval_failed:{ev0.error or 'unknown'}"],
        )
    # Tree, items, jewels, and activeWeaponSet are now loaded; subsequent probes that only
    # mutate skills/config can use evaluate_skills_fast unless ev0 reported disabled slots
    # (which ENGINE_EVAL_SPEC augments from requested weapon slots).
    can_fast = bool(hasattr(worker, "evaluate_skills_fast") and not ev0.stats.disabled_item_slots)
    fast_accepts_kw = False
    fast_params: set[str] = set()
    if can_fast:
        try:
            _sig_params = _inspect.signature(worker.evaluate_skills_fast).parameters
            fast_params = set(_sig_params)
            fast_accepts_kw = any(p.kind is _inspect.Parameter.VAR_KEYWORD for p in _sig_params.values())
        except (TypeError, ValueError):
            can_fast = False
    loaded_cfg: dict[str, Any] | None = dict(neutral_cfg) if can_fast else None

    def _eval_work(
        target_spec: dict[str, Any],
        *,
        include_exports: bool = False,
        include_group_witness: bool | None = None,
    ) -> EvaluationResult:
        nonlocal loaded_cfg
        gw = bool(target_spec.get("includeGroupWitness", True)) if include_group_witness is None else include_group_witness
        if can_fast and target_spec.get("skills") and (not include_exports or fast_accepts_kw or "include_exports" in fast_params):
            cfg = target_spec.get("config")
            send_cfg = None if (loaded_cfg is not None and cfg == loaded_cfg) else cfg
            fast_kwargs: dict[str, Any] = {"config": send_cfg}
            if fast_accepts_kw or "include_exports" in fast_params:
                fast_kwargs["include_exports"] = include_exports
            if fast_accepts_kw or "include_group_witness" in fast_params:
                fast_kwargs["include_group_witness"] = gw
            res = worker.evaluate_skills_fast(
                target_spec["skills"],
                int(target_spec.get("mainSocketGroup", 1) or 1),
                **fast_kwargs,
            )
            if send_cfg is not None:
                loaded_cfg = dict(send_cfg)
            return res
        res = worker.evaluate_spec(dict(target_spec, includeExports=include_exports, includeGroupWitness=gw))
        loaded_cfg = dict(target_spec.get("config") or {}) if (can_fast and res.ok) else None
        return res

    # Collect main supports, spirit gems & utility groups from spec["skills"]
    skills_list = work_spec.get("skills") or []
    main_idx = max(1, int(work_spec.get("mainSocketGroup", 1) or 1)) - 1
    main_grp = skills_list[main_idx] if 0 <= main_idx < len(skills_list) else (skills_list[0] if skills_list else {"gems": []})
    main_sup_gems: list[GemInfo] = []
    main_sup_names: list[str] = []
    for g_entry in (main_grp.get("gems") or [])[1:]:
        if g_entry.get("enabled", True) is False:
            continue
        gobj = game_data.gems_by_name.get(str(g_entry.get("name", ""))) or game_data.gems_by_id.get(str(g_entry.get("id", "")))
        if gobj and gobj.is_support:
            main_sup_gems.append(gobj)
            main_sup_names.append(gobj.name)

    spirit_gems: list[GemInfo] = []
    util_groups: list[dict[str, Any]] = []
    for idx, grp in enumerate(skills_list):
        if idx == main_idx or grp.get("enabled", True) is False:
            continue
        gems = grp.get("gems") or []
        if not gems or gems[0].get("enabled") is False:
            continue
        g0 = game_data.gems_by_name.get(str(gems[0].get("name", ""))) or game_data.gems_by_id.get(str(gems[0].get("id", "")))
        if g0 and (g0.spirit_cost > 0 or g0.is_spirit) and "ammunition" not in set(g0.tags):
            spirit_gems.append(g0)
        else:
            util_groups.append(grp)

    # 2. Witness earned config & sync main skill statSet (e.g. Fragmentation Rounds Projectile vs Vs Frozen!)
    witnessed_cfg, freeze_dc = witness_earned_config(
        spec.get("config") or HONEST_BOSS_CONFIG,
        main_gem,
        spirit_gems,
        util_groups,
        ev0.stats,
        group_witnesses=ev0.group_witnesses,
        one_button=one_button,
        supports=main_sup_gems,
        game_data=game_data,
    )
    work_spec["config"] = witnessed_cfg
    restore_earned_mark_buffs(suspended_marks, freeze_dc, ev0, one_button)

    def _sync_conditional_stat_set(grp_dict: dict[str, Any], cfg_dict: dict[str, Any], groups: list[dict[str, Any]]) -> None:
        mlow_ss = main_gem.name.strip().lower()
        has_conditional_statset = (
            game_data.gem_has_skill_type(main_gem, "SkillConsumesFreeze")
            or game_data.gem_has_skill_type(main_gem, "SkillConsumesPowerChargesOnUse")
            or len(main_gem.stat_sets or ()) >= 2
        )
        for g_entry in grp_dict.get("gems", ()):
            gobj = game_data.gems_by_name.get(str(g_entry.get("name", ""))) or game_data.gems_by_id.get(str(g_entry.get("id", "")))
            if gobj and not gobj.is_support and gobj.name.lower() == mlow_ss:
                if has_conditional_statset or "statSet" not in g_entry:
                    ss = _default_stat_set_for_gem(
                        main_gem,
                        offense_profile=spec.get("offenseProfile", ""),
                        **resolve_stat_set_conditions_from_groups(
                            cfg_dict, groups, spirit_gems, one_button=one_button, game_data=game_data, main_gem=main_gem
                        ),
                    )
                    if ss:
                        g_entry["statSet"] = ss
                    else:
                        g_entry.pop("statSet", None)
                break

    if skills_list and main_grp.get("gems"):
        _sync_conditional_stat_set(main_grp, witnessed_cfg, util_groups)
    select_bell_shockwaves(util_groups)

    # A paid detonation needs a separate usable skill and `gas_cloud_detonation` credit.
    # Enforce on EVERY build selecting the Explosion statSet (`parts[1]`), regardless of group label
    # (closing the label-mismatch bypass when `active` was previously empty) or `one_button`.
    from .gas_rotation import gas_parts, has_ignited_trail, needs_poisoned_target, paid_ground_stats
    from .official_credit import allowed as _det_allowed
    detonation = None
    parts = gas_parts(game_data, main_gem)
    _gas_fuse_s = {"gas grenade": 2.0, "pestilent volley": 0.6}.get(main_gem.name.strip().lower(), 0.0)
    if (parts and needs_poisoned_target(main_gem) and main_grp["gems"][0].get("statSet") in parts
            and not witnessed_cfg.get("conditionEnemyPoisoned")):
        return VerificationReport(valid=False, hard_violations=["unpoisoned_gas_cloud"], witnessed_config=witnessed_cfg)
    if parts and main_grp["gems"][0].get("statSet") == parts[1]:
        from .optimizer import _spirit_hosted, is_usable_detonator
        from .rotation_optimizer import paid_detonation
        if one_button or not _det_allowed("gas_cloud_detonation", "", actor=main_gem.name, source="verifier"):
            return VerificationReport(valid=False, hard_violations=["unwitnessed_cloud_detonation"],
                                      repair_hints=["replace_slow_detonator"], witnessed_config=witnessed_cfg)
        active: set[str] = set()
        for g in util_groups:
            if not g.get("enabled", True):
                continue
            lbl_low = str(g.get("label") or "").strip().lower()
            if lbl_low.startswith(("clear", "set-2 clear")) or _spirit_hosted(g, game_data):
                continue
            for gm in (g.get("gems") or ()):
                if gm.get("enabled", True) is False:
                    continue
                gname = str(gm.get("name") or "").strip()
                gobj = game_data.gems_by_name.get(gname)
                if gname and is_usable_detonator(gobj):
                    active.add(gname)
        if active:
            probe = copy.deepcopy(work_spec)
            probe["skills"][main_idx]["gems"][0]["statSet"] = parts[0]
            cloud = _eval_work(probe, include_exports=False)
            duration = next((w.duration for w in cloud.group_witnesses if w.gem_name == main_gem.name
                             and w.weapon_set == ev0.active_weapon_set), 0)
            for w in cloud.group_witnesses:
                partner = game_data.gems_by_name.get(w.gem_name)
                if (w.gem_name != main_gem.name and w.gem_name in active and w.average_damage > 0
                        and w.weapon_set == ev0.active_weapon_set and is_usable_detonator(partner)
                        and paid_detonation(ev0.stats, w, partner, duration=duration, fuse_delay=_gas_fuse_s)):
                    detonation = (w, partner)
                    break
        if not detonation:
            # The trainer can now compare the independently re-scored solo setup.
            return VerificationReport(valid=False, hard_violations=["unwitnessed_cloud_detonation"],
                                      repair_hints=["replace_slow_detonator"], witnessed_config=witnessed_cfg)
        witnessed_cfg["ascDetonatedByDetonator"] = True

    # Planned Fuse (`grenade_only_detonate_from_detonators`, Stats[22687]) prevents grenades from exploding on timer!
    # Reject builds linking Planned Fuse on a grenade skill without an enabled, active-weapon-set, non-1-button Detonator.
    has_planned_fuse = any(
        str(gm.get("name") or "").strip().lower() == "planned fuse" and gm.get("enabled", True) is not False
        for gm in (main_grp.get("gems") or ())
    )
    if has_planned_fuse:
        from .optimizer import _spirit_hosted, is_usable_detonator
        pf_det_ok = False
        if not one_button:
            pf_names: set[str] = set()
            for g in util_groups:
                if not g.get("enabled", True):
                    continue
                lbl_low = str(g.get("label") or "").strip().lower()
                if lbl_low.startswith(("clear", "set-2 clear")) or _spirit_hosted(g, game_data):
                    continue
                for gm in (g.get("gems") or ()):
                    if gm.get("enabled", True) is False:
                        continue
                    gname = str(gm.get("name") or "").strip()
                    if gname and is_usable_detonator(game_data.gems_by_name.get(gname)):
                        pf_names.add(gname)
            if pf_names:
                pf_det_ok = any(
                    w.index != main_idx + 1
                    and w.gem_name in pf_names
                    and w.average_damage > 0
                    and w.weapon_set in (0, ev0.active_weapon_set)
                    for w in (ev0.group_witnesses or ())
                )
        if not pf_det_ok:
            return VerificationReport(
                valid=False,
                hard_violations=["planned_fuse_without_detonator"],
                repair_hints=["remove_planned_fuse_or_add_detonator"],
                witnessed_config=witnessed_cfg,
            )

    work_spec["includeExports"] = bool(inspect_roundtrip_xml)
    ev = _eval_work(work_spec, include_exports=False)
    if not ev.ok:
        return VerificationReport(
            valid=False,
            hard_violations=[f"pob_witness_eval_failed:{ev.error or 'unknown'}"],
            witnessed_config=witnessed_cfg,
        )
    loaded_matches_work_spec = True

    # Charges, movement and the selected part can change the action rate
    # relative to the neutral pass. Export a snapshot for the final cadence.
    from .rage_pricing import snapshot_stacks
    final_rage = snapshot_stacks(main_gem, ev.stats, ev.group_witnesses, game_data,
                                 supports=main_sup_gems, one_button=one_button, weapon_set=ev.active_weapon_set)
    from .minion_rage import minion_ramp_stacks
    final_minion = minion_ramp_stacks(main_gem, ev.stats)
    affinity = witnessed_cfg.get("configResonanceCount")
    if affinity is not None:  # the conditions above can change which element a hit counts for
        from .combat_mechanics import paid_affinity
        from .rotation_optimizer import release_period
        is_trinity_proxy_or_fake = bool(set(main_gem.tags) & {"totem", "trap", "minion"}) or main_gem.name.strip().lower() == "flame wall"
        release = release_period(main_gem, next((g for g in ev.group_witnesses or () if g.index == 1), None), ev.stats.speed)
        affinity = 0 if is_trinity_proxy_or_fake else paid_affinity(ev.stats, 1 / release if release else None)
    if (final_rage != witnessed_cfg.get("multiplierRage", 0)
            or final_minion != witnessed_cfg.get("multiplierMinionRage", 0)
            or affinity != witnessed_cfg.get("configResonanceCount")):
        witnessed_cfg["multiplierRage"] = final_rage
        witnessed_cfg["multiplierMinionRage"] = final_minion
        if affinity is not None:
            witnessed_cfg["configResonanceCount"] = affinity
        ev = _eval_work(work_spec, include_exports=False)
        if not ev.ok:
            return VerificationReport(valid=False, hard_violations=["pob_rage_snapshot_failed"])
        loaded_matches_work_spec = True

    # The neutral pass knows no charges, exposure or other conditions. A build whose own hits Shock for long enough only
    # with those has earned the Shock as well, unless the skill would then deal its damage with another part.
    part = (main_grp.get("gems") or [{}])[0].get("statSet")
    if not witnessed_cfg.get("conditionEnemyShocked") and has_sustained_shock(
            ev.stats, boss_witnesses(list(ev.group_witnesses or ()), one_button)):
        witnessed_cfg["conditionEnemyShocked"] = True
        _sync_conditional_stat_set(main_grp, witnessed_cfg, util_groups)
        shocked = _eval_work(work_spec, include_exports=False)
        if shocked.ok and main_grp["gems"][0].get("statSet") == part:
            ev = shocked
            loaded_matches_work_spec = True
        else:
            witnessed_cfg.pop("conditionEnemyShocked")
            _sync_conditional_stat_set(main_grp, witnessed_cfg, util_groups)
            loaded_matches_work_spec = False

    # First Sting (PS[6300], +50% Poison Chance vs non-poisoned) fires on neutral pass ev0 (`conditionEnemyPoisoned=False`)
    # and turns OFF once `conditionEnemyPoisoned=True`. Re-check actual sustained Poison on `ev` so 0%-base-poison builds
    # cannot self-bootstrap permanent `conditionEnemyPoisoned=True`!
    if witnessed_cfg.get("conditionEnemyPoisoned") and main_gem.name.strip().lower() != "dark effigy":
        ev_wits = boss_witnesses(
            [gw for gw in (ev.group_witnesses or ()) if not str(gw.label or "").strip().lower().startswith(("clear", "set-2 clear"))],
            one_button,
        )
        sustained_p = _probabilistic_uptime(ev.stats.poison_chance, max(0.25, ev.stats.speed), 4.0)
        for gw in ev_wits:
            sustained_p = max(sustained_p, _probabilistic_uptime(gw.poison_chance, max(0.25, gw.speed), 4.0))
        if sustained_p < 0.70 and ev.stats.poison_dps <= 100.0:
            witnessed_cfg.pop("conditionEnemyPoisoned", None)
            _sync_conditional_stat_set(main_grp, witnessed_cfg, util_groups)
            ev = _eval_work(work_spec, include_exports=False)
            if not ev.ok:
                return VerificationReport(valid=False, hard_violations=["pob_poison_recheck_failed"])
            loaded_matches_work_spec = True

    # Recompute duty cycle against final witnessed Frozen/Unfrozen DPS
    cycle = paid_detonation(ev.stats, *detonation, fuse_delay=_gas_fuse_s) if detonation else None
    cycle_note = f"One release per cloud, {cycle.speed:.3f} explosions/s" if cycle else ""
    if (parts and not detonation and main_grp["gems"][0].get("statSet") == parts[0]
            and any(w.is_reservation and has_ignited_trail(game_data, game_data.gems_by_name.get(w.gem_name))
                    for w in ev.group_witnesses)):
        # Compare movement against the cloud even when the cloud alone
        # deals zero DPS. Export the winning PoB part, simulate its paid rate.
        main_grp["gems"][0]["statSet"] = parts[1]
        blast = _eval_work(work_spec, include_exports=False)
        paid, note = paid_ground_stats(game_data, main_gem, ev, ev, blast, copies=not one_button)
        if note:
            ev, cycle, cycle_note = blast, paid, note
            loaded_matches_work_spec = True
        else:
            main_grp["gems"][0]["statSet"] = parts[0]
            loaded_matches_work_spec = False
    if inspect_roundtrip_xml:
        fast_xml = ""
        fast_json = ""
        if loaded_matches_work_spec and callable(getattr(worker, "export_xml_fast", None)):
            try:
                fast_res = worker.export_xml_fast(include_poe2_json=False)
                if isinstance(fast_res, tuple) and len(fast_res) == 2 and isinstance(fast_res[0], str):
                    fast_xml = fast_res[0]
                    fast_json = fast_res[1] if isinstance(fast_res[1], str) else ""
            except Exception:
                fast_xml, fast_json = "", ""
        if fast_xml:
            from dataclasses import replace as _dc_replace
            ev = _dc_replace(ev, pob_xml=fast_xml, poe2_build_json=(fast_json or ev.poe2_build_json))
        else:
            ev_xml = _eval_work(work_spec, include_exports=True, include_group_witness=False)
            if ev_xml.ok and ev_xml.pob_xml:
                from dataclasses import replace as _dc_replace
                ev = _dc_replace(ev, pob_xml=ev_xml.pob_xml, poe2_build_json=ev_xml.poe2_build_json)
    # The cycle already includes one release per cloud. Avoid also charging
    # the generic four-second partner refresh.
    groups = [w for w in ev.group_witnesses if not detonation or w.index != detonation[0].index]
    freeze_dc = compute_freeze_duty_cycle(
        main_gem, main_sup_gems, cycle or ev.stats, groups, one_button=one_button, game_data=game_data
    )
    if cycle:
        freeze_dc.duty_cycle_mult *= cycle.speed / ev.stats.speed
    st = ev.stats
    violations: list[str] = []
    warnings: list[str] = []
    hints: list[str] = []

    def _add_violation(v: str, hint: str = "") -> None:
        if v not in violations:
            violations.append(v)
        if hint and hint not in hints:
            hints.append(hint)

    for idx, (available, required) in missing.items():
        _add_violation(f"offering_without_skeletons:{idx + 1}:{available}/{required}", "check_cast_set_skeletons")

    # --- INVARIANT 1: Disabled Item Slots & Invoker Body-Armour-Spirit Dependency ---
    from .tree_recovery import weapon_requirement_issues
    for issue in weapon_requirement_issues(game_data, work_spec):
        _add_violation(issue, "repair_weapon_requirements")
    if st.disabled_item_slots:
        _add_violation(
            "disabled_item_slots:" + ",".join(st.disabled_item_slots),
            "clear_disabled_slots",
        )
    asc_notables_low = {n.strip().lower() for n in st.allocated_asc_notables}
    has_body_armour = any(
        str(it.get("slot", "")) == "Body Armour" and str(it.get("raw", "")).strip()
        for it in (work_spec.get("items") or ())
    ) and ("Body Armour" not in st.disabled_item_slots)
    if "lead me through grace..." in asc_notables_low and not has_body_armour:
        _add_violation("invoker_grace_without_body_armour", "evict_body_armour_disabler")

    # --- INVARIANT 2: Attributes & Spirit ---
    if st.str_val + 1e-4 < st.req_str:
        _add_violation(f"str_deficit:{st.str_val:.0f}<{st.req_str:.0f}", "repair_attributes")
    if st.dex_val + 1e-4 < st.req_dex:
        _add_violation(f"dex_deficit:{st.dex_val:.0f}<{st.req_dex:.0f}", "repair_attributes")
    if st.int_val + 1e-4 < st.req_int:
        _add_violation(f"int_deficit:{st.int_val:.0f}<{st.req_int:.0f}", "repair_attributes")
    if st.spirit_unreserved < -1e-4:
        _add_violation(f"negative_spirit_unreserved:{st.spirit_unreserved:.1f}", "repair_spirit")

    # --- INVARIANT 3: Unarmed Keystone (`Hollow Palm Technique`) & Ascendancy-Granted Skill Weapons ---
    ks_low = {k.strip().lower() for k in st.allocated_keystones}
    if "hollow palm technique" in ks_low and st.has_equipped_weapon:
        _add_violation("hollow_palm_while_armed", "evict_dead_keystone:Hollow Palm Technique")

    _asc_grants_main = False
    if main_gem.from_item and not is_item_main_skill(main_gem):
        from .data_extractor import allocated_stats as _alloc_stats_check
        _m_low_g = main_gem.name.strip().lower()
        for _nid in (work_spec.get("nodes") or ()):
            _nm = game_data.nodes.get(int(_nid))
            if not _nm or not _nm.get("ascendancyName"):
                continue
            for _ln in _alloc_stats_check(_nm, _nid, work_spec.get("attributeChoices")):
                _mg = re.search(r"Grants Skill:\s*(.+)$", str(_ln).strip(), re.I)
                if _mg and _mg.group(1).strip().lower() == _m_low_g:
                    _asc_grants_main = True
                    break
            if _asc_grants_main:
                break
    _DEFAULT_WEAPON_ATTACKS = frozenset({
        "bow shot", "crossbow shot", "mace strike", "quarterstaff strike",
        "spear stab", "sword slash", "dagger slash", "claw slash",
        "axe slash", "flail strike", "staff strike",
    })
    if is_item_main_skill(main_gem) or (
        main_gem.from_item
        and not _asc_grants_main
        and main_gem.name.strip().lower() not in _DEFAULT_WEAPON_ATTACKS
    ):
        from .official_credit import allowed as _oc_item_allowed

        grant = item_skill_grant(work_spec.get("items"), main_gem, work_spec.get("activeWeaponSet", 1))
        if not grant or (main_grp.get("grantSlot") and main_grp.get("grantSlot") != grant[0]):
            _add_violation(f"main_skill_without_its_item:{main_gem.name}", "equip_granting_unique")
        elif len(main_sup_gems) > granted_support_sockets(grant[1]):
            _add_violation(f"granted_skill_sockets:{len(main_sup_gems)}>{granted_support_sockets(grant[1])}",
                           "remove_support")
        if is_item_main_skill(main_gem) and not _oc_item_allowed(
            "item_granted_main_skill", "dash", actor=main_gem.name, source="verifier",
        ):
            _add_violation(f"unverified_item_granted_main_skill:{main_gem.name}", "require_verified_main_skill")
        if main_gem.name == "Tear Through Reality":
            orig_skills = spec.get("skills") or []
            orig_lead_ss = ((orig_skills[0].get("gems") or [{}])[0].get("statSet")) if orig_skills else None
            lead_ss = (main_grp.get("gems") or [{}])[0].get("statSet")
            main_gw_ss = next((g.stat_set for g in (ev.group_witnesses or ()) if g.index == 1), 0)
            if orig_lead_ss == 2 or lead_ss == 2 or main_gw_ss == 2:
                _add_violation("unverified_stat_set:Tear Through Reality:2", "select_dash_stat_set")

    w1_classes = _normalize_weapon_classes(st.equipped_weapon1_type)
    # Validate enabled reservations on the witnessed weapon set. A disabled
    # skill or an alternate-set setup does not spend Spirit on this set.
    if w1_classes:
        active_key = f"set{ev.active_weapon_set or 1}"
        for grp in skills_list:
            gems = grp.get("gems") or []
            if not gems or not grp.get("enabled", True) or not grp.get(active_key, True):
                continue
            lead = gems[0]
            if not lead.get("enabled", True):
                continue
            gem = game_data.gems_by_name.get(lead.get("name")) or game_data.gems_by_id.get(lead.get("id"))
            if gem and gem.spirit_cost > 0 and gem.weapon_types and w1_classes.isdisjoint(gem.weapon_types):
                _add_violation(
                    f"incompatible_spirit_skill_weapon:{gem.name}:{st.equipped_weapon1_type}",
                    f"replace_spirit_gem:{gem.name}",
                )

    from .data_extractor import allocated_stats
    active_ws = ev.active_weapon_set or 1
    active_set_key = f"set{active_ws}"
    if skill_requires_trap_weapon(main_gem) and not (w1_classes & {"Trap", "TrapTool"}):
        _add_violation(f"incompatible_trap_weapon:{st.equipped_weapon1_type or 'Unarmed'}", "equip_trap")
    for grp in skills_list:
        gems = grp.get("gems") or []
        if not gems or not grp.get("enabled", True) or not grp.get(active_set_key, True):
            continue
        for gd_entry in gems:
            if not gd_entry.get("enabled", True):
                continue
            t_gem = game_data.gems_by_name.get(gd_entry.get("name")) or game_data.gems_by_id.get(gd_entry.get("id"))
            if t_gem is main_gem or not skill_requires_trap_weapon(t_gem):
                continue
            if not (w1_classes & {"Trap", "TrapTool"}):
                _add_violation(
                    f"incompatible_trap_weapon:{t_gem.name}:{st.equipped_weapon1_type or 'Unarmed'}",
                    f"remove_incompatible_trap:{t_gem.name}",
                )
    for nid in (work_spec.get("nodes") or ()):
        nmeta = game_data.nodes.get(int(nid))
        if not nmeta or not nmeta.get("ascendancyName"):
            continue
        for ln in allocated_stats(nmeta, nid, work_spec.get("attributeChoices")):
            m_grant = re.search(r"Grants Skill:\s*(.+)$", str(ln).strip(), re.I)
            if not m_grant:
                continue
            gname = m_grant.group(1).strip()
            # The grant is legal, but Demon Form reverts at 1 Life. Do not
            # claim the player can sustain the form on a CI tree.
            if gname == "Demon Form" and ("chaos inoculation" in ks_low or (st.chaos_immune and st.life == 1)):
                warnings.append("unusable_granted_skill:Demon Form:Chaos Inoculation")
                hints.append("reselect_ascendancy_notable:Demon Form")
            ggem = game_data.gems_by_name.get(gname)
            if ggem and ggem.weapon_types and w1_classes:
                if not (set(ggem.weapon_types) & w1_classes):
                    _add_violation(
                        f"incompatible_ascendancy_skill_weapon:{gname}:{st.equipped_weapon1_type}",
                        f"reselect_ascendancy_notable:{gname}",
                    )

    # --- INVARIANT 4: Keystone Mutual Exclusions & Crippling Low-Mana CI + MoM ---
    for ks_a, ks_b in HARD_KEYSTONE_CONFLICTS:
        if ks_a in ks_low and ks_b in ks_low:
            _add_violation(f"keystone_conflict:{ks_a}+{ks_b}", f"evict_dead_keystone:{ks_b}")
    if "chaos inoculation" in ks_low and "eldritch battery" in ks_low and "mind over matter" not in ks_low:
        _add_violation(
            "keystone_conflict:chaos inoculation+eldritch battery_without_mom",
            "evict_dead_keystone:Eldritch Battery",
        )
    if st.chaos_immune and st.mind_over_matter_pct >= 50.0 and "eldritch battery" not in ks_low:
        _add_violation(
            "ci_mom_without_eldritch_battery",
            "evict_dead_keystone:Mind Over Matter",
        )

    # --- INVARIANT 5: Dead Conditional Skills, Dead Freeze-Consume Supports, Hotfix 9 & Captured Minion Integrity ---
    mlow_verify = main_gem.name.strip().lower()
    if "Calculated Traps" in main_sup_names and not resolve_stat_set_conditions_from_groups(
        witnessed_cfg, util_groups, one_button=one_button, game_data=game_data
    )["has_detonator"]:
        _add_violation("calculated_traps_without_detonator", "remove_calculated_traps_or_equip_detonator")
    from .charge_cycle import needs_frenzy
    if needs_frenzy(game_data, main_gem):
        if not witnessed_cfg.get("useFrenzyCharges"):
            _add_violation(mlow_verify.replace(" ", "_") + "_without_frenzy_source", "verify_charge_setup")
        elif not witnessed_cfg.get("overrideFrenzyCharges"):
            warnings.append("conditional_frenzy_requires_parry")
            if spec.get("requireIndependentCharges"):
                _add_violation("no_independent_frenzy_opener", "find_independent_producer")
    main_g0 = (main_grp.get("gems") or [{}])[0] if (main_grp.get("gems")) else {}
    main_cnt_val = int(main_g0.get("count", 1) or 1)
    if main_cnt_val > 1 and (
        game_data.gem_has_skill_type(main_gem, "SkillConsumesFreeze") and "minion" not in set(main_gem.tags)
    ):
        _add_violation("hotfix9_fragmentation_multi_explosion_count", "reset_main_count_to_1")
    if mlow_verify in ("summon spectre", "tamed companion"):
        sm_id = str(main_g0.get("skillMinion") or main_grp.get("skillMinion") or "").strip()
        cm_obj = game_data.captured_minions_by_id.get(sm_id) if sm_id else None
        if cm_obj is None or cm_obj.attack_time <= 0.05:
            _add_violation(f"invalid_captured_minion_or_zero_attack_time:{sm_id or 'missing'}", "reselect_captured_minion")
        elif cm_obj.is_unique_boss:
            if mlow_verify == "summon spectre" or str(work_spec.get("ascendancyName", "")).strip().lower() != "spirit walker":
                _add_violation(f"illegal_unique_boss_captured_minion:{cm_obj.name}", "reselect_captured_minion")

    for grp in skills_list:
        if grp.get("enabled", True) is False:
            continue
        gems = grp.get("gems") or []
        if not gems:
            continue
        g0_name = str(gems[0].get("name", "")).strip().lower()
        if g0_name == "charged staff" and not witnessed_cfg.get("usePowerCharges"):
            _add_violation("charged_staff_without_power_charges", "drop_dead_charged_staff")
        if g0_name in ("blazing vortex", "tornado shot"):
            grp_sup_lows = {
                str(ge.get("name", "")).strip().lower()
                for ge in gems[1:]
                if ge.get("enabled", True) is not False
            }
            g0_cnt = int(gems[0].get("count", 1) or 1)
            if "breachlord's amalgam" in grp_sup_lows or (
                (grp is main_grp or bool(grp.get("includeInFullDPS", False))) and g0_cnt > 1
            ):
                _add_violation("hotfix9_tornado_returning_projectiles_zero_damage", "strip_returning_projectiles")

    has_freeze_consume_support = any(
        game_data.gem_has_skill_type(sg, "SkillConsumesFreeze") for sg in main_sup_gems
        if sg.name != discharge.SUPPORT or not discharge.blasts(main_gem.name, st, groups, one_button)
    )
    if has_freeze_consume_support and not freeze_dc.can_freeze_pinnacle:
        _add_violation("dead_freeze_consume_support_without_primer", "evict_dead_freeze_payoff_support")

    # Check if caller's requested spec["config"] claimed unearned conditions that PoB2 did NOT witness!
    orig_cfg = spec.get("config") or {}
    for key in (
        "ascDetonatedByDetonator",
        "decayConsumed",
        "conditionEnemyAlwaysDecayed",
        "decayInflictedPerSecond",
        "heraldOfChayulaDecay",
        "hazardTriggersPerSecond",
        "conditionUsedSkillFromReadyStanceRecently",
        "conditionEnemySunderedArmour",
        "pustuleDamageTaken",
        "conditionEnemyHasOpenWeakness",
        "conditionOpenWeaknessEnemyPresence",
        "conditionEnemyFireExposure",
        "conditionEnemyColdExposure",
        "conditionEnemyLightningExposure",
    ):
        if orig_cfg.get(key) and not witnessed_cfg.get(key):
            _add_violation(f"unearned_condition:{key}", "clear_unearned_condition")
    for num_key in ("configResonanceCount", "multiplierTailwind"):
        req_num = orig_cfg.get(num_key)
        if isinstance(req_num, (int, float)) and not isinstance(req_num, bool) and float(req_num) > 0.0:
            wit_num = float(witnessed_cfg.get(num_key) or 0.0)
            if float(req_num) > wit_num + 1e-6:
                _add_violation(f"unearned_condition:{num_key}", "clear_unearned_condition")
    if orig_cfg.get("conditionEnemyShocked") and not witnessed_cfg.get("conditionEnemyShocked"):
        _add_violation("unearned_condition:conditionEnemyShocked", "clear_unearned_shock")
    if orig_cfg.get("conditionEnemyFrozen") and not witnessed_cfg.get("conditionEnemyFrozen"):
        hint = "evict_freeze_blocker" if st.cold_cannot_freeze or st.cannot_freeze else "clear_unearned_freeze"
        _add_violation("unearned_condition:conditionEnemyFrozen", hint)
    if orig_cfg.get("usePowerCharges") and not witnessed_cfg.get("usePowerCharges"):
        _add_violation("unearned_condition:usePowerCharges", "clear_unearned_power_charges")
    if orig_cfg.get("useFrenzyCharges") and not witnessed_cfg.get("useFrenzyCharges"):
        _add_violation("unearned_condition:useFrenzyCharges", "clear_unearned_frenzy_charges")

    # --- INVARIANT 6: Support-Gem RPN Legality & Lineage Cap ---
    lineage_count = 0
    for grp in skills_list:
        if grp.get("enabled", True) is False:
            continue
        gems = [g for g in (grp.get("gems") or []) if g.get("enabled", True) is not False]
        if len(gems) <= 1:
            continue
        actives: list[GemInfo] = []
        sups: list[GemInfo] = []
        seen_fams: set[str] = set()
        for g_entry in gems:
            gobj = game_data.gems_by_name.get(str(g_entry.get("name", ""))) or game_data.gems_by_id.get(str(g_entry.get("id", "")))
            if not gobj:
                continue
            if gobj.is_support:
                sups.append(gobj)
                if gobj.is_lineage:
                    lineage_count += 1
                fams = {f.strip().lower() for f in support_family_keys(gobj) if f.strip()}
                if fams and (fams & seen_fams):
                    _add_violation(f"duplicate_support_family:{gobj.name}", "resync_supports")
                seen_fams.update(fams)
            else:
                actives.append(gobj)
        if actives:
            # Transitive addSkillTypes closure (e.g. Ahn's Citadel adds CreatesFissure,
            # unlocking Kaom's Madness / Seismic Upheaval; Culmination II unlocks Ailith's Chimes).
            extra_types_by_active: list[frozenset[int]] = [frozenset() for _ in actives]
            valid_sup: list[bool] = [False] * len(sups)
            changed = True
            while changed:
                changed = False
                for s_idx, s_gem in enumerate(sups):
                    for a_idx, a_gem in enumerate(actives):
                        if game_data.can_support_gem(a_gem, s_gem, extra_skill_types=extra_types_by_active[a_idx]):
                            if not valid_sup[s_idx]:
                                valid_sup[s_idx] = True
                                changed = True
                            if s_gem.add_skill_types and not (s_gem.add_skill_types <= extra_types_by_active[a_idx]):
                                extra_types_by_active[a_idx] = extra_types_by_active[a_idx] | s_gem.add_skill_types
                                changed = True
            for s_idx, s_gem in enumerate(sups):
                if not valid_sup[s_idx]:
                    _add_violation(f"illegal_support_link:{actives[0].name}+{s_gem.name}", "resync_supports")
    if tier is not None and tier.is_ssf and lineage_count > 0:
        _add_violation("ssf_lineage_support_forbidden", "resync_supports")

    # --- INVARIANT 7: Damage-Type Mismatched Curses & Rakiata's Flow Curse Anti-Synergy ---
    shares = st.damage_shares()
    phys_share = shares["Physical"]
    ele_share = shares["Fire"] + shares["Cold"] + shares["Lightning"]
    chaos_share = shares["Chaos"]
    has_rakiata_main = "rakiata's flow" in {s.lower() for s in main_sup_names}
    mismatches = []
    for grp in util_groups:
        gems = grp.get("gems") or []
        if not gems:
            continue
        g0_low = str(gems[0].get("name", "")).strip().lower()
        if g0_low == "elemental weakness" and ele_share < 0.10 and chaos_share >= 0.55:
            mismatches.append(g0_low)
            _add_violation("mismatched_curse:elemental_weakness_on_chaos_build", "swap_chaos_curse")
        elif g0_low == "elemental weakness" and has_rakiata_main:
            _add_violation("rakiatas_flow_with_ele_weakness_anti_synergy", "strip_rakiata_curses")
        elif g0_low == "vulnerability" and phys_share < 0.08 and chaos_share >= 0.70:
            mismatches.append(g0_low)
            _add_violation("mismatched_curse:vulnerability_on_chaos_build", "swap_chaos_curse")
        elif g0_low == "vulnerability" and phys_share < 0.08 and ele_share >= 0.75:
            mismatches.append(g0_low)
            _add_violation("mismatched_curse:vulnerability_on_elemental_build", "swap_elemental_curse")

    # --- INVARIANT 8: Single-Use Cost Affordability (Crossbow Reload-Amortized) ---
    if not st.blood_magic and not st.has_infernal_flame and st.mana_cost > 0:
        if st.mana_cost > st.mana_unreserved + 1.0 and st.mana_unreserved > 0:
            _add_violation(f"mana_cost_exceeds_pool:{st.mana_cost:.0f}>{st.mana_unreserved:.0f}", "repair_mana_cost")
    # Utility-skill mana sustain & single-cast pool guard (e.g. CI + Soulless Form collapsing mana regen,
    # or 110-Mana Pain Offering exceeding unreserved mana pool).
    if not st.blood_magic and not st.has_infernal_flame:
        eff_mana_rec = max(0.0, float(st.mana_regen or 0.0)) + max(0.0, float(st.mana_leech_rate or 0.0)) + max(0.0, float(st.mana_on_hit_rate or 0.0))
        paid_active_utils = [
            gw for gw in groups
            if (not gw.is_reservation)
            and gw.index != (main_idx + 1)
            and float(getattr(gw, "mana_cost", 0.0) or 0.0) > 0.0
        ]
        if paid_active_utils and eff_mana_rec < 4.0:
            _add_violation("unfunded_utility_mana_sustain", "restore_mana_regen_or_drop_soulless_form")
        if st.mana_unreserved > 0:
            for gw in paid_active_utils:
                if (gw.skewered > 0 or "offering" in str(gw.gem_name or "").strip().lower()) and gw.mana_cost > st.mana_unreserved + 1.0:
                    _add_violation(
                        f"utility_mana_cost_exceeds_pool:{gw.gem_name}:{gw.mana_cost:.0f}>{st.mana_unreserved:.0f}",
                        "repair_mana_cost",
                    )

    # --- OPTIONAL: 2-Call PoB2 Counterfactual Partner Ablation ---
    partner_name = ""
    partner_lift: float | None = None
    combo_grp_idx: int | None = None
    for idx, grp in enumerate(skills_list):
        if idx == main_idx or grp.get("enabled", True) is False:
            continue
        lbl = str(grp.get("label", ""))
        if (lbl.lower().startswith("combo (") and grp.get("gems")
                and grp["gems"][0].get("enabled") is not False):
            combo_grp_idx = idx
            partner_name = str(grp["gems"][0].get("name", ""))
            break

    witnessed_dps = (
        freeze_dc.realized_paid_dps
        if freeze_dc.realized_paid_dps > 0
        else (st.effective_dps * freeze_dc.duty_cycle_mult)
    )
    charge_payment = {}
    from .charge_cycle import takes_one_charge
    stock = witnessed_cfg.get("overrideFrenzyCharges")
    if stock or takes_one_charge(main_gem):
        from dataclasses import asdict
        plan = evaluate_paid_boss_cycle(main_gem, main_sup_gems, st, groups, game_data, one_button=one_button).charge_cycle
        if not stock:
            charge_payment = asdict(plan) if plan else {}  # without the pair, or if the plain use is stronger, none
        elif plan is None or plan.error or st.removable_frenzy != witnessed_cfg["overrideFrenzyCharges"]:
            _add_violation("unpayable_charge_cycle", "check_producer_and_resources")
            warnings.append("charge_setup:" + ((plan.error if plan else "") or "inconsistent_charge_count"))
        else:
            charge_payment = asdict(plan)
    if st.augment_limit_warnings:
        _add_violation("duplicate_limited_augment", "deduplicate_limited_runes")
    if st.life_loss_percent_per_five_rage and st.life_cost + st.rage_life_loss_on_use >= st.life:
        _add_violation("unfunded_life_on_use", "replace_life_spending_support")
    if st.eternal_life and (st.life_cost > 0.0 or st.life_per_second_cost > 0.0 or st.life_percent_cost > 0.0 or st.life_percent_per_second_cost > 0.0):
        _add_violation("eternal_life_cannot_pay_life_cost", "remove_life_cost_with_eternal_life")
    if st.chaos_immune and st.life <= 1.0 and any(
        gw.is_reservation and gw.gem_name.strip().lower() == "berserk"
        for gw in groups
    ):
        _add_violation("ci_berserk_life_drain", "remove_berserk_with_ci")
    if has_unfunded_life_cost_drain(st):
        _add_violation("unfunded_life_cost_drain", "add_life_recovery_or_remove_life_cost")
    from .rage_pricing import price_spec
    rage = price_spec(worker, game_data, main_gem, main_sup_gems, work_spec, ev,
                      one_button=one_button, loaded=can_fast)
    if rage:
        loaded_cfg = None
        if getattr(rage, "rejection", ""):
            _add_violation("unpayable_rotation", "repair_resource_costs")
            warnings.append(rage.rejection)
        witnessed_dps *= rage.factor
        idle = idle_warcries(ev.group_witnesses, getattr(rage, "payment", None)) & {
            g["name"] for g in _loud_warcries(skills_list)}
        if idle:
            quiet = copy.deepcopy(spec)
            for gem in _loud_warcries(quiet["skills"]):
                if gem["name"] in idle:
                    gem["enableGlobal1"] = False
            return verify_build_spec(
                worker, game_data, quiet, main_gem, tier=tier, one_button=one_button,
                run_partner_ablation=run_partner_ablation, inspect_roundtrip_xml=inspect_roundtrip_xml,
                inspection_evidence=inspection_evidence, rotation_witness=rotation_witness)
    if charge_payment:
        from .charge_cycle import setup_crit_buff
        buff = setup_crit_buff(worker, work_spec, ev, charge_payment)
        loaded_cfg = None
        if buff.get("error"):
            _add_violation(buff["error"], "verify_supported_skill")
        elif buff:
            charge_payment["setup_crit_buff"] = buff
            witnessed_dps *= buff["factor"]
    if charge_payment and st.vampiric_support_interval:
        from .charge_cycle import timed_support
        boost = timed_support(worker, work_spec, ev, charge_payment)
        loaded_cfg = None
        if boost.get("error"):
            _add_violation(boost["error"], "verify_supported_skill")
        elif boost:
            charge_payment["timed_boost"] = boost
            witnessed_dps *= boost["factor"]
    if run_partner_ablation and combo_grp_idx is not None:
        abl_spec = copy.deepcopy(work_spec)
        abl_spec["includeExports"] = False
        abl_spec["includeGroupWitness"] = True
        abl_spec["skills"][combo_grp_idx]["enabled"] = False
        abl_spec["config"] = neutral_cfg
        # Keep the same filtered utility groups as the primary evaluation.
        abl_util = [g for g in util_groups if g is not skills_list[combo_grp_idx]]
        _sync_conditional_stat_set(abl_spec["skills"][main_idx], neutral_cfg, abl_util)
        abl_marks = suspend_mark_buffs(abl_spec["skills"])
        ev_abl0 = _eval_work(abl_spec, include_exports=False)
        if ev_abl0.ok:
            abl_cfg, abl_dc = witness_earned_config(
                HONEST_BOSS_CONFIG, main_gem, spirit_gems, abl_util, ev_abl0.stats,
                group_witnesses=ev_abl0.group_witnesses, one_button=one_button, supports=main_sup_gems,
                game_data=game_data,
            )
            abl_spec["config"] = abl_cfg
            restore_earned_mark_buffs(abl_marks, abl_dc, ev_abl0, one_button)
            _sync_conditional_stat_set(abl_spec["skills"][main_idx], abl_cfg, abl_util)
            ev_abl = _eval_work(abl_spec, include_exports=False)
            if ev_abl.ok:
                abl_dc2 = compute_freeze_duty_cycle(
                    main_gem, main_sup_gems, ev_abl.stats, ev_abl.group_witnesses,
                    one_button=one_button, game_data=game_data,
                )
                without_dps = max(
                    1.0,
                    abl_dc2.realized_paid_dps
                    if abl_dc2.realized_paid_dps > 0
                    else (ev_abl.stats.effective_dps * abl_dc2.duty_cycle_mult),
                )
                abl_rage = price_spec(worker, game_data, main_gem, main_sup_gems, abl_spec, ev_abl,
                                      one_button=one_button, loaded=can_fast)
                if abl_rage:
                    without_dps = max(1.0, without_dps * abl_rage.factor)
                partner_lift = round(((witnessed_dps - without_dps) / without_dps) * 100.0, 2)
                if partner_lift < 1.0:
                    warnings.append(f"low_partner_synergy_lift:{partner_name}:{partner_lift:.2f}%")
                    if "prune_dead_partner" not in hints:
                        hints.append("prune_dead_partner")

    # --- OPTIONAL: PoB2 XML Round-Trip Invariant Check ---
    xml_checked = False
    xml_ok = True
    dropped_slots: list[str] = []
    dropped_nodes: list[int] = sorted({int(n) for n in (getattr(ev, "dropped_nodes", None) or ())})
    ws_drift_nodes: list[int] = sorted({int(n) for n in (getattr(ev, "weapon_set_drift_nodes", None) or ())})
    if dropped_nodes and not inspect_roundtrip_xml:
        _add_violation(f"spec_dropped_nodes:{len(dropped_nodes)}", "prune_disconnected_nodes")
    if ws_drift_nodes and not inspect_roundtrip_xml:
        _add_violation(f"spec_weapon_set_drift_nodes:{len(ws_drift_nodes)}", "repair_weapon_set_passives")
    if inspect_roundtrip_xml and ev.pob_xml:
        xml_checked = True
        import inspect
        if "include_group_witness" in inspect.signature(worker.inspect_xml).parameters:
            insp_res = worker.inspect_xml(ev.pob_xml, include_group_witness=False)
        else:
            insp_res = worker.inspect_xml(ev.pob_xml)
        if not insp_res.get("ok"):
            xml_ok = False
            _add_violation("xml_roundtrip_eval_failed", "rebuild_xml")
        else:
            insp = insp_res.get("inspection") or {}
            if inspection_evidence is not None:
                inspection_evidence.update(xml=ev.pob_xml, inspection=insp, stats=insp_res.get("stats") or {})
            dropped_slots = [str(s) for s in (insp.get("droppedSlots") or [])]
            dropped = {int(n) for n in (insp.get("droppedNodes") or [])}
            dropped.update(int(n) for n in (insp.get("weaponSetDriftNodes") or []))
            if work_spec.get("nodes") or work_spec.get("weaponSets"):
                try:
                    dropped.update(_missing_xml_allocations(game_data, work_spec, ev.pob_xml))
                except (ET.ParseError, KeyError, ValueError):
                    xml_ok = False
                    _add_violation("xml_missing_passive_tree", "rebuild_xml")
            dropped_nodes = sorted(dropped)
            dis_xml = [str(s) for s in (insp.get("disabledItemSlots") or [])]
            if dropped_slots:
                xml_ok = False
                _add_violation("xml_dropped_slots:" + ",".join(dropped_slots), "replace_dropped_item_base")
            if dropped_nodes:
                xml_ok = False
                _add_violation(f"xml_dropped_nodes:{len(dropped_nodes)}", "prune_disconnected_nodes")
            if dis_xml:
                xml_ok = False
                _add_violation("xml_disabled_slots:" + ",".join(dis_xml), "clear_disabled_slots")
            x_st = BuildStats.from_dict(insp_res.get("stats") or {})
            if x_st.str_val + 1e-4 < x_st.req_str or x_st.dex_val + 1e-4 < x_st.req_dex or x_st.int_val + 1e-4 < x_st.req_int:
                xml_ok = False
                _add_violation("xml_roundtrip_attribute_deficit", "repair_attributes")
            if x_st.spirit_unreserved < -1e-4:
                xml_ok = False
                _add_violation("xml_roundtrip_spirit_deficit", "repair_spirit")
            if st.effective_dps > 100.0:
                rel_drift = abs(x_st.effective_dps - st.effective_dps) / st.effective_dps
                if rel_drift > 0.02:
                    warnings.append(f"xml_roundtrip_dps_drift:{rel_drift*100:.2f}%")

    from .rotation_optimizer import charge_totem_capacity, requires_wall_shatter
    capacity = charge_totem_capacity(main_gem, st)
    if capacity is not None:
        requested = max([1] + [int(g.get("count") or 1) for g in main_grp.get("gems", ())
                               if g.get("enabled", True)])
        reserved_count = int(st.totem_reservation.get("count") or 0)
        if requested > min(capacity, reserved_count):
            _add_violation("missing_paid_totem_placement", "verify_charge_or_reservation_budget")
            witnessed_dps = 0.
    if requires_wall_shatter(main_gem) and not freeze_dc.shatter_group_index:
        _add_violation("missing_paid_wall_shatter", "equip_and_pay_for_a_wall_trigger")
        witnessed_dps = 0.

    if rotation_witness is not None and not violations:
        rotation_witness.update(evaluation=ev, spec=work_spec)
    return VerificationReport(
        valid=(len(violations) == 0),
        hard_violations=violations,
        mismatched_curses=mismatches,
        warnings=warnings,
        repair_hints=hints,
        witnessed_config=witnessed_cfg,
        # Warcries that the wall rotation never shouts go the same way, so every caller switches their bonus off too.
        suppressed_mark_buffs=[m["name"] for m in suspended_marks if not m["enableGlobal1"]] + [
            g["gems"][0]["name"] for g in skills_list if g.get("enabled", True) and g.get("gems")
            and str(g["gems"][0].get("name", "")).endswith(" Cry") and g["gems"][0].get("enableGlobal1", True) is False],
        freeze_duty_cycle=freeze_dc,
        detonation_cycle=cycle,
        detonation_part=parts[1] if cycle else 0,
        detonation_note=cycle_note,
        charge_payment=charge_payment,
        rage_price=rage.summary() if rage else {},
        raw_pob_dps=st.effective_dps,
        witnessed_effective_dps=round(witnessed_dps, 2),
        total_ehp=st.total_ehp,
        partner_skill=partner_name,
        partner_lift_pct=partner_lift,
        xml_roundtrip_checked=xml_checked,
        xml_roundtrip_ok=xml_ok,
        dropped_slots=dropped_slots,
        dropped_nodes=dropped_nodes,
    )
