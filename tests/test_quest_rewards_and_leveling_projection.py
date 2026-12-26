"""Regression tests for PoE2 1.0 Campaign Quest Reward preservation and Lv 56->95 roadmap projection.

Reproduces the live user report (Lv 56 Shaman Radiance with 11 PoE2 1.0 Campaign Quest Reward
nodes on the passive tree):
1. Detached isQuestReward / isFreeAllocate nodes must NOT be classified as unknown pre-1.0 nodes
   or counted as spent main passives.
2. ENGINE_EVAL_XML followed by ENGINE_EVAL_TREE_FAST must preserve all allocated PoE2 1.0 quest
   reward passives (e.g. Gemrot Skull +30 Spirit, Gembloom Skull +30 Spirit, elemental resist
   rewards, and VariantOverride choices like Venom Draught / Tattoos) instead of wiping them
   and causing a -90 Spirit over-reservation penalty during Global Scan.
3. build_initial_connected_tree must preserve 100% of connected seed_nodes regardless of
   numerical XML ordering.
4. Extending a leveling build (Lv 56 -> Lv 95) via optimize_pob_xml + _build_leveling_roadmap
   must keep 100% of the optimized Lv 56 tree & ascendancy nodes across S1..S4 -> Now -> S6..BiS
   with 0 respecs and monotonic passive counts.
"""

from __future__ import annotations

import os
import xml.etree.ElementTree as ET
from pathlib import Path

import networkx as nx
import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_optimizer import (
    _parse_xml_tree_and_skills,
    optimize_pob_xml,
)
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import load_xml_or_code
from poe2_engine.tree_optimizer import build_initial_connected_tree

QUEST_REWARD_SAMPLE = [
    14354,  # Gemrot Skull (+30 Spirit)
    46213,  # Gembloom Skull (+30 Spirit)
    17386,  # Candlemass' Essence (+20 Life)
    34570,  # Head of the Winter Wolf (+10% Cold Res)
    49123,  # The Flame Core (+10% Fire Res)
    49308,  # Sisters of Garukhan (+10% Lightning Res)
    44745,  # Vorana's Boon (+5% All Ele Res)
    48343,  # Mysterious Vial (5% inc max Life)
    52660,  # Venom Draught (variant choice)
    22820,  # Clan Relics (variant choice)
    30762,  # Tattoo of Tawhoa (variant choice)
]


def _load_preview_gd():
    """Load GameData from a cache that contains the PoE2 1.0 tree (including Quest Rewards)."""
    for cand in (
        Path("G:/Pathofexile2BuildEngine/data/cache"),
        Path(__file__).resolve().parents[1] / "data" / "cache",
    ):
        if (cand / "tree.json").is_file():
            gd = load_game_data(cand, auto_extract=False)
            if 14354 in gd.nodes:
                return gd, cand
    pytest.skip("PoE2 1.0 cache with isQuestReward nodes not available")


