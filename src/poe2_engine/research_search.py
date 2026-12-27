"""Isolated paired sensitivity trials. No changes to the caller's official stats."""
from contextlib import contextmanager
from contextvars import ContextVar
from .mechanic_primitives import load_verified_interactions

ASSUMPTIONS = {
    "waystone_adjacent_pack_exposure": "Adjacent packs align with the aim line at unchanged travel distance.",
    "sunder_cascade_contact": "Sunder shockwaves kill pack monsters outside the fissure corridor.",
    "shield_wall_blast_shape": "Shield Wall segments form a straight line at the same length and count.",
    "wind_dancer_stage_loss": "Wind Dancer holds evasion stages between enemy hits.",
    "convalescence_recharge_end": "Convalescence resumes cooldown immediately if Energy Shield refills early.",
    "ghost_dance_shroud_recovery": "Start every encounter with three shrouds instead of none.",
    "blink_roll_availability": "Blink uses 1.0.1 kinematic travel speed bounded by distance, cooldown, cast time and movement speed, plus evasive dodge.",
    "mirage_archer_uptime_credit": "Projected Mirage adds secondary-skill witness DPS scaled by duration over cooldown on bosses (excluding Blink).",
    "mirage_deadeye_uptime_credit": "Mirage Deadeye adds secondary-skill witness DPS scaled by duration over cooldown.",
    "fire_spell_on_hit_trigger_credit": "Fire Spell on Melee Hit adds witnessed triggered Fire Spell DPS on melee attacks against bosses.",
    "infusion_remnant_supply_rates": "Element-matched suppliers deliver infusion remnants bounded by 1.0.1 cooldown and ailment ceilings.",
    "shard_scavenger_reload_lift": "Shard Scavenger removes up to 49.6% (3.0 s buff / 6.05 s ICD Q0 ceiling) of reload time whenever an ailment or broken armour is consumed.",
    "frozen_locus_breaking_hit": "Manual hits (including Hand of Chayula) break the player's own Frozen Locus Ice Crystal.",
    "kurgals_leash_command_uptime": "Kurgal's Leash grants Unholy Might on viable lone-boss Commands.",
    "ice_shot_spray_at_every_hit": "Forked, chained, or pierced Ice Shot arrows spray a fresh shard cone at secondary hits.",
    "uruks_smelting_stacks": "Each Full Break with the Uruk's Smelting skill adds 5% increased Physical damage taken (up to 20%).",
    "burgeon_channel_seconds": "Burgeon I/II grants 10%/20% MORE damage per full second channelled (up to 40%) on release-channel skills.",
    "gas_cloud_detonation": "A weapon-compatible Detonator skill explodes gas clouds at a paid alternating cadence.",
    "conditional_triggered_parts": "Shadow Assault Shade Dash and Shred Ice Fragments trigger during boss fights.",
    "herald_ailment_triggers": "Strike Splash and lethal single-poison Herald of Plague spread map-pack kills.",
    "pin_and_pacify": "Pinnacle bosses stay Pinned for conditionEnemyPinned uptime.",
    "snap_ailment_supply": "Ball Lightning, Thunderstorm, Eye of Winter, and Solar Orb supply multi-hit boss ailments for Snap and Elemental Sundering.",
    "rain_bolt_spread": "Three Icestorms overlap on one boss and storms keep falling during other casts.",
    "covenant_zone_and_tribute": "Infernal Covenant GlobalEffect buffs (Beidat/Ghorr/K'Tash) stay active during boss fights.",
    "own_second_part": "Delayed second parts such as Earthquake Aftershock still hit a moving boss.",
    "living_bomb_fire_pickup": "Living Bomb boss seed detonation and Fire Infusion pickup occur at L82 base threshold.",
    "siphon_fire_pickup": "Siphon Elements spawns Fire Infusion remnants on Ignites at gem-witnessed chance.",
    "hollow_focus_bell_strike": "Hollow Focus ethereal bells spawn within 2.3 m and trigger Shockwaves on boss fights.",
    "ruzhan_brand_limit": "Shortening Ruzhan's Brand DetonationTime below 3.0s raises boss explosion rate above 1.0/s without overwriting brands.",
    "blazing_vortex_copies": "Each arrow a Blazing Vortex swallows hits two targets of a pack, or adds two gas explosions on a single enemy.",
    "charged_mark_shocked_ground": "A boss stands on the Shocked Ground of Charged Mark for 28% of its time, or 42% against a melee player.",
    "item_granted_main_skill": "The dash of Tear Through Reality hits once per cooldown, as the skill of the equipped Benevolence.",
    "critical_weakness_from_mark": "A Mark is consumed at least every 8 seconds, so ten Critical Weakness stay up.",
    "armour_between_consumptions": "The Armour is broken for every hit of the main skill although another skill consumes it.",
    "withering_presence_boss_contact": "The boss stays within 4 metres of the player with every skill.",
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
    if (geometry.granted_effect_id == "ShieldWallPlayer" and pattern["kind"] == "wall"
            and applying("shield_wall_blast_shape")):
        cells = pattern["segments"]
        width = geometry.wall_length_m / len(cells)
        return dict(pattern, segments=[[0., (i - (len(cells)-1)/2) * width, delay]
                                       for i, (_, _, delay) in enumerate(cells)])
    return pattern


# Tier-2 assumptions that can fire during simulate_pinnacle_suite / simulate_boss_encounter,
# mapped to the lowercase active_buffs entries that guard them in sim.py and scoring.py.
_BOSS_SIM_BUFF_ASSUMPTIONS: dict[str, tuple[str, ...]] = {
    "ghost_dance_shroud_recovery": ("ghost dance",),
    "wind_dancer_stage_loss": ("wind dancer",),
    "convalescence_recharge_end": ("convalescence",),
    "blink_roll_availability": ("blink",),
    "mirage_archer_uptime_credit": ("mirage archer", "projected mirage"),
    "mirage_deadeye_uptime_credit": ("mirage deadeye",),
    "fire_spell_on_hit_trigger_credit": ("fire spell on hit",),
    "shard_scavenger_reload_lift": ("shard scavenger",),
}
# Tier-2 assumptions that are provably unreachable inside simulate_build_suite's boss and HC stress
# phase: either map-only (sim.py map suite / pack_pattern) or verifier/pricing-only.
_NON_BOSS_SIM_ASSUMPTIONS: frozenset[str] = frozenset({
    "waystone_adjacent_pack_exposure",
    "sunder_cascade_contact",
    "shield_wall_blast_shape",
    "infusion_remnant_supply_rates",
    "blazing_vortex_copies",
    "charged_mark_shocked_ground",
    "item_granted_main_skill",
    "critical_weakness_from_mark",
    "armour_between_consumptions",
    "withering_presence_boss_contact",
    "ignited_ground_gas_explosion",
    "frozen_locus_breaking_hit",
    "kurgals_leash_command_uptime",
    "ice_shot_spray_at_every_hit",
    "uruks_smelting_stacks",
    "burgeon_channel_seconds",
    "gas_cloud_detonation",
    "conditional_triggered_parts",
    "herald_ailment_triggers",
    "pin_and_pacify",
    "snap_ailment_supply",
    "rain_bolt_spread",
    "covenant_zone_and_tribute",
    "own_second_part",
    "living_bomb_fire_pickup",
    "siphon_fire_pickup",
    "hollow_focus_bell_strike",
    "ruzhan_brand_limit",
})


def _boss_assumptions_may_apply(encounter) -> bool:
    """Return True unless every boss-capable Tier-2 assumption is provably inapplicable."""
    known = _NON_BOSS_SIM_ASSUMPTIONS | frozenset(_BOSS_SIM_BUFF_ASSUMPTIONS)
    if any(key not in known for key in ASSUMPTIONS):
        return True
    boss_eval = getattr(encounter, "boss_for_sim", None)
    boss_stats = getattr(boss_eval, "stats", None)
    if boss_stats is None:
        return True
    buffs_low = {str(b).lower() for b in (getattr(boss_stats, "active_buffs", None) or ())}
    for key, trigger_buffs in _BOSS_SIM_BUFF_ASSUMPTIONS.items():
        if key in ASSUMPTIONS and any(b in buffs_low for b in trigger_buffs):
            return True
    return False


def _can_reuse_official_boss(encounter, official_sim, boss_runs: int) -> bool:
    if official_sim is None:
        return False
    pinnacle = getattr(official_sim, "pinnacle_boss", None)
    hc_stress = getattr(official_sim, "hc_stress", None)
    if pinnacle is None or hc_stress is None:
        return False
    if _boss_assumptions_may_apply(encounter):
        return False
    from .sim import PINNACLE_SUITE_KEYS, QUALIFYING_MINIMUM
    tkey = str(getattr(encounter, "budget_name", "endgame") or "endgame").lower()
    expected_runs = max(len(PINNACLE_SUITE_KEYS), boss_runs) if tkey in QUALIFYING_MINIMUM else max(1, boss_runs)
    if int(getattr(pinnacle, "runs", -1)) != expected_runs:
        return False
    import inspect
    sim_fn = getattr(encounter, "simulate", None)
    return callable(sim_fn) and "reuse_boss" in inspect.signature(sim_fn).parameters


def paired_score(encounter, calculation, *, seed, boss_runs, map_runs, official_sim=None):
    from .scoring import joint_fitness
    reuse = official_sim if _can_reuse_official_boss(encounter, official_sim, boss_runs) else None
    with experiment() as applied:
        if reuse is not None:
            report = encounter.simulate(seed=seed, boss_runs=boss_runs, map_runs=map_runs, reuse_boss=reuse)
        else:
            report = encounter.simulate(seed=seed, boss_runs=boss_runs, map_runs=map_runs)
    if not applied:
        return None, []
    return joint_fitness(calculation, report.combined_sim_score, valid=True), sorted(applied)
