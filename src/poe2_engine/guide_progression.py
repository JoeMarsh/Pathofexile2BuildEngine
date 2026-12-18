"""Rebuild a playstyle's published leveling plan from its actual PoB checkpoints."""
from __future__ import annotations

from copy import deepcopy
from xml.etree import ElementTree as ET

from .pob_optimizer import _xml_skills_to_payload
from .pob_xml import decode_pob_code


def _active(parent, tag, field):
    key = parent.get(field, "1")
    return next(e for e in parent.findall(tag) if e.get("id") == key)


def import_checkpoint(stage, *, offense_profile="", one_button=False):
    """Use the equipped set, recipe and allocated overrides from a saved guide.

    Reject foreign layouts that cannot be represented losslessly by the engine's
    stage generator. Innate attacks come from the weapon on re-evaluation.
    """
    xml = ET.fromstring(decode_pob_code(stage["pobCode"]))
    specs = xml.findall("Tree/Spec")
    tree = specs[int(xml.find("Tree").get("activeSpec", "1")) - 1]
    nodes = set(map(int, filter(None, tree.get("nodes", "").split(","))))
    intended = list(map(int, stage["nodes"]))
    if not set(intended) <= nodes:
        raise ValueError("Saved route allocates passives missing from the PoB")
    choices = {}
    attrs = tree.find("Overrides/AttributeOverride")
    if attrs is not None:
        for i, key in enumerate(("strNodes", "dexNodes", "intNodes"), 1):
            choices.update({n: i for n in attrs.get(key, "").split(",") if n and int(n) in intended})
    items = xml.find("Items")
    raws = {item.get("id"): item.text.strip() for item in items.findall("Item") if item.text}
    equipped = _active(items, "ItemSet", "activeItemSet")
    gear = [{"slot": x.get("name"), "raw": raws[x.get("itemId")]} for x in equipped.findall("Slot")
            if x.get("itemId") in raws]
    gems = _active(xml.find("Skills"), "SkillSet", "activeSkillSet")
    groups = _xml_skills_to_payload([g for g in gems.findall("Skill") if not g.get("source")])
    if not groups or groups[0]["gems"][0]["name"] != stage["skill"]:
        raise ValueError("The first socket group does not match the guide's main skill")
    config = _active(xml.find("Config"), "ConfigSet", "activeConfigSet")
    cfg = {}
    for value in config.findall("Input"):
        if value.get("boolean") is not None:
            v = value.get("boolean") == "true"
        elif value.get("number") is not None:
            v = float(value.get("number"))
        else:
            v = value.get("string")
        cfg[value.get("name")] = v
    result = dict(level=stage["level"], classId=int(tree.get("classId")), ascendancyId=int(tree.get("ascendClassId")),
                  nodes=intended, attributeChoices=choices, items=gear, skills=groups, mainSocketGroup=1,
                  activeWeaponSet=1, config=cfg, includeGroupWitness=True, includeExports=True,
                  offenseProfile=offense_profile, one_button=one_button)
    split = {}
    for k in (1, 2):
        weapon_set = tree.find(f"WeaponSet{k}")
        allocation = (weapon_set.get("nodes", "").split(",") if weapon_set is not None
                      else stage.get(f"ws{k}", []))
        split.update({str(n): k for n in allocation if n and int(n) in intended})
    if split:
        result["weaponSets"] = split
    runes = {r.get("slotName"): r.get("runeName") for r in equipped.findall("RuneSlot")
             if r.get("slotName") and r.get("runeName")}
    if runes:
        result["characterRunes"] = runes
    jewels = {raws[x.get("itemId")] for x in tree.findall("Sockets/Socket") if x.get("itemId") in raws}
    if len(jewels) > 1:
        raise ValueError("This checkpoint needs multiple jewel templates")
    if jewels:
        result["jewelTemplate"] = jewels.pop()
    return result


def import_route(export, meta, mode):
    route = export.get("routes", {}).get(mode, export)
    stages = deepcopy(route["levelingStages"])
    if stages[-1]["pobCode"] != export["variants"][mode]["pobCode"]:
        raise ValueError("Endgame variant has no matching published route")
    return [dict(stage=dict(stage, futureNodes=stages[-1]["nodes"]),
                 spec=import_checkpoint(stage, offense_profile=meta["offenseProfile"],
                                        one_button=meta["oneButton"])) for stage in stages]


def prepare_checkpoints(worker, gd, rows, *, hardcore=False, one_button=False):
    """Repair each checkpoint against its own weapons, tree, skill kit and costs."""
    from .progression_gear import fit_stage_attributes, prepare_stage_gear
    from .progression_skills import select_stage_skills
    previous = None
    target = gd.find_gem(rows[-1]["stage"]["skill"])
    for idx, row in enumerate(rows):
        opts = dict(previous=previous, target=target, one_button=one_button, hardcore=hardcore)
        stage = dict(row["stage"], futureNodes=rows[min(idx+1, len(rows)-1)]["spec"]["nodes"],
                     futureChoices=[r["spec"]["attributeChoices"] for r in rows[idx+1:]])
        gear = prepare_stage_gear(worker, gd, row["spec"], stage, **opts)
        chosen = select_stage_skills(worker, gd, gear["spec"], gear["stage"], **opts)
        result = fit_stage_attributes(worker, gd, chosen["spec"], chosen["stage"], **opts)
        result["gear"] = gear["evidence"]
        result["selection"] = chosen["evidence"]
        if not result["evidence"]["valid"]:
            raise ValueError(f"Unplayable checkpoint at level {stage['level']}: {result['evidence']}")
        yield result
        previous = result

def refit_route(worker, gd, selected, *, hardcore=False, one_button=False):
    """Price the selected links on the legal tree carried from the previous milestone."""
    from .progression_gear import fit_stage_attributes
    from .progression_skills import _name, _role
    from .rotation_payments import replay_rotation
    previous = None
    for chosen in selected:
        stage, spec = deepcopy(chosen["stage"]), deepcopy(chosen["spec"])
        stage.pop("futureNodes", None)
        groups = []
        for g in spec["skills"]:
            gem = gd.gems_by_name[_name(g)]
            main, *links = g["gems"]
            groups.append(dict(name=gem.name, level=main["level"], quality=main.get("quality", 0),
                               role=_role(g, gem), unlockLevel=gem.unlock_level,
                               supports=[s["name"] for s in links if s.get("enabled", True)]))
        before = previous["stage"]["skill"] if previous else None
        stage.update(skillGroups=groups, supports=groups[0]["supports"],
                     pivotedFrom=before if before != groups[0]["name"] else None,
                     spiritGems=[g["name"] for g in groups if g["role"]=="spirit"])
        row = fit_stage_attributes(worker, gd, spec, stage, previous=previous, one_button=one_button, hardcore=hardcore)
        if not row["evidence"]["valid"]:
            raise ValueError(f"Illegal final links at {stage['level']}: {row['evidence']}")
        row.update(gear=chosen["gear"], selection=chosen["selection"], tests=chosen.get("tests", []))
        if chosen.get("rotation"):
            rotation = replay_rotation(worker, gd, row["spec"], trials=128)
            row["rotation"] = rotation
            row["spec"]["config"]["multiplierRage"] = int(rotation["mean_rage"])
        yield row
        previous = row
