"""Explore small campaign support sets on an already legal paired rotation."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict

from .campaign_boss_benchmark import _support_slots_for_char_level
from .loadout_search import UNMODELED
from .progression_skills import _fits, _legal, _name, _support_list
from .rage_pricing import snapshot_stacks
from .rotation_optimizer import evaluate_paid_boss_cycle
from .rotation_payments import replay_rotation, simulate_payments


def _options(gd, active, inherited, level):
    """Include recovery and resource generation even when tooltip DPS is low."""
    pool = gd.get_compatible_supports(active, max_level=level, limit=14, allow_lineage=False)
    sustain = [s for s in gd.support_gems if any(t in s.description.lower() for t in
               ("grant rage on hit", "leech mana", "less mana cost"))]
    seen = set()
    for sup in [*inherited, *pool, *sustain]:
        if (sup.name in seen or sup.is_lineage or "conditional" in sup.tags
                or UNMODELED.search(sup.description) or not _fits(gd, active, sup, [], level)):
            continue
        seen.add(sup.name)
        yield sup


def _proposals(gd, group, options, level, slots):
    """Change one link, add one if available, or remove a costly link."""
    active = gd.gems_by_name[_name(group)]
    current = _support_list(gd, group)
    for i in range(len(current) + int(len(current) < slots)):
        kept = current[:i] + current[i+1:]
        if i < len(current):
            trial = deepcopy(group)
            del trial["gems"][i+1]
            yield trial
        for sup in options:
            if i < len(current) and sup == current[i]:
                continue
            if not _fits(gd, active, sup, kept, level):
                continue
            trial = deepcopy(group)
            trial["gems"][i+1:i+2] = [dict(name=sup.name, id=sup.id, level=1, quality=0)]
            yield trial


def _screen(worker, gd, spec, partner):
    """Rank cheap probes by resource-backed contacts. Finalists get exact replays."""
    config = dict(spec["config"], multiplierRage=0)
    groups = spec["skills"]
    gem = gd.gems_by_name[_name(groups[0])]
    supports = _support_list(gd, groups[0])

    def probe():
        return worker.evaluate_skills_fast(groups, config=config, include_group_witness=True)

    ev = probe()
    if not _legal(ev) or ev.stats.disabled_item_slots or ev.main_skill_name != gem.name:
        return 0.
    stacks = snapshot_stacks(gem, ev.stats, ev.group_witnesses, gd, supports=supports,
                             weapon_set=ev.active_weapon_set)
    if stacks:
        config["multiplierRage"] = stacks
        ev = probe()
        if not _legal(ev):
            return 0.
    paid = evaluate_paid_boss_cycle(gem, supports, ev.stats, ev.group_witnesses, gd)
    if not paid.shatter_group_index or paid.shatter_cycle_seconds <= 0:
        return 0.
    by_id = {w.index: w for w in ev.group_witnesses}
    if 1 not in by_id or by_id[paid.shatter_group_index].gem_name != partner:
        return 0.
    curses = [w for w in by_id.values() if w.is_curse and not w.is_reservation]
    if len(curses) > 1:
        return 0.
    try:
        trace = simulate_payments(ev.stats, by_id[1], by_id[paid.shatter_group_index],
                                  paid.utility_overhead_frac, curse=next(iter(curses), None))
    except ValueError:
        return 0.
    duty = (1 - paid.utility_overhead_frac) * paid.mana_throttle_mult
    if trace["blocked"] or duty <= 0:
        return 0.
    # Undo the average mana throttle before applying the measured event rate.
    return paid.realized_paid_dps * paid.shatter_cycle_seconds / duty * len(trace["events"]) / 60


def optimize_early_links(worker, gd, row, *, previous=None, trials=16):
    """Keep the original gear, tree and actions. Challenge up to three supports.

    Search in both groups, then replay the best individual and joint changes.
    Prefer existing links when a change is within one percent of the best
    paid DPS. Only replace gems, never grant new sockets past the level cap.
    """
    result = deepcopy(row)
    spec = result["spec"]
    level = int(spec["level"])
    slots = _support_slots_for_char_level(level)
    if slots > 3 or spec.get("one_button") or not row.get("rotation"):
        return result
    if trials < 1:
        raise ValueError("At least one payment replay is required")
    partner = row["rotation"]["partner"]
    index = next((i for i, g in enumerate(spec["skills"]) if i and _name(g) == partner), None)
    if not index:
        raise ValueError("Missing partner in the campaign checkpoint")
    positions = (0, index)
    if any(len(spec["skills"][i]["gems"]) > slots + 1 for i in positions):
        raise ValueError("Too many supports for the campaign checkpoint")
    prior = {_name(g): _support_list(gd, g) for g in (previous or {}).get("spec", {}).get("skills", [])}
    options = {}
    for i in positions:
        active = _name(spec["skills"][i])
        options[i] = list(_options(gd, gd.find_gem(active), prior.get(active, []), level))
    tested, screened = {}, {}

    def labels(sample):
        return [[x["name"] for x in sample["skills"][i]["gems"][1:]] for i in positions]

    def key(sample):
        return tuple(tuple(sorted(links)) for links in labels(sample))

    def validate(sample):
        ev = worker.evaluate_spec(dict(sample, includeExports=False, includeGroupWitness=True))
        if not _legal(ev) or ev.stats.disabled_item_slots or ev.main_skill_name != _name(sample["skills"][0]):
            return None
        try:
            trace = replay_rotation(worker, gd, sample, trials=trials)
        except ValueError:
            return None
        if not trace or trace["partner"] != partner:
            return None
        tested[key(sample)] = (sample, trace)
        return trace

    before = validate(spec)
    if not before:
        raise ValueError("No verifiable payment baseline for campaign links")
    current = spec
    for _ in range(slots):
        best = {}
        trials_to_run = []
        for i in positions:
            ranked = []
            for change in _proposals(gd, current["skills"][i], options[i], level, slots):
                sample = dict(current, skills=list(current["skills"]))
                sample["skills"][i] = change
                k = key(sample)
                if k in tested:
                    continue
                if k not in screened:
                    screened[k] = _screen(worker, gd, sample, partner)
                if screened[k] > 0:
                    ranked.append((screened[k], sample))
            ranked.sort(key=lambda x: -x[0])
            if ranked:
                best[i] = ranked[0][1]["skills"][i]
                trials_to_run.extend(s for _, s in ranked[:2])
        if len(best) == 2:
            combo = dict(current, skills=list(current["skills"]))
            for i, group in best.items():
                combo["skills"][i] = group
            trials_to_run.append(combo)
        for sample in trials_to_run:
            if key(sample) not in tested:
                validate(sample)
        winner, trace = max(tested.values(), key=lambda pair: pair[1]["dps"])
        if trace["dps"] <= tested[key(current)][1]["dps"] * 1.01:
            break
        current = winner

    def cost(pair):
        sample, trace = pair
        changes = 0
        for i, names, original in zip(positions, key(sample), key(spec)):
            active = _name(sample["skills"][i])
            old = {s.name for s in prior.get(active, [])} or set(original)
            changes += len(set(names) - old)
        return changes, -trace["dps"]

    peak = max(t["dps"] for _, t in tested.values())
    winner, trace = min((pair for pair in tested.values() if pair[1]["dps"] >= peak * .99), key=cost)
    winner["config"]["multiplierRage"] = int(trace["mean_rage"])
    ev = worker.evaluate_spec(dict(winner, includeExports=True, includeGroupWitness=True))
    if not _legal(ev) or ev.stats.disabled_item_slots:
        raise ValueError("Invalid selected campaign links")
    result.update(spec=winner, rotation=trace, stats=asdict(ev.stats))
    if ev.pob_xml:
        from .pob_xml import encode_pob_code
        code = encode_pob_code(ev.pob_xml)
        result.update(verifiedCode=code)
        result["stage"]["pobCode"] = code
    result["stage"]["supports"] = labels(winner)[0]
    for i, names in zip(positions, labels(winner)):
        for g in result["stage"].get("skillGroups", []):
            if g["name"] == _name(winner["skills"][i]):
                g["supports"] = names
    result.setdefault("selection", {}).update(bossDps=round(trace["dps"], 2))
    result["linkSearch"] = dict(screened=len(screened), originalDps=before["dps"],
                                chosenDps=trace["dps"], selected=labels(winner),
                                tests=[dict(links=labels(s), dps=t["dps"], cycles=t["cycles"],
                                            waiting=t["waiting"]) for s,t in tested.values()])
    return result
