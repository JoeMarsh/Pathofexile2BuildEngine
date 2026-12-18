"""Bounded counterfactual search over exclusive choices and their resource constraints."""
from copy import deepcopy
from dataclasses import dataclass

import networkx as nx

from .tree_optimizer import _asc_point_cost, _single_choice_asc_parent, _violates_asc_exclusivity
from .verifier import verify_build_spec


@dataclass
class Choice:
    old: int
    new: int
    removed: str
    spec: dict
    report: object


def alternatives(gd, ascendancy, spec, locked):
    """Only substitute leaves of the same exclusive parent and cost class."""
    graph = gd.ascendancy_graphs.get(ascendancy)
    if graph is None:
        return
    used = set(map(int, spec["nodes"]))
    bound = set(map(int, spec.get("weaponSets", {})))
    for old in sorted(used.intersection(graph) - bound):
        node = gd.nodes[old]
        if node["name"].casefold() in locked or graph.degree(old) != 1:
            continue
        parent = _single_choice_asc_parent(gd, graph, old)
        if parent is None or parent not in used:
            continue
        if any(old in {int(x) for x in (gd.nodes.get(n, {}).get("unlockConstraint") or {}).get("nodes", [])}
               for n in used if isinstance(gd.nodes.get(n, {}).get("unlockConstraint"), dict)):
            continue
        for new in sorted(set(graph.neighbors(parent)) - used):
            if graph.degree(new) != 1 or _single_choice_asc_parent(gd, graph, new) != parent:
                continue
            if bool(node.get("isFreeAllocate")) != bool(gd.nodes[new].get("isFreeAllocate")):
                continue
            if not _violates_asc_exclusivity(gd, graph, used - {old}, [new]):
                yield old, new


def variant_trials(gd, ascendancy, spec, locked):
    """Change an allocated variant or exchange its entire unshared branch at equal cost."""
    graph = gd.ascendancy_graphs.get(ascendancy)
    if graph is None:
        return
    nodes = gd.nodes
    used = set(map(int, spec["nodes"])) & set(graph)
    bound = set(map(int, spec.get("weaponSets", {})))
    attrs = {str(k): int(v) for k, v in spec.get("attributeChoices", {}).items()}
    starts = {n for n in graph if nodes[n].get("isAscendancyStart")}
    installed = {g["gems"][0]["name"].casefold() for g in spec.get("skills", [])
                 if g.get("enabled", True) and g.get("gems") and g["gems"][0].get("enabled", True)}
    pinned = bound | starts
    for n in used:
        node = nodes[n]
        if node.get("name", "").casefold() in locked or node.get("isAscendancyStart"):
            pinned.add(n)
        requirement = node.get("variantRequirement") or {}
        if requirement:
            pinned.add(int(requirement["nodeId"]))
        constraint = node.get("unlockConstraint")
        if isinstance(constraint, dict):
            pinned.update(map(int, constraint.get("nodes", ())))
        for opt in node.get("variantOptions") or []:
            if opt["effectId"] == attrs.get(str(n)) and any(
                line.removeprefix("Grants Skill: ").casefold() in installed
                for line in opt.get("stats", ()) if line.startswith("Grants Skill: ")
            ):
                pinned.add(n)
    active = graph.subgraph(used | starts)
    for old in sorted(used - pinned):
        if not nodes[old].get("isMultipleChoiceVariant"):
            continue
        for opt in nodes[old].get("variantOptions") or []:
            if opt["effectId"] == attrs.get(str(old)):
                continue
            trial = deepcopy(spec)
            trial["attributeChoices"] = {**attrs, str(old): opt["effectId"]}
            yield old, old, trial
        if len(starts) != 1 or active.degree(old) != 1 or not nx.is_connected(active):
            continue
        # Prune only a terminal chain of ordinary travel nodes. Leave paid
        # ancestors that have a second active child or grant their own skill.
        drop = {old}
        prev, tip = old, next(active.neighbors(old))
        while (tip not in pinned and active.degree(tip) == 2 and not nodes[tip].get("isNotable")
               and not nodes[tip].get("isMultipleChoice") and not nodes[tip].get("isFreeAllocate")
               and not nodes[tip].get("isMultipleChoiceOption")):
            drop.add(tip)
            prev, tip = tip, next(n for n in active.neighbors(tip) if n != prev)
        kept = used - drop
        remaining = kept | starts
        for new in sorted(set(graph) - used - bound):
            if (not nodes[new].get("isMultipleChoiceVariant") or nodes[new].get("variantRequirement")
                    or not nx.has_path(graph, next(iter(starts)), new)):
                continue
            route = nx.shortest_path(graph, next(iter(starts)), new)
            add = [n for n in route if n not in remaining]
            if (any(nodes[n].get("isNotable") or nodes[n].get("isMultipleChoice")
                    or nodes[n].get("isMultipleChoiceOption") or nodes[n].get("variantRequirement")
                    or nodes[n].get("isFreeAllocate") for n in add[:-1])
                    or _asc_point_cost(gd, drop) != _asc_point_cost(gd, add)
                    or _violates_asc_exclusivity(gd, graph, remaining, add)):
                continue
            for opt in nodes[new].get("variantOptions") or []:
                trial = deepcopy(spec)
                trial["nodes"] = [n for n in spec["nodes"] if int(n) not in drop] + add
                trial["attributeChoices"] = {k: v for k, v in attrs.items() if int(k) not in drop}
                trial["attributeChoices"][str(new)] = opt["effectId"]
                yield old, new, trial


