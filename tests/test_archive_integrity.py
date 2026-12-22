"""A1: archive, cache and feedback state survives damage, interruption and competing writers.

Every path here is a pytest temporary directory. Nothing touches a live archive.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest

from poe2_engine import archive_store
from poe2_engine.archive_store import (
    ArchiveConflictError,
    ArchiveCorruptError,
    ArchiveError,
    ArchiveWriteBlocked,
    atomic_write_json,
    backup_path,
    load_derived_cache,
    load_validated,
    quarantine,
    restore_last_good,
)
from poe2_engine.trainer import ArchiveEntry, MAPElitesArchive, load_all_tier_archives, reset_archive_file


def _entry(skill: str = "Arc", fitness: float = 100.0, **extra) -> ArchiveEntry:
    base = dict(
        archetype_key=f"Stormweaver::{skill}", behavior_cell="boss_mid|map_mid|tank_mid", class_id=1,
        class_name="Sorceress", ascendancy_id=1, ascendancy_name="Stormweaver", main_skill=skill,
        supports=["Controlled Destruction"], spirit_gems=[], main_nodes=[1, 2], ascendancy_nodes=[3],
        attribute_choices={"str": 1}, budget_tier="endgame", estimated_divines=5.0, pob_score=1.0,
        sim_combined=50.0, sim_bosser=50.0, sim_mapper=50.0, sim_tank=50.0, effective_dps=1e5,
        total_ehp=1e4, pinnacle_ttk=30.0, pinnacle_kill_rate=0.9, maps_per_hour=12.0,
        map_survival_rate=0.95, fitness=fitness, updated_at=1.0,
    )
    base.update(extra)
    return ArchiveEntry(**base)


def _archive(path: Path, skills=("Arc",), episodes: int = 3) -> MAPElitesArchive:
    arch = MAPElitesArchive(path=path)
    for skill in skills:
        e = _entry(skill)
        arch.archetypes[e.archetype_key] = e
        arch.cells[f"{e.archetype_key}|{e.behavior_cell}"] = e
        arch.arm_pulls[e.archetype_key] = 2
        arch.arm_reward_sum[e.archetype_key] = 150.0
        arch.skill_best_fitness[skill] = e.fitness
    arch.total_episodes = episodes
    arch.save()
    return arch


def _snapshot(arch: MAPElitesArchive) -> str:
    return json.dumps(arch.payload(), sort_keys=True)


# --- round trips -----------------------------------------------------------------------------


def test_missing_file_is_an_empty_start(tmp_path):
    arch = MAPElitesArchive(path=tmp_path / "a.json")
    assert arch.load_error is None and not arch.archetypes and arch.total_episodes == 0
    arch.require_loaded()
    arch.save()
    assert MAPElitesArchive(path=arch.path).load_error is None


def test_current_archive_round_trips_exactly(tmp_path):
    arch = _archive(tmp_path / "a.json", skills=("Arc", "Spark"))
    again = MAPElitesArchive(path=arch.path)
    assert again.load_error is None
    assert _snapshot(again) == _snapshot(arch)
    first = arch.path.read_bytes()
    again.save()
    assert again.path.read_bytes() == first


def test_legacy_archive_without_optional_fields_loads(tmp_path):
    d = _entry().to_dict()
    for key in ("verified", "certified", "experimental_rules", "hc_stress_passed", "rare_tier"):
        d.pop(key)
    d["retired_field_from_an_old_version"] = 7
    p = tmp_path / "legacy.json"
    p.write_text(json.dumps({"archetypes": {"Stormweaver::Arc": d}, "cells": {}, "total_episodes": 9}), "utf-8")
    arch = MAPElitesArchive(path=p)
    assert arch.load_error is None
    assert arch.total_episodes == 9
    assert arch.skill_best_fitness == {"Arc": 100.0}  # rebuilt for archives that predate the table


# --- damage ----------------------------------------------------------------------------------


def _bad_payloads():
    good = _entry().to_dict()
    missing = dict(good)
    missing.pop("fitness")
    nan = dict(good, fitness=float("nan"))
    return {
        "root_list": [],
        "cells_list": {"cells": []},
        "entry_not_object": {"archetypes": {"k": 5}},
        "entry_missing_required": {"archetypes": {"k": missing}},
        "entry_nan_fitness": {"archetypes": {"k": nan}},
        "entry_text_fitness": {"archetypes": {"k": dict(good, fitness="high")}},
        "entry_skill_not_text": {"archetypes": {"k": dict(good, main_skill=4)}},
        "pulls_text": {"arm_pulls": {"k": "many"}},
        "pulls_bool": {"arm_pulls": {"k": True}},
        "reward_infinite": {"arm_reward_sum": {"k": float("inf")}},
        "episodes_negative": {"total_episodes": -1},
        "episodes_text": {"total_episodes": "12"},
        "episodes_float": {"total_episodes": 1.5},
        "discovery_list": {"discovery_state": []},
    }


@pytest.mark.parametrize("name", sorted(_bad_payloads()))
def test_malformed_field_is_corrupt_and_leaves_memory_and_disk_alone(tmp_path, name):
    p = tmp_path / "a.json"
    p.write_text(json.dumps(_bad_payloads()[name]), "utf-8")
    before = p.read_bytes()
    arch = MAPElitesArchive(path=p)
    assert isinstance(arch.load_error, ArchiveCorruptError)
    # Nothing from the damaged file was adopted, including fields that parsed before the bad one.
    assert not arch.cells and not arch.archetypes and not arch.arm_pulls and arch.total_episodes == 0
    with pytest.raises(ArchiveCorruptError):
        arch.require_loaded()
    with pytest.raises(ArchiveWriteBlocked):
        arch.save()
    assert p.read_bytes() == before


def test_late_bad_field_cannot_partially_load_earlier_good_fields(tmp_path):
    p = tmp_path / "a.json"
    payload = _archive(tmp_path / "src.json", skills=("Arc", "Spark")).payload()
    payload["skill_best_fitness"] = {"Arc": "broken"}  # parsed after cells, archetypes and arms
    p.write_text(json.dumps(payload), "utf-8")
    arch = MAPElitesArchive(path=p)
    assert arch.load_error is not None
    assert arch.archetypes == {} and arch.cells == {} and arch.arm_pulls == {} and arch.total_episodes == 0


@pytest.mark.parametrize("keep", [0, 1, 17, 0.5, 0.99])
def test_truncated_file_is_corrupt_never_empty(tmp_path, keep):
    arch = _archive(tmp_path / "a.json", skills=("Arc", "Spark"))
    data = arch.path.read_bytes()
    cut = data[: int(len(data) * keep) if isinstance(keep, float) else keep]
    arch.path.write_bytes(cut)
    damaged = MAPElitesArchive(path=arch.path)
    assert isinstance(damaged.load_error, ArchiveCorruptError)
    assert "restore_last_good" in str(damaged.load_error) and "quarantine" in str(damaged.load_error)
    with pytest.raises(ArchiveWriteBlocked):
        damaged.save()
    assert arch.path.read_bytes() == cut


def test_corrupt_archive_stops_tier_loading_instead_of_being_omitted(tmp_path):
    from poe2_engine.trainer import archive_path_for_budget

    p = archive_path_for_budget("endgame", tmp_path, one_button=False, playstyle="softcore")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{\"cells\": ", "utf-8")
    with pytest.raises(ArchiveCorruptError):
        load_all_tier_archives(cache_dir=tmp_path)


def test_export_loader_refuses_a_damaged_archive(tmp_path):
    from poe2_engine.site_exporter import _load_archive_resilient

    p = tmp_path / "a.json"
    assert _load_archive_resilient(p).archetypes == {}
    p.write_text("not json", "utf-8")
    with pytest.raises(ArchiveCorruptError):
        _load_archive_resilient(p)


# --- interrupted and invalid writes ----------------------------------------------------------


def test_interrupted_write_keeps_last_good_bytes(tmp_path, monkeypatch):
    arch = _archive(tmp_path / "a.json")
    good = arch.path.read_bytes()
    arch.total_episodes = 99

    def boom(src, dst, **_):
        raise OSError("power lost before replace")

    monkeypatch.setattr(archive_store, "_replace_retry", boom)
    with pytest.raises(OSError):
        arch.save()
    monkeypatch.undo()
    assert arch.path.read_bytes() == good
    assert not list(tmp_path.glob("*.tmp")), "temporary files are cleaned up"
    assert not (tmp_path / "a.json.lock").exists()
    assert MAPElitesArchive(path=arch.path).total_episodes == 3
    arch.save()  # the same object can retry once the fault clears
    assert MAPElitesArchive(path=arch.path).total_episodes == 99


def test_unserialisable_or_invalid_state_is_never_written(tmp_path):
    arch = _archive(tmp_path / "a.json")
    good = arch.path.read_bytes()
    arch.total_episodes = -5
    with pytest.raises(ValueError):
        arch.save()
    assert arch.path.read_bytes() == good
    arch.total_episodes = 3
    arch.arm_pulls["x"] = object()
    with pytest.raises(TypeError):
        arch.save()
    assert arch.path.read_bytes() == good


def test_previous_generation_is_kept_and_a_damaged_file_never_replaces_it(tmp_path):
    arch = _archive(tmp_path / "a.json", episodes=1)
    gen1 = arch.path.read_bytes()
    arch.total_episodes = 2
    arch.save()
    assert backup_path(arch.path).read_bytes() == gen1
    # Damage the current file behind the store's back, then write through the low-level API.
    arch.path.write_bytes(b"{broken")
    atomic_write_json(arch.path, arch.payload(), validate=MAPElitesArchive.parse_payload)
    assert backup_path(arch.path).read_bytes() == gen1


# --- recovery --------------------------------------------------------------------------------


def test_restore_last_good_brings_back_previous_generation(tmp_path):
    arch = _archive(tmp_path / "a.json", episodes=1)
    arch.total_episodes = 2
    arch.save()
    damaged = b"{\"cells\": {"
    arch.path.write_bytes(damaged)
    assert MAPElitesArchive(path=arch.path).load_error is not None
    aside = restore_last_good(arch.path, MAPElitesArchive.parse_payload)
    assert aside is not None and aside.read_bytes() == damaged  # evidence kept
    restored = MAPElitesArchive(path=arch.path)
    assert restored.load_error is None and restored.total_episodes == 1
    restored.total_episodes = 5
    restored.save()
    assert MAPElitesArchive(path=arch.path).total_episodes == 5


def test_restore_without_valid_backup_fails_and_changes_nothing(tmp_path):
    p = tmp_path / "a.json"
    p.write_text("{", "utf-8")
    with pytest.raises(ArchiveError):
        restore_last_good(p, MAPElitesArchive.parse_payload)
    backup_path(p).write_text("[1, 2]", "utf-8")
    with pytest.raises(ArchiveCorruptError):
        restore_last_good(p, MAPElitesArchive.parse_payload)
    assert p.read_text("utf-8") == "{"


def test_quarantine_sets_damage_aside_and_allows_an_empty_start(tmp_path):
    p = tmp_path / "a.json"
    p.write_text("{", "utf-8")
    aside = quarantine(p)
    assert aside is not None and aside.read_text("utf-8") == "{" and not p.exists()
    arch = MAPElitesArchive(path=p)
    assert arch.load_error is None
    arch.save()
    assert quarantine(tmp_path / "absent.json") is None


def test_reset_keeps_a_valid_archive_as_backup_and_sets_a_damaged_one_aside(tmp_path):
    arch = _archive(tmp_path / "a.json")
    good = arch.path.read_bytes()
    fresh = reset_archive_file(arch.path)
    assert fresh.load_error is None and not fresh.archetypes and not arch.path.exists()
    assert backup_path(arch.path).read_bytes() == good
    arch.path.write_text("{", "utf-8")
    fresh = reset_archive_file(arch.path)
    assert fresh.load_error is None and not arch.path.exists()
    assert len(list(tmp_path.glob("a.json.corrupt-*"))) == 1
    assert backup_path(arch.path).read_bytes() == good


# --- competing access ------------------------------------------------------------------------


def test_second_writer_with_stale_view_is_refused(tmp_path):
    _archive(tmp_path / "a.json", episodes=1)
    one = MAPElitesArchive(path=tmp_path / "a.json")
    two = MAPElitesArchive(path=tmp_path / "a.json")
    one.total_episodes = 10
    one.save()
    winner = one.path.read_bytes()
    two.total_episodes = 20
    with pytest.raises(ArchiveConflictError):
        two.save()
    assert one.path.read_bytes() == winner
    one.total_episodes = 11
    one.save()  # the owner keeps writing
    assert MAPElitesArchive(path=one.path).total_episodes == 11


def test_two_new_archives_on_one_absent_path_cannot_both_win(tmp_path):
    one = MAPElitesArchive(path=tmp_path / "a.json")
    two = MAPElitesArchive(path=tmp_path / "a.json")
    one.total_episodes = 1
    one.save()
    two.total_episodes = 2
    with pytest.raises(ArchiveConflictError):
        two.save()
    assert MAPElitesArchive(path=one.path).total_episodes == 1


def test_held_lock_blocks_a_writer_without_touching_the_file(tmp_path):
    arch = _archive(tmp_path / "a.json")
    good = arch.path.read_bytes()
    lock = tmp_path / "a.json.lock"
    lock.write_text("other", "utf-8")
    with pytest.raises(ArchiveConflictError):
        with archive_store._Lock(arch.path, wait=0.1):
            pass
    assert arch.path.read_bytes() == good and lock.exists()


def test_concurrent_readers_only_see_complete_generations(tmp_path):
    arch = _archive(tmp_path / "a.json", skills=tuple(f"Skill {i}" for i in range(40)), episodes=0)
    stop = threading.Event()
    seen: list[int] = []
    errors: list[BaseException] = []

    def reader():
        while not stop.is_set():
            try:
                loaded = load_validated(arch.path, MAPElitesArchive.parse_payload)
                assert loaded is not None
                state = loaded[0]
                assert len(state["archetypes"]) == 40
                seen.append(state["total_episodes"])
                stop.wait(0.002)  # a dashboard poll, not a busy loop that starves the writer on Windows
            except BaseException as exc:  # noqa: BLE001 - reported below
                errors.append(exc)
                return

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for t in threads:
        t.start()
    try:
        for n in range(1, 41):
            arch.total_episodes = n
            arch.save()
    finally:
        stop.set()
        for t in threads:
            t.join()
    assert not errors, errors[:1]
    assert seen and set(seen) <= set(range(0, 41))
    assert MAPElitesArchive(path=arch.path).total_episodes == 40


def test_conflicting_threads_serialise_and_exactly_one_view_wins_each_round(tmp_path):
    _archive(tmp_path / "a.json", episodes=0)
    writers = [MAPElitesArchive(path=tmp_path / "a.json") for _ in range(6)]
    results: list[str] = []
    gate = threading.Barrier(len(writers))

    def write(i: int) -> None:
        writers[i].total_episodes = 100 + i
        gate.wait()
        try:
            writers[i].save()
            results.append("ok")
        except ArchiveConflictError:
            results.append("conflict")

    threads = [threading.Thread(target=write, args=(i,)) for i in range(len(writers))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == 1 and results.count("conflict") == 5
    final = MAPElitesArchive(path=tmp_path / "a.json")
    assert final.load_error is None and 100 <= final.total_episodes < 106


def test_lock_waits_out_windows_errors_while_another_lock_is_deleted(tmp_path, monkeypatch):
    path, real_open, real_unlink = tmp_path / "a.json", os.open, Path.unlink
    fails = {"open": 3, "unlink": 3}

    def failing(name, real):
        def call(*args, **kwargs):
            if fails[name]:
                fails[name] -= 1
                raise PermissionError(13, "Permission denied")
            return real(*args, **kwargs)
        return call

    monkeypatch.setattr(archive_store.os, "open", failing("open", real_open))
    monkeypatch.setattr(archive_store.Path, "unlink", failing("unlink", real_unlink))
    with archive_store._Lock(path, wait=5):
        assert path.with_name("a.json.lock").exists()
    assert fails == {"open": 0, "unlink": 0} and not path.with_name("a.json.lock").exists()


def test_lock_still_reports_a_folder_that_cannot_be_written(tmp_path, monkeypatch):
    def denied(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(archive_store.os, "open", denied)
    with pytest.raises(PermissionError):
        with archive_store._Lock(tmp_path / "a.json", wait=0.1):
            pass


# --- caches and feedback ---------------------------------------------------------------------


def test_derived_cache_damage_is_set_aside_and_reported(tmp_path, capsys):
    p = tmp_path / "cache.json"
    assert load_derived_cache(p) == {}
    p.write_text("[1]", "utf-8")
    assert load_derived_cache(p) == {}
    assert "set aside" in capsys.readouterr().err
    assert not p.exists() and len(list(tmp_path.glob("cache.json.corrupt-*"))) == 1


def test_certification_cache_round_trip_and_damage(tmp_path):
    from poe2_engine.certification import CertificationCache

    cache = CertificationCache(tmp_path / "cert.json")
    cache.put("k", {"passed": True})
    cache.save()
    assert CertificationCache(tmp_path / "cert.json").get("k") == {"passed": True}
    (tmp_path / "cert.json").write_text("{\"k\": ", "utf-8")
    assert CertificationCache(tmp_path / "cert.json").get("k") is None
    assert list(tmp_path.glob("cert.json.corrupt-*"))


def test_feedback_ledger_damage_raises_instead_of_resetting(tmp_path):
    from poe2_engine.mechanism_engine import (
        VERIFIER_FEEDBACK_V2_FILENAME,
        load_verifier_feedback,
        record_verifier_conflict,
    )

    assert load_verifier_feedback(tmp_path)["blocked_seed_ids"] == []
    record_verifier_conflict("Stormweaver", "Arc", ["Piece A"], ["bad"], seed_id="seed-1", cache_dir=tmp_path)
    p = tmp_path / VERIFIER_FEEDBACK_V2_FILENAME
    good = p.read_bytes()
    assert load_verifier_feedback(tmp_path)["events"]
    p.write_bytes(good[: len(good) // 2])
    with pytest.raises(ArchiveCorruptError):
        load_verifier_feedback(tmp_path)
    with pytest.raises(ArchiveCorruptError):
        record_verifier_conflict("Stormweaver", "Arc", ["Piece B"], ["bad"], seed_id="seed-2", cache_dir=tmp_path)
    assert p.read_bytes() == good[: len(good) // 2]
