"""Scripted boss fights: the Arbiter of Ash and the other rungs of the boss ladder.

See docs/research/arbiter.md and docs/research/boss-ladder.md.

Client records anchor move types and damage ratios. Life, the refill, the phase
change and the arena-wide attacks were measured on 1.0 footage. Contact, sword
timing, spell scaling and how often a pattern appears are benchmark estimates.
"""
import math
from dataclasses import asdict, dataclass, replace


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
    blood: float = 0.  # share of the damage dealt that stays as Corrupted Blood
    sure: bool = False  # cannot be rolled, evaded or blocked

    @property
    def ele(self):
        return self.fire + self.cold + self.lightning


@dataclass(frozen=True)
class Barrage:
    """Hits that cover the arena except one safe spot, which moves each time.

    The boss cannot be damaged during a barrage. One position check covers all of it: the pattern
    repeats, so a player who reads it avoids every hit and one who does not is hit once.
    """
    name: str
    skill: str
    count: int
    windup: float
    spacing: float
    immune: float
    chance: float
    fire: int
    phys: int = 0

    @property
    def ele(self):
        return self.fire


@dataclass(frozen=True)
class Action:
    """One attack a boss can choose. Each hit lands its `windup` after the start, and the boss is busy for `busy`.

    Actions with the same `group` share a cooldown. Without a group an action has its own.
    """
    busy: float
    cooldown: float
    hits: tuple[Move, ...] = ()
    group: str = ""


# Nothing in the client says how a boss chooses, because its AI scripts are not shipped. On 1.0 footage of one Sevira
# fight, an even pick among the attacks that are off cooldown fits 22 choices. A fixed order and a fixed priority do not.
# The next attack starts at once, except for a walk of 1.4 to 2.2 seconds after about one attack in six.
WALK_CHANCE, WALK = .15, (1.4, 2.2)


def choose_action(actions, ready_at, now, rng):
    """Pick evenly among the actions that are off cooldown and start the cooldown of the one picked, or return None."""
    ready = [(a.group or i, a) for i, a in enumerate(actions) if ready_at.get(a.group or i, 0.) <= now]
    if not ready:
        return None
    key, action = ready[rng.randrange(len(ready))]
    ready_at[key] = now + action.cooldown
    return action


# Client mod MonsterUnique5, "monster_rarity_damage_+%_final" -35. It belongs to the set of rarity mods
# whose life part (MonsterUnique2, 29 times base life) matches the measured life of every ladder boss.
# No landed hit has confirmed it yet. See `unique_monster_damage_cut` in the registry.
RARITY_DAMAGE = .65


def spell_unit(level):
    """Mean base damage of a boss spell per point of effectiveness, before the rarity cut.

    PoB's formula with the client's scaling of these records (0.1 and 0.0175 per level). It gives the
    114.42 that PoE2DB lists for level 74.
    """
    return 3.885209 * (1 + .1 * (level - 1)) * 1.0175 ** (level - 1)


LEVEL = 82
HP = 9_400_000
REVIVES = 2
# Four of six kills locked the bar at 35 to 38%, and a phase change waits for the current attack to end. GGG lowered the
# threshold in 0.4.0 without a number.
THRESHOLD = .37
# From the last damage in phase 1 until the boss can be damaged again. Its life refills meanwhile.
DOWNTIME = 10.
# Damage before mitigation, mean of a single contact.
ATTACK = 353.67 * 4.5 * RARITY_DAMAGE
SPELL = spell_unit(LEVEL) * RARITY_DAMAGE
NUKE = round(SPELL * 200)
# The opening beam has no identified client record. One Lv74 player lost 3,035 life to a 1 s touch
# (`docs/research/arbiter.md`); scaling to Lv82 gives 3,838 post-mitigation life loss. Passing that
# post-mitigation number as raw Fire damage cut beam damage ~4x on 75% Fire Res builds (~959 taken).
# De-mitigating at capped 75% Fire Res (`* 4`) gives 15,352 raw Fire so 75% Fire Res takes 3,838.
BEAM = Move("Fire beam", "", 1, .85, 3.5, 2.5, fire=round(3035 * 353.67 / 279.68) * 4, heavy=True)
OPENING = (
    Move("Fireball impact", "GSDemonClawBossFireballImpact", 1, .9, 2.1, 1.8, fire=round(SPELL * 4.5)),
    Move("Wing bombs", "MPSDemonClawBossWingBombsMini", 1, 1.1, 2.7, 2.1, fire=round(SPELL * 4.5)),
    Move("Flame seed", "GSDemonClawBossFlameSeedDonutNuke", 1, 3.5, 5.1, 2.5,
         fire=NUKE, heavy=True, safeZone=True),
    Move("Pulsing ball", "MPSDemonClawBossPulsingBall", 1, .8, 2.4, 1.5, fire=round(SPELL * 10)),
)
SWORD = (
    Move("Chasm slam", "GADemonClawBossChasmSlam", 2, 1.3, 3.1, 3.5,
         phys=round(ATTACK * 2 * .70), fire=round(ATTACK * 2 * .30 * 4), heavy=True),
    Move("Double slash I", "MASDemonClawBossDoubleSlash", 2, .7, .95, 2.3, phys=round(ATTACK * 1.2)),
    Move("Double slash II", "MASDemonClawBossDoubleSlash", 2, .35, 1.85, 2.3, phys=round(ATTACK * 1.2)),
    Move("Flame seed", "GSDemonClawBossFlameSeedDonutNuke", 2, 3.5, 5.1, 2.5,
         fire=NUKE, heavy=True, safeZone=True),
    Move("Dash slash", "GADemonClawBossDashSlashForward", 2, .8, 2.3, 2.7, phys=round(ATTACK * 1.3)),
)


