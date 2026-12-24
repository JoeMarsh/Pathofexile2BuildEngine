"""The boss and map ladders: what each rung is, how it is scored and what a build must beat to qualify."""
import random
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from poe2_engine import certification as cert, pinnacle, sim
from test_sim_v3 import _make_eval, _make_stats

KEYS = sim.PINNACLE_SUITE_KEYS


def _suite(first=None, presets=None, **kw):
    first, presets = first or {}, presets or {}
    enc = {k: dict(name=k, runs=1000, kill_rate=1., first_attempt_rate=first.get(k, 1.), deathless_rate=first.get(k, 1.),
                   one_shot_deaths=0, attrition_deaths=round(1000 * (1 - first.get(k, 1.))), mana_uptime=1.) for k in KEYS}
    maps = {p: dict(preset=p, weight=1., runs=80, deathless_rate=presets.get(p, 1.), completion_rate=presets.get(p, 1.),
                    maps_per_hour=20., packs=50, rares=5, dangerous_for_hc=False)
            for p in ("basic", "standard", "juiced", "heavy", "stress")}
    mean = sum(first.get(k, 1.) for k in KEYS) / 5
    boss = NS(runs=5000, per_encounter=enc, first_attempt_rate=mean, kill_rate=1., mana_uptime=1., deathless_rate=mean,
              one_shot_deaths=0, attrition_deaths=0, elapsed_combat_seconds=0., kill_ttk_seconds=20., kills_per_hour=50.,
              encounter_name="ladder")
    t15 = NS(runs=560, per_scenario=maps, deathless_rate=.9, completion_rate=.9, all_hc_scenarios_passed=True,
             xp_efficiency_factor=1., first_failure_counts={}, selected_pack_skill="", selected_pack_mode="")
    return NS(t15_map=t15, pinnacle_boss=boss)


def _certify(monkeypatch, suite, playstyle="softcore", tier="endgame"):
    monkeypatch.setattr(cert, "simulate_build_suite", lambda *a, map_runs, boss_runs, **kw: (
        setattr(suite.t15_map, "runs", map_runs), setattr(suite.pinnacle_boss, "runs", boss_runs), suite)[2])
    monkeypatch.setattr(cert, "run_deterministic_hc_stress_test", lambda *a, **kw: NS(passed=True, failed_checks=[], margin_score=80.))
    ev = _make_eval(_make_stats(), "Deadeye", "Lightning Arrow")
    return cert.certify_build(ev, None, playstyle=playstyle, tier_name=tier)


def test_rungs_carry_client_life_and_the_unique_damage_cut():
    scripts = [pinnacle.script(sim.BOSS_PROFILES[k].script) for k in KEYS]
    assert [round(s.damage_to_kill() / 1e6, 1) for s in scripts] == [1.8, 10.0, 10.4, 18.0, 15.3]
    slam = pinnacle.HASK.opening[3].hits[0]
    assert slam.phys == round(324.19 * 3 * 2.25 * pinnacle.RARITY_DAMAGE)
    for s in scripts:
        for action in s.opening + s.later:
            assert action.busy > 0 and action.cooldown >= 0
            for move in action.hits:
                assert move.windup > 0 and move.phys + move.ele > 0
    assert pinnacle.script("") is None and sim.BOSS_PROFILES["map_boss_t15"].script == ""


def _choices(script, actions, seconds, seed):
    rng, now, ready, out = random.Random(seed), 0., {}, []
    while now < seconds:
        action = pinnacle.choose_action(actions, ready, now, rng)
        if action is None:
            now += .1
            continue
        out.append((now, action))
        now += action.busy + (rng.uniform(*pinnacle.WALK) if rng.random() < pinnacle.WALK_CHANCE else 0)
    return out


