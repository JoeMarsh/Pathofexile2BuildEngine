"""Time-balanced discovery policies. Search hints never change fitness."""
from collections import Counter, defaultdict
import math
import random
import shutil

POLICIES = ("current", "evolution", "coverage", "packages", "hybrid")
SHARES = {"evolution": 0.30, "coverage": 0.10, "packages": 0.30, "refine": 0.30}


def isolated_cache(source, target):
    """Copy immutable inputs only. Experiments own their feedback, archives and logs."""
    target.mkdir(parents=True, exist_ok=True)
    for stem in ("bases", "gems", "tree", "uniques", "constants", "beasts_spectres",
                 "discovered_combos", "discovered_mechanisms_v2"):
        path = source / (stem + ".json")
        dest = target / path.name
        if dest.exists():
            if not path.exists() or path.read_bytes() != dest.read_bytes():
                raise ValueError(f"Inputs changed for {dest}. Use a fresh experiment directory.")
        elif path.is_file():
            shutil.copyfile(path, dest)
    return target


def skill(key):
    return key.split("::", 1)[1]


def retain_tradeoffs(frontier, entry, concept, limit=8):
    """Bound the non-dominated verified alternatives without changing the official archive."""
    if not entry.verified:
        return
    metrics = (entry.sim_bosser, entry.sim_mapper, entry.sim_tank, entry.mana_uptime,
               -entry.estimated_divines, -entry.button_count)
    if not all(math.isfinite(n) for n in metrics):
        return
    rows = frontier.setdefault(entry.main_skill, [])

    def dominates(a, b):
        return all(x >= y for x, y in zip(a, b))

    if any(dominates(r["metrics"], metrics) for r in rows):
        return
    rows[:] = [r for r in rows if not dominates(metrics, r["metrics"])]
    rows.append(dict(metrics=metrics, concept_id=concept, arm=entry.archetype_key,
                     partner=entry.combo_partner, fitness=entry.fitness,
                     defence=entry.defense_profile, supports=entry.supports))
    # Preserve the best point in every dimension before filling by fitness.
    if len(rows) > limit:
        extremes = {id(max(rows, key=lambda row: row["metrics"][i])) for i in range(len(metrics))}
        rows.sort(key=lambda r: (id(r) in extremes, r["fitness"]), reverse=True)
        del rows[limit:]


class DiscoveryScheduler:
    """Keep independent parents, concept attempts and measured worker time across slices."""

    def _parent_score(self, key):
        parent = self.parents[key]
        estimate = parent.get("experimental_fitness") if self.archive.experimental_search else None
        return parent["fitness"] if estimate is None else estimate

    def __init__(self, archive, candidates, proposals, policy, seed):
        self.archive = archive
        self.keys = list(dict.fromkeys(candidates))
        self.policy = policy
        self.state = archive.discovery_state
        self.cost = Counter(self.state.get("seconds", {}))
        self.attempts = Counter(self.state.get("attempts", {}))
        self.concepts = Counter(self.state.get("concepts", {}))
        self.parents = self.state.setdefault("parents", {})
        self.frontier = self.state.setdefault("tradeoffs", {})
        self.targets = {s: min(2, n) for s, n in Counter(map(skill, self.keys)).items()}
        self.pending = {}
        self.rng = random.Random(seed)
        self.rng.shuffle(self.keys)
        self.order = {k: i for i, k in enumerate(candidates)}
        self.packages = defaultdict(list)
        for key, bp in proposals:
            if key in self.order and bp.get("id"):
                self.packages[key].append(bp)

    def coverage(self):
        valid = Counter(skill(k) for k, e in self.archive.archetypes.items()
                        if k in self.order and e.verified)
        return {s: max(0, n - valid[s]) for s, n in self.targets.items()}

    def choose(self, seq):
        active = {k for k, _, _ in self.pending.values()}
        candidates = [k for k in self.keys if k not in active] or self.keys
        debt = self.coverage()
        for k in active:
            if k not in self.archive.archetypes or not self.archive.archetypes[k].verified:
                debt[skill(k)] -= 1
        untried = {k for k in candidates if not self.attempts[k] and not self.archive.arm_pulls.get(k)}
        missing = [k for k in candidates if k in untried and debt[skill(k)] > 0]
        if not missing:
            # Allow one retry when a family has exhausted all fresh hosts
            # without enough valid builds. A second failure stays visible.
            missing = [k for k in candidates if debt[skill(k)] > 0
                       and self.attempts[k] == 1
                       and not getattr(self.archive.archetypes.get(k), "verified", False)]
        pending_ids = {cid for _, _, cid in self.pending.values()}
        packages = [(k, bp) for k, group in self.packages.items() if k not in active for bp in group
                    if bp["id"] not in pending_ids and not self.concepts[bp["id"]]]
        # Legal but unsuccessful builds remain available to mutation. Don't
        # spend a finals pass on them simply to fill a gap in the catalogue.
        viable = [k for k in candidates if (e := self.archive.archetypes.get(k))
                  and e.verified and e.fitness > 0 and (e.pinnacle_kill_rate > 0 or e.maps_per_hour > 0)]
        available = ["evolution"]
        if missing:
            available.append("coverage")
        if packages:
            available.append("packages")
        if viable:
            available.append("refine")
        if self.policy == "hybrid":
            mean = sum(self.cost.values()) / max(1, sum(self.attempts.values())) or 1
            scheduled = Counter(lane for _, lane, _ in self.pending.values())

            def deficit(lane):
                booked = self.cost[lane] + scheduled[lane] * mean
                return (sum(self.cost.values()) + mean * (len(self.pending) + 1)) * SHARES[lane] - booked
            lane = max(available, key=deficit)
        else:
            lane = self.policy if self.policy in available else "evolution"

        def depth(key):
            # A single-host skill deserves a first look before a second
            # attempt at a popular skill, even if its numeric deficit is one.
            return self.targets[skill(key)] - debt[skill(key)]

        bp = None
        if lane == "packages":
            key, bp = min(packages, key=lambda pair: (depth(pair[0]), pair[0] not in untried))
        elif lane == "coverage":
            key = min(missing, key=lambda k: (depth(k), self.order[k]))
        elif lane == "refine":
            key = max(viable, key=lambda k: self.archive.selection(self.archive.archetypes[k]) - 2 * self.attempts[k])
        else:
            # Independent parent pool. No package ranking, filters or parent leakage.
            breed = [k for k in candidates if k in self.parents]
            if breed and (not untried or self.rng.random() < 0.35):
                key = max(self.rng.sample(breed, min(3, len(breed))), key=lambda k: self._parent_score(k))
            else:
                key = self.rng.choice([k for k in candidates if k in untried] or candidates)
        self.pending[seq] = (key, lane, (bp or {}).get("id"))
        return lane, key, bp

    def finish(self, seq, seconds, entry=None, retained=False, cancelled=False):
        key, lane, cid = self.pending.pop(seq)
        self.cost[lane] += seconds
        if cancelled:
            self.state.update(seconds=dict(self.cost), deficits=self.coverage())
            return
        self.attempts[key] += 1
        if cid:
            self.concepts[cid] += 1
        if entry is not None and entry.verified:
            retain_tradeoffs(self.frontier, entry, cid if retained else None)
        if lane == "evolution" and entry is not None and entry.verified:
            if key not in self.parents or self.archive.selection(entry) > self._parent_score(key):
                self.parents[key] = entry.to_dict()
        self.state.update(seconds=dict(self.cost), attempts=dict(self.attempts),
                          concepts=dict(self.concepts), deficits=self.coverage())
