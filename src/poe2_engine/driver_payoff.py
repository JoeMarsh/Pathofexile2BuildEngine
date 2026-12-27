"""First-class `{driver + payoff}` joint evaluation for Stage-1 search, tree SA, and support selection.

Generalizes `energy_trigger._value()` into a single fast, strictly registry-gated joint evaluator:
- Only `verified` interactions in `verified_interactions.json` (checked via `official_credit.allowed`)
  may earn positive payoff credit. Unverified (`Tier 2`) and disproved (`Tier 3`) rules earn strictly 0.
- `PayoffContext(kind="none")` is a zero-overhead fast path (`needs_group_witness=False`,
  `apply_joint_stats_to_eval` returns `ev` untouched by identity).
- Supports safe composition of `spark_repeat_hits` + `energy_triggered_spell`, algebraic `herald_decay`,
  `elemental_discharge`, `doedre_toads`, and verified `producer_consumer` rotations.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass, replace
from math import isfinite
from typing import Any, Literal

from .data_extractor import GameData, GemInfo
from .pob_runtime import BuildStats, EvaluationResult, GroupWitness
from .rotation_optimizer import SUSTAINED_BOSS_HORIZON_SECONDS, mana_sustainability_factor

PayoffKind = Literal[
    "none",
    "energy_meta",
    "spark_repeat",
    "herald_decay",
    "support_discharge",
    "curse_toads",
    "producer_consumer",
]

_SPARK_TREE_KEYWORDS: tuple[tuple[str, float], ...] = (
    ("skill effect duration", 7.0),
    ("projectile speed", 6.5),
    ("additional projectile", 5.5),
)

_DECAY_TREE_KEYWORDS: tuple[tuple[str, float], ...] = (
    ("chaos damage", 8.0),
    ("damage over time", 4.0),
    ("area of effect", 5.0),
    ("attack speed", 6.0),
)

_DISCHARGE_TREE_KEYWORDS: tuple[tuple[str, float], ...] = (
    ("elemental damage", 6.0),
    ("chance to ignite", 6.5),
    ("area of effect", 5.0),
    ("intelligence", 4.5),
)

_TOADS_TREE_KEYWORDS: tuple[tuple[str, float], ...] = (
    ("chaos damage", 7.0),
    ("area of effect", 5.5),
    ("cast speed", 5.0),
    ("curse", 5.0),
)

_SKIP_PARTNER_PREFIXES = ("clear", "set-2 clear", "travel (")

# Cache keyed by function object identity so monkeypatching in tests is always respected.
_PAID_STATS_SIG_CACHE: tuple[Any, bool] | None = None


@dataclass(frozen=True)
class PayoffContext:
    """Describes an active, verified `{driver + payoff}` relationship on a candidate build."""

    kind: PayoffKind = "none"
    rule_id: str = ""
    rule_part: str = ""
    driver_gem: GemInfo | None = None
    payoff_gem: GemInfo | None = None
    host_gem: GemInfo | None = None
    needs_group_witness: bool = False
    extra_tree_keywords: tuple[tuple[str, float], ...] = ()
    one_button: bool = False


@dataclass(frozen=True)
class JointValue:
    """Joint boss output, Mana sustainability, and adjusted BuildStats for a `{driver + payoff}` unit."""

    realized_dps: float
    mana_factor: float
    sustained_dps: float
    adjusted_stats: BuildStats
    payoff_share: float = 0.0
    note: str = ""


def _dedupe_keywords(pairs: list[tuple[str, float]]) -> tuple[tuple[str, float], ...]:
    best: dict[str, float] = {}
    order: list[str] = []
    for phrase, weight in pairs:
        if phrase not in best:
            order.append(phrase)
            best[phrase] = float(weight)
        elif weight > best[phrase]:
            best[phrase] = float(weight)
    return tuple((p, best[p]) for p in order)


def _call_energy_paid_stats(
    game_data: GameData,
    main_gem: GemInfo,
    ev: EvaluationResult,
    st: BuildStats,
    *,
    one_button: bool = False,
) -> tuple[BuildStats, str]:
    """Call `energy_trigger.paid_stats`, supporting both legacy 4-arg and `one_button=` signatures."""
    global _PAID_STATS_SIG_CACHE
    from . import energy_trigger

    fn = energy_trigger.paid_stats
    if _PAID_STATS_SIG_CACHE is not None and _PAID_STATS_SIG_CACHE[0] is fn:
        accepts_ob = _PAID_STATS_SIG_CACHE[1]
    else:
        accepts_ob = False
        try:
            sig = inspect.signature(fn)
            accepts_ob = "one_button" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            accepts_ob = False
        _PAID_STATS_SIG_CACHE = (fn, accepts_ob)
    if accepts_ob:
        return fn(game_data, main_gem, ev, st, one_button=one_button)
    return fn(game_data, main_gem, ev, st)


def _energy_meta_keywords(
    host_gem: GemInfo | None,
    driver_gem: GemInfo | None,
    payload_gem: GemInfo | None,
    *,
    include_spark: bool = False,
) -> tuple[tuple[str, float], ...]:
    kws: list[tuple[str, float]] = [
        ("energy", 7.5),
        ("meta", 4.5),
        ("triggered", 5.5),
        ("spell damage", 5.5),
        ("mana regeneration", 5.5),
        ("mana cost efficiency", 5.0),
    ]
    host_text = (
        f"{getattr(host_gem, 'name', '')} {getattr(host_gem, 'description', '')}".lower()
        if host_gem is not None
        else ""
    )
    tags: set[str] = set()
    for g in (driver_gem, payload_gem):
        if g is not None:
            tags.update(t.lower() for t in (g.tags or ()))
    is_ailment_host = "ailment" in host_text
    is_crit_host = "critical" in host_text
    if is_ailment_host:
        kws.extend([
            ("chance to inflict elemental ailments", 8.5),
            ("elemental ailment", 7.0),
            ("ailment", 5.5),
        ])
    if is_crit_host:
        kws.extend([
            ("critical hit chance", 8.5),
            ("critical damage bonus", 6.5),
            ("spell critical", 7.5),
        ])
    if "lightning" in tags:
        kws.append(("lightning damage", 5.0))
        if is_ailment_host:
            kws.append(("chance to shock", 6.5))
    if "cold" in tags:
        kws.append(("cold damage", 5.0))
        if is_ailment_host:
            kws.append(("freeze buildup", 6.5))
    if "fire" in tags:
        kws.append(("fire damage", 5.0))
        if is_ailment_host:
            kws.append(("chance to ignite", 6.5))
    if "chaos" in tags:
        kws.append(("chaos damage", 5.0))
    if "physical" in tags:
        kws.append(("physical damage", 4.5))
    if include_spark:
        kws.extend(_SPARK_TREE_KEYWORDS)
    return _dedupe_keywords(kws)


def _iter_enabled_other_gems(
    game_data: GameData,
    skills: list[dict[str, Any]],
    main_idx: int,
) -> list[tuple[dict[str, Any], GemInfo]]:
    out: list[tuple[dict[str, Any], GemInfo]] = []
    for idx, grp in enumerate(skills):
        if idx == main_idx or not isinstance(grp, dict) or not grp.get("enabled", True):
            continue
        lbl = str(grp.get("label", "") or "").strip().lower()
        if lbl.startswith(_SKIP_PARTNER_PREFIXES):
            continue
        gems = grp.get("gems") or ()
        if not gems:
            continue
        head = gems[0]
        if not isinstance(head, dict) or not head.get("enabled", True):
            continue
        name = str(head.get("name", "") or "").strip()
        gem = game_data.gems_by_name.get(name)
        if gem is not None and not gem.is_support:
            out.append((grp, gem))
    return out


def _first_supported_part(rule: Any) -> str:
    parts = getattr(rule, "parts", None) or ()
    if not parts:
        return ""
    for part in parts:
        pid = str(getattr(part, "id", part) or "")
        if pid and rule.part_supported(pid):
            return pid
    return ""


def _detect_producer_consumer(
    game_data: GameData,
    main_gem: GemInfo,
    other_groups: list[tuple[dict[str, Any], GemInfo]],
) -> PayoffContext | None:
    from . import charge_cycle, gas_rotation, rotation_optimizer
    from .mechanic_primitives import classify_interaction_tier, load_verified_interactions
    from .official_credit import allowed

    if not other_groups:
        return None
    other_gems = [g for _, g in other_groups]

    # 1. Verified Wall Shatter (e.g. Shield Wall + Slam / Warcry / Shield Charge / Totem Slam)
    is_barricade = rotation_optimizer.requires_wall_shatter(main_gem) or (
        game_data.gem_has_skill_type(main_gem, "Wall")
        and "explode when shattered" in (main_gem.description or "").lower()
    )
    if is_barricade:
        for other in other_gems:
            ot = {t.lower() for t in (other.tags or ())}
            if other.spirit_cost > 0 or ot & {"meta", "minion", "curse", "mark"}:
                continue
            name_low = other.name.strip().lower()
            if name_low == "shield charge":
                part = "shield_charge"
            elif "warcry" in ot:
                part = "warcry"
            elif "totem" in ot and "slam" in ot and not (ot & {"conditional", "meta"}):
                part = "totem_slam"
            elif "slam" in ot:
                part = "slam"
            else:
                continue
            if allowed(
                "shield_wall_slam_shatter",
                part,
                actor=main_gem.name,
                action=other.name,
                source="driver_payoff",
            ):
                return PayoffContext(
                    kind="producer_consumer",
                    rule_id="shield_wall_slam_shatter",
                    rule_part=part,
                    driver_gem=other,
                    payoff_gem=main_gem,
                    needs_group_witness=True,
                    extra_tree_keywords=(
                        ("area of effect", 6.0),
                        ("warcry", 5.0),
                        ("cooldown recovery", 5.0),
                        ("attack speed", 5.0),
                    ),
                    one_button=False,
                )

    # 2. Verified Destructible Object Proxies (Tempest Bell, Frost Wall, Orb of Storms, etc.)
    try:
        catalog, _ = rotation_optimizer._get_proxy_catalog_and_registry()
        objs_by_low = {k.strip().lower(): v for k, v in (catalog.destructible_objects or {}).items()}
    except Exception:
        objs_by_low = {}
    if objs_by_low:
        registry = load_verified_interactions()
        main_tags = set(main_gem.tags or ())
        for other in other_gems:
            other_tags = set(other.tags or ())
            if other_tags & {"curse", "mark"}:
                continue
            for spawner, consumer, sp_tags, co_tags in (
                (main_gem, other, main_tags, other_tags),
                (other, main_gem, other_tags, main_tags),
            ):
                if spawner.name.strip().lower() not in objs_by_low:
                    continue
                if co_tags & {"curse", "mark"}:
                    continue
                if spawner.name.strip().lower() == "tempest bell":
                    co_tags_l = {str(t).strip().lower() for t in co_tags}
                    co_wt_l = {str(w).strip().lower() for w in (getattr(consumer, "weapon_types", ()) or ())}
                    if "strike" not in co_tags_l or (
                        co_wt_l
                        and not any(w in ("staff", "quarterstaff", "warstaff") or "quarterstaff" in w for w in co_wt_l)
                    ):
                        continue
                tier, rule = classify_interaction_tier(
                    spawner.name,
                    consumer.name,
                    registry,
                    producer_tags=sp_tags,
                    consumer_tags=co_tags,
                )
                if tier != 1 or rule is None or not rule.is_verified:
                    continue
                part = _first_supported_part(rule)
                if not allowed(
                    rule.id,
                    part,
                    actor=spawner.name,
                    action=consumer.name,
                    source="driver_payoff",
                ):
                    continue
                kws: list[tuple[str, float]] = [
                    ("attack speed", 6.5) if "attack" in co_tags else ("cast speed", 6.5),
                    ("area of effect", 5.5),
                ]
                for elem in ("fire", "cold", "lightning", "chaos", "physical"):
                    if elem in sp_tags or elem in co_tags:
                        kws.append((f"{elem} damage", 5.0))
                return PayoffContext(
                    kind="producer_consumer",
                    rule_id=rule.id,
                    rule_part=part,
                    driver_gem=consumer,
                    payoff_gem=spawner,
                    needs_group_witness=True,
                    extra_tree_keywords=_dedupe_keywords(kws),
                    one_button=False,
                )

    # 3. Verified Gas Cloud / Toxic Growth detonation pairs
    if main_gem.name == "Toxic Growth":
        for other in other_gems:
            if gas_rotation.has_direct_cloud(game_data, other) and allowed(
                "toxic_growth_outside_poison",
                "growth",
                actor=other.name,
                action=main_gem.name,
                source="driver_payoff",
            ):
                return PayoffContext(
                    kind="producer_consumer",
                    rule_id="toxic_growth_outside_poison",
                    rule_part="growth",
                    driver_gem=other,
                    payoff_gem=main_gem,
                    needs_group_witness=True,
                    extra_tree_keywords=(
                        ("chaos damage", 6.5),
                        ("poison", 6.0),
                        ("area of effect", 5.5),
                        ("attack speed", 5.5),
                    ),
                    one_button=False,
                )
    elif gas_rotation.has_direct_cloud(game_data, main_gem):
        gas_part = "grenade_explosion" if "grenade" in (main_gem.tags or ()) else "explosion"
        for other in other_gems:
            if gas_rotation.has_ignited_trail(game_data, other) and allowed(
                "ignited_ground_gas_explosion",
                gas_part,
                actor=other.name,
                action=main_gem.name,
                source="driver_payoff",
            ):
                return PayoffContext(
                    kind="producer_consumer",
                    rule_id="ignited_ground_gas_explosion",
                    rule_part=gas_part,
                    driver_gem=other,
                    payoff_gem=main_gem,
                    needs_group_witness=True,
                    extra_tree_keywords=(
                        ("fire damage", 6.5),
                        ("area of effect", 6.0),
                        ("movement speed", 5.5),
                    ),
                    one_button=False,
                )

    # 4. Verified Charge Cycle (Greentusk + Engage -> Frenzy Spender)
    if (
        charge_cycle.needs_frenzy(game_data, main_gem)
        or charge_cycle.may_spend_frenzy(game_data, main_gem)
        or charge_cycle.takes_one_charge(main_gem)
    ):
        part = "single_charge" if charge_cycle.takes_one_charge(main_gem) else "refill"
        for other in other_gems:
            if (
                game_data.gem_has_skill_type(other, "GeneratesCharges")
                and game_data.gem_has_skill_type(other, "SkillConsumesParried")
                and allowed(
                    "greentusk_pair_refill",
                    part,
                    actor=other.name,
                    action=main_gem.name,
                    source="driver_payoff",
                )
            ):
                return PayoffContext(
                    kind="producer_consumer",
                    rule_id="greentusk_pair_refill",
                    rule_part=part,
                    driver_gem=other,
                    payoff_gem=main_gem,
                    needs_group_witness=True,
                    extra_tree_keywords=(
                        ("attack speed", 6.5),
                        ("frenzy charge", 7.0),
                        ("accuracy", 5.5),
                        ("critical", 5.5),
                    ),
                    one_button=False,
                )

    return None


def detect_payoff_context(
    game_data: GameData,
    main_gem: GemInfo | None,
    spec_skills: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None,
    *,
    one_button: bool = False,
    gear: Any | None = None,
    main_socket_group: int = 1,
) -> PayoffContext:
    """Data-driven detection of verified `{driver + payoff}` contexts from skills, gems, and rules.

    Returns `PayoffContext(kind="none")` (zero overhead) when no verified payoff is active.
    """
    if main_gem is None:
        return PayoffContext(kind="none", one_button=one_button)

    from . import discharge, energy_trigger, granted_synergies, spark_hits, toads
    from .official_credit import allowed

    skills = [g for g in (spec_skills or ()) if isinstance(g, dict)]
    main_idx = max(0, int(main_socket_group or 1) - 1)
    main_group = skills[main_idx] if main_idx < len(skills) else None
    main_supports: list[str] = []
    if main_group is not None:
        for entry in (main_group.get("gems") or ())[1:]:
            if isinstance(entry, dict) and entry.get("enabled", True):
                sname = str(entry.get("name", "") or "").strip()
                if sname and sname in game_data.support_gems_by_name:
                    main_supports.append(sname)

    is_spark = main_gem.name.strip().lower() == "spark"
    spark_open = is_spark and allowed(
        spark_hits.RULE, spark_hits.PART, actor="Spark", action="detect", source="driver_payoff"
    )
    other_groups = _iter_enabled_other_gems(game_data, skills, main_idx)

    # 1. Energy Meta (Cast on Elemental Ailment / Cast on Critical + verified triggerable payload)
    tg = energy_trigger.trigger_group({"skills": skills, "mainSocketGroup": main_socket_group})
    if tg is not None:
        tg_gems = [g for g in (tg.get("gems") or ()) if isinstance(g, dict) and g.get("enabled", True)]
        if len(tg_gems) > 1:
            host_name = str(tg_gems[0].get("name", "") or "").strip()
            host_gem = game_data.gems_by_name.get(host_name)
            actives = [
                str(g.get("name", "") or "").strip()
                for g in tg_gems[1:]
                if str(g.get("name", "") or "").strip()
                and str(g.get("name", "") or "").strip() not in game_data.support_gems_by_name
            ]
            payload_gem = game_data.gems_by_name.get(actives[0]) if len(actives) == 1 else None
            if (
                host_name in energy_trigger.HOSTS
                and payload_gem is not None
                and energy_trigger.is_payload(game_data, payload_gem)
            ):
                driver_gem: GemInfo | None = None
                rule_part = ""
                if energy_trigger.can_drive(main_gem) and energy_trigger.open_rule(host_name, payload_gem.name):
                    driver_gem = main_gem
                    rule_part = "one_hit_per_use"
                elif not one_button and allowed(
                    energy_trigger.RULE,
                    "second_skill_budgeted",
                    actor=host_name,
                    action=payload_gem.name,
                    source="driver_payoff",
                ):
                    for _, cand_driver in other_groups:
                        if cand_driver.name != host_name and energy_trigger.can_drive(cand_driver):
                            driver_gem = cand_driver
                            rule_part = "second_skill_budgeted"
                            break
                if driver_gem is not None:
                    return PayoffContext(
                        kind="energy_meta",
                        rule_id=energy_trigger.RULE,
                        rule_part=rule_part,
                        driver_gem=driver_gem,
                        payoff_gem=payload_gem,
                        host_gem=host_gem,
                        needs_group_witness=True,
                        extra_tree_keywords=_energy_meta_keywords(
                            host_gem, driver_gem, payload_gem, include_spark=spark_open
                        ),
                        one_button=one_button,
                    )

    # 2. Spark bounded-arena repeat hits (0 extra Lua witness work!)
    if spark_open:
        return PayoffContext(
            kind="spark_repeat",
            rule_id=spark_hits.RULE,
            rule_part=spark_hits.PART,
            driver_gem=main_gem,
            payoff_gem=main_gem,
            host_gem=None,
            needs_group_witness=False,
            extra_tree_keywords=_SPARK_TREE_KEYWORDS,
            one_button=one_button,
        )

    # 3. Verified Herald Decay (Blade Vortex + Herald of Chayula; Ethereal Knives at 0.25 volley share)
    if not one_button:
        for _, grant_gem in other_groups:
            if granted_synergies._role(main_gem, grant_gem) == "decay":
                if main_gem.name == "Blade Vortex":
                    rule_id, rule_part = "blade_vortex_herald_of_chayula_decay", "decay"
                elif main_gem.name in granted_synergies.DECAY_VOLLEYS:
                    rule_id, rule_part = "herald_of_chayula_decay_any_attack", "decay"
                else:
                    rule_id, rule_part = "herald_of_chayula_decay_any_attack", "other_attacks"
                if allowed(rule_id, rule_part, actor=grant_gem.name, action=main_gem.name, source="driver_payoff"):
                    return PayoffContext(
                        kind="herald_decay",
                        rule_id=rule_id,
                        rule_part=rule_part,
                        driver_gem=main_gem,
                        payoff_gem=grant_gem,
                        host_gem=None,
                        needs_group_witness=True,
                        extra_tree_keywords=_DECAY_TREE_KEYWORDS,
                        one_button=one_button,
                    )

    # 4. Support Elemental Discharge (strictly registry-gated via `discharge.offered`)
    if not one_button and discharge.names(main_supports) and discharge.offered(main_gem):
        return PayoffContext(
            kind="support_discharge",
            rule_id=discharge.RULE,
            rule_part=discharge.PART,
            driver_gem=main_gem,
            payoff_gem=game_data.support_gems_by_name.get(discharge.SUPPORT),
            host_gem=None,
            needs_group_witness=True,
            extra_tree_keywords=_DISCHARGE_TREE_KEYWORDS,
            one_button=one_button,
        )

    # 5. Curse + Doedre's Undoing Witchtoads (already priced in `EvaluationResult.from_raw`)
    if toads.carries(main_gem):
        return PayoffContext(
            kind="curse_toads",
            rule_id=toads.RULE,
            rule_part="bursts_on_a_boss",
            driver_gem=main_gem,
            payoff_gem=(
                game_data.gems_by_name.get(toads.BURST)
                or game_data.support_gems_by_name.get(toads.SUPPORT)
            ),
            host_gem=None,
            needs_group_witness=False,
            extra_tree_keywords=_TOADS_TREE_KEYWORDS,
            one_button=one_button,
        )

    # 6. Verified Producer-Consumer rotations (Wall shatter / Bell shockwave / Gas / Charge cycle)
    if not one_button:
        pc_ctx = _detect_producer_consumer(game_data, main_gem, other_groups)
        if pc_ctx is not None:
            return pc_ctx

    # Unused parameter reserved for future gear-derived payoff hooks
    _ = gear
    return PayoffContext(kind="none", one_button=one_button)


def _apply_herald_decay_fast(
    game_data: GameData,
    main_gem: GemInfo,
    ev: EvaluationResult,
    ctx: PayoffContext,
) -> tuple[BuildStats, float, str]:
    """Zero-extra-PoB-call verified Decay projection from witnessed `main` and `grant` groups."""
    from . import blade_rotation, granted_synergies
    from .official_credit import allowed

    st = ev.stats
    if ctx.one_button or st.effective_dps <= 0 or st.speed <= 0 or not ev.group_witnesses:
        return st, 0.0, ""
    here = [w for w in ev.group_witnesses if w.weapon_set in (0, ev.active_weapon_set)]
    main_w = next((w for w in here if w.gem_name == main_gem.name), None)
    if main_w is None:
        return st, 0.0, ""

    grant_w: GroupWitness | None = None
    for w in here:
        if w is main_w:
            continue
        if ctx.payoff_gem is not None and w.gem_name == ctx.payoff_gem.name:
            grant_w = w
            break
        g_obj = game_data.gems_by_name.get(w.gem_name)
        if g_obj is not None and granted_synergies._role(main_gem, g_obj) == "decay":
            grant_w = w
            break
    if grant_w is None:
        return st, 0.0, ""

    if main_gem.name == "Blade Vortex":
        default_rule, default_part = "blade_vortex_herald_of_chayula_decay", "decay"
    elif main_gem.name in granted_synergies.DECAY_VOLLEYS:
        default_rule, default_part = "herald_of_chayula_decay_any_attack", "decay"
    else:
        default_rule, default_part = "herald_of_chayula_decay_any_attack", "other_attacks"
    rule_id = ctx.rule_id or default_rule
    rule_part = ctx.rule_part or default_part
    if not allowed(rule_id, rule_part, actor=grant_w.gem_name, action=main_gem.name, source="driver_payoff"):
        return st, 0.0, ""

    # When `searchedPayoff` is active in Lua, FullDPS already holds the scaled Decay explosion.
    if grant_w.included_in_full_dps:
        payoff_dps = max(0.0, min(st.effective_dps, float(grant_w.own_dps or 0.0)))
        return st, payoff_dps, f"{grant_w.gem_name} searched payoff"

    if main_w.decay_on_hit <= 0 or main_w.hit_chance <= 0 or grant_w.average_damage <= 0:
        return st, 0.0, ""

    parts: dict[str, float] = {}
    st_rot, note = blade_rotation.decay_rotation(
        game_data,
        ev,
        main_w,
        grant_w,
        lambda _extra, _active: ev,
        False,
        (),
        parts,
    )
    if not note or st_rot.effective_dps <= st.effective_dps:
        return st, 0.0, ""
    payoff_dps = max(0.0, float(parts.get("payoff", st_rot.effective_dps - st.effective_dps)))
    return st_rot, payoff_dps, note


def _apply_producer_consumer(
    game_data: GameData,
    main_gem: GemInfo,
    ev: EvaluationResult,
    ctx: PayoffContext,
) -> tuple[BuildStats, float, str, bool]:
    """Price verified producer-consumer rotations using `rotation_optimizer.evaluate_paid_boss_cycle`.

    Returns `(adjusted_stats, payoff_dps, note, mana_already_applied)`.
    """
    from . import charge_cycle, rotation_optimizer
    from .official_credit import allowed

    st = ev.stats
    base_dps = max(0.0, float(st.effective_dps or 0.0))
    if ctx.one_button or not ev.group_witnesses or base_dps <= 0.0:
        return st, 0.0, "", False

    # Double-check explicit registry gate on the context rule before granting any bonus.
    if ctx.rule_id and not allowed(
        ctx.rule_id,
        ctx.rule_part,
        actor=ctx.driver_gem.name if ctx.driver_gem else "",
        action=ctx.payoff_gem.name if ctx.payoff_gem else main_gem.name,
        source="driver_payoff",
    ):
        return st, 0.0, "", False

    main_w = next(
        (w for w in ev.group_witnesses if w.index == 1 or w.gem_name == main_gem.name),
        None,
    )
    main_supports = list(main_w.gems[1:]) if (main_w is not None and len(main_w.gems) > 1) else list(ev.applied_supports)

    rot = rotation_optimizer.evaluate_paid_boss_cycle(
        main_gem,
        main_supports,
        st,
        ev.group_witnesses,
        game_data=game_data,
        one_button=ctx.one_button,
    )

    # Mandatory shatter/charge skills with no valid witnessed partner realize 0 DPS.
    if rot.realized_paid_dps <= 0.0:
        if rotation_optimizer.requires_wall_shatter(main_gem) or charge_cycle.needs_frenzy(game_data, main_gem):
            return replace(st, effective_dps=0.0), 0.0, "missing_prerequisite_partner", False
        return st, 0.0, "", False

    # Charge cycle (full-to-full Mana & Life sustainability baked into `charge_cycle.uptime`)
    if rot.charge_cycle is not None:
        cc = rot.charge_cycle
        cycle_dps = max(0.0, float(rot.realized_paid_dps))
        adj = replace(st, effective_dps=cycle_dps)
        if getattr(cc, "period", 0.0) > 0.0 and st.speed > 0.0:
            adj = replace(
                adj,
                mana_cost=max(0.0, float(cc.mana)) / (float(cc.period) * st.speed),
                life_cost=max(0.0, float(cc.life)) / (float(cc.period) * st.speed),
                mana_per_second_cost=0.0,
                life_per_second_cost=0.0,
            )
        payoff_dps = cycle_dps if charge_cycle.needs_frenzy(game_data, main_gem) else max(0.0, cycle_dps - base_dps)
        return adj, payoff_dps, f"charge_cycle {cc.uses}x", True

    # Recover pre-Mana-throttle joint DPS so `evaluate_joint_value` and `score_evaluation`
    # apply Mana sustainability cleanly once without double-throttling.
    eta = max(0.15, min(1.0, float(rot.mana_throttle_mult or 1.0)))
    pre_mana_dps = float(rot.realized_paid_dps) / eta

    # Verified destructible proxy bonus (e.g. Tempest Bell / Frost Wall / Orb of Storms)
    if rot.proxy_rule_id and rot.proxy_bonus_dps > 0.0:
        if not allowed(
            rot.proxy_rule_id,
            ctx.rule_part,
            actor=ctx.driver_gem.name if ctx.driver_gem else "",
            action=main_gem.name,
            source="driver_payoff",
        ):
            return st, 0.0, "", False
        payoff_dps = float(rot.proxy_bonus_dps) / eta
        new_dps = max(base_dps, pre_mana_dps)
        adj = replace(
            st,
            effective_dps=new_dps,
            pack_share=st.pack_share * base_dps / new_dps if new_dps > 0 else st.pack_share,
            upkeep_mana=float(st.upkeep_mana or 0.0) + max(0.0, float(rot.partner_mana or 0.0)),
        )
        return adj, payoff_dps, f"proxy {rot.proxy_rule_id}", False

    # Verified Wall Shatter cycle (e.g. Shield Wall + Slam / Warcry)
    if rot.shatter_group_index > 0:
        adj = replace(
            st,
            effective_dps=pre_mana_dps,
            upkeep_mana=float(st.upkeep_mana or 0.0) + max(0.0, float(rot.partner_mana or 0.0)),
        )
        payoff_dps = pre_mana_dps if rotation_optimizer.requires_wall_shatter(main_gem) else max(0.0, pre_mana_dps - base_dps)
        return adj, payoff_dps, f"shatter cycle {rot.shatter_cycle_seconds:.2f}s", False

    # Other verified producer-consumer cycles (e.g. Toxic Growth + Gas Arrow, Oil Ground Ignite)
    if pre_mana_dps > base_dps * 1.001:
        adj = replace(
            st,
            effective_dps=pre_mana_dps,
            upkeep_mana=float(st.upkeep_mana or 0.0) + max(0.0, float(rot.partner_mana or 0.0)),
        )
        return adj, max(0.0, pre_mana_dps - base_dps), f"producer_consumer {ctx.rule_id}", False

    return st, 0.0, "", False


def _compute_sustain_factors(
    main_gem: GemInfo | None,
    st: BuildStats,
    *,
    upkeep_mana: float = 0.0,
    horizon_sec: float = SUSTAINED_BOSS_HORIZON_SECONDS,
) -> tuple[float, float, str]:
    """Compute `(mana_factor, life_factor, reject_note)` matching `optimizer.py:4784` semantics."""
    main_tags = set(main_gem.tags) if main_gem is not None else set()
    is_minion_main = "minion" in main_tags
    spd = max(0.25, float(st.speed or 1.0))

    # Life cost check (CI / 1-Life and PoE2 1.0 Lich Eternal Life while ES > 0 CANNOT pay Life costs).
    life_factor = 1.0
    if not is_minion_main:
        life_drain = st.effective_life_drain_per_sec(spd)
        cur_life = float(getattr(st, "life", 0.0) or 0.0)
        if life_drain > 0.0:
            if (
                getattr(st, "chaos_immune", False)
                or cur_life <= 50.0
                or (
                    getattr(st, "eternal_life", False)
                    and float(getattr(st, "energy_shield", 0.0) or 0.0) > 100.0
                )
            ):
                return 0.0, 0.0, "unpayable_life_cost"
            if not getattr(st, "blood_magic", False):
                l_rec = (
                    max(0.0, float(st.life_regen or 0.0))
                    + max(0.0, float(st.life_leech_rate or 0.0))
                    + max(0.0, float(st.life_on_hit_rate or 0.0))
                    + max(40.0, 0.08 * cur_life)
                )
                if life_drain > l_rec * 1.15:
                    life_factor = max(0.10, min(1.0, (l_rec * 1.15) / life_drain))

    if is_minion_main or getattr(st, "blood_magic", False):
        return 1.0, life_factor, ""

    is_refresh = ("totem" in main_tags) or (
        float(getattr(st, "total_dot_dps", 0.0) or 0.0) > float(st.effective_dps or 0.0) * 0.55
        and "duration" in main_tags
    )
    eff_rate = min(0.45, spd) if is_refresh else spd
    eff_upkeep = float(getattr(st, "upkeep_mana", 0.0) or 0.0) + max(0.0, float(upkeep_mana or 0.0))
    st_for_mana = replace(st, upkeep_mana=eff_upkeep) if eff_upkeep > 0.0 else st
    mana_factor = float(
        mana_sustainability_factor(st.mana_cost, eff_rate, st_for_mana, horizon_sec=horizon_sec)[0]
    )
    return max(0.0, min(1.0, mana_factor)), life_factor, ""


def evaluate_joint_value(
    game_data: GameData,
    main_gem: GemInfo | None,
    ev: EvaluationResult,
    ctx: PayoffContext | None,
    *,
    upkeep_mana: float = 0.0,
    horizon_sec: float = SUSTAINED_BOSS_HORIZON_SECONDS,
) -> JointValue:
    """Evaluate joint boss DPS and Mana-sustained DPS for a `{driver + payoff}` build.

    Strictly applies only verified, registry-gated transformations. Failed evaluations or
    negative unreserved Spirit return a zero `JointValue`.
    """
    if ev is None or not ev.ok:
        empty = ev.stats if ev is not None else BuildStats.from_dict({})
        return JointValue(0.0, 0.0, 0.0, empty, 0.0, "eval_failed")

    base_st = ev.stats
    if float(base_st.spirit_unreserved or 0.0) < 0.0:
        return JointValue(0.0, 0.0, 0.0, base_st, 0.0, "negative_spirit")

    base_dps = max(0.0, float(base_st.effective_dps or 0.0))
    if base_dps <= 0.0 or not isfinite(base_dps):
        return JointValue(0.0, 0.0, 0.0, base_st, 0.0, "zero_dps")

    kind: PayoffKind = ctx.kind if ctx is not None else "none"
    st_adj = base_st
    payoff_dps = 0.0
    notes: list[str] = []
    mana_already_applied = False

    if kind == "spark_repeat" and main_gem is not None:
        from . import spark_hits

        st_adj, spark_note = spark_hits.paid_spark_stats(main_gem, ev, base_st)
        payoff_dps = max(0.0, float(st_adj.effective_dps or 0.0) - base_dps)
        if spark_note:
            notes.append(spark_note)

    elif kind == "energy_meta" and main_gem is not None:
        from . import spark_hits

        st_spark, spark_note = spark_hits.paid_spark_stats(main_gem, ev, base_st)
        st_adj, trig_note = _call_energy_paid_stats(
            game_data,
            main_gem,
            ev,
            st_spark,
            one_button=bool(ctx.one_button if ctx is not None else False),
        )
        payoff_dps = max(0.0, float(st_adj.effective_dps or 0.0) - base_dps)
        if spark_note:
            notes.append(spark_note)
        if trig_note:
            notes.append(trig_note)

    elif kind == "herald_decay" and main_gem is not None and ctx is not None:
        st_adj, payoff_dps, decay_note = _apply_herald_decay_fast(game_data, main_gem, ev, ctx)
        if decay_note:
            notes.append(decay_note)

    elif kind == "support_discharge" and main_gem is not None and ctx is not None:
        from . import discharge

        bl = discharge.blasts(main_gem.name, base_st, ev.group_witnesses, ctx.one_button)
        if bl is not None and bl.gain > 0.0 and base_st.speed > 0.0:
            new_dps = base_dps * bl.main_share + bl.dps
            base_mps = max(base_st.mana_cost * base_st.speed, base_st.mana_per_second_cost)
            new_mana_cost = (base_mps * bl.main_share + bl.mana_per_second) / base_st.speed
            st_adj = replace(
                base_st,
                effective_dps=new_dps,
                mana_cost=new_mana_cost,
                mana_per_second_cost=0.0,
                pack_share=base_st.pack_share * base_dps / new_dps if new_dps > 0.0 else base_st.pack_share,
            )
            payoff_dps = max(0.0, float(bl.dps))
            notes.append(f"Elemental Discharge {bl.rate:.2f}/s via {bl.igniter.gem_name}")

    elif kind == "curse_toads" and main_gem is not None:
        from . import toads

        if toads.carries(main_gem) and base_st.skill_flags.get("toads"):
            payoff_dps = base_dps
            notes.append("Doedre's Undoing toads")

    elif kind == "producer_consumer" and main_gem is not None and ctx is not None:
        st_adj, payoff_dps, pc_note, mana_already_applied = _apply_producer_consumer(
            game_data, main_gem, ev, ctx
        )
        if pc_note:
            notes.append(pc_note)

    realized_dps = max(0.0, float(st_adj.effective_dps or 0.0))
    if realized_dps <= 0.0 or not isfinite(realized_dps):
        return JointValue(0.0, 0.0, 0.0, st_adj, 0.0, ", ".join(notes))

    if mana_already_applied:
        mana_factor = 1.0
        life_factor = 1.0
        reject_note = ""
    else:
        mana_factor, life_factor, reject_note = _compute_sustain_factors(
            main_gem, st_adj, upkeep_mana=upkeep_mana, horizon_sec=horizon_sec
        )
    if reject_note:
        return JointValue(0.0, 0.0, 0.0, st_adj, 0.0, reject_note)

    sustained_dps = realized_dps * mana_factor * life_factor
    payoff_share = max(0.0, min(1.0, payoff_dps / realized_dps))
    return JointValue(
        realized_dps=realized_dps,
        mana_factor=mana_factor,
        sustained_dps=sustained_dps,
        adjusted_stats=st_adj,
        payoff_share=payoff_share,
        note=", ".join(notes),
    )


def apply_joint_stats_to_eval(
    game_data: GameData,
    main_gem: GemInfo | None,
    ev: EvaluationResult,
    ctx: PayoffContext | None,
    *,
    upkeep_mana: float = 0.0,
    horizon_sec: float = SUSTAINED_BOSS_HORIZON_SECONDS,
) -> EvaluationResult:
    """Return `ev` updated with verified joint stats, or `ev` untouched when `ctx` is inactive."""
    if ctx is None or ctx.kind == "none" or not ev.ok or main_gem is None:
        return ev
    if float(ev.stats.spirit_unreserved or 0.0) < 0.0:
        return ev
    jv = evaluate_joint_value(
        game_data,
        main_gem,
        ev,
        ctx,
        upkeep_mana=upkeep_mana,
        horizon_sec=horizon_sec,
    )
    if jv.adjusted_stats is ev.stats:
        return ev
    return replace(ev, stats=jv.adjusted_stats)
