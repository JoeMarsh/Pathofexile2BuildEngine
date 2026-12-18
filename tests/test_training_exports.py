import pytest
from starlette.testclient import TestClient

from poe2_engine import web_ui


def test_initial_export_and_local_browser(tmp_path, monkeypatch):
    dest = tmp_path / "site"
    monkeypatch.setattr(web_ui, "SITE_DIR", dest)
    def fake_export(out_dir, **kwargs):
        assert out_dir == dest
        data = dest / "data"
        (data / "exports").mkdir(parents=True)
        (data / "manifest.json").write_text('{"exportedBuildsCount": 1}')
        (data / "builds_index.json").write_text("{}")
        (data / "exports" / "demo.json").write_text('{"id": "demo"}')
        return {"ok": True, "out_dir": str(dest)}

    monkeypatch.setattr(web_ui, "export_static_site", fake_export)
    calls = []
    monkeypatch.setattr(web_ui, "_HUB", web_ui._LiveRunHub())
    with TestClient(web_ui.create_web_app(after_training_export=calls.append)) as client:
        assert "Export build data" in client.get("/explore/").text
        assert client.post("/api/site/export", json={}).json()["ok"]
        assert client.get("/api/site/status").json()["build_count"] == 1
        assert "demo" in client.get("/explore/").text
        assert client.get("/explore/data/exports/demo.json").json()["id"] == "demo"
        assert calls == []  # A manual refresh is always local.
    web_ui.create_web_app()
    assert web_ui._HUB.after_training_export is None


def test_only_complete_exports_reach_callback(tmp_path):
    calls = []
    result = {"ok": True, "out_dir": str(tmp_path)}
    for bundle in (None, {}, {"ok": False}):
        with pytest.raises(RuntimeError):
            web_ui._finish_training_export(dict(result, wasm_bundle=bundle), calls.append)
    assert calls == []
    web_ui._finish_training_export(dict(result, wasm_bundle={"ok": True}), calls.append)
    assert calls == [tmp_path / "data"]


def test_optimizer_sources_follow_installed_package(tmp_path):
    from poe2_engine.wasm_packager import _collect_meta_python_bundle, _collect_pob2_headless_files

    modules, _ = _collect_meta_python_bundle(tmp_path)
    assert "poe2_engine/optimizer.py" in modules
    assert "poe2_engine/web_ui.py" not in modules
    lua = _collect_pob2_headless_files(tmp_path, "1_0")
    assert lua["engine_bridge.lua"]
    assert lua["lua-utf8.lua"]
