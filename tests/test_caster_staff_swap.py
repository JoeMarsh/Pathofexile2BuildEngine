"""Tests for Component 3A: Staff/Wand caster layouts, element-safe Staff bases, payoff weapon-base hook, and tune_search Wand<->Staff swap."""
from __future__ import annotations

import sys
from copy import deepcopy
from types import ModuleType, SimpleNamespace as NS

import pytest

from poe2_engine import gear, trainer, tune_search
from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
from poe2_engine.discovery_trace import caster_layout
from poe2_engine.pob_runtime import BuildStats
from poe2_engine.rare_affix_optimizer import _bases, _parse_rare_item_sections
from poe2_engine.rare_legality import is_legal


def _no_spell_tags(base_rec: dict) -> set[str]:
    return {
        str(t).lower()
        for t in (base_rec.get("tags") or ())
        if str(t).lower().startswith("no_") and str(t).lower().endswith("_spell_mods")
    }


def test_caster_layout_stratifies_unrestricted_spells_and_excludes_warstaves(game_data):
    gd = game_data
    for skill in ("Comet", "Spark", "Essence Drain", "Arc"):
        gem = gd.find_gem(skill)
        assert [caster_layout(gd, gem, s) for s in range(4)] == [
            (None, None),
            ("Staff", None),
            ("Wand", "Shield"),
            ("Wand", "Sceptre"),
        ]

    # Negative control: if bases_by_type["Staff"] has ONLY Warstaves (Quarterstaves), Staff layout must NOT be returned.
    warstaves_only = [b for b in gd.bases_by_type["Staff"] if b.get("subType") == "Warstaff"]
    assert warstaves_only
    gd_warstaff_only = NS(
        bases_by_type={
            **gd.bases_by_type,
            "Staff": warstaves_only,
        }
    )
    assert caster_layout(gd_warstaff_only, gd.find_gem("Comet"), 1) == (None, None)

    # Negative control: attack / weapon-restricted / meta / trap skills never get caster layout stratification.
    for non_caster in ("Lightning Arrow", "Shrapnel Trap", "Cast on Elemental Ailment"):
        g = gd.find_gem(non_caster)
        if g is not None:
            assert all(caster_layout(gd, g, s) == (None, None) for s in range(4))


@pytest.mark.parametrize(
    "skill,expected_elem",
    [
        ("Comet", "cold"),
        ("Spark", "lightning"),
        ("Essence Drain", "chaos"),
        ("Flameblast", "fire"),
        ("Exsanguinate", "physical"),
    ],
)
@pytest.mark.parametrize(
    "tier_name,char_level",
    [
        ("campaign_early", 20),
        ("starter", 78),
        ("mid", 84),
        ("endgame", 95),
    ],
)
def test_staff_synthesis_omits_weapon2_excludes_warstaff_and_respects_element_tags(
    game_data, skill, expected_elem, tier_name, char_level
):
    gd = game_data
    gem = gd.find_gem(skill)
    gp = gear.synthesize_gear_plan(
        gd,
        gem,
        tier_name=tier_name,
        char_level=char_level,
        ascendancy_name="Stormweaver",
        weapon_type_override="Staff",
    )
    assert gp.weapon_type == "Staff"
    slots = {it["slot"] for it in gp.items}
    assert "Weapon 1" in slots
    assert "Weapon 2" not in slots
    assert "Weapon 2 Swap" not in slots

    w1_raw = next(it["raw"] for it in gp.items if it["slot"] == "Weapon 1")
    parsed = _parse_rare_item_sections(w1_raw)
    assert parsed is not None
    header, mods = parsed
    base_name = header[2]
    base_rec = _bases(gd)[base_name]
    assert base_rec.get("subType") != "Warstaff"
    assert "quarterstaff" not in base_name.lower()
    # Must NEVER pick a base with no_<elem>_spell_mods blocking the skill's element!
    no_tags = _no_spell_tags(base_rec)
    assert f"no_{expected_elem}_spell_mods" not in no_tags

    # Full 2H Staff spell prefixes/suffixes present
    mod_blob = "\n".join(mods).lower()
    assert ("more spell damage" in mod_blob) or ("increased spell damage" in mod_blob)
    assert "to level of all" in mod_blob
    assert "increased cast speed" in mod_blob
    if tier_name in ("starter", "mid", "endgame"):
        assert is_legal(base_rec, mods), f"{skill} {tier_name} {base_name} illegal mods: {mods}"


