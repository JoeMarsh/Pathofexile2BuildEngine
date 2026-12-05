"""Connected passive skill tree & ascendancy graph optimizer backed by Headless PoB2."""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Any

import networkx as nx

from poe2_engine.config import BudgetTier
from poe2_engine.data_extractor import AscendancyInfo, ClassInfo, GameData, GemInfo
from poe2_engine.pob_runtime import EvaluationResult, PoBWorker
from poe2_engine.scoring import BuildScore, score_evaluation
from poe2_engine.synergy import required_ascendancy_node_for_skill


@dataclass
class TreeSolution:
    main_nodes: list[int]
    ascendancy_nodes: list[int]
    attribute_choices: dict[str, int]
    evaluation: EvaluationResult
    score: BuildScore
    weapon_set1_nodes: list[int] = field(default_factory=list)
    weapon_set2_nodes: list[int] = field(default_factory=list)
    ws2_evaluation: EvaluationResult | None = None

    @property
    def all_nodes(self) -> list[int]:
        seen: set[int] = set()
        out: list[int] = []
        for nid in (*self.main_nodes, *self.weapon_set2_nodes, *self.ascendancy_nodes):
            if nid not in seen:
                seen.add(nid)
                out.append(nid)
        return out

    @property
    def weapon_sets_map(self) -> dict[str, int]:
        ws: dict[str, int] = {}
        for nid in self.weapon_set1_nodes:
            ws[str(nid)] = 1
        for nid in self.weapon_set2_nodes:
            ws[str(nid)] = 2
        return ws


def _keywords_for_skill(
    gem: GemInfo,
    weapon_type: str,
    defense_profile: str,
    offense_profile: str = "hit_crit",
) -> list[tuple[str, float]]:
    """Build weighted stat keywords matching a skill's damage & defense scaling."""
    tags = set(gem.tags)
    kws: list[tuple[str, float]] = [
        ("maximum life", 3.5),
        ("all elemental resistances", 2.8),
        ("chaos resistance", 1.8),
        ("movement speed", 2.0),
        ("critical hit chance", 2.4),
        ("critical damage bonus", 2.4),
    ]

    if defense_profile == "es_hybrid":
        kws.extend([
            ("maximum energy shield", 4.2),
            ("energy shield", 2.8),
            ("energy shield recharge", 3.0),
            ("faster start of energy shield", 3.2),
            ("mana regeneration", 2.8),
            ("life regeneration", 1.8),
        ])
    elif defense_profile == "life_armour":
        kws.extend([
            ("armour", 2.8),
            ("block chance", 2.5),
            ("life regeneration", 2.8),
            ("life leech", 2.6),
            ("mana leech", 2.2),
        ])
    else:
        kws.extend([
            ("evasion", 3.2),
            ("deflection", 3.5),
            ("life leech", 2.6),
            ("mana leech", 2.2),
            ("life regeneration", 1.8),
        ])

    if "spell" in tags and "attack" not in tags:
        kws.extend([("spell damage", 5.0), ("cast speed", 4.2), ("elemental damage", 3.5), ("maximum mana", 2.2)])
    if "attack" in tags:
        kws.extend([("attack damage", 4.8), ("attack speed", 4.5), ("accuracy", 2.0), ("physical damage", 3.2)])
    if "projectile" in tags:
        kws.extend([("projectile damage", 4.8), ("projectile speed", 1.8), ("additional projectile", 5.5)])
    if "melee" in tags:
        kws.extend([("melee damage", 4.8), ("area of effect", 2.2)])
    if "slam" in tags:
        kws.extend([("slam", 4.5), ("aftershock", 4.0), ("area damage", 3.8)])
    if "minion" in tags:
        kws.extend([("minions deal", 6.0), ("minion", 4.5), ("allies in your presence", 4.0)])
        g_low = gem.name.lower()
        if "kelari" in g_low:
            kws.extend([("kelari", 18.0), ("deception", 14.0), ("judgment", 14.0), ("command", 8.0)])
        elif "navira" in g_low:
            kws.extend([("navira", 18.0), ("fracturing", 16.0), ("command", 8.0)])
        elif "ruzhan" in g_low:
            kws.extend([("ruzhan", 18.0), ("reckoning", 14.0), ("fury", 14.0), ("command", 8.0)])
    if "lightning" in tags:
        kws.extend([("lightning damage", 5.2), ("shock", 2.8), ("elemental damage", 3.6)])
    if "cold" in tags:
        kws.extend([("cold damage", 5.2), ("freeze", 2.5), ("elemental damage", 3.6)])
    if "fire" in tags:
        kws.extend([("fire damage", 5.2), ("ignite", 2.8), ("elemental damage", 3.6)])
    if "chaos" in tags:
        kws.extend([("chaos damage", 5.2), ("wither", 3.0), ("damage over time", 3.8)])
    if "duration" in tags and "chaos" in tags:
        kws.append(("chaos damage over time", 5.5))
    if "totem" in tags:
        kws.extend([("totem", 6.5), ("maximum number of summoned totems", 11.0), ("placement speed", 3.5)])
        if gem.name.lower() == "spell totem":
            kws.extend([
                ("spell damage", 5.5), ("cold damage", 5.0), ("elemental damage", 4.2),
                ("cast speed", 4.5), ("critical hit chance", 4.8), ("critical damage bonus", 4.8),
            ])
    if "shapeshift" in tags or "bear" in tags or "wolf" in tags or "wyvern" in tags:
        kws.extend([("shapeshift", 5.5), ("attack damage", 4.5), ("melee damage", 4.5)])
    if "trap" in tags:
        kws.extend([("trap", 6.0), ("trigger", 3.5)])
    if "mine" in tags:
        kws.extend([("mine", 6.0), ("detonation", 3.5)])
    if "bleed" in tags or "bleeding" in tags or offense_profile == "bleed":
        kws.extend([("bleeding", 7.2 if offense_profile == "bleed" else 5.2), ("aggravated", 6.5), ("blood barbs", 9.0), ("magnitude of bleeding", 7.5), ("ailment", 3.8)])
    if "poison" in tags or offense_profile == "poison":
        kws.extend([("poison", 7.2 if offense_profile == "poison" else 5.2), ("poisons", 8.5), ("magnitude of poison", 7.5), ("chaos damage", 4.5), ("wither", 3.8)])
    if offense_profile == "chaos_dot":
        kws.extend([("chaos damage over time", 8.0), ("damage over time", 7.0), ("chaos damage", 6.0), ("spell damage", 4.8), ("wither", 4.5), ("skill effect duration", 3.5)])
    if offense_profile == "ignite":
        kws.extend([("ignite", 7.2), ("burning", 5.8), ("magnitude of ignite", 7.5), ("fire damage", 4.8), ("ailment", 3.8)])
    if offense_profile == "minion_spirit":
        kws.extend([("minions deal", 7.5), ("minion", 5.5), ("allies in your presence", 5.2), ("spirit", 4.5)])

    if gem.name.lower() in ("cast on critical", "cast on elemental ailment") or (
        "meta" in tags and "trigger" in tags
    ):
        kws.extend([
            ("spell damage", 5.5),
            ("cold damage", 5.5),
            ("elemental damage", 4.5),
            ("critical hit chance", 6.0),
            ("critical damage bonus", 5.5),
            ("cast speed", 4.5),
            ("energy", 4.5),
            ("trigger", 4.0),
            ("mana regeneration", 3.5),
        ])
    elif weapon_type.lower() == "unarmed":
        kws.extend([
            ("unarmed", 6.5),
            ("quarterstaff", 5.0),
            ("evasion", 5.0),
            ("maximum energy shield", 5.0),
            ("attack speed", 5.0),
            ("critical hit chance", 5.0),
            ("critical damage bonus", 5.0),
            ("power charge", 4.0),
            ("combo", 4.0),
            ("hollow form", 8.0),
            ("runic meridians", 7.0),
            ("stonefist", 6.5),
        ])

    wt = weapon_type.lower()
    if "bow" in wt:
        kws.extend([("bow", 5.0), ("quiver", 4.5)])
    elif "crossbow" in wt:
        kws.extend([("crossbow", 5.2), ("reload speed", 3.2), ("grenade", 4.0 if "grenade" in tags else 0.5)])
    elif "quarterstaff" in wt:
        kws.extend([
            ("quarterstaff", 5.2), ("hollow form", 9.0), ("runic meridians", 8.0),
            ("combo", 5.0), ("martial", 5.5),
        ])
    elif "mace" in wt:
        kws.extend([("mace", 5.0), ("two handed", 3.8)])
    elif "spear" in wt:
        kws.extend([("spear", 5.0)])
    elif "sword" in wt:
        kws.extend([("sword", 5.2), ("two handed" if "two" in wt else "one handed", 3.5)])
    elif "axe" in wt:
        kws.extend([("axe", 5.2), ("two handed" if "two" in wt else "one handed", 3.5)])
    elif "dagger" in wt:
        kws.extend([("dagger", 5.2), ("critical hit chance", 4.0)])
    elif "claw" in wt:
        kws.extend([("claw", 5.2), ("life leech", 3.5)])
    elif "flail" in wt:
        kws.extend([("flail", 5.2)])
    elif "talisman" in wt:
        kws.extend([("shapeshift", 5.5), ("attack damage", 4.0)])
    return kws


