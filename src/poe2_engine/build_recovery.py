"""Repair a damaged charge-based spec. The intact character is never an input."""
from copy import deepcopy
from dataclasses import dataclass, field

from .charge_cycle import needs_frenzy
from .charge_discovery import try_charge_setup
from .support_recovery import recover_links
from .tree_recovery import repair_tree, tree_issues
from .verifier import verify_build_spec


@dataclass
class Recovery:
    spec: dict | None = None
    report: object | None = None
    extra_divines: float = 0.
    error: str = ""
    trace: list = field(default_factory=list)


def _resource_replacements(gd, spec, gem, tier, economy, remaining):
    """Price a replacement conservatively at the full synthesized rare kit cost."""
    from .gear import synthesize_gear_plan
    if tier.is_ssf or remaining <= 0:
        return
    alternatives = synthesize_gear_plan(gd, gem, tier.rare_tier, spec["level"], economy, remaining,
                                        offense_profile_override=spec.get("offenseProfile"))
    if alternatives.estimated_divines > remaining:
        return
    raws = {x["slot"]: x["raw"] for x in alternatives.items if x["raw"].startswith("Rarity: RARE")}
    for i, item in enumerate(spec["items"]):
        raw, slot = item.get("raw", ""), item["slot"]
        if slot not in raws or slot.startswith("Weapon ") or not raw.startswith("Rarity: UNIQUE"):
            continue
        if not any(term in raw.lower() for term in ("blood magic", "instead of mana", "life cost", "life regeneration")):
            continue
        trial = deepcopy(spec)
        trial["items"][i]["raw"] = raws[slot]
        yield slot, trial, alternatives.estimated_divines


def recover_spec(worker, gd, damaged, tier, economy, remaining, *, blocked=(), allow_recovery=True,
                 allow_gear_replacement=False):
    """Re-witness all conditions. Only return a legal, paid, reimportable candidate."""
    result = Recovery()
    spec = deepcopy(damaged)
    main = spec.get("mainSocketGroup", 1) - 1
    gem = gd.find_gem(spec["skills"][main]["gems"][0]["name"])
    if remaining < 0 or spec.get("one_button") or not needs_frenzy(gd, gem):
        result.error = "outside_recovery_scope"
        return result
    spec["requireIndependentCharges"] = True
    spec["config"] = {k: v for k, v in spec.get("config", {}).items()
                      if k in ("enemyIsBoss", "enemyLevel", "enemyDistance", "enemyPhysicalReduction")}
    tree = repair_tree(worker, gd, spec, blocked=blocked)
    result.trace.append(dict(step="tree", error=tree.error, **tree.changes))
    if tree.error:
        result.error = tree.error
        return result
    spec = tree.spec
    report = verify_build_spec(worker, gd, spec, gem, tier=tier, inspect_roundtrip_xml=True)
    result.trace.append(dict(step="verify", issues=report.hard_violations, warnings=report.warnings))
    if any(reason == "no_independent_frenzy_opener" or reason.endswith("_without_frenzy_source")
           for reason in report.hard_violations):
        setup = try_charge_setup(worker, gd, spec, gem, tier, economy, remaining,
                                 allow_recovery=allow_recovery)
        if not setup:
            result.error = "no_verified_opener_within_budget"
            return result
        spec, report, paid = setup
        result.extra_divines = paid["additional_divines"]
        result.trace.append(dict(step="opener", setup=paid))
    if not report.valid or len(spec["skills"][main]["gems"]) - 1 < tier.support_slots:
        links = recover_links(worker, gd, spec, gem, tier, economy, remaining - result.extra_divines,
                              result.trace, allow_recovery=allow_recovery)
        if links:
            spec, report, extra = links
            result.extra_divines += extra
    if (allow_gear_replacement and not report.valid
            and "charge_setup:unsustainable_life" in report.warnings):
        for slot, trial, cost in _resource_replacements(gd, spec, gem, tier, economy, remaining - result.extra_divines):
            repair = repair_tree(worker, gd, trial, blocked=blocked)
            record = dict(step="alternate_payment", slot=slot, ceiling=cost, error=repair.error)
            result.trace.append(record)
            if repair.error:
                continue
            test = verify_build_spec(worker, gd, repair.spec, gem, tier=tier, inspect_roundtrip_xml=True)
            record.update(issues=test.hard_violations, warnings=test.warnings)
            if test.valid and test.charge_payment and test.xml_roundtrip_checked and test.xml_roundtrip_ok:
                spec, report = repair.spec, test
                result.extra_divines += cost
                break
    final = repair_tree(worker, gd, spec, blocked=blocked)
    if final.error:
        result.error = final.error
        return result
    spec = final.spec
    report = verify_build_spec(worker, gd, spec, gem, tier=tier, inspect_roundtrip_xml=True)
    errors = [*report.hard_violations, *tree_issues(gd, spec)]
    if result.extra_divines > remaining + 1e-8:
        errors.append("budget_exceeded")
    if not report.charge_payment:
        errors.append("no_paid_cycle")
    if (not report.xml_roundtrip_checked or not report.xml_roundtrip_ok
            or report.dropped_nodes or report.dropped_slots
            or any(x.startswith("xml_roundtrip_dps_drift") for x in report.warnings)):
        errors.append("roundtrip_failed")
    if errors or not report.valid:
        result.error = ", ".join(errors) or "verification_failed"
        return result
    spec["config"] = dict(report.witnessed_config)
    result.spec, result.report = spec, report
    return result