def optional_reservations(gd, spec, optional):
    main = spec.get("mainSocketGroup", 1) - 1
    for i, group in enumerate(spec["skills"]):
        if i == main or not group.get("enabled", True) or not group.get("gems"):
            continue
        gem = group["gems"][0]
        name = gem.get("name", "")
        if not gem.get("enabled", True) or name not in optional or group.get("label") != name:
            continue
        if gd.gem_has_skill_type(gd.find_gem(name), "HasReservation"):
            yield i, name


def _combine_changes(base, first, second):
    """Combine independent choices only. A node or override may be changed once."""
    nodes = set(map(int, base["nodes"]))
    attrs = {str(k): v for k, v in base.get("attributeChoices", {}).items()}
    result = deepcopy(base)
    if second.get("skills") != base.get("skills"):
        return None
    # The first edit may have already paid for its reservation by removing
    # an optional skill. Preserve that edit and its adjusted main index.
    for key in ("skills", "mainSocketGroup"):
        if key in first:
            result[key] = deepcopy(first[key])
    result["attributeChoices"] = dict(attrs)
    touched = set()
    for trial in (first, second):
        changed = set(map(int, trial["nodes"])) ^ nodes
        values = {str(k): v for k, v in trial.get("attributeChoices", {}).items()}
        effects = {k for k in attrs.keys() | values.keys() if attrs.get(k) != values.get(k)}
        affected = changed | set(map(int, effects))
        if affected & touched:
            return None
        touched.update(affected)
        result["nodes"] = [n for n in result["nodes"] if int(n) not in changed]
        result["nodes"].extend(n for n in trial["nodes"] if int(n) not in nodes)
        for key in effects:
            if key in values:
                result.setdefault("attributeChoices", {})[key] = values[key]
            else:
                result["attributeChoices"].pop(key, None)
    return result


