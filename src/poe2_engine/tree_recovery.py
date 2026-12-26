"""Repair stranded passive components and equipped-weapon dependencies without a donor tree."""
from __future__ import annotations

from collections import deque
from copy import deepcopy
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import count
from math import ceil
import re
from typing import Any
import weakref

import networkx as nx
from networkx.classes.filters import no_filter as _NX_NO_FILTER, show_nodes as _NX_SHOW_NODES

from .tree_optimizer import ascendancy_point_bonuses


_ADJ_CACHE: dict[int, tuple[weakref.ref[Any], int, dict[Any, Any], dict[int, tuple[int, ...]]]] = {}
_ADJ_VER_KEY = "_poe2_recovery_adj_ver"
_ADJ_VER_COUNTER = count(1)


def _adj_map(graph: nx.Graph) -> dict[int, tuple[int, ...]]:
    """Return a cached `{node: (neighbor, ...)}` adjacency-tuple map for `graph`.

    Preserves exact NetworkX neighbor iteration order for 100% bit-exact parity.
    Uses `weakref` eviction + NetworkX's `__networkx_cache__` mutation-invalidation
    dict so lookups stay O(1), never leak memory or collide on reused `id()`, and
    automatically rebuild if the graph (or a SubGraph's base graph) is mutated.
    """
    base: Any = graph
    is_view = False
    while hasattr(base, "_graph"):
        is_view = True
        node_ok = getattr(base, "_NODE_OK", None)
        edge_ok = getattr(base, "_EDGE_OK", None)
        if not (
            (node_ok is None or node_ok is _NX_NO_FILTER or isinstance(node_ok, _NX_SHOW_NODES))
            and (edge_ok is None or edge_ok is _NX_NO_FILTER)
        ):
            return {u: tuple(nbrs) for u, nbrs in graph._adj.items()}
        base = base._graph

    nx_cache = getattr(base, "__networkx_cache__", None)
    if not isinstance(nx_cache, dict):
        return {u: tuple(graph.neighbors(u)) for u in graph}

    gid = id(graph)
    ver = nx_cache.get(_ADJ_VER_KEY)
    entry = _ADJ_CACHE.get(gid)
    if entry is not None and entry[0]() is graph and ver is not None and entry[1] == ver and entry[2] is nx_cache:
        return entry[3]

    if ver is None:
        ver = next(_ADJ_VER_COUNTER)
        nx_cache[_ADJ_VER_KEY] = ver

    if (
        is_view
        and getattr(graph, "_graph", None) is base
        and isinstance(getattr(graph, "_NODE_OK", None), _NX_SHOW_NODES)
        and getattr(graph, "_EDGE_OK", None) is _NX_NO_FILTER
    ):
        keep = graph._NODE_OK.nodes
        base_adj = _adj_map(base)
        adj: dict[int, tuple[int, ...]] = {
            u: tuple(v for v in nbrs if v in keep)
            for u, nbrs in base_adj.items()
            if u in keep
        }
    else:
        adj = {u: tuple(nbrs) for u, nbrs in graph._adj.items()}

    def _evict(_ref: Any, _gid: int = gid) -> None:
        cur = _ADJ_CACHE.get(_gid)
        if cur is not None and cur[0] is _ref:
            _ADJ_CACHE.pop(_gid, None)

    try:
        ref = weakref.ref(graph, _evict)
    except TypeError:
        return adj
    _ADJ_CACHE[gid] = (ref, ver, nx_cache, adj)
    return adj


def _is_connected_in(adj: dict[int, tuple[int, ...]], nodes: set[int]) -> bool:
    """Return True iff `nodes` (subset of `adj`) induces a connected subgraph."""
    if len(nodes) <= 1:
        return True
    start = next(iter(nodes))
    seen = {start}
    seen_add = seen.add
    stack = [start]
    stack_append = stack.append
    stack_pop = stack.pop
    while stack:
        u = stack_pop()
        for v in adj[u]:
            if v in nodes and v not in seen:
                seen_add(v)
                stack_append(v)
    return len(seen) == len(nodes)


def _connected_component_in(adj: dict[int, tuple[int, ...]], allowed: set[int], start: int) -> set[int]:
    """Return the connected component of `start` within `allowed` (subset of `adj`)."""
    seen = {start}
    seen_add = seen.add
    stack = [start]
    stack_append = stack.append
    stack_pop = stack.pop
    while stack:
        u = stack_pop()
        for v in adj[u]:
            if v in allowed and v not in seen:
                seen_add(v)
                stack_append(v)
    return seen


def _fast_copy(obj: Any) -> Any:
    """Fast deep copy for JSON-shaped build spec dicts/lists with deepcopy fallback."""
    t = type(obj)
    if t is dict:
        return {k: _fast_copy(v) for k, v in obj.items()}
    if t is list:
        return [_fast_copy(v) for v in obj]
    if t is str or t is int or t is float or t is bool or obj is None:
        return obj
    return deepcopy(obj)


