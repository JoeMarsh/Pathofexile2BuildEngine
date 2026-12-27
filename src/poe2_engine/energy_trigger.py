"""A second spell in an Energy gem that the hits of the main skill set off, such as Comet in Cast on Elemental Ailment.

Preview calculates the triggers per second from the Energy of the main skill: one hit for each use, the chance of that hit
to cause the Ailment, the Power of the enemy, and the Energy that the socketed spells need. The engine pays the average hit
of the spell at that rate and charges its Mana for every trigger. Everything beyond it, such as more hits of one use, the
side impacts of Spell Cascade or the Energy of further skills, is an open part of the rule and earns nothing.
"""
from __future__ import annotations

import inspect
import json
import re
from copy import deepcopy
from dataclasses import replace
from math import isfinite
from typing import Any, Iterator

from .data_extractor import support_family_keys

RULE = "energy_triggered_spell"
SECOND_DRIVER_PART = "second_skill_budgeted"
LABEL = "Trigger ("
DRIVER_LABEL = "Trigger (Driver: "
HOSTS = ("Cast on Elemental Ailment", "Cast on Critical")  # Preview reads their Energy from the hits of a skill
NO_AILMENTS = {"elemental focus", "elemental confluence", "elemental armament iii", "excoriate"}
# What one trigger does has to be one hit of its own. These hit later, several times, or only under a condition.
UNPAID = {"attack", "buff", "aura", "conditional", "curse", "channelling", "detonator", "hazard", "mark", "meta", "minion", "orb",
          "payoff", "remnant", "sustained", "storm", "totem", "trap", "travel", "warcry"}
_DISALLOWED_DRIVER_TAGS = {"meta", "minion", "totem", "trap", "hazard", "channelling", "buff", "persistent", "curse", "mark", "aura", "warcry"}
_DISALLOWED_DRIVER_LABELS = ("clear", "set-2 clear", "travel (")
_SECOND_DRIVER_GRID = (0.15, 0.25, 0.50, 0.75, 0.90, 1.0)
PAYLOADS = 2  # Payloads that are linked in full, after a screen without links.
SWAPS = 2  # Links of the main skill that may change with it.
LINKS = 24  # Supports looked at for each, and the eight best of them again for the next socket.


def open_rule(actor: str = "", action: str = "") -> bool:
    from .official_credit import allowed

    return allowed(RULE, "one_hit_per_use", actor=actor, action=action, source="energy_trigger")


def open_second_driver_rule(actor: str = "", action: str = "") -> bool:
    from .official_credit import allowed

    return allowed(RULE, SECOND_DRIVER_PART, actor=actor, action=action, source="energy_trigger")


def is_payload(gd, gem) -> bool:
    """A spell the client lets an Energy gem trigger, whose cast is one hit and needs no Cooldown."""
    return bool(gem and gem.tier > 0 and not gem.from_item and not gem.is_support and not gem.spirit_cost
                and not gem.cooldown
                and "spell" in gem.tags and not set(gem.tags) & UNPAID
                and gd.gem_has_skill_type(gem, "Triggerable") and not gd.gem_has_skill_type(gem, "Channel"))


def can_drive(gem) -> bool:
    """The player has to use the driving skill himself. Triggered skills, Minions, Totems, Traps, and buffs give no Energy."""
    return bool(gem and not (set(gem.tags) & _DISALLOWED_DRIVER_TAGS))


def trigger_group(spec) -> dict[str, Any] | None:
    main_idx = int(spec.get("mainSocketGroup") or 1) - 1
    for idx, g in enumerate(spec.get("skills") or ()):
        if idx == main_idx or not g.get("enabled", True):
            continue
        gems = g.get("gems") or ()
        label = str(g.get("label", ""))
        if len(gems) > 1 and (gems[0].get("name") in HOSTS or (label.startswith(LABEL) and not label.startswith(DRIVER_LABEL))):
            return g
    return None


def _matches_trigger_source(trigger_source: str, gem_name: str) -> bool:
    return bool(trigger_source and gem_name and trigger_source.startswith("".join(gem_name.split()) + "_"))


