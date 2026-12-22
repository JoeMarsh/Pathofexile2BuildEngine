"""Safe load, save and recovery for JSON state files.

Rules every writer of archive, cache, feedback or experience state follows:

- A missing file is an empty start. A file that exists but fails to parse or
  validate is corrupt. The two are never confused.
- Parse and validate into temporary state. Adopt only a complete snapshot.
- After a failed load the owner may not write. It needs an explicit recovery.
- Write to a temporary file on the same volume, read it back, validate it,
  keep the previous valid generation as `<name>.bak`, then replace atomically.
- A writer that finds bytes on disk it neither read nor wrote stops.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, Callable

Validator = Callable[[Any], Any]


class ArchiveError(RuntimeError):
    """Base class. The message always says what to do next."""


class ArchiveCorruptError(ArchiveError):
    pass


class ArchiveConflictError(ArchiveError):
    pass


class ArchiveWriteBlocked(ArchiveError):
    pass


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def backup_path(path: Path) -> Path:
    return path.with_name(path.name + ".bak")


def recovery_instructions(path: Path, reason: str) -> str:
    bak = backup_path(path)
    have = "A previous valid generation exists" if bak.exists() else "No previous generation exists"
    return (
        f"{path} exists but could not be loaded ({reason}). Nothing was changed in memory or on disk. "
        f"{have} at {bak}. Inspect the file, then either call archive_store.restore_last_good(path) to bring "
        f"back the previous generation, or archive_store.quarantine(path) to set the damaged file aside and "
        f"start empty. Automatic overwrite is blocked until one of these runs."
    )


def read_bytes_retry(path: Path, attempts: int = 40, delay: float = 0.025) -> bytes:
    for i in range(attempts):
        try:
            return path.read_bytes()
        except PermissionError:  # A writer is replacing the file on Windows.
            if i == attempts - 1:
                raise
            time.sleep(delay)
    raise AssertionError("unreachable")


def load_validated(path: Path, validate: Validator) -> tuple[Any, str] | None:
    """Return (validated state, digest of the bytes read), or None when the file is absent.

    Raises ArchiveCorruptError for an unreadable, malformed or invalid file.
    `validate` receives the decoded JSON and returns the state to adopt. It must
    not touch the caller's live state.
    """
    path = Path(path)
    try:
        data = read_bytes_retry(path)
    except FileNotFoundError:
        return None
    try:
        state = validate(json.loads(data.decode("utf-8")))
    except Exception as exc:
        raise ArchiveCorruptError(recovery_instructions(path, f"{type(exc).__name__}: {exc}")) from exc
    return state, digest(data)


def _replace_retry(src: Path, dst: Path, wait: float = 20.0) -> None:
    """Atomic replace. On Windows a reader holding the target open makes it fail, so retry briefly."""
    deadline = time.monotonic() + wait
    pause = 0.001
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(pause)
            pause = min(pause * 1.7, 0.05)


class _Lock:
    """Exclusive writer lock next to the file. A stale lock is reported, never stolen silently."""

    def __init__(self, path: Path, wait: float = 10.0, stale_after: float = 300.0) -> None:
        self.lock = path.with_name(path.name + ".lock")
        self.wait, self.stale_after, self.fd = wait, stale_after, None

    def __enter__(self) -> "_Lock":
        deadline = time.monotonic() + self.wait
        while True:
            try:
                self.fd = os.open(self.lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self.fd, f"{os.getpid()} {time.time():.0f}".encode())
                return self
            except PermissionError:
                # Windows says this while another writer's lock is being deleted. A folder that cannot be
                # written to gives the same error, so it is raised once the wait is over.
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
            except FileExistsError:
                try:
                    age = time.time() - self.lock.stat().st_mtime
                except (FileNotFoundError, PermissionError):  # Gone, or being deleted.
                    age = 0.0
                if time.monotonic() >= deadline:
                    state = "looks stale" if age > self.stale_after else "is active"
                    raise ArchiveConflictError(
                        f"Another writer holds {self.lock} ({age:.0f} s old, {state}). Nothing was written. "
                        f"Confirm no other process is saving this file, remove the lock by hand, then retry."
                    )
                time.sleep(0.02)

    def __exit__(self, *exc: object) -> None:
        if self.fd is not None:
            os.close(self.fd)
        deadline = time.monotonic() + self.wait
        while True:
            try:
                self.lock.unlink()
                return
            except FileNotFoundError:
                return
            except PermissionError:  # A scanner or another writer has the file open for a moment.
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)


def atomic_write_json(
    path: Path,
    payload: Any,
    *,
    validate: Validator | None = None,
    expected_digest: str | None = "",
    indent: int | None = 2,
    separators: tuple[str, str] | None = None,
    keep_backup: bool = True,
) -> str:
    """Write `payload` so that a reader sees the old bytes or the new bytes, never a mixture.

    `expected_digest` is the digest of the bytes this writer last read or wrote.
    Pass None when the file was absent at load. Leave the default "" to skip the
    conflict check for single-owner caches. Returns the digest of the new bytes.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, indent=indent, separators=separators).encode("utf-8")
    if validate is not None:
        validate(json.loads(data.decode("utf-8")))  # Refuse to write what could not be loaded.
    with _Lock(path):
        current: bytes | None
        try:
            current = read_bytes_retry(path)
        except FileNotFoundError:
            current = None
        if expected_digest != "" and current is not None and digest(current) != expected_digest:
            raise ArchiveConflictError(
                f"{path} changed on disk since this writer loaded it. Nothing was written. Another process or "
                f"object saved it. Reload the file, merge deliberately, and keep a single writer per archive."
            )
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
        try:
            with open(tmp, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            if tmp.read_bytes() != data:
                raise ArchiveError(f"Temporary file {tmp} did not read back intact. {path} is unchanged.")
            if keep_backup and current is not None:
                good = True
                if validate is not None:
                    try:
                        validate(json.loads(current.decode("utf-8")))
                    except Exception:
                        good = False  # Never replace a good backup with a damaged current file.
                if good:
                    bak_tmp = tmp.with_suffix(".bak.tmp")
                    bak_tmp.write_bytes(current)
                    _replace_retry(bak_tmp, backup_path(path))
            _replace_retry(tmp, path)
        finally:
            for leftover in (tmp, tmp.with_suffix(".bak.tmp")):
                try:
                    leftover.unlink()
                except FileNotFoundError:
                    pass
    return digest(data)


def quarantine(path: Path) -> Path | None:
    """Move a damaged file aside. Returns its new path, or None when nothing was there."""
    path = Path(path)
    if not path.exists():
        return None
    target = path.with_name(f"{path.name}.corrupt-{time.strftime('%Y%m%dT%H%M%S')}-{time.monotonic_ns() % 10**6}")
    _replace_retry(path, target)
    return target


def restore_last_good(path: Path, validate: Validator) -> Path | None:
    """Validate `<name>.bak`, set the damaged file aside and put the backup in its place.

    Returns where the damaged file went. Raises when no valid backup exists.
    """
    path = Path(path)
    bak = backup_path(path)
    loaded = load_validated(bak, validate)
    if loaded is None:
        raise ArchiveError(f"No previous generation at {bak}. Use quarantine({path}) to start empty.")
    aside = quarantine(path)
    tmp = path.with_name(path.name + ".restore.tmp")
    shutil.copyfile(bak, tmp)
    _replace_retry(tmp, path)
    return aside


def load_derived_cache(path: Path) -> dict[str, Any]:
    """Load a cache that later runs can rebuild. A damaged file is set aside, reported and replaced by an
    empty cache. Use only for derived data, never for archives, experience or feedback."""
    import sys

    def _dict(raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise ValueError("cache must be an object")
        return raw

    try:
        loaded = load_validated(Path(path), _dict)
    except ArchiveCorruptError as exc:
        moved = quarantine(Path(path))
        print(f"Derived cache {path} was damaged and set aside as {moved}: {exc.__cause__}", file=sys.stderr)
        return {}
    return {} if loaded is None else loaded[0]