def score_node_relevance(node: dict[str, Any], keywords: list[tuple[str, float]]) -> float:
    """Fast heuristic score for a passive tree node based on its stat lines."""
    if node.get("isClassStart") or node.get("isAscendancyStart"):
        return 0.0
    if node.get("isKeystone"):
        # Keystones have major downsides; let PoB2 evaluate them selectively rather than blindly grabbing
        return 0.5
    text = " ".join(node.get("stats", [])).lower()
    if not text:
        return 0.0
    val = 0.0
    for kw, weight in keywords:
        if kw in text:
            val += weight
    if node.get("isNotable"):
        val *= 2.2
    elif node.get("isJewelSocket"):
        # Jewel sockets auto-slot realistic 4-mod PoE2 Rare Jewels inside Headless PoB2!
        val += 11.5
    return val


def _asc_node_meta_for(game_data: GameData, nid: int, asc_name: str) -> dict[str, Any]:
    """Return node metadata with switchOptions overlaid for replacement ascendancies (e.g. Abyssal Lich)."""
    node = game_data.nodes.get(nid, {})
    sw = node.get("switchOptions")
    if isinstance(sw, dict) and asc_name in sw:
        opt = sw[asc_name]
        merged = dict(node)
        if opt.get("name"):
            merged["name"] = opt["name"]
        if opt.get("stats"):
            merged["stats"] = opt["stats"]
        if opt.get("isNotable") is not None:
            merged["isNotable"] = bool(opt["isNotable"])
        return merged
    return node


def _asc_point_cost(game_data: GameData, nids: list[int] | set[int]) -> int:
    """PoE2 isMultipleChoiceOption nodes cost 0 ascendancy points (their parent choice node costs 1)."""
    return sum(0 if game_data.nodes.get(x, {}).get("isMultipleChoiceOption") else 1 for x in nids)


def _asc_candidate_targets(game_data: GameData, asc: AscendancyInfo) -> list[int]:
    """Return all notable & multiple-choice option target node IDs in this ascendancy graph."""
    g = game_data.ascendancy_graphs.get(asc.name)
    if g is None:
        return []
    targets: list[int] = []
    for nid in g.nodes:
        if nid == asc.start_node_id:
            continue
        meta = _asc_node_meta_for(game_data, nid, asc.name)
        if meta.get("isMultipleChoice"):
            continue
        if meta.get("isNotable") or meta.get("isMultipleChoiceOption"):
            targets.append(nid)
    return targets


