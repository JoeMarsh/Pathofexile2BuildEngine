"""Bounded, pre-tree partner proposals. Only the final verifier can award credit."""
from __future__ import annotations

import math


def repair_finalists(repairs, *, key):
    """Keep two measured alternatives as replacing a link can reverse their order."""
    return sorted(repairs, key=key, reverse=True)[:2]


def payment_failure(payment, partner):
    """Only a measured stall or a zero-cycle replay permits a payment retry."""
    if not payment:
        return "missing_schedule"
    if not partner or payment.get("partner") != partner:
        return "different_partner"
    cycles, stall = payment.get("cycles"), payment.get("stalled_fraction")
    if (cycles is None or stall is None or not math.isfinite(cycles) or cycles < 0
            or not 0 <= stall <= 1):
        return "missing_schedule"
    return "stalled" if stall else "zero_cycles" if cycles == 0 else None


def payment_pressure(payment):
    """Identify the pool to repair from the common 60-second payment replay."""
    wait = float(payment.get("waiting") or 0.0)
    mana = float(payment.get("mana_waiting", wait) or 0.0)
    life = float(payment.get("life_waiting") or 0.0)
    if max(wait, mana, life) <= 5.0:
        return wait, False, False
    return wait, mana > 2.0 or (wait > 5.0 and life <= 2.0), life > 2.0


def repair_priority(dps, wait, tie_break):
    """Optimistic ordering of probes only. Never a score or DPS estimate for export."""
    return dps * (60.0 / max(8.0, 60.0 - min(52.0, wait))), tie_break


def weakest_slot(probes, default):
    """Compare (index, leave-one-out DPS, ordinary support) probes with stable ties."""
    best_dps, ordinary, slot = -1.0, False, default
    for index, dps, plain in probes:
        if dps > best_dps + 1e-3 or (abs(dps - best_dps) <= 1e-3 and plain and not ordinary):
            best_dps, ordinary, slot = dps, plain, index
    return slot


def _measure(worker, gd, spec, main, partner, rule, *, diagnostic=None):
    from .rotation_optimizer import evaluate_tier1_proxy_rotation
    from .rotation_payments import replay_rotation

    if rule.id == "shield_wall_slam_shatter":
        # Native and imported builds share replay_samples. Never count segment overlap.
        payment = replay_rotation(worker, gd, spec, trials=4, overlap_hits=1)
        failure = payment_failure(payment, partner)
        if failure:
            if diagnostic is not None:
                diagnostic["rejected"] = failure
                if failure in ("stalled", "zero_cycles"):
                    _, mana, life = payment_pressure(payment)
                    diagnostic.update(retry_mana=mana or not life, retry_life=life)
            return None
        return payment

    ev = worker.evaluate_spec(dict(spec, includeGroupWitness=True, includeExports=False))
    if not ev.ok or ev.main_skill_name != main.name:
        return None
    groups = [w for w in ev.group_witnesses if w.weapon_set in (0, ev.active_weapon_set)]
    proxy = evaluate_tier1_proxy_rotation(main, ev.stats, groups, gd, allow_tier2=False)
    if not (proxy and proxy.active and proxy.tier == 1 and proxy.rule_id == rule.id
            and {proxy.producer_name, proxy.consumer_name} == {main.name, partner}):
        return None
    return dict(dps=proxy.realized_dps, waiting=60 * (1 - proxy.mana_throttle_mult))


def _eligible(main, other, registry):
    from .mechanic_primitives import classify_interaction_tier

    for producer, consumer in ((main, other), (other, main)):
        tier, rule = classify_interaction_tier(
            producer.name, consumer.name, registry, producer_tags=set(producer.tags), consumer_tags=set(consumer.tags)
        )
        if rule is not None:
            return rule if tier == 1 else None
    return None


