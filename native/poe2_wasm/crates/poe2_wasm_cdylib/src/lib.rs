//! Browser-ready `wasm32-unknown-unknown` `cdylib` exposing the zero-dependency PoE2 engine
//! core (`poe2_graph`, `poe2_sim`, `poe2_moddb`, `poe2_calcs`, `poe2_search`, `poe2_paste`)
//! over a pure `extern "C"` linear-memory ABI with ZERO external crates and ZERO host imports.

use std::alloc::{alloc, dealloc, Layout};
use std::cell::RefCell;
use std::slice;

use poe2_graph::{CsrGraph, GraphScratch};
use poe2_moddb::math_nostd::{f64_max, f64_min};
use poe2_moddb::{
    eval_delta, BaselineOutputs, BuildSnapshot, CandidateDelta, CompiledBuildDag, ConversionMatrix,
    DagParams, DeltaScratch, EvalContext, EvalStatus, Mod, ModDB, ModFlag, ModType, SkillMeta,
    WellKnownStats, DAG_OUT_COUNT, DAG_PARAM_COUNT,
};
use poe2_paste::{
    parse_clipboard_item, parsed_item_to_json, JsonWriter, ParsedItem, TemplateTable,
};
use poe2_search::default_boss_params;
use poe2_sim::{aggregate_boss_results, sim_boss_suite_item, BossTrialParams, BossTrialResult};

pub const WASM_ABI_VERSION: u32 = 1;

#[cfg(feature = "embed-templates")]
static EMBEDDED_PASTE_BIN: &[u8] = include_bytes!("../../../data/paste_templates.bin");

thread_local! {
    static PASTE_TABLE: RefCell<Option<TemplateTable>> = const { RefCell::new(None) };
}

fn with_paste_table<R, F: FnOnce(&TemplateTable) -> R>(f: F) -> Result<R, i32> {
    PASTE_TABLE.with(|cell| {
        let mut borrow = cell.borrow_mut();
        if borrow.is_none() {
            #[cfg(feature = "embed-templates")]
            {
                let tbl = TemplateTable::from_bytes(EMBEDDED_PASTE_BIN).map_err(|_| -3)?;
                *borrow = Some(tbl);
            }
            #[cfg(not(feature = "embed-templates"))]
            {
                return Err(-3);
            }
        }
        Ok(f(borrow.as_ref().unwrap()))
    })
}

fn write_bytes_out(src: &[u8], out_ptr: u32, out_cap: u32) -> i32 {
    if out_ptr == 0 {
        return -(src.len() as i32);
    }
    if src.len() > out_cap as usize {
        return -(src.len() as i32);
    }
    unsafe {
        let dst = slice::from_raw_parts_mut(out_ptr as usize as *mut u8, src.len());
        dst.copy_from_slice(src);
    }
    src.len() as i32
}

// =========================================================================
// Linear Memory Allocator & Version Exports
// =========================================================================

/// Allocate `size` bytes aligned to 8 bytes in linear memory. Returns `0` on failure or `size == 0`.
#[no_mangle]
pub extern "C" fn wasm_alloc(size: u32) -> u32 {
    if size == 0 {
        return 0;
    }
    let layout = match Layout::from_size_align(size as usize, 8) {
        Ok(l) => l,
        Err(_) => return 0,
    };
    let ptr = unsafe { alloc(layout) };
    ptr as usize as u32
}

/// Free a buffer previously returned by `wasm_alloc(size)`.
#[no_mangle]
pub extern "C" fn wasm_free(ptr: u32, size: u32) {
    if ptr == 0 || size == 0 {
        return;
    }
    if let Ok(layout) = Layout::from_size_align(size as usize, 8) {
        unsafe {
            dealloc(ptr as usize as *mut u8, layout);
        }
    }
}

/// Return the ABI version of `poe2_accel.wasm`.
#[no_mangle]
pub extern "C" fn poe2_wasm_version() -> u32 {
    WASM_ABI_VERSION
}

/// Return the number of loaded `#`-normalized item modifier templates (lazy-loads embedded table).
#[no_mangle]
pub extern "C" fn poe2_wasm_template_count() -> u32 {
    with_paste_table(|t| t.template_count() as u32).unwrap_or(0)
}

/// Load or replace the active `POE2P01\0` template table binary from linear memory.
/// Returns template count (`>= 0`) on success, negative error code on failure.
#[no_mangle]
pub extern "C" fn poe2_wasm_paste_init(table_ptr: u32, table_len: u32) -> i32 {
    if table_ptr == 0 || table_len == 0 {
        return -1;
    }
    let bytes = unsafe { slice::from_raw_parts(table_ptr as usize as *const u8, table_len as usize) };
    match TemplateTable::from_bytes(bytes) {
        Ok(tbl) => {
            let count = tbl.template_count() as i32;
            PASTE_TABLE.with(|cell| {
                *cell.borrow_mut() = Some(tbl);
            });
            count
        }
        Err(_) => -2,
    }
}

// =========================================================================
// Binary Reader Helper
// =========================================================================

