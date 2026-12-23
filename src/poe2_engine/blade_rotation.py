"""Spend Impales to create orbiting blades and consume Decay on living targets."""
from __future__ import annotations

from dataclasses import replace
from functools import partial
from math import ceil, isfinite

from .granted_synergies import DECAY_VOLLEYS, _role, feeds_decay_by_volley
from .rotation_optimizer import WEAPON_OR_SKILL_SWAP_SECONDS, shotgun_overlap_factor

# "Consuming a [Debuff] on an enemy causes the enemy to be immune to that [Debuff] for 1 second" (keyword Consume).
CONSUMED_IMMUNITY_SECONDS = 1.0
# The client names no duration and no maximum of Decay. The longest builds on film whose explosion was read off the
# boss's damage counter took 14.7 to 15.9 seconds, and the damage still grew in step with the time.
DECAY_BUILD_SECONDS = 15.0


def _rate(w):
    return min(w.speed, 1 / w.cooldown) if w.cooldown > 0 else w.speed


def _chance(w):
    return min(1.0, w.hit_chance / 100)


def _contacts(gem, w, pack):
    """Apply the existing angular target windows to a radial volley."""
    desc = gem.description.lower()
    if w.projectiles_not_fired or w.projectile_count <= 1:
        return 1.0
    if "spiral" in desc and "multiple" in desc and "same target" in desc:
        # A spiral fires around the player, unlike a forward shotgun. Don't
        # award any additional ricochets or chains without target positions.
        half_angle = 22 if pack else 14
        return max(1.0, w.projectile_count * 2 * half_angle / 360)
    return shotgun_overlap_factor(w.projectile_count, w.can_shotgun, False, w.spread_std_dev,
                                  "pack" if pack else "pinnacle", gem)


def _blade_batch(main, primer, contacts):
    """Expected blades, spent Impales and channel time after a single setup."""
    stock = min(main.impale_limit, contacts * _chance(primer) * primer.impale_applications_per_hit)
    capacity = main.impale_extractions_per_hit
    if min(stock, capacity, _rate(main), main.blade_limit) <= 0:
        return 0.0, 0.0, 0.0
    # Each successful extraction makes one blade even if it removes multiple
    # Impales. A partially supplied final attack can still create one.
    full, rest = divmod(stock, capacity)
    attacks = full + min(1.0, rest)
    blades = min(main.blade_limit, attacks * _chance(main))
    spent = min(stock * _chance(main), blades * capacity)
    return blades, spent, ceil(attacks) / _rate(main)


def _orbit_contacts(main, born, cycle, channel, pack):
    """Mean opportunities per cycle from a cold start through the first batch's lifetime."""
    if not born:
        return 0.0
    cost = main.blade_durability_cost_normal if pack and main.blade_durability_cost_normal else 1.0
    lifetime = main.blade_hits / (cost * main.blade_hit_rate * _chance(main))
    # Pack travel and target changes prevent assuming prolonged contact.
    cycles = 1 if pack else max(1, ceil(lifetime / cycle))
    # Extract across the channel. Residual blades keep orbiting through later
    # setup and payoff actions. Each batch is bounded by its own durability.
    seconds = sum(min(lifetime, channel / 2 + i * cycle) for i in range(cycles)) / cycles
    return min(main.blade_limit * cycle, born * seconds) * main.blade_hit_rate


def alternate_payoffs(gd, gem, ev, spec, evaluate):
    """Only probe distinct equipment already present and enabled in the build."""
    items = {it["slot"]: it.get("raw") for it in spec.get("items", ()) if "slot" in it}
    pairs = {i: (items.get("Weapon 1" + suffix), items.get("Weapon 2" + suffix))
             for i, suffix in enumerate(("", " Swap", " Set 3"), 1)}
    for weapon, pair in pairs.items():
        if not pair[0] or pair == pairs.get(ev.active_weapon_set):
            continue
        for i, group in enumerate(spec["skills"], 1):
            if not group.get("gems") or not group.get("enabled", True) or not group.get(f"set{weapon}", True):
                continue
            skill = gd.gems_by_name.get(group["gems"][0]["name"])
            if skill and _role(gem, skill) == "decay":
                yield weapon, partial(evaluate, weapon=weapon, payoff=i)


def _one(ev, name, weapon):
    if (not ev.ok or ev.active_weapon_set != weapon or ev.stats.spirit_unreserved < 0
            or ev.stats.disabled_item_slots):
        return None
    group = [w for w in ev.group_witnesses if w.gem_name == name
             and w.weapon_set in (0, weapon) and not w.included_in_full_dps]
    return group[0] if len(group) == 1 else None


