"""Bit-exact parity and performance regression tests for cached adjacency-dict
graph optimizations in `milp_tree_solver.py` and `tree_recovery.py`."""

from __future__ import annotations

from copy import deepcopy
import gc
import random
import time
from types import SimpleNamespace as NS

import networkx as nx
import pytest

from poe2_engine.data_extractor import load_game_data
from poe2_engine.milp_tree_solver import _adj_map as _milp_adj_map, solve_mwcs_steiner
from poe2_engine.tree_recovery import (
    SETS,
    _adj_map as _rec_adj_map,
    _budget,
    _connect,
    _graph,
    exchange_main_set_path,
    exchange_path,
    tree_issues,
)


# ---------------------------------------------------------------------------
# Reference NetworkX implementations (exact pre-optimization algorithms)
# ---------------------------------------------------------------------------


def _ref_solve_mwcs_steiner(
    g: nx.Graph,
    root: int,
    max_passives: int,
    node_weights: dict[int, float],
    protected_nodes: set[int] | None = None,
    max_hop: int = 14,
    two_opt_rounds: int = 16,
) -> tuple[list[int], float, float]:
    t0 = time.perf_counter()
    prot = {n for n in (protected_nodes or set()) if n in g} | {root}

    alloc: set[int] = {root}
    for p in sorted(prot):
        if p == root or p in alloc:
            continue
        try:
            path = nx.shortest_path(g, root, p)
            if len((alloc | set(path)) - {root}) <= max_passives:
                alloc.update(path)
        except Exception:
            pass
    prot_conn = set(alloc)

    def _fill(start_set: set[int], banned: set[int] | None = None, hop_lim: int = max_hop) -> set[int]:
        cur = set(start_set)
        ban = banned or set()
        while len(cur) - 1 < max_passives:
            rem = max_passives - (len(cur) - 1)
            lim = min(rem, hop_lim)
            d_cur: dict[int, int] = {u: 0 for u in cur}
            par: dict[int, int] = {}
            q = list(cur)
            head = 0
            while head < len(q):
                u = q[head]
                head += 1
                du = d_cur[u]
                if du >= lim:
                    continue
                for v in g.neighbors(u):
                    if v not in d_cur and v not in ban:
                        d_cur[v] = du + 1
                        par[v] = u
                        q.append(v)

            best_eff = 1e-6
            best_path: list[int] | None = None
            for v, dv in d_cur.items():
                if dv == 0 or dv > rem:
                    continue
                wv = node_weights.get(v, 0.0)
                if wv <= 1e-5:
                    continue
                path: list[int] = []
                p = v
                pw = 0.0
                while p not in cur:
                    path.append(p)
                    pw += node_weights.get(p, 0.0)
                    p = par[p]
                eff = pw / len(path)
                if eff > best_eff:
                    best_eff = eff
                    best_path = path
            if not best_path:
                break
            cur.update(best_path)
        return cur

    alloc = _fill(alloc, hop_lim=max_hop)
    cur_val = sum(node_weights.get(n, 0.0) for n in alloc if n != root)

    for _ in range(two_opt_rounds):
        sub = g.subgraph(alloc)
        bfs_t = nx.bfs_tree(sub, root)
        desc_map: dict[int, set[int]] = {}
        for u in reversed(list(nx.topological_sort(bfs_t))):
            ds = {u}
            for c in bfs_t.successors(u):
                ds |= desc_map[c]
            desc_map[u] = ds

        cands: list[tuple[float, int, set[int]]] = []
        for u, ds in desc_map.items():
            if u == root or len(ds) > 14 or (ds & prot_conn):
                continue
            val = sum(node_weights.get(x, 0.0) for x in ds)
            cands.append((val / len(ds), u, ds))
        cands.sort(key=lambda x: x[0])

        improved = False
        for _avg_w, _u, ds in cands[:10]:
            rem_set = alloc - ds
            if not nx.is_connected(g.subgraph(rem_set)):
                continue
            trial = _fill(rem_set, banned=ds, hop_lim=min(12, max_hop))
            t_val = sum(node_weights.get(n, 0.0) for n in trial if n != root)
            if t_val > cur_val + 1e-4:
                alloc = trial
                cur_val = t_val
                improved = True
                break
        if not improved:
            break

    visited = {root}
    q = [root]
    ordered: list[int] = []
    while q:
        u = q.pop(0)
        for v in g.neighbors(u):
            if v in alloc and v not in visited:
                visited.add(v)
                ordered.append(v)
                q.append(v)

    return ordered[:max_passives], cur_val, time.perf_counter() - t0


