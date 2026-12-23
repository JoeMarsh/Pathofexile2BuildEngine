"""Validate and project the interaction registry. Never write mechanics or score credit."""
import argparse
import csv
import hashlib
import html
import json
import re
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from poe2_engine.evidence_queue import validate_record
from poe2_engine.mechanic_primitives import DEFAULT_INTERACTIONS_PATH, load_verified_interactions
from poe2_engine.score_sensitivity import compare_ranks

SYSTEMS = ("engine", "pob2", "trainer", "optimizer", "website", "combat_lab",
           "inspector", "visuals", "card_preview")
STATES = {"missing", "partial", "implemented", "tested", "blocked", "not_applicable"}
CLOSED = {"tested", "not_applicable"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def text(value):
    return isinstance(value, str) and bool(value.strip())


def validate(registry):
    """Sparse cells mean unassessed. Do not silently interpret omission as success."""
    edges = {}
    for rule in registry.interactions:
        key, cov = rule.id, rule.coverage
        require(re.fullmatch(r"[a-z0-9_]+", key), f"Invalid ID {key}")
        require(not set(cov) - {"priority", "next", "systems", "depends_on", "blocker", "parked"}, f"{key}: unknown field")
        require(type(cov.get("priority")) is int and cov["priority"] in (1, 2, 3), f"{key}: priority must be 1-3")
        cells = cov.get("systems", {})
        require(isinstance(cells, dict) and not set(cells) - set(SYSTEMS), f"{key}: unknown system")
        for field in ("next", "blocker"):
            require(field not in cov or text(cov[field]), f"{key}: empty {field}")
        deps = cov.get("depends_on", [])
        require(isinstance(deps, list) and all(registry.get(d) and not registry.get(d).is_disproved
                                               for d in deps), f"{key}: invalid dependency")
        edges[key] = deps
        if rule.status == "unverified_hypothesis":  # a verified rule with a credit blocker is still not a hypothesis
            require(rule.verification_questions, f"{key}: missing verification question")
        for system, cell in cells.items():
            label = f"{key}/{system}"
            require(isinstance(cell, dict) and not set(cell) - {"state", "note", "test", "patch"},
                    f"{label}: invalid cell")
            require(cell.get("state") in STATES and text(cell.get("note")), f"{label}: state and note required")
            ref = cell.get("test")
            if cell["state"] == "tested":
                require(text(ref) and cell.get("patch") == registry.game_patch, f"{label}: test and current patch required")
            if cell["state"] == "blocked":
                require(text(cov.get("next")) or rule.verification_questions, f"{label}: missing unblock action")
            if ref is not None:
                require(text(ref), f"{label}: empty test")
                if ref.startswith("external:"):
                    require(text(ref[9:]), f"{label}: missing external control")
                else:
                    require(re.fullmatch(r"tests/[\w/]+\.py::test_\w+", ref), f"{label}: use file::test")
                    path, test = ref.split("::")
                    require((ROOT / path).is_file() and f"def {test}(" in (ROOT / path).read_text(encoding="utf8"),
                            f"{label}: missing test {ref}")
        if rule.status == "verified" and any(cells.get(k, {}).get("state") not in CLOSED for k in SYSTEMS):
            require(text(cov.get("next")), f"{key}: open verified rule needs a next action")
    remaining = set(edges)
    while remaining:
        ready = {k for k in remaining if not remaining.intersection(edges[k])}
        require(ready, f"Dependency cycle: {sorted(remaining)}")
        remaining -= ready


def check_change(base, rule_ids, unchanged):
    """Require a recorded disposition, even for work done in a sibling project."""
    commit = subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", base + "^{commit}"], cwd=ROOT, text=True
    ).strip()
    filename = DEFAULT_INTERACTIONS_PATH.relative_to(ROOT).as_posix()
    previous = json.loads(subprocess.check_output(["git", "show", f"{commit}:{filename}"], cwd=ROOT))
    before = {r["id"]: r for r in previous["interactions"]}
    after = {r["id"]: r for r in json.loads(DEFAULT_INTERACTIONS_PATH.read_bytes())["interactions"]}
    require(not before.keys() - after.keys(), "Do not silently remove or rename canonical IDs")
    changed = {key for key, row in after.items() if row != before.get(key)}
    reviewed = {key for key in changed if any(after[key].get(part) != before.get(key, {}).get(part)
                                              for part in ("coverage", "validation"))}
    require(not set(rule_ids) - after.keys(), "Unknown affected rule ID")
    pending = (changed | set(rule_ids)) - reviewed
    require(not pending or text(unchanged), f"Update coverage or explain unchanged scope: {sorted(pending)}")
    require(changed or rule_ids or text(unchanged), "Identify affected rules or explain no impact with --unchanged")
    return dict(base=commit, changed=sorted(changed), reviewed=sorted(reviewed), unchanged=unchanged,
                affected=sorted(set(rule_ids) | changed))


