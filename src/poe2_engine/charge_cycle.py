"""Price a mandatory charge spender and a separately witnessed charge source."""
import re
from dataclasses import dataclass, replace
from math import ceil, floor

# Seconds that a refill in a boss fight costs beyond the two attack times, half before the first strike and half after the
# last one. 14 filmed cycles of two players take 0.76 s more than their panels add up to, at most 0.89 s (90% interval).
REFILL_PAUSE = 0.9


def needs_frenzy(gd, gem):
    return bool(gd and gem and gd.gem_has_skill_type(gem, "RequiresCharges")
                and gd.gem_has_skill_type(gem, "SkillConsumesFrenzyChargesOnUse"))


def required_frenzy_charges(gd, gem) -> int:
    """Minimum Frenzy Charges required to use a mandatory spender (`3` on Viridi's Wrath `GE[852]`, `1` on others)."""
    if gem is None:
        return 0
    ge_id = str(getattr(gem, "granted_effect_id", "") or "")
    name_low = str(getattr(gem, "name", "") or "").strip().lower()
    if ge_id == "ViridisWrathPlayer" or name_low == "viridi's wrath":
        return 3
    if gd is not None and needs_frenzy(gd, gem):
        desc = str(getattr(gem, "description", "") or "").lower()
        if "three frenzy charges" in desc or "3 frenzy charges" in desc:
            return 3
        if "two frenzy charges" in desc or "2 frenzy charges" in desc:
            return 2
        return 1
    return 0


def may_spend_frenzy(gd, gem):
    """An attack that works without Frenzy Charges but spends all it finds for more damage, such as Spiral Volley.
    Skills that take a single charge for another effect have their own price."""
    return bool(gd and gem and not needs_frenzy(gd, gem) and gd.gem_has_skill_type(gem, "SkillConsumesFrenzyChargesOnUse")
                and gd.gem_has_skill_type(gem, "Attack")
                and re.search(r"\bconsumes? (?:all |your )?frenzy charges\b", gem.description or "", re.I))


def takes_found_frenzy(gd, gem, supports=()):
    """A skill, or a support like Ferocity, that works without Frenzy Charges but takes them with every use. It never
    holds the charges that something else grants now and then, `found_charge_gain` counts them."""
    return bool(gd and gem and not needs_frenzy(gd, gem) and any(
        gd.gem_has_skill_type(g, "SkillConsumesFrenzyChargesOnUse") for g in (gem, *supports)))


_POWER_CONSUMING_ACTIVE_SKILLS: frozenset[str] = frozenset({
    "falling thunder",
    "flicker strike",
    "bonestorm",
    "oil barrage",
    "spell totem",
    "flame breath",
    "pinnacle of power",
    "hollow form",
    "charged staff",
    "raise zombie",
})

_POWER_CONSUMING_SUPPORTS: frozenset[str] = frozenset({
    "potential",
    "creeping chill",
    "abiding hex",
})


def takes_found_power(gd, gem, supports=(), stats=None, equipped_names=()) -> bool:
    """True when the build consumes Power Charges on use/upkeep (skill, support, Price of Power, Charge Regulation).

    Matches `takes_found_frenzy`: prevents low-rate or unverified charge generators from claiming permanent
    max-Power-Charge PoB2 bonuses (e.g. Lich `Price of Power` +40% MORE Spell Damage or `Spell Totem`).
    """
    if gem is None:
        return False
    mlow = str(getattr(gem, "name", "") or "").strip().lower()
    if mlow in _POWER_CONSUMING_ACTIVE_SKILLS:
        return True
    sup_objs = [
        (gd.gems_by_name.get(s) if (gd is not None and isinstance(s, str)) else s)
        for s in (supports or ())
    ]
    for s in (supports or ()):
        sname = str(getattr(s, "name", s) or "").strip().lower()
        if sname in _POWER_CONSUMING_SUPPORTS:
            return True
    if gd is not None and any(
        g is not None and gd.gem_has_skill_type(g, "SkillConsumesPowerChargesOnUse")
        for g in (gem, *sup_objs)
    ):
        return True
    tags = {str(t).lower() for t in (getattr(gem, "tags", None) or ())}
    sf = (getattr(stats, "skill_flags", None) or {}) if stats is not None else {}
    is_player_spell = (
        ("spell" in tags or bool(sf.get("spell")))
        and "minion" not in tags
        and not bool(sf.get("minion"))
        and "totem" not in tags
        and not bool(sf.get("totem"))
    )
    if is_player_spell and stats is not None:
        asc_low = {str(n).strip().lower() for n in (getattr(stats, "allocated_asc_notables", None) or ())}
        if "price of power" in asc_low or "steward of kulemak" in asc_low:
            return True
    eq_low = {str(n).strip().lower() for n in (equipped_names or ())}
    if "charge regulation" in eq_low:
        return True
    return False


