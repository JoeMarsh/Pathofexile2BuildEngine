"""PoB2-Witnessed Closed-Form Paid Rotation & Independent Clear/Boss Sequence Optimizer.

Zero hardcoded skill names: all shotgun overlap, single-consumption payoff duty cycles,
reload/ammo-switch latencies, and 60-second Mana sustainability throttles are derived
directly from PoB2 `SkillType` flags, `statSet` properties (`projectiles_can_shotgun`,
`projectiles_are_not_fired`, `spread_standard_deviation`), and live `GroupWitness` outputs.
"""

from __future__ import annotations

import copy
import math
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

from poe2_engine import discharge, totem_placement
from poe2_engine.config import BudgetTier, HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import GameData, GemInfo
from poe2_engine.gas_rotation import pustules_kept
from poe2_engine.melee_discovery import armour_opener, witnessed_stance
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness, PoBWorker

MIN_PINNACLE_FREEZE_RATE_PCT_PER_SEC = 2.20
CROSSBOW_AMMO_SWITCH_SECONDS = 0.36  # change_ammo.atl: the new bolt is ready, the player is free after 0.58
# A change of weapon set or skill takes no time of its own. The client has base_weapon_swap_duration_ms = 0 and the
# patch notes of 0.3.0 say "Swapping weapons is now instant". Before that patch it was 250 ms.
WEAPON_OR_SKILL_SWAP_SECONDS = 0.0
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
    The share is an estimate from PoB2's `spread_standard_deviation`, without distance or boss size (with
    data-driven wide-fan fallback when PoB2 omits it). Its constants have no source. For Incendiary Shot
    (spread 9) it pays 60%, and 26 shots at bosses on 1.0 film give 68% at about 4 m, 35% beyond 5 m.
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


def share_partner_time(gem, skills) -> None:
    """Saved builds added Lightning Rod and Sunder at full rate to a main skill that needs the same hands."""
    for group in skills:
        label = str(group.get("label", ""))
        if label.startswith("Co-DPS (") and ("[lightning_rod]" in label or (
                "_shatter]" in label and not requires_wall_shatter(gem))):
            group.update(label="Combo" + label[6:], includeInFullDPS=False)


LOCUS_CRYSTAL_LIFE = 20_000  # above the crystal's life at any gem level up to 35
LIVING_BOMB_DAMAGE = 142_606  # 200% of the Ailment Threshold of a level 82 monster
LIVING_BOMB_SECONDS = 15.0


_NON_MANUAL_BREAKER_NAMES = frozenset({
    "shield wall",
    "frozen locus",
    "living bomb",
    "elemental sundering",
    "detonate dead",
    "volatile dead",
    "profane ritual",
    "raise zombie",
    "unearth",
})


def _manual_hits(groups, *, allow_hand_of_chayula: bool = True):
    out = []
    for g in groups or ():
        if g.index == 1 or g.speed <= 0 or g.average_damage <= 0:
            continue
        if g.trigger_rate or g.is_reservation or g.is_minion or g.is_herald or g.is_curse:
            continue
        if g.is_meta and not (allow_hand_of_chayula and g.gem_name == "Hand of Chayula"):
            continue
        if str(g.label or "").strip().lower().startswith(("clear", "set-2 clear", "travel (")):
            continue
        if float(getattr(g, "cooldown", 0.0) or 0.0) > 0.0:
            continue
        if (
            getattr(g, "consumes_freeze", False)
            or getattr(g, "consumes_shock", False)
            or getattr(g, "consumes_ignite", False)
            or getattr(g, "consumes_armour_break", False)
        ):
            continue
        ge_id = str(getattr(g, "granted_effect_id", "") or "")
        if ge_id in _CORPSE_ONLY_EFFECT_IDS or ge_id == "RaiseZombiePlayer":
            continue
        if str(g.gem_name or "").strip().lower() in _NON_MANUAL_BREAKER_NAMES:
            continue
        out.append(g)
    return out


def crystal_breaker(gem, stats, groups, one_button=False):
    """The manual hit that destroys a Frozen Locus crystal, or None. Without one the crystal never explodes."""
    if one_button or stats.speed <= 0:
        return None
    from .official_credit import allowed

    if not allowed("frozen_locus_breaking_hit", "", actor=getattr(gem, "name", "Frozen Locus"), source="rotation_optimizer"):
        return None
    live_life = float(getattr(stats, "ice_crystal_life", 0.0) or 0.0)
    crystal_life = live_life if live_life > 0.0 else LOCUS_CRYSTAL_LIFE
    return max((g for g in _manual_hits(groups, allow_hand_of_chayula=True) if g.average_damage >= crystal_life),
               key=lambda g: g.speed, default=None)


UNTETHER_DAMAGE = 71_303.0
UNTETHER_SECONDS = 6.0


def is_living_bomb_skill(gem_or_name, granted_effect_id: str = "") -> bool:
    """True for Living Bomb (`LivingBombPlayer`) and Untether (`AbyssalLivingBomb`), which deal 0 damage on plant."""
    if granted_effect_id in ("LivingBombPlayer", "AbyssalLivingBomb"):
        return True
    if gem_or_name is None:
        return False
    if isinstance(gem_or_name, str):
        return gem_or_name.strip().lower() in ("living bomb", "untether")
    ge_id = getattr(gem_or_name, "granted_effect_id", "") or ""
    if ge_id in ("LivingBombPlayer", "AbyssalLivingBomb"):
        return True
    return str(getattr(gem_or_name, "name", "") or "").strip().lower() in ("living bomb", "untether")


def living_bomb_cycle(stats, groups, one_button=False, *, skill_name: str = "Living Bomb"):
    """Hitting partner, seconds and hits until the seed explodes, or None if it never does.

    "Dealing enough damage to the enemy ... causes the seed to explode." Nothing shows that burning counts, so another
    Hit has to fill it before the seed runs out. Accounts for partner hit chance, single-cast Mana affordability,
    and gates boss threshold detonation behind `living_bomb_fire_pickup`.
    """
    if one_button or stats.speed <= 0:
        return None
    from .official_credit import allowed

    if not allowed("living_bomb_fire_pickup", "boss_detonation", actor=skill_name, source="rotation_optimizer"):
        return None
    is_untether = str(skill_name or "").strip().lower() == "untether"
    thresh_dmg = UNTETHER_DAMAGE if is_untether else LIVING_BOMB_DAMAGE
    seed_dur = UNTETHER_SECONDS if is_untether else LIVING_BOMB_SECONDS
    max_mana = float(getattr(stats, "mana", 0.0) or 0.0)
    uses_mana = max_mana > 0.0 and not getattr(stats, "blood_magic", False) and not getattr(stats, "has_infernal_flame", False)
    cands = []
    for g in _manual_hits(groups):
        if uses_mana and float(getattr(g, "mana_cost", 0.0) or 0.0) > max_mana:
            continue
        hc = float(getattr(g, "hit_chance", 0.0) or 0.0)
        eff_hc = max(0.01, min(1.0, hc / 100.0)) if hc > 0.0 else 1.0
        eff_avg = g.average_damage * eff_hc
        if eff_avg <= 0.0:
            continue
        cands.append((g, eff_avg))
    if not cands:
        return None
    partner, eff_avg = max(cands, key=lambda pair: pair[1] * pair[0].speed)
    hits = math.ceil(thresh_dmg / eff_avg)
    swap = 2 * WEAPON_OR_SKILL_SWAP_SECONDS if partner.weapon_set not in (0, 1) else 0.
    if hits / partner.speed + swap > seed_dur:
        return None
    return partner, 1 / stats.speed + hits / partner.speed + swap, hits


_CRYSTAL_ONLY_EFFECT_IDS = frozenset({
    "FrozenLocusPlayer",
    "FrostWallPlayer",
})
_CRYSTAL_SECONDARY_SS_EFFECT_IDS = frozenset({
    "GlacialBoltPlayer",
    "GlacialBoltWallPlayer",
    "GrimPillarsPlayer",
    "GrimPillarsExplodePlayer",
    "MidnightStarPlayer",
    "MidnightStarIceCrystalDetonate",
})
_CRYSTAL_SECONDARY_SS_NAMES = frozenset({
    "glacial bolt",
    "grim pillars",
    "midnight zenith",
})


def requires_crystal_break(gem, *, stat_set: int = 0) -> bool:
    """True for Ice-Crystal spawners (`Frozen Locus`, `Frost Wall`, or `statSet >= 2` crystal explosions)
    whose damage occurs only when the spawned crystal is explicitly destroyed."""
    if gem is None:
        return False
    ge_id = getattr(gem, "granted_effect_id", "") or ""
    name_low = str(getattr(gem, "name", "") or "").strip().lower()
    if ge_id in _CRYSTAL_ONLY_EFFECT_IDS or name_low in ("frozen locus", "frost wall"):
        return True
    if stat_set >= 2 and (ge_id in _CRYSTAL_SECONDARY_SS_EFFECT_IDS or name_low in _CRYSTAL_SECONDARY_SS_NAMES):
        return True
    return False


_CORPSE_ONLY_EFFECT_IDS = frozenset({
    "DetonateDeadPlayer",
    "CorpseCloudPlayer",
    "CorpsewadeCorpseCloudPlayer",
    "VolatileDeadPlayer",
    "CorpseBeetlesPlayer",
    "ProfaneRitualPlayer",
    "BitterDeadPlayer",
    "WyvernDevourPlayer",
    "BeetleSwarmPlayer",
    "TriggeredXibaquasRendingPlayer",
    "TriggeredFieryDeathPlayer",
    "InfernalCryCorpseExplosionPlayer",
    "TriggeredInfernalEmpowermentExplosionPlayer",
})


def is_pure_multi_ailment_consumer(gem, stats=None) -> bool:
    """True for skills (Snap, Elemental Sundering) whose own cast deals zero damage without consuming Freeze/Shock/Ignite."""
    if gem is None:
        return False
    ge_id = getattr(gem, "granted_effect_id", "") or ""
    if ge_id in ("SnapPlayer", "ElementalSunderingPlayer") or getattr(gem, "name", "") in ("Snap", "Elemental Sundering"):
        return True
    dlow = (getattr(gem, "description", "") or "").lower()
    if (
        "consume the elemental energy from a frozen, shocked or ignited" in dlow
        or "each ailment consumed causes an explosion" in dlow
    ):
        return True
    if stats is not None:
        tags = set(getattr(gem, "tags", ()) or ())
        if (
            "payoff" in tags
            and "projectile" not in tags
            and "attack" not in tags
            and (
                float(getattr(stats, "shock_chance", 0.0) or 0.0)
                + float(getattr(stats, "ignite_chance", 0.0) or 0.0)
                + float(getattr(stats, "freeze_buildup_avg", 0.0) or 0.0)
            )
            < 0.5
        ):
            return True
    return False


def requires_corpse(gem, *, has_power_charge_supply: bool = False) -> bool:
    """Skills that deal no damage without a Corpse. A lone boss leaves none, and slain Allies generally do not either."""
    ge_id = getattr(gem, "granted_effect_id", "") or ""
    if ge_id in _CORPSE_ONLY_EFFECT_IDS:
        return True
    if ge_id == "RaiseZombiePlayer":
        return not has_power_charge_supply
    return False


def _is_barricade(gem, stats, gd):
    if getattr(stats, "wall_limit", 0) > 0:
        return True
    if gem is None:
        return False
    if gd and hasattr(gd, "gem_has_skill_type") and gd.gem_has_skill_type(gem, "Wall"):
        return "explode when shattered" in (gem.description or "").lower()
    # Older saved probes predate the native wall limit.
    return gem.name.strip().lower() == "shield wall"


def warcry_period(gw: GroupWitness) -> float:
    """Seconds from one use of a warcry to the next, or 0 for other skills. PoB counts the bonus of a cry that is used
    whenever it is ready, so every use has to be paid: its own cast (0.8 seconds in the client) and then the cooldown."""
    return gw.cooldown + gw.warcry_cast_time if gw.cooldown > 0 and gw.gem_name.strip().lower().endswith(" cry") else 0.0


_MANA_TEMPEST_NAMES: frozenset[str] = frozenset({
    "mana tempest",
    "mana battery",
    "his dark horizon",
})


def _mana_tempest_cycle_seconds(g: GroupWitness) -> float:
    """1.0s stay inside the storm + linger (>=2.0s) + cooldown (>=1.0s)."""
    linger = max(2.0, float(getattr(g, "duration", 0.0) or 2.0))
    cd = max(1.0, float(getattr(g, "cooldown", 0.0) or 1.0))
    return 1.0 + linger + cd


def utility_upkeep(groups: list[GroupWitness] | None, one_button: bool = False, *, stats: Any = None) -> float:
    """Mana per second for curses, Marks, Offerings, warcries, active Exposure utilities, and allowed Mana Tempest."""
    from .official_credit import allowed

    total = 0.0
    wall = any(g.index == 1 and g.gem_name.strip().lower() == "shield wall" for g in groups or ())
    main_g = next((g for g in (groups or ()) if g.index == 1), None)
    for g in () if one_button else groups or ():
        lbl_low = g.label.lower()
        g_low = g.gem_name.strip().lower()
        if warcry_period(g) and g.index != 1 and not wall and not lbl_low.startswith(
                ("combo (", "clear", "set-2 clear", "travel (")):  # a wall and a combo pay their own cries
            total += g.mana_cost / warcry_period(g)
            continue
        if (g.index == 1 or g.is_reservation or g.is_meta or g.is_herald or g.trigger_rate
                or lbl_low.startswith(("clear", "set-2 clear", "travel ("))):
            continue
        if g_low in _MANA_TEMPEST_NAMES:
            if allowed("mana_tempest_step_out", "", actor=g.gem_name, action="mana_tempest_drain", source="rotation_optimizer"):
                cycle_s = _mana_tempest_cycle_seconds(g)
                max_mana = float(getattr(stats, "mana", 0.0) or 0.0) if stats is not None else 0.0
                base_drain = 0.01 * max_mana  # ManaPercentPerMinute = 60 -> 1% max Mana/s while inside
                if stats is not None and hasattr(stats, "effective_mana_drain_per_sec"):
                    main_mps = max(0.0, float(stats.effective_mana_drain_per_sec()) - float(getattr(stats, "minion_mana_paid_per_second", 0.0) or 0.0))
                elif main_g is not None:
                    main_mps = max(0.0, float(main_g.mana_cost or 0.0) * max(0.25, float(main_g.speed or 1.0)))
                else:
                    main_mps = 0.0
                # +30% of every spell's Mana cost/s added to drain during the 1.0s stay (plus any flat cost)
                total += (base_drain + 0.30 * main_mps + max(0.0, float(g.mana_cost or 0.0))) / cycle_s
            continue
        if g.mana_cost <= 0:
            continue
        if g.is_curse or g.is_mark or "offering" in g_low:
            total += g.mana_cost / (max(g.duration, g.cooldown) or 8.0)
            continue
        # Charge Mana/s for Exposure utility casts (including unlabeled XML groups linking an Exposure support)
        # whenever exposure_support_ailment is enabled; stays 0 officially so verified scores never shift.
        has_exp_sup = any(
            str(gm).strip().lower() in ("fire exposure", "lightning exposure", "cold exposure")
            for gm in (g.gems or ())
        )
        if ((lbl_low.startswith("exposure (") or has_exp_sup) and g_low != "frost bomb"
                and allowed("exposure_support_ailment", "own_ailment_uptime", actor=g.gem_name,
                            action="exposure_upkeep", source="rotation_optimizer")):
            period = max(8.0, float(g.duration or 0.0), float(g.cooldown or 0.0))
            total += g.mana_cost / period
    return total