def test_optimize_weapon_base_pob_uses_payoff_ctx_joint_scoring(game_data, monkeypatch):
    gd = game_data
    gem = gd.find_gem("Spark")
    gp = gear.synthesize_gear_plan(
        gd, gem, tier_name="endgame", char_level=95, ascendancy_name="Stormweaver", weapon_type_override="Wand"
    )
    w1_raw = next(it["raw"] for it in gp.items if it["slot"] == "Weapon 1")
    cur_base = w1_raw.splitlines()[2].strip()
    alt_bases = [
        b["name"]
        for b in sorted(gd.bases_by_type["Wand"], key=lambda x: int(x.get("reqLevel", 1)), reverse=True)
        if b["name"] != cur_base and not _no_spell_tags(b) and not gear._is_excluded_special_base(b)
    ]
    assert len(alt_bases) >= 2
    solo_winner, joint_winner = alt_bases[0], alt_bases[1]

    def _base_of(spec):
        raw = next(it["raw"] for it in spec["items"] if it["slot"] == "Weapon 1")
        return raw.splitlines()[2].strip()

    # Fake worker: solo_winner has higher solo DPS (1500 vs 1200), but joint_winner gets massive payoff boost (5000).
    fake_worker = NS(
        score_items=lambda cands: {
            "ok": True,
            "baseline": {"dps": 1000.0},
            "scores": {
                c["id"]: {
                    "dps": 1500.0 if c["id"] == solo_winner else (1200.0 if c["id"] == joint_winner else 900.0),
                    "reqDeficit": 0.0,
                    "spiritUnreserved": 10.0,
                }
                for c in cands
            },
        },
        evaluate_spec=lambda spec: NS(
            ok=True,
            base_name=_base_of(spec),
            stats=BuildStats.from_dict({
                "effectiveDPS": 1500.0 if _base_of(spec) == solo_winner else (1200.0 if _base_of(spec) == joint_winner else 1000.0),
                "speed": 2.0,
                "manaCost": 10.0,
                "mana": 1000.0,
                "manaUnreserved": 1000.0,
                "manaRegen": 200.0,
            }),
            group_witnesses=[],
        ),
    )

    # Without payoff_ctx (or kind="none"): solo DPS winner is picked.
    solo_gp, solo_changed = gear.optimize_weapon_base_pob(fake_worker, gd, gp, char_level=95, payoff_ctx=NS(kind="none"))
    assert solo_changed
    assert next(it["raw"] for it in solo_gp.items if it["slot"] == "Weapon 1").splitlines()[2].strip() == solo_winner

    # With active payoff_ctx: lazily imports driver_payoff.apply_joint_stats_to_eval and picks joint_winner!
    called = []
    fake_mod = ModuleType("poe2_engine.driver_payoff")

    def _fake_apply(gd_in, main_gem_in, ev_in, ctx_in):
        called.append(ev_in.base_name)
        boost = 4.0 if ev_in.base_name == joint_winner else 1.0
        return NS(
            ok=True,
            stats=BuildStats.from_dict({
                "effectiveDPS": ev_in.stats.effective_dps * boost,
                "speed": 2.0,
                "manaCost": 10.0,
                "mana": 1000.0,
                "manaUnreserved": 1000.0,
                "manaRegen": 200.0,
            }),
        )

    fake_mod.apply_joint_stats_to_eval = _fake_apply
    monkeypatch.setitem(sys.modules, "poe2_engine.driver_payoff", fake_mod)

    base_spec = {"items": deepcopy(gp.items)}
    ctx = NS(kind="energy_meta", driver_gem=gem, needs_group_witness=True)
    joint_gp, joint_changed = gear.optimize_weapon_base_pob(
        fake_worker, gd, gp, char_level=95, payoff_ctx=ctx, base_spec=base_spec
    )
    assert joint_changed
    assert joint_winner in called
    assert next(it["raw"] for it in joint_gp.items if it["slot"] == "Weapon 1").splitlines()[2].strip() == joint_winner
    assert joint_gp.rare_tier == gp.rare_tier


