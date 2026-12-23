"""Single-target detonation timing for persistent slams and manual warcries.

One wall at a time. No additional totems, kill procs, charge bypasses, proxy
damage or proxy recovery are credited. The totem must live and stay in range.
Further warcries take turns with the main trigger, see `WarcryTurns`.
"""
from __future__ import annotations

import math

EPS = 1e-8


def _ticks_to_cover(seconds, period):
    return max(1, math.ceil((seconds - EPS) / period))


def partner_action_time_s(
    partner,
    *,
    move_speed_mod: float = 1.0,
    engage_dist_m: float = 4.0,
    geometry=None,
) -> float:
    """Realistic single-use action time (s) for an attack shatter/combo partner.

    Uses `ResolvedSkillGeometry.effective_action_time_s(...)` when available so
    charge/travel/leap/min-channel skills pay their real travel + recovery floor
    instead of PoB2's raw weapon/footstep rate.
    """
    raw_dt = 1.0 / max(0.08, float(getattr(partner, "speed", 0.0) or 0.75))
    geo = geometry
    if geo is None:
        gname = str(getattr(partner, "gem_name", "") or "").strip()
        if gname:
            try:
                from .skill_geometry import resolve_skill_geometry

                geo = resolve_skill_geometry(
                    gname,
                    witness=partner,
                    move_speed_mod=move_speed_mod or getattr(partner, "move_speed_mod", 1.0) or 1.0,
                )
            except Exception:
                geo = None
    if geo is None:
        return raw_dt
    ms = float(move_speed_mod or getattr(partner, "move_speed_mod", 1.0) or 1.0)
    eff_t = float(geo.effective_action_time_s(move_speed_mod=ms, engage_dist_m=engage_dist_m))
    return max(raw_dt, eff_t)


def shatter_period(wall_dt, hold, partner, kind, *, move_speed_mod=1.0, engage_dist_m=4.0, geometry=None):
    """Nominal seconds and trigger cost fraction per shatter for selection.

    The resource replay pays actual placements and handles expired durations.
    """
    if kind == "totem":
        if min(partner.totem_duration, partner.totem_placement_time, partner.totem_attack_speed) <= 0:
            return None
        period = 1 / partner.totem_attack_speed
        cycle = _ticks_to_cover(wall_dt, period) * period
        # A totem expiring exactly on a tick is not a guaranteed hit.
        count = math.floor((partner.totem_duration - EPS) / cycle)
        if count < 1 or cycle - wall_dt > hold + EPS:
            return None
        return cycle + partner.totem_placement_time / count, 1 / count
    if kind == "warcry":
        if not (0 < partner.warcry_cast_time <= hold and partner.cooldown > 0):
            return None
        return max(partner.cooldown, wall_dt + partner.warcry_cast_time), 1.
    return wall_dt + partner_action_time_s(
        partner, move_speed_mod=move_speed_mod, engage_dist_m=engage_dist_m, geometry=geometry,
    ), 1.


class WarcryTurns:
    """Warcries that set off the next wall whenever they are ready before its main trigger.

    Each has its own cooldown, cast time, cost and stored uses, which recover one after the other. A titan on film
    (https://www.youtube.com/watch?v=FMKabMYBYjA, 12.5 to 106.3 s) set off 14 of 18 walls with three of them in turn.
    Only the trigger counts. Empowered attacks, Guard and the warcry's own hit earn nothing here.
    """

    def __init__(self, cries, *, wall_cost, wall_dt, regen):
        self.wall_cost, self.wall_dt = wall_cost, wall_dt
        self.cries = [(cry, cost, tuple(max(w, w + c - r * wall_dt) for w, c, r in zip(wall_cost, cost, regen)))
                      for cry, cost in cries]
        self.full = {cry.index: 0. for cry, _ in cries}  # when all stored uses are back
        self.used = {}  # number of the wall: group index of the warcry that set it off

    def ready(self, cry):
        return self.full[cry.index] - max(0, cry.stored_uses - 1) * cry.cooldown

    def spend(self, cry, trigger):
        self.full[cry.index] = max(trigger, self.full[cry.index]) + cry.cooldown

    def next(self, now, wait, before=math.inf):
        """The warcry with the earliest impact, or None if the main trigger's comes first."""
        best = None
        for cry, cost, reserve in self.cries:
            start = max(now + wait(reserve), self.ready(cry) - self.wall_dt)
            impact = start + self.wall_dt + cry.warcry_cast_time
            if impact < before - EPS:
                before, best = impact, (cry, cost, reserve)
        return best

    def shout(self, turn, now, pay, advance):
        """Place a wall and set it off. Times of placement, trigger and impact, or None without time or resources."""
        cry, cost, reserve = turn
        advance(max(now(), self.ready(cry) - self.wall_dt))
        if not pay(self.wall_cost, reserve):
            return None
        start = now()
        advance(start + self.wall_dt)
        if not pay(cost):
            return None
        self.spend(cry, now())
        return start, now(), now() + cry.warcry_cast_time


