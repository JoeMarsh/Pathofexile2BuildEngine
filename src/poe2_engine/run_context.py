"""Run identity and private storage for one training, replay or export run.

A run owns one folder. Everything it can change lives there: archives, static catalogue copies,
experience, verifier feedback, the candidate stream, the qualification cache and exports. The
inputs it started with are pinned in `manifest.json`. A resume compares the live inputs with the
pinned ones and refuses a difference unless the caller asks for a labelled historical replay.

A run without a context still works for local experiments, but nothing it produces carries a
manifest, so nothing it produces can be presented as qualified.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import input_manifest
from .archive_store import atomic_write_json
from .config import CACHE_DIR, DATA_DIR, OUTPUT_DIR, PROJECT_ROOT

STATIC_CATALOGUES = ("bases.json", "beasts_spectres.json", "constants.json", "gems.json", "tree.json", "uniques.json")
RUN_FILE, MANIFEST_FILE, LOCK_FILE = "run.json", "manifest.json", "run.lock"
PROTECTED_ENV = "POE2_PROTECTED_PATHS"


class RunError(RuntimeError):
    pass


class SharedPathError(RunError):
    """A mutable path belongs to live data, an existing campaign or another run."""


class StaleRunError(RunError):
    """The live inputs differ from the ones this run pinned."""


class RunLockedError(RunError):
    """Another process is using this run folder."""


def real(path: Path | str) -> Path:
    """The path after every junction and symlink is followed. Two names for one folder compare equal."""
    return Path(os.path.realpath(str(path)))


def inside(child: Path | str, parent: Path | str) -> bool:
    c, p = real(child), real(parent)
    return c == p or p in c.parents


def protected_roots(extra: Iterable[Path | str] = ()) -> list[Path]:
    """Live locations a run may read but never write: default data, the local site export and listed paths."""
    roots = [DATA_DIR, CACHE_DIR, OUTPUT_DIR, PROJECT_ROOT / "site"]
    roots += [Path(p) for p in os.environ.get(PROTECTED_ENV, "").split(os.pathsep) if p.strip()]
    roots += [Path(p) for p in extra]
    return [real(p) for p in roots]


def check_private(paths: dict[str, Path | str], *, root: Path | str | None = None,
                  protect: Iterable[Path | str] = ()) -> dict[str, str]:
    """Resolve every mutable path and refuse one that is live, shared, or outside the run folder.

    Returns the resolved paths by name so a caller can record exactly where it wrote.
    """
    resolved = {name: real(p) for name, p in paths.items()}
    guarded = protected_roots(protect)
    for name, path in resolved.items():
        hit = next((g for g in guarded if inside(path, g)), None)
        if hit is not None:
            raise SharedPathError(f"{name} resolves to {path}, inside the protected location {hit}")
        if root is not None and not inside(path, root):
            raise SharedPathError(f"{name} resolves to {path}, outside the run folder {real(root)}")
    return {name: str(p) for name, p in resolved.items()}


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))  # query limited information
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def inputs_fingerprint(engine_root: Path | None = None, registry_path: Path | None = None,
                       preview_root: Path | None = None) -> dict[str, str]:
    """What a process has actually loaded: its package files, registry and calculator.

    Cheap enough for every worker process to compute once. It is compared with the pinned manifest
    so a worker started from another checkout or calculator cannot contribute results.
    """
    from .config import POB_ROOT
    from .mechanic_primitives import DEFAULT_INTERACTIONS_PATH

    engine_root = Path(engine_root or PROJECT_ROOT)
    preview_root = Path(preview_root or POB_ROOT)
    return {
        "package": input_manifest.tree_digest(engine_root / "src" / "poe2_engine")["sha256"],
        "registry": input_manifest.registry_identity(Path(registry_path or DEFAULT_INTERACTIONS_PATH))["sha256"],
        "calculator": input_manifest.tree_digest(preview_root / "src", ("*.lua",), ("build", "Export", "Assets"))["sha256"],
        "bridge": input_manifest.sha256_file(input_manifest._bridge_path()),
    }


def manifest_fingerprint(manifest: dict[str, Any]) -> dict[str, str]:
    return {
        "package": manifest["engine"]["package"]["sha256"],
        "registry": manifest["registry"]["sha256"],
        "calculator": manifest["preview"]["calculator"]["sha256"],
        "bridge": manifest["engine"]["bridge"]["sha256"],
    }


_PROCESS_FINGERPRINT: dict[str, str] | None = None


def require_worker_inputs(expected: dict[str, str] | None) -> None:
    """Called inside a worker process before it evaluates a task from a pinned run."""
    global _PROCESS_FINGERPRINT
    if not expected:
        return
    if _PROCESS_FINGERPRINT is None:
        _PROCESS_FINGERPRINT = inputs_fingerprint()
    changed = sorted(k for k in expected if _PROCESS_FINGERPRINT.get(k) != expected[k])
    if changed:
        raise StaleRunError("Worker inputs differ from the pinned manifest: " + ", ".join(changed))


@dataclass
class RunContext:
    root: Path
    run_id: str
    manifest: dict[str, Any]
    historical: bool = False
    label: str = "current"
    changes: list[dict[str, Any]] = field(default_factory=list)
    _locked: bool = field(default=False, repr=False)

    # --- where this run writes -------------------------------------------------------------
    @property
    def cache_dir(self) -> Path:
        return self.root / "cache"

    @property
    def experience_path(self) -> Path:
        return self.cache_dir / "sim_experience.jsonl"

    @property
    def stream_dir(self) -> Path:
        return self.root / "stream"

    @property
    def output_dir(self) -> Path:
        return self.root / "output"

    @property
    def site_dir(self) -> Path:
        return self.root / "site"

    @property
    def certification_cache_path(self) -> Path:
        return self.root / "qualification" / "certification_cache.json"

    @property
    def manifest_id(self) -> str:
        return str(self.manifest.get("id") or "")

    @property
    def fingerprint(self) -> dict[str, str]:
        return manifest_fingerprint(self.manifest)

    def paths(self) -> dict[str, Path]:
        return {"cache": self.cache_dir, "experience": self.experience_path, "stream": self.stream_dir,
                "output": self.output_dir, "site": self.site_dir, "qualification": self.certification_cache_path,
                "feedback": self.cache_dir / "mechanism_verifier_feedback_v2.json"}

    def resolved_paths(self) -> dict[str, str]:
        return check_private(self.paths(), root=self.root)

    def identity(self) -> dict[str, Any]:
        """What a result produced in this run records about its inputs."""
        return {"run_id": self.run_id, "manifest_id": self.manifest_id, "mode": self.manifest.get("mode"),
                "historical": bool(self.historical or self.manifest.get("historical")), "label": self.label}

    def current_production(self) -> bool:
        """True only for a run on validated current inputs. Anything else is a labelled replay or analysis."""
        return self.manifest.get("mode") == "production" and not self.manifest.get("historical") and not self.historical

    def require_path(self, name: str, path: Path | str) -> Path:
        check_private({name: path}, root=self.root)
        return Path(path)

    # --- lock --------------------------------------------------------------------------------
    def lock(self) -> "RunContext":
        if self._locked:
            return self
        path = self.root / LOCK_FILE
        for _ in range(2):
            try:
                with open(path, "x", encoding="utf-8") as fh:
                    json.dump({"pid": os.getpid(), "run_id": self.run_id, "at": time.time()}, fh)
                self._locked = True
                return self
            except FileExistsError:
                try:
                    holder = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    holder = {}
                pid = int(holder.get("pid") or 0)
                if pid == os.getpid() or _pid_alive(pid):
                    raise RunLockedError(f"{self.root} is in use by process {pid}. Two runs cannot share one folder.")
                path.unlink(missing_ok=True)  # the holder is gone
        raise RunLockedError(f"Could not lock {self.root}")

    def unlock(self) -> None:
        if self._locked:
            (self.root / LOCK_FILE).unlink(missing_ok=True)
            self._locked = False

    def __enter__(self) -> "RunContext":
        return self.lock()

    def __exit__(self, *exc: Any) -> None:
        self.unlock()

    # --- create and resume ---------------------------------------------------------------------
    @staticmethod
    def _capture(root: Path, spec: dict[str, Any]) -> dict[str, Any]:
        market = root / "cache" / spec["market_file"] if spec.get("market_file") else None
        return input_manifest.capture(
            mode=spec["mode"], engine_root=Path(spec["engine_root"]), registry_path=Path(spec["registry_path"]),
            preview_root=Path(spec["preview_root"]), game_index_db=Path(spec["game_index_db"]),
            steam=Path(spec["steam"]) if spec.get("steam") else None,
            historical_reason=spec.get("historical_reason", ""), catalogue_dir=root / "cache",
            market_file=market if market and market.is_file() else None,
            workload=spec.get("workload") or {}, seeds=tuple(spec.get("seeds") or ()), captured_at=spec.get("captured_at"),
        )

    @classmethod
    def create(cls, root: Path | str, *, catalogue_source: Path | str = CACHE_DIR, mode: str = "analysis",
               steam: Path | str | None = None, historical_reason: str = "", game_index_db: Path | str | None = None,
               registry_path: Path | str | None = None, preview_root: Path | str | None = None,
               engine_root: Path | str | None = None, workload: dict[str, Any] | None = None,
               seeds: Sequence[int] = (), market_file: str = "", protect: Iterable[Path | str] = (),
               captured_at: float | None = None, discovery_files: Sequence[str] = ()) -> "RunContext":
        """Pin a new run. `discovery_files` are saved discoveries to start from. The run may add to its own copy."""
        from .config import POB_ROOT
        from .mechanic_primitives import DEFAULT_INTERACTIONS_PATH

        root = Path(root)
        check_private({"run folder": root}, protect=protect)
        if root.exists() and any(root.iterdir()):
            raise SharedPathError(f"{root} is not empty. A new run needs a fresh folder. Use resume for an existing run.")
        if mode == "analysis" and not historical_reason and steam is None:
            raise RunError("An analysis run states why it is not a current production run")
        db = Path(game_index_db or os.environ.get("POE2_GAME_INDEX_DB") or os.environ.get("POE2_GAME_INDEX")
                  or PROJECT_ROOT / "build" / "game-index" / "game.sqlite")
        if not db.is_file():
            raise RunError(f"No extracted game index at {db}")
        (root / "cache").mkdir(parents=True)
        source = Path(catalogue_source)
        for name in (*STATIC_CATALOGUES, *([market_file] if market_file else []), *discovery_files):
            if (source / name).is_file():
                shutil.copyfile(source / name, root / "cache" / name)
        spec = {"mode": mode, "engine_root": str(Path(engine_root or PROJECT_ROOT)),
                "registry_path": str(Path(registry_path or DEFAULT_INTERACTIONS_PATH)),
                "preview_root": str(Path(preview_root or POB_ROOT)), "game_index_db": str(db),
                "steam": str(steam) if steam else "", "historical_reason": historical_reason,
                "workload": dict(workload or {}), "seeds": [int(s) for s in seeds], "market_file": market_file,
                "captured_at": captured_at}
        manifest = cls._capture(root, spec)
        run_id = uuid.uuid4().hex
        atomic_write_json(root / MANIFEST_FILE, manifest, keep_backup=False)
        atomic_write_json(root / RUN_FILE, {"schema": 1, "run_id": run_id, "created_at": time.time(),
                                            "manifest_id": manifest["id"], "capture": spec}, keep_backup=False)
        ctx = cls(root=root, run_id=run_id, manifest=manifest, historical=bool(manifest.get("historical")),
                  label="current" if not manifest.get("historical") else "analysis of pinned inputs")
        ctx.resolved_paths()
        return ctx

    @classmethod
    def resume(cls, root: Path | str, *, purpose: str = "current") -> "RunContext":
        """Reopen a run. purpose="current" refuses any input change. "historical_replay" allows it and labels it."""
        root = Path(root)
        try:
            run = json.loads((root / RUN_FILE).read_text(encoding="utf-8"))
            pinned = json.loads((root / MANIFEST_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RunError(f"{root} has no readable run record ({exc}). It cannot be resumed as a pinned run.") from exc
        if run.get("manifest_id") != pinned.get("id"):
            raise StaleRunError(f"{root}: the manifest file is not the one this run pinned")
        if purpose not in ("current", "historical_replay"):
            raise RunError("purpose must be 'current' or 'historical_replay'")
        live = cls._capture(root, run["capture"])
        changes = input_manifest.compare(pinned, live)
        if changes and purpose == "current":
            raise StaleRunError(
                "Inputs changed since this run was pinned: "
                + "; ".join(f"{c['component']} (invalidates {', '.join(c['invalidates'])})" for c in changes)
                + ". Start a new run, or resume with purpose='historical_replay' to continue under a historical label.")
        historical = bool(changes) or bool(pinned.get("historical"))
        label = ("historical replay of pinned inputs" if changes
                 else "analysis of pinned inputs" if pinned.get("historical") else "current")
        ctx = cls(root=root, run_id=str(run["run_id"]), manifest=pinned, historical=historical, label=label, changes=changes)
        ctx.resolved_paths()
        return ctx

    @classmethod
    def open(cls, root: Path | str, **create: Any) -> "RunContext":
        """Resume when the folder holds a run, otherwise create one."""
        root = Path(root)
        if (root / RUN_FILE).is_file():
            return cls.resume(root, purpose=create.pop("purpose", "current"))
        create.pop("purpose", None)
        return cls.create(root, **create)