def _ref_exchange_path(gd, spec, target, *, locked=(), max_passives=None, max_hops=None, value=None):
    graph, root = _graph(gd, spec)
    bindings = {int(k): int(v) for k, v in spec.get("weaponSets", {}).items()}
    used = set(map(int, spec["nodes"])) & set(graph)
    bound = used.intersection(bindings)
    core = (used - bound) | {root}
    if target in used or target not in graph:
        return None
    safe = graph.subgraph(
        n for n in graph if n not in bound and (
            n in core or n == target or not any(
                gd.nodes[n].get(k) for k in ("isClassStart", "isKeystone", "isMultipleChoiceOption", "isJewelSocket")
            )
        )
    )
    try:
        _, path = nx.multi_source_dijkstra(safe, sorted(core), target=target, cutoff=max_hops)
    except (nx.NetworkXNoPath, nx.NodeNotFound):
        return None
    add = path[1:]
    largest = max((sum(bindings[n] == i for n in bound) for i in SETS), default=0)
    trim = len(add) + len(core) - 1 + largest - _budget(gd, spec, max_passives)
    remove = set()
    keep = set(path) | {root} | set(map(int, locked))
    for n in used | set(add):
        constraint = gd.nodes[n].get("unlockConstraint")
        if isinstance(constraint, dict):
            keep.update(map(int, constraint.get("nodes", ())))
    for _ in range(trim):
        sub = graph.subgraph((used | {root}) - remove)
        leaves = [
            n for n in core - keep - remove
            if sub.degree(n) == 1
            and not any(
                gd.nodes[n].get(k) for k in ("isKeystone", "isJewelSocket", "isAttribute", "containJewelSocket")
            )
        ]
        if not leaves:
            return None
        remove.add(
            min(
                leaves,
                key=lambda n: (
                    value(n) if value else 0,
                    bool(gd.nodes[n].get("isNotable")),
                    len(gd.nodes[n].get("stats", ())),
                    n,
                ),
            )
        )
    result = deepcopy(spec)
    result["nodes"] = [n for n in spec["nodes"] if int(n) not in remove] + add
    attrs = result.setdefault("attributeChoices", {})
    for n in remove:
        attrs.pop(str(n), None)
        attrs.pop(n, None)
    for n in add:
        if gd.nodes[n].get("isAttribute"):
            attrs[str(n)] = 1
    return result, add, sorted(remove)


def _ref_exchange_main_set_path(gd, spec, target, *, locked=(), max_passives=None, max_hops=3):
    from poe2_engine.tree_optimizer import ascendancy_point_bonuses, is_trunk_protected_node

    if spec.get("activeWeaponSet", 1) != 1 or spec.get("one_button"):
        return None
    graph, root = _graph(gd, spec)
    bindings = {int(k): int(v) for k, v in spec.get("weaponSets", {}).items()}
    allocated = set(map(int, spec["nodes"]))
    used = allocated.intersection(graph) - {root}
    branch = {n for n in used if bindings.get(n) == 1}
    core = (used - bindings.keys()) | {root}
    if not branch or target in allocated or target not in graph or not gd.nodes[target].get("isNotable"):
        return None

    def available(n):
        if n in branch:
            return True
        meta = gd.nodes[n]
        if n in core or n in bindings or meta.get("isAttribute") or meta.get("isMultipleChoiceOption"):
            return False
        return not is_trunk_protected_node(meta, allow_attribute_bridge=n == target)

    if not available(target):
        return None
    safe = nx.subgraph_view(graph, filter_node=available)
    try:
        _, path = nx.multi_source_dijkstra(safe, sorted(branch), target=target, cutoff=max_hops)
    except (nx.NetworkXNoPath, nx.NodeNotFound):
        return None
    add = path[1:]
    _, converted = ascendancy_point_bonuses(gd, allocated, spec.get("attributeChoices"))
    cap = min(
        gd.constants.get("maxWeaponSetPoints", 24) + converted,
        _budget(gd, spec, max_passives) - len(core) + 1,
    )
    trim = max(0, len(branch) + len(add) - cap)
    keep = set(path) | set(map(int, locked))
    for n in allocated | set(add):
        constraint = gd.nodes.get(n, {}).get("unlockConstraint")
        if isinstance(constraint, dict):
            keep.update(map(int, constraint.get("nodes", ())))
    remove = set()
    for _ in range(trim):
        sub = graph.subgraph((core | branch) - remove)
        leaves = [
            n for n in branch - keep - remove
            if sub.degree(n) == 1
            and not is_trunk_protected_node(gd.nodes[n])
            and not gd.nodes[n].get("isMultipleChoiceOption")
        ]
        if not leaves:
            return None
        remove.add(
            min(
                leaves,
                key=lambda n: (
                    bool(gd.nodes[n].get("isNotable")),
                    len(gd.nodes[n].get("stats", ())),
                    n,
                ),
            )
        )
    result = deepcopy(spec)
    result["nodes"] = [n for n in spec["nodes"] if int(n) not in remove] + add
    attrs = result.get("attributeChoices", {})
    for n in remove:
        for table in (result["weaponSets"], attrs):
            table.pop(str(n), None)
            table.pop(n, None)
    result["weaponSets"].update({str(n): 1 for n in add})
    if tree_issues(gd, result, max_passives=max_passives):
        return None
    return result, add, sorted(remove)