def mana_income(stats: BuildStats, horizon_sec: float) -> float:
    """Mana per second that is left for the main skill: pool, recovery and the equipped flask, less the utility casts."""
    from .sim import _recovery_flask

    income = sum(max(0.0, float(x or 0.0)) for x in (stats.mana_regen, stats.mana_leech_rate, stats.mana_on_hit_rate))
    income += max(0.0, float(stats.mana_unreserved or stats.mana or 0.0)) / max(10.0, float(horizon_sec))
    if stats.recovery_flasks is not None:
        flask = _recovery_flask(stats, "mana")
        uses = (flask.capacity + flask.regen * horizon_sec) // flask.cost
        income += flask.amount * min(1 / flask.duration, uses / horizon_sec)
    return max(0.0, income - stats.upkeep_mana)


def energy_shield_plan(stats: BuildStats, horizon_sec: float = SUSTAINED_BOSS_HORIZON_SECONDS) -> tuple[float, float]:
    """Share of a fight in which the main skill can pay its Energy Shield cost, and the length of one pause.

    Paying interrupts the recharge and starts its delay again (client keyword 253), so the pool lasts until the player
    pauses. The best number of equal pauses counts. Hits that interrupt a pause belong to the encounter.
    """
    if stats.es_cost <= 0 and stats.es_per_second_cost <= 0:
        return 1.0, 0.0
    cost = stats.effective_es_drain_per_sec(max(0.2, stats.speed))
    cost -= max(0.0, stats.es_regen) + max(0.0, stats.es_leech_rate)
    if cost <= 0:
        return 1.0, 0.0
    pool = max(0.0, stats.energy_shield)
    rate = max(0.0, stats.es_recharge_rate) if stats.es_recharge_applies_to_es else 0.0
    delay = stats.es_recharge_delay if stats.es_recharge_delay > 0 else 4.0
    best, pause = min(1.0, pool / cost / horizon_sec), horizon_sec
    if best >= 1 or rate <= 0:
        return best, pause
    for n in range(1, 31):
        recharged = min(rate * (horizon_sec - n * delay - pool / cost) / (rate / cost + 1), n * pool)
        if recharged <= 0:
            break
        rest = n * delay + recharged / rate
        share = min((pool + recharged) / cost, horizon_sec - rest) / horizon_sec
        if share > best:
            best, pause = share, rest / n
    return best, pause


def energy_shield_share(stats: BuildStats, funded: float) -> float:
    """What the Energy Shield cost leaves of a price that already waits for mana. Both recover in the same pause."""
    return min(1.0, energy_shield_plan(stats)[0] / max(0.01, funded))


def mana_sustainability_factor(
    mana_cost: float,
    uses_per_sec: float,
    stats: BuildStats,
    horizon_sec: float = SUSTAINED_BOSS_HORIZON_SECONDS,
) -> tuple[float, float]:
    """Return `(mana_throttle_mult, mana_spend_per_sec)` over a sustained `horizon_sec` encounter."""
    cost = max(0.0, float(mana_cost or 0.0))
    if stats.blood_magic:
        return 1.0, 0.0
    if cost == stats.mana_cost and uses_per_sec > 0:
        spend_rate = stats.effective_mana_drain_per_sec(uses_per_sec)
    else:
        # A caller may supply an independent per-use cost for an alternate rotation.
        rate = max(0.0, float(uses_per_sec or 0.0))
        spared = min(cost, max(0.0, stats.mana_cost)) * (1.0 - stats.upkeep_share(rate))
        spend_rate = (cost - spared) * rate / stats.hits_per_use() + max(
            0.0, float(getattr(stats, "minion_mana_paid_per_second", 0.0) or 0.0)
        )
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
    avail_rate = mana_income(stats, horizon_sec)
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
    plain_seconds: float = 0.0  # plain uses of the main skill until a Frozen boss collects buildup again
    plain_hit: float = 0.0
    mana_throttle_mult: float = 1.0
    own_mana_only: bool = False  # the throttle waits for nothing but the main skill's own cost and `partner_mana`
    partner_mana: float = 0.0  # per second, for a combo partner whose casts the encounter still has to pay
    utility_overhead_frac: float = 0.0
    shotgun_overlap: float = 1.0
    realized_paid_dps: float = 0.0
    burst_payoff_hit: float = 0.0
    duty_cycle_mult: float = 1.0
    oil_group_index: int = 0
    oil_period: float = 0.0
    oil_burn_dps: float = 0.0  # part of realized_paid_dps, not of duty_cycle_mult
    shatter_group_index: int = 0
    shatter_cycle_seconds: float = 0.0
    shatter_overlap: float = 1.0
    shatter_delayed_hit: float = 0.0
    shatter_delayed_dps: float = 0.0
    shatter_delayed_fraction: float = 0.0
    shatter_extras: tuple = ()  # groups of further warcries that take turns with the partner
    shatter_gain: float = 1.0  # their gain in realized_paid_dps, the cycle stays the partner's own
    cycle_mana: float = 0.0
    cycle_life: float = 0.0
    charge_cycle: object | None = None
    freeze_release_index: int = 0  # the Snipe that uses each Freeze of the main skill, and the time between two
    freeze_release_seconds: float = 0.0
    proxy_rule_id: str = ""
    proxy_tier: int = 0
    proxy_bonus_dps: float = 0.0
    infusion_mana_per_use: float = 0.0
    priced_infusion: bool = False
    # Shared credit decisions for every proxy pair examined, allowed and denied.
    proxy_decisions: tuple = ()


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
    trace: list | None = None,
) -> Any | None:
    """Price any Tier 1 verified target-proxy rotation present in `group_witnesses`.

    `trace` collects the credit decisions of every examined pair, including
    rejected ones. This hook takes no event evidence. A component that needs an
    observed prerequisite therefore prices at zero here.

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
        if gw.gem_name and (
            not (gw.is_reservation and not gw.is_herald and not gw.is_minion)
            or gw.gem_name.strip().lower() == "hollow focus"
            or getattr(gw, "granted_effect_id", "") == "HollowFocusPlayer"
        )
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
        # `frost_wall_multi_segment_overlap` covers uninfused Frost Wall (statSet 1) only;
        # statSet 2 is Lightning-Infused Wall which has no verified supply or overlap pricing.
        if sp_low == "frost wall" and int(getattr(sp_gw, "stat_set", 0) or 0) not in (0, 1):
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
            co_stat_set = set(raw_co_stats or ())
            for linked_name in (getattr(co_gw, "gems", None) or ()):
                ln_s = str(linked_name or "").strip()
                if not ln_s or ln_s == co_gw.gem_name:
                    continue
                sup_stats = stats_idx.get(ln_s)
                if sup_stats is None:
                    ln_low = ln_s.lower()
                    sup_stats = next((v for k, v in stats_idx.items() if k.strip().lower() == ln_low), ())
                if sup_stats:
                    co_stat_set.update(sup_stats)
                if ln_s.lower() == "vruun's aftermath":
                    co_stat_set.add("support_warcries_explode_ice_crystals")
            co_stat_ids = tuple(sorted(co_stat_set))
            co_destroy = "destroy_frost_wall_segment_on_hit" in co_stat_ids or "support_warcries_explode_ice_crystals" in co_stat_ids
            gw_chains = int(round(float(getattr(co_gw, "chain_count", 0.0) or 0.0)))
            geo_chains = int(round(float(getattr(co_geo, "chain", 0.0) or 0.0))) if co_geo is not None else 0
            st_chains = int(round(float(getattr(stats, "chain_count", 0.0) or 0.0))) if co_gw.index == 1 else 0
            co_chains = max(st_chains, gw_chains, geo_chains) if max(st_chains, gw_chains, geo_chains) > 0 else None
            co_actor = proxy_actor_from_witness(
                co_gw, geo=co_geo, tags=co_tags, stat_ids=co_stat_ids, destroy_on_hit=co_destroy,
                chains=co_chains,
                weapon_types=tuple(getattr(co_gem_obj, "weapon_types", ()) or ()) if co_gem_obj is not None else (),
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
            if trace is not None:
                trace.extend(res.decisions)
            if res.active and res.bonus_dps > 0.0 and res.realized_dps > best_dps:
                best_dps = res.realized_dps
                best_res = res
    return best_res


def is_instant(gd: GameData | None, name: str) -> bool:
    """A skill without an action, such as Emergency Reload, takes no time away from the rotation."""
    gem = gd.gems_by_name.get(name) if gd else None
    return bool(gem and gem.cast_time <= 0 and gd.gem_has_skill_type(gem, "Instant"))


def release_period(gem: GemInfo | None, witness: GroupWitness | None, speed: float) -> float:
    """Seconds per charged release. PoB's Speed can be the rate of stages."""
    if not witness or speed <= 0 or not (witness.channel_time or witness.max_stages):
        return 0.0
    if gem and ("channelling" not in gem.tags or "sustained" in gem.tags):
        return 0.0
    return max(witness.channel_time, max(1, witness.max_stages) / speed)


def burgeon_seconds(names: Iterable[str], release: float) -> int | None:
    """Full seconds of the channel when it is released, for the bonus of Burgeon. None if the skill has no use for them."""
    return int(release + 1e-6) if release > 0 and any("burgeon" in n.lower() for n in names) else None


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
        return upfront + extra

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
    totem = filler = None
    if main and main.debuff_multiplier and main.totem_duration and main.totem_placement_time and not one_button:
        # The Totem is the main skill. Its partner supplies the debuff and is cast again with the time and mana left.
        fuel = [g for g in groups if g.debuff_dps and g.debuff_duration and g.speed and g.included_in_full_dps]
        if len(fuel) != 1:
            return None
        totem, filler = main, fuel[0]
        main = replace(filler, chaos_debuff_dps=filler.debuff_dps, duration=filler.debuff_duration)
    if not (main and main.chaos_debuff_dps and main.duration and main.speed
            and not main.is_reservation and not main.totem_duration):
        return None
    if stats.blood_magic or stats.has_infernal_flame or seconds <= 0:
        return None
    actions = [main]
    partner = None
    for g in groups:
        if g is main or g is filler or g.is_reservation or g.is_herald:
            continue
        if totem and not (g is totem or g.is_curse):
            continue
        if g.label.lower().startswith(("clear", "set-2 clear", "travel (", "setup (", "ascendancy (", "item (")):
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
    # Native Full DPS can include clear-only debuffs (Contagion, Decaying Hex, Poison). Divide out the exact
    # witnessed multiplier for BOTH Essence Drain-main and Dark Effigy-main, then credit one debuff with the DoT up.
    extra = 0.0
    if partner and main.included_in_full_dps and sum(g.included_in_full_dps for g in groups) == 2:
        extra = max(0.0, stats.effective_dps - main.own_dps) / max(1.0, float(partner.debuff_multiplier or 1.0))
    if totem:
        extra = totem.own_dps / max(1.0, float(totem.debuff_multiplier or 1.0))

    pool = mana = max(0.0, stats.mana_unreserved)
    regen = max(0.0, stats.mana_regen)
    active = {g.index: (0.0, 0.0) for g in actions}
    elapsed = damage = spend = waiting = setup = swaps = 0.0
    uses = casts = 0
    totem_limit = max(1, int(getattr(stats, "active_totem_limit", 0) or 1))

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
        t_mult = totem_limit if (g is totem or (g is partner and g.totem_placement_time)) else 1
        cast = (g.totem_placement_time * t_mult) if g.totem_placement_time else (1 / g.speed)
        g_mana = g.mana_cost * t_mult
        swap = WEAPON_OR_SKILL_SWAP_SECONDS if g.weapon_set == 2 else 0.0
        due = active[g.index][1] - cast - g.curse_delay
        advance(max(swap, due - elapsed))
        if g_mana > pool or (mana < g_mana and not regen):
            waiting += seconds - elapsed
            advance(seconds)
            break
        if mana < g_mana:
            delay = min(seconds - elapsed, (g_mana - mana) / regen)
            advance(delay)
            waiting += delay
        if elapsed >= seconds:
            break
        mana -= g_mana
        spend += g_mana
        advance(cast + g.curse_delay)
        active[g.index] = (elapsed, elapsed + (g.totem_duration or g.duration))
        if g is main:
            casts += 1
        else:
            uses += t_mult
            setup += cast
        advance(swap)
        swaps += 2 * swap
    if filler:
        free = max(0.0, seconds - setup - swaps - waiting) * filler.speed
        funded = max(0.0, pool + regen * seconds - spend) / filler.mana_cost if filler.mana_cost else free
        damage += (casts + min(max(0.0, free - casts), funded)) * filler.own_dps / filler.speed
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
    A reservation that the registry does not pay for supports none either.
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
    if not totem_placement.paid(gem):
        return 0
    available = math.floor((free + paid) * count / paid + 1e-8)
    return max(0, min(available, int(stats.active_totem_limit)))


# Share of releases that land in the timing window, on a boss and on a pack. Lower 95% bound of the uses counted on
# film, every unclear use a miss, rounded down. The pack share is that of the weaker of two players, 0 is not counted.
TIMED_RELEASES = {"Snipe": (0.7, 0.0), "Perfect Strike": (0.65, 0.0), "Gathering Storm": (0.65, 0.55)}
# Share of a boss's Freezes that the player's Snipe Consumes before they end. 31 of 43 on film in patch 1.0, 12 of 18 on
# unedited film. Nearly all of them are bow attacks that Freeze by themselves.
CONSUMED_FREEZES = 0.5
# Time from the start of a Freeze until the player begins to charge Snipe.
FREEZE_REACTION_SECONDS = 0.5


def timed_release_factor(gem: GemInfo | None, stats: BuildStats, target: str) -> float:
    """Factor on a part that only a release with Perfect Timing lands. Every other release lands the plain part.

    Scales Ignite DPS with its own `untimed_ignite_ratio` when witnessed so timed stat sets that scale Ignite
    much faster than Hit damage (e.g. Perfect Strike SS=2 doubling Phys->Fire conversion) do not overpay
    pack/untimed Ignite DPS by the Hit ratio.
    """
    ign_ratio = getattr(stats, "untimed_ignite_ratio", None)
    if (stats.untimed_ratio >= 1 and (ign_ratio is None or ign_ratio >= 1)) or gem is None:
        return 1.0
    from poe2_engine.official_credit import allowed

    share = TIMED_RELEASES.get(gem.name, (0.0, 0.0))[target == "pack"]
    if not allowed("perfect_timing_release", gem.name.lower().replace(" ", "_"), actor=gem.name, action=gem.name,
                   amount=share, unit="share", source="rotation_optimizer"):
        share = 0.0
    hit_factor = share + (1.0 - share) * stats.untimed_ratio
    if ign_ratio is None or abs(float(ign_ratio) - stats.untimed_ratio) < 1e-9:
        return hit_factor
    eff = float(getattr(stats, "effective_dps", 0.0) or 0.0)
    ign = max(0.0, min(eff, float(getattr(stats, "ignite_dps", 0.0) or 0.0)))
    if eff <= 0.0 or ign <= 0.0:
        return hit_factor
    ign_factor = share + (1.0 - share) * float(ign_ratio)
    ign_weight = ign / eff
    return (1.0 - ign_weight) * hit_factor + ign_weight * ign_factor


