"""Endgame Geometric Spatial Radius Jewel Optimizer (`Against the Darkness`, `From Nothing`, `Controlled Metamorphosis`).

Uses PoB2's exact precomputed `socket.nodesInRadius` and `keystone.nodesInRadius` tables
(queried once per worker via `worker.get_radius_map()` — 0.00px exact and 100% patch-agnostic)
combined with live PoB2 node-power scoring to evaluate Endgame spatial jewels in ~0.35-0.6s:

1. **Against the Darkness** (`Time-Lost Diamond`, `Radius: Small`):
   Finds the highest-notable-density allocated Jewel Socket on the tree and probes the top
   dual-variant combinations (Extra Cold/Lightning/Fire/Chaos Damage, +Spirit, %STR/DEX/INT).
2. **From Nothing** (`Diamond`, `Radius: Small`, `Variant: <Keystone>`):
   Finds the Keystone whose Small radius contains the highest-value unallocated Notables
   using live PoB2 node power, swaps the lowest-value removable leaf nodes for those
   disconnected radius Notables, and verifies live in PoB2.
3. **Controlled Metamorphosis** (`Diamond`, `Radius: Variable` Ring):
   Scans all 8 ring sizes around each allocated Jewel Socket for high-value disconnected
   Notables (accounting for the honest `-10% to all Elemental Resistances` downside), swaps
   removable leaves, and verifies live in PoB2.
"""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from typing import Any

import networkx as nx

from poe2_engine.config import BudgetTier
from poe2_engine.data_extractor import AscendancyInfo, ClassInfo, GameData, GemInfo
from poe2_engine.pob_runtime import EvaluationResult, PoBWorker
from poe2_engine.scoring import BuildScore, normalize_playstyle, score_evaluation


_RADIUS_MAP_CACHE: dict[str, Any] | None = None


def _get_cached_radius_map(worker: PoBWorker) -> dict[str, Any]:
    global _RADIUS_MAP_CACHE
    if _RADIUS_MAP_CACHE is None:
        rm = worker.get_radius_map()
        if rm.get("ok"):
            _RADIUS_MAP_CACHE = rm
        else:
            return {}
    return _RADIUS_MAP_CACHE


@dataclass
class SpatialJewelResult:
    """Result of Endgame spatial radius jewel optimization."""

    spec: dict[str, Any]
    main_nodes: list[int]
    evaluation: EvaluationResult
    score: BuildScore
    improved: bool
    jewel_name: str = ""
    socket_node_id: int | None = None
    summary: str = ""
    elapsed_seconds: float = 0.0


# Legal Endgame mid-to-high rolls for Against the Darkness (Time-Lost Diamond). Patch 1.0 gives it a Small radius.
_ATD_NOTABLE_MODS: list[tuple[str, str]] = [
    ("extra_light", "Notable Passive Skills in Radius also grant Gain 4% of Damage as Extra Lightning Damage"),
    ("extra_cold", "Notable Passive Skills in Radius also grant Gain 4% of Damage as Extra Cold Damage"),
    ("extra_fire", "Notable Passive Skills in Radius also grant Gain 4% of Damage as Extra Fire Damage"),
    ("extra_chaos", "Notable Passive Skills in Radius also grant Gain 4% of Damage as Extra Chaos Damage"),
    ("spirit", "Notable Passive Skills in Radius also grant +8 to Spirit"),
    ("int_pct", "Notable Passive Skills in Radius also grant 3% increased Intelligence"),
    ("str_pct", "Notable Passive Skills in Radius also grant 3% increased Strength"),
    ("dex_pct", "Notable Passive Skills in Radius also grant 3% increased Dexterity"),
]

_CM_RING_LABELS: list[tuple[str, str]] = [
    ("5", "Very Small Ring"),
    ("6", "Small Ring"),
    ("7", "Medium-Small Ring"),
    ("8", "Medium Ring"),
    ("9", "Medium-Large Ring"),
    ("10", "Large Ring"),
    ("11", "Very Large Ring"),
    ("12", "Massive Ring"),
]


def _build_atd_raw(mod1: str, mod2: str) -> str:
    return "\n".join([
        "Rarity: UNIQUE",
        "Against the Darkness",
        "Time-Lost Diamond",
        "LevelReq: 0",
        "Limited to: 1",
        "Radius: Small",
        "Implicits: 0",
        mod1,
        mod2,
    ])


def current_radius(raw: str) -> str:
    """A saved Against the Darkness as patch 1.0 has it. Until rules v3.17 the search used the Large radius of old copies."""
    if "\nAgainst the Darkness\n" not in raw:
        return raw
    return raw.replace("Radius: Large", "Radius: Small").replace("also grant +12 to Spirit", "also grant +8 to Spirit")


