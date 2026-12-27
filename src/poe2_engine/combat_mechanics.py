"""Convert measured Preview instances into the simulator's per-skill parameters."""
from collections import deque
from dataclasses import dataclass, replace
from functools import lru_cache
import json
import math
from pathlib import Path


@lru_cache(maxsize=1)
def _definitions():
    return json.loads(Path(__file__).with_name("combat_mechanics.json").read_bytes())["skill_stats"]


def combat_parameters(instances):
    """Preserve zero values, effective level and multiple effects of one reservation."""
    definitions = _definitions()
    result = {}
    for instance in instances:
        name = instance["name"]
        if name not in definitions:
            continue
        params = result.setdefault(name, {})
        stats = instance.get("stats") or {}
        timers = instance.get("timers") or {}
        for key, field in definitions[name].items():
            if field in stats:
                params[key] = stats[field]
        for key in ("duration", "cooldown", "radius", "storedUses", "SpiritReservedBase"):
            if key in timers:
                params[key] = timers[key]
    return result


def training_verified(rule_id):
    """Only registry-confirmed interactions may earn resources or damage. The caller names no part, so an open one blocks."""
    from .mechanic_primitives import load_verified_interactions

    rule = load_verified_interactions().get(rule_id)
    return bool(rule and rule.is_verified and not any(p.state == "unresolved" for p in rule.parts))


def illusion_charges(names):
    """Lingering Illusion pays its Power Charge for a dodge roll, and Blink replaces the roll."""
    return "lingering illusion" in names and "blink" not in names


def requires_fire_infusion(gem):
    """The gem's second part needs a Fire Infusion: a Fire-Infused version, or Incinerate's Ignited Ground."""
    return any("fire-infused" in str(part.get("label", "")).lower()
               for part in (getattr(gem, "stat_sets", None) or ())) or (
        "consumes a fire infusion if possible to also create" in str(getattr(gem, "description", "") or "").lower())


@lru_cache(maxsize=4096)
def _affinity_level(chance, gain):
    """Mean Affinity (0 to 100) of one element that is the highest type in this share of the hits."""
    # Below break-even the count hangs around zero, above it climbs to the cap. Walk the chain until it settles.
    now = [0.0] * 101
    now[0 if chance * gain < (1 - chance) * TRINITY_LOSS else 100] = 1.0
    for _ in range(400):
        nxt = [0.0] * 101
        for level, share in enumerate(now):
            if share > 1e-9:
                nxt[min(100, level + gain)] += share * chance
                nxt[max(0, level - TRINITY_LOSS)] += share * (1 - chance)
        now = nxt
    return sum(level * share for level, share in enumerate(now))


TRINITY_GAIN, TRINITY_LOSS = 13, 3  # per hit at gem level 20
TRINITY_MIN_LEVEL = 9  # GrantedEffectStatSetsPerLevel[55442..55471]: gain >= 9 required for one_element_full floor


def _trinity_gain_for_level(level: int) -> int:
    """PoE2 1.0.1 client `trinity_resonance_to_grant` by gem level (`GrantedEffectStatSets[9128]`)."""
    lvl = max(1, int(level))
    if lvl <= 2:
        return 5
    if lvl <= 4:
        return 6
    if lvl <= 7:
        return 7
    if lvl == 8:
        return 8
    if lvl <= 10:
        return 9
    if lvl <= 14:
        return 10
    if lvl <= 16:
        return 11
    if lvl <= 18:
        return 12
    if lvl <= 20:
        return 13
    if lvl <= 23:
        return 14
    if lvl <= 27:
        return 15
    return 16


def trinity_affinity(rolls, gain: int = TRINITY_GAIN):
    """Total Affinity the player's own hits keep up. Each hit feeds only its highest elemental type.

    `rolls` maps an element to the lowest and highest damage of one hit, before the enemy's defences.
    """
    spans = [(float(lo), float(hi)) for lo, hi in (rolls or {}).values() if hi > 0]
    if not spans or int(gain) <= 0:
        return 0
    total = 0.0
    g_val = int(gain)
    for i, (lo, hi) in enumerate(spans):
        wins = 0.0
        for step in range(40):  # middle of 40 equal slices of this element's roll
            roll = lo + (hi - lo) * (step + .5) / 40
            beaten = 1.0
            for j, (low, high) in enumerate(spans):
                if j != i:
                    beaten *= min(1.0, max(0.0, (roll - low) / (high - low))) if high > low else (
                        1.0 if roll > low else 1 / len(spans) if roll == low else 0.0)
            wins += beaten / 40
        total += _affinity_level(round(wins, 2), g_val)
    return int(total)