@pytest.fixture(scope="module")
def game_data():
    return load_game_data()


def _six_class_archetypes(gd):
    """Return one representative ClassInfo for each of the 6 unique tree starting locations."""
    seen: set[int] = set()
    reps = []
    for cid in sorted(gd.classes):
        cls = gd.classes[cid]
        if cls.start_node_id not in seen:
            seen.add(cls.start_node_id)
            reps.append(cls)
    assert len(reps) >= 6
    return reps


# ---------------------------------------------------------------------------
# Cache safety tests (fresh synthetic graphs, mutations, SubGraph views)
# ---------------------------------------------------------------------------


def test_adj_map_cache_invalidation_on_mutation_and_gc():
    for fn in (_milp_adj_map, _rec_adj_map):
        g = nx.Graph([(0, 1), (1, 2)])
        adj1 = fn(g)
        assert adj1 == {0: (1,), 1: (0, 2), 2: (1,)}
        assert fn(g) is adj1  # O(1) cache hit

        # SubGraph view also caches and invalidates when parent graph mutates
        sg = g.subgraph([0, 1, 2])
        sadj1 = fn(sg)
        assert sadj1 == {0: (1,), 1: (0, 2), 2: (1,)}
        assert fn(sg) is sadj1

        g.add_edge(0, 2)
        adj2 = fn(g)
        assert adj2 is not adj1
        assert set(adj2[0]) == {1, 2}
        sadj2 = fn(sg)
        assert sadj2 is not sadj1
        assert set(sadj2[0]) == {1, 2}

        g.remove_edge(0, 2)
        adj3 = fn(g)
        assert adj3[0] == (1,)

        # Rapid creation/disposal of fresh synthetic graphs must never collide on reused id()
        for k in range(30):
            fg = nx.path_graph(k + 3)
            fadj = fn(fg)
            assert len(fadj) == k + 3
            assert fadj[k + 2] == (k + 1,)
        gc.collect()


# ---------------------------------------------------------------------------
# Synthetic graph bit-exact parity tests (tie-breaking & edge cases)
# ---------------------------------------------------------------------------


def test_solve_mwcs_steiner_synthetic_bit_exact_and_fp_cancellation(monkeypatch):
    monkeypatch.setenv("POE2_USE_RUST_ACCEL", "0")
    # Diamond + multi-branch synthetic graph with ties and adversarial cancelling weights
    g = nx.Graph([
        (0, 1), (0, 2), (1, 3), (2, 3),
        (3, 4), (3, 5), (4, 6), (5, 6),
        (6, 7), (6, 8), (7, 9), (8, 9),
        (2, 10), (10, 11), (11, 12),
        (1, 13), (13, 14), (14, 15),
    ])
    weight_cases = [
        # Exact tie weights across symmetric diamonds
        {1: 0.01, 2: 0.01, 3: 0.05, 4: 0.0, 5: 0.0, 6: 0.08, 7: 0.02, 8: 0.02, 9: 0.06, 12: 0.09, 15: 0.09},
        # Adversarial IEEE-754 cancelling weights (+1e9, -1e9, small positive)
        {1: 1e9, 2: 1e9, 3: -1e9, 4: 0.003, 5: 0.003, 6: 0.005, 7: -1e9, 9: 1e9 + 0.01, 10: 0.0, 11: 0.0, 12: 0.02},
        # Sparse weights with negative traps
        {1: -0.05, 2: 0.0, 3: 0.04, 4: -0.02, 5: 0.0, 6: 0.09, 10: -0.01, 11: 0.02, 12: 0.05},
    ]
    for weights in weight_cases:
        for prot in (None, {6}, {9, 12}):
            for budget in (5, 9, 12):
                r_nodes, r_val, _ = _ref_solve_mwcs_steiner(g, 0, budget, weights, protected_nodes=prot)
                n_nodes, n_val, _ = solve_mwcs_steiner(g, 0, budget, weights, protected_nodes=prot)
                assert n_nodes == r_nodes
                assert n_val == r_val
                assert 0 not in n_nodes
                assert len(n_nodes) <= budget
                assert nx.is_connected(g.subgraph(set(n_nodes) | {0}))


