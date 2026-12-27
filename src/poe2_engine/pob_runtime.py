"""Embedded Headless Path of Building 2 runtime via LuaJIT (PoB2's bundled lua51.dll on Windows, system libluajit elsewhere)."""

from __future__ import annotations

import ctypes
import ctypes.util
import json
import os
import sys
try:
    from concurrent.futures import ProcessPoolExecutor, as_completed
except Exception:  # pragma: no cover - Pyodide / Emscripten has no _multiprocessing
    ProcessPoolExecutor = None  # type: ignore[assignment,misc]
    as_completed = None  # type: ignore[assignment]
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

T = TypeVar("T")
R = TypeVar("R")

from poe2_engine.config import CACHE_DIR, LUA_BRIDGE_PATH, POB_RUNTIME, POB_SRC


def apply_process_priority(priority: str | None = None) -> bool:
    """Apply OS process scheduling priority ('low' / 'idle' or 'below_normal') to current worker."""
    lvl = (priority or os.environ.get("POE2_WORKER_PRIORITY") or "").strip().lower()
    if not lvl or lvl in ("normal", "default", "0", "false"):
        return False
    try:
        if sys.platform == "win32":
            # Windows Task Manager labels IDLE_PRIORITY_CLASS (0x40) as "Low".
            # Explicit 64-bit HANDLE restype/argtypes avoids 32-bit truncation of pseudo-handle -1.
            cls = 0x00000040 if lvl in ("low", "idle", "1", "true") else 0x00004000
            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = ctypes.c_void_p
            k32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            k32.SetPriorityClass.restype = ctypes.c_int
            handle = k32.GetCurrentProcess()
            if cls == 0x40 and hasattr(k32, "SetProcessInformation"):
                # Under memory pressure Windows takes pages of low memory priority (2 of 5) first.
                k32.SetProcessInformation.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
                k32.SetProcessInformation(handle, 0, ctypes.byref(ctypes.c_uint32(2)), 4)
            return bool(k32.SetPriorityClass(handle, cls))
        if hasattr(os, "nice"):
            os.nice(15 if lvl in ("low", "idle", "1", "true") else 10)
            return True
    except Exception:
        pass
    return False


apply_process_priority()


class PoBRuntimeError(RuntimeError):
    """Raised when the headless PoB2 Lua runtime encounters an error."""


