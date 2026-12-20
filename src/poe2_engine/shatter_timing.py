"""Single-target detonation timing for persistent slams and manual warcries.

One wall at a time. No additional totems, kill procs, charge bypasses, proxy
damage or proxy recovery are credited. The totem must live and stay in range.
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


def trigger_timeline(wall, slam, *, wall_dt, seconds, active_window, gap, curse, now, pay,
                     advance, hit, events, gaps, refreshes, wall_cost, slam_cost, curse_cost, regen):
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

    while now() < seconds - EPS:
        if curse and (not refreshes or now() >= refreshes[-1] + curse.duration - EPS):
            if not pay(curse_cost):
                break
            refreshes.append(now())
            advance(now() + 1 / curse.speed)
        if kind == "totem":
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
