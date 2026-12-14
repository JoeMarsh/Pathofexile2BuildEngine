"""Adversarial & Regression Test Suite for Engine v2 PoB2-Witnessed Mechanical Verifier.

Covers:
1. Cold Freeze invalidation (`The Three Dragons` on `Fragmentation Rounds + Permafrost Bolts`),
   counterfactual pre-seeded unique eviction, Pinnacle setup-vs-payoff Freeze duty cycle,
   2-call partner ablation, and genuine Lightning-Freeze allowance (`Galvanic Shards + The Three Dragons`).
2. Item-slot disablers (`The Bringer of Rain` + `Body Armour` / Invoker `Lead me through Grace...`),
   unarmed `Hollow Palm Technique` vs Quarterstaff-legal Martial Artist `Hollow Form`,
   and Ascendancy-granted skill weapon mismatches (`Mirage Deadeye` on `Talisman`).
3. Reality Audit invariants (`Chaos Inoculation + Mind Over Matter` low-Mana trap vs Mana-stacker,
   `Charged Staff` without Power Charges, `Poison Trap` `Despair + Scrap Collector` vs `Elemental Weakness` / `Herald of Ash`,
   `Biting Frost` without an external freeze primer, and zero false negatives on `Charged Mark` & `Focused Curse`).
4. Bidirectional Verifier <-> Mechanics Learner mechanical contracts (`enables_mechanics`,
   `disables_mechanics`, `requires_mechanics`), conflict recording, and verified exploit harvesting.
5. End-to-end trainer episode + `ArchiveEntry` reconstruction + PoB2 XML round-trip invariant parity.
"""

from __future__ import annotations

import copy
from pathlib import Path

import networkx as nx
import pytest

from poe2_engine.config import BUDGET_TIERS, CACHE_DIR, HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import GameData, load_game_data
from poe2_engine.economy import EconomySnapshot, load_economy_snapshot
from poe2_engine.gear import synthesize_gear_plan
from poe2_engine.mechanism_engine import (
    MechanismBrick,
    ResourceFootprint,
    are_bricks_composable,
    harvest_verified_exploit_seed,
    infer_unique_footprint_contracts,
    load_verifier_feedback,
    record_verifier_conflict,
)
from poe2_engine.optimizer import (
    _build_spec_dict,
    _pick_spirit_gems,
    _pick_utility_skill_groups,
    infer_earned_config,
    optimize_support_gems,
    prune_unwitnessed_utility_groups,
)
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.scoring import score_evaluation
from poe2_engine.site_exporter import _reconstruct_spec_and_gear
from poe2_engine.synergy import get_synergy_graph
from poe2_engine.trainer import ArchiveEntry, _execute_episode_core
from poe2_engine.tree_optimizer import _keywords_for_skill, choose_ascendancy_nodes
from poe2_engine.uniques import _replace_slot_item, format_unique_for_pob, optimize_unique_synergies
from poe2_engine.verifier import verify_build_spec


@pytest.fixture(scope="module")
def env_v2() -> tuple[GameData, EconomySnapshot, PoBWorker]:
    gd = load_game_data(CACHE_DIR, auto_extract=False)
    econ = load_economy_snapshot(allow_network=False, cache_dir=CACHE_DIR)
    worker = PoBWorker()
    yield gd, econ, worker
    worker.close()


def _boost_ring_attributes(gear) -> None:
    for it in gear.items:
        if it.get("slot") == "Ring 1":
            it["raw"] = str(it["raw"]).rstrip() + "\n+120 to all Attributes"
            break


