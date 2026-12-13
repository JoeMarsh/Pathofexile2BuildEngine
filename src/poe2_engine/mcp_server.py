"""Model Context Protocol (MCP) server for the Path of Exile 2 Build Engine.

Exposes fast, stdio-safe MCP tools for Claude Desktop, Cursor, Antigravity, Windsurf, and other AI clients:
  - poe2_engine_status    : Check PoB2 tree version, cache health, and trained MAP-Elites archives (<50ms)
  - poe2_best_builds      : Query trained archives by budget, goal, class/ascendancy/skill, or --unique-skills (<50ms)
  - poe2_evaluate_pob     : Evaluate any PoB2 share code / XML honestly in Headless PoB2
  - poe2_simulate_pob     : Run Pinnacle Boss + Juiced T15 Map Monte Carlo combat simulator on a PoB2 build
  - poe2_audit_pob        : Audit any streamer / poe.ninja PoB2 code against honest engine presets & flag padding
  - poe2_generate_guide   : Generate an Act 1 -> Endgame PoE2 in-game .build pack + unified multi-stage PoB2 code
  - poe2_start_discovery  : Launch an async background Day-0 unrestricted (--all-skills) meta discovery sweep
  - poe2_discovery_status : Poll progress / top discovered builds from background discovery jobs

All LuaJIT/PoB2 evaluations execute in isolated child subprocesses so C-level Lua stdout never corrupts
the MCP stdio JSON-RPC stream.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from poe2_engine.config import BUDGET_TIERS, CACHE_DIR, OUTPUT_DIR
from poe2_engine.data_extractor import load_game_data
from poe2_engine.setup_helper import get_engine_status
from poe2_engine.synergy import extract_ascendancy_granted_skills, get_synergy_graph
from poe2_engine.trainer import (
    MAPElitesArchive,
    archive_path_for_budget,
    query_multi_category_elites,
    resolve_budget_list,
    resolve_goal_list,
)

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:  # pragma: no cover - mcp 1.x compatibility
    from mcp.server.fastmcp import FastMCP as _MCPServer  # type: ignore[assignment]


MCP_JOBS_DIR = OUTPUT_DIR / "mcp_jobs"
_ACTIVE_PROCS: dict[str, subprocess.Popen[str]] = {}


def _run_isolated_op(op: str, payload: dict[str, Any], timeout_s: int = 180) -> dict[str, Any]:
    """Execute a PoB2/LuaJIT operation in a child process so C stdout never leaks onto MCP stdio."""
    with tempfile.TemporaryDirectory(prefix="poe2_mcp_") as tmp:
        in_path = Path(tmp) / "in.json"
        out_path = Path(tmp) / "out.json"
        in_path.write_text(json.dumps({"op": op, "payload": payload}), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-m", "poe2_engine.mcp_server", "--worker", str(in_path), str(out_path)],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if out_path.exists():
            try:
                return json.loads(out_path.read_text(encoding="utf-8"))
            except Exception as exc:
                return {"ok": False, "error": f"Failed to parse worker output: {exc}"}
        err_tail = (proc.stderr or proc.stdout or "").strip()[-800:]
        return {"ok": False, "error": f"PoB2 worker exited with code {proc.returncode}: {err_tail}"}


def _handle_worker_op(op: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Executed inside the isolated child worker process."""
    from poe2_engine.audit import audit_reference_pob
    from poe2_engine.data_extractor import load_game_data
    from poe2_engine.economy import load_economy_snapshot
    from poe2_engine.leveling import (
        default_poe2_build_planner_dir,
        save_leveling_report,
        solve_leveling_progression,
    )
    from poe2_engine.pob_runtime import PoBWorker
    from poe2_engine.pob_xml import load_xml_or_code
    from poe2_engine.sim import simulate_build_suite

    if op == "update_pob2":
        from poe2_engine.setup_helper import bootstrap_pob2

        return bootstrap_pob2(
            update=bool(payload.get("update", True)),
            extract_cache=True,
            channel=str(payload.get("channel", "official")),
        )

    if op == "evaluate_pob":
        xml_text = load_xml_or_code(str(payload["source"]))
        w = PoBWorker()
        try:
            res = w.evaluate_xml(xml_text)
        finally:
            w.close()
        if not res.ok:
            return {"ok": False, "error": res.error}
        s = res.stats
        return {
            "ok": True,
            "class_name": res.class_name,
            "ascendancy_name": res.ascendancy_name,
            "character_level": res.character_level,
            "main_skill_name": res.main_skill_name,
            "used_passives": res.used_passives,
            "used_ascendancy": res.used_ascendancy,
            "weapon_set1_used": res.weapon_set1_used,
            "weapon_set2_used": res.weapon_set2_used,
            "stats": {
                "effective_dps": round(s.effective_dps, 1),
                "speed": round(s.speed, 2),
                "crit_chance": round(s.crit_chance, 1),
                "crit_multiplier": round(s.crit_multiplier, 2),
                "life": round(s.life, 0),
                "energy_shield": round(s.energy_shield, 0),
                "total_ehp": round(s.total_ehp, 0),
                "phys_max_hit": round(s.phys_max_hit, 0),
                "min_ele_max_hit": round(s.min_ele_max_hit, 0),
                "chaos_max_hit": round(s.chaos_max_hit, 0),
                "evade_chance": round(s.evade_chance, 1),
                "deflect_chance": round(s.deflect_chance, 1),
                "deflect_effect": round(s.deflect_effect, 1),
                "block_chance": round(s.block_chance, 1),
                "fire_res": round(s.fire_res, 0),
                "cold_res": round(s.cold_res, 0),
                "lightning_res": round(s.lightning_res, 0),
                "chaos_res": round(s.chaos_res, 0),
                "spirit": round(s.spirit, 0),
                "spirit_unreserved": round(s.spirit_unreserved, 0),
                "life_regen": round(s.life_regen, 1),
                "life_leech_rate": round(s.life_leech_rate, 1),
                "mana_regen": round(s.mana_regen, 1),
                "mana_leech_rate": round(s.mana_leech_rate, 1),
                "es_recharge_rate": round(s.es_recharge_rate, 1),
                "es_recharge_delay": round(s.es_recharge_delay, 2),
                "active_buffs": list(s.active_buffs),
            },
        }

    if op == "simulate_pob":
        xml_text = load_xml_or_code(str(payload["source"]))
        gd = load_game_data()
        w = PoBWorker()
        try:
            res = w.evaluate_xml(xml_text)
        finally:
            w.close()
        if not res.ok:
            return {"ok": False, "error": res.error}
        gem = gd.gems_by_name.get(res.main_skill_name)
        rep = simulate_build_suite(
            res,
            main_gem=gem,
            boss_runs=int(payload.get("boss_runs", 10)),
            map_runs=int(payload.get("map_runs", 6)),
        )
        return {
            "ok": True,
            "class_name": res.class_name,
            "ascendancy_name": res.ascendancy_name,
            "main_skill_name": res.main_skill_name,
            "effective_dps": round(res.stats.effective_dps, 1),
            "total_ehp": round(res.stats.total_ehp, 0),
            "simulation": rep.to_dict(),
        }

    if op == "audit_pob":
        diff = audit_reference_pob(
            str(payload["source"]),
            budget_tier=str(payload.get("budget_tier", "endgame")),
        )
        return {"ok": True, "audit": diff.to_dict()}

    if op == "generate_guide":
        gd = load_game_data()
        econ = load_economy_snapshot(allow_network=False)
        budget = str(payload.get("budget", "endgame"))
        rank = int(payload.get("rank", 1))
        ascendancy = payload.get("ascendancy")
        skill = payload.get("skill")
        class_name = payload.get("class_name")
        iterations = int(payload.get("iterations", 8))
        install_poe2 = bool(payload.get("install_poe2", False))
        one_button = bool(payload.get("one_button", False))

        endgame_entry = None
        arch_path = archive_path_for_budget(budget, one_button=one_button)
        if not arch_path.exists() and one_button:
            arch_path = archive_path_for_budget(budget, one_button=False)
        if arch_path.exists():
            arch = MAPElitesArchive(path=arch_path)
            pool = list(arch.archetypes.values())
            if ascendancy and skill:
                endgame_entry = next(
                    (
                        e
                        for e in pool
                        if e.ascendancy_name.lower() == str(ascendancy).strip().lower()
                        and e.main_skill.lower() == str(skill).strip().lower()
                    ),
                    None,
                )
            elif not ascendancy and not skill and pool:
                ranked = sorted(pool, key=lambda e: e.fitness, reverse=True)
                endgame_entry = ranked[max(0, min(len(ranked) - 1, rank - 1))]

        if endgame_entry is not None:
            eff_class = endgame_entry.class_name
            eff_asc = endgame_entry.ascendancy_name
            eff_skill = endgame_entry.main_skill
        else:
            if not ascendancy or not skill:
                return {"ok": False, "error": "No matching archive entry found; provide class_name, ascendancy, and skill."}
            eff_asc = str(ascendancy)
            eff_skill = str(skill)
            eff_class = str(class_name) if class_name else next(
                (c.name for c in gd.classes.values() if any(a.name.lower() == eff_asc.lower() for a in c.ascendancies)),
                "",
            )
            if not eff_class:
                return {"ok": False, "error": f"Could not infer class for ascendancy '{eff_asc}'."}

        cps = solve_leveling_progression(
            game_data=gd,
            economy=econ,
            class_name=eff_class,
            ascendancy_name=eff_asc,
            target_skill_name=eff_skill,
            tree_iterations=iterations,
            endgame_entry=endgame_entry,
            budget_name=budget,
            one_button=one_button,
        )
        out_dir = save_leveling_report(
            eff_class,
            eff_asc,
            eff_skill,
            cps,
            out_dir=OUTPUT_DIR,
            tree_version=gd.tree_version,
            install_to_poe2=install_poe2,
        )
        unified_code = ""
        code_path = out_dir / "unified_leveling_guide.pob.txt"
        if code_path.exists():
            unified_code = code_path.read_text(encoding="utf-8").strip()
        stages = [
            {
                "stage": idx,
                "level": r.checkpoint.level,
                "milestone": r.checkpoint.label,
                "active_skill": r.active_gem.name,
                "pivoted_from": r.pivoted_from,
                "supports": [g.name for g in r.support_gems],
                "passives": len(r.main_nodes),
                "respecced_nodes": r.respecced_nodes,
                "dps": round(r.evaluation.stats.effective_dps, 1),
                "life": round(r.evaluation.stats.life, 0),
                "energy_shield": round(r.evaluation.stats.energy_shield, 0),
                "ehp": round(r.evaluation.stats.total_ehp, 0),
            }
            for idx, r in enumerate(cps, start=1)
        ]
        return {
            "ok": True,
            "class_name": eff_class,
            "ascendancy_name": eff_asc,
            "target_skill": eff_skill,
            "anchored_to_archive": endgame_entry is not None,
            "total_respecs": sum(r.respecced_nodes for r in cps),
            "output_dir": str(out_dir),
            "report_md": str(out_dir / "leveling_report.md"),
            "poe2_build_planner_pack": str(out_dir / "poe2_build_planner"),
            "installed_to_poe2": str(default_poe2_build_planner_dir()) if install_poe2 else None,
            "unified_pob_code_file": str(code_path),
            "unified_pob_code_preview": unified_code[:120] + ("..." if len(unified_code) > 120 else ""),
            "stages": stages,
        }

    return {"ok": False, "error": f"Unknown worker op: {op}"}


