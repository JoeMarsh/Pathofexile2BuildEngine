"""Tests for opt-in `poe2_engine.gpu_megabatch` session reuse and finalist certification."""

from __future__ import annotations

import base64
import json
import math
import os
import subprocess
import sys
import time
import zlib
from pathlib import Path

import pytest

from poe2_engine import gpu_megabatch as gm

_REPO_ROOT = Path(__file__).resolve().parents[1]
ENTRIES_JSONL = Path(
    os.environ.get("POE2_BENCH_ENTRIES_JSONL")
    or next(
        (p / "build/phase-a2-defects/release/v335/control/entries.jsonl" for p in (_REPO_ROOT, *_REPO_ROOT.parents)
         if (p / "build/phase-a2-defects/release/v335/control/entries.jsonl").is_file()),
        _REPO_ROOT / "build/phase-a2-defects/release/v335/control/entries.jsonl",
    )
)


def _sample_combat_params(dmg_scale: float = 1.0, pool_scale: float = 1.0) -> gm.GpuCombatBuildParams:
    return gm.GpuCombatBuildParams(
        boss_hp=900_000.0,
        timeout_s=35.0,
        dt=0.05,
        boss_hit_interval=1.15,
        boss_slam_interval=4.5,
        hit_phys=1150.0,
        hit_ele=950.0,
        hit_chaos=450.0,
        slam_phys=3200.0,
        slam_ele=2800.0,
        slam_chaos=900.0,
        hit_dmg_base=24_000.0 * dmg_scale,
        crit_chance=0.35,
        crit_mult=2.6,
        attack_rate=2.2,
        hit_chance=0.95,
        max_life=3600.0 * pool_scale,
        max_es=1400.0 * pool_scale,
        max_mana=1100.0,
        mom_frac=0.0,
        armour=8000.0,
        evade_p=0.30,
        block_p=0.25,
        block_taken_mult=0.0,
        deflect_p=0.20,
        deflect_mult=0.60,
        ele_taken_mult=0.25,
        chaos_taken_mult=0.50,
        phys_pdr_flat=0.05,
        life_regen_ps=120.0,
        es_regen_ps=90.0,
        es_recharge_ps=250.0,
        es_recharge_delay=2.0,
        mana_regen_ps=120.0,
        mana_cost_per_use=35.0,
        life_flask_heal=1100.0,
        life_flask_charges=60.0,
        life_flask_cost=20.0,
        life_flask_regen_ps=1.0,
        slam_dodge_p=0.60,
    )


def test_pyodide_and_unavailable_graceful_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """When ctypes / library is absent, module stays safe and falls back to CPU FP64 cleanly."""
    monkeypatch.setattr(gm, "_HAS_CTYPES", False)
    monkeypatch.setattr(
        gm,
        "_LIB_CACHE",
        {"loaded": True, "lib": None, "path": None, "error": "simulated Pyodide"},
    )
    assert gm.is_available() is False
    info = gm.device_info()
    assert info["available"] is False
    with pytest.raises(RuntimeError):
        gm.GpuMegabatchSession()

    # Pure-Python CPU FP64 screening still works with zero DLL / ctypes
    candidates = [_sample_combat_params(dmg_scale=0.8), _sample_combat_params(dmg_scale=1.6)]
    summaries, timing = gm.mc_combat_screen_cpu_fp64(candidates, n_trials=64, seed=42)
    assert len(summaries) == 2
    assert timing.total_ms >= 0.0
    for s in summaries:
        assert s["kills"] + s["deaths"] + s["timeouts"] == 64


def test_cpu_backend_skips_gpu_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """Passing backend='cpu' must never open GpuMegabatchSession even on CUDA machines."""

    def _boom(*args, **kwargs):
        raise AssertionError("GPU session must not be opened when backend='cpu'")

    monkeypatch.setattr(gm, "GpuMegabatchSession", _boom)

    class _FakeStats:
        effective_dps = 200_000.0
        total_ehp = 12_000.0
        phys_max_hit = 9_000.0
        min_ele_max_hit = 14_000.0
        chaos_max_hit = 8_000.0

    class _FakeEval:
        ok = True
        pob_xml = "<PathOfBuilding2/>"
        main_skill_name = "Test"
        stats = _FakeStats()
        error = None

    class _FakeWorker:
        def evaluate_spec(self, spec):
            return _FakeEval()

        def inspect_xml(self, xml_text):
            return {
                "ok": True,
                "stats": {"effectiveDPS": 200_000.0, "totalEHP": 12_000.0},
                "inspection": {},
            }

    from poe2_engine import sim as _sim

    class _FakePinnacle:
        boss_score = 88.0
        kill_rate = 1.0
        deathless_rate = 1.0
        kill_ttk_seconds = 10.0
        realized_dps = 180_000.0

    monkeypatch.setattr(_sim, "simulate_pinnacle_suite", lambda *a, **kw: _FakePinnacle())

    specs = [
        {"spec": {}, "label": "a", "combat_params": _sample_combat_params(0.7)},
        {"spec": {}, "label": "b", "combat_params": _sample_combat_params(1.5)},
    ]
    res = gm.screen_and_certify_builds(
        specs,
        _FakeWorker(),
        None,
        backend="cpu",
        top_k=1,
        trials_per_build=32,
        seed=7,
        boss_runs=4,
        map_runs=0,
    )
    assert res.requested_backend == "cpu"
    assert res.screening_backend == "cpu-fp64"
    assert res.gpu_available is False
    assert len(res.finalists) == 1
    assert res.finalists[0].screen_backend == "cpu-fp64"
    assert res.finalists[0].score_source == "pob2_preview+cpu_fp64_mt19937"
    assert res.all_zero_drift is True