@dataclass
class BuildStats:
    effective_dps: float
    total_dps: float
    combined_dps: float
    full_dps: float
    total_dot_dps: float
    average_damage: float
    speed: float
    crit_chance: float
    crit_multiplier: float
    hit_chance: float
    mana_cost: float
    life: float
    energy_shield: float
    mana: float
    spirit: float
    spirit_unreserved: float
    total_ehp: float
    phys_max_hit: float
    fire_max_hit: float
    cold_max_hit: float
    lightning_max_hit: float
    chaos_max_hit: float
    min_ele_max_hit: float
    fire_res: float
    cold_res: float
    lightning_res: float
    chaos_res: float
    armour: float
    evasion: float
    block_chance: float
    life_regen: float
    mana_regen: float
    move_speed_mod: float
    str_val: float
    dex_val: float
    int_val: float
    req_str: float
    req_dex: float
    req_int: float
    evade_chance: float = 0.0
    deflect_chance: float = 0.0
    conditional_deflect: bool = False
    deflect_effect: float = 40.0
    # The four seconds after a hit: shares of Evasion and of the damage taken, and the chance to deflect (None: unchanged).
    evasion_after_hit: float = 1.0
    damage_taken_after_hit: float = 1.0
    deflect_after_hit: float | None = None
    speed_after_hit: float = 1.0
    ice_crystal_life: float = 0.0
    spell_block_chance: float = 0.0
    es_regen: float = 0.0
    life_leech_rate: float = 0.0
    life_leech_overflow: bool = False
    life_leech_full_factor: float = 1.
    # Fraction of a combined paid recovery budget actually banked above full.
    # None means the encounter is using unpriced native leech.
    paid_overflow_fraction: float | None = None
    # Seconds of another skill before every use, such as the hit of Engage that refills the charges. A pack attack with
    # such a setup also holds the mana and life of both in `mana_cost` and `life_cost`, see charge_cycle.pack_stats.
    use_setup_seconds: float = 0.0
    # combat_mechanics.CompoundingBurn when the damage ramps up instead of landing at an average rate.
    burn: Any = None
    mana_leech_rate: float = 0.0
    es_leech_rate: float = 0.0
    life_on_hit_rate: float = 0.0
    mana_on_hit_rate: float = 0.0
    life_on_kill: float = 0.0
    es_on_kill: float = 0.0
    mana_on_kill: float = 0.0
    es_recharge_rate: float = 0.0
    es_recharge_delay: float = 4.0
    area_of_effect_mod: float = 1.0
    secondary_area_radius_m: float = 0.0  # with gem quality, which the static geometry does not know
    projectile_count: float = 1.0
    projectile_speed_mod: float = 1.0
    chain_count: float = 0.0
    pierce_count: float = 0.0
    fork_count: float = 0.0
    chained_damage: float = 1.0  # share of the first hit that a hit after a chain still deals
    minion_chained_damage: float = 1.0  # share of a minion hit after Chain I/II/III
    forked_damage: float = 1.0
    active_buffs: list[str] = field(default_factory=list)
    blasphemy_curses: list[str] = field(default_factory=list)
    curse_by_hand: bool = False  # the damage holds a hand-cast curse only for the share of a boss fight in which it is on
    ghost_shroud_interval: float = 0.0  # gem-level & CDR adjusted Ghost Dance repeat interval (seconds; 0 if inactive)
    ghost_shroud_cap: int = 0  # max Ghost Shroud stacks (default 3, 4 with Alt-Quality 20%)
    element_rolls: dict[str, tuple[float, float]] = field(default_factory=dict)  # lowest and highest roll of one hit
    trinity_level: int | None = None
    trinity_gain: int = 0
    shock_chance: float = 0.0
    ignite_chance: float = 0.0
    ignite_chance_per_hit: float = 0.0
    freeze_chance: float = 0.0
    freeze_buildup_avg: float = 0.0
    electrocute_buildup_avg: float = 0.0
    pin_buildup_avg: float = 0.0
    heavy_stun_buildup_avg: float = 0.0
    damage_taken_on_block: float = 0.0
    armour_applies_to_ele_pct: float = 0.0
    eternal_youth: bool = False
    bleed_chance: float = 0.0
    poison_chance: float = 0.0
    can_gain_rage: bool = False
    can_armour_break: bool = False
    can_wither: bool = False
    additional_ring_slot: bool = False
    socket_runes_on_character: bool = False
    stagger_delay_pct: float = 0.0
    stagger_delay_seconds: float = 0.0
    stagger_is_dot: bool = False
    cannot_dodge_roll: bool = False
    no_life_flask_recovery: bool = False
    recovery_flasks: dict | None = None
    upkeep_mana: float = 0.0  # per second, for curses, Marks and Offerings
    es_share: float = 1.0  # share of the paid damage that its Energy Shield cost leaves, for fights that pay it live
    chaos_immune: bool = False
    mind_over_matter_pct: float = 0.0
    mana_unreserved: float = 0.0
    blood_magic: bool = False
    life_cost: float = 0.0
    mana_per_second_cost: float = 0.0
    mana_percent_cost: float = 0.0
    minion_mana_paid_per_second: float = 0.0
    life_per_second_cost: float = 0.0
    life_percent_cost: float = 0.0
    life_lost_pct_on_use: float = 0.0  # Event Horizon Life Loss on Chaos Skill use (NOT a Life cost; prevented by Eternal Life while ES > 0)
    life_percent_per_second_cost: float = 0.0
    es_cost: float = 0.0
    es_per_second_cost: float = 0.0
    life_recharge: float = 0.0
    es_recharge_applies_to_es: bool = True
    es_recharge_applies_to_life: bool = False
    self_ignite_on_crit: bool = False
    es_sacrifice_pct_on_cast: float = 0.0
    es_sacrifice_more: float = 0.0  # percent more damage of a spell whose sacrifice was fully made
    es_lost_pct_on_use: float = 0.0  # Event Horizon ES Loss on Chaos Skill use
    has_infernal_flame: bool = False
    eternal_life: bool = False
    life_unreserved: float = 0.0
    can_aggravate_bleed: bool = False
    augment_limit_warnings: tuple[str, ...] = ()
    strikes_deal_splash: bool = False
    resonance_keystone: bool = False
    allocated_asc_notables: list[str] = field(default_factory=list)
    active_totem_limit: float = 0.0
    bleed_dps: float = 0.0
    bleed_duration: float = 0.0
    cull_multiplier: float = 1.0
    blood_loss_hit_dps: float = 0.0
    blood_loss_kill_leech: float = 0.0
    blood_loss_consume_leech: float = 0.0
    blood_loss_leech_duration: float = 0.0
    reservation_dps_multiplier: float = 1.0
    moving_skill_speed: float = 0.0
    presence_radius: float = 0.0  # tenths of a metre
    presence_exposes: bool = False  # Offensive EnemyInPresence debuffs/modifiers (Turning of the Seasons, Xoph's Blood, Doryani's, etc.)
    shockwave_average_damage: float = 0.0  # Witnessed Sunder StatSet 2 Shockwave average hit damage
    area_radius: float = 0.0
    skill_duration: float = 0.0
    storm_seconds: float = 0.0  # one use of a falling storm lasts this long, shared by the storms allowed at once
    final_combo_part: int = 0
    pulse_seconds: float = 0.0
    ailment_dps: float = 0.0  # Ignite, Poison and Bleeding of steady use, where the strongest of many burns
    first_ailment_dps: float = 0.0  # the same after one use, critical or not
    first_poison_dps: float = 0.0  # single-use Poison DPS (used by _fresh_burn & Herald of Plague spread)
    ailment_seconds: float = 0.0
    detonation_time_mult: float = 1.0  # Long Fuse / Short Fuse / tree DetonationTime multiplier
    ignite_dps: float = 0.0
    ignite_per_damage: float = 0.0  # burn per second for each point of unmitigated Fire damage added to the Hit
    ignite_duration: float = 0.0
    poison_dps: float = 0.0
    impale_dps: float = 0.0
    physical_dps: float = 0.0
    fire_dps: float = 0.0
    cold_dps: float = 0.0
    lightning_dps: float = 0.0
    chaos_dps: float = 0.0
    wall_length: float = 0.0
    wall_limit: int = 0
    wall_delay: float = 0.0
    wall_radius: float = 0.0
    wall_reach: float = 0.0
    fissure_count: int = 0
    skill_flags: dict[str, bool] = field(default_factory=dict)
    # Damage of a plain release against the paid part that needs Perfect Timing. 0 until a witness has measured it.
    untimed_ratio: float = 1.0
    untimed_ignite_ratio: float | None = None
    # Uses per second of a skill that is charged and released once, 0 for any other. `speed` is then only its attack time.
    release_speed: float = 0.0
    mana_remnants: dict = field(default_factory=dict)
    bolt_count: float = 0.0
    effective_bolt_count: float = 0.0
    chance_to_not_consume_ammo: float = 0.0
    burst_more_speed: float = 0.0
    average_burst_hits: float = 0.0
    firing_rate: float = 0.0
    reload_time: float = 0.0
    effective_reload_time: float = 0.0
    clip_bonus: float = 0.0  # damage from bolts reloaded lately, at steady fire
    clip_parts: list[list[float]] = field(default_factory=list)  # seconds a reloaded bolt counts, percent more per bolt
    blink_cooldown: float = 0.0
    blink_cast_time: float = 0.0
    blink_travel_distance: float = 0.0
    vampiric_support_interval: float = 0.0
    maximum_rage: float = 30.0
    current_rage: float = 0.0
    minimum_rage: float = 0.0
    rage_regen: float = 0.0
    rage_loss_delay: float = 4.0
    rage_loss_rate: float = 5.0
    rage_hit_interval: float = 0.5
    rage_life_loss_on_use: float = 0.0
    life_loss_percent_per_five_rage: float = 0.0
    frenzy_capacity: int = 0
    removable_frenzy: int = 0
    frenzy_duration: float = 0.0
    rage_on_hit: float = 0.0
    gain_maximum_rage_on_hit_chance: float = 0.0
    rage_on_ignite: float = 0.0
    rage_on_kill: float = 0.0
    rage_cost: float = 0.0
    rage_skip_chance: float = 0.0
    can_apply_fire_exposure: bool = False
    can_apply_cold_exposure: bool = False
    can_apply_lightning_exposure: bool = False
    has_native_exposure: bool = False
    can_apply_critical_weakness: bool = False
    critical_weakness_sources: dict[str, Any] = field(default_factory=dict)
    can_corrode: bool = False
    have_companion: bool = False
    can_have_tailwind: bool = False
    can_blind: bool = False
    can_maim: bool = False
    can_impale: bool = False
    can_parry: bool = False
    can_intimidate: bool = False
    cannot_apply_curses: bool = False
    poison_stacks_max: float = 0.0
    poisons_per_use: int = 1  # 2 for a strike that hits with both weapons
    skill_trigger_rate: float = 0.0
    trigger_energy_per_second: float = 0.0
    trigger_max_energy: float = 0.0
    trigger_source: str = ""
    allocated_keystones: list[str] = field(default_factory=list)
    totem_reservation: dict = field(default_factory=dict)
    placement_share: float = 0.0  # of the player's time, spent on placing the totems of the main skill again
    # Life, mana and ES that a leech still restores after its hit: per second, and for how many seconds.
    running_leech: dict = field(default_factory=dict)
    disabled_item_slots: list[str] = field(default_factory=list)
    has_equipped_weapon: bool = True
    equipped_weapon1_type: str = ""
    equipped_weapon2_type: str = ""
    hollow_palm_active: bool = False
    cold_cannot_freeze: bool = False
    cannot_chill: bool = False
    lightning_can_freeze: bool = False
    fire_can_shock: bool = False
    cold_can_ignite: bool = False
    cannot_freeze: bool = False
    cannot_shock: bool = False
    cannot_ignite: bool = False
    cannot_stun: bool = False
    cannot_electrocute: bool = False
    deal_no_physical: bool = False
    deal_no_elemental: bool = False
    deal_no_chaos: bool = False
    deal_no_fire: bool = False
    deal_no_cold: bool = False
    deal_no_lightning: bool = False
    can_shotgun: bool = False
    projectiles_not_fired: bool = False
    spread_std_dev: float = 0.0
    consumes_freeze: bool = False
    discharge_hit: float = 0.0  # average blast of Elemental Discharge on the main skill after a consumed Ignite
    pack_share: float = 1.0  # of effective_dps that also counts against packs and rare monsters
    minion_speed: float = 0.0
    minion_hit_dps: float = 0.0
    minion_area_radius: float = 0.0  # of the Minion's priced skill, in PoB units of 0.1 m
    companion_share: float = 0.0  # of the damage, dealt by a paid army of Skeletons beside the main skill
    companion_area: float = 0.0  # radius in metres that their attacks reach on average
    minion_chains: float = 0.0
    minion_hit_chance: float = 0.0
    minion_rage_on_hit: float = 0.0
    minion_rage: float = 0.0
    minion_maximum_rage: float = 0.0
    minion_rage_loss_delay: float = 0.0
    minion_rage_loss: float = 0.0
    minion_rage_cost: float = 0.0
    minion_summon_duration: float = 0.0
    minion_armour_break: float = 0.0
    minion_break_duration: float = 0.0
    minion_enemy_armour: float = 0.0
    active_minion_limit: int = 0
    skill_cooldown: float = 0.0
    chaos_not_double_es_damage: bool = False

    def hits_per_use(self) -> float:
        """PoB can report speed in strikes while charging once per use. Each crossbow bolt is a use of its own."""
        return max(1.0, float(self.average_burst_hits or 0.0))

    def upkeep_share(self, uses_per_sec: float, every_use: bool = False) -> float:
        """Share of the uses that keep a storm falling on one spot. Every pack needs a storm of its own (`every_use`)."""
        if every_use or self.storm_seconds <= 0 or uses_per_sec <= 0:
            return 1.0
        return min(1.0, 1.0 / (uses_per_sec * self.storm_seconds))

    def effective_mana_drain_per_sec(self, eff_cast_rate: float | None = None, every_use: bool = False) -> float:
        """Active mana drain/sec across per-use (`mana_cost`), burst skills (`average_burst_hits`), channelling (`mana_per_second_cost`), and parent-paid minion spells (`minion_mana_paid_per_second`)."""
        # Synthetic encounter costs can be normalized to the simulator's 0.2/s
        # minimum. Native costs already include the actual cooldown-limited rate.
        rate = max(0.2, self.speed if eff_cast_rate is None else float(eff_cast_rate))
        minion_mps = max(0.0, float(getattr(self, "minion_mana_paid_per_second", 0.0) or 0.0))
        buffs_low = {str(b).lower() for b in (self.active_buffs or ())}
        # Covenant of Beidat: 25% max Mana cast cost (30s CD) + 300%/min (5%/s) max Mana drain while active (`GE[691]`, `BD[1470]`).
        cov_beidat_mps = (0.05 * max(0.0, self.mana) + 0.25 * max(0.0, self.mana) / 30.0) if "covenant of beidat" in buffs_low else 0.0
        if self.skill_flags.get("channel") and self.mana_per_second_cost > 0:
            return self.mana_per_second_cost + minion_mps + cov_beidat_mps  # the cost per use is paid once, when the channel starts
        if self.mana_per_second_cost > 0 and 0 < self.speed < 0.2:
            rate = min(rate, self.speed)
        hits_per_use = self.hits_per_use()
        pct_use = max(0.0, float(getattr(self, "mana_percent_cost", 0.0) or 0.0)) * max(0.0, self.mana) / 100.0
        per_use = ((max(0.0, self.mana_cost) + pct_use) / hits_per_use) * rate
        mps = max(0.0, self.mana_per_second_cost)
        if (self.mana_cost > 0.0 or pct_use > 0.0) and hits_per_use > 1.0:
            mps = mps / hits_per_use
        ch_duty = 0.68 if (not self.skill_flags.get("channel") and self.mana_cost <= 0.0 and pct_use <= 0.0 and mps > 0.0) else 1.0
        return max(per_use, mps * ch_duty) * self.upkeep_share(rate, every_use) + minion_mps + cov_beidat_mps

    def effective_life_cost_per_sec(self, eff_cast_rate: float | None = None, every_use: bool = False) -> float:
        """Active true Life-cost drain/sec (excluding Life Loss such as Event Horizon)."""
        # Synthetic encounter costs can be normalized to the simulator's 0.2/s
        # minimum. Native costs already include the actual cooldown-limited rate.
        rate = max(0.2, self.speed if eff_cast_rate is None else float(eff_cast_rate))
        if (self.life_per_second_cost > 0 or self.life_percent_per_second_cost > 0) and 0 < self.speed < 0.2:
            rate = min(rate, self.speed)
        hits_per_use = self.hits_per_use()
        pct_use = max(0.0, self.life_percent_cost) * max(0.0, self.life) / 100.0
        pct_ps = max(0.0, self.life_percent_per_second_cost) * max(0.0, self.life) / 100.0
        per_use = ((max(0.0, self.life_cost) + pct_use) / hits_per_use) * rate
        lps = max(0.0, self.life_per_second_cost) + pct_ps
        if (self.life_cost > 0.0 or pct_use > 0.0) and hits_per_use > 1.0:
            lps = lps / hits_per_use
        ch_duty = 0.68 if (not self.skill_flags.get("channel") and self.life_cost <= 0.0 and pct_use <= 0.0 and lps > 0.0) else 1.0
        bm_drain = self.effective_mana_drain_per_sec(rate, every_use) if self.blood_magic else 0.0
        return max(per_use, lps * ch_duty) * self.upkeep_share(rate, every_use) + bm_drain

    def life_loss_per_sec(self, eff_cast_rate: float | None = None, every_use: bool = False) -> float:
        """Active Life Loss per second on skill use (e.g. Event Horizon 3% max Life loss; not a Life cost)."""
        if self.life_lost_pct_on_use <= 0.0:
            return 0.0
        rate = max(0.2, self.speed if eff_cast_rate is None else float(eff_cast_rate))
        hits_per_use = self.hits_per_use()
        loss_use = max(0.0, self.life_lost_pct_on_use) * max(0.0, self.life) / 100.0
        return (loss_use / hits_per_use) * rate * self.upkeep_share(rate, every_use)

    def effective_life_drain_per_sec(self, eff_cast_rate: float | None = None, every_use: bool = False) -> float:
        """Active life drain/sec across true Life costs, Blood Magic, Life Loss on skill use, and Covenant of Ghorr (5%/s max Life)."""
        buffs_low = {str(b).lower() for b in (self.active_buffs or ())}
        cov_ghorr_lps = (0.05 * max(0.0, self.life)) if "covenant of ghorr" in buffs_low else 0.0
        return (
            self.effective_life_cost_per_sec(eff_cast_rate, every_use)
            + self.life_loss_per_sec(eff_cast_rate, every_use)
            + cov_ghorr_lps
        )

    def effective_es_drain_per_sec(self, eff_cast_rate: float | None = None, every_use: bool = False) -> float:
        """Active Energy Shield drain/sec from ESCost, ESPerSecondCost (e.g. Derange), and Covenant of K'Tash (5%/s max ES)."""
        rate = max(0.2, self.speed if eff_cast_rate is None else float(eff_cast_rate))
        buffs_low = {str(b).lower() for b in (self.active_buffs or ())}
        cov_drain = (0.05 * max(0.0, self.energy_shield)) if "covenant of k'tash" in buffs_low else 0.0
        if self.skill_flags.get("channel") and self.es_per_second_cost > 0:
            return self.es_per_second_cost + cov_drain
        if self.es_per_second_cost > 0 and 0 < self.speed < 0.2:
            rate = min(rate, self.speed)
        hits_per_use = self.hits_per_use()
        per_use = (max(0.0, self.es_cost) / hits_per_use) * rate
        eps = max(0.0, self.es_per_second_cost)
        if self.es_cost > 0.0 and hits_per_use > 1.0:
            eps = eps / hits_per_use
        ch_duty = 0.68 if (not self.skill_flags.get("channel") and self.es_cost <= 0.0 and eps > 0.0) else 1.0
        return max(per_use, eps * ch_duty) * self.upkeep_share(rate, every_use) + cov_drain

    def es_loss_per_sec(self, cast_rate: float) -> float:
        """Non-Eldritch-Empowerment ES loss on use (e.g. Event Horizon 3% max ES loss; not a spell sacrifice)."""
        if self.es_lost_pct_on_use <= 0.0:
            return 0.0
        return self.es_lost_pct_on_use / 100.0 * max(0.0, self.energy_shield) * cast_rate

    def es_sacrifice_per_sec(self, cast_rate: float) -> float:
        """Energy Shield that the player's own spells sacrifice (Eldritch Empowerment, PassiveSkills 6896)."""
        spell = (
            bool(self.skill_flags.get("spell"))
            and not bool(self.skill_flags.get("totem"))
            and not bool(self.skill_flags.get("triggered"))
        )
        if not spell or self.es_sacrifice_pct_on_cast <= 0.0:
            return 0.0
        return self.es_sacrifice_pct_on_cast / 100.0 * max(0.0, self.energy_shield) * cast_rate

    def damage_shares(self) -> dict[str, float]:
        """Normalized empirical damage-share vector across Physical/Fire/Cold/Lightning/Chaos."""
        vals = {
            "Physical": max(0.0, self.physical_dps),
            "Fire": max(0.0, self.fire_dps),
            "Cold": max(0.0, self.cold_dps),
            "Lightning": max(0.0, self.lightning_dps),
            "Chaos": max(0.0, self.chaos_dps),
        }
        tot = sum(vals.values())
        if tot <= 0.0:
            return {k: 0.0 for k in vals}
        return {k: v / tot for k, v in vals.items()}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "BuildStats":
        buffs = d.get("activeBuffs") or []
        return cls(
            effective_dps=float(d.get("effectiveDPS", 0.0)),
            total_dps=float(d.get("totalDPS", 0.0)),
            combined_dps=float(d.get("combinedDPS", 0.0)),
            full_dps=float(d.get("fullDPS", 0.0)),
            total_dot_dps=float(d.get("totalDotDPS", 0.0)),
            average_damage=float(d.get("averageDamage", 0.0)),
            untimed_ratio=(
                float(d["untimedRatio"])
                if d.get("untimedRatio") is not None
                else (-1.0 if d.get("timedPart") else 1.0)
            ),
            untimed_ignite_ratio=(
                float(d["untimedIgniteRatio"])
                if d.get("untimedIgniteRatio") is not None
                else (0.0 if d.get("timedPart") else None)
            ),
            release_speed=float(d.get("releaseSpeed") or 0.0),
            speed=float(d.get("speed", 0.0)),
            minion_hit_chance=float(d.get("minionHitChance", 0.0)),
            minion_rage_on_hit=float(d.get("minionRageOnHit", 0.0)),
            minion_rage=float(d.get("minionRage", 0.0)),
            minion_maximum_rage=float(d.get("minionMaximumRage", 0.0)),
            minion_rage_loss_delay=float(d.get("minionInherentRageLossDelay", 0.0)),
            minion_rage_loss=float(d.get("minionInherentRageLoss", 0.0)),
            minion_rage_cost=float(d.get("minionRageCost", 0.0)),
            minion_summon_duration=float(d.get("minionSummonDuration", 0.0)),
            minion_armour_break=float(d.get("minionArmourBreak", 0.0)),
            minion_break_duration=float(d.get("minionBreakDuration", 0.0)),
            minion_enemy_armour=float(d.get("minionEnemyArmour", 0.0)),
            minion_speed=float(d.get("minionSpeed", 0.0)),
            minion_hit_dps=float(d.get("minionHitDPS", 0.0)),
            minion_area_radius=float(d.get("minionAreaRadius", 0.0)),
            minion_chains=float(d.get("minionChains", 0.0)),
            active_minion_limit=int(d.get("activeMinionLimit", 0)),
            skill_cooldown=float(d.get("skillCooldown", 0.0)),
            crit_chance=float(d.get("critChance", 0.0)),
            crit_multiplier=float(d.get("critMultiplier", 0.0)),
            hit_chance=float(d.get("hitChance", 0.0)),
            mana_cost=float(d.get("manaCost", 0.0)),
            life=float(d.get("life", 0.0)),
            life_unreserved=float(d.get("lifeUnreserved", 0.0) or 0.0),
            energy_shield=float(d.get("energyShield", 0.0)),
            mana=float(d.get("mana", 0.0)),
            spirit=float(d.get("spirit", 0.0)),
            spirit_unreserved=float(d.get("spiritUnreserved", 0.0)),
            total_ehp=float(d.get("totalEHP", 0.0)),
            phys_max_hit=float(d.get("physMaxHit", 0.0)),
            fire_max_hit=float(d.get("fireMaxHit", 0.0)),
            cold_max_hit=float(d.get("coldMaxHit", 0.0)),
            lightning_max_hit=float(d.get("lightningMaxHit", 0.0)),
            chaos_max_hit=float(d.get("chaosMaxHit", 0.0)),
            min_ele_max_hit=float(d.get("minEleMaxHit", 0.0)),
            fire_res=float(d.get("fireRes", 0.0)),
            cold_res=float(d.get("coldRes", 0.0)),
            lightning_res=float(d.get("lightningRes", 0.0)),
            chaos_res=float(d.get("chaosRes", 0.0)),
            armour=float(d.get("armour", 0.0)),
            evasion=float(d.get("evasion", 0.0)),
            block_chance=float(d.get("blockChance", 0.0)),
            life_regen=float(d.get("lifeRegen", 0.0)),
            mana_regen=float(d.get("manaRegen", 0.0)),
            move_speed_mod=float(d.get("moveSpeedMod", 1.0)),
            str_val=float(d.get("str", 0.0)),
            dex_val=float(d.get("dex", 0.0)),
            int_val=float(d.get("int", 0.0)),
            req_str=float(d.get("reqStr", 0.0)),
            req_dex=float(d.get("reqDex", 0.0)),
            req_int=float(d.get("reqInt", 0.0)),
            evade_chance=float(d.get("evadeChance", 0.0)),
            deflect_chance=float(d.get("deflectChance", 0.0)),
            conditional_deflect=bool(d.get("conditionalDeflect", False)),
            deflect_effect=float(d.get("deflectEffect", 40.0) or 40.0),
            evasion_after_hit=float(d.get("evasionAfterHit", 1.0)),
            damage_taken_after_hit=float(d.get("damageTakenAfterHit", 1.0)),
            deflect_after_hit=None if d.get("deflectAfterHit") is None else float(d["deflectAfterHit"]),
            speed_after_hit=float(d.get("speedAfterHit", 1.0) or 1.0),
            ice_crystal_life=max(0.0, float(d.get("iceCrystalLife", 0.0) or 0.0)),
            spell_block_chance=float(d.get("spellBlockChance", 0.0)),
            es_regen=float(d.get("esRegen", 0.0)),
            life_leech_rate=float(d.get("lifeLeechRate", 0.0)),
            life_leech_overflow=bool(d.get("lifeLeechOverflow", False)),
            life_leech_full_factor=float(d.get("lifeLeechFullFactor", 1.)),
            mana_leech_rate=float(d.get("manaLeechRate", 0.0)),
            es_leech_rate=float(d.get("esLeechRate", 0.0)),
            life_on_hit_rate=float(d.get("lifeOnHitRate", 0.0)),
            mana_on_hit_rate=float(d.get("manaOnHitRate", 0.0)),
            mana_remnants=d.get("manaRemnants") or {},
            life_on_kill=float(d.get("lifeOnKill", 0.0)),
            es_on_kill=float(d.get("esOnKill", 0.0)),
            mana_on_kill=float(d.get("manaOnKill", 0.0)),
            es_recharge_rate=float(d.get("esRechargeRate", 0.0)),
            es_recharge_delay=float(d.get("esRechargeDelay", 4.0) or 4.0),
            area_of_effect_mod=float(d.get("areaOfEffectMod", 1.0) or 1.0),
            secondary_area_radius_m=float(d.get("secondaryAreaRadiusM", 0.0) or 0.0),
            projectile_count=max(1.0, float(d.get("projectileCount", 1.0) or 1.0)),
            projectile_speed_mod=max(0.1, float(d.get("projectileSpeedMod", 1.0) or 1.0)),
            chain_count=max(0.0, float(d.get("chainCount", 0.0) or 0.0)),
            pierce_count=max(0.0, float(d.get("pierceCount", 0.0) or 0.0)),
            fork_count=max(0.0, float(d.get("forkCount", 0.0) or 0.0)),
            chained_damage=float(d.get("chainedDamage", 1.0)),
            minion_chained_damage=float(d.get("minionChainedDamage", 1.0)),
            forked_damage=float(d.get("forkedDamage", 1.0)),
            active_buffs=[str(b) for b in buffs],
            blasphemy_curses=[str(b) for b in d.get("blasphemyCurses") or ()],
            curse_by_hand=bool(d.get("curseByHand", False)),
            ghost_shroud_interval=max(0.0, float(d.get("ghostShroudInterval", 0.0) or 0.0)),
            ghost_shroud_cap=max(0, int(d.get("ghostShroudCap", 0) or 0)),
            element_rolls={str(k): (float(v[0]), float(v[1])) for k, v in (d.get("elementRolls") or {}).items()},
            trinity_level=int(d["trinityLevel"]) if d.get("trinityLevel") is not None else None,
            trinity_gain=max(0, int(d.get("trinityGain") or 0)),
            shock_chance=float(d.get("shockChance", 0.0)),
            ignite_chance=float(d.get("igniteChance", d.get("igniteChancePerHit", 0.0))),
            ignite_chance_per_hit=float(d.get("igniteChancePerHit", d.get("igniteChance", 0.0))),
            freeze_chance=float(d.get("freezeBuildupAvg", d.get("freezeChance", 0.0))),
            freeze_buildup_avg=float(d.get("freezeBuildupAvg", d.get("freezeChance", 0.0))),
            electrocute_buildup_avg=float(d.get("electrocuteBuildupAvg", 0.0)),
            pin_buildup_avg=float(d.get("pinBuildupAvg", 0.0)),
            heavy_stun_buildup_avg=float(d.get("heavyStunBuildupAvg", 0.0)),
            damage_taken_on_block=max(0.0, min(100.0, float(d.get("damageTakenOnBlock", 0.0) or 0.0))),
            armour_applies_to_ele_pct=max(0.0, float(d.get("armourAppliesToElePct", 0.0) or 0.0)),
            eternal_youth=bool(d.get("eternalYouth", d.get("esRechargeAppliesToLife", False))),
            bleed_chance=float(d.get("bleedChance", 0.0)),
            poison_chance=float(d.get("poisonChance", 0.0)),
            can_gain_rage=bool(d.get("canGainRage", False)),
            can_armour_break=bool(d.get("canArmourBreak", False)),
            augment_limit_warnings=tuple(str(x) for x in (d.get("augmentLimitWarnings") or ()) if x),
            can_wither=bool(d.get("canWither", False)),
            additional_ring_slot=bool(d.get("additionalRingSlot", False)),
            socket_runes_on_character=bool(d.get("socketRunesOnCharacter", False)),
            stagger_delay_pct=max(0.0, min(80.0, float(d.get("staggerDelayPct", 0.0) or 0.0))),
            stagger_delay_seconds=max(0.0, float(d.get("staggerDelaySeconds", 0.0) or 0.0)),
            stagger_is_dot=bool(d.get("staggerIsDot", False)),
            cannot_dodge_roll=bool(d.get("cannotDodgeRoll", False)),
            no_life_flask_recovery=bool(d.get("noLifeFlaskRecovery", False)),
            recovery_flasks=d.get("recoveryFlasks"),
            chaos_immune=bool(d.get("chaosImmune", False)),
            chaos_not_double_es_damage=bool(d.get("chaosNotDoubleESDamage", False)),
            mind_over_matter_pct=max(0.0, min(100.0, float(d.get("mindOverMatterPct", 0.0) or 0.0))),
            mana_unreserved=max(0.0, float(d.get("manaUnreserved", 0.0) or 0.0)),
            blood_magic=bool(d.get("bloodMagic", False)),
            life_cost=max(0.0, float(d.get("lifeCost", 0.0) or 0.0)),
            mana_per_second_cost=max(0.0, float(d.get("manaPerSecondCost", 0.0) or 0.0)),
            mana_percent_cost=max(0.0, float(d.get("manaPercentCost", 0.0) or 0.0)),
            minion_mana_paid_per_second=max(0.0, float(d.get("minionManaPaidPerSecond", 0.0) or 0.0)),
            life_per_second_cost=max(0.0, float(d.get("lifePerSecondCost", 0.0) or 0.0)),
            life_percent_cost=max(0.0, float(d.get("lifePercentCost", 0.0) or 0.0)),
            life_lost_pct_on_use=max(0.0, float(d.get("lifeLostPctOnUse", 0.0) or 0.0)),
            life_percent_per_second_cost=max(0.0, float(d.get("lifePercentPerSecondCost", 0.0) or 0.0)),
            es_cost=max(0.0, float(d.get("esCost", 0.0) or 0.0)),
            es_per_second_cost=max(0.0, float(d.get("esPerSecondCost", 0.0) or 0.0)),
            life_recharge=max(0.0, float(d.get("lifeRecharge", 0.0) or 0.0)),
            es_recharge_applies_to_es=bool(d.get("esRechargeAppliesToEs", True)),
            es_recharge_applies_to_life=bool(d.get("esRechargeAppliesToLife", False)),
            self_ignite_on_crit=bool(d.get("selfIgniteOnCrit", False)),
            es_sacrifice_pct_on_cast=max(0.0, min(50.0, float(d.get("esSacrificePctOnCast", 0.0) or 0.0))),
            es_sacrifice_more=max(0.0, float(d.get("esSacrificeMore", 0.0) or 0.0)),
            es_lost_pct_on_use=max(0.0, float(d.get("esLostPctOnUse", 0.0) or 0.0)),
            has_infernal_flame=bool(d.get("hasInfernalFlame", False)),
            eternal_life=bool(d.get("eternalLife", False)),
            can_aggravate_bleed=bool(d.get("canAggravateBleed", False)),
            strikes_deal_splash=bool(d.get("strikesDealSplash", False)),
            resonance_keystone=bool(d.get("resonanceKeystone", False)),
            allocated_asc_notables=[str(x) for x in (d.get("allocatedAscNotables") or [])],
            active_totem_limit=max(0.0, float(d.get("activeTotemLimit", 0.0) or 0.0)),
            bleed_dps=max(0.0, float(d.get("bleedDPS", 0.0) or 0.0)),
            bleed_duration=max(0.0, float(d.get("bleedDuration") or 0)),
            cull_multiplier=float(d.get("cullMultiplier") or 1),
            blood_loss_hit_dps=float(d.get("bloodLossHitDPS") or 0),
            blood_loss_kill_leech=float(d.get("bloodLossKillLeech") or 0),
            blood_loss_consume_leech=float(d.get("bloodLossConsumeLeech") or 0),
            blood_loss_leech_duration=float(d.get("bloodLossLeechDuration") or 0),
            reservation_dps_multiplier=float(d.get("reservationDpsMultiplier") or 1),
            moving_skill_speed=max(0.0, float(d.get("movingSkillSpeed") or 0)),
            presence_radius=max(0.0, float(d.get("presenceRadius") or 0)),
            presence_exposes=bool(d.get("presenceExposes", False)),
            shockwave_average_damage=max(0.0, float(d.get("shockwaveAverageDamage") or 0.0)),
            area_radius=max(0.0, float(d.get("areaRadius") or 0)),
            skill_duration=max(0.0, float(d.get("skillDuration") or 0)),
            storm_seconds=max(0.0, float(d.get("stormSeconds") or 0)),
            final_combo_part=int(d.get("finalComboPart") or 0),
            pulse_seconds=max(0.0, float(d.get("pulseSeconds") or 0)),
            ailment_dps=max(0.0, float(d.get("ailmentDPS") or 0)),
            first_ailment_dps=max(0.0, float(d.get("firstAilmentDPS") or 0)),
            first_poison_dps=max(0.0, float(d.get("firstPoisonDPS") or 0)),
            ailment_seconds=max(0.0, float(d.get("ailmentSeconds") or 0)),
            detonation_time_mult=max(0.05, float(d.get("detonationTimeMult") or 1.0)),
            ignite_dps=max(0.0, float(d.get("igniteDPS", 0.0) or 0.0)),
            ignite_per_damage=max(0.0, float(d.get("ignitePerDamage") or 0)),
            ignite_duration=max(0.0, float(d.get("igniteDuration") or 0)),
            poison_dps=max(0.0, float(d.get("poisonDPS", 0.0) or 0.0)),
            impale_dps=max(0.0, float(d.get("impaleDPS", 0.0) or 0.0)),
            physical_dps=max(0.0, float(d.get("physicalDPS", 0.0) or 0.0)),
            fire_dps=max(0.0, float(d.get("fireDPS", 0.0) or 0.0)),
            cold_dps=max(0.0, float(d.get("coldDPS", 0.0) or 0.0)),
            lightning_dps=max(0.0, float(d.get("lightningDPS", 0.0) or 0.0)),
            chaos_dps=max(0.0, float(d.get("chaosDPS", 0.0) or 0.0)),
            wall_length=float(d.get("wallLength") or 0),
            wall_limit=int(d.get("wallLimit") or 0),
            wall_delay=float(d.get("wallDelay") or 0),
            wall_radius=float(d.get("wallRadius") or 0),
            wall_reach=float(d.get("wallReach") or 0),
            fissure_count=int(d.get("fissureCount") or 0),
            skill_flags={str(k): bool(v) for k, v in (d.get("skillFlags") or {}).items()},
            bolt_count=max(0.0, float(d.get("boltCount", 0.0) or 0.0)),
            effective_bolt_count=max(0.0, float(d.get("effectiveBoltCount", 0.0) or 0.0)),
            chance_to_not_consume_ammo=max(0.0, float(d.get("chanceToNotConsumeAmmo", 0.0) or 0.0)),
            burst_more_speed=float(d.get("burstMoreSpeed") or 0),
            average_burst_hits=max(0.0, float(d.get("averageBurstHits", 0.0) or 0.0)),
            firing_rate=max(0.0, float(d.get("firingRate", 0.0) or 0.0)),
            reload_time=max(0.0, float(d.get("reloadTime", 0.0) or 0.0)),
            effective_reload_time=max(0.0, float(d.get("effectiveReloadTime", 0.0) or 0.0)),
            clip_bonus=max(0.0, float((d.get("clipBonus") or [0.0])[0] or 0.0)),
            clip_parts=[[float(s), float(p)] for s, p in (d.get("clipBonus") or [0, []])[1] or ()],
            blink_cooldown=max(0.0, float(d.get("blinkCooldown", 0.0) or 0.0)),
            blink_cast_time=max(0.0, float(d.get("blinkCastTime", 0.0) or 0.0)),
            blink_travel_distance=max(0.0, float(d.get("blinkTravelDistance", 0.0) or 0.0)),
            vampiric_support_interval=max(0.0, float(d.get("vampiricSupportInterval") or 0)),
            maximum_rage=max(0.0, float(d.get("maximumRage", 30.0) or 0)),
            current_rage=max(0.0, float(d.get("currentRage", 0) or 0)),
            minimum_rage=max(0.0, float(d.get("minimumRage", 0) or 0)),
            rage_regen=max(0.0, float(d.get("rageRegen", 0) or 0)),
            rage_loss_delay=max(0.0, float(d.get("rageLossDelay", 4) or 0)),
            rage_loss_rate=max(0.0, float(d.get("rageLossRate", 5) or 0)),
            rage_hit_interval=max(0.0, float(d.get("rageHitInterval", 0.5) or 0)),
            rage_life_loss_on_use=float(d.get("rageLifeLossOnUse") or 0),
            life_loss_percent_per_five_rage=float(d.get("lifeLossPercentPerFiveRage") or 0),
            frenzy_capacity=int(d.get("frenzyCapacity") or 0),
            removable_frenzy=int(d.get("removableFrenzy") or 0),
            frenzy_duration=float(d.get("frenzyDuration") or 0),
            rage_on_hit=max(0.0, float(d.get("rageOnHit", 0) or 0)),
            gain_maximum_rage_on_hit_chance=float(d.get("gainMaximumRageOnHitChance") or 0),
            rage_on_ignite=max(0.0, float(d.get("rageOnIgnite", 0) or 0)),
            rage_on_kill=max(0.0, float(d.get("rageOnKill", 0) or 0)),
            rage_cost=max(0.0, float(d.get("rageCost", 0) or 0)),
            rage_skip_chance=max(0.0, float(d.get("rageSkipChance", 0) or 0)),
            can_apply_fire_exposure=bool(d.get("canApplyFireExposure", False)),
            can_apply_cold_exposure=bool(d.get("canApplyColdExposure", False)),
            can_apply_lightning_exposure=bool(d.get("canApplyLightningExposure", False)),
            has_native_exposure=bool(d.get("hasNativeExposure", False)),
            can_apply_critical_weakness=bool(d.get("canApplyCriticalWeakness", False)),
            critical_weakness_sources=dict(d.get("criticalWeaknessSources") or {}),
            can_corrode=bool(d.get("canCorrode", False)),
            have_companion=bool(d.get("haveCompanion", False)),
            can_have_tailwind=bool(d.get("canHaveTailwind", False)),
            can_blind=bool(d.get("canBlind", False)),
            can_maim=bool(d.get("canMaim", False)),
            can_impale=bool(d.get("canImpale", False)),
            can_parry=bool(d.get("canParry", False)),
            can_intimidate=bool(d.get("canIntimidate", False)),
            cannot_apply_curses=bool(d.get("cannotApplyCurses", False)),
            poison_stacks_max=max(0.0, float(d.get("poisonStacksMax", 0.0) or 0.0)),
            poisons_per_use=max(1, int(d.get("poisonsPerUse") or 1)),
            trigger_energy_per_second=max(0.0, float(d.get("triggerEnergyPerSecond") or 0)),
            trigger_max_energy=max(0.0, float(d.get("triggerMaxEnergy") or 0)),
            trigger_source=str(d.get("triggerSource") or ""),
            skill_trigger_rate=max(0.0, float(d.get("skillTriggerRate", 0.0) or 0.0)),
            totem_reservation=dict(d.get("totemReservation") or {}),
            running_leech={k: tuple(map(float, v)) for k, v in dict(d.get("runningLeech") or {}).items()},
            allocated_keystones=[str(x) for x in (d.get("allocatedKeystones") or [])],
            disabled_item_slots=[str(x) for x in (d.get("disabledItemSlots") or [])],
            has_equipped_weapon=bool(d.get("hasEquippedWeapon", True)),
            equipped_weapon1_type=str(d.get("equippedWeapon1Type", "") or ""),
            equipped_weapon2_type=str(d.get("equippedWeapon2Type", "") or ""),
            hollow_palm_active=bool(d.get("hollowPalmActive", False)),
            cold_cannot_freeze=bool(d.get("coldCannotFreeze", False)),
            cannot_chill=bool(d.get("cannotChill", False)),
            lightning_can_freeze=bool(d.get("lightningCanFreeze", False)),
            fire_can_shock=bool(d.get("fireCanShock", False)),
            cold_can_ignite=bool(d.get("coldCanIgnite", False)),
            cannot_freeze=bool(d.get("cannotFreeze", False)),
            cannot_shock=bool(d.get("cannotShock", False)),
            cannot_ignite=bool(d.get("cannotIgnite", False)),
            cannot_stun=bool(d.get("cannotStun", False)),
            cannot_electrocute=bool(d.get("cannotElectrocute", False)),
            deal_no_physical=bool(d.get("dealNoPhysical", False)),
            deal_no_elemental=bool(d.get("dealNoElemental", False)),
            deal_no_chaos=bool(d.get("dealNoChaos", False)),
            deal_no_fire=bool(d.get("dealNoFire", False)),
            deal_no_cold=bool(d.get("dealNoCold", False)),
            deal_no_lightning=bool(d.get("dealNoLightning", False)),
            can_shotgun=bool(d.get("canShotgun", False)),
            projectiles_not_fired=bool(d.get("projectilesNotFired", False)),
            spread_std_dev=max(0.0, float(d.get("spreadStdDev", 0.0) or 0.0)),
            consumes_freeze=bool(d.get("consumesFreeze", False)),
            discharge_hit=float(d.get("dischargeHit", 0.0) or 0.0),
        )