def test_three_dragons_cold_freeze_eviction_duty_cycle_and_lightning_freeze_allowed(env_v2) -> None:
    gd, econ, worker = env_v2
    cls = gd.find_class("Ranger")
    asc = gd.find_ascendancy(cls, "Deadeye")
    fg = gd.find_gem("Fragmentation Rounds")
    tier = BUDGET_TIERS["endgame"]
    cpair = get_synergy_graph(gd).resolve_combo_partner(fg, one_button=False)
    assert cpair is not None and cpair.partner_skill == "Permafrost Bolts"

    gear = synthesize_gear_plan(
        gd, fg, tier_name=tier.rare_tier, char_level=tier.character_level,
        economy=econ, max_divines=tier.max_divines, ascendancy_name=asc.name,
        offense_profile_override="elemental_hit",
    )
    _boost_ring_attributes(gear)
    sp_gems = _pick_spirit_gems(
        gd, fg, max_spirit=190, defense_profile=gear.defense_profile,
        weapon_type=gear.weapon_type, offense_profile=gear.offense_profile, gear=gear,
    )
    u_groups = _pick_utility_skill_groups(
        gd, fg, gem_level=tier.gem_level, gem_quality=tier.gem_quality,
        combo_pair=cpair, spirit_gems=sp_gems, max_spirit=190,
        weapon_type=gear.weapon_type, offense_profile=gear.offense_profile, ascendancy_name=asc.name,
    )
    # Explicitly link Charged Mark onto Sniper's Mark to prove zero false-negative rejections on valid Mark supports!
    for grp in u_groups:
        if grp.get("gems") and grp["gems"][0]["name"] == "Sniper's Mark":
            cm = gd.find_gem("Charged Mark")
            if not any(g["name"] == "Charged Mark" for g in grp["gems"]):
                grp["gems"].append({"id": cm.id, "name": cm.name, "level": 1, "quality": 0})

    sups = [gd.find_gem(n) for n in ("Elemental Focus", "Elemental Armament II", "Concentrated Area", "Close Combat II")]
    cfg_clean = infer_earned_config(HONEST_BOSS_CONFIG, fg, sp_gems, u_groups, combo_pair=cpair, supports=sups, gear=gear)
    spec_clean = _build_spec_dict(
        cls, asc, tier.character_level, fg, sups, sp_gems, gear, [cls.start_node_id], {},
        tier.gem_level, tier.gem_quality, cfg_clean, utility_groups=u_groups, game_data=gd,
    )
    rep_clean = verify_build_spec(
        worker, gd, spec_clean, fg, tier=tier, run_partner_ablation=True, inspect_roundtrip_xml=True
    )
    assert rep_clean.valid, f"Clean Fragmentation Rounds failed verification: {rep_clean.hard_violations}"
    assert rep_clean.witnessed_config.get("conditionEnemyFrozen") is True
    assert rep_clean.freeze_duty_cycle.can_freeze_pinnacle is True
    assert rep_clean.freeze_duty_cycle.is_consume_payoff is True
    assert 0.15 <= rep_clean.freeze_duty_cycle.duty_cycle_mult < 0.90
    assert rep_clean.partner_lift_pct is not None and rep_clean.partner_lift_pct > 200.0
    assert rep_clean.xml_roundtrip_ok and not rep_clean.dropped_slots and not rep_clean.dropped_nodes

    # Now equip The Three Dragons while claiming conditionEnemyFrozen=True -> verifier MUST catch the illusion!
    td_meta = gd.uniques_by_name["The Three Dragons"]
    td_raw = format_unique_for_pob(str(td_meta["raw"]), slot="Helmet", tier_name=tier.name)
    bad_gear = copy.deepcopy(gear)
    bad_gear.items = _replace_slot_item(bad_gear.items, "Helmet", td_raw)
    bad_gear.equipped_uniques = [{"name": "The Three Dragons", "slot": "Helmet", "base": "Solid Mask", "divines": 1.0}]
    spec_td = _build_spec_dict(
        cls, asc, tier.character_level, fg, sups, sp_gems, bad_gear, [cls.start_node_id], {},
        tier.gem_level, tier.gem_quality, {"enemyIsBoss": "Pinnacle", "enemyLevel": 82, "conditionEnemyFrozen": True},
        utility_groups=u_groups, game_data=gd,
    )
    # Force Vs Frozen statSet=2 as a naive generator would when latching Freeze
    spec_td["skills"][0]["gems"][0]["statSet"] = 2
    rep_td = verify_build_spec(worker, gd, spec_td, fg, tier=tier, run_partner_ablation=True)
    assert not rep_td.valid
    assert "unearned_condition:conditionEnemyFrozen" in rep_td.hard_violations
    assert rep_td.witnessed_config.get("conditionEnemyFrozen") is not True
    assert rep_td.freeze_duty_cycle.can_freeze_pinnacle is False
    assert rep_td.witnessed_effective_dps < rep_clean.witnessed_effective_dps * 0.35
    assert rep_td.partner_lift_pct is not None and rep_td.partner_lift_pct < 5.0

    # Counterfactual Pre-Seeded Unique Eviction in optimize_unique_synergies MUST evict The Three Dragons!
    ev_td_base = worker.evaluate_spec(spec_td)
    sc_td_base = score_evaluation(ev_td_base, tier, fg, bad_gear.estimated_divines)
    repaired_gear, _, _ = optimize_unique_synergies(
        worker, gd, econ, cls, asc, fg, sups, sp_gems, bad_gear,
        [cls.start_node_id], {}, tier, ev_td_base, sc_td_base, _build_spec_dict,
        candidate_limit=6, config=cfg_clean, utility_groups=u_groups,
    )
    assert "The Three Dragons" not in {u["name"] for u in repaired_gear.equipped_uniques}

    # Genuine Lightning-Freeze exploit (Galvanic Shards + The Three Dragons) MUST witness LightningCanFreeze in PoB2!
    galv = gd.find_gem("Galvanic Shards")
    galv_gear = synthesize_gear_plan(
        gd, galv, tier_name=tier.rare_tier, char_level=tier.character_level,
        economy=econ, max_divines=tier.max_divines, ascendancy_name=asc.name,
    )
    _boost_ring_attributes(galv_gear)
    galv_gear.items = _replace_slot_item(galv_gear.items, "Helmet", td_raw)
    galv_sups = [gd.find_gem(n) for n in ("Lightning Attunement", "Elemental Armament II")]
    galv_spec = _build_spec_dict(
        cls, asc, tier.character_level, galv, galv_sups, [], galv_gear, [cls.start_node_id], {},
        tier.gem_level, tier.gem_quality, dict(HONEST_BOSS_CONFIG), utility_groups=[], game_data=gd,
    )
    galv_spec["includeGroupWitness"] = True
    ev_galv = worker.evaluate_spec(galv_spec)
    assert ev_galv.ok
    assert ev_galv.stats.lightning_can_freeze is True
    assert ev_galv.stats.freeze_buildup_avg > 0.0


