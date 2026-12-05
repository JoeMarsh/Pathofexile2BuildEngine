"""Budget-bounded PoE2 Unique Item Synergy Search verified by Headless PoB2."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from poe2_engine.config import HONEST_BOSS_CONFIG, BudgetTier
from poe2_engine.data_extractor import AscendancyInfo, ClassInfo, GameData, GemInfo
from poe2_engine.economy import EconomySnapshot
from poe2_engine.gear import TWO_HAND_WEAPON_TYPES, GearPlan
from poe2_engine.pob_runtime import EvaluationResult, PoBWorker
from poe2_engine.scoring import BuildScore, score_evaluation


CATEGORY_TO_SLOT: dict[str, str] = {
    "body": "Body Armour",
    "helmet": "Helmet",
    "gloves": "Gloves",
    "boots": "Boots",
    "belt": "Belt",
    "amulet": "Amulet",
    "ring": "Ring 1",
    "jewel": "Unique Jewel",
    "flask": "Flask 1",
    "focus": "Weapon 2",
    "shield": "Weapon 2",
    "quiver": "Weapon 2",
    "wand": "Weapon 1",
    "sceptre": "Weapon 1",
    "staff": "Weapon 1",
    "bow": "Weapon 1",
    "crossbow": "Weapon 1",
    "mace": "Weapon 1",
    "spear": "Weapon 1",
    "talisman": "Weapon 1",
}


@dataclass(frozen=True)
class UniqueCandidate:
    name: str
    base: str
    category: str
    slot: str
    divine_price: float
    synergy_score: float
    pob_raw: str


def format_unique_for_pob(raw: str) -> str:
    """Ensure PoB2 raw unique text has `Rarity: UNIQUE` and selects the `Current` variant."""
    text = raw.strip()
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return ""

    variant_count = 0
    current_idx = 0
    for ln in lines:
        if ln.startswith("Variant:"):
            variant_count += 1
            if "current" in ln.lower():
                current_idx = variant_count

    out: list[str] = []
    if not lines[0].lower().startswith("rarity:"):
        out.append("Rarity: UNIQUE")

    inserted_sel = False
    for ln in lines:
        out.append(ln)
        if not inserted_sel and variant_count > 0 and ln.startswith("Variant:") and current_idx > 0:
            # Insert Selected Variant right after the last Variant line below
            pass

    if variant_count > 0:
        sel = current_idx if current_idx > 0 else variant_count
        # Insert Selected Variant right after the last Variant: line
        last_v = max(i for i, ln in enumerate(out) if ln.startswith("Variant:"))
        out.insert(last_v + 1, f"Selected Variant: {sel}")

    return "\n".join(out)


def _slot_compatible(category: str, weapon_type: str) -> str | None:
    """Resolve PoB2 equipment slot for a unique category given the build's weapon type."""
    slot = CATEGORY_TO_SLOT.get(category)
    if not slot:
        return None
    wt_low = weapon_type.lower()

    if slot == "Weapon 1":
        if category == "bow" and "bow" in wt_low and "crossbow" not in wt_low:
            return "Weapon 1"
        if category == "crossbow" and "crossbow" in wt_low:
            return "Weapon 1"
        if category == "wand" and "wand" in wt_low:
            return "Weapon 1"
        if category == "sceptre" and "sceptre" in wt_low:
            return "Weapon 1"
        if category == "staff" and ("staff" in wt_low or "quarterstaff" in wt_low):
            return "Weapon 1"
        if category == "mace" and "mace" in wt_low:
            return "Weapon 1"
        if category == "spear" and "spear" in wt_low:
            return "Weapon 1"
        if category == "talisman" and "talisman" in wt_low:
            return "Weapon 1"
        return None

    if slot == "Weapon 2":
        if weapon_type == "Unarmed":
            return None
        if category == "quiver":
            return "Weapon 2" if weapon_type == "Bow" else None
        if category == "focus":
            return "Weapon 2" if weapon_type in ("Wand", "Sceptre") else None
        if category == "shield":
            return "Weapon 2" if weapon_type not in TWO_HAND_WEAPON_TYPES and weapon_type != "Bow" else None
        return None

    return slot


