"""Round trip player allocations without crediting rotation conditions from imported XML."""
import argparse
from collections import Counter
from contextlib import closing
import json
from pathlib import Path
from xml.etree import ElementTree as ET

from audit_discovery import reference, load, active_set, enabled
from gap_tree import breakdown
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import decode_pob_code, encode_pob_code
from poe2_engine.data_extractor import load_game_data
from poe2_engine.rotation_import import _seed


def captured_minions(root):
    """Match captured identities to enabled links, including duplicate groups."""
    result = Counter()
    for group in active_set(root.find("Skills"), "SkillSet").findall("Skill"):
        primary = group.find("Gem")
        if primary is None or not enabled(group) or not enabled(primary):
            continue
        if primary.get("skillId") not in {"SummonSpectrePlayer", "SummonBeastPlayer"}:
            continue
        links = tuple(g.get("gemId") or g.get("nameSpec", "") for g in group.findall("Gem") if enabled(g))
        result[(links, primary.get("skillMinion") or "")] += 1
    return result


def audit(worker, gd, data, skill):
    before = reference(data, skill)
    doc = ET.fromstring(decode_pob_code(data["code"]))
    selected = before["delivery"]
    groups = active_set(doc.find("Skills"), "SkillSet").findall("Skill")
    for pos, group in enumerate(groups, 1):
        names = [g.get("nameSpec") for g in group.findall("Gem") if enabled(g) and g.get("nameSpec")]
        sets = [i for i in (1, 2, 3) if group.get(f"set{i}") != "false"]
        if not (enabled(group) and names and enabled(group[0]) and sets == selected["sets"]):
            continue
        if names[0] != (selected["host"] or skill) or skill not in names:
            continue
        if len(names) == len(selected["active"]) + len(selected["links"]):
            doc.find("Build").set("mainSocketGroup", str(pos))
            break
    else:
        raise ValueError("Selected skill group missing")
    spec = _seed(gd, doc)
    if selected["host"]:
        spec["skills"][0].update(mainActiveSkill=selected["index"], pinMainActiveSkill=True)
    original = breakdown(gd, gd.find_class(spec["classId"]).start_node_id, before)[0]
    result = dict(url=data["url"], level=before["level"], original=original)
    ev = worker.evaluate_spec(spec)
    if not ev.ok or not ev.pob_xml:
        return dict(result, error=ev.error or "missing_xml")
    after = reference(dict(code=encode_pob_code(ev.pob_xml)), skill)
    captures = captured_minions(doc)
    restored = captured_minions(ET.fromstring(ev.pob_xml))
    result.update(delivery=selected, selected_skill=ev.main_skill_name,
                  captured_minions_preserved=captures == restored,
                  unidentified_minions=sum(n for (_, name), n in captures.items() if not name))
    if captures != restored:
        return dict(result, error="Captured minion selection changed")
    if selected["host"] and (ev.main_skill_name != skill or after["delivery"] != selected):
        return dict(result, error="Hosted active skill changed")
    result.update(variants=before["variants"]==after["variants"],
                  lost_nodes=sorted(before["nodes"]-after["nodes"]),
                  sets=all(before["sets"].get(i,set())==after["sets"].get(i,set()) for i in range(1,4)),
                  lost_slots=sorted(set(before["gear"])-after["gear"].keys()),
                  spirit=ev.stats.spirit_unreserved, disabled=ev.stats.disabled_item_slots,
                  margins=[getattr(ev.stats,x+"_val")-getattr(ev.stats,"req_"+x) for x in ("str","dex","int")])
    for name, compare in (("linked",True), ("all",False)):
        def groups(build):
            return Counter((tuple(g),tuple(sets)) for g,sets in build["groups"] if not compare or len(g)>1)
        result[name+"_lost"]=list((groups(before)-groups(after)).elements())
        result[name+"_added"]=list((groups(after)-groups(before)).elements())
    return result


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("skill")
    p.add_argument("references", type=Path)
    p.add_argument("output",type=Path)
    args=p.parse_args()
    output=args.output.resolve()
    files=sorted(args.references.resolve().glob("*.json"))
    gd=load_game_data(auto_extract=False)
    rows={}
    with closing(PoBWorker()) as w:
        for f in files:
            try:
                r=audit(w,gd,load(f),args.skill)
            except (ValueError,KeyError) as error:
                r=dict(error=str(error))
            rows[f.stem]=r
            print(f.stem,r.get("error"), r.get("variants"), r.get("sets"),
                  len(r.get("linked_lost",[])),r.get("spirit"),r.get("margins"),flush=True)
            output.write_text(json.dumps(rows,indent=2)+"\n",encoding="utf8")
    if not rows or any(r.get("error") or r.get("unidentified_minions") or not r["variants"] or not r["sets"] or r["lost_nodes"]
                       or r["lost_slots"] or r["linked_lost"] or r["linked_added"] for r in rows.values()):
        raise SystemExit(1)