def test_item_disablers_hollow_palm_vs_hollow_form_and_weapon_ascendancy(env_v2) -> None:
    gd, econ, worker = env_v2
    monk = gd.find_class("Monk")
    invoker = gd.find_ascendancy(monk, "Invoker")
    martial = gd.find_ascendancy(monk, "Martial Artist")
    sw = gd.find_gem("Storm Wave")
    tier = BUDGET_TIERS["endgame"]

    gear = synthesize_gear_plan(
        gd, sw, tier_name=tier.rare_tier, char_level=tier.character_level,
        economy=econ, max_divines=tier.max_divines, ascendancy_name=invoker.name,
    )
    _boost_ring_attributes(gear)

    # 1. The Bringer of Rain + equipped Body Armour + Invoker Lead me through Grace... -> caught!
    bor_raw = format_unique_for_pob(str(gd.uniques_by_name["The Bringer of Rain"]["raw"]), slot="Helmet", tier_name=tier.name)
    bor_gear = copy.deepcopy(gear)
    bor_gear.items = _replace_slot_item(bor_gear.items, "Helmet", bor_raw)
    grace_nid = next(
        int(nid) for nid, nd in gd.nodes.items()
        if str(nd.get("name", "")).strip().lower() == "lead me through grace..."
    )
    asc_nodes_grace = choose_ascendancy_nodes(gd, invoker, 8, [("lightning", 2.0)], required_node_id=grace_nid)
    spec_bor = _build_spec_dict(
        monk, invoker, tier.character_level, sw, [gd.find_gem("Elemental Armament II")], [], bor_gear,
        [monk.start_node_id, *asc_nodes_grace], {}, tier.gem_level, tier.gem_quality, dict(HONEST_BOSS_CONFIG),
        utility_groups=[], game_data=gd,
    )
    rep_bor = verify_build_spec(worker, gd, spec_bor, sw, tier=tier)
    assert not rep_bor.valid
    assert any(v.startswith("disabled_item_slots:Body Armour") for v in rep_bor.hard_violations)
    assert "invoker_grace_without_body_armour" in rep_bor.hard_violations

    # 2. Hollow Palm Technique (Keystone 64601) while armed -> caught!
    hp_nid = next(
        int(nid) for nid, nd in gd.nodes.items()
        if nd.get("isKeystone") and str(nd.get("name", "")).strip().lower() == "hollow palm technique"
    )
    hp_path = list(nx.shortest_path(gd.main_graph, monk.start_node_id, hp_nid))
    spec_hp = _build_spec_dict(
        monk, invoker, tier.character_level, sw, [gd.find_gem("Elemental Armament II")], [], gear,
        hp_path, {}, tier.gem_level, tier.gem_quality, dict(HONEST_BOSS_CONFIG),
        utility_groups=[], game_data=gd,
    )
    rep_hp = verify_build_spec(worker, gd, spec_hp, sw, tier=tier)
    assert not rep_hp.valid
    assert "hollow_palm_while_armed" in rep_hp.hard_violations

    # 3. Martial Artist Hollow Form Technique (Ascendancy node 1739) WITH Quarterstaff -> legally allowed!
    hf_nid = next(
        int(nid) for nid, nd in gd.nodes.items()
        if str(nd.get("ascendancyName", "")) == "Martial Artist"
        and "hollow form" in str(nd.get("name", "")).lower()
    )
    ma_asc_nodes = choose_ascendancy_nodes(gd, martial, 8, [("attack", 2.0)], required_node_id=hf_nid)
    spec_hf = _build_spec_dict(
        monk, martial, tier.character_level, sw, [gd.find_gem("Elemental Armament II")], [], gear,
        [monk.start_node_id, *ma_asc_nodes], {}, tier.gem_level, tier.gem_quality, dict(HONEST_BOSS_CONFIG),
        utility_groups=[], game_data=gd,
    )
    rep_hf = verify_build_spec(worker, gd, spec_hf, sw, tier=tier)
    assert "hollow_palm_while_armed" not in rep_hf.hard_violations
    assert rep_hf.valid, f"Quarterstaff Martial Artist Hollow Form falsely rejected: {rep_hf.hard_violations}"

    # 4. Deadeye Mirage Deadeye on Talisman (Oil Barrage) -> caught by verifier & avoided by choose_ascendancy_nodes!
    ranger = gd.find_class("Ranger")
    deadeye = gd.find_ascendancy(ranger, "Deadeye")
    ob = gd.find_gem("Oil Barrage")
    tal_gear = synthesize_gear_plan(
        gd, ob, tier_name=tier.rare_tier, char_level=tier.character_level,
        economy=econ, max_divines=tier.max_divines, ascendancy_name=deadeye.name,
    )
    _boost_ring_attributes(tal_gear)
    kws_tal = _keywords_for_skill(ob, tal_gear.weapon_type, tal_gear.defense_profile, tal_gear.offense_profile)
    chosen_de_nodes = choose_ascendancy_nodes(gd, deadeye, 8, kws_tal, weapon_type=tal_gear.weapon_type)
    chosen_de_names = {str(gd.nodes[n].get("name", "")) for n in chosen_de_nodes if n in gd.nodes}
    assert "Mirage Deadeye" not in chosen_de_names

    mirage_nid = next(
        int(nid) for nid, nd in gd.nodes.items()
        if str(nd.get("ascendancyName", "")) == "Deadeye" and str(nd.get("name", "")) == "Mirage Deadeye"
    )
    forced_mirage_nodes = choose_ascendancy_nodes(gd, deadeye, 8, kws_tal, required_node_id=mirage_nid)
    spec_mir = _build_spec_dict(
        ranger, deadeye, tier.character_level, ob, [gd.find_gem("Concentrated Area")], [], tal_gear,
        [ranger.start_node_id, *forced_mirage_nodes], {}, tier.gem_level, tier.gem_quality, dict(HONEST_BOSS_CONFIG),
        utility_groups=[], game_data=gd,
    )
    rep_mir = verify_build_spec(worker, gd, spec_mir, ob, tier=tier)
    assert not rep_mir.valid
    assert any(v.startswith("incompatible_ascendancy_skill_weapon:Mirage Deadeye:") for v in rep_mir.hard_violations)


