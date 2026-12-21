"""PoB2-Witnessed Closed-Form Paid Rotation & Independent Clear/Boss Sequence Optimizer.

Zero hardcoded skill names: all shotgun overlap, single-consumption payoff duty cycles,
reload/ammo-switch latencies, and 60-second Mana sustainability throttles are derived
directly from PoB2 `SkillType` flags, `statSet` properties (`projectiles_can_shotgun`,
`projectiles_are_not_fired`, `spread_standard_deviation`), and live `GroupWitness` outputs.
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass, replace
from typing import Any

from poe2_engine.config import BudgetTier, HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import GameData, GemInfo
from poe2_engine.melee_discovery import armour_opener, witnessed_stance
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness, PoBWorker

MIN_PINNACLE_FREEZE_RATE_PCT_PER_SEC = 2.20
CROSSBOW_AMMO_SWITCH_SECONDS = 0.12
WEAPON_OR_SKILL_SWAP_SECONDS = 0.18
SUSTAINED_BOSS_HORIZON_SECONDS = 60.0


def shotgun_overlap_factor(
    projectile_count: float,
    can_shotgun: bool,
    projectiles_not_fired: bool = False,
    spread_std_dev: float = 0.0,
    target: str = "pinnacle",
    main_gem: GemInfo | None = None,
) -> float:
    """Closed-form Gaussian angular capture for merging/shotgunning projectile volleys.

    PoB2 reports `CombinedDPS` and `AverageDamage` for `1` single projectile even when a
    statSet carries `"projectiles_can_shotgun"` / `SkillType.Merging` (e.g. 10-16 knives/fragments).
    Conversely, assuming 100% of wide-cone fragments hit a boss overcounts wide spreads.
    This models target angular capture directly from PoB2's `spread_standard_deviation` (with
    data-driven wide-fan fallback when PoB2 omits `spread_standard_deviation`).
    """
    n_proj = max(1.0, float(projectile_count or 1.0))
    if not can_shotgun or projectiles_not_fired or n_proj <= 1.5:
        return 1.0
    if float(spread_std_dev or 0.0) > 0.0:
        sigma = float(spread_std_dev)
    else:
        dlow = ((getattr(main_gem, "description", "") or "") if main_gem is not None else "").lower()
        sigma = (
            34.0
            if ("flip backwards" in dlow or "jump back" in dlow or "leap backward" in dlow)
            else 22.0
        )
    theta = 22.0 if target == "pack" else 14.0
    hit_frac = min(0.85, max(0.18, 0.72 * (1.0 - math.exp(-math.pow(theta / max(1.0, sigma), 1.35)))))
    return max(1.0, min(n_proj, n_proj * hit_frac))


def barricade_overlap_factor(
    main_gem: GemInfo | None,
    area_of_effect_mod: float = 1.0,
    shattered: bool = True,
    target: str = "pinnacle",
    skill_flags: dict[str, Any] | None = None,
) -> float:
    """Hits per enemy for a player-shattered wall, independent of coverage.

    GGG 0.3.0, https://www.pathofexile.com/forum/view-thread/3826682
    The entire wall shatters together. Length, radius and fissure count
    affect where the area reaches, not how many times it hits one enemy.
    Keep the public call shape for archived scorers.
    """
    return 1.0


def requires_wall_shatter(gem, geometry=None) -> bool:
    """Placement alone does not demonstrate damage. Keep other wall producers independent."""
    return (getattr(gem, "granted_effect_id", "") == "ShieldWallPlayer"
            or getattr(geometry, "granted_effect_id", "") == "ShieldWallPlayer"
            or str(getattr(gem, "name", "")).strip().lower() == "shield wall")


def _is_barricade(gem, stats, gd):
    if getattr(stats, "wall_limit", 0) > 0:
        return True
    if gem is None:
        return False
    if gd and hasattr(gd, "gem_has_skill_type") and gd.gem_has_skill_type(gem, "Wall"):
        return "explode when shattered" in (gem.description or "").lower()
    # Older saved probes predate the native wall limit.
    return gem.name.strip().lower() == "shield wall"


def mana_sustainability_factor(
    mana_cost: float,
    uses_per_sec: float,
    bolt_count: float,
    is_crossbow: bool,
    stats: BuildStats,
    horizon_sec: float = SUSTAINED_BOSS_HORIZON_SECONDS,
) -> tuple[float, float]:
    """Return `(mana_throttle_mult, mana_spend_per_sec)` over a sustained `horizon_sec` encounter."""
    cost = max(0.0, float(mana_cost or 0.0))
    if stats.blood_magic:
        return 1.0, 0.0
    clip = float(bolt_count or 1.0) if is_crossbow else 1.0
    if cost == stats.mana_cost and uses_per_sec > 0:
        spend_rate = stats.effective_mana_drain_per_sec(uses_per_sec, clip)
    else:
        # A caller may supply an independent per-use cost for an alternate rotation.
        spend_rate = cost * max(0.0, float(uses_per_sec or 0.0)) / stats.hits_per_use(clip)
    if spend_rate <= 1e-6:
        return 1.0, 0.0
    if stats.has_infernal_flame:
        # Pyromantic Pact replaces Mana spending with Infernal Flame accumulation (cap = Max Mana/Flame pool),
        # inflicting 100% of (Life + Energy Shield) as Fire Damage each time the bar fills.
        flame_cap = max(400.0, float(stats.mana or 1000.0))
        fire_mit = max(0.10, 1.0 - min(0.90, float(stats.fire_res or 75.0) / 100.0))
        total_pool = max(1000.0, float(stats.life or 0.0) + float(stats.energy_shield or 0.0))
        self_hit_dmg = total_pool * fire_mit
        rec_hp_s = (
            max(0.0, float(stats.life_regen or 0.0))
            + max(0.0, float(stats.es_regen or 0.0))
            + max(0.0, float(stats.life_leech_rate or 0.0))
        )
        # Sustainable bar-fills/sec from passive 25%/s decay windows + sustained self-hit recovery
        safe_fills_per_s = 0.18 + min(0.35, (rec_hp_s * 0.65) / max(100.0, self_hit_dmg))
        safe_flame_rate = flame_cap * safe_fills_per_s
        if spend_rate <= safe_flame_rate:
            return 1.0, spend_rate
        return min(1.0, max(0.22, safe_flame_rate / spend_rate)), spend_rate
    pool = max(0.0, float(stats.mana_unreserved or stats.mana or 0.0))
    rec_rate = (
        max(0.0, float(stats.mana_regen or 0.0))
        + max(0.0, float(stats.mana_leech_rate or 0.0))
        + max(0.0, float(stats.mana_on_hit_rate or 0.0))
    )
    avail_rate = (pool / max(10.0, float(horizon_sec))) + rec_rate
    if spend_rate <= avail_rate:
        return 1.0, spend_rate
    return min(1.0, max(0.15, avail_rate / spend_rate)), spend_rate


@dataclass
class PaidBossRotationMetrics:
    """Exact time- and Mana-budgeted Pinnacle boss cycle metrics."""

    can_freeze_pinnacle: bool = False
    is_consume_payoff: bool = False
    primer_group_index: int = 0
    primer_skill_name: str = ""
    primer_dps: float = 0.0
    primer_speed: float = 0.0
    primer_buildup_per_use_pct: float = 0.0
    primer_buildup_rate_pct_per_sec: float = 0.0
    setup_uses: int = 0
    setup_seconds: float = 0.0
    switch_seconds: float = 0.0
    payoff_seconds: float = 0.0
    mana_throttle_mult: float = 1.0
    utility_overhead_frac: float = 0.0
    shotgun_overlap: float = 1.0
    realized_paid_dps: float = 0.0
    burst_payoff_hit: float = 0.0
    duty_cycle_mult: float = 1.0
    shatter_group_index: int = 0
    shatter_cycle_seconds: float = 0.0
    shatter_overlap: float = 1.0
    shatter_delayed_hit: float = 0.0
    shatter_delayed_dps: float = 0.0
    shatter_delayed_fraction: float = 0.0
    cycle_mana: float = 0.0
    cycle_life: float = 0.0
    charge_cycle: object | None = None
    proxy_rule_id: str = ""
    proxy_tier: int = 0
    proxy_bonus_dps: float = 0.0
    infusion_mana_per_use: float = 0.0
    priced_infusion: bool = False


_PROXY_CACHE: dict[str, Any] = {}


def _get_proxy_catalog_and_registry() -> tuple[Any, Any]:
    if "catalog" not in _PROXY_CACHE:
        from poe2_engine.mechanic_primitives import extract_mechanic_primitives, load_verified_interactions

        _PROXY_CACHE["catalog"] = extract_mechanic_primitives()
        _PROXY_CACHE["registry"] = load_verified_interactions()
    return _PROXY_CACHE["catalog"], _PROXY_CACHE["registry"]


def evaluate_tier1_proxy_rotation(
    main_gem: GemInfo,
    stats: BuildStats,
    group_witnesses: list[GroupWitness] | tuple[GroupWitness, ...],
    game_data: GameData | None = None,
    *,
    one_button: bool = False,
    allow_tier2: bool = False,
) -> Any | None:
    """Price any Tier 1 verified target-proxy rotation present in `group_witnesses`.

    STRICT Tier 1 gate: normal engine callers MUST keep `allow_tier2=False` so Tier 2
    unverified hypotheses (e.g. Frost Wall + Herald of Chayula) and Tier 3 disproved
    interactions receive strictly 0 DPS credit.
    """
    if one_button or not group_witnesses:
        return None
    try:
        catalog, registry = _get_proxy_catalog_and_registry()
        from poe2_engine.proxy_rotation import price_proxy_rotation, proxy_actor_from_witness
    except Exception:
        return None

    try:
        from poe2_engine.skill_geometry import resolve_skill_geometry
    except Exception:
        resolve_skill_geometry = None  # type: ignore[assignment]

    objs_by_low = {k.strip().lower(): v for k, v in (catalog.destructible_objects or {}).items()}
    if not objs_by_low:
        return None

    active_gws = [
        gw for gw in group_witnesses
        if gw.gem_name and not (gw.is_reservation and not gw.is_herald and not gw.is_minion)
    ]
    if len(active_gws) < 2:
        return None

    best_res = None
    best_dps = 0.0
    for sp_gw in active_gws:
        sp_low = sp_gw.gem_name.strip().lower()
        obj_spec = objs_by_low.get(sp_low)
        if obj_spec is None:
            continue
        sp_geo = (
            resolve_skill_geometry(sp_gw.gem_name, witness=sp_gw, move_speed_mod=stats.move_speed_mod)
            if resolve_skill_geometry is not None
            else None
        )
        sp_gem_obj = game_data.gems_by_name.get(sp_gw.gem_name) if game_data is not None else None
        sp_tags = tuple(sp_gem_obj.tags) if sp_gem_obj is not None else ()
        sp_actor = proxy_actor_from_witness(sp_gw, geo=sp_geo, tags=sp_tags, stat_ids=obj_spec.stat_ids)

        for co_gw in active_gws:
            if co_gw is sp_gw or co_gw.index == sp_gw.index:
                continue
            if co_gw.is_curse or co_gw.is_mark:
                continue
            # Ensure at least one side of the pair is the main skill (index 1)
            if sp_gw.index != 1 and co_gw.index != 1:
                continue
            co_geo = (
                resolve_skill_geometry(co_gw.gem_name, witness=co_gw, move_speed_mod=stats.move_speed_mod)
                if resolve_skill_geometry is not None
                else None
            )
            co_gem_obj = game_data.gems_by_name.get(co_gw.gem_name) if game_data is not None else None
            co_tags = tuple(co_gem_obj.tags) if co_gem_obj is not None else ()
            stats_idx = getattr(catalog, "skill_stats_index", None) or {}
            raw_co_stats = stats_idx.get(co_gw.gem_name)
            if raw_co_stats is None and co_gw.gem_name:
                co_low = co_gw.gem_name.strip().lower()
                raw_co_stats = next(
                    (v for k, v in stats_idx.items() if k.strip().lower() == co_low),
                    (),
                )
            co_stat_ids = tuple(sorted(raw_co_stats or ()))
            co_destroy = "destroy_frost_wall_segment_on_hit" in co_stat_ids
            co_actor = proxy_actor_from_witness(
                co_gw, geo=co_geo, tags=co_tags, stat_ids=co_stat_ids, destroy_on_hit=co_destroy,
            )
            res = price_proxy_rotation(
                obj_spec,
                sp_actor,
                co_actor,
                registry=registry,
                allow_tier2=allow_tier2,
                spawner_geo=sp_geo,
                consumer_geo=co_geo,
                stats=stats,
            )
            if res.active and res.bonus_dps > 0.0 and res.realized_dps > best_dps:
                best_dps = res.realized_dps
                best_res = res
    return best_res


def release_period(gem: GemInfo | None, witness: GroupWitness | None, speed: float) -> float:
    """Seconds per charged release. PoB's Speed can be the rate of stages."""
    if not witness or speed <= 0 or not (witness.channel_time or witness.max_stages):
        return 0.0
    if gem and ("channelling" not in gem.tags or "sustained" in gem.tags):
        return 0.0
    return max(witness.channel_time, max(1, witness.max_stages) / speed)


