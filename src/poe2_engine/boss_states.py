"""Combat states that a build may count for a whole boss fight, from its own numbers.

The final price and the search ask the same questions here. Anything the numbers do not show needs a verified rule.
"""
from __future__ import annotations

import math
from collections.abc import Collection
from typing import NamedTuple

from .official_credit import allowed, cautious_rate
from .verifier import _probabilistic_uptime

# Each support inflicts Exposure for 8 seconds when the linked skill inflicts its Ailment.
# Client: GrantedEffectStatSets 8929 to 8931 and GemEffects 585 to 587.
EXPOSURE_SUPPORTS = {"fire exposure": "ignite_chance", "lightning exposure": "shock_chance", "cold exposure": ""}
EXPOSURE_SECONDS = SHOCK_SECONDS = CRITICAL_WEAKNESS_SECONDS = 8.0
EXPOSING_CRY_SECONDS = 5.0  # for each warcry that hits, GrantedEffectStatSets 1649
ORB_OF_STORMS_MAX_HITS = 6.0  # GrantedEffectStatSets 100: orb_of_storms_maximum_number_of_hits
ORB_OF_STORMS_DURATION = 12.0  # GrantedEffectStatSets 100: base_skill_effect_duration = 12000 ms
PRESENCE_METRES = 4.0
# Share of the 6 seconds after a point in a 1.0 boss fight that the boss spends within 2.3 metres of where it stood.
# Films: 41.75 of 103.5 s against ranged players and 62 of 124 s against melee players, 40% and 50%.
# These are the low ends when the windows are drawn again at random (5% of the draws are lower).
BOSS_ON_GROUND = {"ranged": .28, "melee": .42}


class GemsOnly(NamedTuple):
    """A group of which only the gems are known."""

    gems: Collection[str]


def two_active(chance: float, hits_per_second: float, seconds: float) -> float:
    """Share of the time with at least two applications of an effect that lasts `seconds`."""
    p, n = min(1.0, max(0.0, chance / 100)), hits_per_second * seconds
    if p >= 1 or n < 1:
        return min(1.0, max(0.0, n - 1))
    return max(0.0, 1 - (1 - p)**n - n * p * (1 - p)**(n - 1))


def _exposure_hit_rate(w) -> float:
    """Realized boss hit rate for a skill linked to an Exposure support (caps utility spam)."""
    speed = max(0.0, float(getattr(w, "speed", 0.0) or 0.0))
    if speed <= 0.0:
        return 0.0
    gem_low = str(getattr(w, "gem_name", "") or "").strip().lower()
    if gem_low == "orb of storms":
        # Verified `orb_of_storms_cast_trigger` rate: 2 interval bolts over duration (not 6 unverified cast-triggered bolts).
        period = max(
            EXPOSURE_SECONDS,
            float(getattr(w, "duration", 0.0) or 0.0) or ORB_OF_STORMS_DURATION,
            float(getattr(w, "cooldown", 0.0) or 0.0),
        )
        verified_bolts = float(cautious_rate("orb_of_storms_cast_trigger") or 2.0)
        return min(speed, verified_bolts / period)
    if getattr(w, "index", 1) == 1 or getattr(w, "is_minion", False):
        return speed
    trig = max(0.0, float(getattr(w, "trigger_rate", 0.0) or 0.0))
    if trig > 0.0:
        return min(speed, trig)
    lbl_low = str(getattr(w, "label", "") or "").strip().lower()
    if lbl_low.startswith("combo ("):
        period = max(4.0, float(getattr(w, "cooldown", 0.0) or 0.0))
        return min(speed, 1.0 / period)
    period = max(
        EXPOSURE_SECONDS,
        float(getattr(w, "duration", 0.0) or 0.0),
        float(getattr(w, "cooldown", 0.0) or 0.0),
    )
    return min(speed, 1.0 / period)


