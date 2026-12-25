"""Price rotations with native PoB damage sampled on both sides of Rage costs.

A PoB share code holds one integer. Its value describes a representative use.
The damage estimate instead weights native results by pre-use Rage for each
action, keeping its own share of the paid rotation and its own threshold.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from math import floor

from .rage import RageResult, simulate_rage
from .rage_actions import RageSchedule, rage_schedule
from .rotation_optimizer import evaluate_paid_boss_cycle, SUSTAINED_BOSS_HORIZON_SECONDS


def has_rage(stats, groups=()):
    if stats is None:
        return False
    return (any(getattr(stats, k, 0) > 0 for k in (
        "current_rage", "minimum_rage", "rage_regen", "rage_on_hit", "rage_on_ignite",
    )) or any(getattr(w, "rage_on_hit", 0) or getattr(w, "rage_on_ignite", 0)
              for w in groups or ()))


def snapshot_stacks(gem, stats, groups=(), gd=None, *, one_button=False, supports=(), weapon_set=0):
    """Cheap representative config for search. Never infer supply from a flag alone."""
    if not has_rage(stats, groups):
        return 0
    if weapon_set and groups:
        groups = [w for w in groups if w.weapon_set in (0, weapon_set)
                  or (w.counts_as_consuming_parried and w.frenzy_on_parried_consumption)]
    paid = None
    if groups and gd is not None:
        paid = evaluate_paid_boss_cycle(gem, supports, stats, groups, gd, one_button=one_button)
    schedule = rage_schedule(gem, stats, groups or (), gd, paid=paid, one_button=one_button)
    if not schedule:
        return int(stats.minimum_rage)
    result = simulate_rage(schedule.rules, schedule.actions, seconds=SUSTAINED_BOSS_HORIZON_SECONDS,
                           trials=16 if groups else 4)
    return floor(result.mean + 1e-8)


def _samples(schedule, trace, exact=False, *, delayed=False):
    """Split at each enabled spend threshold and at maximum Rage.

    Interpolate within each contiguous band. Avoid inventing fractional
    eligibility, especially if the mean is close to an activation threshold.
    """
    cap = int(schedule.rules.maximum)
    cuts = {int(schedule.rules.minimum), cap, cap + 1}
    for action in schedule.actions:
        if action.cost:
            cuts.add(min(cap, int(action.cost + schedule.rules.minimum)))
    cuts = range(int(schedule.rules.minimum), cap+2) if exact else sorted(cuts)
    for i, (usage, weight) in enumerate(zip(trace.actions, schedule.weights)):
        if not weight:
            continue
        probabilities = usage.detonation_probabilities if delayed else usage.probabilities
        if not probabilities:
            continue
        for lo, upper in zip(cuts, cuts[1:]):
            hi = upper - 1
            buckets = [(n, p) for n, p in probabilities if lo <= n <= hi]
            if not buckets:
                continue
            mass = sum(p for _, p in buckets)
            if lo == hi:
                yield i, lo, mass
            else:
                high = sum((n-lo) * p for n, p in buckets) / (hi-lo)
                if mass - high > 1e-10:
                    yield i, lo, mass-high
                if high > 1e-10:
                    yield i, hi, high


@dataclass
class RagePrice:
    factor: float
    dps: float
    trace: RageResult
    schedule: RageSchedule

    def summary(self):
        return dict(kind=self.schedule.kind, mean=round(self.trace.mean, 3),
                    gain=round(self.trace.gain_per_second, 3),
                    spent=round(self.trace.spend_per_second, 3),
                    decay=round(self.trace.loss_per_second, 3),
                    factor=round(self.factor, 6), dps=round(self.dps, 2),
                    bonus_by_group={str(k): round(self.uptime(k), 4) for k, a in
                                    zip(self.schedule.indices, self.schedule.actions) if a.cost})

    def uptime(self, index):
        uses = [u for k, a, u in zip(self.schedule.indices, self.schedule.actions, self.trace.actions)
                if k == index and a.cost]
        return sum(u.eligible * u.uses for u in uses) / max(1e-12, sum(u.uses for u in uses))


class RageCurve:
    """One native snapshot plus a reusable callback changing only multiplierRage."""

    def __init__(self, gd, gem, supports, ev, probe, *, one_button=False, pack=False, main_index=1):
        self.gd, self.gem, self.supports = gd, gem, supports
        self.ev, self.probe = ev, probe
        self.one_button, self.pack = one_button, pack
        self.paid = self._paid(ev)
        self.schedule = rage_schedule(gem, ev.stats, ev.group_witnesses, gd, paid=self.paid,
                                      one_button=one_button, pack=pack, main_index=main_index,
                                      weapon_set=ev.active_weapon_set)
        self.points = {int(ev.stats.current_rage): (ev, self.paid)}

    def _paid(self, ev):
        if not self.pack:
            return evaluate_paid_boss_cycle(self.gem, self.supports, ev.stats, ev.group_witnesses,
                                            self.gd, one_button=self.one_button)

    def point(self, n):
        if n not in self.points:
            ev = self.probe(n)
            if (not ev.ok or ev.main_skill_name != self.ev.main_skill_name
                    or ev.active_weapon_set != self.ev.active_weapon_set
                    or int(ev.stats.current_rage) != n):
                raise ValueError(f"Unverified PoB Rage sample at {n} stacks")
            self.points[n] = ev, self._paid(ev)
        return self.points[n]

    def _contribution(self, index, n):
        ev, paid = self.point(n)
        if self.pack:
            return ev.stats.effective_dps * self.schedule.weights[index]
        # The paid wall and slam already include their overlapping hits and
        # action times. Each part can benefit on a different set of uses.
        if self.paid.shatter_group_index:
            share = rage_schedule(self.gem, ev.stats, ev.group_witnesses, self.gd, paid=paid,
                                  one_button=self.one_button, weapon_set=ev.active_weapon_set)
            if not share or set(share.indices) != set(self.schedule.indices):
                raise ValueError("Rage probe changed the paid rotation")
            key = self.schedule.indices[index]
            fraction = sum(w for k, w in zip(share.indices, share.weights) if k == key)
            direct = paid.realized_paid_dps * fraction
            if key == paid.shatter_group_index:
                # Replace steady-state patch occupancy with actual arrivals.
                direct -= paid.shatter_delayed_dps * paid.shatter_delayed_fraction
            return direct / self.schedule.indices.count(key)
        return paid.realized_paid_dps * self.schedule.weights[index]

    def price(self, *, exact=False, **timing):
        schedule = self.schedule
        if schedule is None:
            return None
        timing.setdefault("seconds", SUSTAINED_BOSS_HORIZON_SECONDS)
        trace = simulate_rage(schedule.rules, schedule.actions, **timing)
        reference = self.ev.stats.effective_dps if self.pack else self.paid.realized_paid_dps
        if reference <= 0:
            return None
        # Repeated actions share the same native samples. Normalize any
        # unobserved positions at the end of a short measurement window.
        weights = sum(w for w, u in zip(schedule.weights, trace.actions) if u.uses)
        if weights <= 0:
            return None
        # Stepwise life payments and speed change at each whole five stacks.
        if self.ev.stats.life_loss_percent_per_five_rage:
            exact = True
        dps = sum(self._contribution(i, n) * p for i, n, p in _samples(schedule, trace, exact)) / weights
        if self.paid and self.paid.shatter_delayed_hit:
            # A later impact inherits the funding of its originating attack,
            # including launches in the warm-up. Never apply wall overlap here.
            dps += sum(self.point(n)[1].shatter_delayed_dps * p
                       for i, n, p in _samples(schedule, trace, exact, delayed=True)
                       if schedule.indices[i] == self.paid.shatter_group_index)
        return RagePrice(dps / reference, dps, trace, schedule)


@dataclass
class ContactPrice:
    """One integrated cost and damage correction, relative to the nominal paid pair."""
    factor: float
    dps: float
    payment: dict
    partner: int
    rejection: str = ""

    def summary(self):
        if self.rejection:
            return dict(kind="shatter", dps=0., factor=0., mean=0., rejection=self.rejection)
        p = self.payment
        return dict(kind="shatter", mean=p["mean_rage"], factor=self.factor, dps=self.dps,
                    bonus_by_group={"1": p["wall_funded"], str(self.partner): p["impact_funded"]},
                    payment=p)


def price_spec(worker, gd, gem, supports, spec, ev, *, one_button=False, pack=False, restore=False, loaded=False):
    """Use the event clock for linked detonations, even when neither action spends Rage."""
    if (ev.ok and not pack and not one_button and getattr(ev.stats, "wall_limit", 0)
            and spec.get("skills") and int(spec.get("mainSocketGroup", 1)) == 1):
        paid = evaluate_paid_boss_cycle(gem, supports, ev.stats, ev.group_witnesses, gd)
        if paid.shatter_group_index:
            from .rotation_payments import replay_rotation
            try:
                result = replay_rotation(
                    worker, gd, spec, trials=16,
                    loaded=bool(loaded and hasattr(worker, "evaluate_skills_fast")),
                )
                if not result or not result["cycles"] or result["stalled_fraction"]:
                    raise ValueError("No sustainable payment sequence")
            except ValueError as exc:
                return ContactPrice(0., 0., {}, paid.shatter_group_index, str(exc))
            finally:
                if restore:
                    worker.evaluate_spec(spec)
            if result is not None and paid.realized_paid_dps > 0:
                return ContactPrice(result["dps"] / paid.realized_paid_dps, result["dps"],
                                    result, paid.shatter_group_index)
    if not ev.ok or not has_rage(ev.stats, ev.group_witnesses):
        return None

    primed = bool(loaded)

    def probe(n):
        nonlocal primed
        cfg_n = dict(spec.get("config") or {}, multiplierRage=n)
        if primed and hasattr(worker, "evaluate_skills_fast") and spec.get("skills"):
            return worker.evaluate_skills_fast(
                spec["skills"],
                int(spec.get("mainSocketGroup", 1)),
                config=cfg_n,
                include_group_witness=not pack,
                include_exports=False,
            )
        primed = True
        return worker.evaluate_spec(dict(spec, includeGroupWitness=not pack, includeExports=False,
                                         config=cfg_n))

    curve = RageCurve(gd, gem, supports, ev, probe, one_button=one_button, pack=pack,
                      main_index=int(spec.get("mainSocketGroup", 1)))
    try:
        return curve.price(**({"active_window": 1, "gap": 1} if pack else {}))
    finally:
        if restore and len(curve.points) > 1:
            worker.evaluate_spec(spec)


def paid_spec(worker, gd, gem, supports, spec, ev, *, one_button=False):
    paid = evaluate_paid_boss_cycle(gem, supports, ev.stats, ev.group_witnesses, gd, one_button=one_button)
    result = price_spec(worker, gd, gem, supports, spec, ev, one_button=one_button, restore=True)
    return replace(paid, realized_paid_dps=result.dps) if result else paid


def alternative_support(worker, gd, gem, supports, spec, tier, report, locked, **rescore_options):
    """Challenge a spending support while preserving the other socket choices."""
    from copy import deepcopy
    from .data_extractor import support_family_keys
    from .rotation_optimizer import rescore_main_supports_for_witnessed_state

    chosen = next((i for i, s in enumerate(supports) if s.name not in locked
                   and gd.gem_has_skill_type(s, "ConsumesRage")), None)
    if chosen is None:
        return None
    probe = deepcopy(spec)
    probe["config"] = dict(report.witnessed_config, multiplierRage=0)
    ranked = rescore_main_supports_for_witnessed_state(
        worker, gd, probe, gem, supports, tier, offense_profile=spec.get("offenseProfile", ""),
        can_freeze_pinnacle=report.freeze_duty_cycle.can_freeze_pinnacle, **rescore_options,
    )
    kept = [s for i, s in enumerate(supports) if i != chosen]
    families = {k for s in kept for k in support_family_keys(s)}
    for candidate in ranked:
        if (gd.gem_has_skill_type(candidate, "ConsumesRage") or candidate in kept
                or families.intersection(support_family_keys(candidate))
                # The list fits the budget as a whole, so it says nothing about a paid support outside it.
                or candidate.is_lineage and any(s.is_lineage and s not in ranked for s in kept)):
            continue
        link = next((g for g in probe["skills"][0]["gems"][1:]
                     if g.get("name") == supports[chosen].name), None)
        if link is None:
            return None
        link.update(name=candidate.name, id=candidate.id)
        return probe, [*supports[:chosen], candidate, *supports[chosen+1:]]
    return None
