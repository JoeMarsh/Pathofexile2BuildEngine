"""Phase 6A tests: zero-Lua `poe2_patch_data.bin` dump/load, Rust assembly parity, and RTX 5070 Ti megabatch."""

from __future__ import annotations

import base64
import json
import math
import zlib
from pathlib import Path
from typing import Any

import pytest

from poe2_engine import gpu_megabatch as gm
from poe2_engine import patch_data as pdm
from poe2_engine.config import CACHE_DIR, POB_ROOT
from poe2_engine.pob_runtime import PoBWorker

pytestmark = pytest.mark.skipif(
    not pdm.is_native_available(),
    reason="poe2_accel native library with Phase 6A poe2_patchdata_* symbols is unavailable",
)

_DEFAULT_BIN = CACHE_DIR / "poe2_patch_data.bin"
import os
_REPO_ROOT = Path(__file__).resolve().parents[1]
_ARCHIVE_ENTRIES_CANDIDATES = (
    *( [Path(os.environ["POE2_BENCH_ENTRIES_JSONL"])] if os.environ.get("POE2_BENCH_ENTRIES_JSONL") else [] ),
    *(p / "build" / "phase-a2-defects" / "release" / "v335" / "control" / "entries.jsonl" for p in (_REPO_ROOT, *_REPO_ROOT.parents)),
    _REPO_ROOT.parent / "release" / "v335" / "control" / "entries.jsonl",
)


def _find_archive_entries() -> Path | None:
    for p in _ARCHIVE_ENTRIES_CANDIDATES:
        if p.is_file():
            return p
    return None


def _load_archived_specs(limit: int = 10) -> list[tuple[str, dict[str, Any]]]:
    entries_path = _find_archive_entries()
    if entries_path is None:
        return []
    out: list[tuple[str, dict[str, Any]]] = []
    for line in entries_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        ent = rec.get("entry") if isinstance(rec.get("entry"), dict) else rec
        ps = ent.get("priced_spec")
        if isinstance(ps, dict) and isinstance(ps.get("data"), str):
            raw = json.loads(zlib.decompress(base64.b64decode(ps["data"])).decode("utf-8"))
            name = str(ent.get("main_skill") or ent.get("skill") or rec.get("id") or f"build_{len(out)}")
            out.append((name, raw))
        if len(out) >= limit:
            break
    return out


def _spearman_rank_corr(xs: list[float], ys: list[float]) -> float:
    n = len(xs)
    if n < 3:
        return 1.0

    def _ranks(vals: list[float]) -> list[float]:
        order = sorted(range(n), key=lambda i: vals[i])
        r = [0.0] * n
        i = 0
        while i < n:
            j = i
            while j + 1 < n and vals[order[j + 1]] == vals[order[i]]:
                j += 1
            avg = 0.5 * (i + j) + 1.0
            for k in range(i, j + 1):
                r[order[k]] = avg
            i = j + 1
        return r

    rx = _ranks(xs)
    ry = _ranks(ys)
    mx = sum(rx) / n
    my = sum(ry) / n
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    denx = math.sqrt(sum((a - mx) ** 2 for a in rx))
    deny = math.sqrt(sum((b - my) ** 2 for b in ry))
    if denx <= 0.0 or deny <= 0.0:
        return 0.0
    return num / (denx * deny)


@pytest.fixture(scope="module")
def patch_data() -> pdm.PatchData:
    if not _DEFAULT_BIN.is_file():
        pdm.dump_patch_data(_DEFAULT_BIN, pob_root=POB_ROOT)
    pd = pdm.load_patch_data(_DEFAULT_BIN)
    yield pd
    pd.close()


