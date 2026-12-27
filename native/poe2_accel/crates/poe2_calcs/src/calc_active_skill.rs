//! Mirror of PoB2 Preview `src/Modules/CalcActiveSkill.lua`.
//!
//! Resolves `SkillFlags`, `ModFlag`/`KeywordFlag` masks, PoE2 two-stage damage
//! conversion (`Phys -> Light -> Cold -> Fire -> Chaos`, non-inheriting, scaled
//! to 100%), gain-as-extra table, and flat base damage assembly.

use alloc::string::String;
use poe2_moddb::math_nostd::{f64_max, f64_min, pob_round};
use poe2_moddb::{
    ConversionMatrix, KeywordFlag, ModFlag, ModType, QueryView, WellKnownStats, STAT_UNSET,
};

/// Resolved minion offence & base configuration for minion-summoning skills.
///
/// When `resolved == true`, `poe2_calcs` computes full minion offence
/// (`per_minion_dps * active_count` + non-overlapping ailments + minion life)
/// and clears `ORACLE_MINION_OFFENCE`. When `resolved == false` (e.g., an unmodeled
/// exotic/unknown spectre with zero base data), `ORACLE_MINION_OFFENCE` remains set.
#[derive(Clone, Debug)]
pub struct MinionConfig {
    pub minion_name: String,
    pub resolved: bool,
    pub is_attack: bool,
    pub is_spell: bool,
    pub is_melee: bool,
    pub is_projectile: bool,
    pub is_area: bool,
    pub is_dot: bool,
    pub is_hit: bool,
    pub mod_flags: u64,
    pub kw_flags: u32,
    /// Per-type base min/max damage (Phys, Light, Cold, Fire, Chaos) at minion/gem level.
    pub base_min: [f64; 5],
    pub base_max: [f64; 5],
    pub base_multiplier: f64,
    pub damage_effectiveness: f64,
    pub base_crit: f64,
    /// Minion base critical damage bonus % (PoE2 monster + intrinsic bonus, typically 30..100%).
    pub base_crit_mult_bonus: f64,
    /// Base attack time or spell cast time in seconds.
    pub base_time: f64,
    /// Inherent final attack speed modifier % (e.g., Raging Spirits `+40%`).
    pub attack_speed_final: f64,
    pub base_accuracy: f64,
    /// Minions always hit in PoE2 >= 0.3.0 unless `MinionAccuracyEqualsAccuracy` is set.
    pub cannot_be_evaded: bool,
    pub base_life: f64,
    /// Explicit active minion count (0 = derive from `limit_stat_id` / `ActiveMinionLimit` or default 1).
    pub active_count: u32,
    /// Optional spirit reservation cost per minion (for reserving skeleton armies).
    pub spirit_cost_per_minion: f64,
    /// Optional specific limit stat ID (`ActiveSkeletonLimit`, `ActiveRagingSpiritLimit`, etc.).
    pub limit_stat_id: u16,
    /// When true and `active_count == 0`, compute active count from `limit_stat_id + ActiveMinionLimit`.
    pub count_from_limit: bool,
    pub dps_multiplier: f64,
    /// Hidden level-scaling fixup (e.g., `SpectreBeastDamageFixup` for Tamed Companion).
    pub hidden_damage_fixup: f64,
    pub minion_level: u32,
    /// Primary minion skill cooldown in seconds (e.g. `5.0` for SandDjinn Kelari's Brutality).
    pub cooldown: f64,
    /// Detonation-limited brand/bomb base time & active cap (e.g. `3.0 s` / `3` for FireDjinn Ruzhan's Brand).
    pub detonation_time: f64,
    pub detonation_limit: f64,
}