# --- MCP Tool Implementations (also directly importable for unit tests) ---


def poe2_engine_status() -> dict[str, Any]:
    """Check PoB2 installation, active tree version (e.g. 0_5 or 1_0), extracted gem/node counts, and all trained tier archives.

    Call this first in a new conversation to see which budget tiers (ssf, super_budget, league_start, mid_game, endgame)
    already have trained builds ready for instant querying, or whether the user needs to run `poe2_update_pob2` or `poe2_start_discovery`.
    """
    return get_engine_status(CACHE_DIR)


def poe2_update_pob2(
    pull_latest: Annotated[
        bool,
        Field(description="If True (default), git-pulls the latest PathOfBuilding-PoE2 patch (e.g. PoE2 1.0) and re-extracts all tree/gem/unique caches. If False, only clones if missing and extracts."),
    ] = True,
    channel: Annotated[
        str,
        Field(description="PoB2 channel: 'official' (default upstream PathOfBuildingCommunity/PathOfBuilding-PoE2@dev) or 'preview' (opt-in JoeMarsh/PathOfBuilding-PoE2@poeengine-1.0 with open 1.0 community PRs + Shadow Trap calc shims)."),
    ] = "official",
) -> dict[str, Any]:
    """Bootstrap or update PathOfBuilding-PoE2 to the latest PoE2 patch and re-extract the passive tree, gems, bases, and uniques.

    Use this on first-time setup or on Day 0 of a new PoE2 patch / PoE2 1.0 launch before starting a fresh `poe2_start_discovery(..., reset=True)` sweep.
    """
    return _run_isolated_op("update_pob2", {"update": bool(pull_latest), "channel": channel}, timeout_s=180)


