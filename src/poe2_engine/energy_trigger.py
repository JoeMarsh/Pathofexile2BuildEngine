"""A second spell in an Energy gem that the hits of the main skill set off, such as Comet in Cast on Elemental Ailment.

Preview calculates the triggers per second from the Energy of the main skill: one hit for each use, the chance of that hit
to cause the Ailment, the Power of the enemy, and the Energy that the socketed spells need. The engine pays the average hit
of the spell at that rate and charges its Mana for every trigger. Everything beyond it, such as more hits of one use, the
side impacts of Spell Cascade or the Energy of further skills, is an open part of the rule and earns nothing.
"""
from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import replace
from math import isfinite
from typing import Any, Iterator

from .data_extractor import support_family_keys

RULE = "energy_triggered_spell"
LABEL = "Trigger ("
HOSTS = ("Cast on Elemental Ailment", "Cast on Critical")  # Preview reads their Energy from the hits of a skill
NO_AILMENTS = {"elemental focus", "elemental armament iii"}
# What one trigger does has to be one hit of its own. These hit later, several times, or only under a condition.
UNPAID = {"attack", "buff", "aura", "conditional", "curse", "channelling", "detonator", "hazard", "mark", "meta", "minion", "orb",
          "payoff", "remnant", "sustained", "storm", "totem", "trap", "travel", "warcry"}
PAYLOADS = 2  # Payloads that are linked in full, after a screen without links.
SWAPS = 2  # Links of the main skill that may change with it.
LINKS = 24  # Supports looked at for each, and the eight best of them again for the next socket.


def open_rule(actor: str = "", action: str = "") -> bool:
    from .official_credit import allowed

    return allowed(RULE, "one_hit_per_use", actor=actor, action=action, source="energy_trigger")


def is_payload(gd, gem) -> bool:
    """A spell the client lets an Energy gem trigger, whose cast is one hit and needs no Cooldown."""
    return bool(gem and gem.tier > 0 and not gem.from_item and not gem.is_support and not gem.spirit_cost
                and not gem.cooldown
                and "spell" in gem.tags and not set(gem.tags) & UNPAID
                and gd.gem_has_skill_type(gem, "Triggerable") and not gd.gem_has_skill_type(gem, "Channel"))


def can_drive(gem) -> bool:
    """The player has to use the main skill himself. Triggered skills, Minions, Totems and Traps give no Energy."""
    return not set(gem.tags) & {"meta", "minion", "totem", "trap", "hazard", "remnant", "channelling"}


def trigger_group(spec) -> dict[str, Any] | None:
    main_idx = int(spec.get("mainSocketGroup") or 1) - 1
    for idx, g in enumerate(spec.get("skills") or ()):
        if idx == main_idx or not g.get("enabled", True):
            continue
        gems = g.get("gems") or ()
        if len(gems) > 1 and (gems[0].get("name") in HOSTS or str(g.get("label", "")).startswith(LABEL)):
            return g
    return None


def paid_group(gd, gem, main, witnesses, weapon_set):
    """The one group that the main skill feeds, or None. A payload without a source is shown as if cast by hand."""
    fed = [w for w in witnesses if w.gem_name in HOSTS and w is not main and w.trigger_rate > 0 and w.average_damage > 0
           and not w.included_in_full_dps and w.weapon_set in (0, weapon_set) and len(w.gems) > 1
           and w.trigger_source.startswith("".join(main.gem_name.split()) + "_")]
    if len(fed) != 1 or not can_drive(gem) or not isfinite(fed[0].trigger_rate * fed[0].average_damage):
        return None
    actives = [n for n in fed[0].gems[1:] if n not in gd.support_gems_by_name]
    # Preview shows one payload. A second one would cost Mana and Energy that nothing here charges.
    return fed[0] if len(actives) == 1 and is_payload(gd, gd.gems_by_name.get(actives[0])) else None


def paid_stats(gd, gem, ev, st):
    """`st` with the triggered spell paid, and a note. Only against a boss, whose Power of 20 fills the Energy."""
    from .spark_hits import paid_spark_multiplier
    from .trigger_rotation import _with_costs

    main = next((w for w in ev.group_witnesses if w.gem_name == gem.name and w.weapon_set in (0, ev.active_weapon_set)), None)
    w = paid_group(gd, gem, main, ev.group_witnesses, ev.active_weapon_set) if main else None
    if w is None or st.effective_dps <= 0 or st.speed <= 0:
        return st, ""
    payload = next(n for n in w.gems[1:] if n not in gd.support_gems_by_name)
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


