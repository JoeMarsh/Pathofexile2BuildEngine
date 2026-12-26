"""Stage 2 & Stage 3 Tests: Zero-Lua 3-Tier Rust/GPU Funnel, Single-Build Fast Path, and Batched 6-Lane Scheduler."""

from __future__ import annotations

import copy
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from typer.testing import CliRunner

from poe2_engine import (
    batch_trainer,
    cli,
    native_accel as na,
    native_funnel as nf,
    patch_data as pdm,
    pob_optimizer as po,
    trainer,
)
from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.gear import synthesize_gear_plan
from poe2_engine.optimizer import _build_spec_dict, _pick_spirit_gems
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.trainer import ArchiveEntry, MAPElitesArchive


@pytest.fixture(scope="module")
def gd():
    return load_game_data()


@pytest.fixture(scope="module")
def econ():
    return load_economy_snapshot(allow_network=False)


@pytest.fixture(scope="module")
def pob_worker():
    w = PoBWorker()
    yield w
    w.close()


# ---------------------------------------------------------------------------
# 1. Negative Controls: POE2_USE_RUST_ACCEL=0 & --backend python fallback
# ---------------------------------------------------------------------------


def test_negative_control_env_disable_and_pyodide_guard(monkeypatch):
    """POE2_USE_RUST_ACCEL=0 cleanly disables the funnel and Pyodide guard blocks native calls."""
    monkeypatch.setenv("POE2_USE_RUST_ACCEL", "0")
    assert na.is_available() is False
    assert nf.is_funnel_available() is False
    assert nf.get_shared_patch_data() is None

    monkeypatch.delenv("POE2_USE_RUST_ACCEL", raising=False)
    monkeypatch.setattr(nf, "_IS_PYODIDE", True)
    assert nf.is_funnel_available() is False


def test_batch_trainer_lane_resolution():
    lanes = batch_trainer.resolve_lanes("all")
    assert [l.name for l in lanes] == [
        "endgame",
        "endgame_hc",
        "endgame_one_button",
        "endgame_ssf",
        "mid_game",
        "league_start",
    ]
    two = batch_trainer.resolve_lanes("endgame,endgame_hc")
    assert [l.name for l in two] == ["endgame", "endgame_hc"]
    assert two[0].playstyle == "softcore" and two[1].playstyle == "hardcore"
    with pytest.raises(ValueError, match="Unknown lane"):
        batch_trainer.resolve_lanes("not_a_real_lane")


def test_cli_train_batch_rejects_python_backend_cleanly():
    runner = CliRunner()
    res = runner.invoke(cli.app, ["train-batch", "--backend", "python", "--seconds", "1"])
    assert res.exit_code != 0
    assert "requires native" in res.output.lower()


def test_cli_train_batch_forwarding_and_json_report(monkeypatch, tmp_path: Path):
    """CLI `train-batch` forwards options to `batch_trainer.run_batch_training` and writes JSON report."""
    import json

    captured: dict = {}

    def _fake_run_batch(**kwargs):
        captured.update(kwargs)
        return batch_trainer.BatchTrainingReport(
            elapsed_seconds=1.25,
            backend=str(kwargs["backend"]),
            requested_backend=str(kwargs["backend"]),
            used_gpu=True,
            lanes=["endgame", "endgame_hc"],
            batch_cycles=1,
            logical_episodes=64,
            tier_a_candidates_evaluated=4096,
            tier_b_reranked=512,
            tier_c_certified=4,
            tier_c_skipped=60,
            tier_c_skip_rate=60.0 / 64.0,
            archive_improvements=2,
            new_archetypes=1,
            max_xml_drift_pct=0.0,
        )

    monkeypatch.setattr(cli, "_resolve_cli_backend", lambda b: ("gpu-megabatch", False, ""))
    monkeypatch.setattr(cli, "load_game_data", lambda: object())
    monkeypatch.setattr(cli, "load_economy_snapshot", lambda **k: object())
    monkeypatch.setattr(batch_trainer, "run_batch_training", _fake_run_batch)

    out_json = tmp_path / "batch_report.json"
    runner = CliRunner()
    res = runner.invoke(
        cli.app,
        [
            "train-batch",
            "--lanes", "endgame,endgame_hc",
            "--backend", "gpu-megabatch",
            "--seconds", "15",
            "--workers", "4",
            "--batch-size", "96",
            "--cache-dir", str(tmp_path),
            "--json-out", str(out_json),
        ],
    )
    assert res.exit_code == 0, res.output
    assert captured["lanes"] == "endgame,endgame_hc"
    assert captured["backend"] == "gpu-megabatch"
    assert captured["seconds"] == 15.0
    assert captured["workers"] == 4
    assert captured["batch_size"] == 96
    assert out_json.exists()
    data = json.loads(out_json.read_text(encoding="utf-8"))
    assert data["logical_episodes"] == 64
    assert data["tier_c_skip_rate"] == pytest.approx(60 / 64, rel=1e-6)
    assert data["max_xml_drift_pct"] == 0.0


