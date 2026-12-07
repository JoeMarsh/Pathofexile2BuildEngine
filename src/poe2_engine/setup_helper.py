"""One-command setup, PoB2 patch updater, and health status helper."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from poe2_engine.pob_runtime import PoBRuntimeError, find_luajit_library
from poe2_engine.config import BUDGET_TIERS, CACHE_DIR, POB_ROOT, POB_RUNTIME, POB_SRC, PROJECT_ROOT
from poe2_engine.data_extractor import extract_all_data, load_game_data
from poe2_engine.leveling import default_poe2_build_planner_dir
from poe2_engine.trainer import MAPElitesArchive, archive_path_for_budget

POB2_REPO_URL = "https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2.git"


def _run_git(args: list[str], cwd: Path | None = None) -> tuple[bool, str]:
    git_bin = shutil.which("git")
    if not git_bin:
        return False, "git not found on PATH. Install Git first (https://git-scm.com/)."
    proc = subprocess.run(
        [git_bin, *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=False,
    )
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    combined = "\n".join(x for x in (out, err) if x)
    return proc.returncode == 0, combined


def bootstrap_pob2(
    pob_root: Path = POB_ROOT,
    update: bool = False,
    extract_cache: bool = True,
    cache_dir: Path = CACHE_DIR,
) -> dict[str, Any]:
    """Clone or update PathOfBuilding-PoE2 (Windows uses its bundled runtime/lua51.dll; Linux/macOS use system LuaJIT) and extract game data."""
    pob_root.parent.mkdir(parents=True, exist_ok=True)
    action = "already_present"
    git_log = ""

    if not pob_root.exists() or not (pob_root / "src").exists():
        action = "cloned"
        ok, git_log = _run_git(["clone", "--depth", "1", POB2_REPO_URL, str(pob_root)])
        if not ok:
            return {"ok": False, "action": action, "error": f"Failed to clone PathOfBuilding-PoE2:\n{git_log}"}
    elif update:
        action = "updated"
        ok, git_log = _run_git(["pull", "--ff-only"], cwd=pob_root)
        if not ok:
            ok2, log2 = _run_git(["fetch", "--depth", "1", "origin"], cwd=pob_root)
            if ok2:
                ok3, log3 = _run_git(["reset", "--hard", "origin/HEAD"], cwd=pob_root)
                ok = ok3
                git_log = "\n".join(x for x in (git_log, log2, log3) if x)
            if not ok:
                return {"ok": False, "action": action, "error": f"Failed to update PathOfBuilding-PoE2:\n{git_log}"}

    try:
        find_luajit_library(pob_root / "runtime")
    except PoBRuntimeError as exc:
        return {"ok": False, "action": action, "error": str(exc)}

    extract_res: dict[str, Any] = {}
    if extract_cache:
        extract_res = extract_all_data(cache_dir)
        if not extract_res.get("ok"):
            return {"ok": False, "action": action, "error": f"Data extraction failed: {extract_res}"}

    return {
        "ok": True,
        "action": action,
        "pob_root": str(pob_root),
        "tree_version": extract_res.get("treeVersion", ""),
        "counts": extract_res.get("counts", {}),
        "git_log": git_log,
    }


def get_engine_status(cache_dir: Path = CACHE_DIR) -> dict[str, Any]:
    """Inspect PoB2 installation, extracted tree/gem cache, and all trained MAP-Elites archives."""
    try:
        find_luajit_library(POB_RUNTIME)
        luajit_ok = True
    except PoBRuntimeError:
        luajit_ok = False
    pob_ok = POB_SRC.exists() and luajit_ok
    cache_ok = (cache_dir / "tree.json").exists() and (cache_dir / "gems.json").exists()

    tree_version = ""
    counts: dict[str, int] = {}
    if cache_ok:
        try:
            gd = load_game_data(cache_dir, auto_extract=False)
            tree_version = gd.tree_version
            counts = {
                "classes": len(gd.classes),
                "ascendancies": sum(len(c.ascendancies) for c in gd.classes.values()),
                "passive_nodes": len(gd.nodes),
                "active_gems": len(gd.active_gems),
                "support_gems": len(gd.support_gems),
                "uniques": len(gd.uniques),
            }
        except Exception:
            cache_ok = False

    archives: dict[str, Any] = {}
    for tier_name in BUDGET_TIERS:
        p = archive_path_for_budget(tier_name, cache_dir)
        if not p.exists():
            continue
        arch = MAPElitesArchive(path=p)
        if not arch.archetypes:
            continue
        best_e = max(arch.archetypes.values(), key=lambda e: e.fitness)
        archives[tier_name] = {
            "total_episodes": arch.total_episodes,
            "archetypes_explored": len(arch.archetypes),
            "cells_filled": len(arch.cells),
            "top_build": f"{best_e.class_name}/{best_e.ascendancy_name} — {best_e.main_skill}",
            "top_dps": round(best_e.effective_dps, 1),
            "top_fitness": round(best_e.fitness, 1),
        }

    mcp_exe = Path(sys.executable).parent / ("poe2-engine-mcp.exe" if sys.platform == "win32" else "poe2-engine-mcp")
    return {
        "project_root": str(PROJECT_ROOT),
        "pob2_ready": pob_ok,
        "cache_ready": cache_ok,
        "tree_version": tree_version,
        "counts": counts,
        "trained_archives": archives,
        "poe2_build_planner_dir": str(default_poe2_build_planner_dir()),
        "mcp_entrypoint": str(mcp_exe) if mcp_exe.exists() else "poe2-engine-mcp",
    }