def _copy_spec_without_nodes(spec: dict) -> dict:
    """Deep-copy `spec` while skipping `nodes` (which the caller immediately replaces)."""
    return {k: (_fast_copy(v) if k != "nodes" else None) for k, v in spec.items()}


def _bfs_distances(adj: dict[int, tuple[int, ...]], sources, cutoff: int | None) -> dict[int, int]:
    """Multi-source BFS shortest-path hop distances up to `cutoff` over `adj`."""
    dists: dict[int, int] = {}
    frontier: list[int] = []
    for s in sources:
        if s in adj and s not in dists:
            dists[s] = 0
            frontier.append(s)
    depth = 0
    while frontier and (cutoff is None or depth < cutoff):
        depth += 1
        next_frontier: list[int] = []
        next_append = next_frontier.append
        for u in frontier:
            for v in adj[u]:
                if v not in dists:
                    dists[v] = depth
                    next_append(v)
        frontier = next_frontier
    return dists


@dataclass
class TreeRepair:
    spec: dict | None
    changes: dict
    error: str = ""


SETS = {1: "", 2: " Swap", 3: " Set 3"}


def _requirements(gd, spec):
    items = {item["slot"]: item.get("raw", "") for item in spec.get("items", ()) if item.get("slot")}
    paired = [i for i, suffix in SETS.items() if items.get("Weapon 1" + suffix) and items.get("Weapon 2" + suffix)]
    if not paired:
        return
    for active in paired:
        kinds = set()
        for hand in (1, 2):
            lines = items[f"Weapon {hand}" + SETS[active]].splitlines()
            if any("can be wielded in one hand" in x.lower() for x in lines):
                continue
            for kind, bases in getattr(gd, "bases_by_type", {}).items():
                if kind.startswith("Two Hand ") and any(base["name"] in lines[1:3] for base in bases):
                    kinds.add(kind.removeprefix("Two Hand ").lower())
        if not kinds:
            continue
        providers = {n for n, node in gd.nodes.items() if node.get("isKeystone")
                     and any("wield two-handed" in line.lower() and "in one hand" in line.lower()
                             and all(kind in line.lower() for kind in kinds) for line in node.get("stats", ()))}
        if providers:
            yield active, providers


def weapon_requirement_issues(gd, spec):
    """PoB can silently omit an illegal offhand without reporting a disabled item."""
    used = set(map(int, spec.get("nodes", ())))
    bound = {int(n): i for n, i in spec.get("weaponSets", {}).items()}
    return [f"missing_weapon_permission:set{active}" for active, providers in _requirements(gd, spec)
            if not any(bound.get(n, active) == active for n in providers & used)]


def _graph(gd, spec):
    cls = gd.find_class(spec["classId"])
    asc = next((a.name for a in cls.ascendancies if a.id == spec.get("ascendancyId")), "")
    nodes = list(map(int, spec["nodes"]))
    return gd.main_graph_for(asc, nodes, nodes), cls.start_node_id


def _budget(gd, spec, max_passives):
    if max_passives is not None:
        return int(max_passives)
    extra, _ = ascendancy_point_bonuses(gd, spec["nodes"], spec.get("attributeChoices"))
    return int(spec["level"]) - 1 + gd.constants.get("campaignQuestPassives", 24) + extra


def tree_issues(gd, spec, *, max_passives=None):
    errors = weapon_requirement_issues(gd, spec)
    graph, root = _graph(gd, spec)
    adj = _adj_map(graph)
    raw_bindings = spec.get("weaponSets")
    bound = {int(n): i for n, i in raw_bindings.items()} if raw_bindings else {}
    used = {n for n in map(int, spec["nodes"]) if n in adj and n != root}
    core = used - bound.keys() if bound else used
    budget = _budget(gd, spec, max_passives)
    _, converted = ascendancy_point_bonuses(gd, spec["nodes"], spec.get("attributeChoices"))
    weapon_cap = gd.constants.get("maxWeaponSetPoints", 24) + converted
    root_set = {root} if root in adj else set()
    core_connected: bool | None = None
    for i in (0, *SETS):
        branch = {n for n in used if bound.get(n) == i} if (bound and i) else set()
        active = core | branch if branch else core
        if len(branch) > weapon_cap:
            errors.append(f"weapon_set_budget:set{i}")
        if len(active) > budget:
            errors.append(f"passive_budget:set{i}")
        if not branch:
            if core_connected is None:
                core_connected = _is_connected_in(adj, core | root_set)
            connected = core_connected
        else:
            connected = _is_connected_in(adj, active | root_set)
        if not connected:
            errors.append(f"stranded_passives:set{i}")
    return errors