# ---------------------------------------------------------------------------
# 2. Same-Scale FunnelIncumbentCache Gating (0 False Skips + 0 Lua on Skips)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not nf.is_funnel_available(), reason="Rust funnel + poe2_patch_data.bin required")
def test_same_scale_incumbent_cache_gating_no_false_skips_and_zero_lua_skips(gd, econ):
    """Incumbent & candidates evaluated on identical Tier-B scale; improvements pass, worse builds skip with 0 Lua."""
    pd = nf.get_shared_patch_data()
    assert pd is not None
    tier = BUDGET_TIERS["endgame"]
    cls = gd.find_class("Sorceress")
    asc = gd.find_ascendancy(cls, "Stormweaver")
    gem = gd.find_gem("Arc")
    gear = synthesize_gear_plan(
        gd, gem, tier_name=tier.rare_tier, char_level=tier.character_level,
        economy=econ, max_divines=tier.max_divines, ascendancy_name=asc.name,
    )
    mn, an, ac = nf.build_zero_lua_seed_tree(
        gd, cls, asc, gem, gear.weapon_type, gear.defense_profile, tier, max_passives=115
    )
    # Deliberately weak 1-support incumbent vs strong 5-support upgrade
    weak_sups = nf.pick_zero_lua_supports(gd, gem, tier)[:1]
    spirits = _pick_spirit_gems(
        gd, gem, max_spirit=150, defense_profile=gear.defense_profile,
        weapon_type=gear.weapon_type, offense_profile=gear.offense_profile, gear=gear,
    )
    weak_spec = _build_spec_dict(
        cls, asc, tier.character_level, gem, weak_sups, spirits, gear,
        [*mn, *an], ac, tier.gem_level, tier.gem_quality, dict(HONEST_BOSS_CONFIG), game_data=gd,
    )

    cache = nf.FunnelIncumbentCache()
    inc1 = cache.score_incumbent_tier_b(
        pd, weak_spec, archetype_key="Stormweaver::Arc", playstyle="softcore", budget_tier="endgame"
    )
    inc2 = cache.score_incumbent_tier_b(
        pd, weak_spec, archetype_key="Stormweaver::Arc", playstyle="softcore", budget_tier="endgame"
    )
    assert cache.misses == 1 and cache.hits == 1
    assert inc1["tier_b_fitness"] == pytest.approx(inc2["tier_b_fitness"], rel=1e-12)

    # Real improvement on weak incumbent MUST NOT be skipped!
    space_weak = nf.build_coupled_search_space(
        pd, gd, econ, weak_spec, cls=cls, asc=asc, gem=gem, gear=gear, tier=tier,
        playstyle="softcore", max_candidates=96, rng_seed=77,
    )
    res_imp = nf.run_three_tier_funnel(
        pd, space_weak, backend="rust-native", playstyle="softcore",
        incumbent_tier_b=inc1["tier_b_fitness"], gate_margin=2.0,
    )
    assert res_imp.base_tier_b == pytest.approx(inc1["tier_b_fitness"], rel=1e-9)
    assert res_imp.winner_tier_b >= inc1["tier_b_fitness"]
    assert res_imp.should_certify is True and res_imp.skipped_by_gate is False
    assert res_imp.gate_reason == "passed_tier_b_gate"

    # When incumbent is strictly stronger on the same Tier-B scale -> MUST skip Tier C!
    do_cert, reason = nf.FunnelIncumbentCache.should_certify(
        res_imp.winner_tier_b, res_imp.winner_tier_b + 12.0, gate_margin=2.0
    )
    assert do_cert is False and reason == "skipped_by_tier_b_gate"

    # Brand-new archetype, calibration probe, force_certify, and hc_needs_pass ALWAYS pass gate!
    assert nf.FunnelIncumbentCache.should_certify(-180.0, None) == (True, "no_incumbent")
    assert nf.FunnelIncumbentCache.should_certify(-180.0, 50.0, is_calibration_probe=True) == (True, "calibration_probe")
    assert nf.FunnelIncumbentCache.should_certify(-180.0, 50.0, force_certify=True) == (True, "force_certify")
    assert nf.FunnelIncumbentCache.should_certify(-180.0, 50.0, hc_needs_pass=True) == (True, "hc_needs_pass")


