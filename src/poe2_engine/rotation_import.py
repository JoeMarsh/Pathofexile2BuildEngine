"""Reconstruct the selected character from a PoB export for solo rotation tests."""
from __future__ import annotations

from itertools import combinations
from xml.etree import ElementTree as ET

from .guide_progression import _active
from .optimizer import _default_stage_count_for_gem
from .pob_optimizer import _xml_skills_to_payload
from .pob_xml import decode_pob_code, encode_pob_code
from .progression_gear import _attribute_margins, _reallocate


def _quest_config(doc):
    conf = _active(doc.find("Config"), "ConfigSet", "activeConfigSet")
    values = {}
    for field in conf.findall("Input"):
        key = field.get("name", "")
        if not key.startswith("quest"):
            continue
        if "boolean" in field.attrib:
            values[key] = field.get("boolean") == "true"
        elif "number" in field.attrib:
            values[key] = float(field.get("number"))
        else:
            values[key] = field.get("string", "")
    return values


def _enabled(group):
    return group.get("enabled") != "false" and group.find("Gem") is not None and group.find("Gem").get("enabled") != "false"


def _seed(gd, doc, *, enemy_level=82, enemy_is_boss="Pinnacle"):
    build = doc.find("Build")
    tree = doc.findall("Tree/Spec")[int(doc.find("Tree").get("activeSpec", "1")) - 1]
    nodes = list(map(int, filter(None, tree.get("nodes", "").split(","))))
    choices = {}
    attrs = tree.find("Overrides/AttributeOverride")
    if attrs is not None:
        for i, key in enumerate(("strNodes", "dexNodes", "intNodes"), 1):
            choices.update({n: i for n in attrs.get(key, "").split(",") if n and int(n) in nodes})
    for override in tree.findall("Overrides/VariantOverride"):
        key = override.get("nodeId")
        if key and int(key) in nodes:
            choices[key] = int(override.get("effectId"))
    weapon_sets = {}
    for ws in (1, 2, 3):
        elem = tree.find(f"WeaponSet{ws}")
        if elem is not None:
            weapon_sets.update({n: ws for n in elem.get("nodes", "").split(",") if n})
    items = doc.find("Items")
    raws = {item.get("id"): item.text.strip() for item in items.findall("Item") if item.text}
    equipped = _active(items, "ItemSet", "activeItemSet")
    gear = [dict(slot=x.get("name"), raw=raws[x.get("itemId")]) for x in equipped.findall("Slot")
            if x.get("itemId") in raws]
    gear.extend(dict(slot="Jewel " + x.get("nodeId"), raw=raws[x.get("itemId")])
                for x in tree.findall("Sockets/Socket") if x.get("itemId") in raws)
    groups = _active(doc.find("Skills"), "SkillSet", "activeSkillSet").findall("Skill")
    main = groups[int(build.get("mainSocketGroup", "1")) - 1]
    main_source = main.get("source", "")
    if not _enabled(main) or (main_source and not main_source.startswith(("Tree:", "Item:"))):
        raise ValueError("Selected main skill must be an enabled socketed skill")
    default_set = int(equipped.get("weaponSet", "1"))
    active = next((ws for ws in dict.fromkeys((default_set, 1, 2, 3))
                   if main.get(f"set{ws}") != "false"), None)
    if not active:
        raise ValueError("Main skill has no enabled weapon set")
    skills = []
    for group in [main, *(g for g in groups if g is not main)]:
        if not _enabled(group):
            continue
        source = group.get("source", "")
        if source and source != "Default Attack" and not source.startswith(("Item:", "Tree:")):
            continue
        if source and len(group.findall("Gem")) == 1:
            continue  # Unlinked grants are regenerated natively by PoB.
        payload = _xml_skills_to_payload([group], gd)[0]
        gem = gd.find_gem(payload["gems"][0]["name"])
        if gem and "travel" in gem.tags and not payload[f"set{active}"]:
            continue
        if gem and ("totem" in gem.tags or "warcry" in gem.tags):
            payload.update(mainActiveSkill=1, pinMainActiveSkill=True)
        if source == "Default Attack":
            if not group.get("slot"):
                raise ValueError("Linked default attack lacks a weapon slot")
            payload["grantDefault"] = True
        elif source.startswith("Tree:"):
            payload["grantNode"] = int(source.split(":")[1])
        elif source.startswith("Item:"):
            payload["grantSlot"] = group.get("slot")
        if group is main:
            payload.update(label="Main Skill", includeInFullDPS=True)
        skills.append(payload)
    config = dict(_quest_config(doc), enemyIsBoss=enemy_is_boss, enemyLevel=enemy_level,
                  multiplierRage=0, enemyDistance=10)
    primary = gd.find_gem(skills[0]["gems"][0]["name"])
    # Preview counts one stage while the field is empty. Training prices the full charge.
    typed = next((g.get("skillStageCount", "") for g in main.findall("Gem")
                  if g.get("nameSpec") == skills[0]["gems"][0]["name"]), "")
    stages = int(typed) if typed.isdigit() else _default_stage_count_for_gem(primary) if primary else None
    if stages:
        skills[0]["gems"][0]["skillStageCount"] = stages
    from .boss_states import shield_wall_shatter_allowed
    if primary and gd.gem_has_skill_type(primary, "Wall") and any(
        g.get(f"set{active}") and (gem := gd.find_gem(g["gems"][0]["name"]))
        and shield_wall_shatter_allowed(gem.name, gem.tags, source="rotation_import")
        for g in skills[1:]
    ):
        config["conditionShieldWallSlammed"] = True
    from .charge_cycle import may_spend_frenzy, needs_frenzy, takes_one_charge
    from .charge_discovery import bind_worn_pair
    if needs_frenzy(gd, primary) or may_spend_frenzy(gd, primary) or takes_one_charge(primary):
        bind_worn_pair(gd, dict(items=gear, skills=skills), primary)
    return dict(level=int(build.get("level")), classId=int(tree.get("classId")),
                ascendancyId=int(tree.get("ascendClassId")), nodes=nodes,
                attributeChoices=choices, weaponSets=weapon_sets, items=gear, skills=skills,
                mainSocketGroup=1, activeWeaponSet=active, config=config, includeGroupWitness=True,
                includeExports=True)


