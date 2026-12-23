"""Strict checks on `verified_interactions.json`, separate from coverage bookkeeping.

Three kinds of finding, kept apart on purpose:

- error            The file is malformed. Loading it in strict mode fails.
- credit_blocker   A `verified` rule lacks mandatory evidence. It may not earn credit until fixed.
                   This is an unmet scoring prerequisite.
- note             A gap the migration report lists but does not yet enforce.

An audit scheduling blocker (`coverage.blocker`, an open coverage cell) is none of these. It says
when a review can happen. It never grants or removes credit.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

STATUSES = ("verified", "unverified_hypothesis", "disproved")
MODES = (
    "conditional_state", "shatter_burst", "shockwave_on_hit", "remnant_pickup", "chain_burst", "decay_detonation",
    "ailment_consume", "conditional_buff", "overkill_splash", "debuff_feed", "proxy_cull_stun", "projectile_bounce",
    "on_kill",
)
RULE_KEYS = {"id", "status", "producer", "consumer", "summary", "pricing_constraints", "evidence",
             "verification_questions", "coverage", "eligibility", "parts", "validation"}
PART_KEYS = {"kind", "state", "scope", "evidence", "next", "control", "assumptions", "depends_on", "unit", "range"}
PART_KINDS = ("fixed_value", "eligibility", "frequency", "benefit")
PART_STATES = ("supported", "unresolved", "excluded")
# How well a rule is proven decides its status. The log says who checked it, on what, and what would overturn it.
LEVEL_STATUS = {"strong": "verified", "good": "verified", "weak": "unverified_hypothesis", "against": "disproved"}
LOG_TEXT = ("patch", "checked_by", "refutation", "score_effect", "overturned_by")
LOG_KEYS = {"level", "checked", "sources", "rate", *LOG_TEXT}
PARKED_KEYS = {"effect", "measured_on", "returns_when"}
# Each evidence format names where its identifiers live. They are not interchangeable.
EVIDENCE_FORMATS: dict[str, tuple[str, set[str]]] = {
    "client_stat": ("client", {"client_build", "patch"}),
    "client_text": ("client", {"client_build", "patch", "row", "text"}),  # the game's own description of an effect
    "preview_config": ("preview", {"revision"}),
    "preview_description": ("preview", {"revision", "text"}),
    "official_text": ("official", {"url"}),
    "reference": ("web", {"url"}),
    "observed": ("observation", {"source", "conditions"}),
    "engine_control": ("engine", {"test"}),
}
NON_NEGATIVE = ("max_overlapping_explosions_per_target",)
POSITIVE = ("default_segment_spacing_m",)
TEST_REF = re.compile(r"tests/[\w/]+\.py::test_\w+")


@dataclass
class Findings:
    errors: list[str] = field(default_factory=list)
    credit_blockers: dict[str, list[str]] = field(default_factory=dict)
    notes: dict[str, list[str]] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.errors and not self.credit_blockers

    def block(self, rule_id: str, reason: str) -> None:
        self.credit_blockers.setdefault(rule_id, []).append(reason)

    def note(self, rule_id: str, reason: str) -> None:
        self.notes.setdefault(rule_id, []).append(reason)

    def to_dict(self) -> dict[str, Any]:
        return {"errors": self.errors, "credit_blockers": self.credit_blockers, "notes": self.notes}


def _test_exists(ref: str, root: Path) -> bool:
    if not TEST_REF.fullmatch(ref):
        return False
    path, name = ref.split("::")
    file = root / path
    return file.is_file() and f"def {name}(" in file.read_text(encoding="utf-8")


def _cycle(edges: dict[str, list[str]]) -> list[str]:
    remaining = set(edges)
    while remaining:
        ready = {k for k in remaining if not remaining.intersection(edges[k])}
        if not ready:
            return sorted(remaining)
        remaining -= ready
    return []


def _check_log(rid: str, row: dict[str, Any], patch: Any, f: Findings) -> None:
    """The evidence log of a rule. Its level and the rule's status may not disagree."""
    log, status = row["validation"], row.get("status")
    if not isinstance(log, dict):
        f.errors.append(f"{rid}: validation must be an object")
        return
    for key in sorted(set(log) - LOG_KEYS):
        f.errors.append(f"{rid}: validation has unsupported field {key!r}")
    level = log.get("level")
    if level not in LEVEL_STATUS:
        f.errors.append(f"{rid}: validation.level must be one of {tuple(LEVEL_STATUS)}")
        return
    if status != LEVEL_STATUS[level]:
        f.errors.append(f"{rid}: evidence level {level!r} means {LEVEL_STATUS[level]}, the rule says {status}")
    for key in LOG_TEXT:
        if not isinstance(log.get(key), str) or not log[key].strip():
            f.errors.append(f"{rid}: validation.{key} is required")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(log.get("checked", ""))):
        f.errors.append(f"{rid}: validation.checked must be a date like 2026-12-23")
    sources = log.get("sources")
    if not isinstance(sources, list) or not sources or any(not isinstance(s, str) or not s.strip() for s in sources):
        f.errors.append(f"{rid}: validation.sources must list what was checked")
    elif level == "strong" and len(set(sources)) < 2:
        f.errors.append(f"{rid}: a strong rule needs a second, independent source")
    rate = log.get("rate")
    if rate is not None and not (isinstance(rate, dict) and set(rate) == {"value", "unit", "basis"}
                                 and isinstance(rate["value"], (int, float)) and not isinstance(rate["value"], bool)
                                 and rate["value"] > 0 and str(rate["unit"]).strip() and str(rate["basis"]).strip()):
        f.errors.append(f"{rid}: validation.rate needs a positive value, a unit and its basis")
    if level == "good" and rate is None:
        f.errors.append(f"{rid}: a good rule is paid at a cautious rate, which validation.rate must name")
    if LEVEL_STATUS[level] == "verified" and log.get("patch") != patch:
        f.block(rid, f"validated for patch {log.get('patch')!r}, registry is {patch!r}")


