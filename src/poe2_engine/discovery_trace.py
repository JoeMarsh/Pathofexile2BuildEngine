"""Bounded layout exploration and original selection evidence, independent of references."""
from hashlib import sha256


def _has_caster_staff(gd) -> bool:
    """True when GameData has at least one non-Warstaff caster Staff base."""
    staves = gd.bases_by_type.get("Staff") or ()
    return any(
        not isinstance(b, dict)
        or (
            b.get("subType") != "Warstaff"
            and "quarterstaff" not in str(b.get("name", "")).lower()
        )
        for b in staves
    )


def caster_layout(gd, gem, seed):
    """Stratify unrestricted casters across Staff, Shield, Sceptre and default Focus layouts across all budgets."""
    tags = set(gem.tags)
    if gem.weapon_types or tags & {"attack", "trap", "meta", "hazard"}:
        return None, None
    if not tags & {"spell", "minion"}:
        return None, None
    from .gear import _weapon_type_for_skill
    default = _weapon_type_for_skill(gem, gd)
    if default not in ("Wand", "Sceptre"):
        return None, None
    if seed % 4 == 1 and default == "Wand" and _has_caster_staff(gd):
        return "Staff", None
    if seed % 4 == 2 and gd.bases_by_type.get("Shield"):
        return default, "Shield"
    if seed % 4 == 3 and default == "Wand" and gd.bases_by_type.get("Sceptre"):
        return default, "Sceptre"
    return None, None


def item_snapshots(items):
    result = {}
    for item in items:
        raw = (item.get("raw") or "").strip()
        lines = raw.splitlines()
        if len(lines) < 2 or not item.get("slot"):
            continue
        rarity = lines[0].removeprefix("Rarity: ").strip()
        base = lines[2] if rarity in ("RARE", "UNIQUE") and len(lines) > 2 else lines[1]
        result[item["slot"]] = dict(base=base, rarity=rarity, name=lines[1],
                                   digest=sha256(raw.encode()).hexdigest())
    return result


def gear_record(gear, calls, family, offhand):
    return dict(items=item_snapshots(gear.items), bases=calls, tier=gear.rare_tier,
                weapon=gear.weapon_type, defence=gear.defense_profile, offence=gear.offense_profile,
                estimate=gear.estimated_divines, requested=family, offhand=offhand)


def partner_routes(graph, main, candidates, one_button):
    """Check graph edges only. An absent edge says nothing about a utility role."""
    if one_button or main.name not in graph.mechanics:
        return {}
    root = graph.mechanics[main.name]
    shortlisted = {p.partner_skill for p in candidates}
    result = {}
    for name, other in graph.mechanics.items():
        if name == main.name or name in shortlisted:
            continue
        edges = sorted((root.consumes & other.produces) | (root.produces & other.consumes))
        result[name] = dict(status="edge_outside_pool", edges=edges) if edges else dict(status="no_graph_edge")
    return result
