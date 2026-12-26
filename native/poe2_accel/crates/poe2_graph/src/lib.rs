//! Pure-Rust `#![no_std]` + `alloc` flat-CSR passive tree graph solver.
//!
//! Designed for zero-dependency WASM and native FFI usage with deterministic
//! canonical tie-breaking matching NetworkX on sorted `node_id` graphs.

#![no_std]

extern crate alloc;

use alloc::vec;
use alloc::vec::Vec;
use core::cmp::Ordering;

/// Class starting node (`isClassStart`).
pub const FLAG_CLASS_START: u16 = 1 << 0;
/// Keystone node (`isKeystone`).
pub const FLAG_KEYSTONE: u16 = 1 << 1;
/// Multiple-choice option node (`isMultipleChoiceOption`).
pub const FLAG_MULTIPLE_CHOICE_OPTION: u16 = 1 << 2;
/// Jewel socket node (`isJewelSocket`).
pub const FLAG_JEWEL_SOCKET: u16 = 1 << 3;
/// Travel attribute node (`isAttribute`).
pub const FLAG_ATTRIBUTE: u16 = 1 << 4;
/// Notable node (`isNotable`).
pub const FLAG_NOTABLE: u16 = 1 << 5;
/// Contains a jewel socket (`containJewelSocket`).
pub const FLAG_CONTAIN_JEWEL_SOCKET: u16 = 1 << 6;
/// Ascendancy node (`isAscendancyStart` or has `ascendancyName`).
pub const FLAG_ASCENDANCY: u16 = 1 << 7;
/// Protected on the shared trunk (`is_trunk_protected_node(node)`).
pub const FLAG_TRUNK_PROTECTED: u16 = 1 << 8;
/// Optional companion bit: when set alongside `FLAG_TRUNK_PROTECTED` (and no hard
/// structural flag is set), marks a node that is only trunk-protected because of an
/// inherent attribute stat line, allowing it as the target of `exchange_main_set_path`
/// (`is_trunk_protected_node(node, allow_attribute_bridge=True) == False`).
pub const FLAG_ALLOW_ATTR_BRIDGE: u16 = 1 << 9;

const UNSAFE_EXCHANGE_BRIDGE_FLAGS: u16 =
    FLAG_CLASS_START | FLAG_KEYSTONE | FLAG_MULTIPLE_CHOICE_OPTION | FLAG_JEWEL_SOCKET;

const UNREMOVABLE_EXCHANGE_LEAF_FLAGS: u16 =
    FLAG_KEYSTONE | FLAG_JEWEL_SOCKET | FLAG_ATTRIBUTE | FLAG_CONTAIN_JEWEL_SOCKET;

const HARD_TRUNK_FLAGS: u16 = FLAG_CLASS_START
    | FLAG_KEYSTONE
    | FLAG_JEWEL_SOCKET
    | FLAG_CONTAIN_JEWEL_SOCKET
    | FLAG_ASCENDANCY
    | FLAG_ATTRIBUTE;

const NONE_IDX: u32 = u32::MAX;

/// Result of a connected leaf-for-path swap (`exchange_path` or `exchange_main_set_path`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExchangePathResult {
    /// Node IDs added in path order (excluding the starting core/branch anchor, including target).
    pub added: Vec<u32>,
    /// Node IDs removed, sorted ascending by `node_id`.
    pub removed: Vec<u32>,
}

/// Connectivity and count status for a single weapon set (`0` = shared/explicit set 0, `1..=3` = weapon sets).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SetConnectivityStatus {
    pub set_id: u8,
    pub branch_count: usize,
    pub active_count: usize,
    pub connected: bool,
}

/// Per-set connectivity report for weapon sets `0, 1, 2, 3`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TreeConnectivityReport {
    pub sets: [SetConnectivityStatus; 4],
}

impl TreeConnectivityReport {
    /// Returns `true` if core and all weapon-set branches (`0..=3`) are connected to the root.
    #[inline]
    pub fn is_all_connected(&self) -> bool {
        self.sets.iter().all(|s| s.connected)
    }
}

/// Result of `solve_mwcs_steiner`.
#[derive(Debug, Clone, PartialEq)]
pub struct MwcsResult {
    /// Selected node IDs in BFS order excluding `root_id`, truncated to `max_passives`.
    pub nodes: Vec<u32>,
    /// Sum of weights across the selected nodes (excluding `root_id`).
    pub total_weight: f64,
}

#[derive(Debug, Clone)]
struct StampSet {
    stamps: Vec<u32>,
    cur: u32,
}

impl StampSet {
    #[inline]
    fn new() -> Self {
        Self {
            stamps: Vec::new(),
            cur: 0,
        }
    }

    #[inline]
    fn with_capacity(n: usize) -> Self {
        Self {
            stamps: vec![0; n],
            cur: 0,
        }
    }

    #[inline]
    fn ensure_len(&mut self, n: usize) {
        if self.stamps.len() < n {
            self.stamps.resize(n, 0);
        }
    }

    #[inline]
    fn reset(&mut self) {
        if self.cur == u32::MAX {
            self.stamps.fill(0);
            self.cur = 1;
        } else {
            self.cur += 1;
        }
    }

    #[inline]
    fn contains(&self, idx: usize) -> bool {
        self.stamps[idx] == self.cur
    }

    #[inline]
    fn insert(&mut self, idx: usize) -> bool {
        if self.stamps[idx] == self.cur {
            false
        } else {
            self.stamps[idx] = self.cur;
            true
        }
    }

    #[inline]
    fn mark(&mut self, idx: usize) {
        self.stamps[idx] = self.cur;
    }

    #[inline]
    fn remove(&mut self, idx: usize) {
        if self.stamps[idx] == self.cur {
            self.stamps[idx] = 0;
        }
    }
}

/// Reusable scratch buffers for zero-allocation repeated graph queries and solves.
#[derive(Debug, Clone)]
pub struct GraphScratch {
    // Disjoint stamp sets for query state.
    seen: StampSet,
    set_a: StampSet,
    set_b: StampSet,
    set_c: StampSet,
    set_d: StampSet,
    set_e: StampSet,
    set_f: StampSet,
    set_g: StampSet,
    // Auxiliary value map valid when stamped by `set_b` (used for weapon-set bindings).
    binding_val: Vec<u8>,

    // BFS traversal arrays.
    dist: Vec<u32>,
    parent: Vec<u32>,
    queue: Vec<u32>,
    fill_queue: Vec<u32>,
    path_weight: Vec<f64>,

    // Reusable work lists.
    core_buf: Vec<u32>,
    branch_bufs: [Vec<u32>; 4],
    cand_buf: Vec<u32>,
    deg_buf: Vec<u32>,
    add_buf: Vec<u32>,
    remove_buf: Vec<u32>,
    path_buf: Vec<u32>,

    // Dedicated bitset buffers strictly owned by `is_connected_subset_impl` (always kept zeroed).
    bits_a: Vec<u64>,
    bits_b: Vec<u64>,
    bits_uniq: Vec<u32>,
    bits_queue: Vec<u32>,

    // Dedicated scratch for `solve_mwcs_steiner`.
    alloc_set: StampSet,
    trial_set: StampSet,
    prot_conn_set: StampSet,
    ban_set: StampSet,
    alloc_list: Vec<u32>,
    trial_list: Vec<u32>,
    prot_list: Vec<u32>,
    subtree_buf: Vec<u32>,
    dfs_stack: Vec<u32>,
    first_child: Vec<u32>,
    next_sibling: Vec<u32>,
    tree_parent: Vec<u32>,
    subtree_size: Vec<u32>,
    subtree_sum: Vec<f64>,
    subtree_has_prot: Vec<bool>,
    branch_cands: Vec<(f64, u32)>,
}

impl Default for GraphScratch {
    #[inline]
    fn default() -> Self {
        Self::new()
    }
}

