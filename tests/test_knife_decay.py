"""The Decay of a volley of knives: nothing while its rule is closed, a cautious share and one explosion when open."""

from types import SimpleNamespace

import pytest

from poe2_engine import official_credit
from poe2_engine.blade_rotation import CONSUMED_IMMUNITY_SECONDS, DECAY_BUILD_SECONDS, decay_rotation, searched_payoff
from poe2_engine.combat_mechanics import training_verified
from poe2_engine.data_extractor import load_game_data
from poe2_engine.granted_synergies import (DECAY_VOLLEYS, _role, append_granted_groups, discovery_blueprints,
                                           feeds_decay_by_volley, proven_notable)
from poe2_engine.pob_runtime import BuildStats, GroupWitness, PoBWorker
from poe2_engine.rotation_optimizer import overlap_gain, shotgun_overlap_factor
from poe2_engine.trigger_rotation import triggered_stats

RULE = "herald_of_chayula_decay_any_attack"
ACOLYTE = "Acolyte of Chayula"


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


@pytest.fixture
def gate(monkeypatch):
    """The knives' rule as the test wants it, whatever the registry says today. Every other rule keeps its own answer."""
    real = official_credit.allowed

    def put(is_open):
        monkeypatch.setattr(official_credit, "allowed",
                            lambda rule, part, **k: is_open and part == "decay" if rule == RULE else real(rule, part, **k))
    return put


@pytest.fixture
def opened(gate):
    gate(True)


def knives(gd, **more):
    stats = BuildStats.from_dict({"effectiveDPS": 200, "speed": 2, "manaCost": 10, "igniteDPS": 0})
    stats.projectile_count, stats.can_shotgun, stats.spread_std_dev = 15, True, 17.32
    main = GroupWitness(1, "", "Ethereal Knives", speed=2, hit_chance=100, decay_on_hit=30, average_damage=100,
                        projectile_count=15, can_shotgun=True, spread_std_dev=17.32, **more)
    grant = GroupWitness(2, "", "Herald of Chayula")
    return SimpleNamespace(stats=stats, ok=True, active_weapon_set=1, group_witnesses=[main, grant]), main, grant


def probes(ev, grant, asked):
    def probe(config, active, **_):
        if not active:
            asked.append(config["decayConsumed"])
        from dataclasses import replace
        group = replace(grant, speed=1, average_damage=0 if active else 10 * asked[-1], ignite_dps=0 if active else 900,
                        ignite_chance=100, ignite_duration=4)
        return SimpleNamespace(stats=ev.stats, ok=True, active_weapon_set=1, group_witnesses=[group])
    return probe


def test_closed_rule_leaves_search_groups_and_price_alone(gd, gate):
    gate(False)
    gem, herald = gd.gems_by_name["Ethereal Knives"], gd.gems_by_name["Herald of Chayula"]
    assert not _role(gem, herald) and not discovery_blueprints(gd, ACOLYTE, gem)
    node = next(n for n in gd.ascendancy_graphs[ACOLYTE] if gd.nodes[n].get("name") == "Herald of the Dreamer")
    skills = []
    append_granted_groups(gd, gem, SimpleNamespace(items=[], searched_payoff=None), [node], 95, 20, 20, False, skills)
    assert not skills
    ev, _, _ = knives(gd)

    def never(*_, **__):
        raise AssertionError("nothing to measure")
    assert triggered_stats(gd, gem, ev, never) == (ev.stats, "")
    assert searched_payoff(SimpleNamespace(evaluate_spec=never), gd, gem, {}) is None


def test_open_rule_reaches_only_counted_volleys(gd, opened):
    herald = gd.gems_by_name["Herald of Chayula"]
    assert set(DECAY_VOLLEYS) == {"Ethereal Knives"}
    assert _role(gd.gems_by_name["Ethereal Knives"], herald) == "decay"
    assert not _role(gd.gems_by_name["Whirling Blades"], herald), "its hits on a boss are not counted yet"
    # The search may take the herald or leave it. Blade Vortex, which has little without it, always takes it.
    seeds = discovery_blueprints(gd, ACOLYTE, gd.gems_by_name["Ethereal Knives"])
    assert [s["required_ascendancy_notable"] for s in seeds] == ["Herald of the Dreamer"]
    assert not proven_notable(gd, ACOLYTE, gd.gems_by_name["Ethereal Knives"])
    assert proven_notable(gd, ACOLYTE, gd.gems_by_name["Blade Vortex"]) == "Herald of the Dreamer"


