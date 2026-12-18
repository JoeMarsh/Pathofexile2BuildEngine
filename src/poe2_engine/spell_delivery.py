"""Single-target spell resource screen. Energy is a Preview expectation, never an observed proc."""
from __future__ import annotations

from collections import Counter
import math

from .rotation_payments import _Pool


def source_group(stats, groups, weapon_set):
    """Match the actual PoB trigger-source UUID. Reject substitutes and recursive sources."""
    try:
        prefix, socket, index, binding = stats.trigger_source.rsplit("_", 3)
        if int(socket) != 1 or binding != f"WS{weapon_set}":
            return None
        match, = [g for g in groups if g.index == int(index)]
    except (ValueError, AttributeError):
        return None
    if (match.weapon_set not in (0, weapon_set) or match.index == 1 or match.trigger_rate
            or match.is_meta or match.is_reservation or match.is_minion
            or not prefix.startswith("".join(match.gem_name.split()) + "_")):
        return None
    return match


def _interval(group):
    # Preview Speed includes repeats. CastRate is the unthrottled animation rate.
    return max(group.cooldown, group.cast_repeats / group.speed)


def spell_screen(stats, groups, *, hosted=False, siblings=(), weapon_set=1,
                 utilities=False, reserve=False, seconds=60, window=0, gap=0):
    """Prepay completed casts with passive regeneration and no adds, flasks or leech.

    A hosted payoff requires an independent witnessed driver. Accumulate expected
    progress only from completed driver uses. Do not retain partial progress over
    gaps. Charge every sibling, never count a triggered skill as its own fuel.
    """
    if seconds <= 0 or window < 0 or gap < 0:
        raise ValueError("Invalid encounter")
    if stats.spirit_unreserved < 0:
        raise ValueError("Insufficient Spirit")
    if getattr(stats, "has_infernal_flame", False) or getattr(stats, "blood_magic", False):
        raise ValueError("Requires non-mana payment")
    primary, = [g for g in groups if g.index == 1]
    driver = source_group(stats, groups, weapon_set) if hosted else primary
    if not driver or driver.speed <= 0 or driver.weapon_set not in (0, weapon_set):
        raise ValueError("No matching active driver")
    if not hosted and (driver.is_meta or driver.trigger_rate or stats.skill_trigger_rate):
        raise ValueError("Direct cast required")
    interval = _interval(driver)
    if hosted:
        if min(stats.trigger_max_energy, stats.trigger_energy_per_second, stats.skill_trigger_rate) <= 0:
            raise ValueError("No witnessed Energy")
        if any(s.trigger_source != stats.trigger_source or not math.isclose(
                s.skill_trigger_rate, stats.skill_trigger_rate) for s in siblings):
            raise ValueError("Sibling trigger schedule differs")
        # No credit for speculative refunds. Preserve native caps and event rounding.
        frequency = min(stats.skill_trigger_rate, stats.trigger_energy_per_second / stats.trigger_max_energy)
        progress = frequency * driver.cast_repeats / driver.speed
        trigger_cost = stats.mana_cost + sum(s.mana_cost for s in siblings)
    else:
        progress = trigger_cost = 0.
    from .rotation_optimizer import WEAPON_OR_SKILL_SWAP_SECONDS
    manual, auto = {}, {}
    if utilities:
        for g in groups:
            if g.index in (1, driver.index) or g.is_minion:
                continue
            if (g.trigger_rate and (g.mana_cost or g.life_cost or g.mana_per_second_cost or g.life_per_second_cost)
                    and g.weapon_set in (0, weapon_set)):
                auto[g.index] = g
            elif (not g.trigger_rate and not g.is_meta and not g.is_reservation and g.speed > 0
                  and (g.is_mark or g.is_curse or g.label.lower().startswith(("combo (", "exposure (")))):
                manual[g.index] = g
    actions = [driver, *manual.values(), *auto.values()]
    if any(g.life_cost or getattr(g, "life_per_second_cost", 0) for g in [*actions, *siblings, stats]):
        raise ValueError("Life payment required")
    if any(not g.mana_cost and getattr(g, "mana_per_second_cost", 0) for g in [*actions, *siblings, stats]):
        raise ValueError("Continuous payment required")
    if any(not math.isfinite(g.mana_cost) or g.mana_cost < 0 for g in [*actions, *siblings, stats]):
        raise ValueError("Invalid cost")
    mana = _Pool(stats.mana_unreserved, stats.mana_regen)
    counts, failed = Counter(), Counter()
    now = active = waiting = 0.
    uses = paid = before = after = 0
    due = {i: 0. for i in manual}
    def spend(cost):
        nonlocal before, after
        high = mana.balance > .9 * stats.mana
        if not mana.pay(cost):
            return False
        before += int(high)
        after += int(mana.balance > .9 * stats.mana)
        return True
    while active < seconds - 1e-8:
        length = min(window or seconds, seconds-active)
        end = now + length
        fuel = 0.
        extras = Counter()
        while now < end - 1e-8:
            current = next((g for i,g in manual.items() if due[i] <= now + 1e-8), driver)
            main = current is driver
            dt = interval if main else 1 / (current.action_rate or current.speed)
            if current.weapon_set not in (0, weapon_set):
                dt += 2 * WEAPON_OR_SKILL_SWAP_SECONDS
            cost = current.mana_cost
            target = cost
            if main and reserve:
                # Automatic utilities and the payload may come due on the same
                # driver use. Reserve their combined bill before committing.
                bill = math.floor(fuel + progress + 1e-8) * trigger_cost
                for i, g in auto.items():
                    events = extras[i] + g.trigger_rate * driver.cast_repeats / driver.speed
                    bill += math.floor(events + 1e-8) * g.mana_cost
                target += max(0., bill - dt * mana.regen)
            delay = mana.time_to(target)
            if not math.isfinite(delay):
                failed[current.gem_name] += 1
                break
            if not math.isfinite(dt) or dt <= 0 or now + delay + dt > end + 1e-8:
                break
            mana.advance(delay)
            now += delay
            waiting += delay
            if main and not hosted:
                if not spend(cost):
                    raise ValueError("Unfunded cast")
                paid += 1
            elif not mana.pay(cost):
                raise ValueError("Unfunded setup")
            counts[current.gem_name] += 1
            if not main:
                due[current.index] = now + max(current.duration or 4., _interval(current))
            mana.advance(dt)
            now += dt
            if not main:
                continue
            uses += 1
            fuel += progress
            for _ in range(math.floor(fuel + 1e-8)):
                fuel -= 1
                if spend(trigger_cost):
                    paid += 1
                else:
                    failed["payload"] += 1
            for i,g in auto.items():
                extras[i] += g.trigger_rate * driver.cast_repeats / driver.speed
                for _ in range(math.floor(extras[i] + 1e-8)):
                    extras[i] -= 1
                    if mana.pay(g.mana_cost):
                        counts[g.gem_name] += 1
                    else:
                        failed[g.gem_name] += 1
        active += length
        stop = end + (gap if active < seconds - 1e-8 else 0)
        mana.advance(max(0, stop-now))
        now = stop
    return dict(driver=driver.gem_name, uses=uses, paid=paid, paid_per_second=paid/now,
                hits_per_use=1 if hosted else driver.cast_repeats, spent=mana.spent,
                waiting=waiting, above90_before=before, above90_after=after,
                counts=dict(counts), failed=dict(failed), elapsed=now)