def test_bosses_pick_at_random_among_attacks_that_are_off_cooldown():
    for key in KEYS:
        s = pinnacle.script(sim.BOSS_PROFILES[key].script)
        for actions in filter(None, (s.opening, s.later)):
            last = {}
            for now, action in _choices(s, actions, 600, 5):
                group = action.group or id(action)
                assert now - last.get(group, -999) >= last.get((group, "cd"), 0) - 1e-9, (s.name, action)
                last[group], last[group, "cd"] = now, action.cooldown
    a, b = ([x[1].busy for x in _choices(pinnacle.SEVIRA, pinnacle.SEVIRA.later, 60, seed)] for seed in (1, 2))
    assert a != b, "two fights do not play the same list"


def test_sevira_attacks_as_often_as_on_footage():
    """Second bar at youtube.com/watch?v=JljflOf3qU4, 58 seconds of play: 22 attacks, 6 of them swings, 30 contacts."""
    runs = [_choices(pinnacle.SEVIRA, pinnacle.SEVIRA.later, 58, seed) for seed in range(200)]
    mean = lambda f: sum(f([a for _, a in r]) for r in runs) / len(runs)
    assert mean(len) == pytest.approx(22, abs=1.5)
    assert mean(lambda r: sum(len(a.hits) for a in r)) == pytest.approx(30, abs=2.5)
    assert mean(lambda r: sum(a.cooldown == 0 for a in r)) == pytest.approx(6, abs=4), "one fight has few swings"


def test_corrupted_blood_takes_a_loss_of_life_once_more():
    blood = sim._corrupted_blood
    assert blood(1000., 2000., 300., 0., 450.) == (1000., 450.), "a hit that inflicts it does not feed on itself"
    assert blood(1000., 2000., 300., 450., 0.) == (700., 150.)
    assert blood(1000., 2000., 0., 450., 0.) == (1000., 450.), "Energy Shield losses do not count"
    assert blood(1000., 2000., 0., 900., 900.)[1] == 1000., "at most half the maximum Life"
    moves = [m for a in pinnacle.SEVIRA.opening for m in a.hits]
    assert sorted(m.blood for m in moves if m.blood) == [.31, .5, .75, 1.5] and [m.name for m in moves if m.sure] == ["Delayed bite"]
    assert not any(m.blood or m.sure for k in KEYS if "sevira" not in k
                   for a in pinnacle.script(sim.BOSS_PROFILES[k].script).opening for m in a.hits)


def test_corrupted_blood_and_the_bite_make_sevira_harder(monkeypatch):
    stats = _make_stats(life=2600, energy_shield=0, phys_max_hit=3000, min_ele_max_hit=9000, effective_dps=150_000)

    def rate():
        return sim.simulate_boss_encounter(stats, "ladder_sevira", runs=300, seed=4, extra_portals_override=0).first_attempt_rate
    now = rate()
    for a in pinnacle.SEVIRA.opening + pinnacle.SEVIRA.later:
        for m in a.hits:
            for field, off in (("blood", 0.), ("sure", False)):
                if getattr(m, field):
                    monkeypatch.setitem(m.__dict__, field, off)
    assert rate() > now + .05


def test_a_script_reads_the_defence_of_its_own_element():
    base = dict(life=2500, energy_shield=0, phys_max_hit=60_000, min_ele_max_hit=900, effective_dps=400_000)

    def rate(**kw):
        stats = replace(_make_stats(**base), **kw)
        return sim.simulate_boss_encounter(stats, "ladder_divinity", runs=30, seed=4, extra_portals_override=0).first_attempt_rate
    assert rate(lightning_max_hit=60_000) > rate(lightning_max_hit=900) == rate(lightning_max_hit=900, fire_max_hit=900)


def test_a_slow_kill_of_a_harder_boss_is_worth_more_than_no_kill():
    rep = lambda ttk, kill, hp: NS(kill_ttk_seconds=ttk, kill_rate=kill, damage_required=hp)
    eff = lambda *a: sim.kill_efficiency(rep(*a), "softcore")
    assert eff(60., 1., 18e6) > eff(300., 0., 18e6)
    # The same damage per second is worth the same against a boss with twice the life.
    assert eff(20., 1., 7e6) == pytest.approx(eff(40., 1., 14e6))


