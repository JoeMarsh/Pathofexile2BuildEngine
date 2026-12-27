"""Bounded mechanic search on finished PoB builds. Metadata proposes, live trials decide."""

from __future__ import annotations

import copy
import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from functools import lru_cache

from poe2_engine.combo_discovery import classify_mechanic_tags, _tags_bridge
from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import is_unmodeled_dead_support, requires_runic_ward_pool, support_family_keys
from poe2_engine.economy import is_lineage_allowed_for_tier
from poe2_engine.mark_search import ICE, THUNDER, SNIPER, _mapping_trigger, _names, measure_socket_setup
from poe2_engine.melee_cadence import channel_contact
from poe2_engine.optimizer import _INFUSION_GENERATOR_SKILLS, _spirit_buff_compatible
from poe2_engine.pob_optimizer import _extract_equipped_items_summary, _replace_xml_slot_item, _xml_skills_to_payload
from poe2_engine.pob_runtime import EvaluationResult
from poe2_engine.pob_xml import decode_pob_code, encode_pob_code
from poe2_engine.rage_pricing import has_rage
from poe2_engine.rotation_optimizer import channel_cost, release_period
from poe2_engine.route_search import rank_map_trials
from poe2_engine.sim import _skill_coverage_factor
from poe2_engine.synergy import get_synergy_graph
from poe2_engine.uniques import _active_unique_text, rank_candidate_uniques

MAP = {"enemyIsBoss": "None", "enemyLevel": 79}
COVERAGE = re.compile(r"chain|fork|pierc|splash|additional projectile|area of effect|explode|spread", re.I)
UNMODELED = re.compile(
    r"glory|can only be used|gains? (?:a |an )?cooldown|after you have moved|on kill|when you kill|"
    r"when you have killed|on killing|recently killed|on full life|at full life|on low life|"
    r"every (?:third|fourth|fifth)|once every|trigger supported|if you have killed|after killing|"
    r"gain.{0,24}cooldown|flask charges?|randomly chosen|draining the life|"
    r"for each elemental ailment|based on how close|accumulate critical|"
    r"consum(?:e|es|ing) (?:a |an |the |all |your |one )?(?:elemental energy|corpse|power charge|"
    r"frenzy charge|endurance charge|rage|combo|blood loss)|"
    r"sacrific(?:e|ing).{0,45}(?:life|energy shield)|lose (?:life|mana|energy shield)|"
    r"corrupted blood on you|cannot reload normally|remove all rage", re.I,
)


@dataclass(frozen=True)
class Context:
    main: str
    groups: int
    weapon: str
    offense: str
    defense: str
    divines: float
    one_button: bool
    hardcore: bool = False
    tier: str = "endgame"
    depth: int = 1
    max_divines: float | None = None
    allow_uniques: bool = True

    @property
    def budget(self):
        return BUDGET_TIERS[self.tier].max_divines if self.max_divines is None else self.max_divines


@dataclass(frozen=True)
class Edit:
    kind: str
    name: str
    replaces: str = ""
    group: int = 0
    position: int = 0
    slot: str = ""
    raw: str = ""
    cost: float = 0
    topics: tuple[str, ...] = ()

    def describe(self, groups):
        target = self.slot or (groups[self.group]["gems"][0]["name"] if self.kind == "support" else "Utility")
        return {"kind": self.kind, "target": target, "from": self.replaces, "to": self.name, "cost": self.cost}


@lru_cache(maxsize=8192)
def _topics(text):
    return frozenset(classify_mechanic_tags(text))


def gem_topics(gem):
    return _topics(gem.name + " " + gem.description + " " + " ".join(tag + " damage" for tag in gem.tags))


def related(a, b):
    return (a & b) | _tags_bridge(a, b) | _tags_bridge(b, a)


def _fits(gd, active, support, others):
    return (support.is_support and not support.from_item and not is_unmodeled_dead_support(support)
            and not requires_runic_ward_pool(support) and gd.can_support_gem(active, support)
            and not any(support_family_keys(support) & support_family_keys(o) for o in others))


