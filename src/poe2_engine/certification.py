"""Progressive Simulation Validation & Held-Out Build Certification (v3.0).

Keeps training fast via staged simulation budgets while preventing low-sample false positives
and keeping certification independent of website generation:
- Stage 0 (screening):     6 maps / 10 bosses (fast discovery)
- Stage 1 (promising):    24 maps / 24 bosses (archive insertion)
- Stage 2 (contender):    80 maps / 80 bosses (top contender promotion)
- Stage 3 (sc_finalist): 280 maps / 140 bosses on held-out seeds (Softcore certification)
- Stage 4 (hc_finalist): deterministic HC stress suite + immediate short-circuit on death
                         across up to 2,000 maps / 1,000 bosses (default 600 / 300,
                         configurable to 2,000 / 1,000 for release certification) on held-out seeds.

Never awards certification from incomplete testing. Results are content-addressed against
build stats, PoB revision, game-data fingerprint, SIM_VERSION, encounter rules, and seeds.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import GemInfo
from poe2_engine.pob_runtime import BuildStats, EvaluationResult
from poe2_engine.scoring import normalize_playstyle
from poe2_engine.sim import (
    ENCOUNTER_RULES_VERSION,
    LADDER_PASS_FIRST_ATTEMPT,
    MAP_PASS_COMPLETION,
    MAP_PASS_DEATHLESS,
    PINNACLE_SUITE_KEYS,
    QUALIFYING_MINIMUM,
    SIM_VERSION,
    HardcoreStressReport,
    SimSuiteReport,
    ladder_result,
    map_ladder_result,
    map_rates,
    run_deterministic_hc_stress_test,
    simulate_build_suite,
)

# Held-out validation seeds (strictly disjoint from training episode seeds 1000..99999)
HELD_OUT_SEED_SC = 710_391
HELD_OUT_SEED_HC = 918_273

# Maps, and boss fights over all five rungs. At 1,000 fights a rung a softcore rate is known to about 2 points.
# Hardcore allows no death at all, so its count sets how strict it is: 75 and 250 fights a rung, as before.
PROGRESSIVE_BUDGETS: dict[str, tuple[int, int]] = {
    "screening": (28, 50),
    "promising": (140, 200),
    "contender": (280, 400),
    "sc_finalist": (560, 5000),
    "hc_finalist": (600, 375),
    "hc_release": (2000, 1250),
}
# Stages whose pass may be presented as qualification for a role. Earlier stages only promote.
QUALIFYING_STAGES: dict[str, tuple[str, ...]] = {"softcore": ("sc_finalist",), "hardcore": ("hc_finalist", "hc_release")}
CACHE_KEY_VERSION = "cert-v5"


def _stats_payload(stats: BuildStats | None) -> Any:
    return None if stats is None else dataclasses.asdict(stats)


def _evaluation_identity(evaluation: EvaluationResult | None) -> Any:
    """Everything about an evaluation the simulator reads besides its stats block."""
    if evaluation is None:
        return None
    return {
        "class": evaluation.class_name, "ascendancy": evaluation.ascendancy_name,
        "main_skill": evaluation.main_skill_name, "active_weapon_set": evaluation.active_weapon_set,
        "stats": _stats_payload(evaluation.stats),
        "action_model": [dataclasses.asdict(w) for w in (evaluation.group_witnesses or ())],
    }


def _plain(value: Any) -> Any:
    """A JSON-ready copy of priced encounter inputs for hashing."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {"__type__": type(value).__name__, **{k: _plain(v) for k, v in dataclasses.asdict(value).items()}}
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_plain(v) for v in value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return repr(value)


def _registry_digest() -> str:
    from .mechanic_primitives import DEFAULT_INTERACTIONS_PATH

    return hashlib.sha256(DEFAULT_INTERACTIONS_PATH.read_bytes().replace(b"\r\n", b"\n")).hexdigest()[:16]


def _checked_runs(name: str, override: int | None, default: int) -> int:
    if override is None:
        return default
    if isinstance(override, bool) or not isinstance(override, int) or override <= 0:
        raise ValueError(f"{name} must be a positive whole number, got {override!r}")
    return override