def _synergy_keywords(
    main_gem: GemInfo,
    defense_profile: str,
    offense_profile: str = "hit_crit",
) -> list[tuple[str, float]]:
    tags = set(main_gem.tags)
    kws: list[tuple[str, float]] = [
        ("maximum life", 2.0),
        ("all elemental resistances", 2.4),
        ("to spirit", 3.5),
        ("to level of all", 4.5),
        ("critical", 2.2),
        ("movement speed", 1.8),
        ("mana regeneration", 2.2),
        ("life regeneration", 1.8),
        ("leech", 2.0),
    ]
    if offense_profile == "bleed":
        kws.extend([("bleed", 5.5), ("bleeding", 5.5), ("aggravated", 5.0), ("ailment", 3.5)])
    elif offense_profile == "ignite":
        kws.extend([("ignite", 5.5), ("burning", 4.5), ("ailment", 3.5)])
    elif offense_profile == "poison":
        kws.extend([("poison", 5.5), ("chaos damage", 4.0), ("ailment", 3.5)])
    elif offense_profile == "minion_spirit":
        kws.extend([("minion", 6.5), ("allies in your presence", 5.0), ("spirit", 5.0)])
    if defense_profile == "es_hybrid":
        kws.extend([("energy shield", 3.2), ("recharge", 2.4), ("intelligence", 1.8), ("mana", 1.6)])
    elif defense_profile == "life_evasion":
        kws.extend([("evasion", 2.8), ("deflection", 3.0), ("dexterity", 1.8)])
    else:
        kws.extend([("armour", 2.5), ("block", 2.6), ("strength", 1.8)])

    if "spell" in tags and "attack" not in tags:
        kws.extend([("spell damage", 4.0), ("cast speed", 3.2), ("extra", 3.2)])
    if "attack" in tags:
        kws.extend([("attack speed", 3.4), ("physical damage", 2.8), ("attack damage", 3.5)])
    if "projectile" in tags:
        kws.extend([("projectile", 3.6), ("bow", 2.5), ("quiver", 3.2)])
    if "minion" in tags:
        kws.extend([("minion", 5.5), ("allies in your presence", 4.0)])
    for elem in ("lightning", "cold", "fire", "chaos"):
        if elem in tags:
            kws.append((f"{elem} damage", 4.0))
            kws.append((f"extra {elem}", 3.5))
    return kws


def rank_candidate_uniques(
    game_data: GameData,
    economy: EconomySnapshot,
    main_gem: GemInfo,
    weapon_type: str,
    defense_profile: str,
    tier: BudgetTier,
    remaining_divines: float,
    limit: int = 10,
    offense_profile: str = "hit_crit",
) -> list[UniqueCandidate]:
    """Filter and pre-rank budget-legal PoE2 uniques for a given archetype & budget tier."""
    if tier.is_ssf or not tier.allow_uniques or tier.max_uniques <= 0 or remaining_divines <= 0.0:
        return []

    max_single = min(remaining_divines, tier.max_unique_divines)
    kws = _synergy_keywords(main_gem, defense_profile, offense_profile=offense_profile)
    is_spell = "spell" in main_gem.tags and "attack" not in main_gem.tags

    scored: list[UniqueCandidate] = []
    for u in game_data.uniques:
        cat = str(u.get("category", "")).lower()
        name = str(u.get("name", ""))
        base = str(u.get("base", ""))
        raw = str(u.get("raw", ""))
        if not name or not raw:
            continue

        slot = _slot_compatible(cat, weapon_type)
        if not slot:
            continue

        # Quarterstaff vs caster Staff guard
        if cat == "staff":
            is_qstaff_base = "quarterstaff" in base.lower()
            if weapon_type == "Quarterstaff" and not is_qstaff_base:
                continue
            if weapon_type == "Staff" and is_qstaff_base:
                continue

        price = economy.price_of_unique(name, default_divines=0.35)
        if price > max_single:
            continue

        low = raw.lower()
        # Skip uniques with severe build-breaking downsides for generic evaluation
        if "cannot deal" in low or "deal no damage" in low or "maximum life becomes 1" in low:
            continue
        if is_spell and "cannot cast spells" in low:
            continue

        syn = 0.0
        for kw, w in kws:
            if kw in low:
                syn += w
        # Slight preference for non-weapon slots first so we preserve crafted weapon DPS unless a unique weapon is insane
        if slot != "Weapon 1":
            syn += 1.0
        if syn < 4.0:
            continue

        pob_raw = format_unique_for_pob(raw)
        if not pob_raw:
            continue

        scored.append(
            UniqueCandidate(
                name=name,
                base=base,
                category=cat,
                slot=slot,
                divine_price=round(price, 3),
                synergy_score=round(syn, 2),
                pob_raw=pob_raw,
            )
        )

    scored.sort(key=lambda c: c.synergy_score, reverse=True)

    # Pick diverse top candidates (at most 2 candidates per equipment slot)
    picked: list[UniqueCandidate] = []
    per_slot: dict[str, int] = {}
    for cand in scored:
        if len(picked) >= limit:
            break
        if per_slot.get(cand.slot, 0) >= 2:
            continue
        picked.append(cand)
        per_slot[cand.slot] = per_slot.get(cand.slot, 0) + 1
    return picked


