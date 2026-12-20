"""Offline hypothesis analysis only. Inputs come from paired combat replays and Preview."""
from dataclasses import replace
from statistics import fmean

from .combat_mechanics import seed_cycle_seconds
from .mechanic_primitives import load_verified_interactions
from .score_sensitivity import ResearchScores, score_counterfactual

BOMB = "living_bomb_fire_pickup"
SIPHON = "siphon_fire_pickup"
MANA = "mana_remnants_boss_collection"
BREACH = "breach_flame_uptime"
EYE = "eye_winter_exposure"
BITE = "ice_bite_linked_freeze_buff"
AVATAR = "unbound_cross_ailments"
MODELLED = (BOMB, SIPHON, MANA, BREACH, EYE, BITE, AVATAR)


def scenario(ev, probes, mechanics, runs, enabled, favorable):
    """Estimate sustained output on the same target as the base Preview calculation.

    Use natural activation frequencies, then stress individual unresolved gates.
    No estimate is written to BuildStats on the reference evaluation.
    """
    s = ev.stats
    high = enabled if favorable is True else favorable or frozenset()
    if not enabled:
        return ev, {}
    groups = {g.gem_name: g for g in ev.group_witnesses}
    casts = max(1, sum(r["casts"] for r in runs))
    elapsed = sum(r["time"] for r in runs)
    rate = s.speed
    actions = mechanics["actions"]
    params = mechanics["params"]
    mana = setup = bonus = recovery = 0.
    notes = {}
    bomb = groups.get("Living Bomb")
    if BOMB in enabled and bomb and bomb.mana_cost <= s.mana and bomb.action_rate > 0:
        # The favourable case waits for impact and immediately replants.
        rule = params["Living Bomb"]
        period = seed_cycle_seconds(hit=s.average_damage, threshold=actions["bomb"]["threshold"],
                                    threshold_pct=rule["threshold"], duration=bomb.duration,
                                    delay=params["Comet"]["delay"]/1000, rate=rate,
                                    action_rate=bomb.action_rate, cooldown=bomb.cooldown)
        paid = sum(r["planted"] for r in runs) / casts
        supply = min(1., paid, sum(r["infused"] for r in runs) / casts)
        if BOMB in high and period:
            from math import ceil
            hits = ceil(actions["bomb"]["threshold"] * rule["threshold"] / (100*s.average_damage))
            # Forecast next-cast availability with no double counting of the detonating hit.
            if 1/hits > supply:
                paid = supply = 1/hits
                setup += max(0., period*rate/hits - 1 - paid*rate/bomb.action_rate)
        setup += paid*rate/bomb.action_rate
        mana += paid*bomb.mana_cost
        bonus += supply*(probes["fire"]-s.effective_dps)
        notes.update(bomb_uses=paid, infused=supply, seed_seconds=period)
    siphon = groups.get("Siphon Elements")
    if SIPHON in enabled and siphon:
        assert not bomb, "Separate source attribution required when both generators are present"
        p = min(1., max(0., s.ignite_chance/100))*siphon.siphon_fire/100
        supply = p if SIPHON in high else min(p, sum(r["infused"] for r in runs)/casts)
        bonus += supply*(probes["fire"]-s.effective_dps)
        notes["siphon"] = supply
    if MANA in enabled and s.mana_remnants:
        orb = s.mana_remnants
        # No kill credit in the single-target projection. Never exceed the crit or timer limit.
        can_afflict = any(p>0 and duration>0 for p,duration in orb["ailments"])
        if can_afflict and orb["period"] > 0:
            cap = orb["mana"]*min(1000/orb["period"], rate*s.crit_chance/100)
            recovery = cap if MANA in high else min(cap, sum(r["manaGain"] for r in runs)/elapsed)
        notes["mana_per_second"] = recovery
    if BREACH in enabled and "purple1" in probes:
        uptime = fmean(r["purple"] for r in runs)
        bonus += (probes["purple10"]-s.effective_dps if BREACH in high
                  else uptime*(probes["purple1"]-s.effective_dps))
        notes["purple_stacks"] = 10 if BREACH in high else uptime
    if EYE in enabled and "exposure" in probes and actions["eye"]["freeze"] > 0:
        eye = groups["Eye of Winter"]
        uptime = fmean(r["exposure"] for r in runs)
        if EYE in high and eye.mana_cost <= s.mana and eye.action_rate > 0:
            # Conditional ceiling only: assume priming succeeds before every paid refresh.
            uptime = min(1., 8/max(8., eye.cooldown))
        if uptime and eye.action_rate:
            uses = max(1/(8*rate), sum(r["eye"] for r in runs)/casts)
            setup += uses*rate/eye.action_rate
            mana += uses*eye.mana_cost
            bonus += uptime*(probes["exposure"]-s.effective_dps)
        notes["exposure"] = uptime
    if BITE in enabled and "bite" in probes and notes.get("bomb_uses") and actions["bomb"]["freeze"] > 0:
        uptime = (min(1., 9*notes["bomb_uses"]*rate/(1+setup)) if BITE in high
                  else fmean(r["bite"] for r in runs))
        bonus += uptime*(probes["bite"]-s.effective_dps)
        notes["bite"] = uptime
    if AVATAR in enabled and "avatar" in probes:
        # No forced fury, even at the high end. Use only naturally witnessed activation.
        uptime = (max if AVATAR in high else fmean)(r["avatar"] for r in runs)
        bonus += uptime*(probes["avatar"]-s.effective_dps)
        notes["avatar"] = uptime
    if not (setup or mana or bonus or recovery):
        return ev, notes
    # Convert setup time to a sustained damage and spending budget. Keep casting
    # speed for hit frequency, without applying another combo duty penalty.
    damage = (s.effective_dps + bonus)/(1+setup)
    changed = replace(s, effective_dps=damage, mana_regen=s.mana_regen+recovery,
                      mana_cost=(s.mana_cost+mana)/(1+setup),
                      mana_per_second_cost=(s.mana_per_second_cost+mana*rate)/(1+setup)
                      if s.mana_per_second_cost else 0)
    return replace(ev, stats=changed), notes


