"""Rebuild missing campaign inputs from the published guide and real later PoBs."""
from __future__ import annotations

from copy import deepcopy
from itertools import combinations, product

from .campaign_boss_benchmark import (
    EARNED_QUEST_PASSIVE_POINTS_BY_ACT, MAX_ASCENDANCY_POINTS_BY_ACT,
    _support_slots_for_char_level, build_act_encounter_player_config,
)
from .gear import cap_charms_to_belt, synthesize_gear_plan
from .guide_affixes import normalize_guide_affixes
from .guide_progression import import_checkpoint
from .leveling import _slice_ascendancy_by_points
from .progression_gear import _base_name, _campaign_rare
from .progression_skills import _available, _conditional_clear, _fits, _legal, _name, _skill_group, _weapon_types
from .progression_switch import unlock_probe


def without_manual_curses(gd, rows):
    """Keep automatic curse setups intact and omit hand-cast curse groups."""
    trial = deepcopy(rows)
    for row in trial:
        spec = row["spec"]
        kept = []
        for i, group in enumerate(spec["skills"]):
            gem = gd.find_gem(group["gems"][0]["name"])
            if i and gem and "curse" in gem.tags and not {"trigger", "persistent"} & set(gem.tags):
                continue
            kept.append(group)
        if len(kept) != len(spec["skills"]):
            spec["skills"] = kept
            spec["config"].pop("conditionEnemyCursed", None)
            spec["config"].pop("conditionCursedEnemyRecently", None)
    return trial


def unlock_pair(gd, starter, destination):
    """Compare the pre-switch attack on the same gear as the new main when possible."""
    current = deepcopy(destination)
    start = starter["spec"]["skills"][0]
    gem = gd.find_gem(start["gems"][0]["name"])
    level = gd.find_gem(destination["spec"]["skills"][0]["gems"][0]["name"]).unlock_level
    supports = [gd.find_gem(s["name"]) for s in start["gems"][1:]]
    current["spec"]["skills"] = [_skill_group(gem, level, "Main Skill", supports)]
    pair = unlock_probe(gd, current, destination, one_button=current["spec"].get("one_button", False))
    if pair:
        candidate = pair["candidate"]["spec"]
        if _available(gd, gem, _weapon_types(gd, candidate), level):
            pair["control"]["spec"]["items"] = deepcopy(candidate["items"])
    return pair


def _link_subsets(gd, group, level):
    """Keep distinct local support families, with no imported endgame-only links."""
    gem = gd.find_gem(_name(group))
    available = []
    for entry in group["gems"][1:]:
        support = gd.find_gem(entry["name"])
        if (entry.get("enabled", True) and support and not support.is_lineage
                and _fits(gd, gem, support, available, level)):
            available.append(support)
    count = min(len(available), _support_slots_for_char_level(level))
    return [_skill_group(gem, level, group["label"], links) for links in combinations(available, count)]


def compare_unlock_links(worker, gd, prepared, destination, *, trials=16):
    """Replay the prepared pair against its next checkpoint's available support subsets.

    The build's own early links remain a candidate. The same prepared gear and
    passives are used throughout, so costly combinations can lose on funding.
    """
    from .rotation_payments import replay_rotation

    spec = prepared["spec"]
    level = spec["level"]
    original = replay_rotation(worker, gd, spec, trials=trials)
    if not original:
        raise ValueError("A paid linked rotation is required")
    names = (_name(spec["skills"][0]), original["partner"])
    indices = [next(i for i, g in enumerate(spec["skills"]) if _name(g) == n) for n in names]
    future = {_name(g): g for g in destination["spec"]["skills"]}
    choices = [_link_subsets(gd, future.get(_name(spec["skills"][i]), spec["skills"][i]), level)
               for i in indices]
    results = [dict(spec=spec, rotation=original)]
    for groups in product(*choices):
        trial = deepcopy(spec)
        for i, group in zip(indices, groups):
            trial["skills"][i] = group
        if trial["skills"] == spec["skills"]:
            continue
        ev = worker.evaluate_spec(trial)
        if not _legal(ev) or ev.stats.disabled_item_slots or ev.main_skill_name != names[0]:
            continue
        metrics = replay_rotation(worker, gd, trial, trials=trials)
        if metrics and metrics["partner"] == names[1]:
            results.append(dict(spec=trial, rotation=metrics))
    return sorted(results, key=lambda x: -x["rotation"]["dps"])