def _connect(gd, spec, blocked):
    graph, root = _graph(gd, spec)
    adj = _adj_map(graph)
    nodes_meta = gd.nodes
    used = {n for n in map(int, spec["nodes"]) if n in adj}
    raw_bindings = spec.get("weaponSets")
    bound = {int(n): i for n, i in raw_bindings.items()} if raw_bindings else {}
    core = (used - bound.keys()) | {root}
    targets = set()
    for active, providers in _requirements(gd, spec):
        if any(bound.get(n, active) == active for n in providers & used):
            continue
        available = providers - blocked - bound.keys()
        if len(available) != 1:
            return "weapon_permission_unavailable"
        targets.update(available)
    core.update(targets)
    safe = {
        n for n in adj
        if n in core or not (
            nodes_meta[n].get("isClassStart")
            or nodes_meta[n].get("isKeystone")
            or nodes_meta[n].get("isMultipleChoiceOption")
        )
    }
    # Reconnect the core first. A shared passive must never depend on a set-specific bridge.
    base_allowed = safe - bound.keys() - blocked
    for active in (0, *SETS):
        branch = {n for n in used if bound.get(n) == active} if (bound and active) else set()
        if active and not branch:
            continue
        allowed = base_allowed | branch if branch else base_allowed
        while True:
            selected = core | branch
            sub_selected = selected & allowed
            if root not in sub_selected:
                return "unreachable_passives"
            reached = _connected_component_in(adj, sub_selected, root)
            loose = selected - reached
            if not loose:
                break
            # Missing vertices cost 10000. Prefer the cheapest reconnection to any
            # retained component, with a secondary preference for shorter routes.
            # Bit-exact equivalent to nx.multi_source_dijkstra(sub, sorted(reached), weight=...).
            dist: dict[int, int] = {}
            seen_d: dict[int, int] = {}
            pred: dict[int, int] = {}
            c = count()
            fringe: list[tuple[int, int, int]] = []
            for s in sorted(reached):
                seen_d[s] = 0
                heappush(fringe, (0, next(c), s))
            while fringe:
                dist_v, _, v = heappop(fringe)
                if v in dist:
                    continue
                dist[v] = dist_v
                for u in adj[v]:
                    if u not in allowed or u in dist:
                        continue
                    vu_dist = dist_v + (1 if u in selected else 10000)
                    prev_d = seen_d.get(u)
                    if prev_d is None or vu_dist < prev_d:
                        seen_d[u] = vu_dist
                        heappush(fringe, (vu_dist, next(c), u))
                        pred[u] = v
            options = loose & dist.keys()
            if not options:
                return "unreachable_passives"
            endpoint = min(options, key=lambda n: (dist[n], n))
            path_nodes = {endpoint}
            p = endpoint
            while (prev_p := pred.get(p)) is not None:
                path_nodes.add(prev_p)
                p = prev_p
            core.update(path_nodes - branch)
    added = sorted(core - used - {root})
    spec["nodes"].extend(added)
    for n in added:
        if nodes_meta[n].get("isAttribute"):
            spec.setdefault("attributeChoices", {})[str(n)] = 1
    return ""


def _margins(worker, spec):
    minimum = {a: float("inf") for a in (1, 2, 3)}
    for active, suffix in SETS.items():
        if active != 1 and not any(m["slot"] == "Weapon 1" + suffix for m in spec.get("items", [])):
            continue
        index = next((i for i, g in enumerate(spec["skills"], 1)
                      if g.get(f"set{active}", True) and g.get("enabled", True)
                      and g.get("gems") and g["gems"][0].get("enabled", True)), None)
        if index is None:
            return {}, f"no_usable_group:set{active}"
        trial = dict(spec, activeWeaponSet=active, mainSocketGroup=index,
                     includeExports=False, includeGroupWitness=False, config={"enemyIsBoss": "Pinnacle"})
        ev = worker.evaluate_spec(trial)
        if not ev.ok or ev.active_weapon_set != active:
            return {}, f"wrong_weapon_set:set{active}"
        for i, stat in enumerate(("str", "dex", "int"), 1):
            minimum[i] = min(minimum[i], getattr(ev.stats, stat + "_val") - getattr(ev.stats, "req_" + stat))
        if ev.stats.disabled_item_slots or ev.stats.spirit_unreserved < 0:
            return {}, f"invalid_equipment_or_spirit:set{active}"
    return minimum, ""


def repair_tree(worker, gd, spec, *, max_passives=None, blocked=()):
    """Return an independent candidate. The caller must verify its full rotation and XML."""
    trial = deepcopy(spec)
    blocked = set(map(int, blocked))
    changes = {}
    if blocked.intersection(map(int, spec["nodes"])):
        return TreeRepair(None, changes, "forbidden_allocation")
    error = _connect(gd, trial, blocked)
    changes["added"] = sorted(set(trial["nodes"]) - set(spec["nodes"]))
    issues = tree_issues(gd, trial, max_passives=max_passives)
    if error or issues:
        return TreeRepair(None, changes, error or issues[0])
    attrs = trial.setdefault("attributeChoices", {})
    original = spec.get("attributeChoices", {})
    bound = set(map(int, trial.get("weaponSets", {})))
    donors = sorted(str(n) for n in trial["nodes"] if n not in bound and gd.nodes[n].get("isAttribute"))
    for _ in range(5):
        margins, error = _margins(worker, trial)
        changes["margins"] = list(margins.values())
        if error:
            return TreeRepair(None, changes, error)
        if min(margins.values()) >= 0:
            changes["attributes"] = {k: v for k, v in attrs.items() if original.get(k) != v}
            return TreeRepair(trial, changes)
        for target in sorted(margins, key=margins.get):
            for _ in range(ceil(-margins[target] / 5)):
                options = [k for k in donors if attrs.get(k) != target and margins.get(attrs.get(k), 0) >= 5]
                if not options:
                    return TreeRepair(None, changes, "insufficient_shared_attributes")
                key = max(options, key=lambda k: margins[attrs[k]])
                margins[attrs[key]] -= 5
                attrs[key] = target
                margins[target] += 5
    return TreeRepair(None, changes, "attribute_recheck_failed")