def test_reality_audit_ci_mom_charged_staff_poison_trap_biting_frost_and_focused_curse(env_v2) -> None:
    gd, econ, worker = env_v2
    tier = BUDGET_TIERS["endgame"]

    # 1. Poison Trap selects Despair + Scrap Collector (never Herald of Ash or Elemental Weakness)
    shadow = gd.find_class("Shadow")
    assassin = gd.find_ascendancy(shadow, "Assassin")
    pt = gd.find_gem("Poison Trap")
    pt_gear = synthesize_gear_plan(
        gd, pt, tier_name="mid", char_level=92, economy=econ, max_divines=25.0,
        ascendancy_name=assassin.name, defense_profile_override="ci_es", offense_profile_override="poison",
    )
    _boost_ring_attributes(pt_gear)
    pt_sp = _pick_spirit_gems(
        gd, pt, max_spirit=150, defense_profile="ci_es", weapon_type=pt_gear.weapon_type,
        offense_profile="poison", gear=pt_gear,
    )
    pt_sp_names = {g.name for g in pt_sp}
    assert "Scrap Collector" in pt_sp_names
    assert not (pt_sp_names & {"Herald of Ash", "Herald of Ice", "Herald of Thunder"})

    pt_utils = _pick_utility_skill_groups(
        gd, pt, gem_level=20, gem_quality=20, spirit_gems=pt_sp, max_spirit=150,
        weapon_type=pt_gear.weapon_type, offense_profile="poison", ascendancy_name=assassin.name,
    )
    pt_util_primaries = {g["gems"][0]["name"] for g in pt_utils if g.get("gems")}
    assert "Despair" in pt_util_primaries
    assert "Elemental Weakness" not in pt_util_primaries

    # 2. Crippling low-Mana CI + Mind Over Matter rejected; high-Mana CI + MoM allowed!
    ci_nid = next(int(nid) for nid, nd in gd.nodes.items() if nd.get("isKeystone") and nd.get("name") == "Chaos Inoculation")
    mom_nid = next(int(nid) for nid, nd in gd.nodes.items() if nd.get("isKeystone") and nd.get("name") == "Mind Over Matter")
    ci_mom_nodes = list(dict.fromkeys([
        *nx.shortest_path(gd.main_graph, shadow.start_node_id, ci_nid),
        *nx.shortest_path(gd.main_graph, shadow.start_node_id, mom_nid),
    ]))
    pt_sups = [gd.find_gem(n) for n in ("Deadly Poison II", "Escalating Poison", "Concentrated Area")]
    spec_ci_mom_low = _build_spec_dict(
        shadow, assassin, 92, pt, pt_sups, pt_sp, pt_gear, ci_mom_nodes, {},
        20, 20, dict(HONEST_BOSS_CONFIG), utility_groups=pt_utils, game_data=gd,
    )
    rep_ci_low = verify_build_spec(worker, gd, spec_ci_mom_low, pt, tier=BUDGET_TIERS["mid_game"])
    assert not rep_ci_low.valid
    assert any(v.startswith("crippling_ci_mom_low_mana:") for v in rep_ci_low.hard_violations)

    high_mana_gear = copy.deepcopy(pt_gear)
    for it in high_mana_gear.items:
        if it.get("slot") == "Ring 2":
            it["raw"] = str(it["raw"]).rstrip() + "\n+2600 to maximum Mana"
            break
    spec_ci_mom_high = _build_spec_dict(
        shadow, assassin, 92, pt, pt_sups, pt_sp, high_mana_gear, ci_mom_nodes, {},
        20, 20, dict(HONEST_BOSS_CONFIG), utility_groups=pt_utils, game_data=gd,
    )
    rep_ci_high = verify_build_spec(worker, gd, spec_ci_mom_high, pt, tier=BUDGET_TIERS["mid_game"])
    assert rep_ci_high.valid, f"High-Mana CI+MoM falsely rejected: {rep_ci_high.hard_violations}"

    # 3. Charged Staff without Power Charges -> caught by verifier & pruned by prune_unwitnessed_utility_groups
    monk = gd.find_class("Monk")
    invoker = gd.find_ascendancy(monk, "Invoker")
    sw = gd.find_gem("Storm Wave")
    sw_gear = synthesize_gear_plan(
        gd, sw, tier_name=tier.rare_tier, char_level=tier.character_level,
        economy=econ, max_divines=tier.max_divines, ascendancy_name=invoker.name,
    )
    _boost_ring_attributes(sw_gear)
    cs_gem = gd.find_gem("Charged Staff")
    dead_cs_group = [{"label": "Buff (Charged Staff)", "enabled": True, "includeInFullDPS": False, "gems": [{"id": cs_gem.id, "name": cs_gem.name, "level": 20, "quality": 20}]}]
    pruned_u = prune_unwitnessed_utility_groups(dead_cs_group, {"enemyIsBoss": "Pinnacle"}, game_data=gd)
    assert pruned_u == []

    spec_cs = _build_spec_dict(
        monk, invoker, tier.character_level, sw, [gd.find_gem("Elemental Armament II")], [], sw_gear,
        [monk.start_node_id], {}, 20, 20, dict(HONEST_BOSS_CONFIG), utility_groups=dead_cs_group, game_data=gd,
    )
    rep_cs = verify_build_spec(worker, gd, spec_cs, sw, tier=tier)
    assert not rep_cs.valid
    assert "charged_staff_without_power_charges" in rep_cs.hard_violations

    # 4. Biting Frost on Lightning Arrow without a freeze primer -> caught & excluded from optimize_support_gems
    ranger = gd.find_class("Ranger")
    deadeye = gd.find_ascendancy(ranger, "Deadeye")
    la = gd.find_gem("Lightning Arrow")
    la_gear = synthesize_gear_plan(
        gd, la, tier_name=tier.rare_tier, char_level=tier.character_level,
        economy=econ, max_divines=tier.max_divines, ascendancy_name=deadeye.name,
    )
    _boost_ring_attributes(la_gear)
    bf2 = gd.gems_by_name.get("Biting Frost II") or gd.find_gem("Biting Frost I")
    spec_bf = _build_spec_dict(
        ranger, deadeye, tier.character_level, la, [bf2, gd.find_gem("Elemental Armament II")], [], la_gear,
        [ranger.start_node_id], {}, 20, 20, dict(HONEST_BOSS_CONFIG), utility_groups=[], game_data=gd,
    )
    rep_bf = verify_build_spec(worker, gd, spec_bf, la, tier=tier)
    assert not rep_bf.valid
    assert "dead_freeze_consume_support_without_primer" in rep_bf.hard_violations

    opt_la_sups, _ = optimize_support_gems(
        worker, gd, ranger, deadeye, tier.character_level, la, [], la_gear,
        [ranger.start_node_id], {}, tier, max_supports=tier.support_slots,
        config=dict(HONEST_BOSS_CONFIG), utility_groups=[],
    )
    assert all("biting frost" not in s.name.lower() for s in opt_la_sups)

    # 5. Chronomancer Arc + Focused Curse on Elemental Weakness -> passes with zero false negatives!
    sorc = gd.find_class("Sorceress")
    chrono = gd.find_ascendancy(sorc, "Chronomancer")
    arc = gd.find_gem("Arc")
    arc_gear = synthesize_gear_plan(
        gd, arc, tier_name=tier.rare_tier, char_level=tier.character_level,
        economy=econ, max_divines=tier.max_divines, ascendancy_name=chrono.name,
    )
    _boost_ring_attributes(arc_gear)
    ew = gd.find_gem("Elemental Weakness")
    fc = gd.find_gem("Focused Curse")
    hc = gd.find_gem("Heightened Curse")
    arc_utils = [{
        "label": "Curse (Elemental Weakness)",
        "enabled": True,
        "includeInFullDPS": False,
        "gems": [
            {"id": ew.id, "name": ew.name, "level": 20, "quality": 20},
            {"id": hc.id, "name": hc.name, "level": 1, "quality": 0},
            {"id": fc.id, "name": fc.name, "level": 1, "quality": 0},
        ],
    }]
    arc_cfg = infer_earned_config(HONEST_BOSS_CONFIG, arc, [], arc_utils, gear=arc_gear)
    spec_arc = _build_spec_dict(
        sorc, chrono, tier.character_level, arc, [gd.find_gem("Controlled Destruction"), gd.find_gem("Rapid Casting II")],
        [], arc_gear, [sorc.start_node_id], {}, 20, 20, arc_cfg, utility_groups=arc_utils, game_data=gd,
    )
    rep_arc = verify_build_spec(worker, gd, spec_arc, arc, tier=tier, inspect_roundtrip_xml=True)
    assert rep_arc.valid, f"Chronomancer Arc + Focused Curse falsely rejected: {rep_arc.hard_violations}"
    assert rep_arc.xml_roundtrip_ok


