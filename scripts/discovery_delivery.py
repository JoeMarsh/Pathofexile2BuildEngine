"""Read-only post-search comparison. No reference data, no training or campaign writes."""
import argparse
from contextlib import closing
from copy import deepcopy
import csv
import hashlib
import json
from pathlib import Path

from discovery_evidence import environment
from poe2_engine.data_extractor import load_game_data
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.progression_skills import _skill_group
from poe2_engine.spell_delivery import energy_hosts, source_group, spell_screen

def digest(data):
    return hashlib.sha256(data).hexdigest()

def save(path, row):
    draft = path.with_suffix(".tmp")
    draft.write_text(json.dumps(row,indent=2,sort_keys=True,allow_nan=False)+"\n",encoding="utf-8")
    draft.replace(path)

def control(spec):
    result = deepcopy(spec)
    result["includeGroupWitness"] = True
    result["includeExports"] = False
    result["config"] = {k:v for k,v in spec["config"].items() if k.startswith("quest")}
    result["config"].update(enemyLevel=82,enemyIsBoss="Pinnacle",enemyDistance=10,multiplierRage=0)
    if result.get("mainSocketGroup",1)!=1:
        raise ValueError("Requires primary slot one")
    result["skills"][0].update(mainActiveSkill=1,pinMainActiveSkill=True)
    result["skills"][0]["gems"][0].pop("statSet",None)
    return result

def names(spec):
    return [g["gems"][0]["name"] for g in spec["skills"]]

def drivers(gd, base):
    """Choose one unlinked, repeatable projectile per element. No host input."""
    occupied = set(names(base))
    skip = {"meta","travel","channelling","minion","curse","buff","trigger","totem","payoff",
            "duration","sustained","conditional","detonator"}
    elements = {"fire","cold","lightning"}
    for gem in sorted(gd.active_gems,key=lambda x:(x.cast_time,x.name)):
        tags = set(gem.tags)
        if (gem.tier <= 0 or gem.from_item or gem.is_spirit or gem.cooldown or gem.cast_time<=0
                or gem.unlock_level>base["level"] or gem.name in occupied or tags & skip
                or not {"projectile","spell","repeatable"} <= tags or not elements & tags):
            continue
        elements -= tags
        yield gem

def driver_trial(host, direct, gem):
    # Reuse a group vacated by a reservation. No assumed extra active slots.
    if len(host["skills"]) >= len(direct["skills"]):
        return None
    trial=deepcopy(host)
    group=_skill_group(gem,trial["level"],"Driver")
    group.update(set1=True,set2=False,set3=False)
    trial["skills"].append(group)
    return trial

def evaluate(worker, spec, direct, extra=None):
    target=names(direct)[0]
    host=names(spec)[0]
    hosted=host!=target
    main=spec["skills"][0]
    row=dict(host=host if hosted else None,added=extra,displaced=sorted(set(names(direct)[1:])-set(names(spec))),
             links=[g["name"] for g in main["gems"]],issues=[])
    try:
        ev=worker.evaluate_spec(spec)
        if not ev.ok:
            raise ValueError(ev.error or "native_eval_failed")
        s=ev.stats
        witnesses=ev.group_witnesses
        row.update(active=ev.main_skill_name,spirit=s.spirit_unreserved,disabled=s.disabled_item_slots,
                   margins={k:getattr(s,k+"_val")-getattr(s,"req_"+k) for k in ("str","dex","int")},
                   source=s.trigger_source,rate=s.skill_trigger_rate,energy=s.trigger_energy_per_second,
                   need=s.trigger_max_energy,avg=s.average_damage,cost=s.mana_cost,regen=s.mana_regen,
                   pool=s.mana_unreserved,drain=s.effective_mana_drain_per_sec(),native=s.mana_per_second_cost)
        if ev.main_skill_name!=target or ev.active_weapon_set!=1:
            raise ValueError("wrong active or binding")
        if s.disabled_item_slots or min(row["margins"].values())<0 or s.spirit_unreserved<0:
            raise ValueError("equipment, attributes or Spirit")
        if hosted:
            driver=source_group(s,witnesses,ev.active_weapon_set)
            if not driver:
                raise ValueError("no independent source")
            row.update(driver=driver.gem_name,driver_cost=driver.mana_cost)
            if extra and driver.gem_name!=extra:
                raise ValueError("alternate driver not selected")
        for mode,options in (("alone",{}),("spam",dict(utilities=True)),
                             ("paced",dict(utilities=True,reserve=True)),
                             ("phased",dict(utilities=True,reserve=True,window=10,gap=6))):
            p=spell_screen(s,witnesses,hosted=hosted,weapon_set=ev.active_weapon_set,**options)
            p["payload_equivalent"]=p["paid_per_second"]*p["hits_per_use"]*s.average_damage
            row[mode]=p
    except ValueError as exc:
        row["issues"].append(str(exc))
    return row

