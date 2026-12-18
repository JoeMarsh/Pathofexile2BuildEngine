"""Re-evaluate paid melee alternatives on the imported character's active weapons."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace

from poe2_engine.config import HONEST_BOSS_CONFIG
from poe2_engine.melee_discovery import armour_opener, witnessed_stance
from poe2_engine.melee_cadence import paid_blood_loss, sustained_attack
from poe2_engine.optimizer import _default_stat_set_for_gem, resolve_stat_set_conditions_from_groups
from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle, melee_setup_costs
from poe2_engine.verifier import witness_earned_config


def _active_groups(root, boss):
    """Keep the original XML intact and normalize only the rotation's group numbers."""
    groups = root.find("Skills/SkillSet")
    index = int(root.find("Build").get("mainSocketGroup"))
    active = []
    for w in boss.group_witnesses:
        if not 1 <= w.index <= len(groups):
            continue
        group = groups[w.index - 1]
        if group.get(f"set{boss.active_weapon_set}") == "false" or group.get("enabled") == "false":
            continue
        if not len(group) or group[0].get("enabled") == "false" or group[0].get("nameSpec") != w.gem_name:
            continue
        active.append(replace(w, index=1 if w.index == index else w.index + 1))
    return active


def melee_import(worker, gd, root, main, gem, boss, evaluate):
    """Choose the stronger paid rotation, without borrowing passives, gear or off-set skills."""
    from audit_hc_imports import select_part

    supports = [g for entry in main[1:] if entry.get("enabled") != "false"
                and (g := gd.support_gems_by_name.get(entry.get("nameSpec")))]
    active = _active_groups(root, boss)
    if not any(w.index == 1 for w in active):
        raise ValueError(f"No active witness for {gem.name}")
    spirits = [g for w in active if w.is_reservation and (g := gd.gems_by_name.get(w.gem_name))]
    fracture = armour_opener(gem, active)
    setup, uses = fracture or (witnessed_stance(gd, gem, active), 1)

    # Extra damaging sockets are alternative attacks. Only charge actions used by the rotation.
    core = [w for w in active if w.index == 1 or w.is_reservation or w.is_curse or w.is_mark
            or gd.gem_has_skill_type(gd.gems_by_name.get(w.gem_name), "Warcry")]
    results = []
    for opener in ([None, setup] if setup else [None]):
        rotation = core + ([opener] if opener else [])
        groups = [dict(gems=[dict(name=n) for n in w.gems]) for w in rotation if w.index != 1]
        cfg, _ = witness_earned_config(
            HONEST_BOSS_CONFIG, gem, spirits, groups, boss.stats, rotation, supports=supports, game_data=gd,
        )
        part = _default_stat_set_for_gem(gem, **resolve_stat_set_conditions_from_groups(
            cfg, groups, game_data=gd,
        )) or 1
        doc = deepcopy(root)
        main_idx = int(doc.find("Build").get("mainSocketGroup")) - 1
        select_part(doc.find("Skills/SkillSet")[main_idx][0], part)
        updated, _ = evaluate(worker, doc, cfg)
        adjusted, cadence = xml_attack(worker, doc, gem, supports, updated, cfg, evaluate)
        updated = replace(updated, stats=adjusted)
        current = {w.index: w for w in _active_groups(doc, updated)}
        if not opener:
            stats, consumer = paid_blood_loss(updated.stats, current.values(), updated.active_weapon_set)
            updated = replace(updated, stats=stats)
            cadence = ", ".join(filter(None, (cadence, consumer)))
        actual = [current[w.index] for w in rotation if w.index in current]
        paid = evaluate_paid_boss_cycle(gem, supports, updated.stats, actual, game_data=gd)
        # Map simulation accounts for mana/life starvation itself. Only apply the
        # time budget here and amortize the setup costs over actual main uses.
        mult = 1.0 - paid.utility_overhead_frac
        label = "no opener"
        if opener:
            witness = current.get(opener.index)
            if not witness or witness.speed <= 0:
                continue
            uptime, stats = melee_setup_costs(updated.stats, gem, witness, uses, fully_broken=bool(fracture))
            updated = replace(updated, stats=stats)
            mult *= uptime
            label = f"{uses}x {witness.gem_name}"
        note = f"{label}, part {part}, {paid.realized_paid_dps:.0f} sustained DPS"
        if cadence:
            note += ", " + cadence
        results.append((paid.realized_paid_dps, updated, mult, note))
    _, best, mult, note = max(results, key=lambda x: x[0])
    return best, mult, note + "".join(f" vs {r[3]}" for r in results if r[1] is not best)


def xml_attack(worker, doc, gem, supports, ev, cfg, evaluate, pack=False):
    from audit_hc_imports import select_part

    def probe(part, config):
        alt = deepcopy(doc)
        if part:
            idx = int(alt.find("Build").get("mainSocketGroup")) - 1
            select_part(alt.find("Skills/SkillSet")[idx][0], part)
        result, _ = evaluate(worker, alt, {**cfg, **config})
        if (result.main_skill_name == gem.name and result.active_weapon_set == ev.active_weapon_set
                and result.stats.spirit_unreserved >= 0):
            return result.stats
        return None

    return sustained_attack(ev.stats, gem, supports, probe, pack=pack)
