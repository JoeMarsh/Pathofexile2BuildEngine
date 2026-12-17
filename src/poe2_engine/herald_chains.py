"""Read-only mapping probes. Kill-triggered Herald effects never feed the boss config."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Any

from poe2_engine.data_extractor import GameData
from poe2_engine.pob_runtime import EvaluationResult, PoBWorker
from poe2_engine.pob_xml import decode_pob_code
from poe2_engine.verifier import (
    ACTIVATION_BUFF_MARKS,
    _charged_mark_source,
    _probabilistic_uptime,
    boss_witnesses,
    compute_freeze_duty_cycle,
)


HERALD = "Herald of Thunder"


def _neutral_xml(root: ET.Element, target: str) -> str:
    config = root.find("./Config/ConfigSet")
    config.clear()
    config.set("id", "1")
    ET.SubElement(config, "Input", name="enemyIsBoss", string=target)
    ET.SubElement(config, "Input", name="enemyLevel", number="82")
    return ET.tostring(root, encoding="unicode")


def probe_boss_mark(worker: PoBWorker, gd: GameData, code: str) -> dict[str, Any]:
    """Reproduce the linked activation on a lone target independently of the Herald."""
    root = ET.fromstring(decode_pob_code(code))
    skills = root.findall("./Skills/SkillSet/Skill")
    main_idx = int(root.find("Build").get("mainSocketGroup", "1"))
    main = gd.gems_by_name.get(skills[main_idx - 1][0].get("nameSpec"))
    if not main:
        return {}
    links = []
    for skill in skills:
        gems = skill.findall("Gem")
        if not gems or skill.get("enabled") == "false" or gems[0].get("enabled") == "false":
            continue
        names = [g.get("nameSpec") for g in gems if g.get("enabled") != "false"]
        if "Charged Mark" not in names[1:]:
            continue
        mark = gd.gems_by_name.get(names[0])
        if not mark or not all(n in gd.gems_by_name and gd.can_support_gem(mark, gd.gems_by_name[n]) for n in names[1:]):
            continue
        if mark.name in ACTIVATION_BUFF_MARKS:
            gems[0].set("enableGlobal1", "false")
        links.append({"label": skill.get("label", ""), "gems": [{"name": n} for n in names]})
    if not links:
        return {}
    result = EvaluationResult.from_raw(worker.inspect_xml(_neutral_xml(root, "Pinnacle")))
    if not result.ok:
        raise RuntimeError(f"Charged Mark probe failed for {main.name}: {result.error}")
    st = result.stats
    hits = boss_witnesses(result.group_witnesses, False)
    supports = [g.get("nameSpec") for g in skills[main_idx - 1].findall("Gem")[1:] if g.get("enabled") != "false"]
    freeze = compute_freeze_duty_cycle(main, supports, st, hits, game_data=gd)
    mark = _charged_mark_source(links, st, hits, freeze, False)
    if not mark or st.cannot_shock:
        return {}
    if mark == "Sniper's Mark":
        trigger = f"Critically hit the marked target with {main.name} ({st.crit_chance:.1f}% crit at {st.speed:.2f} uses/s)."
    elif mark == "Freezing Mark":
        trigger = f"Freeze the marked target with {freeze.primer_skill_name} ({freeze.primer_buildup_rate_pct_per_sec:.1f}% buildup/s)."
    elif mark == "Voltaic Mark":
        trigger = "Electrocute the marked target."
    else:
        trigger = "Immobilise the marked target."
    return {
        "label": f"{mark} → Shocked Ground",
        "pieces": [mark, "Charged Mark"],
        "metric": "6s Shocked Ground",
        "steps": [f"Apply {mark}. {trigger}", "Charged Mark creates Shocked Ground at the target. Keep the boss inside it."],
        "note": "Reapply the Mark after consumption. Moving off the ground can interrupt Shock. No kill is required.",
    }


def probe_herald(worker: PoBWorker, gd: GameData, code: str, one_button: bool) -> dict[str, Any]:
    """Measure an unprimed attack, then the Bolt stat set separately on a non-boss."""
    from poe2_engine.pob_optimizer import _set_main_gem_stat_set_index

    root = ET.fromstring(decode_pob_code(code))
    skills = root.findall("./Skills/SkillSet/Skill")
    active = root.find("./Items").get("weaponSet", "1")
    groups = {}
    for idx, skill in enumerate(skills, 1):
        swap_mark = (not one_button and active == "1" and skill.get("set2") == "true"
                     and skill.get("label", "").startswith("Mark ("))
        if skill.get("enabled") == "false" or (skill.get("set" + active) == "false" and not swap_mark):
            continue
        gems = skill.findall("Gem")
        if not gems or gems[0].get("enabled") == "false":
            continue
        groups[idx] = [g.get("nameSpec", "") for g in gems if g.get("enabled") != "false"]
    herald_idx = next((idx for idx, gems in groups.items() if gems[0] == HERALD), None)
    main_idx = int(root.find("Build").get("mainSocketGroup", "1"))
    if not herald_idx or main_idx not in groups or skills[herald_idx - 1].get("includeInFullDPS") == "true":
        return {}
    main = gd.gems_by_name.get(groups[main_idx][0])
    if not main or not gd.gem_has_skill_type(main, "Attack") or not gd.gem_has_skill_type(main, "Hit"):
        return {}
    if set(main.tags) & {"herald", "trap", "totem", "minion", "meta"}:
        return {}
    for idx in (herald_idx, main_idx):
        active_gem = gd.gems_by_name[groups[idx][0]]
        for name in groups[idx][1:]:
            support = gd.gems_by_name.get(name)
            if not support or not gd.can_support_gem(active_gem, support):
                return {}
    mark = ""
    charged = gd.gems_by_name.get("Charged Mark")
    if not one_button and charged:
        for idx, gems in groups.items():
            candidate = gd.gems_by_name.get(gems[0])
            if (candidate and "Charged Mark" in gems[1:]
                    and all(n in gd.gems_by_name and gd.can_support_gem(candidate, gd.gems_by_name[n]) for n in gems[1:])
                    and not skills[idx - 1].get("label", "").lower().startswith(("clear", "set-2 clear"))):
                mark = candidate.name
                if mark in ACTIVATION_BUFF_MARKS:
                    skills[idx - 1][0].set("enableGlobal1", "false")
                break

    def inspect(xml: str) -> EvaluationResult:
        result = EvaluationResult.from_raw(worker.inspect_xml(xml))
        if not result.ok:
            raise RuntimeError(f"Herald mapping probe failed for {main.name}: {result.error}")
        return result

    mapping = inspect(_neutral_xml(root, "None"))
    st = mapping.stats
    flags = st.skill_flags
    if (st.spirit_unreserved < 0 or st.average_damage <= 0 or st.hit_chance <= 0 or st.speed <= 0
            or not flags.get("attack") or any(flags.get(k) for k in ("minion", "totem", "trap", "mine"))
            or not any(g.index == herald_idx and g.is_herald for g in mapping.group_witnesses)):
        return {}
    active_groups = [g for g in boss_witnesses(mapping.group_witnesses, one_button)
                     if g.index in groups and not g.is_minion and not g.is_meta and g.average_damage > 0]
    if not any(g.gem_name == mark and g.is_mark and "Charged Mark" in g.gems for g in mapping.group_witnesses):
        mark = ""
    if not active_groups:
        return {}
    boss = inspect(_neutral_xml(root, "Pinnacle"))
    root.find("Build").set("mainSocketGroup", str(herald_idx))
    bolt = inspect(_set_main_gem_stat_set_index(_neutral_xml(root, "None"), herald_idx, 2))
    if bolt.main_skill_name != HERALD or bolt.stats.average_damage <= 0 or not bolt.stats.cannot_shock:
        return {}
    direct = max(active_groups, key=lambda g: g.shock_chance)
    prime = max(active_groups, key=lambda g: g.freeze_buildup_avg)
    electro = max(active_groups, key=lambda g: g.electrocute_buildup_avg)
    boss_hits = boss_witnesses(boss.group_witnesses, one_button)
    direct_boss = max(boss_hits, key=lambda g: _probabilistic_uptime(g.shock_chance, g.speed, 8), default=None)
    return {
        "attack": main.name, "mark": mark, "crit": st.crit_chance,
        "direct": direct.gem_name, "shock": direct.shock_chance,
        "freezer": prime.gem_name, "freeze": prime.freeze_buildup_avg,
        "electrocuter": electro.gem_name, "electrocute": electro.electrocute_buildup_avg,
        "bossDirect": direct_boss.gem_name if direct_boss else "",
        "bossShock": direct_boss.shock_chance if direct_boss else 0,
        "bossRate": direct_boss.speed if direct_boss else 0,
        "boltFreeze": bolt.stats.freeze_buildup_avg,
        "lightningCanFreeze": bolt.stats.lightning_can_freeze,
    }


def explain_herald(probe: dict[str, Any], boss_shocked: bool, has_mask: bool) -> dict[str, Any] | None:
    """Follow actual trigger order. A Bolt cannot bootstrap its own first kill."""
    if not probe:
        return None
    mark, attack = probe["mark"], probe["attack"]
    activation = ""
    pieces = []
    if mark == "Sniper's Mark" and probe["crit"] > 0:
        activation = f"Critically hit the marked target with {attack} ({probe['crit']:.1f}% crit)."
    elif mark == "Freezing Mark" and probe["freeze"] >= 100:
        activation = f"Freeze the marked target with {probe['freezer']} ({probe['freeze']:.1f}% buildup per hit)."
        pieces.append(probe["freezer"])
    elif mark == "Voltaic Mark" and probe["electrocute"] >= 100:
        activation = f"Electrocute the marked target with {probe['electrocuter']} ({probe['electrocute']:.1f}% buildup per hit)."
        pieces.append(probe["electrocuter"])
    # Avoid assuming multiple hits land on the same living map target.
    steps = []
    direct = probe["shock"] > 0
    if activation:
        pieces.extend([mark, "Charged Mark"])
        steps.extend([f"Apply {mark}. {activation}", "Charged Mark creates Shocked Ground for 6s. Keep an enemy on it."])
    elif not direct:
        return None
    else:
        pieces.append(probe["direct"])
        steps.append(f"Shock a surviving enemy with {probe['direct']} ({probe['shock']:.2f}% chance per hit).")
    steps.extend([f"Kill a Shocked enemy with a non-Herald attack hit such as {attack}. Damage over time kills do not count.",
                  "Land subsequent attack hits to release Herald of Thunder bolts. The bolts cannot Shock."])
    notes = []
    if activation and direct:
        notes.append(f"{probe['direct']} can also Shock directly ({probe['shock']:.2f}% per hit).")
    if mark == "Freezing Mark" and has_mask and probe["lightningCanFreeze"]:
        # A separate starter was found above. Check the Bolt, not the buff or main attack.
        if probe["boltFreeze"] >= 100:
            pieces.extend(["The Three Dragons", mark, "Charged Mark"])
            steps.append("Hit a new marked enemy with a bolt to Freeze it and trigger Charged Mark again.")
        notes.append(f"With The Three Dragons, a bolt builds {probe['boltFreeze']:.2f}% Freeze per hit.")
        if probe["boltFreeze"] < 100:
            notes.append("A single bolt cannot start a fresh Freeze cycle.")
    if mark and not activation and not (mark == "Freezing Mark" and has_mask and probe["boltFreeze"] >= 100):
        notes.append(f"{mark} activation is unproven here. This route starts with direct Shock.")
    if boss_shocked and _probabilistic_uptime(probe["bossShock"], probe["bossRate"], 8) >= 0.70:
        notes.append(f"On a lone boss, {probe['bossDirect']} has {probe['bossShock']:.2f}% direct Shock chance per hit.")
    elif not boss_shocked:
        notes.append("Sustained boss Shock is excluded.")
    notes.append("Without adds there is no qualifying kill, so bolts add no sustained boss DPS.")
    return {
        "scope": "mapping",
        "label": "Charged Mark → Herald of Thunder" if activation else "Shock → Herald of Thunder",
        "pieces": list(dict.fromkeys([*pieces, attack, HERALD])),
        "steps": steps,
        "metric": "Requires a kill",
        "note": " ".join(notes),
    }
