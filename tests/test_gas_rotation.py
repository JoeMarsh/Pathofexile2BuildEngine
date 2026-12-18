"""Ground contact requires a moving trail, timed cloud and separate damage part."""
from dataclasses import replace

import pytest

from poe2_engine.data_extractor import load_game_data, load_game_constants
from poe2_engine.gas_rotation import gas_parts, has_ignited_trail, paid_ground_stats
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness
from poe2_engine.trigger_rotation import apply_granted_rotation, copied_pack_stats


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


def test_gas_and_trail_discovery_use_types_and_stat_sets(gd):
    assert gas_parts(gd, gd.find_gem("Gas Arrow")) == (2, 3)
    assert gas_parts(gd, gd.find_gem("Poison Trap")) == (1, 2)
    assert gas_parts(gd, gd.find_gem("Ice Shot")) is None
    assert has_ignited_trail(gd, replace(gd.find_gem("Flamewalker"), name="Other trail"))
    assert not has_ignited_trail(gd, gd.find_gem("Flame Wall"))
    assert not has_ignited_trail(gd, gd.find_gem("Blazing Vortex"))


def fixtures():
    trail = GroupWitness(2, "", "Flamewalker", weapon_set=2, is_reservation=True)
    cloud = GroupWitness(1, "", "Gas Arrow", weapon_set=2, duration=4, area_radius=20)
    st = BuildStats.from_dict(dict(speed=2, manaCost=30, manaPerSecondCost=60, effectiveDPS=50,
                                   moveSpeedMod=4 / load_game_constants()["baseMoveSpeed"]))
    source = EvaluationResult(True, 90, "Shadow", "Infiltrator", "Gas Arrow", 100, 8, st,
                              active_weapon_set=2, group_witnesses=[trail])
    return source, replace(source, group_witnesses=[cloud]), replace(source, stats=replace(st, effective_dps=600))


def test_contact_charges_movement_and_replaces_base_damage(gd):
    source, cloud, blast = fixtures()
    st, note = paid_ground_stats(gd, gd.find_gem("Gas Arrow"), source, cloud, blast)
    assert st.speed == pytest.approx(1)
    assert st.effective_dps == pytest.approx(300)
    assert st.effective_mana_drain_per_sec() == pytest.approx(30)
    assert "0.50s" in note
    assert source.stats.effective_dps == 50 and blast.stats.effective_dps == 600


def test_native_rotation_can_replace_zero_cloud_but_never_a_paid_detonator(gd):
    source, cloud, blast = fixtures()
    source.stats.effective_dps = 0
    main = dict(name="Gas Arrow", statSet=2)
    spec = dict(skills=[dict(gems=[main]), dict(grantSlot="Boots")], config={})
    probes = []

    class Worker:
        def evaluate_spec(self, probe):
            part = probe["skills"][0]["gems"][0]["statSet"]
            probes.append(part)
            return {2: cloud, 3: blast}[part]

    args = (Worker(), gd, gd.find_gem("Gas Arrow"), spec, source)
    paid, note = apply_granted_rotation(*args, one_button=True)
    assert "Flamewalker" in note and paid.stats.effective_dps == pytest.approx(300)
    assert main["statSet"] == 2 and source.stats.effective_dps == 0
    spec["config"]["ascDetonatedByDetonator"] = True
    assert apply_granted_rotation(*args) == (source, "")
    spec["config"].clear()
    main["statSet"] = 3
    assert apply_granted_rotation(*args) == (source, "")
    assert probes == [2, 3]


def test_verifier_prices_ground_contact_before_scoring_a_zero_damage_cloud(gd):
    from poe2_engine.verifier import verify_build_spec
    source, cloud, blast = fixtures()
    cloud.stats.effective_dps = 0
    cloud.group_witnesses += source.group_witnesses
    spec = {"skills": [{"gems": [{"name": "Gas Arrow", "statSet": 2}]}]}

    class Worker:
        def evaluate_spec(self, probe):
            part = probe["skills"][0]["gems"][0]["statSet"]
            return blast if part == 3 else cloud

    report = verify_build_spec(Worker(), gd, spec, gd.find_gem("Gas Arrow"))
    assert report.detonation_part == 3
    assert report.detonation_cycle.effective_dps == pytest.approx(300)
    assert report.raw_pob_dps == 600
    assert "ascDetonatedByDetonator" not in report.witnessed_config
    assert spec["skills"][0]["gems"][0]["statSet"] == 2


@pytest.mark.parametrize("reason", ("no source", "wrong set", "no spirit", "no movement", "too late", "no radius"))
def test_no_free_ground_explosions(gd, reason):
    source, cloud, blast = fixtures()
    if reason == "no source":
        source.group_witnesses = []
    elif reason == "wrong set":
        source.group_witnesses[0].weapon_set = 1
    elif reason == "no spirit":
        blast.stats.spirit_unreserved = -1
    elif reason == "no movement":
        source.stats.move_speed_mod = 0
    elif reason == "too late":
        cloud.group_witnesses[0].duration = 0.4
    else:
        cloud.group_witnesses[0].area_radius = 0
    assert paid_ground_stats(gd, gd.find_gem("Gas Arrow"), source, cloud, blast) == (source.stats, "")


def test_copy_window_does_not_store_unused_hits_between_vortices():
    source, _, _ = fixtures()
    grant = GroupWitness(2, "", "Blazing Vortex", speed=0.1, duration=1, action_rate=2,
                         vortex_copies=7, vortex_max_hits=8, vortex_limit=1,
                         vortex_cooldown=0.5, vortex_copy_damage_multiplier=0.9)
    # 0.1 setups/s with 1s lifetime allow 0.2 intercepts/s at 2 shots/s.
    # 95% of the original action budget remains after setup.
    assert copied_pack_stats(source.stats, grant).effective_dps == pytest.approx(50 * (0.95 + 0.08))
