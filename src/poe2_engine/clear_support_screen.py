"""Data-driven map-clear and repeat-hit support screening (Component 2D).

Zero hardcoded support name lists: classifies support gems strictly from live
PoB2 `ENGINE_SCORE_SUPPORTS` geometric/duration/speed deltas, shared
`sim._skill_coverage_factor`, and registry-gated `spark_hits.paid_spark_multiplier`.
"""
from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

from .config import BudgetTier
from .data_extractor import GameData, GemInfo, support_family_keys
from .economy import price_of_lineage_support
from .pob_runtime import BuildStats, EvaluationResult, PoBWorker
from .sim import _skill_coverage_factor
from .skill_geometry import resolve_skill_geometry
from .spark_hits import paid_spark_multiplier, paid_spark_stats

__all__ = [
    "CoverageDelta",
    "classify_support_row_deltas",
    "select_clear_and_repeat_candidates",
    "supplement_clear_and_repeat_pool",
    "screen_clear_support_swaps",
]

COVERAGE_RATIO_THRESHOLD = 1.05
REPEAT_HIT_RATIO_THRESHOLD = 1.02

_CLEAR_DESC_MARKERS: tuple[str, ...] = (
    "chain",
    "pierce",
    "fork",
    "extra projectile",
    "additional projectile",
    "in a circle",
    "area of effect",
    "making it larger",
    "splash",
    "split",
)
_CLEAR_NEGATIVE_MARKERS: tuple[str, ...] = (
    "less area",
    "smaller",
    "reduced area",
)
_REPEAT_DESC_MARKERS: tuple[str, ...] = (
    "duration",
    "projectile speed",
    "travel faster",
)
_REPEAT_NEGATIVE_MARKERS: tuple[str, ...] = (
    "less duration",
    "shorter",
    "reduced duration",
    "slower",
    "less projectile speed",
)


@dataclass(frozen=True)
class CoverageDelta:
    """Data-driven single-support delta relative to a baseline `BuildStats`."""

    support_name: str
    support_id: str
    dps_ratio: float
    coverage_ratio: float
    spark_repeat_ratio: float
    pack_throughput_ratio: float
    boss_effective_ratio: float
    is_coverage_support: bool
    is_repeat_hit_support: bool


def _iter_score_rows(
    rows: Mapping[str, dict[str, Any]] | Iterable[dict[str, Any]],
) -> Iterable[tuple[str, dict[str, Any]]]:
    if isinstance(rows, Mapping):
        for key, row in rows.items():
            if isinstance(row, Mapping):
                yield str(row.get("id") or key or ""), dict(row)
    else:
        for row in rows:
            if isinstance(row, Mapping):
                yield str(row.get("id") or ""), dict(row)


def _resolve_support_gem(
    game_data: GameData | None,
    support_name: str,
    support_id: str,
) -> GemInfo | None:
    if game_data is None:
        return None
    if support_name:
        sg = game_data.support_gems_by_name.get(support_name) or game_data.gems_by_name.get(support_name)
        if sg is not None:
            return sg
    if support_id:
        sg = game_data.gems.get(support_id)
        if sg is not None:
            return sg
    return None


def _as_build_stats(stats: Any) -> BuildStats:
    if isinstance(stats, BuildStats):
        return stats
    return BuildStats.from_dict(
        {
            "effectiveDPS": max(0.0, float(getattr(stats, "effective_dps", 0.0) or 0.0)),
            "areaOfEffectMod": max(0.1, float(getattr(stats, "area_of_effect_mod", 1.0) or 1.0)),
            "projectileCount": max(1.0, float(getattr(stats, "projectile_count", 1.0) or 1.0)),
            "chainCount": max(0.0, float(getattr(stats, "chain_count", 0.0) or 0.0)),
            "pierceCount": max(0.0, float(getattr(stats, "pierce_count", 0.0) or 0.0)),
            "forkCount": max(0.0, float(getattr(stats, "fork_count", 0.0) or 0.0)),
            "projectileSpeedMod": max(0.1, float(getattr(stats, "projectile_speed_mod", 1.0) or 1.0)),
            "skillDuration": max(0.0, float(getattr(stats, "skill_duration", 0.0) or 0.0)),
            "speed": max(0.0, float(getattr(stats, "speed", 0.0) or 0.0)),
        }
    )


