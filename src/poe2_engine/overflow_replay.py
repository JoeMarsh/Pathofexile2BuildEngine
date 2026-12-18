"""Measure banked life over repeated verified charge rotations without granting free starting life."""
from .rotation_payments import EPS, _Pool
from .charge_cycle import strike_times


def replay_life(stats, main, payment, consumer=None, *, cycles=20, pause_after=0, pause=0., damage=0.):
    """Hold the verified rotation fixed. No on-kill recovery, adds, flasks or extra casts.

    Damage is an optional fixed amount of life removed before each cycle, after
    mitigation. The cap never counts as earned life. Effects expire during pauses.
    """
    if cycles < 1 or min(pause_after, pause, damage) < 0 or payment.get("error"):
        raise ValueError("Expected a paid rotation and nonnegative timeline")
    life = _Pool(min(stats.life, main.recovery.get("LifeUnreserved", stats.life)), stats.life_regen, floor=1.)
    life.configure_leech(main.recovery, "Life")
    now = 0.
    active = 0.
    high = 0.
    above = 0.
    snapshots = []
    failure = ""
    chance = min(1., max(0., stats.hit_chance / 100))
    per_hit = {k: v * chance if k.endswith(("AmountPerHit", "AmountInstant", "OnHit")) else v
               for k,v in main.recovery.items()}
    attack = payment["attack"]
    hits = strike_times(stats, attack, max(1, int(stats.hits_per_use())))
    if payment["recovery_skill"] and (not consumer or consumer.gem_name != payment["recovery_skill"]):
        raise ValueError("Missing the paid recovery action")

    def advance(end):
        nonlocal now, above, high
        while now + EPS < end:
            life.expire(now)
            stop = min(end, life.next_expiry)
            dt = stop - now
            seconds_to_full = life.time_to(life.capacity)
            life.advance(dt)
            if life.balance > life.capacity + EPS:
                above += max(0., dt - seconds_to_full)
            high = max(high, life.balance - life.capacity)
            now = stop
        life.expire(now)

    for i in range(cycles):
        if pause_after and i and i % pause_after == 0:
            advance(now + pause)
        start = now
        if damage and not life.pay(damage):
            failure = "incoming_damage"
            break
        if not life.pay(payment["life"]):
            failure = "cannot_pay"
            break
        launch = start + payment["setup"] + payment["swap"]
        for offset in hits:
            advance(launch + offset)
            life.hit(now, per_hit, "Life")
            high = max(high, life.balance - life.capacity)
        if consumer and payment["recovery_skill"]:
            advance(launch + attack + payment["recovery_seconds"])
            stored = min(stats.total_dps, stats.blood_loss_hit_dps) * attack
            consumed = stored * min(1., consumer.blood_loss_consumed) * min(1., consumer.hit_chance / 100)
            fraction = consumer.blood_loss_consume_leech or 0.
            life.hit(now, dict(LifeLeechAmountPerHit=consumed*fraction,
                               LifeLeechAmountInstant=consumed*min(fraction, consumer.blood_loss_instant_leech),
                               LifeLeechDuration=consumer.blood_loss_leech_duration), "Life")
            high = max(high, life.balance - life.capacity)
        advance(start + payment["period"])
        active += payment["period"]
        snapshots.append(round(life.balance - life.capacity, 5))
    return dict(cycles=len(snapshots), active=active, elapsed=now, minimum=life.minimum,
                seconds_above_full=above, maximum_surplus=high, after_cycle=snapshots,
                ordinary_capacity=life.capacity, damage_per_cycle=damage, failure=failure)