def _make_live_spell_spec_and_entry(gd, *, skill_name: str, weapon_type: str):
    cls = next(c for c in gd.classes.values() if c.name == "Sorceress")
    asc = gd.find_ascendancy(cls, "Stormweaver")
    gem = gd.find_gem(skill_name)
    tier = BUDGET_TIERS["endgame"]
    gp = gear.synthesize_gear_plan(
        gd,
        gem,
        tier_name=tier.rare_tier,
        char_level=tier.character_level,
        ascendancy_name=asc.name,
        weapon_type_override=weapon_type,
    )
    spec = dict(
        classId=cls.id,
        ascendancyId=asc.id,
        level=tier.character_level,
        nodes=[cls.start_node_id],
        attributeChoices={},
        weaponSets={},
        items=deepcopy(gp.items),
        jewelTemplate=gp.jewel_raw,
        activeWeaponSet=1,
        mainSocketGroup=1,
        skills=[
            dict(
                label=gem.name,
                enabled=True,
                includeInFullDPS=True,
                set1=True,
                set2=True,
                gems=[dict(id=gem.id, name=gem.name, level=tier.gem_level, quality=tier.gem_quality)],
            )
        ],
        config=dict(HONEST_BOSS_CONFIG),
    )
    custom_rares = {it["slot"]: it["raw"] for it in gp.items if it["slot"] in ("Weapon 1", "Weapon 2")}
    entry = trainer.ArchiveEntry.from_dict(
        dict(
            archetype_key=f"{asc.name}::{gem.name}",
            behavior_cell="boss_fast|map_mid|tank_mid",
            class_id=cls.id,
            class_name=cls.name,
            ascendancy_id=asc.id,
            ascendancy_name=asc.name,
            main_skill=gem.name,
            supports=[],
            spirit_gems=[],
            main_nodes=[cls.start_node_id],
            ascendancy_nodes=[],
            attribute_choices={},
            budget_tier="endgame",
            rare_tier=tier.rare_tier,
            estimated_divines=gp.estimated_divines,
            weapon_family=weapon_type if weapon_type == "Staff" else "",
            custom_rare_items=custom_rares,
            pob_score=50.0,
            sim_combined=50.0,
            sim_bosser=50.0,
            sim_mapper=50.0,
            sim_tank=50.0,
            effective_dps=100000.0,
            total_ehp=20000.0,
            pinnacle_ttk=30.0,
            pinnacle_kill_rate=0.9,
            maps_per_hour=20.0,
            map_survival_rate=0.9,
            fitness=50.0,
            verified=True,
        )
    )
    entry.priced_spec = trainer.pack_priced_spec(entry, spec)
    b = NS(gem=gem, asc=asc, tier=tier, gear=gp, spec=spec)
    return b, entry, spec


def test_tune_search_wand_to_staff_and_staff_to_wand_live_pob2(game_data, pob_worker):
    gd = game_data
    # 1. Live Wand+Focus -> Staff swap on Stormweaver Comet
    b_wand, entry_wand, spec_wand = _make_live_spell_spec_and_entry(gd, skill_name="Comet", weapon_type="Wand")
    assert any(it["slot"] == "Weapon 2" for it in spec_wand["items"])

    edits_to_staff = tune_search._weapon_layout_edits(pob_worker, gd, b_wand, spec_wand)
    assert len(edits_to_staff) == 1
    label, staff_spec = edits_to_staff[0]
    assert label == "Wand > Staff"
    staff_slots = {it["slot"] for it in staff_spec["items"]}
    assert "Weapon 1" in staff_slots
    assert "Weapon 2" not in staff_slots
    assert "Weapon 2 Swap" not in staff_slots

    ev_staff = pob_worker.evaluate_spec(dict(staff_spec, includeExports=False))
    assert ev_staff.ok, ev_staff.error
    assert ev_staff.stats.effective_dps > 0

    updated_staff = tune_search._entry_with(gd, entry_wand, staff_spec, "Stormweaver", 0.0, spec_wand)
    assert updated_staff.weapon_family == "Staff"
    assert "Weapon 1" in updated_staff.custom_rare_items
    assert "Weapon 2" not in updated_staff.custom_rare_items
    assert "Weapon 2 Swap" not in updated_staff.custom_rare_items
    assert trainer.saved_priced_spec(updated_staff) is not None

    # 2. Live Staff -> Wand+Focus swap on Stormweaver Comet
    b_staff, entry_staff, spec_staff = _make_live_spell_spec_and_entry(gd, skill_name="Comet", weapon_type="Staff")
    assert all(it["slot"] != "Weapon 2" for it in spec_staff["items"])

    edits_to_wand = tune_search._weapon_layout_edits(pob_worker, gd, b_staff, spec_staff)
    assert len(edits_to_wand) == 1
    label_w, wand_spec = edits_to_wand[0]
    assert label_w == "Staff > Wand"
    wand_slots = {it["slot"] for it in wand_spec["items"]}
    assert "Weapon 1" in wand_slots and "Weapon 2" in wand_slots

    ev_wand = pob_worker.evaluate_spec(dict(wand_spec, includeExports=False))
    assert ev_wand.ok, ev_wand.error
    assert ev_wand.stats.effective_dps > 0

    updated_wand = tune_search._entry_with(gd, entry_staff, wand_spec, "Stormweaver", 0.0, spec_staff)
    assert updated_wand.weapon_family == "Wand"
    assert "Weapon 1" in updated_wand.custom_rare_items
    assert "Weapon 2" in updated_wand.custom_rare_items
    assert trainer.saved_priced_spec(updated_wand) is not None


