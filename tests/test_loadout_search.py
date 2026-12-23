import copy
import json
import math
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from poe2_engine.combat_mechanics import freeze_interval
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine import loadout_catalog
from poe2_engine.loadout_catalog import _cached, _checksum, _valid, cache_key
from poe2_engine.loadout_search import (
    Context, Edit, UNMODELED, _active_edits, _cycle_costs, _links_ok, _pairs, _ranked, _read_groups,
    _requires_setup, _unique_edits, apply_edits, pack_buffs, safe_change, search_loadouts,
)
from poe2_engine.mark_search import SNIPER, THUNDER
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness, PoBWorker
from poe2_engine.pob_xml import decode_pob_code
from poe2_engine.rotation_optimizer import PaidBossRotationMetrics, evaluate_paid_boss_cycle


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


ctx = Context("Snipe", 1, "Bow", "hit_crit", "life_evasion", 25, False)


def test_route_cycle_costs_pay_both_actions_once_before_mana_throttle(gd):
    st = BuildStats.from_dict(dict(speed=2, manaCost=11, lifeCost=2))
    main = GroupWitness(1, "", "Shield Wall", speed=2)
    partner = GroupWitness(2, "", "Earthquake", speed=1, mana_cost=13, life_cost=1)
    on = SimpleNamespace(stats=st, group_witnesses=[main, partner])
    paid = PaidBossRotationMetrics(shatter_group_index=2, mana_throttle_mult=.5, utility_overhead_frac=.25)
    assert _cycle_costs(gd.find_gem(main.gem_name), on, paid, True) == dict(
        cycleRate=.5, cycleMana=24, cycleLife=3)


def test_freeze_cycle_charges_release_drain_and_excludes_primer_from_utility(gd):
    gem = gd.find_gem("Snipe")
    st = BuildStats.from_dict(dict(speed=2, consumesFreeze=True, manaPerSecondCost=12, mana=600,
                                   lifePerSecondCost=2, averageDamage=100, effectiveDPS=50))
    main = GroupWitness(1, "", gem.name, speed=2, channel_time=2, consumes_freeze=True)
    primer = GroupWitness(2, "", "Escape Shot", speed=1, mana_cost=13, life_cost=1,
                          mana_per_second_cost=13, average_damage=50, freeze_buildup_avg=60)
    on = SimpleNamespace(stats=st, group_witnesses=[main, primer])
    paid = evaluate_paid_boss_cycle(gem, [], st, on.group_witnesses, gd)
    # Two uses Freeze the boss once. In a long fight the threshold grows with every Freeze, so one takes 14 seconds.
    # During its 4 seconds the boss collects no buildup, so 2 seconds are left for one more plain release.
    every = freeze_interval(60)
    uses = math.ceil(every - 4 - 1e-9)
    assert 13 < every < 15 and paid.setup_uses == uses and paid.payoff_seconds == 2
    assert paid.utility_overhead_frac == 0
    # 13 Mana for each primer and two 2s releases. The change of skill takes no time.
    assert paid.plain_seconds == 2 and 0 < paid.plain_hit < paid.burst_payoff_hit
    cycle, mana = uses + 4, 13 * uses + 48
    assert paid.mana_throttle_mult == pytest.approx((600 / 60) * cycle / mana, abs=1e-4)
    assert _cycle_costs(gem, on, paid, False) == pytest.approx(
        dict(cycleRate=1 / cycle, cycleMana=mana, cycleLife=uses + 8))


def test_route_channels_charge_startup_and_drain_once(gd):
    st = BuildStats.from_dict(dict(speed=4, manaCost=2, lifeCost=1, manaPerSecondCost=12, mana=100))
    main = GroupWitness(1, "", "Cyclone", speed=4)
    on = SimpleNamespace(stats=st, group_witnesses=[main])
    paid = PaidBossRotationMetrics()
    assert _cycle_costs(gd.find_gem(main.gem_name), on, paid, True) == dict(
        cycleRate=1, cycleMana=14, cycleLife=1, holdSeconds=1)
    assert _cycle_costs(gd.find_gem(main.gem_name), on, paid, False) == dict(
        cycleRate=.25, cycleMana=50, cycleLife=1, holdSeconds=4)
    on.group_witnesses = [replace(main, gem_name="Flameblast", max_stages=8)]
    st.life_per_second_cost = st.life_cost * st.speed  # PoB display of an upfront cost
    assert _cycle_costs(gd.find_gem("Flameblast"), on, paid, True) == dict(
        cycleRate=.5, cycleMana=26, cycleLife=1)
    assert _cycle_costs(gd.find_gem("Perforate"), on, paid, True) == {}


