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
    SIM_VERSION,
    HardcoreStressReport,
    SimSuiteReport,
    run_deterministic_hc_stress_test,
    simulate_build_suite,
)

# Held-out validation seeds (strictly disjoint from training episode seeds 1000..99999)
HELD_OUT_SEED_SC = 710_391
HELD_OUT_SEED_HC = 918_273

PROGRESSIVE_BUDGETS: dict[str, tuple[int, int]] = {
    "screening": (6, 10),
    "promising": (24, 24),
    "contender": (80, 80),
    "sc_finalist": (280, 140),
    "hc_finalist": (600, 300),
    "hc_release": (2000, 1000),
}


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
) -> str:
    """Content-addressed cache key covering build stats, PoB revision, game data, sim version, encounter rules, and seeds."""
    payload = {
        "stats": dataclasses.asdict(stats),
        "main_skill": main_skill,
        "clear_skill": clear_skill,
        "playstyle": normalize_playstyle(playstyle),
        "stage": stage,
        "tier_name": str(tier_name),
        "combo_rotation_mult": round(float(combo_rotation_mult), 4),
        "pob_rev": str(pob_rev),
        "game_data_hash": str(game_data_hash),
        "sim_version": SIM_VERSION,
        "encounter_rules_version": ENCOUNTER_RULES_VERSION,
        "seed": int(seed),
        "map_runs": int(map_runs),
        "boss_runs": int(boss_runs),
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:24]


class CertificationCache:
    """Lightweight JSON-backed cache for certification results independent of website export."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (CACHE_DIR / "certification_cache_v3.json")
        self._data: dict[str, dict[str, Any]] = {}
        self._dirty = False
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._data = raw
            except Exception:
                self._data = {}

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
        self.path.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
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
) -> CertificationReport:
    """Run deterministic pre-checks + held-out Monte Carlo certification for Softcore or Hardcore.

    - Hardcore runs cheap (<1ms) deterministic stress tests first and immediately short-circuits
      Monte Carlo runs on first observed death.
    - Never awards `certified=True` if testing stopped early or ran below requested budget.
    """
    ps = normalize_playstyle(playstyle)
    eff_stage = stage or ("hc_finalist" if ps == "hardcore" else "sc_finalist")
    default_m, default_b = PROGRESSIVE_BUDGETS.get(eff_stage, (280, 140))
    req_maps = int(map_runs_override if map_runs_override is not None else default_m)
    req_bosses = int(boss_runs_override if boss_runs_override is not None else default_b)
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
    )
    if cache is not None:
        hit = cache.get(ckey)
        if hit is not None:
            return CertificationReport(**hit)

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
    )

    m_rep = suite.t15_map
    b_rep = suite.pinnacle_boss
    full_done = (m_rep.runs >= req_maps) and (b_rep.runs >= req_bosses)
    failed_gates: list[str] = []

    if not full_done:
        failed_gates.append(f"incomplete_budget({m_rep.runs}/{req_maps}m,{b_rep.runs}/{req_bosses}b)")

    if ps == "hardcore":
        if not hc_stress.passed:
            failed_gates.extend(f"hc_stress:{c}" for c in hc_stress.failed_checks)
        if m_rep.deathless_rate < 1.0:
            failed_gates.append(f"hc_map_death({m_rep.deathless_rate * 100:.2f}%)")
        if not m_rep.all_hc_scenarios_passed:
            failed_gates.append("hc_dangerous_scenario_failed")
        if b_rep.deathless_rate < 1.0 or b_rep.one_shot_deaths > 0 or b_rep.attrition_deaths > 0:
            failed_gates.append(f"hc_boss_death({b_rep.deathless_rate * 100:.2f}%)")
        if b_rep.kill_rate < 1.0:
            failed_gates.append(f"hc_boss_timeout({b_rep.kill_rate * 100:.1f}%)")
        if b_rep.mana_uptime < 0.99:
            failed_gates.append(f"hc_mana_uptime({b_rep.mana_uptime * 100:.1f}%<99%)")
    else:
        # Softcore qualification: XP-safe juiced T15 mapping (>=97.5% deathless, target >=99%),
        # reliable Pinnacle first-attempt kills (>=88%), and sustainable mana (>=95%)
        if m_rep.deathless_rate < 0.975:
            failed_gates.append(f"sc_map_deathless({m_rep.deathless_rate * 100:.1f}%<97.5%)")
        if b_rep.first_attempt_rate < 0.88:
            failed_gates.append(f"sc_boss_first_attempt({b_rep.first_attempt_rate * 100:.1f}%<88%)")
        if b_rep.mana_uptime < 0.95:
            failed_gates.append(f"sc_mana_uptime({b_rep.mana_uptime * 100:.1f}%<95%)")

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
    )
    if cache is not None:
        cache.put(ckey, rep.to_dict())
    return rep
