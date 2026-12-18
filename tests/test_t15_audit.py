from pathlib import Path

import pytest

from poe2_engine.pob_runtime import BuildStats


@pytest.mark.parametrize("field", ["life", "energy_shield", "spirit_unreserved", "effective_dps"])
def test_round_trip_must_preserve_simulated_character(monkeypatch, field):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from audit_conquerors import check_trial_stats

    stats = BuildStats.from_dict({"life": 1700, "energyShield": 5500, "effectiveDPS": 70000})
    expected = vars(stats).copy()
    check_trial_stats("control", expected, stats)
    expected[field] += 5
    with pytest.raises(ValueError, match=field):
        check_trial_stats("drift", expected, stats)


def test_audit_prefers_verified_hardcore_stress_pass_over_faster_failure(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    from audit_t15 import priority

    def candidate(rate, verified=True, stress=True):
        return {
            "entry": {"verified": verified, "playstyle": "hardcore", "hc_stress_passed": stress,
                      "pinnacle_deathless_rate": 1.0},
            "sim": {"t15_map": {"deathless_rate": rate, "completion_rate": rate}},
        }

    assert priority(candidate(.95)) > priority(candidate(1.0, stress=False))
    assert priority(candidate(.95)) > priority(candidate(1.0, verified=False))
    assert priority(candidate(.95)) > priority(candidate(.90))
