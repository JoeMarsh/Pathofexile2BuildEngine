extern crate std;

use super::*;
use alloc::vec;
use alloc::vec::Vec;
use std::collections::BTreeMap;
use std::time::Instant;

struct GraphBuilder {
    ids: Vec<u32>,
    id_to_raw: BTreeMap<u32, u32>,
    edges: Vec<(u32, u32)>,
    flags: Vec<u16>,
    stats_len: Vec<u8>,
    unlocks: Vec<(u32, u32)>,
}

impl GraphBuilder {
    fn new() -> Self {
        Self {
            ids: Vec::new(),
            id_to_raw: BTreeMap::new(),
            edges: Vec::new(),
            flags: Vec::new(),
            stats_len: Vec::new(),
            unlocks: Vec::new(),
        }
    }

    fn node(&mut self, id: u32, flags: u16, stats_len: u8) -> u32 {
        let raw = self.ids.len() as u32;
        self.ids.push(id);
        self.id_to_raw.insert(id, raw);
        self.flags.push(flags);
        self.stats_len.push(stats_len);
        raw
    }

    fn edge(&mut self, a_id: u32, b_id: u32) {
        let a = self.id_to_raw[&a_id];
        let b = self.id_to_raw[&b_id];
        self.edges.push((a, b));
        self.edges.push((b, a));
    }

    fn unlock(&mut self, node_id: u32, dep_id: u32) {
        let a = self.id_to_raw[&node_id];
        let b = self.id_to_raw[&dep_id];
        self.unlocks.push((a, b));
    }

    fn build(self) -> CsrGraph {
        let n = self.ids.len();
        let mut adj = vec![Vec::new(); n];
        for (a, b) in self.edges {
            adj[a as usize].push(b);
        }
        let mut offsets = Vec::with_capacity(n + 1);
        let mut neighbors = Vec::new();
        offsets.push(0);
        for list in adj {
            neighbors.extend(list);
            offsets.push(neighbors.len() as u32);
        }

        let mut uadj = vec![Vec::new(); n];
        for (a, b) in self.unlocks {
            uadj[a as usize].push(b);
        }
        let mut unlock_offsets = Vec::with_capacity(n + 1);
        let mut unlock_deps = Vec::new();
        unlock_offsets.push(0);
        for list in uadj {
            unlock_deps.extend(list);
            unlock_offsets.push(unlock_deps.len() as u32);
        }

        CsrGraph::from_raw(
            self.ids,
            offsets,
            neighbors,
            self.flags,
            self.stats_len,
            unlock_offsets,
            unlock_deps,
        )
        .expect("valid graph")
    }
}

#[test]
fn unsorted_node_ids_canonicalized_and_validated() {
    let mut b = GraphBuilder::new();
    // Intentionally insert out of order with large sparse IDs.
    b.node(500, FLAG_NOTABLE, 2);
    b.node(10, FLAG_CLASS_START, 0);
    b.node(300, 0, 1);
    b.node(120, FLAG_ATTRIBUTE, 1);
    b.edge(10, 500);
    b.edge(10, 120);
    b.edge(10, 300);
    b.edge(10, 120); // duplicate edge
    b.edge(10, 10); // self-loop
    b.unlock(500, 300);

    let g = b.build();
    assert_eq!(g.node_ids(), &[10, 120, 300, 500]);
    assert_eq!(g.idx_of(10), Some(0));
    assert_eq!(g.idx_of(120), Some(1));
    assert_eq!(g.idx_of(300), Some(2));
    assert_eq!(g.idx_of(500), Some(3));
    assert_eq!(g.idx_of(999), None);

    // Neighbors of 10 must be sorted ascending by node_id, deduped, with self-loop dropped.
    let nbs: Vec<u32> = g.neighbors_of(0).iter().map(|&i| g.node_id(i)).collect();
    assert_eq!(nbs, vec![120, 300, 500]);
    assert_eq!(g.unlock_deps_of(3), &[2]);
    assert!(g.has_flag(3, FLAG_NOTABLE));

    // Reject duplicate IDs and out-of-range edges.
    assert!(CsrGraph::from_raw(
        vec![5, 5],
        vec![0, 0, 0],
        vec![],
        vec![0, 0],
        vec![0, 0],
        vec![0, 0, 0],
        vec![],
    )
    .is_err());
    assert!(CsrGraph::from_raw(
        vec![1, 2],
        vec![0, 1, 1],
        vec![2],
        vec![0, 0],
        vec![0, 0],
        vec![0, 0, 0],
        vec![],
    )
    .is_err());
    assert!(CsrGraph::from_raw(
        vec![1, 2],
        vec![1, 1, 1],
        vec![0],
        vec![0, 0],
        vec![0, 0],
        vec![0, 0, 0],
        vec![],
    )
    .is_err());
}

