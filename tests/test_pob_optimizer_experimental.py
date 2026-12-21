"""Research estimates stay separate from the verified optimizer and its save code."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from poe2_engine import pob_optimizer as opt
from poe2_engine.research_search import ASSUMPTIONS, applying
from poe2_engine.scoring import joint_fitness


RULE = "waystone_adjacent_pack_exposure"


def test_experimental_finalist_is_replayed_with_same_seed_and_rules_reset():
    calls = []

    def simulate(name, **settings):
        on = applying(RULE)
        calls.append((name, on, settings))
        value = (90 if on else 20) if name == "candidate" else 45
        return SimpleNamespace(combined_sim_score=value)

    report = opt._research_comparison(
        simulate, [("optimized", "build", [], 50, 45), ("experimental", "candidate", [], 50, None)],
        trainer_status="experimental",
    )
    assert [active for _, active, _ in calls] == [True, False, True]
    assert all(settings == dict(wits_for_sim=[], seed=2026, boss_runs=24, map_runs=24)
               for _, _, settings in calls)
    assert report["selected"] == "experimental"
    assert report["rows"][1]["verified_fitness"] == joint_fitness(50, 20)
    assert report["rows"][1]["experimental_fitness"] == joint_fitness(50, 90)
    assert report["assumptions"] == {RULE: ASSUMPTIONS[RULE]}
    assert not applying(RULE)


def test_no_active_assumptions_has_no_research_winner():
    report = opt._research_comparison(
        lambda *args, **kw: SimpleNamespace(combined_sim_score=95),
        [("optimized", None, [], 40, 30)], trainer_status="constrained",
    )
    assert report["status"] == "no_assumptions" and report["selected"] is None
    assert report["rows"][0]["experimental_fitness"] == joint_fitness(40, 30)


def test_experimental_tie_retains_verified_choice():
    def simulate(*args, **kwargs):
        assert applying(RULE)
        return SimpleNamespace(combined_sim_score=50)

    report = opt._research_comparison(
        simulate, [(key, None, [], 50, 45) for key in ("original", "optimized", "experimental")],
        trainer_status="experimental",
    )
    assert report["selected"] == "optimized"


def test_research_exception_cannot_leave_assumption_enabled():
    def simulate(*args, **kw):
        assert applying(RULE)
        raise RuntimeError("failed replay")

    with pytest.raises(RuntimeError, match="failed replay"):
        opt._research_comparison(simulate, [("original", None, [], 40, 30)], trainer_status="constrained")
    assert not applying(RULE)


def test_experimental_search_has_independent_selection_and_files(monkeypatch, tmp_path):
    seen = []
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "constants.json").write_text("{}")

    def train(gd, econ, **kwargs):
        seen.append(kwargs)
        for name, score, estimate, rules, valid in (
            ("invalid", 100, 100, [RULE], False),
            ("verified", 55, 60, [RULE], True),
            ("experimental", 42, 70, [RULE], True),
            ("missing", 30, 95, [], True),
        ):
            entry = SimpleNamespace(verified=valid, main_skill="main", ascendancy_name="asc",
                                    fitness=score, experimental_fitness=estimate, experimental_rules=rules,
                                    effective_dps=100, combo_partner=name)
            kwargs["candidate_cb"](entry, {"xml": name})

    monkeypatch.setattr(opt, "train_on_simulator", train)
    worker = SimpleNamespace(evaluate_spec=lambda spec: SimpleNamespace(
        ok=True, pob_xml=spec["xml"], stats=SimpleNamespace(disabled_item_slots=[])))
    args = (worker, None, None, cache, SimpleNamespace(name="class"), SimpleNamespace(name="asc"),
            SimpleNamespace(name="main"), "endgame", "softcore", 95, 10, 4, 1, 42, lambda m: None, None)
    verified, _ = opt._focused_candidate(*args)
    trial, info = opt._focused_candidate(*args, experimental=True)
    assert verified == "verified" and trial == "experimental"
    assert info["fitness"] == 42 and info["status"] == "experimental"
    assert "experimental_search" not in seen[0] and seen[1]["experimental_search"] is True
    for key in ("cache_dir", "archive_path", "experience_path", "out_dir"):
        assert seen[0][key] != seen[1][key]
        assert all(not Path(run[key]).exists() for run in seen)


def test_real_gear_locked_comparison_preserves_verified_output(monkeypatch):
    from test_pob_optimizer_geometry import _build_portable_mana_starved_shield_wall_sunder_xml, _resolve_cache_dir
    from poe2_engine.data_extractor import load_game_data

    def forbidden(*args, **kwargs):
        pytest.fail("A constrained import must not run a separate gear search")

    monkeypatch.setattr(opt, "_focused_candidate", forbidden)
    source = _build_portable_mana_starved_shield_wall_sunder_xml()
    args = dict(game_data=load_game_data(cache_dir=_resolve_cache_dir(), auto_extract=False),
                optimize_supports=False, optimize_tree=False, optimize_anoint=False, optimize_gear=False,
                optimize_skill_kit=False, rng_seed=42)
    baseline = opt.optimize_pob_xml(source, **args)
    paired = opt.optimize_pob_xml(source, compare_experimental=True, **args)
    assert baseline["ok"] and paired["ok"]
    assert "experimental" not in baseline
    for key in ("original", "optimized", "changes", "deltas", "improved"):
        assert baseline[key] == paired[key]
    trial = paired["experimental"]
    assert trial["trainer_status"] == "constrained" and trial["status"] == "compared"
    assert "pob_code" not in trial
    assert set(trial["assumptions"]) <= set(ASSUMPTIONS)
    assert {row["source"] for row in trial["rows"]} == {"original", "optimized"}
    assert not applying(RULE)


@pytest.mark.parametrize("failure", ["unavailable", "guardrails"])
def test_failed_optional_trainer_keeps_verified_snapshots(monkeypatch, failure):
    from test_pob_optimizer_geometry import _build_portable_mana_starved_shield_wall_sunder_xml, _resolve_cache_dir
    from poe2_engine.data_extractor import load_game_data

    calls = []
    source = _build_portable_mana_starved_shield_wall_sunder_xml()

    def candidate(*args, **kwargs):
        calls.append(kwargs.get("experimental", False))
        if calls[-1]:
            if failure == "guardrails":
                return source, {"status": "experimental"}
            raise RuntimeError("no research worker")
        return None, {"status": "unverified", "selected": False}

    if failure == "guardrails":
        from dataclasses import replace

        price = opt._price_xml_rotation

        def guarded(*args, **kwargs):
            xml, raw, dps, duty, rage = price(*args, **kwargs)
            st = replace(raw.stats, total_ehp=100 if calls else 40_000, disabled_item_slots=[],
                         req_str=0, req_dex=0, req_int=0, spirit_unreserved=10)
            return (xml + (" " if calls else ""), replace(raw, stats=st), max(dps, 10_000), duty, rage)

        monkeypatch.setattr(opt, "_price_xml_rotation", guarded)
    monkeypatch.setattr(opt, "_focused_candidate", candidate)
    result = opt.optimize_pob_xml(
        source, mode="full_upgrade", full_episodes=1, auto_fill_missing=False,
        game_data=load_game_data(cache_dir=_resolve_cache_dir(), auto_extract=False),
        compare_experimental=True, rng_seed=42,
    )
    assert calls == [False, True]
    assert result["ok"] and result["optimized"]["pob_code"]
    assert result["trainer_search"]["status"] == "unverified"
    assert result["experimental"]["trainer_status"] == failure
    assert "pob_code" not in result["experimental"]
    assert result["original"]["score"] == result["optimized"]["score"]
    assert not applying(RULE)