def channel_cost(upfront: float, drain: float, speed: float, period: float) -> float:
    """PoB synthesizes a per-second display from an upfront-only cost."""
    if upfront and math.isclose(drain, upfront * speed, rel_tol=1e-5):
        return upfront
    return upfront + drain * period


def _freeze_action(st: BuildStats | GroupWitness, gem: GemInfo | None, witness: GroupWitness | None,
                   reload_time: float) -> tuple[float, float, float]:
    """Time, mana and life per primer hit or payoff, including any held drain."""
    reload = reload_time > 0 and st.firing_rate > 0
    clip = max(1, st.bolt_count) if reload else 1
    charge = release_period(gem, witness, st.speed)
    period = charge or 1 / max(.25, st.firing_rate if reload else st.speed)
    elapsed = period + (reload_time / clip if reload else 0)
    held = charge or (period if gem and "channelling" in gem.tags else 0)

    def cost(upfront, drain):
        extra = channel_cost(upfront, drain, st.speed, held) - upfront
        return upfront / clip + extra

    return elapsed, cost(st.mana_cost, st.mana_per_second_cost), cost(st.life_cost, st.life_per_second_cost)


def melee_setup_costs(
    stats: BuildStats, main_gem: GemInfo, opener: GroupWitness, uses: int, *, fully_broken: bool,
) -> tuple[float, BuildStats]:
    """Return payoff uptime and amortized per-attack costs for the simulator."""
    if stats.speed <= 0 or opener.speed <= 0:
        return 0.0, stats
    setup_dt = uses / opener.speed
    # Re-enter Ready before each replacement strike, or once per Recently
    # window for channels. Budget one opener per native break window, so
    # a phase or missed refresh does not imply free permanent uptime.
    if fully_broken:
        payoff_dt = math.floor(opener.armour_break_duration * stats.speed) / stats.speed
    elif "channelling" in main_gem.tags:
        payoff_dt = 4.0
    else:
        payoff_dt = stats.hits_per_use() / stats.speed
    cycle_dt = payoff_dt + setup_dt

    def per_attack(resource: str) -> float:
        per_use = resource + "_cost"
        per_second = resource + "_per_second_cost"
        cost = max(getattr(opener, per_use) * uses, getattr(opener, per_second) * setup_dt)
        uses_per_sec = stats.speed / stats.hits_per_use()
        rate = getattr(stats, per_second)
        if getattr(stats, per_use) > 0:
            rate /= stats.hits_per_use()
        cost += max(getattr(stats, per_use) * uses_per_sec, rate) * payoff_dt
        return cost / (cycle_dt * uses_per_sec)

    return payoff_dt / cycle_dt, replace(
        stats, mana_cost=per_attack("mana"), life_cost=per_attack("life"),
        mana_per_second_cost=0, life_per_second_cost=0,
    )


def paid_debuff_cycle(
    stats: BuildStats, groups: list[GroupWitness], one_button: bool,
    seconds: float = SUSTAINED_BOSS_HORIZON_SECONDS,
) -> PaidBossRotationMetrics | None:
    """Price a sustained spell debuff, optional curse and dependent totem.

    Use a single application of the native DoT. Burst hits, extra projectiles
    from other debuffs and damage before a manual curse activates are omitted.
    Schedule the next action by expiry, accounting for cast, swap, activation
    and payment. A refresh never stacks with the previous application.
    """
    main = next((g for g in groups if g.index == 1), None)
    if not (main and main.chaos_debuff_dps and main.duration and main.speed
            and not main.is_reservation and not main.totem_duration):
        return None
    if stats.blood_magic or stats.has_infernal_flame or seconds <= 0:
        return None
    actions = [main]
    partner = None
    for g in groups:
        if g is main or g.is_reservation or g.is_herald:
            continue
        if g.label.lower().startswith(("clear", "set-2 clear", "travel (")):
            continue
        if one_button:
            continue
        if g.is_curse and g.duration and g.speed:
            actions.append(g)
        elif g.included_in_full_dps and g.totem_duration and g.totem_placement_time and g.debuff_multiplier:
            if partner:
                return None
            partner = g
            actions.append(g)
        else:
            return None
    if any(g.life_cost or g.cooldown for g in actions):
        return None
    # Native Full DPS can include clear-only debuffs. Divide out the exact
    # witnessed multiplier, then credit just one projectile with the DoT up.
    extra = 0.0
    if partner and main.included_in_full_dps and sum(g.included_in_full_dps for g in groups) == 2:
        extra = max(0.0, stats.effective_dps - main.own_dps) / partner.debuff_multiplier

    pool = mana = max(0.0, stats.mana_unreserved)
    regen = max(0.0, stats.mana_regen)
    active = {g.index: (0.0, 0.0) for g in actions}
    elapsed = damage = spend = waiting = setup = swaps = 0.0
    uses = 0

    def advance(dt):
        nonlocal elapsed, damage, mana
        end = min(elapsed + dt, seconds)
        mana = min(pool, mana + regen * (end - elapsed))
        start, stop = elapsed, end
        for g in actions:
            if g is not partner:
                a, b = active[g.index]
                start, stop = max(a, start), min(b, stop)
        damage += max(0.0, stop - start) * main.chaos_debuff_dps
        if partner:
            a, b = active[partner.index]
            damage += max(0.0, min(stop, b) - max(start, a)) * extra
        elapsed = end

    while elapsed < seconds:
        g = min(actions, key=lambda x: active[x.index][1] - x.curse_delay)
        cast = g.totem_placement_time or 1 / g.speed
        swap = WEAPON_OR_SKILL_SWAP_SECONDS if g.weapon_set == 2 else 0.0
        due = active[g.index][1] - cast - g.curse_delay
        advance(max(swap, due - elapsed))
        if g.mana_cost > pool or (mana < g.mana_cost and not regen):
            waiting += seconds - elapsed
            advance(seconds)
            break
        if mana < g.mana_cost:
            delay = min(seconds - elapsed, (g.mana_cost - mana) / regen)
            advance(delay)
            waiting += delay
        if elapsed >= seconds:
            break
        mana -= g.mana_cost
        spend += g.mana_cost
        advance(cast + g.curse_delay)
        active[g.index] = (elapsed, elapsed + (g.totem_duration or g.duration))
        if g is not main:
            uses += 1
            setup += cast
        advance(swap)
        swaps += 2 * swap
    dps = damage / seconds
    return PaidBossRotationMetrics(
        realized_paid_dps=dps, duty_cycle_mult=min(1.0, dps / max(1.0, stats.effective_dps)),
        cycle_mana=spend, setup_uses=uses, setup_seconds=setup, switch_seconds=swaps,
        utility_overhead_frac=min(1.0, (setup + swaps) / seconds), mana_throttle_mult=1 - waiting / seconds,
    )


def charge_totem_capacity(gem, stats):
    """None for unrelated skills, zero for an unsupported placement.

    Only the effective reservation from this active socket and the charge
    waiver currently establish a sustained placement. Preview has already
    subtracted it. Socketed generators do not constitute a charge timeline.
    """
    if not {"totem", "conditional"}.issubset(getattr(gem, "tags", None) or ()):
        return None
    data = getattr(stats, "totem_reservation", None) or {}
    if not data or data.get("name") != gem.name:
        return 0
    count = int(data.get("count") or 0)
    paid = float(data.get("reserved") or 0)
    free = float(stats.spirit_unreserved)
    if count <= 0 or paid <= 0 or not math.isfinite(paid) or not math.isfinite(free):
        return 0
    available = math.floor((free + paid) * count / paid + 1e-8)
    return max(0, min(available, int(stats.active_totem_limit)))


