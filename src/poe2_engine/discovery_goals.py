"""Post-search counterfactuals. Never import a player export into the training population."""
from copy import deepcopy
from collections import Counter
import re
import xml.etree.ElementTree as ET

from .config import BUDGET_TIERS
from .data_extractor import support_family_keys
from .dependency_search import alternatives
from .gear import cap_charms_to_belt
from .jewel_search import verify_sockets
from .tree_recovery import (exchange_main_set_path, exchange_path, repair_tree, tree_issues,
                            _requirements, weapon_requirement_issues)
from .variant_goal import goal_paths
from .verifier import verify_build_spec


def primary(build, active_set=1):
    return build["nodes"] - set().union(*(s for i, s in build["sets"].items() if i != active_set))


def main_links(build, skill, active_set=1):
    return max((names for names, sets in build["groups"] if names[0] == skill and active_set in sets), key=len)[1:]


def passive_route(gd, spec, node):
    binding = int(spec.get("weaponSets", {}).get(str(node), 0))
    if node in spec["nodes"]:
        if binding in (0, 1):
            return spec, dict(already=True)
        # Promote a secondary allocation if the unchanged shared graph can fund it.
        trial = deepcopy(spec)
        trial["weaponSets"].pop(str(node))
        if not tree_issues(gd, trial):
            return trial, dict(promoted=node)
        return None, dict(blocker=f"already_bound_to_set:{binding}")
    paths = [path for path in (exchange_path(gd, spec, node),
                               exchange_main_set_path(gd, spec, node, max_hops=None)) if path]
    if not paths:
        return None, dict(blocker="no_connected_exchange_with_protected_nodes")
    trial, added, removed = min(paths, key=lambda p: (len(p[2]), len(p[1])))
    return trial, dict(added=added, removed=removed)


def _replace(items, slot, raw):
    return [i for i in items if i["slot"] != slot] + [dict(slot=slot, raw=raw)]


def _equip(gd, spec, gear, trace):
    trial = deepcopy(spec)
    for slot, raw in gear.items():
        if slot.startswith("Jewel "):
            used = set(trial.get("socketJewels", {}))
            sockets = sorted(str(n) for n in trial["nodes"] if gd.nodes[int(n)].get("isJewelSocket")
                             and not gd.nodes[int(n)].get("ascendancyName")
                             and str(n) not in trial.get("weaponSets", {}))
            if trial.get("uniqueJewel") and sockets:
                used.add(str(trial.get("uniqueJewelSocketNodeId") or sockets[0]))
            available = [n for n in sockets if n not in used]
            if not available:
                from .jewel_search import nearby_sockets
                result = next(nearby_sockets(gd, trial), None)
                if not result:
                    return None, "no_shared_socket_or_nearby_path"
                n, (trial, added, removed) = result
                trace.update(added=added, removed=removed)
                available = [str(n)]
            trace["socket"] = available[0]
            trial.setdefault("socketJewels", {})[available[0]] = raw
        elif "Jewel Socket" in slot:
            return None, "requires_item_socket_provider"
        else:
            trial["items"] = _replace(trial["items"], slot, raw)
    if weapon_requirement_issues(gd, trial):
        for active, providers in _requirements(gd, trial):
            if f"missing_weapon_permission:set{active}" not in weapon_requirement_issues(gd, trial):
                continue
            if len(providers) != 1:
                return None, "no_unambiguous_weapon_permission"
            trial, detail = passive_route(gd, trial, next(iter(providers)))
            trace["permission"] = detail
            if not trial:
                return None, "unreachable_weapon_permission"
    capped = cap_charms_to_belt(trial["items"])
    removed = set(i["slot"] for i in trial["items"]) - set(i["slot"] for i in capped)
    if removed & gear.keys():
        return None, "insufficient_belt_charm_capacity"
    if removed:
        trace["evicted"] = sorted(removed)
        trial["items"] = capped
    return trial, None


def _available_group(gd, names, tier):
    gems = []
    for name in names:
        gem = gd.gems_by_name.get(name)
        if not gem:
            return None, "unknown_gem:" + name
        gems.append(dict(id=gem.id, name=gem.name, level=1 if gem.is_support else tier.gem_level,
                         quality=0 if gem.is_support else tier.gem_quality))
    return gems, None


