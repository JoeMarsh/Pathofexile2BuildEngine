"""Reprice fixed archived loadouts using the same verifier and encounter logic as training."""
from __future__ import annotations

import math
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Any

from . import mark_search, trainer
from .config import BUDGET_TIERS, HONEST_BOSS_CONFIG
from .pob_runtime import EvaluationResult
from .rotation_payments import scored_evaluation
from .scoring import joint_fitness, score_evaluation
from .rare_affix_optimizer import repair_saved_rares
from .site_exporter import _parse_item_summary, _reconstruct_spec_and_gear
from .synergy import get_synergy_graph
from .tree_optimizer import TreeSolution
from .verifier import select_bell_shockwaves, silence_buffs, missing_passive_allocations, verify_build_spec


class Rejected(Exception):
    """The saved loadout could not be verified and must not enter the archive."""


def _require_xml(report):
    if not report.xml_roundtrip_checked:
        raise Rejected(*report.hard_violations, "missing_xml_roundtrip")
    elif not report.xml_roundtrip_ok:
        raise Rejected(*report.hard_violations, "failed_xml_roundtrip")


def _require_verified(report):
    _require_xml(report)
    if report.hard_violations or not report.valid:
        raise Rejected(*(report.hard_violations or ["unverified"]))


def _may_have_socket_choice(entry) -> bool:
    groups = entry.mark_herald_groups
    if groups is None or (not groups and entry.combo_partner):
        return False
    final = (getattr(entry, "verified_utilities", None) or {}).get("groups")
    if entry.combo_partner and final is not None and (
            [g["gems"][0]["name"] for g in mark_search.saved_sockets([None, *final])]
            != [g["gems"][0]["name"] for g in groups if g.get("gems")]):
        return False
    return True


def _socket_choice(entry, report):
    # [] can be a priced removal even when all remaining slots are full. A late
    # partner swap or sustain repair supersedes the earlier empty socket trial.
    if report.charge_payment or not _may_have_socket_choice(entry):
        return None
    groups = entry.mark_herald_groups
    names = [g["gems"][0]["name"] for g in groups if g.get("enabled", True) and g.get("gems")]
    mark = next((name for name in names if name in (*mark_search.MARKS, "Bloodhound's Mark")), "")
    herald = next((name for name in names if name in (mark_search.ICE, mark_search.THUNDER)), "")
    return mark, herald


def _check_eval(ev):
    if not ev.ok:
        raise Rejected("evaluation_failed:" + str(ev.error))
    st = ev.stats
    if st.disabled_item_slots:
        raise Rejected("disabled_item_slots:" + ",".join(st.disabled_item_slots))
    if st.spirit_unreserved < -1e-4:
        raise Rejected("spirit_deficit")
    if any(v + 1e-4 < required for v, required in
           ((st.str_val, st.req_str), (st.dex_val, st.req_dex), (st.int_val, st.req_int))):
        raise Rejected("attribute_deficit")


def _repriced_entry(a, report, ev, spec, score, encounter, sim):
    st = ev.stats
    boss, maps, stress = sim.pinnacle_boss, sim.t15_map, sim.hc_stress
    clear = encounter.active_clear_gem
    result = replace(
        a, behavior_cell=trainer._behavior_cell(sim), pob_score=score.overall,
        sim_combined=sim.combined_sim_score, sim_bosser=sim.bosser_sim_score,
        sim_mapper=sim.mapper_sim_score, sim_tank=sim.tank_sim_score,
        effective_dps=(report.witnessed_effective_dps if report.witnessed_effective_dps > 0
                       else st.effective_dps),
        total_ehp=st.total_ehp, deflect_chance=st.deflect_chance,
        pinnacle_ttk=boss.avg_ttk_seconds, pinnacle_kill_rate=boss.kill_rate,
        pinnacle_first_attempt_rate=boss.first_attempt_rate, pinnacle_deathless_rate=boss.deathless_rate,
        pinnacle_kills_per_hour=boss.kills_per_hour, mana_uptime=boss.mana_uptime,
        maps_per_hour=maps.maps_per_hour, map_survival_rate=maps.survival_rate,
        map_xp_efficiency=maps.xp_efficiency_factor,
        hc_stress_passed=bool(stress and stress.passed), hc_stress_margin=stress.margin_score if stress else 0.,
        fitness=joint_fitness(score.overall, sim.combined_sim_score, valid=report.valid),
        clear_skill=clear.name if clear and clear.name != a.main_skill else "",
        freeze_duty_cycle_mult=round(float(encounter.eff_combo_mult), 4),
        verified=True, verification_violations=[],
        # Without its charge source the skill earns nothing, so there is no percentage. Training stores none either.
        partner_lift_pct=None if report.charge_payment else report.partner_lift_pct,
        certified=False, certification_stage="",
    )
    trainer.preserve_verified_loadout(result, spec)
    if not all(math.isfinite(v) for v in result.to_dict().values() if isinstance(v, float)):
        raise Rejected("nonfinite_score")
    return result


