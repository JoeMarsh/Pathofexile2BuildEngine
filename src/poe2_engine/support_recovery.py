"""Rebuild missing links and recovery on an equipped, independently generated charge setup."""
from copy import deepcopy

from .charge_cycle import needs_frenzy
from .charge_discovery import recovery_pairs
from .data_extractor import support_family_keys
from .economy import is_lineage_allowed_for_tier
from .verifier import verify_build_spec


def _eligible(gd, spec, index, pool, economy, remaining):
    existing = spec["skills"][index]["gems"]
    families = set()
    for link in existing[1:]:
        linked = gd.find_gem(link["name"])
        if linked:
            families.update(support_family_keys(linked))
    occupied = {g["name"] for group in spec["skills"] for g in group["gems"]}
    for gem in pool:
        if gem.name in {link["name"] for link in existing} or families.intersection(support_family_keys(gem)):
            continue
        if gem.is_lineage and gem.name in occupied:
            continue
        price = economy.price_of_lineage_support(gem.name) if gem.is_lineage else 0
        if 0 <= price <= remaining:
            yield gem, price


def _qualified(report):
    return (report.valid and report.xml_roundtrip_checked and report.xml_roundtrip_ok
            and not report.dropped_slots and not report.dropped_nodes and report.charge_payment
            and not any(w.startswith("xml_roundtrip_dps_drift") for w in report.warnings))


def recover_links(worker, gd, spec, gem, tier, economy, remaining, log, *, allow_recovery=True,
                  target_slots=None, shortlist=2):
    """Return a verified spec, report and added cost. Never seed this with missing link names.

    Retain installed links. Use a native screen to bound trials, admitting periodic
    effects independently since they are dormant on the baseline. A full socket
    group with failed payment can still recover by discovering a complementary skill.
    """
    if not needs_frenzy(gd, gem) or spec.get("one_button") or remaining < 0:
        return None
    slots = tier.support_slots if target_slots is None else min(tier.support_slots, target_slots)
    original = deepcopy(spec)
    index = original.get("mainSocketGroup", 1) - 1
    if not original["skills"][index]["gems"][0]["name"] == gem.name:
        raise ValueError("Skill and target group differ")
    original["requireIndependentCharges"] = True
    neutral = {k: v for k, v in original.get("config", {}).items()
               if k in ("enemyIsBoss", "enemyLevel", "enemyDistance", "enemyPhysicalReduction")}

    def assess(trial, change, extra):
        trial["config"] = dict(neutral)
        report = verify_build_spec(worker, gd, trial, gem, tier=tier, inspect_roundtrip_xml=True)
        valid = bool(_qualified(report))
        log.append(dict(change=change, valid=valid, cost=extra, reasons=report.hard_violations,
                        warnings=report.warnings, dps=report.witnessed_effective_dps if valid else None,
                        payment=report.charge_payment))
        if valid:
            trial["config"] = dict(report.witnessed_config)
            return trial, report, extra

    current = assess(original, "input", 0)
    if current is None and allow_recovery and any(
            warning.startswith("charge_setup:unsustainable_life") for warning in log[-1]["warnings"]):
        for trial, group in recovery_pairs(gd, original, tier):
            option = assess(trial, "recover life", 0)
            if option and option[1].charge_payment.get("recovery_skill"):
                if current is None or option[1].witnessed_effective_dps > current[1].witnessed_effective_dps:
                    current = option
    if current is None:
        return None
    pool = gd.get_compatible_supports(gem, max_level=tier.character_level, limit=999,
                                      offense_profile=original.get("offenseProfile", ""),
                                      allow_lineage=not tier.is_ssf and is_lineage_allowed_for_tier(
                                          tier.name, tier.character_level), price_rage_life=True)
    while len(current[0]["skills"][index]["gems"]) - 1 < slots:
        base, report, spent = current
        options = {s.name: (s, cost) for s, cost in _eligible(gd, base, index, pool, economy, remaining - spent)}
        if not options:
            break
        ev = worker.evaluate_spec(dict(base, includeExports=False, includeGroupWitness=False))
        if not ev.ok:
            log.append(dict(change="screen", error=ev.error))
            break
        batch = worker.score_supports([s.id for s, _ in options.values()], socket_group_index=index + 1)
        scores = {r["name"]: r["dps"] for r in (batch.get("scores") or {}).values() if r["name"] in options}
        ranked = sorted(scores, key=lambda n: (-scores[n], n))
        selected = ranked[:shortlist]
        for name, (s, _) in options.items():
            if "vampiric boost every" in (s.description or "").lower() and name not in selected:
                selected.append(name)
        log.append(dict(change="screen", scores=scores, selected=selected))
        previous = current
        for name in selected:
            s, cost = options[name]
            trial = deepcopy(base)
            trial["skills"][index]["gems"].append(dict(name=name, id=s.id, level=1, quality=0))
            option = assess(trial, name, spent + cost)
            if (option and option[1].total_ehp >= report.total_ehp
                    and option[1].witnessed_effective_dps > current[1].witnessed_effective_dps):
                current = option
        if previous is current:
            break
    return current

