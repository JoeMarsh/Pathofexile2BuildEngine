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
        assert wall2_ms < 50.0, f"Expected 2nd launch < 50 ms (no JIT), got {wall2_ms:.2f} ms"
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


def test_python_ptx_fallback_routing_and_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify auto fallback when native DLL is absent, forced PTX override, and clean unavailable."""
    from poe2_engine import gpu_ptx_fallback as ptx_fb

    # 1. Both native binary and CUDA driver absent -> cleanly unavailable.
    monkeypatch.setattr(gm, "_library_candidates", lambda: ())
    monkeypatch.setattr(ptx_fb, "load_library", lambda: None)
    monkeypatch.setattr(ptx_fb, "last_error", lambda: "simulated missing nvcuda.dll")
    monkeypatch.setattr(
        gm,
        "_LIB_CACHE",
        {"loaded": False, "lib": None, "path": None, "error": None},
    )
    assert gm.is_available() is False
    info = gm.device_info()
    assert info["available"] is False
    assert "nvcuda.dll" in str(info.get("error", ""))

    # 2. POE2_GPU_FORCE_PYTHON_PTX=1 skips native DLL candidates even if present.
    monkeypatch.setenv("POE2_GPU_FORCE_PYTHON_PTX", "1")
    called_candidates = False

    def _forbid_native() -> tuple[Path, ...]:
        nonlocal called_candidates
        called_candidates = True
        return ()

    monkeypatch.setattr(gm, "_library_candidates", _forbid_native)
    monkeypatch.setattr(
        gm,
        "_LIB_CACHE",
        {"loaded": False, "lib": None, "path": None, "error": None},
    )
    assert gm.is_available() is False
    assert called_candidates is False


def test_native_dll_vs_python_ptx_fallback_exact_parity() -> None:
    """Compare native `poe2_gpu` shared library vs pure-Python `nvcuda.dll`/`libcuda.so.1` PTX fallback."""
    import ctypes
    from poe2_engine import gpu_ptx_fallback as ptx_fb

    native_path = next((p for p in gm._library_candidates() if p.is_file()), None)
    if native_path is None:
        pytest.skip("Compiled native poe2_gpu shared library not present")

    native_lib = ctypes.CDLL(str(native_path))
    gm._bind_library(native_lib)
    if int(native_lib.poe2_gpu_is_available()) != 1:
        pytest.skip("CUDA device unavailable")

    py_lib = ptx_fb.load_library()
    assert py_lib is not None, f"gpu_ptx_fallback failed to load: {ptx_fb.last_error()}"
    gm._bind_library(py_lib)

    # 1. Availability, device info JSON, and Philox4x32-10 golden selftest
    assert int(py_lib.poe2_gpu_is_available()) == 1
    nbuf = ctypes.create_string_buffer(1024)
    pbuf = ctypes.create_string_buffer(1024)
    assert int(native_lib.poe2_gpu_device_info(0, nbuf, len(nbuf))) == 0
    assert int(py_lib.poe2_gpu_device_info(0, pbuf, len(pbuf))) == 0
    n_info = json.loads(nbuf.value.decode("utf-8"))
    p_info = json.loads(pbuf.value.decode("utf-8"))
    assert n_info == p_info

    assert int(native_lib.poe2_gpu_philox_selftest(0)) == 0
    assert int(py_lib.poe2_gpu_philox_selftest(0)) == 0

    # 2. Null-pointer and invalid-handle guards on both backends
    for lib in (native_lib, py_lib):
        lib.poe2_gpu_session_free(ctypes.c_void_p(None))
        assert int(lib.poe2_gpu_session_device_info(ctypes.c_void_p(None), pbuf, len(pbuf))) == -2
        assert int(lib.poe2_gpu_session_dag_megabatch_fp32(None, None, None, None, 0, None, None)) == -2
        assert int(lib.poe2_gpu_session_mc_combat_megabatch_fp32(None, None, None, 0, 0, 0, 0, None, None)) == -2

    # 3. Prepare diverse DAG inputs and MC combat builds
    dag_snaps = [
        gm.dag_snapshot_from_raw(
            35.0, 2.5, 10.0, 95.0, 3500.0, 1200.0, 200.0, ci, no_es, 8000.0, 1500.0, 5.0,
            [40.0, 75.0, 80.0], [75.0, 80.0, 90.0], 6000.0, 900.0, 120.0,
        )
        for ci, no_es in ((False, False), (True, False), (False, True), (True, True))
    ]
    dag_cases = [
        [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        [-5000.0, -200.0, -5000.0, -200.0, 50000.0, 200.0, 50000.0, 200.0, -150.0, 0.01, -900.0, -10.0, -150.0, -300.0, -50.0, -100.0],
        [5000.0, 300.0, 8000.0, 400.0, 100000.0, 500.0, 100000.0, 500.0, 500.0, 5.0, 900.0, 5.0, 300.0, 100.0, 200.0, 300.0],
        [123.0, 17.5, 456.0, 22.0, 789.0, 33.0, 321.0, 44.0, 55.0, 1.25, 66.0, 0.45, 18.0, 12.0, 30.0, 40.0],
    ]
    n_dag = len(dag_cases)
    in_soa_vals = [dag_cases[i][j] for j in range(gm.DAG_PARAM_COUNT) for i in range(n_dag)]
    in_soa_arr = (ctypes.c_float * len(in_soa_vals))(*in_soa_vals)

    builds = []
    for i in range(16):
        b = _sample_combat_params(dmg_scale=0.55 + 0.12 * i, pool_scale=0.65 + 0.08 * i)
        b.mom_frac = 0.30 if (i % 3 == 0) else 0.0
        b.block_p = 0.0 if (i % 4 == 0) else 0.25
        builds.append(b)
    n_builds = len(builds)
    builds_arr = (gm.GpuCombatBuildParams * n_builds)(*builds)

    def _run_suite(lib: object) -> dict[str, object]:
        res: dict[str, object] = {}

        # One-shot DAG
        out_one = (ctypes.c_float * (n_dag * gm.DAG_OUT_COUNT))()
        kms = ctypes.c_float(0.0)
        tms = ctypes.c_double(0.0)
        assert (
            int(
                lib.poe2_gpu_dag_megabatch_fp32(
                    0,
                    ctypes.byref(dag_snaps[0]),
                    in_soa_arr,
                    out_one,
                    n_dag,
                    ctypes.byref(kms),
                    ctypes.byref(tms),
                )
            )
            == 0
        )
        res["dag_oneshot"] = list(out_one)

        # One-shot MC (256 trials = single block -> bit-for-bit deterministic FP32 sum too)
        mc_one = (gm.GpuCombatBuildSummary * n_builds)()
        assert (
            int(
                lib.poe2_gpu_mc_combat_megabatch_fp32(
                    0,
                    builds_arr,
                    mc_one,
                    n_builds,
                    256,
                    0x1234_5678,
                    0x9ABC_DEF0,
                    ctypes.byref(kms),
                    ctypes.byref(tms),
                )
            )
            == 0
        )
        res["mc_oneshot_256"] = [
            (
                int(s.kills), int(s.deaths), int(s.one_shots), int(s.timeouts),
                float(s.sum_ttk), float(s.sum_realized_dps), float(s.sum_dmg_dealt), float(s.sum_time),
            )
            for s in mc_one
        ]

        # Session lifecycle: create -> device_info -> multi-launch DAG & MC -> free
        sess = lib.poe2_gpu_session_create()
        assert sess
        try:
            sbuf = ctypes.create_string_buffer(1024)
            assert int(lib.poe2_gpu_session_device_info(ctypes.c_void_p(int(sess)), sbuf, len(sbuf))) == 0
            res["session_info"] = json.loads(sbuf.value.decode("utf-8"))

            dag_sess_outs = []
            for snap in dag_snaps:
                out_s = (ctypes.c_float * (n_dag * gm.DAG_OUT_COUNT))()
                assert (
                    int(
                        lib.poe2_gpu_session_dag_megabatch_fp32(
                            ctypes.c_void_p(int(sess)),
                            ctypes.byref(snap),
                            in_soa_arr,
                            out_s,
                            n_dag,
                            ctypes.byref(kms),
                            ctypes.byref(tms),
                        )
                    )
                    == 0
                )
                dag_sess_outs.append(list(out_s))
            res["dag_session"] = dag_sess_outs

            # Single-block exact MC via raw POINTER cast (matches native_accel.py caller pattern)
            mc_s256 = (gm.GpuCombatBuildSummary * n_builds)()
            builds_ptr = ctypes.cast(builds_arr, ctypes.POINTER(gm.GpuCombatBuildParams))
            assert (
                int(
                    lib.poe2_gpu_session_mc_combat_megabatch_fp32(
                        ctypes.c_void_p(int(sess)),
                        builds_ptr,
                        mc_s256,
                        n_builds,
                        256,
                        0x1234_5678,
                        0x9ABC_DEF0,
                        ctypes.byref(kms),
                        ctypes.byref(tms),
                    )
                )
                == 0
            )
            res["mc_session_256"] = [
                (
                    int(s.kills), int(s.deaths), int(s.one_shots), int(s.timeouts),
                    float(s.sum_ttk), float(s.sum_realized_dps), float(s.sum_dmg_dealt), float(s.sum_time),
                )
                for s in mc_s256
            ]

            # Multi-block (8 blocks/build) MC
            mc_s2040 = (gm.GpuCombatBuildSummary * n_builds)()
            assert (
                int(
                    lib.poe2_gpu_session_mc_combat_megabatch_fp32(
                        ctypes.c_void_p(int(sess)),
                        builds_arr,
                        mc_s2040,
                        n_builds,
                        2040,
                        42,
                        7,
                        ctypes.byref(kms),
                        ctypes.byref(tms),
                    )
                )
                == 0
            )
            res["mc_session_2040"] = [
                (
                    int(s.kills), int(s.deaths), int(s.one_shots), int(s.timeouts),
                    float(s.sum_ttk), float(s.sum_realized_dps), float(s.sum_dmg_dealt), float(s.sum_time),
                )
                for s in mc_s2040
            ]
            res["mc_2040_ms"] = (float(kms.value), float(tms.value))
        finally:
            lib.poe2_gpu_session_free(ctypes.c_void_p(int(sess)))
        return res

    native_res = _run_suite(native_lib)
    py_res = _run_suite(py_lib)

    assert native_res["session_info"] == py_res["session_info"]
    assert native_res["dag_oneshot"] == py_res["dag_oneshot"]
    assert native_res["dag_session"] == py_res["dag_session"]
    assert native_res["mc_oneshot_256"] == py_res["mc_oneshot_256"]
    assert native_res["mc_session_256"] == py_res["mc_session_256"]
    assert native_res["mc_oneshot_256"] == native_res["mc_session_256"]

    # Multi-block 2040-trial MC: exact integer counts + tight FP32 atomic-reduction parity
    for i, (nr, pr) in enumerate(zip(native_res["mc_session_2040"], py_res["mc_session_2040"])):
        assert nr[:4] == pr[:4], f"build {i} count mismatch: native={nr[:4]} py={pr[:4]}"
        assert sum(nr[:2]) + nr[3] == 2040
        for f_idx in range(4, 8):
            assert math.isclose(nr[f_idx], pr[f_idx], rel_tol=1e-5, abs_tol=1e-4), (
                f"build {i} field {f_idx}: native={nr[f_idx]} py={pr[f_idx]}"
            )

    # Verify Python PTX session lifecycle: post-free handle returns -2 and double-free is a no-op
    py_sess = py_lib.poe2_gpu_session_create()
    assert py_sess
    py_lib.poe2_gpu_session_free(ctypes.c_void_p(int(py_sess)))
    py_lib.poe2_gpu_session_free(ctypes.c_void_p(int(py_sess)))
    assert int(py_lib.poe2_gpu_session_device_info(ctypes.c_void_p(int(py_sess)), pbuf, len(pbuf))) == -2

    print(
        f"\n[poe2_gpu.dll vs gpu_ptx_fallback exact parity] device={n_info['name']} "
        f"| native 16x2040={native_res['mc_2040_ms'][1]:.2f}ms (kern={native_res['mc_2040_ms'][0]:.2f}ms) "
        f"| py_ptx 16x2040={py_res['mc_2040_ms'][1]:.2f}ms (kern={py_res['mc_2040_ms'][0]:.2f}ms)"
    )