def _row_to_build_stats(base_stats: BuildStats, row: Mapping[str, Any]) -> BuildStats:
    base_stats = _as_build_stats(base_stats)
    row_dps = max(0.0, float(row.get("dps", 0.0) or 0.0))

    raw_aoe = float(row.get("areaOfEffectMod") or 0.0)
    row_aoe = raw_aoe if raw_aoe > 0.0 else max(0.1, float(base_stats.area_of_effect_mod or 1.0))

    raw_proj = float(row.get("projectileCount") or 0.0)
    row_proj = max(1.0, raw_proj) if raw_proj > 0.0 else max(1.0, float(base_stats.projectile_count or 1.0))

    if "chainCount" in row and row.get("chainCount") is not None:
        row_chain = max(0.0, float(row.get("chainCount") or 0.0))
    else:
        row_chain = max(0.0, float(base_stats.chain_count or 0.0))

    if "pierceCount" in row and row.get("pierceCount") is not None:
        row_pierce = max(0.0, float(row.get("pierceCount") or 0.0))
    else:
        row_pierce = max(0.0, float(base_stats.pierce_count or 0.0))

    if "forkCount" in row and row.get("forkCount") is not None:
        row_fork = max(0.0, float(row.get("forkCount") or 0.0))
    else:
        row_fork = max(0.0, float(base_stats.fork_count or 0.0))

    raw_pspd = float(row.get("projectileSpeedMod") or 0.0)
    row_pspd = max(0.1, raw_pspd) if raw_pspd > 0.0 else max(0.1, float(base_stats.projectile_speed_mod or 1.0))

    raw_dur = row.get("skillDuration")
    if raw_dur is None:
        row_dur = max(0.0, float(base_stats.skill_duration or 0.0))
    else:
        dur_f = max(0.0, float(raw_dur or 0.0))
        row_dur = (
            dur_f
            if dur_f > 0.0
            else (0.0 if float(base_stats.skill_duration or 0.0) <= 0.0 else max(0.0, float(base_stats.skill_duration)))
        )

    raw_speed = float(row.get("speed") or 0.0)
    row_speed = raw_speed if raw_speed > 0.0 else float(base_stats.speed or 0.0)

    return replace(
        base_stats,
        effective_dps=row_dps,
        area_of_effect_mod=row_aoe,
        projectile_count=row_proj,
        chain_count=row_chain,
        pierce_count=row_pierce,
        fork_count=row_fork,
        projectile_speed_mod=row_pspd,
        skill_duration=row_dur,
        speed=row_speed,
    )


