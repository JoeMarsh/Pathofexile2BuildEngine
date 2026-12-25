"""A spell in an Energy gem beside a main skill that is cast by hand (rules v3.36)."""
from contextlib import closing
from types import SimpleNamespace as NS

import pytest

from poe2_engine import energy_trigger as et
from poe2_engine.data_extractor import load_game_data
from poe2_engine.optimizer import HONEST_BOSS_CONFIG, infer_earned_config
from poe2_engine.pob_runtime import BuildStats, GroupWitness, PoBWorker
from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle
from poe2_engine.trigger_rotation import triggered_stats

COEA = "Cast on Elemental Ailment"


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def fed(**kw):
    return GroupWitness(**(dict(index=2, label=f"Trigger (Comet by {COEA})", gem_name=COEA, gems=[COEA, "Comet", "Cold Mastery"],
                                is_meta=True, average_damage=1000, trigger_rate=0.5, mana_cost=200,
                                trigger_source="Fireball_NO_SLOT_1_1_WS1") | kw))


def case(*witnesses, main="Fireball"):
    stats = BuildStats.from_dict({"effectiveDPS": 100, "speed": 2, "manaCost": 10})
    return NS(stats=stats, ok=True, active_weapon_set=1,
              group_witnesses=[GroupWitness(1, "", main, speed=2, action_rate=2), *witnesses])


def price(gd, ev, main="Fireball", **kw):
    return triggered_stats(gd, gd.find_gem(main), ev, lambda *_: ev, **kw)


def test_closed_rule_pays_nothing(gd, monkeypatch):
    monkeypatch.setattr("poe2_engine.official_credit.allowed", lambda rule, *a, **k: rule != et.RULE)
    ev = case(fed())
    assert price(gd, ev) == (ev.stats, "")


def test_open_rule_pays_the_hit_at_the_calculated_rate_and_its_mana(gd):
    paid, note = price(gd, case(fed()))
    assert paid.effective_dps == pytest.approx(100 + 1000 * 0.5) and "Comet" in note
    assert paid.mana_cost * paid.speed == pytest.approx(10 * 2 + 200 * 0.5)
    assert paid.pack_share == pytest.approx(100 / 600), "the Power of 20 is that of a boss"
    ev = case(fed())
    assert price(gd, ev, pack=True)[0].effective_dps == 100


@pytest.mark.parametrize("change", [
    dict(trigger_rate=0),  # Preview then shows the spell as if it were cast by hand
    dict(trigger_source=""),
    dict(trigger_source="Spark_NO_SLOT_3_1_WS1"),  # another skill that the main skill leaves no time for
    dict(included_in_full_dps=True),  # already in the damage
    dict(weapon_set=2),
    dict(gems=[COEA, "Cold Mastery"]),
    dict(gems=[COEA, "Comet", "Ice Nova"]),  # two spells need the Mana and the Energy of both
    dict(gems=[COEA, "Firestorm"]),  # many hits, none of them counted
    dict(gems=[COEA, "Snap"]),  # needs an Ailment to consume
])
def test_missing_prerequisites_pay_nothing(gd, change):
    ev = case(fed(**change))
    assert price(gd, ev) == (ev.stats, "")


def test_trigger_group_matches_without_label_prefix():
    spec = dict(
        mainSocketGroup=1,
        skills=[
            dict(label="", enabled=True, gems=[dict(name="Arc")]),
            dict(label="", enabled=True, gems=[dict(name=COEA), dict(name="Comet")]),
        ],
    )
    assert et.trigger_group(spec) is spec["skills"][1]
    # Negative control: main socket group itself is not a secondary trigger group
    main_meta = dict(mainSocketGroup=1, skills=[dict(label="", enabled=True, gems=[dict(name=COEA), dict(name="Comet")])])
    assert et.trigger_group(main_meta) is None


def test_only_a_skill_that_the_player_uses_gives_energy(gd):
    for name in ("Skeletal Storm Mage", "Artillery Ballista", COEA):
        if name in gd.gems_by_name:
            assert not et.can_drive(gd.gems_by_name[name])
    assert et.can_drive(gd.find_gem("Fireball"))


def test_payloads_are_spells_of_one_hit(gd):
    takes = lambda n: et.is_payload(gd, gd.gems_by_name[n])
    assert all(map(takes, ("Comet", "Ice Nova", "Fireball", "Arc")))
    assert not any(map(takes, ("Firestorm", "Snap", "Living Bomb", "Frost Wall", "Incinerate", "Ice Shot", "Cold Mastery")))


def test_the_smallest_sufficient_reservations_make_room(gd):
    cost = lambda n: gd.gems_by_name[n].spirit_cost
    names = ["Archmage", "Elemental Conflux", "Convalescence"]
    spec = dict(skills=[dict(gems=[dict(name="Fireball")]), *(dict(gems=[dict(name=n)]) for n in names)])
    assert et._free_spirit(gd, spec, 100, 100) == []
    assert et._free_spirit(gd, spec, 100 - cost("Convalescence"), 100) == [3]
    assert et._free_spirit(gd, spec, 100 - cost("Convalescence"), 100, locked={"Convalescence"}) != [3]
    assert et._free_spirit(gd, spec, 0, 1000) is None