@dataclass
class GroupWitness:
    """PoB2-witnessed output of an individual active/primer/utility socket group."""

    index: int
    label: str
    gem_name: str
    gem_id: str = ""
    granted_effect_id: str = ""
    gems: list[str] = field(default_factory=list)
    own_dps: float = 0.0
    average_damage: float = 0.0
    freeze_buildup_avg: float = 0.0
    freeze_buildup_per_use: float = 0.0
    electrocute_buildup_avg: float = 0.0
    electrocute_buildup_per_use: float = 0.0
    pin_buildup_avg: float = 0.0
    pin_buildup_per_use: float = 0.0
    heavy_stun_buildup_avg: float = 0.0
    chill_chance: float = 0.0  # of a Chill of 30% or more, smaller ones are ignored
    shock_chance: float = 0.0
    ignite_chance: float = 0.0
    bleed_chance: float = 0.0
    poison_chance: float = 0.0
    crit_chance: float = 0.0
    speed: float = 0.0
    firing_rate: float = 0.0
    reload_time: float = 0.0
    bolt_count: float = 0.0
    effective_bolt_count: float = 0.0
    chance_to_not_consume_ammo: float = 0.0
    mana_cost: float = 0.0
    life_cost: float = 0.0
    mana_per_second_cost: float = 0.0
    life_per_second_cost: float = 0.0
    projectile_count: float = 1.0
    projectile_speed_mod: float = 1.0
    merging: bool = False
    can_shotgun: bool = False
    projectiles_not_fired: bool = False
    spread_std_dev: float = 0.0
    consumes_freeze: bool = False
    is_reservation: bool = False
    is_herald: bool = False
    is_minion: bool = False
    is_curse: bool = False
    is_mark: bool = False
    is_meta: bool = False
    area_radius: float = 0.0
    area_of_effect_mod: float = 1.0
    move_speed_mod: float = 1.0
    moving_skill_speed: float = 0.0
    uses_charge_move_speed: bool = False
    untimed_ratio: float = 1.0
    untimed_ignite_ratio: float | None = None
    chain_count: float = 0.0
    explosion_average_damage: float = 0.0
    totem_spirit_reserved: float = 0.0
    frozen_part_damage: float = 0.0  # Snipe as a second skill: its explosion on a Frozen enemy
    charged_part_damage: float = 0.0  # the main skill's part that takes a Frenzy Charge, while Combat Frenzy is on
    frenzy_cooldown: float = 0.0  # seconds between two charges of Combat Frenzy
    terminal_stat_set: int = 0
    terminal_dps: float = 0.0
    terminal_average_damage: float = 0.0
    terminal_area_radius: float = 0.0
    blade_limit: float = 0.0
    blade_damage_per_additional_impale: float = 0.0
    blade_durability_cost_normal: float = 0.0
    impale_limit: float = 0.0
    impale_extractions_per_hit: float = 0.0
    hazard_rearm_chance: float = 0.0
    hazard_rearm_time: float = 0.0
    impale_damage: float = 0.0
    stored_impale_damage: float = 0.0
    impale_source_weight: float = 0.0
    spectral_hit: float = 0.0
    spectral_area: float = 0.0
    trigger_damage: float = 0.0
    trap_batch: float = 0.0
    trap_limit: float = 0.0
    ignite_dps: float = 0.0
    ignite_duration: float = 0.0
    oil_ignite_damage: float = 0.0  # what the Oil Ground of this skill adds to the Ignite that lights it
    oil_seconds: float = 0.0
    poison_dps: float = 0.0
    poison_duration: float = 0.0
    poison_stacks_max: float = 0.0
    impale_chance: float = 0.0
    spectral_hit_multiplier: float = 0.0
    spectral_area_multiplier: float = 0.0
    totem_placement_time: float = 0.0
    totem_attack_speed: float = 0.0
    totem_duration: float = 0.0
    warcry_cast_time: float = 0.0
    stored_uses: int = 0
    armour_break_per_hit: float = 0.0
    armour_break_min: float = 0.0
    armour_break_max: float = 0.0
    armour_break_crit_min: float = 0.0
    armour_break_crit_max: float = 0.0
    armour_break_duration: float = 15.0
    consumes_armour_break: bool = False
    refreshes_armour_break: bool = False
    breaks_below_zero: bool = False
    recovery: dict[str, float] = field(default_factory=dict)
    delayed_recovery: dict[str, float] = field(default_factory=dict)
    enemy_base_armour: float = 0.0
    nested_hazards: list[GroupWitness] = field(default_factory=list)
    included_in_full_dps: bool = False
    weapon_set: int = 0
    cooldown: float = 0.0
    decay_on_hit: float = 0.0
    applies_parried_on_hit: bool = False
    blazing_critical_duration: float = 0.0
    frenzy_on_parried_consumption: int = 0
    preserves_parried_on_hit: bool = False
    counts_as_consuming_parried: bool = False
    blood_loss_consumed: float = 0.0
    blood_loss_consume_leech: float | None = None
    blood_loss_instant_leech: float = 0.0
    blood_loss_leech_duration: float = 0.0
    blood_loss_as_life_loss: float = 0.0
    blood_loss_rate_limit: float = 0.0
    vortex_copies: float = 0.0
    vortex_max_hits: float = 0.0
    vortex_limit: float = 0.0
    vortex_cooldown: float = 0.0
    vortex_copy_damage_multiplier: float = 0.0
    hit_chance: float = 0.0
    duration: float = 0.0
    wither_period: float = 0.0
    chaos_debuff_dps: float = 0.0
    debuff_multiplier: float = 0.0
    debuff_dps: float = 0.0  # Chaos damage over time of a second part that is not selected
    debuff_duration: float = 0.0
    curse_delay: float = 0.0
    impales_per_hit: float = 0.0
    trigger_rate: float = 0.0
    trigger_source: str = ""
    cast_repeats: float = 1.0
    action_rate: float = 0.0
    max_stages: int = 0
    channel_time: float = 0.0
    rage_on_hit: float = 0.0
    gain_maximum_rage_on_hit_chance: float = 0.0
    rage_on_ignite: float = 0.0
    rage_on_kill: float = 0.0
    rage_cost: float = 0.0
    rage_skip_chance: float = 0.0
    detonation_time: float = 0.0
    detonation_limit: float = 0.0
    detonation_damage: float = 0.0
    impact_dps: float = 0.0
    blade_hits: float = 0.0
    blade_hit_rate: float = 0.0
    impale_applications_per_hit: float = 0.0
    stat_set: int = 0
    infusion_element: str = ""
    infusion_base_dps: float = 0.0
    infusion_base_ignite: float = 0.0
    infused_dps: float = 0.0  # the main skill if every cast had a Cold Infusion, only next to a Frost Bomb
    siphon_fire: float = 0.0
    mana_fuel: float = 0.0
    flammability: float = 0.0
    skeletons: int = 0  # Skeletons this group keeps
    revival_time: float = 0.0
    skewered: int = 0  # Skeletons one cast of an Offering takes
    minion_area_radius: float = 0.0

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "GroupWitness":
        return cls(
            index=int(d.get("index", 1) or 1),
            label=str(d.get("label", "") or ""),
            gem_name=str(d.get("gemName", "") or ""),
            stat_set=int(d.get("statSet") or 0),
            infusion_element=str(d.get("infusionElement") or ""),
            infusion_base_dps=max(0.0, float(d.get("infusionBaseDps") or 0)),
            infusion_base_ignite=max(0.0, float(d.get("infusionBaseIgnite") or 0)),
            infused_dps=max(0.0, float(d.get("infusedDps") or 0)),
            siphon_fire=max(0.0, float(d.get("siphonFire") or 0)),
            mana_fuel=max(0.0, float(d.get("manaFuel") or 0)),
            flammability=max(0.0, float(d.get("flammability") or 0)),
            skeletons=max(0, int(d.get("skeletons") or 0)),
            revival_time=max(0.0, float(d.get("revivalTime") or 0)),
            skewered=max(0, int(d.get("skewered") or 0)),
            minion_area_radius=max(0.0, float(d.get("minionAreaRadius") or 0)),
            nested_hazards=[cls.from_dict(w) for w in d.get("nestedHazards") or () if isinstance(w, dict)],
            gem_id=str(d.get("gemId", "") or ""),
            granted_effect_id=str(d.get("grantedEffectId", "") or ""),
            gems=[str(x) for x in (d.get("gems") or [])],
            included_in_full_dps=bool(d.get("includedInFullDPS", False)),
            weapon_set=max(0, int(d.get("weaponSet") or 0)),
            cooldown=max(0.0, float(d.get("cooldown") or 0)),
            decay_on_hit=max(0.0, float(d.get("decayOnHit") or 0)),
            applies_parried_on_hit=bool(d.get("appliesParriedOnHit")),
            blazing_critical_duration=max(0.0, float(d.get("blazingCriticalDuration") or 0)),
            frenzy_on_parried_consumption=max(0, int(d.get("frenzyOnParriedConsumption") or 0)),
            preserves_parried_on_hit=bool(d.get("preservesParriedOnHit")),
            counts_as_consuming_parried=bool(d.get("countsAsConsumingParried")),
            blood_loss_consumed=max(0.0, float(d.get("bloodLossConsumed") or 0)),
            blood_loss_consume_leech=(max(0.0, float(d["bloodLossConsumeLeech"]))
                                      if d.get("bloodLossConsumeLeech") is not None else None),
            blood_loss_instant_leech=max(0.0, float(d.get("bloodLossInstantLeech") or 0)),
            blood_loss_leech_duration=max(0.0, float(d.get("bloodLossLeechDuration") or 0)),
            blood_loss_as_life_loss=max(0.0, float(d.get("bloodLossAsLifeLoss") or 0)),
            blood_loss_rate_limit=max(0.0, float(d.get("bloodLossRateLimit") or 0)),
            vortex_copies=max(0.0, float(d.get("vortexCopies") or 0)),
            vortex_max_hits=max(0.0, float(d.get("vortexMaxHits") or 0)),
            vortex_limit=max(0.0, float(d.get("vortexLimit") or 0)),
            vortex_cooldown=max(0.0, float(d.get("vortexCooldown") or 0)),
            vortex_copy_damage_multiplier=max(0.0, float(d.get("vortexCopyDamageMultiplier") or 0)),
            hit_chance=max(0.0, float(d.get("hitChance") or 0)),
            duration=max(0.0, float(d.get("duration") or 0)),
            wither_period=max(0.0, float(d.get("witherPeriod") or 0)),
            chaos_debuff_dps=max(0.0, float(d.get("chaosDebuffDps") or 0)),
            debuff_multiplier=max(0.0, float(d.get("debuffMultiplier") or 0)),
            debuff_dps=max(0.0, float(d.get("debuffDps") or 0)),
            debuff_duration=max(0.0, float(d.get("debuffDuration") or 0)),
            curse_delay=max(0.0, float(d.get("curseDelay") or 0)),
            impales_per_hit=max(0.0, float(d.get("impalesPerHit") or 0)),
            cast_repeats=max(1.0, float(d.get("castRepeats") or 1)),
            trigger_rate=max(0.0, float(d.get("triggerRate") or 0)),
            trigger_source=str(d.get("triggerSource") or ""),
            action_rate=max(0.0, float(d.get("actionRate") or 0)),
            max_stages=max(0, int(d.get("maxStages") or 0)),
            channel_time=max(0.0, float(d.get("channelTime") or 0)),
            rage_on_hit=max(0.0, float(d.get("rageOnHit", 0) or 0)),
            gain_maximum_rage_on_hit_chance=float(d.get("gainMaximumRageOnHitChance") or 0),
            rage_on_ignite=max(0.0, float(d.get("rageOnIgnite", 0) or 0)),
            rage_on_kill=max(0.0, float(d.get("rageOnKill", 0) or 0)),
            rage_cost=max(0.0, float(d.get("rageCost", 0) or 0)),
            rage_skip_chance=max(0.0, float(d.get("rageSkipChance", 0) or 0)),
            detonation_time=max(0.0, float(d.get("detonationTime", 0) or 0)),
            detonation_limit=max(0.0, float(d.get("detonationLimit", 0) or 0)),
            detonation_damage=max(0.0, float(d.get("detonationDamage", 0) or 0)),
            impact_dps=max(0.0, float(d.get("impactDPS", 0) or 0)),
            blade_hits=max(0.0, float(d.get("bladeHits") or 0)),
            blade_hit_rate=max(0.0, float(d.get("bladeHitRate") or 0)),
            impale_applications_per_hit=max(0.0, float(d.get("impaleApplicationsPerHit") or 0)),
            area_radius=max(0.0, float(d.get("areaRadius") or 0)),
            area_of_effect_mod=max(0.1, float(d.get("areaOfEffectMod") or 1.0)),
            move_speed_mod=max(0.1, float(d.get("moveSpeedMod") or 1.0)),
            moving_skill_speed=max(0.0, float(d.get("movingSkillSpeed") or 0)),
            uses_charge_move_speed=bool(d.get("usesChargeMoveSpeed", False)),
            untimed_ratio=min(1.0, max(0.0, float(d.get("untimedDamage") or 0)) / max(1.0, float(d.get("averageDamage") or 0)))
            if d.get("timedPart") else 1.0,
            untimed_ignite_ratio=(
                min(1.0, max(0.0, float(d.get("untimedIgniteDps") or 0)) / max(1.0, float(d.get("igniteDps") or 0)))
                if d.get("timedPart") and float(d.get("igniteDps") or 0) > 0 and d.get("untimedIgniteDps") is not None
                else None
            ),
            chain_count=max(0.0, float(d.get("chainCount") or 0.0)),
            explosion_average_damage=max(0.0, float(d.get("explosionAverageDamage") or 0.0)),
            totem_spirit_reserved=max(0.0, float(d.get("totemSpiritReserved") or 0.0)),
            frozen_part_damage=max(0.0, float(d.get("frozenPartDamage") or 0)),
            charged_part_damage=max(0.0, float(d.get("chargedPartDamage") or 0)),
            frenzy_cooldown=max(0.0, float(d.get("frenzyCooldown") or 0)),
            terminal_stat_set=max(0, int(d.get("terminalStatSet") or 0)),
            terminal_dps=max(0.0, float(d.get("terminalDPS") or 0)),
            terminal_average_damage=max(0.0, float(d.get("terminalAverageDamage") or 0)),
            terminal_area_radius=max(0.0, float(d.get("terminalAreaRadius") or 0)),
            blade_limit=max(0.0, float(d.get("bladeLimit") or 0)),
            blade_damage_per_additional_impale=max(0.0, float(d.get("bladeDamagePerAdditionalImpale") or 0)),
            blade_durability_cost_normal=max(0.0, float(d.get("bladeDurabilityCostNormal") or 0)),
            impale_limit=max(0.0, float(d.get("impaleLimit") or 0)),
            impale_extractions_per_hit=max(0.0, float(d.get("impaleExtractionsPerHit") or 0)),
            hazard_rearm_chance=max(0.0, float(d.get("hazardRearmChance") or 0)),
            hazard_rearm_time=max(0.0, float(d.get("hazardRearmTime") or 0)),
            impale_damage=max(0.0, float(d.get("impaleDamage") or 0)),
            stored_impale_damage=max(0.0, float(d.get("storedImpaleDamage") or 0)),
            impale_source_weight=max(0.0, float(d.get("impaleSourceWeight") or 0)),
            spectral_hit=max(0.0, float(d.get("spectralHit") or 0)),
            spectral_area=max(0.0, float(d.get("spectralArea") or 0)),
            trigger_damage=max(0.0, float(d.get("triggerDamage") or 0)),
            trap_batch=max(0.0, float(d.get("trapBatch") or 0)),
            trap_limit=max(0.0, float(d.get("trapLimit") or 0)),
            ignite_dps=max(0.0, float(d.get("igniteDps") or 0)),
            ignite_duration=max(0.0, float(d.get("igniteDuration") or 0)),
            oil_ignite_damage=max(0.0, float(d.get("oilIgniteDamage") or 0)),
            oil_seconds=max(0.0, float(d.get("oilSeconds") or 0)),
            poison_dps=max(0.0, float(d.get("poisonDps") or 0)),
            poison_duration=max(0.0, float(d.get("poisonDuration") or 0)),
            poison_stacks_max=max(0.0, float(d.get("poisonStacksMax") or 0)),
            impale_chance=max(0.0, float(d.get("impaleChance") or 0)),
            spectral_hit_multiplier=max(0.0, float(d.get("spectralHitMultiplier") or 0)),
            spectral_area_multiplier=max(0.0, float(d.get("spectralAreaMultiplier") or 0)),
            own_dps=max(0.0, float(d.get("ownDPS", 0.0) or 0.0)),
            totem_placement_time=max(0.0, float(d.get("totemPlacementTime") or 0.0)),
            totem_attack_speed=max(0.0, float(d.get("totemAttackSpeed") or 0.0)),
            totem_duration=max(0.0, float(d.get("totemDuration") or 0.0)),
            warcry_cast_time=max(0.0, float(d.get("warcryCastTime") or 0.0)),
            stored_uses=max(0, int(d.get("storedUses") or 0)),
            armour_break_per_hit=max(0.0, float(d.get("armourBreakPerHit", 0.0) or 0.0)),
            armour_break_min=max(0.0, float(d.get("armourBreakMin", 0.0) or 0.0)),
            armour_break_max=max(0.0, float(d.get("armourBreakMax", 0.0) or 0.0)),
            armour_break_crit_min=max(0.0, float(d.get("armourBreakCritMin", 0.0) or 0.0)),
            armour_break_crit_max=max(0.0, float(d.get("armourBreakCritMax", 0.0) or 0.0)),
            armour_break_duration=max(0.0, float(d.get("armourBreakDuration", 15.0) or 15.0)),
            consumes_armour_break=bool(d.get("consumesArmourBreak", False)),
            refreshes_armour_break=bool(d.get("refreshesArmourBreak", False)),
            breaks_below_zero=bool(d.get("breaksBelowZero", False)),
            recovery=dict(d.get("recovery") or {}),
            delayed_recovery=dict(d.get("future") or {}),
            enemy_base_armour=max(0.0, float(d.get("enemyBaseArmour", 0.0) or 0.0)),
            average_damage=max(0.0, float(d.get("averageDamage", 0.0) or 0.0)),
            freeze_buildup_avg=max(0.0, float(d.get("freezeBuildupAvg", 0.0) or 0.0)),
            freeze_buildup_per_use=max(0.0, float(d.get("freezeBuildupPerUse", 0.0) or 0.0)),
            electrocute_buildup_avg=max(0.0, float(d.get("electrocuteBuildupAvg", 0.0) or 0.0)),
            electrocute_buildup_per_use=max(0.0, float(d.get("electrocuteBuildupPerUse", 0.0) or 0.0)),
            pin_buildup_avg=max(0.0, float(d.get("pinBuildupAvg", 0.0) or 0.0)),
            pin_buildup_per_use=max(0.0, float(d.get("pinBuildupPerUse", 0.0) or 0.0)),
            heavy_stun_buildup_avg=max(0.0, float(d.get("heavyStunBuildupAvg", 0.0) or 0.0)),
            shock_chance=max(0.0, float(d.get("shockChance", 0.0) or 0.0)),
            chill_chance=max(0.0, float(d.get("chillChance", 0.0) or 0.0)),
            ignite_chance=max(0.0, float(d.get("igniteChance", 0.0) or 0.0)),
            bleed_chance=max(0.0, float(d.get("bleedChance", 0.0) or 0.0)),
            poison_chance=max(0.0, float(d.get("poisonChance", 0.0) or 0.0)),
            crit_chance=max(0.0, float(d.get("critChance", 0.0) or 0.0)),
            speed=max(0.0, float(d.get("speed", 0.0) or 0.0)),
            firing_rate=max(0.0, float(d.get("firingRate", 0.0) or 0.0)),
            reload_time=max(0.0, float(d.get("reloadTime", 0.0) or 0.0)),
            bolt_count=max(0.0, float(d.get("boltCount", 0.0) or 0.0)),
            effective_bolt_count=max(0.0, float(d.get("effectiveBoltCount", 0.0) or 0.0)),
            chance_to_not_consume_ammo=max(0.0, float(d.get("chanceToNotConsumeAmmo", 0.0) or 0.0)),
            mana_cost=max(0.0, float(d.get("manaCost", 0.0) or 0.0)),
            life_cost=max(0.0, float(d.get("lifeCost", 0.0) or 0.0)),
            mana_per_second_cost=max(0.0, float(d.get("manaPerSecondCost", 0.0) or 0.0)),
            life_per_second_cost=max(0.0, float(d.get("lifePerSecondCost", 0.0) or 0.0)),
            projectile_count=max(1.0, float(d.get("projectileCount", 1.0) or 1.0)),
            projectile_speed_mod=max(0.1, float(d.get("projectileSpeedMod", 1.0) or 1.0)),
            merging=bool(d.get("merging", False)),
            can_shotgun=bool(d.get("canShotgun", False)) or bool(d.get("merging", False)),
            projectiles_not_fired=bool(d.get("projectilesNotFired", False)),
            spread_std_dev=max(0.0, float(d.get("spreadStdDev", 0.0) or 0.0)),
            consumes_freeze=bool(d.get("consumesFreeze", False)),
            is_reservation=bool(d.get("isReservation", False)),
            is_herald=bool(d.get("isHerald", False)),
            is_minion=bool(d.get("isMinion", False)),
            is_curse=bool(d.get("isCurse", False)),
            is_mark=bool(d.get("isMark", False)),
            is_meta=bool(d.get("isMeta", False)),
        )


