"""Bit-exact parity & performance regression tests for rescore optimizations (#2, #3, #4, #6b, #9)."""
from __future__ import annotations

from concurrent.futures import Future
from contextlib import closing
from dataclasses import asdict, replace
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

import reprice_archives as reprice_cli
from poe2_engine import energy_trigger, map_device, rage_pricing, research_search, sim, trainer
from poe2_engine.archive_reprice import reprice_entry, restore_priced_build, _priced_encounter
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness, PoBWorker
from poe2_engine.skill_geometry import resolve_skill_geometry
from poe2_engine.verifier import verify_build_spec


def _base_stats(**overrides) -> BuildStats:
    base = dict(
        life=4200,
        energyShield=1200,
        mana=900,
        manaUnreserved=800,
        manaRegen=180,
        lifeRegen=220,
        physMaxHit=14000,
        fireMaxHit=28000,
        coldMaxHit=28000,
        lightningMaxHit=28000,
        minEleMaxHit=28000,
        chaosMaxHit=14000,
        fireRes=75,
        coldRes=75,
        lightningRes=75,
        chaosRes=60,
        armour=12000,
        evasion=10000,
        evadeChance=55,
        blockChance=30,
        speed=2.4,
        moveSpeedMod=1.25,
        manaCost=25,
        effectiveDPS=420000,
        totalDPS=420000,
        combinedDPS=420000,
        averageDamage=175000,
        areaOfEffectMod=1.3,
        hitChance=100,
        critChance=35,
        critMultiplier=300,
        str=150,
        dex=150,
        int=150,
    )
    base.update(overrides)
    return BuildStats.from_dict(base)


def _eval_from_stats(stats: BuildStats, *, ws2_used: int = 0) -> EvaluationResult:
    return EvaluationResult(
        ok=True,
        character_level=95,
        class_name="Ranger",
        ascendancy_name="Deadeye",
        main_skill_name="Sunder",
        used_passives=100,
        used_ascendancy=8,
        stats=stats,
        weapon_set2_used=ws2_used,
    )


