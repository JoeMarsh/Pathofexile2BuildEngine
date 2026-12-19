"""Separate observed selection evidence from controlled changes to a finished build."""
import argparse
from collections import Counter
import csv
import json
from pathlib import Path

from audit_discovery import load
from poe2_engine.data_extractor import load_game_data


def _equipment(selection, goal):
    from poe2_engine.discovery_trace import item_snapshots

    synthesis = selection.get("synthesis") or {}
    for slot, raw in goal.get("gear", {}).items():
        target = item_snapshots([dict(slot=slot, raw=raw)]).get(slot)
        if not target:
            continue
        items = synthesis.get("items", {})
        initial = items.get(slot)
        final = selection.get("final_items", {}).get(slot)
        if not initial:
            if slot in ("Weapon 2", "Weapon 2 Swap") and slot.replace("2", "1") in items:
                yield dict(stage="offhand_layout", slot=slot, result="no_initial_offhand",
                           weapon=synthesis.get("weapon"), final=final, exact_roll_tested=False)
            continue
        if target["rarity"] == "MAGIC" and initial["rarity"] == "MAGIC":
            # Magic names include affixes. A different name proves no base ranking.
            yield dict(stage="magic_template", slot=slot, result="generated",
                       chosen=initial["name"], requested=target["name"],
                       final=final and final["name"], exact_roll_tested=False)
            continue
        if target["rarity"] != "RARE":
            continue
        base = target["base"]
        yield dict(stage="rare_template", slot=slot, result="same_base" if base == initial["base"] else "different_base",
                   target=target, generated=initial, final=final, tier=synthesis.get("tier"),
                   profile=synthesis.get("defence"), weapon=synthesis.get("weapon"), exact_roll_tested=False)
        for event in synthesis.get("bases", []):
            winner = event["winner"]
            ranks = event["scores"]
            if winner != initial["base"] or (base not in ranks and base not in event["filtered"]):
                continue
            yield dict(stage="base_rank", slot=slot, result=event["filtered"].get(base) or
                       ("selected_base" if base == winner else event["rule"]),
                       base=base, score=ranks.get(base), winner=winner, winner_score=ranks.get(winner),
                       preference=event.get("preference"), level_cap=event["level_cap"], exact_roll_tested=False)


def _components(discovery, selection, goal, primary):
    name, kind = goal["name"], goal["kind"]
    if kind in ("pair", "item"):
        yield from _equipment(selection, goal)
    if kind in ("skill", "item_skill", "grant", "utility_links"):
        route = selection.get("partner_routes", {}).get(name)
        if route:
            yield dict(stage="graph", result=route["status"], edges=route.get("edges", []))
        partner = selection.get("partner_links") or {}
        if kind == "utility_links" and partner.get("skill") == name:
            yield dict(stage="partner_links", result="screened_group", evidence=partner)
        delivery = selection.get("spell_delivery") or {}
        for trial in delivery.get("trials", []):
            if name in (trial.get("host"), trial.get("driver"), trial.get("added")):
                yield dict(stage="delivery", result=trial["status"], evidence=trial,
                           decision=delivery.get("decision"))
    if kind not in ("main_links", "support"):
        return
    wanted = [name] if kind == "support" else goal["links"]
    main = name if kind == "main_links" else primary
    for i, screen in enumerate(discovery.get("screens", [])):
        if main and screen["skill"] != main:
            continue
        for r in screen.get("stack", []):
            if r["support"] in wanted or r.get("replacing") in wanted:
                yield dict(stage="stack", screen=i, result=r["status"], evidence=r, chosen=screen["selected"], winner=screen.get("damage_winner"))
        for r in screen.get("budget_rejections", []):
            if set(wanted).intersection(r["supports"]):
                yield dict(stage="support_cost", screen=i, result="over_budget", evidence=r)
        for r in screen.get("mana_trials", []):
            if (name in r["links"] if kind == "support" else sorted(r["links"]) == sorted(wanted)):
                yield dict(stage="mana", screen=i, result="error" if "error" in r else "evaluated",
                           evidence=r, decision=screen.get("mana_decision"))
        if kind == "main_links":
            for link in wanted:
                if link in screen["damage"] or link in screen["exclusions"]:
                    yield dict(stage="link_component", screen=i, result=screen["exclusions"].get(link, "screened"),
                               support=link, test=screen["damage"].get(link), chosen=screen["selected"])
    for branch, check in selection.get("rescores", {}).items():
        names = set(check.get("exclusions", {})).union(check.get("selected", []), check.get("incumbent", []))
        if names.intersection(wanted):
            yield dict(stage="rescore", result=check.get("decision", branch), branch=branch, evidence=check)
    comparison = discovery.get("refresh_comparison") or {}
    arms = [comparison.get(key, {}) for key in ("refresh", "reserve")]
    if comparison.get("winner") and any(set(wanted).intersection(arm["links"]) for arm in arms):
        yield dict(stage="refresh", result=comparison["winner"], reason=comparison["reason"],
                   refresh=arms[0], reserve=arms[1])


