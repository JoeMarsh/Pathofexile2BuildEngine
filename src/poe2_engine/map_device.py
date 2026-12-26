"""Deterministic T15 workloads. Client affixes, estimated encounter populations."""
from __future__ import annotations

from collections import Counter
from functools import lru_cache
import math
import random
import re

from .map_pool import AFFIXES, POOLS

VERSION = "t15-1.0-27491293-v1"
PRESETS = ("basic", "standard", "juiced", "heavy", "stress")
# Screening covers ordinary maps, corrupted-level danger is not assumed.
SCHEDULE = ("juiced", "standard", "heavy", "juiced", "standard", "stress", "basic")
STRESS = (
    ("MapMonsterCritIncrease3", "MapMonsterDamageAsLightning3", "MapSpreadShockedGround3"),
    ("MapMonsterDamageAsChaos3", "MapMonsterPoisoning3", "MapPlayerRecoveryRate3"),
    ("MapMonsterSpeedIncrease3", "MapMonsterArmourBreak3", "MapMonsterDamageIncrease3"),
    ("MapMonstersElementalPenetration3", "MapPlayerMaximumResists3", "MapPlayerElementalWeakness1"),
)
TABLETS = tuple(k for k in POOLS if k != "T15")


def slots(count):
    return 3 if count >= 6 else 2 if count >= 3 else int(count > 0)


def _roll(rng, base, counts, high=False, forced=(), exclude=()):
    used = {family for key in exclude for family in AFFIXES[key][1]}
    rows = []
    for side, count in enumerate(counts, 1):
        required = [key for key in forced if AFFIXES[key][0] == side]
        if len(required) > count:
            raise ValueError("Too many required affixes")
        for _ in range(count):
            eligible = {k: w for k, w in POOLS[base].items()
                        if AFFIXES[k][0] == side and used.isdisjoint(AFFIXES[k][1])}
            key = required.pop(0) if required else rng.choices(list(eligible), list(eligible.values()))[0]
            if key not in eligible:
                raise ValueError(f"Incompatible {base} affix {key}")
            _, families, ranges = AFFIXES[key]
            used.update(families)
            values = {name: (lo if hi <= 0 else hi) if high else rng.randint(lo, hi)
                      for name, (lo, hi) in ranges.items()}
            rows.append(dict(id=key, side=side, stats=values))
    return rows


def _name(key):
    return {
        "MapSpreadBurningGround3": "Burning ground",
        "MapSpreadShockedGround3": "Shocked ground",
        "MapSpreadChilledGround3": "Chilled ground",
        "MapPlayerEnfeeble1": "Enfeeble zones",
        "MapPlayerTemporalChains1": "Temporal Chains zones",
        "MapPlayerElementalWeakness1": "Elemental Weakness zones",
        "MapPlayerRecoveryRate3": "Player life and ES recovery",
        "MapMonsterCritIncrease3": "Monster critical chance",
        "MapMonsterStunAilmentThreshold3": "Monster stun threshold",
        "MapMonsterEnergyShield1": "Monster life as extra ES",
        "MapMonstersBaseSelfCriticalMultiplier3": "Reduced critical damage taken by monsters",
    }.get(key) or re.sub(r"(?<!^)(?=[A-Z])", " ", re.sub(r"^Map|^Tower|\d+$", "", key))


def _label(row):
    name = _name(row["id"])
    stat, value = next(iter(row["stats"].items()))
    if "%" in stat or stat == "map_monsters_additional_elemental_resistance":
        return f"{name} ({value:+}%)"
    return name


def _scale_tablet_value(value: int | float, scale: float) -> int:
    """Scale a Tablet explicit modifier value under PoE2 1.0.1 City reduced-effect rounding.

    Patch 1.0.1: "x% reduced Effect of Tablet Explicit Modifiers stats now round up."
    """
    if scale == 1 or value == 0:
        return int(value)
    rounded = math.ceil(abs(value) * scale - 1e-12)
    return -rounded if value < 0 else rounded


