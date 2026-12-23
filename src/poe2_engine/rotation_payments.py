"""Event-based single-target payment for a placement and timed detonation.

Read per-connection recovery for each part. Ordinary leech ends on filling its pool.
Multiple timed instances recover at the strongest remaining rate.
"""
from __future__ import annotations

import math
import random
from statistics import mean

from .armour_cycle import price_armour
from .rage_pricing import RageCurve

EPS = 1e-8


class UnaffordableAction(ValueError):
    """One action or its reserve exceeds an available pool."""


class _Pool:
    """One balance, with timed leeches competing instead of stacking."""

    def __init__(self, capacity, regen, floor=0.):
        self.capacity = self.balance = self.minimum = max(0., capacity)
        self.regen = max(0., regen)
        self.floor = floor
        self.spent = self.leeched = self.instant = self.regenerated = 0.
        self.waiting = self.leech_time = self.budget = 0.
        self.effects = []
        # With no life payments, measure potential recovery under incoming
        # pressure. The encounter clips that budget at full health.
        self.pressured = False
        self.leech_limit = self.capacity
        self.retain_leech = False
        self.full_factor = 1.

    def configure_leech(self, data, resource):
        overflow = bool(data.get(resource + "LeechOverflow"))
        self.leech_limit = self.capacity * (1.5 if overflow else 1.)
        self.retain_leech = bool(data.get(resource + "LeechOnFull")) and not overflow
        self.full_factor = max(0., data.get(resource + "LeechFullFactor", 1.))

    def _end_leech(self):
        if not self.pressured and not self.retain_leech and self.balance >= self.leech_limit - EPS:
            self.effects.clear()

    @property
    def rate(self):
        return max((rate for _, rate in self.effects), default=0.)

    @property
    def next_expiry(self):
        return min((end for end, _ in self.effects), default=math.inf)

    def expire(self, now):
        self.effects[:] = [pair for pair in self.effects if pair[0] > now + EPS]

    def time_to(self, target):
        """Time to a balance at current rates, valid until the next event."""
        if self.balance + EPS >= target:
            return 0.
        total = self.regen + self.rate
        if not total or target > self.capacity + EPS:
            return math.inf
        return (target - self.balance) / total

    def pay(self, cost):
        if self.balance + EPS < cost + self.floor:
            return False
        self.balance = max(self.floor, self.balance - cost)
        self.minimum = min(self.minimum, self.balance)
        self.spent += cost
        return True

    def hit(self, now, data, resource):
        if resource + "LeechOverflow" in data or resource + "LeechOnFull" in data:
            self.configure_leech(data, resource)
        # Snapshot the penalty at creation. An earlier instance that crossed
        # full life keeps its original recovery rate for its remaining duration.
        factor = self.full_factor if self.balance >= self.capacity - EPS else 1.
        instant = data.get(resource + "LeechAmountInstant", 0) * factor
        per_hit = data.get(resource + "LeechAmountPerHit", 0) * factor
        duration = data.get(resource + "LeechDuration", 0)
        on_hit = data.get(resource + "OnHit", 0)
        offered = instant + on_hit
        gain = min(max(0., self.capacity - self.balance), on_hit)
        gain += min(max(0., self.leech_limit - self.balance - gain), instant)
        self.instant += gain
        self.budget += offered if self.pressured else gain
        self.balance += gain
        if per_hit > instant and duration > EPS:
            self.effects.append((now + duration, (per_hit - instant) / duration))
        self._end_leech()

    def advance(self, dt):
        rate = self.rate
        total = self.regen + rate
        # Ordinary regeneration stops at full. Only eligible leech can fill
        # the extra pool, even if a single step crosses both thresholds.
        ordinary = min(max(0., self.capacity - self.balance), total * dt)
        first = ordinary / total if total else 0.
        extra = min(max(0., self.leech_limit - self.balance - ordinary), rate * max(0., dt - first))
        gain = ordinary + extra
        from_leech = first * rate + extra
        if rate:
            self.leech_time += dt if self.pressured or self.retain_leech else from_leech / rate
        self.budget += rate * dt if self.pressured else from_leech
        self.leeched += from_leech
        self.regenerated += gain - from_leech
        self.balance += gain
        self._end_leech()


