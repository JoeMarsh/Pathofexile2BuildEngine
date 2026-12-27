"""Turn a measured attack rotation into uses and contacts for the Rage clock."""
from __future__ import annotations

from dataclasses import dataclass, replace
from math import floor, isfinite
from typing import TYPE_CHECKING

from .melee_discovery import armour_opener, witnessed_stance
from .melee_cadence import channel_contact
from .pob_runtime import BuildStats, GroupWitness
from .rage import _EPS, RageAction, RageHit, RageRules
from .scoring import OIL_BARRAGE_USE

if TYPE_CHECKING:
    from .data_extractor import GameData, GemInfo
    from .rotation_optimizer import PaidBossRotationMetrics


@dataclass(frozen=True, slots=True)
class RageSchedule:
    """One repeating sequence. Indices may repeat. Each weight is a DPS fraction."""

    rules: RageRules
    actions: tuple[RageAction, ...]
    indices: tuple[int, ...]
    weights: tuple[float, ...]
    main_index: int
    kind: str

    @property
    def cycle_seconds(self) -> float:
        return sum(a.duration for a in self.actions)


def _prob(percent: float) -> float:
    return min(1.0, max(0.0, percent / 100))


def _contact(w: GroupWitness, offset: float) -> tuple[RageHit, ...]:
    # PoB has already applied weapon, hit-type and local support restrictions.
    # Neither a kill nor a subsequent extra enemy is assumed, even in clear.
    if w.hit_chance <= 0 or not (w.rage_on_hit or (w.rage_on_ignite and w.ignite_chance)):
        return ()
    return (RageHit(offset, w.rage_on_hit, _prob(w.hit_chance),
                    w.rage_on_ignite, _prob(w.ignite_chance),
                    fill_chance=_prob(w.gain_maximum_rage_on_hit_chance)),)


def _use(w: GroupWitness, duration: float, hits: tuple[RageHit, ...]) -> RageAction:
    if w.detonation_time > 0 and w.detonation_limit >= 1:
        from .official_credit import allowed as _own_second_allowed

        if _own_second_allowed("own_second_part", "share_on_boss", actor=w.gem_name, source="rage_actions"):
            # A patch can do damage even when its hit cannot grant Rage. Its
            # accuracy is already included in the native AverageDamage.
            arrival = duration + w.detonation_time
            delayed = _contact(w, arrival) or (RageHit(arrival, 0),)
            hits += (replace(delayed[0], patch_limit=int(w.detonation_limit), patch_group=w.index),)
    return RageAction(duration, cost=w.rage_cost, skip_chance=_prob(w.rage_skip_chance), hits=hits)


def _payoff(gem: GemInfo, stats: BuildStats, w: GroupWitness,
            scale: float, hold: float) -> RageAction:
    # Speed already includes reload/cooldown. Burst Speed counts strikes, while
    # a charged release or a held channel spends only once at skill use.
    speed = w.speed
    burst = max(1.0, stats.average_burst_hits)
    barrage = gem.name == "Oil Barrage"
    sustained = "channelling" in gem.tags and "sustained" in gem.tags and not barrage
    if barrage:
        # The channel ends after one group of three Projectiles, so every group is a new use.
        active, burst = OIL_BARRAGE_USE / speed, 3.0
    elif sustained:
        active = max(hold, 1 / speed)
        burst = active * speed
    elif "channelling" in gem.tags and (w.channel_time or w.max_stages):
        active = max(w.channel_time, max(1, w.max_stages) / speed)
        burst = 1
    else:
        active = burst / speed
    dt = active * scale
    # A held channel starts at payment. Recover after the hold, so the gap
    # can remove Rage before the next payment instead of after it.
    start = 0 if sustained else dt - active
    hits = tuple(hit for i in range(1, floor(burst + 1e-8) + 1)
                 for hit in _contact(w, start + i * active / burst))
    if stats.burst_more_speed > 0 and stats.average_burst_hits > 1:
        from .charge_cycle import strike_times
        hits = tuple(hit for t in strike_times(stats, active, int(burst)) for hit in _contact(w, start + t))
    return _use(w, dt, hits)


