"""A Mark pays its bonus only as long as the build activates or renews it, whatever socket holds it and whoever reads it."""
import copy
import inspect

import pytest

from poe2_engine import archive_reprice, pob_optimizer as opt, trainer
from poe2_engine.mark_search import SNIPER, measure_socket_setup
from poe2_engine.verifier import silence_buffs, verify_build_spec
from test_imported_fights import RING, file_of, gd, optimize, worker  # noqa: F401 (fixtures)

VOLTAIC = ("Hand of Chayula", "Voltaic Mark")


def test_the_final_price_has_no_unearned_mark_in_any_socket(gd, worker):  # noqa: F811
    spec = dict(classId=2, level=95, items=[dict(slot="Ring 1", raw=RING)], nodes=[], mainSocketGroup=1,
                config=dict(enemyIsBoss="Pinnacle"), includeGroupWitness=True, skills=[
                    dict(gems=[dict(name=n, id=gd.find_gem(n).id, level=20, quality=0) for n in g]) for g in (("Arc",), VOLTAIC)])
    report = verify_build_spec(worker, gd, copy.deepcopy(spec), gd.find_gem("Arc"),
                               run_partner_ablation=False, inspect_roundtrip_xml=False)
    assert report.suppressed_mark_buffs == ["Voltaic Mark"]
    spec["config"] = dict(report.witnessed_config)
    assert worker.evaluate_spec(spec).stats.effective_dps > 1.05 * report.raw_pob_dps, "PoB counts the bonus at all times"
    silence_buffs(spec["skills"], report.suppressed_mark_buffs)
    assert worker.evaluate_spec(spec).stats.effective_dps == pytest.approx(report.raw_pob_dps, rel=1e-4)
    for final_price in (archive_reprice.restore_priced_build, trainer._run_loadout):
        assert "silence_buffs(" in inspect.getsource(final_price)


def test_an_import_gets_no_bonus_from_a_mark_that_it_never_activates(gd, worker):  # noqa: F811
    gem = gd.find_gem("Arc")
    plain, marked = file_of(worker, gd, ("Arc",), VOLTAIC[:1]), file_of(worker, gd, ("Arc",), VOLTAIC)
    dps = [opt._price_xml_rotation(worker, gd, gem, [], xml, 1) for xml in (plain, marked)]
    assert worker.evaluate_xml(marked).stats.effective_dps > 1.05 * dps[0][1].stats.effective_dps
    assert dps[1][1].stats.effective_dps == pytest.approx(dps[0][1].stats.effective_dps, rel=1e-4)
    assert opt._silenced_marks(dps[1][0]) == {"Voltaic Mark"} and not opt._silenced_marks(marked)
    assert any("Voltaic Mark is priced without its bonus" in n for n in optimize(marked, gd)["notices"])


def test_an_import_waits_for_snipers_mark_like_training(gd, worker):  # noqa: F811
    gem = gd.find_gem("Arc")
    xml = file_of(worker, gd, ("Arc",), (SNIPER,))
    _, full, always, duty, _ = opt._price_own_rotation(worker, gd, gem, [], xml, 1)
    text, ev, dps, share, _ = opt._price_xml_rotation(worker, gd, gem, [], xml, 1)
    worker.evaluate_xml(text)
    build = opt._ImportedLoadout(worker, gd, gem, text)
    _, weighted, *_ = measure_socket_setup(worker, gd, build.spec, gem, [], False, ev.main_skill_name, SNIPER)
    assert dps == pytest.approx(weighted, rel=1e-3) and dps < .99 * always
    assert share / duty == pytest.approx(dps / always)
    assert ev.stats.effective_dps == pytest.approx(full.stats.effective_dps), "the sheet itself stays as it is"


def test_the_clear_search_keeps_the_auras_of_the_loadout(gd, monkeypatch):  # noqa: F811
    """It builds the auras again for every skill it tries. Called Shots then had the bonus of its Mark switched on again,
    and another support gem took the place of the own one."""
    from types import SimpleNamespace

    from poe2_engine import optimizer
    from poe2_engine.pob_runtime import BuildStats, EvaluationResult
    from poe2_engine.rotation_optimizer import optimize_clear_rotation
    asked = []
    group = lambda **state: dict(gems=[dict(name="Called Shots"), dict(name="Voltaic Mark", **state)])

    def evaluate(spec):
        asked.append(spec["skills"][1]["gems"])
        return EvaluationResult(True, 95, "", "", "", 0, 0, BuildStats.from_dict(dict(effectiveDPS=1e6, speed=1)))
    monkeypatch.setattr(optimizer, "_build_spec_dict", lambda *a, **k: dict(
        skills=[dict(gems=[dict(name=a[3].name)]), group()], config=a[11]))
    monkeypatch.setattr(trainer, "sync_main_skill_stat_set", lambda *a, **k: None)
    tier = SimpleNamespace(character_level=95, support_slots=4, is_ssf=False, max_divines=500., gem_level=20, gem_quality=20)
    tree = SimpleNamespace(main_nodes=[1], weapon_set1_nodes=[], weapon_set2_nodes=[], ascendancy_nodes=[],
                           attribute_choices={}, ws2_evaluation=None, evaluation=SimpleNamespace(group_witnesses=[]))
    for state in ({}, dict(enableGlobal1=False)):
        asked.clear()
        own = group(**state)
        own["gems"].append(dict(name="Eternal Mark"))
        verified = dict(skills=[dict(gems=[dict(name="Ball Lightning")]), own], mainSocketGroup=1)
        optimize_clear_rotation(SimpleNamespace(evaluate_spec=evaluate, score_supports=lambda **_: {}), gd, None, None, tier,
                                gd.find_gem("Ball Lightning"), [], [], SimpleNamespace(offense_profile=""), tree,
                                dict(enemyIsBoss="Pinnacle", enemyLevel=82), verified_spec=verified)
        assert len(asked) > 2 and all(gems == own["gems"] for gems in asked)