def _build_lv56_shaman_radiance_xml(gd, n_main: int = 58) -> tuple[str, list[int], list[int], dict[int, int]]:
    cls = gd.find_class("Druid")
    assert cls is not None, "Druid class missing in GameData"
    asc = gd.find_ascendancy(cls, "Shaman")
    assert asc is not None, "Shaman ascendancy missing in GameData"

    # Build a connected 58-node Druid main tree (intentionally sorted numerically like PoB2 XML!)
    g = gd.main_graph
    root = cls.start_node_id
    vis = {root}
    q = [root]
    main_nodes: list[int] = []
    while q and len(main_nodes) < n_main:
        u = q.pop(0)
        for v in sorted(g.neighbors(u)):
            if v not in vis:
                nd = gd.nodes.get(v, {})
                if nd.get("isKeystone") or nd.get("isQuestReward"):
                    continue
                vis.add(v)
                main_nodes.append(v)
                q.append(v)
                if len(main_nodes) >= n_main:
                    break

    # Pick 4 connected Shaman ascendancy points (including start)
    ag = gd.ascendancy_graphs[asc.name]
    aroot = asc.start_node_id
    asc_nodes: list[int] = []
    avis = {aroot}
    aq = [aroot]
    spent = 0
    while aq and spent < 4:
        u = aq.pop(0)
        for v in sorted(ag.neighbors(u)):
            if v not in avis:
                nd = gd.nodes.get(v, {})
                avis.add(v)
                asc_nodes.append(v)
                if not nd.get("isMultipleChoiceOption") and not nd.get("isFreeAllocate"):
                    spent += 1
                aq.append(v)
                if spent >= 4:
                    break

    # Pick deterministic non-default VariantOverride effectIds for the 3 variant quest rewards
    variant_overrides: dict[int, int] = {}
    for qnid in (52660, 22820, 30762):
        opts = (gd.nodes.get(qnid) or {}).get("variantOptions") or []
        if len(opts) >= 2:
            variant_overrides[qnid] = int(opts[1].get("effectId") or opts[1].get("index") or 2)
        elif opts:
            variant_overrides[qnid] = int(opts[0].get("effectId") or opts[0].get("index") or 1)

    all_nodes_sorted = sorted(set([root, *main_nodes, aroot, *asc_nodes, *QUEST_REWARD_SAMPLE]))
    nodes_csv = ",".join(str(n) for n in all_nodes_sorted)
    var_xml = "\n".join(
        f'        <VariantOverride nodeId="{nid}" effectId="{eff}"/>'
        for nid, eff in sorted(variant_overrides.items())
    )

    # Note: Iron Ward (30 Spirit) + Withering Presence (30 Spirit) = 60 Spirit reserved,
    # matching the 60 Spirit granted solely by Gemrot Skull (+30) + Gembloom Skull (+30)!
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<PathOfBuilding2>
  <Build level="56" targetVersion="0_1" className="Druid" ascendClassName="Shaman" mainSocketGroup="1">
    <PlayerStat stat="TotalDPS" value="7761"/>
  </Build>
  <Tree activeSpec="1">
    <Spec treeVersion="1_0" classId="{cls.id}" ascendClassId="{asc.id}" nodes="{nodes_csv}">
      <Overrides>
{var_xml}
      </Overrides>
    </Spec>
  </Tree>
  <Skills activeSkillSet="1">
    <SkillSet id="1">
      <Skill enabled="true" mainActiveSkill="1" includeInFullDPS="true">
        <Gem nameSpec="Fireball" level="14" quality="0" enabled="true"/>
        <Gem nameSpec="Ignite II" level="1" quality="0" enabled="true"/>
        <Gem nameSpec="Searing Flame II" level="1" quality="0" enabled="true"/>
      </Skill>
      <Skill enabled="true" mainActiveSkill="1">
        <Gem nameSpec="Withering Presence" level="14" quality="0" enabled="true"/>
      </Skill>
      <Skill enabled="true" mainActiveSkill="1">
        <Gem nameSpec="Iron Ward" level="14" quality="0" enabled="true"/>
      </Skill>
    </SkillSet>
  </Skills>
  <Items activeItemSet="1">
    <Item id="1">
Rarity: RARE
Test Wand
Attuned Wand
+30 to maximum Mana
50% increased Spell Damage
    </Item>
    <Item id="2">
Rarity: UNIQUE
Radiant Grief
Lace Hood
Implicits: 1
Grants Skill: Level 14 Radiance
90% increased Evasion Rating
+45 to maximum Life
+30% to Fire Resistance
30% increased Light Radius
    </Item>
    <ItemSet id="1">
      <Slot name="Weapon 1" itemId="1"/>
      <Slot name="Helmet" itemId="2"/>
    </ItemSet>
  </Items>
  <Config activeConfigSet="1">
    <ConfigSet id="1" title="Default"/>
  </Config>