# ---------------------------------------------------------------------------
# 3. Exotic `needs_oracle=True` Freezes Core DPS & Still Optimizes Defenses
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not nf.is_funnel_available(), reason="Rust funnel + poe2_patch_data.bin required")
def test_exotic_needs_oracle_freezes_dps_and_optimizes_defenses(gd, econ):
    """Unmodeled exotic main skill (`Tamed Companion`) freezes exotic DPS and optimizes tree/affixes/survival."""
    pd = nf.get_shared_patch_data()
    assert pd is not None
    tc_idx = pd.lookup_gem("Tamed Companion")
    body_idx = pd.lookup_base("Abyssal Cuirass")
    life_aff = pd.lookup_affix_id("IncreasedLife10")
    fire_aff = pd.lookup_affix_id("FireResist5")
    cold_aff = pd.lookup_affix_id("ColdResist5")
    light_aff = pd.lookup_affix_id("LightningResist5")
    assert tc_idx >= 0 and body_idx >= 0 and life_aff >= 0

    base_comp = pdm.CompiledBuildSpec(
        class_id=2,
        character_level=95,
        main_gem_idx=tc_idx,
        items=[pdm.CompiledItem(slot=4, quality=20, base_idx=body_idx, affixes=[(life_aff, 1, 30.0, 0.0)])],
    )
    aff_res = [a for a in (fire_aff, cold_aff, light_aff) if a >= 0]
    cands = [
        nf.CoupledCandidate(edit_id=0, kind="baseline", label="base", ffi_spec={"edit_id": 0}),
        nf.CoupledCandidate(
            edit_id=1,
            kind="rare_affix",
            label="glass_chest",
            ffi_spec={
                "edit_id": 1,
                "repl_items": [pdm.CompiledItem(slot=4, quality=20, base_idx=body_idx, affixes=[(life_aff, 1, 10.0, 0.0)])],
            },
        ),
        nf.CoupledCandidate(
            edit_id=2,
            kind="rare_affix",
            label="tank_life_res_chest",
            ffi_spec={
                "edit_id": 2,
                "repl_items": [
                    pdm.CompiledItem(
                        slot=4,
                        quality=20,
                        base_idx=body_idx,
                        affixes=[(life_aff, 1, 220.0, 0.0), *[(a, 1, 45.0, 0.0) for a in aff_res]],
                    )
                ],
            },
        ),
    ]
    space = nf.CoupledSearchSpace(
        base_spec={},
        base_compiled=base_comp,
        base_main_nodes=[],
        base_asc_nodes=[],
        base_support_names=[],
        candidates=cands,
        by_edit_id={c.edit_id: c for c in cands},
        verified_rules=na.build_verified_rules_config(),
        verified_meta=None,
        frozen_exotic_dps=320_000.0,
    )
    res = nf.run_three_tier_funnel(
        pd, space, backend="rust-native", playstyle="hardcore", top_k_tier_b=3,
        tier_b_boss_runs=12, tier_b_map_runs=16, force_certify=True,
    )
    assert res.needs_oracle is True
    assert res.n_exotic_frozen == 3
    assert res.winner_candidate.edit_id == 2
    assert res.winner_tier_b > res.base_tier_b


