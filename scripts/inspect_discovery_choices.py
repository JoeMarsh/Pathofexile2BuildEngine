"""Post-search check of alternates on an already allocated ascendancy node."""
import argparse
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path

from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.verifier import verify_build_spec


def evaluate(worker, gd, path, choice):
    data = json.loads(path.read_bytes())
    entry = data["entry"]
    original = data["audit_spec"]
    gem = gd.find_gem(entry["main_skill"])
    for key, selected in original["attributeChoices"].items():
        node = gd.nodes[int(key)]
        if not node.get("ascendancyName") or node["name"] != choice:
            continue
        for option in node.get("variantOptions", []):
            trial = deepcopy(original)
            trial["attributeChoices"][key] = option["effectId"]
            trial["config"] = {k: v for k, v in trial["config"].items()
                               if k in ("enemyIsBoss", "enemyLevel", "enemyDistance", "enemyPhysicalReduction")}
            report = verify_build_spec(worker, gd, trial, gem, tier=BUDGET_TIERS[entry["budget_tier"]],
                                       inspect_roundtrip_xml=True)
            ok = report.valid and report.xml_roundtrip_checked and report.xml_roundtrip_ok
            row = dict(seed=path.stem, node=choice, variant=option["name"], original=selected == option["effectId"],
                       verified=ok, reasons=report.hard_violations, warnings=report.warnings,
                       dps=report.witnessed_effective_dps if ok else None, ehp=report.total_ehp if ok else None,
                       payment=report.charge_payment)
            print(path.stem, option["name"], row["dps"], row["ehp"], flush=True)
            yield row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("choice")
    parser.add_argument("output", type=Path)
    parser.add_argument("trials", type=Path, nargs="+")
    args = parser.parse_args()
    out = args.output.resolve()
    paths = [p.resolve() for p in args.trials]
    gd = load_game_data(auto_extract=False)
    with closing(PoBWorker()) as worker:
        rows = [row for path in paths for row in evaluate(worker, gd, path, args.choice)]
    if not rows:
        parser.error("No allocated variants found")
    out.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
