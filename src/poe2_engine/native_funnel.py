"""Stage 2 Zero-Lua 3-Tier Rust/GPU Funnel (`poe2_patch_data.bin` -> Tier A -> Tier B -> Archive-Gated Tier C).

Architecture:
  - **Tier A (`~5-40 ms`, 0 LuaJIT calls):** Evaluates coupled `(Tree + Keystones + Supports +
    Uniques + Rare Affixes + Runes + Anoints + Defense Profiles)` candidates using `poe2_patch_data.bin`
    + `poe2_calcs` (CPU AVX-512/AVX2) and optional RTX 5070 Ti `poe2_gpu` megabatch screening
    when `backend == "gpu-megabatch"` (gracefully falling back to CPU `rust-native` if no GPU).
    When `needs_oracle == True` for an exotic main skill, freezes `frozen_exotic_dps` so Rust/GPU
    still optimizes passive tree, keystones, defenses, rare affixes, runes, and survival cleanly!
  - **Tier B (`~1-20 ms`, 0 LuaJIT calls):** Re-ranks Top-`16..32` Tier-A survivors through full
    bit-exact `poe2_sim` Kernel D MT19937 Pinnacle Ladder + T15 Map simulation with registry-driven
    `VerifiedRulesConfig` (`native_accel.build_verified_rules_config()` — zero hardcoded rules!).
  - **Same-Scale Incumbent Gating (`FunnelIncumbentCache`):** Evaluates each archive incumbent on
    the **exact same Tier-B Rust evaluator** (`~0.5 ms` miss, `0 ms` hit) and gates Tier-C live
    LuaJIT PoB2 certification on `winner_tier_b >= incumbent_tier_b - gate_margin` (default `2.0`),
    ALWAYS certifying brand-new archetypes (no incumbent yet), HC-stress upgrades, forced single-build
    runs, and periodic calibration probes.
  - **Tier C (Archive-Gated Live PoB2 Certification):** Materializes the #1 Tier-B winner into a
    budget-legal, tree-legal, socket-legal PoB2 spec and certifies ONCE via live LuaJIT PoB2
    `verify_build_spec(..., inspect_roundtrip_xml=True)` (`0.00%` XML drift).

100% safe to import on Pyodide / WASM and under `POE2_USE_RUST_ACCEL=0`.
"""

from __future__ import annotations

import atexit
import copy
import hashlib
import json
import math
import random
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import native_accel as na
from .config import BUDGET_TIERS, CACHE_DIR, HONEST_BOSS_CONFIG
from .scoring import normalize_playstyle

_IS_PYODIDE = sys.platform == "emscripten"

_PATCH_DATA_LOCK = threading.Lock()
_PATCH_DATA_CACHE: dict[str, Any] = {}

_GPU_SESS_LOCK = threading.Lock()
_GPU_SESS_SINGLETON: Any | None = None
_GPU_SESS_FAILED: bool = False

_INCUMBENT_CACHE_SINGLETON: "FunnelIncumbentCache | None" = None
_INCUMBENT_CACHE_LOCK = threading.Lock()

DEFAULT_GATE_MARGIN: float = 2.0
DEFAULT_TOP_K_TIER_B: int = 16
DEFAULT_TIER_B_BOSS_RUNS: int = 16
DEFAULT_TIER_B_MAP_RUNS: int = 24
DEFAULT_TIER_B_SEED: int = 2026
DEFAULT_EXOTIC_FALLBACK_DPS: float = 250_000.0

_ANOINT_LINE_RE = re.compile(r"(?im)^\s*(?:\{[^}]*\})*\s*Allocates\s+([^\r\n]+?)\s*$")
_SLOT_NAME_TO_CODE = {
    "weapon 1": 1,
    "weapon 2": 2,
    "helmet": 3,
    "body armour": 4,
    "gloves": 5,
    "boots": 6,
    "amulet": 7,
    "ring 1": 8,
    "ring 2": 9,
    "ring 3": 10,
    "belt": 11,
    "jewel": 12,
}
_ARMOUR_RUNE_SLOTS = ("Body Armour", "Helmet", "Gloves", "Boots")
_RARE_UPGRADE_SLOTS = ("Body Armour", "Helmet", "Gloves", "Boots", "Ring 1", "Ring 2", "Amulet", "Belt")


# =========================================================================
# Availability & Process-Wide Shared Native Resources
# =========================================================================


def resolve_patch_data_path(path: Path | str | None = None) -> Path | None:
    """Locate `poe2_patch_data.bin`, returning `None` if absent."""
    candidates: list[Path] = []
    if path is not None:
        candidates.append(Path(path))
    candidates.append(CACHE_DIR / "poe2_patch_data.bin")
    try:
        from . import patch_data as pdm

        candidates.append(pdm.DEFAULT_PATCH_DATA_PATH)
    except Exception:
        pass
    seen: set[str] = set()
    for p in candidates:
        try:
            rp = p.resolve()
        except Exception:
            rp = p
        key = str(rp)
        if key in seen:
            continue
        seen.add(key)
        if rp.is_file():
            return rp
    return None


def is_funnel_available(patch_data_path: Path | str | None = None) -> bool:
    """Return True iff the zero-Lua Rust/GPU 3-Tier Funnel is available and enabled.

    Respects `POE2_USE_RUST_ACCEL=0` and is always `False` on Pyodide / WASM.
    """
    if _IS_PYODIDE:
        return False
    if not na.is_available() or not na.is_funnel_available():
        return False
    try:
        from . import patch_data as pdm

        if not pdm.is_native_available():
            return False
    except Exception:
        return False
    return resolve_patch_data_path(patch_data_path) is not None


def get_shared_patch_data(path: Path | str | None = None) -> Any | None:
    """Load `poe2_patch_data.bin` ONCE per process into Rust memory (~8 ms once, 0 ms thereafter)."""
    if not is_funnel_available(path):
        return None
    resolved = resolve_patch_data_path(path)
    if resolved is None:
        return None
    key = str(resolved)
    hit = _PATCH_DATA_CACHE.get(key)
    if hit is not None:
        return hit
    with _PATCH_DATA_LOCK:
        hit = _PATCH_DATA_CACHE.get(key)
        if hit is not None:
            return hit
        from . import patch_data as pdm

        pd = pdm.load_patch_data(resolved, auto_dump=False)
        _PATCH_DATA_CACHE[key] = pd
        return pd


def get_shared_gpu_session() -> Any | None:
    """Return a lazily-initialized process-wide `GpuMegabatchSession`, or `None` if no GPU."""
    global _GPU_SESS_SINGLETON, _GPU_SESS_FAILED
    if _IS_PYODIDE or not na.is_available() or _GPU_SESS_FAILED:
        return None
    if _GPU_SESS_SINGLETON is not None:
        return _GPU_SESS_SINGLETON
    with _GPU_SESS_LOCK:
        if _GPU_SESS_SINGLETON is not None:
            return _GPU_SESS_SINGLETON
        if _GPU_SESS_FAILED:
            return None
        try:
            from . import gpu_megabatch as gm

            if not gm.is_available():
                _GPU_SESS_FAILED = True
                return None
            sess = gm.GpuMegabatchSession()
            _GPU_SESS_SINGLETON = sess
            return sess
        except Exception:
            _GPU_SESS_FAILED = True
            return None


def _cleanup_shared_native() -> None:
    global _GPU_SESS_SINGLETON
    if _GPU_SESS_SINGLETON is not None:
        try:
            _GPU_SESS_SINGLETON.close()
        except Exception:
            pass
        _GPU_SESS_SINGLETON = None
    for pd in list(_PATCH_DATA_CACHE.values()):
        try:
            pd.close()
        except Exception:
            pass
    _PATCH_DATA_CACHE.clear()


atexit.register(_cleanup_shared_native)


def resolve_funnel_backend(requested: str | None) -> tuple[str, bool]:
    """Return `(effective_backend, use_gpu)` for funnel calls (`gpu-megabatch` falls back cleanly to CPU)."""
    req = str(requested or "rust-native").strip().lower()
    if req == "gpu-megabatch":
        sess = get_shared_gpu_session()
        if sess is not None:
            return "gpu-megabatch", True
        return "rust-native", False
    return "rust-native", False


# =========================================================================
# Registry-Driven Verified Skill Metadata
# =========================================================================


def build_verified_skill_meta(
    spec: Mapping[str, Any],
    game_data: Any,
    gem: Any,
    *,
    baseline_stats: Any | None = None,
    gear: Any | None = None,
) -> Any:
    """Populate `CVerifiedSkillMeta` cleanly from build skills, uniques, and optional live stats.

    Works alongside `native_accel.build_verified_rules_config()` so Rust NEVER hardcodes any
    verified rule ON and checks every prerequisite bitflag identically to Python.
    """
    if not na._HAS_CTYPES:
        return None

    mname = str(getattr(gem, "name", "") or "").strip()
    mlow = mname.lower()
    tags_low = {str(t).lower() for t in (getattr(gem, "tags", None) or ())}

    skills_list = list(spec.get("skills") or ())
    main_idx = max(0, int(spec.get("mainSocketGroup") or 1) - 1)
    main_grp = skills_list[main_idx] if main_idx < len(skills_list) else {}
    main_gems = list(main_grp.get("gems") or ())
    sup_names_low = {
        str(g.get("name") or "").strip().lower()
        for g in main_gems[1:]
        if g.get("enabled", True) is not False and g.get("name")
    }
    all_heads_low = {
        str((grp.get("gems") or [{}])[0].get("name") or "").strip().lower()
        for grp in skills_list
        if grp.get("enabled", True) is not False and grp.get("gems")
    }
    item_raws_low = " ".join(
        str(it.get("raw") or "").lower() for it in (spec.get("items") or ())
    )

    archetype = na.ARCHETYPE_GENERIC
    prereq_flags = 0
    ignite_dps = float(getattr(baseline_stats, "ignite_dps", 0.0) or 0.0) if baseline_stats is not None else 0.0
    total_dot_dps = float(getattr(baseline_stats, "total_dot_dps", 0.0) or 0.0) if baseline_stats is not None else 0.0
    skill_duration_s = float(getattr(baseline_stats, "skill_duration", 0.0) or 0.0) if baseline_stats is not None else 0.0
    proj_speed_mod = float(getattr(baseline_stats, "projectile_speed_mod", 1.0) or 1.0) if baseline_stats is not None else 1.0
    proj_count = float(getattr(baseline_stats, "projectile_count", 1.0) or 1.0) if baseline_stats is not None else 1.0
    trigger_rate = 0.0
    trigger_avg_dmg = 0.0
    trigger_mana_cost = 0.0
    trigger_cooldown_s = 0.0
    driver_action_rate = 0.0
    driver_cooldown_s = 0.0
    driver_mana_cost = 0.0
    aux_a = aux_b = aux_c = aux_d = aux_e = aux_f = aux_g = 0.0

    # 1. Spark repeat hits
    if mlow == "spark":
        archetype = na.ARCHETYPE_SPARK
        if skill_duration_s <= 0.0:
            skill_duration_s = 2.0
        if proj_count <= 1.0:
            proj_count = 9.0  # PoE2 1.0.1 L20 Spark base_number_of_projectiles = 9
        sf_b = (getattr(baseline_stats, "skill_flags", None) or {}) if baseline_stats is not None else {}
        lead_ss_idx = int((main_gems[0].get("statSet") or 1)) if main_gems else 1
        if (
            lead_ss_idx == 2
            or sf_b.get("totem")
            or sf_b.get("triggered")
            or float(getattr(baseline_stats, "skill_trigger_rate", 0.0) or 0.0) > 0.0
        ):
            prereq_flags |= na.PREREQ_SPARK_INELIGIBLE
        if baseline_stats is not None:
            own_eff = float(getattr(baseline_stats, "combined_dps", 0.0) or getattr(baseline_stats, "total_dps", 0.0) or 0.0)
            if own_eff > 0.0:
                aux_a = own_eff
    # 2. Doedre's Undoing toads + Imminent Doom
    elif "curse" in tags_low and "doedre's undoing" in sup_names_low:
        archetype = na.ARCHETYPE_DOEDRE_TOADS
        prereq_flags |= na.PREREQ_DOEDRE_UNDOING
        if "imminent doom" in sup_names_low:
            prereq_flags |= na.PREREQ_IMMINENT_DOOM
        if "spell cascade" in sup_names_low:
            prereq_flags |= na.PREREQ_SPELL_CASCADE
        # Scan ALL enabled gems in non-main groups (catches curses inside Blasphemy / Hand of Chayula!).
        other_curses = 0
        for gi, grp in enumerate(skills_list):
            if gi == main_idx or grp.get("enabled", True) is False:
                continue
            for ge in (grp.get("gems") or ()):
                if ge.get("enabled", True) is False:
                    continue
                gobj = game_data.gems_by_name.get(str(ge.get("name") or ""))
                if gobj is not None and not gobj.is_support and "curse" in {str(t).lower() for t in (gobj.tags or ())}:
                    other_curses += 1
                    break
        if other_curses == 0:
            prereq_flags |= na.PREREQ_NO_OTHER_CURSES
        aux_a = 2.0 if (prereq_flags & na.PREREQ_SPELL_CASCADE) else 1.0
        aux_b = float(getattr(baseline_stats, "speed", 2.0) or 2.0) if baseline_stats is not None else 2.0
        aux_c = 0.0 if "windscream" in item_raws_low else 1.5
        # Overabundance raises curse area limit above 2, preventing old-area replacement Doom Blasts.
        has_overabundance = any("overabundance" in s for s in sup_names_low)
        aux_e = 3.0 if has_overabundance else 2.0
        aux_f = float(getattr(baseline_stats, "mana_cost", 40.0) or 40.0) if baseline_stats is not None else 40.0
    # 3. Herald of Chayula Decay — strictly Ethereal Knives vs other attacks
    elif mlow == "ethereal knives":
        archetype = na.ARCHETYPE_ETHEREAL_KNIVES
        if "herald of chayula" in all_heads_low:
            prereq_flags |= na.PREREQ_HERALD_OF_CHAYULA
        if proj_count <= 1.0:
            proj_count = 8.0
    elif (
        sum(1 for it in (spec.get("items") or ()) if "greentusk" in str(it.get("raw") or "").lower()) >= 2
        and "engage" in all_heads_low
        and not bool(spec.get("oneButton", False))
        and not bool(baseline_stats is not None and getattr(baseline_stats, "resonance_keystone", False))
    ):
        from .charge_cycle import may_spend_frenzy, needs_frenzy, takes_one_charge
        from .rotation_optimizer import WEAPON_OR_SKILL_SWAP_SECONDS

        is_single = takes_one_charge(gem)
        if is_single or needs_frenzy(game_data, gem) or may_spend_frenzy(game_data, gem):
            archetype = na.ARCHETYPE_GREENTUSK_SPENDER
            prereq_flags |= na.PREREQ_GREENTUSK_PARRY_SOURCE
            if is_single:
                prereq_flags |= na.PREREQ_GREENTUSK_SINGLE_CHARGE
            aux_a = 1.0
            aux_b = 3.0 if is_single else 1.0
            aux_c = 2.0
            aux_d = 95.0
            aux_e = float(WEAPON_OR_SKILL_SWAP_SECONDS)
            aux_f = 15.0
            aux_g = 1.0
    elif "attack" in tags_low:
        # Non-EK attacks MUST NEVER receive Herald of Chayula Decay volley credit!
        archetype = na.ARCHETYPE_OTHER_ATTACK
        if "herald of chayula" in all_heads_low:
            prereq_flags |= na.PREREQ_HERALD_OF_CHAYULA

    if "duration" in tags_low and total_dot_dps > 0.0:
        prereq_flags |= na.PREREQ_PERIODIC_DOT_MAIN

    return na.CVerifiedSkillMeta(
        archetype=archetype,
        prereq_flags=prereq_flags,
        ignite_dps=ignite_dps,
        total_dot_dps=total_dot_dps,
        skill_duration_s=skill_duration_s,
        proj_speed_mod=proj_speed_mod,
        proj_count=proj_count,
        trigger_rate=trigger_rate,
        trigger_avg_dmg=trigger_avg_dmg,
        trigger_mana_cost=trigger_mana_cost,
        trigger_cooldown_s=trigger_cooldown_s,
        driver_action_rate=driver_action_rate,
        driver_cooldown_s=driver_cooldown_s,
        driver_mana_cost=driver_mana_cost,
        aux_a=aux_a,
        aux_b=aux_b,
        aux_c=aux_c,
        aux_d=aux_d,
        aux_e=aux_e,
        aux_f=aux_f,
        aux_g=aux_g,
    )