# ---------------------------------------------------------------------------
# 4. Stage 2.2: `_run_loadout` Uses 3-Tier Funnel, Bypasses Inner Lua Loops
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not nf.is_funnel_available(), reason="Rust funnel + poe2_patch_data.bin required")
@pytest.mark.parametrize("backend", ("rust-native", "gpu-megabatch"))
def test_run_loadout_uses_rust_funnel_bypasses_inner_lua_and_zero_drift(gd, econ, pob_worker, monkeypatch, backend):
    """`_run_loadout` produces verified=True, xml_roundtrip_ok=True (0.00% drift) without slow inner Lua loops."""
    def _forbid(*_a, **_k):
        raise AssertionError("Slow legacy inner LuaJIT loop MUST NOT be called in Stage 2 funnel mode!")

    monkeypatch.setattr(trainer, "optimize_passive_tree", _forbid)
    monkeypatch.setattr(trainer, "optimize_support_gems", _forbid)
    monkeypatch.setattr(trainer, "optimize_unique_synergies", _forbid)

    cls = gd.find_class("Sorceress")
    task = {
        "ep_idx": 1,
        "arm_key": "Stormweaver::Arc",
        "class_id": cls.id,
        "ascendancy_name": "Stormweaver",
        "main_skill": "Arc",
        "budget_name": "endgame",
        "mode": "seeded",
        "tree_iterations": 30,
        "playstyle": "softcore",
        "seed": 4242,
        "economy": econ.to_dict(),
        "search_backend": backend,
        "funnel_max_candidates": 96,
    }
    res = trainer._run_loadout(pob_worker, gd, task)
    entry = res["entry"]
    rf = (entry.get("trial_account") or {}).get("rust_funnel")
    assert rf is not None
    assert entry["verified"] is True, res.get("verification")
    assert rf["certified"] is True
    assert rf["skipped_by_gate"] is False
    assert rf["xml_roundtrip_ok"] is True
    assert rf["max_xml_drift_pct"] <= 0.001
    assert rf["tier_a_candidates"] >= 16
    assert rf["tier_b_reranked"] >= 1

    # Negative-margin gate check: non-improving pull skips Tier C with ZERO Lua calls!
    lua_calls = [0]
    orig_eval = pob_worker.evaluate_spec

    def _counting_eval(*a, **k):
        lua_calls[0] += 1
        return orig_eval(*a, **k)

    monkeypatch.setattr(pob_worker, "evaluate_spec", _counting_eval)
    task_skip = dict(task, ep_idx=2, parent=entry, funnel_gate_margin=-50.0)
    res_skip = trainer._run_loadout(pob_worker, gd, task_skip)
    rf_skip = (res_skip["entry"].get("trial_account") or {}).get("rust_funnel")
    assert lua_calls[0] == 0
    assert rf_skip["skipped_by_gate"] is True
    assert rf_skip["certified"] is False


