"""Blind, non-promoting spell delivery trials with fresh native witnesses."""
from copy import deepcopy
import math

from .economy import equipped_lineage_cost
from .progression_skills import _skill_group
from .spell_delivery import energy_hosts, source_group, spell_screen
from .tree_optimizer import repair_attribute_choices


def control(spec):
    result = deepcopy(spec)
    result["includeGroupWitness"] = True
    result["includeExports"] = False
    result["config"] = {k:v for k,v in spec["config"].items() if k.startswith("quest")}
    result["config"].update(enemyLevel=82,enemyIsBoss="Pinnacle",enemyDistance=10,multiplierRage=0)
    if result.get("mainSocketGroup",1)!=1:
        raise ValueError("Requires primary slot one")
    result["skills"][0].update(mainActiveSkill=1,pinMainActiveSkill=True)
    result["skills"][0]["gems"][0].pop("statSet",None)
    return result

def names(spec):
    return [g["gems"][0]["name"] for g in spec["skills"]]

def drivers(gd, base):
    """Choose one unlinked, repeatable projectile per element. No host input."""
    occupied = set(names(base))
    skip = {"meta","travel","channelling","minion","curse","buff","trigger","totem","payoff",
            "duration","sustained","conditional","detonator"}
    elements = {"fire","cold","lightning"}
    for gem in sorted(gd.active_gems,key=lambda x:(x.cast_time,x.name)):
        tags = set(gem.tags)
        if (gem.tier <= 0 or gem.from_item or gem.is_spirit or gem.cooldown or gem.cast_time<=0
                or gem.unlock_level>base["level"] or gem.name in occupied or tags & skip
                or not {"projectile","spell","repeatable"} <= tags or not elements & tags):
            continue
        elements -= tags
        yield gem

def driver_trial(host, direct, gem):
    # Reuse a group vacated by a reservation. No assumed extra active slots.
    if len(host["skills"]) >= len(direct["skills"]):
        return None
    trial=deepcopy(host)
    group=_skill_group(gem,trial["level"],"Driver")
    group.update(set1=True,set2=False,set3=False)
    trial["skills"].append(group)
    return trial

def _links(spec):
    return [g["name"] for g in spec["skills"][0]["gems"]]


def _margins(st):
    return {k: getattr(st, k + "_val") - getattr(st, "req_" + k) for k in ("str", "dex", "int")}


def _repair_links(spec, base, applied):
    """Keep the original order, restoring displaced supports only within available sockets."""
    group = spec["skills"][0]
    inactive = set(_links(spec)[2:]) - set(applied)
    if not inactive:
        return []
    keep = group["gems"][:2]
    available = min(6, len(group["gems"]))
    keep.extend(deepcopy(g) for g in base["skills"][0]["gems"][1:] if g["name"] not in inactive)
    group["gems"] = keep[:available]
    return sorted(inactive)


def _check(ev, spec, target):
    if not ev.ok:
        raise ValueError(ev.error or "native_eval_failed")
    if ev.main_skill_name != target or ev.active_weapon_set != 1:
        raise ValueError("wrong_payload_or_set")
    witnesses = {g.index: g for g in ev.group_witnesses}
    for i, group in enumerate(spec["skills"], 1):
        if not group.get("enabled", True):
            continue
        observed = witnesses.get(i)
        expected = [g["name"] for g in group["gems"] if g.get("enabled", True)]
        if not observed or observed.gems != expected:
            raise ValueError(f"group_mismatch:{i}")
    primary = witnesses[1]
    hosted = _links(spec)[0] != target
    if primary.weapon_set not in (0, 1) or primary.is_meta != hosted:
        raise ValueError("wrong_primary_binding")
    if hosted and _links(spec)[0] not in ev.applied_supports:
        raise ValueError("host_not_applied")


