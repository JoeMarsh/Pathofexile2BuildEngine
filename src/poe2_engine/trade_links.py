"""Official Path of Exile 2 Trade2 search query & URL generator.

Encodes item search queries using PoE2's native Trade2 URL format (identical to
Path of Building PoE2's CompareBuySimilar / TradeHelpers.B64GzipEncode):

    https://www.pathofexile.com/trade2/search/poe2/{league}/{urlsafe_b64(gzip(json))}

Every stat ID and filter key below is verified against GGG's official PoE2
`/api/trade2/data/stats` (vendored in `TradeSiteStats.lua`) and
`/api/trade2/data/filters`.
"""

from __future__ import annotations

import base64
import gzip
import json
import re
from typing import Any
from urllib.parse import quote

try:
    import httpx
except Exception:  # pragma: no cover - optional in offline browser WASM (Pyodide)
    httpx = None  # type: ignore[assignment]

from poe2_engine.data_extractor import GameData

TRADE2_BASE_URL = "https://www.pathofexile.com/trade2/search/poe2"
TRADE2_LEAGUES_API = "https://www.pathofexile.com/api/trade2/data/leagues"

DEFAULT_POE2_LEAGUES: list[str] = [
    "Forbidden Rites",
    "HC Forbidden Rites",
    "Runes of Aldur",
    "HC Runes of Aldur",
    "Standard",
    "Hardcore",
]

# Official PoE2 Trade2 category strings (/api/trade2/data/filters -> type_filters.category)
BASE_TYPE_TO_CATEGORY: dict[str, str] = {
    "Bow": "weapon.bow",
    "Crossbow": "weapon.crossbow",
    "Quarterstaff": "weapon.warstaff",
    "Staff": "weapon.staff",
    "Talisman": "weapon.talisman",
    "Spear": "weapon.spear",
    "Flail": "weapon.flail",
    "Wand": "weapon.wand",
    "Sceptre": "weapon.sceptre",
    "One Hand Mace": "weapon.onemace",
    "Two Hand Mace": "weapon.twomace",
    "One Hand Sword": "weapon.onesword",
    "Two Hand Sword": "weapon.twosword",
    "One Hand Axe": "weapon.oneaxe",
    "Two Hand Axe": "weapon.twoaxe",
    "Dagger": "weapon.dagger",
    "Claw": "weapon.claw",
    "Quiver": "armour.quiver",
    "Focus": "armour.focus",
    "Shield": "armour.shield",
    "Buckler": "armour.buckler",
    "Body Armour": "armour.chest",
    "Helmet": "armour.helmet",
    "Gloves": "armour.gloves",
    "Boots": "armour.boots",
    "Amulet": "accessory.amulet",
    "Ring": "accessory.ring",
    "Belt": "accessory.belt",
    "Jewel": "jewel",
    "Flask": "flask",
    "Charm": "flask.charm",
}

SLOT_FALLBACK_CATEGORY: dict[str, str] = {
    "Body Armour": "armour.chest",
    "Helmet": "armour.helmet",
    "Gloves": "armour.gloves",
    "Boots": "armour.boots",
    "Amulet": "accessory.amulet",
    "Ring 1": "accessory.ring",
    "Ring 2": "accessory.ring",
    "Ring 3": "accessory.ring",
    "Belt": "accessory.belt",
    "Jewel": "jewel",
    "Unique Jewel": "jewel",
    "Flask 1": "flask.life",
    "Flask 2": "flask.mana",
    "Charm 1": "flask.charm",
    "Charm 2": "flask.charm",
    "Charm 3": "flask.charm",
}

# Verified PoE2 Trade2 Stat IDs (from TradeSiteStats.lua / api/trade2/data/stats)
STAT_IDS: dict[str, str] = {
    # Pseudo totals (best for real trade searches: matches any combination of ele res / life / ES / attrs)
    "pseudo_life": "pseudo.pseudo_total_life",
    "pseudo_es": "pseudo.pseudo_total_energy_shield",
    "pseudo_ele_res": "pseudo.pseudo_total_elemental_resistance",
    "pseudo_chaos_res": "pseudo.pseudo_total_chaos_resistance",
    "pseudo_attrs": "pseudo.pseudo_total_attributes",
    "pseudo_ms": "pseudo.pseudo_increased_movement_speed",
    # Explicit core stats
    "move_speed": "explicit.stat_2250533757",
    "spirit_a": "explicit.stat_2704225257",
    "spirit_b": "explicit.stat_3981240776",
    "attack_speed": "explicit.stat_681332047",
    "cast_speed": "explicit.stat_2891184298",
    "spell_damage": "explicit.stat_2974417149",
    "chaos_damage": "explicit.stat_736967255",
    "lightning_damage": "explicit.stat_2231156303",
    "cold_damage": "explicit.stat_3291658075",
    "fire_damage": "explicit.stat_3962278098",
    "bow_damage": "explicit.stat_1241625305",
    "phys_pct": "explicit.stat_1509134228",
    "flat_phys_local": "explicit.stat_1940865751",
    "flat_phys_attacks": "explicit.stat_3032590688",
    "flat_light_attacks": "explicit.stat_1754445556",
    "flat_cold_attacks": "explicit.stat_4067062424",
    "flat_fire_attacks": "explicit.stat_1573130764",
    "extra_lightning": "explicit.stat_3278136794",
    "extra_cold": "explicit.stat_2505884597",
    "extra_fire": "explicit.stat_3015669065",
    "extra_chaos": "explicit.stat_3398787959",
    "crit_chance_local": "explicit.stat_518292764",
    "crit_dmg_local": "explicit.stat_2694482655",
    "crit_chance": "explicit.stat_587431675",
    "crit_chance_spells": "explicit.stat_737908626",
    "crit_chance_attacks": "explicit.stat_2194114101",
    "crit_dmg": "explicit.stat_3556824919",
    "crit_dmg_spells": "explicit.stat_274716455",
    "crit_dmg_attacks": "explicit.stat_3714003708",
    "mana_regen": "explicit.stat_789117908",
    "es_recharge_faster": "explicit.stat_1782086450",
    "es_recharge_rate": "explicit.stat_2339757871",
    "max_es_pct": "explicit.stat_2482852589",
    "evasion_pct": "explicit.stat_2106365538",
    "armour_pct": "explicit.stat_2866361420",
    "deflection": "explicit.stat_3033371881",
    "allies_damage": "explicit.stat_1798257884",
    "allies_attack_speed": "explicit.stat_1998951374",
    "minion_damage": "explicit.stat_1589917703",
    "minion_life": "explicit.stat_770672621",
    "bleed_mag": "explicit.stat_3166958180",
    "bleed_chance": "explicit.stat_2174054121",
    "ignite_mag": "explicit.stat_3791899485",
    "flammability_mag": "explicit.stat_2968503605",
    "poison_mag": "explicit.stat_2487305362",
    "poison_chance": "explicit.stat_795138349",
    # +Level of all ... Skills
    "lvl_all_skills": "explicit.stat_4283407333",
    "lvl_spell": "explicit.stat_124131830",
    "lvl_lightning_spell": "explicit.stat_1545858329",
    "lvl_cold_spell": "explicit.stat_2254480358",
    "lvl_fire_spell": "explicit.stat_591105508",
    "lvl_chaos_spell": "explicit.stat_4226189338",
    "lvl_minion": "explicit.stat_2162097452",
    "lvl_projectile": "explicit.stat_1202301673",
    "lvl_melee": "explicit.stat_9187492",
}

