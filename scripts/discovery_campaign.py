"""Run one local blind benchmark followed by individual reference diagnostics."""
import argparse
import csv
from contextlib import closing
from hashlib import sha256
import os
from pathlib import Path
import subprocess
import sys

from audit_discovery import load
from discovery_benchmark import choose, diversity, dump, history, match, selected_plan, structural_match, table, triage
from discovery_diagnostics import build_plan, fingerprints
from discovery_gate import require, state
from discovery_search import load_ceilings
from discovery_preferences import assemble
from poe2_engine.affix_witness import audit_generated_rare_items
from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.tree_recovery import tree_issues
from verify_recovery_archive import check

SCRIPTS = Path(__file__).resolve().parent


def run_script(folder, name, *args, allow_warning=False):
    with (folder/(name+".log")).open("w",encoding="utf8") as log:
        proc=subprocess.run([sys.executable,str(SCRIPTS/(name+".py")),*map(str,args)],
                            stdout=log,stderr=subprocess.STDOUT)
    if proc.returncode and not (allow_warning and proc.returncode==1):
        raise RuntimeError(f"Check {folder/name}.log")
    return proc.returncode


def validate_plan(args, plan, economy):
    expected=set(range(args.seed,args.seed+args.count))
    require(len(plan["selected"])==args.count and set(plan["selected"])==expected,
            "Incomplete, duplicate or wrong seed window")
    caps = load_ceilings(getattr(args, "ceilings", None), args.seed, args.count, args.budget)
    for seed in expected:
        t=plan["tasks"][str(seed)]
        require((t["ascendancy_name"],t["main_skill"],t["playstyle"],t["seed"],t["max_divines_override"])==
                (args.ascendancy,args.skill,args.mode,seed,caps[seed]),"Unmatched identity or budget")
        require(t["economy"]==economy.to_dict() and t.get("discovery_trace") and t.get("dependency_search")
                and not any(t.get(k) for k in ("parent","blueprint","crossover_donor_nodes")),
                "Different market, inherited build or untraced search")
        require((t["tree_iterations"],t["audit_map_runs"],t["budget_name"])==(12,6,"endgame"),
                "Unmatched search budget")


def archive_issues(row):
    reasons=list(row["issues"])
    reasons.extend(k for k in ("links","bindings","nodes","sockets","xml") if not row[k])
    if row["changed_slots"]:
        reasons.append("changed_items")
    if row["dps"]!=row["original"] or any(x.startswith("xml_roundtrip_dps_drift") for x in row["warnings"]):
        reasons.append("dps_drift")
    if row["needs_payment"] and (not row["payment"] or row["payment"].get("error")):
        reasons.append("payment_missing")
    return reasons


def verify(folder, plan, economy, budget, *, unlimited=False):
    raw=folder/"blind"
    accepted=folder/"accepted"
    codes=folder/"codes"
    for path in (accepted,codes):
        path.mkdir(exist_ok=True)
    results, passed,archives={},[],[]
    bases={b["name"]:b for b in load(CACHE_DIR/"bases.json")["bases"]}
    files=[raw/f"{seed}.json" for seed in plan["selected"]]
    require(all(f.is_file() for f in files),"Blind trial files incomplete")
    gd=load_game_data(auto_extract=False)
    with closing(PoBWorker()) as worker:
        for f in files:
            trial=load(f)
            e=trial.get("entry") or {}
            issues=results[f.stem]=[]
            if not trial.get("ok") or not e.get("verified"):
                issues.extend(e.get("verification_violations") or [trial.get("error") or "invalid"])
            elif not unlimited and e["estimated_divines"]>plan["tasks"][f.stem]["max_divines_override"]+1e-8:
                issues.append("over_budget")
            else:
                issues.extend(tree_issues(gd,trial["audit_spec"]))
                rolls=audit_generated_rare_items(trial["audit_spec"],bases,include_veiled=True)
                if any(not item["witness"] for item in rolls):
                    issues.append("missing_affix_witness")
                row=check(worker,gd,economy,f,codes,as_saved=True)
                row["rolls"]=rolls
                archives.append(row)
                issues.extend(archive_issues(row))
            if not issues:
                passed.append(int(f.stem))
                (accepted/f.name).write_bytes(f.read_bytes())
            dump(folder/"outcomes.json",results)
            dump(codes/"archive.json",archives)
            print(f.stem,issues or "verified",flush=True)
    require(passed,"All trials failed. Inspect outcomes.json")
    require({int(f.stem) for f in accepted.glob("[0-9]*.json")}==set(passed),"Stale accepted trials")
    dump(accepted/"plans.json",dict(plan,selected=passed,tasks={str(k):plan["tasks"][str(k)] for k in passed}))
    run_script(folder,"gap_codes",accepted,codes)
    return passed