# =========================================================================
# Same-Scale Tier-B Incumbent Cache (NEVER mixes Tier-B & Official 0..100!)
# =========================================================================


def incumbent_fingerprint(entry_or_spec: Mapping[str, Any]) -> str:
    """Fast deterministic SHA-256 fingerprint for an archive incumbent entry or PoB spec dict."""
    if not isinstance(entry_or_spec, Mapping):
        return "empty"
    if "priced_spec" in entry_or_spec and isinstance(entry_or_spec["priced_spec"], Mapping):
        src = entry_or_spec["priced_spec"]
        payload = {
            "nodes": sorted(int(n) for n in (src.get("nodes") or ())),
            "attrs": sorted((str(k), int(v)) for k, v in (src.get("attributeChoices") or {}).items()),
            "skills": src.get("skills") or (),
            "items": [(it.get("slot"), it.get("raw")) for it in (src.get("items") or ()) if isinstance(it, Mapping)],
            "level": src.get("level"),
            "classId": src.get("classId"),
            "ascId": src.get("ascendancyId"),
        }
    elif "items" in entry_or_spec and "skills" in entry_or_spec:
        payload = {
            "nodes": sorted(int(n) for n in (entry_or_spec.get("nodes") or ())),
            "attrs": sorted((str(k), int(v)) for k, v in (entry_or_spec.get("attributeChoices") or {}).items()),
            "skills": entry_or_spec.get("skills") or (),
            "items": [
                (it.get("slot"), it.get("raw"))
                for it in (entry_or_spec.get("items") or ())
                if isinstance(it, Mapping)
            ],
            "level": entry_or_spec.get("level"),
            "classId": entry_or_spec.get("classId"),
            "ascId": entry_or_spec.get("ascendancyId"),
        }
    else:
        payload = {
            "arch": entry_or_spec.get("archetype_key"),
            "lvl": entry_or_spec.get("character_level"),
            "main_nodes": sorted(int(n) for n in (entry_or_spec.get("main_nodes") or ())),
            "asc_nodes": sorted(int(n) for n in (entry_or_spec.get("ascendancy_nodes") or ())),
            "attrs": sorted((str(k), int(v)) for k, v in (entry_or_spec.get("attribute_choices") or {}).items()),
            "supports": list(entry_or_spec.get("supports") or ()),
            "spirits": list(entry_or_spec.get("spirit_gems") or ()),
            "uniques": sorted(
                (str(u.get("slot") or ""), str(u.get("name") or ""))
                for u in (entry_or_spec.get("equipped_uniques") or ())
                if isinstance(u, Mapping)
            ),
            "rares": sorted(
                (str(k), str(v))
                for k, v in (entry_or_spec.get("custom_rare_items") or {}).items()
            ),
            "anoint": entry_or_spec.get("anoint_notable"),
            "def": entry_or_spec.get("defense_profile"),
            "off": entry_or_spec.get("offense_profile"),
            "wf": entry_or_spec.get("weapon_family"),
            "mc": entry_or_spec.get("main_count"),
        }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def calc_to_funnel_eval_stats(
    calc: Any,
    *,
    verified_meta: Any | None = None,
    frozen_exotic_dps: float = 0.0,
) -> Any:
    """Convert `PatchBuildCalc` into `CEvalStatsFunnel`, applying exotic freeze if `needs_oracle`."""
    dps = float(getattr(calc, "effective_dps", 0.0) or 0.0)
    speed = float(getattr(calc, "speed", 1.0) or 1.0)
    needs_oracle = bool(getattr(calc, "needs_oracle", False))
    if needs_oracle:
        if frozen_exotic_dps > 0.0 and math.isfinite(frozen_exotic_dps):
            dps = float(frozen_exotic_dps)
        elif dps <= 0.0:
            dps = DEFAULT_EXOTIC_FALLBACK_DPS
        if speed <= 0.0:
            speed = 2.0

    st = na.CEvalStatsFunnel(
        dps=dps,
        ehp=float(getattr(calc, "total_ehp", 0.0) or 0.0),
        life=float(getattr(calc, "life", 1.0) or 1.0),
        mana=float(getattr(calc, "mana", 0.0) or 0.0),
        es=float(getattr(calc, "energy_shield", 0.0) or 0.0),
        armour=float(getattr(calc, "armour", 0.0) or 0.0),
        evasion=float(getattr(calc, "evasion", 0.0) or 0.0),
        phys_max_hit=float(getattr(calc, "phys_max_hit", 0.0) or 0.0),
        ele_max_hit=float(getattr(calc, "min_ele_max_hit", 0.0) or 0.0),
        chaos_max_hit=float(getattr(calc, "chaos_max_hit", 0.0) or 0.0),
        resists=(na.c_double * 5)(
            0.0,
            float(getattr(calc, "lightning_res", 0.0) or 0.0),
            float(getattr(calc, "cold_res", 0.0) or 0.0),
            float(getattr(calc, "fire_res", 0.0) or 0.0),
            float(getattr(calc, "chaos_res", 0.0) or 0.0),
        ),
        block_chance=float(getattr(calc, "block_chance", 0.0) or 0.0),
        deflect_chance=float(getattr(calc, "deflect_chance", 0.0) or 0.0),
        evade_chance=float(getattr(calc, "evade_chance", 0.0) or 0.0),
        spirit=float(getattr(calc, "spirit", 0.0) or 0.0),
        spirit_unreserved=float(getattr(calc, "spirit_unreserved", 0.0) or 0.0),
        mana_regen=float(getattr(calc, "mana_regen", 0.0) or 0.0),
        mana_cost=float(getattr(calc, "mana_cost", 0.0) or 0.0),
        speed=speed,
        crit_chance=float(getattr(calc, "crit_chance", 0.0) or 0.0),
        crit_mult=float(getattr(calc, "crit_multiplier", 1.0) or 1.0),
        hit_chance=float(getattr(calc, "hit_chance", 100.0) or 100.0),
        guard_reasons=int(getattr(calc, "oracle_reasons", 0) or 0),
        needs_oracle=1 if needs_oracle else 0,
    )
    if verified_meta is not None:
        st.verified_meta = verified_meta
    return st


class FunnelIncumbentCache:
    """Thread-safe same-scale Tier-B score cache for archive incumbents (`~0.5 ms` miss, `0 ms` hit).

    Ensures Tier-C certification gating NEVER compares raw Rust Tier-B fitness against official
    `0..100` archive fitness: every incumbent is scored through the exact same `poe2_sim` Tier-B
    evaluator with identical `playstyle`, `boss_runs`, `map_runs`, `seed`, and `VerifiedRulesConfig`.
    """

    def __init__(self, max_entries: int = 8192) -> None:
        self._max_entries = max(64, int(max_entries))
        self._lock = threading.Lock()
        self._store: dict[tuple[Any, ...], dict[str, Any]] = {}
        self.hits: int = 0
        self.misses: int = 0

    def _make_key(
        self,
        archetype_key: str,
        playstyle: str,
        budget_tier: str,
        fingerprint: str,
        *,
        boss_runs: int,
        map_runs: int,
        seed: int,
        rules_mask: int,
    ) -> tuple[Any, ...]:
        return (
            str(archetype_key),
            normalize_playstyle(playstyle),
            str(budget_tier),
            str(fingerprint),
            int(boss_runs),
            int(map_runs),
            int(seed),
            int(rules_mask),
        )

    def get_cached(
        self,
        archetype_key: str,
        playstyle: str,
        budget_tier: str,
        fingerprint: str,
        *,
        boss_runs: int = DEFAULT_TIER_B_BOSS_RUNS,
        map_runs: int = DEFAULT_TIER_B_MAP_RUNS,
        seed: int = DEFAULT_TIER_B_SEED,
        rules_mask: int = 0,
    ) -> dict[str, Any] | None:
        key = self._make_key(
            archetype_key, playstyle, budget_tier, fingerprint,
            boss_runs=boss_runs, map_runs=map_runs, seed=seed, rules_mask=rules_mask,
        )
        with self._lock:
            hit = self._store.get(key)
            if hit is not None:
                self.hits += 1
                return dict(hit)
        return None

    def put_cached(
        self,
        archetype_key: str,
        playstyle: str,
        budget_tier: str,
        fingerprint: str,
        tier_b_result: Mapping[str, Any],
        *,
        boss_runs: int = DEFAULT_TIER_B_BOSS_RUNS,
        map_runs: int = DEFAULT_TIER_B_MAP_RUNS,
        seed: int = DEFAULT_TIER_B_SEED,
        rules_mask: int = 0,
    ) -> None:
        key = self._make_key(
            archetype_key, playstyle, budget_tier, fingerprint,
            boss_runs=boss_runs, map_runs=map_runs, seed=seed, rules_mask=rules_mask,
        )
        with self._lock:
            if len(self._store) >= self._max_entries and key not in self._store:
                oldest = next(iter(self._store))
                self._store.pop(oldest, None)
            self._store[key] = dict(tier_b_result)

    def score_incumbent_tier_b(
        self,
        patch_data: Any,
        incumbent_spec: Mapping[str, Any],
        *,
        archetype_key: str,
        playstyle: str,
        budget_tier: str,
        fingerprint: str | None = None,
        verified_rules: Any | None = None,
        verified_meta: Any | None = None,
        frozen_exotic_dps: float = 0.0,
        boss_runs: int = DEFAULT_TIER_B_BOSS_RUNS,
        map_runs: int = DEFAULT_TIER_B_MAP_RUNS,
        seed: int = DEFAULT_TIER_B_SEED,
    ) -> dict[str, Any]:
        """Evaluate (or fetch cached) same-scale Tier-B score for one archive incumbent."""
        from . import patch_data as pdm

        rules = verified_rules if verified_rules is not None else na.build_verified_rules_config()
        rmask = int(getattr(rules, "enabled_mask", 0))
        fp = fingerprint or incumbent_fingerprint(incumbent_spec)
        hit = self.get_cached(
            archetype_key, playstyle, budget_tier, fp,
            boss_runs=boss_runs, map_runs=map_runs, seed=seed, rules_mask=rmask,
        )
        if hit is not None:
            return hit

        calcs, _ = pdm.assemble_and_eval_batch(patch_data, [incumbent_spec], n_threads=1)
        if not calcs or not calcs[0].ok:
            res = {"tier_b_fitness": -1e9, "needs_oracle": True, "effective_dps": 0.0, "ok": False}
        else:
            st = calc_to_funnel_eval_stats(
                calcs[0], verified_meta=verified_meta, frozen_exotic_dps=frozen_exotic_dps
            )
            tb = na.eval_tier_b_batch(
                [st],
                verified_rules=rules,
                playstyle=normalize_playstyle(playstyle),
                boss_runs=boss_runs,
                map_runs=map_runs,
                seed=seed,
                n_threads=1,
            )
            res = dict(tb[0]) if tb else {"tier_b_fitness": -1e9, "ok": False}
            res["ok"] = True

        with self._lock:
            self.misses += 1
        self.put_cached(
            archetype_key, playstyle, budget_tier, fp, res,
            boss_runs=boss_runs, map_runs=map_runs, seed=seed, rules_mask=rmask,
        )
        return res

    def score_incumbents_batch(
        self,
        patch_data: Any,
        items: Sequence[Mapping[str, Any]],
        *,
        playstyle: str,
        verified_rules: Any | None = None,
        boss_runs: int = DEFAULT_TIER_B_BOSS_RUNS,
        map_runs: int = DEFAULT_TIER_B_MAP_RUNS,
        seed: int = DEFAULT_TIER_B_SEED,
        n_threads: int = 0,
    ) -> list[dict[str, Any]]:
        """Batch-score a list of incumbent descriptors (`spec`, `archetype_key`, `budget_tier`, `fingerprint`, `verified_meta`, `frozen_exotic_dps`)."""
        from . import patch_data as pdm

        rules = verified_rules if verified_rules is not None else na.build_verified_rules_config()
        rmask = int(getattr(rules, "enabled_mask", 0))
        ps_norm = normalize_playstyle(playstyle)
        out: list[dict[str, Any] | None] = [None] * len(items)
        miss_indices: list[int] = []
        miss_specs: list[Any] = []
        miss_fps: list[str] = []

        for i, it in enumerate(items):
            fp = str(it.get("fingerprint") or incumbent_fingerprint(it["spec"]))
            hit = self.get_cached(
                str(it["archetype_key"]),
                ps_norm,
                str(it["budget_tier"]),
                fp,
                boss_runs=boss_runs,
                map_runs=map_runs,
                seed=seed,
                rules_mask=rmask,
            )
            if hit is not None:
                out[i] = hit
            else:
                miss_indices.append(i)
                miss_specs.append(it["spec"])
                miss_fps.append(fp)

        if miss_indices:
            calcs, _ = pdm.assemble_and_eval_batch(patch_data, miss_specs, n_threads=n_threads)
            stats_batch: list[Any] = []
            valid_pos: list[int] = []
            for j, idx in enumerate(miss_indices):
                c = calcs[j] if j < len(calcs) else None
                if c is None or not c.ok:
                    res = {"tier_b_fitness": -1e9, "needs_oracle": True, "effective_dps": 0.0, "ok": False}
                    out[idx] = res
                    self.put_cached(
                        str(items[idx]["archetype_key"]), ps_norm, str(items[idx]["budget_tier"]), miss_fps[j], res,
                        boss_runs=boss_runs, map_runs=map_runs, seed=seed, rules_mask=rmask,
                    )
                else:
                    st = calc_to_funnel_eval_stats(
                        c,
                        verified_meta=items[idx].get("verified_meta"),
                        frozen_exotic_dps=float(items[idx].get("frozen_exotic_dps") or 0.0),
                    )
                    stats_batch.append(st)
                    valid_pos.append(j)
            if stats_batch:
                tb_list = na.eval_tier_b_batch(
                    stats_batch,
                    verified_rules=rules,
                    playstyle=ps_norm,
                    boss_runs=boss_runs,
                    map_runs=map_runs,
                    seed=seed,
                    n_threads=n_threads,
                )
                for k, j in enumerate(valid_pos):
                    idx = miss_indices[j]
                    res = dict(tb_list[k])
                    res["ok"] = True
                    out[idx] = res
                    self.put_cached(
                        str(items[idx]["archetype_key"]), ps_norm, str(items[idx]["budget_tier"]), miss_fps[j], res,
                        boss_runs=boss_runs, map_runs=map_runs, seed=seed, rules_mask=rmask,
                    )
            with self._lock:
                self.misses += len(miss_indices)

        return [r if r is not None else {"tier_b_fitness": -1e9, "ok": False} for r in out]

    @staticmethod
    def should_certify(
        candidate_tier_b: float,
        incumbent_tier_b: float | None,
        *,
        gate_margin: float = DEFAULT_GATE_MARGIN,
        force_certify: bool = False,
        is_calibration_probe: bool = False,
        hc_needs_pass: bool = False,
    ) -> tuple[bool, str]:
        """Same-scale Tier-B archive gate decision for Tier-C LuaJIT certification."""
        if force_certify:
            return True, "force_certify"
        if incumbent_tier_b is None:
            return True, "no_incumbent"
        if hc_needs_pass:
            return True, "hc_needs_pass"
        if is_calibration_probe:
            return True, "calibration_probe"
        if not math.isfinite(float(candidate_tier_b)):
            return False, "nonfinite_candidate"
        if float(candidate_tier_b) >= float(incumbent_tier_b) - float(gate_margin):
            return True, "passed_tier_b_gate"
        return False, "skipped_by_tier_b_gate"

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"hits": self.hits, "misses": self.misses, "entries": len(self._store)}

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            self.hits = 0
            self.misses = 0


