"""Explain observed interactions separately from measured blueprint comparisons."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Any

from poe2_engine.herald_chains import explain_herald
from poe2_engine.pob_xml import decode_pob_code


def apply_variant_mechanics(
    variant: dict[str, Any],
    base_gear: list[dict[str, Any]],
    main_skill: str,
    partner: str,
    mechanic: str,
) -> None:
    """Keep the sockets, but don't recommend a boss setup the variant can't deliver."""
    evidence = variant.get("mechanicEvidence")
    if not evidence:
        return
    combos = explain_mechanics(variant, variant.get("gearSlots", base_gear), main_skill)
    if combos:
        variant["mechanicCombos"] = combos
    variant.pop("mechanicEvidence")
    groups = variant.get("skillGroups", [])[1:]
    suppressed_marks = set(evidence.get("suppressedMarks") or ())
    for group in groups:
        g_names = {g["n"] for g in (group.get("gems") or ()) if g.get("n")}
        if g_names & suppressed_marks:
            group["bossSetup"] = False
    if mechanic not in ("freeze", "shock", "ignite"):
        return
    partner_groups = [g for g in groups if g.get("gems") and g["gems"][0]["n"] == partner]
    allowed = evidence.get(mechanic) and bool(partner_groups)
    if mechanic == "freeze" and evidence.get("consumesFreeze"):
        allowed = allowed and evidence.get("freezeSource") == partner
    variant["comboPartner"] = partner if allowed else ""
    variant["comboMechanic"] = mechanic if allowed else ""
    if not allowed:
        for group in partner_groups:
            if group.get("role") == "combo":
                group.update(role="utility", label=partner, bossSetup=False)
    if mechanic == "freeze" and not evidence.get("freeze"):
        for group in groups:
            if any(g.get("n") == "Freezing Mark" for g in (group.get("gems") or ())):
                group["bossSetup"] = False


def explain_mechanics(
    variant: dict[str, Any],
    gear: list[dict[str, Any]],
    main_skill: str,
) -> list[dict[str, Any]]:
    """Match equipped modifiers to the final variant's PoB outputs. Never infer a DPS lift."""
    evidence = variant.get("mechanicEvidence") or {}
    if not evidence or not variant.get("pobCode"):
        return []
    disabled = set(evidence.get("disabledSlots") or ())
    items = {
        item["name"]: " ".join(item.get("mods") or ()).lower()
        for item in gear
        if item.get("name") and item.get("slot") not in disabled and item.get("rarity", "").upper() == "UNIQUE"
    }
    links = [[g["n"] for g in group["gems"]] for group in variant.get("skillGroups", []) if group.get("gems")]
    if not links or main_skill not in links[0]:
        return []
    combos = []
    ignite = evidence.get("igniteDps", 0)
    if (
        "cold damage from hits contributes to flammability" in items.get("The Three Dragons", "")
        and evidence.get("coldCanIgnite") and evidence.get("coldDps", 0) > 0 and ignite > 0
    ):
        pieces = [main_skill, "The Three Dragons"]
        if "Cold Attunement" in links[0]:
            pieces.append("Cold Attunement")
        if "as extra cold damage" in items.get("Hyrri's Ire", ""):
            pieces.append("Hyrri's Ire")
        note = "Cold hits no longer build Freeze or Chill. Lightning hits build Freeze instead."
        if "Freezing Mark" in evidence.get("suppressedMarks", ()):
            note += f" At {evidence['freezeRate']:.2f}% Freeze buildup/s, the boss calculation excludes Freezing Mark’s extra cold damage."
        if not evidence.get("freeze") and evidence.get("consumesFreeze"):
            note += f" {main_skill} gets no Freeze payoff."
        if not evidence.get("shock") and any("Freezing Mark" in g and "Charged Mark" in g for g in links):
            note += " Freezing Mark needs a Freeze to trigger Charged Mark, so sustained Shock is excluded."
        combos.append({
            "label": "Cold hits → Ignite",
            "pieces": pieces,
            "summary": f"The Three Dragons lets the cold portion of {main_skill} build Flammability and scale Ignite. The hit still deals cold damage.",
            "metric": f"{ignite:,} Ignite DPS",
            "note": note,
        })
    if "ignite you inflict deals chaos damage" in items.get("Blackflame", "") and ignite > 0:
        combos.append({
            "label": "Ignite → Chaos damage",
            "pieces": [main_skill, "Blackflame"],
            "summary": "Blackflame makes Ignite deal chaos damage. It increases Ignite magnitude but shortens its duration, so keep reapplying it.",
            "metric": f"{ignite:,} Ignite DPS",
        })
    if "all damage from hits contributes to poison magnitude" in items.get("Plaguefinger", ""):
        # PoisonDPS is the actual DoT component, unlike WithPoisonDPS which includes hits.
        xml = ET.fromstring(decode_pob_code(variant["pobCode"]))
        poison_stat = xml.find("./Build/PlayerStat[@stat='PoisonDPS']")
        poison = round(float(poison_stat.get("value", 0))) if poison_stat is not None else 0
        if poison > 0:
            combos.append({
                "label": "Hit damage → Poison",
                "pieces": [main_skill, "Plaguefinger"],
                "summary": f"Plaguefinger gives {main_skill} a chance to Poison and lets all hit damage contribute to Poison magnitude.",
                "metric": f"{poison:,} Poison DPS",
                "note": "The gloves prevent you from inflicting elemental ailments.",
            })
    source = evidence.get("freezeSource")
    if (
        evidence.get("freeze") and evidence.get("consumesFreeze") and source and source != main_skill
        and any(g[0] == source for g in links[1:])
    ):
        pieces = [source, main_skill]
        detail = ""
        if evidence.get("lightningCanFreeze") and "The Three Dragons" in items:
            pieces.append("The Three Dragons")
            detail = " The Three Dragons moves Freeze buildup from cold hits to lightning hits."
        combos.append({
            "label": "Freeze → Payoff",
            "pieces": pieces,
            "summary": f"Use {source} to freeze the boss, then use {main_skill} to consume Freeze. The DPS estimate includes setup time." + detail,
            "metric": f"{evidence['freezeRate']:.1f}% Freeze buildup/s",
        })
    if evidence.get("shock") and evidence.get("bossMark"):
        combos.append(evidence["bossMark"])
    mapping = explain_herald(evidence.get("heraldProbe") or {}, bool(evidence.get("shock")), "The Three Dragons" in items)
    if mapping:
        combos.append(mapping)
    return combos