</PathOfBuilding2>
"""
    return xml, main_nodes, asc_nodes, variant_overrides


def test_parse_xml_separates_quest_rewards_from_main_and_unknown():
    gd, _ = _load_preview_gd()
    xml, main_nodes, _, _ = _build_lv56_shaman_radiance_xml(gd, n_main=58)
    parsed = _parse_xml_tree_and_skills(xml, gd)

    assert parsed["unknown_nodes"] == [], f"PoE2 1.0 quest rewards misclassified as unknown: {parsed['unknown_nodes']}"
    assert sorted(parsed["quest_reward_nodes"]) == sorted(QUEST_REWARD_SAMPLE)
    assert len(parsed["active_main_nodes"]) == len(main_nodes)
    assert not (set(parsed["active_main_nodes"]) & set(QUEST_REWARD_SAMPLE))


def test_freshly_extracted_cache_lists_quest_reward_ids_without_planning_nodes(tmp_path):
    """Fresh Preview 1.0 extraction keeps quest rewards out of tree.json['nodes'] (test_pob_versions)
    while recording questRewardNodeIds so _parse_xml_tree_and_skills never misclassifies them as unknown."""
    import json
    from poe2_engine.data_extractor import extract_all_data

    extract_all_data(cache_dir=tmp_path)
    raw_tree = json.loads((tmp_path / "tree.json").read_text(encoding="utf-8"))
    assert "46213" not in raw_tree["nodes"]
    assert "14354" not in raw_tree["nodes"]
    assert set(QUEST_REWARD_SAMPLE).issubset(set(raw_tree.get("questRewardNodeIds") or []))

    gd_fresh = load_game_data(tmp_path, auto_extract=False)
    xml, main_nodes, _, _ = _build_lv56_shaman_radiance_xml(gd_fresh, n_main=58)
    parsed = _parse_xml_tree_and_skills(xml, gd_fresh)
    assert parsed["unknown_nodes"] == [], f"Fresh cache misclassified quest rewards as unknown: {parsed['unknown_nodes']}"
    assert sorted(parsed["quest_reward_nodes"]) == sorted(QUEST_REWARD_SAMPLE)
    assert len(parsed["active_main_nodes"]) == len(main_nodes)


def test_build_initial_connected_tree_preserves_numerically_sorted_seed():
    gd, _ = _load_preview_gd()
    cls = gd.find_class("Druid")
    assert cls is not None
    _, main_nodes, _, _ = _build_lv56_shaman_radiance_xml(gd, n_main=58)
    # Feed seed_nodes in numerical order (and reverse numerical order) just like PoB2 XML!
    for ordered_seed in (sorted(main_nodes), sorted(main_nodes, reverse=True)):
        out = build_initial_connected_tree(
            gd, cls, max_passives=95, keywords=[("fire damage", 5.0)], seed_nodes=ordered_seed, graph=gd.main_graph
        )
        missing = set(main_nodes) - set(out)
        assert not missing, f"build_initial_connected_tree dropped {len(missing)} connected seed nodes!"
        assert len(main_nodes) + 20 <= len(out) <= 95


def test_eval_tree_fast_preserves_allocated_quest_rewards_and_variants():
    gd, cache_dir = _load_preview_gd()
    xml, main_nodes, asc_nodes, variant_overrides = _build_lv56_shaman_radiance_xml(gd, n_main=58)
    cls = gd.find_class("Druid")
    asc = gd.find_ascendancy(cls, "Shaman")

    w = PoBWorker()
    try:
        ev_orig = w.evaluate_xml(xml)
        assert ev_orig.ok, ev_orig.error
        # Gemrot Skull (+30) + Gembloom Skull (+30) must give >= 60 Spirit with >= 0 unreserved
        assert ev_orig.stats.spirit >= 60.0, f"Expected >=60 Spirit from quest skulls, got {ev_orig.stats.spirit}"
        assert ev_orig.stats.spirit_unreserved >= 0.0, f"Expected >=0 unreserved Spirit, got {ev_orig.stats.spirit_unreserved}"

        # Now call evaluate_tree_fast with ONLY main + asc nodes (no quest rewards in patch.nodes),
        # matching what optimize_passive_tree / milp_tree_solver pass during Global Scan!
        ev_fast = w.evaluate_tree_fast(
            cls.id,
            asc.id,
            [*main_nodes, *asc_nodes],
            include_exports=True,
        )
        assert ev_fast.ok, ev_fast.error
        assert ev_fast.stats.spirit == pytest.approx(ev_orig.stats.spirit, abs=0.5), (
            f"ENGINE_EVAL_TREE_FAST wiped quest reward Spirit! orig={ev_orig.stats.spirit} fast={ev_fast.stats.spirit}"
        )
        assert ev_fast.stats.spirit_unreserved >= 0.0, (
            f"ENGINE_EVAL_TREE_FAST caused Spirit over-reservation: {ev_fast.stats.spirit_unreserved}"
        )
        assert ev_fast.stats.cold_res == pytest.approx(ev_orig.stats.cold_res, abs=0.5)
        assert ev_fast.stats.fire_res == pytest.approx(ev_orig.stats.fire_res, abs=0.5)
        assert ev_fast.stats.lightning_res == pytest.approx(ev_orig.stats.lightning_res, abs=0.5)

        # Verify exported XML retains all 11 quest reward nodes + VariantOverride choices!
        assert ev_fast.pob_xml
        root = ET.fromstring(ev_fast.pob_xml)
        spec_el = root.find("Tree/Spec")
        assert spec_el is not None
        exported_ids = {int(t) for t in (spec_el.attrib.get("nodes") or "").split(",") if t.strip().isdigit()}
        missing_q = set(QUEST_REWARD_SAMPLE) - exported_ids
        assert not missing_q, f"Exported XML lost PoE2 1.0 quest reward nodes: {missing_q}"

        exported_vars = {
            int(v.attrib["nodeId"]): int(v.attrib["effectId"])
            for v in spec_el.findall("Overrides/VariantOverride")
            if v.attrib.get("nodeId", "").isdigit() and v.attrib.get("effectId", "").isdigit()
        }
        for qnid, expected_eff in variant_overrides.items():
            assert exported_vars.get(qnid) == expected_eff, (
                f"Quest VariantOverride lost for {qnid}: expected {expected_eff}, got {exported_vars.get(qnid)}"
            )
    finally:
        w.close()


def test_lv56_shaman_tree_only_optimizes_and_projects_zero_respec_roadmap():
    gd, cache_dir = _load_preview_gd()
    xml, _, _, _ = _build_lv56_shaman_radiance_xml(gd, n_main=58)

    progress_msgs: list[str] = []
    res = optimize_pob_xml(
        xml,
        mode="keep_gear",
        playstyle="softcore",
        budget_name="endgame",
        tree_iterations=12,
        optimize_supports=False,
        optimize_tree=True,
        optimize_anoint=False,
        optimize_skill_kit=False,
        optimize_gear=False,
        build_leveling=True,
        unlock_keystones_ascendancy=False,
        use_node_power=True,
        two_round=False,
        respec_penalty=0.0,
        rng_seed=42,
        auto_fill_missing=False,
        game_data=gd,
        cache_dir=cache_dir,
        progress_cb=progress_msgs.append,
    )
    assert res["ok"], res.get("error")

    # 1. Zero bogus "outdated pre-1.0" notices and zero misleading "zero-respec" progress text
    notices_joined = " | ".join(res.get("notices") or [])
    assert "outdated pre-1.0" not in notices_joined.lower(), f"Bogus pre-1.0 notice: {notices_joined}"
    assert all("zero-respec" not in m.lower() for m in progress_msgs), (
        f"Misleading zero-respec progress message shown: {[m for m in progress_msgs if 'zero-respec' in m.lower()]}"
    )

    # 2. Spirit must remain >= 60 (quest rewards preserved!) and tree must actually improve!
    orig_st = res["original"]["stats"]
    opt_st = res["optimized"]["stats"]
    assert opt_st["spirit"] >= orig_st["spirit"] - 0.5, f"Spirit dropped: {orig_st['spirit']} -> {opt_st['spirit']}"
    assert res["improved"], (
        f"Tree-only optimization failed to upgrade starter Lv 56 tree! "
        f"orig={res['original']['score']} opt={res['optimized']['score']} changes={res['changes']}"
    )
    assert res["changes"]["nodes_added_count"] > 0

    # 3. Roadmap projection anchored strictly to the optimized Lv 56 tree (0 respecs across S1..BiS!)
    opt_snap = res["optimized"]
    assert opt_snap.get("leveling_projected_endgame") is True
    stages = opt_snap.get("leveling_stages") or []
    assert len(stages) >= 7

    opt_xml = load_xml_or_code(opt_snap["pob_code"])
    opt_parsed = _parse_xml_tree_and_skills(opt_xml, gd)
    cur_main_set = set(opt_parsed["active_main_nodes"])
    cur_asc_set = {
        n for n in opt_parsed["asc_nodes"]
        if not gd.nodes.get(n, {}).get("isAscendancyStart")
    }
    assert sorted(opt_parsed["quest_reward_nodes"]) == sorted(QUEST_REWARD_SAMPLE)

    prev_main: set[int] = set()
    for stg in stages:
        stg_lvl = int(stg["level"])
        stg_nodes = [int(n) for n in (stg.get("nodes") or ())]
        stg_main = {n for n in stg_nodes if n in gd.nodes and not gd.nodes[n].get("ascendancyName")}
        stg_asc = {
            n for n in stg_nodes
            if n in gd.nodes and gd.nodes[n].get("ascendancyName") and not gd.nodes[n].get("isAscendancyStart")
        }
        # Every stage must be monotonic (0 dropped main nodes from prior stage)
        dropped_from_prev = prev_main - stg_main
        assert not dropped_from_prev, f"Stage Lv {stg_lvl} dropped {len(dropped_from_prev)} nodes from prior stage"
        if stg_lvl <= 56:
            extra_before_now = stg_main - cur_main_set
            assert not extra_before_now, f"Pre-Lv56 stage Lv {stg_lvl} added nodes not in Current Lv 56 tree"
        else:
            missing_from_now = cur_main_set - stg_main
            assert not missing_from_now, f"Post-Lv56 stage Lv {stg_lvl} dropped {len(missing_from_now)} nodes from Current Lv 56 tree!"
            assert len(stg_main) >= len(cur_main_set)
            missing_asc = cur_asc_set - stg_asc
            assert not missing_asc, f"Post-Lv56 stage Lv {stg_lvl} dropped Lv 56 ascendancy nodes: {missing_asc}"
        prev_main = stg_main

    final_nodes = {
        int(n) for n in (stages[-1].get("nodes") or ())
        if int(n) in gd.nodes and not gd.nodes[int(n)].get("ascendancyName")
    }
    assert len(final_nodes) > len(cur_main_set) + 20, (
        f"Projected BiS Lv 95 tree did not expand beyond Lv 56: {len(cur_main_set)} -> {len(final_nodes)}"
    )