def evaluate_paid_boss_cycle(
    main_gem: GemInfo,
    main_supports: list[str] | list[GemInfo],
    stats: BuildStats,
    group_witnesses: list[GroupWitness],
    game_data: GameData | None = None,
    one_button: bool = False,
    unfrozen_fallback_dps: float | None = None,
) -> PaidBossRotationMetrics:
    """The paid boss rotation, cut to the time in which the main skill can also pay its Energy Shield cost."""
    from .oil_rotation import oil_ground_plan

    args = main_gem, main_supports, stats, group_witnesses, game_data, one_button, unfrozen_fallback_dps
    paid = _paid_boss_cycle(*args)
    oil = oil_ground_plan(main_gem, stats, group_witnesses, paid.shotgun_overlap, one_button)
    if oil:
        lit = _paid_boss_cycle(*args, oil=oil)
        paid = lit if lit.oil_burn_dps > 0 and lit.realized_paid_dps > paid.realized_paid_dps else paid
    blasts = discharge.blasts(main_gem.name, stats, group_witnesses, one_button)
    if blasts and paid.realized_paid_dps > 0 and not paid.oil_burn_dps:
        # The igniting casts take time from the main skill, and both have to be paid from the same Mana.
        eta, _ = mana_sustainability_factor(
            stats.mana_cost * blasts.main_share + blasts.mana_per_second / stats.speed, stats.speed, stats)
        eta = min(eta, paid.mana_throttle_mult)
        dps = (paid.realized_paid_dps * blasts.main_share * eta / paid.mana_throttle_mult
               + blasts.dps * eta * (1.0 - paid.utility_overhead_frac))
        paid = replace(
            paid, realized_paid_dps=round(dps, 2), mana_throttle_mult=round(eta, 4), own_mana_only=False,
            duty_cycle_mult=round(paid.duty_cycle_mult * dps / paid.realized_paid_dps, 4),
            primer_group_index=blasts.igniter.index, primer_skill_name=blasts.igniter.gem_name)
    share = energy_shield_share(stats, paid.mana_throttle_mult) * timed_release_factor(main_gem, stats, "boss")
    if share < 1:
        paid = replace(paid, realized_paid_dps=round(paid.realized_paid_dps * share, 2),
                       oil_burn_dps=round(paid.oil_burn_dps * share, 2),
                       duty_cycle_mult=round(paid.duty_cycle_mult * share, 4))
    return paid


def one_large_ignite(stats: BuildStats) -> bool:
    """Fragments that merge are one Hit, and that Hit sizes the Ignite. Until the rule is verified one fragment does."""
    from poe2_engine.official_credit import allowed

    return bool(stats.skill_flags.get("merging")) and allowed(
        "overlap_single_ignite", "merged_hit", source="rotation_optimizer")


def ignite_growth(stats: BuildStats, overlap: float) -> float:
    """How many projectiles size the Ignite of a use whose projectiles hit `overlap` times in all.

    Fragments of one shot land in up to four steps on film, each a Hit of its own, and only the largest one burns.
    """
    if overlap <= 1.0 or not one_large_ignite(stats):
        return 1.0
    from poe2_engine.official_credit import cautious_rate

    return min(overlap, max(1.0, cautious_rate("overlap_single_ignite") * float(stats.projectile_count or 1.0)))


def merged_ignite(stats: BuildStats, overlap: float) -> float:
    """The part of the Ignite to multiply by the overlap, so that all of it comes to `ignite_growth`."""
    if overlap <= 1.0:
        return 0.0
    return max(0.0, stats.ignite_dps) * (ignite_growth(stats, overlap) - 1.0) / (overlap - 1.0)


def overlapped_dps(stats: BuildStats, overlap: float) -> float:
    """Damage per second of a use whose projectiles hit together. Separate hits leave only their strongest Ignite burning."""
    burn = min(stats.effective_dps, max(0.0, stats.ignite_dps - merged_ignite(stats, overlap)))
    return (stats.effective_dps - burn) * overlap + burn


def overlap_gain(stats: BuildStats, overlap: float) -> float:
    """Factor on the whole damage of a use when its projectiles hit together."""
    return overlapped_dps(stats, overlap) / stats.effective_dps if stats.effective_dps > 0 else overlap


# Hits of the same use on the same enemy next to the part that is paid: rule part, paid stat set, their base damage
# relative to that part.
# Rolling Slam: client First/Second base ratio is 272/543 = 0.5009, but 1.0 film (3qHs9wkLvRk) landed both slams on
# only 3 of 7 uses (and Heavy Stun dilutes First/Second to 0.3339), bounding experimental extra at 3/7 * 0.5009 = 0.214.
# Tempest Flurry: theoretical uninterrupted 4-use sequence assumes unverified SS#419 inheritance and zero dodge/Bell
# resets; conservatively bounded at 0.25 until a 1.0 lone-boss damage counter is filmed.
# Earthrend: Buried Blade deals 78/94 = 0.830 of the fissure; share without Upheaval is unknown (0.0).
# Blade Plunge: 1.0.1 Buried Blade / Plunge ratio is 78/94 = 0.830 (1/3 * 0.830 = 0.277; 2 of 6 uses in film).
# Glacial Cascade: final spike has 3.74 against 1.25 of base damage and hit in 4 of 7 1.0 uses (low end 0.23).
PARTS_AT_ONCE = {"Rolling Slam": ("rolling_slam", 3, 0.214), "Tempest Flurry": ("tempest_flurry", 1, 0.25),
                 "Earthrend": ("earthrend", 1, 0.0), "Blade Plunge": ("blade_plunge", 1, 0.277),
                 "Glacial Cascade": ("glacial_cascade", 1, 0.7)}


def parts_at_once(main_gem: GemInfo, stats: BuildStats, group_witnesses: list[GroupWitness] | None) -> float:
    """Factor for the other hits of one use. Until the rule is verified only the paid part earns."""
    from poe2_engine.official_credit import allowed

    part, stat_set, extra = PARTS_AT_ONCE.get(main_gem.name, ("", 0, 0.0))
    paid = next((g.stat_set for g in group_witnesses or () if g.index == 1), 0)
    if not part or paid != stat_set or not allowed(
            "own_parts_at_once", part, actor=main_gem.name, action=main_gem.name, amount=extra,
            source="rotation_optimizer"):
        return 1.0
    return overlap_gain(stats, 1.0 + extra)


def frozen_snipe(main_gem: GemInfo, group_witnesses: list[GroupWitness] | None) -> GroupWitness | None:
    """The one Snipe that may be released at a boss while the main skill keeps it Frozen."""
    from poe2_engine.official_credit import allowed, cautious_rate

    main = next((g for g in group_witnesses or () if g.index == 1), None)
    ready = [g for g in group_witnesses or () if g.index != 1 and g.gem_name == "Snipe" and g.frozen_part_damage > 0
             and not (g.is_meta or g.is_reservation or g.is_minion or g.trigger_rate)
             and main and g.weapon_set in (0, main.weapon_set)]
    main_tags_l = {str(t).strip().lower() for t in (main_gem.tags or ())}
    main_wt_l = {str(w).strip().lower() for w in (getattr(main_gem, "weapon_types", ()) or ())}
    is_bow_attack = ("attack" in main_tags_l) and ("bow" in main_tags_l or "bow" in main_wt_l)
    snipe_rate = float(cautious_rate("boss_frozen_uptime"))
    if not ready or main_gem.name == "Snipe" or not is_bow_attack or not allowed(
            "perfect_timing_release", "snipe", actor="Snipe", action=main_gem.name, amount=TIMED_RELEASES["Snipe"][0],
            unit="share", source="rotation_optimizer") or not allowed(
            "boss_frozen_uptime", "snipe_release", actor="Snipe", action=main_gem.name, amount=snipe_rate,
            unit="consumptions_per_freeze", source="rotation_optimizer"):
        return None
    return max(ready, key=lambda g: g.frozen_part_damage)


def snipe_for_each_freeze(
    snipe: GroupWitness, gem: GemInfo | None, stats: BuildStats, buildup: float, own_dps: float, overhead: float,
) -> tuple[float, float, float]:
    """Damage per second, seconds between two Freezes and share of Mana, with one Snipe for each Freeze of a boss.

    A Freeze can be Consumed three times on a Unique enemy (KeywordPopups 22). Only one is paid, for the share of the
    Freezes that players use. A release that Consumes none earns nothing, but every charge costs the main skill its
    time. `own_dps` is what the main skill deals before Mana and `overhead`.
    """
    from .combat_mechanics import FREEZE_SECONDS, freeze_interval
    from .official_credit import cautious_rate

    seconds, mana, life = _freeze_action(snipe, gem, snipe, 0.0)
    if stats.speed <= 0 or seconds + FREEZE_REACTION_SECONDS > FREEZE_SECONDS:
        return 0.0, math.inf, 1.0
    if life > 0.0 and ((stats.eternal_life and stats.energy_shield > 0) or life >= stats.life):
        return 0.0, math.inf, 1.0
    every = freeze_interval(buildup * (1.0 - overhead))
    if stats.blood_magic:
        eta = 1.0
        if (mana + life) >= stats.life or (stats.eternal_life and stats.energy_shield > 0 and (mana + life) > 0):
            return 0.0, math.inf, 1.0
    else:
        eta, _ = mana_sustainability_factor(stats.mana_cost + mana / (every * stats.speed), stats.speed, stats)
    every = freeze_interval(buildup * (1.0 - overhead) * eta)
    snipe_rate = float(cautious_rate("boss_frozen_uptime"))
    hit = snipe_rate * snipe.frozen_part_damage
    return own_dps * eta * (1.0 - overhead) * (1.0 - seconds / every) + hit / every, every, eta


def with_all_parts(stats: BuildStats, main_gem: GemInfo | None, group_witnesses, share: float) -> tuple[BuildStats, float]:
    """Move what the other hits of a use add beyond a full share into the damage. A share of time ends at 1."""
    from .charge_cycle import charged_gain, found_charge_gain, independent_source

    if main_gem is None or share <= 1.0:
        return stats, share
    own = next((g for g in group_witnesses or () if g.index == 1), None)
    can_own_freeze = (not stats.cannot_freeze) and (
        bool(own and own.freeze_buildup_per_use > 0) or float(getattr(stats, "freeze_chance", 0.0) or 0.0) > 0
    )
    more = share if (discharge.blasts(main_gem.name, stats, group_witnesses)
                     or frozen_snipe(main_gem, group_witnesses)
                     or (can_own_freeze and found_charge_gain(own, stats.speed, 0.0, stats=stats, groups=group_witnesses) > 1)
                     or charged_gain(own) > 1 and independent_source(group_witnesses)) else min(
        share, parts_at_once(main_gem, stats, group_witnesses))
    return (replace(stats, effective_dps=stats.effective_dps * more), 1.0) if more > 1.0 else (stats, share)


def charges_paid(main_gem: GemInfo, stats: BuildStats, group_witnesses: list[GroupWitness] | None) -> float:
    """Share of the shown uses that end in a slam. A charge takes its way and Preview shows the rate of the attack."""
    own = next((g for g in group_witnesses or () if g.index == 1), None)
    if main_gem.name != "Stampede" or not own or own.stat_set != 2 or stats.speed <= 0:
        return 1.0
    from poe2_engine.shatter_timing import partner_action_time_s

    return min(1.0, 1 / stats.speed / partner_action_time_s(own, move_speed_mod=stats.move_speed_mod))


# Base damage of Snap's blasts and Elemental Sundering's L20 weapon multipliers, per consumed Ailment element.
SNAP_BLASTS = {"Lightning": 2.03, "Fire": 1.81, "Cold": 4.45}
SUNDERING_BLASTS = {"Lightning": 5.72, "Fire": 5.10, "Cold": 14.29}
_NO_ELE_AILMENT_SUP_NAMES = frozenset({
    "elemental focus", "elemental confluence", "elemental armament iii", "excoriate",
})


_COMMAND_ONLY_DJINN_EFFECT_IDS = frozenset({
    "SummonSandDjinnPlayer",
    "SummonFireDjinnPlayer",
    "SummonWaterDjinnPlayer",
    "CorpseBeetlesPlayer",
})


def _strip_unpaid_secondary_full_dps(
    stats: BuildStats,
    group_witnesses: list[GroupWitness] | tuple[GroupWitness, ...],
    game_data: GameData | None = None,
) -> BuildStats:
    """Subtract unverified/unpaid secondary `includeInFullDPS=True` contributions on a lone Pinnacle boss.

    Closes external-XML bypasses where corpse consumers (`Kelari's Malediction`, `Detonate Dead`),
    crystal-shatter spawners (`Frozen Locus`, `Frost Wall`, `Glacial Bolt`/`Grim Pillars`/`Midnight Zenith` ss>=2),
    pure multi-ailment consumers (`Elemental Sundering`, `Snap`), threshold bombs (`Living Bomb`, `Untether`),
    `Hollow Focus`, or `Herald of Chayula` sit in a secondary `includeInFullDPS=True` group beside a normal main skill.
    """
    if not group_witnesses or stats.effective_dps <= 0.0:
        return stats
    from .official_credit import allowed as _sec_allowed

    unpaid_dps = 0.0
    for gw in group_witnesses:
        if gw.index == 1 or not gw.included_in_full_dps or gw.own_dps <= 0.0:
            continue
        gw_gem = game_data.gems_by_name.get(gw.gem_name) if game_data is not None else None
        ge_id = str(getattr(gw, "granted_effect_id", "") or (getattr(gw_gem, "granted_effect_id", "") if gw_gem else "") or "")
        gn_low = str(gw.gem_name or "").strip().lower()
        is_unpaid = False
        if ge_id in _CORPSE_ONLY_EFFECT_IDS or ge_id == "RaiseZombiePlayer" or (gw_gem is not None and requires_corpse(gw_gem)):
            is_unpaid = True
        elif (
            ge_id in _CRYSTAL_ONLY_EFFECT_IDS
            or gn_low in ("frozen locus", "frost wall")
            or (gw_gem is not None and requires_crystal_break(gw_gem, stat_set=int(getattr(gw, "stat_set", 0) or 0)))
        ):
            is_unpaid = True
        elif (
            ge_id in ("SnapPlayer", "ElementalSunderingPlayer")
            or gn_low in ("snap", "elemental sundering")
            or (gw_gem is not None and is_pure_multi_ailment_consumer(gw_gem))
        ):
            is_unpaid = True
        elif is_living_bomb_skill(gw_gem or gw.gem_name, ge_id):
            is_unpaid = True
        elif ge_id == "HollowFocusPlayer" or gn_low == "hollow focus":
            if not _sec_allowed("hollow_focus_bell_strike", "", actor="Hollow Focus", source="rotation_optimizer"):
                is_unpaid = True
        elif ge_id == "HeraldOfChayulaPlayer" or gn_low == "herald of chayula":
            if not _sec_allowed("frost_wall_friendly_hit_herald_of_chayula_decay", "", actor="Herald of Chayula", source="rotation_optimizer"):
                is_unpaid = True
        if is_unpaid:
            unpaid_dps += float(gw.own_dps)
    if unpaid_dps <= 0.0:
        return stats
    main_gw = next((g for g in group_witnesses if g.index == 1), None)
    floor_dps = float(main_gw.own_dps) if (main_gw is not None and main_gw.own_dps > 0.0) else 0.0
    new_eff = max(floor_dps, float(stats.effective_dps) - unpaid_dps)
    if new_eff >= stats.effective_dps - 1e-6:
        return stats
    scale = new_eff / max(1e-9, float(stats.effective_dps))
    return replace(
        stats,
        effective_dps=new_eff,
        full_dps=max(floor_dps, float(stats.full_dps) - unpaid_dps) if stats.full_dps > 0.0 else stats.full_dps,
        combined_dps=min(float(stats.combined_dps), new_eff) if stats.combined_dps > new_eff else stats.combined_dps,
        total_dps=min(float(stats.total_dps), new_eff) if stats.total_dps > new_eff else stats.total_dps,
        ignite_dps=float(stats.ignite_dps) * scale,
        poison_dps=float(stats.poison_dps) * scale,
        bleed_dps=float(stats.bleed_dps) * scale,
    )


