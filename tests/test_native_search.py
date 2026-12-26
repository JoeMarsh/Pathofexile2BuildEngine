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
        assert res.screen_best_fitness >= res.screen_baseline_fitness - 1e-6
        verified = [f for f in res.finalists if f.verified]
        assert verified, "Expected at least one PoB2-certified finalist"
        for f in verified:
            assert (f.xml_dps_drift_pct or 0.0) < 1e-4
            assert (f.xml_ehp_drift_pct or 0.0) < 1e-4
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
            top_k_certify=2,
            gpu_trials_per_build=2040,
            cert_boss_runs=60,
            cert_map_runs=42,
            seed=50000,
        )
        assert res.gpu_calls >= 1
        assert res.evals_calcs > 0 and res.evals_sim > 0
        verified = [f for f in res.finalists if f.verified]
        assert verified
        for f in verified:
            assert (f.xml_dps_drift_pct or 0.0) < 1e-4
            assert (f.xml_ehp_drift_pct or 0.0) < 1e-4
    finally:
        w.close()