def get_shared_incumbent_cache() -> FunnelIncumbentCache:
    global _INCUMBENT_CACHE_SINGLETON
    if _INCUMBENT_CACHE_SINGLETON is not None:
        return _INCUMBENT_CACHE_SINGLETON
    with _INCUMBENT_CACHE_LOCK:
        if _INCUMBENT_CACHE_SINGLETON is None:
            _INCUMBENT_CACHE_SINGLETON = FunnelIncumbentCache()
        return _INCUMBENT_CACHE_SINGLETON


# =========================================================================
# Zero-Lua Seed Tree & Support Selection (0 LuaJIT Calls!)
# =========================================================================


def _default_attr_choices_for_nodes(
    game_data: Any,
    cls: Any,
    gem: Any,
    main_nodes: Sequence[int],
    existing: Mapping[str, int] | None = None,
    *,
    stat_axis: str = "",
) -> dict[str, int]:
    """Assign legal STR/DEX/INT travel choices on attribute nodes with 0 Lua calls."""
    out = {str(k): int(v) for k, v in (existing or {}).items()}
    # Determine primary/secondary attribute order from class, stat_axis, and gem requirements
    req_s = int(getattr(gem, "req_str", 0) or 0)
    req_d = int(getattr(gem, "req_dex", 0) or 0)
    req_i = int(getattr(gem, "req_int", 0) or 0)
    # 1=STR, 2=DEX, 3=INT
    if stat_axis == "str_stack":
        pref = (1, 2, 3)
    elif stat_axis == "dex_stack":
        pref = (2, 1, 3)
    elif stat_axis in ("int_stack", "mana_stack"):
        pref = (3, 2, 1)
    else:
        pairs = sorted([(req_s, 1), (req_d, 2), (req_i, 3)], key=lambda x: -x[0])
        if pairs[0][0] > 0:
            pref = tuple(p[1] for p in pairs)
        else:
            cname = str(getattr(cls, "name", "") or "").lower()
            if cname in ("warrior", "druid"):
                pref = (1, 3, 2)
            elif cname in ("ranger", "huntress"):
                pref = (2, 3, 1)
            elif cname in ("mercenary",):
                pref = (1, 2, 3)
            elif cname in ("monk", "shadow"):
                pref = (2, 3, 1)
            else:
                pref = (3, 2, 1)

    attr_nids = [
        int(nid)
        for nid in main_nodes
        if (game_data.nodes.get(int(nid)) or {}).get("isAttribute")
    ]
    # Balance primary (~65%) and secondary (~35%) so off-attribute support/gear reqs are met
    for idx, nid in enumerate(attr_nids):
        ks = str(nid)
        if ks in out and out[ks] in (1, 2, 3):
            continue
        if idx % 3 == 2 and (req_s > 0 or req_d > 0 or req_i > 0):
            out[ks] = pref[1]
        else:
            out[ks] = pref[0]
    # Drop stale keys not in main_nodes
    valid_s = {str(int(n)) for n in main_nodes}
    return {k: v for k, v in out.items() if k in valid_s}


_NODE_TEXT_CACHE: dict[int, list[tuple[int, str, str, bool, bool, bool, bool]]] = {}
_TREE_BASE_SCORES_CACHE: dict[tuple[Any, ...], tuple[dict[int, float], dict[int, float], set[int]]] = {}
_UNIQUE_RANK_CACHE: dict[tuple[Any, ...], list[Any]] = {}
_ANOINT_NODE_LIST_CACHE: dict[int, list[tuple[int, str, str, bool]]] = {}


def _get_static_tree_nodes(game_data: Any) -> list[tuple[int, str, str, bool, bool, bool, bool]]:
    """Pre-extract `(nid, name_low, stats_low, is_ks, is_notable, is_jewel, is_attr)` once per GameData."""
    key = id(game_data)
    hit = _NODE_TEXT_CACHE.get(key)
    if hit is not None:
        return hit
    rows: list[tuple[int, str, str, bool, bool, bool, bool]] = []
    for nid, nd in game_data.nodes.items():
        if nd.get("ascendancyName") or nd.get("isAscendancyStart"):
            continue
        if nd.get("isMultipleChoiceOption") or nd.get("unlockConstraint"):
            continue
        nm_low = str(nd.get("name") or "").strip().lower()
        stats_low = " ".join(str(s).lower() for s in (nd.get("stats") or ()))
        rows.append((
            int(nid),
            nm_low,
            stats_low,
            bool(nd.get("isKeystone")),
            bool(nd.get("isNotable")),
            bool(nd.get("isJewelSocket")),
            bool(nd.get("isAttribute")),
        ))
    if len(_NODE_TEXT_CACHE) > 8:
        _NODE_TEXT_CACHE.clear()
    _NODE_TEXT_CACHE[key] = rows
    return rows


def _get_static_anoint_nodes(game_data: Any) -> list[tuple[int, str, str, bool]]:
    """Pre-extract `(nid, name, stats_low, bypasses_es)` for all anointable notables once per GameData."""
    key = id(game_data)
    hit = _ANOINT_NODE_LIST_CACHE.get(key)
    if hit is not None:
        return hit
    rows: list[tuple[int, str, str, bool]] = []
    for nid, nd in game_data.nodes.items():
        if (
            not nd.get("isNotable")
            or nd.get("ascendancyName")
            or nd.get("isKeystone")
            or nd.get("unlockConstraint")
            or not nd.get("recipe")
        ):
            continue
        nm = str(nd.get("name") or "").strip()
        if not nm:
            continue
        st_low = " ".join(str(s).lower() for s in (nd.get("stats") or ()))
        rows.append((int(nid), nm, st_low, "bypasses energy shield" in st_low))
    if len(_ANOINT_NODE_LIST_CACHE) > 8:
        _ANOINT_NODE_LIST_CACHE.clear()
    _ANOINT_NODE_LIST_CACHE[key] = rows
    return rows


def _compute_tree_base_components(
    game_data: Any,
    gem: Any,
    weapon_type: str,
    defense_profile: str,
    *,
    offense_profile: str = "",
    stat_axis: str = "",
    extra_keywords: Sequence[str] = (),
    locked_keystones: Sequence[str] = (),
    empty_offhand: bool = False,
    giants_blood_shield: bool = False,
    dual_wield: bool = False,
) -> tuple[dict[int, float], dict[int, float], set[int]]:
    """Compute & cache `(offense_weights, defense_weights, protected_ids)` ONCE per archetype profile."""
    from .tree_optimizer import _keywords_for_skill

    ek_t = tuple(str(x) for x in (extra_keywords or ()))
    lk_t = tuple(sorted(str(k).strip().lower() for k in (locked_keystones or ()) if str(k).strip()))
    ckey = (
        id(game_data),
        str(getattr(gem, "name", "")),
        weapon_type,
        defense_profile,
        offense_profile or "hit_crit",
        stat_axis,
        ek_t,
        lk_t,
        bool(empty_offhand),
        bool(giants_blood_shield),
        bool(dual_wield),
    )
    hit = _TREE_BASE_SCORES_CACHE.get(ckey)
    if hit is not None:
        return hit

    kws = list(
        _keywords_for_skill(
            gem,
            weapon_type,
            defense_profile,
            offense_profile=offense_profile or "hit_crit",
            giants_blood_shield=giants_blood_shield,
            dual_wield=dual_wield,
            stat_axis=stat_axis,
        )
    )
    if extra_keywords:
        for ek in extra_keywords:
            if isinstance(ek, tuple) and len(ek) == 2:
                kws.append((str(ek[0]).lower(), float(ek[1])))
            elif isinstance(ek, str) and ek.strip():
                kws.append((ek.strip().lower(), 2.0))
    kws_low = [(str(k).lower(), float(w)) for k, w in kws]

    locked_ks_low = set(lk_t)
    is_ci = defense_profile in ("ci_es", "ci_evasion_es")
    is_es = is_ci or defense_profile in ("es_hybrid", "evasion_es")
    def_terms = (
        "maximum life", "maximum energy shield", "evasion rating", "armour",
        "elemental resistance", "all elemental resistances", "chaos resistance",
        "chance to block", "deflect", "recharge", "life regeneration",
    )
    banned_ks = {
        "chaos inoculation", "blood magic", "eldritch battery", "mind over matter",
        "ancestral bond", "resolute technique", "avatar of fire", "zealot's oath",
        "hollow palm technique", "giant's blood", "crimson power", "eternal youth",
    }
    gb_active = giants_blood_shield or (
        dual_wield and weapon_type in ("Two Hand Mace", "Two Hand Sword", "Two Hand Axe")
    )
    is_unarmed = weapon_type.lower() == "unarmed"

    off_w: dict[int, float] = {}
    def_w: dict[int, float] = {}
    protected: set[int] = set()

    for nid, nm_low, stats_low, is_ks, is_notable, is_jewel, is_attr in _get_static_tree_nodes(game_data):
        if is_ks:
            if nm_low in locked_ks_low:
                protected.add(nid)
                off_w[nid] = 60.0
                def_w[nid] = 0.0
                continue
            if nm_low == "chaos inoculation" and is_ci:
                protected.add(nid)
                off_w[nid] = 55.0
                def_w[nid] = 0.0
                continue
            if nm_low == "hollow palm technique" and is_unarmed:
                protected.add(nid)
                off_w[nid] = 60.0
                def_w[nid] = 0.0
                continue
            if nm_low == "giant's blood" and gb_active:
                protected.add(nid)
                off_w[nid] = 60.0
                def_w[nid] = 0.0
                continue
            if nm_low in banned_ks:
                off_w[nid] = -15.0
                def_w[nid] = 0.0
                continue

        if is_ci and ("bypasses energy shield" in stats_low or ("maximum life" in stats_low and "energy shield" not in stats_low)):
            off_w[nid] = -1.0
            def_w[nid] = 0.0
            continue

        rel = 0.0
        if stats_low:
            for kw, w_kw in kws_low:
                if kw in stats_low:
                    rel += w_kw
        def_bonus = 0.0
        if stats_low:
            for dt in def_terms:
                if dt in stats_low:
                    if is_ci and dt == "maximum life":
                        continue
                    if not is_es and dt == "maximum energy shield":
                        continue
                    def_bonus += 1.6

        if is_notable:
            off_w[nid] = 1.5 + rel * 1.45
            def_w[nid] = def_bonus
        elif is_jewel:
            off_w[nid] = 3.5
            def_w[nid] = 0.5
        elif is_attr:
            off_w[nid] = 0.25 + 0.2 * rel
            def_w[nid] = 0.0
        else:
            off_w[nid] = 0.15 + rel * 0.45
            def_w[nid] = def_bonus * 0.35

    res = (off_w, def_w, protected)
    if len(_TREE_BASE_SCORES_CACHE) >= 256:
        _TREE_BASE_SCORES_CACHE.pop(next(iter(_TREE_BASE_SCORES_CACHE)), None)
    _TREE_BASE_SCORES_CACHE[ckey] = res
    return res


def _score_tree_node_weights(
    game_data: Any,
    cls: Any,
    gem: Any,
    weapon_type: str,
    defense_profile: str,
    *,
    offense_profile: str = "",
    playstyle: str = "balanced",
    stat_axis: str = "",
    extra_keywords: Sequence[str] = (),
    locked_keystones: Sequence[str] = (),
    empty_offhand: bool = False,
    giants_blood_shield: bool = False,
    dual_wield: bool = False,
    has_shield: bool = False,
    def_scale: float = 1.0,
) -> tuple[dict[int, float], set[int]]:
    """Compute fast cached zero-Lua heuristic weights + protected node IDs for `poe2_graph`."""
    off_w, def_w, protected = _compute_tree_base_components(
        game_data,
        gem,
        weapon_type,
        defense_profile,
        offense_profile=offense_profile,
        stat_axis=stat_axis,
        extra_keywords=extra_keywords,
        locked_keystones=locked_keystones,
        empty_offhand=empty_offhand,
        giants_blood_shield=giants_blood_shield,
        dual_wield=dual_wield,
    )
    ps = normalize_playstyle(playstyle)
    def_mult = float(def_scale) * (1.55 if ps == "hardcore" else (0.75 if ps == "softcore" else 1.0))
    weights = {nid: ov + def_w[nid] * def_mult for nid, ov in off_w.items()}
    return weights, set(protected)


def build_zero_lua_seed_tree(
    game_data: Any,
    cls: Any,
    asc: Any,
    gem: Any,
    weapon_type: str,
    defense_profile: str,
    tier: Any,
    *,
    max_passives: int,
    offense_profile: str = "",
    playstyle: str = "balanced",
    stat_axis: str = "",
    extra_keywords: Sequence[str] = (),
    locked_keystones: Sequence[str] = (),
    required_asc_node_id: int | None = None,
    seed_asc_nodes: Sequence[int] | None = None,
    empty_offhand: bool = False,
    giants_blood_shield: bool = False,
    dual_wield: bool = False,
    has_shield: bool = False,
    def_scale: float = 1.0,
) -> tuple[list[int], list[int], dict[str, int]]:
    """Construct a 100% connected, legal passive + ascendancy tree via `poe2_graph` MWCS-Steiner (0 Lua calls!)."""
    from .tree_optimizer import _keywords_for_skill, choose_ascendancy_nodes

    kws = list(
        _keywords_for_skill(
            gem,
            weapon_type,
            defense_profile,
            offense_profile=offense_profile or "hit_crit",
            giants_blood_shield=giants_blood_shield,
            dual_wield=dual_wield,
            stat_axis=stat_axis,
        )
    )
    if extra_keywords:
        for ek in extra_keywords:
            if isinstance(ek, tuple) and len(ek) == 2:
                kws.append((str(ek[0]), float(ek[1])))
            elif isinstance(ek, str) and ek.strip():
                kws.append((ek.strip().lower(), 2.0))
    if seed_asc_nodes:
        asc_nodes = [int(n) for n in seed_asc_nodes]
    else:
        asc_nodes = list(
            choose_ascendancy_nodes(
                game_data, asc, int(tier.ascendancy_points), kws, required_node_id=required_asc_node_id
            )
        )
    graph = game_data.main_graph_for(asc.name, asc_nodes)
    weights, protected = _score_tree_node_weights(
        game_data,
        cls,
        gem,
        weapon_type,
        defense_profile,
        offense_profile=offense_profile,
        playstyle=playstyle,
        stat_axis=stat_axis,
        extra_keywords=extra_keywords,
        locked_keystones=locked_keystones,
        empty_offhand=empty_offhand,
        giants_blood_shield=giants_blood_shield,
        dual_wield=dual_wield,
        has_shield=has_shield,
        def_scale=def_scale,
    )
    csr = na.get_csr_graph(game_data, graph)
    if csr is not None:
        raw_nodes, _ = csr.solve_mwcs_steiner(
            root_id=int(cls.start_node_id),
            max_passives=int(max_passives),
            node_weights=weights,
            protected_ids=protected,
            max_hop=14,
            two_opt_rounds=12,
        )
        main_nodes = [int(n) for n in raw_nodes if int(n) != int(cls.start_node_id)][: int(max_passives)]
    else:
        # Pure-Python BFS fallback (0 Lua)
        root = int(cls.start_node_id)
        chosen: list[int] = []
        chosen_set = {root}
        frontier = [int(nb) for nb in graph.neighbors(root) if int(nb) not in chosen_set]
        while len(chosen) < int(max_passives) and frontier:
            frontier.sort(key=lambda nid: weights.get(nid, 0.0), reverse=True)
            pick = frontier.pop(0)
            if pick in chosen_set:
                continue
            chosen.append(pick)
            chosen_set.add(pick)
            for nb in graph.neighbors(pick):
                nb_i = int(nb)
                if nb_i not in chosen_set:
                    frontier.append(nb_i)
        main_nodes = chosen

    attr_choices = _default_attr_choices_for_nodes(game_data, cls, gem, main_nodes, stat_axis=stat_axis)
    return main_nodes, asc_nodes, attr_choices


