from poe2_engine.wasm_packager import _collect_pob2_headless_files


def test_wasm_excludes_local_pob_build_output(tmp_path):
    src = tmp_path / "src"
    (src / "build" / "audit").mkdir(parents=True)
    (src / "build" / "audit" / "record.json").write_text("{}", encoding="utf8")
    (src / "Build.lua").write_text("return {}", encoding="utf8")
    files = _collect_pob2_headless_files(tmp_path, "1_0")
    assert "Build.lua" in files
    assert not any(key.lower().startswith("build/") for key in files)