def assigned_comparisons(rows, players, seed, count, per_player):
    """Keep contiguous preassigned seed blocks even when an earlier trial failed."""
    if not per_player:
        return rows
    if per_player < 1 or len(players) * per_player != count:
        raise ValueError("Expected one fixed seed block per reference")
    names = [path.stem for path in sorted(players)]
    result = []
    for row in rows:
        index = int(row["seed"]) - seed
        if not 0 <= index < count:
            raise ValueError("Comparison outside the seed window")
        if row["player"] == names[index // per_player]:
            result.append(row)
    return result


def review(args):
    folder,prices=args.run,args.prices
    plan=load(folder/"blind"/"plans.json")
    econ=EconomySnapshot.from_dict(load(prices))
    validate_plan(args,plan,econ)
    require(load(folder/"environment.json")==state(prices),"Engine, Preview, environment or prices changed")
    passed=verify(folder,plan,econ,args.budget)
    summary=compare(folder,args.references,args.skill,plan,passed,args.probe_workers,
                    prices=prices,band=args.band,per_reference=args.per_reference,seed=args.seed,count=args.count)
    require(state(prices)==load(folder/"environment.json"),"Input drift during validation")
    dump(folder/"summary.json",summary)
    print(summary,flush=True)


def compare(folder, refs, skill, plan, passed, probe_workers, *, prices=None, band=None,
            per_reference=None, seed=None, count=None):
    raw,accepted,codes=folder/"blind",folder/"accepted",folder/"codes"
    stats=diversity(accepted,folder)
    # References first enter here, after the entire frozen search and reconstruction.
    players=sorted(refs.glob("*.json"))
    require(players,"No references")
    manifest=dict(refs={p.name:sha256(p.read_bytes()).hexdigest() for p in players},
                  trials={p.name:sha256(p.read_bytes()).hexdigest() for p in raw.glob("[0-9]*.json")},
                  band=band)
    if per_reference:
        manifest["per_reference"]=per_reference
    pin=folder/"comparison-inputs.json"
    if pin.exists():
        require(load(pin)==manifest,"Changed comparison inputs")
    else:
        dump(pin,manifest)
    warning=run_script(folder,"discovery_import",skill,refs,folder/"sources.json",allow_warning=True)
    sources=load(folder/"sources.json")
    require(set(sources)=={f.stem for f in players},"Incomplete reference audit")
    run_script(folder,"gap_matrix",refs,codes,folder/"matrix.csv")
    run_script(folder,"gap_code_comparison",codes,refs,folder/"differences.csv")
    market=None
    if prices is not None:
        run_script(folder,"market_appraisal",prices,folder/"market.json","--skill",skill,
                   "--files",*players,*(codes/f"{i}.pob" for i in passed))
        market=load(folder/"market.json")
    with (folder/"matrix.csv").open(encoding="utf8",newline="") as stream:
        comparisons=[structural_match(r) if market is None else match(r,market,band)
                     for r in csv.DictReader(stream)]
    require(len(comparisons)==len(players)*len(passed),"Incomplete comparisons")
    paired=assigned_comparisons(comparisons,players,seed,count,per_reference)
    if per_reference:
        require(len(paired)==len(passed),"Incomplete assigned pairs")
        table(folder/"assigned.csv",paired)
    best=choose(paired,structural_only=market is None)
    table(folder/"comparisons.csv",comparisons)
    table(folder/"best.csv",best)
    files=sorted(accepted.glob("[0-9]*.json"))
    full=build_plan(files,codes,refs)
    full.update(mode="paid",categories=[],fingerprints=fingerprints(files,codes,refs))
    dump(folder/"inventory-plan.json",full)
    rows=history(accepted,full,folder)
    sample=selected_plan(full,best)
    out=folder/"sample"
    out.mkdir(exist_ok=True)
    pin=out/"plan.json"
    if pin.exists():
        require(load(pin)==sample,"Changed diagnostic plan")
    else:
        dump(pin,sample)
    if sample["tasks"]:
        run_script(folder,"discovery_diagnostics",accepted,codes,refs,out,"--workers",probe_workers)
        require(assemble(accepted,[out],out,market),"Unfinished sampled interventions")
    summary=triage(folder,rows,out)
    summary.update(planned=len(plan["selected"]),verified=len(passed),sources=len(players),search=stats,
                   source_warnings=bool(warning))
    if market is not None:
        summary["in_band"]=sum(r["cost_band"] in ("subtotal_only","quoted_items") for r in best)
    return summary


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("ascendancy")
    p.add_argument("skill")
    for key in ("prices","references","run"):
        p.add_argument(key,type=lambda s:Path(s).resolve())
    p.add_argument("--seed",type=int,required=True)
    p.add_argument("--count",type=int,default=20)
    pricing=p.add_mutually_exclusive_group(required=True)
    pricing.add_argument("--budget",type=float)
    pricing.add_argument("--ceilings",type=Path,help="Frozen numeric cap for each seed in order, as a JSON list")
    p.add_argument("--per-reference",type=int,help="Compare each sorted player only with this many consecutive seeds")
    p.add_argument("--band",type=float,default=.25)
    p.add_argument("--mode",choices=("softcore","hardcore"),default="softcore")
    p.add_argument("--workers",type=int,default=2)
    p.add_argument("--probe-workers",type=int,default=1)
    p.add_argument("--resume",action="store_true",help="Review a completed pinned search without regenerating")
    a=p.parse_args()
    require(os.environ.get("PYTHONHASHSEED")=="0","Set PYTHONHASHSEED=0 before starting Python")
    require(a.seed>=0 and min(a.count,a.workers,a.probe_workers)>0 and (a.budget is None or a.budget>0) and 0<=a.band<=1,"Invalid options")
    if a.per_reference is not None:
        require(a.per_reference>0 and a.count%a.per_reference==0,"Invalid seed block size")
    caps=load_ceilings(a.ceilings,a.seed,a.count,a.budget)
    if a.ceilings and a.resume:
        require(load(a.run/"ceilings.json")==list(caps.values()),"Budget schedule changed")
    if not a.resume:
        run=a.run
        run.mkdir(parents=True,exist_ok=False)
        dump(run/"environment.json",state(a.prices))
        if a.ceilings:
            dump(run/"ceilings.json",list(caps.values()))
        pricing_args=("--ceilings",run/"ceilings.json") if a.ceilings else ("--budget",a.budget)
        run_script(run,"discovery_search",a.ascendancy,a.skill,a.prices,run/"blind","--seed",a.seed,
                   "--starts",a.count,"--per-layout",a.count,"--workers",a.workers,"--scaling",
                   "--mode",a.mode,*pricing_args)
    review(a)


if __name__=="__main__":
    main()
