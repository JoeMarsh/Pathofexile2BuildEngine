"""Construct an early weapon pivot for comparison against a guide checkpoint."""
from __future__ import annotations

from copy import deepcopy

from .campaign_boss_benchmark import (
    EARNED_QUEST_PASSIVE_POINTS_BY_ACT, EXPECTED_ACT_AREA_LEVELS, MAX_ASCENDANCY_POINTS_BY_ACT,
    _gear_tier_for_char_level, _support_slots_for_char_level, build_act_encounter_player_config,
)
from .gear import synthesize_gear_plan
from .leveling import _bfs_connected_prefix, _slice_ascendancy_by_points
from .progression_skills import _available, _clean, _fits, _name, _role, _skill_group, _weapon_types


def unlock_probe(gd, current, destination, *, one_button=False):
    """Create equal-level control and candidate seeds for prepare_checkpoints.

    At the target gem's unlock, credit only completed acts' passive points and
    trials. The level-matched boss is a probe, not the next act boss. Return
    None if the original skill or the proposed pair cannot yet be played.
    """
    src = current["spec"]
    active = gd.find_gem(_name(src["skills"][0]))
    target = gd.find_gem(_name(destination["spec"]["skills"][0]))
    if not active or not target or target.from_item or target.is_support:
        return None
    level = int(target.unlock_level)
    if not 1 <= level <= EXPECTED_ACT_AREA_LEVELS[-1] or level < active.unlock_level:
        return None
    act = next(i for i, end in enumerate(EXPECTED_ACT_AREA_LEVELS, 1) if end >= level)
    tier = _gear_tier_for_char_level(level)
    budget = level - 1 + EARNED_QUEST_PASSIVE_POINTS_BY_ACT.get(act - 1, 0)
    asc_points = MAX_ASCENDANCY_POINTS_BY_ACT.get(act - 1, 0)
    asc, main = [], []
    for node in map(int, src["nodes"]):
        (asc if gd.nodes[node].get("ascendancyName") else main).append(node)
    root = gd.classes[src["classId"]].start_node_id
    prefix = main[:budget]
    if len(_bfs_connected_prefix(gd.main_graph, root, prefix, budget)) < len(prefix):
        prefix = _bfs_connected_prefix(gd.main_graph, root, main, budget)
    allocated = _slice_ascendancy_by_points(gd, asc, asc_points)
    nodes = prefix + allocated
    choices = {str(n): v for n, v in src.get("attributeChoices", {}).items() if int(n) in nodes}
    config = build_act_encounter_player_config(act, level)
    config.update(enemyLevel=level, enemyDistance=10, conditionMoving=True)
    gear = synthesize_gear_plan(gd, active, tier_name=tier, char_level=level, max_divines=0)
    group = _clean(gd, deepcopy(src["skills"][0]), level, _support_slots_for_char_level(level))
    spec = dict(level=level, classId=src["classId"], ascendancyId=src.get("ascendancyId", 0),
                nodes=nodes, attributeChoices=choices, config=config, items=gear.items,
                skills=[group], mainSocketGroup=1, activeWeaponSet=1, includeExports=True,
                includeGroupWitness=True, offenseProfile=src.get("offenseProfile", ""), one_button=one_button)
    if not _available(gd, active, _weapon_types(gd, spec), level):
        return None
    stage = dict(level=level, stage=act, label=f"Level {level} unlock probe", gearTier=tier,
                 skill=active.name, ascPoints=sum(not gd.nodes[n].get("isMultipleChoiceOption") for n in allocated),
                 nodes=list(nodes),
                 supports=[s["name"] for s in group["gems"][1:]])
    control = dict(spec=spec, stage=stage)
    candidate = earlier_switch(gd, control, destination, one_button=one_button)
    return dict(control=control, candidate=candidate) if candidate else None


def earlier_switch(gd, current, destination, *, one_button=False):
    """Return a trial seed for prepare_checkpoints, or None if the pair isn't available.

    Only the weapons, main and partner links change here. The checkpoint's
    own passive budget, non-weapon gear and available reservations still apply.
    """
    trial = deepcopy(current)
    spec, stage = trial["spec"], trial["stage"]
    future = destination["spec"]
    level = int(spec["level"])
    target = gd.gems_by_name.get(_name(future["skills"][0]))
    if not target or target.name == _name(spec["skills"][0]) or target.unlock_level > level:
        return None
    weapons = _weapon_types(gd, future)
    main_lines = next((i["raw"].splitlines()[1:3] for i in future["items"] if i["slot"] == "Weapon 1"), ())
    main_type = next((b["type"] for b in gd.bases if b["name"] in main_lines), None)
    asc = next((a.name for a in gd.classes[spec["classId"]].ascendancies
                if a.id == spec.get("ascendancyId")), "")
    gear = synthesize_gear_plan(
        gd, target, tier_name=stage["gearTier"], char_level=level, max_divines=0,
        ascendancy_name=asc, weapon_type_override=main_type,
        offense_profile_override=future.get("offenseProfile") or None,
    )
    spec["items"] = ([i for i in gear.items if i["slot"].startswith("Weapon ")]
                     + [i for i in spec["items"] if not i["slot"].startswith("Weapon ")])
    equipped = _weapon_types(gd, spec)
    if equipped != weapons or not _available(gd, target, equipped, level):
        return None

    slots = _support_slots_for_char_level(level)
    selected = []
    for group in future["skills"]:
        if not group.get("gems") or not group["gems"][0].get("enabled", True):
            continue
        gem = gd.gems_by_name.get(_name(group))
        if not gem or not group.get("enabled", True):
            continue
        role = _role(group, gem)
        if role != "main" and (one_button or role != "combo"):
            continue
        if not _available(gd, gem, equipped, level):
            return None
        links = []
        for entry in group["gems"][1:]:
            support = gd.gems_by_name.get(entry["name"])
            if (entry.get("enabled", True) and support and not support.is_lineage and len(links) < slots
                    and _fits(gd, gem, support, links, level)):
                links.append(support)
        selected.append(_skill_group(gem, level, group.get("label") or gem.name, links))
    if not selected or _name(selected[0]) != target.name:
        return None
    for group in spec["skills"][1:]:
        gem = gd.gems_by_name.get(_name(group))
        if gem and _role(group, gem) == "spirit" and _available(gd, gem, equipped, level):
            selected.append(group)
    spec.update(skills=selected, mainSocketGroup=1)
    stage.update(skill=target.name, supports=[g["name"] for g in selected[0]["gems"][1:]],
                 uncutTier=target.tier, unlockLabel=f"Uncut Lv {target.tier}")
    return trial