impl GraphScratch {
    /// Creates an empty scratch buffer that grows lazily to match the graph size.
    #[inline]
    pub fn new() -> Self {
        Self {
            seen: StampSet::new(),
            set_a: StampSet::new(),
            set_b: StampSet::new(),
            set_c: StampSet::new(),
            set_d: StampSet::new(),
            set_e: StampSet::new(),
            set_f: StampSet::new(),
            set_g: StampSet::new(),
            binding_val: Vec::new(),
            dist: Vec::new(),
            parent: Vec::new(),
            queue: Vec::new(),
            fill_queue: Vec::new(),
            path_weight: Vec::new(),
            core_buf: Vec::new(),
            branch_bufs: [Vec::new(), Vec::new(), Vec::new(), Vec::new()],
            cand_buf: Vec::new(),
            deg_buf: Vec::new(),
            add_buf: Vec::new(),
            remove_buf: Vec::new(),
            path_buf: Vec::new(),
            bits_a: Vec::new(),
            bits_b: Vec::new(),
            bits_uniq: Vec::new(),
            bits_queue: Vec::new(),
            alloc_set: StampSet::new(),
            trial_set: StampSet::new(),
            prot_conn_set: StampSet::new(),
            ban_set: StampSet::new(),
            alloc_list: Vec::new(),
            trial_list: Vec::new(),
            prot_list: Vec::new(),
            subtree_buf: Vec::new(),
            dfs_stack: Vec::new(),
            first_child: Vec::new(),
            next_sibling: Vec::new(),
            tree_parent: Vec::new(),
            subtree_size: Vec::new(),
            subtree_sum: Vec::new(),
            subtree_has_prot: Vec::new(),
            branch_cands: Vec::new(),
        }
    }

    /// Pre-allocates scratch buffers for a graph with `node_count` nodes.
    pub fn with_capacity(node_count: usize) -> Self {
        let mut s = Self {
            seen: StampSet::with_capacity(node_count),
            set_a: StampSet::with_capacity(node_count),
            set_b: StampSet::with_capacity(node_count),
            set_c: StampSet::with_capacity(node_count),
            set_d: StampSet::with_capacity(node_count),
            set_e: StampSet::with_capacity(node_count),
            set_f: StampSet::with_capacity(node_count),
            set_g: StampSet::with_capacity(node_count),
            binding_val: vec![0; node_count],
            dist: vec![0; node_count],
            parent: vec![NONE_IDX; node_count],
            queue: Vec::with_capacity(node_count),
            fill_queue: Vec::with_capacity(node_count),
            path_weight: vec![0.0; node_count],
            core_buf: Vec::with_capacity(256),
            branch_bufs: [
                Vec::with_capacity(64),
                Vec::with_capacity(64),
                Vec::with_capacity(64),
                Vec::with_capacity(64),
            ],
            cand_buf: Vec::with_capacity(256),
            deg_buf: vec![0; node_count],
            add_buf: Vec::with_capacity(32),
            remove_buf: Vec::with_capacity(32),
            path_buf: Vec::with_capacity(64),
            bits_a: vec![0u64; (node_count + 63) / 64],
            bits_b: vec![0u64; (node_count + 63) / 64],
            bits_uniq: Vec::with_capacity(256),
            bits_queue: Vec::with_capacity(256),
            alloc_set: StampSet::with_capacity(node_count),
            trial_set: StampSet::with_capacity(node_count),
            prot_conn_set: StampSet::with_capacity(node_count),
            ban_set: StampSet::with_capacity(node_count),
            alloc_list: Vec::with_capacity(256),
            trial_list: Vec::with_capacity(256),
            prot_list: Vec::with_capacity(32),
            subtree_buf: Vec::with_capacity(32),
            dfs_stack: Vec::with_capacity(32),
            first_child: vec![NONE_IDX; node_count],
            next_sibling: vec![NONE_IDX; node_count],
            tree_parent: vec![NONE_IDX; node_count],
            subtree_size: vec![0; node_count],
            subtree_sum: vec![0.0; node_count],
            subtree_has_prot: vec![false; node_count],
            branch_cands: Vec::with_capacity(256),
        };
        s.ensure_len(node_count);
        s
    }

    #[inline]
    fn ensure_basic(&mut self, n: usize) {
        self.seen.ensure_len(n);
        self.set_a.ensure_len(n);
        self.set_b.ensure_len(n);
        self.set_c.ensure_len(n);
        self.set_d.ensure_len(n);
        self.set_e.ensure_len(n);
        self.set_f.ensure_len(n);
        self.set_g.ensure_len(n);
        if self.binding_val.len() < n {
            self.binding_val.resize(n, 0);
        }
        if self.dist.len() < n {
            self.dist.resize(n, 0);
        }
        if self.parent.len() < n {
            self.parent.resize(n, NONE_IDX);
        }
        if self.deg_buf.len() < n {
            self.deg_buf.resize(n, 0);
        }
        let words = (n + 63) / 64;
        if self.bits_a.len() < words {
            self.bits_a.resize(words, 0);
        }
        if self.bits_b.len() < words {
            self.bits_b.resize(words, 0);
        }
    }

    #[inline]
    fn ensure_len(&mut self, n: usize) {
        self.ensure_basic(n);
        if self.path_weight.len() < n {
            self.path_weight.resize(n, 0.0);
        }
        self.alloc_set.ensure_len(n);
        self.trial_set.ensure_len(n);
        self.prot_conn_set.ensure_len(n);
        self.ban_set.ensure_len(n);
        if self.first_child.len() < n {
            self.first_child.resize(n, NONE_IDX);
        }
        if self.next_sibling.len() < n {
            self.next_sibling.resize(n, NONE_IDX);
        }
        if self.tree_parent.len() < n {
            self.tree_parent.resize(n, NONE_IDX);
        }
        if self.subtree_size.len() < n {
            self.subtree_size.resize(n, 0);
        }
        if self.subtree_sum.len() < n {
            self.subtree_sum.resize(n, 0.0);
        }
        if self.subtree_has_prot.len() < n {
            self.subtree_has_prot.resize(n, false);
        }
    }
}

/// Flat-CSR passive skill tree graph with `node_ids` sorted ascending and neighbors
/// canonicalized ascending by `node_id` (equivalently dense index).
#[derive(Debug, Clone)]
pub struct CsrGraph {
    node_ids: Vec<u32>,
    offsets: Vec<u32>,
    neighbors: Vec<u32>,
    flags: Vec<u16>,
    stats_len: Vec<u8>,
    unlock_offsets: Vec<u32>,
    unlock_deps: Vec<u32>,
}

#[inline]
fn normalize_zero(v: f64) -> f64 {
    if v == 0.0 {
        0.0
    } else {
        v
    }
}

#[inline]
fn finite_or_zero(v: f64) -> f64 {
    if v.is_finite() {
        normalize_zero(v)
    } else {
        0.0
    }
}

#[inline]
fn weight_at(weights_by_idx: &[f64], idx: usize) -> f64 {
    weights_by_idx
        .get(idx)
        .copied()
        .map(finite_or_zero)
        .unwrap_or(0.0)
}

#[inline]
fn cmp_f64_total(a: f64, b: f64) -> Ordering {
    normalize_zero(a).total_cmp(&normalize_zero(b))
}

#[inline]
fn mask_allows(mask: Option<&[u64]>, idx: usize) -> bool {
    match mask {
        None => true,
        Some(words) => {
            let word = idx >> 6;
            let bit = idx & 63;
            words
                .get(word)
                .map(|w| (w & (1u64 << bit)) != 0)
                .unwrap_or(false)
        }
    }
}

