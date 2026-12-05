"""Budget-bounded PoE2 Unique Item Synergy Search verified by Headless PoB2."""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from typing import Any

from poe2_engine.config import HONEST_BOSS_CONFIG, BudgetTier
from poe2_engine.data_extractor import AscendancyInfo, ClassInfo, GameData, GemInfo
from poe2_engine.economy import EconomySnapshot
from poe2_engine.gear import TWO_HAND_WEAPON_TYPES, GearPlan
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, PoBWorker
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


_UNIQUE_SCALING_HOOKS: list[tuple[re.Pattern[str], list[tuple[str, float]]]] = [
    (re.compile(r"per \d+\s+intelligence|increased intelligence"), [("intelligence", 9.0), ("all attributes", 8.0)]),
    (re.compile(r"per \d+\s+dexterity|increased dexterity"), [("dexterity", 9.0), ("all attributes", 8.0)]),
    (re.compile(r"per \d+\s+strength|increased strength"), [("strength", 9.0), ("all attributes", 8.0)]),
    (re.compile(r"per \d+\s+(?:maximum )?life|of maximum life as extra maximum energy shield"), [("maximum life", 9.0)]),
    (re.compile(r"per \d+\s+(?:maximum )?mana|damage is taken from mana"), [("maximum mana", 8.5), ("mana regeneration", 6.0)]),
    (re.compile(r"per \d+\s+spirit"), [("spirit", 8.0)]),
    (re.compile(r"per \d+\s+evasion"), [("evasion", 8.0)]),
    (re.compile(r"per \d+\s+armour"), [("armour", 8.0)]),
    (re.compile(r"per \d+\s+(?:maximum )?energy shield"), [("energy shield", 8.0)]),
    (re.compile(r"bonuses gained from equipped quiver|equipped quiver"), [("quiver", 9.5), ("bow", 5.0)]),
    (re.compile(r"bonuses gained from equipped rings|equipped rings"), [("ring", 5.0)]),
    (re.compile(r"when you block|block chance"), [("block", 7.5)]),
    (re.compile(r"critical hit chance|critical damage|on critical"), [("critical", 6.0)]),
]


def extract_unique_tree_keywords(gear: GearPlan) -> list[tuple[str, float]]:
    """Parse build-defining passive-tree scaling hooks directly from any equipped PoE2 Unique's mod text."""
    if not gear.equipped_uniques:
        return []
    unique_texts: list[str] = []
    u_slots = {str(u.get("slot", "")) for u in gear.equipped_uniques}
    for it in gear.items:
        if it.get("slot") in u_slots or "Rarity: UNIQUE" in str(it.get("raw", "")):
            unique_texts.append(str(it.get("raw", "")).lower())
    if gear.unique_jewel_raw:
        unique_texts.append(str(gear.unique_jewel_raw).lower())
    blob = "\n".join(unique_texts)
    if not blob:
        return []

    kws: list[tuple[str, float]] = []
    for pat, pairs in _UNIQUE_SCALING_HOOKS:
        if pat.search(blob):
            kws.extend(pairs)
    return kws


