"""Budget-bounded PoE2 Unique Item Synergy Search verified by Headless PoB2."""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, replace
from typing import Any

from poe2_engine.config import BUDGET_TIERS, HONEST_BOSS_CONFIG, BudgetTier
from poe2_engine.data_extractor import AscendancyInfo, ClassInfo, GameData, GemInfo
from poe2_engine.economy import EconomySnapshot
from poe2_engine.gear import (
    TIER_MODS,
    TWO_HAND_WEAPON_TYPES,
    GearPlan,
    _element_for_skill,
    _is_shield_attack_skill,
    _normalize_stat_axis,
    _pick_armour_runes,
    _stat_rune_for_axis,
    cap_charms_to_belt,
    granted_skill_level,
)
from poe2_engine.pob_runtime import BuildStats, EvaluationResult, PoBRuntimeError, PoBWorker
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
    "sword": "Weapon 1",
    "dagger": "Weapon 1",
    "axe": "Weapon 1",
    "flail": "Weapon 1",
    "traptool": "Weapon 1",
    "trap": "Weapon 1",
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


def unique_search_tier(tier: BudgetTier, override: float | None) -> BudgetTier:
    """Follow an explicit total ceiling, preserving independent per-item caps."""
    if override is None:
        return tier
    total = max(0.0, float(override))
    per_item = tier.max_unique_divines
    if tier.max_divines > 0 and per_item >= tier.max_divines:
        per_item = total
    return replace(tier, max_divines=total, max_unique_divines=min(per_item, total))


def _unique_quote(economy: EconomySnapshot, name: str, base: str) -> float:
    """Runemastered and standard variants can trade at very different prices."""
    default = economy.price_of_unique(name, default_divines=3.0)
    return economy.price_of_unique(f"{name}|{base}", default_divines=default) if base else default


def _rare_slot_credit(gear: GearPlan) -> float:
    """Estimate the replacement credit from rare spending only."""
    unique_cost = sum(float(u.get("divines", 0.) or 0.) for u in gear.equipped_uniques)
    return max(0., gear.estimated_divines - unique_cost) * .12


def resolve_selected_version(lines: list[str]) -> tuple[int, int]:
    """Return `(selected_version_idx, version_count)` for a PoB2 item text block.

    Honors an explicit `Selected Version: N` header when present and in-range; otherwise
    prefers the 1-based `Version: Current` entry (e.g. `Death's Harp`, where `Current` is
    not the final `Version:` line), falling back to the last `Version:` entry.
    """
    version_count = 0
    current_ver_idx = 0
    explicit_ver = 0
    for ln in lines:
        s = ln.strip()
        if s.startswith("Version:"):
            version_count += 1
            if "current" in s.split(":", 1)[1].strip().lower():
                current_ver_idx = version_count
        elif s.startswith("Selected Version:"):
            m_sv = re.search(r":\s*(\d+)", s)
            if m_sv:
                explicit_ver = int(m_sv.group(1))
    if version_count <= 0:
        return 0, 0
    if 1 <= explicit_ver <= version_count:
        return explicit_ver, version_count
    if current_ver_idx > 0:
        return current_ver_idx, version_count
    return version_count, version_count


def filter_unique_mod_line(
    line: str,
    *,
    selected_version: int = 0,
    allowed_variants: set[str] | None = None,
    strip_inline_tags: bool = True,
) -> str | None:
    """Filter a PoB2 item mod line against active `{version:...}` / `{variant:...}` tags.

    Returns `None` if the line belongs to an inactive version or variant; otherwise returns
    the remaining mod text (with `{...}` prefix tags stripped when `strip_inline_tags=True`).
    """
    rem = line.strip()
    if not rem:
        return None
    kept_prefixes: list[str] = []
    while rem.startswith("{"):
        m_tag = re.match(r"^\{([^}:]+)(?::([^}]*))?\}(.*)$", rem)
        if not m_tag:
            break
        t_kind = m_tag.group(1).strip().lower()
        t_val = (m_tag.group(2) or "").strip()
        full_tag = rem[: m_tag.start(3)]
        rem = m_tag.group(3).strip()
        if t_kind == "version" and selected_version > 0:
            t_parts = {p.strip() for p in t_val.split(",") if p.strip()}
            if str(selected_version) not in t_parts:
                return None
        elif t_kind == "variant" and allowed_variants:
            t_parts = {p.strip() for p in t_val.split(",") if p.strip()}
            if not (t_parts & allowed_variants):
                return None
        elif not strip_inline_tags and t_kind not in ("version", "variant", "group", "base"):
            kept_prefixes.append(full_tag)
    if not rem:
        return None
    if strip_inline_tags:
        rem = re.sub(r"\{[^}]+\}", "", rem).strip()
        return rem or None
    return "".join(kept_prefixes) + rem


def _active_unique_text(raw: str) -> str:
    """Extract only active (Current) variant/version lines so multi-variant uniques don't spam keyword counts.

    Properly preserves all selected variants on `Has Alt Variant` uniques (e.g. Mageblood, Morior Invictus,
    Atziri's Splendour, Sunsplinter, The Unborn Lich) instead of discarding everything except the last variant.
    """
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines:
        return ""
    variant_count = 0
    current_idx = 0
    has_alt_variant = False
    has_variant_group = False
    selected_variants: set[str] = set()
    sel_ver, _ = resolve_selected_version(lines)
    for ln in lines:
        if ln.startswith("Variant:"):
            variant_count += 1
            if "current" in ln.lower():
                current_idx = variant_count
        elif ln.startswith("Has Alt Variant"):
            has_alt_variant = True
        elif ln.startswith("Selected Variant Group:") or "{group:" in ln:
            has_variant_group = True
        elif ln.startswith(("Selected Variant:", "Selected Alt Variant")):
            m_sel = re.search(r":\s*(\d+)", ln)
            if m_sel:
                selected_variants.add(m_sel.group(1))
    if has_alt_variant:
        active_set = set(selected_variants)
        if not active_set and variant_count > 0:
            active_set = {str(current_idx)} if current_idx > 0 else {"1", str(min(2, variant_count))}
    elif has_variant_group:
        active_set = set()
    else:
        sel = current_idx if current_idx > 0 else (int(next(iter(selected_variants))) if len(selected_variants) == 1 else variant_count)
        active_set = {str(sel)} if sel > 0 else set()
    kept: list[str] = []
    for ln in lines:
        if ln.startswith(("Variant:", "Version:", "Base Variant:", "League:", "Source:", "Has Alt", "Selected ", "Allow Duplicate", "Implicits:", "Rarity:")):
            continue
        cleaned = filter_unique_mod_line(
            ln,
            selected_version=sel_ver,
            allowed_variants=active_set or None,
            strip_inline_tags=True,
        )
        if cleaned:
            kept.append(cleaned)
    return "\n".join(kept[:18]).lower()


def _extract_rare_inheritance(rare_raw: str) -> tuple[list[str], list[str], list[str]]:
    """Extract (catalyst_lines, rune_lines, enchant_lines) from a replaced crafted rare item."""
    # A previous unique can grant extra sockets, incompatible runes or
    # a free allocation that an unrelated replacement cannot inherit.
    if not rare_raw or rare_raw.lstrip().startswith("Rarity: UNIQUE"):
        return [], [], []
    cat_lines: list[str] = []
    rune_lines: list[str] = []
    enc_lines: list[str] = []
    for ln in rare_raw.splitlines():
        s = ln.strip()
        if s.startswith(("Catalyst:", "CatalystQuality:")):
            cat_lines.append(s)
        elif s.startswith("Sockets:") or s.startswith("Rune: ") or s.startswith("{rune}"):
            rune_lines.append(s)
        elif s.startswith("{enchant}Allocates "):
            enc_lines.append(s)
    return cat_lines, rune_lines, enc_lines


def _unique_item_name_from_raw(raw: str) -> str:
    """Extract the unique item name line from a PoB2 `Rarity: UNIQUE` raw item block."""
    if not raw or "Rarity: UNIQUE" not in raw:
        return ""
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    for i, ln in enumerate(lines):
        if ln.upper().startswith("RARITY:"):
            return lines[i + 1] if i + 1 < len(lines) else ""
    return lines[0] if lines else ""


def _locked_unique_slots(
    items: list[dict[str, str]],
    equipped_uniques: list[dict[str, Any]] | None = None,
    unique_jewel_raw: str = "",
    locked_uniques: set[str] | None = None,
) -> set[str]:
    """Return every equipment slot currently occupied by a blueprint-locked unique (case-insensitive)."""
    if not locked_uniques:
        return set()
    locked_low = {str(n).strip().lower() for n in locked_uniques if n and str(n).strip()}
    if not locked_low:
        return set()
    slots: set[str] = set()
    for u in equipped_uniques or ():
        if str(u.get("name", "")).strip().lower() in locked_low:
            sl = str(u.get("slot", "")).strip()
            if sl:
                slots.add(sl)
    for it in items or ():
        sl = str(it.get("slot", "")).strip()
        if not sl:
            continue
        nm = _unique_item_name_from_raw(str(it.get("raw", "")))
        if nm and nm.lower() in locked_low:
            slots.add(sl)
            if sl == "Weapon 1":
                slots.add("Weapon 1 Swap")
            elif sl == "Weapon 2":
                slots.add("Weapon 2 Swap")
    if unique_jewel_raw:
        uj_nm = _unique_item_name_from_raw(unique_jewel_raw)
        if uj_nm and uj_nm.lower() in locked_low:
            slots.add("Unique Jewel")
    return slots