def _support_edits(worker, gd, econ, ctx, groups, topics):
    """Screen the compatible support pool. Reserve places for coverage and non-DPS mechanics."""
    tier = BUDGET_TIERS[ctx.tier]
    edits = []
    used_lineage = {n for group in groups for n in _names(group)
                    if n in gd.gems_by_name and gd.gems_by_name[n].is_lineage}
    for i, group in enumerate(groups):
        names = _names(group)
        if (not names or names[0] not in gd.gems_by_name or len(names) != len(group["gems"])
                or not group.get("enabled", True) or group.get("label", "").lower().startswith(("clear", "set-2 clear"))):
            continue
        active = gd.gems_by_name[names[0]]
        old = [gd.gems_by_name.get(n) for n in names[1:]]
        if any(not s or not s.is_support for s in old) or active.cannot_be_supported:
            continue
        # Preserve meta payloads and special granted groups. Never add a sixth support.
        if i and (active.from_item or "meta" in active.tags or group.get("includeInFullDPS")):
            continue
        ranked = gd.get_compatible_supports(active, max_level=tier.character_level, limit=len(gd.support_gems),
                                           offense_profile=ctx.offense, allow_lineage=not tier.is_ssf)
        rank = {s.name: j for j, s in enumerate(ranked)}
        # Keep the existing socket budget for ancillary skills.
        if i and not old:
            continue
        pos = (len(old) + 1 if not i and len(old) < min(5, tier.support_slots)
               else 1 + max(range(len(old)), key=lambda j: rank.get(old[j].name, len(rank))))
        prior = names[pos] if pos < len(names) else ""
        others = [s for j, s in enumerate(old, 1) if j != pos]
        pool = {}
        for sup in gd.support_gems:
            if (sup.name in names or gd.gems_by_name.get(sup.name) is not sup
                    or prior and support_family_keys(sup) & support_family_keys(gd.gems_by_name[prior])
                    or "conditional" in sup.tags or UNMODELED.search(sup.description)
                    or sup.unlock_level > tier.character_level or "grants_active_skill" in sup.tags and not sup.is_lineage
                    or not _fits(gd, active, sup, others)):
                continue
            cost = 0
            if sup.is_lineage:
                if sup.name in used_lineage or not is_lineage_allowed_for_tier(tier.name, tier.character_level):
                    continue
                cost = econ.price_of_lineage_support(sup.name)
                if ctx.divines + cost > ctx.budget:
                    continue
            ts = related(topics | gem_topics(active), gem_topics(sup))
            pool[sup.name] = Edit("support", sup.name, prior, i, pos, cost=cost, topics=tuple(sorted(ts)))
        if not pool:
            continue
        def relevance(e):
            return (-len(e.topics), rank.get(e.name, len(rank)), e.name)
        if i:
            edits.append(min(pool.values(), key=relevance))
            continue
        # This native batch is a screen only. The next pass pays for the actual rotation.
        opened = copy.deepcopy(groups)
        if prior:
            opened[i]["gems"].pop(pos)
        scores = {}
        screen = worker.evaluate_skills_fast(opened, config=HONEST_BOSS_CONFIG)
        if screen.ok:
            batch = worker.score_supports(candidate_ids=[gd.gems_by_name[n].id for n in pool])
            rows = batch.get("scores") or {}
            scores = {s.get("name"): float(s.get("dps") or 0) for s in rows.values()} if isinstance(rows, dict) else {}
        damage = sorted(pool.values(), key=lambda e: (-scores.get(e.name, 0), relevance(e)))
        clear = [e for e in damage if COVERAGE.search(e.name + " " + gd.gems_by_name[e.name].description)
                 and not re.search("less area|cannot (chain|fork|pierce)", gd.gems_by_name[e.name].description, re.I)]
        clear.sort(key=lambda e: not bool(re.search(
            r"chain|fork|pierc|splash|magnified area|scattershot|multishot", e.name, re.I)))
        # A zero-stack screen cannot measure a conditional damage bonus.
        # Keep one such link for the paid pass when the skill can earn Rage.
        spenders = []
        if screen.ok and has_rage(screen.stats):
            spenders = [e for e in damage if gd.gem_has_skill_type(gd.gems_by_name[e.name], "ConsumesRage")
                        and "warcry" not in gd.gems_by_name[e.name].tags]
        edits.extend(list(dict.fromkeys(damage[:ctx.depth + 1] + clear[:ctx.depth + 1]
                                       + sorted(pool.values(), key=relevance)[:ctx.depth] + spenders[:1])))
    main = [e for e in edits if not e.group]
    utility = sorted((e for e in edits if e.group), key=lambda e: (-len(e.topics), e.group))
    return main + utility[:ctx.depth]


