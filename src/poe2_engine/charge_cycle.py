"""Price a mandatory charge spender and a separately witnessed charge source."""
import re
from dataclasses import dataclass
from math import ceil, floor


def needs_frenzy(gd, gem):
    return bool(gd and gem and gd.gem_has_skill_type(gem, "RequiresCharges")
                and gd.gem_has_skill_type(gem, "SkillConsumesFrenzyChargesOnUse"))


def may_spend_frenzy(gd, gem):
    """An attack that works without Frenzy Charges but spends all it finds for more damage, such as Spiral Volley.
    Skills that take a single charge for another effect have their own price."""
    return bool(gd and gem and not needs_frenzy(gd, gem) and gd.gem_has_skill_type(gem, "SkillConsumesFrenzyChargesOnUse")
                and gd.gem_has_skill_type(gem, "Attack")
                and re.search(r"\bconsumes? (?:all |your )?frenzy charges\b", gem.description or "", re.I))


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

    @property
    def uptime(self):
        return 0. if self.error else self.attack / self.period


def strike_times(stats, seconds, strikes):
    # PoB averages the opening animation into hit rate. It is not a hit.
    start = 1 + stats.burst_more_speed / 100 if stats.burst_more_speed > 0 else 0.
    return tuple(seconds * (start + i) / (start + strikes) for i in range(1, strikes + 1))


def cycle(stats, source, swap_seconds, overhead=0., main=None, consumer=None):
    """Reserve a repeatable burst. Only the strongest timed leech continues after a hit."""
    from .rotation_payments import _Pool, EPS

    required = stats.removable_frenzy
    per = source.frenzy_on_parried_consumption
    uses = ceil(required / per) if per > 0 and required > 0 else 0
    attempts = uses / max(.0001, min(1., source.hit_chance / 100))
    swap = 2 * swap_seconds if source.weapon_set not in (0, 1) else 0.
    setup = attempts / max(.0001, source.speed)
    attack = stats.hits_per_use() / max(.0001, stats.speed)
    mana = stats.mana_cost + attempts * source.mana_cost
    life = stats.life_cost + stats.rage_life_loss_on_use + attempts * source.life_cost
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
    error = ""
    if stats.eternal_life and stats.energy_shield > 0 and life > 0:
        error = "life_payment_blocked"
    elif not uses or source.hit_chance <= 0 or source.speed <= 0 or stats.speed <= 0:
        error = "no_charge_sequence"
    elif stats.frenzy_duration and setup - 1 / source.speed + swap / 2 >= stats.frenzy_duration:
        error = "charge_expiry"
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


def rage_loss_at(stats, rage):
    return floor(stats.life * stats.life_loss_percent_per_five_rage * floor(rage / 5) / 100)


def encounter_stats(stats, payment, dps):
    """Simulate a single combined payment at the measured cycle rate."""
    from dataclasses import replace

    rate = 1 / payment["period"]
    active = payment["attack"] * rate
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
    times = strike_times(ev.stats, payment["attack"], max(1, int(ev.stats.hits_per_use())))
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
    share = periodic_share(interval, payment["period"])
    ratio = result.stats.effective_dps / ev.stats.effective_dps
    return dict(interval=interval, share=share, boosted_ratio=ratio, factor=1 + share * (ratio - 1))
