import json
import sys
import time

import pytest

from run_refresh import LANES, check, fingerprint, launch_limit, lock, state


@pytest.mark.parametrize("free,workers", [(4, 0), (8.25, 0), (9.4, 0), (9.5, 2), (12, 4), (17, 8), (64, 8)])
def test_available_memory_limits_parallelism(free, workers):
    assert launch_limit(8, free) == workers
    assert launch_limit(2, free) == min(2, workers)


def prepared(root):
    lanes = {}
    for i, (budget, mode, one_button, workers) in enumerate(LANES):
        lane = root / "lanes" / str(i)
        (lane / "cache").mkdir(parents=True)
        (lane / "candidates.jsonl").write_text("{}")
        lanes[lane.name] = dict(budget=budget, playstyle=mode, one_button=one_button, workers=workers)
    manifest = dict(hours=8, python=sys.version, inputs=fingerprint(root), lanes=lanes)
    (root / "campaign.json").write_text(json.dumps(manifest))
    return check(root)


def test_refresh_is_fresh_and_resume_preserves_original_deadline(tmp_path):
    meta = prepared(tmp_path)
    assert sum(lane["workers"] for lane in meta["lanes"].values()) == 20
    session = state(tmp_path, meta, False)
    assert session["end"] - session["start"] == 8 * 3600
    assert state(tmp_path, meta, True) == session
    with pytest.raises(FileExistsError):
        state(tmp_path, meta, False)
    (tmp_path / "STOP").touch()
    with pytest.raises(ValueError, match="STOP"):
        state(tmp_path, meta, True)


def test_refresh_rejects_changed_inputs_or_unregistered_archive(tmp_path):
    meta = prepared(tmp_path)
    lane = tmp_path / "lanes" / "0"
    (lane / "cache" / "map_elites_endgame.json").write_text("{}")
    with pytest.raises(FileExistsError):
        state(tmp_path, meta, False)
    (lane / "candidates.jsonl").write_text("changed")
    with pytest.raises(ValueError):
        check(tmp_path)


def test_rolling_resume_after_eight_hours_and_stop_snapshot(tmp_path, monkeypatch):
    import run_refresh
    meta = prepared(tmp_path)
    session = state(tmp_path, meta, False, until_stopped=True)
    assert session["end"] is None
    monkeypatch.setattr(time, "time", lambda: session["start"] + 9 * 3600)
    assert state(tmp_path, meta, True) == session
    monkeypatch.setattr(run_refresh, "ROOT", tmp_path)
    cache = tmp_path / "lanes/0/run/cache"
    cache.mkdir(parents=True)
    row = dict(main_skill="A", archetype_key="B", playstyle="softcore", fitness=1)
    (cache / "0.json").write_text(json.dumps(dict(total_episodes=1, cells=dict(a=row), archetypes=dict(b=row))))
    (cache / "replay.discovery.jsonl").write_text("{}")
    (tmp_path / "STOP").touch()
    run_refresh.supervise(meta, session)
    dest = next((tmp_path / "checkpoints").glob("stopped-*")) / "0"
    assert (dest / "snapshot.json").exists()
    assert (dest / "replay.discovery.jsonl").read_text() == "{}"


def test_a_started_run_folder_is_never_silently_reused(tmp_path):
    meta = prepared(tmp_path)
    (tmp_path / "lanes/0/run").mkdir()
    with pytest.raises(FileExistsError):
        state(tmp_path, meta, False)


def test_refresh_rejects_expired_deadline_and_concurrent_writer(tmp_path, monkeypatch):
    meta = prepared(tmp_path)
    session = state(tmp_path, meta, False)
    monkeypatch.setattr(time, "time", lambda: session["end"] + 1)
    with pytest.raises(ValueError, match="Expired"):
        state(tmp_path, meta, True)
    with lock(tmp_path / "writer"):
        with pytest.raises(OSError):
            with lock(tmp_path / "writer"):
                pytest.fail("Second writer obtained lock")


def test_a_session_stops_handing_out_work_before_it_drops_any(tmp_path, monkeypatch):
    import run_refresh
    monkeypatch.setattr(run_refresh, "ROOT", tmp_path)
    monkeypatch.setattr(run_refresh, "free_gb", lambda: 30.)
    end = time.time() + 1000
    deadline = run_refresh.Deadline(end)
    assert not deadline.closing() and not deadline.is_set()
    monkeypatch.setattr(time, "time", lambda: end - run_refresh.DRAIN_SECONDS + 1)
    assert deadline.closing() and not deadline.is_set()
    monkeypatch.setattr(time, "time", lambda: end - 900)
    monkeypatch.setattr(run_refresh, "free_gb", lambda: 4.)
    assert deadline.closing() and not deadline.is_set()
    monkeypatch.setattr(run_refresh, "free_gb", lambda: 30.)
    (tmp_path / "STOP").touch()
    assert deadline.closing() and deadline.is_set()