struct BinReader<'a> {
    data: &'a [u8],
    pos: usize,
}

impl<'a> BinReader<'a> {
    fn new(data: &'a [u8]) -> Self {
        Self { data, pos: 0 }
    }
    fn take(&mut self, n: usize) -> Option<&'a [u8]> {
        let end = self.pos.checked_add(n)?;
        if end > self.data.len() {
            return None;
        }
        let s = &self.data[self.pos..end];
        self.pos = end;
        Some(s)
    }
    fn u16(&mut self) -> Option<u16> {
        let b = self.take(2)?;
        Some(u16::from_le_bytes([b[0], b[1]]))
    }
    fn u32(&mut self) -> Option<u32> {
        let b = self.take(4)?;
        Some(u32::from_le_bytes([b[0], b[1], b[2], b[3]]))
    }
    fn i32(&mut self) -> Option<i32> {
        let b = self.take(4)?;
        Some(i32::from_le_bytes([b[0], b[1], b[2], b[3]]))
    }
    fn i64(&mut self) -> Option<i64> {
        let b = self.take(8)?;
        Some(i64::from_le_bytes([
            b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7],
        ]))
    }
    fn f64(&mut self) -> Option<f64> {
        let b = self.take(8)?;
        Some(f64::from_le_bytes([
            b[0], b[1], b[2], b[3], b[4], b[5], b[6], b[7],
        ]))
    }
    fn vec_u32(&mut self, n: usize) -> Option<Vec<u32>> {
        let mut v = Vec::with_capacity(n);
        for _ in 0..n {
            v.push(self.u32()?);
        }
        Some(v)
    }
    fn vec_u16(&mut self, n: usize) -> Option<Vec<u16>> {
        let mut v = Vec::with_capacity(n);
        for _ in 0..n {
            v.push(self.u16()?);
        }
        Some(v)
    }
    fn vec_u8(&mut self, n: usize) -> Option<Vec<u8>> {
        Some(self.take(n)?.to_vec())
    }
}

// =========================================================================
// 1. poe2_graph Export: poe2_wasm_graph_exchange_path
// =========================================================================

/// Run `poe2_graph::CsrGraph::exchange_path` on a packed binary request in linear memory.
///
/// Request (little-endian):
/// - `n_nodes: u32`, `n_neighbors: u32`, `n_unlock_deps: u32`
/// - `node_ids: [u32; n_nodes]`, `offsets: [u32; n_nodes + 1]`, `neighbors: [u32; n_neighbors]`
/// - `flags: [u16; n_nodes]`, `stats_len: [u8; n_nodes]`
/// - `unlock_offsets: [u32; n_nodes + 1]`, `unlock_deps: [u32; n_unlock_deps]`
/// - `n_used: u32`, `used: [u32; n_used]`, `n_bound: u32`, `bound: [u32; n_bound]`
/// - `n_locked: u32`, `locked: [u32; n_locked]`
/// - `root_id: u32`, `target_id: u32`, `budget: u32`, `largest_branch: u32`, `max_hops: i32`
///
/// Response: `[found: u32, n_added: u32, n_removed: u32, added: [u32], removed: [u32]]`.
#[no_mangle]
pub extern "C" fn poe2_wasm_graph_exchange_path(
    req_ptr: u32,
    req_len: u32,
    out_ptr: u32,
    out_cap: u32,
) -> i32 {
    if req_ptr == 0 || req_len == 0 {
        return -1;
    }
    let req = unsafe { slice::from_raw_parts(req_ptr as usize as *const u8, req_len as usize) };
    let mut r = BinReader::new(req);

    let (n_nodes, n_neighbors, n_unlock_deps) = match (r.u32(), r.u32(), r.u32()) {
        (Some(a), Some(b), Some(c)) => (a as usize, b as usize, c as usize),
        _ => return -1,
    };
    let node_ids = match r.vec_u32(n_nodes) {
        Some(v) => v,
        None => return -1,
    };
    let offsets = match r.vec_u32(n_nodes + 1) {
        Some(v) => v,
        None => return -1,
    };
    let neighbors = match r.vec_u32(n_neighbors) {
        Some(v) => v,
        None => return -1,
    };
    let flags = match r.vec_u16(n_nodes) {
        Some(v) => v,
        None => return -1,
    };
    let stats_len = match r.vec_u8(n_nodes) {
        Some(v) => v,
        None => return -1,
    };
    let unlock_offsets = match r.vec_u32(n_nodes + 1) {
        Some(v) => v,
        None => return -1,
    };
    let unlock_deps = match r.vec_u32(n_unlock_deps) {
        Some(v) => v,
        None => return -1,
    };
    let n_used = match r.u32() {
        Some(v) => v as usize,
        None => return -1,
    };
    let used = match r.vec_u32(n_used) {
        Some(v) => v,
        None => return -1,
    };
    let n_bound = match r.u32() {
        Some(v) => v as usize,
        None => return -1,
    };
    let bound = match r.vec_u32(n_bound) {
        Some(v) => v,
        None => return -1,
    };
    let n_locked = match r.u32() {
        Some(v) => v as usize,
        None => return -1,
    };
    let locked = match r.vec_u32(n_locked) {
        Some(v) => v,
        None => return -1,
    };
    let (root_id, target_id, budget, largest_branch, max_hops) =
        match (r.u32(), r.u32(), r.u32(), r.u32(), r.i32()) {
            (Some(a), Some(b), Some(c), Some(d), Some(e)) => (a, b, c, d, e),
            _ => return -1,
        };

    let graph = match CsrGraph::from_raw(
        node_ids,
        offsets,
        neighbors,
        flags,
        stats_len,
        unlock_offsets,
        unlock_deps,
    ) {
        Ok(g) => g,
        Err(_) => return -2,
    };

    let mut scratch = GraphScratch::with_capacity(graph.len());
    let hops = if max_hops >= 0 {
        Some(max_hops as u32)
    } else {
        None
    };

    let mut out_bytes = Vec::with_capacity(64);
    match graph.exchange_path(
        &used,
        &bound,
        root_id,
        target_id,
        &locked,
        budget as usize,
        largest_branch as usize,
        hops,
        None,
        &mut scratch,
    ) {
        None => {
            out_bytes.extend_from_slice(&0u32.to_le_bytes());
            out_bytes.extend_from_slice(&0u32.to_le_bytes());
            out_bytes.extend_from_slice(&0u32.to_le_bytes());
        }
        Some(res) => {
            out_bytes.extend_from_slice(&1u32.to_le_bytes());
            out_bytes.extend_from_slice(&(res.added.len() as u32).to_le_bytes());
            out_bytes.extend_from_slice(&(res.removed.len() as u32).to_le_bytes());
            for id in res.added {
                out_bytes.extend_from_slice(&id.to_le_bytes());
            }
            for id in res.removed {
                out_bytes.extend_from_slice(&id.to_le_bytes());
            }
        }
    }

    write_bytes_out(&out_bytes, out_ptr, out_cap)
}