def energy_hosts(gd, spec):
    """Bounded alternate delivery screen using only the generated inventory.

    One socket goes to the payload. Remove the last support when full.
    Free the smallest sufficient native reservation, keeping other active groups.
    Native trigger, payment and legality checks must follow on every trial.
    """
    from copy import deepcopy
    from itertools import combinations
    from .progression_skills import _skill_group

    if spec.get("one_button") or spec.get("mainSocketGroup", 1) != 1:
        return
    groups = spec["skills"]
    main = gd.find_gem(groups[0]["gems"][0]["name"])
    if not main or not gd.gem_has_skill_type(main, "Triggerable") or "spell" not in main.tags:
        return
    reserves = []
    for i, group in enumerate(groups[1:], 1):
        if not group.get("enabled", True) or not group.get("gems") or not group.get("set1", True):
            continue
        try:
            gem = gd.find_gem(group["gems"][0]["name"])
        except KeyError:
            continue  # Uncatalogued grants cannot free a known reservation.
        if gem and gem.spirit_cost > 0 and not gem.from_item:
            reserves.append((i, gem.spirit_cost))
    occupied = {g["gems"][0]["name"] for g in groups if g.get("gems")}
    for host in sorted(gd.active_gems, key=lambda g: g.name):
        if (host.from_item or host.tier < 1 or host.unlock_level > spec["level"]
                or host.name in occupied or "meta" not in host.tags or "trigger" not in host.tags
                or not gd.gem_has_skill_type(host, "GeneratesEnergy")):
            continue
        choices = [(sum(v for _, v in combo), len(combo), tuple(i for i,_ in combo))
                   for size in range(len(reserves)+1) for combo in combinations(reserves, size)]
        sufficient = [x for x in choices if x[0] >= host.spirit_cost]
        _, _, remove = min(sufficient) if sufficient else max(choices)
        trial = deepcopy(spec)
        trial["skills"] = [g for i, g in enumerate(trial["skills"]) if i not in remove]
        group = trial["skills"][0]
        group.update(mainActiveSkill=2, pinMainActiveSkill=True)
        payload = group["gems"][:5]
        payload[0].pop("statSet", None)
        group["gems"] = _skill_group(host, spec["level"], "Main Skill")["gems"] + payload
        yield trial