def _active_edits(gd, ctx, groups, gear, topics, stats):
    """Find producers for equipped consumers and compatible passive reservations."""
    graph = get_synergy_graph(gd)
    main = gd.gems_by_name[ctx.main]
    tier = BUDGET_TIERS[ctx.tier]
    existing = {n for g in groups for n in _names(g)}
    missing = set()
    for name in existing:
        if name in graph.mechanics:
            missing.update(graph.mechanics[name].consumes)
    missing.update(t.removesuffix("_scale") for t in topics if t in ("bleed_scale", "poison_scale"))
    if stats.cold_dps > 0:
        missing.add("freeze")
    if stats.lightning_dps > 0:
        missing.add("shock")
    if stats.fire_dps > 0:
        missing.add("ignite")
    room = len(groups) < 9 + sum("unset ring" in v["base"].lower() for v in gear.values())
    candidates = []
    for gem in gd.active_gems:
        tags = set(gem.tags)
        if (gem.name in existing or gem.tier <= 0 or gem.from_item or gem.unlock_level > tier.character_level
                or gd.gems_by_name.get(gem.name) is not gem or requires_runic_ward_pool(gem)
                or tags & {"meta", "mark", "minion", "trigger", "conditional"}
                or gem.weapon_types and ctx.weapon.lower() not in {w.lower() for w in gem.weapon_types}):
            continue
        passive = gem.spirit_cost > 0
        # A socketed generator alone can flip PoB to a fully infused stat set.
        # Require a per-element supply and pickup model before proposing that switch.
        if gem.name.lower() in _INFUSION_GENERATOR_SKILLS and (
                "infusion" in main.description.lower() or gem.name == "Siphon Elements"):
            continue
        if (UNMODELED.search(gem.description) or _requires_setup(graph, gem, existing)) and gem.name not in (ICE, THUNDER):
            continue
        if not passive and ("persistent" in tags or "herald" in tags):
            continue
        if not passive and ctx.one_button:
            continue
        if passive and not _spirit_buff_compatible(gem.name, main, ctx.weapon, ctx.offense):
            continue
        sm = graph.mechanics.get(gem.name)
        match = (sm.produces & missing) if sm else set()
        ts = related(topics, gem_topics(gem))
        curse = "curse" in tags
        if not match and not (ts and (passive or curse)):
            continue
        indices = []
        for i, group in enumerate(groups[1:], 1):
            names = _names(group)
            if not names or not group.get("enabled", True) or len(names) != len(group["gems"]):
                continue
            active = gd.gems_by_name.get(names[0])
            if (not active or active.from_item or group.get("includeInFullDPS")
                    or group.get("label", "").lower().startswith(("clear", "set-2 clear", "combo ("))):
                continue
            if not ((curse and "curse" in active.tags) or (passive and active.spirit_cost > 0
                    and not set(active.tags) & {"meta", "minion", "trigger"})):
                continue
            if all(n in gd.gems_by_name and gd.gems_by_name[n].is_support and
                   gd.can_support_gem(gem, gd.gems_by_name[n]) for n in names[1:]):
                indices.append(i)
        if room and (not curse or not any("curse" in gd.gems_by_name[n].tags for n in existing if n in gd.gems_by_name)):
            indices.append(len(groups))
        for i in indices:
            prior = _names(groups[i])[0] if i < len(groups) else ""
            free = stats.spirit_unreserved + (gd.gems_by_name[prior].spirit_cost if prior else 0)
            if passive and gem.spirit_cost > free:
                continue
            key = (-len(match), -len(ts), int(bool(prior)), gem.cast_time, gem.name, i)
            candidates.append((key, passive, Edit("skill", gem.name, prior, i, topics=tuple(sorted(match | ts)))))
    pool = sorted(candidates, key=lambda x: x[0])
    out = []
    for kind in (False, True):
        seen = set()
        for _, passive, edit in pool:
            if passive == kind and edit.name not in seen and len(seen) < ctx.depth + 1:
                out.append(edit)
                seen.add(edit.name)
    return out


def _requires_setup(graph, gem, existing):
    """A new producer cannot be the sole starter for its own dependency."""
    meta = graph.mechanics.get(gem.name)
    if not meta or not meta.consumes:
        return False
    available = {m for n in existing if n in graph.mechanics for m in graph.mechanics[n].produces}
    return not meta.consumes.intersection(available)


