"""Order untried class and skill pairs by what every lane has already learned.

A hint only decides what is tried first. It never reaches a score, an archive entry or a qualification.
Offline replay of one night (docs/research/refresh-campaign.md): the first 15% of tries found three times as
many good softcore builds in this order as in random order. A skill that did well with one ascendancy tends to
do well with others, in every lane. How an ascendancy does with other skills adds a little.
"""
from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
import json
from pathlib import Path

NEUTRAL = 0.35  # rank assumed for a skill nobody has tried
EXPLORE = 0.25  # share of new tries that ignore the hints, so a rank is never the only way in
SAMPLE = 40
REFIT_EVERY = 20


def results(archive: dict) -> dict[str, float]:
    """Best verified fitness of every pair an archive has tried. A failed pair counts as zero."""
    built = archive.get("archetypes") or {}
    out = {k: 0.0 for k, n in (archive.get("arm_pulls") or {}).items() if n}
    for key, entry in built.items():
        ok = entry.get("verified") is True and not entry.get("verification_violations")
        out[key] = max(0.0, float(entry.get("fitness") or 0.0)) if ok else 0.0
    return out


def ranks(found: dict[str, float]) -> dict[str, float]:
    """Rank within one lane, 0 to 1, because fitness is not comparable between budgets and playstyles."""
    order = sorted(found.values())
    top = max(1, len(order) - 1)
    return {k: bisect_left(order, v) / top if v > 0 else 0.0 for k, v in found.items()}


class ArmHints:
    def __init__(self, shared: dict[str, dict[str, float]] | None = None) -> None:
        """`shared` holds the ranks of the other lanes."""
        self.shared = dict(shared or {})
        self.fit({})

    def fit(self, own: dict[str, float]) -> None:
        by_skill, by_ascendancy, rows = defaultdict(list), defaultdict(list), []
        self.pair = defaultdict(list)
        sources = [(ranked, 0.7) for ranked in self.shared.values()]
        if len(own) > 20:
            sources.append((ranks(own), 1.0))
        for ranked, weight in sources:
            for key, value in ranked.items():
                self.pair[key].append(value)
                ascendancy, _, skill = key.partition("::")
                by_skill[skill].append((value, weight))
                rows.append((ascendancy, skill, value, weight))
        self.skill = {}
        for name, seen in by_skill.items():
            mean = (sum(v * w for v, w in seen) + NEUTRAL) / (sum(w for _, w in seen) + 1.0)
            best = sorted((v for v, _ in seen), reverse=True)[:2]
            self.skill[name] = (mean, 0.5 * mean + 0.5 * sum(best) / len(best))
        for ascendancy, skill, value, weight in rows:
            by_ascendancy[ascendancy].append((value - self.skill[skill][0], weight))
        self.ascendancy = {a: sum(v * w for v, w in seen) / (sum(w for _, w in seen) + 6.0)
                           for a, seen in by_ascendancy.items()}

    def score(self, key: str) -> float:
        ascendancy, _, skill = key.partition("::")
        guess = self.skill.get(skill, (NEUTRAL, NEUTRAL))[1] + self.ascendancy.get(ascendancy, 0.0)
        seen = self.pair.get(key)
        return 0.65 * guess + 0.35 * sum(seen) / len(seen) if seen else guess


def load(path: Path | str | None, own_lane: str = "") -> dict[str, dict[str, float]]:
    """Ranks of the other lanes. A missing file means no hints. A damaged one is an error."""
    if path is None or not Path(path).is_file():
        return {}
    data = json.loads(Path(path).read_bytes())
    return {lane: ranked for lane, ranked in data["lanes"].items() if lane != own_lane}


def write(path: Path, archives: dict[str, Path], previous: dict[str, dict[str, float]] | None = None) -> dict[str, int]:
    """Add every readable archive with enough results to what `previous` campaigns say."""
    lanes = dict(previous or {})
    for lane, file in archives.items():
        try:
            found = results(json.loads(Path(file).read_bytes()))
        except (OSError, ValueError):
            continue
        if len(found) > 20:
            lanes[lane] = {k: round(v, 4) for k, v in ranks(found).items()}
    temp = Path(path).with_suffix(".tmp")
    temp.write_text(json.dumps({"lanes": lanes}), encoding="utf-8")
    temp.replace(path)
    return {lane: len(ranked) for lane, ranked in lanes.items()}