def paid_affinity(stats, uses_per_second=None, main_gem=None) -> int:
    """Affinity that Trinity may count on a boss: 90, three full steps, from one elemental hit a second.

    Enforces `one_element_full` legality guards: active Trinity gem level >= 9 (gain >= 9),
    non-negative Spirit reservation, and player-own hitting skills only (excluding Totem/Trap/Minion
    proxies and `fakeHit` skills such as Flame Wall).
    """
    from .official_credit import allowed

    if float(getattr(stats, "spirit_unreserved", 0.0) or 0.0) < 0.0:
        return 0
    sf = getattr(stats, "skill_flags", None) or {}
    if sf.get("totem") or sf.get("trap") or sf.get("mine") or sf.get("minion") or sf.get("minionSkill") or sf.get("fakeHit"):
        return 0
    if main_gem is not None:
        mtags = {str(t).lower() for t in (getattr(main_gem, "tags", None) or ())}
        mname = str(getattr(main_gem, "name", "") or "").strip().lower()
        if (mtags & {"totem", "trap", "minion"}) or mname == "flame wall":
            return 0
    trinity_lvl = getattr(stats, "trinity_level", None)
    if trinity_lvl is not None and int(trinity_lvl) < TRINITY_MIN_LEVEL:
        return 0
    raw_gain = int(getattr(stats, "trinity_gain", 0) or 0)
    gain = raw_gain if raw_gain > 0 else (_trinity_gain_for_level(int(trinity_lvl)) if trinity_lvl is not None else TRINITY_GAIN)
    total = trinity_affinity(stats.element_rolls, gain=gain)
    hits = (stats.speed if uses_per_second is None else uses_per_second) * stats.hit_chance / 100
    if not total or hits < 1 or not allowed("trinity_affinity_balance", "one_element_full"):
        return 0
    return total if allowed("trinity_affinity_balance", "above_one_element") else min(90, total)


FREEZE_SECONDS, FREEZE_PENALTY, FREEZE_PENALTY_SECONDS = 4.0, 5.0, 14.0


def freeze_uptime(buildup):
    """Share of a long fight the enemy spends Frozen, with `buildup` percent of the plain threshold per second.

    Every Freeze lasts 4 seconds and raises the threshold by 500% for 14 seconds, and those penalties add up.
    """
    if buildup <= 0:
        return 0.0
    now, frozen, counted, penalties = 0.0, 0.0, 0.0, []
    for number in range(24):
        start, filled = now, 0.0
        while filled < 100:
            penalties = [end for end in penalties if end > now + 1e-9]
            speed = buildup / (1 + FREEZE_PENALTY * len(penalties))
            left = (100 - filled) / speed
            step = min(left, penalties[0] - now) if penalties else left
            filled += speed * step + 1e-9
            now += step
        penalties.append(now + FREEZE_PENALTY_SECONDS)
        now += FREEZE_SECONDS
        if number >= 8:  # the first Freezes meet fewer penalties
            frozen, counted = frozen + FREEZE_SECONDS, counted + now - start
    return frozen / counted


def freeze_interval(buildup):
    """Mean seconds from one Freeze of a boss to the next in a long fight."""
    return FREEZE_SECONDS / share if (share := freeze_uptime(buildup)) else math.inf


def stays_frozen(stats, cycle):
    """May the build count the enemy as Frozen all the time?

    A skill that uses up the Freeze is priced per Freeze already. Any other skill needs the usual 70% uptime.
    """
    from .official_credit import allowed

    if not cycle.can_freeze_pinnacle:
        return False
    if not allowed("boss_frozen_uptime", "freeze_state", source="combat_mechanics"):
        return False
    return bool(cycle.is_consume_payoff or getattr(stats, "consumes_freeze", False)
                or freeze_uptime(cycle.primer_buildup_rate_pct_per_sec) >= .7)


def last_skeleton_offerings(groups):
    """Offerings that take away more of a Skeleton build than their bonus gives. Nobody casts them.

    The bonus was worth 1.4 to 1.8 times the damage on saved builds, so half the army is the least that must remain.
    """
    return [g for g in groups if g.skewered] if skewered_army(groups) < .5 else []