def _get_csr(gd, graph):
    try:
        from . import native_accel

        if not native_accel.is_available():
            return None
        # Small graphs (e.g. unit-test fixtures) may be mutated in place without changing
        # node/edge counts; build fresh CSR to avoid stale flag caches.
        if graph.number_of_nodes() < 64:
            return native_accel.RustCsrGraph.from_nx_graph(gd, graph)
        return native_accel.get_csr_graph(gd, graph)
    except Exception:
        return None


def exchange_path(gd, spec, target, *, locked=(), max_passives=None, max_hops=None, value=None):
    """Exchange shared leaves for a connected path. Never sacrifice a socket, set branch or anchor."""
    graph, root = _graph(gd, spec)
    adj = _adj_map(graph)
    nodes_meta = gd.nodes
    raw_bindings = spec.get("weaponSets")
    bindings = {int(k): int(v) for k, v in raw_bindings.items()} if raw_bindings else {}
    used = {n for n in map(int, spec["nodes"]) if n in adj}
    if target in used or target not in adj:
        return None
    bound = used.intersection(bindings) if bindings else set()
    core = (used - bound) | {root}
    if root in bound or root not in adj:
        return None
    largest = max((sum(bindings[n] == i for n in bound) for i in SETS), default=0) if bound else 0
    budget = _budget(gd, spec, max_passives)
    csr = _get_csr(gd, graph)
    if csr is not None and budget >= 0 and int(root) >= 0 and int(target) >= 0:
        try:
            locked_ids = [int(n) for n in locked if int(n) in adj and int(n) >= 0]
            node_values = None
            if value is not None:
                locked_set = set(locked_ids)
                node_values = {
                    n: float(value(n))
                    for n in core
                    if n != root and n not in locked_set
                    and not (
                        nodes_meta[n].get("isKeystone")
                        or nodes_meta[n].get("isJewelSocket")
                        or nodes_meta[n].get("isAttribute")
                        or nodes_meta[n].get("containJewelSocket")
                    )
                }
            ans = csr.exchange_path(
                sorted(used), sorted(bound), int(root), int(target),
                locked_ids, int(budget), int(largest), max_hops, node_values,
            )
            if ans is None:
                return None
            add, removed_sorted = ans
            remove = set(removed_sorted)
            result = _copy_spec_without_nodes(spec)
            result["nodes"] = [n for n in spec["nodes"] if int(n) not in remove] + add
            attrs = result.setdefault("attributeChoices", {})
            for n in remove:
                attrs.pop(str(n), None)
                attrs.pop(n, None)
            for n in add:
                if nodes_meta[n].get("isAttribute"):
                    attrs[str(n)] = 1
            return result, add, removed_sorted
        except Exception:
            pass

    # Pure-Python Wave-2 fallback (Pyodide / WASM or when Rust accelerator is disabled):
    # Bit-exact equivalent of nx.multi_source_dijkstra(safe, sorted(core), target=target, cutoff=max_hops):
    # Reverse BFS from single `target` stops at the minimum hop distance `d` to `core`,
    # then forward DAG tie-breaking from `sorted(core_hits)` preserves the exact NetworkX path.
    if target in core:
        path = [target]
    else:
        if max_hops is not None and max_hops <= 0:
            return None
        rdist: dict[int, int] = {target: 0}
        frontier = [target]
        core_hits: list[int] = []
        step = 0
        while frontier and (max_hops is None or step < max_hops):
            step += 1
            last_step = max_hops is not None and step == max_hops
            next_frontier: list[int] = []
            next_append = next_frontier.append
            for v in frontier:
                for u in adj[v]:
                    if u in rdist or u in bound:
                        continue
                    if u in core:
                        rdist[u] = step
                        core_hits.append(u)
                        continue
                    if core_hits or last_step:
                        continue
                    meta = nodes_meta[u]
                    if (
                        meta.get("isClassStart")
                        or meta.get("isKeystone")
                        or meta.get("isMultipleChoiceOption")
                        or meta.get("isJewelSocket")
                    ):
                        rdist[u] = -1
                        continue
                    rdist[u] = step
                    next_append(u)
            if core_hits:
                break
            frontier = next_frontier
        if not core_hits:
            return None
        if step == 1:
            path = [min(core_hits), target]
        else:
            f_level = sorted(core_hits)
            pred: dict[int, int] = {}
            rdist_get = rdist.get
            for rem_d in range(step - 1, -1, -1):
                next_f: list[int] = []
                next_f_append = next_f.append
                for v in f_level:
                    for u in adj[v]:
                        if rdist_get(u) == rem_d and u not in pred:
                            pred[u] = v
                            if u == target:
                                break
                            next_f_append(u)
                    if target in pred:
                        break
                if target in pred:
                    break
                f_level = next_f
            path = [target]
            p = target
            while (prev := pred.get(p)) is not None:
                path.append(prev)
                p = prev
            path.reverse()

    add = path[1:]
    trim = len(add) + len(core) - 1 + largest - budget
    remove: set[int] = set()
    if trim > 0:
        keep = set(path) | {root} | set(map(int, locked))
        for n in used:
            constraint = nodes_meta[n].get("unlockConstraint")
            if isinstance(constraint, dict):
                keep.update(map(int, constraint.get("nodes", ())))
        for n in add:
            constraint = nodes_meta[n].get("unlockConstraint")
            if isinstance(constraint, dict):
                keep.update(map(int, constraint.get("nodes", ())))

        active = used | {root}
        deg: dict[int, int] = {}
        leaves: set[int] = set()
        for n in core:
            if n in keep:
                continue
            meta = nodes_meta[n]
            if (
                meta.get("isKeystone")
                or meta.get("isJewelSocket")
                or meta.get("isAttribute")
                or meta.get("containJewelSocket")
            ):
                continue
            d = 0
            for nb in adj[n]:
                if nb in active:
                    d += 1
            deg[n] = d
            if d == 1:
                leaves.add(n)

        leaf_keys: dict[int, tuple] = {}
        for _ in range(trim):
            if not leaves:
                return None
            best_n: int | None = None
            best_key: tuple | None = None
            for n in leaves:
                k = leaf_keys.get(n)
                if k is None:
                    meta = nodes_meta[n]
                    k = (
                        value(n) if value else 0,
                        bool(meta.get("isNotable")),
                        len(meta.get("stats", ())),
                        n,
                    )
                    leaf_keys[n] = k
                if best_key is None or k < best_key:
                    best_key = k
                    best_n = n
            assert best_n is not None
            remove.add(best_n)
            leaves.remove(best_n)
            active.remove(best_n)
            del deg[best_n]
            for nb in adj[best_n]:
                if nb in deg:
                    nd = deg[nb] - 1
                    deg[nb] = nd
                    if nd == 1:
                        leaves.add(nb)
                    elif nd == 0:
                        leaves.discard(nb)

    result = _copy_spec_without_nodes(spec)
    result["nodes"] = [n for n in spec["nodes"] if int(n) not in remove] + add
    attrs = result.setdefault("attributeChoices", {})
    for n in remove:
        attrs.pop(str(n), None)
        attrs.pop(n, None)
    for n in add:
        if nodes_meta[n].get("isAttribute"):
            attrs[str(n)] = 1
    return result, add, sorted(remove)