def poe2_best_builds(
    budgets: Annotated[
        str,
        Field(description="Budget tier(s): 'ssf' (0 Div, 0 uniques), 'super_budget' (0.5 Div), 'league_start' (2 Div), 'mid_game' (25 Div), 'endgame' (150 Div), comma-separated (e.g. 'league_start,endgame'), or 'all'."),
    ] = "endgame",
    goals: Annotated[
        str,
        Field(description="Playstyle goal(s): 'all_rounder', 'bossing', 'mapping', 'tank', 'value', 'dps', comma-separated (e.g. 'mapping,bossing'), or 'all'."),
    ] = "all_rounder",
    top_n: Annotated[int, Field(description="Number of top builds to return (1-50).")] = 10,
    match_mode: Annotated[
        str,
        Field(description="'all' requires a build to excel across ALL listed budgets (e.g. league_start -> endgame scaling); 'any' ranks the union across budgets."),
    ] = "all",
    unique_skills: Annotated[
        bool,
        Field(description="False (default) allows the same skill on different ascendancies and multiple skills on the same ascendancy (deduplicating only exact Ascendancy+Skill pairs). True returns a 1-build-per-skill tier-list overview."),
    ] = False,
    one_button: Annotated[
        bool,
        Field(description="True returns One-Button / Lazy Builds (queries dedicated *_one_button.json archives if trained, otherwise filters standard archives to true 1-button-viable skills)."),
    ] = False,
    playstyle: Annotated[
        str,
        Field(description="Playstyle ruleset: 'softcore' (sc: max DPS/zoom/maps-hr), 'balanced' (default all-rounder), or 'hardcore' (hc: strict zero-death tank). Reads dedicated SC/HC archive if trained, else re-ranks Balanced archive."),
    ] = "balanced",
    class_name: Annotated[str | None, Field(description="Optional class filter (e.g. 'Ranger', 'Witch', 'Mercenary', 'Monk', 'Sorceress', 'Warrior', 'Huntress', 'Druid').")] = None,
    ascendancy: Annotated[str | None, Field(description="Optional ascendancy filter (e.g. 'Gemling Legionnaire', 'Infernalist', 'Deadeye', 'Chronomancer').")] = None,
    skill: Annotated[str | None, Field(description="Optional main skill filter (e.g. 'Twister', 'Hexblast', 'Detonate Dead', 'Lightning Warp').")] = None,
) -> dict[str, Any]:
    """Instantly (<50ms) query trained MAP-Elites build archives by budget, playstyle goal, and filters.

    Returns each build's honest Lv 82 Pinnacle Boss DPS, EHP, Boss kill rate & TTK, T15 Maps/hr, Mana uptime,
    Deflection chance, self-comparative Divine cost estimate, defense profile, keystones, supports, Spirit buffs, and uniques.
    """
    try:
        b_list = resolve_budget_list(budgets)
        g_list = resolve_goal_list(goals)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    matches = query_multi_category_elites(
        budgets=b_list,
        goals=g_list,
        top_n=max(1, min(50, int(top_n))),
        match_mode=match_mode if match_mode in ("all", "any") else "all",
        class_filter=class_name,
        ascendancy_filter=ascendancy,
        skill_filter=skill,
        diverse=True,
        unique_skills=bool(unique_skills),
        one_button=bool(one_button),
        playstyle=playstyle,
        cache_dir=CACHE_DIR,
    )
    rows: list[dict[str, Any]] = []
    for m in matches:
        tiers_summary: dict[str, Any] = {}
        for bname in m.budgets_matched:
            e = m.entries_by_tier[bname]
            tiers_summary[bname] = {
                "dps": round(e.effective_dps, 1),
                "ehp": round(e.total_ehp, 0),
                "boss_kill_rate": round(e.pinnacle_kill_rate, 2),
                "boss_ttk_s": round(e.pinnacle_ttk, 1),
                "maps_per_hour": round(e.maps_per_hour, 1),
                "mana_uptime": round(e.mana_uptime, 2),
                "deflect_chance": round(e.deflect_chance, 1),
                "estimated_divines": e.estimated_divines,
                "defense_profile": e.defense_profile,
                "keystones": list(e.keystones),
                "supports": list(e.supports),
                "spirit_gems": list(e.spirit_gems),
                "uniques": [u.get("name") for u in e.equipped_uniques],
                "score": m.per_tier_scores.get(bname, 0.0),
            }
        rows.append({
            "rank": m.rank,
            "class": m.class_name,
            "ascendancy": m.ascendancy_name,
            "main_skill": m.main_skill,
            "combined_score": m.combined_score,
            "budgets_matched": m.budgets_matched,
            "tiers": tiers_summary,
        })
    return {
        "ok": True,
        "budgets": b_list,
        "goals": g_list,
        "unique_skills": bool(unique_skills),
        "count": len(rows),
        "builds": rows,
    }


