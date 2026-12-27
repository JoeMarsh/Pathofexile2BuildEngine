"""Bounded, stage-local skill trials on the character's actual tree and gear."""
from __future__ import annotations

from copy import deepcopy

from .campaign_boss_benchmark import _max_gem_level_for_char_level, _support_slots_for_char_level
from .data_extractor import is_unmodeled_dead_support, requires_runic_ward_pool, support_family_keys
from .rage_pricing import has_rage, price_spec, snapshot_stacks
from .rotation_optimizer import evaluate_paid_boss_cycle, score_pack_clear_capability


def _name(group):
    return group["gems"][0]["name"]


def _weapon_types(gd, spec):
    suffix = "" if spec.get("activeWeaponSet", 1) == 1 else " Swap"
    bases = {b["name"]: b["type"] for b in gd.bases}
    out = set()
    for item in spec["items"]:
        if item["slot"] in {"Weapon 1" + suffix, "Weapon 2" + suffix}:
            for line in item["raw"].splitlines()[1:3]:
                if line.strip() in bases:
                    out.add(bases[line.strip()])
    return out


def _available(gd, gem, weapons, level):
    if gem.from_item or gem.is_support or gem.tier < 1 or gem.unlock_level > level:
        return False
    if gd.gem_has_skill_type(gem, "RequiresShield") and "Shield" not in weapons:
        return False
    return not gem.weapon_types or bool(weapons.intersection(gem.weapon_types))


def _fits(gd, active, support, others, level):
    return (support.is_support and not support.from_item and support.unlock_level <= level
            and not is_unmodeled_dead_support(support) and not requires_runic_ward_pool(support)
            and gd.can_support_gem(active, support)
            and not any(support_family_keys(support) & support_family_keys(o) for o in others))


def _legal(ev):
    if not ev.ok:
        return False
    s = ev.stats
    return (s.spirit_unreserved >= 0 and s.str_val >= s.req_str and s.dex_val >= s.req_dex
            and s.int_val >= s.req_int and s.life_cost < s.life
            and (s.blood_magic or s.has_infernal_flame or s.mana_cost <= s.mana_unreserved))


def _can_trigger(gem, witnesses):
    """A Herald cannot prove its own kill condition."""
    if "herald" not in gem.tags:
        return True
    attacks = [w for w in witnesses if not (w.is_herald or w.is_reservation or w.is_meta or w.is_minion)
               and (w.average_damage > 0 or w.impact_dps > 0)]
    desc = gem.description.lower()
    if "blood loss" in desc:
        return any(w.bleed_chance > 0 for w in attacks)
    if "shock" in desc:
        return any(w.shock_chance > 0 for w in attacks)
    if "shatter" in desc:
        return any(w.freeze_buildup_avg > 0 for w in attacks)
    if "poison" in desc:
        return any(w.poison_chance > 0 for w in attacks)
    return "overkill" in desc and bool(attacks)


def _skill_group(gem, level, label, supports=()):
    return dict(label=label, enabled=True, includeInFullDPS=label == "Main Skill",
                mainActiveSkill=1, gems=[
                    dict(name=gem.name, id=gem.id, level=_max_gem_level_for_char_level(gem, level), quality=0),
                    *[dict(name=s.name, id=s.id, level=1, quality=0) for s in supports],
                ])


def _conditional_clear(gem):
    """Reject splash that needs an independently primed first enemy."""
    desc = gem.description.lower()
    return any(s in desc for s in ("primed for", "if the target is", "if the enemy is",
                                    "requires a corpse", "consumes a charge"))


def _starter(gd, group):
    gem = gd.gems_by_name[_name(group)]
    supports = _support_list(gd, group)
    return dict(skill=gem.name, unlockLevel=gem.unlock_level,
                supports=[s.name for s in supports],
                supportLevels=[s.unlock_level for s in supports])


def _spirit_options(gd, level, weapons):
    # A periodic heal or releasing stored prevention needs no kill chain.
    # Keep their utility distinct from persistent damage on the boss.
    for gem in gd.spirit_gems:
        if not gem.spirit_cost or not _available(gd, gem, weapons, level):
            continue
        desc = gem.description.lower()
        if "periodically" in desc and "heal" in desc:
            yield gem, "periodic heal"
        elif "physical damage" in desc and "prevented" in desc and "armour" in desc:
            yield gem, "stored prevention"
        elif "block chance passively" in desc and "Shield" in weapons:
            yield gem, "passive block"