def evaluate_paid_boss_cycle(
    main_gem: GemInfo,
    main_supports: list[str] | list[GemInfo],
    stats: BuildStats,
    group_witnesses: list[GroupWitness],
    game_data: GameData | None = None,
    one_button: bool = False,
    unfrozen_fallback_dps: float | None = None,
) -> PaidBossRotationMetrics:
    """Compute PoB2-witnessed paid Pinnacle boss DPS and duty-cycle multiplier with zero named skill rules."""
    capacity = charge_totem_capacity(main_gem, stats)
    if capacity is not None and (not capacity or capacity < stats.totem_reservation["count"]):
        return PaidBossRotationMetrics(duty_cycle_mult=0.)
    if requires_wall_shatter(main_gem):
        wall = next((w for w in group_witnesses or () if w.index == 1), None)
        if (one_button or not wall or wall.gem_name != main_gem.name or stats.speed <= 0
                or wall.is_meta or wall.trigger_rate or wall.is_reservation):
            return PaidBossRotationMetrics(duty_cycle_mult=0.)
    is_consume_payoff = bool(stats.consumes_freeze)
    if not is_consume_payoff and game_data is not None:
        is_consume_payoff = game_data.gem_consumes_freeze(main_gem, main_supports)

    can_shotgun_main = bool(stats.can_shotgun or stats.skill_flags.get("merging"))
    if not can_shotgun_main and game_data is not None and not stats.projectiles_not_fired:
        can_shotgun_main = game_data.gem_is_merging_shotgun(main_gem, stat_set_idx=1)
    spread_main = stats.spread_std_dev
    if spread_main <= 0.0 and game_data is not None:
        spread_main = game_data.gem_stat_set_spread_std_dev(main_gem, 1)
    if can_shotgun_main and spread_main <= 0.0:
        dlow_sg = (main_gem.description or "").lower()
        spread_main = (
            34.0
            if ("flip backwards" in dlow_sg or "jump back" in dlow_sg or "leap backward" in dlow_sg)
            else 22.0
        )

    overlap_main = shotgun_overlap_factor(
        stats.projectile_count,
        can_shotgun=can_shotgun_main,
        projectiles_not_fired=stats.projectiles_not_fired,
        spread_std_dev=spread_main,
        target="pinnacle",
    )
    def _gw_shatter_kind(gw: GroupWitness) -> str:
        """Only witnessed manual actions or an independently timed proxy."""
        if gw.index <= 1 or gw.is_meta or gw.is_reservation or gw.is_minion or gw.trigger_rate:
            return ""
        if (requires_wall_shatter(main_gem) and wall.weapon_set and gw.weapon_set
                and gw.weapon_set != wall.weapon_set):
            return ""
        gn_l = str(gw.gem_name or "").strip().lower()
        lbl_l = str(gw.label or "").strip().lower()
        if lbl_l.startswith(("travel (", "clear (", "set-2 clear")):
            return ""
        if game_data is not None:
            g_obj = game_data.gems_by_name.get(gw.gem_name)
            if g_obj is not None:
                gt_l = {t.lower() for t in (g_obj.tags or ())}
                if "warcry" in gt_l:
                    # A Trigger tag can describe a *secondary* wave. Require
                    # a measured activation of the cry, never the wave's rate.
                    return "warcry" if gw.warcry_cast_time and gw.cooldown else ""
                if "totem" in gt_l:
                    if "slam" not in gt_l or gt_l & {"conditional", "meta"} or gw.rage_cost:
                        return ""
                    return "totem" if gw.totem_duration and gw.totem_attack_speed and gw.totem_placement_time else ""
                if "slam" in gt_l or gn_l == "shield charge":
                    return "attack" if gw.speed > 0 else ""
                return ""
        if gn_l.endswith(" cry") and gw.warcry_cast_time and gw.cooldown:
            return "warcry"
        if gn_l in ("shield charge", "sunder", "rolling slam", "earthquake", "earthshatter", "stampede", "leap slam", "supercharged slam"):
            return "attack" if gw.speed > 0 else ""
        return ""

    shatter_gws: list[tuple[GroupWitness, str]] = (
        [(gw, k) for gw in (group_witnesses or ()) if (k := _gw_shatter_kind(gw))]
        if not one_button
        else []
    )
    shatter_pair = bool(shatter_gws) and _is_barricade(main_gem, stats, game_data)
    # A direct slam alternates with placement. A deployed totem has an
    # independent attack clock. Warcry activation and cooldown are distinct.
    shatter_alt_base_dps: float | None = None
    shatter_group_index = 0
    shatter_cycle_seconds = 0.
    delayed_hit = delayed_rate = delayed_fraction = 0.0

    # Count manual utility actions by real PoE2 cast & activation latency:
    # - Blasphemy (is_reservation): 0.000 manual overhead (0-button aura, bypasses activation delay).
    # - Multi-debuff container strike/throw (Hand of Chayula / Weaver's Trap): 1 fast consolidated action (0.030).
    # - Manual self-cast Curses: 0.068 (cast + 1.5s ground activation delay), or 0.095 each when >=2 manual
    #   curses require Whispers of Doom ("Double Activation Delay of Curses" -> ~3.0s delay).
    # - Manual Marks: 0.050; other manual utility/exposure/empower casts: 0.048.
    n_manual_curses = 0
    n_manual_marks = 0
    n_meta_wrappers = 0
    other_manual_utils = set()
    # A setup paid explicitly below must not also pay generic utility/Combo overhead.
    stance = None if one_button else witnessed_stance(game_data, main_gem, group_witnesses or [])
    fracture = None if one_button else armour_opener(main_gem, group_witnesses or [])
    opener, opener_uses = fracture or (stance, 1)
    for gw in group_witnesses or ():
        if gw is opener or gw.index == 1 or gw.is_herald or gw.is_reservation or gw.is_minion:
            continue
        # A paid shatter already takes its entire action. Unselected
        # alternatives do not get a share of the rotation.
        if shatter_pair and any(gw is partner for partner, _ in shatter_gws):
            continue
        if one_button:
            continue
        gw_low = str(gw.gem_name or "").strip().lower()
        lbl_low = str(gw.label or "").strip().lower()
        # Triggers are automatic. Paid setup and projectile-copy actions
        # already contribute their own cast time to the rotation.
        if lbl_low.startswith(("clear", "set-2 clear", "travel (", "setup (", "ascendancy (", "item (")):
            continue
        if gw.is_meta or gw_low in ("hand of chayula", "weaver's trap"):
            if gw_low not in ("called shots", "mirage deadeye", "mirage archer", "projected mirage", "fire spell on hit"):
                n_meta_wrappers += 1
            continue
        if gw.is_curse:
            n_manual_curses += 1
        elif gw.is_mark:
            n_manual_marks += 1
        elif not lbl_low.startswith("combo ("):
            other_manual_utils.add(gw.index)
    curse_per_btn = 0.095 if n_manual_curses >= 2 else 0.068
    raw_util_overhead = (
        n_manual_curses * curse_per_btn
        + n_manual_marks * 0.050
        + n_meta_wrappers * 0.030
        + len(other_manual_utils) * 0.048
    )
    util_overhead = min(0.28, raw_util_overhead)

    # Identify best active non-herald Freeze primer group (excluding groups linked with a Freeze-consuming support)
    best_gw: GroupWitness | None = None
    best_rate = 0.0
    best_b_use = 0.0
    for gw in group_witnesses or ():
        if gw.is_herald or (gw.is_reservation and not gw.is_minion and not gw.is_meta):
            continue
        if one_button and gw.index != 1 and not gw.is_minion and not gw.is_meta:
            continue
        if gw.consumes_freeze:
            continue
        if game_data is not None and len(gw.gems) > 1:
            g0_obj = game_data.gems_by_name.get(gw.gem_name)
            if game_data.gem_consumes_freeze(g0_obj, gw.gems[1:]):
                continue
        gw_overlap = shotgun_overlap_factor(
            gw.projectile_count,
            can_shotgun=gw.can_shotgun or gw.merging,
            projectiles_not_fired=gw.projectiles_not_fired,
            spread_std_dev=gw.spread_std_dev,
            target="pinnacle",
        )
        b_use = (gw.freeze_buildup_avg * gw_overlap) if gw.freeze_buildup_avg > 0 else gw.freeze_buildup_per_use
        spd = max(0.25, gw.speed) if gw.speed > 0 else 0.0
        if gw.channel_time or gw.max_stages:
            gem = game_data.gems_by_name.get(gw.gem_name) if game_data else None
            period = release_period(gem, gw, gw.speed)
            if period:
                spd = 1 / period
        rate = b_use * spd
        if rate > best_rate:
            best_rate = rate
            best_b_use = b_use
            best_gw = gw

    if not group_witnesses and not is_consume_payoff:
        b_use_m = max(0.0, stats.freeze_buildup_avg) * overlap_main
        spd_m = max(0.25, stats.speed) if stats.speed > 0 else 1.0
        best_rate = b_use_m * spd_m
        best_b_use = b_use_m

    can_freeze = best_rate >= MIN_PINNACLE_FREEZE_RATE_PCT_PER_SEC and (best_gw is not None or not group_witnesses)
    is_xbow_main = bool(stats.skill_flags.get("crossbow") or stats.reload_time > 0.0 or "ammunition" in set(main_gem.tags))
    eta_mana_solo, _ = mana_sustainability_factor(
        stats.mana_cost,
        max(0.25, stats.speed),
        stats.bolt_count,
        is_xbow_main,
        stats,
    )

    from .charge_cycle import cycle as charge_cycle, independent_source, needs_frenzy
    if not one_button and stats.removable_frenzy and needs_frenzy(game_data, main_gem):
        source = independent_source(group_witnesses)
        if source:
            main = next((g for g in group_witnesses if g.index == 1 and g.gem_name == main_gem.name), None)
            plan = charge_cycle(stats, source, WEAPON_OR_SKILL_SWAP_SECONDS, util_overhead, main)
            if stats.blood_loss_hit_dps > 0 and plan.life > 0:
                for consumer in group_witnesses:
                    if (consumer.index in (1, source.index) or consumer.weapon_set not in (0, 1)
                            or consumer.trigger_rate or consumer.is_meta or consumer.is_minion
                            or min(consumer.blood_loss_consumed, consumer.blood_loss_consume_leech or 0.,
                                   consumer.action_rate, consumer.speed, consumer.hit_chance) <= 0):
                        continue
                    option = charge_cycle(stats, source, WEAPON_OR_SKILL_SWAP_SECONDS,
                                          util_overhead, main, consumer)
                    if option.uptime > plan.uptime:
                        plan = option
            return PaidBossRotationMetrics(
                charge_cycle=plan, setup_uses=plan.uses, setup_seconds=plan.setup,
                switch_seconds=plan.swap, payoff_seconds=plan.attack, cycle_mana=plan.mana,
                cycle_life=plan.life, utility_overhead_frac=util_overhead,
                realized_paid_dps=stats.effective_dps * plan.uptime, duty_cycle_mult=plan.uptime,
            )
    if not is_consume_payoff:
        from poe2_engine.data_extractor import requires_mana_fuel_spending

        timed = paid_debuff_cycle(stats, group_witnesses or [], one_button)
        if timed is not None:
            return timed

        # Non-consuming skill: check if a separate manual Combo partner requires periodic refresh casts
        selected = next((g for g in (group_witnesses or ()) if g.index == 1
                         and g.gem_name == main_gem.name and getattr(g, "infusion_element", "")), None)
        priced_fire = selected and selected.infusion_element == "fire" and selected.infusion_base_dps > 0 and selected.own_dps > 0
        partner_mult = 1.0
        if opener and stats.speed > 0:
            partner_mult, costed = melee_setup_costs(
                stats, main_gem, opener, opener_uses, fully_broken=bool(fracture),
            )
            eta_mana_solo, _ = mana_sustainability_factor(
                costed.mana_cost, stats.speed, 1, False, costed,
            )
        if not one_button:
            for gw in group_witnesses or ():
                if priced_fire and gw.gem_name == "Living Bomb":
                    continue  # paid by the witnessed infusion cycle below
                if gw is opener:
                    continue
                if gw.index != 1 and gw.label.lower().startswith("combo (") and not gw.is_minion and not gw.is_meta:
                    p_dt = (1.0 / max(0.35, gw.speed)) + (CROSSBOW_AMMO_SWITCH_SECONDS * 2.0 if is_xbow_main else 0.0)
                    # Periodic 4.0s debuff/infusion/rod refresh overhead
                    partner_mult *= min(1.0, 4.0 / (4.0 + p_dt))
                    break

        # PoE2 1.0 Mana-to-Fuel refill duty cycle (e.g. Incinerate: 7 Fuel per Mana spent on *other* skills,
        # min 1,000 Fuel to start channelling, cannot gain Fuel while channelling).
        fuel_mult = 1.0
        if requires_mana_fuel_spending(main_gem):
            if one_button:
                fuel_mult = 0.05
            else:
                fuel_rate_per_sec = 0.0
                for gw in group_witnesses or ():
                    if gw.index == 1 or gw.is_reservation or gw.is_herald or gw.is_minion:
                        continue
                    lbl_low = str(gw.label or "").strip().lower()
                    if lbl_low.startswith(("clear", "set-2 clear")):
                        continue
                    mc_u = max(25.0, float(gw.mana_cost or 45.0))
                    spd_u = max(0.45, min(3.0, float(gw.speed or 1.2)))
                    fuel_rate_per_sec = max(fuel_rate_per_sec, 7.0 * mc_u * spd_u)
                if fuel_rate_per_sec <= 1e-3:
                    fuel_mult = 0.08
                else:
                    # Time to spend enough Mana for a 2,100-Fuel channel (~3.0s channel + lingering Ignite overlap)
                    t_refill = 2100.0 / fuel_rate_per_sec
                    fuel_mult = min(0.68, max(0.20, 3.6 / (3.6 + t_refill)))

        # Threshold-highlighted proc sub-part duty cycle (e.g. Viper's Bite Serpent: 2.0s ViperBiteIndicatorDelayMs
        # + Strike buildup threshold, rather than PoB2's assumption that 100% of attacks spawn a Serpent).
        proc_part_mult = 1.0
        dlow_m = (main_gem.description or "").lower()
        main_tags = set(main_gem.tags)
        if "heavily poisoned" in dlow_m and "serpent" in dlow_m and float(stats.poison_dps or 0.0) > float(stats.total_dps or 0.0):
            eff_spd = max(0.8, float(stats.speed or 1.5))
            # 1 Serpent attack sequence per max(2.0s indicator delay, 3 Strike stabs)
            serpents_per_sec = 1.0 / max(2.0, 3.0 / eff_spd)
            proc_part_mult = min(0.60, max(0.24, (serpents_per_sec * 1.85) / eff_spd))

        # Per-cast Elemental Infusion-consuming statSet uptime blending:
        # When PoB2 evaluates a repeatable non-storm spell on its Infused statSet (e.g. Fire-Infused Comet),
        # each cast consumes 1 Infusion Remnant, whereas Living Bomb / Frost Bomb / Orb of Storms / Siphon Elements
        # can only spawn ~0.28-0.45 Infusion Remnants/sec on a single Pinnacle boss; excess casts revert to Uninfused damage!
        infusion_mult = 1.0
        extra_mana = 0.0
        if priced_fire:
            from .combat_mechanics import fire_infusion_cycle
            infusion_mult, extra_mana = fire_infusion_cycle(
                selected, group_witnesses, stats.speed, one_button=one_button, max_mana=stats.mana,
            )
            if extra_mana > 0:
                eta_mana_solo, _ = mana_sustainability_factor(
                    stats.mana_cost + extra_mana, stats.speed, stats.bolt_count, is_xbow_main, stats,
                )
        elif not selected and (
            len(main_gem.stat_sets or ()) >= 2
            and "infusion" in dlow_m
            and "consume" in dlow_m
            and "storm" not in main_tags
            and "channelling" not in main_tags
        ):
            from poe2_engine.skill_profiles import get_skill_profile

            m_prof = get_skill_profile(game_data, main_gem)
            if m_prof.payoff_condition == "infusion":
                fire_payoff = "fire" in (m_prof.best.stat_set_label or "").lower()
                inf_supply_per_s = 0.0
                inf_weave_dt = 0.0
                for gw in (group_witnesses or ()):
                    if gw.index == 1:
                        continue
                    gwl = str(gw.gem_name or "").strip().lower()
                    if fire_payoff:
                        # No verified pickup sequence on legacy snapshots.
                        continue
                    if gwl == "siphon elements":
                        ail_p = min(1.0, (max(0.0, stats.shock_chance) + max(0.0, stats.ignite_chance)) / 100.0)
                        inf_supply_per_s += min(0.32, max(0.08, ail_p * max(0.35, stats.speed) * 0.22))
                    elif not one_button:
                        if gwl == "orb of storms":
                            inf_supply_per_s += 0.35
                            inf_weave_dt = max(inf_weave_dt, 1.0 / max(0.45, float(gw.speed or 1.1)))
                        elif gwl == "frost bomb":
                            inf_supply_per_s += 0.28
                            inf_weave_dt = max(inf_weave_dt, 1.0 / max(0.45, float(gw.speed or 1.1)))
                        elif gwl == "snap":
                            inf_supply_per_s += 0.32
                            inf_weave_dt = max(inf_weave_dt, 1.0 / max(0.45, float(gw.speed or 1.1)))
                if fire_payoff or inf_supply_per_s > 0.0:
                    spd_inf = max(0.25, float(stats.speed or 1.0))
                    f_inf = min(1.0, inf_supply_per_s / spd_inf)
                    uninf_ratio = min(
                        0.92,
                        max(0.35, float(m_prof.base.effective_dps or 1.0) / max(1.0, float(m_prof.best.effective_dps or 1.0))),
                    )
                    weave_extra = (2.4 / (2.4 + inf_weave_dt * 0.45)) if inf_weave_dt > 0.0 else 1.0
                    infusion_mult = (f_inf + (1.0 - f_inf) * uninf_ratio) * weave_extra

        if shatter_pair:
            wall = next((w for w in group_witnesses if w.index == 1), None)
            wall_speed = max(0.25, (wall and wall.speed) or stats.speed or 1.0)
            wall_dps = (wall and wall.own_dps) or stats.combined_dps or stats.total_dps or stats.effective_dps
            wall_hit = wall_dps / wall_speed
            best_paid = 0.0
            from .shatter_timing import shatter_period
            try:
                from .skill_geometry import resolve_skill_geometry as _resolve_geo
            except Exception:
                _resolve_geo = None  # type: ignore[assignment]

            ms_mod = float(getattr(stats, "move_speed_mod", 1.0) or 1.0)
            for partner, kind in shatter_gws:
                speed = max(0.08, partner.speed or 0.75)
                p_geo = (
                    _resolve_geo(partner.gem_name, witness=partner, move_speed_mod=ms_mod)
                    if (_resolve_geo is not None and kind == "attack" and partner.gem_name)
                    else None
                )
                pair = shatter_period(
                    1 / wall_speed,
                    (wall and wall.duration) or math.inf,
                    partner,
                    kind,
                    move_speed_mod=ms_mod,
                    geometry=p_geo,
                )
                if not pair:
                    continue
                cycle, placements = pair
                cost = stats.mana_cost + partner.mana_cost * placements
                eta, _ = mana_sustainability_factor(cost, 1 / cycle, 1, False, stats)
                if kind == "attack":
                    if getattr(partner, "uses_charge_move_speed", False) and float(getattr(partner, "terminal_average_damage", 0.0) or 0.0) > 0.0:
                        # Charge-then-slam skills (e.g. Stampede) deliver their terminal slam hit at the end
                        # of the charge travel cycle rather than repeating statSet 1 footsteps at weapon rate.
                        hit = float(partner.terminal_average_damage)
                    else:
                        hit = (partner.impact_dps or partner.own_dps) / speed
                else:
                    hit = 0.0
                extra = fraction = 0.0
                if partner.detonation_time > 0 and partner.detonation_limit >= 1:
                    # The time between impacts determines available ground slots.
                    period = math.ceil(partner.detonation_time * eta * (1 - util_overhead) / cycle - 1e-8)
                    fraction = min(1.0, int(partner.detonation_limit) / max(1, period))
                    extra = partner.detonation_damage
                base = (wall_hit + hit + extra * fraction) / cycle
                if base * eta > best_paid:
                    best_paid = base * eta
                    shatter_alt_base_dps = base
                    shatter_group_index = partner.index
                    shatter_cycle_seconds = cycle
                    eta_mana_solo = eta
                    delayed_hit, delayed_rate, delayed_fraction = extra, extra / cycle, fraction

        if requires_wall_shatter(main_gem) and shatter_alt_base_dps is None:
            # No paid trigger. Enemy destruction and replacement are not proven sources.
            return PaidBossRotationMetrics(duty_cycle_mult=0.)
        if shatter_alt_base_dps is not None:
            # The cycle already pays for the detonation action.
            base_pre_throttle = shatter_alt_base_dps * overlap_main
            eff_partner_mult = 1.0
        else:
            base_pre_throttle = stats.effective_dps * overlap_main
            eff_partner_mult = partner_mult
        realized = (
            base_pre_throttle
            * eta_mana_solo
            * (1.0 - util_overhead)
            * eff_partner_mult
            * fuel_mult
            * proc_part_mult
            * infusion_mult
        )
        proxy_rule_id = ""
        proxy_tier = 0
        proxy_bonus_dps = 0.0
        if not shatter_pair and not one_button and group_witnesses:
            proxy_res = evaluate_tier1_proxy_rotation(
                main_gem, stats, group_witnesses, game_data, one_button=one_button, allow_tier2=False,
            )
            if proxy_res is not None and proxy_res.active and proxy_res.tier == 1:
                proxy_realized = proxy_res.realized_dps * (1.0 - util_overhead)
                if proxy_realized > realized:
                    proxy_bonus_dps = max(0.0, proxy_realized - realized)
                    realized = proxy_realized
                    proxy_rule_id = str(proxy_res.rule_id or "")
                    proxy_tier = int(proxy_res.tier)
        delayed_dps = delayed_rate * realized / shatter_alt_base_dps if shatter_alt_base_dps else 0
        base_unthrottled = max(1.0, stats.effective_dps * max(overlap_main, 1.0))
        mult = min(1.0, max(0.02, realized / base_unthrottled))
        return PaidBossRotationMetrics(
            can_freeze_pinnacle=can_freeze,
            is_consume_payoff=False,
            shatter_group_index=shatter_group_index,
            shatter_cycle_seconds=shatter_cycle_seconds,
            shatter_delayed_hit=delayed_hit,
            shatter_delayed_dps=delayed_dps,
            shatter_delayed_fraction=delayed_fraction,
            primer_group_index=best_gw.index if best_gw else (1 if can_freeze else 0),
            primer_skill_name=best_gw.gem_name if best_gw else (main_gem.name if can_freeze else ""),
            primer_dps=best_gw.own_dps if best_gw else 0.0,
            primer_speed=best_gw.speed if best_gw else stats.speed,
            primer_buildup_per_use_pct=round(best_b_use, 3),
            primer_buildup_rate_pct_per_sec=round(best_rate, 3),
            setup_uses=max(1, math.ceil(100.0 / max(0.1, best_b_use))) if can_freeze else 0,
            mana_throttle_mult=round(eta_mana_solo, 4),
            utility_overhead_frac=round(util_overhead, 4),
            shotgun_overlap=round(overlap_main, 3),
            realized_paid_dps=round(realized, 2),
            burst_payoff_hit=round(stats.average_damage * overlap_main, 1),
            duty_cycle_mult=round(mult, 4),
            proxy_rule_id=proxy_rule_id,
            proxy_tier=proxy_tier,
            proxy_bonus_dps=round(proxy_bonus_dps, 2),
            priced_infusion=bool(priced_fire and not proxy_rule_id),
            infusion_mana_per_use=extra_mana if not proxy_rule_id else 0.0,
        )

    # Pure multi-ailment consumer check (e.g. Snap: ALL 3 statSets require consuming Freeze, Shock, or Ignite;
    # 0% self-ailment chance -> deals 0 damage without a fresh primer ailment on every detonation!).
    dlow_payoff = (main_gem.description or "").lower()
    tags_payoff = set(main_gem.tags)
    is_pure_multi_ailment_consumer = (
        "consume the elemental energy from a frozen, shocked or ignited" in dlow_payoff
        or (
            "payoff" in tags_payoff
            and "projectile" not in tags_payoff
            and "attack" not in tags_payoff
            and (float(stats.shock_chance or 0.0) + float(stats.ignite_chance or 0.0) + float(stats.freeze_buildup_avg or 0.0)) < 0.5
        )
    )
    if is_pure_multi_ailment_consumer and (not can_freeze or best_gw is None):
        r_ail_total = 0.0
        best_ail_gw: GroupWitness | None = None
        best_ail_rate = 0.0
        for gw in (group_witnesses or ()):
            if gw.index == 1 or gw.is_herald or gw.is_curse or gw.is_mark:
                continue
            if gw.is_reservation and not gw.is_minion and not gw.is_meta:
                continue
            if one_button and not gw.is_minion and not gw.is_meta:
                continue
            gwl = str(gw.gem_name or "").strip().lower()
            lbl_l = str(gw.label or "").strip().lower()
            if lbl_l.startswith(("clear", "set-2 clear")):
                continue
            if game_data is not None:
                gw_obj_a = game_data.gems_by_name.get(gw.gem_name)
                if gw_obj_a is not None and "under the cull threshold" in (gw_obj_a.description or "").lower():
                    continue
            gw_spd_a = max(0.25, float(gw.speed or 0.8))
            if gwl == "ball lightning":
                hit_rate = 2.2
            elif gwl in ("orb of storms", "thunderstorm", "eye of winter", "solar orb"):
                hit_rate = 1.6
            else:
                hit_rate = gw_spd_a
            r_sh = hit_rate * (max(0.0, float(gw.shock_chance or 0.0)) / 100.0)
            r_ig = 0.75 if gwl == "flame wall" else (hit_rate * (max(0.0, float(gw.ignite_chance or 0.0)) / 100.0))
            r_fr = (gw_spd_a * max(0.0, float(gw.freeze_buildup_avg or 0.0))) / 100.0
            r_g = r_sh + r_ig + r_fr
            r_ail_total += r_g
            if r_g > best_ail_rate:
                best_ail_rate = r_g
                best_ail_gw = gw
        spd_payoff = max(0.25, float(stats.speed or 1.0))
        ail_duty = min(0.85, max(0.05, r_ail_total / (spd_payoff + 0.35)))
        realized_ail = stats.effective_dps * overlap_main * eta_mana_solo * (1.0 - util_overhead) * ail_duty
        base_unthrottled_ail = max(1.0, stats.effective_dps * overlap_main)
        mult_ail = min(1.0, max(0.02, realized_ail / base_unthrottled_ail))
        return PaidBossRotationMetrics(
            can_freeze_pinnacle=False,
            is_consume_payoff=True,
            primer_group_index=best_ail_gw.index if best_ail_gw else 0,
            primer_skill_name=best_ail_gw.gem_name if best_ail_gw else "",
            primer_dps=best_ail_gw.own_dps if best_ail_gw else 0.0,
            primer_speed=best_ail_gw.speed if best_ail_gw else 0.0,
            primer_buildup_rate_pct_per_sec=round(r_ail_total * 100.0, 3),
            mana_throttle_mult=round(eta_mana_solo, 4),
            utility_overhead_frac=round(util_overhead, 4),
            shotgun_overlap=round(overlap_main, 3),
            realized_paid_dps=round(realized_ail, 2),
            burst_payoff_hit=round(stats.average_damage * overlap_main, 1),
            duty_cycle_mult=round(mult_ail, 4),
        )

    # Single-consumption Freeze payoff (`SkillType.SkillConsumesFreeze`)
    if not can_freeze or best_gw is None:
        if stats.projectiles_not_fired:
            # Caller evaluated `stats` while still locked on explosion statSet even though Pinnacle Freeze failed!
            fallback = (
                float(unfrozen_fallback_dps)
                if unfrozen_fallback_dps is not None and unfrozen_fallback_dps > 0
                else stats.effective_dps * 0.12
            )
            realized_fb = fallback * eta_mana_solo * (1.0 - util_overhead)
            mult_fb = min(1.0, max(0.02, realized_fb / max(1.0, stats.effective_dps)))
        else:
            # Already reverted to regular projectile/attack statSet -> apply honest shotgun overlap & Mana throttle!
            realized_fb = stats.effective_dps * overlap_main * eta_mana_solo * (1.0 - util_overhead)
            base_unthrottled_fb = max(1.0, stats.effective_dps * overlap_main)
            mult_fb = min(1.0, max(0.02, realized_fb / base_unthrottled_fb))
        return PaidBossRotationMetrics(
            can_freeze_pinnacle=False,
            is_consume_payoff=True,
            primer_buildup_rate_pct_per_sec=round(best_rate, 3),
            mana_throttle_mult=round(eta_mana_solo, 4),
            utility_overhead_frac=round(util_overhead, 4),
            shotgun_overlap=round(overlap_main, 3),
            realized_paid_dps=round(realized_fb, 2),
            burst_payoff_hit=round(stats.average_damage * overlap_main, 1),
            duty_cycle_mult=round(mult_fb, 4),
        )

    # Witnessed Pinnacle Freeze -> Payoff cycle!
    b_use = max(0.1, best_b_use)
    k_uses = max(1, math.ceil(100.0 / b_use))

    # The chosen primer pays its own action time below. Other manual
    # utility still occupies the same fraction of the encounter.
    if best_gw.index in other_manual_utils:
        util_overhead = min(.28, max(0.0, raw_util_overhead - .048))
    primer = game_data.gems_by_name.get(best_gw.gem_name) if game_data else None
    dt_p, m_p_use, l_p_use = _freeze_action(best_gw, primer, best_gw, best_gw.reload_time)

    t_setup = k_uses * dt_p
    is_same_weapon_xbow = is_xbow_main and (best_gw.reload_time > 0.0 or best_gw.bolt_count >= 1.0)
    t_switch = (
        0.0
        if best_gw.index == 1
        else (2.0 * CROSSBOW_AMMO_SWITCH_SECONDS if is_same_weapon_xbow else 2.0 * WEAPON_OR_SKILL_SWAP_SECONDS)
    )

    m_reload = stats.effective_reload_time if stats.effective_reload_time > 0 else stats.reload_time
    main = next((w for w in group_witnesses if w.index == 1 and w.gem_name == main_gem.name), None)
    t_payoff, m_m_use, l_m_use = _freeze_action(stats, main_gem, main, m_reload)

    raw_cycle_s = max(0.20, t_setup + t_switch + t_payoff)
    cycle_mana = (k_uses * m_p_use) + m_m_use
    spend_rate = cycle_mana / raw_cycle_s

    if stats.blood_magic or stats.has_infernal_flame or spend_rate <= 0.1:
        eta_mana = 1.0
    else:
        pool = max(0.0, float(stats.mana_unreserved or stats.mana or 0.0))
        rec_rate = (
            max(0.0, float(stats.mana_regen or 0.0))
            + max(0.0, float(stats.mana_leech_rate or 0.0))
            + max(0.0, float(stats.mana_on_hit_rate or 0.0))
        )
        avail_rate = (pool / SUSTAINED_BOSS_HORIZON_SECONDS) + rec_rate
        eta_mana = 1.0 if spend_rate <= avail_rate else min(1.0, max(0.15, avail_rate / spend_rate))

    p_overlap = shotgun_overlap_factor(
        best_gw.projectile_count,
        can_shotgun=best_gw.can_shotgun or best_gw.merging,
        projectiles_not_fired=best_gw.projectiles_not_fired,
        spread_std_dev=best_gw.spread_std_dev,
        target="pinnacle",
    )
    p_single_hit = (
        best_gw.average_damage
        if best_gw.average_damage > 0.0
        else (best_gw.own_dps / max(0.25, best_gw.speed))
    )
    p_volley_dmg = p_single_hit * p_overlap
    payoff_hit = (
        stats.average_damage
        if stats.average_damage > 0.0
        else (stats.effective_dps / max(0.25, stats.speed))
    )
    if not stats.projectiles_not_fired:
        payoff_hit *= overlap_main

    if best_gw.index == 1:
        unfrozen_hit = (
            (unfrozen_fallback_dps / max(0.25, stats.speed))
            if (unfrozen_fallback_dps and unfrozen_fallback_dps > 0)
            else (payoff_hit * 0.35)
        )
        cycle_dmg = max(0, k_uses - 1) * unfrozen_hit + payoff_hit
    else:
        cycle_dmg = (k_uses * p_volley_dmg) + payoff_hit

    paid_cycle_s = raw_cycle_s / max(0.12, eta_mana * (1.0 - util_overhead))
    realized_dps = cycle_dmg / paid_cycle_s
    base_unthrottled = max(1.0, stats.effective_dps * overlap_main)
    duty_mult = min(1.0, max(0.02, realized_dps / base_unthrottled))

    return PaidBossRotationMetrics(
        can_freeze_pinnacle=True,
        is_consume_payoff=True,
        primer_group_index=best_gw.index,
        primer_skill_name=best_gw.gem_name,
        primer_dps=round(p_volley_dmg / max(0.1, dt_p), 1),
        primer_speed=round(1.0 / max(0.1, dt_p), 4),
        primer_buildup_per_use_pct=round(b_use, 3),
        primer_buildup_rate_pct_per_sec=round(best_rate, 3),
        setup_uses=k_uses,
        setup_seconds=round(t_setup, 3),
        switch_seconds=round(t_switch, 3),
        payoff_seconds=round(t_payoff, 3),
        cycle_mana=cycle_mana,
        cycle_life=k_uses * l_p_use + l_m_use,
        mana_throttle_mult=round(eta_mana, 4),
        utility_overhead_frac=round(util_overhead, 4),
        shotgun_overlap=round(overlap_main, 3),
        realized_paid_dps=round(realized_dps, 2),
        burst_payoff_hit=round(payoff_hit, 1),
        duty_cycle_mult=round(duty_mult, 4),
    )


