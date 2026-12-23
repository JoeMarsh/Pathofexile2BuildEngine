"""The score, the fights and the list all rate the damage that the rotation pays for, and rate it once."""
from types import SimpleNamespace

import pytest

from poe2_engine import pob_optimizer as opt
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness
from poe2_engine.rotation_payments import scored_evaluation
from poe2_engine.scoring import joint_fitness

PAYMENT = dict(seconds=60, cycles=30, life_spent=0, life_budget=0, partner="Sunder", dps=1.)


def sheet(**stats):
    return EvaluationResult(True, 95, "Warrior", "Titan", "Shield Wall", 0, 0,
                            stats=BuildStats.from_dict(dict(effectiveDPS=100000, speed=2, life=3000, **stats)))


def report(paid=40000., valid=True, charge=None, **price):
    return SimpleNamespace(valid=valid, witnessed_effective_dps=paid, rage_price=price, charge_payment=charge or {})


def test_the_score_rates_the_damage_that_the_replay_paid():
    ev = sheet()
    scored, share = scored_evaluation(ev, report(payment=PAYMENT, factor=.5), .8)
    assert (scored.stats.effective_dps, scored.stats.speed, share) == (40000, .5, 1.), "not 100000 * .8"
    scored, share = scored_evaluation(ev, report(mean=12., factor=.7), .8)
    assert (scored.stats.effective_dps, scored.stats.speed, share) == (pytest.approx(70000), 2, .8)
    assert ev.stats.effective_dps == 100000


def test_without_a_replay_or_a_valid_report_nothing_changes():
    ev = sheet()
    for r in (report(), report(valid=False, payment=PAYMENT, factor=.5), report(paid=0., payment=PAYMENT, factor=0.)):
        assert scored_evaluation(ev, r, .8) == (ev, .8)


def test_an_edited_loadout_keeps_its_paid_share():
    better = sheet()
    better.stats.effective_dps *= 1.1
    scored, share = scored_evaluation(better, report(payment=PAYMENT, factor=.5), .8, sheet().stats)
    assert scored.stats.effective_dps == pytest.approx(44000) and share == 1.


def test_the_optimizer_charges_the_duty_cycle_once():
    ev = sheet()
    ev._paid_duty_mult, ev._has_payment = .25, False
    raw, share = opt._before_duty(ev), opt._fight_share(ev)
    assert share == .25 and raw.stats.effective_dps * share == pytest.approx(ev.stats.effective_dps)
    ev._has_payment = True
    assert opt._fight_share(ev) == 1. and opt._before_duty(ev) is ev, "the replay holds the time already"
    ev._has_payment, ev._paid_duty_mult = False, 1.3
    assert opt._fight_share(ev) == 1. and opt._before_duty(ev) is ev, "Rage can pay more than the snapshot"


def test_the_optimizer_shows_the_score_of_the_build_list():
    parsed = dict(active_main_nodes=[], asc_nodes=[], keystones=[], notables=[])
    snap = opt._serialize_build_snapshot(
        label="", xml_text="<PathOfBuilding/>", ev=sheet(), sim_dict=dict(combined_sim_score=60.), score_overall=50.,
        parsed=parsed, insp_lists=dict(uniques=[], keystones=[], notables=[], spirit_gems=[]), supports=[])
    assert snap["score"] == round(joint_fitness(50., 60.), 1) == 55.5 and snap["calculation_score"] == 50.


def test_supporting_casts_of_the_other_weapon_set_take_time_and_attacks_there_do_not():
    pays = opt._cast_from_the_other_set
    assert pays(GroupWitness(2, "", "Elemental Weakness", is_curse=True, weapon_set=2))
    assert pays(GroupWitness(2, "", "Infernal Cry", warcry_cast_time=.8, weapon_set=2))
    assert pays(GroupWitness(2, "Exposure (Flame Wall)", "Flame Wall", weapon_set=2))
    assert not pays(GroupWitness(2, "", "Heavy Swing", speed=3, weapon_set=2))
    assert not pays(GroupWitness(2, "Set-2 Clear (Leap Slam)", "Leap Slam", speed=1, weapon_set=2))
