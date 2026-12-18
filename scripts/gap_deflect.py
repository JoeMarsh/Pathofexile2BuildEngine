"""Compare native defence before and immediately after deflection, post-search."""
from contextlib import closing
from pathlib import Path
import argparse
import json
from poe2_engine.pob_runtime import PoBWorker
from audit_discovery import load


def check(worker, gd, spec):
    def score(candidate, recent):
        config = dict(candidate["config"], ascDeflectedRecently=recent)
        ev = worker.evaluate_spec(dict(candidate, config=config))
        assert ev.ok
        return dict(conditional=ev.stats.conditional_deflect, ehp=ev.stats.total_ehp, deflect=ev.stats.deflect_chance)

    for node in spec["nodes"]:
        choice = spec["attributeChoices"].get(str(node))
        opts = gd.nodes[node].get("variantOptions") or []
        if not any("deflected recently" in line.lower() for opt in opts for line in opt["stats"]):
            continue
        for opt in opts:
            candidate = dict(spec, attributeChoices={**spec["attributeChoices"], str(node):opt["effectId"]})
            yield dict(choice=opt["name"], selected=choice == opt["effectId"],
                       ready=score(candidate, False), recent=score(candidate, True))


if __name__ == "__main__":
    from poe2_engine.data_extractor import load_game_data
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    paths = sorted(args.folder.resolve().glob("[0-9]*.json"))
    gd = load_game_data(auto_extract=False)
    out = args.output.resolve()
    with closing(PoBWorker()) as w:
        rows = {p.stem:list(check(w, gd, load(p)["audit_spec"])) for p in paths}
    out.write_text(json.dumps(rows, indent=2)+"\n", encoding="utf-8")
    print(rows)
