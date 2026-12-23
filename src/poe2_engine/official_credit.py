"""The one gate for favourable credit that is tied to a registry rule but priced outside the proxy pricer.

Simulation and scoring helpers that grant a benefit for a named skill ask `allowed(rule_id, ...)`.
Official evaluation gets the benefit only when the rule is `verified` (and the named part, if the
rule declares parts, is supported). A paired research experiment may apply an
`unverified_hypothesis` it explicitly lists. A disproved or unknown rule never applies.

Wrap a run in `trace()` to collect one `CreditDecision` per distinct question asked.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator

from .credit_decisions import CreditDecision, decision

_trace: ContextVar[dict | None] = ContextVar("official_credit_trace", default=None)


@contextmanager
def trace() -> Iterator[list[CreditDecision]]:
    """Collect the decisions made inside the block. Repeated identical questions are stored once."""
    rows: list[CreditDecision] = []
    token = _trace.set({"rows": rows, "seen": set()})
    try:
        yield rows
    finally:
        _trace.reset(token)


def status_of(rule_id: str) -> tuple[Any, str]:
    from .mechanic_primitives import load_verified_interactions

    rule = load_verified_interactions().get(rule_id)
    return rule, (rule.status if rule is not None else "unknown")


def cautious_rate(rule_id: str) -> float:
    """The low rate at which a rule with counted footage is paid, `validation.rate` of the registry. 1 without one."""
    rule, _ = status_of(rule_id)
    rate = (getattr(rule, "validation", None) or {}).get("rate") if rule is not None else None
    return float(rate["value"]) if rate else 1.0


def allowed(rule_id: str, component: str, *, actor: str = "", action: str = "", amount: float = 0.0,
            unit: str = "multiplier", source: str = "") -> bool:
    """True when official evaluation may apply this favourable effect, or a listed experiment is active."""
    rule, status = status_of(rule_id)
    reason = ""
    if status == "verified":
        if not rule.is_verified:  # its own evidence is incomplete or belongs to another patch
            reason = "rule_blocked"
        elif rule.parts and not rule.part_supported(component):
            reason = f"part_not_supported:{component}"
    elif status == "unverified_hypothesis":
        reason = "rule_unverified"
    elif status == "disproved":
        reason = "rule_disproved"
    else:
        reason = "rule_unknown"
    ok = not reason
    experimental = False
    if not ok and status == "unverified_hypothesis":
        from .research_search import applying

        experimental = bool(applying(rule_id))
    active = _trace.get()
    if active is not None:
        key = (rule_id, component, actor, action, ok, experimental)
        if key not in active["seen"]:
            active["seen"].add(key)
            active["rows"].append(decision(
                rule if rule is not None else rule_id, component, actor, action, allowed=ok,
                reason=reason + (":applied_in_experiment_only" if experimental else ""),
                amount=amount, denied_amount=0.0 if ok else amount, unit=unit, source=source or "official_credit",
                prerequisites={"registry_status": "established" if ok else "missing"},
            ))
    return ok or experimental