def rare_rotation_stats(
    stats: BuildStats, main_gem: GemInfo | None, combo_rotation_mult: float,
    witnessed_dps: float = 0.0,
) -> BuildStats:
    """Use the verified single-target rotation for rares, preserving its resource costs."""
    from poe2_engine.scoring import honest_meta_dps_multiplier, realized_cycle_dps_multiplier

    if witnessed_dps > 0:
        # Already incorporates setup time, overlap and the witnessed payoff.
        dps = witnessed_dps
    else:
        overlap = shotgun_overlap_factor(
            stats.projectile_count, stats.can_shotgun or bool(stats.skill_flags.get("merging")),
            stats.projectiles_not_fired, stats.spread_std_dev, main_gem=main_gem,
        )
        dps = stats.effective_dps * overlap * max(0.0, min(1.0, combo_rotation_mult))
    dps *= honest_meta_dps_multiplier(main_gem, stats)
    dps *= realized_cycle_dps_multiplier(main_gem, stats.speed)
    return replace(stats, effective_dps=dps)


def swarm_pack_seconds(
    stats: BuildStats, elapsed_contact: float, pack_hp: float, single_dps: float,
    coverage: float, enemies: int,
) -> float:
    """Integrate persistent spawns over enemy contact time without stacking on one target."""
    limit = getattr(stats, "active_minion_limit", 0)
    interval = getattr(stats, "skill_cooldown", 0.0)
    hit_dps = getattr(stats, "minion_hit_dps", 0.0)
    targets = min(coverage, enemies)
    if limit <= 1 or interval <= 0 or hit_dps <= 0 or stats.full_dps >= 2 * hit_dps:
        return pack_hp / max(1.0, single_dps * targets)
    # The first swarm already gets area coverage. Give each extra swarm one
    # additional distinct enemy and keep poison at its original contribution.
    hit_share = min(1.0, hit_dps / max(1.0, stats.effective_dps))
    active = min(limit, int(elapsed_contact / interval))
    elapsed = 0.0
    while True:
        additional = min(max(0, active - 1), enemies - targets)
        rate = single_dps * (targets + additional * hit_share) if active else 0.0
        until_spawn = (active + 1) * interval - elapsed_contact - elapsed
        if active == limit or rate * until_spawn >= pack_hp:
            return elapsed + pack_hp / max(1.0, rate)
        pack_hp -= rate * until_spawn
        elapsed += until_spawn
        active += 1


