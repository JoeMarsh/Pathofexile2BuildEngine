from __future__ import annotations

import copy
import xml.etree.ElementTree as ET

import pytest

from poe2_engine.config import CACHE_DIR, HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.gear import synthesize_gear_plan
from poe2_engine.optimizer import _build_spec_dict, _pick_utility_skill_groups
from poe2_engine.pob_optimizer import (
    _auto_select_primary_dps_group,
    _is_spirit_minion_gem,
    _parse_xml_tree_and_skills,
    _solve_xml_minion_count,
    optimize_pob_xml,
)
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, PoBWorker
from poe2_engine.site_exporter import _build_leveling_roadmap
from poe2_engine.trainer import ArchiveEntry
from poe2_engine.tree_optimizer import choose_ascendancy_nodes


def _gd():
    return load_game_data(CACHE_DIR, auto_extract=False)


# ---------------------------------------------------------------------------
# Fix 1 — Support gem cannot become a self-supporting utility group
# ---------------------------------------------------------------------------

def test_fix1_support_gem_cannot_support_itself_or_be_treated_as_active():
    gd = _gd()
    deathmarch = gd.support_gems_by_name.get("Deathmarch") or gd.gems_by_name.get("Deathmarch")
    assert deathmarch is not None and deathmarch.is_support

    assert gd.can_support_gem(deathmarch, deathmarch) is False
    crazed = gd.support_gems_by_name.get("Crazed Minions")
    if crazed is not None:
        assert gd.can_support_gem(deathmarch, crazed) is False
    assert gd.get_compatible_supports(deathmarch, limit=10) == []

    # Active minion gem cannot support itself with a same-named support either (synthetic guard)
    sniper = gd.active_gems_by_name["Skeletal Sniper"]
    same_name_sup = copy.copy(deathmarch)
    same_name_sup.name = sniper.name
    assert gd.can_support_gem(sniper, same_name_sup) is False


def test_fix1_leveling_roadmap_skips_support_only_utility_group():
    gd = _gd()
    witch = gd.find_class("Witch")
    asc = gd.find_ascendancy(witch, "Infernalist")
    sniper = gd.active_gems_by_name["Skeletal Sniper"]
    asc_nodes = choose_ascendancy_nodes(gd, asc, max_points=8, keywords=[("minion", 5.0)])
    entry = ArchiveEntry(
        archetype_key="Witch/Infernalist/Skeletal Sniper",
        behavior_cell="test",
        class_id=witch.id,
        class_name=witch.name,
        ascendancy_id=asc.id,
        ascendancy_name=asc.name,
        main_skill=sniper.name,
        supports=["Minion Mastery", "Crazed Minions"],
        spirit_gems=[],
        main_nodes=[],
        ascendancy_nodes=asc_nodes,
        attribute_choices={},
        budget_tier="endgame",
        estimated_divines=10.0,
        pob_score=10.0,
        sim_combined=10.0,
        sim_bosser=10.0,
        sim_mapper=10.0,
        sim_tank=10.0,
        effective_dps=50000.0,
        total_ehp=20000.0,
        pinnacle_ttk=10.0,
        pinnacle_kill_rate=1.0,
        maps_per_hour=20.0,
        map_survival_rate=1.0,
        fitness=10.0,
        updated_at=0.0,
        character_level=95,
    )
    bad_skills = [
        {"label": "Main", "role": "main", "gems": [{"n": "Skeletal Sniper", "l": 20, "q": 0}]},
        {"label": "Broken", "role": "utility", "gems": [{"n": "Deathmarch", "l": 1, "q": 0}]},
        {"label": "Pain Offering", "role": "utility", "gems": [{"n": "Pain Offering", "l": 20, "q": 0}]},
    ]
    stages = _build_leveling_roadmap(
        gd, witch, asc, sniper, entry, "endgame", bad_skills, econ=EconomySnapshot("Standard", 0)
    )
    assert stages
    for stg in stages:
        for grp in stg.get("skills") or []:
            assert grp.get("name", "").lower() != "deathmarch", f"Found Deathmarch as active group in stage {stg.get('stage')}"


