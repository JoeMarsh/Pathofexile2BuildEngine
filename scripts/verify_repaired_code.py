"""Check the share code in a fresh Preview session against the recorded repairs."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import xml.etree.ElementTree as ET

from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import decode_pob_code

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    row, = [r for r in json.loads(args.report.read_bytes()) if r.get("xml")]
    setup = next(r["setup"] for r in row["trace"] if r.get("step") == "opener")
    xml = decode_pob_code(args.report.with_suffix(".pob").read_text(encoding="ascii").strip())
    with closing(PoBWorker()) as worker:
        loaded = worker.inspect_xml(xml)
        info = loaded["inspection"]
        assert loaded["ok"] and not any(info[k] for k in ("droppedSlots", "droppedNodes", "disabledItemSlots"))
        slots = {s["slot"]: s["name"] for s in info["equippedSlots"]}
        for hand in setup["hands"]:
            assert setup["item"] in slots[f"Weapon {hand} Set {setup['weapon_set']}"]
        skills = [[g["name"] for g in grp["gems"]] for grp in info["socketGroups"] if grp.get("gems")]
        assert row["main_links"] in skills
        assert [g["name"] for g in setup["producer_group"]["gems"]] in skills
        assert any(g[0] == row["payment"]["recovery_skill"] for g in skills)
        source, = [g for g in ET.fromstring(xml).findall(".//Skill") if g.find("Gem") is not None
                   and g.find("Gem").get("nameSpec") == setup["skill"]]
        assert [i for i in (1, 2, 3) if source.get(f"set{i}", "true") == "true"] == [setup["weapon_set"]]
        print("Recovered skill groups", skills, flush=True)
