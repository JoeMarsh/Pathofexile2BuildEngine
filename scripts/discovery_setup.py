"""Replay the final setup-link search on saved blind trials, without reference data."""
import argparse
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path

from audit_discovery import load
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.support_recovery import challenge_setup_links, _qualified
from poe2_engine.verifier import verify_build_spec


def resume(worker, gd, trial):
    data=deepcopy(trial)
    spec,e=data["audit_spec"],data["entry"]
    if not e["verified"]:
        raise ValueError("Cannot resume an unverified trial")
    producer=(e.get("charge_setup") or {}).get("skill")
    tier=BUDGET_TIERS[e["budget_tier"]]
    main=gd.find_gem(e["main_skill"])
    history=data["discovery"]["dependencies"]
    if "setup_links" in history:
        raise ValueError("This trial already ran the search")
    log=history["setup_links"]=[]
    if not producer:
        return data
    base=verify_build_spec(worker,gd,deepcopy(spec),main,tier=tier,inspect_roundtrip_xml=True)
    if not _qualified(base) or base.witnessed_effective_dps!=e["effective_dps"] or abs(base.total_ehp-e["total_ehp"])>.01:
        raise ValueError("Baseline drift")
    better=challenge_setup_links(worker,gd,spec,main,tier,base,producer,log)
    if better:
        spec,r=better
        data["audit_spec"]=spec
        e.update(effective_dps=r.witnessed_effective_dps,total_ehp=r.total_ehp)
        e["charge_setup"].update(verified_groups=deepcopy(spec["skills"][1:]),verified_level=spec["level"])
        data["verification"]=dict(valid=True,charge_payment=r.charge_payment,rage=r.rage_price,
                                  hard_violations=r.hard_violations,warnings=r.warnings)
        for key in list(e):
            if key.startswith(("sim_","map_","pinnacle_","hc_stress_")) or key in (
                    "maps_per_hour","fitness","pob_score","mana_uptime","deflect_chance","certified","certification_stage"):
                e[key]=None
        e["behavior_cell"]="unscored"
        for key in ("sim","screen","rotation_notes","map_inputs","pob_stats"):
            data.pop(key,None)
    return data


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("source",type=Path)
    p.add_argument("out",type=Path)
    args=p.parse_args()
    source,out=args.source.resolve(),args.out.resolve()
    plan=load(source/"plans.json")
    out.mkdir(parents=True,exist_ok=False)
    gd=load_game_data(auto_extract=False)
    with closing(PoBWorker()) as w:
        for seed in plan["selected"]:
            trial=load(source/f"{seed}.json")
            revised=resume(w,gd,trial)
            edits=[a["added"] for a in revised["discovery"]["dependencies"]["setup_links"] if a["status"]=="selected"]
            print(seed,trial["entry"]["effective_dps"],revised["entry"]["effective_dps"],edits,flush=True)
            (out/f"{seed}.json").write_text(json.dumps(revised,indent=2)+"\n",encoding="utf8")
    (out/"plans.json").write_text(json.dumps(plan,indent=2)+"\n",encoding="utf8")