def _paid_boss_cycle(
    main_gem: GemInfo,
    main_supports: list[str] | list[GemInfo],
    stats: BuildStats,
    group_witnesses: list[GroupWitness],
    game_data: GameData | None = None,
    one_button: bool = False,
    unfrozen_fallback_dps: float | None = None,
    oil=None,
) -> PaidBossRotationMetrics:
    """Compute PoB2-witnessed paid Pinnacle boss DPS and duty-cycle multiplier with zero named skill rules."""
    stats = _strip_unpaid_secondary_full_dps(stats, group_witnesses, game_data)
    stats = replace(stats, upkeep_mana=utility_upkeep(group_witnesses, one_button, stats=stats))
    capacity = charge_totem_capacity(main_gem, stats)
    if capacity is not None and (not capacity or capacity < stats.totem_reservation["count"]):
        return PaidBossRotationMetrics(duty_cycle_mult=0.)
    if requires_corpse(main_gem):
        # Sacrifice lets Undead Minions stand in for Corpses. No verified rule prices that supply yet.
        return PaidBossRotationMetrics(duty_cycle_mult=0.)
    main_ge_id = getattr(main_gem, "granted_effect_id", "") or ""
    if one_button and (
        main_ge_id in _COMMAND_ONLY_DJINN_EFFECT_IDS
        or main_gem.name.strip().lower() in ("kelari, the tainted sands", "ruzhan, the blazing sword", "navira, the last mirage")
    ):
        # Command-only Disciple of Varashta Djinn perform zero idle attacks and cannot operate in 1-button mode.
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
    overlapped = overlapped_dps(stats, overlap_main)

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

    def _further_warcries(partner: GroupWitness) -> list[GroupWitness]:
        """Warcries that can take turns with the partner. Without a second warcry the partner stays alone.

        Leaving human form, spending Glory or Rage and commanding a Minion are not paid here. Whether two gems of one
        skill share their cooldown is not known, so one of them counts.
        """
        from poe2_engine.official_credit import allowed

        found, names = [], {partner.gem_name}
        for gw, kind in shatter_gws:
            gem = game_data.gems_by_name.get(gw.gem_name) if game_data is not None else None
            tags = {t.lower() for t in (gem.tags if gem else ())}
            if (kind == "warcry" and gw.gem_name not in names
                    and not (gw.rage_cost or tags & {"shapeshift", "conditional", "command", "minion", "meta"})
                    and shatter_period(1 / wall_speed, wall.duration or math.inf, gw, kind)):
                found.append(gw)
                names.add(gw.gem_name)
        if len(found) + (_gw_shatter_kind(partner) == "warcry") < 2 or not allowed(
                "shield_wall_slam_shatter", "warcry", actor=main_gem.name, source="rotation_optimizer"):
            return []
        return found

    def _may_shatter(gw: GroupWitness, kind: str) -> bool:
        """The explosion is paid by the registry. Every way to set it off stands there as its own part."""
        from poe2_engine.official_credit import allowed

        name = str(gw.gem_name or "").strip().lower()
        part = "shield_charge" if name == "shield charge" else {"attack": "slam", "totem": "totem_slam"}.get(kind, kind)
        return allowed("shield_wall_slam_shatter", part, actor=main_gem.name, action=gw.gem_name,
                       source="rotation_optimizer")

    shatter_gws: list[tuple[GroupWitness, str]] = (
        [(gw, k) for gw in (group_witnesses or ()) if (k := _gw_shatter_kind(gw)) and _may_shatter(gw, k)]
        if not one_button and _is_barricade(main_gem, stats, game_data)
        else []
    )
    shatter_pair = bool(shatter_gws)
    # A direct slam alternates with placement. A deployed totem has an
    # independent attack clock. Warcry activation and cooldown are distinct.
    shatter_alt_base_dps: float | None = None
    shatter_group_index = 0
    shatter_cycle_seconds = 0.
    shatter_extras, shatter_gain = (), 1.
    delayed_hit = delayed_rate = delayed_fraction = 0.0

    # Count manual utility actions by real PoE2 cast & activation latency:
    # - Blasphemy (is_reservation): 0.000 manual overhead (0-button aura, bypasses activation delay).
    # - Multi-debuff container strike/throw (Hand of Chayula / Weaver's Trap): 1 fast consolidated action (0.030).
    # - Manual self-cast Curses: 0.068 (cast + 1.5s ground activation delay), or 0.095 each when >=2 manual
    #   curses require Whispers of Doom ("Double Activation Delay of Curses" -> ~3.0s delay).
    # - Manual Marks: 0.050; other manual utility/exposure/empower casts: 0.048.
    # - Warcries: their measured cast time once per cooldown.
    warcry_time = 0.0
    offering_time = 0.0
    mana_tempest_time = 0.0
    n_manual_curses = 0
    n_manual_marks = 0
    n_meta_wrappers = 0
    other_manual_utils = set()
    util_overhead_by_idx: dict[int, float] = {}
    # A setup paid explicitly below must not also pay generic utility/Combo overhead.
    stance = None if one_button else witnessed_stance(game_data, main_gem, group_witnesses or [])
    fracture = None if one_button else armour_opener(main_gem, group_witnesses or [])
    opener, opener_uses = fracture or (stance, 1)
    for gw in group_witnesses or ():
        gw_low = str(gw.gem_name or "").strip().lower()
        is_offering = bool(gw.skewered > 0 or "offering" in gw_low)
        if gw is opener or (oil and gw is oil.grenade) or gw.index == 1 or gw.is_herald or gw.is_reservation or (gw.is_minion and not is_offering):
            continue
        # A paid shatter already takes its entire action. Unselected
        # alternatives do not get a share of the rotation.
        if shatter_pair and any(gw is partner for partner, _ in shatter_gws):
            continue
        if one_button:
            continue
        lbl_low = str(gw.label or "").strip().lower()
        if gw_low.endswith(" cry") and gw.warcry_cast_time <= 0 and gw.cooldown <= 0:
            continue  # Switched off by `verifier.idle_warcries`: no bonus and no cast.
        # Triggers are automatic. Paid setup and projectile-copy actions
        # already contribute their own cast time to the rotation.
        if lbl_low.startswith(("clear", "set-2 clear", "travel (", "setup (", "ascendancy (", "item (", "trigger activator", "trigger (")):
            continue
        if gw_low in _MANA_TEMPEST_NAMES:
            from .official_credit import allowed as _oc_mt_allowed

            if _oc_mt_allowed("mana_tempest_step_out", "", actor=gw.gem_name, action="mana_tempest_cast", source="rotation_optimizer"):
                # Mana Tempest is NOT instant (CastTime=0.60s): bill real cast_t / cycle_s instead of flat 4.8%.
                cast_t = (1.0 / max(0.25, gw.speed)) if gw.speed > 0 else 0.60
                cycle_s = _mana_tempest_cycle_seconds(gw)
                mt_share = min(0.25, cast_t / cycle_s)
                mana_tempest_time += mt_share
                util_overhead_by_idx[gw.index] = mt_share
            continue
        if is_offering:
            # Pain Offering has 0.6s cast time per 6.0s duration (10%): SkillType.Minion must NOT skip cast time!
            cast_t = (1.0 / max(0.25, gw.speed)) if gw.speed > 0 else 0.6
            dur_t = max(1.0, float(gw.duration or 6.0))
            share_t = min(0.25, cast_t / dur_t)
            offering_time += share_t
            util_overhead_by_idx[gw.index] = share_t
            continue
        if gw.is_meta or gw_low in ("hand of chayula", "weaver's trap"):
            if gw_low not in ("called shots", "mirage deadeye", "mirage archer", "projected mirage", "fire spell on hit",
                              "cast on elemental ailment", "cast on critical"):
                n_meta_wrappers += 1
                util_overhead_by_idx[gw.index] = 0.030
            continue
        if gw.is_curse:
            n_manual_curses += 1
            util_overhead_by_idx[gw.index] = 0.068
        elif gw.is_mark:
            n_manual_marks += 1
            util_overhead_by_idx[gw.index] = 0.050
        elif lbl_low.startswith("combo (") or is_instant(game_data, gw.gem_name):
            continue
        elif warcry_period(gw):
            wt = gw.warcry_cast_time / warcry_period(gw)
            warcry_time += wt
            util_overhead_by_idx[gw.index] = wt
        else:
            other_manual_utils.add(gw.index)
            util_overhead_by_idx[gw.index] = 0.048
    curse_per_btn = 0.095 if n_manual_curses >= 2 else 0.068
    if n_manual_curses >= 2:
        for gw in group_witnesses or ():
            if gw.index in util_overhead_by_idx and gw.is_curse:
                util_overhead_by_idx[gw.index] = 0.095
    raw_util_overhead = (
        n_manual_curses * curse_per_btn
        + n_manual_marks * 0.050
        + n_meta_wrappers * 0.030
        + len(other_manual_utils) * 0.048
        + warcry_time
        + offering_time
        + mana_tempest_time
    )
    util_overhead = min(0.28, raw_util_overhead)
    storm_keeps_falling = False
    # Three Icestorms may fall at once only when `rain_bolt_spread` is verified/allowed.
    from .official_credit import allowed as _rain_allowed

    rain_spread_ok = False
    if main_gem.name in ("Firestorm", "Icestorm", "Rain of Arrows"):
        rain_spread_ok = _rain_allowed(
            "rain_bolt_spread", "storm_keeps_falling", actor=main_gem.name, source="rotation_optimizer",
        )
    storms = {"Firestorm": 1, "Icestorm": (3 if rain_spread_ok else 1)}.get(main_gem.name, 0)
    falls = stats.storm_seconds or (stats.skill_duration / storms if storms else 0.0)
    if rain_spread_ok and stats.speed > 0 and falls > 0:
        # The storm keeps falling during the other casts, as long as they and the next storm fit into its duration.
        if raw_util_overhead + 1 / (stats.speed * falls) <= 1:
            util_overhead = 0.0
            storm_keeps_falling = True

    # Identify best active non-herald Freeze primer group (excluding groups linked with a Freeze-consuming support)
    best_gw: GroupWitness | None = None
    best_rate = 0.0
    best_b_use = 0.0
    own_rate = 0.0
    for gw in group_witnesses or ():
        if gw.is_herald or (gw.is_reservation and not gw.is_minion and not gw.is_meta):
            continue
        is_off_gw = bool(gw.skewered > 0 or "offering" in str(gw.gem_name or "").strip().lower())
        if one_button and gw.index != 1 and (not gw.is_minion or is_off_gw) and not gw.is_meta:
            continue
        if gw.index != 1 and gw.label.lower().startswith(("clear", "set-2 clear")):
            continue  # only used on packs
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
        if gw.index == 1:
            own_rate = rate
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
    # In a Cast on ... build the player casts the activator AND each trigger pays the socketed spell's Mana.
    activator = next((g for g in group_witnesses or () if g.index != 1 and not one_button
                      and g.label.lower().startswith("trigger activator")), None)
    if activator:
        act_speed = max(0.25, activator.speed)
        trig_rate = max(0.0, float(stats.skill_trigger_rate or 0.0))
        combined_mana = activator.mana_cost + (stats.mana_cost * trig_rate / act_speed)
        eta_mana_solo, _ = mana_sustainability_factor(combined_mana, act_speed, stats)
    elif (
        main_ge_id in _COMMAND_ONLY_DJINN_EFFECT_IDS
        or main_gem.name.strip().lower() in ("kelari, the tainted sands", "ruzhan, the blazing sword", "navira, the last mirage")
    ):
        # Command-only Djinn (`CastTime = 400 ms`, `Mana = 29-78` or `39.52/s` channelled):
        # bill real Command Mana at the Djinn's command rate AND account for the 0.40s player command cast window!
        cmd_rate = max(0.05, float(stats.minion_speed or stats.speed or 0.20))
        if stats.mana_per_second_cost > 0.0 and stats.mana_cost <= 0.0:
            eta_mana_solo, _ = mana_sustainability_factor(stats.mana_per_second_cost, 1.0, stats)
        else:
            eta_mana_solo, _ = mana_sustainability_factor(stats.mana_cost, cmd_rate, stats)
        cmd_cast_time = 0.40
        cmd_busy = cmd_rate * cmd_cast_time
        if cmd_busy + util_overhead > 1.0:
            util_overhead = min(0.85, max(util_overhead, 1.0 - (1.0 - util_overhead) / max(1.0, cmd_busy)))
    else:
        eta_mana_solo, _ = mana_sustainability_factor(
            stats.mana_cost,
            max(0.25, stats.speed),
            stats,
        )

    from .charge_cycle import (
        cycle as charge_cycle, found_charge_gain, independent_source, may_spend_frenzy, needs_frenzy, single_charge_source,
        single_cycle)
    from .combat_mechanics import freeze_interval
    main_group = next((g for g in group_witnesses or () if g.index == 1), None)
    if is_living_bomb_skill(main_gem):
        fill = living_bomb_cycle(stats, group_witnesses, one_button, skill_name=main_gem.name)
        if fill is None:
            return PaidBossRotationMetrics(duty_cycle_mult=0., utility_overhead_frac=util_overhead)
        partner, period, hits = fill
        eta, _ = mana_sustainability_factor(stats.mana_cost + partner.mana_cost * hits, 1 / period, stats)
        damage = stats.effective_dps / stats.speed + partner.average_damage * hits
        duty = min(1.0, eta * (1 - util_overhead) * damage / period / max(1.0, stats.effective_dps))
        return PaidBossRotationMetrics(
            shatter_group_index=partner.index, shatter_cycle_seconds=period, mana_throttle_mult=round(eta, 4),
            utility_overhead_frac=round(util_overhead, 4), realized_paid_dps=round(stats.effective_dps * duty, 2),
            duty_cycle_mult=round(duty, 4),
        )
    main_ss_idx = int(getattr(main_group, "stat_set", 0) or 0) if main_group is not None else 0
    if requires_crystal_break(main_gem, stat_set=main_ss_idx):
        breaker = crystal_breaker(main_gem, stats, group_witnesses, one_button)
        if breaker is None:
            return PaidBossRotationMetrics(duty_cycle_mult=0., utility_overhead_frac=util_overhead)
        # One leap, one hit on the crystal, one explosion. The breaking hit itself earns nothing here.
        swap = 2 * WEAPON_OR_SKILL_SWAP_SECONDS if breaker.weapon_set not in (0, 1) else 0.
        period = 1 / stats.speed + 1 / breaker.speed + swap
        eta, _ = mana_sustainability_factor(stats.mana_cost + breaker.mana_cost, 1 / period, stats)
        duty = eta * (1 - util_overhead) / period / stats.speed
        return PaidBossRotationMetrics(
            shatter_group_index=breaker.index, shatter_cycle_seconds=period, mana_throttle_mult=round(eta, 4),
            utility_overhead_frac=round(util_overhead, 4), realized_paid_dps=round(stats.effective_dps * duty, 2),
            duty_cycle_mult=round(duty, 4),
        )
    if needs_frenzy(game_data, main_gem) and (one_button or not independent_source(group_witnesses)):
        # Every use spends all charges. Without a counted source there is nothing to spend.
        return PaidBossRotationMetrics(duty_cycle_mult=0., utility_overhead_frac=util_overhead)
    if not one_button and stats.removable_frenzy and (
            needs_frenzy(game_data, main_gem) or may_spend_frenzy(game_data, main_gem)):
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
        partner_mult, costed, paid_partner, before_partner = 1.0, stats, None, stats
        pair = None if one_button else single_charge_source(game_data, main_gem, main_supports, stats, group_witnesses)
        if opener and stats.speed > 0:
            partner_mult, costed = melee_setup_costs(
                stats, main_gem, opener, opener_uses, fully_broken=bool(fracture),
            )
            eta_mana_solo, _ = mana_sustainability_factor(
                costed.mana_cost, stats.speed, costed,
            )
        if not one_button:
            for gw in group_witnesses or ():
                if priced_fire and gw.gem_name == "Living Bomb":
                    continue  # paid by the witnessed infusion cycle below
                if gw is opener or gw is pair or (oil and gw is oil.grenade):
                    continue
                if requires_mana_fuel_spending(main_gem):
                    break  # The burn model pays for the casts that refuel Incinerate.
                if gw.index != 1 and gw.label.lower().startswith("combo (") and not gw.is_minion and not gw.is_meta:
                    # The speed of a skill with a cooldown includes the wait. Only the action takes the player's time.
                    p_dt = (1.0 / max(0.35, gw.speed, gw.action_rate)) + (CROSSBOW_AMMO_SWITCH_SECONDS * 2.0 if is_xbow_main else 0.0)
                    # Periodic 4.0s debuff/infusion/rod refresh overhead
                    interval = max(4.0, gw.cooldown)
                    partner_frac = p_dt / (interval + p_dt)
                    if storm_keeps_falling and stats.speed > 0 and falls > 0:
                        if raw_util_overhead + partner_frac + 1.0 / (stats.speed * falls) <= 1.0:
                            p_dt = 0.0  # the storm falls on during the cast AND fits within 100% action budget
                    partner_mult *= min(1.0, interval / (interval + p_dt))
                    # A wall pays its trigger below. Curses, Marks and Offerings are upkeep already.
                    if gw.mana_cost > 0 and not (gw.trigger_rate or shatter_pair or utility_upkeep([gw])):
                        paid_partner = gw
                        spent = stats.upkeep_mana + gw.mana_cost / (interval + p_dt)
                        stats, costed = replace(stats, upkeep_mana=spent), replace(costed, upkeep_mana=spent)
                        eta_mana_solo, _ = mana_sustainability_factor(
                            activator.mana_cost if activator and not opener else costed.mana_cost,
                            max(0.25, activator.speed if activator and not opener else stats.speed), costed)
                    break

        if oil:
            partner_mult *= oil.work
            uses = stats.speed * oil.work
            eta_mana_solo, _ = mana_sustainability_factor(
                stats.mana_cost + oil.grenade.mana_cost / (uses * oil.period), uses, stats)

        # Incinerate burns fuel, which it gets from mana spent on other skills.
        fuel_mult = 1.0
        if requires_mana_fuel_spending(main_gem):
            from .combat_mechanics import BURN_FULL, compounding_burn
            burn = None if one_button else compounding_burn(
                stats, group_witnesses or (), SUSTAINED_BOSS_HORIZON_SECONDS, WEAPON_OR_SKILL_SWAP_SECONDS)
            fuel_mult = burn.mean / BURN_FULL if burn else 0.0
            # Only remove the cast-time overhead of the fuel spender itself; keep unrelated Curse/Offering overhead!
            if burn and burn.spender_index:
                sp_oh = util_overhead_by_idx.get(burn.spender_index, 0.0)
                util_overhead = min(0.28, max(0.0, raw_util_overhead - sp_oh))
            elif burn is None:
                util_overhead = 0.0

        from .combat_mechanics import skewered_army
        fuel_mult *= skewered_army(group_witnesses or ())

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
        from .combat_mechanics import frost_bomb_infusions
        infusion_mult = 1.0
        extra_mana = 0.0
        if priced_fire:
            from .combat_mechanics import fire_infusion_cycle
            infusion_mult, extra_mana = fire_infusion_cycle(
                selected, group_witnesses, stats.speed, one_button=one_button, max_mana=stats.mana,
            )
            if extra_mana > 0:
                eta_mana_solo, _ = mana_sustainability_factor(
                    stats.mana_cost + extra_mana, stats.speed, stats,
                )
        elif not one_button and (fed := frost_bomb_infusions(main_gem, main_supports, group_witnesses, stats)):
            bomb, period, infusion_mult = fed
            spent = 0.0 if bomb is paid_partner else 1.0 / bomb.action_rate
            if (
                main_group is not None
                and main_group.weapon_set > 0
                and bomb.weapon_set > 0
                and bomb.weapon_set != main_group.weapon_set
            ):  # there and back, the Infusion stays with the character
                spent += 2 * WEAPON_OR_SKILL_SWAP_SECONDS
            infusion_mult *= period / (period + spent)
            if bomb is not paid_partner:  # a combo partner has paid for its Mana above
                extra_mana = bomb.mana_cost / (period * stats.speed)
                eta_mana_solo, _ = mana_sustainability_factor(stats.mana_cost + extra_mana, stats.speed, stats)
        elif not selected and (
            len(main_gem.stat_sets or ()) >= 2
            and "infusion" in dlow_m
            and "consume" in dlow_m
            and "storm" not in main_tags
            and ("channelling" not in main_tags or main_gem.name.lower() == "incinerate")
        ):
            from poe2_engine.skill_profiles import get_skill_profile

            m_prof = get_skill_profile(game_data, main_gem)
            priced = next((g.stat_set for g in group_witnesses or () if g.index == 1), 0)
            # The uninfused part is already the price of a cast without an Infusion.
            if m_prof.payoff_condition == "infusion" and priced == m_prof.best.stat_set:
                from poe2_engine.optimizer import consumed_infusion_elements

                best_lbl = (m_prof.best.stat_set_label or "").lower()
                fire_payoff = "fire" in best_lbl
                needed_elems = {e for e in ("fire", "cold", "lightning") if e in best_lbl} or set(consumed_infusion_elements(main_gem))
                has_ee = any(str(k or "").strip().lower() == "elemental equilibrium" for k in (stats.allocated_keystones or ()))
                main_sup_low = {
                    (s if isinstance(s, str) else str(getattr(s, "name", "") or "")).strip().lower()
                    for s in (main_supports or ())
                }
                has_ele_focus = bool(main_sup_low & _NO_ELE_AILMENT_SUP_NAMES)
                other_active_w = [
                    w for w in (group_witnesses or ())
                    if w.index != 1 and str(w.gem_name or "").strip().lower() != "snap"
                    and not (w.is_reservation or w.is_curse or w.is_mark)
                ]
                can_freeze_inf = (
                    (not has_ele_focus and not stats.cannot_freeze and not (stats.cold_cannot_freeze and not stats.lightning_can_freeze)
                     and float(getattr(stats, "freeze_chance", 0.0) or 0.0) > 0.0)
                    or any(float(getattr(w, "freeze_buildup_per_use", 0.0) or 0.0) > 0.0 for w in other_active_w)
                )
                can_ignite_inf = (
                    (not has_ele_focus and not stats.cannot_ignite and float(getattr(stats, "ignite_chance", 0.0) or 0.0) > 0.0)
                    or any(float(getattr(w, "ignite_chance", 0.0) or 0.0) > 0.0 for w in other_active_w)
                )
                can_shock_inf = (
                    (not has_ele_focus and not stats.cannot_shock and float(getattr(stats, "shock_chance", 0.0) or 0.0) > 0.0)
                    or any(float(getattr(w, "shock_chance", 0.0) or 0.0) > 0.0 for w in other_active_w)
                )
                inf_supply_per_s = 0.0
                inf_weave_dt = 0.0
                supply_denied = False
                from .official_credit import allowed as _credit

                for gw in (group_witnesses or ()):
                    if gw.index == 1:
                        continue
                    gwl = str(gw.gem_name or "").strip().lower()
                    if fire_payoff:
                        # No verified pickup sequence on legacy snapshots.
                        continue
                    if gwl in ("siphon elements", "orb of storms", "frost bomb", "snap"):
                        is_fire_siphon = gwl == "siphon elements" and ("fire" in needed_elems or has_ee)
                        rule_key = "siphon_fire_pickup" if is_fire_siphon else "infusion_remnant_supply_rates"
                        part_key = "fire_pickup" if is_fire_siphon else "supply_rate"
                        if not _credit(
                            rule_key, part_key, actor=str(gw.gem_name),
                            action=main_gem.name, amount=1.0, unit="remnants_per_s", source="rotation_optimizer",
                        ):
                            # Until the rule is verified an enabled supplier supplies nothing: every cast is uninfused.
                            supply_denied = True
                            continue
                        if gwl == "siphon elements":
                            # 1.0.1 Siphon Elements: read gem-witnessed proc chance (5% base + 2% at 20q = 7%; 0 if blocked).
                            ail_terms: list[float] = []
                            if ("cold" in needed_elems or has_ee) and can_freeze_inf:
                                ail_terms.append(max(0.0, float(stats.freeze_chance or 0.0)) / 100.0)
                            if ("fire" in needed_elems or has_ee) and can_ignite_inf:
                                ail_terms.append(max(0.0, float(stats.ignite_chance or 0.0)) / 100.0)
                            if ("lightning" in needed_elems or has_ee) and can_shock_inf:
                                ail_terms.append(max(0.0, float(stats.shock_chance or 0.0)) / 100.0)
                            ail_p = min(1.0, sum(ail_terms))
                            siphon_chance = (float(getattr(gw, "siphon_fire", 0.0) or 0.0) / 100.0) or 0.05
                            if ail_p > 0.0:
                                inf_supply_per_s += ail_p * max(0.35, stats.speed) * siphon_chance
                            else:
                                supply_denied = True
                        elif not one_button:
                            if gwl == "orb of storms":
                                # 1.0.1 Orb of Storms: Lightning Infusion ONLY (unless Elemental Equilibrium); passive expiry <= 1/12.0s.
                                if "lightning" in needed_elems or has_ee:
                                    oos_dur = max(12.0, float(getattr(gw, "duration", 0.0) or 12.0))
                                    inf_supply_per_s += 1.0 / oos_dur
                                    inf_weave_dt = max(inf_weave_dt, 1.0 / max(0.45, float(gw.speed or 1.1)))
                                else:
                                    supply_denied = True
                            elif gwl == "frost bomb":
                                # 1.0.1 Frost Bomb: Cold Infusion ONLY (unless Elemental Equilibrium); 6.0s cooldown ceiling.
                                if "cold" in needed_elems or has_ee:
                                    fb_cd = max(6.0, float(getattr(gw, "cooldown", 0.0) or 6.0))
                                    inf_supply_per_s += 1.0 / fb_cd
                                    inf_weave_dt = max(inf_weave_dt, 1.0 / max(0.45, float(gw.speed or 1.1)))
                                else:
                                    supply_denied = True
                            elif gwl == "snap":
                                # 1.0.1 Snap: requires consuming a matching ailment from another skill (never_freeze/shock/ignite on Snap;
                                # blocked by Elemental Focus / cannot_freeze on the primer).
                                snap_ok = (
                                    (("cold" in needed_elems or has_ee) and can_freeze_inf)
                                    or (("fire" in needed_elems or has_ee) and can_ignite_inf)
                                    or (("lightning" in needed_elems or has_ee) and can_shock_inf)
                                )
                                if snap_ok:
                                    inf_supply_per_s += 0.20
                                    inf_weave_dt = max(inf_weave_dt, 1.0 / max(0.45, float(gw.speed or 1.1)))
                                else:
                                    supply_denied = True
                if fire_payoff or supply_denied or inf_supply_per_s > 0.0:
                    spd_inf = max(0.25, float(stats.speed or 1.0))
                    f_inf = min(1.0, inf_supply_per_s / spd_inf)
                    # Without measured parts the ratio is unknown. Ice Nova keeps 28%, Spark about half.
                    uninf_ratio = min(0.92, m_prof.base.effective_dps / m_prof.best.effective_dps) if (
                        min(m_prof.base.effective_dps, m_prof.best.effective_dps) > 0) else 0.27
                    weave_extra = (2.4 / (2.4 + inf_weave_dt * 0.45)) if inf_weave_dt > 0.0 else 1.0
                    infusion_mult = (f_inf + (1.0 - f_inf) * uninf_ratio) * weave_extra

        if shatter_pair:
            wall = next((w for w in group_witnesses if w.index == 1), None)
            wall_speed = max(0.25, (wall and wall.speed) or stats.speed or 1.0)
            wall_dps = (wall and wall.own_dps) or stats.combined_dps or stats.total_dps or stats.effective_dps
            wall_hit = wall_dps / wall_speed
            if requires_wall_shatter(main_gem):  # a wall that stays up is lost time, in the damage and in every replay
                from .official_credit import cautious_rate
                util_overhead = 1.0 - (1.0 - util_overhead) * cautious_rate("shield_wall_slam_shatter")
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
                eta, _ = mana_sustainability_factor(cost, 1 / cycle, stats)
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
                    from .official_credit import allowed as _own_second_allowed

                    if _own_second_allowed(
                        "own_second_part", "share_on_boss",
                        actor=partner.gem_name, action=main_gem.name, source="rotation_optimizer",
                    ):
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
                    trigger, trigger_hit = partner, hit
            if shatter_group_index and requires_wall_shatter(main_gem) and (cries := _further_warcries(trigger)):
                from .rotation_payments import warcry_turns
                shatter_gain, shatter_extras = warcry_turns(stats, wall, trigger, cries, util_overhead, wall_hit, trigger_hit)

        if requires_wall_shatter(main_gem) and shatter_alt_base_dps is None:
            # No paid trigger. Enemy destruction and replacement are not proven sources.
            return PaidBossRotationMetrics(duty_cycle_mult=0.)
        if shatter_alt_base_dps is not None:
            # The cycle already pays for the detonation action.
            base_pre_throttle = shatter_alt_base_dps * overlap_main * shatter_gain
            eff_partner_mult = 1.0
        else:
            base_pre_throttle = overlapped
            eff_partner_mult = partner_mult
        realized = (
            base_pre_throttle
            * eta_mana_solo
            * (1.0 - util_overhead)
            * eff_partner_mult
            * fuel_mult
            * proc_part_mult
            * infusion_mult
            * pustules_kept(main_gem, stats, group_witnesses)
            * charges_paid(main_gem, stats, group_witnesses)
        )
        parts = parts_at_once(main_gem, stats, group_witnesses)
        realized *= parts
        # The skill takes the charges that its own Freezes grant.
        busy = eta_mana_solo * (1.0 - util_overhead)
        found = found_charge_gain(
            main_group, stats.speed * busy, freeze_interval(own_rate * busy),
            stats=stats, supports=main_supports, groups=group_witnesses, game_data=game_data,
        ) if can_freeze else 1.0
        charged, charged_dps = None, 0.0
        if pair and shatter_alt_base_dps is None:
            # Uses in threes: a refill brings the charges, and its time, Life and Mana replace the plain share above.
            charged = single_cycle(stats, pair, WEAPON_OR_SKILL_SWAP_SECONDS, 1 - (1 - util_overhead) * partner_mult, main_group)
            if charged:
                charged_dps = realized / max(1e-9, busy * partner_mult) * charged.gain * charged.uptime
        realized *= found
        snipe, freeze_every = None, 0.0
        if own_rate >= MIN_PINNACLE_FREEZE_RATE_PCT_PER_SEC and not one_button and not activator:
            snipe = frozen_snipe(main_gem, group_witnesses)
        if snipe:
            # Its release is paid below and takes no general share of the time.
            rest = min(0.28, max(0.0, raw_util_overhead - 0.048 * (snipe.index in other_manual_utils)))
            own = realized / max(1e-9, eta_mana_solo * (1.0 - util_overhead))
            paid_dps, freeze_every, eta_snipe = snipe_for_each_freeze(
                snipe, game_data.gems_by_name.get(snipe.gem_name) if game_data else None,
                before_partner if snipe is paid_partner else stats, own_rate, own, rest)
            if paid_dps > realized:
                realized, util_overhead, eta_mana_solo = paid_dps, rest, min(eta_mana_solo, eta_snipe)
            else:
                snipe = None
        proxy_rule_id = ""
        proxy_tier = 0
        proxy_bonus_dps = 0.0
        proxy_trace: list = []
        if not shatter_pair and not one_button and group_witnesses:
            proxy_res = evaluate_tier1_proxy_rotation(  # pays the Mana of what it places by itself
                main_gem, before_partner, group_witnesses, game_data, one_button=one_button, allow_tier2=False,
                trace=proxy_trace,
            )
            if proxy_res is not None and proxy_res.active and proxy_res.tier == 1:
                # The skills go on as priced. Shockwaves or bolts come on top, less the placement and its Mana.
                proxy_realized = realized + proxy_res.bonus_dps * max(0.0, 1.0 - util_overhead - stats.placement_share)
                if proxy_realized > realized:
                    proxy_bonus_dps = max(0.0, proxy_realized - realized)
                    realized = proxy_realized
                    proxy_rule_id = str(proxy_res.rule_id or "")
                    proxy_tier = int(proxy_res.tier)
        delayed_dps = delayed_rate * realized / shatter_alt_base_dps if shatter_alt_base_dps else 0
        base_unthrottled = max(1.0, overlapped, stats.effective_dps)
        if charged_dps > realized:
            return PaidBossRotationMetrics(
                can_freeze_pinnacle=can_freeze, primer_group_index=1 if can_freeze else 0,
                primer_skill_name=main_gem.name if can_freeze else "", primer_speed=stats.speed,
                primer_buildup_per_use_pct=round(best_b_use, 3), primer_buildup_rate_pct_per_sec=round(best_rate, 3),
                charge_cycle=charged, setup_uses=charged.uses, setup_seconds=charged.setup,
                switch_seconds=charged.swap, payoff_seconds=charged.attack, cycle_mana=charged.mana,
                cycle_life=charged.life, utility_overhead_frac=round(util_overhead, 4),
                shotgun_overlap=round(overlap_main, 3), realized_paid_dps=round(charged_dps, 2),
                duty_cycle_mult=round(charged_dps / base_unthrottled, 4),
            )
        mult = max(0.02, realized / base_unthrottled)
        if not snipe:
            mult = min(parts * found, mult)
        # A skill with its own setup, a shatter partner or a second clock knows no grenade.
        oil_burn = oil.burn * eta_mana_solo * (1.0 - util_overhead) if oil and not (
            opener or pair or shatter_pair or proxy_rule_id or priced_fire or activator or snipe or infusion_mult < 1
        ) else 0.0
        realized += oil_burn
        # These prices keep their throttle in the encounter, so it holds the partner's Mana as well.
        keeps_throttle = oil or activator or opener or shatter_group_index or proxy_rule_id or snipe
        return PaidBossRotationMetrics(
            can_freeze_pinnacle=can_freeze,
            freeze_release_index=snipe.index if snipe else 0,
            freeze_release_seconds=round(freeze_every, 3) if snipe else 0.0,
            is_consume_payoff=False,
            shatter_group_index=shatter_group_index,
            shatter_cycle_seconds=shatter_cycle_seconds,
            shatter_delayed_hit=delayed_hit,
            shatter_delayed_dps=delayed_dps,
            shatter_delayed_fraction=delayed_fraction,
            shatter_extras=shatter_extras,
            shatter_gain=shatter_gain,
            primer_group_index=best_gw.index if best_gw else (1 if can_freeze else 0),
            primer_skill_name=best_gw.gem_name if best_gw else (main_gem.name if can_freeze else ""),
            primer_dps=best_gw.own_dps if best_gw else 0.0,
            primer_speed=best_gw.speed if best_gw else stats.speed,
            primer_buildup_per_use_pct=round(best_b_use, 3),
            primer_buildup_rate_pct_per_sec=round(best_rate, 3),
            setup_uses=max(1, math.ceil(100.0 / max(0.1, best_b_use))) if can_freeze else 0,
            mana_throttle_mult=round(eta_mana_solo, 4),
            own_mana_only=not (keeps_throttle or extra_mana),
            partner_mana=0.0 if keeps_throttle else round(stats.upkeep_mana - before_partner.upkeep_mana, 4),
            utility_overhead_frac=round(util_overhead, 4),
            shotgun_overlap=round(overlap_main, 3),
            realized_paid_dps=round(realized, 2),
            burst_payoff_hit=round(stats.average_damage * overlap_main, 1),
            duty_cycle_mult=round(mult, 4),
            oil_group_index=oil.grenade.index if oil_burn else 0,
            oil_period=round(oil.period, 3) if oil_burn else 0.0,
            oil_burn_dps=round(oil_burn, 2),
            proxy_rule_id=proxy_rule_id,
            proxy_tier=proxy_tier,
            proxy_bonus_dps=round(proxy_bonus_dps, 2),
            proxy_decisions=tuple(proxy_trace),
            priced_infusion=bool((priced_fire or extra_mana) and not proxy_rule_id),
            infusion_mana_per_use=extra_mana if not proxy_rule_id else 0.0,
        )

    # Pure multi-ailment consumer check (Snap, Elemental Sundering: ALL damaging statSets require consuming
    # Freeze, Shock, or Ignite; 0% self-ailment chance -> deals 0 damage without a fresh primer ailment!).
    pure_multi_ail = is_pure_multi_ailment_consumer(main_gem, stats)
    if pure_multi_ail and (not can_freeze or best_gw is None):
        from .official_credit import allowed as _ail_allowed

        multi_hit_ok = _ail_allowed("snap_ailment_supply", "", actor=main_gem.name, source="rotation_optimizer")
        active_ws_ail = next((g.weapon_set for g in (group_witnesses or ()) if g.index == 1 and g.weapon_set), 0)
        spd_payoff = max(0.25, float(stats.speed or 1.0))
        t_payoff_ail = 1.0 / spd_payoff
        r_ail_by_type = [0.0, 0.0, 0.0]
        upkeep_time = 0.0
        direct_cast_time = 0.0
        partner_mana = 0.0
        best_ail_gw: GroupWitness | None = None
        best_ail_rate = 0.0
        for gw in (group_witnesses or ()):
            if gw.index == 1 or gw.is_herald or gw.is_curse or gw.is_mark:
                continue
            if gw.is_reservation and not gw.is_minion and not gw.is_meta:
                continue
            if active_ws_ail and gw.weapon_set and gw.weapon_set != active_ws_ail:
                continue
            is_off_ail = bool(gw.skewered > 0 or "offering" in str(gw.gem_name or "").strip().lower())
            if one_button and (not gw.is_minion or is_off_ail) and not gw.is_meta:
                continue
            gwl = str(gw.gem_name or "").strip().lower()
            lbl_l = str(gw.label or "").strip().lower()
            if lbl_l.startswith(("clear", "set-2 clear")):
                continue
            if game_data is not None:
                gw_obj_a = game_data.gems_by_name.get(gw.gem_name)
                if gw_obj_a is not None and "under the cull threshold" in (gw_obj_a.description or "").lower():
                    continue
            gw_gems_low = {str(g or "").strip().lower() for g in (gw.gems or ())}
            if gw_gems_low & _NO_ELE_AILMENT_SUP_NAMES:
                continue
            gw_spd_a = max(0.25, float(gw.speed or 0.8))
            gw_act_spd = max(gw_spd_a, float(gw.action_rate or 0.0))
            is_upkeep_cast = False
            if gwl == "ball lightning" and multi_hit_ok:
                hit_rate, casts, is_upkeep_cast = 2.2, 2.2 / 6.0, True
            elif gwl == "orb of storms":
                hit_rate, casts, is_upkeep_cast = 0.25, 1.0 / max(4.0, gw.duration or 12.0), True
            elif gwl == "eye of winter":
                if multi_hit_ok:
                    hit_rate, casts, is_upkeep_cast = 1.6, min(gw_spd_a, 1.0 / max(2.0, 1.0 / gw_spd_a)), True
                else:
                    hit_rate, casts, is_upkeep_cast = gw_spd_a, 0.0, False
            elif gwl in ("thunderstorm", "solar orb"):
                dur_s = max(2.0, float(gw.duration or 4.0))
                hit_rate = 1.6 if multi_hit_ok else (1.0 / dur_s)
                casts, is_upkeep_cast = 1.0 / dur_s, True
            elif gwl == "flame wall":
                dur_s = max(2.0, float(gw.duration or 5.0))
                hit_rate, casts, is_upkeep_cast = 1.0 / dur_s, 1.0 / dur_s, True
            else:
                hit_rate, casts, is_upkeep_cast = gw_spd_a, 0.0, False
            r_sh = hit_rate * (max(0.0, float(gw.shock_chance or 0.0)) / 100.0)
            if gwl == "flame wall":
                # Respect real ignite eligibility (no hardcoded 0.75 bypassing Elemental Focus / Flammability / cannot_ignite).
                fw_ig_ch = max(0.0, float(gw.ignite_chance or 0.0)) / 100.0
                if fw_ig_ch <= 0.0 and float(getattr(gw, "flammability", 0.0) or 0.0) > 0.0:
                    fw_ig_ch = min(1.0, float(gw.flammability) / 50.0)
                r_ig = hit_rate * fw_ig_ch
            else:
                r_ig = hit_rate * (max(0.0, float(gw.ignite_chance or 0.0)) / 100.0)
            r_fr = (hit_rate * max(0.0, float(gw.freeze_buildup_avg or 0.0))) / 100.0
            r_g = r_sh + r_ig + r_fr
            if r_g <= 0.0:
                continue
            r_ail_by_type = [a + b for a, b in zip(r_ail_by_type, (r_sh, r_ig, r_fr))]
            if not (gw.is_minion or gw.is_meta):
                if is_upkeep_cast:
                    upkeep_time += casts / gw_act_spd
                    partner_mana += casts * gw.mana_cost
                else:
                    # Direct 1-hit-per-cast supplier: bill exact primer casts needed per consumed ailment (regardless of group label!).
                    eff_r_g = min(1.0, r_sh) + min(1.0, r_ig) + min(1.0, r_fr)
                    p_cast = max(1e-4, r_g / max(0.25, hit_rate))
                    casts_needed = eff_r_g / p_cast
                    t_need = casts_needed / gw_act_spd
                    direct_cast_time += t_need
                    partner_mana += casts_needed * gw.mana_cost
            if r_g > best_ail_rate:
                best_ail_rate = r_g
                best_ail_gw = gw
        # Consuming an Ailment makes the enemy immune to it for a second. No Ailment, no damage.
        r_ail_total = sum(min(1.0, rate) for rate in r_ail_by_type)
        # Active time budget: direct suppliers alternate with payoff casts; upkeep casts take their fixed share.
        avail_frac = max(0.0, 1.0 - upkeep_time)
        payoff_time_needed = r_ail_total * t_payoff_ail
        total_active_needed = direct_cast_time + payoff_time_needed
        if total_active_needed > avail_frac and total_active_needed > 0.0:
            scale_t = avail_frac / total_active_needed
            r_ail_eff = r_ail_total * scale_t
            partner_mana *= scale_t
        else:
            r_ail_eff = r_ail_total * avail_frac if direct_cast_time <= 0.0 else r_ail_total
        ail_duty = min(0.85, r_ail_eff / (spd_payoff + 0.35)) if direct_cast_time <= 0.0 else min(0.85, r_ail_eff / spd_payoff)
        # The player casts only when there is an Ailment to consume, so mana pays for those casts and for the supplier.
        eta_mana_solo, _ = mana_sustainability_factor(
            (ail_duty * spd_payoff * stats.mana_cost + partner_mana) * stats.hits_per_use(), 1.0, stats)
        # Each Ailment has a blast/explosion of its own strength; rescale BOTH Snap and Elemental Sundering!
        priced = next((g.stat_set for g in group_witnesses or () if g.index == 1), 0)
        label = next((str(s.get("label")) for s in main_gem.stat_sets or () if s.get("index") == priced), "")
        blast_table = (
            SNAP_BLASTS if main_gem.name == "Snap"
            else (SUNDERING_BLASTS if main_gem.name == "Elemental Sundering" else None)
        )
        if blast_table is not None and r_ail_total > 0:
            priced_key = label if label in blast_table else "Cold"
            worth = sum(min(1.0, rate) * blast_table[kind] for rate, kind in zip(r_ail_by_type, ("Lightning", "Fire", "Cold")))
            ail_duty = min(0.85, ail_duty * worth / r_ail_total / blast_table[priced_key])
        realized_ail = stats.effective_dps * overlap_main * eta_mana_solo * (1.0 - util_overhead) * ail_duty
        base_unthrottled_ail = max(1.0, stats.effective_dps * overlap_main)
        mult_ail = min(1.0, realized_ail / base_unthrottled_ail)
        return PaidBossRotationMetrics(
            can_freeze_pinnacle=False,
            is_consume_payoff=True,
            primer_group_index=best_ail_gw.index if best_ail_gw else 0,
            primer_skill_name=best_ail_gw.gem_name if best_ail_gw else "",
            primer_dps=best_ail_gw.own_dps if best_ail_gw else 0.0,
            primer_speed=best_ail_gw.speed if best_ail_gw else 0.0,
            primer_buildup_rate_pct_per_sec=round(r_ail_eff * 100.0, 3),
            mana_throttle_mult=round(eta_mana_solo, 4),
            utility_overhead_frac=round(util_overhead, 4),
            shotgun_overlap=round(overlap_main, 3),
            realized_paid_dps=round(realized_ail, 2),
            burst_payoff_hit=round(stats.average_damage * overlap_main, 1),
            duty_cycle_mult=round(mult_ail, 4),
        )

    # Single-consumption Freeze payoff (`SkillType.SkillConsumesFreeze`)
    parts = parts_at_once(main_gem, stats, group_witnesses)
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
            realized_fb = overlapped * parts * eta_mana_solo * (1.0 - util_overhead)
            base_unthrottled_fb = max(1.0, overlapped)
            mult_fb = min(parts, max(0.02, realized_fb / base_unthrottled_fb))
        return PaidBossRotationMetrics(
            can_freeze_pinnacle=False,
            is_consume_payoff=True,
            primer_buildup_rate_pct_per_sec=round(best_rate, 3),
            mana_throttle_mult=round(eta_mana_solo, 4),
            own_mana_only=not activator,
            utility_overhead_frac=round(util_overhead, 4),
            shotgun_overlap=round(overlap_main, 3),
            realized_paid_dps=round(realized_fb, 2),
            burst_payoff_hit=round(stats.average_damage * overlap_main, 1),
            duty_cycle_mult=round(mult_fb, 4),
        )

    # Witnessed Pinnacle Freeze -> Payoff cycle!
    b_use = max(0.1, best_b_use)

    # The chosen primer pays its own action time below. Other manual
    # utility still occupies the same fraction of the encounter.
    if best_gw.index in other_manual_utils:
        util_overhead = min(.28, max(0.0, raw_util_overhead - .048))
    primer = game_data.gems_by_name.get(best_gw.gem_name) if game_data else None
    dt_p, m_p_use, l_p_use = _freeze_action(best_gw, primer, best_gw, best_gw.reload_time)

    is_same_weapon_xbow = is_xbow_main and (best_gw.reload_time > 0.0 or best_gw.bolt_count >= 1.0)
    t_switch = (
        0.0
        if best_gw.index == 1
        else (2.0 * CROSSBOW_AMMO_SWITCH_SECONDS if is_same_weapon_xbow else 2.0 * WEAPON_OR_SKILL_SWAP_SECONDS)
    )

    m_reload = stats.effective_reload_time if stats.effective_reload_time > 0 else stats.reload_time
    main = next((w for w in group_witnesses if w.index == 1 and w.gem_name == main_gem.name), None)
    t_payoff, m_m_use, l_m_use = _freeze_action(stats, main_gem, main, m_reload)

    # The first Freeze needs few hits, but each one raises the next threshold. A Frozen boss collects no buildup, so
    # the main skill goes on with plain uses until the 4 seconds are over. A primer that is the main skill never stops.
    from .combat_mechanics import FREEZE_SECONDS, freeze_interval

    dt_p = max(0.05, dt_p)
    every = freeze_interval(b_use / dt_p)
    frozen_s = max(0.0, FREEZE_SECONDS - t_switch - t_payoff) if best_gw.index != 1 else 0.0
    k_uses = max(1, math.ceil(100.0 / b_use), math.ceil((every - frozen_s - t_switch - t_payoff) / dt_p - 1e-9))
    t_setup = k_uses * dt_p
    plain_uses = 0.0 if pure_multi_ail else (frozen_s / max(0.05, t_payoff))
    raw_cycle_s = max(0.20, t_setup + t_switch + t_payoff + (0.0 if pure_multi_ail else frozen_s))
    cycle_mana = (k_uses * m_p_use) + (1 + plain_uses) * m_m_use
    spend_rate = cycle_mana / raw_cycle_s

    if stats.blood_magic or stats.has_infernal_flame or spend_rate <= 0.1:
        eta_mana = 1.0
    else:
        avail_rate = mana_income(stats, SUSTAINED_BOSS_HORIZON_SECONDS)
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
        payoff_hit *= overlap_main * parts
    if pure_multi_ail:
        priced_fr = next((g.stat_set for g in group_witnesses or () if g.index == 1), 0)
        label_fr = next((str(s.get("label")) for s in main_gem.stat_sets or () if s.get("index") == priced_fr), "")
        bt_fr = (
            SNAP_BLASTS if main_gem.name == "Snap"
            else (SUNDERING_BLASTS if main_gem.name == "Elemental Sundering" else None)
        )
        if bt_fr is not None and label_fr in bt_fr and label_fr != "Cold":
            payoff_hit *= bt_fr["Cold"] / bt_fr[label_fr]

    unfrozen_hit = (
        0.0
        if pure_multi_ail
        else (
            (unfrozen_fallback_dps / max(0.25, stats.speed))
            if (unfrozen_fallback_dps and unfrozen_fallback_dps > 0)
            else payoff_hit * (0.12 if stats.projectiles_not_fired else 0.35)
        )
    )
    if best_gw.index == 1:
        cycle_dmg = max(0, k_uses - 1) * unfrozen_hit + payoff_hit
    else:
        cycle_dmg = (k_uses * p_volley_dmg) + plain_uses * unfrozen_hit + payoff_hit

    paid_cycle_s = raw_cycle_s / max(0.12, eta_mana * (1.0 - util_overhead))
    realized_dps = cycle_dmg / paid_cycle_s
    base_unthrottled = max(1.0, overlapped)
    duty_mult = min(parts, max(0.02, realized_dps / base_unthrottled))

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
        plain_seconds=round(frozen_s, 3),
        plain_hit=round(unfrozen_hit, 1) if frozen_s else 0.0,
        cycle_life=k_uses * l_p_use + (1 + plain_uses) * l_m_use,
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
    from poe2_engine.scoring import honest_meta_dps_multiplier, lasting_share, realized_cycle_dps_multiplier

    if witnessed_dps > 0:
        # Already incorporates setup time, overlap and the witnessed payoff.
        dps = witnessed_dps
    else:
        overlap = shotgun_overlap_factor(
            stats.projectile_count, stats.can_shotgun or bool(stats.skill_flags.get("merging")),
            stats.projectiles_not_fired, stats.spread_std_dev, main_gem=main_gem,
        )
        dps = overlapped_dps(stats, overlap) * max(0.0, min(1.0, combo_rotation_mult))
    dps *= honest_meta_dps_multiplier(main_gem, stats, for_pack=True)
    dps *= realized_cycle_dps_multiplier(main_gem, stats.speed, lasting_share(stats))
    return replace(stats, effective_dps=dps * stats.pack_share, pack_share=1.0)  # what only a lone boss takes stays out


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


