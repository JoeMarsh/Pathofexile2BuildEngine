"""Independently load every generated share code in the local Preview."""
import argparse
from contextlib import closing
import json
from pathlib import Path
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import decode_pob_code

if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("trials", type=Path)
    p.add_argument("codes", type=Path)
    args = p.parse_args()
    trials = args.trials.resolve()
    codes = args.codes.resolve()
    plan = json.loads((trials / "plans.json").read_bytes())
    records = []
    with closing(PoBWorker()) as worker:
        for n in plan["selected"]:
            data = json.loads((trials / f"{n}.json").read_bytes())
            e = data["entry"]
            code = (codes / f"{n}.pob").read_text(encoding="ascii")
            loaded = worker.inspect_xml(decode_pob_code(code))
            info = loaded["inspection"]
            assert loaded["ok"] and not any(info[k] for k in ("droppedSlots", "droppedNodes", "disabledItemSlots"))
            groups = [[g["name"] for g in group["gems"]] for group in info["socketGroups"] if group.get("gems")]
            main = [e["main_skill"], *e["supports"]]
            assert main in groups, (n, main, groups)
            if e.get("charge_setup"):
                assert any(g[0] == e["charge_setup"]["skill"] for g in groups)
            records.append(dict(seed=n, main=main, slots=len(info["equippedSlots"]), groups=len(groups)))
            print(n, main, flush=True)
    (codes / "imports.json").write_text(json.dumps(records,indent=2)+"\n",encoding="utf8")