def _resolve(rows, tablets, scale):
    # Resolve the same inputs for the simulator and the browser. Never count
    # item rarity, currency or XP as increased damage.
    v = Counter()
    for row in rows:
        v[row["id"]] += next(iter(row["stats"].values()))
        v.update(row["stats"])
    for tab in tablets:
        for row in tab["mods"]:
            v[row["id"]] += _scale_tablet_value(next(iter(row["stats"].values())), scale)
    pct = lambda k: v[k] / 100
    return dict(
        pack=(1 + pct("map_pack_size_+%_final_from_map")) * (1 + pct("TowerPackSizeIncrease1")),
        rarity=pct("map_number_of_magic_and_rare_packs_+%_final_and_rare_monster_modifiers_chance_+%_final_from_map")
               + pct("TowerMonsterRarityIncrease1"),
        magic=pct("TowerMagicPackIncrease1"), rare=pct("TowerRarePackIncrease1"),
        potency=(1 + pct("map_monster_potency_+%_final_from_map")) * (1 + pct("TowerMonsterEffectiveness1")),
        speed=1 + pct("MapMonsterSpeedIncrease3"), damage=1 + pct("MapMonsterDamageIncrease3"),
        life=1 + pct("MapMonsterLifeIncrease3"), shield=pct("MapMonsterEnergyShield1"),
        resistance=v["MapMonsterElementalResistances3"], armour=pct("MapMonsterArmoured1"),
        evasion=pct("MapMonsterEvasive1"), accuracy=pct("MapMonsterAccuracy3"),
        recovery=1 + pct("MapPlayerRecoveryRate3"), flask=1 + pct("MapPlayerFlaskChargeGain3"),
        cooldown=1 + pct("MapPlayerCooldownRecovery3"), critChance=.05 * (1 + pct("MapMonsterCritIncrease3")),
        critBonus=.3 + pct("map_monsters_critical_strike_multiplier_+"),
        critDefence=pct("MapMonstersBaseSelfCriticalMultiplier3"),
        extra={k: pct(f"MapMonsterDamageAs{k}3") for k in ("Fire", "Cold", "Lightning", "Chaos")},
        penetration=v["MapMonstersElementalPenetration3"], maxLoss=-v["MapPlayerMaximumResists3"],
        poison=pct("MapMonsterPoisoning3"), bleed=pct("MapMonsterBleeding3"),
        armourBreak=pct("MapMonsterArmourBreak3"), stun=pct("MapMonsterStunBuildup3"),
        threshold=pct("map_monsters_ailment_threshold_+%"), stunThreshold=pct("MapMonsterStunAilmentThreshold3"),
        ailments=pct("MapMonsterElementAilmentChance3"), curseLoss=-pct("MapMonstersCurseEffectOnSelf3"),
        enfeeble=bool(v["MapPlayerEnfeeble1"]), slow=bool(v["MapPlayerTemporalChains1"]),
        weakness=bool(v["MapPlayerElementalWeakness1"]), chill=pct("MapSpreadChilledGround3"),
        shock=bool(v["MapSpreadShockedGround3"]), burn=bool(v["MapSpreadBurningGround3"]),
        bossMods=v["TowerMapAdditionalUniqueMonsterModifier"],
        breach=v["TowerBreachAdditionalRares"], abyss=v["TowerAbyssRareMonsterIncrease"],
        expedition=v["TowerExpeditionUnearthedRares"],
        events={k: v[k] for k in ("TowerAdditionalStrongbox1", "TowerAdditionalEssence1",
                "TowerAdditionalExile1", "TowerAdditionalStoneCircle", "TowerAdditionalAzmeriWisp1") if v[k]},
        leaguePack={"Delirium": pct("TowerDeliriumPackSizeIncrease"), "Breach": pct("TowerBreachMonsterQuantity"),
                    "Abyss": pct("TowerAbyssMonsterIncrease"), "Temple": pct("TowerIncursionPackSize")},
        ritualRare=pct("TowerRitualRareMonsters"), ritualMagic=pct("TowerRitualMagicMonsters"))