# Seen in 3 of 7 attempts, always 7 to 9 seconds after the beam started.
CORRIDOR = Barrage("Fire corridor", "GSDemonClawBossBulletHellDamageHigh", 9, 1.6, 1.8, 22., 3 / 7, NUKE)
CORRIDOR_AT = 7.7
# Follows the corridor while phase 1 lasts (2 of 2). Without a corridor it ran in 2 of 4 phase changes.
SEED_CHAIN = Barrage("Flame seed chain", "GSDemonClawBossFlameSeedDonutNuke", 6, 2.3, 2.1, 14.5, 1 / 2, NUKE)
CHAIN_AFTER_CORRIDOR = 23.
# Every phase 2 longer than 15 seconds had one stretch in which the boss was out of reach.
AWAY = 13.5
AWAY_WITHIN = 12.


def damage_to_kill():
    """Phase 1 down to the threshold, then all of the refilled life. Damage past the threshold is lost."""
    return HP * (1 - THRESHOLD) + HP


def _contract(phase, actions):
    return [dict(phase=phase, busy=a.busy, cooldown=a.cooldown, group=a.group, opens=a is _ASH_BEAM,
                 hits=[{k: v for k, v in asdict(m).items() if k not in ("skill", "phase", "interval")} for m in a.hits])
            for a in actions]


def arbiter_profile():
    """Return a fresh JSON-compatible contract for Combat Lab.

    The boss starts with the attack marked `opens` and then picks evenly among those off cooldown, as `choose_action` does.
    """
    return dict(name="The Arbiter of Ash", level=LEVEL, hp=HP, thresholds=[THRESHOLD],
                downtime=DOWNTIME, estimated=True, revives=REVIVES, refill=True, beam=asdict(BEAM),
                corridor=dict(asdict(CORRIDOR), at=CORRIDOR_AT),
                seedChain=dict(asdict(SEED_CHAIN), afterCorridor=CHAIN_AFTER_CORRIDOR),
                away=dict(seconds=AWAY, within=AWAY_WITHIN),
                walk=dict(chance=WALK_CHANCE, seconds=WALK), attacks=_contract(1, _ASH_1) + _contract(2, _ASH_2))


@dataclass(frozen=True)
class Script:
    """One boss fight as the simulator plays it: attacks from `opening` until the life threshold, then from `later`."""
    name: str
    level: int
    hp: float
    opening: tuple[Action, ...]
    later: tuple[Action, ...] = ()
    threshold: float | None = None  # life left when the phase ends. The life then refills to full
    downtime: float = 0.
    ele: str = "fire"  # the element of its elemental damage
    revives: int = 2
    beam: Action | None = None  # always the first attack
    corridor: Barrage | None = None
    corridor_at: float = math.inf
    chain: Barrage | None = None
    chain_after: float = 0.
    away: float = 0.
    away_within: float = 0.

    def damage_to_kill(self):
        return self.hp * (2 - self.threshold) if self.threshold is not None else self.hp


def _attack(level, multiplier):
    """Mean attack of a unique monster. Client DefaultMonsterStats.Damage times DamageMultiplier."""
    return {79: 324.19, 80: 333.78, 82: 353.67}[level] * multiplier * RARITY_DAMAGE


def _hit(name, attack, pct, windup, *, heavy=False, convert=0., ele="fire", blood=0., sure=False):
    """An attack at `pct` of base damage. Converted damage gets the level's +300% like the Chasm slam."""
    raw = attack * pct / 100
    return Move(name, "", 1, windup, 0., 2.5, phys=round(raw * (1 - convert)), heavy=heavy, blood=blood, sure=sure,
                **{ele: round(raw * convert * 4)})