def payment_pools(stats, wall):
    """Use the equipped set's available life, excluding reservations."""
    if stats.has_infernal_flame:
        raise ValueError("Infernal Flame is not a rechargeable skill cost")
    life = wall.recovery.get("LifeUnreserved", stats.life)
    mana = _Pool(0, 0) if stats.blood_magic else _Pool(stats.mana_unreserved, stats.mana_regen)
    return mana, _Pool(life, stats.life_regen, floor=1.)


def action_costs(stats, group):
    """PoB normally already converted ManaCost into LifeCost for Blood Magic."""
    if group is None:
        return 0., 0.
    if stats.blood_magic:
        return 0., group.life_cost + group.mana_cost
    return group.mana_cost, group.life_cost


def simulate_payments(stats, wall, slam, overhead, *, seconds=60, active_window=0, gap=0, seed=0,
                      curse=None, hits=True, extras=()):
    """Cold start at full pools. Pay both costs before each action.

    `extras` are further warcries that take turns with `slam` at setting off the wall.

    One recovery opportunity per contributor at a shared impact is conservative
    where several segments land. An expired delayed hit cannot sustain leech.
    """
    if seconds <= 0 or gap < 0 or (gap and active_window <= 0) or not 0 <= overhead < 1:
        raise ValueError("Invalid payment timeline")
    independent = slam.totem_duration > 0 or slam.warcry_cast_time > 0
    if wall.speed <= 0 or (not independent and slam.speed <= 0):
        raise ValueError("Missing action rates")
    rng = random.Random(seed)
    mana, life = pools = payment_pools(stats, wall)
    wall_cost, slam_cost, curse_cost = (action_costs(stats, g) for g in (wall, slam, curse))
    extra_costs = [action_costs(stats, g) for g in extras]
    life.pressured = not (wall_cost[1] or slam_cost[1] or curse_cost[1] or any(c[1] for c in extra_costs))
    if not life.pressured and stats.eternal_life and stats.energy_shield > 0:
        raise ValueError("Eternal Life prevents life payments while Energy Shield remains")
    duty = 1 - overhead
    if curse:
        if curse.speed <= 0 or curse.duration <= 0:
            raise ValueError("Missing manual refresh timing")
        duty = min(1., duty + .068)
    wall_dt = 1 / wall.speed / duty
    if independent:
        slam_dt = slam.warcry_cast_time
    else:
        from .shatter_timing import partner_action_time_s
        slam_dt = partner_action_time_s(
            slam, move_speed_mod=float(getattr(stats, "move_speed_mod", 1.0) or 1.0),
        ) / duty
    hold = wall.duration or math.inf
    if hold + EPS < slam_dt:
        raise ValueError("Placement expires before the impact")
    # Reserve both costs, allowing only guaranteed regeneration before
    # expiry. Never assume that the as-yet-unpaid impact will fund itself.
    reserve = tuple(a + b - pool.regen * (wall_dt + hold - slam_dt) if math.isfinite(hold) else 0.
                    for pool, a, b in zip(pools, wall_cost, slam_cost))
    now = active_start = waiting = 0.
    events, pending, gaps, refreshes = [], [], [], []
    lost_impacts = 0
    blocked = stalled = False

    def hit(part):
        if not hits:
            return
        group = wall if part == 'main' else slam
        if rng.random() >= group.hit_chance / 100:
            return
        data = group.delayed_recovery if part == 'future' else group.recovery
        life.hit(now, data, "Life")
        mana.hit(now, data, "Mana")

    def advance(stop, target=None, reachable=True):
        nonlocal now, lost_impacts, stalled
        stop = min(seconds, stop)
        while now < stop - EPS:
            until = min(stop, pending[0][0] if pending else stop)
            waiting_on = []
            for i, pool in enumerate(pools):
                pool.expire(now)
                until = min(until, pool.next_expiry)
                goal = pool.capacity
                if target and pool.balance + EPS < target[i]:
                    waiting_on.append(pool)
                    goal = target[i]
                    if not pending and pool.regen + pool.rate <= 0:
                        stalled = True
                if pool.balance + EPS < goal:
                    until = min(until, now + pool.time_to(goal))
            if target and not waiting_on:
                return
            dt = until - now
            for pool in waiting_on:
                pool.waiting += dt
            for pool in pools:
                pool.advance(dt)
            now = until
            while pending and pending[0][0] <= now + EPS:
                due, idx = pending.pop(0)
                if reachable or abs(due-stop) < EPS:
                    hit('future')
                    events[idx][3] = due
                else:
                    lost_impacts += 1

    def pay(costs, reserves=(0., 0.)):
        nonlocal waiting, blocked
        needs = tuple(max(c, r) + p.floor for p, c, r in zip(pools, costs, reserves))
        if any(need > p.capacity + EPS for p, need in zip(pools, needs)):
            blocked = True
            return False
        if any(p.balance + EPS < need for p, need in zip(pools, needs)):
            start = now
            advance(seconds, target=needs)
            waiting += now - start
        if now >= seconds - EPS or any(p.balance + EPS < need for p, need in zip(pools, needs)):
            return False
        for pool, cost in zip(pools, costs):
            pool.pay(cost)
        return True

    def wait(needs):
        """Seconds until the pools hold this much at their present rates."""
        return max(p.time_to(need + p.floor) for p, need in zip(pools, needs))

    turns = None
    if extras:
        from .shatter_timing import WarcryTurns

        cries = list(zip(extras, extra_costs))
        if slam.warcry_cast_time > 0 and not slam.totem_duration:
            cries.insert(0, (slam, slam_cost))
        turns = WarcryTurns(cries, wall_cost=wall_cost, wall_dt=wall_dt, regen=tuple(p.regen for p in pools))

    def next_strike():
        """Impact of an attack as main trigger if the next wall waits for it."""
        paid = wait(tuple(map(max, wall_cost, reserve)))
        if paid == math.inf:
            return paid
        ready = paid + wall_dt
        for p, a, b in zip(pools, wall_cost, slam_cost):
            rate = p.regen + p.rate
            short = a + b + p.floor - min(p.capacity, p.balance + rate * paid)
            if short > EPS:
                ready = max(ready, paid + short / rate if rate else math.inf)
        return now + ready + slam_dt

    trigger_times = {}
    if independent:
        from .shatter_timing import trigger_timeline

        trigger_times = trigger_timeline(
            wall, slam, wall_dt=wall_dt, seconds=seconds, active_window=active_window, gap=gap,
            curse=curse, now=lambda: now, pay=pay, advance=advance, hit=hit, events=events,
            gaps=gaps, refreshes=refreshes, wall_cost=wall_cost, slam_cost=slam_cost,
            curse_cost=curse_cost, regen=tuple(p.regen for p in pools), turns=turns, wait=wait)

    while not independent and now < seconds - EPS:
        if curse and (not refreshes or now >= refreshes[-1] + curse.duration - EPS):
            if not pay(curse_cost):
                break
            refreshes.append(now)
            advance(now + 1 / curse.speed)
        turn = turns.next(now, wait, next_strike()) if turns else None
        if turn:
            done = turns.shout(turn, lambda: now, pay, advance)
            if not done:
                break
            start, trigger, impact = done
            turns.used[len(events)] = turn[0].index
        else:
            if not pay(wall_cost, reserve):
                break
            start = now
            advance(now + wall_dt)
            if not pay(slam_cost):
                break
            trigger = now
            impact = now + slam_dt
        advance(impact)
        if impact > seconds + EPS:
            break
        events.append([start, trigger, impact, None])
        if not turn:
            hit('slam')
        hit('main')
        delay = slam.detonation_time
        if not turn and delay > 0 and len(pending) < int(slam.detonation_limit):
            pending.append((now + delay, len(events) - 1))
        if gap and now - active_start >= active_window - EPS and now < seconds - EPS:
            gaps.append((now, min(seconds, now + gap)))
            advance(now + gap, reachable=False)
            active_start = now
    if blocked:
        advance(seconds)
    for p in pools:
        assert abs(p.capacity + p.instant + p.leeched + p.regenerated - p.spent - p.balance) < .001
    return dict(events=[tuple(x) for x in events], gaps=gaps, spent=mana.spent, waiting=waiting,
                trigger_times=trigger_times,
                extra_triggers={i: k for i, k in turns.used.items() if i < len(events)} if turns else {},
                ending_pool=mana.balance, regenerated=mana.regenerated, leeched=mana.leeched,
                instant=mana.instant, leech_time=mana.leech_time, mana_waiting=mana.waiting,
                life_capacity=life.capacity, life_spent=life.spent, life_regenerated=life.regenerated,
                life_leeched=life.leeched, life_instant=life.instant, life_minimum=life.minimum,
                life_ending_pool=life.balance, life_waiting=life.waiting, life_budget=life.budget,
                blocked=blocked, stalled=stalled, lost_impacts=lost_impacts, refreshes=refreshes,
                active_seconds=seconds - sum(hi-lo for lo,hi in gaps))


