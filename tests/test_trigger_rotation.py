"""Event, weapon and resource controls for PoB-granted rotations."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import BuildStats, GroupWitness
from poe2_engine.trigger_rotation import copied_pack_stats, triggered_stats


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


@pytest.fixture(autouse=True)
def open_rules(request, monkeypatch):
    """The arithmetic of hazards is tested with open gates, whatever the registry says about their rules today."""
    if "hazard" in request.node.name or "zero_trigger" in request.node.name:
        monkeypatch.setattr("poe2_engine.official_credit.allowed", lambda *_, **__: True)
        monkeypatch.setattr("poe2_engine.official_credit.cautious_rate", lambda _: 1.0)


def test_unverified_partners_earn_nothing(gd, monkeypatch):
    asked = []
    monkeypatch.setattr("poe2_engine.official_credit.allowed", lambda rule, *_, **__: asked.append(rule))
    dart = GroupWitness(3, "", "Dart Traps")
    herald = GroupWitness(3, "", "Herald of Chayula", is_herald=True)
    for name, grant, rule in (("Shrapnel Trap", dart, "dart_traps_on_hazards"),
                              ("Cyclone", herald, "herald_of_chayula_decay_any_attack")):
        ev = case(GroupWitness(1, "", name, speed=2, action_rate=2, decay_on_hit=100, hit_chance=100), grant)

        def never(*_):
            raise AssertionError("nothing to measure")
        assert triggered_stats(gd, gd.find_gem(name), ev, never) == (ev.stats, "")
        assert asked.pop() == rule and not asked


def test_hazard_spectral_impales_need_their_own_rule(gd, monkeypatch):
    from poe2_engine.hazard_rotation import paid_hazards
    main = GroupWitness(1, "", "Shrapnel Trap", speed=2, action_rate=2, impale_applications_per_hit=1,
                        stored_impale_damage=50, impale_source_weight=1, impale_chance=1)
    dart = GroupWitness(3, "", "Dart Traps", trigger_rate=1.5, own_dps=40, hit_chance=100, average_damage=10,
                        spectral_hit_multiplier=0.75, spectral_area_multiplier=0.25, impale_extractions_per_hit=1)
    ev = case(main, dart)
    full, _ = paid_hazards(gd, main, dart, ev, lambda *_: ev, True)
    monkeypatch.setattr("poe2_engine.official_credit.allowed", lambda rule, *_, **__: rule == "dart_traps_on_hazards")
    bare, _ = paid_hazards(gd, main, dart, ev, lambda *_: ev, True)
    assert (full.effective_dps, bare.effective_dps) == (pytest.approx(100 + 40 + 1.5 * 50), 140)


def test_hazard_darts_and_extractions_are_paid_at_the_low_rate_of_their_rules(gd, monkeypatch):
    from poe2_engine.hazard_rotation import paid_hazards
    main = GroupWitness(1, "", "Shrapnel Trap", speed=2, action_rate=2, impale_applications_per_hit=1,
                        stored_impale_damage=50, impale_source_weight=1, impale_chance=1)
    dart = GroupWitness(3, "", "Dart Traps", trigger_rate=1.5, own_dps=40, hit_chance=100, average_damage=10,
                        spectral_hit_multiplier=0.75, spectral_area_multiplier=0.25, impale_extractions_per_hit=1)
    ev = case(main, dart)
    rates = {"several_traps_in_turn": 1.0, "dart_traps_on_hazards": 0.5, "spectral_impale_extraction": 0.2}
    monkeypatch.setattr("poe2_engine.official_credit.cautious_rate", rates.get)
    paid, note = paid_hazards(gd, main, dart, ev, lambda *_: ev, True)
    assert paid.effective_dps == pytest.approx(100 + 40 * 0.5 + 1.5 * 0.2 * 50) and "50% hit" in note


def case(*witnesses):
    stats = BuildStats.from_dict({"effectiveDPS": 100, "speed": 2, "manaCost": 10, "manaPerSecondCost": 20})
    return SimpleNamespace(stats=stats, ok=True, active_weapon_set=1, group_witnesses=witnesses)


def test_hazard_of_the_main_trap_pays_one_trigger_output(gd):
    main = GroupWitness(1, "", "Shrapnel Trap", speed=2, cooldown=1, action_rate=2)
    extra = GroupWitness(2, "", "Cluster Trap", speed=2, action_rate=2, impale_applications_per_hit=3,
                         average_damage=50, mana_cost=5)
    proc = GroupWitness(3, "", "Dart Traps", projectile_count=4)

    def evaluate(config, active):
        assert config == {"hazardTriggersPerSecond": 1}, "no Trap weapon, so the second trap is not thrown"
        return case(replace(proc, trigger_rate=0.75, own_dps=40))

    ev = case(main, extra, proc)
    st, note = triggered_stats(gd, gd.find_gem(main.gem_name), ev, evaluate)
    assert "0.750/s" in note and "Cluster" not in note
    assert st.effective_dps == 140
    assert st.effective_mana_drain_per_sec() == 20
    assert ev.stats.effective_dps == 100
    # The same two subskills cannot be counted a second time.
    for bad in (replace(proc, included_in_full_dps=True), replace(proc, weapon_set=2)):
        ev = case(main, extra, bad)
        assert triggered_stats(gd, gd.find_gem(main.gem_name), ev, None) == (ev.stats, "")


def test_zero_trigger_duplicate_and_no_spare_action(gd):
    main = GroupWitness(1, "", "Freezing Trap", speed=1, action_rate=1)
    proc = GroupWitness(2, "", "Dart Traps", speed=1)
    extra = GroupWitness(3, "", "Cluster Trap", speed=1, action_rate=3, impale_applications_per_hit=3,
                         average_damage=1000)
    ev = case(main, proc, extra)
    positive = replace(proc, trigger_rate=1, own_dps=40)
    for result in (case(proc), case(positive, positive), case(replace(positive, trigger_rate=2))):
        def evaluate(config, active):
            assert config["hazardTriggersPerSecond"] == 1
            return result
        assert triggered_stats(gd, gd.find_gem(main.gem_name), ev, evaluate) == (ev.stats, "")


def test_decay_requires_payment_and_hit_chance(gd):
    main = GroupWitness(1, "", "Blade Vortex", speed=10, hit_chance=50, decay_on_hit=100,
                        average_damage=40, blade_hits=8, blade_hit_rate=2)
    grant = GroupWitness(2, "", "Herald of Chayula", is_herald=True)
    ev = case(main, grant)

    def evaluate(config, active):
        if active:
            assert active == grant.gem_name
            return case(replace(grant, speed=2))
        # Two hits a second, half of them land. A pack gets one second of them, a lone boss 15 less one of immunity.
        assert config == {"decayConsumed": 100 if pack else 1400}
        return case(replace(grant, average_damage=400 if pack else 5600, own_dps=800))

    pack = True
    st, note = triggered_stats(gd, gd.find_gem(main.gem_name), ev, evaluate, pack=True)
    assert "1.50s" in note
    assert st.effective_dps == 320
    pack = False
    st, note = triggered_stats(gd, gd.find_gem(main.gem_name), ev, evaluate)
    assert "15.50s" in note
    assert st.effective_dps == pytest.approx((5600 + 15 * 80) / 15.5)
    assert triggered_stats(gd, gd.find_gem(main.gem_name), ev, None, one_button=True) == (ev.stats, "")
    ev.stats.spirit_unreserved = -1
    assert triggered_stats(gd, gd.find_gem(main.gem_name), ev, None) == (ev.stats, "")


def test_vortex_replaces_shot_and_pays_for_one_setup(gd):
    main = GroupWitness(1, "", "Gas Arrow", speed=2)
    grant = GroupWitness(2, "", "Blazing Vortex", vortex_copies=7, vortex_max_hits=3, vortex_limit=8,
                         vortex_cooldown=0.5, vortex_copy_damage_multiplier=0.9,
                         speed=0.2, duration=10, action_rate=2, mana_cost=50)
    ev = case(main, grant)
    assert triggered_stats(gd, gd.find_gem(main.gem_name), ev, None) == (ev.stats, "")
    assert triggered_stats(gd, gd.find_gem(main.gem_name), ev, None, pack=True) == (ev.stats, ""), "the rule is unverified"
    from poe2_engine.research_search import experiment
    with experiment({"blazing_vortex_copies"}):
        st, _ = triggered_stats(gd, gd.find_gem(main.gem_name), ev, None, pack=True)
    assert st.effective_dps == pytest.approx(107)
    assert st.effective_mana_drain_per_sec() == 25
    assert copied_pack_stats(ev.stats, replace(grant, vortex_copies=1)) is ev.stats
    assert copied_pack_stats(ev.stats, replace(grant, duration=0)) is ev.stats


def test_zero_cost_hazard_pays_the_full_cost_of_manual_setup(gd):
    main = GroupWitness(1, "", "Shrapnel Trap", speed=0.4, action_rate=2)
    extra = GroupWitness(2, "", "Cluster Trap", speed=0.5, cooldown=2, stored_uses=2, action_rate=2,
                         impale_applications_per_hit=3, average_damage=50, mana_cost=80)
    proc = GroupWitness(3, "", "Dart Traps")
    ev = case(main, extra, proc)
    ev.stats = replace(ev.stats, speed=0.4, mana_cost=0, mana_per_second_cost=0, mana_regen=100,
                       equipped_weapon1_type="Trap")
    st, _ = triggered_stats(gd, gd.find_gem(main.gem_name), ev,
                            lambda *_: case(replace(proc, trigger_rate=0.9, own_dps=40)))
    assert st.effective_mana_drain_per_sec() == pytest.approx(0.5 * 80)
