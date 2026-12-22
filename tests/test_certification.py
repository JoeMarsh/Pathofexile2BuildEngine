"""T2: certification cannot be satisfied by a cache substitution, an undersized budget or an incomplete run."""

from __future__ import annotations

from dataclasses import replace

import pytest

from poe2_engine import certification as cert
from poe2_engine.certification import (CertificationCache, PROGRESSIVE_BUDGETS, certify_build,
                                       compute_certification_cache_key, is_release_certified, wilson_lower_bound)
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import GroupWitness
from test_sim_v3 import _make_eval, _make_stats

TANK = dict(effective_dps=420000., lightning_dps=420000., speed=2.4, life=1., energy_shield=11500., chaos_immune=True,
            es_regen=220., es_leech_rate=300., es_recharge_rate=2800., es_recharge_delay=2.2, evasion=18000.,
            evade_chance=68., deflect_chance=50., phys_max_hit=12000., min_ele_max_hit=42000., chaos_max_hit=1e9,
            total_ehp=110000., mana=1200., mana_unreserved=950., mana_cost=22., mana_regen=120.,
            active_buffs=["Convalescence", "Ghost Dance", "Herald of Thunder"])
WEAK = dict(effective_dps=20000., life=300., life_regen=0., life_leech_rate=0., phys_max_hit=300., min_ele_max_hit=800.,
            chaos_max_hit=300., total_ehp=450.)
STAGE = "promising"  # a real stage that is quick enough for a unit test
MAPS, BOSSES = PROGRESSIVE_BUDGETS[STAGE]


@pytest.fixture(scope="module")
def gem():
    return load_game_data().gems_by_name["Lightning Arrow"]


def ev(stats, asc="Acolyte of Chayula"):
    return _make_eval(_make_stats(**stats), asc, "Lightning Arrow")


def run(gem, **kw):
    kw.setdefault("playstyle", "hardcore")
    kw.setdefault("stage", STAGE)
    return certify_build(ev(TANK), gem, clear_gem=gem, **kw)


@pytest.fixture(scope="module")
def strong(gem, tmp_path_factory):
    cache = CertificationCache(path=tmp_path_factory.mktemp("cert") / "cache.json")
    return run(gem, map_evaluation=ev(TANK), cache=cache), cache


def test_strong_build_passes_its_stage_with_requested_and_completed_counts_equal(strong):
    rep, _ = strong
    assert rep.certified and rep.failed_gates == [] and not rep.from_cache
    assert (rep.map_runs_requested, rep.map_runs_completed) == (MAPS, MAPS)
    assert (rep.boss_runs_requested, rep.boss_runs_completed) == (BOSSES, BOSSES)
    assert not is_release_certified(rep, "hardcore"), "a promotion stage is not qualification for the role"


def test_weak_map_substitution_cannot_reuse_the_strong_result(gem, strong):
    """Review control `weak_cached`: same boss evaluation, weak map evaluation, shared cache."""
    good, cache = strong
    weak_cached = run(gem, map_evaluation=ev(WEAK), cache=cache)
    weak_fresh = run(gem, map_evaluation=ev(WEAK), cache=None)
    assert weak_cached.cache_key != good.cache_key and not weak_cached.from_cache
    assert not weak_cached.certified and not weak_fresh.certified
    assert weak_cached.to_dict() == weak_fresh.to_dict(), "cached and fresh agree"
    assert any(g.startswith(("hc_map_death", "incomplete_budget")) for g in weak_cached.failed_gates)
    again = run(gem, map_evaluation=ev(TANK), cache=cache)
    assert again.from_cache and again.to_dict() == good.to_dict()


@pytest.mark.parametrize("bad", [0, -3, True, 1.5, "40"])
def test_invalid_overrides_are_rejected(gem, bad):
    with pytest.raises(ValueError, match="positive whole number"):
        run(gem, map_runs_override=bad)
    with pytest.raises(ValueError, match="positive whole number"):
        run(gem, boss_runs_override=bad)
    with pytest.raises(ValueError, match="Unknown certification stage"):
        run(gem, stage="made_up")


