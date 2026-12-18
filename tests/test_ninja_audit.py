from dataclasses import replace
import json
import math
from pathlib import Path
from types import SimpleNamespace as NS

import pytest


@pytest.fixture
def audit(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import ninja_audit
    return ninja_audit


def test_roster_runs_twenty_independent_starts_per_rank(audit, monkeypatch):
    families = audit.roster()
    assert len(families) * audit.STARTS == 500
    assert {key for key, f in families.items() if f.playstyle == "hardcore"} == {
        f"HC{i:02d}" for i in range(1, 6)}
    monkeypatch.setattr(audit, "enumerate_archetypes", lambda gd: [
        (NS(id=idx), NS(name=f.ascendancy), NS(name=f.skill)) for idx, f in enumerate(families.values())])

    def same_layout(gd, task, *, include_scaling):
        assert include_scaling and task["max_divines_override"] == math.inf
        return ("example", False, False, False, "example")
    monkeypatch.setattr(audit, "planned_layout", same_layout)
    for family in families.values():
        plan = audit.plan_for(None, family, 125, audit.STARTS)
        assert plan["selected"] == list(range(125, 145))
        assert list(plan["layouts"].values()) == [plan["selected"]]
        for seed in plan["selected"]:
            task = plan["tasks"][str(seed)]
            assert task["seed"] == seed and task["playstyle"] == family.playstyle
            assert (task["main_skill"], task["ascendancy_name"]) == (family.skill, family.ascendancy)
            assert not {"parent", "blueprint", "crossover_donor_nodes", "references"} & task.keys()
            assert task["discovery_trace"] and task["dependency_search"]
            assert not task["economy"]["unique_prices_divine"] and not task["economy"]["jewel_offers"]
            assert task["max_divines_override"] == "unlimited"
        json.dumps(plan, allow_nan=False)


def test_unbounded_equipment_and_links_are_local_to_audit(audit):
    from poe2_engine.config import BUDGET_TIERS
    from poe2_engine.optimizer import _affordable_supports
    from poe2_engine.uniques import unique_search_tier

    normal = BUDGET_TIERS["endgame"]
    task = audit.blind_task("A", "B", 1, 2, "softcore", audit.economy(), normal.max_divines)
    with pytest.raises(ValueError):
        audit.runtime(task)
    unlimited = audit.runtime(dict(task, max_divines_override="unlimited"))
    tier = unique_search_tier(normal, unlimited["max_divines_override"])
    assert tier.max_divines == tier.max_unique_divines == math.inf
    assert replace(tier, max_divines=normal.max_divines,
                   max_unique_divines=normal.max_unique_divines) == normal
    econ = audit.economy()
    econ.unique_prices_divine["Test"] = 1e9
    link = NS(name="Test", is_lineage=True)
    assert not _affordable_supports([link], normal.max_divines, econ)
    assert _affordable_supports([link], tier.max_divines, econ)
    assert math.isfinite(normal.max_divines) and math.isfinite(normal.max_unique_divines)
    assert task["max_divines_override"] == normal.max_divines


def test_only_currency_caps_may_be_nonfinite(audit):
    trace = {"filters": [{"cap": math.inf}], "limit": 1.0, "budget_cap": math.inf}
    assert audit.serializable(trace) == {"filters": [{"cap": "unlimited"}], "limit": 1.0,
                                         "budget_cap": "unlimited"}
    assert audit.serializable({"available": math.inf}) == {"available": "unlimited"}
    for val in (math.inf, -math.inf, math.nan):
        with pytest.raises(ValueError):
            json.dumps(audit.serializable({"dps": val}), allow_nan=False)


def test_frozen_trials_reject_drift_before_reading_references(audit, tmp_path, monkeypatch):
    raw = tmp_path / "blind"
    raw.mkdir()
    plan = dict(selected=[1, 2])
    monkeypatch.setattr(audit, "state", lambda: {"engine": "pinned"})
    audit.dump(tmp_path / "environment.json", audit.state())
    audit.dump(raw / "plans.json", plan)
    audit.dump(raw / "1.json", {"ok": False})
    with pytest.raises(ValueError, match="Incomplete"):
        audit.seal(tmp_path, plan)
    audit.dump(raw / "2.json", {"ok": True})
    audit.dump(tmp_path / "frozen.json", audit.seal(tmp_path, plan))
    monkeypatch.setattr(audit, "load_game_data", lambda **kwargs: None)
    monkeypatch.setattr(audit, "plan_for", lambda *args: plan)
    monkeypatch.setattr(audit, "verify", lambda *args, **kwargs: pytest.fail("unsealed"))
    audit.dump(raw / "1.json", {"ok": True})
    with pytest.raises(ValueError, match="Changed blind trials"):
        audit.review(tmp_path, audit.roster()["SC01"], 1, None, 1)
    audit.dump(tmp_path / "environment.json", {"engine": "changed"})
    with pytest.raises(ValueError, match="cache changed"):
        audit.seal(tmp_path, plan)


def test_reference_pool_excludes_other_leagues_families_and_repeats(audit, tmp_path, monkeypatch):
    sc, hc = (audit.roster()[k] for k in ("SC01", "HC03"))
    player = dict(code="first", url="https://poe.ninja/poe2/builds/conquerorsofwraeclast/character/a/b")
    monkeypatch.setattr(audit, "reference", lambda data, skill: dict(asc=sc.ascendancy))
    audit.dump(tmp_path / "p.json", player)
    audit.check_references(tmp_path, sc)
    with pytest.raises(ValueError, match="league"):
        audit.check_references(tmp_path, hc)
    with pytest.raises(ValueError, match="ascendancy"):
        audit.check_references(tmp_path, replace(sc, ascendancy="other"))
    audit.dump(tmp_path / "q.json", dict(player, code="new"))
    with pytest.raises(ValueError, match="Duplicate"):
        audit.check_references(tmp_path, sc)
    audit.dump(tmp_path / "q.json", dict(player, url=player["url"]+"2", code="other"))
    audit.check_references(tmp_path, sc)


def test_structural_selection_is_per_player_and_ignores_prices(audit):
    from discovery_benchmark import COMPONENTS, choose, structural_match
    row = dict(seed="3", reference="p", name="A")
    for group in COMPONENTS:
        for key in group:
            row[key] = row[key+"_candidate"] = row[key+"_reference"] = 1
    best = structural_match(row)
    tied = structural_match(dict(row, seed="11"))
    second = structural_match(dict(row, seed="1", supports=0))
    other = structural_match(dict(row, seed="3", reference="q"))
    assert choose([second, tied, other, best], structural_only=True) == [best, other]
    assert "cost_band" not in best and "gap" not in best
    assert best["score"] == 1 and second["score"] == .875


def test_review_verifies_before_references_and_keeps_failures(audit, tmp_path, monkeypatch):
    family = audit.roster()["HC03"]
    plan = dict(selected=[15, 16, 17])
    raw = tmp_path / "blind"
    raw.mkdir()
    refs = tmp_path / "refs"
    refs.mkdir()
    monkeypatch.setattr(audit, "state", lambda: {})
    monkeypatch.setattr(audit, "load_game_data", lambda **kwargs: None)
    monkeypatch.setattr(audit, "plan_for", lambda *args: plan)
    audit.dump(tmp_path / "environment.json", {})
    audit.dump(raw / "plans.json", plan)
    for seed, fitness in [(15, 50), (16, 100), (17, 75)]:
        entry = dict(ascendancy_name=family.ascendancy, main_skill=family.skill,
                     playstyle=family.playstyle, fitness=fitness, effective_dps=1,
                     hc_stress_passed=False, pinnacle_deathless_rate=0)
        audit.dump(raw / f"{seed}.json", dict(entry=entry, ok=True))
    audit.dump(tmp_path / "frozen.json", audit.seal(tmp_path, plan))
    events = []

    def verify(folder, plan, economy, budget, *, unlimited):
        assert unlimited and budget is None
        events.append("verify")
        audit.dump(folder / "outcomes.json", {"15": [], "16": ["illegal"], "17": []})
        return [15, 17]

    def check(folder, family):
        events.append("references")
        return audit.fingerprint([], folder)

    def compare(folder, sources, skill, plan, passed, workers):
        events.append("compare")
        assert passed == [15, 17]
        return dict(sources=5, comparisons=123)

    monkeypatch.setattr(audit, "verify", verify)
    monkeypatch.setattr(audit, "check_references", check)
    monkeypatch.setattr(audit, "compare", compare)
    audit.review(tmp_path, family, 15, refs, 1)
    assert events == ["verify", "references", "compare"]
    summary = audit.load(tmp_path / "summary.json")
    assert summary["candidate_player_pairs"] == 10 and summary["differences"] == 123
    assert summary["preferred_seed"] == 17 and summary["mechanics_review"] == "required"
    assert "illegal" in (tmp_path / "performance.csv").read_text()


def test_blind_cli_rejects_references_or_budget(audit, monkeypatch):
    for option in ("--references", "--prices", "--budget", "--blueprint", "--mode"):
        monkeypatch.setattr("sys.argv", ["audit", "generate", "SC01", "--seed", "1", option, "10"])
        with pytest.raises(SystemExit) as exc:
            audit.main()
        assert exc.value.code == 2