def above_ninety_mana(stats, tags, supports, groups=(), utility_groups=()):
    """Strictly above threshold even immediately after the worst coincident payment.

    Require demonstrated passive recovery. Conditional leech and on-hit recovery,
    unknown setup costs and unmeasured energy drivers cannot justify a static flag.
    """
    if not stats or not any("above 90% of your maximum mana" in
                            str(getattr(s, "description", "")).lower() for s in supports or ()):
        return False
    if ({"totem", "meta", "minion", "channelling", "sustained"} & set(tags)
            or stats.blood_magic or stats.has_infernal_flame or stats.mind_over_matter_pct > 0
            or stats.skill_trigger_rate or stats.skill_flags.get("channel")
            or stats.speed <= 0 or stats.mana <= 0):
        return False
    active = [g for g in groups or () if g.index != 1
              and not g.label.lower().startswith(("clear", "set-2 clear"))]
    observed = {g.gem_name for g in active}
    for group in utility_groups or ():
        if not group.get("enabled", True) or str(group.get("label") or "").lower().startswith(("clear", "set-2 clear")):
            continue
        if not group.get("gems") or group["gems"][0].get("name") not in observed:
            return False
    cost = stats.mana_cost
    drain = stats.effective_mana_drain_per_sec()
    for g in active:
        if not g.mana_cost and not g.mana_per_second_cost:
            continue
        if g.is_meta or g.mana_cost <= 0 or g.speed <= 0 or g.weapon_set not in (0, 1):
            return False
        cost += g.mana_cost
        drain += max(g.mana_per_second_cost, g.mana_cost / _interval(g))
    values = (stats.mana, stats.mana_unreserved, stats.mana_regen, cost, drain)
    return (all(math.isfinite(x) and x >= 0 for x in values)
            and stats.mana_unreserved - cost > .9 * stats.mana
            and stats.mana_regen >= drain)
