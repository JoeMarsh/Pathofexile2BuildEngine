"""Native checks on separately equipped item tags, skill rolls and socket identity."""
import argparse
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from audit_discovery import load, reference
from poe2_engine.config import LUA_BRIDGE_PATH
from poe2_engine.jewel_search import verify_sockets
from poe2_engine.pob_runtime import PoBWorker

PROBE = """
function AFFINITY_COUNTS()
    local db = build.calcsTab.mainEnv.itemModDB
    local t = {}
    for key, value in pairs(db.multipliers) do
        if key:find("^Affinity:") then
            t[key:sub(10)] = value
        end
    end
    return dkjson.encode({counts=t})
end
"""


def measure(w, source, jewels):
    trial = deepcopy(source)
    trial.update(socketJewels=jewels, includeExports=True)
    ev = w.evaluate_spec(trial)
    assert ev.ok, ev.error
    assert verify_sockets(ev.pob_xml, jewels)
    counts = w._call_json("AFFINITY_COUNTS")["counts"]
    return dict(counts=counts, life=ev.stats.life, rage_hit=ev.stats.rage_on_hit,
                rage_fill=ev.stats.gain_maximum_rage_on_hit_chance, dps=ev.stats.effective_dps)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("trial", "refs", "output"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    data = load(args.trial)
    spec = data["audit_spec"]
    refs = args.refs.resolve()
    dest = args.output.resolve()
    sockets = ("2491", "24912")
    rows = {}
    with TemporaryDirectory() as temp:
        path = Path(temp)/"probe.lua"
        path.write_bytes(LUA_BRIDGE_PATH.read_bytes()+PROBE.encode())
        with closing(PoBWorker(bridge_path=path)) as w:
            for f in sorted(refs.glob("*.json")):
                target = reference(load(f), data["entry"]["main_skill"])
                jewels = [v for k,v in target["gear"].items() if k.startswith("Jewel ") and
                          (" Affinity" in v or "{desecrated}" in v and v.startswith("Rarity: UNIQUE"))]
                assert len(jewels)==2
                rows[f.stem] = measure(w, spec, dict(zip(sockets, jewels)))
                print(f.stem, rows[f.stem], flush=True)
            # Synthetic isolate. Remove all existing matching equipment and
            # add two tagged lines on one item, then another on a second item.
            trial = deepcopy(spec)
            trial["items"] = [dict(slot=x["slot"], raw="Rarity: NORMAL\n"+x["raw"].splitlines()[2])
                              for x in spec["items"] if x["slot"].startswith("Weapon")]
            raw = "Rarity: UNIQUE\nTest Affinity\nDiamond\nImplicits: 0\nGrants Lesser Vitae Affinity"
            probes = []
            for slot in [None, "Helmet", "Boots"]:
                if slot:
                    item = next(x for x in spec["items"] if x["slot"] == slot)
                    test = "\n".join(item["raw"].splitlines()[:3])+("\nImplicits: 0\n{tags:life}+10 to maximum Life"
                                                                  "\n{tags:life}10% increased Life Regeneration rate")
                    trial["items"].append(dict(slot=slot, raw=test))
                probes.append(measure(w, trial, {sockets[0]:raw})["counts"]["lesser vitae affinity"])
            rows["per_piece"] = probes
            print("Eligibility", probes, flush=True)
            assert probes == [0, 1, 2]
    dest.write_text(json.dumps(rows, indent=2)+"\n", encoding="utf-8")
