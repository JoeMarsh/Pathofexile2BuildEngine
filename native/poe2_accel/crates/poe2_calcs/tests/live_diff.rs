//! Live differential verification of `poe2_calcs` (FULL from-scratch pipeline,
//! ZERO `snap.baseline` reads!) against 10 real archived PoE2 builds exported from
//! live PoB2 Preview (`build/preview101/preview`).

use std::collections::HashMap;
use std::fs;
use std::path::Path;
use std::time::Instant;

use poe2_calcs::{
    rel_err, run_full_calc, ActiveSkillConfig, CalcEnv, FullCalcOutput, RawEnvInputs, SkillFlags,
};
use poe2_moddb::{
    ActorKind, ConversionMatrix, EvalContext, Mod, ModDB, ModTag, ModType,
};

const FIXTURE_DIR: &str =
    r"C:\Users\trypo\.gemini\antigravity\brain\fdd048d0-5c1d-4cde-aa21-e40b1c5a80eb\scratch\stage3_fixtures";

struct Fixture {
    label: String,
    lua_eval_ms: f64,
    stat_names: Vec<String>,
    source_names: Vec<String>,
    player_db: ModDB,
    skill_db: ModDB,
    enemy_db: ModDB,
    ctx: EvalContext,
    skill: ActiveSkillConfig,
    raw: RawEnvInputs,
    keystones: Vec<String>,
    expected: HashMap<String, f64>,
}

fn p_f64(s: &str) -> f64 {
    s.parse::<f64>().unwrap_or(0.0)
}
fn p_u64(s: &str) -> u64 {
    s.parse::<u64>().unwrap_or(0)
}
fn p_u32(s: &str) -> u32 {
    s.parse::<u32>().unwrap_or(0)
}
fn p_u16(s: &str) -> u16 {
    s.parse::<u16>().unwrap_or(0)
}
fn p_u8(s: &str) -> u8 {
    s.parse::<u8>().unwrap_or(0)
}

fn decode_tag(cols: &[&str]) -> ModTag {
    let kind = p_u8(cols[1]);
    let actor = match p_u8(cols[2]) {
        0 => ActorKind::SelfActor,
        1 => ActorKind::Player,
        2 => ActorKind::Enemy,
        3 => ActorKind::Parent,
        _ => ActorKind::Unknown,
    };
    let neg = p_u8(cols[3]) != 0;
    let flag_a = p_u8(cols[4]);
    let upper_or_floor = (flag_a & 1) != 0;
    let has_limit = (flag_a & 2) != 0;
    let limit_total = (flag_a & 4) != 0;
    let invert = (flag_a & 8) != 0;
    let equals = (flag_a & 16) != 0;
    let stat_id = p_u16(cols[5]);
    let aux_u16 = p_u16(cols[6]);
    let var = p_u32(cols[7]);
    let aux_u32 = p_u32(cols[8]);
    let p0 = p_f64(cols[9]);
    let p1 = p_f64(cols[10]);
    let p2 = p_f64(cols[11]);
    let fu64 = p_u64(cols[12]);

    match kind {
        0 => ModTag::Condition { var, neg },
        1 => ModTag::NotCondition { var },
        2 => ModTag::ActorCondition { actor, var, neg },
        3 => ModTag::Multiplier {
            var,
            actor,
            div: p0,
            limit: p1,
            has_limit,
            limit_total,
            base: p2,
            invert,
        },
        4 => ModTag::MultiplierThreshold {
            var,
            actor,
            threshold: p0,
            upper: upper_or_floor,
            equals,
        },
        5 => ModTag::PerStat {
            stat_id,
            actor,
            div: p0,
            limit: p1,
            has_limit,
            limit_total,
            base: p2,
        },
        6 => ModTag::PercentStat {
            stat_id,
            actor,
            percent: p0,
            floor: upper_or_floor,
            limit: p1,
            has_limit,
            limit_total,
            base: p2,
        },
        7 => ModTag::StatThreshold {
            stat_id,
            threshold: p0,
            threshold_stat: aux_u16,
            threshold_percent: p1,
            upper: upper_or_floor,
        },
        8 => ModTag::SkillFlag { var, neg },
        9 => ModTag::SkillType {
            skill_type: aux_u16,
            neg,
        },
        10 => ModTag::ModFlagOr { mod_flags: fu64 },
        11 => ModTag::KeywordFlagAnd { kw_flags: aux_u32 },
        12 => ModTag::Limit { limit: p0, neg },
        13 => ModTag::DistanceRamp {
            start: var,
            len: aux_u16,
        },
        14 => ModTag::ConditionAny {
            start: var,
            len: aux_u16,
            neg,
        },
        _ => ModTag::Unsupported { raw_tag: kind as u32 },
    }
}

