"""Compare Mark and Herald sockets after the tree, weapon sets and equipment are fixed."""

from __future__ import annotations

import copy
import math
from dataclasses import replace
from functools import lru_cache
from itertools import product
from typing import Any

from poe2_engine.boss_states import shocked_ground_share
from poe2_engine.config import HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import GameData, GemInfo
from poe2_engine.pob_runtime import EvaluationResult, PoBWorker
from poe2_engine.rage_actions import rage_schedule
from poe2_engine.rage_pricing import RageCurve, has_rage
from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle, release_period
from poe2_engine.verifier import (
    boss_witnesses, has_sustained_shock, restore_earned_mark_buffs,
    suspend_mark_buffs, witness_earned_config,
)

SNIPER = "Sniper's Mark"
MARKS = (SNIPER, "Freezing Mark", "Voltaic Mark")
ICE, THUNDER = "Herald of Ice", "Herald of Thunder"
SOCKET_NAMES = {*MARKS, "Bloodhound's Mark", ICE, THUNDER}


def saved_sockets(skills):
    return [copy.deepcopy(group) for group in skills[1:] if group.get("gems")
            and group["gems"][0]["name"] in SOCKET_NAMES]


def restore_sockets(spec, sockets, one_button):
    """Restore a trained choice, including the deliberate absence of a manual Mark."""
    if sockets is None:
        return
    skills = spec["skills"]
    others = [g for g in skills[1:] if not g.get("gems") or g["gems"][0]["name"] not in SOCKET_NAMES]
    chosen = [g for g in sockets if not one_button or g["gems"][0]["name"] in (ICE, THUNDER)]
    cap = 9 + sum("unset ring" in i.get("raw", "").lower() for i in spec.get("items", []))
    if 1 + len(others) + len(chosen) <= max(cap, len(skills)):
        spec["skills"] = [skills[0], *others, *copy.deepcopy(chosen)]


def sync_stage_loadout(stage: dict[str, Any], groups: list[dict[str, Any]]) -> None:
    """Keep the guide's Mark/Herald links in sync with this checkpoint's actual PoB."""
    old = stage.get("skillGroups", [])
    updated = [g for g in old if g.get("name") not in SOCKET_NAMES]
    spirit = [name for name in stage.get("spiritGems", []) if name not in (ICE, THUNDER)]
    for group in groups[1:]:
        gems = group.get("gems", [])
        if not gems or gems[0]["n"] not in SOCKET_NAMES:
            continue
        head = gems[0]
        updated.append(dict(name=head["n"], supports=[s["n"] for s in gems[1:]],
                            level=head["l"], quality=head["q"], role=group["role"]))
        if head["n"] in (ICE, THUNDER):
            spirit.append(head["n"])
    stage.update(skillGroups=updated, spiritGems=spirit)


@lru_cache(maxsize=2048)
def sniper_states(crit: float, hits_per_second: float, eternal: bool) -> dict[tuple[bool, bool], float]:
    """Expected fractions of hits with (Mark, ground), sampled over 128 six-second casts.

    Apply the Mark before attacking. A crit consumes a use and creates ground *after*
    the hit. Renewal of the Mark does not renew ground. Eternal Mark adds one use.
    """
    period = 6 * hits_per_second
    if period <= 0 or crit <= 0:
        return {(False, False): 1.0}
    p = min(1.0, crit / 100)
    remaining = 1 + int(eternal)
    duration = math.ceil(period) - 1
    dist = {(remaining, 0): 1.0}
    weights = {}
    last_cast = -1
    count = max(1, math.ceil(period * 128))
    for i in range(count):
        cast = int(i / period)
        nxt = {}
        for (uses, ground), weight in dist.items():
            if cast != last_cast:
                uses = remaining
            state = (uses > 0, ground > 0)
            weights[state] = weights.get(state, 0.0) + weight / count
            miss = (uses, max(0, ground - 1))
            nxt[miss] = nxt.get(miss, 0.0) + weight * (1 - p if uses else 1)
            if uses:
                hit = (uses - 1, duration)
                nxt[hit] = nxt.get(hit, 0.0) + weight * p
        last_cast, dist = cast, nxt
    return weights


def _names(group):
    return [g["name"] for g in group.get("gems", []) if g.get("enabled", True)]


