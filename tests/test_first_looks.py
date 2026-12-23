"""Pairs many players use jump the queue. Order only, never a score."""
import csv
import json
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from poe2_engine import trainer
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.discovery_scheduler import DiscoveryScheduler, FirstLooks, played_pairs


def _archive(**scores):
    entry = lambda f: NS(fitness=f, verified=True, to_dict=lambda: {"fitness": f})
    return NS(discovery_state={}, archetypes={f"A::{k}": entry(f) for k, f in scores.items()}, arm_pulls={},
              experimental_search=False, selection=lambda e: e.fitness)


def test_played_pairs_come_first_once_each_and_a_rescored_failure_counts_as_untried():
    # a is a failure that was rescored, b is fine, c is new and d is not in this lane.
    looks = FirstLooks(_archive(a=-20, b=30), ["A::a", "A::b", "A::c"], ["A::d", "A::a", "A::b", "A::c"])
    assert [looks.next(), looks.next(busy={"A::a"})] == ["A::a", "A::c"]
    looks.done("A::a", 25.0)
    looks.done("A::c")
    assert looks.next() is None, "a second failure is an answer"


def test_a_lost_try_starts_once_more_and_a_restart_remembers(tmp_path):
    archive = _archive()
    assert FirstLooks(archive, ["A::a"], ["A::a"]).next() == "A::a"
    archive.discovery_state = json.loads(json.dumps(archive.discovery_state))
    again = FirstLooks(archive, ["A::a"], ["A::a"])
    assert again.next() == "A::a" and again.next() is None


def test_a_first_look_never_reaches_a_score_and_the_hybrid_books_its_time():
    archive = _archive(a=10)
    looks = FirstLooks(archive, ["A::a"], ["A::a"])
    scheduler = DiscoveryScheduler(archive, ["A::a"], [], "hybrid", 3)
    scheduler.adopt(7, looks.next())
    scheduler.finish(7, 90.)
    looks.done("A::a", 99.)
    assert scheduler.cost["evolution"] == 90 and scheduler.attempts["A::a"] == 1
    assert archive.archetypes["A::a"].fitness == 10


def test_the_played_pairs_match_the_shared_table():
    with open(Path(__file__).parents[1] / "docs/research/ninja-top20.csv", encoding="utf-8") as file:
        rows = list(csv.DictReader(file))
    for playstyle, league in (("softcore", "SC"), ("hardcore", "HC")):
        counted = sorted((r for r in rows if r["league"] == league), key=lambda r: -int(r["characters"]))
        pairs = [f"{r['ascendancy']}::{r['main_skill']}" for r in counted]
        assert played_pairs(playstyle)[:len(pairs)] == pairs
        assert {f"{a}::Shield Wall" for a in ("Knight", "Smith of Kitava", "Warbringer", "Titan")} <= set(played_pairs(playstyle))


class _Pool:
    def __init__(self, max_workers):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def terminate(self):
        pass

    def submit(self, fn, task):
        future = Future()
        future.set_result(fn(task))
        return future


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("policy", ["evolution", "hybrid"])
@pytest.mark.parametrize("budget", ["endgame", "ssf"])
def test_the_training_loop_starts_with_the_first_looks_under_both_policies(tmp_path, monkeypatch, workers, policy, budget):
    gd, tasks = load_game_data(auto_extract=False), []

    def episode(task):
        tasks.append(task)
        entry = trainer.ArchiveEntry(task["arm_key"], "cell", task["class_id"], "x", 1, task["ascendancy_name"],
                                     task["main_skill"], [], [], [1], [], {}, "endgame", *([20.] * 13), verified=True)
        return dict(ok=True, entry=entry.to_dict(), sim={}, trials={}, label="", blueprint_id="",
                    verification=dict(valid=True, hard_violations=[], requested_uniques=[]))
    monkeypatch.setattr(trainer, "_execute_episode_core", lambda worker, data, task: episode(task))
    monkeypatch.setattr(trainer, "_parallel_episode_entrypoint", episode)
    monkeypatch.setattr(trainer, "PoBWorker", lambda: NS(close=lambda: None))
    monkeypatch.setattr(trainer, "PoBWorkerPool", _Pool)
    monkeypatch.setattr(trainer, "_export_elites", lambda *a, **k: tmp_path / "export")
    eviscerate, shot = "Master at Arms::Eviscerate", "Deadeye::Ice Shot"
    summary = trainer.train_on_simulator(
        gd, load_economy_snapshot(allow_network=False), episodes=6, workers=workers, budget_name=budget, top_n=0, all_skills=True,
        search_policy=policy, archive_path=tmp_path / "a.json", experience_path=tmp_path / "e.jsonl", out_dir=tmp_path,
        played_pairs=[eviscerate, shot])
    looks = [(t["arm_key"], t["parent"], t["is_stage1_screen"]) for t in tasks if t.get("search_lane") == "first_look"]
    # SSF cannot buy the pair of uniques that supplies Frenzy Charges, so no try is spent on it there.
    played = [shot] if budget == "ssf" else [eviscerate, shot]
    assert looks == [(k, None, False) for k in played]
    assert [t["arm_key"] for t in tasks[:len(looks)]] == played
    assert summary.episodes_run == 6 and len(tasks) == 6
    saved = json.loads((tmp_path / "a.json").read_text(encoding="utf-8"))["discovery_state"]["first_looks"]
    assert saved["done"] == {k: 20. for k in played}
