"""Tests for Component 2B: Atomic Multi-Piece Stage-1 Packages (`stage1_packages.py`).

Verifies data-driven discovery across all 6 package families, strict 3-tier
`verified_interactions.json` gating, SSF/budget/one-button enforcement,
`trainer.py` blueprint schema compatibility, W1 fallback resilience, and speed.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
import time

import pytest

from poe2_engine import energy_trigger, stage1_packages as sp
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data, support_family_keys
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.mechanic_primitives import (
    InteractionRegistry,
    load_verified_interactions,
)
from poe2_engine.mechanism_engine import proposal_rejections
from poe2_engine.optimizer import enumerate_archetypes
from poe2_engine.stage1_packages import (
    STAGE1_FAMILIES,
    Stage1Package,
    generate_stage1_packages,
    resolve_rules_tier,
)


@pytest.fixture(scope="module")
def env():
    gd = load_game_data()
    eco = load_economy_snapshot()
    archs = enumerate_archetypes(gd, all_skills=True)
    reg = load_verified_interactions()
    return gd, eco, archs, reg


@pytest.fixture(scope="module")
def official_endgame(env):
    gd, eco, archs, _ = env
    t0 = time.perf_counter()
    pkgs = generate_stage1_packages(gd, archs, eco, "endgame", experimental_search=False)
    elapsed = time.perf_counter() - t0
    return pkgs, elapsed


@pytest.fixture(scope="module")
def experimental_endgame(env):
    gd, eco, archs, _ = env
    return generate_stage1_packages(gd, archs, eco, "endgame", experimental_search=True)


# ---------------------------------------------------------------------------
# Positive Controls — Pure Data-Driven Discovery Across All 6 Families
# ---------------------------------------------------------------------------


def test_official_endgame_covers_all_six_families_and_runs_fast(official_endgame, env):
    pkgs, cold_elapsed = official_endgame
    gd, eco, archs, _ = env

    assert len(pkgs) > 0
    assert len(pkgs) <= 160
    assert cold_elapsed < 2.0, f"Cold Stage-1 package generation took {cold_elapsed:.3f}s (>= 2.0s)"

    t0 = time.perf_counter()
    warm_pkgs = generate_stage1_packages(gd, archs, eco, "endgame", experimental_search=False)
    warm_elapsed = time.perf_counter() - t0
    assert warm_elapsed < 1.0, f"Warm Stage-1 package generation took {warm_elapsed:.3f}s (>= 1.0s)"
    assert [p.id for p in warm_pkgs] == [p.id for p in pkgs], "Generation must be deterministic"

    by_fam = Counter(p.family for p in pkgs)
    for fam in STAGE1_FAMILIES:
        assert by_fam[fam] > 0, f"Missing packages for family {fam!r}; counts={dict(by_fam)}"


def test_driver_energy_meta_includes_coea_comet_and_staff(official_endgame, env):
    pkgs, _ = official_endgame
    gd, _, _, _ = env

    em_pkgs = [p for p in pkgs if p.family == "driver_energy_meta"]
    coea_comet = [
        p for p in em_pkgs
        if "Cast on Elemental Ailment" in p.locked_spirit_gems and p.trigger_payload == "Comet"
    ]
    assert coea_comet, "Expected verified driver + Cast on Elemental Ailment + Comet packages"
    assert any(p.weapon_family == "Staff" for p in coea_comet), "Expected Staff caster CoEA+Comet package"
    assert any(p.main_skill == "Spark" and p.weapon_family == "Staff" for p in coea_comet), (
        "Expected Spark + CoEA + Comet [Staff] package"
    )

    for p in coea_comet:
        assert p.tier == 1
        assert "energy_triggered_spell" in p.rule_ids
        assert p.trigger_supports, f"Expected energy/damage trigger_supports on {p.label}"
        assert any("energy" in (gd.support_gems_by_name[s].description or "").lower() for s in p.trigger_supports)
        assert not (set(s.lower() for s in p.locked_supports) & energy_trigger.NO_AILMENTS)
        if p.main_skill == "Spark":
            assert not any("ignite" in s.lower() for s in p.locked_supports), (
                f"Lightning Spark driver should not lock Fire Ignite support: {p.locked_supports}"
            )


def test_conversion_ailment_chain_discovers_blackflame_and_three_dragons(official_endgame, env):
    pkgs, _ = official_endgame
    gd, _, _, _ = env

    conv_pkgs = [p for p in pkgs if p.family == "conversion_ailment_chain"]
    assert conv_pkgs

    sources = {x for p in conv_pkgs for x in (*p.locked_uniques, *p.locked_keystones)}
    assert sources & {"Blackflame", "Blackflame Covenant"}, f"Expected Blackflame/Blackflame Covenant in {sorted(sources)}"
    assert "The Three Dragons" in sources, f"Expected The Three Dragons in {sorted(sources)}"

    # Weapon family must never leak armour/accessory slot names (Helmet, Gloves, Ring)
    invalid_weaps = {"Helmet", "Gloves", "Ring", "Boots", "Body Armour", "Amulet", "Belt", "Quiver"}
    for p in conv_pkgs:
        assert p.tier == 1
        assert p.weapon_family not in invalid_weaps, f"Invalid weapon_family={p.weapon_family!r} on {p.label}"
        assert p.offense_profile in ("ignite", "poison", "bleed", "elemental_hit", "hit_crit", "chaos_dot")
        assert len(p.locked_supports) >= 1
        main_gem = gd.gems_by_name[p.main_skill]
        assert "curse" not in set(main_gem.tags), f"Conversion chain must not target non-damaging curse {p.main_skill}"


def test_ailment_dot_core_discovers_ignite_and_poison_with_non_conflicting_supports(official_endgame, env):
    pkgs, _ = official_endgame
    gd, _, _, _ = env

    dot_pkgs = [p for p in pkgs if p.family == "ailment_dot_core"]
    profiles = {p.offense_profile for p in dot_pkgs}
    assert "ignite" in profiles, f"Expected ignite core in {profiles}"
    assert "poison" in profiles, f"Expected poison core in {profiles}"
    assert any(p.partner_skill for p in dot_pkgs), "Expected SynergyGraph debuff/ground partners in ailment_dot_core"

    for p in dot_pkgs:
        assert p.tier == 1
        assert len(p.locked_supports) >= 2
        gem = gd.gems_by_name[p.main_skill]
        seen_fams: set[str] = set()
        for sname in p.locked_supports:
            sup = gd.support_gems_by_name[sname]
            assert gd.can_support_gem(gem, sup), f"{sname} incompatible with {gem.name}"
            fams = support_family_keys(sup)
            assert not (fams & seen_fams), f"Conflicting support families in {p.locked_supports}"
            seen_fams.update(fams)


def test_skill_granting_core_discovers_doedre_toads_and_herald_blade_vortex(official_endgame):
    pkgs, _ = official_endgame
    sg_pkgs = [p for p in pkgs if p.family == "skill_granting_core"]

    toad_pkgs = [p for p in sg_pkgs if "doedre_toads" in p.rule_ids]
    assert toad_pkgs, "Expected verified Doedre's Undoing (doedre_toads) package"
    for p in toad_pkgs:
        assert p.tier == 1
        assert "Doedre's Undoing" in p.locked_supports
        assert "Windscream" in p.locked_uniques
        assert "Imminent Doom" in p.locked_supports and "Spell Cascade" in p.locked_supports
        assert "doom_blast_on_recast" in p.rule_ids

    bv_pkgs = [p for p in sg_pkgs if "blade_vortex_herald_of_chayula_decay" in p.rule_ids]
    assert bv_pkgs, "Expected verified Herald of the Dreamer + Blade Vortex package"
    bv = bv_pkgs[0]
    assert bv.tier == 1
    assert bv.ascendancy_name == "Acolyte of Chayula"
    assert bv.main_skill == "Blade Vortex"
    assert bv.required_ascendancy_notable == "Herald of the Dreamer"
    assert bv.weapon_family == "Dagger"
    assert bv.dual_wield is True


def test_frenzy_refill_core_covers_mandatory_and_optional_frenzy_spenders(official_endgame):
    pkgs, _ = official_endgame
    fr_pkgs = [p for p in pkgs if p.family == "frenzy_refill_core"]
    assert fr_pkgs

    skills = {p.main_skill for p in fr_pkgs}
    assert "Eviscerate" in skills, f"Expected mandatory Frenzy spender Eviscerate in {skills}"
    assert "Spiral Volley" in skills, f"Expected optional Frenzy spender Spiral Volley in {skills}"

    for p in fr_pkgs:
        assert p.tier == 1
        assert p.rule_ids == ("greentusk_pair_refill",)
        assert "Greentusk" in p.locked_uniques
        assert p.partner_skill == "Engage"


def test_companion_codps_core_discovers_spirit_budgeted_tamed_companion(official_endgame):
    pkgs, _ = official_endgame
    comp_pkgs = [p for p in pkgs if p.family == "companion_codps_core"]
    assert comp_pkgs

    assert any(p.ascendancy_name == "Spirit Walker" and p.main_skill == "Wild Protector" for p in comp_pkgs)
    for p in comp_pkgs:
        assert p.tier == 1
        assert "Tamed Companion" in p.locked_spirit_gems
        assert p.partner_skill == ""
        assert p.required_ascendancy_notable


def test_to_blueprint_dict_trainer_compatibility_and_proposal_validation(official_endgame):
    pkgs, _ = official_endgame
    required_keys = {
        "id",
        "label",
        "ascendancy_name",
        "main_skill",
        "weapon_family",
        "dual_wield",
        "offense_profile",
        "defense_profile",
        "locked_uniques",
        "locked_keystones",
        "required_ascendancy_notable",
        "locked_supports",
        "locked_spirit_gems",
        "trigger_payload",
        "trigger_supports",
        "partner_skill",
        "locked_partner_supports",
        "rule_ids",
        "rule_tier",
        "stage1_package_family",
    }
    for p in pkgs:
        bp = p.to_blueprint_dict()
        assert required_keys <= set(bp.keys())
        assert bp["rule_tier"] == 1
        assert bp["stage1_package_family"] == p.family
        assert isinstance(bp["locked_uniques"], list)
        assert isinstance(bp["locked_supports"], list)
        assert isinstance(bp["trigger_supports"], list)
        assert isinstance(bp["rule_ids"], list)
        reasons = proposal_rejections(bp, p.main_skill, p.ascendancy_name, one_button=False)
        assert reasons == [], f"Official package {p.label} rejected by proposal_rejections: {reasons}"


# ---------------------------------------------------------------------------
# Negative Controls — Strict Registry, Tier 2/3, SSF, Budget & One-Button Gates
# ---------------------------------------------------------------------------


def test_official_mode_emits_zero_tier2_packages(official_endgame):
    pkgs, _ = official_endgame
    forbidden_t2 = {
        "elemental_discharge",
        "item_granted_main_skill",
        "unregistered_herald_of_chayula_decay_other_attack",
    }
    for p in pkgs:
        assert p.tier == 1, f"Official mode leaked non-Tier-1 package: {p.label} (tier={p.tier})"
        assert not (set(p.rule_ids) & forbidden_t2), f"Official mode leaked Tier-2 rule: {p.rule_ids}"
        if "herald_of_chayula_decay_any_attack" in p.rule_ids:
            assert p.main_skill == "Ethereal Knives", f"EK decay rule leaked to {p.main_skill}"


def test_experimental_mode_surfaces_tier2_rules_and_tags_them_tier2(experimental_endgame):
    t2_pkgs = [p for p in experimental_endgame if p.tier == 2]
    assert t2_pkgs, "Expected experimental_search=True to surface Tier-2 packages"

    t2_rules = {rid for p in t2_pkgs for rid in p.rule_ids}
    for expected_rule in (
        "elemental_discharge",
        "item_granted_main_skill",
    ):
        assert expected_rule in t2_rules, f"Expected {expected_rule!r} in experimental Tier-2 rules: {sorted(t2_rules)}"

    for p in t2_pkgs:
        assert p.to_blueprint_dict()["rule_tier"] == 2


def test_disproved_tier3_rules_are_always_blocked_even_in_experimental(env):
    gd, eco, archs, reg = env

    # Live disproved rules in verified_interactions.json
    assert resolve_rules_tier(("shield_wall_multi_segment_shotgun",), reg) == 3
    assert resolve_rules_tier(("frost_wall_overkill_trampletoe_herald_of_ash",), reg) == 3

    # Flip verified + hypothesis rules to `disproved` in an isolated cloned registry
    flipped_ids = {"doedre_toads", "elemental_discharge", "greentusk_pair_refill", "item_granted_main_skill"}
    new_items = tuple(
        replace(it, status="disproved") if it.id in flipped_ids else it
        for it in reg.interactions
    )
    patched_reg = InteractionRegistry(
        schema_version=reg.schema_version,
        game_patch=reg.game_patch,
        interactions=new_items,
        by_id={it.id: it for it in new_items},
    )

    for exp_flag in (False, True):
        pkgs = generate_stage1_packages(
            gd,
            archs,
            eco,
            "endgame",
            experimental_search=exp_flag,
            registry=patched_reg,
        )
        for p in pkgs:
            assert not (set(p.rule_ids) & flipped_ids), (
                f"Disproved rule leaked when experimental_search={exp_flag}: {p.label} ({p.rule_ids})"
            )
            assert p.tier in (1, 2)


def test_ssf_skips_all_paid_uniques_and_lineage_supports(env):
    gd, eco, archs, _ = env
    pkgs = generate_stage1_packages(gd, archs, eco, "ssf", experimental_search=True)
    assert pkgs, "SSF should still emit non-unique / keystone / skill packages"

    for p in pkgs:
        assert p.locked_uniques == (), f"SSF leaked unique(s): {p.label} -> {p.locked_uniques}"
        for sname in (*p.locked_supports, *p.trigger_supports, *p.locked_partner_supports):
            assert not gd.support_gems_by_name[sname].is_lineage, (
                f"SSF leaked lineage support {sname!r} on {p.label}"
            )
    assert not any(p.family == "frenzy_refill_core" for p in pkgs), "SSF must not emit Greentusk pair packages"
    assert any(p.family == "conversion_ailment_chain" and p.locked_keystones for p in pkgs), (
        "SSF should still discover keystone conversions like Blackflame Covenant"
    )


def test_budget_cap_respects_max_divines(env):
    from poe2_engine.economy import EconomySnapshot

    gd, eco, archs, _ = env
    tier_ls = BUDGET_TIERS["league_start"]
    # Pin chase-unique prices deterministically so live economy fluctuations do not flake the cap test.
    capped_eco = replace(
        eco,
        unique_prices_divine={
            **eco.unique_prices_divine,
            "Original Sin": 80.0,
            "original sin": 80.0,
            "Greentusk": 20.0,
            "greentusk": 20.0,
        },
    )
    pkgs = generate_stage1_packages(gd, archs, capped_eco, "league_start", experimental_search=False)
    assert pkgs

    for p in pkgs:
        ok, cost = sp._package_cost_divines(p, gd, capped_eco)
        assert ok
        assert cost <= tier_ls.max_divines + 1e-9, (
            f"league_start package {p.label} exceeded budget ({cost:.2f}d > {tier_ls.max_divines:.2f}d)"
        )
    assert not any("Original Sin" in p.locked_uniques for p in pkgs)
    assert not any("Greentusk" in p.locked_uniques for p in pkgs)
    assert not any("Doedre's Undoing" in p.locked_supports for p in pkgs)


def test_one_button_skips_all_two_button_partners(env):
    gd, eco, archs, _ = env
    for exp_flag in (False, True):
        pkgs = generate_stage1_packages(
            gd, archs, eco, "endgame", one_button=True, experimental_search=exp_flag
        )
        assert pkgs
        for p in pkgs:
            assert p.partner_skill == "", f"one_button=True leaked partner_skill on {p.label}: {p.partner_skill}"
            assert p.locked_partner_supports == (), (
                f"one_button=True leaked locked_partner_supports on {p.label}"
            )
            bp = p.to_blueprint_dict()
            if p.tier == 1:
                assert proposal_rejections(bp, p.main_skill, p.ascendancy_name, one_button=True) == []
        # 1-button automated packages remain available
        assert any(p.family == "driver_energy_meta" for p in pkgs)
        assert any(p.family == "companion_codps_core" for p in pkgs)
        assert not any(p.family == "frenzy_refill_core" for p in pkgs)


def test_caps_and_fallback_without_game_combo_edges(env, monkeypatch):
    gd, eco, archs, _ = env

    # Strict max_per_arm & max_total enforcement
    capped = generate_stage1_packages(
        gd, archs, eco, "endgame", max_per_arm=2, max_total=48, experimental_search=False
    )
    assert len(capped) <= 48
    arm_counts = Counter((p.ascendancy_name, p.main_skill) for p in capped)
    assert max(arm_counts.values()) <= 2

    # Fallback path when game_combo_edges is unavailable
    sp._EDGE_CACHE.clear()
    monkeypatch.setattr(sp, "_try_import_game_combo_edges", lambda: None)
    fb_pkgs = generate_stage1_packages(gd, archs, eco, "endgame", experimental_search=False)
    sp._EDGE_CACHE.clear()

    fb_fams = Counter(p.family for p in fb_pkgs)
    for fam in STAGE1_FAMILIES:
        assert fb_fams[fam] > 0, f"Fallback missing family {fam!r}; counts={dict(fb_fams)}"
    assert all(p.tier == 1 for p in fb_pkgs)