def decision(trial, goal):
    """The historical search may have used a very different intermediate build."""
    discovery = trial.get("discovery", {})
    dep = discovery.get("dependencies", trial)
    selection = discovery.get("selection") or {}
    name, kind = goal["name"], goal["kind"]
    facts = list(_components(discovery, selection, goal, trial.get("entry", {}).get("main_skill")))
    if kind=="utility_links":
        for r in dep.get("setup_links",[]):
            if r["producer"]==name and r["added"] in goal["links"]:
                facts.append(dict(stage="individual_setup_link",result=r["status"],evidence=r))
    if kind in ("skill","item_skill","grant","utility_links"):
        if name in selection.get("partner_pool",[]):
            state = ("shield_filtered" if name not in selection["partner_eligible"] else
                     "sampled" if name==selection["partner_pick"] else "not_sampled")
            facts.append(dict(stage="partner",result=state,winner=selection["partner_pick"],
                              eligible=selection["partner_eligible"],parent=selection.get("partner_parent")))
        spirit=selection.get("spirit",{})
        if name in selection.get("initial_spirit",[]):
            facts.append(dict(stage="initial_spirit",result="included",cap=selection["spirit_cap"]))
        if name in spirit.get("pool",[]):
            status="eligible" if name in spirit["eligible"] else "filtered_or_capped"
            facts.append(dict(stage="spirit_pool",result=status,limit=spirit["limit"]))
        for r in spirit.get("trials",[]):
            if name in r["candidate"] and name not in r["previous"]:
                facts.append(dict(stage="spirit_trial",result=r["status"],evidence=r))
        for group in selection.get("initial_utilities",[]):
            if group and group[0]==name:
                status="included" if kind!="utility_links" or group[1:]==goal["links"] else "different_links"
                facts.append(dict(stage="initial_utility",result=status,chosen=group))
    if kind=="main_links":
        for i,s in enumerate(discovery.get("screens",[])):
            if s["skill"]==name and sorted(s.get("selected",[]))==sorted(goal["links"]):
                facts.append(dict(stage=f"screen_{i}",result="full_set_selected",chosen=s["selected"]))
    if kind in ("variant", "ascendancy"):
        for label, stage in (("early",dep), ("late",dep.get("final_choices", {}))):
            attempts = stage.get("attempts", [])
            for r in attempts:
                if (r.get("variant") == name if kind=="variant" else r["new"]==goal["node"]):
                    selected = next((v for v in attempts if v["status"]=="selected"), {})
                    facts.append(dict(stage=label, result=r["status"], id=r["id"], reasons=r.get("reasons",[]),
                                      parent=r.get("parent"), defence=r.get("defence"),
                                      floor=stage.get("baseline_ehp"), candidate_dps=r.get("dps"),
                                      candidate_ehp=r.get("ehp"), overflow=r.get("life_overflow"),
                                      winner=selected.get("variant") or selected.get("choice","incumbent"),
                                      winner_id=selected.get("id"),
                                      winner_dps=selected.get("dps",stage.get("baseline_dps")),
                                      winner_ehp=selected.get("ehp",stage.get("baseline_ehp"))))
    if kind=="support":
        for i, s in enumerate(discovery.get("screens",[])):
            if s["skill"] != trial["entry"]["main_skill"]:
                continue
            test = s["damage"].get(name)
            if name in s["selected"]:
                state = "chosen_then_replaced"
            elif name in s["exclusions"]:
                state = "excluded"
            elif test and "error" in test:
                state = "screen_error"
            elif test:
                state = "screen_passed" if test["passed"] else "screen_failed"
            elif name not in s["pool"]:
                state = "outside_pool"
            elif name not in s["shortlist"]:
                state = "outside_shortlist"
            else:
                state = "shortlisted_only"
            facts.append(dict(stage=f"screen_{i}",result=state,reason=s["exclusions"].get(name),
                              baseline=s["baseline"], test=test, chosen=s["selected"]))
        def support_winner(attempts):
            return next(({k:r.get(k) for k in ("support","replacing","dps","baseline","price")}
                         for r in attempts if r.get("reason")=="selected"),None)
        paid = dep.get("paid_links",[])
        for r in paid:
            if r.get("support")==name:
                facts.append(dict(stage="paid_links",result=r.get("reason"),candidate_dps=r.get("dps"),
                                  replacing=r.get("replacing"),baseline=r.get("baseline"),issues=r.get("issues"),
                                  winner=support_winner(paid)))
        rescreen = dep.get("setup_rescreen",{})
        if rescreen:
            ranked = [(i,r) for i,r in enumerate(rescreen["ranks"],1) if r["support"]==name]
            checks = [r for r in dep["setup_rechecks"] if r["support"]==name]
            status = ("outside_pool" if name not in rescreen["pool"] else
                      "no_positive_screen_recorded" if not ranked else "outside_paid_shortlist")
            winner = next((r for r in checks if r["reason"]=="selected"),None)
            facts.append(dict(stage="after_setup",result="selected" if winner else checks[0]["reason"] if checks else status,
                              ranking=ranked,checks=checks,limit=rescreen["limit"],
                              winner=support_winner(dep["setup_rechecks"])))
    if kind in ("passive","keystone"):
        for r in dep.get("nearby_notables", []):
            if r.get("target")==goal["node"]:
                facts.append(dict(stage="nearby",result=r.get("status"),evidence=r))
    if kind in ("passive","keystone","ascendancy"):
        for stage in ("tree","polish"):
            trials=[(i,r) for i,r in enumerate(selection.get(stage,[])) if goal["node"] in r["nodes"]]
            if trials:
                best=max(trials,key=lambda entry:entry[1]["objective"])
                facts.append(dict(stage=stage,result="evaluated_in_combination",count=len(trials),
                                  best_index=best[0],best_objective=best[1]["objective"]))
    if kind in ("pair","item"):
        # An item name alone cannot show the same roll, slot or pair was compared.
        for slot,raw in goal.get("gear",{}).items():
            item = raw.splitlines()[1]
            unique=selection.get("uniques",{})
            if raw.startswith("Rarity: UNIQUE") and len(raw.splitlines())>2:
                base=raw.splitlines()[2]
                for event in unique.get("filters",[]):
                    if (event["name"],event["base"])!=(item,base):
                        continue
                    result=event["status"]
                    batch=unique.get("batch",{}).get(item,{})
                    if result=="submitted":
                        result=batch.get("rejected") or ("on_shortlist" if item in unique.get("single",[]) else
                               "outside_shortlist" if "score" in batch else "no_score_recorded")
                    facts.append(dict(stage="unique_screen",result=result,slot=slot,filter=event,batch=batch))
                for check in unique.get("trials",[]):
                    if check["name"]==item and check["base"]==base:
                        facts.append(dict(stage="unique_swap",result=check["status"],evidence=check))
            pair = dep.get("paired_weapon") or {}
            if pair.get("name")==item and slot==pair.get("slot"):
                facts.append(dict(stage="same_name_second_copy",result=pair.get("reason") or pair.get("status"),
                                  price=pair.get("price"), dps=pair.get("dps"), ehp=pair.get("ehp")))
            for r in dep.get("socket_jewels",[]):
                if slot.startswith("Jewel ") and r.get("name")==item:
                    facts.append(dict(stage="same_name_jewel",result=r.get("status"),evidence=r))
    return facts