#[inline]
fn is_connected_subset_bits(
    offsets: &[u32],
    neighbors: &[u32],
    n: usize,
    subset_indices: &[u32],
    bits_a: &mut [u64],
    bits_b: &mut [u64],
    uniq: &mut Vec<u32>,
    queue: &mut Vec<u32>,
) -> bool {
    uniq.clear();
    let mut start = NONE_IDX;
    for &u in subset_indices {
        let ui = u as usize;
        if ui >= n {
            for &prev in uniq.iter() {
                bits_a[(prev as usize) >> 6] = 0;
            }
            uniq.clear();
            return false;
        }
        let word = ui >> 6;
        let bit = 1u64 << (ui & 63);
        if (bits_a[word] & bit) == 0 {
            bits_a[word] |= bit;
            uniq.push(u);
            if start == NONE_IDX {
                start = u;
            }
        }
    }

    let count = uniq.len();
    if count <= 1 {
        for &u in uniq.iter() {
            bits_a[(u as usize) >> 6] = 0;
        }
        uniq.clear();
        return true;
    }

    queue.clear();
    let si = start as usize;
    bits_b[si >> 6] |= 1u64 << (si & 63);
    queue.push(start);

    let mut head = 0usize;
    let mut reached = 1usize;
    while head < queue.len() && reached < count {
        let u = queue[head] as usize;
        head += 1;
        let beg = offsets[u] as usize;
        let end = offsets[u + 1] as usize;
        for &v in &neighbors[beg..end] {
            let vi = v as usize;
            let word = vi >> 6;
            let bit = 1u64 << (vi & 63);
            if (bits_a[word] & bit) != 0 && (bits_b[word] & bit) == 0 {
                bits_b[word] |= bit;
                queue.push(v);
                reached += 1;
                if reached == count {
                    break;
                }
            }
        }
    }

    for &u in uniq.iter() {
        bits_a[(u as usize) >> 6] = 0;
    }
    for &v in queue.iter() {
        bits_b[(v as usize) >> 6] = 0;
    }
    uniq.clear();
    queue.clear();
    reached == count
}

impl CsrGraph {
    /// Constructs a canonicalized `CsrGraph` from raw CSR arrays.
    ///
    /// `neighbors` and `unlock_deps` hold dense indices in `0..node_ids.len()` referring
    /// to the input `node_ids` slice. On construction, nodes are sorted ascending by
    /// `node_id` (enabling `O(log n)` `idx_of`), all indices are remapped, and neighbor /
    /// unlock-dependency lists are sorted ascending and deduplicated (with self-loops
    /// dropped from adjacency lists).
    pub fn from_raw(
        node_ids: Vec<u32>,
        offsets: Vec<u32>,
        neighbors: Vec<u32>,
        flags: Vec<u16>,
        stats_len: Vec<u8>,
        unlock_offsets: Vec<u32>,
        unlock_deps: Vec<u32>,
    ) -> Result<Self, &'static str> {
        let n = node_ids.len();
        if n > u32::MAX as usize {
            return Err("node count exceeds u32::MAX");
        }
        if neighbors.len() > u32::MAX as usize || unlock_deps.len() > u32::MAX as usize {
            return Err("edge or unlock dependency count exceeds u32::MAX");
        }
        if offsets.len() != n + 1 {
            return Err("offsets length must equal node_ids.len() + 1");
        }
        if flags.len() != n {
            return Err("flags length must equal node_ids.len()");
        }
        if stats_len.len() != n {
            return Err("stats_len length must equal node_ids.len()");
        }
        if unlock_offsets.len() != n + 1 {
            return Err("unlock_offsets length must equal node_ids.len() + 1");
        }
        if offsets[0] != 0 || unlock_offsets[0] != 0 {
            return Err("CSR offsets must start at 0");
        }
        if offsets[n] as usize != neighbors.len() {
            return Err("offsets last entry must equal neighbors.len()");
        }
        if unlock_offsets[n] as usize != unlock_deps.len() {
            return Err("unlock_offsets last entry must equal unlock_deps.len()");
        }
        for i in 0..n {
            if offsets[i] > offsets[i + 1] {
                return Err("offsets must be non-decreasing");
            }
            if unlock_offsets[i] > unlock_offsets[i + 1] {
                return Err("unlock_offsets must be non-decreasing");
            }
        }
        for &v in &neighbors {
            if (v as usize) >= n {
                return Err("neighbor index out of bounds");
            }
        }
        for &d in &unlock_deps {
            if (d as usize) >= n {
                return Err("unlock_dep index out of bounds");
            }
        }

        let mut order: Vec<usize> = (0..n).collect();
        order.sort_unstable_by_key(|&i| node_ids[i]);
        for i in 1..n {
            if node_ids[order[i]] == node_ids[order[i - 1]] {
                return Err("duplicate node_id");
            }
        }

        let mut old_to_new = vec![0u32; n];
        let mut sorted_ids = Vec::with_capacity(n);
        let mut sorted_flags = Vec::with_capacity(n);
        let mut sorted_stats_len = Vec::with_capacity(n);
        for (new_idx, &old_idx) in order.iter().enumerate() {
            old_to_new[old_idx] = new_idx as u32;
            sorted_ids.push(node_ids[old_idx]);
            sorted_flags.push(flags[old_idx]);
            sorted_stats_len.push(stats_len[old_idx]);
        }

        let mut new_offsets = Vec::with_capacity(n + 1);
        let mut new_neighbors = Vec::with_capacity(neighbors.len());
        new_offsets.push(0);
        for (new_u, &old_u) in order.iter().enumerate() {
            let beg = offsets[old_u] as usize;
            let end = offsets[old_u + 1] as usize;
            let start_pos = new_neighbors.len();
            let self_idx = new_u as u32;
            for &old_v in &neighbors[beg..end] {
                let new_v = old_to_new[old_v as usize];
                if new_v != self_idx {
                    new_neighbors.push(new_v);
                }
            }
            new_neighbors[start_pos..].sort_unstable();
            let dedup_len = {
                let slice = &mut new_neighbors[start_pos..];
                if slice.len() > 1 {
                    let mut write = 1usize;
                    for read in 1..slice.len() {
                        if slice[read] != slice[write - 1] {
                            slice[write] = slice[read];
                            write += 1;
                        }
                    }
                    write
                } else {
                    slice.len()
                }
            };
            new_neighbors.truncate(start_pos + dedup_len);
            new_offsets.push(new_neighbors.len() as u32);
        }

        let mut new_unlock_offsets = Vec::with_capacity(n + 1);
        let mut new_unlock_deps = Vec::with_capacity(unlock_deps.len());
        new_unlock_offsets.push(0);
        for &old_u in &order {
            let beg = unlock_offsets[old_u] as usize;
            let end = unlock_offsets[old_u + 1] as usize;
            let start_pos = new_unlock_deps.len();
            for &old_d in &unlock_deps[beg..end] {
                new_unlock_deps.push(old_to_new[old_d as usize]);
            }
            new_unlock_deps[start_pos..].sort_unstable();
            let dedup_len = {
                let slice = &mut new_unlock_deps[start_pos..];
                if slice.len() > 1 {
                    let mut write = 1usize;
                    for read in 1..slice.len() {
                        if slice[read] != slice[write - 1] {
                            slice[write] = slice[read];
                            write += 1;
                        }
                    }
                    write
                } else {
                    slice.len()
                }
            };
            new_unlock_deps.truncate(start_pos + dedup_len);
            new_unlock_offsets.push(new_unlock_deps.len() as u32);
        }

