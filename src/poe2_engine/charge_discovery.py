"""Discover independent charge sources and verify paired changes to fund a rotation."""
from __future__ import annotations

import copy
from dataclasses import dataclass
import re


@dataclass(frozen=True)
class ChargeSetup:
    skill: str
    item: str
    weapon_set: int
    additional_divines: float
    charges_per_trigger: int
    hit_chance: float
    life_cost: float
    mana_cost: float
    seconds: float
    attribute_changes: tuple[tuple[str, int], ...] = ()
    producer_group: dict | None = None


SET_SUFFIX = {2: " Swap", 3: " Set 3"}


def charge_producers(gd, consumer):
    """Match charge type and activation type before looking at any gear."""
    if not gd.gem_has_skill_type(consumer, "SkillConsumesFrenzyChargesOnUse"):
        return []
    return sorted(g.name for g in gd.active_gems_by_name.values()
                  if g != consumer and gd.gem_has_skill_type(g, "GeneratesCharges")
                  and gd.gem_has_skill_type(g, "SkillConsumesParried")
                  and re.search(r"\bfrenzy charges?\b", g.description or "", re.I))


def hand_candidates(gd, producer):
    # Shortlist complementary local effects. Only the native calculation
    # below decides if the two effects actually apply on the selected set.
    permitted = {base["name"] for kind in producer.weapon_types if kind.startswith("One Hand ")
                 for base in gd.bases_by_type.get(kind, ())}
    for name, item in gd.uniques_by_name.items():
        if item.get("base") not in permitted:
            continue
        raw = item.get("raw", "").lower()
        if ("count as consuming the parried debuff while in your main hand" in raw
                and f"{producer.name.lower()} applies parried on hit while in off-hand" in raw):
            yield name


def _margins(stats):
    return {i: getattr(stats, k + "_val") - getattr(stats, "req_" + k)
            for i, k in enumerate(("str", "dex", "int"), 1)}


def _repair_travel(worker, gd, probe, deficit):
    """Move only shared travel points, protecting the lowest surplus across sets."""
    from math import ceil
    choices = {str(k): int(v) for k, v in probe.get("attributeChoices", {}).items()}
    bound = set(map(str, probe.get("weaponSets", {})))
    donors = [k for k in sorted(choices) if k not in bound and gd.nodes.get(int(k), {}).get("isAttribute")]
    if not donors:
        return
    sets = [1] + ([2] if any(x["slot"].endswith(" Swap") for x in probe["items"]) else [])
    # Preview follows a gem's set binding even when a different active set
    # is requested. Inspect each set using a group actually enabled there.
    def active_group(active):
        groups = probe.get("skills", [])
        return next((i for i, group in enumerate(groups, 1) if group.get("enabled", True)
                     and group.get("gems") and group["gems"][0].get("enabled", True)
                     and group.get(f"set{active}", True)), 1)

    margins = dict(deficit)
    for active in sets:
        ev = worker.evaluate_spec(dict(probe, activeWeaponSet=active, mainSocketGroup=active_group(active)))
        if not ev.ok or ev.active_weapon_set != active:
            return
        for i, value in _margins(ev.stats).items():
            margins[i] = min(margins[i], value)
    changes = {}
    for target, margin in margins.items():
        for _ in range(ceil(-margin / 5)):
            options = [k for k in donors if k not in changes and margins.get(choices[k], 0) >= 5]
            if not options:
                return
            donor = max(options, key=lambda k: margins[choices[k]])
            margins[choices[donor]] -= 5
            changes[donor] = target
    trial = dict(probe, attributeChoices={**choices, **changes})
    for active in sets:
        ev = worker.evaluate_spec(dict(trial, activeWeaponSet=active, mainSocketGroup=active_group(active)))
        if (not ev.ok or ev.active_weapon_set != active or ev.stats.disabled_item_slots
                or ev.stats.spirit_unreserved < 0 or min(_margins(ev.stats).values()) < 0):
            return
    return tuple(changes.items()), worker.evaluate_spec(trial)


def _missing_hands(items, name, weapon_set):
    """Reject occupied or incompatible slots. Keep exact existing rolls. A second set that only repeats the
    weapons of the first is free."""
    worn = {item["slot"]: item.get("raw", "") for item in items}
    missing = []
    for hand in (1, 2):
        raw = worn.get(f"Weapon {hand}{SET_SUFFIX[weapon_set]}")
        if raw is None or (weapon_set == 2 and raw and raw == worn.get(f"Weapon {hand}")):
            missing.append(hand)
            continue
        lines = raw.strip().splitlines()
        if len(lines) < 2 or lines[0].casefold() != "rarity: unique" or lines[1] != name:
            return None
    return missing