def test_non_greedy_interactions_and_role_specific_winners():
    skill, support, item = Edit("skill", "Producer", group=2), Edit("support", "Payoff"), Edit("unique", "Enabler")
    pairs = list(_pairs([skill], [support], [item], 1))
    assert set(pairs) == {(item, skill), (item, support), (skill, support)}
    trials = {(): {"value": 100}, (skill,): {"value": 90}, (support,): {"value": 80},
              (item,): {"value": 105}, (skill, support): {"value": 124},
              (item, skill): {"value": 110}, (item, support): {"value": 99},
              (item, skill, support): {"value": 131}}
    assert _ranked(trials)[0] == (item, skill, support)
    mapping = {**trials, (support,): {"value": 145}, (item, support): {"value": 140}}
    assert _ranked(mapping)[0] == (support,)
    assert (item, support) not in _ranked(mapping)
    del trials[item, skill]
    assert _ranked(trials)[0] == (skill, support)
    assert not _ranked({(): {"value": 100}, (skill,): {"value": 100.3}})


def test_link_legality_and_immutable_socket_edits(gd):
    groups = [{"gems": [{"name": "Snipe", "level": 20}, {"name": "Chain III", "level": 1}]}]
    original = copy.deepcopy(groups)
    edits = (Edit("support", "Pierce III", "Chain III", position=1), Edit("skill", "Frost Bomb", group=1))
    updated = apply_edits(gd, groups, edits)
    assert _links_ok(gd, updated, edits)
    assert updated[1]["gems"][0]["level"] == 20
    assert groups == original
    updated[0]["gems"].append({"name": "Pierce II"})
    assert not _links_ok(gd, updated, edits)
    updated[0]["gems"].pop()
    updated[0]["gems"].append({"name": "Charged Mark"})
    assert not _links_ok(gd, updated, edits)


def test_budget_and_button_limits(gd):
    assert not _unique_edits(gd, None, replace(ctx, tier="ssf"), {}, set())
    assert not _unique_edits(gd, None, replace(ctx, allow_uniques=False), {}, set())
    assert replace(ctx, max_divines=3).budget == 3
    stats = BuildStats.from_dict({"spiritUnreserved": 0, "coldDPS": 10})
    groups = [{"gems": [{"name": "Snipe"}]}]
    edits = _active_edits(gd, replace(ctx, one_button=True), groups, {}, {"freeze"}, stats)
    assert all(gd.find_gem(e.name).spirit_cost > 0 for e in edits)


def test_no_free_flasks_or_random_high_rolls(gd):
    for name in ("Hourglass", "Elemental Conflux", "Ambrosia II", "Minion Pact II", "Concoct II",
                 "Atziri's Impatience", "Extraction"):
        assert UNMODELED.search(gd.find_gem(name).description)
    graph = SimpleNamespace(mechanics={
        "cycle": SimpleNamespace(produces={"shock"}, consumes={"shock"}),
        "starter": SimpleNamespace(produces={"shock"}),
    })
    skill = SimpleNamespace(name="cycle")
    assert _requires_setup(graph, skill, {"main"})
    assert not _requires_setup(graph, skill, {"main", "starter"})
    ball = replace(ctx, main="Ball Lightning", depth=8, weapon="Wand", one_button=True)
    stats = BuildStats.from_dict({"spiritUnreserved": 100, "lightningDPS": 10})
    groups = [{"gems": [{"name": ball.main}]}]
    candidates = _active_edits(gd, ball, groups, {}, {"shock", "ignite", "fire_scale"}, stats)
    assert "Siphon Elements" not in {e.name for e in candidates}


