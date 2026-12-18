"""A native Preview control for a paired two-hand build with and without its passive."""
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker


def check(worker, gd, spec):
    node = next(n for n in spec["nodes"] if gd.nodes[int(n)]["name"] == "Giant's Blood")
    # One warm session must survive repeated withdrawals of the same permission.
    first = worker.evaluate_spec(spec)
    assert first.ok
    for active in (True, False, True, False, True):
        nodes = [n for n in spec["nodes"] if active or n != node]
        result = worker.evaluate_tree_fast(spec["classId"], spec["ascendancyId"], nodes,
                                           spec["attributeChoices"], spec.get("weaponSets"), 1, True)
        assert result.ok, result.error
        st = result.stats
        print("fast", active, st.equipped_weapon2_type, st.disabled_item_slots, st.effective_dps, flush=True)
        assert ("Weapon 2" in st.disabled_item_slots) != active
        assert bool(st.equipped_weapon2_type) == active
        if active:
            assert abs(st.effective_dps - first.stats.effective_dps) < 1e-5
    for allocated, paired in [(True, True), (False, True), (False, False), (True, True)]:
        trial = deepcopy(spec)
        if not allocated:
            trial["nodes"].remove(node)
        if not paired:
            trial["items"] = [i for i in trial["items"] if i["slot"] != "Weapon 2"]
        trial["includeExports"] = True
        ev = worker.evaluate_spec(trial)
        assert ev.ok, ev.error
        info = worker.inspect_xml(ev.pob_xml)["inspection"]
        print(allocated, paired, ev.stats.disabled_item_slots, info["disabledItemSlots"],
              ev.stats.equipped_weapon2_type, round(ev.stats.effective_dps), flush=True)
        assert ("Weapon 2" in ev.stats.disabled_item_slots) == (paired and not allocated)
        # An illegal off hand can already have been removed before export.
        assert any(i["slot"] == "Weapon 2" for i in info["equippedSlots"]) == (paired and allocated)
        assert bool(ev.stats.equipped_weapon2_type) == (allocated and paired)


if __name__ == "__main__":
    import sys
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("docs/research/fixtures/trial-506.json")
    original = json.loads(path.read_bytes())["audit_spec"]
    gd = load_game_data(auto_extract=False)
    with closing(PoBWorker()) as worker:
        check(worker, gd, original)