REPLAY_CONDITIONS = ("conditionLeeching", "conditionLeechingLife", "conditionLeechingMana",
                     "conditionLeechingEnergyShield", "conditionEnemyArmourBroken", "conditionEnemySunderedArmour")


def warcry_turns(stats, wall, partner, cries, overhead, wall_hit, partner_hit):
    """Gain over the main trigger alone when these warcries take turns with it, and their group indices.

    Both sides pay for the same minute. Without a gain the warcries stay out of the rotation.
    """
    def worth(extras):
        trace = simulate_payments(stats, wall, partner, overhead, extras=extras)
        if trace["blocked"] or trace["stalled"]:
            return 0.
        own = [e for i, e in enumerate(trace["events"]) if i not in trace["extra_triggers"]]
        return (len(trace["events"]) * wall_hit + len(own) * partner_hit
                + sum(e[3] is not None for e in own) * partner.detonation_damage)

    try:
        alone = worth(())
        gain = worth(cries) / alone if alone > 0 else 1.
    except ValueError:
        return 1., ()
    return (gain, tuple(c.index for c in cries)) if gain > 1 + EPS else (1., ())


def replay_rotation(worker, gd, spec, *, trials=24, seconds=60, active_window=0, gap=0,
                    overlap_hits=None, delayed_contact=True, loaded=False):
    """Price a linked placement and detonation with actual per-action costs.

    Leech amounts use an intact-target representative native sample. Damage,
    funding, expiries and consumption use individual launches and impacts.
    A paid manual debuff is optimistically active for all hits. Treat this
    as an upper bound when a cast can lapse.
    """
    group = spec["skills"][0]["gems"]
    gem = gd.find_gem(group[0]["name"])
    supports = [gd.find_gem(g["name"]) for g in group[1:] if g.get("enabled", True)]
    config = dict(spec["config"])
    for key in REPLAY_CONDITIONS:
        config.pop(key, None)
    clean = dict(spec, config=config, includeGroupWitness=True, includeExports=False)
    config["multiplierRage"] = 0
    # Socket searches run overlays on an already loaded build, without a tree or items in spec.
    neutral = (worker.evaluate_skills_fast(clean["skills"], config=config, include_group_witness=True)
               if loaded else worker.evaluate_spec(clean))
    def sample(n, broken):
        cfg = dict(config, multiplierRage=n)
        if broken:
            cfg["conditionEnemyArmourBroken"] = True
        return worker.evaluate_skills_fast(clean["skills"], config=cfg, include_group_witness=True)

    return replay_samples(gd, gem, supports, neutral, sample, trials=trials, seconds=seconds,
                          active_window=active_window, gap=gap, overlap_hits=overlap_hits,
                          delayed_contact=delayed_contact)