def test_bidirectional_mechanics_learner_contracts_and_feedback(env_v2, tmp_path: Path) -> None:
    gd, _, _ = env_v2

    td_raw = str(gd.uniques_by_name["The Three Dragons"]["raw"])
    td_c = infer_unique_footprint_contracts("The Three Dragons", td_raw, "Helmet")
    td_occ, td_en, td_dis = td_c["occupied_slots"], td_c["enables_mechanics"], td_c["disables_mechanics"]
    assert td_occ == ("Helmet",)
    assert "cold_freeze" in td_dis
    assert "lightning_freeze" in td_en

    bor_raw = str(gd.uniques_by_name["The Bringer of Rain"]["raw"])
    bor_c = infer_unique_footprint_contracts("The Bringer of Rain", bor_raw, "Helmet")
    bor_occ, bor_dis = bor_c["occupied_slots"], bor_c["disables_mechanics"]
    assert set(bor_occ) == {"Helmet", "Body Armour"}
    assert "body_armour_spirit" in bor_dis

    b_cold_freeze = MechanismBrick(
        id="off_frag_permafrost",
        name="Fragmentation Rounds + Permafrost Bolts",
        category="offense",
        kind="primer_payoff_pair",
        dps_mult=2.5,
        ehp_mult=1.0,
        synergy_ratio=2.5,
        net_return_score=80.0,
        footprint=ResourceFootprint(socket_groups=1, requires_mechanics=("cold_freeze",)),
    )
    b_three_dragons = MechanismBrick(
        id="u_three_dragons",
        name="The Three Dragons",
        category="utility",
        kind="unique_ailment_shift",
        dps_mult=1.2,
        ehp_mult=1.0,
        synergy_ratio=1.2,
        net_return_score=25.0,
        locked_uniques=["The Three Dragons"],
        footprint=ResourceFootprint(occupied_slots=td_occ, enables_mechanics=td_en, disables_mechanics=td_dis),
    )
    b_light_freeze = MechanismBrick(
        id="off_galv_freeze",
        name="Galvanic Shards Lightning Freeze",
        category="offense",
        kind="ailment_conversion",
        dps_mult=1.8,
        ehp_mult=1.0,
        synergy_ratio=1.8,
        net_return_score=60.0,
        footprint=ResourceFootprint(requires_mechanics=("lightning_freeze",)),
    )
    b_chest = MechanismBrick(
        id="def_hyrri",
        name="Hyrri's Ire",
        category="defense",
        kind="unique_chest",
        dps_mult=1.1,
        ehp_mult=1.3,
        synergy_ratio=1.3,
        net_return_score=40.0,
        locked_uniques=["Hyrri's Ire"],
        footprint=ResourceFootprint(occupied_slots=("Body Armour",)),
    )
    b_bor = MechanismBrick(
        id="off_bor",
        name="The Bringer of Rain",
        category="offense",
        kind="unique_helm",
        dps_mult=1.4,
        ehp_mult=0.9,
        synergy_ratio=1.3,
        net_return_score=45.0,
        locked_uniques=["The Bringer of Rain"],
        footprint=ResourceFootprint(occupied_slots=bor_occ, disables_mechanics=bor_dis),
    )

    ok_cf, reason_cf = are_bricks_composable([b_cold_freeze, b_three_dragons])
    assert not ok_cf and reason_cf == "mechanic_contract_conflict:cold_freeze"
    ok_lf, _ = are_bricks_composable([b_light_freeze, b_three_dragons])
    assert ok_lf
    ok_bor, reason_bor = are_bricks_composable([b_bor, b_chest])
    assert not ok_bor and "slot_collision:Body Armour" in reason_bor

    # Runtime verifier conflict & verified exploit seed harvest round-trip
    record_verifier_conflict(
        "Deadeye",
        "Fragmentation Rounds",
        ["The Three Dragons"],
        ["unearned_condition:conditionEnemyFrozen"],
        seed_id="bad_seed_01",
        cache_dir=tmp_path,
    )
    hid = harvest_verified_exploit_seed(
        "Ranger",
        "Deadeye",
        "Galvanic Shards",
        locked_uniques=["The Three Dragons"],
        offense_profile="elemental_hit",
        defense_profile="life_evasion",
        dps_lift=1.62,
        ehp_lift=1.05,
        estimated_divines=2.5,
        cache_dir=tmp_path,
    )
    assert hid is not None
    fb = load_verifier_feedback(cache_dir=tmp_path)
    assert "bad_seed_01" in fb["blocked_seed_ids"]
    assert ["deadeye", "fragmentation rounds", "the three dragons"] in fb["conflict_triples"]
    assert any(s.get("id") == hid for s in fb["harvested_seeds"])