def optimise_choices(worker, gd, spec, gem, tier, ascendancy, baseline, optional, log,
                     locked=(), partner=False, limit=32, keep_frontier=False):
    """Challenge the baseline with single edits, then one complementary edit per blocker.

    Rank by verified boss DPS without sacrificing EHP. Keep legal alternatives
    in the trace even when they lose. Never use a rejected score as the baseline.
    """
    if not baseline.valid or not baseline.xml_roundtrip_checked or not baseline.xml_roundtrip_ok:
        log["skip"] = "invalid_or_unchecked_baseline"
        return None
    locked = {name.casefold() for name in locked if name}
    log.update(baseline_dps=baseline.witnessed_effective_dps, baseline_ehp=baseline.total_ehp,
               limit=limit, attempts=[])
    rows = log["attempts"]
    winner = None
    selected = None
    healthier = []
    fragile = []
    frontier = []

    def quality(report):
        # Only break an actual tie with surplus earned after paying the opener.
        return (report.witnessed_effective_dps, report.total_ehp,
                (report.charge_payment or {}).get("life_overflow", 0.))

    def assess(old, new, trial, parent=None, removed=""):
        nonlocal winner, selected
        # An old snapshot can assert ailments or charges that this replacement
        # no longer earns. Let the verifier reconstruct them on the new set.
        trial["config"] = {k: v for k, v in spec.get("config", {}).items()
                           if k in ("enemyIsBoss", "enemyLevel", "enemyDistance", "enemyPhysicalReduction")}
        report = verify_build_spec(worker, gd, trial, gem, tier=tier, one_button=trial.get("one_button", False),
                                   run_partner_ablation=partner, inspect_roundtrip_xml=True)
        reasons = list(report.hard_violations)
        if not report.xml_roundtrip_checked or not report.xml_roundtrip_ok:
            reasons.append("roundtrip_failed_or_unchecked")
        if report.dropped_nodes or report.dropped_slots:
            reasons.append("dropped_nodes_or_items")
        if any(x.startswith("xml_roundtrip_dps_drift") for x in report.warnings):
            reasons.append("roundtrip_dps_drift")
        if baseline.charge_payment and not report.charge_payment:
            reasons.append("missing_charge_payment")
        effect = trial.get("attributeChoices", {}).get(str(new))
        variant = next((o["name"] for o in gd.nodes[new].get("variantOptions") or []
                        if o["effectId"] == effect), "")
        row = dict(variant=variant, effect_id=effect, id=len(rows), parent=parent, old=old, new=new, choice=gd.nodes[new]["name"],
                   removed=removed, reasons=reasons, warnings=report.warnings, status="rejected")
        rows.append(row)
        if not report.valid or reasons:
            return row
        trial["config"] = dict(report.witnessed_config)
        row.update(dps=report.witnessed_effective_dps, ehp=report.total_ehp, life_overflow=quality(report)[2])
        if keep_frontier:
            # Never add conditional surplus to static EHP. Keep the alternatives
            # that trade one measured benefit for another for separate replay.
            score = quality(report)
            def dominates(a, b):
                return all(x >= y for x, y in zip(a, b))
            if not dominates(quality(baseline), score) and not any(
                    dominates(item["score"], score) for item in frontier):
                frontier[:] = [item for item in frontier if not dominates(score, item["score"])]
                frontier.append(dict(id=row["id"], score=score, spec=trial))
        if report.total_ehp < baseline.total_ehp:
            row["status"] = "lower_ehp"
            if report.witnessed_effective_dps > baseline.witnessed_effective_dps:
                fragile.append((row, trial))
        elif quality(report) <= quality(baseline):
            row["status"] = "no_dps_gain"
        elif winner and quality(report) <= quality(winner.report):
            row["status"] = "outscored"
        else:
            if selected is not None:
                selected["status"] = "outscored"
            selected = row
            row["status"] = "selected"
            winner = Choice(old, new, removed, trial, report)
        return row

    blocked = []
    for old, new in alternatives(gd, ascendancy, spec, locked):
        if len(rows) >= limit:
            log["truncated"] = True
            break
        trial = deepcopy(spec)
        trial["nodes"] = [new if int(n) == old else n for n in spec["nodes"]]
        row = assess(old, new, trial)
        if row.get("ehp", 0) > baseline.total_ehp:
            healthier.append((row, trial))
        if any(r.startswith("negative_spirit_unreserved:") for r in row["reasons"]):
            blocked.append((row, trial))
    for old, new, trial in variant_trials(gd, ascendancy, spec, locked):
        if len(rows) >= limit:
            log["truncated"] = True
            break
        row = assess(old, new, trial)
        if row.get("ehp", 0) > baseline.total_ehp:
            healthier.append((row, trial))
        if any(r.startswith("negative_spirit_unreserved:") for r in row["reasons"]):
            blocked.append((row, trial))
    reserve = min(3, len(healthier), max(0, limit - len(rows) - len(blocked)))
    for idx, name in optional_reservations(gd, spec, optional):
        for row, trial in blocked:
            if len(rows) >= limit - reserve:
                log["truncated"] = True
                break
            repair = deepcopy(trial)
            del repair["skills"][idx]
            if idx < repair.get("mainSocketGroup", 1) - 1:
                repair["mainSocketGroup"] -= 1
            assess(row["old"], row["new"], repair, row["id"], name)
    # A higher-damage mastery can sacrifice block. Re-evaluate the best such
    # proposal with a disjoint branch that improved defence on the same build.
    for hit, trial in sorted(fragile, key=lambda pair: -pair[0]["dps"]):
        if len(rows) >= limit:
            break
        for guard, defense in sorted(healthier, key=lambda pair: -pair[0]["ehp"]):
            if len(rows) >= limit:
                break
            repair = _combine_changes(spec, trial, defense)
            if repair is None:
                continue
            graph = gd.ascendancy_graphs[ascendancy]
            used = set(map(int, repair["nodes"])) & set(graph)
            if _violates_asc_exclusivity(gd, graph, set(), sorted(used)):
                continue
            row = assess(hit["old"], hit["new"], repair, hit["id"], hit["removed"])
            row["defence"] = guard["id"]
    if keep_frontier:
        log["tradeoffs"] = frontier
    # Keep the decision separate from the paid replays on a later loadout.
    log["decision"] = dict(minimum_ehp=baseline.total_ehp, baseline=quality(baseline),
                           priority=["witnessed_effective_dps", "total_ehp", "life_overflow"],
                           selected_id=selected["id"] if selected else None,
                           selected_score=quality(winner.report if winner else baseline))
    return winner