def classify_support_row_deltas(
    gem: GemInfo,
    base_stats: BuildStats,
    rows: Mapping[str, dict[str, Any]] | Iterable[dict[str, Any]],
    *,
    game_data: GameData | None = None,
    geometry: Any | None = None,
) -> list[CoverageDelta]:
    """Classify `score_supports` rows into coverage and verified Spark repeat-hit deltas."""
    base_stats = _as_build_stats(base_stats)
    geo = geometry
    if geo is None:
        try:
            geo = resolve_skill_geometry(gem.name, eval_stats=base_stats)
        except Exception:
            geo = None

    base_dps = max(0.0, float(base_stats.effective_dps or 0.0))
    base_aoe = max(0.1, float(base_stats.area_of_effect_mod or 1.0))
    cov_base = max(1e-6, float(_skill_coverage_factor(gem, base_aoe, base_stats, geo)))

    base_spark_mult = paid_spark_multiplier(
        gem.name,
        max(0.0, float(base_stats.skill_duration or 0.0)),
        max(0.1, float(base_stats.projectile_speed_mod or 1.0)),
        max(1.0, float(base_stats.projectile_count or 1.0)),
        action="support_screen",
    )

    deltas: list[CoverageDelta] = []
    for raw_id, row in _iter_score_rows(rows):
        support_name = str(row.get("name", "") or "").strip()
        support_id = raw_id
        if (not support_name or not support_id) and game_data is not None:
            resolved = _resolve_support_gem(game_data, support_name, support_id)
            if resolved is not None:
                support_name = support_name or resolved.name
                support_id = support_id or resolved.id

        row_stats = _row_to_build_stats(base_stats, row)
        row_dps = row_stats.effective_dps
        dps_ratio = (row_dps / base_dps) if base_dps > 0.0 else (1.0 if row_dps > 0.0 else 0.0)

        cov_row = float(_skill_coverage_factor(gem, row_stats.area_of_effect_mod, row_stats, geo))
        coverage_ratio = cov_row / cov_base

        row_spark_mult = paid_spark_multiplier(
            gem.name,
            row_stats.skill_duration,
            row_stats.projectile_speed_mod,
            row_stats.projectile_count,
            action="support_screen",
        )
        spark_repeat_ratio = row_spark_mult / max(1.0, base_spark_mult)

        pack_throughput_ratio = dps_ratio * coverage_ratio
        boss_effective_ratio = dps_ratio * spark_repeat_ratio

        deltas.append(
            CoverageDelta(
                support_name=support_name,
                support_id=support_id,
                dps_ratio=dps_ratio,
                coverage_ratio=coverage_ratio,
                spark_repeat_ratio=spark_repeat_ratio,
                pack_throughput_ratio=pack_throughput_ratio,
                boss_effective_ratio=boss_effective_ratio,
                is_coverage_support=coverage_ratio > COVERAGE_RATIO_THRESHOLD,
                is_repeat_hit_support=spark_repeat_ratio > REPEAT_HIT_RATIO_THRESHOLD,
            )
        )
    return deltas


def select_clear_and_repeat_candidates(
    gem: GemInfo,
    base_stats: BuildStats,
    rows: Mapping[str, dict[str, Any]] | Iterable[dict[str, Any]],
    game_data: GameData,
    *,
    max_clear: int = 6,
    max_repeat: int = 6,
    min_pack_throughput_ratio: float = COVERAGE_RATIO_THRESHOLD,
    min_boss_effective_ratio: float = 1.005,
    max_gem_level: int = 100,
    allow_lineage: bool = True,
    valid_support_names: Collection[str] | None = None,
    exclude_names: Collection[str] | None = None,
    geometry: Any | None = None,
) -> tuple[list[GemInfo], list[GemInfo]]:
    """Return `(repeat_hit_gems, clear_coverage_gems)` from `score_supports` rows.

    Deduplicates non-lineage supports by `support_family_keys` while allowing a
    non-lineage fallback alongside a lineage candidate in the same family so a
    budget-rejected lineage gem never hides its affordable counterpart.
    """
    deltas = classify_support_row_deltas(
        gem,
        base_stats,
        rows,
        game_data=game_data,
        geometry=geometry,
    )
    valid_set = set(valid_support_names) if valid_support_names is not None else None
    exclude_set = set(exclude_names) if exclude_names is not None else set()

    resolved_pairs: list[tuple[CoverageDelta, GemInfo]] = []
    for d in deltas:
        if d.dps_ratio <= 0.0:
            continue
        sg = _resolve_support_gem(game_data, d.support_name, d.support_id)
        if sg is None or not sg.is_support:
            continue
        if sg.name in exclude_set:
            continue
        if valid_set is not None and sg.name not in valid_set:
            continue
        if sg.unlock_level > max_gem_level:
            continue
        if sg.is_lineage and not allow_lineage:
            continue
        if not game_data.can_support_gem(gem, sg):
            continue
        resolved_pairs.append((d, sg))

    def _pick_top(
        items: list[tuple[CoverageDelta, GemInfo]],
        limit: int,
    ) -> list[GemInfo]:
        out: list[GemInfo] = []
        seen_names: set[str] = set()
        used_non_lineage_fams: set[str] = set()
        for _, sg in items:
            if len(out) >= limit:
                break
            if sg.name in seen_names:
                continue
            fams = set(support_family_keys(sg))
            if not sg.is_lineage and (fams & used_non_lineage_fams):
                continue
            out.append(sg)
            seen_names.add(sg.name)
            if not sg.is_lineage:
                used_non_lineage_fams.update(fams)
        return out

    repeat_items = sorted(
        (
            (d, sg)
            for d, sg in resolved_pairs
            if d.is_repeat_hit_support and d.boss_effective_ratio >= min_boss_effective_ratio
        ),
        key=lambda pair: (
            -pair[0].boss_effective_ratio,
            -pair[0].spark_repeat_ratio,
            -pair[1].unlock_level,
            pair[1].name,
        ),
    )
    clear_items = sorted(
        (
            (d, sg)
            for d, sg in resolved_pairs
            if d.is_coverage_support and d.pack_throughput_ratio >= min_pack_throughput_ratio
        ),
        key=lambda pair: (
            -pair[0].pack_throughput_ratio,
            -pair[0].coverage_ratio,
            -pair[0].dps_ratio,
            -pair[1].unlock_level,
            pair[1].name,
        ),
    )
    return _pick_top(repeat_items, max(0, int(max_repeat))), _pick_top(clear_items, max(0, int(max_clear)))