impl Default for MinionConfig {
    fn default() -> Self {
        Self {
            minion_name: String::new(),
            resolved: false,
            is_attack: true,
            is_spell: false,
            is_melee: true,
            is_projectile: false,
            is_area: false,
            is_dot: false,
            is_hit: true,
            mod_flags: ModFlag::Attack | ModFlag::Hit | ModFlag::Melee,
            kw_flags: KeywordFlag::Attack | KeywordFlag::Hit | KeywordFlag::Minion,
            base_min: [0.0; 5],
            base_max: [0.0; 5],
            base_multiplier: 1.0,
            damage_effectiveness: 1.0,
            base_crit: 5.0,
            base_crit_mult_bonus: 30.0,
            base_time: 1.0,
            attack_speed_final: 0.0,
            base_accuracy: 1000.0,
            cannot_be_evaded: true,
            base_life: 1000.0,
            active_count: 1,
            spirit_cost_per_minion: 0.0,
            limit_stat_id: STAT_UNSET,
            count_from_limit: false,
            dps_multiplier: 1.0,
            hidden_damage_fixup: 0.0,
            minion_level: 1,
            cooldown: 0.0,
            detonation_time: 0.0,
            detonation_limit: 0.0,
        }
    }
}

/// Active skill boolean flags mirroring `mainSkill.skillFlags`.
#[derive(Copy, Clone, Debug, Default, PartialEq, Eq)]
pub struct SkillFlags {
    pub attack: bool,
    pub spell: bool,
    pub melee: bool,
    pub projectile: bool,
    pub area: bool,
    pub dot: bool,
    pub hit: bool,
    pub self_cast: bool,
    pub dual_wielding: bool,
    pub both_weapon_attack: bool,
    pub warcry: bool,
    pub totem: bool,
    pub trap: bool,
    pub mine: bool,
    pub channel: bool,
    pub triggered: bool,
    pub show_average: bool,
    pub use_full_dps: bool,
    pub ignite: bool,
    pub bleed: bool,
    pub poison: bool,
    pub cannot_be_evaded: bool,
    pub has_triggers_or_minions: bool,
    pub unscalable_damage: bool,
    pub fake_hit: bool,
    pub gas_cloud_poison: bool,
    pub crossbow: bool,
    pub shield_attack: bool,
    pub weapon1_attack: bool,
    pub weapon2_attack: bool,
    pub channel_release: bool,
    pub combines_hits_when_dw: bool,
    pub double_hits_when_dw: bool,
    pub attack_speed_cannot_be_modified: bool,
    pub cast_time_overrides_attack_time: bool,
    pub is_minion: bool,
}

impl SkillFlags {
    /// Derive PoB2 `ModFlag` / `KeywordFlag` masks if not explicitly provided.
    pub fn derive_mod_and_kw_flags(&self) -> (u64, u32) {
        let mut mf = 0u64;
        let mut kf = 0u32;
        if self.attack {
            mf |= ModFlag::Attack | ModFlag::Weapon;
            kf |= KeywordFlag::Attack;
        }
        if self.spell {
            mf |= ModFlag::Spell | ModFlag::Cast;
            kf |= KeywordFlag::Spell;
        }
        if self.hit || (!self.dot && (self.attack || self.spell)) {
            mf |= ModFlag::Hit;
            kf |= KeywordFlag::Hit;
        }
        if self.dot {
            mf |= ModFlag::Dot;
        }
        if self.melee {
            mf |= ModFlag::Melee;
            if self.hit {
                mf |= ModFlag::MeleeHit;
            }
        }
        if self.projectile {
            mf |= ModFlag::Projectile;
        }
        if self.area {
            mf |= ModFlag::Area;
        }
        if self.warcry {
            kf |= KeywordFlag::Warcry;
        }
        if self.totem {
            kf |= KeywordFlag::Totem;
        }
        if self.trap {
            mf |= ModFlag::Trap;
            kf |= KeywordFlag::Trap;
        }
        if self.mine {
            kf |= KeywordFlag::Mine;
        }
        if self.ignite {
            kf |= KeywordFlag::Ignite | KeywordFlag::Ailment | KeywordFlag::Fire;
        }
        if self.bleed {
            kf |= KeywordFlag::Bleed | KeywordFlag::Ailment | KeywordFlag::Physical;
        }
        if self.poison {
            kf |= KeywordFlag::Poison | KeywordFlag::Ailment | KeywordFlag::Chaos;
        }
        (mf, kf)
    }
}