# ---------------------------------------------------------------------------
# Fix 3 — Sparse utility kit expansion & one-button preservation
# ---------------------------------------------------------------------------

def test_fix3_pick_utility_expands_sparse_kits_legally():
    gd = _gd()
    cases = [
        ("Spark", "Wand", "spell_crit"),
        ("Skeletal Sniper", "Sceptre", "minion"),
        ("Explosive Grenade", "Crossbow", "hit_crit"),
        ("Sunder", "Two Hand Mace", "phys_slam"),
    ]
    for skill_name, wtype, off_prof in cases:
        gem = gd.find_gem(skill_name)
        groups = _pick_utility_skill_groups(
            gd,
            gem,
            gem_level=20,
            gem_quality=20,
            spirit_gems=[],
            max_spirit=100,
            weapon_type=wtype,
            offense_profile=off_prof,
            ascendancy_name="Infernalist" if skill_name == "Skeletal Sniper" else "",
        )
        # Main + utility groups should fill to at least 6 for sparse 0-spirit kits (except if game data lacks enough)
        assert 1 + len(groups) >= 5, f"{skill_name} only produced {len(groups)} utility groups: {[g['label'] for g in groups]}"
        for grp in groups:
            assert grp.get("gems")
            lead = grp["gems"][0]["name"]
            g_obj = gd.active_gems_by_name.get(lead)
            assert g_obj is not None and not g_obj.is_support, f"Non-active lead gem {lead} in {skill_name}"
        # One-button mode must stay free of manual utility buttons
        groups_1b = _pick_utility_skill_groups(
            gd, gem, gem_level=20, gem_quality=20, one_button=True, spirit_gems=[], max_spirit=100, weapon_type=wtype
        )
        assert all(not str(g.get("label", "")).startswith(("Mobility", "Defense")) for g in groups_1b)


# ---------------------------------------------------------------------------
# Fix 4 — Auto-select primary DPS ignores support/offering & <1000 DPS threshold
# ---------------------------------------------------------------------------

def test_fix4_auto_select_ignores_support_and_offering_and_switches_below_1000():
    gd = _gd()
    xml = """<PathOfBuilding2>
      <Build level="70" className="Witch" ascendClassName="Infernalist" mainSocketGroup="1"/>
      <Skills activeSkillSet="1"><SkillSet id="1">
        <Skill enabled="true" includeInFullDPS="false" label="Broken">
          <Gem nameSpec="Deathmarch" level="1" quality="0" enabled="true" count="1"/>
        </Skill>
        <Skill enabled="true" includeInFullDPS="false" label="Pain Offering">
          <Gem nameSpec="Pain Offering" level="16" quality="0" enabled="true" count="1"/>
        </Skill>
        <Skill enabled="true" includeInFullDPS="false" label="Skeletal Sniper">
          <Gem nameSpec="Skeletal Sniper" level="16" quality="0" enabled="true" count="4"/>
          <Gem nameSpec="Minion Mastery" level="1" quality="0" enabled="true" count="1"/>
          <Gem nameSpec="Crazed Minions" level="1" quality="0" enabled="true" count="1"/>
        </Skill>
      </SkillSet></Skills>
    </PathOfBuilding2>"""
    parsed = _parse_xml_tree_and_skills(xml, gd)
    ev = EvaluationResult.from_raw({"ok": True, "mainSkillName": "Deathmarch", "stats": {"combinedDPS": 0.0}})
    insp = {
        "groupWitnesses": [
            {"index": 1, "gemName": "Deathmarch", "ownDPS": 0.0, "gems": ["Deathmarch"]},
            {"index": 2, "gemName": "Pain Offering", "ownDPS": 0.0, "gems": ["Pain Offering"]},
            {"index": 3, "gemName": "Skeletal Sniper", "ownDPS": 128.0, "gems": ["Skeletal Sniper", "Minion Mastery", "Crazed Minions"]},
        ]
    }
    sw_xml, note = _auto_select_primary_dps_group(xml, parsed, ev, insp, gd)
    assert sw_xml != xml
    assert "Skeletal Sniper" in note
    assert ET.fromstring(sw_xml).find("Build").attrib["mainSocketGroup"] == "3"

    # Also test switching from an unlinked low-DPS attack (<1000) to a linked Skeletal Sniper (count=4 -> 512 > 128)
    xml2 = xml.replace('mainSocketGroup="1"', 'mainSocketGroup="1"').replace('nameSpec="Deathmarch"', 'nameSpec="Mace Strike"')
    parsed2 = _parse_xml_tree_and_skills(xml2, gd)
    ev2 = EvaluationResult.from_raw({"ok": True, "mainSkillName": "Mace Strike", "stats": {"combinedDPS": 90.0}})
    insp2 = {
        "groupWitnesses": [
            {"index": 1, "gemName": "Mace Strike", "ownDPS": 90.0, "gems": ["Mace Strike"]},
            {"index": 2, "gemName": "Pain Offering", "ownDPS": 0.0, "gems": ["Pain Offering"]},
            {"index": 3, "gemName": "Skeletal Sniper", "ownDPS": 128.0, "gems": ["Skeletal Sniper", "Minion Mastery", "Crazed Minions"]},
        ]
    }
    sw_xml2, _ = _auto_select_primary_dps_group(xml2, parsed2, ev2, insp2, gd)
    assert ET.fromstring(sw_xml2).find("Build").attrib["mainSocketGroup"] == "3"