def _paid_skeletons(groups):
    """The Skeletons whose damage is paid, their share of all paid damage, and the part of them that an Offering takes."""
    paid = [g for g in groups if g.index == 1 or g.included_in_full_dps]
    main = next((g for g in paid if g.index == 1 and g.skeletons), None)
    fighting = [main] if main else [g for g in paid if g.skeletons]
    if not fighting:
        return None, 0.0, 0.0
    missing = sum(g.skewered * (1.0 + fighting[0].revival_time / g.duration)
                  for g in groups if g.skewered and g.duration > 0)
    share = 1.0 if main else sum(g.own_dps * g.skeletons for g in fighting) / max(
        1.0, sum(g.own_dps * max(1, g.skeletons) for g in paid))
    return main, share, min(1.0, missing / sum(g.skeletons for g in groups))


def skewered_army(groups):
    """Share of the paid damage that is left while Offerings keep taking some of the Skeletons that deal it.

    Every cast skewers one or two Skeletons. They stay on the spike, where they do nothing, die when it ends and come
    back after the revival time. The spike is assumed to last its full duration, and the losses to fall evenly on all
    Skeletons. A player who spares the main Skeletons with a support gem or a setting would lose less.
    A paid army beside another main skill, such as a Djinn, loses its own share only.
    """
    _, share, lost = _paid_skeletons(groups)
    return 1.0 - share * lost


def companions(groups):
    """Share of the paid damage that Skeletons deal beside another main skill, and the radius of their attacks in metres."""
    main, share, lost = _paid_skeletons(groups)
    if main or share <= 0:
        return {}
    army = [(g.own_dps * g.skeletons, g.minion_area_radius / 10) for g in groups if g.included_in_full_dps and g.skeletons]
    return dict(companion_share=share * (1.0 - lost) / max(1e-6, 1.0 - share * lost),
                companion_area=sum(d * r for d, r in army) / sum(d for d, _ in army))


BURN_TICK = 0.075  # seconds between two Ignites of Incinerate
BURN_TANK = 5.0  # seconds of fuel
BURN_RESUME = 2.1  # after a dodge the player goes on with this much fuel, which burned better than 1 or a full tank
BURN_FULL = 67  # Ignites in a full tank, the magnitude that engine_bridge.lua gives to the Ignite
FLAMMABILITY_SECONDS = 8.0
NON_HIT_IGNITE_THRESHOLD = 50.0  # percent Flammability


@dataclass(frozen=True)
class CompoundingBurn:
    """Incinerate over time. One use ignites every tick, and each Ignite replaces the last one with one more compounded.

    Fuel comes only from mana spent on another skill. The last Ignite burns on while the player refuels, and a new use
    counts from one again. A dodge ends the use. `mean` is the average number of Ignites burning in a long fight.
    """

    flammability: float  # percent per tick
    duration: float
    mana: float
    regen: float
    fuel_per_mana: float  # seconds
    cost: float  # mana of the skill that refuels
    cast: float  # seconds
    swap: float = 0.0
    channel: float = BURN_TANK
    mean: float = 0.0
    spender_index: int = 0
    spender_is_util: bool = False
    spender_upkeep_mana: float = 0.0

    def fight(self, *, start_full: bool | None = None):
        return BurnFight(self, start_full=start_full)

    def average(self, horizon, *, start_full: bool | None = None):
        fight, ticks = self.fight(start_full=start_full), round(horizon / BURN_TICK)
        return sum(fight.tick() for _ in range(ticks)) / ticks

    def fresh_target(self, seconds):
        """Time to deal to monsters without Ignites what the average burn deals in `seconds`.

        Anything weaker than a boss passes 50% Flammability on the first tick.
        """
        work = max(0.0, seconds) * self.mean / BURN_TICK
        full = round(self.channel / BURN_TICK)
        ignites = math.ceil((math.sqrt(1 + 8 * work) - 1) / 2 - 1e-9)
        if ignites <= full:
            return max(seconds, ignites * BURN_TICK)
        return max(seconds, self.channel + (work - full * (full + 1) / 2) * BURN_TICK / self.mean)

    def planned(self, horizon, *, start_full: bool | None = None):
        """The same burn with the channel length that burns best."""
        plans = [replace(self, channel=seconds) for seconds in (1.0, 2.1, 3.0, 4.0, 5.0)]
        return max((replace(plan, mean=plan.average(horizon, start_full=start_full)) for plan in plans),
                   key=lambda plan: plan.mean)


