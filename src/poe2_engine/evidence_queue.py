"""EV1 tooling: a repeatable, deduplicated queue of open mechanics questions and a checked evidence record.

The queue is derived from the registry alone, so the same registry always gives the same queue.
Recording evidence here never changes a rule. A reviewer applies supported findings to the
registry by hand. Until then the favourable part stays excluded.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

# What each source type can show, and what a record of it must state.
SOURCES: dict[str, dict[str, Any]] = {
    "E1": {"name": "extracted client, PoE2DB and official wording",
           "shows": ("fixed_value", "eligibility"),
           "required": ("patch", "effect", "stat_set", "level", "quality", "supports", "stats", "units", "links")},
    "E2": {"name": "social posts and developer comments",
           "shows": ("eligibility",),
           "required": ("link", "date", "claim", "conflicting_accounts", "reproducibility")},
    "E3": {"name": "existing video",
           "shows": ("eligibility", "frequency"),
           "required": ("patch", "link", "timestamp_range", "visible_loadout", "action", "predicted_event",
                        "competing_cause", "control", "attempts", "observed")},
    "E4": {"name": "targeted direct play",
           "shows": ("eligibility", "frequency", "benefit"),
           "required": ("patch", "paired_controls", "attempts", "observed", "capture")},
}
COMMON_REQUIRED = ("question_id", "source", "minutes", "result", "summary")
RESULTS = ("supports", "contradicts", "inconclusive", "not_found")
# Cheapest source that can answer each kind of part. Direct play is the last resort.
PREFERRED = {"fixed_value": ["E1"], "eligibility": ["E1", "E2", "E3"], "frequency": ["E3", "E4"], "benefit": ["E3", "E4"]}


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def build(raw: dict[str, Any]) -> dict[str, Any]:
    """One row per distinct open question. A question shared by several rules or parts appears once."""
    rows: dict[str, dict[str, Any]] = {}

    def add(rule: dict[str, Any], part_id: str, kind: str, question: str, reason: str, depends: Iterable[str] = ()) -> None:
        question = " ".join(str(question).split())
        if not question:
            return
        row = rows.setdefault(_key(question), {
            "question": question, "rule_ids": [], "parts": [], "kinds": [], "reasons": [], "depends_on": [],
            "priority": 3, "favourable_credit": "excluded"})
        for field, value in (("rule_ids", rule["id"]), ("parts", f"{rule['id']}/{part_id}" if part_id else ""),
                             ("kinds", kind), ("reasons", reason)):
            if value and value not in row[field]:
                row[field].append(value)
        cov = rule.get("coverage") or {}
        row["priority"] = min(row["priority"], int(cov.get("priority", 3)))
        for dep in [*cov.get("depends_on", []), *[f"{rule['id']}/{d}" for d in depends]]:
            if dep not in row["depends_on"]:
                row["depends_on"].append(dep)

    for rule in raw.get("interactions", []):
        status = rule.get("status")
        if status == "disproved":
            continue
        parts = rule.get("parts") or {}
        for pid, part in parts.items():
            if part.get("state") == "unresolved":
                add(rule, pid, part.get("kind", "benefit"), part.get("next", ""), "unresolved_part", part.get("depends_on", []))
        if status == "unverified_hypothesis":
            asked = {_key(p.get("next", "")) for p in parts.values()}
            for q in rule.get("verification_questions") or ():
                if _key(q) not in asked:
                    add(rule, "", "eligibility", q, "hypothesis")
        elif status == "verified" and not parts:
            add(rule, "", "fixed_value",
                f"Which fixed values, eligibility conditions, activation frequency and realised benefit of {rule['id']} "
                "are each evidenced, and by what?", "verified_rule_without_parts")
    out = []
    for key, row in rows.items():
        row["id"] = "q-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:10]
        row["parts"] = sorted(p for p in row["parts"] if p)
        row["rule_ids"].sort()
        row["suggested_sources"] = sorted({s for k in row["kinds"] for s in PREFERRED.get(k, ["E3"])})
        row["merged"] = len(row["rule_ids"]) + max(0, len(row["parts"]) - len(row["rule_ids"]))
        out.append(row)
    out.sort(key=lambda r: (r["priority"], 0 if "unresolved_part" in r["reasons"] else 1, r["rule_ids"], r["id"]))
    registry_sha = hashlib.sha256(json.dumps(
        [{k: v for k, v in r.items() if k != "coverage"} for r in raw.get("interactions", [])],
        sort_keys=True).encode("utf-8")).hexdigest()
    candidates = sum(
        sum(1 for p in (r.get("parts") or {}).values() if p.get("state") == "unresolved")
        + (len(r.get("verification_questions") or ()) if r.get("status") == "unverified_hypothesis" else 0)
        for r in raw.get("interactions", []) if r.get("status") != "disproved")
    return {"game_patch": raw.get("game_patch"), "registry_content_sha256": registry_sha, "training_credit": False,
            "questions": out, "counts": {"questions": len(out), "raw_question_slots": candidates,
                                         "rules": len({r for row in out for r in row["rule_ids"]})}}


def exposure(raw: dict[str, Any], entries: Iterable[dict[str, Any]], node_names: dict[int, str] | None = None,
             floor: float = 60.0) -> dict[str, int]:
    """How many good saved builds use a gem, item or passive that a rule names.

    It orders the work. It is never evidence, and 0 can mean that a rule names a state instead of a thing.
    """
    node_names = node_names or {}
    builds = []
    for e in entries:
        if not e.get("verified") or float(e.get("fitness") or 0) < floor:
            continue
        names = {e.get(k) for k in ("main_skill", "combo_partner", "clear_skill", "anoint_notable")}
        for k in ("supports", "partner_supports", "spirit_gems", "keystones"):
            names.update(e.get(k) or ())
        names.update(u.get("name") for u in e.get("equipped_uniques") or ())
        for k in ("main_nodes", "ascendancy_nodes", "weapon_set1_nodes", "weapon_set2_nodes"):
            names.update(node_names.get(int(n)) for n in e.get(k) or ())
        builds.append({_key(n) for n in names if n})
    out = {}
    for rule in raw.get("interactions", []):
        named = {_key(n) for end in ("producer", "consumer") for n in str((rule.get(end) or {}).get("name", "")).split("|")}
        out[rule["id"]] = sum(bool(named & names) for names in builds)
    return out


def rank(queue: dict[str, Any], used_by: dict[str, int]) -> dict[str, Any]:
    """The same queue, with the number of builds per question, in the order to work through it."""
    rows = [{**q, "builds": max((used_by.get(r, 0) for r in q["rule_ids"]), default=0)} for q in queue["questions"]]
    rows.sort(key=lambda q: (q["priority"], -q["builds"], q["suggested_sources"], q["rule_ids"], q["id"]))
    return {**queue, "questions": rows}


def brief(raw: dict[str, Any], queue: dict[str, Any], rule_id: str, run: str) -> str:
    """The complete assignment for one rule, so that every agent gets the same rules and record format."""
    rule = next((r for r in raw.get("interactions", []) if r["id"] == rule_id), None)
    if rule is None:
        raise ValueError(f"Unknown rule {rule_id}")
    rows = [q for q in queue["questions"] if rule_id in q["rule_ids"]]
    lines = [f"Investigate {rule_id} ({rule['status']}).", "", rule.get("summary", ""), "", "Questions:"]
    lines += [f"- {q['id']} [{', '.join(q['kinds'])}] {q['question']}" for q in rows] or ["- none open"]
    lines += ["", f"Existing evidence: {json.dumps(rule.get('evidence') or {}, ensure_ascii=False)}",
              f"Suggested next test: {(rule.get('coverage') or {}).get('next') or 'none recorded'}", "",
              "Work through the sources in this order and stop at the first that settles the question:"]
    lines += [f"- {k}: {v['name']}. Can show {', '.join(v['shows'])}. Required fields: "
              f"{', '.join(COMMON_REQUIRED + v['required'])}." for k, v in SOURCES.items()]
    lines += ["", f"Write one JSON object per line to {run}/{rule_id}.evidence.jsonl, one for each question and source tried.",
              f"result is one of {', '.join(RESULTS)}. Record failed searches as not_found. minutes is the time spent.",
              "A video title or description is not footage evidence. Read the frames and give the timestamps.",
              "Look for evidence against the claim as hard as for it. Silence is not disproof.",
              "Do not edit the registry, source code, archives or campaigns. Do not publish. The integrator applies findings."]
    return "\n".join(lines)


def batch_status(run: Path, queue: dict[str, Any], now: float) -> dict[str, Any]:
    """Tickets of one audit batch beside the evidence that was handed in for them."""
    rows, records = [], []
    for path in sorted(run.glob("*.json")):
        ticket = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(ticket, dict) or "rule_id" not in ticket:
            continue
        file = run / f"{ticket['rule_id']}.evidence.jsonl"
        mine = [json.loads(line) for line in file.read_text(encoding="utf-8").splitlines() if line.strip()] if file.is_file() else []
        records += mine
        problems = [f"{r.get('question_id')}: {p}" for r in mine for p in validate_record(r, queue)]
        started = datetime.fromisoformat(ticket["time"]).timestamp()
        answered = {r.get("question_id") for r in mine}
        rows.append({"rule_id": ticket["rule_id"], "agent": ticket["agent"], "state": ticket["state"],
                     "hours": round((now - started) / 3600, 1), "records": len(mine), "problems": problems,
                     "unanswered": [q["id"] for q in queue["questions"] if ticket["rule_id"] in q["rule_ids"] and q["id"] not in answered]})
    return {"tickets": rows, "summary": {k: v for k, v in summarize(queue, records).items() if k in ("states", "by_source", "minutes")},
            "training_credit": False}


def validate_record(record: dict[str, Any], queue: dict[str, Any] | None = None) -> list[str]:
    """Problems with one evidence record. Empty means it is complete enough to review."""
    problems = [f"missing {f}" for f in COMMON_REQUIRED if record.get(f) in (None, "", [])]
    source = record.get("source")
    if source not in SOURCES:
        return problems + [f"source must be one of {sorted(SOURCES)}"]
    problems += [f"missing {f}" for f in SOURCES[source]["required"] if record.get(f) in (None, "")]
    if record.get("result") not in RESULTS:
        problems.append(f"result must be one of {RESULTS}")
    if not isinstance(record.get("minutes"), (int, float)) or isinstance(record.get("minutes"), bool) or record.get("minutes", 0) < 0:
        problems.append("minutes must be a non-negative number")
    if source == "E3" and record.get("result") in ("supports", "contradicts"):
        if not record.get("timestamp_range"):
            problems.append("a video finding needs a timestamp range")
        if str(record.get("observed", "")).strip().lower() in ("", "see description", "description"):
            problems.append("a video description alone is not footage evidence")
    if source in ("E3", "E4") and isinstance(record.get("attempts"), int) and record["attempts"] < 1:
        problems.append("attempts must be at least 1")
    if queue is not None:
        row = next((q for q in queue["questions"] if q["id"] == record.get("question_id")), None)
        if row is None:
            problems.append("question_id is not in the queue")
        elif record.get("result") == "supports" and not set(row["kinds"]) & set(SOURCES[source]["shows"]):
            problems.append(f"{source} cannot establish a {'/'.join(row['kinds'])} question. Keep the part excluded.")
    return problems


def _origin(record: dict[str, Any]) -> str:
    links = record.get("links") or record.get("link") or record.get("capture") or ""
    first = links[0] if isinstance(links, list) and links else links
    return str(first).split("?")[0].split("#")[0].rstrip("/").lower() or f"unsourced:{record.get('question_id')}"


def summarize(queue: dict[str, Any], records: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Yield and time by source, and a proposed disposition per question. Proposes. Never edits the registry."""
    records = list(records)
    valid, rejected = [], []
    for rec in records:
        problems = validate_record(rec, queue)
        (rejected if problems else valid).append({"record": rec, "problems": problems})
    by_q: dict[str, list[dict[str, Any]]] = {}
    for item in valid:
        by_q.setdefault(item["record"]["question_id"], []).append(item["record"])
    dispositions = {}
    for row in queue["questions"]:
        recs = by_q.get(row["id"], [])
        supports = {_origin(r) for r in recs if r["result"] == "supports"}
        against = {_origin(r) for r in recs if r["result"] == "contradicts"}
        if not recs:
            state = "open"
        elif supports and against:
            state = "conflicting: keep excluded"
        elif against:
            state = "reviewed: propose disproved or excluded"
        elif supports:
            state = "reviewed: propose supported (a reviewer edits the registry)"
        else:
            state = "unresolved: keep excluded"
        dispositions[row["id"]] = {"rule_ids": row["rule_ids"], "parts": row["parts"], "state": state,
                                   "independent_sources": len(supports | against), "records": len(recs),
                                   "favourable_credit": "excluded"}
    per_source = {}
    for src in SOURCES:
        mine = [i["record"] for i in valid if i["record"]["source"] == src]
        per_source[src] = {"records": len(mine), "minutes": round(sum(r["minutes"] for r in mine), 1),
                           "decisive": sum(r["result"] in ("supports", "contradicts") for r in mine)}
    states: dict[str, int] = {}
    for d in dispositions.values():
        head = d["state"].split(":")[0]
        states[head] = states.get(head, 0) + 1
    return {"registry_content_sha256": queue["registry_content_sha256"], "training_credit": False,
            "questions": len(queue["questions"]), "states": states, "by_source": per_source,
            "minutes": round(sum(i["record"]["minutes"] for i in valid), 1),
            "rejected_records": [{"question_id": i["record"].get("question_id"), "problems": i["problems"]} for i in rejected],
            "dispositions": dispositions}