def _find_sniper_mark_gem(skills):
    """Locate (group, gem_dict) for Sniper's Mark in any enabled socket (standalone, Called Shots, Hand of Chayula)."""
    for g in skills:
        if not g.get("enabled", True):
            continue
        for gem_d in g.get("gems", ()):
            if gem_d.get("enabled", True) and gem_d.get("name") == SNIPER:
                return g, gem_d
    return None, None


def _options(gd, gem, spec, ev, one_button):
    """Use only regular sockets. Never displace a skill or edit a trigger container."""
    skills = spec["skills"]
    st = ev.stats
    if not skills or not skills[0].get("gems") or skills[0]["gems"][0]["name"] != gem.name:
        return
    if (st.average_damage <= 0 or st.speed <= 0 or set(gem.tags) & {"trap", "totem", "minion", "meta", "herald"}
            or any(st.skill_flags.get(k) for k in ("trap", "totem", "mine", "minion"))):
        return
    attack = st.skill_flags.get("attack") and st.hit_chance > 0 and gd.gem_has_skill_type(gem, "Hit")
    # Disabled and nested sockets still reserve their slot. Do not silently
    # duplicate an intentionally disabled skill or rearrange a trigger group.
    mark_slots = [i for i, g in enumerate(skills) if any(
        socket["name"].endswith(" Mark") for socket in g.get("gems", [])
    )]
    herald_slots = [i for i, g in enumerate(skills) if g.get("gems") and g["gems"][0]["name"] in (ICE, THUNDER)]
    cap = 9 + sum("unset ring" in i.get("raw", "").lower() for i in spec.get("items", []))
    room = len(skills) < cap

    def editable(index):
        group = skills[index]
        # The weapon split deliberately binds manual debuffs to the swap set.
        # They are cast there and stay on the enemy when returning to set 1.
        swap_mark = (group.get("set2") and group.get("label", "").startswith("Mark ("))
        return (index > 0 and group.get("enabled", True) and group["gems"][0].get("enabled", True)
                and (group.get("set1", True) or swap_mark) and not group.get("includeInFullDPS")
                and not group.get("label", "").lower().startswith(("clear", "set-2 clear", "combo (")))

    mi = mark_slots[0] if len(mark_slots) == 1 else None
    hi = herald_slots[0] if len(herald_slots) == 1 else None
    change_mark = not one_button and (
        (mi is not None and editable(mi) and _names(skills[mi])[0] in (*MARKS, "Bloodhound's Mark"))
        or (not mark_slots and room and (attack or st.skill_flags.get("spell")))
    )
    change_herald = attack and not any("brutality" in n.lower() for n in _names(skills[0])) and (
        (hi is not None and editable(hi)) or (not herald_slots and room and st.spirit_unreserved >= 30)
    )
    if not change_mark and not change_herald:
        return
    old_m = _names(skills[mi])[0] if change_mark and mi is not None else ""
    old_h = _names(skills[hi])[0] if change_herald and hi is not None else ""
    marks = list(dict.fromkeys([old_m, *MARKS, ""])) if change_mark else [""]
    heralds = list(dict.fromkeys([old_h, ICE, THUNDER])) if change_herald else [""]
    for mark, herald in product(marks, heralds):
        trial = copy.deepcopy(skills)
        for idx, name, is_mark in ((hi, herald, False), (mi, mark, True)):
            if not name:
                continue
            obj = gd.gems_by_name.get(name)
            if not obj:
                break
            if idx is None:
                main = skills[0]["gems"][0]
                group = {"enabled": True, "includeInFullDPS": False, "gems": [
                    {"level": min(20, main.get("level", 20)), "quality": main.get("quality", 0)}
                ]}
                if is_mark:
                    from .optimizer import can_break_armour

                    main_gem_obj = gd.gems_by_name.get(str(main.get("name", "")))
                    mk_candidates = (
                        ("Mark for Death II", "Eternal Mark", "Charged Mark")
                        if can_break_armour(main_gem_obj, utility_groups=skills)
                        else ("Eternal Mark", "Charged Mark")
                    )
                    for sn in mk_candidates:
                        sup = gd.gems_by_name.get(sn)
                        if sup and gd.can_support_gem(obj, sup):
                            group["gems"].append({"name": sn, "id": sup.id, "level": 1, "quality": 0})
                trial.append(group)
            else:
                group = trial[idx]
            head = group["gems"][0]
            head.update(name=name, id=obj.id)
            head.pop("enableGlobal1", None)
            group["label"] = f"Mark ({name})" if is_mark else name
            if not all(n in gd.gems_by_name and gd.can_support_gem(obj, gd.gems_by_name[n]) for n in _names(group)[1:]):
                break
        else:
            if change_mark and mi is not None and not mark:
                # Do not strand an entire passive allocation without its only swap skill.
                if skills[mi].get("set1") is False and not any(
                    i != mi and g.get("set1") is False and g.get("set2") for i, g in enumerate(skills)
                ):
                    continue
                trial.pop(mi)
            if len(trial) <= max(cap, len(skills)):
                yield mark, herald, trial, (mark == old_m and herald == old_h)