def displaced(gd, trial, goal, trace):
    spec = trial["audit_spec"]
    items = {i["slot"]:i["raw"] for i in spec["items"]}
    items.update({"Jewel "+k:v for k,v in (spec.get("socketJewels") or {}).items()})
    gear = dict(goal.get("gear",goal.get("provider",{}).get("gear",{})))
    if trace.get("belt_added"):
        gear["Belt"] = goal["belt"]
    path = trace.get("path",{})
    before, after = [], []
    for slot, raw in gear.items():
        if slot.startswith("Jewel "):
            slot = "Jewel " + trace.get("socket","unassigned")
        before.append(slot+" "+(items[slot].splitlines()[1] if slot in items else "empty"))
        after.append(slot+" "+raw.splitlines()[1])
    if path.get("previous"):
        before.append(path["previous"])
    if trace.get("replaced"):
        before.append(trace["replaced"])
    if goal["kind"]=="main_links":
        before += trial["entry"]["supports"]
    if goal["kind"]=="utility_links":
        for group in spec["skills"]:
            if group["gems"][0]["name"]==goal["name"]:
                before.append(" + ".join(g["name"] for g in group["gems"]))
    if not goal.get("gear"):
        after.append(" + ".join([goal["name"],*goal.get("links",[])]))
    if path.get("attempts"):
        attempt = path["attempts"][-1]
        for n,label in zip(attempt["refund"],attempt["refunded_names"]):
            choice = spec.get("attributeChoices",{}).get(str(n))
            effect = next((v["name"] for v in gd.nodes[int(n)].get("variantOptions") or []
                           if v["effectId"]==choice),None)
            before.append(label+" / "+effect if effect else label)
        after += attempt["added_names"]
    def nodes(ids):
        return [gd.nodes[int(n)]["name"]+" ("+str(n)+")" for n in ids]
    for change in (trace, trace.get("permission", {})):
        before += nodes(change.get("removed",[]))
        after += nodes(change.get("added",[]))
    if trace.get("refunded"):
        ref = trace["refunded"]
        before += nodes(ref if isinstance(ref, list) else [ref])
    before.extend(trace.get("evicted",[]))
    return " | ".join(before) or "no direct replacement recorded", " | ".join(after)