def exposure_lasts(witnesses, every=None, *, has_native_exposure: bool = False) -> bool:
    """May the enemy count as Exposed? Preview's flags only say that some skill could inflict it.

    One Exposure lowers all Elemental Resistances (KeywordPopups 152), so each source raises the flags of every element
    and they share one answer. A linked support needs its rule, because no film shows how long it keeps a boss Exposed.
    Exposing Cry pays for its casts and has to be ready again in time. Without either, a hit of a skill is the source.
    A separate legitimate native hit-Exposure source (`has_native_exposure=True`) is never suppressed merely because an
    unpaid Exposure support is also present in `every`.
    Frost Bomb, a staff that Exposes and Exposure in the Presence need no flag, Preview counts them by itself.
    `witnesses` act on a boss. `every` adds the groups that do not, so that their flag pays nothing.
    """
    from .combat_mechanics import freeze_uptime
    from .rotation_optimizer import warcry_period

    if has_native_exposure:
        return True
    links = [(w, name) for w in witnesses for name in {g.lower() for g in w.gems}]
    if any(name == "exposing cry" and w.average_damage > 0 and 0 < .70 * warcry_period(w) <= EXPOSING_CRY_SECONDS
           for w, name in links):
        return True
    if not any(g.lower() in (*EXPOSURE_SUPPORTS, "exposing cry") for w in (every or witnesses) for g in w.gems):
        return True
    linked = [(w, name) for w, name in links if name in EXPOSURE_SUPPORTS]
    if not linked or not allowed("exposure_support_ailment", "own_ailment_uptime"):
        return False
    for w, name in linked:
        # Exposure supports require a Hit ("Supports any Skill that Hits"): reject fakeHit skills like Flame Wall.
        if float(getattr(w, "average_damage", 0.0) or 0.0) <= 0.0:
            continue
        hit_rate = _exposure_hit_rate(w)
        if hit_rate <= 0.0:
            continue
        chance = EXPOSURE_SUPPORTS[name]
        if chance:
            up = _probabilistic_uptime(getattr(w, chance), hit_rate, EXPOSURE_SECONDS)
        else:  # a boss is Frozen for 4 seconds at a time, half as long as the Exposure
            up = min(1.0, 2 * freeze_uptime(w.freeze_buildup_per_use * hit_rate))
        if up >= .70:
            return True
    return False


def boss_in_presence(main_gem, stats) -> bool:
    """Does the main skill only reach an enemy within the 4 metres of the Presence (KeywordPopups 162)?

    A melee skill, or one that its text places around or in front of the player. With any other skill the player may
    stand further off, and that asks the rule.
    """
    from .skill_geometry import resolve_skill_geometry

    shape, text = resolve_skill_geometry(main_gem.name, eval_stats=stats), str(main_gem.description).lower()
    if shape and 0 < shape.range_m <= PRESENCE_METRES and (
            "melee" in (main_gem.tags or ()) or "around you" in text or "in front of you" in text):
        return True
    return allowed("withering_presence_boss_contact", "ranged_contact")


def distance_for_presence(cfg, main_gem, stats) -> None:
    """Turning of the Seasons and Fury of the King Expose enemies in the Presence. Preview decides by the distance alone,
    and its 3.5 metres for ranged skills would pay it all fight. Unless the skill or the rule keeps the boss inside, it
    stands just outside, however large the passives make the Presence."""
    exposes = (bool(getattr(stats, "presence_exposes", False))
               or "turning of the seasons" in {str(n).lower() for n in getattr(stats, "allocated_asc_notables", None) or ()})
    if exposes and not boss_in_presence(main_gem, stats):
        radius = max(10 * PRESENCE_METRES, getattr(stats, "presence_radius", 0.0))
        cfg["enemyDistance"] = max(int(radius) + 1, cfg.get("enemyDistance") or 0)