def choose_ascendancy_nodes(
    game_data: GameData,
    asc: AscendancyInfo,
    max_points: int,
    keywords: list[tuple[str, float]],
    required_node_id: int | None = None,
) -> list[int]:
    """Pick a valid connected subgraph of up to `max_points` inside the ascendancy tree.

    Properly treats PoE2 `isMultipleChoice` + `isMultipleChoiceOption` as an atomic 1-point pair
    (option child costs 0 ascendancy points) and overlays `switchOptions` for replacement ascendancies.
    """
    if max_points <= 0 or not asc.start_node_id or asc.name not in game_data.ascendancy_graphs:
        return []
    g = game_data.ascendancy_graphs[asc.name]
    root = asc.start_node_id
    if root not in g:
        return []

    allocated: set[int] = {root}
    chosen: list[int] = []
    used_mc_parents: set[int] = set()

    def _add_path(nodes_to_add: list[int]) -> None:
        for nid in nodes_to_add:
            if nid not in allocated and nid != root:
                allocated.add(nid)
                chosen.append(nid)
                if game_data.nodes.get(nid, {}).get("isMultipleChoiceOption"):
                    for nb in g.neighbors(nid):
                        if game_data.nodes.get(nb, {}).get("isMultipleChoice"):
                            used_mc_parents.add(nb)

    if required_node_id is not None and required_node_id in g and nx.has_path(g, root, required_node_id):
        req_path = [n for n in nx.shortest_path(g, root, required_node_id) if n != root]
        if _asc_point_cost(game_data, req_path) <= max_points:
            _add_path(req_path)

    while _asc_point_cost(game_data, chosen) < max_points:
        cur_pts = _asc_point_cost(game_data, chosen)
        best_path: list[int] | None = None
        best_val = -1.0
        for nid in g.nodes:
            if nid in allocated:
                continue
            meta = _asc_node_meta_for(game_data, nid, asc.name)
            if meta.get("isMultipleChoice"):
                continue
            if meta.get("isMultipleChoiceOption"):
                if any(nb in used_mc_parents for nb in g.neighbors(nid)):
                    continue
            try:
                paths = [nx.shortest_path(g, src, nid) for src in allocated if nx.has_path(g, src, nid)]
            except Exception:
                continue
            if not paths:
                continue
            path = min(paths, key=len)
            new_nodes = [x for x in path if x not in allocated]
            if not new_nodes:
                continue
            add_cost = _asc_point_cost(game_data, new_nodes)
            if cur_pts + add_cost > max_points:
                continue
            if any(
                game_data.nodes.get(x, {}).get("isMultipleChoiceOption")
                and any(nb in used_mc_parents for nb in g.neighbors(x))
                for x in new_nodes
            ):
                continue
            path_val = sum(
                (
                    score_node_relevance(_asc_node_meta_for(game_data, x, asc.name), keywords)
                    + (4.0 if _asc_node_meta_for(game_data, x, asc.name).get("isNotable") or _asc_node_meta_for(game_data, x, asc.name).get("isMultipleChoiceOption") else 0.5)
                )
                for x in new_nodes
            )
            eff = path_val / max(1, add_cost)
            if eff > best_val:
                best_val = eff
                best_path = new_nodes

        if not best_path:
            break
        _add_path(best_path)

    return chosen


def optimize_ascendancy_nodes_live(
    game_data: GameData,
    asc: AscendancyInfo,
    max_points: int,
    main_nodes: list[int],
    attr_choices: dict[str, int],
    init_asc: list[int],
    eval_fn: Any,
    required_node_id: int | None = None,
) -> tuple[list[int], EvaluationResult, BuildScore, float]:
    """Live PoB2-evaluated greedy ascendancy branch selection (solves 0-keyword notables across all 23 ascendancies!)."""
    best_asc = list(init_asc)
    best_ev, best_sc, best_obj = eval_fn(main_nodes, best_asc, attr_choices)
    if max_points <= 0 or not asc.start_node_id or asc.name not in game_data.ascendancy_graphs:
        return best_asc, best_ev, best_sc, best_obj

    g = game_data.ascendancy_graphs[asc.name]
    root = asc.start_node_id
    if root not in g:
        return best_asc, best_ev, best_sc, best_obj

    targets = _asc_candidate_targets(game_data, asc)
    if not targets:
        return best_asc, best_ev, best_sc, best_obj

    allocated: set[int] = {root}
    chosen: list[int] = []
    used_mc_parents: set[int] = set()

    def _add(nodes_to_add: list[int]) -> None:
        for nid in nodes_to_add:
            if nid not in allocated and nid != root:
                allocated.add(nid)
                chosen.append(nid)
                if game_data.nodes.get(nid, {}).get("isMultipleChoiceOption"):
                    for nb in g.neighbors(nid):
                        if game_data.nodes.get(nb, {}).get("isMultipleChoice"):
                            used_mc_parents.add(nb)

    if required_node_id is not None and required_node_id in g and nx.has_path(g, root, required_node_id):
        req_path = [n for n in nx.shortest_path(g, root, required_node_id) if n != root]
        if _asc_point_cost(game_data, req_path) <= max_points:
            _add(req_path)

    for _step in range(max_points):
        cur_pts = _asc_point_cost(game_data, chosen)
        if cur_pts >= max_points:
            break
        cand_branches: list[tuple[int, list[int]]] = []
        seen_branch_sets: set[frozenset[int]] = set()
        for tid in targets:
            if tid in allocated:
                continue
            if game_data.nodes.get(tid, {}).get("isMultipleChoiceOption"):
                if any(nb in used_mc_parents for nb in g.neighbors(tid)):
                    continue
            try:
                paths = [nx.shortest_path(g, src, tid) for src in allocated if nx.has_path(g, src, tid)]
            except Exception:
                continue
            if not paths:
                continue
            path = min(paths, key=len)
            new_nodes = [x for x in path if x not in allocated]
            if not new_nodes:
                continue
            add_cost = _asc_point_cost(game_data, new_nodes)
            if add_cost <= 0 or cur_pts + add_cost > max_points:
                continue
            key = frozenset(new_nodes)
            if key not in seen_branch_sets:
                seen_branch_sets.add(key)
                cand_branches.append((add_cost, new_nodes))

        if not cand_branches:
            break
        short_b = [b for b in cand_branches if b[0] <= 2]
        eval_pool = (short_b if short_b else cand_branches)[:12]

        cur_ev, cur_sc, cur_obj = eval_fn(main_nodes, chosen, attr_choices)
        best_round_branch: list[int] | None = None
        best_round_gain_per_pt = -1e9
        best_round_res: tuple[EvaluationResult, BuildScore, float] | None = None
        for add_cost, new_nodes in eval_pool:
            trial = chosen + new_nodes
            ev_t, sc_t, obj_t = eval_fn(main_nodes, trial, attr_choices)
            gain_per_pt = (obj_t - cur_obj) / max(1, add_cost)
            if gain_per_pt > best_round_gain_per_pt:
                best_round_gain_per_pt = gain_per_pt
                best_round_branch = new_nodes
                best_round_res = (ev_t, sc_t, obj_t)

        if best_round_branch is None:
            break
        _add(best_round_branch)
        if best_round_res is not None and best_round_res[2] > best_obj:
            best_asc = list(chosen)
            best_ev, best_sc, best_obj = best_round_res

    if chosen and _asc_point_cost(game_data, chosen) > 0:
        ev_f, sc_f, obj_f = eval_fn(main_nodes, chosen, attr_choices)
        if obj_f > best_obj:
            best_asc, best_ev, best_sc, best_obj = list(chosen), ev_f, sc_f, obj_f

    return best_asc, best_ev, best_sc, best_obj


