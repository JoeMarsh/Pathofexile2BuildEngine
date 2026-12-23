"""The optimiser fights with an imported file by the steps of training: same clear skill, same pack price, same score."""
import copy
from contextlib import closing

import pytest

from poe2_engine import archive_reprice, pob_optimizer as opt, trainer
from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.scoring import joint_fitness
from test_saved_loadout import LANCE, TRAP, entry

RING = "Rarity: RARE\nTest\nGold Ring\nImplicits: 0\n2500% increased Spell Damage\n+3000 to maximum Mana\n+500 to Strength\n+500 to Dexterity\n+500 to Intelligence"
PACK = dict(enemyIsBoss="None", enemyLevel=82)


@pytest.fixture(scope="module")
def gd():
    return load_game_data(CACHE_DIR, auto_extract=False)


@pytest.fixture(scope="module")
def worker():
    with closing(PoBWorker()) as w:
        yield w


def file_of(worker, gd, *groups, **config):
    """An import file of a level 95 Witch with one gem group per tuple of names. A dict in a tuple changes its group."""
    skills = [dict(gems=[dict(name=n, id=gd.find_gem(n).id, level=20, quality=0) for n in g if isinstance(n, str)],
                   **next((n for n in g if isinstance(n, dict)), {})) for g in groups]
    ev = worker.evaluate_spec(dict(classId=2, level=95, items=[dict(slot="Ring 1", raw=RING)], nodes=[], skills=skills,
                                   mainSocketGroup=1, config=dict(enemyIsBoss="Pinnacle", **config),
                                   includeExports=True, includeGroupWitness=True))
    assert ev.ok and ev.pob_xml
    return ev.pob_xml


def optimize(xml, gd):
    result = opt.optimize_pob_xml(xml, game_data=gd, auto_fill_missing=False, optimize_tree=False,
                                  optimize_supports=False, optimize_anoint=False)
    assert result["ok"], result
    return result


def test_the_clear_skill_of_the_file_competes_in_maps_and_packs_are_no_bosses(worker, gd, monkeypatch):
    seen, choose = [], trainer._fastest_clear

    def record(encounter, options, pack_options):
        seen.append((encounter, {clear.name if clear else None: solo for clear, solo, *_ in options}))
        return choose(encounter, options, pack_options)
    monkeypatch.setattr(trainer, "_fastest_clear", record)
    xml = file_of(worker, gd, ("Comet",), ("Arc", "Magnified Area I", dict(label="Set-2 Clear (Arc)")),
                  enemyColdResist=50)
    optimize(xml, gd)
    assert seen, "only one skill was ever tried on packs"
    encounter, solo = seen[0]
    assert {None, "Arc"} <= set(solo)
    assert solo["Arc"].main_skill_name == "Arc"
    build = opt._ImportedLoadout(worker, gd, gd.find_gem("Comet"), xml)
    alone = build.evaluate_spec(build.alone(gd.find_gem("Comet"), build.supports, PACK))
    assert solo[None].stats.effective_dps == pytest.approx(alone.stats.effective_dps, rel=1e-3)
    assert solo[None].stats.effective_dps > 1.5 * encounter.boss_for_sim.stats.effective_dps


def test_a_file_that_names_the_resistances_of_its_boss_does_not_give_them_to_packs(worker, gd):
    gem = gd.find_gem("Arc")
    boss = dict(enemyFireResist=24, enemyColdResist=0, enemyLightningResist=50)
    dps = []
    for extra in ({}, boss):
        build = opt._ImportedLoadout(worker, gd, gem, file_of(worker, gd, ("Arc",), **extra))
        dps.append([build.evaluate_spec(build.alone(gem, build.supports, {**extra, **more})).stats.effective_dps
                    for more in (PACK, dict(enemyIsBoss="Pinnacle"))])
    (pack, _), (named_pack, named_boss) = dps
    assert named_pack == pytest.approx(pack, rel=1e-6)
    assert named_boss < .8 * named_pack