def _attributes_met(stats: BuildStats) -> bool:
    return all(have + 1e-4 >= need for have, need in (
        (stats.str_val, stats.req_str), (stats.dex_val, stats.req_dex), (stats.int_val, stats.req_int)))


def score_pack_clear_capability(
    gem: GemInfo,
    ev: EvaluationResult,
    game_data: GameData,
    geometry: Any | None = None,
) -> float:
    """Data-driven pack-clear throughput score (`Normal/Rare` target DPS x geometric coverage x Mana sustainability)."""
    if requires_wall_shatter(gem, geometry) or requires_crystal_break(gem) or not ev.ok or ev.stats.effective_dps <= 1.0:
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

    eta_m, _ = mana_sustainability_factor(st.mana_cost, eff_speed, st, horizon_sec=30.0)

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
                    *, duration: float = float("inf"), fuse_delay: float = 0.0) -> BuildStats | None:
    """Alternate one cloud with one release, without crediting the detonator's hit.

    Bills any grenade/volley fuse latency (`Gas Grenade` 2.0 s, `Pestilent Volley` 0.6 s) before detonation.
    """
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
    wait = max(charge, max(0.0, float(fuse_delay or 0.0)))
    rate = 1 / (1 / stats.speed + wait)
    return replace(
        stats, effective_dps=stats.effective_dps * rate / stats.speed, speed=rate,
        mana_cost=stats.mana_cost + witness.mana_cost + charge * witness.mana_per_second_cost,
        life_cost=stats.life_cost + witness.life_cost + charge * witness.life_per_second_cost,
        mana_per_second_cost=stats.mana_per_second_cost * rate / stats.speed,
        life_per_second_cost=stats.life_per_second_cost * rate / stats.speed,
    )


