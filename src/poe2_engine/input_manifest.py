"""Identity of everything a result depends on, and what a change invalidates.

Two kinds of manifest exist and they are never interchangeable:

- "production" describes inputs for results that may be used now. It needs a current Steam
  validation of the game index, or it refuses.
- "analysis" describes a retrospective look at pinned inputs. It is always marked historical.

`compare` maps every difference to the results it invalidates. `require_current` enforces it.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Iterable, Sequence

SCHEMA = 1
MODES = ("production", "analysis")

# Which results stop being current when a component changes.
SCOPES: dict[str, tuple[str, ...]] = {
    "engine": ("all_results",),
    "registry": ("mechanics_credit", "ranking", "export"),
    "preview": ("calculator_outputs", "import_checks", "ranking", "export"),
    "client": ("eligibility", "primitive_catalogue", "rule_parts_citing_client_stats", "geometry"),
    "primitives": ("eligibility", "candidate_selection"),
    "catalogues": ("legality", "prices", "candidate_selection"),
    "market": ("prices", "budget_tiers"),
    "simulator": ("simulation_outcomes", "qualification"),
    "workload": ("simulation_outcomes", "qualification"),
    "seeds": ("simulation_outcomes",),
    "cache_format": ("caches",),
    "cohort": ("pooled_comparisons",),
    "source_logs": ("analysis_conclusions",),
    "builds": ("results_for_those_builds",),
}


class StaleInputsError(RuntimeError):
    """Current results were requested against inputs that are not the pinned ones."""


class ManifestError(ValueError):
    pass


class ContradictoryAttempts(ValueError):
    """Two records claim the same attempt identity with different content."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def tree_digest(root: Path, patterns: Sequence[str] = ("*.py", "*.json", "*.lua"),
                exclude: Sequence[str] = ("__pycache__",)) -> dict[str, Any]:
    """Digest of the files actually loaded, independent of what Git says about them."""
    root = Path(root)
    files = sorted({p for pat in patterns for p in root.rglob(pat)
                    if p.is_file() and not set(exclude) & set(p.relative_to(root).parts)})
    h = hashlib.sha256()
    for p in files:
        # Normalise line endings so a checkout setting does not change the identity.
        h.update(p.relative_to(root).as_posix().encode() + b"\0" + sha256_bytes(p.read_bytes().replace(b"\r\n", b"\n")).encode())
    return {"files": len(files), "sha256": h.hexdigest()}


def _git(root: Path, *args: str) -> str:
    try:
        out = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.rstrip() if out.returncode == 0 else ""  # a leading space is part of `git status` output


REVISION_FILE = "pinned-revision.json"  # written beside a frozen copy, which has no .git folder


def git_identity(root: Path) -> dict[str, Any]:
    """Revision of a checkout, or the recorded one for a frozen copy.

    Git answers for the enclosing repository when asked about a plain folder. That is a different project's commit,
    and it moves, so a folder that is not itself a checkout reports no commit.
    """
    try:
        saved = json.loads((Path(root) / REVISION_FILE).read_text(encoding="utf-8"))
        return {k: saved.get(k, d) for k, d in (("commit", ""), ("branch", ""), ("dirty_paths", []))}
    except FileNotFoundError:
        pass
    top = _git(root, "rev-parse", "--show-toplevel")
    if not top or os.path.normcase(os.path.realpath(top)) != os.path.normcase(os.path.realpath(root)):
        return {"commit": "", "branch": "", "dirty_paths": []}
    status = _git(root, "status", "--porcelain")
    return {
        "commit": _git(root, "rev-parse", "HEAD"),
        "branch": _git(root, "rev-parse", "--abbrev-ref", "HEAD"),
        "dirty_paths": sorted(line[3:] for line in status.splitlines() if line.strip()),
    }


def registry_identity(path: Path) -> dict[str, Any]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    rules = {}
    for row in raw.get("interactions", []):
        parts = {pid: sha256_bytes(canonical(body))[:16] for pid, body in (row.get("parts") or {}).items()}
        body = {k: v for k, v in row.items() if k != "coverage"}  # coverage notes do not change credit
        rules[row["id"]] = {"status": row.get("status"), "sha256": sha256_bytes(canonical(body))[:16], "parts": parts}
    return {
        "sha256": sha256_bytes(canonical(raw)),
        "schema_version": raw.get("schema_version"),
        "game_patch": raw.get("game_patch"),
        "rules": rules,
    }