def paid_group_with_driver(gd, gem, main, witnesses, weapon_set, *, one_button: bool = False):
    """Return `(trigger_witness, driver_witness)` for the one Energy group fed by `main` or an eligible 2nd player skill."""
    fed = [
        w for w in witnesses
        if w.gem_name in HOSTS and w is not main and w.trigger_rate > 0 and w.average_damage > 0
        and not w.included_in_full_dps and w.weapon_set in (0, weapon_set) and len(w.gems) > 1
        and w.trigger_source
    ]
    if len(fed) != 1 or not isfinite(fed[0].trigger_rate * fed[0].average_damage):
        return None
    trig = fed[0]
    actives = [n for n in trig.gems[1:] if n not in gd.support_gems_by_name]
    # Preview shows one payload. A second one would cost Mana and Energy that nothing here charges.
    if len(actives) != 1 or not is_payload(gd, gd.gems_by_name.get(actives[0])):
        return None

    if _matches_trigger_source(trig.trigger_source, main.gem_name):
        return (trig, main) if can_drive(gem) else None

    if one_button:
        return None

    # Second player-used skill feeding the Energy meta gem (strict zero-free-Energy eligibility).
    drivers = []
    for d in witnesses:
        if d is main or d is trig or not _matches_trigger_source(trig.trigger_source, d.gem_name):
            continue
        if d.weapon_set not in (0, weapon_set):
            continue
        if (d.is_meta or d.is_reservation or d.is_herald or d.is_minion
                or d.is_curse or d.is_mark or d.included_in_full_dps):
            continue
        # Client KeywordPopups 153: Energy cannot be gained from direct effects of Triggered Skills.
        if d.trigger_rate > 0:
            continue
        if d.speed <= 0 or not isfinite(d.speed) or (d.action_rate > 0 and not isfinite(d.action_rate)):
            continue
        if str(d.label or "").strip().lower().startswith(_DISALLOWED_DRIVER_LABELS):
            continue
        d_gem = gd.gems_by_name.get(d.gem_name)
        if not can_drive(d_gem):
            continue
        drivers.append(d)
    if len(drivers) != 1:
        return None
    return trig, drivers[0]


def paid_group(gd, gem, main, witnesses, weapon_set, *, one_button: bool = False):
    """The one Energy group that `main` (or an eligible 2nd player skill) feeds, or None."""
    found = paid_group_with_driver(gd, gem, main, witnesses, weapon_set, one_button=one_button)
    return found[0] if found is not None else None


def _resource_factor(st_cand, mana_ps: float, life_ps: float) -> float:
    """Uncapped sustainability factor in [0, 1] so severely starved builds cannot gain free Energy from the 0.15 floor."""
    from .rotation_optimizer import SUSTAINED_BOSS_HORIZON_SECONDS, mana_income, mana_sustainability_factor

    if st_cand.blood_magic:
        if life_ps <= 1e-6:
            return 1.0
        life_avail = (
            max(0.0, float(st_cand.life_regen or 0.0))
            + max(0.0, float(st_cand.life_leech_rate or 0.0))
            + max(0.0, float(st_cand.life_on_hit_rate or 0.0))
            + max(0.0, float(st_cand.life or 0.0)) / SUSTAINED_BOSS_HORIZON_SECONDS
        )
        return min(1.0, life_avail / life_ps) if life_avail > 0.0 else 0.0
    if st_cand.has_infernal_flame:
        return mana_sustainability_factor(st_cand.mana_cost, st_cand.speed, st_cand)[0]
    if mana_ps <= 1e-6:
        return 1.0
    avail = mana_income(st_cand, SUSTAINED_BOSS_HORIZON_SECONDS)
    if avail <= 0.0:
        return 0.0
    return min(1.0, avail / mana_ps)