def _links(gd, spec, main, target, tier, trace):
    trial = deepcopy(spec)
    links = trial["skills"][trial["mainSocketGroup"]-1]["gems"]
    if isinstance(target, str):
        gem = gd.gems_by_name.get(target)
        if not gem or not gem.is_support:
            return None, "unknown_support"
        families = support_family_keys(gem)
        conflict = [i for i, link in enumerate(links) if i and
                    families.intersection(support_family_keys(gd.gems_by_name.get(link["name"])))]
        if conflict or len(links) > tier.support_slots:
            old = conflict[0] if conflict else len(links)-1
            trace["replaced"] = links.pop(old)["name"]
        target = [g["name"] for g in links[1:]] + [target]
    if len(target) > tier.support_slots:
        return None, "support_slot_budget"
    additions, error = _available_group(gd, target, tier)
    if error:
        return None, error
    if any(not gd.gems_by_name[n].is_support for n in target):
        return None, "active_in_main_support_list"
    links[1:] = additions
    return trial, None


def _target_present(evidence, goal, spec, trace):
    info = evidence["inspection"]
    kind, name = goal["kind"], goal["name"]
    groups = [[g["name"] for g in group.get("gems", ())] for group in info["socketGroups"]]
    provider = goal.get("provider", {})
    if kind in ("variant", "grant") or provider.get("effect"):
        value = trace["path"]
        if (info.get("allocatedVariants") or {}).get(str(value["node"])) != value["effect"]:
            return "requested_effect_missing"
    if kind in ("skill", "grant", "item_skill", "utility_links"):
        if not any(g and g[0] == name and (kind != "utility_links" or g[1:] == goal["links"]) for g in groups):
            return "skill_or_links_not_active_after_reload"
    if kind in ("support", "main_links"):
        expected = [g["name"] for g in spec["skills"][spec["mainSocketGroup"]-1]["gems"]]
        if expected not in groups:
            return "primary_links_changed"
    root = ET.fromstring(evidence["xml"])
    if provider:
        skills = root.find("Skills")
        active_skills = next(s for s in skills.findall("SkillSet") if s.get("id") == skills.get("activeSkillSet","1"))
        def matches(group):
            if group.get("enabled") == "false" or not len(group) or group[0].get("nameSpec") != name:
                return False
            if [g.get("nameSpec") for g in group.findall("Gem") if g.get("enabled") != "false"] != [name,*goal.get("links",[])]:
                return False
            source = group.get("source", "")
            if provider.get("slot"):
                return (source == "Default Attack" and group.get("slot") == provider["slot"]
                        and group[0].get("gemId") == provider["gem_id"]
                        and [i for i in range(1,4) if group.get(f"set{i}") != "false"] == provider["sets"])
            if provider.get("effect"):
                return source == "Tree:" + str(trace["path"]["node"])
            return source.startswith("Item:") and group.get("slot") in provider.get("gear",{})
        if not any(matches(group) for group in active_skills.findall("Skill")):
            return "native_source_or_links_not_retained"
    tree = root.find("Tree")
    active = tree.findall("Spec")[int(tree.get("activeSpec", "1"))-1]
    if kind in ("ascendancy", "passive", "keystone"):
        if str(goal["node"]) not in active.get("nodes", "").split(","):
            return "requested_passive_missing"
    if "socket" in trace and not verify_sockets(evidence["xml"], spec["socketJewels"]):
        return "jewel_missing_after_export"
    requested = dict(goal.get("gear", provider.get("gear",{})))
    if trace.get("belt_added"):
        requested["Belt"] = goal["belt"]
    if requested:
        items = root.find("Items")
        equipped = next(s for s in items.findall("ItemSet") if s.get("id") == items.get("activeItemSet","1"))
        item_map = {i.get("id"):i.text.strip().splitlines()[1:3] for i in items.findall("Item") if i.text}
        actual = {s.get("name"):item_map.get(s.get("itemId")) for s in equipped.findall("Slot")}
        for slot, raw in requested.items():
            if not slot.startswith("Jewel ") and actual.get(slot) != raw.splitlines()[1:3]:
                return "item_name_or_base_not_retained:" + slot
    return None