def format_unique_for_pob(
    raw: str,
    replaced_rare_raw: str = "",
    main_gem_name: str = "",
    slot: str = "",
    tier_name: str = "endgame",
    offense_profile: str = "",
    defense_profile: str = "",
    element: str = "",
    stat_axis: str = "",
    skill_level_roll: int | None = None,
    is_minion: bool = False,
) -> str:
    """Format PoB2 unique text with Rarity: UNIQUE, Current Version/Variant, and inherited Runes/Anoints/Catalysts."""
    text = raw.strip()
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return ""
    sa = _normalize_stat_axis(stat_axis)
    if main_gem_name:
        # Preview reads an open range as the middle, level 11. The main skill gets the level its budget pays for.
        level = granted_skill_level(BUDGET_TIERS[tier_name].rare_tier if tier_name in BUDGET_TIERS else tier_name)
        lines = [re.sub(rf"(Grants Skill: Level )\(\d+-\d+\)(?= {re.escape(main_gem_name)}$)", rf"\g<1>{level}", ln)
                 for ln in lines]

    # Never fabricate a skill variant. Use the lowest exported roll when the
    # market only quotes the base rather than a particular gem and level.
    if main_gem_name and slot in ("", "Unique Jewel") and "to Level of all " in text and "Variant: " in text:
        rolls = re.findall(r"\{variant:(\d+)\}\+\((\d+)-(\d+)\) to Level of all (.+?) Skills$", text, re.M)
        if rolls and "Limited to: 1" in lines and lines[1] == "Diamond":
            for _, low, high, skill in rolls:
                if skill == main_gem_name:
                    roll = int(low) if skill_level_roll is None else skill_level_roll
                    if not isinstance(roll, int) or not int(low) <= roll <= int(high):
                        raise ValueError("Skill level roll is outside the exported range")
                    return "\n".join(["Rarity: UNIQUE", lines[0], lines[1], "Limited to: 1",
                                     "Implicits: 0", f"+{roll} to Level of all {skill} Skills",
                                     *(["Corrupted"] if "Corrupted" in lines else [])])
            return ""

    variant_count = 0
    current_idx = 0
    sel_ver, version_count = resolve_selected_version(lines)
    has_alt_variant = False
    first_low = lines[0].lower()
    is_darkness_enthroned = "darkness enthroned" in first_low
    is_morior_invictus = "morior invictus" in first_low
    is_grip_of_kulemak = "grip of kulemak" in first_low
    body_armour_variant_idx = 0
    variant_names: list[str] = []
    for ln in lines:
        if ln.startswith("Variant:"):
            variant_count += 1
            vlabel = ln.split(":", 1)[1].strip().lower()
            variant_names.append(vlabel)
            if "current" in vlabel:
                current_idx = variant_count
            if "body armour" in vlabel:
                body_armour_variant_idx = variant_count
        elif ln.startswith("Has Alt Variant:"):
            has_alt_variant = True
        elif ln.startswith("Selected Variant Group:") or "{group:" in ln:
            has_alt_variant = True

    out: list[str] = []
    if not lines[0].lower().startswith("rarity:"):
        out.append("Rarity: UNIQUE")
    for ln in lines:
        out.append(ln)

    if version_count > 0:
        out = [ln for ln in out if not ln.startswith("Selected Version:")]
        last_ver = max(i for i, ln in enumerate(out) if ln.startswith("Version:"))
        out.insert(last_ver + 1, f"Selected Version: {sel_ver}")
    if variant_count > 0 and is_grip_of_kulemak:
        # Replace default dummy variants (1, 2, 3, 4) with 4 archetype-matched Abyssal Signet variants on Grip of Kulemak
        out = [ln for ln in out if not ln.startswith(("Selected Variant:", "Selected Alt Variant"))]
        def _find_v(sub: str, fallback: int) -> int:
            for idx, vnm in enumerate(variant_names, start=1):
                if sub in vnm:
                    return idx
            return fallback

        el = (element or "").strip().lower()
        op = (offense_profile or "").strip().lower()
        dp = (defense_profile or "").strip().lower()
        if is_minion:
            if dp == "life_armour":
                picks = [
                    _find_v("amanamu increased spirit percent", 20),
                    _find_v("amanamu spirit efficiency", 27),
                    _find_v("amanamu flat spirit if at least 200 strength", 12),
                    _find_v("amanamu increased armour percent", 17),
                ]
            else:
                picks = [
                    _find_v("amanamu increased spirit percent", 20),
                    _find_v("amanamu spirit efficiency", 27),
                    _find_v("kurgal flat spirit if at least 200 intelligence", 46),
                    _find_v("kurgal increased energy shield percent", 52),
                ]
        elif op == "ignite" or el == "fire":
            picks = [
                _find_v("amanamu damage as extra fire", 10),
                _find_v("amanamu ignite magnitude", 16),
                _find_v("amanamu spirit efficiency", 27),
                _find_v("kurgal increased energy shield percent", 52),
            ]
        elif el == "cold":
            picks = [
                _find_v("kurgal damage as extra cold", 42),
                _find_v("kurgal critical strike chance percent", 41),
                _find_v("kurgal increased energy shield percent", 52),
                _find_v("amanamu spirit efficiency", 27),
            ]
        elif el == "lightning":
            picks = [
                _find_v("ulaman damage as extra lightning", 71),
                _find_v("ulaman critical damage bonus", 70),
                _find_v("kurgal critical strike chance percent", 41),
                _find_v("amanamu spirit efficiency", 27),
            ]
        elif dp == "life_armour":
            picks = [
                _find_v("amanamu armour applies to elemental damage", 9),
                _find_v("amanamu increased armour percent", 17),
                _find_v("amanamu damage as extra fire", 10),
                _find_v("amanamu spirit efficiency", 27),
            ]
        else:
            picks = [
                _find_v("kurgal critical strike chance percent", 41),
                _find_v("ulaman critical damage bonus", 70),
                _find_v("kurgal increased energy shield percent", 52),
                _find_v("amanamu spirit efficiency", 27),
            ]
        last_v = max(i for i, ln in enumerate(out) if ln.startswith("Variant:"))
        out.insert(last_v + 1, f"Selected Variant: {picks[0]}")
        out.insert(last_v + 2, f"Selected Alt Variant: {picks[1]}")
        out.insert(last_v + 3, f"Selected Alt Variant Two: {picks[2]}")
        out.insert(last_v + 4, f"Selected Alt Variant Three: {picks[3]}")
    elif variant_count > 0 and is_morior_invictus and sa:
        # Select Current Morior Invictus stat-stacker variants (Attributes/Mana + All Resistances + Global Defences/Spirit)
        out = [ln for ln in out if not ln.startswith(("Selected Variant:", "Selected Alt Variant"))]

        def _find_exact_v(label: str, fallback: int) -> int:
            low_lbl = label.lower()
            for idx, vnm in enumerate(variant_names, start=1):
                if vnm == low_lbl:
                    return idx
            for idx, vnm in enumerate(variant_names, start=1):
                if low_lbl in vnm and "pre " not in vnm:
                    return idx
            return fallback

        cur_v = _find_exact_v("current", current_idx or variant_count)
        res_v = _find_exact_v("all resistances", 16)
        if sa == "mana_stack":
            picks = [cur_v, _find_exact_v("mana", 9), res_v, _find_exact_v("spirit", 3)]
        else:
            picks = [cur_v, _find_exact_v("attributes", 19), res_v, _find_exact_v("global defences", 12)]
        last_v = max(i for i, ln in enumerate(out) if ln.startswith("Variant:"))
        out.insert(last_v + 1, f"Selected Variant: {picks[0]}")
        out.insert(last_v + 2, f"Selected Alt Variant: {picks[1]}")
        out.insert(last_v + 3, f"Selected Alt Variant Two: {picks[2]}")
        out.insert(last_v + 4, f"Selected Alt Variant Three: {picks[3]}")
    elif variant_count > 0 and not has_alt_variant:
        out = [ln for ln in out if not ln.startswith("Selected Variant:")]
        if is_darkness_enthroned and body_armour_variant_idx > 0:
            # Darkness Enthroned: pick Body Armour variant so it works cleanly even with empty offhand (Dance with Death)
            sel = body_armour_variant_idx
        else:
            sel = current_idx if current_idx > 0 else variant_count
        last_v = max(i for i, ln in enumerate(out) if ln.startswith("Variant:"))
        out.insert(last_v + 1, f"Selected Variant: {sel}")

    # Set Quality: 20 on non-campaign weapon/armour uniques (skipping jewellery, flasks, charms, jewels, and quivers)
    tlow = (tier_name or "endgame").strip().lower()
    has_quality = any(ln.startswith("Quality:") for ln in out)
    base_line_low = out[2].lower() if len(out) >= 3 else ""
    if (
        not has_quality
        and not tlow.startswith("campaign")
        and slot in ("Weapon 1", "Weapon 2", "Body Armour", "Helmet", "Gloves", "Boots")
        and "quiver" not in base_line_low
    ):
        q_idx = min(3, len(out))
        out.insert(q_idx, "Quality: 20")

    # Current variants can grant sockets through a modifier instead of a Sockets header.
    # Respect explicit counts on imported items, including legacy or corrupted copies.
    if "augment socket" in text.lower() and not any(ln.startswith(("Sockets:", "Rune:", "{rune}")) for ln in out):
        selected = next((ln.split(":", 1)[1].strip() for ln in out if ln.startswith("Selected Variant:")), "")
        sel_v_set = {selected} if selected else None
        count, rune_slot = 0, slot
        for ln in out:
            cleaned_aug = filter_unique_mod_line(
                ln,
                selected_version=sel_ver,
                allowed_variants=sel_v_set,
                strip_inline_tags=True,
            )
            if not cleaned_aug:
                continue
            sockets = re.fullmatch(r"Has (\d+) Augment Sockets?", cleaned_aug, re.I)
            override = re.fullmatch(r"This item gains bonuses from Socketed Items as though it was a (.+)", cleaned_aug, re.I)
            if sockets:
                count = int(sockets[1])
            if override:
                rune_slot = override[1].title()
        if count:
            out.append("Sockets: " + " ".join(["S"] * count))
            if rune_slot in ("Body Armour", "Helmet", "Gloves", "Boots"):
                tier = str(TIER_MODS.get(tlow, {}).get("rune_tier", "none"))
                runes = _pick_armour_runes(rune_slot, defense_profile, tier, offense_profile, tlow, stat_axis=sa)
                if runes:
                    # Do not repeat limited Soul Cores or Idols in the remaining sockets.
                    filler = _stat_rune_for_axis(sa, tier, tlow) or (
                        "Greater Iron Rune" if tier in ("soul_core", "greater") else "Iron Rune")
                    out.extend(f"Rune: {name}" for name in (runes + [filler] * count)[:count])
            return "\n".join(out)

    # Fill innate sockets on socket-scaling uniques (Morior Invictus: 4 sockets, Darkness Enthroned: 2 sockets)
    sock_idx = next((i for i, ln in enumerate(out) if ln.startswith("Sockets:")), None)
    if sock_idx is not None and "augment socket" in text.lower():
        return "\n".join(out)
    has_runes = any(ln.startswith(("Rune: ", "{rune}")) for ln in out)
    if sock_idx is not None and not has_runes and (is_morior_invictus or is_darkness_enthroned or slot in ("Body Armour", "Helmet", "Gloves", "Boots", "Belt", "Weapon 1", "Weapon 2")):
        sock_tokens = [tok for tok in out[sock_idx].split(":", 1)[1].split() if tok]
        n_sock = len(sock_tokens)
        if n_sock > 0:
            if sa:
                rt = "soul_core" if tlow in ("mid", "mid_game", "endgame") else ("greater" if tlow in ("starter", "league_start", "ssf") else "basic")
                sr = _stat_rune_for_axis(sa, rt, tier_name=tlow)
                fill_runes = [sr] * n_sock if sr else ["Iron Rune"] * n_sock
            elif tlow in ("mid", "mid_game", "endgame"):
                # Respect limit=1 on Soul Core of Jiquani (max 1 across character); fill remaining with Citaqualotl (+res)
                fill_runes = ["Soul Core of Citaqualotl"] * n_sock
            elif tlow in ("starter", "league_start", "ssf"):
                fill_runes = ["Greater Iron Rune"] * n_sock
            else:
                fill_runes = ["Iron Rune"] * n_sock
            for offset, rname in enumerate(fill_runes, start=1):
                out.insert(sock_idx + offset, f"Rune: {rname}")
            has_runes = True

    # Inherit slot-legal Catalysts, Anoints, and Runes/Soul Cores from the replaced rare item!
    if replaced_rare_raw and slot not in ("Unique Jewel", "Flask 1", "Flask 2", "Charm 1", "Charm 2", "Charm 3"):
        cat_lines, rune_lines, enc_lines = _extract_rare_inheritance(replaced_rare_raw)
        has_sock = any(ln.startswith("Sockets:") for ln in out)
        has_cat = any(ln.startswith("Catalyst:") for ln in out)
        has_enc = any(ln.startswith("{enchant}Allocates ") for ln in out)
        insert_lines: list[str] = []
        if slot in ("Amulet", "Ring 1", "Ring 2", "Ring 3") and cat_lines and not has_cat:
            insert_lines.extend(cat_lines)
        if slot == "Amulet" and enc_lines and not has_enc:
            insert_lines.extend(enc_lines)
        if slot in ("Body Armour", "Helmet", "Gloves", "Boots", "Weapon 1", "Weapon 2") and rune_lines and not has_sock and not has_runes:
            from .gear import is_rune_allowed_for_slot_kind, load_mod_rune_rules
            _lim_runes, _ = load_mod_rune_rules()
            _base_line = (out[2] if len(out) > 2 else "").lower()
            if slot in ("Body Armour", "Helmet", "Gloves", "Boots"):
                _skind = slot.lower()
            elif "focus" in _base_line:
                _skind = "focus"
            elif "shield" in _base_line or "buckler" in _base_line or "targe" in _base_line or "defender" in _base_line or "aegis" in _base_line:
                _skind = "shield"
            elif "wand" in _base_line:
                _skind = "wand"
            elif "staff" in _base_line and "quarterstaff" not in _base_line:
                _skind = "staff"
            elif "sceptre" in _base_line:
                _skind = "sceptre"
            else:
                _skind = "weapon"
            _safe_rune_lines = []
            _dropped_any = False
            for rln in rune_lines:
                if rln.startswith("Rune: "):
                    _rn = rln[6:].strip()
                    if (slot == "Weapon 2" and _rn in _lim_runes) or not is_rune_allowed_for_slot_kind(_rn, _skind):
                        _dropped_any = True
                        continue
                _safe_rune_lines.append(rln)
            if _dropped_any:
                _safe_rune_lines = [rln for rln in _safe_rune_lines if not rln.startswith("Sockets:") and not rln.startswith("{rune}")]
            insert_lines.extend(_safe_rune_lines)
        if insert_lines:
            # Insert right before Implicits: (or after base name line)
            imp_idx = next((i for i, ln in enumerate(out) if ln.startswith("Implicits:")), None)
            if imp_idx is not None:
                for offset, iln in enumerate(insert_lines):
                    out.insert(imp_idx + offset, iln)
            else:
                out.extend(insert_lines)

    return "\n".join(out)


_TWO_HAND_MACE_KEYWORDS = ("greatclub", "greathammer", "maul", "sledge", "forgehammer")


def _is_two_hand_mace_base(
    base: str,
    raw: str = "",
    two_hand_mace_bases: set[str] | None = None,
    one_hand_mace_bases: set[str] | None = None,
) -> bool:
    clean = re.sub(r"^\{variant:[^}]+\}", "", base).strip().lower()
    if two_hand_mace_bases and clean in two_hand_mace_bases:
        return True
    if one_hand_mace_bases and clean in one_hand_mace_bases:
        return False
    probe = clean or raw[:200].lower()
    return any(kw in probe for kw in _TWO_HAND_MACE_KEYWORDS)


def _is_empty_offhand_plan(gear_plan: GearPlan, empty_offhand: bool | None = None) -> bool:
    """Return True if the build requires an empty offhand (e.g. Dance with Death keystone)."""
    if empty_offhand is not None:
        return bool(empty_offhand)
    if bool(getattr(gear_plan, "empty_offhand", False)):
        return True
    if gear_plan.weapon_type not in TWO_HAND_WEAPON_TYPES and gear_plan.weapon_type != "Unarmed":
        has_w2 = any(it.get("slot") == "Weapon 2" for it in gear_plan.items)
        if not has_w2:
            return True
    return False


def _is_giants_blood_shield_plan(gear_plan: GearPlan, giants_blood_shield: bool | None = None) -> bool:
    """Return True if the build uses Giant's Blood to equip a Shield alongside a 2H Melee weapon."""
    if giants_blood_shield is not None:
        return bool(giants_blood_shield)
    return bool(getattr(gear_plan, "giants_blood_shield", False))


def _is_dual_wield_plan(gear_plan: GearPlan, dual_wield: bool | None = None) -> bool:
    """Return True if the build dual-wields a second weapon in Weapon 2 (Dual-1H or Giant's Blood Dual-2H)."""
    if dual_wield is not None:
        return bool(dual_wield)
    return bool(getattr(gear_plan, "dual_wield", False))