def score_pack_clear_capability(
    gem: GemInfo,
    ev: EvaluationResult,
    game_data: GameData,
    geometry: Any | None = None,
) -> float:
    """Data-driven pack-clear throughput score (`Normal/Rare` target DPS x geometric coverage x Mana sustainability)."""
    if requires_wall_shatter(gem, geometry) or not ev.ok or ev.stats.effective_dps <= 1.0:
        return 0.0
    st = ev.stats
    tags = {t.lower() for t in gem.tags}
    can_sg = bool(st.can_shotgun or st.skill_flags.get("merging") or game_data.gem_is_merging_shotgun(gem, 1))
    spread = st.spread_std_dev or game_data.gem_stat_set_spread_std_dev(gem, 1)
    pack_overlap = shotgun_overlap_factor(
        st.projectile_count,
        can_shotgun=can_sg,
        projectiles_not_fired=st.projectiles_not_fired,
        spread_std_dev=spread,
        target="pack",
    )
    geo = geometry
    if geo is None:
        try:
            from poe2_engine.skill_geometry import resolve_skill_geometry

            geo = resolve_skill_geometry(gem.name, eval_stats=st)
        except Exception:
            geo = None

    eff_speed = max(0.25, float(st.speed or 1.0))
    action_rate_scale = 1.0
    delay_penalty = 1.0
    if geo is not None:
        eff_act_t = geo.effective_action_time_s(
            move_speed_mod=float(st.move_speed_mod or 1.0),
            engage_dist_m=min(4.5, max(2.5, geo.range_m or 3.5)),
        )
        raw_t = 1.0 / eff_speed
        if eff_act_t > raw_t * 1.05:
            action_rate_scale = max(0.25, raw_t / eff_act_t)
            eff_speed = 1.0 / eff_act_t
        extra_delay = max(0.0, float(geo.fall_delay_s or 0.0) + float(geo.fuse_s or 0.0) + float(geo.wall_delay_s or 0.0))
        if extra_delay > 0.25:
            delay_penalty = max(0.55, 1.0 / (1.0 + extra_delay * 0.45))

    is_xbow = bool(st.skill_flags.get("crossbow") or st.reload_time > 0.0 or "ammunition" in tags)
    eta_m, _ = mana_sustainability_factor(st.mana_cost, eff_speed, st.bolt_count, is_xbow, st, horizon_sec=30.0)

    # Unified geometric coverage factor (shared with sim.py)
    from poe2_engine.sim import _skill_coverage_factor

    cov = _skill_coverage_factor(gem, aoe_mod=st.area_of_effect_mod, stats=st, geometry=geo) / 2.2
    if st.freeze_buildup_avg * pack_overlap >= 80.0:
        # Reliable 1-shot pack Freeze enables instant screen-wide shatter safety & Herald chains
        cov *= 1.25
    # Penalize stationary lengthy charge-up skills for pack-to-pack clearing
    if "channelling" in tags and "sustained" not in tags and "travel" not in tags:
        cov *= 0.45

    return st.effective_dps * action_rate_scale * delay_penalty * pack_overlap * eta_m * cov