def test_dump_and_load_binary_roundtrip_integrity(tmp_path: Path) -> None:
    """Once-per-patch LuaJIT dumper emits valid POE2PD01 binary and Rust loads all sections cleanly."""
    out_bin = tmp_path / "poe2_patch_data.bin"
    meta = pdm.dump_patch_data(out_bin, pob_root=POB_ROOT)
    assert out_bin.is_file()
    raw = out_bin.read_bytes()
    assert raw[:8] == b"POE2PD01"
    assert len(raw) > 2_000_000
    assert meta["bytes"] == len(raw)

    with pdm.PatchData.from_bytes(raw) as pd:
        info = pd.info
        print(
            f"\n[dump_roundtrip] size={len(raw):,} B | elapsed={meta['elapsed_s']:.2f}s "
            f"| tree={info.tree_version} pob={info.pob_version} "
            f"| nodes={info.num_nodes} gems={info.num_gems} glvl={info.num_gem_levels} "
            f"uniques={info.num_uniques} bases={info.num_bases} runes={info.num_runes} "
            f"affixes={info.num_affixes} mods={info.num_mods} tags={info.num_tags} "
            f"slvl={info.num_skill_level_bonuses}"
        )
        assert info.version == 1
        assert info.tree_version
        assert info.pob_version
        assert info.num_classes >= 6
        assert info.num_nodes >= 5000
        assert info.num_gems >= 1200
        assert info.num_gem_levels >= 10000
        assert info.num_uniques >= 450
        assert info.num_bases >= 1500
        assert info.num_runes >= 300
        assert info.num_affixes >= 2000
        assert info.num_mods >= 50000
        assert info.num_skill_level_bonuses >= 100

        # Spot-check fast O(log N) lookups across all entity tables
        assert pd.lookup_gem("Arc") >= 0
        assert pd.lookup_gem("Supercharged Slam") >= 0
        assert pd.lookup_unique("Painter's Servant") >= 0
        assert pd.lookup_unique("Tidebreaker") >= 0
        assert pd.lookup_base("Ruination Maul") >= 0
        assert pd.lookup_rune("Greater Iron Rune", "weapon") >= 0
        assert pd.lookup_cond("Moving") >= 0
        assert pd.lookup_mult("Rage") >= 0

    # Corrupt / truncated inputs must be rejected cleanly without crashing
    with pytest.raises(ValueError):
        pdm.PatchData.from_bytes(b"")
    with pytest.raises(ValueError):
        pdm.PatchData.from_bytes(b"BADMAGIC" + b"\x00" * 128)
    with pytest.raises(ValueError):
        pdm.PatchData.from_bytes(raw[:256])


