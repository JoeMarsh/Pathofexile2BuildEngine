"""Small edits to an exact saved loadout, and the search lane that schedules them."""
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from poe2_engine import trainer, tune_search
from poe2_engine.discovery_scheduler import SHARES, TUNE_DEPTH, TUNE_WITHIN, DiscoveryScheduler
from poe2_engine.pob_runtime import BuildStats, PoBWorker
from test_saved_loadout import TRAP, econ, entry, gd  # noqa: F401  (fixtures)


def _build(key, fitness, **kw):
    e = NS(archetype_key=key, verified=True, fitness=fitness, maps_per_hour=5, pinnacle_kill_rate=1, priced_spec={"x": 1},
           main_skill="x", sim_bosser=1, sim_mapper=1, sim_tank=1, mana_uptime=1, estimated_divines=1, button_count=1,
           combo_partner="", defense_profile="", supports=[], **kw)
    e.to_dict = lambda: dict(archetype_key=key, fitness=e.fitness, class_id=1, main_nodes=[])
    return e


def _plan(**scores):
    archive = NS(discovery_state={}, archetypes={f"A::{k}": _build(f"A::{k}", v) for k, v in scores.items()},
                 arm_pulls={f"A::{k}": 1 for k in scores}, experimental_search=False, selection=lambda e: e.fitness)
    plan = DiscoveryScheduler(archive, list(archive.archetypes), [], "hybrid", 0)
    return archive, plan


def _finish(archive, plan, seq, entry, lane="tune", seconds=1):
    """What the training loop does with a result: record it, then tell the scheduler."""
    key = entry.archetype_key
    old = archive.archetypes.get(key)
    if old is None or entry.fitness > old.fitness:
        archive.archetypes[key] = entry
    plan.pending[seq] = (key, lane, None)
    plan.finish(seq, seconds, entry)


def _tune(plan, seq=0):
    """Force the lane by giving all the others their time."""
    plan.cost.update({lane: 1e6 for lane in SHARES if lane != "tune"})
    lane, key, _ = plan.choose(seq)
    return lane, key


def test_shares_cover_all_of_the_time():
    assert sum(SHARES.values()) == pytest.approx(1)


def test_only_strong_builds_with_an_exact_loadout_are_tuned():
    archive, plan = _plan(best=80, near=80 - TUNE_WITHIN, weak=79 - TUNE_WITHIN, old=78)
    archive.archetypes["A::old"].priced_spec = None
    assert set(plan._tunable(list(archive.archetypes))) == {"A::best", "A::near"}
    assert _tune(plan) == ("tune", "A::best")
    assert plan.tuning_source(0)["entry"]["fitness"] == 80
    archive.experimental_search = True
    assert _tune(plan, 1)[0] != "tune"


def test_a_loadout_is_left_alone_after_two_tries_without_a_gain():
    archive, plan = _plan(best=80)
    for seq in range(TUNE_DEPTH):
        assert _tune(plan, seq) == ("tune", "A::best") and plan.sources[seq]["depth"] == seq
        plan.finish(seq, 100, _build("A::best", 80))
    assert not plan._tunable(["A::best"])
    # Tuning tries do not use up the ordinary tries of a pair.
    assert not plan.attempts["A::best"] and plan.cost["tune"] == 100 * TUNE_DEPTH
    # A gain in a try that also used up its list continues further down the list.
    better = _build("A::best", 80.5)
    archive.archetypes["A::best"] = better
    plan.tuning["A::best"]["depth"] = 0
    _tune(plan, 7)
    plan.finish(7, 1, better, tuning={"exhausted": True})
    assert plan.tuning["A::best"]["depth"] == 1
    # A new and better build starts over.
    _finish(archive, plan, 9, _build("A::best", 81), lane="refine")
    assert plan._tunable(["A::best"])["A::best"]["depth"] == 0