def test_closed_rule_starts_no_search(gd, monkeypatch):
    monkeypatch.setattr("poe2_engine.official_credit.allowed", lambda rule, *a, **k: rule != et.RULE)
    spec = dict(skills=[dict(gems=[dict(name="Fireball")])], items=[], config={})
    assert list(et.trials(None, gd, NS(gem=gd.find_gem("Fireball")), spec)) == [], "the worker is never asked"
    ver = NS(valid=True, evaluation=NS(stats=BuildStats.from_dict({"critChance": 50.0})))
    assert et.try_fresh_trigger(None, gd, gd.find_gem("Fireball"), NS(character_level=95), spec, ver) is None


def test_try_fresh_trigger_accepts_verified_upgrade_and_skips_ineligible(gd, monkeypatch):
    spec = dict(mainSocketGroup=1, items=[], config={}, skills=[dict(gems=[dict(name="Arc")])])
    trial_spec = dict(mainSocketGroup=1, items=[], config={}, skills=[
        dict(gems=[dict(name="Arc")]),
        dict(label=f"Trigger (Comet by {COEA})", enabled=True, gems=[dict(name=COEA), dict(name="Comet")]),
    ])
    ver_ok = NS(valid=True, evaluation=NS(stats=BuildStats.from_dict({"critChance": 10.0})))
    # Ineligible driver (minion) -> None without calling worker
    if "Skeletal Storm Mage" in gd.gems_by_name:
        assert et.try_fresh_trigger(None, gd, gd.find_gem("Skeletal Storm Mage"), NS(character_level=95), spec, ver_ok) is None
    # Positive control: verified trigger upgrade beating base_val by >2% is accepted
    fake_worker = NS(evaluate_spec=lambda s: NS(ok=True, stats=BuildStats.from_dict({"effectiveDPS": 100.0}), group_witnesses=[]))
    vals = iter([100.0, 150.0])
    monkeypatch.setattr(et, "_value", lambda *a: next(vals))
    monkeypatch.setattr(et, "trials", lambda *a, **k: [("Comet by CoEA", trial_spec)])
    monkeypatch.setattr("poe2_engine.verifier.verify_build_spec",
                        lambda *a, **k: NS(valid=True, xml_roundtrip_ok=True, witnessed_config={"enemyLevel": 82}))
    out = et.try_fresh_trigger(fake_worker, gd, gd.find_gem("Arc"), NS(character_level=95), spec, ver_ok)
    assert out is not None and out[0]["skills"][1]["gems"][0]["name"] == COEA and out[1].valid


def test_meta_trigger_gets_no_unchecked_shocked_or_chilled(gd):
    coea_gem = gd.find_gem(COEA)
    zero_stats = BuildStats.from_dict({"effectiveDPS": 1000, "speed": 1.0, "shockChance": 0.0, "freezeBuildupAvg": 0.0})
    cfg = infer_earned_config({}, coea_gem, [], eval_stats=zero_stats, group_witnesses=[])
    assert not cfg.get("conditionEnemyShocked")
    assert not cfg.get("conditionEnemyChilled")


def test_saved_meta_trigger_pays_triggered_spell_mana_and_skips_manual_meta_penalty(gd):
    # Legacy CoEA main build with Trigger Activator (Spark): must pay BOTH Spark Mana AND Comet Mana per trigger
    coea_gem = gd.find_gem(COEA)
    base_d = dict(
        effectiveDPS=50000.0, speed=0.5, skillTriggerRate=1.0,
        manaCost=400.0, manaRegen=100.0, mana=500.0, manaUnreserved=500.0,
    )
    act = GroupWitness(2, "Trigger Activator (Spark)", "Spark", speed=2.0, action_rate=2.0, mana_cost=50.0)
    # Activator alone needs 100 Mana/s (fully sustainable with 100 regen); adding 1.0/s * 400 Mana Comet needs 500 Mana/s!
    st_free = BuildStats.from_dict({**base_d, "manaCost": 0.0})
    st_cost = BuildStats.from_dict(base_d)
    r_free = evaluate_paid_boss_cycle(coea_gem, [], st_free, [GroupWitness(1, COEA, COEA, is_meta=True), act], gd)
    r_cost = evaluate_paid_boss_cycle(coea_gem, [], st_cost, [GroupWitness(1, COEA, COEA, is_meta=True), act], gd)
    assert r_free.mana_throttle_mult > 0.95
    assert r_cost.mana_throttle_mult < 0.45

    # Unlabeled CoEA group beside Arc must NOT incur the 3% manual n_meta_wrappers cast-time penalty
    arc_gem = gd.find_gem("Arc")
    st_arc = BuildStats.from_dict({"effectiveDPS": 10000.0, "speed": 2.0, "manaCost": 10.0, "manaRegen": 100.0, "mana": 500.0})
    w_arc = GroupWitness(1, "Arc", "Arc", speed=2.0, action_rate=2.0)
    w_coea = GroupWitness(2, "", COEA, gems=[COEA, "Comet"], is_meta=True)
    r_arc = evaluate_paid_boss_cycle(arc_gem, [], st_arc, [w_arc, w_coea], gd)
    assert r_arc.utility_overhead_frac == 0.0