def _wear(items, weapon_set, missing, raw):
    slots = [f"Weapon {hand}{SET_SUFFIX[weapon_set]}" for hand in missing]
    return [*(it for it in items if it["slot"] not in slots), *(dict(slot=slot, raw=raw) for slot in slots)]


def _bind(group, weapon_set):
    group.update({f"set{k}": k == weapon_set for k in (1, 2, 3)})


def bind_worn_pair(gd, spec, consumer):
    """Players often leave the generator enabled in every set. It refills only in the set that holds the pair."""
    worn = {i["slot"]: (*i.get("raw", "").strip().splitlines(), "", "")[1] for i in spec["items"]}
    for i, producer, _ in _producer_groups(gd, spec, consumer, None):
        for name in hand_candidates(gd, producer):
            for weapon_set, suffix in SET_SUFFIX.items():
                if all(worn.get(f"Weapon {hand}{suffix}") == name for hand in (1, 2)):
                    _bind(spec["skills"][i], weapon_set)
                    return


def free_set(gd, spec):
    """The third set needs its passive. Otherwise the second one can hold the weapons of the setup."""
    if any("gain an additional weapon set" in str(line).lower()
           for nid in spec["nodes"] for line in gd.nodes.get(int(nid), {}).get("stats", ())):
        return None if 3 in spec.get("weaponSets", {}).values() else 3
    return 2 if spec.get("activeWeaponSet", 1) == 1 else None


def _producer_groups(gd, spec, consumer, tier):
    """An absent producer may be socketed. An explicitly disabled one stays disabled."""
    producers = charge_producers(gd, consumer)
    present = set()
    for i, group in enumerate(spec["skills"]):
        if not group.get("gems"):
            continue
        socket = group["gems"][0]
        present.add(socket["name"])
        if (socket["name"] in producers and group.get("enabled", True)
                and socket.get("enabled", True)):
            yield i, gd.find_gem(socket["name"]), None
    if tier is None or len(spec["skills"]) >= 9:
        return
    for name in producers:
        if name in present:
            continue
        g = gd.find_gem(name)
        if (g.from_item or g.is_spirit or g.unlock_level > spec["level"]
                or gd.gem_has_skill_type(g, "HasReservation")):
            continue
        group = dict(label=f"Combo ({name} [frenzy_charge])", enabled=True, includeInFullDPS=False,
                     gems=[dict(name=name, id=g.id, level=min(tier.gem_level, g.natural_max_level),
                                quality=tier.gem_quality)])
        yield len(spec["skills"]), g, group


def discover_charge_setup(worker, gd, spec, consumer, economy, remaining, *, tier=None):
    """Probe a free or partially assembled set, paying for only missing weapons."""
    from .uniques import format_unique_for_pob

    weapon_set = None if spec.get("one_button") else free_set(gd, spec)
    if weapon_set is None:
        return
    for i, producer, added in _producer_groups(gd, spec, consumer, tier):
        for name in hand_candidates(gd, producer):
            missing = _missing_hands(spec["items"], name, weapon_set)
            if missing is None or (not missing and added is None):
                continue
            price = economy.price_of_unique(name) if missing else 0.
            if missing and price <= 0:
                continue
            cost = len(missing) * price
            if cost > remaining or (not missing and added is None):
                continue
            probe = copy.deepcopy(spec)
            if added:
                probe["skills"].append(copy.deepcopy(added))
            raw = format_unique_for_pob(gd.uniques_by_name[name]["raw"])
            probe["items"] = _wear(probe["items"], weapon_set, missing, raw)
            _bind(probe["skills"][i], weapon_set)
            probe.update(mainSocketGroup=i + 1, activeWeaponSet=weapon_set, includeGroupWitness=True,
                         config={"enemyIsBoss": "Pinnacle", "enemyLevel": 82})
            ev = worker.evaluate_spec(probe)
            if not ev.ok or ev.active_weapon_set != weapon_set:
                continue
            changes = ()
            if min(_margins(ev.stats).values()) < 0:
                repaired = _repair_travel(worker, gd, probe, _margins(ev.stats))
                if not repaired:
                    continue
                changes, ev = repaired
                if not ev.ok or ev.active_weapon_set != weapon_set:
                    continue
            s = ev.stats
            if (s.disabled_item_slots or s.spirit_unreserved < 0
                    or any(getattr(s, k + "_val") < getattr(s, "req_" + k) for k in ("str", "dex", "int"))):
                continue
            for hit in ev.group_witnesses:
                if (hit.index != i + 1 or hit.gem_name != producer.name or hit.weapon_set != weapon_set
                        or not hit.applies_parried_on_hit or not hit.counts_as_consuming_parried
                        or not hit.preserves_parried_on_hit or hit.frenzy_on_parried_consumption <= 0
                        or hit.hit_chance <= 0 or hit.speed <= 0 or hit.life_cost >= s.life
                        or hit.mana_cost > getattr(s, "mana_unreserved", s.mana)):
                    continue
                yield ChargeSetup(producer.name, name, weapon_set, cost, hit.frenzy_on_parried_consumption,
                                  hit.hit_chance, hit.life_cost, hit.mana_cost, 1 / hit.speed, changes, added)