@dataclass
class EvaluationResult:
    ok: bool
    character_level: int
    class_name: str
    ascendancy_name: str
    main_skill_name: str
    used_passives: int
    used_ascendancy: int
    stats: BuildStats
    weapon_set1_used: int = 0
    weapon_set2_used: int = 0
    active_weapon_set: int = 1
    pob_xml: str | None = None
    poe2_build_json: str | None = None
    group_witnesses: list[GroupWitness] = field(default_factory=list)
    error: str | None = None
    applied_supports: list[str] = field(default_factory=list)
    dropped_nodes: list[int] = field(default_factory=list)
    weapon_set_drift_nodes: list[int] = field(default_factory=list)

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> "EvaluationResult":
        if not raw.get("ok"):
            return cls(
                ok=False,
                character_level=0,
                class_name="",
                ascendancy_name="",
                main_skill_name="",
                used_passives=0,
                used_ascendancy=0,
                stats=BuildStats.from_dict({}),
                error=str(raw.get("error", "Unknown error")),
            )
        witnesses = [GroupWitness.from_dict(w) for w in (raw.get("groupWitnesses") or []) if isinstance(w, dict)]
        stats = BuildStats.from_dict(raw.get("stats", {}))
        if raw.get("stats", {}).get("toads"):
            from .toads import price

            stats = price(stats, raw["stats"]["toads"])
        if stats.totem_reservation:
            from .totem_placement import price as totem_price

            stats = totem_price(stats, stats.totem_reservation)
        if stats.untimed_ratio < 0 or (stats.untimed_ratio < 1 and witnesses):
            main = str(raw.get("mainSkillName", ""))
            w_timed = next((w for w in witnesses if w.gem_name == main and w.untimed_ratio < 1), None)
            if w_timed is not None:
                stats = replace(
                    stats,
                    untimed_ratio=w_timed.untimed_ratio,
                    untimed_ignite_ratio=w_timed.untimed_ignite_ratio,
                )
            elif stats.untimed_ratio < 0:
                stats = replace(
                    stats,
                    untimed_ratio=0.0,
                    untimed_ignite_ratio=0.0,
                )
        return cls(
            ok=True,
            character_level=int(raw.get("characterLevel", 1)),
            class_name=str(raw.get("className", "")),
            ascendancy_name=str(raw.get("ascendancyName", "None")),
            main_skill_name=str(raw.get("mainSkillName", "")),
            used_passives=int(raw.get("usedPassives", 0)),
            used_ascendancy=int(raw.get("usedAscendancy", 0)),
            stats=stats,
            weapon_set1_used=int(raw.get("weaponSet1Used", 0)),
            weapon_set2_used=int(raw.get("weaponSet2Used", 0)),
            active_weapon_set=int(raw.get("activeWeaponSet", 1)),
            pob_xml=raw.get("pobXml"),
            poe2_build_json=raw.get("poe2BuildJson"),
            group_witnesses=witnesses,
            applied_supports=list(raw.get("appliedSupports") or []),
            dropped_nodes=[int(n) for n in (raw.get("droppedNodes") or ())],
            weapon_set_drift_nodes=[int(n) for n in (raw.get("weaponSetDriftNodes") or ())],
        )


