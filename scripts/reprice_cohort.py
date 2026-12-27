"""Freeze a union of existing archives, then reduce only newly verified replay results."""
import argparse
from collections import Counter
from dataclasses import replace
import hashlib
import json
import math
from pathlib import Path
import tempfile

from poe2_engine.trainer import ArchiveEntry, MAPElitesArchive, archive_path_for_budget
from poe2_engine.sim import SIM_VERSION
from poe2_engine.scoring import normalize_playstyle


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def identity(entry):
    return digest(json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode())


def lane(entry):
    return archive_path_for_budget(entry.budget_tier, Path("."), entry.one_button, entry.playstyle).name


def collect(cache, checkpoints, dest, index=None):
    sources = list(sorted(cache.glob("map_elites*.json")))
    if not sources:
        raise ValueError("No current archives")
    for folder in checkpoints:
        files = sorted(folder.glob("*/*/map_elites*.json"))
        if not files:
            raise ValueError(f"No snapshots in {folder}")
        sources.extend(files)
    cohort = {}
    manifest = {}
    current = {}
    for path in sources:
        raw = path.read_bytes()
        source = str(path.resolve())
        if path.parent != cache:
            meta = json.loads(path.with_name("snapshot.json").read_bytes())
            if meta["archive"] != path.name or meta["sha256"] != digest(raw):
                raise ValueError(f"Bad checkpoint: {path}")
        elif raw != path.read_bytes():
            raise ValueError(f"Unstable source: {path}")
        archive = json.loads(raw)
        if path.parent == cache:
            current[path.name] = archive["archetypes"]
        manifest[source] = dict(sha256=digest(raw), episodes=archive["total_episodes"])
        for table in ("archetypes", "cells", "partner_elites"):
            if table == "partner_elites" and table not in archive:
                continue
            manifest[source][table] = len(archive[table])
            for key, doc in archive[table].items():
                entry = ArchiveEntry.from_dict(doc)
                if lane(entry) != path.name:
                    raise ValueError(f"Unexpected lane in {path} for {key}")
                uid = identity(doc)
                row = cohort.setdefault(uid, dict(id=uid, entry=doc, source=source,
                                                 table=table, key=key, origins=[]))
                row["origins"].append([source, table, key])
    # Export can synthesize one-button variants from ordinary winners. Include
    # these too, without carrying a two-button rating over to the new variant.
    catalogue = {}
    if index:
        for bid, build in json.loads(index.read_bytes())["builds"].items():
            key = build["archetypeKey"]
            single = build["oneButton"]
            rows = []
            for mode in ("", "_hc"):
                name = "map_elites_endgame" + mode + ("_one_button" if single else "") + ".json"
                if key in current.get(name, {}):
                    rows.append(identity(current[name][key]))
            if single and not rows:
                for mode in ("", "_hc"):
                    name = "map_elites_endgame" + mode + ".json"
                    if key not in current.get(name, {}):
                        continue
                    doc = dict(current[name][key], one_button=True, clear_skill="",
                               combo_partner="", combo_mechanic="", partner_supports=[])
                    uid = identity(doc)
                    source = str(index.resolve())
                    row = cohort.setdefault(uid, dict(id=uid, entry=doc, source=source,
                                                     table="derived", key=key, origins=[]))
                    row["origins"].append([source, "derived", bid])
                    rows.append(uid)
                    break
            if not rows:
                raise ValueError(f"No source archive for {bid}")
            catalogue[bid] = rows
    dest.mkdir(parents=True, exist_ok=False)
    queue = dest / "entries.jsonl"
    with queue.open("x", encoding="utf8") as file:
        for uid in sorted(cohort):
            print(json.dumps(cohort[uid], ensure_ascii=False, separators=(",", ":")), file=file)
    summary = dict(entries=len(cohort), inputs=len(manifest), observations=sum(
        len(row["origins"]) for row in cohort.values()), sha256=digest(queue.read_bytes()))
    (dest / "sources.json").write_text(json.dumps(dict(**summary, archives=manifest), indent=2), encoding="utf8")
    if index:
        (dest / "catalogue.json").write_text(json.dumps(catalogue, indent=2), encoding="utf8")
    return summary