def poe2_evaluate_pob(
    source: Annotated[str, Field(description="A Path of Building 2 share code, raw XML string, or absolute path to a .xml file.")],
) -> dict[str, Any]:
    """Evaluate any PoB2 share code or XML directly inside live Headless Path of Building 2 (~2s).

    Returns honest DPS, speed, crit, Life/ES/EHP, Phys/Ele/Chaos Max Hit, Evade/Deflect/Block, Resists, Spirit,
    Life/Mana/ES Regen & Leech, ES Recharge rate/delay, and active buffs.
    """
    return _run_isolated_op("evaluate_pob", {"source": source}, timeout_s=60)


def poe2_simulate_pob(
    source: Annotated[str, Field(description="A Path of Building 2 share code, raw XML string, or absolute path to a .xml file.")],
    boss_runs: Annotated[int, Field(description="Monte Carlo Pinnacle Boss runs (default 10, max 30).")] = 10,
    map_runs: Annotated[int, Field(description="Monte Carlo Juiced T15 Waystone Map runs (default 6, max 20).")] = 6,
) -> dict[str, Any]:
    """Run the tick-by-tick Pinnacle Boss + Juiced T15 Waystone Map combat simulator on any PoB2 share code or XML (~3s).

    Models telegraphed boss slams vs Max Hit Taken, Deflection, Ghost Dance, Convalescence, Grim Feast, Mana Remnants,
    Leech/Regen/On-Kill sustain, flask charges, mana uptime, boss TTK, one-shot vs attrition deaths, and maps/hour.
    """
    return _run_isolated_op(
        "simulate_pob",
        {"source": source, "boss_runs": max(2, min(30, int(boss_runs))), "map_runs": max(2, min(20, int(map_runs)))},
        timeout_s=90,
    )


def poe2_audit_pob(
    source: Annotated[str, Field(description="External streamer, Maxroll, or poe.ninja PoB2 share code, raw XML, or XML file path.")],
    budget_tier: Annotated[str, Field(description="Engine archive tier to diff against ('ssf', 'super_budget', 'league_start', 'mid_game', 'endgame').")] = "endgame",
) -> dict[str, Any]:
    """Audit any external PoB2 share code against honest engine settings, flagging fake config padding and multiplier gaps (~3s).

    Checks whether an external build inflated PoB DPS with unearned checkboxes (e.g. non-Pinnacle boss, fake Frenzy/Power
    charges, un-earned Shock/Wither/Exposure) and compares its slots, jewels, anoints, and stats against our trained archive.
    """
    return _run_isolated_op("audit_pob", {"source": source, "budget_tier": budget_tier}, timeout_s=90)


def poe2_generate_guide(
    budget: Annotated[str, Field(description="Trained archive tier to anchor the final Endgame stage to ('ssf', 'league_start', 'mid_game', 'endgame').")] = "endgame",
    rank: Annotated[int, Field(description="Pick the #N ranked build from the archive when ascendancy/skill are omitted (default 1).")] = 1,
    class_name: Annotated[str | None, Field(description="Optional class name (auto-inferred from archive or ascendancy when omitted).")] = None,
    ascendancy: Annotated[str | None, Field(description="Target ascendancy (e.g. 'Gemling Legionnaire', 'Witchhunter', 'Chronomancer', 'Infernalist').")] = None,
    skill: Annotated[str | None, Field(description="Target endgame skill (e.g. 'Twister', 'Hexblast', 'Detonate Dead', 'Living Bomb').")] = None,
    iterations: Annotated[int, Field(description="Passive tree SA steps per campaign stage (default 8; higher = slower but tighter trees).")] = 8,
    install_poe2: Annotated[
        bool,
        Field(description="If True, copies all 6 annotated .build loadouts directly into Documents/My Games/Path of Exile 2/BuildPlanner/ so the user can load them in-game."),
    ] = False,
    one_button: Annotated[
        bool,
        Field(description="If True, generates a 1-button / lazy-build guide (anchors to the 1-button archive if present and strips manual Curse/Mark/Combo buttons)."),
    ] = False,
) -> dict[str, Any]:
    """Generate a complete Act 1 -> Endgame importable PoE2 leveling guide (~25-45s).

    Automatically selects stronger early skills when the endgame skill is locked by Uncut Gem tier or weak early,
    pivots smoothly once unlocked, minimizes gold passive respecs toward the winning endgame tree, preserves support
    gem continuity (+8% tie-breaker for already-cut supports), and outputs:
      1) 6 annotated PoE2 in-game BuildPlanner `.build` files (with per-node stage tooltips & gem swap alerts),
      2) 1 unified multi-stage PoB2 XML + share code (all 6 Trees, SkillSets, ItemSets, and Notes in one dropdown),
      3) a Markdown leveling roadmap.
    """
    return _run_isolated_op(
        "generate_guide",
        {
            "budget": budget,
            "rank": rank,
            "class_name": class_name,
            "ascendancy": ascendancy,
            "skill": skill,
            "iterations": max(2, min(30, int(iterations))),
            "install_poe2": bool(install_poe2),
            "one_button": bool(one_button),
        },
        timeout_s=240,
    )