def test_weapon_layout_edits_rebalances_resistance_dip_and_respects_locks(game_data, pob_worker):
    gd = game_data
    b_wand, _, spec_wand = _make_live_spell_spec_and_entry(gd, skill_name="Arc", weapon_type="Wand")

    # Give Weapon 2 (Focus) Fire Resistance and make all other armour/rings have surplus Cold Resistance so dropping
    # Focus causes Fire Res to dip below 75% while Cold Res has spare lines to donate!
    patched_items = []
    for it in spec_wand["items"]:
        raw = it["raw"]
        if it["slot"] == "Weapon 2":
            raw = raw + "\n+42% to Fire Resistance"
        elif it["slot"] in ("Body Armour", "Helmet", "Boots", "Gloves", "Ring 1", "Ring 2"):
            raw = raw.replace("to Fire Resistance", "to Cold Resistance")
        patched_items.append(dict(it, raw=raw))
    spec_res = dict(spec_wand, items=patched_items)

    # Confirm dropping Weapon 2 alone would dip Fire Res below 75%
    no_w2 = dict(spec_res, items=[it for it in patched_items if it["slot"] not in ("Weapon 2", "Weapon 2 Swap")])
    ev_dip = pob_worker.evaluate_spec(dict(no_w2, includeExports=False))
    assert ev_dip.ok and ev_dip.stats.fire_res < 75.0

    edits = tune_search._weapon_layout_edits(pob_worker, gd, b_wand, spec_res)
    assert len(edits) == 1
    ev_after = pob_worker.evaluate_spec(dict(edits[0][1], includeExports=False))
    assert ev_after.ok and ev_after.stats.fire_res > ev_dip.stats.fire_res

    # Negative control 1: unique in Weapon 1 or Weapon 2 disables Wand<->Staff swap.
    u_w1 = dict(spec_wand, items=[dict(it, raw="Rarity: UNIQUE\nLifesprig\nAttuned Wand") if it["slot"] == "Weapon 1" else it for it in spec_wand["items"]])
    assert tune_search._weapon_layout_edits(pob_worker, gd, b_wand, u_w1) == []
    u_w2 = dict(spec_wand, items=[dict(it, raw="Rarity: UNIQUE\nRathpith Globe\nTawny Focus") if it["slot"] == "Weapon 2" else it for it in spec_wand["items"]])
    assert tune_search._weapon_layout_edits(pob_worker, gd, b_wand, u_w2) == []

    # Negative control 2: weapon-restricted / non-spell skill returns [].
    b_bow = NS(gem=gd.find_gem("Lightning Arrow"), asc=b_wand.asc, tier=b_wand.tier, gear=b_wand.gear)
    assert tune_search._weapon_layout_edits(pob_worker, gd, b_bow, spec_wand) == []

    # Distinct Weapon 1 Swap is preserved untouched across the swap.
    distinct_swap = "Rarity: RARE\nDistinct Swap\nDueling Wand\nImplicits: 0\n+2 to Level of all Spell Skills"
    spec_swap = dict(
        spec_wand,
        items=[dict(it, raw=distinct_swap) if it["slot"] == "Weapon 1 Swap" else it for it in spec_wand["items"]],
    )
    swapped_spec = tune_search._weapon_layout_edits(pob_worker, gd, b_wand, spec_swap)[0][1]
    assert next(it["raw"] for it in swapped_spec["items"] if it["slot"] == "Weapon 1 Swap") == distinct_swap
