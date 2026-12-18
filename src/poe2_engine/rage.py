"""Event-based Rage accounting for a repeating rotation.

The public Rage description (https://poe2db.tw/us/Rage) limits gaining hits,
not the number of enemies hit. Non-hit gains bypass that timer. Continuous
regeneration prevents inherent loss (https://mobalytics.gg/poe-2/guides/rage).
The caller supplies actual actions and each individual source of Rage.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import math
import random
from statistics import median
from typing import Iterable


_EPS = 1e-9


def _check(*values: float) -> None:
    if not all(math.isfinite(x) and x >= 0 for x in values):
        raise ValueError("Rage parameters must be finite and nonnegative")


@dataclass(frozen=True, slots=True)
class RageRules:
    """Rates per second, times in seconds. Zero loss disables inherent decay."""

    maximum: float = 30
    regen: float = 0
    delay: float = 4
    loss: float = 5
    hit_interval: float = 0.5
    minimum: float = 0

    def __post_init__(self):
        _check(self.maximum, self.regen, self.delay, self.loss, self.hit_interval, self.minimum)
        if self.minimum > self.maximum:
            raise ValueError("Minimum Rage exceeds maximum")


@dataclass(frozen=True, slots=True)
class RageHit:
    """Seconds from use, summed gain on a hit, hit probability and conditional Ignite."""

    offset: float
    gain: float
    chance: float = 1
    ignite_gain: float = 0
    ignite_chance: float = 0
    patch_limit: int = 0
    patch_group: int = 0
    fill_chance: float = 0

    def __post_init__(self):
        _check(self.offset, self.gain, self.chance, self.ignite_gain, self.ignite_chance,
               self.patch_limit, self.patch_group)
        _check(self.fill_chance)
        if max(self.chance, self.ignite_chance, self.fill_chance) > 1:
            raise ValueError("Hit probabilities must be in [0, 1]")


@dataclass(frozen=True, slots=True)
class RageAction:
    """One use. A bonus can spend Rage once, before any gain from this use.

    A hit may land after the next use. At identical times, contacts resolve
    in tuple order and earlier actions' contacts precede later actions.
    'gain' is a non-hit grant at use time, e.g. a supported warcry.
    """

    duration: float
    cost: float = 0
    skip_chance: float = 0
    hits: tuple[RageHit, ...] = ()
    gain: float = 0

    def __post_init__(self):
        _check(self.duration, self.cost, self.skip_chance, self.gain)
        if self.duration <= _EPS or self.skip_chance > 1:
            raise ValueError("Expected positive duration and skip probability in [0, 1]")
        object.__setattr__(self, "hits", tuple(self.hits))


@dataclass(frozen=True, slots=True)
class RageUsage:
    """Pre-use Rage and optional payment statistics for one position in the cycle."""

    probabilities: tuple[tuple[int, float], ...]
    mean: float
    uses: float  # Per trial within the measurement window.
    eligible: float  # Fraction of uses where the bonus applies, including skips.
    spent: float  # Total Rage per trial.
    skipped: float  # Number of eligible uses per trial with payment waived.
    # Pre-use balances for patches erupting during the measured contact window.
    # Normalized per use so missing contacts directly reduce the damage estimate.
    detonation_probabilities: tuple[tuple[int, float], ...] = ()

    @property
    def distribution(self) -> dict[int, float]:
        """Probability of each whole pre-use stack count for native pricing."""
        return dict(self.probabilities)


@dataclass(frozen=True, slots=True)
class RageResult:
    actions: tuple[RageUsage, ...]
    seconds: float
    active_seconds: float
    mean: float  # Mean Rage at action starts before spending.
    cap_fraction: float
    start: float
    end: float
    gain_per_second: float  # Gross generation, including overflow.
    overflow_per_second: float
    spend_per_second: float
    loss_per_second: float
    hit_rate: float  # Successful Rage-granting hits per elapsed second.
    time_to_ten: float | None
    time_to_cap: float | None
    reached_ten: float
    reached_cap: float


def simulate_rage(
    rules: RageRules,
    actions: Iterable[RageAction],
    *,
    seconds: float = 30,
    warmup: float = 0,
    initial: float = 0,
    trials: int = 16,
    seed: int = 92173,
    active_window: float = 0,
    gap: float = 0,
    damage_times: Iterable[float] = (),
) -> RageResult:
    """Simulate from time zero and measure for 'seconds' after 'warmup'.

    Times to ten and to cap are medians from zero across trials that reach
    the threshold, including warmup. 'damage_times' are absolute timestamps
    when damage taken resets decay. Each gap starts after the cycle crossing
    active_window. During gaps regeneration and decay continue, the enemy is
    unreachable, and no new actions start. Rates include all elapsed time.
    """
    actions = tuple(actions)
    damage_times = tuple(damage_times)
    _check(seconds, warmup, initial, active_window, gap, *damage_times)
    if seconds <= _EPS or trials < 1 or not actions or (gap > 0 and not active_window):
        raise ValueError("Need actions, a positive horizon, trials and an active window for gaps")
    # Deterministic schedules only need one pass.
    if not any(0 < a.skip_chance < 1 or any(
        0 < h.chance < 1 or (h.gain and 0 < h.fill_chance < 1)
        or (h.ignite_gain and 0 < h.ignite_chance < 1) for h in a.hits
    ) for a in actions):
        trials = 1
    return _simulate(rules, actions, seconds, warmup, initial, trials, seed, active_window, gap, damage_times)


def _schedule(actions, seconds, warmup, active_window, gap, damage_times):
    stop = warmup + seconds
    events = []
    events.extend((t, "damage", None) for t in damage_times if t <= stop)
    gaps = []
    patches = {}
    launches = []
    t = active_start = 0.0
    started = False
    while t < stop - _EPS:
        for i, action in enumerate(actions):
            if t >= stop - _EPS:
                break
            # A prior action landing exactly at the warmup boundary funds the
            # opening balance. Counting it here and at stop biases steady rates.
            if not started and t >= warmup - _EPS:
                events.append((warmup, "begin", None))
                started = True
            events.append((t, "use", i))
            for hit in action.hits:
                if hit.patch_limit:
                    # Check capacity when the attack lands. Natural expiry also
                    # frees slots during boss downtime, even on a missed eruption.
                    slots = patches.setdefault(hit.patch_group, [])
                    slots[:] = [expiry for expiry in slots if expiry > t + action.duration + _EPS]
                    if len(slots) >= hit.patch_limit:
                        continue
                    slots.append(t + hit.offset)
                    if warmup + _EPS < t + hit.offset <= stop + _EPS:
                        launches.append((t, i, t + hit.offset))
                if hit.chance and (hit.gain or hit.ignite_gain) and t + hit.offset <= stop + _EPS:
                    events.append((min(stop, t + hit.offset), "hit", hit))
            t += action.duration
        if gap and t < stop and t - active_start >= active_window - _EPS:
            gaps.append((t, t + gap))
            t += gap
            active_start = t
    if not started:
        events.append((warmup, "begin", None))
    events.append((stop, "end", None))
    # Keep prior actions' hits ahead of the next payment on the same tick.
    # The window boundaries split passive recovery at the exact measurement times.
    events.sort(key=lambda e: round(e[0], 9))
    if gaps:
        events = [e for e in events if e[1] != "hit" or not any(
            start + _EPS < e[0] < end - _EPS for start, end in gaps
        )]
    inactive = sum(max(0, min(stop, end) - max(warmup, start)) for start, end in gaps)
    landing = {(t, i) for t, i, arrival in launches
               if not any(start + _EPS < arrival < end - _EPS for start, end in gaps)}
    return events, max(0, seconds - inactive), landing


@lru_cache(maxsize=512)
def _simulate(rules, actions, seconds, warmup, initial, trials, seed, active_window, gap, damage_times):
    events, active_seconds, landing = _schedule(actions, seconds, warmup, active_window, gap, damage_times)
    roll = random.Random(seed).random
    cap, floor = rules.maximum, rules.minimum
    regen = rules.regen
    loss = rules.loss if not regen else 0
    hist = [{} for _ in actions]
    detonations = [{} for _ in actions]
    sums = [0.0] * len(actions)
    eligible = [0] * len(actions)
    skips = [0] * len(actions)
    spent = [0.0] * len(actions)
    gains = wasted = losses = initial_sum = final_sum = 0.0
    hits = full = 0
    first_ten, first_cap = [], []
    for _ in range(trials):
        value = min(cap, max(floor, initial))
        ten = 0.0 if value >= 10 else None
        maximum = 0.0 if value >= cap else None
        now = 0.0
        can_hit = 0.0
        decay_start = rules.delay
        recording = False
        for t, kind, event in events:
            if t > now:
                if regen:
                    gross = regen * (t - now)
                    if value + gross >= 10 - _EPS and ten is None and cap >= 10:
                        ten = now + (10 - value) / regen
                    if value + gross >= cap - _EPS and maximum is None:
                        maximum = now + (cap - value) / regen
                    if recording:
                        gains += gross
                        wasted += max(0, value + gross - cap)
                    value = min(cap, value + gross)
                elif loss and t > decay_start and value > floor:
                    ticks = int((t - decay_start) * loss + _EPS) - int(max(0, now - decay_start) * loss + _EPS)
                    lost = min(value - floor, ticks)
                    if recording:
                        losses += lost
                    value -= lost
                now = t
            if kind == "begin":
                recording = True
                initial_sum += value
                continue
            if kind == "end":
                continue
            if kind == "damage":
                decay_start = t + rules.delay
                continue
            if kind == "use":
                i = event
                a = actions[i]
                if landing and (t, i) in landing:
                    stack = int(value + _EPS)
                    detonations[i][stack] = detonations[i].get(stack, 0) + 1
                if recording:
                    stack = int(value + _EPS)
                    hist[i][stack] = hist[i].get(stack, 0) + 1
                    sums[i] += value
                    full += value >= cap - _EPS
                if a.cost and value - floor >= a.cost - _EPS:
                    if recording:
                        eligible[i] += 1
                    if a.skip_chance and roll() < a.skip_chance:
                        if recording:
                            skips[i] += 1
                    else:
                        value = max(floor, value - a.cost)
                        if recording:
                            spent[i] += a.cost
                grant = a.gain
            else:
                hit = event
                if t + _EPS < can_hit or (hit.chance < 1 and roll() >= hit.chance):
                    continue
                grant = hit.gain
                if grant and hit.fill_chance and roll() < hit.fill_chance:
                    grant = max(grant, cap - value)
                if hit.ignite_gain and roll() < hit.ignite_chance:
                    grant += hit.ignite_gain
                if grant:
                    can_hit = t + rules.hit_interval
                    if recording:
                        hits += 1
            if grant:
                if recording:
                    gains += grant
                    wasted += max(0, value + grant - cap)
                value = min(cap, value + grant)
                decay_start = t + rules.delay
                if ten is None and value >= 10 - _EPS:
                    ten = t
                if maximum is None and value >= cap - _EPS:
                    maximum = t
        final_sum += value
        if ten is not None:
            first_ten.append(ten)
        if maximum is not None:
            first_cap.append(maximum)

    counts = [sum(buckets.values()) for buckets in hist]
    usage = tuple(RageUsage(
        tuple((r, n / count) for r, n in sorted(hist[i].items())),
        sums[i] / max(1, count), count / trials, eligible[i] / max(1, count),
        spent[i] / trials, skips[i] / trials,
        tuple((r, n / count) for r, n in sorted(detonations[i].items())) if count else (),
    ) for i, count in enumerate(counts))
    duration = seconds * trials
    uses = max(1, sum(counts))
    return RageResult(
        usage, seconds, active_seconds, sum(sums) / uses, full / uses,
        initial_sum / trials, final_sum / trials, gains / duration, wasted / duration,
        sum(spent) / duration, losses / duration, hits / duration,
        median(first_ten) if first_ten else None, median(first_cap) if first_cap else None,
        len(first_ten) / trials, len(first_cap) / trials,
    )