def client_identity(db: Path, *, steam: Path | None, historical_reason: str = "") -> dict[str, Any]:
    """Index identity plus how it was validated. No silent acceptance of an unvalidated index."""
    from .game_index import GameIndex, client_stamp

    with GameIndex(Path(db)) as gi:
        meta = dict(gi.meta)
    out = {
        "index_sha256": sha256_file(Path(db)),
        "steam_build": (meta.get("client") or {}).get("steam_build"),
        "client_stamp": meta.get("client"),
        "schema_version": meta.get("schemaVersion"),
        "schema_sha256": meta.get("schema_sha256"),
        "reader_sha256": meta.get("reader_sha256"),
        "builder_created_at": meta.get("createdAt"),
        "tables": meta.get("counts"),
    }
    if steam is not None:
        live = client_stamp(Path(steam))
        out["validation"] = {
            "mode": "steam_current" if live == meta.get("client") else "steam_mismatch",
            "live_stamp": live,
        }
    elif historical_reason:
        out["validation"] = {"mode": "historical", "reason": historical_reason}
    else:
        out["validation"] = {"mode": "unvalidated"}
    return out


def primitives_identity(db: Path, level: int = 20) -> dict[str, Any]:
    from .mechanic_primitives import extract_mechanic_primitives

    cat = extract_mechanic_primitives(db, level=level)
    body = {
        "stats": {k: sorted(v) for k, v in sorted(cat.skill_stats_index.items())},
        "sets": {k: {s: sorted(v) for s, v in sorted(d.items())} for k, d in sorted(cat.skill_stat_sets_index.items())},
        "types": {k: sorted(v) for k, v in sorted(cat.skill_types_index.items())},
        "tags": {k: sorted(v) for k, v in sorted(cat.skill_tags_index.items())},
        "objects": sorted(cat.destructible_objects),
    }
    return {
        "sha256": sha256_bytes(canonical(body)),
        "requested_level": level,
        "skills": len(cat.skill_stats_index),
        "level_fallbacks": {k: list(v) for k, v in sorted(cat.skill_level_fallbacks.items())},
        # Per-skill digests let a diff name the skills whose eligibility inputs moved.
        "skill_sha": {k: sha256_bytes(canonical([body["stats"].get(k), body["sets"].get(k), body["types"].get(k),
                                                 body["tags"].get(k)]))[:12] for k in body["stats"]},
    }


def files_identity(paths: Iterable[Path], root: Path | None = None) -> dict[str, str]:
    out = {}
    for p in sorted(Path(x) for x in paths):
        key = p.relative_to(root).as_posix() if root and root in p.parents else p.as_posix()
        out[key] = sha256_file(p) if p.is_file() else "missing"
    return out


def _bridge_path() -> Path:
    from .config import LUA_BRIDGE_PATH

    return Path(LUA_BRIDGE_PATH)