def propose(gd, data, goal, trace):
    source = data["audit_spec"]
    e = data["entry"]
    tier = BUDGET_TIERS[e["budget_tier"]]
    asc = e["ascendancy_name"]
    kind = goal["kind"]
    name = goal["name"]
    if kind in ("variant", "grant"):
        path = trace["path"] = {}
        result = next(goal_paths(gd, asc, source, goal["effect"], tier.ascendancy_points, path), None)
        return (result[0], None) if result else (None, " | ".join(path["blockers"]))
    if kind in ("passive", "keystone"):
        trial, detail = passive_route(gd, source, goal["node"])
        trace.update(detail)
        return trial, detail.get("blocker")
    if kind == "ascendancy":
        for old, new in alternatives(gd, asc, source, set()):
            if new == goal["node"]:
                trial = deepcopy(source)
                trial["nodes"] = [new if int(n) == old else n for n in source["nodes"]]
                trace["refunded"] = old
                return trial, None
        # Fallback: equal-cost 2-node depth-2 ascendancy branch swap (e.g. travel + notable <-> sibling travel + notable)
        graph = gd.ascendancy_graphs.get(asc)
        if graph is not None and goal["node"] in graph:
            import networkx as nx
            used = set(map(int, source["nodes"]))
            asc_used = used & set(graph)
            starts = {n for n in graph if gd.nodes.get(n, {}).get("isAscendancyStart")}
            target_node = int(goal["node"])
            target_parents = [p for p in graph.neighbors(target_node) if p not in asc_used and p not in starts]
            for tp in sorted(target_parents):
                anchors = [a for a in graph.neighbors(tp) if a in asc_used]
                if not anchors:
                    continue
                if bool(gd.nodes.get(target_node, {}).get("isFreeAllocate")) or bool(gd.nodes.get(tp, {}).get("isFreeAllocate")):
                    continue
                for op in sorted(asc_used - starts):
                    if gd.nodes.get(op, {}).get("isFreeAllocate") or str(op) in (source.get("weaponSets") or {}):
                        continue
                    for on in sorted(n for n in graph.neighbors(op) if n in asc_used and n not in starts and sum(1 for nb in graph.neighbors(n) if nb in asc_used) == 1):
                        if gd.nodes.get(on, {}).get("isFreeAllocate") or str(on) in (source.get("weaponSets") or {}):
                            continue
                        if on == op:
                            continue
                        # Verify remaining allocated ascendancy nodes stay connected to start and cost is equal
                        new_asc = (asc_used - {op, on}) | {tp, target_node}
                        sub = graph.subgraph(new_asc)
                        if starts and any(not nx.has_path(sub, s, n) for s in starts & new_asc for n in new_asc):
                            continue
                        if len(new_asc) != len(asc_used):
                            continue
                        trial = deepcopy(source)
                        trial["nodes"] = [n for n in source["nodes"] if int(n) not in (op, on)] + [tp, target_node]
                        trace["refunded"] = [op, on]
                        trace["added_branch"] = [tp, target_node]
                        return trial, None
        return None, "no_equal_cost_sibling"
    if kind in ("main_links", "support"):
        return _links(gd, source, e["main_skill"], goal.get("links", name), tier, trace)
    if "gear" in goal:
        trial, error = _equip(gd, source, goal["gear"], trace)
        if error == "insufficient_belt_charm_capacity" and goal.get("belt"):
            trace.update(belt_added=True, initial_block=error)
            return _equip(gd, source, dict(goal["gear"], Belt=goal["belt"]), trace)
        return trial, error
    if kind in ("skill", "utility_links"):
        provider = goal.get("provider")
        if provider:
            if "gear" in provider:
                trial, error = _equip(gd, source, provider["gear"], trace)
            else:
                trial, error = propose(gd, data, provider, trace)
            if error or not trial:
                return None, error or "no_provider"
            trial = deepcopy(trial)
            gems, error = _available_group(gd, [name,*goal.get("links",[])], tier)
            if error:
                return None, error
            if len(gems) > 1 + tier.support_slots:
                return None, "support_slot_budget"
            slot = provider.get("slot")
            if slot:
                if not provider.get("gem_id"):
                    return None, "unknown_default_attack"
                gems[0]["id"] = provider["gem_id"]
                grant = dict(grantDefault=True, slot=slot)
            elif provider.get("effect"):
                grant = dict(grantNode=trace["path"]["node"])
            else:
                grant = dict(grantSlot=next(iter(provider["gear"])))
            group = next((g for g in trial["skills"] if g["gems"][0]["name"] == name
                          and all(g.get(k) == v for k,v in grant.items())), None)
            if group is None:
                group = dict(label=name, enabled=True, **grant)
                trial["skills"].append(group)
            if slot:
                group.update({f"set{i}":i in provider["sets"] for i in range(1,4)})
            group["gems"] = gems
            return trial, None
        g = gd.gems_by_name.get(name)
        if not g or g.from_item:
            return None, "needs_native_provider"
        if any("Grants Skill: " + name in n.get("stats", ()) for n in gd.nodes.values()):
            return None, "needs_native_tree_grant"
        trial = deepcopy(source)
        gems, err = _available_group(gd, [name] + goal.get("links", []), tier)
        if err:
            return None, err
        if len(gems) > 1 + tier.support_slots:
            return None, "support_slot_budget"
        group = next((o for o in trial["skills"] if o["gems"][0]["name"] == name), None)
        if not group:
            # Hold slot count fixed. Leave mandatory providers and recovery untouched.
            protected = {e["main_skill"], (e.get("charge_setup") or {}).get("skill"),
                         (data.get("verification", {}).get("charge_payment") or {}).get("recovery_skill")}
            donors = [o for o in reversed(trial["skills"]) if o["gems"][0]["name"] not in protected]
            if not donors:
                return None, "no_replaceable_group"
            group = next((o for o in donors if o.get("label") in e.get("spirit_gems", [])
                          and (g.spirit_cost or g.is_spirit)), donors[0])
            trace["replaced"] = group["gems"][0]["name"]
            group.clear()
            group.update(label=name, enabled=True, set1=True, set2=False, set3=False)
        group["gems"] = gems
        return trial, None
    return None, goal.get("reason", "unsupported_goal")


