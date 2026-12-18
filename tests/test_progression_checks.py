"""Verify funding, paced form clocks and native campaign checkpoints."""
from contextlib import closing
from copy import deepcopy
import json

import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.progression_checks import _anchor, _clock, evaluate_checkpoint
from poe2_engine.progression_skills import _skill_group


def test_fully_paid_input_transfers_only_differences_between_targets():
    # 75% already funded at 200 raw DPS. No further 75% factor on a
    # matching source/target or a target that takes 20% more damage.
    assert _anchor(150, 150) * 150 == 150
    assert _anchor(150, 150) * 180 == 180
    assert _anchor(0, 150) == 0
    assert _anchor(None, 0) == 1
    for bad in (-1, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            _anchor(bad, 1)
    with pytest.raises(ValueError):
        _anchor(100, 0)


def test_clocks_use_form_specific_speeds_and_exclude_outro():
    pace = dict(excluded_noncombat_s=13, mode_seconds={"outro": 3}, pools=[
        dict(target_life=200, input_dps=20, active_s=20, limited_s=10, effective_s=15),
        dict(target_life=300, input_dps=60, active_s=20, limited_s=0, effective_s=20),
    ])
    # 10 and 5 seconds of contact, 20 and 5 including downtime, 10 fixed.
    assert _clock(pace) == (15, 35)
    pace["pools"][0]["input_dps"] = 0
    assert _clock(pace) == (None, None)


def test_act_range_guard():
    with pytest.raises(ValueError, match="campaign act"):
        evaluate_checkpoint(None, None, {}, {}, act=7)


def test_native_benchmark_separates_pack_and_timed_release():
    gd = load_game_data(auto_extract=False)
    main = _skill_group(gd.find_gem("Perfect Strike"), 15, "Main Skill")
    clear = _skill_group(gd.find_gem("Earthquake"), 15, "Clear (Earthquake)")
    spec = dict(level=15, classId=6, ascendancyId=0, attributeChoices={}, nodes=[],
                mainSocketGroup=1, activeWeaponSet=1, config={},
                items=[dict(slot="Weapon 1", raw="Rarity: RARE\nTesting\nForge Maul\n"
                            "Implicits: 1\nCrushes Enemies on Hit\n+35 to all Attributes")],
                skills=[main, clear])
    before = deepcopy(spec)
    with closing(PoBWorker()) as worker:
        result = evaluate_checkpoint(worker, gd, spec, {"skill": "Perfect Strike"}, act=1)
    assert spec == before
    json.dumps(result, allow_nan=False)
    assert result["clearSkill"] == "Earthquake"
    assert result["clearScore"] > 0
    assert result["timedDps"] > result["bossDps"] > 0
    assert result["timedBossSeconds"] < result["bossSeconds"]
    assert result["bossSeconds"] >= result["contactSeconds"]
    assert 0 < result["fundedPct"] <= 100
    assert result["spentPerSecond"] <= result["manaPerSecond"]
    assert len(result["forms"]) == 2
    assert result["bossCheck"]["dps"] == result["bossDps"]
    assert result["bossCheck"]["worstRoll"] in {"max", "centre_max"}