def test_a_better_generated_build_is_tuned_before_it_is_compared_with_a_tuned_one():
    archive, plan = _plan(best=70)
    _tune(plan)
    tuned = _build("A::best", 74)
    archive.archetypes["A::best"] = tuned
    plan.finish(0, 100, tuned)
    assert plan.tuning["A::best"] == {"bar": 70, "depth": 0, "tries": 1}
    _finish(archive, plan, 1, _build("A::best", 69), lane="refine")
    assert not plan.challengers
    _finish(archive, plan, 2, _build("A::best", 71), lane="refine")
    source = plan._tunable(["A::best"])["A::best"]
    assert source["rival"] and source["entry"]["fitness"] == 71 and archive.archetypes["A::best"] is tuned
    # It gets a second try while it still improves, then the tuned build stays.
    for seq, score, left in ((3, 72.5, True), (4, 73.5, False)):
        _tune(plan, seq)
        _finish(archive, plan, seq, _build("A::best", score))
        assert bool(plan.challengers) is left
    # A rival that overtakes replaces the old build.
    _finish(archive, plan, 5, _build("A::best", 73), lane="refine")
    _tune(plan, 6)
    winner = _build("A::best", 75)
    _finish(archive, plan, 6, winner)
    assert archive.archetypes["A::best"] is winner and not plan.challengers and plan.tuning["A::best"]["bar"] == 73


def test_a_cancelled_try_changes_nothing_but_the_clock():
    archive, plan = _plan(best=80)
    _tune(plan)
    plan.finish(0, 5, cancelled=True)
    assert not plan.tuning and not plan.sources and plan.cost["tune"] == 5


def test_stat_changes_of_an_edit_apply_to_other_versions_of_the_build():
    stats = lambda **kw: BuildStats.from_dict(dict(life=4000, mana=500, speed=2, **kw))
    before, after = stats(effectiveDPS=100_000, armour=0), stats(effectiveDPS=110_000, armour=500)
    # The map version of the build has more damage and its own armour.
    moved = tune_search._moved(stats(effectiveDPS=200_000, armour=1000), before, after)
    assert moved.effective_dps == pytest.approx(220_000) and moved.armour == 1500 and moved.life == 4000
    assert tune_search._moved(before, before, after) == after


def test_two_edits_merge_only_when_they_touch_different_things(gd):  # noqa: F811
    spec = trainer.saved_priced_spec(entry(TRAP))
    item = lambda k, raw: dict(spec, items=[dict(i, raw=raw) if n == k else i for n, i in enumerate(spec["items"])])
    one, two = item(0, "Rarity: RARE\nOne"), item(1, "Rarity: RARE\nTwo")
    both = tune_search._merge(gd, spec, two, one)
    assert [i["raw"] for i in both["items"][:2]] == ["Rarity: RARE\nOne", "Rarity: RARE\nTwo"]
    assert tune_search._merge(gd, spec, item(0, "Rarity: RARE\nOther"), one) is None
    assert tune_search._merge(gd, spec, dict(spec, jewelTemplate="x"), one)["jewelTemplate"] == "x"


def test_a_link_for_packs_is_listed_apart_from_links_for_one_enemy(gd, monkeypatch):  # noqa: F811
    """Chain deals nothing more to a boss. Ranked by damage alone it stands behind all links that do, and is never tried."""
    knives, stats = gd.find_gem("Ethereal Knives"), BuildStats.from_dict(dict(effectiveDPS=100., projectileCount=5))
    reading = {"Chain III": dict(dps=100., chainCount=2), "Elemental Armament II": dict(dps=130.), "Fork": dict(dps=1., forkCount=1)}
    worker = NS(evaluate_spec=lambda spec: NS(ok=True),
                score_supports=lambda ids, **_: {"scores": {n: dict(name=n, projectileCount=5, areaOfEffectMod=1., **r) for n, r in reading.items()}})
    b = NS(gem=knives, tier=NS(character_level=95), encounter=NS(pack_clear_options=[]))
    links = [dict(name=n) for n in (knives.name, "Elemental Focus")]
    offered = [(gd.gems_by_name[n], 0.) for n in reading]
    monkeypatch.setattr(tune_search, "_eligible", lambda *_: offered)
    edits = list(tune_search._support_edits(worker, gd, b, dict(skills=[dict(gems=links)]), NS(stats=stats), None, 0., set()))
    pack = {name: gain for gain, kind, name, *_ in edits if kind == "pack"}
    assert "Elemental Focus > Chain III" in pack and pack["Elemental Focus > Chain III"] > .2
    assert not any("Armament" in name for name in pack)
    assert sum(e[1] == "support" for e in edits) == len(reading)