/// Complete active skill configuration for `poe2_calcs`.
#[derive(Clone, Debug)]
pub struct ActiveSkillConfig {
    pub main_socket_group: u32,
    pub skill_name: String,
    pub flags: SkillFlags,
    pub mod_flags: u64,
    pub kw_flags: u32,
    pub full_dps_groups: u32,
    pub active_skill_count: u32,
    /// Per-type base min/max damage already including weapon/skill base and `baseMultiplier`
    /// (as exported in `skillMeta.baseDamages` or supplied directly by caller).
    pub base_min: [f64; 5],
    pub base_max: [f64; 5],
    /// Off-hand per-type base min/max damage (dual-wield & shield attacks like Shield Wall).
    pub offhand_base_min: [f64; 5],
    pub offhand_base_max: [f64; 5],
    pub has_offhand_base: bool,
    /// Raw weapon or skill source damage (before `baseMultiplier` and added damage).
    pub source_min: [f64; 5],
    pub source_max: [f64; 5],
    pub has_source_damage: bool,
    pub base_multiplier: f64,
    pub damage_effectiveness: f64,
    pub base_crit: f64,
    pub offhand_base_crit: f64,
    pub crit_chance_cap: f64,
    pub base_time: f64,
    pub action_speed_mod_override: Option<f64>,
    pub cooldown_base: f64,
    /// Post-CDR skill cooldown when baseCooldown wasn't exported separately (0 = none).
    pub cooldown_override: f64,
    pub stored_uses: u32,
    pub repeats: f64,
    pub trap_batch_size: f64,
    pub mana_cost_base: f64,
    pub dps_multiplier: f64,
    pub quantity_multiplier: f64,
    pub cull_multiplier: f64,
    pub reservation_dps_multiplier: f64,
    /// Extended PoE2 skill execution metadata (all strictly raw, non-output inputs).
    pub max_stages: f64,
    pub channel_time_multiplier: f64,
    pub hit_time_multiplier: f64,
    pub min_channel_time: f64,
    pub hit_time_override: f64,
    pub max_hit_rate_per_enemy: f64,
    pub time_override: f64,
    pub reload_time: f64,
    pub shots_per_reload: f64,
    pub additional_attack_time: f64,
    pub attack_speed_multiplier: f64,
    pub attack_speed_final: f64,
    pub skill_attack_time_more: f64,
    pub skill_data_attack_time_ms: f64,
    pub skill_data_cast_time: f64,
    pub shield_wall_limit: f64,
    pub totem_limit: f64,
    /// Optional pre-interned `EvalContext::player_conditions` indices for PoB2 pass conditions.
    pub mh_attack_cond: Option<u32>,
    pub oh_attack_cond: Option<u32>,
    pub crit_strike_cond: Option<u32>,
    pub pre_built_conversion: Option<ConversionMatrix>,
    pub skill_damage_base_added_min: [f64; 5],
    pub skill_damage_base_added_max: [f64; 5],
    /// Optional explicit energy trigger parameters (for meta gems).
    pub energy_per_cast_time_ms: f64,
    pub trigger_max_energy: f64,
    /// Optional resolved minion configuration (when `Some(m)` with `m.resolved`, clears `ORACLE_MINION_OFFENCE`).
    pub minion: Option<MinionConfig>,
}