def test_exchange_path_synthetic_diamond_ties_and_leaf_collapse(monkeypatch):
    monkeypatch.setenv("POE2_USE_RUST_ACCEL", "0")
    # Multiple equal-length shortest paths from core={0, 1, 2} to target=6, plus a 2-node leaf stub
    g = nx.Graph([
        (0, 1), (0, 2),
        (1, 3), (2, 3),
        (1, 4), (2, 5),
        (3, 6), (4, 6), (5, 6),
        (0, 7), (7, 8),  # removable 2-node branch
        (0, 9),          # removable 1-node leaf
        (1, 10), (10, 11),  # protected/locked test branch
    ])
    nodes = {n: {"isNotable": n in (6, 8, 9, 11), "stats": [f"stat {n}"]} for n in g}
    nodes[4]["isKeystone"] = True  # blocked bridge
    gd = NS(
        nodes=nodes,
        constants={"campaignQuestPassives": 0, "maxWeaponSetPoints": 24},
        bases_by_type={},
        find_class=lambda _: NS(ascendancies=[], start_node_id=0),
        main_graph_for=lambda *args: g,
    )
    spec = {
        "level": 9,
        "classId": 1,
        "nodes": [1, 2, 7, 8, 9, 10, 11],
        "attributeChoices": {},
        "weaponSets": {},
        "items": [],
        "skills": [],
    }
    untouched = deepcopy(spec)

    for hops in (None, 0, 1, 2, 3):
        for budget in (7, 8, 12):
            for locked in ((), (9,), (8, 9)):
                for val_fn in (None, lambda n: -n, lambda n: n % 3):
                    r = _ref_exchange_path(gd, spec, 6, locked=locked, max_passives=budget, max_hops=hops, value=val_fn)
                    n = exchange_path(gd, spec, 6, locked=locked, max_passives=budget, max_hops=hops, value=val_fn)
                    assert n == r
                    if n is not None:
                        assert not tree_issues(gd, n[0], max_passives=budget)
                        assert n[0] is not spec
                        assert n[0]["nodes"] is not spec["nodes"]
    assert spec == untouched


# ---------------------------------------------------------------------------
# Real game_data.main_graph bit-exact parity across all 6 class starts
# ---------------------------------------------------------------------------


