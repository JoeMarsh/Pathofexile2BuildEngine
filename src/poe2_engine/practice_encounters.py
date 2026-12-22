"""Serializable samples of the exact endgame workload for interactive practice."""
from dataclasses import asdict

from . import pinnacle
from .map_device import VERSION, SCHEDULE, workload
from .sim import (BOSS_PROFILES, FRESH_BOSS_DAMAGE, FRESH_BOSS_SECONDS, PINNACLE_SUITE_KEYS, T15_MAP_SCENARIOS,
                  _device_profile)

# Endgame column of the client's MonsterResistances, build 27491293 (rule ladder_boss_resistances).
# The calculator uses the mean of the five, so a fight here can favour an element more than the ranking does.
BOSS_RESISTANCES = {
    "ladder_hask": dict(fire=75, cold=0, lightning=0, chaos=0),
    "ladder_sevira": dict(fire=0, cold=0, lightning=0, chaos=0),
    "ladder_xesht": dict(fire=15, cold=15, lightning=15, chaos=0),
    "ladder_divinity": dict(fire=-15, cold=0, lightning=45, chaos=0),
    "pinnacle_arbiter": dict(fire=45, cold=-15, lightning=0, chaos=0),
}


def practice_bosses():
    """The boss ladder, easiest first, in the contract `arbiter_profile` uses for the last rung."""
    bosses = {}
    for rung, key in enumerate(PINNACLE_SUITE_KEYS, 1):
        s = pinnacle.script(BOSS_PROFILES[key].script)
        row = pinnacle.arbiter_profile() if s.corridor else dict(
            name=s.name.split(" (")[0], level=s.level, hp=s.hp, thresholds=[] if s.threshold is None else [s.threshold],
            downtime=s.downtime, estimated=True, revives=s.revives, refill=s.threshold is not None,
            beam=asdict(s.beam.hits[0]) if s.beam else None, corridor=None, seedChain=None, away=None,
            walk=dict(chance=pinnacle.WALK_CHANCE, seconds=pinnacle.WALK),
            attacks=pinnacle._contract(1, s.opening) + pinnacle._contract(2, s.later))
        bosses[key] = dict(row, rung=rung, element=s.ele, resistances=dict(BOSS_RESISTANCES[key]),
                           damageToKill=s.damage_to_kill(),
                           start=dict(damage=FRESH_BOSS_DAMAGE, seconds=FRESH_BOSS_SECONDS))
    return bosses


def practice_encounters(repeats=4):
    plans = {}
    for idx in range(len(SCHEDULE)):
        for repeat in range(repeats):
            plan = workload(idx, repeat)
            profile, sc = _device_profile(plan, T15_MAP_SCENARIOS[idx])
            packs = plan["packs"]
            # A contiguous three-pack excerpt, preferring league content.
            start = next((i for i, q in enumerate(packs[:-2]) if q["kind"] != "Map"), 0)
            key = f"{plan['preset']}-{plan['seed']}"
            plans[key] = dict(plan, packs=packs[start:start+3], first=start, totalPacks=len(packs),
                              area=sc.route_area, mobHP=profile.mob_hp, rareHP=profile.rare_hp * sc.rare_hp_mult,
                              packHit=profile.pack_hit, rareHit=profile.rare_burst_hit,
                              shockChance=sc.shock_ground_p, hazardChance=sc.ground_hazard_p)
    return dict(version=VERSION, maps=plans)
