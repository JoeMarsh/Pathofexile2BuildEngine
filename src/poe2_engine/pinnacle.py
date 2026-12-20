"""Arbiter of Ash, regular repeat encounter. See docs/research/arbiter.md.

Client records anchor move types and damage ratios. Schedule, contact,
effective HP and spell scaling are explicitly benchmark estimates.
"""
from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class Move:
    name: str
    skill: str
    phase: int
    windup: float
    interval: float
    radius: float
    phys: int = 0
    fire: int = 0
    heavy: bool = False
    safeZone: bool = False
    cold: int = 0
    lightning: int = 0
    chaos: int = 0


LEVEL = 82
HP = 5_040_000
REVIVES = 2
THRESHOLD = .50
DOWNTIME = 4.
# Damage before mitigation, mean of a single contact. Level 74 spell
# baseline from PoE2DB scaled by the client monster damage ratio.
ATTACK = 353.67 * 4.5
SPELL = 114.42 * 353.67 / 279.68
OPENING = (
    Move("Fireball impact", "GSDemonClawBossFireballImpact", 1, .9, 2.1, 1.8, fire=round(SPELL * 4.5)),
    Move("Wing bombs", "MPSDemonClawBossWingBombsMini", 1, 1.1, 2.7, 2.1, fire=round(SPELL * 4.5)),
    Move("Flame seed", "GSDemonClawBossFlameSeedDonutNuke", 1, 2., 3.6, 2.5,
         fire=round(SPELL * 200), heavy=True, safeZone=True),
    Move("Pulsing ball", "MPSDemonClawBossPulsingBall", 1, .8, 2.4, 1.5, fire=round(SPELL * 10)),
)
SWORD = (
    Move("Chasm slam", "GADemonClawBossChasmSlam", 2, 1.3, 3.1, 3.5,
         phys=round(ATTACK * 2 * .70), fire=round(ATTACK * 2 * .30 * 4), heavy=True),
    Move("Double slash I", "MASDemonClawBossDoubleSlash", 2, .7, .95, 2.3, phys=round(ATTACK * 1.2)),
    Move("Double slash II", "MASDemonClawBossDoubleSlash", 2, .35, 1.85, 2.3, phys=round(ATTACK * 1.2)),
    Move("Flame seed", "GSDemonClawBossFlameSeedDonutNuke", 2, 2., 3.6, 2.5,
         fire=round(SPELL * 200), heavy=True, safeZone=True),
    Move("Dash slash", "GADemonClawBossDashSlashForward", 2, .8, 2.3, 2.7, phys=round(ATTACK * 1.3)),
)


def arbiter_profile():
    """Return a fresh JSON-compatible contract for Combat Lab."""
    return dict(name="The Arbiter of Ash", level=LEVEL, hp=HP, thresholds=[THRESHOLD],
                downtime=DOWNTIME, estimated=True, revives=REVIVES,
                moves=[asdict(m) for m in OPENING + SWORD])