def _budgeted_second_driver(gd, main_gem, main, driver, trig, st, *, payload: str = ""):
    """Exact Zero-Free-Energy time- and Mana/Life-budgeted pricing for a 2nd player-used skill driving CoEA/CoC."""
    from .spark_hits import paid_spark_multiplier

    if st.effective_dps <= 0 or st.speed <= 0:
        return st, ""
    action_rate = driver.action_rate if driver.action_rate > 0 else driver.speed
    if action_rate <= 0 or not isfinite(action_rate):
        return st, ""

    if not payload:
        payload = next(n for n in trig.gems[1:] if n not in gd.support_gems_by_name)

    base_mana_ps = max(float(st.mana_cost or 0.0) * st.speed, float(st.mana_per_second_cost or 0.0))
    base_life_ps = max(float(st.life_cost or 0.0) * st.speed, float(st.life_per_second_cost or 0.0))
    base_sust = st.effective_dps * _resource_factor(st, base_mana_ps, base_life_ps)

    u_max = min(1.0, (1.0 / action_rate) / driver.cooldown) if driver.cooldown > 0 else 1.0
    if u_max <= 0 or not isfinite(u_max):
        return st, ""
    max_src_rate = min(action_rate, 1.0 / driver.cooldown) if driver.cooldown > 0 else action_rate

    # Periodic DoT main skills (e.g. Essence Drain) only need refresh_share of combat time for 100% DoT uptime.
    main_dur = main.duration if main.duration > 0 else float(st.skill_duration or 0.0)
    dot_share = min(1.0, max(0.0, float(st.total_dot_dps or 0.0) / max(1.0, float(st.effective_dps))))
    is_periodic_dot = bool(main_dur > 0.0 and ("dot" in set(main_gem.tags) or dot_share >= 0.65))
    refresh_share = min(1.0, (1.0 / max(0.05, st.speed)) / max(0.5, main_dur)) if is_periodic_dot else 1.0

    driver_dur = driver.duration if driver.duration > 0 else 0.0
    spark_mult = paid_spark_multiplier(
        driver.gem_name,
        driver_dur,
        driver.projectile_speed_mod if driver.projectile_speed_mod > 0 else 1.0,
        driver.projectile_count if driver.projectile_count > 1.0 else 1.0,
        action=f"{trig.gem_name}->{payload}",
    )

    u_grid = [min(1.0, max(0.0, frac * u_max)) for frac in _SECOND_DRIVER_GRID]
    if is_periodic_dot and refresh_share < 1.0:
        sweet = min(u_max, max(0.0, 1.0 - refresh_share))
        if sweet > 0.0:
            u_grid.append(sweet)

    best = None  # (sust_u, dps_u, mana_cost_u, life_cost_u, u, rate_trig)
    for u in u_grid:
        if u <= 0.0:
            continue
        alpha = u / u_max
        rate_trig = alpha * trig.trigger_rate * spark_mult
        if trig.cooldown > 0:
            rate_trig = min(rate_trig, 1.0 / trig.cooldown)
        rate_src = alpha * max_src_rate
        rem = max(0.0, 1.0 - u)
        if is_periodic_dot:
            dot_uptime = 1.0 if rem >= refresh_share else (rem / refresh_share)
            main_dps_u = st.effective_dps * (dot_share * dot_uptime + (1.0 - dot_share) * rem)
            main_cost_share = max(refresh_share, rem)
        else:
            main_dps_u = rem * st.effective_dps
            main_cost_share = rem

        dps_u = main_dps_u + rate_trig * trig.average_damage
        if not isfinite(dps_u) or dps_u <= 0.0:
            continue
        mana_ps = main_cost_share * base_mana_ps + rate_src * driver.mana_cost + rate_trig * trig.mana_cost
        life_ps = main_cost_share * base_life_ps + rate_src * driver.life_cost + rate_trig * trig.life_cost
        mana_cost_u = mana_ps / st.speed
        life_cost_u = life_ps / st.speed
        st_u = replace(
            st,
            effective_dps=dps_u,
            mana_cost=mana_cost_u,
            life_cost=life_cost_u,
            mana_per_second_cost=0.0,
            life_per_second_cost=0.0,
        )
        sust_u = dps_u * _resource_factor(st_u, mana_ps, life_ps)
        if best is None or sust_u > best[0]:
            best = (sust_u, dps_u, mana_cost_u, life_cost_u, u, rate_trig)

    # Zero-free-Energy invariant: never take a net loss (or zero lift when Mana-starved).
    if best is None or best[0] <= base_sust * (1.0 + 1e-9):
        return st, ""

    _, best_dps, best_mana_cost, best_life_cost, best_u, best_rate = best
    paid = replace(
        st,
        effective_dps=best_dps,
        mana_cost=best_mana_cost,
        life_cost=best_life_cost,
        mana_per_second_cost=0.0,
        life_per_second_cost=0.0,
        pack_share=min(1.0, st.pack_share * st.effective_dps / best_dps),
    )
    return paid, f"{payload} from {trig.gem_name} via {driver.gem_name} ({best_u * 100:.0f}% time) {best_rate:.2f}/s"


