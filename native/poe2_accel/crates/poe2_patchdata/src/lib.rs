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
    EquipSlot, ExtraSkillGroupReq, GpuBossProfile,
};
pub use format::{
    PatchAffix, PatchAttrOption, PatchBaseItem, PatchClass, PatchConstants, PatchDataError,
    PatchDataInfo, PatchGem, PatchGemLevel, PatchGemMinionInfo, PatchMinion, PatchMinionLevel,
    PatchMinionTables, PatchPassiveNode, PatchRune, PatchUnique, RawModTag, SkillLevelBonus,
    AFFIX_FLAG_LOCAL_ARMOUR, AFFIX_FLAG_LOCAL_WEAPON, AFFIX_FLAG_PREFIX, AFFIX_FLAG_SUFFIX,
    AFFIX_FLAG_TWO_VALUE, FORMAT_VERSION, GEM_FLAG_AREA, GEM_FLAG_ATTACK, GEM_FLAG_DOT,
    GEM_FLAG_HIT, GEM_FLAG_MELEE, GEM_FLAG_MINION, GEM_FLAG_PROJECTILE, GEM_FLAG_SPELL,
    GEM_FLAG_SUPPORT, GEM_TAG_ALL, GMNI_FLAG_FAKE_HIT, GMNI_FLAG_GAS_CLOUD,
    GMNI_FLAG_SPECTRE_OR_BEAST, GMNI_FLAG_USES_BOW_QUIVER, ITEM_FLAG_BOW, ITEM_FLAG_CROSSBOW,
    ITEM_FLAG_SHIELD, ITEM_FLAG_TWO_HANDED, ITEM_KIND_ARMOUR, ITEM_KIND_OTHER, ITEM_KIND_WEAPON,
    MAGIC, MINION_FLAG_AREA, MINION_FLAG_ATTACK, MINION_FLAG_BASE_DMG_IGNORES_AS,
    MINION_FLAG_HAS_SKILL_LEVELS, MINION_FLAG_HOSTILE, MINION_FLAG_MELEE,
    MINION_FLAG_MONSTER_DMG_TABLE, MINION_FLAG_PROJECTILE, MINION_FLAG_SPELL,
    MINION_FLAG_UNIQUE_BOSS, NODE_FLAG_ASCENDANCY, NODE_FLAG_ATTRIBUTE, NODE_FLAG_DEFAULT_QUEST,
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

    fn find_patchdata_bin() -> Option<std::path::PathBuf> {
        let local = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../../../..")
            .join("data/cache/poe2_patch_data.bin");
        if local.is_file() {
            return Some(local);
        }
        if let Ok(data_dir) = std::env::var("POE2_DATA_DIR") {
            let p = Path::new(&data_dir).join("cache/poe2_patch_data.bin");
            if p.is_file() {
                return Some(p);
            }
        }
        None
    }

    #[test]
    fn test_load_real_bin_and_benchmark_zero_lua_assembly() {
        let Some(bin_path) = find_patchdata_bin() else {
            return;
        };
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
            "[poe2_patchdata] load={:.2}ms | assemble+calc={:.2} us/build (nodes={} gems={} uniq={} base={} rune={} affx={} minions={})",
            load_ms, us_per_build, info.num_nodes, info.num_gems, info.num_uniques, info.num_bases, info.num_runes, info.num_affixes, info.num_minions
        );

        // Verify resolved Minion Offence (Skeletal Frost Mage + Ravenous Swarm + Skeletal Arsonist)
        // clears ORACLE_MINION_OFFENCE and computes positive DPS & minion life!
        assert!(info.num_minions >= 500, "minions={}", info.num_minions);
        let (fm_idx, _) = pd.find_gem("Skeletal Frost Mage").expect("find Skeletal Frost Mage");
        let (rs_idx, _) = pd.find_gem("Ravenous Swarm").expect("find Ravenous Swarm");
        let (ar_idx, _) = pd.find_gem("Skeletal Arsonist").expect("find Skeletal Arsonist");
        let (tc_idx, _) = pd.find_gem("Tamed Companion").expect("find Tamed Companion");

        let mut fm_req = BuildAssemblyRequest {
            class_id: 2, // Witch
            character_level: 95,
            main_gem_idx: fm_idx,
            main_gem_level: 20,
            main_gem_quality: 20,
            main_active_count: 10,
            ..BuildAssemblyRequest::default()
        };
        let fm_out = pd.assemble_and_calc(&fm_req, &mut env, &mut scratch).expect("calc Frost Mage");
        assert!(!fm_out.needs_oracle, "Frost Mage should clear oracle: reasons={}", fm_out.oracle_reasons);
        assert_eq!(fm_out.minion_active_count, 10);
        // 10 bare L20 Q20 Frost Mages vs Pinnacle 0% Cold Res (24/0/12/0 ladder_boss_resistances parity with engine_bridge.lua)
        // = 165 * 1.20 * 0.8 * 1.11 * 1.00 * 10 = 1758.24 DPS!
        assert!(fm_out.total_dps > 1600.0 && fm_out.total_dps < 1920.0, "Frost Mage dps={}", fm_out.total_dps);
        assert!(fm_out.minion_life > 500.0, "Frost Mage life={}", fm_out.minion_life);

        // Exotic unresolved minion sentinel (u32::MAX - 1) MUST keep ORACLE_MINION_OFFENCE!
        fm_req.main_minion_idx = u32::MAX - 1;
        let exotic_out = pd.assemble_and_calc(&fm_req, &mut env, &mut scratch).expect("calc exotic");
        assert!(exotic_out.needs_oracle);
        assert_eq!(exotic_out.oracle_reasons, poe2_calcs::ORACLE_MINION_OFFENCE);

        // Multi-group FullDPS (Tamed Companion + Ravenous Swarm + Skeletal Arsonist) clears ORACLE_MULTI_FULL_DPS!
        let (beast_idx, _) = pd
            .minions
            .iter()
            .enumerate()
            .find(|(_, m)| m.uses_monster_dmg_table() && !m.is_unique_boss() && m.damage_mult > 0.0)
            .map(|(i, m)| (i as u32, m))
            .expect("find non-unique beast");
        let multi_req = BuildAssemblyRequest {
            class_id: 2,
            character_level: 95,
            main_gem_idx: tc_idx,
            main_gem_level: 20,
            main_gem_quality: 20,
            main_minion_idx: beast_idx,
            main_active_count: 1,
            extra_full_dps_groups: alloc::vec![
                ExtraSkillGroupReq {
                    gem_idx: rs_idx,
                    gem_level: 20,
                    gem_quality: 20,
                    active_count: 1,
                    ..ExtraSkillGroupReq::default()
                },
                ExtraSkillGroupReq {
                    gem_idx: ar_idx,
                    gem_level: 20,
                    gem_quality: 20,
                    active_count: 5,
                    ..ExtraSkillGroupReq::default()
                },
            ],
            ..BuildAssemblyRequest::default()
        };
        let multi_out = pd.assemble_and_calc(&multi_req, &mut env, &mut scratch).expect("calc multi");
        assert!(!multi_out.needs_oracle, "3-group minion FullDPS should clear oracle: reasons={}", multi_out.oracle_reasons);
        assert!(multi_out.full_dps > multi_out.combined_dps, "full_dps={} > main={}", multi_out.full_dps, multi_out.combined_dps);
    }

    #[test]
    fn test_flameblast_stages_and_controlled_destruction_spells_only() {
        let Some(bin_path) = find_patchdata_bin() else {
            return;
        };
        let bytes = std::fs::read(&bin_path).expect("read poe2_patch_data.bin");
        let pd = PatchData::from_bytes(&bytes).expect("parse poe2_patch_data.bin");
        let mut env = pd.new_calc_env();
        let mut scratch = AssemblyScratch::with_capacity(pd.stat_names.len());

        // 1. Flameblast MUST populate max_stages=10, default to 1 stage when skillStageCount is unset
        //    (matching PoB2 Preview CalcActiveSkill.lua:1044), and scale cleanly to 10 stages
        //    (+750% MORE, 10x slower release rate = 0.40/s) when FlameblastStage=10 is passed!
        let (fb_idx, _) = pd.find_gem("Flameblast").expect("find Flameblast");
        let fb_stage_mid = pd.find_mult_id("FlameblastStage").expect("FlameblastStage mult");
        let fb_1_req = BuildAssemblyRequest {
            class_id: 7, // Sorceress
            character_level: 95,
            main_gem_idx: fb_idx,
            main_gem_level: 20,
            main_gem_quality: 0,
            ..BuildAssemblyRequest::default()
        };
        let fb_1_out = pd.assemble_and_calc(&fb_1_req, &mut env, &mut scratch).expect("calc Flameblast default 1-stage");
        assert_eq!(env.skill.max_stages, 10.0, "Flameblast max_stages must be 10");
        assert_eq!(env.skill.channel_time_multiplier, 1.0, "Flameblast default channel_time_multiplier must be 1");
        assert_eq!(env.skill.hit_time_multiplier, 1.0, "Flameblast default hit_time_multiplier must be 1");
        // Now request full 10 stages (matching optimizer/rotation_import skillStageCount=10):
        let mut fb_10_req = fb_1_req.clone();
        fb_10_req.active_multipliers.push((fb_stage_mid, 10.0));
        let fb_out = pd.assemble_and_calc(&fb_10_req, &mut env, &mut scratch).expect("calc Flameblast 10-stage");
        assert_eq!(env.skill.max_stages, 10.0, "Flameblast max_stages must be 10");
        assert_eq!(env.skill.channel_time_multiplier, 10.0, "Flameblast 10-stage channel_time_multiplier must be 10");
        assert_eq!(env.skill.hit_time_multiplier, 10.0, "Flameblast 10-stage hit_time_multiplier must be 10");
        // Base cast time = 0.25s -> 4.0 stages/s -> 10 stages = 2.50s -> hit_speed = 0.40/s (NOT 4.0/s!)
        assert!(fb_out.speed > 3.5 && fb_out.speed < 4.5, "stage speed={}", fb_out.speed);
        assert!(fb_out.hit_speed > 0.35 && fb_out.hit_speed < 0.45, "release hit_speed={}", fb_out.hit_speed);
        // Compare 10 stages (+750% MORE = 8.5x) vs 1 stage (+75% MORE = 1.75x) -> ~4.85x avg hit!
        assert!(
            fb_out.average_damage > fb_1_out.average_damage * 4.5,
            "10-stage avg={} must greatly exceed 1-stage avg={}",
            fb_out.average_damage,
            fb_1_out.average_damage
        );

        // 2. Controlled Destruction MUST boost Spell (Comet) but MUST NOT boost Attack Tamed Companion!
        let (cd_idx, _) = pd.find_gem("Controlled Destruction").expect("find Controlled Destruction");
        let (comet_idx, _) = pd.find_gem("Comet").expect("find Comet");
        let comet_base = pd
            .assemble_and_calc(
                &BuildAssemblyRequest {
                    class_id: 7,
                    character_level: 95,
                    main_gem_idx: comet_idx,
                    main_gem_level: 20,
                    main_gem_quality: 0,
                    ..BuildAssemblyRequest::default()
                },
                &mut env,
                &mut scratch,
            )
            .expect("calc Comet base");
        let comet_cd = pd
            .assemble_and_calc(
                &BuildAssemblyRequest {
                    class_id: 7,
                    character_level: 95,
                    main_gem_idx: comet_idx,
                    main_gem_level: 20,
                    main_gem_quality: 0,
                    support_gem_idxs: alloc::vec![cd_idx],
                    ..BuildAssemblyRequest::default()
                },
                &mut env,
                &mut scratch,
            )
            .expect("calc Comet + CD");
        assert!(
            comet_cd.average_damage > comet_base.average_damage * 1.10,
            "Controlled Destruction must boost Spell Comet: base={} cd={}",
            comet_base.average_damage,
            comet_cd.average_damage
        );

        let (tc_idx, _) = pd.find_gem("Tamed Companion").expect("find Tamed Companion");
        let (atk_beast_idx, _) = pd
            .minions
            .iter()
            .enumerate()
            .find(|(_, m)| m.is_attack() && !m.is_spell() && m.uses_monster_dmg_table() && !m.is_unique_boss() && m.damage_mult > 0.0)
            .map(|(i, m)| (i as u32, m))
            .expect("find attack beast");
        let atk_base = pd
            .assemble_and_calc(
                &BuildAssemblyRequest {
                    class_id: 2,
                    character_level: 95,
                    main_gem_idx: tc_idx,
                    main_gem_level: 20,
                    main_gem_quality: 0,
                    main_minion_idx: atk_beast_idx,
                    main_active_count: 1,
                    ..BuildAssemblyRequest::default()
                },
                &mut env,
                &mut scratch,
            )
            .expect("calc attack beast base");
        let atk_cd = pd
            .assemble_and_calc(
                &BuildAssemblyRequest {
                    class_id: 2,
                    character_level: 95,
                    main_gem_idx: tc_idx,
                    main_gem_level: 20,
                    main_gem_quality: 0,
                    support_gem_idxs: alloc::vec![cd_idx],
                    main_minion_idx: atk_beast_idx,
                    main_active_count: 1,
                    ..BuildAssemblyRequest::default()
                },
                &mut env,
                &mut scratch,
            )
            .expect("calc attack beast + CD");
        assert!(
            atk_cd.total_dps <= atk_base.total_dps * 1.001,
            "Controlled Destruction MUST NOT grant +30% MORE hit damage to an Attack Companion: base={} cd={}",
            atk_base.total_dps,
            atk_cd.total_dps
        );
    }
}
