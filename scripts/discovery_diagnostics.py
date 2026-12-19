"""Build a durable, resumable ledger of all post-search interventions."""
import argparse
import csv
import hashlib
import json
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import traceback
import xml.etree.ElementTree as ET

from audit_discovery import load, reference, features, compare, active_set, enabled
from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import load_game_data
from poe2_engine.discovery_goals import assess, main_links, primary
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import decode_pob_code


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def grants(gd, target, name, sources):
    for node in sorted(gd.ascendancy_graphs[target["asc"]]):
        for effect in gd.nodes[node].get("variantOptions") or ():
            if ("Grants Skill: " + name in effect.get("stats", ()) and
                    target["variants"].get(str(node)) == effect["effectId"]):
                return dict(kind="grant", name=name, effect=effect["name"])
    for source in sources.get(name, []):
        if source in target["gear"]:
            return dict(kind="item_skill", name=name, gear={source:target["gear"][source]})
    return dict(kind="skill", name=name)


def source_slots(data):
    root = ET.fromstring(decode_pob_code(data["code"]))
    items = root.find("Items")
    active = next(g for g in items.findall("ItemSet") if g.get("id") == items.get("activeItemSet", "1"))
    slots = {s.get("itemId"):s.get("name") for s in active.findall("Slot")}
    result = defaultdict(list)
    for group in active_set(root.find("Skills"), "SkillSet").findall("Skill"):
        if not enabled(group):
            continue
        source = group.get("source", "")
        if len(group) and source.startswith("Item:"):
            result[group[0].get("nameSpec")].append(slots.get(source.split(":")[1]))
    return result


def provider_groups(player, gear):
    root = ET.fromstring(decode_pob_code(player["code"]))
    result = {}
    for group in active_set(root.find("Skills"), "SkillSet").findall("Skill"):
        if not len(group) or not enabled(group) or not enabled(group[0]):
            continue
        names = tuple(g.get("nameSpec") for g in group.findall("Gem") if enabled(g) and g.get("nameSpec"))
        slot = group.get("slot")
        if names and group.get("source") == "Default Attack" and slot in gear:
            result[names] = dict(gear={slot:gear[slot]}, slot=slot, gem_id=group[0].get("gemId"),
                                 sets=[i for i in range(1,4) if group.get(f"set{i}") != "false"])
    return result