def funded(row):
    return bool(not row["issues"] and row["paced"]["paid"] and not row["paced"]["failed"])

def diagnose(worker,gd,trial,task):
    if not trial.get("ok"):
        return dict(error=trial.get("error") or "generation failed",rows=[])
    entry=trial["entry"]
    if any(entry[k]!=task[k] for k in ("ascendancy_name","main_skill","playstyle")):
        raise ValueError("Trial identity mismatch")
    base=control(trial["audit_spec"])
    if names(base)[0]!=entry["main_skill"]:
        raise ValueError("Primary mismatch")
    choices=list(drivers(gd,base))
    rows=[evaluate(worker,base,base)]
    for host in energy_hosts(gd,base):
        result=evaluate(worker,host,base)
        rows.append(result)
        if funded(result) or "equipment, attributes or Spirit" in result["issues"]:
            continue
        # Hosts that require kills, incoming hits, dodge or minion deaths
        # cannot be tested with only player projectile drivers.
        desc=gd.find_gem(names(host)[0]).description.lower()
        if any(s in desc for s in ("you kill","is killed","damaged by enemy","you dodge")):
            continue
        for gem in choices:
            variant=driver_trial(host,base,gem)
            if variant:
                rows.append(evaluate(worker,variant,base,gem.name))
    return dict(original_verified=entry["verified"],estimate=entry["estimated_divines"],
                cap=task["max_divines_override"],candidate_drivers=[g.name for g in choices],rows=rows)

def summary(selected, output):
    records=[]
    for seed in selected:
        path=output/f"{seed}.json"
        if not path.exists():
            records.append(dict(seed=seed,status="pending"))
            continue
        data=json.loads(path.read_bytes())
        if not data["rows"]:
            records.append(dict(seed=seed,status=data["error"]))
        for r in data["rows"]:
            records.append(dict(seed=seed,status=" | ".join(r["issues"]) or ("funded" if funded(r) else "unfunded"),
                                generated_verified=data["original_verified"],estimate=data["estimate"],cap=data["cap"],
                                host=r["host"] or "direct",added=r["added"],driver=r.get("driver"),
                                displaced=" | ".join(r["displaced"]),source=r.get("source"),nominal=r.get("rate"),
                                cost=r.get("cost"),driver_cost=r.get("driver_cost"),spirit=r.get("spirit"),
                                **{k:r.get(k,{}).get("paid") for k in ("alone","spam","paced","phased")},
                                repeats=r.get("paced",{}).get("hits_per_use"),
                                equivalent=r.get("paced",{}).get("payload_equivalent")))
    with (output/"delivery.tmp").open("w",encoding="utf-8",newline="") as stream:
        writer=csv.DictWriter(stream,fieldnames=list(dict.fromkeys(k for r in records for k in r)))
        writer.writeheader()
        writer.writerows(records)
    (output/"delivery.tmp").replace(output/"delivery.csv")

def run(campaign, output):
    blind = campaign / "blind"
    if output == campaign or campaign in output.parents or output in campaign.parents:
        raise ValueError("Use an analysis directory separate from the campaign")
    plan = json.loads((blind / "plans.json").read_bytes())
    selected = plan["selected"]
    if not selected or len(set(selected)) != len(selected):
        raise ValueError("Invalid planned seeds")
    output.mkdir(parents=True, exist_ok=True)
    pin = dict(generation=json.loads((campaign / "environment.json").read_bytes()),
               diagnostic=environment(), script=digest(Path(__file__).read_bytes()),
               plans=digest((blind / "plans.json").read_bytes()))
    manifest = output / "manifest.json"
    if manifest.exists() and json.loads(manifest.read_bytes()) != pin:
        raise ValueError("Resume mismatch. Keep original results and choose a new output directory.")
    save(manifest, pin)
    gd = load_game_data(auto_extract=False)
    with closing(PoBWorker()) as worker:
        for seed in selected:
            src = blind / f"{seed}.json"
            dst = output / src.name
            raw = src.read_bytes()
            if dst.exists():
                if digest(raw) != json.loads(dst.read_bytes())["sha256"]:
                    raise ValueError(f"Trial changed for {seed}")
                continue
            result = diagnose(worker, gd, json.loads(raw), plan["tasks"][str(seed)])
            save(dst, dict(seed=seed, sha256=digest(raw), **result))
            print(seed, len(result["rows"]), sum(funded(r) for r in result["rows"]), flush=True)
    summary(selected, output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("campaign", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    run(args.campaign.resolve(), args.output.resolve())