def test_zero_lua_gem_level_and_local_item_scaling(patch_data: pdm.PatchData) -> None:
    """Verify +X to Level of Skills, local weapon quality/phys/rune scaling, and local armour scaling."""
    arc_idx = patch_data.lookup_gem("Arc")
    assert arc_idx >= 0
    # Tag bit 0 is "all skills" (0x0000_0001) — verify +5 levels via extra_slvl matches direct lvl 25!
    base_arc_20 = pdm.CompiledBuildSpec(
        class_id=9, character_level=95, main_gem_idx=arc_idx, main_gem_level=20, main_gem_quality=20
    )
    direct_arc_25 = pdm.CompiledBuildSpec(
        class_id=9, character_level=95, main_gem_idx=arc_idx, main_gem_level=25, main_gem_quality=20
    )
    wand_bidx = patch_data.lookup_base("Withered Wand")
    if wand_bidx < 0:
        wand_bidx = patch_data.lookup_base("Volatile Wand")
    assert wand_bidx >= 0
    boosted_arc_20 = pdm.CompiledBuildSpec(
        class_id=9,
        character_level=95,
        main_gem_idx=arc_idx,
        main_gem_level=20,
        main_gem_quality=20,
        items=[
            pdm.CompiledItem(
                slot=1,
                quality=20,
                base_idx=wand_bidx,
                extra_slvl=[(1, 5)],  # +5 to Level of all Skills -> resolves 20 + 5 = 25 in Rust!
            )
        ],
    )
    calcs, _ = pdm.assemble_and_eval_batch(
        patch_data, [base_arc_20, direct_arc_25, boosted_arc_20], n_threads=1
    )
    c20, c25, c_boost = calcs
    assert c20.ok and c25.ok and c_boost.ok
    assert c25.average_hit > c20.average_hit * 1.4, (c20.average_hit, c25.average_hit)
    assert c_boost.average_hit == pytest.approx(c25.average_hit, rel=1e-6)
    assert c_boost.total_dps == pytest.approx(c25.total_dps, rel=1e-6)

    # Local weapon scaling: quality 0 < quality 20 < quality 20 + Greater Iron Rune (+25% local phys)
    slam_idx = patch_data.lookup_gem("Supercharged Slam")
    maul_bidx = patch_data.lookup_base("Ruination Maul")
    iron_rune = patch_data.lookup_rune("Greater Iron Rune", "weapon")
    assert slam_idx >= 0 and maul_bidx >= 0 and iron_rune >= 0

    w_q0 = pdm.CompiledBuildSpec(
        class_id=1,
        character_level=95,
        main_gem_idx=slam_idx,
        items=[pdm.CompiledItem(slot=1, quality=0, base_idx=maul_bidx)],
    )
    w_q20 = pdm.CompiledBuildSpec(
        class_id=1,
        character_level=95,
        main_gem_idx=slam_idx,
        items=[pdm.CompiledItem(slot=1, quality=20, base_idx=maul_bidx)],
    )
    w_q20_rune = pdm.CompiledBuildSpec(
        class_id=1,
        character_level=95,
        main_gem_idx=slam_idx,
        items=[pdm.CompiledItem(slot=1, quality=20, base_idx=maul_bidx, runes=[iron_rune, iron_rune])],
    )
    wcalcs, _ = pdm.assemble_and_eval_batch(patch_data, [w_q0, w_q20, w_q20_rune], n_threads=1)
    assert wcalcs[0].average_hit < wcalcs[1].average_hit < wcalcs[2].average_hit
    # Against L82 Pinnacle Boss (8,063 Armour), +20% local phys quality yields >1.20x post-Armour hit (~1.35x, matching PoB2!)
    assert 1.20 <= (wcalcs[1].average_hit / wcalcs[0].average_hit) <= 1.45
    assert wcalcs[2].average_hit / wcalcs[1].average_hit > 1.35
    # Against low-armour L1 non-boss target, +20% local weapon quality scales strictly linearly at 1.20x!
    w_q0_lin = pdm.CompiledBuildSpec(
        class_id=1, character_level=95, enemy_level=1, enemy_is_pinnacle=False,
        main_gem_idx=slam_idx, items=[pdm.CompiledItem(slot=1, quality=0, base_idx=maul_bidx)],
    )
    w_q20_lin = pdm.CompiledBuildSpec(
        class_id=1, character_level=95, enemy_level=1, enemy_is_pinnacle=False,
        main_gem_idx=slam_idx, items=[pdm.CompiledItem(slot=1, quality=20, base_idx=maul_bidx)],
    )
    wlin, _ = pdm.assemble_and_eval_batch(patch_data, [w_q0_lin, w_q20_lin], n_threads=1)
    assert wlin[1].average_hit / wlin[0].average_hit == pytest.approx(1.20, rel=0.03)

    # Local armour quality scaling
    body_bidx = patch_data.lookup_base("Vaal Cuirass")
    if body_bidx < 0:
        body_bidx = patch_data.lookup_base("Full Plate")
    if body_bidx >= 0:
        a_q0 = pdm.CompiledBuildSpec(
            class_id=1,
            character_level=95,
            main_gem_idx=slam_idx,
            items=[pdm.CompiledItem(slot=4, quality=0, base_idx=body_bidx)],
        )
        a_q20 = pdm.CompiledBuildSpec(
            class_id=1,
            character_level=95,
            main_gem_idx=slam_idx,
            items=[pdm.CompiledItem(slot=4, quality=20, base_idx=body_bidx)],
        )
        acalcs, _ = pdm.assemble_and_eval_batch(patch_data, [a_q0, a_q20], n_threads=1)
        assert acalcs[1].armour > acalcs[0].armour * 1.15