def paid_stats(gd, gem, ev, st, *, one_button: bool = False):
    """`st` with the triggered spell paid, and a note. Only against a boss, whose Power of 20 fills the Energy."""
    from .spark_hits import paid_spark_multiplier
    from .trigger_rotation import _with_costs

    main = next((w for w in ev.group_witnesses if w.gem_name == gem.name and w.weapon_set in (0, ev.active_weapon_set)), None)
    found = paid_group_with_driver(gd, gem, main, ev.group_witnesses, ev.active_weapon_set, one_button=one_button) if main else None
    if found is None or st.effective_dps <= 0 or st.speed <= 0:
        return st, ""
    w, driver = found
    payload = next(n for n in w.gems[1:] if n not in gd.support_gems_by_name)
    if driver is not main:
        if not open_second_driver_rule(w.gem_name, f"{driver.gem_name}->{payload}"):
            return st, ""
        return _budgeted_second_driver(gd, gem, main, driver, w, st, payload=payload)

    if not open_rule(w.gem_name, payload):
        return st, ""
    # When Spark is the triggering skill, verified bounded-arena repeat hits also raise its Energy rate,
    # while charging the triggered spell's Mana and Life at the full scaled trigger rate.
    spark_mult = paid_spark_multiplier(
        gem.name,
        st.skill_duration or main.duration,
        st.projectile_speed_mod if st.projectile_speed_mod > 0 else main.projectile_speed_mod,
        st.projectile_count if st.projectile_count > 1.0 else main.projectile_count,
        action=f"{w.gem_name}->{payload}",
    )
    rate = w.trigger_rate * spark_mult
    if w.cooldown > 0:
        rate = min(rate, 1.0 / w.cooldown)
    dps = st.effective_dps + w.average_damage * rate
    paid = _with_costs(st, dps, [(w, rate)])
    return (replace(paid, pack_share=st.pack_share * st.effective_dps / dps),
            f"{payload} from {w.gem_name} {rate:.2f}/s")


def _entry(gem, b):
    return dict(id=gem.id, name=gem.name, level=1 if gem.is_support else b.tier.gem_level,
                quality=0 if gem.is_support else b.tier.gem_quality)


def _value(gd, gem, ev, one_button: bool = False):
    """Boss damage a second with Spark repeat hits and triggered spell as far as Mana lasts, for trial selection."""
    from .rotation_optimizer import mana_sustainability_factor
    from .spark_hits import paid_spark_stats

    if not ev.ok or ev.stats.spirit_unreserved < 0:
        return 0.0
    st = paid_spark_stats(gem, ev, ev.stats)[0]
    st = paid_stats(gd, gem, ev, st, one_button=one_button)[0]
    return st.effective_dps * mana_sustainability_factor(st.mana_cost, st.speed, st)[0]