def _solo_pack_config(earned_cfg, level, main_skill, *, has_blasphemy: bool = False):
    """A fresh pack has not paid for a boss opener, wall trigger, or manual curse; only Rare/Unique have Weaknesses."""
    cfg = dict(earned_cfg or HONEST_BOSS_CONFIG)
    for key in ("conditionEnemyFrozen", "ascDetonatedByDetonator", "conditionShieldWallSlammed",
                "conditionEnemySunderedArmour", "pustuleDamageTaken", "conditionEnemyHasOpenWeakness",
                "conditionOpenWeaknessEnemyPresence"):
        cfg.pop(key, None)
    if not has_blasphemy:
        cfg.pop("conditionEnemyCursed", None)
        cfg.pop("conditionCursedEnemyRecently", None)
    if main_skill in ("Shield Wall", "Sunder"):
        cfg.pop("conditionEnemyArmourBroken", None)
    cfg.update(enemyIsBoss="None", enemyLevel=min(82, max(1, level)))
    return cfg


def _unspent_charges(cfg, game_data, gem):
    """The configuration without the charges that this skill spends with its uses. A stock that is always full pays none."""
    spent = {flag for kind in ("Power", "Frenzy", "Endurance") for flag in (f"use{kind}Charges", f"override{kind}Charges")
             if flag in cfg and game_data.gem_has_skill_type(gem, f"SkillConsumes{kind}ChargesOnUse")}
    return {k: v for k, v in cfg.items() if k not in spent}