def test_cli_default_backend_is_cpu() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "poe2_engine.gpu_megabatch"],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["backend"] == "cpu"
    assert payload["gpu_invoked"] is False


def test_gpu_session_reuse_and_parity() -> None:
    if not gm.is_available():
        pytest.skip("CUDA GPU / poe2_gpu.dll unavailable")

    info = gm.device_info()
    assert info["available"] is True
    assert info["compute_cap"]

    builds = [_sample_combat_params(dmg_scale=0.6 + 0.002 * i) for i in range(512)]
    with gm.GpuMegabatchSession() as sess:
        s_info = sess.device_info()
        assert s_info["name"] == info["name"]

        # First launch warms CUDA clocks/allocator on the compiled session module.
        out1, t1 = sess.mc_combat_screen_fp32(builds, n_trials=2040, seed=42)
        t_wall = time.perf_counter()
        out2, t2 = sess.mc_combat_screen_fp32(builds, n_trials=2040, seed=42)
        wall2_ms = (time.perf_counter() - t_wall) * 1000.0

        print(
            f"\n[poe2_gpu session reuse] device={s_info['name']} sm_{s_info['compute_cap']} "
            f"| launch1={t1.total_ms:.2f}ms (kern={t1.kernel_ms:.2f}ms) "
            f"| launch2={t2.total_ms:.2f}ms (kern={t2.kernel_ms:.2f}ms) "
            f"| wall2={wall2_ms:.2f}ms"
        )
        assert wall2_ms < 15.0, f"Expected 2nd launch < 15 ms (no JIT), got {wall2_ms:.2f} ms"
        assert len(out1) == 512 and len(out2) == 512
        for idx in (0, 127, 511):
            assert out1[idx]["kills"] == out2[idx]["kills"]
            assert out1[idx]["deaths"] == out2[idx]["deaths"]
            assert out1[idx]["one_shots"] == out2[idx]["one_shots"]
            assert out1[idx]["kills"] + out1[idx]["deaths"] + out1[idx]["timeouts"] == 2040

        # Pure-Python FP64 + Philox4x32-10 parity check on 4 builds x 128 trials
        small = builds[:4]
        gpu_small, _ = sess.mc_combat_screen_fp32(small, n_trials=128, seed=1234)
        cpu_small, _ = gm.mc_combat_screen_cpu_fp64(small, n_trials=128, seed=1234)
        for g, c in zip(gpu_small, cpu_small):
            assert abs(g["kill_rate"] - c["kill_rate"]) <= 0.02
            assert abs(g["death_rate"] - c["death_rate"]) <= 0.02

        # DAG screening sanity check (zero delta -> 0 log ratios when flat PDR is 0)
        snap = gm.dag_snapshot_from_raw(
            35.0, 2.5, 10.0, 95.0, 3500.0, 1200.0, 0.0, False, False, 8000.0, 1500.0, 0.0,
            [75.0, 75.0, 75.0], [75.0, 75.0, 75.0], 6000.0, 900.0, 120.0,
        )
        in_soa = [0.0] * gm.DAG_PARAM_COUNT
        in_soa[9] = 1.25  # D_DMG_MORE_FACTOR
        out_soa, dag_t = sess.dag_screen_fp32(snap, in_soa)
        assert dag_t.total_ms >= 0.0
        assert abs(out_soa[0] - math.log(1.25)) < 1e-4
        assert abs(out_soa[1]) < 1e-4


def _load_real_specs(limit: int = 6) -> list[tuple[str, dict]]:
    loaded: list[tuple[str, dict]] = []
    seen_skills: set[str] = set()
    with ENTRIES_JSONL.open("r", encoding="utf-8") as fh:
        for line in fh:
            row = json.loads(line)
            entry = row["entry"]
            ps = entry.get("priced_spec")
            if not isinstance(ps, dict) or not ps.get("data"):
                continue
            skill = str(entry.get("main_skill") or row["id"])
            if skill in seen_skills:
                continue
            seen_skills.add(skill)
            spec = json.loads(zlib.decompress(base64.b64decode(ps["data"])).decode("utf-8"))
            label = f"{entry.get('ascendancy_name', '')}:{skill}"
            loaded.append((label, spec))
            if len(loaded) >= limit:
                break
    return loaded