def test_restore_minion_attack_and_channel_stages(gd):
    root = ET.fromstring(f"""<PathOfBuilding><Skills><SkillSet>
      <Skill><Gem gemId="{gd.find_gem('Summon Spectre').id}" nameSpec="Spectre: Example"
            count="3" skillMinion="Example" skillMinionSkill="4">
        <MinionSkillIndexLookup><MinionSkillIndexMap skillIndex="4" statSetIndex="2"/>
        </MinionSkillIndexLookup></Gem></Skill>
      <Skill><Gem nameSpec="Flameblast" skillStageCount="10"/></Skill>
      </SkillSet></Skills></PathOfBuilding>""")
    groups = _read_groups(root, 2, gd, "Summon Spectre")
    g = groups[0]["gems"][0]
    assert (g["name"], g["skillMinionSkill"], g["skillMinionSkillStatSet"], g["count"]) == ("Summon Spectre", 4, 2, 3)
    assert groups[1]["gems"][0]["skillStageCount"] == 10


def test_reject_unsafe_and_unaffordable_loadouts():
    st = BuildStats.from_dict({})
    st.total_ehp, st.fire_res, st.spirit_unreserved = 1000, 76, 10
    for attr, new in (("spirit_unreserved", -1), ("disabled_item_slots", ["Helmet"]),
                      ("total_ehp", 949), ("fire_res", 74)):
        trial = copy.copy(st)
        setattr(trial, attr, new)
        assert not safe_change(st, trial, False)
    trial = copy.copy(st)
    trial.total_ehp = 960
    assert safe_change(st, trial, False)
    assert not safe_change(st, trial, True)
    trial.life_cost = 50
    assert not safe_change(st, trial, False)
    trial.life_regen = 100
    assert safe_change(st, trial, False)


def test_mapping_no_unearned_herald():
    ev = EvaluationResult.from_raw({"ok": True})
    ev.stats = BuildStats.from_dict({"speed": 1, "hitChance": 100, "critChance": 25, "skillFlags": {"attack": True}})
    ev.stats.lightning_dps = 100
    ev.stats.active_buffs = [THUNDER]
    ev.group_witnesses = [
        GroupWitness(1, "Main", "Snipe", average_damage=100),
        GroupWitness(2, "Mark", SNIPER, is_mark=True, gems=[SNIPER, "Charged Mark"]),
        GroupWitness(3, "Herald", THUNDER, is_herald=True, shock_chance=100, average_damage=100),
    ]
    assert pack_buffs(ev, ev, "", False) == pack_buffs(ev, ev, SNIPER, True) == []
    assert pack_buffs(ev, ev, SNIPER, False) == [THUNDER]
    ev.group_witnesses[0].shock_chance = 20
    assert pack_buffs(ev, ev, "", False) == [THUNDER]


def test_cache_pins_context_and_refuses_corrupt_or_inflated_winners(tmp_path):
    variant = {"pobCode": "source", "dps": 100}
    key = cache_key("rev", ctx, variant)
    assert key != cache_key("other", ctx, variant)
    assert key != cache_key("rev", replace(ctx, hardcore=True), variant)
    assert key != cache_key("rev", replace(ctx, depth=2), variant)
    assert key != cache_key("rev", ctx, dict(variant, dps=101))
    result = {"status": "tested", "attempted": 2, "mapping": {"status": "baseline unavailable"},
              "boss": {"status": "selected", "baseline": 100, "value": 111, "trials": 2,
                       "baseEhp": 1000, "ehp": 960, "baseMaxHits": [500]*3, "maxHits": [500]*3,
                       "changes": [{"without": 100}], "pobCode": "alternate"}}
    path = tmp_path / "test.json"
    rec = {"key": key, "checksum": _checksum(result), "result": result}
    path.write_text(json.dumps(rec))
    assert _cached(path, key, 100) == result
    assert not _cached(path, key, 100, hardcore=True)
    assert not _cached(path, key, 130)
    result["boss"]["value"] = 1e9
    path.write_text(json.dumps(rec))
    assert not _cached(path, key, 100)
    del result["boss"]["pobCode"]
    assert not _valid(result, 100)


