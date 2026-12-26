"""Tests for Arch-5 native Rust/GPU coupled multi-layer beam (`poe2_search` C-ABI)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from poe2_engine import gpu_megabatch, native_search
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker

_REPO_ROOT = Path(__file__).resolve().parents[1]
ENTRIES_PATH = Path(
    os.environ.get("POE2_BENCH_ENTRIES_JSONL")
    or next(
        (p / "build/phase-a2-defects/release/v335/control/entries.jsonl" for p in (_REPO_ROOT, *_REPO_ROOT.parents)
         if (p / "build/phase-a2-defects/release/v335/control/entries.jsonl").is_file()),
        _REPO_ROOT / "build/phase-a2-defects/release/v335/control/entries.jsonl",
    )
)


def test_native_search_api_available():
    assert isinstance(native_search.is_available(), bool)


def test_map_slot_source_ids_and_negate_raw_mods_eliminate_double_counting():
    snap = {
        "sourceNames": [
            "Base",
            "Item:1:Engine Weapon, Honed Dagger",
            "Item:2:Body Armour",
            "Item:3:Engine Chest, Vile Robe",
            "Item:4:Engine Ring I, Prismatic Ring",
            "Item:5:Engine Jewel, Emerald",
            "Tree:12345",
        ],
    }
    spec = {
        "items": [
            {"slot": "Weapon 1", "raw": "Rarity: RARE\nEngine Weapon\nHoned Dagger\nImplicits: 0"},
            {"slot": "Weapon 1 Swap", "raw": "Rarity: RARE\nEngine Weapon\nHoned Dagger\nImplicits: 0"},
            {"slot": "Body Armour", "raw": "Rarity: RARE\nEngine Chest\nVile Robe\nImplicits: 0"},
            {"slot": "Ring 1", "raw": "Rarity: RARE\nEngine Ring I\nPrismatic Ring\nImplicits: 0"},
        ],
        "jewelTemplate": "Rarity: RARE\nEngine Jewel\nEmerald\nImplicits: 0",
    }
    mapped = native_search._map_slot_source_ids(snap, spec)
    assert mapped["Weapon 1"] == [1]
    assert mapped["Body Armour"] == [2, 3]
    assert mapped["Ring 1"] == [4]
    assert mapped["Unique Jewel"] == [5]

    neg_mods, unsup = native_search._negate_raw_mods([
        {"s": 10, "t": 0, "v": 100.0, "f": 0, "k": 0},  # BASE -> -100
        {"s": 11, "t": 1, "v": 25.0, "f": 0, "k": 0},   # INC  -> -25
        {"s": 12, "t": 2, "v": 25.0, "f": 0, "k": 0},   # MORE +25% -> -20% (1/1.25 - 1)
    ])
    assert not unsup
    assert neg_mods[0]["v"] == pytest.approx(-100.0)
    assert neg_mods[1]["v"] == pytest.approx(-25.0)
    assert neg_mods[2]["v"] == pytest.approx(-20.0)

    bad_neg, bad_unsup = native_search._negate_raw_mods([{"s": 1, "t": 4, "v": True}])
    assert bad_unsup is True and bad_neg == []


def test_static_node_cache_remaps_stat_ids_across_snapshots():
    class _FakeWorker:
        tree_version = "1_0"

        def __init__(self) -> None:
            self.calls: list[tuple[object, object]] = []

        def export_moddb_snapshot(self, include_nodes=None, include_candidate_mod_lines=None):
            self.calls.append((include_nodes, include_candidate_mod_lines))
            if len(self.calls) == 1:
                return {
                    "ok": True,
                    "statNames": ["Life", "Damage", "CritChance"],
                    "sourceNames": ["Base"],
                    "playerMods": [],
                    "skillMods": [],
                    "enemyMods": [],
                    "skillMeta": {},
                    "baseline": {},
                    "candidateNodes": {
                        "101": {
                            "id": 101,
                            "name": "Test Notable",
                            "type": "Notable",
                            "isNotable": True,
                            "mods": [{"s": 2, "t": 1, "v": 30.0, "f": 0, "k": 0}],  # CritChance at idx 2
                        }
                    },
                    "candidateMods": [
                        {
                            "line": "+50 to maximum Life",
                            "unsupported": False,
                            "mods": [{"s": 0, "t": 0, "v": 50.0, "f": 0, "k": 0}],
                        }
                    ],
                }
            # Second build has DIFFERENT statNames order AND lacks "CritChance" initially!
            return {
                "ok": True,
                "statNames": ["Damage", "Life"],
                "sourceNames": ["Base"],
                "playerMods": [],
                "skillMods": [],
                "enemyMods": [],
                "skillMeta": {},
                "baseline": {},
            }

    fw = _FakeWorker()
    native_search.clear_static_node_cache(fw)
    try:
        # Cold call fetches node 101 and line "+50 to maximum Life".
        s1, _rs1, hit1 = native_search._export_snapshot_with_cache(
            fw, [101], ["+50 to maximum Life"], use_static_node_cache=True,
        )
        assert hit1 is False
        assert fw.calls[0] == ([101], ["+50 to maximum Life"])
        assert "101" in s1["candidateNodes"]

        # Warm call passes include_nodes=None and include_candidate_mod_lines=None, and remaps stat IDs!
        s2, _rs2, hit2 = native_search._export_snapshot_with_cache(
            fw, [101], ["+50 to maximum Life"], use_static_node_cache=True,
        )
        assert hit2 is True
        assert fw.calls[1] == (None, None)
        # "Life" moved from 0 -> 1, and "CritChance" was appended at index 2!
        assert s2["statNames"][1] == "Life"
        assert s2["statNames"][2] == "CritChance"
        assert s2["candidateNodes"]["101"]["mods"][0]["s"] == 2
        assert s2["candidateMods"][0]["mods"][0]["s"] == 1
    finally:
        native_search.clear_static_node_cache(fw)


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
    not (native_search.is_available() and ENTRIES_PATH.is_file() and os.environ.get("POE2_POB_ROOT")),
    reason="Requires compiled poe2_accel.dll with poe2_search, live PoB2 Preview, and v335 control entries",
)
def test_static_node_cache_speedup_and_archive_threshold_gate():
    rows = [json.loads(line) for line in ENTRIES_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    gd = load_game_data()
    w = PoBWorker()
    native_search.clear_static_node_cache(w)
    try:
        # 1. Cold call with impossible archive threshold -> caches static nodes AND skips certification!
        res_cold = native_search.run_native_search_and_certify(
            w, gd, rows[31],
            backend="rust-native",
            beam_width=8,
            rounds=2,
            max_unique_pairs=16,
            use_static_node_cache=True,
            min_screen_fitness=1e9,
            seed=50000,
        )
        assert res_cold.certified_skipped is True
        assert res_cold.certify_ms == 0.0
        assert res_cold.baseline_reprice_ms == 0.0
        assert res_cold.finalist_certify_ms == 0.0
        assert res_cold.static_node_cache_hit is False
        assert not any(f.verified for f in res_cold.finalists)

        # 2. Warm 2nd call hits static passive-tree cache and cuts snapshot_ms dramatically!
        res_warm = native_search.run_native_search_and_certify(
            w, gd, rows[31],
            backend="rust-native",
            beam_width=8,
            rounds=2,
            max_unique_pairs=16,
            use_static_node_cache=True,
            min_screen_fitness=1e9,
            seed=50000,
        )
        assert res_warm.certified_skipped is True
        assert res_warm.certify_ms == 0.0
        assert res_warm.static_node_cache_hit is True
        assert res_warm.snapshot_ms < res_cold.snapshot_ms
        assert res_warm.snapshot_ms < 45.0
    finally:
        native_search.clear_static_node_cache(w)
        w.close()


@pytest.mark.skipif(
    not (native_search.is_available() and ENTRIES_PATH.is_file() and os.environ.get("POE2_POB_ROOT")),
    reason="Requires compiled poe2_accel.dll with poe2_search, live PoB2 Preview, and v335 control entries",
)
def test_advise_next_upgrades_entry_and_xml_roundtrip():
    rows = [json.loads(line) for line in ENTRIES_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    gd = load_game_data()
    w = PoBWorker()
    try:
        # 1. Advise directly from an archive entry (idx=31 Oil Barrage).
        adv = native_search.advise_next_upgrades(
            w, gd, rows[31],
            backend="rust-native",
            playstyle="softcore",
            top_n=5,
            verify_top_k=3,
            seed=50000,
        )
        assert adv["ok"] is True
        assert adv["baseline"]["dps"] > 0.0
        assert adv["baseline"]["ehp"] > 0.0
        assert adv["upgrades"], "Expected at least one ranked upgrade recommendation"
        top = adv["upgrades"][0]
        assert top["verified"] is True
        assert top["dps_gain_pct"] > 5.0
        assert top["value_per_divine"] > 0.0
        assert (top["xml_dps_drift_pct"] or 0.0) < 1e-4
        assert (top["xml_ehp_drift_pct"] or 0.0) < 1e-4

        # 2. Advise directly from exported PoB2 XML text (warm static cache!).
        from poe2_engine import economy, trainer
        from poe2_engine.archive_reprice import restore_priced_build

        eco = economy.load_economy_snapshot(allow_network=False)
        ed = rows[31].get("entry", rows[31])
        b = restore_priced_build(w, gd, eco, trainer.ArchiveEntry.from_dict(ed))
        ev_base = w.evaluate_spec(dict(b.spec, includeExports=True, includeGroupWitness=False))
        assert ev_base.ok and ev_base.pob_xml

        # Also verify expanded affix + rune pool covers weapon/armour runes & defensive suffixes.
        aff_cands = native_search._collect_affix_candidates(gd, b.spec, "endgame", ev_base=ev_base)
        items_by_slot = {it["slot"]: it["raw"] for it in b.spec["items"]}
        rune_swaps = [c for c in aff_cands if native_search._is_rune_swap(items_by_slot.get(c[1], ""), c[4])]
        assert rune_swaps, "Expected legal weapon/armour rune swap candidates"

        adv_xml = native_search.advise_next_upgrades(
            w, gd, ev_base.pob_xml,
            backend="rust-native",
            playstyle="softcore",
            top_n=5,
            verify_top_k=2,
            seed=50000,
        )
        assert adv_xml["ok"] is True
        assert adv_xml["static_node_cache_hit"] is True
        assert adv_xml["timing_ms"]["search_ms"] < 500.0
        assert adv_xml["baseline"]["dps"] > 0.0
        assert isinstance(adv_xml["upgrades"], list)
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