def validate(raw: Any, *, root: Path | None = None, client_stats: Iterable[str] | None = None) -> Findings:
    """Validate the decoded registry.

    `root` enables the named-test check. `client_stats` (every stat ID in the game index) enables the
    identifier check. Without them those checks are skipped and reported as notes, never assumed passed.
    """
    f = Findings()
    if not isinstance(raw, dict) or not isinstance(raw.get("interactions"), list):
        f.errors.append("registry: expected an object with an interactions list")
        return f
    patch = raw.get("game_patch")
    if not isinstance(patch, str) or not patch.strip():
        f.errors.append("registry: game_patch is required")
    if not isinstance(raw.get("schema_version"), int):
        f.errors.append("registry: schema_version must be an integer")
    stats = None if client_stats is None else {str(s) for s in client_stats}
    rows = raw["interactions"]
    ids = [r.get("id") if isinstance(r, dict) else None for r in rows]
    for dup in sorted({i for i in ids if i is not None and ids.count(i) > 1}):
        f.errors.append(f"{dup}: duplicate ID")
    by_id = {r["id"]: r for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str)}
    rule_edges: dict[str, list[str]] = {}

    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not re.fullmatch(r"[a-z0-9_]+", row["id"]):
            f.errors.append(f"{row.get('id') if isinstance(row, dict) else row!r}: invalid or missing ID")
            continue
        rid = row["id"]
        for key in sorted(set(row) - RULE_KEYS):
            f.errors.append(f"{rid}: unsupported field {key!r}")
        status = row.get("status")
        if "status" not in row:
            f.errors.append(f"{rid}: status is required and may not default")
        elif status not in STATUSES:
            f.errors.append(f"{rid}: unsupported status {status!r}")
        for side in ("producer", "consumer"):
            end = row.get(side)
            if not isinstance(end, dict) or not str(end.get("name", "")).strip() or not str(end.get("kind", "")).strip():
                f.errors.append(f"{rid}: {side} needs a kind and a name")
        pc = row.get("pricing_constraints")
        if not isinstance(pc, dict) or pc.get("interaction_mode") not in MODES:
            f.errors.append(f"{rid}: pricing_constraints.interaction_mode must be one of the supported modes")
            pc = pc if isinstance(pc, dict) else {}
        for key in NON_NEGATIVE:
            if key in pc and (isinstance(pc[key], bool) or not isinstance(pc[key], int) or pc[key] < 0):
                f.errors.append(f"{rid}: {key} must be a non-negative integer, got {pc[key]!r}")
        for key in POSITIVE:
            if key in pc and (isinstance(pc[key], bool) or not isinstance(pc[key], (int, float)) or not pc[key] > 0):
                f.errors.append(f"{rid}: {key} must be positive, got {pc[key]!r}")
        for key in ("hit_limit_stat", "object_hp_stat", "shockwave_cd_ms_stat"):
            name = pc.get(key)
            if name and stats is not None and name not in stats:
                f.errors.append(f"{rid}: {key} {name!r} is not a client stat ID")

        ev = row.get("evidence")
        if ev is not None and not isinstance(ev, dict):
            f.errors.append(f"{rid}: evidence must be an object")
            ev = None
        stat_ids = (ev or {}).get("stat_ids")
        if ev is not None and stat_ids is not None and (
                not isinstance(stat_ids, list) or any(not isinstance(s, str) or not s.strip() for s in stat_ids)):
            f.errors.append(f"{rid}: evidence.stat_ids must be a list of stat IDs")
            stat_ids = []
        unresolved = sorted(s for s in (stat_ids or []) if stats is not None and s not in stats)

        parts = row.get("parts", {})
        if not isinstance(parts, dict):
            f.errors.append(f"{rid}: parts must be an object keyed by part ID")
            parts = {}
        part_edges: dict[str, list[str]] = {}
        for pid, part in parts.items():
            label = f"{rid}/{pid}"
            if not isinstance(part, dict):
                f.errors.append(f"{label}: part must be an object")
                continue
            for key in sorted(set(part) - PART_KEYS):
                f.errors.append(f"{label}: unsupported field {key!r}")
            if part.get("kind") not in PART_KINDS:
                f.errors.append(f"{label}: kind must be one of {PART_KINDS}")
            if "state" not in part or part.get("state") not in PART_STATES:
                f.errors.append(f"{label}: state is required and must be one of {PART_STATES}")
            if not str(part.get("scope", "")).strip():
                f.errors.append(f"{label}: scope is required")
            rng = part.get("range")
            if rng is not None and not (isinstance(rng, list) and len(rng) == 2 and all(
                    isinstance(x, (int, float)) and not isinstance(x, bool) for x in rng) and rng[0] <= rng[1]):
                f.errors.append(f"{label}: range must be [low, high] with low <= high")
            if rng is not None and not str(part.get("unit", "")).strip():
                f.errors.append(f"{label}: a range needs a unit")
            deps = part.get("depends_on", [])
            if not isinstance(deps, list) or any(d not in parts for d in deps):
                f.errors.append(f"{label}: depends_on must list parts of the same rule")
                deps = []
            part_edges[pid] = list(deps)
            for item in part.get("evidence", []) if isinstance(part.get("evidence", []), list) else [None]:
                if not isinstance(item, dict) or item.get("kind") not in EVIDENCE_FORMATS:
                    f.errors.append(f"{label}: evidence item needs a supported kind")
                    continue
                namespace, required = EVIDENCE_FORMATS[item["kind"]]
                if item.get("namespace") != namespace:
                    f.errors.append(f"{label}: {item['kind']} evidence belongs to namespace {namespace!r}")
                missing = sorted(k for k in required if not item.get(k))
                if missing:
                    f.errors.append(f"{label}: {item['kind']} evidence is missing {missing}")
                if item["kind"] in ("client_stat", "client_text") and item.get("patch") not in (None, patch):
                    f.block(rid, f"part {pid}: client evidence is for patch {item.get('patch')!r}, registry is {patch!r}")
                if item["kind"] == "engine_control" and root is not None and not _test_exists(str(item.get("test", "")), root):
                    f.errors.append(f"{label}: named test {item.get('test')!r} does not exist")
            control = part.get("control")
            if control is not None:
                if not isinstance(control, str) or not control.strip():
                    f.errors.append(f"{label}: empty control")
                elif not control.startswith("external:") and root is not None and not _test_exists(control, root):
                    f.errors.append(f"{label}: named control {control!r} does not exist")
            if part.get("state") == "supported":
                if not part.get("evidence"):
                    f.errors.append(f"{label}: a supported part needs evidence")
                for dep in deps:
                    if isinstance(parts.get(dep), dict) and parts[dep].get("state") != "supported":
                        f.errors.append(f"{label}: supported but depends on {dep!r}, which is {parts[dep].get('state')}")
            elif part.get("state") == "unresolved" and not str(part.get("next", "")).strip():
                f.errors.append(f"{label}: an unresolved part needs its next question")
        stuck = _cycle(part_edges)
        if stuck:
            f.errors.append(f"{rid}: dependency cycle between parts {stuck}")

        if "validation" in row:
            _check_log(rid, row, patch, f)
        elif status == "verified":
            f.note(rid, "no evidence level logged")
        cov = row.get("coverage") if isinstance(row.get("coverage"), dict) else {}
        parked = cov.get("parked")
        if parked is not None and not (isinstance(parked, dict) and set(parked) == PARKED_KEYS
                                       and all(isinstance(v, str) and v.strip() for v in parked.values())):
            f.errors.append(f"{rid}: coverage.parked needs {sorted(PARKED_KEYS)}")
        elif parked is not None and (cov.get("priority") != 3 or status != "unverified_hypothesis"):
            f.errors.append(f"{rid}: only an unverified rule of priority 3 can be parked")
        deps = cov.get("depends_on", [])
        deps = deps if isinstance(deps, list) else []
        rule_edges[rid] = [d for d in deps if d in by_id]
        for dep in deps:
            if dep not in by_id:
                f.errors.append(f"{rid}: depends on unknown rule {dep!r}")

        if status == "verified":
            if ev is None:
                f.block(rid, "no evidence recorded")
            else:
                if not ev.get("patch"):
                    f.block(rid, "evidence has no patch")
                elif ev.get("patch") != patch:
                    f.block(rid, f"evidence is for patch {ev.get('patch')!r}, registry is {patch!r}")
                if not stat_ids and not ev.get("url"):
                    f.block(rid, "evidence names no client stat and no source")
                if not str(ev.get("source", "")).strip():
                    f.block(rid, "evidence has no source")
            for stat in unresolved:
                f.block(rid, f"evidence cites {stat!r}, which is not a client stat ID")
            for dep in deps:
                if dep in by_id and by_id[dep].get("status") != "verified":
                    f.block(rid, f"depends on {dep}, which is {by_id[dep].get('status')}")
            if not parts:
                f.note(rid, "no parts declared: fixed value, eligibility, frequency and benefit are not separated")
            elif not any(p.get("kind") == "benefit" for p in parts.values() if isinstance(p, dict)):
                f.note(rid, "no realised-benefit part declared")
            if ev is not None and not ev.get("validation"):
                f.note(rid, "evidence does not say how it was validated")
            engine = (cov.get("systems") or {}).get("engine", {})
            if not (isinstance(engine, dict) and engine.get("state") == "tested" and engine.get("test")):
                f.note(rid, "no named engine regression in coverage")
        else:
            for stat in unresolved:
                f.note(rid, f"evidence cites {stat!r}, which is not a client stat ID")
            if status == "unverified_hypothesis" and not row.get("verification_questions"):
                f.errors.append(f"{rid}: a hypothesis needs a verification question")
        if stats is None and stat_ids:
            f.note(rid, "client stat IDs not checked: no game index supplied")

    stuck = _cycle(rule_edges)
    if stuck:
        f.errors.append(f"dependency cycle between rules {stuck}")
    return f


def client_stat_names(db: Path) -> set[str]:
    from .game_index import GameIndex

    with GameIndex(Path(db)) as gi:
        return {row[0] for row in gi.db.execute("SELECT name FROM stats")}
