"""Run the weapon-set points spec against a fresh local headless Preview."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from poe2_engine.pob_runtime import PoBWorker

spec = Path("vendor/PathOfBuilding-PoE2/spec/System/TestWeaponSetPoints_spec.lua").read_text(encoding="utf8")
harness = """
local check = assert
local function eq(a,b) check(a==b, tostring(a).." expected, got "..tostring(b)) end
local assert = { are = { equals = eq }, is_nil = function(v) eq(nil,v) end }
local before
local function describe(_, f) f() end
local function before_each(f) before=f end
local function it(name, f)
    before()
    local ok, msg=pcall(f)
    check(ok, name.." "..tostring(msg))
    print("PASS "..name)
end
"""
with TemporaryDirectory() as folder, closing(PoBWorker()) as w:
    path = Path(folder) / "points.lua"
    path.write_text(harness + spec, encoding="utf8")
    if w._dll.luaL_loadfile(w._L, str(path).encode()) or w._dll.lua_pcall(w._L, 0, 0, 0):
        raise RuntimeError(w._pop_string())