#[test]
fn bfs_distances_and_connectivity_with_mask() {
    let mut b = GraphBuilder::new();
    for id in [1, 2, 3, 4, 5, 6] {
        b.node(id, 0, 1);
    }
    b.edge(1, 2);
    b.edge(2, 3);
    b.edge(3, 4);
    b.edge(1, 5);
    // 6 is isolated.
    let g = b.build();
    let mut scratch = GraphScratch::new();

    assert!(g.is_connected_subset(&[], &mut scratch));
    assert!(g.is_connected_subset(&[0], &mut scratch));
    assert!(g.is_connected_subset(&[0, 1, 2, 4], &mut scratch));
    assert!(!g.is_connected_subset(&[0, 2], &mut scratch));
    assert!(!g.is_connected_subset(&[0, 99], &mut scratch));

    let d_all = g.bfs_distances(&[1], Some(2), None, &mut scratch);
    assert_eq!(d_all, vec![0, 1, 2, -1, 1, -1]);

    // Block node 2 (idx 1) via mask.
    let mask = [0b11_1101u64];
    let d_masked = g.bfs_distances(&[1], None, Some(&mask), &mut scratch);
    assert_eq!(d_masked, vec![0, -1, -1, -1, 1, -1]);

    // Check multi-set connectivity report.
    let r = g.check_tree_connectivity(&[2, 3, 4, 5], &[(4, 1), (5, 2)], 1, &mut scratch);
    assert!(r.is_all_connected());
    assert_eq!(r.sets[0].active_count, 2); // 2, 3
    assert_eq!(r.sets[1].branch_count, 1); // 4
    assert_eq!(r.sets[1].active_count, 3); // 2, 3, 4
    assert_eq!(r.sets[2].active_count, 3); // 2, 3, 5

    // Stranded set-2 branch (node 4 without node 3).
    let r2 = g.check_tree_connectivity(&[2, 4], &[(4, 2)], 1, &mut scratch);
    assert!(r2.sets[0].connected);
    assert!(!r2.sets[2].connected);
    assert!(!r2.is_all_connected());
}