def _cast(name, mean, windup, ele, *, heavy=True, blood=0.):
    """A spell, given by the client's mean base damage at the fight's level."""
    return Move(name, "", 1, windup, 0., 2.5, heavy=heavy, blood=blood, **{ele: round(mean * RARITY_DAMAGE)})


# The Arbiter of Ash. Cooldowns, shared cooldowns and animation lengths are client records.
_dash = SWORD[4]
_ASH_BEAM = Action(6.7, 30., (BEAM,))
_ASH_1 = (
    Action(2.2, 5., (replace(OPENING[0], windup=1.25),)),
    Action(3.7, 35., (replace(OPENING[1], windup=1.67),)),
    Action(2.9, 20., (OPENING[2],)),
    _ASH_BEAM,
    Action(.73, 8.), Action(1.33, 10.),  # side step and teleport
)
_ASH_2 = (
    Action(2.33, 10., (SWORD[1], replace(SWORD[2], windup=1.3)), "slashes"),
    Action(5.2, 10., tuple(replace(SWORD[1], name="Triple slash", windup=w) for w in (.9, 2.3, 3.7)), "slashes"),
    Action(2.3, 8., (replace(_dash, windup=1.54, phys=round(ATTACK)),)),
    Action(2.13, 8., (replace(_dash, windup=1.22, phys=round(ATTACK)),)),
    Action(2.53, 10., (replace(_dash, windup=1.44),)),
    Action(7.8, 15., tuple(replace(_dash, name="Jump slam", windup=w, phys=round(ATTACK), heavy=True) for w in (.9, 3.5, 6.))),
    Action(11.3, 55., (replace(SWORD[0], windup=8.),)),
    Action(7.7, 30., (BEAM,)),
    Action(3.1, 30., (OPENING[3],)),
    Action(7.3, 30., (SWORD[3],)),
)