def takes_one_charge(gem):
    """Works without Frenzy Charges and takes a single one for a stronger use. Rain of Arrows and the other spears do so
    as well, but the calculator does not show their charged use as one part that replaces the plain one."""
    return bool(gem and gem.name == "Glacial Lance")


def single_charge_source(gd, gem, supports, stats, groups):
    """The pair of swords for a skill that takes one charge. A support like Ferocity would take the charges as well.
    Callers that only ask about Freeze come without the game data. They get no payment."""
    if gd is None or not takes_one_charge(gem) or stats.resonance_keystone or any(gd.gem_has_skill_type(
            gd.gems_by_name.get(s) if isinstance(s, str) else s, "SkillConsumesFrenzyChargesOnUse") for s in supports or ()):
        return None
    from .official_credit import allowed

    source, gain = independent_source(groups), charged_gain(next((g for g in groups or () if g.index == 1), None))
    return source if source and gain > 1 and allowed(
        "greentusk_pair_refill", "single_charge", actor=source.gem_name, action=gem.name, amount=gain,
        source="charge_cycle") else None


def charged_gain(main):
    """How much stronger a use is with its Frenzy Charge. 1 if the calculator shows no such part."""
    return main.charged_part_damage / main.average_damage if (
        main and main.charged_part_damage > main.average_damage > 0) else 1.


_RIVAL_FRENZY_CONSUMERS: frozenset[str] = frozenset({
    "ferocity",
    "tumult",
    "charge regulation",
    "barrage",
})


def has_rival_frenzy_consumer(
    main,
    *,
    stats=None,
    supports=(),
    groups=None,
    game_data=None,
) -> bool:
    """Return True if another support, buff, or active group competes for Combat Frenzy's Frenzy Charges."""
    main_name = str(getattr(main, "gem_name", "") or "").strip().lower()
    main_idx = getattr(main, "index", 1)
    for g in getattr(main, "gems", None) or ():
        gl = str(g or "").strip().lower()
        if gl and gl != main_name and gl in _RIVAL_FRENZY_CONSUMERS:
            return True
    for s in supports or ():
        sname = (s if isinstance(s, str) else getattr(s, "name", "")) or ""
        if sname.strip().lower() in _RIVAL_FRENZY_CONSUMERS:
            return True
        if game_data is not None:
            gobj = game_data.gems_by_name.get(sname) if isinstance(s, str) else s
            if gobj is not None and game_data.gem_has_skill_type(gobj, "SkillConsumesFrenzyChargesOnUse"):
                return True
    if stats is not None:
        for b in getattr(stats, "active_buffs", None) or ():
            if str(b or "").strip().lower() in _RIVAL_FRENZY_CONSUMERS:
                return True
    for grp in groups or ():
        if getattr(grp, "index", None) == main_idx:
            continue
        if getattr(grp, "enabled", True) is False:
            continue
        gname = str(getattr(grp, "gem_name", "") or "").strip().lower()
        if gname in _RIVAL_FRENZY_CONSUMERS:
            return True
        for gg in getattr(grp, "gems", None) or ():
            if str(gg or "").strip().lower() in _RIVAL_FRENZY_CONSUMERS:
                return True
        if game_data is not None and gname:
            gobj = game_data.gems_by_name.get(getattr(grp, "gem_name", ""))
            if gobj is not None and game_data.gem_has_skill_type(gobj, "SkillConsumesFrenzyChargesOnUse"):
                return True
    return False