# ---------------------------------------------------------------------------
# Live PoB2 end-to-end checks for Fixes 1, 2, 3, and 4
# ---------------------------------------------------------------------------

def _make_skeletal_sniper_xml(
    gd,
    *,
    char_level: int = 92,
    node_count: int = 11,
    include_in_full_dps: bool = False,
    minion_count: int = 1,
    starter_gear: bool = True,
    extra_util_group: tuple[str, str] | None = None,
) -> str:
    witch = gd.find_class("Witch")
    asc = gd.find_ascendancy(witch, "Infernalist")
    sniper = gd.active_gems_by_name["Skeletal Sniper"]
    sups = [
        gd.support_gems_by_name[n]
        for n in ("Minion Mastery", "Crazed Minions", "Feeding Frenzy II")
        if n in gd.support_gems_by_name
    ]
    gear = synthesize_gear_plan(
        gd,
        sniper,
        tier_name="super_budget" if starter_gear else "endgame",
        char_level=char_level,
        economy=EconomySnapshot("Standard", 0),
        max_divines=0.5 if starter_gear else 50.0,
        ascendancy_name=asc.name,
    )
    # Build a connected node list of exact length `node_count`
    g = gd.main_graph_for(asc.name, [])
    start = witch.start_node_id
    chosen: list[int] = []
    frontier = [start]
    seen = {start}
    while frontier and len(chosen) < node_count:
        cur = frontier.pop(0)
        for nb in sorted(g.neighbors(cur)):
            if nb in seen:
                continue
            nd = gd.nodes.get(nb, {})
            if nd.get("ascendancyName") or nd.get("isAscendancyStart"):
                continue
            seen.add(nb)
            chosen.append(nb)
            frontier.append(nb)
            if len(chosen) >= node_count:
                break
    util_groups = []
    if extra_util_group is not None:
        gname, lbl = extra_util_group
        go = gd.active_gems_by_name.get(gname)
        if go is not None:
            util_groups.append({
                "label": lbl,
                "enabled": True,
                "includeInFullDPS": False,
                "gems": [{"id": go.id, "name": go.name, "level": 18 if char_level >= 70 else 10, "quality": 0}],
            })
    spec = _build_spec_dict(
        witch, asc, char_level, sniper, sups, [], gear, chosen, {},
        20 if char_level >= 90 else 12, 0, HONEST_BOSS_CONFIG,
        utility_groups=util_groups, game_data=gd, main_count=minion_count,
    )
    spec["skills"][0]["includeInFullDPS"] = bool(include_in_full_dps)
    spec["includeExports"] = True
    w = PoBWorker()
    try:
        ev = w.evaluate_spec(spec)
        assert ev.ok and ev.pob_xml, ev.error
        return ev.pob_xml
    finally:
        w.close()