def challenge_setup_links(worker, gd, spec, gem, tier, baseline, producer, log):
    """Spend vacant setup sockets on a shorter or cheaper verified cycle.

    Keep all installed links. The description only nominates candidates.
    The entire paid cycle, including the recovery action, decides each change.
    """
    import re

    if not producer or not _qualified(baseline) or spec.get("one_button"):
        return None
    index = int(baseline.charge_payment.get("index", 0)) - 1
    if not 0 <= index < len(spec["skills"]) or index == spec.get("mainSocketGroup", 1) - 1:
        return None
    group = spec["skills"][index]
    if not group.get("enabled", True) or group["gems"][0]["name"] != producer:
        return None
    active = gd.find_gem(producer)
    pool = gd.get_compatible_supports(active, max_level=spec["level"], limit=999, allow_lineage=False)
    candidates = []
    for support in pool:
        desc = (support.description or "").lower()
        if support.is_lineage or not re.search(
            r"\b(?:attack faster|cast faster|cost less|grant \w+ on hit|generate \w+ on hit)\b", desc
        ):
            continue
        candidates.append(support)
    current, report = spec, baseline
    while len(current["skills"][index]["gems"]) <= tier.support_slots:
        best = None
        chosen = None
        for support, _ in _eligible(gd, current, index, candidates, None, 0):
            trial = deepcopy(current)
            trial["config"] = {k:v for k,v in trial.get("config",{}).items()
                               if k in ("enemyIsBoss","enemyLevel","enemyDistance","enemyPhysicalReduction")}
            links = trial["skills"][index]["gems"]
            links.append(dict(id=support.id, name=support.name, level=1, quality=0))
            evidence = {}
            result = verify_build_spec(worker, gd, trial, gem, tier=tier, inspect_roundtrip_xml=True,
                                       inspection_evidence=evidence)
            row = dict(producer=producer, added=support.name, round=len(links)-1,
                       previous=[g["name"] for g in links[:-1]], baseline=report.witnessed_effective_dps,
                       minimum_ehp=report.total_ehp, old_period=report.charge_payment["period"],
                       issues=result.hard_violations, warnings=result.warnings)
            log.append(row)
            if not _qualified(result) or result.charge_payment.get("index") != index+1:
                row["status"] = "unverified_cycle"
                continue
            groups = evidence.get("inspection",{}).get("socketGroups",[])
            if not any([g["name"] for g in s.get("gems",())] == [g["name"] for g in links] for s in groups):
                row["status"] = "lost_links"
                continue
            row.update(dps=result.witnessed_effective_dps, ehp=result.total_ehp, payment=result.charge_payment)
            if result.total_ehp < report.total_ehp:
                row["status"] = "lower_ehp"
            elif result.witnessed_effective_dps <= report.witnessed_effective_dps:
                row["status"] = "no_dps_gain"
            elif best and result.witnessed_effective_dps <= best[1].witnessed_effective_dps:
                row["status"] = "outscored"
            else:
                if chosen:
                    chosen["status"] = "outscored"
                row["status"] = "selected"
                chosen = row
                trial["config"] = dict(result.witnessed_config)
                best = trial, result
        if not best:
            break
        current, report = best
    if current is not spec:
        return current, report