def test_end_to_end_gpu_screen_to_pob2_preview_zero_drift() -> None:
    pob_root = os.environ.get("POE2_POB_ROOT", "").strip()
    if not pob_root or not Path(pob_root).is_dir():
        pytest.skip("POE2_POB_ROOT not set or missing")
    if not ENTRIES_JSONL.is_file():
        pytest.skip(f"Fixture missing: {ENTRIES_JSONL}")
    if not gm.is_available():
        pytest.skip("CUDA GPU / poe2_gpu.dll unavailable")

    from poe2_engine.data_extractor import load_game_data
    from poe2_engine.pob_runtime import PoBWorker

    real_rows = _load_real_specs(limit=6)
    assert len(real_rows) == 6

    gd = load_game_data(auto_extract=False)
    worker = PoBWorker()
    try:
        # Derive baseline combat screening structs from real PoB2 builds, then synthesize
        # a >= 18-candidate batch (6 real builds + 12 perturbations) screened in ONE GPU launch.
        candidates: list[dict] = []
        for idx, (label, spec) in enumerate(real_rows):
            ev = worker.evaluate_spec(spec)
            assert ev.ok, f"Baseline eval failed for {label}: {ev.error}"
            base_combat = gm.build_params_from_stats(ev.stats)
            candidates.append(
                {
                    "spec": spec,
                    "label": label,
                    "combat_params": base_combat,
                }
            )
            # Two lower-power synthetic perturbations per real build so screening ranks
            # distinct real builds into Top-3 for certification.
            for p_idx, (dmg_mult, pool_mult) in enumerate(((0.45, 0.70), (0.25, 0.55)), start=1):
                perturbed = gm.GpuCombatBuildParams(
                    **{
                        name: getattr(base_combat, name)
                        for name in gm._COMBAT_FIELD_NAMES
                    }
                )
                perturbed.hit_dmg_base *= dmg_mult
                perturbed.max_life *= pool_mult
                perturbed.max_es *= pool_mult
                candidates.append(
                    {
                        "spec": spec,
                        "label": f"{label}#synth_{p_idx}",
                        "combat_params": perturbed,
                    }
                )

        assert len(candidates) >= 16
        res = gm.screen_and_certify_builds(
            candidates,
            worker,
            gd,
            backend="gpu-megabatch",
            top_k=3,
            trials_per_build=2040,
            seed=42,
            boss_runs=120,
            map_runs=84,
        )
    finally:
        worker.close()

    print(
        f"\n[e2e gpu->pob2] candidates={res.total_candidates} trials={res.trials_per_build} "
        f"| gpu_screen={res.screen_total_ms:.2f}ms (kern={res.screen_kernel_ms:.2f}ms) "
        f"| certify_top3={res.certify_total_ms:.1f}ms "
        f"| max_dps_drift={res.max_dps_drift_pct:.6f}% "
        f"| max_ehp_drift={res.max_ehp_drift_pct:.6f}%"
    )
    assert res.screening_backend == "gpu-megabatch"
    assert res.gpu_available is True
    assert len(res.finalists) == 3
    assert res.all_finalists_certified is True
    assert res.all_zero_drift is True

    # Ensure GPU screening scores are strictly separated from certified PoB2/CPU-FP64 scores
    for fin in res.finalists:
        print(
            f"  rank={fin.screen_rank} {fin.label} "
            f"| screen_score={fin.screen_score:.2f} ({fin.screen_backend}) "
            f"| cert_dps={fin.certified_effective_dps:.1f} reimport_dps={fin.reimport_effective_dps:.1f} "
            f"(drift={fin.dps_drift_pct:.6f}%) "
            f"| cert_ehp={fin.certified_total_ehp:.1f} reimport_ehp={fin.reimport_total_ehp:.1f} "
            f"(drift={fin.ehp_drift_pct:.6f}%) "
            f"| boss_score={fin.certified_boss_score:.2f} map_score={fin.certified_map_score}"
        )
        assert fin.certified_ok is True
        assert fin.reimport_ok is True
        assert fin.screen_backend == "gpu-megabatch"
        assert fin.score_source == "pob2_preview+cpu_fp64_mt19937"
        assert fin.screen_score != fin.certified_effective_dps
        assert fin.screen_score != fin.certified_total_ehp
        assert not fin.label.endswith("#synth_1")
        assert not fin.label.endswith("#synth_2")
        dps_rel = abs(fin.certified_effective_dps - fin.reimport_effective_dps) / max(
            1.0, fin.reimport_effective_dps
        )
        ehp_rel = abs(fin.certified_total_ehp - fin.reimport_total_ehp) / max(
            1.0, fin.reimport_total_ehp
        )
        assert dps_rel < 1e-6, f"{fin.label} DPS drift {dps_rel:.3e}"
        assert ehp_rel < 1e-6, f"{fin.label} EHP drift {ehp_rel:.3e}"