def test_training_settles_beside_another_program_and_grows_back(tmp_path, monkeypatch, capsys):
    """The real supervisor over two and a half simulated hours, with lanes that follow the real Deadline."""
    import run_refresh
    meta = prepared(tmp_path)
    session = state(tmp_path, meta, False, until_stopped=True)
    begin = session["start"]
    clock, live = [begin], {}
    monkeypatch.setattr(run_refresh, "ROOT", tmp_path)
    monkeypatch.setattr(time, "time", lambda: clock[0])

    def sleep(seconds):
        clock[0] += max(seconds, .5)
        if clock[0] - begin > 9000:
            (tmp_path / "STOP").touch()

    def free():
        # The other program takes 40 GB for 15 of the first 20 minutes and 65 GB once.
        t = clock[0] - begin
        other = 65 if 600 < t < 660 else 40 if t < 1200 and t % 240 > 60 else 5
        return 53. - other - sum(p.cap for p in live.values() if p.returncode is None)

    class Lane:
        def __init__(self, argv, **_):
            get = lambda key: argv[argv.index(key) + 1]
            self.cap, self.returncode = int(get("--cap")), None
            name = get("--lane")
            self.deadline = run_refresh.Deadline(float(get("--block-end")), int(get("--rank")),
                                                 tmp_path / "lanes" / name / "regrow")
            live[name] = self

        def poll(self):
            if self.returncode is None and self.deadline.closing():
                self.returncode = run_refresh.REGROW if self.deadline.growing() else 0
            return self.returncode

        def wait(self):
            while self.poll() is None:
                sleep(5)
            return self.returncode

    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(run_refresh, "free_gb", free)
    monkeypatch.setattr(run_refresh, "share_hints", lambda *_: {})
    monkeypatch.setattr(run_refresh.subprocess, "Popen", Lane)
    run_refresh.supervise(meta, session)
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    events = [(r["event"], (r["timestamp"] - begin) / 60, r) for r in rows]
    squeezes = [t for e, t, _ in events if e == "yielded"]
    assert squeezes and max(squeezes) < 20, "the turn of the hour is no squeeze"
    assert min(r["ceiling"] for e, _, r in events if e == "yielded") == run_refresh.Headroom.LEAST
    assert len({r["lane"] for e, t, r in events if e == "launch" and t < 60}) == 6, "every lane gets its turn"
    last = {r["lane"]: r["workers"] for e, t, r in events if e == "launch" and t < 145}
    assert sum(last.values()) == 20, last
    assert sum(e == "regrow" for e, *_ in events) <= 6, "few restarts"


def test_a_squeeze_ends_the_last_lane_first_and_fewer_workers_come_back(tmp_path, monkeypatch):
    import run_refresh
    clock, free = [1000.], [7.]
    monkeypatch.setattr(run_refresh, "ROOT", tmp_path)
    monkeypatch.setattr(run_refresh, "free_gb", lambda: free[0])
    monkeypatch.setattr(time, "time", lambda: clock[0])
    first, last = (run_refresh.Deadline(9e9, rank) for rank in (0, 5))
    assert last.closing() and not last.is_set() and not first.closing()
    free[0] = 6.
    assert last.is_set() and not first.closing()

    room = run_refresh.Headroom(20)
    free[0] = 24.
    assert room.limit(6, 0, 0) == 6
    room.launched("a", 6)
    assert room.limit(6, 1, 6) == 6
    room.launched("b", 6)
    assert room.limit(2, 2, 12) == 0, "memory that the new lanes have yet to take is not free"
    clock[0] += run_refresh.WARM_SECONDS
    assert room.limit(2, 2, 12) == 2
    assert room.yielded(8) == 180 and room.ceiling == 8
    clock[0] += 5
    assert room.limit(6, 0, 0) == 0 and room.yielded(6) == 175, "lanes of one squeeze wait once"
    clock[0] += 175
    assert room.limit(6, 0, 0) == 2 and room.limit(2, 1, 5) == 0, "a small part of six workers"
    clock[0] += room.CALM
    assert room.limit(6, 0, 0) == 3 and room.ceiling == 10
    room.yielded(0)
    assert room.ceiling == room.LEAST


def test_a_campaign_needs_real_prices_and_says_where_they_came_from(tmp_path):
    from prepare_refresh import market
    path = tmp_path / "economy.json"
    path.write_text(json.dumps(dict(league="Standard", source="poe.ninja", unique_prices_divine={"Mageblood": 420.})))
    with pytest.raises(ValueError, match="prices only 1"):
        market(path)
    assert market(path, allow_unpriced=True)["source"] == "poe.ninja"
    path.write_text(json.dumps(dict(league="New League", source="poe.ninja",
                                    unique_prices_divine={f"Item {i}": 1. for i in range(300)})))
    assert (market(path)["league"], market(path)["source"]) == ("Standard", "poe.ninja, prices from New League")