def supplement_clear_and_repeat_pool(
    gem: GemInfo,
    base_pool: Iterable[GemInfo],
    game_data: GameData,
    *,
    max_level: int = 100,
    allow_lineage: bool = False,
    include_clear: bool = True,
    include_repeat: bool = False,
    exclude_consume_freeze: bool = True,
    extra_limit: int = 8,
) -> list[GemInfo]:
    """Append compatible geometric-coverage and (for Spark) repeat-hit supports to a small batch pool.

    Uses only `gems.json` official descriptions and PoB2 legality gates (zero
    hardcoded support names) so compact `score_supports` batches still probe
    chain/fork/pierce/AoE/projectile/duration/speed supports without evaluating
    the entire 200+ support catalog.
    """
    out: list[GemInfo] = list(base_pool)
    seen_ids = {s.id for s in out}
    seen_names = {s.name for s in out}
    if extra_limit <= 0:
        return out

    # Only probe repeat-hit supplements when the registry rule actually applies to this skill.
    want_repeat = bool(
        include_repeat
        and paid_spark_multiplier(gem.name, 3.5, 2.5, 9.0, action="pool_supplement") > 1.0
    )
    if not include_clear and not want_repeat:
        return out

    candidates: list[tuple[int, int, str, GemInfo]] = []
    for sg in game_data.support_gems:
        if sg.id in seen_ids or sg.name in seen_names:
            continue
        if sg.unlock_level > max_level:
            continue
        if sg.is_lineage and not allow_lineage:
            continue
        if exclude_consume_freeze and game_data.gem_has_skill_type(sg, "SkillConsumesFreeze"):
            continue
        if not game_data.can_support_gem(gem, sg):
            continue
        desc = (sg.description or "").lower()
        tags = {t.lower() for t in sg.tags}
        if "grants_active_skill" in tags and not sg.is_lineage:
            continue
        matched = False
        priority = 0
        if include_clear and any(m in desc for m in _CLEAR_DESC_MARKERS) and not any(
            neg in desc for neg in _CLEAR_NEGATIVE_MARKERS
        ):
            matched = True
            priority = max(priority, 2 if any(k in desc for k in ("chain", "fork", "pierce", "larger")) else 1)
        if want_repeat and any(m in desc for m in _REPEAT_DESC_MARKERS) and not any(
            neg in desc for neg in _REPEAT_NEGATIVE_MARKERS
        ):
            matched = True
            priority = max(priority, 3)
        if matched:
            candidates.append((priority, int(sg.unlock_level), sg.name, sg))

    candidates.sort(key=lambda item: (-item[0], -item[1], item[2]))
    used_non_lineage_fams: set[str] = set()
    for existing in out:
        if not existing.is_lineage:
            used_non_lineage_fams.update(support_family_keys(existing))

    added = 0
    for _, _, _, sg in candidates:
        if added >= extra_limit:
            break
        fams = set(support_family_keys(sg))
        if not sg.is_lineage and (fams & used_non_lineage_fams):
            continue
        out.append(sg)
        seen_ids.add(sg.id)
        seen_names.add(sg.name)
        if not sg.is_lineage:
            used_non_lineage_fams.update(fams)
        added += 1
    return out