# ---------------------------------------------------------------------------
# Optimization #3: map_device.generate_map LRU cache capacity on 840 maps
# ---------------------------------------------------------------------------
def test_generate_map_cache_hits_on_840_maps():
    assert map_device.generate_map.cache_info().maxsize == 2048
    map_device.generate_map.cache_clear()

    # First pass of 840 unique maps populates cache without eviction.
    for i in range(840):
        map_device.workload(i % 7, i // 7)
    after_first = map_device.generate_map.cache_info()
    assert after_first.currsize == 840
    assert after_first.misses == 840
    assert after_first.hits == 0

    # Second pass of the same 840 maps must achieve 100% cache hits.
    for i in range(840):
        map_device.workload(i % 7, i // 7)
    after_second = map_device.generate_map.cache_info()
    assert after_second.hits == 840
    assert after_second.misses == 840


# ---------------------------------------------------------------------------
# Optimization #2: PricedEncounter.simulate(reuse_boss=...) & paired_score parity
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("playstyle", ["softcore", "hardcore"])
@pytest.mark.parametrize("tier_name", ["endgame", "starter"])
def test_encounter_simulate_reuse_boss_is_bit_exact(playstyle, tier_name):
    gd = load_game_data(auto_extract=False)
    main_gem = gd.find_gem("Sunder")
    boss_ev = _eval_from_stats(_base_stats(), ws2_used=0)
    map_ev = _eval_from_stats(_base_stats(moveSpeedMod=1.35, areaOfEffectMod=1.5), ws2_used=12)
    geo = resolve_skill_geometry("Sunder")
    enc = trainer.PricedEncounter(
        boss_for_sim=boss_ev,
        map_eval_for_sim=map_ev,
        active_clear_gem=None,
        rare_stats=None,
        eff_combo_mult=0.92,
        rotation_notes="",
        main_gem=main_gem,
        playstyle=playstyle,
        budget_name=tier_name,
        main_geometry=geo,
        clear_geometry=geo,
        partner_geometry=None,
        pack_clear_options=[],
    )
    full = enc.simulate(seed=1701, boss_runs=10, map_runs=14)
    reused = enc.simulate(seed=1701, boss_runs=10, map_runs=14, reuse_boss=full)
    assert asdict(reused) == asdict(full)


@pytest.mark.parametrize(
    "buffs, expect_boss_skipped",
    [
        ([], True),  # map-only rules only (Sunder + adjacent pack exposure)
        (["Ghost Dance"], False),
        (["Blink"], False),
        (["Mirage Archer"], False),
        (["Projected Mirage"], False),
        (["Mirage Deadeye"], False),
        (["Fire Spell on Hit"], False),
        (["Shard Scavenger"], False),
    ],
)
def test_paired_score_bit_exact_and_conservative_boss_skip(monkeypatch, buffs, expect_boss_skipped):
    gd = load_game_data(auto_extract=False)
    main_gem = gd.find_gem("Sunder")
    boss_st = _base_stats(activeBuffs=buffs)
    boss_ev = _eval_from_stats(boss_st)
    geo = resolve_skill_geometry("Sunder")
    enc = trainer.PricedEncounter(
        boss_for_sim=boss_ev,
        map_eval_for_sim=boss_ev,
        active_clear_gem=None,
        rare_stats=None,
        eff_combo_mult=1.0,
        rotation_notes="",
        main_gem=main_gem,
        playstyle="softcore",
        budget_name="endgame",
        main_geometry=geo,
        clear_geometry=geo,
        partner_geometry=None,
        pack_clear_options=[],
    )
    official_sim = enc.simulate(seed=1701, boss_runs=10, map_runs=14)

    # Reference paired_score without official_sim (runs full boss + map under experiment()).
    expected = research_search.paired_score(
        enc, 65.0, seed=1701, boss_runs=10, map_runs=14, official_sim=None
    )

    # Now instrument simulate_pinnacle_suite to count boss-suite invocations when official_sim is passed.
    boss_calls = 0
    orig_pinnacle = sim.simulate_pinnacle_suite

    def counted_pinnacle(*args, **kwargs):
        nonlocal boss_calls
        boss_calls += 1
        return orig_pinnacle(*args, **kwargs)

    monkeypatch.setattr(sim, "simulate_pinnacle_suite", counted_pinnacle)
    actual = research_search.paired_score(
        enc, 65.0, seed=1701, boss_runs=10, map_runs=14, official_sim=official_sim
    )
    assert actual == expected
    assert (boss_calls == 0) is expect_boss_skipped


def test_paired_score_zero_rules_and_unknown_assumption_fallback(monkeypatch):
    gd = load_game_data(auto_extract=False)
    main_gem = gd.find_gem("Arc")
    boss_ev = _eval_from_stats(_base_stats(activeBuffs=[]))
    enc = trainer.PricedEncounter(
        boss_for_sim=boss_ev,
        map_eval_for_sim=boss_ev,
        active_clear_gem=None,
        rare_stats=None,
        eff_combo_mult=1.0,
        rotation_notes="",
        main_gem=main_gem,
        playstyle="softcore",
        budget_name="endgame",
        main_geometry=None,
        clear_geometry=None,
        partner_geometry=None,
        pack_clear_options=[],
    )
    official_sim = enc.simulate(seed=1701, boss_runs=10, map_runs=14)
    # Zero rules case: geometry=None has no waystone_adjacent_pack_exposure or Sunder/Shield Wall pattern.
    res_full = research_search.paired_score(enc, 50.0, seed=1701, boss_runs=10, map_runs=14, official_sim=None)
    res_fast = research_search.paired_score(enc, 50.0, seed=1701, boss_runs=10, map_runs=14, official_sim=official_sim)
    assert res_fast == res_full == (None, [])

    # Unknown new assumption in ASSUMPTIONS must conservatively disable boss skip!
    assert research_search._boss_assumptions_may_apply(enc) is False
    monkeypatch.setitem(research_search.ASSUMPTIONS, "hypothetical_future_rule", "desc")
    assert research_search._boss_assumptions_may_apply(enc) is True


# ---------------------------------------------------------------------------
# Optimization #6b: _fastest_clear boss-sim reuse parity
# ---------------------------------------------------------------------------
def test_fastest_clear_reuses_boss_sim_with_bit_exact_result(monkeypatch):
    gd = load_game_data(auto_extract=False)
    main_gem = gd.find_gem("Sunder")
    clear_a = gd.find_gem("Arc")
    clear_b = gd.find_gem("Spark")
    boss_ev = _eval_from_stats(_base_stats())
    solo_main = _eval_from_stats(_base_stats(effectiveDPS=380000, moveSpeedMod=1.20))
    # Close DPS so both pass 1 (SCREEN_SEED) and pass 2 (SCREEN_SEED+1) trigger!
    solo_a = _eval_from_stats(_base_stats(effectiveDPS=390000, moveSpeedMod=1.22))
    solo_b = _eval_from_stats(_base_stats(effectiveDPS=388000, moveSpeedMod=1.22))

    enc = trainer.PricedEncounter(
        boss_for_sim=boss_ev,
        map_eval_for_sim=solo_main,
        active_clear_gem=None,
        rare_stats=None,
        eff_combo_mult=1.0,
        rotation_notes="",
        main_gem=main_gem,
        playstyle="softcore",
        budget_name="endgame",
        main_geometry=resolve_skill_geometry("Sunder"),
        clear_geometry=resolve_skill_geometry("Sunder"),
        partner_geometry=None,
        pack_clear_options=[],
    )
    clear_options = [(None, solo_main, False), (clear_a, solo_a, True), (clear_b, solo_b, True)]
    pack_opts = lambda c, s: []

    # Shrink CLEAR_TRIALS for fast test runtime while exercising both passes.
    monkeypatch.setattr(trainer, "CLEAR_TRIALS", 7)

    # Reference: disable reuse_boss via a thin subclass/wrapper calling simulate(..., reuse_boss=None).
    orig_simulate = trainer.PricedEncounter.simulate
    boss_seeds_seen: list[int] = []
    orig_pinnacle = sim.simulate_pinnacle_suite

    def track_pinnacle(*args, **kwargs):
        boss_seeds_seen.append(kwargs["seed"])
        return orig_pinnacle(*args, **kwargs)

    monkeypatch.setattr(sim, "simulate_pinnacle_suite", track_pinnacle)

    # 1. Optimized run (with boss reuse)
    boss_seeds_seen.clear()
    winner_opt = trainer._fastest_clear(enc, clear_options, pack_opts)
    opt_boss_seeds = list(boss_seeds_seen)

    # 2. Baseline run (forcing reuse_boss=None on every call)
    monkeypatch.setattr(
        trainer.PricedEncounter,
        "simulate",
        lambda self, *, seed, boss_runs, map_runs, reuse_boss=None: orig_simulate(
            self, seed=seed, boss_runs=boss_runs, map_runs=map_runs, reuse_boss=None
        ),
    )
    boss_seeds_seen.clear()
    winner_ref = trainer._fastest_clear(enc, clear_options, pack_opts)
    ref_boss_seeds = list(boss_seeds_seen)

    assert winner_opt.active_clear_gem == winner_ref.active_clear_gem
    assert winner_opt.map_eval_for_sim is winner_ref.map_eval_for_sim
    # At most 1 boss sim per distinct seed in optimized mode vs multiple per seed in baseline!
    assert len(opt_boss_seeds) == len(set(opt_boss_seeds))
    assert len(opt_boss_seeds) < len(ref_boss_seeds)
    assert set(opt_boss_seeds) == set(ref_boss_seeds)


# ---------------------------------------------------------------------------
# Optimization #4: rage_pricing(loaded=True) & energy_trigger config=None
# ---------------------------------------------------------------------------
def test_rage_pricing_loaded_skips_priming_evaluate_spec():
    gd = load_game_data(auto_extract=False)
    gem = gd.find_gem("Earthquake")

    def make_ev(n):
        st = BuildStats.from_dict(dict(
            speed=1, hitChance=100, currentRage=n, rageOnHit=5, rageCost=10,
            effectiveDPS=(100 + n) * (2 if n >= 10 else 1),
        ))
        return NS(stats=st, ok=True, group_witnesses=[], active_weapon_set=1, main_skill_name="Earthquake")

    spec = {
        "skills": [{"gems": [{"name": "Earthquake"}]}],
        "mainSocketGroup": 1,
        "config": {"conditionLeeching": True, "multiplierRage": 7},
    }
    base = make_ev(7)
    spec_calls, fast_calls = [], []

    class FakeWorker:
        def evaluate_spec(self, s):
            spec_calls.append(s["config"]["multiplierRage"])
            return make_ev(s["config"]["multiplierRage"])

        def evaluate_skills_fast(self, skills, main_group=1, config=None, **kw):
            fast_calls.append(config["multiplierRage"])
            return make_ev(config["multiplierRage"])

    w = FakeWorker()
    unloaded = rage_pricing.price_spec(w, gd, gem, (), spec, base, pack=True, loaded=False)
    assert len(spec_calls) == 1 and len(fast_calls) >= 1

    spec_calls.clear()
    fast_calls.clear()
    loaded = rage_pricing.price_spec(w, gd, gem, (), spec, base, pack=True, loaded=True)
    assert len(spec_calls) == 0 and len(fast_calls) >= 1
    assert loaded.factor == unloaded.factor
    assert loaded.dps == unloaded.dps
    assert loaded.summary() == unloaded.summary()


def test_energy_trigger_trials_passes_config_none_when_unchanged(monkeypatch):
    gd = load_game_data(auto_extract=False)
    gem = gd.find_gem("Fireball")
    seen_configs = []
    fake_ev = NS(
        ok=True,
        stats=BuildStats.from_dict({"effectiveDPS": 1000.0, "speed": 2.0, "spiritUnreserved": 120.0}),
        group_witnesses=[],
        active_weapon_set=1,
    )

    class FakeWorker:
        def evaluate_spec(self, s):
            return fake_ev

        def evaluate_skills_fast(self, skills, main_group=1, config=None, include_group_witness=False):
            seen_configs.append(config)
            return fake_ev

    spec = {
        "mainSocketGroup": 1,
        "skills": [{"label": "Main", "enabled": True, "gems": [{"id": gem.id, "name": gem.name, "level": 20, "quality": 0}]}],
        "items": [],
        "config": {"enemyLevel": 82, "enemyIsBoss": "Pinnacle"},
    }
    monkeypatch.setattr(energy_trigger, "open_rule", lambda **kw: True)
    list(energy_trigger.trials(FakeWorker(), gd, NS(gem=gem, tier=NS(character_level=95, gem_level=20, gem_quality=0)), spec))
    assert len(seen_configs) > 10
    assert all(c is None for c in seen_configs)


# ---------------------------------------------------------------------------
# Optimization #9: reprice_archives dynamic RAM throttling & WORKERS control file
# ---------------------------------------------------------------------------
def _make_reprice_args(tmp_path: Path, n_rows: int = 3, **overrides):
    tmp_path.mkdir(parents=True, exist_ok=True)
    in_path = tmp_path / "entries.jsonl"
    out_dir = tmp_path / "out"
    entries = []
    for i in range(n_rows):
        entry = {"main_skill": f"Skill{i}", "fitness": float(i + 1), "verified": True}
        uid = reprice_cli.canonical_id(entry)
        entries.append(dict(id=uid, entry=entry, table="archetypes", key=f"k{i}"))
    in_path.write_text("\n".join(json.dumps(r) for r in entries) + "\n", encoding="utf-8")
    defaults = dict(
        input=[in_path],
        out=out_dir,
        paired=False,
        retry_errors=False,
        cache_dir=tmp_path,
        workers=4,
        min_free_gb=10.0,
        dynamic_throttle=True,
        low_ram_grace_seconds=0.3,
        low_ram_poll_seconds=0.05,
        seed=1701,
        boss_runs=4,
        map_runs=4,
    )
    defaults.update(overrides)
    return NS(**defaults)


def _patch_fake_pool(monkeypatch, *, in_flight_recorder: list[int] | None = None):
    active_futs: list[tuple[Future, dict]] = []

    class FakePool:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def submit(self, fn, row):
            fut: Future = Future()
            rec = dict(
                id=row["id"],
                status="accepted",
                entry=row["entry"],
                xml_roundtrip_checked=True,
                xml_roundtrip_ok=True,
                reasons=[],
            )
            fut.set_result(rec)
            active_futs.append((fut, rec))
            return fut

    def fake_wait(pending, return_when=None):
        if in_flight_recorder is not None:
            in_flight_recorder.append(len(pending))
        # Complete one future per wait call so concurrency cap is observable.
        one = next(iter(pending))
        return {one}, set(pending) - {one}

    monkeypatch.setattr(reprice_cli, "manifest", lambda args: {"schema": 1})
    monkeypatch.setattr(reprice_cli, "ProcessPoolExecutor", FakePool)
    monkeypatch.setattr(reprice_cli, "wait", fake_wait)


def test_reprice_archives_dynamic_throttle_survives_transient_ram_spike(tmp_path, monkeypatch):
    args = _make_reprice_args(tmp_path, n_rows=2, workers=2, min_free_gb=10.0,
                              low_ram_grace_seconds=1.0, low_ram_poll_seconds=0.05)
    _patch_fake_pool(monkeypatch)
    # Start below reserve (8.0 GB, above critical 6.0 GB) for 3 checks, then recover to 12.0 GB!
    ram_seq = iter([8.0, 8.0, 8.0, 12.0, 12.0, 12.0, 12.0])
    monkeypatch.setattr(reprice_cli, "free_gb", lambda: next(ram_seq, 12.0))
    sleeps = []
    monkeypatch.setattr(reprice_cli.time, "sleep", lambda s: sleeps.append(s))

    rc = reprice_cli.run(args)
    assert rc == 0
    assert len(sleeps) >= 1
    summary = json.loads((args.out / "summary.json").read_text(encoding="utf-8"))
    assert summary["completed"] == 2 and summary["accepted"] == 2


def test_reprice_archives_dynamic_throttle_exits_on_persistent_or_critical_low_ram(tmp_path, monkeypatch):
    # 1. Persistent below reserve for full grace window -> exit LOW_MEMORY (75)
    args_persist = _make_reprice_args(tmp_path / "p", n_rows=2, workers=2, min_free_gb=10.0,
                                      low_ram_grace_seconds=0.15, low_ram_poll_seconds=0.05)
    _patch_fake_pool(monkeypatch)
    monkeypatch.setattr(reprice_cli, "free_gb", lambda: 8.0)
    assert reprice_cli.run(args_persist) == reprice_cli.LOW_MEMORY

    # 2. Critical low RAM (< max(4.0, min_free_gb - 4.0) = 6.0 GB) -> exit immediately without sleeping
    args_crit = _make_reprice_args(tmp_path / "c", n_rows=2, workers=2, min_free_gb=10.0,
                                   low_ram_grace_seconds=30.0, low_ram_poll_seconds=3.0)
    _patch_fake_pool(monkeypatch)
    monkeypatch.setattr(reprice_cli, "free_gb", lambda: 4.5)
    sleeps = []
    monkeypatch.setattr(reprice_cli.time, "sleep", lambda s: sleeps.append(s))
    assert reprice_cli.run(args_crit) == reprice_cli.LOW_MEMORY
    assert sleeps == []

    # 3. PAUSE file appearing during the grace window exits immediately with LOW_MEMORY (75)
    args_pause = _make_reprice_args(tmp_path / "pause", n_rows=2, workers=2, min_free_gb=10.0,
                                    low_ram_grace_seconds=30.0, low_ram_poll_seconds=0.05)
    _patch_fake_pool(monkeypatch)
    monkeypatch.setattr(reprice_cli, "free_gb", lambda: 8.0)

    def create_pause_on_sleep(_):
        (args_pause.out / "PAUSE").write_text("", encoding="utf-8")

    monkeypatch.setattr(reprice_cli.time, "sleep", create_pause_on_sleep)
    assert reprice_cli.run(args_pause) == reprice_cli.LOW_MEMORY


def test_reprice_archives_workers_control_file_caps_inflight_tasks(tmp_path, monkeypatch):
    args = _make_reprice_args(tmp_path, n_rows=5, workers=4, min_free_gb=10.0)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "WORKERS").write_text("2\n", encoding="utf-8")
    in_flight: list[int] = []
    _patch_fake_pool(monkeypatch, in_flight_recorder=in_flight)
    monkeypatch.setattr(reprice_cli, "free_gb", lambda: 24.0)

    rc = reprice_cli.run(args)
    assert rc == 0
    assert in_flight and max(in_flight) == 2
    assert reprice_cli._worker_cap(args.out, 4) == 2
    (args.out / "WORKERS").write_text("not-a-number", encoding="utf-8")
    assert reprice_cli._worker_cap(args.out, 4) == 4


# ---------------------------------------------------------------------------
# End-to-end real PoBWorker parity on archived builds (socket, rage, map-only, boss+map)
# ---------------------------------------------------------------------------
import os
_REPO_ROOT = Path(__file__).resolve().parents[1]
ARCHIVE_V320 = Path(
    os.environ.get("POE2_BENCH_ARCHIVE_V320")
    or next(
        (p / "build/phase-a2-defects/release/v320/tuned/map_elites_endgame.json" for p in (_REPO_ROOT, *_REPO_ROOT.parents)
         if (p / "build/phase-a2-defects/release/v320/tuned/map_elites_endgame.json").is_file()),
        _REPO_ROOT / "build/phase-a2-defects/release/v320/tuned/map_elites_endgame.json",
    )
)
REAL_KEYS = (
    ("Ritualist::Explosive Spear", "socket", True),
    # v3.39: historical v3.20 Shaman::Whirling Assault relied on Lingering Illusion -> Charged Staff
    # Power Charges (closed by `comet_charged_payoffs`) and now cleanly rejects; use a v3.39-valid
    # socket-priced archive build instead and assert the rejection below.
    ("Abyssal Lich::Arc", "socket", True),
    ("Oracle::Shield Wall", "verifier", True),
    ("Amazon::Storm Wave", "verifier", False),
    ("Stormweaver::Wind Blast", "verifier", True),
)


@pytest.mark.skipif(not ARCHIVE_V320.is_file(), reason="local v320 tuned archive not present")
def test_real_archived_builds_reprice_and_paired_parity():
    from poe2_engine.archive_reprice import Rejected

    data = json.loads(ARCHIVE_V320.read_text(encoding="utf-8-sig"))
    gd = load_game_data(auto_extract=False)
    eco = load_economy_snapshot(allow_network=False)

    with closing(PoBWorker()) as worker:
        # Stale v3.20 Charged Staff build with unverified Lingering Illusion Power Charges must reject.
        with pytest.raises(Rejected) as exc_info:
            restore_priced_build(worker, gd, eco, trainer.ArchiveEntry.from_dict(data["archetypes"]["Shaman::Whirling Assault"]))
        assert "charged_staff_without_power_charges" in exc_info.value.args
        for key, expected_pricing, expect_boss_skip in REAL_KEYS:
            raw = data["archetypes"][key]
            a = trainer.ArchiveEntry.from_dict(raw)
            b = restore_priced_build(worker, gd, eco, a)
            assert b.pricing == expected_pricing
            assert b.report.valid and b.report.xml_roundtrip_ok

            # Verify loaded=True vs loaded=False bit-exactness in verify_build_spec
            rep_unloaded = verify_build_spec(
                worker, gd, b.spec, b.gem, tier=b.tier, one_button=a.one_button,
                run_partner_ablation=bool(b.combo), inspect_roundtrip_xml=False, loaded=False,
            )
            rep_loaded = verify_build_spec(
                worker, gd, b.spec, b.gem, tier=b.tier, one_button=a.one_button,
                run_partner_ablation=bool(b.combo), inspect_roundtrip_xml=False, loaded=True,
            )
            assert rep_loaded.valid == rep_unloaded.valid
            assert rep_loaded.witnessed_effective_dps == rep_unloaded.witnessed_effective_dps
            assert rep_loaded.witnessed_config == rep_unloaded.witnessed_config
            assert rep_loaded.hard_violations == rep_unloaded.hard_violations
            assert rep_loaded.partner_lift_pct == rep_unloaded.partner_lift_pct

            # Verify paired_score bit-exact parity with/without official_sim
            _priced_encounter(worker, gd, a, b)
            official_sim = b.encounter.simulate(seed=1701, boss_runs=10, map_runs=14)
            assert research_search._can_reuse_official_boss(b.encounter, official_sim, 10) is expect_boss_skip
            p_full = research_search.paired_score(
                b.encounter, b.score.overall, seed=1701, boss_runs=10, map_runs=14, official_sim=None,
            )
            p_fast = research_search.paired_score(
                b.encounter, b.score.overall, seed=1701, boss_runs=10, map_runs=14, official_sim=official_sim,
            )
            assert p_fast == p_full
