"""Unit & SQLite integration tests for Component 2C wiring in `combo_discovery.py`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from poe2_engine.combo_discovery import (
    DISCOVERED_COMBOS_EXPERIMENTAL_FILENAME,
    DISCOVERED_COMBOS_FILENAME,
    ComboBlueprint,
    _build_screening_contexts,
    _finding_to_blueprint,
    _generate_candidate_probes,
    _index_candidate_supports,
    _run_probe_chunk,
    load_discovered_combos,
    load_experimental_combos,
    save_discovered_combos,
    save_experimental_combos,
)
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import GameData, load_game_data
from poe2_engine.economy import EconomySnapshot

import os
from poe2_engine.game_combo_edges import default_game_combo_db_path

_SQLITE_ENV = os.environ.get("POE2_GAME_INDEX_DB") or os.environ.get("POE2_GAME_INDEX")
SQLITE_DB_PATH = Path(_SQLITE_ENV) if _SQLITE_ENV else (default_game_combo_db_path() or Path("__missing_game_index__.sqlite"))
HAS_SQLITE_DB = SQLITE_DB_PATH.is_file()


@pytest.fixture(scope="module")
def game_data() -> GameData:
    return load_game_data()


@pytest.fixture(scope="module")
def economy() -> EconomySnapshot:
    return EconomySnapshot(league="Standard", fetched_at=0.0)


# ---------------------------------------------------------------------------
# 1. ComboBlueprint Backward Compatibility & Strict Persistence Isolation
# ---------------------------------------------------------------------------


def test_combo_blueprint_backward_compatible_roundtrip():
    # Legacy JSON payload (without the 5 new Component 2C fields) loads with safe defaults
    legacy = {
        "id": "combo_legacy_1",
        "label": "Archmage + Eldritch Battery",
        "ascendancy_name": "Stormweaver",
        "main_skill": "Spark",
        "locked_keystones": ["Eldritch Battery"],
        "synergy_ratio": 1.45,
        "dps_lift": 1.60,
    }
    bp_legacy = ComboBlueprint.from_dict(legacy)
    assert bp_legacy.trigger_host == ""
    assert bp_legacy.trigger_payload == ""
    assert bp_legacy.required_ascendancy_notable == ""
    assert bp_legacy.rule_ids == []
    assert bp_legacy.rule_tier == 1

    # Modern payload with all 5 new fields round-trips cleanly through to_dict / from_dict / to_badge_dict
    bp = ComboBlueprint(
        id="combo_coea_comet",
        label="Cast on Elemental Ailment + Comet",
        ascendancy_name="Stormweaver",
        main_skill="Spark",
        trigger_host="Cast on Elemental Ailment",
        trigger_payload="Comet",
        required_ascendancy_notable="",
        rule_ids=["energy_triggered_spell"],
        rule_tier=1,
        synergy_ratio=1.85,
        dps_lift=1.85,
    )
    d = bp.to_dict()
    assert d["trigger_host"] == "Cast on Elemental Ailment"
    assert d["trigger_payload"] == "Comet"
    assert d["rule_ids"] == ["energy_triggered_spell"]
    assert d["rule_tier"] == 1
    bp2 = ComboBlueprint.from_dict(d)
    assert bp2.trigger_host == bp.trigger_host
    assert bp2.trigger_payload == bp.trigger_payload
    assert bp2.rule_ids == bp.rule_ids
    assert bp2.rule_tier == 1

    badge = bp.to_badge_dict()
    assert badge["trigger_host"] == "Cast on Elemental Ailment"
    assert badge["trigger_payload"] == "Comet"
    assert badge["rule_tier"] == 1


def test_official_persistence_never_stores_non_tier1_blueprints(tmp_path: Path):
    bp_t1 = ComboBlueprint(
        id="combo_t1",
        label="Doedre's Undoing (Dark Consequences)",
        ascendancy_name="Lich",
        main_skill="Despair",
        locked_supports=["Doedre's Undoing"],
        rule_ids=["doedre_toads"],
        rule_tier=1,
    )
    bp_t2 = ComboBlueprint(
        id="combo_t2",
        label="Elemental Discharge",
        ascendancy_name="Infernalist",
        main_skill="Fireball",
        locked_supports=["Elemental Discharge"],
        rule_ids=["elemental_discharge"],
        rule_tier=2,
    )
    bp_t3 = ComboBlueprint(
        id="combo_t3",
        label="Disproved Shotgun",
        ascendancy_name="Titan",
        main_skill="Shield Wall",
        rule_ids=["shield_wall_multi_segment_shotgun"],
        rule_tier=3,
    )

    off_path = save_discovered_combos([bp_t1, bp_t2, bp_t3], cache_dir=tmp_path, tree_version="1_0")
    assert off_path.name == DISCOVERED_COMBOS_FILENAME
    raw_off = json.loads(off_path.read_text(encoding="utf-8"))
    assert raw_off["count"] == 1
    assert [c["id"] for c in raw_off["combos"]] == ["combo_t1"]

    loaded_off = load_discovered_combos(tmp_path)
    assert [bp.id for bp in loaded_off] == ["combo_t1"]
    assert all(bp.rule_tier == 1 for bp in loaded_off)

    # Experimental persistence saves ONLY Tier-2 (NEVER Tier-1 or Tier-3)
    exp_path = save_experimental_combos([bp_t1, bp_t2, bp_t3], cache_dir=tmp_path, tree_version="1_0")
    assert exp_path.name == DISCOVERED_COMBOS_EXPERIMENTAL_FILENAME
    raw_exp = json.loads(exp_path.read_text(encoding="utf-8"))
    assert raw_exp["count"] == 1
    assert [c["id"] for c in raw_exp["combos"]] == ["combo_t2"]

    loaded_exp = load_experimental_combos(tmp_path)
    assert [bp.id for bp in loaded_exp] == ["combo_t2"]
    assert all(bp.rule_tier == 2 for bp in loaded_exp)


# ---------------------------------------------------------------------------
# 2. Registry-Gated Support Indexing & 3 New Probe Families
# ---------------------------------------------------------------------------


def test_index_candidate_supports_uses_registry_gating(game_data: GameData, economy: EconomySnapshot):
    tier = BUDGET_TIERS["endgame"]
    sup_off = _index_candidate_supports(game_data, economy, tier, include_experimental=False)
    sup_exp = _index_candidate_supports(game_data, economy, tier, include_experimental=True)

    off_names = {s["name"] for s in sup_off}
    exp_names = {s["name"] for s in sup_exp}

    # Verified skill-granting supports enter official pool with rule_tier == 1
    assert "Doedre's Undoing" in off_names
    assert "Imminent Doom" in off_names
    assert all(int(s.get("rule_tier", 1)) == 1 for s in sup_off)

    # Tier-2 & unregistered skill-granting supports are strictly excluded from official pool
    assert "Elemental Discharge" not in off_names
    assert "Mana Flare" not in off_names
    assert "Fiery Death" not in off_names
    assert "Paquate's Pact" not in off_names

    # Experimental pool includes Tier-2 skill-granting supports with rule_tier == 2
    assert "Elemental Discharge" in exp_names
    ed_entry = next(s for s in sup_exp if s["name"] == "Elemental Discharge")
    assert ed_entry["rule_tier"] == 2
    assert ed_entry["rule_ids"] == ["elemental_discharge"]


@pytest.mark.parametrize(
    "use_sqlite",
    [
        pytest.param(True, marks=pytest.mark.skipif(not HAS_SQLITE_DB, reason="game-27643583.sqlite absent")),
        pytest.param(False, id="fallback_no_sqlite"),
    ],
)
def test_generate_candidate_probes_new_families_and_tier_isolation(
    game_data: GameData,
    economy: EconomySnapshot,
    use_sqlite: bool,
):
    tier = BUDGET_TIERS["endgame"]
    db = SQLITE_DB_PATH if use_sqlite else None

    probes_off = _generate_candidate_probes(
        game_data, economy, tier, max_probes=1200, db_path=db, include_experimental=False
    )
    probes_exp = _generate_candidate_probes(
        game_data, economy, tier, max_probes=1200, db_path=db, include_experimental=True
    )

    assert len(probes_off) <= 1200
    assert len(probes_exp) <= 1200

    # All 3 new families are generated without bloating max_probes
    fams_off = {p["family"] for p in probes_off}
    assert {"energy_meta_chain", "conversion_chain", "skill_granting"} <= fams_off

    # Strict official isolation: ZERO Tier-2 or Tier-3 probes when include_experimental=False
    assert all(int(p.get("rule_tier", 1)) == 1 for p in probes_off)
    assert not any(p.get("support_name") == "Elemental Discharge" for p in probes_off)
    assert not any("item_granted_main_skill" in (p.get("rule_ids") or []) for p in probes_off)
    assert not any("unregistered_herald_of_chayula_decay_other_attack" in (p.get("rule_ids") or []) for p in probes_off)
    assert all(
        p.get("skill_name") == "Ethereal Knives"
        for p in probes_off
        if "herald_of_chayula_decay_any_attack" in (p.get("rule_ids") or [])
    )

    # Positive controls present in official probes
    assert any(
        p["family"] == "energy_meta_chain"
        and p["trigger_host"] == "Cast on Elemental Ailment"
        and p["trigger_payload"] == "Comet"
        and p["rule_ids"] == ["energy_triggered_spell"]
        for p in probes_off
    )
    assert any(
        p["family"] == "conversion_chain" and p.get("keystone_name") == "Blackflame Covenant"
        for p in probes_off
    )
    assert any(
        p["family"] == "conversion_chain" and p.get("unique_name") == "Call of the Brotherhood"
        for p in probes_off
    )
    assert any(
        p["family"] == "skill_granting"
        and p.get("support_name") == "Doedre's Undoing"
        and p["rule_ids"] == ["doedre_toads"]
        for p in probes_off
    )
    assert any(
        p["family"] == "skill_granting"
        and p.get("notable_name") == "Herald of the Dreamer"
        and p["skill_name"] == "Blade Vortex"
        and p["rule_ids"] == ["blade_vortex_herald_of_chayula_decay"]
        for p in probes_off
    )

    # Experimental mode unlocks Tier-2 probes while still excluding Tier-3
    assert any(int(p.get("rule_tier", 1)) == 2 for p in probes_exp)
    assert all(int(p.get("rule_tier", 1)) in (1, 2) for p in probes_exp)
    assert any(
        p["family"] == "skill_granting"
        and p.get("rule_tier") == 2
        and (
            "elemental_discharge" in (p.get("rule_ids") or [])
            or "item_granted_main_skill" in (p.get("rule_ids") or [])
            or any(r.startswith("unregistered_skill_granting_support:") for r in (p.get("rule_ids") or []))
        )
        for p in probes_exp
    )


def test_generate_candidate_probes_respects_small_budget(game_data: GameData, economy: EconomySnapshot):
    tier = BUDGET_TIERS["endgame"]
    probes = _generate_candidate_probes(game_data, economy, tier, max_probes=24, db_path=None, include_experimental=False)
    assert len(probes) == 24
    # Even at a tight probe budget, new families still receive representation
    fams = {p["family"] for p in probes}
    assert {"energy_meta_chain", "conversion_chain", "skill_granting"} <= fams


# ---------------------------------------------------------------------------
# 3. Live PoB2 Stage-2 Probing Smoke on New Conversion Chain Probes
# ---------------------------------------------------------------------------


def test_live_pob2_conversion_chain_superadditivity(game_data: GameData, economy: EconomySnapshot):
    """End-to-end Stage-2 check: Blackflame Covenant + Call of the Brotherhood produce verified Tier-1 blueprints."""
    tier = BUDGET_TIERS["endgame"]
    db = SQLITE_DB_PATH if HAS_SQLITE_DB else None
    probes = _generate_candidate_probes(game_data, economy, tier, max_probes=1200, db_path=db, include_experimental=False)

    bfc_probe = next(
        p for p in probes
        if p["family"] == "conversion_chain" and p.get("keystone_name") == "Blackflame Covenant"
    )
    cotb_probe = next(
        p for p in probes
        if p["family"] == "conversion_chain" and p.get("unique_name") == "Call of the Brotherhood"
    )
    chosen = [bfc_probe, cotb_probe]
    ctxs = _build_screening_contexts(game_data, chosen, tier)
    ctxs_str: dict[str, dict] = {}
    valid = []
    for p in chosen:
        ck = (p["ascendancy_name"], p["skill_name"], p["weapon_type"], bool(p.get("empty_offhand")), bool(p.get("giants_blood_shield")))
        ck_s = "|".join(str(x) for x in ck)
        ctxs_str[ck_s] = ctxs[ck]
        valid.append({**p, "context_key": ck_s})

    findings = _run_probe_chunk({
        "probes": valid,
        "contexts": ctxs_str,
        "tier_name": tier.rare_tier,
        "min_synergy": 1.15,
        "spirit_gem_ids": {sg.name: sg.id for sg in game_data.spirit_gems},
    })
    assert len(findings) >= 1, "Expected conversion chain superadditivity hit in live PoB2"
    bps = [_finding_to_blueprint(game_data, f) for f in findings]
    assert all(bp.rule_tier == 1 for bp in bps)
    assert any(
        "Blackflame Covenant" in bp.locked_keystones or "Call of the Brotherhood" in bp.locked_uniques
        for bp in bps
    )
