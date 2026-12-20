"""Measure conditional PoB2 skill rows through a caller-supplied XML evaluator.

Inputs are single-loadout XML. The callback returns a mapping with the evaluated
skill's name and numeric stats. All edits are made on a private XML tree.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from xml.etree import ElementTree as ET

Stats = Mapping[str, float]
Evaluator = Callable[[str], Mapping[str, Any]]


@dataclass(frozen=True)
class SkillProbe:
    skill: str
    key: str
    stat_set: int = 1
    pack: bool = False


@dataclass(frozen=True)
class ConditionalState:
    active: Stats
    inactive: Stats | None = None
    without_support: Stats | None = None

    def multipliers(self) -> dict[str, float]:
        """Isolate the support when sampled, otherwise compare on versus off."""
        baseline = self.without_support if self.without_support is not None else self.inactive
        if baseline is None:
            raise ValueError("A comparison row is required for multipliers")
        result = {}
        for key in ("Physical", "Cold", "Fire", "Lightning", "Chaos", "CritChance",
                    "CritMultiplier", "Speed", "IgniteDPS", "PoisonDPS",
                    "FreezeBuildupAvg", "HeavyStunBuildupAvg"):
            field = key + "HitAverage" if key in ("Physical", "Cold", "Fire", "Lightning", "Chaos") else key
            before = baseline.get(field, 0)
            after = self.active.get(field, 0)
            if before and after != before:
                result[key] = round(after / before, 7)
        return result


COMET_PROBES = (
    SkillProbe("Living Bomb", "bomb"),
    SkillProbe("Eye of Winter", "eye"),
    SkillProbe("Elemental Storm", "stormFire", 2),
    SkillProbe("Elemental Storm", "stormLightning", 3),
    SkillProbe("Elemental Storm", "stormCold", 4),
    SkillProbe("Arctic Armour", "Arctic Armour"),
    SkillProbe("Comet", "base"),
    SkillProbe("Comet", "infused", 2),
    SkillProbe("Comet", "pack", pack=True),
    SkillProbe("Comet", "packInfused", 2, pack=True),
)


def sample_condition(
    xml: str,
    evaluate: Evaluator,
    probes: Sequence[SkillProbe],
    condition: str,
    *,
    support: str | None = None,
    include_inactive: bool = True,
) -> dict[str, ConditionalState]:
    """Measure a boolean condition with curses and unrelated overrides disabled.

    With a support, repeat the active sample with only that link disabled.
    This avoids crediting unrelated modifiers that share the same condition.
    """
    root = ET.fromstring(xml)
    main = root.find("Build")
    skill_set = root.find(".//SkillSet")
    config = root.find(".//ConfigSet")
    if main is None or skill_set is None or config is None:
        raise ValueError("Expected a PoB2 Build, SkillSet and ConfigSet")
    groups = {}
    links = []
    for index, group in enumerate(skill_set.findall("Skill"), 1):
        gems = group.findall("Gem")
        if not gems or group.get("enabled") == "false":
            continue
        name = gems[0].get("nameSpec")
        if name in ("Elemental Weakness", "Blasphemy", "Sniper's Mark"):
            group.set("enabled", "false")
            continue
        groups[name] = (index, gems[0])
        if support:
            links.extend(g for g in gems[1:] if g.get("nameSpec") == support and g.get("enabled") != "false")
    if support and not links:
        return {}
    for item in config.findall("Input"):
        if item.get("name") != "conditionHaveEnergyShield":
            config.remove(item)

    def read(skill: str) -> Stats:
        row = evaluate(ET.tostring(root, encoding="unicode"))
        if row["name"] != skill:
            raise ValueError(f"Expected {skill}, evaluated {row['name']}")
        return row["stats"]

    samples = {}
    for probe in probes:
        if probe.skill not in groups:
            continue
        index, gem = groups[probe.skill]
        main.set("mainSocketGroup", str(index))
        for tag in ("StatSetIndex", "StatSetCalcsIndex"):
            child = gem.find(tag)
            if child is None:
                child = ET.SubElement(gem, tag, grantedEffect=gem.attrib["skillId"])
            child.set("index", str(probe.stat_set))
        pack = []
        if probe.pack:
            pack.append(ET.SubElement(config, "Input", name="enemyIsBoss", string="None"))
            for element in ("Cold", "Fire", "Lightning", "Chaos"):
                pack.append(ET.SubElement(config, "Input", name=f"enemy{element}Resist", number="0"))
        flag = ET.SubElement(config, "Input", name=condition, boolean="true")
        active = read(probe.skill)
        without = None
        if links:
            for link in links:
                link.set("enabled", "false")
            without = read(probe.skill)
            for link in links:
                link.set("enabled", "true")
        config.remove(flag)
        inactive = read(probe.skill) if include_inactive else None
        samples[probe.key] = ConditionalState(active, inactive, without)
        for item in pack:
            config.remove(item)
    return samples


def sample_ice_bite(xml: str, evaluate: Evaluator, *, include_inactive: bool = False,
                    probes: Sequence[SkillProbe] = COMET_PROBES) -> dict[str, ConditionalState]:
    return sample_condition(xml, evaluate, probes, "conditionFrozenEnemyRecently",
                            support="Ice Bite II", include_inactive=include_inactive)


def sample_unbound(xml: str, evaluate: Evaluator, *, include_inactive: bool = False,
                   probes: Sequence[SkillProbe] = COMET_PROBES + (
                       SkillProbe("Moment of Vulnerability", "Moment of Vulnerability"),
                   )) -> dict[str, ConditionalState]:
    return sample_condition(xml, evaluate, probes, "Unbound", include_inactive=include_inactive)
