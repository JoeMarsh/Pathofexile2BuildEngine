"""Rerank the main links after a blind setup change. Use no player inputs."""
import argparse
from contextlib import closing
import json
from pathlib import Path

from audit_discovery import load
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.support_recovery import improve_links, challenge_slots


def rerank(worker,gd,data,task,previous=None):
    e=data["entry"]
    dep=data["discovery"]["dependencies"]
    if "setup_rescreen" in dep:
        raise ValueError("Already reranked")
    if not any(row["status"]=="selected" for row in dep["setup_links"]):
        return data
    spec=data["audit_spec"]
    tier=BUDGET_TIERS[e["budget_tier"]]
    if task.get("blueprint") or e["one_button"] or e["playstyle"]!="softcore":
        raise ValueError("Requires an unlocked softcore discovery trial")
    cap=task.get("max_divines_override")
    spare=(tier.max_divines if cap is None else cap)-e["estimated_divines"]
    if spare<0 or len(e["supports"])!=tier.support_slots:
        return data
    log,screen=[],{}
    main=gd.find_gem(e["main_skill"])
    if previous:
        history=previous["discovery"]["dependencies"]
        log,screen=history["setup_rechecks"],history["setup_rescreen"]
        if (history["setup_links"]!=dep["setup_links"] or any(r.get("slot_recheck") for r in log)
                or screen["baseline"]!=e["effective_dps"]):
            raise ValueError("Different setup or already checked")
        better=challenge_slots(worker,gd,spec,main,tier,log,screen,e["total_ehp"])
        if not better:
            return previous
    else:
        better=improve_links(worker,gd,spec,main,tier,EconomySnapshot.from_dict(task["economy"]),
                             spare,log,limit=5,rescreen=screen)
    dep.update(setup_rescreen=screen,setup_rechecks=log)
    if screen.get("baseline")!=e["effective_dps"]:
        raise ValueError("Baseline drift")
    if better:
        spec,r,cost=better
        e.update(supports=[g["name"] for g in spec["skills"][spec["mainSocketGroup"]-1]["gems"][1:]],
                 estimated_divines=round(e["estimated_divines"]+cost,6),
                 effective_dps=r.witnessed_effective_dps,total_ehp=r.total_ehp)
        data["audit_spec"]=spec
        data["verification"]=dict(valid=True,charge_payment=r.charge_payment,rage=r.rage_price,
                                  hard_violations=r.hard_violations,warnings=r.warnings)
    return data


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("source",type=Path)
    p.add_argument("out",type=Path)
    p.add_argument("--screen",type=Path,help="Replay only slot rechecks on a prior identical search")
    a=p.parse_args()
    source,out=a.source.resolve(),a.out.resolve()
    plan=load(source/"plans.json")
    prior=a.screen.resolve() if a.screen else None
    if prior and load(prior/"plans.json")!=plan:
        raise ValueError("Mismatched plans")
    out.mkdir(parents=True,exist_ok=False)
    gd=load_game_data(auto_extract=False)
    with closing(PoBWorker()) as w:
        for seed in plan["selected"]:
            d=load(source/f"{seed}.json")
            before=d["entry"]["effective_dps"]
            result=rerank(w,gd,d,plan["tasks"][str(seed)],load(prior/f"{seed}.json") if prior else None)
            log=result["discovery"]["dependencies"].get("setup_rechecks",[])
            print(seed,before,result["entry"]["effective_dps"],
                  [(r["replacing"],r["support"],r["price"]) for r in log if r["reason"]=="selected"],flush=True)
            (out/f"{seed}.json").write_text(json.dumps(result,indent=2)+"\n",encoding="utf8")
    (out/"plans.json").write_text(json.dumps(plan,indent=2)+"\n",encoding="utf8")
