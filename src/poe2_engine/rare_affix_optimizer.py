"""Live PoB2 Marginal Rare Affix Optimizer (Powered by `ENGINE_SCORE_MODS` / `GetMiscCalculator()`).

Eliminates reliance on fixed rare gear templates by pricing legal PoE2 `ModItem.lua`
prefixes and suffixes directly against the live build in ~150ms, then upgrading rare
`Jewel`, `Ring 1`, `Ring 2`, `Amulet`, and `Gloves` explicit slots while strictly
enforcing `3P / 3S` (and `2P / 2S` jewel) caps, resistance caps, and live PoB2 verification.
"""

from __future__ import annotations

import copy
import re
import time
from dataclasses import dataclass, field
from itertools import combinations
from typing import Any

from poe2_engine.config import BudgetTier
from poe2_engine.data_extractor import GemInfo
from poe2_engine.gear import GearPlan
from poe2_engine.pob_runtime import EvaluationResult, PoBWorker
from poe2_engine.rare_legality import JEWEL_TAGS, closest, fitted, is_legal, jewel_pool, join, one_tier_lower, parse
from poe2_engine.scoring import BuildScore, normalize_playstyle, score_evaluation
from poe2_engine.spatial_jewels import current_radius


@dataclass
class RareAffixResult:
    """Result of live marginal rare affix optimization."""

    spec: dict[str, Any]
    evaluation: EvaluationResult
    score: BuildScore
    improved: bool
    swapped_slots: list[str] = field(default_factory=list)
    elapsed_seconds: float = 0.0
    score_ms: int = 0


NUMBER = re.compile(r"\d+(?:\.\d+)?")

# Tier roll scale factors (strictly within legal PoE2 ModItem.lua caps!)
_TIER_SCALE: dict[str, float] = {
    "endgame": 0.78,
    "mid": 0.58,
    "mid_game": 0.58,
    "starter": 0.44,
    "league_start": 0.44,
    "ssf": 0.47,
    "super_budget": 0.34,
}
# A jewel has one tier for each line, so there is no lower one to buy. Attributes and Spirit keep their rolls as in gear.py.
_KEPT_SCALE: dict[str, float] = {
    "endgame": 1.00,
    "mid": 0.78,
    "mid_game": 0.78,
    "starter": 0.58,
    "league_start": 0.58,
    "ssf": 0.62,
}


RARE_ROLLS = 2  # which roll tables made the rare items of a saved loadout. Without a mark it was the first