def replay_samples(gd, gem, supports, neutral, sample, *, trials=16, seconds=60,
                   active_window=0, gap=0, overlap_hits=None, delayed_contact=True):
    """Replay the same resource clock for a native spec or an imported XML build."""
    from .rage_pricing import snapshot_stacks

    if not neutral.ok:
        raise ValueError(neutral.error)
    stacks = snapshot_stacks(gem, neutral.stats, neutral.group_witnesses, gd, supports=supports,
                             weapon_set=neutral.active_weapon_set)

    def curve(broken):
        def probe(n):
            return sample(n, broken)

        first = probe(stacks)
        if (not first.ok or first.main_skill_name != neutral.main_skill_name
                or first.active_weapon_set != neutral.active_weapon_set or int(first.stats.current_rage) != stacks):
            raise ValueError(first.error or "Invalid snapshot")
        return RageCurve(gd, gem, supports, first, probe)

    off = curve(False)
    if not off.schedule or off.schedule.kind != "shatter":
        return None
    wall, slam = [next(g for g in off.ev.group_witnesses if g.index == idx) for idx in off.schedule.indices]
    if not delayed_contact:
        from dataclasses import replace
        # A mobile target can leave all the ground effects. Suppress both
        # delayed damage and the recovery opportunities those hits provide.
        slam = replace(slam, detonation_limit=0)
    has_break = wall.armour_break_per_hit > 0 or slam.armour_break_per_hit > 0
    on = curve(True) if has_break else off
    curses = [g for g in off.ev.group_witnesses if g.is_curse and not g.is_reservation]
    if len(curses) > 1:
        raise ValueError("Multiple manual refresh schedules not supported")
    curse = next(iter(curses), None)
    extras = [g for g in off.ev.group_witnesses if g.index in off.paid.shatter_extras]

    def replay(extras):
        records, dam = [], []
        for seed in range(trials):
            trace = simulate_payments(off.ev.stats, wall, slam, off.paid.utility_overhead_frac,
                                      seconds=seconds, active_window=active_window, gap=gap, seed=seed, curse=curse,
                                      extras=extras)
            if trace["blocked"]:
                raise UnaffordableAction("An action exceeds the unreserved pool")
            price = price_armour(on, off, events=trace["events"], gaps=trace["gaps"],
                                 seconds=seconds, trials=1, seed=11683+seed, overlap_hits=overlap_hits,
                                 by_warcry=trace["extra_triggers"])
            if not price:
                raise ValueError("Missing linked action pricing")
            records.append(trace)
            dam.append(price)
        return records, dam

    records, dam = replay(())
    if extras:
        # The main trigger alone can still pay more, a warcry takes Mana and strikes no broken Armour.
        turns = replay(extras)
        if mean(x.dps for x in turns[1]) > mean(x.dps for x in dam):
            records, dam = turns
        else:
            extras = []
    d = {k: mean(v for x in dam if (v := getattr(x, k)) is not None)
         for k in vars(dam[0]) if any(getattr(x, k) is not None for x in dam)}
    wall_cost, slam_cost, curse_cost = (action_costs(off.ev.stats, g) for g in (wall, slam, curse))
    for k in ("spent", "waiting", "ending_pool", "regenerated", "leeched", "instant", "leech_time",
              "mana_waiting", "life_budget", "life_capacity", "life_spent", "life_regenerated",
              "life_leeched", "life_instant", "life_minimum", "life_ending_pool", "life_waiting"):
        d[k] = mean(x[k] for x in records)
    d.update(cycles=mean(len(x["events"]) for x in records), seconds=seconds, samples=trials,
             wall_cost=wall_cost[0], slam_cost=slam_cost[0], partner=slam.gem_name,
             wall_life_cost=wall_cost[1], slam_life_cost=slam_cost[1], curse_life_cost=curse_cost[1],
             stalled_fraction=mean(x["stalled"] for x in records),
             overhead=off.paid.utility_overhead_frac, recovery_rage=stacks,
             overlap_hits=off.paid.shatter_overlap if overlap_hits is None else overlap_hits,
             curse_cost=curse_cost[0], curse=curse.gem_name if curse else "",
             refreshes=mean(len(x["refreshes"]) for x in records), has_break=has_break,
             wall_rage_cost=wall.rage_cost, slam_rage_cost=slam.rage_cost)
    if extras:
        d["extra_triggers"] = {g.gem_name: mean(list(x["extra_triggers"].values()).count(g.index) for x in records)
                               for g in extras}
    if records[0]["trigger_times"]:
        d.update(trigger_kind=records[0]["trigger_times"]["trigger_kind"],
                 placements=mean(len(x["trigger_times"]["placements"]) for x in records))
    return d