def _set_two_clear(worker, spec):
    """A second tree can be for utility only. Never price utility as the main attack."""
    groups = spec["skills"]
    main = int(spec.get("mainSocketGroup") or 1) - 1
    group = groups[main]
    restricted = group.get("set2") is False or group.get("weaponSet") == 1
    if restricted:
        # Confirm an enabled group actually resolves to the saved swap before
        # accepting this as a utility-only split. Clear still uses set one.
        for idx, other in enumerate(groups):
            if (idx == main or not other.get("enabled", True) or not other.get("gems")
                    or not other["gems"][0].get("enabled", True)
                    or other.get("set2") is False or other.get("weaponSet") == 1):
                continue
            swap = worker.evaluate_spec(
                dict(spec, activeWeaponSet=2, mainSocketGroup=idx + 1, includeGroupWitness=False, includeExports=False)
            )
            if swap.ok and swap.active_weapon_set == 2:
                _check_eval(swap)
                return None
    else:
        swap = worker.evaluate_spec(dict(spec, activeWeaponSet=2, includeExports=False))
        _check_eval(swap)
        if swap.active_weapon_set == 2:
            return swap
    raise Rejected("missing_weapon_set_2")


def _require_saved_allocations(gd, entry, spec):
    """Do not put a sanitized tree's score back on the unsanitized source entry."""
    requested = {
        "nodes": [*entry.main_nodes, *entry.ascendancy_nodes],
        "weaponSets": {n: ws for ws, branch in ((1, entry.weapon_set1_nodes), (2, entry.weapon_set2_nodes))
                       for n in branch},
    }
    missing = missing_passive_allocations(gd, requested, spec["nodes"], spec.get("weaponSets") or {})
    if missing:
        raise Rejected("archive_dropped_nodes:" + ",".join(map(str, sorted(missing))))


def _single_set_source(a, derived_one_button):
    # Generated one-button rows inherit the normal winner's split. The site
    # promotes WS1 (already in main_nodes) to shared and omits the swap.
    if derived_one_button and a.one_button and (a.weapon_set1_nodes or a.weapon_set2_nodes):
        if not set(a.weapon_set1_nodes).issubset(a.main_nodes):
            raise Rejected("missing_primary_weapon_nodes")
        return replace(a, weapon_set1_nodes=[], weapon_set2_nodes=[])
    return a


@dataclass
class PricedBuild:
    """One saved entry as training priced it: the exact loadout, its PoB evaluation and its paid damage."""

    cls: Any
    asc: Any
    tier: Any
    gem: Any
    supports: list
    spirits: list
    gear: Any
    gear_slots: list
    spec: dict
    evaluation: Any
    report: Any
    mult: float
    combo: Any
    pricing: str
    cleared_conditions: list
    repaired: list = field(default_factory=list)  # slots whose saved rare could not exist and was corrected
    score: Any = None  # the calculator part of the fitness
    encounter: Any = None  # set once the build was priced for the simulator
    sim: Any = None  # the report of that pricing


def _has_partner(spec, name):
    """Whether the saved partner is socketed: leading its own group, or inside the trap container that casts it."""
    for group in spec["skills"][1:]:
        gems = [g for g in group.get("gems") or () if g.get("enabled", True)]
        if not group.get("enabled", True) or not gems or gems[0] is not group["gems"][0]:
            continue
        if gems[0].get("name") == name:
            return True
        if gems[0].get("name") == "Weaver's Trap" and any(g.get("name") == name for g in gems[1:]):
            return True
    return False


def saves_exact_loadout(a, budget_name, one_button):
    """Whether the entry stores the loadout that was priced, for this budget and control scheme."""
    return (a.budget_tier == budget_name and bool(a.one_button) == bool(one_button)
            and trainer.saved_priced_spec(a) is not None)