def sensitivity_impacts(samples, registry):
    """Compare drop-one assumptions within a single view, never across playstyles."""
    impacts = {}
    require(samples, "Empty sensitivity file")
    for mode in sorted({key.rsplit(".", 1)[-1] for key in samples}):
        cohort = {k: v for k, v in samples.items() if k.endswith("." + mode)}
        require(cohort, "Expected build.mode sensitivity keys")
        for lane in ("training", "replay"):
            trials = {key: row[lane] for key, row in cohort.items()}
            if lane == "training":
                for row in trials.values():
                    require(set(row["estimated"]["enabled"]) == set(row["without"]),
                            "Missing training ablation for an enabled assumption")
            for rid in sorted({rid for row in trials.values() for rid in row["without"]}):
                require(registry.get(rid), f"Map sensitivity alias before use: {rid}")
                matched = {k for k, row in trials.items() if rid in row["without"]}
                entry = dict(view=mode, lane=lane, cohort=len(trials), measured=len(matched))
                impacts.setdefault(rid, []).append(entry)
                if lane == "replay" and len(matched) != len(trials):
                    # The replay format has no enabled list. Absence isn't a measured zero.
                    continue
                for policy in ("estimated", "potential"):
                    def score(row):
                        return row[policy]["score"] if lane == "training" else row[policy]
                    baseline = {k: score(row) for k, row in trials.items()}
                    # An explicitly disabled assumption is already absent in training.
                    removed = {k: score(row["without"][rid]) if k in matched else baseline[k]
                               for k, row in trials.items()}
                    delta = compare_ranks(baseline, removed)
                    entry[policy] = {k: delta[k] for k in ("winner_changed", "reversals", "moved",
                                                          "changed_scores", "max_shift")}
                    entry[policy]["cutoff_changes"] = len(delta["top_changes"])
    return impacts