def _burn_opening_full() -> bool:
    from .official_credit import allowed
    return bool(allowed("incinerate_ground_and_compounding", "opening_fuel",
                        actor="Incinerate", action="boss_start", source="combat_mechanics"))


class BurnFight:
    """One fight of a CompoundingBurn, tick by tick."""

    def __init__(self, burn, *, start_full: bool | None = None):
        prefueled = _burn_opening_full() if start_full is None else bool(start_full)
        self.burn, self.now, self.mana = burn, 0.0, burn.mana
        self.fuel = BURN_TANK if prefueled else 0.0
        self.regen = burn.regen  # zero where a simulator keeps the mana pool itself
        self.flames = deque()  # when each stack of Flammability ends
        self.count, self.used, self.channelling, self.busy = 0, 0.0, prefueled, 0.0
        self.enough = burn.channel  # fuel for the next use
        self.new = self.old = (0, -1.0)  # Ignites compounded, when it ends
        self.left = 0.0

    def _stop(self, busy):
        self.channelling, self.count, self.used, self.busy = False, 0, 0.0, busy

    def _start(self):
        self.channelling, self.enough = True, self.burn.channel
        self.old = max((ignite for ignite in (self.old, self.new) if ignite[1] > self.now), default=(0, -1.0))
        self.new = (0, -1.0)

    def tick(self, free=True, target=True):
        """Ignites that burn during this tick. A dodge is not `free`, and without a target the player only refuels."""
        burn = self.burn
        if self.regen:
            self.mana = min(burn.mana, self.mana + self.regen * BURN_TICK)
        if self.channelling and not (free and target):
            self._stop(0.0)
            self.enough = min(burn.channel, BURN_RESUME)
        if self.channelling:
            self.fuel -= BURN_TICK
            self.used += BURN_TICK
            self.flames.append(self.now + FLAMMABILITY_SECONDS)
            while self.flames[0] <= self.now:
                self.flames.popleft()
            if len(self.flames) * burn.flammability >= NON_HIT_IGNITE_THRESHOLD:
                self.count += 1
                self.new = (self.count, self.now + burn.duration)
            if self.fuel < BURN_TICK - 1e-9 or self.used >= burn.channel - 1e-9:
                self._stop(burn.swap)
        elif free:
            if self.busy > 0:
                self.busy -= BURN_TICK
            elif target and self.fuel >= self.enough - 1e-6:
                self._start()
            elif self.mana >= burn.cost and self.fuel < BURN_TANK - 1e-6:
                self.mana -= burn.cost
                self.fuel = min(BURN_TANK, self.fuel + burn.cost * burn.fuel_per_mana)
                self.busy = burn.cast
        now, self.now = self.now, self.now + BURN_TICK
        return max((ignite[0] for ignite in (self.old, self.new) if ignite[1] > now), default=0)

    def advance(self, seconds, free=True, target=True):
        """Average Ignites burning over the next `seconds`."""
        self.left += seconds
        total = ticks = 0
        while self.left >= BURN_TICK - 1e-9:
            total += self.tick(free, target)
            self.left -= BURN_TICK
            ticks += 1
        return total / ticks if ticks else 0.0


@lru_cache(maxsize=4096)
def _planned_burn(horizon, start_full, *values):
    return CompoundingBurn(*values).planned(horizon, start_full=start_full)


def compounding_burn(stats, groups, horizon, swap):
    """The best burn a build can pay for, or None when nothing refuels it."""
    from .rotation_optimizer import utility_upkeep

    main = next((g for g in groups if g.index == 1), None)
    if not main or min(main.mana_fuel, main.ignite_duration, main.flammability) <= 0:
        return None
    # Filter affordable spenders BEFORE taking max() so an uncastable skill never hides a castable one.
    spender = max(
        (
            g for g in groups
            if g.index != 1
            and min(g.mana_cost, g.speed) > 0
            and g.mana_cost <= stats.mana
            and not (
                g.is_reservation or g.is_herald or g.is_minion or g.trigger_rate
                or str(g.label or "").strip().lower().startswith(("clear", "set-2 clear"))
            )
        ),
        key=lambda g: g.mana_cost * min(3.0, g.speed),
        default=None,
    )
    if spender is None:
        return None
    swap = swap if {spender.weapon_set, main.weapon_set} == {1, 2} else 0.0
    prefueled = _burn_opening_full()
    burn = _planned_burn(horizon, prefueled, main.flammability, main.ignite_duration, stats.mana,
                         max(0.0, stats.mana_regen), main.mana_fuel / 1000, spender.mana_cost,
                         1 / min(3.0, spender.speed), swap)
    if burn.mean <= 0:
        return None
    sp_upkeep = float(utility_upkeep([spender]))
    return replace(
        burn,
        spender_index=int(spender.index or 0),
        spender_is_util=bool(spender.is_curse or spender.is_mark or spender.skewered > 0 or sp_upkeep > 0.0),
        spender_upkeep_mana=sp_upkeep,
    )