def evaluate_scenarios(ev, gem, probes, mechanics, trials, *, seeds, geometry=None):
    registry = load_verified_interactions()
    ids = {key for key in MODELLED if key in trials}
    if any(not registry.get(key) or registry.get(key).tier != 2 for key in ids):
        raise ValueError("Refresh audit scope after a tier change")
    runs = [r for r in trials["estimated"] if r["mode"] != "pack"]
    cache = {}

    def run(enabled, high):
        evaluation, notes = scenario(ev, probes, mechanics, runs, enabled, high)
        s = evaluation.stats
        key = s.effective_dps, s.mana_cost, s.mana_per_second_cost, s.mana_regen
        if key not in cache:
            cache[key] = score_counterfactual(evaluation, gem, seeds=seeds, geometry=geometry)
        return dict(cache[key], assumptions=notes, dps=s.effective_dps)

    from itertools import combinations
    # Never force a costly setup when computing the envelope. Search every
    # subset and mix of measured and favourable states, selecting by mean score across the same seeds.
    ids_ordered = sorted(ids)
    policies = {}
    for size in range(len(ids)+1):
        for subset in combinations(ids_ordered, size):
            policy = frozenset(subset)
            for n in range(len(subset)+1):
                for favorable in combinations(subset, n):
                    high = frozenset(favorable)
                    policies[policy, high] = dict(run(policy, high), enabled=list(subset), high=list(favorable))
    def best(allowed):
        return max((row for (subset, _), row in policies.items() if subset <= allowed),
                   key=lambda row: row["score"])

    baseline = policies[frozenset(), frozenset()]
    estimated = policies[frozenset(ids), frozenset()]
    potential = best(ids)
    scores = ResearchScores(baseline["score"], estimated["score"], potential["score"])
    effects = {}
    for rule in sorted(ids):
        subset = frozenset(ids-{rule})
        effects[rule] = {"estimated": policies[subset, frozenset()], "potential": best(subset)}
    return dict(verified=baseline, estimated=estimated, potential=potential,
                selection=scores.selection_score, without=effects, evaluations=len(cache))
