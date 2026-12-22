"""OPT1 and S1 interface: a saved stream of every proposal, kept or rejected, that can be replayed.

One JSON line per proposal with its identity, what proposed it, the seeds and resources it used,
its objectives, and the reason it was rejected if it was. Two selection policies can then be
compared on the SAME stream without re-running search. This module records and replays. It does
not change how the trainer selects.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any, Callable, Iterable

SCHEMA = 1
REQUIRED = ("seq", "candidate_id", "group", "proposal", "seeds", "resources", "objectives", "qualified", "rejection")
# The four measured outcomes, all "higher is better", all taken from the simulation report that scored
# the proposal (screening or polishing seeds, never the held-out qualification seeds):
#   maps_per_hour            completed T15 maps per hour of simulated play
#   boss_kills_per_hour      pinnacle boss kills per hour of simulated attempts
#   deathless_map_rate       share of map runs finished without a death
#   first_attempt_kill_rate  share of boss attempts killed on the first attempt
OBJECTIVES = ("maps_per_hour", "boss_kills_per_hour", "deathless_map_rate", "first_attempt_kill_rate")
# Fields that vary between two honest runs of the same proposals. Excluded from the content digest.
VOLATILE = ("worker_seconds", "wall_seconds", "recorded_at")


class StreamError(ValueError):
    pass


def candidate_id(identity: dict[str, Any]) -> str:
    """Stable identity from what the candidate IS (skills, tree, gear, set, role), never from its score."""
    return hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()[:20]


IDENTITY_FIELDS = (
    "class_name", "ascendancy_name", "main_skill", "supports", "spirit_gems", "main_nodes", "ascendancy_nodes",
    "weapon_set1_nodes", "weapon_set2_nodes", "attribute_choices", "budget_tier", "playstyle", "one_button",
    "character_level", "combo_partner", "partner_supports", "clear_skill", "anoint_notable", "keystones",
    "weapon_family", "empty_offhand", "dual_wield", "giants_blood_shield", "custom_rare_items", "custom_jewel_raw",
    "socket_jewels", "skill_minion_id",
)


def entry_identity(entry: Any) -> dict[str, Any]:
    """What an archive entry IS: skills, trees, gear and mode. No score, time or evidence field."""
    get = entry.get if isinstance(entry, dict) else (lambda k, d=None: getattr(entry, k, d))
    out = {k: get(k) for k in IDENTITY_FIELDS}
    out["equipped_uniques"] = sorted(str(u.get("name", "")) for u in (get("equipped_uniques") or ()) if isinstance(u, dict))
    for k in ("main_nodes", "ascendancy_nodes", "weapon_set1_nodes", "weapon_set2_nodes"):
        out[k] = sorted(out[k] or ())
    return json.loads(json.dumps(out, sort_keys=True, default=str))


def row(seq: int, identity: dict[str, Any], *, group: str, proposal: dict[str, Any], seeds: dict[str, int],
        resources: dict[str, float], objectives: dict[str, float] | None, qualified: bool, rejection: str = "",
        scalar: float | None = None, artifact_id: str = "", manifest_id: str = "",
        episode: int | None = None, screening: dict[str, Any] | None = None,
        independent_qualification: dict[str, Any] | None = None) -> dict[str, Any]:
    """One proposal. `qualified` means admissible to selection after screening (verified, no violations).

    It is not independent qualification. That is reported separately in `independent_qualification`,
    which comes from held-out seeds and never feeds selection. A measured objective that is missing
    stays missing (None). It is never filled with a default.
    """
    if qualified and rejection:
        raise StreamError("a qualified candidate has no rejection reason")
    if not qualified and not rejection:
        raise StreamError("a rejected candidate needs its reason")
    if qualified and (objectives is None or any(k not in objectives for k in OBJECTIVES)):
        raise StreamError(f"a qualified candidate needs every objective: {OBJECTIVES}")
    if qualified and all(objectives[k] is None for k in OBJECTIVES):
        raise StreamError("a qualified candidate needs at least one measured objective")
    for name, value in (objectives or {}).items():
        if value is None:
            continue
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
            raise StreamError(f"objective {name} must be a finite number")
    out = {"schema": SCHEMA, "seq": int(seq), "candidate_id": candidate_id(identity), "identity": identity,
           "group": group, "proposal": proposal, "seeds": dict(seeds), "resources": dict(resources),
           "objectives": dict(objectives or {}), "scalar": scalar, "qualified": bool(qualified),
           "rejection": rejection, "artifact_id": artifact_id, "manifest_id": manifest_id}
    if episode is not None:
        out["episode"] = int(episode)
    if screening is not None:
        out["screening"] = dict(screening)
    if independent_qualification is not None:
        out["independent_qualification"] = dict(independent_qualification)
    return out


def write(path: Path, rows: Iterable[dict[str, Any]]) -> str:
    """Write the stream once. Returns its digest. Refuses to overwrite: a stream is a record."""
    path = Path(path)
    if path.exists():
        raise StreamError(f"{path} exists. A saved stream is never rewritten.")
    rows = list(rows)
    _check(rows)
    text = "".join(json.dumps(r, sort_keys=True, separators=(",", ":")) + "\n" for r in rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _check(rows: list[dict[str, Any]]) -> None:
    for i, r in enumerate(rows):
        missing = [k for k in REQUIRED if k not in r]
        if missing:
            raise StreamError(f"row {i} is missing {missing}")
        if r.get("schema") != SCHEMA:
            raise StreamError(f"row {i} has schema {r.get('schema')!r}")
        if r["seq"] != i:
            raise StreamError(f"row {i} has seq {r['seq']}: the stream has a gap, a duplicate or was reordered")
        if candidate_id(r.get("identity") or {}) != r["candidate_id"]:
            raise StreamError(f"row {i} identity does not match its candidate_id")
        if bool(r["qualified"]) == bool(r["rejection"]):
            raise StreamError(f"row {i} must be either qualified or rejected with a reason")


def read(path: Path, expected_digest: str = "") -> list[dict[str, Any]]:
    data = Path(path).read_bytes()
    if expected_digest and hashlib.sha256(data).hexdigest() != expected_digest:
        raise StreamError("stream bytes do not match the recorded digest")
    try:
        rows = [json.loads(line) for line in data.decode("utf-8").splitlines() if line.strip()]
    except ValueError as exc:
        raise StreamError(f"{path} has an unreadable row, probably an interrupted write: {exc}") from exc
    _check(rows)
    return rows


def content_digest(rows: Iterable[dict[str, Any]]) -> str:
    """Digest of what was proposed and measured, independent of completion order and of timing."""
    def clean(r: dict[str, Any]) -> dict[str, Any]:
        body = {k: v for k, v in r.items() if k != "seq"}
        body["resources"] = {k: v for k, v in (r.get("resources") or {}).items() if k not in VOLATILE}
        return body
    ordered = sorted((clean(r) for r in rows), key=lambda r: (r.get("episode", -1), r["candidate_id"], json.dumps(r, sort_keys=True)))
    return hashlib.sha256(json.dumps(ordered, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


class Recorder:
    """Append proposals to a stream as a trainer produces them. Safe to reopen after an interruption.

    Reopening validates every stored row, continues the sequence and refuses an episode that is
    already recorded, so a resumed run cannot leave a gap or a duplicate. A torn last line from an
    interrupted write is reported, never silently dropped.
    """

    def __init__(self, path: Path, *, manifest_id: str = "") -> None:
        self.path = Path(path)
        self.manifest_id = manifest_id
        self.rows = read(self.path) if self.path.exists() else []
        other = {r.get("manifest_id") for r in self.rows} - {manifest_id}
        if other:
            raise StreamError(f"{self.path} was recorded under other inputs ({sorted(map(str, other))}). Use a new stream.")
        self.episodes = {r["episode"] for r in self.rows if "episode" in r}
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def next_seq(self) -> int:
        return len(self.rows)

    def append(self, identity: dict[str, Any], **fields: Any) -> dict[str, Any]:
        episode = fields.get("episode")
        if episode is not None and episode in self.episodes:
            raise StreamError(f"episode {episode} is already in the stream")
        fields.setdefault("manifest_id", self.manifest_id)
        record = row(self.next_seq, identity, **fields)
        with open(self.path, "a", encoding="utf-8", newline="") as fh:
            fh.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")
            fh.flush()
        self.rows.append(json.loads(json.dumps(record)))
        if episode is not None:
            self.episodes.add(episode)
        return record

    def digest(self) -> str:
        return hashlib.sha256(self.path.read_bytes()).hexdigest() if self.path.exists() else hashlib.sha256(b"").hexdigest()


def _measured(objectives: dict[str, Any]) -> bool:
    return all(objectives.get(k) is not None for k in OBJECTIVES)


def dominates(a: dict[str, float], b: dict[str, float]) -> bool:
    return all(a[k] >= b[k] for k in OBJECTIVES) and any(a[k] > b[k] for k in OBJECTIVES)


def select_scalar(rows: list[dict[str, Any]], keep: int = 1) -> dict[str, list[str]]:
    """Control policy A: per group, the highest scalar among qualified candidates. Ties break by candidate_id."""
    out: dict[str, list[str]] = {}
    for group in sorted({r["group"] for r in rows}):
        pool = {r["candidate_id"]: r for r in rows if r["group"] == group and r["qualified"] and r["scalar"] is not None}
        ranked = sorted(pool.values(), key=lambda r: (-r["scalar"], r["candidate_id"]))
        out[group] = [r["candidate_id"] for r in ranked[:keep]]
    return out


def select_frontier(rows: list[dict[str, Any]], keep: int = 8) -> dict[str, list[str]]:
    """Retention policy B: per group, up to `keep` non-dominated qualified candidates, deterministic order."""
    out: dict[str, list[str]] = {}
    for group in sorted({r["group"] for r in rows}):
        # A row with a missing objective cannot be placed on a frontier. It stays in the stream.
        pool = {r["candidate_id"]: r for r in rows if r["group"] == group and r["qualified"] and _measured(r["objectives"])}
        front = [r for r in pool.values()
                 if not any(dominates(o["objectives"], r["objectives"]) for o in pool.values() if o is not r)]
        front.sort(key=lambda r: (-(r["scalar"] if r["scalar"] is not None else -math.inf), r["candidate_id"]))
        out[group] = [r["candidate_id"] for r in front[:keep]]
    return out


def replay(rows: list[dict[str, Any]], policy: Callable[[list[dict[str, Any]]], dict[str, list[str]]]) -> dict[str, Any]:
    picked = policy(rows)
    result = {"selected": picked, "candidates": len(rows), "qualified": sum(r["qualified"] for r in rows),
              "rejections": {}, "resources": {}}
    for r in rows:
        if r["rejection"]:
            result["rejections"][r["rejection"]] = result["rejections"].get(r["rejection"], 0) + 1
        for name, value in r["resources"].items():
            result["resources"][name] = round(result["resources"].get(name, 0.0) + float(value), 6)
    result["digest"] = hashlib.sha256(json.dumps(result, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return result


def compare(rows: list[dict[str, Any]], a: Callable = select_scalar, b: Callable = select_frontier) -> dict[str, Any]:
    """Both policies on one stream: same proposals, same resources, only retention differs."""
    ra, rb = replay(rows, a), replay(rows, b)
    groups = sorted(ra["selected"])
    return {
        "candidates": len(rows), "groups": len(groups), "resources_equal": ra["resources"] == rb["resources"],
        "a_digest": ra["digest"], "b_digest": rb["digest"],
        "a_winner_on_b_frontier": sum(1 for g in groups if set(ra["selected"][g]) <= set(rb["selected"][g])),
        "groups_with_extra_choice": sum(1 for g in groups if len(rb["selected"][g]) > len(ra["selected"][g])),
        "empty_groups": sum(1 for g in groups if not rb["selected"][g]),
        "per_group": {g: {"a": ra["selected"][g], "b": rb["selected"][g]} for g in groups},
    }
