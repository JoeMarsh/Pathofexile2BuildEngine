"""Reprice an accepted checkpoint against campaign defences and encounter clocks.

The pack score is a relative measure of coverage. Boss times are provisional
estimates using the benchmark's targetable windows, not observed kill times.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import math

from .campaign_boss_benchmark import (
    _humanize_boss_skill_id, build_act_boss_form_config, build_act_encounter_player_config,
    evaluate_encounter_hit_tolerance, get_cached_campaign_boss_pack, replay_act_encounter,
)
from .progression_skills import _legal, _name, _role, _support_list
from .rotation_optimizer import (
    evaluate_paid_boss_cycle, mana_sustainability_factor, score_pack_clear_capability,
)
from .rotation_payments import replay_rotation


def _clock(pace):
    """Scale each pool's combat time by its own effective contact fraction.

    Fixed cinematics and transitions are paid once. Never transfer excess
    damage between pools, even when two pools have the same form.
    """
    contact = 0.
    elapsed = pace["excluded_noncombat_s"] - pace["mode_seconds"].get("outro", 0)
    for pool in pace["pools"]:
        if not pool["input_dps"] or not pool["effective_s"]:
            return None, None
        seconds = pool["target_life"] / pool["input_dps"]
        contact += seconds
        elapsed += seconds * (pool["active_s"] + pool["limited_s"]) / pool["effective_s"]
    return round(contact, 1), round(elapsed, 1)


def _anchor(paid_dps, reference):
    if paid_dps is None:
        return 1.
    if not math.isfinite(paid_dps) or paid_dps < 0:
        raise ValueError("Invalid paid DPS")
    if reference <= 0 and paid_dps > 0:
        raise ValueError("Cannot transfer paid DPS from a zero-damage reference")
    return paid_dps / reference if reference > 0 else 0.


def _probe(worker, gd, spec):
    """Compute one sustained contact rate, charging each action once."""
    ev = worker.evaluate_spec(spec)
    active = spec["skills"][0]
    gem = gd.gems_by_name[_name(active)]
    if not _legal(ev) or ev.main_skill_name != gem.name or ev.stats.disabled_item_slots:
        raise ValueError(ev.error or f"Invalid campaign probe for {gem.name}")
    st = ev.stats
    paid = evaluate_paid_boss_cycle(gem, _support_list(gd, active), st, ev.group_witnesses, gd,
                                    one_button=spec.get("one_button", False))
    if paid.shatter_group_index and not (st.blood_magic or st.has_infernal_flame):
        trace = replay_rotation(worker, gd, spec, trials=16)
        if not trace:
            raise ValueError("Missing linked payment replay for campaign skill")
        # Waiting is time blocked on mana. End-of-horizon partial actions
        # still count as spent, even when the hit is not delivered in time.
        funded = 1 - trace["waiting"] / trace["seconds"]
        spent = trace["spent"] / trace["seconds"]
        demand = spent / funded if funded > 0 else None
        dps = trace["dps"]
    else:
        xbow = bool(st.skill_flags.get("crossbow") or st.reload_time or "ammunition" in gem.tags)
        _, demand = mana_sustainability_factor(st.mana_cost, st.speed, st.bolt_count, xbow, st)
        funded = paid.mana_throttle_mult
        spent = demand * funded
        dps = paid.realized_paid_dps
    return ev, paid, dict(dps=dps, fundedPct=round(100 * funded, 1),
                          manaPerSecond=round(demand, 2) if demand is not None else None,
                          spentPerSecond=round(spent, 2), manaPool=st.mana_unreserved,
                          manaRegen=round(st.mana_regen, 2))


def _pack(worker, gd, spec, stage):
    """Measure a normal pack without pre-casting a manual boss curse."""
    groups = spec["skills"]
    clear = next((g for g in groups if _role(g, gd.gems_by_name[_name(g)]) == "clear"), None)
    cfg = dict(spec["config"], enemyIsBoss="None")
    for key in ("conditionCursedEnemyRecently", "conditionEnemyCursed", "conditionEnemyArmourBroken",
                "conditionLeeching", "multiplierRage"):
        cfg.pop(key, None)
    if clear:
        cfg.pop("conditionShieldWallSlammed", None)
        groups = [clear, *(g for g in groups if _role(g, gd.gems_by_name[_name(g)]) == "spirit")]
    else:
        groups = [g for g in groups if _role(g, gd.gems_by_name[_name(g)]) != "curse"]
    test = dict(spec, config=cfg, skills=groups)
    gem = gd.gems_by_name[_name(groups[0])]
    ev, paid, rates = _probe(worker, gd, test)
    if paid.shatter_group_index:
        # Short packs can die before a delayed effect. Use the paired rate
        # without its delayed share and pass only coverage to the scorer.
        delayed = paid.shatter_delayed_dps * paid.shatter_delayed_fraction
        share = max(0., 1 - delayed / max(paid.realized_paid_dps, 1))
        dps = rates["dps"] * share
        ev = replace(ev, stats=replace(ev.stats, effective_dps=dps, mana_cost=0., mana_per_second_cost=0.))
    else:
        st = ev.stats
        impact = next((g.impact_dps for g in ev.group_witnesses if g.index == 1), 0.)
        if st.effective_dps <= 1 and impact > 0:
            st = replace(st, effective_dps=impact)
            ev = replace(ev, stats=st)
        xbow = bool(st.skill_flags.get("crossbow") or st.reload_time or "ammunition" in gem.tags)
        eta, _ = mana_sustainability_factor(st.mana_cost, st.speed, st.bolt_count, xbow, st, horizon_sec=30)
        dps = st.effective_dps * eta
    return dict(clearSkill=gem.name, clearDps=round(dps, 2),
                clearScore=round(score_pack_clear_capability(gem, ev, gd), 2))


def _safety(worker, pack, fight, spec):
    hits = evaluate_encounter_hit_tolerance(worker, pack, fight, spec)
    high = [x for x in hits["trials"] if x["roll"] in ("max", "centre_max")]
    worst = max(high, key=lambda x: (not x["survivesUnavoided"], x["overkillDamage"],
                                    x["poolFractionLost"], x["mitigatedTotal"]), default=None)
    return dict(survivesAllSampled=all(x["survivesUnavoided"] for x in high) if high else None,
                worstSkill=_humanize_boss_skill_id(worst["skill"], fight["boss"]) if worst else None,
                worstRoll=worst["roll"] if worst else None,
                worstMit=round(worst["mitigatedTotal"]) if worst else None,
                worstPoolPct=round(100 * worst["poolFractionLost"], 1) if worst else None,
                cannotBlock=bool(worst["cannotBlock"]) if worst else False,
                unknownForms=hits["unsampled_forms"])


def evaluate_checkpoint(worker, gd, spec, stage, *, act, paid_dps=None):
    """Validate an accepted campaign spec. A supplied DPS is already fully paid.

    Apply only the matched form/reference ratio to that number. The component
    replay at each defence profile also supplies funding and consumption data.
    """
    if act not in range(1, 7):
        raise ValueError("Expected a campaign act in 1..6")
    pack, meta = get_cached_campaign_boss_pack()
    if not pack or not meta:
        raise ValueError("Campaign boss benchmark data unavailable")
    fight = pack.encounter_for_act(act)
    level = int(fight["area_level"])
    work = dict(deepcopy(spec), includeGroupWitness=True, includeExports=False)
    main = work["skills"][0]
    gem = gd.gems_by_name[_name(main)]
    if stage.get("skill", gem.name) != gem.name:
        raise ValueError("Stage and spec disagree on the primary skill")
    factor = _anchor(paid_dps, _probe(worker, gd, work)[2]["dps"]) if paid_dps is not None else 1.
    cfg = {k: v for k, v in work["config"].items() if not k.startswith("quest")}
    cfg.update(build_act_encounter_player_config(act, level))
    work["config"] = cfg
    clear = _pack(worker, gd, work, stage)
    timed = next((x for x in gem.stat_sets if "perfect timing" in gem.description.lower()
                  and "perfect" in x["label"].lower() and x["index"] != main["gems"][0].get("statSet", 1)), None)
    profiles = {}
    form_specs = {}
    for name in dict.fromkeys(p["form"] for p in fight["pools"]):
        form_cfg, defence = build_act_boss_form_config(cfg, fight["form_stats"][name])
        form_specs[name] = sample = dict(work, config=form_cfg)
        _, _, data = _probe(worker, gd, sample)
        data["dps"] = round(data["dps"] * factor, 2)
        data["unknownResists"] = defence["unknown_unique_elements"]
        if timed:
            alternate = deepcopy(sample)
            alternate["skills"][0]["gems"][0]["statSet"] = timed["index"]
            data["timedDps"] = round(_probe(worker, gd, alternate)[2]["dps"] * factor, 2)
        profiles[name] = data
    rates = {name: x["dps"] for name, x in profiles.items()}
    p100, p70, p60 = [replay_act_encounter(fight, dps_by_form=rates, busy_uptime=u) for u in (1., .7, .6)]
    index = min(range(len(p70["pools"])), key=lambda i:
                p70["pools"][i]["input_dps"] / max(1., p70["pools"][i]["required_dps"]))
    binding = p70["pools"][index]
    data = profiles[binding["form"]]
    seconds, elapsed = _clock(p70)
    check = dict(provisional=True, kind="act_boss", act=act, boss=fight["boss"], areaLvl=level,
                 steamBuild=str(meta["snapshot_steam_build"]), pobRev=str(meta["pob_revision"]),
                 targetHp=p70["total_target_life"], dps=data["dps"],
                 reqDps100=p100["pools"][index]["required_dps"], reqDps70=binding["required_dps"],
                 reqDps60=p60["pools"][index]["required_dps"],
                 paceMult=round(data["dps"] / max(1., binding["required_dps"]), 2),
                 pass100=p100["all_pools_cleared_on_schedule"], pass60=p60["all_pools_cleared_on_schedule"],
                 pass70=p70["all_pools_cleared_on_schedule"],
                 **_safety(worker, pack, fight, form_specs[binding["form"]]))
    result = dict(provisional=True, act=act, boss=check["boss"], targetHp=check["targetHp"],
                  bossDps=data["dps"], contactSeconds=seconds, bossSeconds=elapsed,
                  pass70=check["pass70"], reqDps70=check["reqDps70"], bossCheck=check,
                  forms=profiles, **clear)
    for k in ("manaPerSecond", "spentPerSecond", "fundedPct", "manaPool", "manaRegen"):
        result[k] = data[k]
    if timed:
        ideal = replay_act_encounter(fight, dps_by_form={k: x["timedDps"] for k, x in profiles.items()},
                                     busy_uptime=.7)
        result.update(timedDps=data["timedDps"], timedBossSeconds=_clock(ideal)[1],
                      timedPass70=ideal["all_pools_cleared_on_schedule"])
    return result