def test_real_main_graph_bit_exact_all_six_classes(game_data, monkeypatch):
    monkeypatch.setenv("POE2_USE_RUST_ACCEL", "0")
    gd = game_data
    g = gd.main_graph
    reps = _six_class_archetypes(gd)

    for cls in reps:
        root = cls.start_node_id
        dists = nx.single_source_shortest_path_length(g, root, cutoff=26)
        reach = {n for n in dists if n == root or not gd.nodes.get(n, {}).get("isKeystone")}
        sub_g = g.subgraph(reach)

        rng = random.Random(cls.id * 97 + 13)
        weights: dict[int, float] = {}
        for n in reach:
            if n == root:
                continue
            nd = gd.nodes.get(n, {})
            if nd.get("isNotable"):
                weights[n] = rng.uniform(-0.015, 0.095)
            elif rng.random() < 0.30:
                weights[n] = rng.uniform(-0.005, 0.025)

        prot_pool = [n for n in reach if dists[n] in (4, 7) and n != root]
        prot = set(rng.sample(prot_pool, min(2, len(prot_pool))))

        r_nodes, r_val, _ = _ref_solve_mwcs_steiner(
            sub_g, root, 115, weights, protected_nodes=prot, max_hop=14, two_opt_rounds=12
        )
        n_nodes, n_val, _ = solve_mwcs_steiner(
            sub_g, root, 115, weights, protected_nodes=prot, max_hop=14, two_opt_rounds=12
        )
        assert n_nodes == r_nodes
        assert n_val == r_val
        assert nx.is_connected(g.subgraph(set(n_nodes) | {root}))

        # Verify exchange_path, exchange_main_set_path, tree_issues, and _connect parity on this tree
        spec = {
            "classId": cls.id,
            "ascendancyId": cls.ascendancies[0].id if cls.ascendancies else 0,
            "level": 92,
            "nodes": list(n_nodes),
            "attributeChoices": {str(n): 1 for n in n_nodes if gd.nodes.get(n, {}).get("isAttribute")},
            "weaponSets": {},
            "items": [],
            "skills": [{"enabled": True, "gems": [{"name": "Main", "enabled": True}]}],
            "config": {},
        }
        assert tree_issues(gd, spec) == []

        near = nx.multi_source_dijkstra_path_length(g, sorted(set(n_nodes) | {root}), cutoff=5)
        targets = [
            n for n in sorted(near)
            if n not in set(n_nodes)
            and n != root
            and gd.nodes.get(n, {}).get("isNotable")
            and not gd.nodes.get(n, {}).get("isKeystone")
        ]
        worth = lambda n, _w=weights: _w.get(n, 0.0)
        for tgt in targets[:25]:
            # Loose budget
            assert exchange_path(gd, spec, tgt, max_hops=5, value=worth) == _ref_exchange_path(
                gd, spec, tgt, max_hops=5, value=worth
            )
            # Tight budget forcing leaf trimming
            r_tight = _ref_exchange_path(gd, spec, tgt, max_hops=5, max_passives=len(n_nodes), value=worth)
            n_tight = exchange_path(gd, spec, tgt, max_hops=5, max_passives=len(n_nodes), value=worth)
            assert n_tight == r_tight
            if n_tight is not None:
                assert tree_issues(gd, n_tight[0], max_passives=len(n_nodes)) == []

        # Weapon-set branch parity (exchange_main_set_path + exchange_path with bound leaves)
        sub_alloc = g.subgraph(set(n_nodes) | {root})
        bound_leaves = [
            x for x in n_nodes
            if sub_alloc.degree(x) == 1
            and not gd.nodes.get(x, {}).get("isKeystone")
            and not gd.nodes.get(x, {}).get("isJewelSocket")
            and not gd.nodes.get(x, {}).get("isAttribute")
        ]
        if bound_leaves:
            ws_spec = deepcopy(spec)
            ws_spec["weaponSets"] = {str(x): 1 for x in bound_leaves[:4]}
            assert tree_issues(gd, ws_spec) == []
            for tgt in targets[:15]:
                assert exchange_main_set_path(gd, ws_spec, tgt, max_hops=5) == _ref_exchange_main_set_path(
                    gd, ws_spec, tgt, max_hops=5
                )
                assert exchange_path(gd, ws_spec, tgt, max_hops=5, max_passives=len(n_nodes)) == _ref_exchange_path(
                    gd, ws_spec, tgt, max_hops=5, max_passives=len(n_nodes)
                )

        # Stranded tree reconnection via _connect
        stranded = deepcopy(spec)
        stranded["nodes"] = [x for idx, x in enumerate(n_nodes) if idx not in (8, 22, 37)]
        err = _connect(gd, stranded, set())
        assert err == ""
        assert nx.is_connected(g.subgraph((set(stranded["nodes"]) & set(g)) | {root}))


# ---------------------------------------------------------------------------
# Wall-clock performance benchmark assertions (600x exchange_path + MILP)
# ---------------------------------------------------------------------------