def _recovery_score(st, hardcore):
    return (st.mana_regen / max(1, st.mana_unreserved)
            + (2 if hardcore else 1) * st.life_regen / max(1, st.life))


def _fit_reservations(gd, groups, level, slots, weapons, one_button, hardcore, trial, evidence):
    """Only add a reservation or regeneration link after measuring the whole kit."""
    present = {_name(group) for group in groups}
    notes = evidence["notes"]
    # Reserve recovery links before considering an optional active buff.
    def recovery_links():
        candidates = [s for s in gd.support_gems if not s.is_lineage and s.unlock_level <= level
                      and "persistent buff" in s.description.lower()
                      and "regeneration" in s.description.lower()]
        seen = set()
        for g in groups:
            if _role(g, gd.gems_by_name[_name(g)]) == "spirit":
                for support in _support_list(gd, g):
                    seen.update(support_family_keys(support))
        for _ in range(2):
            ev = trial(groups)
            score = _recovery_score(ev.stats, hardcore)
            best = None
            for i, g in enumerate(groups):
                active = gd.gems_by_name[_name(g)]
                if _role(g, active) != "spirit" or len(g["gems"]) > slots:
                    continue
                for sup in candidates:
                    if seen & support_family_keys(sup) or not _fits(gd, active, sup, _support_list(gd, g), level):
                        continue
                    proposed = deepcopy(groups)
                    proposed[i]["gems"].append(dict(name=sup.name, id=sup.id, level=1, quality=0))
                    test = trial(proposed)
                    if _legal(test) and _recovery_score(test.stats, hardcore) > score + 1e-6:
                        score = _recovery_score(test.stats, hardcore)
                        best = (i, sup, proposed[i])
            if not best:
                break
            index, sup, choice = best
            groups[index] = choice
            seen.update(support_family_keys(sup))
            notes.append(f"Link {sup.name} to {_name(choice)} for recovery.")

    if any(_role(g, gd.gems_by_name[_name(g)]) == "spirit" for g in groups):
        recovery_links()
    for gem, reason in sorted(_spirit_options(gd, level, weapons),
                              key=lambda x: x[1] == "stored prevention"):
        if gem.name in present or len(groups) >= 9:
            continue
        ev = trial(groups)
        if gem.spirit_cost > ev.stats.spirit_unreserved:
            continue
        if reason == "stored prevention" and (one_button or ev.stats.armour <= 0):
            continue
        item = _skill_group(gem, level, gem.name)
        checked = trial([*groups, item], witnesses=True)
        if (not _legal(checked) or checked.stats.spirit_unreserved >= ev.stats.spirit_unreserved
                or not any(w.gem_name == gem.name and w.is_reservation for w in checked.group_witnesses)):
            continue
        groups.append(item)
        notes.append(f"Reserve {gem.name} for {reason} once you have {gem.spirit_cost} Spirit.")
        recovery_links()


def _environment(spec, level):
    # Keep campaign quest state and resistance penalties. Never carry a later
    # stage's damage, Rage, broken armour or full-pool leech assumptions back.
    cfg = {k: v for k, v in spec.get("config", {}).items() if k.startswith("quest") or k in (
        "enemyIsBoss", "enemyLevel", "resistancePenalty", "enemyDistance", "enemyPhysicalReduction",
        "conditionMoving",
    )}
    cfg["purpleFlameStacks"] = 0
    cfg.setdefault("enemyIsBoss", "Boss" if level < 80 else "Pinnacle")
    cfg.setdefault("enemyLevel", min(level, 82))
    return cfg


def _role(group, gem):
    label = group.get("label") or ""
    if label == "Main Skill":
        return "main"
    if gem.is_spirit or gem.spirit_cost:
        return "spirit"
    if "curse" in gem.tags:
        return "curse"
    if label.startswith("Travel"):
        return "travel"
    if label.startswith("Clear"):
        return "clear"
    return "combo"


def _support_list(gd, group):
    return [gd.gems_by_name[g["name"]] for g in group["gems"][1:]]


def _clean(gd, group, level, slots):
    active = gd.gems_by_name[_name(group)]
    main = group["gems"][0]
    main["level"] = min(main["level"], _max_gem_level_for_char_level(active, level))
    kept = []
    links = []
    for entry in group["gems"][1:]:
        support = gd.gems_by_name.get(entry["name"])
        if len(kept) == slots:
            break
        if (support and entry.get("enabled", True) and _fits(gd, active, support, kept, level)):
            kept.append(support)
            links.append(entry)
    group["gems"] = [main, *links]
    return group