_LUAJIT_LIB_CACHE: dict[tuple[str, str], Path] = {}


def find_luajit_library(pob_runtime: Path = POB_RUNTIME) -> Path:
    """Locate the LuaJIT 2.1 shared library for the current platform.

    Windows uses PoB2's bundled ``lua51.dll``. Elsewhere that DLL can't be loaded, so the
    system LuaJIT (``libluajit-5.1.so`` / ``.dylib``) is used; override with ``POE2_LUAJIT``.
    """
    override = os.environ.get("POE2_LUAJIT") or ""
    cache_key = (override, str(pob_runtime))
    cached = _LUAJIT_LIB_CACHE.get(cache_key)
    if cached is not None:
        return cached
    if override:
        path = Path(override).resolve()
        if not path.exists():
            raise PoBRuntimeError(f"POE2_LUAJIT points to a missing file: {path}")
        _LUAJIT_LIB_CACHE[cache_key] = path
        return path
    if sys.platform == "win32":
        path = (pob_runtime / "lua51.dll").resolve()
        if not path.exists():
            raise PoBRuntimeError(f"PoB2 runtime lua51.dll not found: {path}")
        _LUAJIT_LIB_CACHE[cache_key] = path
        return path
    found = ctypes.util.find_library("luajit-5.1")
    if found:
        res = Path(found)
        _LUAJIT_LIB_CACHE[cache_key] = res
        return res
    for cand in (
        "/usr/lib/libluajit-5.1.so.2",
        "/usr/lib/x86_64-linux-gnu/libluajit-5.1.so.2",
        "/usr/lib/aarch64-linux-gnu/libluajit-5.1.so.2",
        "/usr/lib64/libluajit-5.1.so.2",
        "/usr/local/lib/libluajit-5.1.so.2",
        "/opt/homebrew/lib/libluajit-5.1.dylib",
        "/usr/local/lib/libluajit-5.1.dylib",
    ):
        cand_path = Path(cand)
        if cand_path.exists():
            _LUAJIT_LIB_CACHE[cache_key] = cand_path
            return cand_path
    raise PoBRuntimeError(
        "LuaJIT 2.1 shared library not found. Install it "
        "(Arch: pacman -S luajit, Debian/Ubuntu: apt install libluajit-5.1-2, macOS: brew install luajit) "
        "or set POE2_LUAJIT to the library path."
    )


