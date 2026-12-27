"""Sustained hazard actions, activation events, and Impale supply per target."""
from __future__ import annotations

from dataclasses import replace
from math import floor

from .pob_runtime import GroupWitness

ARMING = 0.4  # Seconds from landing to armed, client constant TrapBaseArmingTimeMs.
DEFAULT_REARM_TIME = 0.75  # Conservative non-zero fallback rearm delay when PoB has no TrapRearmTime override (0.70-0.75s on 1.0 film OlPTnWOs61w).
IN_TURN = "several_traps_in_turn"
WAIT = 1.0  # Seconds until a boss sets off a trap, with the arming. Films show 0.45 to 1.6.
THROWS = 0.9  # Throws per second of all trap skills together, from the slowest of three filmed players.
# Metres between the traps of one throw. Patch 1.0.1 spreads them with "a large minimum distance" but gives no number.
# While it is unknown, the extra traps earn nothing on a lone boss.
SPACING: float | None = None
DETECTION = 1.6  # Metres at which an enemy sets off a trap, client constant TrapBaseDetectionRadius.
BURN = 4.0  # Seconds an Ignite or a Poison lasts when the calculator does not say, the shorter base duration.
BOSS_BODY = 0.0  # Metres from the middle of a boss to its edge. Not in our client data, so it gives nothing.


def _rate(w: GroupWitness) -> float:
    """Throws per second. Since patch 1.0.1 a throw spends one use, however many traps it places. Speed counts traps."""
    rate = min(w.speed, w.action_rate) if w.action_rate > 0 else w.speed
    return min(rate, 1 / w.cooldown) if w.cooldown > 0 else rate


def _listed(w: GroupWitness) -> float:
    """Traps per second in the listed damage."""
    return max(_rate(w), w.speed) if w.trap_batch > 1 else _rate(w)


def _rearm_time(w: GroupWitness) -> float:
    """Rearm delay in seconds. Supplies conservative DEFAULT_REARM_TIME when rearm chance > 0 without override."""
    if w.hazard_rearm_time > 0:
        return float(w.hazard_rearm_time)
    return DEFAULT_REARM_TIME if w.hazard_rearm_chance > 0 else 0.0


def _rearm_boss_decay(rearm_time: float) -> float:
    """Moving-boss decay for delayed rearms (e.g., Heavy Trap's 4.0s rearm override decays as WAIT / rearm_time)."""
    if rearm_time <= WAIT:
        return 1.0
    return WAIT / rearm_time


def _events(w, throws, pack, room=None):
    # Use the same one-second pack contact window as moving attacks. Supply
    # DEFAULT_REARM_TIME when PoB reports no override so pack and trap-limit caps still apply.
    # Sustained encounters keep the steady-state rate since successive throws can overlap.
    repeats = w.hazard_rearm_chance / 100
    rearm_time = _rearm_time(w)
    if pack and rearm_time > 0:
        repeats = min(repeats, floor(1.0 / rearm_time))
    elif room is not None and throws > 0 and rearm_time > 0:
        # A trap above the limit removes the oldest one, which still waits to rearm.
        repeats = min(repeats, max(0.0, (room / throws - ARMING) / rearm_time))
    return throws * (1 + repeats)


def boss_share(gd, w):
    """Share of throws/hazards that hit a lone boss. Stationary traps and ground hazards miss when a boss moves."""
    from .official_credit import cautious_rate

    skill = gd.gems_by_name.get(w.gem_name) if gd is not None else None
    if skill and "hazard" in set(skill.tags):
        return cautious_rate(IN_TURN)
    if str(getattr(w, "gem_name", "") or "").strip().lower() in ("spearfield", "bonespear field"):
        return cautious_rate(IN_TURN)
    return 1.0