def starter_seed(gd, current, destination):
    """Offer the first direct area attack available with the destination weapon pair."""
    spec, stage = current["spec"], current["stage"]
    target = destination["spec"]
    weapons = _weapon_types(gd, target)
    if weapons == _weapon_types(gd, spec):
        return None
    bases = {b["name"]: b["type"] for b in gd.bases}
    weapon = next((bases.get(_base_name(i["raw"])) for i in target["items"] if i["slot"] == "Weapon 1"), None)
    level = spec["level"]
    active = [g for g in gd.active_gems if _available(gd, g, weapons, level)
              and weapon in g.weapon_types and {"attack", "area"} <= set(g.tags)
              and not {"trigger", "sustained", "travel", "channelling", "totem",
                       "persistent", "payoff", "conditional"} & set(g.tags) and not _conditional_clear(g)]
    for gem in sorted(active, key=lambda g: (g.unlock_level, g.name)):
        gear = synthesize_gear_plan(gd, gem, tier_name=stage["gearTier"], char_level=level,
                                    weapon_type_override=weapon, max_divines=0)
        row = deepcopy(current)
        trial = row["spec"]
        trial["items"] = ([i for i in gear.items if i["slot"].startswith("Weapon ")]
                          + [i for i in spec["items"] if not i["slot"].startswith("Weapon ")])
        if _weapon_types(gd, trial) != weapons:
            continue
        links = []
        for g in spec["skills"][0]["gems"][1:]:
            support = gd.find_gem(g["name"])
            if support and _fits(gd, gem, support, links, level):
                links.append(support)
        trial["skills"] = [_skill_group(gem, level, "Main Skill", links)]
        row["stage"].update(skill=gem.name, supports=[g.name for g in links], uncutTier=gem.tier,
                            unlockLabel=f"Uncut Lv {gem.tier}")
        return row
    return None


def _campaign_groups(gd, stage, equipped):
    level = stage["level"]
    slots = _support_slots_for_char_level(level)
    groups = []
    for data in stage["skillGroups"]:
        role = data["role"]
        if role == "innate" or data.get("innate"):
            continue
        gem = gd.find_gem(data["name"])
        if not gem or not _available(gd, gem, equipped, level):
            if role == "main":
                raise ValueError(f"No legal {data['name']} at level {level} with {sorted(equipped)}")
            continue
        links = []
        for name in data.get("supports", ()):
            sup = gd.find_gem(name)
            if sup and not sup.is_lineage and len(links) < slots and _fits(gd, gem, sup, links, level):
                links.append(sup)
        label = "Main Skill" if role == "main" else f"{role.title()} ({gem.name})"
        groups.append(_skill_group(gem, level, label, links))
    if not groups or groups[0]["label"] != "Main Skill":
        raise ValueError("The campaign stage must identify its main skill")
    return groups


def _stage_nodes(gd, stage, meta, following):
    act = stage["stage"]
    main = [n for n in stage["nodes"] if not gd.nodes[n].get("ascendancyName")]
    asc = [n for n in stage["nodes"] if gd.nodes[n].get("ascendancyName")]
    budget = stage["level"] - 1 + EARNED_QUEST_PASSIVE_POINTS_BY_ACT[act]
    points = min(stage["ascPoints"], MAX_ASCENDANCY_POINTS_BY_ACT[act])
    # Finish an available ascendancy notable before taking another small
    # passive when both paths converge at the next published checkpoint.
    prefix = _slice_ascendancy_by_points(gd, meta["ascNodes"], points)
    if (prefix and set(prefix) <= set(following["nodes"])
            and sum(bool(gd.nodes[n].get("isNotable")) for n in prefix)
                > sum(bool(gd.nodes[n].get("isNotable")) for n in asc)):
        asc = prefix
    return main[:budget] + _slice_ascendancy_by_points(gd, asc, points)