def trigger_timeline(wall, slam, *, wall_dt, seconds, active_window, gap, curse, now, pay,
                     advance, hit, events, gaps, refreshes, wall_cost, slam_cost, curse_cost, regen,
                     turns=None, wait=None):
    """Drive the common payment clock using actual pre-use pool checks.

    One paid totem deployment starts a fixed series of autonomous impacts.
    A wall has to be complete before an eligible impact and may wait for
    one. Idle ticks are lost. A manual cry instead takes the player's action
    and cannot be used again until its cooldown has elapsed.
    """
    kind = "totem" if slam.totem_duration else "warcry"
    hold = wall.duration or math.inf
    if not shatter_period(wall_dt, hold, slam, kind):
        raise ValueError("No verifiable shatter inside the placement duration")
    placements = []
    active_start = 0.
    deployed = None
    if kind == "totem":
        period = 1 / slam.totem_attack_speed
        placement = slam.totem_placement_time
        reserve = tuple(a + b - r * placement for a, b, r in zip(wall_cost, slam_cost, regen))
    else:
        cast = slam.warcry_cast_time
        reserve = tuple(a + b - r * wall_dt for a, b, r in zip(wall_cost, slam_cost, regen))

    def next_strike():
        """Impact of the totem if the next wall waits for it. A warcry as main trigger is one of the turns."""
        ready = now() + wait(wall_cost) + wall_dt
        if kind == "warcry" or ready == math.inf:
            return math.inf
        if deployed is not None:
            dt = _ticks_to_cover(ready - deployed, period) * period
            if dt < slam.totem_duration - EPS and deployed + dt <= ready + hold + EPS:
                return deployed + dt
        return now() + wait(reserve) + placement + _ticks_to_cover(wall_dt, period) * period

    while now() < seconds - EPS:
        if curse and (not refreshes or now() >= refreshes[-1] + curse.duration - EPS):
            if not pay(curse_cost):
                break
            refreshes.append(now())
            advance(now() + 1 / curse.speed)
        turn = turns.next(now(), wait, next_strike()) if turns else None
        if turn:
            done = turns.shout(turn, now, pay, advance)
            if not done:
                break
            start, trigger, impact = done
            if turn[0] is slam:
                placements.append(trigger)
            else:
                turns.used[len(events)] = turn[0].index
        elif kind == "totem":
            # Wait for the wall first. If that spent the remaining totem
            # lifetime, replace it before committing a wall to an empty field.
            if not pay((0., 0.), wall_cost):
                break
            if deployed is not None:
                dt = _ticks_to_cover(now() + wall_dt - deployed, period) * period
                if dt >= slam.totem_duration - EPS or deployed + dt > now() + wall_dt + hold + EPS:
                    deployed = None
            if deployed is None:
                if not pay(slam_cost, reserve):
                    break
                placements.append(now())
                advance(now() + placement)
                deployed = now()
            if not pay(wall_cost):
                break
            start = now()
            impact = deployed + _ticks_to_cover(start + wall_dt - deployed, period) * period
            # The intermediate timestamp is a marker for the final part of
            # the proxy swing. Only the wall pays Rage or earns on-hit effects.
            trigger = max(start + wall_dt / 2, impact - period)
        else:
            if placements:
                advance(max(now(), placements[-1] + slam.cooldown - wall_dt))
            if not pay(wall_cost, reserve):
                break
            start = now()
            advance(start + wall_dt)
            if not pay(slam_cost):
                break
            trigger = now()
            placements.append(trigger)
            if turns:
                turns.spend(slam, trigger)
            impact = trigger + cast
        advance(impact)
        if impact > seconds + EPS:
            break
        events.append([start, trigger, impact, None])
        hit("main")
        if gap and now() - active_start >= active_window - EPS and now() < seconds - EPS:
            gaps.append((now(), min(seconds, now() + gap)))
            advance(now() + gap, reachable=False)
            active_start = now()
    return dict(placements=placements, trigger_kind=kind)