def equip_charge_setup(gd, spec, setup):
    """Persist the tested weapon binding. Never overwrite another loadout."""
    from .uniques import format_unique_for_pob

    if not setup or spec.get("one_button") or setup["item"] not in gd.uniques_by_name or setup["weapon_set"] not in SET_SUFFIX:
        return False
    weapon_set = setup["weapon_set"]
    missing = _missing_hands(spec["items"], setup["item"], weapon_set)
    if missing is None:
        return False
    if (setup.get("verified_groups") and setup.get("verified_level") == spec.get("level")
            and spec.get("mainSocketGroup", 1) == 1):
        # A saved aura link must not be rebuilt as an unpriced manual cast.
        spec["skills"] = [spec["skills"][0], *copy.deepcopy(setup["verified_groups"])]
    group = next((g for g in spec["skills"] if g.get("enabled", True) and g.get("gems")
                  and g["gems"][0]["name"] == setup["skill"] and g["gems"][0].get("enabled", True)), None)
    if not group:
        group = copy.deepcopy(setup.get("producer_group"))
        if (not group or len(spec["skills"]) >= 9 or group["gems"][0]["name"] != setup["skill"]
                or any(g.get("gems") and g["gems"][0]["name"] == setup["skill"] for g in spec["skills"])):
            return False
        spec["skills"].append(group)
    raw = format_unique_for_pob(gd.uniques_by_name[setup["item"]]["raw"])
    spec["items"] = _wear(spec["items"], weapon_set, missing, raw)
    if setup.get("attribute_changes"):
        spec.setdefault("attributeChoices", {}).update(dict(setup["attribute_changes"]))
    _bind(group, weapon_set)
    spec["skills"][spec.get("mainSocketGroup", 1) - 1][f"set{weapon_set}"] = False
    if setup.get("recovery_group"):
        if setup.get("replaced_group"):
            spec["skills"] = [g for g in spec["skills"] if g.get("label") != setup["replaced_group"]]
        if not any(g["gems"][0]["name"] == setup["recovery_group"]["gems"][0]["name"]
                   for g in spec["skills"] if g.get("gems")):
            spec["skills"].append(copy.deepcopy(setup["recovery_group"]))
    if setup.get("funded_charges"):
        spec.setdefault("config", {}).update(useFrenzyCharges=True, overrideFrenzyCharges=setup["funded_charges"])
    return True


def recovery_pairs(gd, spec, tier):
    """Discover a granted generator and a compatible spender, then let PoB prove their stats."""
    main = gd.find_gem(spec["skills"][spec.get("mainSocketGroup", 1)-1]["gems"][0]["name"])
    if "physical" not in main.tags:
        return
    existing = {g["gems"][0]["name"] for g in spec["skills"] if g.get("gems")}
    for node in spec["nodes"]:
        for opt in gd.nodes.get(int(node), {}).get("variantOptions") or []:
            for line in opt.get("stats", []):
                if not line.startswith("Grants Skill: "):
                    continue
                grant = gd.active_gems_by_name.get(line.split(": ", 1)[1])
                if not grant or "blood loss" not in (grant.description or "").lower():
                    continue
                if any((gd.nodes.get(int(n), {}).get("variantRequirement") or {}).get("nodeId") == int(node)
                       for n in spec["nodes"]):
                    continue
                for g in gd.active_gems_by_name.values():
                    if (g.from_item or g == main or "blood loss" not in (g.description or "").lower()
                            or not set(main.weapon_types).intersection(g.weapon_types)
                            or g.is_spirit or g.unlock_level > tier.character_level
                            or gd.gem_has_skill_type(g, "HasReservation")):
                        continue
                    trial = copy.deepcopy(spec)
                    trial.setdefault("attributeChoices", {})[str(node)] = opt["effectId"]
                    group = None
                    if g.name not in existing:
                        if len(spec["skills"]) >= 9:
                            # Free one manual auxiliary slot. Never remove a main,
                            # reservation or producer to make the pair fit.
                            mark = next((x for x in trial["skills"] if x.get("label", "").startswith("Mark (")), None)
                            if mark is None or len(spec["skills"]) > 9:
                                continue
                            trial["skills"].remove(mark)
                            trial["config"] = {k: v for k, v in trial["config"].items()
                                               if k in ("enemyIsBoss", "enemyLevel", "enemyDistance")}
                        group = dict(label=f"Travel ({g.name})", enabled=True, set1=True, set2=False, set3=False,
                                     includeInFullDPS=False, gems=[dict(name=g.name, id=g.id,
                                     level=min(tier.gem_level, g.natural_max_level), quality=tier.gem_quality)])
                        trial["skills"].append(group)
                    yield trial, group


