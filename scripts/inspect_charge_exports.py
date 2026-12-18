"""Open saved charge candidates in a new Preview session and check the actual exported gear and gems."""
import argparse
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import xml.etree.ElementTree as ET

from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import decode_pob_code, encode_pob_code


def inspect(worker, path, out):
    trial = json.loads(path.read_bytes())
    spec = deepcopy(trial["audit_spec"])
    entry = trial["entry"]
    setup = entry["charge_setup"]
    assert setup and entry["verified"]
    spec.update(includeExports=True, includeGroupWitness=True)
    result = worker.evaluate_spec(spec)
    assert result.ok and result.active_weapon_set == 1
    code = encode_pob_code(result.pob_xml)
    xml = decode_pob_code(code)
    loaded = worker.inspect_xml(xml)
    info = loaded["inspection"]
    assert loaded["ok"] and not any(info[k] for k in ("droppedSlots", "droppedNodes", "disabledItemSlots"))
    slots = {s["slot"]: s["name"] for s in info["equippedSlots"]}
    assert all(setup["item"] in slots.get(f"Weapon {i} Set 3", "") for i in (1, 2)), slots
    groups = [[g["name"] for g in grp["gems"]] for grp in info["socketGroups"] if grp.get("gems")]
    for group in spec["skills"]:
        names = [g["name"] for g in group["gems"] if g.get("enabled", True)]
        if names and group.get("enabled", True):
            assert names in groups, (names, groups)
    assert [entry["main_skill"], *entry["supports"]] in groups
    tree = ET.fromstring(xml)
    generator = next(grp for grp in tree.findall(".//Skill") if grp.find("Gem") is not None
                     and grp.find("Gem").get("nameSpec") == setup["skill"])
    assert all(generator.get(f"set{i}", "true") == expected
               for i, expected in enumerate(("false", "false", "true"), 1)), generator.attrib
    index = next(i for i, group in enumerate(spec["skills"], 1) if group["gems"][0]["name"] == setup["skill"])
    spec.update(activeWeaponSet=3, mainSocketGroup=index, config={"enemyIsBoss": "Pinnacle"})
    swapped = worker.evaluate_spec(spec)
    assert swapped.ok and swapped.active_weapon_set == 3
    st = swapped.stats
    assert not st.disabled_item_slots and st.spirit_unreserved >= 0
    assert min(st.str_val - st.req_str, st.dex_val - st.req_dex, st.int_val - st.req_int) >= 0
    hit = next(h for h in swapped.group_witnesses if h.index == index and h.weapon_set == 3)
    assert hit.counts_as_consuming_parried and hit.frenzy_on_parried_consumption >= setup["funded_charges"]
    assert result.stats.removable_frenzy == setup["funded_charges"]
    (out / (path.stem + ".pob")).write_text(code, encoding="ascii")
    print(path.stem, result.stats.average_burst_hits, len(groups), hit.hit_chance, setup["funded_charges"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("trials", type=Path, nargs="+")
    args = parser.parse_args()
    dest = args.output.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    paths = [p.resolve() for p in args.trials]
    with closing(PoBWorker()) as worker:
        for p in paths:
            inspect(worker, p, dest)