def _campaign_spec(gd, stage, meta, destination, following):
    level, tier = stage["level"], stage["gearTier"]
    nodes = _stage_nodes(gd, stage, meta, following)
    gem = gd.find_gem(stage["skill"])
    target = gem.name == meta["mainSkill"]
    bases = {b["name"]: b for b in gd.bases if not b.get("hidden")}
    weapon = next((bases.get(g["base"], {}).get("type") for g in stage["gearSlots"]
                   if g["slot"] == "Weapon 1"), None)
    gear = synthesize_gear_plan(
        gd, gem, tier_name=tier, char_level=level, max_divines=0,
        ascendancy_name=meta["ascendancy"], defense_profile_override=meta.get("defenseProfile") or None,
        offense_profile_override=meta.get("offenseProfile") if target else None,
        weapon_type_override=weapon, excluded_notables={gd.nodes[n]["name"] for n in nodes
                                                       if gd.nodes[n].get("isNotable")},
    )
    rings = 2 + sum("+1 Ring Slot" in gd.nodes[n].get("stats", ()) for n in nodes)
    items = []
    for item in cap_charms_to_belt(gear.items):
        if item["slot"].startswith("Ring ") and int(item["slot"].split()[-1]) > rings:
            continue
        base = bases.get(_base_name(item["raw"]))
        if base and base["reqLevel"] > level:
            raise ValueError(f"{base['name']} exceeds level {level}")
        if base and tier == "starter" and item["raw"].startswith("Rarity: RARE\nEngine "):
            item["raw"] = _campaign_rare(item["raw"], base, level, 5)
        items.append(item)
    choices = {str(n): destination["attributeChoices"].get(str(n), 1) for n in nodes
               if gd.nodes[n].get("isAttribute")}
    config = build_act_encounter_player_config(stage["stage"], level)
    config.update(enemyLevel=level, enemyDistance=10, conditionMoving=True)
    spec = dict(classId=destination["classId"], ascendancyId=destination["ascendancyId"],
                level=level, nodes=nodes, attributeChoices=choices, items=items, config=config,
                includeGroupWitness=True, includeExports=True, activeWeaponSet=1, mainSocketGroup=1,
                offenseProfile=meta.get("offenseProfile", ""), one_button=meta.get("oneButton", False))
    spec["skills"] = _campaign_groups(gd, stage, _weapon_types(gd, spec))
    return spec


def seed_route(gd, export, meta, mode="softcore"):
    """Return prepare_checkpoints inputs. Preserve every supplied native checkpoint."""
    stages = deepcopy(export.get("routes", {}).get(mode, export)["levelingStages"])
    if stages[-1].get("pobCode") != export["variants"][mode]["pobCode"]:
        raise ValueError("The guide does not end at the selected variant")
    existing = {s["stage"]: import_checkpoint(s, offense_profile=meta["offenseProfile"],
                                             one_button=meta["oneButton"])
                for s in stages if s.get("pobCode")}
    rows = []
    for index, stage in enumerate(stages):
        spec = existing.get(stage["stage"])
        if spec is None:
            spec = _campaign_spec(gd, stage, meta, existing[stages[-1]["stage"]], stages[index + 1])
            stage["nodes"] = list(spec["nodes"])
        rows.append(dict(spec=spec, stage=stage))
    return rows


def direct_route(gd, export, meta, mode="softcore"):
    """Trial a continuous weapon family and no manual curse upkeep."""
    rows = without_manual_curses(gd, seed_route(gd, export, meta, mode))
    for i, row in enumerate(rows):
        if row["stage"].get("pobCode"):
            continue
        if row["stage"]["skill"] == meta["mainSkill"]:
            break
        later = next((r for r in rows[i + 1:] if r["stage"]["skill"] == meta["mainSkill"]), None)
        if later:
            rows[i] = starter_seed(gd, row, later) or row
    for row in rows:
        row["spec"], row["gearChanges"] = normalize_guide_affixes(gd, row["spec"])
    return rows