def wilson_lower_bound(successes: int, trials: int, z: float = 1.96) -> float:
    """Lower 95% bound on a pass rate. Zero trials supports nothing."""
    if trials <= 0:
        return 0.0
    p = successes / trials
    centre = p + z * z / (2 * trials)
    spread = z * ((p * (1 - p) + z * z / (4 * trials)) / trials) ** 0.5
    return max(0.0, (centre - spread) / (1 + z * z / trials))


def is_release_certified(report: "CertificationReport", playstyle: str) -> bool:
    """True only for a complete pass at a qualifying stage of the requested role, at or above its minima."""
    ps = normalize_playstyle(playstyle)
    if report.playstyle != ps or report.stage not in QUALIFYING_STAGES.get(ps, ()):
        return False
    return bool(report.certified) and not _record_defects(report.to_dict(), report.stage)


@dataclass
class CertificationReport:
    playstyle: str
    stage: str
    certified: bool
    completed_full_budget: bool
    map_runs_requested: int
    map_runs_completed: int
    boss_runs_requested: int
    boss_runs_completed: int
    map_deathless_rate: float
    map_completion_rate: float
    xp_efficiency_factor: float
    boss_kill_rate: float
    boss_first_attempt_rate: float
    boss_deathless_rate: float
    boss_kill_ttk_seconds: float
    boss_kills_per_hour: float
    mana_uptime: float
    hc_stress_passed: bool
    hc_stress_margin: float
    all_hc_scenarios_passed: bool
    failed_gates: list[str] = field(default_factory=list)
    cache_key: str = ""
    sim_version: str = SIM_VERSION
    sim_suite: SimSuiteReport | None = None
    exposure: dict[str, Any] = field(default_factory=dict)
    from_cache: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "playstyle": self.playstyle,
            "stage": self.stage,
            "certified": self.certified,
            "completed_full_budget": self.completed_full_budget,
            "map_runs_requested": self.map_runs_requested,
            "map_runs_completed": self.map_runs_completed,
            "boss_runs_requested": self.boss_runs_requested,
            "boss_runs_completed": self.boss_runs_completed,
            "map_deathless_rate": self.map_deathless_rate,
            "map_completion_rate": self.map_completion_rate,
            "xp_efficiency_factor": self.xp_efficiency_factor,
            "boss_kill_rate": self.boss_kill_rate,
            "boss_first_attempt_rate": self.boss_first_attempt_rate,
            "boss_deathless_rate": self.boss_deathless_rate,
            "boss_kill_ttk_seconds": self.boss_kill_ttk_seconds,
            "boss_kills_per_hour": self.boss_kills_per_hour,
            "mana_uptime": self.mana_uptime,
            "hc_stress_passed": self.hc_stress_passed,
            "hc_stress_margin": self.hc_stress_margin,
            "all_hc_scenarios_passed": self.all_hc_scenarios_passed,
            "failed_gates": list(self.failed_gates),
            "cache_key": self.cache_key,
            "sim_version": self.sim_version,
            "exposure": dict(self.exposure),
        }


def compute_certification_cache_key(
    stats: BuildStats,
    main_skill: str,
    playstyle: str,
    stage: str,
    *,
    tier_name: str = "endgame",
    clear_skill: str = "",
    combo_rotation_mult: float = 1.0,
    pob_rev: str = "",
    game_data_hash: str = "",
    seed: int = 0,
    map_runs: int = 0,
    boss_runs: int = 0,
    evaluation: EvaluationResult | None = None,
    map_evaluation: EvaluationResult | None = None,
    encounter_inputs: dict[str, Any] | None = None,
) -> str:
    """Content-addressed key over everything the certification run reads.

    Both evaluations (boss and map), class and ascendancy, the action model, the stage and its
    minima, requested budgets, execution profiles, seed, simulator and encounter versions and the
    interaction registry. Changing any of them is a different run.
    """
    from poe2_engine.sim import EXECUTION_PROFILES

    payload = {
        "key_version": CACHE_KEY_VERSION,
        "stats": dataclasses.asdict(stats),
        "evaluation": _evaluation_identity(evaluation),
        "map_evaluation": _evaluation_identity(map_evaluation),
        "main_skill": main_skill,
        "clear_skill": clear_skill,
        "playstyle": normalize_playstyle(playstyle),
        "stage": stage,
        "stage_minima": list(PROGRESSIVE_BUDGETS.get(stage, ())),
        "tier_name": str(tier_name),
        "combo_rotation_mult": round(float(combo_rotation_mult), 4),
        "pob_rev": str(pob_rev),
        "game_data_hash": str(game_data_hash),
        "sim_version": SIM_VERSION,
        "encounter_rules_version": ENCOUNTER_RULES_VERSION,
        "execution_profiles": dict(sorted(EXECUTION_PROFILES.items())),
        "registry": _registry_digest(),
        "seed": int(seed),
        "map_runs": int(map_runs),
        "boss_runs": int(boss_runs),
    }
    if encounter_inputs:
        # Priced rare stats, geometry and pack options change the workload, so they change the key.
        payload["encounter_inputs"] = {k: _plain(v) for k, v in sorted(encounter_inputs.items())}
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:24]