def try_capacity_path(worker, gd, spec, gem, tier, baseline, log, *, locked=(), max_trials=2):
    """Challenge the finished rotation with nearby capacity passives and reprice all actions.

    Static tree probes hold configured stacks constant and miss the effect of a
    higher ceiling. Only a priced, net-generating rotation can trigger the probe.
    """
    from .verifier import verify_build_spec
    trace = baseline.rage_price or {}
    if (not baseline.valid or not baseline.charge_payment or not trace.get("mean")
            or trace.get("gain", 0) <= trace.get("spent", 0) or baseline.witnessed_effective_dps <= 0):
        return None
    graph, root = _graph(gd, spec)
    adj = _adj_map(graph)
    used = set(map(int, spec["nodes"]))
    core = ({n for n in used if n in adj} - set(map(int, spec.get("weaponSets", {})))) | {root}
    distances = _bfs_distances(adj, sorted(core), cutoff=5)
    candidates = []
    for node, distance in distances.items():
        meta = gd.nodes[node]
        if node not in used and meta.get("isNotable") and not meta.get("isKeystone"):
            for line in meta.get("stats", ()):
                if match := re.fullmatch(r"\+(\d+) to Maximum Rage", line, re.I):
                    candidates.append((int(match[1]) / distance, node))
                    break
    winner = None
    for _, target in sorted(candidates, reverse=True)[:max_trials]:
        row = dict(target=target, status="no_legal_path")
        log.append(row)
        proposal = exchange_path(gd, spec, target, locked=locked, max_hops=5)
        if not proposal:
            continue
        trial, add, remove = proposal
        row.update(added=add, removed=remove)
        repair = repair_tree(worker, gd, trial)
        if not repair.spec:
            row["status"] = repair.error
            continue
        trial = repair.spec
        report = verify_build_spec(worker, gd, trial, gem, tier=tier, inspect_roundtrip_xml=True)
        row.update(issues=report.hard_violations, dps=report.witnessed_effective_dps, ehp=report.total_ehp,
                   baseline=baseline.witnessed_effective_dps, baseline_ehp=baseline.total_ehp)
        if (not report.valid or not report.xml_roundtrip_checked or not report.xml_roundtrip_ok
                or report.dropped_slots or report.dropped_nodes or not report.charge_payment
                or not report.rage_price or report.rage_price.get("mean", 0) <= trace["mean"]
                or any(w.startswith("xml_roundtrip_dps_drift") for w in report.warnings)):
            row["status"] = "unverified"
        elif report.total_ehp < baseline.total_ehp * .995:
            row["status"] = "lower_ehp"
        elif (report.witnessed_effective_dps <= baseline.witnessed_effective_dps * 1.02
              or (winner and report.witnessed_effective_dps <= winner[1].witnessed_effective_dps)):
            row["status"] = "outscored"
        else:
            if winner:
                winner[2]["status"] = "outscored"
            trial["config"] = report.witnessed_config
            row["status"] = "selected"
            winner = trial, report, row
    return winner[:2] if winner else None