def _slot_compatible(
    category: str,
    weapon_type: str,
    base: str = "",
    raw: str = "",
    ascendancy_name: str = "",
    two_hand_mace_bases: set[str] | None = None,
    one_hand_mace_bases: set[str] | None = None,
    empty_offhand: bool = False,
    giants_blood_shield: bool = False,
    dual_wield: bool = False,
    two_hand_sword_bases: set[str] | None = None,
    one_hand_sword_bases: set[str] | None = None,
    is_minion: bool = False,
) -> str | None:
    """Resolve PoB2 equipment slot for a unique category (including 'generated' and 'flask'/Charm) given weapon_type."""
    cat = category.lower()
    base_low = base.lower()
    if cat == "generated":
        if "diamond" in base_low or "jewel" in base_low:
            return "Unique Jewel"
        if "signet" in base_low or ("ring" in base_low and "ringmail" not in base_low):
            return "Ring 1"
        if any(k in base_low for k in ("ringmail", "armour", "garb", "cuirass", "robe", "vest", "jacket", "coat")):
            return "Body Armour"
        return None
    if cat == "flask":
        if "mana flask" in base_low:
            return "Flask 2"
        if "charm" in base_low:
            return "Charm 1"
        if "life flask" in base_low:
            return "Flask 1"
        return "Flask 1"

    slot = CATEGORY_TO_SLOT.get(cat)
    if not slot:
        return None
    wt_low = weapon_type.lower()

    if slot == "Weapon 1":
        if cat == "bow" and "bow" in wt_low and "crossbow" not in wt_low:
            return "Weapon 1"
        if cat == "crossbow" and "crossbow" in wt_low:
            return "Weapon 1"
        if cat == "wand" and "wand" in wt_low:
            return "Weapon 1"
        if cat == "sceptre" and "sceptre" in wt_low:
            return "Weapon 1"
        if cat == "staff" and ("staff" in wt_low or "quarterstaff" in wt_low):
            return "Weapon 1"
        if cat == "mace" and (
            "mace" in wt_low
            or (
                wt_low == "sceptre"
                and (
                    (
                        ascendancy_name.strip().lower() == "spirit walker"
                        and _is_two_hand_mace_base(
                            base, raw, two_hand_mace_bases=two_hand_mace_bases, one_hand_mace_bases=one_hand_mace_bases
                        )
                    )
                    or (
                        is_minion
                        and not _is_two_hand_mace_base(
                            base, raw, two_hand_mace_bases=two_hand_mace_bases, one_hand_mace_bases=one_hand_mace_bases
                        )
                    )
                )
            )
        ):
            is_2h_mace = _is_two_hand_mace_base(
                base, raw, two_hand_mace_bases=two_hand_mace_bases, one_hand_mace_bases=one_hand_mace_bases
            )
            if "one hand" in wt_low and is_2h_mace:
                return None
            if "two hand" in wt_low and not is_2h_mace:
                return None
            return "Weapon 1"
        if cat == "spear" and "spear" in wt_low:
            return "Weapon 1"
        if cat == "talisman" and "talisman" in wt_low:
            return "Weapon 1"
        if cat == "sword" and "sword" in wt_low:
            b_low = base.strip().lower()
            is_2h_sw = (
                (two_hand_sword_bases is not None and b_low in two_hand_sword_bases)
                or (
                    one_hand_sword_bases is not None
                    and b_low not in one_hand_sword_bases
                    and any(k in b_low for k in ("greatsword", "longsword", "bastard", "arced blade", "claymore", "flamberge", "estoc"))
                )
            )
            if "one hand" in wt_low and is_2h_sw:
                return None
            if "two hand" in wt_low and not is_2h_sw:
                return None
            return "Weapon 1"
        if cat == "dagger" and "dagger" in wt_low:
            return "Weapon 1"
        if cat == "axe" and "axe" in wt_low:
            return "Weapon 1"
        return None

    if slot == "Weapon 2":
        if weapon_type == "Unarmed" or empty_offhand or dual_wield:
            return None
        if cat == "quiver":
            return "Weapon 2" if weapon_type == "Bow" else None
        if cat == "focus":
            if weapon_type in ("Wand", "Sceptre"):
                return "Weapon 2"
            if weapon_type == "Staff" and ascendancy_name.strip().lower() == "disciple of varashta":
                return "Weapon 2"
            return None
        if cat == "shield":
            if giants_blood_shield and weapon_type in ("Two Hand Mace", "Two Hand Sword", "Two Hand Axe"):
                return "Weapon 2"
            return "Weapon 2" if weapon_type not in TWO_HAND_WEAPON_TYPES and weapon_type != "Bow" else None
        return None

    if slot == "Body Armour" and ascendancy_name.strip().lower() == "smith of kitava":
        # Smith of Kitava requires a Normal Body Armour for Smith's Masterwork notables (Flowing Metal, Dedication, Internal Layer)
        return None

    return slot


_UNIQUE_SCALING_HOOKS: list[tuple[re.Pattern[str], list[tuple[str, float]]]] = [
    (re.compile(r"per \d+\s+intelligence|increased intelligence"), [("intelligence", 9.0), ("all attributes", 8.0)]),
    (re.compile(r"per \d+\s+dexterity|increased dexterity"), [("dexterity", 9.0), ("all attributes", 8.0)]),
    (re.compile(r"per \d+\s+strength|increased strength"), [("strength", 9.0), ("all attributes", 8.0)]),
    (re.compile(r"to all attributes|per \d+\s+attributes"), [("all attributes", 9.0), ("intelligence", 5.5), ("dexterity", 5.5), ("strength", 5.5)]),
    (re.compile(r"per \d+\s+(?:maximum )?life|of maximum life as extra maximum energy shield"), [("maximum life", 9.0)]),
    (re.compile(r"per \d+\s+(?:maximum )?mana|damage is taken from mana"), [("maximum mana", 8.5), ("mana regeneration", 6.0)]),
    (re.compile(r"per \d+\s+spirit"), [("spirit", 8.0)]),
    (re.compile(r"per \d+\s+evasion"), [("evasion", 8.0)]),
    (re.compile(r"per \d+\s+armour"), [("armour", 8.0)]),
    (re.compile(r"per \d+\s+(?:maximum )?energy shield"), [("energy shield", 8.0)]),
    (re.compile(r"bonuses gained from equipped quiver|equipped quiver"), [("quiver", 9.5), ("bow", 5.0)]),
    (re.compile(r"bonuses gained from equipped rings|equipped rings|reflects your other ring"), [("ring", 5.0)]),
    (re.compile(r"when you block|block chance|block chance is lucky"), [("block", 7.5)]),
    (re.compile(r"each type of elemental ailment|elemental ailment type"), [("elemental damage", 7.5), ("ailment", 6.5)]),
    (re.compile(r"wind skills|elemental ground"), [("elemental damage", 7.0), ("attack speed", 6.0), ("projectile", 5.5)]),
    (re.compile(r"per socket filled|socketed augment"), [("all attributes", 5.5), ("maximum life", 5.0), ("spirit", 5.0)]),
    (re.compile(r"fewer enemies to be surrounded|surrounded"), [("surrounded", 9.0), ("attack damage", 5.5)]),
    (re.compile(r"no physical damage"), [("elemental damage", 7.5), ("lightning damage", 6.5), ("attack speed", 6.0)]),
    (re.compile(r"spell damage also apply to attacks"), [("spell damage", 8.0), ("attack damage", 5.0)]),
    (re.compile(r"gain an additional charge"), [("charge", 7.0), ("critical", 5.0)]),
    (re.compile(r"reservation efficiency.*minion|undead minion"), [("minion", 8.0), ("spirit", 7.0)]),
    (re.compile(r"allies in your presence gain"), [("minion", 7.0), ("allies in your presence", 6.0)]),
    (re.compile(r"deflection rating equal to|prevented by deflection"), [("evasion", 7.0), ("deflection", 8.0)]),
    (re.compile(r"druidic prowess|rage spent"), [("rage", 7.0), ("shapeshift", 7.0)]),
    (re.compile(r"ignore.*resistance|bifurcate|converted to|as extra|lucky|cooldown recovery|socketed"), [("critical", 6.0)]),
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
    ascendancy_name: str = "",
    empty_offhand: bool | None = None,
    giants_blood_shield: bool | None = None,
    stat_axis: str = "",
) -> GearPlan:
    """Equip 1 budget-legal high-synergy / build-defining Unique BEFORE passive tree SA so the tree builds around it."""
    tier = unique_search_tier(tier, max_divines_override)
    budget_cap = tier.max_divines
    if tier.is_ssf or not tier.allow_uniques or tier.max_uniques <= 0 or budget_cap <= 0.0:
        return gear_plan
    slot_rare_savings = _rare_slot_credit(gear_plan)
    effective_rem = max(0.0, budget_cap - gear_plan.estimated_divines) + slot_rare_savings
    if effective_rem <= 0.02:
        return gear_plan

    eff_empty_offhand = _is_empty_offhand_plan(gear_plan, empty_offhand)
    eff_gb_shield = _is_giants_blood_shield_plan(gear_plan, giants_blood_shield)
    eff_dual_wield = _is_dual_wield_plan(gear_plan)
    eff_stat_axis = _normalize_stat_axis(stat_axis or getattr(gear_plan, "stat_axis", ""))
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
        ascendancy_name=ascendancy_name,
        empty_offhand=eff_empty_offhand,
        giants_blood_shield=eff_gb_shield,
        dual_wield=eff_dual_wield,
        stat_axis=eff_stat_axis,
    )
    excl = {n.lower() for n in (exclude_names or ())}
    # Guard blind pre-tree Max-Hit / unmodeled-mod / slot-disabler / cold-freeze-breaker traps
    excl.update({"pariah's embrace", "the flesh poppet", "the bringer of rain"})
    mlow_seed = main_gem.name.strip().lower()
    mtags_seed = {t.lower() for t in main_gem.tags}
    if mlow_seed in ("fragmentation rounds", "glacial lance", "snipe") or ("cold" in mtags_seed and "lightning" not in mtags_seed):
        excl.add("the three dragons")
    if "minion" not in set(main_gem.tags) or gear_plan.defense_profile in ("ci_es", "ci_evasion_es"):
        excl.add("prism guardian")
    if gear_plan.offense_profile == "poison":
        excl.add("widowhail")
    cands = [c for c in cands if c.name.lower() not in excl]
    if not cands:
        return gear_plan

    # Favor build-defining scaling uniques (stat-stackers, tri-ele/ailment enablers, quiver/ring multipliers, conversion/keystone uniques)
    build_defining = [
        c
        for c in cands
        if any(pat.search(c.pob_raw.lower()) for pat, _ in _UNIQUE_SCALING_HOOKS[:17])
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
        rep_raw = next((str(it.get("raw", "")) for it in gear_plan.items if it.get("slot") == cand.slot), "")
        inh_raw = format_unique_for_pob(
            cand.pob_raw, replaced_rare_raw=rep_raw, main_gem_name=main_gem.name, slot=cand.slot, tier_name=tier.name,
            offense_profile=gear_plan.offense_profile, defense_profile=gear_plan.defense_profile,
            element=_element_for_skill(main_gem), stat_axis=eff_stat_axis,
        )
        new_items = _replace_slot_item(gear_plan.items, cand.slot, inh_raw)
        if cand.slot == "Belt":
            new_items = cap_charms_to_belt(new_items)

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
        empty_offhand=eff_empty_offhand,
        jewel_pool=list(gear_plan.jewel_pool),
        giants_blood_shield=eff_gb_shield,
        dual_wield=eff_dual_wield,
        stat_axis=eff_stat_axis,
        skill_minion_id=gear_plan.skill_minion_id,
    )


