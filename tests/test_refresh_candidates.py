import json
import time
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

import refresh_candidates as replay


def old(skill, score):
    return dict(archetype_key=f"Deadeye::{skill}", ascendancy_name="Deadeye", class_id=2,
                main_skill=skill, budget_tier="endgame", main_nodes=[123], playstyle="softcore",
                one_button=False, fitness=score, supports=["Example"], verified=True,
                witnessed_config={"conditionEnemyFrozen": True}, discovered_combo={"id": "stale"})


def prepare(tmp_path):
    source, queue = tmp_path / "source.json", tmp_path / "candidates.jsonl"
    rows = [old("A", 20), old("B", 80), dict(old("C", 100), verified=False)]
    source.write_text(json.dumps({"archetypes": {r["archetype_key"]: r for r in rows}}))
    saved = source.read_bytes()
    assert replay.prepare_candidates(source, queue) == 2
    assert source.read_bytes() == saved
    return source, queue


def test_new_candidates_only_carry_structural_hints(tmp_path):
    source, queue = prepare(tmp_path)
    rows = [json.loads(line) for line in queue.read_text().splitlines()]
    assert [row["main_skill"] for row in rows] == ["B", "A"]
    assert rows[0]["parent"] == dict(main_nodes=[123], supports=["Example"], budget_tier="endgame")
    with pytest.raises(FileExistsError):
        replay.prepare_candidates(source, source)


def test_refuse_wrong_lane_and_existing_archive(tmp_path):
    source, queue = prepare(tmp_path)
    args = (queue, tmp_path, "endgame", "softcore")
    with pytest.raises(ValueError, match="another lane"):
        replay.run_refresh_slice(*args, True, 1, 0)
    (tmp_path / "map_elites_endgame.json").write_bytes(source.read_bytes())
    with pytest.raises(ValueError, match="Refusing"):
        replay.run_refresh_slice(*args, False, 1, 0)


def test_only_fresh_verified_results_enter_archive(tmp_path, monkeypatch):
    _, queue = prepare(tmp_path)
    calls = []

    class Pool:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def submit(self, fn, task):
            calls.append(task["main_skill"])
            assert "fitness" not in task["parent"]
            assert task["package_search"] and task["early_partner_search"]
            valid = task["main_skill"] == "A"
            entry = replay.ArchiveEntry(
                task["arm_key"], "test", 2, "Ranger", 1, "Deadeye", task["main_skill"],
                [], [], [456], [], {}, "endgame", *([1.] * 13), verified=valid,
            )
            future = Future()
            future.set_result(dict(ok=True, entry=entry.to_dict(), sim={"sim_version": replay.SIM_VERSION},
                                   verification=dict(valid=valid)))
            return future

    monkeypatch.setattr(replay, "ProcessPoolExecutor", Pool)
    args = (queue, tmp_path, "endgame", "softcore", False, 1, time.time() + 600)
    assert replay.run_refresh_slice(*args, cancel_event=SimpleNamespace(is_set=lambda: True))["submitted"] == 0
    assert replay.run_refresh_slice(*args, max_candidates=1)["failed"] == 1
    assert replay.run_refresh_slice(*args, game_data=SimpleNamespace())["verified"] == 1
    attempt = json.loads((tmp_path / "replay.discovery.jsonl").read_text())
    assert attempt["verified"] and attempt["policy"] == "refresh"
    assert replay.run_refresh_slice(*args)["submitted"] == 0
    assert calls == ["B", "A"]
    archive = json.loads((tmp_path / "map_elites_endgame.json").read_text())
    assert archive["arm_reward_sum"] == {"Deadeye::A": 1.}
    assert archive["archetypes"]["Deadeye::A"]["main_nodes"] == [456]
    queue.write_text("")
    with pytest.raises(ValueError, match="Refusing"):
        replay.run_refresh_slice(*args)


def test_a_crashing_candidate_is_skipped_and_the_rest_still_finish(tmp_path, monkeypatch):
    _, queue = prepare(tmp_path)
    pools, calls = [], []

    class Pool:
        """Every worker dies whenever "B" runs, as a real pool does when one of its processes crashes."""

        def __init__(self, **kw):
            pools.append(self)
            self.broken = False

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def submit(self, fn, task):
            calls.append(task["main_skill"])
            future = Future()
            self.broken |= task["main_skill"] == "B"
            if self.broken:
                future.set_exception(replay.BrokenProcessPool("worker died"))
                return future
            entry = replay.ArchiveEntry(
                task["arm_key"], "test", 2, "Ranger", 1, "Deadeye", task["main_skill"],
                [], [], [456], [], {}, "endgame", *([1.] * 13), verified=True)
            future.set_result(dict(ok=True, entry=entry.to_dict(), sim={"sim_version": replay.SIM_VERSION},
                                   verification=dict(valid=True)))
            return future

    monkeypatch.setattr(replay, "ProcessPoolExecutor", Pool)
    args = (queue, tmp_path, "endgame", "softcore", False, 1, time.time() + 600)
    done = replay.run_refresh_slice(*args)
    assert calls == ["B", "A", "B"] and len(pools) == 3 and done["restarts"] == 2
    assert (done["verified"], done["completed"]) == (1, 1)
    assert replay.run_refresh_slice(*args)["submitted"] == 0  # it stays skipped after a restart of the lane


def test_the_replay_goal_counts_what_earlier_sessions_finished(tmp_path, monkeypatch):
    _, queue = prepare(tmp_path)

    class Pool:
        def __init__(self, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def submit(self, fn, task):
            future = Future()
            future.set_result(dict(ok=False, error="unusable"))
            return future

    monkeypatch.setattr(replay, "ProcessPoolExecutor", Pool)
    args = (queue, tmp_path, "endgame", "softcore", False, 1, time.time() + 600)
    closing = SimpleNamespace(is_set=lambda: False, closing=lambda: True)
    assert replay.run_refresh_slice(*args, goal=1, cancel_event=closing)["submitted"] == 0
    assert replay.run_refresh_slice(*args, goal=1)["completed"] == 1
    assert replay.run_refresh_slice(*args, goal=1)["submitted"] == 0
    assert replay.run_refresh_slice(*args, goal=2)["completed"] == 2