def _attributes_met(stats: BuildStats) -> bool:
    return all(
        have + 1e-4 >= need
        for have, need in (
            (stats.str_val, stats.req_str),
            (stats.dex_val, stats.req_dex),
            (stats.int_val, stats.req_int),
        )
    )


def _evaluate_boss_metric(
    game_data: GameData,
    main_gem: GemInfo,
    ev: EvaluationResult,
    supports: list[GemInfo],
    *,
    payoff_ctx: Any | None = None,
    upkeep_mana: float = 0.0,
) -> tuple[float, float]:
    """Return `(sustained_boss_dps, mana_factor)` respecting `spark_hits` and optional `payoff_ctx`."""
    from .rotation_optimizer import SUSTAINED_BOSS_HORIZON_SECONDS, mana_sustainability_factor
    from .verifier import has_unfunded_life_cost_drain

    if not ev.ok or ev.stats.spirit_unreserved < 0.0:
        return 0.0, 0.0
    st = ev.stats
    if st.effective_dps <= 0.0:
        return 0.0, 0.0
    if st.life_cost > 0.0:
        if st.life <= 50.0 or (st.eternal_life and st.energy_shield > 100.0) or has_unfunded_life_cost_drain(st):
            return 0.0, 0.0

    if payoff_ctx is not None:
        if callable(payoff_ctx):
            res = payoff_ctx(ev, supports)
            if isinstance(res, tuple) and len(res) >= 2:
                return max(0.0, float(res[0])), max(0.0, min(1.0, float(res[1])))
            return max(0.0, float(res)), 1.0
        if getattr(payoff_ctx, "kind", "none") != "none":
            try:
                from .driver_payoff import evaluate_joint_value

                jv = evaluate_joint_value(
                    game_data,
                    main_gem,
                    ev,
                    payoff_ctx,
                    upkeep_mana=upkeep_mana,
                    horizon_sec=SUSTAINED_BOSS_HORIZON_SECONDS,
                )
                return max(0.0, float(jv.sustained_dps)), max(0.0, min(1.0, float(jv.mana_factor)))
            except Exception:
                pass

    st_boss, _ = paid_spark_stats(main_gem, ev, st)
    if st_boss.effective_dps <= 0.0:
        return 0.0, 0.0
    if "minion" in {t.lower() for t in main_gem.tags} or st_boss.blood_magic or st_boss.has_infernal_flame:
        return float(st_boss.effective_dps), 1.0

    st_mana = replace(st_boss, upkeep_mana=upkeep_mana) if upkeep_mana > 0.0 else st_boss
    eff_speed = max(0.25, float(st_mana.speed or 1.0))
    eta_m, _ = mana_sustainability_factor(
        st_mana.mana_cost,
        eff_speed,
        st_mana,
        horizon_sec=SUSTAINED_BOSS_HORIZON_SECONDS,
    )
    return float(st_boss.effective_dps) * eta_m, float(eta_m)


