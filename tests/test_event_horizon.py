"""Event Horizon takes 3% of maximum Life and Energy Shield for every use of a Chaos Skill."""
import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker

AMULET = "Rarity: RARE\nTest Amulet\nGold Amulet\n--------\n{enchant}Allocates Event Horizon\n--------\nImplicits: 0\n"


@pytest.fixture(scope="module")
def lost():
    worker, data = PoBWorker(), load_game_data(auto_extract=False)
    witch = next(k for k, c in data.classes.items() if c.name == "Witch")

    def price(skill, anointed=True, links=()):
        result = worker.evaluate_spec(dict(
            classId=witch, ascendancyId=0, level=90, nodes=[], mainSocketGroup=1, config={},
            items=[dict(slot="Amulet", raw=AMULET)] if anointed else [],
            customMods="", skills=[dict(enabled=True, includeInFullDPS=True,
                                        gems=[dict(name=n, level=20, quality=0, count=1) for n in (skill, *links)])]))
        assert result.ok, result.error
        return result.stats

    yield price
    worker.close()


def test_every_use_of_a_chaos_skill_costs_life_and_energy_shield(lost):
    paid, plain = lost("Essence Drain"), lost("Essence Drain", anointed=False)
    assert (plain.es_lost_pct_on_use, plain.life_lost_pct_on_use, plain.life_percent_cost) == (0, 0, 0)
    assert (paid.es_lost_pct_on_use, paid.life_lost_pct_on_use, paid.life_percent_cost) == (3, 3, 0)
    assert paid.effective_life_cost_per_sec(2.0) == 0.0
    assert paid.effective_life_drain_per_sec(2.0) == pytest.approx(.06 * paid.life)
    assert paid.es_sacrifice_per_sec(2.0) == pytest.approx(.06 * paid.energy_shield)


@pytest.mark.parametrize("skill,why", [("Fireball", "no Chaos Skill"), ("Soul Extraction", "one use for the whole channel"),
                                       ("Dark Effigy", "the Totem attacks, not the player")])
def test_other_skills_lose_nothing(lost, skill, why):
    assert lost(skill).es_lost_pct_on_use == 0, why


@pytest.mark.parametrize("curse,share", [("Despair", 3), ("Elemental Weakness", 0)])
def test_a_curse_with_toads_costs_what_the_curse_costs(lost, curse, share):
    """The player uses the Curse. The Chaos explosion of a toad is triggered."""
    assert lost(curse, links=["Doedre's Undoing"]).es_lost_pct_on_use == share