def _scaled_jewel_pools(tier_name: str, base: str = "") -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Prefixes and suffixes `(family, line)` a rare jewel can roll in this patch, on one base or on any of the three."""
    scale = _KEPT_SCALE.get(tier_name.lower(), 0.85)
    pools = [jewel_pool(name, scale) for name in ([base] if base else JEWEL_TAGS)]
    return tuple(list(dict.fromkeys(row for pool in pools for row in pool[side])) for side in (0, 1))


def _in_tiers(pool: list[tuple[str, str]], base_type: str) -> list[tuple[str, str]]:
    """The hand-made targets below, moved onto the nearest roll that one tier really has."""
    return [(family, closest(line, base_type.lower(), base_type)) for family, line in pool]


def _scaled_ring_prefix_pool(tier_name: str) -> list[tuple[str, str]]:
    """Legal PoE2 Ring offensive/utility prefix pool (capped to ModItem.lua T1 rolls)."""
    s = _TIER_SCALE.get(tier_name.lower(), 0.85)
    iv = lambda hi: max(2, int(round(hi * s)))
    return _in_tiers([
        ("flat_phys", f"Adds {iv(14)} to {iv(26)} Physical Damage to Attacks"),
        ("flat_fire", f"Adds {iv(26)} to {iv(41)} Fire Damage to Attacks"),
        ("flat_cold", f"Adds {iv(22)} to {iv(34)} Cold Damage to Attacks"),
        ("flat_light", f"Adds {iv(3)} to {iv(64)} Lightning Damage to Attacks"),
        ("fire_pct", f"{iv(34)}% increased Fire Damage"),
        ("cold_pct", f"{iv(34)}% increased Cold Damage"),
        ("light_pct", f"{iv(34)}% increased Lightning Damage"),
        ("chaos_pct", f"{iv(28)}% increased Chaos Damage"),
        ("life", f"+{iv(115)} to maximum Life"),
        ("mana", f"+{iv(150)} to maximum Mana"),
        ("evasion", f"+{iv(220)} to Evasion Rating"),
    ], "Ring")


def _scaled_ring_suffix_pool(tier_name: str) -> list[tuple[str, str]]:
    """Legal PoE2 Ring non-resist offensive/attribute suffix pool."""
    s, k = (table.get(tier_name.lower(), 0.85) for table in (_TIER_SCALE, _KEPT_SCALE))
    iv = lambda hi, s=s: max(2, int(round(hi * s)))
    return _in_tiers([
        ("cast_spd", f"{iv(14)}% increased Cast Speed"),
        ("str", f"+{iv(29, k)} to Strength"),
        ("dex", f"+{iv(29, k)} to Dexterity"),
        ("int", f"+{iv(29, k)} to Intelligence"),
        ("all_attr", f"+{iv(16, k)} to all Attributes"),
        ("mana_regen", f"{iv(45)}% increased Mana Regeneration Rate"),
        ("accuracy", f"+{iv(290)} to Accuracy Rating"),
    ], "Ring")


def _scaled_amulet_pools(tier_name: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Legal PoE2 Amulet prefix & non-resist suffix pools."""
    s, k = (table.get(tier_name.lower(), 0.85) for table in (_TIER_SCALE, _KEPT_SCALE))
    iv = lambda hi, s=s: max(2, int(round(hi * s)))
    prefixes = [
        ("spell_dmg", f"{iv(38)}% increased Spell Damage"),
        ("es_pct", f"{iv(42)}% increased maximum Energy Shield"),
        ("ev_pct", f"{iv(42)}% increased Evasion Rating"),
        ("arm_pct", f"{iv(42)}% increased Armour"),
        ("life", f"+{iv(120)} to maximum Life"),
        ("mana", f"+{iv(150)} to maximum Mana"),
        ("spirit", f"+{iv(44, k)} to Spirit"),
    ]
    suffixes = [
        ("crit_chance", f"{iv(32)}% increased Critical Hit Chance"),
        ("crit_dmg", f"{iv(34)}% increased Critical Damage Bonus"),
        ("cast_spd", f"{iv(16)}% increased Cast Speed"),
        ("all_attr", f"+{iv(20, k)} to all Attributes"),
        ("str", f"+{iv(29, k)} to Strength"),
        ("dex", f"+{iv(29, k)} to Dexterity"),
        ("int", f"+{iv(29, k)} to Intelligence"),
        ("mana_regen", f"{iv(50)}% increased Mana Regeneration Rate"),
    ]
    return _in_tiers(prefixes, "Amulet"), _in_tiers(suffixes, "Amulet")


def _bases(game_data=None) -> dict[str, dict[str, Any]]:
    if game_data is None:
        from poe2_engine.data_extractor import load_game_data
        game_data = load_game_data(auto_extract=False)
    return {b["name"]: b for b in game_data.bases if not b.get("hidden")}


def _filled(base: dict[str, Any] | None, kept: list[str], wanted: list[str], size: int) -> list[str]:
    """`kept` plus the first of `wanted` that still fit on one real item: three prefixes, three suffixes, no group twice."""
    lines = list(kept)
    for line in wanted:
        if len(lines) >= size:
            break
        if line not in lines and base is not None and is_legal(base, [*lines, line]):
            lines.append(line)
    return lines


def _best_jewels(tier_name, pick, value) -> list[tuple[float, str]]:
    """The best jewel of each base with what its lines are worth, best first."""
    out = []
    for base in JEWEL_TAGS:
        prefixes, suffixes = _scaled_jewel_pools(tier_name, base)
        lines = pick(prefixes, 2) + pick(suffixes, 2)
        if lines:
            out.append((sum(value[line] for line in lines), "\n".join(
                ["Rarity: RARE", "Engine Jewel", base, "Quality: 0", "LevelReq: 0", "Implicits: 0", *lines])))
    return sorted(out, reverse=True)