def pick_zero_lua_supports(
    game_data: Any,
    gem: Any,
    tier: Any,
    *,
    offense_profile: str = "",
    defense_profile: str = "",
    economy: Any | None = None,
    support_allowance: float | None = None,
    locked_supports: Sequence[str] = (),
    preferred_supports: Sequence[str] = (),
    rng: random.Random | None = None,
) -> list[Any]:
    """Select budget-legal, family-unique compatible supports with 0 LuaJIT calls."""
    from . import toads
    from .data_extractor import support_family_keys
    from .optimizer import _affordable_supports, is_lineage_allowed_for_tier

    allow_lin = is_lineage_allowed_for_tier(getattr(tier, "name", "endgame"), int(tier.character_level)) and not bool(
        getattr(tier, "is_ssf", False)
    )
    is_minion = "minion" in {str(t).lower() for t in (getattr(gem, "tags", None) or ())}
    is_ci = defense_profile in ("ci_es", "ci_evasion_es")
    pool = game_data.get_compatible_supports(
        gem, max_level=int(tier.character_level), limit=48, offense_profile=offense_profile, allow_lineage=allow_lin
    )
    banned_low = {"hourglass", "atziri's allure"}
    if is_minion:
        banned_low.add("minion instability")
    if is_ci:
        banned_low.update({"lifetap", "extraction", "atalui's bloodletting"})

    filtered = [s for s in pool if s.name.lower() not in banned_low]
    if rng is not None and len(filtered) > 8:
        head = filtered[:12]
        tail = filtered[12:]
        rng.shuffle(head)
        filtered = head + tail

    chosen: list[Any] = list(toads.with_support(game_data, gem, [], int(tier.support_slots)))
    used_fams: set[str] = set().union(*(support_family_keys(s) for s in chosen)) if chosen else set()
    used_low = {s.name.lower() for s in chosen}

    def _try_add(sup_obj: Any) -> bool:
        if sup_obj is None or not getattr(sup_obj, "is_support", False):
            return False
        if len(chosen) >= int(tier.support_slots):
            return False
        sn = sup_obj.name.lower()
        if sn in used_low or sn in banned_low:
            return False
        if getattr(sup_obj, "is_lineage", False) and not allow_lin:
            return False
        if not game_data.can_support_gem(gem, sup_obj):
            return False
        if economy is not None and not _affordable_supports(chosen + [sup_obj], support_allowance, economy):
            return False
        fams = support_family_keys(sup_obj)
        if fams & used_fams:
            return False
        chosen.append(sup_obj)
        used_low.add(sn)
        used_fams.update(fams)
        return True

    for name in (*locked_supports, *preferred_supports):
        so = game_data.support_gems_by_name.get(name) or game_data.gems_by_name.get(name)
        _try_add(so)
    for sup in filtered:
        if len(chosen) >= int(tier.support_slots):
            break
        _try_add(sup)
    return chosen


def optimize_supports_zero_lua(
    patch_data: Any,
    game_data: Any,
    base_spec: Mapping[str, Any],
    gem: Any,
    tier: Any,
    *,
    offense_profile: str = "",
    defense_profile: str = "",
    economy: Any | None = None,
    support_allowance: float | None = None,
    locked_supports: Sequence[str] = (),
) -> list[Any]:
    """Rank all compatible supports in ONE ~2 ms zero-Lua `poe2_calcs` batch and return the top legal N-link!"""
    from . import patch_data as pdm
    from . import toads
    from .data_extractor import support_family_keys
    from .optimizer import _affordable_supports, is_lineage_allowed_for_tier

    slots = int(getattr(tier, "support_slots", 5) or 5)
    if slots <= 0:
        return []
    allow_lin = (
        is_lineage_allowed_for_tier(getattr(tier, "name", "endgame"), int(tier.character_level))
        and not bool(getattr(tier, "is_ssf", False))
    )
    is_minion = "minion" in {str(t).lower() for t in (getattr(gem, "tags", None) or ())}
    is_ci = defense_profile in ("ci_es", "ci_evasion_es")
    banned_low = {"hourglass", "atziri's allure"}
    if is_minion:
        banned_low.add("minion instability")
    if is_ci:
        banned_low.update({"lifetap", "extraction", "atalui's bloodletting"})

    pool = [
        s
        for s in game_data.get_compatible_supports(
            gem,
            max_level=int(tier.character_level),
            limit=40,
            offense_profile=offense_profile,
            allow_lineage=allow_lin,
        )
        if s.name.lower() not in banned_low
    ]
    if not pool:
        return []

    # For Poison builds, ensure Rust screening sees `conditionEnemyPoisoned=True` so Low Tolerance / First Sting
    # are not overvalued as always-on during early support/tree screening before Lua verification.
    _sup_spec = base_spec
    _gem_tags_low = {str(t).lower() for t in (getattr(gem, "tags", None) or ())}
    if "poison" in str(offense_profile or "").lower() or "poison" in _gem_tags_low:
        _scfg = dict(base_spec.get("config") or {})
        if not _scfg.get("conditionEnemyPoisoned"):
            _scfg["conditionEnemyPoisoned"] = True
            _sup_spec = {**base_spec, "config": _scfg}
    base_comp = pdm.compile_build_spec(patch_data, _sup_spec, label="sup_base")
    bare_comp = copy.copy(base_comp)
    bare_comp.supports = []

    probe_specs = [bare_comp]
    probe_sups: list[Any] = []
    for s in pool:
        gidx = patch_data.lookup_gem(s.id) if s.id else -1
        if gidx < 0:
            gidx = patch_data.lookup_gem(s.name)
        if gidx < 0:
            continue
        c = copy.copy(bare_comp)
        c.supports = [gidx]
        probe_specs.append(c)
        probe_sups.append(s)

    calcs, _ = pdm.assemble_and_eval_batch(patch_data, probe_specs, n_threads=0)
    base_dps = max(1.0, float(calcs[0].effective_dps if calcs and calcs[0].ok else 1.0))

    scored: list[tuple[float, Any]] = []
    for s, calc in zip(probe_sups, calcs[1:]):
        if not calc.ok:
            continue
        gain = (float(calc.effective_dps) - base_dps) / base_dps
        # Penalize unaffordable mana spikes slightly
        mana_ps = float(calc.mana_cost) * max(0.5, float(calc.speed))
        mana_avail = float(calc.mana_regen) + float(calc.mana) / 25.0
        if mana_ps > max(10.0, mana_avail * 1.4):
            gain -= 0.15
        scored.append((gain, s))
    scored.sort(key=lambda x: -x[0])

    chosen: list[Any] = list(toads.with_support(game_data, gem, [], slots))
    used_low = {s.name.lower() for s in chosen}
    used_fams: set[str] = set().union(*(support_family_keys(s) for s in chosen)) if chosen else set()

    def _add(so: Any) -> None:
        if so is None or len(chosen) >= slots:
            return
        sn = so.name.lower()
        if sn in used_low or sn in banned_low:
            return
        if getattr(so, "is_lineage", False) and not allow_lin:
            return
        if economy is not None and not _affordable_supports(chosen + [so], support_allowance, economy):
            return
        fams = support_family_keys(so)
        if fams & used_fams:
            return
        chosen.append(so)
        used_low.add(sn)
        used_fams.update(fams)

    for ln in locked_supports:
        _add(game_data.support_gems_by_name.get(ln) or game_data.gems_by_name.get(ln))
    for _g, s in scored:
        if len(chosen) >= slots:
            break
        _add(s)
    return chosen


# =========================================================================
# Zero-Lua Coupled Search Space Builder
# =========================================================================


@dataclass
class CoupledCandidate:
    """One budget-legal coupled edit for Tier A -> Tier B screening & Tier C materialization."""

    edit_id: int
    kind: str
    label: str
    ffi_spec: dict[str, Any]
    added_nodes: list[int] = field(default_factory=list)
    removed_nodes: list[int] = field(default_factory=list)
    replace_main_nodes: list[int] | None = None
    support_names: list[str] | None = None
    slot_items: dict[str, str] = field(default_factory=dict)
    uniques_delta: dict[str, dict[str, Any]] = field(default_factory=dict)
    anoint_notable: str | None = None
    defense_profile: str | None = None
    extra_divines: float = 0.0
    compiled_repl_items: list[Any] = field(default_factory=list)
    compiled_repl_supports: list[int] = field(default_factory=list)


@dataclass
class CoupledSearchSpace:
    """Coupled candidate search space ready for `poe2_funnel_screen_and_rerank` or batched eval."""

    base_spec: dict[str, Any]
    base_compiled: Any
    base_main_nodes: list[int]
    base_asc_nodes: list[int]
    base_support_names: list[str]
    candidates: list[CoupledCandidate]
    by_edit_id: dict[int, CoupledCandidate]
    verified_rules: Any
    verified_meta: Any
    frozen_exotic_dps: float = 0.0

    def ffi_candidates(self) -> list[dict[str, Any]]:
        return [c.ffi_spec for c in self.candidates]


def _set_raw_item_anoint(raw_text: str, notable_name: str) -> str:
    """Replace or insert `Allocates <Notable>` on a PoB2 Amulet item block."""
    if not raw_text or not notable_name:
        return raw_text
    if _ANOINT_LINE_RE.search(raw_text):
        return _ANOINT_LINE_RE.sub(f"Allocates {notable_name}", raw_text, count=1)
    lines = raw_text.splitlines()
    for i, ln in enumerate(lines):
        if ln.strip().lower().startswith("implicits:"):
            try:
                imp_cnt = int(ln.split(":", 1)[1].strip())
            except ValueError:
                imp_cnt = 0
            lines[i] = f"Implicits: {imp_cnt + 1}"
            lines.insert(i + 1, f"Allocates {notable_name}")
            return "\n".join(lines)
    return raw_text.rstrip() + f"\nAllocates {notable_name}\n"


def _apply_rare_rune_to_raw(raw_text: str, rune_name: str, max_sockets: int = 2) -> str:
    """Attach a legal PoE2 Rune / Soul Core line onto a crafted rare item block."""
    lines = [ln for ln in raw_text.splitlines() if not ln.strip().lower().startswith("rune:")]
    # Detect existing socket count
    sock_cnt = 1
    for ln in lines:
        if ln.strip().lower().startswith("sockets:"):
            toks = [t for t in ln.split(":", 1)[1].strip().split() if t]
            sock_cnt = max(1, min(max_sockets, len(toks)))
            break
    rune_lines = [f"Rune: {rune_name}" for _ in range(sock_cnt)]
    out: list[str] = []
    inserted = False
    for ln in lines:
        out.append(ln)
        if not inserted and ln.strip().lower().startswith("sockets:"):
            out.extend(rune_lines)
            inserted = True
    if not inserted:
        for i, ln in enumerate(out):
            if ln.strip().lower().startswith("implicits:"):
                out[i:i] = ["Sockets: " + " ".join(["S"] * sock_cnt), *rune_lines]
                inserted = True
                break
    if not inserted:
        out.extend(rune_lines)
    return "\n".join(out)


def _mutate_rare_item_affix(
    raw_text: str,
    add_lines: Sequence[str],
    bases_by_name: Mapping[str, dict[str, Any]],
) -> str | None:
    """Swap one or two non-protected explicit lines on a rare item while keeping `rare_legality.is_legal`."""
    from .rare_affix_optimizer import _is_protected_line, _parse_rare_item_sections
    from .rare_legality import fitted, is_legal

    parsed = _parse_rare_item_sections(raw_text)
    if parsed is None:
        return None
    header, explicits = parsed
    if len(header) < 3:
        return None
    base_name = header[2].strip()
    base_obj = bases_by_name.get(base_name)
    if base_obj is None:
        return None

    kept = [ln for ln in explicits if _is_protected_line(ln, protect_attrs=True)]
    new_lines = list(kept)
    cap = max(4, min(6, len(explicits)))
    changed = False
    for cand_ln in add_lines:
        if len(new_lines) >= cap:
            break
        fit_list = fitted(base_obj, [cand_ln])
        if not fit_list:
            continue
        fit_ln = fit_list[0]
        if fit_ln in new_lines:
            continue
        if is_legal(base_obj, [*new_lines, fit_ln]):
            new_lines.append(fit_ln)
            changed = True
    if not changed:
        return None
    for old_ln in explicits:
        if len(new_lines) >= cap:
            break
        if old_ln not in new_lines and is_legal(base_obj, [*new_lines, old_ln]):
            new_lines.append(old_ln)
    if set(new_lines) == set(explicits):
        return None
    return "\n".join(header + new_lines)


