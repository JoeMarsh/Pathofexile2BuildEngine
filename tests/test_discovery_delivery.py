from copy import deepcopy
from types import SimpleNamespace as NS
import pytest
from pathlib import Path


@pytest.fixture(autouse=True)
def delivery_script(monkeypatch):
    global ps
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import discovery_delivery as ps
from poe2_engine.pob_runtime import GroupWitness


def spec():
    return dict(level=95,config=dict(conditionFullMana=True,conditionEnemyFrozen=True,questSpirit=30),
                skills=[dict(gems=[dict(name="Primary",statSet=2)]),dict(gems=[dict(name="Aura")])])


def test_control_isolated():
    original=spec()
    saved=deepcopy(original)
    clean=ps.control(original)
    assert original==saved
    assert clean["config"]==dict(enemyLevel=82,enemyIsBoss="Pinnacle",enemyDistance=10,
                                 multiplierRage=0,questSpirit=30)
    assert "statSet" not in clean["skills"][0]["gems"][0]


def test_driver_selection_is_independent_and_bounded():
    def gem(name,cast,element,*other):
        return NS(name=name,cast_time=cast,tags=["spell","projectile","repeatable",element,*other],
                  tier=3,from_item=False,is_spirit=False,cooldown=0,unlock_level=1)
    gd=NS(active_gems=[gem("Slow",1.3,"fire"),gem("Not repeatable",.2,"fire","payoff"),
                       gem("Aura",.1,"cold"),gem("Cold",1,"cold"),gem("Fast",.9,"fire")])
    assert [g.name for g in ps.drivers(gd,spec())]==["Fast","Cold"]
    assert ps.driver_trial(spec(),spec(),gd.active_gems[0]) is None


def result():
    return NS(ok=True,active_weapon_set=1,main_skill_name="Primary",stats=NS(
              spirit_unreserved=0,disabled_item_slots=[],req_str=0,req_dex=0,req_int=0,
              str_val=10,int_val=10,dex_val=10,trigger_source="Driver_NO_SLOT_1_2_WS1",
              skill_trigger_rate=.5,trigger_energy_per_second=10,trigger_max_energy=20,
              average_damage=500,mana_cost=10,life_cost=0,mana_regen=25,mana_unreserved=100,mana=100,
              effective_mana_drain_per_sec=lambda:5,mana_per_second_cost=5),
              group_witnesses=[GroupWitness(1,"","Host",is_meta=True),
                               GroupWitness(2,"","Driver",speed=1,mana_cost=10,weapon_set=1)])


def check(ev,driver="Driver"):
    trial=spec()
    trial["skills"][0]["gems"].insert(0,dict(name="Host"))
    return ps.evaluate(NS(evaluate_spec=lambda _:ev),trial,spec(),driver)


def test_driver_cost_and_progress():
    ev=result()
    row=check(ev)
    assert ps.funded(row)
    assert row["paced"]["paid"]==30
    assert row["paced"]["spent"]==900
    assert row["paced"]["payload_equivalent"]==250
    ev.stats.mana_regen=0
    slow=check(ev)
    assert slow["paced"]["paid"]==3
    assert slow["paced"]["spent"]==100


@pytest.mark.parametrize("bad",["driver","binding","spirit","requirements","energy","selection"])
def test_negative_controls(bad):
    ev=result()
    if bad=="driver":
        ev.stats.trigger_source="Driver_NO_SLOT_1_1_WS1"
    if bad=="binding":
        ev.active_weapon_set=2
    if bad=="spirit":
        ev.stats.spirit_unreserved=-1
    if bad=="requirements":
        ev.stats.req_str=99
    if bad=="energy":
        ev.stats.trigger_energy_per_second=0
    row=check(ev,"Substitute" if bad=="selection" else "Driver")
    assert row["issues"] and not ps.funded(row)



def test_diagnostics_cannot_replace_the_original_campaign(tmp_path):
    with pytest.raises(ValueError, match="separate"):
        ps.run(tmp_path, tmp_path / "blind")