def _pick_second_driver(gd, main_gem, host_name: str, level: int, active_names: set[str]):
    """Data-driven selection of 1 fast elemental/crit spell driver from `gems.json` for slow or DoT main skills."""
    if "spell" not in set(main_gem.tags):
        return None
    main_elems = set(main_gem.tags) & {"fire", "cold", "lightning"}
    skip_tags = {"travel", "payoff", "detonator", "conditional"}
    best: tuple[float, str, Any] | None = None
    for g in gd.active_gems:
        if g.tier <= 0 or g.from_item or g.is_support or g.spirit_cost or g.weapon_types:
            continue
        if g.unlock_level > level or g.name in active_names or g.name == main_gem.name:
            continue
        if not can_drive(g):
            continue
        tags = set(g.tags)
        if "spell" not in tags or (tags & skip_tags):
            continue
        if not gd.gem_has_skill_type(g, "Damage"):
            continue
        if (gd.gem_has_skill_type(g, "Movement") or gd.gem_has_skill_type(g, "Travel")
                or gd.gem_has_skill_type(g, "Channel")):
            continue
        if "repeatable" not in tags:
            continue
        elems = tags & {"fire", "cold", "lightning"}
        if host_name != "Cast on Critical" and not elems:
            continue
        ct = max(0.3, float(g.cast_time or 1.0))
        cd = float(g.cooldown or 0.0)
        rate = (1.0 / max(ct, cd)) if cd > 0 else (1.0 / ct)
        score = rate
        if "lightning" in elems or "cold" in elems:
            score *= 1.2
        if "projectile" in tags:
            score *= 1.15
        if "duration" in tags and "projectile" in tags:
            score *= 1.15
        if elems & main_elems:
            score *= 1.1
        cand = (score, g.name, g)
        if best is None or cand[0] > best[0] or (cand[0] == best[0] and cand[1] < best[1]):
            best = cand
    return best[2] if best is not None else None


def _families(gd, links):
    return {f for link in links if (gem := gd.support_gems_by_name.get(link["name"])) for f in support_family_keys(gem)}


def _ailment_supports(gd, gem, level):
    """Supports that name the Ailments which fill the Energy. The ordinary list ranks them by damage and leaves them out."""
    return [s for s in gd.support_gems_by_name.values() if s.unlock_level <= level and not s.is_lineage and gd.can_support_gem(gem, s)
            and re.search(r"likely to (shock|ignite|freeze)", s.description or "", re.I)]


def _free_spirit(gd, spec, free, need, locked: set[str] | frozenset[str] = frozenset()) -> list[int] | None:
    """The fewest and smallest unlocked reservations to give up for the Energy gem. None when all are not enough."""
    from itertools import combinations

    locked_low = {str(n).casefold() for n in locked}
    held = []
    for i, group in enumerate(spec["skills"][1:], 1):
        gem = gd.gems_by_name.get(group["gems"][0]["name"]) if group.get("gems") else None
        if (gem and gem.spirit_cost > 0 and not gem.from_item and not group.get("grantSlot")
                and not group.get("grantNode") and gem.name.casefold() not in locked_low):
            held.append((gem.spirit_cost, i))
    for size in range(len(held) + 1):
        fits = [c for c in combinations(held, size) if free + sum(v for v, _ in c) >= need]
        if fits:
            return [i for _, i in min(fits, key=lambda c: (sum(v for v, _ in c), c))]
    return None


def _witness_indices_for_trial(gd, spec: dict[str, Any], *, one_button: bool = False) -> list[int]:
    """Return the exact 1-based socket group indices needed by `_value` / `paid_stats` for `spec`."""
    skills = spec.get("skills") or ()
    main_idx = max(1, int(spec.get("mainSocketGroup") or 1))
    indices: list[int] = [main_idx]
    pos = 0
    for grp in skills:
        gems = grp.get("gems") or ()
        if not gems:
            continue
        pos += 1
        if pos == main_idx:
            continue
        if grp.get("enabled", True) is False:
            continue
        lead_name = str(gems[0].get("name", "") or "").strip()
        label = str(grp.get("label", "") or "")
        if lead_name in HOSTS or (label.startswith(LABEL) and not label.startswith(DRIVER_LABEL)):
            indices.append(pos)
            continue
        if one_button:
            continue
        if label.startswith(DRIVER_LABEL):
            indices.append(pos)
            continue
        if grp.get("includeInFullDPS"):
            continue
        if label.strip().lower().startswith(_DISALLOWED_DRIVER_LABELS):
            continue
        d_gem = gd.gems_by_name.get(lead_name)
        if (
            d_gem is not None
            and not d_gem.is_spirit
            and not d_gem.spirit_cost
            and "herald" not in set(d_gem.tags)
            and can_drive(d_gem)
        ):
            indices.append(pos)
    return indices


