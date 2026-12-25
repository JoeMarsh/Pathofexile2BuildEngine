"""Shared session-scoped test fixtures to avoid redundant GameData loads and LuaJIT PoBWorker startups."""

from __future__ import annotations

from contextlib import closing

import pytest

from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.pob_runtime import PoBWorker


@pytest.fixture(scope="session")
def game_data():
    try:
        return load_game_data(CACHE_DIR, auto_extract=False)
    except FileNotFoundError:
        return load_game_data(CACHE_DIR, auto_extract=True)


@pytest.fixture(scope="session")
def economy():
    return load_economy_snapshot(allow_network=False)


@pytest.fixture(scope="session")
def pob_worker():
    with closing(PoBWorker()) as worker:
        yield worker
