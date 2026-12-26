from collections import Counter
import json
from types import SimpleNamespace

import pytest

from poe2_engine.research_search import experiment, applying, pack_pattern, ASSUMPTIONS
from poe2_engine.trainer import MAPElitesArchive, ArchiveEntry
from poe2_engine.discovery_scheduler import DiscoveryScheduler
from poe2_engine.skill_geometry import resolve_skill_geometry
from poe2_engine.sim import _next_pack_fraction
from run_refresh import allocation
from training_review import report


def test_research_boundaries_and_reset():
    for invalid in ("shield_wall_slam_shatter", "not_a_rule"):
        with pytest.raises(ValueError):
            with experiment([invalid]):
                pass
    with pytest.raises(RuntimeError):
        with experiment() as applied:
            assert applying("ghost_dance_shroud_recovery")
            assert applied == {"ghost_dance_shroud_recovery"}
            with experiment([]):
                assert not applying("ghost_dance_shroud_recovery")
            raise RuntimeError
    assert not applying("ghost_dance_shroud_recovery")


def test_paired_patterns_preserve_hit_limits_and_baseline():
    wave, wall = map(resolve_skill_geometry, ("Sunder", "Shield Wall"))
    if not wave or not wall:
        pytest.skip("local index needed")
    original = pack_pattern(wave), pack_pattern(wall)
    with experiment() as applied:
        assert pack_pattern(wave)["waves"] == original[0]["waves"], "disproved even-spacing override stays removed"
        assert pack_pattern(wall)["segments"] != original[1]["segments"]
        assert pack_pattern(wall)["maxHits"] == original[1]["maxHits"] == 1
        assert _next_pack_fraction(wave, 3, 5) == _next_pack_fraction(wave, 3, 0)
    assert applied == {"shield_wall_blast_shape", "waystone_adjacent_pack_exposure"}
    assert applied < set(ASSUMPTIONS)
    assert (pack_pattern(wave), pack_pattern(wall)) == original


@pytest.mark.parametrize("mode, totals", [("official", (20, 0)), ("half", (10, 0)), ("split", (10, 10)),
                                         ("experimental", (0, 20))])
def test_search_allocation(mode, totals):
    counts = Counter()
    for _, _, _, workers, research in allocation(mode):
        counts[research] += workers
    assert (counts[False], counts[True]) == totals


def test_distinct_elites_and_parents_survive_restart(tmp_path):
    key = "Deadeye::A"
    for research in (False, True):
        archive = MAPElitesArchive(tmp_path / str(research))
        archive.experimental_search = research
        scheduler = DiscoveryScheduler(archive, [key], [], "evolution", 1)
        for i, (base, estimate) in enumerate([(55, 51), (45, 70)]):
            candidate = ArchiveEntry(key, "cell", 2, "Ranger", 1, "Deadeye", "A",
                                     [], [], [456], [], {}, "endgame", *([100.] * 13))
            candidate.fitness, candidate.experimental_fitness = base, estimate
            candidate.verified = True
            candidate.experimental_rules = ["waystone_adjacent_pack_exposure"]
            archive.record(candidate)
            scheduler.choose(i)
            scheduler.finish(i, 1, candidate)
        archive.save()
        restored = MAPElitesArchive(archive.path)
        assert restored.experimental_search == research
        assert restored.archetypes[key].fitness == (45 if research else 55)
        assert restored.discovery_state["parents"][key]["fitness"] == (45 if research else 55)
        assert restored.selection(restored.cells["cell"]) == (70 if research else 55)


def test_review_does_not_promote_unmatched_names():
    data = report([dict(arm="X", seed=3, observations=[dict(kind="inventory",
                  groups=[["Unlisted Skill", "Unlisted Skill"]], witnessed=[], passives=[], uniques=[])],
                  fitness=45, experimental_fitness=50, experimental_rules=["sunder_cascade_contact"])])
    assert data["unmatched_sources"] == [dict(kind="gem", name="Unlisted Skill", arm="X", seed=3, attempts=1)]
    assert data["scenario_changes"][0]["total_absolute_delta"] == 5
    assert data["training_credit"] is False
