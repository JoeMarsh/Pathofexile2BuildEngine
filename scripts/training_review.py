"""Turn training observations into a read-only, per-claim mechanics review report."""
import argparse
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from combo_hypotheses import generate_hypotheses
from poe2_engine.discovery_review import inventory_matches
from poe2_engine.mechanic_primitives import (
    DEFAULT_INTERACTIONS_PATH, extract_mechanic_primitives, load_verified_interactions,
)


def rows(paths):
    files = sorted({file.resolve() for p in paths
                    for file in (p.rglob("*.discovery.jsonl") if p.is_dir() else (p,))})
    if not files:
        raise ValueError("No discovery records found")
    for file in files:
        with file.open(encoding="utf-8-sig") as stream:
            for line, raw in enumerate(stream, 1):
                if not raw.strip():
                    continue
                try:
                    yield dict(json.loads(raw), log_path=str(file), log_line=line)
                except json.JSONDecodeError as e:
                    raise ValueError(f"{file.name} line {line} is incomplete or corrupt") from e


def report(attempts, catalog=None):
    registry = load_verified_interactions()
    generated = {}
    if catalog:
        generated = {h.rule_id: h for h in generate_hypotheses(catalog, registry, tier_filter=2)
                     if not registry.get(h.rule_id)}
    summaries = {}
    endpoints = {token for rule in registry.interactions
                 for endpoint in (rule.producer, rule.consumer)
                 for token in endpoint.tokens}
    unmatched = Counter()
    examples = {}
    impacts = Counter()
    config_keys = Counter()
    paired = 0
    total = affected = missing_inventory = inferred_inventory = 0
    skipped, failures, hosts, verified_hosts = [], [], Counter(), set()
    planned = set()
    runs, screens, inventory_errors = [], Counter(), []
    outcomes, lanes = Counter(), Counter()
    for attempt in attempts:
        if attempt.get("event") == "start":
            runs.append({k: attempt.get(k) for k in ("log_path", "run", "policy", "run_seed", "cache",
                                                     "eligible", "episodes", "setup_seconds")})
            for item in attempt.get("observations", []):
                rule = registry.get(item.get("rule_id"))
                if rule and rule.is_disproved:
                    continue
                skipped.append(dict(item, run=attempt.get("run"), policy=attempt.get("policy")))
        if attempt.get("event") == "end":
            planned.update(attempt.get("deficits", {}))
        if attempt.get("event", "attempt") != "attempt":
            continue
        total += 1
        outcomes[attempt.get("status") or "unknown"] += 1
        lanes[attempt.get("lane") or "unknown"] += 1
        arm = attempt.get("arm") or "unknown"
        hosts[arm] += 1
        if attempt.get("verified"):
            verified_hosts.add(arm)
        if attempt.get("error"):
            failures.append({k: attempt.get(k) for k in ("arm", "seed", "run", "episode", "error")})
        observations = list(attempt.get("observations") or ())
        inv = next((i for i in observations if i.get("kind") == "inventory"), None)
        for item in observations:
            if item.get("kind") == "inventory_error":
                inventory_errors.append(dict(item, log_path=attempt.get("log_path"),
                                             log_line=attempt.get("log_line"), arm=arm))
        for probe in (inv or {}).get("partner_screen", ()):
            screens[probe.get("rejected") or "witnessed"] += 1
        if not inv:
            missing_inventory += 1
        elif inv.get("inferred"):
            inferred_inventory += 1
        if inv and not inv.get("inferred"):
            config_keys.update(inv.get("conditions", {}).keys())
            groups = {name for group in inv.get("groups", []) for name in group}
            for kind, names in (("gem", groups | set(inv.get("witnessed", []))),
                                ("passive", inv.get("passives", [])), ("unique", inv.get("uniques", [])),
                                ("ascendancy", [inv.get("ascendancy")])):
                for name in set(names) - endpoints - {"", None}:
                    key = (kind, name)
                    unmatched[key] += 1
                    examples.setdefault(key, (arm, attempt.get("seed")))
        if attempt.get("experimental_fitness") is not None and attempt.get("fitness") is not None:
            paired += 1
            scenario = tuple(sorted(attempt.get("experimental_rules") or []))
            impacts[scenario] += abs(attempt["experimental_fitness"] - attempt["fitness"])
        if inv and catalog:
            observations.extend(inventory_matches(inv, registry, catalog.payoffs))
            names = {n for group in inv["groups"] for n in group} | set(inv["witnessed"])
            sources = set(inv["uniques"]) | set(inv["passives"])
            for h in generated.values():
                if h.producer in names and h.consumer.rsplit(" (", 1)[0] in sources:
                    observations.append(dict(rule_id=h.rule_id, producer=h.producer, consumer=h.consumer,
                                             reason="generated_pair"))
        seen = set()
        for item in observations:
            rid = item.get("rule_id")
            if not rid or rid in seen:
                continue
            rule = registry.get(rid)
            if rule and rule.status != "unverified_hypothesis":
                continue
            seen.add(rid)
            hypothesis = generated.get(rid)
            desc = rule or hypothesis
            row = summaries.setdefault(rid, dict(
                rule_id=rid, registry_status=rule.status if rule else "unregistered",
                attempts=0, arms=Counter(), statuses=Counter(), reasons=Counter(),
                next_evidence=list(desc.verification_questions) if desc else [],
                evidence=rule.evidence if rule else {},
                summary=desc.summary if desc else "",
                stat_ids=list(hypothesis.stat_ids) if hypothesis else [],
                examples=[],
            ))
            row["attempts"] += 1
            row["arms"][attempt.get("arm") or item.get("main_skill") or "unknown"] += 1
            row["statuses"][attempt.get("status") or "unknown"] += 1
            row["reasons"][item.get("reason") or "explicit"] += 1
            if len(row["examples"]) < 3:
                context = {k: attempt.get(k) for k in ("log_path", "log_line", "arm", "seed", "episode", "run", "policy", "concept_id",
                                                       "status", "verified", "violations", "partner")}
                row["examples"].append(dict(context, observation=item, inventory=inv))
        affected += int(bool(seen))
    coverage = Counter(arm.split("::")[-1] for arm in verified_hosts)
    attempted = Counter()
    for arm, count in hosts.items():
        attempted[arm.split("::")[-1]] += count
    return dict(game_patch=registry.game_patch, training_credit=False, attempts=total,
                registry_sha256=hashlib.sha256(DEFAULT_INTERACTIONS_PATH.read_bytes()).hexdigest(),
                runs=runs, lanes=lanes, outcomes=outcomes, partner_probes=screens, inventory_errors=inventory_errors,
                skipped_candidates=skipped, failures=failures, inferred_inventory=inferred_inventory,
                skills={name: dict(attempts=attempted[name], verified_hosts=coverage[name])
                        for name in sorted(planned.union(attempted))},
                unobserved_rule_ids=sorted(r.id for r in registry.hypotheses() if r.id not in summaries),
                attempts_with_leads=affected, missing_inventory=missing_inventory,
                paired_attempts=paired, configured_inputs=dict(config_keys.most_common()),
                scenario_changes=[dict(rules=list(ids), total_absolute_delta=round(delta, 4))
                                  for ids, delta in impacts.most_common()],
                unmatched_sources=[dict(kind=k[0], name=k[1], attempts=n, arm=examples[k][0],
                                        seed=examples[k][1]) for k,n in sorted(unmatched.items(),
                                                                                key=lambda x: (-x[1], x[0]))],
                index_available=catalog is not None, generated_candidates=len(generated),
                interpretation="Counts show exposure only. They do not establish activation, uptime or score impact.",
                rules=sorted(summaries.values(), key=lambda x: (-x["attempts"], x["rule_id"])))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", type=Path, help="Discovery JSONL files or folders")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--db", type=Path, help="Extracted game.sqlite for additional primitive matches")
    args = parser.parse_args()
    try:
        catalog = extract_mechanic_primitives(args.db)
    except FileNotFoundError:
        if args.db:
            parser.error(f"Missing game index {args.db}")
        catalog = None
    result = json.dumps(report(rows(args.paths), catalog), indent=2)
    if args.output:
        if args.output.suffix.lower() != ".json" or args.output.resolve() in {p.resolve() for p in args.paths}:
            parser.error("Choose a separate .json report file")
        args.output.write_text(result + "\n", encoding="utf8")
    else:
        print(result)


if __name__ == "__main__":
    main()