def _unique_edits(gd, econ, ctx, gear, topics):
    tier = BUDGET_TIERS[ctx.tier]
    if tier.is_ssf or not tier.allow_uniques or not ctx.allow_uniques:
        return []
    existing = {v["name"] for v in gear.values() if v["rarity"] == "UNIQUE"}
    items = rank_candidate_uniques(gd, econ, gd.gems_by_name[ctx.main], ctx.weapon, ctx.defense, tier,
                                    ctx.budget, limit=len(gd.uniques), offense_profile=ctx.offense,
                                    per_slot_limit=None)
    choices = []
    for item in items:
        old = gear.get(item.slot)
        if not old or item.name in existing or "unset ring" in old["base"].lower():
            continue
        if old["rarity"] != "UNIQUE" and len(existing) >= tier.max_uniques:
            continue
        # Preserve weapon requirements, anoint and the skill socket layout.
        if item.slot.startswith("Weapon") and item.base != old["base"]:
            continue
        if "grants skill" in old["raw"].lower() or UNMODELED.search(item.pob_raw):
            continue
        cost = item.divine_price
        if ctx.divines + cost > ctx.budget:
            continue
        overlap = related(topics, _topics(item.pob_raw))
        lost = len(re.findall(r"to (?:fire|cold|lightning|chaos|all elemental) resistances?", old["raw"], re.I))
        choices.append((min(3, len(overlap)) - lost, item.synergy_score, Edit(
            "unique", item.name, old["label"], slot=item.slot, raw=item.pob_raw, cost=cost, topics=tuple(sorted(overlap)),
        )))
    if not choices:
        return []
    choices.sort(key=lambda t: (-t[0], -t[1], t[2].name))
    distinct = {}
    for _, _, edit in choices:
        distinct.setdefault(edit.slot, edit)
    return list(distinct.values())[:ctx.depth + 1]


def apply_edits(gd, groups, edits):
    skills = copy.deepcopy(groups)
    for edit in edits:
        if edit.kind == "unique":
            continue
        gem = gd.gems_by_name[edit.name]
        if edit.group == len(skills):
            skills.append({"enabled": True, "includeInFullDPS": False, "gems": []})
        group = skills[edit.group]
        if edit.kind == "skill":
            group["label"] = edit.name if gem.spirit_cost else f"Utility ({edit.name})"
        gems = group["gems"]
        old = gems[edit.position] if edit.position < len(gems) else {}
        entry = {"id": gem.id, "name": gem.name,
                 "level": old.get("level", 1 if gem.is_support else groups[0]["gems"][0]["level"]),
                 "quality": old.get("quality", 0)}
        gems[edit.position:edit.position + 1] = [entry]
    return skills



def safe_change(base, trial, hardcore):
    """Retain resistance floors, affordability and essentially all of the base defences."""
    if trial.spirit_unreserved < -1e-4 or trial.disabled_item_slots:
        return False
    if not trial.blood_magic and not trial.has_infernal_flame and trial.mana_cost > trial.mana_unreserved + 1:
        return False
    drain = trial.effective_life_drain_per_sec()
    if drain > max(0, trial.life_regen + trial.life_leech_rate) + .01 and drain > base.effective_life_drain_per_sec() + .01:
        return False
    for name in ("fire_res", "cold_res", "lightning_res", "chaos_res"):
        floor = 60 if name == "chaos_res" else 75
        if getattr(trial, name) < min(floor, getattr(base, name)) - .01:
            return False
    for name in ("phys_max_hit", "min_ele_max_hit", "chaos_max_hit", "total_ehp"):
        if getattr(trial, name) + .01 < getattr(base, name) * (1 if hardcore else .95):
            return False
    return True


def pack_buffs(result, neutral, mark, one_button):
    # The general simulator infers some clear bonuses from damage type alone.
    # Require evidence of an independent starter on this exact non-boss probe.
    buffs = []
    for buff in result.stats.active_buffs or ():
        if buff in (ICE, THUNDER):
            if not _mapping_trigger(neutral, buff, mark, one_button):
                continue
        elif buff.lower().startswith("herald of ") or buff.lower() in ("plague bearer", "contagion"):
            continue
        buffs.append(buff)
    return buffs


def _read_groups(root, count, gd, main):
    source = root.findall("./Skills/SkillSet/Skill")[:count]
    groups = _xml_skills_to_payload(source)
    for i, (group, element) in enumerate(zip(groups, source)):
        for g, xml in zip(group["gems"], element.findall("Gem")):
            if xml.get("skillStageCount", "").isdigit():
                g["skillStageCount"] = int(xml.get("skillStageCount"))
            if not xml.get("skillMinion"):
                continue
            if i == 0 and g.get("id") == gd.gems_by_name[main].id:
                # Spectres and companions use a display alias in the share code.
                g["name"] = main
            g["skillMinion"] = xml.get("skillMinion")
            idx = xml.get("skillMinionSkill", "1")
            if idx.isdigit():
                g["skillMinionSkill"] = int(idx)
                for sub in xml.findall("./MinionSkillIndexLookup/MinionSkillIndexMap"):
                    if sub.get("skillIndex") == idx and sub.get("statSetIndex", "").isdigit():
                        g["skillMinionSkillStatSet"] = int(sub.get("statSetIndex"))
    return groups


def _links_ok(gd, groups, edits):
    for i in {e.group for e in edits if e.kind != "unique"}:
        names = _names(groups[i])
        if not names or names[0] not in gd.gems_by_name or len(names) > 6:
            return False
        active = gd.gems_by_name[names[0]]
        seen = []
        for n in names[1:]:
            s = gd.gems_by_name.get(n)
            if not s or not _fits(gd, active, s, seen):
                return False
            seen.append(s)
    return True