def _build_from_nothing_raw(keystone_name: str) -> str:
    return "\n".join([
        "Rarity: UNIQUE",
        "From Nothing",
        "Diamond",
        "LevelReq: 0",
        "Limited to: 1",
        "Radius: Small",
        "Implicits: 0",
        f"Passives in radius of {keystone_name} can be Allocated without being connected to your tree",
        "Corrupted",
    ])


def _build_cm_raw(ring_label: str) -> str:
    return "\n".join([
        "Rarity: UNIQUE",
        "Controlled Metamorphosis",
        "Diamond",
        "LevelReq: 0",
        "Radius: Variable",
        "Implicits: 0",
        f"Only affects Passives in {ring_label}",
        "Passives in Radius can be Allocated without being connected to your tree",
        "-10% to all Elemental Resistances",
    ])


def _removable_low_value_leaves(
    g: nx.Graph,
    root: int,
    main_nodes: list[int],
    node_weights: dict[int, float],
    protected: set[int],
    count: int,
) -> list[int]:
    """Iteratively pick up to `count` lowest-value leaf nodes whose removal preserves connectivity."""
    cur = {root} | set(main_nodes)
    removed: list[int] = []
    for _ in range(count):
        sub = g.subgraph(cur)
        art = set(nx.articulation_points(sub))
        leaves = [
            n for n in cur
            if n != root and n not in protected and n not in art
        ]
        if not leaves:
            break
        leaves.sort(key=lambda n: node_weights.get(n, 0.0))
        drop = leaves[0]
        cur.remove(drop)
        removed.append(drop)
    return removed


