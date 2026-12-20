"""Deterministic offline controls for scheduler, resume and isolation."""
import json
from types import SimpleNamespace

import pytest

from poe2_engine.discovery_scheduler import DiscoveryScheduler, isolated_cache
from poe2_engine.trainer import MAPElitesArchive
from poe2_engine.discovery_log import RunLog


def record(archive, scheduler, seq, key, *, valid=True, seconds=1):
    entry = SimpleNamespace(verified=valid, fitness=50, to_dict=lambda: {"fitness": 50},
                            sim_bosser=40, sim_mapper=20, sim_tank=30, mana_uptime=1,
                            pinnacle_kill_rate=.9, maps_per_hour=12,
                            estimated_divines=20, button_count=2, main_skill=key.split("::")[1],
                            archetype_key=key, combo_partner="", defense_profile="", supports=[])
    if valid:
        archive.archetypes[key] = entry
    archive.arm_pulls[key] = 1
    scheduler.finish(seq, seconds, entry)


def test_parallel_coverage_and_ineligible_arms(tmp_path):
    pool = ["A::x", "B::x", "C::x", "A::y", "B::y", "A::z"]
    archive = MAPElitesArchive(tmp_path / "run.json")
    plan = DiscoveryScheduler(archive, pool, [], "coverage", 123)
    chosen = [plan.choose(i)[1] for i in range(3)]
    assert chosen == ["A::x", "A::y", "A::z"]
    for i, key in enumerate(chosen):
        record(archive, plan, i, key, valid=i != 0)
    assert plan.coverage() == {"x": 2, "y": 1, "z": 0}
    for i in range(3, 6):
        lane, key, _ = plan.choose(i)
        assert lane == "coverage" and key not in chosen
        record(archive, plan, i, key)
    assert not any(plan.coverage().values())


def test_retry_and_interrupted_work(tmp_path):
    archive = MAPElitesArchive(tmp_path / "run.json")
    plan = DiscoveryScheduler(archive, ["A::x"], [], "coverage", 0)
    assert plan.choose(0)[0] == "coverage"
    plan.finish(0, 3, cancelled=True)
    assert not plan.attempts and plan.cost["coverage"] == 3
    for i in (1, 2):
        assert plan.choose(i)[0] == "coverage"
        plan.finish(i, 1)
    assert plan.choose(3)[0] == "evolution"
    assert plan.coverage()["x"] == 1


def test_different_concepts_survive_same_host_and_resume(tmp_path):
    archive = MAPElitesArchive(tmp_path / "run.json")
    key = "B::x"
    candidates = [(key, {"id": k}) for k in ("a", "b")]
    plan = DiscoveryScheduler(archive, [key], candidates, "packages", 123)
    assert plan.choose(0)[2]["id"] == "a"
    plan.finish(0, 10)
    archive.save()
    other = MAPElitesArchive(archive.path)
    resumed = DiscoveryScheduler(other, [key], candidates, "packages", 123)
    assert resumed.choose(0)[2]["id"] == "b"
    assert resumed.cost["packages"] == 10


def test_hybrid_protects_evolution_and_accounts_time(tmp_path):
    archive = MAPElitesArchive(tmp_path / "run.json")
    pool = [f"{n}::x{n}" for n in range(45)]
    plan = DiscoveryScheduler(archive, pool, [(k, {"id": k}) for k in pool], "hybrid", 0)
    lanes = []
    for i in range(30):
        lane, key, bp = plan.choose(i)
        lanes.append(lane)
        if lane == "evolution":
            assert bp is None
        record(archive, plan, i, key, seconds=2 if lane == "packages" else 1)
    assert set(lanes) == {"coverage", "packages", "evolution", "refine"}
    assert all(k in archive.archetypes for k in plan.parents)
    assert plan.cost["packages"] == 2 * lanes.count("packages")
    assert not set(plan.concepts).intersection(plan.parents)


def test_hybrid_polishes_successes_before_full_coverage(tmp_path):
    archive = MAPElitesArchive(tmp_path / "run.json")
    pool = ["A::weak", "A::good", "A::missing", "A::failed"]
    for key, score, maps in zip(pool, (8, 52, 0, 60), (5, 15, 0, 0)):
        if score:
            archive.archetypes[key] = SimpleNamespace(verified=True, fitness=score,
                                                     maps_per_hour=maps, pinnacle_kill_rate=0)
    plan = DiscoveryScheduler(archive, pool, [], "hybrid", 0)
    plan.cost.update(evolution=30, coverage=10, packages=30)
    plan.attempts.update({pool[0]: 7})
    assert plan.coverage()["missing"] == 1
    assert plan.choose(0)[:2] == ("refine", "A::good")


def test_experiments_do_not_import_archive_or_prior_scores(tmp_path):
    (tmp_path / "tree.json").write_text("a")
    (tmp_path / "map_elites_endgame.json").write_text("{}")
    d = isolated_cache(tmp_path, tmp_path / "test")
    assert [x.name for x in d.iterdir()] == ["tree.json"]
    (tmp_path / "tree.json").write_text("b")
    with pytest.raises(ValueError, match="Inputs changed"):
        isolated_cache(tmp_path, d)


def test_attempt_failures_are_retained_even_without_archive_entries(tmp_path):
    audit = RunLog(tmp_path / "archive.json", "coverage", 12)
    audit.begin(dict(ep_idx=2, seed=6, arm_key="A::Comet", main_skill="Comet"))
    audit.finish(2, SimpleNamespace(nodes={}, gems_by_name={}, support_gems_by_name={}),
                 dict(error="failed probe"), None)
    event = json.loads(audit.path.read_text())
    assert event["status"] == "failed" and event["fitness"] is None
    assert any(i.get("rule_id") == "comet_close_cast_control" for i in event["observations"])
    assert audit.summary()["review_leads"]["comet_close_cast_control"] == 1


def test_alternatives_in_frontier_are_measured_and_not_double_counted():
    from poe2_engine.discovery_scheduler import retain_tradeoffs
    frontier = {}
    def add(boss, tank, verified=True):
        retain_tradeoffs(frontier, SimpleNamespace(
            verified=verified, fitness=50, sim_bosser=boss, sim_mapper=10, sim_tank=tank,
            mana_uptime=1.0, estimated_divines=15, button_count=2, main_skill="x",
            archetype_key="A::x", combo_partner="", defense_profile="", supports=[]), None)
    add(50, 25)
    add(35, 60)
    add(10, 10)
    add(100, 100, False)
    assert len(frontier["x"]) == 2
    add(60, 65)
    assert len(frontier["x"]) == 1
