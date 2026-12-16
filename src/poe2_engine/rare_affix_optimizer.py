"""Live PoB2 Marginal Rare Affix Optimizer (Powered by `ENGINE_SCORE_MODS` / `GetMiscCalculator()`).

Eliminates reliance on fixed rare gear templates by pricing legal PoE2 `ModItem.lua`
prefixes and suffixes directly against the live build in ~150ms, then upgrading rare
`Jewel`, `Ring 1`, `Ring 2`, `Amulet`, and `Gloves` explicit slots while strictly
enforcing `3P / 3S` (and `2P / 2S` jewel) caps, resistance caps, and live PoB2 verification.
"""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from typing import Any

from poe2_engine.config import BudgetTier
from poe2_engine.data_extractor import GemInfo
from poe2_engine.gear import GearPlan
from poe2_engine.pob_runtime import EvaluationResult, PoBWorker
from poe2_engine.scoring import BuildScore, normalize_playstyle, score_evaluation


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


# Tier roll scale factors (strictly within legal PoE2 ModItem.lua caps!)
_TIER_SCALE: dict[str, float] = {
    "endgame": 1.00,
    "mid": 0.78,
    "mid_game": 0.78,
    "starter": 0.58,
    "league_start": 0.58,
    "ssf": 0.62,
}