def choose_rotation(worker, gd, spec, *, level, trials=16, depth=2):
    """Test manual refresh, then challenge costly links in a two-action setup.

    Use an optimistic refresh control, a cheaper curse with no extra supports,
    and no manual curse. Retain the cheaper action only when the paid sequence
    improves and the same main and partner remain legal.
    """
    from copy import deepcopy
    from .loadout_search import UNMODELED
    from .progression_skills import _fits, _legal, _skill_group
    from .rotation_optimizer import evaluate_paid_boss_cycle

    tests = []
    best = None
    original = deepcopy(spec)
    cfg = original["config"]
    for key in ("conditionLeeching", "conditionLeechingLife", "conditionLeechingMana",
                "conditionLeechingEnergyShield", "conditionEnemyArmourBroken", "conditionEnemySunderedArmour"):
        cfg.pop(key, None)
    ev = worker.evaluate_spec(original)
    if not ev.ok:
        raise ValueError(ev.error)
    gem = gd.find_gem(original["skills"][0]["gems"][0]["name"])
    def paid(candidate, ev):
        links = [gd.find_gem(g["name"]) for g in candidate["skills"][0]["gems"][1:]]
        return evaluate_paid_boss_cycle(gem, links, ev.stats, ev.group_witnesses, gd)
    p = paid(original, ev)
    if not p.shatter_group_index:
        return original, None, tests
    partner = next(w.gem_name for w in ev.group_witnesses if w.index == p.shatter_group_index)
    def trial(candidate, label):
        nonlocal best
        ev = worker.evaluate_spec(dict(candidate, includeExports=False))
        if not _legal(ev) or ev.main_skill_name != gem.name or ev.stats.disabled_item_slots:
            return
        try:
            result = replay_rotation(worker, gd, candidate, trials=trials)
        except ValueError as exc:
            tests.append(dict(label=label, rejected=str(exc)))
            return
        if not result or result["partner"] != partner:
            return
        tests.append(dict(label=label, **result))
        if not best or result["dps"] > best[1]["dps"] * 1.005:
            best = candidate, result

    trial(original, "Original")
    groups = original["skills"]
    curses = [i for i, g in enumerate(groups) if "curse" in gd.find_gem(g["gems"][0]["name"]).tags]
    if len(curses) == 1:
        idx = curses[0]
        no_curse = deepcopy(original)
        del no_curse["skills"][idx]
        for k in ("conditionCursedEnemyRecently", "conditionEnemyCursed"):
            no_curse["config"].pop(k, None)
        trial(no_curse, "No manual curse")
        if len(groups[idx]["gems"]) > 1:
            simple = deepcopy(original)
            simple["skills"][idx]["gems"] = simple["skills"][idx]["gems"][:1]
            trial(simple, "Unlinked curse")
        for c in sorted(gd.active_gems, key=lambda x: (x.unlock_level, x.name)):
            if (c.name == groups[idx]["gems"][0]["name"] or "curse" not in c.tags or c.tier < 1
                    or c.unlock_level > level or c.from_item or c.is_support or c.spirit_cost
                    or any(k in c.tags for k in ("meta", "trigger", "mark"))):
                continue
            alternate = deepcopy(original)
            alternate["skills"][idx] = _skill_group(c, level, f"Curse ({c.name})")
            trial(alternate, c.name)
    if not best:
        raise ValueError("No verifiable paired rotation")
    for pos in (partner, gem.name):
        base, cost = best
        idx = next(i for i, group in enumerate(base["skills"]) if group["gems"][0]["name"] == pos)
        links = base["skills"][idx]["gems"]
        skill = gd.find_gem(pos)
        # Compare removals directly. The most expensive low-value sockets
        # can then be reassigned to compatible unconditional alternatives.
        for j in range(1, len(links)):
            fewer = deepcopy(base)
            del fewer["skills"][idx]["gems"][j]
            trial(fewer, f"{pos} without {links[j]['name']}")
        ranked = []
        if depth:
            worker.evaluate_spec(dict(base, includeExports=False))
            options = gd.get_compatible_supports(skill, max_level=level, limit=14, allow_lineage=False)
            options += [s for s in gd.support_gems if "cost" in s.description.lower()
                        and "less" in s.description.lower() and "cost" in s.name.lower()]
            for j in range(1, len(links)):
                kept = [gd.find_gem(x["name"]) for k, x in enumerate(links[1:], 1) if k != j]
                for sup in options:
                    if (sup.name == links[j]["name"] or sup.is_lineage or "conditional" in sup.tags
                            or UNMODELED.search(sup.description) or not _fits(gd, skill, sup, kept, level)):
                        continue
                    changed = deepcopy(base)
                    changed["skills"][idx]["gems"][j] = dict(name=sup.name, id=sup.id, level=1, quality=0)
                    probe = worker.evaluate_skills_fast(changed["skills"], config=changed["config"], include_group_witness=True)
                    if not _legal(probe) or probe.stats.life_cost > 0 or probe.main_skill_name != gem.name:
                        continue
                    q = paid(changed, probe)
                    if not q.shatter_group_index:
                        continue
                    changed_partner = next(w for w in probe.group_witnesses if w.index == q.shatter_group_index)
                    if changed_partner.gem_name != partner or changed_partner.life_cost > 0:
                        continue
                    ranked.append((q.realized_paid_dps, changed, f"{pos} {links[j]['name']} to {sup.name}"))
        for _, changed, label in sorted(ranked, key=lambda x: -x[0])[:depth]:
            trial(changed, label)
    candidate, result = best
    candidate["config"]["multiplierRage"] = int(result["mean_rage"])
    return candidate, result, tests


