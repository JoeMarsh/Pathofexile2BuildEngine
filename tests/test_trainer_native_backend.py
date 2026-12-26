"""Tests for Arch-5 native search backend plumbing, archive-threshold certification gate,
Cross-Archetype Elite Warm-Start, and #8 Hardcore / Finalist Adversarial Stress Gate.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from typer.testing import CliRunner

from poe2_engine import cli, native_search, trainer, tune_search
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats
from poe2_engine.trainer import ArchiveEntry, MAPElitesArchive, _find_compatible_warm_start_elite


@pytest.fixture(scope="module")
def gd():
    return load_game_data()


def _make_entry(
    asc: str,
    skill: str,
    *,
    cls_id: int = 2,
    cls_name: str = "Ranger",
    fitness: float = 75.0,
    budget_tier: str = "endgame",
    playstyle: str = "softcore",
    verified: bool | None = True,
    hc_stress_passed: bool = True,
    defense_profile: str = "evasion_es",
    weapon_family: str = "",
    main_nodes: list[int] | None = None,
    supports: list[str] | None = None,
    behavior_cell: str = "boss_fast|map_fast|tank_mid",
    one_button: bool = False,
    trial_account: dict | None = None,
) -> ArchiveEntry:
    return ArchiveEntry(
        archetype_key=f"{asc}::{skill}",
        behavior_cell=behavior_cell,
        class_id=cls_id,
        class_name=cls_name,
        ascendancy_id=1,
        ascendancy_name=asc,
        main_skill=skill,
        supports=list(supports if supports is not None else ["Elemental Armament II"]),
        spirit_gems=["Ghost Dance"],
        main_nodes=list(main_nodes if main_nodes is not None else [50459, 1001, 1002]),
        ascendancy_nodes=[3],
        attribute_choices={},
        budget_tier=budget_tier,
        estimated_divines=25.0,
        pob_score=75.0,
        sim_combined=fitness,
        sim_bosser=fitness,
        sim_mapper=fitness,
        sim_tank=fitness,
        effective_dps=300_000.0,
        total_ehp=35_000.0,
        pinnacle_ttk=18.0,
        pinnacle_kill_rate=1.0,
        maps_per_hour=22.0,
        map_survival_rate=1.0,
        fitness=fitness,
        defense_profile=defense_profile,
        weapon_family=weapon_family,
        playstyle=playstyle,
        verified=verified,
        hc_stress_passed=hc_stress_passed,
        one_button=one_button,
        trial_account=trial_account,
    )


# ---------------------------------------------------------------------------
# 1. CLI `--backend` parsing, env var support & clean fallback
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", ("auto", "python", "rust-native", "gpu-megabatch"))
def test_resolve_search_backend_choices_and_env(monkeypatch, backend):
    monkeypatch.setattr(native_search, "is_available", lambda: True)
    assert tune_search.normalize_search_backend(backend) == backend
    eff, req, reason = tune_search.resolve_search_backend(backend)
    assert (eff, req, reason) == (backend, backend, None)

    monkeypatch.setenv("POE2_SEARCH_BACKEND", backend)
    assert tune_search.normalize_search_backend(None) == backend
    assert tune_search.resolve_search_backend(None) == (backend, backend, None)


def test_resolve_search_backend_invalid_and_unavailable_fallback(monkeypatch):
    with pytest.raises(ValueError, match="Unknown search backend"):
        tune_search.normalize_search_backend("bogus-backend")

    monkeypatch.setattr(native_search, "is_available", lambda: False)
    assert tune_search.resolve_search_backend("auto") == ("auto", "auto", None)
    assert tune_search.resolve_search_backend("python") == ("python", "python", None)
    assert tune_search.resolve_search_backend("rust-native") == (
        "python",
        "rust-native",
        "native_search_unavailable",
    )
    assert tune_search.resolve_search_backend("gpu-megabatch") == (
        "python",
        "gpu-megabatch",
        "native_search_unavailable",
    )


def test_cli_backend_parsing_train_train_unified_and_tune(monkeypatch, tmp_path: Path):
    runner = CliRunner()
    captured: list[tuple[str, str | None]] = []

    monkeypatch.setattr(native_search, "is_available", lambda: True)
    monkeypatch.setattr(cli, "load_game_data", lambda *a, **k: NS(tree_version="0.5"))
    monkeypatch.setattr(cli, "load_economy_snapshot", lambda *a, **k: NS())

    # 1) `train --backend ...` + `POE2_SEARCH_BACKEND`
    def fake_train(**kw):
        captured.append(("train", kw.get("backend")))
        return NS(
            episodes_run=0,
            total_archive_episodes=0,
            cells_filled=0,
            archetypes_explored=0,
            top_elites=[],
            export_dir=None,
            elapsed_seconds=0.1,
            workers_used=1,
            discovery={"eligible": 1, "proposals": 1, "cache": {"status": "ok"}},
        )

    monkeypatch.setattr(cli, "train_on_simulator", fake_train)
    for b in ("auto", "python", "rust-native", "gpu-megabatch"):
        r = runner.invoke(cli.app, ["train", "--discovery-only", "--backend", b])
        assert r.exit_code == 0, r.output
    r_env = runner.invoke(cli.app, ["train", "--discovery-only"], env={"POE2_SEARCH_BACKEND": "rust-native"})
    assert r_env.exit_code == 0, r_env.output
    r_bad = runner.invoke(cli.app, ["train", "--discovery-only", "--backend", "invalid-x"])
    assert r_bad.exit_code != 0

    # 2) `train-unified --backend ...`
    monkeypatch.setattr(
        trainer,
        "run_unified_fork_campaign",
        lambda **kw: (captured.append(("train-unified", kw.get("backend"))), {"ok": True})[1],
    )
    r_u = runner.invoke(cli.app, ["train-unified", "--episodes", "12", "--backend", "gpu-megabatch"])
    assert r_u.exit_code == 0, r_u.output

    # 3) `tune --backend ...` + clean fallback when native_search.is_available() is False
    arch_file = tmp_path / "map_elites_endgame.json"
    arch = MAPElitesArchive(path=arch_file)
    seed_entry = _make_entry("Deadeye", "Lightning Arrow", fitness=72.0)
    arch.record(seed_entry)
    arch.save()

    monkeypatch.setattr(cli, "PoBWorker", lambda: NS(close=lambda: None))
    monkeypatch.setattr(
        cli,
        "tune_entry",
        lambda *a, **kw: (
            captured.append(("tune", kw.get("backend"))),
            (seed_entry.to_dict(), {"start": 72.0, "end": 72.0, "seconds": 0.1, "backend": kw.get("backend")}),
        )[1],
    )
    r_t = runner.invoke(cli.app, ["tune", "--archive", str(arch_file), "--backend", "rust-native"])
    assert r_t.exit_code == 0, r_t.output

    # Fallback when native_search is unavailable (Pyodide/WASM / missing DLL)
    monkeypatch.setattr(native_search, "is_available", lambda: False)
    r_fb = runner.invoke(cli.app, ["tune", "--archive", str(arch_file), "--backend", "rust-native"])
    assert r_fb.exit_code == 0, r_fb.output
    assert "falling back cleanly to 'python'" in " ".join(r_fb.output.split())

    assert captured == [
        ("train", "auto"),
        ("train", "python"),
        ("train", "rust-native"),
        ("train", "gpu-megabatch"),
        ("train", "rust-native"),
        ("train-unified", "gpu-megabatch"),
        ("tune", "rust-native"),
        ("tune", "python"),
    ]


# ---------------------------------------------------------------------------
# 2. Archive-threshold certification gate & signature resilience
# ---------------------------------------------------------------------------


def _fake_finalist(
    screen_fitness: float,
    *,
    added_nodes: list[int] | None = None,
    spec: dict | None = None,
    cert_fitness: float | None = None,
) -> native_search.NativeSearchFinalist:
    return native_search.NativeSearchFinalist(
        screen_fitness=screen_fitness,
        screen_dps=400_000.0,
        screen_ehp=40_000.0,
        screen_map_survival=1.0,
        screen_boss_kill_rate=1.0,
        added_nodes=list(added_nodes if added_nodes is not None else [999]),
        removed_nodes=[],
        affix_ids=[],
        spec=spec if spec is not None else {"nodes": [50459, 1001, 999], "items": [], "skills": []},
        cert_fitness=cert_fitness,
    )


def _fake_native_result(
    finalists,
    *,
    screen_best: float,
    screen_base: float = 60.0,
    backend: str = "rust-native",
):
    return native_search.NativeSearchResult(
        backend=backend,
        snapshot_ms=4.0,
        rust_search_ms=22.0,
        certify_ms=0.0,
        total_ms=26.0,
        evals_calcs=500,
        evals_sim=200,
        oracle_traps=0,
        gpu_calls=0,
        gpu_kernel_ms=0.0,
        screen_baseline_fitness=screen_base,
        screen_best_fitness=screen_best,
        screen_baseline_map_survival=0.95,
        screen_best_map_survival=1.0,
        baseline_cert_fitness=60.0,
        baseline_cert_map_survival=0.95,
        best_cert_fitness=60.0,
        best_cert_map_survival=0.95,
        finalists=finalists,
    )


def test_archive_threshold_gate_skips_low_candidates_and_certifies_winners(gd, monkeypatch):
    monkeypatch.setattr(native_search, "is_available", lambda: True)
    raw = _make_entry("Deadeye", "Lightning Arrow", fitness=70.0).to_dict()
    reprice_calls: list[dict] = []
    received_kwargs: list[dict] = []
    current_screen = [60.0, 65.0]  # [screen_base, screen_best]

    # Simulate sibling's updated signature WITH min_screen_fitness + use_static_node_cache
    def fake_run_with_threshold(
        worker,
        game_data,
        raw_entry,
        *,
        backend="rust-native",
        playstyle="softcore",
        rounds=3,
        top_k_certify=1,
        skip_baseline_reprice=False,
        cert_boss_runs=120,
        cert_map_runs=84,
        seed=50000,
        min_screen_fitness=None,
        use_static_node_cache=True,
    ):
        received_kwargs.append({
            "backend": backend,
            "skip_baseline_reprice": skip_baseline_reprice,
            "min_screen_fitness": min_screen_fitness,
            "use_static_node_cache": use_static_node_cache,
        })
        return _fake_native_result(
            [_fake_finalist(current_screen[1])],
            screen_base=current_screen[0],
            screen_best=current_screen[1],
            backend=backend,
        )

    def fake_restore(*a, **k):
        return NS(
            asc=NS(name="Deadeye"),
            tier=NS(max_divines=150.0, is_ssf=False),
            spec={"nodes": [50459, 1001], "items": [], "skills": []},
            encounter=None,
            sim=NS(to_dict=lambda: {"t15_map": {"maps_per_hour": 24.0}}),
        )

    def fake_reprice(worker, game_data, econ, cand_dict, **k):
        reprice_calls.append(cand_dict)
        out = dict(cand_dict, fitness=78.5, verified=True, hc_stress_passed=True)
        return out, {}

    monkeypatch.setattr(native_search, "run_native_search_and_certify", fake_run_with_threshold)
    monkeypatch.setattr(tune_search, "restore_priced_build", fake_restore)
    monkeypatch.setattr(tune_search, "reprice_entry", fake_reprice)
    monkeypatch.setattr(tune_search, "_entry_with", lambda *a: ArchiveEntry.from_dict(raw))

    # Case A: Weak incumbent with tiny screen gain (64.0 + max(4.0, 2.0) = 68.0 < 80.0 - 6.0 = 74.0)
    # -> skips live reprice_entry completely AND never passes raw 74.0 as min_screen_fitness!
    weak_raw = _make_entry("Deadeye", "Lightning Arrow", fitness=64.0).to_dict()
    current_screen[:] = [-150.0, -146.0]
    out_low, meta_low = tune_search.tune_entry(
        NS(), gd, None, weak_raw, seed=1, boss_runs=120, map_runs=84,
        backend="rust-native", archive_best_fitness=80.0, archive_screen_margin=6.0,
    )
    assert reprice_calls == []
    assert meta_low["native_beam"]["skipped_certification"] is True
    assert meta_low["native_beam"]["reason"] == "below_archive_threshold"
    assert received_kwargs[-1]["skip_baseline_reprice"] is True
    assert received_kwargs[-1]["min_screen_fitness"] is None
    assert received_kwargs[-1]["use_static_node_cache"] is True
    assert out_low["fitness"] == 64.0

    # Case A2: Zero native screen gain (even on strong incumbent) -> skips certification cleanly!
    current_screen[:] = [-150.0, -150.0]
    out_flat, meta_flat = tune_search.tune_entry(
        NS(), gd, None, raw, seed=1, boss_runs=120, map_runs=84,
        backend="rust-native", archive_best_fitness=70.0, archive_screen_margin=6.0,
    )
    assert reprice_calls == []
    assert meta_flat["native_beam"]["skipped_certification"] is True
    assert meta_flat["native_beam"]["reason"] == "no_screen_gain"
    assert out_flat["fitness"] == 70.0

    # Case B: Negative Rust-scale winner (-150.0 -> -135.0, +15 native delta) on borderline build
    # (70.0 + 7.5 >= 74.0) -> scale-invariant gate does NOT falsely skip; certifies in live PoB2!
    current_screen[:] = [-150.0, -135.0]
    out_border, meta_border = tune_search.tune_entry(
        NS(), gd, None, raw, seed=1, boss_runs=120, map_runs=84,
        backend="rust-native", archive_best_fitness=80.0, archive_screen_margin=6.0,
    )
    assert len(reprice_calls) == 1
    assert meta_border["native_beam"]["skipped_certification"] is False
    assert meta_border["native_beam"]["certified_count"] == 1
    assert received_kwargs[-1]["min_screen_fitness"] is None
    assert out_border["fitness"] == 78.5 and out_border["verified"] is True

    # Case C: Archive-beating finalist with older signature WITHOUT optional kwargs -> still works!
    reprice_calls.clear()

    def fake_run_legacy_sig(
        worker, game_data, raw_entry, *, backend="rust-native", playstyle="softcore",
        rounds=3, top_k_certify=1, skip_baseline_reprice=False, cert_boss_runs=120, cert_map_runs=84, seed=50000,
    ):
        assert skip_baseline_reprice is True
        return _fake_native_result([_fake_finalist(84.0)], screen_base=60.0, screen_best=84.0, backend=backend)

    monkeypatch.setattr(native_search, "run_native_search_and_certify", fake_run_legacy_sig)
    out_win, meta_win = tune_search.tune_entry(
        NS(), gd, None, raw, seed=1, boss_runs=120, map_runs=84,
        backend="gpu-megabatch", archive_best_fitness=80.0, archive_screen_margin=6.0,
    )
    assert len(reprice_calls) == 1
    assert out_win["fitness"] == 78.5
    assert meta_win["backend"] == "gpu-megabatch"


def test_tune_entry_falls_back_to_python_when_native_unavailable(gd, monkeypatch):
    monkeypatch.setattr(native_search, "is_available", lambda: False)
    raw = _make_entry("Deadeye", "Lightning Arrow", fitness=50.0).to_dict()
    ev = NS(ok=True, stats=BuildStats.from_dict({}))
    b = NS(
        tier=NS(max_divines=150.0, is_ssf=False),
        gem=None,
        asc=NS(name="Deadeye"),
        spec={"nodes": [50459], "items": [], "skills": []},
        encounter=None,
        report=None,
        mult=1.0,
        evaluation=ev,
        sim=NS(to_dict=dict),
    )
    for name, fake in dict(
        restore_priced_build=lambda *a: b,
        reprice_entry=lambda *a, **k: (dict(raw, fitness=50.0, hc_stress_passed=False), None),
        _wither_aura=lambda *a: None,
        _choice_edits=lambda *a: [],
        _affix_edits=lambda *a: [],
        _anoint_edits=lambda *a: [],
        _coin_edits=lambda *a: [],
        _tree_edits=lambda *a: [],
        _support_edits=lambda *a: [],
        _spare_skills=lambda *a: [],
        score_evaluation=lambda *a, **k: NS(overall=50.0, violations=[]),
        shifted=lambda *a: NS(granted=None, simulate=lambda **k: NS(combined_sim_score=50.0, hc_stress=None)),
        scored_evaluation=lambda ev_, *a: (ev_, 1.0),
    ).items():
        monkeypatch.setattr(tune_search, name, fake)

    best, meta = tune_search.tune_entry(
        NS(evaluate_spec=lambda s: ev), gd, None, raw,
        seed=1, boss_runs=1, map_runs=1, backend="rust-native",
    )
    assert best["fitness"] == 50.0
    assert meta["backend"] == "python"
    assert meta["requested_backend"] == "rust-native"
    assert meta["fallback_reason"] == "native_search_unavailable"


# ---------------------------------------------------------------------------
# 3. Cross-Archetype Elite Warm-Start
# ---------------------------------------------------------------------------


def test_warm_start_finds_compatible_and_refuses_incompatible_elites(gd, tmp_path: Path):
    arch = MAPElitesArchive(path=tmp_path / "warm_archive.json")

    # Verified Ranger Bow elite (compatible with Ranger/Huntress Bow skills)
    bow_ranger = _make_entry(
        "Deadeye", "Lightning Arrow", cls_id=2, cls_name="Ranger",
        fitness=82.0, defense_profile="evasion_es",
    )
    # Unverified super-high elite -> MUST NEVER be selected!
    unverified_bow = _make_entry(
        "Pathfinder", "Lightning Arrow", cls_id=2, cls_name="Ranger",
        fitness=99.0, verified=False,
    )
    # Verified Warrior 2H Mace elite -> incompatible weapon AND opposite tree region (22 hops from Ranger/Witch)!
    mace_warrior = _make_entry(
        "Titan", "Earthquake", cls_id=6, cls_name="Warrior",
        fitness=95.0, defense_profile="life_armour", weapon_family="Two Hand Mace",
    )
    # Verified Sorceress CI Lightning Spell elite
    spell_sorc_ci = _make_entry(
        "Stormweaver", "Spark", cls_id=7, cls_name="Sorceress",
        fitness=88.0, defense_profile="ci_es",
    )
    # Verified Sorceress Hybrid Lightning Spell elite (legal for Blood Mage!)
    spell_sorc_hybrid = _make_entry(
        "Chronomancer", "Spark", cls_id=7, cls_name="Sorceress",
        fitness=79.0, defense_profile="es_hybrid",
    )
    # Verified Witch Minion elite
    minion_witch = _make_entry(
        "Infernalist", "Skeletal Arsonist", cls_id=1, cls_name="Witch",
        fitness=91.0, defense_profile="es_hybrid",
    )
    # Verified Monk Quarterstaff elite (adjacent to Ranger, but WRONG weapon family for Bow!)
    qstaff_monk = _make_entry(
        "Invoker", "Tempest Flurry", cls_id=10, cls_name="Monk",
        fitness=90.0, defense_profile="ci_evasion_es", weapon_family="Quarterstaff",
    )

    for e in (bow_ranger, mace_warrior, spell_sorc_ci, spell_sorc_hybrid, minion_witch, qstaff_monk):
        arch.record(e)
    # Directly place unverified entry to prove warm-start ignores it even if present in archive dict
    arch.archetypes[unverified_bow.archetype_key] = unverified_bow

    # 1. Compatible same-class Bow skill -> selects verified Deadeye Lightning Arrow (NOT unverified Pathfinder, NOT Monk Qstaff, NOT Warrior Mace)
    hit_ranger = _find_compatible_warm_start_elite(arch, "Ranger", "Pathfinder", "Ice Shot", "endgame", gd)
    assert hit_ranger is not None and hit_ranger.archetype_key == "Deadeye::Lightning Arrow"

    # 2. Compatible twin-start class (Huntress shares start node 50459 with Ranger) + Bow skill
    hit_huntress = _find_compatible_warm_start_elite(arch, "Huntress", "Amazon", "Ice Shot", "endgame", gd)
    assert hit_huntress is not None and hit_huntress.archetype_key == "Deadeye::Lightning Arrow"

    # 3. Compatible twin-start Spell (Witch/Blood Mage shares start node 54447 with Sorceress):
    #    MUST refuse `ci_es` Stormweaver for Blood Mage and choose `es_hybrid` Chronomancer instead!
    hit_bm = _find_compatible_warm_start_elite(arch, "Witch", "Blood Mage", "Arc", "endgame", gd)
    assert hit_bm is not None and hit_bm.archetype_key == "Chronomancer::Spark"

    # 4. Compatible Sorceress Spell (non-Blood Mage) picks highest-scoring Stormweaver CI Spark
    hit_sorc = _find_compatible_warm_start_elite(arch, "Sorceress", "Disciple of Varashta", "Arc", "endgame", gd)
    assert hit_sorc is not None and hit_sorc.archetype_key == "Stormweaver::Spark"

    # 5. Incompatible weapon / class: Warrior Mace skill finds NO compatible Bow/Spell/Minion/Qstaff elite
    #    (same-archetype Titan::Earthquake excluded; none of the others match Mace + Warrior region)
    miss_mace = _find_compatible_warm_start_elite(arch, "Warrior", "Titan", "Earthquake", "endgame", gd)
    assert miss_mace is None

    # 6. Incompatible delivery family: Spell cannot warm-start Minion, and Bow cannot warm-start Spell
    arch_bow_only = MAPElitesArchive(path=tmp_path / "bow_only.json")
    arch_bow_only.record(bow_ranger)
    assert _find_compatible_warm_start_elite(arch_bow_only, "Witch", "Infernalist", "Skeletal Arsonist", "endgame", gd) is None
    assert _find_compatible_warm_start_elite(arch_bow_only, "Sorceress", "Stormweaver", "Arc", "endgame", gd) is None

    # 7. Distant opposite-tree class refused even for same weapon (Warrior Bow vs Ranger Bow = 22 hops > 14)
    assert _find_compatible_warm_start_elite(arch_bow_only, "Warrior", "Titan", "Ice Shot", "endgame", gd) is None

    # 8. Cold-start exploration share invariant: at least half of episodes remain cold-start!
    assert trainer.WARM_START_USE_PROBABILITY <= 0.50


def test_connected_warm_start_nodes_drops_disconnected_nodes(gd):
    ranger = next(c for c in gd.classes.values() if c.name == "Ranger")
    root = ranger.start_node_id
    nb = next(iter(gd.main_graph.neighbors(root)))
    nb2 = next(n for n in gd.main_graph.neighbors(nb) if n != root)
    warrior = next(c for c in gd.classes.values() if c.name == "Warrior")
    distant = warrior.start_node_id

    connected = trainer._connected_warm_start_nodes(gd, root, [nb, nb2, distant, 99999999], max_passives=50)
    assert nb in connected and nb2 in connected
    assert distant not in connected and 99999999 not in connected


# ---------------------------------------------------------------------------
# 4. #8 Hardcore / Finalist Adversarial Stress Gate
# ---------------------------------------------------------------------------


def _fake_encounter(
    *,
    boss_deathless: float,
    boss_one_shots: int,
    map_deathless: float,
    hc_det_passed: bool = True,
    all_hc_scenarios: bool = True,
    boss_kill_rate: float = 1.0,
):
    calls: list[tuple[int, int, int]] = []

    def simulate(*, seed, boss_runs, map_runs):
        calls.append((seed, boss_runs, map_runs))
        return NS(
            combined_sim_score=85.0,
            pinnacle_boss=NS(
                runs=boss_runs,
                deathless_rate=boss_deathless,
                survival_rate=boss_deathless,
                one_shot_deaths=boss_one_shots,
                kill_rate=boss_kill_rate,
            ),
            t15_map=NS(
                runs=map_runs,
                deathless_rate=map_deathless,
                survival_rate=map_deathless,
                all_hc_scenarios_passed=all_hc_scenarios,
            ),
            hc_stress=NS(passed=hc_det_passed, margin_score=70.0 if hc_det_passed else 10.0),
        )

    return NS(simulate=simulate, calls=calls)


def test_hc_adversarial_stress_gate_rejects_glass_cannon_and_accepts_durable():
    # Brittle lucky-seed glass cannon: suffers one-shots & map deaths across 360 boss / 240 map runs
    glass_enc = _fake_encounter(boss_deathless=0.94, boss_one_shots=4, map_deathless=0.92, hc_det_passed=True)
    res_bad = tune_search.run_finalist_adversarial_stress_gate(glass_enc, playstyle="hardcore")
    assert res_bad["ran"] is True and res_bad["passed"] is False
    assert glass_enc.calls == [(tune_search.ADVERSARIAL_STRESS_SEED, 360, 240)]
    assert any("oneshots" in r for r in res_bad["reasons"])
    assert any("map_deathless" in r for r in res_bad["reasons"])

    # Durable HC tank: 0 one-shots, 100% deathless across 360 boss / 240 map runs, det stress passed
    tank_enc = _fake_encounter(boss_deathless=1.0, boss_one_shots=0, map_deathless=1.0, hc_det_passed=True)
    res_ok = tune_search.run_finalist_adversarial_stress_gate(tank_enc, playstyle="hardcore")
    assert res_ok["ran"] is True and res_ok["passed"] is True
    assert res_ok["reasons"] == []
    assert tank_enc.calls == [(tune_search.ADVERSARIAL_STRESS_SEED, 360, 240)]

    # Top-tier SC finalist stress gate catches catastrophic collapse while accepting healthy SC builds
    sc_collapse = _fake_encounter(boss_deathless=0.5, boss_one_shots=90, map_deathless=0.60, boss_kill_rate=0.40)
    res_sc_bad = tune_search.run_finalist_adversarial_stress_gate(sc_collapse, playstyle="softcore")
    assert res_sc_bad["ran"] is True and res_sc_bad["passed"] is False
    sc_good = _fake_encounter(boss_deathless=0.92, boss_one_shots=5, map_deathless=0.96, boss_kill_rate=0.98)
    res_sc_ok = tune_search.run_finalist_adversarial_stress_gate(sc_good, playstyle="softcore")
    assert res_sc_ok["ran"] is True and res_sc_ok["passed"] is True


def test_hc_adversarial_stress_gate_in_tune_entry_and_archive_record(gd, monkeypatch, tmp_path: Path):
    # 1) Inside tune_entry (`settle`): brittle HC edit is rejected while durable HC edit is kept!
    incumbent = _make_entry("Titan", "Earthquake", cls_id=6, cls_name="Warrior", fitness=70.0, playstyle="hardcore", hc_stress_passed=True)
    base_spec = {"classId": 6, "ascendancyId": 1, "nodes": [47175], "items": [], "skills": []}
    cand_spec = {"classId": 6, "ascendancyId": 1, "nodes": [47175, 2], "items": [], "skills": []}
    ev = NS(ok=True, stats=BuildStats.from_dict({}))

    brittle_enc = _fake_encounter(boss_deathless=0.92, boss_one_shots=3, map_deathless=0.90, hc_det_passed=True)
    durable_enc = _fake_encounter(boss_deathless=1.0, boss_one_shots=0, map_deathless=1.0, hc_det_passed=True)
    active_enc = [brittle_enc]

    def fake_restore(*a):
        return NS(
            tier=NS(max_divines=150.0, is_ssf=False),
            gem=None,
            asc=NS(name="Titan"),
            spec=base_spec,
            encounter=active_enc[0],
            report=None,
            mult=1.0,
            evaluation=ev,
            sim=NS(to_dict=dict),
        )

    reprice_seq = [70.0, 76.0]

    def fake_reprice(*a, **k):
        fit = reprice_seq.pop(0)
        return dict(incumbent.to_dict(), fitness=fit, verified=True, hc_stress_passed=True, trial_account={}), None

    for name, fake in dict(
        restore_priced_build=fake_restore,
        reprice_entry=fake_reprice,
        scored_evaluation=lambda ev_, *a: (ev_, 1.0),
        shifted=lambda *a: NS(
            granted=None,
            simulate=lambda **k: NS(combined_sim_score=76.0, hc_stress=NS(passed=True)),
        ),
        _entry_with=lambda *a: incumbent,
        _wither_aura=lambda *a: None,
        _choice_edits=lambda *a: [("AscA > AscB", cand_spec)],
        _affix_edits=lambda *a: [],
        _anoint_edits=lambda *a: [],
        _coin_edits=lambda *a: [],
        _tree_edits=lambda *a: [],
        _support_edits=lambda *a, **k: [],
        _spare_skills=lambda *a: [],
        score_evaluation=lambda *a, **k: NS(overall=76.0 if active_score_call() > 0 else 70.0, violations=[]),
    ).items():
        monkeypatch.setattr(tune_search, name, fake)

    calls_counter = [0]

    def active_score_call():
        v = calls_counter[0]
        calls_counter[0] += 1
        return v

    # Brittle lucky-seed edit fails 360-boss/240-map adversarial stress -> rejected, incumbent kept!
    out_brittle, meta_brittle = tune_search.tune_entry(
        NS(evaluate_spec=lambda s: ev), gd, None, incumbent.to_dict(),
        seed=1, boss_runs=120, map_runs=84, depth=0, archive_best_fitness=70.0,
    )
    assert out_brittle["fitness"] == 70.0
    assert meta_brittle["rounds"][0]["status"] == "rejected:hc_adversarial_stress"
    assert len(brittle_enc.calls) == 1 and brittle_enc.calls[0][1:] == (360, 240)

    # Durable HC edit passes 360-boss/240-map adversarial stress -> kept!
    reprice_seq[:] = [70.0, 76.0]
    calls_counter[0] = 0
    active_enc[0] = durable_enc
    out_durable, meta_durable = tune_search.tune_entry(
        NS(evaluate_spec=lambda s: ev), gd, None, incumbent.to_dict(),
        seed=1, boss_runs=120, map_runs=84, depth=0, archive_best_fitness=70.0,
    )
    assert out_durable["fitness"] == 76.0
    assert meta_durable["rounds"][0]["status"] == "kept"
    assert len(durable_enc.calls) == 1 and durable_enc.calls[0][1:] == (360, 240)

    # 2) Inside MAPElitesArchive.record: entry with failed adversarial_stress is refused from HC archive!
    hc_arch = MAPElitesArchive(path=tmp_path / "hc_archive.json")
    rejected_hc = replace(
        incumbent,
        fitness=88.0,
        hc_stress_passed=False,
        trial_account={"adversarial_stress": {"ran": True, "passed": False, "reasons": ["hc_boss_oneshots:2/360"]}},
    )
    assert hc_arch.record(rejected_hc) == (False, False)
    assert not hc_arch.archetypes and not hc_arch.cells

    accepted_hc = replace(
        incumbent,
        fitness=82.0,
        hc_stress_passed=True,
        trial_account={"adversarial_stress": {"ran": True, "passed": True, "reasons": []}},
    )
    assert hc_arch.record(accepted_hc) == (True, True)
    assert hc_arch.archetypes[accepted_hc.archetype_key].fitness == 82.0

    # 3) Zero inner-loop cost: non-winning HC episode does NOT trigger adversarial stress gate!
    loser = replace(incumbent, fitness=65.0)
    task_with_bar = {
        "archive_best_fitness": 82.0,
        "archive_cell_best_by_cell": {loser.behavior_cell: 82.0},
        "archive_incumbent_hc_passed": True,
        "is_finals_polish": False,
    }
    assert trainer._should_gate_episode_adversarial_stress(loser, task_with_bar) is False
    winner = replace(incumbent, fitness=84.0)
    assert trainer._should_gate_episode_adversarial_stress(winner, task_with_bar) is True


def test_tune_loadout_forwards_backend_and_archive_threshold(gd, monkeypatch):
    parent = _make_entry("Deadeye", "Lightning Arrow", fitness=72.0, trial_account=None).to_dict()
    seen: list[dict] = []

    def fake_tune_entry(worker, game_data, econ, raw, **kw):
        seen.append(kw)
        return dict(raw, fitness=72.0), {"sim": {"t15_map": {"maps_per_hour": 22.0}}, "backend": kw.get("backend")}

    monkeypatch.setattr(tune_search, "tune_entry", fake_tune_entry)
    res = trainer._tune_loadout(
        NS(),
        gd,
        {
            "parent": parent,
            "economy": {"league": "Standard", "divine_in_exalts": 100.0, "unique_prices_divine": {}, "source": "test"},
            "tune": {"depth": 0},
            "search_backend": "rust-native",
            "archive_best_fitness": 79.5,
        },
    )
    assert seen and seen[0]["backend"] == "rust-native"
    assert seen[0]["archive_best_fitness"] == 79.5
    assert res["trials"]["kind"] == "tuning" and res["trials"]["finals"] is True


def test_native_beam_hc_adversarial_stress_gate_rejects_brittle_and_accepts_durable(gd, monkeypatch):
    monkeypatch.setattr(native_search, "is_available", lambda: True)
    incumbent = _make_entry(
        "Titan", "Earthquake", cls_id=6, cls_name="Warrior",
        fitness=70.0, playstyle="hardcore", hc_stress_passed=True,
    )
    raw = incumbent.to_dict()
    brittle_enc = _fake_encounter(boss_deathless=0.90, boss_one_shots=5, map_deathless=0.88, hc_det_passed=True)
    durable_enc = _fake_encounter(boss_deathless=1.0, boss_one_shots=0, map_deathless=1.0, hc_det_passed=True)
    active_enc = [brittle_enc]

    monkeypatch.setattr(
        native_search,
        "run_native_search_and_certify",
        lambda *a, **k: _fake_native_result([_fake_finalist(85.0)], screen_best=85.0, backend="rust-native"),
    )
    monkeypatch.setattr(
        tune_search,
        "restore_priced_build",
        lambda *a: NS(
            asc=NS(name="Titan"),
            tier=NS(max_divines=150.0, is_ssf=False),
            spec={"nodes": [47175], "items": [], "skills": []},
            encounter=active_enc[0],
            sim=NS(to_dict=lambda: {"t15_map": {"maps_per_hour": 16.0}}),
        ),
    )
    monkeypatch.setattr(tune_search, "_entry_with", lambda *a: incumbent)
    monkeypatch.setattr(
        tune_search,
        "reprice_entry",
        lambda *a, **k: (dict(raw, fitness=77.5, verified=True, hc_stress_passed=True, trial_account={}), {}),
    )

    out_bad, info_bad = tune_search.refine_with_native_beam(
        NS(), gd, None, raw, backend="rust-native", seed=1, boss_runs=120, map_runs=84, archive_best_fitness=70.0,
    )
    assert out_bad["fitness"] == 70.0
    assert info_bad["improved"] is False and info_bad["stress_rejected"] == 1
    assert info_bad["rounds"][0]["status"] == "rejected:hc_adversarial_stress"

    active_enc[0] = durable_enc
    out_ok, info_ok = tune_search.refine_with_native_beam(
        NS(), gd, None, raw, backend="rust-native", seed=1, boss_runs=120, map_runs=84, archive_best_fitness=70.0,
    )
    assert out_ok["fitness"] == 77.5
    assert info_ok["improved"] is True and info_ok["stress_rejected"] == 0
    assert info_ok["rounds"][0]["status"] == "kept"


def test_trainer_dispatcher_preserves_cold_start_and_passes_backend_to_tasks(gd, monkeypatch, tmp_path: Path):
    from poe2_engine.economy import EconomySnapshot

    arch_path = tmp_path / "warm_dispatch.json"
    arch = MAPElitesArchive(path=arch_path)
    arch.record(_make_entry("Deadeye", "Lightning Arrow", cls_id=2, cls_name="Ranger", fitness=84.0))
    arch.save()

    dispatched: list[dict] = []

    def fake_core(worker, game_data, task):
        dispatched.append(dict(task))
        # Keep Pathfinder::Ice Shot unverified so parent stays None across all 20 exploration episodes
        e = _make_entry(
            task["ascendancy_name"], task["main_skill"],
            cls_id=task["class_id"], cls_name="Ranger", fitness=60.0, verified=False,
        )
        return {
            "entry": e.to_dict(),
            "sim": {"pinnacle_boss": {}, "t15_map": {}},
            "trials": {"kind": "standard_promotion"},
            "label": "test",
            "blueprint_id": "",
            "verification": None,
        }

    monkeypatch.setattr(native_search, "is_available", lambda: True)
    monkeypatch.setattr(trainer, "_execute_episode_core", fake_core)
    monkeypatch.setattr(trainer, "PoBWorker", lambda: NS(close=lambda: None))
    monkeypatch.setattr(trainer, "_export_elites", lambda *a, **k: tmp_path)

    trainer.train_on_simulator(
        game_data=gd,
        economy=EconomySnapshot.from_dict(
            {"league": "Standard", "divine_in_exalts": 100.0, "unique_prices_divine": {}, "source": "test"}
        ),
        episodes=20,
        budget_name="endgame",
        class_filter="Ranger",
        ascendancy_filter="Pathfinder",
        skill_filter="Ice Shot",
        workers=1,
        tournament=False,
        use_discovered_combos=False,
        rng_seed=42,
        archive_path=arch_path,
        experience_path=tmp_path / "exp.jsonl",
        out_dir=tmp_path,
        backend="rust-native",
    )
    assert len(dispatched) == 20
    assert all(t["search_backend"] == "rust-native" for t in dispatched)
    warm = [t for t in dispatched if t.get("warm_start_elite") is not None]
    cold = [t for t in dispatched if t.get("warm_start_elite") is None]
    assert len(warm) >= 1
    assert all(t["warm_start_elite"]["archetype_key"] == "Deadeye::Lightning Arrow" for t in warm)
    assert len(cold) >= 10, f"Expected >=50% cold-start exploration, got {len(cold)}/{len(dispatched)}"

