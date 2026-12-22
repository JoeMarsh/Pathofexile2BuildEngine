import json
from types import SimpleNamespace as NS

import pytest

from poe2_engine import arm_hints
from poe2_engine.discovery_scheduler import SHARES, DiscoveryScheduler


def _found(n=30):
    # Skill 0 is good everywhere, skill 9 nowhere. Ascendancy "A2" helps every skill.
    return {f"A{a}::S{s}": max(0., 70 - 7 * s + 4 * (a == 2)) for a in range(5) for s in range(10) if (a + s) % 5 < 3}


def test_hints_rank_a_good_skill_on_a_new_ascendancy_first():
    h = arm_hints.ArmHints({"other": arm_hints.ranks(_found())})
    assert h.score("A9::S0") > h.score("A9::S5") > h.score("A9::S9")
    assert h.score("A2::S5") > h.score("A3::S5")
    assert h.score("A9::Unknown") == pytest.approx(arm_hints.NEUTRAL)
    # Own results count as well, without any shared file.
    alone = arm_hints.ArmHints()
    alone.fit(_found())
    assert alone.score("A9::S0") > alone.score("A9::S9")


def test_a_failed_or_unverified_pair_ranks_last_and_never_as_a_success():
    archive = dict(arm_pulls={"A::x": 3, "A::y": 1, "A::z": 1},
                   archetypes={"A::x": dict(verified=True, fitness=50), "A::y": dict(verified=False, fitness=99)})
    assert arm_hints.results(archive) == {"A::x": 50, "A::y": 0, "A::z": 0}
    assert arm_hints.ranks({"a": 0., "b": 10., "c": 20.}) == {"a": 0., "b": .5, "c": 1.}


def test_shared_file_keeps_past_campaigns_and_skips_the_reader(tmp_path):
    good = tmp_path / "one.json"
    good.write_text(json.dumps(dict(arm_pulls={k: 1 for k in _found()},
                                    archetypes={k: dict(verified=True, fitness=v) for k, v in _found().items()})))
    out = tmp_path / "hints.json"
    counts = arm_hints.write(out, {"one": good, "two": tmp_path / "missing.json"}, {"past one": {"A::x": .5}})
    assert counts == {"past one": 1, "one": len(_found())}
    assert set(arm_hints.load(out)) == {"past one", "one"} and set(arm_hints.load(out, "one")) == {"past one"}
    assert arm_hints.load(tmp_path / "none.json") == {}
    out.write_text("{")
    with pytest.raises(ValueError):
        arm_hints.load(out)


def _scheduler(hints=None):
    archive = NS(discovery_state={}, archetypes={}, arm_pulls={}, experimental_search=False, selection=lambda e: e.fitness)
    keys = [f"A{a}::S{s}" for a in range(20) for s in range(10)]
    return DiscoveryScheduler(archive, keys, [], "evolution", 3, hints)


def test_new_tries_follow_the_hints_but_still_explore():
    def picks(hints):
        s, out = _scheduler(hints), []
        for seq in range(60):
            _, key, _ = s.choose(seq)
            out.append(int(key[-1]))
            s.attempts[key] += 1
            s.pending.pop(seq)
        return out
    guided, blind = picks({"other": arm_hints.ranks(_found())}), picks(None)
    assert sum(guided) / 60 < sum(blind) / 60 - 1.5
    assert max(guided) >= 7, "a quarter of new tries ignore the hints"


def test_hints_never_reach_a_score():
    s = _scheduler({"other": {"A0::S0": 1.}})
    s.choose(0)
    s.finish(0, 1.)
    assert "hints" not in s.state and not s.archive.archetypes
    assert sum(SHARES.values()) == pytest.approx(1)


def test_a_retry_starts_from_the_best_build_known():
    s = _scheduler()
    entry = lambda f: NS(fitness=f, verified=True, to_dict=lambda: {"fitness": f})
    s.parents["A0::S0"] = {"fitness": 40}
    s.archive.archetypes["A0::S0"] = entry(55)
    assert s.parent("A0::S0") == {"fitness": 55}
    s.archive.archetypes["A0::S0"] = entry(30)
    assert s.parent("A0::S0") == {"fitness": 40}
    assert s.parent("A1::S0") is None
