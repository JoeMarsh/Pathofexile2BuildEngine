"""One place that decides whether an archive entry may enter official ranking or export.

Missing evidence is unknown. Unknown never qualifies. Every exclusion keeps a reason,
and counts reconcile: considered = qualified + excluded.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from math import isfinite
from typing import Any, Iterable

QUALIFIED = "qualified"
UNKNOWN = "unknown"
FAILED = "failed"
EXPERIMENTAL = "experimental"
ROLES = ("softcore", "hardcore", "balanced")


@dataclass(frozen=True)
class EntryEvidence:
    key: str
    role: str
    status: str
    reasons: tuple[str, ...] = ()

    @property
    def qualified(self) -> bool:
        return self.status == QUALIFIED

    def to_dict(self) -> dict[str, Any]:
        return {"key": self.key, "role": self.role, "status": self.status, "reasons": list(self.reasons)}


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def entry_evidence(entry: Any, *, role: str = "", key: str = "", experimental_lane: bool = False) -> EntryEvidence:
    """Classify one entry for one role. `role` defaults to the entry's own playstyle."""
    role = role or str(getattr(entry, "playstyle", "") or "softcore")
    key = key or str(getattr(entry, "archetype_key", ""))
    failed: list[str] = []
    unknown: list[str] = []

    verified = getattr(entry, "verified", None)
    violations = getattr(entry, "verification_violations", None)
    if verified is False:
        failed.append("verification_failed")
    elif verified is not True:
        unknown.append("verification_not_recorded")
    if violations:
        failed.append(f"unresolved_violations({len(violations)})")
    elif violations is None or not isinstance(violations, (list, tuple)):
        unknown.append("violations_not_recorded")

    for name in ("fitness", "effective_dps"):
        if not _number(getattr(entry, name, None)):
            failed.append(f"{name}_not_finite")
    if _number(getattr(entry, "effective_dps", None)) and entry.effective_dps <= 1.0:
        failed.append("no_damage")

    rules = getattr(entry, "experimental_rules", None) or []
    if (rules or getattr(entry, "experimental_fitness", None) is not None) and not experimental_lane:
        # A paired experimental score may sit beside an official score, but an entry that only
        # exists because of unverified rules never enters an official list.
        return EntryEvidence(key, role, EXPERIMENTAL, tuple(["experimental_rules:" + ",".join(sorted(rules))]
                                                           + failed + unknown))

    if role == "hardcore":
        stress = getattr(entry, "hc_stress_passed", None)
        if stress is False:
            failed.append("hc_stress_failed_or_not_run")
        elif stress is not True:
            unknown.append("hc_stress_not_recorded")
        ps = getattr(entry, "playstyle", None)
        if ps != "hardcore":
            unknown.append(f"evaluated_for_{ps or 'unrecorded'}_not_hardcore")

    if failed:
        return EntryEvidence(key, role, FAILED, tuple(failed + unknown))
    if unknown:
        return EntryEvidence(key, role, UNKNOWN, tuple(unknown))
    return EntryEvidence(key, role, QUALIFIED)


def is_official(entry: Any, *, role: str = "") -> bool:
    return entry_evidence(entry, role=role).qualified


@dataclass
class QualificationReport:
    """Per-role counts with every exclusion kept. Evidence stays keyed to the exact entry."""

    rows: list[EntryEvidence] = field(default_factory=list)

    def add(self, evidence: EntryEvidence) -> EntryEvidence:
        self.rows.append(evidence)
        return evidence

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for role in sorted({r.role for r in self.rows}):
            rows = [r for r in self.rows if r.role == role]
            by_status = Counter(r.status for r in rows)
            reasons = Counter(reason.split("(")[0].split(":")[0] for r in rows if not r.qualified for reason in r.reasons)
            out[role] = {
                "considered": len(rows),
                "qualified": by_status.get(QUALIFIED, 0),
                "excluded": len(rows) - by_status.get(QUALIFIED, 0),
                "by_status": dict(sorted(by_status.items())),
                "exclusion_reasons": dict(sorted(reasons.items())),
            }
            assert out[role]["considered"] == out[role]["qualified"] + out[role]["excluded"]
        return out

    def exclusions(self) -> list[dict[str, Any]]:
        return [r.to_dict() for r in self.rows if not r.qualified]


def partition(entries: Iterable[tuple[str, Any]], *, role: str,
              report: QualificationReport | None = None) -> tuple[dict[str, Any], QualificationReport]:
    """Split (key, entry) pairs into the qualified map and a report that keeps the rest with reasons."""
    report = report if report is not None else QualificationReport()
    kept: dict[str, Any] = {}
    for key, entry in entries:
        if report.add(entry_evidence(entry, role=role, key=key)).qualified:
            kept[key] = entry
    return kept, report


def role_qualification(entry: Any, *, role: str = "", key: str = "", manifest_id: str | None = None,
                       reopened_fingerprint: dict[str, Any] | None = None) -> EntryEvidence:
    """Whether an entry may be presented as qualified in simulation for a role.

    This is stricter than `entry_evidence`, which only decides whether an entry may be listed at all.
    It needs everything that does, plus a stored independent assessment that is a complete pass at a
    qualifying stage for this role, made under the inputs now in force. A `certified` flag alone, a
    legacy row, a contender stage or an assessment of other numbers confers nothing.
    """
    from .finalist_qualification import problems

    base = entry_evidence(entry, role=role, key=key)
    reasons = list(base.reasons) if not base.qualified else []
    reasons += problems(getattr(entry, "qualification", None), role=base.role, manifest_id=manifest_id,
                        reopened_fingerprint=reopened_fingerprint)
    owner = getattr(entry, "inputs", None)
    if manifest_id is not None and (not isinstance(owner, dict) or owner.get("manifest_id") != manifest_id):
        reasons.append("entry_from_other_or_unpinned_inputs")
    if not reasons:
        return EntryEvidence(base.key, base.role, QUALIFIED)
    status = base.status if not base.qualified else (
        UNKNOWN if "qualification_not_recorded" in reasons else FAILED)
    return EntryEvidence(base.key, base.role, status, tuple(reasons))
