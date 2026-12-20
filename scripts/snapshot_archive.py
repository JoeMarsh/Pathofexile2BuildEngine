"""Take a read-only copy of one trainer archive for offline audits."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import tempfile
import time


def validate(data: bytes) -> dict:
    archive = json.loads(data)
    if not isinstance(archive, dict):
        raise ValueError("Expected an archive object")
    count = archive.get("total_episodes")
    if type(count) is not int or count < 1:
        raise ValueError("No completed episodes")
    for table in ("cells", "archetypes"):
        entries = archive.get(table)
        if not isinstance(entries, dict) or not entries:
            raise ValueError(f"No entries in {table}")
        for key, row in entries.items():
            if not isinstance(row, dict) or not all(
                isinstance(row.get(field), str) and row[field].strip()
                for field in ("archetype_key", "main_skill", "playstyle")
            ):
                raise ValueError(f"Missing identity in {table}/{key}")
            fitness = row.get("fitness")
            if type(fitness) not in (int, float) or not math.isfinite(fitness):
                raise ValueError(f"Invalid fitness in {table}/{key}")
    return archive


def snapshot(source: Path, destination: Path, revision: str, attempts: int = 4) -> dict:
    """Publish a new directory only after two matching reads and a copy check."""
    source = source.resolve(strict=True)
    destination = destination.resolve()
    if destination.exists():
        raise FileExistsError(destination)
    if destination.is_relative_to(source.parent):
        raise ValueError("Choose a destination outside the archive directory")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        staging = Path(tmp) / "snapshot"
        staging.mkdir()
        copy = staging / source.name
        for attempt in range(attempts):
            try:
                data = source.read_bytes()
                archive = validate(data)
                copy.write_bytes(data)
                if copy.read_bytes() != data or source.read_bytes() != data:
                    raise ValueError("Archive changed during copy")
                break
            except (OSError, ValueError):
                if attempt + 1 == attempts:
                    raise
                time.sleep(0.5)
        manifest = {
            "captured_utc": datetime.now(timezone.utc).isoformat(),
            "campaign_revision": revision,
            "archive": source.name,
            "sha256": hashlib.sha256(data).hexdigest(),
            "total_episodes": archive["total_episodes"],
            "archetypes": len(archive["archetypes"]),
        }
        if source.name.lower() == "snapshot.json":
            raise ValueError("Reserved archive name")
        (staging / "snapshot.json").write_text(json.dumps(manifest, indent=2), encoding="utf8")
        staging.rename(destination)
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--revision", required=True, help="Pinned engine, Preview, data and config IDs")
    args = parser.parse_args()
    print(json.dumps(snapshot(args.source, args.destination, args.revision)))