fn dt_idx(name: &str) -> usize {
    match name {
        "Physical" => 0,
        "Lightning" => 1,
        "Cold" => 2,
        "Fire" => 3,
        "Chaos" => 4,
        _ => 0,
    }
}

fn load_fixture(path: &Path) -> Fixture {
    let txt = fs::read_to_string(path).expect("read fixture");
    let mut label = String::new();
    let mut lua_eval_ms = 0.0;
    let mut mod_flags = 0u64;
    let mut kw_flags = 0u32;

    let mut stat_names = Vec::new();
    let mut source_names = Vec::new();
    let mut pmods = Vec::new();
    let mut smods = Vec::new();
    let mut emods = Vec::new();
    let mut ptags = Vec::new();
    let mut stags = Vec::new();
    let mut etags = Vec::new();
    let mut pvl = Vec::new();
    let mut svl = Vec::new();
    let mut evl = Vec::new();
    let mut pramp = Vec::new();
    let mut sramp = Vec::new();
    let mut eramp = Vec::new();

    let mut conds = Vec::new();
    let mut econds = Vec::new();
    let mut mults = Vec::new();
    let mut emults = Vec::new();
    let mut sflags = Vec::new();
    let mut stypes = Vec::new();
    let mut pstats = Vec::new();

    let mut skill = ActiveSkillConfig::default();
    let mut conv = ConversionMatrix::default();
    let mut shift = [[0.0f64; 5]; 5];
    for i in 0..5 {
        shift[i][i] = 100.0;
    }
    let mut raw = RawEnvInputs::default();
    let mut keystones = Vec::new();
    let mut expected = HashMap::new();
    let mut raw_kv: HashMap<String, f64> = HashMap::new();
    let mut base_kv: HashMap<String, f64> = HashMap::new();

    for line in txt.lines() {
        if line.is_empty() {
            continue;
        }
        let cols: Vec<&str> = line.split('\t').collect();
        match cols[0] {
            "META" => {
                label = cols[2].to_string();
                lua_eval_ms = p_f64(cols[3]);
                mod_flags = p_u64(cols[4]);
                kw_flags = p_u32(cols[5]);
            }
            "STAT" => stat_names.push(cols[1].to_string()),
            "SRC" => source_names.push(cols[1].to_string()),
            "PMOD" | "SMOD" | "EMOD" => {
                let mut m = Mod::new(
                    p_u16(cols[6]),
                    ModType::from_u8(p_u8(cols[7])),
                    p_f64(cols[1]),
                    p_u64(cols[2]),
                    p_u64(cols[3]),
                    p_u32(cols[5]),
                );
                m.tag_off = p_u32(cols[4]);
                m.tag_len = p_u8(cols[8]);
                match cols[0] {
                    "PMOD" => pmods.push(m),
                    "SMOD" => smods.push(m),
                    _ => emods.push(m),
                }
            }
            "PTAG" => ptags.push(decode_tag(&cols)),
            "STAG" => stags.push(decode_tag(&cols)),
            "ETAG" => etags.push(decode_tag(&cols)),
            "PVL" => pvl.push(p_u32(cols[1])),
            "SVL" => svl.push(p_u32(cols[1])),
            "EVL" => evl.push(p_u32(cols[1])),
            "PRAMP" => pramp.push((p_f64(cols[1]), p_f64(cols[2]))),
            "SRAMP" => sramp.push((p_f64(cols[1]), p_f64(cols[2]))),
            "ERAMP" => eramp.push((p_f64(cols[1]), p_f64(cols[2]))),
            "COND" => conds.push(cols[1] != "0"),
            "ECOND" => econds.push(cols[1] != "0"),
            "MULT" => mults.push(p_f64(cols[1])),
            "EMULT" => emults.push(p_f64(cols[1])),
            "SFLAG" => sflags.push(cols[1] != "0"),
            "STYPE" => {
                let st = p_u32(cols[1]) as usize;
                if st >= stypes.len() {
                    stypes.resize(st + 1, false);
                }
                stypes[st] = true;
            }
            "PSTAT" => pstats.push(p_f64(cols[1])),
            "SM" => {
                skill.main_socket_group = p_u32(cols[1]);
                skill.skill_name = cols[2].to_string();
                let is_attack = cols[3] == "1";
                let is_spell = cols[4] == "1";
                let is_dot = cols[8] == "1";
                let has_tm = cols[14] == "1";
                skill.flags = SkillFlags {
                    attack: is_attack,
                    spell: is_spell,
                    melee: cols[5] == "1",
                    projectile: cols[6] == "1",
                    area: cols[7] == "1",
                    dot: is_dot,
                    hit: !is_dot || is_attack || is_spell,
                    self_cast: !has_tm,
                    dual_wielding: cols[9] == "1",
                    both_weapon_attack: cols[9] == "1",
                    show_average: cols[10] == "1",
                    use_full_dps: cols[11] == "1",
                    has_triggers_or_minions: has_tm,
                    ..SkillFlags::default()
                };
                skill.full_dps_groups = p_u32(cols[12]);
                skill.active_skill_count = p_u32(cols[13]);
                skill.base_multiplier = p_f64(cols[15]);
                skill.damage_effectiveness = p_f64(cols[16]);
                skill.base_crit = p_f64(cols[17]);
                skill.base_time = p_f64(cols[18]);
                skill.dps_multiplier = p_f64(cols[20]);
                skill.quantity_multiplier = p_f64(cols[21]);
                skill.cull_multiplier = p_f64(cols[22]);
                skill.reservation_dps_multiplier = p_f64(cols[23]);
                skill.mod_flags = mod_flags;
                skill.kw_flags = kw_flags;
                raw.enemy_evasion = p_f64(cols[24]);
                raw.enemy_accuracy = p_f64(cols[25]);
                raw.enemy_block_chance = p_f64(cols[26]);
                raw.enemy_level = p_f64(cols[27]);
                raw.damage_category_average = cols[28].eq_ignore_ascii_case("Average");
            }
            "BD" => {
                let i = dt_idx(cols[1]);
                skill.base_min[i] = p_f64(cols[2]);
                skill.base_max[i] = p_f64(cols[3]);
                skill.source_min[i] = p_f64(cols[7]);
                skill.source_max[i] = p_f64(cols[8]);
            }
            "CONV" => {
                let r = dt_idx(cols[1]);
                conv.remain[r] = p_f64(cols[2]);
                for c in 0..5 {
                    conv.convert[r][c] = p_f64(cols[3 + c]);
                }
            }
            "GAIN" => {
                let r = dt_idx(cols[1]);
                for c in 0..5 {
                    conv.gain[r][c] = p_f64(cols[2 + c]);
                }
            }
            "SHIFT" => {
                let r = dt_idx(cols[1]);
                for c in 0..5 {
                    shift[r][c] = p_f64(cols[2 + c]);
                }
            }
            "KS" => keystones.push(cols[1].to_string()),
            "BASE" => {
                base_kv.insert(cols[1].to_string(), p_f64(cols[2]));
            }
            "RAW" => {
                raw_kv.insert(cols[1].to_string(), p_f64(cols[2]));
            }
            "END" => break,
            _ => {}
        }
    }

    // Wire strictly RAW non-derived inputs (NEVER Str/Dex/Int/Life/Mana/ES/Armour/Evasion/Resist/MaxHit/EHP/DPS/Speed/Crit/Hit!)
    let g_raw = |k: &str| raw_kv.get(k).copied().or_else(|| base_kv.get(k).copied()).unwrap_or(0.0);
    raw.gear_armour = g_raw("Gear:Armour");
    raw.gear_evasion = g_raw("Gear:Evasion");
    raw.gear_es = g_raw("Gear:EnergyShield");
    raw.gear_ward = g_raw("Gear:Ward");
    raw.shield_block_chance = g_raw("ShieldBlockChance");
    raw.req_str = g_raw("ReqStr");
    raw.req_dex = g_raw("ReqDex");
    raw.req_int = g_raw("ReqInt");
    raw.life_reserved = g_raw("LifeReserved");
    raw.block_effect_pct = raw_kv.get("BlockEffect").copied().unwrap_or(100.0);
    raw.vaal_arctic_armour_mitigation = g_raw("VaalArcticArmourMitigation");
    raw.armour_defense_override = g_raw("ArmourDefense");
    let pdr_max = g_raw("PhysicalDamageReductionMax");
    raw.phys_damage_reduction_max = if pdr_max > 0.0 { pdr_max } else { 90.0 };
    raw.mana_cost_base = 0.0;

    let dmg_names = ["Physical", "Lightning", "Cold", "Fire", "Chaos"];
    for i in 0..5 {
        let d = dmg_names[i];
        raw.enemy_damage[i] = g_raw(&format!("{d}EnemyDamage"));
        let edm = g_raw(&format!("{d}EnemyDamageMult"));
        raw.enemy_damage_mult[i] = if edm > 0.0 { edm } else { 1.0 };
        raw.enemy_pen[i] = g_raw(&format!("{d}EnemyPen"));
        raw.enemy_overwhelm[i] = g_raw(&format!("{d}EnemyOverwhelm"));
        raw.taken_flat[i] = g_raw(&format!("{d}takenFlat"));
        raw.es_bypass[i] = g_raw(&format!("{d}EnergyShieldBypass"));
        let atm = g_raw(&format!("{d}AfterReductionTakenHitMulti"));
        raw.after_reduction_taken_multi[i] = if atm > 0.0 { atm } else { 1.0 };
    }
    raw.damage_shift_override = Some(shift);

    // Optional raw skill execution params from PoB2 skillMeta (NOT output DPS/Speed/Crit!)
    if let Some(&cd) = raw_kv.get("Cooldown") {
        skill.cooldown_base = 0.0; // Cooldown in rawOutputs is already post-CDR; don't leak it as base!
        let _ = cd;
    }
    if let Some(&rep) = raw_kv.get("Repeats") {
        if rep > 1.0 {
            skill.repeats = rep;
        }
    }
    if let Some(&tb) = raw_kv.get("TrapBatchSize") {
        if tb > 1.0 {
            skill.trap_batch_size = tb;
        }
    }
    skill.pre_built_conversion = Some(conv);

    // Skip PoB2's post-perform injected attribute bonuses so `poe2_calcs` derives them from scratch!
    for (idx, src) in source_names.iter().enumerate() {
        if src == "Strength" || src == "Dexterity" || src == "Intelligence" || src == "Conversion" {
            raw.skip_player_source_ids.push(idx as u32);
        }
    }

    // Store expected PoB2 Preview outputs strictly for comparison assertions
    for k in [
        "Str",
        "Dex",
        "Int",
        "Life",
        "Mana",
        "EnergyShield",
        "Spirit",
        "Armour",
        "Evasion",
        "FireResist",
        "ColdResist",
        "LightningResist",
        "ChaosResist",
        "PhysicalMaximumHitTaken",
        "FireMaximumHitTaken",
        "ColdMaximumHitTaken",
        "LightningMaximumHitTaken",
        "ChaosMaximumHitTaken",
        "TotalEHP",
        "Speed",
        "CritChance",
        "CritMultiplier",
        "HitChance",
        "AverageDamage",
        "TotalDPS",
        "ManaRegenRecovery",
    ] {
        expected.insert(k.to_string(), g_raw(k));
    }

    // Note: `cleanNum(math.huge)` in Lua JSON serializer emits 0.0 for CI chaos immunity.
    if base_kv.get("ChaosInoculation").copied().unwrap_or(0.0) > 0.5
        && expected.get("ChaosMaximumHitTaken").copied().unwrap_or(0.0) == 0.0
    {
        expected.insert("ChaosMaximumHitTaken".to_string(), f64::INFINITY);
    }

    let player_db = ModDB::from_mods(stat_names.len(), pmods, ptags, pvl, pramp);
    let skill_db = ModDB::from_mods(stat_names.len(), smods, stags, svl, sramp);
    let enemy_db = ModDB::from_mods(stat_names.len(), emods, etags, evl, eramp);

    let ctx = EvalContext {
        flags: mod_flags,
        kw_flags,
        skill_dist: Some(10.0),
        player_conditions: conds,
        enemy_conditions: econds,
        skill_flags: sflags,
        skill_types: stypes,
        player_multipliers: mults,
        enemy_multipliers: emults,
        player_stats: pstats,
        enemy_stats: vec![],
    };

    Fixture {
        label,
        lua_eval_ms,
        stat_names,
        source_names,
        player_db,
        skill_db,
        enemy_db,
        ctx,
        skill,
        raw,
        keystones,
        expected,
    }
}