def test_full_episode_evicts_poisoned_parent_repairs_attributes_and_roundtrips_xml(env_v2) -> None:
    gd, econ, worker = env_v2
    ranger = gd.find_class("Ranger")
    poisoned_parent = {
        "archetype_key": "Deadeye::Fragmentation Rounds",
        "budget_tier": "endgame",
        "equipped_uniques": [{"name": "The Three Dragons", "slot": "Helmet", "base": "Solid Mask", "divines": 1.0}],
        "offense_profile": "elemental_hit",
        "defense_profile": "life_evasion",
        "supports": [],
        "main_nodes": [],
    }
    task = {
        "ep_idx": 1,
        "arm_key": "Deadeye::Fragmentation Rounds",
        "class_id": ranger.id,
        "ascendancy_name": "Deadeye",
        "main_skill": "Fragmentation Rounds",
        "budget_name": "endgame",
        "mode": "seeded",
        "tree_iterations": 10,
        "is_finals_polish": False,
        "is_stage1_screen": False,
        "enable_uniques": True,
        "enable_weapon_sets": False,
        "enable_crossover": False,
        "strict_single_hit": False,
        "one_button": False,
        "playstyle": "softcore",
        "char_level_override": 95,
        "seed": 101,
        "economy": econ.to_dict(),
        "cache_dir": str(CACHE_DIR),
        "parent": poisoned_parent,
        "crossover_donor_nodes": None,
        "blueprint": None,
    }
    res = _execute_episode_core(worker, gd, task)
    entry = ArchiveEntry.from_dict(res["entry"])
    assert entry.verified is True, f"Episode failed verifier: {entry.verification_violations}"
    assert entry.verification_violations == []
    assert "The Three Dragons" not in {u.get("name") for u in entry.equipped_uniques}
    assert entry.combo_partner == "Permafrost Bolts"
    assert entry.partner_lift_pct is not None and entry.partner_lift_pct > 100.0

    # Reconstruct strictly from ArchiveEntry (site_exporter parity) and run full verifier + XML round-trip!
    recon_spec, _, _, _ = _reconstruct_spec_and_gear(
        gd, econ, entry, "endgame", False, eval_stats=None, include_exports=True
    )
    rep = verify_build_spec(
        worker, gd, recon_spec, gd.find_gem("Fragmentation Rounds"),
        tier=BUDGET_TIERS["endgame"], run_partner_ablation=True, inspect_roundtrip_xml=True,
    )
    assert rep.valid, f"Reconstructed ArchiveEntry failed verification: {rep.hard_violations}"
    assert rep.xml_roundtrip_ok
    assert rep.dropped_slots == []
    assert rep.dropped_nodes == []


