"""Translate witnessed per-event outputs to resource-limited simulator inputs.

Keep PoB's original totals intact. The optional evaluator changes only a
trigger input or the active part of its source on a disposable copy.
"""
from __future__ import annotations

from dataclasses import replace
from math import isfinite

from .granted_synergies import DECAY_VOLLEYS, _role


def _rate(w):
    return min(w.speed, 1 / w.cooldown) if w.cooldown > 0 else w.speed


def _with_costs(st, dps, actions):
    """Charge the setup's per-use costs at its actual frequency, once."""
    if not isfinite(dps) or dps <= st.effective_dps:
        return st
    # A triggered cost is not a channel. Convert the paid rotation to a
    # per-use cost, avoiding the channel duty factor for a zero-cost main.
    def cost(resource):
        each = resource + "_cost"
        per_sec = resource + "_per_second_cost"
        base = max(getattr(st, each) * st.speed, getattr(st, per_sec))
        extra = sum(getattr(w, each) * r for w, r in actions)
        return (base + extra) / st.speed

    return replace(st, effective_dps=dps, mana_cost=cost("mana"), life_cost=cost("life"),
                   mana_per_second_cost=0, life_per_second_cost=0)


def _compatible(ev, name):
    return [w for w in ev.group_witnesses if w.gem_name == name
            and w.weapon_set in (0, ev.active_weapon_set)]


def triggered_stats(gd, gem, ev, evaluate, *, one_button=False, pack=False, payoff_probes=()):
    """Return adjusted stats and a diagnostic on a single, witnessed main skill."""
    st, note = _triggered(gd, gem, ev, evaluate, one_button, pack, payoff_probes)
    if ev.ok and not note and not pack:
        from .energy_trigger import paid_stats
        from .spark_hits import paid_spark_stats

        st, spark_note = paid_spark_stats(gem, ev, st)
        st, trig_note = paid_stats(gd, gem, ev, st, one_button=one_button)
        note = ", ".join(filter(None, (spark_note, trig_note)))
    main = _compatible(ev, gem.name) if ev.ok and not pack else []
    if len(main) == 1 and _rate(main[0]) > 0 and st.effective_dps > 0:
        from .hazard_rotation import missed_burns

        lost = missed_burns(gd, main[0], ev.group_witnesses, ev.stats.effective_dps)
        if lost > 0:
            st = replace(st, effective_dps=max(0.0, st.effective_dps - lost))
    return st, note


def _triggered(gd, gem, ev, evaluate, one_button, pack, payoff_probes):
    from .official_credit import allowed

    st = ev.stats
    if not ev.ok or st.spirit_unreserved < 0 or st.effective_dps <= 0 or st.speed <= 0:
        return st, ""
    sources = _compatible(ev, gem.name)
    if len(sources) != 1:
        return st, ""
    main = sources[0]
    if _rate(main) <= 0 or not isfinite(_rate(main)):
        return st, ""
    for grant in ev.group_witnesses:
        if grant.included_in_full_dps or grant.weapon_set not in (0, ev.active_weapon_set):
            continue
        skill = gd.gems_by_name.get(grant.gem_name)
        if not skill:
            continue
        role = _role(gem, skill)
        if role == "hazard trigger":
            if not allowed("dart_traps_on_hazards", "trigger", actor=grant.gem_name, action=gem.name, source="trigger_rotation"):
                continue
            from .hazard_rotation import paid_hazards
            return paid_hazards(gd, main, grant, ev, evaluate, one_button, pack=pack)
        if one_button:
            continue
        if role == "decay" and main.decay_on_hit > 0 and main.hit_chance > 0:
            if gem.name == "Blade Vortex":
                rule, part = "blade_vortex_herald_of_chayula_decay", "decay"
            elif gem.name in DECAY_VOLLEYS:
                rule, part = "herald_of_chayula_decay_any_attack", "decay"
            else:
                rule, part = "herald_of_chayula_decay_any_attack", "other_attacks"
            if not allowed(rule, part, actor=grant.gem_name, action=gem.name, source="trigger_rotation"):
                continue
            from .blade_rotation import decay_rotation
            return decay_rotation(gd, ev, main, grant, evaluate, pack, payoff_probes)
        if role == "projectile copy" and pack:
            updated = pack_copies(st, grant, gem)
            if updated is not st:
                return updated, f"{grant.gem_name} pack copies"
    from .hazard_rotation import boss_share, pack_hazard_stats, paid_in_turn
    paid = None if pack else paid_in_turn(gd, main, ev, one_button)
    if paid:
        return paid
    share = 1.0 if pack else boss_share(gd, main)
    if share < 1 or main.hazard_rearm_chance > 0 or main.hazard_rearm_time > 0 or main.trap_batch > 1:
        return pack_hazard_stats(st, main, pack, share), ""
    return st, ""


