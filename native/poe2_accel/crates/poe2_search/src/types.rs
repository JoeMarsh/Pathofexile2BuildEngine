//! Core data types for the pure-Rust `#![no_std]` batch search engine.

use alloc::vec::Vec;
use poe2_calcs::FullCalcOutput;
use poe2_moddb::{
    monster_hit_chance, BaselineOutputs, CandidateDelta, DamageType, DeltaEvalResult, EvalStatus,
};

use crate::verified_rules::{VerifiedRulesConfig, VerifiedSkillMeta};

/// Build survival philosophy mirroring PoE2 Build Engine `scoring.py`.
#[repr(u8)]
#[derive(Copy, Clone, Debug, PartialEq, Eq, Default)]
pub enum Playstyle {
    Softcore = 0,
    #[default]
    Balanced = 1,
    Hardcore = 2,
}

/// Kind of candidate edit in multi-layer search.
#[repr(u8)]
#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub enum EditKind {
    PassiveNode = 0,
    Keystone = 1,
    SupportGem = 2,
    RareAffix = 3,
    Rune = 4,
    UniqueItem = 5,
}

/// Configuration controlling beam width, tree solving, affix/link bounds, and sim fidelity.
#[derive(Clone, Debug, PartialEq)]
pub struct SearchConfig {
    pub playstyle: Playstyle,
    /// Beam width: CPU default `8`; supports `64..=256` for GPU megabatch scoring.
    pub beam_width: usize,
    /// Maximum allocated passive points (excluding root).
    pub tree_budget: usize,
    /// Maximum evaluation steps budget for non-linear tree search / SA.
    pub tree_steps: usize,
    /// Maximum shortest-path hop distance for `exchange_path`.
    pub max_hop: u32,
    /// Maximum winning rare affixes / runes selected per craft pass.
    pub affix_top_k: usize,
    /// Maximum mutually exclusive support gems in the main link setup.
    pub link_slots: usize,
    /// Number of deterministic boss trials per candidate evaluation.
    pub boss_trials: i32,
    /// Number of deterministic map trials per candidate evaluation.
    pub map_trials: i32,
    /// Coupled multi-layer beam rounds.
    pub rounds: usize,
    /// Fraction of beam slots reserved for higher `map_survival_rate` diversity.
    pub diversity_fraction: f64,
    /// Cap on distinct-slot unique pairs evaluated during `sweep_unique_pairs`.
    pub max_unique_pairs: usize,
    /// Deterministic PRNG seed for MT19937 per-index trials and SplitMix64 search.
    pub seed: i64,
    /// Registry-driven verified rules bitmask & cautious rates (default: ALL OFF).
    pub verified_rules: VerifiedRulesConfig,
}

impl Default for SearchConfig {
    fn default() -> Self {
        Self {
            playstyle: Playstyle::Balanced,
            beam_width: 8,
            tree_budget: 120,
            tree_steps: 256,
            max_hop: 4,
            affix_top_k: 2,
            link_slots: 5,
            boss_trials: 16,
            map_trials: 24,
            rounds: 4,
            diversity_fraction: 0.25,
            max_unique_pairs: 512,
            seed: 2026,
            verified_rules: VerifiedRulesConfig::default(),
        }
    }
}

/// A single candidate mutation tagged with mutual-exclusivity `slot_group` and cost.
#[derive(Clone, Debug)]
pub struct CandidateEdit {
    pub id: u32,
    /// Mutual-exclusivity bucket (e.g., `gemFamily`, rare affix slot, unique equipment slot).
    pub slot_group: u16,
    pub kind: EditKind,
    pub cost_divines: f64,
    pub delta: CandidateDelta,
}

/// Alias for `CandidateEdit`.
pub type Edit = CandidateEdit;

impl CandidateEdit {
    /// Attach baseline `source_id`s to subtract before applying this edit's added mods
    /// (e.g. removing the replaced rare item's mods on a unique swap).
    pub fn with_skip_source_ids(mut self, mut skip_source_ids: Vec<u32>) -> Self {
        if skip_source_ids.len() > 1 {
            skip_source_ids.sort_unstable();
            skip_source_ids.dedup();
        }
        self.delta.skip_source_ids = skip_source_ids;
        self
    }
}