def restrict_unproven_config(cfg, gem):
    """A socket or allocated grant is not evidence of recent activation."""
    from .official_credit import allowed

    cfg.pop("Unbound", None)
    if requires_fire_infusion(gem) or not training_verified("infusion_remnant_supply_rates"):
        cfg.pop("conditionInfusionConsumedRecently", None)
    if "incendiaryShotConsumedHeat" in cfg and not (
        training_verified("incendiary_shot_heat_supply") or allowed("incendiary_shot_heat_supply", "supply")
    ):
        cfg.pop("incendiaryShotConsumedHeat", None)
    # Pinnacle Pin lasts 3.0 s followed by 13.0 s of 6x threshold (`GameConstants[46,48,49]`, <=19% ceiling).
    # Never grant permanent 100%-uptime Pin flags while `pin_and_pacify` is unverified!
    if ("conditionEnemyPinned" in cfg or "conditionPinnedEnemyRecently" in cfg) and not (
        training_verified("pin_and_pacify") or allowed("pin_and_pacify", "boss_uptime")
    ):
        cfg.pop("conditionEnemyPinned", None)
        cfg.pop("conditionPinnedEnemyRecently", None)


class ManaRemnantCycle:
    """Single-target estimate. Assume immediate collection of earned remnants."""

    def __init__(self, rule, crit):
        self.mana = rule["mana"]
        self.period = rule["period"] / 1000
        self.ailments = [(p / 100, duration) for p, duration in rule["ailments"] if p > 0 and duration > 0]
        self.crit = crit / 100
        self.ready = self.afflicted = self.progress = 0.0

    def advance(self, dt):
        self.ready = max(0, self.ready - dt)
        self.afflicted = max(0, self.afflicted - dt)

    def paid_hits(self, hits, rng):
        self.progress += hits
        gain = 0
        while self.progress >= 1:
            self.progress -= 1
            if self.afflicted > 0 and self.ready <= 1e-9 and rng.random() < self.crit:
                self.ready = self.period
                gain += self.mana
            for chance, duration in self.ailments:
                if rng.random() < chance:
                    self.afflicted = max(self.afflicted, duration)
        return gain


def infusion_encounter(stats, cycle, multiplier, witnessed):
    """Replace steady-state mana throttling with the live encounter debit."""
    from dataclasses import replace

    if not cycle.priced_infusion:
        return stats, multiplier, witnessed
    stats = replace(stats, mana_cost=stats.mana_cost + cycle.infusion_mana_per_use)
    eta = cycle.mana_throttle_mult
    if 0 < eta < 1:
        return stats, min(1.0, multiplier / eta), witnessed / eta
    return stats, multiplier, witnessed


INFUSION_RULE, FROST_BOMB_PART = "frost_bomb_cold_pickup", "cold_infusion"
FROST_BOMB_FUSE = 4.0  # seconds until it goes off, client
# With these at work nobody counted what one bomb adds: they use Cold Infusions themselves, or leave them in a way that
# was not looked at. Snap and Siphon Elements only add more. A full store means that the next cast has one to use.
COLD_INFUSION_RIVALS = {"Powered by Verisium", "Ice Nova", "Spark", "Frost Darts", "Firestorm", "Shard of Winter",
                        "Arohongui's Bloodmoon"}