def _encounter_stats(stats, payment):
    """Project the measured attack stream into the encounter's active-time rates.

    Charge life against the same health pool as incoming damage. The encounter
    handles passive regeneration, so only hit recovery enters the leech field.
    For life spenders this is capped at recovery actually accepted in replay.
    """
    from dataclasses import replace

    seconds = payment["seconds"]
    rate = payment["cycles"] / seconds
    life_rate = payment["life_spent"] / seconds
    life_changes = {}
    if life_rate > 0:
        # Pack and rare simulations pay an upfront cost and deduct it from
        # subsequent drain. Bound the opening charge at the encounter's
        # minimum 0.2 uses/s so the per-use fallback never inflates the rate.
        upfront = payment["wall_life_cost"] + payment["slam_life_cost"] + payment["curse_life_cost"]
        life_changes.update(life=min(stats.life, payment["life_capacity"]),
                            life_cost=min(upfront, life_rate / max(.2, rate)),
                            life_per_second_cost=life_rate, average_burst_hits=1.)
    return replace(stats, effective_dps=payment["dps"], speed=rate,
                   mana_per_second_cost=0., mana_cost=0., mana_leech_rate=0., mana_on_hit_rate=0.,
                   life_leech_rate=payment["life_budget"] / seconds, life_on_hit_rate=0.,
                   skill_flags=dict(stats.skill_flags, paid_contact_cycle=True), **life_changes)


