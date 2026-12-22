"""Append-only observations, separate from training and ranking inputs."""
import json
import time
from collections import Counter
from pathlib import Path


class RunLog:
    def __init__(self, archive_path, policy, seed):
        self.path = Path(archive_path).with_suffix(".discovery.jsonl")
        self.policy = policy
        self.run = str(time.time_ns())
        self.seed = seed
        self.active = {}
        self.leads = Counter()
        self.outcomes = Counter()
        self.errors = 0

    def log(self, event, **fields):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as out:
            print(json.dumps(dict(schema=1, event=event, run=self.run, policy=self.policy,
                                  run_seed=self.seed, **fields), default=str), file=out)

    def begin(self, task):
        self.active[task["ep_idx"]] = (time.perf_counter(), task)

    def finish(self, seq, gd, result, scheduler, entry=None):
        start, task = self.active.pop(seq)
        seconds = time.perf_counter() - start
        bp = task.get("blueprint") or {}
        trace = result.get("package_trace") or {}
        if scheduler:
            scheduler.finish(seq, seconds, entry, retained=trace.get("status") == "accepted",
                             cancelled=result.get("error") == "cancelled", tuning=result.get("tuning"))
        observations = result.get("observations", [])
        try:
            from .discovery_review import observe_attempt
            observations = observe_attempt(gd, task, result)
            for alternate in result.get("other_loadouts", ()):
                for item in observe_attempt(gd, task, alternate):
                    if item.get("rule_id"):
                        observations.append(dict(item, reason="discarded_alternative"))
        except Exception as exc:
            observations = [*observations, dict(kind="inventory_error", reason=str(exc))]
            self.errors += 1
        self.leads.update({r["rule_id"] for r in observations if r.get("rule_id")})
        status = trace.get("status") or ("failed" if entry is None else
                                         "verified" if entry.verified else "invalid")
        self.outcomes[status] += 1
        self.log("attempt", episode=seq, seed=task["seed"], arm=task["arm_key"],
                 lane=task.get("search_lane", self.policy), seconds=round(seconds, 4),
                 concept_id=bp.get("id"), requested_partner=bp.get("partner_skill"),
                 roles=bp.get("package_roles", []), sources=bp.get("package_sources", []),
                 status=status,
                 reasons=trace.get("reasons", []), error=result.get("error"),
                 verified=bool(entry and entry.verified), fitness=entry.fitness if entry else None,
                 experimental_search=bool(task.get("experimental_search")),
                 experimental_fitness=getattr(entry, "experimental_fitness", None),
                 experimental_rules=getattr(entry, "experimental_rules", []),
                 partner=entry.combo_partner if entry else None,
                 violations=entry.verification_violations if entry else [],
                 observations=observations, **({"tuning": result["tuning"]} if result.get("tuning") else {}))

    def summary(self):
        return dict(log=str(self.path), run=self.run, outcomes=dict(self.outcomes),
                    review_leads=dict(self.leads), inventory_errors=self.errors)