def optimize_spatial_radius_jewel(
    worker: PoBWorker,
    game_data: GameData,
    cls: ClassInfo,
    asc: AscendancyInfo,
    main_gem: GemInfo,
    spec: dict[str, Any],
    main_nodes: list[int],
    asc_nodes: list[int],
    base_eval: EvaluationResult,
    tier: BudgetTier,
    estimated_divines: float,
    playstyle: str = "balanced",
    stat_axis: str = "",
    combo_rotation_mult: float = 1.0,
    protected_nodes: set[int] | None = None,
    node_weights: dict[int, float] | None = None,
) -> SpatialJewelResult:
    """Evaluate Endgame spatial radius jewels (`Against the Darkness`, `From Nothing`, `Controlled Metamorphosis`).

    Only runs on Endgame trade builds with >=1 allocated non-ascendancy Jewel Socket.
    Strictly verifies every candidate live in PoB2 and ONLY commits if real `score_evaluation`
    beats the baseline (and preserves resistance/attribute legality).
    """
    t0 = time.perf_counter()
    base_score = score_evaluation(
        base_eval, tier, main_gem, estimated_divines,
        combo_rotation_mult=combo_rotation_mult, playstyle=playstyle,
    )
    if (
        not base_eval.ok
        or not tier.allow_uniques
        or tier.is_ssf
        or tier.rare_tier != "endgame"
    ):
        return SpatialJewelResult(
            spec=spec, main_nodes=list(main_nodes), evaluation=base_eval,
            score=base_score, improved=False,
        )

    rm = _get_cached_radius_map(worker)
    sockets_map: dict[str, dict[str, list[int]]] = rm.get("sockets", {})
    keystones_map: dict[str, dict[str, Any]] = rm.get("keystones", {})
    if not sockets_map:
        return SpatialJewelResult(
            spec=spec, main_nodes=list(main_nodes), evaluation=base_eval,
            score=base_score, improved=False,
        )

    alloc_set = set(main_nodes)
    alloc_sockets = [
        int(sid) for sid in sockets_map
        if int(sid) in alloc_set
        and not game_data.nodes.get(int(sid), {}).get("containJewelSocket")
    ]
    if not alloc_sockets:
        return SpatialJewelResult(
            spec=spec, main_nodes=list(main_nodes), evaluation=base_eval,
            score=base_score, improved=False,
        )

    best_spec = spec
    best_nodes = list(main_nodes)
    best_eval = base_eval
    best_score = base_score
    best_name = ""
    best_sock: int | None = None
    best_summary = ""
    improved = False

    st0 = base_eval.stats
    min_res0 = min(st0.fire_res, st0.cold_res, st0.lightning_res)
    short0 = max(0, st0.req_str - st0.str_val) + max(0, st0.req_dex - st0.dex_val) + max(0, st0.req_int - st0.int_val)

    def _try_candidate(
        cand_spec: dict[str, Any],
        cand_main: list[int],
        j_name: str,
        sock_id: int,
        summary_txt: str,
    ) -> None:
        nonlocal best_spec, best_nodes, best_eval, best_score, best_name, best_sock, best_summary, improved
        ev = worker.evaluate_spec(cand_spec)
        if not ev.ok:
            return
        st1 = ev.stats
        min_res1 = min(st1.fire_res, st1.cold_res, st1.lightning_res)
        short1 = max(0, st1.req_str - st1.str_val) + max(0, st1.req_dex - st1.dex_val) + max(0, st1.req_int - st1.int_val)
        if min_res1 < min(tier.target_min_ele_res, min_res0) - 0.5 or short1 > short0:
            return
        sc = score_evaluation(
            ev, tier, main_gem, estimated_divines,
            combo_rotation_mult=combo_rotation_mult, playstyle=playstyle,
        )
        if sc.overall > best_score.overall + 0.15:
            best_spec = cand_spec
            best_nodes = cand_main
            best_eval = ev
            best_score = sc
            best_name = j_name
            best_sock = sock_id
            best_summary = summary_txt
            improved = True

    # ------------------------------------------------------------------
    # 1. Against the Darkness (Time-Lost Diamond, Radius: Small = '1')
    # ------------------------------------------------------------------
    # Check both already-allocated sockets AND nearby sockets within <=3 hops of the tree
    # (often a 1-2 point detour to a central socket unlocks 5-8 allocated notables inside its radius!)
    prot_base = set(protected_nodes or set()) | {cls.start_node_id}
    atd_socket_cands: list[tuple[int, int, list[int]]] = []  # (notable_count, socket_id, path_nodes_to_add)
    for sid_s, s_radii in sockets_map.items():
        sid = int(sid_s)
        if game_data.nodes.get(sid, {}).get("containJewelSocket"):
            continue
        not_cnt = sum(1 for nid in (s_radii.get("1") or []) if nid in alloc_set)
        if not_cnt < 3:
            continue
        if sid in alloc_set:
            atd_socket_cands.append((not_cnt, sid, []))
        elif sid in game_data.main_graph:
            # Shortest path from currently allocated tree to this socket (<= 3 hops)
            d_local = nx.multi_source_dijkstra_path_length(game_data.main_graph, alloc_set | {cls.start_node_id}, cutoff=3)
            if sid in d_local and d_local[sid] <= 3:
                # Reconstruct short path to socket
                best_p = None
                for src in alloc_set | {cls.start_node_id}:
                    if src in game_data.main_graph:
                        try:
                            p_try = nx.shortest_path(game_data.main_graph, src, sid)
                            if len(p_try) - 1 == d_local[sid]:
                                best_p = [n for n in p_try if n not in alloc_set and n != cls.start_node_id]
                                break
                        except Exception:
                            pass
                if best_p:
                    atd_socket_cands.append((not_cnt, sid, best_p))

    atd_socket_cands.sort(key=lambda x: (x[0] - len(x[2]), x[0]), reverse=True)
    if atd_socket_cands:
        atd_not_cnt, best_atd_sock, sock_add_path = atd_socket_cands[0]
        atd_main_nodes = list(main_nodes)
        can_use_sock = True
        if sock_add_path:
            drops = _removable_low_value_leaves(
                game_data.main_graph, cls.start_node_id, main_nodes, node_weights or {}, prot_base | set(alloc_sockets), len(sock_add_path),
            )
            if len(drops) == len(sock_add_path):
                atd_main_nodes = [n for n in main_nodes if n not in set(drops)] + sock_add_path
            else:
                can_use_sock = False
        if can_use_sock:
            is_minion = "minion" in set(main_gem.tags)
            mod_pairs: list[tuple[str, str, str]] = []
            if is_minion:
                mod_pairs.append(("Spirit + Extra Cold", _ATD_NOTABLE_MODS[4][1], _ATD_NOTABLE_MODS[1][1]))
                mod_pairs.append(("Spirit + %INT", _ATD_NOTABLE_MODS[4][1], _ATD_NOTABLE_MODS[5][1]))
            elif stat_axis == "str_stack":
                mod_pairs.append(("%STR + Extra Cold", _ATD_NOTABLE_MODS[6][1], _ATD_NOTABLE_MODS[1][1]))
            elif stat_axis == "dex_stack":
                mod_pairs.append(("%DEX + Extra Lightning", _ATD_NOTABLE_MODS[7][1], _ATD_NOTABLE_MODS[0][1]))
            elif stat_axis == "int_stack":
                mod_pairs.append(("%INT + Extra Lightning", _ATD_NOTABLE_MODS[5][1], _ATD_NOTABLE_MODS[0][1]))
            else:
                mod_pairs.append(("Extra Lightning + Extra Cold", _ATD_NOTABLE_MODS[0][1], _ATD_NOTABLE_MODS[1][1]))
                mod_pairs.append(("Extra Cold + Extra Chaos", _ATD_NOTABLE_MODS[1][1], _ATD_NOTABLE_MODS[3][1]))

            for lbl, m1, m2 in mod_pairs[:2]:
                cs = copy.deepcopy(spec)
                cs["nodes"] = list(dict.fromkeys([*atd_main_nodes, *asc_nodes]))
                cs["uniqueJewel"] = _build_atd_raw(m1, m2)
                cs["uniqueJewelSocketNodeId"] = best_atd_sock
                _try_candidate(
                    cs, atd_main_nodes, "Against the Darkness", best_atd_sock,
                    f"Against the Darkness ({lbl}) at socket {best_atd_sock} covering {atd_not_cnt} allocated notables",
                )

    # ------------------------------------------------------------------
    # 2. From Nothing (Diamond, Small radius = '1' around top Keystone)
    # ------------------------------------------------------------------
    if node_weights:
        prot = set(protected_nodes or set()) | {cls.start_node_id} | set(alloc_sockets)
        ks_cands: list[tuple[float, str, list[int]]] = []
        for ks_name, kinfo in keystones_map.items():
            small_nots = [
                int(nid) for nid in (kinfo.get("radii", {}).get("1") or [])
                if int(nid) not in alloc_set and node_weights.get(int(nid), 0.0) > 0.025
            ]
            if len(small_nots) >= 2:
                small_nots.sort(key=lambda n: node_weights.get(n, 0.0), reverse=True)
                pick = small_nots[:4]
                ks_cands.append((sum(node_weights.get(n, 0.0) for n in pick), ks_name, pick))
        ks_cands.sort(key=lambda x: x[0], reverse=True)
        for _tot, ks_name, leap_nots in ks_cands[:2]:
            drops = _removable_low_value_leaves(
                game_data.main_graph, cls.start_node_id, main_nodes, node_weights, prot, len(leap_nots),
            )
            if len(drops) != len(leap_nots):
                continue
            cand_main = [n for n in main_nodes if n not in set(drops)] + leap_nots
            cs = copy.deepcopy(spec)
            cs["nodes"] = list(dict.fromkeys([*cand_main, *asc_nodes]))
            cs["uniqueJewel"] = _build_from_nothing_raw(ks_name)
            cs["uniqueJewelSocketNodeId"] = alloc_sockets[0]
            _try_candidate(
                cs, cand_main, f"From Nothing ({ks_name})", alloc_sockets[0],
                f"From Nothing ({ks_name}) leaping to {len(leap_nots)} high-power notables",
            )

        # ------------------------------------------------------------------
        # 3. Controlled Metamorphosis (Variable Ring around allocated socket)
        # ------------------------------------------------------------------
        cm_cands: list[tuple[float, int, str, list[int]]] = []
        for sid in alloc_sockets:
            s_radii = sockets_map.get(str(sid), {})
            for r_idx, r_lbl in _CM_RING_LABELS:
                ring_nots = [
                    int(nid) for nid in (s_radii.get(r_idx) or [])
                    if int(nid) not in alloc_set and node_weights.get(int(nid), 0.0) > 0.028
                ]
                if len(ring_nots) >= 2:
                    ring_nots.sort(key=lambda n: node_weights.get(n, 0.0), reverse=True)
                    pick = ring_nots[:4]
                    cm_cands.append((sum(node_weights.get(n, 0.0) for n in pick), sid, r_lbl, pick))
        cm_cands.sort(key=lambda x: x[0], reverse=True)
        if cm_cands:
            _tot, sid, r_lbl, leap_nots = cm_cands[0]
            drops = _removable_low_value_leaves(
                game_data.main_graph, cls.start_node_id, main_nodes, node_weights, prot, len(leap_nots),
            )
            if len(drops) == len(leap_nots):
                cand_main = [n for n in main_nodes if n not in set(drops)] + leap_nots
                cs = copy.deepcopy(spec)
                cs["nodes"] = list(dict.fromkeys([*cand_main, *asc_nodes]))
                cs["uniqueJewel"] = _build_cm_raw(r_lbl)
                cs["uniqueJewelSocketNodeId"] = sid
                _try_candidate(
                    cs, cand_main, f"Controlled Metamorphosis ({r_lbl})", sid,
                    f"Controlled Metamorphosis ({r_lbl}) at socket {sid} leaping to {len(leap_nots)} notables",
                )

    return SpatialJewelResult(
        spec=best_spec,
        main_nodes=best_nodes,
        evaluation=best_eval,
        score=best_score,
        improved=improved,
        jewel_name=best_name,
        socket_node_id=best_sock,
        summary=best_summary,
        elapsed_seconds=round(time.perf_counter() - t0, 3),
    )