def _legal(ev, mark, herald):
    if not ev.ok:
        return False
    st = ev.stats
    return (
        st.spirit_unreserved >= -1e-4 and not st.disabled_item_slots
        and st.str_val >= st.req_str and st.dex_val >= st.req_dex and st.int_val >= st.req_int
        and (not mark or any((w.is_mark and w.gem_name == mark) or (w.is_meta and mark in (w.gems or ())) for w in ev.group_witnesses))
        and (not herald or any(w.is_herald and w.gem_name == herald for w in ev.group_witnesses))
    )


def _mapping_trigger(ev, herald, mark, one_button):
    """A tie-break only. Neither explosions nor bolts are sustained damage."""
    if not herald or not ev.ok or not ev.stats.skill_flags.get("attack") or ev.stats.hit_chance <= 0:
        return False
    hits = [w for w in boss_witnesses(ev.group_witnesses, one_button)
            if w.average_damage > 0 and not w.is_minion and not w.is_meta]
    if not hits:
        return False
    if herald == ICE:
        return any(w.freeze_buildup_avg >= 100 for w in hits)
    if any(w.shock_chance > 0 for w in hits):
        return True
    if one_button or not mark or not any(
        w.gem_name == mark and w.is_mark and "Charged Mark" in w.gems for w in ev.group_witnesses
    ):
        return False
    return ((mark == SNIPER and ev.stats.crit_chance > 0)
            or (mark == "Freezing Mark" and any(w.freeze_buildup_avg >= 100 for w in hits))
            or (mark == "Voltaic Mark" and any(w.electrocute_buildup_avg >= 100 for w in hits)))