def test_live_snipe_reopens_both_targets_without_replacing_guide(gd):
    path = Path("site/data/exports/assassin_snipe.json")
    if not path.exists():
        pytest.skip("local catalog unavailable")
    v = json.loads(path.read_bytes())["variants"]["softcore"]
    before = copy.deepcopy(v)
    worker = PoBWorker()
    try:
        result = search_loadouts(worker, gd, load_economy_snapshot(allow_network=False),
                                 replace(ctx, groups=len(v["skillGroups"]), divines=v["divines"]),
                                 v["pobCode"], v["dps"])
        assert v == before
        assert _valid(result, v["dps"]) and result["status"] == "tested"
        assert result["boss"]["baseline"] == pytest.approx(v["dps"], rel=.001)
        assert result["mapping"]["trials"] > 1
        assert result["mapping"]["metric"] == "mapsPerHour"
        assert len(result["mapping"]["alternatives"]) == result["mapping"]["trials"] - 1
        assert result["mapping"]["route"]["mappingDps"] > 0
        assert all(result["pool"][k] for k in ("skill", "support", "unique"))
        for mode in ("mapping", "boss"):
            pick = result[mode]
            if pick["status"] == "selected":
                assert pick["ehp"] + 1 >= pick["baseEhp"] * .95
                assert all(n + 1 >= b * .95 for b, n in zip(pick["baseMaxHits"], pick["maxHits"]))
                xml = decode_pob_code(pick["pobCode"])
                root = ET.fromstring(xml)
                assert worker.inspect_xml(xml)["ok"]
                assert root.find("./Skills/SkillSet/Skill/Gem").get("nameSpec") == "Snipe"
                assert (root.find(".//Input[@name='enemyIsBoss'][@string='None']") is not None) == (mode == "mapping")
                assert all(c["without"] < pick["value"] for c in pick["changes"])
    finally:
        worker.close()


def test_offline_export_requires_both_playstyles_and_keeps_codes_out_of_index(tmp_path, monkeypatch):
    monkeypatch.setattr(loadout_catalog, "search_revision", lambda *args: "test")
    keys = ("softcore", "hardcore", "balanced")
    row = dict(mainSkill="Snipe", weaponType="Bow", offenseProfile="hit_crit", defenseProfile="life_evasion",
               oneButton=False, variantsSummary={key: {} for key in keys})
    variant = dict(pobCode="guide", dps=100, skillGroups=[{}], divines=25.0)
    exp = {"variants": {key: copy.deepcopy(variant) for key in keys}}
    args = ({"id": row}, {"id": exp}, tmp_path, None, 1, False)
    directory = tmp_path / "loadout_search"
    with pytest.raises(RuntimeError, match="missing 2"):
        loadout_catalog.enrich_loadouts(*args)
    for hc, code in ((False, "SC-only"), (True, "HC-only")):
        key = cache_key("test", replace(ctx, divines=25.0, hardcore=hc), variant)
        result = {"status": "tested", "attempted": 2, "mapping": {"status": "baseline unavailable"},
                  "boss": {"status": "selected", "baseline": 100, "value": 111, "trials": 2,
                           "baseEhp": 1000, "ehp": 1000, "baseMaxHits": [500]*3, "maxHits": [500]*3,
                           "changes": [{"to": "Frost Bomb", "without": 100}], "pobCode": code}}
        path = directory / (key + ".json")
        path.write_text(json.dumps({"key": key, "checksum": _checksum(result), "result": result}))
    assert loadout_catalog.enrich_loadouts(*args) == 0
    for key in keys:
        v = exp["variants"][key]
        assert v["dps"] == 100 and v["pobCode"] == "guide"
        assert v["loadouts"]["boss"]["pobCode"] == ("HC-only" if key == "hardcore" else "SC-only")
    assert "pobCode" not in json.dumps(row)
    path.write_text("{")
    with pytest.raises(RuntimeError, match="missing 1"):
        loadout_catalog.enrich_loadouts(*args)


def test_a_changed_rule_or_price_makes_saved_pages_stale(tmp_path, monkeypatch):
    package = tmp_path / "engine"
    package.mkdir()
    for name in ("loadout_catalog.py", "charge_cycle.py", "verified_interactions.json"):
        (package / name).write_text("1", encoding="utf-8")
    monkeypatch.setattr(loadout_catalog, "__file__", str(package / "loadout_catalog.py"))
    econ = SimpleNamespace(unique_prices_divine={})
    seen = {loadout_catalog.search_revision(tmp_path, econ, guide=True)}
    for name in ("charge_cycle.py", "verified_interactions.json"):
        (package / name).write_text("2", encoding="utf-8")
        seen.add(loadout_catalog.search_revision(tmp_path, econ, guide=True))
    assert len(seen) == 3