def test_full_catalog_spectre_support_joint_discovery_and_hotfix9_invariants(env_v2) -> None:
    from poe2_engine.optimizer import optimize_captured_minion_and_supports

    gd, econ, worker = env_v2
    tier = BUDGET_TIERS["endgame"]

    # 1. Catalog completeness & upstream attackTime=0 PoB2 bug exclusion
    assert len(gd.spectres) >= 500, f"Expected full SpectreList.txt catalog (>=500), got {len(gd.spectres)}"
    assert all(s.attack_time > 0.05 for s in gd.spectres)
    assert all(not s.is_unique_boss for s in gd.spectres)
    tc_entries = [s for s in gd.spectres if s.name == "Terracotta Soldier"]
    assert tc_entries and tc_entries[0].id == "Metadata/Monsters/TerracottaGuardians/TerracottaGuardianSceptre"
    assert tc_entries[0].spectre_reservation == 53.0

    # 2. Joint Spectre x 5-Link Support + Matched Curse discovery at exact Spirit-legal army counts
    witch = gd.find_class("Witch")
    infernalist = gd.find_ascendancy(witch, "Infernalist")
    spec_gem = gd.find_gem("Summon Spectre")
    sp_gear = synthesize_gear_plan(
        gd, spec_gem, tier_name=tier.rare_tier, char_level=tier.character_level,
        economy=econ, max_divines=tier.max_divines, ascendancy_name=infernalist.name,
    )
    _boost_ring_attributes(sp_gear)
    sp_gear.skill_minion_id = tc_entries[0].id
    sp_spirits = _pick_spirit_gems(
        gd, spec_gem, max_spirit=100, defense_profile=sp_gear.defense_profile,
        weapon_type=sp_gear.weapon_type, offense_profile=sp_gear.offense_profile, gear=sp_gear,
    )
    sp_utils = _pick_utility_skill_groups(
        gd, spec_gem, gem_level=tier.gem_level, gem_quality=tier.gem_quality,
        spirit_gems=sp_spirits, max_spirit=100, weapon_type=sp_gear.weapon_type,
        offense_profile=sp_gear.offense_profile, ascendancy_name=infernalist.name,
    )
    win_cm, win_sups, win_cnt, win_utils, win_ev, board = optimize_captured_minion_and_supports(
        worker, gd, witch, infernalist, tier.character_level, spec_gem,
        [], sp_spirits, sp_gear, [witch.start_node_id], {}, tier,
        config=dict(HONEST_BOSS_CONFIG), utility_groups=sp_utils,
        top_k_finalists=6, full_catalog=True,
    )
    assert win_cm is not None and win_ev is not None and win_ev.ok
    assert len(board) >= 5
    assert len(win_sups) >= 4
    assert win_cnt >= 1
    assert win_ev.stats.spirit_unreserved >= -1e-4

    # Verify full Spectre build passes PoB2-Witnessed Mechanical Verifier + XML round-trip!
    full_sp_spec = _build_spec_dict(
        witch, infernalist, tier.character_level, spec_gem, win_sups, sp_spirits, sp_gear,
        [witch.start_node_id], {}, tier.gem_level, tier.gem_quality, dict(HONEST_BOSS_CONFIG),
        utility_groups=win_utils, game_data=gd, main_count=win_cnt,
    )
    rep_sp = verify_build_spec(worker, gd, full_sp_spec, spec_gem, tier=tier, inspect_roundtrip_xml=True)
    assert rep_sp.valid, f"Jointly discovered Spectre x Support build failed verifier: {rep_sp.hard_violations}"
    assert rep_sp.xml_roundtrip_ok

    # Reject bogus/unlisted Spectre ID
    bad_sp_spec = copy.deepcopy(full_sp_spec)
    bad_sp_spec["skills"][0]["skillMinion"] = "Metadata/Monsters/LeagueAncestral/StandaloneNgamahu/FirebreatherStandalone"
    bad_sp_spec["skills"][0]["gems"][0]["skillMinion"] = "Metadata/Monsters/LeagueAncestral/StandaloneNgamahu/FirebreatherStandalone"
    rep_bad_sp = verify_build_spec(worker, gd, bad_sp_spec, spec_gem, tier=tier)
    assert not rep_bad_sp.valid
    assert any(v.startswith("invalid_captured_minion_or_zero_attack_time:") for v in rep_bad_sp.hard_violations)

    # 3. PoE2 1.0.0 Hotfix 9 Compliance Invariants
    ranger = gd.find_class("Ranger")
    deadeye = gd.find_ascendancy(ranger, "Deadeye")
    frag = gd.find_gem("Fragmentation Rounds")
    frag_gear = synthesize_gear_plan(
        gd, frag, tier_name=tier.rare_tier, char_level=tier.character_level,
        economy=econ, max_divines=tier.max_divines, ascendancy_name=deadeye.name,
    )
    _boost_ring_attributes(frag_gear)
    frag_inflated = _build_spec_dict(
        ranger, deadeye, tier.character_level, frag, [gd.find_gem("Concentrated Area")], [], frag_gear,
        [ranger.start_node_id], {}, tier.gem_level, tier.gem_quality, dict(HONEST_BOSS_CONFIG),
        utility_groups=[], game_data=gd, main_count=2,
    )
    rep_hf9_frag = verify_build_spec(worker, gd, frag_inflated, frag, tier=tier)
    assert not rep_hf9_frag.valid
    assert "hotfix9_fragmentation_multi_explosion_count" in rep_hf9_frag.hard_violations

    tshot = gd.find_gem("Tornado Shot")
    bow_gear = synthesize_gear_plan(
        gd, tshot, tier_name=tier.rare_tier, char_level=tier.character_level,
        economy=econ, max_divines=tier.max_divines, ascendancy_name=deadeye.name,
    )
    _boost_ring_attributes(bow_gear)
    ts_ret_spec = _build_spec_dict(
        ranger, deadeye, tier.character_level, tshot, [gd.find_gem("Breachlord's Amalgam")], [], bow_gear,
        [ranger.start_node_id], {}, tier.gem_level, tier.gem_quality, dict(HONEST_BOSS_CONFIG),
        utility_groups=[], game_data=gd, main_count=1,
    )
    rep_hf9_ts = verify_build_spec(worker, gd, ts_ret_spec, tshot, tier=tier)
    assert not rep_hf9_ts.valid
    assert "hotfix9_tornado_returning_projectiles_zero_damage" in rep_hf9_ts.hard_violations

