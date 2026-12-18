"""Summarize every preselected trial, preserving failures and separate replays."""
import argparse
import csv
import json
from pathlib import Path


def load(path):
    return json.loads(path.read_bytes())


def rows(folder):
    plan = load(folder / "plans.json")
    checks = {int(d["seed"]): d for d in load(folder / "diagnosis.json")}
    if set(checks) != set(plan["selected"]):
        raise ValueError(f"Incomplete diagnosis in {folder}")
    for seed in plan["selected"]:
        result = load(folder / f"{seed}.json")
        e = result.get("entry", {})
        v = result.get("verification", {})
        spec = result.get("audit_spec", {})
        setup = e.get("charge_setup") or {}
        payment = v.get("charge_payment") or {}
        layout = next(k for k, seeds in plan["layouts"].items() if seed in seeds)
        check = checks[seed]
        reasons = set(e.get("verification_violations", []) + check.get("reasons", []))
        for obj in (result, check):
            if obj.get("error"):
                reasons.add(obj["error"])
        required = bool(spec.get("requireIndependentCharges") or setup or payment)
        paid = bool(payment and setup.get("funded_charges") and not payment.get("error"))
        passed = bool(e.get("verified") and check.get("valid") and check.get("xml")
                      and (paid or not required) and not reasons)
        yield dict(window=folder.name, seed=seed, planned=layout, profile=spec.get("offenseProfile"),
                   passed=passed, xml=check.get("xml"), reasons=" | ".join(sorted(reasons)),
                   producer=setup.get("skill"), weapons=setup.get("item"), weapon_set=setup.get("weapon_set"),
                   travel_changes=str(setup.get("attribute_changes", [])), charges=setup.get("funded_charges"),
                   cost_estimate=e.get("estimated_divines"), main_supports=" | ".join(e.get("supports", [])),
                   support_checks=len(v.get("paid_supports", [])),
                   recovery=payment.get("recovery_skill"), life=payment.get("life"), mana=payment.get("mana"),
                   period=payment.get("period"), attack=payment.get("attack"), swaps=payment.get("swap"),
                   setup=payment.get("setup"), timed_share=payment.get("timed_boost", {}).get("share"),
                   estimated_dps=e.get("effective_dps") if passed else None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("folders", nargs="+", type=Path)
    args = parser.parse_args()
    trials = [row for folder in args.folders for row in rows(folder)]
    with args.output.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(trials[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(trials)
