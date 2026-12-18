"""Verify the native Rage values used by the rotation clock."""
from contextlib import closing

from poe2_engine.pob_runtime import PoBWorker


def _skill(name, support=None):
    gems = [{"name": name, "level": 20, "quality": 0}]
    if support:
        gems.append({"name": support, "level": 1})
    return {"gems": gems}


def test_native_rage_sources_are_local_to_eligible_hits_and_uses():
    skills = [_skill("Earthquake", "Rageforged II"), _skill("Sunder", "Rage III"), _skill("Fireball")]
    spec = dict(classId=2, ascendancyId=0, level=90, nodes=[], skills=skills,
                items=[{"slot": "Weapon 1", "raw": "Rarity: Normal\nWooden Club"}],
                includeGroupWitness=True, activeWeaponSet=1, mainSocketGroup=1)

    def probe(*lines, rage=30):
        config = {"customMods": "\n".join(("+500 to Spirit", *lines)), "multiplierRage": rage}
        ev = worker.evaluate_spec(dict(spec, config=config))
        assert ev.ok, ev.error
        return ev.stats, ev.group_witnesses

    with closing(PoBWorker()) as worker:
        st, groups = probe("Gain 1 Rage on Melee Hit", "Gain 1 Rage when your Hit Ignites a target",
                           "Gain 3 Rage when you kill an enemy", "-5 to Maximum Rage")
        assert st.current_rage == st.maximum_rage == 25
        assert (st.rage_loss_delay, st.rage_loss_rate, st.rage_hit_interval) == (4, 5, 0.5)
        assert (st.rage_on_hit, st.rage_on_ignite, st.rage_on_kill) == (1, 1, 3)
        assert [g.rage_on_hit for g in groups] == [1, 6, 0]
        assert [g.rage_cost for g in groups] == [10, 0, 0]
        assert [g.rage_skip_chance for g in groups] == [30, 0, 0]
        assert (groups[0].detonation_time, groups[0].detonation_limit) == (4, 4)

        st, groups = probe("Gain 1 Rage on Attack Hit", "No inherent loss of Rage", rage=0)
        assert st.rage_loss_rate == st.current_rage == 0
        assert [g.rage_on_hit for g in groups] == [1, 6, 0]
        assert st.rage_cost == 10  # Require payment even when the current snapshot has no Rage.
        assert st.rage_on_ignite == st.rage_on_kill == 0

        skills.append(_skill("Eternal Rage"))
        st, groups = probe("Gain 1 Rage on Hit", "Gain 1 Rage on Melee Hit while a Buried Blade is in your Presence")
        assert st.rage_regen == 5
        assert [g.rage_on_hit for g in groups[:3]] == [1, 6, 1]
