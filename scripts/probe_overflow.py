"""Check source-specific recovery against the native Preview with paired, otherwise identical probes."""
from argparse import ArgumentParser
from contextlib import closing
from copy import deepcopy
import json
from math import isclose
from pathlib import Path

from poe2_engine.data_extractor import load_game_data
from poe2_engine.dependency_search import variant_trials
from poe2_engine.pob_runtime import PoBWorker


def controls(gd, data):
    spec = data["audit_spec"]
    graph = data["entry"]["ascendancy_name"]
    def abundance(trial):
        return any(opt["name"] == "Abundance" and trial["attributeChoices"].get(str(node)) == opt["effectId"]
                   for node in trial["nodes"] for opt in gd.nodes[int(node)].get("variantOptions") or [])
    other = [t for _, _, t in variant_trials(gd, graph, spec, set())]
    with_choice = spec if abundance(spec) else next(t for t in other if abundance(t))
    # Clone the chosen branch and replace exactly one option. Enumerating
    # all alternatives can accidentally change a second mastery as well.
    without_choice = deepcopy(with_choice)
    node, = [n for n in with_choice["nodes"] if any(
        opt["name"] == "Abundance" and with_choice["attributeChoices"].get(str(n)) == opt["effectId"]
        for opt in gd.nodes[int(n)].get("variantOptions") or [])]
    without_choice["attributeChoices"][str(node)] = next(
        opt["effectId"] for opt in gd.nodes[int(node)]["variantOptions"] if opt["name"] == "Bait and Switch")
    return with_choice, without_choice


def probe(worker, source, full, mods=(), mana_flask=False):
    spec = deepcopy(source)
    spec.update(includeGroupWitness=True, includeExports=False)
    spec["config"]["conditionFullLife"] = full
    spec["config"]["conditionUsingManaFlask"] = mana_flask
    # Synthetic modifiers on a control item exercise the parser in isolation.
    item = next(it for it in spec["items"] if it["slot"] == "Ring 2")
    item["raw"] = item["raw"].rstrip() + "\n" + "\n".join(mods)
    raw = worker._call_json("ENGINE_EVAL_SPEC", json.dumps(spec))
    assert raw["ok"], raw.get("error")
    main = next(g for g in raw["groupWitnesses"] if g["index"] == spec["mainSocketGroup"])
    fields = {k: v for k, v in main["recovery"].items()
              if "Overflow" in k or k.startswith("LifeLeech") or k.startswith("LifeUnreserved")}
    fields.update({k: raw["stats"][k] for k in ("lifeLeechOverflow", "lifeLeechFullFactor")})
    return fields


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    out = args.output.resolve()
    gd = load_game_data(auto_extract=False)
    choice, other = controls(gd, json.loads(args.trial.read_bytes()))
    cases = {
        "normal": (other, False),
        "abundance": (choice, False),
        "abundance_full": (choice, True),
        "item": (other, False, ["Life Leech can Overflow maximum Life"]),
        "keep_leech": (other, False, ["Life Leech effects are not removed when Unreserved Life is Filled"]),
        "mana_on": (other, False, ["Mana Recovery from Flasks can Overflow maximum Mana during Effect"], True),
        "mana_off": (other, False, ["Mana Recovery from Flasks can Overflow maximum Mana during Effect"], False),
        "regen_and_flasks": (other, False, ["Life Regeneration can Overflow Maximum Life",
                                          "Mana Recovery from Regeneration Overflows maximum Mana",
                                          "Life Recovery from Flasks can Overflow Maximum Life"]),
    }
    rows = {}
    with closing(PoBWorker()) as worker:
        for name, options in cases.items():
            row = rows[name] = probe(worker, *options)
            print(name, row, flush=True)
            out.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
    for name, row in rows.items():
        eligible = name in ("abundance", "abundance_full", "item")
        assert row["lifeLeechOverflow"] is eligible and row["LifeLeechOverflow"] == int(eligible)
        assert row["ManaFlaskOverflow"] == int(name == "mana_on")
        assert row["LifeLeechOnFull"] == int(name == "keep_leech")
        for key in ("LifeRegenOverflow", "ManaRegenOverflow", "LifeFlaskOverflow"):
            assert row[key] == int(name == "regen_and_flasks")
        for key in ("lifeLeechFullFactor", "LifeLeechFullFactor"):
            assert isclose(row[key], .2 if name == "abundance" else 1.)
    base = rows["abundance"]["LifeLeechAmountPerHit"]
    assert base > 0 and isclose(rows["abundance_full"]["LifeLeechAmountPerHit"], base * .2, rel_tol=.001)