def test_wall_clock_speedup_exchange_path_and_solve_mwcs_steiner(game_data, monkeypatch):
    monkeypatch.setenv("POE2_USE_RUST_ACCEL", "0")
    gd = game_data
    g = gd.main_graph
    cls = gd.classes[2]  # Ranger
    root = cls.start_node_id
    dists = nx.single_source_shortest_path_length(g, root, cutoff=26)
    reach = {n for n in dists if n == root or not gd.nodes.get(n, {}).get("isKeystone")}
    sub_g = g.subgraph(reach)

    weights_list = []
    for s in range(10):
        rng = random.Random(2000 + s)
        weights_list.append({
            n: (rng.uniform(-0.01, 0.09) if gd.nodes.get(n, {}).get("isNotable") else rng.uniform(0.0, 0.025))
            for n in reach
            if n != root and (gd.nodes.get(n, {}).get("isNotable") or rng.random() < 0.35)
        })

    # 1. Benchmark 10x solve_mwcs_steiner(sub_g) — 2 rounds x 5 Pareto slopes
    t0 = time.perf_counter()
    ref_milp_results = [
        _ref_solve_mwcs_steiner(sub_g, root, 120, w, max_hop=14, two_opt_rounds=12)[:2]
        for w in weights_list
    ]
    t1 = time.perf_counter()
    opt_milp_results = [
        solve_mwcs_steiner(sub_g, root, 120, w, max_hop=14, two_opt_rounds=12)[:2]
        for w in weights_list
    ]
    t2 = time.perf_counter()

    assert opt_milp_results == ref_milp_results
    milp_ref_ms = (t1 - t0) * 1000.0
    milp_opt_ms = (t2 - t1) * 1000.0
    milp_speedup = milp_ref_ms / max(milp_opt_ms, 1e-6)
    assert milp_speedup >= 5.0, (
        f"Expected >=5x speedup on 10x solve_mwcs_steiner, got {milp_speedup:.2f}x "
        f"(ref={milp_ref_ms:.1f}ms, opt={milp_opt_ms:.1f}ms)"
    )

    # 2. Benchmark 600x exchange_path on real main_graph
    base_nodes = opt_milp_results[-1][0]
    spec = {
        "classId": cls.id,
        "ascendancyId": cls.ascendancies[0].id if cls.ascendancies else 0,
        "level": 95,
        "nodes": list(base_nodes),
        "attributeChoices": {str(n): 1 for n in base_nodes if gd.nodes.get(n, {}).get("isAttribute")},
        "weaponSets": {},
        "items": [{"slot": f"Slot {i}", "raw": "Rarity: RARE\nTest Bow\nShort Bow\n" + "Mod\n" * 8} for i in range(10)],
        "skills": [{"enabled": True, "gems": [{"name": "Lightning Arrow", "enabled": True} for _ in range(6)]} for _ in range(8)],
        "config": {"enemyIsBoss": "Pinnacle"},
    }
    near = nx.multi_source_dijkstra_path_length(g, sorted(set(base_nodes) | {root}), cutoff=5)
    targets = [
        n for n in sorted(near)
        if n not in set(base_nodes)
        and n != root
        and gd.nodes.get(n, {}).get("isNotable")
        and not gd.nodes.get(n, {}).get("isKeystone")
    ]
    assert len(targets) >= 20
    call_targets = [targets[i % len(targets)] for i in range(600)]

    t3 = time.perf_counter()
    ref_ex_summary = []
    for tgt in call_targets:
        res = _ref_exchange_path(gd, spec, tgt, max_hops=5)
        ref_ex_summary.append(None if res is None else (res[1], res[2]))
    t4 = time.perf_counter()
    opt_ex_summary = []
    for tgt in call_targets:
        res = exchange_path(gd, spec, tgt, max_hops=5)
        opt_ex_summary.append(None if res is None else (res[1], res[2]))
    t5 = time.perf_counter()

    assert opt_ex_summary == ref_ex_summary
    ex_ref_ms = (t4 - t3) * 1000.0
    ex_opt_ms = (t5 - t4) * 1000.0
    ex_speedup = ex_ref_ms / max(ex_opt_ms, 1e-6)
    assert ex_speedup >= 10.0, (
        f"Expected >=10x speedup on 600x exchange_path, got {ex_speedup:.2f}x "
        f"(ref={ex_ref_ms:.1f}ms, opt={ex_opt_ms:.1f}ms)"
    )