def assess(worker, gd, data, goal, *, screen=False):
    """Run one intervention on a clean copy. No ladder score enters the optimiser."""
    trace = dict(status="blocked", stage="path", errors=[])
    trial, err = propose(gd, data, goal, trace)
    if err or trial is None:
        trace["errors"] = [err or "no_path"]
        return trace
    trial = deepcopy(trial)
    trial["config"] = {k:v for k,v in trial["config"].items()
                       if k in ("enemyIsBoss", "enemyLevel", "enemyDistance", "enemyPhysicalReduction")}
    e = data["entry"]
    main = gd.find_gem(e["main_skill"])
    issues = tree_issues(gd, trial)
    if issues:
        trace.update(stage="tree", errors=issues)
        return trace
    for attempt in range(2):
        evidence = {}
        if screen:
            ev = worker.evaluate_spec(dict(trial, includeExports=True, includeGroupWitness=True))
            if not ev.ok or not ev.pob_xml:
                trace.update(stage="preview", errors=[ev.error or "no_xml"])
                return trace
            st = ev.stats
            errors = [f"{k}_deficit:{getattr(st,k+'_val')}<{getattr(st,'req_'+k)}"
                      for k in ("str","dex","int") if getattr(st,k+"_val") < getattr(st,"req_"+k)]
            if st.spirit_unreserved < 0:
                errors.append(f"negative_spirit_unreserved:{st.spirit_unreserved}")
            if st.disabled_item_slots:
                errors.append("disabled_items")
            if not errors:
                loaded = worker.inspect_xml(ev.pob_xml)
                info = loaded.get("inspection", {})
                if not loaded.get("ok"):
                    errors.append("xml_failed")
                elif any(info.get(k) for k in ("droppedSlots","droppedNodes","disabledItemSlots")):
                    errors.append("dropped_after_import")
                else:
                    evidence.update(inspection=info, xml=ev.pob_xml)
        else:
            r = verify_build_spec(worker, gd, trial, main, tier=BUDGET_TIERS[e["budget_tier"]],
                                  inspect_roundtrip_xml=True, inspection_evidence=evidence)
            errors = list(r.hard_violations)
            if not r.valid and not errors:
                errors.append("invalid")
            if not r.xml_roundtrip_ok or not r.xml_roundtrip_checked:
                errors.append("xml_not_verified")
            if trial.get("requireIndependentCharges") and not r.charge_payment:
                errors.append("unpaid_charge_cycle")
            if any(w.startswith("xml_roundtrip_dps_drift") for w in r.warnings):
                errors.append("xml_dps_drift")
            trace.update(warnings=r.warnings, hints=r.repair_hints)
        if not errors or attempt or not any("_deficit:" in x for x in errors):
            break
        trace["before_repair"] = errors
        repair = repair_tree(worker, gd, trial)
        if not repair.spec:
            trace["repair_blocker"] = repair.error
            break
        trace["repair"] = repair.changes
        trial = repair.spec
    if errors:
        trace.update(stage="preview" if screen else "verification", errors=errors)
        return trace
    error = _target_present(evidence, goal, trial, trace)
    if error:
        trace.update(stage="reimport", errors=[error])
        return trace
    if screen:
        trace.update(stage="reimport", status="imported_only")
    else:
        trace.update(status="verified", stage="reimport", dps=r.witnessed_effective_dps,
                     ehp=r.total_ehp, payment=r.charge_payment,
                     dps_delta=round(r.witnessed_effective_dps-e["effective_dps"], 2),
                     ehp_delta=round(r.total_ehp-e["total_ehp"], 2))
    return trace