def auto_attribute_choices(
    game_data: GameData,
    main_nodes: list[int],
    gem: GemInfo,
    req_str: float = 0.0,
    req_dex: float = 0.0,
    req_int: float = 0.0,
    have_str: float = 0.0,
    have_dex: float = 0.0,
    have_int: float = 0.0,
) -> dict[str, int]:
    """Assign switchable PoE2 +5 Attribute nodes (1=Str, 2=Dex, 3=Int) to cover requirements."""
    attr_nodes = [nid for nid in main_nodes if game_data.nodes.get(nid, {}).get("isAttribute")]
    if not attr_nodes:
        return {}

    # Primary attribute preference from gem
    if gem.req_int >= max(gem.req_str, gem.req_dex) and gem.req_int > 0:
        default_idx = 3
    elif gem.req_str >= max(gem.req_dex, gem.req_int) and gem.req_str > 0:
        default_idx = 1
    else:
        default_idx = 2

    deficits = {
        1: max(0.0, req_str - have_str),
        2: max(0.0, req_dex - have_dex),
        3: max(0.0, req_int - have_int),
    }

    choices: dict[str, int] = {}
    for nid in attr_nodes:
        # Allocate to largest deficit first, otherwise primary stat
        pick = default_idx
        max_def = 0.0
        for idx in (1, 2, 3):
            if deficits[idx] > max_def:
                max_def = deficits[idx]
                pick = idx
        choices[str(nid)] = pick
        deficits[pick] = max(0.0, deficits[pick] - 5.0)
    return choices


def build_initial_connected_tree(
    game_data: GameData,
    cls: ClassInfo,
    max_passives: int,
    keywords: list[tuple[str, float]],
    seed_nodes: list[int] | None = None,
) -> list[int]:
    """Build a valid connected main passive tree rooted at `cls.start_node_id`."""
    g = game_data.main_graph
    root = cls.start_node_id
    if root not in g or max_passives <= 0:
        return []

    # Precompute BFS distances from class start for fast candidate filtering (wide radius for cross-tree reach)
    dist_from_root = nx.single_source_shortest_path_length(g, root, cutoff=38)

    # Candidate high-value notables reachable within 38 hops of class start
    candidates: list[tuple[float, int]] = []
    for nid, d in dist_from_root.items():
        if d == 0:
            continue
        node = game_data.nodes[nid]
        if not (node.get("isNotable") or node.get("isJewelSocket")):
            continue
        val = score_node_relevance(node, keywords)
        if val > 0.5:
            candidates.append((val / (1.0 + 0.16 * d), nid))
    candidates.sort(reverse=True)
    top_targets = [nid for _, nid in candidates[:120]]

    allocated: set[int] = {root}
    ordered: list[int] = []

    # Optionally seed from a previous leveling checkpoint tree (minimizes respecs!)
    if seed_nodes:
        for nid in seed_nodes:
            if nid in g and nid != root and nid not in allocated and len(ordered) < max_passives:
                # Ensure connectivity to currently allocated set
                if any(nb in allocated for nb in g.neighbors(nid)):
                    allocated.add(nid)
                    ordered.append(nid)

    # Greedily add highest-value connected notables using multi-source BFS
    while len(ordered) < max_passives and top_targets:
        # Multi-source shortest path from current allocated tree (capped radius 10 for speed)
        dists: dict[int, int] = {u: 0 for u in allocated}
        parent: dict[int, int] = {}
        frontier = list(allocated)
        depth = 0
        while frontier and depth < 10:
            nxt: list[int] = []
            depth += 1
            for u in frontier:
                for v in g.neighbors(u):
                    if v not in dists:
                        dists[v] = depth
                        parent[v] = u
                        nxt.append(v)
            frontier = nxt

        best_target = None
        best_path: list[int] = []
        best_eff = -1.0
        remaining = max_passives - len(ordered)

        for target in top_targets:
            if target in allocated or target not in dists:
                continue
            d = dists[target]
            if d == 0 or d > remaining:
                continue
            # Reconstruct path
            path: list[int] = []
            cur = target
            while cur not in allocated:
                path.append(cur)
                cur = parent[cur]
            path.reverse()
            path_val = sum(score_node_relevance(game_data.nodes[x], keywords) for x in path)
            eff = path_val / len(path)
            if eff > best_eff:
                best_eff = eff
                best_target = target
                best_path = path

        if not best_target or not best_path:
            break
        for nid in best_path:
            if nid not in allocated and len(ordered) < max_passives:
                allocated.add(nid)
                ordered.append(nid)
        top_targets = [t for t in top_targets if t not in allocated]

    return ordered


def _prune_leaves(
    g: nx.Graph,
    root: int,
    allocated: set[int],
    drop_count: int,
    rng: random.Random,
    keywords: list[tuple[str, float]],
    nodes_meta: dict[int, dict[str, Any]],
    protected: set[int] | None = None,
) -> set[int]:
    """Remove `drop_count` leaf nodes (preserving connectivity to `root` and any `protected` core nodes)."""
    cur = set(allocated)
    prot = protected or set()
    for _ in range(drop_count):
        leaves = [
            n
            for n in cur
            if n != root and n not in prot and sum(1 for nb in g.neighbors(n) if nb in cur) <= 1
        ]
        if not leaves:
            break
        # Bias pruning toward lower-relevance leaves while keeping exploration stochastic
        leaves.sort(key=lambda n: score_node_relevance(nodes_meta[n], keywords) + rng.uniform(0, 4.0))
        cur.remove(leaves[0])
    return cur


def _expand_to_target(
    g: nx.Graph,
    allocated: set[int],
    max_passives: int,
    candidate_pool: list[int],
    rng: random.Random,
    max_hops: int = 10,
) -> set[int]:
    """Attach a random high-value candidate notable to the current tree via shortest path."""
    cur = set(allocated)
    # Multi-source BFS up to max_hops
    dists: dict[int, int] = {u: 0 for u in cur}
    parent: dict[int, int] = {}
    frontier = list(cur)
    for depth in range(1, max_hops + 1):
        nxt: list[int] = []
        for u in frontier:
            for v in g.neighbors(u):
                if v not in dists:
                    dists[v] = depth
                    parent[v] = u
                    nxt.append(v)
        frontier = nxt

    remaining = max_passives - (len(cur) - 1)
    viable = [t for t in candidate_pool if t not in cur and t in dists and dists[t] <= remaining]
    if not viable:
        return cur

    target = rng.choice(viable[: min(35, len(viable))])
    node = target
    while node not in cur:
        cur.add(node)
        node = parent[node]
    return cur