def _evidence(neutral, cfg, paid, ground):
    st = neutral.stats
    signals = []
    if cfg.get("conditionEnemyFrozen") and paid.primer_skill_name:
        signals.append(f"{paid.primer_skill_name} builds {paid.primer_buildup_rate_pct_per_sec:.1f}% Freeze/s")
    if ground is not None:
        signals.append(f"Boss on Shocked Ground for {ground:.1f}% of the hits")
    elif cfg.get("conditionEnemyShocked") and st.shock_chance:
        signals.append(f"{st.shock_chance:.1f}% direct Shock chance")
    if cfg.get("conditionEnemyIgnited") and st.ignite_chance:
        signals.append(f"{st.ignite_chance:.1f}% Ignite chance")
    if cfg.get("conditionEnemyPoisoned") and st.poison_chance:
        signals.append(f"{st.poison_chance:.1f}% Poison chance")
    if st.crit_chance > 0:
        signals.append(f"{st.crit_chance:.1f}% crit")
    if paid.utility_overhead_frac:
        signals.append(f"{100 * paid.utility_overhead_frac:.1f}% setup time")
    return signals


def _cycle_costs(gem, on, paid, mapping):
    """Expose the paid action cadence before route-specific resource downtime."""
    st = on.stats
    witnesses = {w.index: w for w in on.group_witnesses}
    main = witnesses.get(1)
    duty = 1 - paid.utility_overhead_frac
    partner = witnesses.get(paid.shatter_group_index)
    if partner:
        speed = max(.25, (main and main.speed) or st.speed or 1)
        period = paid.shatter_cycle_seconds or (1 / speed + 1 / max(.08, partner.speed or .75))
        placements = 1.
        if partner.totem_duration:
            from .shatter_timing import shatter_period
            pair = shatter_period(1 / speed, (main and main.duration) or math.inf, partner, "totem")
            if pair:
                period, placements = pair
        return dict(cycleMana=st.mana_cost + placements * partner.mana_cost,
                    cycleLife=st.life_cost + placements * partner.life_cost, cycleRate=duty / period)
    primer = witnesses.get(paid.primer_group_index)
    if primer and paid.is_consume_payoff and paid.setup_uses:
        period = max(.2, paid.setup_seconds + paid.switch_seconds + paid.payoff_seconds + paid.plain_seconds)
        return dict(cycleMana=paid.cycle_mana, cycleLife=paid.cycle_life, cycleRate=duty / period)
    if "channelling" not in gem.tags or st.speed <= 0:
        return {}
    sustained = "sustained" in gem.tags
    if sustained:
        period = max(1 / st.speed, channel_contact(st, pack=mapping))
    else:
        period = release_period(gem, main, st.speed)
        if not period:
            return {}

    billing = dict(cycleMana=channel_cost(st.mana_cost, st.mana_per_second_cost, st.speed, period),
                   cycleLife=channel_cost(st.life_cost, st.life_per_second_cost, st.speed, period),
                   cycleRate=duty / period)
    if sustained:
        billing["holdSeconds"] = period
    return billing