def rage_schedule(
    main_gem: GemInfo,
    stats: BuildStats,
    group_witnesses: list[GroupWitness],
    game_data: GameData | None,
    *,
    paid: PaidBossRotationMetrics | None = None,
    one_button: bool = False,
    pack: bool = False,
    main_index: int = 1,
    weapon_set: int = 0,
    channel_seconds: float | None = None,
) -> RageSchedule | None:
    """Match the paid rotation without crediting unrelated socketed attacks.

    Pass the actual clear skill, its group index and its own PoB stats for packs.
    The default channel hold matches the melee contact windows used elsewhere.
    """
    groups = [w for w in group_witnesses if not weapon_set or w.weapon_set in (0, weapon_set)]
    raw = next((w for w in groups if w.index == main_index and w.gem_name == main_gem.name), None)
    # Resource and armour replays still need the paired hits on a character
    # without a Rage source. Such a character stays at the minimum.
    if not ((paid and paid.shatter_group_index) or stats.can_gain_rage or stats.current_rage or stats.minimum_rage or stats.rage_regen
            or stats.rage_on_hit or stats.rage_on_ignite or stats.rage_cost
            or any(w.rage_on_hit or w.rage_on_ignite or w.rage_cost for w in groups)):
        return None
    if stats.maximum_rage <= 0:
        return None
    # The single-skill/pack path can omit the group probe. Never substitute
    # the main boss group for an independently evaluated clear attack.
    main = raw or GroupWitness(main_index, "", main_gem.name)
    main = replace(main, speed=main.speed or stats.speed, own_dps=main.own_dps or stats.effective_dps,
                   hit_chance=main.hit_chance or stats.hit_chance,
                   ignite_chance=main.ignite_chance or stats.ignite_chance,
                   rage_on_hit=main.rage_on_hit or stats.rage_on_hit,
                   gain_maximum_rage_on_hit_chance=(main.gain_maximum_rage_on_hit_chance
                                                    or stats.gain_maximum_rage_on_hit_chance),
                   rage_on_ignite=main.rage_on_ignite or stats.rage_on_ignite,
                   rage_cost=main.rage_cost or stats.rage_cost,
                   rage_skip_chance=main.rage_skip_chance or stats.rage_skip_chance)
    if not isfinite(main.speed) or main.speed <= 0:
        return None
    rules = RageRules(maximum=stats.maximum_rage, minimum=min(stats.minimum_rage, stats.maximum_rage),
                      regen=stats.rage_regen, delay=stats.rage_loss_delay,
                      loss=stats.rage_loss_rate, hit_interval=stats.rage_hit_interval)
    scale = 1.0
    if paid and not pack:
        scale /= max(0.12, (1 - paid.utility_overhead_frac) * paid.mana_throttle_mult)
    hold = channel_contact(stats, pack=pack, seconds=channel_seconds)
    attack = _payoff(main_gem, stats, main, scale, hold)
    partners = [] if one_button or pack else [
        w for w in groups if w.index != main_index and w.speed > 0 and isfinite(w.speed)
        and not (w.is_reservation or w.is_minion or w.is_herald or w.is_meta or w.trigger_rate)
        and not w.label.lower().startswith(("clear", "set-2 clear", "travel ("))
    ]

    def finish(kind, actions, indices, damage):
        total = sum(damage)
        weights = tuple(x / total for x in damage) if total else tuple(1 / len(actions) for _ in damage)
        return RageSchedule(rules, actions, indices, weights, main_index, kind)

    plan = getattr(paid, "charge_cycle", None)
    if plan and not plan.error:
        # Keep the actual setup and regeneration wait outside the burst.
        source = next((w for w in group_witnesses if w.index == plan.index), None)
        if source:
            interval = plan.setup / plan.uses
            sequence = []
            pause = plan.period - plan.attack - plan.setup - plan.swap
            if pause > _EPS:  # rounding leaves a rest where the player never waits
                sequence.append(RageAction(pause))
            if plan.swap:
                sequence.append(RageAction(plan.swap / 2))
            sequence.extend(_use(source, interval, _contact(source, interval)) for _ in range(plan.uses))
            if plan.swap:
                sequence.append(RageAction(plan.swap / 2))
            n = max(1, plan.charges)
            return finish("charges", (*sequence, *(_payoff(main_gem, stats, main, 1., hold),) * n),
                          (source.index,) * len(sequence) + (main_index,) * n, (0,) * len(sequence) + (1,) * n)
    trigger = next((w for w in partners if paid and w.index == paid.shatter_group_index), None)
    if trigger:
        # Wall placement costs Rage immediately. Damage and on-hit generation
        # wait for shatter. Simultaneous segments share the slam's gain lockout.
        wall = replace(attack, hits=())
        if trigger.totem_duration or trigger.warcry_cast_time:
            # Neither a totem's strike nor a manual cry grants the player's
            # on-hit Rage. Only the detonated wall supplies a contact.
            dt = max(1e-8, scale * paid.shatter_cycle_seconds - wall.duration)
            shatter = RageAction(dt, hits=_contact(main, dt))
            return finish("shatter", (wall, shatter), (main_index, trigger.index), (1., 0.))
        dt = scale / trigger.speed
        shatter = _use(trigger, dt, _contact(trigger, dt) + _contact(main, dt))
        partner_gem = game_data.gems_by_name.get(trigger.gem_name) if game_data else None
        warcry = partner_gem and "warcry" in partner_gem.tags
        slam_hit = (trigger.impact_dps or trigger.own_dps) / trigger.speed
        slam_hit += paid.shatter_delayed_hit * paid.shatter_delayed_fraction
        return finish("shatter", (wall, shatter), (main_index, trigger.index),
                      (main.own_dps * paid.shatter_overlap / main.speed, 0 if warcry else slam_hit))

    if (game_data and game_data.gem_has_skill_type(main_gem, "Wall")
            and "explode when shattered" in (main_gem.description or "").lower()):
        # Placement alone is not a hit. Do not rely on an enemy destroying
        # the wall when no manual shatter is present in the paid sequence.
        return finish("placement", (replace(attack, hits=()),), (main_index,), (1,))

    primer = next((w for w in partners if paid and paid.is_consume_payoff and paid.setup_uses
                   and w.index == paid.primer_group_index), None)
    if primer and paid.setup_seconds > 0 and paid.payoff_seconds > 0:
        n = paid.setup_uses
        dt = scale * paid.setup_seconds / n
        setup = _use(primer, dt, _contact(primer, dt))
        dt = scale * (paid.switch_seconds + paid.payoff_seconds)
        payoff = _use(main, dt, _contact(main, dt))
        more = round(paid.plain_seconds / paid.payoff_seconds)
        plain = _use(main, scale * paid.plain_seconds / more, _contact(main, scale * paid.plain_seconds / more)) if more else None
        return finish("primer", (setup,) * n + (payoff,) + (plain,) * more, (primer.index,) * n + (main_index,) * (1 + more),
                      (paid.primer_dps * paid.setup_seconds / n,) * n + (paid.burst_payoff_hit,) + (paid.plain_hit,) * more)

    # Match the optimizer's opening sequence. Only the payoff is priced as
    # damage, but each manual setup may spend and generate Rage.
    fracture = armour_opener(main_gem, partners)
    stance = witnessed_stance(game_data, main_gem, partners) if partners else None
    if fracture:
        opener, uses = fracture
        count = max(1, floor(opener.armour_break_duration / attack.duration))
        kind = "armour"
    elif stance:
        opener, uses, count, kind = stance, 1, 1, "stance"
    elif not (paid and getattr(paid, "is_consume_payoff", False) and not getattr(paid, "primer_group_index", 0)):
        opener = next((w for w in partners if w.label.lower().startswith("combo (")), None)
        uses, count, kind = 1, max(1, round(4 * scale / attack.duration)), "combo"
    else:
        opener = None
    if opener:
        dt = scale / opener.speed
        setup = _use(opener, dt, _contact(opener, dt))
        return finish(kind, (setup,) * uses + (attack,) * count,
                      (opener.index,) * uses + (main_index,) * count, (0,) * uses + (1,) * count)
    return finish("pack" if pack else "single", (attack,), (main_index,), (1,))