def _unique_links(gd, groups):
    # Ordinary supports can recur across skills. A second lineage gem or
    # the same personal buff on another reservation cannot stack.
    seen = set()
    for group in groups:
        links = [group["gems"][0]]
        for entry in group["gems"][1:]:
            support = gd.gems_by_name[entry["name"]]
            if support.is_lineage or support.is_spirit and support.spirit_cost:
                family = support_family_keys(support)
                if family & seen:
                    continue
                seen.update(family)
            links.append(entry)
        group["gems"] = links


def select_stage_skills(worker, gd, spec, stage, *, previous=None, target=None, one_button=False, hardcore=False):
    """Return isolated spec, display groups and evidence for a prepared stage."""
    spec, stage = deepcopy(spec), deepcopy(stage)
    level = int(spec["level"])
    weapons = _weapon_types(gd, spec)
    slots = _support_slots_for_char_level(level)
    if stage.get("gearTier") == "ssf":
        slots = min(slots, 4)
    gems = gd.gems_by_name
    allowed = lambda g: _available(gd, g, weapons, level)
    groups = [_clean(gd, g, level, slots) for g in spec["skills"] if g.get("enabled", True)
              and g.get("gems") and g["gems"][0].get("enabled", True)
              and _name(g) in gems and allowed(gems[_name(g)])]
    if not groups or _name(groups[0]) != _name(spec["skills"][0]):
        raise ValueError(f"No legal active main skill at level {level} with {sorted(weapons)}")
    groups[0]["label"] = "Main Skill"
    _unique_links(gd, groups)
    primary = gems[_name(groups[0])]
    old = (previous or {}).get("spec", {}).get("skills", [])
    cfg = _environment(spec, level)
    from .boss_states import shield_wall_shatter_allowed
    if gd.gem_has_skill_type(primary, "Wall") and not one_button and any(
        shield_wall_shatter_allowed(gems[_name(g)].name, gems[_name(g)].tags, source="progression_skills")
        for g in groups[1:]
    ):
        cfg["conditionShieldWallSlammed"] = True
    if not one_button and any("curse" in gems[_name(g)].tags for g in groups[1:]):
        cfg.update(conditionEnemyCursed=True, conditionCursedEnemyRecently=True)
    spec.update(mainSocketGroup=1, skills=groups, config=cfg, includeGroupWitness=True, includeExports=False)
    evidence = {"trials": 0, "removed": [], "weapons": sorted(weapons), "boss": [], "clear": [], "notes": []}
    base = worker.evaluate_spec(spec)
    if not base.ok:
        raise ValueError(base.error)

    def trial(skills, config=cfg, *, witnesses=False):
        evidence["trials"] += 1
        return worker.evaluate_skills_fast(skills, config=config, include_group_witness=witnesses)

    # Remove unearned buffs before a fast probe can use their stats.
    for group in groups[1:]:
        active = gems[_name(group)]
        if not _can_trigger(active, base.group_witnesses):
            evidence["removed"].append(f"{active.name} has no independent trigger")
            groups.remove(group)
    while len(groups) > 1 and not _legal(trial(groups)):
        # A support can raise the reservation or required attributes. Drop
        # optional links before removing a reservation.
        optional = next((g for g in reversed(groups[1:]) if len(g["gems"]) > 1
                         and _role(g, gems[_name(g)]) == "spirit"), None)
        if optional:
            evidence["removed"].append(optional["gems"].pop()["name"])
            continue
        optional = next((g for g in reversed(groups[1:]) if _role(g, gems[_name(g)]) == "spirit"), None)
        if not optional:
            break
        groups.remove(optional)
        evidence["removed"].append(_name(optional))
    if not _legal(trial(groups)):
        from .progression_gear import fit_stage_attributes
        fit = fit_stage_attributes(worker, gd, spec, stage, previous=previous, target=target,
                                   one_button=one_button, hardcore=hardcore)
        spec, stage = fit["spec"], fit["stage"]
        groups = spec["skills"]
        if not _legal(worker.evaluate_spec(spec)):
            raise ValueError(f"Level {level} baseline does not meet its costs or requirements")

    # Compare independently usable, weapon-compatible attacks on two native
    # targets. A pack score includes coverage and mana and is not single-target DPS.
    ordinary = [g for g in gd.active_gems if allowed(g) and "attack" in g.tags
                and "area" in g.tags and weapons.intersection(g.weapon_types)
                and not _conditional_clear(g)
                and not (set(g.tags) & {"travel", "trigger", "meta", "totem", "persistent",
                                        "minion", "payoff", "conditional", "sustained"})]
    ordinary.sort(key=lambda g: (g.unlock_level, g.name))
    early = level <= 31 and getattr(target, "name", target) != primary.name
    pack_cfg = dict(_environment(spec, level), enemyIsBoss="None")
    fixed = [g for g in groups[1:] if _role(g, gems[_name(g)]) == "spirit"]
    previous_links = {_name(g): _support_list(gd, g) for g in old}

    def standalone(group, mapping):
        ev = trial([group, *fixed], pack_cfg if mapping else _environment(spec, level), witnesses=True)
        gem = gems[_name(group)]
        if not _legal(ev) or ev.main_skill_name != gem.name:
            return 0.
        # A multipart slam may have a zero-damage wrapper. Compare only
        # its witnessed first impact, with no free second landing.
        main = next((w for w in ev.group_witnesses if w.index == 1), None)
        if main and ev.stats.effective_dps <= 1 and main.impact_dps > 0:
            ev.stats.effective_dps = main.impact_dps
        if ev.stats.effective_dps <= 1:
            return 0.
        if mapping:
            return score_pack_clear_capability(gem, ev, gd)
        return evaluate_paid_boss_cycle(gem, _support_list(gd, group), ev.stats, ev.group_witnesses, gd,
                                        one_button=True).realized_paid_dps

    def links(active, current):
        candidates = [*previous_links.get(active.name, []),
                      *gd.get_compatible_supports(active, max_level=level, limit=9, allow_lineage=False)]
        seen = set()
        for s in candidates:
            if s.name not in seen and _fits(gd, active, s, current, level):
                seen.add(s.name)
                yield s

    def choose_attack(pool, mapping):
        tests = []
        for gem in pool:
            group = _skill_group(gem, level, "Main Skill")
            value = standalone(group, mapping)
            if value:
                tests.append((value, group))
        if not tests:
            return None
        # Keep the prior choice in contention even if its unlinked damage
        # missed the shortlist. A strong support interaction can reverse it.
        best = None
        previous_names = {_name(g) for g in old if _name(g) in gems and
                          _role(g, gems[_name(g)]) == ("clear" if mapping else "main")}
        for rank, (value, group) in enumerate(sorted(tests, key=lambda x: -x[0])):
            if rank >= 2 and _name(group) not in previous_names:
                continue
            gem = gems[_name(group)]
            for _ in range(min(2, slots)):
                chosen = None
                for support in links(gem, _support_list(gd, group)):
                    sample = deepcopy(group)
                    sample["gems"].append(dict(name=support.name, id=support.id, level=1, quality=0))
                    score = standalone(sample, mapping)
                    if score > value * 1.001:
                        value, chosen = score, sample
                if chosen is None:
                    break
                group = chosen
            evidence["clear" if mapping else "boss"].append(
                dict(skill=gem.name, score=round(value, 2), supports=[s.name for s in _support_list(gd, group)]))
            if best is None or value > best[0]:
                best = (value, group)
        return best

    if early:
        contender = choose_attack(ordinary, False)
        reference = standalone(groups[0], False)
        if contender and contender[0] > reference * 1.01:
            groups[0] = contender[1]
            primary = gems[_name(groups[0])]
        evidence["referenceBoss"] = round(reference, 2)

    # Refresh the snapshot after edits. An unearned Rage or armour condition
    # must not turn a conditional link into an apparent upgrade.
    def paid(skills):
        ev = trial(skills, witnesses=True)
        if not _legal(ev) or ev.main_skill_name != primary.name:
            return 0., None
        sups = _support_list(gd, skills[0])
        m = evaluate_paid_boss_cycle(primary, sups, ev.stats, ev.group_witnesses, gd, one_button=one_button)
        return m.realized_paid_dps, m

    ev = trial(groups, witnesses=True)
    if has_rage(ev.stats, ev.group_witnesses):
        cfg["multiplierRage"] = snapshot_stacks(
            primary, ev.stats, ev.group_witnesses, gd, supports=_support_list(gd, groups[0]),
            one_button=one_button, weapon_set=ev.active_weapon_set)
    for i, group in enumerate(groups):
        if _role(group, gems[_name(group)]) not in ("main", "combo"):
            continue
        value, rotation = paid(groups)
        # Preserve the endgame pair for the coupled Rage/armour optimizer.
        # One representative stack count cannot price a spender's uptime.
        if level >= 80 and rotation and rotation.shatter_group_index:
            continue
        for entry in list(reversed(group["gems"][1:])):
            sample = deepcopy(groups)
            sample[i]["gems"].remove(entry)
            without, _ = paid(sample)
            if without >= value * .9999:
                evidence["removed"].append(entry["name"])
                group["gems"].remove(entry)
                value = without
        while len(group["gems"]) <= slots:
            pick = None
            for support in links(gems[_name(group)], _support_list(gd, group)):
                sample = deepcopy(groups)
                sample[i]["gems"].append(dict(name=support.name, id=support.id, level=1, quality=0))
                score, _ = paid(sample)
                if score > value * 1.001:
                    value, pick = score, sample[i]["gems"]
            if not pick:
                break
            group["gems"] = pick

    # Check first-act access against the earliest available tier. Level-15
    # measurements are comparisons on the checkpoint, not level-one numbers.
    if early and not one_button:
        pool = [g for g in ordinary if g.name != primary.name and
                (level > 15 or g.unlock_level == 1)]
        pick = choose_attack(pool, True)
        if pick:
            clear_score, clear = pick
            clear.update(label=f"Clear ({_name(clear)})", includeInFullDPS=False)
            if _legal(trial([*groups, clear])):
                groups.append(clear)
                evidence["clearSkill"] = _name(clear)
                evidence["clearScore"] = round(clear_score, 2)
                if level <= 15:
                    evidence["starter"] = _starter(gd, clear)
    if not one_button and len(groups) < 9 and not any("travel" in gems[_name(g)].tags for g in groups):
        movement = []
        for gem in gd.active_gems:
            if "travel" not in gem.tags or not allowed(gem) or "attack" not in gem.tags:
                continue
            if not (weapons.intersection(gem.weapon_types) or gd.gem_has_skill_type(gem, "RequiresShield")):
                continue
            utility = _skill_group(gem, level, f"Travel ({gem.name})")
            ev = trial([*groups, utility], witnesses=True)
            w = next((x for x in ev.group_witnesses if x.gem_name == gem.name), None)
            if _legal(ev) and w and w.speed > 0 and w.mana_cost <= ev.stats.mana_unreserved:
                movement.append((w.speed, utility, w.mana_cost, w.mana_per_second_cost))
        if movement:
            speed, utility, mana, drain = max(movement, key=lambda x:x[0])
            groups.append(utility)
            evidence["movement"] = dict(skill=_name(utility), speed=speed, mana=mana, manaPerSecond=drain,
                                         unlockLevel=gems[_name(utility)].unlock_level)
    _fit_reservations(gd, groups, level, slots, weapons, one_button, hardcore, trial, evidence)

    ev = worker.evaluate_spec(spec)
    if not _legal(ev) or ev.main_skill_name != primary.name:
        raise ValueError(f"Level {level} failed full skill verification")
    sups = _support_list(gd, groups[0])
    m = evaluate_paid_boss_cycle(primary, sups, ev.stats, ev.group_witnesses, gd, one_button=one_button)
    priced = price_spec(worker, gd, primary, sups, spec, ev, one_button=one_button, restore=True)
    evidence.update(bossDps=round(priced.dps if priced else m.realized_paid_dps, 2),
                    spiritFree=ev.stats.spirit_unreserved, valid=True)
    ui = [dict(name=_name(g), level=g["gems"][0]["level"], quality=g["gems"][0].get("quality", 0),
               role=_role(g, gems[_name(g)]), supports=[s.name for s in _support_list(gd, g)],
               unlockLevel=gems[_name(g)].unlock_level) for g in groups]
    stage.update(skill=primary.name, skillGroups=ui, supports=ui[0]["supports"], uncutTier=primary.tier,
                 unlockLabel=f"Uncut Lv {primary.tier}", spiritGems=[g["name"] for g in ui if g["role"]=="spirit"])
    evidence["reservations"] = list(stage["spiritGems"])
    if old:
        stage["pivotedFrom"] = _name(old[0]) if _name(old[0]) != primary.name else None
    return dict(stage=stage, spec=spec, evidence=evidence)