def decay_rotation(gd, ev, main, grant, evaluate, pack, payoff_probes, parts=None):
    """Compare manual explosions on witnessed weapon sets. `parts` receives what the best one consists of.

    A pack dies to the explosion, so each target gets a single setup. A lone boss keeps its Decay until it is
    consumed. The player repeats the setup for as long as that is known to work, and pays the immunity once.
    """
    st = ev.stats
    # PoB rates a single projectile of the main volley and the simulator multiplies that by the projectiles that hit
    # together, so the paid rotation is handed back for one projectile again. Decay counts for fewer of them.
    volley = shotgun_overlap_factor(
        st.projectile_count, st.can_shotgun, st.projectiles_not_fired, st.spread_std_dev, "pack" if pack else "pinnacle",
        gd.gems_by_name.get(main.gem_name)) if main.gem_name in DECAY_VOLLEYS else 1.0
    fed = min(volley, max(1.0, DECAY_VOLLEYS.get(main.gem_name, 0.0) * st.projectile_count))
    primer = None
    contacts = born = spent = 0.0
    channel = 1.0
    if main.blade_hit_rate and main.blade_hits:
        for w in ev.group_witnesses:
            gem = gd.gems_by_name.get(w.gem_name)
            if (not gem or w is main or w.weapon_set != main.weapon_set or w.included_in_full_dps
                    or w.is_reservation or w.is_meta or w.is_minion or "trigger" in gem.tags
                    or min(w.impale_applications_per_hit, _rate(w), w.hit_chance) <= 0):
                continue
            n = _contacts(gem, w, pack)
            blades, stock, seconds = _blade_batch(main, w, n)
            if blades > born:
                primer, contacts, born, spent, channel = w, n, blades, stock, seconds

    setup = channel + (1 / _rate(primer) if primer else 0)
    setups = 1 if pack else max(1, int(DECAY_BUILD_SECONDS / setup))
    build = setups * setup
    best, note = st, ""
    for weapon, probe in [(ev.active_weapon_set, evaluate), *payoff_probes]:
        action = _one(probe({}, grant.gem_name), grant.gem_name, weapon)
        if not action or _rate(action) <= 0:
            continue
        swap = WEAPON_OR_SKILL_SWAP_SECONDS if weapon != ev.active_weapon_set else 0.0
        cycle = build + 1 / _rate(action) + 2 * swap
        # Hits during the immunity still deal damage but add no Decay. Part of it passes on the way back to the
        # first weapon set. The blades orbit all the time. The next target of a pack is not immune.
        immune = 0.0 if pack else CONSUMED_IMMUNITY_SECONDS
        landed = 1 - min(build, max(0.0, immune - swap)) / build
        orbiting = 1 - min(cycle, immune) / cycle
        blade_hits = setups * _orbit_contacts(main, born, cycle / setups, channel, pack)
        weapon_hits = setups * channel * (main.blade_hit_rate or _rate(main)) * volley
        amount = main.decay_on_hit * _chance(main) * (blade_hits * orbiting + weapon_hits * fed / volley * landed)
        direct = main.average_damage * weapon_hits
        if primer:
            amount += setups * primer.decay_on_hit * _chance(primer) * contacts * landed
            direct += setups * primer.average_damage * contacts
            scale = 1 + max(0, spent / born - 1) * main.blade_damage_per_additional_impale
            direct += main.average_damage * blade_hits * scale
        blast = _one(probe({"decayConsumed": amount}, None), grant.gem_name, weapon)
        if not blast or blast.average_damage <= 0:
            continue
        # Price only the payoff's ailments. PoB's poison DPS can already cover
        # multiple stacks, so bound it to one stack and its paid uptime.
        ignite = blast.ignite_dps * min(1, blast.ignite_chance / 100) * min(1, blast.ignite_duration / cycle)
        poison = (blast.poison_dps / max(1, blast.poison_stacks_max)
                  * min(1, blast.poison_chance / 100) * min(1, blast.poison_duration / cycle))
        dps = (direct + blast.average_damage) / cycle + ignite + poison
        if not isfinite(dps) or dps / volley <= best.effective_dps:
            continue
        if volley > 1:  # an Ignite of its own would be spared by the overlap that follows
            ignite = 0.0

        def cost(resource):
            per_use = resource + "_cost"
            manual = getattr(action, per_use) + (setups * getattr(primer, per_use) if primer else 0)
            per_sec = max(getattr(st, per_use) * st.speed, getattr(st, resource + "_per_second_cost"))
            return (manual + per_sec * setups * channel) / (cycle * st.speed)

        best = replace(st, effective_dps=dps / volley, mana_cost=cost("mana"), life_cost=cost("life"),
                       mana_per_second_cost=0, life_per_second_cost=0, ignite_dps=ignite, poison_dps=poison / volley)
        source = f"{fed:.2f} Decay hits/volley" if volley > 1 else f"{born:.2f} blades/use"
        note = f"{amount:.0f} Decay every {cycle:.2f}s, {source}, payoff set {weapon}"
        if parts is not None:
            parts.update(amount=amount, direct=direct / cycle, payoff=dps - direct / cycle,
                         rate=blast.average_damage * blast.speed)
    return best, note


def searched_payoff(worker, gd, gem, spec):
    """The Decay per use and per hit with which Full DPS keeps the proportions of the paid rotation.

    The search rates one skill. Without this it chooses passives, gear and supports for the blades alone and never
    sees what raises the explosion. The explosion is linear in its Decay, so one amount stands for the whole cycle.
    A finished build is priced without it.
    """
    from .official_credit import allowed
    from .pob_optimizer import _GRANT_RULES
    from .trigger_rotation import granted_probe

    rule = _GRANT_RULES.get((gem.name, "decay"))
    if gem.name in DECAY_VOLLEYS and not feeds_decay_by_volley(gem):
        return None
    ev = worker.evaluate_spec(dict(spec, includeGroupWitness=True)) if rule else None
    if not ev or not ev.ok or ev.stats.effective_dps <= 0:
        return None
    here = [w for w in ev.group_witnesses if w.weapon_set in (0, ev.active_weapon_set)]
    main = next((w for w in here if w.gem_name == gem.name), None)
    grant = next((w for w in here if w.gem_name in gd.gems_by_name
                  and _role(gem, gd.gems_by_name[w.gem_name]) == "decay"), None)
    if not main or not grant or main.decay_on_hit <= 0 or not allowed(
            rule, "decay", actor=grant.gem_name, action=gem.name, source="search"):
        return None
    parts = {}
    decay_rotation(gd, ev, main, grant, granted_probe(worker, spec), False, (), parts)
    if not parts or min(parts["direct"], parts["rate"]) <= 0:
        return None
    same = ev.stats.effective_dps / parts["direct"]  # orbiting blades hit more often than the plain rate says
    return parts["amount"] * parts["payoff"] / parts["rate"] * same, main.decay_on_hit