def plan(gd, ours, target, skill, player, tree, bases):
    if target["asc"] != ours["asc"]:
        raise ValueError("Different ascendancy")
    a, b = [features(x, skill, tree, bases, {}) for x in (ours, target)]
    if a["primary"] not in (1, 2, 3) or b["primary"] not in (1, 2, 3):
        raise ValueError("Unsupported primary weapon set")
    active_set = b["primary"]
    cand_set = a["primary"]
    diff = compare(b, a)
    jobs = []
    def emit(category, label, **goal):
        jobs.append((category, label, goal))
    target_nodes = primary(target, active_set)
    for category in ("ascendancy","notables","keystones"):
        for name in sorted(b[category]-a[category]):
            n = next(int(n) for n in sorted(target_nodes) if tree.get(n,{}).get("name") == name and
                     bool(tree[n].get("ascendancyName")) == (category == "ascendancy"))
            if category == "ascendancy" and tree[str(n)].get("variantOptions"):
                opts = [o for o in tree[str(n)]["variantOptions"] if o["effectId"] == target["variants"].get(str(n))]
                if opts:
                    emit(category, name, kind="variant", name=opts[0]["name"], effect=opts[0]["name"])
                    continue
            emit(category, name, kind={"ascendancy":"ascendancy", "notables":"passive",
                                        "keystones":"keystone"}[category], name=name, node=n)
    for name in sorted(b["variants"]-a["variants"]):
        emit("variants", name, kind="variant", name=name, effect=name)
    for name in sorted(b["supports"]-a["supports"]):
        emit("supports", name, kind="support", name=name)
    if a["supports"] != b["supports"] and not target.get("delivery", {}).get("host"):
        # An entire hosted package cannot replace a direct skill's support links.
        emit("main_links", skill, kind="main_links", name=skill, links=main_links(target, skill, active_set))
    sources = source_slots(player)
    providers = provider_groups(player, target["gear"])
    def linked(name, links):
        provider = providers.get((name,*links))
        if provider:
            return dict(provider=provider)
        grant = grants(gd, target, name, sources)
        if grant["kind"] != "skill":
            return dict(provider=grant)
        return {}
    for name in sorted(b["skills"]-a["skills"]):
        candidates = [v for k,v in providers.items() if k[0] == name]
        if candidates:
            emit("skills", name, kind="skill", name=name, provider=candidates[0])
        else:
            emit("skills", name, **grants(gd, target, name, sources))
    for name in sorted(b["skills"]):
        if name == target.get("delivery", {}).get("host"):
            continue  # Hosted spells are not utility supports.
        variants = {tuple(g[1:]) for g, _ in target["groups"] if g[0] == name and len(g)>1}
        current = {tuple(g[1:]) for g, _ in ours["groups"] if g[0] == name}
        for links in sorted(variants-current):
            emit("utility_links", name, kind="utility_links", name=name, links=list(links), **linked(name,links))
    gear = target["gear"]
    suffix = {1: "", 2: " Swap", 3: " Set 3"}[active_set]
    hands = {k:gear[k] for k in (f"Weapon 1{suffix}", f"Weapon 2{suffix}") if k in gear}
    for name in sorted(b["weapons"]-a["weapons"]):
        emit("weapons", name, kind="pair", name="primary pair", gear=hands)
    if len(hands)==2:
        emit("primary_pair", "both primary weapons", kind="pair", name="primary pair", gear=hands)
    for slot, raw in sorted(gear.items()):
        lines = raw.splitlines()
        if len(lines)<2 or ours["gear"].get(slot)==raw:
            continue
        item = ("Jewel" if slot.startswith("Jewel ") else slot)+" "+lines[1]
        category = "swap" if slot.startswith("Weapon ") and slot not in hands else "uniques"
        if lines[0] != "Rarity: UNIQUE" or item not in b[category]-a[category]:
            category = "other_item"
        extra = {"belt":gear["Belt"]} if slot.startswith("Charm") and "Belt" in gear else {}
        emit(category, item, kind="item", name=item, gear={slot:raw}, **extra)
    for category in ("weapons","notables","ascendancy","variants","skills","supports","keystones","uniques","swap"):
        actual = {label for cat,label,_ in jobs if cat==category}
        missing = b[category] - a[category] - actual
        if missing:
            raise ValueError(f"Unaccounted differences in {category}: {missing}")
    diff["primary_ids_missing"] = sorted(map(int, target_nodes-primary(ours, cand_set)))
    diff["primary_ids_extra"] = sorted(map(int, primary(ours, cand_set)-target_nodes))
    diff["sets"] = {str(i): dict(missing=sorted(target["sets"].get(i,set())-ours["sets"].get(i,set())),
                                extra=sorted(ours["sets"].get(i,set())-target["sets"].get(i,set()))) for i in (1,2,3)}
    diff["extra_slots"] = sorted(set(ours["gear"])-set(gear))
    return diff, jobs


def fingerprints(trials, codes, refs):
    def hashes(paths):
        return {f.name:hashlib.sha256(f.read_bytes()).hexdigest() for f in sorted(paths)}
    root = Path(__file__).resolve().parents[1]
    return dict(exports=hashes(codes/(f.stem+".pob") for f in trials), references=hashes(refs.glob("*.json")),
                cache=hashes(CACHE_DIR/name for name in ("tree.json","bases.json","gems.json")),
                implementation=hashes([*list((root/"src"/"poe2_engine").glob("*.py")),
                                       root/"lua"/"engine_bridge.lua", Path(__file__),root/"scripts"/"audit_discovery.py"]))


def build_plan(trials, codes, refs, categories=()):
    gd = load_game_data(auto_extract=False)
    tree = load(CACHE_DIR/"tree.json")["nodes"]
    bases = {b["name"]:b["type"] for b in load(CACHE_DIR/"bases.json")["bases"]}
    players = {f.stem:load(f) for f in sorted(refs.glob("*.json"))}
    if not players:
        raise ValueError("No reference files")
    tasks, pairs = {}, []
    for f in trials:
        data = load(f)
        skill = data["entry"]["main_skill"]
        code = (codes / (f.stem+".pob")).read_text(encoding="ascii")
        ours = reference(dict(code=code),skill)
        if not data["entry"]["verified"] or main_links(ours,skill,features(ours,skill,tree,bases,{})["primary"]) != data["entry"]["supports"]:
            raise ValueError(f"Unverified or mismatched export {f.stem}")
        for pid, source in players.items():
            target = reference(source, skill)
            diff, jobs = plan(gd, ours, target, skill, source, tree, bases)
            pair = dict(seed=f.stem, player=pid, url=source["url"], differences=diff, goals=[])
            for category, label, goal in jobs:
                if categories and category not in categories and not (
                        "providers" in categories and ("provider" in goal or "belt" in goal)):
                    continue
                key = digest([f.stem,goal])[:24]
                tasks[key] = dict(seed=f.stem, goal=goal)
                pair["goals"].append(dict(category=category, label=label, key=key))
            pairs.append(pair)
    return dict(pairs=pairs, tasks=tasks, inputs={f.stem:digest(load(f)) for f in trials})