def frost_bomb_infusions(main_gem, supports, groups, stats):
    """A Frost Bomb that infuses casts of the main skill on one boss: (bomb, seconds between two bombs, damage factor).

    Every filmed bomb left one Cold Infusion, taken up without a step. One bomb may stand, so the next waits until it
    went off. An echo or a passive may add more, which nobody counted. Skills that take Fire or Lightning get nothing,
    and with Elemental Equilibrium the bomb leaves Fire instead. An Inhibitor support keeps the main skill from taking it.
    """
    from .official_credit import allowed, cautious_rate

    main = next((g for g in groups or () if g.index == 1), None)
    if main is None or stats.speed <= 0 or not 0 < main.own_dps < main.infused_dps or (
            "Elemental Equilibrium" in stats.allocated_keystones) or any(
            getattr(s, "name", s) in ("Cold Inhibitor", "Infusion Inhibitor") for s in supports or ()):
        return None
    if any(g.index != 1 and g.gem_name in COLD_INFUSION_RIVALS and not str(g.label or "").strip().lower().startswith(
            ("clear", "set-2 clear")) for g in groups):
        return None
    bomb = next((g for g in groups if g.index != 1 and g.gem_name == "Frost Bomb" and not g.trigger_rate
                 and not g.is_meta and not str(g.label or "").strip().lower().startswith(("clear", "set-2 clear"))
                 and min(g.cooldown, g.action_rate) > 0 and g.mana_cost <= stats.mana), None)
    if bomb is None or not allowed(INFUSION_RULE, FROST_BOMB_PART, actor=bomb.gem_name, action=main_gem.name,
                                   amount=1.0, unit="infusions_per_use", source="combat_mechanics"):
        return None
    period = 1 / bomb.action_rate + max(bomb.cooldown, FROST_BOMB_FUSE)  # as the boss cycle spaces a partner's casts
    share = min(1.0, cautious_rate(INFUSION_RULE) / (period * stats.speed))
    return bomb, period, 1.0 + share * (main.infused_dps / main.own_dps - 1.0)


def seed_cycle_seconds(*, hit, threshold, threshold_pct, duration, delay, rate, action_rate, cooldown):
    """Diagnostic single seed, mean direct hits, wait for impact before replanting.

    No movement, secondary hits, mana starvation or hit variance. The
    detonation cannot feed the cast that triggered it. Zero means no payout.
    """
    from math import ceil
    if min(hit, threshold, threshold_pct, duration, rate, action_rate) <= 0:
        return 0.0
    hits = ceil(threshold * threshold_pct / 100 / hit)
    impact = hits / rate + delay
    if impact >= duration:
        return 0.0
    return max(cooldown, 1 / action_rate + impact)


def fire_infusion_cycle(main, groups, casts_per_second, *, one_button, max_mana,
                        diagnostic=False, seed=None):
    """Bound an infused stat set by compatible, paid sources on a single boss.

    Return (DPS multiplier, extra mana per main cast). This never adds DPS
    above the witness. A missed detonation or pickup can lower actual uptime.
    Use the uninfused ignite chance to avoid bootstrapping from the payoff.
    """
    if main.infusion_element != "fire" or main.own_dps <= 0 or main.infusion_base_dps <= 0:
        return 1.0, 0.0
    rate = max(.01, casts_per_second)
    plain = min(1.0, main.infusion_base_dps / main.own_dps)
    siphon = diagnostic or training_verified("siphon_fire_pickup")
    manual = not one_button and (diagnostic or training_verified("living_bomb_fire_pickup"))
    if not siphon and not manual:
        return plain, 0.0
    rule = combat_rules()["fire_infusion"]
    chance = max((g.siphon_fire for g in groups if g.gem_name == rule["passive"]), default=0)
    passive = min(1.0, main.infusion_base_ignite / 100) * min(1.0, chance / 100) if siphon else 0.0
    supply, setup, cost = 0.0, 0.0, 0.0
    if manual and seed:
        for g in groups:
            if g.gem_name != rule["manual"] or g.speed <= 0 or g.mana_cost > max_mana:
                continue
            cycle = seed_cycle_seconds(**seed, rate=rate, action_rate=g.action_rate, cooldown=g.cooldown)
            if not cycle:
                continue
            # Project casts and setup onto the same wall-clock interval.
            casts = max(1, round((cycle - 1 / g.action_rate - seed["delay"]) * rate))
            supply = min(1 / casts, 1 - passive)
            setup = max(0, cycle * rate / casts - 1)
            cost = supply * g.mana_cost
            break
    fraction = min(1.0, passive + supply)
    return (plain + fraction * (1 - plain)) / (1 + setup), cost


@lru_cache(maxsize=1)
def combat_rules():
    """Data shared by rotation pricing, skill measurement and interactive replay."""
    return json.loads(Path(__file__).with_name("combat_mechanics.json").read_bytes())["rules"]


