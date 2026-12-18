"""Freeze a blind experiment or check its matched arms before inspecting reference builds."""
import argparse
import csv
import hashlib
import json
from pathlib import Path

from discovery_evidence import environment, load, match
from poe2_engine.economy import EconomySnapshot


def state(prices):
    record=environment()
    record.update(prices_sha256=hashlib.sha256(prices.read_bytes()).hexdigest())
    return record


def require(value, message):
    if not value:
        raise ValueError(message)


def check(folder, prices):
    pinned=load(folder/"environment.json")
    require(pinned == state(prices), "Source, environment, Preview, cache or prices changed")
    before,after=(load(folder/name/"plans.json") for name in ("blind","control"))
    match(before,after)
    expected=set(map(str,before["selected"]))
    require(expected and len(expected)==len(before["selected"]), "Missing or duplicate selected seeds")
    expected_prices=EconomySnapshot.from_dict(load(prices)).to_dict()
    summary=[]
    for arm in ("blind","control"):
        d=folder/arm
        plan=load(d/"plans.json")
        require({p.stem for p in d.glob("[0-9]*.json")}==expected, f"Trial coverage changed for {arm}")
        with (folder/(arm+".csv")).open(encoding="utf8",newline="") as f:
            rows=list(csv.DictReader(f))
        require(len(rows)==len(expected) and {r["seed"] for r in rows}==expected, f"Incomplete {arm} diagnosis")
        for row in rows:
            seed=row["seed"]
            require(plan["tasks"][seed]["economy"]==expected_prices,"Different economy in trial")
            summary.append(dict(arm=arm,seed=seed,verified=row["passed"]=="True",issues=row["reasons"]))
    (folder/"coverage.json").write_text(json.dumps(summary,indent=2)+"\n",encoding="utf8")
    print(len(expected),"seeds per arm,",sum(r["verified"] for r in summary),"verified of",len(summary))
    require(all(r["verified"] for r in summary if r["arm"]=="blind"),
            "Unverified discovery trial. Preserve failures and inspect coverage.json before proceeding.")


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("command",choices=("pin","check"))
    p.add_argument("folder",type=Path)
    p.add_argument("prices",type=Path)
    a=p.parse_args()
    if a.command=="pin":
        fresh=state(a.prices)
        a.folder.mkdir(parents=True,exist_ok=False)
        (a.folder/"environment.json").write_text(json.dumps(fresh,indent=2)+"\n",encoding="utf8")
        print(fresh)
    else:
        check(a.folder,a.prices)
