"""The support Elemental Discharge on a spell the player casts, rule `elemental_discharge`.

The supported spell consumes an Ignite when it hits and sets off a blast. It can no longer ignite anything itself, so
a second skill has to. A consumed Ignite leaves the enemy immune to Ignite for a second. The engine pays one blast for
each such round against a boss, takes the casts of the igniting skill out of the main skill's time and charges their
Mana. Freeze and Shock, packs, and the version on a wand earn nothing yet.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .official_credit import allowed, cautious_rate

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .data_extractor import GemInfo
    from .pob_runtime import BuildStats, GroupWitness

RULE = "elemental_discharge"
PART = "ignites_on_a_boss"
SUPPORT = "Elemental Discharge"
IMMUNE_SECONDS = 1.0  # KeywordPopups 176


@dataclass(frozen=True)
class Blasts:
    igniter: GroupWitness
    rate: float
    main_share: float  # of the time, the rest goes to the igniting skill
    mana_per_second: float
    dps: float
    gain: float  # what is left after the casts taken from the main skill


def offered(gem: GemInfo | None) -> bool:
    """The support is searched only for a spell the player casts, and only while the rule is open."""
    return (gem is not None and not {"meta", "trigger", "minion", "totem", "herald", "conditional"} & set(gem.tags)
            and allowed(RULE, PART, actor=gem.name, source="supports"))


def names(supports: Iterable[Any]) -> bool:
    return any(str(getattr(s, "name", s)) == SUPPORT for s in supports or ())


def blasts(main: str, stats: BuildStats, witnesses: Iterable[GroupWitness], one_button: bool = False) -> Blasts | None:
    """The best round with one igniting skill: its casts, the next hit of the main skill, then the immunity."""
    if one_button or stats.discharge_hit <= 0 or stats.speed <= 0:
        return None
    best = None
    for w in witnesses or ():
        speed = min(w.speed, w.action_rate or w.speed)
        if (w.index == 1 or w.is_meta or w.is_reservation or w.is_minion or w.is_herald or w.is_curse or w.is_mark
                or w.trigger_rate or names(w.gems[1:]) or w.label.lower().startswith(("clear", "set-2 clear", "travel ("))
                or speed <= 0 or w.ignite_chance <= 0):
            continue
        casts = 100 / min(100.0, w.ignite_chance)
        rate = min(cautious_rate(RULE), 1 / (IMMUNE_SECONDS + casts / speed + 1 / stats.speed))
        setup = rate * casts / speed
        gain = rate * stats.discharge_hit - setup * stats.effective_dps
        if gain > (best.gain if best else 0.0):  # nobody ignites at a loss
            best = Blasts(w, rate, 1 - setup, rate * casts * w.mana_cost, rate * stats.discharge_hit, gain)
    return best if best and allowed(RULE, PART, actor=main, action=best.igniter.gem_name, source="discharge") else None


def worth(main: str, stats: BuildStats, witnesses: Iterable[GroupWitness], one_button: bool = False) -> float:
    """What the rounds add to the damage of a support trial."""
    found = blasts(main, stats, witnesses, one_button)
    return found.gain if found else 0.0