/// Compact `#[repr(C)]` evaluated build snapshot passed into combat simulation and scoring.
#[repr(C)]
#[derive(Copy, Clone, Debug, Default, PartialEq)]
pub struct EvalStats {
    pub dps: f64,
    pub ehp: f64,
    pub life: f64,
    pub mana: f64,
    pub es: f64,
    pub armour: f64,
    pub evasion: f64,
    pub phys_max_hit: f64,
    pub ele_max_hit: f64,
    pub chaos_max_hit: f64,
    /// Resists indexed by `DamageType` (`0=Phys`, `1=Light`, `2=Cold`, `3=Fire`, `4=Chaos`).
    pub resists: [f64; 5],
    pub block_chance: f64,
    pub deflect_chance: f64,
    pub evade_chance: f64,
    pub spirit: f64,
    pub spirit_unreserved: f64,
    pub mana_regen: f64,
    pub mana_cost: f64,
    pub speed: f64,
    pub crit_chance: f64,
    pub crit_mult: f64,
    pub hit_chance: f64,
    pub guard_reasons: u32,
    pub needs_oracle: bool,
    /// Bit 0: `stagger_is_dot`; Bit 1: `deflect_after_hit` is populated (distinguishing 0.0% from unset).
    pub post_hit_flags: u8,
    pub _pad_meta: [u8; 2],
    /// Delayed-damage stagger percent (e.g. Phased Form 30.0%), 0.0 = inherit base.
    pub stagger_delay_pct: f64,
    /// Post-hit Evasion share (`<= 0` or `1.0` = inherit base).
    pub evasion_after_hit: f64,
    /// Post-hit DamageTaken multiplier (`<= 0` or `1.0` = inherit base).
    pub damage_taken_after_hit: f64,
    /// Post-hit DeflectChance (0..100), active when `(post_hit_flags & 2) != 0`.
    pub deflect_after_hit: f64,
    /// Optional skill/trigger/duration/proj-speed metadata for registry-gated verified rules.
    pub verified_meta: VerifiedSkillMeta,
}

impl EvalStats {
    /// Construct `EvalStats` directly from PoB2 baseline outputs.
    pub fn from_baseline(b: &BaselineOutputs, use_full_dps: bool) -> Self {
        Self {
            dps: b.primary_dps(use_full_dps),
            ehp: b.total_ehp,
            life: b.life,
            mana: b.mana,
            es: b.energy_shield,
            armour: b.armour,
            evasion: b.evasion,
            phys_max_hit: b.max_hit[DamageType::Physical as usize],
            ele_max_hit: b.ele_max_hit(),
            chaos_max_hit: b.max_hit[DamageType::Chaos as usize],
            resists: b.resist,
            block_chance: b.block_chance,
            deflect_chance: b.deflect_chance,
            evade_chance: b.evade_chance,
            spirit: b.spirit,
            spirit_unreserved: b.spirit_unreserved,
            mana_regen: b.mana_regen_recovery,
            mana_cost: b.mana_cost,
            speed: b.speed,
            crit_chance: b.crit_chance,
            crit_mult: b.crit_multiplier,
            hit_chance: b.hit_chance,
            guard_reasons: 0,
            needs_oracle: false,
            post_hit_flags: 0,
            _pad_meta: [0; 2],
            stagger_delay_pct: 0.0,
            evasion_after_hit: 1.0,
            damage_taken_after_hit: 1.0,
            deflect_after_hit: 0.0,
            verified_meta: VerifiedSkillMeta::default(),
        }
    }

    /// Construct `EvalStats` from a `poe2_moddb::DeltaEvalResult` anchored on baseline outputs.
    pub fn from_delta_result(
        b: &BaselineOutputs,
        use_full_dps: bool,
        res: &DeltaEvalResult,
        enemy_accuracy: f64,
    ) -> Self {
        let mut s = Self::from_baseline(b, use_full_dps);
        s.needs_oracle = res.status == EvalStatus::NeedsOracle;
        s.guard_reasons = res.guard_reasons.0;
        if s.needs_oracle {
            return s;
        }
        s.dps = res.new_dps;
        s.ehp = res.new_ehp;
        s.life = res.new_life;
        s.mana = res.new_mana;
        s.es = res.new_es;
        s.armour = res.new_armour;
        s.evasion = res.new_evasion;
        s.phys_max_hit = res.new_phys_max_hit;
        s.ele_max_hit = res.new_ele_max_hit;
        s.chaos_max_hit = res.new_chaos_max_hit;
        s.resists = res.new_resists;
        s.spirit = res.new_spirit;
        s.spirit_unreserved = b.spirit_unreserved + (res.new_spirit - b.spirit);
        s.mana_regen = res.new_mana_regen;
        s.speed = res.new_speed;
        s.crit_chance = res.new_crit_chance;
        s.crit_mult = res.new_crit_multiplier;
        s.hit_chance = res.new_hit_chance;

        // Keep evade_chance responsive when evasion changes in delta eval.
        if (res.new_evasion - b.evasion).abs() > 1e-6 && enemy_accuracy > 0.0 {
            let base_raw = 100.0 - monster_hit_chance(b.evasion, enemy_accuracy);
            let new_raw = 100.0 - monster_hit_chance(res.new_evasion, enemy_accuracy);
            s.evade_chance = (b.evade_chance + (new_raw - base_raw)).clamp(0.0, 95.0);
        }
        s
    }