def found_charge_gain(
    main,
    uses_per_second,
    seconds_between_freezes,
    *,
    stats=None,
    supports=(),
    groups=None,
    game_data=None,
):
    """Factor on the damage of a skill that takes a Frenzy Charge whenever Combat Frenzy has granted one.

    A Freeze grants one charge, at most one per cooldown. The use that takes it is paid its stronger part in place of
    the plain one. Electrocute and Pin grant charges as well, but their rate on a boss is not known.
    Returns 1.0 when Resonance redirects Frenzy Charges into Power Charges, or when a rival consumer
    (Ferocity, Tumult, Charge Regulation, Barrage) competes for the same Frenzy pool.
    """
    from .official_credit import allowed

    if not main or main.frenzy_cooldown <= 0 or uses_per_second <= 0:
        return 1.
    if stats is not None and getattr(stats, "resonance_keystone", False):
        return 1.
    if has_rival_frenzy_consumer(main, stats=stats, supports=supports, groups=groups, game_data=game_data):
        return 1.
    share = min(1., 1 / (max(main.frenzy_cooldown, seconds_between_freezes) * uses_per_second))
    gain = 1 + share * (charged_gain(main) - 1)
    return gain if gain > 1 and allowed(
        "combat_frenzy_supply", "charged_share", actor="Combat Frenzy", action=main.gem_name, amount=gain,
        source="charge_cycle") else 1.


def charge_regulation_interval_s(skills_or_gems) -> float:
    """Return Charge Regulation's periodic charge-consumption interval (10.0s + 0.12s/quality), or 0.0 if inactive."""
    for item in skills_or_gems or ():
        if isinstance(item, dict):
            if not item.get("enabled", True):
                continue
            for g in item.get("gems") or ():
                if str(g.get("name", "")).strip().lower() == "charge regulation":
                    q = max(0.0, float(g.get("quality", 0) or 0.0))
                    return 10.0 + 0.12 * q
            if str(item.get("name", "")).strip().lower() == "charge regulation":
                q = max(0.0, float(item.get("quality", 0) or 0.0))
                return 10.0 + 0.12 * q
        else:
            if str(getattr(item, "name", "")).strip().lower() == "charge regulation":
                q = max(0.0, float(getattr(item, "quality", 20) or 0.0))
                return 10.0 + 0.12 * q
    return 0.0


def independent_source(groups):
    """A hit that itself applies the debuff and counts as consuming it, as Engage does with a pair of Greentusks.
    Never infer two triggers from dual wield, or assume a target starts Parried or that a parry is available."""
    from .official_credit import allowed

    source = next((g for g in groups or () if g.frenzy_on_parried_consumption > 0 and g.applies_parried_on_hit
                   and g.counts_as_consuming_parried and g.hit_chance > 0 and g.speed > 0
                   and not (g.is_minion or g.is_meta or g.is_reservation or g.trigger_rate)
                   and not g.label.lower().startswith(("clear", "set-2 clear"))), None)
    return source if source and allowed(
        "greentusk_pair_refill", "refill", actor=source.gem_name, action="Frenzy Charges",
        amount=source.frenzy_on_parried_consumption, unit="charges", source="charge_cycle") else None


@dataclass(frozen=True)
class ChargeCycle:
    index: int
    uses: int
    setup: float
    swap: float
    attack: float
    mana: float
    life: float
    period: float
    error: str = ""
    life_recovered: float = 0.
    mana_recovered: float = 0.
    recovery_skill: str = ''
    recovery_seconds: float = 0.
    life_overflow: float = 0.
    life_overflow_limit: float = 0.
    charges: int = 0  # uses of the main skill that each take one charge of the refill, 0 if one use spends them all
    gain: float = 1.  # and how much stronger such a use is than one without a charge

    @property
    def uptime(self):
        return 0. if self.error else self.attack / self.period


def strike_times(stats, seconds, strikes):
    # PoB averages the opening animation into hit rate. It is not a hit.
    start = 1 + stats.burst_more_speed / 100 if stats.burst_more_speed > 0 else 0.
    return tuple(seconds * (start + i) / (start + strikes) for i in range(1, strikes + 1))


def use_cost(stats, source, swap_seconds, *, min_charges: int = 1):
    """What one use pays with its charges: refills, their seconds, seconds of swaps, mana and life."""
    required = stats.removable_frenzy
    per = source.frenzy_on_parried_consumption
    min_req = max(1, int(min_charges or 1))
    cap = int(getattr(stats, "frenzy_capacity", 0) or 0)
    if required < min_req or (cap > 0 and cap < min_req):
        uses = 0
    else:
        uses = ceil(required / per) if per > 0 and required > 0 else 0
    attempts = uses / max(.0001, min(1., source.hit_chance / 100))
    swap = 2 * swap_seconds if source.weapon_set not in (0, 1) else 0.
    return (uses, attempts / max(.0001, source.speed), swap, stats.mana_cost + attempts * source.mana_cost,
            stats.life_cost + stats.rage_life_loss_on_use + attempts * source.life_cost)