#[test]
fn exchange_path_swaps_leaves_respects_protections_and_values() {
    let mut b = GraphBuilder::new();
    // Root = 100
    // Branches:
    //   100 -- 101 (small, stats=1) -- 102 (notable, stats=2)
    //   100 -- 103 (attribute, stats=1)
    //   100 -- 104 (small, stats=2)
    //   100 -- 105 (small, stats=1)
    //   100 -- 106 (keystone) -- 107 (target)
    //   100 -- 108 (safe bridge) -- 107 (target)
    //   100 -- 109 (unlock-protected leaf)
    //   100 -- 110 (jewel socket)
    //   100 -- 111 (bound leaf, set 1) -- 112 (bound tip, set 1)
    b.node(100, FLAG_CLASS_START, 0);
    b.node(101, 0, 1);
    b.node(102, FLAG_NOTABLE, 2);
    b.node(103, FLAG_ATTRIBUTE, 1);
    b.node(104, 0, 2);
    b.node(105, 0, 1);
    b.node(106, FLAG_KEYSTONE, 2);
    b.node(107, FLAG_NOTABLE, 2);
    b.node(108, 0, 1);
    b.node(109, 0, 1);
    b.node(110, FLAG_JEWEL_SOCKET, 1);
    b.node(111, 0, 1);
    b.node(112, 0, 1);
    // 107 unlocks requirement on 109.
    b.node(113, 0, 1); // distant target behind 108 -> 107 -> 113
    b.node(114, 0, 1); // small leaf, stats=1 (to test tie-break and value)

    b.edge(100, 101);
    b.edge(101, 102);
    b.edge(100, 103);
    b.edge(100, 104);
    b.edge(100, 105);
    b.edge(100, 106);
    b.edge(106, 107);
    b.edge(100, 108);
    b.edge(108, 107);
    b.edge(100, 109);
    b.edge(100, 110);
    b.edge(100, 111);
    b.edge(111, 112);
    b.edge(107, 113);
    b.edge(100, 114);
    b.unlock(107, 109);

    let g = b.build();
    let mut scratch = GraphScratch::new();
    let used = [100, 101, 102, 103, 104, 105, 109, 110, 111, 112, 114];
    let bound = [111, 112];

    // Core excl root = {101,102,103,104,105,109,110,114} (8 nodes); largest_branch = 2.
    // Total used excl root = 10. Adding [108, 107] (2 nodes) with budget = 10 -> trim = 2.
    // Safe bridge must route through 108 (not keystone 106).
    // Removable leaves in core: 102 (notable), 104 (stats=2), 105 (stats=1), 114 (stats=1).
    // 103 (attr), 109 (unlockConstraint of added 107!), 110 (socket) must stay!
    // After removing 105 (stats=1, smallest id), 114 (stats=1, next smallest id) is removed.
    let res = g
        .exchange_path(&used, &bound, 100, 107, &[], 10, 2, Some(3), None, &mut scratch)
        .expect("should find path via 108");
    assert_eq!(res.added, vec![108, 107]);
    assert_eq!(res.removed, vec![105, 114]);

    // Custom node_values: make 105 and 114 valuable so 104 and 102 are trimmed instead.
    let mut vals = vec![0.0; g.len()];
    vals[g.idx_of(105).unwrap() as usize] = 10.0;
    vals[g.idx_of(114).unwrap() as usize] = 10.0;
    vals[g.idx_of(104).unwrap() as usize] = -2.0;
    vals[g.idx_of(102).unwrap() as usize] = -1.0;
    let res_val = g
        .exchange_path(
            &used,
            &bound,
            100,
            107,
            &[],
            10,
            2,
            Some(3),
            Some(&vals),
            &mut scratch,
        )
        .expect("should find path with custom values");
    assert_eq!(res_val.added, vec![108, 107]);
    assert_eq!(res_val.removed, vec![102, 104]);

    // max_hops cutoff = 1 rejects 2-hop path to 107.
    assert!(g
        .exchange_path(&used, &bound, 100, 107, &[], 10, 2, Some(1), None, &mut scratch)
        .is_none());

    // Target already used -> None.
    assert!(g
        .exchange_path(&used, &bound, 100, 105, &[], 10, 2, None, None, &mut scratch)
        .is_none());

    // Locking all removable leaves so trim=2 cannot be satisfied -> None.
    assert!(g
        .exchange_path(
            &used,
            &bound,
            100,
            107,
            &[102, 104, 105, 114],
            10,
            2,
            Some(3),
            None,
            &mut scratch
        )
        .is_none());

    // Target behind an unreachable / bound-only choke: bind 108, path to 113 via 108->107 is blocked
    // and 106 is a keystone -> None.
    assert!(g
        .exchange_path(
            &[100, 108, 105],
            &[108],
            100,
            113,
            &[],
            10,
            1,
            None,
            None,
            &mut scratch
        )
        .is_none());
}

#[test]
fn exchange_path_blocks_class_start_multichoice_and_contain_socket() {
    let mut b = GraphBuilder::new();
    b.node(1, FLAG_CLASS_START, 0);
    b.node(2, FLAG_CLASS_START, 0);
    b.node(3, FLAG_MULTIPLE_CHOICE_OPTION, 1);
    b.node(4, FLAG_CONTAIN_JEWEL_SOCKET, 1);
    b.node(5, FLAG_NOTABLE, 2);
    b.edge(1, 2);
    b.edge(2, 5);
    b.edge(1, 3);
    b.edge(3, 5);
    b.edge(1, 4);
    let g = b.build();
    let mut scratch = GraphScratch::new();

    // Both routes to 5 go through disallowed bridges (class start 2, multiple-choice 3).
    assert!(g
        .exchange_path(&[1, 4], &[], 1, 5, &[], 10, 0, None, None, &mut scratch)
        .is_none());

    // Add a safe route 1 -- 6 -- 5; trimming must fail because only leaf 4 has FLAG_CONTAIN_JEWEL_SOCKET.
    let mut b2 = GraphBuilder::new();
    b2.node(1, FLAG_CLASS_START, 0);
    b2.node(4, FLAG_CONTAIN_JEWEL_SOCKET, 1);
    b2.node(5, FLAG_NOTABLE, 2);
    b2.node(6, 0, 1);
    b2.edge(1, 4);
    b2.edge(1, 6);
    b2.edge(6, 5);
    let g2 = b2.build();
    assert!(g2
        .exchange_path(&[1, 4], &[], 1, 5, &[], 1, 0, None, None, &mut scratch)
        .is_none());
}