impl Default for ActiveSkillConfig {
    fn default() -> Self {
        Self {
            main_socket_group: 1,
            skill_name: String::new(),
            flags: SkillFlags {
                spell: true,
                hit: true,
                self_cast: true,
                ..SkillFlags::default()
            },
            mod_flags: ModFlag::Spell | ModFlag::Cast | ModFlag::Hit,
            kw_flags: KeywordFlag::Spell | KeywordFlag::Hit,
            full_dps_groups: 0,
            active_skill_count: 1,
            base_min: [0.0; 5],
            base_max: [0.0; 5],
            offhand_base_min: [0.0; 5],
            offhand_base_max: [0.0; 5],
            has_offhand_base: false,
            source_min: [0.0; 5],
            source_max: [0.0; 5],
            has_source_damage: false,
            base_multiplier: 1.0,
            damage_effectiveness: 1.0,
            base_crit: 5.0,
            offhand_base_crit: 0.0,
            crit_chance_cap: 100.0,
            base_time: 1.0,
            action_speed_mod_override: None,
            cooldown_base: 0.0,
            cooldown_override: 0.0,
            stored_uses: 1,
            repeats: 1.0,
            trap_batch_size: 1.0,
            mana_cost_base: 0.0,
            dps_multiplier: 1.0,
            quantity_multiplier: 1.0,
            cull_multiplier: 1.0,
            reservation_dps_multiplier: 1.0,
            max_stages: 0.0,
            channel_time_multiplier: 0.0,
            hit_time_multiplier: 0.0,
            min_channel_time: 0.0,
            hit_time_override: 0.0,
            max_hit_rate_per_enemy: 0.0,
            time_override: 0.0,
            reload_time: 0.0,
            shots_per_reload: 0.0,
            additional_attack_time: 0.0,
            attack_speed_multiplier: 0.0,
            attack_speed_final: 0.0,
            skill_attack_time_more: 1.0,
            skill_data_attack_time_ms: 0.0,
            skill_data_cast_time: 1.0,
            shield_wall_limit: 0.0,
            totem_limit: 0.0,
            mh_attack_cond: None,
            oh_attack_cond: None,
            crit_strike_cond: None,
            pre_built_conversion: None,
            skill_damage_base_added_min: [0.0; 5],
            skill_damage_base_added_max: [0.0; 5],
            energy_per_cast_time_ms: 0.0,
            trigger_max_energy: 0.0,
            minion: None,
        }
    }
}

