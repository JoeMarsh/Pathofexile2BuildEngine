"""Search counts the Decay explosion that a verified rule pays, and the finished build is priced without that aid."""

import networkx as nx
import pytest

from poe2_engine.blade_rotation import searched_payoff
from poe2_engine.config import HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import load_game_data
from poe2_engine.gear import synthesize_gear_plan
from poe2_engine.optimizer import _build_spec_dict
from poe2_engine.pob_runtime import PoBWorker

DECAY_PASSIVE = 21377  # 17% increased Decay inflicted


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


@pytest.fixture(scope="module")
def worker():
    instance = PoBWorker()
    yield instance
    instance.close()


@pytest.fixture(scope="module")
def build(gd):
    gem = gd.gems_by_name["Blade Vortex"]
    cls, asc = next((c, a) for c in gd.classes.values() for a in c.ascendancies if a.name == "Acolyte of Chayula")
    graph = gd.ascendancy_graphs[asc.name]
    herald = next(n for n in graph if gd.nodes[n].get("name") == "Herald of the Dreamer")
    start = next(n for n in graph if gd.nodes[n].get("isAscendancyStart"))
    gear = synthesize_gear_plan(gd, gem, tier_name="endgame", char_level=95, ascendancy_name=asc.name)

    def make(payoff=None):
        gear.searched_payoff = payoff
        return _build_spec_dict(cls, asc, 95, gem, [], [], gear, nx.shortest_path(graph, start, herald), {}, 20, 20,
                                HONEST_BOSS_CONFIG, game_data=gd)
    return gem, make


def test_decay_gains_value_in_the_search_only(gd, worker, build):
    gem, make = build
    line = "41% increased Decay inflicted"
    plain = worker.evaluate_spec(make()).stats.effective_dps
    assert worker.score_candidate_mods([line])["scores"][line][0] == 0
    payoff = searched_payoff(worker, gd, gem, make())
    assert payoff and min(payoff) > 0

    spec = make(payoff)
    counted = worker.evaluate_spec(spec).stats.effective_dps
    assert counted > plain
    assert worker.score_candidate_mods([line])["scores"][line][0] > 0
    tree = [spec["classId"], spec["ascendancyId"]]
    nodes = [int(n) for n in spec["nodes"]]
    assert worker.evaluate_tree_fast(*tree, nodes).stats.effective_dps == pytest.approx(counted)
    # A passive counts only when it is connected, so compare the path to it with and without its last step.
    start = next(c.start_node_id for c in gd.classes.values() if c.id == spec["classId"])
    way = nx.shortest_path(gd.main_graph, start, DECAY_PASSIVE)[1:]
    before, after = (worker.evaluate_tree_fast(*tree, [*nodes, *part]).stats.effective_dps for part in (way[:-1], way))
    assert after > before
    # The next build in the same process does not keep the assumption.
    assert worker.evaluate_spec(make()).stats.effective_dps == pytest.approx(plain)


def test_a_rule_that_is_not_verified_adds_nothing(gd, worker, build, monkeypatch):
    from poe2_engine import official_credit
    gem, make = build
    monkeypatch.setattr(official_credit, "allowed", lambda *a, **k: False)
    assert searched_payoff(worker, gd, gem, make()) is None


def test_other_skills_have_no_such_payoff(gd, worker, build):
    assert searched_payoff(worker, gd, gd.gems_by_name["Ethereal Knives"], build[1]()) is None