def shocked_ground_share(main_gem, stats) -> float:
    """Share of the Shocked Ground of Charged Mark during which the boss stands in it. Outside it is not Shocked."""
    if stats.cannot_shock or not allowed("charged_mark_shocked_ground", "boss_on_ground", actor=main_gem.name):
        return 0.0
    return BOSS_ON_GROUND["melee" if "melee" in (main_gem.tags or ()) else "ranged"]


_SLAM_SHATTER_NAMES = frozenset({
    "sunder", "rolling slam", "earthquake", "earthshatter", "stampede",
    "leap slam", "supercharged slam",
})
_CONSUMABLE_MARK_NAMES = frozenset({
    "sniper's mark", "freezing mark", "voltaic mark", "assassin's mark",
})


def shield_wall_shatter_allowed(
    partner_name: str,
    partner_tags: Collection[str] = (),
    *,
    source: str = "boss_states",
) -> bool:
    """Return True when `partner_name` is legally allowed to shatter Shield Wall under `official_credit`.

    Explicitly separates player Slams (`"slam"`) from Totem Slams (`"totem_slam"`, e.g. Shockwave Totem)
    so unverified Totem slams never earn `conditionShieldWallSlammed` in Official mode.
    """
    name_low = str(partner_name or "").strip().lower()
    tags_low = {str(t).strip().lower() for t in (partner_tags or ())}
    if "totem" in tags_low or "totem" in name_low:
        part = "totem_slam"
    elif "warcry" in tags_low or name_low.endswith(" cry"):
        part = "warcry"
    elif name_low == "shield charge":
        part = "shield_charge"
    elif "slam" in tags_low or name_low in _SLAM_SHATTER_NAMES:
        part = "slam"
    else:
        return False
    return (
        allowed("shield_wall_slam_shatter", part, actor=partner_name or "Shield Wall", source=source)
        and allowed("shield_wall_slam_shatter", "slammed_bonus", actor="Shield Wall", source=source)
    )


def _has_legal_consumable_mark(witnesses) -> bool:
    """Return True when an active, non-Clear consumable Mark witness is present."""
    for w in witnesses or ():
        lbl = str(getattr(w, "label", "") or "").strip().lower()
        if lbl.startswith(("clear", "set-2 clear")):
            continue
        if bool(getattr(w, "is_mark", False)):
            return True
        gname = str(getattr(w, "gem_name", "") or "").strip().lower()
        if gname in _CONSUMABLE_MARK_NAMES:
            return True
    return False


def armour_stays_broken(witnesses) -> bool:
    """Does one skill keep the boss's Armour broken for 70% of the time, counting the hits that break it again?

    Any active skill that Consumes broken Armour (including a main skill such as Leap Slam or one linked to
    Exploit Weakness / Armour Implosion) removes Fully Broken Armour and starts a 1-second immunity
    (KeywordPopups 176).
    """
    if (any(w.consumes_armour_break for w in witnesses)
            and not allowed("armour_between_consumptions", "broken_for_payoff")):
        return False

    def share(w) -> float:
        rate = w.speed * w.hit_chance / 100
        if min(w.armour_break_per_hit, rate, w.armour_break_duration) <= 0 or w.consumes_armour_break:
            return 0.0
        rebuild = math.ceil(w.enemy_base_armour / w.armour_break_per_hit) / rate
        return w.armour_break_duration / (w.armour_break_duration + rebuild)
    return not witnesses or max(map(share, witnesses)) >= .70