        Ok(Self {
            node_ids: sorted_ids,
            offsets: new_offsets,
            neighbors: new_neighbors,
            flags: sorted_flags,
            stats_len: sorted_stats_len,
            unlock_offsets: new_unlock_offsets,
            unlock_deps: new_unlock_deps,
        })
    }

    #[inline]
    pub fn len(&self) -> usize {
        self.node_ids.len()
    }

    #[inline]
    pub fn is_empty(&self) -> bool {
        self.node_ids.is_empty()
    }

    #[inline]
    pub fn node_ids(&self) -> &[u32] {
        &self.node_ids
    }

    #[inline]
    pub fn offsets(&self) -> &[u32] {
        &self.offsets
    }

    #[inline]
    pub fn neighbors(&self) -> &[u32] {
        &self.neighbors
    }

    #[inline]
    pub fn flags(&self) -> &[u16] {
        &self.flags
    }

    #[inline]
    pub fn stats_len(&self) -> &[u8] {
        &self.stats_len
    }

    #[inline]
    pub fn unlock_offsets(&self) -> &[u32] {
        &self.unlock_offsets
    }

    #[inline]
    pub fn unlock_deps(&self) -> &[u32] {
        &self.unlock_deps
    }

    /// Maps a PoE2 passive `node_id` to its dense CSR index in `O(log n)`.
    #[inline]
    pub fn idx_of(&self, node_id: u32) -> Option<u32> {
        self.node_ids.binary_search(&node_id).ok().map(|i| i as u32)
    }

    #[inline]
    pub fn node_id(&self, idx: u32) -> u32 {
        self.node_ids[idx as usize]
    }

    #[inline]
    pub fn neighbors_of(&self, idx: u32) -> &[u32] {
        let i = idx as usize;
        let beg = self.offsets[i] as usize;
        let end = self.offsets[i + 1] as usize;
        &self.neighbors[beg..end]
    }

    #[inline]
    pub fn unlock_deps_of(&self, idx: u32) -> &[u32] {
        let i = idx as usize;
        let beg = self.unlock_offsets[i] as usize;
        let end = self.unlock_offsets[i + 1] as usize;
        &self.unlock_deps[beg..end]
    }

    #[inline]
    pub fn has_flag(&self, idx: u32, flag: u16) -> bool {
        (self.flags[idx as usize] & flag) != 0
    }

    #[inline]
    fn is_trunk_protected(&self, idx: usize, allow_attribute_bridge: bool) -> bool {
        let f = self.flags[idx];
        if (f & FLAG_TRUNK_PROTECTED) == 0 {
            return false;
        }
        if allow_attribute_bridge
            && (f & FLAG_ALLOW_ATTR_BRIDGE) != 0
            && (f & HARD_TRUNK_FLAGS) == 0
        {
            return false;
        }
        true
    }

    /// Returns `true` if the induced subgraph on `subset_indices` is connected.
    ///
    /// Empty and single-node subsets are considered connected. Returns `false` if any
    /// index is out of bounds.
    pub fn is_connected_subset(&self, subset_indices: &[u32], scratch: &mut GraphScratch) -> bool {
        let n = self.len();
        let words = (n + 63) / 64;
        if scratch.bits_a.len() < words {
            scratch.bits_a.resize(words, 0);
        }
        if scratch.bits_b.len() < words {
            scratch.bits_b.resize(words, 0);
        }
        is_connected_subset_bits(
            &self.offsets,
            &self.neighbors,
            n,
            subset_indices,
            &mut scratch.bits_a,
            &mut scratch.bits_b,
            &mut scratch.bits_uniq,
            &mut scratch.bits_queue,
        )
    }

    /// Multi-source unweighted BFS distances from `sources_ids`, indexed by dense node index.
    /// Unreachable (or masked-out) nodes receive `-1`.
    pub fn bfs_distances(
        &self,
        sources_ids: &[u32],
        cutoff: Option<u32>,
        allowed_mask: Option<&[u64]>,
        scratch: &mut GraphScratch,
    ) -> Vec<i32> {
        let n = self.len();
        scratch.ensure_basic(n);
        let mut out = vec![-1i32; n];
        if n == 0 {
            return out;
        }

        scratch.seen.reset();
        scratch.queue.clear();
        for &sid in sources_ids {
            if let Some(idx) = self.idx_of(sid) {
                let ui = idx as usize;
                if mask_allows(allowed_mask, ui) && scratch.seen.insert(ui) {
                    scratch.dist[ui] = 0;
                    out[ui] = 0;
                    scratch.queue.push(idx);
                }
            }
        }

        let max_d = cutoff.unwrap_or(u32::MAX);
        if max_d == 0 {
            return out;
        }

        let mut head = 0usize;
        while head < scratch.queue.len() {
            let u = scratch.queue[head];
            head += 1;
            let du = scratch.dist[u as usize];
            if du >= max_d {
                continue;
            }
            let nd = du + 1;
            let nd_i32 = nd.min(i32::MAX as u32) as i32;
            for &v in self.neighbors_of(u) {
                let vi = v as usize;
                if mask_allows(allowed_mask, vi) && scratch.seen.insert(vi) {
                    scratch.dist[vi] = nd;
                    out[vi] = nd_i32;
                    scratch.queue.push(v);
                }
            }
        }

        out
    }

    /// Checks core and weapon-set branch (`0, 1, 2, 3`) connectivity and counts matching
    /// `tree_recovery.tree_issues`.
    pub fn check_tree_connectivity(
        &self,
        used_ids: &[u32],
        bindings: &[(u32, u8)],
        root_id: u32,
        scratch: &mut GraphScratch,
    ) -> TreeConnectivityReport {
        let n = self.len();
        scratch.ensure_basic(n);

        let root_idx = match self.idx_of(root_id) {
            Some(r) => r,
            None => {
                return TreeConnectivityReport {
                    sets: [0u8, 1, 2, 3].map(|set_id| SetConnectivityStatus {
                        set_id,
                        branch_count: 0,
                        active_count: 0,
                        connected: false,
                    }),
                };
            }
        };

        let in_bindings = &mut scratch.set_b;
        in_bindings.reset();
        for &(bid, set_id) in bindings {
            if let Some(idx) = self.idx_of(bid) {
                let ui = idx as usize;
                in_bindings.mark(ui);
                scratch.binding_val[ui] = set_id;
            }
        }

        let used_seen = &mut scratch.set_a;
        used_seen.reset();
        scratch.core_buf.clear();
        for b in &mut scratch.branch_bufs {
            b.clear();
        }

        let mut core_without_root = 0usize;
        scratch.core_buf.push(root_idx);
        for &uid in used_ids {
            if let Some(idx) = self.idx_of(uid) {
                if idx == root_idx {
                    continue;
                }
                let ui = idx as usize;
                if !used_seen.insert(ui) {
                    continue;
                }
                if in_bindings.contains(ui) {
                    let s = scratch.binding_val[ui];
                    if (s as usize) < 4 {
                        scratch.branch_bufs[s as usize].push(idx);
                    }
                } else {
                    scratch.core_buf.push(idx);
                    core_without_root += 1;
                }
            }
        }

        let base_core_len = scratch.core_buf.len();
        let mut sets = [SetConnectivityStatus {
            set_id: 0,
            branch_count: 0,
            active_count: 0,
            connected: false,
        }; 4];

        for set_id in 0u8..4 {
            let si = set_id as usize;
            let branch_count = scratch.branch_bufs[si].len();
            scratch.core_buf.truncate(base_core_len);
            scratch.core_buf.extend_from_slice(&scratch.branch_bufs[si]);
            let connected = is_connected_subset_bits(
                &self.offsets,
                &self.neighbors,
                n,
                &scratch.core_buf,
                &mut scratch.bits_a,
                &mut scratch.bits_b,
                &mut scratch.bits_uniq,
                &mut scratch.bits_queue,
            );
            sets[si] = SetConnectivityStatus {
                set_id,
                branch_count,
                active_count: core_without_root + branch_count,
                connected,
            };
        }
        scratch.core_buf.truncate(base_core_len);

        TreeConnectivityReport { sets }
    }

    /// Exchanges shared leaves for a shortest connected path from the core to `target_id`.
    ///
    /// Matches `tree_recovery.exchange_path` with deterministic tie-breaking on ascending
    /// `node_id` for both multi-source BFS starts and neighbor expansion. `node_values`,
    /// when provided, is indexed by dense node index (`0..self.len()`).
    #[allow(clippy::too_many_arguments)]
    pub fn exchange_path(
        &self,
        used_ids: &[u32],
        bound_ids: &[u32],
        root_id: u32,
        target_id: u32,
        locked_ids: &[u32],
        budget: usize,
        largest_branch: usize,
        max_hops: Option<u32>,
        node_values: Option<&[f64]>,
        scratch: &mut GraphScratch,
    ) -> Option<ExchangePathResult> {
        let n = self.len();
        scratch.ensure_basic(n);

        let root_idx = self.idx_of(root_id)?;
        let target_idx = self.idx_of(target_id)?;

        scratch.set_a.reset(); // used
        scratch.set_b.reset(); // bound
        scratch.set_c.reset(); // core
        scratch.core_buf.clear();

        for &uid in used_ids {
            if let Some(idx) = self.idx_of(uid) {
                scratch.set_a.mark(idx as usize);
            }
        }
        // Reject if target is already in used.
        if scratch.set_a.contains(target_idx as usize) {
            return None;
        }

        for &bid in bound_ids {
            if let Some(idx) = self.idx_of(bid) {
                let ui = idx as usize;
                if scratch.set_a.contains(ui) {
                    scratch.set_b.mark(ui);
                }
            }
        }

        // core = (used - bound) | {root}
        scratch.set_c.mark(root_idx as usize);
        scratch.core_buf.push(root_idx);
        for &uid in used_ids {
            if let Some(idx) = self.idx_of(uid) {
                let ui = idx as usize;
                if !scratch.set_b.contains(ui) && scratch.set_c.insert(ui) {
                    scratch.core_buf.push(idx);
                }
            }
        }
        // Sort core ascending by dense index (== ascending by node_id) for canonical Dijkstra tie-breaking.
        scratch.core_buf.sort_unstable();
        let core_len = scratch.core_buf.len();

        // Multi-source shortest path from sorted(core) to target in `safe`.
        scratch.seen.reset();
        scratch.queue.clear();
        let max_d = max_hops.unwrap_or(u32::MAX);
        let mut found = false;
        for &src in &scratch.core_buf {
            let si = src as usize;
            // Note: Python excludes bound nodes from `safe`, even if root were somehow bound.
            if scratch.set_b.contains(si) {
                continue;
            }
            if scratch.seen.insert(si) {
                scratch.dist[si] = 0;
                scratch.parent[si] = NONE_IDX;
                scratch.queue.push(src);
                if src == target_idx {
                    found = true;
                    break;
                }
            }
        }

        if !found && max_d > 0 {
            let mut head = 0usize;
            'bfs: while head < scratch.queue.len() {
                let u = scratch.queue[head];
                head += 1;
                let du = scratch.dist[u as usize];
                if du >= max_d {
                    continue;
                }
                let nd = du + 1;
                for &v in self.neighbors_of(u) {
                    let vi = v as usize;
                    if scratch.seen.contains(vi) || scratch.set_b.contains(vi) {
                        continue;
                    }
                    let safe = scratch.set_c.contains(vi)
                        || v == target_idx
                        || (self.flags[vi] & UNSAFE_EXCHANGE_BRIDGE_FLAGS) == 0;
                    if !safe {
                        continue;
                    }
                    scratch.seen.mark(vi);
                    scratch.dist[vi] = nd;
                    scratch.parent[vi] = u;
                    if v == target_idx {
                        found = true;
                        break 'bfs;
                    }
                    scratch.queue.push(v);
                }
            }
        }

        if !found {
            return None;
        }

        // Reconstruct path [source, ..., target].
        scratch.path_buf.clear();
        let mut cur = target_idx;
        while cur != NONE_IDX {
            scratch.path_buf.push(cur);
            cur = scratch.parent[cur as usize];
        }
        scratch.path_buf.reverse();

        scratch.add_buf.clear();
        scratch.add_buf.extend_from_slice(&scratch.path_buf[1..]);

        let trim_signed = (scratch.add_buf.len() as i128) + (core_len as i128) - 1
            + (largest_branch as i128)
            - (budget as i128);
        let trim = if trim_signed > 0 {
            trim_signed as usize
        } else {
            0
        };

        // Build `keep = path | {root} | locked | unlock_deps(used | add)`.
        scratch.set_d.reset();
        for &p in &scratch.path_buf {
            scratch.set_d.mark(p as usize);
        }
        scratch.set_d.mark(root_idx as usize);
        for &lid in locked_ids {
            if let Some(idx) = self.idx_of(lid) {
                scratch.set_d.mark(idx as usize);
            }
        }
        for &uid in used_ids {
            if let Some(idx) = self.idx_of(uid) {
                for &dep in self.unlock_deps_of(idx) {
                    scratch.set_d.mark(dep as usize);
                }
            }
        }
        for &a in &scratch.add_buf {
            for &dep in self.unlock_deps_of(a) {
                scratch.set_d.mark(dep as usize);
            }
        }

        // active = (used | {root}) - remove.
        scratch.set_f.reset();
        scratch.set_f.mark(root_idx as usize);
        for &uid in used_ids {
            if let Some(idx) = self.idx_of(uid) {
                scratch.set_f.mark(idx as usize);
            }
        }

        // Candidate removable core leaves + initial degree in `active`.
        scratch.cand_buf.clear();
        for &c in &scratch.core_buf {
            let ci = c as usize;
            if scratch.set_d.contains(ci)
                || (self.flags[ci] & UNREMOVABLE_EXCHANGE_LEAF_FLAGS) != 0
            {
                continue;
            }
            let mut deg = 0u32;
            for &nb in self.neighbors_of(c) {
                if scratch.set_f.contains(nb as usize) {
                    deg += 1;
                }
            }
            scratch.deg_buf[ci] = deg;
            scratch.cand_buf.push(c);
        }

        scratch.remove_buf.clear();
        for _ in 0..trim {
            let mut best_pos: Option<usize> = None;
            let mut best_key = (0.0f64, false, 0u8, 0u32);
            for (pos, &c) in scratch.cand_buf.iter().enumerate() {
                let ci = c as usize;
                if scratch.deg_buf[ci] != 1 {
                    continue;
                }
                let val = node_values.map(|vs| weight_at(vs, ci)).unwrap_or(0.0);
                let is_notable = (self.flags[ci] & FLAG_NOTABLE) != 0;
                let slen = self.stats_len[ci];
                let nid = self.node_ids[ci];
                let key = (val, is_notable, slen, nid);
                let better = match best_pos {
                    None => true,
                    Some(_) => {
                        cmp_f64_total(key.0, best_key.0)
                            .then_with(|| key.1.cmp(&best_key.1))
                            .then_with(|| key.2.cmp(&best_key.2))
                            .then_with(|| key.3.cmp(&best_key.3))
                            == Ordering::Less
                    }
                };
                if better {
                    best_pos = Some(pos);
                    best_key = key;
                }
            }
            let chosen_pos = best_pos?;
            let chosen = scratch.cand_buf.swap_remove(chosen_pos);
            scratch.set_f.remove(chosen as usize);
            scratch.remove_buf.push(chosen);
            for &nb in self.neighbors_of(chosen) {
                let nbi = nb as usize;
                if scratch.deg_buf[nbi] > 0 {
                    scratch.deg_buf[nbi] -= 1;
                }
            }
        }

        let added = scratch.add_buf.iter().map(|&i| self.node_id(i)).collect();
        scratch.remove_buf.sort_unstable();
        let removed = scratch
            .remove_buf
            .iter()
            .map(|&i| self.node_id(i))
            .collect();

        Some(ExchangePathResult { added, removed })
    }

    /// Reaches a notable from the primary weapon-set branch (set 1) while leaving the shared
    /// core and other weapon sets intact, matching `tree_recovery.exchange_main_set_path`.
    #[allow(clippy::too_many_arguments)]
    pub fn exchange_main_set_path(
        &self,
        used_ids: &[u32],
        bindings: &[(u32, u8)],
        root_id: u32,
        target_id: u32,
        locked_ids: &[u32],
        budget: usize,
        weapon_set_cap: usize,
        max_hops: Option<u32>,
        scratch: &mut GraphScratch,
    ) -> Option<ExchangePathResult> {
        let n = self.len();
        scratch.ensure_basic(n);

        let root_idx = self.idx_of(root_id)?;
        let target_idx = self.idx_of(target_id)?;

        // Must be a notable.
        if (self.flags[target_idx as usize] & FLAG_NOTABLE) == 0 {
            return None;
        }

        // Record all bindings in graph (last write wins, matching Python dict).
        scratch.set_b.reset(); // in_bindings
        for &(bid, set_id) in bindings {
            if let Some(idx) = self.idx_of(bid) {
                let ui = idx as usize;
                scratch.set_b.mark(ui);
                scratch.binding_val[ui] = set_id;
            }
        }

        // Track allocated (including root if present) and used (excluding root).
        scratch.set_a.reset(); // used (excl root)
        scratch.set_c.reset(); // core
        scratch.set_g.reset(); // branch (set 1)
        scratch.core_buf.clear();
        for b in &mut scratch.branch_bufs {
            b.clear();
        }

        let mut root_in_allocated = false;
        let mut target_in_allocated = false;
        scratch.set_c.mark(root_idx as usize);
        scratch.core_buf.push(root_idx);

        for &uid in used_ids {
            if let Some(idx) = self.idx_of(uid) {
                if idx == target_idx {
                    target_in_allocated = true;
                }
                if idx == root_idx {
                    root_in_allocated = true;
                    continue;
                }
                let ui = idx as usize;
                if !scratch.set_a.insert(ui) {
                    continue;
                }
                if scratch.set_b.contains(ui) {
                    let s = scratch.binding_val[ui];
                    if (s as usize) < 4 {
                        scratch.branch_bufs[s as usize].push(idx);
                    }
                    if s == 1 {
                        scratch.set_g.mark(ui);
                    }
                } else if scratch.set_c.insert(ui) {
                    scratch.core_buf.push(idx);
                }
            }
        }

        if target_in_allocated || scratch.branch_bufs[1].is_empty() {
            return None;
        }

        // Check `available(target)`.
        let ti = target_idx as usize;
        if scratch.set_c.contains(ti)
            || scratch.set_b.contains(ti)
            || (self.flags[ti] & (FLAG_ATTRIBUTE | FLAG_MULTIPLE_CHOICE_OPTION)) != 0
            || self.is_trunk_protected(ti, true)
        {
            return None;
        }

        let core_len = scratch.core_buf.len();
        scratch.branch_bufs[1].sort_unstable();
        let branch_len = scratch.branch_bufs[1].len();

        // Multi-source shortest path from sorted(branch) to target within `available`.
        scratch.seen.reset();
        scratch.queue.clear();
        for &src in &scratch.branch_bufs[1] {
            let si = src as usize;
            if scratch.seen.insert(si) {
                scratch.dist[si] = 0;
                scratch.parent[si] = NONE_IDX;
                scratch.queue.push(src);
            }
        }

        let max_d = max_hops.unwrap_or(u32::MAX);
        let mut found = false;
        if max_d > 0 {
            let mut head = 0usize;
            'bfs: while head < scratch.queue.len() {
                let u = scratch.queue[head];
                head += 1;
                let du = scratch.dist[u as usize];
                if du >= max_d {
                    continue;
                }
                let nd = du + 1;
                for &v in self.neighbors_of(u) {
                    let vi = v as usize;
                    if scratch.seen.contains(vi) {
                        continue;
                    }
                    let available = if scratch.set_g.contains(vi) {
                        true
                    } else if scratch.set_c.contains(vi)
                        || scratch.set_b.contains(vi)
                        || (self.flags[vi] & (FLAG_ATTRIBUTE | FLAG_MULTIPLE_CHOICE_OPTION)) != 0
                    {
                        false
                    } else {
                        !self.is_trunk_protected(vi, v == target_idx)
                    };
                    if !available {
                        continue;
                    }
                    scratch.seen.mark(vi);
                    scratch.dist[vi] = nd;
                    scratch.parent[vi] = u;
                    if v == target_idx {
                        found = true;
                        break 'bfs;
                    }
                    scratch.queue.push(v);
                }
            }
        }

        if !found {
            return None;
        }

        scratch.path_buf.clear();
        let mut cur = target_idx;
        while cur != NONE_IDX {
            scratch.path_buf.push(cur);
            cur = scratch.parent[cur as usize];
        }
        scratch.path_buf.reverse();

        scratch.add_buf.clear();
        scratch.add_buf.extend_from_slice(&scratch.path_buf[1..]);

        let cap = (weapon_set_cap as i128).min((budget as i128) - (core_len as i128) + 1);
        let trim_signed = (branch_len as i128) + (scratch.add_buf.len() as i128) - cap;
        let trim = if trim_signed > 0 {
            trim_signed as usize
        } else {
            0
        };

        // keep = path | locked | unlock_deps(allocated | add).
        scratch.set_d.reset();
        for &p in &scratch.path_buf {
            scratch.set_d.mark(p as usize);
        }
        for &lid in locked_ids {
            if let Some(idx) = self.idx_of(lid) {
                scratch.set_d.mark(idx as usize);
            }
        }
        if root_in_allocated {
            for &dep in self.unlock_deps_of(root_idx) {
                scratch.set_d.mark(dep as usize);
            }
        }
        for &uid in used_ids {
            if let Some(idx) = self.idx_of(uid) {
                for &dep in self.unlock_deps_of(idx) {
                    scratch.set_d.mark(dep as usize);
                }
            }
        }
        for &a in &scratch.add_buf {
            for &dep in self.unlock_deps_of(a) {
                scratch.set_d.mark(dep as usize);
            }
        }

        // active_sub = (core | branch) - remove.
        scratch.set_f.reset();
        for &c in &scratch.core_buf {
            scratch.set_f.mark(c as usize);
        }
        for &b in &scratch.branch_bufs[1] {
            scratch.set_f.mark(b as usize);
        }

        scratch.cand_buf.clear();
        for &b in &scratch.branch_bufs[1] {
            let bi = b as usize;
            if scratch.set_d.contains(bi)
                || (self.flags[bi] & FLAG_MULTIPLE_CHOICE_OPTION) != 0
                || self.is_trunk_protected(bi, false)
            {
                continue;
            }
            let mut deg = 0u32;
            for &nb in self.neighbors_of(b) {
                if scratch.set_f.contains(nb as usize) {
                    deg += 1;
                }
            }
            scratch.deg_buf[bi] = deg;
            scratch.cand_buf.push(b);
        }

        scratch.set_e.reset(); // removed
        scratch.remove_buf.clear();
        for _ in 0..trim {
            let mut best_pos: Option<usize> = None;
            let mut best_key = (false, 0u8, 0u32);
            for (pos, &b) in scratch.cand_buf.iter().enumerate() {
                let bi = b as usize;
                if scratch.deg_buf[bi] != 1 {
                    continue;
                }
                let key = (
                    (self.flags[bi] & FLAG_NOTABLE) != 0,
                    self.stats_len[bi],
                    self.node_ids[bi],
                );
                let better = match best_pos {
                    None => true,
                    Some(_) => key < best_key,
                };
                if better {
                    best_pos = Some(pos);
                    best_key = key;
                }
            }
            let chosen_pos = best_pos?;
            let chosen = scratch.cand_buf.swap_remove(chosen_pos);
            scratch.set_f.remove(chosen as usize);
            scratch.set_e.mark(chosen as usize);
            scratch.remove_buf.push(chosen);
            for &nb in self.neighbors_of(chosen) {
                let nbi = nb as usize;
                if scratch.deg_buf[nbi] > 0 {
                    scratch.deg_buf[nbi] -= 1;
                }
            }
        }

        // Verify post-removal budget and connectivity across sets 0, 1, 2, 3 (matching tree_issues).
        let core_excl_root = core_len - 1;
        for set_id in 0u8..4 {
            let si = set_id as usize;
            scratch.core_buf.truncate(core_len);
            let branch_count = if set_id == 1 {
                for &b in &scratch.branch_bufs[1] {
                    if !scratch.set_e.contains(b as usize) {
                        scratch.core_buf.push(b);
                    }
                }
                for &a in &scratch.add_buf {
                    scratch.core_buf.push(a);
                }
                scratch.core_buf.len() - core_len
            } else {
                scratch.core_buf.extend_from_slice(&scratch.branch_bufs[si]);
                scratch.branch_bufs[si].len()
            };
            if branch_count > weapon_set_cap || core_excl_root + branch_count > budget {
                scratch.core_buf.truncate(core_len);
                return None;
            }
            let connected = is_connected_subset_bits(
                &self.offsets,
                &self.neighbors,
                n,
                &scratch.core_buf,
                &mut scratch.bits_a,
                &mut scratch.bits_b,
                &mut scratch.bits_uniq,
                &mut scratch.bits_queue,
            );
            if !connected {
                scratch.core_buf.truncate(core_len);
                return None;
            }
        }
        scratch.core_buf.truncate(core_len);

        let added = scratch.add_buf.iter().map(|&i| self.node_id(i)).collect();
        scratch.remove_buf.sort_unstable();
        let removed = scratch
            .remove_buf
            .iter()
            .map(|&i| self.node_id(i))
            .collect();

        Some(ExchangePathResult { added, removed })
    }

    /// Multi-source Steiner greedy fill helper used by `solve_mwcs_steiner`.
    /// Mutates `alloc_list` and `alloc_set` in place, using `scratch.fill_queue` so it never
    /// aliases `scratch.queue` or the BFS-tree arrays.
    #[allow(clippy::too_many_arguments)]
    fn steiner_fill(
        &self,
        max_passives: usize,
        weights_by_idx: &[f64],
        hop_lim: usize,
        allowed_mask: Option<&[u64]>,
        ban_set: Option<&StampSet>,
        alloc_list: &mut Vec<u32>,
        alloc_set: &mut StampSet,
        seen: &mut StampSet,
        dist: &mut [u32],
        parent: &mut [u32],
        path_weight: &mut [f64],
        fill_queue: &mut Vec<u32>,
        path_buf: &mut Vec<u32>,
    ) {
        while alloc_list.len().saturating_sub(1) < max_passives {
            let rem = max_passives - alloc_list.len().saturating_sub(1);
            let lim = rem.min(hop_lim) as u32;
            if lim == 0 {
                break;
            }

            seen.reset();
            fill_queue.clear();
            for &u in alloc_list.iter() {
                let ui = u as usize;
                seen.mark(ui);
                dist[ui] = 0;
                parent[ui] = NONE_IDX;
                path_weight[ui] = 0.0;
                fill_queue.push(u);
            }
            let src_end = fill_queue.len();

            let mut head = 0usize;
            while head < fill_queue.len() {
                let u = fill_queue[head];
                head += 1;
                let ui = u as usize;
                let du = dist[ui];
                if du >= lim {
                    continue;
                }
                let nd = du + 1;
                let pwu = path_weight[ui];
                for &v in self.neighbors_of(u) {
                    let vi = v as usize;
                    if seen.contains(vi) || !mask_allows(allowed_mask, vi) {
                        continue;
                    }
                    if let Some(ban) = ban_set {
                        if ban.contains(vi) {
                            continue;
                        }
                    }
                    seen.mark(vi);
                    dist[vi] = nd;
                    parent[vi] = u;
                    path_weight[vi] = pwu + weight_at(weights_by_idx, vi);
                    fill_queue.push(v);
                }
            }

            let mut best_eff = 1e-6f64;
            let mut best_v = NONE_IDX;
            for &v in &fill_queue[src_end..] {
                let vi = v as usize;
                let dv = dist[vi];
                if dv == 0 || (dv as usize) > rem {
                    continue;
                }
                let wv = weight_at(weights_by_idx, vi);
                if wv <= 1e-5 {
                    continue;
                }
                let eff = path_weight[vi] / (dv as f64);
                if eff > best_eff {
                    best_eff = eff;
                    best_v = v;
                }
            }

            if best_v == NONE_IDX {
                break;
            }

            path_buf.clear();
            let mut p = best_v;
            while !alloc_set.contains(p as usize) {
                path_buf.push(p);
                p = parent[p as usize];
            }
            for &node in path_buf.iter().rev() {
                if alloc_set.insert(node as usize) {
                    alloc_list.push(node);
                }
            }
        }
    }

    /// Solves the Budgeted Rooted MWCS problem via Multi-Source Steiner Fill + iterative
    /// Subtree 2-Opt, matching `milp_tree_solver.solve_mwcs_steiner`.
    ///
    /// `weights_by_idx` is indexed by dense node index (`0..self.len()`).
    #[allow(clippy::too_many_arguments)]
    pub fn solve_mwcs_steiner(
        &self,
        root_id: u32,
        max_passives: usize,
        weights_by_idx: &[f64],
        protected_ids: &[u32],
        max_hop: usize,
        two_opt_rounds: usize,
        allowed_mask: Option<&[u64]>,
        scratch: &mut GraphScratch,
    ) -> MwcsResult {
        let n = self.len();
        if n == 0 || max_passives == 0 {
            return MwcsResult {
                nodes: Vec::new(),
                total_weight: 0.0,
            };
        }
        let root_idx = match self.idx_of(root_id) {
            Some(r) => r,
            None => {
                return MwcsResult {
                    nodes: Vec::new(),
                    total_weight: 0.0,
                };
            }
        };
        if !mask_allows(allowed_mask, root_idx as usize) {
            return MwcsResult {
                nodes: Vec::new(),
                total_weight: 0.0,
            };
        }

        scratch.ensure_len(n);

        // Collect sorted unique protected dense indices.
        scratch.prot_list.clear();
        for &pid in protected_ids {
            if let Some(idx) = self.idx_of(pid) {
                if mask_allows(allowed_mask, idx as usize) {
                    scratch.prot_list.push(idx);
                }
            }
        }
        scratch.prot_list.sort_unstable();
        scratch.prot_list.dedup();

        // Connect protected nodes to root via shortest paths when within `max_passives`.
        scratch.alloc_set.reset();
        scratch.alloc_list.clear();
        scratch.alloc_set.mark(root_idx as usize);
        scratch.alloc_list.push(root_idx);

        for &p in &scratch.prot_list {
            if p == root_idx || scratch.alloc_set.contains(p as usize) {
                continue;
            }
            scratch.seen.reset();
            scratch.queue.clear();
            scratch.seen.mark(root_idx as usize);
            scratch.dist[root_idx as usize] = 0;
            scratch.parent[root_idx as usize] = NONE_IDX;
            scratch.queue.push(root_idx);
            let mut found = false;
            let mut head = 0usize;
            'prot_bfs: while head < scratch.queue.len() {
                let u = scratch.queue[head];
                head += 1;
                let du = scratch.dist[u as usize];
                if (du as usize) >= max_passives {
                    continue;
                }
                let nd = du + 1;
                for &v in self.neighbors_of(u) {
                    let vi = v as usize;
                    if scratch.seen.contains(vi) || !mask_allows(allowed_mask, vi) {
                        continue;
                    }
                    scratch.seen.mark(vi);
                    scratch.dist[vi] = nd;
                    scratch.parent[vi] = u;
                    if v == p {
                        found = true;
                        break 'prot_bfs;
                    }
                    scratch.queue.push(v);
                }
            }
            if !found {
                continue;
            }
            scratch.path_buf.clear();
            let mut cur = p;
            let mut new_nodes = 0usize;
            while cur != NONE_IDX {
                if !scratch.alloc_set.contains(cur as usize) {
                    new_nodes += 1;
                }
                scratch.path_buf.push(cur);
                cur = scratch.parent[cur as usize];
            }
            if (scratch.alloc_list.len() - 1) + new_nodes <= max_passives {
                for &node in scratch.path_buf.iter().rev() {
                    if scratch.alloc_set.insert(node as usize) {
                        scratch.alloc_list.push(node);
                    }
                }
            }
        }

        // Snapshot protected-connected nodes.
        scratch.prot_conn_set.reset();
        for &u in &scratch.alloc_list {
            scratch.prot_conn_set.mark(u as usize);
        }

        // Initial Steiner fill.
        self.steiner_fill(
            max_passives,
            weights_by_idx,
            max_hop,
            allowed_mask,
            None,
            &mut scratch.alloc_list,
            &mut scratch.alloc_set,
            &mut scratch.seen,
            &mut scratch.dist,
            &mut scratch.parent,
            &mut scratch.path_weight,
            &mut scratch.fill_queue,
            &mut scratch.path_buf,
        );

        let mut cur_val = 0.0f64;
        for &u in &scratch.alloc_list {
            if u != root_idx {
                cur_val += weight_at(weights_by_idx, u as usize);
            }
        }

        // Iterative Subtree 2-Opt using BFS tree + reverse-BFS bottom-up aggregation.
        let two_opt_hop = max_hop.min(12);
        for _ in 0..two_opt_rounds {
            // Build BFS tree over `alloc_set` rooted at `root_idx`.
            scratch.seen.reset();
            scratch.queue.clear();
            scratch.seen.mark(root_idx as usize);
            scratch.tree_parent[root_idx as usize] = NONE_IDX;
            scratch.first_child[root_idx as usize] = NONE_IDX;
            scratch.next_sibling[root_idx as usize] = NONE_IDX;
            scratch.subtree_size[root_idx as usize] = 1;
            scratch.subtree_sum[root_idx as usize] = weight_at(weights_by_idx, root_idx as usize);
            scratch.subtree_has_prot[root_idx as usize] =
                scratch.prot_conn_set.contains(root_idx as usize);
            scratch.queue.push(root_idx);

            let mut head = 0usize;
            while head < scratch.queue.len() {
                let u = scratch.queue[head];
                head += 1;
                for &v in self.neighbors_of(u) {
                    let vi = v as usize;
                    if scratch.alloc_set.contains(vi) && scratch.seen.insert(vi) {
                        scratch.tree_parent[vi] = u;
                        scratch.first_child[vi] = NONE_IDX;
                        scratch.next_sibling[vi] = scratch.first_child[u as usize];
                        scratch.first_child[u as usize] = v;
                        scratch.subtree_size[vi] = 1;
                        scratch.subtree_sum[vi] = weight_at(weights_by_idx, vi);
                        scratch.subtree_has_prot[vi] = scratch.prot_conn_set.contains(vi);
                        scratch.queue.push(v);
                    }
                }
            }

            // Bottom-up subtree aggregation in reverse BFS order (no recursion).
            for &u in scratch.queue[1..].iter().rev() {
                let ui = u as usize;
                let pi = scratch.tree_parent[ui] as usize;
                scratch.subtree_size[pi] += scratch.subtree_size[ui];
                scratch.subtree_sum[pi] += scratch.subtree_sum[ui];
                scratch.subtree_has_prot[pi] |= scratch.subtree_has_prot[ui];
            }

            scratch.branch_cands.clear();
            for &u in &scratch.queue[1..] {
                let ui = u as usize;
                let sz = scratch.subtree_size[ui];
                if sz > 14 || scratch.subtree_has_prot[ui] {
                    continue;
                }
                let avg_w = scratch.subtree_sum[ui] / (sz as f64);
                scratch.branch_cands.push((avg_w, u));
            }
            scratch.branch_cands.sort_unstable_by(|a, b| {
                cmp_f64_total(a.0, b.0).then_with(|| a.1.cmp(&b.1))
            });

            let mut improved = false;
            let limit = scratch.branch_cands.len().min(10);
            for i in 0..limit {
                let sub_root = scratch.branch_cands[i].1;

                // Extract subtree rooted at `sub_root` iteratively.
                scratch.ban_set.reset();
                scratch.subtree_buf.clear();
                scratch.dfs_stack.clear();
                scratch.dfs_stack.push(sub_root);
                while let Some(x) = scratch.dfs_stack.pop() {
                    scratch.ban_set.mark(x as usize);
                    scratch.subtree_buf.push(x);
                    let mut child = scratch.first_child[x as usize];
                    while child != NONE_IDX {
                        scratch.dfs_stack.push(child);
                        child = scratch.next_sibling[child as usize];
                    }
                }

                // Build trial = alloc - ds.
                scratch.trial_set.reset();
                scratch.trial_list.clear();
                for &u in &scratch.alloc_list {
                    if !scratch.ban_set.contains(u as usize) {
                        scratch.trial_set.mark(u as usize);
                        scratch.trial_list.push(u);
                    }
                }

                if !is_connected_subset_bits(
                    &self.offsets,
                    &self.neighbors,
                    n,
                    &scratch.trial_list,
                    &mut scratch.bits_a,
                    &mut scratch.bits_b,
                    &mut scratch.bits_uniq,
                    &mut scratch.bits_queue,
                ) {
                    continue;
                }

                self.steiner_fill(
                    max_passives,
                    weights_by_idx,
                    two_opt_hop,
                    allowed_mask,
                    Some(&scratch.ban_set),
                    &mut scratch.trial_list,
                    &mut scratch.trial_set,
                    &mut scratch.seen,
                    &mut scratch.dist,
                    &mut scratch.parent,
                    &mut scratch.path_weight,
                    &mut scratch.fill_queue,
                    &mut scratch.path_buf,
                );

                let mut t_val = 0.0f64;
                for &u in &scratch.trial_list {
                    if u != root_idx {
                        t_val += weight_at(weights_by_idx, u as usize);
                    }
                }

                if t_val > cur_val + 1e-4 {
                    core::mem::swap(&mut scratch.alloc_list, &mut scratch.trial_list);
                    core::mem::swap(&mut scratch.alloc_set, &mut scratch.trial_set);
                    cur_val = t_val;
                    improved = true;
                    break;
                }
            }

            if !improved {
                break;
            }
        }

        // BFS-ordered output excluding root, truncated to `max_passives`.
        scratch.seen.reset();
        scratch.queue.clear();
        scratch.seen.mark(root_idx as usize);
        scratch.queue.push(root_idx);
        let mut ordered = Vec::with_capacity(scratch.alloc_list.len().saturating_sub(1).min(max_passives));
        let mut head = 0usize;
        while head < scratch.queue.len() && ordered.len() < max_passives {
            let u = scratch.queue[head];
            head += 1;
            for &v in self.neighbors_of(u) {
                let vi = v as usize;
                if scratch.alloc_set.contains(vi) && scratch.seen.insert(vi) {
                    ordered.push(self.node_ids[vi]);
                    if ordered.len() == max_passives {
                        break;
                    }
                    scratch.queue.push(v);
                }
            }
        }

        MwcsResult {
            nodes: ordered,
            total_weight: cur_val,
        }
    }
}

#[cfg(test)]
mod tests;
