"""Local Browser Web GUI for the Path of Exile 2 Build Engine (Starlette + Uvicorn + SSE).

Runs 100% locally on 127.0.0.1 with zero Windows code-signing / SmartScreen issues,
zero Node/npm build pipeline, and real-time Server-Sent Events (SSE) streaming as PoB2
workers forge, evolve, and rank builds live.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Route

from poe2_engine.audit import audit_reference_pob, run_engine_mechanical_audit, scan_patch_special_cases
from poe2_engine.combo_discovery import discover_combos, load_discovered_combos
from poe2_engine.config import BUDGET_TIERS, CACHE_DIR, HONEST_BOSS_CONFIG, OUTPUT_DIR
from poe2_engine.data_extractor import GameData, load_game_data
from poe2_engine.economy import fetch_economy_snapshot, load_economy_snapshot
from poe2_engine.leveling import (
    default_poe2_build_planner_dir,
    save_leveling_report,
    solve_leveling_progression,
)
from poe2_engine.optimizer import (
    _solve_exact_minion_count,
    infer_earned_config,
    is_viable_main_skill,
)
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import encode_pob_code, load_xml_or_code
from poe2_engine.scoring import PLAYSTYLE_INFO, normalize_playstyle
from poe2_engine.setup_helper import bootstrap_pob2, get_engine_status
from poe2_engine.sim import simulate_build_suite
from poe2_engine.site_exporter import _reconstruct_spec_and_gear
from poe2_engine.synergy import extract_ascendancy_granted_skills, get_synergy_graph
from poe2_engine.trainer import (
    ArchiveEntry,
    MAPElitesArchive,
    _resolve_tier_with_level,
    archive_path_for_budget,
    fit_off_attribute_gem_levels,
    query_multi_category_elites,
    resolve_budget_list,
    resolve_goal_list,
    resolve_totem_limit,
    set_main_skill_count,
    solve_companion_minion_army_count,
    sync_main_skill_stat_set,
    train_on_simulator,
)
from poe2_engine.tree_optimizer import repair_attribute_choices
from poe2_engine.uniques import rebalance_spec_for_uniques


STATIC_DIR = Path(__file__).resolve().parent / "static"


class _LiveRunHub:
    """Thread-safe hub managing active training runs and broadcasting live SSE events."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[str]]] = []
        self._thread: threading.Thread | None = None
        self._cancel_event: threading.Event | None = None
        self.running: bool = False
        self.run_meta: dict[str, Any] = {}
        self.recent_feed: list[dict[str, Any]] = []
        self.curve: list[dict[str, Any]] = []
        self.last_snapshot: dict[str, Any] = {}

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=256)
        with self._lock:
            self._subscribers.append((loop, q))
        return q

    def unsubscribe(self, q: asyncio.Queue[str]) -> None:
        with self._lock:
            self._subscribers = [(lp, qq) for lp, qq in self._subscribers if qq is not q]

    def broadcast(self, event_name: str, payload: dict[str, Any]) -> None:
        msg = f"event: {event_name}\ndata: {json.dumps(payload)}\n\n"
        with self._lock:
            subs = list(self._subscribers)
        for loop, q in subs:
            def _put(queue: asyncio.Queue[str] = q, data: str = msg) -> None:
                try:
                    if queue.full():
                        queue.get_nowait()
                    queue.put_nowait(data)
                except Exception:
                    pass
            try:
                loop.call_soon_threadsafe(_put)
            except Exception:
                pass

    def stop(self) -> bool:
        with self._lock:
            if not self.running or self._cancel_event is None:
                return False
            self._cancel_event.set()
            return True

    def start_run(self, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self.running:
                return {"ok": False, "error": "A training or polish run is already active. Stop it first or wait for it to finish."}
            self.running = True
            self._cancel_event = threading.Event()
            self.recent_feed = []
            self.curve = []
            self.last_snapshot = {}
            self.run_meta = dict(params, started_at=time.time())
            cancel_ev = self._cancel_event

        def _worker() -> None:
            t0 = time.perf_counter()
            try:
                gd = load_game_data(CACHE_DIR, auto_extract=True)
                econ = load_economy_snapshot(allow_network=False)
                budget_name = str(params.get("budget", "endgame"))
                episodes = max(1, min(5000, int(params.get("episodes", 500))))
                iterations = max(5, min(100, int(params.get("iterations", 40))))
                workers = max(1, min(32, int(params.get("workers", min(16, max(1, (os.cpu_count() or 4) // 2))))))
                class_filter = params.get("class_name") or None
                asc_filter = params.get("ascendancy") or None
                skill_filter = params.get("skill") or None
                one_button = bool(params.get("one_button", False))
                playstyle = normalize_playstyle(params.get("playstyle", "balanced"))
                raw_lvl = params.get("char_level")
                char_level_override = max(50, min(100, int(raw_lvl))) if raw_lvl not in (None, "", 0) else None
                strict_single_hit = bool(params.get("strict_single_hit", False))
                use_discovered_combos = bool(params.get("use_discovered_combos", True))
                reset = bool(params.get("reset", False))
                mode = "from_zero" if params.get("mode") == "from_zero" else "seeded"
                all_skills = bool(params.get("all_skills", True))
                kind = str(params.get("kind", "discover"))

                self.broadcast("run_started", {
                    "kind": kind,
                    "budget": budget_name,
                    "episodes": episodes,
                    "iterations": iterations,
                    "workers": workers,
                    "one_button": one_button,
                    "playstyle": playstyle,
                    "char_level": char_level_override,
                    "class_name": class_filter,
                    "ascendancy": asc_filter,
                    "skill": skill_filter,
                    "use_discovered_combos": use_discovered_combos,
                    "reset": reset,
                })

                prev_ranks_unique: dict[str, int] = {}
                prev_leader_fit = -1e9
                new_records = 0

                def _serialize_entry(e: ArchiveEntry) -> dict[str, Any]:
                    return {
                        "archetype_key": e.archetype_key,
                        "class_name": e.class_name,
                        "ascendancy_name": e.ascendancy_name,
                        "main_skill": e.main_skill,
                        "budget_tier": e.budget_tier,
                        "combo_partner": e.combo_partner,
                        "combo_mechanic": e.combo_mechanic,
                        "one_button": e.one_button,
                        "playstyle": e.playstyle,
                        "character_level": e.character_level,
                        "fitness": round(e.fitness, 1),
                        "dps": round(e.effective_dps, 0),
                        "ehp": round(e.total_ehp, 0),
                        "boss_kill_pct": round(e.pinnacle_kill_rate * 100.0, 0),
                        "boss_ttk": round(e.pinnacle_ttk, 1),
                        "maps_per_hour": round(e.maps_per_hour, 1),
                        "mana_pct": round(e.mana_uptime * 100.0, 0),
                        "deflect_pct": round(e.deflect_chance, 0),
                        "defense_profile": e.defense_profile,
                        "offense_profile": e.offense_profile,
                        "stat_axis": str(getattr(e, "stat_axis", "") or ""),
                        "discovered_combo": dict(e.discovered_combo) if getattr(e, "discovered_combo", None) else None,
                        "clear_skill": e.clear_skill,
                        "supports": list(e.supports),
                        "spirit_gems": list(e.spirit_gems),
                        "keystones": list(e.keystones),
                        "uniques": [u.get("name", "") for u in e.equipped_uniques],
                        "cell": e.behavior_cell,
                        "divines": round(e.estimated_divines, 1),
                        "ws_split": bool(e.weapon_set2_nodes),
                    }

                def _on_episode(
                    done: int,
                    total: int,
                    entry: ArchiveEntry,
                    improved_cell: bool,
                    improved_arch: bool,
                    archive: MAPElitesArchive,
                ) -> None:
                    nonlocal prev_ranks_unique, prev_leader_fit, new_records
                    elapsed = max(0.1, time.perf_counter() - t0)
                    eps_sec = done / elapsed
                    eta_s = max(0.0, (total - done) / max(0.05, eps_sec))

                    # Filter pool if focused run so live leaderboard matches user's scope
                    pool = [e for e in archive.archetypes.values() if e.budget_tier == budget_name]
                    if class_filter:
                        pool = [e for e in pool if e.class_name.lower() == class_filter.strip().lower()]
                    if asc_filter:
                        pool = [e for e in pool if e.ascendancy_name.lower() == asc_filter.strip().lower()]
                    if skill_filter:
                        pool = [e for e in pool if e.main_skill.lower() == skill_filter.strip().lower()]
                    pool.sort(key=lambda x: (x.fitness, x.effective_dps), reverse=True)

                    top_raw = [_serialize_entry(e) for e in pool[:12]]
                    top_unique: list[dict[str, Any]] = []
                    seen_sk: set[str] = set()
                    for e in pool:
                        if e.main_skill in seen_sk:
                            continue
                        seen_sk.add(e.main_skill)
                        row = _serialize_entry(e)
                        new_r = len(top_unique) + 1
                        old_r = prev_ranks_unique.get(e.main_skill)
                        row["rank"] = new_r
                        row["rank_delta"] = (old_r - new_r) if old_r is not None else 0
                        row["is_just_updated"] = (e.archetype_key == entry.archetype_key and improved_arch)
                        top_unique.append(row)
                        if len(top_unique) >= 12:
                            break

                    prev_ranks_unique = {r["main_skill"]: r["rank"] for r in top_unique}

                    leader_fit = top_unique[0]["fitness"] if top_unique else 0.0
                    is_new_leader = improved_arch and entry.fitness >= leader_fit - 1e-6 and entry.fitness > prev_leader_fit + 0.05
                    if leader_fit > prev_leader_fit:
                        prev_leader_fit = leader_fit
                    if improved_arch:
                        new_records += 1

                    top10_avg = round(
                        sum(r["fitness"] for r in top_unique[:10]) / max(1, min(10, len(top_unique))),
                        2,
                    )
                    cells_map = {
                        cell_key: {
                            "asc": ce.ascendancy_name,
                            "skill": ce.main_skill,
                            "fitness": round(ce.fitness, 1),
                            "dps": round(ce.effective_dps, 0),
                        }
                        for cell_key, ce in archive.cells.items()
                    }

                    feed_item = {
                        "ep": done,
                        "total": total,
                        "entry": _serialize_entry(entry),
                        "improved_arch": improved_arch,
                        "improved_cell": improved_cell,
                        "is_new_leader": is_new_leader,
                        "ts": round(elapsed, 1),
                    }
                    curve_pt = {
                        "ep": done,
                        "ep_fit": round(entry.fitness, 1),
                        "best_fit": round(leader_fit, 1),
                        "top10_avg": top10_avg,
                    }

                    with self._lock:
                        self.recent_feed.insert(0, feed_item)
                        self.recent_feed = self.recent_feed[:40]
                        self.curve.append(curve_pt)
                        if len(self.curve) > 500:
                            self.curve = self.curve[-500:]
                        snap = {
                            "running": True,
                            "ep": done,
                            "total": total,
                            "elapsed_s": round(elapsed, 1),
                            "eps_per_sec": round(eps_sec, 2),
                            "eta_s": round(eta_s, 0),
                            "workers": workers,
                            "total_archive_episodes": archive.total_episodes,
                            "archetypes_explored": len(archive.archetypes),
                            "cells_filled": len(archive.cells),
                            "new_records": new_records,
                            "latest": feed_item,
                            "curve_point": curve_pt,
                            "top_unique": top_unique,
                            "top_raw": top_raw,
                            "cells": cells_map,
                            "meta": self.run_meta,
                            "tournament": archive.tournament_status,
                        }
                        self.last_snapshot = snap

                    self.broadcast("episode", snap)

                summary = train_on_simulator(
                    game_data=gd,
                    economy=econ,
                    episodes=episodes,
                    budget_name=budget_name,
                    top_n=10,
                    tree_iterations=iterations,
                    mode=mode,
                    class_filter=class_filter,
                    ascendancy_filter=asc_filter,
                    skill_filter=skill_filter,
                    all_skills=all_skills,
                    reset_archive=reset,
                    workers=workers,
                    enable_uniques=budget_name != "ssf",
                    enable_weapon_sets=True,
                    enable_crossover=True,
                    strict_single_hit=strict_single_hit,
                    one_button=one_button,
                    playstyle=playstyle,
                    char_level_override=char_level_override,
                    episode_cb=_on_episode,
                    cancel_event=cancel_ev,
                    use_discovered_combos=use_discovered_combos,
                )
                was_cancelled = cancel_ev.is_set()
                done_payload = {
                    "ok": True,
                    "cancelled": was_cancelled,
                    "episodes_run": summary.episodes_run,
                    "total_archive_episodes": summary.total_archive_episodes,
                    "archetypes_explored": summary.archetypes_explored,
                    "cells_filled": summary.cells_filled,
                    "elapsed_seconds": summary.elapsed_seconds,
                    "export_dir": str(summary.export_dir) if summary.export_dir else None,
                    "tournament": summary.tournament_status,
                }
                self.broadcast("run_stopped" if was_cancelled else "run_completed", done_payload)
            except Exception as exc:
                import sys
                import traceback

                err_msg = f"{type(exc).__name__}: {exc}"
                print(f"[poe2-engine web_ui] Training run error: {err_msg}", file=sys.stderr, flush=True)
                traceback.print_exc(file=sys.stderr)
                with self._lock:
                    if self.last_snapshot is not None:
                        self.last_snapshot["error"] = err_msg
                self.broadcast("run_error", {"ok": False, "error": err_msg})
            finally:
                with self._lock:
                    self.running = False
                    if self.last_snapshot:
                        self.last_snapshot["running"] = False

        t = threading.Thread(target=_worker, daemon=True)
        with self._lock:
            self._thread = t
        t.start()
        return {"ok": True, "status": "started", "meta": self.run_meta}


_HUB = _LiveRunHub()
_GD_CACHE: GameData | None = None
_GD_LOCK = threading.Lock()


def _get_gd(force_reload: bool = False) -> GameData:
    global _GD_CACHE
    with _GD_LOCK:
        if _GD_CACHE is None or force_reload:
            _GD_CACHE = load_game_data(CACHE_DIR, auto_extract=True)
        return _GD_CACHE


# ---------------------------------------------------------------------------
# API Endpoints
# ---------------------------------------------------------------------------


async def index_page(request: Request) -> HTMLResponse:
    html_path = STATIC_DIR / "index.html"
    return HTMLResponse(html_path.read_text(encoding="utf-8"))


async def api_bootstrap(request: Request) -> JSONResponse:
    gd = await asyncio.to_thread(_get_gd)
    status = await asyncio.to_thread(get_engine_status, CACHE_DIR)
    classes = [
        {
            "name": c.name,
            "ascendancies": [a.name for a in c.ascendancies],
        }
        for c in sorted(gd.classes.values(), key=lambda x: x.name)
    ]
    granted = extract_ascendancy_granted_skills(gd)
    viable_skills = sorted(
        {g.name for g in gd.active_gems if is_viable_main_skill(g)}
        | {sn for _, sn in granted.keys() if sn in gd.gems_by_name and is_viable_main_skill(gd.gems_by_name[sn], granted=True)}
    )
    discovered = await asyncio.to_thread(load_discovered_combos, CACHE_DIR)
    cores = os.cpu_count() or 4
    with _HUB._lock:
        live_state = {
            "running": _HUB.running,
            "meta": _HUB.run_meta,
            "snapshot": _HUB.last_snapshot,
            "feed": _HUB.recent_feed[:25],
            "curve": _HUB.curve[-250:],
        }
    return JSONResponse({
        "ok": True,
        "status": status,
        "cpu_cores": cores,
        "default_workers": min(16, max(1, cores // 2)),
        "discovered_combos_count": len(discovered),
        "budgets": [
            {
                "key": k,
                "label": t.name,
                "max_divines": t.max_divines,
                "level": t.character_level,
                "allow_uniques": t.allow_uniques,
                "max_uniques": t.max_uniques,
            }
            for k, t in BUDGET_TIERS.items()
            if k != "super_budget"
        ],
        "goals": ["all_rounder", "bossing", "mapping", "tank", "value", "dps"],
        "playstyles": PLAYSTYLE_INFO,
        "classes": classes,
        "skills": viable_skills,
        "live": live_state,
    })


async def api_leaderboard(request: Request) -> JSONResponse:
    q = request.query_params
    budgets_raw = q.get("budgets", "endgame")
    goals_raw = q.get("goals", "all_rounder")
    match_mode = q.get("match", "all")
    top_n = max(1, min(100, int(q.get("top", "20"))))
    unique_skills = q.get("unique_skills", "true").lower() in ("1", "true", "yes")
    one_button = q.get("one_button", "false").lower() in ("1", "true", "yes")
    combos_only = q.get("combos_only", "false").lower() in ("1", "true", "yes")
    playstyle_raw = q.get("playstyle", "balanced")
    class_name = q.get("class_name") or None
    ascendancy = q.get("ascendancy") or None
    skill = q.get("skill") or None

    try:
        b_list = resolve_budget_list(budgets_raw)
        g_list = resolve_goal_list(goals_raw)
        playstyle = normalize_playstyle(playstyle_raw)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    has_dedicated_archive = (
        playstyle == "balanced"
        or any(archive_path_for_budget(b, CACHE_DIR, one_button=one_button, playstyle=playstyle).exists() for b in b_list)
    )

    matches = await asyncio.to_thread(
        query_multi_category_elites,
        b_list,
        g_list,
        max(top_n, 2000) if combos_only else top_n,
        match_mode if match_mode in ("all", "any") else "all",
        class_name,
        ascendancy,
        skill,
        True,
        unique_skills,
        one_button,
        playstyle,
        CACHE_DIR,
    )
    if combos_only:
        matches = [m for m in matches if getattr(m.primary_entry, "discovered_combo", None)][:top_n]
    rows: list[dict[str, Any]] = []
    for idx, m in enumerate(matches, start=1):
        e = m.primary_entry
        rows.append({
            "rank": idx if combos_only else m.rank,
            "archetype_key": m.archetype_key,
            "class_name": m.class_name,
            "ascendancy_name": m.ascendancy_name,
            "main_skill": m.main_skill,
            "combined_score": round(m.combined_score, 1),
            "budgets_matched": m.budgets_matched,
            "budget_tier": e.budget_tier,
            "dps": round(e.effective_dps, 0),
            "ehp": round(e.total_ehp, 0),
            "boss_kill_pct": round(e.pinnacle_kill_rate * 100.0, 0),
            "boss_ttk": round(e.pinnacle_ttk, 1),
            "maps_per_hour": round(e.maps_per_hour, 1),
            "mana_pct": round(e.mana_uptime * 100.0, 0),
            "deflect_pct": round(e.deflect_chance, 0),
            "divines": round(e.estimated_divines, 1),
            "defense_profile": e.defense_profile,
            "offense_profile": e.offense_profile,
            "stat_axis": str(getattr(e, "stat_axis", "") or ""),
            "discovered_combo": dict(e.discovered_combo) if getattr(e, "discovered_combo", None) else None,
            "clear_skill": e.clear_skill,
            "supports": list(e.supports),
            "spirit_gems": list(e.spirit_gems),
            "keystones": list(e.keystones),
            "uniques": [u.get("name", "") for u in e.equipped_uniques],
            "anoint": e.anoint_notable,
            "combo_partner": e.combo_partner,
            "combo_mechanic": e.combo_mechanic,
            "one_button": e.one_button,
            "playstyle": e.playstyle,
            "character_level": e.character_level or BUDGET_TIERS.get(e.budget_tier, BUDGET_TIERS["endgame"]).character_level,
            "cell": e.behavior_cell,
            "ws_split": f"{len(e.weapon_set1_nodes)}/{len(e.weapon_set2_nodes)}" if e.weapon_set2_nodes else "Unified",
            "per_tier": {
                b: {
                    "dps": round(m.entries_by_tier[b].effective_dps, 0),
                    "maps_per_hour": round(m.entries_by_tier[b].maps_per_hour, 1),
                    "score": round(m.per_tier_scores.get(b, 0.0), 1),
                }
                for b in m.budgets_matched
            },
        })
    return JSONResponse({
        "ok": True,
        "count": len(rows),
        "playstyle": playstyle,
        "preview_rerank": bool(playstyle != "balanced" and not has_dedicated_archive),
        "builds": rows,
    })


async def api_combos(request: Request) -> JSONResponse:
    q = request.query_params
    skill_filter = q.get("skill") or None
    gd = await asyncio.to_thread(_get_gd)
    sg = get_synergy_graph(gd)
    pairs = sg.list_combos(skill_filter=skill_filter, limit=120)
    granted = extract_ascendancy_granted_skills(gd)
    return JSONResponse({
        "ok": True,
        "tree_version": gd.tree_version,
        "combos": [
            {
                "main_skill": p.main_skill,
                "partner_skill": p.partner_skill,
                "mechanic": p.mechanic,
                "role": p.role,
                "co_dps": p.include_partner_in_full_dps,
                "rotation_mult": p.rotation_dps_mult,
                "earned_config": dict(p.earned_config),
            }
            for p in pairs
        ],
        "ascendancy_skills": [
            {"ascendancy": aname, "skill": sname, "node_id": nid}
            for (aname, sname), nid in sorted(granted.items())
        ],
    })


async def api_events(request: Request) -> StreamingResponse:
    loop = asyncio.get_running_loop()
    queue = _HUB.subscribe(loop)

    async def _gen():
        try:
            with _HUB._lock:
                init_payload = {
                    "running": _HUB.running,
                    "meta": _HUB.run_meta,
                    "snapshot": _HUB.last_snapshot,
                    "feed": _HUB.recent_feed[:25],
                    "curve": _HUB.curve[-250:],
                }
            yield f"event: hello\ndata: {json.dumps(init_payload)}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield msg
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            _HUB.unsubscribe(queue)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


async def api_train_start(request: Request) -> JSONResponse:
    body = await request.json()
    res = _HUB.start_run(dict(body or {}))
    return JSONResponse(res, status_code=200 if res.get("ok") else 409)


async def api_train_stop(request: Request) -> JSONResponse:
    stopped = _HUB.stop()
    return JSONResponse({"ok": True, "stopping": stopped})


async def api_build_pob(request: Request) -> JSONResponse:
    body = await request.json()
    budget = str(body.get("budget", "endgame"))
    asc_name = str(body.get("ascendancy", ""))
    skill_name = str(body.get("skill", ""))
    one_button = bool(body.get("one_button", False))
    playstyle = normalize_playstyle(body.get("playstyle", "balanced"))

    def _export_one() -> dict[str, Any]:
        gd = _get_gd()
        econ = load_economy_snapshot(allow_network=False)
        ap = archive_path_for_budget(budget, CACHE_DIR, one_button=one_button, playstyle=playstyle)
        if not ap.exists() and playstyle != "balanced":
            ap = archive_path_for_budget(budget, CACHE_DIR, one_button=one_button, playstyle="balanced")
        if not ap.exists() and one_button:
            ap = archive_path_for_budget(budget, CACHE_DIR, one_button=False, playstyle=playstyle)
        if not ap.exists():
            ap = archive_path_for_budget(budget, CACHE_DIR, one_button=False, playstyle="balanced")
        if not ap.exists():
            return {"ok": False, "error": f"No trained archive found for '{budget}'."}
        arch = MAPElitesArchive(path=ap)
        entry = next(
            (
                e
                for e in arch.archetypes.values()
                if e.ascendancy_name.lower() == asc_name.lower() and e.main_skill.lower() == skill_name.lower()
            ),
            None,
        )
        if entry is None:
            return {"ok": False, "error": f"Build '{asc_name} — {skill_name}' not found in '{budget}' archive."}
        tier_cfg = _resolve_tier_with_level(
            BUDGET_TIERS.get(budget, BUDGET_TIERS["endgame"]),
            entry.character_level or None,
        )
        cls = gd.find_class(entry.class_id)
        asc = gd.find_ascendancy(cls, entry.ascendancy_name)
        gem = gd.find_gem(entry.main_skill)
        sup_gems = [gd.gems_by_name[n] for n in entry.supports if n in gd.gems_by_name]
        sp_gems = [gd.gems_by_name[n] for n in entry.spirit_gems if n in gd.gems_by_name]
        is_1b = bool(one_button or entry.one_button)
        combo_pair = get_synergy_graph(gd).resolve_combo_partner(gem, one_button=is_1b)
        init_spirit = 150 if tier_cfg.rare_tier in ("super_budget", "ssf", "starter") else 190
        spec, gear, _rs, _gs = _reconstruct_spec_and_gear(
            gd, econ, entry, budget, is_1b,
            eval_stats=None, include_exports=False, max_spirit=init_spirit,
        )
        all_nodes = list(dict.fromkeys([*entry.main_nodes, *entry.weapon_set2_nodes, *entry.ascendancy_nodes]))
        mc = int(spec["skills"][0]["gems"][0].get("count", 1)) if spec.get("skills") and spec["skills"][0].get("gems") else 1
        w = PoBWorker()
        try:
            ev1 = w.evaluate_spec(spec)
            if gear.equipped_uniques and ev1.ok:
                u_slots = {str(u.get("slot", "")) for u in gear.equipped_uniques}
                spec, ev1 = rebalance_spec_for_uniques(w, spec, ev1, u_slots, tier_cfg.target_min_ele_res)
                gear.items = list(spec.get("items") or gear.items)

            if ev1.ok and ev1.stats.spirit > 0:
                live_spirit = int(round(ev1.stats.spirit))
                if live_spirit != init_spirit:
                    spec_sp, _g_sp, _rs_sp, _gs_sp = _reconstruct_spec_and_gear(
                        gd, econ, entry, budget, is_1b,
                        eval_stats=ev1.stats, include_exports=False, max_spirit=live_spirit,
                    )
                    old_lbls = [str(g.get("label", "")) for g in spec.get("skills", [])]
                    new_lbls = [str(g.get("label", "")) for g in spec_sp.get("skills", [])]
                    if new_lbls != old_lbls:
                        spec["skills"] = spec_sp["skills"]
                        ev_sp = w.evaluate_spec(spec)
                        if ev_sp.ok:
                            ev1 = ev_sp

            if ev1.ok:
                if "totem" in gem.tags:
                    tot_lim = resolve_totem_limit(gd, gem, ev1.stats, all_nodes, sp_gems, spec.get("skills", [])[1:])
                    if tot_lim != mc and spec.get("skills") and spec["skills"][0].get("gems"):
                        mc = tot_lim
                        set_main_skill_count(spec, mc, game_data=gd)
                        ev_tot = w.evaluate_spec(spec)
                        if ev_tot.ok:
                            ev1 = ev_tot
                if "minion" in gem.tags and gem.spirit_cost > 0:
                    mc = _solve_exact_minion_count(w, spec)
                    set_main_skill_count(spec, mc, game_data=gd)
                    ev_min = w.evaluate_spec(spec)
                    if ev_min.ok:
                        ev1 = ev_min
                elif "minion" in gem.tags and gem.spirit_cost == 0:
                    _army_cnt, ev_army = solve_companion_minion_army_count(w, spec)
                    if ev_army is not None and ev_army.ok:
                        ev1 = ev_army

            if ev1.ok:
                ws_map_p1 = spec.get("weaponSets") or None
                rep_attr, rep_ev = repair_attribute_choices(
                    w, gd, cls, asc, gem, list(entry.main_nodes), list(entry.ascendancy_nodes),
                    current_choices=spec.get("attributeChoices"), eval_result=ev1,
                    weapon_sets=ws_map_p1, active_weapon_set=1,
                    stat_axis=str(getattr(entry, "stat_axis", "") or ""),
                )
                if rep_ev.ok:
                    spec["attributeChoices"] = rep_attr
                    ev1 = rep_ev
                spec, ev1, _ = fit_off_attribute_gem_levels(w, gd, spec, ev1)

            spec["config"] = infer_earned_config(
                HONEST_BOSS_CONFIG,
                gem,
                sp_gems,
                spec.get("skills", [])[1:],
                eval_stats=ev1.stats if ev1.ok else None,
                main_count=mc,
                one_button=is_1b,
                combo_pair=combo_pair,
                supports=sup_gems,
                gear=gear,
            )
            sync_main_skill_stat_set(spec, gem, gear.offense_profile, game_data=gd)
            spec["includeExports"] = True
            ev = w.evaluate_spec(spec)
        finally:
            w.close()
        if not ev.ok or not ev.pob_xml:
            return {"ok": False, "error": ev.error or "Failed to generate PoB2 XML."}
        return {
            "ok": True,
            "pob_code": encode_pob_code(ev.pob_xml),
            "dps": round(ev.stats.effective_dps, 0),
            "ehp": round(ev.stats.total_ehp, 0),
            "has_build_json": bool(ev.poe2_build_json),
        }

    res = await asyncio.to_thread(_export_one)
    return JSONResponse(res, status_code=200 if res.get("ok") else 400)


async def api_generate_guide(request: Request) -> JSONResponse:
    body = await request.json()
    budget = str(body.get("budget", "endgame"))
    asc_name = str(body.get("ascendancy", ""))
    skill_name = str(body.get("skill", ""))
    one_button = bool(body.get("one_button", False))
    playstyle = normalize_playstyle(body.get("playstyle", "balanced"))
    install_poe2 = bool(body.get("install_poe2", False))
    iterations = max(2, min(20, int(body.get("iterations", 6))))

    def _run_guide() -> dict[str, Any]:
        gd = _get_gd()
        econ = load_economy_snapshot(allow_network=False)
        ap = archive_path_for_budget(budget, CACHE_DIR, one_button=one_button, playstyle=playstyle)
        if not ap.exists() and playstyle != "balanced":
            ap = archive_path_for_budget(budget, CACHE_DIR, one_button=one_button, playstyle="balanced")
        if not ap.exists() and one_button:
            ap = archive_path_for_budget(budget, CACHE_DIR, one_button=False, playstyle="balanced")
        endgame_entry = None
        if ap.exists():
            arch = MAPElitesArchive(path=ap)
            endgame_entry = next(
                (
                    e
                    for e in arch.archetypes.values()
                    if e.ascendancy_name.lower() == asc_name.lower() and e.main_skill.lower() == skill_name.lower()
                ),
                None,
            )
        if endgame_entry is not None:
            eff_cls = endgame_entry.class_name
            eff_asc = endgame_entry.ascendancy_name
            eff_sk = endgame_entry.main_skill
        else:
            eff_asc = asc_name
            eff_sk = skill_name
            eff_cls = next(
                (c.name for c in gd.classes.values() if any(a.name.lower() == eff_asc.lower() for a in c.ascendancies)),
                "",
            )
            if not eff_cls:
                return {"ok": False, "error": f"Unknown ascendancy '{eff_asc}'."}
        cps = solve_leveling_progression(
            game_data=gd, economy=econ, class_name=eff_cls, ascendancy_name=eff_asc,
            target_skill_name=eff_sk, tree_iterations=iterations,
            endgame_entry=endgame_entry, budget_name=budget, one_button=one_button,
        )
        out_dir = save_leveling_report(
            eff_cls, eff_asc, eff_sk, cps, out_dir=OUTPUT_DIR,
            tree_version=gd.tree_version, install_to_poe2=install_poe2,
        )
        code_path = out_dir / "unified_leveling_guide.pob.txt"
        return {
            "ok": True,
            "output_dir": str(out_dir),
            "installed_to": str(default_poe2_build_planner_dir()) if install_poe2 else None,
            "unified_pob_code": code_path.read_text(encoding="utf-8").strip() if code_path.exists() else "",
            "stages": [
                {
                    "stage": i,
                    "level": r.checkpoint.level,
                    "label": r.checkpoint.label,
                    "skill": r.active_gem.name,
                    "supports": [g.name for g in r.support_gems],
                    "passives": len(r.main_nodes),
                    "respecs": r.respecced_nodes,
                    "dps": round(r.evaluation.stats.effective_dps, 0),
                    "ehp": round(r.evaluation.stats.total_ehp, 0),
                }
                for i, r in enumerate(cps, start=1)
            ],
        }

    res = await asyncio.to_thread(_run_guide)
    return JSONResponse(res, status_code=200 if res.get("ok") else 400)


async def api_pob_simulate(request: Request) -> JSONResponse:
    body = await request.json()
    source = str(body.get("source", "")).strip()
    playstyle = normalize_playstyle(body.get("playstyle", "balanced"))
    if not source:
        return JSONResponse({"ok": False, "error": "Paste a PoB2 share code or XML first."}, status_code=400)

    def _sim() -> dict[str, Any]:
        gd = _get_gd()
        xml_text = load_xml_or_code(source)
        w = PoBWorker()
        try:
            ev = w.evaluate_xml(xml_text)
        finally:
            w.close()
        if not ev.ok:
            return {"ok": False, "error": ev.error}
        gem = gd.gems_by_name.get(ev.main_skill_name)
        rep = simulate_build_suite(ev, main_gem=gem, boss_runs=10, map_runs=6, playstyle=playstyle)
        return {
            "ok": True,
            "class_name": ev.class_name,
            "ascendancy_name": ev.ascendancy_name,
            "main_skill_name": ev.main_skill_name,
            "stats": {
                "dps": round(ev.stats.effective_dps, 0),
                "ehp": round(ev.stats.total_ehp, 0),
                "life": round(ev.stats.life, 0),
                "es": round(ev.stats.energy_shield, 0),
                "phys_max_hit": round(ev.stats.phys_max_hit, 0),
                "ele_max_hit": round(ev.stats.min_ele_max_hit, 0),
                "deflect": round(ev.stats.deflect_chance, 0),
                "evade": round(ev.stats.evade_chance, 0),
                "fire_res": round(ev.stats.fire_res, 0),
                "cold_res": round(ev.stats.cold_res, 0),
                "lightning_res": round(ev.stats.lightning_res, 0),
                "chaos_res": round(ev.stats.chaos_res, 0),
            },
            "sim": rep.to_dict(),
        }

    try:
        res = await asyncio.to_thread(_sim)
        return JSONResponse(res, status_code=200 if res.get("ok") else 400)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status_code=400)


async def api_pob_audit(request: Request) -> JSONResponse:
    body = await request.json()
    source = str(body.get("source", "")).strip()
    budget = str(body.get("budget", "endgame"))
    if not source:
        return JSONResponse({"ok": False, "error": "Paste a PoB2 share code or XML first."}, status_code=400)
    try:
        diff = await asyncio.to_thread(audit_reference_pob, source, budget)
        return JSONResponse({"ok": True, "audit": diff.to_dict()})
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status_code=400)


async def api_engine_audit(request: Request) -> JSONResponse:
    def _run() -> dict[str, Any]:
        gd = _get_gd()
        econ = load_economy_snapshot(allow_network=False)
        rep = run_engine_mechanical_audit(gd, econ)
        checks = rep.checks
        return {
            "ok": True,
            "tree_version": rep.tree_version,
            "passed": sum(1 for c in checks if c.status == "PASS"),
            "total": len(checks),
            "checks": [{"name": c.subsystem, "passed": c.status == "PASS", "status": c.status, "details": c.details} for c in checks],
        }
    res = await asyncio.to_thread(_run)
    return JSONResponse(res)


async def api_engine_update(request: Request) -> JSONResponse:
    def _upd() -> dict[str, Any]:
        res = bootstrap_pob2(update=True, extract_cache=True)
        gd = _get_gd(force_reload=True)
        if res.get("ok"):
            res["patch_special_cases"] = scan_patch_special_cases(gd)
        return res
    res = await asyncio.to_thread(_upd)
    return JSONResponse(res)


async def api_economy_refresh(request: Request) -> JSONResponse:
    league = "Standard"
    try:
        body = await request.json()
        if body and body.get("league"):
            league = str(body["league"]).strip()
    except Exception:
        pass

    def _fetch() -> dict[str, Any]:
        snap = fetch_economy_snapshot(league=league, cache_dir=CACHE_DIR)
        return {
            "ok": True,
            "league": snap.league,
            "source": snap.source,
            "divine_in_exalts": snap.divine_in_exalts,
            "unique_count": len(snap.unique_prices_divine),
        }

    try:
        res = await asyncio.to_thread(_fetch)
        return JSONResponse(res)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status_code=500)


async def api_archives_clear(request: Request) -> JSONResponse:
    if _HUB.running:
        return JSONResponse({"ok": False, "error": "Stop the active training run before clearing archives."}, status_code=409)
    scope = "all"
    budget = "endgame"
    playstyle = "balanced"
    one_button = False
    try:
        body = await request.json()
        if body:
            scope = str(body.get("scope", "all"))
            budget = str(body.get("budget", "endgame"))
            playstyle = normalize_playstyle(body.get("playstyle", "balanced"))
            one_button = bool(body.get("one_button", False))
    except Exception:
        pass

    deleted: list[str] = []
    if scope == "all":
        for p in sorted(CACHE_DIR.glob("map_elites_*.json")):
            try:
                p.unlink()
                deleted.append(p.name)
            except Exception:
                pass
    else:
        p = archive_path_for_budget(budget, CACHE_DIR, one_button=one_button, playstyle=playstyle)
        if p.exists():
            p.unlink()
            deleted.append(p.name)
    return JSONResponse({"ok": True, "deleted": deleted, "count": len(deleted)})


async def api_discovered_combos(request: Request) -> JSONResponse:
    bps = await asyncio.to_thread(load_discovered_combos, CACHE_DIR)
    return JSONResponse({
        "ok": True,
        "count": len(bps),
        "combos": [bp.to_dict() for bp in bps],
    })


async def api_discovered_combos_run(request: Request) -> JSONResponse:
    if _HUB.running:
        return JSONResponse(
            {"ok": False, "error": "Stop the active training run before running Combo Discovery."},
            status_code=409,
        )
    budget = "endgame"
    max_probes = 1200
    top_k = 40
    workers = min(16, max(1, (os.cpu_count() or 4) // 2))
    try:
        body = await request.json()
        if body:
            budget = str(body.get("budget", "endgame"))
            max_probes = max(100, min(10000, int(body.get("max_probes", 1200))))
            top_k = max(5, min(100, int(body.get("top_k", 40))))
            workers = max(1, min(32, int(body.get("workers", workers))))
    except Exception:
        pass

    def _run() -> dict[str, Any]:
        t0 = time.perf_counter()
        gd = _get_gd()
        econ = load_economy_snapshot(allow_network=False)
        bps = discover_combos(
            game_data=gd,
            economy=econ,
            budget_name=budget,
            workers=workers,
            max_probes=max_probes,
            top_k=top_k,
            cache_dir=CACHE_DIR,
        )
        return {
            "ok": True,
            "count": len(bps),
            "elapsed_seconds": round(time.perf_counter() - t0, 1),
            "combos": [bp.to_dict() for bp in bps],
        }

    try:
        res = await asyncio.to_thread(_run)
        return JSONResponse(res)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, status_code=500)


def create_web_app() -> Starlette:
    """Create the local Starlette web GUI app."""
    routes = [
        Route("/", index_page, methods=["GET"]),
        Route("/api/bootstrap", api_bootstrap, methods=["GET"]),
        Route("/api/leaderboard", api_leaderboard, methods=["GET"]),
        Route("/api/combos", api_combos, methods=["GET"]),
        Route("/api/discovered-combos", api_discovered_combos, methods=["GET"]),
        Route("/api/discovered-combos/run", api_discovered_combos_run, methods=["POST"]),
        Route("/api/events", api_events, methods=["GET"]),
        Route("/api/train/start", api_train_start, methods=["POST"]),
        Route("/api/train/stop", api_train_stop, methods=["POST"]),
        Route("/api/build/pob", api_build_pob, methods=["POST"]),
        Route("/api/guide", api_generate_guide, methods=["POST"]),
        Route("/api/pob/simulate", api_pob_simulate, methods=["POST"]),
        Route("/api/pob/audit", api_pob_audit, methods=["POST"]),
        Route("/api/engine/audit", api_engine_audit, methods=["POST"]),
        Route("/api/engine/update", api_engine_update, methods=["POST"]),
        Route("/api/economy/refresh", api_economy_refresh, methods=["POST"]),
        Route("/api/archives/clear", api_archives_clear, methods=["POST"]),
    ]
    return Starlette(debug=False, routes=routes)


def launch_web_ui(host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> None:
    """Start Uvicorn locally and optionally open the default web browser."""
    import uvicorn

    url = f"http://{host}:{port}"
    if open_browser:
        def _open() -> None:
            time.sleep(0.8)
            try:
                webbrowser.open(url)
            except Exception:
                pass
        threading.Thread(target=_open, daemon=True).start()

    app = create_web_app()
    uvicorn.run(app, host=host, port=port, log_level="warning")