def restore_priced_build(worker, gd, economy, a, keep_jewel=False):
    """Rebuild, verify and price one saved entry exactly as training did. Replay and export both start here."""
    gem = gd.find_gem(a.main_skill)
    cls = gd.find_class(a.class_id)
    asc = gd.find_ascendancy(cls, a.ascendancy_name)
    tier = trainer._resolve_tier_with_level(BUDGET_TIERS[a.budget_tier], a.character_level or None)
    if any(n not in gd.gems_by_name for n in a.supports + a.spirit_gems):
        raise Rejected("missing_saved_gem")
    supports = [gd.gems_by_name[n] for n in a.supports]
    spirits = [gd.gems_by_name[n] for n in a.spirit_gems]
    spec, gear, _, gear_slots = _reconstruct_spec_and_gear(
        gd, economy, a, a.budget_tier, a.one_button, include_exports=False, preserve_saved_split=True)
    spec, repaired = repair_saved_rares(worker, gd, spec, tier, a.playstyle, gem, keep_jewel)
    if repaired:
        gear.items, gear.jewel_raw = deepcopy(spec["items"]), spec.get("jewelTemplate") or ""
        gear.unique_jewel_raw = spec.get("uniqueJewel") or ""
        raws = {i["slot"]: i["raw"] for i in gear.items}
        gear_slots = [_parse_item_summary(raws[g["slot"]], g["slot"]) if g["slot"] in raws else g
                      for g in gear_slots if g["slot"] not in ("Jewel", "Unique Jewel")]
        if gear.unique_jewel_raw:
            gear_slots.append(_parse_item_summary(gear.unique_jewel_raw, "Unique Jewel"))
        elif gear.jewel_raw:
            gear_slots.append(_parse_item_summary(gear.jewel_raw, "Jewel"))
    combo = None
    if a.combo_partner:
        combo = get_synergy_graph(gd).resolve_combo_partner(
            gem, one_button=a.one_button, preferred_partner=a.combo_partner, weapon_type=gear.weapon_type)
        if not combo or combo.partner_skill != a.combo_partner or not _has_partner(spec, a.combo_partner):
            raise Rejected("saved_partner_unavailable")

    def verify(candidate, *, full=True, witness=None, loaded=False):
        _require_saved_allocations(gd, a, candidate)
        return verify_build_spec(
            worker, gd, candidate, gem, tier=tier, one_button=a.one_button,
            run_partner_ablation=(bool(combo) if full else False),
            inspect_roundtrip_xml=full,
            rotation_witness=witness,
            loaded=loaded,
        )

    def sync(report):
        spec.update(config=dict(report.witnessed_config), includeGroupWitness=True)
        trainer.sync_main_skill_stat_set(spec, gem, gear.offense_profile, game_data=gd)
        if report.detonation_part:
            spec["skills"][0]["gems"][0]["statSet"] = report.detonation_part
        silence_buffs(spec["skills"], report.suppressed_mark_buffs)
        select_bell_shockwaves(spec["skills"][1:])

    def _matches_witness(witness, target_spec):
        wspec = witness.get("spec") if witness else None
        return (
            bool(witness and witness.get("evaluation") is not None and wspec)
            and wspec.get("skills") == target_spec.get("skills")
            and wspec.get("config") == target_spec.get("config")
            and int(wspec.get("mainSocketGroup") or 1) == int(target_spec.get("mainSocketGroup") or 1)
        )

    defer_full = _may_have_socket_choice(a)
    witness: dict[str, Any] = {}
    report = verify(spec, full=not defer_full, witness=witness)
    cleared_conditions = []
    # Match the trainer's guarded retry. Never ignore a real legality failure.
    if not report.valid and report.witnessed_config and report.hard_violations and all(
        v.startswith("unearned_condition:") for v in report.hard_violations
    ):
        cleared_conditions = list(report.hard_violations)
        if not defer_full:
            _require_xml(report)
        sync(report)
        report = verify(spec, full=not defer_full, witness=witness, loaded=defer_full)
    choice = _socket_choice(a, report) if (report.valid and not report.hard_violations) else None
    if defer_full and choice is None:
        # Either verification failed (preserve full/XML rejection reasons) or charge_payment
        # superseded socket pricing: run full verification with XML round-trip and ablation.
        report = verify(spec, full=True, witness=witness, loaded=(report.valid and not report.hard_violations))
    if choice is None:
        _require_verified(report)
    elif report.hard_violations or not report.valid:
        raise Rejected(*(report.hard_violations or ["unverified"]))
    sync(report)
    if _matches_witness(witness, spec):
        ev = witness["evaluation"]
    elif defer_full and choice is not None and hasattr(worker, "evaluate_skills_fast") and spec.get("skills"):
        ev = worker.evaluate_skills_fast(
            spec["skills"], int(spec.get("mainSocketGroup") or 1),
            config=spec.get("config"), include_group_witness=True,
        )
    else:
        ev = worker.evaluate_spec(spec)
    _check_eval(ev)
    mult = report.freeze_duty_cycle.duty_cycle_mult
    if choice is not None:
        trial = dict(deepcopy(spec), config=dict(HONEST_BOSS_CONFIG))
        measured = mark_search.measure_socket_setup(
            worker, gd, trial, gem, supports, a.one_button, ev.main_skill_name, *choice)
        if not measured:
            raise Rejected("socket_pricing_failed")
        trial_witness: dict[str, Any] = {}
        report = verify(trial, full=True, witness=trial_witness, loaded=defer_full)
        _require_verified(report)
        spec = trial
        if _matches_witness(trial_witness, spec):
            ev = trial_witness["evaluation"]
        elif (
            int(spec.get("mainSocketGroup") or 1) == 1
            and isinstance(measured[0], EvaluationResult)
            and measured[0].ok
            and measured[0].group_witnesses
        ):
            ev = measured[0]
        else:
            ev = worker.evaluate_spec(spec)
        _check_eval(ev)
        paid = round(measured[1])
        if ev is measured[0]:
            mult = paid / max(1., float(ev.stats.effective_dps or 0.0))
        else:
            mult = report.freeze_duty_cycle.duty_cycle_mult * paid / max(1., report.witnessed_effective_dps)
        report.witnessed_effective_dps = paid
    if combo and combo.mechanic == "freeze" and report.freeze_duty_cycle.primer_skill_name != combo.partner_skill:
        raise Rejected("unwitnessed_freeze_partner")
    return PricedBuild(cls, asc, tier, gem, supports, spirits, gear, gear_slots, spec, ev, report, mult, combo,
                       "socket" if choice is not None else "verifier", cleared_conditions, repaired)


