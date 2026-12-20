from contextlib import closing
from dataclasses import replace

from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.sim import _recovery_flask
from poe2_engine.lifecycle_curve import build_combat_sim_bundle


def test_preview_local_flask_values_slots_and_removal():
    with closing(PoBWorker()) as w:
        def probe(roll=None):
            items = [] if roll is None else [
                {"slot": f"Flask {i}",
                 "raw": f"Rarity: MAGIC\nSaturated Ultimate {k} Flask\nUltimate {k} Flask\nQuality: 20\nImplicits: 0\n{roll}% increased Amount Recovered"}
                for i, k in enumerate(("Life", "Mana"), 1)]
            ev = w.evaluate_spec(dict(classId=2, ascendancyId=0, level=90, nodes=[], items=items,
                                      skills=[{"gems": [{"name": "Fireball", "level": 1}]}], mainSocketGroup=1))
            assert ev.ok, ev.error
            return ev.stats
        base = probe(0)
        rolled = probe(78)
        removed = probe()
        assert build_combat_sim_bundle(rolled)["flasks"] == rolled.recovery_flasks
        for kind, amount, expected in (("life", 1104, 1965.12), ("mana", 372, 662.16)):
            assert _recovery_flask(base, kind).amount == amount
            f = _recovery_flask(rolled, kind)
            assert (f.amount, f.duration, f.capacity, f.cost) == (expected, 3, 75, 10)
            assert divmod(f.capacity, f.cost) == (7, 5)
            assert f.fraction(1.5) == .5
            assert not _recovery_flask(removed, kind).capacity
        assert not _recovery_flask(replace(rolled, blood_magic=True), "mana").capacity
        assert not _recovery_flask(replace(rolled, no_life_flask_recovery=True), "life").capacity