def _normalize_witness_indices(
    witness_group_indices: list[int] | tuple[int, ...] | None,
) -> list[int]:
    """Normalize 1-based socket group indices into a deduplicated ordered list of positive ints."""
    if not witness_group_indices:
        return []
    out: list[int] = []
    seen: set[int] = set()
    for raw_idx in witness_group_indices:
        idx = int(raw_idx)
        if idx >= 1 and idx not in seen:
            seen.add(idx)
            out.append(idx)
    return out


LUA_GLOBALSINDEX = -10002

# Optional in-browser WASM bridge callable: `(fn_name: str, arg: str | None) -> str`
_WASM_BRIDGE: Any = None


def register_wasm_bridge(fn: Any) -> None:
    """Register a synchronous JS/WASM Lua bridge for running `PoBWorker` inside Pyodide."""
    global _WASM_BRIDGE
    _WASM_BRIDGE = fn


DAMAGE_CURSES = ("Despair", "Vulnerability", "Elemental Weakness", "Flammability", "Conductivity", "Hypothermia")

# Skills whose client text names more strikes per use than Preview pays: the id and the part of the registry rule that has
# to be open. lua/engine_bridge.lua holds the counts.
STRIKES_PER_USE = {
    "Bloodied Blade": ("ChannelledBloodiedBladePlayer", "strikes_per_use"),
    "Shadow Extraction": ("ShadowExtractionPlayer", "strikes_per_use"),
    "Shadow Assault": ("ShadowAssaultPlayer", "shadow_assault"),
}


_DLL_FOLDERS: dict[str, Any] = {}  # folders on the DLL search path of this process


class TreeFfiOut(ctypes.Structure):
    """Zero-JSON C struct output matching `PoE2TreeFfiOut` in `lua/engine_bridge.lua`."""

    _fields_ = [
        ("ok", ctypes.c_int32),
        ("active_weapon_set", ctypes.c_int32),
        ("total_dps", ctypes.c_double),
        ("total_dot", ctypes.c_double),
        ("combined_dps", ctypes.c_double),
        ("full_dps", ctypes.c_double),
        ("total_ehp", ctypes.c_double),
        ("phys_max_hit", ctypes.c_double),
        ("fire_max_hit", ctypes.c_double),
        ("cold_max_hit", ctypes.c_double),
        ("lightning_max_hit", ctypes.c_double),
        ("chaos_max_hit", ctypes.c_double),
        ("life", ctypes.c_double),
        ("mana", ctypes.c_double),
        ("es", ctypes.c_double),
        ("spirit", ctypes.c_double),
        ("spirit_unreserved", ctypes.c_double),
        ("armour", ctypes.c_double),
        ("evasion", ctypes.c_double),
        ("str_val", ctypes.c_double),
        ("dex_val", ctypes.c_double),
        ("int_val", ctypes.c_double),
        ("req_str", ctypes.c_double),
        ("req_dex", ctypes.c_double),
        ("req_int", ctypes.c_double),
        ("speed", ctypes.c_double),
        ("crit_chance", ctypes.c_double),
        ("crit_mult", ctypes.c_double),
        ("hit_chance", ctypes.c_double),
        ("mana_regen", ctypes.c_double),
        ("mana_cost", ctypes.c_double),
        ("disabled_slots", ctypes.c_int32),
        ("_pad", ctypes.c_int32),
    ]

    @classmethod
    def from_evaluation(cls, ev: "EvaluationResult") -> "TreeFfiOut":
        st = ev.stats
        return cls(
            ok=1 if ev.ok else 0,
            active_weapon_set=int(ev.active_weapon_set),
            total_dps=float(st.total_dps),
            total_dot=float(st.total_dot_dps),
            combined_dps=float(st.combined_dps),
            full_dps=float(st.full_dps),
            total_ehp=float(st.total_ehp),
            phys_max_hit=float(st.phys_max_hit),
            fire_max_hit=float(st.fire_max_hit),
            cold_max_hit=float(st.cold_max_hit),
            lightning_max_hit=float(st.lightning_max_hit),
            chaos_max_hit=float(st.chaos_max_hit),
            life=float(st.life),
            mana=float(st.mana),
            es=float(st.energy_shield),
            spirit=float(st.spirit),
            spirit_unreserved=float(st.spirit_unreserved),
            armour=float(st.armour),
            evasion=float(st.evasion),
            str_val=float(st.str_val),
            dex_val=float(st.dex_val),
            int_val=float(st.int_val),
            req_str=float(st.req_str),
            req_dex=float(st.req_dex),
            req_int=float(st.req_int),
            speed=float(st.speed),
            crit_chance=float(st.crit_chance),
            crit_mult=float(st.crit_multiplier),
            hit_chance=float(st.hit_chance),
            mana_regen=float(st.mana_regen),
            mana_cost=float(st.mana_cost),
            disabled_slots=len(st.disabled_item_slots),
            _pad=0,
        )


class _TreeFfiReq(ctypes.Structure):
    """Zero-JSON C struct request matching `PoE2TreeFfiReq` in `lua/engine_bridge.lua`."""

    _fields_ = [
        ("class_id", ctypes.c_int32),
        ("ascendancy_id", ctypes.c_int32),
        ("active_weapon_set", ctypes.c_int32),
        ("node_count", ctypes.c_int32),
        ("nodes", ctypes.POINTER(ctypes.c_int32)),
        ("attr_count", ctypes.c_int32),
        ("ws_count", ctypes.c_int32),
        ("attr_pairs", ctypes.POINTER(ctypes.c_int32)),
        ("ws_pairs", ctypes.POINTER(ctypes.c_int32)),
        ("out", ctypes.POINTER(TreeFfiOut)),
    ]