def _priced_encounter(worker, gd, a, b):
    """Score a restored build and price it for the simulator as the trainer does. Returns (evaluation, set two, tree)."""
    spec, ev, mult = b.spec, b.evaluation, b.mult
    ws2 = None
    if (a.one_button or "minion" in b.gem.tags) and a.weapon_set2_nodes:
        ws2 = _set_two_clear(worker, spec)
        reloaded = worker.evaluate_spec(dict(spec, includeGroupWitness=False, includeExports=False))
        _check_eval(reloaded)
    scored, share = scored_evaluation(ev, b.report, mult)
    b.score = score_evaluation(scored, b.tier, b.gem, a.estimated_divines, combo_rotation_mult=share, playstyle=a.playstyle)
    tree = TreeSolution(a.main_nodes, a.ascendancy_nodes, a.attribute_choices, ev, b.score,
                        a.weapon_set1_nodes, a.weapon_set2_nodes, ws2)
    cfg = spec["config"]
    b.encounter = trainer.price_encounter(
        worker, gd, b.cls, b.asc, b.tier, b.gem, b.supports, b.spirits, b.gear, tree, cfg,
        one_button=a.one_button, enable_weapon_sets=True, combo_pair=b.combo,
        pruned_partner_name=a.pruned_partner, ver_rep=b.report, final_spec=spec,
        has_melee_setup=bool(cfg.get("conditionUsedSkillFromReadyStanceRecently")
                             or cfg.get("conditionEnemySunderedArmour")),
        eff_combo_mult=mult, playstyle=a.playstyle, budget_name=a.budget_tier,
    )
    if b.encounter.granted is not None:
        scored, share = scored_evaluation(b.encounter.granted, b.report, mult)
        b.score = tree.score = score_evaluation(
            scored, b.tier, b.gem, a.estimated_divines, combo_rotation_mult=share, playstyle=a.playstyle)
    return ev, ws2


def simulate_restored(worker, gd, a, b, *, seed, boss_runs, map_runs):
    """Fill in the score, encounter and simulation of a restored build, so a guide shows what training measured."""
    _priced_encounter(worker, gd, a, b)
    b.sim = b.encounter.simulate(seed=seed, boss_runs=boss_runs, map_runs=map_runs)
    return b