WEAPON_CATEGORIES = {
    "weapon.bow",
    "weapon.crossbow",
    "weapon.warstaff",
    "weapon.staff",
    "weapon.talisman",
    "weapon.spear",
    "weapon.flail",
    "weapon.wand",
    "weapon.sceptre",
    "weapon.onemace",
    "weapon.twomace",
    "weapon.onesword",
    "weapon.twosword",
    "weapon.oneaxe",
    "weapon.twoaxe",
    "weapon.dagger",
    "weapon.claw",
}

CASTER_WEAPON_CATEGORIES = {"weapon.wand", "weapon.staff", "weapon.sceptre"}


def fetch_poe2_trade_leagues(timeout: float = 6.0) -> list[str]:
    """Fetch live PoE2 leagues from GGG's public Trade2 metadata endpoint, with clean offline fallback."""
    try:
        resp = httpx.get(
            TRADE2_LEAGUES_API,
            headers={"User-Agent": "PoE2BuildEngine/0.1.0 (static showcase exporter)"},
            timeout=timeout,
        )
        if resp.status_code == 200:
            data = resp.json()
            leagues = [
                str(row["id"])
                for row in data.get("result", [])
                if row.get("realm") == "poe2" and row.get("id")
            ]
            if leagues:
                return leagues
    except Exception:
        pass
    return list(DEFAULT_POE2_LEAGUES)