def _setup_buffs(gd, skill, tier, level):
    """Shortlist non-lineage attack buffs that a setup hit can grant on a lone boss."""
    if tier.support_slots < 1:
        return
    for support in gd.get_compatible_supports(skill, max_level=level, limit=999, allow_lineage=False):
        desc = (support.description or "").lower()
        if ("your attacks" in desc and "hit" in desc and not re.search(r"\bkill", desc)
                and not support.is_lineage):
            yield support


def _clear_the_way(gd, spec, gem):
    """Charge Regulation and Barrage would spend the same charges. A Mark gives up its slot if none is free."""
    spec = copy.deepcopy(spec)
    main = spec["skills"][spec.get("mainSocketGroup", 1) - 1]
    lead = lambda group: group["gems"][0]["name"] if group.get("gems") else ""
    spec["skills"] = [g for g in spec["skills"] if g is main or lead(g) not in ("Charge Regulation", "Barrage")]
    if len(spec["skills"]) >= 9 and not set(charge_producers(gd, gem)) & set(map(lead, spec["skills"])):
        mark = next((g for g in spec["skills"] if g is not main and g.get("label", "").startswith("Mark (")), None)
        if mark is not None:
            spec["skills"].remove(mark)
    spec["mainSocketGroup"] = next(i for i, g in enumerate(spec["skills"], 1) if g is main)
    return spec


def try_charge_setup(worker, gd, spec, gem, tier, economy, remaining, *, allow_recovery=True):
    from dataclasses import asdict
    from .charge_cycle import may_spend_frenzy, needs_frenzy, takes_one_charge
    from .verifier import verify_build_spec

    optional = may_spend_frenzy(gd, gem) or takes_one_charge(gem)
    if not (needs_frenzy(gd, gem) or optional) or tier.is_ssf or not tier.allow_uniques or remaining < 0:
        return
    plain, original = None, spec
    if optional:
        spec = _clear_the_way(gd, spec, gem)
    for proposal in discover_charge_setup(worker, gd, spec, gem, economy, remaining, tier=tier):
        candidate = copy.deepcopy(spec)
        setup = asdict(proposal)
        if not equip_charge_setup(gd, candidate, setup):
            continue
        # Re-witness from neutral inputs after changing the generating set.
        candidate["config"] = {k: v for k, v in candidate.get("config", {}).items()
                               if k in ("enemyIsBoss", "enemyLevel", "enemyDistance", "enemyPhysicalReduction")}
        best = None
        def assess(trial, group):
            nonlocal best
            report = verify_build_spec(worker, gd, trial, gem, tier=tier, inspect_roundtrip_xml=True)
            if (not report.valid or not report.xml_roundtrip_checked or not report.xml_roundtrip_ok
                    or report.dropped_nodes or report.dropped_slots or not report.charge_payment):
                return
            if group and not report.charge_payment["recovery_skill"]:
                return
            if best is None or report.witnessed_effective_dps > best[1].witnessed_effective_dps:
                trial["config"] = report.witnessed_config
                removed = next((g.get("label") for g in candidate["skills"] if g not in trial["skills"]), "")
                best = trial, report, dict(setup, recovery_group=group, replaced_group=removed,
                                           funded_charges=report.witnessed_config.get("overrideFrenzyCharges"))

        assess(candidate, None)
        if allow_recovery and (not best or (best[1].charge_payment["life"] > 0 and not spec.get("one_button"))):
            for trial, group in recovery_pairs(gd, candidate, tier):
                assess(trial, group)
        if best and proposal.producer_group:
            # Only challenge a newly socketed generator. Preserve the user's
            # existing links and the paid recovery action in the winning plan.
            base, _, details = best
            idx = next(i for i, g in enumerate(base["skills"])
                       if g.get("gems") and g["gems"][0]["name"] == proposal.skill)
            for support in _setup_buffs(gd, gd.find_gem(proposal.skill), tier, spec["level"]):
                trial = copy.deepcopy(base)
                group = trial["skills"][idx]
                group["gems"].append(dict(id=support.id, name=support.name, level=1, quality=0))
                report = verify_build_spec(worker, gd, trial, gem, tier=tier, inspect_roundtrip_xml=True)
                if (report.valid and report.xml_roundtrip_checked and report.xml_roundtrip_ok
                        and not report.dropped_nodes and not report.dropped_slots and report.charge_payment
                        and report.witnessed_effective_dps > best[1].witnessed_effective_dps):
                    trial["config"] = report.witnessed_config
                    best = trial, report, dict(details, producer_group=group,
                                               funded_charges=report.witnessed_config.get("overrideFrenzyCharges"))
        if best and optional:
            if plain is None:
                plain = verify_build_spec(worker, gd, copy.deepcopy(original), gem, tier=tier, inspect_roundtrip_xml=False)
            if plain.valid and plain.witnessed_effective_dps >= best[1].witnessed_effective_dps:
                continue  # the refill takes longer than the charges are worth
        if best:
            return best


