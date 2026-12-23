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
    # Half a second for the curse and two for the spell. The change of weapon set takes no time.
    assert spell_screen(st, [main, curse], seconds=2.6, utilities=True)["paid"] == 1
    assert spell_screen(st, [main, curse], seconds=2.4, utilities=True)["paid"] == 0


def test_reserving_mana_can_prevent_unpaid_trigger():
    st = stats(mana=60, mana_unreserved=60, mana_regen=10, mana_cost=30)
    skills = groups()
    skills[1].mana_cost = 20
    for reserve, expected in ((True, 2), (False, 1)):
        result = spell_screen(st,skills,hosted=True,seconds=8,reserve=reserve)
        assert result["paid"] == expected

def test_no_free_secondary_triggers_or_continuous_drains():
    for kwargs in ({"life_cost": 2}, {"mana_per_second_cost": 6}, {"life_per_second_cost": 4}):
        side = GroupWitness(3, "", "Other", trigger_rate=1, **kwargs)
        with pytest.raises(ValueError, match="payment required"):
            spell_screen(stats(), [*groups(), side], hosted=True, utilities=True)


def test_trigger_retry_uses_only_original_supports_in_socket_order():
    from poe2_engine.delivery_discovery import _repair_links, _links
    def layout(names):
        return {"skills": [{"gems": [{"name": n} for n in names]}]}
    base = layout(["Spell", "First", "Manual", "Third", "Fourth", "Last"])
    trial = layout(["Wrapper", "Spell", "First", "Manual", "Third", "Fourth"])
    removed = _repair_links(trial, base, ["Wrapper", "First", "Third", "Fourth"])
    assert removed == ["Manual"]
    assert _links(trial) == ["Wrapper", "Spell", "First", "Third", "Fourth", "Last"]
    assert _links(base)[2] == "Manual"


def test_application_witness_is_distinct_from_socket_inventory():
    from poe2_engine.delivery_discovery import _check
    from poe2_engine.pob_runtime import EvaluationResult
    spec = {"skills": [{"gems": [{"name": "Wrapper"}, {"name": "Spell"}]}]}
    ev = EvaluationResult.from_raw(dict(ok=True, mainSkillName="Spell", appliedSupports=["Other"]))
    ev.group_witnesses = [GroupWitness(1, "", "Wrapper", gems=["Wrapper", "Spell"], is_meta=True)]
    with pytest.raises(ValueError, match="host_not_applied"):
        _check(ev, spec, "Spell")
    ev.applied_supports = ["Wrapper"]
    _check(ev, spec, "Spell")
    ev.group_witnesses[0].gems.pop()
    with pytest.raises(ValueError, match="group_mismatch"):
        _check(ev, spec, "Spell")


def test_blind_delivery_never_selects_expected_procs(monkeypatch):
    from copy import deepcopy
    from poe2_engine import delivery_discovery as search
    from poe2_engine.pob_runtime import BuildStats

    spec = dict(config={"conditionEnemyFrozen": True}, skills=[
        dict(gems=[dict(name="Spell"), dict(name="Link")]),
        dict(gems=[dict(name="Fuel")])])
    original = deepcopy(spec)
    spell = NS(name="Spell", tags=["spell"])
    host = NS(name="Wrapper", description="Gains energy on events")
    gd = NS(active_gems=[], support_gems_by_name={"Link": NS(is_lineage=False)}, find_gem=lambda name: host,
            gem_has_skill_type=lambda gem, key: key == "Triggerable")

    def hosts(gd, base):
        result = deepcopy(base)
        result["skills"][0]["gems"].insert(0, dict(name="Wrapper"))
        yield result

    class Worker:
        def evaluate_spec(self, trial):
            assert "conditionEnemyFrozen" not in trial["config"]
            hosted = search.names(trial)[0] == "Wrapper"
            st = BuildStats.from_dict({})
            for k, v in vars(stats(mana_regen=100, skill_trigger_rate=.5 if hosted else 0)).items():
                setattr(st, k, v)
            witnesses = groups()
            witnesses[0].gems = search._links(trial)
            witnesses[0].speed = 1
            witnesses[0].is_meta = hosted
            witnesses[1].gems = ["Fuel"]
            return NS(ok=True, main_skill_name="Spell", active_weapon_set=1, group_witnesses=witnesses,
                      applied_supports=["Wrapper", "Link"] if hosted else ["Link"], stats=st, pob_xml="xml")

        def evaluate_xml(self, xml):
            return self.evaluate_spec(next(hosts(gd, spec | {"config": {}})))

    monkeypatch.setattr(search, "energy_hosts", hosts)
    result = search.explore_delivery(Worker(), gd, spec, spell, None, 2, 3)
    direct, alternate = result["trials"]
    assert direct["status"] == "direct_control"
    assert alternate["status"] == "expected_energy_only" and alternate["reimport"]
    assert alternate["paced"]["paid"] == 30 and alternate["phased"]["elapsed"] == 90
    assert result["decision"].startswith("retain_direct") and spec == original
    over = search.explore_delivery(Worker(), gd, spec, spell, None, 2, 1)
    assert over["trials"][1]["status"] == "over_budget"


def test_pacing_budgets_for_automatic_skills_due_on_the_same_driver_use():
    side = GroupWitness(3, "", "Other", trigger_rate=.5, mana_cost=25)
    st = stats(mana=60, mana_unreserved=60, mana_regen=10, mana_cost=20)
    skills = [*groups(), side]
    unpaid = spell_screen(st, skills, hosted=True, utilities=True, seconds=10)
    paced = spell_screen(st, skills, hosted=True, utilities=True, reserve=True, seconds=10)
    assert unpaid["failed"]["Other"] > 0
    assert not paced["failed"] and paced["counts"]["Other"] == paced["paid"] > 0
    side.mana_cost = 100
    blocked = spell_screen(st, skills, hosted=True, utilities=True, reserve=True, seconds=10)
    assert blocked["failed"] and not blocked["paid"]