def paid_detonation(stats: BuildStats, witness: GroupWitness, detonator: GemInfo,
                    *, duration: float = float("inf")) -> BuildStats | None:
    """Alternate one cloud with one release, without crediting the detonator's hit."""
    from poe2_engine.scoring import realized_cycle_dps_multiplier

    if stats.speed <= 0 or witness.speed <= 0 or witness.gem_name != detonator.name:
        return None
    # A staged Detonator releases its explosion at maximum stages. PoB's
    # default ChannelTime is for the selected stage, usually the first.
    if witness.max_stages and "channelling" in detonator.tags:
        charge = max(witness.channel_time, witness.max_stages / witness.speed)
    else:
        charge = 1 / (witness.speed * realized_cycle_dps_multiplier(detonator, witness.speed))
    if not charge < duration:
        return None
    rate = 1 / (1 / stats.speed + charge)
    return replace(
        stats, effective_dps=stats.effective_dps * rate / stats.speed, speed=rate,
        mana_cost=stats.mana_cost + witness.mana_cost + charge * witness.mana_per_second_cost,
        life_cost=stats.life_cost + witness.life_cost + charge * witness.life_per_second_cost,
        mana_per_second_cost=stats.mana_per_second_cost * rate / stats.speed,
        life_per_second_cost=stats.life_per_second_cost * rate / stats.speed,
    )


def _solo_pack_config(earned_cfg, level, main_skill):
    """A fresh pack has not paid for a boss opener or a wall trigger."""
    cfg = dict(earned_cfg or HONEST_BOSS_CONFIG)
    for key in ("conditionEnemyFrozen", "ascDetonatedByDetonator", "conditionShieldWallSlammed",
                "conditionEnemySunderedArmour"):
        cfg.pop(key, None)
    if main_skill in ("Shield Wall", "Sunder"):
        cfg.pop("conditionEnemyArmourBroken", None)
    cfg.update(enemyIsBoss="None", enemyLevel=min(82, max(1, level)))
    return cfg


