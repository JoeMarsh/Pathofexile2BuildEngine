"""Time Armour Break on landed hits, separate from the armour used by PoB.

The hit crossing zero enables subsequent hits. A consuming hit gets the
reward once. Sundered and Riven Armour inherit the original full break's
duration, refresh it and block further break while active.
See https://poe2db.tw/us/Armour_Break and https://poe2db.tw/us/Debuffs.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from functools import lru_cache
import math
import random
from statistics import median

from .pob_runtime import GroupWitness

CONSUMED_IMMUNITY_SECONDS = 1.0  # KeywordPopups 176


@dataclass
class ArmourState:
    """One target. Advance in timestamp order. No generation during downtime."""

    base_armour: float
    amount: float = 0.0
    expiry: float = 0.0
    breaks: int = 0
    consumptions: int = 0
    first_break: float | None = None
    break_duration: float = 0.0
    protected: bool = False
    immune_until: float = 0.0

    def fully_broken(self, t: float) -> bool:
        if t >= self.expiry:
            self.amount = 0.0
            self.break_duration = 0.0
            self.protected = False
        return self.base_armour > 0 and self.amount >= self.base_armour

    def hit(self, t: float, witness: GroupWitness, rng: random.Random | None = None) -> bool:
        """Return eligibility *before* this connected hit, then apply its effects.

        Without an RNG use the native mean per landed hit. With one, sample
        the native non-critical or critical range. Accuracy is caller-owned.
        """
        full = self.fully_broken(t)
        if self.base_armour <= 0:
            return False
        if full and witness.consumes_armour_break:
            self.consumptions += 1
            self.amount = self.expiry = self.break_duration = 0.0
            self.protected = False
            self.immune_until = t + CONSUMED_IMMUNITY_SECONDS
            return True
        if full and witness.refreshes_armour_break:
            self.expiry = t + self.break_duration
            self.protected = True
        if self.protected or t < self.immune_until - 1e-8:
            return full
        limit = self.base_armour * (2 if witness.breaks_below_zero else 1)
        if self.amount >= limit or witness.armour_break_per_hit <= 0:
            return full
        gained = witness.armour_break_per_hit
        if rng and witness.armour_break_max > 0:
            if witness.armour_break_crit_max > 0 and rng.random() < witness.crit_chance / 100:
                gained = rng.uniform(witness.armour_break_crit_min, witness.armour_break_crit_max)
            else:
                gained = rng.uniform(witness.armour_break_min, witness.armour_break_max)
        if gained > 0:
            self.amount = min(limit, self.amount + gained)
            self.expiry = t + witness.armour_break_duration
            if not full and self.amount >= self.base_armour:
                self.break_duration = witness.armour_break_duration
                self.breaks += 1
                if self.first_break is None:
                    self.first_break = t
        return full


@dataclass(frozen=True)
class ArmourPrice:
    dps: float
    full_dps: float
    zero_dps: float
    first_break: float | None
    uptime: float
    wall_fraction: float
    impact_fraction: float
    delayed_fraction: float
    breaks: float
    consumptions: float
    active_seconds: float
    active_uptime: float
    active_dps: float
    mean_rage: float
    wall_mean_rage: float
    impact_mean_rage: float
    wall_funded: float
    impact_funded: float

    @property
    def factor(self):
        return self.dps / self.full_dps if self.full_dps > 0 else 1.0

    def summary(self):
        return dict(vars(self), factor=self.factor)


def _cycles(schedule, partner, end, active_window, gap):
    wall = schedule.actions[0]
    now = active = 0.0
    patches = []
    while now + schedule.cycle_seconds <= end + 1e-8:
        impact = now + schedule.cycle_seconds
        future = None
        patches = [x for x in patches if x > impact + 1e-8]
        if partner.detonation_time > 0 and len(patches) < int(partner.detonation_limit):
            future = impact + partner.detonation_time
            patches.append(future)
        yield now, now + wall.duration, impact, future
        now = impact
        if gap and impact >= active + active_window - 1e-8:
            active = now = now + gap


def _timeline(events, end):
    indexed = []
    previous = 0.0
    for launch, (wall, slam, impact, delayed) in enumerate(events):
        if not (previous <= wall + 1e-8 and wall < slam < impact):
            raise ValueError("Expected successive placement, trigger and impact times")
        previous = impact
        indexed.extend(((wall, 0, launch), (slam, 1, launch), (impact, 2, launch)))
        if delayed is not None:
            if delayed < impact:
                raise ValueError("Delayed hit precedes impact")
            indexed.append((delayed, 3, launch))
    return sorted((e for e in indexed if e[0] <= end + 1e-8), key=lambda e: round(e[0], 8))


def price_armour(curve_on, curve_off, *, seconds=60, warmup=0, trials=128,
                 active_window=0, gap=0, events=None, gaps=(), seed=92173, overlap_hits=None, by_warcry=()):
    """Price a shatter schedule using paired PoB samples differing only in armour.

    Pass explicit (placement, trigger, impact, optional eruption) timestamps for
    a resource-limited replay. Otherwise use the paid cadence. Elapsed DPS and
    fully broken / intact controls share the same contacts and pre-use Rage.
    Damage against partially broken targets uses the intact control.
    overlap_hits changes contacts only, keeping each segment's native damage.
    by_warcry numbers the walls that a further warcry set off. The partner did not strike there.
    """
    schedule = curve_on.schedule
    if not schedule or schedule.kind != "shatter":
        return None
    if seconds <= 0 or warmup < 0 or trials < 1 or gap < 0 or (gap and active_window <= 0):
        raise ValueError("Invalid armour simulation timing")
    if (not curve_off.schedule or curve_off.schedule.indices != schedule.indices
            or curve_off.ev.active_weapon_set != curve_on.ev.active_weapon_set):
        raise ValueError("Armour controls must use the same rotation")
    rules = schedule.rules
    wall, partner = (next(g for g in curve_off.ev.group_witnesses if g.index == idx)
                     for idx in schedule.indices)
    if wall.enemy_base_armour <= 0 or not any(g.armour_break_per_hit for g in (wall, partner)):
        if events is None:
            return None
        curve_on = curve_off
    overlap = curve_on.paid.shatter_overlap
    contacts = overlap if overlap_hits is None else overlap_hits
    if not 1 <= contacts < float("inf"):
        raise ValueError("Expected at least one overlapping segment")
    # Between two slams that consume the broken Armour a warcry's wall could break it for the next one.
    unproven = False
    if by_warcry and partner.consumes_armour_break:
        from .official_credit import allowed
        unproven = not allowed("armour_between_consumptions", "broken_for_payoff", actor=wall.gem_name,
                               action=partner.gem_name, source="armour_cycle")
    end = seconds + warmup
    gaps = list(gaps)
    if events is None:
        events = list(_cycles(schedule, partner, end, active_window, gap))
        if gap:
            start = 0.0
            for _, _, t, _ in events:
                if t >= start + active_window - 1e-8:
                    gaps.append((t, t + gap))
                    start = t + gap
    if any(a < 0 or b <= a or (i and a < gaps[i-1][1]) for i, (a, b) in enumerate(gaps)):
        raise ValueError("Expected chronological, disjoint downtime intervals")
    active_seconds = seconds - sum(max(0, min(b, end) - max(a, warmup)) for a, b in gaps)
    timeline = [e for e in _timeline(events, end) if e[1] < 2 or
                not any(a + 1e-8 < e[0] < b - 1e-8 for a, b in gaps)]
    # Split uptime at downtime boundaries, without adding attacks.
    timeline.extend((t, 4, -1) for a, b in gaps for t in (a, b) if t < end)
    timeline.append((end, 4, -1))
    timeline.sort(key=lambda e: round(e[0], 8))
    # Sample both sides of each funding threshold as in RageCurve.price().
    cuts = {int(rules.minimum), int(rules.maximum), int(rules.maximum) + 1}
    cuts.update(int(a.cost + rules.minimum) for a in schedule.actions if a.cost)

    @lru_cache(None)
    def point(stack, part):
        pos = min(part, 1)
        ev, _ = curve_off.point(stack)
        witness = next(g for g in ev.group_witnesses if g.index == schedule.indices[pos])
        if pos and (witness.totem_duration or witness.warcry_cast_time):
            # A remote trigger releases the wall. It is not a second player
            # attack and cannot grant player hit resources at every release.
            return replace(witness, hit_chance=0), 0., 0.

        def amount(curve):
            # Convert each probe's paid rate back to a hit before replaying
            # the supplied cadence. Mana sustain may change across probes.
            sample_ev, paid = curve.point(stack)
            groups = {g.index: g for g in sample_ev.group_witnesses}
            cycle = getattr(paid, "shatter_cycle_seconds", 0) or sum(
                1 / groups[k].speed for k in schedule.indices)
            duty = (1 - paid.utility_overhead_frac) * paid.mana_throttle_mult
            if duty <= 0:
                return 0.0
            period = cycle / duty / getattr(paid, "shatter_gain", 1.)  # the use of one wall and one partner
            if part == 2:
                return paid.shatter_delayed_dps * period
            return curve._contribution(pos, stack) * period / (overlap if part == 0 else 1)

        return witness, amount(curve_on), amount(curve_off)

    @lru_cache(None)
    def sample(stack, part):
        lo = max(c for c in cuts if c <= stack)
        hi = min(c for c in cuts if c > stack) - 1
        if stack in (lo, hi):
            return point(stack, part)
        a, on, off = point(lo, part)
        b, top_on, top_off = point(hi, part)
        f = (stack - lo) / (hi - lo)
        fields = ("armour_break_per_hit", "armour_break_min", "armour_break_max",
                  "armour_break_crit_min", "armour_break_crit_max")
        combined = replace(a, **{k: getattr(a, k) * (1-f) + getattr(b, k) * f for k in fields})
        return combined, on + (top_on-on)*f, off + (top_off-off)*f

    hits, eligible = [0]*3, [0]*3
    uses, funded, balances = [0]*2, [0]*2, [0.0]*2
    first = []
    total = always = never = full_time = active_full = consumed = breaks = 0.0
    rng = random.Random(seed)
    for _ in range(trials):
        state = ArmourState(wall.enemy_base_armour)
        now = lock = 0.0
        rage, decay = rules.minimum, rules.delay
        gap_index = 0
        stacks = {}
        for t, kind, i in timeline:
            if state.fully_broken(now):
                full_dt = max(0, min(t, state.expiry) - max(now, warmup))
                full_time += full_dt
                while gap_index < len(gaps) and now >= gaps[gap_index][1]:
                    gap_index += 1
                if gap_index == len(gaps) or now < gaps[gap_index][0]:
                    active_full += full_dt
            if rules.regen:
                rage = min(rules.maximum, rage + rules.regen * (t - now))
            elif t > decay:
                lost = (int((t-decay)*rules.loss+1e-8)
                        - int(max(0, now-decay)*rules.loss+1e-8))
                rage = max(rules.minimum, rage-lost)
            now = t
            if kind == 4:
                continue
            if kind == 1 and i in by_warcry:
                continue
            if kind < 2:
                stacks[i, kind] = int(rage + 1e-8)
                action = schedule.actions[kind]
                paid = action.cost > 0 and rage-rules.minimum >= action.cost-1e-8
                if warmup <= t < end:
                    balances[kind] += rage
                    uses[kind] += 1
                    funded[kind] += paid
                if paid and rng.random() >= action.skip_chance:
                    rage -= action.cost
                continue
            # The initiating impact can consume a pre-existing break. Each
            # released segment then checks the target before its own damage.
            parts = [2] if kind == 3 else [1] + [0]*(int(contacts) + (rng.random() < contacts % 1))
            if i in by_warcry:
                parts = parts[1:]
            for part in parts:
                g, on, off = sample(stacks[i, min(part, 1)], part)
                chance = g.hit_chance / 100
                if chance <= 0 or rng.random() >= chance:
                    continue
                measuring = t > warmup + 1e-8
                before = state.breaks, state.consumptions
                full = state.hit(t, g, rng) and not (unproven and part == 0)
                if measuring:
                    breaks += state.breaks - before[0]
                    consumed += state.consumptions - before[1]
                    hits[part] += 1
                    eligible[part] += full
                    # Native AverageDamage already includes hit chance.
                    always += on / chance
                    never += off / chance
                    total += (on if full else off) / chance
                if t + 1e-8 >= lock:
                    gain = g.rage_on_hit
                    if g.rage_on_ignite and rng.random() < g.ignite_chance / 100:
                        gain += g.rage_on_ignite
                    if gain:
                        rage = min(rules.maximum, rage+gain)
                        lock, decay = t + rules.hit_interval, t + rules.delay
        if state.first_break is not None:
            first.append(state.first_break)
    scale = 1 / (trials * seconds)
    return ArmourPrice(total*scale, always*scale, never*scale, median(first) if first else None,
                       full_time / (trials * seconds), *(n/max(k, 1) for n, k in zip(eligible, hits)),
                       breaks/trials, consumed/trials, active_seconds,
                       active_full / (trials * active_seconds) if active_seconds else 0.0,
                       total * scale * seconds / active_seconds if active_seconds else 0.0,
                       sum(balances) / max(1, sum(uses)),
                       *(n/max(k, 1) for n, k in zip(balances, uses)),
                       *(n/max(k, 1) for n, k in zip(funded, uses)))


def sustained_minion_break(gem, stats, witnesses) -> bool:
    """One persistent actor in continuous contact. No multi-minion overlap.

    Require at least 70% fully broken time per break + rebuild cycle.
    Include first spawn latency and the crossing hit in the rebuild time.
    No contribution from the player's capability flag or consuming hits.
    """
    if stats is None or not {"minion", "persistent"}.issubset(gem.tags):
        return False
    if any(getattr(w, "consumes_armour_break", False) for w in witnesses or ()):
        return False
    amount = getattr(stats, "minion_armour_break", 0)
    if amount <= 0 or stats.minion_enemy_armour <= 0 or stats.minion_hit_dps <= 0:
        return False
    rate = stats.minion_speed * min(100, stats.minion_hit_chance) / 100
    duration = stats.minion_break_duration
    if rate <= 0 or duration <= 0 or stats.spirit_unreserved < 0:
        return False
    if "duration" in gem.tags and not (stats.active_minion_limit > 0 and stats.skill_cooldown > 0):
        return False
    rebuild = stats.skill_cooldown + math.ceil(stats.minion_enemy_armour / amount) / rate
    return duration / (duration + rebuild) >= 0.70