def _replace_slot_item(items: list[dict[str, str]], slot: str, raw: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    replaced = False
    swap_slot = "Weapon 1 Swap" if slot == "Weapon 1" else ("Weapon 2 Swap" if slot == "Weapon 2" else None)
    replaced_swap = False
    for it in items:
        if it["slot"] == slot:
            out.append({"slot": slot, "raw": raw})
            replaced = True
        elif swap_slot and it["slot"] == swap_slot:
            out.append({"slot": swap_slot, "raw": raw})
            replaced_swap = True
        else:
            out.append(dict(it))
    if not replaced:
        out.append({"slot": slot, "raw": raw})
    if swap_slot and not replaced_swap:
        out.append({"slot": swap_slot, "raw": raw})
    return out


def optimize_unique_synergies(
    worker: PoBWorker,
    game_data: GameData,
    economy: EconomySnapshot,
    cls: ClassInfo,
    asc: AscendancyInfo,
    main_gem: GemInfo,
    supports: list[GemInfo],
    spirit_gems: list[GemInfo],
    gear_plan: GearPlan,
    nodes: list[int],
    attribute_choices: dict[str, int],
    tier: BudgetTier,
    baseline_eval: EvaluationResult,
    baseline_score: BuildScore,
    build_spec_fn: Any,
    max_divines_override: float | None = None,
    candidate_limit: int = 8,
    min_score_gain: float = 0.6,
    config: dict[str, Any] | None = None,
    utility_groups: list[dict[str, Any]] | None = None,
    playstyle: str = "balanced",
) -> tuple[GearPlan, EvaluationResult, BuildScore]:
    """Test budget-legal PoE2 unique item swaps directly in Headless PoB2 and keep strict upgrades."""
    budget_cap = tier.max_divines if max_divines_override is None else min(tier.max_divines, max_divines_override)
    if tier.is_ssf or not tier.allow_uniques or tier.max_uniques <= 0 or budget_cap <= 0.0:
        return gear_plan, baseline_eval, baseline_score

    remaining = max(0.0, budget_cap - gear_plan.estimated_divines)
    # Allow reallocating part of the rare budget toward a strong unique (replacing a rare slot saves ~12% rare cost)
    slot_rare_savings = gear_plan.estimated_divines * 0.12
    effective_rem = remaining + slot_rare_savings
    if effective_rem <= 0.02:
        return gear_plan, baseline_eval, baseline_score

    candidates = rank_candidate_uniques(
        game_data=game_data,
        economy=economy,
        main_gem=main_gem,
        weapon_type=gear_plan.weapon_type,
        defense_profile=gear_plan.defense_profile,
        tier=tier,
        remaining_divines=effective_rem,
        limit=candidate_limit,
        offense_profile=gear_plan.offense_profile,
    )
    if not candidates:
        return gear_plan, baseline_eval, baseline_score

    cfg = config or HONEST_BOSS_CONFIG
    cur_gear = copy.deepcopy(gear_plan)
    best_eval = baseline_eval
    best_score = baseline_score
    used_slots: set[str] = {u["slot"] for u in cur_gear.equipped_uniques}

    # Evaluate each candidate single-slot swap and rank by true PoB2 score delta
    improvements: list[tuple[float, UniqueCandidate]] = []
    near_synergy: list[tuple[float, UniqueCandidate]] = []
    for cand in candidates:
        if cand.slot in used_slots:
            continue
        trial_items = list(cur_gear.items)
        trial_uj = cur_gear.unique_jewel_raw
        if cand.slot == "Unique Jewel":
            trial_uj = cand.pob_raw
        else:
            trial_items = _replace_slot_item(cur_gear.items, cand.slot, cand.pob_raw)
        trial_div = max(0.0, cur_gear.estimated_divines - slot_rare_savings + cand.divine_price)
        if trial_div > budget_cap + 1e-6:
            continue
        trial_gear = GearPlan(
            items=trial_items,
            estimated_divines=round(trial_div, 2),
            weapon_type=cur_gear.weapon_type,
            defense_profile=cur_gear.defense_profile,
            offense_profile=cur_gear.offense_profile,
            equipped_uniques=list(cur_gear.equipped_uniques),
            jewel_raw=cur_gear.jewel_raw,
            unique_jewel_raw=trial_uj,
            anoint_notable=cur_gear.anoint_notable,
            character_runes=dict(cur_gear.character_runes),
        )
        spec = build_spec_fn(
            cls, asc, tier.character_level, main_gem, supports, spirit_gems, trial_gear,
            nodes, attribute_choices, tier.gem_level, tier.gem_quality, cfg,
            utility_groups=utility_groups,
        )
        ev = worker.evaluate_spec(spec)
        if not ev.ok:
            continue
        sc = score_evaluation(ev, tier, main_gem, trial_gear.estimated_divines, playstyle=playstyle)
        delta = sc.overall - best_score.overall
        if delta >= min_score_gain:
            improvements.append((delta, cand))
        elif delta >= -0.4:
            near_synergy.append((delta, cand))

    improvements.sort(key=lambda x: x[0], reverse=True)

    # Greedily equip up to tier.max_uniques verifying cumulative synergy in PoB2
    for _, cand in improvements:
        if len(cur_gear.equipped_uniques) >= tier.max_uniques:
            break
        if cand.slot in used_slots:
            continue
        trial_div = max(0.0, cur_gear.estimated_divines - slot_rare_savings + cand.divine_price)
        if trial_div > budget_cap + 1e-6:
            continue
        trial_items = list(cur_gear.items)
        trial_uj = cur_gear.unique_jewel_raw
        if cand.slot == "Unique Jewel":
            trial_uj = cand.pob_raw
        else:
            trial_items = _replace_slot_item(cur_gear.items, cand.slot, cand.pob_raw)
        trial_gear = GearPlan(
            items=trial_items,
            estimated_divines=round(trial_div, 2),
            weapon_type=cur_gear.weapon_type,
            defense_profile=cur_gear.defense_profile,
            offense_profile=cur_gear.offense_profile,
            equipped_uniques=cur_gear.equipped_uniques
            + [{"name": cand.name, "slot": cand.slot, "base": cand.base, "divines": cand.divine_price}],
            jewel_raw=cur_gear.jewel_raw,
            unique_jewel_raw=trial_uj,
            anoint_notable=cur_gear.anoint_notable,
            character_runes=dict(cur_gear.character_runes),
        )
        spec = build_spec_fn(
            cls, asc, tier.character_level, main_gem, supports, spirit_gems, trial_gear,
            nodes, attribute_choices, tier.gem_level, tier.gem_quality, cfg,
            utility_groups=utility_groups,
        )
        ev = worker.evaluate_spec(spec)
        if not ev.ok:
            continue
        sc = score_evaluation(ev, tier, main_gem, trial_gear.estimated_divines, playstyle=playstyle)
        if sc.overall >= best_score.overall + min_score_gain:
            cur_gear = trial_gear
            best_eval = ev
            best_score = sc
            used_slots.add(cand.slot)

    # 2-Unique Synergy Pair Check: catch pairs that unlock each other when neither passed solo threshold
    if len(cur_gear.equipped_uniques) <= tier.max_uniques - 2:
        pair_pool = [c for _, c in sorted(improvements + near_synergy, key=lambda x: x[0], reverse=True) if c.slot not in used_slots][:4]
        for i in range(len(pair_pool)):
            for j in range(i + 1, len(pair_pool)):
                c1, c2 = pair_pool[i], pair_pool[j]
                if c1.slot == c2.slot:
                    continue
                pair_div = max(0.0, cur_gear.estimated_divines - 2.0 * slot_rare_savings + c1.divine_price + c2.divine_price)
                if pair_div > budget_cap + 1e-6:
                    continue
                p_items = list(cur_gear.items)
                p_uj = cur_gear.unique_jewel_raw
                for cc in (c1, c2):
                    if cc.slot == "Unique Jewel":
                        p_uj = cc.pob_raw
                    else:
                        p_items = _replace_slot_item(p_items, cc.slot, cc.pob_raw)
                p_gear = GearPlan(
                    items=p_items,
                    estimated_divines=round(pair_div, 2),
                    weapon_type=cur_gear.weapon_type,
                    defense_profile=cur_gear.defense_profile,
                    offense_profile=cur_gear.offense_profile,
                    equipped_uniques=cur_gear.equipped_uniques + [
                        {"name": c1.name, "slot": c1.slot, "base": c1.base, "divines": c1.divine_price},
                        {"name": c2.name, "slot": c2.slot, "base": c2.base, "divines": c2.divine_price},
                    ],
                    jewel_raw=cur_gear.jewel_raw,
                    unique_jewel_raw=p_uj,
                    anoint_notable=cur_gear.anoint_notable,
                    character_runes=dict(cur_gear.character_runes),
                )
                p_spec = build_spec_fn(
                    cls, asc, tier.character_level, main_gem, supports, spirit_gems, p_gear,
                    nodes, attribute_choices, tier.gem_level, tier.gem_quality, cfg,
                    utility_groups=utility_groups,
                )
                p_ev = worker.evaluate_spec(p_spec)
                if p_ev.ok:
                    p_sc = score_evaluation(p_ev, tier, main_gem, p_gear.estimated_divines, playstyle=playstyle)
                    if p_sc.overall >= best_score.overall + min_score_gain * 1.25:
                        cur_gear, best_eval, best_score = p_gear, p_ev, p_sc
                        used_slots.update((c1.slot, c2.slot))
                        return cur_gear, best_eval, best_score

    return cur_gear, best_eval, best_score