def _summary(ev):
    if not ev.ok:
        raise ValueError(ev.error)
    stats = ev.stats
    return dict(main=ev.main_skill_name, weaponSet=ev.active_weapon_set, spirit=stats.spirit,
                unreserved=stats.spirit_unreserved, life=stats.life, mana=stats.mana,
                armour=stats.armour, disabled=stats.disabled_item_slots,
                attributes=[stats.str_val, stats.dex_val, stats.int_val],
                required=[stats.req_str, stats.req_dex, stats.req_int],
                hitChance=stats.hit_chance, bloodMagic=stats.blood_magic)


def _reservation_options(gd, spec):
    names = [g["gems"][0]["name"] for g in spec["skills"]]
    choices = [n for n, name in enumerate(names) if n and (gem := gd.find_gem(name))
               and (gem.spirit_cost or "persistent" in gem.tags)
               and "grantSlot" not in spec["skills"][n] and "grantNode" not in spec["skills"][n]]
    for count in range(1, len(choices) + 1):
        for removed in combinations(choices, count):
            trial = dict(spec, skills=[g for n, g in enumerate(spec["skills"]) if n not in removed])
            yield [names[n] for n in removed], trial


def _validate(worker, spec, ev):
    if not ev.ok:
        raise ValueError(ev.error)
    if ev.stats.spirit_unreserved < 0 or ev.stats.disabled_item_slots:
        raise ValueError("Invalid reservations or disabled item slots")
    if ev.active_weapon_set != spec["activeWeaponSet"] or ev.main_skill_name != spec["skills"][0]["gems"][0]["name"]:
        raise ValueError("Imported main skill or weapon set changed")
    changed = {}
    margins = _attribute_margins(ev.stats)
    if min(margins.values()) < 0:
        old = spec["attributeChoices"]
        donors = {k:v for k,v in old.items() if v in (1, 2, 3) and k not in spec["weaponSets"]}
        choices = {**old, **_reallocate(donors, donors, margins)}
        changed = {n: [old[n], val] for n, val in choices.items() if old[n] != val}
        spec = dict(spec, attributeChoices=choices)
        ev = worker.evaluate_spec(spec)
        if (not ev.ok or min(_attribute_margins(ev.stats).values()) < 0 or ev.stats.disabled_item_slots
                or ev.stats.spirit_unreserved < 0):
            raise ValueError("Attribute shortfall remains after reallocating travel nodes")
    doc = ET.fromstring(ev.pob_xml)
    actual = set(map(int, filter(None, doc.find("Tree/Spec").get("nodes", "").split(","))))
    if set(spec["nodes"]) - actual:
        raise ValueError("Passive allocations lost during import")
    actual_choices = {v.get("nodeId"):int(v.get("effectId"))
                      for v in doc.findall("Tree/Spec/Overrides/VariantOverride")}
    for key, effect in spec["attributeChoices"].items():
        if effect not in (1, 2, 3) and actual_choices.get(str(key)) != effect:
            raise ValueError(f"Lost variant {key} during import")
    for mode in (1, 2, 3):
        expected = {k for k, v in spec["weaponSets"].items() if v == mode}
        element = doc.find(f"Tree/Spec/WeaponSet{mode}")
        present = set(filter(None, element.get("nodes","").split(","))) if element is not None else set()
        if expected != present:
            raise ValueError(f"Weapon set {mode} allocations changed during import")
    groups = doc.findall("Skills/SkillSet/Skill")
    if len(groups) < len(spec["skills"]):
        raise ValueError("Imported skill groups were lost")
    for head, entry in zip(groups, spec["skills"]):
        if [g.get("nameSpec") for g in head.findall("Gem")] != [g["name"] for g in entry["gems"]]:
            raise ValueError(f"Imported links changed on {entry['gems'][0]['name']}")
    check = worker.evaluate_xml(ev.pob_xml)
    if _summary(check) != _summary(ev) or abs(check.stats.effective_dps - ev.stats.effective_dps) > 0.1:
        raise ValueError("Native reimport did not reproduce the reconstructed build")
    return dict(spec=spec, evidence=dict(validated=_summary(ev), attributeChanges=changed),
                verifiedCode=encode_pob_code(ev.pob_xml))