def classify(trace):
    if trace.get("status") != "verified":
        return trace.get("status","pending")
    x,y = trace["dps_delta"],trace["ehp_delta"]
    if x==y==0:
        return "same_measured_values"
    if x>=0 and y>=0:
        return "review_alternative"
    if x<=0 and y<=0:
        return "incumbent_ahead"
    return "tradeoff"


def read_run(path):
    plan = load(path/"plan.json")
    records = {}
    if (path/"records.jsonl").exists():
        with (path/"records.jsonl").open(encoding="utf8") as f:
            for line in f:
                k,r = json.loads(line)
                records[k]=r
    return plan,records


def trace_only(trials, directory, out):
    """Read the original decisions without claiming a new intervention."""
    from discovery_diagnostics import digest
    plan=load(directory/"plan.json")
    saved={f.stem:load(f) for f in trials.glob("[0-9]*.json")}
    if plan["inputs"] != {k:digest(v) for k,v in saved.items()}:
        raise ValueError("Trace and plan must describe identical trials")
    out.mkdir(parents=True,exist_ok=True)
    facts={}
    for k,t in plan["tasks"].items():
        facts[k]=decision(saved[t["seed"]],t["goal"])
    (out/"decisions.json").write_text(json.dumps(facts,indent=2)+"\n",encoding="utf8")
    counts=Counter()
    with (out/"search.csv").open("w",encoding="utf8",newline="") as f:
        w=csv.writer(f,lineterminator="\n")
        w.writerow(["seed","player","category","goal","observed","key"])
        for pair in plan["pairs"]:
            for g in pair["goals"]:
                evidence=facts[g["key"]]
                observed=" | ".join(f"{r['stage']} {r['result']}" for r in evidence) or "unobserved"
                counts["recorded" if evidence else "unobserved"]+=1
                w.writerow([pair["seed"],pair["player"],g["category"],g["label"],observed,g["key"]])
    print(counts)


