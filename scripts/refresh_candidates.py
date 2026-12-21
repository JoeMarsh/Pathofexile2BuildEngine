"""Seed a fresh lane with independent trainer episodes for historical winners.

Only structural parent hints cross the revision boundary. This is a new search
around each winner, not a rescore of the exact old gear or an archive merge.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from pathlib import Path

from poe2_engine.economy import load_economy_snapshot
from poe2_engine.pob_runtime import apply_process_priority
from poe2_engine.sim import SIM_VERSION
from poe2_engine.trainer import (
    ArchiveEntry, MAPElitesArchive, _append_experience, _parallel_episode_entrypoint,
    archive_path_for_budget,
)

# Inputs read by _run_loadout. Deliberately omit old scores, configuration,
# package claims, decisions, verification flags, witnesses and popularity.
_PARENT_FIELDS = (
    "budget_tier", "main_nodes", "ascendancy_nodes", "supports", "combo_partner",
    "partner_supports", "equipped_uniques", "defense_profile", "offense_profile",
    "weapon_family", "empty_offhand", "giants_blood_shield", "dual_wield",
    "stat_axis", "skill_minion_id",
)


def prepare_candidates(archive_path, destination_jsonl) -> int:
    """Order historically verified winners by past fitness, then discard past scores."""
    archive = json.loads(Path(archive_path).read_bytes())
    rows = []
    for key, entry in archive["archetypes"].items():
        if entry.get("verified") is not True or entry.get("verification_violations"):
            continue
        if key != entry["archetype_key"] or key != f"{entry['ascendancy_name']}::{entry['main_skill']}":
            raise ValueError(f"Invalid source archive key {key}")
        parent = {k: entry[k] for k in _PARENT_FIELDS if k in entry}
        if not isinstance(parent.get("main_nodes"), list):
            raise ValueError(f"Missing tree for {key}")
        candidate = dict(arm_key=key, class_id=entry["class_id"], ascendancy_name=entry["ascendancy_name"],
                         main_skill=entry["main_skill"], parent=parent, playstyle=entry["playstyle"],
                         one_button=entry["one_button"])
        rows.append((-float(entry["fitness"]), key, candidate))
    dest = Path(destination_jsonl)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("x", encoding="utf-8") as out:
        for _, _, candidate in sorted(rows):
            print(json.dumps(candidate, sort_keys=True), file=out)
    return len(rows)


def _accepted(row, result):
    if not result.get("ok"):
        return None, result.get("error") or "episode_failed"
    rec = result["entry"]
    if (rec["archetype_key"] != row["arm_key"] or rec["budget_tier"] != row["parent"]["budget_tier"]
            or rec["playstyle"] != row["playstyle"] or rec["one_button"] != row["one_button"]):
        raise ValueError("Trainer result belongs to a different candidate or lane")
    if result["sim"].get("sim_version") != SIM_VERSION:
        raise ValueError("Unexpected simulator revision")
    if (rec.get("verified") is not True or rec.get("verification_violations")
            or result["verification"].get("valid") is not True or result["verification"].get("hard_violations")):
        return None, "verification_failed"
    if not math.isfinite(rec["fitness"]):
        return None, "invalid_fitness"
    return ArchiveEntry.from_dict(rec), "verified"


def _save(archive):
    # A worker or host interruption must leave the preceding checkpoint intact.
    dest = archive.path
    temp = dest.with_suffix(".refresh.tmp")
    try:
        archive.path = temp
        archive.save()
        temp.replace(dest)
    finally:
        archive.path = dest


def run_refresh_slice(queue_path, cache_dir, budget, playstyle, one_button, workers, deadline_epoch,
                      *, cancel_event=None, tree_iterations=40, max_candidates=None, game_data=None) -> dict:
    """Run until the dispatch cutoff, draining already started work before returning.

    Use a dedicated fresh lane. The archive is the authoritative resume cursor.
    The adjacent results log and experience log are diagnostic only.
    """
    queue, cache = Path(queue_path).resolve(), Path(cache_dir).resolve()
    if workers < 1 or tree_iterations < 1 or not math.isfinite(deadline_epoch):
        raise ValueError("Invalid replay budget")
    raw = queue.read_bytes()
    rows = [json.loads(line) for line in raw.splitlines()]
    for row in rows:
        if (row["parent"]["budget_tier"], row["playstyle"], row["one_button"]) != (budget, playstyle, one_button):
            raise ValueError("Candidate belongs to another lane")
    path = archive_path_for_budget(budget, cache, one_button, playstyle)
    archive = MAPElitesArchive(path)
    identity = dict(queue=hashlib.sha256(raw).hexdigest(), version=SIM_VERSION, tree_iterations=tree_iterations)
    if path.exists():
        state = archive.discovery_state.get("refresh", {})
        if (state.get("identity") != identity or set(archive.discovery_state) != {"refresh"}
                or archive.total_episodes != len(archive.archetypes)
                or set(archive.archetypes) != {key for key, status in state["done"].items() if status == "verified"}):
            raise ValueError("Refusing to seed a different, corrupt or already trained archive")
    else:
        state = archive.discovery_state["refresh"] = dict(identity=identity, done={})
    done = state["done"]
    economy = load_economy_snapshot(cache_dir=cache, allow_network=False).to_dict()
    pending = iter((index, row) for index, row in enumerate(rows, 1) if row["arm_key"] not in done)
    submitted = 0
    from poe2_engine.discovery_log import RunLog
    audit = RunLog(cache / "replay.json", "refresh", 82000) if game_data is not None else None
    active = {}
    with ProcessPoolExecutor(max_workers=workers, initializer=apply_process_priority,
                             initargs=("low",)) as pool:
        while True:
            while (len(active) < workers and time.time() < deadline_epoch - 90
                   and (max_candidates is None or submitted < max_candidates)
                   and not (cancel_event is not None and cancel_event.is_set())):
                next_row = next(pending, None)
                if next_row is None:
                    break
                index, row = next_row
                task = dict(row, ep_idx=index, seed=82000 + index, budget_name=budget,
                            mode="seeded", tree_iterations=tree_iterations, enable_crossover=False,
                            discovery_base_source=False, package_search=not one_button,
                            early_partner_search=not one_button,
                            economy=economy, cache_dir=str(cache))
                if audit:
                    audit.begin(task)
                active[pool.submit(_parallel_episode_entrypoint, task)] = (row, index)
                submitted += 1
            if not active:
                break
            for future in wait(active, return_when=FIRST_COMPLETED).done:
                row, index = active.pop(future)
                result = future.result()
                entry, status = _accepted(row, result)
                if audit:
                    audit.finish(index, game_data, result, None, entry)
                key = row["arm_key"]
                done[key] = "verified" if entry else "rejected"
                if entry:
                    archive.record(entry)
                    _append_experience(entry, result["sim"], path=cache / "sim_experience.jsonl")
                _save(archive)
                with queue.with_suffix(".results.jsonl").open("a", encoding="utf8") as log:
                    print(json.dumps(dict(arm_key=key, status=status, version=SIM_VERSION,
                                          violations=(result.get("verification") or {}).get("hard_violations"),
                                          fitness=entry.fitness if entry else None)), file=log)
    return dict(submitted=submitted, completed=len(done), verified=len(archive.archetypes),
                failed=len(done) - len(archive.archetypes), remaining=len(rows) - len(done), archive=str(path))