def _with_the_better_jewel(worker, gd, economy, a, b, seed):
    """A jewel that could not exist is replaced by the best new one or by one that keeps most of its lines. A sheet
    cannot tell which suits the build, because it knows neither maps nor the hardcore test, so short fights decide."""
    priced = [(b, *_priced_encounter(worker, gd, a, b))]
    try:
        other = restore_priced_build(worker, gd, economy, a, keep_jewel=True)
        if other.spec["jewelTemplate"] != b.spec["jewelTemplate"]:
            priced.append((other, *_priced_encounter(worker, gd, a, other)))
    except Rejected:
        pass
    if len(priced) == 1:
        return priced[0]

    def fitness(row):
        sim = row[0].encounter.simulate(seed=seed + 1, boss_runs=60, map_runs=120)
        return joint_fitness(row[0].score.overall, sim.combined_sim_score, valid=row[0].report.valid)
    return max(priced, key=fitness)


def reprice_entry(worker, gd, economy, raw, *, seed, boss_runs, map_runs, paired=False, derived_one_button=False,
                  qualify=False, inputs=None, qualification_cache=None, qualification_stage=None, restored=None):
    """Verify and reprice one saved loadout with the trainer's own verifier and encounter pricing.

    With `qualify`, the priced encounter then goes through the independent held-out workload for the
    entry's own role, and the assessment is stored on the result. `inputs` is the identity of the
    pinned run (`RunContext.identity()`). Without it the assessment cannot confer qualification.
    `restored` is the result of `restore_priced_build` for this entry when the caller already has it.
    """
    a = trainer.ArchiveEntry.from_dict(deepcopy(raw))
    if not a.verified:
        raise Rejected("source_unverified")
    a = _single_set_source(a, derived_one_button)
    b, priced = restored or restore_priced_build(worker, gd, economy, a), None
    if restored is None and "Jewel" in b.repaired:
        b, *priced = _with_the_better_jewel(worker, gd, economy, a, b, seed)
    if b.repaired:
        raws = {i["slot"]: i["raw"] for i in b.spec["items"] if i["slot"] in b.repaired}
        a = replace(a, custom_rare_items={**(a.custom_rare_items or {}), **raws},
                    custom_jewel_raw=b.spec["jewelTemplate"] if "Jewel" in b.repaired else a.custom_jewel_raw)
        if "Unique Jewel" in b.repaired:
            a = replace(a, spatial_jewel_raw=b.spec.get("uniqueJewel") or "",
                        spatial_jewel_socket=a.spatial_jewel_socket if b.spec.get("uniqueJewel") else None)
    spec, report = b.spec, b.report
    ev, ws2 = priced or _priced_encounter(worker, gd, a, b)
    score, encounter = b.score, b.encounter
    b.sim = sim = encounter.simulate(seed=seed, boss_runs=boss_runs, map_runs=map_runs)
    result = _repriced_entry(a, report, ev, spec, score, encounter, sim)
    result.experimental_fitness, result.experimental_rules = None, []
    done = {"boss": int(sim.pinnacle_boss.runs), "map": int(sim.t15_map.runs)}
    result.trial_account = {"kind": "replay", "finals": False, "qualification": False,
                            "exit_reason": "completed" if done == {"boss": boss_runs, "map": map_runs} else "count_mismatch",
                            "requested": {"boss": boss_runs, "map": map_runs}, "attempted": {"boss": boss_runs, "map": map_runs},
                            "completed": done, "seed": seed}
    result.inputs = dict(inputs) if inputs else None
    result.qualification = None
    if qualify:
        from .finalist_qualification import assess
        with_file = worker.evaluate_spec(
            {**encounter.published(spec), "includeExports": True, "includeGroupWitness": False}
        )  # the assessed build's file
        _check_eval(with_file)
        result.qualification = assess(encounter, with_file, role=a.playstyle, stage=qualification_stage, inputs=inputs,
                                      cache=qualification_cache, selection_seeds={"replay": seed}, worker=worker)
        result.certified = bool(result.qualification["qualifying"])
        result.certification_stage = str(result.qualification["stage"])
    if paired:
        from .research_search import paired_score
        result.experimental_fitness, result.experimental_rules = paired_score(
            encounter, score.overall, seed=seed, boss_runs=boss_runs, map_runs=map_runs,
            official_sim=sim)
    return result.to_dict(), {
        "xml_roundtrip_checked": report.xml_roundtrip_checked,
        "xml_roundtrip_ok": report.xml_roundtrip_ok,
        "pricing": b.pricing,
        "cleared_conditions": b.cleared_conditions,
        "repaired_rares": b.repaired,
        "warnings": report.warnings, "weapon_set_2": ws2 is not None,
        "fitness_delta": round(result.fitness - a.fitness, 2),
    }