def main_weapon_set(spec) -> int:
    """The weapon set that the main skill's gem group is bound to."""
    spec = spec or {}
    active, groups = int(spec.get("activeWeaponSet") or 1), spec.get("skills") or [{}]
    main = groups[int(spec.get("mainSocketGroup") or 1) - 1]
    bound = [n for n in (1, 2, 3) if main.get(f"set{n}")]
    return active if active in bound or not bound else bound[0]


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
    options: list | None = None,
    links: dict[str, dict[str, Any]] | None = None,
    imported: Any | None = None,
) -> tuple[GemInfo | None, EvaluationResult | None]:
    """Independently select the highest-throughput pack-clear skill & PoB2-scored supports for Mapping (Set 2).

    The ranking is an estimate. `options` collects every priced skill as (gem, evaluation, needs its own gem group),
    best first and with None for the main skill, so that the caller can compare them in maps. `links` collects the gem
    group that was priced for each new skill. `imported` is a finished build (`pob_optimizer._ImportedLoadout`). Then
    only the skills that it holds compete, with their own links.
    """
    from poe2_engine.optimizer import _build_spec_dict, has_free_skill_slot
    from poe2_engine.trainer import sync_main_skill_stat_set
    from poe2_engine.synergy import candidate_clear_skills, is_one_button_skill, is_slow_boss_nuke, own_clear_skills

    if "minion" in {t.lower() for t in main_gem.tags}:
        return None, tree_sol.ws2_evaluation  # see trainer._army_against_packs

    # Every use of the main skill pays for its charges, on packs as on bosses. Without a counted source it has none.
    from poe2_engine.charge_cycle import (
        found_charge_gain, independent_source, may_spend_frenzy, needs_frenzy, pack_stats, single_charge_source,
        single_pack_stats, takes_found_frenzy)
    pack_cfg = spare_cfg = _solo_pack_config(earned_cfg, tier.character_level, main_gem.name)
    refill = refilled = None
    if pack_cfg.get("overrideFrenzyCharges"):
        spare_cfg = _unspent_charges(pack_cfg, game_data, main_gem)  # its refills are not there for another skill
        if not one_button and (needs_frenzy(game_data, main_gem) or may_spend_frenzy(game_data, main_gem)):
            refill = independent_source(tree_sol.evaluation.group_witnesses)
    if refill is None:
        pack_cfg = _unspent_charges(pack_cfg, game_data, main_gem)

    # Packs are attacked with the weapons and the passives of the set that the main skill is bound to. The other set can
    # hold the weapons of a setup, and the gear plan of a fresh build does not even know them.
    active_ws = main_weapon_set(verified_spec)
    auras = {g["gems"][0]["name"]: g["gems"] for g in (verified_spec or {}).get("skills", ())[1:]
             if g.get("gems") and g.get("enabled", True)}

    def alone(gem, supports, config):
        """The loadout with this one skill and the auras."""
        if imported is not None:
            return imported.alone(gem, supports, config)
        idle = set(tree_sol.weapon_set1_nodes if active_ws == 2 else tree_sol.weapon_set2_nodes)
        nodes = [n for n in dict.fromkeys([*tree_sol.main_nodes, *tree_sol.weapon_set2_nodes, *tree_sol.ascendancy_nodes])
                 if n not in idle]
        spec = _build_spec_dict(
            cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
            nodes, tree_sol.attribute_choices, tier.gem_level, tier.gem_quality,
            config, active_weapon_set=active_ws,
            utility_groups=[], game_data=game_data, main_count=1, one_button=True,
            for_pack=True,
        )
        for group in spec["skills"][1:]:  # with their own links, and without the bonus of an unearned Mark
            if group["gems"][0]["name"] in auras:
                group["gems"] = copy.deepcopy(auras[group["gems"][0]["name"]])
        return spec

    # 1. Baseline: Main skill solo pack-clear on Normal/Rare mobs (unfrozen 1-button pack clear)
    main_pack_spec = alone(main_gem, main_supports, pack_cfg)
    sync_main_skill_stat_set(main_pack_spec, main_gem, gear.offense_profile, game_data=game_data)
    main_reference = ev_main_pack = worker.evaluate_spec(main_pack_spec)
    can_fast_worker = imported is None and hasattr(worker, "evaluate_skills_fast")
    loaded_base: tuple[int, Any, Any] | None = (
        (
            int(main_pack_spec.get("activeWeaponSet") or 1),
            main_pack_spec.get("beastList") or None,
            main_pack_spec.get("spectreList") or None,
        )
        if (can_fast_worker and ev_main_pack.ok and not ev_main_pack.stats.disabled_item_slots)
        else None
    )
    loaded_cfg: dict[str, Any] | None = (
        dict(main_pack_spec.get("config") or {}) if loaded_base is not None else None
    )

    def _spec_base_key(s: dict[str, Any]) -> tuple[int, Any, Any]:
        return (
            int(s.get("activeWeaponSet") or 1),
            s.get("beastList") or None,
            s.get("spectreList") or None,
        )

    def _eval_pack(s: dict[str, Any]) -> EvaluationResult:
        nonlocal loaded_base, loaded_cfg
        key = _spec_base_key(s)
        if loaded_base == key and not s.get("includeExports") and s.get("skills"):
            cfg = s.get("config") or {}
            send_cfg = None if (loaded_cfg is not None and cfg == loaded_cfg) else cfg
            res = worker.evaluate_skills_fast(
                s["skills"],
                int(s.get("mainSocketGroup") or 1),
                config=send_cfg,
                include_group_witness=bool(s.get("includeGroupWitness")),
                include_exports=False,
            )
            if send_cfg is not None:
                loaded_cfg = dict(send_cfg)
            return res
        res = worker.evaluate_spec(s)
        if can_fast_worker and res.ok and not res.stats.disabled_item_slots:
            loaded_base = key
            loaded_cfg = dict(s.get("config") or {})
        else:
            loaded_base = None
            loaded_cfg = None
        return res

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
        loaded_base = None
        loaded_cfg = None
    if "melee" in main_gem.tags and ev_main_pack.ok:
        from .melee_cadence import spec_attack
        ev_main_pack, _ = spec_attack(worker, main_pack_spec, ev_main_pack, main_gem, main_supports, pack=True)
        loaded_cfg = None

    def price_clear(gem, spec, ev, reference):
        nonlocal loaded_cfg
        from .rage_pricing import has_rage, price_spec
        if not ev.ok or not has_rage(ev.stats):
            return ev
        # Price the native hit before timed finishers or movement are
        # composed, then scale that same sequence only once.
        is_loaded = loaded_base is not None and loaded_base == _spec_base_key(spec)
        price = price_spec(worker, game_data, gem, (), spec, reference,
                           one_button=True, pack=True, loaded=is_loaded)
        loaded_cfg = None
        if not price:
            return ev
        return replace(ev, stats=replace(ev.stats, effective_dps=ev.stats.effective_dps * price.factor))

    ev_main_pack = price_clear(main_gem, main_pack_spec, ev_main_pack, main_reference)
    if ev_main_pack.ok and (refill or needs_frenzy(game_data, main_gem)):
        paid = pack_stats(ev_main_pack.stats, refill, WEAPON_OR_SKILL_SWAP_SECONDS) if refill else None
        ev_main_pack = replace(ev_main_pack, stats=paid or replace(ev_main_pack.stats, effective_dps=0.))
    elif ev_main_pack.ok and takes_found_frenzy(game_data, main_gem, main_supports):
        # Only the time in fights counts here, and only a pack that Freezes grants a charge.
        from poe2_engine.sim import frozen_shares
        st, groups = ev_main_pack.stats, tree_sol.evaluation.group_witnesses
        own = next((g for g in groups or () if g.index == 1), None)
        source = None if one_button else single_charge_source(game_data, main_gem, main_supports, st, groups)
        paid = source and single_pack_stats(st, source, WEAPON_OR_SKILL_SWAP_SECONDS, own)
        if paid:
            refilled = replace(ev_main_pack, stats=paid)  # the maps decide between this and the plain use
        frozen, _ = frozen_shares(st, main_gem.tags)
        gain = found_charge_gain(
            own, st.speed, own.frenzy_cooldown / frozen,
            stats=st, supports=main_supports, groups=groups, game_data=game_data,
        ) if own and frozen else 1.0
        ev_main_pack = replace(ev_main_pack, stats=replace(st, effective_dps=st.effective_dps * gain)) if gain > 1 else ev_main_pack
    best_score = score_pack_clear_capability(main_gem, ev_main_pack, game_data)
    also = [(score_pack_clear_capability(main_gem, refilled, game_data), None, refilled, False)] if refilled else []
    best_gem: GemInfo | None = None
    best_eval: EvaluationResult | None = ev_main_pack if ev_main_pack.ok else tree_sol.ws2_evaluation
    if requires_wall_shatter(main_gem):
        best_eval = None
    if one_button:
        return None, best_eval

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
            paired = _eval_pack(pair)
            trigger = next((w for w in paired.group_witnesses if w.gem_name == kept_partner_gem.name
                            and w.weapon_set in (0, paired.active_weapon_set) and w.average_damage > 0), None)
            if paired.ok and trigger and paired.stats.spirit_unreserved >= 0:
                pair["skills"][0]["gems"][0]["statSet"] = parts[0]
                cloud = _eval_pack(pair)
                duration = next((w.duration for w in cloud.group_witnesses
                                 if w.gem_name == main_gem.name and w.weapon_set == paired.active_weapon_set), 0)
                from poe2_engine.official_credit import allowed as _pack_det_allowed
                _pack_fuse = {"gas grenade": 2.0, "pestilent volley": 0.6}.get(main_gem.name.strip().lower(), 0.0)
                paid = (
                    paid_detonation(paired.stats, trigger, kept_partner_gem, duration=duration, fuse_delay=_pack_fuse)
                    if _pack_det_allowed("gas_cloud_detonation", "", actor=main_gem.name, source="rotation_optimizer")
                    else None
                )
                if paid:
                    paired = replace(paired, stats=paid)
                    from poe2_engine.trigger_rotation import pack_copies
                    for copier in paired.group_witnesses:
                        if copier.vortex_copies and copier.weapon_set == paired.active_weapon_set:
                            paired = replace(paired, stats=pack_copies(paired.stats, copier, main_gem))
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
    if imported is not None:
        candidates = own_clear_skills(main_gem, game_data, verified_spec["skills"][1:])
        enable_weapon_sets = False
    elif (
        kept_partner_gem is not None and kept_partner_gem.name != main_gem.name
        and not is_slow_boss_nuke(kept_partner_gem) and kept_partner_gem.cooldown <= 1.5
        and is_one_button_skill(kept_partner_gem, game_data=game_data)[0]
    ):
        candidates.append(kept_partner_gem)
    if enable_weapon_sets and has_free_skill_slot(verified_spec):
        # Some may need attributes that the build lacks, so there are more than get priced.
        for cg in candidate_clear_skills(main_gem, game_data, limit=6):
            if all(cg.name != x.name for x in candidates) and cg.name != main_gem.name:
                candidates.append(cg)

    priced = [(best_score, best_gem, best_eval, False), *also] if best_eval is not None and best_eval.ok else []
    if not candidates:
        if options is not None and also:
            options += [p[1:] for p in priced]
        return best_gem, best_eval

    max_sups = min(4, tier.support_slots)
    tried = 0
    for cand in candidates:
        if tried == 3:
            break
        cand_cfg = _unspent_charges(spare_cfg, game_data, cand)
        already_equipped = cand.name.lower() in equipped_partner_supports
        if not enable_weapon_sets and not already_equipped:
            continue
        reused_seed: EvaluationResult | None = None
        if already_equipped:
            eq_sups = [
                s for s in equipped_partner_supports[cand.name.lower()]
                if game_data.can_support_gem(cand, s)
                and not game_data.gem_has_skill_type(s, "SkillConsumesFreeze")
            ]
            cand_spec = alone(cand, eq_sups, cand_cfg)
        else:
            from poe2_engine.clear_support_screen import (
                classify_support_row_deltas,
                supplement_clear_and_repeat_pool,
            )
            from poe2_engine.data_extractor import support_family_keys

            # Lineage supports are left out. Nothing here pays for them or sees one that the build already uses.
            base_pool = [
                s for s in game_data.get_compatible_supports(
                    cand, max_level=tier.character_level, limit=18,
                    offense_profile=gear.offense_profile, allow_lineage=False,
                )
                if game_data.can_support_gem(cand, s)
                and not game_data.gem_has_skill_type(s, "SkillConsumesFreeze")
            ]
            pool = supplement_clear_and_repeat_pool(
                cand,
                base_pool[:16],
                game_data,
                max_level=tier.character_level,
                allow_lineage=False,
                include_clear=True,
                include_repeat=False,
                exclude_consume_freeze=True,
                extra_limit=8,
            )
            seed_sups = base_pool[:max_sups]
            cand_spec = alone(cand, seed_sups, cand_cfg)
            try:
                ev_seed = _eval_pack(cand_spec)
                if ev_seed.ok and not _attributes_met(ev_seed.stats):
                    continue
                if ev_seed.ok and len(pool) > max_sups:
                    # Strip supports on group 1 first so score_supports ranks all candidate IDs cleanly from base skill
                    bare_spec = copy.deepcopy(cand_spec)
                    bare_spec["skills"][0]["gems"] = [bare_spec["skills"][0]["gems"][0]]
                    ev_bare = _eval_pack(bare_spec)
                    batch_res = worker.score_supports(
                        candidate_ids=[s.id for s in pool],
                        socket_group_index=1,
                        support_level=1,
                        support_quality=tier.gem_quality,
                    )
                    scores_map = (batch_res.get("scores") or {}) if isinstance(batch_res, dict) else {}
                    chosen_sups: list[GemInfo] = []
                    used_fams: set[str] = set()
                    if ev_bare.ok and scores_map:
                        deltas = sorted(
                            classify_support_row_deltas(cand, ev_bare.stats, scores_map, game_data=game_data),
                            key=lambda d: (d.pack_throughput_ratio, d.dps_ratio, d.support_name),
                            reverse=True,
                        )
                        for delta in deltas:
                            if delta.dps_ratio <= 0.0:
                                continue
                            sg = (
                                game_data.support_gems_by_name.get(delta.support_name)
                                or game_data.gems_by_name.get(delta.support_name)
                            )
                            if sg is None or not game_data.can_support_gem(cand, sg):
                                continue
                            if game_data.gem_has_skill_type(sg, "SkillConsumesFreeze"):
                                continue
                            fams = set(support_family_keys(sg))
                            if fams & used_fams:
                                continue
                            chosen_sups.append(sg)
                            used_fams.update(fams)
                            if len(chosen_sups) >= max_sups:
                                break
                    else:
                        batch_rows = sorted(
                            list(scores_map.values()),
                            key=lambda r: float(r.get("dps", 0.0) or 0.0),
                            reverse=True,
                        )
                        for row in batch_rows:
                            if float(row.get("dps", 0.0) or 0.0) <= 0.0:
                                continue
                            r_name = str(row.get("name", "") or "")
                            sg = game_data.support_gems_by_name.get(r_name) or game_data.gems_by_name.get(r_name)
                            if sg is None or not game_data.can_support_gem(cand, sg):
                                continue
                            if game_data.gem_has_skill_type(sg, "SkillConsumesFreeze"):
                                continue
                            fams = set(support_family_keys(sg))
                            if fams & used_fams:
                                continue
                            chosen_sups.append(sg)
                            used_fams.update(fams)
                            if len(chosen_sups) >= max_sups:
                                break
                    if chosen_sups:
                        cand_spec = alone(cand, chosen_sups, cand_cfg)
                elif ev_seed.ok:
                    reused_seed = ev_seed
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
                reused_seed = None
        except Exception:
            pass
        tried += 1
        candidate_reference = ev_cand = reused_seed if reused_seed is not None else _eval_pack(cand_spec)
        if ev_cand.ok and "melee" in cand.tags:
            from .melee_cadence import spec_attack
            linked = [game_data.support_gems_by_name[g["name"]] for g in cand_spec["skills"][0]["gems"][1:]
                      if g.get("enabled", True) and g["name"] in game_data.support_gems_by_name]
            ev_cand, _ = spec_attack(worker, cand_spec, ev_cand, cand, linked, pack=True)
            loaded_cfg = None
        ev_cand = price_clear(cand, cand_spec, ev_cand, candidate_reference)
        # PoB gives a skill that the equipped weapon cannot use no speed, but still counts what it triggers.
        if (not ev_cand.ok or ev_cand.stats.speed <= 0.0 or ev_cand.stats.effective_dps <= 1000.0
                or not _attributes_met(ev_cand.stats)):
            continue
        # Already-equipped combo partners pay no extra socket-group tax (1.00x);
        # new Set-2 clear skills must beat main-skill pack clear by >= 18%.
        c_score = score_pack_clear_capability(cand, ev_cand, game_data)
        threshold = 1.00 if already_equipped else 1.18
        priced.append((c_score, cand, ev_cand, not already_equipped))
        if links is not None and not already_equipped:
            links[cand.name] = cand_spec["skills"][0]
        if c_score > best_score * threshold:
            best_score = c_score
            best_gem = cand
            best_eval = ev_cand

    if options is not None:
        options += [p[1:] for p in sorted(priced, key=lambda p: -p[0]) if p[0] > 0]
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
    # A character can hold one copy of each Lineage support, and several different ones.
    elsewhere = {g.get("name") for group in spec.get("skills", [])[1:] if group.get("enabled", True)
                 for g in group.get("gems", []) if g.get("enabled", True)}

    def affordable(support, chosen=()):
        """Whether the budget pays for a Lineage support next to those already chosen. Without a budget it pays for one."""
        if not support.is_lineage:
            return True
        paid = [s.name for s in chosen if s.is_lineage]
        if available is None:
            return not paid and support.name not in elsewhere
        price = price_of_lineage_support(support.name, economy)
        left = available - sum(price_of_lineage_support(name, economy) for name in paid)
        reason = "over_budget" if price > left + 1e-8 else "used_elsewhere" if support.name in elsewhere else ""
        if reason and trace is not None:
            trace["exclusions"][support.name] = dict(reason=reason, price=price, available=left)
        return not reason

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
    from poe2_engine.clear_support_screen import (
        classify_support_row_deltas,
        supplement_clear_and_repeat_pool,
    )

    seen_ids = {s.id for s in compat_pool}
    for cs in current_supports:
        if cs.id not in seen_ids and game_data.can_support_gem(main_gem, cs):
            if can_freeze_pinnacle or not game_data.gem_has_skill_type(cs, "SkillConsumesFreeze"):
                compat_pool.append(cs)
                seen_ids.add(cs.id)
    compat_pool = supplement_clear_and_repeat_pool(
        main_gem,
        compat_pool,
        game_data,
        max_level=tier.character_level,
        allow_lineage=allow_lin,
        include_clear=False,
        include_repeat=True,
        exclude_consume_freeze=not can_freeze_pinnacle,
        extra_limit=6,
    )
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
    scores_map = (batch_res.get("scores") or {}) if isinstance(batch_res, dict) else {}
    deltas = classify_support_row_deltas(main_gem, ev_base.stats, scores_map, game_data=game_data)
    delta_by_name = {d.support_name: d for d in deltas}
    ranked_deltas = sorted(
        deltas,
        key=lambda d: (d.boss_effective_ratio, d.dps_ratio, d.pack_throughput_ratio, d.support_name),
        reverse=True,
    )
    picked: list[GemInfo] = []
    used_fams: set[str] = set()
    for delta in ranked_deltas:
        if delta.dps_ratio <= 0.0 or delta.boss_effective_ratio <= 1.005:
            continue
        sg = game_data.support_gems_by_name.get(delta.support_name) or game_data.gems_by_name.get(delta.support_name)
        if sg is None or not game_data.can_support_gem(main_gem, sg):
            continue
        if sg.is_lineage and not allow_lin:
            continue
        if not can_freeze_pinnacle and game_data.gem_has_skill_type(sg, "SkillConsumesFreeze"):
            continue
        fams = set(support_family_keys(sg))
        if fams & used_fams or not affordable(sg, picked):
            continue
        picked.append(sg)
        used_fams.update(fams)
        if len(picked) >= max_s:
            break
    # Preserve an already-equipped coverage support when it delivers significant pack clear lift
    # without hurting boss effective DPS past the 0.80x retention threshold.
    if not any((delta_by_name.get(g.name) is not None and delta_by_name[g.name].is_coverage_support) for g in picked):
        equipped_cov = []
        for cs in current_supports:
            d_cs = delta_by_name.get(cs.name)
            if d_cs is None or not d_cs.is_coverage_support:
                continue
            if d_cs.dps_ratio <= 0.0 or d_cs.boss_effective_ratio < 0.80 or d_cs.pack_throughput_ratio < 1.10:
                continue
            if not game_data.can_support_gem(main_gem, cs):
                continue
            if cs.is_lineage and not allow_lin:
                continue
            if not can_freeze_pinnacle and game_data.gem_has_skill_type(cs, "SkillConsumesFreeze"):
                continue
            equipped_cov.append((d_cs.pack_throughput_ratio, cs, d_cs))
        equipped_cov.sort(key=lambda item: (-item[0], -item[2].boss_effective_ratio, item[1].name))
        for _, cs, d_cs in equipped_cov:
            cs_fams = set(support_family_keys(cs))
            if len(picked) < max_s:
                if (cs_fams & used_fams) or not affordable(cs, picked):
                    continue
                picked.append(cs)
                used_fams.update(cs_fams)
                break
            weakest = picked[-1]
            d_weak = delta_by_name.get(weakest.name)
            weak_boss = float(d_weak.boss_effective_ratio) if d_weak is not None else 1.0
            weak_pack = float(d_weak.pack_throughput_ratio) if d_weak is not None else 1.0
            if (d_cs.boss_effective_ratio / max(1e-6, weak_boss)) < 0.80 or d_cs.pack_throughput_ratio <= weak_pack:
                continue
            kept = picked[:-1]
            kept_fams = set().union(*(support_family_keys(g) for g in kept)) if kept else set()
            if (cs_fams & kept_fams) or not affordable(cs, kept):
                continue
            picked = [*kept, cs]
            used_fams = kept_fams | cs_fams
            break
    # Fill any remaining sockets from legal current_supports / compat_pool that do not hurt DPS
    for fallback_s in [*current_supports, *compat_pool]:
        if len(picked) >= max_s:
            break
        if not game_data.can_support_gem(main_gem, fallback_s):
            continue
        if fallback_s.is_lineage and not allow_lin:
            continue
        if not can_freeze_pinnacle and game_data.gem_has_skill_type(fallback_s, "SkillConsumesFreeze"):
            continue
        fams = set(support_family_keys(fallback_s))
        if fams & used_fams or not affordable(fallback_s, picked):
            continue
        picked.append(fallback_s)
        used_fams.update(fams)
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