def measure_socket_setup(worker, gd, candidate, gem, supports, one_button, expected_name,
                         mark="", herald="", require_activation=False, offense_profile="", *, mapping=False):
    """Evaluate a single target from neutral witnesses, including intermittent Mark states."""
    from poe2_engine.trainer import sync_main_skill_stat_set

    skills = candidate["skills"]
    environment = candidate["config"]
    environment.pop("multiplierRage", None)

    def probe(skills, cfg):
        return worker.evaluate_skills_fast(skills, config=cfg, include_group_witness=True)

    def contact_cycle(cycle, st):
        # The route sim pays mana during combat and recovers during travel.
        if mapping and not st.has_infernal_flame:
            return replace(cycle, mana_throttle_mult=1)
        return cycle

    def price(result, state_cfg):
        # Fast trials are overlays on the currently loaded XML. Vary only the
        # resource in this exact Mark / ground state, preserving tree and gear.
        if not result.ok or result.main_skill_name != expected_name:
            return math.nan, 0
        if not mapping and not one_button and getattr(result.stats, "wall_limit", 0):
            from .rotation_payments import replay_rotation
            try:
                replay = replay_rotation(worker, gd, dict(candidate, config=state_cfg),
                                         trials=8, loaded=True)
            except ValueError:
                return math.nan, 0
            if replay:
                return replay["dps"], math.floor(replay["mean_rage"] + 1e-8)
        if not has_rage(result.stats, result.group_witnesses):
            cycle = evaluate_paid_boss_cycle(gem, supports, result.stats, result.group_witnesses,
                                             game_data=gd, one_button=one_button)
            return cycle.realized_paid_dps, 0
        curve = RageCurve(gd, gem, supports, result,
                          lambda n: probe(skills, dict(state_cfg, multiplierRage=n)),
                          one_button=one_button)
        if mapping:
            # Retain both actions of a paid combination in short pack contacts.
            cycle = contact_cycle(curve.paid, result.stats)
            curve.schedule = rage_schedule(gem, result.stats, result.group_witnesses, gd, paid=cycle,
                                           one_button=one_button, weapon_set=result.active_weapon_set,
                                           channel_seconds=1)
        try:
            priced = curve.price(**({"active_window": 1, "gap": 1} if mapping else {}))
        except ValueError:
            # A stack probe failed or changed the paid rotation.
            return math.nan, 0
        if not priced:
            return (curve.paid.realized_paid_dps, int(result.stats.minimum_rage))
        return priced.dps, math.floor(priced.trace.mean + 1e-8)

    suspended = suspend_mark_buffs(skills, include_sniper=True)
    sync_main_skill_stat_set(candidate, gem, offense_profile, game_data=gd)
    neutral = probe(skills, candidate["config"])
    if not _legal(neutral, mark, herald):
        return None
    spirit = [gd.gems_by_name[n] for group in skills[1:] for n in _names(group)[:1]
              if n in gd.gems_by_name and gd.gems_by_name[n].spirit_cost > 0]
    cfg, freeze = witness_earned_config(
        environment, gem, spirit, skills[1:], neutral.stats, neutral.group_witnesses,
        one_button, supports, gd,
    )
    restore_earned_mark_buffs(suspended, freeze, neutral, one_button)
    sniper_group, sniper_gem = _find_sniper_mark_gem(skills) if mark == SNIPER else (None, None)
    if mark == SNIPER and sniper_gem is not None:
        sniper_gem["enableGlobal1"] = True
    if require_activation and any(not g["enableGlobal1"] for g in suspended):
        return None
    candidate["config"] = cfg
    sync_main_skill_stat_set(candidate, gem, offense_profile, game_data=gd)
    on = probe(skills, cfg)
    if not _legal(on, mark, herald) or on.main_skill_name != expected_name:
        return None
    # As in the verifier: Shock that the skill's own hits sustain only with the earned conditions is earned as well.
    late = not cfg.get("conditionEnemyShocked") and has_sustained_shock(
        on.stats, boss_witnesses(on.group_witnesses, one_button))
    if late:
        lead = candidate["skills"][0]["gems"][0]
        part = lead.get("statSet")
        cfg["conditionEnemyShocked"] = True
        sync_main_skill_stat_set(candidate, gem, offense_profile, game_data=gd)
        shocked = probe(skills, cfg)
        late = lead.get("statSet") == part and _legal(shocked, mark, herald) and shocked.main_skill_name == expected_name
        if late:
            on = shocked
        else:
            cfg.pop("conditionEnemyShocked")
            sync_main_skill_stat_set(candidate, gem, offense_profile, game_data=gd)
            on = probe(skills, cfg)
    shock_pct = None
    if mark == SNIPER:
        from poe2_engine import official_credit
        paid = evaluate_paid_boss_cycle(gem, supports, on.stats, on.group_witnesses,
                                        game_data=gd, one_button=one_button)
        group, s_gem = sniper_group, sniper_gem
        if group is None or s_gem is None:
            return None
        st = neutral.stats
        crit = st.crit_chance * (st.hit_chance / 100 if st.skill_flags.get("attack") else 1)
        if crit <= 0:
            return None
        main = next((w for w in neutral.group_witnesses if w.index == 1 and w.gem_name == gem.name), None)
        period = release_period(gem, main, st.speed)
        rate = (1 / period if period else st.speed) * (1 - paid.utility_overhead_frac)
        rate *= contact_cycle(paid, on.stats).mana_throttle_mult
        eternal_linked = "Eternal Mark" in _names(group)
        eternal_paid = bool(
            eternal_linked
            and official_credit.allowed(
                "snipers_mark_activation_reward",
                "preserved_activation",
                actor=SNIPER,
                action="Eternal Mark",
                source="mark_search",
            )
        )
        states = sniper_states(crit, rate, eternal_paid)
        # The ground adds nothing to a boss that the player's own hits keep Shocked.
        share = 0.0
        if "Charged Mark" in _names(group) and not mapping and not cfg.get("conditionEnemyShocked"):
            share = shocked_ground_share(gem, on.stats)
        if share:
            shock_pct = round(100 * share * sum(w for (_, ground), w in states.items() if ground), 1)
    dps, snapshot = price(on, cfg)
    if not math.isfinite(dps):
        return None
    if mark == SNIPER:
        # Distinct states can have different damage curves. Price each of them once.
        prices = {(True, False): dps}
        weighted = 0.0
        for (marked, ground), weight in states.items():
            shocked = share if ground else 0.0
            for key, part in (((marked, True), weight * shocked), ((marked, False), weight * (1 - shocked))):
                if part < 1e-9:
                    continue
                if key not in prices:
                    state_cfg = dict(cfg, conditionEnemyShocked=True) if key[1] else cfg
                    s_gem["enableGlobal1"] = marked
                    prices[key], _ = price(probe(skills, state_cfg), state_cfg)
                weighted += part * prices[key]
        s_gem["enableGlobal1"] = True
        dps = weighted
    if dps <= 0 or not math.isfinite(dps):
        return None
    # Keep one representative integer in the share code. Its raw damage is
    # checked on re-import, but never substitutes for the weighted DPS above.
    if snapshot != cfg.get("multiplierRage", 0):
        cfg["multiplierRage"] = snapshot
        on = probe(skills, cfg)
    if (not _legal(on, mark, herald) or on.main_skill_name != expected_name
            or on.stats.current_rage != snapshot):
        return None
    return on, dps, shock_pct, neutral