def initialise(trials, screen):
    global gd, worker, saved, quick
    gd = load_game_data(auto_extract=False)
    saved = {f.stem:load(f) for f in trials}
    quick = screen
    worker = PoBWorker()


def execute(job):
    key, obj = job
    try:
        result = assess(worker, gd, saved[obj["seed"]], obj["goal"], screen=quick)
    except Exception:
        result = dict(status="error", stage="exception", errors=[traceback.format_exc()])
    return key, result


def summarize(out, plan, records):
    rows = []
    for pair in plan["pairs"]:
        for g in pair["goals"]:
            result = records.get(g["key"], {})
            rows.append(dict(seed=pair["seed"], player=pair["player"], category=g["category"],
                             goal=g["label"], status=result.get("status","pending"),
                             stage=result.get("stage",""), reasons=" | ".join(result.get("errors", [])),
                             dps=result.get("dps"), delta_dps=result.get("dps_delta"),
                             ehp=result.get("ehp"), delta_ehp=result.get("ehp_delta"), key=g["key"]))
    if not rows:
        print("No changes requested.")
        return
    with (out/"ledger.csv").open("w",encoding="utf8",newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    print("Rows", Counter(r["status"] for r in rows), flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("trials","codes","refs","out"):
        p.add_argument(key, type=Path)
    p.add_argument("--workers", type=int, default=1)
    p.add_argument("--mode", choices=["paid","screen"], default="paid")
    p.add_argument("--prepare", action="store_true")
    p.add_argument("--report-only", action="store_true")
    p.add_argument("--retry-errors", action="store_true")
    p.add_argument("--limit", type=int)
    p.add_argument("--category", action="append", default=[])
    args = p.parse_args()
    trials = sorted(f.resolve() for f in args.trials.glob("[0-9]*.json"))
    if not trials or args.workers < 1:
        raise ValueError("Provide trial JSONs and at least one worker")
    out = args.out.resolve()
    out.mkdir(exist_ok=True, parents=True)
    manifest = out/"plan.json"
    if not manifest.exists():
        if args.report_only:
            p.error("No existing plan")
        plan = build_plan(trials, args.codes, args.refs, args.category)
        plan["fingerprints"] = fingerprints(trials, args.codes, args.refs)
        plan["categories"] = sorted(args.category)
        plan["mode"] = args.mode
        manifest.write_text(json.dumps(plan,indent=2)+"\n", encoding="utf8")
    else:
        plan = load(manifest)
        if plan["inputs"] != {f.stem:digest(load(f)) for f in trials} or args.mode != plan["mode"]:
            raise ValueError("Changed inputs or mode. Use a new output directory.")
        if not args.report_only and (plan.get("categories") != sorted(args.category)
                or plan.get("fingerprints") != fingerprints(trials,args.codes,args.refs)):
            raise ValueError("Changed or unpinned inputs. Use a new output directory.")
    journal = out/"records.jsonl"
    records = {}
    if journal.exists():
        with journal.open(encoding="utf8") as f:
            for line in f:
                key, result = json.loads(line)
                records[key] = result
    jobs = [(k,v) for k,v in plan["tasks"].items() if k not in records or
            (args.retry_errors and records[k]["status"]=="error")]
    print(len(plan["pairs"]), "pairs", len(plan["tasks"]), "distinct interventions", len(jobs),"pending",
          Counter(j["goal"]["kind"] for k,j in jobs), flush=True)
    if not args.prepare and not args.report_only and jobs:
        with journal.open("a",encoding="utf8") as fp, ProcessPoolExecutor(max_workers=args.workers,
                initializer=initialise,initargs=(trials,args.mode=="screen")) as pool:
            for key, result in pool.map(execute, jobs[:args.limit]):
                records[key]=result
                fp.write(json.dumps([key,result])+"\n")
                fp.flush()
                if len(records)%25==0 or result["status"]=="error":
                    print(len(records),key,result["status"],flush=True)
    summarize(out, plan, records)
    if any(r["status"]=="error" for r in records.values()):
        raise SystemExit(1)


if __name__=="__main__":
    main()