def _record_defects(record: dict[str, Any], stage: str, *, key: str | None = None,
                    req_maps: int | None = None, req_bosses: int | None = None) -> list[str]:
    """Why a stored or fresh record may not stand as a pass. Applied to cache hits and new runs alike."""
    out = []
    min_m, min_b = PROGRESSIVE_BUDGETS[stage]
    if record.get("stage") != stage:
        out.append("stage_mismatch")
    if key is not None and record.get("cache_key") != key:
        out.append("key_mismatch")
    if record.get("sim_version") != SIM_VERSION:
        out.append("sim_version_mismatch")
    m_req, b_req = int(record.get("map_runs_requested") or 0), int(record.get("boss_runs_requested") or 0)
    m_done, b_done = int(record.get("map_runs_completed") or 0), int(record.get("boss_runs_completed") or 0)
    if (req_maps is not None and m_req != req_maps) or (req_bosses is not None and b_req != req_bosses):
        out.append("requested_budget_mismatch")
    if record.get("certified"):
        if m_req < min_m or b_req < min_b:
            out.append(f"below_stage_minimum({m_req}/{min_m}m,{b_req}/{min_b}b)")
        if m_done < m_req or b_done < b_req or m_done < min_m or b_done < min_b:
            out.append(f"incomplete_budget({m_done}/{max(m_req, min_m)}m,{b_done}/{max(b_req, min_b)}b)")
        if record.get("failed_gates") or not record.get("completed_full_budget"):
            out.append("certified_with_failed_gates")
    return out


def _required(suite: SimSuiteReport, tier_name: str) -> dict[str, Any]:
    """Results in the maps and boss fights that decide qualification for this budget."""
    m_rep, b_rep = suite.t15_map, suite.pinnacle_boss
    minimum = QUALIFYING_MINIMUM.get(str(tier_name or "endgame").lower())
    if minimum is None or not b_rep.per_encounter:
        row = {"first_attempt_rate": b_rep.first_attempt_rate, "kill_rate": b_rep.kill_rate, "mana_uptime": b_rep.mana_uptime,
               "deathless_rate": b_rep.deathless_rate, "deaths": b_rep.one_shot_deaths + b_rep.attrition_deaths}
        return {"bosses": {b_rep.encounter_name: row}, "rungs": 1, "presets": None,
                "maps": {"runs": m_rep.runs, "deathless_rate": m_rep.deathless_rate, "completion_rate": m_rep.completion_rate}}
    rows = {k: {**{f: b_rep.per_encounter[k][f] for f in ("first_attempt_rate", "kill_rate", "mana_uptime", "deathless_rate")},
                "deaths": b_rep.per_encounter[k]["one_shot_deaths"] + b_rep.per_encounter[k]["attrition_deaths"]}
            for k in PINNACLE_SUITE_KEYS[:minimum.rungs] if k in b_rep.per_encounter}
    return {"bosses": rows, "rungs": minimum.rungs, "presets": list(minimum.maps),
            "maps": map_rates(m_rep.per_scenario, minimum.maps)}