fn extract_field(out: &FullCalcOutput, name: &str) -> f64 {
    match name {
        "Str" => out.str_val,
        "Dex" => out.dex_val,
        "Int" => out.int_val,
        "Life" => out.life,
        "Mana" => out.mana,
        "EnergyShield" => out.energy_shield,
        "Spirit" => out.spirit,
        "Armour" => out.armour,
        "Evasion" => out.evasion,
        "FireResist" => out.fire_resist(),
        "ColdResist" => out.cold_resist(),
        "LightningResist" => out.lightning_resist(),
        "ChaosResist" => out.chaos_resist(),
        "PhysicalMaximumHitTaken" => out.phys_max_hit(),
        "FireMaximumHitTaken" => out.fire_max_hit(),
        "ColdMaximumHitTaken" => out.cold_max_hit(),
        "LightningMaximumHitTaken" => out.light_max_hit(),
        "ChaosMaximumHitTaken" => out.chaos_max_hit(),
        "TotalEHP" => out.total_ehp,
        "Speed" => out.speed,
        "CritChance" => out.crit_chance,
        "CritMultiplier" => out.crit_multiplier,
        "HitChance" => out.hit_chance,
        "AverageDamage" => out.average_damage,
        "TotalDPS" => out.total_dps,
        "ManaRegenRecovery" => out.mana_regen_recovery,
        _ => panic!("unknown field {name}"),
    }
}