def test_a_second_skill_can_be_left_out(gd):  # noqa: F811
    def group(name, label, **rest):
        return dict(label=f"{label} ({name})", enabled=True, includeInFullDPS=False, gems=[{"name": name}], **rest)

    e = replace(entry(TRAP), one_button=False, combo_partner="", charge_setup=None)
    spec = trainer.saved_priced_spec(entry(TRAP))
    skills = [spec["skills"][0], group("Infernal Cry", "Warcry"), group("Frost Wall", "Defense"), group("Despair", "Curse"),
              group("Shroud", "Travel"), group("Herald of Ice", "Spirit"), group("Skeletal Reaver", "Minion Army"),
              group("Leap Slam", "Item", grantSlot="Gloves"), group("Emergency Reload", "Empower"), dict(group("Blink", ""), label="Blink")]
    spec = dict(spec, mainSocketGroup=1, skills=skills)
    found = tune_search._spare_skills(gd, e, spec, {"infernal cry"})
    assert [n for n, _ in found] == ["Frost Wall", "Blink", "Despair"], "fillers first, and only skills that cost something"
    assert [n for n, _ in tune_search._spare_skills(gd, e, spec, set())] == ["Frost Wall", "Infernal Cry", "Blink", "Despair"]
    assert not tune_search._spare_skills(gd, replace(e, one_button=True), spec, set())
    assert skills[2] not in found[0][1]["skills"] and len(found[0][1]["skills"]) == len(skills) - 1
    e = replace(e, mark_herald_groups=[skills[5]], spirit_gems=["Herald of Ice"], combo_partner="Frost Wall")
    out = tune_search._entry_with(gd, e, found[0][1], e.ascendancy_name, 0.0, spec)
    assert out.combo_partner == "" and out.spirit_gems == ["Herald of Ice"] and out.mark_herald_groups == [skills[5]]
    assert [g["gems"][0]["name"] for g in trainer.saved_priced_spec(out)["skills"]] == [
        g["gems"][0]["name"] for g in found[0][1]["skills"]]


def _fake_tuner(monkeypatch, gd, depth=0, **fakes):
    """`tune_entry` without a calculator. Every full pricing gives 50 points unless `reprice_entry` is given."""
    ev = NS(ok=True, stats=BuildStats.from_dict({}))
    done = dict(fitness=50., hc_stress_passed=False)
    b = NS(tier=NS(max_divines=150., is_ssf=False), gem=None, asc=NS(name="Titan"), spec={}, encounter=None, report=None, mult=1.,
           evaluation=ev, sim=NS(to_dict=dict))
    fight = NS(granted=None, simulate=lambda **k: NS(combined_sim_score=50., hc_stress=None))
    for name, fake in {**dict(
            restore_priced_build=lambda *a: b, reprice_entry=lambda *a, **k: (done, None), scored_evaluation=lambda ev, *a: (ev, 1.),
            shifted=lambda *a: fight, _entry_with=lambda *a: entry(TRAP), _wither_aura=lambda *a: None, _choice_edits=lambda *a: [],
            _affix_edits=lambda *a: [], _anoint_edits=lambda *a: [], _coin_edits=lambda *a: [], _tree_edits=lambda *a: [], _support_edits=lambda *a: [],
            _spare_skills=lambda *a: []), **fakes}.items():
        monkeypatch.setattr(tune_search, name, fake)
    return tune_search.tune_entry(NS(evaluate_spec=lambda s: ev), gd, None, entry(TRAP).to_dict(), seed=1, boss_runs=1, map_runs=1, depth=depth)[1]["rounds"]