class PoBWorker:
    """In-process warm Path of Building 2 LuaJIT (or browser WASM) evaluator."""

    def __init__(
        self,
        pob_src: Path = POB_SRC,
        pob_runtime: Path = POB_RUNTIME,
        bridge_path: Path = LUA_BRIDGE_PATH,
    ) -> None:
        self.pob_src = Path(pob_src).resolve()
        self.pob_runtime = Path(pob_runtime).resolve()
        self.bridge_path = Path(bridge_path).resolve()
        self._dll: ctypes.CDLL | None = None
        self._L: int | None = None
        self._use_wasm: bool = _WASM_BRIDGE is not None
        self._ffi_enabled: bool = not self._use_wasm
        self._strikes_open = ""
        self._curse_share = 1.0
        self._demon_magus_open = False
        self._spectre_spirit_discount_open = False
        self._mana_tempest_open = False
        self._ice_bite_open = False
        self._kurgals_leash_open = False
        self._gas_detonation_open = False
        self._conditional_triggered_open = False
        self._rain_bolt_spread_open = False
        self._covenant_buff_open = False
        self._hollow_focus_bell_open = False
        self._ruzhan_brand_limit_open = False
        self._has_export_xml_fast: bool | None = None
        self._boot()

    def _boot(self) -> None:
        if self._use_wasm:
            init_res = self._call_json("ENGINE_INIT")
            if not init_res.get("ok"):
                raise PoBRuntimeError(f"PoB2 WASM init failed: {init_res.get('error')}")
            self.tree_version = str(init_res.get("treeVersion", "1_0"))
            self.pob_version = str(init_res.get("pobVersion", "wasm"))
            return
        if not self.pob_src.exists():
            raise PoBRuntimeError(f"PathOfBuilding-PoE2 src directory not found: {self.pob_src}")
        dll_path = find_luajit_library(self.pob_runtime)

        os.chdir(str(self.pob_src))
        if hasattr(os, "add_dll_directory"):
            # Windows keeps every folder until the process ends and refuses more after a few hundred.
            folder = str(self.pob_runtime)
            if folder not in _DLL_FOLDERS:
                _DLL_FOLDERS[folder] = os.add_dll_directory(folder)
        if sys.platform == "win32":
            os.environ["LUA_PATH"] = "./?.lua;../runtime/lua/?.lua;../runtime/lua/?/init.lua;;"
            os.environ["LUA_CPATH"] = "../runtime/?.dll;;"
        else:
            # PoB2 ships only Windows C modules; use system ones where present and fall
            # back to the pure-Lua shims in lua/compat (e.g. lua-utf8).
            compat = (LUA_BRIDGE_PATH.parent / "compat").as_posix()
            os.environ["LUA_PATH"] = (
                f"./?.lua;../runtime/lua/?.lua;../runtime/lua/?/init.lua;;{compat}/?.lua"
            )
            os.environ["LUA_CPATH"] = ";;"

        if sys.platform == "win32":
            dll = ctypes.CDLL(str(dll_path))
        else:
            dll = ctypes.CDLL(str(dll_path), mode=ctypes.RTLD_GLOBAL)
        dll.luaL_newstate.restype = ctypes.c_void_p
        dll.luaL_openlibs.argtypes = [ctypes.c_void_p]
        dll.lua_close.argtypes = [ctypes.c_void_p]
        dll.luaL_loadfile.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        dll.luaL_loadfile.restype = ctypes.c_int
        dll.lua_pcall.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        dll.lua_pcall.restype = ctypes.c_int
        dll.lua_getfield.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p]
        dll.lua_pushlstring.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
        dll.lua_tolstring.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_size_t)]
        dll.lua_tolstring.restype = ctypes.c_void_p
        dll.lua_settop.argtypes = [ctypes.c_void_p, ctypes.c_int]

        L = dll.luaL_newstate()
        if not L:
            raise PoBRuntimeError("luaL_newstate failed")
        dll.luaL_openlibs(L)

        self._dll = dll
        self._L = L

        # Load lua/engine_bridge.lua
        rc = dll.luaL_loadfile(L, str(self.bridge_path).encode("utf-8"))
        if rc != 0:
            err = self._pop_string()
            raise PoBRuntimeError(f"Failed to load bridge script: {err}")
        rc = dll.lua_pcall(L, 0, 0, 0)
        if rc != 0:
            err = self._pop_string()
            raise PoBRuntimeError(f"Failed to execute bridge script: {err}")

        # Initialize HeadlessWrapper once
        init_res = self._call_json("ENGINE_INIT")
        if not init_res.get("ok"):
            raise PoBRuntimeError(f"PoB2 init failed: {init_res.get('error')}")
        self.tree_version: str = str(init_res.get("treeVersion", "0_5"))
        self.pob_version: str = str(init_res.get("pobVersion", "unknown"))
        # Synchronize registry-gated Lua bridge state immediately at boot so fast/FFI/skillId
        # evaluations never start with stale defaults (e.g. curseShare=1.0 or strikes_open="").
        self._open_strikes()
        self._set_curse_share()

    def _pop_string(self) -> str:
        assert self._dll is not None and self._L is not None
        length = ctypes.c_size_t(0)
        ptr = self._dll.lua_tolstring(self._L, -1, ctypes.byref(length))
        val = ctypes.string_at(ptr, length.value).decode("utf-8", "replace") if ptr else ""
        self._dll.lua_settop(self._L, 0)
        return val

    def _open_strikes(self) -> None:
        """Let the bridge pay every strike of one use, but only while the registry rule does."""
        from .official_credit import allowed

        ids = ",".join(sorted(i for i, part in STRIKES_PER_USE.values()
                              if allowed("dual_wield_hits_per_attack", part, source="pob_runtime")))
        if ids != self._strikes_open:
            self._strikes_open = ids
            self._call_json("ENGINE_STRIKES_PER_USE", ids)

    def _set_curse_share(self) -> None:
        """Share of a boss fight for which a damage curse cast by hand counts."""
        from .official_credit import allowed, cautious_rate

        rule = "manual_curse_boss_uptime"
        share = cautious_rate(rule) if allowed(rule, "uptime", source="pob_runtime") else 0.0
        if share != self._curse_share:
            self._curse_share = share
            self._call_json("ENGINE_CURSE_BY_HAND", str(share))

    def _set_demon_magus(self) -> None:
        """Gate Demon Magus socketed-spell FullDPS & minion curses/buffs behind its registry rule."""
        from .official_credit import allowed

        open_flag = bool(allowed("demon_magus_casts_socketed_spells", "", actor="Demon Magus", source="pob_runtime"))
        if open_flag != self._demon_magus_open:
            self._demon_magus_open = open_flag
            self._call_json("ENGINE_DEMON_MAGUS_SPELLS", "1" if open_flag else "0")

    def _set_spectre_spirit_discount(self) -> None:
        """Gate the unverified 1.0.0 up-to-35% Bind Spectre Spirit discount curve behind its registry rule."""
        from .official_credit import allowed

        open_flag = bool(allowed("captured_monster_values", "spirit", actor="Bind Spectre", source="pob_runtime"))
        if open_flag != self._spectre_spirit_discount_open:
            self._spectre_spirit_discount_open = open_flag
            self._call_json("ENGINE_SPECTRE_SPIRIT_DISCOUNT", "1" if open_flag else "0")

    def _set_mana_tempest(self) -> None:
        """Gate Mana Tempest / Mana Battery / His Dark Horizon extra Lightning & Empowered buff behind its registry rule."""
        from .official_credit import allowed

        open_flag = bool(allowed("mana_tempest_step_out", "", actor="Mana Tempest", source="pob_runtime"))
        if open_flag != self._mana_tempest_open:
            self._mana_tempest_open = open_flag
            self._call_json("ENGINE_MANA_TEMPEST", "1" if open_flag else "0")

    def _set_ice_bite(self) -> None:
        """Gate Ice Bite I/II global extra Cold buff behind `ice_bite_linked_freeze_buff`."""
        from .official_credit import allowed

        open_flag = bool(allowed("ice_bite_linked_freeze_buff", "", actor="Ice Bite", source="pob_runtime"))
        if open_flag != self._ice_bite_open:
            self._ice_bite_open = open_flag
            self._call_json("ENGINE_ICE_BITE", "1" if open_flag else "0")

    def _set_kurgals_leash(self) -> None:
        """Gate Kurgal's Leash Unholy Might behind `kurgals_leash_command_uptime`."""
        from .official_credit import allowed

        open_flag = bool(allowed("kurgals_leash_command_uptime", "", actor="Kurgal's Leash", source="pob_runtime"))
        if open_flag != self._kurgals_leash_open:
            self._kurgals_leash_open = open_flag
            self._call_json("ENGINE_KURGALS_LEASH", "1" if open_flag else "0")

    def _set_gas_detonation(self) -> None:
        """Gate Skeletal Sniper gas cloud Explosion auto-selection behind `gas_cloud_detonation`."""
        from .official_credit import allowed

        open_flag = bool(allowed("gas_cloud_detonation", "", actor="Gas Cloud Detonation", source="pob_runtime"))
        if open_flag != self._gas_detonation_open:
            self._gas_detonation_open = open_flag
            self._call_json("ENGINE_GAS_DETONATION", "1" if open_flag else "0")

    def _set_conditional_triggered(self) -> None:
        """Gate Shadow Assault Shade Dash & Shred Ice Fragments behind `conditional_triggered_parts`."""
        from .official_credit import allowed

        open_flag = bool(
            allowed("conditional_triggered_parts", "", actor="Conditional Triggered Parts", source="pob_runtime")
        )
        if open_flag != self._conditional_triggered_open:
            self._conditional_triggered_open = open_flag
            self._call_json("ENGINE_CONDITIONAL_TRIGGERED_PARTS", "1" if open_flag else "0")

    def _set_rain_bolt_spread(self) -> None:
        """Gate 3-storm simultaneous Icestorm overlap behind `rain_bolt_spread`."""
        from .official_credit import allowed

        open_flag = bool(allowed("rain_bolt_spread", "multi_storm", actor="Icestorm", source="pob_runtime"))
        if open_flag != self._rain_bolt_spread_open:
            self._rain_bolt_spread_open = open_flag
            self._call_json("ENGINE_RAIN_BOLT_SPREAD", "1" if open_flag else "0")

    def _set_covenant_buff(self) -> None:
        """Gate auto-enabled tree Covenant GlobalEffect buffs (Beidat/Ghorr/K'Tash) behind `covenant_zone_and_tribute`."""
        from .official_credit import allowed

        open_flag = bool(allowed("covenant_zone_and_tribute", "zone_buff", actor="Covenant", source="pob_runtime"))
        if open_flag != self._covenant_buff_open:
            self._covenant_buff_open = open_flag
            self._call_json("ENGINE_COVENANT_BUFF", "1" if open_flag else "0")

    def _set_hollow_focus_bell(self) -> None:
        """Gate Hollow Focus statSet 2 (Shockwave) behind `hollow_focus_bell_strike`."""
        from .official_credit import allowed

        open_flag = bool(allowed("hollow_focus_bell_strike", "", actor="Hollow Focus", source="pob_runtime"))
        if open_flag != self._hollow_focus_bell_open:
            self._hollow_focus_bell_open = open_flag
            self._call_json("ENGINE_HOLLOW_FOCUS_BELL", "1" if open_flag else "0")

    def _set_ruzhan_brand_limit(self) -> None:
        """Gate shortened Ruzhan's Brand DetonationTime (< 3.0s, e.g. Short Fuse) behind `ruzhan_brand_limit`."""
        from .official_credit import allowed

        open_flag = bool(allowed("ruzhan_brand_limit", "", actor="Ruzhan, the Blazing Sword", source="pob_runtime"))
        if open_flag != self._ruzhan_brand_limit_open:
            self._ruzhan_brand_limit_open = open_flag
            self._call_json("ENGINE_RUZHAN_BRAND_LIMIT", "1" if open_flag else "0")

    def _call_json(self, fn_name: str, arg: str | None = None) -> dict[str, Any]:
        if fn_name not in ("ENGINE_INIT", "ENGINE_STRIKES_PER_USE", "ENGINE_CURSE_BY_HAND"):
            # Always keep StrikesPerUse and manual curse share synced with official_credit
            # (both methods cache their last sent value and issue 0 Lua calls in the steady state).
            self._open_strikes()
            self._set_curse_share()
        if fn_name != "ENGINE_DEMON_MAGUS_SPELLS" and (
            self._demon_magus_open
            or (arg and any(tok in arg for tok in ("Demon Magus", "DemonMagus", "13174", "Vassal of K'Tash")))
        ):
            self._set_demon_magus()
        if fn_name != "ENGINE_SPECTRE_SPIRIT_DISCOUNT" and (
            self._spectre_spirit_discount_open
            or (arg and any(tok in arg for tok in ("Summon Spectre", "Bind Spectre", "Spectre:", "skillMinion")))
        ):
            self._set_spectre_spirit_discount()
        if fn_name != "ENGINE_MANA_TEMPEST" and (
            self._mana_tempest_open
            or (arg and any(tok in arg for tok in (
                "Mana Tempest", "ManaTempest", "Mana Battery", "EternalManaTempest", "His Dark Horizon", "DarkTempest",
            )))
        ):
            self._set_mana_tempest()
        if fn_name != "ENGINE_ICE_BITE" and (
            self._ice_bite_open
            or (arg and any(tok in arg for tok in ("Ice Bite", "IceBite")))
        ):
            self._set_ice_bite()
        if fn_name != "ENGINE_KURGALS_LEASH" and (
            self._kurgals_leash_open
            or (arg and any(tok in arg for tok in ("Kurgal's Leash", "KurgalsLeash")))
        ):
            self._set_kurgals_leash()
        if fn_name != "ENGINE_GAS_DETONATION" and (
            self._gas_detonation_open
            or (arg and any(tok in arg for tok in ("Skeletal Sniper", "GasShot", "Gas Arrow")))
        ):
            self._set_gas_detonation()
        if fn_name != "ENGINE_CONDITIONAL_TRIGGERED_PARTS" and (
            self._conditional_triggered_open
            or (arg and any(tok in arg for tok in ("Shadow Assault", "Shred", "IceFragments", "ShadowAssault")))
        ):
            self._set_conditional_triggered()
        if fn_name != "ENGINE_RAIN_BOLT_SPREAD" and (
            self._rain_bolt_spread_open
            or (arg and any(tok in arg for tok in ("Icestorm", "Firestorm", "Rain of Arrows")))
        ):
            self._set_rain_bolt_spread()
        if fn_name != "ENGINE_COVENANT_BUFF" and (
            self._covenant_buff_open
            or (arg and any(tok in arg for tok in ("Covenant", "18158", "60556", "60557", "60558", "Infernalist")))
        ):
            self._set_covenant_buff()
        if fn_name != "ENGINE_HOLLOW_FOCUS_BELL" and (
            self._hollow_focus_bell_open
            or (arg and any(tok in arg for tok in ("Hollow Focus", "HollowFocus", "19370")))
        ):
            self._set_hollow_focus_bell()
        if fn_name != "ENGINE_RUZHAN_BRAND_LIMIT" and (
            self._ruzhan_brand_limit_open
            or (arg and any(tok in arg for tok in ("Ruzhan", "FireDjinn", "LivingBombFireDjinn")))
        ):
            self._set_ruzhan_brand_limit()
        if self._use_wasm:
            if _WASM_BRIDGE is None:
                raise PoBRuntimeError("WASM Lua bridge is not registered")
            raw_str = str(_WASM_BRIDGE(fn_name, arg))
            return json.loads(raw_str)
        assert self._dll is not None and self._L is not None
        dll = self._dll
        L = self._L
        dll.lua_settop(L, 0)
        dll.lua_getfield(L, LUA_GLOBALSINDEX, fn_name.encode("utf-8"))
        nargs = 0
        if arg is not None:
            encoded = arg.encode("utf-8")
            dll.lua_pushlstring(L, encoded, len(encoded))
            nargs = 1
        rc = dll.lua_pcall(L, nargs, 1, 0)
        raw_str = self._pop_string()
        if rc != 0:
            raise PoBRuntimeError(f"Lua error in {fn_name}: {raw_str}")
        return json.loads(raw_str)

    def extract_game_data(self, cache_dir: Path = CACHE_DIR) -> dict[str, Any]:
        cache_dir.mkdir(parents=True, exist_ok=True)
        res = self._call_json("ENGINE_EXTRACT_DATA", str(cache_dir).replace("\\", "/"))
        if not res.get("ok"):
            raise PoBRuntimeError(f"Data extraction failed: {res.get('error')}")
        return res

    def evaluate_spec(
        self,
        spec: dict[str, Any],
        *,
        witness_group_indices: list[int] | tuple[int, ...] | None = None,
    ) -> EvaluationResult:
        witness_indices = _normalize_witness_indices(witness_group_indices)
        payload = spec
        if witness_indices:
            payload = dict(spec)
            payload["includeGroupWitness"] = True
            payload["witnessGroupIndices"] = witness_indices
        raw = self._call_json("ENGINE_EVAL_SPEC", json.dumps(payload))
        return EvaluationResult.from_raw(raw)

    def evaluate_tree_fast(
        self,
        class_id: int,
        ascendancy_id: int,
        nodes: list[int],
        attribute_choices: dict[str, int] | None = None,
        weapon_sets: dict[str, int] | None = None,
        active_weapon_set: int | None = None,
        include_exports: bool = False,
        export_name: str | None = None,
        include_group_witness: bool = False,
        witness_group_indices: list[int] | tuple[int, ...] | None = None,
    ) -> EvaluationResult:
        payload: dict[str, Any] = {
            "classId": class_id,
            "ascendancyId": ascendancy_id,
            "nodes": nodes,
            "attributeChoices": attribute_choices or {},
        }
        if weapon_sets is not None:
            payload["weaponSets"] = weapon_sets
        if active_weapon_set is not None:
            payload["activeWeaponSet"] = active_weapon_set
        witness_indices = _normalize_witness_indices(witness_group_indices)
        if include_group_witness or witness_indices:
            payload["includeGroupWitness"] = True
            if witness_indices:
                payload["witnessGroupIndices"] = witness_indices
        if include_exports:
            payload["includeExports"] = True
            if export_name:
                payload["exportName"] = export_name
        raw = self._call_json("ENGINE_EVAL_TREE_FAST", json.dumps(payload))
        return EvaluationResult.from_raw(raw)

    def _call_raw_str(self, fn_name: str, arg: str) -> str:
        assert self._dll is not None and self._L is not None
        dll = self._dll
        L = self._L
        dll.lua_settop(L, 0)
        dll.lua_getfield(L, LUA_GLOBALSINDEX, fn_name.encode("utf-8"))
        encoded = arg.encode("ascii")
        dll.lua_pushlstring(L, encoded, len(encoded))
        rc = dll.lua_pcall(L, 1, 1, 0)
        raw_str = self._pop_string()
        if rc != 0:
            raise PoBRuntimeError(f"Lua error in {fn_name}: {raw_str}")
        return raw_str

    def evaluate_tree_fast_ffi(
        self,
        class_id: int | None,
        ascendancy_id: int | None,
        nodes: list[int],
        attribute_choices: dict[str, int] | None = None,
        weapon_sets: dict[str, int] | None = None,
        active_weapon_set: int | None = None,
    ) -> TreeFfiOut:
        """Evaluate a passive tree swap via zero-JSON LuaJIT C-FFI, falling back to JSON seamlessly."""
        if (
            self._ffi_enabled
            and not self._use_wasm
            and self._dll is not None
            and self._L is not None
        ):
            self._open_strikes()
            self._set_curse_share()
            try:
                node_vals = [int(n) for n in nodes]
                n_nodes = len(node_vals)
                nodes_buf = (ctypes.c_int32 * n_nodes)(*node_vals) if n_nodes else None

                attr_flat: list[int] = []
                if attribute_choices:
                    for k, v in attribute_choices.items():
                        attr_flat.append(int(k))
                        attr_flat.append(int(v))
                n_attr = len(attr_flat) // 2
                attr_buf = (ctypes.c_int32 * len(attr_flat))(*attr_flat) if n_attr else None

                ws_flat: list[int] = []
                if weapon_sets:
                    for k, v in weapon_sets.items():
                        ws_flat.append(int(k))
                        ws_flat.append(int(v))
                n_ws = len(ws_flat) // 2
                ws_buf = (ctypes.c_int32 * len(ws_flat))(*ws_flat) if n_ws else None

                out = TreeFfiOut()
                req = _TreeFfiReq(
                    class_id=-1 if class_id is None else int(class_id),
                    ascendancy_id=-1 if ascendancy_id is None else int(ascendancy_id),
                    active_weapon_set=-1 if active_weapon_set is None else int(active_weapon_set),
                    node_count=n_nodes,
                    nodes=nodes_buf,
                    attr_count=n_attr,
                    ws_count=n_ws,
                    attr_pairs=attr_buf,
                    ws_pairs=ws_buf,
                    out=ctypes.pointer(out),
                )
                addr = ctypes.addressof(req)
                status = self._call_raw_str("ENGINE_EVAL_TREE_FAST_FFI", f"{addr >> 32}:{addr & 0xFFFFFFFF}")
                if status == "1" and out.ok == 1:
                    return out
                if status == "no_ffi":
                    self._ffi_enabled = False
            except Exception:
                pass

        ev = self.evaluate_tree_fast(
            class_id=0 if class_id is None else class_id,
            ascendancy_id=0 if ascendancy_id is None else ascendancy_id,
            nodes=nodes,
            attribute_choices=attribute_choices,
            weapon_sets=weapon_sets,
            active_weapon_set=active_weapon_set,
        )
        return TreeFfiOut.from_evaluation(ev)

    def export_moddb_snapshot(
        self,
        include_nodes: list[int] | str | None = None,
        include_candidate_mod_lines: list[str] | None = None,
        use_calculator_env: bool = False,
    ) -> dict[str, Any]:
        """Export a read-only ModDB snapshot for the optional Rust incremental delta engine."""
        payload: dict[str, Any] = {}
        if include_nodes is not None:
            payload["includeNodes"] = (
                "all" if include_nodes == "all" else [int(n) for n in include_nodes]
            )
        if include_candidate_mod_lines is not None:
            payload["includeCandidateModLines"] = [str(m) for m in include_candidate_mod_lines]
        if use_calculator_env:
            payload["useCalculatorEnv"] = True
        return self._call_json("ENGINE_EXPORT_MODDB_SNAPSHOT", json.dumps(payload))

    def evaluate_skills_fast(
        self,
        skills: list[dict[str, Any]],
        main_socket_group: int = 1,
        config: dict[str, Any] | None = None,
        include_group_witness: bool = False,
        include_exports: bool = False,
        witness_group_indices: list[int] | tuple[int, ...] | None = None,
    ) -> EvaluationResult:
        """Fast skill/support/spirit swap on the already-loaded PoB2 build (skips item & tree re-parsing!)."""
        payload: dict[str, Any] = {
            "skills": skills,
            "mainSocketGroup": main_socket_group,
        }
        if config is not None:
            payload["config"] = config
        witness_indices = _normalize_witness_indices(witness_group_indices)
        if include_group_witness or witness_indices:
            payload["includeGroupWitness"] = True
            if witness_indices:
                payload["witnessGroupIndices"] = witness_indices
        if include_exports:
            payload["includeExports"] = True
        raw = self._call_json("ENGINE_EVAL_SKILLS_FAST", json.dumps(payload))
        return EvaluationResult.from_raw(raw)

    def export_xml_fast(
        self,
        *,
        export_name: str | None = None,
        include_poe2_json: bool = False,
    ) -> tuple[str, str]:
        """Serialize XML (and optionally PoE2 JSON) directly from the loaded build without re-running BuildOutput.

        Returns ``(pob_xml, poe2_build_json)`` or ``("", "")`` when the bridge does not expose
        ``ENGINE_EXPORT_XML`` so callers can fall back seamlessly.
        """
        if self._has_export_xml_fast is False:
            return "", ""
        payload: dict[str, Any] = {
            "includePoe2BuildJson": bool(include_poe2_json),
            "includePoe2Json": bool(include_poe2_json),
        }
        if export_name:
            payload["exportName"] = str(export_name)
        try:
            res = self._call_json("ENGINE_EXPORT_XML", json.dumps(payload))
        except PoBRuntimeError as exc:
            msg = str(exc).lower()
            if "nil" in msg or "not a function" in msg or "undefined" in msg:
                self._has_export_xml_fast = False
            return "", ""
        if not isinstance(res, dict) or not res.get("ok"):
            return "", ""
        self._has_export_xml_fast = True
        pob_xml = str(res.get("pobXml") or res.get("xml") or "")
        poe2_json = str(res.get("poe2BuildJson") or "")
        return pob_xml, poe2_json

    def evaluate_group_gems_fast(
        self,
        group_index: int,
        gems: list[dict[str, Any]],
        main_skill_name: str | None = None,
    ) -> EvaluationResult:
        """In-place gem/support swap for a single socket group without touching any other socket groups."""
        payload: dict[str, Any] = {
            "replaceGroupIndex": int(group_index),
            "replaceGroupGems": gems,
        }
        if main_skill_name:
            payload["replaceMainSkillName"] = str(main_skill_name)
        raw = self._call_json("ENGINE_EVAL_SKILLS_FAST", json.dumps(payload))
        return EvaluationResult.from_raw(raw)

    def witness_groups(self) -> list[GroupWitness]:
        """Witness per-group PoB2 outputs (ownDPS, freeze/electrocute/pin buildup, shock/ignite/poison/bleed) on the loaded build."""
        raw = self._call_json("ENGINE_WITNESS_GROUPS")
        if not raw.get("ok"):
            return []
        return [GroupWitness.from_dict(w) for w in (raw.get("groupWitnesses") or []) if isinstance(w, dict)]

    def score_passive_nodes(
        self,
        node_ids: list[int] | None = None,
        jewel_raw: str | None = None,
        include_allocated: bool = True,
        include_keystones: bool = False,
        use_full_dps: bool | None = None,
        fast: bool = True,
    ) -> dict[str, Any]:
        """Compute exact marginal PoB2 delta vectors for passive nodes via native GetMiscCalculator().

        Returns ``{"ok": True, "elapsedMs": int, "uniqueModKeys": int, "scoredCount": int,
        "scores": {str(node_id): [dLogDps, dLogEhp, dLogPhysMax, dLogEleMax, dSpirit, dManaRegen]}}``.
        """
        payload: dict[str, Any] = {
            "includeAllocated": include_allocated,
            "includeKeystones": include_keystones,
            "fast": bool(fast),
        }
        if node_ids:
            payload["nodeIds"] = [int(n) for n in node_ids]
        if jewel_raw:
            payload["jewelRaw"] = jewel_raw
        if use_full_dps is not None:
            payload["useFullDps"] = bool(use_full_dps)
        return self._call_json("ENGINE_SCORE_NODES", json.dumps(payload))

    def score_candidate_mods(
        self,
        mod_lines: list[str],
        use_full_dps: bool | None = None,
        fast: bool = True,
    ) -> dict[str, Any]:
        """Compute exact marginal PoB2 delta vectors for candidate item mod lines via GetMiscCalculator()."""
        payload: dict[str, Any] = {
            "modLines": [str(m) for m in mod_lines if str(m).strip()],
            "fast": bool(fast),
        }
        if use_full_dps is not None:
            payload["useFullDps"] = bool(use_full_dps)
        return self._call_json("ENGINE_SCORE_MODS", json.dumps(payload))

    def get_radius_map(self) -> dict[str, Any]:
        """Return PoB2's exact precomputed spatial jewel radius notable maps for sockets & keystones."""
        return self._call_json("ENGINE_GET_RADIUS_MAP", "{}")

    def evaluate_hit_tests(self, hit_tests: list[dict[str, Any]]) -> dict[str, Any]:
        """Evaluate multi-component single-hit tests via PoB2's native CalcDefence without mutating build state."""
        return self._call_json("ENGINE_EVAL_HIT_TESTS", json.dumps({"hitTests": hit_tests}))

    def probe_skill_profile(
        self,
        spec: dict[str, Any] | None = None,
        socket_group_index: int = 1,
    ) -> dict[str, Any]:
        """Sweep all `statSet x skillPart` combinations in Lua and return live damage shares & flags."""
        payload: dict[str, Any] = {"socketGroupIndex": int(socket_group_index)}
        if spec is not None:
            payload["spec"] = spec
        return self._call_json("ENGINE_PROBE_SKILL_PROFILE", json.dumps(payload))

    def score_items(
        self,
        candidates: list[dict[str, Any]],
        use_full_dps: bool | None = None,
        fast: bool = True,
        force_full: bool = False,
    ) -> dict[str, Any]:
        """Batch-score weapon bases or uniques on the currently loaded PoB2 build in a single Lua call."""
        payload: dict[str, Any] = {
            "candidates": candidates,
            "fast": bool(fast),
            "forceFull": bool(force_full),
        }
        if use_full_dps is not None:
            payload["useFullDps"] = bool(use_full_dps)
        return self._call_json("ENGINE_SCORE_ITEMS", json.dumps(payload))

    def score_supports(
        self,
        candidate_ids: list[str] | None = None,
        socket_group_index: int = 1,
        support_level: int = 1,
        support_quality: int = 0,
    ) -> dict[str, Any]:
        """Batch-score legal support gems on `socket_group_index` in a single Lua call."""
        payload: dict[str, Any] = {
            "socketGroupIndex": int(socket_group_index),
            "candidateIds": [str(c) for c in (candidate_ids or ()) if str(c).strip()],
            "supportLevel": int(support_level),
            "supportQuality": int(support_quality),
        }
        return self._call_json("ENGINE_SCORE_SUPPORTS", json.dumps(payload))

    def rank_captured_minions(
        self,
        candidate_ids: list[str],
        *,
        is_beast: bool = False,
        socket_group_index: int = 1,
        max_count_cap: int = 16,
        strip_supports: bool = True,
    ) -> dict[str, Any]:
        """Batch-evaluate bindable Spectres or Beasts in LuaJIT at exact Spirit-legal counts."""
        payload: dict[str, Any] = {
            "socketGroupIndex": int(socket_group_index),
            "candidateIds": [str(c) for c in candidate_ids if str(c).strip()],
            "isBeast": bool(is_beast),
            "maxCountCap": int(max_count_cap),
            "stripSupports": bool(strip_supports),
        }
        return self._call_json("ENGINE_RANK_CAPTURED_MINIONS", json.dumps(payload))

    def evaluate_xml(self, xml_text: str) -> EvaluationResult:
        raw = self._call_json("ENGINE_EVAL_XML", xml_text)
        return EvaluationResult.from_raw(raw)

    def skill_output(self) -> dict[str, Any]:
        """Numeric PoB output plus effective timers and the current disable reason."""
        return self._call_json("ENGINE_SKILL_OUTPUT")

    def explosion_rule(self, node_id: int) -> dict[str, Any] | None:
        """Measure one unambiguous on-kill source independently of corpse skill data."""
        return self._call_json("ENGINE_EXPLOSION_RULE", str(node_id)).get("rule")

    def skill_instances(self) -> list[dict[str, Any]]:
        """Read active skill stat sets and linked effects after a successful evaluation."""
        result = self._call_json("ENGINE_SKILL_INSTANCES")
        if not result.get("ok"):
            raise PoBRuntimeError(result.get("error", "Could not read active skills"))
        return result["instances"]

    def inspect_xml(self, xml_text: str, include_group_witness: bool = True) -> dict[str, Any]:
        """Evaluate AND deeply introspect any PoB2 XML (slots, skills, keystones, config, multipliers)."""
        if include_group_witness:
            return self._call_json("ENGINE_INSPECT_XML", xml_text)
        return self._call_json(
            "ENGINE_INSPECT_XML",
            json.dumps({"xml": xml_text, "includeGroupWitness": False}),
        )

    def close(self) -> None:
        if self._dll is not None and self._L is not None:
            self._dll.lua_close(self._L)
            self._L = None