def exchange_main_set_path(gd, spec, target, *, locked=(), max_passives=None, max_hops=3):
    """Reach a notable from a primary branch while leaving the shared tree and other sets intact.

    Attributes inherent to new offensive notables are allowed. Existing attribute
    leaves and shared travel remain protected, so other sets cannot lose their
    ability to equip gear during a swap.
    """
    from .tree_optimizer import is_trunk_protected_node

    if spec.get("activeWeaponSet", 1) != 1 or spec.get("one_button"):
        return None
    raw_bindings = spec.get("weaponSets")
    if not raw_bindings:
        return None
    graph, root = _graph(gd, spec)
    adj = _adj_map(graph)
    bindings = {int(k): int(v) for k, v in raw_bindings.items()}
    allocated = set(map(int, spec["nodes"]))
    nodes_meta = gd.nodes
    if target in allocated or target not in adj or not nodes_meta[target].get("isNotable"):
        return None
    used = {n for n in allocated if n in adj and n != root}
    branch = {n for n in used if bindings.get(n) == 1}
    if not branch:
        return None
    core = (used - bindings.keys()) | {root}

    def available(n):
        if n in branch:
            return True
        meta = nodes_meta[n]
        if n in core or n in bindings or meta.get("isAttribute") or meta.get("isMultipleChoiceOption"):
            return False
        return not is_trunk_protected_node(meta, allow_attribute_bridge=n == target)

    if not available(target):
        return None
    if max_hops is not None and max_hops <= 0:
        return None
    csr = _get_csr(gd, graph)
    if csr is not None and int(root) >= 0 and int(target) >= 0:
        try:
            _, converted = ascendancy_point_bonuses(gd, allocated, spec.get("attributeChoices"))
            budget = _budget(gd, spec, max_passives)
            ws_cap = gd.constants.get("maxWeaponSetPoints", 24) + converted
            if budget >= 0 and ws_cap >= 0:
                locked_set = {int(n) for n in locked if int(n) in adj and int(n) >= 0}
                for n in allocated - adj.keys():
                    constraint = nodes_meta.get(n, {}).get("unlockConstraint")
                    if isinstance(constraint, dict):
                        locked_set.update(int(d) for d in constraint.get("nodes", ()) if int(d) in adj and int(d) >= 0)
                ans = csr.exchange_main_set_path(
                    sorted(allocated & adj.keys()),
                    {k: v for k, v in bindings.items() if k in adj and k >= 0},
                    int(root), int(target),
                    sorted(locked_set),
                    int(budget), int(ws_cap), max_hops,
                )
                if ans is None:
                    return None
                add, removed_sorted = ans
                remove = set(removed_sorted)
                result = _copy_spec_without_nodes(spec)
                result["nodes"] = [n for n in spec["nodes"] if int(n) not in remove] + add
                attrs = result.get("attributeChoices", {})
                for n in remove:
                    for table in (result["weaponSets"], attrs):
                        table.pop(str(n), None)
                        table.pop(n, None)
                result["weaponSets"].update({str(n): 1 for n in add})
                if tree_issues(gd, result, max_passives=max_passives):
                    return None
                return result, add, removed_sorted
        except Exception:
            pass
    rdist: dict[int, int] = {target: 0}
    frontier = [target]
    branch_hits: list[int] = []
    step = 0
    while frontier and (max_hops is None or step < max_hops):
        step += 1
        last_step = max_hops is not None and step == max_hops
        next_frontier: list[int] = []
        next_append = next_frontier.append
        for v in frontier:
            for u in adj[v]:
                if u in rdist:
                    continue
                if u in branch:
                    rdist[u] = step
                    branch_hits.append(u)
                    continue
                if branch_hits or last_step:
                    continue
                if not available(u):
                    rdist[u] = -1
                    continue
                rdist[u] = step
                next_append(u)
        if branch_hits:
            break
        frontier = next_frontier
    if not branch_hits:
        return None
    if step == 1:
        path = [min(branch_hits), target]
    else:
        f_level = sorted(branch_hits)
        pred: dict[int, int] = {}
        rdist_get = rdist.get
        for rem_d in range(step - 1, -1, -1):
            next_f: list[int] = []
            next_f_append = next_f.append
            for v in f_level:
                for u in adj[v]:
                    if rdist_get(u) == rem_d and u not in pred:
                        pred[u] = v
                        if u == target:
                            break
                        next_f_append(u)
                if target in pred:
                    break
            if target in pred:
                break
            f_level = next_f
        path = [target]
        p = target
        while (prev := pred.get(p)) is not None:
            path.append(prev)
            p = prev
        path.reverse()

    add = path[1:]
    _, converted = ascendancy_point_bonuses(gd, allocated, spec.get("attributeChoices"))
    cap = min(gd.constants.get("maxWeaponSetPoints", 24) + converted,
              _budget(gd, spec, max_passives) - len(core) + 1)
    trim = max(0, len(branch) + len(add) - cap)
    remove: set[int] = set()
    if trim > 0:
        keep = set(path) | set(map(int, locked))
        for n in allocated:
            constraint = nodes_meta.get(n, {}).get("unlockConstraint")
            if isinstance(constraint, dict):
                keep.update(map(int, constraint.get("nodes", ())))
        for n in add:
            constraint = nodes_meta.get(n, {}).get("unlockConstraint")
            if isinstance(constraint, dict):
                keep.update(map(int, constraint.get("nodes", ())))
        active = (core | branch) if root in adj else ((core | branch) & adj.keys())
        deg: dict[int, int] = {}
        leaves: set[int] = set()
        for n in branch:
            if n in keep:
                continue
            meta = nodes_meta[n]
            if is_trunk_protected_node(meta) or meta.get("isMultipleChoiceOption"):
                continue
            d = 0
            for nb in adj[n]:
                if nb in active:
                    d += 1
            deg[n] = d
            if d == 1:
                leaves.add(n)
        for _ in range(trim):
            if not leaves:
                return None
            chosen = min(
                leaves,
                key=lambda n: (
                    bool(nodes_meta[n].get("isNotable")),
                    len(nodes_meta[n].get("stats", ())),
                    n,
                ),
            )
            remove.add(chosen)
            leaves.remove(chosen)
            active.remove(chosen)
            del deg[chosen]
            for nb in adj[chosen]:
                if nb in deg:
                    nd = deg[nb] - 1
                    deg[nb] = nd
                    if nd == 1:
                        leaves.add(nb)
                    elif nd == 0:
                        leaves.discard(nb)
    result = _copy_spec_without_nodes(spec)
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