def _fast_accepts_witness_indices(worker: Any) -> bool:
    fast_fn = getattr(worker, "evaluate_skills_fast", None)
    if not callable(fast_fn):
        return False
    try:
        params = inspect.signature(fast_fn).parameters
    except (TypeError, ValueError):
        return False
    return "witness_group_indices" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def trials(
    worker,
    gd,
    b,
    spec,
    *,
    locked_spirit_gems: set[str] | frozenset[str] = frozenset(),
    one_button: bool = False,
) -> Iterator[tuple[str, dict[str, Any]]]:
    """The best loadout for each Energy gem in which the main skill (or a budgeted 2nd skill) sets off another spell."""
    if (int(spec.get("mainSocketGroup") or 1) != 1 or trigger_group(spec) or not can_drive(b.gem) or not spec.get("skills")
            or not open_rule(action=b.gem.name)):
        return
    last_config: dict[str, Any] | None = None
    accepts_witness_indices = _fast_accepts_witness_indices(worker)
    look_cache: dict[str, Any] = {}

    def look(s, *, include_group_witness: bool = True, bypass_cache: bool = False):
        nonlocal last_config
        cfg = s["config"]
        w_indices = _witness_indices_for_trial(gd, s, one_button=one_button) if include_group_witness else []
        cache_key = None
        if not bypass_cache:
            cache_key = json.dumps(
                {"skills": s["skills"], "config": cfg, "gw": include_group_witness, "wi": w_indices},
                sort_keys=True,
                separators=(",", ":"),
            )
            cached = look_cache.get(cache_key)
            if cached is not None:
                return cached
        send_cfg = None if (last_config is not None and cfg == last_config) else cfg
        if include_group_witness and accepts_witness_indices and w_indices:
            res = worker.evaluate_skills_fast(
                s["skills"], 1, send_cfg, include_group_witness=True, witness_group_indices=w_indices,
            )
        else:
            res = worker.evaluate_skills_fast(s["skills"], 1, send_cfg, include_group_witness=include_group_witness)
        if send_cfg is not None:
            last_config = dict(send_cfg)
        if cache_key is not None and res.ok:
            look_cache[cache_key] = res
        return res

    def eval_val(ev):
        return _value(gd, b.gem, ev, True) if one_button else _value(gd, b.gem, ev)

    start = worker.evaluate_spec(dict(spec, includeExports=False, includeGroupWitness=False))
    if not start.ok:
        return
    last_config = dict(spec.get("config") or {})
    active = {g["name"] for group in spec["skills"] for g in group.get("gems") or () if g["name"] not in gd.support_gems_by_name}
    cap = 9 + sum("unset ring" in i["raw"].lower() for i in spec["items"])
    level = b.tier.character_level
    supports = lambda gem, limit: gd.get_compatible_supports(gem, max_level=level, limit=limit, allow_lineage=False)
    main_tags = set(b.gem.tags)
    main_is_dot = bool(start.stats.total_dot_dps >= 0.65 * max(1.0, start.stats.effective_dps))
    for name in HOSTS:
        host = gd.gems_by_name.get(name)
        if host is None or host.unlock_level > level or name in active:
            continue
        drop = _free_spirit(gd, spec, start.stats.spirit_unreserved, host.spirit_cost, locked=locked_spirit_gems)
        if drop is None or len(spec["skills"]) - len(drop) >= cap:
            continue
        base = deepcopy(spec)
        base["skills"] = [g for i, g in enumerate(base["skills"]) if i not in drop]
        if name != "Cast on Critical":  # Elemental Ailments are what fills the Energy.
            links = base["skills"][0]["gems"]
            blocked = [g for g in links if g["name"].lower() in NO_AILMENTS]
            for old in blocked:
                links.remove(old)
            if blocked and look(base, include_group_witness=False, bypass_cache=True).ok:
                taken = _families(gd, links)
                pool = {s.name: s for s in supports(b.gem, 60) if s.name.lower() not in NO_AILMENTS and not support_family_keys(s) & taken}
                rows = worker.score_supports([s.id for s in pool.values()], socket_group_index=1).get("scores") or {}
                best = max((r for r in rows.values() if r["name"] in pool), key=lambda r: (r["dps"], r["name"]), default=None)
                if best:
                    links.append(_entry(pool[best["name"]], b))
        base["skills"].append(None)

        def hosted(payload, links, base_s=base):
            group = dict(label=f"{LABEL}{payload.name} by {name})", enabled=True, includeInFullDPS=False, mainActiveSkill=2,
                         pinMainActiveSkill=True, set1=True, set2=True, gems=[_entry(g, b) for g in (host, payload, *links)])
            return dict(base_s, skills=[*base_s["skills"][:-1], group])

        plain = eval_val(look(dict(base, skills=base["skills"][:-1])))

        def _screen_and_link(base_s, exclude_names):
            screen = [(eval_val(look(hosted(p, (), base_s))), p.name, p) for p in gd.active_gems
                      if p.name not in exclude_names and p.unlock_level <= level and is_payload(gd, p)]
            best_found = None
            for val, _, payload in sorted(screen, key=lambda r: (-r[0], r[1]))[:PAYLOADS]:
                if val <= plain:
                    break
                energy = [s for s in gd.support_gems_by_name.values() if s.unlock_level <= level and not s.is_lineage
                          and gd.can_support_gem(host, s) and "energy" in (s.description or "").lower()]
                pool, links = list({s.name: s for s in (*energy, *supports(payload, LINKS))}.values()), []
                while len(links) < 4 and pool:
                    tries = [(eval_val(look(hosted(payload, [*links, s], base_s))), s.name, s) for s in pool]
                    tries.sort(key=lambda t: (-t[0], t[1]))
                    if tries[0][0] <= val * 1.005:
                        break
                    val, links = tries[0][0], [*links, tries[0][2]]
                    taken = _families(gd, [dict(name=s.name) for s in links])
                    pool = [s for _, _, s in tries[:9] if not support_family_keys(s) & taken]
                if best_found is None or val > best_found[0]:
                    best_found = val, payload, links
            return best_found

        found = _screen_and_link(base, active)

        # Also screen 1 data-driven fast elemental/crit second driver when main skill is slow or DoT (2-button only).
        used_driver = None
        is_slow_or_dot = (
            float(b.gem.cast_time or 0.0) >= 1.2
            or main_is_dot
            or (name != "Cast on Critical" and not (main_tags & {"fire", "cold", "lightning"}))
        )
        if (not one_button and is_slow_or_dot and len(base["skills"]) < cap
                and open_second_driver_rule(name, b.gem.name)):
            drv_gem = _pick_second_driver(gd, b.gem, name, level, active)
            if drv_gem is not None:
                drv_group = dict(
                    label=f"{DRIVER_LABEL}{drv_gem.name})",
                    enabled=True,
                    includeInFullDPS=False,
                    set1=True,
                    set2=True,
                    gems=[_entry(drv_gem, b)],
                )
                base_drv = dict(base, skills=[*base["skills"][:-1], drv_group, None])
                found_drv = _screen_and_link(base_drv, active | {drv_gem.name})
                if found_drv is not None and (found is None or found_drv[0] > found[0]):
                    found, base, used_driver = found_drv, base_drv, drv_gem

        if found is None:
            continue
        value, payload, links = found
        if used_driver is None:
            # The links of the main skill were chosen for its own damage. Some of them now do more as a source of Energy.
            pool = [s for s in {s.name: s for s in (*_ailment_supports(gd, b.gem, level), *supports(b.gem, LINKS))}.values()
                    if name == "Cast on Critical" or s.name.lower() not in NO_AILMENTS]
            for _ in range(SWAPS):
                tries = []
                for i, old in enumerate(base["skills"][0]["gems"]):
                    linked = gd.support_gems_by_name.get(old["name"])
                    if linked is None or linked.is_lineage:
                        continue
                    rest = [g for k, g in enumerate(base["skills"][0]["gems"]) if k != i]
                    taken = _families(gd, rest)
                    for s in pool:
                        if s.name == old["name"] or support_family_keys(s) & taken:
                            continue
                        changed = deepcopy(base)
                        changed["skills"][0]["gems"][i] = _entry(s, b)
                        tries.append((eval_val(look(hosted(payload, links, changed))), s.name, i, changed))
                top = max(tries, key=lambda t: t[:3], default=None)
                if top is None or top[0] <= value * 1.005:
                    break
                value, base = top[0], top[3]
            yield f"{payload.name} by {name}", hosted(payload, links, base)
        else:
            # Link up to 2 Energy/ailment/duration/speed supports onto the 2nd driver group when they improve budgeted value.
            drv_idx = len(base["skills"]) - 2
            extra_drv = []
            if used_driver.name.strip().lower() == "spark":
                extra_drv = [
                    s for s in gd.support_gems_by_name.values()
                    if s.unlock_level <= level and not s.is_lineage and gd.can_support_gem(used_driver, s)
                    and re.search(r"skill effect duration|projectile speed|additional projectile", s.description or "", re.I)
                ]
            drv_pool = [
                s for s in {s.name: s for s in (*_ailment_supports(gd, used_driver, level), *extra_drv, *supports(used_driver, 12))}.values()
                if name == "Cast on Critical" or s.name.lower() not in NO_AILMENTS
            ]
            for _ in range(SWAPS):
                taken = _families(gd, base["skills"][drv_idx]["gems"])
                tries = []
                for s in drv_pool:
                    if support_family_keys(s) & taken:
                        continue
                    changed = deepcopy(base)
                    changed["skills"][drv_idx]["gems"].append(_entry(s, b))
                    tries.append((eval_val(look(hosted(payload, links, changed))), s.name, changed))
                top = max(tries, key=lambda t: t[:2], default=None)
                if top is None or top[0] <= value * 1.005:
                    break
                value, base = top[0], top[2]
            yield f"{payload.name} by {name} via {used_driver.name}", hosted(payload, links, base)