def _unpayable(stats, source, uses, setup, swap, life):
    if stats.eternal_life and stats.energy_shield > 0 and life > 0:
        return "life_payment_blocked"
    if not uses or source.hit_chance <= 0 or source.speed <= 0 or stats.speed <= 0:
        return "no_charge_sequence"
    if stats.frenzy_duration and setup - 1 / source.speed + swap / 2 >= stats.frenzy_duration:
        return "charge_expiry"
    return ""


def pack_stats(stats, source, swap_seconds, *, min_charges: int = 1):
    """The same payment for packs. The simulator counts the uses, and life and mana come from the pools of the map.
    None if a use cannot be paid."""
    uses, setup, swap, mana, life = use_cost(stats, source, swap_seconds, min_charges=min_charges)
    if (_unpayable(stats, source, uses, setup, swap, life) or life + mana * stats.blood_magic >= stats.life
            or (not stats.blood_magic and mana > stats.mana_unreserved)):
        return None
    return replace(stats, use_setup_seconds=setup + swap, mana_cost=mana, mana_per_second_cost=0.,
                   life_cost=life, life_per_second_cost=0.)


def cycle(stats, source, swap_seconds, overhead=0., main=None, consumer=None, *, min_charges: int = 0):
    """Reserve a repeatable burst. Only the strongest timed leech continues after a hit."""
    from .rotation_payments import _Pool, EPS

    main_name_low = str(getattr(main, "gem_name", "") or "").strip().lower() if main is not None else ""
    eff_min = max(1, int(min_charges or 0), 3 if main_name_low == "viridi's wrath" else 1)
    uses, setup, swap, mana, life = use_cost(stats, source, swap_seconds, min_charges=eff_min)
    swap += REFILL_PAUSE
    attack = stats.hits_per_use() / max(.0001, stats.speed)
    # A consumption hit occurs after the burst. Never count an on-kill effect
    # or reuse the same stored loss for a subsequent burst.
    action = 0.
    if consumer:
        action = 1 / consumer.action_rate
        life += consumer.life_cost
        mana += consumer.mana_cost
    if stats.blood_magic:
        life, mana = life + mana, 0.
    duration = (attack + setup + swap + action) / max(.01, 1 - overhead)
    if consumer:
        duration = max(duration, consumer.cooldown, 1 / consumer.speed)
    error = _unpayable(stats, source, uses, setup, swap, life)
    recovery = main.recovery if main else {}
    times = strike_times(stats, attack, max(1, int(stats.hits_per_use())))
    rec = {}
    life_pool = None
    for name, spend, regen, maximum in (
        ("Life", life, stats.life_regen, stats.life),
        ("Mana", mana, stats.mana_regen, stats.mana_unreserved),
    ):
        if error or (not spend and not (name == "Life" and recovery.get("LifeLeechOverflow"))):
            continue
        cap = min(maximum, recovery.get(name + "Unreserved", maximum))
        pool = _Pool(cap, regen, floor=float(name == "Life"))
        pool.configure_leech(recovery, name)
        if not pool.pay(spend):
            error = "opening_" + name.lower()
            break
        # Conservatively ignore the primer's recovery. Do not spend a kill,
        # double count dual-wield contacts or stack overlapping leeches.
        now = 0.
        def advance(end):
            nonlocal now
            while now < end:
                stop = min(end, pool.next_expiry)
                pool.advance(stop - now)
                now = stop
                pool.expire(now)

        chance = min(1., max(0., stats.hit_chance / 100))
        data = {k: v * chance if k.endswith(("AmountPerHit", "AmountInstant", "OnHit")) else v
                for k, v in recovery.items()}
        for t in times:
            advance(setup + swap + t)
            pool.hit(now, data, name)
        if consumer and name == "Life":
            advance(setup + swap + attack + action)
            stored = min(stats.total_dps, stats.blood_loss_hit_dps) * attack
            consumed = stored * min(1., consumer.blood_loss_consumed) * min(1., consumer.hit_chance / 100)
            fraction = consumer.blood_loss_consume_leech or 0.
            pool.hit(now, dict(LifeLeechAmountPerHit=consumed * fraction,
                               LifeLeechAmountInstant=consumed * min(fraction, consumer.blood_loss_instant_leech),
                               LifeLeechDuration=consumer.blood_loss_leech_duration), name)
        # Full-to-full accounting cannot spend the starting pool indefinitely.
        while pool.balance < cap - EPS:
            stop = min(now + pool.time_to(cap), pool.next_expiry)
            if stop == float("inf"):
                error = "unsustainable_" + name.lower()
                break
            if stop <= now:
                break
            advance(stop)
        duration = max(duration, now)
        rec[name] = pool.budget
        if name == "Life" and pool.leech_limit > cap:
            life_pool = pool, now
    overflow = limit = 0.
    if life_pool and not error:
        pool, now = life_pool
        advance(duration)
        overflow = max(0., pool.balance - pool.capacity)
        limit = pool.leech_limit - pool.capacity
        rec["Life"] = pool.budget
    return ChargeCycle(source.index, uses, setup, swap, attack, mana, life, duration, error,
                       rec.get("Life", 0.), rec.get("Mana", 0.), consumer.gem_name if consumer else "", action,
                       overflow, limit)