def pack_copies(st, w, gem):
    """The copies of a Blazing Vortex on a pack earn nothing until their rule is verified."""
    from .official_credit import allowed

    if not allowed("blazing_vortex_copies", "pack", actor=w.gem_name, action=gem.name, source="trigger_rotation"):
        return st
    return copied_pack_stats(st, w)


def copied_pack_stats(st, w, *, renew=False, swap=0.0):
    """Price a sustained, non-recursive copy cycle on two distinct pack targets.

    `renew` casts the next vortex when the last one has taken all its shots, as the cooldown allows.
    `swap` is the time to change weapons for each cast.
    """
    if (w.included_in_full_dps or w.vortex_copies < 2 or not isfinite(w.vortex_cooldown)
            or any(not isfinite(x) or x <= 0 for x in (
                w.vortex_limit, w.vortex_max_hits, w.vortex_copy_damage_multiplier,
                w.duration, w.action_rate, _rate(w), st.speed,
            ))):
        return st
    # The intercepted shot is replaced. No extra boss hits or recursive copies.
    setups = min(_rate(w), max(1 / w.duration, st.speed / w.vortex_max_hits if renew else 0))
    uptime = max(0, 1 - setups * (1 / w.action_rate + swap))
    # A long setup cooldown leaves gaps. Shots arriving outside the
    # vortex lifetime cannot use any of its remaining copy charges.
    overlap = min(uptime, setups * w.duration)
    intercepted = min(st.speed * overlap, setups * w.vortex_max_hits,
                      overlap / w.vortex_cooldown if w.vortex_cooldown > 0 else st.speed)
    factor = uptime + intercepted / st.speed * (2 * w.vortex_copy_damage_multiplier - 1)
    return _with_costs(st, st.effective_dps * factor, [(w, setups)])


def granted_probe(worker, spec):
    """Evaluate a disposable copy with another setting, or with the second skill of a granted group."""
    from copy import deepcopy

    def evaluate(extra, active, *, weapon=None, payoff=None):
        probe = deepcopy(spec)
        probe.update(includeGroupWitness=True, includeExports=False)
        if weapon:
            probe.update(activeWeaponSet=weapon, mainSocketGroup=payoff)
        probe["config"] = {**probe.get("config", {}), **extra}
        if active:
            for g in probe["skills"]:
                if g.get("gems") and g["gems"][0]["name"] == active:
                    g["mainActiveSkill"] = 2
        return worker.evaluate_spec(probe)
    return evaluate


def apply_granted_rotation(worker, gd, gem, spec, ev, *, one_button=False, pack=False):
    from copy import deepcopy
    from .gas_rotation import gas_parts, has_ignited_trail, paid_ground_stats

    from .energy_trigger import trigger_group

    if (not ("hazard" in gem.tags or gem.name.strip().lower() in ("spearfield", "bonespear field"))
            and not (gem.name == "Spark" and not pack)
            and not (trigger_group(spec) and not pack)
            and not any(g.get("grantNode") or g.get("grantSlot") for g in spec["skills"])):
        return ev, ""
    if not ev.group_witnesses or pack:
        observed = worker.evaluate_spec(dict(spec, includeGroupWitness=True))
        if not observed.ok or observed.stats.spirit_unreserved < 0:
            return ev, ""
        ev = observed

    parts = gas_parts(gd, gem)
    if parts and not spec.get("config", {}).get("ascDetonatedByDetonator") and any(
        w.is_reservation and w.weapon_set == ev.active_weapon_set
        and has_ignited_trail(gd, gd.gems_by_name.get(w.gem_name)) for w in ev.group_witnesses
    ):
        probe = deepcopy(spec)
        probe.update(includeGroupWitness=True, includeExports=False)
        main = probe["skills"][int(probe.get("mainSocketGroup", 1)) - 1]["gems"][0]
        # A manual detonation already selects the blast and pays separately.
        if main.get("name") == gem.name and main.get("statSet") != parts[1]:
            main["statSet"] = parts[0]
            cloud = worker.evaluate_spec(probe)
            main["statSet"] = parts[1]
            blast = worker.evaluate_spec(probe)
            paid, note = paid_ground_stats(gd, gem, ev, cloud, blast, pack=pack and not one_button,
                                           copies=not one_button)
            if note:
                return replace(ev, stats=paid), note

    evaluate = granted_probe(worker, spec)
    from .blade_rotation import alternate_payoffs
    stats, notes = triggered_stats(gd, gem, ev, evaluate, one_button=one_button, pack=pack,
                                   payoff_probes=alternate_payoffs(gd, gem, ev, spec, evaluate))
    return replace(ev, stats=stats), notes