def challenge_supports(worker, gd, spec, gem, supports, tier, economy, remaining, baseline, locked, log):
    """Test newly payable supports against each unlocked link at the same budget."""
    from .data_extractor import support_family_keys
    from .economy import equipped_lineage_cost, is_lineage_allowed_for_tier
    from .verifier import verify_build_spec

    args = dict(max_level=tier.character_level, limit=999, offense_profile=spec.get("offenseProfile", ""),
                allow_lineage=not tier.is_ssf and is_lineage_allowed_for_tier(tier.name, tier.character_level))
    excluded = {}
    gd.get_compatible_supports(gem, exclusion_log=excluded, **args)
    paid = gd.get_compatible_supports(gem, price_rage_life=True, **args)
    best = None
    best_dps = baseline.witnessed_effective_dps
    index = spec.get("mainSocketGroup", 1) - 1
    for new in paid:
        timed = "vampiric boost every" in (new.description or "").lower()
        if (new.name not in excluded and not timed) or any(g.name == new.name for g in supports):
            continue
        if new.is_lineage and any(new.name == g["name"] for group in spec["skills"] for g in group["gems"]):
            continue
        extra = economy.price_of_lineage_support(new.name) if new.is_lineage else 0
        if extra > remaining:
            log.append(dict(support=new.name, reason="budget", price=extra))
            continue
        for i, old in enumerate(supports):
            if old.name in locked or any(support_family_keys(g) & support_family_keys(new)
                                         for j, g in enumerate(supports) if i != j):
                continue
            trial = copy.deepcopy(spec)
            link = trial["skills"][index]["gems"]
            if len(link) <= i + 1 or link[i+1]["name"] != old.name:
                continue
            link[i+1] = dict(id=new.id, name=new.name, level=1, quality=0)
            installed = equipped_lineage_cost(gd, trial, economy)
            if installed > remaining + 1e-8:
                log.append(dict(support=new.name, replacing=old.name, reason="budget", price=installed))
                continue
            report = verify_build_spec(worker, gd, trial, gem, tier=tier, inspect_roundtrip_xml=True)
            reason = "outscored"
            if (not report.valid or not report.xml_roundtrip_checked or not report.xml_roundtrip_ok
                    or report.dropped_nodes or report.dropped_slots or not report.charge_payment
                    or (timed and not report.charge_payment.get("timed_boost"))
                    or (not timed and not report.rage_price)):
                reason = "unverified"
            elif report.total_ehp < baseline.total_ehp:
                reason = "lower_ehp"
            elif report.witnessed_effective_dps > best_dps:
                best_dps = report.witnessed_effective_dps
                best = trial, [*supports[:i], new, *supports[i+1:]], report, extra
                for other in log:
                    if other.get("reason") == "selected":
                        other["reason"] = "outscored"
                reason = "selected"
            log.append(dict(support=new.name, replacing=old.name, reason=reason, price=extra,
                            issues=report.hard_violations, payment=report.charge_payment,
                            dps=report.witnessed_effective_dps, baseline=baseline.witnessed_effective_dps))
    return best