def reduce_results(cohort, results, dest):
    """Keep HC stress priority and original budgets. Never import historical rewards or scores."""
    if dest.exists():
        raise FileExistsError(dest)
    raw = (cohort / "entries.jsonl").read_bytes()
    meta = json.loads((cohort / "sources.json").read_bytes())
    if digest(raw) != meta["sha256"]:
        raise ValueError("Cohort changed")
    replay = json.loads(results.with_name("manifest.json").read_bytes())
    if (replay["sim"] != SIM_VERSION or
            [r["sha256"] for r in replay["inputs"]] != [meta["sha256"]]):
        raise ValueError("Replay input or simulator mismatch")
    expected = {}
    for line in raw.splitlines():
        row = json.loads(line)
        obj = ArchiveEntry.from_dict(row["entry"])
        researched = bool(obj.experimental_rules) or obj.experimental_fitness is not None
        expected[row["id"]] = (lane(obj), obj.archetype_key, researched)
    if len(expected) != meta["entries"]:
        raise ValueError("Invalid cohort size")
    outcomes = Counter()
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        stage = Path(tmp) / "archives"
        stage.mkdir()
        archives = {}
        # Completion order depends on worker count. Resolve exact ties by stable ID.
        with results.open(encoding="utf8") as file:
            for row in sorted(map(json.loads, file), key=lambda r: r["id"]):
                uid, status = row["id"], row["status"]
                if any(row[k] != replay[k] for k in ("seed", "map_runs", "boss_runs")):
                    raise ValueError(f"Different comparison budget for {uid}")
                if uid not in expected:
                    raise ValueError(f"Unexpected or duplicate result {uid}")
                name, key, researched = expected.pop(uid)
                outcomes[status] += 1
                if status == "rejected" and row.get("reasons") and not row.get("entry"):
                    continue
                if (status != "accepted" or row.get("xml_roundtrip_ok") is not True
                        or row.get("xml_roundtrip_checked") is not True):
                    raise ValueError(f"Unresolved result: {uid}")
                new = ArchiveEntry.from_dict(row["entry"])
                if (lane(new) != name or new.archetype_key != key or new.verified is not True
                        or new.verification_violations or not math.isfinite(new.fitness)):
                    raise ValueError(f"Unverified or mismatched entry: {uid}")
                # Legacy SSF rows used "balanced". The replay and lane filename
                # already use the normalized playstyle. Keep the export identical.
                new.playstyle = normalize_playstyle(new.playstyle)
                if name not in archives:
                    archives[name] = MAPElitesArchive(stage / name)
                # The official score never uses the scenario, so the scenario stays in its own archive. A build that
                # already came from a search with unproven rules keeps its mark and stays out of official lists.
                archives[name].record(new if researched else replace(new, experimental_fitness=None, experimental_rules=[]))
                if replay.get("paired"):
                    from poe2_engine.research_search import ASSUMPTIONS
                    if ((new.experimental_fitness is None) != (not new.experimental_rules)
                            or (new.experimental_fitness is not None and not math.isfinite(new.experimental_fitness))
                            or set(new.experimental_rules) - ASSUMPTIONS.keys()):
                        raise ValueError(f"Untraceable scenario: {uid}")
                    alt = "experimental/" + name
                    if alt not in archives:
                        archives[alt] = MAPElitesArchive(stage / alt)
                        archives[alt].experimental_search = True
                    archives[alt].record(new)
        if expected or not archives:
            raise ValueError(f"Missing results: {len(expected)}")
        stats = {}
        for name, archive in archives.items():
            archive.save()
            saved = MAPElitesArchive(stage / name)
            if (saved.total_episodes != archive.total_episodes or saved.archetypes != archive.archetypes
                    or saved.cells != archive.cells or saved.partner_elites != archive.partner_elites):
                raise ValueError(f"Archive did not round-trip: {name}")
            stats[name] = dict(episodes=archive.total_episodes, archetypes=len(archive.archetypes),
                               cells=len(archive.cells), sha256=digest((stage / name).read_bytes()))
        summary = dict(sim=SIM_VERSION, replay=replay, input_sha256=meta["sha256"], results_sha256=digest(results.read_bytes()),
                       outcomes=outcomes, archives=stats)
        (stage / "repriced.json").write_text(json.dumps(summary, indent=2), encoding="utf8")
        stage.rename(dest)
        return summary


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="action", required=True)
    make = sub.add_parser("collect")
    make.add_argument("--cache", type=Path, required=True)
    make.add_argument("--checkpoints", action="append", type=Path, default=[])
    make.add_argument("--index", type=Path, help="Also include derived catalogue one-button variants")
    merge = sub.add_parser("merge")
    merge.add_argument("--cohort", type=Path, required=True)
    merge.add_argument("--results", type=Path, required=True)
    for parser in (make, merge):
        parser.add_argument("--out", type=Path, required=True)
    args = cli.parse_args()
    print(json.dumps(collect(args.cache, args.checkpoints, args.out, args.index) if args.action == "collect"
                     else reduce_results(args.cohort, args.results, args.out), indent=2))