    /// Construct `EvalStats` from a full `poe2_calcs::FullCalcOutput`.
    pub fn from_full_calc(out: &FullCalcOutput) -> Self {
        let ele_mh = out
            .max_hit[DamageType::Fire as usize]
            .min(out.max_hit[DamageType::Cold as usize])
            .min(out.max_hit[DamageType::Lightning as usize]);
        Self {
            dps: out.effective_dps,
            ehp: out.total_ehp,
            life: out.life,
            mana: out.mana,
            es: out.energy_shield,
            armour: out.armour,
            evasion: out.evasion,
            phys_max_hit: out.max_hit[DamageType::Physical as usize],
            ele_max_hit: ele_mh,
            chaos_max_hit: out.max_hit[DamageType::Chaos as usize],
            resists: out.resist,
            block_chance: out.block_chance,
            deflect_chance: out.deflect_chance,
            evade_chance: out.evade_chance,
            spirit: out.spirit,
            spirit_unreserved: out.spirit_state.unreserved,
            mana_regen: out.mana_regen_recovery,
            mana_cost: out.mana_cost,
            speed: out.speed,
            crit_chance: out.crit_chance,
            crit_mult: out.crit_multiplier,
            hit_chance: out.hit_chance,
            guard_reasons: out.oracle_reasons,
            needs_oracle: out.needs_oracle,
            post_hit_flags: (if out.defence.stagger_is_dot { 1 } else { 0 })
                | (if out.defence.deflect_after_hit >= 0.0 { 2 } else { 0 }),
            _pad_meta: [0; 2],
            stagger_delay_pct: out.defence.stagger_delay_pct,
            evasion_after_hit: out.defence.evasion_after_hit,
            damage_taken_after_hit: out.defence.damage_taken_after_hit,
            deflect_after_hit: if out.defence.deflect_after_hit >= 0.0 {
                out.defence.deflect_after_hit
            } else {
                0.0
            },
            verified_meta: VerifiedSkillMeta {
                ignite_dps: out.ignite_dps,
                total_dot_dps: out.total_dot_dps,
                ..VerifiedSkillMeta::default()
            },
        }
    }
}

/// Real combat simulation metrics produced by `poe2_sim` boss and map loops.
#[repr(C)]
#[derive(Copy, Clone, Debug, Default, PartialEq)]
pub struct SimMetrics {
    pub boss_kill_rate: f64,
    pub boss_deathless_rate: f64,
    pub boss_one_shot_rate: f64,
    pub boss_ttk: f64,
    pub boss_realized_dps: f64,
    pub map_survival_rate: f64,
    pub map_clear_rate: f64,
    pub map_death_rate: f64,
    pub maps_per_hour: f64,
    pub mana_uptime: f64,
    pub sim_fitness: f64,
}

/// Lightweight multi-layer search state tracked in beams and reports.
#[derive(Clone, Debug, Default)]
pub struct SearchState {
    pub allocated_nodes: Vec<u32>,
    pub selected_supports: Vec<u16>,
    pub selected_affixes: Vec<u16>,
    pub selected_keystones: Vec<u16>,
    pub selected_uniques: Vec<u16>,
    pub stats: EvalStats,
    pub sim: SimMetrics,
    pub fitness: f64,
    pub state_hash: u64,
}

impl SearchState {
    /// Recompute canonical 64-bit FNV-1a hash from sorted layer selections.
    pub fn refresh_hash(&mut self) {
        self.allocated_nodes.sort_unstable();
        self.allocated_nodes.dedup();
        self.selected_supports.sort_unstable();
        self.selected_affixes.sort_unstable();
        self.selected_keystones.sort_unstable();
        self.selected_uniques.sort_unstable();
        self.state_hash = crate::hash_state_slices(
            &self.allocated_nodes,
            &self.selected_supports,
            &self.selected_affixes,
            &self.selected_keystones,
            &self.selected_uniques,
        );
    }
}

/// Final report returned by coupled multi-layer beam search.
#[derive(Clone, Debug, Default)]
pub struct SearchReport {
    pub best_states: Vec<SearchState>,
    pub evals_calcs: u64,
    pub evals_sim: u64,
    pub oracle_traps: u64,
    pub baseline_fitness: f64,
    pub best_fitness: f64,
    pub baseline_map_survival: f64,
    pub best_map_survival: f64,
}