def assemble(trials, folders, out, prices=None):
    gd=load_game_data(auto_extract=False)
    saved = {f.stem:load(f) for f in trials.glob("[0-9]*.json")}
    from discovery_diagnostics import digest
    rows, details = {}, {}
    for directory in folders:
        plan,records=read_run(directory)
        if plan["inputs"] != {k:digest(v) for k,v in saved.items()} or plan["mode"]!="paid":
            raise ValueError("Use paid interventions and the matching frozen trial set")
        for pair in plan["pairs"]:
            seed,player=pair["seed"],pair["player"]
            trial = saved[seed]
            entry = trial["entry"]
            counts=Counter()
            for g in pair["goals"]:
                key=g["key"]
                goal=plan["tasks"][key]["goal"]
                category=g["category"]
                identity=(seed,player,category,g["label"],tuple(goal.get("links",())),tuple(goal.get("gear",{})))
                counts[identity]+=1
                identity+= (counts[identity],)
                if len(folders)>1 and directory!=folders[0] and identity not in rows:
                    raise ValueError(f"Unmatched override {identity}")
                t=records.get(key,{})
                prior=rows.get(identity,{})
                before,after=displaced(gd,trial,goal,t)
                evidence=decision(trial,goal)
                details[key]=evidence
                original=trial["verification"].get("charge_payment") or {}
                payment=t.get("payment") or {}
                def cost(person):
                    slots=set(goal.get("gear",goal.get("provider",{}).get("gear",{})))
                    if t.get("belt_added"):
                        slots.add("Belt")
                    return " | ".join(f"{r['slot']} {r['status']} {r['divines']}" for r in
                                      (prices or {}).get(person,{}).get("rows",[]) if r["slot"] in slots)
                rows[identity]=dict(seed=seed,player=player,category=category,goal=g["label"],
                    preferred=before,alternative=after,
                    observed=" | ".join(f"{r['stage']} {r['result']}" for r in evidence) or "unobserved",
                    status=t.get("status","pending"),stage=t.get("stage",""),reason=" | ".join(t.get("errors",[])),
                    preferred_dps=entry["effective_dps"],alternative_dps=t.get("dps"),delta_dps=t.get("dps_delta"),
                    preferred_ehp=entry["total_ehp"],alternative_ehp=t.get("ehp"),delta_ehp=t.get("ehp_delta"),
                    preferred_surplus=original.get("life_overflow"),alternative_surplus=payment.get("life_overflow"),
                    preferred_period=original.get("period"),alternative_period=payment.get("period"),
                    preferred_quotes=cost(seed),reference_quotes=cost(player),comparison=classify(t),
                    source=directory.name,key=key,original_key=prior.get("key"),original_status=prior.get("status"))
    out.mkdir(parents=True,exist_ok=True)
    if not rows:
        raise ValueError("No planned differences")
    with (out/"preferences.csv").open("w",encoding="utf8",newline="") as f:
        w=csv.DictWriter(f,fieldnames=list(next(iter(rows.values()))),lineterminator="\n")
        w.writeheader()
        w.writerows(rows.values())
    (out/"decisions.json").write_text(json.dumps(details,indent=2)+"\n",encoding="utf8")
    totals={k:Counter(r[k] for r in rows.values()) for k in ("status","comparison","category")}
    totals["unobserved"]=sum(r["observed"]=="unobserved" for r in rows.values())
    totals["blockers"]=Counter(r["reason"].split(":")[0] for r in rows.values() if r["status"]=="blocked")
    totals["unique"]=len({r["key"] for r in rows.values()})
    totals["recovered"]=sum(r["original_status"]=="blocked" and r["status"]=="verified" for r in rows.values())
    (out/"summary.json").write_text(json.dumps(totals,indent=2)+"\n",encoding="utf8")
    print(totals["comparison"],totals["unobserved"],"without selection trace")
    return not any(k in totals["status"] for k in ("pending","error"))


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("trials",type=Path)
    p.add_argument("out",type=Path)
    p.add_argument("runs",nargs="+",type=Path,help="Full run, followed by any narrower reruns in order")
    p.add_argument("--market",type=Path)
    p.add_argument("--trace-only",action="store_true")
    a=p.parse_args()
    if a.trace_only:
        if len(a.runs)!=1:
            p.error("Provide one plan to inspect")
        trace_only(a.trials,a.runs[0],a.out)
        raise SystemExit(0)
    raise SystemExit(int(not assemble(a.trials,a.runs,a.out,load(a.market) if a.market else None)))