def test_rust_csr_graph_parity_legality_and_speedup(game_data, monkeypatch):
    """Verify the Rust CSR fast path (`poe2_graph`) preserves legality, canonical tie-breaking, and speedup."""
    from poe2_engine import native_accel

    if not native_accel.is_available():
        pytest.skip("poe2_accel native library not active or disabled via POE2_USE_RUST_ACCEL=0")

    monkeypatch.setenv("POE2_USE_RUST_ACCEL", "1")
    gd = game_data
    g = gd.main_graph
    cls = gd.classes[2]  # Ranger
    root = cls.start_node_id
    dists = nx.single_source_shortest_path_length(g, root, cutoff=26)
    reach = {n for n in dists if n == root or not gd.nodes.get(n, {}).get("isKeystone")}
    sub_g = g.subgraph(reach)

    ref_vals: list[float] = []
    rust_vals: list[float] = []
    ref_ms_total = 0.0
    rust_ms_total = 0.0
    last_nodes: list[int] = []
    last_weights: dict[int, float] = {}
    for seed in (2001, 2002, 2003, 2004, 2005):
        rng = random.Random(seed)
        weights = {
            n: (rng.uniform(-0.01, 0.09) if gd.nodes.get(n, {}).get("isNotable") else rng.uniform(0.0, 0.025))
            for n in reach
            if n != root and (gd.nodes.get(n, {}).get("isNotable") or rng.random() < 0.35)
        }
        t0 = time.perf_counter()
        _, r_val, _ = _ref_solve_mwcs_steiner(sub_g, root, 120, weights, max_hop=14, two_opt_rounds=12)
        t1 = time.perf_counter()
        n_nodes, n_val, _ = solve_mwcs_steiner(sub_g, root, 120, weights, max_hop=14, two_opt_rounds=12, game_data=gd)
        t2 = time.perf_counter()

        assert root not in n_nodes
        assert len(n_nodes) <= 120
        assert nx.is_connected(g.subgraph(set(n_nodes) | {root}))
        ref_vals.append(r_val)
        rust_vals.append(n_val)
        ref_ms_total += (t1 - t0) * 1000.0
        # Exclude one-time CSR cache construction on the first seed when timing steady-state speedup.
        if seed > 2001:
            rust_ms_total += (t2 - t1) * 1000.0
        last_nodes = n_nodes
        last_weights = weights

    # Deterministic repeatability on warm CSR cache.
    n_nodes_2, n_val_2, _ = solve_mwcs_steiner(sub_g, root, 120, last_weights, max_hop=14, two_opt_rounds=12, game_data=gd)
    assert n_nodes_2 == last_nodes and n_val_2 == rust_vals[-1]
    assert sum(rust_vals) >= sum(ref_vals) * 0.98, (
        f"Rust MWCS 5-seed total {sum(rust_vals):.4f} below ref {sum(ref_vals):.4f}"
    )
    ref_per_call = ref_ms_total / 5.0
    rust_per_call = rust_ms_total / 4.0
    assert ref_per_call / max(rust_per_call, 1e-6) >= 10.0, (
        f"Expected >=10x Rust MWCS speedup (ref={ref_per_call:.1f}ms, rust={rust_per_call:.2f}ms)"
    )

    n_nodes = last_nodes
    weights = last_weights

    spec = {
        "classId": cls.id,
        "ascendancyId": cls.ascendancies[0].id if cls.ascendancies else 0,
        "level": 95,
        "nodes": list(n_nodes),
        "attributeChoices": {str(n): 1 for n in n_nodes if gd.nodes.get(n, {}).get("isAttribute")},
        "weaponSets": {},
        "items": [],
        "skills": [{"enabled": True, "gems": [{"name": "Lightning Arrow", "enabled": True}]}],
        "config": {"enemyIsBoss": "Pinnacle"},
    }
    near = nx.multi_source_dijkstra_path_length(g, sorted(set(n_nodes) | {root}), cutoff=5)
    targets = [
        n for n in sorted(near)
        if n not in set(n_nodes)
        and n != root
        and gd.nodes.get(n, {}).get("isNotable")
        and not gd.nodes.get(n, {}).get("isKeystone")
    ][:30]
    worth = lambda n, _w=weights: _w.get(n, 0.0)
    for tgt in targets:
        r = _ref_exchange_path(gd, spec, tgt, max_hops=5, max_passives=len(n_nodes), value=worth)
        n = exchange_path(gd, spec, tgt, max_hops=5, max_passives=len(n_nodes), value=worth)
        assert (r is None) == (n is None)
        if r is not None and n is not None:
            assert len(n[1]) == len(r[1]) and n[1][-1] == tgt
            assert len(n[2]) == len(r[2])
            assert tree_issues(gd, n[0], max_passives=len(n_nodes)) == []
