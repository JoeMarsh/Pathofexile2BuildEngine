import json
from pathlib import Path

import pytest

from snapshot_archive import snapshot


def archive(tmp_path):
    source = tmp_path / "live" / "archive.json"
    source.parent.mkdir()
    row = dict(archetype_key="A::Comet", main_skill="Comet", fitness=1, playstyle="balanced")
    source.write_text(json.dumps(dict(total_episodes=5, cells={"a": row}, archetypes={"b": row})))
    return source


def test_snapshot_preserves_bytes_and_refuses_overwrite(tmp_path):
    source = archive(tmp_path)
    dest = tmp_path / "hour1"
    before = source.read_bytes()
    manifest = snapshot(source, dest, "fixture")
    assert before == source.read_bytes() == (dest / source.name).read_bytes()
    assert manifest == json.loads((dest / "snapshot.json").read_bytes())
    assert manifest["total_episodes"] == 5
    with pytest.raises(FileExistsError):
        snapshot(source, dest, "fixture")
    with pytest.raises(ValueError):
        snapshot(source, source.parent / "nested", "fixture")


def test_partial_or_changing_archive_never_published(tmp_path, monkeypatch):
    source = archive(tmp_path)
    dest = tmp_path / "hour1"
    original = Path.read_bytes
    reads = iter([b"{", source.read_bytes(), b"{}"])
    monkeypatch.setattr(Path, "read_bytes", lambda path: next(reads) if path == source else original(path))
    for message in ("Expecting", "changed"):
        with pytest.raises(ValueError, match=message):
            snapshot(source, dest, "fixture", attempts=1)
        assert not dest.exists()