def scored_evaluation(ev, report, share, before=None):
    """The evaluation and share of its damage that `score_evaluation` has to rate for a verified build.

    The duty cycle alone leaves out Mana waits, missed shatters and Rage, so the score would rate damage that the
    build does not deal and that its own fights do not use. An edited loadout that was not priced again keeps the paid
    share it had: pass the stats that `report` belongs to as `before`.
    """
    from dataclasses import replace

    price, paid = report.rage_price or {}, float(report.witnessed_effective_dps or 0.)
    if not report.valid or paid <= 0:
        return ev, share
    if before is not None:
        paid *= ev.stats.effective_dps / max(1., before.effective_dps)
    if report.charge_payment:
        from .charge_cycle import encounter_stats
        return replace(ev, stats=encounter_stats(ev.stats, report.charge_payment, paid)), 1.
    if price.get("payment"):
        return replace(ev, stats=_encounter_stats(ev.stats, dict(price["payment"], dps=paid))), 1.
    cycle = getattr(report, "freeze_duty_cycle", None)
    if getattr(cycle, "oil_burn_dps", 0.) > 0:
        from .oil_rotation import oil_boss_stats
        ev = replace(ev, stats=oil_boss_stats(ev.stats, cycle))
    if price:
        return replace(ev, stats=replace(ev.stats, effective_dps=ev.stats.effective_dps * price["factor"])), share
    return ev, share


def benchmark_rotation(worker, gd, spec, *, playstyle="hardcore", runs=1000, seed=3700022,
                       overlap_hits=None):
    """Cold-start solo sustain, phased contact sensitivity and matched encounter suites."""
    from dataclasses import asdict, replace
    from .sim import simulate_build_suite

    payment = replay_rotation(worker, gd, spec, trials=256, overlap_hits=overlap_hits)
    if not payment or payment["cycles"] <= 0:
        raise ValueError("A payable paired action is required")
    phased = replay_rotation(worker, gd, spec, trials=128, seconds=180, active_window=10, gap=6,
                             overlap_hits=overlap_hits)
    snapshot = worker.evaluate_spec(spec)
    if not snapshot.ok:
        raise ValueError(snapshot.error)
    gem = gd.find_gem(spec["skills"][0]["gems"][0]["name"])
    # The simulation treats this as a single-target damage stream, including
    # during packs. No extra targets, on-kill resources or permanent debuffs
    # are credited to the replay. Movement is charged by the encounter.
    stats = _encounter_stats(snapshot.stats, payment)
    suite = simulate_build_suite(replace(snapshot, stats=stats), main_gem=gem,
                                 boss_runs=runs, map_runs=runs, seed=seed, playstyle=playstyle,
                                 tier_name="endgame", rare_stats=stats, stop_on_death=False)
    if suite.t15_map.runs != runs or suite.pinnacle_boss.runs != runs:
        raise RuntimeError("The simulation returned a partial encounter suite")
    return dict(payment=payment, phased=phased, seed=seed, suite=asdict(suite))