# ---------------------------------------------------------------------------
# 5. Stage 2.3: `pob_optimizer.py` Fast Path (0.00% Drift + Python Fallback)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not nf.is_funnel_available(), reason="Rust funnel + poe2_patch_data.bin required")
def test_pob_optimizer_fast_path_zero_drift_and_python_fallback(gd, econ, pob_worker, monkeypatch):
    """Desktop fast path certifies with 0.00% XML drift; POE2_USE_RUST_ACCEL=0 & backend=python fall back cleanly."""
    tier = BUDGET_TIERS["endgame"]
    cls = gd.find_class("Sorceress")
    asc = gd.find_ascendancy(cls, "Stormweaver")
    gem = gd.find_gem("Arc")
    gear = synthesize_gear_plan(
        gd, gem, tier_name=tier.rare_tier, char_level=tier.character_level,
        economy=econ, max_divines=tier.max_divines, ascendancy_name=asc.name,
    )
    mn, an, ac = nf.build_zero_lua_seed_tree(
        gd, cls, asc, gem, gear.weapon_type, gear.defense_profile, tier, max_passives=100
    )
    sups = nf.pick_zero_lua_supports(gd, gem, tier)[:4]
    spirits = _pick_spirit_gems(
        gd, gem, max_spirit=150, defense_profile=gear.defense_profile,
        weapon_type=gear.weapon_type, offense_profile=gear.offense_profile, gear=gear,
    )
    spec = _build_spec_dict(
        cls, asc, tier.character_level, gem, sups, spirits, gear,
        [*mn, *an], ac, tier.gem_level, tier.gem_quality, dict(HONEST_BOSS_CONFIG), game_data=gd,
    )
    spec["includeExports"] = True
    ev_seed = pob_worker.evaluate_spec(spec)
    assert ev_seed.ok and ev_seed.pob_xml

    # 1) Single-build certified fast path (`optimize_single_build_certified`)
    cert = nf.optimize_single_build_certified(
        pob_worker, gd, econ, spec, cls=cls, asc=asc, gem=gem, gear=gear,
        supports=sups, tier=tier, playstyle="softcore", backend="rust-native",
        max_passives=100, max_candidates=96, rng_seed=42,
    )
    assert cert["ok"] is True
    assert cert["max_xml_drift_pct"] <= 0.001
    assert cert["rust_funnel"]["xml_roundtrip_ok"] is True

    # 2) `optimize_pob_xml` desktop fast path
    res_fast = po.optimize_pob_xml(
        ev_seed.pob_xml,
        mode="keep_gear",
        playstyle="softcore",
        budget_name="endgame",
        optimize_tree=True,
        optimize_supports=True,
        optimize_anoint=True,
        optimize_gear=False,
        auto_fill_missing=False,
        game_data=gd,
        economy=econ,
        worker=pob_worker,
        backend="rust-native",
        rng_seed=42,
    )
    assert res_fast["ok"] is True
    assert "rust_funnel" in res_fast
    assert res_fast["rust_funnel"]["fast_path"] is True
    assert res_fast["rust_funnel"]["xml_roundtrip_ok"] is True
    assert res_fast["rust_funnel"]["max_xml_drift_pct"] <= 0.001

    # 3) Negative control: POE2_USE_RUST_ACCEL=0 falls back cleanly without `rust_funnel`
    monkeypatch.setenv("POE2_USE_RUST_ACCEL", "0")
    res_off = po.optimize_pob_xml(
        ev_seed.pob_xml,
        mode="keep_gear",
        playstyle="softcore",
        budget_name="endgame",
        tree_iterations=2,
        optimize_tree=False,
        optimize_supports=False,
        optimize_anoint=False,
        auto_fill_missing=False,
        game_data=gd,
        economy=econ,
        worker=pob_worker,
        backend="auto",
        rng_seed=42,
    )
    assert res_off["ok"] is True
    assert "rust_funnel" not in res_off


