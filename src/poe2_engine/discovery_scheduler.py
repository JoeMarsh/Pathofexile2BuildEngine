"""Time-balanced discovery policies. Search hints never change fitness."""
from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import random
import shutil

from .arm_hints import EXPLORE, REFIT_EVERY, SAMPLE, ArmHints

POLICIES = ("current", "evolution", "coverage", "packages", "hybrid")
# Measured over one night and one rolling session: per worker hour, combination proposals ("packages") found 24
# builds above 60 where evolution found 41, and scored 4.5 points lower on the same skill. They keep a small share
# so that new rules still get tried. A good skill on a new ascendancy gained more than another try at an old pair.
# "tune" edits the exact saved loadout of a strong build and judges each edit in the simulator. Above 68 points it
# gained about 55 points per worker hour where "refine", which generates a new build from the old one, gained 11 to 30.
SHARES = {"evolution": 0.35, "coverage": 0.10, "packages": 0.05, "refine": 0.20, "tune": 0.30}
TUNE_WITHIN = 15.0  # Tune builds at most this far below the best one of the lane.
TUNE_DEPTH = 2  # Give up on a loadout after this many tries in a row without a gain.
PLAYED_LOOKS = 4  # Fresh tries of a pair that many players use. The best of four beats a single one by 4 points.
SENSIBLE = 50.0  # From here on such a pair needs no more of them.
# Such a pair is tuned from here on, and before builds of its own strength that few people play. 22 starts below 30
# points gained 7 on average and 8 of them more than 5, where 69 stronger ones gained 4.
PLAYED_FLOOR = 15.0
PLAYED_LIFT = 20.0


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


def played_pairs(playstyle):
    """Pairs many players use, most used first. A hardcore lane starts with what hardcore players use."""
    leagues = json.loads(Path(__file__).with_name("played_pairs.json").read_bytes())["leagues"]
    order = ("hardcore", "softcore") if playstyle == "hardcore" else ("softcore", "hardcore")
    return list(dict.fromkeys(pair for league in order for pair, _ in leagues[league]))


class FirstLooks:
    """Pairs many players use, tried before the ordinary search until the lane has a sensible build of them.

    A rescored archive counts every old build as a try, and the search does not come back to a pair with a bad one.
    The old try may have failed on a rule that has changed since. One try also says little: four tries of the same pair
    often lie 10 points apart. So a pair gets up to PLAYED_LOOKS fresh tries in the life of an archive while its best
    build is below SENSIBLE. Every pair has its first one before any has a second. This decides the order of tries and
    never a score.
    """

    def __init__(self, archive, candidates, played=()):
        self.archive = archive
        self.state = archive.discovery_state.setdefault("first_looks", {})
        for key, empty in (("started", {}), ("done", {})):
            self.state.setdefault(key, empty)
        eligible = set(candidates)
        self.played = [k for k in played if k in eligible]
        self.running = set()

    def _due(self, key, busy):
        best, made = self.archive.archetypes.get(key), self._made(key)
        # A try can be lost when its lane gives way to another program, so one more than that may start.
        return (key not in busy and made < PLAYED_LOOKS and self.state["started"].get(key, 0) < made + 2
                and (best is None or best.verified is not True or best.fitness < SENSIBLE))

    def _made(self, key):
        made = self.state["done"].get(key, [])
        return len(made) if isinstance(made, list) else 1  # Archives from before v3.21 hold the result of a single try.

    def next(self, busy=()):
        """The next pair, or None for a try of the ordinary search."""
        key = min((k for k in self.played if self._due(k, busy)), key=self._made, default=None)
        if key is not None:
            self.state["started"][key] = self.state["started"].get(key, 0) + 1
            self.running.add(key)
        return key

    def done(self, key, fitness=None):
        """Book a finished try. Later tries of the ordinary search and tuning of the same pair do not count."""
        if key in self.running:
            self.running.discard(key)
            made = self.state["done"].get(key, [])
            self.state["done"][key] = [*(made if isinstance(made, list) else [made]), fitness][:PLAYED_LOOKS]