def _jewels_that_keep(base, raw, pick, tier_name) -> list[str]:
    """Every jewel that keeps as many lines of `raw` as one jewel can carry, with the best others in the free places."""
    header, lines = parse(raw)
    lines = [fit for line in lines for fit in fitted(base, [line])]
    prefixes, suffixes = _scaled_jewel_pools(tier_name, header[2])
    wanted = pick(prefixes, 6) + pick(suffixes, 6)
    for drop in range(len(lines)):
        kept = [k for k in combinations(lines, len(lines) - drop) if is_legal(base, k)]
        if kept:
            return [join(header, _filled(base, list(k), wanted, 4)) for k in kept]
    return []


def _is_protected_line(line: str, protect_attrs: bool = True) -> bool:
    """Protect structural headers, implicits, enchants, runes, anoints, resists, attributes, and +Skill Levels."""
    low = line.strip().lower()
    if not low:
        return True
    if low.startswith((
        "rarity:", "quality:", "levelreq:", "implicits:", "sockets:", "item level:",
        "catalyst:", "catalystquality:", "{", "allocates ", "corrupted", "limited to:",
    )):
        return True
    if any(k in low for k in (
        "resistance", "to level of all", "movement speed", "to spirit", "maximum life",
        "maximum energy shield", "armour", "evasion rating", "energy shield",
    )):
        return True
    if protect_attrs and any(k in low for k in ("to all attributes", "to strength", "to dexterity", "to intelligence")):
        return True
    return False


def _parse_rare_item_sections(raw: str) -> tuple[list[str], list[str]] | None:
    """Split a rare item raw block into `(header_plus_implicits, explicit_mod_lines)`."""
    lines = [ln.rstrip() for ln in raw.splitlines() if ln.strip()]
    if not lines or not lines[0].lower().startswith("rarity: rare"):
        return None
    imp_idx = -1
    imp_cnt = 0
    for i, ln in enumerate(lines):
        if ln.lower().startswith("implicits:"):
            imp_idx = i
            try:
                imp_cnt = int(ln.split(":", 1)[1].strip())
            except ValueError:
                imp_cnt = 0
            break
    if imp_idx < 0:
        return None
    split_at = min(len(lines), imp_idx + 1 + imp_cnt)
    header = lines[:split_at]
    explicits = lines[split_at:]
    # Keep leading enchant/rune/anoint lines in header
    while explicits and (explicits[0].startswith("{") or explicits[0].lower().startswith("allocates ")):
        header.append(explicits.pop(0))
    return header, explicits


def _scalar_mod_score(
    vec: list[float],
    eval_result: EvaluationResult,
    tier: BudgetTier,
    playstyle: str,
) -> float:
    ps = normalize_playstyle(playstyle)
    st = eval_result.stats
    if ps == "softcore":
        w_dps, w_def = 1.00, 0.22
    elif ps == "hardcore":
        w_dps, w_def = 0.45, 1.15
    else:
        w_dps, w_def = 0.72, 0.58

    d_dps = max(-0.4, min(0.5, float(vec[0])))
    d_ehp = max(-0.4, min(0.5, float(vec[1])))
    d_phys = max(-0.4, min(0.5, float(vec[2])))
    d_ele = max(-0.4, min(0.5, float(vec[3])))
    d_sp = max(0.0, min(60.0, float(vec[4])))
    d_mr = max(-20.0, min(80.0, float(vec[5])))

    ehp_mult = 1.45 if st.total_ehp < tier.target_min_ehp else 0.85
    mana_drain = st.effective_mana_drain_per_sec(max(0.5, st.speed))
    w_mana = 0.0025 if (mana_drain > 1.0 and st.mana_regen < mana_drain * 0.85) else 0.0001
    w_sp = 0.0022 if st.spirit_unreserved < 30 else 0.0008

    return w_dps * d_dps + w_def * (0.45 * ehp_mult * d_ehp + 0.30 * d_phys + 0.25 * d_ele) + w_sp * d_sp + w_mana * d_mr