def _trial(worker, gd, ctx, base, groups, edits, mapping):
    from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle

    skills = apply_edits(gd, groups, edits)
    if not _links_ok(gd, skills, edits):
        return None
    gem = gd.gems_by_name[ctx.main]
    supports = [gd.gems_by_name[n] for n in _names(skills[0])[1:]
                if n in gd.gems_by_name and gd.gems_by_name[n].is_support]
    # Locate Sniper's Mark in ANY socket position (standalone, Hand of Chayula, Called Shots, Pounce) first
    # so hosted Sniper's Mark always receives `sniper_states` weighting!
    mark = ""
    if not ctx.one_button:
        for g in skills[1:]:
            if not g.get("enabled", True):
                continue
            gn = _names(g)
            if SNIPER in gn:
                mark = SNIPER
                break
        if not mark:
            for g in skills[1:]:
                if not g.get("enabled", True):
                    continue
                gn = _names(g)
                for cand_m in ("Freezing Mark", "Voltaic Mark"):
                    if cand_m in gn:
                        mark = cand_m
                        break
                if mark:
                    break
    spec = {"skills": skills, "config": dict(MAP if mapping else HONEST_BOSS_CONFIG),
            "one_button": ctx.one_button}
    measured = measure_socket_setup(worker, gd, spec, gem, supports, ctx.one_button, base.main_skill_name,
                                    mark, offense_profile=ctx.offense, mapping=mapping)
    if not measured:
        return None
    on, dps, ground, neutral = measured
    if any(not any(e.name in w.gems and w.gem_name == _names(skills[e.group])[0]
                   for w in on.group_witnesses) for e in edits if e.kind != "unique"):
        return None
    cfg = spec["config"]
    paid = evaluate_paid_boss_cycle(gem, supports, on.stats, on.group_witnesses, game_data=gd, one_button=ctx.one_button)
    if any(gd.gem_has_skill_type(s, "SkillConsumesFreeze") for s in supports) and not paid.can_freeze_pinnacle:
        return None
    for edit in edits:
        if edit.name in (ICE, THUNDER) and not _mapping_trigger(neutral, edit.name, mark, ctx.one_button):
            return None
        if edit.kind == "skill" and not gd.gems_by_name[edit.name].spirit_cost:
            w = next((w for w in neutral.group_witnesses if w.gem_name == edit.name), None)
            if not w or not (w.is_curse or w.average_damage > 0 or w.own_dps > 0):
                return None
    if not math.isfinite(dps) or dps <= 0:
        return None
    buffs = pack_buffs(on, neutral, mark, ctx.one_button) if mapping else []
    coverage = 1
    if mapping:
        stats = copy.copy(on.stats)
        stats.active_buffs = buffs
        coverage = _skill_coverage_factor(gem, stats.area_of_effect_mod, stats)
    signals = _evidence(neutral, cfg, paid, ground)
    if mapping:
        for field, label in (("projectile_count", "projectiles"), ("chain_count", "chains"),
                             ("pierce_count", "pierces"), ("fork_count", "forks")):
            count = getattr(on.stats, field, 0)
            if count and count > (1 if field == "projectile_count" else 0):
                signals.append(f"{count:g} {label}" if count < 100 else f"unlimited {label}")
    return {"value": dps, "coverage": coverage, "dps": dps, "spec": spec, "stats": on.stats,
            **_cycle_costs(gem, on, paid, mapping),
            "manaFactor": paid.mana_throttle_mult, "overlap": paid.shotgun_overlap,
            "packBuffs": buffs, "overhead": paid.utility_overhead_frac,
            "raw": on.stats.effective_dps, "ehp": on.stats.total_ehp,
            "signals": signals, "noRate": on.stats.speed <= 0}


def _inspect(worker, xml, item=None):
    raw = worker.inspect_xml(xml)
    check = raw.get("inspection") or {}
    if not raw.get("ok") or not check or check.get("droppedSlots") or check.get("droppedNodes"):
        return None
    if item and not any(s["slot"] == item.slot and s["name"].split(", ")[0] == item.name
                        for s in check["equippedSlots"]):
        return None
    return EvaluationResult.from_raw(raw)


def _same_tree(before, after):
    return all(getattr(before, k) == getattr(after, k) for k in (
        "main_skill_name", "character_level", "used_passives", "used_ascendancy",
        "active_weapon_set", "weapon_set1_used", "weapon_set2_used",
    ))


def _export(worker, gd, xml, base, result, edits):
    """Re-open the actual proposed share code. Never publish a fast-only win."""
    item = next((e for e in edits if e.kind == "unique"), None)
    loaded = _inspect(worker, xml, item)
    if not loaded or not _same_tree(base, loaded):
        return None
    spec = result["spec"]
    final = worker.evaluate_skills_fast(spec["skills"], config=spec["config"], include_exports=True)
    if not final.ok or not final.pob_xml:
        return None
    check = _inspect(worker, final.pob_xml, item)
    if (not check or not _same_tree(base, check) or check.stats.disabled_item_slots
            or check.stats.current_rage != result["stats"].current_rage
            or not math.isclose(check.stats.effective_dps, result["raw"], rel_tol=1e-4)
            or not math.isclose(check.stats.total_ehp, result["ehp"], rel_tol=1e-4)):
        return None
    planned = [_names(g) for g in spec["skills"]]
    actual = _read_groups(ET.fromstring(final.pob_xml), len(planned), gd, planned[0][0])
    if [_names(g) for g in actual[:len(planned)]] != planned:
        return None
    for before, after in zip(spec["skills"], actual):
        for a, b in zip(before["gems"], after["gems"]):
            if a.get("skillStageCount") != b.get("skillStageCount"):
                return None
            if a.get("skillMinion") and any(a.get(k) != b.get(k) for k in (
                "skillMinion", "skillMinionSkill", "skillMinionSkillStatSet", "count"
            )):
                return None
    for e in edits:
        if e.kind == "unique" and _extract_equipped_items_summary(final.pob_xml).get(e.slot, {}).get("name") != e.name:
            return None
    return encode_pob_code(final.pob_xml)