def test_ladder_reports_how_far_a_build_gets():
    rows = {k: {"first_attempt_rate": 1.} for k in KEYS}
    assert sim.ladder_result(rows)["reached"] == 5
    rows[KEYS[2]]["first_attempt_rate"] = .5
    out = sim.ladder_result(rows)
    assert out["reached"] == 2 and out["qualifies"] and len(out["beaten"]) == 4
    rows[KEYS[1]]["first_attempt_rate"] = .87
    assert not sim.ladder_result(rows)["qualifies"] and sim.ladder_result(rows, 1)["qualifies"]
    assert sim.ladder_result({})["reached"] == 0


def test_only_the_required_rungs_and_maps_decide_qualification(monkeypatch):
    hard = dict.fromkeys(KEYS[2:], .1)
    rep = _certify(monkeypatch, _suite(hard, {"heavy": .3, "stress": .3}))
    assert rep.certified, rep.failed_gates
    assert rep.exposure["boss_ladder"]["reached"] == 2 and rep.exposure["map_ladder"]["reached"] == "juiced"
    assert not _certify(monkeypatch, _suite({KEYS[1]: .87})).certified
    assert not _certify(monkeypatch, _suite(presets={"juiced": .9})).certified


def test_a_cheaper_budget_has_a_lower_minimum(monkeypatch):
    suite = _suite({KEYS[1]: .1}, {"juiced": .2})
    assert _certify(monkeypatch, suite, tier="mid_game").certified
    assert not _certify(monkeypatch, suite, tier="endgame").certified


def test_maps_must_be_finished_and_not_only_survived(monkeypatch):
    suite = _suite()
    suite.t15_map.per_scenario["standard"]["completion_rate"] = .5
    rep = _certify(monkeypatch, suite)
    assert not rep.certified and any(g.startswith("map_completion") for g in rep.failed_gates)


def test_hardcore_allows_no_death_on_a_required_rung(monkeypatch):
    assert _certify(monkeypatch, _suite({KEYS[4]: .2}), "hardcore").certified
    assert not _certify(monkeypatch, _suite({KEYS[0]: .999}), "hardcore").certified
    assert not _certify(monkeypatch, _suite(presets={"standard": .99}), "hardcore").certified


def test_a_missing_rung_cannot_pass(monkeypatch):
    suite = _suite()
    del suite.pinnacle_boss.per_encounter[KEYS[1]]
    rep = _certify(monkeypatch, suite)
    assert not rep.certified and any(g.startswith("boss_rungs_not_fought") for g in rep.failed_gates)


def test_a_hardcore_run_ends_only_on_a_required_rung(monkeypatch):
    fought = []

    def fight(stats, key, runs, stop_on_death, **kw):
        fought.append((key, stop_on_death))
        dead = key == KEYS[2]
        return sim.BossSimReport(key, runs, 1., 0. if dead else 1., 10., 1., 1., int(dead), 0, 50., deathless_rate=1.)
    monkeypatch.setattr(sim, "simulate_boss_encounter", fight)
    sim.simulate_pinnacle_suite(_make_stats(), runs=10, stop_on_death=True)
    assert [k for k, _ in fought] == list(KEYS) and [s for _, s in fought] == [True, True, False, False, False]
    fought.clear()
    sim.simulate_pinnacle_suite(_make_stats(), runs=10, stop_on_death=True, minimum_rungs=3)
    assert len(fought) == 3


def test_a_single_death_does_not_swing_the_hardcore_score(monkeypatch):
    ev = _make_eval(_make_stats(), "Deadeye", "Lightning Arrow")
    base = sim.simulate_map_suite(ev.stats, runs=28, playstyle="hardcore")
    scores = []
    for needed in (1., 1 - 1 / 280, .97, .90):
        monkeypatch.setattr(sim, "simulate_map_suite", lambda *a, **kw: replace(base, required_deathless_rate=needed, deathless_rate=1.))
        scores.append(sim.simulate_build_suite(ev, boss_runs=10, map_runs=28, playstyle="hardcore").combined_sim_score)
    assert scores[0] - scores[1] < 5 and scores[0] > scores[1] > scores[2] == scores[3]