def _synergy_keywords(
    main_gem: GemInfo,
    defense_profile: str,
    offense_profile: str = "hit_crit",
    stat_axis: str = "",
) -> list[tuple[str, float]]:
    from poe2_engine.skill_profiles import get_skill_profile

    tags = get_skill_profile(None, main_gem).effective_element_tags(main_gem)
    mlow = main_gem.name.lower()
    is_ci = defense_profile in ("ci_es", "ci_evasion_es")
    sa = _normalize_stat_axis(stat_axis)
    kws: list[tuple[str, float]] = [
        ("all elemental resistances", 2.4),
        ("all attributes", 3.5),
        ("to spirit", 3.5),
        ("to level of all", 4.8),
        ("critical", 2.2),
        ("movement speed", 1.8),
        ("mana regeneration", 2.2),
        ("per socket filled", 2.8),
        ("socketed augment", 2.8),
    ]
    if not is_ci:
        kws.extend([
            ("maximum life", 2.0),
            ("life regeneration", 1.8),
            ("leech", 2.0),
        ])
    if "totem" in tags:
        kws.extend([("totem", 6.0), ("ballista", 5.5)])
    if offense_profile == "elemental_hit":
        kws.extend([
            ("elemental damage", 5.5),
            ("lightning damage", 4.5),
            ("cold damage", 4.5),
            ("fire damage", 4.5),
            ("as extra", 5.0),
            ("converted to", 4.5),
            ("elemental ailment", 5.5),
            ("ailment", 3.8),
            ("attack speed", 4.0),
            ("surrounded", 4.0),
        ])
    if "twister" in mlow:
        kws.extend([("wind skills", 6.5), ("elemental ground", 5.0)])
    if offense_profile == "chaos_dot":
        kws.extend([("damage over time", 5.5), ("chaos damage", 4.8), ("wither", 4.0)])
    if offense_profile == "bleed":
        kws.extend([("bleed", 5.5), ("bleeding", 5.5), ("aggravated", 5.0), ("ailment", 3.5)])
    elif offense_profile == "ignite":
        kws.extend([("ignite", 5.5), ("burning", 4.5), ("ailment", 3.5)])
    elif offense_profile == "poison":
        kws.extend([("poison", 5.5), ("chaos damage", 4.0), ("ailment", 3.5)])
    elif offense_profile == "minion_spirit":
        kws.extend([
            ("minion", 6.5),
            ("allies in your presence", 5.5),
            ("spirit", 5.0),
            ("reservation efficiency", 6.5),
            ("undead minion", 6.5),
            ("extra chaos", 4.5),
        ])
    if defense_profile == "ci_es":
        kws.extend([("energy shield", 5.0), ("recharge", 3.5), ("intelligence", 2.8), ("mana", 2.0)])
    elif defense_profile == "ci_evasion_es":
        kws.extend([("energy shield", 4.5), ("evasion", 4.0), ("deflection", 4.0), ("recharge", 2.8), ("dexterity", 2.0), ("intelligence", 2.0)])
    elif defense_profile == "es_hybrid":
        kws.extend([("energy shield", 3.2), ("recharge", 2.4), ("intelligence", 1.8), ("mana", 1.6)])
    elif defense_profile == "evasion_es":
        kws.extend([("evasion", 3.0), ("energy shield", 3.2), ("deflection", 3.5), ("dexterity", 1.8), ("intelligence", 1.6)])
    elif defense_profile == "life_evasion":
        kws.extend([("evasion", 2.8), ("deflection", 3.0), ("dexterity", 1.8)])
    else:
        kws.extend([("armour", 2.5), ("block", 2.6), ("strength", 1.8)])

    if "spell" in tags and "attack" not in tags:
        kws.extend([("spell damage", 4.0), ("cast speed", 3.2), ("extra", 3.2)])
    if "attack" in tags:
        kws.extend([("attack speed", 3.4), ("attack damage", 3.5)])
        if offense_profile != "elemental_hit":
            kws.append(("physical damage", 2.8))
    if "projectile" in tags:
        kws.extend([("projectile", 3.6), ("bow", 2.5), ("quiver", 3.2)])
    if "minion" in tags:
        kws.extend([("minion", 5.5), ("allies in your presence", 4.0)])
    for elem in ("lightning", "cold", "fire", "chaos"):
        if elem in tags:
            kws.append((f"{elem} damage", 4.0))
            kws.append((f"extra {elem}", 3.5))
    if sa == "str_stack":
        kws.extend([
            ("strength", 6.5),
            ("increased strength", 8.5),
            ("per 10 strength", 9.0),
            ("per 25 strength", 9.0),
            ("per 5 strength", 9.0),
            ("all attributes", 7.5),
            ("increased attributes", 8.0),
            ("equipped ring", 5.0),
            ("reflects opposite ring", 5.5),
        ])
    elif sa == "dex_stack":
        kws.extend([
            ("dexterity", 6.5),
            ("increased dexterity", 8.5),
            ("per 10 dexterity", 9.0),
            ("per 20 dexterity", 9.0),
            ("all attributes", 7.5),
            ("increased attributes", 8.0),
            ("equipped ring", 5.0),
            ("reflects opposite ring", 5.5),
        ])
    elif sa == "int_stack":
        kws.extend([
            ("intelligence", 6.5),
            ("increased intelligence", 8.5),
            ("per 10 intelligence", 9.0),
            ("per 20 intelligence", 9.0),
            ("all attributes", 7.5),
            ("increased attributes", 8.0),
            ("equipped ring", 5.0),
            ("reflects opposite ring", 5.5),
        ])
    elif sa == "mana_stack":
        kws.extend([
            ("maximum mana", 7.5),
            ("increased maximum mana", 9.0),
            ("mana regeneration", 6.5),
            ("damage is taken from mana", 8.0),
            ("recouped as mana", 6.5),
            ("of maximum mana", 8.5),
            ("mana spent", 7.5),
            ("intelligence", 4.5),
            ("equipped ring", 5.0),
            ("reflects opposite ring", 5.5),
        ])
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
    ascendancy_name: str = "",
    empty_offhand: bool = False,
    giants_blood_shield: bool = False,
    dual_wield: bool = False,
    stat_axis: str = "",
    per_slot_limit: int | None = 2,
) -> list[UniqueCandidate]:
    """Filter and pre-rank budget-legal PoE2 uniques for a given archetype & budget tier."""
    if tier.is_ssf or not tier.allow_uniques or tier.max_uniques <= 0 or remaining_divines <= 0.0:
        return []

    sa = _normalize_stat_axis(stat_axis)
    max_single = min(remaining_divines, tier.max_unique_divines)
    kws = _synergy_keywords(main_gem, defense_profile, offense_profile=offense_profile, stat_axis=sa)
    from poe2_engine.skill_profiles import get_skill_profile

    tags = get_skill_profile(None, main_gem).effective_element_tags(main_gem)
    mlow = main_gem.name.lower()
    desc_low = (main_gem.description or "").lower()
    asc_low = ascendancy_name.strip().lower()
    is_spell = "spell" in tags and "attack" not in tags
    is_attack = "attack" in tags
    is_minion = "minion" in tags or offense_profile == "minion_spirit"
    is_shield_atk = _is_shield_attack_skill(main_gem)
    is_ci = defense_profile in ("ci_es", "ci_evasion_es")
    has_ele_tag = any(e in tags for e in ("lightning", "cold", "fire"))
    uses_charges = any(k in mlow for k in ("falling thunder", "flicker strike", "oil barrage")) or "charge" in desc_low
    two_hand_mace_bases = {str(b.get("name", "")).strip().lower() for b in game_data.bases_by_type.get("Two Hand Mace", [])}
    one_hand_mace_bases = {str(b.get("name", "")).strip().lower() for b in game_data.bases_by_type.get("One Hand Mace", [])}
    two_hand_sword_bases = {str(b.get("name", "")).strip().lower() for b in game_data.bases_by_type.get("Two Hand Sword", [])}
    one_hand_sword_bases = {str(b.get("name", "")).strip().lower() for b in game_data.bases_by_type.get("One Hand Sword", [])}
    valid_base_names = {str(b.get("name", "")).strip().lower() for b in game_data.bases if b.get("name")}

    scored: list[UniqueCandidate] = []
    for u in game_data.uniques:
        cat = str(u.get("category", "")).lower()
        name = str(u.get("name", ""))
        base = str(u.get("base", ""))
        raw = str(u.get("raw", ""))
        if not name or not raw:
            continue
        if base and valid_base_names and base.strip().lower() not in valid_base_names and "prism of belief" not in name.lower():
            continue

        slot = _slot_compatible(
            cat,
            weapon_type,
            base=base,
            raw=raw,
            ascendancy_name=ascendancy_name,
            two_hand_mace_bases=two_hand_mace_bases,
            one_hand_mace_bases=one_hand_mace_bases,
            empty_offhand=empty_offhand,
            giants_blood_shield=giants_blood_shield,
            dual_wield=dual_wield,
            two_hand_sword_bases=two_hand_sword_bases,
            one_hand_sword_bases=one_hand_sword_bases,
        )
        if not slot:
            continue

        # Quarterstaff vs caster Staff guard (check raw too in case base had a Variant header)
        if cat == "staff":
            is_qstaff_base = "quarterstaff" in base.lower() or "quarterstaff" in raw[:300].lower()
            if weapon_type == "Quarterstaff" and not is_qstaff_base:
                continue
            if weapon_type == "Staff" and is_qstaff_base:
                continue

        price = _unique_quote(economy, name, base)
        if slot == "Unique Jewel" and "Variant: " in raw:
            from .economy import CHASE_UNIQUE_FLOOR_DIVINES
            price = max(price, CHASE_UNIQUE_FLOOR_DIVINES.get(name.lower(), 0.))
        if price > max_single:
            continue

        # Score ONLY active Current variant lines (eliminates 69-line Morior Invictus keyword spam!)
        # For Grip of Kulemak (Has Alt Variant 1..4), pre-resolve archetype-matched variants before scoring!
        nlow = name.lower()
        score_raw = (
            format_unique_for_pob(
                raw, main_gem_name=main_gem.name, slot=slot, tier_name=tier.name,
                offense_profile=offense_profile, defense_profile=defense_profile,
                element=_element_for_skill(main_gem), stat_axis=sa, is_minion=is_minion,
            )
            if (nlow == "grip of kulemak" or (nlow == "morior invictus" and sa))
            else raw
        )
        low = _active_unique_text(score_raw)
        if "cannot deal" in low or "deal no damage" in low or "maximum life becomes 1" in low:
            continue
        if is_spell and "cannot cast spells" in low:
            continue
        # Guard zero-physical weapons (e.g. Skysliver) from pure-phys / bleed / poison builds
        if "no physical damage" in low:
            if offense_profile in ("bleed", "poison") or (offense_profile != "elemental_hit" and "lightning" not in tags):
                continue
        # Widowhail (0 base Phys Bow) is a massive DPS trap on poison builds that need high flat Bow damage!
        if nlow == "widowhail" and offense_profile == "poison":
            continue
        # Plaguefinger Current variant disables Elemental Ailments -> strictly Poison builds only!
        if nlow == "plaguefinger" and offense_profile != "poison":
            continue
        # Guard Max-Hit / unmodeled-mod traps (The Flesh Poppet, Pariah's Embrace on non-minions, Prism Guardian on non-minions/CI)
        if nlow == "the flesh poppet":
            continue
        if nlow in ("pariah's embrace", "prism guardian") and (not is_minion or is_ci):
            continue
        # Wave 4 archetype-safety guards
        if nlow in ("bones of ullr", "evergrasping ring") and not is_minion:
            continue
        if nlow == "atziri's rule" and (is_ci or not is_spell):
            continue
        if nlow == "atziri's step" and is_ci:
            continue
        if nlow == "heatshiver" and (is_minion or ("cold" not in tags and offense_profile != "elemental_hit")):
            continue
        if nlow == "snakepit" and (not is_spell or "projectile" not in tags):
            continue
        if nlow == "seed of cataclysm" and (not is_spell or offense_profile != "hit_crit"):
            continue
        if nlow == "sylvan's effigy" and "companion" not in tags:
            continue
        # Blood Price 1.0 grants Blood Magic -> never equip on ES-hybrid / Mana-stack / non-Life-attack builds!
        if nlow == "blood price" and (defense_profile not in ("life_armour", "life_evasion") or sa == "mana_stack" or not is_attack):
            continue
        # Chaos Inoculation safety: NEVER equip ES-bypass (instant death!), Life-cost, Low-Life, Life-to-ES, or Chaos-Res-only uniques!
        if is_ci:
            if nlow in (
                "atziri's disdain", "ghostwrithe", "cloak of flame", "kaom's heart",
                "ming's heart", "blood price", "pariah's embrace", "prism guardian", "ryslatha's coil",
            ):
                continue
            if any(
                bad in low
                for bad in (
                    "bypass energy shield",
                    "bypasses energy shield",
                    "of maximum life as extra maximum energy shield",
                    "blood magic",
                    "costs life",
                    "cost life",
                    "spend life",
                    "when on low life",
                    "while on low life",
                    "at low life",
                    "sacrifice",
                )
            ):
                continue
            if "chaos resistance" in low and "energy shield" not in low and "to level of all" not in low and "spirit" not in low:
                continue

        syn = 0.0
        for kw, w in kws:
            if kw in low:
                syn += w
        # Boost build-defining stat-stacking, converter, trigger & unique jewel hooks
        if any(pat.search(low) for pat, _ in _UNIQUE_SCALING_HOOKS[:19]):
            syn += 4.5
        if nlow in (
            "prism of belief", "against the darkness", "heart of the well", "megalomaniac",
            "astramentis", "ingenuity", "headhunter", "original sin", "kalandra's touch",
            "svalinn", "olroth's resolve", "melting maelstrom", "the everlasting gaze",
            "beacon of azis", "from nothing", "voices", "tangletongue",
        ) or (nlow == "widowhail" and offense_profile != "poison"):
            syn += 6.0
        # Scoped PoE2 0.5 / 0.5.5 Meta Unique synergy boosts
        if nlow == "skysliver" and (offense_profile == "elemental_hit" or "lightning" in tags):
            syn += 11.0
        elif nlow == "plaguefinger" and offense_profile == "poison":
            syn += 14.0
        elif nlow == "ryslatha's coil" and (offense_profile == "bleed" or is_shield_atk) and not is_ci:
            syn += 13.0
        elif nlow == "painter's servant" and (offense_profile == "elemental_hit" or (is_attack and has_ele_tag)):
            syn += 9.5
        elif nlow == "the taming" and (offense_profile == "elemental_hit" or "twister" in mlow or (is_attack and has_ele_tag)):
            syn += 10.5
        elif nlow == "yoke of suffering" and (offense_profile == "elemental_hit" or has_ele_tag or "twister" in mlow):
            syn += 9.5
        elif nlow == "morior invictus":
            syn += 6.5
        elif nlow == "forgotten warden" and defense_profile in ("evasion_es", "ci_evasion_es", "life_evasion"):
            syn += 15.0 if defense_profile in ("evasion_es", "ci_evasion_es") else 9.0
        elif nlow == "hyrri's ire" and (
            defense_profile in ("life_evasion", "evasion_es", "ci_evasion_es")
            or offense_profile in ("elemental_hit", "poison")
            or asc_low == "witchhunter"
        ):
            syn += 10.5 if asc_low == "witchhunter" else 7.5
        elif nlow == "alpha's howl" and (
            defense_profile in ("life_evasion", "evasion_es", "ci_evasion_es")
            or offense_profile in ("elemental_hit", "minion_spirit")
            or is_minion
            or "stormblast" in mlow
            or asc_low == "witchhunter"
        ):
            syn += 17.0 if ("stormblast" in mlow or is_minion or asc_low == "witchhunter") else 15.0
        elif nlow == "darkness enthroned":
            syn += 6.5
        elif nlow == "constricting command" and is_attack:
            syn += 11.0 if (offense_profile == "bleed" or is_shield_atk) else 8.0
        elif nlow == "sacred flame" and (is_minion or offense_profile in ("elemental_hit", "ignite")):
            syn += 7.0
        elif nlow == "essentia sanguis" and is_attack and defense_profile in ("es_hybrid", "ci_es", "ci_evasion_es"):
            syn += 6.0
        # Wave 2 Verified 0.5.5 Meta Uniques
        elif nlow == "prism of belief":
            syn += 16.0 if is_minion else 5.5  # +3 skill levels on Diamond is top-tier BiS (massive on Minions & Spells!)
        elif nlow == "crown of eyes" and is_attack and (defense_profile in ("es_hybrid", "evasion_es", "ci_es", "ci_evasion_es") or weapon_type == "Talisman"):
            syn += 14.5 if weapon_type == "Talisman" else 9.5
        elif nlow == "leopold's applause" and (offense_profile in ("elemental_hit", "ignite", "bleed") or has_ele_tag or asc_low == "blood mage"):
            syn += 15.0 if (asc_low == "blood mage" or "plasma blast" in mlow) else 10.5
        elif nlow == "duality" and weapon_type == "Quarterstaff":
            syn += 14.5
        elif nlow == "serpent's egg" and uses_charges:
            syn += 15.0
        elif nlow == "vestige of darkness" and is_attack and weapon_type in ("Quarterstaff", "Talisman", "Two Hand Mace", "One Hand Mace"):
            syn += 8.5
        elif nlow in ("the surrender", "svalinn") and giants_blood_shield:
            syn += 10.0
        elif nlow == "blood price" and is_attack and defense_profile in ("life_armour", "life_evasion") and not is_ci:
            syn += 15.0 if ("physical" in tags or offense_profile in ("hit_crit", "bleed")) else 9.0
        # Wave 4 Verified 0.5 Meta Uniques
        elif nlow == "bones of ullr" and is_minion:
            syn += 18.0  # 30% Undead Reservation Efficiency (7 -> 11 Skeletal Frost Mages = 1.57x!)
        elif nlow == "evergrasping ring" and is_minion:
            syn += 16.0  # Allies in Presence gain 15-25% Extra Chaos Damage (1.18x!)
        elif nlow == "atziri's rule" and is_spell and weapon_type == "Staff" and not is_ci:
            syn += 15.0 if asc_low == "blood mage" else 11.5
        elif nlow == "heatshiver" and "cold" in tags and not is_minion and not is_ci:
            syn += 14.0
        elif nlow == "the pandemonius" and "cold" in tags and not is_minion:
            syn += 17.5  # 1.0: Inverts Frozen Enemy Ele Res + 75% Cold Pen!
        elif nlow == "snakepit" and is_spell and "projectile" in tags:
            syn += 12.5
        elif nlow == "seed of cataclysm" and is_spell and offense_profile == "hit_crit":
            syn += 15.0 if (asc_low == "blood mage" or "bone cage" in mlow) else 13.0
        elif nlow == "amor mandragora" and weapon_type == "Talisman" and ("bear" in tags or "rampage" in mlow or "shapeshift" in tags):
            syn += 19.0
        elif nlow == "atziri's step" and defense_profile in ("evasion_es", "life_evasion") and not is_ci:
            syn += 16.0 if weapon_type in ("Bow", "Spear", "Crossbow", "Quarterstaff") else 13.0
        elif nlow == "atziri's disdain" and asc_low in ("lich", "abyssal lich") and not is_ci:
            syn += 16.0  # Eternal Life Lich: ES bypass converts to unconditional Damage Reduction while ES > 0!
        elif nlow == "adonia's ego" and is_spell and (asc_low == "stormweaver" or "cold" in tags or "lightning" in tags):
            syn += 12.0
        elif nlow == "marohi erqi" and asc_low == "spirit walker" and is_minion:
            syn += 14.0  # The Mórrigan's Balance transfers 60% of Marohi Erqi's huge flat Phys to Mighty Silverfist!
        elif nlow == "cadiro's gambit" and weapon_type == "Bow" and offense_profile in ("hit_crit", "elemental_hit"):
            syn += 12.5
        elif nlow == "grip of kulemak":
            if offense_profile == "ignite" or "flameblast" in mlow:
                syn += 12.5
            elif is_spell or defense_profile == "life_armour":
                syn += 10.0
            else:
                syn += 7.0

        # v0.8.0 PoE2 0.5 Stat-Stacker Unique Synergy Boosts (verified against Data/Uniques/)
        if sa:
            if nlow == "astramentis":
                syn += 18.0 if sa in ("str_stack", "dex_stack", "int_stack") else 10.0
            elif nlow == "pillar of the caged god" and weapon_type == "Quarterstaff" and sa in ("str_stack", "dex_stack", "int_stack"):
                syn += 20.0
            elif nlow == "hand of wisdom and action" and is_attack and sa in ("int_stack", "dex_stack"):
                syn += 22.0 if sa == "int_stack" else 18.0
            elif nlow == "black sun crest":
                syn += 16.0 if sa in ("str_stack", "dex_stack", "int_stack") else 8.0
            elif nlow == "morior invictus":
                syn += 11.5  # stacks on top of baseline +6.5 -> +18.0 total
            elif nlow in ("ingenuity", "kalandra's touch"):
                syn += 14.0
            elif nlow == "brutus' lead sprinkler" and sa == "str_stack" and weapon_type == "One Hand Mace":
                syn += 20.0
            elif nlow == "titanrot cataphract" and sa == "str_stack":
                syn += 15.0
            elif nlow == "facebreaker" and sa == "str_stack" and weapon_type == "Unarmed":
                syn += 18.0
            elif nlow == "the whispering ice" and sa == "int_stack" and is_spell and weapon_type == "Staff":
                syn += 15.0
            elif nlow == "dream fragments" and sa in ("mana_stack", "int_stack"):
                syn += 20.0 if sa == "mana_stack" else 6.0
            elif nlow == "melting maelstrom" and sa == "mana_stack":
                syn += 15.0
            elif nlow == "the everlasting gaze" and sa in ("mana_stack", "int_stack"):
                syn += 16.0 if sa == "mana_stack" else 9.0
            elif nlow == "cloak of defiance" and sa == "mana_stack" and not is_ci:
                syn += 16.0
            elif nlow == "midnight braid" and sa == "mana_stack":
                syn += 11.0
            elif nlow == "beacon of azis" and sa == "mana_stack":
                syn += 12.0
            elif nlow == "polcirkeln" and sa in ("mana_stack", "str_stack") and ("cold" in tags or offense_profile == "elemental_hit"):
                syn += 9.0
            elif nlow == "call of the brotherhood" and sa in ("int_stack", "mana_stack") and is_spell and ("lightning" in tags or "cold" in tags):
                syn += 8.0
            elif nlow == "twisted empyrean" and sa == "mana_stack" and weapon_type == "Two Hand Mace":
                syn += 12.0

        if slot != "Weapon 1":
            syn += 1.0
        min_syn = 2.0 if slot in ("Unique Jewel", "Flask 1", "Flask 2", "Charm 1") else 3.5
        if syn < min_syn:
            continue

        pob_raw = format_unique_for_pob(
            raw, main_gem_name=main_gem.name, slot=slot, tier_name=tier.name,
            offense_profile=offense_profile, defense_profile=defense_profile,
            element=_element_for_skill(main_gem), stat_axis=sa, is_minion=is_minion,
        )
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
        if per_slot_limit is not None and per_slot.get(cand.slot, 0) >= per_slot_limit:
            continue
        picked.append(cand)
        per_slot[cand.slot] = per_slot.get(cand.slot, 0) + 1
    return picked