def missed_burns(gd, main, witnesses, effective_dps):
    """Damage per second that a lone boss is spared because half the throws miss it, apart from the main trap's hits.

    A burn or poison goes on until it ends, so it pauses only when every throw of that time has missed. Traps inside
    a wrapper in the listed damage miss like the main one.
    """
    def paused(w, share):
        lasts = max(w.ignite_duration if w.ignite_dps else 0, w.poison_duration if w.poison_dps else 0) or BURN
        return (1 - share) ** max(1.0, _rate(w) * lasts)

    def hits(w):
        return w.average_damage * _events(w, _listed(w), False)

    lost, share = 0.0, boss_share(gd, main)
    if share < 1:
        lost += max(0.0, main.own_dps - hits(main)) * paused(main, share)
    rest = effective_dps - sum(w.own_dps for w in witnesses if w.included_in_full_dps)
    for w in witnesses:
        if w.index == main.index or not w.included_in_full_dps or (share := boss_share(gd, w)) >= 1:
            continue
        # The calculator lists a wrapper without damage of its own, so what nothing else explains is that of its traps.
        traps = w.nested_hazards if w.is_meta else [w]
        listed = max(0.0, rest) if w.is_meta else w.own_dps
        if not traps or listed <= 0:
            continue
        rest = 0.0 if w.is_meta else rest
        direct = min(listed, sum(map(hits, traps)))
        lost += direct * (1 - share) + (listed - direct) * max(paused(n, share) for n in traps)
    return lost


def pack_hazard_stats(st, main, pack=True, share=1.0):
    """Remove primary hits that come too late for a pack or exceed the trap limit, preserving DoTs and other groups.

    Of the traps of one throw, which land far apart, only those count that hit the same enemy. `share` of them hit.
    """
    base_rate = _rate(main)
    total_ev = _events(main, base_rate, pack, _room(main))
    if not pack:
        rearm_decay = _rearm_boss_decay(_rearm_time(main))
        total_ev = base_rate + (total_ev - base_rate) * rearm_decay
    return _without(st, main, _events(main, _listed(main), False) - share * traps_on_boss(main) * total_ev)


def _room(main):
    """Places under the trap limit for each trap of a throw."""
    return main.trap_limit / max(1, main.trap_batch) or None


def _without(st, main, lost):
    if lost <= 0:
        return st
    excess = min(st.total_dps, main.average_damage * lost)
    return replace(st, effective_dps=max(0, st.effective_dps - excess))


def hazard_actions(gd, main, witnesses, one_button, throws=None):
    """Fit throws of other payloads into cooldown gaps, preserving each cooldown. `throws` caps all throws per second."""
    if one_button or main.action_rate <= 0:
        return []
    spare = max(0, 1 - _rate(main) / main.action_rate)
    left = float("inf") if throws is None else max(0, throws - _rate(main))
    actions = []
    used = {main.gem_name}
    for other in witnesses:
        if spare <= 0 or left <= 0:
            break
        if (other.weapon_set != main.weapon_set or other.included_in_full_dps
                or other.gem_name in used or other.action_rate <= 0):
            continue
        skill = gd.gems_by_name.get(other.gem_name)
        if not skill or "hazard" not in skill.tags or "trap" not in skill.tags:
            continue
        # A wrapper throws each ready child in one action. It cannot itself
        # hit, yield Impales or fire another trigger.
        payloads = other.nested_hazards if other.is_meta else [other]
        costs = []
        for payload in payloads:
            if (payload.gem_name in used or payload.average_damage <= 0 or payload.cooldown <= 0
                    and not payload.impale_applications_per_hit):
                continue
            uses = min(_rate(payload), spare * other.action_rate, left)
            if uses <= 0:
                continue
            actions.append((payload, uses))
            used.add(payload.gem_name)
            costs.append(uses / other.action_rate)
        spent = max(costs, default=0)
        spare -= spent
        left -= spent * other.action_rate
    return actions


def traps_on_boss(w):
    """How many traps of one throw a lone boss sets off and is hit by. One lands on it, the others beside it in a row.

    `area_radius` is the live explosion radius with every area bonus, in tenths of a metre.
    """
    if SPACING is None:
        return 1
    reach = min(w.area_radius / 10, DETECTION) + BOSS_BODY
    return min(max(1, int(w.trap_batch)), 1 + 2 * int(reach / SPACING + 1e-9))


