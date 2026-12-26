//! Phase 6A (`poe2_patchdata`): `#![no_std]` + `alloc` zero-dependency binary reader
//! and microsecond zero-Lua PoE2 build assembler.
//!
//! Reads compact flat binary `poe2_patch_data.bin` (`POE2PD01`) emitted once per patch
//! by `lua/dump_patch_data.lua` (using PoB2 Preview's own `ModParser.lua`, `Item.lua`,
//! `PassiveTree.lua`, and `CalcActiveSkill.lua` — zero lines of `ModParser.lua` hand-ported!)
//! and assembles full `poe2_moddb::BuildSnapshot` (`ModDbSnapshot`) or reusable `CalcEnv`
//! instances in ~2–20 µs with ZERO Lua calls!
//!
//! 100% `#![no_std]` + `extern crate alloc`, zero external crates, WASM-clean.

#![no_std]

extern crate alloc;

#[cfg(test)]
extern crate std;

pub mod assembler;
pub mod format;
pub mod reader;

pub type ModDbSnapshot = poe2_moddb::BuildSnapshot;

pub use assembler::{
    fill_gpu_combat_params, AffixInstance, AssemblyScratch, BuildAssemblyRequest, BuildItemSpec,
    EquipSlot, GpuBossProfile,
};
pub use format::{
    PatchAffix, PatchAttrOption, PatchBaseItem, PatchClass, PatchConstants, PatchDataError,
    PatchDataInfo, PatchGem, PatchGemLevel, PatchPassiveNode, PatchRune, PatchUnique, RawModTag,
    SkillLevelBonus, AFFIX_FLAG_LOCAL_ARMOUR, AFFIX_FLAG_LOCAL_WEAPON, AFFIX_FLAG_PREFIX,
    AFFIX_FLAG_SUFFIX, AFFIX_FLAG_TWO_VALUE, FORMAT_VERSION, GEM_FLAG_AREA, GEM_FLAG_ATTACK,
    GEM_FLAG_DOT, GEM_FLAG_HIT, GEM_FLAG_MELEE, GEM_FLAG_MINION, GEM_FLAG_PROJECTILE,
    GEM_FLAG_SPELL, GEM_FLAG_SUPPORT, GEM_TAG_ALL, ITEM_FLAG_BOW, ITEM_FLAG_CROSSBOW,
    ITEM_FLAG_SHIELD, ITEM_FLAG_TWO_HANDED, ITEM_KIND_ARMOUR, ITEM_KIND_OTHER, ITEM_KIND_WEAPON,
    MAGIC, NODE_FLAG_ASCENDANCY, NODE_FLAG_ATTRIBUTE, NODE_FLAG_DEFAULT_QUEST,
    NODE_FLAG_JEWEL_SOCKET, NODE_FLAG_KEYSTONE, NODE_FLAG_NOTABLE, RUNE_FLAG_LOCAL,
    RUNE_FLAG_SOUL_CORE,
};
pub use reader::{CommonContextIds, LocalItemStatIds, PatchData};

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;
    use std::time::Instant;

    #[test]
    fn test_rejects_bad_magic_and_truncated() {
        assert_eq!(
            PatchData::from_bytes(b"short").unwrap_err(),
            PatchDataError::Truncated
        );
        let bad = [0u8; 128];
        assert_eq!(
            PatchData::from_bytes(&bad).unwrap_err(),
            PatchDataError::InvalidMagic
        );
    }

    #[test]
    fn test_load_real_bin_and_benchmark_zero_lua_assembly() {
        let bin_path = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../../..")
            .join("data/cache/poe2_patch_data.bin");
        if !bin_path.is_file() {
            return;
        }
        let bytes = std::fs::read(&bin_path).expect("read poe2_patch_data.bin");
        let t_load = Instant::now();
        let pd = PatchData::from_bytes(&bytes).expect("parse poe2_patch_data.bin");
        let load_ms = t_load.elapsed().as_secs_f64() * 1000.0;

        let info = pd.info();
        assert!(info.num_nodes >= 5000, "nodes={}", info.num_nodes);
        assert!(info.num_gems >= 1200, "gems={}", info.num_gems);
        assert!(info.num_gem_levels >= 10000, "gem_levels={}", info.num_gem_levels);
        assert!(info.num_uniques >= 450, "uniques={}", info.num_uniques);
        assert!(info.num_bases >= 1500, "bases={}", info.num_bases);
        assert!(info.num_runes >= 300, "runes={}", info.num_runes);
        assert!(info.num_affixes >= 2000, "affixes={}", info.num_affixes);

        // Verify Arc + level 20 vs level 25 scaling (+5 to Level of Lightning/Spell skills!)
        let (arc_idx, arc_gem) = pd.find_gem("Arc").expect("find Arc");
        assert!(!arc_gem.is_support());
        let (conc_idx, _) = pd.find_gem("Concentrated Area").expect("find Concentrated Area");
        let (body_idx, _) = pd.find_base("Abyssal Cuirass").expect("find Abyssal Cuirass");
        let (life_affix_idx, _) = pd
            .find_affix_by_id("IncreasedLife10")
            .expect("find IncreasedLife10");

        let mut req = BuildAssemblyRequest {
            class_id: 7, // Sorceress
            character_level: 95,
            allocated_nodes: alloc::vec![],
            attribute_choices: alloc::vec![],
            items: alloc::vec![BuildItemSpec {
                slot: EquipSlot::BodyArmour as u8,
                quality: 20,
                unique_idx: u32::MAX,
                base_idx: body_idx,
                affixes: alloc::vec![AffixInstance {
                    affix_idx: life_affix_idx,
                    has_values: 1,
                    val0: 170.0,
                    val1: 0.0,
                }],
                runes: alloc::vec![],
                extra_slvl_bonuses: alloc::vec![],
            }],
            main_gem_idx: arc_idx,
            main_gem_level: 20,
            main_gem_quality: 20,
            support_gem_idxs: alloc::vec![conc_idx],
            ..BuildAssemblyRequest::default()
        };

        let mut env = pd.new_calc_env();
        let mut scratch = AssemblyScratch::with_capacity(pd.stat_names.len());
        let out20 = pd.assemble_and_calc(&req, &mut env, &mut scratch).expect("calc lvl20");
        assert!(out20.life > 1200.0, "life={}", out20.life);
        assert!(out20.armour > 600.0, "armour={}", out20.armour);
        assert!(out20.combined_dps > 100.0, "dps20={}", out20.combined_dps);

        // Test +5 to Level of all Skills directly via SkillLevelBonus!
        req.items[0].extra_slvl_bonuses.push(SkillLevelBonus {
            tag_mask: GEM_TAG_ALL,
            delta: 5,
        });
        let out25 = pd.assemble_and_calc(&req, &mut env, &mut scratch).expect("calc lvl25");
        assert!(
            out25.combined_dps > out20.combined_dps * 1.4,
            "Expected +5 gem levels to boost Arc DPS substantially: lvl20={} lvl25={}",
            out20.combined_dps,
            out25.combined_dps
        );

        // Test assemble_build -> BuildSnapshot
        let snap = pd.assemble_build(&req).expect("assemble_build");
        assert!(snap.baseline.combined_dps > out20.combined_dps);

        // Benchmark 500 zero-Lua assemble + calc iterations
        let n_bench = 500u32;
        let t0 = Instant::now();
        let mut acc = 0.0;
        for _ in 0..n_bench {
            let o = pd.assemble_and_calc(&req, &mut env, &mut scratch).unwrap();
            acc += o.combined_dps;
        }
        let us_per_build = t0.elapsed().as_secs_f64() * 1e6 / (n_bench as f64);
        assert!(acc > 0.0);
        std::eprintln!(
            "[poe2_patchdata] load={:.2}ms | assemble+calc={:.2} us/build (nodes={} gems={} uniq={} base={} rune={} affx={})",
            load_ms, us_per_build, info.num_nodes, info.num_gems, info.num_uniques, info.num_bases, info.num_runes, info.num_affixes
        );
    }
}