#[test]
fn exchange_path_zero_value_normalization_ties_by_notable_stats_id() {
    let mut b = GraphBuilder::new();
    b.node(1, FLAG_CLASS_START, 0);
    b.node(2, 0, 1);
    b.node(3, 0, 1);
    b.node(4, 0, 1);
    b.edge(1, 2);
    b.edge(1, 3);
    b.edge(1, 4);
    let g = b.build();
    let mut scratch = GraphScratch::new();
    let mut vals = vec![0.0; g.len()];
    vals[g.idx_of(3).unwrap() as usize] = -0.0;
    let res = g
        .exchange_path(&[1, 2, 3], &[], 1, 4, &[], 2, 0, None, Some(&vals), &mut scratch)
        .unwrap();
    // -0.0 and +0.0 must tie so node 2 (smaller id) is removed before node 3.
    assert_eq!(res.added, vec![4]);
    assert_eq!(res.removed, vec![2]);
}

#[test]
fn exchange_main_set_path_rules_and_attr_bridge_target() {
    let mut b = GraphBuilder::new();
    // Core: 10 (root) -- 11 (core)
    // Branch 1: 11 -- 12 (leaf, stats=1)
    //           11 -- 13 (trunk protected leaf)
    // Branch 2: 11 -- 14 (set 2)
    // Candidate bridges from 12:
    //   12 -- 15 (safe) -- 16 (target notable with FLAG_TRUNK_PROTECTED | FLAG_ALLOW_ATTR_BRIDGE)
    //   12 -- 17 (attribute, disallowed as bridge) -- 18 (notable)
    //   12 -- 19 (trunk protected, disallowed as bridge) -- 20 (notable)
    //   12 -- 21 (non-notable, rejected as target)
    b.node(10, FLAG_CLASS_START, 0);
    b.node(11, 0, 1);
    b.node(12, 0, 1);
    b.node(13, FLAG_TRUNK_PROTECTED, 1);
    b.node(14, 0, 1);
    b.node(15, 0, 1);
    b.node(16, FLAG_NOTABLE | FLAG_TRUNK_PROTECTED | FLAG_ALLOW_ATTR_BRIDGE, 2);
    b.node(17, FLAG_ATTRIBUTE, 1);
    b.node(18, FLAG_NOTABLE, 2);
    b.node(19, FLAG_TRUNK_PROTECTED, 1);
    b.node(20, FLAG_NOTABLE, 2);
    b.node(21, 0, 1);
    // Additional branch-1 leaf on 11 so we can trim without breaking path [12, 15, 16].
    b.node(22, 0, 1);

    b.edge(10, 11);
    b.edge(11, 12);
    b.edge(11, 13);
    b.edge(11, 14);
    b.edge(11, 22);
    b.edge(12, 15);
    b.edge(15, 16);
    b.edge(12, 17);
    b.edge(17, 18);
    b.edge(12, 19);
    b.edge(19, 20);
    b.edge(12, 21);

    let g = b.build();
    let mut scratch = GraphScratch::new();
    let used = [10, 11, 12, 13, 14, 22];
    let bindings = [(12, 1), (13, 1), (22, 1), (14, 2)];

    // weapon_set_cap = 3, budget = 10 -> adding [15, 16] gives branch=5 -> trim=2.
    // 12 is on path, 13 is trunk-protected, only 22 is removable -> None!
    assert!(g
        .exchange_main_set_path(&used, &bindings, 10, 16, &[], 10, 3, Some(3), &mut scratch)
        .is_none());

    // weapon_set_cap = 4 -> trim=1, removes 22, adds [15, 16].
    let res = g
        .exchange_main_set_path(&used, &bindings, 10, 16, &[], 10, 4, Some(3), &mut scratch)
        .expect("attr-bridge notable target should be reachable");
    assert_eq!(res.added, vec![15, 16]);
    assert_eq!(res.removed, vec![22]);

    // Attribute bridge disallowed (18 behind 17).
    assert!(g
        .exchange_main_set_path(&used, &bindings, 10, 18, &[], 10, 6, Some(3), &mut scratch)
        .is_none());

    // Trunk-protected bridge disallowed (20 behind 19).
    assert!(g
        .exchange_main_set_path(&used, &bindings, 10, 20, &[], 10, 6, Some(3), &mut scratch)
        .is_none());

    // Non-notable target rejected (21).
    assert!(g
        .exchange_main_set_path(&used, &bindings, 10, 21, &[], 10, 6, Some(3), &mut scratch)
        .is_none());

    // Missing branch 1 nodes -> None.
    assert!(g
        .exchange_main_set_path(&[10, 11, 14], &[(14, 2)], 10, 16, &[], 10, 6, Some(3), &mut scratch)
        .is_none());

    // Target already allocated -> None.
    assert!(g
        .exchange_main_set_path(&[10, 11, 12, 16], &[(12, 1)], 10, 16, &[], 10, 6, Some(3), &mut scratch)
        .is_none());

    // Target with FLAG_TRUNK_PROTECTED without FLAG_ALLOW_ATTR_BRIDGE is rejected.
    let mut b2 = GraphBuilder::new();
    b2.node(10, FLAG_CLASS_START, 0);
    b2.node(11, 0, 1);
    b2.node(12, FLAG_NOTABLE | FLAG_TRUNK_PROTECTED, 2);
    b2.node(13, FLAG_NOTABLE | FLAG_TRUNK_PROTECTED | FLAG_ALLOW_ATTR_BRIDGE | FLAG_KEYSTONE, 2);
    b2.node(14, FLAG_MULTIPLE_CHOICE_OPTION, 1);
    b2.node(15, FLAG_NOTABLE, 2);
    b2.edge(10, 11);
    b2.edge(11, 12);
    b2.edge(11, 13);
    b2.edge(11, 14);
    b2.edge(14, 15);
    let g2 = b2.build();
    assert!(g2
        .exchange_main_set_path(&[10, 11], &[(11, 1)], 10, 12, &[], 10, 6, Some(3), &mut scratch)
        .is_none());
    // Hard flag (FLAG_KEYSTONE) blocks target even if FLAG_ALLOW_ATTR_BRIDGE is set.
    assert!(g2
        .exchange_main_set_path(&[10, 11], &[(11, 1)], 10, 13, &[], 10, 6, Some(3), &mut scratch)
        .is_none());
    // Multiple-choice option blocked as bridge.
    assert!(g2
        .exchange_main_set_path(&[10, 11], &[(11, 1)], 10, 15, &[], 10, 6, Some(3), &mut scratch)
        .is_none());

    // Stranded set-2 branch causes post-removal tree_issues failure -> None.
    let mut b3 = GraphBuilder::new();
    b3.node(10, FLAG_CLASS_START, 0);
    b3.node(11, 0, 1);
    b3.node(12, FLAG_NOTABLE, 2);
    b3.node(99, 0, 1); // disconnected set-2 node
    b3.edge(10, 11);
    b3.edge(11, 12);
    let g3 = b3.build();
    assert!(g3
        .exchange_main_set_path(&[10, 11, 99], &[(11, 1), (99, 2)], 10, 12, &[], 10, 6, Some(3), &mut scratch)
        .is_none());
}