def smelting_stacks(main_gem, stats, witnesses, seconds: float = 60.0) -> int:
    """Whole stacks of Uruk's Smelting in an average second of a boss fight.

    Only Fully Breaking Armour with the linked skill adds one (GemEffects 541), and the enemy stays broken for the
    duration of the break. Sundered Armour cannot be broken again (KeywordPopups 642), so the opener adds the only one.
    Gated behind `official_credit.allowed("uruks_smelting_stacks", "one_per_full_break")`.
    """
    if not allowed("uruks_smelting_stacks", "one_per_full_break"):
        return 0
    from .armour_cycle import sustained_minion_break
    from .melee_discovery import applies_sundered_armour

    main_sunders = bool(main_gem is not None and applies_sundered_armour(main_gem))
    any_sunder_wit = any(
        str(getattr(w, "gem_name", "") or "").strip().lower() == "sunder"
        for w in (witnesses or ())
    )
    best = 0.0
    for w in witnesses or ():
        if "uruk's smelting" not in {g.lower() for g in w.gems}:
            continue
        lbl_low = str(getattr(w, "label", "") or "").strip().lower()
        if (
            getattr(w, "is_herald", False)
            or (getattr(w, "is_reservation", False) and not getattr(w, "is_minion", False))
            or lbl_low.startswith(("clear", "set-2 clear", "travel ("))
            or getattr(w, "disable_reason", "")
        ):
            continue
        amount, rate, armour, pause = (w.armour_break_per_hit, w.speed * w.hit_chance / 100, w.enemy_base_armour,
                                       w.armour_break_duration)
        if w.index == 1 and sustained_minion_break(main_gem, stats, witnesses):
            amount, armour = stats.minion_armour_break, stats.minion_enemy_armour
            rate = stats.minion_speed * min(100, stats.minion_hit_chance) / 100
            pause = stats.minion_break_duration + stats.skill_cooldown
        elif w.index != 1:
            cd = float(getattr(w, "cooldown", 0.0) or 0.0)
            if cd > 0.0:
                if rate > 0.0:
                    rate = min(rate, 1.0 / cd)
                pause += cd
        if min(amount, rate, armour, pause) <= 0 or w.consumes_armour_break:
            continue
        rebuild = math.ceil(armour / amount) / rate
        if rebuild >= seconds:
            continue
        if main_sunders or any_sunder_wit:
            if (seconds - rebuild) / seconds >= 0.5:
                best = max(best, 1.0)
            continue
        best = max(best, sum(max(0.0, seconds - rebuild - k * (pause + rebuild)) for k in range(4)) / seconds)
    return int(best)


def tailwind_stacks(stats, uses_per_second: float) -> int:
    """Mean stacks between two hits of a pinnacle boss. Every use adds one and a hit removes all (KeywordPopups 275).

    The player neither walks away nor dodges here, so the simulated fight has fewer hits. Never more than the low end
    of what six players held on film.
    """
    if uses_per_second <= 0.0 or not allowed("tailwind_between_hits", "stacks_held"):
        return 0
    from .sim import BOSS_PROFILES, _evasion_avoid_prob, _monster_accuracy

    boss = BOSS_PROFILES["pinnacle_boss"]
    evade = _evasion_avoid_prob(stats.evasion, _monster_accuracy(boss.enemy_level, boss.enemy_accuracy),
                                stats.evade_chance)
    hits = (1 - evade) / boss.hit_interval + 1 / boss.slam_interval
    return min(int(cautious_rate("tailwind_between_hits")), int(uses_per_second / hits * -math.expm1(-10 * hits / uses_per_second)))