def _value(gd, gem, ev):
    """Boss damage a second with Spark repeat hits and triggered spell as far as Mana lasts, for trial selection."""
    from .rotation_optimizer import mana_sustainability_factor
    from .spark_hits import paid_spark_stats

    if not ev.ok or ev.stats.spirit_unreserved < 0:
        return 0.0
    st = paid_spark_stats(gem, ev, ev.stats)[0]
    st = paid_stats(gd, gem, ev, st)[0]
    return st.effective_dps * mana_sustainability_factor(st.mana_cost, st.speed, st)[0]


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


def trials(worker, gd, b, spec, *, locked_spirit_gems: set[str] | frozenset[str] = frozenset()) -> Iterator[tuple[str, dict[str, Any]]]:
    """The best loadout for each Energy gem in which the main skill sets off another spell. The caller prices it in full."""
    if (int(spec.get("mainSocketGroup") or 1) != 1 or trigger_group(spec) or not can_drive(b.gem) or not spec.get("skills")
            or not open_rule(action=b.gem.name)):
        return
    last_config: dict[str, Any] | None = None

    def look(s):
        nonlocal last_config
        cfg = s["config"]
        send_cfg = None if (last_config is not None and cfg == last_config) else cfg
        res = worker.evaluate_skills_fast(s["skills"], 1, send_cfg, include_group_witness=True)
        if send_cfg is not None:
            last_config = dict(send_cfg)
        return res

    if not worker.evaluate_spec(dict(spec, includeExports=False)).ok:
        return
    last_config = dict(spec.get("config") or {})
    start = look(spec)
    if not start.ok:
        return
    active = {g["name"] for group in spec["skills"] for g in group.get("gems") or () if g["name"] not in gd.support_gems_by_name}
    cap = 9 + sum("unset ring" in i["raw"].lower() for i in spec["items"])
    level = b.tier.character_level
    supports = lambda gem, limit: gd.get_compatible_supports(gem, max_level=level, limit=limit, allow_lineage=False)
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
            if blocked and look(base).ok:
                taken = _families(gd, links)
                pool = {s.name: s for s in supports(b.gem, 60) if s.name.lower() not in NO_AILMENTS and not support_family_keys(s) & taken}
                rows = worker.score_supports([s.id for s in pool.values()], socket_group_index=1).get("scores") or {}
                best = max((r for r in rows.values() if r["name"] in pool), key=lambda r: (r["dps"], r["name"]), default=None)
                if best:
                    links.append(_entry(pool[best["name"]], b))
        base["skills"].append(None)

        def hosted(payload, links, base=base):
            group = dict(label=f"{LABEL}{payload.name} by {name})", enabled=True, includeInFullDPS=False, mainActiveSkill=2,
                         pinMainActiveSkill=True, set1=True, set2=True, gems=[_entry(g, b) for g in (host, payload, *links)])
            return dict(base, skills=[*base["skills"][:-1], group])

        plain = _value(gd, b.gem, look(dict(base, skills=base["skills"][:-1])))
        screen = [(_value(gd, b.gem, look(hosted(p, ()))), p.name, p) for p in gd.active_gems
                  if p.name not in active and p.unlock_level <= level and is_payload(gd, p)]
        found = None
        for value, _, payload in sorted(screen, key=lambda r: (-r[0], r[1]))[:PAYLOADS]:
            if value <= plain:
                break
            energy = [s for s in gd.support_gems_by_name.values() if s.unlock_level <= level and not s.is_lineage
                      and gd.can_support_gem(host, s) and "energy" in (s.description or "").lower()]
            pool, links = list({s.name: s for s in (*energy, *supports(payload, LINKS))}.values()), []
            while len(links) < 4 and pool:
                tries = [(_value(gd, b.gem, look(hosted(payload, [*links, s]))), s.name, s) for s in pool]
                tries.sort(key=lambda t: (-t[0], t[1]))
                if tries[0][0] <= value * 1.005:
                    break
                value, links = tries[0][0], [*links, tries[0][2]]
                taken = _families(gd, [dict(name=s.name) for s in links])
                pool = [s for _, _, s in tries[:9] if not support_family_keys(s) & taken]
            if found is None or value > found[0]:
                found = value, payload, links
        if found is None:
            continue
        value, payload, links = found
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
                    tries.append((_value(gd, b.gem, look(hosted(payload, links, changed))), s.name, i, changed))
            top = max(tries, key=lambda t: t[:3], default=None)
            if top is None or top[0] <= value * 1.005:
                break
            value, base = top[0], top[3]
        yield f"{payload.name} by {name}", hosted(payload, links, base)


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
    base_val = _value(gd, gem, base_ev)
    best: tuple[float, dict[str, Any]] | None = None
    for _, trial in trials(worker, gd, SimpleNamespace(gem=gem, tier=tier), spec, locked_spirit_gems=locked_spirit_gems):
        ev = worker.evaluate_spec(dict(trial, includeGroupWitness=True, includeExports=False))
        val = _value(gd, gem, ev)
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
