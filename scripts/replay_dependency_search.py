"""Re-evaluate saved trials against the installed Preview without reference input."""
import argparse
from contextlib import closing
import json
from pathlib import Path

from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.dependency_search import optimise_choices
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.verifier import verify_build_spec


def replay(worker, gd, data):
    entry, spec = data["entry"], data["audit_spec"]
    main = gd.find_gem(entry["main_skill"])
    tier = BUDGET_TIERS[entry["budget_tier"]]
    report = verify_build_spec(worker, gd, spec, main, tier=tier, inspect_roundtrip_xml=True)
    record = dict(valid=report.valid, issues=report.hard_violations, xml=report.xml_roundtrip_checked
                  and report.xml_roundtrip_ok, dependencies={})
    winner = optimise_choices(worker, gd, spec, main, tier, entry["ascendancy_name"], report,
                              set(entry["spirit_gems"]), record["dependencies"])
    if winner:
        winner.spec["config"] = winner.report.witnessed_config
        confirm = verify_build_spec(worker, gd, winner.spec, main, tier=tier, inspect_roundtrip_xml=True)
        record["recheck"] = dict(valid=confirm.valid, xml=confirm.xml_roundtrip_checked and confirm.xml_roundtrip_ok,
                                 issues=confirm.hard_violations, ehp=confirm.total_ehp,
                                 dps=confirm.witnessed_effective_dps)
    return record


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    trial, out = json.loads(args.trial.read_bytes()), args.output.resolve()
    gd = load_game_data(auto_extract=False)
    with closing(PoBWorker()) as worker:
        result = replay(worker, gd, trial)
    out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
