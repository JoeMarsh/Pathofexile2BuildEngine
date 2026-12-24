"""Bonuses that a hit ends, and stacks that nobody earned."""
from contextlib import closing
from dataclasses import replace

import pytest

from poe2_engine.pob_runtime import BuildStats, PoBWorker
from poe2_engine.sim import _HitRecently

HYRRI = ("Rarity: UNIQUE\nHyrri's Ire\nAdorned Coat\nImplicits: 0\n120% increased Evasion Rating\n"
         "Evasion Rating is doubled if you have not been Hit Recently")
VEIL = ("Rarity: UNIQUE\nVeilpiercer\nAmethyst Ring\nImplicits: 0\n"
        "Gain 1 Dark Whisper every second there is a Cursed Enemy in your Presence")


def priced(worker, items=(), config=None, skill="Despair"):
    ev = worker.evaluate_spec(dict(classId=2, ascendancyId=0, level=90, nodes=[], items=list(items), config=config or {},
                                   skills=[{"gems": [{"name": skill, "level": 20}]}], mainSocketGroup=1))
    assert ev.ok, ev.error
    return ev.stats


def test_hyrris_ire_loses_half_its_evasion_after_a_hit():
    with closing(PoBWorker()) as w:
        worn = priced(w, [{"slot": "Body Armour", "raw": HYRRI}])
        single = priced(w, [{"slot": "Body Armour", "raw": HYRRI.rsplit("\n", 1)[0]}])
        assert worn.evasion_after_hit == pytest.approx(0.5)
        assert single.evasion_after_hit == 1.0
        assert worn.evasion * worn.evasion_after_hit == pytest.approx(single.evasion, rel=0.01)
        after = _HitRecently(worn, worn.evade_chance / 100, 0.0).hit[0] * 100
        assert after == pytest.approx(single.evade_chance, abs=1.5)
        # The state is only read. The next evaluation starts without a hit.
        assert priced(w, [{"slot": "Body Armour", "raw": HYRRI}]).evade_chance == worn.evade_chance


def test_a_hit_ends_the_doubled_evasion_for_four_seconds():
    stats = replace(BuildStats.from_dict({"evasion": 20000, "evadeChance": 60, "deflectChance": 40}),
                    evasion_after_hit=0.5, deflect_after_hit=25.0, damage_taken_after_hit=1.25)
    state = _HitRecently(stats, 0.6, 0.4)
    assert state.at(0.0) == (0.6, 0.4, 1.0)
    state.landed(10.0)
    evade, deflect, taken = state.at(13.9)
    assert 0.4 < evade < 0.6 and (deflect, taken) == (0.25, 1.25)
    assert state.at(14.0) == (0.6, 0.4, 1.0)
    plain = _HitRecently(replace(stats, evasion_after_hit=1.0, deflect_after_hit=None, damage_taken_after_hit=1.0), 0.6, 0.4)
    assert plain.hit == plain.calm


def test_nobody_gets_stacks_that_a_build_did_not_earn():
    with closing(PoBWorker()) as w:
        def chaos(config=None, ring=True):
            ev = w.evaluate_spec(dict(classId=2, ascendancyId=0, level=90, nodes=[], config=config or {}, mainSocketGroup=1,
                                      items=[{"slot": "Ring 1", "raw": VEIL if ring else VEIL.rsplit("\n", 1)[0]}],
                                      skills=[{"gems": [{"name": "Chaos Bolt", "level": 20}]}, {"gems": [{"name": "Despair", "level": 20}]}]))
            assert ev.ok, ev.error
            return ev.stats.effective_dps
        assert chaos() == chaos(ring=False)
        assert chaos({"multiplierDarkWhisper": 10}) > chaos()