/// Build the PoE2 two-stage `ConversionMatrix` directly from `view` (`skill_db` layered over `player_db`).
///
/// Mirrors `CalcOffence.lua:processDamageConversion` & PoE2's two-stage rule:
/// - Skill conversion (`SkillDamageConvertTo*`, `Skill<From>DamageConvertTo*`) takes priority,
///   capped at 100%.
/// - Global conversion (`DamageConvertTo*`, `<From>DamageConvertTo*`,
///   `ElementalDamageConvertTo*`, `NonChaosDamageConvertTo*`) fills any remaining share.
/// - Gain-as-extra (`DamageGainAs*`, `<From>DamageGainAs<To>`, `<From>DamageAs<To>`,
///   `Skill<From>DamageGainAs<To>`, `ElementalDamageGainAs*`, `NonChaosDamageGainAs*`)
///   does NOT reduce the remainder.
///
/// If `view` has no conversion stats at all and `fallback` is `Some(m)`, returns `m`.
pub fn build_conversion_table(
    view: &QueryView<'_>,
    stats: &WellKnownStats,
    fallback: Option<&ConversionMatrix>,
) -> ConversionMatrix {
    let mut mat = ConversionMatrix::default();
    let mut any_mod_found = false;

    let scale_row = |raw_pct: &[f64; 5]| -> ([f64; 5], f64, bool) {
        let mut frac = [0.0f64; 5];
        let mut total = 0.0f64;
        for dst in 0..5 {
            let v = f64_max(0.0, raw_pct[dst]);
            frac[dst] = v * 0.01;
            total += v;
        }
        let any = total > 0.0;
        if total > 100.0 {
            let scale = 100.0 / total;
            for dst in 0..5 {
                frac[dst] *= scale;
            }
            total = 100.0;
        }
        (frac, f64_max(0.0, 1.0 - total * 0.01), any)
    };

    let mut skill_frac = [[0.0f64; 5]; 5];
    let mut skill_rem = [1.0f64; 5];
    let mut global_frac = [[0.0f64; 5]; 5];
    let mut global_rem = [1.0f64; 5];
    let mut global_has = [false; 5];

    for src in 0..5 {
        let is_ele = src == 1 || src == 2 || src == 3;
        let is_non_chaos = src != 4;

        let mut skill_raw = [0.0f64; 5];
        let mut global_raw = [0.0f64; 5];
        for dst in 0..5 {
            let gain_pct = view.sum_multi(
                ModType::Base,
                &[
                    stats.gain_as[src][dst],
                    stats.dmg_as[src][dst],
                    stats.skill_gain_as[src][dst],
                    stats.global_gain_as[dst],
                    if is_ele {
                        stats.ele_gain_as[dst]
                    } else {
                        poe2_moddb::STAT_UNSET
                    },
                    if is_non_chaos {
                        stats.non_chaos_gain_as[dst]
                    } else {
                        poe2_moddb::STAT_UNSET
                    },
                ],
            );
            if gain_pct > 0.0 {
                mat.gain[src][dst] = gain_pct * 0.01;
                any_mod_found = true;
            }
            if dst != src {
                let sc = view.sum(ModType::Base, stats.skill_convert_to[src][dst]);
                if sc > 0.0 {
                    skill_raw[dst] = sc;
                    any_mod_found = true;
                }
            }
            // Match `CalcOffence.lua:processDamageConversion` (includes self-conversion, e.g. Elemental -> Fire/Cold/Light).
            let gc = view.sum_multi(
                ModType::Base,
                &[
                    if dst != src {
                        stats.convert_to[src][dst]
                    } else {
                        poe2_moddb::STAT_UNSET
                    },
                    if is_ele {
                        stats.ele_convert_to[dst]
                    } else {
                        poe2_moddb::STAT_UNSET
                    },
                    if is_non_chaos {
                        stats.non_chaos_convert_to[dst]
                    } else {
                        poe2_moddb::STAT_UNSET
                    },
                ],
            );
            if gc > 0.0 {
                global_raw[dst] = gc;
                any_mod_found = true;
            }
        }

        let (sf, sr, _) = scale_row(&skill_raw);
        let (gf, gr, gh) = scale_row(&global_raw);
        skill_frac[src] = sf;
        skill_rem[src] = sr;
        global_frac[src] = gf;
        global_rem[src] = gr;
        global_has[src] = gh;
    }

    // PoB2 Preview two-stage rule (`CalcOffence.lua:2970-3025`):
    // 1. Skill conversion runs first.
    // 2. Global conversion runs simultaneously on BOTH unconverted damage AND skill-converted damage.
    // 3. Each final destination share is rounded to a whole percent.
    for src in 0..5 {
        let row = skill_frac[src];
        let mult = skill_rem[src];
        let mut new_row = row;
        let mut new_mult = mult;

        if mult > 0.0 && global_has[src] {
            new_mult = mult * global_rem[src];
            for g_to in 0..5 {
                new_row[g_to] += mult * global_frac[src][g_to];
            }
        }
        for to_type in 0..5 {
            let amt = row[to_type];
            if amt > 0.0 && global_has[to_type] {
                new_row[to_type] -= amt;
                new_row[to_type] += amt * global_rem[to_type];
                for g_to in 0..5 {
                    new_row[g_to] += amt * global_frac[to_type][g_to];
                }
            }
        }
        let _ = new_mult;
        let mut conv_total = 0.0;
        for dst in 0..5 {
            let pct = pob_round(new_row[dst] * 100.0);
            mat.convert[src][dst] = pct * 0.01;
            conv_total += pct;
        }
        mat.remain[src] = f64_max(0.0, 1.0 - f64_min(conv_total, 100.0) * 0.01);
    }

    if !any_mod_found {
        if let Some(fb) = fallback {
            return fb.clone();
        }
    }
    mat
}