// =========================================================================
// 2. poe2_sim Export: poe2_wasm_sim_boss_batch
// =========================================================================

/// Run a deterministic batch of `poe2_sim` boss encounters from compact item descriptors.
///
/// Request (little-endian):
/// - `n_items: u32`, `runs_per_item: u32`
/// - Per item (80 bytes = 9 `f64` + 1 `i64`):
///   `[boss_hp, player_dps, max_life, max_es, armour, phys_hit, ele_hit, chaos_hit, life_regen, seed(i64)]`
///
/// Response: `(n_items + 1)` records (last is aggregate), each 5 `f64` (40 bytes):
///   `[kill_rate, deathless_rate, one_shot_rate, mean_ttk, mean_deaths]`
#[no_mangle]
pub extern "C" fn poe2_wasm_sim_boss_batch(
    req_ptr: u32,
    req_len: u32,
    out_ptr: u32,
    out_cap: u32,
) -> i32 {
    if req_ptr == 0 || req_len < 8 {
        return -1;
    }
    let req = unsafe { slice::from_raw_parts(req_ptr as usize as *const u8, req_len as usize) };
    let mut r = BinReader::new(req);
    let n_items = match r.u32() {
        Some(v) if v > 0 => v as usize,
        _ => return -1,
    };
    let runs_per_item = match r.u32() {
        Some(v) if v > 0 => v as i32,
        _ => return -1,
    };

    let base_tpl = default_boss_params();
    let mut results = Vec::with_capacity(n_items);

    for _ in 0..n_items {
        let (boss_hp, dps, life, es, armour, p_hit, e_hit, c_hit, regen, seed) = match (
            r.f64(),
            r.f64(),
            r.f64(),
            r.f64(),
            r.f64(),
            r.f64(),
            r.f64(),
            r.f64(),
            r.f64(),
            r.i64(),
        ) {
            (
                Some(a),
                Some(b),
                Some(c),
                Some(d),
                Some(e),
                Some(f),
                Some(g),
                Some(h),
                Some(i),
                Some(s),
            ) => (a, b, c, d, e, f, g, h, i, s),
            _ => return -1,
        };
        let mut p: BossTrialParams = base_tpl;
        p.runs = runs_per_item;
        p.boss_hp = f64_max(1.0, boss_hp);
        p.damage_required = p.boss_hp;
        p.max_life = f64_max(1.0, life);
        p.max_es = f64_max(0.0, es);
        p.es_cap = p.max_es;
        p.pool = p.max_life + p.max_es;
        p.init_life = p.max_life;
        p.init_es = p.max_es;
        p.base_phys_hit = f64_max(0.0, p_hit);
        p.base_ele_hit = f64_max(0.0, e_hit);
        p.base_chaos_hit = f64_max(0.0, c_hit);
        p.phys_taken.armour = f64_max(0.0, armour);
        p.phys_taken.pool = p.pool;
        p.ele_taken.pool = p.pool;
        p.chaos_taken.pool = p.pool;
        let dt = if p.dt > 0.0 { p.dt } else { 0.1 };
        p.dt = dt;
        p.damage_tick = f64_max(1.0, dps) * dt;
        p.life_regen_tick = f64_max(0.0, regen) * dt;

        let mut res = BossTrialResult::default();
        let rc = sim_boss_suite_item(&p, seed, &mut res);
        if rc != 0 {
            return -2;
        }
        results.push(res);
    }

    let agg = aggregate_boss_results(&results);
    let mut out_bytes = Vec::with_capacity((n_items + 1) * 40);
    let push_res = |buf: &mut Vec<u8>, res: &BossTrialResult| {
        let runs_f = f64_max(1.0, res.completed_runs as f64);
        let kill_rate = (res.kills as f64) / runs_f;
        let deathless_rate = (res.first_attempt_kills as f64) / runs_f;
        let one_shot_rate = (res.one_shot_deaths as f64) / runs_f;
        let mean_ttk = if res.kills > 0 {
            res.total_kill_ttk / (res.kills as f64)
        } else {
            0.0
        };
        let mean_deaths = ((res.one_shot_deaths + res.attrition_deaths) as f64) / runs_f;
        for v in [kill_rate, deathless_rate, one_shot_rate, mean_ttk, mean_deaths] {
            buf.extend_from_slice(&v.to_le_bytes());
        }
    };
    for res in &results {
        push_res(&mut out_bytes, res);
    }
    push_res(&mut out_bytes, &agg);

    write_bytes_out(&out_bytes, out_ptr, out_cap)
}