@pytest.mark.parametrize("k", [1, 2])
def test_undersized_release_override_runs_but_cannot_certify(gem, k):
    """Review control `hc_release override`: one map and four bosses used to pass a stage of thousands."""
    rep = run(gem, stage="hc_release", map_runs_override=k, boss_runs_override=k)
    assert not rep.certified and not is_release_certified(rep, "hardcore")
    assert "below_stage_minimum({}/{}m,{}/{}b)".format(k, PROGRESSIVE_BUDGETS["hc_release"][0], k, PROGRESSIVE_BUDGETS["hc_release"][1]) in rep.failed_gates
    assert rep.map_runs_requested == k and rep.boss_runs_requested == k
    if rep.boss_runs_completed != k:
        assert any(g.startswith("trial_count_mismatch") for g in rep.failed_gates), "requested and actual must agree"


def test_incomplete_run_cannot_certify(gem):
    rep = certify_build(ev(TANK), gem, playstyle="hardcore", stage=STAGE, map_evaluation=ev(WEAK), clear_gem=gem)
    assert not rep.certified
    if rep.map_runs_completed < rep.map_runs_requested:
        assert not rep.completed_full_budget and any(g.startswith("incomplete_budget") for g in rep.failed_gates)


def _stored(rep, **over):
    return {**rep.to_dict(), **over}


@pytest.mark.parametrize("tamper, reason", [
    (dict(map_runs_completed=1), "incomplete"),
    (dict(map_runs_requested=1, map_runs_completed=1), "requested"),
    (dict(stage="hc_release"), "stage"),
    (dict(sim_version="old"), "sim"),
    (dict(failed_gates=["hc_map_death(50.00%)"]), "gates"),
    (dict(cache_key="someone-elses-key"), "key"),
    (dict(unknown_field=1), "schema"),
])
def test_cache_hits_are_held_to_the_same_minima_as_fresh_runs(gem, strong, tmp_path, tamper, reason):
    good, _ = strong
    cache = CertificationCache(path=tmp_path / "cache.json")
    cache.put(good.cache_key, _stored(good, **tamper))
    rep = run(gem, map_evaluation=ev(TANK), cache=cache)
    assert not rep.from_cache, f"a stored record with a bad {reason} is recomputed, not trusted"
    assert rep.to_dict() == good.to_dict()
    assert cache.get(good.cache_key) == good.to_dict(), "the bad record is replaced"


def test_record_defects_name_each_weakness(strong):
    good, _ = strong
    ok = good.to_dict()
    assert cert._record_defects(ok, STAGE, key=good.cache_key, req_maps=MAPS, req_bosses=BOSSES) == []
    low = {**ok, "map_runs_requested": 6, "map_runs_completed": 6}
    assert any(d.startswith("below_stage_minimum") for d in cert._record_defects(low, STAGE))
    assert "requested_budget_mismatch" in cert._record_defects(ok, STAGE, req_maps=MAPS + 60, req_bosses=BOSSES)
    failed = {**ok, "certified": False, "map_runs_completed": 3, "completed_full_budget": False}
    assert cert._record_defects(failed, STAGE) == [], "an honest failure is a valid record"


