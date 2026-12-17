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
from dataclasses import dataclass, field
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
    deflect_effect: float = 40.0
    spell_block_chance: float = 0.0
    es_regen: float = 0.0
    life_leech_rate: float = 0.0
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
    projectile_count: float = 1.0
    chain_count: float = 0.0
    pierce_count: float = 0.0
    fork_count: float = 0.0
    active_buffs: list[str] = field(default_factory=list)
    shock_chance: float = 0.0
    ignite_chance: float = 0.0
    ignite_chance_per_hit: float = 0.0
    freeze_chance: float = 0.0
    freeze_buildup_avg: float = 0.0
    electrocute_buildup_avg: float = 0.0
    pin_buildup_avg: float = 0.0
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
    chaos_immune: bool = False
    mind_over_matter_pct: float = 0.0
    mana_unreserved: float = 0.0
    blood_magic: bool = False
    life_cost: float = 0.0
    mana_per_second_cost: float = 0.0
    life_per_second_cost: float = 0.0
    life_recharge: float = 0.0
    es_recharge_applies_to_es: bool = True
    es_recharge_applies_to_life: bool = False
    self_ignite_on_crit: bool = False
    es_sacrifice_pct_on_cast: float = 0.0
    has_infernal_flame: bool = False
    eternal_life: bool = False
    can_aggravate_bleed: bool = False
    strikes_deal_splash: bool = False
    resonance_keystone: bool = False
    allocated_asc_notables: list[str] = field(default_factory=list)
    active_totem_limit: float = 0.0
    bleed_dps: float = 0.0
    ignite_dps: float = 0.0
    poison_dps: float = 0.0
    impale_dps: float = 0.0
    physical_dps: float = 0.0
    fire_dps: float = 0.0
    cold_dps: float = 0.0
    lightning_dps: float = 0.0
    chaos_dps: float = 0.0
    skill_flags: dict[str, bool] = field(default_factory=dict)
    bolt_count: float = 0.0
    average_burst_hits: float = 0.0
    firing_rate: float = 0.0
    reload_time: float = 0.0
    effective_reload_time: float = 0.0
    maximum_rage: float = 30.0
    can_apply_fire_exposure: bool = False
    can_apply_cold_exposure: bool = False
    can_apply_lightning_exposure: bool = False
    can_apply_critical_weakness: bool = False
    can_corrode: bool = False
    have_companion: bool = False
    can_have_tailwind: bool = False
    can_blind: bool = False
    can_maim: bool = False
    can_impale: bool = False
    can_intimidate: bool = False
    cannot_apply_curses: bool = False
    poison_stacks_max: float = 0.0
    skill_trigger_rate: float = 0.0
    allocated_keystones: list[str] = field(default_factory=list)
    disabled_item_slots: list[str] = field(default_factory=list)
    has_equipped_weapon: bool = True
    equipped_weapon1_type: str = ""
    equipped_weapon2_type: str = ""
    hollow_palm_active: bool = False
    cold_cannot_freeze: bool = False
    lightning_can_freeze: bool = False
    fire_can_shock: bool = False
    cold_can_ignite: bool = False
    cannot_freeze: bool = False
    cannot_shock: bool = False
    cannot_ignite: bool = False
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

    def effective_mana_drain_per_sec(self, eff_cast_rate: float | None = None, xbow_clip: float = 1.0) -> float:
        """Active mana drain/sec across per-use (`mana_cost`), burst skills (`average_burst_hits`), and channelling (`mana_per_second_cost`)."""
        rate = max(0.2, self.speed if eff_cast_rate is None else float(eff_cast_rate))
        hits_per_use = max(1.0, float(xbow_clip), float(self.average_burst_hits or 0.0))
        per_use = (max(0.0, self.mana_cost) / hits_per_use) * rate
        mps = max(0.0, self.mana_per_second_cost)
        if self.mana_cost > 0.0 and hits_per_use > 1.0:
            mps = mps / hits_per_use
        ch_duty = 0.68 if (self.mana_cost <= 0.0 and mps > 0.0) else 1.0
        return max(per_use, mps * ch_duty)

    def effective_life_drain_per_sec(self, eff_cast_rate: float | None = None, xbow_clip: float = 1.0) -> float:
        """Active life-cost drain/sec across per-use (`life_cost`), burst skills (`average_burst_hits`), channelling (`life_per_second_cost`), and Blood Magic."""
        rate = max(0.2, self.speed if eff_cast_rate is None else float(eff_cast_rate))
        hits_per_use = max(1.0, float(xbow_clip), float(self.average_burst_hits or 0.0))
        per_use = (max(0.0, self.life_cost) / hits_per_use) * rate
        lps = max(0.0, self.life_per_second_cost)
        if self.life_cost > 0.0 and hits_per_use > 1.0:
            lps = lps / hits_per_use
        ch_duty = 0.68 if (self.life_cost <= 0.0 and lps > 0.0) else 1.0
        bm_drain = self.effective_mana_drain_per_sec(rate, xbow_clip) if self.blood_magic else 0.0
        return max(per_use, lps * ch_duty) + bm_drain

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
            speed=float(d.get("speed", 0.0)),
            crit_chance=float(d.get("critChance", 0.0)),
            crit_multiplier=float(d.get("critMultiplier", 0.0)),
            hit_chance=float(d.get("hitChance", 0.0)),
            mana_cost=float(d.get("manaCost", 0.0)),
            life=float(d.get("life", 0.0)),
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
            deflect_effect=float(d.get("deflectEffect", 40.0) or 40.0),
            spell_block_chance=float(d.get("spellBlockChance", 0.0)),
            es_regen=float(d.get("esRegen", 0.0)),
            life_leech_rate=float(d.get("lifeLeechRate", 0.0)),
            mana_leech_rate=float(d.get("manaLeechRate", 0.0)),
            es_leech_rate=float(d.get("esLeechRate", 0.0)),
            life_on_hit_rate=float(d.get("lifeOnHitRate", 0.0)),
            mana_on_hit_rate=float(d.get("manaOnHitRate", 0.0)),
            life_on_kill=float(d.get("lifeOnKill", 0.0)),
            es_on_kill=float(d.get("esOnKill", 0.0)),
            mana_on_kill=float(d.get("manaOnKill", 0.0)),
            es_recharge_rate=float(d.get("esRechargeRate", 0.0)),
            es_recharge_delay=float(d.get("esRechargeDelay", 4.0) or 4.0),
            area_of_effect_mod=float(d.get("areaOfEffectMod", 1.0) or 1.0),
            projectile_count=max(1.0, float(d.get("projectileCount", 1.0) or 1.0)),
            chain_count=max(0.0, float(d.get("chainCount", 0.0) or 0.0)),
            pierce_count=max(0.0, float(d.get("pierceCount", 0.0) or 0.0)),
            fork_count=max(0.0, float(d.get("forkCount", 0.0) or 0.0)),
            active_buffs=[str(b) for b in buffs],
            shock_chance=float(d.get("shockChance", 0.0)),
            ignite_chance=float(d.get("igniteChance", d.get("igniteChancePerHit", 0.0))),
            ignite_chance_per_hit=float(d.get("igniteChancePerHit", d.get("igniteChance", 0.0))),
            freeze_chance=float(d.get("freezeBuildupAvg", d.get("freezeChance", 0.0))),
            freeze_buildup_avg=float(d.get("freezeBuildupAvg", d.get("freezeChance", 0.0))),
            electrocute_buildup_avg=float(d.get("electrocuteBuildupAvg", 0.0)),
            pin_buildup_avg=float(d.get("pinBuildupAvg", 0.0)),
            damage_taken_on_block=max(0.0, min(100.0, float(d.get("damageTakenOnBlock", 0.0) or 0.0))),
            armour_applies_to_ele_pct=max(0.0, float(d.get("armourAppliesToElePct", 0.0) or 0.0)),
            eternal_youth=bool(d.get("eternalYouth", d.get("esRechargeAppliesToLife", False))),
            bleed_chance=float(d.get("bleedChance", 0.0)),
            poison_chance=float(d.get("poisonChance", 0.0)),
            can_gain_rage=bool(d.get("canGainRage", False)),
            can_armour_break=bool(d.get("canArmourBreak", False)),
            can_wither=bool(d.get("canWither", False)),
            additional_ring_slot=bool(d.get("additionalRingSlot", False)),
            socket_runes_on_character=bool(d.get("socketRunesOnCharacter", False)),
            stagger_delay_pct=max(0.0, min(80.0, float(d.get("staggerDelayPct", 0.0) or 0.0))),
            stagger_delay_seconds=max(0.0, float(d.get("staggerDelaySeconds", 0.0) or 0.0)),
            stagger_is_dot=bool(d.get("staggerIsDot", False)),
            cannot_dodge_roll=bool(d.get("cannotDodgeRoll", False)),
            no_life_flask_recovery=bool(d.get("noLifeFlaskRecovery", False)),
            chaos_immune=bool(d.get("chaosImmune", False)),
            mind_over_matter_pct=max(0.0, min(100.0, float(d.get("mindOverMatterPct", 0.0) or 0.0))),
            mana_unreserved=max(0.0, float(d.get("manaUnreserved", 0.0) or 0.0)),
            blood_magic=bool(d.get("bloodMagic", False)),
            life_cost=max(0.0, float(d.get("lifeCost", 0.0) or 0.0)),
            mana_per_second_cost=max(0.0, float(d.get("manaPerSecondCost", 0.0) or 0.0)),
            life_per_second_cost=max(0.0, float(d.get("lifePerSecondCost", 0.0) or 0.0)),
            life_recharge=max(0.0, float(d.get("lifeRecharge", 0.0) or 0.0)),
            es_recharge_applies_to_es=bool(d.get("esRechargeAppliesToEs", True)),
            es_recharge_applies_to_life=bool(d.get("esRechargeAppliesToLife", False)),
            self_ignite_on_crit=bool(d.get("selfIgniteOnCrit", False)),
            es_sacrifice_pct_on_cast=max(0.0, min(50.0, float(d.get("esSacrificePctOnCast", 0.0) or 0.0))),
            has_infernal_flame=bool(d.get("hasInfernalFlame", False)),
            eternal_life=bool(d.get("eternalLife", False)),
            can_aggravate_bleed=bool(d.get("canAggravateBleed", False)),
            strikes_deal_splash=bool(d.get("strikesDealSplash", False)),
            resonance_keystone=bool(d.get("resonanceKeystone", False)),
            allocated_asc_notables=[str(x) for x in (d.get("allocatedAscNotables") or [])],
            active_totem_limit=max(0.0, float(d.get("activeTotemLimit", 0.0) or 0.0)),
            bleed_dps=max(0.0, float(d.get("bleedDPS", 0.0) or 0.0)),
            ignite_dps=max(0.0, float(d.get("igniteDPS", 0.0) or 0.0)),
            poison_dps=max(0.0, float(d.get("poisonDPS", 0.0) or 0.0)),
            impale_dps=max(0.0, float(d.get("impaleDPS", 0.0) or 0.0)),
            physical_dps=max(0.0, float(d.get("physicalDPS", 0.0) or 0.0)),
            fire_dps=max(0.0, float(d.get("fireDPS", 0.0) or 0.0)),
            cold_dps=max(0.0, float(d.get("coldDPS", 0.0) or 0.0)),
            lightning_dps=max(0.0, float(d.get("lightningDPS", 0.0) or 0.0)),
            chaos_dps=max(0.0, float(d.get("chaosDPS", 0.0) or 0.0)),
            skill_flags={str(k): bool(v) for k, v in (d.get("skillFlags") or {}).items()},
            bolt_count=max(0.0, float(d.get("boltCount", 0.0) or 0.0)),
            average_burst_hits=max(0.0, float(d.get("averageBurstHits", 0.0) or 0.0)),
            firing_rate=max(0.0, float(d.get("firingRate", 0.0) or 0.0)),
            reload_time=max(0.0, float(d.get("reloadTime", 0.0) or 0.0)),
            effective_reload_time=max(0.0, float(d.get("effectiveReloadTime", 0.0) or 0.0)),
            maximum_rage=max(30.0, float(d.get("maximumRage", 30.0) or 30.0)),
            can_apply_fire_exposure=bool(d.get("canApplyFireExposure", False)),
            can_apply_cold_exposure=bool(d.get("canApplyColdExposure", False)),
            can_apply_lightning_exposure=bool(d.get("canApplyLightningExposure", False)),
            can_apply_critical_weakness=bool(d.get("canApplyCriticalWeakness", False)),
            can_corrode=bool(d.get("canCorrode", False)),
            have_companion=bool(d.get("haveCompanion", False)),
            can_have_tailwind=bool(d.get("canHaveTailwind", False)),
            can_blind=bool(d.get("canBlind", False)),
            can_maim=bool(d.get("canMaim", False)),
            can_impale=bool(d.get("canImpale", False)),
            can_intimidate=bool(d.get("canIntimidate", False)),
            cannot_apply_curses=bool(d.get("cannotApplyCurses", False)),
            poison_stacks_max=max(0.0, float(d.get("poisonStacksMax", 0.0) or 0.0)),
            skill_trigger_rate=max(0.0, float(d.get("skillTriggerRate", 0.0) or 0.0)),
            allocated_keystones=[str(x) for x in (d.get("allocatedKeystones") or [])],
            disabled_item_slots=[str(x) for x in (d.get("disabledItemSlots") or [])],
            has_equipped_weapon=bool(d.get("hasEquippedWeapon", True)),
            equipped_weapon1_type=str(d.get("equippedWeapon1Type", "") or ""),
            equipped_weapon2_type=str(d.get("equippedWeapon2Type", "") or ""),
            hollow_palm_active=bool(d.get("hollowPalmActive", False)),
            cold_cannot_freeze=bool(d.get("coldCannotFreeze", False)),
            lightning_can_freeze=bool(d.get("lightningCanFreeze", False)),
            fire_can_shock=bool(d.get("fireCanShock", False)),
            cold_can_ignite=bool(d.get("coldCanIgnite", False)),
            cannot_freeze=bool(d.get("cannotFreeze", False)),
            cannot_shock=bool(d.get("cannotShock", False)),
            cannot_ignite=bool(d.get("cannotIgnite", False)),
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
        )