// =========================================================================
// 3. poe2_moddb Export: poe2_wasm_moddb_eval_batch
// =========================================================================

fn make_snapshot_from_baseline16(vals: &[f64; 16]) -> BuildSnapshot {
    let mut b = BaselineOutputs::default();
    b.life = f64_max(1.0, vals[0]);
    b.energy_shield = f64_max(0.0, vals[1]);
    b.ward = f64_max(0.0, vals[2]);
    b.armour = f64_max(0.0, vals[3]);
    b.evasion = f64_max(0.0, vals[4]);
    b.spirit = vals[5];
    b.spirit_unreserved = vals[5];
    b.mana_regen_recovery = f64_max(0.0, vals[6]);
    b.total_dps = f64_max(1.0, vals[7]);
    b.combined_dps = b.total_dps;
    b.crit_chance = vals[8];
    b.crit_multiplier = f64_max(1.0, vals[9]);
    b.accuracy_hit_chance = f64_max(1.0, vals[11]);
    b.hit_chance = b.accuracy_hit_chance;
    b.resist = [0.0, vals[14], vals[13], vals[12], 0.0]; // [Phys, Light, Cold, Fire, Chaos]
    b.resist_total = b.resist;
    b.enemy_damage = [f64_max(100.0, vals[15]), 0.0, 0.0, 0.0, 0.0];
    b.total_ehp = b.life + b.energy_shield + b.ward;

    let mut sm = SkillMeta::default();
    sm.base_crit = f64_max(0.0, vals[10]);

    BuildSnapshot {
        stat_names: Vec::new(),
        stats: WellKnownStats::resolve(&[]),
        player_db: ModDB::default(),
        skill_db: ModDB::default(),
        enemy_db: ModDB::default(),
        ctx: EvalContext::default(),
        skill_meta: sm,
        baseline: b,
        keystones: Vec::new(),
    }
}

/// Specialize a `poe2_moddb::CompiledBuildDag` from a 16-`f64` baseline header and evaluate
/// `n_variants` of 16-`f64` parameter deltas in batch.
///
/// Request (little-endian):
/// - `n_variants: u32`, `reserved: u32`
/// - `baseline: [f64; 16]`
/// - `params: [[f64; 16]; n_variants]`
///
/// Response: `[[f64; 6]; n_variants]` (`[d_log_dps, d_log_ehp, d_log_phys, d_log_ele, d_spirit, d_mana_regen]`).
#[no_mangle]
pub extern "C" fn poe2_wasm_moddb_eval_batch(
    req_ptr: u32,
    req_len: u32,
    out_ptr: u32,
    out_cap: u32,
) -> i32 {
    if req_ptr == 0 || req_len < 8 + 16 * 8 {
        return -1;
    }
    let req = unsafe { slice::from_raw_parts(req_ptr as usize as *const u8, req_len as usize) };
    let mut r = BinReader::new(req);
    let n_variants = match r.u32() {
        Some(v) => v as usize,
        None => return -1,
    };
    let _reserved = match r.u32() {
        Some(v) => v,
        None => return -1,
    };
    let mut base16 = [0.0f64; 16];
    for slot in &mut base16 {
        *slot = match r.f64() {
            Some(v) => v,
            None => return -1,
        };
    }

    let mut params = Vec::with_capacity(n_variants);
    for _ in 0..n_variants {
        let mut p = [0.0f64; DAG_PARAM_COUNT];
        for slot in &mut p {
            *slot = match r.f64() {
                Some(v) => v,
                None => return -1,
            };
        }
        params.push(p);
    }

    let snap = make_snapshot_from_baseline16(&base16);
    let dag = CompiledBuildDag::specialize(&snap);
    let mut outs = vec![[0.0f64; DAG_OUT_COUNT]; n_variants];
    dag.eval_batch(&params, &mut outs);

    let mut out_bytes = Vec::with_capacity(n_variants * DAG_OUT_COUNT * 8);
    for row in &outs {
        for &v in row {
            out_bytes.extend_from_slice(&v.to_le_bytes());
        }
    }
    write_bytes_out(&out_bytes, out_ptr, out_cap)
}