def test_benchmark_zero_lua_assembly_and_rtx5070ti_512_megabatch(patch_data: pdm.PatchData) -> None:
    """Benchmark <50 us/build zero-Lua Rust assembly + 512-build single-launch RTX 5070 Ti GPU megabatch."""
    archived = _load_archived_specs(limit=60)
    if archived:
        compiled_pool = [
            pdm.compile_build_spec(patch_data, raw, label=f"{name}_{i}")
            for i, (name, raw) in enumerate(archived)
        ]
    else:
        arc_idx = patch_data.lookup_gem("Arc")
        compiled_pool = [
            pdm.CompiledBuildSpec(
                class_id=9,
                character_level=95,
                main_gem_idx=arc_idx,
                main_gem_level=20 + (i % 5),
                label=f"synth_{i}",
            )
            for i in range(16)
        ]

    compiled_512 = [compiled_pool[i % len(compiled_pool)] for i in range(512)]

    # 1. Pure Rust batch assembly + poe2_calcs benchmark (0 Lua!)
    _ = pdm.assemble_and_eval_batch(patch_data, compiled_512[:64], n_threads=0)
    calcs_512, timing_mt = pdm.assemble_and_eval_batch(
        patch_data, compiled_512, n_threads=0, return_gpu_params=False
    )
    assert len(calcs_512) == 512
    assert all(c.ok for c in calcs_512)
    assert timing_mt["us_per_build"] < 50.0, f"Expected <50 us/build, got {timing_mt}"

    # 2. Single-launch 512 x 2,040 = 1,044,480 fights GPU megabatch benchmark
    if gm.is_available():
        with gm.GpuMegabatchSession() as sess:
            # Warmup kernel + Rust worker pool
            _ = pdm.gpu_megabatch_screen_builds(
                patch_data, compiled_512[:64], n_trials=2040, seed=50000, session=sess
            )
            res = pdm.gpu_megabatch_screen_builds(
                patch_data, compiled_512, n_trials=2040, seed=50000, top_k=10, session=sess
            )
            assert res.screening_backend == "gpu-megabatch"
            assert res.gpu_available is True
            assert res.n_builds == 512
            assert res.total_fights == 512 * 2040
            assert len(res.ranked_top_k) == 10
            assert res.us_per_build < 50.0
            assert res.gpu_total_ms < 50.0

            # Also measure 2,048-build megabatch (4.18M fights in ONE CUDA launch!)
            compiled_2048 = [compiled_512[i % 512] for i in range(2048)]
            res2 = pdm.gpu_megabatch_screen_builds(
                patch_data, compiled_2048, n_trials=2040, seed=50000, top_k=10, session=sess
            )
            assert res2.screening_backend == "gpu-megabatch"
            assert res2.total_fights == 2048 * 2040

            print(
                f"\n[benchmark_512] device={res.device.get('name')} | "
                f"assemble+calc={res.assemble_calc_ms:.3f}ms ({res.us_per_build:.2f} us/build) | "
                f"gpu_kernel={res.gpu_kernel_ms:.3f}ms gpu_total={res.gpu_total_ms:.3f}ms | "
                f"wall={res.total_wall_ms:.3f}ms | {res.builds_per_sec:,.0f} builds/s | "
                f"{res.fights_per_sec:,.0f} fights/s"
            )
            print(
                f"[benchmark_2048] assemble+calc={res2.assemble_calc_ms:.3f}ms "
                f"({res2.us_per_build:.2f} us/build) | gpu_kernel={res2.gpu_kernel_ms:.3f}ms "
                f"gpu_total={res2.gpu_total_ms:.3f}ms | {res2.builds_per_sec:,.0f} builds/s | "
                f"{res2.fights_per_sec:,.0f} fights/s"
            )
    else:
        res = pdm.gpu_megabatch_screen_builds(
            patch_data, compiled_512[:32], n_trials=120, seed=50000, top_k=5
        )
        assert res.screening_backend == "cpu-fp64"
        assert len(res.ranked_top_k) == 5


