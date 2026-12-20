"""Serializable samples of the exact endgame workload for interactive practice."""
from .map_device import VERSION, SCHEDULE, workload
from .sim import _device_profile, T15_MAP_SCENARIOS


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
                              packHit=profile.pack_dps_incoming * .52, rareHit=profile.rare_burst_hit,
                              shockChance=sc.shock_ground_p, hazardChance=sc.ground_hazard_p)
    return dict(version=VERSION, maps=plans)
