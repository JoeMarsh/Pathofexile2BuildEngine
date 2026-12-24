"""Faults that users reported on GitHub, with the case each of them described."""
import os
import warnings

import pytest

from poe2_engine import pob_runtime, skill_geometry
from poe2_engine.pob_runtime import PoBWorker


def test_a_build_code_that_does_not_open_is_an_error():
    """Issue 14: the numbers of the build before it came back as a valid result."""
    worker = PoBWorker()
    try:
        good = worker.evaluate_spec({"classId": 2, "ascendancyId": 0, "level": 90, "nodes": [], "includeExports": True,
                                     "skills": [{"gems": [{"name": "Fireball", "level": 15}]}]}).pob_xml
        assert worker.evaluate_xml(good).main_skill_name == "Fireball"
        for broken in (good.replace("PathOfBuilding2", "PathOfBuilding"), good[:2000],
                       good.replace("</Calcs>", "<Section/></Calcs>")):
            result = worker.evaluate_xml(broken)
            assert not result.ok and "could not open the build" in result.error
        assert worker.evaluate_xml(good).ok, "the worker goes on after a refused build"
    finally:
        worker.close()


def test_a_build_opens_after_one_that_was_never_priced(tmp_path):
    """Path of Building tried to save the unpriced build first, failed, and left the next one unopened."""
    worker = PoBWorker()
    try:
        def code(skill):
            return worker.evaluate_spec({"classId": 2, "ascendancyId": 0, "level": 90, "nodes": [], "includeExports": True,
                                         "skills": [{"gems": [{"name": skill, "level": 15}]}]}).pob_xml

        fireball, spark = code("Fireball"), code("Spark")
        assert worker.evaluate_xml(fireball).main_skill_name == "Fireball"
        unpriced = tmp_path / "unpriced.lua"
        unpriced.write_text("newBuild(); build.calcsTab.calcsOutput = nil; build.unsaved = true", encoding="utf-8")
        assert worker._dll.luaL_loadfile(worker._L, str(unpriced).encode()) == 0
        assert worker._dll.lua_pcall(worker._L, 0, 0, 0) == 0
        assert worker.evaluate_xml(spark).main_skill_name == "Spark"
    finally:
        worker.close()


@pytest.mark.skipif(not hasattr(os, "add_dll_directory"), reason="Windows only")
def test_each_folder_joins_the_dll_search_path_once(monkeypatch):
    """Issue 16: every start added the folder again until Windows refused."""
    class Stop(Exception):
        pass

    def stop(*_a, **_k):
        raise Stop

    added = []
    monkeypatch.setattr(pob_runtime, "_DLL_FOLDERS", {})
    monkeypatch.setattr(os, "add_dll_directory", added.append)
    monkeypatch.setattr(pob_runtime.ctypes, "CDLL", stop)
    monkeypatch.setattr(os, "chdir", lambda _p: None)
    for _ in range(3):
        with pytest.raises(Stop):
            PoBWorker()
    assert len(added) == 1


def test_missing_skill_areas_are_reported_once(monkeypatch, tmp_path):
    """Issue 17: the map simulation guessed from gem tags and told nobody."""
    monkeypatch.setattr(skill_geometry, "_DEFAULT_INDEX", None)
    monkeypatch.setattr(skill_geometry, "default_game_index_path", lambda *_: tmp_path / "none.sqlite")
    monkeypatch.setattr(skill_geometry, "default_skill_geometry_json_path", lambda *_: None)
    assert not skill_geometry.has_skill_area_data()
    with pytest.warns(RuntimeWarning, match="No skill area data"):
        skill_geometry.get_skill_geometry_index()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        skill_geometry.get_skill_geometry_index()


@pytest.mark.parametrize("name", ["POE2_GAME_INDEX_DB", "POE2_GAME_INDEX"])
def test_both_modules_find_the_index_under_either_name(monkeypatch, tmp_path, name):
    from poe2_engine.mechanic_primitives import default_game_sqlite_path

    index = tmp_path / "game.sqlite"
    index.touch()
    for other in ("POE2_GAME_INDEX_DB", "POE2_GAME_INDEX"):
        monkeypatch.delenv(other, raising=False)
    monkeypatch.setenv(name, str(index))
    assert default_game_sqlite_path() == index == skill_geometry.default_game_index_path()
