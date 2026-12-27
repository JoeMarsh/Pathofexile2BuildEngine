"""Regression & integration tests for the 4 shared Top-50 search gap fixes (Radar #1).

Covers:
1. Atomic verified `Doedre's Undoing + Imminent Doom + Spell Cascade` pairing, full link fill,
   and 2nd-curse suppression (with closed-rule negative controls).
2. Filtering zero-official-credit Spirit gems (`Withering Presence` at range, `Attrition`,
   `Overwhelming Presence`, `Blink`, unpaid `Herald of Thunder` / `Herald of Plague`) in
   official Spirit search while preserving close-range/melee and experimental controls.
3. Stat-driven high-tier combat beast recommendation (`Plague Harvester`) and single-companion
   pack-clear coverage (`Wild Protector`, `Tamed Companion`).
4. Legal `Weapon 2` offhand enforcement (no unjustified `empty_offhand=True`), verified
   `Herald of Chayula` Stage-1 seeding for both `Blade Vortex` and `Ethereal Knives`, and
   sustained recovery (`Vitality Siphon`, Life Regen, ES Recharge, `Vitality II`, clear skill)
   on `Blood Mage` / `es_hybrid` casters.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import replace

import networkx as nx
import pytest

from poe2_engine import official_credit, toads
from poe2_engine.affix_witness import audit_generated_rare_items
from poe2_engine.combat_mechanics import companions
from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import is_high_tier_combat_beast, load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.gear import ensure_legal_offhand, synthesize_gear_plan
from poe2_engine.mechanic_primitives import load_verified_interactions
from poe2_engine.optimizer import (
    _build_spec_dict,
    _pick_spirit_gems,
    _pick_utility_skill_groups,
    _spirit_gem_zero_official_credit,
    candidate_captured_minions,
    companion_clear_candidates,
    enumerate_archetypes,
    infer_earned_config,
    optimize_spirit_gems,
    optimize_support_gems,
)
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.scoring import score_evaluation
from poe2_engine.sim import _skill_coverage_factor
from poe2_engine.stage1_packages import generate_stage1_packages
from poe2_engine.uniques import format_unique_for_pob


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


@pytest.fixture(scope="module")
def eco():
    return load_economy_snapshot()


@pytest.fixture(scope="module")
def worker():
    with closing(PoBWorker()) as w:
        yield w


# ---------------------------------------------------------------------------
# Fix 1: Atomic Verified Doedre's Undoing + Imminent Doom + Spell Cascade
# ---------------------------------------------------------------------------


def test_toads_atomic_doom_links_and_closed_rule_negative_control(gd, eco, monkeypatch):
    despair = gd.find_gem("Despair")
    overab = gd.support_gems_by_name.get("Overabundance I") or gd.support_gems_by_name.get("Overabundance II")
    imminent = gd.support_gems_by_name["Imminent Doom"]

    # Verified open rule: atomic 3-link prefix, Overabundance excluded, Stage-1 fills all 5 slots
    linked = [s.name for s in toads.with_support(gd, despair, [overab] if overab else [], 5)]
    assert linked[:3] == [toads.SUPPORT, *toads.DOOM_LINKS]
    assert not any("overabundance" in n.lower() for n in linked)
    assert toads.forbids_other_curses(despair) is True

    # Small socket cap (slots=2): never leave Imminent Doom orphaned without Spell Cascade
    small = [s.name for s in toads.with_support(gd, despair, [imminent], 2)]
    assert small == [toads.SUPPORT]

    archs = enumerate_archetypes(gd, all_skills=True)
    pkgs = generate_stage1_packages(gd, archs, eco, "endgame", experimental_search=False)
    toad_pkgs = [p for p in pkgs if "doedre_toads" in p.rule_ids]
    assert toad_pkgs
    for p in toad_pkgs:
        assert len(p.locked_supports) == BUDGET_TIERS["endgame"].support_slots
        assert p.locked_supports[:3] == (toads.SUPPORT, *toads.DOOM_LINKS)
        assert not any("overabundance" in s.lower() for s in p.locked_supports)

    # Negative control: closing doom_blast_on_recast drops Doom links, prevents orphan Imminent Doom,
    # and stops suppressing 2nd curses (zero unverified credit).
    real_status = official_credit.status_of
    reg = load_verified_interactions()
    closed_row = replace(reg.get(toads.DOOM_RULE), status="unverified_hypothesis", credit_blockers=())
    monkeypatch.setattr(
        official_credit,
        "status_of",
        lambda r: (closed_row, "unverified_hypothesis") if r == toads.DOOM_RULE else real_status(r),
    )
    closed_links = [s.name for s in toads.with_support(gd, despair, [imminent], 5)]
    assert closed_links == [toads.SUPPORT]
    assert toads.forbids_other_curses(despair) is False


def test_toads_suppresses_second_curse_and_preserves_5link_in_live_pob(gd, worker):
    despair = gd.find_gem("Despair")
    cls = gd.find_class("Witch")
    asc = gd.find_ascendancy(cls, "Infernalist")
    tier = BUDGET_TIERS["endgame"]

    # Utility selection must not emit any second curse (manual or Blasphemy) in 2-button or 1-button modes
    for one_btn in (False, True):
        utils = _pick_utility_skill_groups(
            gd, despair, gem_level=20, gem_quality=20, ascendancy_name="Infernalist",
            one_button=one_btn, exact_unreserved_spirit=120,
        )
        util_gem_names = {
            str(gm.get("name", "")).strip().lower()
            for grp in utils
            for gm in (grp.get("gems") or ())
        }
        assert not (util_gem_names & toads.CURSE_NAMES), f"2nd curse leaked (one_button={one_btn}): {util_gem_names}"
        if not one_btn:
            clear_grps = [grp for grp in utils if str(grp.get("label", "")).startswith("Clear (")]
            assert clear_grps, "Expected a fast AoE Clear skill for Despair toads"
            assert clear_grps[0]["gems"][0]["name"].lower() != "contagion"

    # Live PoB2: even if a caller injects a conflicting Temporal Chains curse, _build_spec_dict strips it,
    # Phase-2 mana repair NEVER drops Imminent Doom or Spell Cascade, and all 5 slots are filled.
    boots = next(u for u in gd.uniques if u["name"] == toads.BOOTS)
    gear_base = synthesize_gear_plan(gd, despair, tier_name="endgame", char_level=95, ascendancy_name="Infernalist")
    gear_ws = replace(
        gear_base,
        items=[({"slot": "Boots", "raw": format_unique_for_pob(boots["raw"])} if it["slot"] == "Boots" else it) for it in gear_base.items],
    )
    tc = gd.find_gem("Temporal Chains")
    bad_utils = [{
        "label": "Curse (Temporal Chains)",
        "enabled": True,
        "includeInFullDPS": False,
        "gems": [{"id": tc.id, "name": tc.name, "level": 20, "quality": 20}],
    }]
    sups_ws, ev_ws = optimize_support_gems(
        worker, gd, cls, asc, 95, despair, [], gear_ws, [], {}, tier,
        max_supports=tier.support_slots, utility_groups=bad_utils,
    )
    names_ws = [s.name for s in sups_ws]
    assert len(names_ws) == tier.support_slots
    assert names_ws[:3] == [toads.SUPPORT, *toads.DOOM_LINKS]
    assert ev_ws.ok and ev_ws.stats.effective_dps > 20_000.0

    # Even without Windscream boots (0 toad DPS pre-unique), still fills all 5 legal slots with atomic pair
    sups_no_ws, _ = optimize_support_gems(
        worker, gd, cls, asc, 95, despair, [], gear_base, [], {}, tier,
        max_supports=tier.support_slots, utility_groups=[],
    )
    names_no_ws = [s.name for s in sups_no_ws]
    assert len(names_no_ws) == tier.support_slots
    assert names_no_ws[:3] == [toads.SUPPORT, *toads.DOOM_LINKS]


# ---------------------------------------------------------------------------
# Fix 2: Stop Wasting Spirit on Zero-Official-Credit Spirit Gems
# ---------------------------------------------------------------------------


def test_official_spirit_selection_filters_unpaid_zero_credit_gems(gd):
    ranged_cases = [
        ("Infiltrator", "Gas Arrow", "life_evasion", "poison"),
        ("Lich", "Essence Drain", "evasion_es", "chaos_dot"),
        ("Acolyte of Chayula", "Ethereal Knives", "evasion_es", "elemental_hit"),
        ("Blood Mage", "Exsanguinate", "es_hybrid", "hit_crit"),
        ("Infernalist", "Despair", "es_hybrid", "hit_crit"),
    ]
    forbidden_official = {
        "Withering Presence",
        "Attrition",
        "Overwhelming Presence",
        "Blink",
        "Herald of Thunder",
        "Herald of Plague",
    }
    for asc_n, sk_n, dp, op in ranged_cases:
        gem = gd.find_gem(sk_n)
        gear = synthesize_gear_plan(
            gd, gem, tier_name="endgame", char_level=95, ascendancy_name=asc_n,
            defense_profile_override=dp, offense_profile_override=op,
        )
        picked = {
            g.name
            for g in _pick_spirit_gems(
                gd, gem, max_spirit=190, defense_profile=dp,
                weapon_type=gear.weapon_type, offense_profile=op, gear=gear,
                experimental_search=False,
            )
        }
        assert not (picked & forbidden_official), f"{asc_n}::{sk_n} wasted official Spirit on {picked & forbidden_official}"
        assert picked, f"{asc_n}::{sk_n} should still pick verified Spirit gems"
        if sk_n == "Gas Arrow":
            assert "Wind Dancer" not in picked
            assert "Charge Regulation" not in picked
            picked_exp = {
                g.name
                for g in _pick_spirit_gems(
                    gd, gem, max_spirit=190, defense_profile=dp,
                    weapon_type=gear.weapon_type, offense_profile=op, gear=gear,
                    experimental_search=True,
                )
            }
            assert "Wind Dancer" in picked_exp
        if sk_n == "Essence Drain":
            assert "Ghost Dance" in picked or "Convalescence" in picked
        # Zero unverified credit: ranged skills never earn Withered stacks from Withering Presence
        wp_gem = gd.find_gem("Withering Presence")
        assert "multiplierWitheredStackCount" not in infer_earned_config({}, gem, [wp_gem])

    # Positive control: melee Chaos skill inside 4m Presence CAN still use Withering Presence officially
    vs = gd.find_gem("Viper Strike")
    assert _spirit_gem_zero_official_credit("Withering Presence", vs, experimental_search=False) is False

    # Experimental control: experimental_search=True does not block hypothesis gems
    ga = gd.find_gem("Gas Arrow")
    assert _spirit_gem_zero_official_credit("Withering Presence", ga, experimental_search=True) is False
    assert _spirit_gem_zero_official_credit("Overwhelming Presence", ga, experimental_search=True) is False


def test_optimize_spirit_gems_strips_dead_spirits_on_ranged_builds(gd, worker):
    tier = BUDGET_TIERS["endgame"]
    for cls_n, asc_n, sk_n, dp, op in [
        ("Shadow", "Infiltrator", "Gas Arrow", "life_evasion", "poison"),
        ("Witch", "Lich", "Essence Drain", "evasion_es", "chaos_dot"),
    ]:
        cls = gd.find_class(cls_n)
        asc = gd.find_ascendancy(cls, asc_n)
        gem = gd.find_gem(sk_n)
        gear = synthesize_gear_plan(
            gd, gem, tier_name="endgame", char_level=95, ascendancy_name=asc_n,
            defense_profile_override=dp, offense_profile_override=op,
        )
        polluted = [
            gd.find_gem(n)
            for n in ("Withering Presence", "Overwhelming Presence", "Attrition")
            if n in gd.gems_by_name
        ]
        if sk_n == "Gas Arrow" and "Herald of Plague" in gd.gems_by_name:
            polluted.append(gd.find_gem("Herald of Plague"))
        base_spec = _build_spec_dict(
            cls, asc, 95, gem, [], polluted, gear, [], {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd
        )
        ev0 = worker.evaluate_spec(base_spec)
        assert ev0.ok
        sc0 = score_evaluation(ev0, tier, gem, gear.estimated_divines)
        best_sp, ev_best, _, _ = optimize_spirit_gems(
            worker, gd, cls, asc, gem, [], polluted, gear, [], {}, tier, ev0, sc0,
            experimental_search=False,
        )
        best_names = {g.name for g in best_sp}
        assert not (best_names & {"Withering Presence", "Overwhelming Presence", "Attrition", "Herald of Plague", "Herald of Thunder"})
        assert ev_best.ok and ev_best.stats.spirit_unreserved >= 0


# ---------------------------------------------------------------------------
# Fix 3: Companion Beast Selection (Plague Harvester) & Clear Coverage
# ---------------------------------------------------------------------------


def test_high_tier_combat_beasts_recommended_by_stats_including_plague_harvester(gd):
    ph = gd.captured_minions_by_id["Metadata/Monsters/PlagueBringer/PlagueBringer"]
    assert ph.name == "Plague Harvester"
    assert ph.recommended is True
    assert is_high_tier_combat_beast(ph) is True

    # Knight top-24 Tamed Companion pool includes Plague Harvester purely from stat ranking
    tc = gd.find_gem("Tamed Companion")
    kn_pool = candidate_captured_minions(gd, tc, ascendancy_name="Knight", max_candidates=24)
    assert any(b.id == ph.id for b in kn_pool), "Expected Plague Harvester in Knight top-24 beast pool"

    # Negative controls: unviable (no spawn level) and low-tier beasts must NOT be recommended
    unviable = gd.captured_minions_by_id.get(
        "Metadata/Monsters/LeagueExpeditionNew/Expedition2/Fodder/PlagueBringerExpedition"
    )
    if unviable is not None:
        assert unviable.recommended is False
        assert is_high_tier_combat_beast(unviable) is False
    low_tier = gd.captured_minions_by_id.get("Metadata/Monsters/PlagueSwarm/PlagueSwarm")
    if low_tier is not None:
        assert low_tier.recommended is False
        assert is_high_tier_combat_beast(low_tier) is False


def test_single_companion_builds_receive_aoe_army_and_clear_skill(gd, worker):
    for asc_n, sk_n in [("Spirit Walker", "Wild Protector"), ("Knight", "Tamed Companion")]:
        gem = gd.find_gem(sk_n)
        c_cands = companion_clear_candidates(gd, gem, weapon_type="Sceptre", limit=4)
        assert c_cands, f"Expected data-driven clear candidates for {sk_n}"

        utils_2b = _pick_utility_skill_groups(
            gd, gem, gem_level=20, gem_quality=20, ascendancy_name=asc_n, max_spirit=240, one_button=False
        )
        labels = [str(g.get("label", "")) for g in utils_2b]
        assert any(lbl.startswith("Clear (") for lbl in labels), f"Missing Clear group on {asc_n}::{sk_n}: {labels}"
        assert any("Skeletal Arsonist" in lbl for lbl in labels), f"Expected AoE Skeletal Arsonist army on {asc_n}::{sk_n}: {labels}"

        # One-button negative control: zero manual clear buttons
        utils_1b = _pick_utility_skill_groups(
            gd, gem, gem_level=20, gem_quality=20, ascendancy_name=asc_n, max_spirit=240, one_button=True
        )
        assert not any(str(g.get("label", "")).startswith("Clear (") for g in utils_1b)

    # Live PoB2 coverage check: Wild Protector with its Skeletal Arsonist AoE army earns real companion_area > 0 & cov > 1.00
    cls_d = next(c for c in gd.classes.values() if any(a.name == "Spirit Walker" for a in c.ascendancies))
    asc_sw = gd.find_ascendancy(cls_d, "Spirit Walker")
    wp = gd.find_gem("Wild Protector")
    gear_wp = synthesize_gear_plan(gd, wp, tier_name="endgame", char_level=95, ascendancy_name="Spirit Walker")
    u_wp = _pick_utility_skill_groups(gd, wp, gem_level=20, gem_quality=20, ascendancy_name="Spirit Walker", max_spirit=240)
    spec_wp = _build_spec_dict(cls_d, asc_sw, 95, wp, [], [], gear_wp, [], {}, 20, 20, HONEST_BOSS_CONFIG, utility_groups=u_wp, game_data=gd)
    spec_wp["includeGroupWitness"] = True
    ev_wp = worker.evaluate_spec(spec_wp)
    assert ev_wp.ok and ev_wp.stats.spirit_unreserved >= 0
    comp = companions(ev_wp.group_witnesses)
    assert comp and comp["companion_area"] > 0.0 and comp["companion_share"] > 0.0
    st_cov = replace(ev_wp.stats, **comp)
    assert _skill_coverage_factor(wp, st_cov.area_of_effect_mod, st_cov) > 1.0


# ---------------------------------------------------------------------------
# Fix 4: Legal Weapon 2 Offhand, Verified Herald of Chayula & es_hybrid Recovery
# ---------------------------------------------------------------------------


def test_1h_builds_always_equip_legal_weapon2_unless_hollow_palm_2h_or_dance_with_death(gd):
    # 1. Spells & minions NEVER drop Weapon 2 even if empty_offhand=True is passed
    for sk_n, asc_n in [("Exsanguinate", "Blood Mage"), ("Despair", "Infernalist"), ("Wild Protector", "Spirit Walker")]:
        gp = synthesize_gear_plan(
            gd, gd.find_gem(sk_n), tier_name="endgame", char_level=95, ascendancy_name=asc_n, empty_offhand=True
        )
        assert gp.empty_offhand is False
        assert any(it["slot"] == "Weapon 2" for it in gp.items), f"{sk_n} dropped Weapon 2"

    # 2. 1H Dagger Blade Vortex on PoE2 1.0 (no Dance with Death on tree) ALWAYS equips a legal Weapon 2
    #    even if a caller passes empty_offhand=True, AND ensure_legal_offhand / _build_spec_dict repair stripped offhands.
    bv = gd.find_gem("Blade Vortex")
    cls_m = gd.find_class("Monk")
    asc_ac = gd.find_ascendancy(cls_m, "Acolyte of Chayula")
    gp_req_empty = synthesize_gear_plan(
        gd, bv, tier_name="endgame", char_level=95, ascendancy_name="Acolyte of Chayula", empty_offhand=True
    )
    assert gp_req_empty.empty_offhand is False
    assert any(it["slot"] == "Weapon 2" for it in gp_req_empty.items), "Blade Vortex must not drop Weapon 2 on PoE2 1.0"

    # Manually strip Weapon 2 (simulating a stale/broken archive plan) and verify both repair paths restore it
    gp_stripped = replace(
        gp_req_empty,
        empty_offhand=True,
        items=[it for it in gp_req_empty.items if it.get("slot") not in ("Weapon 2", "Weapon 2 Swap")],
    )
    plain_nodes = list(gd.main_graph.nodes)[:15]
    repaired = ensure_legal_offhand(gd, gp_stripped, bv, nodes=plain_nodes, char_level=95, ascendancy_name="Acolyte of Chayula")
    assert repaired.empty_offhand is False
    assert any(it["slot"] == "Weapon 2" for it in repaired.items)

    spec_rep = _build_spec_dict(cls_m, asc_ac, 95, bv, [], [], gp_stripped, plain_nodes, {}, 20, 20, HONEST_BOSS_CONFIG, game_data=gd)
    assert any(it["slot"] == "Weapon 2" for it in spec_rep["items"])

    # Positive control: an explicit empty-offhand enabler item (or keystone when present) preserves empty_offhand=True
    gp_with_enabler = replace(
        gp_stripped,
        items=[*gp_stripped.items, {"slot": "Gloves", "raw": "Rarity: UNIQUE\nTest Buckler Gloves\n25% more Skill Speed with an empty Off-Hand\n"}],
    )
    enabler_kept = ensure_legal_offhand(gd, gp_with_enabler, bv, nodes=plain_nodes, char_level=95, ascendancy_name="Acolyte of Chayula")
    assert enabler_kept.empty_offhand is True
    assert not any(it["slot"] == "Weapon 2" for it in enabler_kept.items)

    # Positive control: Hollow Palm / Unarmed and 2H Crossbow stay without Weapon 2
    hp = synthesize_gear_plan(gd, gd.find_gem("Ice Strike"), tier_name="endgame", char_level=95, force_hollow_palm=True)
    assert not any(it["slot"] == "Weapon 2" for it in hp.items)
    xb = ensure_legal_offhand(
        gd,
        synthesize_gear_plan(gd, gd.find_gem("Permafrost Bolts"), tier_name="endgame", char_level=95),
        gd.find_gem("Permafrost Bolts"),
        nodes=plain_nodes,
    )
    assert not any(it["slot"] == "Weapon 2" for it in xb.items)


def test_stage1_packages_include_verified_herald_of_chayula_for_bv_and_ek_only(gd, eco):
    archs = enumerate_archetypes(gd, all_skills=True)
    pkgs = generate_stage1_packages(gd, archs, eco, "endgame", experimental_search=False)
    hc_pkgs = [p for p in pkgs if p.required_ascendancy_notable == "Herald of the Dreamer"]
    by_skill = {p.main_skill: p for p in hc_pkgs}
    assert {"Blade Vortex", "Ethereal Knives"} <= set(by_skill), f"Missing verified Herald of Chayula seeds: {sorted(by_skill)}"

    bv = by_skill["Blade Vortex"]
    assert bv.tier == 1 and bv.rule_ids == ("blade_vortex_herald_of_chayula_decay",)
    assert bv.weapon_family == "Dagger" and bv.dual_wield is True and bv.to_blueprint_dict()["empty_offhand"] is False
    assert not any("brutality" in s.lower() for s in bv.locked_supports)

    ek = by_skill["Ethereal Knives"]
    assert ek.tier == 1 and ek.rule_ids == ("herald_of_chayula_decay_any_attack",)
    assert ek.weapon_family == "Dagger" and ek.dual_wield is True and ek.to_blueprint_dict()["empty_offhand"] is False
    assert not any("brutality" in s.lower() for s in ek.locked_supports)

    # Negative control: uncounted attacks must NEVER receive Herald of Chayula packages in official mode
    assert not ({"Whirling Blades", "Cyclone", "Ice Shards"} & set(by_skill))


def test_blood_mage_and_es_hybrid_have_legal_sustained_recovery_and_clear(gd, eco, worker):
    cls = gd.find_class("Witch")
    bases_by_name = {b["name"]: b for b in gd.bases}

    # 1. Stage-1 Blood Mage spell packages automatically lock Vitality Siphon (data-driven from tree.json)
    archs = enumerate_archetypes(gd, all_skills=True)
    pkgs = generate_stage1_packages(gd, archs, eco, "endgame", experimental_search=False)
    bm_spell_pkgs = [
        p for p in pkgs
        if p.ascendancy_name == "Blood Mage" and "spell" in set(gd.gems_by_name[p.main_skill].tags)
    ]
    assert bm_spell_pkgs and any(p.required_ascendancy_notable == "Vitality Siphon" for p in bm_spell_pkgs)

    # 2. Live PoB2 + rare affix legality check on Blood Mage::Exsanguinate (with Vitality Siphon) and Infernalist::Despair
    ag_bm = gd.ascendancy_graphs["Blood Mage"]
    asc_bm = gd.find_ascendancy(cls, "Blood Mage")
    bm_nodes = list(dict.fromkeys([
        *nx.shortest_path(ag_bm, asc_bm.start_node_id, 23416),  # Vitality Siphon
        *nx.shortest_path(ag_bm, asc_bm.start_node_id, 26282),  # Blood Barbs (Exsanguinate)
    ]))

    for asc_n, sk_n, nodes in [
        ("Blood Mage", "Exsanguinate", bm_nodes),
        ("Infernalist", "Despair", []),
    ]:
        asc_o = gd.find_ascendancy(cls, asc_n)
        gem = gd.find_gem(sk_n)
        gear = synthesize_gear_plan(gd, gem, tier_name="endgame", char_level=95, ascendancy_name=asc_n)
        assert gear.defense_profile == "es_hybrid"
        recs = audit_generated_rare_items({"items": gear.items}, bases_by_name, include_veiled=True)
        assert not [r for r in recs if r.get("illegal_lines")], f"Illegal rare affix on {asc_n}::{sk_n}"

        sp = _pick_spirit_gems(
            gd, gem, max_spirit=190, defense_profile=gear.defense_profile,
            weapon_type=gear.weapon_type, offense_profile=gear.offense_profile, gear=gear,
        )
        utils = _pick_utility_skill_groups(gd, gem, gem_level=20, gem_quality=20, ascendancy_name=asc_n)
        assert any(str(g.get("label", "")).startswith("Clear (") for g in utils), f"Missing Clear skill on {asc_n}::{sk_n}"

        spec = _build_spec_dict(cls, asc_o, 95, gem, [], sp, gear, nodes, {}, 20, 20, HONEST_BOSS_CONFIG, utility_groups=utils, game_data=gd)
        ev = worker.evaluate_spec(spec)
        assert ev.ok
        st = ev.stats
        assert st.life_regen >= 50.0, f"{asc_n}::{sk_n} missing sustained life_regen: {st.life_regen}"
        assert st.es_recharge_rate >= 200.0, f"{asc_n}::{sk_n} low es_recharge_rate: {st.es_recharge_rate}"
        assert st.fire_res >= 75.0 and st.cold_res >= 75.0 and st.lightning_res >= 75.0
        assert st.spirit_unreserved >= 0
        if asc_n == "Blood Mage":
            assert st.life_leech_rate > 0.0, "Blood Mage Vitality Siphon must yield real Spell Life Leech"