def optimize_rare_affixes_live(
    worker: PoBWorker,
    spec: dict[str, Any],
    base_eval: EvaluationResult,
    tier: BudgetTier,
    main_gem: GemInfo,
    estimated_divines: float,
    playstyle: str = "balanced",
    combo_rotation_mult: float = 1.0,
    gear_plan: GearPlan | None = None,
    game_data: Any = None,
) -> RareAffixResult:
    """Optimize rare Jewel, Ring, and Amulet non-resist affixes directly against live PoB2 math.

    Calls `worker.score_candidate_mods()` ONCE (~150ms), builds an upgraded rare-affix spec
    strictly respecting `3P/3S` (`2P/2S` jewel) and resistance caps, verifies via live PoB2,
    and commits ONLY if real `score_evaluation` strictly improves without breaking res/attrs!
    """
    t0 = time.perf_counter()
    base_score = score_evaluation(
        base_eval, tier, main_gem, estimated_divines,
        combo_rotation_mult=combo_rotation_mult, playstyle=playstyle,
    )
    if not base_eval.ok:
        return RareAffixResult(spec=spec, evaluation=base_eval, score=base_score, improved=False)

    t_name = tier.rare_tier
    j_pre, j_suf = _scaled_jewel_pools(t_name)
    r_pre = _scaled_ring_prefix_pool(t_name)
    r_suf = _scaled_ring_suffix_pool(t_name)
    a_pre, a_suf = _scaled_amulet_pools(t_name)

    all_mod_lines = list(dict.fromkeys(
        [m for _, m in j_pre]
        + [m for _, m in j_suf]
        + [m for _, m in r_pre]
        + [m for _, m in r_suf]
        + [m for _, m in a_pre]
        + [m for _, m in a_suf]
    ))

    scored = worker.score_candidate_mods(all_mod_lines)
    if not scored.get("ok"):
        return RareAffixResult(
            spec=spec, evaluation=base_eval, score=base_score, improved=False,
            elapsed_seconds=round(time.perf_counter() - t0, 3),
        )
    raw_vecs = scored.get("scores", {})
    if not isinstance(raw_vecs, dict):
        raw_vecs = {}
    mod_val = {
        line: _scalar_mod_score(vec, base_eval, tier, playstyle)
        for line, vec in raw_vecs.items()
        if isinstance(vec, list) and len(vec) >= 6
    }

    def _pick_top(pool: list[tuple[str, str]], k: int, avoid_lines: set[str] | None = None) -> list[str]:
        avoid = {a.lower() for a in (avoid_lines or set())}
        ranked = sorted(pool, key=lambda pair: mod_val.get(pair[1], -1e9), reverse=True)
        chosen: list[str] = []
        used_fam: set[str] = set()
        for fam, line in ranked:
            if fam in used_fam or line.lower() in avoid:
                continue
            if mod_val.get(line, 0.0) <= 0.0005:
                continue
            chosen.append(line)
            used_fam.add(fam)
            if len(chosen) >= k:
                break
        return chosen

    # Try Jewel optimization first, then Ring/Amulet optimization independently so one
    # neutral slot never blocks a genuine upgrade on another slot!
    best_spec = spec
    best_eval = base_eval
    best_score = base_score
    swapped: list[str] = []
    st0 = base_eval.stats
    min_res0 = min(st0.fire_res, st0.cold_res, st0.lightning_res)
    short0 = max(0, st0.req_str - st0.str_val) + max(0, st0.req_dex - st0.dex_val) + max(0, st0.req_int - st0.int_val)
    tight_attrs = (
        (st0.str_val - st0.req_str) < 28
        or (st0.dex_val - st0.req_dex) < 28
        or (st0.int_val - st0.req_int) < 28
    )

    def _accept_if_better(cand_spec: dict[str, Any], label_slots: list[str]) -> bool:
        nonlocal best_spec, best_eval, best_score
        ev_c = worker.evaluate_spec(cand_spec)
        if not ev_c.ok:
            return False
        st1 = ev_c.stats
        min_res1 = min(st1.fire_res, st1.cold_res, st1.lightning_res)
        short1 = max(0, st1.req_str - st1.str_val) + max(0, st1.req_dex - st1.dex_val) + max(0, st1.req_int - st1.int_val)
        if min_res1 < min(tier.target_min_ele_res, min_res0) - 0.5 or short1 > short0:
            return False
        sc_c = score_evaluation(
            ev_c, tier, main_gem, estimated_divines,
            combo_rotation_mult=combo_rotation_mult, playstyle=playstyle,
        )
        if sc_c.overall > best_score.overall + 0.05:
            best_spec = cand_spec
            best_eval = ev_c
            best_score = sc_c
            swapped.extend(label_slots)
            return True
        return False

    # 1. Rare jewel: the best two prefixes and two suffixes that one base can roll together.
    jewel_key = "jewelTemplate" if "jewelTemplate" in best_spec else "jewelRaw"
    if best_spec.get(jewel_key) and "rarity: rare" in str(best_spec[jewel_key]).lower():
        for _, new_jewel in _best_jewels(t_name, _pick_top, mod_val)[:2]:
            if new_jewel != best_spec[jewel_key]:
                _accept_if_better(dict(copy.deepcopy(best_spec), **{jewel_key: new_jewel}), ["Jewel"])

    # 2. Optimize Rare Rings & Amulet (preserving resists, +Skill Levels, and tight attributes!)
    top_rp = _pick_top(r_pre, 3)
    top_rs = _pick_top(r_suf, 2)
    top_ap = _pick_top(a_pre, 2)
    top_as = _pick_top(a_suf, 2)

    cand_acc = copy.deepcopy(best_spec)
    acc_changed: list[str] = []
    bases = _bases(game_data)
    for it in cand_acc.get("items", []):
        slot = str(it.get("slot", ""))
        raw = str(it.get("raw", ""))
        parsed = _parse_rare_item_sections(raw)
        if parsed is None:
            continue
        header, explicits = parsed
        if slot in ("Ring 1", "Ring 2", "Ring 3") and (top_rp or top_rs):
            kept = [ln for ln in explicits if _is_protected_line(ln, protect_attrs=tight_attrs)]
            new_exp = _filled(bases.get(header[2]), kept, [*top_rp[:3], *top_rs[:2], *explicits], min(6, len(explicits)))
            if len(new_exp) == len(explicits) and set(new_exp) != set(explicits):
                it["raw"] = "\n".join(header + new_exp)
                acc_changed.append(slot)
        elif slot == "Amulet" and (top_ap or top_as):
            kept = [ln for ln in explicits if _is_protected_line(ln, protect_attrs=tight_attrs)]
            new_exp = _filled(bases.get(header[2]), kept, [*top_as[:2], *top_ap[:2], *explicits], min(6, len(explicits)))
            if len(new_exp) == len(explicits) and set(new_exp) != set(explicits):
                it["raw"] = "\n".join(header + new_exp)
                acc_changed.append(slot)
    if acc_changed:
        _accept_if_better(cand_acc, acc_changed)

    if swapped:
        if gear_plan is not None:
            if "Jewel" in swapped and best_spec.get(jewel_key):
                gear_plan.jewel_raw = str(best_spec[jewel_key])
            gear_plan.items = list(best_spec.get("items") or gear_plan.items)
        return RareAffixResult(
            spec=best_spec, evaluation=best_eval, score=best_score, improved=True,
            swapped_slots=swapped,
            elapsed_seconds=round(time.perf_counter() - t0, 3),
            score_ms=int(scored.get("elapsedMs", 0)),
        )

    return RareAffixResult(
        spec=spec, evaluation=base_eval, score=base_score, improved=False,
        elapsed_seconds=round(time.perf_counter() - t0, 3),
        score_ms=int(scored.get("elapsedMs", 0)),
    )