# The other rungs. Life, damage, damage types, cooldowns, animation lengths and most contact times are client records, and
# the life was matched against damage counters on 1.0 footage. Sevira's timing and Hask's (through Azarian) were checked too.
_H, _S, _X, _D = _attack(79, 3.), _attack(80, 3.), _attack(79, 3.), _attack(82, 3.2)
HASK = Script("Hask, the Fallen Son (Lv 79 map boss)", 79, 1_801_770, (
    Action(2.4, 0., (_hit("Swing", _H, 100, 1.15),)),
    Action(3.6, 6., (_hit("Rubble", _H, 70, 2.04),)),
    Action(3.6, 8., (_hit("Cyclone and fire nova", _H, 100, 2.41, heavy=True, convert=.85),)),
    Action(3.1, 10., (_hit("Double slam", _H, 225, 1.67, heavy=True),)),
    Action(2.9, 15., (_hit("Lacerate", _H, 150, 1.5), _hit("Lacerate", _H, 150, 1.5))),
), revives=1)
# Sevira as patch 1.0.1 changed her (client 27615557). Three of her attacks hurt more in the centre, by 50, 33 and 30%.
# Where a player stands is not known, so half of that is added.
SEVIRA = Script("Sevira, Sovereign of Silas (Lv 80)", 80, 5_405_310, (*(_sevira := (
    Action(1.6, 0., (_hit("Swing", _S, 130, .52),)),
    Action(1.8, 12., (_hit("Delayed bite", _S, 280 * 1.25, 1.1, heavy=True, sure=True),)),
    Action(1.43, 12., (_hit("Two-part cleave", _S, 162, .35), _hit("Two-part cleave", _S, 100, .85, blood=1.5))),
    Action(3., 15., (_hit("Bat slam", _S, 162 * 1.165, 1.5, heavy=True),)),
    Action(5.7, 20., (_hit("Triple cleave", _S, 162, 2.56), _hit("Triple cleave", _S, 162, 3.18),
                      _hit("Triple cleave, last hit", _S, 200 * 1.15, 4.21, heavy=True, blood=.5))),
    Action(4., 30., (_cast("Drain beam", 2723, 1.5, "phys", blood=.31),)),  # its weakest hit leaves half of itself
)),
    # The time of the burst is assumed. The lingering damage of the ground is missing.
    Action(3., 25., (_cast("Bleeding ground burst", 2042 * 1.165, 1.5, "phys"),)),
    Action(3.9, 45., (_hit("Wave dash", _S, 175, 2.2, heavy=True, blood=.75), _hit("Wave dash, second", _S, 175, 3.5, heavy=True))),
), _sevira, threshold=.15, downtime=21., revives=2)
XESHT = Script("Xesht, We That Are One (Lv 79, quest version)", 79, 10_378_195, (
    Action(3.1, 8., (_cast("Fireball", 3175, 1.2, "fire"),)),
    Action(10., 10., tuple(_cast("Esh corpse nova", 1070, w, "lightning", heavy=False) for w in (4., 7.)), "summon"),
    Action(10., 10., tuple(_cast("Tul barrage", 594, w, "cold", heavy=False) for w in (3.5, 5., 6.5)), "summon"),
    Action(4.9, 12., (_cast("Sonic wave", 3175, 3.17, "phys"),)),
    Action(7.8, 15., tuple(_hit("Hand slam", _X, 300, w, heavy=True) for w in (2.5, 5.))),
    Action(8.3, 20., tuple(_cast("Finger flick", 1985, w, "phys") for w in (2., 4., 6.))),
    Action(3.5, 10.),  # teleport
), revives=2)
DIVINITY = Script("The Arbiter of Divinity (Lv 82)", 82, 9_461_668, (
    Action(1.45, 0., (_hit("Spear strike", _D, 70, .6, convert=.2, ele="lightning"),)),
    Action(4., 30., tuple(_hit("Wing flap", _D, pct, w, heavy=True, convert=.3, ele="lightning")
                          for pct, w in ((105, 1.), (120, 2.), (105, 3.)))),
    Action(4.2, 16.5, (_hit("Swoop, stab", _D, 115, 1.8), _hit("Swoop slam", _D, 150, 2.74, heavy=True))),
    Action(5.9, 26., (_hit("Spear toss", _D, 145, 1.6, heavy=True), _hit("Spear toss sweep", _D, 185, 4., heavy=True))),
    Action(13.2, 44., (*(_hit("Spear lacerate", _D, 162, w) for w in (2., 3.2, 4.4)),
                       _hit("Spear dash", _D, 130, 6.), _hit("Spear combination slam", _D, 280, 8., heavy=True),
                       _hit("Spear combination slam", _D, 270, 11.9, heavy=True),
                       _cast("Volatile spark", 2882, 12.6, "lightning"))),
    Action(2.9, 21., tuple(_cast("Orbiting spears", 647, w, "lightning", heavy=False) for w in (3., 6.))),
    Action(4.5, 36., (_hit("Bolt trap", _D, 280, 3.5, heavy=True),)),
), (
    Action(2.2, 0., (_hit("Spear strike", _D, 115, .9, convert=.2, ele="lightning"),)),
    Action(2.1, 12., (_hit("Blink slam", _D, 110, .9, heavy=True),)),
    Action(6.2, 30., (*(_hit("Spear combination", _D, 100, w) for w in (1.24, 2.35, 3.45)),
                      _hit("Spear combination, last hit", _D, 225, 5.84, heavy=True))),
    Action(2.9, 18., (_hit("Spear toss", _D, 145, 1.1, heavy=True), _hit("Spear toss cleave", _D, 100, 2.2))),
    Action(3.3, 15., (_hit("Stab", _D, 110, .8), _hit("Cleave", _D, 125, 1.55))),
    Action(6.2, 25., tuple(_cast("Soul release", 462, w, "lightning", heavy=False) for w in (2., 3.5, 5.))),
    Action(4.9, 35., tuple(_cast("Storm blink", 1873, w, "lightning") for w in (.8, 2.4, 4.))),
    Action(8., 45., (_hit("Triangle dash", _D, 162, 3.), _hit("Triangle split", _D, 280, 5., heavy=True),
                     _cast("Triangle beams", 936, 5.3, "lightning"))),
    Action(3.3, 36., (_hit("Bolt trap", _D, 280, 3., heavy=True),)),
), threshold=.10, downtime=6., ele="lightning", revives=2)
del _H, _S, _X, _D, _sevira, _dash


def script(key):
    """The script behind a boss profile, or None for a generic boss."""
    if key == "ash":
        # Read at the start of a fight, so one definition serves the profile, the Lab and the simulator.
        return Script("The Arbiter of Ash (Lv 82)", LEVEL, HP, _ASH_1, _ASH_2, THRESHOLD, DOWNTIME, "fire", REVIVES,
                      _ASH_BEAM, CORRIDOR, CORRIDOR_AT, SEED_CHAIN, CHAIN_AFTER_CORRIDOR, AWAY, AWAY_WITHIN)
    return {"hask": HASK, "sevira": SEVIRA, "xesht": XESHT, "divinity": DIVINITY}.get(key)