def screen_clear_support_swaps(
    worker: PoBWorker,
    game_data: GameData,
    base_spec: dict[str, Any],
    main_gem: GemInfo,
    current_supports: list[GemInfo],
    coverage_cands: list[GemInfo],
    *,
    tier: BudgetTier,
    economy: Any | None = None,
    support_allowance: float | None = None,
    payoff_ctx: Any | None = None,
    boss_threshold: float = 0.80,
    pack_gain_threshold: float = 1.25,
    required_supports: Collection[str] = (),
    max_probes: int = 3,
    upkeep_mana: float = 0.0,
    loaded: bool = True,
) -> tuple[list[GemInfo], dict[str, Any]] | None:
    """Fast `evaluate_skills_fast` probe swapping the weakest non-required support for a clear/repeat support.

    Accepts a swap ONLY when it obeys lineage/budget/Mana constraints AND either:
    - improves sustained boss effective DPS (`> 1.005x`, e.g. Duration/ProjSpeed on Spark), OR
    - lifts `score_pack_clear_capability` by `>= pack_gain_threshold` while retaining
      `>= boss_threshold` sustained boss DPS.
    """
    from .rotation_optimizer import score_pack_clear_capability

    skills_template = base_spec.get("skills") or []
    main_idx = int(base_spec.get("mainSocketGroup") or 1)
    if not coverage_cands or not skills_template or not (1 <= main_idx <= len(skills_template)):
        return None
    main_grp_base = skills_template[main_idx - 1]
    base_gems = main_grp_base.get("gems") or []
    if not base_gems:
        return None

    active_entry = dict(base_gems[0])
    existing_entries = {
        str(g.get("name", "") or ""): dict(g)
        for g in base_gems[1:]
        if isinstance(g, Mapping) and str(g.get("name", "") or "")
    }
    elsewhere_names = {
        str(g.get("name", "") or "")
        for idx, grp in enumerate(skills_template, 1)
        if idx != main_idx and grp.get("enabled", True) is not False
        for g in (grp.get("gems") or ())
        if g.get("enabled", True) is not False
    }
    allow_lineage = (not getattr(tier, "is_ssf", False)) and (float(getattr(tier, "max_divines", 0.0) or 0.0) >= 10.0)
    base_cfg = dict(base_spec.get("config") or {})
    allow_consume_freeze = bool(base_cfg.get("conditionEnemyFrozen"))

    def _affordable(trial_sups: list[GemInfo]) -> bool:
        paid = [g for g in trial_sups if g.is_lineage]
        if not paid:
            return True
        if not allow_lineage:
            return False
        seen_lin: set[str] = set()
        for g in paid:
            if g.name in elsewhere_names or g.name in seen_lin:
                return False
            seen_lin.add(g.name)
        if support_allowance is None:
            return True
        cost = sum(price_of_lineage_support(g.name, economy) for g in paid)
        return cost <= max(0.0, float(support_allowance)) + 1e-8

    def _skills_with(trial_sups: list[GemInfo]) -> list[dict[str, Any]]:
        sup_entries: list[dict[str, Any]] = []
        for s in trial_sups:
            prev = existing_entries.get(s.name)
            if prev is not None:
                sup_entries.append(dict(prev))
            else:
                sup_entries.append(
                    {
                        "id": s.id,
                        "name": s.name,
                        "level": 1,
                        "quality": 0,
                        "enabled": True,
                    }
                )
        new_skills = [dict(grp) for grp in skills_template]
        updated_main = dict(main_grp_base)
        updated_main["gems"] = [dict(active_entry), *sup_entries]
        new_skills[main_idx - 1] = updated_main
        return new_skills

    need_witness = bool(getattr(payoff_ctx, "needs_group_witness", False))
    spec_loaded = bool(loaded)
    sent_config = False

    def _eval_fast(trial_sups: list[GemInfo]) -> EvaluationResult:
        nonlocal spec_loaded, sent_config
        trial_skills = _skills_with(trial_sups)
        if not spec_loaded:
            spec_copy = dict(base_spec)
            spec_copy["skills"] = trial_skills
            spec_copy["includeExports"] = False
            spec_copy["includeGroupWitness"] = need_witness
            ev = worker.evaluate_spec(spec_copy)
            spec_loaded = True
            sent_config = True
            return ev
        cfg_arg = base_cfg if (not sent_config and base_cfg) else None
        sent_config = True
        return worker.evaluate_skills_fast(
            trial_skills,
            main_idx,
            config=cfg_arg,
            include_group_witness=need_witness,
            include_exports=False,
        )

    req_low = {str(r).strip().lower() for r in required_supports}
    equipped_names = {s.name for s in current_supports}
    max_slots = max(len(current_supports), int(getattr(tier, "support_slots", len(current_supports)) or 0))
    has_open_slot = len(current_supports) < max_slots
    replaceable = [i for i, s in enumerate(current_supports) if s.name.strip().lower() not in req_low]
    if not has_open_slot and not replaceable:
        return None

    filtered_cands: list[GemInfo] = []
    seen_cand_names: set[str] = set()
    for cand in coverage_cands:
        if cand.name in equipped_names or cand.name in seen_cand_names:
            continue
        if not cand.is_support or cand.unlock_level > tier.character_level:
            continue
        if not game_data.can_support_gem(main_gem, cand):
            continue
        if not allow_consume_freeze and game_data.gem_has_skill_type(cand, "SkillConsumesFreeze"):
            continue
        seen_cand_names.add(cand.name)
        filtered_cands.append(cand)
    if not filtered_cands:
        return None

    base_ev = _eval_fast(current_supports)
    if not base_ev.ok:
        return None
    base_boss_dps, base_mana_factor = _evaluate_boss_metric(
        game_data,
        main_gem,
        base_ev,
        current_supports,
        payoff_ctx=payoff_ctx,
        upkeep_mana=upkeep_mana,
    )
    if base_boss_dps <= 0.0:
        return None
    base_attrs_ok = _attributes_met(base_ev.stats)

    try:
        geo = resolve_skill_geometry(main_gem.name, eval_stats=base_ev.stats)
    except Exception:
        geo = None
    base_pack_score = score_pack_clear_capability(main_gem, base_ev, game_data, geometry=geo)

    # Lazily identify the lowest-marginal-DPS non-required support when all sockets are full.
    lowest_marginal_idx: int | None = None
    lowest_marginal_computed = False

    def _get_lowest_marginal_idx() -> int | None:
        nonlocal lowest_marginal_idx, lowest_marginal_computed
        if lowest_marginal_computed:
            return lowest_marginal_idx
        lowest_marginal_computed = True
        if has_open_slot or not replaceable:
            lowest_marginal_idx = None
            return None
        if len(replaceable) == 1:
            lowest_marginal_idx = replaceable[0]
            return lowest_marginal_idx
        best_rem_dps = -1.0
        for idx in replaceable:
            without = current_supports[:idx] + current_supports[idx + 1 :]
            ev_rem = _eval_fast(without)
            rem_dps, _ = _evaluate_boss_metric(
                game_data,
                main_gem,
                ev_rem,
                without,
                payoff_ctx=payoff_ctx,
                upkeep_mana=upkeep_mana,
            )
            if rem_dps > best_rem_dps:
                best_rem_dps = rem_dps
                lowest_marginal_idx = idx
        if lowest_marginal_idx is None:
            lowest_marginal_idx = replaceable[-1]
        return lowest_marginal_idx

    cur_fams_by_idx = [set(support_family_keys(s)) for s in current_supports]
    probes_log: list[dict[str, Any]] = []
    best_choice: tuple[tuple[int, float], list[GemInfo], dict[str, Any]] | None = None
    eval_budget = max(1, int(max_probes))
    evaluated_probes = 0

    has_equipped_lineage = any(s.is_lineage for s in current_supports)
    for cand in filtered_cands:
        if evaluated_probes >= eval_budget:
            break
        if cand.is_lineage:
            if not allow_lineage or cand.name in elsewhere_names:
                probes_log.append({"support": cand.name, "status": "over_budget"})
                continue
            if (
                support_allowance is not None
                and not has_equipped_lineage
                and price_of_lineage_support(cand.name, economy) > max(0.0, float(support_allowance)) + 1e-8
            ):
                probes_log.append({"support": cand.name, "status": "over_budget"})
                continue
        cand_fams = set(support_family_keys(cand))
        conflicting_indices = [i for i, fams in enumerate(cur_fams_by_idx) if cand_fams & fams]
        if any(i not in replaceable for i in conflicting_indices):
            probes_log.append({"support": cand.name, "status": "required_family_conflict"})
            continue
        if len(conflicting_indices) > 1:
            probes_log.append({"support": cand.name, "status": "multi_family_conflict"})
            continue

        if len(conflicting_indices) == 1:
            replace_idx: int | None = conflicting_indices[0]
        elif has_open_slot:
            replace_idx = None
        else:
            replace_idx = _get_lowest_marginal_idx()

        if replace_idx is None:
            trial_supports = [*current_supports, cand]
            replaced_name: str | None = None
        else:
            trial_supports = [*current_supports[:replace_idx], *current_supports[replace_idx + 1 :], cand]
            replaced_name = current_supports[replace_idx].name

        if not _affordable(trial_supports):
            probes_log.append({"support": cand.name, "replaced": replaced_name, "status": "over_budget"})
            continue

        evaluated_probes += 1
        ev_trial = _eval_fast(trial_supports)
        if not ev_trial.ok or ev_trial.stats.spirit_unreserved < 0.0:
            probes_log.append({"support": cand.name, "replaced": replaced_name, "status": "eval_failed"})
            continue
        if base_attrs_ok and not _attributes_met(ev_trial.stats):
            probes_log.append({"support": cand.name, "replaced": replaced_name, "status": "attributes_unmet"})
            continue

        trial_boss_dps, trial_mana_factor = _evaluate_boss_metric(
            game_data,
            main_gem,
            ev_trial,
            trial_supports,
            payoff_ctx=payoff_ctx,
            upkeep_mana=upkeep_mana,
        )
        trial_pack_score = score_pack_clear_capability(main_gem, ev_trial, game_data, geometry=geo)

        boss_ratio = trial_boss_dps / max(1e-6, base_boss_dps)
        pack_ratio = (
            trial_pack_score / max(1e-6, base_pack_score)
            if base_pack_score > 0.0
            else (1.0 if trial_pack_score > 0.0 else 0.0)
        )
        mana_ok = (trial_mana_factor >= 0.60) or (trial_mana_factor >= base_mana_factor * 0.90)
        improves_boss = (boss_ratio > 1.005) and mana_ok
        improves_clear = (pack_ratio >= pack_gain_threshold) and (boss_ratio >= boss_threshold) and mana_ok

        probe_entry = {
            "support": cand.name,
            "replaced": replaced_name,
            "boss_ratio": boss_ratio,
            "pack_ratio": pack_ratio,
            "mana_factor": trial_mana_factor,
            "status": (
                "accepted_boss"
                if improves_boss
                else ("accepted_clear" if improves_clear else ("mana_starved" if not mana_ok else "rejected"))
            ),
        }
        probes_log.append(probe_entry)
        if not (improves_boss or improves_clear):
            continue

        rank_key = (1, boss_ratio) if improves_boss else (0, pack_ratio * (boss_ratio ** 0.5))
        if best_choice is None or rank_key > best_choice[0]:
            summary = {
                "reason": "boss_effective_dps" if improves_boss else "pack_clear_lift",
                "added": cand.name,
                "replaced": replaced_name,
                "boss_dps_before": base_boss_dps,
                "boss_dps_after": trial_boss_dps,
                "boss_ratio": boss_ratio,
                "pack_score_before": base_pack_score,
                "pack_score_after": trial_pack_score,
                "pack_ratio": pack_ratio,
                "mana_factor_before": base_mana_factor,
                "mana_factor_after": trial_mana_factor,
                "evaluation": ev_trial,
                "probes": probes_log,
            }
            best_choice = (rank_key, trial_supports, summary)

    if best_choice is None:
        return None
    return best_choice[1], best_choice[2]