def test_a_triggered_spell_waits_for_the_small_edits_and_is_priced_in_full(gd, monkeypatch):  # noqa: F811
    lane = NS(HOSTS=("Cast on Critical",), trials=lambda *a, **k: [("Comet by Cast on Critical", {"skills": []})])
    better = lambda: iter([50., 53.])
    for depth, steps in ((0, []), (1, [["with Comet by Cast on Critical"]]), (2, [])):
        fitness = better()
        rounds = _fake_tuner(monkeypatch, gd, depth, energy_trigger=lane, score_evaluation=lambda *a, **k: NS(overall=50., violations=[]),
                             reprice_entry=lambda *a, **k: (dict(fitness=next(fitness), hc_stress_passed=False), None))
        found = [r for r in rounds if r["family"] == "trigger"]
        assert [r["steps"] for r in found] == steps and all(r["status"] == "kept" and r["fitness"] == 53. for r in found)


def test_a_support_that_the_estimate_overrates_is_priced_once(gd, monkeypatch):  # noqa: F811
    """Rage is not paid in the estimate. The same support in another slot would mislead it again."""
    fitness, calls = iter([50., 45., 45., 45.]), iter(range(10 ** 6))
    rounds = _fake_tuner(
        monkeypatch, gd, reprice_entry=lambda *a, **k: (dict(fitness=next(fitness), hc_stress_passed=False), None),
        score_evaluation=lambda *a, **k: NS(feasible=True, overall=50. + next(calls), violations=[]),
        _support_edits=lambda *a: [(1., "support", f"{old} > Rageforged II", {}, 0.) for old in ("Heft", "Heavy Swing")])
    priced = [r["steps"] for r in rounds if r.get("status")]
    assert priced == [["support Heft > Rageforged II"]] or priced == [["support Heavy Swing > Rageforged II"]]


@pytest.mark.parametrize("violation, tuned", [("Chaos Res {}% < 60%", True), ("Ele Max Hit {} (eff 8159) < 8250", False)])
def test_a_build_that_misses_a_target_can_be_tuned(gd, monkeypatch, violation, tuned):  # noqa: F811
    """The build has 58% Chaos Resistance. An edit that misses the same target counts, one that misses another does not."""
    calls = iter(range(10 ** 6))

    def score(*a, **k):
        first = next(calls) == 0
        return NS(feasible=False, overall=50. if first else 60., violations=["Chaos Res 58% < 60%"] if first else [violation.format(55)])

    row = _fake_tuner(monkeypatch, gd, score_evaluation=score, _choice_edits=lambda *a: [("another choice", {})])[0]
    assert (row["family"], row["tried"], row["steps"]) == ("ascendancy", 1, ["another choice"] if tuned else [])


def test_a_tuning_try_returns_an_exact_and_never_worse_build(gd, econ, pob_worker, monkeypatch):  # noqa: F811
    monkeypatch.setattr(tune_search, "PER_KIND", {"affix": 3, "anoint": 1, "coin": 1, "tree": 2, "support": 1})
    monkeypatch.setattr(trainer, "FINALS_PROMOTION_TRIALS", {"boss": 40, "map": 28})
    monkeypatch.setattr(trainer, "TUNE_SECONDS", 32.0)
    w = pob_worker
    start, _ = tune_search.reprice_entry(w, gd, econ, entry(TRAP).to_dict(), seed=trainer.PROMOTION_SEED, boss_runs=40, map_runs=28)
    res = trainer._execute_episode_core(w, gd, dict(tune={"depth": 0}, parent=start, economy=econ.to_dict(), ep_idx=0))
    out = trainer.ArchiveEntry.from_dict(res["entry"])
    again, _ = tune_search.reprice_entry(w, gd, econ, res["entry"], seed=trainer.PROMOTION_SEED, boss_runs=40, map_runs=28)
    assert res["tuning"]["start"] == start["fitness"] and out.fitness >= start["fitness"]
    assert out.verified and trainer.saved_priced_spec(out) and again["fitness"] == out.fitness
    assert res["trials"]["kind"] == "tuning" and res["sim"]["t15_map"]["maps_per_hour"] == pytest.approx(out.maps_per_hour)