def pick_pre_tree_unique_seed(
    game_data: GameData,
    economy: EconomySnapshot,
    main_gem: GemInfo,
    gear_plan: GearPlan,
    tier: BudgetTier,
    rng: Any,
    max_divines_override: float | None = None,
    exclude_names: set[str] | None = None,
) -> GearPlan:
    """Equip 1 budget-legal high-synergy / build-defining Unique BEFORE passive tree SA so the tree builds around it."""
    budget_cap = tier.max_divines if max_divines_override is None else min(tier.max_divines, max_divines_override)
    if tier.is_ssf or not tier.allow_uniques or tier.max_uniques <= 0 or budget_cap <= 0.0:
        return gear_plan
    slot_rare_savings = gear_plan.estimated_divines * 0.12
    effective_rem = max(0.0, budget_cap - gear_plan.estimated_divines) + slot_rare_savings
    if effective_rem <= 0.02:
        return gear_plan

    cands = rank_candidate_uniques(
        game_data=game_data,
        economy=economy,
        main_gem=main_gem,
        weapon_type=gear_plan.weapon_type,
        defense_profile=gear_plan.defense_profile,
        tier=tier,
        remaining_divines=effective_rem,
        limit=12,
        offense_profile=gear_plan.offense_profile,
    )
    excl = {n.lower() for n in (exclude_names or ())}
    cands = [c for c in cands if c.name.lower() not in excl]
    if not cands:
        return gear_plan

    # Favor build-defining scaling uniques (stat-stackers, quiver/ring multipliers, conversion/keystone uniques)
    build_defining = [
        c
        for c in cands
        if any(pat.search(c.pob_raw.lower()) for pat, _ in _UNIQUE_SCALING_HOOKS[:11])
    ]
    pool = build_defining[:6] if (build_defining and rng.random() < 0.70) else cands[:8]
    cand = rng.choice(pool)
    trial_div = max(0.0, gear_plan.estimated_divines - slot_rare_savings + cand.divine_price)
    if trial_div > budget_cap + 1e-6:
        return gear_plan

    new_items = list(gear_plan.items)
    new_uj = gear_plan.unique_jewel_raw
    if cand.slot == "Unique Jewel":
        new_uj = cand.pob_raw
    else:
        new_items = _replace_slot_item(gear_plan.items, cand.slot, cand.pob_raw)

    return GearPlan(
        items=new_items,
        estimated_divines=round(trial_div, 2),
        weapon_type=gear_plan.weapon_type,
        defense_profile=gear_plan.defense_profile,
        offense_profile=gear_plan.offense_profile,
        equipped_uniques=[
            {"name": cand.name, "slot": cand.slot, "base": cand.base, "divines": cand.divine_price}
        ],
        jewel_raw=gear_plan.jewel_raw,
        unique_jewel_raw=new_uj,
        anoint_notable=gear_plan.anoint_notable,
        character_runes=dict(gear_plan.character_runes),
    )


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

        # Quarterstaff vs caster Staff guard (check raw too in case base had a Variant header)
        if cat == "staff":
            is_qstaff_base = "quarterstaff" in base.lower() or "quarterstaff" in raw[:300].lower()
            if weapon_type == "Quarterstaff" and not is_qstaff_base:
                continue
            if weapon_type == "Staff" and is_qstaff_base:
                continue

        price = economy.price_of_unique(name, default_divines=3.0)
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
        # Boost build-defining stat-stacking & gear-multiplier uniques (e.g. HoWA, Pillar, Widowhail, Rathpith, Ingenuity)
        if any(pat.search(low) for pat, _ in _UNIQUE_SCALING_HOOKS[:11]):
            syn += 4.5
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


_ELE_RES_RE = re.compile(r"^\+(\d+)% to (Fire|Cold|Lightning) Resistance$")
_ATTR_MOD_RE = re.compile(r"^\+(\d+) to (Strength|Dexterity|Intelligence)$")


