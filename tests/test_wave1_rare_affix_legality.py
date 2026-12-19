"""Regression tests for Wave 1 generic rare-affix legality fixes (ModItem.lua / ModVeiled.lua)."""
import json
from pathlib import Path

from poe2_engine.affix_witness import audit_generated_rare_items, explain_explicit
from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.gear import synthesize_gear_plan


def _bases():
    data = json.loads((CACHE_DIR / "bases.json").read_text(encoding="utf-8"))
    return {b["name"]: b for b in data["bases"]}


def test_flagged_illegal_rolls_rejected_by_affix_witness():
    bases = _bases()
    # Shield LocalBlockChance4_..7 have weightVal={0,0}; legal max is 30%
    assert explain_explicit(["78% increased Block chance"], bases["Blacksteel Crest Shield"]["tags"]) is None
    assert explain_explicit(["30% increased Block chance"], bases["Blacksteel Crest Shield"]["tags"]) is not None
    # Focus Cast Speed max is 27% (IncreasedCastSpeed7 is wand-only)
    assert explain_explicit(["29% increased Cast Speed"], bases["Tasalian Focus"]["tags"]) is None
    assert explain_explicit(["27% increased Cast Speed"], bases["Tasalian Focus"]["tags"]) is not None
    # Ring Cast Speed max is 20% (CastSpeedJewellery6 is amulet-only)
    assert explain_explicit(["22% increased Cast Speed"], bases["Prismatic Ring"]["tags"]) is None
    assert explain_explicit(["20% increased Cast Speed"], bases["Prismatic Ring"]["tags"]) is not None
    # Gloves Intelligence9 (+34..36) is helmet-only; legal max is +33
    assert explain_explicit(["+35 to Intelligence"], bases["Sirenscale Gloves"]["tags"]) is None
    assert explain_explicit(["+33 to Intelligence"], bases["Sirenscale Gloves"]["tags"]) is not None
    # Strength9 (+34..36) is belt-only; legal max on str gloves/helmet is +33
    assert explain_explicit(["+35 to Strength"], bases["Sirenscale Gloves"]["tags"]) is None
    assert explain_explicit(["+33 to Strength"], bases["Titan Mitts"]["tags"]) is not None
    assert explain_explicit(["+35 to Strength"], bases["Titan Mitts"]["tags"]) is None
    assert explain_explicit(["+35 to Strength"], bases["Ornate Belt"]["tags"]) is not None
    # Boots EnergyShieldRechargeRate5/6 have boots weight=0; legal max is 19%
    assert explain_explicit(["26% increased Energy Shield Recharge Rate"], bases["Sekhema Sandals"]["tags"]) is None
    assert explain_explicit(["19% increased Energy Shield Recharge Rate"], bases["Sekhema Sandals"]["tags"]) is not None
    # Focus +1 Minion Skills is LEGAL via Desecrated ModVeiled.lua (Amanamu)
    assert explain_explicit(["+1 to Level of all Minion Skills"], bases["Tasalian Focus"]["tags"], include_veiled=False) is None
    assert explain_explicit(["+1 to Level of all Minion Skills"], bases["Tasalian Focus"]["tags"], include_veiled=True) is not None


def test_synthesized_endgame_rares_respect_wave1_mod_caps():
    gd = load_game_data(auto_extract=False)
    bases = _bases()
    econ = EconomySnapshot(league="audit", fetched_at=0.0, source="test")
    cases = [
        ("Ravenous Swarm", "Infernalist", "ci_es", "minion", "Sceptre", False, False, False),
        ("Essence Drain", "Lich", "ci_es", "chaos_dot", "Wand", False, False, False),
        ("Comet", "Stormweaver", "es_hybrid", "hit_crit", "Wand", False, False, False),
        ("Comet", "Stormweaver", "ci_es", "hit_crit", "Wand", False, False, False),
        ("Eviscerate", "Master at Arms", "life_armour", "bleed", "Two Hand Sword", False, True, False),
        ("Eviscerate", "Master at Arms", "life_armour", "hit_crit", "Two Hand Sword", False, True, False),
    ]
    for skill, asc, def_prof, off_prof, wep, dw, gb_shield, empty_oh in cases:
        gem = gd.find_gem(skill)
        assert gem is not None, skill
        plan = synthesize_gear_plan(
            gd, gem, tier_name="endgame", char_level=95, economy=econ, max_divines=1e9,
            ascendancy_name=asc, defense_profile_override=def_prof,
            offense_profile_override=off_prof, weapon_type_override=wep,
            dual_wield=dw, giants_blood_shield=gb_shield, empty_offhand=empty_oh,
        )
        records = audit_generated_rare_items(
            {"items": plan.items}, bases, include_veiled=True
        )
        for rec in records:
            slot = rec["slot"]
            for line in rec["lines"]:
                if slot == "Shield" and "increased Block chance" in line:
                    assert int(line.split("%")[0]) <= 30, (skill, slot, line)
                if slot == "Weapon 2" and "Focus" in rec["base"] and "increased Cast Speed" in line:
                    assert int(line.split("%")[0]) <= 27, (skill, slot, line)
                if slot in ("Ring 1", "Ring 2") and "increased Cast Speed" in line:
                    assert int(line.split("%")[0]) <= 20, (skill, slot, line)
                if slot == "Gloves" and "to Intelligence" in line:
                    assert int(line.split()[0].lstrip("+")) <= 33, (skill, slot, line)
                if slot in ("Gloves", "Helmet") and "to Strength" in line:
                    assert int(line.split()[0].lstrip("+")) <= 33, (skill, slot, line)
                if slot == "Boots" and "increased Energy Shield Recharge Rate" in line:
                    assert int(line.split("%")[0]) <= 19, (skill, slot, line)
