"""Game data extraction & indexed graph/skill/item catalog backed by Headless PoB2."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

import networkx as nx

from poe2_engine.config import CACHE_DIR
from poe2_engine.pob_runtime import PoBWorker


# Approximate PoE2 character level when each Uncut Skill Gem Tier becomes available
UNCUT_TIER_MIN_LEVEL: dict[int, int] = {
    1: 1,
    2: 3,
    3: 6,
    4: 10,
    5: 14,
    6: 18,
    7: 22,
    8: 26,
    9: 31,
    10: 36,
    11: 41,
    12: 46,
    13: 52,
    14: 58,
    15: 64,
    16: 66,
    17: 72,
    18: 78,
    19: 84,
    20: 90,
}

# PoE2 0.5 character level when each Uncut Support Gem Tier (1-5) drops
SUPPORT_TIER_MIN_LEVEL: dict[int, int] = {
    1: 1,
    2: 16,
    3: 33,
    4: 45,
    5: 55,
}

_ROMAN_SUFFIX_RE = re.compile(r"\s+(?:i|ii|iii|iv|v)$", re.IGNORECASE)

# PoE2 1.0 gem renames (0.5 name -> 1.0 canonical name)
RENAMED_GEMS_1_0: dict[str, str] = {
    "galvanic shards": "Shockburst Shards",
    "shockburst rounds": "Galvanic Rounds",
    "mirage archer": "Projected Mirage",
    "brutality iii": "Pure Brutality",
    "elemental armament iii": "Elemental Focus",
    "ambush": "Find Weakness",
    "inhibitor": "Charge Inhibitor",
}

_WARD_COST_ONLY_IN_LUA_GEMS: frozenset[str] = frozenset({
    "olroth's conviction",
    "runic extraction",
})

# Supports whose PoB2 `Condition:Channelling` + `SecondsChannelled` multiplier stays 0 (`1.00x`) under honest evaluation
_UNMODELED_DEAD_CHANNEL_SUPPORTS: frozenset[str] = frozenset({
    "burgeon i",
    "burgeon ii",
})


def allocated_stats(node, node_id, choices):
    """A variant parent lists every option for display. Only one grants stats."""
    options = node.get("variantOptions")
    if not options:
        return node.get("stats") or ()
    choices = choices or {}
    value = choices.get(str(node_id), choices.get(int(node_id)))
    return next((o.get("stats") or () for o in options if str(o["effectId"]) == str(value)), ())


def requires_runic_ward_pool(gem: "GemInfo | None") -> bool:
    """Return True if an active or support gem spends, drains, or adds a Runic Ward cost in PoE2 1.0."""
    if gem is None:
        return False
    nlow = gem.name.strip().lower()
    if nlow in _WARD_COST_ONLY_IN_LUA_GEMS:
        return True
    dlow = (gem.description or "").lower()
    if "runic ward" not in dlow:
        return False
    # Runic Ward generators (Animus Exchange, Remnants of Kalguur) create Ward rather than spending pre-existing Ward
    if "recover runic ward" in dlow or "generate a runic ward remnant" in dlow:
        return False
    return True


def requires_mana_fuel_spending(gem: "GemInfo | None") -> bool:
    """Return True if a skill requires spending Mana on *other* skills to generate Fuel (e.g. PoE2 1.0 Incinerate)."""
    if gem is None:
        return False
    dlow = (gem.description or "").lower()
    return "gain fuel by spending mana" in dlow or "cannot gain fuel while using this skill" in dlow


_SUPPORT_EXCLUSION_TERMS = (
    "unable to deal or take damage",
    "cannot deal damage",
    "not on low life",
    "cannot be used",
    "glory requirement",
    "flask charge",
    "during the effect of your life flask",
    "gain a cooldown",
    "gain a long cooldown",
    "gain a moderate cooldown",
    "gaining a cooldown",
    "adding a cooldown",
    "cost runic ward",
    "cannot reload normally",
    "remove all rage",
    "corrupted blood on you",
    "sacrifice a portion of your life",
    "lose life, mana, and energy shield",
    "lose life based on your rage",
    "explode when reduced to low life",
)


def is_unmodeled_dead_support(gem: "GemInfo | None") -> bool:
    """Return True if a support gem evaluates to a 1.00x no-op in Headless PoB2 under honest boss config."""
    if gem is None or not gem.is_support:
        return False
    return gem.name.strip().lower() in _UNMODELED_DEAD_CHANNEL_SUPPORTS


def items_grant_runic_ward(
    items: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None,
    game_data: "GameData | None" = None,
    allocated_nodes: list[int] | tuple[int, ...] | set[int] | None = None,
) -> bool:
    """Return True if equipped items or allocated passives/ascendancy notables (e.g. Target: Cadigan's Forge) grant Maximum Runic Ward."""
    for it in (items or ()):
        raw_low = str(it.get("raw", "") if isinstance(it, dict) else it).lower()
        if "to maximum runic ward" in raw_low or "extra maximum runic ward" in raw_low:
            return True
    if game_data is not None and allocated_nodes:
        for nid in allocated_nodes:
            nd = game_data.nodes.get(int(nid))
            if isinstance(nd, dict):
                st_low = " ".join(str(s) for s in (nd.get("stats") or ())).lower()
                if "to maximum runic ward" in st_low or "extra maximum runic ward" in st_low:
                    return True
    return False


def has_pyromantic_pact(
    game_data: "GameData | None",
    allocated_nodes: list[int] | tuple[int, ...] | set[int] | None,
) -> bool:
    """Return True ONLY when an allocated node replaces Maximum Mana with Infernal Flame.

    In PoE2 1.0 (node 34419), Infernalist's Pyromantic Pact was reworked to grant extra Fire
    damage scaling with Mana + extra Mana cost rather than replacing Mana with Infernal Flame,
    so 1.0 Pyromantic Pact returns False while legacy 0.4/0.5 Infernal Flame nodes return True.
    """
    if game_data is None or not allocated_nodes:
        return False
    for nid in allocated_nodes:
        nd = game_data.nodes.get(int(nid))
        if not isinstance(nd, dict):
            continue
        st_low = " ".join(str(s) for s in (nd.get("stats") or ())).lower()
        if "infernal flame" in st_low or "replaces maximum mana" in st_low:
            return True
    return False


def has_pyromantic_pact_1_0(
    game_data: "GameData | None",
    allocated_nodes: list[int] | tuple[int, ...] | set[int] | None,
) -> bool:
    """Return True when the reworked PoE2 1.0 Pyromantic Pact (Mana-scaling extra Fire, no Infernal Flame) is allocated."""
    if game_data is None or not allocated_nodes:
        return False
    for nid in allocated_nodes:
        nd = game_data.nodes.get(int(nid))
        if not isinstance(nd, dict):
            continue
        st_low = " ".join(str(s) for s in (nd.get("stats") or ())).lower()
        if "infernal flame" in st_low or "replaces maximum mana" in st_low:
            continue
        if str(nd.get("name", "")).strip().lower() == "pyromantic pact" or "grants skill: pyromantic pact" in st_low:
            return True
    return False

# PoE2 1.0 Patch Notes Section F: supports removed or no longer obtainable in 1.0
_UNOBTAINABLE_1_0_SUPPORTS: frozenset[str] = frozenset({
    "volatility",
    "catharsis",
    "admixture",
    "alignment i",
    "alignment ii",
    "alignment iii",
    "armour break i",
    "armour break ii",
    "armour break iii",
    "barbs iii",
    "bleed i",
    "bleed ii",
    "bleed iii",
    "bleed iv",
    "blindside",
    "bounty ii",
    "branching fissures",
    "brutus' brain",
    "catha's brilliance",
    "cold penetration",
    "fire penetration",
    "fire penetration ii",
    "lightning penetration",
    "commiserate",
    "crackling barrier",
    "excise",
    "execrate",
    "incision",
    "inexorable critical i",
    "inexorable critical ii",
    "overreach",
    "persistent ground iii",
    "pin ii",
    "pin iii",
    "pinpoint critical",
    "poison i",
    "poison ii",
    "poison iii",
    "practical magic ii",
    "projectile acceleration iii",
    "reinforced totems i",
    "reinforced totems ii",
    "remnant potency iii",
    "rending apex",
    "syzygy",
    "upwelling i",
    "upwelling ii",
    "urgent totems iii",
})

# PoE2 0.5 verified fallback game constants & ModItem.lua T1 affix ceilings.
# Automatically overridden at runtime by `data/cache/constants.json` produced by `poe2-engine extract`.
DEFAULT_GAME_CONSTANTS: dict[str, Any] = {
    "treeVersion": "0_5",
    "armourRatio": 10,
    "maxPlayerPDR": 90,
    "evadeChanceCap": 95,
    "baseBlockCap": 50,
    "deflectChanceCap": 95,
    "baseDeflectEffect": 40,
    "maxDeflectEffect": 100,
    "baseEsRechargeDelay": 4.0,
    "baseEsRechargeRatePct": 12.5,
    "baseMoveSpeed": 3.7,
    "chaosEsDamageMult": 2.0,
    "campaignQuestPassives": 24,
    "maxWeaponSetPoints": 24,
    "maxAscendancyPoints": 8,
    "monsterAccuracyByLevel": {
        "65": 1114,
        "66": 1158,
        "67": 1204,
        "68": 1251,
        "69": 1300,
        "70": 1351,
        "71": 1403,
        "72": 1457,
        "73": 1514,
        "74": 1572,
        "75": 1632,
        "76": 1694,
        "77": 1758,
        "78": 1824,
        "79": 1893,
        "80": 1964,
        "81": 2038,
        "82": 2114,
        "83": 2192,
        "84": 2273,
        "85": 2357,
    },
    "modItemCaps": {
        "chaos_res": 27,
        "all_attr_amulet": 24,
        "all_attr_ring": 13,
        "single_attr_high": 36,
        "single_attr_std": 33,
        "weapon_phys_pct": 179,
        "ranged_attack_speed": 19,
        "sceptre_minion_lvl": 4,
        "proj_lvl_bow_spear": 4,
        "proj_lvl_crossbow": 5,
        "melee_lvl_1h": 4,
        "melee_lvl_2h": 5,
        "focus_spell_lvl": 2,
        "amulet_skill_lvl": 3,
        "wand_spell_pct": 119,
        "wand_spell_crit": 73,
        "focus_spell_crit": 59,
        "sceptre_allies_dmg": 119,
        "sceptre_allies_spd": 16,
        "sceptre_spirit_pct": 65,
        "ring_life": 119,
        "armour_def_pct_body": 110,
        "armour_def_pct_slot": 100,
        "flat_es_body": 96,
        "flat_es_focus": 90,
        "flat_es_helm": 73,
        "spirit_body": 61,
        "spirit_amulet": 50,
        "mana_regen_pct": 69,
        "helmet_crit": 34,
        "ring_mana_leech": 6.9,
    },
}

_CONSTANTS_CACHE: dict[tuple[str, float], dict[str, Any]] = {}


# Folder of the catalogue this process loaded last. A pinned run must not read the live folder's constants.
_loaded_catalogue: Path | None = None


def load_game_constants(cache_dir: Path | None = None) -> dict[str, Any]:
    """Load PoB2-extracted `constants.json` merged over `DEFAULT_GAME_CONSTANTS` (mtime-cached).

    Without a folder this reads the catalogue loaded by `load_game_data`, or the default one before any load.
    """
    if cache_dir is None:
        pinned = _loaded_catalogue is not None and (_loaded_catalogue / "constants.json").is_file()
        cache_dir = _loaded_catalogue if pinned else CACHE_DIR
    const_path = Path(cache_dir) / "constants.json"
    try:
        mtime = const_path.stat().st_mtime if const_path.exists() else -1.0
    except OSError:
        mtime = -1.0
    cache_key = (str(const_path.resolve()), mtime)
    cached = _CONSTANTS_CACHE.get(cache_key)
    if cached is not None:
        return cached

    merged: dict[str, Any] = {
        **DEFAULT_GAME_CONSTANTS,
        "monsterAccuracyByLevel": dict(DEFAULT_GAME_CONSTANTS["monsterAccuracyByLevel"]),
        "modItemCaps": dict(DEFAULT_GAME_CONSTANTS["modItemCaps"]),
    }
    if mtime >= 0.0:
        try:
            raw = json.loads(const_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if k in ("monsterAccuracyByLevel", "modItemCaps") and isinstance(v, dict):
                        merged[k] = {**merged[k], **v}
                    elif v is not None:
                        merged[k] = v
        except Exception:
            pass

    _CONSTANTS_CACHE[cache_key] = merged
    return merged


@dataclass
class AscendancyInfo:
    id: int
    name: str
    start_node_id: int | None
    replace: str | None = None


@dataclass
class ClassInfo:
    id: int
    name: str
    start_node_id: int
    base_str: int
    base_dex: int
    base_int: int
    ascendancies: list[AscendancyInfo]


@dataclass
class GemInfo:
    id: str
    game_id: str
    name: str
    granted_effect_id: str
    gem_type: str
    tier: int
    req_level: int
    req_str: int
    req_dex: int
    req_int: int
    natural_max_level: int
    tags: list[str]
    weapon_types: list[str]
    cast_time: float
    is_support: bool
    is_spirit: bool
    spirit_cost: int
    description: str = ""
    has_second_effect: bool = False
    stat_sets: list[dict[str, Any]] = field(default_factory=list)
    max_stages: int = 0
    gem_families: tuple[str, ...] = ()
    is_lineage: bool = False
    cooldown: float = 0.0
    skill_types: frozenset[int] = frozenset()
    add_skill_types: frozenset[int] = frozenset()
    minion_skill_types: frozenset[int] = frozenset()
    extra_effects: tuple[tuple[frozenset[int], frozenset[int], bool], ...] = ()
    require_skill_types: tuple[int, ...] = ()
    exclude_skill_types: tuple[int, ...] = ()
    ignore_minion_types: bool = False
    support_gems_only: bool = False
    from_item: bool = False
    cannot_be_supported: bool = False

    @property
    def unlock_level(self) -> int:
        if self.is_support:
            if self.tier in SUPPORT_TIER_MIN_LEVEL:
                return SUPPORT_TIER_MIN_LEVEL[self.tier]
            return max(self.req_level, 65 if self.is_lineage else 1)
        return max(self.req_level, UNCUT_TIER_MIN_LEVEL.get(self.tier, 1))


def support_family_keys(gem: GemInfo | None, fallback_name: str = "") -> frozenset[str]:
    """Return canonical PoB2 gemFamily exclusion keys for a support gem.

    Uses PoB2's exported `grantedEffect.gemFamily` when present (handling all cross-name
    family exclusions), falling back to stripping trailing Roman numerals (`I`–`V`).
    """
    if gem is not None and gem.gem_families:
        keys = frozenset(f.strip().lower() for f in gem.gem_families if f and f.strip())
        if keys:
            return keys
    name = (gem.name if gem is not None else fallback_name) or ""
    norm = _ROMAN_SUFFIX_RE.sub("", name.strip().lower()).strip()
    return frozenset((norm,)) if norm else frozenset()


@dataclass
class CapturedMinionInfo:
    """PoB2-extracted curated Tamed Companion Beast or Bindable Spectre entry."""
    id: str
    name: str
    kind: str  # "beast" or "spectre"
    monster_category: str = ""
    is_unique_boss: bool = False
    damage: float = 1.0
    crit_chance: float = 5.0
    attack_time: float = 1.5
    life: float = 1.0
    companion_reservation: float = 0.0  # % of Max Spirit
    spectre_reservation: float = 50.0   # flat Spirit
    skill_count: int = 1
    recommended: bool = False
    min_spawn_act: int = 0
    min_spawn_level: int = 0
    min_spawn_zone: str = ""


_UNVIABLE_CAPTURED_MINION_ID_RE = re.compile(
    r"(ExcavatorOrb|ExplosivePig|BogCorpse|DrownedCrewGhost|VaalConstructSkitterbot|ProcessionBanner|SandLeaper02|DesertLeaper|MutewindWomanDualSword|Summoned$)",
    re.IGNORECASE,
)
_UNVIABLE_BOSS_ADD_RE = re.compile(r"BossMinion", re.IGNORECASE)


def is_unviable_sustained_captured_minion(cm: CapturedMinionInfo | None) -> bool:
    """Return True if a Spectre/Beast is a self-destruct/suicide unit, non-DPS utility banner, unbindable Spectre boss add, or has no bindable spawn zone.

    PoB2 calculates self-destruct explosions (e.g. Zealous Excavator `ExcavatorOrb` -> `GSExcavatorOrbExplosion`)
    at `castTime = 1.0s` without modeling minion death + PoE2's 8.0s base Reviving Minion timer and zero-minion clear downtime.
    Unique Boss Beasts (`cm.kind == "beast" and cm.is_unique_boss`, e.g. Mighty Silverfist `QuadrillaBossMinion1`)
    are legally tamed by Spirit Walker (`The Natural Order`) and must NOT be blocked by the Spectre `BossMinion` regex.
    """
    if cm is None:
        return True
    if cm.attack_time <= 0.05:
        return True
    if cm.min_spawn_level <= 0 and not (cm.kind == "beast" and cm.is_unique_boss):
        return True
    if _UNVIABLE_CAPTURED_MINION_ID_RE.search(cm.id):
        return True
    if not (cm.kind == "beast" and cm.is_unique_boss) and _UNVIABLE_BOSS_ADD_RE.search(cm.id):
        return True
    return False


def is_high_tier_combat_beast(cm: CapturedMinionInfo | None) -> bool:
    """Return True for viable high-tier combat Beasts purely from extracted PoB2 combat stats.

    Upstream PoB2 `Spectres.lua` only flags a small curated subset with `recommendedBeast`.
    Promoting viable non-suicidal beasts with strong base damage, survivability, and multi-skill
    kits (`damage >= 1.8`, `life >= 1.8`, `skill_count >= 3` or `damage >= 2.2`, `life >= 2.0`,
    `skill_count >= 2`) keeps high-tier combat beasts cleanly recommended without name hardcoding.
    """
    if cm is None or cm.kind != "beast" or is_unviable_sustained_captured_minion(cm):
        return False
    if cm.recommended:
        return True
    if cm.attack_time <= 0.05 or cm.attack_time > 2.5:
        return False
    return (
        (cm.damage >= 1.8 and cm.life >= 1.8 and cm.skill_count >= 3)
        or (cm.damage >= 2.2 and cm.life >= 2.0 and cm.skill_count >= 2)
    )


@dataclass(frozen=True)
class SkillUnlockInfo:
    """Data-driven campaign unlock metadata for active & tier-0 bound/ascendancy/item-granted skills."""

    min_level: int
    label: str
    req_asc_node: int | None = None
    min_asc_points: int = 0
    alt_item_level: int | None = None


_GRANTS_SKILL_RE = re.compile(
    r"Grants Skill:\s*(?:Level\s*\([^)]+\)\s*|Level\s*\d+\s*)?([^\r\n]+)",
    re.IGNORECASE,
)
_RAW_LEVEL_REQ_RE = re.compile(r"LevelReq:\s*(\d+)", re.IGNORECASE)


@dataclass
class GameData:
    tree_version: str
    classes: dict[int, ClassInfo]
    classes_by_name: dict[str, ClassInfo]
    nodes: dict[int, dict[str, Any]]
    main_graph: nx.Graph
    ascendancy_graphs: dict[str, nx.Graph]
    active_gems: list[GemInfo]
    support_gems: list[GemInfo]
    spirit_gems: list[GemInfo]
    gems_by_name: dict[str, GemInfo]
    bases: list[dict[str, Any]]
    bases_by_type: dict[str, list[dict[str, Any]]]
    uniques: list[dict[str, Any]]
    uniques_by_name: dict[str, dict[str, Any]] = field(default_factory=dict)
    active_gems_by_name: dict[str, GemInfo] = field(default_factory=dict)
    support_gems_by_name: dict[str, GemInfo] = field(default_factory=dict)
    constants: dict[str, Any] = field(default_factory=lambda: load_game_constants())
    beasts: list[CapturedMinionInfo] = field(default_factory=list)
    spectres: list[CapturedMinionInfo] = field(default_factory=list)
    captured_minions_by_id: dict[str, CapturedMinionInfo] = field(default_factory=dict)
    spectre_overrides: dict[str, str] = field(default_factory=dict)
    oracle_unseen_graph: nx.Graph = field(default_factory=nx.Graph)
    quest_reward_node_ids: frozenset[int] = field(default_factory=frozenset)

    def resolve_captured_minion_id(self, minion_id: str) -> str:
        """Resolve any pre-capture Ambush/wrapper monster ID through PoB2's `SpectreOverrides.dat` mapping."""
        mid = (minion_id or "").strip()
        if not mid:
            return ""
        return self.spectre_overrides.get(mid, mid)

    def resolve_captured_minion(
        self,
        skill_minion_id: str = "",
        skill_minion_name: str = "",
        kind: str = "",
    ) -> CapturedMinionInfo | None:
        """Look up a `CapturedMinionInfo` by monster ID or display name (for Spectre/Companion Act spawn gates)."""
        mid = self.resolve_captured_minion_id(skill_minion_id)
        if mid:
            if kind == "spectre":
                for sp_m in self.spectres:
                    if sp_m.id == mid:
                        return sp_m
            elif kind == "beast":
                for bs_m in self.beasts:
                    if bs_m.id == mid:
                        return bs_m
            if mid in self.captured_minions_by_id:
                return self.captured_minions_by_id[mid]
        nm_low = (skill_minion_name or "").strip().lower()
        if not nm_low:
            return None
        pool = (
            self.spectres
            if kind == "spectre"
            else (self.beasts if kind == "beast" else [*self.spectres, *self.beasts])
        )
        matches = [m for m in pool if m.name.strip().lower() == nm_low]
        if not matches:
            return None
        return min(
            matches,
            key=lambda m: (
                m.min_spawn_level if m.min_spawn_level > 0 else 999,
                m.spectre_reservation if m.kind == "spectre" else m.companion_reservation,
            ),
        )
    skill_type_map: dict[str, int] = field(default_factory=dict)
    _tier0_unlock_cache: dict[str, Any] = field(default_factory=dict, repr=False)

    def gem_has_skill_type(self, gem: GemInfo | None, type_name: str) -> bool:
        """Data-driven PoB2 `SkillType` query across primary, extra (`additionalGrantedEffectId*`), and `addSkillTypes`."""
        if gem is None or not self.skill_type_map:
            return False
        tid = self.skill_type_map.get(type_name)
        if tid is None:
            return False
        if tid in gem.skill_types or tid in gem.add_skill_types:
            return True
        return any(tid in ee[0] for ee in gem.extra_effects)

    def gem_consumes_freeze(self, gem: GemInfo | None, supports: list[GemInfo] | tuple[GemInfo, ...] | list[str] = ()) -> bool:
        """Return True iff `gem` or any linked support carries PoB2 `SkillType.SkillConsumesFreeze`."""
        if self.gem_has_skill_type(gem, "SkillConsumesFreeze"):
            return True
        for sup in supports or ():
            s_obj = self.gems_by_name.get(sup) if isinstance(sup, str) else sup
            # The hit of a spell with Elemental Discharge is the same with and without a Freeze. The blast is paid apart.
            if s_obj is not None and s_obj.name != "Elemental Discharge" and self.gem_has_skill_type(
                    s_obj, "SkillConsumesFreeze"):
                return True
        return False

    def gem_is_merging_shotgun(self, gem: GemInfo | None, stat_set_idx: int | None = None) -> bool:
        """Return True iff `gem` (on `stat_set_idx`) fires merging/shotgunning projectiles according to PoB2 skill data."""
        if gem is None:
            return False
        if gem.stat_sets and stat_set_idx is not None:
            for ss in gem.stat_sets:
                if int(ss.get("index", 0) or 0) == stat_set_idx:
                    if ss.get("projectilesNotFired"):
                        return False
                    if "canShotgun" in ss:
                        return bool(ss.get("canShotgun")) or self.gem_has_skill_type(gem, "Merging")
        return self.gem_has_skill_type(gem, "Merging")

    def gem_stat_set_spread_std_dev(self, gem: GemInfo | None, stat_set_idx: int = 1) -> float:
        if gem is None or not gem.stat_sets:
            return 0.0
        for ss in gem.stat_sets:
            if int(ss.get("index", 0) or 0) == stat_set_idx:
                return float(ss.get("spreadStdDev", 0.0) or 0.0)
        return float(gem.stat_sets[0].get("spreadStdDev", 0.0) or 0.0)

    def _does_type_expression_match(
        self,
        expr: tuple[int, ...],
        skill_types: frozenset[int],
        minion_types: frozenset[int] | None = None,
    ) -> bool:
        """Evaluate PoB2 RPN postfix `SkillType` expression (`CalcTools.doesTypeExpressionMatch`)."""
        if not expr:
            return False
        op_or = self.skill_type_map.get("OR")
        op_and = self.skill_type_map.get("AND")
        op_not = self.skill_type_map.get("NOT")
        stack: list[bool] = []
        for st in expr:
            if op_or is not None and st == op_or:
                if len(stack) >= 2:
                    rhs = stack.pop()
                    stack[-1] = stack[-1] or rhs
            elif op_and is not None and st == op_and:
                if len(stack) >= 2:
                    rhs = stack.pop()
                    stack[-1] = stack[-1] and rhs
            elif op_not is not None and st == op_not:
                if stack:
                    stack[-1] = not stack[-1]
            else:
                matched = (st in skill_types) or bool(minion_types and st in minion_types)
                stack.append(matched)
        return any(stack)

    def can_support_gem(
        self,
        active_gem: GemInfo,
        support_gem: GemInfo,
        *,
        extra_skill_types: frozenset[int] | None = None,
    ) -> bool:
        """Exact mirror of PoB2 `CalcTools.canGrantedEffectSupportActiveSkill`."""
        if not support_gem.is_support or active_gem.is_support:
            return False
        if support_gem.name.strip().lower() == active_gem.name.strip().lower():
            return False
        if not self.skill_type_map or not active_gem.skill_types:
            return True
        if support_gem.support_gems_only and active_gem.from_item:
            return False

        st_xbow_ammo = self.skill_type_map.get("CrossbowAmmoSkill")
        is_ammo_loader_wrapper = bool(
            st_xbow_ammo is not None and st_xbow_ammo in active_gem.skill_types and active_gem.extra_effects
        )
        req_targets_ammo_loader = bool(
            st_xbow_ammo is not None and st_xbow_ammo in support_gem.require_skill_types
        )

        extra = extra_skill_types or frozenset()
        effects: list[tuple[frozenset[int], frozenset[int], bool]] = []
        if not is_ammo_loader_wrapper or req_targets_ammo_loader:
            effects.append((active_gem.skill_types | extra, active_gem.minion_skill_types, active_gem.cannot_be_supported))
        effects.extend((eff_st | extra, eff_mst, eff_no_sup) for eff_st, eff_mst, eff_no_sup in active_gem.extra_effects)
        for eff_st, eff_mst, eff_no_sup in effects:
            if eff_no_sup or not eff_st:
                continue
            eff_minion = None if support_gem.ignore_minion_types else eff_mst
            if support_gem.exclude_skill_types and self._does_type_expression_match(
                support_gem.exclude_skill_types, eff_st
            ):
                continue
            if not support_gem.require_skill_types or self._does_type_expression_match(
                support_gem.require_skill_types, eff_st, eff_minion
            ):
                return True
        # Meta container gems (Spell Totem, Cast on Crit, Weaver's Trap) forward payload supports
        # only when the support itself matches an actual socketed active or meta requirement.
        # Keep fallback for unlinked container gems whose socketed payload isn't represented separately.
        st_combo = self.skill_type_map.get("ComboStacking")
        if "meta" in active_gem.tags and not (st_combo is not None and st_combo in support_gem.require_skill_types):
            return True
        return False

    def _ensure_tier0_unlock_index(self) -> dict[str, Any]:
        if self._tier0_unlock_cache:
            return self._tier0_unlock_cache

        base_grant_lvl: dict[str, int] = {}
        base_req_by_name: dict[str, int] = {}
        for blist in self.bases_by_type.values():
            for b in blist:
                bname = str(b.get("name") or "").strip().lower()
                rl = max(1, int(b.get("reqLevel") or 1))
                if bname:
                    base_req_by_name[bname] = rl
                if b.get("hidden"):
                    continue
                imp = str(b.get("implicit") or "")
                for m in _GRANTS_SKILL_RE.finditer(imp):
                    sk = m.group(1).strip().lower()
                    if sk:
                        base_grant_lvl[sk] = min(base_grant_lvl.get(sk, 999), rl)

        uniq_grant_lvl: dict[str, int] = {}
        for u in self.uniques:
            raw = str(u.get("raw") or "")
            bname = str(u.get("base") or "").strip().lower()
            ulvl = int(u.get("reqLevel") or base_req_by_name.get(bname, 1) or 1)
            m_rl = _RAW_LEVEL_REQ_RE.search(raw)
            if m_rl:
                ulvl = max(ulvl, int(m_rl.group(1)))
            for m in _GRANTS_SKILL_RE.finditer(raw):
                sk = m.group(1).strip().lower()
                if sk:
                    uniq_grant_lvl[sk] = min(uniq_grant_lvl.get(sk, 999), max(1, ulvl))

        asc_start_by_name: dict[str, int] = {}
        for cls in self.classes.values():
            for asc in cls.ascendancies:
                if asc.start_node_id is not None:
                    asc_start_by_name[asc.name.lower()] = asc.start_node_id

        # Map (asc_low, skill_low) -> (node_id, min_asc_points) and skill_low -> list[(asc_low, node_id, min_asc_points)]
        asc_grants: dict[tuple[str, str], tuple[int, int]] = {}
        asc_grants_by_skill: dict[str, list[tuple[str, int, int]]] = {}
        for nid, meta in self.nodes.items():
            aname = str(meta.get("ascendancyName") or "").strip()
            if not aname:
                continue
            alow = aname.lower()
            ag = self.ascendancy_graphs.get(aname)
            start_id = asc_start_by_name.get(alow)
            for st_line in (meta.get("stats") or ()):
                for m in _GRANTS_SKILL_RE.finditer(str(st_line)):
                    sk = m.group(1).strip().lower()
                    if not sk:
                        continue
                    pts = 2
                    if ag is not None and start_id is not None and start_id in ag and nid in ag:
                        try:
                            path = nx.shortest_path(ag, start_id, nid)
                            pts = max(
                                1,
                                sum(1 for x in path[1:] if not self.nodes.get(x, {}).get("isMultipleChoiceOption")),
                            )
                        except nx.NetworkXNoPath:
                            pts = 2
                    prev = asc_grants.get((alow, sk))
                    if prev is None or pts < prev[1]:
                        asc_grants[(alow, sk)] = (nid, pts)
                        asc_grants_by_skill.setdefault(sk, []).append((alow, nid, pts))

        self._tier0_unlock_cache = {
            "base": base_grant_lvl,
            "unique": uniq_grant_lvl,
            "asc": asc_grants,
            "asc_by_skill": asc_grants_by_skill,
        }
        return self._tier0_unlock_cache

    def skill_unlock_info(
        self,
        gem: GemInfo,
        ascendancy_name: str = "",
        skill_minion_id: str = "",
        skill_minion_name: str = "",
    ) -> SkillUnlockInfo:
        """Resolve true campaign unlock level, required Ascendancy notable, and UI source badge for `gem`."""
        if gem.tier >= 1:
            return SkillUnlockInfo(min_level=gem.unlock_level, label=f"Uncut Lv {gem.tier}")

        low = gem.name.strip().lower()
        gid_low = gem.id.strip().lower()

        # 1. Bound / Captured companion & spectre gems (tier=0 transformed gems created by Tier-7 Lv-22 skills,
        #    additionally gated by the earliest campaign Act/area level where the specific monster actually spawns!)
        if low == "summon spectre" or gid_low.endswith("skillgemsummonspectre"):
            bind_gem = self.gems_by_name.get("Bind Spectre")
            lvl = bind_gem.unlock_level if bind_gem is not None and bind_gem.tier >= 1 else UNCUT_TIER_MIN_LEVEL.get(7, 22)
            cm = self.resolve_captured_minion(skill_minion_id, skill_minion_name, kind="spectre")
            if cm is not None and cm.min_spawn_level > 0:
                eff_lvl = max(lvl, int(cm.min_spawn_level))
                z_lbl = cm.min_spawn_zone or (f"Act {cm.min_spawn_act}" if 1 <= cm.min_spawn_act <= 6 else "Maps")
                return SkillUnlockInfo(min_level=eff_lvl, label=f"{z_lbl} · Lv {eff_lvl}")
            return SkillUnlockInfo(min_level=lvl, label=f"Bind Spectre · Lv {lvl}")
        if low == "tamed companion" or gid_low.endswith("skillgemsummonbeast"):
            tame_gem = self.gems_by_name.get("Tame Beast")
            lvl = tame_gem.unlock_level if tame_gem is not None and tame_gem.tier >= 1 else UNCUT_TIER_MIN_LEVEL.get(7, 22)
            cm = self.resolve_captured_minion(skill_minion_id, skill_minion_name, kind="beast")
            if cm is not None and cm.min_spawn_level > 0:
                eff_lvl = max(lvl, int(cm.min_spawn_level))
                z_lbl = cm.min_spawn_zone or (f"Act {cm.min_spawn_act}" if 1 <= cm.min_spawn_act <= 6 else "Maps")
                return SkillUnlockInfo(min_level=eff_lvl, label=f"{z_lbl} · Lv {eff_lvl}")
            return SkillUnlockInfo(min_level=lvl, label=f"Tame Beast · Lv {lvl}")

        # 1b. Innate Lv-1 Talisman form basic strikes (Bear Maul, Wolf Shred, Wyvern Rend on Lv 1 Changeling Talisman)
        gtags_set = set(gem.tags)
        if "shapeshift" in gtags_set and "strike" in gtags_set and "Talisman" in gem.weapon_types:
            return SkillUnlockInfo(min_level=1, label="Innate")

        idx = self._ensure_tier0_unlock_index()
        alow = (ascendancy_name or "").strip().lower()
        asc_match = idx["asc"].get((alow, low)) if alow else None
        if asc_match is None and not alow:
            cands = idx["asc_by_skill"].get(low) or []
            if len(cands) == 1:
                asc_match = (cands[0][1], cands[0][2])

        # 2. Ascendancy-granted skill (e.g. Concoctions, Djinns, Infernal Hound, Manifest Weapon, Supporting Fire)
        if asc_match is not None:
            req_nid, min_pts = asc_match
            if min_pts <= 2:
                trial_lvl = 22
            elif min_pts <= 4:
                trial_lvl = 38
            elif min_pts <= 6:
                trial_lvl = 60
            else:
                trial_lvl = 75
            alt_base_lvl = idx["base"].get(low)
            return SkillUnlockInfo(
                min_level=trial_lvl,
                label="Ascendancy",
                req_asc_node=req_nid,
                min_asc_points=min_pts,
                alt_item_level=alt_base_lvl,
            )

        # 3. Weapon-base implicit skill (e.g. Lv 1 Maul/Shred/Rend/Skeletal Warrior vs Lv 38 Offering Wand Exsanguinate)
        if low in idx["base"]:
            blvl = idx["base"][low]
            if blvl <= 1:
                return SkillUnlockInfo(min_level=1, label="Innate")
            return SkillUnlockInfo(min_level=blvl, label=f"Weapon · Lv {blvl}")

        # 4. Unique-only granted skill (e.g. Lv 72 Fury of the King -> Molten Crash)
        if low in idx["unique"]:
            ulvl = idx["unique"][low]
            if ulvl <= 1:
                return SkillUnlockInfo(min_level=1, label="Unique")
            return SkillUnlockInfo(min_level=ulvl, label=f"Unique · Lv {ulvl}")

        return SkillUnlockInfo(min_level=gem.unlock_level, label="Innate")

    def is_skill_unlocked(
        self,
        gem: GemInfo,
        max_level: int,
        ascendancy_name: str = "",
        allocated_asc_nodes: set[int] | list[int] | tuple[int, ...] | None = None,
        max_asc_points: int | None = None,
        skill_minion_id: str = "",
        skill_minion_name: str = "",
    ) -> bool:
        """Return True iff `gem` can legally be obtained and equipped at `max_level` and current Ascendancy progress."""
        info = self.skill_unlock_info(
            gem,
            ascendancy_name=ascendancy_name,
            skill_minion_id=skill_minion_id,
            skill_minion_name=skill_minion_name,
        )
        if info.req_asc_node is not None:
            asc_ok = max_level >= info.min_level
            if asc_ok:
                if allocated_asc_nodes is not None:
                    alloc_set = allocated_asc_nodes if isinstance(allocated_asc_nodes, set) else set(allocated_asc_nodes)
                    asc_ok = info.req_asc_node in alloc_set
                elif max_asc_points is not None:
                    asc_ok = max_asc_points >= info.min_asc_points
            if asc_ok:
                return True
            if info.alt_item_level is not None and max_level >= info.alt_item_level:
                return True
            return False
        return max_level >= info.min_level

    def is_node_unlocked(
        self,
        nid: int,
        asc_name: str = "",
        allocated_nodes: set[int] | list[int] | tuple[int, ...] = (),
    ) -> bool:
        """Return True iff `nid` has no `unlockConstraint` or all its prerequisites are satisfied."""
        node = self.nodes.get(nid)
        if not node:
            return False
        uc = node.get("unlockConstraint")
        if not isinstance(uc, dict):
            return True
        req_asc = str(uc.get("ascendancy") or "").strip()
        if req_asc and req_asc.lower() != (asc_name or "").strip().lower():
            return False
        req_nodes = uc.get("nodes") or []
        if not req_nodes:
            return True
        alloc_set = allocated_nodes if isinstance(allocated_nodes, set) else set(allocated_nodes)
        return all(int(r) in alloc_set for r in req_nodes)

    def main_graph_for(
        self,
        asc_name: str = "",
        asc_nodes: set[int] | list[int] | tuple[int, ...] = (),
        extra_nodes: set[int] | list[int] | tuple[int, ...] = (),
    ) -> nx.Graph:
        """Return the legal main passive tree graph for `(asc_name, asc_nodes)`.

        Oracle builds that have allocated `The Unseen Path` (5571) receive `oracle_unseen_graph`;
        Oracle builds with `Entwined Realities` (32905) also gain 1-hop edges from each Keystone
        to non-Keystone passives within PoB2's exact Medium Radius (`1150 * 0.84 = 966.0`).
        If `extra_nodes` includes legally unlocked non-ascendancy `unlockConstraint` nodes
        (e.g. PoE2 1.0 `The Hollowkeeper` or `Master of the Arena`), returns a copy with those
        nodes & their tree edges attached.
        """
        asc_low = (asc_name or "").strip().lower()
        asc_set = asc_nodes if isinstance(asc_nodes, set) else set(asc_nodes)
        use_unseen = (
            asc_low == "oracle"
            and 5571 in asc_set
            and self.oracle_unseen_graph.number_of_nodes() > 0
        )
        use_entwined = asc_low == "oracle" and 32905 in asc_set
        base_g = self.oracle_unseen_graph if use_unseen else self.main_graph

        if use_entwined:
            cache_attr = "_oracle_entwined_unseen_graph" if use_unseen else "_oracle_entwined_main_graph"
            cached = getattr(self, cache_attr, None)
            if cached is None:
                eg = base_g.copy()
                med_r2 = (1150.0 * 0.84) ** 2  # PoB2 Data.lua Medium radius * PassiveTreeJewelDistanceMultiplier
                ks_coords: list[tuple[int, float, float]] = []
                targets: list[tuple[int, float, float]] = []
                for nid in eg.nodes:
                    nd = self.nodes.get(nid)
                    if not nd or nd.get("ascendancyName") or nd.get("isClassStart"):
                        continue
                    x = nd.get("x")
                    y = nd.get("y")
                    if x is None or y is None:
                        continue
                    fx, fy = float(x), float(y)
                    if nd.get("isKeystone"):
                        ks_coords.append((nid, fx, fy))
                    else:
                        targets.append((nid, fx, fy))
                for k_id, kx, ky in ks_coords:
                    for t_id, tx, ty in targets:
                        dx = tx - kx
                        dy = ty - ky
                        if dx * dx + dy * dy <= med_r2 and not eg.has_edge(k_id, t_id):
                            eg.add_edge(k_id, t_id)
                setattr(self, cache_attr, eg)
                cached = eg
            base_g = cached

        if not extra_nodes:
            return base_g
        missing = [
            int(nid)
            for nid in extra_nodes
            if int(nid) not in base_g
            and int(nid) in self.nodes
            and not self.nodes[int(nid)].get("ascendancyName")
        ]
        if not missing:
            return base_g
        g = base_g.copy()
        for nid in missing:
            g.add_node(nid)
        for nid in missing:
            nd = self.nodes.get(nid) or {}
            for lid in nd.get("linked", []):
                lid_i = int(lid)
                if lid_i in g:
                    g.add_edge(nid, lid_i)
        return g

    def find_class(self, name_or_id: str | int) -> ClassInfo:
        if isinstance(name_or_id, int):
            return self.classes[name_or_id]
        key = name_or_id.strip().lower()
        for cname, cls in self.classes_by_name.items():
            if cname.lower() == key:
                return cls
        raise KeyError(f"Unknown class: {name_or_id}")

    def find_ascendancy(self, cls: ClassInfo, name: str) -> AscendancyInfo:
        key = name.strip().lower()
        for asc in cls.ascendancies:
            if asc.name.lower() == key:
                return asc
        raise KeyError(f"Unknown ascendancy '{name}' for class '{cls.name}'")

    @cached_property
    def gems_by_id(self) -> dict[str, GemInfo]:
        # Exported game IDs and Preview's internal IDs need not be the same.
        gems = [*self.active_gems, *self.support_gems, *self.spirit_gems]
        result = {g.game_id: g for g in gems if g.game_id}
        result.update({g.id: g for g in gems if g.id})
        return result

    def find_gem(self, name: str) -> GemInfo:
        if name in self.gems_by_name:
            return self.gems_by_name[name]
        key = name.strip().lower()
        for gname, g in self.gems_by_name.items():
            if gname.lower() == key:
                return g
        alias = RENAMED_GEMS_1_0.get(key)
        if alias:
            if alias in self.gems_by_name:
                return self.gems_by_name[alias]
            alias_low = alias.lower()
            for gname, g in self.gems_by_name.items():
                if gname.lower() == alias_low:
                    return g
        raise KeyError(f"Unknown gem: {name}")

    def get_compatible_supports(
        self,
        active_gem: GemInfo,
        max_level: int = 100,
        limit: int = 55,
        offense_profile: str = "",
        allow_lineage: bool = True,
        allow_runic_ward: bool = False,
        exclusion_log: dict[str, str] | None = None,
        price_rage_life: bool = False,
    ) -> list[GemInfo]:
        """Rank likely compatible support gems for an active skill by PoE2 0_5 tag, profile & multiplier synergy.

        Excludes trigger sub-skill supports ('grants_active_skill', except verified PoE2 0.5 Lineage supports),
        deduplicates support tier families BEFORE slicing `limit`, and gates Lineage supports strictly on `is_lineage`.
        """
        from poe2_engine.skill_profiles import get_skill_profile

        if active_gem.is_support:
            return []

        skill_prof = get_skill_profile(self, active_gem)
        active_tags = set(active_gem.tags) | skill_prof.effective_element_tags(active_gem)
        active_name_low = active_gem.name.lower()
        active_desc_low = (active_gem.description or "").lower()
        is_attack = "attack" in active_tags
        is_spell = "spell" in active_tags
        is_minion = "minion" in active_tags
        is_totem = "totem" in active_tags
        is_meta_totem = is_totem and "meta" in active_tags
        is_warcry = "warcry" in active_tags or active_gem.gem_type.lower() == "warcry"
        is_slam = "slam" in active_tags
        is_grenade = "grenade" in active_tags
        st_buff = self.skill_type_map.get("Buff")
        st_offering = self.skill_type_map.get("Offering")
        st_creates_minion = self.skill_type_map.get("CreatesMinion")
        st_hit = self.skill_type_map.get("Hit")
        st_dmg = self.skill_type_map.get("Damage")
        st_dot = self.skill_type_map.get("DamageOverTime")
        st_attack = self.skill_type_map.get("Attack")
        damage_types = {x for x in (st_hit, st_dmg, st_dot, st_attack) if x is not None}
        has_direct_dmg_st = bool(active_gem.skill_types & damage_types)
        # A persistent summon can have a non-hitting parent and a damaging child.
        # Keep child types out of the parent (especially for ignoreMinionTypes).
        child = active_gem.minion_skill_types if is_minion and st_creates_minion in active_gem.skill_types else ()
        damaging_child = not damage_types.isdisjoint(child) and st_offering not in active_gem.skill_types
        child_tags = {
            key.lower() for key in ("Attack", "Spell", "Melee", "Strike", "Area", "Projectile", "Slam")
            if damaging_child and self.skill_type_map.get(key) in child
        }
        is_offering_or_buff_only = (
            (
                "buff" in active_tags
                or bool(st_buff and st_buff in active_gem.skill_types)
                or bool(st_offering and st_offering in active_gem.skill_types)
                or bool(active_tags & {"curse", "mark"})
            )
            and "herald" not in active_tags
            and "meta" not in active_tags
            and not is_attack
            and not has_direct_dmg_st
            and not damaging_child
            and not (
                bool(st_creates_minion and st_creates_minion in active_gem.skill_types)
                and not bool(st_offering and st_offering in active_gem.skill_types)
                and "buff" not in active_tags
            )
        )
        # Minion gem tags omit projectile/area/spell even when the minion casts AoE projectile spells
        # (e.g. Skeletal Frost Mage, Storm Mage, Arsonist, Sniper, Djinn).
        is_caster_minion = is_minion and (
            "spell" in child_tags or
            any(k in active_name_low for k in ("mage", "spectre", "wardbound", "navira", "kelari", "ruzhan", "unearth", "cleric"))
            or any(k in active_desc_low for k in ("caster", "spell", "mage", "djinn"))
        )
        is_ranged_minion = is_minion and (
            "projectile" in child_tags or
            is_caster_minion
            or any(k in active_name_low for k in ("arsonist", "sniper", "supporting fire"))
            or any(k in active_desc_low for k in ("ranged", "bomb", "arrow", "projectile", "artillery"))
        )
        is_area_minion = is_minion and (
            "area" in child_tags or
            is_ranged_minion
            or "area" in active_tags
            or "detonator" in active_tags
            or "command" in active_tags
            or any(k in active_name_low for k in ("brute", "reaver", "hound", "protector", "wolf", "spirits"))
        )
        prof = (offense_profile or "").lower()
        is_dot = ("chaos" in active_tags and "duration" in active_tags) or prof in ("chaos_dot", "bleed", "poison", "ignite")

        # Triggered sub-skill supports that hijack PoB2 active skill readouts rather than scaling main skill directly
        skip_substrings = (
            "fiery death",
            "mana flare",
            "decaying hex",
            "impending doom",
            "corrupting cry",
            "empowered sparks",
            "living lightning",
            "elemental discharge",
            "spell echo",
        )
        # Verified PoE2 non-Lineage tier-0 supports without Runic Ward resource costs
        allowed_tier0_non_lineage: frozenset[str] = frozenset()
        # Signature PoE2 0.5 Lineage supports whose grants_active_skill is a core scaling mechanic
        from . import discharge
        from .toads import DOOM_LINKS, SUPPORT as toad_support, carries as carries_toads, doom_open

        discharge_offered = discharge.offered(active_gem)

        allowed_grants_active_lineage = frozenset({
            "paquate's pact",
            "trickster's shard",
            *([toad_support.lower()] if carries_toads(active_gem) else ()),
        })
        doom_links = DOOM_LINKS if doom_open(active_gem) else ()
        # In PoE2 0.5, these Tier-II supports are unconditional DPS multipliers while their Tier-III counterparts
        # are conditional/tradeoff sidegrades (e.g. Rapid Casting III needs multiple different spells; Rapid Attacks III
        # lowers Damage; Elemental Armament III blocks ailments; Crescendo III changes Final Strike; Eternal Flame III needs Crit).
        prefer_tier2_over_tier3 = frozenset({
            "rapid casting ii",
            "rapid attacks ii",
            "elemental armament ii",
            "crescendo ii",
            "eternal flame ii",
        })

        best_by_family: dict[str, tuple[float, GemInfo]] = {}
        for sup in self.support_gems:
            name_low = sup.name.lower()
            # Exclude non-Lineage tier-0 special/internal supports (e.g. Stormchain, Freezefork),
            # while exempting verified PoE2 0.5 supports like Scouring Flame.
            if sup.tier == 0 and not sup.is_lineage and name_low not in allowed_tier0_non_lineage:
                continue
            # Gate Lineage / boss-drop supports strictly on `is_lineage` (not `tier == 0`)
            if sup.is_lineage and (not allow_lineage or max_level < 75):
                continue
            if sup.unlock_level > max_level:
                continue
            is_discharge = discharge_offered and sup.name == discharge.SUPPORT
            if any(bad in name_low for bad in skip_substrings) and not is_discharge:
                continue
            if self.tree_version != "0_5" and name_low in _UNOBTAINABLE_1_0_SUPPORTS:
                continue
            if is_unmodeled_dead_support(sup):
                continue
            if not allow_runic_ward and requires_runic_ward_pool(sup):
                continue

            sup_tags = set(sup.tags)
            # Enforce exact PoB2 grantedEffect support legality (requireSkillTypes / excludeSkillTypes / ignoreMinionTypes)
            if not self.can_support_gem(active_gem, sup):
                continue
            # Exclude 50+ trigger sub-skill supports ('grants_active_skill') that crowd out real DPS multipliers,
            # while allowing verified PoE2 0.5 Lineage supports (Paquate's Pact for Warcries, Trickster's Shard for Spells).
            if "grants_active_skill" in sup_tags and not is_discharge and sup.name not in doom_links and not (
                sup.is_lineage
                and name_low in allowed_grants_active_lineage
                and (name_low != "trickster's shard" or is_spell)
            ):
                continue
            # Never socket Combo-finisher / movement-locked 'conditional' supports (e.g. Garukhan's Resolve,
            # Culmination, Combo Finisher, Vruun's Inevitability, Hit and Run) onto a spammed main skill!
            if "conditional" in sup_tags:
                continue
            if name_low in ("uhtred's exodus", "uhtred's omen", "uhtred's augury", "varashta's blessing"):
                continue
            # Never put area-shrinking or pure-DPS supports onto 0-damage Buff / Offering / Curse / Mark utility skills
            # (e.g. Concentrated Area on Pain Offering, or Minion DPS / Spell DPS supports on Grim Feast)!
            if is_offering_or_buff_only and (
                "concentrated area" in name_low
                or any(
                    bad_u in name_low
                    for bad_u in (
                        "controlled destruction",
                        "considered casting",
                        "brutality",
                        "elemental focus",
                        "elemental army",
                        "crazed minions",
                        "hulking minions",
                        "feeding frenzy",
                        "minion instability",
                        "minion pact",
                        "minion mastery",
                        "muster",
                    )
                )
            ):
                continue
            # Filter obvious incompatibilities
            eligible_tags = active_tags if sup.ignore_minion_types else active_tags | child_tags
            if is_attack and "spell" not in eligible_tags and "spell" in sup_tags and "attack" not in sup_tags:
                continue
            if is_spell and "attack" not in eligible_tags and "attack" in sup_tags and "spell" not in sup_tags:
                continue
            # Note: Minion Pact has `"minion" in sup_tags` + `ignore_minion_types=True` (drains a nearby minion to boost YOUR self-cast hit/DoT).
            # `can_support_gem` blocks Minion Pact on persistent minions; keep it off non-minion archetypes that lack minions to drain.
            if not is_minion and "minion" in sup_tags:
                continue
            if is_minion and sup.ignore_minion_types and not has_direct_dmg_st:
                continue
            if "melee" in sup_tags and "melee" not in eligible_tags:
                continue
            if "strike" in sup_tags and "strike" not in eligible_tags:
                continue
            if "projectile" in sup_tags and "projectile" not in active_tags and not (is_ranged_minion or is_meta_totem):
                continue
            if "area" in sup_tags and "area" not in active_tags and "nova" not in active_tags and not (is_area_minion or is_meta_totem):
                continue
            if "channelling" in sup_tags and "channelling" not in active_tags:
                continue
            if "slam" in sup_tags and "slam" not in eligible_tags:
                continue
            if "grenade" in sup_tags and "grenade" not in active_tags:
                continue
            if "totem" in sup_tags and not is_totem:
                continue
            # Zenith I/II evaluates to 0.0% DPS gain on Totem skills in PoB2 and PoE2 1.0
            if is_totem and name_low in ("zenith i", "zenith ii"):
                continue
            if "warcry" in sup_tags and not is_warcry:
                continue
            if "curse" in sup_tags and "curse" not in active_tags:
                continue
            if "banner" in sup_tags and "banner" not in active_tags:
                continue
            if "ammunition" in sup_tags and "ammunition" not in active_tags:
                continue
            if "shapeshift" in sup_tags and "shapeshift" not in active_tags:
                continue
            if "buff" in sup_tags and "persistent" in sup_tags and "buff" not in active_tags:
                continue
            # Never socket zero-damage meat-shield supports (e.g. Brutus' Brain: "unable to deal or take Damage")
            # or unmodeled flask-charge / cooldown-adding / Glory-locking / Low-Life-only / self-harm traps on main DPS skills
            sup_desc_low = (sup.description or "").lower()
            exclusion = "dnt" if sup_desc_low.startswith("dnt") else next(
                (term for term in _SUPPORT_EXCLUSION_TERMS if term in sup_desc_low), None
            )
            if exclusion == "lose life based on your rage" and price_rage_life:
                # The paid challenger checks the native cost, source and speed.
                exclusion = None
            if exclusion:
                if exclusion_log is not None:
                    exclusion_log[sup.name] = exclusion
                continue
            # Note: Rageforged I/II is natively gated in PoB2 on MultiplierThreshold(Rage >= 10),
            # which infer_earned_config only awards when the build has a real Rage generator (e.g. Eternal Rage).

            # Skip obvious wrong-element damage supports (e.g. Fire Penetration / Chaos Attunement on pure Lightning,
            # or Physical Mastery on pure elemental spells, or Fire/Cold/Lightning Mastery on pure Physical attacks)
            ele_tags = active_tags & {"fire", "cold", "lightning", "chaos"}
            is_pure_phys = (is_attack or is_minion) and not ele_tags
            sup_eles = {e for e in ("fire", "cold", "lightning", "chaos") if e in name_low}
            if sup_eles and ele_tags and not (sup_eles & ele_tags):
                continue
            if "physical" in name_low and ele_tags and "physical" not in active_tags:
                continue
            if (
                "brutality" in name_low
                and ele_tags
                and prof not in ("phys_hit", "bleed")
                and (
                    (is_minion and bool(active_tags & {"fire", "cold", "lightning"}))
                    or not (damaging_child and "physical" in active_tags)
                )
            ):
                continue
            if is_pure_phys and sup_eles and any(k in name_low for k in ("mastery", "penetration", "attunement")):
                continue

            overlap = len(eligible_tags & sup_tags)
            tier_bonus = 1.6 if sup.is_lineage else (1.4 if sup.tier >= 3 else (0.7 if sup.tier == 2 else 0.0))
            score = overlap * 1.8 + tier_bonus
            if name_low in prefer_tier2_over_tier3:
                score += 1.5

            # Verified PoE2 0.5 Lineage support archetype scoring (still strictly gated by allow_lineage above!)
            if sup.is_lineage:
                if name_low == "dialla's desire":
                    score += 3.3
                elif name_low == "tul's stillness" and ("cold" in active_tags or "chaos" in active_tags):
                    score += 3.8
                elif name_low == "xoph's pyre" and ("fire" in active_tags or "chaos" in active_tags or prof == "ignite"):
                    score += 3.8
                elif name_low == "atalui's bloodletting" and ("physical" in active_tags or is_spell or is_totem or is_attack):
                    score += 3.6 if "physical" in active_tags else 3.2
                elif name_low == "rakiata's flow" and (bool(ele_tags & {"fire", "cold", "lightning"}) or prof == "elemental_hit" or is_attack or is_spell):
                    score += 4.3 if (bool(ele_tags & {"fire", "cold", "lightning"}) or prof == "elemental_hit") else 3.5
                elif name_low == "rigwald's ferocity" and is_attack:
                    score += 3.6
                elif name_low == "uruk's smelting" and (is_attack or is_warcry):
                    from .official_credit import allowed as _de_allowed
                    if _de_allowed("uruks_smelting_stacks", "one_per_full_break", actor="Uruk's Smelting", source="data_extractor"):
                        score += 3.6
                elif name_low == "paquate's pact" and is_warcry:
                    score += 4.5
                elif name_low == "uhtred's constellation" and is_warcry:
                    score += 3.3
                elif name_low == "trickster's shard" and is_spell:
                    score += 2.0
                elif name_low == toad_support.lower():
                    score += 99.0  # without it the curse deals no damage
                elif name_low == "sione's temper" and is_spell and "projectile" in active_tags:
                    score += 2.5
                elif name_low == "uul-netol's embrace" and ("physical" in active_tags or is_minion):
                    score += 0.5
                elif name_low in ("esh's radiance", "esh's prowess") and "lightning" in active_tags:
                    score += 3.2
                elif name_low == "vorana's siege" and ("area" in active_tags or is_area_minion or is_totem):
                    score += 2.5
                elif name_low == "kurgal's leash" and is_minion:
                    from .official_credit import allowed as _de_allowed
                    if _de_allowed("kurgals_leash_command_uptime", "", actor="Kurgal's Leash", source="data_extractor"):
                        score += 3.2
                elif name_low in ("breachlord's amalgam", "breachlord's rift") and bool(active_tags & {"cold", "lightning"}):
                    score += 2.5

            # Strong PoE2 0_5 direct DPS / speed / penetration / crit multipliers
            is_crossbow = "ammunition" in active_tags or any("crossbow" in w.lower() for w in (active_gem.weapon_types or ()))
            if is_attack:
                for kw in (
                    "rapid attacks",
                    "heft",
                    "heavy swing",
                    "close combat",
                    "ambush",
                    "supercritical",
                    "pinpoint critical",
                    "attunement",
                    "penetration",
                    "mastery",
                    "concentrated area",
                    "deliberation",
                    "elemental focus",
                    "execute",
                    "rageforged",
                    "armour break",
                    "branching fissures",
                    "heightened charges",
                    "perpetual charge",
                ):
                    if kw in name_low:
                        score += 5.0
                if "impale" in name_low:
                    score += 3.2
                if name_low.startswith("crescendo"):
                    score += 5.0
                if "elemental armament" in name_low and not is_pure_phys:
                    score += 5.0
                if is_pure_phys and any(kw in name_low for kw in ("brutality", "heft", "heavy swing")):
                    score += 5.0
                if is_crossbow and any(kw in name_low for kw in ("nimble reload", "ammo conservation", "fresh clip", "double barrel")):
                    score += 5.5
            if is_warcry and not is_minion:
                for kw in ("brutality", "rageforged", "swift affliction", "physical mastery", "concentrated area", "heft"):
                    if kw in name_low:
                        score += 5.5
            if is_slam:
                for kw in ("aftershock", "heavy swing", "fist of war", "brutality", "heft", "concentrated area", "branching fissures"):
                    if kw in name_low:
                        score += 5.5
            if is_grenade:
                for kw in ("payload", "short fuse", "multishot", "concentrated area", "elemental armament"):
                    if kw in name_low:
                        score += 5.5
            if is_totem:
                for kw in ("urgent totems", "overabundance", "brutality", "concentrated area", "rapid attacks", "rapid casting"):
                    if kw in name_low:
                        score += 6.0
                if is_meta_totem:
                    for kw in ("multishot", "payload", "elemental armament"):
                        if kw in name_low:
                            score += 5.5
            if is_spell:
                for kw in (
                    "rapid casting",
                    "considered casting",
                    "controlled destruction",
                    "concentrated area",
                    "arcane surge",
                    "attunement",
                    "penetration",
                    "mastery",
                    "supercritical",
                    "pinpoint critical",
                    "deliberation",
                    "elemental focus",
                    "rising tempest",
                    "zenith",
                    "spell cascade",
                    "wildshards",
                    "burgeon",
                ):
                    if kw in name_low:
                        score += 5.0
            if "channelling" in active_tags and "burgeon" in name_low:
                score += 5.5
            if is_dot or prof == "chaos_dot":
                for kw in ("swift affliction", "chaos mastery", "chaos attunement", "considered casting", "zenith"):
                    if kw in name_low:
                        score += 6.5
            if prof == "poison" or "poison" in active_tags or "poison" in active_desc_low:
                for kw in ("deadly poison", "escalating poison", "bursting plague", "swift affliction", "poison"):
                    if kw in name_low:
                        score += 6.5
            if prof == "bleed" or "bleed" in active_tags:
                for kw in ("deep cuts", "bleed", "brutality", "heft", "swift affliction", "bloodlust"):
                    if kw in name_low:
                        score += 6.5
            if prof == "ignite" or ("fire" in active_tags and "ignite" in active_desc_low):
                for kw in ("scouring flame", "searing flame", "immolate", "fire attunement", "fire penetration", "eternal flame", "swift affliction", "wildfire"):
                    if kw in name_low:
                        score += 6.0
            if is_offering_or_buff_only:
                for kw in ("prolonged duration", "magnified area", "danse macabre", "cooldown recovery", "inspiration", "heightened curse", "focused curse", "hex bloom"):
                    if kw in name_low:
                        score += 6.5
            elif is_minion:
                for kw in (
                    "minion mastery",
                    "crazed minions",
                    "hulking minions",
                    "feeding",
                    "rapid attacks",
                    "muster",
                    "deathmarch",
                    "meat shield",
                ):
                    if kw in name_low:
                        score += 5.0
                if ele_tags and "elemental army" in name_low:
                    score += 5.0
                if is_pure_phys and "brutality" in name_low:
                    score += 5.0
                if is_area_minion and "concentrated area" in name_low:
                    score += 6.0
                if is_caster_minion:
                    for kw in ("wildshards", "rapid casting", "controlled destruction"):
                        if kw in name_low:
                            score += 5.5
                if is_ranged_minion and "multishot" in name_low:
                    score += 5.5

            # Bonus when element matches active skill
            for elem in ("lightning", "cold", "fire", "chaos"):
                if elem in active_tags and elem in name_low:
                    score += 3.5

            # Deduplicate support families (keep highest score / highest unlocked tier per family)
            fam = re.sub(r"\s+(?:i|ii|iii|iv|v)$", "", name_low).strip()
            prev = best_by_family.get(fam)
            if prev is None or (score, sup.tier) > (prev[0], prev[1].tier):
                best_by_family[fam] = (score, sup)

        scored = list(best_by_family.values())
        scored.sort(key=lambda x: (-x[0], -x[1].tier, x[1].name))
        return [s for _, s in scored[:limit]]


def extract_all_data(cache_dir: Path = CACHE_DIR, worker: PoBWorker | None = None) -> dict[str, Any]:
    """Run PoB2 extraction into data/cache/*.json."""
    own_worker = worker is None
    w = worker or PoBWorker()
    try:
        return w.extract_game_data(cache_dir)
    finally:
        if own_worker:
            w.close()


_GAME_DATA_CACHE: dict[str, tuple[tuple[tuple[int, int] | None, ...], GameData]] = {}
_GAME_DATA_CACHE_FILES = (
    "tree.json",
    "gems.json",
    "uniques.json",
    "bases.json",
    "constants.json",
    "beasts_spectres.json",
)


def _game_data_cache_sig(cache_dir: Path) -> tuple[tuple[int, int] | None, ...]:
    sig: list[tuple[int, int] | None] = []
    for fname in _GAME_DATA_CACHE_FILES:
        p = cache_dir / fname
        try:
            st = p.stat()
            sig.append((st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append(None)
    return tuple(sig)


def load_game_data(cache_dir: Path = CACHE_DIR, auto_extract: bool = True) -> GameData:
    """Load extracted PoB2 JSON caches and build networkx graphs & indexes."""
    cache_dir = Path(cache_dir)
    tree_path = cache_dir / "tree.json"
    gems_path = cache_dir / "gems.json"
    bases_path = cache_dir / "bases.json"
    uniques_path = cache_dir / "uniques.json"
    bs_path = cache_dir / "beasts_spectres.json"

    if not (tree_path.exists() and gems_path.exists() and bases_path.exists() and uniques_path.exists()):
        if not auto_extract:
            raise FileNotFoundError(
                f"Missing extracted PoB2 caches in {cache_dir}. Run `poe2-engine extract` first."
            )
        extract_all_data(cache_dir)
    elif auto_extract and not bs_path.exists():
        extract_all_data(cache_dir)

    global _loaded_catalogue
    _loaded_catalogue = cache_dir
    if not auto_extract:
        cache_key = str(cache_dir.resolve())
        sig = _game_data_cache_sig(cache_dir)
        cached = _GAME_DATA_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig:
            return cached[1]
    tree_raw = json.loads(tree_path.read_text(encoding="utf-8"))
    gems_raw = json.loads(gems_path.read_text(encoding="utf-8"))
    if auto_extract and "skillTypes" not in gems_raw:
        extract_all_data(cache_dir)
        tree_raw = json.loads(tree_path.read_text(encoding="utf-8"))
        gems_raw = json.loads(gems_path.read_text(encoding="utf-8"))
    bases_raw = json.loads(bases_path.read_text(encoding="utf-8"))
    uniques_raw = json.loads(uniques_path.read_text(encoding="utf-8"))

    classes: dict[int, ClassInfo] = {}
    classes_by_name: dict[str, ClassInfo] = {}
    for c in tree_raw["classes"]:
        ascs = [
            AscendancyInfo(
                id=int(a["id"]),
                name=str(a["name"]),
                start_node_id=a.get("startNodeId"),
                replace=a.get("replace"),
            )
            for a in c.get("ascendancies", [])
        ]
        ci = ClassInfo(
            id=int(c["id"]),
            name=str(c["name"]),
            start_node_id=int(c["startNodeId"]),
            base_str=int(c.get("baseStr", 0)),
            base_dex=int(c.get("baseDex", 0)),
            base_int=int(c.get("baseInt", 0)),
            ascendancies=ascs,
        )
        classes[ci.id] = ci
        classes_by_name[ci.name] = ci

    nodes: dict[int, dict[str, Any]] = {}
    main_graph = nx.Graph()
    oracle_unseen_graph = nx.Graph()
    ascendancy_graphs: dict[str, nx.Graph] = {}

    def _is_oracle_unseen_only(nd: dict[str, Any]) -> bool:
        uc = nd.get("unlockConstraint")
        if not isinstance(uc, dict):
            return False
        return (
            str(uc.get("ascendancy") or "").strip() == "Oracle"
            and [int(x) for x in (uc.get("nodes") or [])] == [5571]
        )

    for nid_str, node in tree_raw["nodes"].items():
        nid = int(nid_str)
        nodes[nid] = node
        asc_name = node.get("ascendancyName")
        if asc_name:
            g = ascendancy_graphs.setdefault(asc_name, nx.Graph())
            g.add_node(nid)
        else:
            uc = node.get("unlockConstraint")
            if not uc:
                main_graph.add_node(nid)
                oracle_unseen_graph.add_node(nid)
            elif _is_oracle_unseen_only(node):
                oracle_unseen_graph.add_node(nid)

    for nid, node in nodes.items():
        asc_name = node.get("ascendancyName")
        for lid in node.get("linked", []):
            lid_int = int(lid)
            other = nodes.get(lid_int)
            if not other:
                continue
            other_asc = other.get("ascendancyName")
            if asc_name and other_asc == asc_name:
                ascendancy_graphs[asc_name].add_edge(nid, lid_int)
            elif not asc_name and not other_asc:
                if nid in main_graph and lid_int in main_graph:
                    main_graph.add_edge(nid, lid_int)
                if nid in oracle_unseen_graph and lid_int in oracle_unseen_graph:
                    oracle_unseen_graph.add_edge(nid, lid_int)

    # Support switchable replacement ascendancies (e.g. Abyssal Lich replacing Lich on shared node IDs!)
    for ci in classes.values():
        for asc in ci.ascendancies:
            if asc.name not in ascendancy_graphs and asc.replace and asc.replace in ascendancy_graphs:
                ascendancy_graphs[asc.name] = ascendancy_graphs[asc.replace].copy()
                if asc.start_node_id is None:
                    base_asc = next((a for a in ci.ascendancies if a.name == asc.replace), None)
                    if base_asc is not None:
                        asc.start_node_id = base_asc.start_node_id

    def _to_gem(raw: dict[str, Any]) -> GemInfo:
        tags_list = list(raw.get("tags", []))
        weapon_types = list(raw.get("weaponTypes", []))
        # Older bridge snapshots added Dagger to the Preview trap weapon list.
        if "trap" in tags_list and set(weapon_types) == {"Dagger", "Trap", "TrapTool"}:
            weapon_types.remove("Dagger")
        raw_families = raw.get("gemFamily") or []
        gem_families = tuple(str(f) for f in raw_families if f)
        is_lineage = bool(raw.get("isLineage", False)) or ("lineage" in tags_list)
        raw_extra = raw.get("extraEffects") or []
        extra_effects = tuple(
            (
                frozenset(int(x) for x in (ef.get("skillTypes") or ())),
                frozenset(int(x) for x in (ef.get("minionSkillTypes") or ())),
                bool(ef.get("cannotBeSupported", False)),
            )
            for ef in raw_extra
            if isinstance(ef, dict)
        )
        return GemInfo(
            id=str(raw["id"]),
            game_id=str(raw.get("gameId", raw["id"])),
            name=str(raw["name"]),
            granted_effect_id=str(raw.get("grantedEffectId", "")),
            gem_type=str(raw.get("gemType", "")),
            tier=int(raw.get("tier", 1)),
            req_level=int(raw.get("reqLevel", 1)),
            req_str=int(raw.get("reqStr", 0)),
            req_dex=int(raw.get("reqDex", 0)),
            req_int=int(raw.get("reqInt", 0)),
            natural_max_level=int(raw.get("naturalMaxLevel", 20)),
            tags=tags_list,
            weapon_types=weapon_types,
            cast_time=float(raw.get("castTime", 0.0)),
            is_support=bool(raw.get("isSupport", False)),
            is_spirit=bool(raw.get("isSpirit", False)),
            spirit_cost=int(raw.get("spiritCost", 0)),
            description=str(raw.get("description") or ""),
            has_second_effect=bool(raw.get("hasSecondEffect", False)),
            stat_sets=list(raw.get("statSets") or []),
            max_stages=int(raw.get("maxStages", 0) or 0),
            gem_families=gem_families,
            is_lineage=is_lineage,
            cooldown=float(raw.get("cooldown", 0.0) or 0.0),
            skill_types=frozenset(int(x) for x in (raw.get("skillTypes") or ())),
            add_skill_types=frozenset(int(x) for x in (raw.get("addSkillTypes") or ())),
            minion_skill_types=frozenset(int(x) for x in (raw.get("minionSkillTypes") or ())),
            extra_effects=extra_effects,
            require_skill_types=tuple(int(x) for x in (raw.get("requireSkillTypes") or ())),
            exclude_skill_types=tuple(int(x) for x in (raw.get("excludeSkillTypes") or ())),
            ignore_minion_types=bool(raw.get("ignoreMinionTypes", False)),
            support_gems_only=bool(raw.get("supportGemsOnly", False)),
            from_item=bool(raw.get("fromItem", False)),
            cannot_be_supported=bool(raw.get("cannotBeSupported", False)),
        )

    def _gem_canonical_key(g: GemInfo) -> tuple[int, int, int, int, str]:
        """Rank duplicate gem names so the real player gem beats unique-granted/triggered variants.

        E.g. `SkillGemSpark` (tier=1, non-trigger) always beats `SkillGemUniqueEarthboundTriggeredSpark`
        (tier=0, tag='trigger', 'Unique' in id), regardless of PoB2 Lua table iteration order.
        """
        tags_low = {str(t).lower() for t in g.tags}
        id_low = g.id.lower()
        is_trigger_variant = 1 if ("trigger" in tags_low and "meta" not in tags_low) else 0
        is_unique_variant = 1 if ("unique" in id_low or "corpsewade" in id_low) else 0
        is_tier0 = 1 if g.tier <= 0 else 0
        return (is_trigger_variant, is_unique_variant, is_tier0, len(g.id), g.id)

    def _index_gems_by_name(gems: list[GemInfo]) -> dict[str, GemInfo]:
        out: dict[str, GemInfo] = {}
        for g in gems:
            prev = out.get(g.name)
            if prev is None or _gem_canonical_key(g) < _gem_canonical_key(prev):
                out[g.name] = g
        return out

    tree_ver_str = str(tree_raw.get("treeVersion", "0_5"))
    active_gems = [_to_gem(g) for g in gems_raw["active"]]
    support_gems = [
        sg
        for sg in (_to_gem(g) for g in gems_raw["support"])
        if not (tree_ver_str != "0_5" and sg.name.lower() in _UNOBTAINABLE_1_0_SUPPORTS)
    ]
    spirit_gems = [g for g in active_gems if g.spirit_cost > 0]
    active_gems_by_name = _index_gems_by_name(active_gems)
    support_gems_by_name = _index_gems_by_name(support_gems)
    # Active gems take precedence on name collisions (e.g. Unleash active vs Unleash support)
    gems_by_name = {**support_gems_by_name, **active_gems_by_name}

    bases = bases_raw.get("bases", [])
    bad_base_names = [b.get("name", "") for b in bases if str(b.get("name", "")).startswith("Metadata/")]
    if bad_base_names:
        if auto_extract:
            extract_all_data(cache_dir)
            bases_raw = json.loads(bases_path.read_text(encoding="utf-8"))
            bases = bases_raw.get("bases", [])
            bad_base_names = [b.get("name", "") for b in bases if str(b.get("name", "")).startswith("Metadata/")]
        if bad_base_names:
            raise ValueError(
                f"Extracted bases.json contains {len(bad_base_names)} raw Metadata/ base IDs instead of display names "
                f"(e.g. {bad_base_names[0]!r}). Re-run `poe2-engine extract` with updated lua/engine_bridge.lua."
            )
    bases_by_type: dict[str, list[dict[str, Any]]] = {}
    for b in bases:
        if b.get("hidden"):
            continue
        bases_by_type.setdefault(b.get("type", ""), []).append(b)
    for b in bases:
        btype = b.get("type", "")
        if btype and btype not in bases_by_type:
            bases_by_type.setdefault(btype, []).append(b)

    uniques = uniques_raw.get("uniques", [])
    uniques_by_name = {u["name"]: u for u in uniques if u.get("name")}
    # Preview's generated boot catalogue can still predate the 1.0 rework.
    # Update only that catalogue entry, never items on an imported character.
    # https://poe2db.tw/us/Birth_of_Fury ; level 16 observed on equipped HC boots.
    boots = uniques_by_name.get("Birth of Fury")
    if (boots and "Flamewalker" in active_gems_by_name
            and "Drop Ignited Ground while moving" in boots["raw"]
            and "Flamewalker" not in boots["raw"]):
        boots["raw"] = (
            "Birth of Fury\nStone Greaves\nImplicits: 1\nGrants Skill: Level 16 Flamewalker\n"
            "20% increased Movement Speed\n+(40-60) to Armour\n+(40-60) to maximum Life\n"
            "+(20-30)% to Fire Resistance\n+25% of Armour also applies to Fire Damage\n"
            "Flammability cannot be inflicted on you\n"
        )

    beasts_list: list[CapturedMinionInfo] = []
    spectres_list: list[CapturedMinionInfo] = []
    captured_by_id: dict[str, CapturedMinionInfo] = {}
    spectre_overrides: dict[str, str] = {}
    bs_path = cache_dir / "beasts_spectres.json"
    if auto_extract and bs_path.exists():
        try:
            bs_probe = json.loads(bs_path.read_text(encoding="utf-8"))
            probe_specs = bs_probe.get("spectres") or ()
            if "spectreOverrides" not in bs_probe or len(probe_specs) < 200 or "minSpawnLevel" not in (probe_specs[0] or {}):
                extract_all_data(cache_dir)
        except Exception:
            pass
    if bs_path.exists():
        try:
            bs_raw = json.loads(bs_path.read_text(encoding="utf-8"))
            raw_ov = bs_raw.get("spectreOverrides")
            if isinstance(raw_ov, dict):
                spectre_overrides = {str(k): str(v) for k, v in raw_ov.items() if k and v}
            for kind_key, kind_lbl, target_list in (
                ("beasts", "beast", beasts_list),
                ("spectres", "spectre", spectres_list),
            ):
                for row in bs_raw.get(kind_key, []) or []:
                    mid = str(row.get("id") or "")
                    if not mid:
                        continue
                    raw_atk = float(row.get("attackTime", 0.0) or 0.0)
                    if raw_atk <= 0.05:
                        continue
                    info = CapturedMinionInfo(
                        id=mid,
                        name=str(row.get("name") or mid),
                        kind=kind_lbl,
                        monster_category=str(row.get("monsterCategory") or ""),
                        is_unique_boss=bool(row.get("isUniqueBoss", False)),
                        damage=float(row.get("damage", 1.0) or 1.0),
                        crit_chance=float(row.get("critChance", 5.0) or 5.0),
                        attack_time=raw_atk,
                        life=float(row.get("life", 1.0) or 1.0),
                        companion_reservation=float(row.get("companionReservation", 0.0) or 0.0),
                        spectre_reservation=float(row.get("spectreReservation", 50.0) or 50.0),
                        skill_count=int(row.get("skillCount", 1) or 1),
                        recommended=bool(row.get("recommended", False)),
                        min_spawn_act=int(row.get("minSpawnAct", 0) or 0),
                        min_spawn_level=int(row.get("minSpawnLevel", 0) or 0),
                        min_spawn_zone=str(row.get("minSpawnZone") or ""),
                    )
                    if kind_lbl == "beast" and not info.recommended and is_high_tier_combat_beast(info):
                        info.recommended = True
                    target_list.append(info)
                    captured_by_id.setdefault(mid, info)
        except Exception:
            pass

    quest_reward_ids: set[int] = {
        int(x) for x in (tree_raw.get("questRewardNodeIds") or ()) if str(x).isdigit()
    }
    # Fallback PoE2 1.0 detached Campaign Quest Reward node IDs for caches extracted before questRewardNodeIds existed
    if str(tree_raw.get("treeVersion", "")) == "1_0":
        quest_reward_ids.update((
            7753, 7855, 9654, 14354, 17386, 22820, 30762, 34570, 44745,
            46213, 48343, 49123, 49308, 52660, 55625, 57906, 61559, 61963, 64768,
        ))
    for nid_q, nd_q in nodes.items():
        if nd_q.get("isQuestReward") or (
            nd_q.get("isFreeAllocate") and not nd_q.get("ascendancyName") and not (nd_q.get("linked") or ())
        ):
            quest_reward_ids.add(nid_q)

    gd = GameData(
        tree_version=str(tree_raw.get("treeVersion", "0_5")),
        classes=classes,
        classes_by_name=classes_by_name,
        nodes=nodes,
        main_graph=main_graph,
        ascendancy_graphs=ascendancy_graphs,
        active_gems=active_gems,
        support_gems=support_gems,
        spirit_gems=spirit_gems,
        gems_by_name=gems_by_name,
        bases=bases,
        bases_by_type=bases_by_type,
        uniques=uniques,
        uniques_by_name=uniques_by_name,
        active_gems_by_name=active_gems_by_name,
        support_gems_by_name=support_gems_by_name,
        constants=load_game_constants(cache_dir),
        beasts=beasts_list,
        spectres=spectres_list,
        captured_minions_by_id=captured_by_id,
        spectre_overrides=spectre_overrides,
        oracle_unseen_graph=oracle_unseen_graph,
        quest_reward_node_ids=frozenset(quest_reward_ids),
        skill_type_map={str(k): int(v) for k, v in (gems_raw.get("skillTypes") or {}).items()},
    )
    if not auto_extract:
        _GAME_DATA_CACHE[str(cache_dir.resolve())] = (_game_data_cache_sig(cache_dir), gd)
    return gd