# Process-local singleton for ProcessPoolExecutor workers
_PROCESS_WORKER: PoBWorker | None = None


def _get_process_worker() -> PoBWorker:
    global _PROCESS_WORKER
    if _PROCESS_WORKER is None:
        _PROCESS_WORKER = PoBWorker()
    return _PROCESS_WORKER


def _worker_eval_spec(spec: dict[str, Any]) -> EvaluationResult:
    return _get_process_worker().evaluate_spec(spec)


class PoBWorkerPool:
    """Parallel pool of warm PoB2 LuaJIT workers across CPU cores."""

    def __init__(self, max_workers: int | None = None) -> None:
        cpu = os.cpu_count() or 2
        self.max_workers = max_workers or max(1, min(4, cpu // 2))
        self._executor: ProcessPoolExecutor | None = None
        self._single: PoBWorker | None = None

    def __enter__(self) -> "PoBWorkerPool":
        if self.max_workers <= 1:
            self._single = PoBWorker()
        else:
            self._executor = ProcessPoolExecutor(max_workers=self.max_workers)
        return self

    def __exit__(self, *args: Any) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=True)
            self._executor = None
        if self._single is not None:
            self._single.close()
            self._single = None

    def terminate(self) -> None:
        """Immediately cancel queued work and terminate active worker processes."""
        if self._executor is not None:
            ex = self._executor
            self._executor = None
            try:
                ex.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
            for proc in list((getattr(ex, "_processes", None) or {}).values()):
                try:
                    proc.terminate()
                except Exception:
                    pass
        if self._single is not None:
            try:
                self._single.close()
            except Exception:
                pass
            self._single = None

    def evaluate_one(self, spec: dict[str, Any]) -> EvaluationResult:
        if self._single is not None:
            return self._single.evaluate_spec(spec)
        assert self._executor is not None
        return self._executor.submit(_worker_eval_spec, spec).result()

    def evaluate_batch(self, specs: list[dict[str, Any]]) -> list[EvaluationResult]:
        if not specs:
            return []
        if self._single is not None or len(specs) == 1:
            if self._single is not None:
                return [self._single.evaluate_spec(s) for s in specs]
            assert self._executor is not None
            return [self._executor.submit(_worker_eval_spec, specs[0]).result()]
        assert self._executor is not None
        return list(self._executor.map(_worker_eval_spec, specs))

    def submit(self, fn: Callable[[T], R], item: T) -> Any:
        """Submit a single task to the underlying ProcessPoolExecutor (for rolling continuous queues)."""
        assert self._executor is not None
        return self._executor.submit(fn, item)

    def map_as_completed(
        self,
        fn: Callable[[T], R],
        items: list[T],
    ) -> Iterator[R]:
        """Run a top-level picklable worker function across the pool and yield results as each finishes."""
        if not items:
            return
        if self._executor is None:
            for item in items:
                yield fn(item)
            return
        futures = [self._executor.submit(fn, item) for item in items]
        for fut in as_completed(futures):
            yield fut.result()
