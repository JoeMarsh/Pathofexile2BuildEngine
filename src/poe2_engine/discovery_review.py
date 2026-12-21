"""Read-only evidence inventory. A match is a review lead and never earns credit."""
from functools import lru_cache

from .mechanic_primitives import load_verified_interactions


def _enabled(row):
    return str(row.get("enabled", True)).lower() not in {"0", "false"}


def observed_loadout(gd, spec, witnesses=(), uniques=(), ascendancy="", pruned=""):
    """Keep socket contexts and granted sources without copying raw items or PoB XML."""
    from .tree_optimizer import _asc_node_meta_for

    groups, grants, details = [], [], []
    for group in spec.get("skills", ()):
        gems = [g for g in group.get("gems", ()) if _enabled(g) and g.get("name")]
        if not _enabled(group) or not gems:
            continue
        groups.append([g["name"] for g in gems])
        active = gems[0]
        details.append({k: active[k] for k in ("id", "statSet", "level", "quality") if k in active})
        if group.get("grantNode") or group.get("grantSlot") or active.get("fromItem"):
            grants.append({k: group[k] for k in ("grantNode", "grantSlot") if k in group}
                          | {"skill": active["name"]})
    witnessed = sorted({w.gem_name for w in witnesses if getattr(w, "gem_name", "")})
    passive_names = set()
    for nid in spec.get("nodes", ()):
        meta = _asc_node_meta_for(gd, int(nid), ascendancy)
        if meta.get("name") and (meta.get("ascendancyName") or meta.get("isKeystone") or meta.get("isNotable")):
            passive_names.add(meta["name"])
    return dict(kind="inventory", groups=groups, active=details, grants=grants,
                witnessed=witnessed, passives=sorted(passive_names), ascendancy=ascendancy,
                uniques=sorted({u["name"] for u in uniques if isinstance(u, dict) and u.get("name")}),
                pruned=pruned)


@lru_cache(maxsize=1)
def _registry():
    return load_verified_interactions()


def inventory_matches(inventory, registry, primitives=()):
    """Collect matching endpoints, including state questions that need gameplay evidence."""
    groups = inventory["groups"]
    names = {g for group in groups for g in group} | set(inventory["witnessed"])
    gear = set(inventory["uniques"])
    passives = set(inventory["passives"])
    supports = set(inventory["supports"])
    skills = names - supports

    def matches(endpoint):
        if endpoint.kind in {"state", "resource"}:
            # Context only. Presence of the source is insufficient to establish activation.
            return {endpoint.name}
        if endpoint.kind == "tag":
            return {n for n in skills if endpoint.matches(n, tags=set(inventory["tags"].get(n, [])))}
        if endpoint.kind == "primitive":
            return {p.source_name for p in primitives if p.source_name in names | gear | passives
                    and endpoint.matches(p.source_name, primitives={p.primitive_kind})}
        choices = {"skill": skills, "support": supports, "passive": passives,
                   "unique": gear, "ascendancy": passives | {inventory["ascendancy"]}}
        # Some older endpoint lists contain aliases of mixed kinds.
        return set(endpoint.tokens) & (choices.get(endpoint.kind, set()) | (skills if endpoint.kind == "unique" else set()))

    for rule in registry.hypotheses():
        producers = matches(rule.producer)
        if not producers:
            continue
        for source in sorted(producers):
            for target in sorted(matches(rule.consumer) - {source}):
                if rule.producer.kind == "support" and not any(
                        source in group and target in group for group in groups):
                    continue
                reason = ("source_only" if rule.consumer.kind in {"resource", "state"}
                          else "co_occurrence")
                yield dict(rule_id=rule.id, producer=source, consumer=target, reason=reason)


def observe_attempt(gd, task, result):
    """Inventory all attempts, including failed and pruned setups, before archive filtering."""
    entry = result.get("entry") or {}
    main = entry.get("main_skill") or task.get("main_skill", "")
    partner = entry.get("combo_partner") or ""
    inventory = result.get("observed_loadout")
    if inventory is None:
        inventory = observed_loadout(
            gd, result.get("audit_spec") or {}, uniques=entry.get("equipped_uniques") or (),
            ascendancy=entry.get("ascendancy_name") or task.get("ascendancy_name", ""),
            pruned=(result.get("verification") or {}).get("pruned_partner") or entry.get("pruned_partner", ""),
        )
    inventory = dict(inventory, main_skill=main, partner_skill=partner)
    if not inventory["groups"] and main:
        inventory["groups"] = [[main, *(entry.get("supports") or ())]]
        if partner:
            inventory["groups"].append([partner, *(entry.get("partner_supports") or ())])
        inventory["inferred"] = True
    names = {n for group in inventory["groups"] for n in group} | set(inventory["witnessed"])
    if inventory["pruned"]:
        names.add(inventory["pruned"])
    inventory["tags"] = {n: sorted(g.tags) for n in sorted(names)
                         if (g := gd.gems_by_name.get(n)) and not g.is_support}
    inventory["supports"] = sorted(n for n in names if n in gd.support_gems_by_name)
    observations = [inventory]
    if result.get("partner_screen"):
        inventory["partner_screen"] = result["partner_screen"]
    if result.get("partner_swap"):
        inventory["partner_swap"] = result["partner_swap"]
    for owner in (task, result):
        for item in owner.get("observations") or ():
            if item.get("rule_id"):
                observations.append(dict({"main_skill": main, "partner_skill": partner}, **item))
    for match in inventory_matches(inventory, _registry()):
        observations.append(dict(main_skill=main, partner_skill=partner, **match))
    if inventory["pruned"] and inventory["pruned"] not in inventory["witnessed"]:
        trial = dict(inventory, groups=[*inventory["groups"], [inventory["pruned"]]])
        for match in inventory_matches(trial, _registry()):
            if inventory["pruned"] in (match["producer"], match["consumer"]):
                match.update(reason="pruned_partner", main_skill=main, partner_skill=inventory["pruned"])
                observations.append(match)
    return observations