def test_tune_search_syncs_added_energy_host_into_spirit_gems(gd):
    from poe2_engine.tune_search import _entry_with
    from poe2_engine.trainer import ArchiveEntry

    entry = ArchiveEntry.from_dict(dict(
        archetype_key="Stormweaver::Arc", behavior_cell="boss_fast|map_mid|tank_mid",
        class_id=4, class_name="Sorceress", ascendancy_id=1, ascendancy_name="Stormweaver",
        main_skill="Arc", supports=[], spirit_gems=["Archmage", "Convalescence"],
        main_nodes=[], ascendancy_nodes=[], attribute_choices={},
        budget_tier="endgame", estimated_divines=10.0, pob_score=50.0,
        sim_combined=50.0, sim_bosser=50.0, sim_mapper=50.0, sim_tank=50.0,
        effective_dps=100000.0, total_ehp=20000.0, pinnacle_ttk=30.0,
        pinnacle_kill_rate=0.9, maps_per_hour=20.0, map_survival_rate=0.9, fitness=50.0,
    ))
    before = dict(mainSocketGroup=1, nodes=[], items=[], skills=[
        dict(gems=[dict(name="Arc")]),
        dict(gems=[dict(name="Archmage")]),
        dict(gems=[dict(name="Convalescence")]),
    ])
    after = dict(mainSocketGroup=1, nodes=[], items=[], skills=[
        dict(gems=[dict(name="Arc")]),
        dict(gems=[dict(name="Convalescence")]),
        dict(label=f"Trigger (Comet by {COEA})", gems=[dict(name=COEA), dict(name="Comet")]),
    ])
    updated = _entry_with(gd, entry, after, "Stormweaver", before=before)
    assert "Archmage" not in updated.spirit_gems
    assert COEA in updated.spirit_gems and "Convalescence" in updated.spirit_gems


def _group(gd, *names, **kw):
    entry = lambda g: dict(id=g.id, name=g.name, level=1 if g.is_support else 20, quality=0)
    return dict(label=names[0], enabled=True, includeInFullDPS=False, gems=[entry(gd.gems_by_name[n]) for n in names]) | kw


@pytest.fixture(scope="module")
def worker():
    with closing(PoBWorker()) as w:
        yield w


def _spec(gd, *groups):
    cls = next(c for c in gd.classes.values() if c.name == "Sorceress")
    items = [dict(slot="Weapon 1", raw="Rarity: RARE\nTest\nVolatile Wand\n--------\n200% increased Spell Damage\n300% increased chance to Shock")]
    return dict(classId=cls.id, level=95, nodes=[], items=items, skills=list(groups), mainSocketGroup=1,
                config=dict(HONEST_BOSS_CONFIG), includeGroupWitness=True)


def test_a_payload_without_a_source_deals_no_damage(gd, worker):
    host = _group(gd, COEA, "Comet", mainActiveSkill=2, includeInFullDPS=True)
    alone = worker.evaluate_spec(_spec(gd, host))
    assert alone.ok and alone.stats.average_damage > 0 and alone.stats.skill_trigger_rate == 0
    assert alone.stats.effective_dps == 0
    focused = worker.evaluate_spec(_spec(gd, host, _group(gd, "Arc", "Elemental Focus")))
    assert focused.stats.effective_dps == 0, "without an Ailment there is no Energy"
    direct = worker.evaluate_spec(_spec(gd, _group(gd, "Comet", includeInFullDPS=True)))
    assert direct.stats.effective_dps > 0


def test_the_witness_names_the_skill_that_gives_the_energy(gd, worker):
    spec = _spec(gd, _group(gd, "Arc", includeInFullDPS=True), _group(gd, COEA, "Comet", mainActiveSkill=2))
    ev = worker.evaluate_spec(spec)
    w = next(g for g in ev.group_witnesses if g.gem_name == COEA)
    assert w.trigger_rate > 0 and w.trigger_source.startswith("Arc_")
    paid, _ = et.paid_stats(gd, gd.find_gem("Arc"), ev, ev.stats)
    assert paid.effective_dps == pytest.approx(ev.stats.effective_dps + w.trigger_rate * w.average_damage)
    # Imported CoEA group left on default mainActiveSkill=1 still reports the socketed Comet witness!
    spec_imported = _spec(gd, _group(gd, "Arc", includeInFullDPS=True), _group(gd, COEA, "Comet", label="", mainActiveSkill=1))
    ev_imp = worker.evaluate_spec(spec_imported)
    w_imp = next(g for g in ev_imp.group_witnesses if g.gem_name == COEA)
    assert w_imp.trigger_rate > 0 and w_imp.average_damage > 0 and w_imp.mana_cost > 0
    # The Energy that one Comet needs, and that of a Shock on a Power of 20.
    spec["mainSocketGroup"] = 2
    st = worker.evaluate_spec(spec).stats
    assert st.trigger_max_energy == 240 and st.trigger_energy_per_second / 240 == pytest.approx(st.skill_trigger_rate, rel=0.2)