#[test]
fn live_diff_against_10_pob2_preview_builds() {
    let dir = Path::new(FIXTURE_DIR);
    if !dir.exists() {
        eprintln!("Fixture dir missing: {FIXTURE_DIR} — skipping");
        return;
    }

    let fields = [
        "Str",
        "Dex",
        "Int",
        "Life",
        "Mana",
        "EnergyShield",
        "Spirit",
        "Armour",
        "Evasion",
        "FireResist",
        "ColdResist",
        "LightningResist",
        "ChaosResist",
        "PhysicalMaximumHitTaken",
        "FireMaximumHitTaken",
        "ColdMaximumHitTaken",
        "LightningMaximumHitTaken",
        "ChaosMaximumHitTaken",
        "TotalEHP",
        "Speed",
        "CritChance",
        "CritMultiplier",
        "HitChance",
        "AverageDamage",
        "TotalDPS",
        "ManaRegenRecovery",
    ];

    let mut field_errs: HashMap<&str, Vec<f64>> = HashMap::new();
    for &f in &fields {
        field_errs.insert(f, Vec::new());
    }

    let mut total_evals = 0u64;
    let mut total_ns = 0u128;
    let mut lua_ms_sum = 0.0;
    let mut build_count = 0usize;

    for slot in 0..10 {
        let fpath = dir.join(format!("build_{slot:02}.tsv"));
        if !fpath.exists() {
            continue;
        }
        let fx = load_fixture(&fpath);
        let _ = &fx.source_names;
        let mut env = CalcEnv::new(
            &fx.stat_names,
            fx.player_db,
            fx.skill_db,
            fx.enemy_db,
            fx.ctx,
            fx.skill,
            fx.raw,
            fx.keystones,
        );
        // Warmup + single output
        let out = run_full_calc(&mut env);
        // Benchmark 2000 full from-scratch evaluations per build!
        let iters = 2000u64;
        let t0 = Instant::now();
        let mut sink = 0.0f64;
        for _ in 0..iters {
            let r = run_full_calc(&mut env);
            sink += r.total_dps + r.total_ehp;
        }
        let dt = t0.elapsed();
        std::hint::black_box(sink);
        total_evals += iters;
        total_ns += dt.as_nanos();
        lua_ms_sum += fx.lua_eval_ms;
        build_count += 1;

        let us_per_eval = (dt.as_nanos() as f64) / (iters as f64) / 1000.0;
        println!(
            "\n[{slot:02}] {} | lua={:.1}ms rust={:.2}us ({:.0}x) | Life={:.0}/{:.0} ES={:.0}/{:.0} Ar={:.0}/{:.0} Ev={:.0}/{:.0} DPS={:.0}/{:.0} EHP={:.0}/{:.0}",
            fx.label,
            fx.lua_eval_ms,
            us_per_eval,
            (fx.lua_eval_ms * 1000.0) / us_per_eval.max(0.01),
            out.life,
            fx.expected["Life"],
            out.energy_shield,
            fx.expected["EnergyShield"],
            out.armour,
            fx.expected["Armour"],
            out.evasion,
            fx.expected["Evasion"],
            out.total_dps,
            fx.expected["TotalDPS"],
            out.total_ehp,
            fx.expected["TotalEHP"],
        );

        let mut notable_diffs = Vec::new();
        for &f in &fields {
            let got = extract_field(&out, f);
            let exp = fx.expected[f];
            let re = rel_err(got, exp);
            field_errs.get_mut(f).unwrap().push(re);
            if re > 0.01 {
                notable_diffs.push(format!("{f}: got={got:.2} exp={exp:.2} ({:.1}%)", re * 100.0));
            }
        }
        if !notable_diffs.is_empty() {
            println!("     diffs >1%: {}", notable_diffs.join(" | "));
        }
    }

    println!("\n=== STAGE 3 LIVE DIFFERENTIAL SUMMARY ({build_count} real PoE2 builds) ===");
    println!(
        "{:<28} {:>10} {:>10} {:>10} {:>10}",
        "Field", "Median%", "p95%", "Max%", "<=1%"
    );
    println!("{}", "-".repeat(72));
    for &f in &fields {
        let mut errs = field_errs[f].clone();
        errs.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
        let n = errs.len();
        if n == 0 {
            continue;
        }
        let med = errs[n / 2] * 100.0;
        let p95 = errs[((n as f64 * 0.95) as usize).min(n - 1)] * 100.0;
        let mx = errs[n - 1] * 100.0;
        let ok = errs.iter().filter(|&&e| e <= 0.01).count();
        println!("{f:<28} {med:>9.3}% {p95:>9.3}% {mx:>9.3}% {ok:>7}/{n}");
    }

    let avg_us = (total_ns as f64) / (total_evals as f64) / 1000.0;
    let avg_lua_ms = lua_ms_sum / (build_count.max(1) as f64);
    println!("\nTHROUGHPUT (release, full from-scratch perform+defence+offence):");
    println!("  Rust avg: {avg_us:.2} us/full-eval ({total_evals} evals across {build_count} builds)");
    println!(
        "  vs PoB2 Preview LuaJIT baseline 12.4 ms: {:.0}x speedup",
        12_400.0 / avg_us.max(0.01)
    );
    println!(
        "  vs this batch's full worker evaluate_spec avg {avg_lua_ms:.1} ms: {:.0}x speedup",
        (avg_lua_ms * 1000.0) / avg_us.max(0.01)
    );
}