def _exposure(suite: SimSuiteReport, ps: str, required: dict[str, Any]) -> dict[str, Any]:
    """Sample counts and what the run did and did not measure, by role."""
    m_rep, b_rep = suite.t15_map, suite.pinnacle_boss
    deathless_maps = round(m_rep.deathless_rate * m_rep.runs)
    deathless_boss = round(b_rep.deathless_rate * b_rep.runs)
    scenarios = m_rep.per_scenario or {}
    return {
        "mapping": {
            "runs": m_rep.runs, "scenarios": len(scenarios),
            "dangerous_scenarios": sum(1 for v in scenarios.values() if v.get("dangerous_for_hc")),
            "packs": sum(int(v.get("packs") or 0) for v in scenarios.values()),
            "rares": sum(int(v.get("rares") or 0) for v in scenarios.values()),
            "first_failures": dict(m_rep.first_failure_counts or {}),
            "deathless_lower_95": round(wilson_lower_bound(deathless_maps, m_rep.runs), 4),
            "pack_skill": m_rep.selected_pack_skill, "pack_mode": m_rep.selected_pack_mode,
        },
        "bossing": {
            "runs": b_rep.runs, "encounters": sorted(b_rep.per_encounter or {}),
            "one_shot_deaths": b_rep.one_shot_deaths, "attrition_deaths": b_rep.attrition_deaths,
            "combat_seconds": round(float(b_rep.elapsed_combat_seconds or 0.0), 2),
            "deathless_lower_95": round(wilson_lower_bound(deathless_boss, b_rep.runs), 4),
        },
        "required": required,
        "boss_ladder": ladder_result(b_rep.per_encounter, required["rungs"]) if b_rep.per_encounter else None,
        "map_ladder": map_ladder_result(scenarios) if required["presets"] else None,
        # The simulator does not yet count attack opportunities, avoided or landed hits per profile.
        "incoming_hits": "not_instrumented",
        "defensive_conclusion": "withheld" if ps == "hardcore" else "not_claimed",
    }


