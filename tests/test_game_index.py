"""Synthetic tables exercise the query layer without a client, Steam or Node."""
from contextlib import closing
from pathlib import Path
import sqlite3

import pytest

from poe2_engine.game_index import GameIndex, client_stamp
from scripts.game_index import build, populate


@pytest.fixture
def steam(tmp_path):
    steam = tmp_path / "common" / "Game"
    (steam / "Bundles2").mkdir(parents=True)
    (steam / "Bundles2/_.index.bin").write_bytes(b"index")
    (tmp_path / "appmanifest_2694490.acf").write_text(
        '"installdir" "Game"\n"buildid" "1234"\n"StateFlags" "4"\n'
    )
    return steam


@pytest.fixture
def tables():
    return {
        "Stats": {
            "Id": ["value", "flag", "weight", "unique", "main", "off"],
            "MainHandAlias_Stat": [None, None, None, 4, None, None],
            "OffHandAlias_Stat": [None, None, None, 5, None, None],
        },
        "ActiveSkills": {"DisplayedName": ["Test", "Test"]},
        "BaseItemTypes": {"Name": ["Test", "Mage's speed"]},
        "SkillGems": {"BaseItemType": [0, 1], "GemEffects": [[0], [1]]},
        "GemEffects": {"GrantedEffect": [1, 2]},
        "GrantedEffects": {
            "Id": ["TestMonster", "TestPlayer", "SpeedSupport"],
            "ActiveSkill": [0, 1, None], "StatSet": [0, 0, 1],
            "AdditionalStatSets": [[], [1], []], "IsSupport": [False, False, True],
        },
        "GrantedEffectsPerLevel": {"GrantedEffect": [0, 1, 1, 2], "Level": [1, 1, 2, 1]},
        "GrantedEffectStatSets": {
            "Id": ["A", "B"], "ConstantStats": [[0], []], "ConstantStatsValues": [[0], []],
            "ImplicitStats": [[], [1]],
        },
        "GrantedEffectStatSetsPerLevel": {
            "StatSet": [0, 0], "GemLevel": [1, 2], "AdditionalStats": [[2], [2]],
            "AdditionalStatsValues": [[5], [8]], "AdditionalFlags": [[], []],
            "FloatStats": [[], []], "FloatStatsValues": [[], []],
        },
        "GrantedEffectQualityStats": {
            "GrantedEffect": [1], "Stats": [[2]], "StatsValuesPermille": [[50]],
            "AltStats": [[]], "AltStatValuesPermille": [[]],
        },
        "PassiveSkills": {"Name": ["Point"], "Stats": [[0]], "Stat1Value": [-5]},
        "Mods": {"Id": ["SwordMod"], **{f"Stat{i}": [3 if i == 1 else None] for i in range(1, 9)},
                 **{f"Stat{i}Value": [[1, 2]] for i in range(1, 9)}},
    }


@pytest.fixture
def db_path(tmp_path, steam, tables):
    p = tmp_path / "index.sqlite"
    with closing(sqlite3.connect(p)) as db:
        populate(db, tables, {"client": client_stamp(steam)})
    return p


def test_player_alias_level_filter_and_flags(db_path, steam):
    with GameIndex(db_path, steam=steam) as index:
        d = index.skill("test", level=2)
        assert d["effect"]["Id"] == "TestPlayer"
        assert [(s["stat"], s["low"]) for s in d["parts"][0]["stats"]] == [("value", 0), ("weight", 8)]
        assert "low" not in d["parts"][1]["stats"][0]
        assert d["quality"][0]["low"] == 50
        assert index.skill("Mage’s SPEED")["level"]["Level"] == 1
        with pytest.raises(ValueError, match="no level"):
            index.skill("TestPlayer", level=3)
        with pytest.raises(ValueError, match="unique"):
            index.skill("Tes")


def test_lookup_reverse_and_hand_aliases(db_path):
    with GameIndex(db_path) as index:
        assert index.search("sword", table="Mods")[0]["rid"] == 0
        assert index.search("ordMod", table="Mods")[0]["label"] == "SwordMod"
        fact = index.facts("Mods", 0)[0]
        assert (fact["low"], fact["high"], fact["main_hand"], fact["off_hand"]) == (1, 2, "main", "off")
        assert any(s["owner"] == "PassiveSkills" and s["low"] == -5 for s in index.sources("value"))
        assert not index.sources("value' OR 1=1")
        assert not index.db.execute("PRAGMA foreign_key_check").fetchall()
        with pytest.raises(sqlite3.OperationalError):
            index.db.execute("DELETE FROM facts")


def test_stale_cache_and_safety(db_path, steam):
    (steam / "Bundles2/_.index.bin").write_bytes(b"new patch")
    with pytest.raises(ValueError, match="stale"):
        GameIndex(db_path, steam=steam)
    with pytest.raises(ValueError, match="outside"):
        build(steam, Path("tools"), steam / "bad.sqlite")
    other = steam.parent / "existing.sqlite"
    other.touch()
    with pytest.raises(ValueError, match="Unrecognized"):
        build(steam, Path("tools"), other)
    assert other.read_bytes() == b""


def test_inconsistent_stat_data_is_not_silently_truncated(tables):
    tables["GrantedEffectStatSets"]["ConstantStatsValues"][0] = []
    with closing(sqlite3.connect(":memory:")) as db:
        with pytest.raises(ValueError, match="zip"):
            populate(db, tables, {})