_ELE_RES_RE = re.compile(r"^\+(\d+)% to (Fire|Cold|Lightning) Resistance$")
_ATTR_MOD_RE = re.compile(r"^\+(\d+) to (Strength|Dexterity|Intelligence)$")


def _allowed_single_attrs_for_item(
    slot: str,
    raw: str,
    game_data: GameData | None = None,
) -> set[str]:
    """Return legal single-attribute suffixes (`Strength`/`Dexterity`/`Intelligence`) for a PoE2 rare slot/base."""
    if slot in ("Ring 1", "Ring 2", "Ring 3", "Amulet"):
        return {"Strength", "Dexterity", "Intelligence"}
    if slot == "Belt":
        return {"Strength"}

    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    base_name = lines[2] if len(lines) >= 3 and lines[0].startswith("Rarity:") else (lines[1] if len(lines) >= 2 else "")
    base_low = base_name.lower()
    raw_low = raw.lower()

    if "quiver" in base_low:
        return {"Dexterity"}
    if "focus" in base_low:
        return {"Intelligence"}

    # Check exact GameData base record when available
    if game_data is not None and base_name:
        for btype, blist in game_data.bases_by_type.items():
            for b in blist:
                if str(b.get("name", "")).strip().lower() == base_low:
                    arm = b.get("armour") or {}
                    allowed: set[str] = set()
                    if btype in ("Body Armour", "Helmet", "Gloves", "Boots", "Shield"):
                        if int(arm.get("Armour") or arm.get("ArmourBaseMin") or 0) > 0:
                            allowed.add("Strength")
                        if int(arm.get("Evasion") or arm.get("EvasionBaseMin") or 0) > 0:
                            allowed.add("Dexterity")
                        if int(arm.get("EnergyShield") or arm.get("EnergyShieldBaseMin") or 0) > 0:
                            allowed.add("Intelligence")
                        if btype == "Helmet":
                            allowed.add("Intelligence")
                        elif btype == "Gloves":
                            allowed.add("Dexterity")
                        return allowed or {"Strength", "Dexterity", "Intelligence"}
                    if btype in ("Wand", "Staff"):
                        return {"Intelligence"}
                    if btype == "Sceptre":
                        return {"Strength", "Intelligence"}
                    if btype == "Bow":
                        return {"Dexterity"}
                    if btype in ("Crossbow", "Spear"):
                        return {"Strength", "Dexterity"}
                    if btype in ("One Hand Mace", "Two Hand Mace"):
                        return {"Strength"}
                    if btype == "Talisman":
                        return {"Strength", "Intelligence"}
                    break

    # Fallback inference from slot & mod lines when game_data is not passed
    if slot in ("Body Armour", "Helmet", "Gloves", "Boots", "Shield", "Weapon 2"):
        allowed = set()
        if "armour" in raw_low or "tower shield" in base_low or "crest shield" in base_low or "targe" in base_low:
            allowed.add("Strength")
        if "evasion" in raw_low or "buckler" in base_low or "targe" in base_low:
            allowed.add("Dexterity")
        if "energy shield" in raw_low or "crest shield" in base_low or "focus" in base_low:
            allowed.add("Intelligence")
        if slot == "Helmet":
            allowed.add("Intelligence")
        elif slot == "Gloves":
            allowed.add("Dexterity")
        if allowed:
            return allowed
    if slot == "Weapon 1":
        if "wand" in base_low or ("staff" in base_low and "quarterstaff" not in base_low):
            return {"Intelligence"}
        if "sceptre" in base_low:
            return {"Strength", "Intelligence"}
        if "bow" in base_low and "crossbow" not in base_low:
            return {"Dexterity"}
        if "crossbow" in base_low or "spear" in base_low:
            return {"Strength", "Dexterity"}
        if "mace" in base_low or "club" in base_low or "hammer" in base_low or "maul" in base_low:
            return {"Strength"}
        if "quarterstaff" in base_low:
            return {"Dexterity", "Intelligence"}
    return set()


def rebalance_rare_suffixes(
    items: list[dict[str, str]],
    unique_slots: set[str],
    stats: BuildStats,
    target_ele_res: float = 75.0,
    game_data: GameData | None = None,
    locked_slots: set[str] | None = None,
) -> tuple[list[dict[str, str]], bool]:
    """Honestly rebalance resistance & attribute suffixes across remaining RARE slots after equipping uniques.

    Strictly 1-for-1 swaps (never adds extra affixes, never raises roll values, never modifies Unique or locked slots):
    - If an elemental resistance is below `target_ele_res` while another resistance is capped with spare rare
      suffix lines, swaps one `+X% to <Donor> Resistance` suffix on a remaining rare to `+<X>% to <Deficit> Resistance`.
    - If a Strength/Dexterity/Intelligence gem or gear requirement isn't met while another attribute has surplus,
      swaps one `+Y to <Surplus>` suffix on a remaining rare to `+Y to <Deficit>`.
    """
    out = [dict(it) for it in items]
    changed = False
    protected_slots = set(unique_slots) | set(locked_slots or ())

    # Identify mutable rare slots (never Weapon Swap mirrors directly; sync swaps after)
    rare_indices = [
        idx
        for idx, it in enumerate(out)
        if it.get("slot") not in protected_slots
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
            slot_name = str(out[idx].get("slot", ""))
            allowed_attrs = _allowed_single_attrs_for_item(slot_name, out[idx]["raw"], game_data=game_data)
            if need_attr not in allowed_attrs:
                continue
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
    locked_uniques: set[str] | None = None,
) -> tuple[dict[str, Any], EvaluationResult]:
    """If an evaluated spec with uniques has a res/attr deficit, run 1 honest rare-suffix rebalance pass."""
    locked_slots = _locked_unique_slots(spec.get("items") or [], None, "", locked_uniques)
    protected_slots = set(unique_slots) | locked_slots
    if not ev.ok or not protected_slots or not _needs_suffix_rebalance(ev.stats, target_ele_res):
        return spec, ev
    rebal_items, changed = rebalance_rare_suffixes(
        spec.get("items") or [], protected_slots, ev.stats, target_ele_res, locked_slots=locked_slots
    )
    if not changed:
        return spec, ev
    new_spec = dict(spec)
    new_spec["items"] = rebal_items
    ev2 = worker.evaluate_spec(new_spec)
    if ev2.ok:
        return new_spec, ev2
    return spec, ev


_REPLACEABLE_RARE_SUFFIX_PATS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\+\d+ to (Strength|Dexterity|Intelligence)$"),
    re.compile(r"^\+\d+ to all Attributes$"),
    re.compile(r"^\+\d+% to Chaos Resistance$"),
    re.compile(r"^\d+% increased Flask (?:Charges gained|Life Recovery rate|Mana Recovery rate)$"),
    re.compile(r"^\d+% increased Rarity of Items found$"),
    re.compile(r"^\+\d+ to Accuracy Rating$"),
    re.compile(r"^Leech(?:es)? [\d.]+% of Physical(?: Attack)? Damage as (?:Life|Mana)$"),
    re.compile(r"^\d+% increased Mana Regeneration Rate$"),
    re.compile(r"^Gain Deflection Rating equal to \d+% of Evasion Rating$"),
    re.compile(r"^\d+% increased Critical (?:Damage Bonus|Hit Chance(?: for Spells)?)$"),
    re.compile(r"^\d+% increased (?:Cast|Attack|Projectile) Speed$"),
    re.compile(r"^Minions have \d+% increased (?:Critical Hit Chance|Critical Damage Bonus|Cooldown Recovery Rate)$"),
    re.compile(r"^\+\d+% to (Fire|Cold|Lightning) Resistance$"),
)


def repair_rare_item_attributes(
    worker: PoBWorker,
    game_data: GameData,
    spec: dict[str, Any],
    ev: EvaluationResult,
    rare_tier: str = "endgame",
    target_ele_res: float = 75.0,
    locked_uniques: set[str] | None = None,
) -> tuple[dict[str, Any], EvaluationResult, dict[str, str]]:
    """Deterministically inject legal tier-capped `+Attribute` suffixes onto equipped rare items to cure shortfalls.

    Strictly 1-for-1 suffix replacement (never exceeds 3 suffixes, never touches Unique/locked slots, and verifies
    in Headless PoB2 that Elemental Resistances remain >= `target_ele_res`). Returns `(spec, ev, modified_slots_raw)`.
    """
    from poe2_engine.gear import TIER_MODS

    if not ev.ok:
        return spec, ev, {}

    def _shortfalls(st: BuildStats) -> dict[str, float]:
        return {
            "Strength": max(0.0, st.req_str - st.str_val),
            "Dexterity": max(0.0, st.req_dex - st.dex_val),
            "Intelligence": max(0.0, st.req_int - st.int_val),
        }

    sh = _shortfalls(ev.stats)
    if sum(sh.values()) <= 1e-4:
        return spec, ev, {}

    t_cfg = TIER_MODS.get(rare_tier, TIER_MODS.get("endgame", {}))
    attr_roll = min(33, max(10, int(t_cfg.get("attr", 30))))
    locked_slots = _locked_unique_slots(spec.get("items") or [], None, "", locked_uniques)

    work_spec = copy.deepcopy(spec)
    cur_ev = ev
    modified_raw: dict[str, str] = {}

    # Prefer jewellery/belt first, then armour slots
    slot_order = ("Ring 2", "Ring 1", "Ring 3", "Amulet", "Belt", "Helmet", "Gloves", "Boots", "Body Armour")
    for _pass in range(6):
        sh = _shortfalls(cur_ev.stats)
        need_pairs = sorted(((v, k) for k, v in sh.items() if v > 1e-4), reverse=True)
        if not need_pairs:
            break
        _, need_attr = need_pairs[0]

        items = [dict(it) for it in (work_spec.get("items") or [])]
        idx_by_slot = {
            str(it.get("slot", "")): idx
            for idx, it in enumerate(items)
            if str(it.get("slot", "")) not in locked_slots
            and "Swap" not in str(it.get("slot", ""))
            and "Rarity: UNIQUE" not in str(it.get("raw", ""))
        }

        applied = False
        for slot_name in slot_order:
            idx = idx_by_slot.get(slot_name)
            if idx is None:
                continue
            raw = str(items[idx].get("raw", ""))
            allowed = _allowed_single_attrs_for_item(slot_name, raw, game_data=game_data)
            if need_attr not in allowed:
                continue
            lines = raw.splitlines()
            # If this item already has a lower roll of `need_attr` (or `+all Attributes` won't conflict), skip duplicate single-attr
            already_has_need = False
            implicits_end = 0
            for li, ln in enumerate(lines):
                s_ln = ln.strip()
                if s_ln.startswith("Implicits:"):
                    try:
                        imp_n = int(s_ln.split(":", 1)[1].strip())
                    except ValueError:
                        imp_n = 0
                    implicits_end = li + 1 + imp_n
                    break
            explicit_range = range(max(implicits_end, 3), len(lines))
            for li in explicit_range:
                m_at = _ATTR_MOD_RE.match(lines[li].strip())
                if m_at and m_at.group(2) == need_attr:
                    if int(m_at.group(1)) >= attr_roll:
                        already_has_need = True
                    break
            if already_has_need:
                continue

            # Try candidate suffix lines in priority order
            cand_line_indices: list[int] = []
            for pat in _REPLACEABLE_RARE_SUFFIX_PATS:
                for li in explicit_range:
                    s_ln = lines[li].strip()
                    m = pat.match(s_ln)
                    if not m:
                        continue
                    # Never overwrite an attribute that doesn't have surplus over its own requirement!
                    m_attr = _ATTR_MOD_RE.match(s_ln)
                    if m_attr:
                        a_name = m_attr.group(2)
                        a_val = int(m_attr.group(1))
                        if a_name == need_attr:
                            cand_line_indices.insert(0, li)
                            continue
                        have_map = {
                            "Strength": cur_ev.stats.str_val,
                            "Dexterity": cur_ev.stats.dex_val,
                            "Intelligence": cur_ev.stats.int_val,
                        }
                        req_map = {
                            "Strength": cur_ev.stats.req_str,
                            "Dexterity": cur_ev.stats.req_dex,
                            "Intelligence": cur_ev.stats.req_int,
                        }
                        if have_map[a_name] - req_map[a_name] < a_val:
                            continue
                    if li not in cand_line_indices:
                        cand_line_indices.append(li)

            for li in cand_line_indices:
                trial_lines = list(lines)
                trial_lines[li] = f"+{attr_roll} to {need_attr}"
                trial_items = [dict(it) for it in items]
                trial_items[idx]["raw"] = "\n".join(trial_lines)
                trial_spec = dict(work_spec)
                trial_spec["items"] = trial_items
                trial_spec["includeExports"] = False
                ev_try = worker.evaluate_spec(trial_spec)
                if not ev_try.ok:
                    continue
                # Must strictly reduce total attribute shortfall and keep Elemental Resistances intact!
                old_min_res = min(cur_ev.stats.fire_res, cur_ev.stats.cold_res, cur_ev.stats.lightning_res)
                new_min_res = min(ev_try.stats.fire_res, ev_try.stats.cold_res, ev_try.stats.lightning_res)
                res_floor = min(target_ele_res - 0.5, old_min_res - 0.5)
                if new_min_res < res_floor:
                    continue
                new_sh = _shortfalls(ev_try.stats)
                if sum(new_sh.values()) < sum(sh.values()) - 0.5 and all(new_sh[k] <= sh[k] + 0.5 for k in sh):
                    work_spec["items"] = trial_items
                    cur_ev = ev_try
                    modified_raw[slot_name] = trial_items[idx]["raw"]
                    applied = True
                    break
            if applied:
                break
        if not applied:
            break

    return work_spec, cur_ev, modified_raw