def traps_in_turn(gd, main, ev, one_button):
    """Throw the other traps of the build at a boss in turn with the main one, or None while the rule is closed.

    Returns the stats of the main trap, the throws and the hits per second. All traps share the throwing time, the
    mana and the trap limit. A second trap that rearms takes its place in the limit but earns only its first hit.
    """
    from .official_credit import allowed, cautious_rate
    from .rotation_optimizer import SUSTAINED_BOSS_HORIZON_SECONDS, mana_income
    from .verifier import _normalize_weapon_classes, skill_requires_trap_weapon

    def trap(w):
        skill = gd.gems_by_name.get(w.gem_name)
        if not skill or not ({"trap", "hazard"} <= set(skill.tags)):
            return False
        req = {"Trap", "TrapTool"} if skill_requires_trap_weapon(skill) else set(skill.weapon_types)
        return not req or bool(held.intersection(req))

    st, held = ev.stats, _normalize_weapon_classes(ev.stats.equipped_weapon1_type)
    if one_button or not trap(main):
        return None
    counted = {n.gem_name for w in ev.group_witnesses if w.included_in_full_dps for n in (w, *w.nested_hazards)}
    others = [replace(w, nested_hazards=[n for n in w.nested_hazards if n.gem_name not in counted])
              for w in ev.group_witnesses if w.gem_name not in counted | {main.gem_name} and trap(w)]
    if not others or not allowed(IN_TURN, "throws", actor=main.gem_name, action=others[0].gem_name,
                                 source="hazard_rotation"):
        return None
    others.sort(key=lambda w: -sum(n.average_damage for n in (w.nested_hazards if w.is_meta else [w])))
    income = 0.0 if st.blood_magic else mana_income(st, SUSTAINED_BOSS_HORIZON_SECONDS)
    mana = max(0.0, income - st.effective_mana_drain_per_sec())
    plan = []
    for w, n in hazard_actions(gd, main, others, one_button, THROWS):
        if w.stored_uses <= 1:  # Nobody throws it the moment it is ready.
            n = min(n, 1 / (w.cooldown + 0.5 / THROWS))
        if w.mana_cost > 0:
            n = min(n, mana / w.mana_cost)
        if n > 0:
            plan.append((w, n))
            mana -= n * w.mana_cost
    # Above the limit the oldest trap goes, no matter which skill threw it, and it still waits to rearm. Every trap of
    # a throw takes a place, whether it can hit the boss or not. When total_lying exceeds trap_limit (room < 0),
    # rapid throws evict armed traps before detonation, capping primary throws as well as zeroing rearms!
    lying = [(w, n * max(1, w.trap_batch)) for w, n in ((main, _rate(main)), *plan)]
    waiting = sum((_events(w, n, False) - n) * _rearm_time(w) for w, n in lying)
    total_lying = WAIT * sum(n for _, n in lying)
    room = main.trap_limit - total_lying
    if main.trap_limit and total_lying > main.trap_limit:
        primary_kept = main.trap_limit / total_lying
        kept = 0.0
    else:
        primary_kept = 1.0
        kept = min(1.0, max(0.0, room / waiting)) if main.trap_limit and waiting > 0 else 1.0
    repeats = _events(main, _rate(main), False) - _rate(main)
    rearm_decay = _rearm_boss_decay(_rearm_time(main))
    share = cautious_rate(IN_TURN)
    hits = share * traps_on_boss(main) * (_rate(main) * primary_kept + repeats * kept * rearm_decay)
    return (_without(st, main, _events(main, _listed(main), False) - hits), plan,
            [(main, hits), *((w, n * primary_kept * share * traps_on_boss(w)) for w, n in plan)])


def paid_in_turn(gd, main, ev, one_button):
    """Stats and note with the other traps thrown in turn, or None when they do not raise the damage."""
    from .trigger_rotation import _with_costs

    turn = traps_in_turn(gd, main, ev, one_button)
    if not turn:
        return None
    st, plan, events = turn
    dps = st.effective_dps + sum(w.average_damage * n for w, n in events[1:])
    if dps <= pack_hazard_stats(ev.stats, main, False, boss_share(gd, main)).effective_dps:
        return None
    return _with_costs(st, dps, plan), "in turn " + ", ".join(f"{w.gem_name} {n:.3f}/s" for w, n in plan)