def test_differential_parity_and_zero_drift_certification_vs_live_pob2(
    patch_data: pdm.PatchData,
) -> None:
    """Compare zero-Lua Rust assembly against live PoB2 Preview on 10 real builds & certify Top-3 (0.000% drift)."""
    archived = _load_archived_specs(limit=10)
    if len(archived) < 5:
        pytest.skip("Archived real build fixture (release/v335/control/entries.jsonl) not present")

    raw_specs = [raw for _, raw in archived]
    calcs, timing = pdm.assemble_and_eval_batch(patch_data, raw_specs, n_threads=1)
    assert len(calcs) == len(archived)
    assert all(c.ok for c in calcs)

    attr_exact = 0
    attr_total = 0
    mana_exact = 0
    life_exact = 0
    life_rel_diffs: list[float] = []
    res_exact = 0
    res_total = 0
    spd_rel_diffs: list[float] = []
    rust_dps: list[float] = []
    pob_dps: list[float] = []
    rust_eva: list[float] = []
    pob_eva: list[float] = []
    rust_arm: list[float] = []
    pob_arm: list[float] = []

    worker = PoBWorker()
    try:
        for (name, spec), rc in zip(archived, calcs):
            ev = worker.evaluate_spec(spec)
            assert ev.ok, f"Live PoB2 eval failed for {name}: {ev.error}"
            st = ev.stats

            # Attributes (exact integer match)
            for rv, pv in ((rc.str_val, st.str_val), (rc.dex_val, st.dex_val), (rc.int_val, st.int_val)):
                attr_total += 1
                if abs(rv - pv) <= 1.0:
                    attr_exact += 1
                assert abs(rv - pv) <= 1.0, f"{name}: attr mismatch rust={rv} pob={pv}"

            # Mana (exact integer match)
            if abs(rc.mana - st.mana) <= 1.0:
                mana_exact += 1
            assert abs(rc.mana - st.mana) <= max(2.0, st.mana * 0.01), (
                f"{name}: mana mismatch rust={rc.mana} pob={st.mana}"
            )

            # Life (exact on CI and most builds, within 6% max)
            if abs(rc.life - st.life) <= 1.0:
                life_exact += 1
            l_rel = abs(rc.life - st.life) / max(1.0, st.life)
            life_rel_diffs.append(l_rel)
            assert l_rel <= 0.06, f"{name}: life rel diff {l_rel:.3%} (rust={rc.life} pob={st.life})"

            # Resists (within 3pp; exact on nearly all)
            for rv, pv in (
                (rc.fire_res, st.fire_res),
                (rc.cold_res, st.cold_res),
                (rc.lightning_res, st.lightning_res),
                (rc.chaos_res, st.chaos_res),
            ):
                res_total += 1
                if abs(rv - pv) <= 0.5:
                    res_exact += 1
                assert abs(rv - pv) <= 3.0, f"{name}: resist mismatch rust={rv} pob={pv}"

            # Speed & DPS & Defences tracking
            if st.speed > 0.0:
                spd_rel_diffs.append(abs(rc.speed - st.speed) / st.speed)
            rust_dps.append(rc.combined_dps)
            pob_dps.append(st.combined_dps)
            rust_eva.append(rc.evasion)
            pob_eva.append(st.evasion)
            rust_arm.append(rc.armour)
            pob_arm.append(st.armour)

        # End-to-end screening -> live PoB2 Preview Top-3 certification with 0.000% XML drift!
        screen_res = pdm.gpu_megabatch_screen_builds(
            patch_data,
            raw_specs,
            n_trials=2040,
            seed=50000,
            top_k=5,
            worker=worker,
            gd=None,
            certify_top_k=3,
            boss_runs=30,
            map_runs=0,
        )
    finally:
        worker.close()

    import statistics
    med_spd_diff = statistics.median(spd_rel_diffs)
    eva_corr = _spearman_rank_corr(rust_eva, pob_eva)
    arm_corr = _spearman_rank_corr(rust_arm, pob_arm)
    dps_corr = _spearman_rank_corr(rust_dps, pob_dps)

    print(
        f"\n[live_parity_10_builds] attr_exact={attr_exact}/{attr_total} "
        f"mana_exact={mana_exact}/{len(archived)} life_exact={life_exact}/{len(archived)} "
        f"res_exact={res_exact}/{res_total} med_speed_diff={med_spd_diff:.2%} "
        f"spearman(arm={arm_corr:.3f}, eva={eva_corr:.3f}, dps={dps_corr:.3f}) "
        f"| certified={len(screen_res.certified_finalists)} "
        f"max_dps_drift={screen_res.max_dps_drift_pct:.4f}% "
        f"max_ehp_drift={screen_res.max_ehp_drift_pct:.4f}% "
        f"all_zero_drift={screen_res.all_zero_drift} "
        f"| assemble_1t_us={timing['us_per_build']:.1f}us"
    )

    assert attr_exact == attr_total
    assert mana_exact == len(archived)
    assert life_exact >= int(len(archived) * 0.7)
    assert res_exact >= int(res_total * 0.9)
    assert med_spd_diff <= 0.05
    assert arm_corr >= 0.90
    assert eva_corr >= 0.85
    assert dps_corr > 0.0

    # Strict 0.000% certified finalist drift contract
    assert len(screen_res.certified_finalists) == 3
    assert screen_res.all_zero_drift is True
    assert screen_res.max_dps_drift_pct <= 0.001
    assert screen_res.max_ehp_drift_pct <= 0.001
    for fin in screen_res.certified_finalists:
        assert fin.certified_ok is True
        assert fin.reimport_ok is True
        assert fin.drift_ok is True
        assert fin.export_xml_sha256
        assert fin.certified_effective_dps > 0.0
        assert fin.certified_total_ehp > 0.0