def repair_mana(worker, gd, spec, gem, tier, report, log, *, one_button=False, partner=False, locked=()):
    """Swap one link for a cheaper use when mana pays for less than 95% of the casts.

    The late support checks rank full damage and can pick links that the mana cannot pay. The witnessed damage
    already contains the wait for mana, so the swap with the most of it wins. Return the spec and its report, or None.
    """
    share = lambda r: r.freeze_duty_cycle.mana_throttle_mult
    if not report.valid or share(report) >= 0.95 or spec.get("mainSocketGroup", 1) != 1:
        return None
    links = spec["skills"][0]["gems"]
    if links[0]["name"] != gem.name:
        return None
    names = {g["name"] for g in links[1:]}
    locks = {name.casefold() for name in locked}
    cheaper = next((s for s in map(gd.support_gems_by_name.get, ("Efficiency II", "Efficiency I"))
                    if s and s.unlock_level <= tier.character_level and gd.can_support_gem(gem, s)), None)
    if cheaper is None or names & {"Efficiency I", "Efficiency II", "Lifetap"}:
        return None
    best, best_dps = None, report.witnessed_effective_dps * 1.02
    for i, link in enumerate(links[1:], 1):
        if link["name"].casefold() in locks:
            continue
        trial = deepcopy(spec)
        trial["skills"][0]["gems"][i] = dict(id=cheaper.id, name=cheaper.name, level=1, quality=0)
        checked = verify_build_spec(worker, gd, trial, gem, tier=tier, one_button=one_button,
                                    run_partner_ablation=partner, inspect_roundtrip_xml=True)
        dps = checked.witnessed_effective_dps
        log.append(dict(replacing=link["name"], valid=checked.valid, dps=round(dps), mana=share(checked)))
        if checked.valid and dps > best_dps:
            best, best_dps = (trial, checked), dps
    return best


def improve_links(worker, gd, spec, gem, tier, economy, remaining, log, *, locked=(), limit=3, rescreen=None):
    """Challenge a full charge setup. Return only a paid improvement on the same gear.

    Budget is incremental to all currently equipped items and supports. A removed
    lineage refunds its price. No missing or rejected link is treated as a free slot.
    """
    if limit < 1 or spec.get("one_button") or not needs_frenzy(gd, gem):
        return None
    index = spec.get("mainSocketGroup", 1) - 1
    gems = spec["skills"][index]["gems"]
    if not gems or gems[0]["name"] != gem.name:
        return None
    pool = gd.get_compatible_supports(gem, max_level=tier.character_level, limit=999,
                                      offense_profile=spec.get("offenseProfile", ""),
                                      allow_lineage=not tier.is_ssf and is_lineage_allowed_for_tier(
                                          tier.name, tier.character_level), price_rage_life=True)
    # Retain lower-ranked resource interactions for the screen. Raw support
    # ordering cannot tell us what the build can afford after earning charges.
    pool = [s for rank, s in enumerate(pool) if rescreen is not None or rank < 12 or any(
        term in (s.description or "").lower() for term in ("charges", "rage", "leech", "cost"))]
    base = verify_build_spec(worker, gd, deepcopy(spec), gem, tier=tier, inspect_roundtrip_xml=True)
    if not _qualified(base):
        return None
    locks = {name.casefold() for name in locked}
    previews = []
    for i, current in enumerate(gems[1:], 1):
        old = gd.find_gem(current["name"])
        if not old or not old.is_support or old.name.casefold() in locks or not current.get("enabled", True):
            continue
        refund = economy.price_of_lineage_support(old.name) if old.is_lineage else 0
        empty = deepcopy(spec)
        del empty["skills"][index]["gems"][i]
        empty.update(includeExports=False, includeGroupWitness=False, config=dict(base.witnessed_config))
        options = {s.name: (s, price - refund)
                   for s, price in _eligible(gd, empty, index, pool, economy, remaining + refund)
                   if s.name != old.name}
        if not options or not worker.evaluate_spec(empty).ok:
            continue
        batch = worker.score_supports([s.id for s, _ in options.values()], socket_group_index=index + 1)
        for row in (batch.get("scores") or {}).values():
            name = row["name"]
            if name not in options or row["dps"] <= 0:
                continue
            candidate, cost = options[name]
            previews.append((row["dps"], i, candidate, cost))
    ranked = sorted(previews, key=lambda p: (-p[0], p[1], p[2].name))
    selected = ranked[:limit]
    if rescreen is not None:
        # A new resource producer changes the value of spenders. Compare a
        # variety of challengers instead of spending every trial on one gem.
        selected = []
        seen = set()
        for option in ranked:
            candidate = option[2]
            if candidate.name not in seen and len(selected) < limit:
                seen.add(candidate.name)
                selected.append(option)
    # A charge payoff can gain strikes while lowering apparent DPS. Reserve
    # one trial for the best such change when it misses the direct shortlist.
    if limit > 1 and rescreen is None:
        payoff = next((p for p in ranked if "consume charges" in (p[2].description or "").lower()), None)
        if payoff and payoff not in selected:
            selected[-1] = payoff
    if rescreen is not None:
        rescreen.update(pool=[s.name for s in pool], limit=limit, baseline=base.witnessed_effective_dps,
                        ranks=[dict(support=s.name,replacing=gems[i]["name"],score=score,cost=cost,
                                    selected=(score,i,s,cost) in selected)
                               for score,i,s,cost in ranked])
    best = None
    best_dps = base.witnessed_effective_dps
    selected_row = None
    for score, i, candidate, extra in selected:
        trial = deepcopy(spec)
        trial["skills"][index]["gems"][i] = dict(id=candidate.id, name=candidate.name, level=1, quality=0)
        trial["config"] = {k: v for k, v in spec.get("config", {}).items()
                           if k in ("enemyIsBoss", "enemyLevel", "enemyDistance", "enemyPhysicalReduction")}
        report = verify_build_spec(worker, gd, trial, gem, tier=tier, inspect_roundtrip_xml=True)
        row = dict(support=candidate.name, replacing=gems[i]["name"], reason="outscored",
                   price=extra, screen=score, issues=report.hard_violations,
                   dps=report.witnessed_effective_dps, baseline=base.witnessed_effective_dps,
                   payment=report.charge_payment)
        log.append(row)
        if not _qualified(report):
            row["reason"] = "unverified"
        elif report.total_ehp < base.total_ehp:
            row["reason"] = "lower_ehp"
        elif report.witnessed_effective_dps > best_dps:
            if selected_row:
                selected_row["reason"] = "outscored"
            row["reason"] = "selected"
            selected_row = row
            best_dps = report.witnessed_effective_dps
            trial["config"] = dict(report.witnessed_config)
            best = trial, report, extra
    if rescreen is not None:
        alternate = challenge_slots(worker, gd, spec, gem, tier, log, rescreen, base.total_ehp)
        return alternate or best
    return best