def capture(
    *,
    mode: str,
    engine_root: Path,
    registry_path: Path,
    preview_root: Path,
    game_index_db: Path,
    steam: Path | None = None,
    historical_reason: str = "",
    catalogue_dir: Path | None = None,
    catalogue_files: Sequence[str] = ("bases.json", "gems.json", "tree.json", "uniques.json", "constants.json",
                                      "beasts_spectres.json", "discovered_combos.json"),
    market_file: Path | None = None,
    workload: dict[str, Any] | None = None,
    seeds: Sequence[int] = (),
    cohort: dict[str, Any] | None = None,
    source_logs: Sequence[Path] = (),
    builds: Sequence[Path] = (),
    primitive_level: int = 20,
    captured_at: float | None = None,
) -> dict[str, Any]:
    if mode not in MODES:
        raise ManifestError(f"mode must be one of {MODES}")
    if mode == "analysis" and not historical_reason and steam is None:
        raise ManifestError("An analysis manifest states why it is historical, or validates against Steam")
    engine_root, preview_root = Path(engine_root), Path(preview_root)
    from .sim import SIM_VERSION
    from .game_index import FORMAT as INDEX_FORMAT

    client = client_identity(game_index_db, steam=steam, historical_reason=historical_reason)
    validation = client["validation"]["mode"]
    if mode == "production" and validation != "steam_current":
        raise StaleInputsError(
            f"A production manifest needs the game index validated against the installed client "
            f"(got {validation}). Rebuild the index for this installation, or capture an analysis "
            f"manifest with an explicit historical reason."
        )
    market: dict[str, Any] | None = None
    if market_file is not None and Path(market_file).is_file():
        raw = json.loads(Path(market_file).read_text(encoding="utf-8"))
        prices = next((raw.get(k) for k in ("unique_prices_divine", "prices") if isinstance(raw, dict) and k in raw), None)
        market = {
            "sha256": sha256_file(Path(market_file)),
            "timestamp": next((raw.get(k) for k in ("fetched_at", "timestamp", "generated_at", "updated_at")
                               if isinstance(raw, dict) and raw.get(k) is not None), None),
            "league": raw.get("league") if isinstance(raw, dict) else None,
            "source": raw.get("source") if isinstance(raw, dict) else None,
            "priced_items": len(prices) if isinstance(prices, (dict, list)) else None,
        }
    manifest = {
        "schema": SCHEMA,
        "mode": mode,
        "historical": mode == "analysis" or validation != "steam_current",
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(captured_at if captured_at is not None else time.time())),
        "engine": {**git_identity(engine_root), "package": tree_digest(engine_root / "src" / "poe2_engine"),
                   "scripts": tree_digest(engine_root / "scripts", ("*.py",)),
                   # The Lua script every calculator call goes through. It lives outside the package.
                   "bridge": {"path": str(_bridge_path()), "sha256": sha256_file(_bridge_path())}},
        "registry": registry_identity(registry_path),
        "preview": {**git_identity(preview_root),
                    "calculator": tree_digest(preview_root / "src", ("*.lua",), ("build", "Export", "Assets"))},
        "client": client,
        "primitives": primitives_identity(game_index_db, primitive_level),
        "catalogues": files_identity([Path(catalogue_dir) / f for f in catalogue_files], Path(catalogue_dir)) if catalogue_dir else {},
        "market": market,
        "simulator": {"version": SIM_VERSION},
        "workload": dict(workload or {}),
        "seeds": [int(s) for s in seeds],
        "cache_format": {"game_index": INDEX_FORMAT, "certification_cache": "certification_cache_v3.json",
                         "manifest": SCHEMA},
        "cohort": dict(cohort or {}),
        "source_logs": files_identity(source_logs),
        "builds": files_identity(builds),
    }
    manifest["id"] = sha256_bytes(canonical({k: v for k, v in manifest.items() if k != "captured_at"}))[:20]
    return manifest


def _flat(component: str, value: Any) -> Any:
    """The part of a component that defines identity (drop volatile or descriptive fields)."""
    if component == "engine":
        return {"package": value.get("package", {}).get("sha256"), "scripts": value.get("scripts", {}).get("sha256"),
                "bridge": value.get("bridge", {}).get("sha256")}
    if component == "registry":
        return value.get("sha256")
    if component == "preview":
        return {"commit": value.get("commit"), "calculator": value.get("calculator", {}).get("sha256")}
    if component == "client":
        return {k: value.get(k) for k in ("index_sha256", "steam_build", "schema_sha256", "reader_sha256", "schema_version")}
    if component == "primitives":
        return {"sha256": value.get("sha256"), "requested_level": value.get("requested_level")}
    if component == "market":
        return (value or {}).get("sha256")
    return value


def compare(pinned: dict[str, Any], live: dict[str, Any]) -> list[dict[str, Any]]:
    """Every difference between two manifests, with the results each one invalidates."""
    changes: list[dict[str, Any]] = []
    for component, scopes in SCOPES.items():
        a, b = _flat(component, pinned.get(component) or {}), _flat(component, live.get(component) or {})
        if a == b:
            continue
        row: dict[str, Any] = {"component": component, "invalidates": list(scopes)}
        if component == "registry":
            old, new = pinned["registry"].get("rules", {}), live["registry"].get("rules", {})
            changed = sorted(k for k in set(old) | set(new) if old.get(k) != new.get(k))
            if not changed:
                continue  # only coverage notes moved, which cannot change credit
            row["rules"] = changed
            row["parts"] = {
                k: sorted(p for p in set(old.get(k, {}).get("parts", {})) | set(new.get(k, {}).get("parts", {}))
                          if old.get(k, {}).get("parts", {}).get(p) != new.get(k, {}).get("parts", {}).get(p))
                for k in changed
            }
            row["status_changes"] = {k: [old.get(k, {}).get("status"), new.get(k, {}).get("status")] for k in changed
                                     if old.get(k, {}).get("status") != new.get(k, {}).get("status")}
        elif component == "primitives":
            old, new = pinned["primitives"].get("skill_sha", {}), live["primitives"].get("skill_sha", {})
            row["skills"] = sorted(k for k in set(old) | set(new) if old.get(k) != new.get(k))
        elif component in ("catalogues", "source_logs", "builds"):
            old, new = pinned.get(component) or {}, live.get(component) or {}
            row["files"] = sorted(k for k in set(old) | set(new) if old.get(k) != new.get(k))
        elif isinstance(a, dict) and isinstance(b, dict):
            row["fields"] = sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))
        changes.append(row)
    return changes