def repair_saved_rares(worker, game_data, spec, tier, playstyle, main_gem, keep_jewel=False) -> tuple[dict[str, Any], list[str]]:
    """Make every generated item of a saved loadout one that can exist, and use the lines this frees.

    Until rules v3.17 the search put four or five prefixes on rings and rolls on jewels that the patch does not have.
    Returns the loadout and the slots that changed. A loadout without such an item comes back as it is. The jewel is the
    best new one, or with `keep_jewel` one that keeps as many of its lines as it can.
    Loadouts without the mark `rareRolls` come from before the budgets rolled one step lower, so their items follow once.
    """
    bases = _bases(game_data)
    out = dict(spec, items=[dict(item) for item in spec["items"]])
    size: dict[str, int] = {}
    lowered: list[str] = []
    for item in out["items"]:
        parsed = parse(item.get("raw"))
        base = bases.get(parsed[0][2]) if parsed else None
        if base and not is_legal(base, parsed[1]):
            size[item["slot"]] = len(parsed[1])
            item["raw"] = join(parsed[0], fitted(base, parsed[1]))
        if base and spec.get("rareRolls") != RARE_ROLLS and "jewel" not in base["tags"]:
            header, lines = parse(item["raw"])
            lower = one_tier_lower(base, lines)
            if lower != lines:
                item["raw"] = join(header, lower)
                lowered.append(item["slot"])
    out["rareRolls"] = RARE_ROLLS
    parsed = parse(out.get("jewelTemplate"))
    jewel = bool(parsed) and not is_legal(bases[parsed[0][2]], parsed[1])
    if jewel:
        out["jewelTemplate"] = join(parsed[0], fitted(bases[parsed[0][2]], parsed[1]))
    unique = out.get("uniqueJewel") or ""
    out_of_date = current_radius(unique) != unique
    if out_of_date:
        out["uniqueJewel"] = current_radius(unique)
    changed = [*size, *(s for s in lowered if s not in size), *(["Jewel"] if jewel else []),
               *(["Unique Jewel"] if out_of_date else [])]
    if not (size or jewel or out_of_date):
        return out, changed

    ev = worker.evaluate_spec(out)
    if not ev.ok:
        return out, changed  # the caller's own check reports the failure
    name, st = tier.rare_tier, ev.stats
    pools = {"Ring": (_scaled_ring_prefix_pool(name), _scaled_ring_suffix_pool(name)), "Amulet": _scaled_amulet_pools(name)}
    lines = {line for pool in (*pools.values(), *(_scaled_jewel_pools(name, base) for base in JEWEL_TAGS))
             for side in pool for _, line in side}
    vectors = worker.score_candidate_mods(sorted(lines)).get("scores") or {}
    value = {line: _scalar_mod_score(vec, ev, tier, playstyle) for line, vec in vectors.items()
             if isinstance(vec, list) and len(vec) >= 6}

    def pick(pool, count):
        ranked = sorted((row for row in pool if value.get(row[1], 0) > .0005), key=lambda row: -value[row[1]])
        return [line for _, line in ranked[:count]]

    short = {"Strength": st.req_str - st.str_val, "Dexterity": st.req_dex - st.dex_val,
             "Intelligence": st.req_int - st.int_val}
    for item in out["items"]:
        slot = item["slot"]
        kind = slot.split()[0]
        if slot not in size or kind not in pools:
            continue
        header, kept = parse(item["raw"])
        prefixes, suffixes = pools[kind]
        needed = [line for name_ in sorted(short, key=short.get, reverse=True) if short[name_] > 0
                  for _, line in suffixes if line.endswith(" to " + name_)]
        # A free slot is a prefix or a suffix. Trying the best of both in order of value settles which.
        ranked = sorted({*pick(prefixes, 6), *pick(suffixes, 6)}, key=lambda line: (-value[line], line))
        new = _filled(bases[header[2]], kept, [*needed, *ranked], size[slot])
        for line in new[len(kept):]:
            for name_ in short:
                if line.endswith(" to " + name_):
                    short[name_] -= float(NUMBER.search(line)[0])
        item["raw"] = join(header, new)
    if jewel:
        # The value of a line knows nothing of a threshold such as the recovery that a hardcore build must reach.
        from poe2_engine.sim import run_deterministic_hc_stress_test

        def worth(raw):
            trial = worker.evaluate_spec({**out, "jewelTemplate": raw})
            if not trial.ok:
                return False, float("-inf")
            safe = playstyle != "hardcore" or run_deterministic_hc_stress_test(trial.stats, main_gem, tier_name=tier.name).passed
            return safe, score_evaluation(trial, tier, main_gem, 0.0, playstyle=playstyle).overall

        if keep_jewel:
            choices = _jewels_that_keep(bases[parsed[0][2]], join(*parsed), pick, name)
        else:
            choices = [raw for _, raw in _best_jewels(name, pick, value)[:1]]
        if choices:
            out["jewelTemplate"] = max(choices, key=worth) if len(choices) > 1 else choices[0]
    if out_of_date and out.get("jewelTemplate"):
        # Its socket may now hold too few notables. Then an ordinary jewel is worth more there.
        plain = {k: v for k, v in out.items() if k not in ("uniqueJewel", "uniqueJewelSocketNodeId")}
        priced = [worker.evaluate_spec(trial) for trial in (out, plain)]
        kept, swapped = (score_evaluation(e, tier, main_gem, 0.0, playstyle=playstyle).overall if e.ok else float("-inf")
                         for e in priced)
        if swapped > kept:
            out = plain
    return out, changed