def poe2_start_discovery(
    budget: Annotated[str, Field(description="Budget tier(s) to discover builds for: 'ssf', 'super_budget', 'league_start', 'mid_game', 'endgame', comma list, or 'all'.")] = "league_start,endgame",
    episodes: Annotated[int, Field(description="Episodes per tier. 200 (~3 min on 16 cores) = quick full-skill sweep; 400 (recommended default, ~6-8 min/tier) = sweeps all 160+ skills + deep cross-breeding; 1000 (~15-20 min/tier) = deep sleeper hunt.")] = 400,
    iterations: Annotated[int, Field(description="Passive tree SA steps per episode (40 default activates 48-hop cross-tree discovery + 10-hop Keystones).")] = 40,
    workers: Annotated[int, Field(description="Parallel headless PoB2 worker processes (0 = auto half of CPU cores, up to 16).")] = 0,
    all_skills: Annotated[bool, Field(description="True (default) searches ALL viable player skills across ALL ascendancies (Day-0 meta finder); False uses the smaller curated seed list.")] = True,
    mode: Annotated[str, Field(description="'seeded' (recommended: live PoB2-optimized supports on episode 1, zero skill bias) or 'from_zero' (random supports + random-walk tree on episode 1).")] = "seeded",
    strict_single_hit: Annotated[bool, Field(description="Disable patch 0.5 multi-hit overlaps (auto-disabled automatically on PoE2 1.0+ trees anyway).")] = False,
    one_button: Annotated[bool, Field(description="True runs One-Button / Lazy Build discovery (standalone 1-button, passive minion, totem, and auto-trigger builds only; passive Blasphemy aura instead of manual curses; saves to separate *_one_button.json archive).")] = False,
    playstyle: Annotated[str, Field(description="Playstyle ruleset: 'softcore' (sc: zoom/DPS + 1 portal revive), 'balanced' (default all-rounder), or 'hardcore' (hc: strict zero-death tank).")] = "balanced",
    reset: Annotated[bool, Field(description="True wipes the target tier archive before starting (use after a new PoE2 patch); False continues deepening the existing archive.")] = False,
    class_name: Annotated[str | None, Field(description="Optional class filter to focus search on one class.")] = None,
    ascendancy: Annotated[str | None, Field(description="Optional ascendancy filter.")] = None,
    skill: Annotated[str | None, Field(description="Optional main skill filter.")] = None,
) -> dict[str, Any]:
    """Launch an asynchronous background Day-0 meta-discovery sweep across CPU cores (returns job_id immediately, never times out MCP).

    Uses Factorized Skill x Ascendancy UCB1, 48-hop cross-tree Simulated Annealing, Connected Tree Crossover,
    searchable defense profiles (es_hybrid/life_evasion/life_armour), budget-bounded Uniques, Dual Weapon-Set splits,
    and Boss/Map combat simulation. Monitor progress with `poe2_discovery_status(job_id=...)`.
    """
    MCP_JOBS_DIR.mkdir(parents=True, exist_ok=True)
    job_id = f"disc_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    log_path = MCP_JOBS_DIR / f"{job_id}.log"
    meta_path = MCP_JOBS_DIR / f"{job_id}.json"

    eff_workers = workers if workers > 0 else min(16, max(1, (os.cpu_count() or 4) // 2))
    cmd = [
        sys.executable,
        "-m",
        "poe2_engine.cli",
        "train",
        "--budget",
        budget,
        "--episodes",
        str(max(1, int(episodes))),
        "--iterations",
        str(max(1, int(iterations))),
        "--workers",
        str(eff_workers),
        "--mode",
        "from_zero" if mode == "from_zero" else "seeded",
        "--all-skills" if all_skills else "--curated",
        "--top",
        "10",
    ]
    if strict_single_hit:
        cmd.append("--strict-single-hit")
    if one_button:
        cmd.append("--one-button")
    if playstyle and playstyle.strip().lower() not in ("balanced", "default", "standard"):
        cmd.extend(["--playstyle", playstyle.strip().lower()])
    if reset:
        cmd.append("--reset")
    if class_name:
        cmd.extend(["--class", class_name])
    if ascendancy:
        cmd.extend(["--ascendancy", ascendancy])
    if skill:
        cmd.extend(["--skill", skill])

    log_fh = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(cmd, stdout=log_fh, stderr=subprocess.STDOUT, text=True)
    _ACTIVE_PROCS[job_id] = proc

    meta = {
        "job_id": job_id,
        "pid": proc.pid,
        "budget": budget,
        "episodes": episodes,
        "iterations": iterations,
        "workers": eff_workers,
        "all_skills": all_skills,
        "mode": mode,
        "strict_single_hit": strict_single_hit,
        "one_button": one_button,
        "playstyle": playstyle,
        "reset": reset,
        "started_at": time.time(),
        "log_path": str(log_path),
        "command": " ".join(cmd),
    }
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return {
        "ok": True,
        "job_id": job_id,
        "status": "running",
        "pid": proc.pid,
        "workers": eff_workers,
        "log_path": str(log_path),
        "message": f"Started background discovery job '{job_id}' ({episodes} eps on {eff_workers} workers). Call poe2_discovery_status('{job_id}') to monitor.",
    }


def poe2_discovery_status(
    job_id: Annotated[str | None, Field(description="Job ID returned by poe2_start_discovery, or omit to list the 10 most recent jobs.")] = None,
) -> dict[str, Any]:
    """Check running/completed status, elapsed time, log tail, and live Top 3 archive snapshot for background discovery jobs (<50ms)."""
    if not MCP_JOBS_DIR.exists():
        return {"ok": True, "jobs": []}

    def _inspect_one(jid: str) -> dict[str, Any]:
        meta_path = MCP_JOBS_DIR / f"{jid}.json"
        if not meta_path.exists():
            return {"ok": False, "error": f"Unknown job_id '{jid}'"}
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        proc = _ACTIVE_PROCS.get(jid)
        if proc is not None:
            rc = proc.poll()
            status = "running" if rc is None else ("completed" if rc == 0 else f"failed (exit {rc})")
        else:
            status = "finished_or_detached"
        log_path = Path(meta["log_path"])
        tail_lines: list[str] = []
        if log_path.exists():
            try:
                tail_lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-20:]
            except Exception:
                pass
        # Include live archive snapshot for target budget
        first_budget = str(meta.get("budget", "endgame")).split(",")[0].strip()
        arch_snap: dict[str, Any] = {}
        if first_budget in BUDGET_TIERS:
            ap = archive_path_for_budget(
                first_budget,
                CACHE_DIR,
                one_button=bool(meta.get("one_button", False)),
                playstyle=str(meta.get("playstyle", "balanced")),
            )
            if ap.exists():
                arch = MAPElitesArchive(path=ap)
                arch_snap = {
                    "total_episodes": arch.total_episodes,
                    "archetypes_explored": len(arch.archetypes),
                    "cells_filled": len(arch.cells),
                    "top_3": [
                        {
                            "niche": n,
                            "build": f"{e.class_name}/{e.ascendancy_name} — {e.main_skill}",
                            "dps": round(e.effective_dps, 0),
                            "fitness": round(e.fitness, 1),
                        }
                        for n, e in arch.top_diverse_elites(top_n=3, budget_tier=first_budget)
                    ],
                }
        return {
            "ok": True,
            "job_id": jid,
            "status": status,
            "elapsed_seconds": round(time.time() - float(meta.get("started_at", time.time())), 1),
            "meta": meta,
            "archive_snapshot": arch_snap,
            "log_tail": tail_lines,
        }

    if job_id:
        return _inspect_one(job_id)

    jids = [p.stem for p in sorted(MCP_JOBS_DIR.glob("*.json"), reverse=True)[:10]]
    return {"ok": True, "jobs": [_inspect_one(j) for j in jids]}


def poe2_list_combos(
    skill_filter: Annotated[str | None, Field(description="Optional substring filter on main skill name (e.g. 'Lightning', 'Entangle', 'Arc').")] = None,
    limit: Annotated[int, Field(description="Maximum number of Producer -> Consumer pairs to return (1-100).")] = 35,
    include_ascendancy_skills: Annotated[bool, Field(description="If True, also returns all ascendancy-granted main skills parsed from PoB2's passive tree (e.g. Disciple of Varashta Djinns, Pathfinder Concoctions).")] = True,
) -> dict[str, Any]:
    """Inspect the live PoB2-parsed Producer -> Consumer 2-skill combo graph and ascendancy-granted main skills (<50ms).

    Useful on Day 0 of a new PoE2 patch (e.g. PoE2 1.0) to immediately see which new skills produce vs consume
    Infusions, Whirlwinds, Corpses, Lightning Rods, Drenched Plants, Charges, Armour Break, and Tempest Bells.
    """
    gd = load_game_data(CACHE_DIR, auto_extract=False)
    sg = get_synergy_graph(gd)
    pairs = sg.list_combos(skill_filter=skill_filter, limit=max(1, min(100, int(limit))))
    out: dict[str, Any] = {
        "ok": True,
        "tree_version": gd.tree_version,
        "combo_count": len(pairs),
        "combos": [
            {
                "main_skill": p.main_skill,
                "partner_skill": p.partner_skill,
                "mechanic": p.mechanic,
                "role": p.role,
                "include_partner_in_full_dps": p.include_partner_in_full_dps,
                "rotation_dps_mult": p.rotation_dps_mult,
                "earned_config": dict(p.earned_config),
            }
            for p in pairs
        ],
    }
    if include_ascendancy_skills:
        granted = extract_ascendancy_granted_skills(gd)
        out["ascendancy_granted_skills"] = [
            {"ascendancy": aname, "skill": sname, "node_id": nid}
            for (aname, sname), nid in sorted(granted.items())
        ]
    return out


def poe2_find_build_for(
    class_name: Annotated[str | None, Field(description="Target single base Class (e.g. 'Ranger', 'Witch', 'Monk', 'Sorceress', 'Mercenary', 'Warrior', 'Huntress', 'Druid') — compares all ascendancies for that class to help choose which ascendancy to pick.")] = None,
    ascendancy: Annotated[str | None, Field(description="Target single Ascendancy (e.g. 'Deadeye', 'Martial Artist', 'Disciple of Varashta').")] = None,
    skill: Annotated[str | None, Field(description="Target single Main Skill (e.g. 'Lightning Arrow', 'Ice Shot', 'Whirling Assault').")] = None,
    budget: Annotated[str, Field(description="Budget tier: 'ssf', 'super_budget', 'league_start', 'mid_game', 'endgame'.")] = "endgame",
    one_button: Annotated[bool, Field(description="True for One-Button / Lazy Build mode (standalone 1-button skills + passive Blasphemy aura).")] = False,
    playstyle: Annotated[str, Field(description="Playstyle ruleset: 'softcore' (sc), 'balanced' (default), or 'hardcore' (hc).")] = "balanced",
    from_archive: Annotated[bool, Field(description="True (default) instantly queries trained archive; False launches a focused background discovery sweep specifically for that class, ascendancy, or skill.")] = True,
    top_n: Annotated[int, Field(description="Number of top matching builds to return (1-20).")] = 5,
    episodes: Annotated[int, Field(description="Episodes when from_archive=False (0 = smart default: 100 for a class, 80 for an ascendancy, 46 for a skill across all 23 ascendancies, 24 for class+skill, 12 for ascendancy+skill).")] = 0,
) -> dict[str, Any]:
    """Find the best build(s) for a single Class, single Ascendancy, OR single Skill (or any combination).

    Ideal for deciding which Ascendancy to pick for a Class (e.g. `class_name='Ranger'`) or which Ascendancy
    maximizes a favorite Skill (e.g. `skill='Lightning Arrow'`). Use `from_archive=True` for an instant (<50ms)
    lookup, or `from_archive=False` to launch a focused affinity-prioritized background sweep.
    """
    if not class_name and not ascendancy and not skill:
        return {"ok": False, "error": "Provide at least one of 'class_name', 'ascendancy', or 'skill'."}

    if from_archive:
        res = poe2_best_builds(
            budgets=budget,
            goals="all_rounder",
            top_n=max(1, min(20, int(top_n))),
            match_mode="any",
            unique_skills=False,
            one_button=one_button,
            playstyle=playstyle,
            class_name=class_name,
            ascendancy=ascendancy,
            skill=skill,
        )
        res["mode"] = "archive_lookup"
        res["target"] = {"class_name": class_name, "ascendancy": ascendancy, "skill": skill, "one_button": one_button}
        return res

    if episodes > 0:
        eff_eps = episodes
    elif ascendancy and skill:
        eff_eps = 12
    elif class_name and skill:
        eff_eps = 24
    elif skill:
        eff_eps = 46
    elif ascendancy:
        eff_eps = 80
    else:
        eff_eps = 100
    return poe2_start_discovery(
        budget=budget,
        episodes=eff_eps,
        iterations=32,
        all_skills=True,
        one_button=one_button,
        playstyle=playstyle,
        class_name=class_name,
        ascendancy=ascendancy,
        skill=skill,
    )


def poe2_improve_build(
    rank: Annotated[int, Field(description="Pick the #N ranked build from the archive when ascendancy/skill are omitted (default 1).")] = 1,
    ascendancy: Annotated[str | None, Field(description="Specific Ascendancy to deeply polish (e.g. 'Blood Mage', 'Gemling Legionnaire').")] = None,
    skill: Annotated[str | None, Field(description="Specific Main Skill to deeply polish (e.g. 'Arc', 'Twister', 'Ice Shot').")] = None,
    budget: Annotated[str, Field(description="Budget tier: 'ssf', 'super_budget', 'league_start', 'mid_game', 'endgame'.")] = "endgame",
    unique_skills: Annotated[bool, Field(description="When selecting by rank, match the `--unique-skills` tier-list numbering.")] = True,
    one_button: Annotated[bool, Field(description="True polishes inside the One-Button / Lazy Build archive.")] = False,
    playstyle: Annotated[str, Field(description="Playstyle ruleset: 'softcore' (sc), 'balanced' (default), or 'hardcore' (hc).")] = "balanced",
    episodes: Annotated[int, Field(description="Parallel deep refinement episodes on this single build (default 32 = ~30-40s on 16 cores).")] = 32,
    iterations: Annotated[int, Field(description="Deep PoB2 passive tree SA steps per episode (default 60).")] = 60,
) -> dict[str, Any]:
    """Deeply optimize ONE specific build (by rank from Top N, or by ascendancy + skill) as a background job.

    Starts from the build's saved archive elite and explores 60-step cross-tree SA, Tree Crossover, defense-profile
    swaps, keystones, supports, and unique upgrades strictly on that single build. Monitor with `poe2_discovery_status`.
    """
    target_asc = ascendancy
    target_skill = skill
    if not target_asc or not target_skill:
        matches = query_multi_category_elites(
            budgets=[budget],
            goals=["all_rounder"],
            top_n=max(1, int(rank)),
            match_mode="any",
            ascendancy_filter=target_asc,
            skill_filter=target_skill,
            diverse=True,
            unique_skills=bool(unique_skills),
            one_button=bool(one_button),
            playstyle=playstyle,
            cache_dir=CACHE_DIR,
        )
        if not matches or len(matches) < rank:
            return {"ok": False, "error": f"No rank #{rank} build found in '{budget}' archive; pass ascendancy and skill."}
        chosen = matches[rank - 1].primary_entry
        target_asc = chosen.ascendancy_name
        target_skill = chosen.main_skill

    res = poe2_start_discovery(
        budget=budget,
        episodes=max(4, int(episodes)),
        iterations=max(20, int(iterations)),
        all_skills=True,
        one_button=bool(one_button),
        playstyle=playstyle,
        ascendancy=target_asc,
        skill=target_skill,
    )
    res["target_build"] = {"ascendancy": target_asc, "skill": target_skill, "budget": budget, "one_button": one_button}
    return res


def create_mcp_server() -> Any:
    """Create and configure the PoE2 Build Engine MCP server."""
    server = _MCPServer(
        name="poe2-build-engine",
        instructions=(
            "You are connected to the Path of Exile 2 Build Engine — an honest, patch-agnostic build discovery, "
            "simulation, auditing, and in-game leveling guide engine powered directly by live Headless Path of Building 2.\n\n"
            "HOW THE ENGINE WORKS (explain this clearly if the user asks):\n"
            "- Real PoB2 Math, Zero Padding: Every build is calculated directly by PoB2's embedded LuaJIT engine against "
            "Lv 82 Pinnacle Bosses with strictly earned combat conditions (no fake checkboxes), including Curses, Marks, "
            "Exposure, Spirit buffs + supports, Runes/Soul Cores, 20% Catalysts, Anoints, Rare/Unique Jewels, Flasks/Charms, "
            "Ascendancy mechanics (Ritualist Ring 3, Martial Artist Chakra Runes, Unarmed Hollow Palm), Dynamic Spirit Minion "
            "army counts, Meta-Trigger loops (Cast on Critical / Elemental Ailment), and Dual Weapon-Set Passive Splits (Boss vs Map).\n"
            "- Combat Simulator + Deflection Fairness: Each build is stress-tested in a Monte Carlo Pinnacle Boss + Juiced T15 "
            "Waystone Map simulator modeling slams vs Deflection-aware Max Hit, Evade/Block, Ghost Dance, Convalescence, "
            "Leech/Regen/On-Kill sustain, mana uptime, boss TTK, and maps/hour.\n"
            "- Day-0 Unrestricted Meta Discovery: Searches ALL viable player skills x ALL ascendancies (~3,600+ in 0.5, auto-expands "
            "on PoE2 1.0) via Factorized Skill x Ascendancy UCB1, 48-hop cross-tree Simulated Annealing, Connected Tree Crossover, "
            "searchable defense profiles (es_hybrid/life_evasion/life_armour), and self-comparative rare Divine pricing. "
            "Patch 0.5 multi-hit overlaps auto-disable on any new tree version (e.g. 1.0).\n"
            "- Persistent Budget Archives: Five separate budget tiers — ssf (0 Div, 0 uniques), super_budget (0.5 Div), "
            "league_start (2 Div), mid_game (25 Div), endgame (150 Div). Training IS the search; archives persist across runs.\n"
            "- In-Game Leveling Guides: `poe2_generate_guide` solves Act 1 -> Endgame checkpoints with real Uncut Gem unlock tiers, "
            "automatic early-skill selection & pivots, gold-respec minimization, +8% support-gem continuity, 6 annotated PoE2 "
            "BuildPlanner `.build` files (installable straight to Documents/My Games/Path of Exile 2/BuildPlanner/ via install_poe2=True), "
            "and 1 unified multi-stage PoB2 share code.\n\n"
            "RECOMMENDED WORKFLOW:\n"
            "1. Start with `poe2_engine_status()` to check the active PoB2 tree version and which tier archives are already trained.\n"
            "2. On a new PoE2 patch / 1.0 launch day, call `poe2_update_pob2(pull_latest=True)` then `poe2_start_discovery(budget='league_start,endgame', episodes=400, iterations=40, reset=True)`.\n"
            "   - Optimal presets per tier (on ~16 cores; ~2x slower on 8 cores): Quick = 200 eps / 25 iters (~3m), Recommended Default = 400 eps / 40 iters (~7m, sweeps all 160+ skills + cross-breeds top winners), Deep Hunt = 1000 eps / 40 iters (~18m).\n"
            "3. For a first-time user asking 'what are the best builds?', call `poe2_best_builds(..., unique_skills=True, top_n=10)` FIRST to show a clean 10-skill tier-list overview, and also offer the unrestricted view (`unique_skills=False`) to show which Ascendancies dominate each top skill (or `budgets='league_start,endgame', goals='mapping,bossing'` for builds that scale cleanly from League Start to Endgame).\n"
            "4. To check any user-pasted PoB2 share code, use `poe2_evaluate_pob`, `poe2_simulate_pob`, or `poe2_audit_pob`.\n"
            "5. When the user picks a build to play, call `poe2_generate_guide(..., install_poe2=True)` (ask first before writing to their Documents folder) "
            "and tell them they can load the 6 stage `.build` files directly inside Path of Exile 2's in-game BuildPlanner or paste the unified PoB2 share code."
        ),
    )
    server.tool()(poe2_engine_status)
    server.tool()(poe2_update_pob2)
    server.tool()(poe2_best_builds)
    server.tool()(poe2_evaluate_pob)
    server.tool()(poe2_simulate_pob)
    server.tool()(poe2_audit_pob)
    server.tool()(poe2_generate_guide)
    server.tool()(poe2_start_discovery)
    server.tool()(poe2_discovery_status)
    server.tool()(poe2_list_combos)
    server.tool()(poe2_find_build_for)
    server.tool()(poe2_improve_build)
    return server


def main() -> None:
    if len(sys.argv) == 4 and sys.argv[1] == "--worker":
        in_path = Path(sys.argv[2])
        out_path = Path(sys.argv[3])
        req = json.loads(in_path.read_text(encoding="utf-8"))
        try:
            res = _handle_worker_op(str(req["op"]), dict(req.get("payload") or {}))
        except Exception as exc:
            res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        out_path.write_text(json.dumps(res), encoding="utf-8")
        return

    server = create_mcp_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