def report(path=DEFAULT_INTERACTIONS_PATH, review=None, sensitivity=None):
    path = Path(path)
    registry = load_verified_interactions(path)
    validate(registry)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    source = sensitivity.read_bytes() if sensitivity else None
    impacts = sensitivity_impacts(json.loads(source), registry) if source is not None else {}
    leads = {}
    if review is not None:
        require(review.get("game_patch") == registry.game_patch and review.get("registry_sha256") == digest
                and review.get("training_credit") is False, "Rebuild training_review.py output for this registry")
        leads = {row["rule_id"]: row for row in review["rules"]}
    rows = []
    for r in registry.interactions:
        c = r.coverage
        cells = c.get("systems", {})
        states = {k: cells.get(k, {}).get("state", "unassessed") for k in SYSTEMS}
        missing = [k for k in SYSTEMS if states[k] not in CLOSED]
        waiting = [d for d in c.get("depends_on", []) if not registry.get(d).is_verified]
        if r.is_disproved:
            task = "excluded"
        elif not missing and r.is_verified:
            task = "complete"
        elif waiting or c.get("blocker") or (r.is_verified and all(states[k] == "blocked" for k in missing)):
            task = "blocked"
        else:
            task = "implementation" if r.is_verified else "research"
        lead = leads.pop(r.id, {})
        comparisons = [entry[p] for entry in impacts.get(r.id, []) for p in ("estimated", "potential") if p in entry]
        impact = None
        if comparisons:
            impact = max(3 if x["winner_changed"] else 2 if x["cutoff_changes"] else
                         1 if x["reversals"] else 0 for x in comparisons)
        rows.append(dict(rule_id=r.id, status=r.status, summary=r.summary, priority=c["priority"],
                         evidence_level=r.validation.get("level"), checked=r.validation.get("checked"),
                         overturned_by=r.validation.get("overturned_by"), parked=c.get("parked"),
                         task=task, systems=states, details=cells, remaining=missing, waiting_for=waiting,
                         blocker=c.get("blocker"), questions=list(r.verification_questions),
                         next=c.get("next") or (r.verification_questions or [None])[0],
                         attempts=lead.get("attempts"), arms=lead.get("arms", {}),
                         examples=lead.get("examples", []), sensitivity=impacts.get(r.id, []),
                         ranking_impact={3: "winner", 2: "top10", 1: "reversal", 0: "no strict reversal",
                                         None: None}[impact]))
    for lead in leads.values():
        require(lead.get("registry_status") == "unregistered", "Unexpected registry reference in review")
    # Keep generated leads distinct. They may duplicate a rule under an alias.
    queue = sorted((r for r in rows if r["task"] in {"implementation", "research"}),
                   key=lambda row: ({"winner": 0, "top10": 1, "reversal": 2}.get(row["ranking_impact"], 3),
                                    row["priority"], -len(row["arms"]), -(row["attempts"] or 0), row["rule_id"]))
    mappings = json.loads((ROOT / "src/poe2_engine/combat_mechanics.json").read_bytes())["skill_stats"]
    endpoints = {name.strip().casefold() for r in registry.interactions for e in (r.producer, r.consumer)
                 for name in e.name.split("|")}
    return dict(game_patch=registry.game_patch, registry_sha256=digest, training_credit=False,
                sensitivity_sha256=hashlib.sha256(source).hexdigest() if source is not None else None,
                evidence=Counter(r["status"] for r in rows), tasks=Counter(r["task"] for r in rows),
                totals={k: Counter(r["systems"][k] for r in rows) for k in SYSTEMS},
                rules=rows, queue=[r["rule_id"] for r in queue],
                discovery_leads=list(leads.values()), mapped_skills=len(mappings),
                skills_without_exact_endpoint=sorted(k for k in mappings if k.casefold() not in endpoints),
                review_attempts=review.get("attempts") if review is not None else None)


def export(data, out):
    out.mkdir(parents=True, exist_ok=True)
    (out / "coverage.json").write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf8")
    fields = ["rule_id", "status", "evidence_level", "checked", "task", "priority", "ranking_impact", *SYSTEMS, "attempts", "next", "blocker"]
    table = []
    for row in data["rules"]:
        values = {**row, **row["systems"]}
        table.append(["" if values[k] is None else str(values[k]) for k in fields])
    with (out / "coverage.csv").open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow(fields)
        for row in table:
            writer.writerow(["'" + v if v.lstrip().startswith(("=", "+", "-", "@")) else v for v in row])
    page = ['<!doctype html><meta charset="utf-8"><title>Mechanics coverage</title>',
            '<style>body{font:14px system-ui;margin:2em}table{border-collapse:collapse}th,td{padding:8px;'
            'border:1px solid #ccc}th{position:sticky;top:0;background:#eee}td:nth-last-child(2){min-width:28em}'
            '.tested{background:#bfead3}.partial{background:#ffe5ad}.blocked,.missing{background:#ffcbcb}</style>',
            '<h1>Mechanics coverage</h1>', html.escape(data["game_patch"]),
            '<p>Registered interactions only. Unassessed means no review recorded. Attempts measure exposure only. '
            'Impact is the strongest historical research scenario. A blank means unmeasured.</p>',
            '<label>Filter <input oninput="for(const r of document.querySelectorAll(\'tbody tr\')) '
            'r.hidden=!r.textContent.toLowerCase().includes(this.value.toLowerCase())"></label>',
            '<table><thead><tr>', *[f'<th>{k}</th>' for k in fields], '</tr></thead><tbody>']
    for row in table:
        page.append("<tr>" + "".join(f'<td class="{v if v in STATES else ""}">{html.escape(v)}</td>'
                                     for v in row) + "</tr>")
    page.append("</tbody></table>")
    (out / "coverage.html").write_text("".join(page), encoding="utf8")