def rebalance_rare_suffixes(
    items: list[dict[str, str]],
    unique_slots: set[str],
    stats: BuildStats,
    target_ele_res: float = 75.0,
) -> tuple[list[dict[str, str]], bool]:
    """Honestly rebalance resistance & attribute suffixes across remaining RARE slots after equipping uniques.

    Strictly 1-for-1 swaps (never adds extra affixes, never raises roll values, never modifies Unique slots):
    - If an elemental resistance is below `target_ele_res` while another resistance is capped with spare rare
      suffix lines, swaps one `+X% to <Donor> Resistance` suffix on a remaining rare to `+<X>% to <Deficit> Resistance`.
    - If a Strength/Dexterity/Intelligence gem or gear requirement isn't met while another attribute has surplus,
      swaps one `+Y to <Surplus>` suffix on a remaining rare to `+Y to <Deficit>`.
    """
    out = [dict(it) for it in items]
    changed = False

    # Identify mutable rare slots (never Weapon Swap mirrors directly; sync swaps after)
    rare_indices = [
        idx
        for idx, it in enumerate(out)
        if it.get("slot") not in unique_slots
        and "Swap" not in str(it.get("slot", ""))
        and "Rarity: UNIQUE" not in str(it.get("raw", ""))
    ]

    # 1. Elemental resistance 1-for-1 suffix rebalancing
    res_map: dict[str, float] = {
        "Fire": float(stats.fire_res),
        "Cold": float(stats.cold_res),
        "Lightning": float(stats.lightning_res),
    }
    for _ in range(4):
        deficits = [(target_ele_res - v, elem) for elem, v in res_map.items() if v < target_ele_res - 0.5]
        if not deficits:
            break
        deficits.sort(reverse=True)
        _, need_elem = deficits[0]

        # Count how many rare lines each element holds to find a safe overcapped/abundant donor
        donor_lines: list[tuple[int, int, int, str, int]] = []  # (priority, item_idx, line_idx, donor_elem, val)
        elem_line_counts: dict[str, int] = {"Fire": 0, "Cold": 0, "Lightning": 0}
        for idx in rare_indices:
            lines = out[idx]["raw"].splitlines()
            for ln in lines:
                m = _ELE_RES_RE.match(ln.strip())
                if m:
                    elem_line_counts[m.group(2)] += 1

        for idx in rare_indices:
            lines = out[idx]["raw"].splitlines()
            existing_elems = {
                _ELE_RES_RE.match(ln.strip()).group(2)
                for ln in lines
                if _ELE_RES_RE.match(ln.strip())
            }
            if need_elem in existing_elems:
                # Never duplicate the same resistance affix twice on a single rare item!
                continue
            for lidx, ln in enumerate(lines):
                m = _ELE_RES_RE.match(ln.strip())
                if not m:
                    continue
                val = int(m.group(1))
                donor = m.group(2)
                if donor == need_elem:
                    continue
                # Only donate from an element that is currently capped with >= 2 rare lines (or clearly ahead of need)
                if res_map[donor] >= target_ele_res and elem_line_counts[donor] >= 2:
                    prio = elem_line_counts[donor] * 100 + int(res_map[donor])
                    donor_lines.append((prio, idx, lidx, donor, val))

        if not donor_lines:
            break
        donor_lines.sort(reverse=True)
        _, pick_idx, pick_lidx, donor_elem, val = donor_lines[0]
        lines = out[pick_idx]["raw"].splitlines()
        lines[pick_lidx] = f"+{val}% to {need_elem} Resistance"
        out[pick_idx]["raw"] = "\n".join(lines)
        res_map[need_elem] += val
        # Conservative estimate: donor only drops if we had few spare lines
        if elem_line_counts[donor_elem] <= 2:
            res_map[donor_elem] -= val * 0.5
        changed = True

    # 2. Attribute requirement 1-for-1 suffix rebalancing
    attr_have = {"Strength": float(stats.str_val), "Dexterity": float(stats.dex_val), "Intelligence": float(stats.int_val)}
    attr_req = {"Strength": float(stats.req_str), "Dexterity": float(stats.req_dex), "Intelligence": float(stats.req_int)}
    for _ in range(3):
        adef = [(attr_req[a] - attr_have[a], a) for a in attr_have if attr_req[a] > attr_have[a] + 0.5]
        if not adef:
            break
        adef.sort(reverse=True)
        _, need_attr = adef[0]
        swapped_attr = False
        for idx in rare_indices:
            lines = out[idx]["raw"].splitlines()
            existing_attrs = {
                _ATTR_MOD_RE.match(ln.strip()).group(2)
                for ln in lines
                if _ATTR_MOD_RE.match(ln.strip())
            }
            if need_attr in existing_attrs:
                continue
            for lidx, ln in enumerate(lines):
                m = _ATTR_MOD_RE.match(ln.strip())
                if not m:
                    continue
                val = int(m.group(1))
                donor = m.group(2)
                if donor != need_attr and (attr_have[donor] - attr_req[donor]) >= val + 10:
                    lines[lidx] = f"+{val} to {need_attr}"
                    out[idx]["raw"] = "\n".join(lines)
                    attr_have[need_attr] += val
                    attr_have[donor] -= val
                    changed = True
                    swapped_attr = True
                    break
            if swapped_attr:
                break
        if not swapped_attr:
            break

    # Keep Weapon Swap mirrors synchronized if Weapon 1 / Weapon 2 was modified
    if changed:
        by_slot = {it["slot"]: it["raw"] for it in out}
        for it in out:
            if it["slot"] == "Weapon 1 Swap" and "Weapon 1" in by_slot:
                it["raw"] = by_slot["Weapon 1"]
            elif it["slot"] == "Weapon 2 Swap" and "Weapon 2" in by_slot:
                it["raw"] = by_slot["Weapon 2"]

    return out, changed