def crossover_passive_trees(
    g: nx.Graph,
    root: int,
    parent_a_nodes: list[int],
    parent_b_nodes: list[int],
    max_passives: int,
    rng: random.Random,
    keywords: list[tuple[str, float]],
    nodes_meta: dict[int, dict[str, Any]],
    protected: set[int] | None = None,
) -> list[int]:
    """Splice two connected passive trees rooted at `root` into a strictly valid connected child tree.

    Builds the connected union subgraph of both parents rooted at `root`, then stochastically prunes
    excess leaves while favoring shared backbone nodes, high-relevance notables/jewel sockets,
    and any `protected` core nodes (e.g. Hollow Palm Technique).
    """
    if root not in g or max_passives <= 0:
        return []
    set_a = {n for n in parent_a_nodes if n in g and n != root}
    set_b = {n for n in parent_b_nodes if n in g and n != root}
    union_nodes = {root} | set_a | set_b
    sub = g.subgraph(union_nodes)
    if root not in sub:
        return []
    cur = set(nx.node_connected_component(sub, root))
    shared = set_a & set_b
    prot = set(protected or ())

    # Randomly favor either parent A or B slightly on non-shared branches to preserve coherent sub-clusters
    prefer_b = rng.random() < 0.5
    while len(cur) - 1 > max_passives:
        leaves = [
            n
            for n in cur
            if n != root and n not in prot and sum(1 for nb in g.neighbors(n) if nb in cur) <= 1
        ]
        if not leaves:
            break

        def _keep_priority(nid: int) -> float:
            meta = nodes_meta.get(nid, {})
            base = score_node_relevance(meta, keywords)
            if meta.get("isKeystone"):
                base += 8.0
            if nid in shared:
                base += 6.0
            elif prefer_b and nid in set_b:
                base += 2.5
            elif (not prefer_b) and nid in set_a:
                base += 2.5
            return base + rng.uniform(0.0, 5.5)

        leaves.sort(key=_keep_priority)
        cur.remove(leaves[0])

    # Return in BFS order from root so downstream slicing/seeding is always strictly connected
    ordered: list[int] = []
    visited = {root}
    queue = [root]
    while queue and len(ordered) < max_passives:
        u = queue.pop(0)
        for v in g.neighbors(u):
            if v in cur and v not in visited:
                visited.add(v)
                ordered.append(v)
                queue.append(v)
                if len(ordered) >= max_passives:
                    break
    return ordered