def claim(data, run, agent, system=None, rule_id=None, kind=None):
    """An exclusive file per ID coordinates worktrees. Never store claims in the registry."""
    run.mkdir(parents=True, exist_ok=True)
    by_id = {r["rule_id"]: r for r in data["rules"]}
    for key in data["queue"]:
        row = by_id[key]
        if (rule_id and key != rule_id) or (kind and row["task"] != kind):
            continue
        if system and (system not in row["remaining"] or row["systems"][system] == "blocked"):
            continue
        ticket = dict(agent=agent, rule_id=key, state="claimed", time=datetime.now(timezone.utc).isoformat(),
                      registry_sha256=data["registry_sha256"])
        try:
            with (run / (key + ".json")).open("x", encoding="utf8") as file:
                json.dump(ticket, file)
        except FileExistsError:
            continue
        return dict(ticket=ticket, work=row)
    return {"ticket": None}


def finish(run, agent, key, outcome, note):
    require(re.fullmatch(r"[a-z0-9_]+", key) and text(note), "ID and handoff note required")
    path = run / (key + ".json")
    ticket = json.loads(path.read_bytes())
    require(ticket["agent"] == agent and ticket["state"] == "claimed", "Not the current owner")
    if load_verified_interactions(DEFAULT_INTERACTIONS_PATH).get(key).status == "unverified_hypothesis":
        # A note alone cannot be checked or added up. Failed searches count, as `not_found` records.
        evidence = run / (key + ".evidence.jsonl")
        require(evidence.is_file(), f"Write what you checked to {evidence.name} first (scripts/evidence_queue.py brief)")
        records = [json.loads(line) for line in evidence.read_text(encoding="utf8").splitlines() if line.strip()]
        problems = [f"{r.get('question_id')}: {p}" for r in records for p in validate_record(r)]
        require(records and not problems, f"Incomplete evidence records: {problems[:5]}")
    ticket.update(state=outcome, note=note, finished=datetime.now(timezone.utc).isoformat())
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(ticket, indent=2), encoding="utf8")
    tmp.replace(path)
    return ticket


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["check", "report", "claim", "finish"])
    parser.add_argument("--out", type=Path, default=ROOT / "build/mechanics-coverage")
    parser.add_argument("--review", type=Path)
    parser.add_argument("--sensitivity", type=Path, help="Frozen Comet sensitivity JSON, research priority only")
    parser.add_argument("--run", type=Path, help="Shared, private directory for this batch")
    parser.add_argument("--agent")
    parser.add_argument("--system", choices=SYSTEMS)
    parser.add_argument("--kind", choices=["research", "implementation"])
    parser.add_argument("--rule", action="append", default=[])
    parser.add_argument("--base", help="Engine Git revision before the task. Use with check.")
    parser.add_argument("--unchanged", help="Specific reason for a change that needs no coverage edits")
    parser.add_argument("--outcome", choices=["handoff", "blocked"])
    parser.add_argument("--note")
    args = parser.parse_args()
    try:
        if args.command in ("claim", "finish"):
            require(args.run and text(args.agent), "Supply --run and --agent")
            require(len(args.rule) <= 1, "Use only one ID per assignment")
        if args.command == "finish":
            require(args.rule and args.outcome, "Supply --rule and --outcome")
            result = finish(args.run, args.agent, args.rule[0], args.outcome, args.note)
        else:
            data = report(review=json.loads(args.review.read_bytes()) if args.review else None,
                          sensitivity=args.sensitivity)
            if args.command == "claim":
                result = claim(data, args.run, args.agent, args.system, next(iter(args.rule), None), args.kind)
            else:
                if args.command == "report":
                    export(data, args.out)
                result = {k: data[k] for k in ("game_patch", "evidence", "tasks", "mapped_skills",
                                              "skills_without_exact_endpoint", "review_attempts")}
                result["discovery_leads"] = len(data["discovery_leads"])
                if args.command == "check" and args.base:
                    result["change"] = check_change(args.base, args.rule, args.unchanged)
        print(json.dumps(result, indent=2))
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