def build_coupled_search_space(
    patch_data: Any,
    game_data: Any,
    economy: Any,
    base_spec: Mapping[str, Any],
    *,
    cls: Any,
    asc: Any,
    gem: Any,
    gear: Any | None = None,
    tier: Any | None = None,
    playstyle: str = "balanced",
    max_passives: int = 115,
    remaining_divines: float = 150.0,
    enable_uniques: bool = True,
    enable_tree: bool = True,
    enable_supports: bool = True,
    enable_affixes: bool = True,
    enable_runes: bool = True,
    enable_anoints: bool = True,
    enable_defense_profiles: bool = False,
    allow_steiner: bool = True,
    locked_nodes: Sequence[int] = (),
    locked_keystones: Sequence[str] = (),
    locked_uniques: Sequence[str] = (),
    locked_supports: Sequence[str] = (),
    stat_axis: str = "",
    experimental_rules: Any | None = None,
    baseline_stats: Any | None = None,
    frozen_exotic_dps: float = 0.0,
    max_candidates: int = 192,
    rng_seed: int = 42,
    extra_source_ids_by_slot: Mapping[str, Sequence[int]] | None = None,
) -> CoupledSearchSpace:
    """Build a rich, budget-legal coupled candidate space with ZERO LuaJIT calls!"""
    from . import patch_data as pdm
    from .data_extractor import support_family_keys
    from .optimizer import _affordable_supports, is_lineage_allowed_for_tier
    from .tree_optimizer import _keywords_for_skill, score_node_relevance
    from .uniques import format_unique_for_pob, rank_candidate_uniques

    rng = random.Random(int(rng_seed))
    ps = normalize_playstyle(playstyle)
    eff_tier = tier if tier is not None else BUDGET_TIERS["endgame"]
    rules = na.build_verified_rules_config(experimental_rules=experimental_rules)
    vmeta = build_verified_skill_meta(base_spec, game_data, gem, baseline_stats=baseline_stats, gear=gear)
    _cs_spec = base_spec
    _cs_off = str(getattr(gear, "offense_profile", "") or "").lower()
    _cs_tags = {str(t).lower() for t in (getattr(gem, "tags", None) or ())}
    _cs_poison = (
        "poison" in _cs_off
        or "poison" in _cs_tags
        or (
            baseline_stats is not None
            and (
                float(getattr(baseline_stats, "poison_dps", 0.0) or 0.0) > 100.0
                or float(getattr(baseline_stats, "poison_chance", 0.0) or 0.0) >= 50.0
            )
        )
    )
    if _cs_poison:
        _cscfg = dict(base_spec.get("config") or {})
        if not _cscfg.get("conditionEnemyPoisoned"):
            _cscfg["conditionEnemyPoisoned"] = True
            _cs_spec = {**base_spec, "config": _cscfg}
    base_compiled = pdm.compile_build_spec(patch_data, _cs_spec, label="base")

    # Identify base nodes split into main vs ascendancy
    asc_graph = game_data.ascendancy_graphs.get(asc.name, set())
    all_base_nodes = [int(n) for n in (base_spec.get("nodes") or ())]
    base_asc_nodes = [n for n in all_base_nodes if n in asc_graph]
    base_main_nodes = [n for n in all_base_nodes if n not in asc_graph and n != int(cls.start_node_id)]
    base_main_set = set(base_main_nodes)

    skills_list = list(base_spec.get("skills") or ())
    main_idx = max(0, int(base_spec.get("mainSocketGroup") or 1) - 1)
    main_grp = skills_list[main_idx] if main_idx < len(skills_list) else {}
    base_sup_names = [
        str(g.get("name") or "").strip()
        for g in (main_grp.get("gems") or ())[1:]
        if g.get("enabled", True) is not False and g.get("name")
    ]
    base_items_by_slot: dict[str, str] = {
        str(it.get("slot") or ""): str(it.get("raw") or "")
        for it in (base_spec.get("items") or ())
        if isinstance(it, Mapping) and it.get("slot") and it.get("raw")
    }
    weapon_type = str(getattr(gear, "weapon_type", "") or (gem.weapon_types[0] if getattr(gem, "weapon_types", None) else "Any"))
    defense_profile = str(getattr(gear, "defense_profile", "") or "evasion_es")
    offense_profile = str(getattr(gear, "offense_profile", "") or "hit_crit")
    is_ci = defense_profile in ("ci_es", "ci_evasion_es")

    candidates: list[CoupledCandidate] = []
    next_id = 1

    # Always include edit_id=0 identity baseline
    base_cand = CoupledCandidate(edit_id=0, kind="baseline", label="baseline", ffi_spec={"edit_id": 0})
    candidates.append(base_cand)

    def _add_cand(c: CoupledCandidate) -> bool:
        if len(candidates) >= int(max_candidates):
            return False
        candidates.append(c)
        return True

    def _skip_ids_for_slot(slot_name: str) -> list[int]:
        if not extra_source_ids_by_slot:
            return []
        return [int(x) for x in (extra_source_ids_by_slot.get(slot_name) or ())]

    # ------------------------------------------------------------------
    # 1. Passive Tree / Notable / Keystone Swaps (`poe2_graph` CSR)
    # ------------------------------------------------------------------
    tree_edits: list[CoupledCandidate] = []
    if enable_tree and base_main_nodes:
        graph = game_data.main_graph_for(asc.name, base_asc_nodes, extra_nodes=base_main_nodes)
        csr = na.get_csr_graph(game_data, graph)
        kws = _keywords_for_skill(
            gem, weapon_type, defense_profile, offense_profile=offense_profile, stat_axis=stat_axis
        )
        node_weights, prot_auto = _score_tree_node_weights(
            game_data, cls, gem, weapon_type, defense_profile,
            offense_profile=offense_profile, playstyle=ps, stat_axis=stat_axis,
            locked_keystones=locked_keystones,
            empty_offhand=bool(getattr(gear, "empty_offhand", False)),
            giants_blood_shield=bool(getattr(gear, "giants_blood_shield", False)),
            dual_wield=bool(getattr(gear, "dual_wield", False)),
        )
        locked_set = {int(n) for n in locked_nodes} | prot_auto | {int(cls.start_node_id)}

        if csr is not None:
            # 1a. Reachable high-ROI Notable & Keystone `exchange_path` swaps
            dists = csr.bfs_distances([int(cls.start_node_id), *base_main_nodes], cutoff=8)
            target_scored: list[tuple[float, int, str]] = []
            for nid, dist in dists.items():
                if dist <= 0 or nid in base_main_set:
                    continue
                nd = game_data.nodes.get(nid)
                if not nd or nd.get("ascendancyName") or nd.get("unlockConstraint") or nd.get("isMultipleChoiceOption"):
                    continue
                if not (nd.get("isNotable") or nd.get("isKeystone") or nd.get("isJewelSocket")):
                    continue
                w_val = float(node_weights.get(nid, 0.0))
                if w_val <= 0.5:
                    continue
                roi = w_val / max(1.0, float(dist) ** 0.7)
                target_scored.append((roi, int(nid), str(nd.get("name") or f"Node {nid}")))
            target_scored.sort(key=lambda x: -x[0])

            used_node_values = {n: float(node_weights.get(n, 0.0)) for n in base_main_nodes}
            tree_quota = min(36, max(12, int(max_candidates * 0.22)))
            for _roi, tid, tname in target_scored[: tree_quota * 2]:
                if len(tree_edits) >= tree_quota:
                    break
                ex = csr.exchange_path(
                    used_ids=list(base_main_nodes),
                    bound_ids=[],
                    root_id=int(cls.start_node_id),
                    target_id=tid,
                    locked_ids=sorted(locked_set),
                    budget=int(max_passives),
                    largest_branch=8,
                    max_hops=8,
                    node_values=used_node_values,
                )
                if ex is None:
                    continue
                add_n, rem_n = ex
                if not add_n:
                    continue
                cid = next_id
                next_id += 1
                cand = CoupledCandidate(
                    edit_id=cid,
                    kind="tree",
                    label=f"tree:+{tname}(+{len(add_n)}/-{len(rem_n)})",
                    ffi_spec={"edit_id": cid, "add_nodes": add_n, "rem_nodes": rem_n},
                    added_nodes=add_n,
                    removed_nodes=rem_n,
                )
                tree_edits.append(cand)
                _add_cand(cand)

            # 1b. MWCS-Steiner full re-route variants across offense/defense tilt spectrum
            for def_sc in ((0.45, 1.0, 1.8, 2.8) if allow_steiner else ()):
                w_sc, prot_sc = _score_tree_node_weights(
                    game_data, cls, gem, weapon_type, defense_profile,
                    offense_profile=offense_profile, playstyle=ps, stat_axis=stat_axis,
                    locked_keystones=locked_keystones,
                    empty_offhand=bool(getattr(gear, "empty_offhand", False)),
                    giants_blood_shield=bool(getattr(gear, "giants_blood_shield", False)),
                    dual_wield=bool(getattr(gear, "dual_wield", False)),
                    def_scale=def_sc,
                )
                raw_st, _ = csr.solve_mwcs_steiner(
                    root_id=int(cls.start_node_id),
                    max_passives=int(max_passives),
                    node_weights=w_sc,
                    protected_ids=locked_set | prot_sc,
                    max_hop=14,
                    two_opt_rounds=10,
                )
                st_main = [int(n) for n in raw_st if int(n) != int(cls.start_node_id)][: int(max_passives)]
                st_set = set(st_main)
                if st_set == base_main_set or len(st_main) < 8:
                    continue
                add_st = sorted(st_set - base_main_set)
                rem_st = sorted(base_main_set - st_set)
                cid = next_id
                next_id += 1
                cand = CoupledCandidate(
                    edit_id=cid,
                    kind="tree_steiner",
                    label=f"tree_steiner(def={def_sc:.2f},+{len(add_st)}/-{len(rem_st)})",
                    ffi_spec={"edit_id": cid, "add_nodes": add_st, "rem_nodes": rem_st},
                    added_nodes=add_st,
                    removed_nodes=rem_st,
                    replace_main_nodes=st_main,
                )
                tree_edits.append(cand)
                _add_cand(cand)

    # ------------------------------------------------------------------
    # 2. Support Gem Swaps (Budget/Lineage/Family Legal!)
    # ------------------------------------------------------------------
    support_edits: list[CoupledCandidate] = []
    if enable_supports and int(eff_tier.support_slots) > 0:
        allow_lin = (
            is_lineage_allowed_for_tier(getattr(eff_tier, "name", "endgame"), int(eff_tier.character_level))
            and not bool(getattr(eff_tier, "is_ssf", False))
        )
        is_minion = "minion" in {str(t).lower() for t in (getattr(gem, "tags", None) or ())}
        banned_sup = {"hourglass", "atziri's allure"}
        if is_minion:
            banned_sup.add("minion instability")
        if is_ci:
            banned_sup.update({"lifetap", "extraction", "atalui's bloodletting"})
        locked_sup_low = {str(s).strip().lower() for s in (locked_supports or ()) if str(s).strip()}

        raw_pool = game_data.get_compatible_supports(
            gem,
            max_level=int(eff_tier.character_level),
            limit=36,
            offense_profile=offense_profile,
            allow_lineage=allow_lin,
        )
        compat_sups: list[tuple[Any, int, float]] = []
        for s in raw_pool:
            if s.name.lower() in banned_sup:
                continue
            gidx = patch_data.lookup_gem(s.id) if s.id else -1
            if gidx < 0:
                gidx = patch_data.lookup_gem(s.name)
            if gidx < 0:
                continue
            scost = (
                max(0.0, float(economy.price_of_lineage_support(s.name)))
                if (economy is not None and getattr(s, "is_lineage", False))
                else 0.0
            )
            if not bool(getattr(eff_tier, "is_ssf", False)) and scost > remaining_divines + 1e-6:
                continue
            compat_sups.append((s, gidx, scost))

        base_sup_objs = [
            game_data.support_gems_by_name.get(nm) or game_data.gems_by_name.get(nm)
            for nm in base_sup_names
        ]
        base_sup_idxs = [
            (patch_data.lookup_gem(so.id) if (so and so.id and patch_data.lookup_gem(so.id) >= 0) else patch_data.lookup_gem(nm))
            for nm, so in zip(base_sup_names, base_sup_objs)
        ]
        seen_sup_sets: set[tuple[str, ...]] = {tuple(sorted(n.lower() for n in base_sup_names))}
        sup_quota = min(32, max(10, int(max_candidates * 0.20)))

        # 2a. Fill empty slots OR single-slot swaps across top compatible supports
        if len(base_sup_names) < int(eff_tier.support_slots):
            for s, gidx, scost in compat_sups[:sup_quota]:
                cur_fams = set().union(*(support_family_keys(so) for so in base_sup_objs if so is not None)) if base_sup_objs else set()
                if s.name.lower() in {n.lower() for n in base_sup_names} or (support_family_keys(s) & cur_fams):
                    continue
                new_names = [*base_sup_names, s.name]
                new_idxs = [x for x in base_sup_idxs if x >= 0] + [gidx]
                key_t = tuple(sorted(n.lower() for n in new_names))
                if key_t in seen_sup_sets:
                    continue
                seen_sup_sets.add(key_t)
                cid = next_id
                next_id += 1
                cand = CoupledCandidate(
                    edit_id=cid,
                    kind="support",
                    label=f"sup:+{s.name}",
                    ffi_spec={"edit_id": cid, "repl_supports": new_idxs},
                    support_names=new_names,
                    extra_divines=scost,
                    compiled_repl_supports=new_idxs,
                )
                support_edits.append(cand)
                _add_cand(cand)

        for slot_i in range(len(base_sup_names)):
            if len(support_edits) >= sup_quota:
                break
            old_nm = base_sup_names[slot_i]
            if old_nm.lower() in locked_sup_low:
                continue
            other_objs = [base_sup_objs[j] for j in range(len(base_sup_objs)) if j != slot_i and base_sup_objs[j] is not None]
            other_low = {base_sup_names[j].lower() for j in range(len(base_sup_names)) if j != slot_i}
            other_fams = set().union(*(support_family_keys(so) for so in other_objs)) if other_objs else set()
            for s, gidx, scost in compat_sups[:16]:
                if len(support_edits) >= sup_quota:
                    break
                if s.name.lower() in other_low or s.name.lower() == old_nm.lower():
                    continue
                if support_family_keys(s) & other_fams:
                    continue
                if economy is not None and not _affordable_supports([*other_objs, s], None if eff_tier.is_ssf else remaining_divines, economy):
                    continue
                new_names = [s.name if j == slot_i else base_sup_names[j] for j in range(len(base_sup_names))]
                new_idxs = [
                    gidx if j == slot_i else base_sup_idxs[j]
                    for j in range(len(base_sup_names))
                    if (gidx if j == slot_i else base_sup_idxs[j]) >= 0
                ]
                key_t = tuple(sorted(n.lower() for n in new_names))
                if key_t in seen_sup_sets:
                    continue
                seen_sup_sets.add(key_t)
                old_obj = base_sup_objs[slot_i]
                old_cost = (
                    max(0.0, float(economy.price_of_lineage_support(old_obj.name)))
                    if (economy is not None and old_obj is not None and getattr(old_obj, "is_lineage", False))
                    else 0.0
                )
                cid = next_id
                next_id += 1
                cand = CoupledCandidate(
                    edit_id=cid,
                    kind="support",
                    label=f"sup:{old_nm}->{s.name}",
                    ffi_spec={"edit_id": cid, "repl_supports": new_idxs},
                    support_names=new_names,
                    extra_divines=max(0.0, scost - old_cost),
                    compiled_repl_supports=new_idxs,
                )
                support_edits.append(cand)
                _add_cand(cand)

    # ------------------------------------------------------------------
    # 3. Unique Item Swaps (Budget-Legal, Slot-Compatible, Exact Slot Subtraction!)
    # ------------------------------------------------------------------
    unique_edits: list[CoupledCandidate] = []
    if (
        enable_uniques
        and bool(getattr(eff_tier, "allow_uniques", True))
        and not bool(getattr(eff_tier, "is_ssf", False))
        and int(getattr(eff_tier, "max_uniques", 0)) > 0
        and remaining_divines > 0.0
    ):
        from .gear import _element_for_skill

        elem_hint = _element_for_skill(gem, game_data)
        equipped_u_low = {
            str(u.get("name") or "").strip().lower()
            for u in (getattr(gear, "equipped_uniques", None) or ())
            if isinstance(u, Mapping)
        }
        locked_u_slots = {
            str(u.get("slot") or "")
            for u in (getattr(gear, "equipped_uniques", None) or ())
            if isinstance(u, Mapping) and str(u.get("name") or "").strip().lower() in {x.lower() for x in locked_uniques}
        }
        u_cache_key = (
            id(game_data),
            gem.name,
            weapon_type,
            defense_profile,
            offense_profile,
            asc.name,
            getattr(eff_tier, "name", "endgame"),
            int(round(remaining_divines)),
            bool(getattr(gear, "empty_offhand", False)),
            stat_axis,
        )
        ranked_u = _UNIQUE_RANK_CACHE.get(u_cache_key)
        if ranked_u is None:
            try:
                ranked_u = list(
                    rank_candidate_uniques(
                        game_data,
                        economy,
                        gem,
                        weapon_type,
                        defense_profile,
                        eff_tier,
                        remaining_divines=remaining_divines,
                        limit=16,
                        offense_profile=offense_profile,
                        ascendancy_name=asc.name,
                        empty_offhand=bool(getattr(gear, "empty_offhand", False)),
                        stat_axis=stat_axis,
                    )
                )
            except Exception:
                ranked_u = []
            if len(_UNIQUE_RANK_CACHE) >= 512:
                _UNIQUE_RANK_CACHE.pop(next(iter(_UNIQUE_RANK_CACHE)), None)
            _UNIQUE_RANK_CACHE[u_cache_key] = ranked_u

        for uc in ranked_u:
            if len(unique_edits) >= 14:
                break
            if uc.name.strip().lower() in equipped_u_low:
                continue
            price = max(0.0, float(getattr(uc, "divine_price", 0.0) or 0.0))
            if price > remaining_divines + 1e-6:
                continue
            raw_slot = str(getattr(uc, "slot", "") or "")
            if raw_slot == "Ring":
                target_slot = "Ring 1" if "Ring 1" not in locked_u_slots else ("Ring 2" if "Ring 2" not in locked_u_slots else "")
            else:
                target_slot = raw_slot
            if not target_slot or target_slot in locked_u_slots:
                continue
            slot_code = _SLOT_NAME_TO_CODE.get(target_slot.lower(), 0)
            if slot_code <= 0 or slot_code == 12:
                continue
            # Never replace 2H weapon offhand or empty_offhand
            if target_slot == "Weapon 2" and (
                bool(getattr(gear, "empty_offhand", False))
                or (target_slot not in base_items_by_slot and weapon_type.startswith(("Two Hand", "Bow", "Crossbow", "Staff", "Quarterstaff")))
            ):
                continue
            fmt_raw = format_unique_for_pob(
                uc.pob_raw,
                replaced_rare_raw=base_items_by_slot.get(target_slot, ""),
                main_gem_name=gem.name,
                slot=target_slot,
                tier_name=getattr(eff_tier, "name", "endgame"),
                offense_profile=offense_profile,
                defense_profile=defense_profile,
                element=elem_hint,
            )
            if not fmt_raw or not fmt_raw.strip():
                continue
            ci = pdm._parse_raw_item(patch_data, target_slot, fmt_raw)
            if ci is None or ci.unique_idx == 0xFFFFFFFF:
                continue
            cid = next_id
            next_id += 1
            ffi_c: dict[str, Any] = {"edit_id": cid, "repl_items": [ci]}
            sk_ids = _skip_ids_for_slot(target_slot)
            if sk_ids:
                ffi_c["skip_source_ids"] = sk_ids
            cand = CoupledCandidate(
                edit_id=cid,
                kind="unique",
                label=f"unique:{target_slot}={uc.name}",
                ffi_spec=ffi_c,
                slot_items={target_slot: fmt_raw},
                uniques_delta={target_slot: {"slot": target_slot, "name": uc.name, "divines": round(price, 3)}},
                extra_divines=price,
                compiled_repl_items=[ci],
            )
            unique_edits.append(cand)
            _add_cand(cand)

    # ------------------------------------------------------------------
    # 4. Rare Affix & Rune Swaps (Slot-Legal Rolls + Exact Slot Subtraction!)
    # ------------------------------------------------------------------
    affix_rune_edits: list[CoupledCandidate] = []
    if enable_affixes or enable_runes:
        from .rare_affix_optimizer import (
            _bases as _load_bases_map,
            _scaled_amulet_pools,
            _scaled_ring_prefix_pool,
            _scaled_ring_suffix_pool,
        )

        rtier = str(getattr(eff_tier, "rare_tier", "endgame") or "endgame")
        bases_map = _load_bases_map(game_data)

        if enable_affixes:
            r_pre = [m for _, m in _scaled_ring_prefix_pool(rtier)]
            r_suf = [m for _, m in _scaled_ring_suffix_pool(rtier)]
            a_pre_p, a_suf_p = _scaled_amulet_pools(rtier)
            a_pre = [m for _, m in a_pre_p]
            a_suf = [m for _, m in a_suf_p]

            slot_mod_bundles: dict[str, list[tuple[str, list[str]]]] = {
                "Ring 1": [
                    ("dmg_spd", [*r_pre[:2], *r_suf[:1]]),
                    ("life_res", [r_pre[-3] if len(r_pre) >= 3 else r_pre[0], *r_suf[1:3]]),
                    ("mana_cast", [r_pre[-2] if len(r_pre) >= 2 else r_pre[0], r_suf[0], r_suf[-2] if len(r_suf) >= 2 else r_suf[0]]),
                ],
                "Ring 2": [
                    ("dmg_spd", [*r_pre[2:4], *r_suf[:1]]),
                    ("life_attr", [r_pre[-3] if len(r_pre) >= 3 else r_pre[0], *r_suf[2:4]]),
                ],
                "Amulet": [
                    ("crit_spell", [*a_pre[:1], *a_suf[:2]]),
                    ("def_spirit", [a_pre[1] if len(a_pre) > 1 else a_pre[0], a_pre[-1], a_suf[-1]]),
                    ("life_cast", [a_pre[-3] if len(a_pre) >= 3 else a_pre[0], a_suf[2] if len(a_suf) > 2 else a_suf[0]]),
                ],
            }
            for slot_nm, bundles in slot_mod_bundles.items():
                old_raw = base_items_by_slot.get(slot_nm, "")
                if not old_raw or not old_raw.strip().lower().startswith("rarity: rare"):
                    continue
                for b_tag, add_lines in bundles:
                    mut_raw = _mutate_rare_item_affix(old_raw, add_lines, bases_map)
                    if not mut_raw:
                        continue
                    ci = pdm._parse_raw_item(patch_data, slot_nm, mut_raw)
                    if ci is None:
                        continue
                    cid = next_id
                    next_id += 1
                    ffi_c = {"edit_id": cid, "repl_items": [ci]}
                    sk_ids = _skip_ids_for_slot(slot_nm)
                    if sk_ids:
                        ffi_c["skip_source_ids"] = sk_ids
                    cand = CoupledCandidate(
                        edit_id=cid,
                        kind="rare_affix",
                        label=f"affix:{slot_nm}:{b_tag}",
                        ffi_spec=ffi_c,
                        slot_items={slot_nm: mut_raw},
                        compiled_repl_items=[ci],
                    )
                    affix_rune_edits.append(cand)
                    _add_cand(cand)

        if enable_runes and rtier.lower() not in ("campaign", "early", "act"):
            pfx = "Greater " if rtier.lower() in ("endgame", "mid", "mid_game", "ssf") else ""
            armour_runes = [
                f"{pfx}Body Rune",
                f"{pfx}Mind Rune",
                f"{pfx}Storm Rune",
                f"{pfx}Glacial Rune",
                f"{pfx}Desert Rune",
                "Soul Core of Tacati",
                "Soul Core of Jiquani",
            ] if rtier.lower() == "endgame" else [f"{pfx}Body Rune", f"{pfx}Storm Rune", f"{pfx}Glacial Rune", f"{pfx}Desert Rune"]
            weapon_runes = [f"{pfx}Iron Rune", f"{pfx}Storm Rune", f"{pfx}Glacial Rune", f"{pfx}Desert Rune"]
            if rtier.lower() == "endgame":
                weapon_runes.append("Soul Core of Citaqualotl")

            for slot_nm in ("Weapon 1", "Body Armour", "Helmet"):
                old_raw = base_items_by_slot.get(slot_nm, "")
                if not old_raw or not old_raw.strip().lower().startswith("rarity: rare"):
                    continue
                rlist = weapon_runes if slot_nm == "Weapon 1" else armour_runes[:4]
                for rname in rlist:
                    mut_raw = _apply_rare_rune_to_raw(old_raw, rname)
                    ci = pdm._parse_raw_item(patch_data, slot_nm, mut_raw)
                    if ci is None or not ci.runes:
                        continue
                    cid = next_id
                    next_id += 1
                    ffi_c = {"edit_id": cid, "repl_items": [ci]}
                    sk_ids = _skip_ids_for_slot(slot_nm)
                    if sk_ids:
                        ffi_c["skip_source_ids"] = sk_ids
                    cand = CoupledCandidate(
                        edit_id=cid,
                        kind="rune",
                        label=f"rune:{slot_nm}={rname}",
                        ffi_spec=ffi_c,
                        slot_items={slot_nm: mut_raw},
                        compiled_repl_items=[ci],
                    )
                    affix_rune_edits.append(cand)
                    _add_cand(cand)

    # ------------------------------------------------------------------
    # 5. Amulet Anoint Candidates (0 Lua calls!)
    # ------------------------------------------------------------------
    anoint_edits: list[CoupledCandidate] = []
    if enable_anoints and "Amulet" in base_items_by_slot:
        am_raw = base_items_by_slot["Amulet"]
        is_corrupted = any(ln.strip().lower() == "corrupted" for ln in am_raw.splitlines())
        if not is_corrupted:
            m_an = _ANOINT_LINE_RE.search(am_raw)
            cur_an_name = m_an.group(1).strip() if m_an else ""
            cur_an_nid = patch_data.lookup_node_by_name(cur_an_name) if cur_an_name else -1
            kws = _keywords_for_skill(
                gem, weapon_type, defense_profile, offense_profile=offense_profile, stat_axis=stat_axis
            )
            alloc_nots_low = {
                str((game_data.nodes.get(n) or {}).get("name") or "").strip().lower()
                for n in all_base_nodes
            }
            kws_low_an = [(str(k).lower(), float(w)) for k, w in kws]
            an_scored: list[tuple[float, int, str]] = []
            for nid, nm, st_low, bypasses_es in _get_static_anoint_nodes(game_data):
                if nm.lower() in alloc_nots_low or nm.lower() == cur_an_name.lower():
                    continue
                if is_ci and bypasses_es:
                    continue
                sc = sum(w_kw for kw, w_kw in kws_low_an if kw in st_low)
                if sc > 0.25:
                    an_scored.append((sc, nid, nm))
            an_scored.sort(key=lambda x: -x[0])
            for _sc, anid, aname in an_scored[:10]:
                new_am_raw = _set_raw_item_anoint(am_raw, aname)
                rem_an = [cur_an_nid] if (cur_an_nid >= 0 and cur_an_nid not in base_main_set) else []
                cid = next_id
                next_id += 1
                cand = CoupledCandidate(
                    edit_id=cid,
                    kind="anoint",
                    label=f"anoint:{aname}",
                    ffi_spec={"edit_id": cid, "add_nodes": [anid], "rem_nodes": rem_an},
                    added_nodes=[],  # Anoint is on Amulet item, NOT allocated as a passive tree point!
                    removed_nodes=[],
                    slot_items={"Amulet": new_am_raw},
                    anoint_notable=aname,
                )
                anoint_edits.append(cand)
                _add_cand(cand)

    # ------------------------------------------------------------------
    # 6. Defense Profile Swap Candidates (optional)
    # ------------------------------------------------------------------
    if enable_defense_profiles and gear is not None:
        from .gear import synthesize_gear_plan

        alt_dps = [p for p in ("evasion_es", "es_hybrid", "life_armour", "life_evasion") if p != defense_profile]
        rng.shuffle(alt_dps)
        for alt_dp in alt_dps[:2]:
            try:
                alt_gear = synthesize_gear_plan(
                    game_data,
                    gem,
                    tier_name=eff_tier.rare_tier,
                    char_level=int(eff_tier.character_level),
                    economy=economy,
                    max_divines=remaining_divines,
                    ascendancy_name=asc.name,
                    defense_profile_override=alt_dp,
                    offense_profile_override=offense_profile,
                    weapon_type_override=weapon_type,
                    stat_axis=stat_axis,
                )
            except Exception:
                continue
            repl_cis: list[Any] = []
            slot_map: dict[str, str] = {}
            for it in alt_gear.items:
                sl = str(it.get("slot") or "")
                rw = str(it.get("raw") or "")
                if sl in _ARMOUR_RUNE_SLOTS and rw:
                    ci = pdm._parse_raw_item(patch_data, sl, rw)
                    if ci is not None:
                        repl_cis.append(ci)
                        slot_map[sl] = rw
            if repl_cis:
                cid = next_id
                next_id += 1
                cand = CoupledCandidate(
                    edit_id=cid,
                    kind="defense_profile",
                    label=f"def:{alt_dp}",
                    ffi_spec={"edit_id": cid, "repl_items": repl_cis},
                    slot_items=slot_map,
                    defense_profile=alt_dp,
                    compiled_repl_items=repl_cis,
                )
                _add_cand(cand)

    # ------------------------------------------------------------------
    # 7. Coupled Multi-Layer Combinations (Tree x Supports x Uniques/Affixes/Anoints)
    # ------------------------------------------------------------------
    top_trees = tree_edits[:8]
    top_sups = support_edits[:6]
    top_gear_edits = [*unique_edits[:5], *affix_rune_edits[:4], *anoint_edits[:4]]

    for te in top_trees:
        if len(candidates) >= int(max_candidates):
            break
        for se in top_sups:
            if len(candidates) >= int(max_candidates):
                break
            if se.extra_divines > remaining_divines + 1e-6:
                continue
            cid = next_id
            next_id += 1
            ffi_c = {
                "edit_id": cid,
                "add_nodes": list(te.ffi_spec.get("add_nodes") or ()),
                "rem_nodes": list(te.ffi_spec.get("rem_nodes") or ()),
                "repl_supports": list(se.compiled_repl_supports),
            }
            _add_cand(
                CoupledCandidate(
                    edit_id=cid,
                    kind="coupled",
                    label=f"{te.label}+{se.label}",
                    ffi_spec=ffi_c,
                    added_nodes=list(te.added_nodes),
                    removed_nodes=list(te.removed_nodes),
                    replace_main_nodes=list(te.replace_main_nodes) if te.replace_main_nodes else None,
                    support_names=list(se.support_names) if se.support_names else None,
                    extra_divines=se.extra_divines,
                    compiled_repl_supports=list(se.compiled_repl_supports),
                )
            )

    for te in top_trees[:5]:
        if len(candidates) >= int(max_candidates):
            break
        for ge in top_gear_edits:
            if len(candidates) >= int(max_candidates):
                break
            if ge.extra_divines > remaining_divines + 1e-6:
                continue
            cid = next_id
            next_id += 1
            add_n = list(dict.fromkeys([*(te.ffi_spec.get("add_nodes") or ()), *(ge.ffi_spec.get("add_nodes") or ())]))
            rem_n = list(dict.fromkeys([*(te.ffi_spec.get("rem_nodes") or ()), *(ge.ffi_spec.get("rem_nodes") or ())]))
            ffi_c = {"edit_id": cid, "add_nodes": add_n, "rem_nodes": rem_n}
            if ge.compiled_repl_items:
                ffi_c["repl_items"] = list(ge.compiled_repl_items)
            if ge.ffi_spec.get("skip_source_ids"):
                ffi_c["skip_source_ids"] = list(ge.ffi_spec["skip_source_ids"])
            _add_cand(
                CoupledCandidate(
                    edit_id=cid,
                    kind="coupled",
                    label=f"{te.label}+{ge.label}",
                    ffi_spec=ffi_c,
                    added_nodes=list(te.added_nodes),
                    removed_nodes=list(te.removed_nodes),
                    replace_main_nodes=list(te.replace_main_nodes) if te.replace_main_nodes else None,
                    slot_items=dict(ge.slot_items),
                    uniques_delta=dict(ge.uniques_delta),
                    anoint_notable=ge.anoint_notable,
                    extra_divines=ge.extra_divines,
                    compiled_repl_items=list(ge.compiled_repl_items),
                )
            )

    # Also couple top_sups x top_gear_edits (support + unique/anoint/affix)
    for se in top_sups[:4]:
        if len(candidates) >= int(max_candidates):
            break
        for ge in top_gear_edits[:6]:
            if len(candidates) >= int(max_candidates):
                break
            tot_div = se.extra_divines + ge.extra_divines
            if not bool(getattr(eff_tier, "is_ssf", False)) and tot_div > remaining_divines + 1e-6:
                continue
            cid = next_id
            next_id += 1
            ffi_c = {"edit_id": cid, "repl_supports": list(se.compiled_repl_supports)}
            if ge.ffi_spec.get("add_nodes"):
                ffi_c["add_nodes"] = list(ge.ffi_spec["add_nodes"])
            if ge.ffi_spec.get("rem_nodes"):
                ffi_c["rem_nodes"] = list(ge.ffi_spec["rem_nodes"])
            if ge.compiled_repl_items:
                ffi_c["repl_items"] = list(ge.compiled_repl_items)
            if ge.ffi_spec.get("skip_source_ids"):
                ffi_c["skip_source_ids"] = list(ge.ffi_spec["skip_source_ids"])
            _add_cand(
                CoupledCandidate(
                    edit_id=cid,
                    kind="coupled",
                    label=f"{se.label}+{ge.label}",
                    ffi_spec=ffi_c,
                    support_names=list(se.support_names) if se.support_names else None,
                    slot_items=dict(ge.slot_items),
                    uniques_delta=dict(ge.uniques_delta),
                    anoint_notable=ge.anoint_notable,
                    extra_divines=tot_div,
                    compiled_repl_items=list(ge.compiled_repl_items),
                    compiled_repl_supports=list(se.compiled_repl_supports),
                )
            )

    by_id = {c.edit_id: c for c in candidates}
    return CoupledSearchSpace(
        base_spec=dict(base_spec),
        base_compiled=base_compiled,
        base_main_nodes=base_main_nodes,
        base_asc_nodes=base_asc_nodes,
        base_support_names=base_sup_names,
        candidates=candidates,
        by_edit_id=by_id,
        verified_rules=rules,
        verified_meta=vmeta,
        frozen_exotic_dps=float(frozen_exotic_dps or 0.0),
    )