# ---------------------------------------------------------------------------
# 6. Stage 3: Multi-Lane `batch_trainer.py` Smoke Test (`endgame` + `endgame_hc`)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not nf.is_funnel_available(), reason="Rust funnel + poe2_patch_data.bin required")
def test_batch_trainer_multi_lane_endgame_and_hc_zero_downgrades_and_skip_rate(gd, econ, tmp_path: Path):
    """Multi-lane smoke test across endgame + endgame_hc: HC stress gate, 0 downgrades, 0.00% drift, skip_rate > 0."""
    cache_dir = tmp_path / "batch_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    # Pass 1: Cold-start cycle populates verified elites in both `endgame` & `endgame_hc` (triggers HC stress gate!)
    rep1 = batch_trainer.run_batch_training(
        lanes="endgame,endgame_hc",
        backend="gpu-megabatch",
        episodes=4,
        workers=1,
        batch_size=4,
        candidates_per_task=48,
        cache_dir=cache_dir,
        game_data=gd,
        economy=econ,
        class_filter="Sorceress",
        ascendancy_filter="Stormweaver",
        skill_filter="Arc",
        all_skills=False,
        gate_margin=2.0,
        rng_seed=101,
    )
    assert rep1.logical_episodes == 4
    assert rep1.tier_a_candidates_evaluated >= 4 * 16
    assert rep1.tier_b_reranked >= 4
    assert rep1.tier_c_certified >= 2
    assert rep1.max_xml_drift_pct <= 0.001
    assert rep1.hc_stress_checked >= 1  # #8 HC adversarial stress gate ran on endgame_hc finalist!

    arch_sc = MAPElitesArchive(path=cache_dir / "map_elites_endgame.json")
    arch_hc = MAPElitesArchive(path=cache_dir / "map_elites_endgame_hc.json")
    assert "Stormweaver::Arc" in arch_sc.archetypes
    sc_fit_before = arch_sc.archetypes["Stormweaver::Arc"].fitness
    hc_fit_before = (
        arch_hc.archetypes["Stormweaver::Arc"].fitness
        if "Stormweaver::Arc" in arch_hc.archetypes
        else None
    )

    # Pass 2: Warmed archive with tight gate -> MUST skip non-winning candidates BEFORE LuaJIT (tier_c_skip_rate > 0)
    # and MUST NEVER downgrade any archive fitness!
    rep2 = batch_trainer.run_batch_training(
        lanes="endgame,endgame_hc",
        backend="rust-native",
        episodes=6,
        workers=1,
        batch_size=6,
        candidates_per_task=48,
        cache_dir=cache_dir,
        game_data=gd,
        economy=econ,
        class_filter="Sorceress",
        ascendancy_filter="Stormweaver",
        skill_filter="Arc",
        all_skills=False,
        gate_margin=-50.0,
        calibration_interval=0,
        rng_seed=202,
    )
    assert rep2.logical_episodes == 6
    assert rep2.tier_c_skipped > 0
    assert rep2.tier_c_skip_rate > 0.0
    assert rep2.max_xml_drift_pct <= 0.001

    arch_sc_after = MAPElitesArchive(path=cache_dir / "map_elites_endgame.json")
    arch_hc_after = MAPElitesArchive(path=cache_dir / "map_elites_endgame_hc.json")
    assert arch_sc_after.archetypes["Stormweaver::Arc"].fitness >= sc_fit_before - 1e-9
    if hc_fit_before is not None:
        assert arch_hc_after.archetypes["Stormweaver::Arc"].fitness >= hc_fit_before - 1e-9


def test_xml_to_funnel_spec_handles_lua_nil_attributes(gd):
    """PoB2 XML exports `mainActiveSkill='nil'` and `skillMinion='nil'` on some minion/granted groups."""
    import xml.etree.ElementTree as ET
    from poe2_engine.pob_optimizer import _parse_xml_tree_and_skills

    xml_text = (
        '<PathOfBuilding><Build mainSocketGroup="1" level="95"/>'
        '<Tree activeSpec="1"><Spec nodes="54447"/></Tree>'
        '<Skills activeSkillSet="1"><SkillSet id="1">'
        '<Skill mainActiveSkill="nil" enabled="true" label="Swarm">'
        '<Gem nameSpec="Ravenous Swarm" level="20" quality="20" skillMinion="nil" enabled="true"/>'
        '</Skill></SkillSet></Skills>'
        '<Items activeItemSet="1"><ItemSet id="1"/></Items>'
        '<Config activeConfigSet="1"><ConfigSet id="1"/></Config>'
        '</PathOfBuilding>'
    )
    parsed = _parse_xml_tree_and_skills(xml_text, gd)
    cls = gd.find_class("Witch")
    asc = gd.find_ascendancy(cls, "Infernalist")
    gem = gd.find_gem("Ravenous Swarm")
    spec = nf.xml_to_funnel_spec(xml_text, parsed, gd, cls, asc, gem, 95)
    assert spec["skills"][0]["mainActiveSkill"] == 1
    assert "skillMinion" not in spec["skills"][0]["gems"][0]