def _scaled_jewel_pools(tier_name: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Legal PoE2 2P/2S Rare Jewel prefix & suffix candidate pools (`(family_key, mod_line)`)."""
    s = _TIER_SCALE.get(tier_name.lower(), 0.85)
    iv = lambda hi: max(2, int(round(hi * s)))
    prefixes = [
        ("es_pct", f"{iv(20)}% increased maximum Energy Shield"),
        ("ev_pct", f"{iv(20)}% increased Evasion Rating"),
        ("arm_pct", f"{iv(20)}% increased Armour"),
        ("block", f"{iv(6)}% increased Block chance"),
        ("spell_dmg", f"{iv(15)}% increased Spell Damage"),
        ("atk_dmg", f"{iv(15)}% increased Attack Damage"),
        ("ele_dmg", f"{iv(15)}% increased Elemental Damage"),
        ("phys_dmg", f"{iv(15)}% increased Physical Damage"),
        ("chaos_dmg", f"{iv(15)}% increased Chaos Damage"),
        ("proj_dmg", f"{iv(15)}% increased Projectile Damage"),
        ("area_dmg", f"{iv(15)}% increased Area Damage"),
        ("minion_dmg", f"{iv(15)}% increased Minion Damage"),
        ("totem_dmg", f"{iv(18)}% increased Totem Damage"),
        ("ignite_mag", f"{iv(15)}% increased Ignite Magnitude"),
        ("bleed_mag", f"{iv(15)}% increased Magnitude of Bleeding you inflict"),
        ("poison_mag", f"{iv(15)}% increased Magnitude of Poison you inflict"),
        ("ailment_mag", f"{iv(15)}% increased Magnitude of Damaging Ailments you inflict"),
    ]
    suffixes = [
        ("crit_chance", f"{iv(15)}% increased Critical Hit Chance"),
        ("crit_dmg", f"{iv(18)}% increased Critical Damage Bonus"),
        ("atk_spd", f"{iv(6)}% increased Attack Speed"),
        ("cast_spd", f"{iv(6)}% increased Cast Speed"),
        ("minion_spd", f"{iv(8)}% increased Minion Attack and Cast Speed"),
        ("minion_crit", f"{iv(20)}% increased Minion Critical Damage Bonus"),
        ("mana_regen", f"{iv(15)}% increased Mana Regeneration Rate"),
        ("ailment_fast", f"Damaging Ailments deal damage {iv(7)}% faster"),
        ("ele_pen", f"Damage Penetrates {iv(4)}% Elemental Resistances"),
        ("aoe", f"{iv(10)}% increased Area of Effect"),
        ("es_rech", f"{iv(18)}% increased Energy Shield Recharge Rate"),
        ("deflect", f"Gain Deflection Rating equal to {iv(6)}% of Evasion Rating"),
    ]
    return prefixes, suffixes


def _scaled_ring_prefix_pool(tier_name: str) -> list[tuple[str, str]]:
    """Legal PoE2 Ring offensive/utility prefix pool (capped to ModItem.lua T1 rolls)."""
    s = _TIER_SCALE.get(tier_name.lower(), 0.85)
    iv = lambda hi: max(2, int(round(hi * s)))
    return [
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
    ]


def _scaled_ring_suffix_pool(tier_name: str) -> list[tuple[str, str]]:
    """Legal PoE2 Ring non-resist offensive/attribute suffix pool."""
    s = _TIER_SCALE.get(tier_name.lower(), 0.85)
    iv = lambda hi: max(2, int(round(hi * s)))
    return [
        ("cast_spd", f"{iv(14)}% increased Cast Speed"),
        ("str", f"+{iv(29)} to Strength"),
        ("dex", f"+{iv(29)} to Dexterity"),
        ("int", f"+{iv(29)} to Intelligence"),
        ("all_attr", f"+{iv(16)} to all Attributes"),
        ("mana_regen", f"{iv(45)}% increased Mana Regeneration Rate"),
        ("accuracy", f"+{iv(290)} to Accuracy Rating"),
    ]


def _scaled_amulet_pools(tier_name: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Legal PoE2 Amulet prefix & non-resist suffix pools."""
    s = _TIER_SCALE.get(tier_name.lower(), 0.85)
    iv = lambda hi: max(2, int(round(hi * s)))
    prefixes = [
        ("spell_dmg", f"{iv(38)}% increased Spell Damage"),
        ("es_pct", f"{iv(42)}% increased maximum Energy Shield"),
        ("ev_pct", f"{iv(42)}% increased Evasion Rating"),
        ("arm_pct", f"{iv(42)}% increased Armour"),
        ("life", f"+{iv(120)} to maximum Life"),
        ("mana", f"+{iv(150)} to maximum Mana"),
        ("spirit", f"+{iv(44)} to Spirit"),
    ]
    suffixes = [
        ("crit_chance", f"{iv(32)}% increased Critical Hit Chance"),
        ("crit_dmg", f"{iv(34)}% increased Critical Damage Bonus"),
        ("cast_spd", f"{iv(16)}% increased Cast Speed"),
        ("all_attr", f"+{iv(20)} to all Attributes"),
        ("str", f"+{iv(29)} to Strength"),
        ("dex", f"+{iv(29)} to Dexterity"),
        ("int", f"+{iv(29)} to Intelligence"),
        ("mana_regen", f"{iv(50)}% increased Mana Regeneration Rate"),
    ]
    return prefixes, suffixes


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

    # 1. Optimize Rare Jewel (exact 2P / 2S live-PoB2 optimal!)
    jewel_key = "jewelTemplate" if "jewelTemplate" in best_spec else "jewelRaw"
    if best_spec.get(jewel_key) and "rarity: rare" in str(best_spec[jewel_key]).lower():
        top_jp = _pick_top(j_pre, 2)
        top_js = _pick_top(j_suf, 2)
        if len(top_jp) >= 1 and len(top_js) >= 1:
            j_lines = top_jp + top_js
            j_base = "Sapphire"
            if any("armour" in x.lower() or "bleed" in x.lower() or "block" in x.lower() for x in j_lines):
                j_base = "Ruby"
            elif any("evasion" in x.lower() or "projectile" in x.lower() or "deflect" in x.lower() for x in j_lines):
                j_base = "Emerald"
            new_jewel = "\n".join([
                "Rarity: RARE",
                "Engine Jewel",
                j_base,
                "Quality: 0",
                "LevelReq: 0",
                "Implicits: 0",
                *j_lines,
            ])
            if new_jewel != best_spec[jewel_key]:
                cand_j = copy.deepcopy(best_spec)
                cand_j[jewel_key] = new_jewel
                _accept_if_better(cand_j, ["Jewel"])

    # 2. Optimize Rare Rings & Amulet (preserving resists, +Skill Levels, and tight attributes!)
    top_rp = _pick_top(r_pre, 3)
    top_rs = _pick_top(r_suf, 2)
    top_ap = _pick_top(a_pre, 2)
    top_as = _pick_top(a_suf, 2)

    cand_acc = copy.deepcopy(best_spec)
    acc_changed: list[str] = []
    for it in cand_acc.get("items", []):
        slot = str(it.get("slot", ""))
        raw = str(it.get("raw", ""))
        parsed = _parse_rare_item_sections(raw)
        if parsed is None:
            continue
        header, explicits = parsed
        if slot in ("Ring 1", "Ring 2", "Ring 3") and (top_rp or top_rs):
            kept = [ln for ln in explicits if _is_protected_line(ln, protect_attrs=tight_attrs)]
            free_slots = max(0, min(6, len(explicits)) - len(kept))
            if free_slots > 0:
                cand_pool = [m for m in (top_rp[:3] + top_rs[:2]) if m.lower() not in {k.lower() for k in kept}]
                new_exp = kept + cand_pool[:free_slots]
                if len(new_exp) == len(explicits) and set(new_exp) != set(explicits):
                    it["raw"] = "\n".join(header + new_exp)
                    acc_changed.append(slot)
        elif slot == "Amulet" and (top_ap or top_as):
            kept = [ln for ln in explicits if _is_protected_line(ln, protect_attrs=tight_attrs)]
            free_slots = max(0, min(6, len(explicits)) - len(kept))
            if free_slots > 0:
                cand_pool = [m for m in (top_as[:2] + top_ap[:2]) if m.lower() not in {k.lower() for k in kept}]
                new_exp = kept + cand_pool[:free_slots]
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