def apply_candidate_to_compiled_spec(base_compiled: Any, cand: CoupledCandidate) -> Any:
    """Apply a `CoupledCandidate` directly onto `CompiledBuildSpec` in microseconds (0 Lua!).

    Used by `batch_trainer.py` to pack thousands of coupled candidates across 64..512 archetypes
    into ONE single `assemble_and_eval_batch` Rust call + ONE single RTX 5070 Ti CUDA launch!
    """
    from . import patch_data as pdm

    if cand.edit_id == 0:
        return base_compiled

    ffi = cand.ffi_spec
    nodes = list(base_compiled.nodes)
    rem_n = ffi.get("rem_nodes")
    if rem_n:
        rem_set = set(int(x) for x in rem_n)
        nodes = [n for n in nodes if n not in rem_set]
    add_n = ffi.get("add_nodes")
    if add_n:
        seen = set(nodes)
        for nid in add_n:
            ni = int(nid)
            if ni not in seen:
                nodes.append(ni)
                seen.add(ni)

    items = list(base_compiled.items)
    if cand.compiled_repl_items:
        repl_slots = {int(ci.slot) for ci in cand.compiled_repl_items if int(ci.slot) != 0}
        items = [it for it in items if int(it.slot) not in repl_slots]
        items.extend(cand.compiled_repl_items)

    supports = list(cand.compiled_repl_supports) if cand.compiled_repl_supports else list(base_compiled.supports)

    return pdm.CompiledBuildSpec(
        class_id=base_compiled.class_id,
        character_level=base_compiled.character_level,
        main_gem_idx=base_compiled.main_gem_idx,
        main_gem_level=base_compiled.main_gem_level,
        main_gem_quality=base_compiled.main_gem_quality,
        main_minion_idx=base_compiled.main_minion_idx,
        main_active_count=base_compiled.main_active_count,
        extra_full_dps_groups=list(base_compiled.extra_full_dps_groups),
        nodes=nodes,
        attribute_choices=list(base_compiled.attribute_choices),
        items=items,
        supports=supports,
        conditions=list(base_compiled.conditions),
        enemy_conditions=list(base_compiled.enemy_conditions),
        multipliers=list(base_compiled.multipliers),
        enemy_level=base_compiled.enemy_level,
        enemy_is_pinnacle=base_compiled.enemy_is_pinnacle,
        include_default_quests=base_compiled.include_default_quests,
        resistance_penalty=base_compiled.resistance_penalty,
        label=cand.label,
    )


