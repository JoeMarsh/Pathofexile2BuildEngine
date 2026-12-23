"""A marked target does not establish a sustained charge budget."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.optimizer import infer_earned_config
from poe2_engine.pob_runtime import BuildStats
from poe2_engine.trainer import resolve_totem_limit
from poe2_engine.verifier import witness_earned_config


def _group(name, *, enabled=True, eternal=False):
    gems = [{"name": name}]
    if eternal:
        gems.append({"name": "Eternal Mark"})
    return {"gems": gems, "enabled": enabled}


@pytest.fixture(scope="module")
def gd():
    return load_game_data(auto_extract=False)


@pytest.mark.parametrize("resonance", [False, True])
@pytest.mark.parametrize("accuracy,crit,eternal", [(0, 100, False), (100, 0, False),
                                                    (100, 100, False), (100, 100, True)])
def test_mark_alone_never_proves_full_charges(gd, resonance, accuracy, crit, eternal):
    gem = gd.find_gem("Lightning Arrow")
    st = BuildStats.from_dict(dict(speed=2, averageDamage=1000, hitChance=accuracy, critChance=crit,
                                   skillFlags={"attack": True}))
    st = replace(st, resonance_keystone=resonance)
    groups = [_group("Sniper's Mark", eternal=eternal)]
    proposed = infer_earned_config({}, gem, [], groups, st)
    witnessed, _ = witness_earned_config({}, gem, [], groups, st, game_data=gd)
    for config in (proposed, witnessed):
        assert not config.get("useFrenzyCharges")
        assert not config.get("overrideFrenzyCharges")
        assert not config.get("usePowerCharges")


def test_mark_does_not_pay_for_conditional_totems(gd):
    skill = SimpleNamespace(tags=["conditional", "totem"], description="Requires Power Charges")
    stats = SimpleNamespace(active_totem_limit=3, crit_chance=100, resonance_keystone=True)

    def limit(*groups):
        return resolve_totem_limit(gd, skill, stats, [], [], list(groups))

    mark = _group("Sniper's Mark")
    assert limit() == limit(mark) == limit(_group("Sniper's Mark", enabled=False)) == 1
    assert limit(mark, _group("Siphoning Strike")) == 1



@pytest.fixture
def reservation_counts(monkeypatch):
    """The reservation itself, whatever the registry pays for it today."""
    monkeypatch.setattr("poe2_engine.totem_placement.allowed", lambda *a, **k: True)


def test_charge_reservation_controls(gd, reservation_counts):
    from poe2_engine.rotation_optimizer import charge_totem_capacity

    gem = gd.find_gem("Spell Totem")
    st = BuildStats.from_dict(dict(activeTotemLimit=4, spiritUnreserved=0,
                                  totemReservation=dict(name=gem.name, count=2, reserved=150)))
    assert charge_totem_capacity(gem, st) == 2
    assert charge_totem_capacity(gem, replace(st, spirit_unreserved=-1)) == 1
    assert charge_totem_capacity(gem, replace(st, spirit_unreserved=500)) == 4
    assert charge_totem_capacity(gem, replace(st, totem_reservation={})) == 0
    assert charge_totem_capacity(gd.find_gem("Ancestral Warrior Totem"), st) == 0
    assert charge_totem_capacity(gd.find_gem("Shockwave Totem"), st) is None
    for bad in [0, -1, float("nan"), float("inf")]:
        assert charge_totem_capacity(gem, replace(st, totem_reservation=dict(
            name=gem.name, count=2, reserved=bad))) == 0


@pytest.mark.parametrize("name,payload", [("Spell Totem", "Comet"), ("Ancestral Warrior Totem", "Sunder")])
def test_conditional_totem_reservation_preview(gd, reservation_counts, name, payload):
    from contextlib import closing
    import networkx as nx
    from poe2_engine.pob_runtime import PoBWorker
    from poe2_engine.trainer import BUDGET_TIERS
    from poe2_engine.verifier import verify_build_spec

    bond = next(k for k, n in gd.nodes.items() if n.get("name") == "Ancestral Bond")
    path = nx.shortest_path(gd.main_graph, gd.find_class(2).start_node_id, bond)
    with closing(PoBWorker()) as worker:
        for allocated, count, bonus, hits, valid in (
            (False, 1, 200, 1, False), (False, 3, 200, 3, False),
            (True, 1, 0, 1, True), (True, 2, 49, 2, False),
            (True, 2, 50, 2, True), (True, 1, 200, 3, False),
        ):
            weapon = ("Rarity: RARE\nEngine Weapon\nRuination Maul\nQuality: 20\nImplicits: 0\n"
                      f"220% increased Physical Damage\n+500 to all Attributes\n+{bonus} to Spirit")
            gems = [dict(name=n, id=gd.find_gem(n).id, level=20, quality=0, count=c)
                    for n, c in ((name, count), (payload, hits))]
            spec = dict(classId=2, level=95, nodes=path if allocated else path[:-1],
                        items=[dict(slot="Weapon 1", raw=weapon)], mainSocketGroup=1,
                        skills=[dict(gems=gems, includeInFullDPS=True, mainActiveSkill=2)],
                        config=dict(enemyIsBoss="Pinnacle", enemyLevel=82),
                        includeExports=True, includeGroupWitness=True)
            result = worker.evaluate_spec(spec)
            assert result.ok, result.error
            st = result.stats
            assert st.spirit_unreserved == 100 + bonus - (75 * count if allocated else 0)
            report = verify_build_spec(worker, gd, spec, gd.find_gem(name), tier=BUDGET_TIERS["endgame"],
                                       one_button=False, run_partner_ablation=False, inspect_roundtrip_xml=True)
            assert report.valid == valid, report.hard_violations
            assert ("missing_paid_totem_placement" in report.hard_violations) != valid
            assert (report.witnessed_effective_dps > 0) == valid
