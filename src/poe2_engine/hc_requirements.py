"""Evaluate the existing Hardcore gates and explain them from the same evidence."""
from __future__ import annotations

from math import isfinite


def assess(stats, *, stage="endgame", fallback_stats=None):
    """Return eligibility plus failed and unrecorded checks.

    An unrecorded mandatory check is unknown, and unknown is not eligible. Nothing is assumed to pass.
    `fallback_stats` may only supply measurements of the same variant taken by another evaluator.
    """
    failed, missing = [], []
    fb = fallback_stats or {}

    def value(key, alias=None):
        for k in (key, alias):
            if k is None:
                continue
            raw = stats.get(k)
            if raw is None:
                raw = fb.get(k)
            try:
                if isfinite(float(raw)):
                    return float(raw)
            except (TypeError, ValueError):
                pass
        return None

    def floor(label, actual, limit, unit=""):
        if actual is None:
            missing.append(f"{label} (need ≥ {limit:,}{unit})")
            return False
        if actual < limit:
            failed.append(f"{label} {actual:,.4f}".rstrip("0").rstrip(".") + f"{unit} < {limit:,}{unit}")
            return False
        return True

    def flag(key, name):
        if stats.get(key) is False:
            failed.append(f"{name} failed")
        elif stats.get(key) is not True:
            missing.append(name)

    shots = value("oneShotDeaths")
    if shots is None:
        missing.append("One-shot deaths (need 0)")
    elif round(shots) > 0:
        failed.append(f"One-shot deaths {round(shots):,} > 0")
    checks = [floor("Map survival", value("mapSurvivalPct"), 100, "%"),
              floor("Boss kills", value("bossKillPct"), 100, "%")]
    ehp, phys, ele = value("ehp", "pobEhp"), value("physMaxHit"), value("eleMaxHit")
    if stage in ("starter", "mid_game"):
        flag("viable", "Budget viability")
        limits = (18000, 4200, 13000, 25000) if stage == "starter" else (28000, 5800, 18000, 70000)
    else:
        for element in ("fire", "cold", "lightning"):
            checks.append(floor(element.title()+" resistance", value(element+"Res"), 75, "%"))
        life, es, chaos = value("life"), value("es"), value("chaosMaxHit")
        if (life or 0) > 1.5:
            checks.append(floor("Life regen/s", value("lifeRegen"), -1))
        ci = (0 < (life or 0) <= 1.5 and (es or 0) >= 2500) or (chaos or 0) >= 1e7
        pool = (es or 0) + (0 if ci else (life or 0))
        if es is None or (not ci and life is None):
            missing.append("ES" if ci else "Life + ES")
            checks.append(False)
        elif pool > 0:
            checks.append(floor("ES" if ci else "Life + ES", pool, 4200 if ci else 3500))
        if not ci:
            checks.append(floor("Chaos resistance", value("chaosRes"), 60, "%"))
            if chaos is None or chaos > 0:
                checks.append(floor("Chaos max hit", chaos, 12000))
        flag("hcStressPassed", "HC stress test")
        flag("allHcScenariosPassed", "HC map scenario check (must pass every scenario)")
        stress = stats.get("hcStressPassed") is True
        certified = stats.get("hcCertified") is True
        limits = (40000, 6250 if stress else 7500, 17500 if stress else 24000, 100000)
        if certified:
            # Certification replaces the EHP and DPS floors only. Maximum hits stay mandatory.
            limits = (0, 6250, 17500, 0)
        elif stress and (ehp or 0) < 40000:
            # Show only unmet parts of the alternative, including the 40k bypass.
            limits = (30000, 10000, 30000, 100000)
            if any((v or 0) < n for v, n in zip((ehp, phys, ele), limits)):
                actual = f"{ehp:,.0f}" if ehp is not None else "unrecorded"
                failed_or_missing = failed if ehp is not None else missing
                failed_or_missing.append(f"EHP {actual} (need 40,000 or 30,000 with physical / elemental max hit of 10,000 / 30,000)")
    for name, actual, limit in zip(("EHP", "Physical max hit", "Elemental max hit", "DPS"),
                                   (ehp, phys, ele, value("dps", "pobDps")), limits):
        checks.append(floor(name, actual, limit))
    return all(checks) and not failed and not missing, failed, missing


def explain_hc(build, export):
    """The actual HC endgame variant and the budget checkpoints used for admission."""
    variant = export.get("variants", {}).get("hardcore")
    if not variant:
        return {}
    route = export.get("routes", {}).get("hardcore", {})
    checkpoints = route.get("checkpoints", build.get("hardcoreCheckpoints", build.get("checkpoints", {})))
    report = {}
    for key in ("endgame", "starter", "mid_game"):
        stats = variant if key == "endgame" else checkpoints.get(key)
        if not stats:
            report[key] = {"missing": ["No recorded results"]}
            continue
        _, failed, missing = assess(stats, stage=key)
        if failed or missing:
            report[key] = {k: v for k, v in (("failed", failed), ("missing", missing)) if v}
    if not route:
        report["shared"] = True
    return report