def complete_weapon_pair(worker, gd, spec, gem, tier, baseline, equipped, remaining, log, partner=False):
    """Re-price the second copy of a discovered weapon with the final paid cycle.

    The earlier screen uses sheet stats. A different recovery source can
    dominate after links and charge costs settle. Keep the alternate set
    fixed and charge a full extra copy without rare resale credit.
    """
    from .uniques import format_unique_for_pob
    from .tree_recovery import weapon_requirement_issues

    hands = ("Weapon 1", "Weapon 2")
    owned = [u for u in equipped if u["slot"] in hands]
    if len(owned) != 1 or not baseline.valid or not baseline.charge_payment:
        return None
    first = owned[0]
    slot = next(s for s in hands if s != first["slot"])
    items = {i["slot"]: i["raw"] for i in spec["items"]}
    rare = items.get(slot, "")
    if not rare.startswith("Rarity: RARE\n"):
        return None
    meta = gd.uniques_by_name.get(first["name"])
    price = float(first.get("divines") or 0.)
    log.update(name=first["name"], slot=slot, price=price, status="rejected")
    if (not meta or meta.get("base") != first["base"] or price <= 0
            or items.get(first["slot"], "").splitlines()[1:3] != [first["name"], first["base"]]):
        log["reason"] = "unconfirmed_item_or_quote"
        return None
    if len(equipped) >= tier.max_uniques or price > min(remaining, tier.max_unique_divines) + 1e-8:
        log["reason"] = "unique_count_or_budget"
        return None
    trial = deepcopy(spec)
    raw = format_unique_for_pob(meta["raw"], replaced_rare_raw=rare, main_gem_name=gem.name,
                                slot=slot, tier_name=tier.name, offense_profile=spec.get("offenseProfile", ""))
    next(i for i in trial["items"] if i["slot"] == slot)["raw"] = raw
    trial["config"] = {k: v for k, v in spec["config"].items()
                       if k in ("enemyIsBoss", "enemyLevel", "enemyDistance", "enemyPhysicalReduction")}
    r = verify_build_spec(worker, gd, trial, gem, tier=tier, one_button=trial.get("one_button", False),
                          run_partner_ablation=partner, inspect_roundtrip_xml=True)
    log.update(dps=r.witnessed_effective_dps, ehp=r.total_ehp, issues=r.hard_violations,
               warnings=r.warnings, payment=r.charge_payment)
    if (not r.valid or not r.charge_payment or not r.xml_roundtrip_checked or not r.xml_roundtrip_ok
            or r.dropped_nodes or r.dropped_slots or weapon_requirement_issues(gd, trial)
            or any(x.startswith("xml_roundtrip_dps_drift") for x in r.warnings)):
        log["reason"] = "unverified"
        return None
    if r.total_ehp < baseline.total_ehp or r.witnessed_effective_dps <= baseline.witnessed_effective_dps:
        log["reason"] = "lower_ehp_or_no_damage_gain"
        return None
    trial["config"] = r.witnessed_config
    log["status"] = "selected"
    return trial, r, dict(first, slot=slot)