def test_a_burning_build_with_spare_spirit_tries_the_withering_aura(gd):  # noqa: F811
    """Withered raises all Damage over Time since 1.0. Our best Flameblast build left 34 Spirit unused."""
    e, spec = replace(entry(TRAP), charge_setup=None), trainer.saved_priced_spec(entry(TRAP))
    e.spirit_gems = [n for n in e.spirit_gems if n != "Withering Presence"]
    spec["skills"] = [g for g in spec["skills"] if g["gems"][0]["name"] != "Withering Presence"]
    b = NS(tier=NS(gem_level=20, gem_quality=20, character_level=95), gem=gd.find_gem("Viper Strike"))

    def tried(spirit, dot, spec=spec, b=b):
        worker = NS(evaluate_spec=lambda s: NS(stats=BuildStats.from_dict(dict(effectiveDPS=100., totalDotDPS=dot, spiritUnreserved=spirit))))
        return tune_search._wither_aura(worker, gd, b, spec)

    trial = tried(4, 80.)
    assert [g["name"] for g in trial["skills"][-1]["gems"]] == ["Withering Presence", "Prolonged Duration II"]
    assert tried(-1, 80.) is None and tried(4, 5.) is None and tried(4, 80., trial) is None
    far = NS(tier=b.tier, gem=gd.find_gem("Gas Arrow"))
    assert tried(4, 80., b=far) is None, "the Presence ends at 4 metres"
    out = tune_search._entry_with(gd, e, trial, e.ascendancy_name, 0.0, spec)
    assert out.spirit_gems == [*e.spirit_gems, "Withering Presence"]
    assert len(trainer.saved_priced_spec(out)["skills"]) == len(spec["skills"]) + 1


def test_the_choices_of_an_ascendancy_are_tried(gd):  # noqa: F811
    """99% of Master at Arms Eviscerate players take Defensive Styles. Ours kept Lessons in War, which gave them nothing."""
    path = [34463, 50042, 18262, 45394, 30726, 27144, 34566, 1718, 42459, 635]
    spec = {"nodes": path, "attributeChoices": {"30726": 49529, "635": 19007}, "weaponSets": {}, "skills": []}
    edits = dict(tune_search._choice_edits(gd, "Master at Arms", spec, set()))
    assert {f"Lessons in War > Defensive Styles: {o}" for o in ("Restraint", "Abundance", "Bait and Switch")} <= set(edits)
    trial = edits["Lessons in War > Defensive Styles: Abundance"]
    assert 57008 in trial["nodes"] and 635 not in trial["nodes"] and "635" not in trial["attributeChoices"]
    assert 49874 in edits["Vaal Artefacts > Karui Artefacts"]["nodes"]
    assert any(n.startswith("Formative Years >") for n in edits)
    granted = dict(spec, skills=[{"gems": [{"name": "Blood of the Arena"}]}])
    assert not any(n.startswith("Formative Years >") for n in dict(tune_search._choice_edits(gd, "Master at Arms", granted, set())))
    assert spec["nodes"] == path


def test_support_edits_uses_fast_skills_path(gd, monkeypatch):  # noqa: F811
    knives, stats = gd.find_gem("Ethereal Knives"), BuildStats.from_dict(dict(effectiveDPS=100., projectileCount=5))
    reading = {"Elemental Armament II": dict(dps=130.)}
    calls = []
    worker = NS(
        evaluate_spec=lambda spec: (calls.append("spec"), NS(ok=True))[1],
        evaluate_skills_fast=lambda skills, msg=1, cfg=None: (calls.append(("skills_fast", msg, cfg)), NS(ok=True))[1],
        score_supports=lambda ids, **_: {"scores": {n: dict(name=n, projectileCount=5, areaOfEffectMod=1., **r) for n, r in reading.items()}},
    )
    b = NS(gem=knives, tier=NS(character_level=95), encounter=NS(pack_clear_options=[]))
    spec = dict(classId=2, items=[], nodes=[1], mainSocketGroup=1, config={"enemyIsBoss": "Pinnacle"},
                skills=[dict(gems=[dict(name=n) for n in (knives.name, "Elemental Focus", "Controlled Destruction")])])
    monkeypatch.setattr(tune_search, "_eligible", lambda *_: [(gd.gems_by_name["Elemental Armament II"], 0.)])

    # Standalone call: slot 1 loads via evaluate_spec, slot 2 uses evaluate_skills_fast.
    list(tune_search._support_edits(worker, gd, b, spec, NS(stats=stats), None, 0., set()))
    assert calls == ["spec", ("skills_fast", 1, None)]

    # Pre-loaded evaluator (as inside tune_entry): every slot uses evaluate_skills_fast with zero full evaluate_spec.
    calls.clear()
    ev_helper = tune_search._SpecEvaluator(worker)
    ev_helper.evaluate(spec)
    calls.clear()
    list(tune_search._support_edits(ev_helper, gd, b, spec, NS(stats=stats), None, 0., set()))
    assert calls == [("skills_fast", 1, None), ("skills_fast", 1, None)]


