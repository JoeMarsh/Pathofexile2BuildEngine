"""Bounded proposal search. Role matches never become stat modifiers or fitness."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from itertools import combinations
import json
import re

import networkx as nx

from .config import BUDGET_TIERS
from .gear import _defense_profile_for_gem, _weapon_type_for_skill
from .mechanic_primitives import classify_interaction_tier, load_verified_interactions
from .mechanism_engine import MechanismBrick, ResourceFootprint, are_bricks_composable
from .optimizer import _pick_spirit_gems, _pick_utility_skill_groups
from .rotation_optimizer import candidate_partner_sustain_supports
from .synergy import (compute_skill_ascendancy_affinity, get_synergy_graph,
                      required_ascendancy_node_for_skill)
from .tree_optimizer import (_asc_candidate_targets, _asc_granted_skill_weapon_compatible,
                             _asc_node_meta_for, _asc_point_cost, _violates_asc_exclusivity)


@dataclass(frozen=True)
class PackageRow:
    brick: MechanismBrick
    roles: tuple[str, ...]
    rules: tuple[str, ...] = ()


def check_package(rows, *, complete=True, registry=None, available=(), **limits):
    """Physical compatibility first. Resolve prerequisites from actual providers
    in order, so a cycle without an initial source cannot start.
    """
    bricks = [row.brick for row in rows]
    ok, reason = are_bricks_composable(bricks, **limits)
    if not ok:
        return False, reason
    if len({b.id for b in bricks}) != len(bricks):
        return False, "duplicate_source"
    for row in rows:
        for rule in row.rules:
            entry = (registry or load_verified_interactions()).get(rule)
            if not entry or not entry.is_verified:
                return False, "unverified_rule:" + rule
    states = set(available)
    pending = [b.footprint for b in bricks]
    while pending:
        ready = [p for p in pending if states.issuperset(p.requires_mechanics)]
        if not ready:
            missing = {m for p in pending for m in p.requires_mechanics} - states
            return (False, "missing_provider:" + ",".join(sorted(missing))) if complete else (True, "partial")
        for p in ready:
            states.update(p.enables_mechanics)
            pending.remove(p)
    return True, "ok"


def resolve_providers(initial, candidates, *, width=4, available=(), **limits):
    """Fill the scarcest unmet need first, retaining partial combinations.

    A branch bound limits the number of *alternatives*, never the number of
    dependencies in a chain. This also lets zero-lift enablers survive.
    """
    providers = defaultdict(list)
    for row in candidates:
        for state in row.brick.footprint.enables_mechanics:
            providers[state].append(row)
    queue = [tuple(initial)]
    seen = set()
    while queue:
        next_queue = []
        for group in queue:
            key = frozenset(r.brick.id for r in group)
            if key in seen:
                continue
            seen.add(key)
            if not check_package(group, complete=False, available=available, **limits)[0]:
                continue
            supplies = set(available)
            needs = set()
            for row in group:
                supplies.update(row.brick.footprint.enables_mechanics)
                needs.update(row.brick.footprint.requires_mechanics)
            missing = needs - supplies
            if not missing:
                if check_package(group, available=available, **limits)[0]:
                    yield group
                continue
            scarce = min(missing, key=lambda m: (len(providers[m]), m))
            for row in providers[scarce]:
                if row.brick.id not in key:
                    next_queue.append((*group, row))
        queue = next_queue[:width]


# Text proposes where to spend probes. The complete spec and paid rotation must
# independently earn the actual effects. No role confers access to a condition.
_TOPICS = {
    "defence": r"armour|evasion|energy shield|block|resistance|damage taken|maximum life",
    "sustain": r"leech|regenerate|recover|recharge|mana cost|skill costs|on hit.*life",
    "utility": r"movement|speed|stun|freeze|slow|immun|ailment|spirit|cooldown",
    "additional_damage": r"curse|mark|exposure|penetrat|armour break|critical|extra damage",
    "clear": r"area of effect|on kill|explode|chain|pierce|additional projectile",
}


def _roles(text):
    return tuple(k for k, pattern in _TOPICS.items() if re.search(pattern, text, re.I))


@dataclass(frozen=True)
class Bundle:
    nodes: tuple[int, ...]
    names: tuple[str, ...]
    roles: frozenset[str]
    words: frozenset[str]
    points: int


def ascendancy_bundles(gd, asc, points):
    graph = gd.ascendancy_graphs.get(asc.name)
    if graph is None or asc.start_node_id not in graph:
        return
    paths = nx.single_source_shortest_path(graph, asc.start_node_id)
    targets = sorted(set(_asc_candidate_targets(gd, asc)).intersection(paths))
    seen = set()
    for size in (1, 2):
        for group in combinations(targets, size):
            nodes = tuple(dict.fromkeys(n for t in group for n in paths[t][1:]))
            key = frozenset(nodes)
            if key in seen:
                continue
            seen.add(key)
            cost = _asc_point_cost(gd, list(nodes))
            if cost > points or _violates_asc_exclusivity(gd, graph, set(), list(nodes)):
                continue
            meta = [_asc_node_meta_for(gd, t, asc.name) for t in group]
            names = tuple(n.get("name", "") for n in meta)
            if not all(names):
                continue
            text = " ".join(str(s) for n in meta for s in n.get("stats", ())).lower()
            yield Bundle(nodes, names, frozenset(_roles(text)),
                         frozenset(re.findall("[a-z]+", text)), cost)


def _partner_options(gd, gem, weapon, graph, registry, one_button, on_skip):
    seen = set()
    if not one_button:
        for pair in graph.candidate_combo_partners(gem, weapon_type=weapon, limit=6):
            partner = gd.gems_by_name.get(pair.partner_skill)
            if partner is None or partner.name in seen:
                continue
            seen.add(partner.name)
            tier, rule = classify_interaction_tier(
                gem.name, partner.name, registry, producer_tags=set(gem.tags),
                consumer_tags=set(partner.tags))
            if rule and tier != 1:
                if on_skip:
                    on_skip(dict(main_skill=gem.name, partner_skill=partner.name,
                                 rule_id=rule.id, reason=rule.status))
                continue
            # Other ordinary partners remain proposals for the existing verifier.
            yield pair, partner, (rule.id,) if rule else ()
    yield None, None, ()


def _host(gd, cls, asc, gem, weapon, bundles, hardcore):
    required = required_ascendancy_node_for_skill(gd, asc.name, gem.name)
    tags = set(gem.tags) | set(re.findall("[a-z]+", weapon.lower()))
    tags -= {"one", "two", "hand", "of", "and", "duration", "area"}
    defence = _defense_profile_for_gem(gem, asc.name)
    defence_terms = {"life_armour": {"armour", "life"}, "life_evasion": {"evasion", "life"},
                     "es_hybrid": {"energy", "shield"}}.get(defence, set())
    affinity = compute_skill_ascendancy_affinity(gem, asc, cls, gd)
    best = None
    for bundle in bundles:
        if required and required not in bundle.nodes:
            continue
        affinity_hits = tags.intersection(bundle.words)
        roles = bundle.roles
        if not roles and not affinity_hits and not required:
            continue
        priority = (len(roles) + len(affinity_hits) * 1.5
                    + len(defence_terms.intersection(bundle.words))
                    + (hardcore and "defence" in roles) - 0.25 * bundle.points)
        if best and priority <= best[0]:
            continue
        if any(not _asc_granted_skill_weapon_compatible(
                gd, _asc_node_meta_for(gd, n, asc.name), weapon, gem) for n in bundle.nodes):
            continue
        best = (priority, bundle)
    if best:
        return affinity * 0.5 + best[0], best[1]
    if not required:
        return affinity * 0.5, Bundle((), (), frozenset(), frozenset(), 0)


def _row(name, category, roles, rules=(), **footprint):
    brick = MechanismBrick(name, name, category, "package",
                           footprint=ResourceFootprint(**footprint))
    return PackageRow(brick, tuple(roles), rules)


def generate_package_blueprints(game_data, archetypes, *, one_button=False,
                                playstyle="softcore", budget_name="endgame", max_per_skill=4,
                                on_skip=None):
    """Produce deterministic training proposals. Leave gear rolls and paid
    evaluations to the trainer. Reserve an off-affinity option for broad searches.
    """
    gd = game_data
    tier = BUDGET_TIERS[budget_name]
    registry = load_verified_interactions()
    graph = get_synergy_graph(gd)
    families = defaultdict(list)
    bundles = {}
    for cls, asc, gem in archetypes:
        families[gem.name].append((cls, asc, gem))
        if asc.name not in bundles:
            bundles[asc.name] = list(ascendancy_bundles(gd, asc, tier.ascendancy_points))
    result = []
    for name, family in sorted(families.items()):
        gem = family[0][2]
        weapon = _weapon_type_for_skill(gem, gd)
        options = list(_partner_options(gd, gem, weapon, graph, registry, one_button, on_skip))
        hosts = []
        for cls, asc, _ in family:
            host = _host(gd, cls, asc, gem, weapon, bundles[asc.name], playstyle == "hardcore")
            if host:
                hosts.append((host[0], asc.name, cls.name, host[1]))
        if not hosts:
            continue
        hosts.sort(key=lambda h: (-h[0], h[1]))
        if 2 < max_per_skill < len(hosts):
            # Sample a defence-led host independently of offensive affinity.
            idx = max(range(1, len(hosts)), key=lambda j: (
                len(hosts[j][3].roles & {"defence", "sustain"}),
                -hosts[j][3].points, hosts[j][0]))
            hosts[1], hosts[idx] = hosts[idx], hosts[1]
            off = min(hosts[2:], key=lambda h: (h[0], h[1]))
            hosts[max_per_skill - 1] = off
        for i in range(min(max_per_skill, max(len(hosts), len(options)))):
            _, asc_name, cls_name, bundle = hosts[i % len(hosts)]
            # Compare the leading partner on contrasting hosts, then explore
            # alternate partners. A focused single-host run varies immediately.
            index = i - 1 if i and len(hosts) >= 3 and max_per_skill >= 3 else i
            pair, partner, rules = options[index % len(options)]
            defence = _defense_profile_for_gem(gem, asc_name)
            rows = [_row("skill/" + name, "offense", ("primary_damage",), rules,
                         socket_groups=1, enables_mechanics=("main",),
                         requires_mechanics=("weapon", "character", *(("partner",) if partner else ())))]
            providers = [_row("gear/" + defence, "defense", ("defence",),
                              enables_mechanics=("weapon",), weapon_classes=(weapon,) if weapon else ()),
                         _row("asc/" + asc_name, "utility", bundle.roles,
                              required_ascendancy=asc_name, enables_mechanics=("character",))]
            if partner:
                providers.append(_row("partner/" + partner.name, "utility", ("additional_damage",),
                                      socket_groups=1, requires_mechanics=("weapon",),
                                      enables_mechanics=("partner",)))
            buffs = _pick_spirit_gems(gd, gem, max_spirit=100, defense_profile=defence,
                                      playstyle=playstyle, weapon_type=weapon,
                                      max_gem_level=tier.gem_level, one_button=one_button)
            # Prioritise a complementary reservation. Other groups remain free.
            selected = []
            if buffs and not gem.spirit_cost:
                def topics(buff):
                    return _roles(buff.name + " " + (buff.description or ""))
                buff = max(buffs, key=lambda b: len(set(topics(b)) - bundle.roles))
                selected.append(buff)
                rows.append(_row("buff/" + buff.name, "utility", topics(buff) or ("utility",),
                                 spirit_cost=buff.spirit_cost, socket_groups=1))
            # Project the same kit selector used at materialisation. Utility
            # and sustain choices remain advisory so gear, verifier conflicts,
            # mana starvation and one-button restrictions can change them.
            utilities = _pick_utility_skill_groups(
                gd, gem, tier.gem_level, tier.gem_quality, one_button=one_button, combo_pair=pair,
                spirit_gems=selected, max_spirit=100, weapon_type=weapon,
                ascendancy_name=asc_name, allow_auto_combo=False)
            optional = []
            for group in utilities:
                if not group.get("gems"):
                    continue
                lead = group["gems"][0]["name"]
                if lead in (name, partner.name if partner else ""):
                    continue
                info = gd.gems_by_name.get(lead)
                if info is None or info.unlock_level > tier.character_level:
                    continue
                role = _roles(group.get("label", "") + " " + (info.description or ""))
                optional.append(_row("utility/" + lead, "utility", role or ("utility",),
                                     socket_groups=1, spirit_cost=max(0, info.spirit_cost)))
            supports = (candidate_partner_sustain_supports(
                partner, gd, max_level=tier.character_level, limit=3) if partner else [])
            optional.sort(key=lambda r: -len(set(r.roles) - bundle.roles))
            rows = next(resolve_providers(rows, providers, registry=registry, host_ascendancy=asc_name,
                                          max_spirit=100, max_uniques=tier.max_uniques), None)
            if not rows:
                continue
            for opt in optional:
                if check_package((*rows, opt), registry=registry, host_ascendancy=asc_name,
                                 max_spirit=100, max_uniques=tier.max_uniques)[0]:
                    rows = (*rows, opt)
            bp = dict(main_skill=name, class_name=cls_name, ascendancy_name=asc_name,
                      defense_profile=defence, partner_skill=partner.name if partner else "",
                      suggested_sustain_supports=[s.name for s in supports],
                      suggested_utilities=[r.brick.id[8:] for r in rows if r.brick.id.startswith("utility/")],
                      required_ascendancy_node_ids=list(bundle.nodes),
                      required_ascendancy_notables=list(bundle.names),
                      required_ascendancy_notable=bundle.names[0] if bundle.names else "",
                      locked_spirit_gems=[r.brick.id[5:] for r in rows if r.brick.id.startswith("buff/")],
                      package_roles=sorted({role for row in rows for role in row.roles}
                                           | ({"sustain"} if supports else set())),
                      package_rule_ids=list(rules),
                      package_sources=[r.brick.id for r in rows])
            bp["id"] = "pkg_" + sha256(json.dumps(bp, sort_keys=True).encode()).hexdigest()[:20]
            bp["label"] = " + ".join(x for x in (asc_name, name, bp["partner_skill"]) if x)
            result.append(bp)
    return result