def import_rotation(worker, gd, pob_code, *, enemy_level=82, enemy_is_boss="Pinnacle",
                    quest_overrides=None, fewest_removals=False):
    """Rebuild a solo snapshot, retaining original quest flags unless explicitly overridden.

    On overspend, compare legal reservation subsets. Prefer the least unused
    Spirit or, for a sensitivity run, the fewest disabled socket groups.
    """
    doc = ET.fromstring(decode_pob_code(pob_code.strip()))
    spec = _seed(gd, doc, enemy_level=enemy_level, enemy_is_boss=enemy_is_boss)
    ev = worker.evaluate_spec(spec)
    original = _summary(ev)
    if quest_overrides:
        if any(not key.startswith("quest") for key in quest_overrides):
            raise ValueError("Only campaign quest inputs may be overridden")
        spec["config"].update(quest_overrides)
        ev = worker.evaluate_spec(spec)
        if not ev.ok:
            raise ValueError(ev.error)
    removed = []
    if ev.stats.spirit_unreserved < 0:
        best = None
        for off, trial in _reservation_options(gd, spec):
            attempt = worker.evaluate_spec(trial)
            if not attempt.ok or attempt.stats.spirit_unreserved < 0:
                continue
            score = (attempt.stats.spirit_unreserved, len(off))
            if fewest_removals:
                score = score[::-1]
            if not best or score < best[0]:
                best = (score, off, trial, attempt)
        if best is None:
            raise ValueError("Unable to resolve Spirit deficit using socketed reservations")
        _, removed, spec, ev = best
    result = _validate(worker, spec, ev)
    result["evidence"].update(original=original, questOverrides=quest_overrides or {},
                              removed=removed, sourceWeaponSet=int(_active(
                                  doc.find("Items"), "ItemSet", "activeItemSet").get("weaponSet", "1")))
    return result
