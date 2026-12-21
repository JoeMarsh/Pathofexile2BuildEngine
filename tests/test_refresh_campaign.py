import json
import sys
import time

import pytest

from run_refresh import LANES, check, fingerprint, launch_limit, lock, state


@pytest.mark.parametrize("free,workers", [(4, 0), (7.9, 0), (8, 1), (12, 3), (22, 8), (64, 8)])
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
    cache = tmp_path / "lanes/0/cache"
    row = dict(main_skill="A", archetype_key="B", playstyle="softcore", fitness=1)
    (cache / "0.json").write_text(json.dumps(dict(total_episodes=1, cells=dict(a=row), archetypes=dict(b=row))))
    (cache / "replay.discovery.jsonl").write_text("{}")
    (tmp_path / "STOP").touch()
    run_refresh.supervise(meta, session)
    dest = next((tmp_path / "checkpoints").glob("stopped-*")) / "0"
    assert (dest / "snapshot.json").exists()
    assert (dest / "replay.discovery.jsonl").read_text() == "{}"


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
