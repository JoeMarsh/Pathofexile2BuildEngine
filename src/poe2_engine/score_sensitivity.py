"""Counterfactual research over frozen builds. No archive or export dependencies."""
from dataclasses import dataclass
from math import isfinite
from statistics import fmean


@dataclass(frozen=True)
class ResearchScores:
    verified: float
    estimated: float
    potential: float

    def __post_init__(self):
        if not all(map(isfinite, (self.verified, self.estimated, self.potential))):
            raise ValueError("Non-finite research score")
        if self.potential < max(self.verified, self.estimated):
            raise ValueError("Potential must include both reference policies")

    @property
    def selection_score(self):
        return self.verified


def competition_ranks(scores):
    """Equal displayed scores share rank. Keep every build, including exact ties."""
    if any(not isfinite(value) for value in scores.values()):
        raise ValueError("Invalid score")
    ordered = sorted(scores.values(), reverse=True)
    ranks = {score: i for i, score in reversed(list(enumerate(ordered, 1)))}
    return {name: ranks[score] for name, score in scores.items()}


def compare_ranks(reference, other, cutoff=10):
    if not reference or reference.keys() != other.keys():
        raise ValueError("Paired comparison requires identical non-empty cohorts")
    a, b = competition_ranks(reference), competition_ranks(other)
    shifts = {k: a[k] - b[k] for k in a}
    changes = [k for k in a if (a[k] <= cutoff) != (b[k] <= cutoff)]
    pairs = [(x, y) for i, x in enumerate(a) for y in list(a)[i+1:]]
    reversals = sum((a[x]-a[y]) * (b[x]-b[y]) < 0 for x, y in pairs)
    return dict(reversals=reversals, top_changes=changes, winner_changed=any(
        (a[k] == 1) != (b[k] == 1) for k in a), moved=sum(d != 0 for d in shifts.values()),
        max_shift=max(map(abs, shifts.values())), shifts=shifts,
        changed_scores=sum(other[k] != reference[k] for k in a),
        mean_absolute_change=fmean(abs(other[k]-reference[k]) for k in a))


def score_counterfactual(evaluation, gem, *, seeds, tier_name="endgame", playstyle="softcore", geometry=None):
    """Apply the trainer's objective on a common benchmark to one immutable scenario."""
    from .config import BUDGET_TIERS
    from .scoring import score_evaluation, joint_fitness
    from .sim import simulate_build_suite

    if not evaluation.ok or not seeds:
        raise ValueError("Need a successful evaluation and at least one seed")
    calc = score_evaluation(evaluation, BUDGET_TIERS[tier_name], gem, estimated_divines=0, playstyle=playstyle)
    sims = [simulate_build_suite(evaluation, main_gem=gem, boss_runs=10, map_runs=6, seed=seed,
                                playstyle=playstyle, tier_name=tier_name, main_geometry=geometry)
            for seed in seeds]
    scores = [joint_fitness(calc.overall, sim.combined_sim_score) for sim in sims]
    return dict(score=round(fmean(scores), 2), seeds=scores, calculation=calc.overall,
                simulation=round(fmean(sim.combined_sim_score for sim in sims), 2),
                warnings=calc.violations)