def test_the_cautious_share_of_a_volley_adds_decay_and_the_explosion_is_paid_once(gd, opened):
    ev, main, grant = knives(gd)
    gem = gd.gems_by_name["Ethereal Knives"]
    for pack, target in ((False, "pinnacle"), (True, "pack")):
        asked = []
        paid, note = triggered_stats(gd, gem, ev, probes(ev, grant, asked), pack=pack)
        hits = shotgun_overlap_factor(15, True, False, 17.32, target, gem)
        fed = 0.25 * 15  # at least 7, 16 and 20 hits were seen on film
        assert fed < hits < 12
        build = 1 if pack else DECAY_BUILD_SECONDS
        immune = 0 if pack else CONSUMED_IMMUNITY_SECONDS
        assert asked[-1] == pytest.approx(30 * 2 * fed * (build - immune))
        cycle = build + 1
        total = (100 * 2 * build * hits + 10 * asked[-1]) / cycle + 900 * min(1, 4 / cycle)
        # The simulator multiplies the result by the overlap. That must give the whole cycle and not six explosions.
        assert paid.effective_dps * overlap_gain(paid, hits) == pytest.approx(total)
        assert paid.effective_mana_drain_per_sec() == pytest.approx(10 * 2 * build / cycle)
        assert "hits/volley" in note


def test_a_weak_explosion_changes_nothing(gd, opened):
    ev, main, grant = knives(gd)

    def dud(config, active, **_):
        from dataclasses import replace
        return SimpleNamespace(stats=ev.stats, ok=True, active_weapon_set=1,
                               group_witnesses=[replace(grant, speed=1, average_damage=1)])
    assert decay_rotation(gd, ev, main, grant, dud, False, ()) == (ev.stats, "")


def test_live_verified_rule_pays_ethereal_knives_only_and_blocks_other_attacks(gd):
    """Default-open positive control plus scope guard: Ethereal Knives is verified at 0.25 volley share,
    while Whirling Blades and uncounted sustained attacks (Ice Shards, Cyclone) stay unpaid."""
    herald = gd.gems_by_name["Herald of Chayula"]
    ek = gd.gems_by_name["Ethereal Knives"]
    assert official_credit.allowed(RULE, "decay")
    assert training_verified(RULE)
    assert feeds_decay_by_volley(ek)
    assert _role(ek, herald) == "decay"
    assert not _role(gd.gems_by_name["Whirling Blades"], herald)

    def never(*_, **__):
        raise AssertionError("uncounted attacks must not probe or earn Decay explosions")

    for name in ("Ice Shards", "Cyclone"):
        gem = gd.find_gem(name)
        stats = BuildStats.from_dict({"effectiveDPS": 200, "speed": 2, "manaCost": 10})
        main = GroupWitness(1, "", name, speed=2, hit_chance=100, decay_on_hit=108, average_damage=100)
        grant = GroupWitness(2, "", "Herald of Chayula")
        ev = SimpleNamespace(stats=stats, ok=True, active_weapon_set=1, group_witnesses=[main, grant])
        assert triggered_stats(gd, gem, ev, never) == (ev.stats, ""), name


def test_stealth_ethereal_knives_inflicts_no_decay_and_earns_no_lift(gd):
    """Negative control: Stealth Ethereal Knives (statSet=2, fakeHit) inflicts 0 Decay and gets 0 rotation lift."""
    dagger_base = next(b["name"] for b in gd.bases if "dagger" in str(b.get("type", "")).lower())
    asc_nodes = [int(n) for n in gd.ascendancy_graphs[ACOLYTE]]
    dagger = f"Rarity: RARE\nTest Dagger\n{dagger_base}\n--------\nImplicits: 0\nAdds 20 to 40 Physical Damage\n"

    worker = PoBWorker()
    try:
        def evaluate(stat_set):
            ev = worker.evaluate_spec(dict(
                className="Monk", ascendancyName=ACOLYTE, level=90, nodes=asc_nodes,
                items=[dict(slot="Weapon 1", raw=dagger)], mainSocketGroup=1, includeGroupWitness=True,
                config=dict(enemyIsBoss="Pinnacle", enemyLevel=82, customMods="+200 to Spirit"),
                skills=[dict(enabled=True, includeInFullDPS=True, statSet=stat_set,
                             gems=[dict(name="Ethereal Knives", level=20, quality=0, statSet=stat_set)])],
            ))
            assert ev.ok, ev.error
            return ev

        standard, stealth = evaluate(1), evaluate(2)
        std_main = next(w for w in standard.group_witnesses if w.index == 1)
        stl_main = next(w for w in stealth.group_witnesses if w.index == 1)
        assert std_main.decay_on_hit > 0 and std_main.average_damage > 0
        assert stl_main.decay_on_hit == 0 and stl_main.average_damage == 0

        def never(*_, **__):
            raise AssertionError("Stealth Ethereal Knives must not trigger a Decay payoff probe")

        stealth_with_herald = SimpleNamespace(
            stats=stealth.stats, ok=True, active_weapon_set=1,
            group_witnesses=[stl_main, GroupWitness(2, "", "Herald of Chayula")],
        )
        assert triggered_stats(gd, gd.gems_by_name["Ethereal Knives"], stealth_with_herald, never) == (stealth.stats, "")
    finally:
        worker.close()