def challenge_slots(worker, gd, spec, gem, tier, log, rescreen, minimum_ehp):
    """Reprice the winner and retry failed placements on the same verified baseline.

    Dropping a cost reducer or defensive gem can invalidate only that placement.
    Give at most two failed challengers one more eligible slot each. Ranks
    already exclude locks, duplicate families and unaffordable placements.
    """
    selected = next((r for r in log if r.get("reason")=="selected"),None)
    winner = selected["support"] if selected else None
    failed = {r["support"] for r in log if r.get("reason") in ("unverified", "lower_ehp")}
    retried = set()
    index = spec["mainSocketGroup"] - 1 if "mainSocketGroup" in spec else 0
    best = None
    for row in rescreen["ranks"]:
        if row["selected"]:
            continue
        name = row["support"]
        if name != winner:
            if name not in failed or name in retried or len(retried) >= 2:
                continue
            retried.add(name)
        support = gd.find_gem(name)
        trial = deepcopy(spec)
        links = trial["skills"][index]["gems"]
        slots = [i for i,g in enumerate(links) if i and g["name"] == row["replacing"]]
        if len(slots)!=1:
            raise ValueError("Stale or ambiguous slot in support screen")
        links[slots[0]] = dict(name=support.name,id=support.id,level=1,quality=0)
        trial["config"] = {k:v for k,v in spec.get("config",{}).items()
                           if k in ("enemyIsBoss","enemyLevel","enemyDistance","enemyPhysicalReduction")}
        report = verify_build_spec(worker,gd,trial,gem,tier=tier,inspect_roundtrip_xml=True)
        check = dict(support=support.name, replacing=row["replacing"], reason="outscored",
                     price=row["cost"], screen=row["score"], issues=report.hard_violations,
                     dps=report.witnessed_effective_dps, baseline=rescreen["baseline"],
                     payment=report.charge_payment, slot_recheck=True,
                     retry_failed_placement=name != winner)
        log.append(check)
        if not _qualified(report):
            check["reason"] = "unverified"
        elif report.total_ehp < minimum_ehp:
            check["reason"] = "lower_ehp"
        elif report.witnessed_effective_dps > (selected["dps"] if selected else rescreen["baseline"]):
            if selected:
                selected["reason"] = "outscored"
            check["reason"] = "selected"
            selected = check
            trial["config"] = dict(report.witnessed_config)
            best = trial,report,row["cost"]
    return best
