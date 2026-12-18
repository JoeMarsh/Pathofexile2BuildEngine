"""Cost-aware reference comparison and prioritisation. No generation code imports this module."""
from collections import Counter, defaultdict
from copy import deepcopy
import csv
import json
from pathlib import Path
from statistics import mean

from discovery_preferences import decision, classify, read_run
from discovery_diagnostics import digest
from audit_discovery import load


COMPONENTS = (("notables","keystones"), ("ascendancy","variants"),
              ("weapons","uniques"), ("supports","skills"))


def dump(path, data):
    path.write_text(json.dumps(data,indent=2,allow_nan=False)+"\n", encoding="utf8")


def table(path, rows):
    if not rows:
        path.write_text("",encoding="utf8")
        return
    with path.open("w",encoding="utf8",newline="") as stream:
        writer=csv.DictWriter(stream,fieldnames=list(rows[0]),lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def structural_match(row):
    """Compare the two builds without using prices, outcomes or the reference's DPS."""
    parts={}
    for title,keys in zip(("tree","asc","gear","links"),COMPONENTS):
        scores=[]
        for key in keys:
            denominator=int(row[key+"_reference"])+int(row[key+"_candidate"])
            if denominator:
                scores.append(2*int(row[key])/denominator)
        parts[title]=mean(scores) if scores else None
    return dict(player=row["reference"],character=row["name"],seed=str(row["seed"]),
                score=mean(v for v in parts.values() if v is not None),**parts,
                **{k:row[k] for k in row if k not in ("name","seed","reference")})


def match(row, market, tolerance):
    """Treat both unquoted and wholly empty baskets as incomparable."""
    a,b=(market[str(row[key])] for key in ("seed","reference"))
    price_a,price_b=a["subtotal"],b["subtotal"]
    gap=price_a/price_b-1 if price_a>0 and price_b>0 else None
    unknown=[v["unquoted_rares"]+v["unquoted_other"] for v in (a,b)]
    partial=bool(sum(unknown) or a["base_only"] or b["base_only"])
    matched=gap is not None and abs(gap)<=tolerance+1e-10
    status=("unknown" if gap is None else "outside" if not matched else
            "subtotal_only" if partial else "quoted_items")
    return dict(**structural_match(row),cost_band=status,gap=gap,engine_subtotal=price_a,
                player_subtotal=price_b,engine_unknown=unknown[0],player_unknown=unknown[1])


def choose(rows, *, structural_only=False):
    by_player=defaultdict(list)
    for row in rows:
        by_player[row["player"]].append(row)
    def priority(row):
        if structural_only:
            return -row["score"], int(row["seed"])
        inside=row["cost_band"] in ("subtotal_only","quoted_items")
        gap=abs(row["gap"]) if row["gap"] is not None else float("inf")
        return (not inside, -row["score"] if inside else gap, gap if inside else -row["score"], int(row["seed"]))
    return [min(group,key=priority) for _,group in sorted(by_player.items())]


def build_identity(spec):
    """Canonicalise order-insensitive lists only. Keep the actual rolls, sets and gem order."""
    data=deepcopy(spec)
    data["nodes"]=sorted(map(int,data["nodes"]))
    data["items"]=sorted(data["items"],key=lambda item:item["slot"])
    return digest(data)


def diversity(accepted,folder):
    variants=defaultdict(list)
    routes=[]
    for path in sorted(accepted.glob("[0-9]*.json")):
        t=load(path)
        key=build_identity(t["audit_spec"])
        variants[key].append(path.stem)
        dep=t["discovery"]["dependencies"]
        log=dep.get("nearby_notables",[])
        for r in log:
            if not r.get("added"):
                continue
            routes.append(dict(seed=path.stem,variant=key,target=r["target"],name=r["name"],
                               path_length=len(r["added"]),primary_only=r.get("weapon_set"),
                               refund=r.get("refund_policy","usual"),extra=r.get("route_rank"),
                               status=r["status"],paid_rank=r.get("paid_rank"),dps=r.get("dps"),
                               ehp=r.get("ehp"),removed=" ".join(map(str,r["removed"]))))
    dump(folder/"distinct.json",variants)
    table(folder/"routes.csv",routes)
    return dict(distinct=len(variants),slots=len(routes),paid=sum(r["dps"] is not None for r in routes),
                extra_paid=sum(r["extra"] is not None and r["dps"] is not None for r in routes),
                selected=sum(r["status"]=="selected" for r in routes),
                extra_selected=sum(r["status"]=="selected" and r["extra"] is not None for r in routes))


def selected_plan(full, best):
    """Choose one recurring goal per category per reference, never by resulting DPS."""
    selected=deepcopy(full)
    matches={(row["seed"],row["player"]) for row in best}
    recurrence=defaultdict(set)
    for pair in full["pairs"]:
        for g in pair["goals"]:
            recurrence[g["category"],g["label"]].add(pair["player"])
    def priority(g):
        return (-len(recurrence[g["category"],g["label"]]),g["label"],g["key"])
    selected["pairs"]=[p for p in selected["pairs"] if (p["seed"],p["player"]) in matches]
    if len(matches)!=len(selected["pairs"]):
        raise ValueError("Missing selected reference pair")
    keys=set()
    for pair in selected["pairs"]:
        groups=defaultdict(list)
        for g in pair["goals"]:
            groups[g["category"]].append(g)
        pair["goals"]=[min(group,key=priority) for group in groups.values()]
        keys.update(g["key"] for g in pair["goals"])
    selected["tasks"]={key:t for key,t in full["tasks"].items() if key in keys}
    return selected


def scope(goal, facts):
    # A name match or membership in a whole loadout is context, not a causal explanation.
    if not facts:
        return "unobserved"
    kind=goal["kind"]
    stages = {f["stage"] for f in facts}
    if stages == {"graph"}:
        return "graph_only"
    if stages <= {"rare_template", "magic_template", "offhand_layout", "base_rank"}:
        return "base_screen" if "base_rank" in stages else "synthesis_only"
    if kind in ("pair","item","utility_links","main_links"):
        return "component_or_inventory"
    for fact in facts:
        stage,result=fact["stage"],fact["result"]
        if stage=="nearby" and result in ("selected","lower_ehp","outscored","unverified"):
            return "route_trial"
        if stage in ("early","late","paid_links","spirit_trial"):
            return "trial"
        if stage=="after_setup" and fact.get("checks"):
            return "trial"
        if stage.startswith("screen_") and fact.get("test"):
            return "screen"
    if any(f["stage"]=="nearby" for f in facts):
        return "route_filter"
    if any(f["stage"] in ("partner","spirit_pool") or f["stage"].startswith("screen_") for f in facts):
        return "filter_or_sampling"
    return "component_or_inventory"


def history(trials, plan, out):
    saved={p.stem:load(p) for p in trials.glob("[0-9]*.json")}
    facts={k:decision(saved[t["seed"]],t["goal"]) for k,t in plan["tasks"].items()}
    rows=[]
    for pair in plan["pairs"]:
        for g in pair["goals"]:
            evidence=facts[g["key"]]
            task=plan["tasks"][g["key"]]
            rows.append(dict(seed=pair["seed"],player=pair["player"],category=g["category"],
                             label=g["label"],scope=scope(task["goal"],evidence),
                             stages=" | ".join(r["stage"]+" "+str(r["result"]) for r in evidence),
                             key=g["key"]))
    dump(out/"events.json",facts)
    table(out/"coverage.csv",rows)
    summary=Counter(row["scope"] for row in rows)
    per_category=defaultdict(Counter)
    for row in rows:
        per_category[row["category"]][row["scope"]]+=1
    dump(out/"coverage.json",dict(total=len(rows),counts=summary,by_category=per_category))
    return rows


def triage(out,rows,folder):
    plan,results=read_run(folder)
    selected={(p["seed"],p["player"],g["key"]) for p in plan["pairs"] for g in p["goals"]}
    issues=defaultdict(list)
    for row in rows:
        key=row["key"]
        probe=results.get(key,{})
        verdict=classify(probe)
        row["probe"]=verdict if probe else "untested"
        row["directly_sampled"]=(row["seed"],row["player"],key) in selected
        row["blocker"]=" | ".join(probe.get("errors",[]))
        row["delta_dps"]=probe.get("dps_delta")
        row["delta_ehp"]=probe.get("ehp_delta")
        if verdict=="review_alternative":
            reason="recheck gains and opportunity cost"
        elif verdict in ("blocked","error"):
            reason="isolate "+(row["blocker"].split(":")[0] or verdict)
        elif row["scope"]=="unobserved":
            reason="missing trace"
        elif row["scope"] == "graph_only":
            reason="missing utility trial"
        elif row["scope"] in ("synthesis_only", "base_screen"):
            reason="missing item roll comparison"
        elif row["scope"]=="component_or_inventory":
            reason="missing combination test"
        else:
            continue
        issues[reason,row["category"],row["label"]].append(row)
    table(out/"inventory.csv",rows)
    queue=[]
    for (reason,category,label),items in issues.items():
        queue.append(dict(action=reason,category=category,goal=label,
                          players=len({r["player"] for r in items}),seeds=len({r["seed"] for r in items}),
                          observed_probes=len({r["key"] for r in items if r["probe"]!="untested"}),
                          example=items[0]["key"]))
    queue.sort(key=lambda r:(-r["players"],-r["observed_probes"],-r["seeds"],r["goal"]))
    table(out/"investigate.csv",queue)
    return dict(comparisons=len(rows),probe_count=len(results),probe_status=Counter(t["status"] for t in results.values()),
                original_evidence=Counter(r["scope"] for r in rows),inventory=Counter(r["probe"] for r in rows))