# =========================================================================
# Materialization & Legality Checks (Tier C Prep)
# =========================================================================


def _connected_tree_nodes(
    game_data: Any,
    root_id: int,
    asc_name: str,
    asc_nodes: Sequence[int],
    main_nodes: Sequence[int],
    max_passives: int,
) -> list[int]:
    """Ensure `main_nodes` is 100% connected from `root_id` and <= `max_passives`."""
    g = game_data.main_graph_for(asc_name, list(asc_nodes), extra_nodes=list(main_nodes))
    want = {int(n) for n in main_nodes if int(n) != int(root_id)}
    if int(root_id) not in g:
        return [int(n) for n in main_nodes][: int(max_passives)]
    visited = {int(root_id)}
    queue = [int(root_id)]
    ordered: list[int] = []
    while queue and len(ordered) < int(max_passives):
        u = queue.pop(0)
        for nb in g.neighbors(u):
            ni = int(nb)
            if ni in want and ni not in visited:
                visited.add(ni)
                ordered.append(ni)
                queue.append(ni)
    return ordered


def materialize_funnel_winner(
    space: CoupledSearchSpace,
    winner: CoupledCandidate,
    *,
    game_data: Any,
    economy: Any,
    cls: Any,
    asc: Any,
    gem: Any,
    gear: Any,
    supports: Sequence[Any],
    tier: Any,
    max_passives: int,
    eff_max_div: float,
    stat_axis: str = "",
) -> dict[str, Any]:
    """Materialize a winning `CoupledCandidate` into legal PoB2 `(spec, gear, main_nodes, asc_nodes, attr_choices, supports)`."""
    from .data_extractor import support_family_keys
    from .economy import equipped_lineage_cost

    new_gear = copy.deepcopy(gear)
    new_spec = copy.deepcopy(space.base_spec)

    # 1. Tree nodes (enforce exact connectivity + point budget)
    if winner.replace_main_nodes is not None:
        raw_main = list(winner.replace_main_nodes)
    else:
        rem_set = set(int(x) for x in winner.removed_nodes)
        raw_main = [n for n in space.base_main_nodes if n not in rem_set]
        seen = set(raw_main)
        for nid in winner.added_nodes:
            ni = int(nid)
            if ni not in seen and ni != int(cls.start_node_id):
                raw_main.append(ni)
                seen.add(ni)
    new_main_nodes = _connected_tree_nodes(
        game_data, int(cls.start_node_id), asc.name, space.base_asc_nodes, raw_main, int(max_passives)
    )
    new_asc_nodes = list(space.base_asc_nodes)
    new_all_nodes = list(dict.fromkeys([*new_main_nodes, *new_asc_nodes]))
    new_attr_choices = _default_attr_choices_for_nodes(
        game_data, cls, gem, new_main_nodes, existing=new_spec.get("attributeChoices"), stat_axis=stat_axis
    )
    new_spec["nodes"] = new_all_nodes
    new_spec["attributeChoices"] = new_attr_choices

    # 2. Supports (enforce max sockets, family uniqueness, no duplicate lineages)
    new_supports = list(supports)
    if winner.support_names is not None:
        cand_objs: list[Any] = []
        used_fams: set[str] = set()
        used_names: set[str] = set()
        for sn in winner.support_names:
            so = game_data.support_gems_by_name.get(sn) or game_data.gems_by_name.get(sn)
            if so is None or not getattr(so, "is_support", False):
                continue
            if sn.lower() in used_names:
                continue
            fams = support_family_keys(so)
            if fams & used_fams:
                continue
            if not game_data.can_support_gem(gem, so):
                continue
            cand_objs.append(so)
            used_names.add(sn.lower())
            used_fams.update(fams)
            if len(cand_objs) >= int(tier.support_slots):
                break
        if cand_objs:
            new_supports = cand_objs
            main_idx = max(0, int(new_spec.get("mainSocketGroup") or 1) - 1)
            skills_l = new_spec.get("skills") or []
            if main_idx < len(skills_l) and skills_l[main_idx].get("gems"):
                active_g = skills_l[main_idx]["gems"][0]
                skills_l[main_idx]["gems"] = [
                    active_g,
                    *[
                        {
                            "id": s.id,
                            "name": s.name,
                            "level": 1,
                            "quality": 0,
                        }
                        for s in new_supports
                    ],
                ]

    # 3. Items, Uniques, Rare Affixes, Runes, Anoint, Defense Profile (enforce budget & no dup uniques!)
    if winner.defense_profile:
        new_gear.defense_profile = winner.defense_profile

    if winner.slot_items:
        existing_u_by_slot = {
            str(u.get("slot") or ""): dict(u)
            for u in (getattr(new_gear, "equipped_uniques", None) or ())
            if isinstance(u, Mapping)
        }
        existing_u_names_other = lambda sl: {
            str(u.get("name") or "").strip().lower()
            for s_k, u in existing_u_by_slot.items()
            if s_k != sl
        }
        items_by_slot = {str(it.get("slot") or ""): dict(it) for it in (new_spec.get("items") or ()) if it.get("slot")}
        for sl, raw_txt in winner.slot_items.items():
            if not raw_txt:
                continue
            u_info = winner.uniques_delta.get(sl)
            if u_info is not None:
                uname_low = str(u_info.get("name") or "").strip().lower()
                if uname_low in existing_u_names_other(sl):
                    continue  # Never allow duplicate unique name!
                prev_u_price = float(existing_u_by_slot.get(sl, {}).get("divines", 0.0) or 0.0)
                new_u_price = float(u_info.get("divines", 0.0) or 0.0)
                if not bool(getattr(tier, "is_ssf", False)):
                    projected_div = float(new_gear.estimated_divines) - prev_u_price + new_u_price
                    if projected_div > float(eff_max_div) + 1e-4:
                        continue  # Strictly enforce budget cap!
                    new_gear.estimated_divines = round(max(0.0, projected_div), 6)
                existing_u_by_slot[sl] = dict(u_info)
            items_by_slot[sl] = {"slot": sl, "raw": raw_txt}
        new_spec["items"] = list(items_by_slot.values())
        new_gear.items = list(items_by_slot.values())
        new_gear.equipped_uniques = list(existing_u_by_slot.values())

    if winner.anoint_notable:
        # Never duplicate a notable already allocated on the passive tree!
        alloc_nots_low = {
            str((game_data.nodes.get(n) or {}).get("name") or "").strip().lower()
            for n in new_all_nodes
        }
        if winner.anoint_notable.strip().lower() not in alloc_nots_low:
            new_gear.anoint_notable = winner.anoint_notable
            for it in new_spec.get("items") or ():
                if str(it.get("slot") or "") == "Amulet" and it.get("raw"):
                    it["raw"] = _set_raw_item_anoint(str(it["raw"]), winner.anoint_notable)
            new_gear.items = list(new_spec.get("items") or new_gear.items)

    # Final budget guard including lineage supports
    if not bool(getattr(tier, "is_ssf", False)) and economy is not None:
        lin_cost = equipped_lineage_cost(game_data, new_spec, economy)
        if float(new_gear.estimated_divines) + lin_cost > float(eff_max_div) + 1e-4:
            # Revert to base supports if lineage pushed over budget
            new_supports = list(supports)
            new_spec["skills"] = copy.deepcopy(space.base_spec.get("skills") or ())

    return {
        "spec": new_spec,
        "gear": new_gear,
        "main_nodes": new_main_nodes,
        "asc_nodes": new_asc_nodes,
        "all_nodes": new_all_nodes,
        "attribute_choices": new_attr_choices,
        "supports": new_supports,
    }


# =========================================================================
# Core 3-Tier Funnel Runner (Tier A -> Tier B -> Archive-Gated Tier C)
# =========================================================================


@dataclass
class FunnelResult:
    """Complete result & telemetry of `run_three_tier_funnel`."""

    backend: str
    used_gpu: bool
    tier_a_candidates: int
    tier_a_valid: int
    tier_b_reranked: int
    n_exotic_frozen: int
    needs_oracle: bool
    tier_a_ms: float
    tier_b_ms: float
    tier_c_ms: float
    total_ms: float
    base_tier_b: float
    incumbent_tier_b: float | None
    winner_tier_b: float
    winner_candidate: CoupledCandidate
    ranked_top_k: list[dict[str, Any]]
    should_certify: bool
    gate_reason: str
    skipped_by_gate: bool
    certified: bool = False
    xml_roundtrip_ok: bool | None = None
    max_xml_drift_pct: float = 0.0
    materialized: dict[str, Any] | None = None

    def telemetry_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "used_gpu": bool(self.used_gpu),
            "tier_a_candidates": int(self.tier_a_candidates),
            "tier_a_valid": int(self.tier_a_valid),
            "tier_b_reranked": int(self.tier_b_reranked),
            "n_exotic_frozen": int(self.n_exotic_frozen),
            "needs_oracle": bool(self.needs_oracle),
            "tier_a_ms": round(float(self.tier_a_ms), 2),
            "tier_b_ms": round(float(self.tier_b_ms), 2),
            "tier_c_ms": round(float(self.tier_c_ms), 2),
            "total_ms": round(float(self.total_ms), 2),
            "base_tier_b": round(float(self.base_tier_b), 3),
            "incumbent_tier_b": round(float(self.incumbent_tier_b), 3) if self.incumbent_tier_b is not None else None,
            "winner_tier_b": round(float(self.winner_tier_b), 3),
            "winner_edit_id": int(self.winner_candidate.edit_id),
            "winner_label": str(self.winner_candidate.label),
            "skipped_by_gate": bool(self.skipped_by_gate),
            "gate_reason": str(self.gate_reason),
            "certified": bool(self.certified),
            "xml_roundtrip_ok": self.xml_roundtrip_ok,
            "max_xml_drift_pct": round(float(self.max_xml_drift_pct), 6),
        }


def run_three_tier_funnel(
    patch_data: Any,
    space: CoupledSearchSpace,
    *,
    backend: str = "rust-native",
    playstyle: str = "balanced",
    top_k_tier_b: int = DEFAULT_TOP_K_TIER_B,
    tier_b_boss_runs: int = DEFAULT_TIER_B_BOSS_RUNS,
    tier_b_map_runs: int = DEFAULT_TIER_B_MAP_RUNS,
    seed: int = DEFAULT_TIER_B_SEED,
    n_threads: int = 0,
    incumbent_tier_b: float | None = None,
    gate_margin: float = DEFAULT_GATE_MARGIN,
    force_certify: bool = False,
    is_calibration_probe: bool = False,
    hc_needs_pass: bool = False,
    gpu_session: Any | None = None,
    gpu_n_trials: int = 512,
) -> FunnelResult:
    """Execute Tier A (Zero-Lua Rust/GPU) -> Tier B (Bit-Exact MT19937) -> Same-Scale Archive Gate!

    Caller runs Tier C live LuaJIT PoB2 certification ONLY when `result.should_certify` is True.
    """
    t0 = time.perf_counter()
    eff_backend, use_gpu = resolve_funnel_backend(backend)
    ps_norm = normalize_playstyle(playstyle)
    sess = gpu_session if (use_gpu and gpu_session is not None) else (get_shared_gpu_session() if use_gpu else None)
    if use_gpu and sess is None:
        eff_backend, use_gpu = "rust-native", False

    out = na.funnel_screen_and_rerank(
        patch_data,
        space.base_compiled,
        space.ffi_candidates(),
        verified_rules=space.verified_rules,
        base_verified_meta=space.verified_meta,
        frozen_exotic_dps=space.frozen_exotic_dps,
        playstyle=ps_norm,
        top_k_tier_b=max(1, min(int(top_k_tier_b), len(space.candidates))),
        tier_b_boss_runs=int(tier_b_boss_runs),
        tier_b_map_runs=int(tier_b_map_runs),
        seed=int(seed),
        n_threads=int(n_threads),
        use_gpu_tier_a=use_gpu,
        gpu_session=sess,
        gpu_n_trials=int(gpu_n_trials),
    )
    summ = out.get("summary") or {}
    ranked = list(out.get("ranked") or ())
    base_tb = float((summ.get("base_tier_b") or {}).get("tier_b_fitness", -1e9))

    if ranked:
        top = ranked[0]
        win_id = int(top["edit_id"])
        winner_cand = space.by_edit_id.get(win_id, space.candidates[0])
        winner_tb = float((top.get("tier_b") or {}).get("tier_b_fitness", base_tb))
        needs_oracle = bool((top.get("tier_b") or {}).get("needs_oracle", False))
    else:
        winner_cand = space.candidates[0]
        winner_tb = base_tb
        needs_oracle = bool((summ.get("base_tier_b") or {}).get("needs_oracle", False))

    do_cert, gate_reason = FunnelIncumbentCache.should_certify(
        winner_tb,
        incumbent_tier_b,
        gate_margin=gate_margin,
        force_certify=force_certify,
        is_calibration_probe=is_calibration_probe,
        hc_needs_pass=hc_needs_pass,
    )
    total_ms = (time.perf_counter() - t0) * 1000.0
    return FunnelResult(
        backend="gpu-megabatch" if bool(summ.get("used_gpu_tier_a")) else eff_backend,
        used_gpu=bool(summ.get("used_gpu_tier_a")),
        tier_a_candidates=int(summ.get("n_candidates", len(space.candidates))),
        tier_a_valid=int(summ.get("n_tier_a_valid", 0)),
        tier_b_reranked=int(summ.get("n_tier_b_reranked", len(ranked))),
        n_exotic_frozen=int(summ.get("n_exotic_frozen", 0)),
        needs_oracle=needs_oracle,
        tier_a_ms=float(summ.get("tier_a_ms", 0.0)),
        tier_b_ms=float(summ.get("tier_b_ms", 0.0)),
        tier_c_ms=0.0,
        total_ms=total_ms,
        base_tier_b=base_tb,
        incumbent_tier_b=incumbent_tier_b,
        winner_tier_b=winner_tb,
        winner_candidate=winner_cand,
        ranked_top_k=ranked,
        should_certify=do_cert,
        gate_reason=gate_reason,
        skipped_by_gate=not do_cert,
    )


