"""Cross the search and simulation boundary with identical seeds and budgets."""
from dataclasses import replace

import pytest

from poe2_engine.pob_runtime import BuildStats
from poe2_engine.rotation_optimizer import mana_sustainability_factor
from poe2_engine import trainer


def test_channel_pays_active_rate_even_with_no_upfront_cost():
    st = replace(BuildStats.from_dict({}), speed=4, mana_cost=0, mana_per_second_cost=180,
                 mana=600, mana_unreserved=600, mana_regen=80, life_per_second_cost=20,
                 skill_flags={"channel": True})
    assert st.effective_mana_drain_per_sec() == 180
    assert st.effective_life_drain_per_sec() == 20
    assert mana_sustainability_factor(0, 4, 1, False, st) == pytest.approx((0.5, 180))
    # Alternate manual attack costs must not borrow the main action's drain.
    assert mana_sustainability_factor(10, 4, 1, False, st) == pytest.approx((1, 40))
    assert mana_sustainability_factor(0, 4, 1, False, replace(st, blood_magic=True)) == (1, 0)


@pytest.mark.parametrize("displaced,legal,stress,other_rate,keep", [
    ([], True, True, 1, False),
    (["Body Armour"], True, True, 0.9, True),
    (["Gloves"], False, True, 1, False),
    (["Offhand"], True, False, 1, False),
    (["Boots"], True, True, 0.2, False),
])
def test_slot_comparison_does_not_force_either_configuration(
        monkeypatch, displaced, legal, stress, other_rate, keep):
    calls = []
    task = dict(audit_map_runs=100, seed=57, budget_name="endgame")

    def run(worker, gd, options, *, preserve_slots=False):
        assert options == task
        calls.append(preserve_slots)
        return dict(_displaced_slots=[] if preserve_slots else displaced,
                    entry=dict(verified=legal if preserve_slots else True, playstyle="hardcore",
                               hc_stress_passed=stress if preserve_slots else True,
                               pinnacle_deathless_rate=1, preserved=preserve_slots),
                    sim=dict(t15_map=dict(deathless_rate=other_rate if preserve_slots else 0.8,
                                          completion_rate=1)))

    monkeypatch.setattr(trainer, "_run_loadout", run)
    res = trainer._execute_episode_core(None, None, task)
    assert res["entry"]["preserved"] is keep
    assert calls == ([False, True] if displaced else [False])
    assert "_displaced_slots" not in res
    assert ("slot_comparison" in res) == bool(displaced)