def measure_secondary_skills(worker, xml, *, attack_row=None):
    """Sample each configured group as primary to recover costs, rates and disable reasons.

    Intended for detailed evaluation and audits, not per-candidate training.
    An animation rate (CastRate) must not be replaced with cooldown-limited Speed.
    """
    import xml.etree.ElementTree as ET

    rules = combat_rules()
    root = ET.fromstring(xml)
    build = root.find("Build")
    result = {}
    fields = ("ManaCost", "ManaPercentCost", "ManaPercentPerSecondCost", "LifeCost",
              "LifePercentCost", "Cooldown", "Duration", "CastSpeed", "CastRate",
              "Speed", "AverageHit", "AreaOfEffectRadiusMetres")
    skills = root.find("Skills")
    if skills is None or build is None:
        return result
    sets = skills.findall("SkillSet")
    active = next((s for s in sets if s.get("id") == skills.get("activeSkillSet")), None)
    if active is None:
        active = sets[0] if sets else skills
    for index, group in enumerate(active.findall("Skill"), 1):
        if not len(group) or group.get("enabled") == "false" or group[0].get("enabled") == "false":
            continue
        name = group[0].get("nameSpec")
        parts = rules["measured_parts"].get(name, 0)
        if not parts:
            continue
        build.set("mainSocketGroup", str(index))
        original = group.get("mainActiveSkill", "1")
        for part in range(1, parts + 1):
            group.set("mainActiveSkill", str(part))
            evaluation = worker.evaluate_xml(ET.tostring(root, encoding="unicode"))
            if not evaluation.ok:
                continue
            raw = worker.skill_output()
            row = raw["stats"]
            key = name + " command" if raw["name"] == "Command" else raw["name"]
            if key in result and part == 1:
                continue
            values = {k: row[k] for k in fields if k in row}
            if raw.get("disabled"):
                values["disabled"] = raw["disabled"]
            if evaluation.stats.minion_hit_dps:
                values["minionDps"] = evaluation.stats.minion_hit_dps
            if attack_row and key in ("Gale Force", "Whirlwind") and row.get("AverageHit"):
                values["attack"] = attack_row(row)
            result[key] = values
        group.set("mainActiveSkill", original)
    tree = root.find("Tree/Spec")
    if tree is not None and str(rules["rupture_node"]) in tree.get("nodes", "").split(","):
        if not worker.evaluate_xml(xml).ok:
            raise ValueError("Cannot restore the source build to measure on-kill explosions")
        rule = worker.explosion_rule(rules["rupture_node"])
        if rule:
            result["EnemyExplode"] = rule
    return result


def apply_combat_measurements(mechanics, secondary, max_mana):
    """Attach the effective timing, resource costs, skill origins and command grants."""
    instances = mechanics.pop("instances", [])
    if instances:
        mechanics["params"] = combat_parameters(instances)
        fields = ("id", "name", "level", "quality", "source", "supports", "set")
        mechanics["sources"] = [{k: g[k] for k in fields if k in g} for g in instances]
    if secondary is None:
        return
    mechanics["costs"] = secondary
    if secondary.get("Elemental Conflux", {}).get("Duration"):
        mechanics["conflux"] = secondary["Elemental Conflux"]["Duration"]
    extra = mechanics.setdefault("extraSkills", {})
    params = mechanics.setdefault("params", {})
    for name, row in secondary.items():
        if name in extra:
            extra[name]["cost"] = row.get("ManaCost", 0) + round(row.get("ManaPercentCost", 0)*max_mana/100)
    _DJINN_CMD_MANA_RATIO = {
        "Kelari's Deception": 58.0 / 37.0,
        "Kelari's Judgement": 39.52 / 37.0,
        "Ruzhan's Gambit": 47.0 / 29.0,
        "Ruzhan's Reckoning": 68.0 / 29.0,
        "Ruzhan's Fury": 41.0 / 29.0,
    }
    for action, owner in combat_rules()["commands"].items():
        command = secondary.get(owner + " command")
        if command and command.get("Speed"):
            params[action] = {"owner": owner}
            base_cost = float(command.get("ManaCost", 0) or 0.0)
            ratio = _DJINN_CMD_MANA_RATIO.get(action, 1.0)
            extra[action] = {"cost": round(base_cost * ratio, 2),
                             "rate": command.get("CastRate") or command["Speed"]}
