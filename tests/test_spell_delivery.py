from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from poe2_engine.pob_runtime import GroupWitness
from poe2_engine.spell_delivery import spell_screen


def test_host_selection_counts_activations_not_socket_positions(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import audit_discovery as audit
    monkeypatch.setattr(audit, "gem_roles", lambda: ({"Wrapper":{"meta"}, "Other":set(), "Spell":set()}, {"Link"}))
    wrapped = [(["Wrapper", "Link", "Other", "Spell"], [1])]
    result = audit.delivery(wrapped, "Spell")
    assert result["index"] == 3 and result["links"] == ["Link"]
    assert result["active"] == ["Wrapper", "Other", "Spell"]
    assert not audit.delivery(wrapped + [(["Spell"],[1])], "Spell")["host"]
    with pytest.raises(ValueError):
        audit.delivery([(["Other", "Spell"], [1])], "Spell")
    with pytest.raises(ValueError):
        audit.delivery([(["Wrapper", "Spell"], [])], "Spell")


def stats(**overrides):
    return NS(**(dict(mana=100, mana_unreserved=100, mana_regen=0, mana_cost=15, life_cost=0,
                      spirit_unreserved=0, skill_trigger_rate=.5, trigger_energy_per_second=5,
                      trigger_max_energy=10, trigger_source="Fuel_NO_SLOT_1_2_WS1") | overrides))


def groups():
    return [GroupWitness(1,"","Host",is_meta=True, mana_cost=15),
            GroupWitness(2,"","Fuel",speed=1, mana_cost=10, weapon_set=1)]


@pytest.mark.parametrize("bad",["", "Fuel_NO_SLOT_1_2_WS2", "Fuel_NO_SLOT_2_2_WS1",
                               "Other_NO_SLOT_1_2_WS1", "Host_NO_SLOT_1_1_WS1"])
def test_driver_must_match_native_group(bad):
    with pytest.raises(ValueError):
        spell_screen(stats(trigger_source=bad), groups(), hosted=True)


def test_native_rate_is_not_free_damage():
    for invalid in [dict(spirit_unreserved=-1),dict(trigger_max_energy=0),dict(trigger_energy_per_second=0)]:
        with pytest.raises(ValueError):
            spell_screen(stats(**invalid), groups(), hosted=True)
    full = spell_screen(stats(), groups(), hosted=True, seconds=4)
    assert (full["uses"],full["paid"],full["spent"]) == (4,2,70)
    sibling = spell_screen(stats(), groups(), hosted=True, siblings=[stats(mana_cost=25)], seconds=4)
    assert sibling["paid"] == 1 and sibling["failed"]["payload"] == 1
    phased = spell_screen(stats(), groups(), hosted=True, seconds=4, window=1, gap=2)
    assert phased["paid"] == 0 and phased["elapsed"] == 10


def test_repeat_payment_and_swap_setup():
    main = GroupWitness(1,"","Spell",speed=2, mana_cost=10, cast_repeats=4)
    curse = GroupWitness(2,"","Curse",speed=2, mana_cost=20, is_curse=True, duration=12, weapon_set=2)
    st = stats(skill_trigger_rate=0)
    alone = spell_screen(st, [main, curse], seconds=4)
    assert alone["paid"] == 2 and alone["spent"] == 20
    assert alone["above90_before"] == 1 and not alone["above90_after"]
    utility = spell_screen(st, [main, curse], seconds=4, utilities=True)
    assert utility["paid"] == 1 and utility["spent"] == 30
    assert spell_screen(st, [main, curse], seconds=2.6, utilities=True)["paid"] == 0


def test_reserving_mana_can_prevent_unpaid_trigger():
    st = stats(mana=60, mana_unreserved=60, mana_regen=10, mana_cost=30)
    skills = groups()
    skills[1].mana_cost = 20
    for reserve, expected in ((True, 2), (False, 1)):
        result = spell_screen(st,skills,hosted=True,seconds=8,reserve=reserve)
        assert result["paid"] == expected
