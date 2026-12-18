"""Re-verify all non-dominated alternatives with no reference goal or player data."""
import argparse
from contextlib import closing
import json
from pathlib import Path

from audit_discovery import load
from poe2_engine.config import BUDGET_TIERS
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import encode_pob_code
from poe2_engine.verifier import verify_build_spec


def replay(worker, gd, trial, point, out, seed):
    entry=trial["entry"]
    spec=point["spec"]
    attrs=spec.get("attributeChoices",{})
    variants={k:v for k,v in attrs.items() if gd.nodes[int(k)].get("variantOptions")}
    spec["config"]={k:v for k,v in spec["config"].items()
                    if k in ("enemyIsBoss","enemyLevel","enemyDistance","enemyPhysicalReduction")}
    evidence={}
    r=verify_build_spec(worker,gd,spec,gd.find_gem(entry["main_skill"]),tier=BUDGET_TIERS[entry["budget_tier"]],
                        one_button=entry["one_button"],run_partner_ablation=bool(entry["combo_partner"] and not entry["one_button"]),
                        inspect_roundtrip_xml=True,inspection_evidence=evidence)
    errors=list(r.hard_violations)
    if not r.valid or not r.xml_roundtrip_checked or not r.xml_roundtrip_ok or r.dropped_nodes or r.dropped_slots:
        errors.append("invalid_or_lossy_roundtrip")
    if any(w.startswith("xml_roundtrip_dps_drift") for w in r.warnings):
        errors.append("xml_drift")
    if (spec.get("requireIndependentCharges") or entry.get("charge_setup")) and not r.charge_payment:
        errors.append("unpaid_cycle")
    imported=evidence.get("inspection",{}).get("allocatedVariants") or {}
    if any(imported.get(k)!=v for k,v in variants.items()):
        errors.append("missing_effect")
    score=[r.witnessed_effective_dps,r.total_ehp,(r.charge_payment or {}).get("life_overflow",0.)]
    if any(abs(a-b)>.001 for a,b in zip(score,point["score"],strict=True)):
        errors.append("score_drift")
    names=[o["name"] for k,v in variants.items() for o in gd.nodes[int(k)]["variantOptions"] if o["effectId"]==v]
    if not errors:
        (out/f"{seed}-{point['id']}.pob").write_text(encode_pob_code(evidence["xml"]),encoding="ascii")
    return dict(seed=seed,id=point["id"],effects=names,score=score,issues=errors)


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("trials",type=Path)
    p.add_argument("out",type=Path)
    args=p.parse_args()
    out=args.out.resolve()
    out.mkdir(parents=True,exist_ok=False)
    trials=sorted(args.trials.resolve().glob("[0-9]*.json"))
    rows=[]
    gd=load_game_data(auto_extract=False)
    with closing(PoBWorker()) as w:
        for f in trials:
            trial=load(f)
            choices=trial["discovery"]["dependencies"]["final_choices"]
            for point in choices["tradeoffs"]:
                if choices["attempts"][point["id"]]["status"]=="selected":
                    continue
                row=replay(w,gd,trial,point,out,f.stem)
                rows.append(row)
                print(row,flush=True)
    (out/"frontier.json").write_text(json.dumps(rows,indent=2)+"\n",encoding="utf8")
    raise SystemExit(int(not trials or any(r["issues"] for r in rows)))