def _replace_slot_item(items: list[dict[str, str]], slot: str, raw: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    replaced = False
    swap_slot = "Weapon 1 Swap" if slot == "Weapon 1" else ("Weapon 2 Swap" if slot == "Weapon 2" else None)
    current_raw = next((it["raw"] for it in items if it["slot"] == slot), None)
    replaced_swap = False
    for it in items:
        if it["slot"] == slot:
            out.append({"slot": slot, "raw": raw})
            replaced = True
        elif swap_slot and it["slot"] == swap_slot:
            # Keep a separately equipped alternate weapon, but update a mirror.
            out.append({"slot": swap_slot, "raw": raw} if it["raw"] == current_raw else dict(it))
            replaced_swap = True
        else:
            out.append(dict(it))
    if not replaced:
        out.append({"slot": slot, "raw": raw})
    if swap_slot and not replaced_swap:
        out.append({"slot": swap_slot, "raw": raw})
    return out


def _dual_unique_trials(gear, candidates, used, tier, rare_credit, main_gem, element, stat_axis,
                        already_probed=()):
    """Try individual hands and matched pairs even when one main-hand swap lost."""
    if not gear.dual_wield:
        return
    slots = {it["slot"]: it["raw"] for it in gear.items}
    for candidate in candidates:
        if candidate.slot != "Weapon 1":
            continue
        for hands in (("Weapon 1",), ("Weapon 2",), ("Weapon 1", "Weapon 2")):
            if hands == ("Weapon 1",) and candidate.name in already_probed:
                continue
            if len(gear.equipped_uniques) + len(hands) > tier.max_uniques:
                continue
            if any(slot not in slots or slot in used or slot + " Swap" in used
                   or not slots[slot].lower().startswith("rarity: rare") for slot in hands):
                continue
            price = gear.estimated_divines + len(hands) * (candidate.divine_price - rare_credit)
            if candidate.divine_price > tier.max_unique_divines or price > tier.max_divines + 1e-6:
                continue
            trial = copy.deepcopy(gear)
            trial.estimated_divines = round(max(0., price), 2)
            for slot in hands:
                raw = format_unique_for_pob(
                    candidate.pob_raw, replaced_rare_raw=slots[slot], main_gem_name=main_gem.name,
                    slot=slot, tier_name=tier.name, offense_profile=gear.offense_profile,
                    defense_profile=gear.defense_profile, element=element, stat_axis=stat_axis,
                )
                trial.items = _replace_slot_item(trial.items, slot, raw)
                trial.equipped_uniques.append(dict(name=candidate.name, slot=slot, base=candidate.base,
                                                   divines=candidate.divine_price))
            yield trial, set(hands)


def _trim_unusable_charms(gear: GearPlan, protected: set[str], preserve_slots: bool) -> bool:
    """Never score a charm without a slot or evict a protected item."""
    usable = cap_charms_to_belt(gear.items)
    if len(usable) == len(gear.items):
        return True
    lost = {i["slot"] for i in gear.items} - {i["slot"] for i in usable}
    if preserve_slots or lost & protected:
        return False
    gear.items = usable
    return True


_TRIAL_CONDITIONS = frozenset({
    "conditionLeeching", "conditionLeechingLife", "conditionLeechingMana",
    "conditionHaveEnergyShield", "conditionEnemyIgnited", "conditionEnemyShocked",
    "conditionEnemyArmourBroken", "multiplierRage", "multiplierUruksSmeltingStacks",
})


def _reprice_loaded_unique(
    worker: PoBWorker,
    loaded: dict[str, Any],
    revised: dict[str, Any],
) -> EvaluationResult | None:
    """Apply earned combat conditions to the immediately preceding full trial.

    An empty skills patch keeps the loaded socket groups, including item-granted
    skills. The bridge replaces config inputs and recomputes output and requested
    witnesses. Only use this for an unchanged build with a known active loadout.
    """
    fast = getattr(worker, "evaluate_skills_fast", None)
    if (not fast or revised.get("includeExports") or not revised.get("skills")
            or not isinstance(loaded.get("config"), dict) or not isinstance(revised.get("config"), dict)
            or loaded.keys() != revised.keys()
            or any(loaded[k] != revised[k] for k in loaded if k != "config")):
        return None
    before, after = loaded["config"], revised["config"]
    if any(k not in before or k not in after or before[k] != after[k]
           for k in (before.keys() | after.keys()) - _TRIAL_CONDITIONS):
        return None
    try:
        result = fast([], config=after, include_group_witness=bool(revised.get("includeGroupWitness")))
    except PoBRuntimeError:
        return None
    if not result.ok or result.stats.disabled_item_slots:
        return None
    return result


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
    empty_offhand: bool | None = None,
    giants_blood_shield: bool | None = None,
    locked_uniques: set[str] | None = None,
    stat_axis: str = "",
    preserve_slots: bool = False,
    screen_trace: dict[str, Any] | None = None,
) -> tuple[GearPlan, EvaluationResult, BuildScore]:
    """Test budget-legal PoE2 unique item swaps directly in Headless PoB2 and keep strict upgrades."""
    tier = unique_search_tier(tier, max_divines_override)
    budget_cap = tier.max_divines
    if tier.is_ssf or not tier.allow_uniques or tier.max_uniques <= 0 or budget_cap <= 0.0:
        return gear_plan, baseline_eval, baseline_score

    remaining = max(0.0, budget_cap - gear_plan.estimated_divines)
    # Allow reallocating part of the rare budget toward a strong unique (replacing a rare slot saves ~12% rare cost)
    slot_rare_savings = _rare_slot_credit(gear_plan)
    effective_rem = remaining + slot_rare_savings
    if effective_rem <= 0.02:
        return gear_plan, baseline_eval, baseline_score

    eff_empty_offhand = _is_empty_offhand_plan(gear_plan, empty_offhand)
    eff_gb_shield = _is_giants_blood_shield_plan(gear_plan, giants_blood_shield)
    eff_dual_wield = _is_dual_wield_plan(gear_plan)
    eff_stat_axis = _normalize_stat_axis(stat_axis or getattr(gear_plan, "stat_axis", ""))
    heur_candidates = rank_candidate_uniques(
        game_data=game_data,
        economy=economy,
        main_gem=main_gem,
        weapon_type=gear_plan.weapon_type,
        defense_profile=gear_plan.defense_profile,
        tier=tier,
        remaining_divines=effective_rem,
        limit=max(4, candidate_limit // 2),
        offense_profile=gear_plan.offense_profile,
        ascendancy_name=asc.name,
        empty_offhand=eff_empty_offhand,
        giants_blood_shield=eff_gb_shield,
        dual_wield=eff_dual_wield,
        stat_axis=eff_stat_axis,
    )

    # Engine v2 Exhaustive PoB2 Batch Unique Screening (`ENGINE_SCORE_ITEMS`):
    # Screen ALL budget-legal, slot-compatible equipment uniques in a single Lua batch call (~250ms)
    # so zero uniques are ever dropped by missing handwritten `elif` synergy rules!
    locked_uniques_slots_pre = _locked_unique_slots(gear_plan.items, gear_plan.equipped_uniques, gear_plan.unique_jewel_raw, locked_uniques)
    pob_batch_winners: list[UniqueCandidate] = []
    dual_pool: list[tuple[float, UniqueCandidate]] = []
    if screen_trace is not None:
        screen_trace.update(budget_cap=budget_cap, per_item_cap=tier.max_unique_divines, filters=[], trials=[],
                            remaining=effective_rem, batch={}, heuristic=[c.name for c in heur_candidates])
    if hasattr(worker, "score_items") and baseline_eval.ok:
        max_single = min(effective_rem, tier.max_unique_divines)
        two_hand_mace_bases = {str(b.get("name", "")).strip().lower() for b in game_data.bases_by_type.get("Two Hand Mace", [])}
        one_hand_mace_bases = {str(b.get("name", "")).strip().lower() for b in game_data.bases_by_type.get("One Hand Mace", [])}
        two_hand_sword_bases = {str(b.get("name", "")).strip().lower() for b in game_data.bases_by_type.get("Two Hand Sword", [])}
        one_hand_sword_bases = {str(b.get("name", "")).strip().lower() for b in game_data.bases_by_type.get("One Hand Sword", [])}
        valid_base_names = {str(b.get("name", "")).strip().lower() for b in game_data.bases if b.get("name")}
        is_ci_prof = gear_plan.defense_profile in ("ci_es", "ci_evasion_es")
        main_elem_probe = _element_for_skill(main_gem)
        slot_raw_lookup = {str(it.get("slot", "")): str(it.get("raw", "")) for it in gear_plan.items}

        batch_payload: list[dict[str, Any]] = []
        cand_by_id: dict[str, UniqueCandidate] = {}
        for u in game_data.uniques:
            cat = str(u.get("category", "")).lower()
            name = str(u.get("name", ""))
            base = str(u.get("base", ""))
            raw = str(u.get("raw", ""))
            event = dict(name=name,base=base,status="missing_input")
            if screen_trace is not None:
                screen_trace["filters"].append(event)
            if not name or not raw:
                continue
            if base and valid_base_names and base.strip().lower() not in valid_base_names:
                event["status"]="unknown_base"
                continue
            slot = _slot_compatible(
                cat,
                gear_plan.weapon_type,
                base=base,
                raw=raw,
                ascendancy_name=asc.name,
                two_hand_mace_bases=two_hand_mace_bases,
                one_hand_mace_bases=one_hand_mace_bases,
                empty_offhand=eff_empty_offhand,
                giants_blood_shield=eff_gb_shield,
                dual_wield=eff_dual_wield,
                two_hand_sword_bases=two_hand_sword_bases,
                one_hand_sword_bases=one_hand_sword_bases,
                is_minion=("minion" in set(main_gem.tags)),
            )
            if not slot or slot in ("Unique Jewel", "Flask 1", "Flask 2", "Charm 1", "Charm 2"):
                event.update(status="other_slot_stage" if slot else "incompatible_slot",slot=slot)
                continue
            if cat == "staff":
                is_qs_b = "quarterstaff" in base.lower() or "quarterstaff" in raw[:300].lower()
                if (gear_plan.weapon_type == "Quarterstaff") != is_qs_b:
                    event["status"]="staff_family"
                    continue
            price = _unique_quote(economy, name, base)
            event.update(slot=slot,price=price,cap=max_single)
            if price > max_single:
                event["status"]="over_budget"
                continue
            if "source: no longer obtainable" in raw.lower():
                event["status"]="unobtainable"
                continue
            low_u = _active_unique_text(raw)
            event["status"]="mechanic_filter"
            if "cannot deal" in low_u or "deal no damage" in low_u or "maximum life becomes 1" in low_u:
                continue
            if ("can't use body armour" in low_u or "cannot use body armour" in low_u) and (
                "Body Armour" in locked_uniques_slots_pre
                or any(
                    "lead me through grace" in str(game_data.nodes.get(int(nid), {}).get("name", "")).lower()
                    for nid in (nodes or ())
                )
            ):
                continue
            if is_ci_prof and ("sacrifice" in low_u and "life" in low_u and "energy shield" not in low_u):
                continue
            probe_slot = "Ring 1" if slot == "Ring 1" else slot
            pob_raw = format_unique_for_pob(
                raw,
                replaced_rare_raw=slot_raw_lookup.get(probe_slot, ""),
                main_gem_name=main_gem.name,
                slot=probe_slot,
                tier_name=tier.name,
                offense_profile=gear_plan.offense_profile,
                defense_profile=gear_plan.defense_profile,
                element=main_elem_probe,
                stat_axis=eff_stat_axis,
                is_minion=("minion" in set(main_gem.tags)),
            )
            if not pob_raw:
                event["status"]="format_failed"
                continue
            event["status"]="submitted"
            batch_payload.append({"id": name, "slot": probe_slot, "raw": pob_raw})
            if screen_trace is not None:
                screen_trace["batch"][name] = dict(slot=probe_slot, price=price)
            cand_by_id[name] = UniqueCandidate(
                name=name,
                base=base,
                category=cat,
                slot=slot,
                divine_price=round(price, 3),
                synergy_score=10.0,
                # The batch payload already contains the probe slot's runes.
                # Reformat from the source once the actual slot is known.
                pob_raw=pob_raw if slot == "Unique Jewel" else raw,
            )

        if batch_payload:
            # Ensure worker currently holds baseline build before batch-scoring items
            base_probe_spec = build_spec_fn(
                cls, asc, tier.character_level, main_gem, supports, spirit_gems, gear_plan,
                nodes, attribute_choices, tier.gem_level, tier.gem_quality, config or HONEST_BOSS_CONFIG,
                utility_groups=utility_groups,
            )
            ev_warm = worker.evaluate_spec(base_probe_spec)
            if ev_warm.ok:
                batch_res = worker.score_items(batch_payload)
                if batch_res.get("ok") and batch_res.get("baseline"):
                    b_sum = batch_res["baseline"]
                    b_dps = max(1.0, float(b_sum.get("dps", 1.0) or 1.0))
                    b_ehp = max(1.0, float(b_sum.get("ehp", 1.0) or 1.0))
                    b_sp = float(b_sum.get("spiritUnreserved", 0.0) or 0.0)
                    import math

                    ranked_batch: list[tuple[float, UniqueCandidate]] = []
                    for uname, sc_dict in (batch_res.get("scores") or {}).items():
                        uc = cand_by_id.get(uname)
                        if uc is None or not isinstance(sc_dict, dict):
                            continue
                        c_dps = max(1.0, float(sc_dict.get("dps", 0.0) or 0.0))
                        c_ehp = max(1.0, float(sc_dict.get("ehp", 0.0) or 0.0))
                        c_sp_unres = float(sc_dict.get("spiritUnreserved", 0.0) or 0.0)
                        _is_minion_mace_scp = (
                            uc.slot == "Weapon 1"
                            and gear_plan.weapon_type == "Sceptre"
                            and "minion" in set(main_gem.tags)
                            and uc.category == "mace"
                        )
                        if c_sp_unres < -1.0 and b_sp >= 0.0 and not _is_minion_mace_scp:
                            if screen_trace is not None:
                                screen_trace["batch"][uname]["rejected"] = "insufficient_spirit"
                            continue
                        # Credit both DPS lift and EHP lift (plus Spirit gain for persistent minion builds)
                        dps_log = math.log(c_dps / b_dps)
                        ehp_log = math.log(c_ehp / b_ehp)
                        sp_gain = max(0.0, c_sp_unres - b_sp)
                        sp_bonus = (0.012 * sp_gain) if ("minion" in set(main_gem.tags)) else 0.0
                        # Softly discount un-rebalanced >45% elemental resistance drops (rebalance_rare_suffixes recovers ~30-45%)
                        res_drop = max(
                            0.0,
                            (
                                max(0.0, tier.target_min_ele_res - float(sc_dict.get("fireRes", 75.0)))
                                + max(0.0, tier.target_min_ele_res - float(sc_dict.get("coldRes", 75.0)))
                                + max(0.0, tier.target_min_ele_res - float(sc_dict.get("lightningRes", 75.0)))
                            ) - 42.0,
                        )
                        pob_val = 1.45 * dps_log + 0.55 * max(-0.35, ehp_log) + sp_bonus - 0.004 * res_drop
                        if screen_trace is not None:
                            screen_trace["batch"][uname].update(score=pob_val, dps_ratio=c_dps / b_dps,
                                                               ehp_ratio=c_ehp / b_ehp)
                        if eff_dual_wield and uc.slot == "Weapon 1":
                            # Preserve the unsocketed source. A second weapon must inherit
                            # its own slot's runes, never the main hand's limited rune.
                            source = game_data.uniques_by_name.get(uc.name, {})
                            if source.get("base") == uc.base and source.get("raw"):
                                dual_pool.append((pob_val, replace(uc, pob_raw=source["raw"])))
                        if pob_val > 0.015 or dps_log > 0.04 or ehp_log > 0.10 or _is_minion_mace_scp:
                            ranked_batch.append((pob_val, replace(uc, synergy_score=round(10.0 + 25.0 * pob_val, 2))))
                    ranked_batch.sort(key=lambda x: x[0], reverse=True)
                    per_slot_b: dict[str, int] = {}
                    for _val, uc in ranked_batch:
                        if len(pob_batch_winners) >= candidate_limit:
                            break
                        if per_slot_b.get(uc.slot, 0) >= 2:
                            continue
                        pob_batch_winners.append(uc)
                        per_slot_b[uc.slot] = per_slot_b.get(uc.slot, 0) + 1

    seen_u_names: set[str] = set()
    candidates: list[UniqueCandidate] = []
    for uc in [*pob_batch_winners, *heur_candidates]:
        if uc.name.lower() not in seen_u_names:
            candidates.append(uc)
            seen_u_names.add(uc.name.lower())
        if len(candidates) >= max(candidate_limit, 10):
            break
    ranked_weapons = sorted(dual_pool, key=lambda pair: pair[0], reverse=True)
    shortlist = [c for _, c in ranked_weapons[:max(0, min(6, candidate_limit))]]
    if screen_trace is not None:
        screen_trace.update(single=[c.name for c in candidates], dual=[c.name for c in shortlist])
    if not candidates and not dual_pool and not gear_plan.equipped_uniques:
        return gear_plan, baseline_eval, baseline_score

    cfg = config or HONEST_BOSS_CONFIG
    cur_gear = copy.deepcopy(gear_plan)
    best_eval = baseline_eval
    best_score = baseline_score
    locked_slots = _locked_unique_slots(cur_gear.items, cur_gear.equipped_uniques, cur_gear.unique_jewel_raw, locked_uniques)
    used_slots: set[str] = {u["slot"] for u in cur_gear.equipped_uniques} | locked_slots
    is_perm_spirit_minion = (
        "minion" in set(main_gem.tags)
        and "persistent" in set(main_gem.tags)
        and main_gem.name.lower() != "manifest weapon"
    )
    main_elem = _element_for_skill(main_gem)

    def _eval_unique_spec(spec_in: dict[str, Any]) -> EvaluationResult:
        """Evaluate spec in PoB2, dynamically solving exact Spirit-legal count for permanent minions (e.g. Bones of Ullr)."""
        if not is_perm_spirit_minion or not spec_in.get("skills"):
            return worker.evaluate_spec(spec_in)
        s1 = dict(spec_in)
        s1["skills"] = [dict(g) for g in spec_in["skills"]]
        s1["skills"][0] = dict(s1["skills"][0])
        s1["skills"][0]["gems"] = [dict(g) for g in s1["skills"][0]["gems"]]
        if not s1["skills"][0]["gems"]:
            return worker.evaluate_spec(spec_in)
        s1["skills"][0]["gems"][0]["count"] = 1
        ev1 = worker.evaluate_spec(s1)
        if not ev1.ok or ev1.stats.spirit_unreserved <= 0:
            return ev1
        u1 = ev1.stats.spirit_unreserved
        s2 = dict(s1)
        s2["skills"] = [dict(g) for g in s1["skills"]]
        s2["skills"][0] = dict(s2["skills"][0])
        s2["skills"][0]["gems"] = [dict(g) for g in s2["skills"][0]["gems"]]
        s2["skills"][0]["gems"][0]["count"] = 2
        ev2 = worker.evaluate_spec(s2)
        if not ev2.ok:
            return ev1
        cost_each = u1 - ev2.stats.spirit_unreserved
        if cost_each <= 1.0:
            return ev1
        mc = max(1, min(16, 1 + int(u1 // cost_each)))
        if mc == 1:
            return ev1
        if mc == 2:
            return ev2
        sm = dict(s1)
        sm["skills"] = [dict(g) for g in s1["skills"]]
        sm["skills"][0] = dict(sm["skills"][0])
        sm["skills"][0]["gems"] = [dict(g) for g in sm["skills"][0]["gems"]]
        sm["skills"][0]["gems"][0]["count"] = mc
        ev_m = worker.evaluate_spec(sm)
        return ev_m if ev_m.ok else ev1

    def _slot_raw(items_list: list[dict[str, str]], slot_name: str) -> str:
        for it in items_list:
            if it.get("slot") == slot_name:
                return str(it.get("raw", ""))
        return ""

    def _resolve_target_slot(cand_slot: str, used: set[str], items_list: list[dict[str, str]]) -> str | None:
        if cand_slot == "Ring 1":
            for rslot in ("Ring 1", "Ring 2", "Ring 3"):
                if rslot not in used and any(it.get("slot") == rslot for it in items_list):
                    return rslot
            return None
        return None if cand_slot in used else cand_slot

    is_freeze_consume_main = main_gem.name.strip().lower() in ("fragmentation rounds", "glacial lance", "snipe") or any(
        "biting frost" in s.name.lower() for s in supports
    )

    def _is_unfunded_life_drain(st: BuildStats) -> bool:
        eff_drain = st.effective_life_drain_per_sec()
        eff_rec = max(0.0, st.life_regen) + max(0.0, st.life_leech_rate) + max(0.0, st.life_on_hit_rate)
        return eff_drain > 5.0 and eff_rec < 0.5 * eff_drain

    def _eval_witnessed_unique_trial(
        trial_gear: GearPlan,
        trial_used_slots: set[str],
        *,
        check_life_drain: bool = True,
    ) -> tuple[GearPlan, EvaluationResult, BuildScore, dict[str, Any]] | None:
        """Evaluate a candidate GearPlan with live PoB2 group witnesses, re-derived earned config,
        disabled-slot resolution (e.g. Bringer of Rain), resistance suffix rebalance, and Freeze duty cycle.
        """
        from poe2_engine.optimizer import infer_earned_config
        from poe2_engine.verifier import compute_freeze_duty_cycle, restore_earned_mark_buffs, suspend_mark_buffs

        if not _trim_unusable_charms(trial_gear, trial_used_slots, preserve_slots):
            return None
        sup_name_list = [s.name for s in supports]
        need_grp_witness = is_freeze_consume_main
        cfg1 = infer_earned_config(
            HONEST_BOSS_CONFIG,
            main_gem,
            spirit_gems,
            utility_groups,
            eval_stats=None,
            supports=supports,
            gear=trial_gear,
        )
        sp1 = build_spec_fn(
            cls, asc, tier.character_level, main_gem, supports, spirit_gems, trial_gear,
            nodes, attribute_choices, tier.gem_level, tier.gem_quality, cfg1,
            utility_groups=utility_groups,
        )
        # A candidate that breaks the primer must also lose the post-activation buff.
        sp1["skills"] = copy.deepcopy(sp1["skills"])
        marks = suspend_mark_buffs(sp1["skills"])
        need_grp_witness = need_grp_witness or bool(marks)
        sp1["includeGroupWitness"] = need_grp_witness
        ev1 = _eval_unique_spec(sp1)
        if not ev1.ok:
            return None
        # A minion count solve can leave a different count loaded. Mark changes
        # are checked by comparing the final skill groups after restoration.
        config_only = not (is_perm_spirit_minion or ev1.stats.disabled_item_slots)

        has_ailment_rule_shift = bool(
            ev1.stats.cold_cannot_freeze
            or ev1.stats.lightning_can_freeze
            or ev1.stats.fire_can_shock
            or ev1.stats.cold_can_ignite
            or ev1.stats.cannot_freeze
            or ev1.stats.cannot_shock
            or ev1.stats.cannot_ignite
        )
        if has_ailment_rule_shift and not need_grp_witness:
            config_only = False
            need_grp_witness = True
            sp1_gw = dict(sp1, includeGroupWitness=True)
            ev1_gw = _eval_unique_spec(sp1_gw)
            if ev1_gw.ok:
                ev1 = ev1_gw

        # Handle PoB2-witnessed disabled item slots (e.g. The Bringer of Rain disabling Body Armour)
        if ev1.stats.disabled_item_slots:
            dis_set = set(ev1.stats.disabled_item_slots)
            if preserve_slots or dis_set & locked_slots:
                return None
            asc_nots_low = {str(x).lower() for x in (ev1.stats.allocated_asc_notables or ())}
            if "Body Armour" in dis_set and "lead me through grace..." in asc_nots_low:
                return None
            if any(str(u.get("slot", "")) in dis_set for u in trial_gear.equipped_uniques):
                return None
            trial_gear.items = [it for it in trial_gear.items if str(it.get("slot", "")) not in dis_set]

        # Pass 2: Re-derive earned config from live PoB2 group witnesses (catches The Three Dragons breaking Cold Freeze!)
        cfg2 = infer_earned_config(
            HONEST_BOSS_CONFIG,
            main_gem,
            spirit_gems,
            utility_groups,
            eval_stats=ev1.stats,
            supports=supports,
            gear=trial_gear,
            group_witnesses=ev1.group_witnesses if need_grp_witness else None,
        )
        need_re_eval = (cfg2 != cfg1) or bool(ev1.stats.disabled_item_slots) or bool(marks)
        if _needs_suffix_rebalance(ev1.stats, tier.target_min_ele_res):
            rb_items, rb_changed = rebalance_rare_suffixes(
                trial_gear.items, trial_used_slots, ev1.stats, tier.target_min_ele_res,
                game_data=game_data, locked_slots=locked_slots,
            )
            if rb_changed:
                config_only = False
                trial_gear.items = rb_items
                need_re_eval = True
        if need_re_eval:
            sp2 = build_spec_fn(
                cls, asc, tier.character_level, main_gem, supports, spirit_gems, trial_gear,
                nodes, attribute_choices, tier.gem_level, tier.gem_quality, cfg2,
                utility_groups=utility_groups,
            )
            sp2["includeGroupWitness"] = need_grp_witness
            if marks:
                sp2["skills"] = copy.deepcopy(sp2["skills"])
                freeze = compute_freeze_duty_cycle(main_gem, supports, ev1.stats, ev1.group_witnesses, game_data=game_data)
                restore_earned_mark_buffs(suspend_mark_buffs(sp2["skills"]), freeze, ev1, False)
            ev2 = _reprice_loaded_unique(worker, sp1, sp2) if config_only else None
            if ev2 is None:
                ev2 = _eval_unique_spec(sp2)
            if not ev2.ok:
                return None
            if ev2.stats.disabled_item_slots:
                return None
            ev1 = ev2

        if check_life_drain and not _is_unfunded_life_drain(best_eval.stats) and _is_unfunded_life_drain(ev1.stats):
            return None
        duty_mult = (
            compute_freeze_duty_cycle(main_gem, sup_name_list, ev1.stats, ev1.group_witnesses, game_data=game_data).duty_cycle_mult
            if need_grp_witness
            else 1.0
        )
        sc = score_evaluation(
            ev1,
            tier,
            main_gem,
            trial_gear.estimated_divines,
            combo_rotation_mult=duty_mult,
            playstyle=playstyle,
        )
        return trial_gear, ev1, sc, cfg2

    # Re-baseline under the exact same witnessed + duty-cycle metric so comparisons are 100% apples-to-apples!
    best_cfg: dict[str, Any] = dict(cfg)
    base_res_w = _eval_witnessed_unique_trial(copy.deepcopy(cur_gear), set(used_slots), check_life_drain=False)
    if base_res_w is not None:
        cur_gear, best_eval, best_score, best_cfg = base_res_w

    # Counterfactual Pre-Seeded Unique Eviction:
    # If `cur_gear` arrived with pre-seeded / inherited non-locked uniques (e.g. `The Three Dragons` breaking Cold
    # Freeze or `The Bringer of Rain` disabling Body Armour), test evicting each back to a synthesized rare slot!
    locked_names_low = {str(x).strip().lower() for x in (locked_uniques or ())}
    pre_uniques = [u for u in cur_gear.equipped_uniques if str(u.get("name", "")).strip().lower() not in locked_names_low]
    if pre_uniques:
        from poe2_engine.gear import synthesize_gear_plan

        ref_rare_plan = synthesize_gear_plan(
            game_data,
            main_gem,
            tier_name=tier.rare_tier,
            char_level=tier.character_level,
            economy=economy,
            max_divines=budget_cap,
            ascendancy_name=asc.name,
            defense_profile_override=cur_gear.defense_profile,
            offense_profile_override=cur_gear.offense_profile,
            empty_offhand=eff_empty_offhand,
            giants_blood_shield=eff_gb_shield,
            dual_wield=eff_dual_wield,
            stat_axis=eff_stat_axis,
            weapon_type_override=cur_gear.weapon_type,
        )
        ref_slot_map = {str(it.get("slot", "")): str(it.get("raw", "")) for it in ref_rare_plan.items}
        for pu in list(pre_uniques):
            pu_slot = str(pu.get("slot", ""))
            pu_div = float(pu.get("divines", 0.0) or 0.0)
            evict_gear = copy.deepcopy(cur_gear)
            evict_gear.equipped_uniques = [
                u for u in evict_gear.equipped_uniques if str(u.get("slot", "")) != pu_slot
            ]
            if pu_slot == "Unique Jewel":
                evict_gear.unique_jewel_raw = ""
            elif pu_slot in ref_slot_map:
                evict_gear.items = _replace_slot_item(evict_gear.items, pu_slot, ref_slot_map[pu_slot])
            # Also restore any slot previously stripped by a disabler unique (e.g. Body Armour after Bringer of Rain)
            present_slots = {str(it.get("slot", "")) for it in evict_gear.items}
            for r_it in ref_rare_plan.items:
                r_sl = str(r_it.get("slot", ""))
                if r_sl and r_sl not in present_slots:
                    evict_gear.items.append(dict(r_it))
            evict_gear.estimated_divines = round(max(0.0, evict_gear.estimated_divines - pu_div + slot_rare_savings), 2)
            evict_used = {str(u.get("slot", "")) for u in evict_gear.equipped_uniques} | locked_slots
            evict_res = _eval_witnessed_unique_trial(evict_gear, evict_used)
            if evict_res is not None:
                ev_g, ev_e, ev_sc, ev_cfg = evict_res
                restores_broken_freeze = bool(ev_cfg.get("conditionEnemyFrozen")) and not bool(best_cfg.get("conditionEnemyFrozen"))
                if base_res_w is None or restores_broken_freeze or ev_sc.overall > best_score.overall + 0.05:
                    cur_gear, best_eval, best_score, best_cfg = ev_g, ev_e, ev_sc, ev_cfg
                    used_slots = set(evict_used)
                    base_res_w = evict_res

    if not candidates and not dual_pool:
        return cur_gear, best_eval, best_score

    # Evaluate each candidate single-slot swap and rank by true PoB2 witnessed score delta
    improvements: list[tuple[float, UniqueCandidate]] = []
    near_synergy: list[tuple[float, UniqueCandidate]] = []
    for cand in candidates:
        target_slot = _resolve_target_slot(cand.slot, used_slots, cur_gear.items)
        event = dict(name=cand.name,base=cand.base,slot=target_slot,status="no_open_slot")
        if screen_trace is not None:
            screen_trace["trials"].append(event)
        if not target_slot:
            continue
        trial_items = list(cur_gear.items)
        trial_uj = cur_gear.unique_jewel_raw
        if target_slot == "Unique Jewel":
            trial_uj = cand.pob_raw
        else:
            replaced_raw = _slot_raw(cur_gear.items, target_slot)
            inherited_raw = format_unique_for_pob(
                cand.pob_raw, replaced_rare_raw=replaced_raw, main_gem_name=main_gem.name, slot=target_slot, tier_name=tier.name,
                offense_profile=cur_gear.offense_profile, defense_profile=cur_gear.defense_profile, element=main_elem,
                stat_axis=eff_stat_axis, is_minion=("minion" in set(main_gem.tags)),
            )
            if (
                target_slot == "Weapon 1"
                and cur_gear.weapon_type == "Sceptre"
                and "minion" in set(main_gem.tags)
                and cand.category == "mace"
                and "sceptre" in replaced_raw.lower()
            ):
                # PoB2 requires 1H minion Mace (e.g. Trenchtimbre) in W1 and displaced Sceptre in W2 to preserve Spirit!
                trial_items = _replace_slot_item(cur_gear.items, "Weapon 2", replaced_raw)
                trial_items = _replace_slot_item(trial_items, "Weapon 1", inherited_raw)
            else:
                trial_items = _replace_slot_item(cur_gear.items, target_slot, inherited_raw)
        trial_div = max(0.0, cur_gear.estimated_divines - slot_rare_savings + cand.divine_price)
        event.update(total=trial_div,limit=budget_cap,status="over_budget")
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
            empty_offhand=eff_empty_offhand,
            jewel_pool=list(cur_gear.jewel_pool),
            giants_blood_shield=eff_gb_shield,
            dual_wield=eff_dual_wield,
            stat_axis=eff_stat_axis,
            skill_minion_id=cur_gear.skill_minion_id,
        )
        w_res = _eval_witnessed_unique_trial(trial_gear, used_slots | {target_slot})
        if w_res is None:
            event["status"]="failed_witness"
            continue
        _, _, sc, cand_cfg = w_res
        if is_freeze_consume_main and best_cfg.get("conditionEnemyFrozen") and not cand_cfg.get("conditionEnemyFrozen"):
            event["status"]="lost_freeze"
            continue
        delta = sc.overall - best_score.overall
        event.update(status="improvement" if delta>=min_score_gain else "below_minimum_gain",
                     gain=delta,minimum=min_score_gain,baseline=best_score.overall)
        if delta >= min_score_gain:
            improvements.append((delta, cand))
        elif delta >= -0.4:
            near_synergy.append((delta, cand))

    improvements.sort(key=lambda x: x[0], reverse=True)

    # Compare to the strongest ordinary weapon gain before filling either hand.
    if shortlist:
        checked = {c.name for c in candidates if c.slot == "Weapon 1"}
        winner = None
        threshold = best_score.overall + max((delta for delta, c in improvements if c.slot == "Weapon 1"),
                                             default=min_score_gain)
        for trial, hands in _dual_unique_trials(cur_gear, shortlist, used_slots, tier,
                                                slot_rare_savings, main_gem, main_elem,
                                                eff_stat_axis, checked):
            result = _eval_witnessed_unique_trial(trial, used_slots | hands)
            if not result or result[2].overall < threshold or (winner and result[2].overall <= threshold):
                continue
            if is_freeze_consume_main and best_cfg.get("conditionEnemyFrozen") and not result[3].get("conditionEnemyFrozen"):
                continue
            threshold = result[2].overall
            winner = result, hands
        if winner:
            (cur_gear, best_eval, best_score, best_cfg), hands = winner
            used_slots.update(hands)

    # Greedily equip up to tier.max_uniques verifying cumulative witnessed synergy in PoB2
    for _, cand in improvements:
        if len(cur_gear.equipped_uniques) >= tier.max_uniques:
            break
        target_slot = _resolve_target_slot(cand.slot, used_slots, cur_gear.items)
        if not target_slot:
            continue
        trial_div = max(0.0, cur_gear.estimated_divines - slot_rare_savings + cand.divine_price)
        if trial_div > budget_cap + 1e-6:
            continue
        trial_items = list(cur_gear.items)
        trial_uj = cur_gear.unique_jewel_raw
        if target_slot == "Unique Jewel":
            trial_uj = cand.pob_raw
        else:
            replaced_raw = _slot_raw(cur_gear.items, target_slot)
            inherited_raw = format_unique_for_pob(
                cand.pob_raw, replaced_rare_raw=replaced_raw, main_gem_name=main_gem.name, slot=target_slot, tier_name=tier.name,
                offense_profile=cur_gear.offense_profile, defense_profile=cur_gear.defense_profile, element=main_elem,
                stat_axis=eff_stat_axis, is_minion=("minion" in set(main_gem.tags)),
            )
            if (
                target_slot == "Weapon 1"
                and cur_gear.weapon_type == "Sceptre"
                and "minion" in set(main_gem.tags)
                and cand.category == "mace"
                and "sceptre" in replaced_raw.lower()
            ):
                trial_items = _replace_slot_item(cur_gear.items, "Weapon 2", replaced_raw)
                trial_items = _replace_slot_item(trial_items, "Weapon 1", inherited_raw)
            else:
                trial_items = _replace_slot_item(cur_gear.items, target_slot, inherited_raw)
        trial_gear = GearPlan(
            items=trial_items,
            estimated_divines=round(trial_div, 2),
            weapon_type=cur_gear.weapon_type,
            defense_profile=cur_gear.defense_profile,
            offense_profile=cur_gear.offense_profile,
            equipped_uniques=cur_gear.equipped_uniques
            + [{"name": cand.name, "slot": target_slot, "base": cand.base, "divines": cand.divine_price}],
            jewel_raw=cur_gear.jewel_raw,
            unique_jewel_raw=trial_uj,
            anoint_notable=cur_gear.anoint_notable,
            character_runes=dict(cur_gear.character_runes),
            empty_offhand=eff_empty_offhand,
            jewel_pool=list(cur_gear.jewel_pool),
            giants_blood_shield=eff_gb_shield,
            dual_wield=eff_dual_wield,
            stat_axis=eff_stat_axis,
            skill_minion_id=cur_gear.skill_minion_id,
        )
        w_res = _eval_witnessed_unique_trial(trial_gear, used_slots | {target_slot})
        if w_res is None:
            continue
        trial_gear, ev, sc, g_cfg = w_res
        if is_freeze_consume_main and best_cfg.get("conditionEnemyFrozen") and not g_cfg.get("conditionEnemyFrozen"):
            continue
        if sc.overall >= best_score.overall + min_score_gain:
            cur_gear = trial_gear
            best_eval = ev
            best_score = sc
            best_cfg = g_cfg
            used_slots.add(target_slot)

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
                p_used = set(used_slots)
                p_slots: list[str] = []
                valid_pair = True
                for cc in (c1, c2):
                    tslot = _resolve_target_slot(cc.slot, p_used, p_items)
                    if not tslot:
                        valid_pair = False
                        break
                    p_used.add(tslot)
                    p_slots.append(tslot)
                    if tslot == "Unique Jewel":
                        p_uj = cc.pob_raw
                    else:
                        replaced_raw = _slot_raw(p_items, tslot)
                        inherited_raw = format_unique_for_pob(
                            cc.pob_raw, replaced_rare_raw=replaced_raw, main_gem_name=main_gem.name, slot=tslot, tier_name=tier.name,
                            offense_profile=cur_gear.offense_profile, defense_profile=cur_gear.defense_profile, element=main_elem,
                            stat_axis=eff_stat_axis, is_minion=("minion" in set(main_gem.tags)),
                        )
                        if (
                            tslot == "Weapon 1"
                            and cur_gear.weapon_type == "Sceptre"
                            and "minion" in set(main_gem.tags)
                            and cc.category == "mace"
                            and "sceptre" in replaced_raw.lower()
                        ):
                            p_items = _replace_slot_item(p_items, "Weapon 2", replaced_raw)
                            p_items = _replace_slot_item(p_items, "Weapon 1", inherited_raw)
                        else:
                            p_items = _replace_slot_item(p_items, tslot, inherited_raw)
                if not valid_pair:
                    continue
                p_gear = GearPlan(
                    items=p_items,
                    estimated_divines=round(pair_div, 2),
                    weapon_type=cur_gear.weapon_type,
                    defense_profile=cur_gear.defense_profile,
                    offense_profile=cur_gear.offense_profile,
                    equipped_uniques=cur_gear.equipped_uniques + [
                        {"name": c1.name, "slot": p_slots[0], "base": c1.base, "divines": c1.divine_price},
                        {"name": c2.name, "slot": p_slots[1], "base": c2.base, "divines": c2.divine_price},
                    ],
                    jewel_raw=cur_gear.jewel_raw,
                    unique_jewel_raw=p_uj,
                    anoint_notable=cur_gear.anoint_notable,
                    character_runes=dict(cur_gear.character_runes),
                    empty_offhand=eff_empty_offhand,
                    jewel_pool=list(cur_gear.jewel_pool),
                    giants_blood_shield=eff_gb_shield,
                    dual_wield=eff_dual_wield,
                    stat_axis=eff_stat_axis,
                    skill_minion_id=cur_gear.skill_minion_id,
                )
                p_res = _eval_witnessed_unique_trial(p_gear, p_used)
                if p_res is not None:
                    p_gear, p_ev, p_sc, p_cfg = p_res
                    if is_freeze_consume_main and best_cfg.get("conditionEnemyFrozen") and not p_cfg.get("conditionEnemyFrozen"):
                        continue
                    if p_sc.overall >= best_score.overall + min_score_gain * 1.25:
                        cur_gear, best_eval, best_score = p_gear, p_ev, p_sc
                        used_slots.update(p_slots)
                        return cur_gear, best_eval, best_score

    return cur_gear, best_eval, best_score
