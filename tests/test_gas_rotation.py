"""Ground contact requires a moving trail, timed cloud and separate damage part."""
from dataclasses import replace

import pytest

from poe2_engine.data_extractor import load_game_data, load_game_constants
from poe2_engine.gas_rotation import gas_parts, has_ignited_trail, paid_ground_stats
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, GroupWitness
from poe2_engine.trigger_rotation import apply_granted_rotation, copied_pack_stats


@pytest.fixture(autouse=True)
def open_rules(request):
    """Both rules are unverified. The arithmetic behind them is tested as an experiment, the gate in tests of its own."""
    from poe2_engine.research_search import experiment
    if "unverified" in request.node.name:
        yield
        return
    with experiment({"ignited_ground_gas_explosion", "blazing_vortex_copies"}):
        yield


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


def vortex(**changes):
    return GroupWitness(3, "", "Blazing Vortex", **{**dict(
        weapon_set=2, speed=0.25, duration=15, action_rate=2, mana_cost=100, vortex_copies=7, vortex_max_hits=6,
        vortex_limit=8, vortex_cooldown=0.5, vortex_copy_damage_multiplier=0.9), **changes})


def copied(gd):
    source, cloud, blast = fixtures()
    blast = replace(blast, group_witnesses=[vortex()])
    return source, blast, (gd, gd.find_gem("Gas Arrow"), source, cloud, blast)


def test_copied_clouds_pay_nothing_while_the_rule_is_unverified(gd):
    from poe2_engine.official_credit import trace
    _, _, args = copied(gd)
    from poe2_engine.research_search import experiment
    with experiment({"ignited_ground_gas_explosion"}), trace() as rows:
        plain = paid_ground_stats(*args)
        assert plain[1] and paid_ground_stats(*args, copies=True) == plain
        args[4].group_witnesses[0] = vortex(weapon_set=1)
        assert paid_ground_stats(*args, pack=True) == plain
    closed = {r.rule_id for r in rows if not r.allowed and "experiment" not in r.reason}
    assert closed == {"blazing_vortex_copies"}


def test_ignited_ground_pays_no_explosion_while_the_rule_is_unverified(gd):
    from poe2_engine.official_credit import trace
    source, cloud, blast = fixtures()
    with trace() as rows:
        assert paid_ground_stats(gd, gd.find_gem("Gas Arrow"), source, cloud, blast) == (source.stats, "")
    assert [(r.rule_id, r.allowed) for r in rows] == [("ignited_ground_gas_explosion", False)]


def test_a_verified_trail_pays_only_its_supported_part_while_grenades_stay_unverified(gd, monkeypatch):
    """Films show the trail setting off Gas Arrow clouds. No film shows it for a grenade."""
    from poe2_engine import mechanic_primitives, official_credit
    rule = mechanic_primitives.load_verified_interactions().get("ignited_ground_gas_explosion")
    part = mechanic_primitives.RulePart
    opened = replace(rule, status="verified", credit_blockers=(), parts=(
        part("explosion", "eligibility", "supported"), part("grenade_explosion", "eligibility", "unresolved")))
    monkeypatch.setattr(official_credit, "status_of", lambda rule_id: (opened, opened.status))
    source, cloud, blast = fixtures()
    paid, note = paid_ground_stats(gd, gd.find_gem("Gas Arrow"), source, cloud, blast)
    assert paid.effective_dps == pytest.approx(300) and "Flamewalker" in note

    def renamed(ev):
        return replace(ev, main_skill_name="Gas Grenade", group_witnesses=[
            replace(w, gem_name="Gas Grenade") if w.gem_name == "Gas Arrow" else w for w in ev.group_witnesses])
    grenade = [renamed(ev) for ev in (source, cloud, blast)]
    with official_credit.trace() as rows:
        assert paid_ground_stats(gd, gd.find_gem("Gas Grenade"), *grenade) == (grenade[0].stats, "")
    assert [(r.component, r.allowed) for r in rows] == [("grenade_explosion", False)]


def test_copied_clouds_hit_one_enemy_again_and_pay_for_the_vortex(gd):
    from poe2_engine.research_search import experiment
    source, blast, args = copied(gd)
    plain = paid_ground_stats(*args)
    with experiment({"ignited_ground_gas_explosion", "blazing_vortex_copies"}):
        assert paid_ground_stats(*args) == plain  # a one-button build never asks
        # One explosion a second needs a vortex every six seconds, half a second each: 11/12 of the shots remain.
        # Each is swallowed and pays two copies at 90%. The cast costs 100 Mana.
        paid, note = paid_ground_stats(*args, copies=True)
        assert paid.effective_dps == pytest.approx(300 * 11 / 12 * 1.8)
        assert paid.effective_mana_drain_per_sec() == pytest.approx(30 + 100 / 6)
        assert "Blazing Vortex copies" in note
        # A vortex on the other weapon set pays the same. The change of weapons takes no time.
        blast.group_witnesses[0] = vortex(weapon_set=1)
        other, _ = paid_ground_stats(*args, copies=True)
        assert other.effective_dps == pytest.approx(300 * 11 / 12 * 1.8)
        # Its text names arrows, spears and bolts, not grenades.
        assert paid_ground_stats(gd, replace(args[1], tags={*args[1].tags, "grenade"}), *args[2:], copies=True) == plain
        # Without a trail no cloud explodes, so there is nothing to copy.
        source.group_witnesses.clear()
        assert paid_ground_stats(*args, copies=True) == (source.stats, "")


def test_copy_window_does_not_store_unused_hits_between_vortices():
    source, _, _ = fixtures()
    grant = GroupWitness(2, "", "Blazing Vortex", speed=0.1, duration=1, action_rate=2,
                         vortex_copies=7, vortex_max_hits=8, vortex_limit=1,
                         vortex_cooldown=0.5, vortex_copy_damage_multiplier=0.9)
    # 0.1 setups/s with 1s lifetime allow 0.2 intercepts/s at 2 shots/s.
    # 95% of the original action budget remains after setup.
    assert copied_pack_stats(source.stats, grant).effective_dps == pytest.approx(50 * (0.95 + 0.08))


def test_toxic_growth_gets_its_cloud_in_every_try_unless_the_rule_is_unverified(gd, monkeypatch):
    from poe2_engine import official_credit
    from poe2_engine.synergy import get_synergy_graph
    graph, main = get_synergy_graph(gd), gd.find_gem("Toxic Growth")
    pick = lambda **k: graph.resolve_combo_partner(main, **k)
    assert (pick().partner_skill, pick().mechanic, pick().include_partner_in_full_dps) == ("Gas Arrow", "pustule_growth", False)
    assert {p.partner_skill for p in graph.candidate_combo_partners(main, weapon_type="Bow", limit=6)} == {"Gas Arrow"}
    assert pick(one_button=True) is None
    monkeypatch.setattr(official_credit, "allowed", lambda *a, **k: False)
    assert pick() is None or pick().partner_skill != "Gas Arrow"