// =========================================================================
// 4. poe2_paste Exports: parse_item & evaluate_upgrade
// =========================================================================

/// Parse raw UTF-8 PoE2 clipboard item text into deterministic JSON.
/// Returns byte length written (`>= 0`), or `-required_len` if `out_cap` is too small.
#[no_mangle]
pub extern "C" fn poe2_wasm_paste_parse_item(
    text_ptr: u32,
    text_len: u32,
    out_ptr: u32,
    out_cap: u32,
) -> i32 {
    if text_ptr == 0 && text_len > 0 {
        return -1;
    }
    let bytes = if text_len == 0 {
        &[]
    } else {
        unsafe { slice::from_raw_parts(text_ptr as usize as *const u8, text_len as usize) }
    };
    let text = match core::str::from_utf8(bytes) {
        Ok(s) => s,
        Err(_) => return -1,
    };

    match with_paste_table(|tbl| {
        let parsed = parse_clipboard_item(tbl, text);
        parsed_item_to_json(tbl, &parsed)
    }) {
        Ok(json) => write_bytes_out(json.as_bytes(), out_ptr, out_cap),
        Err(e) => e,
    }
}

/// Lightweight zero-dep extractor for numeric fields from a flat JSON object (`"key": 123.4`).
fn extract_json_f64(json: &str, key: &str, default_val: f64) -> f64 {
    let needle = format!("\"{}\"", key);
    let pos = match json.find(&needle) {
        Some(p) => p + needle.len(),
        None => return default_val,
    };
    let rest = &json[pos..];
    let colon = match rest.find(':') {
        Some(c) => c + 1,
        None => return default_val,
    };
    let after = rest[colon..].trim_start();
    let bytes = after.as_bytes();
    let mut end = 0usize;
    while end < bytes.len()
        && (bytes[end].is_ascii_digit()
            || bytes[end] == b'-'
            || bytes[end] == b'+'
            || bytes[end] == b'.'
            || bytes[end] == b'e'
            || bytes[end] == b'E')
    {
        end += 1;
    }
    if end == 0 {
        return default_val;
    }
    after[..end].parse::<f64>().unwrap_or(default_val)
}

/// Extract a JSON string field (handling `\"`, `\\`, `\n`, `\r`, `\t`).
fn extract_json_string(json: &str, key: &str) -> Option<String> {
    let needle = format!("\"{}\"", key);
    let pos = json.find(&needle)? + needle.len();
    let rest = &json[pos..];
    let colon = rest.find(':')? + 1;
    let after = rest[colon..].trim_start();
    if !after.starts_with('"') {
        return None;
    }
    let mut out = String::new();
    let mut chars = after[1..].chars();
    while let Some(ch) = chars.next() {
        match ch {
            '"' => return Some(out),
            '\\' => match chars.next()? {
                '"' => out.push('"'),
                '\\' => out.push('\\'),
                '/' => out.push('/'),
                'n' => out.push('\n'),
                'r' => out.push('\r'),
                't' => out.push('\t'),
                other => out.push(other),
            },
            c => out.push(c),
        }
    }
    None
}