/// Apply PoB2 `CalcOffence.lua:199-231` conversion and gain-as-extra to base min/max damage.
/// Order: `[Physical(0), Lightning(1), Cold(2), Fire(3), Chaos(4)]`.
pub fn apply_conversion_and_gain_matrix(
    base_min: &[f64; 5],
    base_max: &[f64; 5],
    conv: &ConversionMatrix,
) -> ([f64; 5], [f64; 5]) {
    let mut converted_min = [0.0f64; 5];
    let mut converted_max = [0.0f64; 5];

    // Forward pass in PoE2 order: Phys -> Light -> Cold -> Fire -> Chaos.
    // Match `CalcOffence.lua:204` (includes self-conversion e.g. Painter's Servant Elemental -> Cold/Fire/Light).
    for dst in 0..5 {
        for src in 0..5 {
            let mult = conv.convert[src][dst];
            if mult > 0.0 {
                converted_min[dst] += base_min[src] * mult;
                converted_max[dst] += base_max[src] * mult;
            }
        }
    }

    let mut gained_min = [0.0f64; 5];
    let mut gained_max = [0.0f64; 5];
    for dst in 0..5 {
        for src in 0..5 {
            let gain = conv.gain[src][dst];
            if gain > 0.0 {
                let src_min = base_min[src] * conv.remain[src] + converted_min[src];
                let src_max = base_max[src] * conv.remain[src] + converted_max[src];
                gained_min[dst] += src_min * gain;
                gained_max[dst] += src_max * gain;
            }
        }
    }

    let mut out_min = [0.0f64; 5];
    let mut out_max = [0.0f64; 5];
    for i in 0..5 {
        out_min[i] = base_min[i] * conv.remain[i] + converted_min[i] + gained_min[i];
        out_max[i] = base_max[i] * conv.remain[i] + converted_max[i] + gained_max[i];
    }
    (out_min, out_max)
}

/// Resolve per-type base min/max damage before conversion.
///
/// When `cfg.base_min`/`cfg.base_max` are populated (from weapon/skill evaluation),
/// those represent the base + added damage before conversion (matching `MinBase`/`MaxBase`
/// in PoB2 Preview). If only `source_min`/`source_max` are provided, adds flat
/// `PhysicalMin..ChaosMax` from `view` scaled by `damage_effectiveness` and `base_multiplier`.
pub fn resolve_base_damage(
    cfg: &ActiveSkillConfig,
    view: &QueryView<'_>,
    stats: &WellKnownStats,
) -> ([f64; 5], [f64; 5]) {
    let mut any_base = false;
    for i in 0..5 {
        if cfg.base_min[i] > 0.0 || cfg.base_max[i] > 0.0 {
            any_base = true;
            break;
        }
    }
    if any_base {
        return (cfg.base_min, cfg.base_max);
    }

    let mut out_min = [0.0f64; 5];
    let mut out_max = [0.0f64; 5];
    let added_global_mod = view.calc_mod(&[stats.added_damage]);
    let eff = if cfg.damage_effectiveness > 0.0 {
        cfg.damage_effectiveness
    } else {
        cfg.base_multiplier
    };
    let base_mult = if cfg.base_multiplier > 0.0 {
        cfg.base_multiplier
    } else {
        1.0
    };
    for i in 0..5 {
        let type_added_mod = view.calc_mod(&[stats.added_type_damage[i]]) * added_global_mod;
        let flat_min = view.sum(ModType::Base, stats.min_damage[i]) * type_added_mod
            + cfg.skill_damage_base_added_min[i];
        let flat_max = view.sum(ModType::Base, stats.max_damage[i]) * type_added_mod
            + cfg.skill_damage_base_added_max[i];
        if cfg.flags.attack && cfg.has_source_damage {
            out_min[i] = f64_max(0.0, (cfg.source_min[i] + flat_min) * base_mult);
            out_max[i] = f64_max(0.0, (cfg.source_max[i] + flat_max) * base_mult);
        } else {
            out_min[i] = f64_max(0.0, cfg.source_min[i] + flat_min * eff);
            out_max[i] = f64_max(0.0, cfg.source_max[i] + flat_max * eff);
        }
    }
    (out_min, out_max)
}