def test_tune_entry_routes_tree_skill_and_item_edits_to_fast_paths(gd, monkeypatch):  # noqa: F811
    base_spec = dict(
        classId=2, ascendancyId=1, level=95,
        items=[dict(slot="Ring 1", raw="Rarity: RARE\nBase")],
        jewelTemplate="", uniqueJewel=None, activeWeaponSet=1,
        nodes=[1, 2], attributeChoices={}, weaponSets={},
        skills=[dict(gems=[dict(name="Arc"), dict(name="Heft")])],
        mainSocketGroup=1, config={"enemyIsBoss": "Pinnacle"},
    )
    tree_a = dict(base_spec, nodes=[1, 3])
    tree_b = dict(base_spec, nodes=[1, 4])
    choice_a = dict(base_spec, nodes=[1, 5], attributeChoices={"5": 9})
    affix_a = dict(base_spec, items=[dict(slot="Ring 1", raw="Rarity: RARE\nNew")])
    support_a = dict(base_spec, skills=[dict(gems=[dict(name="Arc"), dict(name="Controlled Destruction")])])

    ev = NS(ok=True, stats=BuildStats.from_dict({}))
    calls = []
    worker = NS(
        evaluate_spec=lambda spec: (calls.append("spec"), ev)[1],
        evaluate_tree_fast=lambda *a, **k: (calls.append("tree_fast"), ev)[1],
        evaluate_skills_fast=lambda *a, **k: (calls.append("skills_fast"), ev)[1],
    )
    done = dict(fitness=50., hc_stress_passed=False)
    b = NS(tier=NS(max_divines=150., is_ssf=False), gem=None, asc=NS(name="Titan"), spec=base_spec,
           encounter=None, report=None, mult=1., evaluation=ev, sim=NS(to_dict=dict))
    fight = NS(granted=None, simulate=lambda **k: NS(combined_sim_score=50., hc_stress=None))
    for name, fake in dict(
        restore_priced_build=lambda *a: b, reprice_entry=lambda *a, **k: (done, None),
        scored_evaluation=lambda ev, *a: (ev, 1.), shifted=lambda *a: fight,
        _entry_with=lambda *a: entry(TRAP), _wither_aura=lambda *a: None,
        _choice_edits=lambda *a: [("AscA > AscB", choice_a)],
        _affix_edits=lambda *a: [(1., "affix", "Ring 1: a > b", affix_a, 0.)],
        _anoint_edits=lambda *a: [], _coin_edits=lambda *a: [],
        _tree_edits=lambda *a: [(2., "tree", "3-2", tree_a, 0.), (1., "tree", "4-2", tree_b, 0.)],
        _support_edits=lambda *a, **k: [(1., "support", "Heft > Controlled Destruction", support_a, 0.)],
        _spare_skills=lambda *a: [],
        score_evaluation=lambda *a, **k: NS(overall=50., violations=[]),
    ).items():
        monkeypatch.setattr(tune_search, name, fake)

    tune_search.tune_entry(worker, gd, None, entry(TRAP).to_dict(), seed=1, boss_runs=1, map_runs=1, depth=0)
    assert calls.count("tree_fast") >= 3  # ascendancy choice + both tree swaps
    assert calls.count("skills_fast") >= 1  # support swap
    assert "spec" in calls  # initial baseline load + affix item edit