@dataclass
class GroupWitness:
    """PoB2-witnessed output of an individual active/primer/utility socket group."""

    index: int
    label: str
    gem_name: str
    gem_id: str = ""
    gems: list[str] = field(default_factory=list)
    own_dps: float = 0.0
    average_damage: float = 0.0
    freeze_buildup_avg: float = 0.0
    freeze_buildup_per_use: float = 0.0
    electrocute_buildup_avg: float = 0.0
    electrocute_buildup_per_use: float = 0.0
    pin_buildup_avg: float = 0.0
    pin_buildup_per_use: float = 0.0
    shock_chance: float = 0.0
    ignite_chance: float = 0.0
    bleed_chance: float = 0.0
    poison_chance: float = 0.0
    crit_chance: float = 0.0
    speed: float = 0.0
    firing_rate: float = 0.0
    reload_time: float = 0.0
    bolt_count: float = 0.0
    mana_cost: float = 0.0
    life_cost: float = 0.0
    mana_per_second_cost: float = 0.0
    life_per_second_cost: float = 0.0
    projectile_count: float = 1.0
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

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "GroupWitness":
        return cls(
            index=int(d.get("index", 1) or 1),
            label=str(d.get("label", "") or ""),
            gem_name=str(d.get("gemName", "") or ""),
            gem_id=str(d.get("gemId", "") or ""),
            gems=[str(x) for x in (d.get("gems") or [])],
            own_dps=max(0.0, float(d.get("ownDPS", 0.0) or 0.0)),
            average_damage=max(0.0, float(d.get("averageDamage", 0.0) or 0.0)),
            freeze_buildup_avg=max(0.0, float(d.get("freezeBuildupAvg", 0.0) or 0.0)),
            freeze_buildup_per_use=max(0.0, float(d.get("freezeBuildupPerUse", 0.0) or 0.0)),
            electrocute_buildup_avg=max(0.0, float(d.get("electrocuteBuildupAvg", 0.0) or 0.0)),
            electrocute_buildup_per_use=max(0.0, float(d.get("electrocuteBuildupPerUse", 0.0) or 0.0)),
            pin_buildup_avg=max(0.0, float(d.get("pinBuildupAvg", 0.0) or 0.0)),
            pin_buildup_per_use=max(0.0, float(d.get("pinBuildupPerUse", 0.0) or 0.0)),
            shock_chance=max(0.0, float(d.get("shockChance", 0.0) or 0.0)),
            ignite_chance=max(0.0, float(d.get("igniteChance", 0.0) or 0.0)),
            bleed_chance=max(0.0, float(d.get("bleedChance", 0.0) or 0.0)),
            poison_chance=max(0.0, float(d.get("poisonChance", 0.0) or 0.0)),
            crit_chance=max(0.0, float(d.get("critChance", 0.0) or 0.0)),
            speed=max(0.0, float(d.get("speed", 0.0) or 0.0)),
            firing_rate=max(0.0, float(d.get("firingRate", 0.0) or 0.0)),
            reload_time=max(0.0, float(d.get("reloadTime", 0.0) or 0.0)),
            bolt_count=max(0.0, float(d.get("boltCount", 0.0) or 0.0)),
            mana_cost=max(0.0, float(d.get("manaCost", 0.0) or 0.0)),
            life_cost=max(0.0, float(d.get("lifeCost", 0.0) or 0.0)),
            mana_per_second_cost=max(0.0, float(d.get("manaPerSecondCost", 0.0) or 0.0)),
            life_per_second_cost=max(0.0, float(d.get("lifePerSecondCost", 0.0) or 0.0)),
            projectile_count=max(1.0, float(d.get("projectileCount", 1.0) or 1.0)),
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
        return cls(
            ok=True,
            character_level=int(raw.get("characterLevel", 1)),
            class_name=str(raw.get("className", "")),
            ascendancy_name=str(raw.get("ascendancyName", "None")),
            main_skill_name=str(raw.get("mainSkillName", "")),
            used_passives=int(raw.get("usedPassives", 0)),
            used_ascendancy=int(raw.get("usedAscendancy", 0)),
            stats=BuildStats.from_dict(raw.get("stats", {})),
            weapon_set1_used=int(raw.get("weaponSet1Used", 0)),
            weapon_set2_used=int(raw.get("weaponSet2Used", 0)),
            active_weapon_set=int(raw.get("activeWeaponSet", 1)),
            pob_xml=raw.get("pobXml"),
            poe2_build_json=raw.get("poe2BuildJson"),
            group_witnesses=[GroupWitness.from_dict(w) for w in (raw.get("groupWitnesses") or []) if isinstance(w, dict)],
        )


def find_luajit_library(pob_runtime: Path = POB_RUNTIME) -> Path:
    """Locate the LuaJIT 2.1 shared library for the current platform.

    Windows uses PoB2's bundled ``lua51.dll``. Elsewhere that DLL can't be loaded, so the
    system LuaJIT (``libluajit-5.1.so`` / ``.dylib``) is used; override with ``POE2_LUAJIT``.
    """
    override = os.environ.get("POE2_LUAJIT")
    if override:
        path = Path(override)
        if not path.exists():
            raise PoBRuntimeError(f"POE2_LUAJIT points to a missing file: {path}")
        return path
    if sys.platform == "win32":
        path = pob_runtime / "lua51.dll"
        if not path.exists():
            raise PoBRuntimeError(f"PoB2 runtime lua51.dll not found: {path}")
        return path
    found = ctypes.util.find_library("luajit-5.1")
    if found:
        return Path(found)
    for cand in (
        "/usr/lib/libluajit-5.1.so.2",
        "/usr/lib/x86_64-linux-gnu/libluajit-5.1.so.2",
        "/usr/lib/aarch64-linux-gnu/libluajit-5.1.so.2",
        "/usr/lib64/libluajit-5.1.so.2",
        "/usr/local/lib/libluajit-5.1.so.2",
        "/opt/homebrew/lib/libluajit-5.1.dylib",
        "/usr/local/lib/libluajit-5.1.dylib",
    ):
        if Path(cand).exists():
            return Path(cand)
    raise PoBRuntimeError(
        "LuaJIT 2.1 shared library not found. Install it "
        "(Arch: pacman -S luajit, Debian/Ubuntu: apt install libluajit-5.1-2, macOS: brew install luajit) "
        "or set POE2_LUAJIT to the library path."
    )


LUA_GLOBALSINDEX = -10002

# Optional in-browser WASM bridge callable: `(fn_name: str, arg: str | None) -> str`
_WASM_BRIDGE: Any = None


def register_wasm_bridge(fn: Any) -> None:
    """Register a synchronous JS/WASM Lua bridge for running `PoBWorker` inside Pyodide."""
    global _WASM_BRIDGE
    _WASM_BRIDGE = fn


class PoBWorker:
    """In-process warm Path of Building 2 LuaJIT (or browser WASM) evaluator."""

    def __init__(
        self,
        pob_src: Path = POB_SRC,
        pob_runtime: Path = POB_RUNTIME,
        bridge_path: Path = LUA_BRIDGE_PATH,
    ) -> None:
        self.pob_src = pob_src
        self.pob_runtime = pob_runtime
        self.bridge_path = bridge_path
        self._dll: ctypes.CDLL | None = None
        self._L: int | None = None
        self._dll_dir_handle: Any = None
        self._use_wasm: bool = _WASM_BRIDGE is not None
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
            self._dll_dir_handle = os.add_dll_directory(str(self.pob_runtime))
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

    def _pop_string(self) -> str:
        assert self._dll is not None and self._L is not None
        length = ctypes.c_size_t(0)
        ptr = self._dll.lua_tolstring(self._L, -1, ctypes.byref(length))
        val = ctypes.string_at(ptr, length.value).decode("utf-8", "replace") if ptr else ""
        self._dll.lua_settop(self._L, 0)
        return val

    def _call_json(self, fn_name: str, arg: str | None = None) -> dict[str, Any]:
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

    def evaluate_spec(self, spec: dict[str, Any]) -> EvaluationResult:
        raw = self._call_json("ENGINE_EVAL_SPEC", json.dumps(spec))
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
        if include_exports:
            payload["includeExports"] = True
            if export_name:
                payload["exportName"] = export_name
        raw = self._call_json("ENGINE_EVAL_TREE_FAST", json.dumps(payload))
        return EvaluationResult.from_raw(raw)

    def evaluate_skills_fast(
        self,
        skills: list[dict[str, Any]],
        main_socket_group: int = 1,
        config: dict[str, Any] | None = None,
        include_group_witness: bool = False,
        include_exports: bool = False,
    ) -> EvaluationResult:
        """Fast skill/support/spirit swap on the already-loaded PoB2 build (skips item & tree re-parsing!)."""
        payload: dict[str, Any] = {
            "skills": skills,
            "mainSocketGroup": main_socket_group,
        }
        if config is not None:
            payload["config"] = config
        if include_group_witness:
            payload["includeGroupWitness"] = True
        if include_exports:
            payload["includeExports"] = True
        raw = self._call_json("ENGINE_EVAL_SKILLS_FAST", json.dumps(payload))
        return EvaluationResult.from_raw(raw)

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

    def inspect_xml(self, xml_text: str) -> dict[str, Any]:
        """Evaluate AND deeply introspect any PoB2 XML (slots, skills, keystones, config, multipliers)."""
        return self._call_json("ENGINE_INSPECT_XML", xml_text)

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
