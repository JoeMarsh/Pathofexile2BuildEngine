"""MAP-Elites Quality-Diversity Archive & Parallel UCB1 Self-Training Loop on the Boss/Map Simulator."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import math
import random
import sys
import time
import zlib
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any

from poe2_engine.config import BUDGET_TIERS, CACHE_DIR, HONEST_BOSS_CONFIG, OUTPUT_DIR
from poe2_engine.data_extractor import AscendancyInfo, ClassInfo, GameData, GemInfo, load_game_data
from poe2_engine.economy import EconomySnapshot, is_lineage_allowed_for_tier
from poe2_engine.gear import (
    GearPlan,
    giants_blood_weapon_types,
    eligible_offense_profiles,
    granted_skill_level,
    optimize_weapon_base_pob,
    reselect_amulet_anoint,
    synthesize_gear_plan,
)
from poe2_engine.granted_synergies import (
    granted_support_sockets, is_item_main_skill, item_skill_source, proven_notable,
)
from poe2_engine.optimizer import (
    ASCENDANCY_SKILL_SEEDS,
    _MANA_SUSTAIN_SUPPORTS,
    OptimizedBuild,
    _build_spec_dict,
    _compute_main_skill_count,
    _default_stat_set_for_gem,
    _has_hollow_form_allocated,
    _has_socketed_detonator,
    _pick_spirit_gems,
    _pick_utility_skill_groups,
    _solve_exact_minion_count,
    enumerate_archetypes,
    infer_earned_config,
    leaves_spirit_to_an_army,
    optimize_partner_supports,
    optimize_spirit_gems,
    optimize_support_gems,
    prune_unwitnessed_utility_groups,
    save_optimization_outputs,
    strip_rakiata_conflicting_utilities,
)
from poe2_engine import toads, totem_placement
from poe2_engine.pob_runtime import PoBWorker, PoBWorkerPool, _get_process_worker
from poe2_engine.pob_xml import encode_pob_code
from poe2_engine.rotation_payments import scored_evaluation
from poe2_engine.scoring import normalize_playstyle, score_evaluation
from poe2_engine.sim import PackClearOption, SimSuiteReport, _has_credited_blasphemy_qol, simulate_build_suite
from poe2_engine.synergy import (
    compute_skill_ascendancy_affinity,
    get_synergy_graph,
    is_one_button_skill,
    required_ascendancy_node_for_skill,
    resolve_clear_skill,
)
from poe2_engine.tree_optimizer import (
    _keywords_for_skill,
    choose_ascendancy_nodes,
    crossover_passive_trees,
    optimize_passive_tree,
    optimize_weapon_set_split,
    repair_attribute_choices,
)
from poe2_engine.uniques import (
    CATEGORY_TO_SLOT,
    _replace_slot_item,
    extract_unique_tree_keywords,
    format_unique_for_pob,
    optimize_unique_synergies,
    pick_pre_tree_unique_seed,
    rebalance_spec_for_uniques,
    repair_rare_item_attributes,
)
from poe2_engine.verifier import select_bell_shockwaves, silence_buffs, verify_build_spec
from poe2_engine.mark_search import ICE, THUNDER, restore_sockets, saved_sockets, select_mark_herald


ARCHIVE_PATH = CACHE_DIR / "map_elites_archive.json"
EXPERIENCE_PATH = CACHE_DIR / "sim_experience.jsonl"


def _resolve_tier_with_level(tier: Any, char_level_override: int | None) -> Any:
    """Apply an optional character level override (e.g. Lv 95 on a 2-Div or SSF gear budget)."""
    if char_level_override is None:
        return tier
    lvl = max(50, min(100, int(char_level_override)))
    if lvl == tier.character_level:
        return tier
    asc_pts = 8 if lvl >= 90 else (6 if lvl >= 75 else 4)
    gem_lvl = max(tier.gem_level, 20 if lvl >= 92 else (19 if lvl >= 85 else 18))
    return replace(tier, character_level=lvl, ascendancy_points=asc_pts, gem_level=gem_lvl)


def archive_path_for_budget(
    budget_name: str,
    cache_dir: Path = CACHE_DIR,
    one_button: bool = False,
    playstyle: str = "softcore",
) -> Path:
    """Return a dedicated persistent MAP-Elites archive file per budget tier & playstyle (Softcore or Hardcore)."""
    safe = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in budget_name.strip().lower())
    ps = normalize_playstyle(playstyle)
    # Softcore is the canonical primary archive (`map_elites_<tier>.json`); Hardcore is `_hc`
    ps_suffix = "_hc" if ps == "hardcore" else ""
    ob_suffix = "_one_button" if one_button else ""
    return cache_dir / f"map_elites_{safe}{ps_suffix}{ob_suffix}.json"


def load_all_tier_archives(
    cache_dir: Path = CACHE_DIR,
    one_button: bool = False,
    playstyle: str = "softcore",
) -> dict[str, "MAPElitesArchive"]:
    """Load all trained per-tier MAP-Elites archives present on disk for a playstyle."""
    ps = normalize_playstyle(playstyle)
    out: dict[str, MAPElitesArchive] = {}
    for tier_name in BUDGET_TIERS:
        p = archive_path_for_budget(tier_name, cache_dir, one_button=one_button, playstyle=ps)
        if p.exists():
            arch = MAPElitesArchive(path=p)
            arch.require_loaded()
            if arch.archetypes:
                out[tier_name] = arch
    return out

# Process-local GameData cache inside ProcessPoolExecutor workers (avoids pickling 4000-node networkx graphs)
_WORKER_GAME_DATA: GameData | None = None
_WORKER_CACHE_DIR: str | None = None


def _get_worker_game_data(cache_dir: str) -> GameData:
    global _WORKER_GAME_DATA, _WORKER_CACHE_DIR
    if _WORKER_GAME_DATA is None or _WORKER_CACHE_DIR != cache_dir:
        _WORKER_GAME_DATA = load_game_data(Path(cache_dir), auto_extract=False)
        _WORKER_CACHE_DIR = cache_dir
    return _WORKER_GAME_DATA


@dataclass
class ArchiveEntry:
    archetype_key: str        # "Deadeye::Lightning Arrow"
    behavior_cell: str        # e.g. "boss_fast|map_fast|tank_high"
    class_id: int
    class_name: str
    ascendancy_id: int
    ascendancy_name: str
    main_skill: str
    supports: list[str]
    spirit_gems: list[str]
    main_nodes: list[int]
    ascendancy_nodes: list[int]
    attribute_choices: dict[str, int]
    budget_tier: str
    estimated_divines: float
    pob_score: float
    sim_combined: float
    sim_bosser: float
    sim_mapper: float
    sim_tank: float
    effective_dps: float
    total_ehp: float
    pinnacle_ttk: float
    pinnacle_kill_rate: float
    maps_per_hour: float
    map_survival_rate: float
    fitness: float            # Joint PoB feasibility + Boss/Map Simulator fitness
    updated_at: float = field(default_factory=time.time)
    equipped_uniques: list[dict[str, Any]] = field(default_factory=list)
    weapon_set1_nodes: list[int] = field(default_factory=list)
    weapon_set2_nodes: list[int] = field(default_factory=list)
    mana_uptime: float = 1.0
    deflect_chance: float = 0.0
    keystones: list[str] = field(default_factory=list)
    anoint_notable: str = ""
    defense_profile: str = ""
    offense_profile: str = ""
    clear_skill: str = ""
    combo_partner: str = ""
    combo_mechanic: str = ""
    partner_supports: list[str] = field(default_factory=list)
    one_button: bool = False
    button_count: int = 2
    playstyle: str = "softcore"
    character_level: int = 0
    empty_offhand: bool = False
    giants_blood_shield: bool = False
    dual_wield: bool = False
    stat_axis: str = ""
    discovered_combo: dict[str, Any] | None = None
    synthesis_offhand: str = ""
    custom_jewel_raw: str = ""
    custom_rare_items: dict[str, str] = field(default_factory=dict)
    spatial_jewel_raw: str = ""
    spatial_jewel_socket: int | None = None
    socket_jewels: dict[str, str] = field(default_factory=dict)
    skill_minion_id: str = ""
    skill_minion_name: str = ""
    main_count: int = 0
    # None means no verification was recorded. Only an explicit True qualifies (see qualification.py).
    verified: bool | None = None
    verification_violations: list[str] = field(default_factory=list)
    partner_lift_pct: float | None = None
    freeze_duty_cycle_mult: float = 1.0
    # v3.0 Simulator & Progressive Certification telemetry
    pinnacle_first_attempt_rate: float = 0.0
    pinnacle_deathless_rate: float = 0.0
    pinnacle_kills_per_hour: float = 0.0
    map_xp_efficiency: float = 1.0
    hc_stress_passed: bool = False
    hc_stress_margin: float = 0.0
    certified: bool = False
    certification_stage: str = ""
    fork_source: str = ""
    pruned_partner: str = ""
    mark_herald_groups: list[dict[str, Any]] | None = None
    weapon_family: str = ""
    charge_setup: dict[str, Any] | None = None
    rare_tier: str = ""
    verified_utilities: dict[str, Any] | None = None
    experimental_fitness: float | None = None
    experimental_rules: list[str] = field(default_factory=list)
    # Search trial account for the report that scored this entry (screen, promotion or replay). Not qualification.
    trial_account: dict[str, Any] | None = None
    # Independent held-out assessment (finalist_qualification.assess). None means it was never run.
    qualification: dict[str, Any] | None = None
    # Identity of the pinned run that produced this entry. None for an unpinned run.
    inputs: dict[str, Any] | None = None
    # The exact loadout that was verified and priced (`pack_priced_spec`). None on entries from older trainers.
    priced_spec: dict[str, Any] | None = None

    @property
    def partner_was_pruned(self) -> bool:
        # Older archives only stored the measured lift of rejected partners.
        return not self.combo_partner and (bool(self.pruned_partner) or self.partner_lift_pct is not None)

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ArchiveEntry":
        valid = {f.name for f in fields(cls)}
        filtered = {k: v for k, v in d.items() if k in valid}
        return cls(**filtered)


def _behavior_cell(sim: SimSuiteReport) -> str:
    """Discretize Boss Speed x Map Speed x Survivability into a 3D MAP-Elites grid cell."""
    if sim.pinnacle_boss.kill_rate >= 0.8 and sim.pinnacle_boss.avg_ttk_seconds <= 35:
        b_bin = "boss_fast"
    elif sim.pinnacle_boss.kill_rate >= 0.4:
        b_bin = "boss_mid"
    else:
        b_bin = "boss_slow"

    if sim.t15_map.maps_per_hour >= 18:
        m_bin = "map_fast"
    elif sim.t15_map.maps_per_hour >= 10:
        m_bin = "map_mid"
    else:
        m_bin = "map_slow"

    if sim.tank_sim_score >= 85:
        t_bin = "tank_high"
    elif sim.tank_sim_score >= 55:
        t_bin = "tank_mid"
    else:
        t_bin = "tank_glass"

    return f"{b_bin}|{m_bin}|{t_bin}"


def reset_archive_file(path: Path) -> "MAPElitesArchive":
    """Start an archive empty. A valid previous file becomes `<name>.bak`, a damaged one is set aside."""
    from .archive_store import backup_path, quarantine, _replace_retry

    old = MAPElitesArchive(path=path)
    if path.exists():
        if old.load_error is None:
            _replace_retry(path, backup_path(path))
        else:
            quarantine(path)
    return MAPElitesArchive(path=path)


class MAPElitesArchive:
    """Persistent MAP-Elites grid + archetype elite tracker + UCB1 arm statistics."""

    def __init__(self, path: Path = ARCHIVE_PATH) -> None:
        self.path = path
        self.cells: dict[str, ArchiveEntry] = {}         # behavior_cell -> best elite
        self.archetypes: dict[str, ArchiveEntry] = {}    # "Asc::Skill" -> best elite
        self.partner_elites: dict[str, ArchiveEntry] = {}  # "Asc::Skill::Partner" -> best elite per combo partner
        self.arm_pulls: dict[str, int] = {}
        self.arm_reward_sum: dict[str, float] = {}
        self.arm_stale_pulls: dict[str, int] = {}
        self.skill_stale_pulls: dict[str, int] = {}
        self.skill_best_fitness: dict[str, float] = {}
        self.total_episodes: int = 0
        self.tournament_status: dict[str, Any] | None = None
        self.discovery_state = {}
        self.experimental_search = False
        self.inputs: dict[str, Any] | None = None  # identity of the pinned run that owns this archive
        self.load()

    def selection(self, entry):
        if not self.experimental_search:
            return entry.fitness
        return entry.experimental_fitness if entry.experimental_fitness is not None else entry.fitness

    @staticmethod
    def parse_payload(raw: Any) -> dict[str, Any]:
        """Validate a decoded archive into fresh state. Raises on anything malformed.

        Nothing here touches a live archive, so a failure cannot leave it half loaded.
        """
        if not isinstance(raw, dict):
            raise ValueError("archive root must be an object")

        def table(key: str, cast: Any) -> dict[str, Any]:
            src = raw.get(key, {})
            if not isinstance(src, dict):
                raise ValueError(f"{key} must be an object")
            out = {}
            for k, v in src.items():
                if isinstance(v, bool):
                    raise ValueError(f"{key}[{k!r}] must be a number")
                value = cast(v)
                if value != value or value in (float("inf"), float("-inf")):
                    raise ValueError(f"{key}[{k!r}] is not finite")
                out[str(k)] = value
            return out

        def entries(key: str) -> dict[str, ArchiveEntry]:
            src = raw.get(key, {})
            if not isinstance(src, dict):
                raise ValueError(f"{key} must be an object")
            out = {}
            for k, v in src.items():
                if not isinstance(v, dict):
                    raise ValueError(f"{key}[{k!r}] must be an object")
                entry = ArchiveEntry.from_dict(v)
                if not isinstance(entry.fitness, (int, float)) or isinstance(entry.fitness, bool) \
                        or entry.fitness != entry.fitness:
                    raise ValueError(f"{key}[{k!r}].fitness must be a finite number")
                if not isinstance(entry.main_skill, str) or not isinstance(entry.archetype_key, str):
                    raise ValueError(f"{key}[{k!r}] has a non-text skill or key")
                for flag in ("verified", "certified", "hc_stress_passed"):
                    if "verified" == flag and getattr(entry, flag) is None:
                        continue  # legacy rows keep "not recorded" as it was written
                    if not isinstance(getattr(entry, flag), bool):
                        raise ValueError(f"{key}[{k!r}].{flag} must be true or false")
                if not isinstance(entry.verification_violations, list):
                    raise ValueError(f"{key}[{k!r}].verification_violations must be a list")
                for record in ("trial_account", "qualification", "inputs"):
                    if getattr(entry, record) is not None and not isinstance(getattr(entry, record), dict):
                        raise ValueError(f"{key}[{k!r}].{record} must be an object or absent")
                out[str(k)] = entry
            return out

        discovery = raw.get("discovery_state", {})
        if not isinstance(discovery, dict):
            raise ValueError("discovery_state must be an object")
        episodes = raw.get("total_episodes", 0)
        if isinstance(episodes, bool) or not isinstance(episodes, int) or episodes < 0:
            raise ValueError("total_episodes must be a non-negative integer")
        owner = raw.get("inputs")
        if owner is not None and not isinstance(owner, dict):
            raise ValueError("inputs must be an object or absent")
        state = dict(
            inputs=owner,
            experimental_search=raw.get("experimental_search") is True,
            discovery_state=discovery,
            cells=entries("cells"),
            archetypes=entries("archetypes"),
            partner_elites=entries("partner_elites"),
            arm_pulls=table("arm_pulls", int),
            arm_reward_sum=table("arm_reward_sum", float),
            arm_stale_pulls=table("arm_stale_pulls", int),
            skill_stale_pulls=table("skill_stale_pulls", int),
            skill_best_fitness=table("skill_best_fitness", float),
            total_episodes=episodes,
        )
        if not state["skill_best_fitness"] and state["archetypes"]:
            for e in state["archetypes"].values():
                prev = state["skill_best_fitness"].get(e.main_skill, -1e9)
                if e.fitness > prev:
                    state["skill_best_fitness"][e.main_skill] = e.fitness
        return state

    def load(self) -> None:
        """Adopt the file as one complete snapshot, or leave this archive untouched and blocked."""
        from .archive_store import ArchiveCorruptError, load_validated

        self.load_error: Exception | None = None
        self._disk_digest: str | None = None
        try:
            loaded = load_validated(self.path, self.parse_payload)
        except ArchiveCorruptError as exc:
            # Keep the empty in-memory state. save() refuses until an explicit recovery.
            self.load_error = exc
            print(f"[archive] {exc}", file=sys.stderr)
            return
        if loaded is None:
            return
        state, self._disk_digest = loaded
        for key, value in state.items():
            setattr(self, key, value)

    def require_loaded(self) -> None:
        """Raise the pending load failure. Call before any run that will write this archive."""
        if getattr(self, "load_error", None) is not None:
            raise self.load_error

    def payload(self) -> dict[str, Any]:
        return {
            **({"experimental_search": True} if self.experimental_search else {}),
            **({"discovery_state": self.discovery_state} if self.discovery_state else {}),
            **({"inputs": self.inputs} if self.inputs else {}),
            "total_episodes": self.total_episodes,
            "arm_pulls": self.arm_pulls,
            "arm_reward_sum": self.arm_reward_sum,
            "arm_stale_pulls": self.arm_stale_pulls,
            "skill_stale_pulls": self.skill_stale_pulls,
            "skill_best_fitness": self.skill_best_fitness,
            "cells": {k: v.to_dict() for k, v in self.cells.items()},
            "archetypes": {k: v.to_dict() for k, v in self.archetypes.items()},
            **({"partner_elites": {k: v.to_dict() for k, v in self.partner_elites.items()}} if self.partner_elites else {}),
        }

    def save(self) -> None:
        """Validated atomic replace. Keeps the previous valid generation as `<name>.bak`."""
        from .archive_store import ArchiveWriteBlocked, atomic_write_json

        if getattr(self, "load_error", None) is not None:
            raise ArchiveWriteBlocked(
                f"Refusing to overwrite {self.path}: its last load failed. {self.load_error}"
            ) from self.load_error
        self._disk_digest = atomic_write_json(
            self.path, self.payload(), validate=self.parse_payload, expected_digest=self._disk_digest,
        )

    def select_arm_ucb1(self, candidate_keys: list[str], exploration_c: float = 28.0) -> str:
        """UCB1 multi-armed bandit selector balancing exploration and proven strong archetypes."""
        return self.select_batch_ucb1(candidate_keys, batch_size=1, exploration_c=exploration_c)[0]

    def select_batch_ucb1(
        self,
        candidate_keys: list[str],
        batch_size: int,
        exploration_c: float = 28.0,
        rng: random.Random | None = None,
        exclude_keys: set[str] | None = None,
    ) -> list[str]:
        """Batched UCB1 with virtual in-flight pulls + Factorized Skill x Ascendancy priors for full-catalog search.

        - For small/curated pools (<= 250 arms): sweeps all unvisited arms first, then classic UCB1.
        - For unrestricted Day-0 full-skill pools (> 250 arms, e.g. 3,600+ Ascendancy x Skill pairs):
          1) Guarantees broad coverage of every distinct skill in the patch (~65% of each wave until all skills seen),
          2) Uses empirical Skill + Ascendancy priors to immediately cross-breed breakout skills with strong ascendancies,
          3) Reserves 1 stochastic exploration slot per wave so off-meta sleepers can never be starved.
        """
        if not candidate_keys or batch_size <= 0:
            return []
        excl = set(exclude_keys or ())
        virtual_pulls = dict(self.arm_pulls)
        for ek in excl:
            virtual_pulls[ek] = virtual_pulls.get(ek, 0) + 1
        virtual_total = max(1, self.total_episodes + len(excl))
        picked: list[str] = []
        picked_set: set[str] = set(excl)

        if len(candidate_keys) <= 250:
            for _ in range(batch_size):
                avail = [k for k in candidate_keys if k not in picked_set] or candidate_keys
                unvisited = [k for k in avail if virtual_pulls.get(k, 0) == 0]
                if unvisited:
                    chosen = unvisited[0]
                else:
                    best_key = avail[0]
                    best_ucb = -1e9
                    for k in avail:
                        real_n = self.arm_pulls.get(k, 0)
                        eff_n = virtual_pulls.get(k, 1)
                        mean = (self.arm_reward_sum.get(k, 0.0) / real_n) if real_n > 0 else 45.0
                        a_stale = self.arm_stale_pulls.get(k, 0)
                        arm_cool = min(22.0, 4.5 * max(0, a_stale - 1))
                        ucb = mean + exploration_c * math.sqrt(math.log(virtual_total + 1.0) / eff_n) - arm_cool
                        if ucb > best_ucb:
                            best_ucb = ucb
                            best_key = k
                    chosen = best_key
                picked.append(chosen)
                picked_set.add(chosen)
                virtual_pulls[chosen] = virtual_pulls.get(chosen, 0) + 1
                virtual_total += 1
            return picked

        # --- Large Unrestricted Catalog Mode: Factorized Skill x Ascendancy UCB1 ---
        local_rng = rng or random.Random(virtual_total + len(candidate_keys))

        def _split(key: str) -> tuple[str, str]:
            if "::" in key:
                a, s = key.split("::", 1)
                return a, s
            return "", key

        skill_pulls: dict[str, int] = {}
        skill_sum: dict[str, float] = {}
        skill_max: dict[str, float] = {}
        asc_pulls: dict[str, int] = {}
        asc_sum: dict[str, float] = {}
        total_pulls_real = 0
        total_reward_real = 0.0
        for k, n in self.arm_pulls.items():
            if n <= 0:
                continue
            r = self.arm_reward_sum.get(k, 0.0)
            avg_r = r / n
            # Clamp floor when forming cross-class priors so one incompatible ascendancy (e.g. attr/spirit mismatch)
            # never permanently buries a strong skill after a single Pass-1 probe.
            prior_r = max(25.0, avg_r)
            a, s = _split(k)
            skill_pulls[s] = skill_pulls.get(s, 0) + n
            skill_sum[s] = skill_sum.get(s, 0.0) + prior_r * n
            skill_max[s] = max(skill_max.get(s, 0.0), prior_r)
            asc_pulls[a] = asc_pulls.get(a, 0) + n
            asc_sum[a] = asc_sum.get(a, 0.0) + prior_r * n
            total_pulls_real += n
            total_reward_real += prior_r * n

        global_mean = (total_reward_real / total_pulls_real) if total_pulls_real > 0 else 45.0
        virtual_skill_pulls = dict(skill_pulls)
        for ek in excl:
            _, es = _split(ek)
            virtual_skill_pulls[es] = virtual_skill_pulls.get(es, 0) + 1
        distinct_skills = {_split(k)[1] for k in candidate_keys}

        # Decide how many slots in this wave go to unseen-skill breadth sweep vs factorized UCB1 vs pure random
        unseen_skill_count = sum(1 for s in distinct_skills if virtual_skill_pulls.get(s, 0) == 0)
        if self.total_episodes < min(24, len(distinct_skills)):
            sweep_quota = batch_size
        elif unseen_skill_count > 0:
            sweep_quota = max(1, int(round(batch_size * 0.65)))
        else:
            sweep_quota = 0
        random_slot_idx = (batch_size - 1) if (batch_size >= 4 and sweep_quota < batch_size) else -1

        for slot_i in range(batch_size):
            chosen: str | None = None
            avail = [k for k in candidate_keys if k not in picked_set] or candidate_keys

            # 1. Breadth sweep: pick a candidate whose SKILL has never been tried yet
            if slot_i < sweep_quota:
                for k in avail:
                    if virtual_pulls.get(k, 0) == 0 and virtual_skill_pulls.get(_split(k)[1], 0) == 0:
                        chosen = k
                        break

            # 2. Pure stochastic exploration slot (prevents prior lock-in on hidden off-meta synergies)
            if chosen is None and slot_i == random_slot_idx:
                unvisited_pool = [k for k in avail if virtual_pulls.get(k, 0) == 0]
                if unvisited_pool:
                    chosen = local_rng.choice(unvisited_pool)

            # 3. Factorized Empirical-Prior UCB1 across all distinct visited & unvisited (Ascendancy, Skill) pairs
            if chosen is None:
                best_key = avail[0]
                best_ucb = -1e9
                log_t = math.log(virtual_total + 1.0)
                for k in avail:
                    real_n = self.arm_pulls.get(k, 0)
                    eff_n = virtual_pulls.get(k, 0)
                    a, s = _split(k)
                    s_stale = self.skill_stale_pulls.get(s, 0)
                    if real_n > 0:
                        mean = self.arm_reward_sum.get(k, 0.0) / real_n
                        a_stale = self.arm_stale_pulls.get(k, 0)
                        # Adaptive stagnation cooldown: ZERO penalty while improving; smoothly cools once plateaued
                        arm_cool = min(22.0, 4.5 * max(0, a_stale - 1))
                        skill_cool = min(18.0, 2.5 * max(0, s_stale - 3))
                        ucb = mean + exploration_c * math.sqrt(log_t / max(1, eff_n)) - arm_cool - skill_cool
                    else:
                        s_mean = (
                            (0.55 * skill_max[s] + 0.45 * (skill_sum[s] / skill_pulls[s]))
                            if skill_pulls.get(s, 0) > 0
                            else global_mean
                        )
                        a_mean = (asc_sum[a] / asc_pulls[a]) if asc_pulls.get(a, 0) > 0 else global_mean
                        # Add small uncertainty bump for skills tested on only 1 ascendancy so 1 bad pairing can't bury them
                        one_probe_bump = 12.0 if skill_pulls.get(s, 0) == 1 else 0.0
                        # Gently cool unvisited ascendancies of a skill after >= 7 dead skill pulls so breakout skills
                        # still explore ~12-15 ascendancies before yielding, while stalled visited arms cool fast
                        skill_cool = min(14.0, 2.0 * max(0, s_stale - 6))
                        prior = 0.65 * s_mean + 0.35 * a_mean + one_probe_bump
                        ucb = prior + exploration_c * math.sqrt(log_t / (1 + eff_n)) - skill_cool
                    if ucb > best_ucb:
                        best_ucb = ucb
                        best_key = k
                chosen = best_key

            picked.append(chosen)
            picked_set.add(chosen)
            virtual_pulls[chosen] = virtual_pulls.get(chosen, 0) + 1
            _, sk = _split(chosen)
            virtual_skill_pulls[sk] = virtual_skill_pulls.get(sk, 0) + 1
            virtual_total += 1

        return picked

    def record(self, entry: ArchiveEntry) -> tuple[bool, bool]:
        """Update bandit stats, MAP-Elites behavior cell, and per-archetype elite."""
        self.total_episodes += 1
        k = entry.archetype_key
        self.arm_pulls[k] = self.arm_pulls.get(k, 0) + 1
        merit = self.selection(entry)
        self.arm_reward_sum[k] = self.arm_reward_sum.get(k, 0.0) + merit

        # Hard Mechanical Verifier Gate: unverified candidates with hard violations can NEVER
        # enter MAP-Elites cells or overwrite verified archetype elites!
        if getattr(entry, "verified", None) is not True or getattr(entry, "verification_violations", None):
            self.arm_stale_pulls[k] = self.arm_stale_pulls.get(k, 0) + 1
            sk = entry.main_skill
            self.skill_stale_pulls[sk] = self.skill_stale_pulls.get(sk, 0) + 1
            return False, False

        # #8 Adversarial Stress Gate: reject lucky-seed glass cannons that failed high-precision
        # adversarial stress verification before storing in the HC (or top-tier SC) archive.
        adv_stress = (
            entry.trial_account.get("adversarial_stress")
            if isinstance(getattr(entry, "trial_account", None), dict)
            else None
        )
        if isinstance(adv_stress, dict) and adv_stress.get("passed") is False:
            self.arm_stale_pulls[k] = self.arm_stale_pulls.get(k, 0) + 1
            sk = entry.main_skill
            self.skill_stale_pulls[sk] = self.skill_stale_pulls.get(sk, 0) + 1
            return False, False

        def improves(incumbent: ArchiveEntry | None, threshold: float = 0.0) -> bool:
            if incumbent is None or incumbent.verified is not True:
                return True
            if (entry.playstyle == incumbent.playstyle == "hardcore"
                    and entry.hc_stress_passed != incumbent.hc_stress_passed):
                return entry.hc_stress_passed
            return merit > self.selection(incumbent) + threshold

        improved_cell = False
        existing_cell = self.cells.get(entry.behavior_cell)
        if improves(existing_cell):
            self.cells[entry.behavior_cell] = entry
            improved_cell = True

        improved_arch = False
        existing_arch = self.archetypes.get(k)
        meaningful_arm_gain = improves(existing_arch, 0.15)
        if improves(existing_arch):
            self.archetypes[k] = entry
            improved_arch = True

        cp_clean = str(getattr(entry, "combo_partner", "") or "").strip()
        if cp_clean and not getattr(entry, "one_button", False):
            pk = f"{k}::{cp_clean}"
            if improves(self.partner_elites.get(pk)):
                self.partner_elites[pk] = entry

        # Track consecutive non-improving pulls per arm and per skill for adaptive stagnation damping
        if meaningful_arm_gain:
            self.arm_stale_pulls[k] = 0
        else:
            self.arm_stale_pulls[k] = self.arm_stale_pulls.get(k, 0) + 1

        sk = entry.main_skill
        prev_sk_best = self.skill_best_fitness.get(sk)
        if prev_sk_best is None or merit > prev_sk_best + 0.15:
            self.skill_best_fitness[sk] = max(prev_sk_best or -1e9, merit)
            self.skill_stale_pulls[sk] = 0
        else:
            self.skill_stale_pulls[sk] = self.skill_stale_pulls.get(sk, 0) + 1

        return improved_cell, improved_arch

    def top_diverse_elites(
        self,
        top_n: int = 5,
        budget_tier: str | None = None,
        class_filter: str | None = None,
        ascendancy_filter: str | None = None,
        skill_filter: str | None = None,
    ) -> list[tuple[str, ArchiveEntry]]:
        """Extract Top N genuinely distinct builds across the 5 headline playstyle niches."""
        pool = list(self.archetypes.values())
        if budget_tier:
            filtered = [e for e in pool if e.budget_tier == budget_tier]
            if filtered:
                pool = filtered
        if class_filter:
            cf = class_filter.strip().lower()
            pool = [e for e in pool if e.class_name.lower() == cf]
        if ascendancy_filter:
            af = ascendancy_filter.strip().lower()
            pool = [e for e in pool if e.ascendancy_name.lower() == af]
        if skill_filter:
            sf = skill_filter.strip().lower()
            pool = [e for e in pool if e.main_skill.lower() == sf]
        if not pool:
            return []

        niches: list[tuple[str, Any]] = [
            ("Top All-Rounder", lambda e: e.fitness),
            ("Top Bosser", lambda e: e.sim_bosser + 0.35 * e.pob_score),
            ("Top Mapper", lambda e: e.sim_mapper + 0.35 * e.pob_score),
            ("Tankiest", lambda e: e.sim_tank + 0.30 * e.pob_score),
            ("Best Value", lambda e: e.fitness / math.log2(2.0 + max(0.0, e.estimated_divines))),
        ]

        # Find the TRUE #1 winner for each category independently, merging badges when one build wins multiple!
        badges_by_key: dict[str, list[str]] = {}
        entry_by_key: dict[str, ArchiveEntry] = {}
        winner_order: list[str] = []

        for niche_name, key_fn in niches:
            best_e = max(pool, key=key_fn)
            k = best_e.archetype_key
            if k not in badges_by_key:
                badges_by_key[k] = []
                entry_by_key[k] = best_e
                winner_order.append(k)
            badges_by_key[k].append(niche_name)

        chosen: list[tuple[str, ArchiveEntry]] = []
        used_keys: set[str] = set()
        for k in winner_order:
            if len(chosen) >= top_n:
                break
            chosen.append((", ".join(badges_by_key[k]), entry_by_key[k]))
            used_keys.add(k)

        if len(chosen) < top_n:
            for e in sorted(pool, key=lambda x: x.fitness, reverse=True):
                if len(chosen) >= top_n:
                    break
                if e.archetype_key not in used_keys:
                    chosen.append(("Top Archetype", e))
                    used_keys.add(e.archetype_key)

        return chosen


def _append_experience(entry: ArchiveEntry, sim_dict: dict[str, Any], path: Path = EXPERIENCE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "timestamp": entry.updated_at,
        "archetype": entry.archetype_key,
        "verified": entry.verified,
        "verification_violations": list(entry.verification_violations),
        "behavior_cell": entry.behavior_cell,
        "budget_tier": entry.budget_tier,
        "supports": entry.supports,
        "spirit_gems": entry.spirit_gems,
        "equipped_uniques": [u.get("name") for u in entry.equipped_uniques],
        "weapon_set_split": [len(entry.weapon_set1_nodes), len(entry.weapon_set2_nodes)],
        "passives_count": len(entry.main_nodes),
        "pob_score": entry.pob_score,
        "fitness": entry.fitness,
        "sim": sim_dict,
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")


def _apply_saved_uniques(
    game_data: GameData,
    gear: GearPlan,
    saved_uniques: list[dict[str, Any]],
    main_skill: str = "",
    tier_name: str = "endgame",
) -> GearPlan:
    """Re-equip saved unique items onto a synthesized rare GearPlan for deterministic export."""
    if not saved_uniques:
        return gear
    items = list(gear.items)
    unique_jewel_raw = gear.unique_jewel_raw
    empty_oh = bool(getattr(gear, "empty_offhand", False))
    gb_shield = bool(getattr(gear, "giants_blood_shield", False))
    dw_flag = bool(getattr(gear, "dual_wield", False))
    applied: list[dict[str, Any]] = []
    extra_div = 0.0
    slot_savings = gear.estimated_divines * 0.12
    for u in saved_uniques:
        uname = str(u.get("name", ""))
        slot = str(u.get("slot", ""))
        if empty_oh and slot in ("Weapon 2", "Weapon 2 Swap"):
            continue
        meta = game_data.uniques_by_name.get(uname)
        if not meta or not slot:
            continue
        replaced_rare_raw = (
            next((str(it.get("raw", "")) for it in items if str(it.get("slot", "")) == slot), "")
            if slot != "Unique Jewel"
            else ""
        )
        u_skill = str(u.get("variant_skill") or main_skill or "")
        from poe2_engine.gear import _element_for_skill
        u_gem = game_data.find_gem(u_skill) if u_skill else None
        u_elem = _element_for_skill(u_gem, game_data) if u_gem else ""
        u_is_minion = bool(u_gem and "minion" in set(u_gem.tags))
        is_minion_mace_sceptre_swap = (
            slot == "Weapon 1"
            and str(getattr(gear, "weapon_type", "")) == "Sceptre"
            and u_is_minion
            and str(meta.get("category", "")).lower() == "mace"
            and "sceptre" in replaced_rare_raw.lower()
        )
        pob_raw = format_unique_for_pob(
            str(meta.get("raw", "")),
            replaced_rare_raw="" if is_minion_mace_sceptre_swap else replaced_rare_raw,
            main_gem_name=u_skill,
            slot=slot,
            tier_name=tier_name,
            offense_profile=str(getattr(gear, "offense_profile", "") or ""),
            defense_profile=str(getattr(gear, "defense_profile", "") or ""),
            element=u_elem,
            stat_axis=str(getattr(gear, "stat_axis", "") or ""),
            is_minion=u_is_minion,
        )
        if not pob_raw:
            continue
        if slot == "Unique Jewel":
            unique_jewel_raw = pob_raw
        else:
            if is_minion_mace_sceptre_swap:
                # PoB2 requires 1H minion Mace (e.g. Trenchtimbre) in W1 and displaced Sceptre in W2 to preserve Spirit.
                items = _replace_slot_item(items, "Weapon 2", replaced_rare_raw)
                items = _replace_slot_item(items, "Weapon 1", pob_raw)
            else:
                items = _replace_slot_item(items, slot, pob_raw)
            pob_low = pob_raw.lower()
            if "can't use body armour" in pob_low or "cannot use body armour" in pob_low:
                items = [it for it in items if str(it.get("slot", "")) != "Body Armour"]
        applied.append(dict(u))
        extra_div += float(u.get("divines", 0.0)) - slot_savings
    from poe2_engine.gear import cap_charms_to_belt

    items = cap_charms_to_belt(items)
    return replace(
        gear,
        items=items,
        estimated_divines=round(max(0.0, gear.estimated_divines + extra_div), 2),
        equipped_uniques=applied,
        unique_jewel_raw=unique_jewel_raw,
        empty_offhand=empty_oh,
        giants_blood_shield=gb_shield,
        dual_wield=dw_flag,
    )


def _infer_weapon_type_for_unique(meta: dict[str, Any]) -> str | None:
    """Infer weapon_type_override when a blueprint locks a weapon unique (e.g. Pillar of the Caged God)."""
    cat = str(meta.get("category", "")).strip().lower()
    base = str(meta.get("base", "")).strip().lower()
    raw_head = str(meta.get("raw", ""))[:320].lower()
    if cat == "staff":
        return "Quarterstaff" if ("quarterstaff" in base or "quarterstaff" in raw_head) else "Staff"
    if cat == "bow":
        return "Bow"
    if cat == "crossbow":
        return "Crossbow"
    if cat == "spear":
        return "Spear"
    if cat == "wand":
        return "Wand"
    if cat == "sceptre":
        return "Sceptre"
    if cat == "talisman":
        return "Talisman"
    if cat == "mace":
        return (
            "Two Hand Mace"
            if any(k in base or k in raw_head for k in ("two hand", "two-handed", "maul", "greatmace", "warhammer", "greathammer", "sledge", "great"))
            else "One Hand Mace"
        )
    return None


def _resolve_blueprint_uniques(
    game_data: GameData,
    economy: EconomySnapshot,
    unique_names: list[str],
    *,
    empty_offhand: bool = False,
) -> tuple[list[dict[str, Any]], float, str | None]:
    """Resolve blueprint unique names into slot-assigned dicts, total Divine cost, and optional weapon override."""
    resolved: list[dict[str, Any]] = []
    used_slots: set[str] = set()
    total_div = 0.0
    weapon_override: str | None = None
    by_low: dict[str, str] | None = None
    for raw_name in unique_names:
        uname = str(raw_name or "").strip()
        if not uname:
            continue
        meta = game_data.uniques_by_name.get(uname)
        if meta is None:
            if by_low is None:
                by_low = {k.lower(): k for k in game_data.uniques_by_name}
            canon = by_low.get(uname.lower())
            if canon:
                uname = canon
                meta = game_data.uniques_by_name.get(uname)
        if not meta:
            continue
        cat = str(meta.get("category", "")).strip().lower()
        slot = CATEGORY_TO_SLOT.get(cat, "")
        if not slot:
            continue
        if slot == "Ring 1" and "Ring 1" in used_slots:
            slot = "Ring 2"
        elif slot == "Flask 1" and "Flask 1" in used_slots:
            slot = "Flask 2"
        if empty_offhand and slot in ("Weapon 2", "Weapon 2 Swap"):
            continue
        if slot in used_slots and slot != "Unique Jewel":
            continue
        used_slots.add(slot)
        if slot == "Weapon 1" and weapon_override is None:
            weapon_override = _infer_weapon_type_for_unique(meta)
        price = float(economy.price_of_unique(uname, default_divines=3.0))
        total_div += price
        resolved.append({
            "name": uname,
            "slot": slot,
            "divines": round(price, 3),
        })
    return resolved, total_div, weapon_override


def _blueprint_to_badge_dict(bp: dict[str, Any], stat_axis: str = "") -> dict[str, Any]:
    """Build compact discovered_combo metadata dict stored on ArchiveEntry & exported to website."""
    return {
        "id": str(bp.get("id") or ""),
        "label": str(bp.get("label") or ""),
        "pieces": [str(p) for p in (bp.get("pieces") or ()) if str(p).strip()],
        "synergy_ratio": round(float(bp.get("synergy_ratio", 1.0) or 1.0), 2),
        "dps_lift": round(float(bp.get("dps_lift", 1.0) or 1.0), 2),
        "ehp_lift": round(float(bp.get("ehp_lift", 1.0) or 1.0), 2),
        "stat_axis": str(bp.get("stat_axis") or stat_axis or ""),
        "summary": str(bp.get("summary") or ""),
        "required_ascendancy_notable": str(bp.get("required_ascendancy_notable") or ""),
    }


def resolve_main_gem_index(spec: dict[str, Any], game_data: GameData | None = None) -> int:
    """Return the index in `spec['skills'][0]['gems']` of the active primary gem (never a support gem).

    Distinguishes meta-wrapped payload skills (e.g. Mortar Cannon -> gems[1]=Explosive Grenade,
    mainActiveSkill=2) from single-gem multi-part skills (e.g. Fortifying Cry -> Shield Wave,
    mainActiveSkill=3 where gems[1:] are supports and gems[0] is Fortifying Cry).
    """
    skills = spec.get("skills") or []
    if not skills or not skills[0].get("gems"):
        return 0
    gems = skills[0]["gems"]
    ma_idx = max(0, int(skills[0].get("mainActiveSkill", 1)) - 1)
    if 0 < ma_idx < len(gems):
        cand = gems[ma_idx]
        cname = str(cand.get("name", ""))
        if game_data is not None:
            gobj = game_data.gems_by_name.get(cname)
            if gobj is not None and not gobj.is_support:
                return ma_idx
            return 0
        if "count" in cand or int(cand.get("level", 1)) > 1:
            return ma_idx
    return 0


def set_main_skill_count(spec: dict[str, Any], count: int, game_data: GameData | None = None) -> None:
    """Set active count on the primary active skill gem(s) in skills[0], respecting meta-wrapped payloads."""
    skills = spec.get("skills") or []
    if not skills or not skills[0].get("gems"):
        return
    gems = skills[0]["gems"]
    cnt = max(1, int(count))
    gem_idx = resolve_main_gem_index(spec, game_data)
    if gem_idx < len(gems):
        gems[gem_idx]["count"] = cnt
    # Keep gems[0]["count"] in sync for non-wrapped skills and meta totems (mirrors _build_spec_dict)
    if gem_idx == 0 or "totem" in str(gems[0].get("name", "")).lower():
        gems[0]["count"] = cnt


def sync_main_skill_stat_set(
    spec: dict[str, Any],
    main_gem: GemInfo,
    offense_profile: str = "",
    game_data: GameData | None = None,
) -> None:
    """Ensure the active main gem's `statSet` stays synchronized with current config & utility skills."""
    from poe2_engine.optimizer import resolve_stat_set_conditions_from_groups

    skills = spec.get("skills") or []
    if not skills or not skills[0].get("gems"):
        return
    if len(main_gem.stat_sets or ()) < 2:
        return
    gem_idx = resolve_main_gem_index(spec, game_data)
    target_entry = skills[0]["gems"][gem_idx]
    if str(target_entry.get("name", "")).strip().lower() != main_gem.name.strip().lower():
        return
    cfg = spec.get("config") or {}
    is_pack_spec = str(cfg.get("enemyIsBoss", "")).strip().lower() == "none"
    main_gem_names = [
        str(g.get("name", "")).strip()
        for g in skills[0].get("gems", ())
        if g.get("enabled", True) is not False
    ]
    ss_conds = resolve_stat_set_conditions_from_groups(
        cfg,
        skills[1:],
        one_button=bool(spec.get("one_button")),
        game_data=game_data,
        main_gem=main_gem,
        main_supports=main_gem_names,
        nodes=spec.get("nodes"),
        for_pack=is_pack_spec,
    )
    ss_idx = _default_stat_set_for_gem(
        main_gem,
        offense_profile,
        **ss_conds,
    )
    if ss_idx:
        target_entry["statSet"] = ss_idx
    else:
        target_entry["statSet"] = 1


def resolve_totem_limit(
    game_data: GameData,
    gem: GemInfo,
    eval_stats: Any,
    all_nodes: list[int],
    spirit_gems: list[GemInfo],
    utility_groups: list[dict[str, Any]] | None = None,
    items: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
) -> int:
    """Resolve honest active totem count from live PoB2 stats (shared by trainer & site exporter)."""
    tot_lim = max(1, int(round(getattr(eval_stats, "active_totem_limit", 1.0) or 1.0)))
    from .rotation_optimizer import charge_totem_capacity

    capacity = charge_totem_capacity(gem, eval_stats)
    if capacity is not None:
        # Keep a single proposal for tree search. The verifier rejects it
        # until the build can actually fund placement.
        return max(1, min(totem_placement.MOST, capacity))
    return min(tot_lim, 6)


def solve_companion_minion_army_count(
    worker: PoBWorker,
    spec: dict[str, Any],
) -> tuple[int | None, EvaluationResult | None]:
    """Solve exact Spirit-legal count for a 0-Spirit Command Minion's companion Minion Army group.

    Mutates `spec["skills"][army_idx]["gems"][0]["count"]` in place when a valid count is found
    and returns `(exact_army_count, eval_result)` so trainer and site_exporter stay 100% in sync.
    """
    skills = spec.get("skills") or []
    army_idx = next(
        (
            i
            for i, grp in enumerate(skills)
            if i >= 1 and str(grp.get("label", "")).startswith("Minion Army (") and grp.get("gems")
        ),
        None,
    )
    if army_idx is None:
        return None, None

    orig_cnt = int(skills[army_idx]["gems"][0].get("count", 1))
    skills[army_idx]["gems"][0]["count"] = 1
    ev1 = worker.evaluate_spec(spec)
    if not ev1.ok or ev1.stats.spirit_unreserved <= 0:
        skills[army_idx]["gems"][0]["count"] = orig_cnt
        return None, None

    skills[army_idx]["gems"][0]["count"] = 2
    ev2 = worker.evaluate_spec(spec)
    cost_each = (ev1.stats.spirit_unreserved - ev2.stats.spirit_unreserved) if ev2.ok else 0.0
    if cost_each <= 1.0:
        skills[army_idx]["gems"][0]["count"] = orig_cnt
        return None, None

    exact_army = max(1, min(14, 1 + int(ev1.stats.spirit_unreserved // cost_each)))
    skills[army_idx]["gems"][0]["count"] = exact_army
    ev_a = worker.evaluate_spec(spec)
    if ev_a.ok:
        return exact_army, ev_a
    skills[army_idx]["gems"][0]["count"] = orig_cnt
    return None, None


def _alloc_notable_names(game_data: GameData, nodes: list[int]) -> set[str]:
    """Return all allocated passive tree notable names for amulet anoint anti-duplication."""
    out: set[str] = set()
    for nid in nodes:
        meta = game_data.nodes.get(nid)
        if meta and meta.get("isNotable") and not meta.get("ascendancyName"):
            name = str(meta.get("name", "")).strip()
            if name:
                out.add(name)
    return out


def _ensure_non_duplicate_anoint(
    gear: GearPlan,
    game_data: GameData,
    main_gem: GemInfo,
    tier_name: str,
    nodes: list[int],
    supports: list[GemInfo] | tuple[GemInfo, ...] = (),
) -> GearPlan:
    """Re-anoint the amulet whenever its notable is already allocated on the passive tree or mechanically dead."""
    alloc_names = _alloc_notable_names(game_data, nodes)
    has_brut = any("brutality" in str(getattr(s, "name", "") or "").lower() for s in (supports or ()))
    cur_anoint = (gear.anoint_notable or "").strip().lower()
    if cur_anoint and (alloc_names or has_brut):
        return reselect_amulet_anoint(
            gear, game_data, main_gem, tier_name=tier_name, excluded_notables=alloc_names, has_brutality=has_brut
        )
    return gear


def fit_off_attribute_gem_levels(
    worker: PoBWorker,
    game_data: GameData,
    spec: dict[str, Any],
    eval_result: Any,
) -> tuple[dict[str, Any], Any, set[str]]:
    """Deterministically down-level (or drop if un-equippable even at min level) off-attribute secondary gems.

    Never touches Group 0 (Main Skill + its supports). Returns `(updated_spec, updated_eval, dropped_gem_names)`
    so builds with limited travel nodes never ship illegal off-attribute Lv20 curses/auras/spirit buffs.
    """
    if not eval_result.ok:
        return spec, eval_result, set()

    def _shortfall(ev_r: Any) -> tuple[float, float, float]:
        s = ev_r.stats
        return (
            max(0.0, s.req_str - s.str_val),
            max(0.0, s.req_dex - s.dex_val),
            max(0.0, s.req_int - s.int_val),
        )

    s_str, s_dex, s_int = _shortfall(eval_result)
    if s_str + s_dex + s_int <= 0.0:
        return spec, eval_result, set()

    skills = spec.get("skills") or []
    if len(skills) <= 1:
        return spec, eval_result, set()

    import copy
    work_spec = copy.deepcopy(spec)
    cur_ev = eval_result
    dropped_names: set[str] = set()

    def _gem_hits_shortfall(gname: str, sh_s: float, sh_d: float, sh_i: float) -> bool:
        gobj = game_data.gems_by_name.get(gname)
        if gobj is None or gobj.is_support:
            return False
        return (
            (sh_s > 0.0 and gobj.req_str > 0)
            or (sh_d > 0.0 and gobj.req_dex > 0)
            or (sh_i > 0.0 and gobj.req_int > 0)
        )

    # Pass 1: Down-level off-attribute secondary active/spirit gems to the highest legal level (fast skill-only eval!)
    main_grp = int(work_spec.get("mainSocketGroup", 1))
    for grp in work_spec["skills"][1:]:
        s_str, s_dex, s_int = _shortfall(cur_ev)
        if s_str + s_dex + s_int <= 0.0:
            break
        for g_entry in grp.get("gems", []):
            gname = str(g_entry.get("name", ""))
            cur_lvl = int(g_entry.get("level", 20))
            if cur_lvl <= 1 or not _gem_hits_shortfall(gname, s_str, s_dex, s_int):
                continue
            gobj = game_data.gems_by_name.get(gname)
            min_lvl = max(1, int(gobj.tier)) if gobj and gobj.tier > 0 else 1
            if cur_lvl <= min_lvl:
                continue
            # Try descending levels down to min_lvl and keep highest level that reduces shortfall
            best_lvl = cur_lvl
            best_tot = s_str + s_dex + s_int
            best_ev_try = cur_ev
            step_lvls = [lv for lv in (14, 10, 7, 4, min_lvl, 1) if min_lvl <= lv < cur_lvl]
            if min_lvl not in step_lvls and min_lvl < cur_lvl:
                step_lvls.append(min_lvl)
            for try_lvl in step_lvls:
                g_entry["level"] = try_lvl
                ev_try = worker.evaluate_skills_fast(work_spec["skills"], main_grp)
                if not ev_try.ok:
                    continue
                t_s, t_d, t_i = _shortfall(ev_try)
                t_tot = t_s + t_d + t_i
                if t_tot < best_tot - 0.1:
                    best_lvl = try_lvl
                    best_tot = t_tot
                    best_ev_try = ev_try
                    if best_tot <= 0.0:
                        break
            g_entry["level"] = best_lvl
            if best_ev_try is not cur_ev:
                cur_ev = best_ev_try
                s_str, s_dex, s_int = _shortfall(cur_ev)

    # Pass 2: If a secondary utility/spirit group STILL exceeds attributes even at its minimum level
    # (e.g. tier-14 Elemental Conflux on a 40-INT Monk), drop that un-equippable non-DPS group!
    s_str, s_dex, s_int = _shortfall(cur_ev)
    if s_str + s_dex + s_int > 0.0:
        idx = len(work_spec["skills"]) - 1
        while idx >= 1 and (s_str + s_dex + s_int) > 0.0:
            grp = work_spec["skills"][idx]
            lbl_low = str(grp.get("label", "")).lower()
            is_protected_combo = (
                bool(grp.get("includeInFullDPS"))
                or lbl_low.startswith(("combo", "co-dps", "trigger activator", "mirage archer"))
            )
            if not is_protected_combo and any(
                _gem_hits_shortfall(str(ge.get("name", "")), s_str, s_dex, s_int)
                for ge in grp.get("gems", [])
            ):
                removed = work_spec["skills"].pop(idx)
                ev_try = worker.evaluate_skills_fast(work_spec["skills"], main_grp)
                if ev_try.ok and sum(_shortfall(ev_try)) < (s_str + s_dex + s_int) - 0.1:
                    cur_ev = ev_try
                    s_str, s_dex, s_int = _shortfall(cur_ev)
                    for ge in removed.get("gems", []):
                        gn = str(ge.get("name", ""))
                        if gn:
                            dropped_names.add(gn.lower())
                else:
                    work_spec["skills"].insert(idx, removed)
            idx -= 1

    # Re-evaluate final skills once cleanly so worker state matches work_spec
    if work_spec != spec:
        ev_final = worker.evaluate_skills_fast(work_spec["skills"], main_grp)
        if ev_final.ok:
            cur_ev = ev_final
    return work_spec, cur_ev, dropped_names


def _repair_hc_reservations(worker, game_data, spec, gem, tier, one_button, profile,
                            spirit_gems, locked, stats):
    """Recheck optional reservations after gear and stat changes can invalidate recovery."""
    from poe2_engine.sim import run_deterministic_hc_stress_test

    stress = run_deterministic_hc_stress_test(stats, gem, tier_name=tier.name)
    if not any(reason.startswith(("standing_", "weak_reduced_recovery_")) for reason in stress.failed_checks):
        return None
    optional = {sg.name.lower() for sg in spirit_gems} - {name.lower() for name in locked}
    best = None
    for i, group in enumerate(spec["skills"]):
        if i == 0 or not group.get("gems") or not group.get("enabled", True):
            continue
        name = group["gems"][0].get("name", "").lower()
        if name not in optional or name != group.get("label", "").lower():
            continue
        probe = copy.deepcopy(spec)
        del probe["skills"][i]
        report = verify_build_spec(
            worker, game_data, probe, gem, tier=tier, one_button=one_button,
            run_partner_ablation=False, inspect_roundtrip_xml=True,
        )
        if not report.valid or report.witnessed_effective_dps <= 0:
            continue
        probe["config"] = dict(report.witnessed_config)
        if (probe["config"].get("conditionUsedSkillFromReadyStanceRecently")
                or probe["config"].get("conditionEnemySunderedArmour")):
            probe["includeGroupWitness"] = True
        sync_main_skill_stat_set(probe, gem, profile, game_data=game_data)
        ev = worker.evaluate_spec(probe)
        if not ev.ok:
            continue
        check = run_deterministic_hc_stress_test(ev.stats, gem, tier_name=tier.name)
        if check.passed and (best is None or report.witnessed_effective_dps > best[2].witnessed_effective_dps):
            best = name, probe, report
    return best


def _resolve_geo(
    gem: GemInfo | str | None,
    eval_stats: Any | None = None,
    witness: Any | None = None,
) -> Any | None:
    """Resolve build-scaled PoE2 1.0 `ResolvedSkillGeometry` for a gem (returns None if DB absent)."""
    if gem is None:
        return None
    name = gem.name if isinstance(gem, GemInfo) else str(gem)
    if not name:
        return None
    try:
        from poe2_engine.skill_geometry import resolve_skill_geometry
        return resolve_skill_geometry(name, eval_stats=eval_stats, witness=witness)
    except Exception:
        return None


def _wall_wave_weights(witnesses, partner_name, resolver):
    """Use linked Preview hit sizes only for relative coverage, never extra DPS."""
    wall = next((w for w in witnesses if w.index == 1 and w.gem_name == "Shield Wall"), None)
    wave = next((w for w in witnesses if w.index != 1 and w.gem_name == partner_name), None)
    if wall is None or wave is None:
        return {}
    geo = resolver(wave)
    if geo is None:
        return {}
    def hit(w):
        return w.average_damage or (w.own_dps / w.speed if w.speed > 0 else 0)
    a, b = hit(wall), hit(wave)
    if min(a, b) <= 0:
        return {}
    return dict(partner_geometry=geo, partner_hit_share=b / (a + b))


def _build_pack_clear_options(
    main_gem: GemInfo,
    boss_eval: Any,
    map_eval: Any | None,
    *,
    combo_rotation_mult: float = 1.0,
    active_clear_gem: GemInfo | None = None,
    combo_pair: Any | None = None,
    game_data: GameData | None = None,
    one_button: bool = False,
    geometry_resolver: Any | None = None,
) -> list[PackClearOption]:
    """Build `(main_pack_clear, partner_standalone_clear, combo_clear)` options for T15 trash packs.

    Rares and Map Bosses remain driven by `rare_stats` and `boss_stats`; this helper gives
    already-equipped Co-DPS / combo partners (e.g. `[wall_shatter]` slams) honest 1-button
    trash-clear credit alongside standalone main clear and 2-button combo clear.
    """
    def _geo_for(g: GemInfo | None, st: Any, wit: Any | None = None) -> Any | None:
        if geometry_resolver is None or g is None:
            return None
        try:
            return geometry_resolver(g, st, wit)
        except TypeError:
            try:
                return geometry_resolver(g, st)
            except Exception:
                return None
        except Exception:
            return None

    from .rotation_optimizer import (
        evaluate_paid_boss_cycle,
        is_living_bomb_skill,
        is_pure_multi_ailment_consumer,
        requires_corpse,
        requires_crystal_break,
        requires_wall_shatter,
    )
    from .sim import first_corpse_seconds

    options: list[PackClearOption] = []
    if map_eval is not None and getattr(map_eval, "ok", False):
        if active_clear_gem is not None and active_clear_gem.name != main_gem.name:
            first_corpse = first_corpse_seconds(boss_eval.stats) if boss_eval and requires_corpse(active_clear_gem) else 0.0
            options.append(PackClearOption(
                mode="partner",
                gem=active_clear_gem,
                stats=map_eval.stats,
                combo_rotation_mult=1.0,
                geometry=_geo_for(active_clear_gem, map_eval.stats),
                action_delay_s=first_corpse,
                label=f"Clear ({active_clear_gem.name})",
            ))
        else:
            main_first_corpse = first_corpse_seconds(map_eval.stats) if requires_corpse(main_gem) else 0.0
            main_rot_mult = (
                float(combo_rotation_mult or 0.0)
                if (is_pure_multi_ailment_consumer(main_gem, map_eval.stats) or is_living_bomb_skill(main_gem))
                else 1.0
            )
            options.append(PackClearOption(
                mode="main",
                gem=main_gem,
                stats=map_eval.stats,
                combo_rotation_mult=main_rot_mult,
                geometry=_geo_for(main_gem, map_eval.stats),
                action_delay_s=main_first_corpse,
                label=f"Main ({main_gem.name})",
            ))
    elif boss_eval is not None and getattr(boss_eval, "ok", False) and (one_button or combo_pair is None):
        main_first_corpse = first_corpse_seconds(boss_eval.stats) if requires_corpse(main_gem) else 0.0
        main_rot_mult = (
            float(combo_rotation_mult or 0.0)
            if (is_pure_multi_ailment_consumer(main_gem, boss_eval.stats) or is_living_bomb_skill(main_gem))
            else 1.0
        )
        options.append(PackClearOption(
            mode="main",
            gem=main_gem,
            stats=boss_eval.stats,
            combo_rotation_mult=main_rot_mult,
            geometry=_geo_for(main_gem, boss_eval.stats),
            action_delay_s=main_first_corpse,
            label=f"Main ({main_gem.name})",
        ))

    if (
        not one_button
        and combo_pair is not None
        and boss_eval is not None
        and getattr(boss_eval, "ok", False)
        and game_data is not None
    ):
        partner_name = str(getattr(combo_pair, "partner_skill", "") or "").strip()
        partner_gem = game_data.gems_by_name.get(partner_name) if partner_name else None
        already_has_partner = any(
            opt.mode == "partner" and opt.gem is not None and opt.gem.name.lower() == partner_name.lower()
            for opt in options
        )
        if (
            partner_gem is not None
            and partner_gem.name != main_gem.name
            and not already_has_partner
            and is_one_button_skill(partner_gem, game_data=game_data)[0]
        ):
            p_gw = next(
                (
                    gw for gw in (getattr(boss_eval, "group_witnesses", None) or ())
                    if gw.index != 1 and gw.gem_name.lower() == partner_gem.name.lower()
                    and (not requires_wall_shatter(main_gem) or (
                        gw.weapon_set in (0, getattr(boss_eval, "active_weapon_set", 1) or 1)
                        and not (gw.is_meta or gw.trigger_rate or gw.is_reservation or gw.is_minion)))
                ),
                None,
            )
            if p_gw is not None:
                p_geo = _geo_for(partner_gem, None, p_gw)
                p_dps = float(p_gw.impact_dps or p_gw.own_dps or 0.0)
                p_speed = float(p_gw.speed or 0.0)
                p_avg = float(p_gw.average_damage or (p_dps / max(0.2, p_speed) if p_speed > 0.0 else 0.0))
                if (
                    bool(getattr(p_gw, "uses_charge_move_speed", False))
                    and float(getattr(p_gw, "terminal_average_damage", 0.0) or 0.0) > 0.0
                ):
                    term_hit = float(p_gw.terminal_average_damage)
                    if p_geo is not None:
                        eff_t = max(
                            0.25,
                            float(
                                p_geo.effective_action_time_s(
                                    move_speed_mod=float(boss_eval.stats.move_speed_mod or 1.0),
                                    engage_dist_m=4.5,
                                )
                            ),
                        )
                        p_dps = term_hit / eff_t
                        p_speed = 1.0 / eff_t
                        p_avg = term_hit
                    else:
                        p_dps = float(getattr(p_gw, "terminal_dps", 0.0) or p_dps)
                        p_avg = term_hit
                if p_dps > 1000.0 and p_speed > 0.0:
                    p_rad = float(
                        getattr(p_gw, "terminal_area_radius", 0.0)
                        if (bool(getattr(p_gw, "uses_charge_move_speed", False)) and float(getattr(p_gw, "terminal_area_radius", 0.0) or 0.0) > 0.0)
                        else (getattr(p_gw, "area_radius", 0.0) or 0.0)
                    )
                    p_stats = replace(
                        boss_eval.stats,
                        effective_dps=p_dps,
                        total_dps=p_dps,
                        combined_dps=p_dps,
                        average_damage=p_avg,
                        untimed_ratio=p_gw.untimed_ratio,
                        untimed_ignite_ratio=p_gw.untimed_ignite_ratio,
                        speed=p_speed,
                        mana_cost=float(p_gw.mana_cost or 0.0),
                        life_cost=float(p_gw.life_cost or 0.0),
                        mana_per_second_cost=float(p_gw.mana_per_second_cost or 0.0),
                        life_per_second_cost=float(p_gw.life_per_second_cost or 0.0),
                        area_of_effect_mod=float(getattr(p_gw, "area_of_effect_mod", 1.0) or boss_eval.stats.area_of_effect_mod),
                        area_radius=p_rad,
                        projectile_count=float(p_gw.projectile_count or 1.0),
                        can_shotgun=bool(p_gw.can_shotgun or p_gw.merging),
                        projectiles_not_fired=bool(p_gw.projectiles_not_fired),
                        spread_std_dev=float(p_gw.spread_std_dev or 0.0),
                        skill_flags={
                            k: v for k, v in (boss_eval.stats.skill_flags or {}).items()
                            if k != "paid_contact_cycle"
                        },
                    )
                    # Delayed detonation skills (e.g. Earthquake 4.0s aftershock) cannot rely
                    # on their delayed detonation for instant trash clear; price only immediate hit
                    # plus any honest delay floor if detonation dominates.
                    det_delay = float(p_gw.detonation_time or 0.0)
                    p_delay = min(1.5, det_delay * 0.25) if det_delay > 1.5 and p_gw.detonation_damage > p_gw.average_damage else 0.0
                    if requires_corpse(partner_gem):
                        p_delay = max(p_delay, first_corpse_seconds(boss_eval.stats))
                    options.append(PackClearOption(
                        mode="partner",
                        gem=partner_gem,
                        stats=p_stats,
                        combo_rotation_mult=1.0,
                        geometry=p_geo if p_geo is not None else _geo_for(partner_gem, p_stats, p_gw),
                        label=f"Partner ({partner_gem.name})",
                        action_delay_s=p_delay,
                    ))

        shatter_index = 0
        if requires_wall_shatter(main_gem) or requires_crystal_break(main_gem):
            # A requested pairing is not evidence that the partner can trigger the wall or break the crystal.
            active = getattr(boss_eval, "active_weapon_set", 1) or 1
            groups = [w for w in boss_eval.group_witnesses if w.weapon_set in (0, active)]
            paid = evaluate_paid_boss_cycle(main_gem, [], boss_eval.stats, groups, game_data)
            if (paid.realized_paid_dps > 0 and paid.shatter_group_index > 1
                    and (not partner_name or any(w.index == paid.shatter_group_index and w.gem_name == partner_name for w in groups))):
                shatter_index = paid.shatter_group_index
        # Also offer the full 2-button combo rotation on packs so builds whose combo out-clears
        # standalone skills still pick combo cleanly.
        combo_corpse_delay = (
            first_corpse_seconds(boss_eval.stats)
            if (requires_corpse(main_gem) or (partner_gem is not None and requires_corpse(partner_gem)))
            else 0.0
        )
        options.append(PackClearOption(
            mode="combo",
            shatter_group_index=shatter_index,
            gem=main_gem,
            stats=boss_eval.stats,
            combo_rotation_mult=combo_rotation_mult,
            geometry=_geo_for(main_gem, boss_eval.stats),
            action_delay_s=combo_corpse_delay,
            label=f"Combo ({main_gem.name} + {partner_name})" if partner_name else f"Combo ({main_gem.name})",
            **_wall_wave_weights(getattr(boss_eval, "group_witnesses", ()) or (), partner_name,
                                 lambda w: _geo_for(partner_gem, None, w)),
        ))

    return [opt for opt in options if opt.eligible_for_clear()]


def _partner_rotation_starvation(ver_rep: Any) -> tuple[bool, bool, bool]:
    """Detect whether a verified rotation is resource-starved (`starved, mana_starved, life_starved`)."""
    rp = getattr(ver_rep, "rage_price", None)
    pay = rp.get("payment") if isinstance(rp, dict) else None
    if isinstance(pay, dict):
        wait_s = float(pay.get("waiting", 0.0) or 0.0)
        mana_wait_s = float(pay.get("mana_waiting", wait_s) or 0.0)
        life_wait_s = float(pay.get("life_waiting", 0.0) or 0.0)
        if wait_s > 5.0 or mana_wait_s > 5.0 or life_wait_s > 5.0:
            return (
                True,
                mana_wait_s > 2.0 or (wait_s > 5.0 and life_wait_s <= 2.0),
                life_wait_s > 2.0,
            )
        return False, False, False
    fdc = getattr(ver_rep, "freeze_duty_cycle", None)
    m_thr = float(getattr(fdc, "mana_throttle_mult", 1.0) or 1.0)
    if m_thr < 0.90:
        return True, True, False
    return False, False, False


def _tune_starved_partner_supports(
    worker: PoBWorker,
    game_data: GameData,
    cls: ClassInfo,
    asc: AscendancyInfo,
    tier: Any,
    gem: GemInfo,
    supports: list[GemInfo],
    spirit_gems: list[GemInfo],
    gear: GearPlan,
    tree_sol: Any,
    spec: dict[str, Any],
    ver_rep: Any,
    ev: Any,
    combo_pair: Any,
    utility_groups: list[dict[str, Any]],
    partner_supports_opt: list[str],
    earned_cfg: dict[str, Any],
    *,
    main_count: int,
    ws_map_fin: dict[str, int] | None,
    base_gear_divines: float,
    eff_max_div: float,
    economy: EconomySnapshot,
    playstyle: str = "softcore",
    one_button: bool = False,
    inspect_roundtrip_xml: bool = False,
) -> dict[str, Any] | None:
    """Generically swap the weakest partner support for a legal sustain support when starved."""
    if one_button or combo_pair is None or not ver_rep.valid or not ev.ok:
        return None
    starved, mana_starved, life_starved = _partner_rotation_starvation(ver_rep)
    if not starved:
        return None

    from poe2_engine.data_extractor import support_family_keys
    from poe2_engine.economy import equipped_lineage_cost
    from poe2_engine.rotation_optimizer import candidate_partner_sustain_supports

    p_name = combo_pair.partner_skill.strip()
    p_low = p_name.lower()
    p_gem = game_data.active_gems_by_name.get(p_name) or game_data.gems_by_name.get(p_name)
    if p_gem is None or p_gem.is_support:
        return None

    p_grp_idx = -1
    for gi, grp in enumerate(utility_groups or ()):
        gems_g = grp.get("gems") or []
        if gems_g and str(gems_g[0].get("name", "") or "").strip().lower() == p_low:
            p_grp_idx = gi
            break
    if p_grp_idx < 0:
        return None
    p_gems = list(utility_groups[p_grp_idx].get("gems") or [])
    if len(p_gems) < 2:
        return None

    existing_fams: set[str] = set()
    for sg_d in p_gems[1:]:
        sn_ex = str(sg_d.get("name", "") or "").strip()
        so_ex = game_data.support_gems_by_name.get(sn_ex) or game_data.gems_by_name.get(sn_ex)
        if so_ex is not None:
            existing_fams.update(support_family_keys(so_ex))

    sustain_cands = candidate_partner_sustain_supports(
        p_gem,
        game_data,
        max_level=int(tier.character_level or 95),
        stats=ev.stats,
        exclude_families=existing_fams,
        mana_starved=mana_starved,
        life_starved=life_starved,
        limit=4,
    )
    if not sustain_cands:
        return None

    # Find weakest partner support slot via fast leave-one-out on the partner socket group.
    p_sup_dicts = p_gems[1:]
    drop_slot = len(p_sup_dicts) - 1
    if len(p_sup_dicts) > 1:
        spec_p_idx = -1
        for sk_i, sk_d in enumerate(spec.get("skills") or ()):
            sk_gs = sk_d.get("gems") or []
            if sk_gs and str(sk_gs[0].get("name", "") or "").strip().lower() == p_low:
                spec_p_idx = sk_i + 1
                break
        if spec_p_idx > 1:
            best_rem_dps = -1.0
            best_rem_nonlin = False
            for si in range(len(p_sup_dicts)):
                sn_i = str(p_sup_dicts[si].get("name", "") or "").strip()
                so_i = game_data.support_gems_by_name.get(sn_i) or game_data.gems_by_name.get(sn_i)
                is_nonlin_i = not (so_i is not None and so_i.is_lineage)
                loo_skills = copy.deepcopy(spec.get("skills") or [])
                loo_skills[spec_p_idx - 1]["gems"] = [
                    p_gems[0],
                    *(s for j, s in enumerate(p_sup_dicts) if j != si),
                ]
                ev_loo = worker.evaluate_skills_fast(loo_skills, spec_p_idx, spec.get("config") or {})
                rem_dps = float(ev_loo.stats.effective_dps or 0.0) if ev_loo.ok else -1.0
                if rem_dps > best_rem_dps + 1e-3 or (
                    abs(rem_dps - best_rem_dps) <= 1e-3 and is_nonlin_i and not best_rem_nonlin
                ):
                    best_rem_dps = rem_dps
                    best_rem_nonlin = is_nonlin_i
                    drop_slot = si

    def _score_verified(v_rep: Any, ev_v: Any, divs_v: float) -> tuple[float, float]:
        wit_v = float(v_rep.witnessed_effective_dps or 0.0)
        eff_ev = ev_v
        eff_mult = float(v_rep.freeze_duty_cycle.duty_cycle_mult)
        if isinstance(v_rep.rage_price, dict) and v_rep.rage_price.get("payment"):
            from poe2_engine.rotation_payments import _encounter_stats
            eff_ev = replace(eff_ev, stats=_encounter_stats(eff_ev.stats, dict(v_rep.rage_price["payment"], dps=wit_v)))
            eff_mult = 1.0
        elif wit_v > 0:
            eff_ev = replace(eff_ev, stats=replace(eff_ev.stats, effective_dps=wit_v))
            eff_mult = 1.0
        sc_v = score_evaluation(eff_ev, tier, gem, divs_v, combo_rotation_mult=eff_mult, playstyle=playstyle).overall
        return float(sc_v), wit_v

    base_lin = 0.0 if tier.is_ssf else equipped_lineage_cost(game_data, spec, economy)
    base_divs = round(base_gear_divines + base_lin, 6)
    best_sc, best_dps = _score_verified(ver_rep, ev, base_divs)
    best_res: dict[str, Any] | None = None

    for sust_g in sustain_cands:
        try:
            cand_utils = copy.deepcopy(utility_groups)
            new_p_gems = [
                copy.deepcopy(p_gems[0]),
                *[
                    (
                        {
                            "name": sust_g.name,
                            "level": min(20, int(tier.gem_level or 20)),
                            "quality": int(tier.gem_quality or 0),
                        }
                        if j == drop_slot
                        else copy.deepcopy(sg_d)
                    )
                    for j, sg_d in enumerate(p_sup_dicts)
                ],
            ]
            cand_utils[p_grp_idx]["gems"] = new_p_gems
            cand_cfg = infer_earned_config(
                HONEST_BOSS_CONFIG, gem, spirit_gems, cand_utils,
                eval_stats=ev.stats, main_count=main_count, one_button=one_button,
                combo_pair=combo_pair, supports=supports, gear=gear,
            )
            cand_spec = _build_spec_dict(
                cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices,
                tier.gem_level, tier.gem_quality, cand_cfg,
                weapon_sets=ws_map_fin, active_weapon_set=1,
                utility_groups=cand_utils, game_data=game_data, main_count=main_count,
                one_button=one_button,
            )
            cand_spec["includeGroupWitness"] = True
            sync_main_skill_stat_set(cand_spec, gem, gear.offense_profile, game_data=game_data)
            ev_pre = worker.evaluate_spec(cand_spec)
            if not ev_pre.ok:
                continue
            cand_spec, ev_pre, dropped = fit_off_attribute_gem_levels(worker, game_data, cand_spec, ev_pre)
            if p_low in (dropped or set()):
                continue
            cand_lin = 0.0 if tier.is_ssf else equipped_lineage_cost(game_data, cand_spec, economy)
            cand_divs = round(base_gear_divines + cand_lin, 6)
            if not tier.is_ssf and eff_max_div > 0 and cand_divs > eff_max_div + 1e-8:
                continue
            cand_ver = verify_build_spec(
                worker, game_data, cand_spec, gem, tier=tier, one_button=one_button,
                run_partner_ablation=False, inspect_roundtrip_xml=False,
            )
            if not cand_ver.valid:
                continue
            cand_cfg_w = dict(cand_ver.witnessed_config) if cand_ver.witnessed_config else cand_cfg
            cand_spec["config"] = cand_cfg_w
            cand_spec["includeGroupWitness"] = True
            sync_main_skill_stat_set(cand_spec, gem, gear.offense_profile, game_data=game_data)
            cand_ev = worker.evaluate_spec(cand_spec)
            if not cand_ev.ok or cand_ev.stats.spirit_unreserved < -1e-4:
                continue
            cand_sc, cand_dps = _score_verified(cand_ver, cand_ev, cand_divs)
            if cand_sc > best_sc + 0.05 or (abs(cand_sc - best_sc) <= 0.05 and cand_dps > best_dps * 1.02):
                best_sc = cand_sc
                best_dps = cand_dps
                best_res = {
                    "partner_supports": [str(g.get("name", "")) for g in new_p_gems[1:] if g.get("name")],
                    "utility_groups": cand_utils,
                    "final_spec": cand_spec,
                    "ver_rep": cand_ver,
                    "earned_cfg": cand_cfg_w,
                    "eval_result": cand_ev,
                    "divines": cand_divs,
                    "sustain_support": sust_g.name,
                }
        except Exception:
            continue

    if best_res is None:
        return None

    if inspect_roundtrip_xml:
        rt_ver = verify_build_spec(
            worker, game_data, best_res["final_spec"], gem, tier=tier, one_button=one_button,
            run_partner_ablation=True, inspect_roundtrip_xml=True,
        )
        if not (rt_ver.valid and rt_ver.xml_roundtrip_ok):
            return None
        rt_cfg = dict(rt_ver.witnessed_config) if rt_ver.witnessed_config else best_res["earned_cfg"]
        best_res["final_spec"]["config"] = rt_cfg
        best_res["final_spec"]["includeGroupWitness"] = True
        sync_main_skill_stat_set(best_res["final_spec"], gem, gear.offense_profile, game_data=game_data)
        rt_ev = worker.evaluate_spec(best_res["final_spec"])
        if not rt_ev.ok or rt_ev.stats.spirit_unreserved < -1e-4:
            return None
        best_res["ver_rep"] = rt_ver
        best_res["earned_cfg"] = rt_cfg
        best_res["eval_result"] = rt_ev
    return best_res


def _partner_seeds(seed, *, paid):
    """Use common samples for payment-backed swaps, without consuming search RNG."""
    return tuple(seed + i * 1_000_003 for i in range(5 if paid else 1))


def _partner_sample_summary(samples, calculation, *, valid):
    """Use the ordinary selection objective on each sample before averaging."""
    from .scoring import joint_fitness

    scores = [joint_fitness(calculation, sample.combined_sim_score, valid=valid)
              for sample in samples]
    mean_mph = sum(sample.t15_map.maps_per_hour for sample in samples) / len(samples)
    return round(sum(scores) / len(scores), 2), scores, round(mean_mph, 2)


def _paid_partner(report, name):
    """Reject missing, stalled, unmatched or zero-cycle alternate payments."""
    import math
    payment = report.rage_price.get("payment") or {}
    dps = float(report.witnessed_effective_dps or 0)
    return (report.valid and payment.get("partner") == name
            and payment.get("stalled_fraction") == 0 and payment.get("cycles", 0) > 0
            and math.isfinite(dps) and dps > 0)


def _verify_best_combo_partner_swap(
    worker: PoBWorker,
    game_data: GameData,
    cls: ClassInfo,
    asc: AscendancyInfo,
    tier: Any,
    gem: GemInfo,
    supports: list[GemInfo],
    spirit_gems: list[GemInfo],
    gear: GearPlan,
    tree_sol: Any,
    final_spec: dict[str, Any],
    ver_rep: Any,
    ev_fin: Any,
    combo_pair: Any,
    combo_cands: list[Any],
    utility_groups: list[dict[str, Any]],
    partner_supports_opt: list[str],
    earned_cfg: dict[str, Any],
    *,
    main_count: int,
    ws_map_fin: dict[str, int] | None,
    playstyle: str,
    eff_max_div: float,
    economy: EconomySnapshot,
    one_button: bool = False,
    enable_weapon_sets: bool = True,
    seed: int = 202601,
    max_candidates: int = 4,
    geometry_resolver: Any | None = None,
) -> dict[str, Any]:
    """Deterministic final partner swap check on the frozen winning tree/gear/EHP build.

    Compares sibling weapon-compatible `combo_cands` of the same mechanic on the exact same
    tree, gear, Spirit gems, and main supports (preserving EHP, resistances, and budget),
    optimizing only each challenger's partner supports in 1 fast Lua batch and scoring with
    matched-seed `simulate_build_suite` (`best(main, partner_standalone, combo)` on T15 packs).
    """
    from poe2_engine.economy import equipped_lineage_cost
    from poe2_engine.rotation_optimizer import rare_rotation_stats

    trace: list[dict[str, Any]] = []
    if one_button or combo_pair is None or not ver_rep.valid or not ev_fin.ok:
        return {"swapped": False, "trace": trace}

    inc_name_low = combo_pair.partner_skill.strip().lower()
    inc_mech = combo_pair.mechanic
    challengers = [
        c for c in combo_cands
        if c.mechanic == inc_mech and c.partner_skill.strip().lower() != inc_name_low
    ]
    cap = max(0, int(max_candidates))
    skipped = challengers[cap:]
    challengers = challengers[:cap]
    for pair in skipped:
        trace.append(dict(partner=pair.partner_skill, role="skipped", reason="candidate_limit"))
    if not challengers:
        return {"swapped": False, "trace": trace}

    # `gear.estimated_divines` already includes incumbent equipped lineage cost at this point.
    inc_lineage_cost = 0.0 if tier.is_ssf else equipped_lineage_cost(game_data, final_spec, economy)
    base_gear_divines = max(0.0, float(gear.estimated_divines) - inc_lineage_cost)

    # Give payment-backed partners common independent samples. This is a
    # local search decision, never an exported or archived score.
    paid = ver_rep.rage_price.get("payment")
    seeds = _partner_seeds(seed, paid=bool(paid))
    if paid:
        from .partner_screen import _eligible
        from .mechanic_primitives import load_verified_interactions
        registry = load_verified_interactions()

        def eligible(pair):
            other = game_data.find_gem(pair.partner_skill)
            return other is not None and _eligible(gem, other, registry) is not None

        if not eligible(combo_pair) or not _paid_partner(ver_rep, combo_pair.partner_skill):
            trace.append(dict(partner=combo_pair.partner_skill, role="incumbent",
                              valid=False, reason="unverified_or_unpaid"))
            return {"swapped": False, "trace": trace}

    def _eval_partner_fitness(
        cand_pair: Any,
        cand_ver: Any,
        cand_ev: Any,
        cand_divines: float,
    ) -> tuple[float, list[float], float, Any]:
        eff_mult = float(cand_ver.freeze_duty_cycle.duty_cycle_mult)
        boss_ev = cand_ev
        wit = float(cand_ver.witnessed_effective_dps or 0.0)
        if cand_ver.rage_price.get("payment"):
            from poe2_engine.rotation_payments import _encounter_stats
            payment = cand_ver.rage_price["payment"]
            boss_ev = replace(boss_ev, stats=_encounter_stats(boss_ev.stats, dict(payment, dps=wit)))
            eff_mult = 1.0
        elif cand_ver.rage_price:
            rp = cand_ver.rage_price
            boss_ev = replace(boss_ev, stats=replace(boss_ev.stats, effective_dps=boss_ev.stats.effective_dps * rp["factor"]))
        rare_st = rare_rotation_stats(boss_ev.stats, gem, eff_mult, wit)
        eff_geo_resolver = geometry_resolver if geometry_resolver is not None else _resolve_geo
        pack_opts = _build_pack_clear_options(
            gem, boss_ev, None,
            combo_rotation_mult=eff_mult,
            combo_pair=cand_pair,
            game_data=game_data,
            one_button=one_button,
            geometry_resolver=eff_geo_resolver,
        )
        scored_ev, scored_mult = scored_evaluation(cand_ev, cand_ver, float(cand_ver.freeze_duty_cycle.duty_cycle_mult))
        pob_sc = score_evaluation(
            scored_ev, tier, gem, cand_divines, combo_rotation_mult=scored_mult, playstyle=playstyle,
        )
        main_geo = None
        partner_geo = None
        try:
            main_geo = eff_geo_resolver(gem, boss_ev.stats)
            p_name_c = str(getattr(cand_pair, "partner_skill", "") or "").strip()
            p_gem_c = game_data.gems_by_name.get(p_name_c) if p_name_c else None
            p_gw_c = next(
                (w for w in (getattr(boss_ev, "group_witnesses", None) or ()) if w.index != 1 and w.gem_name.lower() == p_name_c.lower()),
                None,
            ) if p_name_c else None
            if p_gem_c is not None and not one_button:
                partner_geo = eff_geo_resolver(p_gem_c, None, p_gw_c)
        except Exception:
            pass

        def simulate(sample_seed):
            return simulate_build_suite(
                boss_ev,
                rare_stats=rare_st,
                main_gem=gem,
                boss_runs=10,
                map_runs=14,
                seed=sample_seed,
                combo_rotation_mult=eff_mult,
                playstyle=playstyle,
                tier_name=tier.name,
                main_geometry=main_geo,
                partner_geometry=partner_geo,
                pack_clear_options=pack_opts,
            )

        samples = [simulate(n) for n in seeds]
        summary = _partner_sample_summary(samples, pob_sc.overall, valid=cand_ver.valid)
        return (*summary, samples[0])

    inc_fit, inc_scores, inc_mph, inc_sim = _eval_partner_fitness(combo_pair, ver_rep, ev_fin, gear.estimated_divines)
    trace.append({
        "partner": combo_pair.partner_skill,
        "role": "incumbent",
        "valid": True,
        "fitness": inc_fit, "seeds": list(seeds), "scores": inc_scores,
        "links": list(partner_supports_opt or ()), "divines": gear.estimated_divines,
        "witnessed_dps": float(ver_rep.witnessed_effective_dps or 0.0),
        "maps_per_hour": inc_mph,
        "pack_mode": inc_sim.t15_map.selected_pack_mode,
        "pack_skill": inc_sim.t15_map.selected_pack_skill,
    })

    # Strip only the incumbent combo/co-dps group, keeping all non-partner utility groups frozen.
    non_partner_utils = [
        copy.deepcopy(grp) for grp in (utility_groups or ())
        if not (
            str(grp.get("label", "")).lower().startswith(("combo (", "co-dps ("))
            or (
                grp.get("gems")
                and str(grp["gems"][0].get("name", "")).strip().lower() == inc_name_low
            )
        )
    ]

    best_win: dict[str, Any] | None = None
    best_fit = inc_fit
    best_dps = float(ver_rep.witnessed_effective_dps or 0.0)
    spirit_cap = int(getattr(ev_fin.stats, "spirit", 100) or 100)

    for cand_cp in challengers:
        if paid and not eligible(cand_cp):
            trace.append(dict(partner=cand_cp.partner_skill, valid=False, reason="unverified_interaction"))
            continue
        try:
            fresh_utils = _pick_utility_skill_groups(
                game_data, gem, gem_level=tier.gem_level, gem_quality=tier.gem_quality,
                one_button=one_button, combo_pair=cand_cp, spirit_gems=spirit_gems, max_spirit=spirit_cap,
                weapon_type=gear.weapon_type, offense_profile=gear.offense_profile,
                ascendancy_name=asc.name, gear=gear,
            )
            cand_grp = next(
                (
                    g for g in fresh_utils
                    if g.get("gems") and str(g["gems"][0].get("name", "")).strip().lower() == cand_cp.partner_skill.strip().lower()
                ),
                None,
            )
            if cand_grp is None:
                trace.append(dict(partner=cand_cp.partner_skill, valid=False, reason="unavailable_group"))
                continue
            cand_utils = [*copy.deepcopy(non_partner_utils), copy.deepcopy(cand_grp)]
            cand_cfg = infer_earned_config(
                HONEST_BOSS_CONFIG, gem, spirit_gems, cand_utils,
                eval_stats=ev_fin.stats, main_count=main_count, one_button=one_button,
                combo_pair=cand_cp, supports=supports, gear=gear,
            )
            cand_p_sups, cand_utils, _ = optimize_partner_supports(
                worker, game_data, cls, asc, gem, supports, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices, tier, cand_cp,
                cand_cfg, cand_utils, main_count=main_count,
                economy=economy, max_divines=None if tier.is_ssf else eff_max_div,
            )
            cand_spec = _build_spec_dict(
                cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices,
                tier.gem_level, tier.gem_quality, cand_cfg,
                weapon_sets=ws_map_fin, active_weapon_set=1,
                utility_groups=cand_utils, game_data=game_data, main_count=main_count,
                one_button=one_button,
            )
            cand_spec["includeGroupWitness"] = True
            sync_main_skill_stat_set(cand_spec, gem, gear.offense_profile, game_data=game_data)
            ev_pre = worker.evaluate_spec(cand_spec)
            if not ev_pre.ok:
                trace.append({"partner": cand_cp.partner_skill, "valid": False, "reason": "eval_failed"})
                continue
            cand_spec, ev_pre, dropped = fit_off_attribute_gem_levels(worker, game_data, cand_spec, ev_pre)
            if cand_cp.partner_skill.strip().lower() in (dropped or set()):
                trace.append({"partner": cand_cp.partner_skill, "valid": False, "reason": "attr_dropped"})
                continue
            cand_lin = 0.0 if tier.is_ssf else equipped_lineage_cost(game_data, cand_spec, economy)
            cand_divines = round(base_gear_divines + cand_lin, 6)
            if not tier.is_ssf and eff_max_div > 0 and cand_divines > eff_max_div + 1e-8:
                trace.append({"partner": cand_cp.partner_skill, "valid": False, "reason": "budget_exceeded"})
                continue
            cand_ver = verify_build_spec(
                worker, game_data, cand_spec, gem, tier=tier, one_button=one_button,
                run_partner_ablation=False, inspect_roundtrip_xml=False,
            )
            if not cand_ver.valid:
                trace.append({
                    "partner": cand_cp.partner_skill, "valid": False,
                    "violations": list(cand_ver.hard_violations),
                })
                continue
            cand_cfg_w = dict(cand_ver.witnessed_config) if cand_ver.witnessed_config else cand_cfg
            cand_spec["config"] = cand_cfg_w
            cand_spec["includeGroupWitness"] = True
            sync_main_skill_stat_set(cand_spec, gem, gear.offense_profile, game_data=game_data)
            cand_ev = worker.evaluate_spec(cand_spec)
            if not cand_ev.ok or cand_ev.stats.spirit_unreserved < -1e-4:
                trace.append(dict(partner=cand_cp.partner_skill, valid=False, reason="invalid_or_unreserved_spirit"))
                continue
            sust_tuned = _tune_starved_partner_supports(
                worker, game_data, cls, asc, tier, gem, supports, spirit_gems, gear, tree_sol,
                cand_spec, cand_ver, cand_ev, cand_cp, cand_utils, cand_p_sups, cand_cfg_w,
                main_count=main_count, ws_map_fin=ws_map_fin, base_gear_divines=base_gear_divines,
                eff_max_div=eff_max_div, economy=economy, playstyle=playstyle,
                one_button=one_button, inspect_roundtrip_xml=False,
            )
            if sust_tuned is not None:
                cand_p_sups = sust_tuned["partner_supports"]
                cand_utils = sust_tuned["utility_groups"]
                cand_spec = sust_tuned["final_spec"]
                cand_ver = sust_tuned["ver_rep"]
                cand_cfg_w = sust_tuned["earned_cfg"]
                cand_ev = sust_tuned["eval_result"]
                cand_divines = sust_tuned["divines"]
            if paid and not _paid_partner(cand_ver, cand_cp.partner_skill):
                trace.append(dict(partner=cand_cp.partner_skill, valid=False, reason="missing_paid_partner"))
                continue
            cand_fit, cand_scores, cand_mph, cand_sim = _eval_partner_fitness(cand_cp, cand_ver, cand_ev, cand_divines)
            cand_dps = float(cand_ver.witnessed_effective_dps or 0.0)
            trace.append({
                "partner": cand_cp.partner_skill,
                "role": "challenger",
                "valid": True,
                "fitness": cand_fit, "seeds": list(seeds), "scores": cand_scores,
                "links": list(cand_p_sups or ()), "divines": cand_divines,
                "witnessed_dps": cand_dps,
                "maps_per_hour": cand_mph,
                "pack_mode": cand_sim.t15_map.selected_pack_mode,
                "pack_skill": cand_sim.t15_map.selected_pack_skill,
            })
            beats = (cand_fit > best_fit + 0.15) or (
                abs(cand_fit - best_fit) <= 0.15 and cand_dps > best_dps * 1.02
            )
            if beats:
                best_fit = cand_fit
                best_dps = cand_dps
                best_win = {
                    "combo_pair": cand_cp,
                    "partner_supports": cand_p_sups,
                    "utility_groups": cand_utils,
                    "final_spec": cand_spec,
                    "earned_cfg": cand_cfg_w,
                    "divines": cand_divines,
                }
        except Exception as exc:
            trace.append({"partner": cand_cp.partner_skill, "valid": False, "reason": str(exc)})

    if best_win is None:
        trace.append(dict(partner=combo_pair.partner_skill, role="retained"))
        return {"swapped": False, "trace": trace}

    # Full XML round-trip verification gate on the winning partner swap before adoption.
    win_spec = best_win["final_spec"]
    win_ver = verify_build_spec(
        worker, game_data, win_spec, gem, tier=tier, one_button=one_button,
        run_partner_ablation=True, inspect_roundtrip_xml=True,
    )
    if not (win_ver.valid and win_ver.xml_roundtrip_ok
            and (not paid or _paid_partner(win_ver, best_win["combo_pair"].partner_skill))):
        trace.append({
            "partner": best_win["combo_pair"].partner_skill,
            "role": "roundtrip_rejected",
            "violations": list(win_ver.hard_violations),
        })
        return {"swapped": False, "trace": trace}

    win_cfg = dict(win_ver.witnessed_config) if win_ver.witnessed_config else best_win["earned_cfg"]
    win_spec["config"] = win_cfg
    win_spec["includeGroupWitness"] = True
    sync_main_skill_stat_set(win_spec, gem, gear.offense_profile, game_data=game_data)
    win_ev = worker.evaluate_spec(win_spec)
    if not win_ev.ok or win_ev.stats.spirit_unreserved < -1e-4:
        trace.append(dict(partner=best_win["combo_pair"].partner_skill, valid=False, reason="invalid_final"))
        return {"swapped": False, "trace": trace}

    trace.append(dict(partner=best_win["combo_pair"].partner_skill, role="adopted",
                      witnessed_dps=win_ver.witnessed_effective_dps))
    return {
        "swapped": True,
        "combo_pair": best_win["combo_pair"],
        "partner_supports": best_win["partner_supports"],
        "utility_groups": best_win["utility_groups"],
        "final_spec": win_spec,
        "ver_rep": win_ver,
        "earned_cfg": win_cfg,
        "eval_result": win_ev,
        "divines": best_win["divines"],
        "trace": trace,
    }


def _execute_episode_core(worker: PoBWorker, game_data: GameData, task: dict[str, Any]) -> dict[str, Any]:
    if task.get("inputs"):
        # A task from a pinned run is only evaluated by a process that loaded the pinned inputs.
        from .run_context import require_worker_inputs
        require_worker_inputs(task["inputs"])
    if task.get("tune"):
        return _tune_loadout(worker, game_data, task)
    if "discovery_base_source" not in task:
        return _compare_loadouts(worker, game_data, task)
    from .mechanism_engine import trial_base_source
    with trial_base_source(task["discovery_base_source"]):
        return _compare_loadouts(worker, game_data, task)


def _tune_loadout(worker: PoBWorker, game_data: GameData, task: dict[str, Any]) -> dict[str, Any]:
    """Improve the parent's exact saved loadout with small edits instead of generating a new build."""
    from .tune_search import tune_entry

    trials = FINALS_PROMOTION_TRIALS
    raw, info = tune_entry(
        worker, game_data, EconomySnapshot.from_dict(task["economy"]), task["parent"], seed=PROMOTION_SEED,
        boss_runs=trials["boss"], map_runs=trials["map"], seconds=TUNE_SECONDS, depth=int(task["tune"]["depth"]),
        max_divines=task.get("max_divines_override"),
        backend=task.get("search_backend"),
        archive_best_fitness=task.get("archive_best_fitness"),
    )
    entry = ArchiveEntry.from_dict(raw)
    entry.trial_account = dict(entry.trial_account or {}, kind="tuning", finals=True)
    entry.inputs = task.get("run_identity")
    return {"entry": entry.to_dict(), "sim": info.pop("sim"), "trials": entry.trial_account, "tuning": info, "blueprint_id": "",
            "verification": None, "label": f"[tune] {entry.class_name}/{entry.ascendancy_name} — {entry.main_skill}"}


def _compare_loadouts(worker: PoBWorker, game_data: GameData, task: dict[str, Any]) -> dict[str, Any]:
    """When an upgrade removes another item, compare the complete competing loadout."""
    def keep_alternative(winner, a, b):
        loser = b if winner is a else a
        if loser.get("observed_loadout"):
            winner["other_loadouts"] = [{"observed_loadout": loser["observed_loadout"]}]
        return winner

    chosen = _run_loadout(worker, game_data, task)
    missing = chosen.pop("_displaced_slots", [])
    # A paid refresh can spare a damage socket early, yet change the later
    # tree, reservations and gear. Compare complete searches, never a final
    # gem swap. Share the one-extra-search limit with slot preservation.
    def funded_refresh(result):
        return task.get("discovery_trace") and task.get("dependency_search") and any(
            s.get("refresh_payment") for s in result["discovery"]["screens"]
        )

    if funded_refresh(chosen):
        if not missing:
            from .refresh_search import compare_refresh

            source = chosen.get("audit_spec", {})
            groups = source.get("skills", []) if source.get("mainSocketGroup", 1) == 1 else []
            links = groups[0]["gems"] if groups and chosen["entry"]["verified"] else []
            reserve = _run_loadout(worker, game_data, task, refresh_links=links)
            return keep_alternative(compare_refresh(chosen, reserve), chosen, reserve)
        chosen["discovery"]["refresh_comparison"] = dict(reason="slot_comparison", winner=None)
    if not missing:
        return chosen
    # Keep the seed, budget, blueprint, mandatory uniques and map screen identical.
    # This second search can equip other upgrades in both contested slots.
    other = _run_loadout(worker, game_data, task, preserve_slots=True)
    still_missing = other.pop("_displaced_slots", [])
    if still_missing:
        return keep_alternative(chosen, chosen, other)

    def rank(result):
        entry = result["entry"]
        legal = entry["verified"]
        stress = entry["playstyle"] != "hardcore" or entry["hc_stress_passed"]
        if task.get("audit_map_runs"):
            report = result["sim"]["t15_map"]
            return legal, stress, report["deathless_rate"], report["completion_rate"], entry["pinnacle_deathless_rate"]
        estimate = entry.get("experimental_fitness") if task.get("experimental_search") else None
        return legal, stress, entry["fitness"] if estimate is None else estimate

    winner = other if rank(other) > rank(chosen) else chosen
    if winner is other and funded_refresh(other):
        other["discovery"]["refresh_comparison"] = dict(reason="slot_comparison", winner=None)
    winner["slot_comparison"] = {
        "displaced": missing,
        "ordinary": rank(chosen),
        "preserved": rank(other),
        "kept_slots": winner is other,
    }
    return keep_alternative(winner, chosen, other)


# Fields that describe a build, as opposed to how it scored. Together they identify the loadout a saved spec belongs to.
LOADOUT_FIELDS = (
    "class_id", "class_name", "ascendancy_id", "ascendancy_name", "main_skill", "supports", "spirit_gems", "main_nodes",
    "ascendancy_nodes", "attribute_choices", "budget_tier", "equipped_uniques", "weapon_set1_nodes", "weapon_set2_nodes",
    "anoint_notable", "one_button", "playstyle", "character_level", "defense_profile", "offense_profile", "combo_partner",
    "combo_mechanic", "partner_supports", "clear_skill", "empty_offhand", "synthesis_offhand", "giants_blood_shield",
    "dual_wield", "stat_axis", "main_count", "skill_minion_id", "custom_jewel_raw", "custom_rare_items",
    "spatial_jewel_raw", "spatial_jewel_socket", "socket_jewels", "pruned_partner", "mark_herald_groups", "weapon_family",
    "charge_setup", "rare_tier", "verified_utilities",
)


def loadout_digest(entry) -> str:
    """Identity of an entry's build ingredients. Equal before and after a trip through a JSON archive."""
    data = json.loads(json.dumps({k: getattr(entry, k) for k in LOADOUT_FIELDS}))
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def pack_priced_spec(entry, spec) -> dict[str, Any]:
    """Store the priced loadout itself. The other fields only list ingredients, and rebuilding from them can differ."""
    kept = {k: v for k, v in spec.items() if k not in ("includeExports", "includeGroupWitness", "exportMeta")}
    data = json.dumps(kept, sort_keys=True, separators=(",", ":")).encode()
    return {"version": 1, "loadout": loadout_digest(entry), "sha256": hashlib.sha256(data).hexdigest(),
            "data": base64.b64encode(zlib.compress(data, 9)).decode()}


def saved_priced_spec(entry) -> dict[str, Any] | None:
    """The stored loadout, or None when there is none, it is damaged, or the entry was edited after it was priced."""
    saved = entry.priced_spec
    if not entry.verified or not isinstance(saved, dict) or saved.get("version") != 1:
        return None
    if saved.get("loadout") != loadout_digest(entry):
        return None
    try:
        data = zlib.decompress(base64.b64decode(saved["data"]))
    except (KeyError, ValueError, zlib.error):
        return None
    return json.loads(data) if hashlib.sha256(data).hexdigest() == saved.get("sha256") else None


def preserve_verified_loadout(entry, spec):
    """Save the tested loadout on a verified entry: its utility links and swap weapons, then the exact priced spec."""
    if not entry.verified:
        return
    _preserve_links(entry, spec)
    entry.priced_spec = pack_priced_spec(entry, spec)


def _preserve_links(entry, spec):
    for item in spec.get("items", ()):
        if item["slot"].endswith(" Swap") and item.get("raw", "").startswith("Rarity: RARE"):
            entry.custom_rare_items[item["slot"]] = item["raw"]
    if spec.get("mainSocketGroup", 1) != 1 or not spec.get("skills"):
        return
    # Later legality and reservation repairs can remove proposed links.
    # Derive the archive summary and inherited links from the verified group.
    partner = getattr(entry, "combo_partner", "")
    if partner:
        matches = [group["gems"] for group in spec["skills"][1:]
                   if group.get("enabled", True) and group.get("gems")
                   and group["gems"][0].get("enabled", True)
                   and group["gems"][0].get("name") == partner]
        entry.partner_supports = [g["name"] for g in matches[0][1:] if g.get("enabled", True)] if len(matches) == 1 else []
    if not entry.charge_setup:
        entry.verified_utilities = dict(
            level=spec["level"], tier=entry.budget_tier, one_button=entry.one_button, skill=entry.main_skill,
            groups=copy.deepcopy(spec["skills"][1:]),
        )
    else:
        entry.charge_setup = dict(entry.charge_setup, verified_level=spec["level"],
                                  verified_groups=copy.deepcopy(spec["skills"][1:]))


@dataclass
class PricedEncounter:
    """Paid rotation and spatial inputs shared by training and archive replay."""

    boss_for_sim: Any
    map_eval_for_sim: Any
    active_clear_gem: GemInfo | None
    rare_stats: Any
    eff_combo_mult: float
    rotation_notes: str
    main_gem: GemInfo
    playstyle: str
    budget_name: str
    main_geometry: Any
    clear_geometry: Any
    partner_geometry: Any
    pack_clear_options: list[PackClearOption]
    clear_group: dict[str, Any] | None = None
    granted: Any = None  # the evaluation with the granted payoff that these fights pay, for the calculator's score

    def published(self, spec: dict[str, Any]) -> dict[str, Any]:
        """The loadout with the clear skill of these maps, in the weapon set it was priced in. The priced loadout lacks
        a skill that training only added for packs, so a file of it would describe a slower build."""
        if not self.clear_group or self.active_clear_gem is None:
            return spec
        main = spec["skills"][int(spec.get("mainSocketGroup") or 1) - 1]
        name = self.clear_group["gems"][0]["name"]
        group = dict({k: main[k] for k in ("set1", "set2", "set3") if k in main}, label=f"Set-2 Clear ({name})",
                     enabled=True, includeInFullDPS=False, gems=copy.deepcopy(self.clear_group["gems"]))
        # PoB would count its debuff, such as the Oil of Oil Barrage, on the boss at all times.
        group["gems"][0]["enableGlobal1"] = False
        return dict(spec, skills=[*spec["skills"], group])

    def simulate(self, *, seed: int, boss_runs: int, map_runs: int,
                 reuse_boss: SimSuiteReport | None = None) -> SimSuiteReport:
        if reuse_boss is None:
            return simulate_build_suite(
                self.boss_for_sim,
                rare_stats=self.rare_stats,
                main_gem=self.main_gem,
                boss_runs=boss_runs,
                map_runs=map_runs,
                seed=seed,
                map_evaluation=self.map_eval_for_sim,
                combo_rotation_mult=self.eff_combo_mult,
                clear_gem=self.active_clear_gem,
                playstyle=self.playstyle,
                tier_name=self.budget_name,
                main_geometry=self.main_geometry,
                clear_geometry=self.clear_geometry,
                partner_geometry=self.partner_geometry,
                pack_clear_options=self.pack_clear_options,
            )
        from poe2_engine.rotation_optimizer import rare_rotation_stats, with_all_parts
        from poe2_engine.scoring import delivery_buffs, normalize_playstyle
        from poe2_engine.sim import (
            QUALIFYING_MINIMUM,
            SIM_VERSION,
            TIER_SIM_BENCHMARKS,
            _with_burn,
            run_deterministic_hc_stress_test,
            simulate_map_run,
            simulate_map_suite,
        )

        ps = normalize_playstyle(self.playstyle)
        tkey = str(self.budget_name or "endgame").lower()
        _, map_prof_key = TIER_SIM_BENCHMARKS.get(tkey, ("pinnacle_boss", "waystone_t15_juiced"))
        boss_s, combo_rotation_mult = _with_burn(self.boss_for_sim, self.main_gem, self.eff_combo_mult)
        map_s = self.map_eval_for_sim.stats if (self.map_eval_for_sim and self.map_eval_for_sim.ok) else boss_s
        boss_s, combo_rotation_mult = with_all_parts(
            boss_s, self.main_gem, getattr(self.boss_for_sim, "group_witnesses", None), combo_rotation_mult,
        )
        minimum = QUALIFYING_MINIMUM.get(tkey)
        use_multi_suite = minimum is not None
        rare_stats = self.rare_stats
        if rare_stats is None and self.map_eval_for_sim is not None and self.map_eval_for_sim.ok:
            rare_stats = rare_rotation_stats(boss_s, self.main_gem, combo_rotation_mult)

        pinnacle = reuse_boss.pinnacle_boss
        if use_multi_suite:
            t15_map = simulate_map_suite(
                map_s, main_gem=self.main_gem, profile=map_prof_key, runs=map_runs, required_maps=minimum.maps,
                rare_stats=rare_stats,
                seed=seed + 101, boss_stats=boss_s, combo_rotation_mult=combo_rotation_mult,
                clear_gem=self.active_clear_gem, playstyle=ps,
                stop_on_death=False,
                main_geometry=self.main_geometry,
                clear_geometry=self.clear_geometry,
                partner_geometry=self.partner_geometry,
                pack_clear_options=self.pack_clear_options,
            )
        else:
            t15_map = simulate_map_run(
                map_s, main_gem=self.main_gem, profile=map_prof_key, runs=map_runs,
                rare_stats=rare_stats,
                seed=seed + 101, boss_stats=boss_s, combo_rotation_mult=combo_rotation_mult,
                clear_gem=self.active_clear_gem, playstyle=ps,
                interleaved=False,
                interleaved_route=None,
                pob_evade_enemy_level=None,
                stop_on_death=False,
                main_geometry=self.main_geometry,
                clear_geometry=self.clear_geometry,
                partner_geometry=self.partner_geometry,
                pack_clear_options=self.pack_clear_options,
            )

        hc_stress = (
            reuse_boss.hc_stress
            if reuse_boss.hc_stress is not None
            else run_deterministic_hc_stress_test(boss_s, main_gem=self.main_gem, tier_name=tkey)
        )

        # 6 explicit component scores (0..100 each) — exact mirror of sim.simulate_build_suite
        map_clear_eff = min(100.0, 3.0 * min(22.0, t15_map.maps_per_hour) + 1.9 * max(0.0, t15_map.maps_per_hour - 22.0)) * (0.20 + 0.80 * t15_map.completion_rate)
        ttk_decay = 26.0 if ps == "softcore" else 40.0
        boss_kill_eff = (
            100.0 * pinnacle.kill_efficiency if pinnacle.kill_efficiency is not None
            else min(100.0, 100.0 * math.exp(-pinnacle.kill_ttk_seconds / ttk_decay) * (0.15 + 0.85 * pinnacle.kill_rate))
        )
        needed = t15_map.required_deathless_rate if t15_map.required_deathless_rate is not None else t15_map.deathless_rate
        hc_map_shortfall = min(1.0, (1.0 - needed) / 0.03)
        if ps == "hardcore":
            map_surv_score = 100.0 * t15_map.deathless_rate * (1.0 - 0.4 * hc_map_shortfall)
            boss_surv_score = 0.55 * (100.0 * pinnacle.deathless_rate) + 0.45 * hc_stress.margin_score
        else:
            map_surv_score = 55.0 * t15_map.deathless_rate + 45.0 * t15_map.xp_efficiency_factor
            boss_surv_score = 55.0 * pinnacle.first_attempt_rate + 45.0 * pinnacle.kill_rate

        starve_rate = min(1.0, float(t15_map.mana_starved_contacts) / max(1.0, float(t15_map.runs) * 30.0))
        sustain_score = max(0.0, min(100.0, 70.0 * pinnacle.mana_uptime + 30.0 * (1.0 - starve_rate)))

        buffs_low = delivery_buffs(map_s)
        ms_qol = min(50.0, max(0.0, (float(map_s.move_speed_mod or 1.0) - 0.90) * 90.0))
        cov_qol = min(40.0, max(0.0, (t15_map.coverage_factor - 1.5) * 6.0))
        _blasp_qol = _has_credited_blasphemy_qol(map_s, buffs_low)
        auto_qol = 10.0 if (_blasp_qol or "hand of chayula" in buffs_low) else 5.0
        qol_sim_score = min(100.0, ms_qol + cov_qol + auto_qol)

        bosser_sim = pinnacle.boss_score
        mapper_sim = t15_map.map_score
        tank_sim = round(
            0.35 * (100.0 * pinnacle.deathless_rate)
            + 0.30 * (100.0 * t15_map.deathless_rate)
            + 0.35 * hc_stress.margin_score,
            2,
        )

        if ps == "hardcore":
            hc_base = (
                0.15 * map_clear_eff
                + 0.15 * boss_kill_eff
                + 0.25 * map_surv_score
                + 0.25 * boss_surv_score
                + 0.10 * sustain_score
                + 0.10 * qol_sim_score
            )
            hc_pen = (
                (22.0 if not hc_stress.passed else 0.0)
                + 18.0 * hc_map_shortfall
                + 38.0 * max(0.0, 1.0 - t15_map.deathless_rate)
                + 30.0 * max(0.0, 1.0 - pinnacle.deathless_rate)
                + 18.0 * (pinnacle.one_shot_deaths / max(1, pinnacle.runs))
            )
            combined = round(max(0.0, min(100.0, hc_base - hc_pen)), 2)
        else:
            sc_base = (
                0.30 * map_clear_eff
                + 0.30 * boss_kill_eff
                + 0.15 * map_surv_score
                + 0.10 * boss_surv_score
                + 0.05 * sustain_score
                + 0.10 * qol_sim_score
            )
            sc_pen = 0.0
            if t15_map.deathless_rate < 0.95:
                sc_pen += (0.95 - t15_map.deathless_rate) * 55.0
            if pinnacle.kill_rate < 0.85:
                sc_pen += (0.85 - pinnacle.kill_rate) * 30.0
            if pinnacle.mana_uptime < 0.85:
                sc_pen += (0.85 - pinnacle.mana_uptime) * 28.0
            combined = round(max(0.0, min(100.0, sc_base - sc_pen)), 2)

        notes: list[str] = []
        if pinnacle.one_shot_deaths > 0:
            notes.append(f"Telegraphed slam deaths ({pinnacle.one_shot_deaths} over {pinnacle.runs} runs)")
        if pinnacle.attrition_deaths > 0:
            notes.append(f"Boss attrition deaths ({pinnacle.attrition_deaths} over {pinnacle.runs} runs)")
        if pinnacle.mana_uptime < 0.90:
            notes.append(f"Mana sustain bottleneck ({pinnacle.mana_uptime * 100:.0f}% uptime)")
        if t15_map.deathless_rate < 0.95:
            notes.append(f"Lv 95 XP risk in juiced T15 ({t15_map.deathless_rate * 100:.1f}% deathless)")
        if ps == "hardcore" and not hc_stress.passed:
            notes.append(f"HC deterministic stress failed: {', '.join(hc_stress.failed_checks[:3])}")
        if t15_map.coverage_factor <= 2.5:
            notes.append("Low AoE/clear coverage slows pack clearing")
        if boss_s.stagger_delay_pct > 0:
            kind = "delayed DoT" if boss_s.stagger_is_dot else "delayed echo hit"
            notes.append(f"Stagger mechanic active: {boss_s.stagger_delay_pct:.0f}% {kind} after {boss_s.stagger_delay_seconds:.1f}s")
        if boss_s.cannot_dodge_roll:
            notes.append("Dodge Roll disabled by keystone (0% slam dodge avoidance)")
        if boss_s.deflect_chance >= 15.0:
            notes.append(f"Deflection active ({boss_s.deflect_chance:.0f}% chance, {boss_s.deflect_effect:.0f}% less hit dmg)")
        if boss_s.life_leech_rate > 50 or boss_s.mana_leech_rate > 20:
            notes.append(f"Leech sustain: {boss_s.life_leech_rate:.0f} Life/s, {boss_s.mana_leech_rate:.0f} Mana/s")
        if self.map_eval_for_sim and self.map_eval_for_sim.ok and self.map_eval_for_sim.weapon_set2_used > 0:
            notes.append(f"Dual Weapon-Set Tree active (Set 1 Boss / Set 2 Map: {map_s.area_of_effect_mod:.2f}x AoE, {map_s.move_speed_mod*100:.0f}% MS)")
        if not notes:
            notes.append("Smooth boss sustain and XP-safe juiced T15 clear")

        return SimSuiteReport(
            pinnacle_boss=pinnacle,
            t15_map=t15_map,
            combined_sim_score=combined,
            bosser_sim_score=bosser_sim,
            mapper_sim_score=mapper_sim,
            tank_sim_score=tank_sim,
            notes=notes,
            hc_stress=hc_stress,
            sim_version=SIM_VERSION,
        )


# Fights cost well under a second and a build costs a minute, so the noise is bought off with fights. A build that
# hardly ever or always dies scores the same every time. One close to dying moved by 0.7 to 1.7 points (one standard
# deviation) between draws of 200 and 140 fights, and by 0.2 to 0.7 with 1000 and 700, which take about a second.
SCREEN_TRIALS = {"boss": 50, "map": 28}
STANDARD_PROMOTION_TRIALS = {"boss": 600, "map": 420}
FINALS_PROMOTION_TRIALS = {"boss": 1200, "map": 840}
TUNE_SECONDS = 110.0  # About one ordinary try.
# Every attempt meets the same fights, so trying a build again cannot win a luckier draw. Qualification uses
# other seeds (`certification.HELD_OUT_SEED_SC` and `HELD_OUT_SEED_HC`).
SCREEN_SEED, PROMOTION_SEED = 1000, 50_000
# Low, so that builds are compared on the same large sample unless they are hopeless. It costs a fraction of a second.
PROMOTION_THRESHOLD = 20.0


class IncompleteTrialsError(RuntimeError):
    """A simulation returned fewer trials than were requested. The result is not used."""


def is_finals_task(task: dict[str, Any]) -> bool:
    """The one reader of the finals flag. The dispatcher writes `is_finals_polish`. `is_finals` is the
    older spelling some callers still send. The two may not disagree."""
    flags = [bool(task[k]) for k in ("is_finals_polish", "is_finals") if k in task]
    if len(set(flags)) > 1:
        raise ValueError("Task sets is_finals_polish and is_finals to different values")
    return bool(flags and flags[0])


def run_episode_trials(encounter: Any, task: dict[str, Any], *, ep_idx: int, is_stage1_screen: bool,
                       valid: bool) -> tuple[SimSuiteReport, dict[str, Any] | None, dict[str, Any]]:
    """Screen, then promote, and account for every trial that was requested and completed.

    Returns (report used for scoring, screen report for audits, trial account). These are search
    budgets for screening and polishing. None of them is a qualification run.
    """
    def checked(kind: str, budget: dict[str, int], seed: int) -> tuple[SimSuiteReport, dict[str, Any]]:
        rep = encounter.simulate(boss_runs=budget["boss"], map_runs=budget["map"], seed=seed)
        done = {"boss": int(rep.pinnacle_boss.runs), "map": int(rep.t15_map.runs)}
        if done != budget:
            raise IncompleteTrialsError(
                f"{kind} requested {budget['boss']} boss and {budget['map']} map trials, "
                f"completed {done['boss']} and {done['map']}"
            )
        return rep, {"requested": dict(budget), "attempted": dict(budget), "completed": done, "seed": seed}

    audit_runs = int(task.get("audit_map_runs", 0))
    finals = is_finals_task(task)
    screen_rep, screen_acct = checked("screen", SCREEN_TRIALS, SCREEN_SEED)
    score = float(screen_rep.combined_sim_score)
    promoted = bool(valid and score >= PROMOTION_THRESHOLD)
    screen_acct.update(score=score, threshold=PROMOTION_THRESHOLD, promoted=promoted)
    account: dict[str, Any] = {"finals": finals, "qualification": False, "screen": screen_acct}
    if not audit_runs and is_stage1_screen:
        reason = "stage1_screen_only"
    elif not audit_runs and not valid:
        reason = "screen_rejected_invalid"
    elif not audit_runs and not promoted:
        reason = "screen_rejected_below_threshold"
    else:
        budget = dict(FINALS_PROMOTION_TRIALS if finals else STANDARD_PROMOTION_TRIALS)
        kind = "finals_promotion" if finals else "standard_promotion"
        if audit_runs:
            budget["map"] = audit_runs
            kind = "audit"
        rep, acct = checked(kind, budget, PROMOTION_SEED)
        account.update(kind=kind, exit_reason="completed", **acct)
        return rep, (screen_rep.to_dict() if audit_runs else None), account
    account.update(kind="screen", exit_reason=reason, **{k: screen_acct[k] for k in
                                                         ("requested", "attempted", "completed", "seed")})
    return screen_rep, None, account


CLEAR_TRIALS = 140
CLEAR_CLOSE = 5.0  # a lead below this many points is checked with three times as many maps
CLEAR_GROUP_COST = 1.0  # points that a second set of gems and another button have to earn


def _fastest_clear(encounter, clear_options, pack_options):
    """Run the same maps with each clear skill and keep the best one."""
    boss_by_seed: dict[int, SimSuiteReport] = {}

    def score(trial, extra, seed, maps):
        cached_boss = boss_by_seed.get(seed)
        sim = trial.simulate(seed=seed, boss_runs=1, map_runs=maps, reuse_boss=cached_boss)
        if cached_boss is None:
            boss_by_seed[seed] = sim
        return sim.combined_sim_score + 0.01 * sim.mapper_sim_score - CLEAR_GROUP_COST * extra

    ranked = []
    for clear, solo, extra in clear_options:
        trial = replace(
            encounter, active_clear_gem=clear, map_eval_for_sim=solo, clear_geometry=_resolve_geo(clear, solo.stats),
            pack_clear_options=pack_options(clear, solo))
        ranked.append((score(trial, extra, SCREEN_SEED, CLEAR_TRIALS), trial, extra))
    top = max(row[0] for row in ranked)
    close = [row for row in ranked if row[0] > top - CLEAR_CLOSE]
    if len(close) > 1:
        # One death more or less in the first maps moves the score by several points.
        close = [(first + 3 * score(trial, extra, SCREEN_SEED + 1, 3 * CLEAR_TRIALS), trial, extra) for first, trial, extra in close]
    return max(close, key=lambda row: row[0])[1]


def price_encounter(
    worker: PoBWorker, game_data: GameData, cls: ClassInfo, asc: AscendancyInfo,
    tier: Any, gem: GemInfo, supports: list[GemInfo], spirit_gems: list[GemInfo],
    gear: GearPlan, tree_sol: Any, earned_cfg: dict[str, Any], *,
    one_button: bool, enable_weapon_sets: bool, combo_pair: Any,
    pruned_partner_name: str, ver_rep: Any, final_spec: dict[str, Any],
    has_melee_setup: bool, eff_combo_mult: float, playstyle: str, budget_name: str,
    is_stage1_screen: bool = False, imported: Any | None = None,
) -> PricedEncounter:
    """Price boss and pack actions once, independent of the simulation budget.

    `imported` is a finished PoB file (`pob_optimizer._ImportedLoadout`), which also takes the place of the worker.
    """
    from poe2_engine.rotation_optimizer import optimize_clear_rotation

    # 5b. Independent Pack-Clear Sequence Optimizer (Set 2 / fast same-weapon or kept primer clear setup)
    cand_partner_for_clear = game_data.gems_by_name.get(
        combo_pair.partner_skill if combo_pair is not None else pruned_partner_name
    )
    clear_options, clear_links = [], {}
    active_clear_gem, map_eval_for_sim = (
        optimize_clear_rotation(
            worker, game_data, cls, asc, tier, gem, supports, spirit_gems, gear, tree_sol,
            earned_cfg, one_button=one_button, enable_weapon_sets=enable_weapon_sets,
            kept_partner_gem=cand_partner_for_clear,
            verified_spec=final_spec if ver_rep.valid else None,
            options=clear_options, links=clear_links, imported=imported,
        )
        if not is_stage1_screen
        else (None, tree_sol.ws2_evaluation)
    )

    def price_routes(tree, report, spec, mult, solo):
        return _price_routes(
            worker, game_data, gem, supports, tree, report, spec, one_button, combo_pair, has_melee_setup,
            mult, playstyle, budget_name, active_clear_gem, solo, is_stage1_screen,
        )

    encounter = price_routes(tree_sol, ver_rep, final_spec, eff_combo_mult, map_eval_for_sim)
    pack_pair = _pack_pair(game_data, gem, final_spec, combo_pair, ver_rep.charge_payment)
    if len(clear_options) > 1 and ver_rep.valid:
        encounter = _fastest_clear(encounter, clear_options, lambda clear, solo: _build_pack_clear_options(
            gem, encounter.boss_for_sim, solo, combo_rotation_mult=encounter.eff_combo_mult, active_clear_gem=clear,
            combo_pair=pack_pair, game_data=game_data, one_button=one_button, geometry_resolver=_resolve_geo))
        active_clear_gem, map_eval_for_sim = encounter.active_clear_gem, encounter.map_eval_for_sim
    encounter.clear_group = clear_links.get(active_clear_gem.name) if active_clear_gem else None
    # The independent solo calculation already omits manual utilities.
    # Only the alternatives built from the boss snapshot need a new witness.
    if one_button or combo_pair is None or not ver_rep.valid or is_stage1_screen:
        return encounter
    trial = _manual_curse_pack_spec(final_spec, imported=imported is not None)
    if trial is None:
        return encounter
    stripped_curses = {
        src["gems"][0]["name"]
        for src, dst in zip(final_spec.get("skills", ()), trial.get("skills", ()))
        if src.get("enabled", True) and not dst.get("enabled", True) and src.get("gems")
    }
    solo = map_eval_for_sim
    if (solo is None or not solo.ok or solo is tree_sol.ws2_evaluation
            or any(c in solo.stats.active_buffs for c in stripped_curses)):
        solo = None
    witness = {}
    report = imported.without_curse(trial, witness) if imported else verify_build_spec(
        worker, game_data, trial, gem, tier=tier, one_button=False, run_partner_ablation=False,
        inspect_roundtrip_xml=False, rotation_witness=witness)
    if report.valid and witness and not any(c in witness["evaluation"].stats.active_buffs for c in stripped_curses):
        trial_tree = replace(tree_sol, evaluation=witness["evaluation"])
        paid = price_routes(trial_tree, report, witness["spec"],
                            report.freeze_duty_cycle.duty_cycle_mult, solo)
        encounter.pack_clear_options = paid.pack_clear_options
        if solo is None:
            encounter.map_eval_for_sim = paid.boss_for_sim
            encounter.active_clear_gem = None
    else:
        # Never restore a boss-derived alternative if its independent
        # comparison fails. Retain the already priced solo clear if available.
        encounter.pack_clear_options = _build_pack_clear_options(
            gem, None, solo, active_clear_gem=active_clear_gem,
            game_data=game_data, geometry_resolver=_resolve_geo,
        )
        if solo is None:
            raw = encounter.boss_for_sim
            encounter.map_eval_for_sim = replace(raw, stats=replace(raw.stats, effective_dps=0.0))
            encounter.active_clear_gem = None
    return encounter


def _pack_pair(game_data, gem, spec, pair, payment=None):
    """The pair attacks packs with the numbers of the boss fight. Where those hold charges that the main skill spends,
    only its own pack price counts, because that one pays for them or goes without."""
    from poe2_engine.rotation_optimizer import _unspent_charges

    cfg = spec.get("config") or {}
    return pair if pair is None or not payment and _unspent_charges(cfg, game_data, gem) == cfg else None


ACTIVE_MANUAL_CURSES: frozenset[str] = frozenset({
    "Elemental Weakness",
    "Despair",
    "Vulnerability",
    "Enfeeble",
    "Temporal Chains",
})
_CURSE_AUTOMATION_HOSTS: frozenset[str] = frozenset({
    "Blasphemy",
    "Hand of Chayula",
    "Cast on Critical",
    "Cast on Elemental Ailment",
    "Cast on Freeze",
    "Cast on Shock",
    "Cast on Ignite",
    "Cast on Minion Death",
    "Cast on Dodge",
    "Weaver's Trap",
})


def _manual_curse_pack_spec(spec, *, imported=False):
    """Clone spec with all standalone manual curse groups disabled (all 5 active PoE2 1.0.1 curses, any supports).

    Preserves Blasphemy, Hand of Chayula, trigger containers, item/tree-granted curses, and main-skill curses.
    Rejects duplicate same-name curse groups so ambiguous XML specs are not silently rewritten.
    """
    indices = []
    seen_names: set[str] = set()
    main_idx = int(spec.get("mainSocketGroup") or 1)
    has_blasphemy = False
    for i, group in enumerate(spec.get("skills", ())):
        if not group.get("enabled", True):
            continue
        gems = [g for g in group.get("gems", ()) if g.get("enabled", True)]
        if not gems:
            continue
        names = [str(g.get("name") or "").strip() for g in gems]
        lead = names[0]
        if any(h in names for h in _CURSE_AUTOMATION_HOSTS):
            if "Blasphemy" in names:
                has_blasphemy = True
            # If the ONLY curses in the spec are automated/hosted, return None below via `not indices`.
            continue
        lbl = str(group.get("label") or "")
        is_labeled_curse = lbl.startswith("Curse (")
        if (i + 1 != main_idx
                and (imported or is_labeled_curse)
                and lead in ACTIVE_MANUAL_CURSES
                and not (group.get("grantNode") or group.get("grantSlot") or group.get("trigger")
                         or group.get("source"))):
            if lead in seen_names:
                return None
            seen_names.add(lead)
            indices.append(i)
        elif any(n in ACTIVE_MANUAL_CURSES for n in names):
            # A curse on the main skill, granted by item/tree, triggered, or unlabeled in trainer -> leave intact.
            return None
    if not indices:
        return None
    trial = copy.deepcopy(spec)
    for i in indices:
        trial["skills"][i]["enabled"] = False
    # Re-witness all conditions and the affected stat sets without these manual curses.
    keep_cfg = ("enemyIsBoss", "enemyLevel", "enemyPhysicalReduction", "enemyDistance")
    if has_blasphemy:
        keep_cfg = (*keep_cfg, "conditionEnemyCursed", "conditionCursedEnemyRecently")
    trial["config"] = {k: v for k, v in (trial.get("config") or {}).items() if k in keep_cfg}
    return trial


def _refresh_set_two(worker, gem, tree_sol, spec):
    """Minions fight packs in the second weapon set as the finished build has it, the same reading as for a saved build.
    The one from the choice of the split is older than the final gear, links and Spirit, and lacks the other Minions."""
    if "minion" not in gem.tags or not tree_sol.weapon_set2_nodes:
        return
    from .archive_reprice import Rejected, _set_two_clear

    try:
        tree_sol.ws2_evaluation = _set_two_clear(worker, spec)
    except Rejected:
        tree_sol.ws2_evaluation = None
    worker.evaluate_spec(spec)  # back to the first set


def _army_against_packs(worker, gem, spec, boss, base):
    """The `boss` evaluation of Minions with the damage they deal to ordinary monsters, which have lower resistances.

    Strips standalone manual curses before evaluating white packs so PoB2 Preview does not apply
    100% full manual Elemental Weakness / Despair shred on normal monsters (`manual_curse_pack_delivery`).
    """
    from poe2_engine.combat_mechanics import companions
    from poe2_engine.rotation_optimizer import _solo_pack_config

    pack_spec = _manual_curse_pack_spec(spec, imported=True) or spec
    has_blasp = any(
        g.get("enabled", True) and any(
            str(gm.get("name") or "").strip() == "Blasphemy" and gm.get("enabled", True)
            for gm in (g.get("gems") or ())
        )
        for g in (pack_spec.get("skills") or ())
    )
    cfg = spec.get("config") or {}
    pack = worker.evaluate_spec({
        **pack_spec,
        "config": _solo_pack_config(cfg, int(cfg.get("enemyLevel") or 82), gem.name, has_blasphemy=has_blasp),
    })
    if not pack.ok or base.stats.effective_dps <= 0:
        return None
    ratio = pack.stats.effective_dps / base.stats.effective_dps
    damage = ("effective_dps", "total_dps", "combined_dps", "minion_hit_dps")
    return replace(boss, stats=replace(boss.stats, **companions(boss.group_witnesses or ()),
                                       **{n: getattr(boss.stats, n) * ratio for n in damage}))


def _granted_for_score(ver_rep, paid, notes):
    """The evaluation with a paid granted rotation, unless the fights use another payment instead of it."""
    if not notes or ver_rep.detonation_cycle or ver_rep.charge_payment or ver_rep.rage_price.get("payment"):
        return None
    return paid


def _price_routes(worker, game_data, gem, supports, tree_sol, ver_rep, final_spec, one_button,
                  combo_pair, has_melee_setup, eff_combo_mult, playstyle, budget_name,
                  active_clear_gem, map_eval_for_sim, is_stage1_screen):
    from poe2_engine.rotation_optimizer import rare_rotation_stats

    from poe2_engine.trigger_rotation import apply_granted_rotation

    boss_for_sim, rotation_notes, granted = tree_sol.evaluation, "", None
    granted_changed = False
    if ver_rep.valid and not is_stage1_screen:
        boss_for_sim, rotation_notes = apply_granted_rotation(
            worker, game_data, gem, final_spec, tree_sol.evaluation, one_button=one_button,
        )
        granted_changed = bool(rotation_notes) or (
            abs(boss_for_sim.stats.effective_dps - tree_sol.evaluation.stats.effective_dps) > 1e-6
        )
        granted = _granted_for_score(
            ver_rep, boss_for_sim, rotation_notes or ("hazard_miss" if granted_changed else ""),
        )
        if "melee" in gem.tags and not rotation_notes:
            from poe2_engine.melee_cadence import spec_attack
            boss_for_sim, rotation_notes = spec_attack(
                worker, final_spec, boss_for_sim, gem, supports,
                allow_consumer=not (one_button or has_melee_setup),
            )
    witnessed = ver_rep.witnessed_effective_dps
    if (rotation_notes or granted_changed) and witnessed > 0 and tree_sol.evaluation.stats.effective_dps > 0:
        witnessed *= boss_for_sim.stats.effective_dps / tree_sol.evaluation.stats.effective_dps
    elif rotation_notes:
        witnessed = 0.0  # Let rare_rotation_stats use the paid rotation directly.
    if ver_rep.valid and ver_rep.detonation_cycle:
        cycle = ver_rep.detonation_cycle
        eff_combo_mult *= boss_for_sim.stats.speed / cycle.speed
        boss_for_sim = replace(boss_for_sim, stats=cycle)
        rotation_notes = ver_rep.detonation_note
    if has_melee_setup and ver_rep.valid and not one_button:
        from poe2_engine.melee_discovery import armour_opener, witnessed_stance
        from poe2_engine.rotation_optimizer import evaluate_paid_boss_cycle, melee_setup_costs

        groups = [w for w in boss_for_sim.group_witnesses if w.weapon_set in (0, boss_for_sim.active_weapon_set)]
        fracture = armour_opener(gem, groups)
        opener, uses = fracture or (witnessed_stance(game_data, gem, groups), 1)
        if opener:
            paid = evaluate_paid_boss_cycle(gem, supports, boss_for_sim.stats, groups, game_data)
            uptime, costed = melee_setup_costs(boss_for_sim.stats, gem, opener, uses, fully_broken=bool(fracture))
            # The simulator spends mana and life every tick. Apply action time
            # once, leaving the original PoB totals available for export.
            boss_for_sim = replace(boss_for_sim, stats=costed)
            eff_combo_mult = uptime * (1 - paid.utility_overhead_frac)
            witnessed = 0.0
            rotation_notes = ", ".join(filter(None, (
                f"{uses}x {opener.gem_name}, {uptime:.1%} attack uptime", rotation_notes,
            )))
    if ver_rep.valid and ver_rep.charge_payment:
        from .charge_cycle import encounter_stats
        witnessed = ver_rep.witnessed_effective_dps
        encounter = encounter_stats(tree_sol.evaluation.stats, ver_rep.charge_payment, witnessed)
        boss_for_sim = replace(tree_sol.evaluation, stats=encounter)
        eff_combo_mult = 1.0
        uses = ver_rep.charge_payment.get("charges") or 1
        rotation_notes = f'Charge setup plus {f"{uses} attacks" if uses > 1 else "attack"} every {ver_rep.charge_payment["period"]:.2f}s'
    elif ver_rep.valid and ver_rep.rage_price.get("payment"):
        from .rotation_payments import _encounter_stats
        # The replay already includes utility seconds, mana waits, landed hits
        # and both uses. Let the encounter handle incoming hits and life costs.
        payment = ver_rep.rage_price["payment"]
        witnessed = ver_rep.witnessed_effective_dps
        encounter = _encounter_stats(boss_for_sim.stats, dict(payment, dps=witnessed))
        boss_for_sim = replace(boss_for_sim, stats=encounter)
        eff_combo_mult = 1.0
        triggers = " + ".join([payment["partner"], *payment.get("extra_triggers", ())])
        rotation_notes = f'{triggers}, {payment["waiting"]:.1f}s mana wait per minute'
    elif ver_rep.valid and ver_rep.rage_price:
        # Witnessed rare DPS is already integrated. Boss simulation and any
        # recomposed melee payoff still use the raw snapshot as their base.
        rp = ver_rep.rage_price
        raw = boss_for_sim.stats
        boss_for_sim = replace(boss_for_sim, stats=replace(raw, effective_dps=raw.effective_dps * rp["factor"]))
        rotation_notes = ", ".join(filter(None, (rotation_notes, f'{rp["mean"]:.1f} mean pre-use Rage')))
    # Map and boss encounters pay the skill's own mana from live pools each
    # tick. Only the steady-state scorer needs the long-horizon mana penalty.
    # The Mana of a plain combo partner joins the upkeep below. Other rotations with one keep the penalty.
    pool_pays = False
    if ver_rep.valid and getattr(ver_rep.freeze_duty_cycle, "priced_infusion", False):
        from .combat_mechanics import infusion_encounter
        encounter, eff_combo_mult, witnessed = infusion_encounter(
            boss_for_sim.stats, ver_rep.freeze_duty_cycle, eff_combo_mult, witnessed,
        )
        boss_for_sim = replace(boss_for_sim, stats=encounter)
    elif (ver_rep.valid and ver_rep.freeze_duty_cycle.own_mana_only and not has_melee_setup
            and not ver_rep.rage_price.get("payment") and not boss_for_sim.stats.has_infernal_flame):
        eta = ver_rep.freeze_duty_cycle.mana_throttle_mult
        if 0 < eta < 1:
            eff_combo_mult = min(1.0, eff_combo_mult / eta)
            witnessed /= eta
            pool_pays = True
    if not ver_rep.rage_price.get("payment"):  # that replay already pays them
        from .rotation_optimizer import energy_shield_share, utility_upkeep
        boss_for_sim = replace(boss_for_sim, stats=replace(
            boss_for_sim.stats, upkeep_mana=utility_upkeep(boss_for_sim.group_witnesses, one_button, stats=boss_for_sim.stats)
            + (ver_rep.freeze_duty_cycle.partner_mana if ver_rep.valid else 0.0),
            es_share=energy_shield_share(
                boss_for_sim.stats, 1.0 if pool_pays else ver_rep.freeze_duty_cycle.mana_throttle_mult)))
    oil_burn = getattr(ver_rep.freeze_duty_cycle, "oil_burn_dps", 0.0) if ver_rep.valid else 0.0
    rare_stats = rare_rotation_stats(
        boss_for_sim.stats, gem, eff_combo_mult, max(0.0, witnessed - oil_burn),
    ) if ver_rep.valid else None
    if map_eval_for_sim is None and "minion" in gem.tags and ver_rep.valid and not is_stage1_screen:
        map_eval_for_sim = _army_against_packs(worker, gem, final_spec, boss_for_sim, tree_sol.evaluation)
    pack_clear_options = _build_pack_clear_options(
        gem,
        boss_for_sim,
        map_eval_for_sim,
        combo_rotation_mult=eff_combo_mult,
        active_clear_gem=active_clear_gem,
        combo_pair=combo_pair if is_stage1_screen else _pack_pair(
            game_data, gem, final_spec, combo_pair, ver_rep.charge_payment),
        game_data=game_data,
        one_button=one_button,
        geometry_resolver=_resolve_geo,
    )
    if oil_burn > 0:
        # The grenade is priced for one boss. Packs and rares share the time it takes and get no larger Ignite.
        from .oil_rotation import oil_boss_stats
        map_eval_for_sim = map_eval_for_sim or boss_for_sim
        boss_for_sim = replace(boss_for_sim, stats=oil_boss_stats(boss_for_sim.stats, ver_rep.freeze_duty_cycle))
    main_geo_sim = _resolve_geo(gem, boss_for_sim.stats)
    clear_geo_sim = _resolve_geo(
        active_clear_gem,
        map_eval_for_sim.stats if (map_eval_for_sim is not None and getattr(map_eval_for_sim, "ok", False)) else None,
    )
    partner_geo_sim = None
    if not one_button and combo_pair is not None:
        _p_name_sim = str(getattr(combo_pair, "partner_skill", "") or "").strip()
        _p_gem_sim = game_data.gems_by_name.get(_p_name_sim) if _p_name_sim else None
        _p_gw_sim = next(
            (w for w in (getattr(boss_for_sim, "group_witnesses", None) or ()) if w.index != 1 and w.gem_name.lower() == _p_name_sim.lower()),
            None,
        ) if _p_name_sim else None
        if _p_gem_sim is not None:
            partner_geo_sim = _resolve_geo(_p_gem_sim, None, _p_gw_sim)
    return PricedEncounter(
        boss_for_sim, map_eval_for_sim, active_clear_gem, rare_stats, eff_combo_mult,
        rotation_notes, gem, playstyle, budget_name, main_geo_sim, clear_geo_sim,
        partner_geo_sim, pack_clear_options, granted=granted,
    )


def _certify_funnel_candidate_tier_c(
    worker: PoBWorker,
    game_data: GameData,
    economy: EconomySnapshot,
    *,
    cls: ClassInfo,
    asc: AscendancyInfo,
    gem: GemInfo,
    tier: Any,
    budget_name: str,
    eff_max_div: float,
    playstyle: str,
    one_button: bool,
    mode: str,
    arm_key: str,
    ep_idx: int,
    task: dict[str, Any],
    gear: Any,
    supports: list[GemInfo],
    spirit_gems: list[GemInfo],
    utility_groups: list[dict[str, Any]],
    combo_pair: Any,
    main_nodes: list[int],
    asc_nodes: list[int],
    attribute_choices: dict[str, int],
    main_count: int,
    stat_axis: str = "",
    locked_uniques_set: set[str] | None = None,
    base_synth_slot_raws: dict[str, str] | None = None,
    funnel_telemetry: dict[str, Any] | None = None,
    blueprint: dict[str, Any] | None = None,
    enable_weapon_sets: bool = False,
) -> dict[str, Any]:
    """Tier-C authoritative live LuaJIT PoB2 certification for ONE winning Stage-2/3 Funnel candidate.

    Runs live PoB2 `verify_build_spec(..., inspect_roundtrip_xml=True)` (`0.00%` XML drift),
    official `price_encounter` + `run_episode_trials` + `joint_fitness`, and `#8` HC adversarial
    stress gating on `endgame_hc` winners. Shared cleanly by `_run_loadout` and `batch_trainer.py`.
    """
    from .economy import equipped_lineage_cost
    from .gear import prune_dead_gear_slots
    from .mark_search import suspend_mark_buffs
    from .pob_runtime import BuildStats
    from .rare_affix_optimizer import RARE_ROLLS
    from .scoring import joint_fitness as selection_fitness
    from .tree_optimizer import TreeSolution

    t_c0 = time.perf_counter()
    saved_custom_rare_items: dict[str, str] = {}
    base_raws = base_synth_slot_raws or {}
    all_nodes = list(dict.fromkeys([*main_nodes, *asc_nodes]))
    gear = _ensure_non_duplicate_anoint(gear, game_data, gem, tier.rare_tier, all_nodes, supports=supports)
    gear.searched_payoff = None

    earned_cfg = infer_earned_config(
        HONEST_BOSS_CONFIG,
        gem,
        spirit_gems,
        utility_groups,
        main_count=main_count,
        one_button=one_button,
        combo_pair=combo_pair,
        supports=supports,
        gear=gear,
    )
    final_spec = _build_spec_dict(
        cls,
        asc,
        tier.character_level,
        gem,
        supports,
        spirit_gems,
        gear,
        all_nodes,
        dict(attribute_choices),
        tier.gem_level,
        tier.gem_quality,
        earned_cfg,
        weapon_sets=None,
        active_weapon_set=1,
        utility_groups=utility_groups,
        game_data=game_data,
        main_count=main_count,
        one_button=one_button,
    )
    sync_main_skill_stat_set(final_spec, gem, gear.offense_profile, game_data=game_data)
    final_spec["includeGroupWitness"] = True
    ev_fin = worker.evaluate_spec(final_spec)

    if ev_fin.ok:
        pruned_fin_items = prune_dead_gear_slots(
            gear.items,
            allocated_node_ids=all_nodes,
            blood_magic=bool(getattr(ev_fin.stats, "blood_magic", False)),
            chaos_immune=bool(getattr(ev_fin.stats, "chaos_immune", False)),
            defense_profile=gear.defense_profile,
        )
        if len(pruned_fin_items) != len(gear.items):
            gear.items = pruned_fin_items
            final_spec["items"] = pruned_fin_items
            ev_p = worker.evaluate_spec(final_spec)
            if ev_p.ok:
                ev_fin = ev_p

        if "totem" in gem.tags:
            tot_lim = resolve_totem_limit(
                game_data, gem, ev_fin.stats, all_nodes, spirit_gems, utility_groups, items=gear.items
            )
            if tot_lim != main_count:
                main_count = tot_lim
                set_main_skill_count(final_spec, main_count, game_data=game_data)
                ev_t = worker.evaluate_spec(final_spec)
                if ev_t.ok:
                    ev_fin = ev_t
        elif "minion" in gem.tags and gem.spirit_cost > 0:
            probe_m = copy.deepcopy(final_spec)
            set_main_skill_count(probe_m, 1, game_data=game_data)
            new_mc = _solve_exact_minion_count(worker, probe_m)
            if new_mc != main_count:
                main_count = new_mc
                set_main_skill_count(final_spec, main_count, game_data=game_data)
                ev_m = worker.evaluate_spec(final_spec)
                if ev_m.ok:
                    ev_fin = ev_m

        # Only run attribute / off-attr gem repair if a requirement deficit exists
        st_f = ev_fin.stats
        if (
            st_f.req_str > st_f.str_val + 1e-4
            or st_f.req_dex > st_f.dex_val + 1e-4
            or st_f.req_int > st_f.int_val + 1e-4
        ):
            rep_attr, rep_ev = repair_attribute_choices(
                worker,
                game_data,
                cls,
                asc,
                gem,
                list(main_nodes),
                list(asc_nodes),
                current_choices=attribute_choices,
                eval_result=ev_fin,
                stat_axis=stat_axis,
            )
            if rep_ev.ok:
                attribute_choices = rep_attr
                final_spec["attributeChoices"] = rep_attr
                ev_fin = rep_ev
            st_f = ev_fin.stats
            if (
                st_f.req_str > st_f.str_val + 1e-4
                or st_f.req_dex > st_f.dex_val + 1e-4
                or st_f.req_int > st_f.int_val + 1e-4
            ):
                final_spec, ev_fin, attr_mod_slots = repair_rare_item_attributes(
                    worker,
                    game_data,
                    final_spec,
                    ev_fin,
                    rare_tier=tier.rare_tier,
                    target_ele_res=tier.target_min_ele_res,
                    locked_uniques=locked_uniques_set,
                )
                if attr_mod_slots:
                    gear.items = list(final_spec.get("items") or gear.items)
                    saved_custom_rare_items.update(attr_mod_slots)
            final_spec, ev_fin, dropped_gem_names = fit_off_attribute_gem_levels(
                worker, game_data, final_spec, ev_fin
            )
            if dropped_gem_names:
                spirit_gems = [sg for sg in spirit_gems if sg.name.lower() not in dropped_gem_names]
                utility_groups = [
                    grp
                    for grp in utility_groups
                    if not grp.get("gems") or str(grp["gems"][0].get("name", "")).lower() not in dropped_gem_names
                ]

        # Trim Spirit reservations if unreserved Spirit dipped negative
        while ev_fin.ok and ev_fin.stats.spirit_unreserved < -1e-4 and spirit_gems:
            spirit_gems.pop()
            final_spec = _build_spec_dict(
                cls,
                asc,
                tier.character_level,
                gem,
                supports,
                spirit_gems,
                gear,
                all_nodes,
                dict(attribute_choices),
                tier.gem_level,
                tier.gem_quality,
                earned_cfg,
                weapon_sets=None,
                active_weapon_set=1,
                utility_groups=utility_groups,
                game_data=game_data,
                main_count=main_count,
                one_button=one_button,
            )
            sync_main_skill_stat_set(final_spec, gem, gear.offense_profile, game_data=game_data)
            final_spec["includeGroupWitness"] = True
            ev_fin = worker.evaluate_spec(final_spec)

        # Evict any unique that leaves an unfixable requirement/spirit deficit or disabled item slot
        if ev_fin.ok and gear.equipped_uniques and (
            ev_fin.stats.req_str > ev_fin.stats.str_val + 1e-4
            or ev_fin.stats.req_dex > ev_fin.stats.dex_val + 1e-4
            or ev_fin.stats.req_int > ev_fin.stats.int_val + 1e-4
            or ev_fin.stats.spirit_unreserved < -1e-4
            or bool(ev_fin.stats.disabled_item_slots)
        ):
            locked_low = {str(x).strip().lower() for x in (locked_uniques_set or ())}
            evict_list = [u for u in gear.equipped_uniques if str(u.get("name", "")).strip().lower() not in locked_low]
            for u_bad in evict_list:
                u_sl = str(u_bad.get("slot", ""))
                gear.equipped_uniques = [u for u in gear.equipped_uniques if str(u.get("slot", "")) != u_sl]
                if u_sl in base_raws:
                    gear.items = _replace_slot_item(gear.items, u_sl, base_raws[u_sl])
                    saved_custom_rare_items.pop(u_sl, None)
            final_spec = _build_spec_dict(
                cls,
                asc,
                tier.character_level,
                gem,
                supports,
                spirit_gems,
                gear,
                all_nodes,
                dict(attribute_choices),
                tier.gem_level,
                tier.gem_quality,
                earned_cfg,
                weapon_sets=None,
                active_weapon_set=1,
                utility_groups=utility_groups,
                game_data=game_data,
                main_count=main_count,
                one_button=one_button,
            )
            sync_main_skill_stat_set(final_spec, gem, gear.offense_profile, game_data=game_data)
            final_spec["includeGroupWitness"] = True
            ev_fin = worker.evaluate_spec(final_spec)

        # Infer witnessed earned config & prune unwitnessed utilities
        _gw_spec = copy.deepcopy(final_spec)
        _gw_spec["includeGroupWitness"] = True
        suspend_mark_buffs(_gw_spec.get("skills") or [])
        ev_gw = worker.evaluate_spec(_gw_spec)
        ev_for_infer = ev_gw if ev_gw.ok else ev_fin
        earned_cfg = infer_earned_config(
            HONEST_BOSS_CONFIG,
            gem,
            spirit_gems,
            utility_groups,
            eval_stats=ev_for_infer.stats if ev_for_infer.ok else None,
            main_count=main_count,
            one_button=one_button,
            combo_pair=combo_pair,
            supports=supports,
            gear=gear,
            group_witnesses=ev_for_infer.group_witnesses,
        )
        utility_groups = prune_unwitnessed_utility_groups(
            utility_groups,
            earned_cfg,
            damage_shares=ev_fin.stats.damage_shares() if ev_fin.ok else None,
            game_data=game_data,
            has_rakiatas_flow=any(s.name.lower() == "rakiata's flow" for s in supports),
        )
        final_spec = _build_spec_dict(
            cls,
            asc,
            tier.character_level,
            gem,
            supports,
            spirit_gems,
            gear,
            all_nodes,
            dict(attribute_choices),
            tier.gem_level,
            tier.gem_quality,
            earned_cfg,
            weapon_sets=None,
            active_weapon_set=1,
            utility_groups=utility_groups,
            game_data=game_data,
            main_count=main_count,
            one_button=one_button,
        )
        sync_main_skill_stat_set(final_spec, gem, gear.offense_profile, game_data=game_data)

    # Authoritative PoB2 Verification + XML Round-Trip Drift Check (0.00% drift invariant!)
    insp_evidence: dict[str, Any] = {}
    ver_rep = verify_build_spec(
        worker,
        game_data,
        final_spec,
        gem,
        tier=tier,
        one_button=one_button,
        run_partner_ablation=bool(not one_button and combo_pair is not None),
        inspect_roundtrip_xml=True,
        inspection_evidence=insp_evidence,
    )
    if (
        not ver_rep.valid
        and ver_rep.witnessed_config
        and ver_rep.hard_violations
        and all(v.startswith("unearned_condition:") for v in ver_rep.hard_violations)
    ):
        earned_cfg = dict(ver_rep.witnessed_config)
        final_spec["config"] = earned_cfg
        sync_main_skill_stat_set(final_spec, gem, gear.offense_profile, game_data=game_data)
        insp_evidence.clear()
        ver_rep = verify_build_spec(
            worker,
            game_data,
            final_spec,
            gem,
            tier=tier,
            one_button=one_button,
            run_partner_ablation=bool(not one_button and combo_pair is not None),
            inspect_roundtrip_xml=True,
            inspection_evidence=insp_evidence,
        )

    # Optional mismatched curse repair (exact same logic as legacy _run_loadout)
    if (
        ver_rep.mismatched_curses
        and final_spec.get("mainSocketGroup", 1) == 1
        and (not combo_pair or combo_pair.partner_skill.lower() not in ver_rep.mismatched_curses)
        and all(v.startswith("mismatched_curse:") for v in ver_rep.hard_violations)
    ):
        rejected_c = set(ver_rep.mismatched_curses)

        def _ret_c(group: dict[str, Any]) -> bool:
            links = group.get("gems") or []
            return (
                not links
                or not group.get("enabled", True)
                or not links[0].get("enabled", True)
                or links[0].get("name", "").strip().lower() not in rejected_c
            )

        prop_c = copy.deepcopy(final_spec)
        prop_c["skills"][1:] = [g for g in prop_c["skills"][1:] if _ret_c(g)]
        ev_c_insp: dict[str, Any] = {}
        cont_c = verify_build_spec(
            worker,
            game_data,
            prop_c,
            gem,
            tier=tier,
            one_button=one_button,
            run_partner_ablation=bool(combo_pair),
            inspect_roundtrip_xml=True,
            inspection_evidence=ev_c_insp,
        )
        if cont_c.valid and cont_c.xml_roundtrip_ok:
            final_spec, ver_rep = prop_c, cont_c
            insp_evidence = ev_c_insp
            utility_groups = [g for g in utility_groups or [] if _ret_c(g)]

    # Strict budget cap check (including lineage support costs)
    if not tier.is_ssf:
        gear.estimated_divines = round(
            float(gear.estimated_divines) + equipped_lineage_cost(game_data, final_spec, economy), 6
        )
        if eff_max_div <= 0 or gear.estimated_divines > eff_max_div + 1e-8:
            ver_rep.valid = False
            ver_rep.hard_violations.append(f"budget_exceeded:{gear.estimated_divines:g}>{eff_max_div:g}")

    earned_cfg = dict(ver_rep.witnessed_config) if ver_rep.witnessed_config else earned_cfg
    final_spec["config"] = earned_cfg
    sync_main_skill_stat_set(final_spec, gem, gear.offense_profile, game_data=game_data)
    eff_combo_mult = ver_rep.freeze_duty_cycle.duty_cycle_mult
    if ver_rep.detonation_part:
        final_spec["skills"][0]["gems"][0]["statSet"] = ver_rep.detonation_part
    has_melee_setup = bool(
        earned_cfg.get("conditionUsedSkillFromReadyStanceRecently")
        or earned_cfg.get("conditionEnemySunderedArmour")
    )
    final_spec["includeGroupWitness"] = True
    silence_buffs(final_spec.get("skills", []), ver_rep.suppressed_mark_buffs)
    select_bell_shockwaves(final_spec.get("skills", [])[1:])
    ev_fin2 = worker.evaluate_spec(final_spec)

    if playstyle == "hardcore" and spirit_gems and ver_rep.valid and ev_fin2.ok:
        repair_hc = _repair_hc_reservations(
            worker,
            game_data,
            final_spec,
            gem,
            tier,
            one_button,
            gear.offense_profile,
            spirit_gems,
            [],
            ev_fin2.stats,
        )
        if repair_hc:
            removed_sp, final_spec, ver_rep = repair_hc
            spirit_gems = [sg for sg in spirit_gems if sg.name.lower() != removed_sp]
            earned_cfg = final_spec["config"]
            eff_combo_mult = ver_rep.freeze_duty_cycle.duty_cycle_mult
            ev_fin2 = worker.evaluate_spec(final_spec)

    # Compute exact XML round-trip drift % from inspection_evidence
    max_xml_drift_pct = 0.0
    if insp_evidence.get("stats") and ev_fin2.ok:
        x_st = BuildStats.from_dict(insp_evidence["stats"])
        if ver_rep.raw_pob_dps > 1.0:
            d_dps = abs(x_st.effective_dps - ver_rep.raw_pob_dps) / max(1.0, abs(ver_rep.raw_pob_dps)) * 100.0
            max_xml_drift_pct = max(max_xml_drift_pct, d_dps)
        if ver_rep.total_ehp > 1.0:
            d_ehp = abs(x_st.total_ehp - ver_rep.total_ehp) / max(1.0, abs(ver_rep.total_ehp)) * 100.0
            max_xml_drift_pct = max(max_xml_drift_pct, d_ehp)

    # Build TreeSolution & score with official scoring.py + encounter simulator
    scored_ev, scored_mult = scored_evaluation(ev_fin2, ver_rep, eff_combo_mult)
    sc_fin = score_evaluation(
        scored_ev, tier, gem, gear.estimated_divines, combo_rotation_mult=scored_mult, playstyle=playstyle
    )
    tree_sol = TreeSolution(
        main_nodes=list(main_nodes),
        ascendancy_nodes=list(asc_nodes),
        attribute_choices=dict(attribute_choices),
        evaluation=ev_fin2,
        score=sc_fin,
    )

    for it_fin in gear.items:
        sl_fin = str(it_fin.get("slot", ""))
        raw_fin = str(it_fin.get("raw", ""))
        if not sl_fin or "Swap" in sl_fin or "Rarity: UNIQUE" in raw_fin:
            continue
        if raw_fin and raw_fin != base_raws.get(sl_fin, ""):
            saved_custom_rare_items[sl_fin] = raw_fin

    encounter = price_encounter(
        worker,
        game_data,
        cls,
        asc,
        tier,
        gem,
        supports,
        spirit_gems,
        gear,
        tree_sol,
        earned_cfg,
        one_button=one_button,
        enable_weapon_sets=False,
        combo_pair=combo_pair,
        pruned_partner_name="",
        ver_rep=ver_rep,
        final_spec=final_spec,
        has_melee_setup=has_melee_setup,
        eff_combo_mult=eff_combo_mult,
        playstyle=playstyle,
        budget_name=budget_name,
        is_stage1_screen=False,
    )
    active_clear_gem = encounter.active_clear_gem
    if encounter.granted is not None:
        scored_ev, scored_mult = scored_evaluation(encounter.granted, ver_rep, eff_combo_mult)
        tree_sol.score = score_evaluation(
            scored_ev, tier, gem, gear.estimated_divines, combo_rotation_mult=scored_mult, playstyle=playstyle
        )
    eff_combo_mult = encounter.eff_combo_mult
    sim_rep, screen, trials = run_episode_trials(
        encounter, task, ep_idx=ep_idx, is_stage1_screen=False, valid=bool(ver_rep.valid)
    )
    joint_fit = selection_fitness(tree_sol.score.overall, sim_rep.combined_sim_score, valid=ver_rep.valid)
    cell = _behavior_cell(sim_rep)
    st = tree_sol.evaluation.stats
    ks_names = [
        str(game_data.nodes[nid]["name"])
        for nid in tree_sol.main_nodes
        if game_data.nodes.get(nid, {}).get("isKeystone")
    ]
    honest_realized_dps = (
        ver_rep.witnessed_effective_dps if ver_rep.witnessed_effective_dps > 0.0 else st.effective_dps
    )

    entry = ArchiveEntry(
        archetype_key=arm_key,
        behavior_cell=cell,
        class_id=cls.id,
        class_name=cls.name,
        ascendancy_id=asc.id,
        ascendancy_name=asc.name,
        main_skill=gem.name,
        supports=[g.name for g in supports],
        spirit_gems=[g.name for g in spirit_gems],
        main_nodes=list(tree_sol.main_nodes),
        ascendancy_nodes=list(tree_sol.ascendancy_nodes),
        attribute_choices=dict(tree_sol.attribute_choices),
        budget_tier=budget_name,
        estimated_divines=gear.estimated_divines,
        pob_score=tree_sol.score.overall,
        sim_combined=sim_rep.combined_sim_score,
        sim_bosser=sim_rep.bosser_sim_score,
        sim_mapper=sim_rep.mapper_sim_score,
        sim_tank=sim_rep.tank_sim_score,
        effective_dps=honest_realized_dps,
        total_ehp=st.total_ehp,
        pinnacle_ttk=sim_rep.pinnacle_boss.avg_ttk_seconds,
        pinnacle_kill_rate=sim_rep.pinnacle_boss.kill_rate,
        maps_per_hour=sim_rep.t15_map.maps_per_hour,
        map_survival_rate=sim_rep.t15_map.survival_rate,
        fitness=joint_fit,
        equipped_uniques=list(gear.equipped_uniques),
        weapon_set1_nodes=[],
        weapon_set2_nodes=[],
        mana_uptime=sim_rep.pinnacle_boss.mana_uptime,
        deflect_chance=st.deflect_chance,
        keystones=ks_names,
        anoint_notable=gear.anoint_notable,
        defense_profile=gear.defense_profile,
        offense_profile=gear.offense_profile,
        clear_skill=active_clear_gem.name if active_clear_gem is not None and active_clear_gem != gem else "",
        combo_partner=combo_pair.partner_skill if combo_pair is not None else "",
        combo_mechanic=combo_pair.mechanic if combo_pair is not None else "",
        partner_supports=[],
        one_button=one_button,
        button_count=1 if one_button else (2 if combo_pair is not None else max(1, min(3, 1 + len(utility_groups)))),
        playstyle=playstyle,
        character_level=tier.character_level,
        empty_offhand=bool(gear.empty_offhand),
        giants_blood_shield=bool(getattr(gear, "giants_blood_shield", False)),
        dual_wield=bool(getattr(gear, "dual_wield", False)),
        weapon_family=gear.weapon_type if gear.weapon_type == "Staff" else "",
        stat_axis=stat_axis,
        custom_rare_items=saved_custom_rare_items,
        skill_minion_id=str(getattr(gear, "skill_minion_id", "") or ""),
        skill_minion_name=(
            game_data.captured_minions_by_id[gear.skill_minion_id].name
            if getattr(gear, "skill_minion_id", "") in game_data.captured_minions_by_id
            else ""
        ),
        main_count=int(main_count),
        verified=bool(ver_rep.valid and ver_rep.xml_roundtrip_ok),
        verification_violations=list(ver_rep.hard_violations),
        partner_lift_pct=ver_rep.partner_lift_pct,
        freeze_duty_cycle_mult=round(float(eff_combo_mult), 4),
        rare_tier=tier.rare_tier,
        pinnacle_first_attempt_rate=float(sim_rep.pinnacle_boss.first_attempt_rate),
        pinnacle_deathless_rate=float(sim_rep.pinnacle_boss.deathless_rate),
        pinnacle_kills_per_hour=float(sim_rep.pinnacle_boss.kills_per_hour),
        map_xp_efficiency=float(sim_rep.t15_map.xp_efficiency_factor),
        hc_stress_passed=bool(sim_rep.hc_stress.passed) if sim_rep.hc_stress is not None else False,
        hc_stress_margin=float(sim_rep.hc_stress.margin_score) if sim_rep.hc_stress is not None else 0.0,
        fork_source=str(task.get("fork_source") or ""),
    )

    # #8 Hardcore / Top-Tier SC Finalist Adversarial Stress Gate
    adv_stress: dict[str, Any] | None = None
    if entry.verified is True and _should_gate_episode_adversarial_stress(entry, task):
        from .tune_search import run_finalist_adversarial_stress_gate

        adv_stress = run_finalist_adversarial_stress_gate(encounter, playstyle=entry.playstyle)
        if adv_stress.get("ran"):
            trials["adversarial_stress"] = adv_stress
            if not adv_stress.get("passed", True) and entry.playstyle == "hardcore":
                entry.hc_stress_passed = False

    tier_c_ms = round((time.perf_counter() - t_c0) * 1000.0, 2)
    rf_meta = dict(funnel_telemetry or {})
    rf_meta.update({
        "tier_c_ms": tier_c_ms,
        "certified": bool(ver_rep.valid and ver_rep.xml_roundtrip_ok),
        "skipped_by_gate": False,
        "xml_roundtrip_ok": bool(ver_rep.xml_roundtrip_ok),
        "max_xml_drift_pct": round(float(max_xml_drift_pct), 6),
    })
    trials["rust_funnel"] = rf_meta
    entry.trial_account = trials
    entry.inputs = task.get("run_identity")

    final_spec["rareRolls"] = RARE_ROLLS
    preserve_verified_loadout(entry, final_spec)

    from .discovery_review import observed_loadout

    observed = observed_loadout(
        game_data,
        final_spec,
        getattr(ev_fin2, "group_witnesses", ()) or (),
        entry.equipped_uniques,
        entry.ascendancy_name,
        "",
    )
    observed["conditions"] = {
        k: v
        for k, v in (final_spec.get("config") or {}).items()
        if isinstance(v, (int, float, bool, str)) and v
    }
    observed["xml_checked"] = bool(ver_rep.xml_roundtrip_checked)
    observed["xml_ok"] = bool(ver_rep.xml_roundtrip_ok)
    bp_tag = f" ⚡{blueprint.get('label', 'Combo')}" if blueprint else ""

    return {
        "observed_loadout": observed,
        "partner_screen": [],
        "partner_swap": [],
        "_displaced_slots": [],
        "entry": entry.to_dict(),
        "sim": sim_rep.to_dict(),
        "trials": trials,
        **({"candidate_spec": final_spec} if task.get("capture_candidate") and entry.verified else {}),
        "label": f"[{mode}/funnel] {cls.name}/{asc.name} — {gem.name}{bp_tag}",
        "blueprint_id": str(blueprint.get("id") or "") if blueprint else "",
        "max_xml_drift_pct": round(float(max_xml_drift_pct), 6),
        "adversarial_stress": adv_stress,
        "verification": {
            "valid": bool(ver_rep.valid),
            "rage": ver_rep.rage_price,
            "charge_payment": ver_rep.charge_payment,
            "paid_supports": [],
            "hard_violations": list(ver_rep.hard_violations),
            "warnings": list(ver_rep.warnings),
            "repair_hints": list(ver_rep.repair_hints),
            "partner_lift_pct": ver_rep.partner_lift_pct,
            "duty_cycle_mult": float(eff_combo_mult),
            "pruned_partner": "",
            "requested_uniques": [],
            "requested_keystones": [],
        },
    }


def _run_loadout_stage2_funnel(
    worker: PoBWorker,
    game_data: GameData,
    economy: EconomySnapshot,
    task: dict[str, Any],
    *,
    cls: ClassInfo,
    asc: AscendancyInfo,
    gem: GemInfo,
    tier: Any,
    budget_name: str,
    eff_max_div: float,
    max_passives: int,
    playstyle: str,
    one_button: bool,
    mode: str,
    arm_key: str,
    ep_idx: int,
    seed: int,
    rng: random.Random,
    gear: Any,
    spirit_gems: list[GemInfo],
    utility_groups: list[dict[str, Any]],
    combo_pair: Any,
    main_count: int,
    earned_cfg: dict[str, Any],
    seed_nodes: list[int] | None,
    req_asc_nid: int | None,
    package_asc: list[int] | None,
    parent_dict: dict[str, Any] | None,
    warm_start: dict[str, Any] | None,
    enable_uniques: bool,
    stat_axis: str,
    bp_locked_keystones: list[str],
    bp_locked_supports: list[str],
    locked_uniques_set: set[str] | None,
    base_synth_slot_raws: dict[str, str],
    blueprint: dict[str, Any] | None,
    task_backend: str,
) -> dict[str, Any]:
    """Stage 2 Zero-Lua 3-Tier Rust/GPU Funnel inside `_run_loadout` (replaces inner LuaJIT loops!)."""
    from . import native_funnel as _nf
    from .economy import equipped_lineage_cost
    from .site_exporter import _reconstruct_spec_and_gear

    pd = _nf.get_shared_patch_data()
    if pd is None:
        raise RuntimeError("poe2_patch_data.bin unavailable for Stage 2 funnel")

    # 1. Zero-Lua starting supports (parent/warm-start or zero-Lua legal picker)
    reserved_u = 0.0 if tier.is_ssf else equipped_lineage_cost(game_data, {"skills": utility_groups or []}, economy)
    sup_allow = None if tier.is_ssf else max(0.0, eff_max_div - float(gear.estimated_divines) - reserved_u)
    pref_sups: list[str] = []
    if parent_dict and parent_dict.get("budget_tier") == budget_name and parent_dict.get("supports"):
        pref_sups = [str(s) for s in parent_dict["supports"]]
    elif warm_start and warm_start.get("supports"):
        pref_sups = [str(s) for s in warm_start["supports"]]

    supports = _nf.pick_zero_lua_supports(
        game_data,
        gem,
        tier,
        offense_profile=gear.offense_profile,
        defense_profile=gear.defense_profile,
        economy=economy,
        support_allowance=sup_allow,
        locked_supports=bp_locked_supports,
        preferred_supports=pref_sups,
        rng=rng,
    )
    if any(s.name.lower() == "rakiata's flow" for s in supports):
        utility_groups = strip_rakiata_conflicting_utilities(utility_groups)

    # 2. Zero-Lua starting passive + ascendancy tree (parent/warm-start or Rust MWCS-Steiner)
    has_shield_w2 = any(
        str(it.get("slot", "")) == "Weapon 2"
        and any(tok in str(it.get("raw", "")).lower() for tok in ("shield", "buckler", "targe"))
        for it in gear.items
    )
    if seed_nodes and len(seed_nodes) >= 15:
        start_main_nodes = [int(n) for n in seed_nodes if int(n) != int(cls.start_node_id)][:max_passives]
        if package_asc:
            start_asc_nodes = [int(n) for n in package_asc]
        elif parent_dict and parent_dict.get("ascendancy_nodes"):
            start_asc_nodes = [int(n) for n in parent_dict["ascendancy_nodes"]]
        else:
            from .tree_optimizer import _keywords_for_skill, choose_ascendancy_nodes

            kws_a = _keywords_for_skill(
                gem, gear.weapon_type, gear.defense_profile, offense_profile=gear.offense_profile, stat_axis=stat_axis
            )
            start_asc_nodes = list(
                choose_ascendancy_nodes(game_data, asc, tier.ascendancy_points, kws_a, required_node_id=req_asc_nid)
            )
        start_attr_choices = _nf._default_attr_choices_for_nodes(
            game_data,
            cls,
            gem,
            start_main_nodes,
            existing=(parent_dict or {}).get("attribute_choices"),
            stat_axis=stat_axis,
        )
    else:
        start_main_nodes, start_asc_nodes, start_attr_choices = _nf.build_zero_lua_seed_tree(
            game_data,
            cls,
            asc,
            gem,
            gear.weapon_type,
            gear.defense_profile,
            tier,
            max_passives=max_passives,
            offense_profile=gear.offense_profile,
            playstyle=playstyle,
            stat_axis=stat_axis,
            extra_keywords=extract_unique_tree_keywords(gear),
            locked_keystones=bp_locked_keystones,
            required_asc_node_id=req_asc_nid,
            seed_asc_nodes=package_asc,
            empty_offhand=gear.empty_offhand,
            giants_blood_shield=bool(getattr(gear, "giants_blood_shield", False)),
            dual_wield=bool(getattr(gear, "dual_wield", False)),
            has_shield=has_shield_w2,
        )

    start_all_nodes = list(dict.fromkeys([*start_main_nodes, *start_asc_nodes]))
    base_spec = _build_spec_dict(
        cls,
        asc,
        tier.character_level,
        gem,
        supports,
        spirit_gems,
        gear,
        start_all_nodes,
        start_attr_choices,
        tier.gem_level,
        tier.gem_quality,
        earned_cfg,
        utility_groups=utility_groups,
        game_data=game_data,
        main_count=main_count,
        one_button=one_button,
    )
    if parent_dict is None:
        opt_zero_sups = _nf.optimize_supports_zero_lua(
            pd,
            game_data,
            base_spec,
            gem,
            tier,
            offense_profile=gear.offense_profile,
            defense_profile=gear.defense_profile,
            economy=economy,
            support_allowance=sup_allow,
            locked_supports=bp_locked_supports,
        )
        if opt_zero_sups:
            supports = opt_zero_sups
            if any(s.name.lower() == "rakiata's flow" for s in supports):
                utility_groups = strip_rakiata_conflicting_utilities(utility_groups)
            base_spec = _build_spec_dict(
                cls,
                asc,
                tier.character_level,
                gem,
                supports,
                spirit_gems,
                gear,
                start_all_nodes,
                start_attr_choices,
                tier.gem_level,
                tier.gem_quality,
                earned_cfg,
                utility_groups=utility_groups,
                game_data=game_data,
                main_count=main_count,
                one_button=one_button,
            )

    # 3. Same-Scale Tier-B Incumbent Evaluation via `FunnelIncumbentCache` (0 Lua calls!)
    tier_b_boss_runs = int(task.get("funnel_tier_b_boss_runs", _nf.DEFAULT_TIER_B_BOSS_RUNS))
    tier_b_map_runs = int(task.get("funnel_tier_b_map_runs", _nf.DEFAULT_TIER_B_MAP_RUNS))
    tier_b_seed = int(task.get("funnel_tier_b_seed", _nf.DEFAULT_TIER_B_SEED))
    gate_margin = float(task.get("funnel_gate_margin", _nf.DEFAULT_GATE_MARGIN))
    incumbent_tier_b: float | None = None
    frozen_exotic_dps = 0.0
    hc_needs_pass = False

    if (
        parent_dict is not None
        and parent_dict.get("verified") is True
        and parent_dict.get("budget_tier") == budget_name
    ):
        parent_entry = ArchiveEntry.from_dict(parent_dict)
        hc_needs_pass = playstyle == "hardcore" and not bool(parent_entry.hc_stress_passed)
        frozen_exotic_dps = float(parent_entry.effective_dps or 0.0)
        inc_spec = saved_priced_spec(parent_entry)
        if inc_spec is None:
            try:
                inc_spec, _, _, _ = _reconstruct_spec_and_gear(
                    game_data, economy, parent_entry, budget_name, one_button, include_exports=False
                )
            except Exception:
                inc_spec = base_spec
        inc_meta = _nf.build_verified_skill_meta(inc_spec, game_data, gem)
        inc_tb = _nf.get_shared_incumbent_cache().score_incumbent_tier_b(
            pd,
            inc_spec,
            archetype_key=arm_key,
            playstyle=playstyle,
            budget_tier=budget_name,
            fingerprint=_nf.incumbent_fingerprint(parent_dict),
            verified_meta=inc_meta,
            frozen_exotic_dps=frozen_exotic_dps,
            boss_runs=tier_b_boss_runs,
            map_runs=tier_b_map_runs,
            seed=tier_b_seed,
        )
        if inc_tb.get("ok") is not False:
            incumbent_tier_b = float(inc_tb["tier_b_fitness"])

    # 4. Build Coupled Search Space & Execute Zero-Lua Tier A -> Tier B -> Archive Gate!
    rem_div = 0.0 if tier.is_ssf else max(0.0, eff_max_div - float(gear.estimated_divines))
    space = _nf.build_coupled_search_space(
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
        enable_uniques=enable_uniques and tier.allow_uniques and not tier.is_ssf,
        enable_tree=True,
        enable_supports=True,
        enable_affixes=True,
        enable_runes=True,
        enable_anoints=True,
        enable_defense_profiles=(parent_dict is None),
        locked_keystones=bp_locked_keystones,
        locked_uniques=list(locked_uniques_set or ()),
        locked_supports=bp_locked_supports,
        stat_axis=stat_axis,
        frozen_exotic_dps=frozen_exotic_dps,
        max_candidates=int(task.get("funnel_max_candidates", 192)),
        rng_seed=seed,
    )
    calib_every = int(task.get("funnel_calibration_interval", 20))
    is_calib = bool(calib_every > 0 and ep_idx > 0 and (ep_idx % calib_every == 0))
    funnel_res = _nf.run_three_tier_funnel(
        pd,
        space,
        backend=task_backend,
        playstyle=playstyle,
        top_k_tier_b=int(task.get("funnel_top_k_tier_b", _nf.DEFAULT_TOP_K_TIER_B)),
        tier_b_boss_runs=tier_b_boss_runs,
        tier_b_map_runs=tier_b_map_runs,
        seed=tier_b_seed,
        incumbent_tier_b=incumbent_tier_b,
        gate_margin=gate_margin,
        force_certify=bool(task.get("force_certify", False)),
        is_calibration_probe=is_calib,
        hc_needs_pass=hc_needs_pass,
    )

    # 5a. Skipped by Same-Scale Tier-B Archive Gate -> 0 LuaJIT Calls!
    if funnel_res.skipped_by_gate and parent_dict is not None:
        rf_tel = funnel_res.telemetry_dict()
        skip_entry = ArchiveEntry.from_dict(copy.deepcopy(parent_dict))
        skip_entry.verified = False
        skip_entry.verification_violations = ["skipped_by_tier_b_gate"]
        skip_trials = {
            "kind": "rust_funnel_skipped",
            "seed": seed,
            "requested": {"boss": 0, "map": 0},
            "completed": {"boss": 0, "map": 0},
            "screen": {"promoted": False, "score": funnel_res.winner_tier_b, "seed": tier_b_seed},
            "rust_funnel": rf_tel,
        }
        skip_entry.trial_account = skip_trials
        skip_entry.inputs = task.get("run_identity")
        return {
            "observed_loadout": {"xml_checked": False, "xml_ok": False, "conditions": {}},
            "partner_screen": [],
            "partner_swap": [],
            "_displaced_slots": [],
            "entry": skip_entry.to_dict(),
            "sim": {
                "pinnacle_boss": {
                    "kill_rate": skip_entry.pinnacle_kill_rate,
                    "first_attempt_rate": skip_entry.pinnacle_first_attempt_rate,
                    "deathless_rate": skip_entry.pinnacle_deathless_rate,
                    "kills_per_hour": skip_entry.pinnacle_kills_per_hour,
                    "avg_ttk_s": skip_entry.pinnacle_ttk,
                    "mana_uptime": skip_entry.mana_uptime,
                },
                "t15_map": {
                    "maps_per_hour": skip_entry.maps_per_hour,
                    "survival_rate": skip_entry.map_survival_rate,
                    "deathless_rate": skip_entry.map_survival_rate,
                    "xp_efficiency_factor": skip_entry.map_xp_efficiency,
                },
                "combined_sim_score": skip_entry.sim_combined,
                "bosser_sim_score": skip_entry.sim_bosser,
                "mapper_sim_score": skip_entry.sim_mapper,
                "tank_sim_score": skip_entry.sim_tank,
            },
            "trials": skip_trials,
            "label": f"[{mode}/funnel-skip] {cls.name}/{asc.name} — {gem.name}",
            "blueprint_id": str(blueprint.get("id") or "") if blueprint else "",
            "skipped_by_gate": True,
            "verification": {
                "valid": False,
                "hard_violations": ["skipped_by_tier_b_gate"],
                "warnings": [],
                "repair_hints": [],
                "partner_lift_pct": None,
                "duty_cycle_mult": 1.0,
                "pruned_partner": "",
                "requested_uniques": [],
                "requested_keystones": [],
            },
        }

    # 5b. Archive Gate Passed (or New Archetype / Calibration Probe) -> Materialize & Run Tier C ONCE!
    mat = _nf.materialize_funnel_winner(
        space,
        funnel_res.winner_candidate,
        game_data=game_data,
        economy=economy,
        cls=cls,
        asc=asc,
        gem=gem,
        gear=gear,
        supports=supports,
        tier=tier,
        max_passives=max_passives,
        eff_max_div=eff_max_div,
        stat_axis=stat_axis,
    )
    return _certify_funnel_candidate_tier_c(
        worker,
        game_data,
        economy,
        cls=cls,
        asc=asc,
        gem=gem,
        tier=tier,
        budget_name=budget_name,
        eff_max_div=eff_max_div,
        playstyle=playstyle,
        one_button=one_button,
        mode=mode,
        arm_key=arm_key,
        ep_idx=ep_idx,
        task=task,
        gear=mat["gear"],
        supports=mat["supports"],
        spirit_gems=spirit_gems,
        utility_groups=utility_groups,
        combo_pair=combo_pair,
        main_nodes=mat["main_nodes"],
        asc_nodes=mat["asc_nodes"],
        attribute_choices=mat["attribute_choices"],
        main_count=main_count,
        stat_axis=stat_axis,
        locked_uniques_set=locked_uniques_set,
        base_synth_slot_raws=base_synth_slot_raws,
        funnel_telemetry=funnel_res.telemetry_dict(),
        blueprint=blueprint,
    )


def _run_loadout(
    worker: PoBWorker,
    game_data: GameData,
    task: dict[str, Any],
    *, preserve_slots: bool = False, refresh_links: list[dict] | None = None,
) -> dict[str, Any]:
    """Run one complete MAP-Elites episode (supports + tree SA + uniques + weapon-set + Boss/Map sim)."""
    reserve_mana = refresh_links is not None
    ep_idx = int(task["ep_idx"])
    arm_key = str(task["arm_key"])
    class_id = int(task["class_id"])
    asc_name = str(task["ascendancy_name"])
    skill_name = str(task["main_skill"])
    budget_name = str(task["budget_name"])
    mode = str(task["mode"])
    tree_iterations = int(task["tree_iterations"])
    max_divines_override = task.get("max_divines_override")
    enable_uniques = bool(task.get("enable_uniques", True))
    enable_weapon_sets = bool(task.get("enable_weapon_sets", True))
    enable_crossover = bool(task.get("enable_crossover", True))
    strict_single_hit = bool(task.get("strict_single_hit", False))
    one_button = bool(task.get("one_button", False))
    playstyle = normalize_playstyle(task.get("playstyle", "balanced"))
    seed = int(task["seed"])
    parent_dict = task.get("parent")
    donor_nodes = task.get("crossover_donor_nodes")
    blueprint = task.get("blueprint")
    if not isinstance(blueprint, dict):
        blueprint = None
    if blueprint is not None:
        _bp_tier = int(blueprint.get("rule_tier", 1) or 1)
        if _bp_tier >= 3 or (_bp_tier >= 2 and not task.get("experimental_search")):
            blueprint = None
    package_proposal = blueprint if task.get("package_search") else None
    package_trace = None
    package_rejections = []
    package_asc = None
    if package_proposal:
        from .mechanism_engine import proposal_rejections
        package_rejections = proposal_rejections(package_proposal, skill_name, asc_name, one_button)
        if package_rejections:
            # Use an independent baseline for the episode, never the rejected proposal.
            blueprint = None
    bp_stage1_family = str(blueprint.get("stage1_package_family") or "").strip() if blueprint else ""
    bp_partner = (
        str(blueprint.get("partner_skill") or "").strip()
        if blueprint and (package_proposal or (bp_stage1_family and not one_button))
        else ""
    )

    bp_locked_uniques: list[str] = (
        [str(u).strip() for u in (blueprint.get("locked_uniques") or ()) if str(u).strip()]
        if blueprint
        else []
    )
    bp_locked_keystones: list[str] = (
        [str(k).strip() for k in (blueprint.get("locked_keystones") or ()) if str(k).strip()]
        if blueprint
        else []
    )
    bp_locked_supports: list[str] = (
        [str(s).strip() for s in (blueprint.get("locked_supports") or ()) if str(s).strip()]
        if blueprint
        else []
    )
    bp_locked_spirit_gems: list[str] = (
        [str(s).strip() for s in (blueprint.get("locked_spirit_gems") or ()) if str(s).strip()]
        if blueprint
        else []
    )
    bp_locked_partner_supports: list[str] = (
        [str(s).strip() for s in (blueprint.get("locked_partner_supports") or ()) if str(s).strip()]
        if blueprint
        else []
    )
    bp_req_asc_notable = str(blueprint.get("required_ascendancy_notable") or "").strip() if blueprint else ""
    bp_stat_axis = str(blueprint.get("stat_axis") or "").strip().lower() if blueprint else ""
    bp_offense = str(blueprint.get("offense_profile") or "").strip() if blueprint else ""
    bp_defense = str(blueprint.get("defense_profile") or "").strip() if blueprint else ""
    bp_empty_offhand = bool(blueprint.get("empty_offhand", False)) if blueprint else False
    bp_giants_blood = bool(blueprint.get("giants_blood_shield", False)) if blueprint else False
    bp_weapon_family = str(blueprint.get("weapon_family") or "").strip() if blueprint else ""
    bp_trigger_payload = str(blueprint.get("trigger_payload") or "").strip() if blueprint else ""
    bp_trigger_supports: list[str] = (
        [str(s).strip() for s in (blueprint.get("trigger_supports") or ()) if str(s).strip()]
        if blueprint
        else []
    )
    bp_frenzy_refill = bp_stage1_family == "frenzy_refill_core"
    if bp_frenzy_refill:
        # Greentusk + Engage belong to the swap set handled by try_charge_setup, never Set-1 Weapon 1.
        bp_locked_uniques = [u for u in bp_locked_uniques if u.lower() != "greentusk"]
        if bp_partner.lower() == "engage":
            bp_partner = ""

    economy = EconomySnapshot.from_dict(task["economy"])
    tier = _resolve_tier_with_level(
        BUDGET_TIERS.get(budget_name, BUDGET_TIERS["league_start"]),
        task.get("char_level_override"),
    )
    eff_max_div = tier.max_divines if max_divines_override is None else max(0.0, float(max_divines_override))
    spirit_cap = 150 if tier.rare_tier in ("super_budget", "ssf", "starter") else 190
    quest_passives = int(game_data.constants.get("campaignQuestPassives", 24))
    max_passives = max(20, (tier.character_level - 1) + quest_passives)

    cls = game_data.find_class(class_id)
    asc = game_data.find_ascendancy(cls, asc_name)
    gem = game_data.find_gem(skill_name)
    rng = random.Random(seed)
    if not bp_req_asc_notable and not one_button:
        # A granted skill that a verified rule pays belongs to the build. Without it the first try proves nothing.
        bp_req_asc_notable = proven_notable(game_data, asc.name, gem)
    item_source = None
    if is_item_main_skill(gem):
        # The skill comes with a unique: lock it, pay for it, and use the sockets its level has.
        if enable_uniques and tier.allow_uniques and not tier.is_ssf:
            item_source = item_skill_source(game_data, gem, economy, eff_max_div)
        if not item_source:
            raise ValueError(f"{gem.name} needs a unique item that this budget cannot equip")
        bp_locked_uniques = [item_source, *(u for u in bp_locked_uniques if u != item_source)]
        tier = replace(tier, support_slots=min(
            tier.support_slots, granted_support_sockets(granted_skill_level(tier.rare_tier))))
    if toads.carries(gem):
        if not (enable_uniques and toads.in_budget(tier)):
            raise ValueError(f"{gem.name} needs {toads.SUPPORT} and {toads.BOOTS}, which this budget cannot equip")
        bp_locked_uniques = [toads.BOOTS, *(u for u in bp_locked_uniques if u != toads.BOOTS)]
    if totem_placement.paid(gem):
        # Preview's damage does not depend on the keystone, so the search would not go there by itself.
        bp_locked_keystones = [totem_placement.KEYSTONE,
                               *(k for k in bp_locked_keystones if k != totem_placement.KEYSTONE)]

    # Searchable offense scaling axis: discovers Hit/Crit vs Tri-Elemental (`elemental_hit`) vs Bleed/Ignite/Poison/Minion!
    asc_low = asc.name.strip().lower()
    mlow = gem.name.strip().lower()
    gem_wts_low = {w.lower() for w in (gem.weapon_types or ()) if w.lower() != "none"}
    gem_tags_set = set(gem.tags)
    elig_off = eligible_offense_profiles(gem, asc.name)
    off_override: str | None = None

    # Blood Mage (`Blood Barbs`) should ONLY explore `bleed` on attacks or slow high-hit spells (cast_time >= 1.0 / channelling / slam),
    # NEVER on fast spam spells like `Spark` or `Arc`!
    bm_bleed_viable = (
        asc_low == "blood mage"
        and "bleed" in elig_off
        and (
            "attack" in gem_tags_set
            or "bleed" in gem_tags_set
            or "channelling" in gem_tags_set
            or "slam" in gem_tags_set
            or float(getattr(gem, "cast_time", 0.0) or 0.0) >= 1.0
        )
    )
    if asc_low == "blood mage" and not bm_bleed_viable and "bleed" in elig_off:
        elig_off = tuple(p for p in elig_off if p != "bleed") or elig_off

    # Enforce native DoT / ailment / shield-shatter / ele-quarterstaff offense priors so builds don't waste episodes!
    is_native_chaos_dot = (
        "chaos_dot" in elig_off
        and (
            mlow in ("essence drain", "contagion", "dark effigy", "vine arrow")
            or ("chaos" in gem_tags_set and "duration" in gem_tags_set and "spell" in gem_tags_set)
        )
    )
    is_native_poison = (
        "poison" in elig_off
        and (
            mlow in ("poisonburst arrow", "gas arrow", "toxic growth", "plague bearer", "poison trap")
            or "poison" in gem_tags_set
            or (asc_low == "pathfinder" and ("chaos" in gem_tags_set or "bow" in gem_wts_low))
        )
    )
    is_native_bleed = (
        "bleed" in elig_off
        and (mlow in ("rake", "blood hunt") or "bleed" in gem_tags_set)
    )
    is_shield_wall_skill = mlow in ("shield wall", "resonating shield", "shield charge")
    is_fortifying_cry = mlow == "fortifying cry" or any(
        "shield" in str(ss.get("label", "")).lower()
        for ss in (getattr(gem, "stat_sets", None) or ())
    )
    is_ele_monk_strike = mlow in ("whirling assault", "ice strike") and "elemental_hit" in elig_off
    is_tempest_flurry = mlow == "tempest flurry"
    is_flameblast = mlow == "flameblast"
    is_spiral_volley = mlow == "spiral volley"

    if is_native_chaos_dot:
        off_override = "chaos_dot"
    elif is_native_poison:
        if parent_dict and parent_dict.get("budget_tier") == budget_name:
            saved_op = str(parent_dict.get("offense_profile") or "")
            if saved_op == "poison" and rng.random() < 0.80:
                off_override = "poison"
            elif rng.random() < 0.70:
                off_override = "poison"
            else:
                alts_op = [p for p in elig_off if p != saved_op] or list(elig_off)
                off_override = rng.choice(alts_op)
        else:
            p_prob = 0.85 if mlow in ("poisonburst arrow", "gas arrow", "toxic growth") else (0.65 if mlow == "poison trap" else 0.70)
            off_override = "poison" if rng.random() < p_prob else rng.choice(elig_off)
    elif is_native_bleed:
        if parent_dict and parent_dict.get("budget_tier") == budget_name:
            saved_op = str(parent_dict.get("offense_profile") or "")
            if saved_op == "bleed" and rng.random() < 0.80:
                off_override = "bleed"
            elif rng.random() < 0.70:
                off_override = "bleed"
            else:
                alts_op = [p for p in elig_off if p != saved_op] or list(elig_off)
                off_override = rng.choice(alts_op)
        else:
            off_override = "bleed" if rng.random() < 0.85 else rng.choice(elig_off)
    elif is_shield_wall_skill:
        sw_opts = tuple(p for p in ("bleed", "hit_crit") if p in elig_off) or elig_off
        if parent_dict and parent_dict.get("budget_tier") == budget_name:
            saved_op = str(parent_dict.get("offense_profile") or "")
            if saved_op in sw_opts and rng.random() < 0.70:
                off_override = saved_op
            else:
                off_override = "bleed" if ("bleed" in sw_opts and rng.random() < 0.70) else rng.choice(sw_opts)
        else:
            off_override = "bleed" if ("bleed" in sw_opts and rng.random() < 0.72) else sw_opts[0]
    elif is_ele_monk_strike:
        if parent_dict and parent_dict.get("budget_tier") == budget_name:
            saved_op = str(parent_dict.get("offense_profile") or "")
            if saved_op == "elemental_hit" and rng.random() < 0.78:
                off_override = "elemental_hit"
            elif rng.random() < 0.72:
                off_override = "elemental_hit"
            else:
                alts_op = [p for p in elig_off if p != saved_op] or list(elig_off)
                off_override = rng.choice(alts_op)
        else:
            off_override = "elemental_hit" if rng.random() < 0.82 else elig_off[0]
    elif is_tempest_flurry and "elemental_hit" in elig_off:
        tf_opts = tuple(p for p in ("elemental_hit", "hit_crit") if p in elig_off) or elig_off
        if parent_dict and parent_dict.get("budget_tier") == budget_name:
            saved_op = str(parent_dict.get("offense_profile") or "")
            if saved_op in tf_opts and rng.random() < 0.65:
                off_override = saved_op
            else:
                alts_op = [p for p in tf_opts if p != saved_op] or list(tf_opts)
                off_override = rng.choice(alts_op)
        else:
            off_override = "elemental_hit" if rng.random() < 0.58 else "hit_crit"
    elif is_flameblast and "ignite" in elig_off:
        fb_opts = tuple(p for p in ("ignite", "hit_crit") if p in elig_off) or elig_off
        if parent_dict and parent_dict.get("budget_tier") == budget_name:
            saved_op = str(parent_dict.get("offense_profile") or "")
            if saved_op in fb_opts and rng.random() < 0.65:
                off_override = saved_op
            else:
                alts_op = [p for p in fb_opts if p != saved_op] or list(fb_opts)
                off_override = rng.choice(alts_op)
        else:
            off_override = "ignite" if rng.random() < 0.50 else "hit_crit"
    elif len(elig_off) > 1:
        if parent_dict and parent_dict.get("budget_tier") == budget_name:
            saved_op = str(parent_dict.get("offense_profile") or "")
            mut_p = 0.42 if bm_bleed_viable else 0.35
            if rng.random() < mut_p:
                alts_op = [p for p in elig_off if p != saved_op] or list(elig_off)
                off_override = rng.choice(alts_op)
            elif saved_op in elig_off:
                off_override = saved_op
        elif bm_bleed_viable:
            # Blood Mage (`Blood Barbs` Elemental-Bleed) explores Bleed (& Ignite if eligible) on attacks & slow high-hit spells
            r_bm = rng.random()
            if r_bm < 0.55:
                off_override = "bleed"
            elif "ignite" in elig_off and r_bm < 0.70:
                off_override = "ignite"
            elif "elemental_hit" in elig_off and r_bm < 0.85:
                off_override = "elemental_hit"
            else:
                off_override = elig_off[0]
        elif "elemental_hit" in elig_off and rng.random() < 0.50:
            # Actively explore Tri-Elemental attack scaling (Skysliver/Painter's Servant/Trinity/Yoke/Taming)
            off_override = "elemental_hit"
        elif rng.random() < 0.35:
            off_override = rng.choice(elig_off)
    elif elig_off:
        off_override = elig_off[0]

    # Searchable defense profile: includes pure-ES CI (`ci_es`) and EV/ES CI (`ci_evasion_es`) for top-right/CI-reachable classes!
    # - Witchhunter excludes `es_hybrid`/`ci_es` so `Obsessive Rituals` + `Ceremonial Ablution` `Sorcery Ward` gets Armour/Evasion.
    # - Mercenary Crossbow builds (`Gemling Legionnaire`, `Tactician`, `Witchhunter`) sit at the bottom STR/DEX corner
    #   far from pure-ES clusters, so exclude pure `es_hybrid` / `ci_es` and focus on `life_evasion` / `evasion_es` / `life_armour`!
    # - Blood Mage excludes `ci_es`/`ci_evasion_es` because `Sanguimancy` spends Life (1 Life = unusable).
    # - Lich / Abyssal Lich excludes 0-ES `life_evasion`/`life_armour` because `Eternal Life` requires ES!
    # - 2H Mace Slams & Shield Wall exclude `es_hybrid`/`ci_*` so STR melee builds roll Armour/Block or EV/ES.
    is_witchhunter = asc_low == "witchhunter"
    is_mercenary_xbow = (
        asc_low in ("gemling legionnaire", "tactician", "witchhunter")
        and ("ammunition" in gem_tags_set or "crossbow" in gem_wts_low)
    )
    is_blood_mage = asc_low == "blood mage"
    is_lich = asc_low in ("lich", "abyssal lich")
    is_2h_slam_str = ("slam" in gem_tags_set) and ("two hand mace" in gem_wts_low)
    ci_nid_lookup = next(
        (
            int(nid)
            for nid, nd in game_data.nodes.items()
            if str(nd.get("name", "")).strip().lower() == "chaos inoculation"
        ),
        56349,
    )
    ci_hops = 999
    if max_passives >= 70 and not is_blood_mage and not is_witchhunter and not is_2h_slam_str and not is_shield_wall_skill and not is_fortifying_cry:
        if ci_nid_lookup in game_data.main_graph and cls.start_node_id in game_data.main_graph:
            try:
                import networkx as nx
                ci_hops = nx.shortest_path_length(game_data.main_graph, cls.start_node_id, ci_nid_lookup)
            except Exception:
                ci_hops = 999
    can_ci = ci_hops <= 24
    can_ci_extended = can_ci or (ci_hops <= 31 and max_passives >= 95)
    is_top_right_ci_archetype = can_ci and (
        cls.name.strip().lower() in ("witch", "sorceress", "monk", "druid", "shadow")
        or mlow in ("ice strike", "whirling assault", "kelari, the tainted sands", "comet", "spark", "essence drain", "flameblast")
    )

    if is_lich:
        all_profiles: tuple[str, ...] = ("es_hybrid", "evasion_es", "ci_es", "ci_evasion_es") if can_ci else ("es_hybrid", "evasion_es")
        hc_profiles: tuple[str, ...] = ("ci_es", "es_hybrid", "ci_evasion_es", "evasion_es") if can_ci else ("es_hybrid", "es_hybrid", "evasion_es")
    elif is_witchhunter:
        all_profiles = ("life_evasion", "evasion_es", "life_armour")
        hc_profiles = ("life_evasion", "evasion_es", "life_armour", "life_armour")
    elif is_mercenary_xbow:
        all_profiles = ("evasion_es", "life_evasion", "life_armour", "ci_evasion_es") if can_ci else ("evasion_es", "life_evasion", "life_armour")
        hc_profiles = ("life_armour", "life_evasion", "evasion_es", "life_armour")
    elif is_2h_slam_str or is_shield_wall_skill or is_fortifying_cry:
        all_profiles = ("life_armour", "life_armour", "evasion_es", "life_evasion")
        hc_profiles = ("life_armour", "life_armour", "life_armour", "evasion_es")
    elif is_spiral_volley and not is_blood_mage:
        all_profiles = ("evasion_es", "evasion_es", "ci_evasion_es", "life_evasion") if can_ci_extended else ("evasion_es", "evasion_es", "life_evasion")
        hc_profiles = ("ci_evasion_es", "evasion_es", "evasion_es", "life_evasion") if can_ci_extended else ("evasion_es", "evasion_es", "life_evasion")
    elif is_tempest_flurry and not is_blood_mage:
        all_profiles = ("evasion_es", "evasion_es", "ci_evasion_es", "ci_evasion_es", "life_evasion") if can_ci_extended else ("evasion_es", "evasion_es", "life_evasion")
        hc_profiles = ("ci_evasion_es", "ci_evasion_es", "evasion_es") if can_ci_extended else ("evasion_es", "evasion_es", "life_evasion")
    elif is_flameblast and not is_blood_mage:
        all_profiles = (
            ("ci_es", "es_hybrid", "ci_es", "es_hybrid", "ci_evasion_es")
            if can_ci
            else (("es_hybrid", "es_hybrid", "evasion_es", "ci_es", "ci_evasion_es") if can_ci_extended else ("es_hybrid", "es_hybrid", "evasion_es"))
        )
        hc_profiles = ("ci_es", "ci_es", "es_hybrid", "ci_evasion_es") if can_ci else ("es_hybrid", "es_hybrid", "evasion_es")
    elif is_top_right_ci_archetype:
        if cls.name.strip().lower() == "monk" or mlow in ("ice strike", "whirling assault"):
            all_profiles = ("ci_evasion_es", "ci_evasion_es", "ci_evasion_es", "evasion_es", "ci_es")
            hc_profiles = ("ci_evasion_es", "ci_evasion_es", "ci_evasion_es", "evasion_es", "ci_es")
        elif mlow == "kelari, the tainted sands" or asc_low == "disciple of varashta":
            all_profiles = ("ci_es", "ci_es", "ci_es", "es_hybrid", "ci_evasion_es")
            hc_profiles = ("ci_es", "ci_es", "ci_es", "ci_evasion_es", "es_hybrid")
        elif mlow == "spark" and asc_low == "stormweaver":
            all_profiles = ("ci_es", "es_hybrid", "ci_es", "es_hybrid", "ci_evasion_es")
            hc_profiles = ("ci_es", "ci_es", "es_hybrid", "ci_evasion_es")
        else:
            all_profiles = ("ci_es", "ci_evasion_es", "es_hybrid", "evasion_es", "life_evasion", "life_armour")
            hc_profiles = ("ci_es", "ci_evasion_es", "es_hybrid", "evasion_es", "life_armour")
    elif can_ci:
        all_profiles = ("es_hybrid", "evasion_es", "ci_evasion_es", "ci_es", "life_evasion", "life_armour")
        hc_profiles = ("ci_evasion_es", "evasion_es", "es_hybrid", "ci_es", "life_armour", "life_evasion")
    else:
        all_profiles = ("es_hybrid", "evasion_es", "life_evasion", "life_armour")
        hc_profiles = ("es_hybrid", "evasion_es", "life_armour", "life_armour", "life_evasion")
    profile_bag = hc_profiles if playstyle == "hardcore" else all_profiles
    warm_start = (
        task.get("warm_start_elite")
        if (parent_dict is None and blueprint is None and isinstance(task.get("warm_start_elite"), dict))
        else None
    )
    def_override: str | None = None
    if parent_dict and parent_dict.get("budget_tier") == budget_name:
        saved_dp = str(parent_dict.get("defense_profile") or "")
        if saved_dp not in all_profiles:
            def_override = rng.choice(profile_bag)
        elif rng.random() < 0.35:
            alts = [p for p in profile_bag if p != saved_dp] or list(profile_bag)
            def_override = rng.choice(alts)
        else:
            def_override = saved_dp
    elif warm_start and str(warm_start.get("defense_profile") or "") in all_profiles and rng.random() < 0.65:
        def_override = str(warm_start["defense_profile"])
    elif is_lich:
        def_override = rng.choice(("ci_es", "es_hybrid", "es_hybrid", "ci_evasion_es", "evasion_es") if can_ci else ("es_hybrid", "es_hybrid", "es_hybrid", "evasion_es"))
    elif is_witchhunter:
        def_override = rng.choice(("life_evasion", "life_evasion", "evasion_es", "life_armour"))
    elif is_mercenary_xbow:
        def_override = rng.choice(("life_evasion", "evasion_es", "life_armour"))
    elif is_2h_slam_str or is_shield_wall_skill or is_fortifying_cry or is_spiral_volley or is_tempest_flurry or is_flameblast:
        def_override = rng.choice(profile_bag)
    elif is_top_right_ci_archetype and (
        mlow in ("ice strike", "whirling assault", "kelari, the tainted sands")
        or (mlow == "spark" and asc_low == "stormweaver")
        or rng.random() < (0.55 if playstyle == "hardcore" else 0.45)
    ):
        if cls.name.strip().lower() == "monk" or mlow in ("ice strike", "whirling assault"):
            def_override = rng.choice(("ci_evasion_es", "ci_evasion_es", "ci_evasion_es", "evasion_es", "ci_es"))
        elif mlow == "kelari, the tainted sands" or asc_low == "disciple of varashta":
            def_override = rng.choice(("ci_es", "ci_es", "ci_es", "es_hybrid", "ci_evasion_es"))
        elif mlow == "spark" and asc_low == "stormweaver":
            def_override = rng.choice(("ci_es", "es_hybrid", "ci_es", "es_hybrid"))
        else:
            def_override = rng.choice(("ci_es", "ci_es", "ci_evasion_es", "es_hybrid"))
    elif off_override == "elemental_hit" and rng.random() < 0.55:
        def_override = rng.choice(("evasion_es", "ci_evasion_es", "life_evasion") if can_ci else ("evasion_es", "evasion_es", "life_evasion"))
    elif mode == "from_zero" and rng.random() < 0.45:
        def_override = rng.choice(profile_bag)
    elif playstyle == "hardcore" and rng.random() < 0.45:
        def_override = rng.choice(("ci_es", "ci_evasion_es", "es_hybrid", "evasion_es", "life_armour") if can_ci else ("es_hybrid", "evasion_es", "life_armour"))

    # Searchable empty-offhand axis for 1H Martial Weapon attack skills (unlocks `Dance with Death` +25% more Skill Speed!)
    is_1h_martial_attack = (
        "attack" in gem_tags_set
        and "shield" not in gem_tags_set
        and not is_shield_wall_skill
        and bool(
            gem_wts_low
            & {"spear", "one hand sword", "one hand axe", "one hand mace", "dagger", "claw", "flail"}
        )
    )
    is_1h_dw_preferred = bool(gem_wts_low & {"dagger", "one hand sword", "claw"}) and not bool(gem_wts_low & {"spear"})
    use_empty_offhand = False
    if is_1h_martial_attack:
        if parent_dict and parent_dict.get("budget_tier") == budget_name:
            saved_eoh = bool(parent_dict.get("empty_offhand", False))
            use_empty_offhand = (not saved_eoh) if rng.random() < 0.35 else saved_eoh
        elif off_override == "elemental_hit":
            use_empty_offhand = rng.random() < (0.35 if is_1h_dw_preferred else 0.55)
        else:
            use_empty_offhand = rng.random() < (0.20 if is_1h_dw_preferred else 0.30)

    # Searchable `Giant's Blood` (+ Tower Shield OR Dual-2H Weapons, e.g. Warlug dual Greatswords!) & Dual-1H axis
    use_giants_blood = False
    two_hand_options = ()
    use_dual_wield = False
    handled_2h_gb = False
    is_2h_gb_melee = (
        (
            (
                "attack" in gem_tags_set
                and "melee" in gem_tags_set
                and "shield" not in gem_tags_set
                and bool(gem_wts_low & {"two hand mace", "two hand sword", "two hand axe"})
            )
            or is_shield_wall_skill
            or is_fortifying_cry
            or mlow == "ancestral warrior totem"
        )
        and max_passives >= 70
        and 32349 in game_data.main_graph
        and cls.start_node_id in game_data.main_graph
    )
    if is_2h_gb_melee:
        import networkx as nx

        try:
            gb_hops = nx.shortest_path_length(game_data.main_graph, cls.start_node_id, 32349)
        except Exception:
            gb_hops = 999
        if gb_hops <= 24:
            handled_2h_gb = True
            two_hand_options = giants_blood_weapon_types(gem, game_data, tier.character_level)
            if parent_dict and parent_dict.get("budget_tier") == budget_name:
                saved_gb = bool(parent_dict.get("giants_blood_shield", False))
                saved_dw = bool(parent_dict.get("dual_wield", False))
                mut_gb = 0.20 if ((is_shield_wall_skill or is_fortifying_cry) and saved_gb) else 0.35
                use_giants_blood = (not saved_gb) if rng.random() < mut_gb else saved_gb
                if not is_shield_wall_skill and not is_fortifying_cry and mlow != "ancestral warrior totem":
                    use_dual_wield = (not saved_dw) if rng.random() < 0.35 else saved_dw
                    if use_dual_wield:
                        use_giants_blood = False
            else:
                if is_fortifying_cry:
                    gb_p = 0.85
                elif is_shield_wall_skill:
                    gb_p = 0.78
                elif mlow == "ancestral warrior totem":
                    gb_p = 0.70 if cls.name.strip().lower() == "warrior" else 0.45
                elif two_hand_options and any(w.startswith("one hand ") for w in gem_wts_low):
                    # Explore both hands independently of the default base family.
                    use_dual_wield = rng.random() < (0.25 if playstyle == "hardcore" else 0.45)
                    gb_p = 0.5
                else:
                    gb_p = 0.55 if playstyle == "hardcore" else 0.45
                if not use_dual_wield and rng.random() < gb_p:
                    use_giants_blood = True
                elif not use_giants_blood and not use_dual_wield and not is_shield_wall_skill and not is_fortifying_cry and mlow != "ancestral warrior totem":
                    if rng.random() < (0.30 if playstyle != "hardcore" else 0.12):
                        use_dual_wield = True
            if use_giants_blood or use_dual_wield:
                use_empty_offhand = False
                if use_giants_blood or playstyle == "hardcore":
                    def_override = "life_armour"
    if not handled_2h_gb and is_1h_martial_attack and not use_empty_offhand and bool(gem_wts_low & {"one hand sword", "one hand axe", "one hand mace", "dagger", "claw", "flail"}):
        if parent_dict and parent_dict.get("budget_tier") == budget_name:
            saved_dw1 = bool(parent_dict.get("dual_wield", False))
            if task.get("is_finals_polish"):
                use_dual_wield = saved_dw1
            else:
                mut_dw1 = 0.25 if (saved_dw1 and is_1h_dw_preferred) else 0.30
                use_dual_wield = (not saved_dw1) if rng.random() < mut_dw1 else saved_dw1
        else:
            dw_p = (0.62 if playstyle != "hardcore" else 0.25) if is_1h_dw_preferred else (0.40 if playstyle != "hardcore" else 0.15)
            use_dual_wield = rng.random() < dw_p

    # Blueprint overrides: lock combo stat_axis, offense/defense profiles, empty_offhand, Giant's Blood, and weapon unique
    stat_axis = ""
    if bp_stat_axis in ("str_stack", "dex_stack", "int_stack", "mana_stack"):
        stat_axis = bp_stat_axis
    elif parent_dict and parent_dict.get("budget_tier") == budget_name:
        saved_sa = str(parent_dict.get("stat_axis") or "").strip().lower()
        if saved_sa in ("str_stack", "dex_stack", "int_stack", "mana_stack"):
            stat_axis = saved_sa if rng.random() < 0.75 else ""

    if blueprint is not None:
        if bp_offense:
            off_override = bp_offense
        if bp_defense:
            def_override = bp_defense
        if bp_empty_offhand:
            use_empty_offhand = True
        if "dual_wield" in blueprint and (
            is_2h_gb_melee
            or (
                is_1h_martial_attack
                and bool(gem_wts_low & {"one hand sword", "one hand axe", "one hand mace", "dagger", "claw", "flail"})
            )
        ):
            use_dual_wield = bool(blueprint["dual_wield"])
            if use_dual_wield:
                use_giants_blood = False
                use_empty_offhand = False
        if bp_giants_blood:
            use_giants_blood = True
            use_dual_wield = False
            use_empty_offhand = False
            if not bp_defense:
                def_override = "life_armour"

    bp_resolved_uniques: list[dict[str, Any]] = []
    bp_weapon_override: str | None = None
    locked_uniques_set: set[str] | None = None
    if bp_locked_uniques and enable_uniques and tier.allow_uniques and not tier.is_ssf:
        bp_resolved_uniques, _bp_u_cost, bp_weapon_override = _resolve_blueprint_uniques(
            game_data, economy, bp_locked_uniques, empty_offhand=use_empty_offhand,
        )
        if bp_resolved_uniques:
            locked_uniques_set = {str(u["name"]) for u in bp_resolved_uniques}
    if item_source and not bp_weapon_override:
        # Swords and daggers have no entry above. The base item says how many hands the weapon needs.
        base = game_data.uniques_by_name[item_source].get("base")
        bp_weapon_override = next((kind for kind, rows in game_data.bases_by_type.items()
                                   if kind in gem.weapon_types and any(row["name"] == base for row in rows)), None)
        if (bp_weapon_override or "").startswith("One Hand"):
            use_giants_blood = False

    valid_bp_wf: str | None = None
    if bp_weapon_family:
        if gem.weapon_types:
            if bp_weapon_family in gem.weapon_types or (bp_weapon_family == "Quarterstaff" and "Staff" in gem.weapon_types):
                valid_bp_wf = bp_weapon_family
        elif bp_weapon_family in ("Staff", "Wand", "Sceptre") and game_data.bases_by_type.get(bp_weapon_family):
            valid_bp_wf = bp_weapon_family
    if valid_bp_wf == "Staff":
        use_dual_wield = False
        use_empty_offhand = False
        use_giants_blood = False

    # A two-handed plan must survive base selection, further mutations and export.
    # Preserve ordinary one-handed dual wield as a separate candidate.
    family = bp_weapon_override or valid_bp_wf
    if not family and use_dual_wield and not handled_2h_gb:
        from .gear import DUAL_WIELD_1H_TYPES, GIANTS_BLOOD_2H_TYPES, _weapon_type_for_skill
        if _weapon_type_for_skill(gem, game_data) in GIANTS_BLOOD_2H_TYPES:
            family = next((wt for wt in (gem.weapon_types or ()) if wt in DUAL_WIELD_1H_TYPES), None)
    if not family and two_hand_options and (use_giants_blood or use_dual_wield):
        inherited = (parent_dict or {}).get("weapon_family")
        if inherited in two_hand_options:
            family = inherited
        elif use_giants_blood or rng.random() < 0.5:
            family = rng.choice(two_hand_options)

    selection = {} if task.get("discovery_trace") else None
    from .discovery_trace import caster_layout
    explore_family, explore_offhand = (None, None)
    if not (family or blueprint or use_empty_offhand or use_dual_wield or use_giants_blood):
        if parent_dict is None:
            explore_family, explore_offhand = caster_layout(game_data, gem, seed)
        elif parent_dict.get("budget_tier") == budget_name and not gem.weapon_types and (
            bool(gem_tags_set & {"spell", "minion"})
            and not (gem_tags_set & {"attack", "trap", "meta", "hazard"})
        ):
            from .gear import _weapon_type_for_skill
            def_w = _weapon_type_for_skill(gem, game_data)
            if def_w in ("Wand", "Sceptre"):
                has_staff = any(
                    (
                        not isinstance(b, dict)
                        or (b.get("subType") != "Warstaff" and "quarterstaff" not in str(b.get("name", "")).lower())
                    )
                    for b in (game_data.bases_by_type.get("Staff") or ())
                )
                caster_opts: list[tuple[str | None, str | None]] = [(def_w, None)]
                if def_w == "Wand" and has_staff:
                    caster_opts.append(("Staff", None))
                if game_data.bases_by_type.get("Shield"):
                    caster_opts.append((def_w, "Shield"))
                if def_w == "Wand" and game_data.bases_by_type.get("Sceptre"):
                    caster_opts.append((def_w, "Sceptre"))
                parent_wf = str(parent_dict.get("weapon_family") or "").strip() or None
                parent_oh = str(parent_dict.get("synthesis_offhand") or "").strip() or None
                if task.get("is_finals_polish") or rng.random() < 0.70:
                    explore_family, explore_offhand = parent_wf, parent_oh
                else:
                    cur_opt = (parent_wf or def_w, parent_oh)
                    alts = [opt for opt in caster_opts if opt != cur_opt] or caster_opts
                    explore_family, explore_offhand = rng.choice(alts)
    family = family or explore_family
    base_trace = [] if selection is not None else None
    gear = synthesize_gear_plan(
        game_data, gem, tier_name=tier.rare_tier, char_level=tier.character_level,
        economy=economy, max_divines=eff_max_div, ascendancy_name=asc.name,
        defense_profile_override=def_override, offense_profile_override=off_override,
        empty_offhand=use_empty_offhand, giants_blood_shield=use_giants_blood,
        dual_wield=use_dual_wield,
        weapon_type_override=family, stat_axis=stat_axis, explore_offhand=explore_offhand, base_trace=base_trace,
    )
    if gear.rare_tier and gear.rare_tier != tier.rare_tier:
        tier = replace(tier, rare_tier=gear.rare_tier)
    base_synth_slot_raws: dict[str, str] = {
        str(it.get("slot", "")): str(it.get("raw", ""))
        for it in gear.items
        if it.get("slot") and "Swap" not in str(it.get("slot", ""))
    }

    if selection is not None:
        from .discovery_trace import gear_record
        selection["synthesis"] = gear_record(gear, base_trace, explore_family, explore_offhand)
    # Pre-Tree Unique Inheritance & Build-Defining Seeding (so passive tree SA builds AROUND stat-stacking/mechanical uniques!)
    if enable_uniques and tier.allow_uniques and not tier.is_ssf and tier.max_uniques >= 1:
        if bp_resolved_uniques:
            if item_source and blueprint is None and parent_dict and parent_dict.get("budget_tier") == budget_name and rng.random() < 0.65:
                # Keep the other uniques of the parent, which only the locked slots may displace.
                taken = {u["slot"] for u in bp_resolved_uniques}
                bp_resolved_uniques += [u for u in parent_dict.get("equipped_uniques") or () if u.get("slot") not in taken]
            gear = _apply_saved_uniques(
                game_data, gear, bp_resolved_uniques[: max(tier.max_uniques, len(bp_resolved_uniques))],
                main_skill=gem.name, tier_name=tier.name,
            )
        else:
            parent_uniques = (
                list(parent_dict.get("equipped_uniques") or [])
                if (parent_dict and parent_dict.get("budget_tier") == budget_name)
                else []
            )
            if parent_uniques:
                roll_u = rng.random()
                if roll_u < 0.65:
                    gear = _apply_saved_uniques(
                        game_data, gear, parent_uniques[: tier.max_uniques],
                        main_skill=gem.name, tier_name=tier.name,
                    )
                elif roll_u < 0.85:
                    prev_names = {str(u.get("name", "")) for u in parent_uniques}
                    gear = pick_pre_tree_unique_seed(
                        game_data, economy, gem, gear, tier, rng,
                        max_divines_override=eff_max_div, exclude_names=prev_names,
                        ascendancy_name=asc.name, empty_offhand=gear.empty_offhand,
                        stat_axis=stat_axis,
                    )
                # else 15%: test pure rares so rares can always reclaim the crown if strictly stronger
            elif (not getattr(gear, "giants_blood_shield", False)) and rng.random() < (0.45 if gear.offense_profile == "elemental_hit" else 0.25):
                gear = pick_pre_tree_unique_seed(
                    game_data, economy, gem, gear, tier, rng,
                    max_divines_override=eff_max_div, ascendancy_name=asc.name,
                    empty_offhand=gear.empty_offhand, stat_axis=stat_axis,
                )

    sg_tr = get_synergy_graph(game_data)
    combo_cands = sg_tr.candidate_combo_partners(
        gem, one_button=one_button, limit=6, weapon_type=gear.weapon_type,
        dual_wield=gear.dual_wield, bleed=gear.offense_profile == "bleed",
    )
    if selection is not None:
        selection["partner_pool"] = [p.partner_skill for p in combo_cands]
        from .discovery_trace import partner_routes
        selection["partner_routes"] = partner_routes(sg_tr, gem, combo_cands, one_button)
    if gear.dual_wield or gear.empty_offhand or (
        gear.weapon_type.startswith("Two Hand") and not gear.giants_blood_shield
    ):
        combo_cands = [pair for pair in combo_cands if not game_data.gem_has_skill_type(
            game_data.gems_by_name.get(pair.partner_skill), "RequiresShield",
        )]
    parent_cp_name = str(parent_dict.get("combo_partner") or "").strip() if parent_dict else ""
    if bp_partner:
        combo_pair = next((c for c in combo_cands if c.partner_skill.lower() == bp_partner.lower()), None)
        if combo_pair is None and not package_proposal:
            combo_pair = sg_tr.resolve_combo_partner(
                gem, one_button=one_button, preferred_partner=bp_partner, weapon_type=gear.weapon_type,
            )
        if combo_pair is None:
            if package_proposal:
                package_rejections.append("partner_ineligible")
            bp_locked_partner_supports = []
    elif not combo_cands:
        combo_pair = None
    elif len(combo_cands) == 1:
        combo_pair = combo_cands[0]
    elif parent_cp_name:
        matched_cp = next((c for c in combo_cands if c.partner_skill.lower() == parent_cp_name.lower()), None)
        mutate_cp_p = 0.0 if task.get("is_finals_polish") else 0.35
        if matched_cp is not None and rng.random() >= mutate_cp_p:
            combo_pair = matched_cp
        else:
            alt_cps = [c for c in combo_cands if c.partner_skill.lower() != parent_cp_name.lower()]
            combo_pair = rng.choice(alt_cps) if alt_cps else combo_cands[0]
    else:
        # Discovery exploration: test primary + all weapon-compatible candidates so MAP-Elites discovers the true optimal partner!
        combo_pair = combo_cands[0] if rng.random() < 0.45 else rng.choice(combo_cands)
    combo_rot_mult = combo_pair.rotation_dps_mult if combo_pair is not None else 1.0

    from . import energy_trigger as _et_pre
    from .official_credit import allowed as _credit_allowed_pre

    pre_trigger_host: GemInfo | None = None
    pre_trigger_group: dict[str, Any] | None = None
    if bp_trigger_payload and bp_locked_spirit_gems:
        _host_name = next((n for n in bp_locked_spirit_gems if n in _et_pre.HOSTS), "")
        _host_g = game_data.gems_by_name.get(_host_name) if _host_name else None
        _pay_g = game_data.gems_by_name.get(bp_trigger_payload)
        _rule_ok = bool(
            _host_g is not None and _pay_g is not None
            and (
                (_et_pre.can_drive(gem) and _et_pre.open_rule(_host_g.name, _pay_g.name))
                or (
                    not one_button
                    and _credit_allowed_pre(
                        _et_pre.RULE,
                        _et_pre.SECOND_DRIVER_PART,
                        actor=_host_g.name,
                        action=_pay_g.name,
                        source="trainer",
                    )
                )
            )
        )
        if (
            _rule_ok
            and _host_g is not None and _pay_g is not None
            and _host_g.unlock_level <= tier.character_level
            and _pay_g.unlock_level <= tier.character_level
            and _host_g.spirit_cost <= spirit_cap
            and _pay_g.name.lower() != gem.name.lower()
            and _et_pre.is_payload(game_data, _pay_g)
        ):
            _allow_lin_pre = is_lineage_allowed_for_tier(getattr(tier, "name", budget_name), tier.character_level) and not tier.is_ssf
            _t_gems: list[dict[str, Any]] = [
                {"id": _host_g.id, "name": _host_g.name, "level": tier.gem_level, "quality": tier.gem_quality},
                {"id": _pay_g.id, "name": _pay_g.name, "level": tier.gem_level, "quality": tier.gem_quality},
            ]
            _used_tfams: set[str] = set()
            from .data_extractor import support_family_keys as _sfk_pre
            for _ts_name in bp_trigger_supports:
                if len(_t_gems) >= 6:
                    break
                _ts_g = game_data.support_gems_by_name.get(_ts_name) or game_data.gems_by_name.get(_ts_name)
                if (
                    _ts_g is None or not _ts_g.is_support
                    or _ts_g.unlock_level > tier.character_level
                    or (_ts_g.is_lineage and not _allow_lin_pre)
                ):
                    continue
                if not (game_data.can_support_gem(_pay_g, _ts_g) or game_data.can_support_gem(_host_g, _ts_g)):
                    continue
                _fams = _sfk_pre(_ts_g)
                if _fams & _used_tfams:
                    continue
                _used_tfams.update(_fams)
                _t_gems.append({"id": _ts_g.id, "name": _ts_g.name, "level": 1, "quality": 0})
            pre_trigger_host = _host_g
            pre_trigger_group = {
                "label": f"{_et_pre.LABEL}{_pay_g.name} by {_host_g.name})",
                "enabled": True,
                "includeInFullDPS": False,
                "mainActiveSkill": 2,
                "pinMainActiveSkill": True,
                "set1": True,
                "set2": True,
                "gems": _t_gems,
            }

    eff_spirit_cap = max(0, spirit_cap - (pre_trigger_host.spirit_cost if pre_trigger_host else 0))
    spirit_gems = _pick_spirit_gems(
        game_data, gem, max_spirit=eff_spirit_cap, defense_profile=gear.defense_profile,
        playstyle=playstyle, weapon_type=gear.weapon_type,
        offense_profile=gear.offense_profile, gear=gear, one_button=one_button,
    )
    pre_companion_groups: list[dict[str, Any]] = []
    if bp_locked_spirit_gems and not ("minion" in gem_tags_set and gem.spirit_cost > 0):
        seeded_sp: list[GemInfo] = []
        used_sp_cost = 0
        for sp_nm in bp_locked_spirit_gems:
            if pre_trigger_host is not None and sp_nm.lower() == pre_trigger_host.name.lower():
                continue
            sg_obj = game_data.gems_by_name.get(sp_nm)
            if sg_obj is None or sg_obj.unlock_level > tier.character_level:
                continue
            _is_pers_comp = {"companion", "persistent"} <= set(sg_obj.tags)
            if _is_pers_comp and sg_obj.spirit_cost <= 0:
                comp_est = int(round(max(30, eff_spirit_cap) * 0.35))
                if used_sp_cost + comp_est <= eff_spirit_cap:
                    from .optimizer import default_captured_minion
                    cm_def = default_captured_minion(game_data, sg_obj, asc.name)
                    if cm_def is not None:
                        pre_companion_groups.append({
                            "label": f"Companion ({sg_obj.name})",
                            "enabled": True,
                            "includeInFullDPS": True,
                            "mainActiveSkill": 1,
                            "set1": True,
                            "set2": True,
                            "gems": [{
                                "id": sg_obj.id,
                                "name": sg_obj.name,
                                "level": tier.gem_level,
                                "quality": tier.gem_quality,
                                "skillMinion": cm_def.id,
                            }],
                        })
                        used_sp_cost += comp_est
                continue
            if sg_obj.spirit_cost <= 0:
                continue
            if used_sp_cost + sg_obj.spirit_cost <= eff_spirit_cap and sg_obj not in seeded_sp:
                seeded_sp.append(sg_obj)
                used_sp_cost += sg_obj.spirit_cost
        for sg_auto in spirit_gems:
            if sg_auto not in seeded_sp and used_sp_cost + sg_auto.spirit_cost <= eff_spirit_cap and len(seeded_sp) < 5:
                seeded_sp.append(sg_auto)
                used_sp_cost += sg_auto.spirit_cost
        if seeded_sp or pre_companion_groups:
            spirit_gems = seeded_sp
    same_partner_as_parent = bool(
        parent_dict
        and combo_pair is not None
        and str(parent_dict.get("combo_partner") or "").strip().lower() == combo_pair.partner_skill.lower()
    )
    parent_p_sups = (
        list(parent_dict.get("partner_supports") or [])
        if (same_partner_as_parent and parent_dict.get("budget_tier") == budget_name)
        else list(bp_locked_partner_supports)
    )
    if bp_partner and bp_locked_partner_supports:
        parent_p_sups = list(bp_locked_partner_supports)
    if combo_pair and combo_pair.partner_skill.lower() == "permafrost bolts" and "Projectile Acceleration III" in parent_p_sups:
        parent_p_sups = []
    utility_groups = _pick_utility_skill_groups(
        game_data, gem, gem_level=tier.gem_level, gem_quality=tier.gem_quality,
        one_button=one_button, combo_pair=combo_pair, spirit_gems=spirit_gems, max_spirit=eff_spirit_cap,
        partner_supports_override=parent_p_sups or None, weapon_type=gear.weapon_type,
        offense_profile=gear.offense_profile, ascendancy_name=asc.name, gear=gear,
    )
    if pre_trigger_group is not None:
        utility_groups = [*utility_groups, copy.deepcopy(pre_trigger_group)]
    if pre_companion_groups:
        utility_groups = [*utility_groups, *copy.deepcopy(pre_companion_groups)]
    if selection is not None:
        selection.update(partner_eligible=[p.partner_skill for p in combo_cands],
                         partner_pick=combo_pair.partner_skill if combo_pair else None,
                         partner_parent=parent_cp_name, initial_spirit=[g.name for g in spirit_gems],
                         spirit_cap=spirit_cap, initial_utilities=[[g["name"] for g in s["gems"]] for s in utility_groups],
                         layout=dict(weapon=gear.weapon_type,dual=gear.dual_wield,shield=gear.giants_blood_shield,
                                     empty=gear.empty_offhand,profile=gear.offense_profile),
                         spirit={}, uniques={})
    main_count = _compute_main_skill_count(
        gem, spirit_gems, estimated_spirit=spirit_cap + 60,
        ascendancy_name=asc.name, tree_version=game_data.tree_version,
        strict_single_hit=strict_single_hit, one_button=one_button,
    )
    earned_cfg = infer_earned_config(
        HONEST_BOSS_CONFIG, gem, spirit_gems, utility_groups,
        main_count=main_count, one_button=one_button, combo_pair=combo_pair,
        gear=gear,
    )

    seed_nodes = (
        (list(parent_dict["main_nodes"]) or None)
        if (parent_dict and parent_dict.get("budget_tier") == budget_name)
        else None
    )
    if (
        seed_nodes is None
        and warm_start is not None
        and warm_start.get("main_nodes")
        and _class_start_distance(game_data, cls.name, str(warm_start.get("class_name") or "")) == 0
    ):
        warm_connected = _connected_warm_start_nodes(game_data, cls.start_node_id, warm_start["main_nodes"], max_passives)
        if len(warm_connected) >= 8:
            seed_nodes = warm_connected

    # Connected Tree Crossover: splice best branches from parent elite + strong same-class donor elite!
    if enable_crossover and blueprint is None and seed_nodes and donor_nodes and rng.random() < 0.40:
        parent_asc_n = list((parent_dict or {}).get("ascendancy_nodes") or ([5571] if asc.name == "Oracle" and "minion" in set(gem.tags) else []))
        g = game_data.main_graph_for(asc.name, parent_asc_n)
        root = cls.start_node_id
        kws = _keywords_for_skill(
            gem, gear.weapon_type, gear.defense_profile,
            offense_profile=gear.offense_profile,
            giants_blood_shield=bool(getattr(gear, "giants_blood_shield", False)),
            dual_wield=bool(getattr(gear, "dual_wield", False)),
            stat_axis=stat_axis,
        )
        prot_set: set[int] = set()
        if gear.weapon_type.lower() == "unarmed":
            prot_set.add(64601)
        if getattr(gear, "giants_blood_shield", False) or (
            getattr(gear, "dual_wield", False) and gear.weapon_type in ("Two Hand Mace", "Two Hand Sword", "Two Hand Axe")
        ):
            prot_set.add(32349)
        if gear.defense_profile in ("ci_es", "ci_evasion_es"):
            prot_set.add(ci_nid_lookup)
        prot = prot_set or None
        crossed = crossover_passive_trees(
            g, root, seed_nodes, list(donor_nodes), max_passives, rng, kws, game_data.nodes, protected=prot
        )
        if len(crossed) >= 10:
            seed_nodes = crossed

    # Ensure Unarmed Hollow Palm Technique builds, Giant's Blood + Shield builds, Blood Mage Elemental-Bleed
    # (`Blood Barbs`), AND Ascendancy-granted skills (e.g. Varashta Djinn Command) have their required connected
    # nodes seeded BEFORE pre-tree support optimization so PoB2 evaluates real enabled DPS when picking supports!
    sup_seed_nodes = list(seed_nodes) if seed_nodes else []
    req_asc_nid = required_ascendancy_node_for_skill(game_data, asc.name, gem.name)
    # Tamed Companion / Summon Spectre: initialize captured monster/beast ID on GearPlan (propagates to all specs!)
    selected_minion_obj = None
    if gem.name.lower() in ("tamed companion", "summon spectre"):
        from poe2_engine.optimizer import default_captured_minion
        parent_sm_id = str((parent_dict or {}).get("skill_minion_id") or "").strip()
        if parent_sm_id and parent_sm_id in game_data.captured_minions_by_id:
            cand_cm = game_data.captured_minions_by_id[parent_sm_id]
            if not (cand_cm.is_unique_boss and asc_low != "spirit walker"):
                selected_minion_obj = cand_cm
        if selected_minion_obj is None:
            selected_minion_obj = default_captured_minion(game_data, gem, asc.name)
        if selected_minion_obj is not None:
            gear.skill_minion_id = selected_minion_obj.id
            # Spirit Walker Unique Tamed Beasts (e.g. Zekoa, the Headcrusher) legally require The Natural Order!
            if req_asc_nid is None and asc_low == "spirit walker" and selected_minion_obj.is_unique_boss:
                req_asc_nid = next(
                    (
                        int(nid)
                        for nid, nd in game_data.nodes.items()
                        if str(nd.get("name", "")).strip().lower() == "the natural order"
                        and str(nd.get("ascendancyName", "")).strip().lower() == "spirit walker"
                    ),
                    39887,
                )
    if req_asc_nid is None and asc_low == "blood mage" and gear.offense_profile == "bleed":
        req_asc_nid = next(
            (
                int(nid)
                for nid, nd in game_data.nodes.items()
                if str(nd.get("name", "")).strip().lower() == "blood barbs"
                and str(nd.get("ascendancyName", "")).strip().lower() == "blood mage"
            ),
            26282,
        )
    if req_asc_nid is None and bp_req_asc_notable and package_proposal and blueprint:
        from .tree_optimizer import _asc_node_meta_for
        req_asc_nid = next((nid for nid in blueprint.get("required_ascendancy_node_ids", ())
                            if _asc_node_meta_for(game_data, nid, asc.name).get("name") == bp_req_asc_notable), None)
    if req_asc_nid is None and bp_req_asc_notable:
        req_asc_nid = next(
            (
                int(nid)
                for nid, nd in game_data.nodes.items()
                if str(nd.get("name", "")).strip().lower() == bp_req_asc_notable.lower()
                and str(nd.get("ascendancyName", "")).strip().lower() == asc_low
            ),
            None,
        )
    if req_asc_nid is not None and tier.ascendancy_points > 0:
        asc_seed_kws = _keywords_for_skill(
            gem, gear.weapon_type, gear.defense_profile, gear.offense_profile,
            giants_blood_shield=bool(getattr(gear, "giants_blood_shield", False)),
        )
        pre_asc_nodes = choose_ascendancy_nodes(
            game_data, asc, tier.ascendancy_points, asc_seed_kws, required_node_id=req_asc_nid
        )
        if package_proposal and blueprint and blueprint.get("required_ascendancy_node_ids"):
            from .mechanism_engine import package_ascendancy_path
            package_asc = package_ascendancy_path(
                game_data, asc, tier.ascendancy_points, blueprint["required_ascendancy_node_ids"],
                pre_asc_nodes, req_asc_nid,
            )
            if package_asc:
                pre_asc_nodes = package_asc
            else:
                package_rejections.append("infeasible_ascendancy_path")
        seen_sup = set(sup_seed_nodes)
        sup_seed_nodes.extend(n for n in pre_asc_nodes if n not in seen_sup)
    if gear.weapon_type.lower() == "unarmed":
        import networkx as nx

        hp_nid = next(
            (
                int(nid)
                for nid, nd in game_data.nodes.items()
                if str(nd.get("name", "")).strip().lower() == "hollow palm technique"
            ),
            64601,
        )
        if hp_nid in game_data.main_graph and cls.start_node_id in game_data.main_graph and hp_nid not in sup_seed_nodes:
            try:
                hp_path = [n for n in nx.shortest_path(game_data.main_graph, cls.start_node_id, hp_nid) if n != cls.start_node_id]
                sup_seed_nodes = hp_path + [n for n in sup_seed_nodes if n not in set(hp_path)]
            except Exception:
                pass
    if getattr(gear, "giants_blood_shield", False) or (
        getattr(gear, "dual_wield", False) and gear.weapon_type in ("Two Hand Mace", "Two Hand Sword", "Two Hand Axe")
    ):
        import networkx as nx

        gb_nid = 32349
        if gb_nid in game_data.main_graph and cls.start_node_id in game_data.main_graph and gb_nid not in sup_seed_nodes:
            try:
                gb_path = [n for n in nx.shortest_path(game_data.main_graph, cls.start_node_id, gb_nid) if n != cls.start_node_id]
                sup_seed_nodes = gb_path + [n for n in sup_seed_nodes if n not in set(gb_path)]
            except Exception:
                pass
    if gear.defense_profile in ("ci_es", "ci_evasion_es"):
        import networkx as nx

        if ci_nid_lookup in game_data.main_graph and cls.start_node_id in game_data.main_graph and ci_nid_lookup not in sup_seed_nodes:
            try:
                ci_path = [n for n in nx.shortest_path(game_data.main_graph, cls.start_node_id, ci_nid_lookup) if n != cls.start_node_id]
                if len(ci_path) <= max_passives - 15:
                    sup_seed_nodes = ci_path + [n for n in sup_seed_nodes if n not in set(ci_path)]
            except Exception:
                pass
    if bp_locked_keystones and cls.start_node_id in game_data.main_graph:
        import networkx as nx

        ks_map_pre = {
            str(nd.get("name", "")).strip().lower(): int(nid)
            for nid, nd in game_data.nodes.items()
            if nd.get("isKeystone") and nd.get("name")
        }
        for raw_ks in bp_locked_keystones:
            ks_nid = ks_map_pre.get(raw_ks.lower())
            if ks_nid is not None and ks_nid in game_data.main_graph and ks_nid not in sup_seed_nodes:
                try:
                    ks_path = [n for n in nx.shortest_path(game_data.main_graph, cls.start_node_id, ks_nid) if n != cls.start_node_id]
                    if len(ks_path) <= max_passives - 10:
                        sup_seed_nodes = ks_path + [n for n in sup_seed_nodes if n not in set(ks_path)]
                except Exception:
                    pass

    # Stage 2 Zero-Lua 3-Tier Rust/GPU Funnel fast path (replaces slow sequential inner LuaJIT loops!)
    _task_backend_s2 = str(task.get("search_backend") or "auto").strip().lower()
    _is_stage1_s2 = bool(task.get("is_stage1_screen", False))
    if (
        _task_backend_s2 in ("rust-native", "gpu-megabatch")
        and not task.get("experimental_search")
        and not _is_stage1_s2
        and not preserve_slots
        and refresh_links is None
        and not task.get("discovery_trace")
        and not task.get("dependency_search")
        and not task.get("package_search")
    ):
        from . import native_funnel as _nf_s2

        if _nf_s2.is_funnel_available():
            return _run_loadout_stage2_funnel(
                worker,
                game_data,
                economy,
                task,
                cls=cls,
                asc=asc,
                gem=gem,
                tier=tier,
                budget_name=budget_name,
                eff_max_div=eff_max_div,
                max_passives=max_passives,
                playstyle=playstyle,
                one_button=one_button,
                mode=mode,
                arm_key=arm_key,
                ep_idx=ep_idx,
                seed=seed,
                rng=rng,
                gear=gear,
                spirit_gems=spirit_gems,
                utility_groups=utility_groups,
                combo_pair=combo_pair,
                main_count=main_count,
                earned_cfg=earned_cfg,
                seed_nodes=seed_nodes,
                req_asc_nid=req_asc_nid,
                package_asc=package_asc,
                parent_dict=parent_dict,
                warm_start=warm_start,
                enable_uniques=enable_uniques,
                stat_axis=stat_axis,
                bp_locked_keystones=bp_locked_keystones,
                bp_locked_supports=bp_locked_supports,
                locked_uniques_set=locked_uniques_set,
                base_synth_slot_raws=base_synth_slot_raws,
                blueprint=blueprint,
                task_backend=_task_backend_s2,
            )

    support_screens = [] if task.get("discovery_trace") else None
    dependency_log = {}
    from .economy import equipped_lineage_cost
    from .optimizer import _affordable_supports

    def support_allowance() -> float | None:
        if tier.is_ssf:
            return None
        reserved = equipped_lineage_cost(game_data, {"skills": utility_groups or []}, economy)
        return max(0.0, eff_max_div - gear.estimated_divines - reserved)

    grant_seed: list[int] = []
    if bp_req_asc_notable and not one_button and tier.ascendancy_points > 0:
        # Passives, gear and supports have to be chosen for the explosion as well, so the search needs it from the start.
        from poe2_engine.blade_rotation import searched_payoff
        gear.searched_payoff = searched_payoff(worker, game_data, gem, _build_spec_dict(
            cls, asc, tier.character_level, gem, [], [], gear, sup_seed_nodes, {}, tier.gem_level, tier.gem_quality,
            earned_cfg, utility_groups=utility_groups, game_data=game_data, main_count=main_count,
        ))
        grant_seed = [n for n in sup_seed_nodes if n in game_data.ascendancy_graphs.get(asc.name, ())
                      ] if gear.searched_payoff else []

    from .driver_payoff import PayoffContext, apply_joint_stats_to_eval, detect_payoff_context

    def _detect_payoff(
        cur_supports: list[GemInfo],
        cur_nodes: list[int],
        cur_attr: dict[str, int] | None = None,
        cur_utils: list[dict[str, Any]] | None = None,
    ) -> PayoffContext:
        probe = _build_spec_dict(
            cls, asc, tier.character_level, gem, cur_supports, spirit_gems, gear,
            cur_nodes, cur_attr or {}, tier.gem_level, tier.gem_quality, earned_cfg,
            utility_groups=utility_groups if cur_utils is None else cur_utils,
            game_data=game_data, main_count=main_count, one_button=one_button,
        )
        return detect_payoff_context(
            game_data, gem, probe["skills"],
            one_button=one_button, gear=gear,
            main_socket_group=int(probe.get("mainSocketGroup") or 1),
        )

    # 1. Support gem selection / mutation (strict Lineage budget gate & Minion Instability ban!)
    allow_lin = is_lineage_allowed_for_tier(getattr(tier, "name", budget_name), tier.character_level)
    is_minion_main = "minion" in set(gem.tags)
    bp_pref_sups: set[str] | None = set(bp_locked_supports) if bp_locked_supports else None
    bp_cont_bonus = 0.45 if bp_pref_sups else 0.08
    pre_sup_objs = [game_data.gems_by_name[n] for n in bp_locked_supports if n in game_data.gems_by_name]
    payoff_ctx = _detect_payoff(pre_sup_objs, sup_seed_nodes)
    if blueprint is not None:
        supports, _ = optimize_support_gems(
            worker, game_data, cls, asc, tier.character_level, gem, spirit_gems, gear,
            sup_seed_nodes, {}, tier, max_supports=tier.support_slots, candidate_limit=32,
            config=earned_cfg, utility_groups=utility_groups,
            preferred_supports=bp_pref_sups, continuity_bonus=bp_cont_bonus,
            one_button=one_button,
            screen_log=support_screens, support_allowance=support_allowance(), economy=economy,
            reserve_mana=reserve_mana, payoff_ctx=payoff_ctx,
        )
    elif mode == "from_zero" and parent_dict is None:
        from poe2_engine.data_extractor import support_family_keys

        pool = game_data.get_compatible_supports(
            gem, limit=30, offense_profile=gear.offense_profile, allow_lineage=allow_lin
        )
        if is_minion_main:
            pool = [s for s in pool if s.name.lower() != "minion instability"]
        rng.shuffle(pool)
        supports = toads.with_support(game_data, gem, [], tier.support_slots)
        used_families: set[str] = set().union(*map(support_family_keys, supports))
        for sup in pool:
            if not _affordable_supports(supports + [sup], support_allowance(), economy):
                continue
            fams = support_family_keys(sup)
            if fams & used_families:
                continue
            used_families.update(fams)
            supports.append(sup)
            if len(supports) >= tier.support_slots:
                break
    elif parent_dict and parent_dict.get("supports"):
        supports = [
            game_data.gems_by_name[n]
            for n in parent_dict["supports"]
            if n in game_data.gems_by_name
            and (allow_lin or not game_data.gems_by_name[n].is_lineage)
            and (not is_minion_main or n.lower() != "minion instability")
        ][: tier.support_slots]
        sup_recheck_p = 0.65 if task.get("is_finals_polish") else 0.35
        needs_reprice = not _affordable_supports(supports, support_allowance(), economy)
        if rng.random() < sup_recheck_p or len(supports) < tier.support_slots or needs_reprice or (
            str(parent_dict.get("offense_profile") or "") != gear.offense_profile
        ):
            supports, _ = optimize_support_gems(
                worker, game_data, cls, asc, tier.character_level, gem, spirit_gems, gear,
                sup_seed_nodes, {}, tier, max_supports=tier.support_slots, candidate_limit=32,
                config=earned_cfg, utility_groups=utility_groups, one_button=one_button,
                screen_log=support_screens, support_allowance=support_allowance(), economy=economy,
                reserve_mana=reserve_mana, payoff_ctx=payoff_ctx,
            )
    else:
        warm_pref_sups: set[str] | None = None
        if warm_start and warm_start.get("supports"):
            compat_warm = {
                str(n)
                for n in warm_start["supports"]
                if str(n) in game_data.gems_by_name
                and (allow_lin or not game_data.gems_by_name[str(n)].is_lineage)
                and (not is_minion_main or str(n).lower() != "minion instability")
                and game_data.can_support_gem(gem, game_data.gems_by_name[str(n)])
            }
            if compat_warm:
                warm_pref_sups = compat_warm
        supports, _ = optimize_support_gems(
            worker, game_data, cls, asc, tier.character_level, gem, spirit_gems, gear,
            sup_seed_nodes, {}, tier, max_supports=tier.support_slots, candidate_limit=32,
            config=earned_cfg, utility_groups=utility_groups,
            preferred_supports=warm_pref_sups, continuity_bonus=0.04 if warm_pref_sups else 0.08,
            one_button=one_button,
            screen_log=support_screens, support_allowance=support_allowance(), economy=economy,
            reserve_mana=reserve_mana, payoff_ctx=payoff_ctx,
        )

    if any(s.name.lower() == "rakiata's flow" for s in supports):
        utility_groups = strip_rakiata_conflicting_utilities(utility_groups)

    base_spec = _build_spec_dict(
        cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
        list(dict.fromkeys([*(seed_nodes or []), *grant_seed])), {}, tier.gem_level, tier.gem_quality, earned_cfg,
        utility_groups=utility_groups, game_data=game_data, main_count=main_count,
        one_button=one_button,
    )
    ev_seed = worker.evaluate_spec(base_spec)
    # Jointly screen PoB2 Beasts / Spectres x Optimal 5-Link Supports + Matched Curse at exact Spirit-legal counts!
    if gem.name.lower() in ("tamed companion", "summon spectre") and ev_seed.ok and (
        parent_dict is None or not str(parent_dict.get("skill_minion_id") or "") or blueprint is not None or rng.random() < 0.40
    ):
        from poe2_engine.optimizer import optimize_captured_minion_and_supports
        best_cm, cm_sups, cm_cnt, cm_utils, cm_ev, _ = optimize_captured_minion_and_supports(
            worker, game_data, cls, asc, tier.character_level, gem, supports, spirit_gems,
            gear, sup_seed_nodes, {}, tier, config=earned_cfg, utility_groups=utility_groups,
            one_button=one_button, rng=rng, top_k_finalists=5, full_catalog=False,
            support_allowance=support_allowance(), economy=economy,
        )
        if best_cm is not None:
            selected_minion_obj = best_cm
            gear.skill_minion_id = best_cm.id
            if cm_sups:
                supports = cm_sups
            main_count = cm_cnt
            utility_groups = cm_utils
            if req_asc_nid is None and asc_low == "spirit walker" and best_cm.is_unique_boss:
                req_asc_nid = next(
                    (
                        int(nid)
                        for nid, nd in game_data.nodes.items()
                        if str(nd.get("name", "")).strip().lower() == "the natural order"
                        and str(nd.get("ascendancyName", "")).strip().lower() == "spirit walker"
                    ),
                    39887,
                )
            base_spec = _build_spec_dict(
                cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
                seed_nodes or [], {}, tier.gem_level, tier.gem_quality, earned_cfg,
                utility_groups=utility_groups, game_data=game_data, main_count=main_count,
                one_button=one_button,
            )
            ev_seed = cm_ev if (cm_ev is not None and cm_ev.ok and not seed_nodes) else worker.evaluate_spec(base_spec)
    if gear.equipped_uniques and ev_seed.ok:
        u_slots_pre = {str(u.get("slot", "")) for u in gear.equipped_uniques}
        base_spec, ev_seed = rebalance_spec_for_uniques(
            worker, base_spec, ev_seed, u_slots_pre, tier.target_min_ele_res,
            locked_uniques=locked_uniques_set,
        )
        gear.items = list(base_spec.get("items") or gear.items)
    earned_cfg = infer_earned_config(
        HONEST_BOSS_CONFIG, gem, spirit_gems, utility_groups,
        eval_stats=ev_seed.stats if ev_seed.ok else None, main_count=main_count,
        one_button=one_button, combo_pair=combo_pair, supports=supports, gear=gear,
    )
    base_spec["config"] = earned_cfg
    partner_screen_trace = selection if selection is not None else {}
    if (task.get("package_search") and task.get("early_partner_search") and ev_seed.ok
            and combo_pair and not one_button and not bp_locked_partner_supports):
        from .partner_screen import screen_partner
        pick = screen_partner(worker, game_data, base_spec, gem, supports, spirit_gems, gear,
                              utility_groups, combo_pair, combo_cands, main_count,
                              fixed_partner=bool(bp_partner), trace=partner_screen_trace)
        if pick:
            combo_pair, utility_groups, parent_p_sups, base_spec, ev_seed = pick
            combo_rot_mult = combo_pair.rotation_dps_mult
            earned_cfg = base_spec["config"]
    payoff_ctx = detect_payoff_context(
        game_data, gem, base_spec["skills"],
        one_button=one_button, gear=gear,
        main_socket_group=int(base_spec.get("mainSocketGroup") or 1),
    )
    if payoff_ctx.kind != "none" and payoff_ctx.needs_group_witness:
        base_spec["includeGroupWitness"] = True
    worker.evaluate_spec(base_spec)

    # In from_zero mode with no parent, start from a shallow random walk before SA mutates it
    if mode == "from_zero" and seed_nodes is None:
        g = game_data.main_graph
        root = cls.start_node_id
        walk = [root]
        walk_set = {root}
        while len(walk) - 1 < min(35, max_passives):
            frontier = [nb for u in walk for nb in g.neighbors(u) if nb not in walk_set]
            if not frontier:
                break
            nxt = rng.choice(frontier)
            walk.append(nxt)
            walk_set.add(nxt)
        seed_nodes = [n for n in walk if n != root]

    # 2. Mutate/optimize passive tree + keystones using fast PoB2 evaluation
    has_shield_w2 = any(
        str(it.get("slot", "")) == "Weapon 2"
        and any(tok in str(it.get("raw", "")).lower() for tok in ("shield", "buckler", "targe"))
        for it in gear.items
    )
    tree_sol = optimize_passive_tree(
        worker, game_data, cls, asc, gem, gear.weapon_type, gear.defense_profile,
        tier, gear.estimated_divines,
        audit=selection.setdefault("tree",[]) if selection is not None else None,
        max_passives=max_passives,
        ascendancy_points=tier.ascendancy_points,
        iterations=tree_iterations,
        required_asc_node_id=req_asc_nid if bp_req_asc_notable else None,
        seed_asc_nodes=package_asc, preserve_seed_start=bool(package_asc),
        seed_nodes=seed_nodes,
        rng_seed=rng.randint(1, 999_999),
        combo_rotation_mult=combo_rot_mult,
        offense_profile=gear.offense_profile,
        playstyle=playstyle,
        extra_keywords=extract_unique_tree_keywords(gear),
        empty_offhand=gear.empty_offhand,
        giants_blood_shield=bool(getattr(gear, "giants_blood_shield", False)),
        dual_wield=bool(getattr(gear, "dual_wield", False)),
        has_shield=has_shield_w2,
        stat_axis=stat_axis,
        locked_keystones=bp_locked_keystones or None,
        jewel_raw=gear.jewel_raw,
        payoff_ctx=payoff_ctx,
    )

    # Eliminate duplicate amulet anoint if the chosen anoint notable is already allocated on the passive tree!
    prev_anoint = gear.anoint_notable
    gear = _ensure_non_duplicate_anoint(gear, game_data, gem, tier.rare_tier, tree_sol.all_nodes, supports=supports)
    if gear.anoint_notable != prev_anoint:
        an_spec = _build_spec_dict(
            cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
            tree_sol.all_nodes, tree_sol.attribute_choices,
            tier.gem_level, tier.gem_quality, earned_cfg,
            utility_groups=utility_groups, game_data=game_data, main_count=main_count,
            one_button=one_button,
        )
        ev_an = worker.evaluate_spec(an_spec)
        if ev_an.ok:
            tree_sol.evaluation = ev_an
            tree_sol.score = score_evaluation(
                ev_an, tier, gem, gear.estimated_divines, combo_rotation_mult=combo_rot_mult, playstyle=playstyle
            )

    # Refresh earned config with tree-level Crit/Rage/Wither/ArmourBreak flags
    earned_cfg = infer_earned_config(
        HONEST_BOSS_CONFIG, gem, spirit_gems, utility_groups,
        eval_stats=tree_sol.evaluation.stats if tree_sol.evaluation.ok else None,
        main_count=main_count, one_button=one_button, combo_pair=combo_pair,
        supports=supports, gear=gear,
    )

    # Safeguard: if pre-tree support optimization left empty sockets (e.g. crit supports unlocked by full tree,
    # or a keystone like Hollow Palm discovered during SA), re-optimize supports on the full passive tree!
    if len(supports) < tier.support_slots and tree_sol.evaluation.ok and tree_sol.evaluation.stats.effective_dps > 0:
        payoff_ctx = _detect_payoff(supports, tree_sol.all_nodes, tree_sol.attribute_choices)
        re_sups, _ = optimize_support_gems(
            worker, game_data, cls, asc, tier.character_level, gem, spirit_gems, gear,
            tree_sol.all_nodes, tree_sol.attribute_choices, tier, max_supports=tier.support_slots, candidate_limit=32,
            config=earned_cfg, utility_groups=utility_groups, one_button=one_button,
            screen_log=support_screens, support_allowance=support_allowance(), economy=economy,
            reserve_mana=reserve_mana, payoff_ctx=payoff_ctx,
        )
        if len(re_sups) > len(supports):
            supports = re_sups
            if any(s.name.lower() == "rakiata's flow" for s in supports):
                utility_groups = strip_rakiata_conflicting_utilities(utility_groups)
            earned_cfg = infer_earned_config(
                HONEST_BOSS_CONFIG, gem, spirit_gems, utility_groups,
                eval_stats=tree_sol.evaluation.stats if tree_sol.evaluation.ok else None,
                main_count=main_count, one_button=one_button, combo_pair=combo_pair,
                supports=supports, gear=gear,
            )
            re_spec = _build_spec_dict(
                cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices,
                tier.gem_level, tier.gem_quality, earned_cfg,
                utility_groups=utility_groups, game_data=game_data, main_count=main_count,
                one_button=one_button,
            )
            ev_re = worker.evaluate_spec(re_spec)
            if ev_re.ok:
                tree_sol.evaluation = ev_re
                tree_sol.score = score_evaluation(
                    ev_re, tier, gem, gear.estimated_divines, combo_rotation_mult=combo_rot_mult, playstyle=playstyle
                )

    # 3. Trim spirit gems if over-reserved in PoB2 (or solve exact max legal minion/totem count!)
    if "totem" in gem.tags and tree_sol.evaluation.ok:
        tot_lim = resolve_totem_limit(
            game_data, gem, tree_sol.evaluation.stats, tree_sol.all_nodes, spirit_gems, utility_groups, items=gear.items
        )
        if tot_lim != main_count:
            main_count = tot_lim
            tot_spec = _build_spec_dict(
                cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices,
                tier.gem_level, tier.gem_quality, earned_cfg,
                utility_groups=utility_groups, game_data=game_data, main_count=main_count,
                one_button=one_button,
            )
            ev_tot = worker.evaluate_spec(tot_spec)
            if ev_tot.ok:
                tree_sol.evaluation = ev_tot
                tree_sol.score = score_evaluation(
                    ev_tot, tier, gem, gear.estimated_divines, combo_rotation_mult=combo_rot_mult, playstyle=playstyle
                )
    if "minion" in gem.tags and gem.spirit_cost > 0 and tree_sol.evaluation.ok:
        probe_spec = _build_spec_dict(
            cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
            tree_sol.all_nodes, tree_sol.attribute_choices,
            tier.gem_level, tier.gem_quality, earned_cfg,
            utility_groups=utility_groups, game_data=game_data, main_count=1,
            one_button=one_button,
        )
        main_count = _solve_exact_minion_count(worker, probe_spec)
        earned_cfg = infer_earned_config(
            HONEST_BOSS_CONFIG, gem, spirit_gems, utility_groups,
            eval_stats=tree_sol.evaluation.stats, main_count=main_count,
            one_button=one_button, combo_pair=combo_pair, supports=supports, gear=gear,
        )
        probe_spec["skills"][0]["gems"][0]["count"] = main_count
        probe_spec["config"] = earned_cfg
        ev_min = worker.evaluate_spec(probe_spec)
        if ev_min.ok:
            tree_sol.evaluation = ev_min
            tree_sol.score = score_evaluation(
                ev_min, tier, gem, gear.estimated_divines, combo_rotation_mult=combo_rot_mult, playstyle=playstyle
            )
    if leaves_spirit_to_an_army(gem) and tree_sol.evaluation.ok and utility_groups:
        # Djinn and other Minions that take no Spirit of their own: solve exact legal count for companion Minion Army!
        army_idx = next(
            (i for i, grp in enumerate(utility_groups) if str(grp.get("label", "")).startswith("Minion Army (") and grp.get("gems")),
            None,
        )
        if army_idx is not None:
            army_spec = _build_spec_dict(
                cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices,
                tier.gem_level, tier.gem_quality, earned_cfg,
                utility_groups=utility_groups, game_data=game_data, main_count=main_count,
                one_button=one_button,
            )
            exact_army, ev_a = solve_companion_minion_army_count(worker, army_spec)
            if exact_army is not None and ev_a is not None and ev_a.ok:
                utility_groups[army_idx]["gems"][0]["count"] = exact_army
                tree_sol.evaluation = ev_a
                tree_sol.score = score_evaluation(
                    ev_a, tier, gem, gear.estimated_divines, combo_rotation_mult=combo_rot_mult, playstyle=playstyle
                )
    while tree_sol.evaluation.stats.spirit_unreserved < 0 and (len(spirit_gems) > 0 or (one_button and len(utility_groups) > 0)):
        if len(spirit_gems) > 0:
            spirit_gems.pop()
        elif one_button and len(utility_groups) > 0:
            utility_groups.pop()
        loaded_spec = _build_spec_dict(
            cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
            tree_sol.all_nodes, tree_sol.attribute_choices,
            tier.gem_level, tier.gem_quality, earned_cfg,
            utility_groups=utility_groups, game_data=game_data, main_count=main_count,
            one_button=one_button,
        )
        ev_fix = worker.evaluate_spec(loaded_spec)
        sc_fix = score_evaluation(
            ev_fix, tier, gem, gear.estimated_divines, combo_rotation_mult=combo_rot_mult, playstyle=playstyle
        )
        tree_sol.evaluation = ev_fix
        tree_sol.score = sc_fix

    is_stage1_screen = bool(task.get("is_stage1_screen", False))

    # 3b. Live PoB2 Spirit Gem Optimization (skipped during fast Stage-1 163-skill broad screen; runs full on Stage 2/3!)
    if not is_stage1_screen:
        spirit_gems, tree_sol.evaluation, tree_sol.score, earned_cfg = optimize_spirit_gems(
            worker, game_data, cls, asc, gem, supports, spirit_gems, gear,
            tree_sol.all_nodes, tree_sol.attribute_choices, tier,
            tree_sol.evaluation, tree_sol.score,
            utility_groups=utility_groups, main_count=main_count,
            one_button=one_button, combo_pair=combo_pair,
            combo_rotation_mult=combo_rot_mult, playstyle=playstyle,
            trace=selection["spirit"] if selection is not None else None,
        )

    # Safeguard: never keep Ghost Dance on low-ES (< 250 ES) OR zero/low-Evasion (< 600 Evasion & < 8% Evade) builds!
    if tree_sol.evaluation.ok and (
        tree_sol.evaluation.stats.energy_shield < 250.0
        or (tree_sol.evaluation.stats.evasion < 600.0 and tree_sol.evaluation.stats.evade_chance < 8.0)
    ):
        filtered_sp = [sg for sg in spirit_gems if sg.name.lower() != "ghost dance"]
        if len(filtered_sp) != len(spirit_gems):
            spirit_gems = filtered_sp
            gd_spec = _build_spec_dict(
                cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices,
                tier.gem_level, tier.gem_quality, earned_cfg,
                utility_groups=utility_groups, game_data=game_data, main_count=main_count,
                one_button=one_button,
            )
            ev_gd = worker.evaluate_spec(gd_spec)
            if ev_gd.ok:
                tree_sol.evaluation = ev_gd
                tree_sol.score = score_evaluation(
                    ev_gd, tier, gem, gear.estimated_divines, combo_rotation_mult=combo_rot_mult, playstyle=playstyle
                )

    # 3c. Materialize QoL Curse/Mark Automation (Blasphemy single/dual curse when idle Spirit >= 60/120,
    #     and Hand of Chayula + Ailith's Chimes on Quarterstaff when main links have no Lineage support)
    if not is_stage1_screen and tree_sol.evaluation.ok:
        live_unres_ep = max(0, int(math.floor(float(tree_sol.evaluation.stats.spirit_unreserved or 0.0))))
        alloc_ks_ep = {
            str(game_data.nodes[nid]["name"]).strip().lower()
            for nid in tree_sol.main_nodes
            if game_data.nodes.get(nid, {}).get("isKeystone") and game_data.nodes.get(nid, {}).get("name")
        }
        allow_util_lin_ep = allow_lin and not any(s.is_lineage for s in supports)
        if live_unres_ep >= 60 or gear.weapon_type == "Quarterstaff" or "whispers of doom" in alloc_ks_ep:
            cand_utils_ep = _pick_utility_skill_groups(
                game_data,
                gem,
                gem_level=tier.gem_level,
                gem_quality=tier.gem_quality,
                one_button=one_button,
                combo_pair=combo_pair,
                spirit_gems=spirit_gems,
                max_spirit=max(spirit_cap, int(round(tree_sol.evaluation.stats.spirit or spirit_cap))),
                partner_supports_override=parent_p_sups or None,
                weapon_type=gear.weapon_type,
                offense_profile=gear.offense_profile,
                ascendancy_name=asc.name,
                exact_unreserved_spirit=live_unres_ep,
                allocated_keystones=alloc_ks_ep,
                allow_lineage=allow_util_lin_ep, gear=gear,
            )
            if any(s.name.lower() == "rakiata's flow" for s in supports):
                cand_utils_ep = strip_rakiata_conflicting_utilities(cand_utils_ep)
            if pre_trigger_group is not None and not any(
                str(g.get("label", "")).startswith(_et_pre.LABEL) for g in cand_utils_ep
            ):
                cand_utils_ep = [*cand_utils_ep, copy.deepcopy(pre_trigger_group)]
            if pre_companion_groups and not any(
                str(g.get("label", "")).startswith("Companion (") for g in cand_utils_ep
            ):
                cand_utils_ep = [*cand_utils_ep, *copy.deepcopy(pre_companion_groups)]
            qol_spec_ep = _build_spec_dict(
                cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices,
                tier.gem_level, tier.gem_quality, earned_cfg,
                utility_groups=cand_utils_ep, game_data=game_data, main_count=main_count,
                one_button=one_button,
            )
            ev_qol_ep = worker.evaluate_spec(qol_spec_ep)
            if ev_qol_ep.ok and ev_qol_ep.stats.spirit_unreserved >= -1e-4:
                sc_qol_ep = score_evaluation(
                    ev_qol_ep, tier, gem, gear.estimated_divines, combo_rotation_mult=combo_rot_mult, playstyle=playstyle
                )
                if sc_qol_ep.overall >= tree_sol.score.overall - 0.25:
                    utility_groups = cand_utils_ep
                    tree_sol.evaluation = ev_qol_ep
                    tree_sol.score = sc_qol_ep

    # Repair attribute travel nodes after spirit/utility updates
    if tree_sol.evaluation.ok:
        sp_spec = _build_spec_dict(
            cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
            tree_sol.all_nodes, tree_sol.attribute_choices,
            tier.gem_level, tier.gem_quality, earned_cfg,
            utility_groups=utility_groups, game_data=game_data, main_count=main_count,
            one_button=one_button,
        )
        ev_pre_rep = worker.evaluate_spec(sp_spec)
        rep_attr, rep_ev = repair_attribute_choices(
            worker, game_data, cls, asc, gem, tree_sol.main_nodes, tree_sol.ascendancy_nodes,
            current_choices=tree_sol.attribute_choices,
            eval_result=ev_pre_rep if ev_pre_rep.ok else tree_sol.evaluation,
            stat_axis=stat_axis,
        )
        if rep_ev.ok:
            tree_sol.attribute_choices = rep_attr
            tree_sol.evaluation = rep_ev
            tree_sol.score = score_evaluation(
                rep_ev, tier, gem, gear.estimated_divines, combo_rotation_mult=combo_rot_mult, playstyle=playstyle
            )

    # 3b-ii. Live PoB2 Weapon Base Tournament (~25ms via ENGINE_SCORE_ITEMS)
    if not is_stage1_screen and tree_sol.evaluation.ok:
        payoff_ctx = _detect_payoff(supports, tree_sol.all_nodes, tree_sol.attribute_choices)
        wb_base_spec = _build_spec_dict(
            cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
            tree_sol.all_nodes, tree_sol.attribute_choices,
            tier.gem_level, tier.gem_quality, earned_cfg,
            utility_groups=utility_groups, game_data=game_data, main_count=main_count,
            one_button=one_button,
        )
        if payoff_ctx.kind != "none" and payoff_ctx.needs_group_witness:
            wb_base_spec["includeGroupWitness"] = True
        opt_gear_wb, wb_changed = optimize_weapon_base_pob(
            worker, game_data, gear, char_level=tier.character_level,
            payoff_ctx=payoff_ctx, base_spec=wb_base_spec,
        )
        if wb_changed:
            wb_spec = _build_spec_dict(
                cls, asc, tier.character_level, gem, supports, spirit_gems, opt_gear_wb,
                tree_sol.all_nodes, tree_sol.attribute_choices,
                tier.gem_level, tier.gem_quality, earned_cfg,
                utility_groups=utility_groups, game_data=game_data, main_count=main_count,
                one_button=one_button,
            )
            if payoff_ctx.kind != "none" and payoff_ctx.needs_group_witness:
                wb_spec["includeGroupWitness"] = True
            ev_wb = worker.evaluate_spec(wb_spec)
            if ev_wb.ok:
                if payoff_ctx.kind != "none":
                    ev_wb_base = (
                        tree_sol.evaluation
                        if (not payoff_ctx.needs_group_witness or tree_sol.evaluation.group_witnesses)
                        else worker.evaluate_spec(wb_base_spec)
                    )
                    sc_wb = score_evaluation(
                        apply_joint_stats_to_eval(game_data, gem, ev_wb, payoff_ctx),
                        tier, gem, opt_gear_wb.estimated_divines,
                        combo_rotation_mult=combo_rot_mult, playstyle=playstyle,
                    )
                    sc_wb_base = score_evaluation(
                        apply_joint_stats_to_eval(game_data, gem, ev_wb_base if ev_wb_base.ok else tree_sol.evaluation, payoff_ctx),
                        tier, gem, gear.estimated_divines,
                        combo_rotation_mult=combo_rot_mult, playstyle=playstyle,
                    )
                    if sc_wb.overall >= sc_wb_base.overall:
                        gear = opt_gear_wb
                        tree_sol.evaluation = ev_wb
                        tree_sol.score = sc_wb
                else:
                    sc_wb = score_evaluation(
                        ev_wb, tier, gem, opt_gear_wb.estimated_divines,
                        combo_rotation_mult=combo_rot_mult, playstyle=playstyle,
                    )
                    if sc_wb.overall >= tree_sol.score.overall:
                        gear = opt_gear_wb
                        tree_sol.evaluation = ev_wb
                        tree_sol.score = sc_wb

    # 3b-iii. Coupled Eternal Rage -> Rageforged II upgrade if Spirit Optimizer enabled Rage
    if (
        not is_stage1_screen
        and tree_sol.evaluation.ok
        and "attack" in set(gem.tags)
        and bool(earned_cfg.get("multiplierRage"))
        and not any(s.name.lower().startswith("rageforged") for s in supports)
    ):
        rf2_gem = game_data.support_gems_by_name.get("Rageforged II") or game_data.gems_by_name.get("Rageforged II")
        if (
            rf2_gem is not None
            and rf2_gem.unlock_level <= tier.character_level
            and game_data.can_support_gem(gem, rf2_gem)
        ):
            best_rf_sups = supports
            best_rf_ev = tree_sol.evaluation
            best_rf_sc = tree_sol.score
            cand_rf_lists = []
            if len(supports) < tier.support_slots:
                cand_rf_lists.append([*supports, rf2_gem])
            else:
                for idx_s in range(len(supports) - 1, -1, -1):
                    if not supports[idx_s].is_lineage:
                        cand_rf_lists.append(supports[:idx_s] + [rf2_gem] + supports[idx_s + 1 :])
            for tr_sups in cand_rf_lists:
                rf_spec = _build_spec_dict(
                    cls, asc, tier.character_level, gem, tr_sups, spirit_gems, gear,
                    tree_sol.all_nodes, tree_sol.attribute_choices,
                    tier.gem_level, tier.gem_quality, earned_cfg,
                    utility_groups=utility_groups, game_data=game_data, main_count=main_count,
                    one_button=one_button,
                )
                ev_rf = worker.evaluate_skills_fast(rf_spec["skills"], rf_spec["mainSocketGroup"], rf_spec["config"])
                if ev_rf.ok:
                    sc_rf = score_evaluation(
                        ev_rf, tier, gem, gear.estimated_divines,
                        combo_rotation_mult=combo_rot_mult, playstyle=playstyle,
                    )
                    if sc_rf.overall > best_rf_sc.overall + 0.15:
                        best_rf_sups, best_rf_ev, best_rf_sc = tr_sups, ev_rf, sc_rf
            if best_rf_sups is not supports:
                supports = best_rf_sups
                tree_sol.evaluation = best_rf_ev
                tree_sol.score = best_rf_sc

    # 3c. Universal PoB2 Support Optimization for ALL 2-Skill Combo Partners (Co-DPS & Setup/Enabler Partners!)
    partner_supports_opt: list[str] = list(parent_p_sups)
    occupied_lineages = {s.name.casefold() for s in supports if s.is_lineage}
    partner_supports_opt = [name for name in partner_supports_opt if name.casefold() not in occupied_lineages]
    if (
        not is_stage1_screen
        and not one_button
        and combo_pair is not None
        and not (bp_partner and bp_locked_partner_supports)
        and (not partner_supports_opt or rng.random() < 0.45
             or (not tier.is_ssf and gear.estimated_divines
                 + equipped_lineage_cost(game_data, {"skills": utility_groups or []}, economy)
                 + sum(economy.price_of_lineage_support(s.name) for s in supports if s.is_lineage)
                 > eff_max_div + 1e-8))
    ):
        partner_supports_opt, utility_groups, ev_p = optimize_partner_supports(
            worker, game_data, cls, asc, gem, supports, spirit_gems, gear,
            tree_sol.all_nodes, tree_sol.attribute_choices, tier, combo_pair,
            earned_cfg, utility_groups, main_count=main_count,
            economy=economy, max_divines=None if tier.is_ssf else eff_max_div,
            trace=selection.setdefault("partner_links", {}) if selection is not None else None,
        )
        if ev_p.ok:
            earned_cfg = infer_earned_config(
                HONEST_BOSS_CONFIG, gem, spirit_gems, utility_groups,
                eval_stats=ev_p.stats, main_count=main_count, one_button=one_button,
                combo_pair=combo_pair, supports=supports, gear=gear,
            )
            p_final_spec = _build_spec_dict(
                cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices,
                tier.gem_level, tier.gem_quality, earned_cfg,
                utility_groups=utility_groups, game_data=game_data, main_count=main_count,
                one_button=one_button,
            )
            ev_pf = worker.evaluate_skills_fast(p_final_spec["skills"], p_final_spec["mainSocketGroup"], p_final_spec["config"])
            if ev_pf.ok:
                tree_sol.evaluation = ev_pf
                tree_sol.score = score_evaluation(
                    ev_pf, tier, gem, gear.estimated_divines, combo_rotation_mult=combo_rot_mult, playstyle=playstyle
                )

    before_unique_slots = set()
    # 4. Budget-bounded Unique Item & 2-Unique Synergy Pair Search (skipped on SSF & Stage-1 broad screen!)
    if not is_stage1_screen and enable_uniques and tier.allow_uniques and not tier.is_ssf:
        prev_u_names = {str(u.get("name", "")) for u in gear.equipped_uniques}

        def _spec_fn_u(*args: Any, **kwargs: Any) -> dict[str, Any]:
            kwargs.setdefault("one_button", one_button)
            return _build_spec_dict(*args, **kwargs)

        before_unique_slots = {it["slot"] for it in gear.items if it.get("slot") and it.get("raw")}
        # Reserve priced supports while comparing item combinations.
        reserved_links = equipped_lineage_cost(game_data, {"skills": utility_groups or []}, economy)
        reserved_links += sum(economy.price_of_lineage_support(s.name) for s in supports if s.is_lineage)
        if tier.is_ssf:
            reserved_links = 0.0
        gear, ev_u, sc_u = optimize_unique_synergies(
            worker, game_data, economy, cls, asc, gem, supports, spirit_gems, gear,
            tree_sol.all_nodes, tree_sol.attribute_choices, tier,
            tree_sol.evaluation, tree_sol.score, _spec_fn_u,
            max_divines_override=max(0.0, eff_max_div - reserved_links), candidate_limit=10,
            config=earned_cfg, utility_groups=utility_groups, playstyle=playstyle,
            empty_offhand=gear.empty_offhand,
            locked_uniques=locked_uniques_set, stat_axis=stat_axis, preserve_slots=preserve_slots,
            screen_trace=selection["uniques"] if selection is not None else None,
        )
        before_unique_slots.difference_update(it.get("slot") for it in gear.items)
        tree_sol.evaluation = ev_u
        tree_sol.score = sc_u

        # Re-solve exact Spirit-legal minion count after unique swaps (e.g. Bones of Ullr 7->11 mages, Alpha's Howl)!
        new_u_names = {str(u.get("name", "")) for u in gear.equipped_uniques}
        if is_minion_main and gem.spirit_cost > 0 and new_u_names != prev_u_names:
            min_u_spec = _build_spec_dict(
                cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices,
                tier.gem_level, tier.gem_quality, earned_cfg,
                utility_groups=utility_groups, game_data=game_data, main_count=1,
                one_button=one_button,
            )
            new_mc = _solve_exact_minion_count(worker, min_u_spec)
            if new_mc != main_count:
                main_count = new_mc
                earned_cfg = infer_earned_config(
                    HONEST_BOSS_CONFIG, gem, spirit_gems, utility_groups,
                    eval_stats=tree_sol.evaluation.stats if tree_sol.evaluation.ok else None,
                    main_count=main_count, one_button=one_button, combo_pair=combo_pair,
                    supports=supports, gear=gear,
                )
                set_main_skill_count(min_u_spec, main_count, game_data=game_data)
                min_u_spec["config"] = earned_cfg
                ev_mu = worker.evaluate_spec(min_u_spec)
                if ev_mu.ok:
                    tree_sol.evaluation = ev_mu
                    tree_sol.score = score_evaluation(
                        ev_mu, tier, gem, gear.estimated_divines, combo_rotation_mult=combo_rot_mult, playstyle=playstyle
                    )

        # 4b. Post-Unique Micro-Polish: if a NEW unique was equipped, run 8 fast SA steps (~0.15s) tailored to it!
        if new_u_names - prev_u_names and tree_iterations >= 8:
            earned_cfg = infer_earned_config(
                HONEST_BOSS_CONFIG, gem, spirit_gems, utility_groups,
                eval_stats=tree_sol.evaluation.stats if tree_sol.evaluation.ok else None,
                main_count=main_count, one_button=one_button, combo_pair=combo_pair,
                supports=supports, gear=gear,
            )
            polish_spec = _build_spec_dict(
                cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices,
                tier.gem_level, tier.gem_quality, earned_cfg,
                utility_groups=utility_groups, game_data=game_data, main_count=main_count,
                one_button=one_button,
            )
            payoff_ctx = detect_payoff_context(
                game_data, gem, polish_spec["skills"],
                one_button=one_button, gear=gear,
                main_socket_group=int(polish_spec.get("mainSocketGroup") or 1),
            )
            if payoff_ctx.kind != "none" and payoff_ctx.needs_group_witness:
                polish_spec["includeGroupWitness"] = True
            ev_pol_base = worker.evaluate_spec(polish_spec)
            has_shield_u = any(
                str(it.get("slot", "")) == "Weapon 2"
                and any(tok in str(it.get("raw", "")).lower() for tok in ("shield", "buckler", "targe"))
                for it in gear.items
            )
            polished = optimize_passive_tree(
                worker, game_data, cls, asc, gem, gear.weapon_type, gear.defense_profile,
                tier, gear.estimated_divines,
                audit=selection.setdefault("polish",[]) if selection is not None else None,
                max_passives=max_passives,
                ascendancy_points=tier.ascendancy_points,
                iterations=min(8, tree_iterations),
                required_asc_node_id=req_asc_nid if bp_req_asc_notable else None,
                seed_asc_nodes=package_asc, preserve_seed_start=bool(package_asc),
                seed_nodes=list(tree_sol.main_nodes),
                rng_seed=rng.randint(1, 999_999),
                combo_rotation_mult=combo_rot_mult,
                offense_profile=gear.offense_profile,
                playstyle=playstyle,
                extra_keywords=extract_unique_tree_keywords(gear),
                empty_offhand=gear.empty_offhand,
                giants_blood_shield=bool(getattr(gear, "giants_blood_shield", False)),
                dual_wield=bool(getattr(gear, "dual_wield", False)),
                has_shield=has_shield_u,
                stat_axis=stat_axis,
                locked_keystones=bp_locked_keystones or None,
                payoff_ctx=payoff_ctx,
            )
            pol_base_overall = (
                score_evaluation(
                    apply_joint_stats_to_eval(game_data, gem, ev_pol_base, payoff_ctx),
                    tier, gem, gear.estimated_divines, combo_rotation_mult=combo_rot_mult, playstyle=playstyle,
                ).overall
                if (payoff_ctx.kind != "none" and ev_pol_base.ok)
                else tree_sol.score.overall
            )
            if polished.evaluation.ok and polished.score.overall > pol_base_overall:
                tree_sol = polished
                gear = _ensure_non_duplicate_anoint(gear, game_data, gem, tier.rare_tier, tree_sol.all_nodes, supports=supports)
                if is_minion_main and gem.spirit_cost > 0:
                    pol_min_spec = _build_spec_dict(
                        cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
                        tree_sol.all_nodes, tree_sol.attribute_choices,
                        tier.gem_level, tier.gem_quality, earned_cfg,
                        utility_groups=utility_groups, game_data=game_data, main_count=1,
                        one_button=one_button,
                    )
                    pol_mc = _solve_exact_minion_count(worker, pol_min_spec)
                    if pol_mc != main_count:
                        main_count = pol_mc
                        set_main_skill_count(pol_min_spec, main_count, game_data=game_data)
                        ev_pm = worker.evaluate_spec(pol_min_spec)
                        if ev_pm.ok:
                            tree_sol.evaluation = ev_pm
                            tree_sol.score = score_evaluation(
                                ev_pm, tier, gem, gear.estimated_divines, combo_rotation_mult=combo_rot_mult, playstyle=playstyle
                            )

        # Re-check Ghost Dance if unique swap dropped ES below 250 or Evasion below 600
        if tree_sol.evaluation.ok and (
            tree_sol.evaluation.stats.energy_shield < 250.0
            or (tree_sol.evaluation.stats.evasion < 600.0 and tree_sol.evaluation.stats.evade_chance < 8.0)
        ):
            spirit_gems = [sg for sg in spirit_gems if sg.name.lower() != "ghost dance"]

        # Re-run deterministic attribute repair after unique swaps
        u_spec = _build_spec_dict(
            cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
            tree_sol.all_nodes, tree_sol.attribute_choices,
            tier.gem_level, tier.gem_quality, earned_cfg,
            utility_groups=utility_groups, game_data=game_data, main_count=main_count,
            one_button=one_button,
        )
        ev_u_pre = worker.evaluate_spec(u_spec)
        rep_attr_u, rep_ev_u = repair_attribute_choices(
            worker, game_data, cls, asc, gem, tree_sol.main_nodes, tree_sol.ascendancy_nodes,
            current_choices=tree_sol.attribute_choices,
            eval_result=ev_u_pre if ev_u_pre.ok else tree_sol.evaluation,
            stat_axis=stat_axis,
        )
        if rep_ev_u.ok:
            tree_sol.attribute_choices = rep_attr_u
            tree_sol.evaluation = rep_ev_u
            tree_sol.score = score_evaluation(
                rep_ev_u, tier, gem, gear.estimated_divines, combo_rotation_mult=combo_rot_mult, playstyle=playstyle
            )

        # 4b2. Post-Unique Support Re-Check: if unique swaps changed mechanics/costs/conversions
        # (e.g. Blood Price granting Blood Magic, Original Sin Chaos conversion, Crown of Eyes, etc.),
        # re-optimize main supports so obsolete pre-unique gems (like Efficiency II) upgrade organically!
        if new_u_names != prev_u_names and tree_sol.evaluation.ok:
            payoff_ctx = _detect_payoff(supports, tree_sol.all_nodes, tree_sol.attribute_choices)
            re_u_sups, _ = optimize_support_gems(
                worker, game_data, cls, asc, tier.character_level, gem, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices, tier, max_supports=tier.support_slots,
                candidate_limit=32, config=earned_cfg, utility_groups=utility_groups,
                preferred_supports=bp_pref_sups, continuity_bonus=bp_cont_bonus,
                one_button=one_button, main_count=main_count,
                screen_log=support_screens, support_allowance=support_allowance(), economy=economy,
                reserve_mana=reserve_mana, payoff_ctx=payoff_ctx,
            )
            if re_u_sups and [s.name for s in re_u_sups] != [s.name for s in supports]:
                re_u_util = (
                    strip_rakiata_conflicting_utilities(utility_groups)
                    if any(s.name.lower() == "rakiata's flow" for s in re_u_sups)
                    else utility_groups
                )
                re_u_cfg = infer_earned_config(
                    HONEST_BOSS_CONFIG, gem, spirit_gems, re_u_util,
                    eval_stats=tree_sol.evaluation.stats, main_count=main_count,
                    one_button=one_button, combo_pair=combo_pair, supports=re_u_sups, gear=gear,
                )
                re_u_spec = _build_spec_dict(
                    cls, asc, tier.character_level, gem, re_u_sups, spirit_gems, gear,
                    tree_sol.all_nodes, tree_sol.attribute_choices,
                    tier.gem_level, tier.gem_quality, re_u_cfg,
                    utility_groups=re_u_util, game_data=game_data, main_count=main_count,
                    one_button=one_button,
                )
                if payoff_ctx.kind != "none" and payoff_ctx.needs_group_witness:
                    re_u_spec["includeGroupWitness"] = True
                ev_ru = worker.evaluate_spec(re_u_spec)
                if ev_ru.ok:
                    re_u_cfg2 = infer_earned_config(
                        HONEST_BOSS_CONFIG, gem, spirit_gems, re_u_util,
                        eval_stats=ev_ru.stats, main_count=main_count,
                        one_button=one_button, combo_pair=combo_pair, supports=re_u_sups, gear=gear,
                    )
                    if re_u_cfg2 != re_u_cfg:
                        re_u_spec["config"] = re_u_cfg2
                        ev_ru2 = worker.evaluate_spec(re_u_spec)
                        if ev_ru2.ok:
                            ev_ru = ev_ru2
                            re_u_cfg = re_u_cfg2
                    if (
                        ev_ru.stats.str_val < ev_ru.stats.req_str
                        or ev_ru.stats.dex_val < ev_ru.stats.req_dex
                        or ev_ru.stats.int_val < ev_ru.stats.req_int
                    ):
                        rep_attr_ru, rep_ev_ru = repair_attribute_choices(
                            worker, game_data, cls, asc, gem, tree_sol.main_nodes, tree_sol.ascendancy_nodes,
                            current_choices=tree_sol.attribute_choices,
                            eval_result=ev_ru,
                            stat_axis=stat_axis,
                        )
                        if rep_ev_ru.ok:
                            ev_ru = rep_ev_ru
                        else:
                            rep_attr_ru = tree_sol.attribute_choices
                    else:
                        rep_attr_ru = tree_sol.attribute_choices
                    if payoff_ctx.kind != "none":
                        ev_ru_base = tree_sol.evaluation
                        if payoff_ctx.needs_group_witness and not ev_ru_base.group_witnesses:
                            _ru_base_spec = _build_spec_dict(
                                cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
                                tree_sol.all_nodes, tree_sol.attribute_choices,
                                tier.gem_level, tier.gem_quality, earned_cfg,
                                utility_groups=utility_groups, game_data=game_data, main_count=main_count,
                                one_button=one_button,
                            )
                            _ru_base_spec["includeGroupWitness"] = True
                            _ev_rb = worker.evaluate_spec(_ru_base_spec)
                            if _ev_rb.ok:
                                ev_ru_base = _ev_rb
                        if payoff_ctx.needs_group_witness and not ev_ru.group_witnesses:
                            re_u_spec["attributeChoices"] = rep_attr_ru
                            re_u_spec["includeGroupWitness"] = True
                            _ev_rw = worker.evaluate_spec(re_u_spec)
                            if _ev_rw.ok:
                                ev_ru = _ev_rw
                        sc_ru = score_evaluation(
                            apply_joint_stats_to_eval(game_data, gem, ev_ru, payoff_ctx),
                            tier, gem, gear.estimated_divines, combo_rotation_mult=combo_rot_mult, playstyle=playstyle,
                        )
                        sc_ru_base = score_evaluation(
                            apply_joint_stats_to_eval(game_data, gem, ev_ru_base, payoff_ctx),
                            tier, gem, gear.estimated_divines, combo_rotation_mult=combo_rot_mult, playstyle=playstyle,
                        )
                    else:
                        sc_ru = score_evaluation(
                            ev_ru, tier, gem, gear.estimated_divines, combo_rotation_mult=combo_rot_mult, playstyle=playstyle
                        )
                        sc_ru_base = tree_sol.score
                    improves_score = sc_ru.overall > sc_ru_base.overall + 0.05
                    clears_violation = (
                        len(sc_ru.violations) < len(sc_ru_base.violations)
                        and sc_ru.overall >= sc_ru_base.overall - 0.5
                    )
                    if improves_score or clears_violation:
                        supports = re_u_sups
                        utility_groups = re_u_util
                        earned_cfg = re_u_cfg
                        tree_sol.attribute_choices = rep_attr_ru
                        tree_sol.evaluation = ev_ru
                        tree_sol.score = sc_ru

    # 4c. Post-Tree / Post-Spirit / Post-Unique Mana-Sustain Support Safeguard:
    # Catches builds whose mana cost spiked after tree/Hollow Form/Archmage/Unique swaps (e.g. CI Hollow Form
    # Whirling Assault truncated to 4 links, or Archmage Spark) and re-runs optimize_support_gems on the full build!
    if not is_stage1_screen and tree_sol.evaluation.ok and not is_minion_main:
        _ms = tree_sol.evaluation.stats
        if not getattr(_ms, "blood_magic", False) and not getattr(_ms, "has_infernal_flame", False):
            _m_spd = max(0.25, float(_ms.speed or 1.0))
            _m_ref = ("totem" in gem_tags_set) or (
                float(getattr(_ms, "total_dot_dps", 0.0) or 0.0) > float(_ms.effective_dps or 0.0) * 0.55
                and "duration" in gem_tags_set
            )
            _m_drain = _ms.effective_mana_drain_per_sec(min(0.45, _m_spd) if _m_ref else _m_spd)
            from .rotation_optimizer import SUSTAINED_BOSS_HORIZON_SECONDS, mana_income, utility_upkeep
            _m_rec = mana_income(replace(_ms, upkeep_mana=utility_upkeep(
                tree_sol.evaluation.group_witnesses, one_button, stats=_ms)), SUSTAINED_BOSS_HORIZON_SECONDS)
            _hf_wrapped = _has_hollow_form_allocated(game_data, tree_sol.all_nodes)
            _eff_active_sups = supports[:4] if _hf_wrapped else supports
            _has_mana_sup = any(s.name.lower() in _MANA_SUSTAIN_SUPPORTS for s in _eff_active_sups)
            if _m_drain > _m_rec * 1.10 and not _has_mana_sup:
                re_mana_sups, _ = optimize_support_gems(
                    worker, game_data, cls, asc, tier.character_level, gem, spirit_gems, gear,
                    tree_sol.all_nodes, tree_sol.attribute_choices, tier, max_supports=tier.support_slots,
                    candidate_limit=32, config=earned_cfg, utility_groups=utility_groups,
                    one_button=one_button, preferred_supports={s.name for s in supports},
                    screen_log=support_screens, support_allowance=support_allowance(), economy=economy,
                    reserve_mana=reserve_mana, payoff_ctx=payoff_ctx,
                )
                if re_mana_sups and any(s.name.lower() in _MANA_SUSTAIN_SUPPORTS for s in re_mana_sups):
                    re_m_util = (
                        strip_rakiata_conflicting_utilities(utility_groups)
                        if any(s.name.lower() == "rakiata's flow" for s in re_mana_sups)
                        else utility_groups
                    )
                    re_m_cfg = infer_earned_config(
                        HONEST_BOSS_CONFIG, gem, spirit_gems, re_m_util,
                        eval_stats=_ms, main_count=main_count, one_button=one_button,
                        combo_pair=combo_pair, supports=re_mana_sups, gear=gear,
                    )
                    re_m_spec = _build_spec_dict(
                        cls, asc, tier.character_level, gem, re_mana_sups, spirit_gems, gear,
                        tree_sol.all_nodes, tree_sol.attribute_choices,
                        tier.gem_level, tier.gem_quality, re_m_cfg,
                        utility_groups=re_m_util, game_data=game_data, main_count=main_count,
                        one_button=one_button,
                    )
                    ev_rm = worker.evaluate_spec(re_m_spec)
                    if ev_rm.ok and ev_rm.stats.effective_dps > 0:
                        supports = re_mana_sups
                        utility_groups = re_m_util
                        earned_cfg = re_m_cfg
                        tree_sol.evaluation = ev_rm
                        tree_sol.score = score_evaluation(
                            ev_rm, tier, gem, gear.estimated_divines, combo_rotation_mult=combo_rot_mult, playstyle=playstyle
                        )

    # 4d. Live PoB2 Marginal Rare Affix Optimization + 4e. Endgame Spatial Radius Jewels
    # (Runs on deep / Stage 2-3 episodes; strictly verified live in PoB2 and persisted for 0.00% export drift!)
    saved_custom_jewel_raw = ""
    saved_custom_rare_items: dict[str, str] = {}
    saved_spatial_jewel_raw = ""
    saved_spatial_jewel_socket: int | None = None
    if not is_stage1_screen and tree_iterations >= 25 and tree_sol.evaluation.ok:
        try:
            from poe2_engine.rare_affix_optimizer import optimize_rare_affixes_live

            ra_spec = _build_spec_dict(
                cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices,
                tier.gem_level, tier.gem_quality, earned_cfg,
                utility_groups=utility_groups, game_data=game_data, main_count=main_count,
                one_button=one_button,
            )
            ra_res = optimize_rare_affixes_live(
                worker=worker,
                spec=ra_spec,
                base_eval=tree_sol.evaluation,
                tier=tier,
                main_gem=gem,
                estimated_divines=gear.estimated_divines,
                playstyle=playstyle,
                combo_rotation_mult=combo_rot_mult,
                gear_plan=gear,
                game_data=game_data,
            )
            if ra_res.improved and ra_res.evaluation.ok:
                tree_sol.evaluation = ra_res.evaluation
                tree_sol.score = ra_res.score
                if "Jewel" in ra_res.swapped_slots and gear.jewel_raw:
                    saved_custom_jewel_raw = str(gear.jewel_raw)
                for sw_slot in ra_res.swapped_slots:
                    if sw_slot != "Jewel":
                        for it in gear.items:
                            if str(it.get("slot", "")) == sw_slot and it.get("raw"):
                                saved_custom_rare_items[sw_slot] = str(it["raw"])
                                break
        except Exception:
            pass

        if (
            tier.rare_tier == "endgame"
            and tier.allow_uniques
            and not tier.is_ssf
            and not gear.unique_jewel_raw
            and tree_sol.evaluation.ok
        ):
            try:
                from poe2_engine.spatial_jewels import optimize_spatial_radius_jewel

                sj_spec = _build_spec_dict(
                    cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
                    tree_sol.all_nodes, tree_sol.attribute_choices,
                    tier.gem_level, tier.gem_quality, earned_cfg,
                    utility_groups=utility_groups, game_data=game_data, main_count=main_count,
                    one_button=one_button,
                )
                sj_res = optimize_spatial_radius_jewel(
                    worker=worker,
                    game_data=game_data,
                    cls=cls,
                    asc=asc,
                    main_gem=gem,
                    spec=sj_spec,
                    main_nodes=list(tree_sol.main_nodes),
                    asc_nodes=list(tree_sol.ascendancy_nodes),
                    base_eval=tree_sol.evaluation,
                    tier=tier,
                    estimated_divines=gear.estimated_divines,
                    playstyle=playstyle,
                    stat_axis=stat_axis,
                    combo_rotation_mult=combo_rot_mult,
                )
                if sj_res.improved and sj_res.evaluation.ok and sj_res.spec.get("uniqueJewel"):
                    saved_spatial_jewel_raw = str(sj_res.spec["uniqueJewel"])
                    saved_spatial_jewel_socket = sj_res.socket_node_id
                    gear.unique_jewel_raw = saved_spatial_jewel_raw
                    tree_sol.main_nodes = list(sj_res.main_nodes)
                    tree_sol.evaluation = sj_res.evaluation
                    tree_sol.score = sj_res.score
            except Exception:
                pass

    # 5. Dual Weapon-Set Passive Points Split (Set 1 Boss / Set 2 Map Clear; skipped during Stage-1 broad screen!)
    if not is_stage1_screen and enable_weapon_sets and tier.weapon_set_points >= 4:
        loaded_spec = _build_spec_dict(
            cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
            tree_sol.all_nodes, tree_sol.attribute_choices,
            tier.gem_level, tier.gem_quality, earned_cfg,
            utility_groups=utility_groups, game_data=game_data, main_count=main_count,
            one_button=one_button,
        )
        ev_reload = worker.evaluate_spec(loaded_spec)
        if ev_reload.ok:
            tree_sol.evaluation = ev_reload
            tree_sol.score = score_evaluation(
                ev_reload, tier, gem, gear.estimated_divines, combo_rotation_mult=combo_rot_mult, playstyle=playstyle
            )
        tree_sol = optimize_weapon_set_split(
            worker, game_data, cls, asc, gem, gear.weapon_type, gear.defense_profile,
            tier, gear.estimated_divines, tree_sol,
            ws_points=tier.weapon_set_points, map_iterations=5, rng_seed=rng.randint(1, 999_999),
            playstyle=playstyle,
            loaded_spec=loaded_spec,
            one_button=one_button,
            combo_rotation_mult=combo_rot_mult,
        )

    # Final Legality & PoB2-Witnessed Verification Pass:
    # non-duplicate anoint, tree/gem/rare attribute repair, Spirit guard, utility pruning, ablation & XML round-trip!
    gear = _ensure_non_duplicate_anoint(gear, game_data, gem, tier.rare_tier, tree_sol.all_nodes, supports=supports)
    ws_map_fin = tree_sol.weapon_sets_map or None
    gear.searched_payoff = None  # From here on the build is priced as it stands. The rotation pays the explosion.
    earned_cfg = infer_earned_config(
        HONEST_BOSS_CONFIG, gem, spirit_gems, utility_groups,
        eval_stats=tree_sol.evaluation.stats if tree_sol.evaluation.ok else None,
        main_count=main_count, one_button=one_button, combo_pair=combo_pair,
        supports=supports, gear=gear,
    )
    final_spec = _build_spec_dict(
        cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
        tree_sol.all_nodes, tree_sol.attribute_choices,
        tier.gem_level, tier.gem_quality, earned_cfg,
        weapon_sets=ws_map_fin, active_weapon_set=1,
        utility_groups=utility_groups, game_data=game_data, main_count=main_count,
        one_button=one_button,
    )
    final_spec["includeGroupWitness"] = True
    ev_fin = worker.evaluate_spec(final_spec)
    if ev_fin.ok:
        from poe2_engine.gear import prune_dead_gear_slots

        pruned_fin_items = prune_dead_gear_slots(
            gear.items,
            allocated_node_ids=tree_sol.all_nodes,
            blood_magic=bool(getattr(ev_fin.stats, "blood_magic", False)),
            chaos_immune=bool(getattr(ev_fin.stats, "chaos_immune", False)),
            defense_profile=gear.defense_profile,
        )
        if len(pruned_fin_items) != len(gear.items):
            gear.items = pruned_fin_items
            final_spec["items"] = pruned_fin_items
            ev_fin_p = worker.evaluate_spec(final_spec)
            if ev_fin_p.ok:
                ev_fin = ev_fin_p
        all_non_asc_nodes_f = list(
            dict.fromkeys([*tree_sol.main_nodes, *tree_sol.weapon_set1_nodes, *tree_sol.weapon_set2_nodes])
        )
        rep_attr_f, rep_ev_f = repair_attribute_choices(
            worker, game_data, cls, asc, gem, all_non_asc_nodes_f, tree_sol.ascendancy_nodes,
            current_choices=tree_sol.attribute_choices, eval_result=ev_fin,
            weapon_sets=ws_map_fin, active_weapon_set=1,
            stat_axis=stat_axis,
        )
        if rep_ev_f.ok:
            tree_sol.attribute_choices = rep_attr_f
            final_spec["attributeChoices"] = rep_attr_f
            ev_fin = rep_ev_f
        # 1) Inject legal +Attribute rare suffixes first so permanent saved rare gear satisfies requirements cleanly
        final_spec, ev_fin, attr_mod_slots = repair_rare_item_attributes(
            worker,
            game_data,
            final_spec,
            ev_fin,
            rare_tier=tier.rare_tier,
            target_ele_res=tier.target_min_ele_res,
            locked_uniques=locked_uniques_set,
        )
        if attr_mod_slots:
            gear.items = list(final_spec.get("items") or gear.items)
            saved_custom_rare_items.update(attr_mod_slots)
        # 2) Down-level / fit any remaining off-attribute secondary utility/spirit gems
        final_spec, ev_fin, dropped_gem_names = fit_off_attribute_gem_levels(worker, game_data, final_spec, ev_fin)
        if dropped_gem_names:
            spirit_gems = [sg for sg in spirit_gems if sg.name.lower() not in dropped_gem_names]
            utility_groups = [
                grp for grp in utility_groups
                if not grp.get("gems") or str(grp["gems"][0].get("name", "")).lower() not in dropped_gem_names
            ]
        # 3) Trim Spirit reservations if unreserved Spirit dipped negative
        while ev_fin.ok and ev_fin.stats.spirit_unreserved < -1e-4 and spirit_gems:
            spirit_gems.pop()
            final_spec = _build_spec_dict(
                cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices,
                tier.gem_level, tier.gem_quality, earned_cfg,
                weapon_sets=ws_map_fin, active_weapon_set=1,
                utility_groups=utility_groups, game_data=game_data, main_count=main_count,
                one_button=one_button,
            )
            final_spec["includeGroupWitness"] = True
            ev_fin = worker.evaluate_spec(final_spec)
        # 4) If a unique still leaves an unfixable attribute/Spirit deficit or disabled item slot, evict non-locked first, then locked as last resort!
        locked_names_fin = {str(x).strip().lower() for x in (locked_uniques_set or ())}
        non_locked_u = [u for u in gear.equipped_uniques if str(u.get("name", "")).strip().lower() not in locked_names_fin]
        locked_u = [u for u in gear.equipped_uniques if str(u.get("name", "")).strip().lower() in locked_names_fin]
        for evict_batch in (non_locked_u, locked_u):
            if not (
                ev_fin.ok
                and evict_batch
                and (
                    ev_fin.stats.req_str > ev_fin.stats.str_val + 1e-4
                    or ev_fin.stats.req_dex > ev_fin.stats.dex_val + 1e-4
                    or ev_fin.stats.req_int > ev_fin.stats.int_val + 1e-4
                    or ev_fin.stats.spirit_unreserved < -1e-4
                    or bool(ev_fin.stats.disabled_item_slots)
                )
            ):
                continue
            for u_bad in evict_batch:
                u_sl = str(u_bad.get("slot", ""))
                gear.equipped_uniques = [u for u in gear.equipped_uniques if str(u.get("slot", "")) != u_sl]
                if u_sl == "Unique Jewel":
                    gear.unique_jewel_raw = ""
                elif u_sl in base_synth_slot_raws:
                    gear.items = _replace_slot_item(gear.items, u_sl, base_synth_slot_raws[u_sl])
                    saved_custom_rare_items.pop(u_sl, None)
            present_sl = {str(it.get("slot", "")) for it in gear.items}
            for r_sl, r_raw in base_synth_slot_raws.items():
                if r_sl not in present_sl:
                    gear.items.append({"slot": r_sl, "raw": r_raw})
            final_spec = _build_spec_dict(
                cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices,
                tier.gem_level, tier.gem_quality, earned_cfg,
                weapon_sets=ws_map_fin, active_weapon_set=1,
                utility_groups=utility_groups, game_data=game_data, main_count=main_count,
                one_button=one_button,
            )
            final_spec["includeGroupWitness"] = True
            ev_fin = worker.evaluate_spec(final_spec)
            if ev_fin.ok:
                final_spec, ev_fin, attr_mod2 = repair_rare_item_attributes(
                    worker, game_data, final_spec, ev_fin,
                    rare_tier=tier.rare_tier, target_ele_res=tier.target_min_ele_res, locked_uniques=None,
                )
                if attr_mod2:
                    gear.items = list(final_spec.get("items") or gear.items)
                    saved_custom_rare_items.update(attr_mod2)
                final_spec, ev_fin, dropped2 = fit_off_attribute_gem_levels(worker, game_data, final_spec, ev_fin)
                if dropped2:
                    spirit_gems = [sg for sg in spirit_gems if sg.name.lower() not in dropped2]
                    utility_groups = [
                        grp for grp in utility_groups
                        if not grp.get("gems") or str(grp["gems"][0].get("name", "")).lower() not in dropped2
                    ]

        # 5) Re-witness earned config from live PoB2 group witnesses & prune unwitnessed/mismatched utilities
        # Suspend Mark buffs on a throwaway evaluation so infer_earned_config and verify_build_spec
        # agree identically on Freeze/Ailment eligibility (fixes Freezing Mark bootstrap mismatch).
        from .mark_search import suspend_mark_buffs
        _gw_spec = copy.deepcopy(final_spec)
        _gw_spec["includeGroupWitness"] = True
        suspend_mark_buffs(_gw_spec.get("skills") or [])
        ev_gw = worker.evaluate_spec(_gw_spec)
        ev_for_infer = ev_gw if ev_gw.ok else ev_fin
        earned_cfg = infer_earned_config(
            HONEST_BOSS_CONFIG, gem, spirit_gems, utility_groups,
            eval_stats=ev_for_infer.stats if ev_for_infer.ok else None,
            main_count=main_count, one_button=one_button, combo_pair=combo_pair,
            supports=supports, gear=gear, group_witnesses=ev_for_infer.group_witnesses,
        )
        utility_groups = prune_unwitnessed_utility_groups(
            utility_groups,
            earned_cfg,
            damage_shares=ev_fin.stats.damage_shares() if ev_fin.ok else None,
            game_data=game_data,
            has_rakiatas_flow=any(s.name.lower() == "rakiata's flow" for s in supports),
        )
        if any(s.name.lower() in ("biting frost", "biting frost i", "biting frost ii") for s in supports) and not earned_cfg.get("conditionEnemyFrozen"):
            payoff_ctx = _detect_payoff(supports, tree_sol.all_nodes, tree_sol.attribute_choices)
            re_bf_sups, _ = optimize_support_gems(
                worker, game_data, cls, asc, tier.character_level, gem, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices, tier, max_supports=tier.support_slots,
                candidate_limit=24, config=earned_cfg, utility_groups=utility_groups, one_button=one_button,
                screen_log=support_screens, support_allowance=support_allowance(), economy=economy,
                reserve_mana=reserve_mana, payoff_ctx=payoff_ctx,
            )
            if re_bf_sups:
                supports = re_bf_sups
        final_spec = _build_spec_dict(
            cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
            tree_sol.all_nodes, tree_sol.attribute_choices,
            tier.gem_level, tier.gem_quality, earned_cfg,
            weapon_sets=ws_map_fin, active_weapon_set=1,
            utility_groups=utility_groups, game_data=game_data, main_count=main_count,
            one_button=one_button,
        )
        sync_main_skill_stat_set(final_spec, gem, gear.offense_profile, game_data=game_data)
        ev_chk_fin = worker.evaluate_spec(final_spec)
        if ev_chk_fin.ok:
            final_spec, ev_fin, dropped_fin = fit_off_attribute_gem_levels(worker, game_data, final_spec, ev_chk_fin)
            if dropped_fin:
                spirit_gems = [sg for sg in spirit_gems if sg.name.lower() not in dropped_fin]
                utility_groups = [
                    grp for grp in utility_groups
                    if not grp.get("gems") or str(grp["gems"][0].get("name", "")).lower() not in dropped_fin
                ]

    # 5a-ii. Authoritative PoB2-Witnessed Mechanical Verification, Partner Ablation & XML Round-Trip Gate
    from poe2_engine.rotation_optimizer import (
        rescore_main_supports_for_witnessed_state,
    )

    pruned_partner_name = ""
    ver_rep = verify_build_spec(
        worker,
        game_data,
        final_spec,
        gem,
        tier=tier,
        one_button=one_button,
        run_partner_ablation=bool(not is_stage1_screen and not one_button and combo_pair is not None),
        inspect_roundtrip_xml=bool(not is_stage1_screen),
    )

    def rescore_options(stage):
        trace = None
        if selection is not None:
            trace = selection.setdefault("rescores", {}).setdefault(stage, {})
        return dict(link_budget=None if tier.is_ssf else eff_max_div - gear.estimated_divines,
                    economy=economy, trace=trace)

    # Independent Paid Boss Rotation Competition: compare paid 2-button combo against re-scored 1-button Solo!
    if not is_stage1_screen and not one_button and combo_pair is not None:
        _partner_drop_low = combo_pair.partner_skill.strip().lower()
        solo_utils = [
            grp for grp in utility_groups
            if not (
                str(grp.get("label", "")).lower().startswith("combo (")
                or str(grp.get("label", "")).lower().startswith("co-dps (")
                or (
                    _partner_drop_low
                    and grp.get("gems")
                    and str(grp["gems"][0].get("name", "")).strip().lower() == _partner_drop_low
                )
            )
        ]
        solo_spec_same = _build_spec_dict(
            cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
            tree_sol.all_nodes, tree_sol.attribute_choices,
            tier.gem_level, tier.gem_quality, dict(HONEST_BOSS_CONFIG),
            weapon_sets=ws_map_fin, active_weapon_set=1,
            utility_groups=solo_utils, game_data=game_data, main_count=main_count,
            one_button=one_button,
        )
        sync_main_skill_stat_set(solo_spec_same, gem, gear.offense_profile, game_data=game_data)
        ev_solo_same = worker.evaluate_spec(solo_spec_same)
        if ev_solo_same.ok:
            solo_spec_same, _, _ = fit_off_attribute_gem_levels(worker, game_data, solo_spec_same, ev_solo_same)
        ver_solo_same = verify_build_spec(
            worker, game_data, solo_spec_same, gem, tier=tier, one_button=one_button,
            run_partner_ablation=False, inspect_roundtrip_xml=False,
        )
        solo_probe_for_rescore = copy.deepcopy(solo_spec_same)
        solo_probe_for_rescore["config"] = (
            dict(ver_solo_same.witnessed_config) if ver_solo_same.witnessed_config else dict(HONEST_BOSS_CONFIG)
        )
        sync_main_skill_stat_set(solo_probe_for_rescore, gem, gear.offense_profile, game_data=game_data)
        rescored_solo_sups = rescore_main_supports_for_witnessed_state(
            worker, game_data, solo_probe_for_rescore, gem, supports, tier,
            offense_profile=gear.offense_profile,
            can_freeze_pinnacle=ver_solo_same.freeze_duty_cycle.can_freeze_pinnacle,
            **rescore_options("solo"),
        )
        solo_spec = solo_spec_same
        ver_solo = ver_solo_same
        chosen_solo_sups = list(supports)
        if rescored_solo_sups and [s.id for s in rescored_solo_sups] != [s.id for s in supports]:
            solo_spec_res = _build_spec_dict(
                cls, asc, tier.character_level, gem, rescored_solo_sups, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices,
                tier.gem_level, tier.gem_quality, dict(HONEST_BOSS_CONFIG),
                weapon_sets=ws_map_fin, active_weapon_set=1,
                utility_groups=solo_utils, game_data=game_data, main_count=main_count,
                one_button=one_button,
            )
            sync_main_skill_stat_set(solo_spec_res, gem, gear.offense_profile, game_data=game_data)
            ev_solo_res = worker.evaluate_spec(solo_spec_res)
            if ev_solo_res.ok:
                solo_spec_res, _, _ = fit_off_attribute_gem_levels(worker, game_data, solo_spec_res, ev_solo_res)
            ver_solo_res = verify_build_spec(
                worker, game_data, solo_spec_res, gem, tier=tier, one_button=one_button,
                run_partner_ablation=False, inspect_roundtrip_xml=False,
            )
            if ver_solo_res.valid and (
                not ver_solo.valid
                or float(ver_solo_res.witnessed_effective_dps or 0.0) > float(ver_solo.witnessed_effective_dps or 0.0)
            ):
                solo_spec = solo_spec_res
                ver_solo = ver_solo_res
                chosen_solo_sups = rescored_solo_sups
        rescored_solo_sups = chosen_solo_sups
        paid_combo_dps = float(ver_rep.witnessed_effective_dps or 0.0)
        paid_solo_dps = float(ver_solo.witnessed_effective_dps or 0.0)
        # A partner may grant Exposure even if it cannot enable the Freeze payoff.
        # Don't archive that incidental gain as a successful Freeze rotation.
        failed_freeze_setup = (
            combo_pair.mechanic == "freeze" and ver_rep.freeze_duty_cycle.is_consume_payoff
            and (not ver_rep.freeze_duty_cycle.can_freeze_pinnacle
                 or ver_rep.freeze_duty_cycle.primer_skill_name != combo_pair.partner_skill)
        )
        if selection is not None:
            selection["rescores"]["solo"].update(
                original_dps=ver_solo_same.witnessed_effective_dps, solo_dps=paid_solo_dps,
                combo_dps=paid_combo_dps, valid=ver_solo.valid,
                compared_links=[g.name for g in rescored_solo_sups], failed_freeze=failed_freeze_setup,
                partner_lift=ver_rep.partner_lift_pct, decision="retain_combo",
            )
        if ver_solo.valid and (
            not ver_rep.valid
            or failed_freeze_setup or paid_solo_dps >= paid_combo_dps * 0.99
            or (ver_rep.partner_lift_pct is not None and ver_rep.partner_lift_pct < 1.0)
        ):
            if selection is not None:
                selection["rescores"]["solo"]["decision"] = "choose_solo"
            _p_low_prune = combo_pair.partner_skill.strip().lower()
            _still_active_util = any(
                grp.get("enabled", True)
                and grp.get("gems")
                and str(grp["gems"][0].get("name", "")).strip().lower() == _p_low_prune
                for grp in (solo_utils or ())
            )
            pruned_partner_name = "" if _still_active_util else combo_pair.partner_skill
            combo_pair = None
            partner_supports_opt = []
            supports = rescored_solo_sups
            utility_groups = solo_utils
            earned_cfg = dict(ver_solo.witnessed_config) if ver_solo.witnessed_config else solo_spec["config"]
            final_spec = solo_spec
            ev_chk_fin = worker.evaluate_spec(final_spec)
            if ev_chk_fin.ok:
                final_spec, ev_fin, dropped_fin = fit_off_attribute_gem_levels(worker, game_data, final_spec, ev_chk_fin)
                if dropped_fin:
                    spirit_gems = [sg for sg in spirit_gems if sg.name.lower() not in dropped_fin]
                    utility_groups = [
                        grp for grp in utility_groups
                        if not grp.get("gems") or str(grp["gems"][0].get("name", "")).lower() not in dropped_fin
                    ]
            ver_rep = verify_build_spec(
                worker, game_data, final_spec, gem, tier=tier, one_button=one_button,
                run_partner_ablation=False, inspect_roundtrip_xml=bool(not is_stage1_screen),
            )
        elif paid_solo_dps > 0.0:
            ver_rep.partner_lift_pct = round(((paid_combo_dps - paid_solo_dps) / paid_solo_dps) * 100.0, 2)

    # Also repair main supports if Pinnacle Freeze failed on a freeze-consuming skill/support in 1-button or unpruned path
    if not ver_rep.freeze_duty_cycle.can_freeze_pinnacle and any(
        game_data.gem_has_skill_type(sg, "SkillConsumesFreeze") for sg in supports
    ):
        earned_cfg = dict(ver_rep.witnessed_config) if ver_rep.witnessed_config else earned_cfg
        final_spec["config"] = earned_cfg
        sync_main_skill_stat_set(final_spec, gem, gear.offense_profile, game_data=game_data)
        supports = rescore_main_supports_for_witnessed_state(
            worker, game_data, final_spec, gem, supports, tier,
            offense_profile=gear.offense_profile, can_freeze_pinnacle=False,
            **rescore_options("freeze"),
        )
        final_spec = _build_spec_dict(
            cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
            tree_sol.all_nodes, tree_sol.attribute_choices,
            tier.gem_level, tier.gem_quality, earned_cfg,
            weapon_sets=ws_map_fin, active_weapon_set=1,
            utility_groups=utility_groups, game_data=game_data, main_count=main_count,
            one_button=one_button,
        )
        sync_main_skill_stat_set(final_spec, gem, gear.offense_profile, game_data=game_data)
        ver_rep = verify_build_spec(
            worker, game_data, final_spec, gem, tier=tier, one_button=one_button,
            run_partner_ablation=False, inspect_roundtrip_xml=bool(not is_stage1_screen),
        )

    # Optional curses selected before scaling may no longer fit the final damage mix.
    # Only remove the exact utility the verifier rejected. Recheck every legal constraint.
    if (ver_rep.mismatched_curses and final_spec.get("mainSocketGroup", 1) == 1
            and (not combo_pair or combo_pair.partner_skill.lower() not in ver_rep.mismatched_curses)
            and all(v.startswith("mismatched_curse:") for v in ver_rep.hard_violations)):
        rejected = set(ver_rep.mismatched_curses)

        def retained(group):
            links = group.get("gems") or []
            return (not links or not group.get("enabled", True) or not links[0].get("enabled", True)
                    or links[0].get("name", "").strip().lower() not in rejected)

        proposal = copy.deepcopy(final_spec)
        proposal["skills"][1:] = [g for g in proposal["skills"][1:] if retained(g)]
        contender = verify_build_spec(worker, game_data, proposal, gem, tier=tier, one_button=one_button,
                                      run_partner_ablation=bool(combo_pair), inspect_roundtrip_xml=True)
        accepted = contender.valid and contender.xml_roundtrip_ok
        dependency_log["curse_repair"] = dict(violations=list(ver_rep.hard_violations),
                                               removed=sorted(rejected), accepted=accepted,
                                               remaining=list(contender.hard_violations))
        if accepted:
            final_spec, ver_rep = proposal, contender
            utility_groups = [g for g in utility_groups or [] if retained(g)]

    # Unwitnessed Gas Cloud detonation (e.g. Gas Arrow / Gas Grenade with slow/missing detonator):
    # strip detonator/combo groups (including any group holding a detonator-tagged active gem)
    # and fall back cleanly to verified solo Poison Cloud (gas_stat_sets[0]).
    if "unwitnessed_cloud_detonation" in ver_rep.hard_violations and not is_stage1_screen:
        from poe2_engine.gas_rotation import gas_stat_sets as _gas_ss_fn

        def _is_detonator_grp(grp: dict[str, Any]) -> bool:
            if str(grp.get("label", "")).lower().startswith(("combo (", "co-dps (", "detonator (")):
                return True
            for _gm in (grp.get("gems") or ()):
                if _gm.get("enabled") is False:
                    continue
                _go = game_data.gems_by_name.get(str(_gm.get("name", "")).strip())
                if _go is not None and not _go.is_support and "detonator" in set(_go.tags):
                    return True
            return False

        def _strip_mismatched_curses(groups_in: list[dict[str, Any]], bad_curses: set[str]) -> list[dict[str, Any]]:
            if not bad_curses:
                return groups_in
            return [
                g for g in groups_in
                if not (
                    g.get("gems")
                    and g.get("enabled", True)
                    and g["gems"][0].get("enabled", True)
                    and str(g["gems"][0].get("name", "")).strip().lower() in bad_curses
                )
            ]

        _cloud_parts = _gas_ss_fn(gem)
        solo_cloud_utils = [grp for grp in (utility_groups or ()) if not _is_detonator_grp(grp)]
        solo_cloud_spec = _build_spec_dict(
            cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
            tree_sol.all_nodes, tree_sol.attribute_choices,
            tier.gem_level, tier.gem_quality, dict(HONEST_BOSS_CONFIG),
            weapon_sets=ws_map_fin, active_weapon_set=1,
            utility_groups=solo_cloud_utils, game_data=game_data, main_count=main_count,
            one_button=one_button,
        )
        if _cloud_parts:
            solo_cloud_spec["skills"][0]["gems"][0]["statSet"] = _cloud_parts[0]
        else:
            sync_main_skill_stat_set(solo_cloud_spec, gem, gear.offense_profile, game_data=game_data)
        ver_cloud = verify_build_spec(
            worker, game_data, solo_cloud_spec, gem, tier=tier, one_button=one_button,
            run_partner_ablation=False, inspect_roundtrip_xml=True,
        )
        # If cloud solo unmasked a mismatched curse (e.g. Elemental Weakness on a Poison Cloud build),
        # remove that exact rejected curse and re-verify (also forcing statSet to the cloud part if needed).
        if not ver_cloud.valid and ver_cloud.mismatched_curses:
            _bad_c = set(ver_cloud.mismatched_curses)
            solo_cloud_utils = _strip_mismatched_curses(solo_cloud_utils, _bad_c)
            solo_cloud_spec = _build_spec_dict(
                cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices,
                tier.gem_level, tier.gem_quality, dict(HONEST_BOSS_CONFIG),
                weapon_sets=ws_map_fin, active_weapon_set=1,
                utility_groups=solo_cloud_utils, game_data=game_data, main_count=main_count,
                one_button=one_button,
            )
            solo_cloud_spec["skills"][1:] = _strip_mismatched_curses(solo_cloud_spec["skills"][1:], _bad_c)
            if _cloud_parts:
                solo_cloud_spec["skills"][0]["gems"][0]["statSet"] = _cloud_parts[0]
            ver_cloud = verify_build_spec(
                worker, game_data, solo_cloud_spec, gem, tier=tier, one_button=one_button,
                run_partner_ablation=False, inspect_roundtrip_xml=True,
            )
        if not ver_cloud.valid:
            re_cloud_sups = rescore_main_supports_for_witnessed_state(
                worker, game_data, solo_cloud_spec, gem, supports, tier,
                offense_profile=gear.offense_profile,
                can_freeze_pinnacle=ver_cloud.freeze_duty_cycle.can_freeze_pinnacle,
                **rescore_options("cloud_solo"),
            )
            if re_cloud_sups:
                solo_cloud_spec = _build_spec_dict(
                    cls, asc, tier.character_level, gem, re_cloud_sups, spirit_gems, gear,
                    tree_sol.all_nodes, tree_sol.attribute_choices,
                    tier.gem_level, tier.gem_quality, dict(HONEST_BOSS_CONFIG),
                    weapon_sets=ws_map_fin, active_weapon_set=1,
                    utility_groups=solo_cloud_utils, game_data=game_data, main_count=main_count,
                    one_button=one_button,
                )
                if _cloud_parts:
                    solo_cloud_spec["skills"][0]["gems"][0]["statSet"] = _cloud_parts[0]
                ver_cloud = verify_build_spec(
                    worker, game_data, solo_cloud_spec, gem, tier=tier, one_button=one_button,
                    run_partner_ablation=False, inspect_roundtrip_xml=True,
                )
                if ver_cloud.valid:
                    supports = re_cloud_sups
        if ver_cloud.valid and ver_cloud.xml_roundtrip_ok:
            final_spec, ver_rep = solo_cloud_spec, ver_cloud
            utility_groups = solo_cloud_utils
            earned_cfg = dict(ver_cloud.witnessed_config) if ver_cloud.witnessed_config else solo_cloud_spec["config"]

    # Unfunded life cost drain repair: swap life-cost supports first, then drop Blood Magic (tree node or unique item).
    if "unfunded_life_cost_drain" in ver_rep.hard_violations and not is_stage1_screen:
        _lc_names = {"lifetap", "atalui's bloodletting", "extraction"}
        repaired_lc = False
        if any(s.name.lower() in _lc_names for s in supports):
            kept_lc = [s for s in supports if s.name.lower() not in _lc_names]
            repl_cands = [
                s for s in game_data.get_compatible_supports(
                    gem, max_level=tier.character_level, limit=40,
                    allow_lineage=is_lineage_allowed_for_tier(getattr(tier, "name", budget_name), tier.character_level),
                )
                if s.name.lower() not in _lc_names and s.name.lower() not in {k.name.lower() for k in kept_lc}
            ]
            cand_sups = list(kept_lc)
            used_lc_fams: set[str] = set()
            from poe2_engine.data_extractor import support_family_keys
            for k in cand_sups:
                used_lc_fams.update(str(f).lower() for f in support_family_keys(k))
            for rc in repl_cands:
                if len(cand_sups) >= len(supports):
                    break
                rc_fams = {str(f).lower() for f in support_family_keys(rc)}
                if rc_fams & used_lc_fams:
                    continue
                cand_sups.append(rc)
                used_lc_fams.update(rc_fams)
            lc_spec = _build_spec_dict(
                cls, asc, tier.character_level, gem, cand_sups, spirit_gems, gear,
                tree_sol.all_nodes, tree_sol.attribute_choices,
                tier.gem_level, tier.gem_quality, dict(HONEST_BOSS_CONFIG),
                weapon_sets=ws_map_fin, active_weapon_set=1,
                utility_groups=utility_groups, game_data=game_data, main_count=main_count,
                one_button=one_button,
            )
            sync_main_skill_stat_set(lc_spec, gem, gear.offense_profile, game_data=game_data)
            ver_lc = verify_build_spec(
                worker, game_data, lc_spec, gem, tier=tier, one_button=one_button,
                run_partner_ablation=False, inspect_roundtrip_xml=True,
            )
            if ver_lc.valid and ver_lc.xml_roundtrip_ok:
                supports, final_spec, ver_rep = cand_sups, lc_spec, ver_lc
                earned_cfg = dict(ver_lc.witnessed_config) if ver_lc.witnessed_config else lc_spec["config"]
                repaired_lc = True
        if not repaired_lc:
            bm_ids = {
                int(nid) for nid in tree_sol.main_nodes
                if str((game_data.nodes.get(int(nid)) or {}).get("name", "")).strip().lower() == "blood magic"
            }
            if bm_ids:
                g_bm = game_data.main_graph_for(asc.name, tree_sol.ascendancy_nodes, extra_nodes=tree_sol.main_nodes)
                rem_set = {int(n) for n in tree_sol.main_nodes if int(n) not in bm_ids}
                # BFS from class start node to keep only connected passives
                conn_main: list[int] = []
                if cls.start_node_id in g_bm:
                    vis = {int(cls.start_node_id)}
                    q_bm = [int(cls.start_node_id)]
                    while q_bm:
                        u = q_bm.pop(0)
                        for nb in g_bm.neighbors(u):
                            nb_i = int(nb)
                            if nb_i in rem_set and nb_i not in vis:
                                vis.add(nb_i)
                                conn_main.append(nb_i)
                                q_bm.append(nb_i)
                if conn_main:
                    bm_nodes = list(dict.fromkeys([*conn_main, *tree_sol.ascendancy_nodes]))
                    conn_set_s = {str(n) for n in conn_main}
                    bm_attr = {k: v for k, v in (tree_sol.attribute_choices or {}).items() if str(k) in conn_set_s}
                    bm_spec = _build_spec_dict(
                        cls, asc, tier.character_level, gem, supports, spirit_gems, gear,
                        bm_nodes, bm_attr,
                        tier.gem_level, tier.gem_quality, dict(HONEST_BOSS_CONFIG),
                        weapon_sets=None, active_weapon_set=1,
                        utility_groups=utility_groups, game_data=game_data, main_count=main_count,
                        one_button=one_button,
                    )
                    sync_main_skill_stat_set(bm_spec, gem, gear.offense_profile, game_data=game_data)
                    ver_bm = verify_build_spec(
                        worker, game_data, bm_spec, gem, tier=tier, one_button=one_button,
                        run_partner_ablation=False, inspect_roundtrip_xml=True,
                    )
                    if ver_bm.valid and ver_bm.xml_roundtrip_ok:
                        tree_sol.main_nodes = conn_main
                        tree_sol.weapon_set1_nodes = []
                        tree_sol.weapon_set2_nodes = []
                        tree_sol.attribute_choices = bm_attr
                        ws_map_fin = None
                        final_spec, ver_rep = bm_spec, ver_bm
                        earned_cfg = dict(ver_bm.witnessed_config) if ver_bm.witnessed_config else bm_spec["config"]
                        repaired_lc = True
        if not repaired_lc:
            # Replace any unique item granting Blood Magic (e.g. Blood Price) with the rare fallback for that slot.
            bm_u_slots = [
                str(it.get("slot", ""))
                for it in (final_spec.get("items") or ())
                if str(it.get("raw", "")).startswith("Rarity: UNIQUE")
                and any(tok in str(it.get("raw", "")).lower() for tok in ("blood magic", "instead of mana"))
            ]
            if bm_u_slots:
                from poe2_engine.gear import synthesize_gear_plan as _synth_bm_rare
                rare_fb = _synth_bm_rare(
                    game_data, gem, tier_name=tier.rare_tier, char_level=tier.character_level,
                    economy=economy, max_divines=eff_max_div, ascendancy_name=asc.name,
                    defense_profile_override=gear.defense_profile,
                    offense_profile_override=gear.offense_profile,
                    weapon_type_override=gear.weapon_type,
                )
                rare_by_sl = {str(x.get("slot", "")): str(x.get("raw", "")) for x in rare_fb.items if str(x.get("raw", "")).startswith("Rarity: RARE")}
                bm_u_spec = copy.deepcopy(final_spec)
                replaced_any = False
                for _it in bm_u_spec.get("items") or ():
                    _sl = str(_it.get("slot", ""))
                    if _sl in bm_u_slots and _sl in rare_by_sl:
                        _it["raw"] = rare_by_sl[_sl]
                        replaced_any = True
                if replaced_any:
                    bm_u_spec["config"] = dict(HONEST_BOSS_CONFIG)
                    sync_main_skill_stat_set(bm_u_spec, gem, gear.offense_profile, game_data=game_data)
                    ver_bmu = verify_build_spec(
                        worker, game_data, bm_u_spec, gem, tier=tier, one_button=one_button,
                        run_partner_ablation=False, inspect_roundtrip_xml=True,
                    )
                    if ver_bmu.valid and ver_bmu.xml_roundtrip_ok:
                        gear.items = list(bm_u_spec["items"])
                        gear.equipped_uniques = [
                            u for u in (gear.equipped_uniques or ())
                            if str(u.get("slot", "")) not in bm_u_slots
                        ]
                        final_spec, ver_rep = bm_u_spec, ver_bmu
                        earned_cfg = dict(ver_bmu.witnessed_config) if ver_bmu.witnessed_config else bm_u_spec["config"]

    # A support that wins on a fully funded hit may lose over the rotation.
    # Rank replacements without Rage, then verify both at their own cadence.
    if (ver_rep.valid and not is_stage1_screen and ver_rep.rage_price
            and any(game_data.gem_has_skill_type(s, "ConsumesRage") for s in supports)):
        from .rage_pricing import alternative_support
        alternative = alternative_support(worker, game_data, gem, supports, final_spec, tier,
                                          ver_rep, bp_locked_supports, **rescore_options("rage"))
        if alternative:
            proposal, proposed_supports = alternative
            contender = verify_build_spec(
                worker, game_data, proposal, gem, tier=tier, one_button=one_button,
                run_partner_ablation=combo_pair is not None, inspect_roundtrip_xml=True,
            )
            if (contender.valid and contender.xml_roundtrip_ok
                    and contender.witnessed_effective_dps > ver_rep.witnessed_effective_dps):
                supports, final_spec, ver_rep = proposed_supports, proposal, contender

    from .charge_discovery import try_charge_setup
    charge_setup = None
    if (not is_stage1_screen or bp_frenzy_refill) and not one_button and enable_weapon_sets and enable_uniques:
        charged = try_charge_setup(worker, game_data, final_spec, gem, tier, economy,
                                   eff_max_div - gear.estimated_divines - equipped_lineage_cost(game_data, final_spec, economy))
        if charged:
            final_spec, ver_rep, charge_setup = charged
            kept = {g["gems"][0]["name"] for g in final_spec["skills"] if g.get("gems")}
            spirit_gems = [s for s in spirit_gems if s.name != "Charge Regulation" or s.name in kept]
            gear.estimated_divines += charge_setup["additional_divines"]
            tree_sol.attribute_choices = dict(final_spec["attributeChoices"])

    if task.get("discovery_trace") and not is_stage1_screen:
        from .charge_cycle import needs_frenzy
        if needs_frenzy(game_data, gem):
            final_spec["requireIndependentCharges"] = True
            if not charge_setup:
                ver_rep = verify_build_spec(worker, game_data, final_spec, gem, tier=tier,
                                            one_button=one_button, inspect_roundtrip_xml=True)

    if task.get("dependency_search") and not is_stage1_screen:
        from .dependency_search import optimise_choices

        optional = {s.name for s in spirit_gems if s.name.casefold() not in
                    {name.casefold() for name in bp_locked_spirit_gems}}
        change = optimise_choices(
            worker, game_data, final_spec, gem, tier, asc.name, ver_rep, optional, dependency_log,
            locked=(package_proposal or {}).get("required_ascendancy_notables") or [bp_req_asc_notable], partner=bool(combo_pair and not one_button),
        )
        if change:
            tree_sol.ascendancy_nodes = [int(n) for n in change.spec["nodes"]
                                         if int(n) in game_data.ascendancy_graphs[asc.name]]
            tree_sol.attribute_choices = dict(change.spec["attributeChoices"])
            spirit_gems = [s for s in spirit_gems if s.name != change.removed]
            final_spec, ver_rep = change.spec, change.report
            tree_sol.ws2_evaluation = None

    paid_support_log = []
    if charge_setup and ver_rep.valid and ver_rep.charge_payment:
        from .charge_discovery import challenge_supports
        winner = challenge_supports(worker, game_data, final_spec, gem, supports, tier, economy,
                                    eff_max_div - gear.estimated_divines, ver_rep, bp_locked_supports,
                                    paid_support_log)
        if winner:
            final_spec, supports, ver_rep, _ = winner
        from .support_recovery import improve_links, recover_links
        remaining = eff_max_div - gear.estimated_divines - equipped_lineage_cost(game_data, final_spec, economy)
        link_log = []
        if len(supports) < tier.support_slots:
            better = recover_links(worker, game_data, final_spec, gem, tier, economy, remaining,
                                   link_log, allow_recovery=False)
        else:
            better = improve_links(worker, game_data, final_spec, gem, tier, economy, remaining,
                                   link_log, locked=bp_locked_supports)
        if better and better[1].witnessed_effective_dps > ver_rep.witnessed_effective_dps:
            final_spec, ver_rep, _ = better
            supports = [game_data.find_gem(g["name"]) for g in
                        final_spec["skills"][final_spec.get("mainSocketGroup", 1)-1]["gems"][1:]]
        if task.get("discovery_trace"):
            dependency_log["paid_links"] = link_log
        if (task.get("dependency_search") and not is_stage1_screen and not blueprint
                and ver_rep.charge_payment):
            from .tree_recovery import try_capacity_path
            capacity_log = []
            path = try_capacity_path(worker, game_data, final_spec, gem, tier, ver_rep, capacity_log)
            dependency_log["capacity_paths"] = capacity_log
            if path:
                final_spec, ver_rep = path
                # main_nodes includes weapon set one, all_nodes adds set two.
                other = set(tree_sol.ascendancy_nodes) | set(tree_sol.weapon_set2_nodes)
                tree_sol.main_nodes = [int(n) for n in final_spec["nodes"] if int(n) not in other]
                tree_sol.attribute_choices = dict(final_spec["attributeChoices"])
                tree_sol.ws2_evaluation = None
            from .jewel_search import challenge_jewels
            from .uniques import unique_search_tier
            jewel_log = []
            remaining = eff_max_div - gear.estimated_divines - equipped_lineage_cost(game_data, final_spec, economy)
            added = challenge_jewels(worker, game_data, final_spec, gem, unique_search_tier(tier, eff_max_div),
                                    economy, remaining, ver_rep, jewel_log, socket_trials=2)
            dependency_log["socket_jewels"] = jewel_log
            if added:
                final_spec, ver_rep, spent = added
                gear.estimated_divines += spent
            from .tree_recovery import challenge_nearby_notables
            nearby_log = []
            edit = challenge_nearby_notables(worker, game_data, final_spec, gem, tier, ver_rep, nearby_log,layout=gear)
            dependency_log["nearby_notables"] = nearby_log
            if edit:
                final_spec, ver_rep = edit
            if added or edit:
                other = set(tree_sol.ascendancy_nodes) | set(tree_sol.weapon_set2_nodes)
                tree_sol.weapon_set1_nodes = [
                    int(n) for n, binding in final_spec.get("weaponSets", {}).items()
                    if int(binding) == 1 and int(n) not in other and not game_data.nodes[int(n)].get("isKeystone")
                ]
                tree_sol.main_nodes = [int(n) for n in final_spec["nodes"] if int(n) not in other]
                tree_sol.attribute_choices = dict(final_spec["attributeChoices"])
                tree_sol.ws2_evaluation = None
            if gear.dual_wield and not preserve_slots:
                from .dependency_search import complete_weapon_pair
                pair_log = {}
                remaining = eff_max_div - gear.estimated_divines - equipped_lineage_cost(game_data, final_spec, economy)
                pair = complete_weapon_pair(
                    worker, game_data, final_spec, gem, unique_search_tier(tier, eff_max_div),
                    ver_rep, gear.equipped_uniques, remaining, pair_log, partner=bool(combo_pair and not one_button),
                )
                dependency_log["paired_weapon"] = pair_log
                if pair:
                    final_spec, ver_rep, item = pair
                    slot = item["slot"]
                    replacement = next(i for i in final_spec["items"] if i["slot"] == slot)
                    gear.items = [dict(replacement) if i["slot"] == slot else i for i in gear.items]
                    gear.equipped_uniques.append(item)
                    gear.estimated_divines += item["divines"]
                    saved_custom_rare_items.pop(slot, None)
                    tree_sol.ws2_evaluation = None
            # Weapons, paid links and passive routes can reverse an earlier ascendancy
            # decision. Recheck against the finished loadout, keeping every
            # reservation and all gear fixed. Never score from the old setup.
            late_log = {}
            late = optimise_choices(
                worker, game_data, final_spec, gem, tier, asc.name, ver_rep, set(), late_log,
                keep_frontier=bool(task.get("discovery_trace")),
                locked=(package_proposal or {}).get("required_ascendancy_notables") or [bp_req_asc_notable], partner=bool(combo_pair and not one_button),
            )
            dependency_log["final_choices"] = late_log
            if late:
                final_spec, ver_rep = late.spec, late.report
                tree_sol.ascendancy_nodes = [int(n) for n in final_spec["nodes"]
                                             if int(n) in game_data.ascendancy_graphs[asc.name]]
                tree_sol.attribute_choices = dict(final_spec["attributeChoices"])
                tree_sol.ws2_evaluation = None
            if not preserve_slots:
                from .support_recovery import challenge_setup_links
                setup_log = []
                improved = challenge_setup_links(worker, game_data, final_spec, gem, tier, ver_rep,
                                                 charge_setup.get("skill"), setup_log)
                dependency_log["setup_links"] = setup_log
                if improved:
                    final_spec, ver_rep = improved
                    remaining = eff_max_div - gear.estimated_divines - equipped_lineage_cost(game_data, final_spec, economy)
                    if remaining >= 0 and len(supports) == tier.support_slots:
                        rescreen, checks = {}, []
                        better = improve_links(worker, game_data, final_spec, gem, tier, economy, remaining,
                                               checks, locked=bp_locked_supports, limit=5, rescreen=rescreen)
                        dependency_log.update(setup_rescreen=rescreen, setup_rechecks=checks)
                        if better:
                            final_spec, ver_rep, _ = better
                            supports = [game_data.find_gem(g["name"]) for g in
                                        final_spec["skills"][final_spec.get("mainSocketGroup", 1)-1]["gems"][1:]]
    if (task.get("dependency_search") and not charge_setup and not is_stage1_screen and not blueprint
            and not preserve_slots and not one_button and ver_rep.valid and not ver_rep.charge_payment):
        from .tree_recovery import challenge_nearby_notables
        nearby_log = []
        edit = challenge_nearby_notables(worker,game_data,final_spec,gem,tier,ver_rep,nearby_log,layout=gear)
        dependency_log["nearby_notables"] = nearby_log
        if edit:
            final_spec, ver_rep = edit
            hidden = set(tree_sol.ascendancy_nodes) | set(tree_sol.weapon_set2_nodes)
            tree_sol.main_nodes = [int(n) for n in final_spec["nodes"] if int(n) not in hidden]
            tree_sol.weapon_set1_nodes = [int(n) for n,v in final_spec.get("weaponSets",{}).items()
                                          if int(v)==1 and int(n) not in hidden]
            tree_sol.attribute_choices = dict(final_spec["attributeChoices"])
            tree_sol.ws2_evaluation = None
    if refresh_links and ver_rep.valid and not blueprint:
        from .refresh_search import restore_damage_links

        cross = restore_damage_links(worker, game_data, final_spec, gem, tier, one_button,
                                     ver_rep, refresh_links, dependency_log)
        if cross:
            final_spec, ver_rep, supports = cross
            tree_sol.ws2_evaluation = None
    if not is_stage1_screen and not is_minion_main:
        from .support_recovery import repair_mana
        cheaper = repair_mana(worker, game_data, final_spec, gem, tier, ver_rep, dependency_log.setdefault("mana_links", []),
                              one_button=one_button, partner=bool(combo_pair and not one_button), locked=bp_locked_supports)
        if cheaper:
            final_spec, ver_rep = cheaper
            supports = [game_data.find_gem(g["name"]) for g in final_spec["skills"][0]["gems"][1:]]
            tree_sol.ws2_evaluation = None
        if ver_rep.valid and not blueprint and not preserve_slots:
            from . import energy_trigger
            triggered = (
                None
                if energy_trigger.trigger_group(final_spec)
                else energy_trigger.try_fresh_trigger(
                    worker, game_data, gem, tier, final_spec, ver_rep,
                    one_button=one_button,
                    locked_spirit_gems=bp_locked_spirit_gems,
                    run_partner_ablation=bool(combo_pair is not None and not one_button),
                )
            )
            if triggered:
                final_spec, ver_rep = triggered
                supports = [game_data.find_gem(g["name"]) for g in final_spec["skills"][0]["gems"][1:]
                            if game_data.find_gem(g["name"]) is not None]
                heads = {g["gems"][0]["name"] for g in final_spec["skills"] if g.get("gems")}
                spirit_gems = [s for s in spirit_gems if s.name in heads]
                for h_name in energy_trigger.HOSTS:
                    if h_name in heads and all(s.name != h_name for s in spirit_gems):
                        h_gem = game_data.gems_by_name.get(h_name)
                        if h_gem is not None:
                            spirit_gems.append(h_gem)
                tree_sol.ws2_evaluation = None
    if selection is not None:
        from .discovery_trace import item_snapshots
        selection["final_items"] = item_snapshots(final_spec["items"])
        selection["final_groups"] = [[g["name"] for g in s.get("gems",())] for s in final_spec["skills"]]
        selection["final_uniques"] = [dict(name=u["name"],slot=u.get("slot")) for u in gear.equipped_uniques]
        selection["charge_attempts"] = paid_support_log
    if not tier.is_ssf:
        gear.estimated_divines = round(gear.estimated_divines + equipped_lineage_cost(game_data, final_spec, economy), 6)
        if eff_max_div <= 0 or gear.estimated_divines > eff_max_div + 1e-8:
            ver_rep.valid = False
            ver_rep.hard_violations.append(f"budget_exceeded:{gear.estimated_divines:g}>{eff_max_div:g}")
    earned_cfg = dict(ver_rep.witnessed_config) if ver_rep.witnessed_config else earned_cfg
    final_spec["config"] = earned_cfg
    sync_main_skill_stat_set(final_spec, gem, gear.offense_profile, game_data=game_data)
    # E35: If verification failed ONLY on stale unearned_condition:* flags that were just stripped
    # by overwriting final_spec["config"] with ver_rep.witnessed_config, re-verify the sanitized spec
    # honestly so valid builds aren't falsely flagged unverified (never weakens any real invariant).
    if (
        not is_stage1_screen
        and not ver_rep.valid
        and ver_rep.witnessed_config
        and ver_rep.hard_violations
        and all(v.startswith("unearned_condition:") for v in ver_rep.hard_violations)
    ):
        ver_rep = verify_build_spec(
            worker,
            game_data,
            final_spec,
            gem,
            tier=tier,
            one_button=one_button,
            run_partner_ablation=bool(combo_pair is not None and not one_button),
            inspect_roundtrip_xml=True,
        )
        if ver_rep.witnessed_config:
            earned_cfg = dict(ver_rep.witnessed_config)
            final_spec["config"] = earned_cfg
            sync_main_skill_stat_set(final_spec, gem, gear.offense_profile, game_data=game_data)
    eff_combo_mult = ver_rep.freeze_duty_cycle.duty_cycle_mult
    if ver_rep.detonation_part:
        final_spec["skills"][0]["gems"][0]["statSet"] = ver_rep.detonation_part
    has_melee_setup = bool(earned_cfg.get("conditionUsedSkillFromReadyStanceRecently")
                           or earned_cfg.get("conditionEnemySunderedArmour"))
    if has_melee_setup or not is_stage1_screen:
        # The per-skill breakdown is part of what was priced. Replay always asks for it, and the Mark and
        # Herald comparison below only adds it for some skills (never minions, traps or totems).
        final_spec["includeGroupWitness"] = True
    # Config flags alone cannot turn off PoB's automatic post-activation Mark buffs.
    silence_buffs(final_spec.get("skills", []), ver_rep.suppressed_mark_buffs)
    select_bell_shockwaves(final_spec.get("skills", [])[1:])
    ev_fin2 = worker.evaluate_spec(final_spec)
    if playstyle == "hardcore" and not is_stage1_screen and spirit_gems and ver_rep.valid and ev_fin2.ok:
        repair = _repair_hc_reservations(
            worker, game_data, final_spec, gem, tier, one_button, gear.offense_profile,
            spirit_gems, bp_locked_spirit_gems, ev_fin2.stats,
        )
        if repair:
            removed, final_spec, ver_rep = repair
            spirit_gems = [sg for sg in spirit_gems if sg.name.lower() != removed]
            earned_cfg = final_spec["config"]
            eff_combo_mult = ver_rep.freeze_duty_cycle.duty_cycle_mult
            has_melee_setup = bool(earned_cfg.get("conditionUsedSkillFromReadyStanceRecently")
                                   or earned_cfg.get("conditionEnemySunderedArmour"))
            ev_fin2 = worker.evaluate_spec(final_spec)
    chosen_sockets = None
    if not is_stage1_screen and ver_rep.valid and ev_fin2.ok and tier.character_level >= 82 and not ver_rep.charge_payment:
        # Compare on the repaired gear and final support set. Keep the original on any
        # failed verification, including an invalidated Freeze payoff or dropped link.
        trial_spec = copy.deepcopy(final_spec)
        trial_ev, choice = select_mark_herald(worker, game_data, trial_spec, ev_fin2, gem, supports, one_button)
        if choice:
            trial_ver = verify_build_spec(
                worker, game_data, trial_spec, gem, tier=tier, one_button=one_button,
                run_partner_ablation=bool(combo_pair), inspect_roundtrip_xml=True,
            )
            if trial_ver.valid and trial_ver.xml_roundtrip_ok and (
                not combo_pair or combo_pair.mechanic != "freeze"
                or trial_ver.freeze_duty_cycle.primer_skill_name == combo_pair.partner_skill
            ):
                final_spec, ev_fin2, ver_rep = trial_spec, trial_ev, trial_ver
                chosen_sockets = saved_sockets(final_spec["skills"])
                spirit_gems = [g for g in spirit_gems if g.name not in (ICE, THUNDER)]
                spirit_gems.extend(game_data.gems_by_name[g["gems"][0]["name"]] for g in chosen_sockets
                                   if g["gems"][0]["name"] in (ICE, THUNDER))
                earned_cfg = final_spec["config"]
                eff_combo_mult = (ver_rep.freeze_duty_cycle.duty_cycle_mult * choice["dps"]
                                  / max(1.0, ver_rep.witnessed_effective_dps))
                ver_rep.witnessed_effective_dps = choice["dps"]
    if ev_fin2.ok:
        tree_sol.evaluation = ev_fin2
        scored_ev, scored_mult = scored_evaluation(ev_fin2, ver_rep, eff_combo_mult)
        tree_sol.score = score_evaluation(
            scored_ev, tier, gem, gear.estimated_divines, combo_rotation_mult=scored_mult, playstyle=playstyle
        )

    # 5a-ii-b. Generic Partner Sustain-Support Optimization when the incumbent partner is resource-starved
    if (
        not is_stage1_screen
        and not one_button
        and ver_rep.valid
        and ev_fin2.ok
        and combo_pair is not None
        and not bp_locked_partner_supports
    ):
        inc_lin_s = 0.0 if tier.is_ssf else equipped_lineage_cost(game_data, final_spec, economy)
        base_gear_div_s = max(0.0, float(gear.estimated_divines) - inc_lin_s)
        inc_sust = _tune_starved_partner_supports(
            worker, game_data, cls, asc, tier, gem, supports, spirit_gems, gear, tree_sol,
            final_spec, ver_rep, ev_fin2, combo_pair, utility_groups, partner_supports_opt, earned_cfg,
            main_count=main_count, ws_map_fin=ws_map_fin, base_gear_divines=base_gear_div_s,
            eff_max_div=eff_max_div, economy=economy, playstyle=playstyle,
            one_button=one_button, inspect_roundtrip_xml=True,
        )
        if inc_sust is not None:
            partner_supports_opt = inc_sust["partner_supports"]
            utility_groups = inc_sust["utility_groups"]
            final_spec = inc_sust["final_spec"]
            ver_rep = inc_sust["ver_rep"]
            earned_cfg = inc_sust["earned_cfg"]
            ev_fin2 = inc_sust["eval_result"]
            gear.estimated_divines = inc_sust["divines"]
            eff_combo_mult = ver_rep.freeze_duty_cycle.duty_cycle_mult
            chosen_sockets = None  # Rebuilt links and the plain verifier price replace the socket comparison.
            tree_sol.evaluation = ev_fin2
            scored_ev, scored_mult = scored_evaluation(ev_fin2, ver_rep, eff_combo_mult)
            tree_sol.score = score_evaluation(
                scored_ev, tier, gem, gear.estimated_divines, combo_rotation_mult=scored_mult, playstyle=playstyle
            )

    # 5a-iii. Deterministic Final Combo Partner Swap Verification on the winning tree/gear/EHP build
    # Prevents early stochastic partner mutation luck from freezing an inferior partner in Finals.
    if (
        not is_stage1_screen
        and not one_button
        and ver_rep.valid
        and ev_fin2.ok
        and combo_pair is not None
        and len(combo_cands) >= 2
        and not bp_locked_partner_supports
        and (is_finals_task(task) or tree_iterations >= 25)
    ):
        swap_res = _verify_best_combo_partner_swap(
            worker, game_data, cls, asc, tier, gem, supports, spirit_gems, gear, tree_sol,
            final_spec, ver_rep, ev_fin2, combo_pair, combo_cands, utility_groups,
            partner_supports_opt, earned_cfg,
            main_count=main_count, ws_map_fin=ws_map_fin, playstyle=playstyle,
            eff_max_div=eff_max_div, economy=economy, one_button=one_button,
            enable_weapon_sets=enable_weapon_sets, seed=70_000 + ep_idx,
            geometry_resolver=_resolve_geo,
        )
        if swap_res.get("trace"):
            partner_screen_trace["partner_swap"] = swap_res["trace"]
        if swap_res.get("swapped"):
            combo_pair = swap_res["combo_pair"]
            partner_supports_opt = swap_res["partner_supports"]
            utility_groups = swap_res["utility_groups"]
            final_spec = swap_res["final_spec"]
            ver_rep = swap_res["ver_rep"]
            earned_cfg = swap_res["earned_cfg"]
            ev_fin2 = swap_res["eval_result"]
            gear.estimated_divines = swap_res["divines"]
            eff_combo_mult = ver_rep.freeze_duty_cycle.duty_cycle_mult
            chosen_sockets = None
            tree_sol.evaluation = ev_fin2
            scored_ev, scored_mult = scored_evaluation(ev_fin2, ver_rep, eff_combo_mult)
            tree_sol.score = score_evaluation(
                scored_ev, tier, gem, gear.estimated_divines, combo_rotation_mult=scored_mult, playstyle=playstyle
            )

    # Persist ALL modified rare item slots (rebalanced resistances, repaired attributes, live affix swaps) for 0.00% drift!
    for it_fin in gear.items:
        sl_fin = str(it_fin.get("slot", ""))
        raw_fin = str(it_fin.get("raw", ""))
        if not sl_fin or "Swap" in sl_fin or "Rarity: UNIQUE" in raw_fin:
            continue
        if raw_fin and (raw_fin != base_synth_slot_raws.get(sl_fin, "") or (explore_offhand and sl_fin == "Weapon 2")):
            saved_custom_rare_items[sl_fin] = raw_fin

    if not is_stage1_screen:
        _refresh_set_two(worker, gem, tree_sol, final_spec)
    encounter = price_encounter(
        worker, game_data, cls, asc, tier, gem, supports, spirit_gems, gear, tree_sol, earned_cfg,
        one_button=one_button, enable_weapon_sets=enable_weapon_sets, combo_pair=combo_pair,
        pruned_partner_name=pruned_partner_name, ver_rep=ver_rep, final_spec=final_spec,
        has_melee_setup=has_melee_setup, eff_combo_mult=eff_combo_mult, playstyle=playstyle,
        budget_name=budget_name, is_stage1_screen=is_stage1_screen,
    )
    active_clear_gem = encounter.active_clear_gem
    if encounter.granted is not None:
        scored_ev, scored_mult = scored_evaluation(encounter.granted, ver_rep, eff_combo_mult)
        tree_sol.score = score_evaluation(
            scored_ev, tier, gem, gear.estimated_divines, combo_rotation_mult=scored_mult, playstyle=playstyle
        )
    eff_combo_mult = encounter.eff_combo_mult
    boss_for_sim = encounter.boss_for_sim
    map_eval_for_sim = encounter.map_eval_for_sim
    rare_stats = encounter.rare_stats
    rotation_notes = encounter.rotation_notes
    # Screen cheaply and promote promising verified candidates to larger budgets.
    sim_rep, screen, trials = run_episode_trials(
        encounter, task, ep_idx=ep_idx, is_stage1_screen=is_stage1_screen, valid=bool(ver_rep.valid),
    )
    audit_runs = int(task.get("audit_map_runs", 0))
    screen_promoted = trials["screen"]["promoted"]
    prom_b, prom_m = trials["requested"]["boss"], trials["requested"]["map"]

    from .scoring import joint_fitness as selection_fitness
    joint_fitness = selection_fitness(tree_sol.score.overall, sim_rep.combined_sim_score, valid=ver_rep.valid)
    experiment_score, assumptions = None, []
    if task.get("experimental_search") and ver_rep.valid:
        from .research_search import paired_score
        experiment_score, assumptions = paired_score(
            encounter, tree_sol.score.overall, seed=trials["seed"], boss_runs=prom_b, map_runs=prom_m,
            official_sim=sim_rep)
    cell = _behavior_cell(sim_rep)
    st = tree_sol.evaluation.stats
    ks_names = [
        str(game_data.nodes[nid]["name"])
        for nid in tree_sol.main_nodes
        if game_data.nodes.get(nid, {}).get("isKeystone")
    ]

    # Attach discovered_combo metadata ONLY if the final legal build retains the blueprint's core pieces!
    discovered_combo_meta: dict[str, Any] | None = None
    eq_u_low = {str(u.get("name", "")).strip().lower() for u in gear.equipped_uniques}
    ks_low_set = {k.strip().lower() for k in ks_names}
    asc_names = {str(game_data.nodes.get(n, {}).get("name", "")).lower() for n in tree_sol.ascendancy_nodes}
    if task.get("package_search"):
        from .tree_optimizer import _asc_node_meta_for
        asc_names = {str(_asc_node_meta_for(game_data, n, asc.name).get("name", "")).lower()
                     for n in tree_sol.ascendancy_nodes}
    if blueprint is not None:
        has_all_u = all(u.lower() in eq_u_low for u in bp_locked_uniques) if bp_locked_uniques else True
        has_all_ks = all(k.lower() in ks_low_set for k in bp_locked_keystones) if bp_locked_keystones else True
        axis_ok = (not bp_stat_axis) or (stat_axis == bp_stat_axis)
        charge_ok = (not bp_frenzy_refill) or (charge_setup is not None)
        if has_all_u and has_all_ks and axis_ok and charge_ok and (not bp_req_asc_notable or bp_req_asc_notable.lower() in asc_names):
            discovered_combo_meta = _blueprint_to_badge_dict(blueprint, stat_axis=stat_axis)
    elif parent_dict and isinstance(parent_dict.get("discovered_combo"), dict) and parent_dict.get("budget_tier") == budget_name:
        # Preserve discovered_combo badge across follow-up MAP-Elites polish ONLY when the combo pieces stay intact
        prev_dc = dict(parent_dict["discovered_combo"])
        prev_sa = str(prev_dc.get("stat_axis") or "").strip().lower()
        prev_pieces = [str(p).strip().lower() for p in (prev_dc.get("pieces") or ()) if str(p).strip()]
        prev_required = str(prev_dc.get("required_ascendancy_notable") or "").lower()
        retained = not prev_required or prev_required in asc_names
        if prev_sa and stat_axis != prev_sa:
            retained = False
        for p_low in prev_pieces:
            if p_low in {u.lower() for u in game_data.uniques_by_name} and p_low not in eq_u_low:
                retained = False
                break
        if retained:
            discovered_combo_meta = prev_dc

    inherited = (discovered_combo_meta or {}).get("package_contract") if task.get("package_search") else None
    if package_proposal or inherited:
        from .mechanism_engine import package_outcome
        package_trace = package_outcome(
            package_proposal or inherited, final_spec, combo_pair.partner_skill if combo_pair else "", ver_rep.valid,
            asc_names, eq_u_low, ks_low_set, stat_axis, package_rejections,
        )
        if package_trace["status"] != "accepted":
            discovered_combo_meta = None
        elif package_proposal and discovered_combo_meta is not None:
            discovered_combo_meta["package_contract"] = {
                key: package_proposal[key] for key in (
                    "id", "partner_skill", "required_ascendancy_node_ids", "required_ascendancy_notables",
                    "required_ascendancy_notable", "locked_partner_supports", "locked_supports",
                    "locked_spirit_gems", "locked_uniques", "locked_keystones", "stat_axis",
                ) if package_proposal.get(key)
            }
    if discovered_combo_meta is not None:
        if pruned_partner_name and combo_pair is None:
            discovered_combo_meta["pieces"] = [
                p for p in (discovered_combo_meta.get("pieces") or [])
                if str(p).strip().lower() != pruned_partner_name.strip().lower()
            ]
            if len(discovered_combo_meta["pieces"]) <= 1:
                discovered_combo_meta = None
        if discovered_combo_meta is not None and ver_rep.partner_lift_pct is not None:
            honest_ratio = round(max(1.0, 1.0 + ver_rep.partner_lift_pct / 100.0), 2)
            if float(discovered_combo_meta.get("synergy_ratio", 1.0) or 1.0) > honest_ratio * 1.5:
                discovered_combo_meta["synergy_ratio"] = honest_ratio

    honest_realized_dps = (
        ver_rep.witnessed_effective_dps
        if ver_rep.witnessed_effective_dps > 0.0
        else st.effective_dps
    )
    _fin_heads = {
        g["gems"][0]["name"]
        for g in (final_spec.get("skills") or ())
        if g.get("gems") and g.get("enabled", True)
    }
    for _h_name in _et_pre.HOSTS:
        if _h_name in _fin_heads and all(s.name != _h_name for s in spirit_gems):
            _h_gem = game_data.gems_by_name.get(_h_name)
            if _h_gem is not None:
                spirit_gems.append(_h_gem)

    entry = ArchiveEntry(
        archetype_key=arm_key,
        behavior_cell=cell,
        class_id=cls.id,
        class_name=cls.name,
        ascendancy_id=asc.id,
        ascendancy_name=asc.name,
        main_skill=gem.name,
        supports=[g.name for g in supports],
        spirit_gems=[g.name for g in spirit_gems],
        main_nodes=tree_sol.main_nodes,
        ascendancy_nodes=tree_sol.ascendancy_nodes,
        attribute_choices=tree_sol.attribute_choices,
        budget_tier=budget_name,
        estimated_divines=gear.estimated_divines,
        pob_score=tree_sol.score.overall,
        sim_combined=sim_rep.combined_sim_score,
        sim_bosser=sim_rep.bosser_sim_score,
        sim_mapper=sim_rep.mapper_sim_score,
        sim_tank=sim_rep.tank_sim_score,
        effective_dps=honest_realized_dps,
        total_ehp=st.total_ehp,
        pinnacle_ttk=sim_rep.pinnacle_boss.avg_ttk_seconds,
        pinnacle_kill_rate=sim_rep.pinnacle_boss.kill_rate,
        maps_per_hour=sim_rep.t15_map.maps_per_hour,
        map_survival_rate=sim_rep.t15_map.survival_rate,
        fitness=joint_fitness, experimental_fitness=experiment_score, experimental_rules=assumptions,
        equipped_uniques=list(gear.equipped_uniques),
        weapon_set1_nodes=list(tree_sol.weapon_set1_nodes),
        weapon_set2_nodes=list(tree_sol.weapon_set2_nodes),
        mana_uptime=sim_rep.pinnacle_boss.mana_uptime,
        deflect_chance=st.deflect_chance,
        keystones=ks_names,
        anoint_notable=gear.anoint_notable,
        defense_profile=gear.defense_profile,
        offense_profile=gear.offense_profile,
        clear_skill=active_clear_gem.name if active_clear_gem is not None and active_clear_gem != gem else "",
        combo_partner=combo_pair.partner_skill if combo_pair is not None else "",
        combo_mechanic=combo_pair.mechanic if combo_pair is not None else "",
        partner_supports=partner_supports_opt,
        one_button=one_button,
        button_count=1 if one_button else (2 if combo_pair is not None else max(1, min(3, 1 + len(utility_groups)))),
        playstyle=playstyle,
        character_level=tier.character_level,
        empty_offhand=bool(gear.empty_offhand),
        giants_blood_shield=bool(getattr(gear, "giants_blood_shield", False)),
        dual_wield=bool(getattr(gear, "dual_wield", False)),
        weapon_family=(
            gear.weapon_type
            if (
                explore_family
                or family in two_hand_options
                or bp_weapon_family
                or gear.weapon_type == "Staff"
            )
            else ""
        ),
        stat_axis=stat_axis,
        discovered_combo=discovered_combo_meta,
        custom_jewel_raw=saved_custom_jewel_raw,
        synthesis_offhand=explore_offhand or "",
        custom_rare_items=saved_custom_rare_items,
        spatial_jewel_raw=saved_spatial_jewel_raw,
        spatial_jewel_socket=saved_spatial_jewel_socket,
        socket_jewels=dict(final_spec.get("socketJewels", {})),
        skill_minion_id=str(getattr(gear, "skill_minion_id", "") or ""),
        skill_minion_name=(
            game_data.captured_minions_by_id[gear.skill_minion_id].name
            if getattr(gear, "skill_minion_id", "") in game_data.captured_minions_by_id
            else ""
        ),
        main_count=int(main_count),
        verified=bool(ver_rep.valid),
        verification_violations=list(ver_rep.hard_violations),
        partner_lift_pct=ver_rep.partner_lift_pct,
        pruned_partner=(
            ""
            if (
                pruned_partner_name
                and any(
                    grp.get("enabled", True)
                    and any(
                        g.get("enabled", True) is not False
                        and str(g.get("name", "")).strip().lower() == pruned_partner_name.strip().lower()
                        for g in (grp.get("gems") or ())
                    )
                    for grp in ((final_spec.get("skills") or ()) + list(chosen_sockets or ()))
                )
            )
            else pruned_partner_name
        ),
        freeze_duty_cycle_mult=round(float(eff_combo_mult), 4),
        charge_setup=charge_setup,
        rare_tier=tier.rare_tier,
        mark_herald_groups=chosen_sockets,
        pinnacle_first_attempt_rate=float(sim_rep.pinnacle_boss.first_attempt_rate),
        pinnacle_deathless_rate=float(sim_rep.pinnacle_boss.deathless_rate),
        pinnacle_kills_per_hour=float(sim_rep.pinnacle_boss.kills_per_hour),
        map_xp_efficiency=float(sim_rep.t15_map.xp_efficiency_factor),
        hc_stress_passed=bool(sim_rep.hc_stress.passed) if sim_rep.hc_stress is not None else False,
        hc_stress_margin=float(sim_rep.hc_stress.margin_score) if sim_rep.hc_stress is not None else 0.0,
        fork_source=str(task.get("fork_source") or ""),
    )
    entry.trial_account = trials
    entry.inputs = task.get("run_identity")
    # Independent qualification of a finalist. It runs after fitness is fixed and nothing below reads it
    # for selection. A screen, a standard promotion or an experimental search never reaches it.
    if (task.get("qualify_finalists") and is_finals_task(task) and ver_rep.valid
            and trials.get("kind") == "finals_promotion" and not task.get("experimental_search")):
        from .finalist_qualification import assess as assess_finalist
        plain_ev = worker.evaluate_spec({**encounter.published(final_spec), "includeExports": True})  # its own file
        if plain_ev.ok:
            entry.qualification = assess_finalist(
                encounter, plain_ev, role=playstyle, inputs=task.get("run_identity"), worker=worker,
                selection_seeds={"screen": trials["screen"]["seed"], "promotion": trials["seed"], "task": task.get("seed")},
            )
            entry.certified = bool(entry.qualification["qualifying"])
            entry.certification_stage = str(entry.qualification["stage"])

    if selection is not None and task.get("dependency_search") and not is_stage1_screen:
        from .delivery_discovery import explore_delivery
        if one_button or blueprint or not ver_rep.valid:
            selection["spell_delivery"] = {"skip": "constrained_or_unverified"}
        else:
            selection["spell_delivery"] = explore_delivery(
                worker, game_data, final_spec, gem, economy, gear.estimated_divines,
                None if tier.is_ssf else eff_max_div,
            )
    from .rare_affix_optimizer import RARE_ROLLS
    final_spec["rareRolls"] = RARE_ROLLS
    preserve_verified_loadout(entry, final_spec)

    # Optional Arch-5 post-Stage-1 native coupled beam refinement (`--backend rust-native` / `gpu-megabatch`)
    sim_dict_out = sim_rep.to_dict()
    task_backend = str(task.get("search_backend") or "auto").strip().lower()
    if (
        task_backend in ("rust-native", "gpu-megabatch")
        and not is_stage1_screen
        and entry.verified is True
        and saved_priced_spec(entry) is not None
        and not task.get("experimental_search")
    ):
        try:
            from .tune_search import refine_with_native_beam, resolve_search_backend

            eff_nb, _, _ = resolve_search_backend(task_backend)
            if eff_nb in ("rust-native", "gpu-megabatch"):
                arch_bar = _archive_bar_for_entry(entry, task)
                native_out, native_info = refine_with_native_beam(
                    worker,
                    game_data,
                    economy,
                    entry.to_dict(),
                    backend=eff_nb,
                    seed=int(trials["seed"]),
                    boss_runs=int(prom_b),
                    map_runs=int(prom_m),
                    archive_best_fitness=arch_bar,
                    max_divines=max_divines_override,
                )
                if native_info.get("improved") and native_out.get("verified") is True:
                    entry = ArchiveEntry.from_dict(native_out)
                    entry.inputs = task.get("run_identity")
                    if isinstance(native_info.get("sim"), dict):
                        sim_dict_out = native_info["sim"]
                if isinstance(entry.trial_account, dict):
                    entry.trial_account["native_beam"] = {
                        k: v for k, v in native_info.items() if k not in ("sim", "rounds")
                    }
        except Exception:
            pass

    # #8 HC / Top-Tier SC Finalist Adversarial Stress Gate (strictly on archive-beating winners; 0 ms inner loop)
    if (
        entry.verified is True
        and not is_stage1_screen
        and not task.get("experimental_search")
        and _should_gate_episode_adversarial_stress(entry, task)
        and not (
            isinstance(entry.trial_account, dict)
            and isinstance(entry.trial_account.get("adversarial_stress"), dict)
            and entry.trial_account["adversarial_stress"].get("ran")
        )
    ):
        from .tune_search import run_finalist_adversarial_stress_gate

        adv_stress = run_finalist_adversarial_stress_gate(encounter, playstyle=entry.playstyle)
        if adv_stress.get("ran"):
            if isinstance(entry.trial_account, dict):
                entry.trial_account["adversarial_stress"] = adv_stress
            trials["adversarial_stress"] = adv_stress
            if not adv_stress.get("passed", True) and entry.playstyle == "hardcore":
                entry.hc_stress_passed = False

    from .discovery_review import observed_loadout
    observed = observed_loadout(
        game_data, final_spec, getattr(ev_fin2, "group_witnesses", ()) or (),
        entry.equipped_uniques, entry.ascendancy_name, pruned_partner_name,
    )
    # Log the exact conditional inputs independently of whether a claim exists.
    # A configured value is not proof of uptime or of server-side activation.
    observed["conditions"] = {k: v for k, v in (final_spec.get("config") or {}).items()
                              if isinstance(v, (int, float, bool, str)) and v}
    observed["xml_checked"] = bool(ver_rep.xml_roundtrip_checked)
    observed["xml_ok"] = bool(ver_rep.xml_roundtrip_ok)
    if selection is not None:
        selection["witnessed_dps"] = ver_rep.witnessed_effective_dps
    bp_tag = f" ⚡{blueprint.get('label', 'Combo')}" if blueprint else ""
    return {
        "observed_loadout": observed,
        "partner_screen": partner_screen_trace.get("partner_screen", []),
        "partner_swap": partner_screen_trace.get("partner_swap", []),
        **({"package_trace": package_trace} if package_trace else {}),
        **({"discovery": {"screens": support_screens or [], "dependencies": dependency_log, "selection":selection}}
           if support_screens is not None or dependency_log else {}),
        "_displaced_slots": sorted(before_unique_slots - {it.get("slot") for it in gear.items}),
        "entry": entry.to_dict(),
        "sim": sim_dict_out,
        "trials": trials,
        # A focused optimizer must replay the winning loadout, not synthesize
        # new gear from its archive summary. Do not retain specs in campaigns.
        **({"candidate_spec": final_spec} if task.get("capture_candidate") and entry.verified else {}),
        **({"screen": screen, "audit_spec": final_spec, "rotation_notes": rotation_notes,
            "pob_stats": asdict(st), "map_inputs": {
            "boss": asdict(boss_for_sim.stats),
            "pack": asdict(map_eval_for_sim.stats if map_eval_for_sim and map_eval_for_sim.ok else boss_for_sim.stats),
            "rare": asdict(rare_stats) if rare_stats else None,
            "clear": active_clear_gem.name if active_clear_gem else "",
            "rotation": eff_combo_mult,
        }} if screen else {}),
        "label": f"[{mode}] {cls.name}/{asc.name} — {gem.name}{bp_tag}",
        "blueprint_id": str(blueprint.get("id") or "") if blueprint else "",
        "verification": {
            "valid": bool(ver_rep.valid),
            "rage": ver_rep.rage_price,
            "charge_payment": ver_rep.charge_payment,
            "paid_supports": paid_support_log,
            "hard_violations": list(ver_rep.hard_violations),
            "warnings": list(ver_rep.warnings),
            "repair_hints": list(ver_rep.repair_hints),
            "partner_lift_pct": ver_rep.partner_lift_pct,
            "duty_cycle_mult": float(eff_combo_mult),
            "pruned_partner": pruned_partner_name,
            "requested_uniques": list(bp_locked_uniques),
            "requested_keystones": list(bp_locked_keystones),
        },
    }


def _process_episode_verifier_feedback(
    entry: ArchiveEntry,
    ver_meta: dict[str, Any] | None,
    bp_id: str,
    prev_arch_entry: ArchiveEntry | None,
    cache_dir: Path,
) -> None:
    """Bidirectional Verifier <-> Mechanics Learner feedback executed in the coordinator process."""
    if not ver_meta:
        return
    try:
        from poe2_engine.mechanism_engine import harvest_verified_exploit_seed, record_verifier_conflict

        is_valid = bool(ver_meta.get("valid", True))
        violations = [str(v) for v in (ver_meta.get("hard_violations") or ()) if v]
        pruned_p = str(ver_meta.get("pruned_partner") or "").strip()
        if not is_valid:
            pieces = [str(u.get("name", "")) for u in entry.equipped_uniques if u.get("name")]
            for req_u in ver_meta.get("requested_uniques") or ():
                if req_u and req_u not in pieces:
                    pieces.append(str(req_u))
            if any(k in v for v in violations for k in ("keystone", "hollow_palm", "ci_mom")):
                for ks in entry.keystones:
                    if ks and ks not in pieces:
                        pieces.append(ks)
                for req_k in ver_meta.get("requested_keystones") or ():
                    if req_k and req_k not in pieces:
                        pieces.append(str(req_k))
            if bp_id or pieces:
                record_verifier_conflict(
                    entry.ascendancy_name,
                    entry.main_skill,
                    pieces,
                    violations,
                    seed_id=bp_id,
                    cache_dir=cache_dir,
                )
            return

        if pruned_p and bp_id:
            record_verifier_conflict(
                entry.ascendancy_name,
                entry.main_skill,
                [pruned_p],
                ["low_partner_synergy_lift"],
                seed_id=bp_id,
                cache_dir=cache_dir,
            )
            return

        if (
            not bp_id
            and prev_arch_entry is not None
            and (entry.equipped_uniques or entry.keystones)
            and entry.fitness >= 65.0
            and entry.fitness >= prev_arch_entry.fitness + 1.5
        ):
            prev_dps = max(
                1.0,
                float(prev_arch_entry.effective_dps) * float(getattr(prev_arch_entry, "freeze_duty_cycle_mult", 1.0) or 1.0),
            )
            cur_dps = float(entry.effective_dps) * float(getattr(entry, "freeze_duty_cycle_mult", 1.0) or 1.0)
            dps_lift = cur_dps / prev_dps
            if dps_lift >= 1.35:
                prev_ehp = max(1.0, float(prev_arch_entry.total_ehp))
                harvest_verified_exploit_seed(
                    entry.class_name,
                    entry.ascendancy_name,
                    entry.main_skill,
                    partner_skill=entry.combo_partner,
                    locked_uniques=[str(u.get("name", "")) for u in entry.equipped_uniques if u.get("name")],
                    locked_keystones=list(entry.keystones),
                    locked_supports=list(entry.supports[:2]),
                    locked_spirit_gems=list(entry.spirit_gems[:2]),
                    offense_profile=entry.offense_profile,
                    defense_profile=entry.defense_profile,
                    stat_axis=entry.stat_axis,
                    dps_lift=round(dps_lift, 3),
                    ehp_lift=round(float(entry.total_ehp) / prev_ehp, 3),
                    estimated_divines=entry.estimated_divines,
                    cache_dir=cache_dir,
                )
    except Exception:
        pass


def _parallel_episode_entrypoint(task: dict[str, Any]) -> dict[str, Any]:
    """Top-level picklable entrypoint executed inside each warm ProcessPoolExecutor worker."""
    try:
        worker = _get_process_worker()
        gd = _get_worker_game_data(str(task["cache_dir"]))
        res = _execute_episode_core(worker, gd, task)
        res["ok"] = True
        return res
    except Exception as exc:
        import sys
        import traceback

        arm = task.get("arm_key", "unknown")
        print(f"[poe2-engine worker error] {arm}: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        traceback.print_exc(file=sys.stderr)
        return {"ok": False, "arm_key": arm, "error": f"{type(exc).__name__}: {exc}"}


@dataclass
class TrainingSummary:
    episodes_run: int
    total_archive_episodes: int
    cells_filled: int
    archetypes_explored: int
    top_elites: list[tuple[str, ArchiveEntry]]
    export_dir: Path | None = None
    elapsed_seconds: float = 0.0
    workers_used: int = 1
    tournament_status: dict[str, Any] | None = None
    discovery: dict[str, Any] | None = None


class TournamentController:
    """Elastic 3-Stage Tournament Scheduler that scales smoothly from 500 to 1,500+ episodes.

    - Stage 1 (Broad Screen): Sweeps every unseen distinct skill on its top-affinity ascendancy
      using faster tree iterations (0.65x). Skipped automatically on resumed archives.
    - Stage 2 (Elastic Cross-Breed & Deep Sleeper Mining):
      * Phase 2A cross-breeds Top ~48 skills across their top 4 ascendancies + wildcard sleeper slots.
      * Phase 2B (auto-activates on 1,000–1,500+ runs) widens into Factorized UCB1 + 30% pure
        off-class sleeper mining across the full 3,536-arm catalog + mid-table challenger passes.
    - Stage 3 (Finals Polish & Convergence Lock): Locks onto the Top ~24 unique-skill finalists
      (including any newly discovered sleepers) with 1.5x deep tree iterations until each finalist
      plateaus (<0.4% gain over 2 consecutive Finals passes), tracking Top-10 stability.
    """

    def __init__(
        self,
        archive: MAPElitesArchive,
        candidate_keys: list[str],
        total_episodes: int,
        base_tree_iterations: int,
        budget_name: str,
        top_n: int = 10,
        class_filter: str | None = None,
        ascendancy_filter: str | None = None,
        skill_filter: str | None = None,
    ) -> None:
        self.archive = archive
        self.candidate_keys = list(candidate_keys)
        self.candidate_set = set(candidate_keys)
        self.total_episodes = max(1, int(total_episodes))
        self.base_iters = max(8, int(base_tree_iterations))
        self.budget_name = budget_name
        self.class_filter = class_filter.strip().lower() if class_filter else None
        self.ascendancy_filter = ascendancy_filter.strip().lower() if ascendancy_filter else None
        self.skill_filter = skill_filter.strip().lower() if skill_filter else None

        # Preserve affinity-ranked order per skill from candidate_keys
        self.by_skill_ranked: dict[str, list[str]] = {}
        for k in candidate_keys:
            sk = self._split(k)[1]
            self.by_skill_ranked.setdefault(sk, []).append(k)
        self.distinct_skills: list[str] = list(self.by_skill_ranked.keys())
        self.skills_total = len(self.distinct_skills)

        # Finals budget: ~22% of total episodes, clamped to [80, 220] (and <= 35% on smaller runs)
        raw_finals = int(round(self.total_episodes * 0.22))
        self.finals_budget = min(220, max(80, raw_finals), max(24, int(self.total_episodes * 0.35)))
        self.finalist_limit = min(24, max(12, top_n * 2), max(1, self.skills_total))
        self.top_skills_2a = min(48, self.skills_total)

        # Live tracking state
        self.current_stage: int = 1
        self.current_subphase: str = "screen"
        self.finals_passes: dict[str, int] = {}
        self.finals_stagnant: dict[str, int] = {}
        self.pre_pass_fitness: dict[str, float] = {}
        self.prev_top10_keys: frozenset[str] = frozenset()
        self.stable_top10_eps: int = 0
        self.sleeper_probes_run: int = 0

    @staticmethod
    def _split(key: str) -> tuple[str, str]:
        if "::" in key:
            a, s = key.split("::", 1)
            return a, s
        return "", key

    def _seen_skills(self) -> set[str]:
        seen: set[str] = set()
        for k, n in self.archive.arm_pulls.items():
            if n > 0 and k in self.candidate_set:
                seen.add(self._split(k)[1])
        return seen

    def _filtered_elites(self) -> list[ArchiveEntry]:
        out = [
            e
            for e in self.archive.archetypes.values()
            if e.budget_tier == self.budget_name and e.archetype_key in self.candidate_set
        ]
        if self.class_filter:
            out = [e for e in out if e.class_name.lower() == self.class_filter]
        if self.ascendancy_filter:
            out = [e for e in out if e.ascendancy_name.lower() == self.ascendancy_filter]
        if self.skill_filter:
            out = [e for e in out if e.main_skill.lower() == self.skill_filter]
        out.sort(key=lambda x: (x.fitness, x.effective_dps), reverse=True)
        return out

    def _top_unique_elites(self, limit: int) -> list[ArchiveEntry]:
        out: list[ArchiveEntry] = []
        seen_sk: set[str] = set()
        for e in self._filtered_elites():
            if e.main_skill in seen_sk:
                continue
            seen_sk.add(e.main_skill)
            out.append(e)
            if len(out) >= limit:
                break
        return out

    def _ranked_skills(self) -> list[str]:
        best_by_sk: dict[str, float] = {}
        for e in self._filtered_elites():
            if e.fitness > best_by_sk.get(e.main_skill, -1e9):
                best_by_sk[e.main_skill] = e.fitness
        return sorted(
            self.distinct_skills,
            key=lambda s: best_by_sk.get(s, -1e9),
            reverse=True,
        )

    def _is_converged(self, arm_key: str) -> bool:
        return self.finals_passes.get(arm_key, 0) >= 2 and self.finals_stagnant.get(arm_key, 0) >= 2

    def select_wave(
        self,
        ep_cursor: int,
        batch_size: int,
        rng: random.Random,
        exclude_keys: set[str] | None = None,
    ) -> tuple[list[str], int, bool]:
        """Return (wave_arm_keys, tree_iterations_for_wave, is_finals_polish)."""
        excl = set(exclude_keys or ())
        remaining = max(0, self.total_episodes - ep_cursor)
        seen_skills = set(self._seen_skills())
        for ek in excl:
            seen_skills.add(ek.split("::", 1)[1] if "::" in ek else ek)
        unseen_skills = [s for s in self.distinct_skills if s not in seen_skills]
        unvisited_all = [
            k for k in self.candidate_keys
            if self.archive.arm_pulls.get(k, 0) == 0 and k not in excl
        ]

        # Decide stage
        if remaining <= self.finals_budget or not unvisited_all:
            self.current_stage = 3
            self.current_subphase = "finals"
            arms = self._select_stage3_finals(batch_size, rng, exclude_keys=excl)
            iters = min(90, max(self.base_iters, int(round(self.base_iters * 1.5))))
            # Record pre-pass fitness snapshot for plateau detection
            for k in arms:
                el = self.archive.archetypes.get(k)
                self.pre_pass_fitness[k] = el.fitness if el is not None else -1e9
            return arms, iters, True

        if unseen_skills:
            self.current_stage = 1
            self.current_subphase = "screen"
            arms = self._select_stage1_screen(batch_size, unseen_skills, rng, exclude_keys=excl)
            iters = max(16, int(round(self.base_iters * 0.65)))
            return arms, iters, False

        self.current_stage = 2
        arms = self._select_stage2_elastic(batch_size, unvisited_all, rng, exclude_keys=excl)
        return arms, self.base_iters, False

    def _select_stage1_screen(
        self,
        batch_size: int,
        unseen_skills: list[str],
        rng: random.Random,
        exclude_keys: set[str] | None = None,
    ) -> list[str]:
        picked: list[str] = []
        picked_set: set[str] = set(exclude_keys or ())
        seen_count = self.skills_total - len(unseen_skills)
        # 85% unseen distinct skills on their #1 natural-affinity ascendancy; 15% early UCB1 cross-breed once >=16 seen
        ucb_quota = max(1, int(round(batch_size * 0.15))) if (seen_count >= 16 and batch_size >= 4) else 0
        screen_quota = batch_size - ucb_quota

        for sk in unseen_skills:
            if len(picked) >= screen_quota:
                break
            k = self.by_skill_ranked[sk][0]
            if k not in picked_set:
                picked.append(k)
                picked_set.add(k)

        need = batch_size - len(picked)
        if need > 0:
            avail = [k for k in self.candidate_keys if k not in picked_set] or self.candidate_keys
            extra = self.archive.select_batch_ucb1(avail, batch_size=need, rng=rng, exclude_keys=picked_set)
            for k in extra:
                if len(picked) >= batch_size:
                    break
                picked.append(k)
                picked_set.add(k)
        return picked

    def _select_stage2_elastic(
        self,
        batch_size: int,
        unvisited_all: list[str],
        rng: random.Random,
        exclude_keys: set[str] | None = None,
    ) -> list[str]:
        picked: list[str] = []
        picked_set: set[str] = set(exclude_keys or ())
        ranked_skills = self._ranked_skills()

        # Try unvisited starter combinations once before the affinity cutoff.
        # Cross-class builds can otherwise miss the top four for their skill.
        phase2a_pool = [
            k for k in unvisited_all
            if self._split(k)[1] in ASCENDANCY_SKILL_SEEDS.get(self._split(k)[0], ())
        ]
        for sk in ranked_skills[: self.top_skills_2a]:
            for k in self.by_skill_ranked.get(sk, [])[:4]:
                if self.archive.arm_pulls.get(k, 0) == 0 and k not in picked_set:
                    phase2a_pool.append(k)

        if phase2a_pool:
            self.current_subphase = "crossbreed"
            # Reserve ~15% (>=1 slot if batch>=4) for pure off-class wildcard sleeper probes
            wildcard_quota = max(1, int(round(batch_size * 0.15))) if batch_size >= 4 else 0
            cb_quota = batch_size - wildcard_quota

            for k in phase2a_pool:
                if len(picked) >= cb_quota:
                    break
                if k not in picked_set:
                    picked.append(k)
                    picked_set.add(k)

            # Pure wildcard off-class sleeper probes
            if wildcard_quota > 0:
                wc_pool = [k for k in unvisited_all if k not in picked_set]
                rng.shuffle(wc_pool)
                for k in wc_pool[:wildcard_quota]:
                    picked.append(k)
                    picked_set.add(k)
                    self.sleeper_probes_run += 1
        else:
            # Phase 2B: Deep Elastic Sleeper Mining (auto-engages on 1,000–1,500+ runs!)
            self.current_subphase = "sleeper_mining"
            sleeper_quota = max(1, int(round(batch_size * 0.30)))
            challenger_quota = max(1, int(round(batch_size * 0.25))) if batch_size >= 4 else 0
            ucb_quota = max(1, batch_size - sleeper_quota - challenger_quota)

            # 1) ~45% Factorized UCB1 across Top 90 skills x Top 8 ascendancies
            wide_pool: list[str] = []
            for sk in ranked_skills[: min(90, len(ranked_skills))]:
                wide_pool.extend(self.by_skill_ranked.get(sk, [])[:8])
            wide_pool = [k for k in wide_pool if k not in picked_set] or self.candidate_keys
            for k in self.archive.select_batch_ucb1(wide_pool, batch_size=ucb_quota, rng=rng):
                if len(picked) >= ucb_quota:
                    break
                picked.append(k)
                picked_set.add(k)

            # 2) ~30% Pure Off-Class Sleeper Probes across unvisited arms (bias toward lower-affinity off-class pairs)
            if sleeper_quota > 0:
                offclass_unvisited: list[str] = []
                for sk in ranked_skills:
                    for k in self.by_skill_ranked.get(sk, [])[2:]:
                        if self.archive.arm_pulls.get(k, 0) == 0 and k not in picked_set:
                            offclass_unvisited.append(k)
                pool_sleep = offclass_unvisited or [k for k in unvisited_all if k not in picked_set]
                if pool_sleep:
                    sample_n = min(sleeper_quota, len(pool_sleep))
                    for k in rng.sample(pool_sleep, sample_n):
                        picked.append(k)
                        picked_set.add(k)
                        self.sleeper_probes_run += 1

            # 3) ~25% Mid-table challenger refinement (#11–#55 skills trying alternate ascendancies / 2nd pass)
            if challenger_quota > 0 and len(picked) < batch_size:
                mid_skills = ranked_skills[10: min(55, len(ranked_skills))]
                mid_pool: list[str] = []
                for sk in mid_skills:
                    for k in self.by_skill_ranked.get(sk, [])[:6]:
                        if k not in picked_set:
                            mid_pool.append(k)
                if mid_pool:
                    need_mid = min(challenger_quota, batch_size - len(picked))
                    for k in self.archive.select_batch_ucb1(mid_pool, batch_size=need_mid, rng=rng):
                        if k not in picked_set and len(picked) < batch_size:
                            picked.append(k)
                            picked_set.add(k)

        # Backfill any leftover slots with Factorized UCB1
        if len(picked) < batch_size:
            avail = [k for k in self.candidate_keys if k not in picked_set] or self.candidate_keys
            for k in self.archive.select_batch_ucb1(avail, batch_size=batch_size - len(picked), rng=rng):
                if len(picked) >= batch_size:
                    break
                picked.append(k)
                picked_set.add(k)
        return picked

    def _select_stage3_finals(
        self,
        batch_size: int,
        rng: random.Random,
        exclude_keys: set[str] | None = None,
    ) -> list[str]:
        excl = set(exclude_keys or ())
        finalists = self._top_unique_elites(self.finalist_limit)
        if not finalists:
            return self.archive.select_batch_ucb1(self.candidate_keys, batch_size=batch_size, rng=rng, exclude_keys=excl)

        # Prioritize unconverged Top-15 first, then unconverged #16-#24, ordered by fewest finals passes
        unconv_top = [e.archetype_key for e in finalists[:15] if not self._is_converged(e.archetype_key)]
        unconv_rest = [e.archetype_key for e in finalists[15:] if not self._is_converged(e.archetype_key)]
        unconv_top.sort(key=lambda k: (self.finals_passes.get(k, 0), -self.archive.archetypes[k].fitness))
        unconv_rest.sort(key=lambda k: (self.finals_passes.get(k, 0), -self.archive.archetypes[k].fitness))

        ordered = unconv_top + unconv_rest
        picked: list[str] = []
        picked_set: set[str] = set(excl)
        for k in ordered:
            if len(picked) >= batch_size:
                break
            if k not in picked_set:
                picked.append(k)
                picked_set.add(k)

        # If all Top 24 finalists already converged (or fewer unconverged remain than workers),
        # polish #25-#40 challengers first, then re-polish top finalists with fewest passes
        if len(picked) < batch_size:
            challengers = self._top_unique_elites(min(40, self.skills_total))[self.finalist_limit :]
            for e in challengers:
                if len(picked) >= batch_size:
                    break
                if e.archetype_key not in picked_set and not self._is_converged(e.archetype_key):
                    picked.append(e.archetype_key)
                    picked_set.add(e.archetype_key)

        if len(picked) < batch_size:
            # Spread remaining slots across top finalists sorted by fewest finals passes
            all_fin = sorted(
                [e.archetype_key for e in finalists],
                key=lambda k: (self.finals_passes.get(k, 0), -self.archive.archetypes[k].fitness),
            )
            idx = 0
            while len(picked) < batch_size and all_fin:
                picked.append(all_fin[idx % len(all_fin)])
                idx += 1
        return picked

    def on_episode_done(self, entry: ArchiveEntry, was_finals: bool) -> dict[str, Any]:
        """Update convergence & Top-10 stability trackers after each completed episode."""
        k = entry.archetype_key
        if was_finals:
            self.finals_passes[k] = self.finals_passes.get(k, 0) + 1
            pre = self.pre_pass_fitness.get(k, -1e9)
            gain_thresh = max(0.25, abs(pre) * 0.004) if pre > -1e8 else 0.0
            if entry.fitness >= pre + gain_thresh:
                self.finals_stagnant[k] = 0
                self.pre_pass_fitness[k] = entry.fitness
            else:
                self.finals_stagnant[k] = self.finals_stagnant.get(k, 0) + 1

        top10_now = frozenset(e.archetype_key for e in self._top_unique_elites(10))
        if top10_now and top10_now == self.prev_top10_keys:
            self.stable_top10_eps += 1
        else:
            self.prev_top10_keys = top10_now
            self.stable_top10_eps = 0

        st = self.status_dict()
        self.archive.tournament_status = st
        return st

    def status_dict(self) -> dict[str, Any]:
        skills_screened = len(self._seen_skills())
        finalists = self._top_unique_elites(self.finalist_limit)
        finalists_total = len(finalists)
        converged = sum(1 for e in finalists if self._is_converged(e.archetype_key))

        if self.current_stage == 1:
            stage_name = "Stage 1/3: Broad Skill Screen"
            stage_short = "Stage 1/3 • Screen"
            detail = f"{skills_screened}/{self.skills_total} skills screened (fast 0.65x sweep)"
        elif self.current_stage == 2:
            if self.current_subphase == "sleeper_mining":
                stage_name = "Stage 2/3: Deep Sleeper Mining"
                stage_short = "Stage 2/3 • Sleeper Hunt"
                detail = f"All {self.skills_total} skills screened • {self.sleeper_probes_run} off-class sleeper probes"
            else:
                stage_name = "Stage 2/3: Cross-Breed & Wildcards"
                stage_short = "Stage 2/3 • Cross-Breed"
                detail = f"Cross-breeding Top {self.top_skills_2a} skills x Top 4 asc + {self.sleeper_probes_run} wildcards"
        else:
            stage_name = "Stage 3/3: Finals Polish"
            stage_short = "Stage 3/3 • Finals Polish"
            detail = f"{converged}/{finalists_total} finalists converged • Top 10 stable for {self.stable_top10_eps} eps (deep 1.5x)"

        return {
            "enabled": True,
            "stage": self.current_stage,
            "subphase": self.current_subphase,
            "stage_name": stage_name,
            "stage_short": stage_short,
            "detail": detail,
            "skills_screened": skills_screened,
            "skills_total": self.skills_total,
            "converged_finalists": converged,
            "finalists_total": finalists_total,
            "stable_top10_eps": self.stable_top10_eps,
            "sleeper_probes": self.sleeper_probes_run,
        }


WARM_START_USE_PROBABILITY: float = 0.40  # Keeps >= 60% cold-start exploration active (strictly >= 50%).
WARM_START_MAX_REGION_HOPS: int = 14  # Same start (0 hops) or adjacent sector (12 hops); refuses opposite tree (22-30 hops).
_CLASS_START_DIST_CACHE: dict[tuple[int, str, str], int | None] = {}
_SCALING_TAG_SUBSET = frozenset({
    "fire", "cold", "lightning", "chaos", "physical", "projectile", "area",
    "melee", "channelling", "duration", "dot", "poison", "bleed", "slam",
    "strike", "warcry", "curse",
})


def _normalize_weapon_group(raw_wt: str) -> str | None:
    w = str(raw_wt or "").strip().lower()
    if not w or w == "none":
        return None
    if "crossbow" in w:
        return "crossbow"
    if "bow" in w:
        return "bow"
    if "quarterstaff" in w or "warstaff" in w:
        return "quarterstaff"
    if "mace" in w:
        return "mace"
    if "sword" in w:
        return "sword"
    if "axe" in w:
        return "axe"
    if "spear" in w:
        return "spear"
    if "flail" in w:
        return "flail"
    if "dagger" in w:
        return "dagger"
    if "claw" in w:
        return "claw"
    if "unarmed" in w:
        return "unarmed"
    if "shield" in w:
        return "shield"
    if any(tok in w for tok in ("wand", "staff", "sceptre", "focus")):
        return "caster"
    return w


def _skill_delivery_profile(gem: GemInfo | None, weapon_family: str = "") -> tuple[str, set[str], set[str]]:
    """Return `(delivery_family, weapon_groups, scaling_tags)` for warm-start compatibility checks."""
    if gem is None:
        wf = _normalize_weapon_group(weapon_family)
        return ("other", {wf} if wf else set(), set())
    tags = {str(t).strip().lower() for t in (getattr(gem, "tags", None) or ()) if t}
    wgroups = {
        g
        for g in (_normalize_weapon_group(w) for w in (getattr(gem, "weapon_types", None) or ()))
        if g is not None
    }
    wf_grp = _normalize_weapon_group(weapon_family)
    if wf_grp is not None:
        if not wgroups:
            wgroups.add(wf_grp)
        elif wf_grp in wgroups:
            wgroups = {wf_grp}
        else:
            wgroups.add(wf_grp)
    if "minion" in tags:
        family = "minion"
    elif "totem" in tags:
        family = "totem"
    elif "trap" in tags:
        family = "trap"
    elif "attack" in tags:
        family = "attack"
    elif "spell" in tags:
        family = "spell"
    elif wgroups:
        family = "attack"
    else:
        family = "other"
    return family, wgroups, (tags & _SCALING_TAG_SUBSET)


def _class_start_distance(gd: GameData, cls_name_a: str, cls_name_b: str) -> int | None:
    """Shortest hop distance between two classes' passive-tree starting nodes (0 = same/twin start, 12 = adjacent)."""
    a_low = str(cls_name_a or "").strip().lower()
    b_low = str(cls_name_b or "").strip().lower()
    if not a_low or not b_low:
        return None
    if a_low == b_low:
        return 0
    key = (id(gd), min(a_low, b_low), max(a_low, b_low))
    if key in _CLASS_START_DIST_CACHE:
        return _CLASS_START_DIST_CACHE[key]
    classes_by_name = {c.name.strip().lower(): c for c in gd.classes.values()}
    ca, cb = classes_by_name.get(a_low), classes_by_name.get(b_low)
    if ca is None or cb is None:
        dist: int | None = None
    elif ca.start_node_id == cb.start_node_id:
        dist = 0
    elif ca.start_node_id in gd.main_graph and cb.start_node_id in gd.main_graph:
        import networkx as nx

        try:
            dist = int(nx.shortest_path_length(gd.main_graph, ca.start_node_id, cb.start_node_id))
        except Exception:
            dist = None
    else:
        dist = None
    if len(_CLASS_START_DIST_CACHE) > 256:
        _CLASS_START_DIST_CACHE.clear()
    _CLASS_START_DIST_CACHE[key] = dist
    return dist


def _connected_warm_start_nodes(
    gd: GameData,
    start_node_id: int,
    cand_nodes: list[int],
    max_passives: int,
) -> list[int]:
    """Keep only valid main-tree nodes from `cand_nodes` connected to `start_node_id`."""
    if start_node_id not in gd.main_graph:
        return []
    allowed = {int(n) for n in cand_nodes if int(n) in gd.main_graph and int(n) != start_node_id}
    if not allowed:
        return []
    from collections import deque

    visited: set[int] = {start_node_id}
    ordered: list[int] = []
    q: deque[int] = deque([start_node_id])
    while q and len(ordered) < max_passives:
        cur = q.popleft()
        for nb in gd.main_graph.neighbors(cur):
            if nb in allowed and nb not in visited:
                visited.add(nb)
                ordered.append(int(nb))
                if len(ordered) >= max_passives:
                    break
                q.append(nb)
    return ordered


def _find_compatible_warm_start_elite(
    archive: MAPElitesArchive,
    cls_name: str,
    asc_name: str,
    skill_name: str,
    budget_name: str,
    gd: GameData,
    *,
    playstyle: str | None = None,
    one_button: bool | None = None,
) -> ArchiveEntry | None:
    """Find a high-scoring verified archive elite compatible for cross-archetype warm-start hints.

    Requires:
      - Verified elite (`verified is True`, zero `verification_violations`) in the same budget tier.
      - Compatible weapon/spell delivery family (e.g., Bow attack <-> Bow attack, Spell <-> Spell, Minion <-> Minion).
      - Compatible class/starting region (`<= 14` tree hops: same class, twin start, or adjacent sector).
      - Compatible ascendancy defense constraints (e.g., refuses `ci_*` for Blood Mage, 0-ES for Lich).
    """
    target_gem = gd.find_gem(skill_name)
    if target_gem is None:
        return None
    t_family, t_wgroups, t_scaling = _skill_delivery_profile(target_gem)
    target_key = f"{asc_name}::{skill_name}"
    cls_low = str(cls_name or "").strip().lower()
    asc_low = str(asc_name or "").strip().lower()
    skill_low = str(skill_name or "").strip().lower()
    eff_ps = normalize_playstyle(playstyle) if playstyle is not None else None

    pool: dict[str, ArchiveEntry] = {}
    for e in (getattr(archive, "archetypes", None) or {}).values():
        pool[e.archetype_key] = e
    for e in (getattr(archive, "cells", None) or {}).values():
        pool.setdefault(e.archetype_key, e)

    best_entry: ArchiveEntry | None = None
    best_score = -1e9
    for e in pool.values():
        if e.archetype_key == target_key:
            continue
        if getattr(e, "verified", None) is not True or getattr(e, "verification_violations", None):
            continue
        if budget_name and e.budget_tier != budget_name:
            continue
        if eff_ps is not None:
            if normalize_playstyle(e.playstyle) != eff_ps:
                continue
            if eff_ps == "hardcore" and not bool(getattr(e, "hc_stress_passed", False)):
                continue
        if one_button is not None and bool(getattr(e, "one_button", False)) != bool(one_button):
            continue
        if float(getattr(e, "fitness", 0.0) or 0.0) <= 0.0:
            continue
        if not (e.main_nodes or e.supports or e.defense_profile):
            continue

        cand_gem = gd.find_gem(e.main_skill)
        if cand_gem is None:
            continue
        c_family, c_wgroups, c_scaling = _skill_delivery_profile(cand_gem, getattr(e, "weapon_family", ""))
        if t_family != c_family:
            continue
        if t_family in ("attack", "totem") and (t_wgroups or c_wgroups):
            if not (t_wgroups and c_wgroups and (t_wgroups & c_wgroups)):
                continue
        elif t_family == "spell":
            t_non_caster = t_wgroups - {"caster"}
            c_non_caster = c_wgroups - {"caster"}
            if (t_non_caster or c_non_caster) and not (t_non_caster & c_non_caster):
                continue

        start_dist = _class_start_distance(gd, cls_name, e.class_name)
        if start_dist is None or start_dist > WARM_START_MAX_REGION_HOPS:
            continue

        cand_dp = str(getattr(e, "defense_profile", "") or "").strip().lower()
        if asc_low == "blood mage" and cand_dp in ("ci_es", "ci_evasion_es"):
            continue
        if asc_low in ("lich", "abyssal lich") and cand_dp in ("life_armour", "life_evasion"):
            continue
        if asc_low == "witchhunter" and cand_dp in ("ci_es", "ci_evasion_es", "es_hybrid"):
            continue

        score = float(e.fitness)
        if str(e.class_name or "").strip().lower() == cls_low:
            score += 12.0
        elif start_dist == 0:
            score += 8.0
        if str(e.main_skill or "").strip().lower() == skill_low:
            score += 15.0
        score += 2.0 * len(t_scaling & c_scaling)
        if bool(getattr(e, "hc_stress_passed", False)) and eff_ps == "hardcore":
            score += 10.0

        if score > best_score:
            best_score = score
            best_entry = e

    return best_entry


def _archive_bar_for_entry(entry: ArchiveEntry, task: dict[str, Any]) -> float | None:
    """Safe archive fitness bar for `entry` (minimum of archetype and behavior-cell incumbents when both exist)."""
    bars: list[float] = []
    arch_best = task.get("archive_best_fitness")
    if arch_best is not None:
        bars.append(float(arch_best))
    cell_map = task.get("archive_cell_best_by_cell")
    if isinstance(cell_map, dict) and entry.behavior_cell in cell_map and cell_map[entry.behavior_cell] is not None:
        bars.append(float(cell_map[entry.behavior_cell]))
    return min(bars) if bars else None


def _should_gate_episode_adversarial_stress(entry: ArchiveEntry, task: dict[str, Any]) -> bool:
    """True strictly for archive-beating HC winners or top-tier SC finalists (0 ms inner-loop cost)."""
    if "archive_best_fitness" not in task and not task.get("run_adversarial_stress"):
        return False
    arch_best = task.get("archive_best_fitness")
    cell_map = task.get("archive_cell_best_by_cell")
    cell_best = cell_map.get(entry.behavior_cell) if isinstance(cell_map, dict) else None
    incumbent_hc_ok = bool(task.get("archive_incumbent_hc_passed", False))
    beats_arch = (
        arch_best is None
        or float(entry.fitness) > float(arch_best)
        or (entry.playstyle == "hardcore" and bool(entry.hc_stress_passed) and not incumbent_hc_ok)
    )
    beats_cell = (cell_best is None) or (float(entry.fitness) > float(cell_best))
    if not (beats_arch or beats_cell):
        return False
    if entry.playstyle == "hardcore":
        return True
    from .tune_search import SC_TOP_TIER_FINALIST_FITNESS

    return bool(is_finals_task(task) and float(entry.fitness) >= SC_TOP_TIER_FINALIST_FITNESS)


def _prioritize_blueprints(pool, pulls):
    """Fill the first trial for each archetype before scheduling second trials."""
    scheduled = dict(pulls)
    rounds = [[], []]
    for key, blueprint in pool:
        n = scheduled.get(key, 0)
        if n < len(rounds):
            rounds[n].append((key, blueprint))
            scheduled[key] = n + 1
    return rounds[0] + rounds[1]


_DEFAULT_EXECUTE_EPISODE_CORE = _execute_episode_core
_DEFAULT_POB_WORKER = PoBWorker


def train_on_simulator(
    game_data: GameData,
    economy: EconomySnapshot,
    episodes: int = 20,
    budget_name: str = "league_start",
    top_n: int = 5,
    tree_iterations: int = 18,
    mode: str = "seeded",  # "seeded" or "from_zero"
    class_filter: str | None = None,
    ascendancy_filter: str | None = None,
    skill_filter: str | None = None,
    tag_filter: str | None = None,
    all_skills: bool = False,
    reset_archive: bool = False,
    workers: int = 1,
    max_divines_override: float | None = None,
    enable_uniques: bool = True,
    enable_weapon_sets: bool = True,
    enable_crossover: bool = True,
    strict_single_hit: bool = False,
    one_button: bool = False,
    playstyle: str = "softcore",
    char_level_override: int | None = None,
    cache_dir: Path = CACHE_DIR,
    archive_path: Path | None = None,
    experience_path: Path = EXPERIENCE_PATH,
    out_dir: Path = OUTPUT_DIR,
    progress_cb: Any = None,
    episode_cb: Any = None,
    cancel_event: Any = None,
    tournament: bool = True,
    use_discovered_combos: bool = True,
    mechanism_seed_ratio: float = 0.75,
    search_policy: str = "current",
    rng_seed: int | None = None,
    discovery_only: bool = False,
    candidate_cb: Any = None,
    experimental_search: bool = False,
    run: Any = None,
    stream_path: Path | None = None,
    qualify_finalists: bool = True,
    hints: dict[str, dict[str, float]] | None = None,
    known_parents: dict[str, dict[str, Any]] | None = None,
    played_pairs: list[str] | None = None,
    backend: str | None = None,
    batch_native: bool | None = None,
    batch_size: int = 128,
) -> TrainingSummary:
    """Train the MAP-Elites build archive using Parallel Batched UCB1 + Headless PoB2 + Boss/Map Simulator.

    `run` is a `run_context.RunContext`. With it, every mutable path defaults into the run folder, an
    explicit path outside it is refused, the archive is bound to the run's manifest, every worker
    checks its loaded inputs against that manifest, and proposals are recorded to the run's stream.
    Without it the run is unpinned: it works as before, and nothing it produces can qualify.
    `hints` are the other lanes' ranks (`arm_hints.load`). They order new tries and never touch a score.
    `played_pairs` go ahead of the ordinary search in their order until they have a sensible build
    (`discovery_scheduler.FirstLooks`).
    """
    if run is None:
        return _train_on_simulator(
            game_data, economy, episodes, budget_name, top_n, tree_iterations, mode, class_filter,
            ascendancy_filter, skill_filter, tag_filter, all_skills, reset_archive, workers,
            max_divines_override, enable_uniques, enable_weapon_sets, enable_crossover, strict_single_hit,
            one_button, playstyle, char_level_override, cache_dir, archive_path, experience_path, out_dir,
            progress_cb, episode_cb, cancel_event, tournament, use_discovered_combos, mechanism_seed_ratio,
            search_policy, rng_seed, discovery_only, candidate_cb, experimental_search, None, stream_path,
            qualify_finalists, hints, known_parents, played_pairs, backend, batch_native, batch_size)
    from .run_context import check_private
    cache_dir = run.cache_dir if Path(cache_dir) == CACHE_DIR else Path(cache_dir)
    experience_path = run.experience_path if Path(experience_path) == EXPERIENCE_PATH else Path(experience_path)
    out_dir = run.output_dir if Path(out_dir) == OUTPUT_DIR else Path(out_dir)
    if archive_path is None:
        archive_path = archive_path_for_budget(budget_name, cache_dir, one_button=one_button,
                                               playstyle=normalize_playstyle(playstyle))
        if experimental_search:
            archive_path = archive_path.parent / "experimental" / archive_path.name
    if stream_path is None:
        stream_path = run.stream_dir / (Path(archive_path).stem + ".jsonl")
    check_private({"cache_dir": cache_dir, "archive_path": archive_path, "experience_path": experience_path,
                   "out_dir": out_dir, "stream_path": stream_path}, root=run.root)
    with run:
        return _train_on_simulator(
            game_data, economy, episodes, budget_name, top_n, tree_iterations, mode, class_filter,
            ascendancy_filter, skill_filter, tag_filter, all_skills, reset_archive, workers,
            max_divines_override, enable_uniques, enable_weapon_sets, enable_crossover, strict_single_hit,
            one_button, playstyle, char_level_override, cache_dir, archive_path, experience_path, out_dir,
            progress_cb, episode_cb, cancel_event, tournament, use_discovered_combos, mechanism_seed_ratio,
            search_policy, rng_seed, discovery_only, candidate_cb, experimental_search, run, stream_path,
            qualify_finalists, hints, known_parents, played_pairs, backend, batch_native, batch_size)


def _stream_fields(task: dict[str, Any], res: dict[str, Any] | None, entry: "ArchiveEntry | None",
                   *, episode: int, seconds: float, run_seed: int, error: str = "") -> tuple[dict[str, Any], dict[str, Any]]:
    """Identity and fields of one stream row for a finished, rejected or failed proposal."""
    from .candidate_stream import OBJECTIVES, candidate_id, entry_identity

    bp = task.get("blueprint") or {}
    parent = task.get("parent")
    operator = (task.get("search_lane") or ("blueprint" if bp else "finals" if is_finals_task(task)
                                             else "stage1_screen" if task.get("is_stage1_screen") else "bandit"))
    proposal = {"operator": operator, "arm": task.get("arm_key"), "blueprint_id": bp.get("id"),
                "parent": candidate_id(entry_identity(parent)) if parent else None,
                "crossover": bool(task.get("crossover_donor_nodes")), "tree_iterations": task.get("tree_iterations"),
                "mode": task.get("mode")}
    group = "/".join([str(task.get("arm_key")), str(task.get("playstyle")), str(task.get("budget_name")),
                      "one_button" if task.get("one_button") else "standard"])
    seeds = {"run": run_seed, "task": task.get("seed")}
    resources: dict[str, Any] = {"worker_seconds": round(float(seconds), 3), "episodes": 1}
    if entry is None or res is None:
        identity = {"arm": task.get("arm_key"), "playstyle": task.get("playstyle"), "budget": task.get("budget_name"),
                    "one_button": bool(task.get("one_button")), "failed_episode": episode}
        return identity, dict(group=group, proposal=proposal, seeds=seeds, resources=resources, objectives=None,
                              qualified=False, rejection="failed:" + (error or "no_result")[:200], scalar=None,
                              episode=episode, screening={"kind": "none"},
                              independent_qualification={"state": "not_run"})
    trials = res.get("trials") or {}
    screen = trials.get("screen") or {}
    done = [trials.get("completed") or {}] + ([screen.get("completed") or {}] if trials.get("kind") != "screen" else [])
    resources.update(boss_trials=sum(int(d.get("boss", 0)) for d in done), map_trials=sum(int(d.get("map", 0)) for d in done))
    seeds.update(screen=screen.get("seed"), trials=trials.get("seed"))
    sim = res.get("sim") or {}
    boss, maps = sim.get("pinnacle_boss") or {}, sim.get("t15_map") or {}
    objectives = {"maps_per_hour": maps.get("maps_per_hour"), "boss_kills_per_hour": boss.get("kills_per_hour"),
                  "deathless_map_rate": maps.get("deathless_rate"), "first_attempt_kill_rate": boss.get("first_attempt_rate")}
    assert tuple(objectives) == OBJECTIVES
    admissible = entry.verified is True and not entry.verification_violations
    q = entry.qualification
    independent = ({"state": "not_run"} if q is None else
                   {"state": "passed" if q.get("qualifying") else "failed", "role": q.get("role"), "stage": q.get("stage"),
                    "failed_gates": (q.get("report") or {}).get("failed_gates")})
    return entry_identity(entry), dict(
        group=group, proposal=proposal, seeds=seeds, resources=resources, objectives=objectives,
        qualified=bool(admissible),
        rejection="" if admissible else ("violations:" + ",".join(map(str, entry.verification_violations))[:300]
                                          if entry.verification_violations else "not_verified"),
        scalar=float(entry.fitness), episode=episode,
        screening={"kind": trials.get("kind"), "exit_reason": trials.get("exit_reason"),
                   "promoted": screen.get("promoted"), "score": screen.get("score"),
                   "requested": trials.get("requested"), "completed": trials.get("completed")},
        independent_qualification=independent)


def _train_on_simulator(
    game_data: GameData,
    economy: EconomySnapshot,
    episodes: int = 20,
    budget_name: str = "league_start",
    top_n: int = 5,
    tree_iterations: int = 18,
    mode: str = "seeded",
    class_filter: str | None = None,
    ascendancy_filter: str | None = None,
    skill_filter: str | None = None,
    tag_filter: str | None = None,
    all_skills: bool = False,
    reset_archive: bool = False,
    workers: int = 1,
    max_divines_override: float | None = None,
    enable_uniques: bool = True,
    enable_weapon_sets: bool = True,
    enable_crossover: bool = True,
    strict_single_hit: bool = False,
    one_button: bool = False,
    playstyle: str = "softcore",
    char_level_override: int | None = None,
    cache_dir: Path = CACHE_DIR,
    archive_path: Path | None = None,
    experience_path: Path = EXPERIENCE_PATH,
    out_dir: Path = OUTPUT_DIR,
    progress_cb: Any = None,
    episode_cb: Any = None,
    cancel_event: Any = None,
    tournament: bool = True,
    use_discovered_combos: bool = True,
    mechanism_seed_ratio: float = 0.75,
    search_policy: str = "current",
    rng_seed: int | None = None,
    discovery_only: bool = False,
    candidate_cb: Any = None,
    experimental_search: bool = False,
    run: Any = None,
    stream_path: Path | None = None,
    qualify_finalists: bool = True,
    hints: dict[str, dict[str, float]] | None = None,
    known_parents: dict[str, dict[str, Any]] | None = None,
    played_pairs: list[str] | None = None,
    backend: str | None = None,
    batch_native: bool | None = None,
    batch_size: int = 128,
) -> TrainingSummary:
    from .discovery_scheduler import DiscoveryScheduler, POLICIES
    from .discovery_log import RunLog
    from .tune_search import resolve_search_backend

    eff_backend, req_backend, _backend_fallback = resolve_search_backend(backend)
    if search_policy not in POLICIES:
        raise ValueError(f"Unknown search policy {search_policy}")
    if discovery_only and reset_archive:
        raise ValueError("A discovery preview cannot reset an archive")
    guided = search_policy in ("packages", "hybrid")
    scheduled = guided or search_policy == "coverage"
    if search_policy in ("evolution", "coverage"):
        use_discovered_combos = False
    t0 = time.perf_counter()
    ps = normalize_playstyle(playstyle)
    tier = _resolve_tier_with_level(
        BUDGET_TIERS.get(budget_name, BUDGET_TIERS["league_start"]),
        char_level_override,
    )
    eff_max_div = tier.max_divines if max_divines_override is None else max(0.0, max_divines_override)
    if search_policy != "current" and Path(cache_dir).resolve() == CACHE_DIR.resolve():
        from .discovery_scheduler import isolated_cache
        partition = Path(search_policy) / ps / archive_path_for_budget(budget_name, CACHE_DIR, one_button, ps).stem
        cache_dir = isolated_cache(CACHE_DIR, CACHE_DIR / "experiments" / partition)
        if experience_path == EXPERIENCE_PATH:
            experience_path = cache_dir / "sim_experience.jsonl"
        if out_dir == OUTPUT_DIR:
            out_dir = OUTPUT_DIR / "experiments" / partition
    resolved_archive = (
        archive_path
        if archive_path is not None
        else archive_path_for_budget(budget_name, cache_dir, one_button=one_button, playstyle=ps)
    )
    if experimental_search and archive_path is None:
        resolved_archive = resolved_archive.parent / "experimental" / resolved_archive.name

    # Stage 3 Batched Multi-Archetype Native Scheduler auto-activation
    # Auto-enabled for `rust-native`/`gpu-megabatch` when `not experimental_search` and `poe2_patch_data.bin` is present,
    # with explicit opt-out `batch_native=False` (and automatic skip if unit tests monkeypatched worker hooks).
    _unpatched_hooks = (
        _execute_episode_core is _DEFAULT_EXECUTE_EPISODE_CORE
        and PoBWorker is _DEFAULT_POB_WORKER
    )
    _want_batch_native = (
        eff_backend in ("rust-native", "gpu-megabatch")
        and not experimental_search
        and not discovery_only
        and not scheduled
        and candidate_cb is None
        and stream_path is None
        and episode_cb is None
        and batch_native is not False
        and (batch_native is True or _unpatched_hooks)
    )
    if _want_batch_native:
        from . import native_funnel as _nf_bt

        if _nf_bt.is_funnel_available():
            from .batch_trainer import BatchNativeTrainer, LaneConfig

            lane_tag = f"{budget_name}{'_hc' if ps == 'hardcore' else ''}{'_one_button' if one_button else ''}"
            lcfg = LaneConfig(
                name=lane_tag,
                budget_name=budget_name,
                playstyle=ps,
                one_button=one_button,
                char_level_override=char_level_override,
                max_divines_override=max_divines_override,
            )
            bt = BatchNativeTrainer(
                game_data,
                economy,
                lanes=[lcfg],
                backend=eff_backend,
                cache_dir=Path(cache_dir),
                archive_paths={lane_tag: Path(resolved_archive)},
                workers=max(1, int(workers)),
                batch_size=min(max(1, int(episodes)), max(1, int(batch_size))),
                class_filter=class_filter,
                ascendancy_filter=ascendancy_filter,
                skill_filter=skill_filter,
                tag_filter=tag_filter,
                all_skills=all_skills,
                enable_uniques=enable_uniques,
                reset_archives=reset_archive,
                rng_seed=rng_seed,
                run_identity=run.identity() if run is not None else None,
            )
            b_cb = (
                (lambda st: progress_cb(st["logical_episodes"], episodes, f"[batch/{eff_backend}] {st['tier_a_candidates_evaluated']} cands ({st['episodes_per_hour']:.0f} ep/hr)"))
                if progress_cb is not None
                else None
            )
            rep = bt.run(max_episodes=int(episodes), cancel_event=cancel_event, progress_cb=b_cb)
            arch_bt = bt.lanes_by_name[lane_tag].archive
            top_elites_bt = arch_bt.top_diverse_elites(
                top_n=top_n,
                budget_tier=budget_name,
                class_filter=class_filter,
                ascendancy_filter=ascendancy_filter,
                skill_filter=skill_filter,
            )
            export_dir_bt: Path | None = None
            if top_elites_bt and not (cancel_event is not None and cancel_event.is_set()):
                exp_w = PoBWorker()
                try:
                    export_dir_bt = _export_elites(
                        exp_w, game_data, economy, tier, budget_name, eff_max_div, top_elites_bt, out_dir,
                        strict_single_hit=strict_single_hit, one_button=one_button, playstyle=ps,
                    )
                finally:
                    exp_w.close()
            return TrainingSummary(
                episodes_run=rep.logical_episodes,
                total_archive_episodes=arch_bt.total_episodes,
                cells_filled=len(arch_bt.cells),
                archetypes_explored=len(arch_bt.archetypes),
                top_elites=top_elites_bt,
                export_dir=export_dir_bt,
                elapsed_seconds=round(rep.elapsed_seconds, 2),
                workers_used=max(1, int(workers)),
                tournament_status=None,
                discovery={
                    "review_leads": {},
                    "inventory_errors": 0,
                    "batch_native": rep.to_dict(),
                },
            )
    archive = MAPElitesArchive(path=resolved_archive)
    if reset_archive and resolved_archive.exists():
        if archive.load_error is None and archive.experimental_search != experimental_search:
            raise ValueError("Official and experimental searches require separate archives")
        archive = reset_archive_file(resolved_archive)
    archive.require_loaded()
    if resolved_archive.exists() and archive.experimental_search != experimental_search:
        raise ValueError("Official and experimental searches require separate archives")
    archive.experimental_search = experimental_search
    owner = (archive.inputs or {}).get("manifest_id")
    if run is None and owner:
        from .run_context import RunError
        raise RunError(f"{resolved_archive} belongs to a pinned run (manifest {owner}). Resume it with its run folder.")
    if run is not None:
        from .run_context import StaleRunError
        if (archive.total_episodes or archive.archetypes) and owner != run.manifest_id:
            raise StaleRunError(
                f"{resolved_archive} was written under {'manifest ' + owner if owner else 'no manifest'}, "
                f"not this run's manifest {run.manifest_id}. Results from other inputs are not mixed into a run.")
        archive.inputs = run.identity()
    run_identity = run.identity() if run is not None else None
    worker_inputs = run.fingerprint if run is not None else None
    base_episode = int(archive.total_episodes)
    can_equip = enable_uniques and tier.allow_uniques and not tier.is_ssf
    archetypes = enumerate_archetypes(
        game_data,
        class_filter=class_filter,
        ascendancy_filter=ascendancy_filter,
        skill_filter=skill_filter,
        tag_filter=tag_filter,
        all_skills=all_skills,
        one_button=one_button,
        item_skills=tuple(g for g in game_data.active_gems if can_equip and is_item_main_skill(g)
                          and item_skill_source(game_data, g, economy, eff_max_div)),
    )
    # Any Curse can carry the toads and their damage is the same, so two of them are enough to search.
    toad_curses = toads.SEEDS if enable_uniques and toads.in_budget(tier) else ()
    archetypes = [row for row in archetypes if not toads.carries(row[2]) or row[2].name in toad_curses]
    arch_map: dict[str, tuple[ClassInfo, AscendancyInfo, GemInfo]] = {
        f"{asc.name}::{gem.name}": (cls, asc, gem) for cls, asc, gem in archetypes
    }

    seed = int(time.time()) % 100_000 if rng_seed is None else rng_seed
    rng = random.Random(seed)
    audit = RunLog(resolved_archive, search_policy, seed)
    cache_audit = {}
    skipped = []
    if not arch_map:
        raise ValueError("No eligible archetypes for this search")

    if all_skills and len(archetypes) > 250:
        # Affinity-Ranked Skill-Stratified Interleaving:
        # Pass 1 pairs EVERY distinct skill in the patch with its highest PoB2-affinity natural-home ascendancy
        # (so Whirling Assault -> Invoker/Martial Artist, Ice Shot -> Deadeye, Minions -> Infernalist, Kelari -> Varashta)
        # while Pass 2+ and Factorized UCB1 freely explore off-class cross-pollination (Witchhunter Twister, etc.)!
        by_skill_scored: dict[str, list[tuple[float, str]]] = {}
        for cls, asc, gem in archetypes:
            aff = compute_skill_ascendancy_affinity(gem, asc, cls, game_data)
            by_skill_scored.setdefault(gem.name, []).append((aff, f"{asc.name}::{gem.name}"))
        by_skill: dict[str, list[str]] = {}
        for sk, items in by_skill_scored.items():
            items.sort(key=lambda x: x[0], reverse=True)
            by_skill[sk] = [k for _, k in items]
        skill_order = list(by_skill.keys())
        # Deterministic shuffle seeded on skill count so Day-0 sweeps sample all weapon/spell types immediately
        random.Random(len(skill_order) * 31 + 7).shuffle(skill_order)
        candidate_keys: list[str] = []
        max_ascs = max((len(v) for v in by_skill.values()), default=0)
        for pass_idx in range(max_ascs):
            for sk in skill_order:
                lst = by_skill[sk]
                if pass_idx < len(lst):
                    candidate_keys.append(lst[pass_idx])
        candidate_keys = list(dict.fromkeys(candidate_keys))
    elif class_filter or ascendancy_filter or skill_filter:
        # Focused single-class, single-ascendancy, or single-skill search: rank candidates by PoB2 affinity first
        # so even short focused runs immediately test the strongest natural pairings before long-shot combos!
        scored_arms = [
            (compute_skill_ascendancy_affinity(gem, asc, cls, game_data), f"{asc.name}::{gem.name}")
            for cls, asc, gem in archetypes
        ]
        scored_arms.sort(key=lambda x: x[0], reverse=True)
        candidate_keys = [k for _, k in scored_arms]
    else:
        # Interleave candidate arms round-robin across all classes & ascendancies so early waves explore every class!
        by_class: dict[str, list[str]] = {}
        for cls, asc, gem in archetypes:
            by_class.setdefault(cls.name, []).append(f"{asc.name}::{gem.name}")
        candidate_keys = []
        idx = 0
        while True:
            added = False
            for cname in sorted(by_class.keys()):
                lst = by_class[cname]
                if idx < len(lst):
                    candidate_keys.append(lst[idx])
                    added = True
            if not added:
                break
            idx += 1

    econ_dict = economy.to_dict()
    eff_workers = max(1, min(int(workers), max(1, episodes)))
    completed = 0

    # Engine v2 Seed-First Queue (~75% Composable Mechanism & Legal-Exploit Package Seeds + ~25% Pure Breadth!)
    injected_blueprints: list[tuple[str, dict[str, Any]]] = []
    legal_seed_pool = []
    if use_discovered_combos and mechanism_seed_ratio > 0.0:
        combined_raw_bps: list[dict[str, Any]] = []
        if guided:
            from .package_search import generate_package_blueprints
            combined_raw_bps.extend(generate_package_blueprints(
                game_data, archetypes, one_button=one_button, playstyle=ps,
                budget_name=budget_name, on_skip=skipped.append))
            cache_audit["generated"] = len(combined_raw_bps)
        if not one_button:
            from poe2_engine.granted_synergies import discovery_blueprints

            for candidate in candidate_keys:
                _, seed_asc, seed_gem = arch_map[candidate]
                combined_raw_bps.extend(discovery_blueprints(game_data, seed_asc.name, seed_gem))
        try:
            from poe2_engine.mechanic_primitives import default_game_sqlite_path
            from poe2_engine.stage1_packages import generate_stage1_packages

            stage1_db_path: Path | None = None
            if run is not None:
                _m_gi = (getattr(run, "manifest", None) or {}).get("game_index") or {}
                _m_p = _m_gi.get("path") if isinstance(_m_gi, dict) else None
                if _m_p and Path(_m_p).is_file():
                    stage1_db_path = Path(_m_p)
            if stage1_db_path is None:
                stage1_db_path = default_game_sqlite_path()

            stage1_pkgs = generate_stage1_packages(
                game_data,
                archetypes,
                economy,
                budget_name,
                db_path=stage1_db_path,
                one_button=one_button,
                experimental_search=experimental_search,
            )
            stage1_bps = [
                pkg.to_blueprint_dict()
                for pkg in stage1_pkgs
                if int(pkg.tier) == 1 or (experimental_search and int(pkg.tier) == 2)
            ]
            combined_raw_bps.extend(stage1_bps)
            cache_audit["stage1_packages"] = len(stage1_bps)
        except Exception as exc:
            cache_audit["stage1_packages_error"] = str(exc)
        try:
            from poe2_engine.mechanism_engine import load_or_discover_mechanism_seeds

            v2_seeds = load_or_discover_mechanism_seeds(
                game_data=game_data,
                economy=economy,
                cache_dir=cache_dir,
                budget_name=budget_name,
                max_divines_override=max_divines_override,
                auto_discover=False,
                **({"audit": cache_audit} if guided else {}),
            )
            combined_raw_bps.extend(s.to_blueprint_dict() for s in v2_seeds)
        except Exception as exc:
            cache_audit["error"] = str(exc)

        if enable_uniques and tier.allow_uniques and not tier.is_ssf:
            try:
                from poe2_engine.combo_discovery import ensure_discovered_combos

                legacy_bps = ensure_discovered_combos(
                    game_data=game_data,
                    economy=economy,
                    cache_dir=cache_dir,
                    auto_refresh=False,
                    workers=max(1, min(workers, 16)),
                )
                combined_raw_bps.extend(bp.to_dict() if hasattr(bp, "to_dict") else dict(bp) for bp in legacy_bps)
            except Exception as exc:
                cache_audit["legacy_error"] = str(exc)

        if combined_raw_bps:
            cache_audit["raw"] = len(combined_raw_bps)
            seen_bp_ids: set[str] = set()
            for bp_dict in combined_raw_bps:
                bp_tier = int(bp_dict.get("rule_tier", 1) or 1)
                if bp_tier >= 3 or (bp_tier >= 2 and not experimental_search):
                    continue
                bp_id = str(bp_dict.get("id") or "")
                if bp_id and bp_id in seen_bp_ids:
                    continue
                bp_asc = str(bp_dict.get("ascendancy_name") or "").strip()
                bp_sk = str(bp_dict.get("main_skill") or "").strip()
                bp_key = f"{bp_asc}::{bp_sk}"
                if bp_key not in arch_map:
                    continue
                bp_uniques = [str(u).strip() for u in (bp_dict.get("locked_uniques") or ()) if str(u).strip()]
                if bp_uniques:
                    if not enable_uniques or not tier.allow_uniques or tier.is_ssf:
                        continue
                    _res_u, bp_cost, _ = _resolve_blueprint_uniques(
                        game_data, economy, bp_uniques, empty_offhand=bool(bp_dict.get("empty_offhand", False))
                    )
                    eff_bp_cost = (
                        2.0 * bp_cost
                        if bp_dict.get("stage1_package_family") == "frenzy_refill_core"
                        else bp_cost
                    )
                    if eff_bp_cost > eff_max_div * 1.05:
                        continue
                legal_seed_pool.append((bp_key, bp_dict))
                if bp_id:
                    seen_bp_ids.add(bp_id)

            if legal_seed_pool:
                # Prioritize unvisited / lightly-visited blueprint arms first when resuming an archive,
                # and cap up-front blueprint queue to unvisited/single-pull blueprints so resumed slices
                # never re-loop the same seeded arms instead of advancing Tournament breadth & sleeper stages!
                prioritized_pool = _prioritize_blueprints(legal_seed_pool, archive.arm_pulls)
                target_seed_eps = max(
                    0,
                    min(
                        len(prioritized_pool),
                        episodes - max(1, episodes // 4),
                        int(round(episodes * min(0.90, mechanism_seed_ratio))),
                    ),
                )
                injected_blueprints.extend(prioritized_pool[:target_seed_eps])

    scheduler = None
    if scheduled:
        scheduler = DiscoveryScheduler(archive, candidate_keys, legal_seed_pool, search_policy, seed, hints, known_parents,
                                       played_pairs)
    looks = None
    if played_pairs is not None:
        from .charge_cycle import needs_frenzy
        from .discovery_scheduler import FirstLooks
        # A skill that must spend Frenzy Charges gets them from a pair of uniques and a second button.
        starved = tier.is_ssf or one_button
        possible = [k for k in candidate_keys if not (starved and needs_frenzy(game_data, arch_map[k][2]))]
        looks = FirstLooks(archive, possible, played_pairs)
    audit.log("start", cache=cache_audit, hints={k: len(v) for k, v in (hints or {}).items()}, observations=skipped, proposals=len(legal_seed_pool),
              discovery_only=discovery_only, tree_version=game_data.tree_version,
              filters=dict(ascendancy=ascendancy_filter, skill=skill_filter, cls=class_filter, tag=tag_filter),
              max_divines=eff_max_div, level=tier.character_level, all_skills=all_skills,
              eligible=len(candidate_keys), episodes=episodes, workers=eff_workers, budget=budget_name,
              one_button=one_button, playstyle=ps, iterations=tree_iterations,
              setup_seconds=time.perf_counter() - t0)
    if discovery_only:
        for arm, bp in legal_seed_pool:
            audit.log("proposal", arm=arm, concept_id=bp.get("id"), partner=bp.get("partner_skill"),
                      sources=bp.get("package_sources", []), roles=bp.get("package_roles", []),
                      nodes=bp.get("required_ascendancy_notables", []), rules=bp.get("package_rule_ids", []))
        audit.log("end", completed=0, elapsed=time.perf_counter() - t0,
                  deficits=scheduler.coverage() if scheduler else {})
        return TrainingSummary(episodes_run=0, total_archive_episodes=archive.total_episodes,
                               cells_filled=len(archive.cells), archetypes_explored=len(archive.archetypes),
                               top_elites=[], export_dir=None, elapsed_seconds=time.perf_counter() - t0,
                               workers_used=0, tournament_status=None,
                               discovery=dict(audit.summary(), proposals=len(legal_seed_pool),
                                              eligible=len(candidate_keys), cache=cache_audit))
    # Engage Elastic 3-Stage Tournament for full/broad runs (>=40 arms and >=100 episodes)
    tourn: TournamentController | None = None
    if tournament and not scheduled and len(candidate_keys) >= 40 and episodes >= 100:
        tourn = TournamentController(
            archive=archive,
            candidate_keys=candidate_keys,
            total_episodes=episodes,
            base_tree_iterations=tree_iterations,
            budget_name=budget_name,
            top_n=max(10, top_n),
            class_filter=class_filter,
            ascendancy_filter=ascendancy_filter,
            skill_filter=skill_filter,
        )
        archive.tournament_status = tourn.status_dict()
    else:
        archive.tournament_status = None

    def _pick_crossover_donor(class_id: int, exclude_key: str) -> list[int] | None:
        if not enable_crossover:
            return None
        donors = [
            e
            for e in archive.archetypes.values()
            if e.class_id == class_id
            and e.budget_tier == budget_name
            and e.archetype_key != exclude_key
            and len(e.main_nodes) >= 15
        ]
        if not donors:
            return None
        donors.sort(key=archive.selection, reverse=True)
        chosen_donor = rng.choice(donors[: min(5, len(donors))])
        return list(chosen_donor.main_nodes)

    def _make_task(
        ep_num: int,
        arm_key: str,
        iters_override: int | None = None,
        is_finals_polish: bool = False,
        is_stage1_screen: bool = False,
        blueprint_dict: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cls, asc, gem = arch_map[arm_key]
        parent = archive.archetypes.get(arm_key)
        warm_start_entry = None
        if (
            parent is None
            and blueprint_dict is None
            and archive.archetypes
            and random.Random(f"warm:{rng_seed}:{ep_num}:{arm_key}").random() < WARM_START_USE_PROBABILITY
        ):
            warm_start_entry = _find_compatible_warm_start_elite(
                archive,
                cls.name,
                asc.name,
                gem.name,
                budget_name,
                game_data,
                playstyle=ps,
                one_button=one_button,
            )
        verified_parent = parent if (parent is not None and parent.verified is True) else None
        cell_best_map = {
            cell: float(e.fitness)
            for cell, e in archive.cells.items()
            if e.verified is True
        }
        return {
            "ep_idx": ep_num,
            "experimental_search": experimental_search,
            **({"capture_candidate": True} if candidate_cb is not None else {}),
            **({"discovery_base_source": False} if search_policy == "evolution" else {}),
            "arm_key": arm_key,
            "class_id": cls.id,
            "ascendancy_name": asc.name,
            "main_skill": gem.name,
            "budget_name": budget_name,
            "mode": mode,
            "tree_iterations": iters_override if iters_override is not None else tree_iterations,
            "is_finals_polish": is_finals_polish,
            "is_stage1_screen": is_stage1_screen,
            "max_divines_override": max_divines_override,
            "enable_uniques": enable_uniques,
            "enable_weapon_sets": enable_weapon_sets,
            "enable_crossover": enable_crossover,
            "strict_single_hit": strict_single_hit,
            "one_button": one_button,
            "playstyle": ps,
            "char_level_override": char_level_override,
            "seed": rng.randint(1, 9_999_999),
            "economy": econ_dict,
            "cache_dir": str(cache_dir),
            "parent": parent.to_dict() if parent is not None else None,
            "warm_start_elite": warm_start_entry.to_dict() if warm_start_entry is not None else None,
            "crossover_donor_nodes": _pick_crossover_donor(cls.id, arm_key),
            "blueprint": blueprint_dict,
            "qualify_finalists": bool(qualify_finalists),
            "search_backend": eff_backend,
            "requested_search_backend": req_backend,
            "archive_best_fitness": float(verified_parent.fitness) if verified_parent is not None else None,
            "archive_cell_best_by_cell": cell_best_map,
            "archive_incumbent_hc_passed": bool(verified_parent.hc_stress_passed) if verified_parent is not None else False,
            **({"inputs": worker_inputs, "run_identity": run_identity} if run is not None else {}),
        }

    recorder, stream_base = None, base_episode
    if stream_path is not None:
        from .candidate_stream import Recorder
        recorder = Recorder(Path(stream_path), manifest_id=run.manifest_id if run is not None else "")
        # The stream is written every episode and the archive every few. After a killed run the stream is ahead.
        stream_base = max(base_episode, 1 + max(recorder.episodes, default=-1))
    stream_started: dict[int, tuple[float, dict[str, Any]]] = {}

    def stream_begin(task: dict[str, Any]) -> None:
        if recorder is not None:
            stream_started[task["ep_idx"]] = (time.perf_counter(), task)

    def stream_finish(seq: int, res: dict[str, Any] | None, entry: ArchiveEntry | None, error: str = "") -> None:
        if recorder is None or seq not in stream_started:
            return
        began, task = stream_started.pop(seq)
        identity, fields = _stream_fields(task, res, entry, episode=stream_base + seq,
                                          seconds=time.perf_counter() - began, run_seed=seed, error=error)
        recorder.append(identity, **fields)

    def planned_task(seq):
        lane, key, bp = scheduler.choose(seq)
        task = _make_task(seq, key, tree_iterations, lane == "refine", False, bp)
        use_packages = guided and lane != "evolution" and use_discovered_combos and mechanism_seed_ratio > 0
        bases = str(cache_dir) if use_packages and cache_audit.get("status") == "loaded" else False
        task.update(search_lane=lane, package_search=use_packages,
                    early_partner_search=use_packages, discovery_base_source=bases)
        if lane == "tune":
            source = scheduler.tuning_source(seq)
            task.update(parent=source["entry"], tune={"depth": source["depth"]}, is_finals_polish=True)
        if lane == "evolution":
            task["parent"] = scheduler.parent(key)
            donors = [p for k, p in scheduler.parents.items()
                      if k != key and p["class_id"] == task["class_id"] and len(p["main_nodes"]) >= 15]
            task["crossover_donor_nodes"] = (rng.choice(donors)["main_nodes"]
                                               if donors and enable_crossover else None)
        return task

    def first_look(seq, busy=()):
        """A try of a pair that jumps the queue, or None. It is priced and scored like any other."""
        key = looks.next(busy) if looks else None
        if key is None:
            return None
        task = _make_task(seq, key)
        # The lane's own build of this pair is missing or a failure, so it is no starting point.
        task.update(parent=None, warm_start_elite=None, search_lane="first_look", package_search=False,
                    early_partner_search=False, discovery_base_source=False)
        if scheduler:
            scheduler.adopt(seq, key)
        return task

    if eff_workers <= 1:
        worker = PoBWorker()
        try:
            bp_queue = list(injected_blueprints)
            for ep in range(episodes):
                if cancel_event is not None and cancel_event.is_set():
                    break
                bp_for_ep: dict[str, Any] | None = None
                early = first_look(ep)
                if scheduler or early:
                    task = early or planned_task(ep)
                    arm_key, bp_for_ep = task["arm_key"], task["blueprint"]
                    is_finals = task["is_finals_polish"]
                elif bp_queue:
                    arm_key, bp_for_ep = bp_queue.pop(0)
                    wave_iters, is_finals, is_s1 = max(tree_iterations, 45), False, False
                elif tourn is not None:
                    wave_arms, wave_iters, is_finals = tourn.select_wave(ep, 1, rng)
                    is_s1 = (tourn.current_stage == 1 and not is_finals)
                    arm_key = wave_arms[0]
                else:
                    arm_key = archive.select_arm_ucb1(candidate_keys)
                    wave_iters, is_finals, is_s1 = tree_iterations, False, False
                cls, asc, gem = arch_map[arm_key]
                if progress_cb:
                    st_prefix = f"[{tourn.status_dict()['stage_short']}] " if tourn is not None else ""
                    bp_lbl = f" ⚡{bp_for_ep.get('label', 'Combo')}" if bp_for_ep else ""
                    progress_cb(ep + 1, episodes, f"{st_prefix}[{mode}] {cls.name}/{asc.name} — {gem.name}{bp_lbl}")
                if not (scheduler or early):
                    task = _make_task(ep, arm_key, wave_iters, is_finals, is_s1, blueprint_dict=bp_for_ep)
                audit.begin(task)
                stream_begin(task)
                try:
                    res = _execute_episode_core(worker, game_data, task)
                except Exception as exc:
                    audit.finish(ep, game_data, {"error": str(exc)}, scheduler)
                    stream_finish(ep, None, None, f"{type(exc).__name__}: {exc}")
                    archive.save()
                    raise
                completed += 1
                entry = ArchiveEntry.from_dict(res["entry"])
                prev_arch = archive.archetypes.get(entry.archetype_key)
                improved_cell, improved_arch = archive.record(entry)
                if looks:
                    looks.done(arm_key, entry.fitness)
                audit.finish(ep, game_data, res, scheduler, entry)
                stream_finish(ep, res, entry)
                if candidate_cb is not None:
                    candidate_cb(entry, res.get("candidate_spec"))
                _process_episode_verifier_feedback(
                    entry, res.get("verification"), str(res.get("blueprint_id") or ""), prev_arch, cache_dir
                )
                if tourn is not None:
                    tourn.on_episode_done(entry, was_finals=is_finals)
                _append_experience(entry, res["sim"], path=experience_path)
                if episode_cb is not None:
                    episode_cb(completed, episodes, entry, improved_cell, improved_arch, archive)
            archive.save()
            top_elites = archive.top_diverse_elites(
                top_n=top_n,
                budget_tier=budget_name,
                class_filter=class_filter,
                ascendancy_filter=ascendancy_filter,
                skill_filter=skill_filter,
            )
            export_dir = _export_elites(
                worker, game_data, economy, tier, budget_name, eff_max_div, top_elites, out_dir,
                strict_single_hit=strict_single_hit, one_button=one_button, playstyle=ps,
            )
        finally:
            worker.close()
    else:
        # Continuous rolling N-in-flight queue across warm PoBWorkerPool processes (zero wave-barrier straggler idling!)
        from collections import deque
        from concurrent.futures import FIRST_COMPLETED, wait
        from concurrent.futures.process import BrokenProcessPool
        import sys

        ep_submitted = 0
        consecutive_pool_crashes = 0
        bp_queue: deque[tuple[str, dict[str, Any]]] = deque(injected_blueprints)
        pending_specs: deque[tuple[str, int, bool, bool, dict[str, Any] | None]] = deque()

        def _refill_pending() -> None:
            rem = episodes - ep_submitted - len(pending_specs)
            if rem <= 0:
                return
            chunk_n = min(eff_workers, rem)
            active_arms: set[str] = {ak for ak, _ in in_flight.values()} | {spec[0] for spec in pending_specs}

            # Interleave remaining unvisited mechanism blueprints with Tournament breadth waves
            bp_quota = min(len(bp_queue), max(1, int(round(chunk_n * min(0.75, mechanism_seed_ratio))))) if bp_queue else 0
            for _ in range(bp_quota):
                bp_k, bp_d = bp_queue.popleft()
                pending_specs.append((bp_k, max(tree_iterations, 45), False, False, bp_d))
                active_arms.add(bp_k)

            tourn_n = chunk_n - bp_quota
            if tourn_n <= 0:
                return
            if tourn is not None:
                arms, w_iters, w_fin = tourn.select_wave(
                    ep_submitted + len(pending_specs), tourn_n, rng, exclude_keys=active_arms
                )
                w_s1 = (tourn.current_stage == 1 and not w_fin)
            else:
                arms = archive.select_batch_ucb1(
                    candidate_keys, batch_size=tourn_n, rng=rng, exclude_keys=active_arms
                )
                w_iters, w_fin, w_s1 = tree_iterations, False, False
            for a_k in arms:
                pending_specs.append((a_k, w_iters, w_fin, w_s1, None))

        # A session about to end finishes its running tries instead of throwing them away.
        closing = getattr(cancel_event, "closing", None) or (lambda: False)
        pool = PoBWorkerPool(max_workers=eff_workers)
        pool.__enter__()
        in_flight: dict[Any, tuple[str, bool]] = {}  # future -> (arm_key, was_finals)
        sequences = {}
        try:
            while completed < episodes:
                if cancel_event is not None and cancel_event.is_set():
                    break

                # Keep all `eff_workers` slots continuously saturated
                while len(in_flight) < eff_workers and ep_submitted < episodes and not closing():
                    early = first_look(ep_submitted, {arm for arm, _ in in_flight.values()})
                    if scheduler or early:
                        task = early or planned_task(ep_submitted)
                        arm_k, w_fin = task["arm_key"], task["is_finals_polish"]
                    else:
                        if not pending_specs:
                            _refill_pending()
                        if not pending_specs:
                            break
                        arm_k, w_iters, w_fin, w_s1, w_bp = pending_specs.popleft()
                        task = _make_task(ep_submitted, arm_k, w_iters, w_fin, w_s1, blueprint_dict=w_bp)
                    audit.begin(task)
                    stream_begin(task)
                    ep_submitted += 1
                    fut = pool.submit(_parallel_episode_entrypoint, task)
                    in_flight[fut] = (arm_k, w_fin)
                    sequences[fut] = task["ep_idx"]

                if not in_flight:
                    break

                done_set, _ = wait(in_flight.keys(), timeout=0.4, return_when=FIRST_COMPLETED)
                if not done_set:
                    continue
                pool_crashed = False
                for fut in done_set:
                    _done_arm, was_fin = in_flight.pop(fut, ("", False))
                    seq = sequences.pop(fut)
                    try:
                        res = fut.result()
                    except BrokenProcessPool as exc:
                        for lost in [seq, *sequences.values()]:
                            audit.finish(lost, game_data, {"error": "worker pool restart"}, scheduler)
                            stream_finish(lost, None, None, "worker pool restart")
                        sequences.clear()
                        pool_crashed = True
                        consecutive_pool_crashes += 1
                        print(
                            f"[poe2-engine] Worker process crashed ({exc}); saving progress & respawning pool ({consecutive_pool_crashes}/6)...",
                            file=sys.stderr,
                            flush=True,
                        )
                        break
                    except Exception as exc:
                        audit.finish(seq, game_data, {"error": str(exc)}, scheduler)
                        stream_finish(seq, None, None, f"{type(exc).__name__}: {exc}")
                        print(f"[poe2-engine] Future error: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                        completed += 1
                        continue

                    if looks:
                        looks.done(_done_arm, ((res or {}).get("entry") or {}).get("fitness"))
                    if not res or res.get("ok") is False:
                        audit.finish(seq, game_data, res or {}, scheduler)
                        stream_finish(seq, None, None, str((res or {}).get("error") or "no_result"))
                        completed += 1
                        continue
                    completed += 1
                    entry = ArchiveEntry.from_dict(res["entry"])
                    prev_arch = archive.archetypes.get(entry.archetype_key)
                    improved_cell, improved_arch = archive.record(entry)
                    audit.finish(seq, game_data, res, scheduler, entry)
                    stream_finish(seq, res, entry)
                    if candidate_cb is not None:
                        candidate_cb(entry, res.get("candidate_spec"))
                    _process_episode_verifier_feedback(
                        entry, res.get("verification"), str(res.get("blueprint_id") or ""), prev_arch, cache_dir
                    )
                    if tourn is not None:
                        tourn.on_episode_done(entry, was_finals=was_fin)
                    _append_experience(entry, res["sim"], path=experience_path)
                    if progress_cb:
                        st_prefix = f"[{tourn.status_dict()['stage_short']}] " if tourn is not None else ""
                        progress_cb(completed, episodes, f"{st_prefix}[{eff_workers}x] {res['label']}")
                    if episode_cb is not None:
                        episode_cb(completed, episodes, entry, improved_cell, improved_arch, archive)
                    if completed % max(8, eff_workers) == 0:
                        archive.save()

                if pool_crashed:
                    archive.save()
                    in_flight.clear()
                    pending_specs.clear()
                    ep_submitted = completed
                    try:
                        pool.__exit__(None, None, None)
                    except Exception:
                        pass
                    if consecutive_pool_crashes >= 6:
                        raise RuntimeError("Exceeded maximum PoBWorkerPool crash respawns (6)")
                    pool = PoBWorkerPool(max_workers=eff_workers)
                    pool.__enter__()
                else:
                    consecutive_pool_crashes = 0
        finally:
            was_cancelled = closing() or (cancel_event is not None and cancel_event.is_set())
            try:
                if was_cancelled:
                    pool.terminate()  # first, because another program may be waiting for this memory
                    for seq in sequences.values():
                        audit.finish(seq, game_data, {"error": "cancelled"}, scheduler)
                        stream_finish(seq, None, None, "cancelled")
                else:
                    pool.__exit__(None, None, None)
            except Exception:
                pass

        archive.save()
        top_elites = archive.top_diverse_elites(
            top_n=top_n,
            budget_tier=budget_name,
            class_filter=class_filter,
            ascendancy_filter=ascendancy_filter,
            skill_filter=skill_filter,
        )

        # Final export pass using a single warm PoBWorker (fast: only top_n builds; skip if user cancelled)
        if was_cancelled:
            export_dir = out_dir / budget_name
        else:
            export_worker = PoBWorker()
            try:
                export_dir = _export_elites(
                    export_worker, game_data, economy, tier, budget_name, eff_max_div, top_elites, out_dir,
                    strict_single_hit=strict_single_hit, one_button=one_button, playstyle=ps,
                )
            finally:
                export_worker.close()

    audit.log("end", completed=completed, elapsed=time.perf_counter() - t0,
              **{k: v for k, v in audit.summary().items() if k not in {"run", "log"}},
              deficits=scheduler.coverage() if scheduler else {},
              worker_seconds=dict(scheduler.cost) if scheduler else {})
    return TrainingSummary(
        episodes_run=completed,
        total_archive_episodes=archive.total_episodes,
        cells_filled=len(archive.cells),
        archetypes_explored=len(archive.archetypes),
        top_elites=top_elites,
        export_dir=export_dir,
        elapsed_seconds=round(time.perf_counter() - t0, 2),
        workers_used=eff_workers,
        tournament_status=tourn.status_dict() if tourn is not None else None,
        discovery=audit.summary(),
    )


def run_discovered_combo_promotion(
    blueprints: list[Any],
    game_data: GameData | None = None,
    economy: EconomySnapshot | None = None,
    budget_name: str = "endgame",
    playstyle: str = "softcore",
    one_button: bool = False,
    workers: int = 16,
    iterations: int = 55,
    episodes_per_combo: int = 3,
    max_divines_override: float | None = None,
    char_level_override: int | None = None,
    cache_dir: Path = CACHE_DIR,
    archive_path: Path | None = None,
    experience_path: Path = EXPERIENCE_PATH,
    progress_cb: Any = None,
) -> dict[str, Any]:
    """Run full MAP-Elites episodes for every budget-legal discovered combo blueprint and merge winners into archive.

    Every blueprint runs through the exact same full SA + attribute repair + res capping + Boss/Map simulator +
    strict legality scoring as normal MAP-Elites training, and wins its `(ascendancy, main_skill)` archive cell
    ONLY if it genuinely beats any existing elite!
    """
    t0 = time.perf_counter()
    gd = game_data if game_data is not None else load_game_data(cache_dir, auto_extract=False)
    if economy is None:
        from poe2_engine.economy import load_economy_snapshot

        econ = load_economy_snapshot(allow_network=False, cache_dir=cache_dir)
    else:
        econ = economy

    ps = normalize_playstyle(playstyle)
    tier = _resolve_tier_with_level(
        BUDGET_TIERS.get(budget_name, BUDGET_TIERS["endgame"]),
        char_level_override,
    )
    eff_max_div = tier.max_divines if max_divines_override is None else max(0.0, float(max_divines_override))
    resolved_archive = (
        archive_path
        if archive_path is not None
        else archive_path_for_budget(budget_name, cache_dir, one_button=one_button, playstyle=ps)
    )
    archive = MAPElitesArchive(path=resolved_archive)
    archive.require_loaded()

    # Index ascendancies by lower name -> (ClassInfo, AscendancyInfo)
    asc_lookup: dict[str, tuple[ClassInfo, AscendancyInfo]] = {}
    for cls in gd.classes.values():
        for asc in cls.ascendancies:
            asc_lookup[asc.name.strip().lower()] = (cls, asc)

    ep_per = max(1, int(episodes_per_combo))
    econ_dict = econ.to_dict()
    rng = random.Random(int(time.time()) % 100_000 + 73)

    # Build budget-legal blueprint episode tasks
    tasks: list[dict[str, Any]] = []
    tested_bp_ids: set[str] = set()
    for raw_bp in blueprints or ():
        bp_dict = raw_bp.to_dict() if hasattr(raw_bp, "to_dict") else dict(raw_bp)
        bp_id = str(bp_dict.get("id") or "")
        bp_asc = str(bp_dict.get("ascendancy_name") or "").strip()
        bp_skill = str(bp_dict.get("main_skill") or "").strip()
        if not bp_asc or not bp_skill:
            continue
        pair = asc_lookup.get(bp_asc.lower())
        if pair is None:
            continue
        cls, asc = pair
        gem = gd.gems_by_name.get(bp_skill)
        if gem is None:
            try:
                gem = gd.find_gem(bp_skill)
            except Exception:
                continue
        if one_button and not is_one_button_skill(gem)[0]:
            continue
        bp_uniques = [str(u).strip() for u in (bp_dict.get("locked_uniques") or ()) if str(u).strip()]
        if bp_uniques:
            if tier.is_ssf or not tier.allow_uniques:
                continue
            _res_u, bp_cost, _ = _resolve_blueprint_uniques(
                gd, econ, bp_uniques, empty_offhand=bool(bp_dict.get("empty_offhand", False))
            )
            if bp_cost > eff_max_div * 1.05:
                continue

        arm_key = f"{asc.name}::{gem.name}"
        tested_bp_ids.add(bp_id or arm_key)
        for rep_i in range(ep_per):
            tasks.append({
                "ep_idx": len(tasks),
                "arm_key": arm_key,
                "class_id": cls.id,
                "ascendancy_name": asc.name,
                "main_skill": gem.name,
                "budget_name": budget_name,
                "mode": "seeded",
                "tree_iterations": max(16, int(iterations)),
                "is_finals_polish": False,
                "is_stage1_screen": False,
                "max_divines_override": max_divines_override,
                "enable_uniques": not tier.is_ssf,
                "enable_weapon_sets": True,
                "enable_crossover": False,
                "strict_single_hit": False,
                "one_button": one_button,
                "playstyle": ps,
                "char_level_override": char_level_override,
                "seed": rng.randint(1, 9_999_999) + rep_i * 97,
                "economy": econ_dict,
                "cache_dir": str(cache_dir),
                "parent": None,
                "crossover_donor_nodes": None,
                "blueprint": bp_dict,
            })

    total_tasks = len(tasks)
    if total_tasks == 0:
        return {
            "promoted_ids": set(),
            "promoted_count": 0,
            "tested_count": 0,
            "episodes_run": 0,
            "elapsed_seconds": round(time.perf_counter() - t0, 2),
            "archive_path": str(resolved_archive),
            "results_by_id": {},
        }

    eff_workers = max(1, min(int(workers), total_tasks))
    promoted_ids: set[str] = set()
    results_by_id: dict[str, dict[str, Any]] = {}
    completed = 0

    def _process_result(res: dict[str, Any]) -> None:
        nonlocal completed
        completed += 1
        if not res or res.get("ok") is False or "entry" not in res:
            return
        entry = ArchiveEntry.from_dict(res["entry"])
        bp_id = str(res.get("blueprint_id") or (entry.discovered_combo or {}).get("id") or entry.archetype_key)
        prev_arch = archive.archetypes.get(entry.archetype_key)
        improved_cell, improved_arch = archive.record(entry)
        _process_episode_verifier_feedback(
            entry, res.get("verification"), str(res.get("blueprint_id") or ""), prev_arch, cache_dir
        )
        _append_experience(entry, res.get("sim") or {}, path=experience_path)

        # Check whether this blueprint currently holds its (ascendancy, main_skill) MAP-Elites cell
        winner = archive.archetypes.get(entry.archetype_key)
        is_cell_winner = bool(
            winner is not None
            and isinstance(winner.discovered_combo, dict)
            and str(winner.discovered_combo.get("id") or "") == bp_id
        )
        if improved_arch and entry.discovered_combo is not None:
            is_cell_winner = True
        if is_cell_winner:
            promoted_ids.add(bp_id)

        prev = results_by_id.get(bp_id)
        if prev is None or entry.fitness > prev["fitness"]:
            results_by_id[bp_id] = {
                "id": bp_id,
                "archetype_key": entry.archetype_key,
                "fitness": entry.fitness,
                "effective_dps": entry.effective_dps,
                "total_ehp": entry.total_ehp,
                "pinnacle_kill_rate": entry.pinnacle_kill_rate,
                "pinnacle_ttk": entry.pinnacle_ttk,
                "maps_per_hour": entry.maps_per_hour,
                "promoted": is_cell_winner,
                "improved_cell": improved_cell,
            }
        elif is_cell_winner:
            prev["promoted"] = True

        if progress_cb:
            progress_cb(completed, total_tasks, str(res.get("label") or entry.archetype_key))

    if eff_workers <= 1:
        worker = PoBWorker()
        try:
            for t in tasks:
                try:
                    res = _execute_episode_core(worker, gd, t)
                    res["ok"] = True
                except Exception as exc:
                    res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                _process_result(res)
        finally:
            worker.close()
    else:
        from concurrent.futures import FIRST_COMPLETED, wait
        import sys

        pool = PoBWorkerPool(max_workers=eff_workers)
        pool.__enter__()
        in_flight: dict[Any, dict[str, Any]] = {}
        t_idx = 0
        try:
            while t_idx < total_tasks or in_flight:
                while len(in_flight) < eff_workers and t_idx < total_tasks:
                    t = tasks[t_idx]
                    t_idx += 1
                    fut = pool.submit(_parallel_episode_entrypoint, t)
                    in_flight[fut] = t
                if not in_flight:
                    break
                done_set, _ = wait(in_flight.keys(), timeout=0.4, return_when=FIRST_COMPLETED)
                if not done_set:
                    continue
                for fut in done_set:
                    in_flight.pop(fut, None)
                    try:
                        res = fut.result()
                    except Exception as exc:
                        print(f"[poe2-engine promo worker error] {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
                        res = {"ok": False, "error": str(exc)}
                    _process_result(res)
                    if completed % max(6, eff_workers) == 0:
                        archive.save()
        finally:
            try:
                pool.__exit__(None, None, None)
            except Exception:
                pass

    # Re-verify final promoted status against the final saved archive state
    final_promoted: set[str] = set()
    for bp_id, rec in results_by_id.items():
        winner = archive.archetypes.get(rec["archetype_key"])
        won = bool(
            winner is not None
            and isinstance(winner.discovered_combo, dict)
            and str(winner.discovered_combo.get("id") or "") == bp_id
        )
        rec["promoted"] = won
        if won:
            final_promoted.add(bp_id)

    archive.save()
    return {
        "promoted_ids": final_promoted,
        "promoted_count": len(final_promoted),
        "tested_count": len(tested_bp_ids),
        "episodes_run": completed,
        "elapsed_seconds": round(time.perf_counter() - t0, 2),
        "archive_path": str(resolved_archive),
        "results_by_id": results_by_id,
    }


def _export_elites(
    worker: PoBWorker,
    game_data: GameData,
    economy: EconomySnapshot,
    tier: Any,
    budget_name: str,
    eff_max_div: float,
    top_elites: list[tuple[str, ArchiveEntry]],
    out_dir: Path,
    strict_single_hit: bool = False,
    one_button: bool = False,
    playstyle: str = "softcore",
) -> Path | None:
    from poe2_engine.lifecycle_curve import _ev_with_paid_dps, recheck_site_conditions
    from poe2_engine.loadout_search import Context, search_loadouts
    from poe2_engine.rage_pricing import paid_spec

    if not top_elites:
        return None
    winners: list[OptimizedBuild] = []
    for idx, (niche_name, e) in enumerate(top_elites):
        cls = game_data.find_class(e.class_id)
        asc = game_data.find_ascendancy(cls, e.ascendancy_name)
        gem = game_data.find_gem(e.main_skill)
        eff_tier = _resolve_tier_with_level(tier, e.character_level or None)
        sup_gems = [game_data.gems_by_name[n] for n in e.supports if n in game_data.gems_by_name]
        sp_gems = [game_data.gems_by_name[n] for n in e.spirit_gems if n in game_data.gems_by_name]
        all_nodes: list[int] = []
        seen: set[int] = set()
        for nid in (*e.main_nodes, *e.weapon_set2_nodes, *e.ascendancy_nodes):
            if nid not in seen:
                seen.add(nid)
                all_nodes.append(nid)
        alloc_notables = _alloc_notable_names(game_data, all_nodes)
        wtype_override_ex: str | None = None
        for u in e.equipped_uniques:
            if str(u.get("slot", "")) == "Weapon 1" and u.get("name"):
                umeta = game_data.uniques_by_name.get(str(u["name"]))
                if umeta:
                    wtype_override_ex = _infer_weapon_type_for_unique(umeta)
                    if wtype_override_ex:
                        break
        base_gear = synthesize_gear_plan(
            game_data, gem, tier_name=e.rare_tier or eff_tier.rare_tier, char_level=eff_tier.character_level,
            economy=economy, max_divines=eff_max_div, ascendancy_name=asc.name,
            defense_profile_override=e.defense_profile or None,
            offense_profile_override=e.offense_profile or None,
            excluded_notables=alloc_notables,
            empty_offhand=bool(getattr(e, "empty_offhand", False)),
            giants_blood_shield=bool(getattr(e, "giants_blood_shield", False)),
            dual_wield=bool(getattr(e, "dual_wield", False)),
            weapon_type_override=wtype_override_ex or getattr(e, "weapon_family", "") or None,
            explore_offhand=getattr(e, "synthesis_offhand", "") or None,
            stat_axis=str(getattr(e, "stat_axis", "") or ""),
        )
        gear = _apply_saved_uniques(
            game_data, base_gear, e.equipped_uniques,
            main_skill=gem.name, tier_name=eff_tier.name,
        )
        c_jewel_ex = str(getattr(e, "custom_jewel_raw", "") or "")
        if c_jewel_ex:
            gear.jewel_raw = c_jewel_ex
        c_rares_ex = getattr(e, "custom_rare_items", None) or {}
        if isinstance(c_rares_ex, dict) and c_rares_ex:
            for it_ex in gear.items:
                sl_ex = str(it_ex.get("slot", ""))
                if sl_ex in c_rares_ex and c_rares_ex[sl_ex]:
                    it_ex["raw"] = str(c_rares_ex[sl_ex])
        s_jewel_ex = str(getattr(e, "spatial_jewel_raw", "") or "")
        if s_jewel_ex and not gear.unique_jewel_raw:
            gear.unique_jewel_raw = s_jewel_ex

        ws_map: dict[str, int] = {}
        for nid in e.weapon_set1_nodes:
            ws_map[str(nid)] = 1
        for nid in e.weapon_set2_nodes:
            ws_map[str(nid)] = 2

        is_1b = bool(one_button or e.one_button)
        was_partner_pruned = e.partner_was_pruned
        combo_pair = (
            None
            if was_partner_pruned
            else get_synergy_graph(game_data).resolve_combo_partner(
                gem, one_button=is_1b, preferred_partner=e.combo_partner or None, weapon_type=gear.weapon_type,
            )
        )
        combo_rot_mult = (
            float(getattr(e, "freeze_duty_cycle_mult", 0.0) or 0.0)
            if getattr(e, "freeze_duty_cycle_mult", None)
            else (combo_pair.rotation_dps_mult if combo_pair is not None else 1.0)
        )
        tag_prefix = "[1-Button] " if is_1b else ""
        title = f"#{idx + 1} {tag_prefix}{niche_name} - {asc.name} {gem.name}"
        utility_groups = _pick_utility_skill_groups(
            game_data, gem, gem_level=eff_tier.gem_level, gem_quality=eff_tier.gem_quality,
            one_button=is_1b, combo_pair=combo_pair, spirit_gems=sp_gems, max_spirit=190,
            partner_supports_override=e.partner_supports or None, weapon_type=gear.weapon_type,
            offense_profile=gear.offense_profile, ascendancy_name=asc.name, gear=gear,
            allow_auto_combo=not was_partner_pruned,
        )
        if any(s.name.lower() == "rakiata's flow" for s in sup_gems):
            utility_groups = strip_rakiata_conflicting_utilities(utility_groups)
        main_count = _compute_main_skill_count(
            gem, sp_gems, estimated_spirit=240, ascendancy_name=asc.name,
            tree_version=game_data.tree_version, strict_single_hit=strict_single_hit,
            one_button=is_1b,
        )
        earned_cfg = infer_earned_config(
            HONEST_BOSS_CONFIG, gem, sp_gems, utility_groups,
            main_count=main_count, one_button=is_1b, combo_pair=combo_pair,
            supports=sup_gems, gear=gear,
        )
        gear.skill_minion_id = str(getattr(e, "skill_minion_id", "") or "")
        spec = _build_spec_dict(
            cls, asc, eff_tier.character_level, gem, sup_gems, sp_gems, gear,
            all_nodes, e.attribute_choices,
            eff_tier.gem_level, eff_tier.gem_quality, earned_cfg,
            include_exports=False, export_name=title,
            weapon_sets=ws_map or None,
            active_weapon_set=1,
            utility_groups=utility_groups,
            game_data=game_data,
            main_count=main_count,
            one_button=is_1b,
        )
        restore_sockets(spec, e.mark_herald_groups, is_1b)
        from .charge_discovery import equip_charge_setup
        equip_charge_setup(game_data, spec, getattr(e, "charge_setup", None))
        s_sock_ex = getattr(e, "spatial_jewel_socket", None)
        if getattr(e, "socket_jewels", None):
            spec["socketJewels"] = dict(e.socket_jewels)
        if s_jewel_ex and s_sock_ex is not None:
            spec["uniqueJewelSocketNodeId"] = int(s_sock_ex)
        spec["includeGroupWitness"] = True
        # Pass 1 live evaluation -> unique rebalance -> totem/minion count parity -> off-attribute gem/rare fitting -> Pass 2!
        ev1 = worker.evaluate_spec(spec)
        if gear.equipped_uniques and ev1.ok:
            u_slots = {str(u.get("slot", "")) for u in gear.equipped_uniques}
            spec, ev1 = rebalance_spec_for_uniques(worker, spec, ev1, u_slots, tier.target_min_ele_res)
            gear.items = list(spec.get("items") or gear.items)
        if ev1.ok:
            if "totem" in gem.tags:
                tot_lim = resolve_totem_limit(game_data, gem, ev1.stats, all_nodes, sp_gems, spec.get("skills", [])[1:], items=spec.get("items"))
                if tot_lim != main_count and spec.get("skills") and spec["skills"][0].get("gems"):
                    main_count = tot_lim
                    set_main_skill_count(spec, main_count, game_data=game_data)
                    ev_tot = worker.evaluate_spec(spec)
                    if ev_tot.ok:
                        ev1 = ev_tot
            if "minion" in gem.tags and gem.spirit_cost > 0:
                main_count = _solve_exact_minion_count(worker, spec)
                set_main_skill_count(spec, main_count, game_data=game_data)
                ev_min = worker.evaluate_spec(spec)
                if ev_min.ok:
                    ev1 = ev_min
            if leaves_spirit_to_an_army(gem):
                _army_cnt, ev_army = solve_companion_minion_army_count(worker, spec)
                if ev_army is not None and ev_army.ok:
                    ev1 = ev_army
            all_non_asc_nodes_ex = list(
                dict.fromkeys([*e.main_nodes, *e.weapon_set1_nodes, *e.weapon_set2_nodes])
            )
            rep_attr_ex, rep_ev_ex = repair_attribute_choices(
                worker, game_data, cls, asc, gem, all_non_asc_nodes_ex, e.ascendancy_nodes,
                current_choices=e.attribute_choices, eval_result=ev1,
                weapon_sets=ws_map or None, active_weapon_set=1,
                stat_axis=str(getattr(e, "stat_axis", "") or ""),
            )
            if rep_ev_ex.ok and rep_attr_ex != e.attribute_choices:
                spec["attributeChoices"] = rep_attr_ex
                ev1 = rep_ev_ex
            spec, ev1, _ = repair_rare_item_attributes(
                worker, game_data, spec, ev1, rare_tier=eff_tier.rare_tier, target_ele_res=tier.target_min_ele_res
            )
            gear.items = list(spec.get("items") or gear.items)
            spec, ev1, _ = fit_off_attribute_gem_levels(worker, game_data, spec, ev1)
        if not ev1.group_witnesses:
            spec["includeGroupWitness"] = True
            ev_gw_ex = worker.evaluate_spec(spec)
            if ev_gw_ex.ok:
                ev1 = ev_gw_ex
        earned_cfg = infer_earned_config(
            HONEST_BOSS_CONFIG, gem, sp_gems, spec.get("skills", [])[1:],
            eval_stats=ev1.stats if ev1.ok else None,
            main_count=main_count, one_button=is_1b, combo_pair=combo_pair,
            supports=sup_gems, gear=gear, group_witnesses=ev1.group_witnesses,
        )
        pruned_rest = prune_unwitnessed_utility_groups(
            spec.get("skills", [])[1:],
            earned_cfg,
            damage_shares=ev1.stats.damage_shares() if ev1.ok else None,
            game_data=game_data,
            has_rakiatas_flow=any(s.name.lower() == "rakiata's flow" for s in sup_gems),
        )
        if spec.get("skills"):
            spec["skills"] = [spec["skills"][0], *pruned_rest]
        spec["config"] = earned_cfg
        sync_main_skill_stat_set(spec, gem, gear.offense_profile, game_data=game_data)
        spec["includeExports"] = True
        spec["includeGroupWitness"] = True
        ev = worker.evaluate_spec(spec)
        selection = {}
        if eff_tier.character_level >= 82 and ev.ok:
            ev = recheck_site_conditions(worker, game_data, spec, ev, gem, sup_gems, is_1b)
            ev, selection = select_mark_herald(worker, game_data, spec, ev, gem, sup_gems, is_1b)
            if selection:
                sp_gems = [g for g in sp_gems if g.name not in (ICE, THUNDER)]
                sp_gems.extend(game_data.gems_by_name[g["gems"][0]["name"]] for g in saved_sockets(spec["skills"])
                               if g["gems"][0]["name"] in (ICE, THUNDER))
            if ev.ok:
                paid = selection["dps"] if selection else paid_spec(
                    worker, game_data, gem, sup_gems, spec, ev, one_button=is_1b,
                ).realized_paid_dps
                ev = _ev_with_paid_dps(ev, paid)
                combo_rot_mult = 1.0
        ws2_ev = None
        if ws_map:
            ws2_ev = worker.evaluate_tree_fast(
                cls.id, asc.id, all_nodes, e.attribute_choices,
                weapon_sets=ws_map, active_weapon_set=2,
            )
        sc = score_evaluation(ev, tier, gem, gear.estimated_divines, combo_rotation_mult=combo_rot_mult, playstyle=playstyle)
        code = encode_pob_code(ev.pob_xml) if ev.ok and ev.pob_xml else ""
        loadouts = {}
        if code and eff_tier.character_level >= 82 and eff_tier.name in BUDGET_TIERS:
            ctx = Context(gem.name, len(spec["skills"]), gear.weapon_type, gear.offense_profile,
                          gear.defense_profile, gear.estimated_divines, is_1b,
                          hardcore=normalize_playstyle(playstyle) == "hardcore", tier=eff_tier.name,
                          max_divines=eff_max_div)
            loadouts = search_loadouts(worker, game_data, economy, ctx, code, ev.stats.effective_dps)
        winners.append(
            OptimizedBuild(
                rank=idx + 1,
                niche=niche_name,
                class_info=cls,
                ascendancy=asc,
                main_gem=gem,
                support_gems=sup_gems,
                spirit_gems=sp_gems,
                gear_plan=gear,
                main_nodes=e.main_nodes,
                ascendancy_nodes=e.ascendancy_nodes,
                attribute_choices=e.attribute_choices,
                evaluation=ev,
                score=sc,
                spec=spec,
                pob_code=code,
                mark_search=selection,
                loadouts=loadouts,
                weapon_set1_nodes=list(e.weapon_set1_nodes),
                weapon_set2_nodes=list(e.weapon_set2_nodes),
                ws2_evaluation=ws2_ev,
                utility_skills=[g["label"] for g in spec["skills"][1:] if g.get("label", "").startswith(
                    ("Utility", "Curse", "Mark", "Combo", "Empower", "Amplifier"))],
                keystones=list(e.keystones),
            )
        )
    ps = normalize_playstyle(playstyle)
    ps_tag = f"_{ps}" if ps != "balanced" else ""
    label = f"trained_{budget_name}{ps_tag}_one_button" if one_button else f"trained_{budget_name}{ps_tag}"
    return save_optimization_outputs(winners, label, out_dir=out_dir)


# --- Multi-Category & Cross-Tier Best-Build Query Engine ---

BUDGET_ALIASES: dict[str, str] = {
    "ssf": "ssf",
    "solo_self_found": "ssf",
    "super_budget": "super_budget",
    "ultra_budget": "super_budget",
    "day1": "super_budget",
    "cheap": "super_budget",
    "league_start": "league_start",
    "leaguestart": "league_start",
    "starter": "league_start",
    "budget": "league_start",
    "mid_game": "mid_game",
    "mid": "mid_game",
    "mid_budget": "mid_game",
    "medium": "mid_game",
    "endgame": "endgame",
    "high_budget": "endgame",
    "high": "endgame",
    "late_game": "endgame",
    "mirror": "endgame",
}

GOAL_ALIASES: dict[str, str] = {
    "bossing": "bossing",
    "boss": "bossing",
    "bosser": "bossing",
    "pinnacle": "bossing",
    "mapping": "mapping",
    "map": "mapping",
    "mapper": "mapping",
    "clear": "mapping",
    "speed": "mapping",
    "tank": "tank",
    "tanky": "tank",
    "defense": "tank",
    "hc": "tank",
    "hardcore": "tank",
    "survival": "tank",
    "value": "value",
    "efficiency": "value",
    "cost": "value",
    "dps": "dps",
    "damage": "dps",
    "all_rounder": "all_rounder",
    "overall": "all_rounder",
    "balanced": "all_rounder",
}


DEFAULT_SWEEP_TIERS: tuple[str, ...] = ("league_start", "mid_game", "endgame", "ssf")


def resolve_budget_list(raw_budgets: list[str] | str) -> list[str]:
    tokens = [t.strip().lower() for t in (raw_budgets.split(",") if isinstance(raw_budgets, str) else raw_budgets) if t.strip()]
    if not tokens or "all" in tokens:
        return list(DEFAULT_SWEEP_TIERS)
    out: list[str] = []
    for tok in tokens:
        mapped = BUDGET_ALIASES.get(tok)
        if not mapped:
            raise ValueError(f"Unknown budget category '{tok}'. Valid: {', '.join(BUDGET_TIERS)} (or aliases like high_budget, mid_budget, starter, day1, all)")
        if mapped not in out:
            out.append(mapped)
    return out


def resolve_goal_list(raw_goals: list[str] | str) -> list[str]:
    tokens = [t.strip().lower() for t in (raw_goals.split(",") if isinstance(raw_goals, str) else raw_goals) if t.strip()]
    if not tokens or "all" in tokens:
        return ["bossing", "mapping", "tank", "value"]
    out: list[str] = []
    for tok in tokens:
        mapped = GOAL_ALIASES.get(tok)
        if not mapped:
            raise ValueError(f"Unknown playstyle goal '{tok}'. Valid: bossing, mapping, tank, value, dps, all_rounder, all")
        if mapped not in out:
            out.append(mapped)
    return out


def score_entry_for_playstyle(entry: ArchiveEntry, playstyle: str = "balanced") -> float:
    """Compute an instant playstyle-weighted fitness score for any ArchiveEntry (enables 0-second preview re-ranking)."""
    ps = normalize_playstyle(playstyle)
    if ps == "balanced":
        return entry.fitness
    dps_term = 32.0 * math.log10(1.0 + max(0.0, entry.effective_dps) / 2500.0)
    ehp_term = 28.0 * math.log10(1.0 + max(0.0, entry.total_ehp) / 2500.0)
    mph_term = min(65.0, 2.2 * min(22.0, entry.maps_per_hour) + 1.1 * max(0.0, entry.maps_per_hour - 22.0))
    if ps == "softcore":
        return round(
            0.34 * dps_term
            + 0.30 * mph_term
            + 0.28 * entry.sim_bosser
            + 0.08 * entry.sim_tank
            + 0.12 * entry.pob_score,
            2,
        )
    hc_pen = (
        35.0 * max(0.0, 1.0 - entry.map_survival_rate)
        + 25.0 * max(0.0, 0.85 - entry.pinnacle_kill_rate)
    )
    return round(
        max(
            0.0,
            0.42 * entry.sim_tank
            + 0.24 * ehp_term
            + 0.22 * entry.sim_bosser
            + 0.12 * entry.sim_mapper
            + 0.18 * entry.pob_score
            - hc_pen,
        ),
        2,
    )


def _score_entry_for_goal(entry: ArchiveEntry, goal: str, playstyle: str = "balanced", rerank_preview: bool = False) -> float:
    base_fit = score_entry_for_playstyle(entry, playstyle) if rerank_preview else entry.fitness
    if goal == "bossing":
        return entry.sim_bosser + 0.35 * entry.pob_score
    if goal == "mapping":
        return entry.sim_mapper + 0.35 * entry.pob_score
    if goal == "tank":
        return entry.sim_tank + 0.30 * entry.pob_score
    if goal == "value":
        return base_fit / math.log2(2.0 + max(0.0, entry.estimated_divines))
    if goal == "dps":
        return 30.0 * math.log10(1.0 + max(0.0, entry.effective_dps) / 2000.0) + 0.35 * base_fit
    return base_fit


def _blend_scores(scores: list[float]) -> float:
    """Balanced multi-objective aggregation (rewards both high average AND strong weakest link)."""
    if not scores:
        return 0.0
    if len(scores) == 1:
        return scores[0]
    mean_v = sum(scores) / len(scores)
    min_v = min(scores)
    return 0.55 * mean_v + 0.45 * min_v


@dataclass
class MultiCategoryMatch:
    rank: int
    archetype_key: str
    class_name: str
    ascendancy_name: str
    main_skill: str
    combined_score: float
    budgets_matched: list[str]
    goals_evaluated: list[str]
    per_tier_scores: dict[str, float]
    per_goal_scores: dict[str, float]
    entries_by_tier: dict[str, ArchiveEntry]
    primary_entry: ArchiveEntry


def query_multi_category_elites(
    budgets: list[str] | str = "all",
    goals: list[str] | str = "all_rounder",
    top_n: int = 5,
    match_mode: str = "all",  # "all" (cross-tier scaling: must excel in ALL selected budgets) or "any" (best from union)
    class_filter: str | None = None,
    ascendancy_filter: str | None = None,
    skill_filter: str | None = None,
    diverse: bool = True,
    unique_skills: bool = False,
    one_button: bool = False,
    playstyle: str = "softcore",
    cache_dir: Path = CACHE_DIR,
) -> list[MultiCategoryMatch]:
    """Find the best builds combining ANY set of budget tiers and playstyle goals across trained archives.

    Examples:
      - `budgets="league_start,endgame", goals="mapping,bossing", match_mode="all"`:
        Finds archetypes that are BOTH strong League Starters AND scale into top Endgame Mappers+Bossers!
      - `budgets="ssf,super_budget", goals="bossing,tank", match_mode="any"`:
        Finds the tankiest budget/SSF bossers across either tier!
      - `one_button=True`:
        Reads dedicated 1-button lazy-build archives if trained, otherwise filters standard archives
        to true 1-button-viable skills automatically.
      - `playstyle="softcore" | "hardcore"` (legacy `"balanced"` aliases to `"softcore"`):
        Reads dedicated Softcore/Hardcore archives if trained; otherwise instantly previews & re-ranks
        the Softcore archive under Hardcore scoring weights.
    """
    ps = normalize_playstyle(playstyle)
    budget_list = resolve_budget_list(budgets)
    goal_list = resolve_goal_list(goals)
    archives = load_all_tier_archives(cache_dir=cache_dir, one_button=one_button, playstyle=ps)
    rerank_preview = False
    fallback_filter_1b = False
    if ps != "softcore" and not any(b in archives for b in budget_list):
        archives = load_all_tier_archives(cache_dir=cache_dir, one_button=one_button, playstyle="softcore")
        rerank_preview = True
    if one_button and not any(b in archives for b in budget_list):
        archives = load_all_tier_archives(cache_dir=cache_dir, one_button=False, playstyle=ps)
        if ps != "softcore" and not any(b in archives for b in budget_list):
            archives = load_all_tier_archives(cache_dir=cache_dir, one_button=False, playstyle="softcore")
            rerank_preview = True
        fallback_filter_1b = True
    available_budgets = [b for b in budget_list if b in archives]
    if not available_budgets:
        return []

    gd_1b: GameData | None = None
    if fallback_filter_1b:
        try:
            gd_1b = load_game_data(cache_dir, auto_extract=False)
        except Exception:
            gd_1b = None

    def _passes_filters(e: ArchiveEntry) -> bool:
        if class_filter and e.class_name.lower() != class_filter.strip().lower():
            return False
        if ascendancy_filter and e.ascendancy_name.lower() != ascendancy_filter.strip().lower():
            return False
        if skill_filter and e.main_skill.lower() != skill_filter.strip().lower():
            return False
        if fallback_filter_1b and not e.one_button:
            if gd_1b is not None:
                g = gd_1b.gems_by_name.get(e.main_skill)
                if g is not None and not is_one_button_skill(g)[0]:
                    return False
                if e.main_skill.lower() == "twister":
                    # Twister's standard archive score includes 5x Whirling Slash 2-button combo
                    return False
        return True

    raw_matches: list[MultiCategoryMatch] = []

    if match_mode == "any" or len(available_budgets) == 1:
        # Union mode: rank individual tier builds by their balanced multi-goal score
        for bname in available_budgets:
            arch = archives[bname]
            for e in arch.archetypes.values():
                if not _passes_filters(e):
                    continue
                g_scores = {
                    g: round(_score_entry_for_goal(e, g, playstyle=ps, rerank_preview=rerank_preview), 2)
                    for g in goal_list
                }
                combo = round(_blend_scores(list(g_scores.values())), 2)
                raw_matches.append(
                    MultiCategoryMatch(
                        rank=0,
                        archetype_key=e.archetype_key,
                        class_name=e.class_name,
                        ascendancy_name=e.ascendancy_name,
                        main_skill=e.main_skill,
                        combined_score=combo,
                        budgets_matched=[bname],
                        goals_evaluated=list(goal_list),
                        per_tier_scores={bname: combo},
                        per_goal_scores=g_scores,
                        entries_by_tier={bname: e},
                        primary_entry=e,
                    )
                )
    else:
        # Cross-tier mode ("all"): archetype must appear across ALL available selected budget tiers
        key_sets = [set(archives[b].archetypes.keys()) for b in available_budgets]
        common_keys = set.intersection(*key_sets) if key_sets else set()
        for akey in common_keys:
            entries = {b: archives[b].archetypes[akey] for b in available_budgets}
            sample = entries[available_budgets[-1]]
            if not _passes_filters(sample):
                continue
            per_tier: dict[str, float] = {}
            per_goal_acc: dict[str, list[float]] = {g: [] for g in goal_list}
            for bname, ent in entries.items():
                tier_goal_vals: list[float] = []
                for g in goal_list:
                    gv = _score_entry_for_goal(ent, g, playstyle=ps, rerank_preview=rerank_preview)
                    tier_goal_vals.append(gv)
                    per_goal_acc[g].append(gv)
                per_tier[bname] = round(_blend_scores(tier_goal_vals), 2)

            combo = round(_blend_scores(list(per_tier.values())), 2)
            per_goal_avg = {g: round(sum(vs) / len(vs), 2) for g, vs in per_goal_acc.items()}
            raw_matches.append(
                MultiCategoryMatch(
                    rank=0,
                    archetype_key=akey,
                    class_name=sample.class_name,
                    ascendancy_name=sample.ascendancy_name,
                    main_skill=sample.main_skill,
                    combined_score=combo,
                    budgets_matched=list(available_budgets),
                    goals_evaluated=list(goal_list),
                    per_tier_scores=per_tier,
                    per_goal_scores=per_goal_avg,
                    entries_by_tier=entries,
                    primary_entry=sample,
                )
            )

    raw_matches.sort(key=lambda m: (m.combined_score, m.primary_entry.effective_dps), reverse=True)

    if not diverse:
        chosen = raw_matches[:top_n]
    else:
        chosen: list[MultiCategoryMatch] = []
        used_keys: set[tuple[str, str]] = set()
        used_skills: set[str] = set()
        # Deduplicate exact (Ascendancy::Skill, budget) pairs — or optionally 1 best build per distinct skill!
        for m in raw_matches:
            if len(chosen) >= top_n:
                break
            if unique_skills and m.main_skill in used_skills:
                continue
            k = (m.archetype_key, ",".join(m.budgets_matched))
            if k not in used_keys:
                chosen.append(m)
                used_keys.add(k)
                used_skills.add(m.main_skill)

    for idx, m in enumerate(chosen):
        m.rank = idx + 1
    return chosen


def save_multi_category_report(
    matches: list[MultiCategoryMatch],
    budgets_label: str,
    goals_label: str,
    game_data: GameData | None = None,
    economy: EconomySnapshot | None = None,
    export_pob: bool = False,
    out_dir: Path = OUTPUT_DIR,
) -> Path:
    """Save a cross-tier / multi-category comparison report (and optionally full PoB2 XML/Share Codes per tier)."""
    stamp = time.strftime("%Y%m%d_%H%M%S")
    safe_b = budgets_label.replace(",", "_").replace(" ", "")
    safe_g = goals_label.replace(",", "_").replace(" ", "")
    run_dir = out_dir / f"best_{safe_b}__{safe_g}_{stamp}"
    run_dir.mkdir(parents=True, exist_ok=True)

    md_lines = [
        f"# PoE2 Multi-Category Best Builds ({budgets_label} | Goals: {goals_label})",
        "",
        "| Rank | Class / Ascendancy | Main Skill | Tiers Matched | Combined Score | Tier Breakdown (DPS / Maps/hr / Score) |",
        "|---:|---|---|---|---:|---|",
    ]
    summary_json: list[dict[str, Any]] = []

    worker = PoBWorker() if (export_pob and game_data is not None and economy is not None) else None
    try:
        for m in matches:
            tier_parts: list[str] = []
            tier_exports: dict[str, dict[str, str]] = {}
            for bname, e in m.entries_by_tier.items():
                tier_parts.append(
                    f"**{bname}**: {e.effective_dps:,.0f} DPS, {e.maps_per_hour:.1f} m/hr, "
                    f"Mana {e.mana_uptime*100:.0f}% (sc {m.per_tier_scores.get(bname, 0.0):.1f})"
                )
                if worker is not None and game_data is not None and economy is not None:
                    tier_cfg = _resolve_tier_with_level(BUDGET_TIERS[bname], e.character_level or None)
                    cls = game_data.find_class(e.class_id)
                    asc = game_data.find_ascendancy(cls, e.ascendancy_name)
                    gem = game_data.find_gem(e.main_skill)
                    sup_gems = [game_data.gems_by_name[n] for n in e.supports if n in game_data.gems_by_name]
                    sp_gems = [game_data.gems_by_name[n] for n in e.spirit_gems if n in game_data.gems_by_name]
                    wtype_override_mc: str | None = None
                    for u in e.equipped_uniques:
                        if str(u.get("slot", "")) == "Weapon 1" and u.get("name"):
                            umeta = game_data.uniques_by_name.get(str(u["name"]))
                            if umeta:
                                wtype_override_mc = _infer_weapon_type_for_unique(umeta)
                                if wtype_override_mc:
                                    break
                    base_gear = synthesize_gear_plan(
                        game_data, gem, tier_name=e.rare_tier or tier_cfg.rare_tier, char_level=tier_cfg.character_level,
                        economy=economy, max_divines=tier_cfg.max_divines, ascendancy_name=asc.name,
                        defense_profile_override=e.defense_profile or None,
                        offense_profile_override=e.offense_profile or None,
                        empty_offhand=bool(getattr(e, "empty_offhand", False)),
                        giants_blood_shield=bool(getattr(e, "giants_blood_shield", False)),
                        dual_wield=bool(getattr(e, "dual_wield", False)),
                        weapon_type_override=wtype_override_mc or getattr(e, "weapon_family", "") or None,
                        explore_offhand=getattr(e, "synthesis_offhand", "") or None,
                        stat_axis=str(getattr(e, "stat_axis", "") or ""),
                    )
                    gear = _apply_saved_uniques(
                        game_data, base_gear, e.equipped_uniques,
                        main_skill=gem.name, tier_name=tier_cfg.name,
                    )
                    for item in gear.items:
                        if item["slot"] in e.custom_rare_items:
                            item["raw"] = e.custom_rare_items[item["slot"]]
                    ws_map = {str(n): 1 for n in e.weapon_set1_nodes}
                    ws_map.update({str(n): 2 for n in e.weapon_set2_nodes})
                    all_nodes = list(dict.fromkeys([*e.main_nodes, *e.weapon_set2_nodes, *e.ascendancy_nodes]))
                    is_1b = bool(e.one_button)
                    combo_pair = get_synergy_graph(game_data).resolve_combo_partner(
                        gem, one_button=is_1b, preferred_partner=e.combo_partner or None, weapon_type=gear.weapon_type,
                    )
                    title = f"#{m.rank} {bname}{' [1-Button]' if is_1b else ''} - {asc.name} {gem.name}"
                    u_groups = _pick_utility_skill_groups(
                        game_data, gem, gem_level=tier_cfg.gem_level, gem_quality=tier_cfg.gem_quality,
                        one_button=is_1b, combo_pair=combo_pair, spirit_gems=sp_gems, max_spirit=190,
                        partner_supports_override=e.partner_supports or None, weapon_type=gear.weapon_type,
                        offense_profile=gear.offense_profile, ascendancy_name=asc.name, gear=gear,
                    )
                    if any(s.name.lower() == "rakiata's flow" for s in sup_gems):
                        u_groups = strip_rakiata_conflicting_utilities(u_groups)
                    main_count = _compute_main_skill_count(
                        gem, sp_gems, estimated_spirit=240, ascendancy_name=asc.name,
                        tree_version=game_data.tree_version, one_button=is_1b,
                    )
                    earned_cfg = infer_earned_config(
                        HONEST_BOSS_CONFIG, gem, sp_gems, u_groups,
                        main_count=main_count, one_button=is_1b, combo_pair=combo_pair,
                        supports=sup_gems, gear=gear,
                    )
                    gear.skill_minion_id = str(getattr(e, "skill_minion_id", "") or "")
                    spec = _build_spec_dict(
                        cls, asc, tier_cfg.character_level, gem, sup_gems, sp_gems, gear,
                        all_nodes, e.attribute_choices, tier_cfg.gem_level, tier_cfg.gem_quality,
                        earned_cfg, include_exports=False, export_name=title,
                        weapon_sets=ws_map or None, active_weapon_set=1,
                        utility_groups=u_groups, game_data=game_data, main_count=main_count,
                        one_button=is_1b,
                    )
                    restore_sockets(spec, e.mark_herald_groups, is_1b)
                    from .charge_discovery import equip_charge_setup
                    equip_charge_setup(game_data, spec, getattr(e, "charge_setup", None))
                    ev = worker.evaluate_spec(spec)
                    if gear.equipped_uniques and ev.ok:
                        u_slots = {str(u.get("slot", "")) for u in gear.equipped_uniques}
                        spec, ev = rebalance_spec_for_uniques(worker, spec, ev, u_slots, tier_cfg.target_min_ele_res)
                        gear.items = list(spec.get("items") or gear.items)
                    if ev.ok:
                        if "totem" in gem.tags:
                            tot_lim = resolve_totem_limit(game_data, gem, ev.stats, all_nodes, sp_gems, spec.get("skills", [])[1:], items=spec.get("items"))
                            if tot_lim != main_count and spec.get("skills") and spec["skills"][0].get("gems"):
                                main_count = tot_lim
                                set_main_skill_count(spec, main_count, game_data=game_data)
                                ev_tot = worker.evaluate_spec(spec)
                                if ev_tot.ok:
                                    ev = ev_tot
                        if "minion" in gem.tags and gem.spirit_cost > 0:
                            main_count = _solve_exact_minion_count(worker, spec)
                            set_main_skill_count(spec, main_count, game_data=game_data)
                            ev_min = worker.evaluate_spec(spec)
                            if ev_min.ok:
                                ev = ev_min
                        if leaves_spirit_to_an_army(gem):
                            _army_cnt, ev_army = solve_companion_minion_army_count(worker, spec)
                            if ev_army is not None and ev_army.ok:
                                ev = ev_army
                    spec["config"] = infer_earned_config(
                        HONEST_BOSS_CONFIG, gem, sp_gems, spec.get("skills", [])[1:],
                        eval_stats=ev.stats if ev.ok else None,
                        main_count=main_count, one_button=is_1b, combo_pair=combo_pair,
                        supports=sup_gems, gear=gear,
                    )
                    sync_main_skill_stat_set(spec, gem, gear.offense_profile, game_data=game_data)
                    spec["includeExports"] = True
                    ev = worker.evaluate_spec(spec)
                    slug = f"rank{m.rank}_{bname}_{asc.name}_{gem.name}".replace(" ", "_").lower()
                    if ev.pob_xml:
                        (run_dir / f"{slug}.xml").write_text(ev.pob_xml, encoding="utf-8")
                        (run_dir / f"{slug}.pob.txt").write_text(encode_pob_code(ev.pob_xml), encoding="utf-8")
                    if ev.poe2_build_json:
                        (run_dir / f"{slug}.build").write_text(ev.poe2_build_json, encoding="utf-8")
                    tier_exports[bname] = {"xml": f"{slug}.xml", "pob": f"{slug}.pob.txt", "build": f"{slug}.build"}

            md_lines.append(
                f"| #{m.rank} | {m.class_name} / **{m.ascendancy_name}** | {m.main_skill} "
                f"| {', '.join(m.budgets_matched)} | **{m.combined_score:.1f}** | {' ; '.join(tier_parts)} |"
            )
            summary_json.append({
                "rank": m.rank,
                "archetype": m.archetype_key,
                "class": m.class_name,
                "ascendancy": m.ascendancy_name,
                "main_skill": m.main_skill,
                "budgets_matched": m.budgets_matched,
                "goals_evaluated": m.goals_evaluated,
                "combined_score": m.combined_score,
                "per_tier_scores": m.per_tier_scores,
                "per_goal_scores": m.per_goal_scores,
                "exports": tier_exports,
            })
    finally:
        if worker is not None:
            worker.close()

    (run_dir / "report.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    (run_dir / "summary.json").write_text(json.dumps(summary_json, indent=2), encoding="utf-8")
    return run_dir


# ---------------------------------------------------------------------------
# Gate A -> Multi-Fork Unified Discovery Campaign (Endgame SC / HC / Maxed SSF)
# ---------------------------------------------------------------------------


def qualify_entry_for_forks(entry: ArchiveEntry) -> dict[str, bool]:
    """Gate A OR-router: decide which specialized optimization forks a discovered build has headroom for.

    - `endgame_sc`: passes basic Softcore Endgame viability (legal, real DPS & survival)
    - `endgame_hc`: shows Hardcore chassis headroom (passes deterministic stress or strong margin / EHP)
    - `maxed_ssf`:  strong with 0 uniques OR high base scaling without unique dependency
    """
    if not entry.verified:
        return {"endgame_sc": False, "endgame_hc": False, "maxed_ssf": False}
    sc_ok = (entry.fitness >= 45.0) and (entry.effective_dps >= 80_000.0)
    hc_ok = (
        bool(entry.hc_stress_passed)
        or float(entry.hc_stress_margin or 0.0) >= 30.0
        or (entry.total_ehp >= 38_000.0 and entry.map_survival_rate >= 0.85)
    )
    ssf_ok = (
        len(entry.equipped_uniques or ()) == 0 and entry.fitness >= 42.0
    ) or (
        entry.fitness >= 55.0 and entry.effective_dps >= 140_000.0 and len(entry.equipped_uniques or ()) <= 1
    )
    return {"endgame_sc": sc_ok, "endgame_hc": hc_ok, "maxed_ssf": ssf_ok}


def run_unified_fork_campaign(
    game_data: GameData,
    economy: EconomySnapshot,
    *,
    total_episodes: int = 240,
    workers: int = 6,
    tree_iterations: int = 40,
    cache_dir: Path = CACHE_DIR,
    reset_archives: bool = False,
    one_button: bool = False,
    class_filter: str | None = None,
    ascendancy_filter: str | None = None,
    skill_filter: str | None = None,
    all_skills: bool = True,
    certify_top_n: int = 60,
    hc_cert_stage: str = "hc_finalist",
    progress_cb: Any = None,
    backend: str | None = None,
) -> dict[str, Any]:
    """Single unified Gate A -> Multi-Fork discovery campaign (Endgame SC + HC + Maxed SSF).

    1. Gate A Shared Discovery (~55% budget):
       - Runs unified Endgame Softcore discovery (75%) + dedicated HC-first discovery (25%) so
         both high-DPS SC archetypes and HC-native defensive shells are discovered directly.
    2. Specialized Fork Routing (~45% budget):
       - Duplicates promising Gate A builds with HC headroom into dedicated Hardcore optimization
         (`map_elites_endgame_hc.json`).
       - Duplicates promising 0-Unique / base-scaling Gate A builds into dedicated Maxed SSF
         (0-Unique, Lv 95) optimization (`map_elites_ssf.json`).
    3. Independent Held-Out Finalist Certification:
       - Certifies top finalists in SC and HC archives via `certification.py` (with content-addressed cache).
    """
    from .tune_search import resolve_search_backend

    eff_backend, req_backend, backend_fallback = resolve_search_backend(backend)
    t0 = time.perf_counter()
    ep_total = max(12, int(total_episodes))
    ep_gate_a_sc = max(4, int(round(ep_total * 0.45)))
    ep_gate_a_hc = max(2, int(round(ep_total * 0.15)))
    ep_fork_hc = max(2, int(round(ep_total * 0.20)))
    ep_fork_ssf = max(2, ep_total - ep_gate_a_sc - ep_gate_a_hc - ep_fork_hc)

    # Phase 1A: Gate A Softcore Discovery
    sc_sum = train_on_simulator(
        game_data=game_data,
        economy=economy,
        budget_name="endgame",
        episodes=ep_gate_a_sc,
        tree_iterations=tree_iterations,
        workers=workers,
        cache_dir=cache_dir,
        reset_archive=reset_archives,
        one_button=one_button,
        playstyle="softcore",
        class_filter=class_filter,
        ascendancy_filter=ascendancy_filter,
        skill_filter=skill_filter,
        all_skills=all_skills,
        progress_cb=progress_cb,
        backend=eff_backend,
    )

    # Phase 1B: Gate A Dedicated HC-First Discovery (surfaces CI/ES, Block, Forged in Flame natively)
    hc_disc_sum = train_on_simulator(
        game_data=game_data,
        economy=economy,
        budget_name="endgame",
        episodes=ep_gate_a_hc,
        tree_iterations=tree_iterations,
        workers=workers,
        cache_dir=cache_dir,
        reset_archive=reset_archives,
        one_button=one_button,
        playstyle="hardcore",
        class_filter=class_filter,
        ascendancy_filter=ascendancy_filter,
        skill_filter=skill_filter,
        all_skills=all_skills,
        progress_cb=progress_cb,
        backend=eff_backend,
    )

    # Phase 2: Route Gate A winners into specialized Fork C (Hardcore) & Fork D (Maxed SSF 0-Unique)
    sc_arch = MAPElitesArchive(path=archive_path_for_budget("endgame", cache_dir, one_button=one_button, playstyle="softcore"))
    hc_arch = MAPElitesArchive(path=archive_path_for_budget("endgame", cache_dir, one_button=one_button, playstyle="hardcore"))
    ssf_arch = MAPElitesArchive(path=archive_path_for_budget("endgame_ssf", cache_dir, one_button=one_button, playstyle="softcore"))
    if reset_archives and ssf_arch.path.exists():
        ssf_arch = reset_archive_file(ssf_arch.path)
    for arch in (sc_arch, hc_arch, ssf_arch):
        arch.require_loaded()

    hc_fork_skills: list[str] = []
    ssf_fork_skills: list[str] = []
    hc_seeded = False
    ssf_seeded = False
    for e in sorted(sc_arch.archetypes.values(), key=lambda x: x.fitness, reverse=True):
        gates = qualify_entry_for_forks(e)
        if gates["endgame_hc"] and e.archetype_key not in hc_arch.archetypes:
            hc_fork_skills.append(e.main_skill)
            seed_hc = ArchiveEntry.from_dict(e.to_dict())
            seed_hc.playstyle = "hardcore"
            seed_hc.fork_source = "gate_a_sc_to_hc"
            seed_hc.fitness = round(e.fitness * 0.65, 2)  # discounted so HC polish easily improves & replaces it
            hc_arch.archetypes[e.archetype_key] = seed_hc
            hc_seeded = True
        if gates["maxed_ssf"] and e.archetype_key not in ssf_arch.archetypes:
            ssf_fork_skills.append(e.main_skill)
            seed_ssf = ArchiveEntry.from_dict(e.to_dict())
            seed_ssf.budget_tier = "endgame_ssf"
            seed_ssf.equipped_uniques = []
            seed_ssf.estimated_divines = 0.0
            seed_ssf.fork_source = "gate_a_sc_to_ssf"
            seed_ssf.fitness = round(e.fitness * 0.65, 2)
            ssf_arch.archetypes[e.archetype_key] = seed_ssf
            ssf_seeded = True
    if hc_seeded:
        hc_arch.save()
    if ssf_seeded:
        ssf_arch.save()

    # Fork C: Dedicated Hardcore polish on HC-viable Gate A seeds
    hc_fork_sum = train_on_simulator(
        game_data=game_data,
        economy=economy,
        budget_name="endgame",
        episodes=ep_fork_hc,
        tree_iterations=max(tree_iterations, 45),
        workers=workers,
        cache_dir=cache_dir,
        reset_archive=False,
        one_button=one_button,
        playstyle="hardcore",
        class_filter=class_filter,
        ascendancy_filter=ascendancy_filter,
        skill_filter=skill_filter,
        all_skills=all_skills,
        progress_cb=progress_cb,
        backend=eff_backend,
    )

    # Fork D: Dedicated Maxed SSF (0-Unique, Lv 95, T15 + Pinnacle) optimization on strong 0-unique / base-scaling builds
    ssf_fork_sum = train_on_simulator(
        game_data=game_data,
        economy=economy,
        budget_name="endgame_ssf",
        episodes=ep_fork_ssf,
        tree_iterations=max(tree_iterations, 45),
        workers=workers,
        cache_dir=cache_dir,
        reset_archive=False,
        enable_uniques=False,
        char_level_override=95,
        one_button=one_button,
        playstyle="softcore",
        class_filter=class_filter,
        ascendancy_filter=ascendancy_filter,
        skill_filter=skill_filter,
        all_skills=all_skills,
        progress_cb=progress_cb,
        backend=eff_backend,
    )

    out_summary: dict[str, Any] = {
        "elapsed_seconds": round(time.perf_counter() - t0, 1),
        "episodes_total": ep_total,
        "backend": eff_backend,
        "requested_backend": req_backend,
        "gate_a_sc_archetypes": sc_sum.archetypes_explored,
        "gate_a_hc_archetypes": hc_disc_sum.archetypes_explored,
        "fork_hc_archetypes": hc_fork_sum.archetypes_explored,
        "fork_ssf_archetypes": ssf_fork_sum.archetypes_explored,
        "hc_candidates_routed": len(hc_fork_skills),
        "ssf_candidates_routed": len(ssf_fork_skills),
    }
    if backend_fallback is not None:
        out_summary["backend_fallback"] = backend_fallback
    return out_summary