class DiscoveryScheduler:
    """Keep independent parents, concept attempts and measured worker time across slices."""

    def _parent_score(self, key):
        parent = self.parents[key]
        estimate = parent.get("experimental_fitness") if self.archive.experimental_search else None
        return parent["fitness"] if estimate is None else estimate

    def __init__(self, archive, candidates, proposals, policy, seed, hints=None, known=None, played=()):
        self.archive = archive
        self.played = set(played or ())
        self.keys = list(dict.fromkeys(candidates))
        self.policy = policy
        self.state = archive.discovery_state
        self.cost = Counter(self.state.get("seconds", {}))
        self.attempts = Counter(self.state.get("attempts", {}))
        self.concepts = Counter(self.state.get("concepts", {}))
        self.parents = self.state.setdefault("parents", {})
        self.frontier = self.state.setdefault("tradeoffs", {})
        # Per pair: `bar`, the best score a generated build reached, and `depth`, tuning tries without a gain. A tuned
        # build would beat every new idea that had no tuning yet, so a new build above the bar gets its own tuning.
        self.tuning = self.state.setdefault("tuning", {})
        self.challengers = self.state.setdefault("challengers", {})
        self.sources = {}
        self.targets = {s: min(2, n) for s, n in Counter(map(skill, self.keys)).items()}
        self.pending = {}
        self.hints = ArmHints(hints)
        self.known = known or {}  # builds from earlier campaigns, as a starting point for pairs not tried here yet
        self.fitted = -REFIT_EVERY
        self.rng = random.Random(seed)
        self.rng.shuffle(self.keys)
        self.order = {k: i for i, k in enumerate(candidates)}
        self.packages = defaultdict(list)
        for key, bp in proposals:
            if key in self.order and bp.get("id"):
                self.packages[key].append(bp)

    def _results(self):
        """Best verified fitness of every pair this lane has tried, for the hints only."""
        tried = {k for k, n in self.attempts.items() if n} | {k for k, n in self.archive.arm_pulls.items() if n}
        built = self.archive.archetypes
        return {k: float(built[k].fitness) if k in built and built[k].verified else 0.0 for k in tried}

    def _new_pair(self, untried):
        if self.rng.random() < EXPLORE:
            return self.rng.choice(untried)
        done = sum(self.attempts.values())
        if done - self.fitted >= REFIT_EVERY:
            self.hints.fit(self._results())
            self.fitted = done
        return max(self.rng.sample(untried, min(SAMPLE, len(untried))), key=self.hints.score)

    def parent(self, key):
        """The best build known for a pair, whichever lane of the search found it."""
        own, best = self.parents.get(key), self.archive.archetypes.get(key)
        if best is not None and best.verified and (own is None or self.archive.selection(best) > self._parent_score(key)):
            return best.to_dict()
        return own or self.known.get(key)

    def _tunable(self, candidates):
        """Pairs worth a tuning try, with the entry to start from."""
        built = self.archive.archetypes
        scores = [e.fitness for k, e in built.items() if k in self.order and e.verified]
        floor = max(scores, default=0.0) - TUNE_WITHIN
        out = {}
        for k in candidates:
            best, rival = built.get(k), self.challengers.get(k)
            if rival is not None:
                out[k] = dict(entry=rival["entry"], depth=0, rival=True)
            elif (best is not None and best.verified and getattr(best, "priced_spec", None)
                  and best.fitness >= (min(floor, PLAYED_FLOOR) if k in self.played else floor)
                  and self.tuning.get(k, {}).get("depth", 0) < TUNE_DEPTH):
                out[k] = dict(entry=best.to_dict(), depth=self.tuning.get(k, {}).get("depth", 0), rival=False)
        return out

    def adopt(self, seq, key):
        """Book a try that somebody else chose. It pays into the plain search, which it replaces."""
        self.pending[seq] = (key, "evolution", None)

    def tuning_source(self, seq):
        return self.sources[seq]

    def _after_tuning(self, key, source, entry, tuning):
        row = self.tuning.setdefault(key, {"bar": source["entry"]["fitness"], "depth": 0})
        row["tries"] = row.get("tries", 0) + 1
        won = entry is not None and self.archive.archetypes.get(key) is entry
        if not source["rival"]:
            # After a gain, repeat the search from the new loadout unless it already did and found no more.
            row["depth"] = int(bool((tuning or {}).get("exhausted"))) if won else row["depth"] + 1
            return
        rival = self.challengers.pop(key, None)
        if won:
            row["depth"] = int(bool((tuning or {}).get("exhausted")))
        elif entry is not None and entry.verified and entry.fitness > source["entry"]["fitness"] and rival and not rival["tries"]:
            self.challengers[key] = dict(entry=entry.to_dict(), tries=1)  # It still improves. One more try to catch up.

    def _after_build(self, key, entry):
        """Note a generated build: the new best of its pair, or a better starting point than the tuned one had."""
        row = self.tuning.get(key)
        if self.archive.archetypes.get(key) is entry:
            self.tuning[key] = {"bar": entry.fitness, "depth": 0, "tries": 0}
            self.challengers.pop(key, None)
        elif row and row.get("tries") and getattr(entry, "priced_spec", None) and entry.fitness > row["bar"]:
            row["bar"] = entry.fitness
            self.challengers[key] = dict(entry=entry.to_dict(), tries=0)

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
        tunable = self._tunable(candidates) if self.policy == "hybrid" and not self.archive.experimental_search else {}
        if tunable:
            available.append("tune")
        if self.policy == "hybrid":
            tries = sum(self.attempts.values()) + sum(t.get("tries", 0) for t in self.tuning.values())
            mean = sum(self.cost.values()) / max(1, tries) or 1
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
        elif lane == "tune":
            key = max(tunable, key=lambda k: tunable[k]["entry"]["fitness"] - self.tuning.get(k, {}).get("tries", 0)
                      + (PLAYED_LIFT if k in self.played and tunable[k]["entry"]["fitness"] < SENSIBLE else 0.0))
            self.sources[seq] = tunable[key]
        elif lane == "refine":
            key = max(viable, key=lambda k: self.archive.selection(self.archive.archetypes[k]) - 2 * self.attempts[k])
        else:
            breed = [k for k in candidates if k in self.parents]
            if breed and (not untried or self.rng.random() < 0.35):
                key = max(self.rng.sample(breed, min(3, len(breed))), key=lambda k: self._parent_score(k))
            elif untried:
                key = self._new_pair([k for k in candidates if k in untried])
            else:
                key = self.rng.choice(candidates)
        self.pending[seq] = (key, lane, (bp or {}).get("id"))
        return lane, key, bp

    def finish(self, seq, seconds, entry=None, retained=False, cancelled=False, tuning=None):
        key, lane, cid = self.pending.pop(seq)
        self.cost[lane] += seconds
        source = self.sources.pop(seq, None)
        if cancelled:
            self.state.update(seconds=dict(self.cost), deficits=self.coverage())
            return
        if source is not None:
            self._after_tuning(key, source, entry, tuning)
            self.state.update(seconds=dict(self.cost), deficits=self.coverage())
            return
        self.attempts[key] += 1
        if entry is not None and entry.verified:
            self._after_build(key, entry)
        if cid:
            self.concepts[cid] += 1
        if entry is not None and entry.verified:
            retain_tradeoffs(self.frontier, entry, cid if retained else None)
        if lane == "evolution" and entry is not None and entry.verified:
            if key not in self.parents or self.archive.selection(entry) > self._parent_score(key):
                self.parents[key] = entry.to_dict()
        self.state.update(seconds=dict(self.cost), attempts=dict(self.attempts),
                          concepts=dict(self.concepts), deficits=self.coverage())