def select_mark_herald(
    worker: PoBWorker, gd: GameData, spec: dict[str, Any], ev: EvaluationResult,
    gem: GemInfo, supports: list[GemInfo], one_button: bool,
) -> tuple[EvaluationResult, dict[str, Any]]:
    """Search a loaded final build. Commit only a fully re-evaluated legal winner."""
    if not ev.ok:
        return ev, {}
    options = list(_options(gd, gem, spec, ev, one_button))
    if len(options) < 2:
        return ev, {}
    seed = next((option for option in options if option[3]), None)
    if seed is None:
        # If the existing links cannot be reconstructed, an alternative is
        # not a meaningful baseline for deciding which sockets may change.
        return ev, {}

    def probe(skills, cfg):
        return worker.evaluate_skills_fast(skills, config=cfg, include_group_witness=True)

    trials = []
    for mark, herald, skills, original in options:
        candidate = dict(spec, skills=skills, config=dict(HONEST_BOSS_CONFIG), includeGroupWitness=True)
        measured = measure_socket_setup(
            worker, gd, candidate, gem, supports, one_button, ev.main_skill_name,
            mark, herald, require_activation=mark != seed[0],
        )
        if measured is None:
            continue
        on, dps, shock_pct, _ = measured
        mapping = False
        if herald:
            map_skills = copy.deepcopy(skills)
            suspend_mark_buffs(map_skills)
            mapping = _mapping_trigger(probe(map_skills, {"enemyIsBoss": "None", "enemyLevel": 82}),
                                       herald, mark, one_button)
        row = dict(mark=mark, herald=herald, dps=round(dps), mapping=mapping, original=original)
        if shock_pct is not None:
            row["groundPct"] = shock_pct
        trials.append((row, candidate, on.stats.effective_dps))

    for row, winner, raw in sorted(trials, key=lambda x: (x[0]["dps"], x[0]["mapping"], x[0]["original"]), reverse=True):
        if row["herald"] != seed[1] and not row["mapping"]:
            continue
        checked = worker.evaluate_spec(winner)
        if (not _legal(checked, row["mark"], row["herald"]) or checked.main_skill_name != ev.main_skill_name
                or checked.stats.current_rage != winner["config"].get("multiplierRage", 0)
                or not math.isclose(checked.stats.effective_dps, raw, rel_tol=1e-4)
                or (spec.get("includeExports") and not checked.pob_xml)):
            continue
        spec.update(skills=winner["skills"], config=winner["config"])
        return checked, {**row, "trials": [t[0] for t in trials]}
    return worker.evaluate_spec(spec), {}