# =========================================================================
# Single-Build XML Fast Path Helpers (`pob_optimizer.py` Stage 2.3)
# =========================================================================


def xml_to_funnel_spec(
    xml_text: str,
    parsed: Mapping[str, Any],
    game_data: Any,
    cls: Any,
    asc: Any,
    main_gem: Any,
    char_level: int,
) -> dict[str, Any]:
    """Convert an imported PoB2 XML directly into a zero-Lua funnel spec dict (0 Lua calls!)."""
    root = ET.fromstring(xml_text)

    # Items in active ItemSet
    items_list: list[dict[str, str]] = []
    items_el = root.find("Items")
    if items_el is not None:
        active_iset = items_el.attrib.get("activeItemSet", "1")
        isets = items_el.findall("ItemSet")
        chosen_iset = next((s for s in isets if s.attrib.get("id") == active_iset), isets[0] if isets else None)
        slot_els = chosen_iset.findall("Slot") if chosen_iset is not None else items_el.findall("Slot")
        items_by_id = {str(el.attrib.get("id") or ""): (el.text or "") for el in items_el.findall("Item")}
        for sl in slot_els:
            sname = str(sl.attrib.get("name") or "").strip()
            iid = str(sl.attrib.get("itemId") or "").strip()
            if not sname or not iid or iid == "0":
                continue
            raw_txt = items_by_id.get(iid, "")
            if raw_txt.strip():
                items_list.append({"slot": sname, "raw": raw_txt.strip()})

    # Skills
    skills_list: list[dict[str, Any]] = []
    for grp in parsed.get("skill_groups") or ():
        gems_out: list[dict[str, Any]] = []
        for g in grp.findall("Gem"):
            gname = str(g.attrib.get("nameSpec") or "").strip()
            gid = str(g.attrib.get("gemId") or "").strip()
            if not gname and not gid:
                continue
            try:
                lvl = int(g.attrib.get("level") or 20)
            except ValueError:
                lvl = 20
            try:
                qual = int(g.attrib.get("quality") or 0)
            except ValueError:
                qual = 0
            try:
                cnt = int(g.attrib.get("count") or 1)
            except ValueError:
                cnt = 1
            gd_item: dict[str, Any] = {
                "name": gname,
                "id": gid or None,
                "level": lvl,
                "quality": qual,
                "count": max(1, cnt),
                "enabled": str(g.attrib.get("enabled", "true")).lower() != "false",
            }
            minion = str(g.attrib.get("skillMinion") or "").strip()
            if minion and minion.lower() != "nil":
                gd_item["skillMinion"] = minion
            gems_out.append(gd_item)
        try:
            mas = int(grp.attrib.get("mainActiveSkill") or 1)
        except (ValueError, TypeError):
            mas = 1
        skills_list.append({
            "label": str(grp.attrib.get("label") or ""),
            "enabled": str(grp.attrib.get("enabled", "true")).lower() != "false",
            "includeInFullDPS": str(grp.attrib.get("includeInFullDPS", "false")).lower() == "true",
            "mainActiveSkill": max(1, mas),
            "gems": gems_out,
        })

    # Config inputs
    cfg: dict[str, Any] = dict(HONEST_BOSS_CONFIG)
    cfg_el = root.find("Config")
    if cfg_el is not None:
        aid = cfg_el.attrib.get("activeConfigSet", "1")
        csets = cfg_el.findall("ConfigSet")
        cset = next((cs for cs in csets if cs.attrib.get("id") == aid), csets[0] if csets else cfg_el)
        for inp in cset.findall("Input"):
            nm = str(inp.attrib.get("name") or "")
            if not nm:
                continue
            if "boolean" in inp.attrib:
                cfg[nm] = str(inp.attrib["boolean"]).lower() == "true"
            elif "number" in inp.attrib:
                try:
                    cfg[nm] = float(inp.attrib["number"])
                except ValueError:
                    pass
            elif "string" in inp.attrib:
                cfg[nm] = str(inp.attrib["string"])

    nodes = list(dict.fromkeys([*(parsed.get("active_main_nodes") or ()), *(parsed.get("asc_nodes") or ())]))
    return {
        "classId": int(cls.id),
        "ascendancyId": int(asc.id),
        "level": int(char_level),
        "nodes": nodes,
        "attributeChoices": dict(parsed.get("attribute_choices") or {}),
        "activeWeaponSet": int(parsed.get("active_weapon_set", 1) or 1),
        "mainSocketGroup": int(parsed.get("main_group_idx", 1) or 1),
        "skills": skills_list,
        "items": items_list,
        "config": cfg,
    }


def optimize_single_build_certified(
    worker: Any,
    game_data: Any,
    economy: Any,
    base_spec: Mapping[str, Any],
    *,
    cls: Any,
    asc: Any,
    gem: Any,
    gear: Any,
    supports: Sequence[Any],
    tier: Any,
    playstyle: str = "softcore",
    backend: str = "rust-native",
    max_passives: int = 115,
    remaining_divines: float | None = None,
    enable_uniques: bool = True,
    enable_tree: bool = True,
    enable_supports: bool = True,
    enable_affixes: bool = True,
    enable_runes: bool = True,
    enable_anoints: bool = True,
    max_candidates: int = 160,
    rng_seed: int = 42,
    patch_data: Any | None = None,
) -> dict[str, Any]:
    """Single-build certified optimization via 3-Tier Funnel + 1 live PoB2 XML certification (`0.00%` drift).

    Target latency: `< 500-1,000 ms` total certified wall time on warm PoBWorker!
    """
    from .pob_runtime import BuildStats, EvaluationResult
    from .scoring import score_evaluation

    t0 = time.perf_counter()
    pd = patch_data if patch_data is not None else get_shared_patch_data()
    if pd is None:
        raise RuntimeError("poe2_patch_data.bin unavailable")

    eff_div_cap = float(tier.max_divines) if remaining_divines is None else float(remaining_divines)
    rem_div = 0.0 if bool(getattr(tier, "is_ssf", False)) else max(0.0, eff_div_cap - float(getattr(gear, "estimated_divines", 0.0)))

    space = build_coupled_search_space(
        pd,
        game_data,
        economy,
        base_spec,
        cls=cls,
        asc=asc,
        gem=gem,
        gear=gear,
        tier=tier,
        playstyle=playstyle,
        max_passives=max_passives,
        remaining_divines=rem_div,
        enable_uniques=enable_uniques,
        enable_tree=enable_tree,
        enable_supports=enable_supports,
        enable_affixes=enable_affixes,
        enable_runes=enable_runes,
        enable_anoints=enable_anoints,
        max_candidates=max_candidates,
        rng_seed=rng_seed,
    )
    f_res = run_three_tier_funnel(
        pd,
        space,
        backend=backend,
        playstyle=playstyle,
        top_k_tier_b=16,
        tier_b_boss_runs=16,
        tier_b_map_runs=24,
        seed=rng_seed,
        force_certify=True,
    )

    t_c0 = time.perf_counter()
    mat = materialize_funnel_winner(
        space,
        f_res.winner_candidate,
        game_data=game_data,
        economy=economy,
        cls=cls,
        asc=asc,
        gem=gem,
        gear=gear,
        supports=supports,
        tier=tier,
        max_passives=max_passives,
        eff_max_div=eff_div_cap,
    )
    cert_spec = dict(mat["spec"])
    cert_spec["includeExports"] = True
    ev_cert = worker.evaluate_spec(cert_spec)
    xml_ok = False
    dps_drift_pct = 100.0
    ehp_drift_pct = 100.0
    if ev_cert.ok and ev_cert.pob_xml:
        raw_insp = worker.inspect_xml(ev_cert.pob_xml, include_group_witness=False)
        re_ev = EvaluationResult.from_raw(raw_insp)
        if re_ev.ok:
            xml_ok = True
            dps_drift_pct = abs(re_ev.stats.effective_dps - ev_cert.stats.effective_dps) / max(1.0, abs(re_ev.stats.effective_dps)) * 100.0
            ehp_drift_pct = abs(re_ev.stats.total_ehp - ev_cert.stats.total_ehp) / max(1.0, abs(re_ev.stats.total_ehp)) * 100.0
    tier_c_ms = (time.perf_counter() - t_c0) * 1000.0
    total_ms = (time.perf_counter() - t0) * 1000.0
    max_drift = max(dps_drift_pct, ehp_drift_pct) if xml_ok else 100.0
    sc = score_evaluation(ev_cert, tier, gem, mat["gear"].estimated_divines, playstyle=playstyle) if ev_cert.ok else None

    tel = f_res.telemetry_dict()
    tel.update({
        "tier_c_ms": round(tier_c_ms, 2),
        "total_certified_ms": round(total_ms, 2),
        "certified": bool(ev_cert.ok and xml_ok and max_drift <= 0.001),
        "xml_roundtrip_ok": bool(xml_ok),
        "max_xml_drift_pct": round(float(max_drift), 6),
    })
    return {
        "ok": bool(ev_cert.ok and xml_ok),
        "spec": cert_spec,
        "gear": mat["gear"],
        "supports": mat["supports"],
        "main_nodes": mat["main_nodes"],
        "evaluation": ev_cert,
        "score": sc,
        "pob_xml": ev_cert.pob_xml or "",
        "max_xml_drift_pct": round(float(max_drift), 6),
        "elapsed_ms": round(total_ms, 2),
        "rust_funnel": tel,
    }


def apply_funnel_winner_to_xml(
    xml_text: str,
    space: CoupledSearchSpace,
    winner: CoupledCandidate,
    *,
    game_data: Any,
    cls: Any,
    asc: Any,
    main_gem: Any,
    parsed: Mapping[str, Any],
    max_passives: int,
) -> str:
    """Apply a winning `CoupledCandidate` cleanly back onto an existing PoB2 XML preserving untouched elements!"""
    if winner.edit_id == 0:
        return xml_text

    root = ET.fromstring(xml_text)

    # 1. Passive tree & AttributeOverride updates
    tree_changed = bool(winner.replace_main_nodes is not None or winner.added_nodes or winner.removed_nodes)
    if tree_changed:
        if winner.replace_main_nodes is not None:
            raw_main = list(winner.replace_main_nodes)
        else:
            rem_set = set(int(x) for x in winner.removed_nodes)
            raw_main = [n for n in space.base_main_nodes if n not in rem_set]
            seen = set(raw_main)
            for nid in winner.added_nodes:
                ni = int(nid)
                if ni not in seen and ni != int(cls.start_node_id):
                    raw_main.append(ni)
                    seen.add(ni)
        new_main = _connected_tree_nodes(
            game_data, int(cls.start_node_id), asc.name, space.base_asc_nodes, raw_main, int(max_passives)
        )
        inactive_ws = [int(n) for n in (parsed.get("inactive_ws_nodes") or ())]
        final_all = list(dict.fromkeys([int(cls.start_node_id), *new_main, *space.base_asc_nodes, *inactive_ws]))
        new_attrs = _default_attr_choices_for_nodes(
            game_data, cls, main_gem, new_main, existing=parsed.get("attribute_choices")
        )

        tree_el = root.find("Tree")
        if tree_el is not None:
            specs = tree_el.findall("Spec")
            try:
                aspec_i = max(1, int(tree_el.attrib.get("activeSpec", "1"))) - 1
            except ValueError:
                aspec_i = 0
            spec_el = specs[aspec_i] if 0 <= aspec_i < len(specs) else (specs[0] if specs else None)
            if spec_el is not None:
                spec_el.attrib["nodes"] = ",".join(str(n) for n in final_all)
                ov_el = spec_el.find("Overrides")
                if ov_el is None:
                    ov_el = ET.SubElement(spec_el, "Overrides")
                attr_ov = ov_el.find("AttributeOverride")
                if attr_ov is None:
                    attr_ov = ET.SubElement(ov_el, "AttributeOverride")
                str_n = sorted(int(k) for k, v in new_attrs.items() if int(v) == 1)
                dex_n = sorted(int(k) for k, v in new_attrs.items() if int(v) == 2)
                int_n = sorted(int(k) for k, v in new_attrs.items() if int(v) == 3)
                attr_ov.attrib["strNodes"] = ",".join(str(x) for x in str_n)
                attr_ov.attrib["dexNodes"] = ",".join(str(x) for x in dex_n)
                attr_ov.attrib["intNodes"] = ",".join(str(x) for x in int_n)

    # 2. Support gem replacements on main socket group
    if winner.support_names is not None:
        skills_el = root.find("Skills")
        if skills_el is not None:
            active_set_id = skills_el.attrib.get("activeSkillSet", "1")
            skill_sets = skills_el.findall("SkillSet")
            chosen_set = next((ss for ss in skill_sets if ss.attrib.get("id") == active_set_id), skill_sets[0] if skill_sets else skills_el)
            s_groups = chosen_set.findall("Skill")
            m_idx = max(0, int(parsed.get("main_group_idx", 1) or 1) - 1)
            if 0 <= m_idx < len(s_groups):
                grp_el = s_groups[m_idx]
                gems_els = list(grp_el.findall("Gem"))
                low_main = str(getattr(main_gem, "name", "") or "").strip().lower()
                sup_els: list[ET.Element] = []
                for g_el in gems_els:
                    if str(g_el.attrib.get("enabled", "true")).lower() == "false":
                        continue
                    ns = str(g_el.attrib.get("nameSpec") or "").strip()
                    if ns.lower() == low_main:
                        continue
                    gi = game_data.support_gems_by_name.get(ns) or game_data.gems_by_name.get(ns)
                    if gi is None or gi.is_support:
                        sup_els.append(g_el)
                for pos_i, new_sn in enumerate(winner.support_names):
                    so = game_data.support_gems_by_name.get(new_sn) or game_data.gems_by_name.get(new_sn)
                    if so is None:
                        continue
                    if pos_i < len(sup_els):
                        el = sup_els[pos_i]
                        el.attrib["nameSpec"] = so.name
                        if so.id:
                            el.attrib["gemId"] = so.id
                        if so.granted_effect_id:
                            el.attrib["skillId"] = so.granted_effect_id
                    else:
                        g_attrs = {
                            "nameSpec": so.name,
                            "level": "1",
                            "quality": "0",
                            "enabled": "true",
                            "enableGlobal1": "true",
                            "enableGlobal2": "true",
                            "count": "1",
                        }
                        if so.id:
                            g_attrs["gemId"] = so.id
                        if so.granted_effect_id:
                            g_attrs["skillId"] = so.granted_effect_id
                        ET.SubElement(grp_el, "Gem", g_attrs)

    # 3. Item / Anoint / Unique / Rare Affix slot updates
    out_xml = ET.tostring(root, encoding="unicode")
    if winner.slot_items:
        from .pob_optimizer import _replace_xml_slot_item

        for sl_nm, raw_txt in winner.slot_items.items():
            if raw_txt:
                out_xml = _replace_xml_slot_item(out_xml, sl_nm, raw_txt)
    elif winner.anoint_notable:
        from .pob_optimizer import _extract_amulet_anoint, _replace_amulet_anoint_in_xml

        am_id, _ = _extract_amulet_anoint(out_xml)
        if am_id:
            out_xml = _replace_amulet_anoint_in_xml(out_xml, am_id, winner.anoint_notable)

    return out_xml