def boss_states(cfg, main_gem, stats, witnesses, uses_per_second: float, every=None) -> None:
    """Fill in the states of Exposure, Critical Weakness, Armour Break and the ascendancies."""
    notables = {str(x).lower() for x in stats.allocated_asc_notables or ()}
    exposed = [e for e in ("Fire", "Cold", "Lightning") if getattr(stats, f"can_apply_{e.lower()}_exposure")]
    if exposed and exposure_lasts(witnesses, every, has_native_exposure=bool(getattr(stats, "has_native_exposure", False))):
        cfg.update({f"conditionEnemy{element}Exposure": True for element in exposed})
    cw_sources = getattr(stats, "critical_weakness_sources", None) or {}
    skill_flags = getattr(stats, "skill_flags", None) or {}
    main_tags_low = {str(t).strip().lower() for t in (main_gem.tags or ())}
    cw_stacks = 0
    if cw_sources:
        if cw_sources.get("onHit") and not skill_flags.get("fakeHit"):
            cw_stacks = max(cw_stacks, min(10, int(uses_per_second * CRITICAL_WEAKNESS_SECONDS)))
        pres_cap = int(cw_sources.get("presenceStacks") or 0)
        if pres_cap > 0 and boss_in_presence(main_gem, stats):
            cw_stacks = max(cw_stacks, min(10, pres_cap))
        spell_crit_n = int(cw_sources.get("spellCritStacks") or 0)
        if spell_crit_n > 0 and ("spell" in main_tags_low or skill_flags.get("spell")) and not skill_flags.get("fakeHit"):
            crit_p = min(1.0, max(0.0, float(getattr(stats, "crit_chance", 0.0) or 0.0) / 100.0))
            cw_stacks = max(cw_stacks, min(10, int(uses_per_second * crit_p * CRITICAL_WEAKNESS_SECONDS * spell_crit_n)))
        mark_n = int(cw_sources.get("markStacks") or 0)
        if mark_n > 0 or "bullseye" in notables:
            if allowed("critical_weakness_from_mark", "mark_consumed") and _has_legal_consumable_mark(witnesses):
                cw_stacks = max(cw_stacks, min(10, mark_n if mark_n > 0 else 10))
    elif stats.can_apply_critical_weakness:
        if "bullseye" in notables:
            if allowed("critical_weakness_from_mark", "mark_consumed") and _has_legal_consumable_mark(witnesses):
                cw_stacks = 10
        elif not skill_flags.get("fakeHit"):
            cw_stacks = min(10, int(uses_per_second * CRITICAL_WEAKNESS_SECONDS))
    if cw_stacks > 0:
        cfg.update(conditionEnemyCriticalWeakness=True, enemyCriticalWeaknessStacks=cw_stacks)
    if "predatory instinct" in notables and allowed("open_weakness_window", "share_of_life"):
        cfg.update(conditionEnemyHasOpenWeakness=True, conditionOpenWeaknessEnemyPresence=True)
    if "strike twice" in notables and cfg.get("conditionEnemyShocked") and two_active(
            stats.shock_chance, uses_per_second, SHOCK_SECONDS) >= .70:
        cfg["ShockStacks"] = 2
    if "gathering winds" in notables:
        stacks = tailwind_stacks(stats, uses_per_second)
        if stacks:
            cfg["multiplierTailwind"] = stacks
    if "quicksand hourglass" in notables:
        cfg["buffQuicksandHourglass"] = True
    # Only self-cast player Spells sacrifice 5% ES for +30% MORE; Totems never sacrifice, Attacks never sacrifice,
    # and Meta/triggered Spells (`CoC`/`CoF`/`CoEA`/`Spellslinger`) require `triggered_spells` verification!
    if "eldritch empowerment" in notables and stats.energy_shield > 0 and "totem" not in main_tags_low:
        is_spell = ("spell" in main_tags_low) or bool(skill_flags.get("spell"))
        is_triggered_or_meta = bool(
            ({"meta", "trigger"} & main_tags_low)
            or skill_flags.get("triggered")
            or any(
                getattr(w, "index", 0) == 1 and getattr(w, "is_meta", False)
                for w in (witnesses or ())
            )
        )
        if is_spell:
            if (not is_triggered_or_meta) or allowed(
                "eldritch_empowerment_sacrifice",
                "triggered_spells",
                actor=getattr(main_gem, "name", "Spell"),
                source="boss_states",
            ):
                cfg["eldritchEmpowermentSacrifice"] = True
    stacks = smelting_stacks(main_gem, stats, witnesses)
    if stacks:
        cfg["multiplierUruksSmeltingStacks"] = stacks