def _ranked(trials):
    """Require each changed component to improve on its ablation. Prefer fewer swaps on a tie."""
    start = trials.get(())
    if not start:
        return []
    out = []
    for plan, result in trials.items():
        if not plan or not result.get("eligible", True) or result["value"] < 1.005 * start["value"]:
            continue
        parents = [trials.get(plan[:i] + plan[i+1:]) for i in range(len(plan))]
        if any(not p or p["value"] * 1.001 >= result["value"] or p.get("noRate") != result.get("noRate")
               for p in parents):
            continue
        if len(plan) > 2 and any((e,) not in trials for e in plan):
            continue
        out.append(plan)
    return sorted(out, key=lambda p: (-trials[p]["value"], -trials[p].get("route", {}).get("mappingDps", 0),
                                     len(p), sum(e.cost for e in p)))


def _result(worker, gd, xml, base, groups, trials):
    if () not in trials:
        return {"status": "baseline unavailable"}
    seed = trials[()]
    def max_hits(probe):
        stats = probe["stats"]
        return [round(x) for x in (stats.phys_max_hit, stats.min_ele_max_hit, stats.chaos_max_hit)]

    value = seed["value"]
    out = {"status": "kept", "baseline": round(value, 4), "value": round(value, 4),
           "trials": len(trials), "changes": [], "coverage": round(seed["coverage"], 2),
           "baseCoverage": round(seed["coverage"], 2), "signals": seed["signals"],
           "baseTargetDps": round(seed["dps"]), "baseEhp": round(seed["ehp"]), "baseMaxHits": max_hits(seed)}
    if seed["noRate"]:
        out["noRate"] = True
    if "route" in seed:
        out.update(baseRoute=seed["route"], route=seed["route"], metric="mapsPerHour")
    ranked = _ranked(trials)
    selected = ()
    rejected = set()
    for plan in ranked:
        chosen = trials[plan]
        if chosen["noRate"] != seed["noRate"]:
            rejected.add(plan)
            continue
        gear_xml = next((_replace_xml_slot_item(xml, e.slot, e.raw) for e in plan if e.kind == "unique"), xml)
        code = _export(worker, gd, gear_xml, base, chosen, plan)
        if not code:
            rejected.add(plan)
            continue
        selected = plan
        changes = []
        for i, e in enumerate(plan):
            ablated = trials[plan[:i] + plan[i+1:]]["value"]
            if e.kind == "unique":
                # Show mod lines from the selected variant only.
                mods = [line for line in _active_unique_text(e.raw).splitlines()
                        if ":" not in line and (len(line.split()) >= 4 or "%" in line)]
                explanation = " · ".join(mods[-5:])
            else:
                explanation = gd.gems_by_name[e.name].description
            changes.append({**e.describe(groups), "without": round(ablated, 4),
                            "mechanics": list(e.topics), "effect": explanation})
        out.update(status="selected", value=round(chosen["value"], 4), changes=changes,
                   pobCode=code, signals=chosen["signals"], coverage=round(chosen["coverage"], 2),
                   ehp=round(chosen["ehp"]), targetDps=round(chosen["dps"]), maxHits=max_hits(chosen))
        # Only call this a positive interaction if the combined effect exceeds
        # both individual effects multiplied together on this target.
        if "route" in chosen:
            out["route"] = chosen["route"]
        if len(plan) == 2 and value > 0 and all(trials[(e,)]["value"] > 0 for e in plan):
            product = math.prod(trials[(e,)]["value"] / value for e in plan)
            out["interactionPct"] = round(100 * (chosen["value"] / value / product - 1), 2)
        break
    if "route" in seed:
        rows = []
        for plan, probe in trials.items():
            if not plan:
                continue
            route = probe["route"]
            reason = probe["reason"]
            if plan == selected:
                reason = "Selected"
            elif plan in rejected:
                reason = "Verification failed"
            elif not reason:
                reason = "Lower ranked" if plan in ranked else "Component check failed"
            rows.append({"changes": [e.name for e in plan], "mappingDps": route["mappingDps"],
                         "mapsPerHour": route["mapsPerHour"], "completed": route["completed"],
                         "deathless": route["deathless"], "reason": reason})
        out["alternatives"] = sorted(rows, key=lambda x: -x["mapsPerHour"])
    return out


