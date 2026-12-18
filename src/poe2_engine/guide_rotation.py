"""Shortlist compatible solo slam partners before pricing complete timelines."""
from __future__ import annotations

from copy import deepcopy

from .progression_skills import _weapon_types, _skill_group, _available, _fits, _legal, _conditional_clear
from .rotation_optimizer import evaluate_paid_boss_cycle
from .rotation_payments import replay_rotation


def compare_detonators(worker, gd, spec, *, limit=2, trials=16):
    primary = gd.find_gem(spec["skills"][0]["gems"][0]["name"])
    links = [gd.find_gem(x["name"]) for x in spec["skills"][0]["gems"][1:]]
    initial = replay_rotation(worker, gd, spec, trials=trials)
    if not initial:
        return spec, None, []
    base = deepcopy(spec)
    level = spec["level"]
    weapons = _weapon_types(gd, spec)
    index = next(i for i, g in enumerate(base["skills"]) if g["gems"][0]["name"] == initial["partner"])
    old = base["skills"][index]
    names = {g["gems"][0]["name"] for g in base["skills"]}
    # A triggered utility action, a movement skill, or an attack needing
    # another prerequisite is not interchangeable with an ordinary slam.
    challengers = [g for g in gd.active_gems if g.name not in names and "slam" in g.tags
                   and "attack" in g.tags and weapons.intersection(g.weapon_types)
                   and _available(gd, g, weapons, level) and not _conditional_clear(g)
                   and not set(g.tags) & {"channel", "conditional", "payoff", "meta", "trigger", "sustained",
                                          "totem", "travel", "minion", "persistent"}]
    shortlist = []
    worker.evaluate_spec(dict(spec, includeExports=False))
    for gem in challengers:
        compatible = []
        for g in old["gems"][1:]:
            support = gd.find_gem(g["name"])
            if _fits(gd, gem, support, compatible, level):
                compatible.append(support)
        if not compatible:
            continue
        grp = _skill_group(gem, level, f"Combo ({gem.name} [wall_shatter])", compatible)
        grp["gems"][0]["quality"] = old["gems"][0].get("quality", 0)
        for key in ("set1", "set2", "includeInFullDPS"):
            if key in old:
                grp[key] = old[key]
        groups = list(base["skills"])
        groups[index] = grp
        ev = worker.evaluate_skills_fast(groups, config=base["config"], include_group_witness=True)
        if not _legal(ev) or ev.main_skill_name != primary.name:
            continue
        paid = evaluate_paid_boss_cycle(primary, links, ev.stats, ev.group_witnesses, gd)
        witness = next((w for w in ev.group_witnesses if w.index == paid.shatter_group_index), None)
        if (witness and witness.gem_name == gem.name and witness.cooldown <= 0
                and witness.speed > 0 and not witness.life_cost
                and (witness.mana_cost > 0 or not witness.mana_per_second_cost)):
            shortlist.append((paid.realized_paid_dps, gem.name, groups))
    best, payment = base, initial
    tests = [dict(label=initial["partner"], **initial)]
    for _, name, groups in sorted(shortlist, key=lambda x: (-x[0], x[1]))[:limit]:
        candidate = dict(base, skills=groups)
        try:
            result = replay_rotation(worker, gd, candidate, trials=trials)
        except ValueError as exc:
            tests.append(dict(label=name, rejected=str(exc)))
            continue
        if not result or result["partner"] != name:
            continue
        tests.append(dict(label=name, **result))
        if result["dps"] > 1.05 * payment["dps"]:
            best, payment = candidate, result
    return best, payment, tests
