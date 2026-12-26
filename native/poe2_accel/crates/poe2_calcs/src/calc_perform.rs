//! Mirror of PoB2 Preview `src/Modules/CalcPerform.lua`.
//!
//! Orchestrates the full from-scratch PoB2 calculation pipeline in exact order:
//! 1. Attributes (`Str`, `Dex`, `Int`, two-pass loop matching `CalcPerform.lua:480-505`)
//! 2. Requirement check (`ReqStr`, `ReqDex`, `ReqInt`)
//! 3. Pools, inherent attribute bonuses, defences, resists, block/evade/deflect,
//!    damage shift table, hit pools (2x Chaos ES + MoM), `MaximumHitTaken`, `TotalEHP`,
//!    and `LifeRegenRecovery` / `ManaRegenRecovery` / `EnergyShieldRegenRecovery`
//! 4. Spirit reservation state
//! 5. Offence (base + added, conversion/gain, non-inheriting INC/MORE, accuracy/hit,
//!    crit/crit mult, action speed/speed, cooldown, ailments, combined DPS, mana cost)
//! 6. Optional meta-gem energy trigger rate evaluation!

use poe2_moddb::math_nostd::{f64_max, pob_round};
use poe2_moddb::ModType;

use crate::calc_defence::{compute_defence, DefenceOutputs};
use crate::calc_offence::{compute_offence, OffenceOutputs};
use crate::calc_setup::{CalcEnv, ReqCheck, SpiritState};
use crate::calc_tools::calc_mod;
use crate::calc_triggers::{
    calc_meta_gem_trigger, calc_socketed_skill_energy, MetaTriggerInput, MetaTriggerKind,
    MetaTriggerOutput,
};

#[derive(Copy, Clone, Debug, Default)]
pub struct PerformResult {
    pub str_val: f64,
    pub dex_val: f64,
    pub int_val: f64,
    pub req: ReqCheck,
    pub spirit: SpiritState,
    pub defence: DefenceOutputs,
    pub offence: OffenceOutputs,
    pub meta_trigger: Option<MetaTriggerOutput>,
}

/// Mirror of `calcs.perform(env)` — executes in exact PoB2 Preview order!
pub fn perform(env: &mut CalcEnv) -> PerformResult {
    env.reset_scratch();

    // 1. Two-pass Attributes (CalcPerform.lua:480-505)
    let mut str_val = 0.0;
    let mut dex_val = 0.0;
    let mut int_val = 0.0;
    for _ in 0..2 {
        let pv = env.player_view();
        let s = &env.stats;
        let compute_attr = |stat: u16| -> f64 {
            match pv.override_val(stat) {
                Some(ov) => f64_max(pob_round(ov), 0.0),
                None => {
                    let ids = [stat, s.all_attributes];
                    let base = pv.sum_multi(ModType::Base, &ids);
                    f64_max(pob_round(base * calc_mod(&pv, &ids)), 0.0)
                }
            }
        };
        str_val = compute_attr(s.str_stat);
        dex_val = compute_attr(s.dex_stat);
        int_val = compute_attr(s.int_stat);
        let str_id = s.str_stat;
        let dex_id = s.dex_stat;
        let int_id = s.int_stat;
        env.set_player_stat(str_id, str_val);
        env.set_player_stat(dex_id, dex_val);
        env.set_player_stat(int_id, int_val);
    }

    // 2. Attribute requirements
    let req = env.check_requirements(str_val, dex_val, int_val);

    // 3. Pools, Defences, Resists, Block/Evade/Deflect, MaxHit, TotalEHP, Regen Recovery
    let defence = compute_defence(env, str_val, int_val);

    // 4. Spirit reservation bookkeeping
    let spirit = env.compute_spirit(defence.pools.spirit);
    env.last_unreserved_spirit = spirit.unreserved;
    let spirit_stat = env.stats.spirit;
    env.set_player_stat(spirit_stat, defence.pools.spirit);

    // 5. Offence (flat + added, conversion/gain, accuracy, crit, speed, ailments, mana cost)
    let offence = compute_offence(env, dex_val);

    // 6. Optional Meta Gem energy trigger calculation (when configured on active skill)
    let meta_trigger = if env.skill.energy_per_cast_time_ms > 0.0 && env.skill.flags.triggered {
        let max_e = if env.skill.trigger_max_energy > 0.0 {
            env.skill.trigger_max_energy
        } else {
            let added_ct = env
                .skill_view()
                .sum(ModType::Base, env.stats.total_cast_time);
            calc_socketed_skill_energy(env.skill.base_time, added_ct, env.skill.energy_per_cast_time_ms)
        };
        let e_mult = calc_mod(&env.skill_view(), &[env.extra.energy_generated]);
        Some(calc_meta_gem_trigger(&MetaTriggerInput {
            kind: MetaTriggerKind::CastOnCrit,
            max_energy: max_e,
            invocation_capacity: 0.0,
            invocation_cooldown: 0.0,
            base_energy_per_event: 10.0,
            event_rate: offence.speed * (offence.crit_chance * 0.01),
            energy_mult: e_mult,
            source_energy_mult: 1.0,
            keep_excess_energy: false,
            refund_chance_pct: 0.0,
            consume_half_chance_pct: 0.0,
            skill_cooldown: offence.cooldown.cooldown,
            mana_regen_per_sec: defence.mana_regen_recovery,
            skill_mana_cost: offence.mana_cost,
        }))
    } else {
        None
    };

    PerformResult {
        str_val,
        dex_val,
        int_val,
        req,
        spirit,
        defence,
        offence,
        meta_trigger,
    }
}
