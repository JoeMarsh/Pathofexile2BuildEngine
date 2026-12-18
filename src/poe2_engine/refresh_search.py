"""Compare complete, same-seed searches that differed at a funded refresh decision."""
from __future__ import annotations


def _summary(result: dict) -> dict:
    entry = result["entry"]
    selection = result["discovery"]["selection"]
    return dict(
        verified=entry["verified"],
        violations=entry["verification_violations"],
        stress_ok=entry["playstyle"] != "hardcore" or entry["hc_stress_passed"],
        # The archive can fall back to raw snapshot DPS on failed payments.
        paid_dps=selection["witnessed_dps"],
        ehp=entry["total_ehp"],
        fitness=entry["fitness"],
        estimated_divines=entry["estimated_divines"],
        links=entry["supports"],
        uniques=selection["final_uniques"],
    )


def _decision(current: dict, other: dict) -> tuple[bool, str]:
    for gate in ("verified", "stress_ok"):
        if current[gate] != other[gate]:
            return other[gate], gate
    if not current["verified"]:
        return False, "both_invalid"
    if (current["paid_dps"] > 0) != (other["paid_dps"] > 0):
        return other["paid_dps"] > 0, "paid_damage"
    if current["paid_dps"] <= 0:
        return False, "neither_paid"
    metrics = ("paid_dps", "ehp")
    if any(other[k] != current[k] for k in metrics):
        if all(other[k] >= current[k] for k in metrics):
            return True, "dominates"
        if all(other[k] <= current[k] for k in metrics):
            return False, "dominates"
    # Preserve the training objective for an offensive/defensive tradeoff.
    if other["fitness"] != current["fitness"]:
        return other["fitness"] > current["fitness"], "fitness"
    return False, "tie"


def compare_refresh(refresh: dict, reserve: dict) -> dict:
    displaced = reserve.pop("_displaced_slots", [])
    first, second = _summary(refresh), _summary(reserve)
    take_other, reason = _decision(first, second)
    winner, rejected = (reserve, refresh) if take_other else (refresh, reserve)
    winner["discovery"]["refresh_comparison"] = dict(
        winner="reserve" if take_other else "refresh", reason=reason,
        refresh=first, reserve=second, reserve_displaced=displaced,
        rejected_discovery=rejected["discovery"], rejected_spec=rejected.get("audit_spec"),
    )
    return winner


def restore_damage_links(worker, gd, spec, gem, tier, one_button, report, donor, log):
    """Retry the funded links after the conservative search has built its tree."""
    import copy

    from .verifier import verify_build_spec

    if spec.get("mainSocketGroup", 1) != 1:
        return None
    original = spec["skills"][0]["gems"]
    if original == donor:
        return None
    trace = log["refresh_links"] = dict(
        original=[g["name"] for g in original], proposed=[g["name"] for g in donor],
        incumbent_dps=report.witnessed_effective_dps, incumbent_ehp=report.total_ehp,
    )
    if (len(original) != len(donor) or original[0]["name"] != donor[0]["name"]
            or any(not g.get("enabled", True) for g in donor)):
        trace["status"] = "incompatible_group"
        return None
    supports = [gd.find_gem(g["name"]) for g in donor[1:]]
    old = [gd.find_gem(g["name"]) for g in original[1:]]
    if any(not s.is_support for s in supports + old):
        trace["status"] = "non_support"
        return None
    # Keep paid supports fixed. The donor's budget and other sockets are
    # independent of this branch, even on the same initial weapon layout.
    if sorted(s.name for s in old if s.is_lineage) != sorted(s.name for s in supports if s.is_lineage):
        trace["status"] = "different_paid_links"
        return None
    trial = copy.deepcopy(spec)
    trial["skills"][0]["gems"][1:] = copy.deepcopy(donor[1:])
    checked = verify_build_spec(worker, gd, trial, gem, tier=tier, one_button=one_button,
                                inspect_roundtrip_xml=True)
    trace.update(paid_dps=checked.witnessed_effective_dps, ehp=checked.total_ehp,
                 violations=checked.hard_violations, xml=checked.xml_roundtrip_checked and checked.xml_roundtrip_ok)
    if not checked.valid or not trace["xml"]:
        trace["status"] = "invalid"
    elif checked.witnessed_effective_dps <= report.witnessed_effective_dps or checked.total_ehp < report.total_ehp:
        trace["status"] = "no_dominance"
    else:
        trace["status"] = "selected"
        return trial, checked, supports
    return None
