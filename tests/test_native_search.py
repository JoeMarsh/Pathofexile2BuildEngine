"""Tests for Arch-5 native Rust/GPU coupled multi-layer beam (`poe2_search` C-ABI)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from poe2_engine import gpu_megabatch, native_search
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker

ENTRIES_PATH = Path(r"G:\Pathofexile2BuildEngine\build\phase-a2-defects\release\v335\control\entries.jsonl")


def test_native_search_api_available():
    assert isinstance(native_search.is_available(), bool)


def test_apply_finalist_respects_support_family_cap_and_unique_budget():
    from types import SimpleNamespace

    gd = load_game_data()
    sup_a = gd.gems_by_name["Heavy Swing"]
    sup_b = gd.gems_by_name["Heft"]
    sup_c = gd.gems_by_name["Brutality II"]
    base_spec = {
        "nodes": [1, 2],
        "attributeChoices": {},
        "mainSocketGroup": 1,
        "skills": [{
            "gems": [
                {"id": "main", "name": "Oil Barrage", "level": 20, "quality": 20},
                {"id": sup_a.id, "name": sup_a.name, "level": 1, "quality": 0},
                {"id": sup_b.id, "name": sup_b.name, "level": 1, "quality": 0},
                {"id": "s3", "name": "Rapid Attacks II", "level": 1, "quality": 0},
                {"id": "s4", "name": "Elemental Focus", "level": 1, "quality": 0},
                {"id": "s5", "name": "Elemental Armament II", "level": 1, "quality": 0},
            ],
        }],
        "items": [{"slot": "Body Armour", "raw": "Rarity: RARE\nOld\nPlate\n+50 to maximum Life"}],
    }
    u_ok = SimpleNamespace(slot="Body Armour", divine_price=5.0, name="Cheap Unique")
    u_exp = SimpleNamespace(slot="Helmet", divine_price=50.0, name="Expensive Unique")
    fin = native_search.NativeSearchFinalist(
        screen_fitness=10.0, screen_dps=1.0, screen_ehp=1.0,
        screen_map_survival=1.0, screen_boss_kill_rate=1.0,
        added_nodes=[], removed_nodes=[], affix_ids=[],
        support_ids=[1, 2], unique_ids=[1, 2],
    )
    out = native_search._apply_finalist_to_spec(
        base_spec, fin, {}, gd,
        support_table={
            1: (1, sup_a, 0.0, []),  # already socketed
            2: (2, sup_c, 0.0, []),  # new legal support -> replaces slot in 6-link
        },
        unique_table={
            1: (1, u_ok, "Rarity: UNIQUE\nCheap Unique\nGrand Regalia\n+100 to maximum Life", []),
            2: (2, u_exp, "Rarity: UNIQUE\nExpensive Unique\nCrown\n+100 to maximum Life", []),
        },
        remaining_divines=10.0,
    )
    gems = out["skills"][0]["gems"]
    assert len(gems) == 6
    assert any(g["name"] == sup_c.name for g in gems[1:])
    items = {i["slot"]: i["raw"] for i in out["items"]}
    assert "Cheap Unique" in items["Body Armour"]
    assert "Helmet" not in items  # skipped due to remaining_divines=10.0 < 50.0


def test_extract_gpu_calibration_uses_sim_profiles_and_handles_ci_mom():
    from types import SimpleNamespace

    ev_stats = SimpleNamespace(
        mind_over_matter_pct=10.0,
        life=1.0,
        energy_shield=3000.0,
        effective_dps=500_000.0,
        speed=3.0,
        mana_cost=40.0,
        skill_flags={"channel": False},
        mana_per_second_cost=120.0,
        life_regen=0.0,
        life_leech_rate=0.0,
        life_on_hit_rate=0.0,
        es_regen=25.0,
        es_leech_rate=50.0,
        es_recharge_rate=400.0,
        es_recharge_delay=3.5,
        es_recharge_applies_to_es=True,
        mana_leech_rate=20.0,
        mana_on_hit_rate=0.0,
        blood_magic=False,
        has_infernal_flame=False,
        eternal_youth=False,
        chaos_immune=True,
        recovery_flasks={"equipped": True},  # CI with no life flask
        no_life_flask_recovery=False,
        deflect_effect=50.0,
        damage_taken_on_block=0.0,
        cannot_dodge_roll=False,
    )
    snap = {"baseline": {"ChaosInoculation": True, "rawOutputs": {"sharedMindOverMatter": 15, "BasePhysicalDamageReduction": 5}}}
    cal = native_search._extract_gpu_calibration(ev_stats, snap, None, None, "endgame")
    assert cal["hit_phys"] == 640.0
    assert cal["hit_ele"] == 960.0
    assert cal["lf_heal"] == 0.0 and cal["lf_charges"] == 0.0
    assert cal["es_regen_ps"] == 25.0
    assert cal["es_leech_ps"] == 50.0
    assert cal["es_recharge_ps"] == 400.0
    assert cal["es_recharge_delay"] == 3.5
    assert cal["deflect_mult"] == pytest.approx(0.5)
    assert cal["phys_pdr_flat"] == pytest.approx(0.05)
    assert cal["base_mom_frac"] == pytest.approx(0.15)
    assert cal["chaos_immune"] is True


@pytest.mark.skipif(
    not (native_search.is_available() and ENTRIES_PATH.is_file() and os.environ.get("POE2_POB_ROOT")),
    reason="Requires compiled poe2_accel.dll with poe2_search, live PoB2 Preview, and v335 control entries",
)
def test_rust_native_coupled_beam_and_xml_certification():
    rows = [json.loads(line) for line in ENTRIES_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    gd = load_game_data()
    w = PoBWorker()
    try:
        res = native_search.run_native_search_and_certify(
            w, gd, rows[58],
            backend="rust-native",
            beam_width=8,
            rounds=2,
            top_k_certify=2,
            boss_trials=16,
            map_trials=24,
            cert_boss_runs=60,
            cert_map_runs=42,
            seed=50000,
        )
        assert res.evals_calcs > 0 and res.evals_sim > 0
        assert res.rust_search_ms < 5000.0
        assert res.baseline_reprice_ms >= 0.0
        assert res.finalist_certify_ms >= 0.0
        assert res.screen_best_fitness >= res.screen_baseline_fitness - 1e-6
        verified = [f for f in res.finalists if f.verified]
        assert verified, "Expected at least one PoB2-certified finalist"
        for f in verified:
            assert (f.xml_dps_drift_pct or 0.0) == 0.0 or (f.xml_dps_drift_pct or 0.0) < 1e-4
            assert (f.xml_ehp_drift_pct or 0.0) == 0.0 or (f.xml_ehp_drift_pct or 0.0) < 1e-4
            assert isinstance(f.support_ids, list)
            assert isinstance(f.unique_ids, list)

        # Verify skip_baseline_reprice skips baseline reprice cleanly and top_k_certify=1 default holds.
        res_skip = native_search.run_native_search_and_certify(
            w, gd, rows[58],
            backend="rust-native",
            beam_width=8,
            rounds=1,
            skip_baseline_reprice=True,
            boss_trials=16,
            map_trials=24,
            cert_boss_runs=60,
            cert_map_runs=42,
            seed=50000,
        )
        assert res_skip.baseline_reprice_ms == 0.0
        assert res_skip.finalist_certify_ms >= 0.0
        assert sum(1 for f in res_skip.finalists if f.verified) <= 1
    finally:
        w.close()


@pytest.mark.skipif(
    not (
        native_search.is_available()
        and gpu_megabatch.is_available()
        and ENTRIES_PATH.is_file()
        and os.environ.get("POE2_POB_ROOT")
    ),
    reason="Requires poe2_accel.dll + poe2_gpu.dll (RTX 5070 Ti) + live PoB2 Preview + v335 control entries",
)
def test_gpu_megabatch_coupled_beam_and_xml_certification():
    rows = [json.loads(line) for line in ENTRIES_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    gd = load_game_data()
    w = PoBWorker()
    try:
        res = native_search.run_native_search_and_certify(
            w, gd, rows[31],
            backend="gpu-megabatch",
            beam_width=64,
            rounds=2,
            top_k_certify=1,
            gpu_trials_per_build=2040,
            cert_boss_runs=60,
            cert_map_runs=42,
            seed=50000,
        )
        assert res.gpu_calls >= 1
        assert res.evals_calcs > 0 and res.evals_sim > 0
        assert res.baseline_reprice_ms >= 0.0
        assert res.finalist_certify_ms >= 0.0
        assert res.screen_baseline_map_survival > 0.0
        assert res.screen_best_map_survival > 0.0
        verified = [f for f in res.finalists if f.verified]
        assert verified
        for f in verified:
            assert (f.xml_dps_drift_pct or 0.0) == 0.0
            assert (f.xml_ehp_drift_pct or 0.0) == 0.0
            assert isinstance(f.support_ids, list)
            assert isinstance(f.unique_ids, list)
    finally:
        w.close()