#[test]
fn solve_mwcs_steiner_protected_cluster_and_two_opt() {
    // 1) Protected node connection + positive cluster preferred over distant high-weight node.
    let mut b = GraphBuilder::new();
    // Root = 1
    // Protected branch: 1 -- 2 (0.01) -- 3 (0.01, protected)
    // Nearby dense cluster: 1 -- 10 (0.5) -- 11 (1.0) -- 12 (1.0)
    // Distant lone node: 1 -- 20..24 (0.0 each) -- 25 (2.0)  (avg = 2/6 = 0.333 < cluster)
    b.node(1, FLAG_CLASS_START, 0);
    b.node(2, 0, 1);
    b.node(3, FLAG_NOTABLE, 2);
    b.node(10, 0, 1);
    b.node(11, FLAG_NOTABLE, 2);
    b.node(12, FLAG_NOTABLE, 2);
    for id in 20..=25 {
        b.node(id, 0, 1);
    }
    b.edge(1, 2);
    b.edge(2, 3);
    b.edge(1, 10);
    b.edge(10, 11);
    b.edge(11, 12);
    b.edge(1, 20);
    b.edge(20, 21);
    b.edge(21, 22);
    b.edge(22, 23);
    b.edge(23, 24);
    b.edge(24, 25);

    let g = b.build();
    let mut weights = vec![0.0f64; g.len()];
    weights[g.idx_of(2).unwrap() as usize] = 0.01;
    weights[g.idx_of(3).unwrap() as usize] = 0.01;
    weights[g.idx_of(10).unwrap() as usize] = 0.5;
    weights[g.idx_of(11).unwrap() as usize] = 1.0;
    weights[g.idx_of(12).unwrap() as usize] = 1.0;
    weights[g.idx_of(25).unwrap() as usize] = 2.0;

    let mut scratch = GraphScratch::new();
    let res = g.solve_mwcs_steiner(1, 5, &weights, &[3], 14, 16, None, &mut scratch);
    assert_eq!(res.nodes.len(), 5);
    assert!(res.nodes.contains(&2));
    assert!(res.nodes.contains(&3));
    assert!(res.nodes.contains(&10));
    assert!(res.nodes.contains(&11));
    assert!(res.nodes.contains(&12));
    assert!(!res.nodes.contains(&25));
    assert!((res.total_weight - 2.52).abs() < 1e-9);
    // BFS ordering: depth-1 nodes (2, 10) must precede depth-2 nodes (3, 11), before depth-3 (12).
    assert_eq!(&res.nodes[0..2], &[2, 10]);
    assert_eq!(&res.nodes[2..4], &[3, 11]);
    assert_eq!(res.nodes[4], 12);

    // 2) Subtree 2-opt escapes greedy local optimum:
    // Root = 1, max_passives = 3.
    // Branch A: 1 -- 2 (1.0) -- 3 (0.1) -- 4 (0.1)   -> greedy picks 2 (1.0), then 3 (0.1), then 4 (0.1) = 1.2
    // Branch B: 1 -- 5 (0.0) -- 6 (0.0) -- 7 (2.8)   -> avg 2.8/3 = 0.933 < 1.0, so greedy starts on Branch A!
    // After 2-opt prunes [2,3,4] (avg 0.4) and refills with [5,6,7] (total 2.8 > 1.2), global optimum is found!
    let mut b2 = GraphBuilder::new();
    for id in [1, 2, 3, 4, 5, 6, 7] {
        b2.node(id, 0, 1);
    }
    b2.edge(1, 2);
    b2.edge(2, 3);
    b2.edge(3, 4);
    b2.edge(1, 5);
    b2.edge(5, 6);
    b2.edge(6, 7);
    let g2 = b2.build();
    let mut w2 = vec![0.0f64; g2.len()];
    w2[g2.idx_of(2).unwrap() as usize] = 1.0;
    w2[g2.idx_of(3).unwrap() as usize] = 0.1;
    w2[g2.idx_of(4).unwrap() as usize] = 0.1;
    w2[g2.idx_of(7).unwrap() as usize] = 2.8;

    let greedy = g2.solve_mwcs_steiner(1, 3, &w2, &[], 14, 0, None, &mut scratch);
    assert_eq!(greedy.nodes, vec![2, 3, 4]);
    assert!((greedy.total_weight - 1.2).abs() < 1e-9);

    let opted = g2.solve_mwcs_steiner(1, 3, &w2, &[], 14, 16, None, &mut scratch);
    assert_eq!(opted.nodes, vec![5, 6, 7]);
    assert!((opted.total_weight - 2.8).abs() < 1e-9);

    // 3) Allowed mask excludes branch B.
    let mut mask = 0u64;
    for id in [1, 2, 3, 4] {
        mask |= 1u64 << g2.idx_of(id).unwrap();
    }
    let masked = g2.solve_mwcs_steiner(1, 3, &w2, &[], 14, 16, Some(&[mask]), &mut scratch);
    assert_eq!(masked.nodes, vec![2, 3, 4]);

    // 4) Negative bridge worth paying for vs too expensive, and over-budget protected node skipped.
    let mut b3 = GraphBuilder::new();
    for id in [1, 2, 3, 4, 5, 6, 7] {
        b3.node(id, 0, 1);
    }
    b3.edge(1, 2);
    b3.edge(2, 3); // bridge -0.5 to 5.0
    b3.edge(1, 4);
    b3.edge(4, 5); // bridge -3.0 to 2.0 (net negative)
    b3.edge(1, 6);
    b3.edge(6, 7); // protected node out of budget when max_passives = 1
    let g3 = b3.build();
    let mut w3 = vec![0.0f64; g3.len()];
    w3[g3.idx_of(2).unwrap() as usize] = -0.5;
    w3[g3.idx_of(3).unwrap() as usize] = 5.0;
    w3[g3.idx_of(4).unwrap() as usize] = -3.0;
    w3[g3.idx_of(5).unwrap() as usize] = 2.0;
    let res3 = g3.solve_mwcs_steiner(1, 2, &w3, &[], 14, 16, None, &mut scratch);
    assert_eq!(res3.nodes, vec![2, 3]);
    assert!((res3.total_weight - 4.5).abs() < 1e-9);
    let res4 = g3.solve_mwcs_steiner(1, 1, &w3, &[7], 14, 16, None, &mut scratch);
    assert!(res4.nodes.is_empty());
}

