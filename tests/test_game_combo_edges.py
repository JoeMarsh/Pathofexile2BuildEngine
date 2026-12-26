"""Unit & SQLite integration tests for `game_combo_edges.py` (Component 2C)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from poe2_engine.data_extractor import GameData, load_game_data
from poe2_engine.game_combo_edges import (
    MechanicEdge,
    extract_all_mechanic_edges,
    extract_conversion_ailment_edges,
    extract_energy_meta_edges,
    extract_frenzy_consumer_skills,
    extract_skill_granting_edges,
    resolve_edge_tier,
)
from poe2_engine.game_index import GameIndex
from poe2_engine.mechanic_primitives import InteractionRegistry, load_verified_interactions

import os
from poe2_engine.game_combo_edges import default_game_combo_db_path

_SQLITE_ENV = os.environ.get("POE2_GAME_INDEX_DB") or os.environ.get("POE2_GAME_INDEX")
SQLITE_DB_PATH = Path(_SQLITE_ENV) if _SQLITE_ENV else (default_game_combo_db_path() or Path("__missing_game_index__.sqlite"))
HAS_SQLITE_DB = SQLITE_DB_PATH.is_file()


@pytest.fixture(scope="module")
def game_data() -> GameData:
    return load_game_data()


@pytest.fixture(scope="module")
def registry() -> InteractionRegistry:
    return load_verified_interactions()


def _registry_with_status(reg: InteractionRegistry, rule_id: str, new_status: str) -> InteractionRegistry:
    orig = reg.get(rule_id)
    assert orig is not None, f"Rule {rule_id!r} missing from verified_interactions.json"
    updated = replace(orig, status=new_status, credit_blockers=())
    return InteractionRegistry(
        schema_version=reg.schema_version,
        game_patch=reg.game_patch,
        interactions=tuple(updated if it.id == rule_id else it for it in reg.interactions),
        by_id={**reg.by_id, rule_id: updated},
    )


# ---------------------------------------------------------------------------
# 1. Positive Controls — Both SQLite & Graceful Fallback (`db_path=None`)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "use_sqlite",
    [
        pytest.param(True, marks=pytest.mark.skipif(not HAS_SQLITE_DB, reason="game-27643583.sqlite absent")),
        pytest.param(False, id="fallback_no_sqlite"),
    ],
)
def test_energy_meta_positive_and_negative_controls(game_data: GameData, use_sqlite: bool):
    db = SQLITE_DB_PATH if use_sqlite else None
    edges = extract_energy_meta_edges(game_data, db_path=db)
    assert len(edges) > 20

    # Positive control: CoEA + Comet and CoC + Comet are Tier 1 via `energy_triggered_spell`
    coea_comet = [
        e for e in edges
        if e.kind == "ailment_crit_to_energy_meta"
        and e.bridge_name == "Cast on Elemental Ailment"
        and e.target_name == "Comet"
    ]
    assert coea_comet, "Expected Cast on Elemental Ailment -> Comet edges"
    assert all(e.tier == 1 and e.rule_ids == ("energy_triggered_spell",) for e in coea_comet)
    assert any(e.source_name == "Spark" for e in coea_comet), "Spark must appear as a top CoEA driver"
    assert all(e.metadata["payload_cast_time_ms"] >= 2000 for e in coea_comet)
    assert all(e.metadata["payload_is_pob_supported"] is True for e in coea_comet)
    if use_sqlite:
        assert all(e.metadata["source_backend"] == "sqlite" for e in coea_comet)
        assert any("energy" in s for s in coea_comet[0].stat_ids)
    else:
        assert all(e.metadata["source_backend"] == "game_data" for e in coea_comet)

    coc_comet = [
        e for e in edges
        if e.bridge_name == "Cast on Critical" and e.target_name == "Comet"
    ]
    assert coc_comet
    assert all(e.tier == 1 and e.rule_ids == ("energy_triggered_spell",) for e in coc_comet)

    # Negative control: non-CoEA/CoC Energy hosts (e.g. Elemental Invocation) MUST be Tier 2
    other_hosts = [e for e in edges if e.bridge_name not in ("Cast on Elemental Ailment", "Cast on Critical")]
    assert other_hosts, "Expected non-verified Energy Meta hosts such as Elemental Invocation"
    assert all(e.tier == 2 for e in other_hosts)
    assert any(e.bridge_name == "Elemental Invocation" for e in other_hosts)
    if use_sqlite:
        fsoh = [e for e in other_hosts if e.bridge_name == "Fire Spell on Hit"]
        assert fsoh and all(e.rule_ids == ("fire_spell_on_hit_trigger_credit",) and e.tier == 2 for e in fsoh)


@pytest.mark.parametrize(
    "use_sqlite",
    [
        pytest.param(True, marks=pytest.mark.skipif(not HAS_SQLITE_DB, reason="game-27643583.sqlite absent")),
        pytest.param(False, id="fallback_no_sqlite"),
    ],
)
def test_conversion_ailment_positive_and_negative_controls(game_data: GameData, use_sqlite: bool):
    db = SQLITE_DB_PATH if use_sqlite else None
    edges = extract_conversion_ailment_edges(game_data, db_path=db)
    assert len(edges) > 40

    # Positive controls: Blackflame Covenant, Call of the Brotherhood, The Three Dragons, Original Sin
    by_source: dict[str, list[MechanicEdge]] = {}
    for e in edges:
        by_source.setdefault(e.source_name, []).append(e)

    for required_enabler in ("Blackflame Covenant", "Call of the Brotherhood", "The Three Dragons", "Original Sin"):
        assert required_enabler in by_source, f"Missing conversion enabler {required_enabler!r}"
        t1_edges = [e for e in by_source[required_enabler] if e.tier == 1]
        assert t1_edges, f"Expected Tier-1 edges for {required_enabler!r}"

    # Blackflame Covenant converts Fire Spells -> Chaos + Chaos Ignite, compatible skills must be Fire Spells
    bfc_t1 = [e for e in by_source["Blackflame Covenant"] if e.tier == 1]
    assert all(e.source_kind == "keystone" for e in bfc_t1)
    assert any(e.target_name == "chaos_ignite" for e in bfc_t1)
    for e in bfc_t1:
        compat = e.metadata.get("compatible_skills") or ()
        assert compat, "Blackflame Covenant must link compatible fire spells"
        for sk_name in compat:
            sk_gem = game_data.gems_by_name[sk_name]
            assert "fire" in sk_gem.tags and "spell" in sk_gem.tags
    if use_sqlite:
        assert any("keystone_fire_spells_become_chaos_spells" in e.stat_ids for e in bfc_t1)

    # Call of the Brotherhood converts Lightning -> Cold, unlocking Freeze/Chill + CoEA
    cotb_t1 = [e for e in by_source["Call of the Brotherhood"] if e.tier == 1]
    assert any(e.target_name == "freeze" for e in cotb_t1)
    assert any(e.target_name == "Cast on Elemental Ailment" and e.rule_ids == ("energy_triggered_spell",) for e in cotb_t1)
    if use_sqlite:
        assert any("non_skill_base_lightning_damage_%_to_convert_to_cold" in e.stat_ids for e in cotb_t1)

    # The Three Dragons unlocks Shock (from Fire), Ignite (from Cold), Freeze (from Lightning)
    ttd_ailments = {e.target_name for e in by_source["The Three Dragons"] if e.target_kind == "ailment"}
    assert {"shock", "ignite", "freeze"} <= ttd_ailments

    # Original Sin converts Elemental -> Chaos (unlocking Poison)
    osin_t1 = [e for e in by_source["Original Sin"] if e.tier == 1]
    assert any(e.target_name == "poison" for e in osin_t1)
    if use_sqlite:
        assert any("non_skill_base_elemental_damage_%_to_convert_to_chaos" in e.stat_ids for e in osin_t1)

    # Negative control: infusion consumer edges MUST be Tier 2 (`infusion_remnant_supply_rates`)
    infusion_edges = [e for e in edges if e.target_kind == "infusion"]
    assert infusion_edges, "Expected infusion consumer edges on elemental conversions"
    assert all(e.tier == 2 and "infusion_remnant_supply_rates" in e.rule_ids for e in infusion_edges)


@pytest.mark.parametrize(
    "use_sqlite",
    [
        pytest.param(True, marks=pytest.mark.skipif(not HAS_SQLITE_DB, reason="game-27643583.sqlite absent")),
        pytest.param(False, id="fallback_no_sqlite"),
    ],
)
def test_skill_granting_all_three_sources_and_registry_gating(game_data: GameData, use_sqlite: bool):
    db = SQLITE_DB_PATH if use_sqlite else None
    edges = extract_skill_granting_edges(game_data, db_path=db)

    sup_edges = [e for e in edges if e.kind == "skill_granting_support"]
    asc_edges = [e for e in edges if e.kind == "skill_granting_ascendancy"]
    item_edges = [e for e in edges if e.kind == "skill_granting_item"]
    assert len(sup_edges) >= 50
    assert len(asc_edges) >= 50
    assert len(item_edges) >= 50

    # Positive control (a): Doedre's Undoing -> Dark Consequences (`doedre_toads`, Tier 1)
    doedre = [e for e in sup_edges if e.source_name == "Doedre's Undoing"]
    assert len(doedre) == 1
    assert doedre[0].bridge_name == "Dark Consequences"
    assert doedre[0].tier == 1
    assert doedre[0].rule_ids == ("doedre_toads",)
    # Host skills must be actual castable curses (not Meta/Blasphemy!)
    assert "Despair" in doedre[0].metadata["compatible_host_skills"]
    assert "Blasphemy" not in doedre[0].metadata["compatible_host_skills"]

    # Positive control (b): Imminent Doom -> Doom Blast (`doom_blast_on_recast`, Tier 1)
    imminent = [e for e in sup_edges if e.source_name == "Imminent Doom"]
    assert len(imminent) == 1
    assert imminent[0].bridge_name == "Doom Blast"
    assert imminent[0].tier == 1
    assert imminent[0].rule_ids == ("doom_blast_on_recast",)

    # Positive control (c): Herald of the Dreamer -> Herald of Chayula + Blade Vortex (Tier 1)
    hoc_bv = [
        e for e in asc_edges
        if e.source_name == "Herald of the Dreamer"
        and e.bridge_name == "Herald of Chayula"
        and e.target_name == "Blade Vortex"
    ]
    assert len(hoc_bv) == 1
    assert hoc_bv[0].tier == 1
    assert hoc_bv[0].rule_ids == ("blade_vortex_herald_of_chayula_decay",)

    # Positive control: Ethereal Knives + Herald of Chayula is verified Tier 1 (0.25 volley share)
    hoc_ek = [
        e for e in asc_edges
        if e.bridge_name == "Herald of Chayula" and e.target_name == "Ethereal Knives"
    ]
    assert len(hoc_ek) == 1
    assert hoc_ek[0].tier == 1
    assert hoc_ek[0].rule_ids == ("herald_of_chayula_decay_any_attack",)

    # Negative control (a): Herald of Chayula + other uncounted attacks MUST stay Tier 2
    hoc_other = [
        e for e in asc_edges
        if e.bridge_name == "Herald of Chayula" and e.target_name not in ("Blade Vortex", "Ethereal Knives")
    ]
    assert len(hoc_other) >= 1
    assert all(e.tier == 2 and e.rule_ids == ("unregistered_herald_of_chayula_decay_other_attack",) for e in hoc_other)

    # Negative control (b): Elemental Discharge MUST be Tier 2 (`elemental_discharge`)
    ed = [e for e in sup_edges if e.source_name == "Elemental Discharge"]
    assert len(ed) == 1
    assert ed[0].tier == 2
    assert ed[0].rule_ids == ("elemental_discharge",)

    # Negative control (c): Item-granted main skills (e.g. Benevolence -> Tear Through Reality) MUST be Tier 2
    benev = [e for e in item_edges if e.source_name == "Benevolence" and e.bridge_name == "Tear Through Reality"]
    assert len(benev) == 1
    assert benev[0].tier == 2
    assert benev[0].rule_ids == ("item_granted_main_skill",)
    assert all(e.tier >= 2 for e in item_edges), "No item-granted skill may leak Tier-1 credit without a verified item rule"

    # Negative control (d): Unregistered skill-granting supports default to Tier 2 (`unregistered_skill_granting_support:<name>`)
    unreg_sups = [
        e for e in sup_edges
        if e.source_name not in ("Doedre's Undoing", "Imminent Doom", "Elemental Discharge", "Charged Mark")
    ]
    assert len(unreg_sups) >= 40
    assert all(e.tier == 2 for e in unreg_sups)
    assert all(
        e.rule_ids == (f"unregistered_skill_granting_support:{e.source_name}",)
        for e in unreg_sups
        if any(r.startswith("unregistered_") for r in e.rule_ids)
    )


# ---------------------------------------------------------------------------
# 2. Strict Tier-1 / Tier-2 / Tier-3 Isolation in `extract_all_mechanic_edges`
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "use_sqlite",
    [
        pytest.param(True, marks=pytest.mark.skipif(not HAS_SQLITE_DB, reason="game-27643583.sqlite absent")),
        pytest.param(False, id="fallback_no_sqlite"),
    ],
)
def test_extract_all_mechanic_edges_strict_tier_gating(
    game_data: GameData,
    registry: InteractionRegistry,
    use_sqlite: bool,
):
    db = SQLITE_DB_PATH if use_sqlite else None
    official = extract_all_mechanic_edges(game_data, db_path=db, include_experimental=False, registry=registry)
    experimental = extract_all_mechanic_edges(game_data, db_path=db, include_experimental=True, registry=registry)

    assert len(official) > 100
    assert len(experimental) > len(official)

    # Official: strictly Tier 1 ONLY (Ethereal Knives is verified; other uncounted attacks stay Tier 2)
    assert all(e.tier == 1 for e in official)
    assert not any("elemental_discharge" in e.rule_ids for e in official)
    assert not any("item_granted_main_skill" in e.rule_ids for e in official)
    assert all(
        e.target_name == "Ethereal Knives"
        for e in official
        if "herald_of_chayula_decay_any_attack" in e.rule_ids
    )
    assert not any(any(r.startswith("unregistered_") for r in e.rule_ids) for e in official)

    # Experimental: includes Tier 1 and Tier 2, NEVER Tier 3
    assert all(e.tier in (1, 2) for e in experimental)
    assert any("elemental_discharge" in e.rule_ids and e.tier == 2 for e in experimental)
    assert any("item_granted_main_skill" in e.rule_ids and e.tier == 2 for e in experimental)
    assert any("unregistered_herald_of_chayula_decay_other_attack" in e.rule_ids and e.tier == 2 for e in experimental)
    assert any(any(r.startswith("unregistered_skill_granting_support:") for r in e.rule_ids) for e in experimental)


def test_disproved_rules_always_excluded_even_when_experimental(
    game_data: GameData,
    registry: InteractionRegistry,
):
    # Direct resolve_edge_tier check on an existing Tier-3 disproved rule
    disproved_edge = MechanicEdge(
        kind="conversion_to_ailment_consumer",
        source_kind="skill",
        source_name="Shield Wall",
        bridge_name="slam_shatter",
        target_kind="skill",
        target_name="Sunder",
        rule_ids=("shield_wall_multi_segment_shotgun",),
    )
    tier, rids = resolve_edge_tier(disproved_edge, registry)
    assert tier == 3
    assert rids == ("shield_wall_multi_segment_shotgun",)

    # Flipping Doedre's Undoing (`doedre_toads`) & `energy_triggered_spell` to `disproved`
    # MUST exclude them completely even when `include_experimental=True`!
    reg_disproved = _registry_with_status(registry, "doedre_toads", "disproved")
    reg_disproved = _registry_with_status(reg_disproved, "energy_triggered_spell", "disproved")

    exp = extract_all_mechanic_edges(game_data, db_path=None, include_experimental=True, registry=reg_disproved)
    assert not any("doedre_toads" in e.rule_ids for e in exp)
    assert not any(e.source_name == "Doedre's Undoing" for e in exp)
    assert not any("energy_triggered_spell" in e.rule_ids for e in exp)
    assert all(e.tier in (1, 2) for e in exp)


def test_promoting_tier2_rule_in_test_registry_unlocks_tier1(
    game_data: GameData,
    registry: InteractionRegistry,
):
    """Positive control: `resolve_edge_tier` responds dynamically to registry status (no hardcoded tiers)."""
    ed_edge = MechanicEdge(
        kind="skill_granting_support",
        source_kind="support",
        source_name="Elemental Discharge",
        bridge_name="Elemental Discharge",
        target_kind="support_host_type",
        target_name="Spell+Hit",
    )
    assert resolve_edge_tier(ed_edge, registry) == (2, ("elemental_discharge",))

    reg_promoted = _registry_with_status(registry, "elemental_discharge", "verified")
    assert resolve_edge_tier(ed_edge, reg_promoted) == (1, ("elemental_discharge",))

    off_promoted = extract_all_mechanic_edges(game_data, db_path=None, include_experimental=False, registry=reg_promoted)
    assert any(e.source_name == "Elemental Discharge" and e.tier == 1 for e in off_promoted)


# ---------------------------------------------------------------------------
# 3. Frenzy Consumer Helper & Graceful Missing-Path / GameIndex Handling
# ---------------------------------------------------------------------------


def test_frenzy_consumer_skills_parity_and_missing_db_fallback(game_data: GameData, tmp_path: Path):
    fb_skills = extract_frenzy_consumer_skills(game_data, db_path=None)
    assert len(fb_skills) >= 15
    assert {"Eviscerate", "Spiral Volley", "Glacial Lance", "Lightning Spear"} <= set(fb_skills)

    # Non-existent sqlite path falls back cleanly without raising
    missing_skills = extract_frenzy_consumer_skills(game_data, db_path=tmp_path / "does_not_exist.sqlite")
    assert missing_skills == fb_skills

    if HAS_SQLITE_DB:
        sql_skills = extract_frenzy_consumer_skills(game_data, db_path=SQLITE_DB_PATH)
        assert sql_skills == fb_skills
        # Also works when passed an open GameIndex instance
        with GameIndex(SQLITE_DB_PATH) as gi:
            gi_skills = extract_frenzy_consumer_skills(game_data, db_path=gi)
            assert gi_skills == fb_skills
            gi_edges = extract_energy_meta_edges(game_data, db_path=gi)
            assert any(e.bridge_name == "Cast on Elemental Ailment" and e.target_name == "Comet" for e in gi_edges)