def optimize_passive_tree(
    worker: PoBWorker,
    game_data: GameData,
    cls: ClassInfo,
    asc: AscendancyInfo,
    main_gem: GemInfo,
    weapon_type: str,
    defense_profile: str,
    tier: BudgetTier,
    estimated_divines: float,
    max_passives: int,
    ascendancy_points: int,
    iterations: int = 25,
    campaign_mode: bool = False,
    seed_nodes: list[int] | None = None,
    respec_penalty_per_node: float = 0.0,
    rng_seed: int = 42,
    combo_rotation_mult: float = 1.0,
    offense_profile: str = "hit_crit",
    playstyle: str = "balanced",
    extra_keywords: list[tuple[str, float]] | None = None,
) -> TreeSolution:
    """Optimize a connected passive tree + ascendancy nodes directly against live PoB2 math.

    Assumes the worker ALREADY has the build's level, items, skills, and config loaded
    via `worker.evaluate_spec(...)` so we can use the ultra-fast `evaluate_tree_fast(...)` path!
    """
    rng = random.Random(rng_seed)
    keywords = _keywords_for_skill(main_gem, weapon_type, defense_profile, offense_profile=offense_profile)
    if extra_keywords:
        keywords = keywords + list(extra_keywords)
    if playstyle == "softcore":
        keywords = keywords + [("critical", 4.5), ("attack speed", 4.0), ("cast speed", 4.0), ("movement speed", 5.0), ("additional projectile", 5.0)]
    elif playstyle == "hardcore":
        keywords = keywords + [("maximum life", 6.5), ("maximum energy shield", 6.5), ("armour", 4.5), ("block", 5.0), ("chaos resistance", 5.0), ("recharge", 4.5)]
    g = game_data.main_graph
    root = cls.start_node_id

    req_asc_nid = required_ascendancy_node_for_skill(game_data, asc.name, main_gem.name)
    asc_nodes = choose_ascendancy_nodes(game_data, asc, ascendancy_points, keywords, required_node_id=req_asc_nid)

    # Mandatory Keystone seed for Unarmed Hollow Palm Technique builds (node 64601)
    protected_nodes: set[int] = set()
    eff_seed = list(seed_nodes) if seed_nodes else None
    if weapon_type.lower() == "unarmed" and 64601 in g and root in g:
        try:
            hp_path = [n for n in nx.shortest_path(g, root, 64601) if n != root]
            protected_nodes.update(hp_path)
            if eff_seed:
                eff_seed = hp_path + [n for n in eff_seed if n not in protected_nodes]
            else:
                eff_seed = hp_path
        except Exception:
            pass

    init_main = build_initial_connected_tree(game_data, cls, max_passives, keywords, seed_nodes=eff_seed)
    attr_choices = auto_attribute_choices(game_data, init_main, main_gem)

    def _eval_nodes(main_list: list[int], a_nodes: list[int], a_choices: dict[str, int]) -> tuple[EvaluationResult, BuildScore, float]:
        ev = worker.evaluate_tree_fast(cls.id, asc.id, main_list + a_nodes, a_choices)
        sc = score_evaluation(
            ev, tier, main_gem, estimated_divines,
            campaign_mode=campaign_mode, combo_rotation_mult=combo_rotation_mult,
            playstyle=playstyle,
        )
        adj = sc.overall
        if seed_nodes and respec_penalty_per_node > 0:
            seed_set = set(seed_nodes)
            dropped = len(seed_set - set(main_list))
            adj -= dropped * respec_penalty_per_node
        return ev, sc, adj

    best_main = list(init_main)
    best_attr = dict(attr_choices)
    best_eval, best_score, best_obj = _eval_nodes(best_main, asc_nodes, best_attr)

    # Auto-fix attribute node choices once we see exact PoB2 ReqStr/ReqDex/ReqInt
    if best_eval.ok:
        st = best_eval.stats
        fixed_attr = auto_attribute_choices(
            game_data,
            best_main,
            main_gem,
            req_str=st.req_str,
            req_dex=st.req_dex,
            req_int=st.req_int,
            have_str=st.str_val,
            have_dex=st.dex_val,
            have_int=st.int_val,
        )
        if fixed_attr != best_attr:
            ev2, sc2, obj2 = _eval_nodes(best_main, asc_nodes, fixed_attr)
            if obj2 >= best_obj:
                best_attr, best_eval, best_score, best_obj = fixed_attr, ev2, sc2, obj2

    if iterations <= 0 or max_passives <= 4:
        return TreeSolution(best_main, asc_nodes, best_attr, best_eval, best_score)

    # Live PoB2 Ascendancy Node Optimization before main tree SA (solves 0-keyword notables across all 23 ascendancies!)
    if not campaign_mode and ascendancy_points > 0:
        asc_nodes, best_eval, best_score, best_obj = optimize_ascendancy_nodes_live(
            game_data=game_data,
            asc=asc,
            max_points=ascendancy_points,
            main_nodes=best_main,
            attr_choices=best_attr,
            init_asc=asc_nodes,
            eval_fn=_eval_nodes,
            required_node_id=req_asc_nid,
        )

    # Build a rich cross-tree candidate notable/jewel pool (up to 48 hops for deep SA!)
    deep_mode = iterations >= 25
    bfs_cutoff = 48 if deep_mode else 34
    dist_map = nx.single_source_shortest_path_length(g, root, cutoff=bfs_cutoff)
    pool_scored: list[tuple[float, int]] = []
    for nid, d in dist_map.items():
        if d == 0:
            continue
        meta = game_data.nodes[nid]
        if meta.get("isNotable") or meta.get("isJewelSocket"):
            v = score_node_relevance(meta, keywords)
            if v > 0.2:
                dist_decay = 0.09 if deep_mode else 0.14
                pool_scored.append((v / (1.0 + dist_decay * d), nid))
    pool_scored.sort(reverse=True)
    candidate_pool = [nid for _, nid in pool_scored[: (220 if deep_mode else 150)]]

    cur_set = {root} | set(best_main)
    cur_obj = best_obj

    for step in range(iterations):
        temp = max(0.3, 4.5 * (1.0 - step / max(1, iterations)))
        # Deeper SA performs periodic cross-tree branch jumps (larger prune + longer re-expansion hops)
        is_long_jump = deep_mode and (step % 4 == 0)
        if is_long_jump:
            drop_n = rng.randint(5, min(14, max(5, len(cur_set) // 5)))
            exp_branches = 3
            exp_hops = 12
        else:
            drop_n = rng.randint(2, min(8, max(2, len(cur_set) // 6)))
            exp_branches = 2
            exp_hops = 9

        mutated = _prune_leaves(g, root, cur_set, drop_n, rng, keywords, game_data.nodes, protected=protected_nodes)
        for _ in range(exp_branches):
            mutated = _expand_to_target(g, mutated, max_passives, candidate_pool, rng, max_hops=exp_hops)

        cand_main = [n for n in mutated if n != root][:max_passives]
        st = best_eval.stats
        cand_attr = auto_attribute_choices(
            game_data,
            cand_main,
            main_gem,
            req_str=st.req_str,
            req_dex=st.req_dex,
            req_int=st.req_int,
            have_str=st.str_val,
            have_dex=st.dex_val,
            have_int=st.int_val,
        )
        ev, sc, obj = _eval_nodes(cand_main, asc_nodes, cand_attr)

        delta = obj - cur_obj
        if delta > 0 or rng.random() < math.exp(delta / temp):
            cur_set = {root} | set(cand_main)
            cur_obj = obj
            if obj > best_obj:
                best_main = cand_main
                best_attr = cand_attr
                best_eval = ev
                best_score = sc
                best_obj = obj

    # PoB2-verified Keystone Exploration (CI, MoM, Glancing Blows, Iron Reflexes, Zealot's Oath, Wildsurge, etc.)
    if not campaign_mode and best_eval.ok and max_passives >= 40:
        best_main, best_attr, best_eval, best_score, best_obj = _explore_beneficial_keystones(
            game_data=game_data,
            g=g,
            root=root,
            main_gem=main_gem,
            defense_profile=defense_profile,
            max_passives=max_passives,
            keywords=keywords,
            best_main=best_main,
            best_attr=best_attr,
            best_eval=best_eval,
            best_score=best_score,
            best_obj=best_obj,
            asc_nodes=asc_nodes,
            eval_fn=_eval_nodes,
            max_hops=10 if deep_mode else 7,
            offense_profile=offense_profile,
        )

    return TreeSolution(best_main, asc_nodes, best_attr, best_eval, best_score)


def _eligible_keystones(
    main_gem: GemInfo,
    defense_profile: str,
    eval_res: EvaluationResult,
    offense_profile: str = "",
) -> set[str]:
    """Identify PoE2 0.5 meta keystones compatible with this build's archetype to test live in PoB2."""
    tags = set(main_gem.tags)
    st = eval_res.stats
    allowed: set[str] = set()
    if defense_profile == "es_hybrid":
        if st.energy_shield >= 1800:
            allowed.add("Chaos Inoculation")
        if st.mana >= 700:
            allowed.add("Mind Over Matter")
        if st.life_regen >= 35:
            allowed.add("Zealot's Oath")
        allowed.add("Eldritch Battery")
    elif defense_profile == "life_evasion":
        allowed.add("Glancing Blows")
        allowed.add("Iron Reflexes")
    else:
        allowed.add("Iron Reflexes")
        allowed.add("Eternal Youth")

    if "totem" in tags:
        allowed.add("Ancestral Bond")
    if "storm" in tags or "plant" in tags:
        allowed.add("Wildsurge Incantation")
    if "fire" in tags and "spell" in tags:
        allowed.add("Blackflame Covenant")
    if "attack" in tags:
        allowed.add("Resonance")
        allowed.add("Primal Hunger")
        if "melee" in tags and ("mace" in " ".join(main_gem.weapon_types).lower() or "slam" in tags):
            allowed.add("Giant's Blood")
        if ("melee" in tags and "physical" in tags) or offense_profile == "bleed":
            allowed.add("Crimson Assault")
    if offense_profile == "bleed":
        allowed.add("Crimson Assault")
    allowed.add("Whispers of Doom")
    return allowed


def _explore_beneficial_keystones(
    game_data: GameData,
    g: nx.Graph,
    root: int,
    main_gem: GemInfo,
    defense_profile: str,
    max_passives: int,
    keywords: list[tuple[str, float]],
    best_main: list[int],
    best_attr: dict[str, int],
    best_eval: EvaluationResult,
    best_score: BuildScore,
    best_obj: float,
    asc_nodes: list[int],
    eval_fn: Any,
    max_hops: int = 7,
    offense_profile: str = "",
) -> tuple[list[int], dict[str, int], EvaluationResult, BuildScore, float]:
    """Test nearby compatible PoE2 Keystones directly in PoB2 and keep any that strictly raise score."""
    eligible_names = _eligible_keystones(main_gem, defense_profile, best_eval, offense_profile=offense_profile)
    if not eligible_names:
        return best_main, best_attr, best_eval, best_score, best_obj

    cur_set = {root} | set(best_main)
    # Multi-source BFS up to max_hops from current allocated tree to find reachable compatible Keystones
    dists: dict[int, int] = {u: 0 for u in cur_set}
    parent: dict[int, int] = {}
    frontier = list(cur_set)
    for depth in range(1, max_hops + 1):
        nxt: list[int] = []
        for u in frontier:
            for v in g.neighbors(u):
                if v not in dists:
                    dists[v] = depth
                    parent[v] = u
                    nxt.append(v)
        frontier = nxt

    ks_targets: list[tuple[int, int]] = []
    for nid, d in dists.items():
        if d == 0:
            continue
        meta = game_data.nodes.get(nid, {})
        if meta.get("isKeystone") and str(meta.get("name", "")) in eligible_names:
            ks_targets.append((d, nid))
    ks_targets.sort()

    for dist, ks_id in ks_targets[:5]:
        # Reconstruct path from current allocated set to ks_id (guard against stale parent after a previous keystone adoption)
        if ks_id in cur_set:
            continue
        path: list[int] = []
        node = ks_id
        stale = False
        while node not in cur_set:
            path.append(node)
            if node not in parent:
                stale = True
                break
            node = parent[node]
        if stale:
            continue
        path.reverse()
        need = len(path)
        if need <= 0 or need > max_hops:
            continue

        # Prune `need` lowest-relevance leaf nodes from cur_set (preserving connectivity, path root, & Hollow Palm)
        path_root = node
        trial_set = set(cur_set)
        pruned_ok = True
        for _ in range(need):
            leaves = [
                n for n in trial_set
                if n != root and n != path_root and n != 64601 and sum(1 for nb in g.neighbors(n) if nb in trial_set) <= 1
            ]
            if not leaves:
                pruned_ok = False
                break
            leaves.sort(key=lambda n: score_node_relevance(game_data.nodes[n], keywords))
            trial_set.remove(leaves[0])
        if not pruned_ok:
            continue

        for pnode in path:
            trial_set.add(pnode)
        cand_main = [n for n in trial_set if n != root][:max_passives]
        st = best_eval.stats
        cand_attr = auto_attribute_choices(
            game_data, cand_main, main_gem,
            req_str=st.req_str, req_dex=st.req_dex, req_int=st.req_int,
            have_str=st.str_val, have_dex=st.dex_val, have_int=st.int_val,
        )
        ev, sc, obj = eval_fn(cand_main, asc_nodes, cand_attr)
        # Keep keystone only if it strictly improves PoB2 score without breaking DPS
        if ev.ok and ev.stats.effective_dps >= best_eval.stats.effective_dps * 0.85 and obj > best_obj + 0.5:
            best_main = cand_main
            best_attr = cand_attr
            best_eval = ev
            best_score = sc
            best_obj = obj
            # Stop after adopting 1 synergistic keystone per tree pass so parent/BFS stays strictly valid
            break

    return best_main, best_attr, best_eval, best_score, best_obj


def _mapping_keywords_for_skill(gem: GemInfo, weapon_type: str, defense_profile: str) -> list[tuple[str, float]]:
    """Keywords prioritizing clear speed, AoE, projectile coverage, movement speed, and on-kill sustain (Weapon Set 2)."""
    base = _keywords_for_skill(gem, weapon_type, defense_profile)
    map_boosts: list[tuple[str, float]] = [
        ("area of effect", 7.5),
        ("movement speed", 6.5),
        ("projectile speed", 4.5),
        ("additional projectile", 7.0),
        ("pierce", 4.5),
        ("chain", 5.0),
        ("fork", 4.5),
        ("on kill", 4.8),
        ("per enemy killed", 4.8),
        ("attack speed", 4.0),
        ("cast speed", 4.0),
        ("energy shield recharge", 3.2),
        ("deflection", 3.2),
        ("evasion", 2.5),
    ]
    return base + map_boosts


def optimize_weapon_set_split(
    worker: PoBWorker,
    game_data: GameData,
    cls: ClassInfo,
    asc: AscendancyInfo,
    main_gem: GemInfo,
    weapon_type: str,
    defense_profile: str,
    tier: BudgetTier,
    estimated_divines: float,
    base_solution: TreeSolution,
    ws_points: int = 16,
    map_iterations: int = 8,
    rng_seed: int = 777,
    playstyle: str = "balanced",
) -> TreeSolution:
    """Optimize PoE2's Dual Weapon-Set Passive Points: Set 1 (Boss/Single-Target) vs Set 2 (Map/Clear/AoE).

    Carves up to `ws_points` connected leaf nodes from the boss-optimized tree as Weapon Set 1 (`allocMode=1`),
    then grows & SA-optimizes a disjoint connected Weapon Set 2 (`allocMode=2`) branch tailored for Waystone
    map clearing (AoE, movement speed, on-kill recovery, clear DPS), verified directly in Headless PoB2.
    """
    if ws_points < 4 or len(base_solution.main_nodes) < ws_points + 12:
        return base_solution

    g = game_data.main_graph
    root = cls.start_node_id
    if root not in g:
        return base_solution

    rng = random.Random(rng_seed)
    map_kws = _mapping_keywords_for_skill(main_gem, weapon_type, defense_profile)
    boss_kws = _keywords_for_skill(main_gem, weapon_type, defense_profile)

    # 1. Carve `ws_points` connected leaf nodes out of `main_nodes` into Weapon Set 1 (Boss branch)
    # Prefer peeling nodes that are boss/single-target heavy (high boss relevance relative to map speed/AoE)
    core_set = {root} | set(base_solution.main_nodes)
    ws1_list: list[int] = []
    target_ws = min(ws_points, max(4, len(base_solution.main_nodes) // 4))

    for _ in range(target_ws):
        leaves = [
            n
            for n in core_set
            if n != root and sum(1 for nb in g.neighbors(n) if nb in core_set) <= 1
        ]
        if not leaves:
            break
        # Peel leaves that contribute least to mapping/AoE/movement speed (so core keeps universal defense/routing)
        leaves.sort(
            key=lambda n: (
                score_node_relevance(game_data.nodes[n], map_kws)
                - 0.55 * score_node_relevance(game_data.nodes[n], boss_kws)
            )
        )
        pick = leaves[0]
        core_set.remove(pick)
        ws1_list.append(pick)

    if len(ws1_list) < 4:
        return base_solution

    ws1_set = set(ws1_list)
    ws_budget = len(ws1_list)

    # 2. Build candidate mapping notables reachable from `core_set` while disjoint from `ws1_set`
    dist_from_root = nx.single_source_shortest_path_length(g, root, cutoff=28)
    map_cands: list[tuple[float, int]] = []
    for nid, d in dist_from_root.items():
        if d == 0 or nid in core_set or nid in ws1_set:
            continue
        meta = game_data.nodes[nid]
        if meta.get("isNotable") or meta.get("isJewelSocket"):
            v = score_node_relevance(meta, map_kws)
            if v > 1.0:
                map_cands.append((v / (1.0 + 0.14 * d), nid))
    map_cands.sort(reverse=True)
    cand_pool = [nid for _, nid in map_cands[:120]]

    def _grow_ws2(start_ws2: set[int], pool_ids: list[int]) -> set[int]:
        cur_ws2 = set(start_ws2)
        occupied = core_set | cur_ws2
        attempts = 0
        while len(cur_ws2) < ws_budget and attempts < 8:
            attempts += 1
            # Multi-source BFS from `occupied`, forbidden from entering `ws1_set`
            dists: dict[int, int] = {u: 0 for u in occupied}
            parent: dict[int, int] = {}
            frontier = list(occupied)
            for depth in range(1, 9):
                nxt: list[int] = []
                for u in frontier:
                    for v in g.neighbors(u):
                        if v not in dists and v not in ws1_set:
                            dists[v] = depth
                            parent[v] = u
                            nxt.append(v)
                frontier = nxt
            rem = ws_budget - len(cur_ws2)
            viable = [t for t in pool_ids if t not in occupied and t in dists and 0 < dists[t] <= rem]
            if not viable:
                break
            target = rng.choice(viable[: min(16, len(viable))])
            node = target
            while node not in occupied and len(cur_ws2) < ws_budget:
                cur_ws2.add(node)
                occupied.add(node)
                node = parent[node]
        return cur_ws2

    def _map_objective(ev: EvaluationResult, sc: BuildScore) -> float:
        if not ev.ok:
            return -1e6
        st = ev.stats
        return (
            sc.mapper
            + 12.0 * max(0.0, st.area_of_effect_mod - 1.0)
            + 20.0 * max(0.0, st.move_speed_mod - 1.0)
            + 2.5 * math.log1p(max(0.0, st.life_on_kill + st.es_on_kill + st.mana_on_kill))
        )

    base_map_obj = _map_objective(base_solution.evaluation, base_solution.score)

    best_ws2: set[int] = _grow_ws2(set(), cand_pool)
    if len(best_ws2) < 2:
        return base_solution

    def _eval_ws2(ws2_nodes_set: set[int]) -> tuple[EvaluationResult, BuildScore, float, dict[str, int]]:
        ws2_list = list(ws2_nodes_set)
        all_n = list(base_solution.main_nodes) + ws2_list + list(base_solution.ascendancy_nodes)
        ws_map = {str(n): 1 for n in ws1_list}
        ws_map.update({str(n): 2 for n in ws2_list})
        attr = dict(base_solution.attribute_choices)
        for nid in ws2_list:
            if game_data.nodes.get(nid, {}).get("isAttribute"):
                attr.setdefault(str(nid), 2)
        ev2 = worker.evaluate_tree_fast(
            cls.id, asc.id, all_n, attr, weapon_sets=ws_map, active_weapon_set=2
        )
        sc2 = score_evaluation(ev2, tier, main_gem, estimated_divines, playstyle=playstyle)
        return ev2, sc2, _map_objective(ev2, sc2), attr

    best_ev2, best_sc2, best_obj2, best_attr = _eval_ws2(best_ws2)
    cur_ws2 = set(best_ws2)
    cur_obj2 = best_obj2

    for step in range(max(0, map_iterations)):
        temp = max(0.3, 2.5 * (1.0 - step / max(1, map_iterations)))
        # Prune 2..5 leaf nodes strictly within cur_ws2, then re-grow toward new mapping notables
        cand_ws2 = set(cur_ws2)
        drop_n = rng.randint(2, min(5, max(2, len(cand_ws2) // 2)))
        for _ in range(drop_n):
            occ = core_set | cand_ws2
            ws2_leaves = [n for n in cand_ws2 if sum(1 for nb in g.neighbors(n) if nb in occ) <= 1]
            if not ws2_leaves:
                break
            cand_ws2.remove(rng.choice(ws2_leaves))
        cand_ws2 = _grow_ws2(cand_ws2, cand_pool)
        if len(cand_ws2) < 2:
            continue
        ev2, sc2, obj2, attr2 = _eval_ws2(cand_ws2)
        delta = obj2 - cur_obj2
        if delta > 0 or rng.random() < math.exp(delta / temp):
            cur_ws2 = cand_ws2
            cur_obj2 = obj2
            if obj2 > best_obj2:
                best_ws2 = cand_ws2
                best_ev2 = ev2
                best_sc2 = sc2
                best_obj2 = obj2
                best_attr = attr2

    # Commit the dual weapon-set split only if Set 2 genuinely beats or matches the base tree on mapping!
    if not best_ev2.ok or best_obj2 < base_map_obj + 0.15:
        # Restore PoB worker back to Weapon Set 1 cleanly
        worker.evaluate_tree_fast(
            cls.id, asc.id, base_solution.all_nodes, base_solution.attribute_choices,
            weapon_sets={}, active_weapon_set=1,
        )
        return base_solution

    ws2_list = list(best_ws2)
    ws_map = {str(n): 1 for n in ws1_list}
    ws_map.update({str(n): 2 for n in ws2_list})
    all_n = list(base_solution.main_nodes) + ws2_list + list(base_solution.ascendancy_nodes)

    # Re-evaluate Weapon Set 1 so `evaluation` is exact Boss stats with full WeaponSet1+WeaponSet2 loaded
    ev1 = worker.evaluate_tree_fast(
        cls.id, asc.id, all_n, best_attr, weapon_sets=ws_map, active_weapon_set=1
    )
    sc1 = score_evaluation(ev1, tier, main_gem, estimated_divines)

    return TreeSolution(
        main_nodes=list(base_solution.main_nodes),
        ascendancy_nodes=list(base_solution.ascendancy_nodes),
        attribute_choices=best_attr,
        evaluation=ev1 if ev1.ok else base_solution.evaluation,
        score=sc1 if ev1.ok else base_solution.score,
        weapon_set1_nodes=ws1_list,
        weapon_set2_nodes=ws2_list,
        ws2_evaluation=best_ev2,
    )