#[test]
fn stress_benchmark_5459_node_tree() {
    let n = 5459usize;
    let mut b = GraphBuilder::new();
    for i in 0..n {
        let id = 10_000 + (i as u32) * 3; // sparse non-contiguous IDs
        let mut flags = 0u16;
        if i == 0 {
            flags |= FLAG_CLASS_START;
        } else if i % 17 == 0 {
            flags |= FLAG_NOTABLE;
        } else if i % 5 == 0 {
            flags |= FLAG_ATTRIBUTE;
        } else if i % 131 == 0 {
            flags |= FLAG_JEWEL_SOCKET;
        }
        b.node(id, flags, if (flags & FLAG_NOTABLE) != 0 { 2 } else { 1 });
    }
    // Build a connected tree with cross-links simulating the real PoE2 passive tree.
    for i in 1..n {
        let parent = (i - 1) / 3;
        b.edge(10_000 + (parent as u32) * 3, 10_000 + (i as u32) * 3);
        if i > 10 && i % 7 == 0 {
            let peer = i - 4;
            b.edge(10_000 + (peer as u32) * 3, 10_000 + (i as u32) * 3);
        }
    }
    let g = b.build();
    let mut scratch = GraphScratch::with_capacity(n);
    let root_id = 10_000u32;

    // 110 allocated nodes from root; node 5400 is 4 hops away (1799 -> 599 -> 199 -> 66).
    let used: Vec<u32> = (0..110).map(|i| 10_000 + (i as u32) * 3).collect();
    let target_id = 10_000 + 5400 * 3;

    // Warm up once, then time 100 exchange_path calls.
    let warm = g.exchange_path(&used, &[], root_id, target_id, &[], 109, 0, Some(6), None, &mut scratch);
    assert!(warm.is_some());
    assert!(warm.as_ref().unwrap().added.len() >= 3);

    let t0 = Instant::now();
    let iters = 100u32;
    for _ in 0..iters {
        let res = g.exchange_path(&used, &[], root_id, target_id, &[], 109, 0, Some(6), None, &mut scratch);
        assert!(res.is_some());
    }
    let avg_exchange_us = t0.elapsed().as_secs_f64() * 1e6 / (iters as f64);

    // Deterministic synthetic weights across all 5,459 nodes.
    let weights: Vec<f64> = (0..n)
        .map(|i| {
            let h = ((i as u64).wrapping_mul(6364136223846793005).wrapping_add(1)) >> 48;
            let base = (h as f64) / 65535.0;
            if g.has_flag(i as u32, FLAG_NOTABLE) {
                base * 0.25
            } else {
                base * 0.02
            }
        })
        .collect();

    let t1 = Instant::now();
    let mwcs = g.solve_mwcs_steiner(root_id, 115, &weights, &[], 14, 16, None, &mut scratch);
    let mwcs_ms = t1.elapsed().as_secs_f64() * 1e3;

    assert_eq!(mwcs.nodes.len(), 115);
    assert!(mwcs.total_weight > 0.0);
    // Verify the returned MWCS tree (plus root) is connected.
    let mut sub_idx: Vec<u32> = Vec::with_capacity(116);
    sub_idx.push(g.idx_of(root_id).unwrap());
    for nid in &mwcs.nodes {
        sub_idx.push(g.idx_of(*nid).unwrap());
    }
    assert!(g.is_connected_subset(&sub_idx, &mut scratch));

    std::eprintln!(
        "stress_benchmark_5459: avg exchange_path = {avg_exchange_us:.1} us, solve_mwcs_steiner = {mwcs_ms:.2} ms, total_weight = {:.4}",
        mwcs.total_weight
    );
    // Debug builds are slower than release, so keep the assertion generous while catching regressions.
    assert!(avg_exchange_us < 10_000.0);
}
