"""Damage guard for registry rules: what a rule does to the leading builds, and whether they still work without it.

A score alone does not show that a build falls apart when a mechanic turns out wrong, so `compare --playable`
also checks bosses, maps and mana with every less certain rule switched off at once.

  pick     the builds to test: the top of every list, plus builds named with --also
  off      a registry with the named rules (or every rule of a level) switched off, for a frozen engine copy
  freeze   an engine copy to rescore with: the working files or a commit, with that registry in its place if given
  rescore  the picked builds in one frozen copy. Exit code 75 means low memory, the same command goes on
  compare  two results of the same builds, rules on and rules off, or the new code and the old

Switching a rule off for good is the same edit: its status in the registry. This tool changes no status.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

MOVE_LIMIT = 5.0  # a leading build that moves more is checked before the rule counts
TOP = 20
SOURCE = ("src", "scripts", "lua")
# Enough to keep playing, far below what qualification asks for. A build already below one of these with the rules
# on is not blamed on the rules unless it also loses more than SLACK.
PLAYABLE = {"pinnacle_kill_rate": 0.5, "map_survival_rate": 0.8, "mana_uptime": 0.8}
SLACK = 0.05


def read_rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def list_name(row: dict[str, Any]) -> str:
    return str(row.get("source", "")).replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".json")


def score(row: dict[str, Any] | None) -> float:
    if row is None or row.get("status", "accepted") != "accepted":
        return 0.0
    return max(0.0, float((row.get("entry") or {}).get("fitness") or 0.0))


def leaders(rows: Iterable[dict[str, Any]], top: int = TOP) -> dict[str, list[str]]:
    """The best build ids of each list, best first."""
    lists: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        lists.setdefault(list_name(row), []).append(row)
    return {name: [r["id"] for r in sorted(group, key=lambda r: (-score(r), r["id"]))[:top]]
            for name, group in sorted(lists.items())}


def pick(rows: list[dict[str, Any]], also: Iterable[str] = (), top: int = TOP) -> list[dict[str, Any]]:
    if any("status" in r for r in rows):
        raise ValueError("Pick from the entries.jsonl of a cohort (scripts/reprice_cohort.py collect), not from results")
    keep = {i for ids in leaders(rows, top).values() for i in ids}
    named = set(also)
    missing = named - {str(r.get("key")) for r in rows}
    if missing:
        raise ValueError(f"No such build: {sorted(missing)}")
    return [r for r in rows if r["id"] in keep or r.get("key") in named]


def switch_off(raw: dict[str, Any], rules: Iterable[str] = (), level: str | None = None) -> tuple[dict[str, Any], list[str]]:
    """A copy of the registry in which the chosen verified rules earn nothing."""
    out = json.loads(json.dumps(raw))
    wanted = set(rules)
    unknown = wanted - {r["id"] for r in out["interactions"] if r["status"] == "verified"}
    if unknown:
        raise ValueError(f"Not a verified rule: {sorted(unknown)}")
    done = []
    for row in out["interactions"]:
        if row["status"] != "verified" or not (
                row["id"] in wanted or (level and (row.get("validation") or {}).get("level") == level)):
            continue
        row["status"] = "unverified_hypothesis"
        row.pop("validation", None)
        row["verification_questions"] = row.get("verification_questions") or ["Switched off for a guard run."]
        done.append(row["id"])
    # A verified rule that builds on one of these loses its credit too. The loader reports it as a blocker.
    return out, done


def unplayable(on: dict[str, Any], off: dict[str, Any] | None) -> list[str]:
    """What stops working without the rules. A build the engine refuses without them does not work at all."""
    if off is None or off.get("status", "accepted") != "accepted":
        return ["not a valid build without the rules"]
    a, b = on["entry"], off["entry"]
    out = []
    for key, floor in PLAYABLE.items():
        before, after = float(a.get(key) or 0.0), float(b.get(key) or 0.0)
        if after < floor and after < before - SLACK:
            out.append(f"{key} {before:.2f} -> {after:.2f}")
    return out


def compare(on: list[dict[str, Any]], off: list[dict[str, Any]], *, limit: float = MOVE_LIMIT, top: int = TOP,
            playable: bool = False) -> dict[str, Any]:
    without = {r["id"]: r for r in off}
    absent = [r["id"] for r in on if r["id"] not in without]
    if absent:
        raise ValueError(f"{len(absent)} builds have no result without the rules")
    for row in on:
        other = without[row["id"]]
        if any(row.get(k) != other.get(k) for k in ("seed", "boss_runs", "map_runs")):
            raise ValueError(f"{row['id']}: seeds or run counts differ, so the two results cannot be compared")
    best_on, best_off = leaders(on, top), leaders([without[r["id"]] for r in on], top)
    flags = []
    for row in on:
        if row.get("status", "accepted") != "accepted":
            continue
        other, name = without[row["id"]], list_name(row)
        delta = round(score(row) - score(other), 2)
        why = []
        if abs(delta) > limit:
            why.append(f"moves {delta:+.1f} points")
        if best_on[name][0] == row["id"] != best_off[name][0]:
            why.append("leads its list only with the rules")
        broken = unplayable(row, other) if playable else []
        if broken:
            why.append("does not work without the rules: " + ", ".join(broken))
        if why:
            flags.append(dict(list=name, build=row.get("key"), id=row["id"], score=score(row), without=score(other),
                              delta=delta, unplayable=bool(broken), why=why))
    moved = [abs(score(r) - score(without[r["id"]])) for r in on]
    return dict(builds=len(on), changed=sum(m > 0.005 for m in moved), largest_move=round(max(moved, default=0.0), 2),
                flags=sorted(flags, key=lambda f: (-f["unplayable"], -abs(f["delta"]), f["id"])))


def freeze(dest: Path, *, commit: str | None = None, registry: Path | None = None, cache: Path | None = None) -> int:
    """Copy the engine and its extracted game data, without archives. Returns the number of source files."""
    dest.mkdir(parents=True)
    if commit:
        raw = subprocess.check_output(["git", "archive", "--format=tar", commit, *SOURCE], cwd=ROOT)
        with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
            tar.extractall(dest, filter="data")
    else:
        names = subprocess.check_output(["git", "ls-files", "-co", "--exclude-standard", "-z", *SOURCE], cwd=ROOT)
        for name in filter(None, names.decode("utf-8").split("\0")):
            if (ROOT / name).is_file():
                (dest / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / name, dest / name)
    shutil.copytree(cache or ROOT / "data/cache", dest / "data/cache",
                    ignore=shutil.ignore_patterns("map_elites*", "site_eval_cache*"))
    if registry:
        shutil.copy2(registry, dest / "src/poe2_engine/verified_interactions.json")
    return sum(p.is_file() for p in (dest / "src").rglob("*"))


def rescore(engine: Path, picked: Path, out: Path, *, workers: int, boss_runs: int, map_runs: int, seed: int) -> int:
    from poe2_engine.config import POB_ROOT

    engine = engine.resolve()
    env = dict(os.environ, POE2_POB_ROOT=str(Path(POB_ROOT).resolve()),
               PYTHONPATH=os.pathsep.join([str(engine / "src"), str(engine / "scripts")]))
    return subprocess.call([
        sys.executable, str(engine / "scripts/reprice_archives.py"), "--input", str(picked.resolve()),
        "--out", str(out.resolve()), "--cache-dir", str(engine / "data/cache"), "--workers", str(workers),
        "--min-free-gb", "6", "--seed", str(seed), "--boss-runs", str(boss_runs), "--map-runs", str(map_runs),
    ], cwd=engine, env=env)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("pick")
    p.add_argument("--cohort", type=Path, required=True)
    p.add_argument("--also", action="append", default=[], metavar="ASCENDANCY::SKILL")
    p.add_argument("--top", type=int, default=TOP)
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("off")
    p.add_argument("--rule", action="append", default=[])
    p.add_argument("--level", choices=("strong", "good"))
    p.add_argument("--out", type=Path, required=True)
    p = sub.add_parser("freeze")
    p.add_argument("--dest", type=Path, required=True)
    p.add_argument("--commit", help="Copy this commit instead of the working files")
    p.add_argument("--registry", type=Path)
    p.add_argument("--cache", type=Path, help="Extracted game data and prices, by default data/cache")
    p = sub.add_parser("rescore")
    p.add_argument("--engine", type=Path, required=True)
    p.add_argument("--picked", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--boss-runs", type=int, default=1200)
    p.add_argument("--map-runs", type=int, default=840)
    p.add_argument("--seed", type=int, default=50000)
    p = sub.add_parser("compare")
    p.add_argument("--on", type=Path, required=True)
    p.add_argument("--off", type=Path, required=True)
    p.add_argument("--limit", type=float, default=MOVE_LIMIT)
    p.add_argument("--playable", action="store_true", help="Also ask whether each build still works without the rules")
    p.add_argument("--out", type=Path)
    a = ap.parse_args(argv)
    if a.command in ("pick", "off"):
        a.out.parent.mkdir(parents=True, exist_ok=True)
    if a.command == "pick":
        rows = pick(read_rows(a.cohort), a.also, a.top)
        with a.out.open("x", encoding="utf-8", newline="\n") as file:
            file.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
        print(f"{len(rows)} builds")
        return 0
    if a.command == "off":
        from poe2_engine.mechanic_primitives import DEFAULT_INTERACTIONS_PATH

        raw, done = switch_off(json.loads(DEFAULT_INTERACTIONS_PATH.read_text(encoding="utf-8")), a.rule, a.level)
        with a.out.open("x", encoding="utf-8", newline="\n") as file:
            file.write(json.dumps(raw, indent=2, ensure_ascii=False) + "\n")
        print("off: " + (", ".join(done) or "none"))
        return 0
    if a.command == "freeze":
        print(f"{freeze(a.dest, commit=a.commit, registry=a.registry, cache=a.cache)} source files")
        return 0
    if a.command == "rescore":
        return rescore(a.engine, a.picked, a.out, workers=a.workers, boss_runs=a.boss_runs, map_runs=a.map_runs,
                       seed=a.seed)
    found = compare(read_rows(a.on), read_rows(a.off), limit=a.limit, playable=a.playable)
    text = json.dumps(found, indent=1, ensure_ascii=False)
    if a.out:
        a.out.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 1 if found["flags"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