def test_two_stage_screening_rejects_weak_candidates_and_promotes_competitive_ones(gd, monkeypatch):  # noqa: F811
    base_spec = dict(classId=2, ascendancyId=1, nodes=[1], skills=[], items=[])
    weak_spec = dict(base_spec, nodes=[2])
    borderline_spec = dict(base_spec, nodes=[3])
    strong_spec = dict(base_spec, nodes=[4])
    tag_by_node = {1: "base", 2: "weak", 3: "borderline", 4: "strong"}
    score_by_tag = {
        "base": (50.0, 50.0),
        "weak": (50.0 - tune_search.ROUGH_MARGIN - 2.0, 50.0 - tune_search.ROUGH_MARGIN - 2.0),
        "borderline": (50.0 - tune_search.ROUGH_MARGIN + 0.5, 49.5),
        "strong": (53.0, 53.0),
    }

    sim_budgets: dict[str, list[tuple[int, int]]] = {k: [] for k in score_by_tag}
    reprice_budgets: list[tuple[int, int]] = []

    def eval_spec(spec):
        tag = tag_by_node[spec["nodes"][0]]
        return NS(ok=True, tag=tag, stats=BuildStats.from_dict({}))

    def make_fight(enc, before, after):
        tag = current_tag[0]
        def sim_fn(*, seed, boss_runs, map_runs):
            sim_budgets[tag].append((boss_runs, map_runs))
            rough = (boss_runs == tune_search.ROUGH_SCREEN_RUNS["boss_runs"]
                     and map_runs == tune_search.ROUGH_SCREEN_RUNS["map_runs"])
            return NS(combined_sim_score=score_by_tag[tag][0 if rough else 1], hc_stress=None)
        return NS(granted=NS(tag=tag), simulate=sim_fn)

    current_tag = ["base"]

    def fake_eval(spec):
        current_tag[0] = tag_by_node[spec["nodes"][0]]
        return eval_spec(spec)

    def fake_reprice(*a, **k):
        reprice_budgets.append((k["boss_runs"], k["map_runs"]))
        fit = 50.0 if len(reprice_budgets) == 1 else 54.0
        return dict(fitness=fit, hc_stress_passed=False), None

    b = NS(tier=NS(max_divines=150., is_ssf=False), gem=None, asc=NS(name="Titan"), spec=base_spec,
           encounter=None, report=None, mult=1., evaluation=NS(ok=True, stats=BuildStats.from_dict({})),
           sim=NS(to_dict=dict))
    for name, fake in dict(
        restore_priced_build=lambda *a: b, reprice_entry=fake_reprice,
        scored_evaluation=lambda ev, *a: (ev, 1.), shifted=make_fight,
        _entry_with=lambda *a: entry(TRAP), _wither_aura=lambda *a: None,
        _choice_edits=lambda *a: [("weak", weak_spec), ("borderline", borderline_spec), ("strong", strong_spec)],
        _affix_edits=lambda *a: [], _anoint_edits=lambda *a: [], _coin_edits=lambda *a: [],
        _tree_edits=lambda *a: [], _support_edits=lambda *a, **k: [], _spare_skills=lambda *a: [],
        score_evaluation=lambda ev, *a, **k: NS(overall=score_by_tag[ev.tag][1], violations=[]),
    ).items():
        monkeypatch.setattr(tune_search, name, fake)

    rough = (tune_search.ROUGH_SCREEN_RUNS["boss_runs"], tune_search.ROUGH_SCREEN_RUNS["map_runs"])
    full = (tune_search.SCREEN_RUNS["boss_runs"], tune_search.SCREEN_RUNS["map_runs"])
    best, meta = tune_search.tune_entry(
        NS(evaluate_spec=fake_eval), gd, None, entry(TRAP).to_dict(), seed=1, boss_runs=600, map_runs=420, depth=0,
    )
    # Weak candidate rejected at rough stage without running full 400/280 screen!
    assert sim_budgets["weak"] == [rough]
    # Borderline (within ROUGH_MARGIN) and strong candidates promoted to full 400/280 screen!
    assert sim_budgets["borderline"] == [rough, full]
    assert sim_budgets["strong"] == [rough, full]
    # Settle still prices winning build at full caller boss_runs/map_runs!
    assert meta["rounds"][0]["steps"] == ["strong"] and meta["rounds"][0]["status"] == "kept"
    assert reprice_budgets == [(600, 420), (600, 420)]
    assert best["fitness"] == 54.0