def _trial(worker, gd, base, spec, price, limit, extra=None):
    target = names(base)[0]
    host = names(spec)[0] if names(spec)[0] != target else None
    row = dict(host=host, added=extra, initial=_links(spec),
               displaced=sorted(set(names(base)[1:]) - set(names(spec)[1:])))
    try:
        ev = worker.evaluate_spec(spec)
        _check(ev, spec, target)
        if host:
            row["removed_inactive"] = _repair_links(spec, base, ev.applied_supports)
            if row["removed_inactive"]:
                ev = worker.evaluate_spec(spec)
                _check(ev, spec, target)
        row.update(links=_links(spec), applied=ev.applied_supports, divines=price(spec))
        if limit is not None and row["divines"] > limit + 1e-8:
            raise ValueError("over_budget")
        if host and min(_margins(ev.stats).values()) < 0:
            row["before"] = _margins(ev.stats)
            cls = gd.find_class(spec["classId"])
            asc = gd.find_ascendancy(cls, ev.ascendancy_name)
            attrs, _ = repair_attribute_choices(
                worker, gd, cls, asc, gd.find_gem(target), [int(n) for n in spec["nodes"]], [],
                spec.get("attributeChoices"), ev, weapon_sets=spec.get("weaponSets"))
            row["changed"] = {k: v for k, v in attrs.items() if spec["attributeChoices"].get(k) != v}
            spec["attributeChoices"] = attrs
            ev = worker.evaluate_spec(spec)
            _check(ev, spec, target)
        st = ev.stats
        row.update(margins=_margins(st), spirit=st.spirit_unreserved, disabled=st.disabled_item_slots,
                   source=st.trigger_source, rate=st.skill_trigger_rate, energy=st.trigger_energy_per_second,
                   need=st.trigger_max_energy, mana=st.mana_unreserved, regen=st.mana_regen,
                   cost=st.mana_cost, average=st.average_damage, ehp=st.total_ehp)
        if st.disabled_item_slots or min(row["margins"].values()) < 0 or st.spirit_unreserved < 0:
            raise ValueError("equipment_attributes_or_spirit")
        if set(row["links"][2 if host else 1:]) - set(ev.applied_supports):
            raise ValueError("inactive_support")
        if host:
            driver = source_group(st, ev.group_witnesses, 1)
            if not driver:
                raise ValueError("no_independent_source")
            row.update(driver=driver.gem_name, driver_cost=driver.mana_cost,
                       invocation=gd.gem_has_skill_type(gd.find_gem(host), "Invocation"))
            if extra and (driver.gem_name != extra or driver.index != len(spec["skills"])):
                raise ValueError("alternate_driver_not_selected")
        for key, kwargs in (("paced", {}), ("phased", {"window": 10, "gap": 6})):
            result = spell_screen(st, ev.group_witnesses, hosted=bool(host),
                                  utilities=True, reserve=True, **kwargs)
            result["payload_equivalent"] = result["paid_per_second"] * result["hits_per_use"] * st.average_damage
            row[key] = result
        if not row["paced"]["paid"]:
            raise ValueError("no_paid_payload")
        if row["paced"]["failed"] or row["phased"]["failed"]:
            raise ValueError("missed_payment")
        if not row["phased"]["paid"]:
            raise ValueError("no_phased_payload")
        # Confirm both sets with the changed stats/reservations before recording a viable screen.
        swaps = [(bool(g.get("set1", True)), i) for i, g in enumerate(spec["skills"], 1)
                 if g.get("set2") and g.get("enabled", True)]
        if swaps:
            swap = worker.evaluate_spec(dict(spec, activeWeaponSet=2, mainSocketGroup=min(swaps)[1]))
            if not swap.ok or swap.active_weapon_set != 2:
                raise ValueError("swap_unavailable")
            row["swap"] = dict(margins=_margins(swap.stats), spirit=swap.stats.spirit_unreserved,
                               disabled=swap.stats.disabled_item_slots)
            if swap.stats.disabled_item_slots or min(_margins(swap.stats).values()) < 0 or swap.stats.spirit_unreserved < 0:
                raise ValueError("invalid_swap")
        if host:
            exported = worker.evaluate_spec(dict(spec, includeExports=True))
            if not exported.ok or not exported.pob_xml:
                raise ValueError("no_export")
            imported = worker.evaluate_xml(exported.pob_xml)
            if (not imported.ok or imported.main_skill_name != target or imported.active_weapon_set != 1
                    or set(imported.applied_supports) != set(ev.applied_supports)
                    or imported.stats.trigger_source != st.trigger_source
                    or not all(math.isclose(getattr(imported.stats, k), getattr(st, k), rel_tol=1e-6)
                               for k in ("skill_trigger_rate", "mana_cost", "average_damage", "spirit_unreserved"))):
                raise ValueError("reimport_drift")
            row["reimport"] = True
        row["status"] = "manual_invocation_unpriced" if row.get("invocation") else (
            "expected_energy_only" if host else "direct_control")
    except ValueError as exc:
        row["status"] = str(exc)
    return row


def explore_delivery(worker, gd, spec, gem, economy, estimate, limit):
    """Challenge the direct build within blind generation. Never score expected procs as guaranteed DPS."""
    if spec.get("one_button") or spec.get("mainSocketGroup", 1) != 1:
        return {"skip": "mode_or_primary"}
    if ("spell" not in gem.tags or set(gem.tags) & {"meta", "channelling", "minion", "totem", "sustained"}
            or not gd.gem_has_skill_type(gem, "Triggerable")):
        return {"skip": "not_direct_triggerable_spell"}
    if not spec.get("skills") or not all(g.get("gems") for g in spec["skills"]) or names(spec)[0] != gem.name:
        return {"skip": "nonstandard_groups"}
    if any(link["name"] not in gd.support_gems_by_name for link in spec["skills"][0]["gems"][1:]):
        return {"skip": "multiple_payloads_or_unknown_links"}
    base = control(spec)
    choices = list(drivers(gd, base))
    fixed = estimate - equipped_lineage_cost(gd, base, economy)

    def price(trial):
        return round(fixed + equipped_lineage_cost(gd, trial, economy), 6)

    rows = [_trial(worker, gd, base, base, price, limit)]
    for host in energy_hosts(gd, base):
        name = names(host)[0]
        desc = gd.find_gem(name).description.lower()
        if any(text in desc for text in ("you kill", "is killed", "damaged by enemy", "you dodge")):
            rows.append(dict(host=name, status="external_event_unwitnessed"))
            continue
        row = _trial(worker, gd, base, host, price, limit)
        rows.append(row)
        if row["status"] in ("equipment_attributes_or_spirit", "inactive_support", "host_not_applied"):
            continue
        for candidate in choices:
            variant = driver_trial(host, base, candidate)
            if variant is None:
                row["driver_skip"] = "no_vacated_group"
                break
            rows.append(_trial(worker, gd, base, variant, price, limit, candidate.name))
    return dict(control=gem.name, cap=limit, drivers=[g.name for g in choices], trials=rows,
                decision="retain_direct_unverified_trigger_timing")