def test_key_changes_with_every_input_the_run_reads(gem, monkeypatch):
    base_eval, map_eval = ev(TANK), ev(TANK)

    def key(evaluation=base_eval, map_evaluation=map_eval, stage=STAGE, seed=1, maps=24, bosses=24, ps="hardcore", **kw):
        return compute_certification_cache_key(evaluation.stats, "Lightning Arrow", ps, stage, seed=seed, map_runs=maps,
                                               boss_runs=bosses, evaluation=evaluation, map_evaluation=map_evaluation, **kw)

    base = key()
    assert key() == base, "deterministic"
    witness = GroupWitness.from_dict({"index": 2, "gemName": "Orb of Storms", "speed": 1.1})
    variants = {
        "map evaluation": key(map_evaluation=ev(WEAK)),
        "no map evaluation": key(map_evaluation=None),
        "ascendancy": key(evaluation=ev(TANK, asc="Deadeye")),
        "action model": key(evaluation=replace(base_eval, group_witnesses=[witness])),
        "weapon set": key(evaluation=replace(base_eval, active_weapon_set=2)),
        "stage": key(stage="contender"),
        "seed": key(seed=2),
        "map budget": key(maps=25),
        "boss budget": key(bosses=25),
        "playstyle": key(ps="softcore"),
        "tier": key(tier_name="starter"),
        "clear skill": key(clear_skill="Arc"),
        "preview revision": key(pob_rev="other"),
        "game data": key(game_data_hash="other"),
        "rotation": key(combo_rotation_mult=1.1),
    }
    assert len({base, *variants.values()}) == len(variants) + 1, variants
    monkeypatch.setattr(cert, "_registry_digest", lambda: "edited")
    assert key() != base, "a registry edit invalidates stored results"
    monkeypatch.undo()
    monkeypatch.setitem(cert.PROGRESSIVE_BUDGETS, STAGE, (30, 30))
    assert key() != base, "changed stage minima invalidate stored results"
    monkeypatch.undo()
    import poe2_engine.sim as sim

    monkeypatch.setitem(sim.EXECUTION_PROFILES, "competent", 0.99)
    assert key() != base, "changed execution profiles invalidate stored results"


def test_experimental_run_is_never_certified_or_cached(gem, tmp_path):
    from poe2_engine.research_search import experiment

    cache = CertificationCache(path=tmp_path / "cache.json")
    with experiment({"ghost_dance_shroud_recovery"}):
        rep = run(gem, map_evaluation=ev(TANK), cache=cache)
    assert not rep.certified and "experimental_rules_active" in rep.failed_gates
    assert cache.get(rep.cache_key) is None


def test_exposure_reports_samples_and_withholds_what_was_not_measured(strong):
    rep, _ = strong
    exp = rep.exposure
    assert exp["mapping"]["runs"] == MAPS and exp["bossing"]["runs"] == BOSSES
    assert exp["mapping"]["scenarios"] > 0 and exp["mapping"]["packs"] > 0 and exp["bossing"]["encounters"]
    assert 0.80 < exp["mapping"]["deathless_lower_95"] < 1.0, "clean runs do not show a 100% rate"
    assert exp["incoming_hits"] == "not_instrumented" and exp["defensive_conclusion"] == "withheld"
    assert wilson_lower_bound(0, 0) == 0.0 and wilson_lower_bound(24, 24) == pytest.approx(0.8620, abs=1e-3)
    assert wilson_lower_bound(2000, 2000) > 0.998


def test_only_qualifying_stages_count_as_release_certification(strong):
    good, _ = strong
    assert set(cert.QUALIFYING_STAGES["hardcore"]) == {"hc_finalist", "hc_release"}
    maps, bosses = PROGRESSIVE_BUDGETS["hc_finalist"]
    full = replace(good, stage="hc_finalist", map_runs_requested=maps, map_runs_completed=maps,
                   boss_runs_requested=bosses, boss_runs_completed=bosses)
    assert is_release_certified(full, "hardcore") and not is_release_certified(full, "softcore")
    assert not is_release_certified(replace(full, map_runs_completed=maps - 1), "hardcore")
    assert not is_release_certified(replace(full, map_runs_requested=42, map_runs_completed=42), "hardcore")
    assert not is_release_certified(replace(full, certified=False), "hardcore")
    assert PROGRESSIVE_BUDGETS["hc_release"] == (2000, 1250)