def _uses(stats, n):
    """Several uses in a row as one burst that takes `n` charges."""
    return replace(stats, removable_frenzy=n, average_burst_hits=n * stats.hits_per_use(),
                   mana_cost=n * stats.mana_cost, life_cost=n * stats.life_cost,
                   rage_life_loss_on_use=n * stats.rage_life_loss_on_use)


def _charges_brought(stats, source):
    return int(min(stats.frenzy_capacity, source.frenzy_on_parried_consumption))


def single_cycle(stats, source, swap_seconds, overhead, main):
    """One refill, then one stronger use for each of its charges, as many as pay off. Mana counts over the length of a fight
    as for the plain use, and the simulator spends the pools. None if they cannot hold a refill and one use."""
    from .rotation_optimizer import mana_sustainability_factor

    best = None
    for n in range(1, _charges_brought(stats, source) + 1):
        paid = pack_stats(_uses(stats, n), source, swap_seconds)
        attack = n * stats.hits_per_use() / stats.speed if paid else 0.
        if not paid or stats.frenzy_duration and paid.use_setup_seconds + attack >= stats.frenzy_duration:
            continue
        uses, setup, swap, mana, life = use_cost(_uses(stats, n), source, swap_seconds)
        swap += REFILL_PAUSE
        period = (setup + swap + attack) / max(.01, 1 - overhead)
        period /= mana_sustainability_factor(mana, 1 / period, stats)[0]
        if best is None or attack / period > best.uptime:
            best = ChargeCycle(source.index, uses, setup, swap, attack, mana, life, period, charges=n, gain=charged_gain(main))
    return best


def single_pack_stats(stats, source, swap_seconds, main):
    """The same for packs. Every use carries its share of the refill."""
    for n in range(_charges_brought(stats, source), 0, -1):
        paid = pack_stats(_uses(stats, n), source, swap_seconds)
        if paid:
            return replace(paid, effective_dps=stats.effective_dps * charged_gain(main),
                           use_setup_seconds=paid.use_setup_seconds / n, mana_cost=paid.mana_cost / n,
                           life_cost=paid.life_cost / n, average_burst_hits=stats.average_burst_hits,
                           removable_frenzy=stats.removable_frenzy, rage_life_loss_on_use=stats.rage_life_loss_on_use)
    return None


def rage_loss_at(stats, rage):
    return floor(stats.life * stats.life_loss_percent_per_five_rage * floor(rage / 5) / 100)


