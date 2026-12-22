"""One shared record for every credited or denied mechanic contribution.

A consumer that prices a registry rule appends `CreditDecision` rows. Search
keeps the compact summary. Shortlisted builds keep the full rows. Reconcile the
allowed amounts against the actual score delta with `reconcile`.

Nothing here grants credit. The pricer decides. This module only makes the
decision inspectable and comparable across consumers.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Iterable

PREREQUISITE_STATES = ("established", "missing", "unknown", "violated")


@dataclass(frozen=True)
class EventEvidence:
    """Observed facts about one priced window, supplied by an instrumented source.

    Official scoring entry points take no such argument, so a socket, a forced
    setting or a bare witness can never establish these facts. `source` names
    the trace or control that observed them.
    """

    source: str
    producer_active: bool = False
    proximity: str = "unknown"  # established | distant | unknown
    paid_actions_in_window: float | None = None  # None = not observed

    def __post_init__(self) -> None:
        if not str(self.source).strip():
            raise ValueError("EventEvidence needs a named source")
        if self.proximity not in ("established", "distant", "unknown"):
            raise ValueError(f"Unsupported proximity {self.proximity!r}")


@dataclass(frozen=True)
class CreditDecision:
    rule_id: str
    status: str  # registry status at decision time, or "unknown"
    component: str  # rule part or pricing component, e.g. "interval_bolts"
    actor: str  # producer / owner of the effect
    action: str  # the consuming or triggering action
    allowed: bool
    reason: str  # empty when allowed, otherwise the first failed condition
    amount: float = 0.0  # allowed quantity in `unit`
    denied_amount: float = 0.0  # quantity that was requested and withheld
    unit: str = "events"
    target: str = "boss"
    window_s: float = 0.0
    prerequisites: tuple[tuple[str, str], ...] = ()  # (name, PREREQUISITE_STATES)
    resources_paid: tuple[tuple[str, float], ...] = ()
    source: str = ""  # consumer path that made the decision

    def to_dict(self) -> dict[str, Any]:
        row = asdict(self)
        row["prerequisites"] = {k: v for k, v in self.prerequisites}
        row["resources_paid"] = {k: v for k, v in self.resources_paid}
        return row


def decision(rule: Any, component: str, actor: str, action: str, *, allowed: bool, reason: str = "",
             amount: float = 0.0, denied_amount: float = 0.0, unit: str = "events", window_s: float = 0.0,
             prerequisites: dict[str, str] | None = None, resources_paid: dict[str, float] | None = None,
             source: str = "", target: str = "boss") -> CreditDecision:
    prereq = tuple(sorted((prerequisites or {}).items()))
    for name, state in prereq:
        if state not in PREREQUISITE_STATES:
            raise ValueError(f"Unsupported prerequisite state {state!r} for {name!r}")
    if allowed and (reason or any(state != "established" for _, state in prereq)):
        raise ValueError("An allowed decision needs every prerequisite established and no denial reason")
    if not allowed and not reason:
        raise ValueError("A denied decision needs a reason")
    return CreditDecision(
        rule_id=str(getattr(rule, "id", rule) or ""), status=str(getattr(rule, "status", "unknown") or "unknown"),
        component=component, actor=actor, action=action, allowed=allowed, reason=reason,
        amount=round(float(amount if allowed else 0.0), 4), denied_amount=round(float(denied_amount), 4),
        unit=unit, target=target, window_s=round(float(window_s), 4), prerequisites=prereq,
        resources_paid=tuple(sorted((k, round(float(v), 4)) for k, v in (resources_paid or {}).items())),
        source=source,
    )


def summarize(decisions: Iterable[CreditDecision]) -> dict[str, Any]:
    """Compact per-rule totals for search logs."""
    out: dict[str, dict[str, Any]] = {}
    for d in decisions:
        row = out.setdefault(d.rule_id, {"status": d.status, "allowed": {}, "denied": {}})
        if d.allowed:
            row["allowed"][d.component] = round(row["allowed"].get(d.component, 0.0) + d.amount, 4)
        else:
            row["denied"][d.component] = d.reason
    return out


@dataclass(frozen=True)
class Reconciliation:
    ok: bool
    credited: float
    observed_delta: float
    unexplained: float
    tolerance: float
    unverified_rules: tuple[str, ...] = field(default_factory=tuple)


def reconcile(decisions: Iterable[CreditDecision], observed_delta: float, *, unit: str = "dps",
              tolerance: float = 0.01) -> Reconciliation:
    """Compare allowed `unit` amounts with the score delta a consumer actually applied.

    Fails when the consumer applied more than the decisions allow, or when an
    allowed row belongs to a rule that is not verified.
    """
    rows = list(decisions)
    credited = sum(d.amount for d in rows if d.allowed and d.unit == unit)
    bad = tuple(sorted({d.rule_id for d in rows if d.allowed and d.status != "verified"}))
    limit = max(tolerance, abs(credited) * tolerance)
    unexplained = float(observed_delta) - credited
    return Reconciliation(ok=unexplained <= limit and not bad, credited=round(credited, 4),
                          observed_delta=round(float(observed_delta), 4), unexplained=round(unexplained, 4),
                          tolerance=round(limit, 4), unverified_rules=bad)