def _needs_suffix_rebalance(stats: BuildStats, target_ele_res: float = 75.0) -> bool:
    return (
        stats.fire_res < target_ele_res - 0.5
        or stats.cold_res < target_ele_res - 0.5
        or stats.lightning_res < target_ele_res - 0.5
        or stats.req_str > stats.str_val + 0.5
        or stats.req_dex > stats.dex_val + 0.5
        or stats.req_int > stats.int_val + 0.5
    )


def rebalance_spec_for_uniques(
    worker: PoBWorker,
    spec: dict[str, Any],
    ev: EvaluationResult,
    unique_slots: set[str],
    target_ele_res: float = 75.0,
) -> tuple[dict[str, Any], EvaluationResult]:
    """If an evaluated spec with uniques has a res/attr deficit, run 1 honest rare-suffix rebalance pass."""
    if not ev.ok or not unique_slots or not _needs_suffix_rebalance(ev.stats, target_ele_res):
        return spec, ev
    rebal_items, changed = rebalance_rare_suffixes(spec.get("items") or [], unique_slots, ev.stats, target_ele_res)
    if not changed:
        return spec, ev
    new_spec = dict(spec)
    new_spec["items"] = rebal_items
    ev2 = worker.evaluate_spec(new_spec)
    if ev2.ok:
        return new_spec, ev2
    return spec, ev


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
        if _needs_suffix_rebalance(ev.stats, tier.target_min_ele_res):
            rb_items, rb_changed = rebalance_rare_suffixes(
                trial_gear.items, used_slots | {cand.slot}, ev.stats, tier.target_min_ele_res
            )
            if rb_changed:
                trial_gear.items = rb_items
                spec_rb = build_spec_fn(
                    cls, asc, tier.character_level, main_gem, supports, spirit_gems, trial_gear,
                    nodes, attribute_choices, tier.gem_level, tier.gem_quality, cfg,
                    utility_groups=utility_groups,
                )
                ev_rb = worker.evaluate_spec(spec_rb)
                if ev_rb.ok:
                    ev = ev_rb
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
        if _needs_suffix_rebalance(ev.stats, tier.target_min_ele_res):
            rb_items, rb_changed = rebalance_rare_suffixes(
                trial_gear.items, used_slots | {cand.slot}, ev.stats, tier.target_min_ele_res
            )
            if rb_changed:
                trial_gear.items = rb_items
                spec_rb = build_spec_fn(
                    cls, asc, tier.character_level, main_gem, supports, spirit_gems, trial_gear,
                    nodes, attribute_choices, tier.gem_level, tier.gem_quality, cfg,
                    utility_groups=utility_groups,
                )
                ev_rb = worker.evaluate_spec(spec_rb)
                if ev_rb.ok:
                    ev = ev_rb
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
                    if _needs_suffix_rebalance(p_ev.stats, tier.target_min_ele_res):
                        rb_items, rb_changed = rebalance_rare_suffixes(
                            p_gear.items, used_slots | {c1.slot, c2.slot}, p_ev.stats, tier.target_min_ele_res
                        )
                        if rb_changed:
                            p_gear.items = rb_items
                            p_spec_rb = build_spec_fn(
                                cls, asc, tier.character_level, main_gem, supports, spirit_gems, p_gear,
                                nodes, attribute_choices, tier.gem_level, tier.gem_quality, cfg,
                                utility_groups=utility_groups,
                            )
                            p_ev_rb = worker.evaluate_spec(p_spec_rb)
                            if p_ev_rb.ok:
                                p_ev = p_ev_rb
                    p_sc = score_evaluation(p_ev, tier, main_gem, p_gear.estimated_divines, playstyle=playstyle)
                    if p_sc.overall >= best_score.overall + min_score_gain * 1.25:
                        cur_gear, best_eval, best_score = p_gear, p_ev, p_sc
                        used_slots.update((c1.slot, c2.slot))
                        return cur_gear, best_eval, best_score

    return cur_gear, best_eval, best_score