def screen_partner(worker, gd, spec, main, supports, spirit, gear, utilities, incumbent,
                   candidates, main_count, *, fixed_partner=False, trace=None):
    """Compare up to three partners and retry two links each on the top two groups.

    Probes are alternatives to try before tree allocation. A later full evaluation
    rechecks attributes, budget, support legality, active conditions and rotation.
    The caller reloads the returned spec (or its original) before tree optimisation.
    """
    from .config import HONEST_BOSS_CONFIG
    from .data_extractor import support_family_keys
    from .mechanic_primitives import load_verified_interactions
    from .optimizer import infer_earned_config
    from .progression_skills import _available, _fits, _skill_group, _weapon_types
    from .rotation_optimizer import candidate_partner_sustain_supports
    from .rotation_payments import UnaffordableAction

    def find_group(groups, name):
        return next((i for i, g in enumerate(groups) if g.get("enabled", True)
                     and g.get("gems") and g["gems"][0]["name"] == name), None)

    original = incumbent.partner_skill
    slot = find_group(spec["skills"], original)
    util_slot = find_group(utilities, original)
    if slot is None or util_slot is None or not slot or spec["skills"][0]["gems"][0]["name"] != main.name:
        return None
    old = spec["skills"][slot]
    if not old.get("label", "").startswith(("Combo (", "Co-DPS (")):
        return None
    level = spec["level"]
    registry = load_verified_interactions()
    gem = gd.find_gem(original)
    if not gem or not _eligible(main, gem, registry):
        return None
    weapons = _weapon_types(gd, spec)
    baseline = worker.evaluate_spec(spec)
    if not baseline.ok or baseline.main_skill_name != main.name:
        return None
    seen, repairs, probes = set(), [], []
    if trace is not None:
        trace["partner_screen"] = probes
    best = None
    best_dps = 0.0

    def probe(pair, rule, group, *, retry=False):
        nonlocal best, best_dps
        links = [x["name"] for x in group["gems"][1:]]
        record = dict(partner=pair.partner_skill, links=links, rule=rule.id)
        if retry:
            record["sustain_retry"] = True
        probes.append(record)
        updated = list(utilities)
        updated[util_slot] = group
        skills = list(spec["skills"])
        skills[slot] = group
        # A changed partner can invalidate equipment or earned condition flags.
        # Never transfer the incumbent's conditions to a different group.
        observed = baseline
        if group != old:
            observed = worker.evaluate_spec(dict(spec, skills=skills, config=dict(HONEST_BOSS_CONFIG),
                                                 includeGroupWitness=True, includeExports=False))
            if not observed.ok or observed.main_skill_name != main.name:
                record["rejected"] = "invalid_main"
                return None
        config = infer_earned_config(HONEST_BOSS_CONFIG, main, spirit, updated, eval_stats=observed.stats,
                                     main_count=main_count, one_button=False, combo_pair=pair,
                                     supports=supports, gear=gear, group_witnesses=observed.group_witnesses)
        trial = dict(spec, skills=skills, config=config)
        try:
            result = _measure(worker, gd, trial, main, pair.partner_skill, rule, diagnostic=record)
        except ValueError as exc:
            record["rejected"] = str(exc)
            if isinstance(exc, UnaffordableAction):
                record.update(retry_mana=True, retry_life=True)
            return None
        if not result or not math.isfinite(result["dps"]) or result["dps"] <= 0:
            record.setdefault("rejected", "no paid partner witness")
            return None
        record.update(dps=result["dps"], waiting=result["waiting"])
        if result["dps"] > best_dps:
            best_dps = result["dps"]
            best = pair, updated, links, trial
        return result

    for pair in [incumbent, *candidates]:
        if len(seen) >= (1 if fixed_partner else 3):
            break
        name = pair.partner_skill
        if name in seen or pair.mechanic != incumbent.mechanic:
            continue
        partner = gd.find_gem(name)
        if not partner or not (rule := _eligible(main, partner, registry)):
            continue
        group = old
        if name != original:
            if find_group(spec["skills"], name) is not None or not _available(gd, partner, weapons, level):
                continue
            links = []
            for link in old["gems"][1:]:
                if not link.get("enabled", True):
                    continue
                support = gd.find_gem(link["name"])
                if support and _fits(gd, partner, support, links, level):
                    links.append(support)
            if old["gems"][1:] and not links:
                continue
            role = "Co-DPS" if pair.include_partner_in_full_dps else "Combo"
            label = f"{role} ({name} [{pair.mechanic}])"
            gems = _skill_group(partner, level, label, links)["gems"]
            gems[0]["level"] = min(gems[0]["level"], old["gems"][0]["level"])
            gems[0]["quality"] = old["gems"][0].get("quality", 0)
            group = dict(old, label=label, gems=gems, includeInFullDPS=pair.include_partner_in_full_dps)
        seen.add(name)
        payment = probe(pair, rule, group)
        if payment and len(group["gems"]) > 1:
            wait, mana, life = payment_pressure(payment)
            if mana or life:
                repairs.append((repair_priority(payment["dps"], wait, payment["dps"]), pair, partner,
                                rule, group, mana, life))

        elif not payment and len(group["gems"]) > 1:
            # Failed attempts never get DPS. Only a fresh paid replay can
            # compete. Prefer a measured bottleneck when the retry cap binds.
            failed = probes[-1]
            if failed.get("retry_mana") or failed.get("retry_life"):
                repairs.append(((0., 0.), pair, partner, rule, group,
                                failed["retry_mana"], failed["retry_life"]))

    for _, pair, partner, rule, group, mana, life in repair_finalists(repairs, key=lambda r: r[0]):
        attached = [gd.find_gem(g["name"]) for g in group["gems"][1:]]
        if all(attached):
            families = {f for s in attached for f in support_family_keys(s)}
            alternatives = candidate_partner_sustain_supports(
                partner, gd, max_level=level, stats=baseline.stats, exclude_families=families,
                mana_starved=mana, life_starved=life, limit=2,
            )
            # A few fast partner-only probes avoid sacrificing an essential link.
            removals = []
            if alternatives:
                worker.evaluate_spec(dict(spec, includeExports=False))
                for index, link in enumerate(attached):
                    if link.is_lineage or not group["gems"][index + 1].get("enabled", True):
                        continue
                    skills = list(spec["skills"])
                    gems = [g for j, g in enumerate(group["gems"]) if j != index + 1]
                    skills[slot] = dict(group, gems=gems)
                    ev = worker.evaluate_skills_fast(skills, slot + 1, dict(HONEST_BOSS_CONFIG))
                    if ev.ok and ev.main_skill_name == pair.partner_skill:
                        removals.append((index, ev.stats.effective_dps, True))
            drop = weakest_slot(removals, None)
            if drop is not None:
                for replacement in alternatives:
                    if not _fits(gd, partner, replacement, attached, level):
                        continue
                    gems = list(group["gems"])
                    gems[drop + 1] = dict(name=replacement.name, id=replacement.id, level=1, quality=0)
                    probe(pair, rule, dict(group, gems=gems), retry=True)
    if best is None or best[1] == utilities:
        return None
    ev = worker.evaluate_spec(best[3])
    if not ev.ok or ev.main_skill_name != main.name:
        return None
    return (*best, ev)