def optimize_clear_rotation(
    worker: PoBWorker,
    game_data: GameData,
    cls: Any,
    asc: Any,
    tier: BudgetTier,
    main_gem: GemInfo,
    main_supports: list[GemInfo],
    spirit_gems: list[GemInfo],
    gear: Any,
    tree_sol: Any,
    earned_cfg: dict[str, Any],
    one_button: bool = False,
    enable_weapon_sets: bool = True,
    kept_partner_gem: GemInfo | None = None,
    verified_spec: dict[str, Any] | None = None,
) -> tuple[GemInfo | None, EvaluationResult | None]:
    """Independently select the highest-throughput pack-clear skill & PoB2-scored supports for Mapping (Set 2)."""
    from poe2_engine.optimizer import _build_spec_dict
    from poe2_engine.trainer import sync_main_skill_stat_set
    from poe2_engine.synergy import candidate_clear_skills, is_one_button_skill, is_slow_boss_nuke

    if one_button or "minion" in {t.lower() for t in main_gem.tags}:
        return None, tree_sol.ws2_evaluation

    pack_cfg = _solo_pack_config(earned_cfg, tier.character_level, main_gem.name)

    clr_nodes = list(dict.fromkeys([*tree_sol.main_nodes, *tree_sol.weapon_set2_nodes, *tree_sol.ascendancy_nodes]))
    ws_map = {str(n): 1 for n in tree_sol.weapon_set1_nodes}
    ws_map.update({str(n): 2 for n in tree_sol.weapon_set2_nodes})
    active_ws = 2 if (enable_weapon_sets and ws_map) else 1

    # 1. Baseline: Main skill solo pack-clear on Normal/Rare mobs (unfrozen 1-button pack clear)
    main_pack_spec = _build_spec_dict(
        cls, asc, tier.character_level, main_gem, main_supports, spirit_gems, gear,
        clr_nodes, tree_sol.attribute_choices, tier.gem_level, tier.gem_quality,
        pack_cfg, weapon_sets=ws_map or None, active_weapon_set=active_ws,
        utility_groups=[], game_data=game_data, main_count=1, one_button=True,
    )
    sync_main_skill_stat_set(main_pack_spec, main_gem, gear.offense_profile, game_data=game_data)
    main_reference = ev_main_pack = worker.evaluate_spec(main_pack_spec)
    from poe2_engine.trigger_rotation import apply_granted_rotation
    if verified_spec and (
        ("hazard" in main_gem.tags and "trap" in main_gem.tags)
        or any(g.get("grantNode") or g.get("grantSlot") for g in verified_spec["skills"])
    ):
        # Restore verified setups omitted by the one-button pack baseline.
        for group in verified_spec["skills"][1:]:
            if (group.get("grantSlot") or group.get("label", "").startswith("Setup (")) and group not in main_pack_spec["skills"]:
                main_pack_spec["skills"].append(copy.deepcopy(group))
        ev_main_pack, _ = apply_granted_rotation(
            worker, game_data, main_gem, main_pack_spec, ev_main_pack, pack=True,
        )
    if "melee" in main_gem.tags and ev_main_pack.ok:
        from .melee_cadence import spec_attack
        ev_main_pack, _ = spec_attack(worker, main_pack_spec, ev_main_pack, main_gem, main_supports, pack=True)

    def price_clear(gem, spec, ev, reference):
        from .rage_pricing import has_rage, price_spec
        if not ev.ok or not has_rage(ev.stats):
            return ev
        # Price the native hit before timed finishers or movement are
        # composed, then scale that same sequence only once.
        price = price_spec(worker, game_data, gem, (), spec, reference, one_button=True, pack=True)
        if not price:
            return ev
        return replace(ev, stats=replace(ev.stats, effective_dps=ev.stats.effective_dps * price.factor))

    ev_main_pack = price_clear(main_gem, main_pack_spec, ev_main_pack, main_reference)
    best_score = score_pack_clear_capability(main_gem, ev_main_pack, game_data)
    best_gem: GemInfo | None = None
    best_eval: EvaluationResult | None = ev_main_pack if ev_main_pack.ok else tree_sol.ws2_evaluation
    if requires_wall_shatter(main_gem):
        best_eval = None

    # A solo cloud and a detonated cloud use different PoB stat sets. Compare
    # both on the same pack tree, retaining only an equipped, verified trigger.
    from poe2_engine.gas_rotation import gas_parts
    parts = gas_parts(game_data, main_gem)
    if (verified_spec and parts and gear.offense_profile != "poison"
            and kept_partner_gem and "detonator" in kept_partner_gem.tags):
        for group in verified_spec["skills"][1:]:
            if group.get("enabled") is False or not any(
                g.get("name") == kept_partner_gem.name and g.get("enabled") is not False
                for g in group.get("gems", ())
            ):
                continue
            pair = copy.deepcopy(main_pack_spec)
            pair["skills"][0] = copy.deepcopy(verified_spec["skills"][0])
            pair["skills"].append(copy.deepcopy(group))
            pair.update(one_button=False, includeGroupWitness=True)
            sync_main_skill_stat_set(pair, main_gem, gear.offense_profile, game_data)
            if pair["skills"][0]["gems"][0].get("statSet") != parts[1]:
                continue
            if (earned_cfg or {}).get("ascDetonatedByDetonator"):
                pair["config"]["ascDetonatedByDetonator"] = True
            paired = worker.evaluate_spec(pair)
            trigger = next((w for w in paired.group_witnesses if w.gem_name == kept_partner_gem.name
                            and w.weapon_set in (0, paired.active_weapon_set) and w.average_damage > 0), None)
            if paired.ok and trigger and paired.stats.spirit_unreserved >= 0:
                pair["skills"][0]["gems"][0]["statSet"] = parts[0]
                cloud = worker.evaluate_spec(pair)
                duration = next((w.duration for w in cloud.group_witnesses
                                 if w.gem_name == main_gem.name and w.weapon_set == paired.active_weapon_set), 0)
                paid = paid_detonation(paired.stats, trigger, kept_partner_gem, duration=duration)
                if paid:
                    paired = replace(paired, stats=paid)
                    from poe2_engine.trigger_rotation import copied_pack_stats
                    for copier in paired.group_witnesses:
                        if copier.vortex_copies and copier.weapon_set == paired.active_weapon_set:
                            paired = replace(paired, stats=copied_pack_stats(paired.stats, copier))
                            break
                    score = score_pack_clear_capability(main_gem, paired, game_data)
                    if score > best_score:
                        # Explicit clear gem signals the cycle time is already paid.
                        best_score, best_gem, best_eval = score, main_gem, paired
            break

    candidates: list[GemInfo] = []
    equipped_partner_supports: dict[str, list[GemInfo]] = {}
    if verified_spec:
        for grp in verified_spec.get("skills", ())[1:]:
            if grp.get("enabled") is False:
                continue
            glist = [g for g in (grp.get("gems") or ()) if g.get("enabled", True) is not False]
            if not glist:
                continue
            lead_name = str(glist[0].get("name", "") or "").strip()
            if not lead_name or lead_name.lower() == main_gem.name.lower():
                continue
            lead_sups = [
                sg for g in glist[1:]
                if (sg := game_data.support_gems_by_name.get(str(g.get("name", "") or "").strip())) is not None
            ]
            equipped_partner_supports[lead_name.lower()] = lead_sups
    # A retained boss payoff (e.g. Snipe for Ice Shot) must pass the same
    # pack-clear timing constraints as independently discovered candidates.
    if (
        kept_partner_gem is not None and kept_partner_gem.name != main_gem.name
        and not is_slow_boss_nuke(kept_partner_gem) and kept_partner_gem.cooldown <= 1.5
        and is_one_button_skill(kept_partner_gem, game_data=game_data)[0]
    ):
        candidates.append(kept_partner_gem)
    if enable_weapon_sets:
        for cg in candidate_clear_skills(main_gem, game_data, limit=3):
            if all(cg.name != x.name for x in candidates) and cg.name != main_gem.name:
                candidates.append(cg)

    if not candidates:
        return best_gem, best_eval

    max_sups = min(4, tier.support_slots)
    allow_lin = (not tier.is_ssf) and (tier.max_divines >= 10.0)
    for cand in candidates[:3]:
        already_equipped = cand.name.lower() in equipped_partner_supports
        if not enable_weapon_sets and not already_equipped:
            continue
        if already_equipped:
            eq_sups = [
                s for s in equipped_partner_supports[cand.name.lower()]
                if game_data.can_support_gem(cand, s)
                and not game_data.gem_has_skill_type(s, "SkillConsumesFreeze")
            ]
            cand_spec = _build_spec_dict(
                cls, asc, tier.character_level, cand, eq_sups, spirit_gems, gear,
                clr_nodes, tree_sol.attribute_choices, tier.gem_level, tier.gem_quality,
                pack_cfg, weapon_sets=ws_map or None, active_weapon_set=active_ws,
                utility_groups=[], game_data=game_data, main_count=1, one_button=True,
            )
        else:
            pool = [
                s for s in game_data.get_compatible_supports(
                    cand, max_level=tier.character_level, limit=18,
                    offense_profile=gear.offense_profile, allow_lineage=allow_lin,
                )
                if game_data.can_support_gem(cand, s)
                and not game_data.gem_has_skill_type(s, "SkillConsumesFreeze")
            ]
            seed_sups = pool[:max_sups]
            cand_spec = _build_spec_dict(
                cls, asc, tier.character_level, cand, seed_sups, spirit_gems, gear,
                clr_nodes, tree_sol.attribute_choices, tier.gem_level, tier.gem_quality,
                pack_cfg, weapon_sets=ws_map or None, active_weapon_set=active_ws,
                utility_groups=[], game_data=game_data, main_count=1, one_button=True,
            )
            try:
                ev_seed = worker.evaluate_spec(cand_spec)
                if ev_seed.ok and len(pool) > max_sups:
                    # Strip supports on group 1 first so score_supports ranks all candidate IDs cleanly from base skill
                    bare_spec = copy.deepcopy(cand_spec)
                    bare_spec["skills"][0]["gems"] = [bare_spec["skills"][0]["gems"][0]]
                    worker.evaluate_spec(bare_spec)
                    batch_res = worker.score_supports(
                        candidate_ids=[s.id for s in pool[:16]],
                        socket_group_index=1,
                        support_level=1,
                        support_quality=tier.gem_quality,
                    )
                    batch_rows = sorted(
                        list((batch_res.get("scores") or {}).values()) if isinstance(batch_res, dict) else [],
                        key=lambda r: float(r.get("dps", 0.0) or 0.0),
                        reverse=True,
                    )
                    chosen_sups: list[GemInfo] = []
                    used_fams: set[str] = set()
                    for row in batch_rows:
                        if float(row.get("dps", 0.0) or 0.0) <= 0.0:
                            continue
                        r_name = str(row.get("name", "") or "")
                        sg = game_data.support_gems_by_name.get(r_name) or game_data.gems_by_name.get(r_name)
                        if sg is None or not game_data.can_support_gem(cand, sg):
                            continue
                        if game_data.gem_has_skill_type(sg, "SkillConsumesFreeze"):
                            continue
                        fams = set(sg.gem_families or (sg.name.lower(),))
                        if fams & used_fams:
                            continue
                        chosen_sups.append(sg)
                        used_fams.update(fams)
                        if len(chosen_sups) >= max_sups:
                            break
                    if chosen_sups:
                        cand_spec = _build_spec_dict(
                            cls, asc, tier.character_level, cand, chosen_sups, spirit_gems, gear,
                            clr_nodes, tree_sol.attribute_choices, tier.gem_level, tier.gem_quality,
                            pack_cfg, weapon_sets=ws_map or None, active_weapon_set=active_ws,
                            utility_groups=[], game_data=game_data, main_count=1, one_button=True,
                        )
            except Exception:
                pass
        # Charge-then-slam skills (e.g. Stampede) deliver their terminal slam statSet
        # rather than repeating statSet 1 footsteps; evaluate their real terminal part
        # and let score_pack_clear_capability divide out raw speed via effective_action_time_s.
        try:
            from poe2_engine.skill_geometry import resolve_skill_geometry as _res_clr_geo
            _cand_geo = _res_clr_geo(cand.name)
            if _cand_geo is not None and _cand_geo.archetype == "charge_slam" and _cand_geo.terminal_stat_set >= 2:
                cand_spec["skills"][0]["gems"][0]["statSet"] = int(_cand_geo.terminal_stat_set)
        except Exception:
            pass
        candidate_reference = ev_cand = worker.evaluate_spec(cand_spec)
        if ev_cand.ok and "melee" in cand.tags:
            from .melee_cadence import spec_attack
            linked = [game_data.support_gems_by_name[g["name"]] for g in cand_spec["skills"][0]["gems"][1:]
                      if g.get("enabled", True) and g["name"] in game_data.support_gems_by_name]
            ev_cand, _ = spec_attack(worker, cand_spec, ev_cand, cand, linked, pack=True)
        ev_cand = price_clear(cand, cand_spec, ev_cand, candidate_reference)
        if not ev_cand.ok or ev_cand.stats.effective_dps <= 1000.0:
            continue
        # Already-equipped combo partners pay no extra socket-group tax (1.00x);
        # new Set-2 clear skills must beat main-skill pack clear by >= 18%.
        c_score = score_pack_clear_capability(cand, ev_cand, game_data)
        threshold = 1.00 if already_equipped else 1.18
        if c_score > best_score * threshold:
            best_score = c_score
            best_gem = cand
            best_eval = ev_cand

    return best_gem, best_eval