def test_only_the_skill_that_clears_counts_in_full_dps(worker, gd):
    """The explosion of Shattering Palm is a skill of its own, which PoB adds only to the Full DPS of its group."""
    xml = file_of(worker, gd, ("Comet", dict(includeInFullDPS=True)), ("Arc", dict(includeInFullDPS=False)))
    build = opt._ImportedLoadout(worker, gd, gd.find_gem("Comet"), xml)
    spec = build.alone(gd.find_gem("Arc"), [], PACK)
    assert [(g["gems"][0]["name"], g["includeInFullDPS"]) for g in spec["skills"]] == [("Arc", True)]
    assert build.evaluate_spec(spec).main_skill_name == "Arc"
    assert not build.spec["skills"][1]["includeInFullDPS"], "the file itself stays as it is"


def test_the_calculation_score_knows_the_measured_share(worker, gd, monkeypatch):
    """Snap waits for its setup. Its share is measured, so the flat share for such skills must not count on top."""
    rated, score = [], opt.score_evaluation

    def record(ev, *args, combo_rotation_mult=1., **kwargs):
        rated.append((ev, combo_rotation_mult))
        return score(ev, *args, combo_rotation_mult=combo_rotation_mult, **kwargs)
    monkeypatch.setattr(opt, "score_evaluation", record)
    optimize(file_of(worker, gd, ("Snap",), ("Frostbolt",), ("Elemental Weakness",)), gd)
    paid = [(ev, share) for ev, share in rated if getattr(ev, "_is_paid_wrapped", False)]
    assert paid and all(share == min(1., ev._paid_duty_mult) for ev, share in paid)
    assert any(share < 1 for _, share in paid)


def test_a_leap_that_deals_the_damage_stays_the_main_skill(worker, gd):
    """Molten Crash moves the player, so it counted as a travel skill and a trigger without damage took its place."""
    xml = file_of(worker, gd, ("Molten Crash",), ("Elemental Expression", "Magnified Area I", "Concentrated Area"))
    ev, parsed = worker.evaluate_xml(xml), opt._parse_xml_tree_and_skills(xml, gd)
    for own, other, stays in ((300000., 0., True), (300000., 299999., True), (100., 5000., False)):
        rows = [dict(index=1, gemName="Molten Crash", gems=["Molten Crash"], ownDPS=own),
                dict(index=2, gemName="Elemental Expression", gems=["Elemental Expression"], ownDPS=other)]
        kept, note = opt._auto_select_primary_dps_group(xml, parsed, ev, dict(groupWitnesses=rows), gd)
        assert (kept == xml) is stays, note


@pytest.mark.parametrize("key", [TRAP, LANCE])
def test_the_list_and_the_optimizer_run_the_same_fights(worker, gd, key):
    """The file that the site exports for a saved build has to score there like in the list."""
    saved = entry(key)
    build = archive_reprice.restore_priced_build(worker, gd, load_economy_snapshot(allow_network=False), saved)
    archive_reprice._priced_encounter(worker, gd, saved, build)
    spec = getattr(build.encounter, "published", lambda s: s)(build.spec)
    xml = worker.evaluate_spec(dict(copy.deepcopy(spec), includeExports=True)).pob_xml
    trials = trainer.STANDARD_PROMOTION_TRIALS
    fights = dict(seed=trainer.PROMOTION_SEED, boss_runs=trials["boss"], map_runs=trials["map"])
    listed = joint_fitness(build.score.overall, build.encounter.simulate(**fights).combined_sim_score)
    result = opt.optimize_pob_xml(xml, game_data=gd, playstyle=saved.playstyle, budget_name=saved.budget_tier,
                                  auto_fill_missing=False, optimize_tree=False, optimize_supports=False, optimize_anoint=False)
    assert result["ok"], result
    assert result["original"]["score"] == pytest.approx(listed, abs=.3)