def _pairs(skills, supports, items, depth):
    """Include pairs even when neither edit alone would have survived greedy ranking."""
    from itertools import product
    for a, b in ((skills, supports), (items, supports), (items, skills)):
        options = [(x, y) for x, y in product(a, b) if x.kind == "unique" or x.group != y.group]
        options.sort(key=lambda pair: (int(pair[1].kind == "support" and pair[1].group != 0),
                                       -len(related(set(pair[0].topics), set(pair[1].topics)))))
        yield from options[:depth + 1]
    # Also try a utility link alongside a main link, and a manual producer
    # alongside a passive. Changes must occupy distinct groups.
    for pool in (supports, skills):
        options = [(x, y) for i, x in enumerate(pool) for y in pool[i+1:] if x.group != y.group]
        options.sort(key=lambda pair: -len(related(set(pair[0].topics), set(pair[1].topics))))
        yield from options[:depth]


def search_loadouts(worker, gd, econ, ctx: Context, code: str, expected_dps: float):
    """Search the exact final variant, keeping boss and pack comparisons independent."""
    if ctx.main not in gd.gems_by_name or not code:
        return {"status": "unsupported socket layout"}
    if not getattr(worker, "_loadout_defaults", False):
        # The Lua bridge snapshots default quest rewards on its first spec evaluation.
        worker.evaluate_spec({"level": 95, "classId": 2, "skills": [{"gems": [
            {"name": ctx.main, "id": gd.gems_by_name[ctx.main].id, "level": 1}]}]})
        worker._loadout_defaults = True
    xml = decode_pob_code(code)
    root = ET.fromstring(xml)
    groups = _read_groups(root, ctx.groups, gd, ctx.main)
    if (not groups or _names(groups[0])[:1] != [ctx.main] or root.find("Build").get("mainSocketGroup") != "1"
            or any(not _names(g) for g in groups)):
        return {"status": "unsupported socket layout"}
    base = _inspect(worker, xml)
    if not base:
        return {"status": "source import failed"}
    gear = _extract_equipped_items_summary(xml)
    topics = set()
    for g in groups:
        for n in _names(g):
            if n in gd.gems_by_name:
                topics.update(gem_topics(gd.gems_by_name[n]))
    for slot in gear.values():
        if slot["rarity"] == "UNIQUE":
            topics.update(_topics(slot["raw"]))
    trials = {"boss": {}, "mapping": {}}
    attempted = 0

    def test(plan):
        nonlocal attempted
        if sum(e.cost for e in plan) + ctx.divines > ctx.budget and any(e.cost for e in plan):
            return
        lineage = [e.name for e in plan if e.kind == "support" and gd.gems_by_name[e.name].is_lineage]
        if len(lineage) > len(set(lineage)):  # one copy of each
            return
        attempted += 1
        for mode, scores in trials.items():
            if plan and () not in scores:
                continue
            r = _trial(worker, gd, ctx, base, groups, plan, mode == "mapping")
            # Normal enemies and Pinnacle bosses have different damage profiles.
            # Never compare a mapping candidate against the boss import's EHP.
            if r and (not plan or safe_change(scores[()]["stats"], r["stats"], ctx.hardcore)):
                scores[plan] = r

    test(())
    boss = trials["boss"]
    if () in boss and not math.isclose(boss[()]["value"], expected_dps, rel_tol=.001, abs_tol=1):
        # A special stat set, minion count or bespoke rotation may not replay.
        # Never turn the reconstruction difference into an apparent improvement.
        boss.clear()
    if not any(trials.values()):
        return {"status": "baseline unavailable"}
    items = _unique_edits(gd, econ, ctx, gear, topics)
    supports = _support_edits(worker, gd, econ, ctx, groups, topics)
    skills = _active_edits(gd, ctx, groups, gear, topics, base.stats)
    pairs = list(_pairs(skills, supports, items, ctx.depth))
    for edit in supports + skills:
        test((edit,))
    for pair in pairs:
        if pair[0].kind != "unique":
            test(pair)
    # Process all probes on one item together to avoid unnecessary PoB reloads.
    for item in items:
        loaded = _inspect(worker, _replace_xml_slot_item(xml, item.slot, item.raw), item)
        if not loaded or not _same_tree(base, loaded):
            continue
        test((item,))
        for pair in pairs:
            if pair[0] == item:
                test(pair)
        # Test all three classes together, including all single-piece ablations.
        for pair in pairs:
            if (pair[0].kind == "skill" and pair[1].kind == "support"
                    and (item, pair[0]) in pairs and (item, pair[1]) in pairs):
                test((item, *pair))
    trials["mapping"] = rank_map_trials(gd.gems_by_name[ctx.main], trials["mapping"], boss, ctx.hardcore)
    return {"status": "tested", "attempted": attempted, "pool": {
        "skill": len(skills), "support": len(supports), "unique": len(items),
    }, **{mode: _result(worker, gd, xml, base, groups, scores)
          for mode, scores in trials.items()}}