def spectral_damage(events, share=1.0, *, extractors=None):
    """Limit extraction by both landed attack capacity and available stacks. `share` of the attacks extract.

    A producer's source weight already includes accuracy and Impale chance.
    Mix stored damage by actual stack production. Each extraction adds the
    chaos hit and its one explosion against the original target.
    When `extractors` is given, only those consumers extract Spectral Impales (e.g. Dart Traps only,
    never uncounted secondary traps like Fire Trap / Null Trap / Freezing Trap).
    """
    stacks = stored = demand = capacity = 0.0
    for w, frequency in events:
        if w.impale_applications_per_hit > 0:
            count = w.impale_applications_per_hit * frequency
            stacks += w.impale_source_weight * count
            stored += w.stored_impale_damage * count
        if extractors is None:
            # One skill can apply on crit and extract on its noncritical hits.
            # Preview weights capacity by eligible outcomes before accuracy.
            if w.spectral_hit_multiplier and not w.impale_chance and w.average_damage > 0:
                consumes = frequency * min(w.hit_chance / 100, 1) * w.impale_extractions_per_hit * share
                demand += consumes
                capacity += consumes * (w.spectral_hit_multiplier + w.spectral_area_multiplier)
    if extractors is not None:
        for w, frequency in extractors:
            if w.spectral_hit_multiplier and not w.impale_chance and w.average_damage > 0:
                consumes = frequency * min(w.hit_chance / 100, 1) * w.impale_extractions_per_hit * share
                demand += consumes
                capacity += consumes * (w.spectral_hit_multiplier + w.spectral_area_multiplier)
    if stacks <= 0 or demand <= 0:
        return 0.0, 0.0
    consumed = min(stacks, demand)
    return stored / stacks * consumed * capacity / demand, consumed


def paid_hazards(gd, main, grant, ev, evaluate, one_button, *, pack=False):
    from .official_credit import allowed, cautious_rate
    from .trigger_rotation import _compatible, _with_costs

    # Throwing a second trap is the claim of several_traps_in_turn, on a lone boss. Without that rule, and on a pack,
    # only the main trap is thrown: the others deal no damage, fire no darts and leave no Impales.
    share = 1.0 if pack else boss_share(gd, main)
    if pack:
        main_ev = _events(main, _rate(main), True, _room(main))
    else:
        base_rate = _rate(main)
        raw_ev = _events(main, base_rate, False, _room(main))
        main_ev = base_rate + (raw_ev - base_rate) * _rearm_boss_decay(_rearm_time(main))
    st, actions, events = (None if pack else traps_in_turn(gd, main, ev, one_button)) or (
        pack_hazard_stats(ev.stats, main, pack, share), [],
        [(main, share * traps_on_boss(main) * main_ev)])
    # Whether a rearmed hazard fires the triggered skill again is a claim of its own.
    rearmed = allowed("dart_traps_on_hazards", "rearm", actor=grant.gem_name, action=main.gem_name,
                      source="hazard_rotation")
    rate = sum(n for _, n in events) if rearmed else share * _rate(main) + sum(n for _, n in events[1:])
    observed = evaluate({"hazardTriggersPerSecond": rate}, None)
    darts = _compatible(observed, grant.gem_name)
    if not observed.ok or len(darts) != 1 or not 0 < darts[0].trigger_rate <= rate + 1e-6:
        return st, ""
    dart = darts[0]
    if dart.included_in_full_dps or dart.own_dps <= 0:
        return st, ""
    # One dart of a cross can hit a target, and not every cross sends one its way.
    hits = cautious_rate("dart_traps_on_hazards")
    dps = st.effective_dps + dart.own_dps * hits + sum(w.average_damage * n for w, n in events[1:])
    note = [f"{grant.gem_name} {dart.trigger_rate:.3f}/s, {hits:.0%} hit"]
    note.extend(f"{w.gem_name} {n:.3f}/s" for w, n in actions)
    # Restrict Spectral Impale extraction strictly to boss Dart Traps (never secondary traps or packs!).
    if pack:
        spectral, count = 0.0, 0.0
    else:
        spectral, count = spectral_damage(
            events,
            cautious_rate("spectral_impale_extraction"),
            extractors=[(dart, dart.trigger_rate)],
        )
    if spectral and not allowed("spectral_impale_extraction", "extraction", actor=grant.gem_name, action=main.gem_name,
                                source="hazard_rotation"):
        spectral = 0.0
    if spectral:
        note.append(f"{count:.2f} spectral extractions/s (+{spectral:.0f} DPS)")
    return _with_costs(st, dps + spectral, actions + [(dart, dart.trigger_rate)]), ", ".join(note)