@lru_cache(maxsize=2048)
def generate_map(preset="juiced", seed=0, city=False, tablet_types=None):
    """Read-only JSON contract. Seed is a workload index, independent of combat RNG."""
    if preset not in PRESETS:
        raise ValueError(preset)
    rng = random.Random(1729 + seed)
    heavy = preset in ("heavy", "stress")
    n = 0 if preset == "basic" else rng.choice((3, 4)) if preset == "standard" else 6
    forced = STRESS[seed % len(STRESS)] if preset == "stress" else ()
    rows = _roll(rng, "T15", (n // 2, n - n // 2), heavy, forced)
    capacity = slots(n) + int(city)
    count = rng.randint(1, 2) if preset == "standard" else capacity
    kinds = tuple(rng.choices(TABLETS, k=count)) if tablet_types is None else tablet_types
    if len(kinds) > capacity or any(k not in TABLETS for k in kinds):
        raise ValueError("Invalid tablet loadout")
    tabs = [dict(kind=k, mods=_roll(rng, k, (2, 2) if heavy else (1, 1), heavy)) for k in kinds]
    scale = .75 if city else 1
    bonus = []
    for tab in tabs:
        for m in tab["mods"]:
            if m["id"] == "TowerMapAdditionalModifier":
                extra_mods = _scale_tablet_value(next(iter(m["stats"].values())), scale)
                for _ in range(max(0, extra_mods)):
                    bonus += _roll(rng, "T15", rng.choice(((1, 0), (0, 1))), exclude=[r["id"] for r in rows + bonus])
    e = _resolve(rows + bonus, tabs, scale)
    atlas = ["Divine Power", "Environment of the Exceptional"] if heavy else []
    if city:
        atlas.append("History of the Precursors")
    events = list(kinds)
    # Unused slots can still roll content. The chance and event sizes are estimates.
    for _ in range(capacity - len(kinds)):
        if rng.random() < .25:
            events.append(rng.choice(TABLETS))
    route = ["Map"] * 50
    for kind in events:
        route += [kind] * {"Breach": 5, "Ritual": 3, "Abyss": 4, "Expedition": 3,
                           "Temple": 3, "Delirium": 4}.get(kind, 0)
    for key, count in e["events"].items():
        route += [key] * count
    rng.shuffle(route)
    packs = []
    for i, kind in enumerate(route):
        magic = rng.random() < .15 * (1 + e["magic"] + e["ritualMagic"] * (kind == "Ritual")) * (1 + e["rarity"])
        size = 8 * e["pack"] * (1 + e["leaguePack"].get(kind, 0))
        gap = rng.choice((4, 6, 8, 12, 14, 18, 24)) if kind == "Map" else rng.choice((3, 4, 6, 8))
        packs.append(dict(count=round(size * rng.uniform(.65, 1.35)), gap=gap,
                          lateral=rng.choice((0, 1.6, 3.2, 6.4)), magic=magic, kind=kind))
    rares = round(5 * (1 + e["rarity"]) * (1 + e["rare"]) + .15 * (len(route) - 50)
                  + e["ritualRare"] * events.count("Ritual")) + e["breach"] + e["abyss"] + e["expedition"]
    return dict(version=VERSION, preset=preset, seed=seed, slots=capacity, revives=min(5, 6 - n), mods=rows, bonus=bonus,
                tablets=tabs, atlas=atlas, tabletScale=scale, effects=e, events=events,
                labels=[_label(r) for r in rows + bonus], packs=packs, rares=rares,
                overseers=kinds.count("Overseer"), irradiated=kinds.count("Irradiated"))


def workload(index, repeat=0):
    return generate_map(SCHEDULE[index], index + 7 * repeat, index == 2 and repeat % 3 == 2)


def compatibility(scenarios):
    """Conditional observations, never infer causal risk from a single death."""
    counts = {}
    for scenario in scenarios.values():
        for mod in scenario.get("affixes", ()):
            n, deaths = counts.get(mod, (0, 0))
            counts[mod] = n + 1, deaths + int(scenario["outcome"] != "deathless")
    summary = []
    for mod, (n, failures) in counts.items():
        if n < 4:
            continue
        name = _name(mod)
        rating = "Avoid" if failures * 2 >= n else "Caution" if failures else "Deathless"
        summary.append(dict(mod=name, runs=n, failures=failures, rating=rating))
    return sorted(summary, key=lambda x: (-x["failures"] / x["runs"], -x["runs"], x["mod"]))
