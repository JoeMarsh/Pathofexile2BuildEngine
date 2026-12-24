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
from poe2_engine.skill_geometry import has_skill_area_data
from poe2_engine.trainer import MAPElitesArchive, archive_path_for_budget

POB2_REPO_URL = "https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2.git"
POB2_OFFICIAL_URL = POB2_REPO_URL
POB2_OFFICIAL_BRANCH = "dev"
POB2_PREVIEW_URL = "https://github.com/JoeMarsh/PathOfBuilding-PoE2.git"
POB2_PREVIEW_BRANCH = "poeengine-1.0"
POB2_PREVIEW_DISCLAIMER = (
    "Unofficial PoB2 1.0 Preview (JoeMarsh/PathOfBuilding-PoE2@poeengine-1.0): layers open unmerged community 1.0 PRs "
    "and temporary Shadow Trap calc shims on top of official PathOfBuilding-PoE2 dev. Numbers in stock Desktop PoB2 "
    "may differ until those PRs merge upstream."
)


def normalize_pob_channel(channel: str | None) -> str:
    raw = (channel or "official").strip().lower()
    if raw in ("official", "upstream", "dev", "stable"):
        return "official"
    if raw in ("preview", "poeengine-1.0", "custom"):
        return "preview"
    raise ValueError(f"Unknown PoB2 channel '{channel}'. Expected 'official' or 'preview'.")


def detect_active_pob_channel(pob_root: Path = POB_ROOT) -> tuple[str, str]:
    """Return `(channel, branch)` currently checked out in `pob_root`."""
    if not (pob_root / ".git").exists():
        return "official", ""
    ok_b, branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=pob_root)
    bname = branch.strip() if ok_b else ""
    if bname == POB2_PREVIEW_BRANCH or bname.startswith(("poeengine-", "local-1.0")):
        return "preview", bname
    return "official", bname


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
    channel: str = "official",
) -> dict[str, Any]:
    """Clone or update PathOfBuilding-PoE2 (`official` upstream or opt-in `preview` 1.0 PR bundle) and extract game data."""
    try:
        eff_channel = normalize_pob_channel(channel)
    except ValueError as exc:
        return {"ok": False, "action": "invalid_channel", "error": str(exc)}

    target_url = POB2_PREVIEW_URL if eff_channel == "preview" else POB2_OFFICIAL_URL
    target_branch = POB2_PREVIEW_BRANCH if eff_channel == "preview" else POB2_OFFICIAL_BRANCH
    cur_channel, _cur_branch = detect_active_pob_channel(pob_root)
    switching_channel = (pob_root / "src").exists() and (cur_channel != eff_channel)

    pob_root.parent.mkdir(parents=True, exist_ok=True)
    action = "already_present"
    git_log = ""

    if not pob_root.exists() or not (pob_root / "src").exists():
        action = "cloned"
        ok, git_log = _run_git(["clone", "--depth", "1", "--branch", target_branch, target_url, str(pob_root)])
        if not ok:
            return {"ok": False, "action": action, "error": f"Failed to clone PathOfBuilding-PoE2 ({eff_channel}):\n{git_log}"}
    elif update or switching_channel:
        action = f"switched_to_{eff_channel}" if switching_channel else "updated"
        ok_f, log_f = _run_git(["fetch", "--depth", "1", target_url, target_branch], cwd=pob_root)
        if not ok_f:
            return {"ok": False, "action": action, "error": f"Failed to fetch PathOfBuilding-PoE2 ({eff_channel}):\n{log_f}"}
        ok_co, log_co = _run_git(["checkout", "-B", target_branch, "FETCH_HEAD"], cwd=pob_root)
        git_log = "\n".join(x for x in (log_f, log_co) if x)
        if not ok_co:
            return {"ok": False, "action": action, "error": f"Failed to checkout {target_branch}:\n{git_log}"}

    active_channel, active_branch = detect_active_pob_channel(pob_root)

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
        "pob_channel": active_channel,
        "pob_branch": active_branch,
        "pob_repo": POB2_PREVIEW_URL if active_channel == "preview" else POB2_OFFICIAL_URL,
        "disclaimer": POB2_PREVIEW_DISCLAIMER if active_channel == "preview" else None,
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

    active_channel, active_branch = detect_active_pob_channel(POB_ROOT)
    mcp_exe = Path(sys.executable).parent / ("poe2-engine-mcp.exe" if sys.platform == "win32" else "poe2-engine-mcp")
    return {
        "project_root": str(PROJECT_ROOT),
        "pob2_ready": pob_ok,
        "pob_channel": active_channel,
        "pob_branch": active_branch,
        "disclaimer": POB2_PREVIEW_DISCLAIMER if active_channel == "preview" else None,
        "cache_ready": cache_ok,
        "tree_version": tree_version,
        "counts": counts,
        "skill_area_data": has_skill_area_data(),  # without it map results are rough guesses
        "trained_archives": archives,
        "poe2_build_planner_dir": str(default_poe2_build_planner_dir()),
        "mcp_entrypoint": str(mcp_exe) if mcp_exe.exists() else "poe2-engine-mcp",
    }