class CertificationCache:
    """Lightweight JSON-backed cache for certification results independent of website export."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (CACHE_DIR / "certification_cache_v3.json")
        self._data: dict[str, dict[str, Any]] = {}
        self._dirty = False
        from .archive_store import load_derived_cache

        self._data = load_derived_cache(self.path)

    def get(self, key: str) -> dict[str, Any] | None:
        val = self._data.get(key)
        return dict(val) if isinstance(val, dict) else None

    def put(self, key: str, record: dict[str, Any]) -> None:
        self._data[key] = dict(record)
        self._dirty = True

    def save(self) -> None:
        if not self._dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        from .archive_store import atomic_write_json

        atomic_write_json(self.path, self._data, keep_backup=False)
        self._dirty = False


def certify_build(
    evaluation: EvaluationResult,
    main_gem: GemInfo | None,
    *,
    playstyle: str = "softcore",
    stage: str | None = None,
    tier_name: str = "endgame",
    map_evaluation: EvaluationResult | None = None,
    clear_gem: GemInfo | None = None,
    combo_rotation_mult: float = 1.0,
    map_runs_override: int | None = None,
    boss_runs_override: int | None = None,
    seed_override: int | None = None,
    pob_rev: str = "",
    game_data_hash: str = "",
    cache: CertificationCache | None = None,
    encounter_inputs: dict[str, Any] | None = None,
) -> CertificationReport:
    """Run deterministic pre-checks + held-out Monte Carlo certification for Softcore or Hardcore.

    - Hardcore runs cheap (<1ms) deterministic stress tests first and immediately short-circuits
      Monte Carlo runs on first observed death.
    - Never awards `certified=True` if testing stopped early or ran below requested budget.
    - `encounter_inputs` carries the priced rare stats, geometry and pack options of the finalist
      (see `PricedEncounter`), so the held-out workload is the one that was priced, on other seeds.
    """
    allowed_inputs = {"rare_stats", "main_geometry", "clear_geometry", "partner_geometry", "pack_clear_options"}
    encounter_inputs = {k: v for k, v in (encounter_inputs or {}).items() if v is not None}
    if set(encounter_inputs) - allowed_inputs:
        raise ValueError(f"Unknown encounter inputs {sorted(set(encounter_inputs) - allowed_inputs)}")
    ps = normalize_playstyle(playstyle)
    eff_stage = stage or ("hc_finalist" if ps == "hardcore" else "sc_finalist")
    if eff_stage not in PROGRESSIVE_BUDGETS:
        raise ValueError(f"Unknown certification stage {eff_stage!r}")
    default_m, default_b = PROGRESSIVE_BUDGETS[eff_stage]
    req_maps = _checked_runs("map_runs_override", map_runs_override, default_m)
    req_bosses = _checked_runs("boss_runs_override", boss_runs_override, default_b)
    # A budget below the stage minimum may run for diagnosis. It can never certify.
    undersized = (req_maps < default_m) or (req_bosses < default_b)
    from .research_search import _active as _research_scenario

    experimental = _research_scenario.get() is not None
    seed = int(seed_override if seed_override is not None else (HELD_OUT_SEED_HC if ps == "hardcore" else HELD_OUT_SEED_SC))

    ckey = compute_certification_cache_key(
        evaluation.stats,
        main_gem.name if main_gem is not None else evaluation.main_skill_name,
        ps,
        eff_stage,
        tier_name=tier_name,
        clear_skill=clear_gem.name if clear_gem is not None else "",
        combo_rotation_mult=combo_rotation_mult,
        pob_rev=pob_rev,
        game_data_hash=game_data_hash,
        seed=seed,
        map_runs=req_maps,
        boss_runs=req_bosses,
        evaluation=evaluation,
        map_evaluation=map_evaluation,
        encounter_inputs=encounter_inputs,
    )
    if experimental:
        cache = None  # an experimental run is never stored and never read back as an official result
    if cache is not None:
        hit = cache.get(ckey)
        known = set(CertificationReport.__dataclass_fields__)
        if hit is not None and set(hit) <= known and not _record_defects(
                hit, eff_stage, key=ckey, req_maps=req_maps, req_bosses=req_bosses):
            return CertificationReport(**hit, from_cache=True)

    # 1. Cheap (<1ms) deterministic worst-case Hardcore stress check BEFORE spending Monte Carlo CPU!
    hc_stress: HardcoreStressReport = run_deterministic_hc_stress_test(
        evaluation.stats, main_gem=main_gem, tier_name=tier_name
    )
    if ps == "hardcore" and not hc_stress.passed:
        rep = CertificationReport(
            playstyle=ps,
            stage=eff_stage,
            certified=False,
            completed_full_budget=False,
            map_runs_requested=req_maps,
            map_runs_completed=0,
            boss_runs_requested=req_bosses,
            boss_runs_completed=0,
            map_deathless_rate=0.0,
            map_completion_rate=0.0,
            xp_efficiency_factor=0.0,
            boss_kill_rate=0.0,
            boss_first_attempt_rate=0.0,
            boss_deathless_rate=0.0,
            boss_kill_ttk_seconds=120.0,
            boss_kills_per_hour=0.0,
            mana_uptime=0.0,
            hc_stress_passed=False,
            hc_stress_margin=hc_stress.margin_score,
            all_hc_scenarios_passed=False,
            failed_gates=[f"hc_stress:{c}" for c in hc_stress.failed_checks],
            cache_key=ckey,
        )
        if cache is not None:
            cache.put(ckey, rep.to_dict())
        return rep

    # 2. Run held-out Monte Carlo suite (HC short-circuits immediately on first death!)
    suite = simulate_build_suite(
        evaluation,
        main_gem=main_gem,
        boss_runs=req_bosses,
        map_runs=req_maps,
        seed=seed,
        map_evaluation=map_evaluation,
        combo_rotation_mult=combo_rotation_mult,
        clear_gem=clear_gem,
        playstyle=ps,
        tier_name=tier_name,
        stop_on_death=(ps == "hardcore"),
        **encounter_inputs,
    )

    m_rep = suite.t15_map
    b_rep = suite.pinnacle_boss
    full_done = (m_rep.runs >= req_maps) and (b_rep.runs >= req_bosses)
    failed_gates: list[str] = []

    if not full_done:
        failed_gates.append(f"incomplete_budget({m_rep.runs}/{req_maps}m,{b_rep.runs}/{req_bosses}b)")
    if m_rep.runs > req_maps or b_rep.runs > req_bosses:
        # The simulator ran a different budget from the one requested (it enforces its own floor).
        failed_gates.append(f"trial_count_mismatch({m_rep.runs}/{req_maps}m,{b_rep.runs}/{req_bosses}b)")
    if undersized:
        failed_gates.append(f"below_stage_minimum({req_maps}/{default_m}m,{req_bosses}/{default_b}b)")
    if experimental:
        failed_gates.append("experimental_rules_active")

    required = _required(suite, tier_name)
    maps, bosses = required["maps"], required["bosses"]
    if len(bosses) < required["rungs"]:
        failed_gates.append(f"boss_rungs_not_fought({len(bosses)}/{required['rungs']})")
    if maps["completion_rate"] < MAP_PASS_COMPLETION:
        failed_gates.append(f"map_completion({maps['completion_rate'] * 100:.1f}%<{MAP_PASS_COMPLETION * 100:.0f}%)")
    if ps == "hardcore":
        if not hc_stress.passed:
            failed_gates.extend(f"hc_stress:{c}" for c in hc_stress.failed_checks)
        if maps["deathless_rate"] < 1.0:
            failed_gates.append(f"hc_map_death({maps['deathless_rate'] * 100:.2f}%)")
        if not m_rep.all_hc_scenarios_passed:
            failed_gates.append("hc_dangerous_scenario_failed")
        for key, row in bosses.items():
            if row["deathless_rate"] < 1.0 or row["deaths"]:
                failed_gates.append(f"hc_boss_death({key} {row['deathless_rate'] * 100:.2f}%)")
            if row["kill_rate"] < 1.0:
                failed_gates.append(f"hc_boss_timeout({key} {row['kill_rate'] * 100:.1f}%)")
            if row["mana_uptime"] < 0.99:
                failed_gates.append(f"hc_mana_uptime({key} {row['mana_uptime'] * 100:.1f}%<99%)")
    else:
        # Softcore must keep its experience in maps, beat each required boss first time and not run dry.
        if maps["deathless_rate"] < MAP_PASS_DEATHLESS:
            failed_gates.append(f"sc_map_deathless({maps['deathless_rate'] * 100:.1f}%<{MAP_PASS_DEATHLESS * 100:.1f}%)")
        for key, row in bosses.items():
            if row["first_attempt_rate"] < LADDER_PASS_FIRST_ATTEMPT:
                failed_gates.append(f"sc_boss_first_attempt({key} {row['first_attempt_rate'] * 100:.1f}%"
                                    f"<{LADDER_PASS_FIRST_ATTEMPT * 100:.0f}%)")
            if row["mana_uptime"] < 0.95:
                failed_gates.append(f"sc_mana_uptime({key} {row['mana_uptime'] * 100:.1f}%<95%)")

    certified = full_done and (len(failed_gates) == 0)
    rep = CertificationReport(
        playstyle=ps,
        stage=eff_stage,
        certified=certified,
        completed_full_budget=full_done,
        map_runs_requested=req_maps,
        map_runs_completed=m_rep.runs,
        boss_runs_requested=req_bosses,
        boss_runs_completed=b_rep.runs,
        map_deathless_rate=m_rep.deathless_rate,
        map_completion_rate=m_rep.completion_rate,
        xp_efficiency_factor=m_rep.xp_efficiency_factor,
        boss_kill_rate=b_rep.kill_rate,
        boss_first_attempt_rate=b_rep.first_attempt_rate,
        boss_deathless_rate=b_rep.deathless_rate,
        boss_kill_ttk_seconds=b_rep.kill_ttk_seconds,
        boss_kills_per_hour=b_rep.kills_per_hour,
        mana_uptime=b_rep.mana_uptime,
        hc_stress_passed=hc_stress.passed,
        hc_stress_margin=hc_stress.margin_score,
        all_hc_scenarios_passed=m_rep.all_hc_scenarios_passed,
        failed_gates=failed_gates,
        cache_key=ckey,
        sim_suite=suite,
        exposure=_exposure(suite, ps, required),
    )
    if cache is not None:
        cache.put(ckey, rep.to_dict())
    return rep