fn accumulate_item_into_dag_params(
    tbl: &TemplateTable,
    item: &ParsedItem,
    sign: f64,
    is_attack: bool,
    is_spell: bool,
    params: &mut [f64; DAG_PARAM_COUNT],
    res_deltas: &mut [f64; 4], // Fire, Cold, Lightning, Chaos
    attr_deltas: &mut [f64; 3], // Str, Dex, Int
    extra_mods: &mut Vec<Mod>,
) {
    // Local armour defence contribution
    if let Some(ref ad) = item.armour_data {
        params[DagParams::D_ARMOUR_FLAT] += sign * ad.armour;
        params[DagParams::D_EVASION_FLAT] += sign * ad.evasion;
        params[DagParams::D_ES_FLAT] += sign * ad.energy_shield;
    }
    if let Some(sp) = item.spirit {
        params[DagParams::D_SPIRIT_FLAT] += sign * (sp as f64);
    }

    let skill_flags = (if is_attack { ModFlag::Attack } else { 0 })
        | (if is_spell { ModFlag::Spell } else { 0 })
        | ModFlag::Hit;

    for m in &item.mods {
        let mut signed_mod = *m;
        signed_mod.value *= sign;
        extra_mods.push(signed_mod);

        // Skip conditional/tagged mods from simple DAG approximation; `eval_delta` checks them explicitly
        if m.tag_len > 0 || m.flags != 0 && (skill_flags & m.flags) != m.flags {
            continue;
        }
        let sname = tbl.stat_name(m.stat_id);
        let v = m.value * sign;
        match (sname, m.kind()) {
            ("Life", ModType::Base) => params[DagParams::D_LIFE_FLAT] += v,
            ("Life", ModType::Inc) => params[DagParams::D_LIFE_INC_PCT] += v,
            ("EnergyShield", ModType::Base) => params[DagParams::D_ES_FLAT] += v,
            ("EnergyShield", ModType::Inc) => params[DagParams::D_ES_INC_PCT] += v,
            ("Armour", ModType::Base) => params[DagParams::D_ARMOUR_FLAT] += v,
            ("Armour", ModType::Inc) => params[DagParams::D_ARMOUR_INC_PCT] += v,
            ("Evasion", ModType::Base) => params[DagParams::D_EVASION_FLAT] += v,
            ("Evasion", ModType::Inc) => params[DagParams::D_EVASION_INC_PCT] += v,
            ("Defences", ModType::Inc) => {
                params[DagParams::D_ARMOUR_INC_PCT] += v;
                params[DagParams::D_EVASION_INC_PCT] += v;
                params[DagParams::D_ES_INC_PCT] += v;
            }
            ("Damage" | "PhysicalDamage" | "ElementalDamage" | "FireDamage" | "ColdDamage" | "LightningDamage" | "ChaosDamage", ModType::Inc) => {
                params[DagParams::D_DMG_INC_PCT] += v;
            }
            ("Damage", ModType::More) => {
                let factor = 1.0 + v * 0.01;
                if factor > 0.01 {
                    params[DagParams::D_DMG_MORE_FACTOR] *= factor;
                }
            }
            ("CritChance", ModType::Inc) => params[DagParams::D_CRIT_INC_PCT] += v,
            ("CritMultiplier", ModType::Base) => params[DagParams::D_CRIT_MULT_ADD] += v * 0.01,
            ("Speed", ModType::Inc) => params[DagParams::D_SPEED_INC_PCT] += v,
            ("Spirit", ModType::Base) => params[DagParams::D_SPIRIT_FLAT] += v,
            ("ManaRegen" | "ManaRecoveryRate" | "ManaRegenRecovery", ModType::Inc) => {
                params[DagParams::D_MANA_REGEN_INC_PCT] += v;
            }
            ("FireResist", ModType::Base) => res_deltas[0] += v,
            ("ColdResist", ModType::Base) => res_deltas[1] += v,
            ("LightningResist", ModType::Base) => res_deltas[2] += v,
            ("ChaosResist", ModType::Base) => res_deltas[3] += v,
            ("ElementalResist", ModType::Base) => {
                res_deltas[0] += v;
                res_deltas[1] += v;
                res_deltas[2] += v;
                params[DagParams::D_ALL_RES] += v;
            }
            ("Str", ModType::Base) => {
                attr_deltas[0] += v;
                // PoE2: +2 maximum Life per Strength
                params[DagParams::D_LIFE_FLAT] += v * 2.0;
            }
            ("Dex", ModType::Base) => attr_deltas[1] += v,
            ("Int", ModType::Base) => attr_deltas[2] += v,
            ("AllAttributes", ModType::Base) => {
                attr_deltas[0] += v;
                attr_deltas[1] += v;
                attr_deltas[2] += v;
                params[DagParams::D_LIFE_FLAT] += v * 2.0;
            }
            _ => {}
        }
    }
}

/// Evaluate a pasted trade item (and optional currently equipped item to replace) against a
/// baseline build snapshot using `poe2_paste` + `poe2_moddb` (`CompiledBuildDag` & `eval_delta`).
///
/// Request: UTF-8 JSON object:
/// `{ "candidate_item": "...", "old_item": "...", "life": 2500, "energy_shield": 1000,
///    "armour": 3000, "evasion": 1500, "spirit": 100, "total_dps": 50000,
///    "crit_chance": 25, "crit_multiplier": 2.5, "base_crit": 7,
///    "fire_res": 75, "cold_res": 75, "lightning_res": 75, "is_attack": 1, "is_spell": 0 }`
#[no_mangle]
pub extern "C" fn poe2_wasm_paste_evaluate_upgrade(
    req_ptr: u32,
    req_len: u32,
    out_ptr: u32,
    out_cap: u32,
) -> i32 {
    if req_ptr == 0 || req_len == 0 {
        return -1;
    }
    let bytes = unsafe { slice::from_raw_parts(req_ptr as usize as *const u8, req_len as usize) };
    let req_str = match core::str::from_utf8(bytes) {
        Ok(s) => s,
        Err(_) => return -1,
    };

    match evaluate_upgrade_json_str(req_str) {
        Ok(json) => write_bytes_out(json.as_bytes(), out_ptr, out_cap),
        Err(e) => e,
    }
}

/// Safe Rust entry point used by both WASM ABI and host tests.
pub fn parse_item_json_str(text: &str) -> Result<String, i32> {
    with_paste_table(|tbl| {
        let parsed = parse_clipboard_item(tbl, text);
        parsed_item_to_json(tbl, &parsed)
    })
}

