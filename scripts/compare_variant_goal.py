"""Compare a requested effect with the preferred loadout and the actual selection trace."""
import argparse
import csv
from pathlib import Path

from audit_discovery import load
from discovery_preferences import decision, classify


def rows(trials, report):
    for seed,test in load(report).items():
        trial=load(trials/f"{seed}.json")
        e=trial["entry"]
        if e["effective_dps"]!=test["baseline_dps"] or e["total_ehp"]!=test["baseline_ehp"]:
            raise ValueError(f"{seed} baseline does not match the diagnostic")
        trace=decision(trial,dict(kind="variant",name=test["target"]))
        late=trial.get("discovery",{}).get("dependencies",trial).get("final_choices",{})
        keep={p["id"] for p in late.get("tradeoffs",[])}
        choices=[a for a in trace if a["stage"]=="late"]
        original=trial["verification"].get("charge_payment") or {}
        success=next((r for r in test["attempts"] if r["stage"]=="verified"),{})
        after=success.get("payment") or {}
        change={}
        if success:
            change=dict(dps_delta=round(success["dps"]-test["baseline_dps"],2),
                        ehp_delta=round(success["ehp"]-test["baseline_ehp"],2))
        yield dict(seed=seed,preferred=test.get("previous") or " | ".join(success.get("refunded_names",[])),
                   target=test["target"],status=test["status"],blockers=" | ".join(test["blockers"]),
                   observed=" | ".join(f"{a['stage']} {a['id']} {a['result']}" for a in trace) or "unobserved",
                   late_floor=late.get("baseline_ehp"),kept_ids=" | ".join(str(a["id"]) for a in choices if a["id"] in keep),
                   late_winner=choices[0]["winner"] if choices else None,
                   preferred_dps=e["effective_dps"],target_dps=success.get("dps"),
                   preferred_ehp=e["total_ehp"],target_ehp=success.get("ehp"),
                   preferred_surplus=original.get("life_overflow"),target_surplus=after.get("life_overflow"),
                   dps_delta=change.get("dps_delta"),ehp_delta=change.get("ehp_delta"),
                   comparison=classify(dict(status=test["status"],**change)),
                   lost_skills=" | ".join(success.get("lost_skills",[])))


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    for name in ("trials","report","out"):
        p.add_argument(name,type=Path)
    a=p.parse_args()
    records=list(rows(a.trials,a.report))
    with a.out.open("w",encoding="utf8",newline="") as f:
        writer=csv.DictWriter(f,fieldnames=list(records[0]),lineterminator="\n")
        writer.writeheader()
        writer.writerows(records)
