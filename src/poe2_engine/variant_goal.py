"""Request one ascendancy effect on a frozen character. No fitness scoring or training."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from itertools import combinations

import networkx as nx

from .tree_optimizer import _asc_point_cost, _violates_asc_exclusivity
from .tree_recovery import tree_issues
from .verifier import verify_build_spec


@dataclass
class GoalResult:
    trace: dict
    spec: dict | None = None
    xml: str = ""


def resolve_effect(gd, ascendancy, target):
    """Return all exact matches so a duplicate label cannot silently select a different effect."""
    return [(n, o) for n in sorted(gd.ascendancy_graphs.get(ascendancy, ()))
            for o in gd.nodes[n].get("variantOptions") or ()
            if o["name"].casefold() == target.strip().casefold() or str(o["effectId"]) == target.strip()]


def _grants(option):
    return {s.removeprefix("Grants Skill: ").casefold() for s in option.get("stats", ())
            if s.startswith("Grants Skill: ")}


def granted_skills(gd, nodes, choices):
    """Include implicit skill groups that Preview creates outside the explicit gem list."""
    skills = set()
    for n in nodes:
        meta = gd.nodes[n]
        options = meta.get("variantOptions") or [meta]
        for option in options:
            if option.get("effectId") is not None and option["effectId"] != choices.get(str(n)):
                continue
            skills.update(line.removeprefix("Grants Skill: ") for line in option.get("stats", ())
                          if line.startswith("Grants Skill: "))
    return skills


def _issues(gd, graph, nodes, choices, binding, root):
    errors = []
    for n in sorted(nodes):
        meta = gd.nodes[n]
        options = meta.get("variantOptions") or ()
        if options and not any(o["effectId"] == choices.get(str(n)) for o in options):
            errors.append(f"missing_or_invalid_choice:{n}")
        req = meta.get("variantRequirement")
        if req and (int(req["nodeId"]) not in nodes
                    or choices.get(str(req["nodeId"])) != req["effectId"]):
            errors.append(f"requires_effect:{n}:{req['nodeId']}:{req['effectId']}")
    for group in {0, *binding.values()}:
        active = {n for n in nodes if binding.get(n, 0) in (0, group)}
        if not nx.is_connected(graph.subgraph(active | {root})):
            errors.append(f"disconnected_ascendancy:set{group}")
        if _violates_asc_exclusivity(gd, graph, {root}, sorted(active)):
            errors.append(f"exclusive_or_locked_ascendancy:set{group}")
    return errors


def goal_paths(gd, asc, spec, target, points, log, *, locked=(), freeze=False):
    """Try the target alone, refunding only enough points for the shortest route.

    Scope is the current ascendancy. Never change a weapon binding or invent a
    prerequisite variant. Enumerate only deletions funding this particular goal.
    """
    graph = gd.ascendancy_graphs.get(asc)
    matches = resolve_effect(gd, asc, target)
    log.update(target=target, ascendancy=asc, budget=points, blockers=[], attempts=[])
    if len(matches) != 1:
        log["blockers"].append("unknown_effect" if not matches else "ambiguous_effect:use_effect_id")
        return
    node, effect = matches[0]
    log.update(node=node, parent=gd.nodes[node]["name"], effect=effect["effectId"])
    roots = [n for n in graph if gd.nodes[n].get("isAscendancyStart")]
    if len(roots) != 1 or not nx.has_path(graph, roots[0], node):
        log["blockers"].append("no_connected_ascendancy_start")
        return
    root = roots[0]
    used = set(map(int, spec["nodes"])).intersection(graph) - {root}
    choices = {str(k): int(v) for k, v in spec.get("attributeChoices", {}).items()}
    bound = {int(k): int(v) for k, v in spec.get("weaponSets", {}).items() if int(k) in graph}
    locked = set(map(int, locked)) | set(bound)
    installed = {g["gems"][0]["name"].casefold() for g in spec.get("skills", [])
                 if g.get("enabled", True) and g.get("gems") and g["gems"][0].get("enabled", True)}
    for n in used:
        current = next((o for o in gd.nodes[n].get("variantOptions") or ()
                        if o["effectId"] == choices.get(str(n))), {})
        if n == node:
            log["previous"] = current.get("name")
        if _grants(current if gd.nodes[n].get("variantOptions") else gd.nodes[n]) & installed:
            locked.add(n)
    if node in locked and choices.get(str(node)) != effect["effectId"]:
        log["blockers"].append(f"protected_choice:{node}")
        return
    # Already allocated travel has zero marginal cost. Do not design a new tree.
    route = nx.shortest_path(graph, root, node, weight=lambda a, b, _: int(b not in used))
    add = [n for n in route if n not in used and n != root]
    required = max(0, _asc_point_cost(gd, used | set(add)) - points)
    log.update(spent=_asc_point_cost(gd, used), path=route, add=add, refund_needed=required,
               locked=sorted(locked), frozen=freeze)
    if freeze and add:
        log["blockers"].append(f"frozen_nodes:need_{len(add)}_allocations:refund_{required}")
        return
    if freeze and required:
        log["blockers"].append(f"existing_ascendancy_over_budget:{required}")
        return
    removable = [] if not required else sorted(used - set(route) - locked)
    original_grants = granted_skills(gd, used, choices)
    if _asc_point_cost(gd, removable) < required:
        log["blockers"].append(f"insufficient_refundable_points:{required}")
        return
    made = False
    rejected = set()
    for size in range(required, len(removable) + 1):
        for drop in combinations(removable, size):
            if _asc_point_cost(gd, drop) != required:
                continue
            keep = (used - set(drop)) | set(add)
            attrs = {k: v for k, v in choices.items() if int(k) not in drop}
            attrs[str(node)] = effect["effectId"]
            errors = _issues(gd, graph, keep, attrs, bound, root)
            if errors:
                rejected.update(errors)
                continue
            trial = deepcopy(spec)
            trial["nodes"] = [n for n in spec["nodes"] if int(n) not in drop] + add
            trial["attributeChoices"] = attrs
            grants = granted_skills(gd, keep, attrs)
            row = dict(refund=list(drop), refunded_names=[gd.nodes[n]["name"] for n in drop],
                       lost_skills=sorted(original_grants - grants), gained_skills=sorted(grants - original_grants),
                       added_names=[gd.nodes[n]["name"] for n in add],
                       points_after=_asc_point_cost(gd, keep))
            made = True
            log["attempts"].append(row)
            yield trial, row
    if not made:
        log["blockers"].extend(sorted(rejected) or ["no_supported_refund_for_path"])


def prove_goal(worker, gd, source, target, tier, *, locked=(), freeze=False):
    """Verify every proposed edit before accepting. Scores only describe tradeoffs."""
    entry, spec = source["entry"], source["audit_spec"]
    log = dict(status="blocked", baseline_dps=entry["effective_dps"], baseline_ehp=entry["total_ehp"])
    for trial, row in goal_paths(gd, entry["ascendancy_name"], spec, target, tier.ascendancy_points, log,
                                 locked=locked, freeze=freeze):
        errors = row["errors"] = tree_issues(gd, trial)
        if errors:
            row["stage"] = "tree"
            continue
        report = verify_build_spec(worker, gd, trial, gd.find_gem(entry["main_skill"]), tier=tier,
                                   inspect_roundtrip_xml=True)
        row.update(stage="verification", hints=report.repair_hints, warnings=report.warnings)
        errors.extend(report.hard_violations)
        if not report.valid and not errors:
            errors.append("verification_failed")
        if not report.xml_roundtrip_checked or not report.xml_roundtrip_ok:
            errors.append("xml_not_verified")
        if report.dropped_slots or report.dropped_nodes:
            errors.append("dropped_items_or_nodes")
        if any(w.startswith("xml_roundtrip_dps_drift") for w in report.warnings):
            errors.append("xml_dps_drift")
        if (spec.get("requireIndependentCharges") or source.get("verification", {}).get("charge_payment")) and (
                not report.charge_payment or report.charge_payment.get("error")):
            errors.append("missing_paid_charge_cycle")
        if errors:
            continue
        trial.update(config=report.witnessed_config, includeExports=True)
        ev = worker.evaluate_spec(trial)
        row["stage"] = "export"
        if not ev.ok or not ev.pob_xml:
            errors.append("no_export")
            continue
        check = worker.inspect_xml(ev.pob_xml)
        info = check.get("inspection", {})
        row["stage"] = "reimport"
        if not check.get("ok"):
            errors.append(check.get("error") or "import_failed")
            continue
        for key in ("droppedNodes", "droppedSlots", "disabledItemSlots"):
            if info.get(key):
                errors.append(f"{key}:{info[key]}")
        actual = (info.get("allocatedVariants") or {}).get(str(log["node"]))
        if actual != log["effect"]:
            errors.append(f"effect_missing_after_import:{actual}")
        if errors:
            continue
        row.update(stage="verified", imported_effect=actual, dps=report.witnessed_effective_dps,
                   ehp=report.total_ehp, payment=report.charge_payment,
                   leech_overflow=bool(check.get("stats", {}).get("lifeLeechOverflow")))
        log["status"] = "verified"
        return GoalResult(log, trial, ev.pob_xml)
    if not log["blockers"]:
        log["blockers"] = sorted({e for a in log["attempts"] for e in a["errors"]})
    return GoalResult(log)
