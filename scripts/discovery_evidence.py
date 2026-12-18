"""Persist matched blind/control decisions. Never read or score reference characters here."""
import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import platform
import subprocess

from poe2_engine.config import CACHE_DIR, POB_ROOT, PROJECT_ROOT


def load(path):
    return json.loads(path.read_bytes())


def fingerprint(paths, root):
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def environment():
    def head(root):
        if not (root / ".git").exists():
            # A source archive may live under an unrelated Git checkout.
            return None
        return subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()

    return dict(python=platform.python_version(), engine_head=head(PROJECT_ROOT), preview_head=head(POB_ROOT),
                engine_sha256=fingerprint([*(PROJECT_ROOT / "src/poe2_engine").rglob("*.py"),
                                         PROJECT_ROOT / "lua/engine_bridge.lua",
                                         PROJECT_ROOT / "scripts/discovery_search.py"], PROJECT_ROOT),
                preview_sha256=fingerprint((POB_ROOT / "src").rglob("*.lua"), POB_ROOT),
                data_sha256=fingerprint([CACHE_DIR / (n + ".json") for n in
                                         ("bases", "tree", "gems", "uniques", "beasts_spectres", "constants")],
                                        CACHE_DIR))


def match(a, b):
    if a["layouts"] != b["layouts"] or a["selected"] != b["selected"]:
        raise ValueError("Planning or seed mismatch")
    for seed in a["selected"]:
        x, y = (dict(run["tasks"][str(seed)]) for run in (a, b))
        if not x.pop("dependency_search") or y.pop("dependency_search"):
            raise ValueError("Expected a dependency run and a control")
        for task in (x, y):
            task.pop("cache_dir", None)
            if task["seed"] != seed or any(task.get(k) for k in ("parent", "blueprint", "crossover_donor_nodes")):
                raise ValueError("Seed mismatch or inherited build")
        if x != y:
            raise ValueError(f"Unmatched task {seed}")


def summarize(trial):
    entry = trial["entry"]
    return dict(valid=entry["verified"], issues=entry["verification_violations"], nodes=entry["ascendancy_nodes"],
                reservations=entry["spirit_gems"], supports=entry["supports"],
                dps=entry["effective_dps"], ehp=entry["total_ehp"], cost=entry["estimated_divines"])


def evidence(search, control):
    plan, other = (load(d / "plans.json") for d in (search, control))
    match(plan, other)
    rows = []
    coverage = defaultdict(lambda: defaultdict(set))
    mechanics = defaultdict(lambda: defaultdict(set))
    checks = {int(row["seed"]): row for row in load(search / "diagnosis.json")}
    for seed in plan["selected"]:
        trial, base = (load(d / f"{seed}.json") for d in (search, control))
        if not trial.get("ok") or not base.get("ok"):
            raise ValueError(f"Failed episode {seed}. Inspect both raw trial files.")
        details = trial["discovery"]
        check = checks[seed]
        if "valid" not in check:
            raise ValueError(f"Missing recheck for {seed}")
        if trial["verification"].get("rage"):
            mechanics["rage"]["rotation_priced"].add(seed)
        if trial["entry"].get("combo_mechanic"):
            mechanics[trial["entry"]["combo_mechanic"]]["partner_retained"].add(seed)
        for item in check.get("proposals", []):
            mechanics["charge_generation"]["activation_probed"].add(seed)
        for issue in check["reasons"]:
            mechanics["verification"][issue].add(seed)
        if check["valid"] and check["xml"]:
            mechanics["verification"]["verified_and_reimported"].add(seed)
        for i, screen in enumerate(details["screens"]):
            key = f"{seed}.{i}"
            for name, reason in screen["exclusions"].items():
                coverage[name]["excluded: " + reason].add(key)
                mechanics["support_screen"][reason].add(seed)
            for name in set(screen["pool"]) - set(screen["shortlist"]):
                coverage[name]["eligible_outside_shortlist"].add(key)
            for name in set(screen["shortlist"]) - screen["damage"].keys():
                coverage[name]["outside_damage_screen"].add(key)
            for name, observation in screen["damage"].items():
                if "error" in observation:
                    status = "evaluation_error"
                elif not observation["passed"]:
                    status = "below_screen_threshold"
                elif name in screen.get("selected", ()):
                    status = "selected_in_pass"
                else:
                    status = "passed_screen_unselected"
                coverage[name][status].add(key)
        for name in trial["entry"]["supports"]:
            coverage[name]["final_link"].add(str(seed))
        dep = details["dependencies"]
        for item in dep.get("attempts", []):
            if item["parent"] is not None:
                status = "repair_invalid" if item["status"] == "rejected" else "repair_legal"
                mechanics["reservation"][status].add(seed)
                if item["status"] == "selected":
                    mechanics["reservation"]["repair_selected"].add(seed)
            for reason in item["reasons"]:
                mechanics["exclusive_choices"][reason].add(seed)
        choices = [item for item in dep.get("attempts", []) if item["status"] == "selected"]
        if choices:
            edit, entry = choices[0], trial["entry"]
            # A variant can replace an effect without replacing the node.
            # Older traces lack effect IDs, so node presence alone is inconclusive.
            kept = (edit["new"] in entry["ascendancy_nodes"]
                    and (edit["old"] == edit["new"] or edit["old"] not in entry["ascendancy_nodes"])
                    and edit["removed"] not in entry["spirit_gems"])
            if kept and edit.get("variant"):
                effect = edit.get("effect_id")
                attrs = trial["audit_spec"]["attributeChoices"]
                kept = None if effect is None else attrs.get(str(edit["new"])) == effect
        else:
            kept = None
        rows.append(dict(seed=seed, control=summarize(base), search=summarize(trial),
                         same_support_screens=details["screens"] == base["discovery"]["screens"],
                         edit_retained=kept, dependency_search=dep, recheck=check))
    return dict(schema=1, environment_at_report=environment(), selected=plan["selected"],
                mechanics={name: {status: sorted(ids) for status, ids in events.items()}
                           for name, events in mechanics.items()},
                trials=rows, support_coverage={name: {status: sorted(ids) for status, ids in events.items()}
                                              for name, events in sorted(coverage.items())})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("search", "control", "output"):
        parser.add_argument(key, type=Path)
    args = parser.parse_args()
    args.output.write_text(json.dumps(evidence(args.search, args.control), indent=2, sort_keys=True) + "\n",
                           encoding="utf-8")
