"""Isolated paired sensitivity trials. No changes to the caller's official stats."""
from contextlib import contextmanager
from contextvars import ContextVar
from .mechanic_primitives import load_verified_interactions

ASSUMPTIONS = {
    "waystone_adjacent_pack_exposure": "Adjacent packs align with the aim line at unchanged travel distance.",
    "sunder_cascade_contact": "Sunder area centres are evenly spaced across the wave's reach.",
    "shield_wall_blast_shape": "Shield Wall segments form a straight line at the same length and count.",
    "ghost_dance_shroud_recovery": "Start every encounter with three shrouds instead of none.",
    "blink_roll_availability": "Blink is ready for every reposition: 22% faster map travel and an evasive dodge.",
    "mirage_archer_uptime_credit": "Mirage Archer or Projected Mirage adds 28% boss damage from assumed uptime.",
    "mirage_deadeye_uptime_credit": "Mirage Deadeye adds 25% boss damage from its duration over cooldown.",
    "fire_spell_on_hit_trigger_credit": "Fire Spell on Hit adds 15% boss damage from assumed trigger rate.",
    "infusion_remnant_supply_rates": "Named suppliers create and deliver infusion remnants at fixed estimated rates.",
    "shard_scavenger_reload_lift": "Shard Scavenger removes 55% of reload time whenever an ailment is consumed.",
    "blazing_vortex_copies": "Each arrow a Blazing Vortex swallows hits two targets of a pack, or adds two gas explosions on a single enemy.",
    "overlap_single_ignite": "The Ignite of a merged Hit grows with every fragment that landed.",
    "dart_traps_on_hazards": "Each activation of a hazard fires Dart Traps, within their cooldown and stored uses.",
    "spectral_impale_extraction": "Dart Traps extract spectral Impales, each with its stored damage and one Chaos explosion.",
    "charged_mark_shocked_ground": "A boss stands on the Shocked Ground of Charged Mark for 28% of its time, or 42% against a melee player.",
    "item_granted_main_skill": "The dash of Tear Through Reality hits once per cooldown, as the skill of the equipped Benevolence.",
    "tailwind_between_hits": "Every bolt of a fast skill adds its own Tailwind, up to ten.",
    "critical_weakness_from_mark": "A Mark is consumed at least every 8 seconds, so ten Critical Weakness stay up.",
    "armour_between_consumptions": "The Armour is broken for every hit of the main skill although another skill consumes it.",
    "withering_presence_boss_contact": "The boss stays within 4 metres of the player with every skill.",
    "open_weakness_window": "A boss has an Open Weakness for about a third of the fight.",
    "ignited_ground_gas_explosion": "Ignited ground dropped while moving sets off gas clouds without a Detonator.",
}
_active = ContextVar("research_scenario", default=None)


@contextmanager
def experiment(enabled=None):
    """Record only scenarios reached by the simulation. Fail closed on tier changes."""
    requested = frozenset(ASSUMPTIONS if enabled is None else enabled)
    registry = load_verified_interactions()
    if any(key not in ASSUMPTIONS or not (rule := registry.get(key)) or rule.tier != 2
           for key in requested):
        raise ValueError("Invalid or stale research assumption")
    applied = set()
    token = _active.set((requested, applied))
    try:
        yield applied
    finally:
        _active.reset(token)


def applying(key):
    active = _active.get()
    if active is None or key not in active[0]:
        return False
    active[1].add(key)
    return True


def pack_pattern(geometry, scale=1.0):
    from .skill_geometry import spatial_pattern
    pattern = spatial_pattern(geometry, scale)
    if not pattern or _active.get() is None:
        return pattern
    if (geometry.granted_effect_id == "SunderPlayer" and pattern["kind"] == "cascade"
            and applying("sunder_cascade_contact")):
        waves = pattern["waves"]
        step = geometry.range_m * scale / len(waves)
        return dict(pattern, waves=[[(i + .5) * step, r] for i, (_, r) in enumerate(waves)])
    if (geometry.granted_effect_id == "ShieldWallPlayer" and pattern["kind"] == "wall"
            and applying("shield_wall_blast_shape")):
        cells = pattern["segments"]
        width = geometry.wall_length_m / len(cells)
        return dict(pattern, segments=[[0., (i - (len(cells)-1)/2) * width, delay]
                                       for i, (_, _, delay) in enumerate(cells)])
    return pattern


def paired_score(encounter, calculation, *, seed, boss_runs, map_runs):
    from .scoring import joint_fitness
    with experiment() as applied:
        report = encounter.simulate(seed=seed, boss_runs=boss_runs, map_runs=map_runs)
    if not applied:
        return None, []
    return joint_fitness(calculation, report.combined_sim_score, valid=True), sorted(applied)