def encounter_stats(stats, payment, dps):
    """Simulate a single combined payment at the measured cycle rate."""
    rate = 1 / payment["period"]
    active = payment["attack"] * rate
    if n := payment.get("charges"):
        # Each use pays its share. The pools of the fight pay and recover as they do for a plain use.
        return replace(stats, effective_dps=dps, speed=n * rate, average_burst_hits=1.,
                       skill_flags=dict(stats.skill_flags, paid_contact_cycle=True),
                       mana_cost=payment["mana"] / n, mana_per_second_cost=0.,
                       life_cost=payment["life"] / n, life_per_second_cost=0.,
                       **{k: getattr(stats, k) * active for k in (
                           "mana_leech_rate", "mana_on_hit_rate", "life_leech_rate", "life_on_hit_rate")})
    fraction = None
    if payment["life"]:
        # The discrete balance already applied the full-life rate and capped
        # ordinary on-hit gains. Only its earned surplus can cross full.
        recovered = payment["life_recovered"]
        fraction = min(1., payment.get("life_overflow", 0.) / recovered) if recovered > 0 else 0.
    # The period already holds the setup, both swaps and the recovery of the resources.
    return replace(stats, effective_dps=dps, speed=rate, average_burst_hits=1.,
                   skill_flags=dict(stats.skill_flags, paid_contact_cycle=True),
                   paid_overflow_fraction=fraction,
                   mana_cost=payment["mana"] * rate / max(.2, rate), mana_per_second_cost=0.,
                   life_cost=payment["life"] * rate / max(.2, rate), life_per_second_cost=0.,
                   mana_leech_rate=payment["mana_recovered"] * rate if payment["mana"] else stats.mana_leech_rate * active,
                   mana_on_hit_rate=0. if payment["mana"] else stats.mana_on_hit_rate * active,
                   life_leech_rate=payment["life_recovered"] * rate if payment["life"] else stats.life_leech_rate * active,
                   life_on_hit_rate=0. if payment["life"] else stats.life_on_hit_rate * active)


def periodic_share(interval, period):
    """A boost starts its cooldown on use. A burst is one use, regardless of its hit count."""
    if period <= 0 or interval <= 0:
        return 0.
    return 1. / max(1, ceil(interval / period - 1e-9))


def trigger_share(chance, duration, period, delays):
    """One successful setup hit per cycle. Count unexpired chances at each impact."""
    if period <= 0 or duration <= 0 or not delays:
        return 0.
    miss = 1. - min(1., max(0., chance / 100.))
    return sum(1. - miss ** max(0, ceil((duration - t) / period - 1e-9))
               for t in delays) / len(delays)


def setup_crit_buff(worker, spec, ev, payment):
    """A global attack buff can only be started by the linked setup skill."""
    source = independent_source(ev.group_witnesses)
    if (not source or not source.blazing_critical_duration or source.index != payment["index"]
            or source.crit_chance <= 0 or ev.stats.effective_dps <= 0):
        return {}
    times = strike_times(ev.stats, payment["attack"], max(1, int(ev.stats.hits_per_use())) * max(1, payment.get("charges", 0)))
    share = trigger_share(source.crit_chance, source.blazing_critical_duration, payment["period"],
                          [payment["swap"] / 2 + t for t in times])
    if not share:
        return {}
    probe = dict(spec, includeExports=False, config=dict(spec["config"], conditionBlazingCritical=True))
    boosted = worker.evaluate_spec(probe)
    if (not boosted.ok or boosted.main_skill_name != ev.main_skill_name
            or boosted.active_weapon_set != ev.active_weapon_set):
        return {"error": "unverified_setup_crit_buff"}
    ratio = boosted.stats.effective_dps / ev.stats.effective_dps
    return dict(duration=source.blazing_critical_duration, chance=source.crit_chance, share=share,
                boosted_ratio=ratio, factor=1 + share * (ratio - 1))


def timed_support(worker, spec, ev, payment):
    """Probe a boosted use without relying on its extra leech for baseline sustainability."""
    interval = ev.stats.vampiric_support_interval
    if not interval or not payment or ev.stats.effective_dps <= 0:
        return {}
    probe = dict(spec, includeExports=False, config=dict(spec["config"], ascVampiricBoost=True))
    result = worker.evaluate_spec(probe)
    if (not result.ok or result.main_skill_name != ev.main_skill_name
            or result.active_weapon_set != ev.active_weapon_set
            or result.stats.vampiric_support_interval != interval):
        return {"error": "unverified_periodic_boost"}
    share = periodic_share(interval, payment["period"] / max(1, payment.get("charges", 0)))
    ratio = result.stats.effective_dps / ev.stats.effective_dps
    return dict(interval=interval, share=share, boosted_ratio=ratio, factor=1 + share * (ratio - 1))