/// Safe Rust entry point used by both WASM ABI and host tests.
pub fn evaluate_upgrade_json_str(req_str: &str) -> Result<String, i32> {
    let cand_text = match extract_json_string(req_str, "candidate_item") {
        Some(s) => s,
        None => return Err(-1),
    };
    let old_text = extract_json_string(req_str, "old_item");

    let base16: [f64; 16] = [
        extract_json_f64(req_str, "life", 2000.0),
        extract_json_f64(req_str, "energy_shield", 0.0),
        extract_json_f64(req_str, "ward", 0.0),
        extract_json_f64(req_str, "armour", 0.0),
        extract_json_f64(req_str, "evasion", 0.0),
        extract_json_f64(req_str, "spirit", 100.0),
        extract_json_f64(req_str, "mana_regen", 30.0),
        extract_json_f64(req_str, "total_dps", 10000.0),
        extract_json_f64(req_str, "crit_chance", 15.0),
        extract_json_f64(req_str, "crit_multiplier", 2.0),
        extract_json_f64(req_str, "base_crit", 7.0),
        extract_json_f64(req_str, "hit_chance", 100.0),
        extract_json_f64(req_str, "fire_res", 75.0),
        extract_json_f64(req_str, "cold_res", 75.0),
        extract_json_f64(req_str, "lightning_res", 75.0),
        extract_json_f64(req_str, "enemy_phys_hit", 2500.0),
    ];
    let is_attack = extract_json_f64(req_str, "is_attack", 1.0) != 0.0;
    let is_spell = extract_json_f64(req_str, "is_spell", 0.0) != 0.0;

    with_paste_table(|tbl| {
        let cand = parse_clipboard_item(tbl, &cand_text);
        let old = old_text
            .as_deref()
            .filter(|s| !s.trim().is_empty())
            .map(|s| parse_clipboard_item(tbl, s));

        let mut params = [0.0f64; DAG_PARAM_COUNT];
        params[DagParams::D_DMG_MORE_FACTOR] = 1.0;
        let mut res_deltas = [0.0f64; 4];
        let mut attr_deltas = [0.0f64; 3];
        let mut delta_mods = Vec::new();

        accumulate_item_into_dag_params(
            tbl,
            &cand,
            1.0,
            is_attack,
            is_spell,
            &mut params,
            &mut res_deltas,
            &mut attr_deltas,
            &mut delta_mods,
        );
        if let Some(ref o) = old {
            accumulate_item_into_dag_params(
                tbl,
                o,
                -1.0,
                is_attack,
                is_spell,
                &mut params,
                &mut res_deltas,
                &mut attr_deltas,
                &mut delta_mods,
            );
        }

        let min_ele_delta = f64_min(res_deltas[0], f64_min(res_deltas[1], res_deltas[2]));
        if min_ele_delta != 0.0 && params[DagParams::D_ALL_RES] == 0.0 {
            params[DagParams::D_ALL_RES] = min_ele_delta;
        }

        let mut snap = make_snapshot_from_baseline16(&base16);
        snap.stat_names = tbl.decoded.stat_names.clone();
        snap.stats = WellKnownStats::resolve(&snap.stat_names);
        snap.skill_meta.is_attack = is_attack;
        snap.skill_meta.is_spell = is_spell;
        snap.skill_meta.conversion = ConversionMatrix::default();

        let dag = CompiledBuildDag::specialize(&snap);
        let mut dag_out = [[0.0f64; DAG_OUT_COUNT]; 1];
        dag.eval_batch(&[params], &mut dag_out);
        let metrics = dag_out[0];

        // Use `poe2_calcs::armour_reduction_f` for exact armour DR preview delta
        let base_armour_dr = poe2_calcs::armour_reduction_f(base16[3], base16[15]);
        let new_armour_dr = poe2_calcs::armour_reduction_f(
            f64_max(0.0, base16[3] + params[DagParams::D_ARMOUR_FLAT]),
            base16[15],
        );

        let cdelta = CandidateDelta {
            add_mods: delta_mods,
            add_tags: cand.tags.clone(),
            add_var_lists: Vec::new(),
            add_ramps: Vec::new(),
            skip_base_indices: Vec::new(),
            skip_source_ids: Vec::new(),
            touches_keystone: false,
            touches_jewel_socket: false,
            touches_weapon: cand.weapon_data.is_some(),
            touches_skill_grant: false,
            has_unsupported_parse: cand.has_unrecognized()
                || old.as_ref().map(|o| o.has_unrecognized()).unwrap_or(false),
        };
        let mut scratch = DeltaScratch::default();
        let delta_eval = eval_delta(&snap, &cdelta, &mut scratch);

        let dps_pct = (metrics[0].exp() - 1.0) * 100.0;
        let ehp_pct = (metrics[1].exp() - 1.0) * 100.0;
        let has_unrecognized = cand.has_unrecognized()
            || old.as_ref().map(|o| o.has_unrecognized()).unwrap_or(false);
        let needs_oracle = has_unrecognized || delta_eval.status == EvalStatus::NeedsOracle;

        let mut w = JsonWriter::with_capacity(2048);
        w.buf.push('{');
        w.key("d_log_dps");
        w.push_f64(metrics[0]);
        w.buf.push(',');
        w.key("d_log_ehp");
        w.push_f64(metrics[1]);
        w.buf.push(',');
        w.key("d_log_phys");
        w.push_f64(metrics[2]);
        w.buf.push(',');
        w.key("d_log_ele");
        w.push_f64(metrics[3]);
        w.buf.push(',');
        w.key("d_spirit");
        w.push_f64(metrics[4]);
        w.buf.push(',');
        w.key("d_mana_regen");
        w.push_f64(metrics[5]);
        w.buf.push(',');
        w.key("dps_pct_change");
        w.push_f64(dps_pct);
        w.buf.push(',');
        w.key("ehp_pct_change");
        w.push_f64(ehp_pct);
        w.buf.push(',');
        w.key("d_armour_dr_pct");
        w.push_f64((new_armour_dr - base_armour_dr) * 100.0);
        w.buf.push(',');
        w.key("d_life_flat");
        w.push_f64(params[DagParams::D_LIFE_FLAT]);
        w.buf.push(',');
        w.key("d_es_flat");
        w.push_f64(params[DagParams::D_ES_FLAT]);
        w.buf.push(',');
        w.key("d_armour_flat");
        w.push_f64(params[DagParams::D_ARMOUR_FLAT]);
        w.buf.push(',');
        w.key("d_evasion_flat");
        w.push_f64(params[DagParams::D_EVASION_FLAT]);
        w.buf.push(',');
        w.key("d_fire_res");
        w.push_f64(res_deltas[0]);
        w.buf.push(',');
        w.key("d_cold_res");
        w.push_f64(res_deltas[1]);
        w.buf.push(',');
        w.key("d_lightning_res");
        w.push_f64(res_deltas[2]);
        w.buf.push(',');
        w.key("d_chaos_res");
        w.push_f64(res_deltas[3]);
        w.buf.push(',');
        w.key("has_unrecognized");
        w.push_bool(has_unrecognized);
        w.buf.push(',');
        w.key("needs_oracle");
        w.push_bool(needs_oracle);
        w.buf.push(',');
        w.key("guard_flags");
        w.push_u64(delta_eval.guard_reasons.0 as u64);
        w.buf.push(',');
        w.key("unrecognized_lines");
        w.buf.push('[');
        for (i, u) in cand.unrecognized_lines.iter().enumerate() {
            if i > 0 {
                w.buf.push(',');
            }
            w.push_str_escaped(u);
        }
        w.buf.push_str("],");
        w.key("candidate");
        w.buf.push_str(&parsed_item_to_json(tbl, &cand));
        w.buf.push('}');
        w.buf
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_wasm_abi_version_and_template_count() {
        assert_eq!(poe2_wasm_version(), WASM_ABI_VERSION);
        assert!(poe2_wasm_template_count() >= 5000);
    }

    #[test]
    fn test_wasm_parse_and_upgrade_eval() {
        let raw = "Item Class: Rings\nRarity: Rare\nTest Band\nAmethyst Ring\n--------\nItem Level: 80\n--------\n+12% to Chaos Resistance (implicit)\n--------\n+90 to maximum Life\n+40% to Fire Resistance\n";
        let json = parse_item_json_str(raw).unwrap();
        assert!(json.contains("\"base_name\":\"Amethyst Ring\""));
        assert!(json.contains("\"stat\":\"Life\""));
        assert!(json.contains("\"unrecognized_lines\":[]"));

        let req = r#"{"candidate_item":"Item Class: Rings\nRarity: Rare\nTest Band\nAmethyst Ring\n--------\nItem Level: 80\n--------\n+90 to maximum Life\n20% increased Fire Damage\n","life":2000,"total_dps":50000,"is_attack":1}"#;
        let eval_json = evaluate_upgrade_json_str(req).unwrap();
        assert!(eval_json.contains("\"has_unrecognized\":false"));
        assert!(eval_json.contains("\"d_life_flat\":90"));
    }

    #[test]
    fn test_dag_eval_direct() {
        let base16 = [
            2500.0, 500.0, 0.0, 4000.0, 1000.0, 100.0, 40.0, 50000.0, 30.0, 2.5, 7.0, 100.0, 75.0,
            75.0, 75.0, 2500.0,
        ];
        let snap = make_snapshot_from_baseline16(&base16);
        let dag = CompiledBuildDag::specialize(&snap);
        let mut p = [0.0f64; DAG_PARAM_COUNT];
        p[DagParams::D_LIFE_FLAT] = 100.0;
        p[DagParams::D_DMG_INC_PCT] = 20.0;
        p[DagParams::D_DMG_MORE_FACTOR] = 1.0;
        let mut out = [[0.0f64; DAG_OUT_COUNT]; 1];
        dag.eval_batch(&[p], &mut out);
        assert!(out[0][0] > 0.0, "d_log_dps should be positive");
        assert!(out[0][1] > 0.0, "d_log_ehp should be positive");
    }
}