def try_fresh_trigger(
    worker,
    gd,
    gem,
    tier,
    spec: dict[str, Any],
    ver_rep,
    *,
    one_button: bool = False,
    locked_spirit_gems: set[str] | frozenset[str] = frozenset(),
    run_partner_ablation: bool = False,
):
    """Try adding an Energy-triggered spell to a fresh candidate during Stage 2/3 search.

    Returns `(trial_spec, contender_report)` if a verified trigger improves Mana-sustained boss DPS,
    else `None`. Runs only when `energy_triggered_spell` is verified and the main skill can drive it.
    """
    from types import SimpleNamespace
    from .verifier import verify_build_spec

    if (not ver_rep.valid or not can_drive(gem) or trigger_group(spec)
            or not open_rule(action=gem.name)):
        return None
    # Focus on spells or elemental/crit drivers that can realistically scale a triggered spell
    tags = set(gem.tags)
    crit = float(getattr(getattr(ver_rep, "evaluation", None), "stats", None).crit_chance or 0.0) if getattr(ver_rep, "evaluation", None) else 0.0
    if "spell" not in tags and crit < 20.0:
        return None
    base_ev = worker.evaluate_spec(dict(spec, includeGroupWitness=True, includeExports=False))
    if not base_ev.ok:
        return None
    base_val = _value(gd, gem, base_ev, True) if one_button else _value(gd, gem, base_ev)
    best: tuple[float, dict[str, Any]] | None = None
    for _, trial in trials(
        worker,
        gd,
        SimpleNamespace(gem=gem, tier=tier),
        spec,
        locked_spirit_gems=locked_spirit_gems,
        one_button=one_button,
    ):
        ev = worker.evaluate_spec(dict(trial, includeGroupWitness=True, includeExports=False))
        val = _value(gd, gem, ev, True) if one_button else _value(gd, gem, ev)
        if val > base_val * 1.02 and (best is None or val > best[0]):
            best = (val, trial)
    if best is None:
        return None
    trial_spec = best[1]
    contender = verify_build_spec(
        worker,
        gd,
        trial_spec,
        gem,
        tier=tier,
        one_button=one_button,
        run_partner_ablation=run_partner_ablation,
        inspect_roundtrip_xml=True,
    )
    if not contender.valid or not contender.xml_roundtrip_ok:
        return None
    if contender.witnessed_config:
        trial_spec = deepcopy(trial_spec)
        trial_spec["config"] = dict(contender.witnessed_config)
    return trial_spec, contender