def encode_trade2_query(query_table: dict[str, Any]) -> str:
    """Encode a PoE2 Trade2 query dict using PoB2's exact B64GzipEncode format."""
    payload = json.dumps(query_table, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    compressed = gzip.compress(payload, compresslevel=9, mtime=0)
    return base64.urlsafe_b64encode(compressed).decode("ascii")


def decode_trade2_query(slug: str) -> dict[str, Any]:
    """Decode a B64GzipEncode PoE2 Trade2 query slug back to a Python dict (for verification/tests)."""
    padded = slug + "=" * (-len(slug) % 4)
    raw = gzip.decompress(base64.urlsafe_b64decode(padded.encode("ascii")))
    return json.loads(raw.decode("utf-8"))


def build_trade2_url(slug: str, league: str = "Standard") -> str:
    """Construct a full clickable pathofexile.com/trade2/search/poe2 URL from a league-independent slug."""
    encoded_league = quote(league.strip() or "Standard", safe="-._~")
    return f"{TRADE2_BASE_URL}/{encoded_league}/{slug}"


def _resolve_base_record(gd: GameData | None, base_name: str) -> dict[str, Any] | None:
    if gd is None or not base_name:
        return None
    low = base_name.strip().lower()
    for base_type, items in gd.bases_by_type.items():
        for b in items:
            if str(b.get("name", "")).strip().lower() == low:
                rec = dict(b)
                rec["_type"] = base_type
                return rec
    return None


def _resolve_category(slot: str, base_name: str, gd: GameData | None) -> str | None:
    if slot in SLOT_FALLBACK_CATEGORY:
        return SLOT_FALLBACK_CATEGORY[slot]
    rec = _resolve_base_record(gd, base_name)
    if rec:
        btype = str(rec.get("_type") or rec.get("type") or "")
        if btype == "Shield" and "buckler" in base_name.lower():
            return "armour.buckler"
        if btype in BASE_TYPE_TO_CATEGORY:
            return BASE_TYPE_TO_CATEGORY[btype]
    low = base_name.lower()
    if "buckler" in low:
        return "armour.buckler"
    if "shield" in low:
        return "armour.shield"
    if "quiver" in low:
        return "armour.quiver"
    if "focus" in low:
        return "armour.focus"
    if "sceptre" in low:
        return "weapon.sceptre"
    if "wand" in low:
        return "weapon.wand"
    if "quarterstaff" in low:
        return "weapon.warstaff"
    if "staff" in low:
        return "weapon.staff"
    if "crossbow" in low:
        return "weapon.crossbow"
    if "bow" in low:
        return "weapon.bow"
    if "talisman" in low:
        return "weapon.talisman"
    if "spear" in low:
        return "weapon.spear"
    if "flail" in low:
        return "weapon.flail"
    if "life flask" in low:
        return "flask.life"
    if "mana flask" in low:
        return "flask.mana"
    if "charm" in low:
        return "flask.charm"
    return None


def _extract_num(pattern: str, mods: list[str]) -> float | None:
    rx = re.compile(pattern, re.IGNORECASE)
    for m in mods:
        hit = rx.search(m)
        if hit:
            return float(hit.group(1))
    return None


def _extract_range_mid(pattern: str, mods: list[str]) -> float | None:
    rx = re.compile(pattern, re.IGNORECASE)
    for m in mods:
        hit = rx.search(m)
        if hit:
            return (float(hit.group(1)) + float(hit.group(2))) / 2.0
    return None


_IRON_RUNE_PHYS_PCT: dict[str, float] = {
    "lesser iron rune": 14.0,
    "iron rune": 16.0,
    "greater iron rune": 18.0,
    "perfect iron rune": 20.0,
}


def _estimate_weapon_dps(
    base_rec: dict[str, Any] | None,
    mods: list[str],
    quality: int = 0,
    runes: list[str] | None = None,
) -> tuple[int, int]:
    """Estimate (total_dps, phys_dps) of a synthesized attack weapon from its real PoE2 base + mods + quality + runes."""
    w = (base_rec or {}).get("weapon") or {}
    pmin = float(w.get("PhysicalMin") or 0)
    pmax = float(w.get("PhysicalMax") or 0)
    aps = float(w.get("AttackRateBase") or 1.35)
    if pmax <= 0:
        return 0, 0

    flat_phys = _extract_range_mid(r"Adds (\d+) to (\d+) Physical Damage$", mods) or 0.0
    phys_pct = _extract_num(r"(\d+)% increased Physical Damage", mods) or 0.0
    spd_pct = _extract_num(r"(\d+)% increased Attack Speed", mods) or 0.0

    # Account for local Physical Damage from socketed Iron Runes (parsed from explicit `runes` or `Rune:` lines in mods)
    rune_names: list[str] = list(runes or [])
    for m in mods:
        if m.lower().startswith("rune:"):
            rune_names.append(m.split(":", 1)[1].strip())
    for rn in rune_names:
        phys_pct += _IRON_RUNE_PHYS_PCT.get(rn.strip().lower(), 0.0)

    flat_ele = 0.0
    for elem in ("Lightning", "Cold", "Fire"):
        flat_ele += _extract_range_mid(rf"Adds (\d+) to (\d+) {elem} Damage$", mods) or 0.0

    qual_mult = 1.0 + max(0, int(quality)) / 100.0
    avg_phys = ((pmin + pmax) / 2.0 + flat_phys) * (1.0 + phys_pct / 100.0) * qual_mult
    eff_aps = aps * (1.0 + spd_pct / 100.0)
    pdps = int(round(avg_phys * eff_aps))
    edps = int(round(flat_ele * eff_aps))
    return pdps + edps, pdps


def _estimate_armour_defences(base_rec: dict[str, Any] | None, mods: list[str]) -> dict[str, int]:
    """Estimate local Armour / Evasion / ES from real PoE2 armour base + explicit mods."""
    arm = (base_rec or {}).get("armour") or {}
    ar_base = float(arm.get("Armour") or arm.get("ArmourBaseMin") or 0)
    ev_base = float(arm.get("Evasion") or arm.get("EvasionBaseMin") or 0)
    es_base = float(arm.get("EnergyShield") or arm.get("EnergyShieldBaseMin") or 0)

    flat_ar = _extract_num(r"\+(\d+) to Armour$", mods) or 0.0
    flat_ev = _extract_num(r"\+(\d+) to Evasion Rating$", mods) or 0.0
    flat_es = _extract_num(r"\+(\d+) to maximum Energy Shield$", mods) or 0.0
    pct_ar = _extract_num(r"(\d+)% increased Armour$", mods) or 0.0
    pct_ev = _extract_num(r"(\d+)% increased Evasion Rating$", mods) or 0.0
    pct_es = _extract_num(r"(\d+)% increased Energy Shield$", mods) or 0.0
    pct_ev_es = _extract_num(r"(\d+)% increased Evasion and Energy Shield$", mods) or 0.0

    out: dict[str, int] = {}
    if ar_base + flat_ar > 0:
        out["ar"] = int(round((ar_base + flat_ar) * (1.0 + pct_ar / 100.0)))
    if ev_base + flat_ev > 0:
        out["ev"] = int(round((ev_base + flat_ev) * (1.0 + (pct_ev + pct_ev_es) / 100.0)))
    if es_base + flat_es > 0:
        out["es"] = int(round((es_base + flat_es) * (1.0 + (pct_es + pct_ev_es) / 100.0)))
    return out


def _sum_ele_res(mods: list[str]) -> int:
    total = 0
    for elem in ("Fire", "Cold", "Lightning"):
        v = _extract_num(rf"\+(\d+)% to {elem} Resistance", mods)
        if v:
            total += int(v)
    return total


def _spirit_count_group(min_spirit: int) -> dict[str, Any]:
    return {
        "type": "count",
        "value": {"min": 1},
        "filters": [
            {"id": STAT_IDS["spirit_a"], "value": {"min": min_spirit}},
            {"id": STAT_IDS["spirit_b"], "value": {"min": min_spirit}},
        ],
    }


def _skill_level_filter(mods: list[str], relax_by: int = 1) -> tuple[dict[str, Any] | None, str]:
    """Match '+X to Level of all ... Skills' into a practical Trade2 filter (or count group)."""
    patterns: list[tuple[str, list[str], str]] = [
        (r"\+(\d+) to Level of all Minion Skills", [STAT_IDS["lvl_minion"]], "+Minion"),
        (r"\+(\d+) to Level of all Lightning Spell Skills", [STAT_IDS["lvl_lightning_spell"], STAT_IDS["lvl_spell"]], "+Lightning/Spell"),
        (r"\+(\d+) to Level of all Cold Spell Skills", [STAT_IDS["lvl_cold_spell"], STAT_IDS["lvl_spell"]], "+Cold/Spell"),
        (r"\+(\d+) to Level of all Fire Spell Skills", [STAT_IDS["lvl_fire_spell"], STAT_IDS["lvl_spell"]], "+Fire/Spell"),
        (r"\+(\d+) to Level of all Chaos Spell Skills", [STAT_IDS["lvl_chaos_spell"], STAT_IDS["lvl_spell"]], "+Chaos/Spell"),
        (r"\+(\d+) to Level of all Spell Skills", [STAT_IDS["lvl_spell"]], "+Spell"),
        (r"\+(\d+) to Level of all Projectile Skills", [STAT_IDS["lvl_projectile"]], "+Proj"),
        (r"\+(\d+) to Level of all Melee Skills", [STAT_IDS["lvl_melee"]], "+Melee"),
    ]
    for pat, ids, lbl in patterns:
        val = _extract_num(pat, mods)
        if val and val >= 1:
            target = max(1, int(val) - relax_by)
            if len(ids) == 1:
                return {"type": "single", "filter": {"id": ids[0], "value": {"min": target}}}, f"+{target} {lbl.lstrip('+')}"
            return {
                "type": "count",
                "group": {
                    "type": "count",
                    "value": {"min": 1},
                    "filters": [{"id": sid, "value": {"min": target}} for sid in ids],
                },
            }, f"+{target} {lbl.lstrip('+')}"
    return None, ""


def build_item_trade_spec(
    item: dict[str, Any],
    *,
    gd: GameData | None = None,
    max_level: int | None = None,
    stage_tier: str = "endgame",
) -> dict[str, Any] | None:
    """Build a practical, verified PoE2 Trade2 search payload, B64Gzip slug, and human summary for an item.

    Returns `{ "slug": str, "summary": str, "query": dict }` or `None` if slot is not tradeable.
    """
    slot = str(item.get("slot") or "")
    name = str(item.get("name") or "").strip()
    base = str(item.get("base") or "").strip()
    rarity = str(item.get("rarity") or "RARE").upper()
    mods = [str(m) for m in (item.get("mods") or []) if m]

    if not base and not name:
        return None
    if slot == "Weapon 1 Swap":
        slot = "Weapon 1"
    elif slot == "Weapon 2 Swap":
        slot = "Weapon 2"

    # 1. UNIQUE items — search by exact unique name (never over-constrain rolls!)
    if rarity in ("UNIQUE", "RELIC"):
        trade_name = re.sub(r"^Foulborn\s+", "", name or base).strip()
        if not trade_name:
            return None
        query: dict[str, Any] = {
            "status": {"option": "available"},
            "name": trade_name,
            "stats": [{"type": "and", "filters": []}],
        }
        return {
            "slug": encode_trade2_query(query),
            "summary": f"Unique: {trade_name}",
            "query": query,
        }

    category = _resolve_category(slot, base, gd)
    if not category:
        return None

    is_early_leveling = (max_level is not None and max_level <= 35) or stage_tier == "campaign_early"
    is_leveling = (max_level is not None and max_level <= 82) or stage_tier in ("campaign_early", "campaign_mid")
    # Relax stat thresholds so live PoE2 Trade searches actually return affordable buyable upgrades
    stat_relax = 0.50 if is_early_leveling else (0.58 if is_leveling else (0.62 if stage_tier in ("starter", "ssf", "super_budget") else 0.68))

    query_filters: dict[str, Any] = {
        "type_filters": {
            "filters": {
                "category": {"option": category},
            }
        }
    }
    if rarity == "NORMAL":
        query_filters["type_filters"]["filters"]["rarity"] = {"option": "normal"}
    elif rarity not in ("MAGIC",):
        query_filters["type_filters"]["filters"]["rarity"] = {"option": "nonunique"}

    if max_level is not None and max_level <= 84:
        query_filters["req_filters"] = {
            "disabled": False,
            "filters": {"lvl": {"max": int(max_level)}},
        }

    and_filters: list[dict[str, Any]] = []
    extra_stat_groups: list[dict[str, Any]] = []
    equip_filters: dict[str, Any] = {}
    summary_parts: list[str] = []
    if max_level is not None and max_level <= 84:
        summary_parts.append(f"Lv ≤ {int(max_level)}")

    # 2. Flasks & Charms — search directly by base type
    if category in ("flask.life", "flask.mana", "flask.charm", "flask"):
        query = {
            "status": {"option": "available"},
            "type": base,
            "filters": query_filters,
            "stats": [{"type": "and", "filters": []}],
        }
        summary_parts.append(base)
        return {
            "slug": encode_trade2_query(query),
            "summary": " · ".join(summary_parts),
            "query": query,
        }

    # 3. Normal Smith of Kitava Body Armour
    base_rec = _resolve_base_record(gd, base)
    if rarity == "NORMAL":
        defs = _estimate_armour_defences(base_rec, mods)
        if defs.get("ar", 0) > 100:
            ar_min = int(defs["ar"] * 0.75)
            equip_filters["ar"] = {"min": ar_min}
            summary_parts.append(f"Normal Chest ≥{ar_min} AR")
        else:
            summary_parts.append("Normal Body Armour")
        if not is_leveling:
            equip_filters["rune_sockets"] = {"min": 2}
        if equip_filters:
            query_filters["equipment_filters"] = {"disabled": False, "filters": equip_filters}
        query = {
            "status": {"option": "available"},
            "filters": query_filters,
            "stats": [{"type": "and", "filters": []}],
        }
        return {
            "slug": encode_trade2_query(query),
            "summary": " · ".join(summary_parts),
            "query": query,
        }

    # 4. Rare Jewels (Ruby / Emerald / Sapphire) — count >= 2 of the jewel's 4 mods
    if category == "jewel":
        jewel_map: list[tuple[str, str, str]] = [
            (r"(\d+)% increased maximum Energy Shield", STAT_IDS["max_es_pct"], "%ES"),
            (r"(\d+)% faster start of Energy Shield Recharge", STAT_IDS["es_recharge_faster"], "ES Recharge"),
            (r"(\d+)% increased Evasion Rating", STAT_IDS["evasion_pct"], "%EV"),
            (r"(\d+)% increased Armour", STAT_IDS["armour_pct"], "%AR"),
            (r"(\d+)% increased Attack Speed", STAT_IDS["attack_speed"], "Atk Spd"),
            (r"(\d+)% increased Cast Speed", STAT_IDS["cast_speed"], "Cast Spd"),
            (r"Minions deal (\d+)% increased Damage", STAT_IDS["minion_damage"], "Minion Dmg"),
            (r"Minions have (\d+)% increased maximum Life", STAT_IDS["minion_life"], "Minion Life"),
            (r"(\d+)% increased Chaos Damage", STAT_IDS["chaos_damage"], "Chaos Dmg"),
            (r"(\d+)% increased Spell Damage", STAT_IDS["spell_damage"], "Spell Dmg"),
            (r"(\d+)% increased Magnitude of Bleeding", STAT_IDS["bleed_mag"], "Bleed Mag"),
            (r"(\d+)% chance to inflict Bleeding", STAT_IDS["bleed_chance"], "Bleed%"),
            (r"(\d+)% increased Ignite Magnitude", STAT_IDS["ignite_mag"], "Ignite Mag"),
            (r"(\d+)% increased Flammability Magnitude", STAT_IDS["flammability_mag"], "Flammability"),
            (r"(\d+)% increased Magnitude of Poison", STAT_IDS["poison_mag"], "Poison Mag"),
            (r"(\d+)% chance to Poison", STAT_IDS["poison_chance"], "Poison%"),
            (r"(\d+)% increased Critical Spell Damage Bonus", STAT_IDS["crit_dmg_spells"], "Spell Crit Dmg"),
            (r"(\d+)% increased Critical Hit Chance for Spells", STAT_IDS["crit_chance_spells"], "Spell Crit%"),
            (r"(\d+)% increased Critical Damage Bonus for Attack Damage", STAT_IDS["crit_dmg_attacks"], "Atk Crit Dmg"),
            (r"(\d+)% increased Critical Hit Chance for Attacks", STAT_IDS["crit_chance_attacks"], "Atk Crit%"),
            (r"(\d+)% increased Critical Damage Bonus$", STAT_IDS["crit_dmg"], "Crit Dmg"),
            (r"(\d+)% increased Critical Hit Chance$", STAT_IDS["crit_chance"], "Crit%"),
        ]
        count_filters: list[dict[str, Any]] = []
        matched_labels: list[str] = []
        for pat, sid, lbl in jewel_map:
            val = _extract_num(pat, mods)
            if val and val > 0:
                count_filters.append({"id": sid, "value": {"min": max(1, int(val * stat_relax))}})
                matched_labels.append(lbl)
        if count_filters:
            extra_stat_groups.append({
                "type": "count",
                "value": {"min": min(2, len(count_filters))},
                "filters": count_filters,
            })
        query = {
            "status": {"option": "available"},
            "filters": query_filters,
            "stats": [{"type": "and", "filters": []}, *extra_stat_groups],
        }
        if base in ("Ruby", "Emerald", "Sapphire"):
            query["type"] = base
            summary_parts.append(base)
        else:
            summary_parts.append("Jewel")
        if matched_labels:
            summary_parts.append(f"≥2 of {'/'.join(matched_labels[:3])}")
        return {
            "slug": encode_trade2_query(query),
            "summary": " · ".join(summary_parts),
            "query": query,
        }

    # 5. Weapons (Attack vs Caster vs Minion Sceptre)
    if category in WEAPON_CATEGORIES:
        cat_label = base_rec.get("_type") if base_rec else category.split(".")[-1].title()
        summary_parts.append(str(cat_label))
        if category == "weapon.sceptre":
            lvl_res, lvl_lbl = _skill_level_filter(mods, relax_by=0 if is_early_leveling else 1)
            if lvl_res and not is_early_leveling:
                if lvl_res["type"] == "single":
                    and_filters.append(lvl_res["filter"])
                else:
                    extra_stat_groups.append(lvl_res["group"])
                summary_parts.append(lvl_lbl)
            sp_pct = _extract_num(r"(\d+)% increased Spirit", mods)
            if sp_pct and sp_pct > 0:
                sp_min = max(110, int(100.0 * (1.0 + sp_pct / 100.0) * (0.72 if is_leveling else 0.78)))
                equip_filters["spirit"] = {"min": sp_min}
                summary_parts.append(f"≥{sp_min} Spirit")
            ally_opts: list[dict[str, Any]] = []
            admg = _extract_num(r"Allies in your Presence deal (\d+)% increased Damage", mods)
            aspd = _extract_num(r"Allies in your Presence have (\d+)% increased Attack Speed", mods)
            if admg:
                ally_opts.append({"id": STAT_IDS["allies_damage"], "value": {"min": max(15, int(admg * stat_relax))}})
            if aspd:
                ally_opts.append({"id": STAT_IDS["allies_attack_speed"], "value": {"min": max(5, int(aspd * stat_relax))}})
            if ally_opts and not is_early_leveling:
                extra_stat_groups.append({"type": "count", "value": {"min": 1}, "filters": ally_opts})
        elif category in ("weapon.wand", "weapon.staff"):
            lvl_res, lvl_lbl = _skill_level_filter(mods, relax_by=0 if is_early_leveling else 1)
            if lvl_res:
                if lvl_res["type"] == "single":
                    and_filters.append(lvl_res["filter"])
                else:
                    extra_stat_groups.append(lvl_res["group"])
                summary_parts.append(lvl_lbl)
            caster_opts: list[dict[str, Any]] = []
            sp_dmg = _extract_num(r"(\d+)% increased Spell Damage", mods)
            c_spd = _extract_num(r"(\d+)% increased Cast Speed", mods)
            s_crit = _extract_num(r"(\d+)% increased Critical Hit Chance for Spells", mods)
            c_dmg = _extract_num(r"(\d+)% increased Chaos Damage", mods)
            if sp_dmg:
                caster_opts.append({"id": STAT_IDS["spell_damage"], "value": {"min": max(20, int(sp_dmg * stat_relax))}})
            if c_spd:
                caster_opts.append({"id": STAT_IDS["cast_speed"], "value": {"min": max(6, int(c_spd * stat_relax))}})
            if s_crit and not is_early_leveling:
                caster_opts.append({"id": STAT_IDS["crit_chance_spells"], "value": {"min": max(20, int(s_crit * stat_relax))}})
            if c_dmg:
                caster_opts.append({"id": STAT_IDS["chaos_damage"], "value": {"min": max(15, int(c_dmg * stat_relax))}})
            for elem, key in (("Lightning", "extra_lightning"), ("Cold", "extra_cold"), ("Fire", "extra_fire"), ("Chaos", "extra_chaos")):
                ex = _extract_num(rf"Gain (\d+)% of Damage as Extra {elem} Damage", mods)
                if ex:
                    caster_opts.append({"id": STAT_IDS[key], "value": {"min": max(8, int(ex * stat_relax))}})
            if caster_opts:
                need = 1 if is_leveling else min(2, len(caster_opts))
                extra_stat_groups.append({"type": "count", "value": {"min": need}, "filters": caster_opts})
                summary_parts.append("Spell/Cast" if not c_dmg else "Spell/Chaos")
        else:
            # Attack weapons: use native Trade2 equipment_filters.dps (or pdps) + optional skill/speed/crit count
            item_qual = item.get("quality")
            if item_qual is None:
                raw_txt = str(item.get("raw") or "")
                mq = re.search(r"^Quality:\s*(\d+)", raw_txt, re.MULTILINE)
                if mq:
                    item_qual = int(mq.group(1))
                else:
                    item_qual = 0 if stage_tier in ("campaign_early", "campaign_mid") else 20
            item_runes = item.get("runes") if isinstance(item.get("runes"), list) else None
            tot_dps, pdps = _estimate_weapon_dps(base_rec, mods, quality=int(item_qual), runes=item_runes)
            dps_mult = 0.52 if is_early_leveling else (0.58 if is_leveling else (0.62 if stage_tier in ("starter", "ssf", "super_budget") else 0.68))
            if tot_dps > 25:
                dps_min = max(20, int((tot_dps * dps_mult) // 5 * 5))
                equip_filters["dps"] = {"min": dps_min}
                summary_parts.append(f"≥{dps_min} DPS")
            elif pdps > 20:
                pdps_min = max(15, int((pdps * dps_mult) // 5 * 5))
                equip_filters["pdps"] = {"min": pdps_min}
                summary_parts.append(f"≥{pdps_min} pDPS")

            atk_opts: list[dict[str, Any]] = []
            lvl_res, _lvl_lbl = _skill_level_filter(mods, relax_by=0 if is_early_leveling else 1)
            if lvl_res and lvl_res["type"] == "single":
                atk_opts.append(lvl_res["filter"])
            phys_pct = _extract_num(r"(\d+)% increased Physical Damage", mods)
            if phys_pct and is_early_leveling:
                atk_opts.append({"id": STAT_IDS["phys_pct"], "value": {"min": max(15, int(phys_pct * 0.35))}})
            flat_phys = _extract_range_mid(r"Adds (\d+) to (\d+) Physical Damage$", mods)
            if flat_phys and is_early_leveling:
                atk_opts.append({"id": STAT_IDS["flat_phys_local"], "value": {"min": max(3, int(flat_phys * 0.45))}})
            spd = _extract_num(r"(\d+)% increased Attack Speed", mods)
            if spd:
                atk_opts.append({"id": STAT_IDS["attack_speed"], "value": {"min": max(5, int(spd * stat_relax))}})
            lcrit = _extract_num(r"\+([0-9.]+)% to Critical Hit Chance", mods)
            if lcrit and lcrit >= 1.5 and not is_early_leveling:
                atk_opts.append({"id": STAT_IDS["crit_chance_local"], "value": {"min": round(lcrit * 0.65, 1)}})
            if atk_opts:
                extra_stat_groups.append({"type": "count", "value": {"min": 1}, "filters": atk_opts})
                summary_parts.append("Phys/Spd/+Lvl" if is_early_leveling else "Spd/Crit/+Lvl")

    # 6. Quiver / Focus / Shield
    elif category == "armour.quiver":
        summary_parts.append("Quiver")
        q_opts: list[dict[str, Any]] = []
        fphys = _extract_range_mid(r"Adds (\d+) to (\d+) Physical Damage to Attacks", mods)
        aspd = _extract_num(r"(\d+)% increased Attack Speed", mods)
        bowd = _extract_num(r"(\d+)% increased Damage with Bow Skills", mods)
        acrit = _extract_num(r"(\d+)% increased Critical Hit Chance for Attacks", mods)
        if fphys:
            q_opts.append({"id": STAT_IDS["flat_phys_attacks"], "value": {"min": max(3, int(fphys * stat_relax))}})
        if aspd:
            q_opts.append({"id": STAT_IDS["attack_speed"], "value": {"min": max(5, int(aspd * stat_relax))}})
        if bowd:
            q_opts.append({"id": STAT_IDS["bow_damage"], "value": {"min": max(15, int(bowd * stat_relax))}})
        if acrit and not is_early_leveling:
            q_opts.append({"id": STAT_IDS["crit_chance_attacks"], "value": {"min": max(12, int(acrit * stat_relax))}})
        if q_opts:
            extra_stat_groups.append({"type": "count", "value": {"min": 1 if is_leveling else min(2, len(q_opts))}, "filters": q_opts})
            summary_parts.append("Phys/Spd/Bow")

    elif category == "armour.focus":
        summary_parts.append("Focus")
        defs = _estimate_armour_defences(base_rec, mods)
        if defs.get("es", 0) >= 60 and not is_early_leveling:
            es_min = max(40, int(defs["es"] * 0.55))
            equip_filters["es"] = {"min": es_min}
            summary_parts.append(f"≥{es_min} ES")
        f_opts: list[dict[str, Any]] = []
        lvl_res, lvl_lbl = _skill_level_filter(mods, relax_by=0 if is_early_leveling else 1)
        if lvl_res and lvl_res["type"] == "single":
            if not is_leveling and int(lvl_res["filter"]["value"]["min"]) >= 1:
                and_filters.append(lvl_res["filter"])
                summary_parts.append(lvl_lbl)
            else:
                f_opts.append(lvl_res["filter"])
        sp_dmg = _extract_num(r"(\d+)% increased Spell Damage", mods)
        s_crit = _extract_num(r"(\d+)% increased Critical Hit Chance for Spells", mods)
        mreg = _extract_num(r"(\d+)% increased Mana Regeneration Rate", mods)
        if sp_dmg:
            f_opts.append({"id": STAT_IDS["spell_damage"], "value": {"min": max(15, int(sp_dmg * stat_relax))}})
        if s_crit and not is_early_leveling:
            f_opts.append({"id": STAT_IDS["crit_chance_spells"], "value": {"min": max(15, int(s_crit * stat_relax))}})
        if mreg:
            f_opts.append({"id": STAT_IDS["mana_regen"], "value": {"min": max(15, int(mreg * stat_relax))}})
        if f_opts:
            extra_stat_groups.append({"type": "count", "value": {"min": 1}, "filters": f_opts})
            summary_parts.append("Spell/Crit")

    elif category in ("armour.shield", "armour.buckler"):
        summary_parts.append("Buckler" if category == "armour.buckler" else "Shield")
        life = _extract_num(r"\+(\d+) to maximum Life", mods)
        ele_res = _sum_ele_res(mods)
        if life:
            lmin = max(25, int(life * stat_relax))
            and_filters.append({"id": STAT_IDS["pseudo_life"], "value": {"min": lmin}})
            summary_parts.append(f"+{lmin} Life")
        if ele_res >= 20:
            rmin = max(15, int(ele_res * 0.50))
            and_filters.append({"id": STAT_IDS["pseudo_ele_res"], "value": {"min": rmin}})
            summary_parts.append(f"+{rmin}% Res")

    # 7. Armour slots (Body Armour, Helmet, Gloves, Boots)
    elif category in ("armour.chest", "armour.helmet", "armour.gloves", "armour.boots"):
        slot_lbl = {"armour.chest": "Chest", "armour.helmet": "Helm", "armour.gloves": "Gloves", "armour.boots": "Boots"}[category]
        summary_parts.append(slot_lbl)
        defs = _estimate_armour_defences(base_rec, mods)
        life = _extract_num(r"\+(\d+) to maximum Life", mods)
        ele_res = _sum_ele_res(mods)
        chaos_res = _extract_num(r"\+(\d+)% to Chaos Resistance", mods)
        spirit = _extract_num(r"\+(\d+) to Spirit", mods)

        if category == "armour.boots":
            ms = _extract_num(r"(\d+)% increased Movement Speed", mods)
            if ms and ms > 0:
                ms_min = int(ms) if ms <= 20 else max(20, int(ms) - 5)
                and_filters.append({"id": STAT_IDS["move_speed"], "value": {"min": ms_min}})
                summary_parts.append(f"{ms_min}% MS")

        if category == "armour.helmet":
            lvl_res, lvl_lbl = _skill_level_filter(mods, relax_by=0 if is_leveling else 1)
            if lvl_res and lvl_res["type"] == "single":
                and_filters.append(lvl_res["filter"])
                summary_parts.append(lvl_lbl)

        if spirit and spirit >= 20:
            sp_min = max(20, int(spirit * (0.62 if is_leveling else 0.70)))
            extra_stat_groups.append(_spirit_count_group(sp_min))
            summary_parts.append(f"+{sp_min} Spirit")

        if life and life > 0:
            lmin = max(20, int(life * stat_relax))
            and_filters.append({"id": STAT_IDS["pseudo_life"], "value": {"min": lmin}})
            summary_parts.append(f"+{lmin} Life")
        else:
            # ES-only or Hollow Palm EV+ES chest/helm/gloves/boots
            if defs.get("es", 0) >= 50:
                es_min = max(35, int(defs["es"] * 0.55))
                equip_filters["es"] = {"min": es_min}
                summary_parts.append(f"≥{es_min} ES")
            if defs.get("ev", 0) >= 120:
                ev_min = max(80, int(defs["ev"] * 0.52))
                equip_filters["ev"] = {"min": ev_min}
                summary_parts.append(f"≥{ev_min} EV")

        if ele_res >= 20:
            rmin = max(15, int(ele_res * (0.45 if is_early_leveling else 0.52)))
            and_filters.append({"id": STAT_IDS["pseudo_ele_res"], "value": {"min": rmin}})
            summary_parts.append(f"+{rmin}% Ele Res")

        if category == "armour.gloves" and not is_early_leveling:
            g_opts: list[dict[str, Any]] = []
            fphys = _extract_range_mid(r"Adds (\d+) to (\d+) Physical Damage to Attacks", mods)
            aspd = _extract_num(r"(\d+)% increased Attack Speed", mods)
            cdmg = _extract_num(r"(\d+)% increased Critical Damage Bonus", mods)
            if fphys:
                g_opts.append({"id": STAT_IDS["flat_phys_attacks"], "value": {"min": max(3, int(fphys * stat_relax))}})
            if aspd:
                g_opts.append({"id": STAT_IDS["attack_speed"], "value": {"min": max(5, int(aspd * stat_relax))}})
            if cdmg:
                g_opts.append({"id": STAT_IDS["crit_dmg"], "value": {"min": max(10, int(cdmg * stat_relax))}})
            if g_opts:
                extra_stat_groups.append({"type": "count", "value": {"min": 1}, "filters": g_opts})
                summary_parts.append("Atk/Crit")

        if chaos_res and chaos_res >= 20 and not is_leveling:
            cmin = max(12, int(chaos_res * 0.55))
            and_filters.append({"id": STAT_IDS["pseudo_chaos_res"], "value": {"min": cmin}})

    # 8. Jewellery (Amulet, Rings, Belt)
    elif category in ("accessory.amulet", "accessory.ring", "accessory.belt"):
        slot_lbl = {"accessory.amulet": "Amulet", "accessory.ring": "Ring", "accessory.belt": "Belt"}[category]
        summary_parts.append(slot_lbl)
        life = _extract_num(r"\+(\d+) to maximum Life", mods)
        ele_res = _sum_ele_res(mods)
        chaos_res = _extract_num(r"\+(\d+)% to Chaos Resistance", mods)
        spirit = _extract_num(r"\+(\d+) to Spirit", mods)

        if category == "accessory.amulet":
            lvl_res, lvl_lbl = _skill_level_filter(mods, relax_by=0 if stage_tier in ("starter", "ssf") else 1)
            if lvl_res and not is_leveling:
                if lvl_res["type"] == "single":
                    and_filters.append(lvl_res["filter"])
                else:
                    extra_stat_groups.append(lvl_res["group"])
                summary_parts.append(lvl_lbl)
            if spirit and spirit >= 20:
                sp_min = max(20, int(spirit * (0.60 if is_leveling else 0.68)))
                extra_stat_groups.append(_spirit_count_group(sp_min))
                summary_parts.append(f"+{sp_min} Spirit")

        if life and life > 0:
            lmin = max(20, int(life * stat_relax))
            and_filters.append({"id": STAT_IDS["pseudo_life"], "value": {"min": lmin}})
            summary_parts.append(f"+{lmin} Life")

        if ele_res >= 16:
            rmin = max(15, int(ele_res * (0.45 if is_early_leveling else 0.52)))
            and_filters.append({"id": STAT_IDS["pseudo_ele_res"], "value": {"min": rmin}})
            summary_parts.append(f"+{rmin}% Ele Res")

        if category == "accessory.ring" and not is_early_leveling:
            r_opts: list[dict[str, Any]] = []
            c_spd = _extract_num(r"(\d+)% increased Cast Speed", mods)
            fphys = _extract_range_mid(r"Adds (\d+) to (\d+) Physical Damage to Attacks", mods)
            flig = _extract_range_mid(r"Adds (\d+) to (\d+) Lightning Damage to Attacks", mods)
            fcold = _extract_range_mid(r"Adds (\d+) to (\d+) Cold Damage to Attacks", mods)
            ffire = _extract_range_mid(r"Adds (\d+) to (\d+) Fire Damage to Attacks", mods)
            mreg = _extract_num(r"(\d+)% increased Mana Regeneration Rate", mods)
            if c_spd:
                r_opts.append({"id": STAT_IDS["cast_speed"], "value": {"min": max(5, int(c_spd * stat_relax))}})
            if fphys:
                r_opts.append({"id": STAT_IDS["flat_phys_attacks"], "value": {"min": max(3, int(fphys * stat_relax))}})
            if flig:
                r_opts.append({"id": STAT_IDS["flat_light_attacks"], "value": {"min": max(4, int(flig * stat_relax))}})
            if fcold:
                r_opts.append({"id": STAT_IDS["flat_cold_attacks"], "value": {"min": max(4, int(fcold * stat_relax))}})
            if ffire:
                r_opts.append({"id": STAT_IDS["flat_fire_attacks"], "value": {"min": max(4, int(ffire * stat_relax))}})
            if mreg:
                r_opts.append({"id": STAT_IDS["mana_regen"], "value": {"min": max(15, int(mreg * stat_relax))}})
            if r_opts:
                extra_stat_groups.append({"type": "count", "value": {"min": 1}, "filters": r_opts})

        if chaos_res and chaos_res >= 20 and not is_leveling:
            cmin = max(12, int(chaos_res * 0.55))
            and_filters.append({"id": STAT_IDS["pseudo_chaos_res"], "value": {"min": cmin}})

    if equip_filters:
        query_filters["equipment_filters"] = {"disabled": False, "filters": equip_filters}

    query = {
        "status": {"option": "available"},
        "filters": query_filters,
        "stats": [{"type": "and", "filters": and_filters}, *extra_stat_groups],
    }

    return {
        "slug": encode_trade2_query(query),
        "summary": " · ".join(summary_parts),
        "query": query,
    }