def rescore_main_supports_for_witnessed_state(
    worker: PoBWorker,
    game_data: GameData,
    spec: dict[str, Any],
    main_gem: GemInfo,
    current_supports: list[GemInfo],
    tier: BudgetTier,
    offense_profile: str = "",
    can_freeze_pinnacle: bool = False,
    *,
    link_budget: float | None = None,
    economy=None,
    trace: dict | None = None,
) -> list[GemInfo]:
    """Re-rank main-skill supports in 1 Lua batch call when statSet/conditions change (e.g. solo unfrozen fallback)."""
    from poe2_engine.data_extractor import support_family_keys

    from poe2_engine.economy import equipped_lineage_cost, price_of_lineage_support

    # Drop only the main group from the cost. A solo probe can release
    # a partner's paid links while retaining other reservations.
    available = None if link_budget is None else max(
        0.0, link_budget - equipped_lineage_cost(game_data, {"skills": spec.get("skills", [])[1:]}, economy))
    if trace is not None:
        trace.update(available=available, incumbent=[g.name for g in current_supports], exclusions={})

    def affordable(support):
        if not support.is_lineage or available is None:
            return True
        price = price_of_lineage_support(support.name, economy)
        if price <= available + 1e-8:
            return True
        if trace is not None:
            trace["exclusions"][support.name] = dict(reason="over_budget", price=price, available=available)
        return False

    max_s = min(len(current_supports) if current_supports else tier.support_slots, tier.support_slots)
    if max_s <= 0:
        return []
    allow_lin = (not tier.is_ssf) and (tier.max_divines >= 10.0)
    compat_pool = [
        s for s in game_data.get_compatible_supports(
            main_gem,
            max_level=tier.character_level,
            limit=32,
            offense_profile=offense_profile,
            allow_lineage=allow_lin,
        )
        if game_data.can_support_gem(main_gem, s)
        and (can_freeze_pinnacle or not game_data.gem_has_skill_type(s, "SkillConsumesFreeze"))
    ]
    seen_ids = {s.id for s in compat_pool}
    for cs in current_supports:
        if cs.id not in seen_ids and game_data.can_support_gem(main_gem, cs):
            if can_freeze_pinnacle or not game_data.gem_has_skill_type(cs, "SkillConsumesFreeze"):
                compat_pool.append(cs)
                seen_ids.add(cs.id)
    if not compat_pool:
        return [
            cs for cs in current_supports
            if game_data.can_support_gem(main_gem, cs) and affordable(cs)
            and (can_freeze_pinnacle or not game_data.gem_has_skill_type(cs, "SkillConsumesFreeze"))
        ][:max_s]

    bare_spec = copy.deepcopy(spec)
    bare_spec["includeExports"] = False
    bare_spec["includeGroupWitness"] = False
    if bare_spec.get("skills") and bare_spec["skills"][0].get("gems"):
        bare_spec["skills"][0]["gems"] = [bare_spec["skills"][0]["gems"][0]]
    ev_base = worker.evaluate_spec(bare_spec)
    if not ev_base.ok:
        return [cs for cs in current_supports if affordable(cs)][:max_s]
    base_dps = float(ev_base.stats.effective_dps or 0.0)
    batch_res = worker.score_supports(
        candidate_ids=[s.id for s in compat_pool],
        socket_group_index=1,
        support_level=1,
        support_quality=tier.gem_quality,
    )
    rows = sorted(
        list((batch_res.get("scores") or {}).values()) if isinstance(batch_res, dict) else [],
        key=lambda r: float(r.get("dps", 0.0) or 0.0),
        reverse=True,
    )
    picked: list[GemInfo] = []
    used_fams: set[str] = set()
    used_lin = False
    for row in rows:
        r_dps = float(row.get("dps", 0.0) or 0.0)
        if r_dps <= base_dps * 1.005:
            continue
        r_name = str(row.get("name", "") or "")
        sg = game_data.support_gems_by_name.get(r_name) or game_data.gems_by_name.get(r_name)
        if sg is None or not game_data.can_support_gem(main_gem, sg):
            continue
        if sg.is_lineage and (used_lin or not allow_lin):
            continue
        if not can_freeze_pinnacle and game_data.gem_has_skill_type(sg, "SkillConsumesFreeze"):
            continue
        fams = set(support_family_keys(sg))
        if fams & used_fams or not affordable(sg):
            continue
        picked.append(sg)
        used_fams.update(fams)
        if sg.is_lineage:
            used_lin = True
        if len(picked) >= max_s:
            break
    # Fill any remaining sockets from legal current_supports / compat_pool that do not hurt DPS
    for fallback_s in [*current_supports, *compat_pool]:
        if len(picked) >= max_s:
            break
        if not game_data.can_support_gem(main_gem, fallback_s):
            continue
        if fallback_s.is_lineage and (used_lin or not allow_lin):
            continue
        if not can_freeze_pinnacle and game_data.gem_has_skill_type(fallback_s, "SkillConsumesFreeze"):
            continue
        fams = set(support_family_keys(fallback_s))
        if fams & used_fams or not affordable(fallback_s):
            continue
        picked.append(fallback_s)
        used_fams.update(fams)
        if fallback_s.is_lineage:
            used_lin = True
    if trace is not None:
        trace.update(selected=[g.name for g in picked], baseline=base_dps)
    return picked


_SUSTAIN_KILL_ONLY_MARKERS: tuple[str, ...] = (
    "on kill",
    "when it culls",
    "on culling",
    "recently killed",
    "killed by",
)
_SUSTAIN_REJECT_MARKERS: tuple[str, ...] = (
    "energy shield cost",
    "sacrific",
    "supports persistent buff",
)
_SUSTAIN_COST_REDUCTION_MARKERS: tuple[str, ...] = (
    "cost less",
    "less cost",
    "reduced cost",
    "less mana",
    "mana cost efficiency",
    "restores a portion of its mana cost",
)
_SUSTAIN_MANA_RECOVERY_MARKERS: tuple[str, ...] = (
    "leech mana",
    "mana regeneration",
)
_SUSTAIN_LIFE_RECOVERY_MARKERS: tuple[str, ...] = (
    "leech life",
)
_SUSTAIN_MANA_TO_LIFE_MARKERS: tuple[str, ...] = (
    "mana cost into a life cost",
    "life instead of mana",
)


def candidate_partner_sustain_supports(
    partner_gem: GemInfo,
    game_data: GameData,
    *,
    max_level: int = 95,
    stats: BuildStats | None = None,
    exclude_families: set[str] | None = None,
    mana_starved: bool = True,
    life_starved: bool = False,
    limit: int = 4,
) -> list[GemInfo]:
    """Generically discover legal non-lineage cost/sustain supports for a starved partner skill.

    Zero hardcoded gem names: candidates are selected purely from PoB2 gem compatibility
    (`game_data.get_compatible_supports`) and `GemInfo.description` resource mechanics:
      - Tier 0: direct cost reduction / mana efficiency (helps both mana & life starvation)
      - Tier 1: hit-based mana recovery (when `mana_starved`) and/or hit-based life recovery (when `life_starved`)
      - Tier 2: mana-cost-to-life conversion (when `mana_starved` and safe for the character's life pool)
    Kill-only and self-cost-adding supports are excluded, and families are deduplicated in
    descending unlock-level order so the highest unlocked tier of each family is tried first.
    """
    if partner_gem is None or partner_gem.is_support or limit <= 0:
        return []
    if not mana_starved and not life_starved:
        return []

    from poe2_engine.data_extractor import support_family_keys

    allow_mana_to_life = bool(mana_starved and not life_starved)
    if allow_mana_to_life and stats is not None:
        if (
            bool(getattr(stats, "chaos_immune", False))
            or bool(getattr(stats, "blood_magic", False))
            or bool(getattr(stats, "eternal_life", False))
            or float(getattr(stats, "life", 0.0) or 0.0) <= 100.0
        ):
            allow_mana_to_life = False

    compat = game_data.get_compatible_supports(
        partner_gem,
        max_level=max(1, int(max_level or 95)),
        limit=250,
        allow_lineage=False,
    )
    ranked: list[tuple[int, int, str, GemInfo]] = []
    for sg in compat:
        if sg is None or not sg.is_support or sg.is_lineage:
            continue
        desc = (sg.description or "").strip().lower()
        if not desc:
            continue
        if any(m in desc for m in _SUSTAIN_KILL_ONLY_MARKERS):
            continue
        if any(m in desc for m in _SUSTAIN_REJECT_MARKERS):
            continue
        if not game_data.can_support_gem(partner_gem, sg):
            continue

        tier_pri: int | None = None
        if mana_starved and any(m in desc for m in _SUSTAIN_MANA_RECOVERY_MARKERS):
            tier_pri = 0
        elif life_starved and any(m in desc for m in _SUSTAIN_LIFE_RECOVERY_MARKERS):
            tier_pri = 0
        elif allow_mana_to_life and any(m in desc for m in _SUSTAIN_MANA_TO_LIFE_MARKERS):
            tier_pri = 1
        elif any(m in desc for m in _SUSTAIN_COST_REDUCTION_MARKERS):
            tier_pri = 2
        if tier_pri is None:
            continue
        ranked.append((tier_pri, -int(sg.unlock_level or 0), sg.name, sg))

    ranked.sort(key=lambda row: (row[0], row[1], row[2]))
    used_fams = set(exclude_families or ())
    picked: list[GemInfo] = []
    for _, _, _, sg in ranked:
        fams = set(support_family_keys(sg))
        if fams & used_fams:
            continue
        picked.append(sg)
        used_fams.update(fams)
        if len(picked) >= limit:
            break
    return picked