def affected_rules(changes: list[dict[str, Any]], registry_path: Path) -> list[str]:
    """Rule IDs whose evidence or endpoints are touched by a client or primitive change."""
    raw = json.loads(Path(registry_path).read_text(encoding="utf-8"))
    skills = {s.lower() for c in changes if c["component"] == "primitives" for s in c.get("skills", [])}
    direct = {r for c in changes if c["component"] == "registry" for r in c.get("rules", [])}
    client_changed = any(c["component"] == "client" for c in changes)
    out = set(direct)
    for row in raw.get("interactions", []):
        names = {str(row.get(side, {}).get("name", "")).lower() for side in ("producer", "consumer")}
        names |= {n.strip() for name in list(names) for n in name.split("|")}
        if skills & names:
            out.add(row["id"])
        if client_changed and (row.get("evidence") or {}).get("stat_ids"):
            out.add(row["id"])
    return sorted(out)


def require_current(pinned: dict[str, Any], live: dict[str, Any], *, purpose: str = "current") -> dict[str, Any]:
    """Gate a use of pinned results.

    purpose="current": any difference, a historical manifest or a non-production one raises.
    purpose="historical_replay": allowed whatever changed, and the answer says it is historical.
    """
    changes = compare(pinned, live)
    if purpose == "historical_replay":
        return {"usable": True, "historical": True, "label": "historical replay of pinned inputs", "changes": changes}
    if purpose != "current":
        raise ManifestError("purpose must be 'current' or 'historical_replay'")
    problems = []
    if pinned.get("mode") != "production" or pinned.get("historical"):
        problems.append("pinned manifest is not a current production manifest")
    if live.get("mode") != "production" or live.get("historical"):
        problems.append("live inputs were not captured as a validated production manifest")
    problems += [f"{c['component']} changed (invalidates {', '.join(c['invalidates'])})" for c in changes]
    if problems:
        raise StaleInputsError("Results are not current: " + "; ".join(problems))
    return {"usable": True, "historical": False, "label": "current", "changes": []}


def dedupe_attempts(rows: Iterable[dict[str, Any]], *, identity: Sequence[str],
                    inferred: Sequence[str] = ()) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Collapse byte-identical attempts and refuse two different records under one identity.

    `identity` names the fields that make an attempt the same attempt (source, lane, mode, seed and so on).
    A row missing one of them, or carrying a field listed in `inferred`, is reported separately and
    kept out of the result.
    """
    seen: dict[tuple, bytes] = {}
    unique: list[dict[str, Any]] = []
    duplicates = 0
    incomplete: list[dict[str, Any]] = []
    for row in rows:
        if any(k not in row or row[k] is None for k in identity) or any(row.get(k) for k in inferred):
            incomplete.append(row)
            continue
        key = tuple(json.dumps(row[k], sort_keys=True) for k in identity)
        body = canonical(row)
        if key in seen:
            if seen[key] != body:
                raise ContradictoryAttempts(
                    f"Two different records share the attempt identity {dict(zip(identity, key))}. "
                    f"Neither is used. Find which source is authoritative before pooling."
                )
            duplicates += 1
            continue
        seen[key] = body
        unique.append(row)
    return unique, {"input": len(unique) + duplicates + len(incomplete), "unique": len(unique),
                    "identical_duplicates": duplicates, "inferred_or_incomplete": len(incomplete)}


def same_cohort(a: dict[str, Any], b: dict[str, Any]) -> list[str]:
    """Reasons two manifests cannot be pooled. Empty means they describe the same population."""
    keys = ("engine", "registry", "preview", "client", "primitives", "simulator", "workload", "cohort")
    return [k for k in keys if _flat(k, a.get(k) or {}) != _flat(k, b.get(k) or {})]