def test_fix2_fix3_fix4_live_sparse_skeletal_sniper_optimization():
    gd = _gd()
    xml = _make_skeletal_sniper_xml(
        gd,
        char_level=92,
        node_count=11,
        include_in_full_dps=False,
        minion_count=1,
        starter_gear=True,
        extra_util_group=("Pain Offering", "Pain Offering"),
    )
    res = optimize_pob_xml(
        xml,
        mode="keep_gear",
        playstyle="softcore",
        budget_name="endgame",
        tree_iterations=10,
        optimize_supports=True,
        optimize_tree=True,
        optimize_anoint=False,
        optimize_skill_kit=True,
        optimize_gear=True,
        build_leveling=True,
        auto_fill_missing=True,
        game_data=gd,
    )
    assert res.get("ok"), res.get("error")
    opt = res["optimized"]
    orig = res["original"]

    # Fix 2: sparse 11-node Lv 92 tree must expand instead of staying at 11 pts!
    assert opt["passives_used"] > 60, f"Expected expanded Lv 92 tree, got {opt['passives_used']} pts"
    assert opt["has_weapon_set_split"] is False
    assert opt["current_level"] == 92
    # Leveling roadmap final stage must not collapse from ~115 to ~11
    stages = opt.get("leveling_stages") or []
    assert stages
    last_main_cnt = sum(
        1 for n in (stages[-1].get("nodes") or [])
        if not gd.nodes.get(int(n), {}).get("ascendancyName")
    )
    assert abs(opt["passives_used"] - last_main_cnt) <= 5 or opt.get("leveling_projected_endgame") is True

    # Fix 1: no support gem as active group in leveling stages
    for stg in stages:
        for grp in stg.get("skills") or []:
            gn = str(grp.get("name") or "")
            assert not (gd.support_gems_by_name.get(gn) is not None), f"Support gem {gn} leaked as active group!"

    # Fix 3: utility kit should keep Pain Offering and not collapse to just 1-2 groups
    opt_xml_res = _parse_xml_tree_and_skills(
        __import__("poe2_engine.pob_optimizer", fromlist=["load_xml_or_code"]).load_xml_or_code(opt["pob_code"]),
        gd,
    )
    enabled_groups = [sk for sk in opt_xml_res["skill_groups"] if str(sk.attrib.get("enabled", "true")).lower() != "false"]
    assert len(enabled_groups) >= 4, f"Expected preserved/expanded kit (>=4 groups), got {len(enabled_groups)}"

    # Fix 4: Skeletal Sniper must solve count > 1, set includeInFullDPS=true, and gain huge DPS over single minion
    main_grp = opt_xml_res["skill_groups"][opt_xml_res["main_group_idx"] - 1]
    assert str(main_grp.attrib.get("includeInFullDPS", "false")).lower() == "true"
    sniper_el = next(g for g in main_grp.findall("Gem") if str(g.attrib.get("nameSpec", "")).lower() == "skeletal sniper")
    assert int(sniper_el.attrib.get("count", "1")) > 1
    assert opt["stats"]["dps"] > max(1000.0, orig["stats"]["dps"] * 2.0), (
        f"Expected multi-minion DPS lift: orig={orig['stats']['dps']} opt={opt['stats']['dps']}"
    )


def test_fix2_lv50_leveling_build_keeps_level_and_marks_projection():
    gd = _gd()
    xml = _make_skeletal_sniper_xml(
        gd,
        char_level=50,
        node_count=48,
        include_in_full_dps=True,
        minion_count=2,
        starter_gear=True,
    )
    res = optimize_pob_xml(
        xml,
        mode="keep_gear",
        playstyle="softcore",
        budget_name="endgame",
        tree_iterations=8,
        optimize_supports=False,
        optimize_tree=True,
        optimize_anoint=False,
        optimize_skill_kit=False,
        optimize_gear=False,
        build_leveling=True,
        auto_fill_missing=True,
        game_data=gd,
    )
    assert res.get("ok"), res.get("error")
    opt = res["optimized"]
    assert opt["current_level"] == 50
    assert opt["passives_used"] <= 73  # legal Lv 50 cap (50 + 23)
    assert opt["has_weapon_set_split"] is False
    if opt.get("leveling_stages"):
        assert opt.get("leveling_projected_endgame") is True
        assert opt.get("projected_level", 0) >= 90