def challenge_nearby_notables(worker, gd, spec, gem, tier, baseline, log, *, limit=8, radius=3,
                              layout=None, extra_routes=12):
    """Screen short shared routes, then primary-only alternatives behind bound anchors."""
    from .verifier import verify_build_spec
    if not baseline.valid or not baseline.xml_roundtrip_ok:
        return None
    needs_payment = bool(spec.get("requireIndependentCharges") or baseline.charge_payment)
    if needs_payment and not baseline.charge_payment:
        return None
    graph, root = _graph(gd, spec)
    adj = _adj_map(graph)
    used = set(map(int, spec["nodes"]))
    core = ({n for n in used if n in adj} - set(map(int, spec.get("weaponSets", {})))) | {root}
    reach = radius+4 if layout else radius
    paths = _bfs_distances(adj, sorted(core), cutoff=reach)
    branch = {int(n) for n, mode in spec.get("weaponSets", {}).items()
              if int(mode) == 1 and int(n) in adj and int(n) in used}
    alternate = _bfs_distances(adj, sorted(branch), cutoff=reach) if branch else {}
    value = None
    if layout:
        from .tree_optimizer import _keywords_for_skill, score_node_relevance, _excluded_node_phrases
        terms = _keywords_for_skill(gem, layout.weapon_type, layout.defense_profile,
                                    offense_profile=layout.offense_profile, dual_wield=layout.dual_wield,
                                    giants_blood_shield=layout.giants_blood_shield, stat_axis=layout.stat_axis)
        exclusions = _excluded_node_phrases(gem,layout.weapon_type,offense_profile=layout.offense_profile,
                                            defense_profile=layout.defense_profile,dual_wield=layout.dual_wield)
        value = lambda n: score_node_relevance(gd.nodes[n], terms, exclusions)
    candidates = []
    proposals = []
    for node in sorted(graph if layout else paths.keys() | alternate.keys()):
        meta = gd.nodes[node]
        if node in used:
            continue
        if meta.get("isKeystone") and layout:
            log.append(dict(target=node, name=meta["name"], status="keystone_outside_notable_search"))
            continue
        if not meta.get("isNotable") or meta.get("isKeystone"):
            continue
        row = dict(target=node, name=meta["name"], status="no_shared_path", reach=reach,
                   shared_hops=paths.get(node), primary_hops=alternate.get(node))
        log.append(row)
        if node not in paths and node not in alternate:
            row["status"]="outside_local_radius"
            continue
        proposal = exchange_path(gd, spec, node, max_hops=reach) if node in paths else None
        row["weapon_set"] = 0
        if node in alternate and (layout or not proposal or alternate[node] < len(proposal[1])):
            individual = exchange_main_set_path(gd, spec, node, max_hops=reach)
            if layout and individual and proposal:
                second = dict(row,weapon_set=1)
                log.append(second)
                proposals.append((second,individual))
                individual = None
            if individual and (not proposal or len(individual[1]) < len(proposal[1])):
                proposal = individual
                row["weapon_set"] = 1
            elif not proposal:
                row["status"] = "no_primary_path"
        if not proposal:
            continue
        proposals.append((row,proposal))
        if value and not row["weapon_set"] and proposal[2]:
            other = exchange_path(gd,spec,node,max_hops=reach,value=value)
            if other and other[2] != proposal[2]:
                alternative = dict(row,refund_policy="least_relevant")
                log.append(alternative)
                proposals.append((alternative,other))
    optional=[]
    screens=[]
    seen=set()
    for row,(trial,add,remove) in proposals:
        row.update(added=add, removed=remove)
        if value:
            row["net_per_point"]=(sum(map(value,add))-sum(map(value,remove)))/max(1,len(add))
        if len(add)>radius or row["target"] in seen:
            optional.append((row,trial))
        else:
            screens.append((row,trial))
        seen.add(row["target"])
    optional.sort(key=lambda pair:-pair[0].get("net_per_point",0))
    if layout:
        # Keep the existing short-route budget. Reserve a small separate
        # shortlist for deeper branches, avoiding a distance-only veto.
        deeper = [pair for pair in optional if len(pair[0]["added"]) > radius + 2]
        optional = [pair for pair in optional if len(pair[0]["added"]) <= radius + 2]
        for rank, (row, trial) in enumerate(deeper, 1):
            row.update(route_rank=rank, route_limit=4, search="extended")
            if rank <= 4:
                screens.append((row, trial))
            else:
                row.update(status="route_limit")
    for rank,(row,trial) in enumerate(optional,1):
        row.update(route_rank=rank, route_limit=extra_routes)
        if rank<=extra_routes:
            screens.append((row,trial))
        else:
            row.update(status="route_limit")
    # Stable ties should favour fewer point changes, including when a
    # longer proposal came from the separate extended shortlist.
    screens.sort(key=lambda pair: len(pair[0]["added"]) + len(pair[0]["removed"]))
    for row,trial in screens:
        ev = worker.evaluate_spec(dict(trial, includeExports=False, config=baseline.witnessed_config))
        if not ev.ok:
            row.update(status="screen_failed")
            continue
        row.update(screen_dps=ev.stats.combined_dps, screen_ehp=ev.stats.total_ehp, status="screened")
        # Spend bounded paid evaluations on paths likely to clear the same
        # defence gate as the final comparator. Do not prune on static damage.
        if ev.stats.total_ehp < baseline.total_ehp:
            row.update(status="screen_lower_ehp")
            continue
        candidates.append((row, trial))
    # Reserve half the paid tests for defensive paths. Static DPS alone can
    # miss the effect of swapping an offensive leaf on setup time or payment.
    by_damage = sorted(candidates, key=lambda t: (-t[0]["screen_dps"], -t[0]["screen_ehp"]))
    by_defence = sorted(candidates, key=lambda t: (-t[0]["screen_ehp"], -t[0]["screen_dps"]))
    shortlist = []
    for pair in zip(by_damage, by_defence):
        for entry in pair:
            if entry not in shortlist:
                shortlist.append(entry)
    winner = None
    best = baseline.witnessed_effective_dps, baseline.total_ehp
    for rank,(row,_) in enumerate(shortlist,1):
        row.update(paid_rank=rank,paid_limit=limit,minimum_ehp=baseline.total_ehp)
        if rank>limit:
            row.update(status="outside_paid_shortlist")
    for row, trial in shortlist[:limit]:
        repair = repair_tree(worker, gd, trial)
        if not repair.spec:
            row.update(status=repair.error)
            continue
        report = verify_build_spec(worker, gd, repair.spec, gem, tier=tier, inspect_roundtrip_xml=True)
        key = report.witnessed_effective_dps, report.total_ehp
        row.update(dps=key[0], ehp=key[1], issues=report.hard_violations,incumbent=best,
                   repair=repair.changes)
        if (not report.valid or not report.xml_roundtrip_checked or not report.xml_roundtrip_ok
                or report.dropped_slots or report.dropped_nodes or (needs_payment and not report.charge_payment)
                or any(w.startswith("xml_roundtrip_dps_drift") for w in report.warnings)):
            row.update(status="unverified")
        elif key[1] < baseline.total_ehp:
            row.update(status="lower_ehp")
        elif key <= best:
            row.update(status="outscored")
        else:
            if winner:
                winner[2].update(status="outscored")
            row.update(status="selected")
            repair.spec["config"] = report.witnessed_config
            winner, best = (repair.spec, report, row), key
    return winner[:2] if winner else None
