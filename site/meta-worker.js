// Client-Side M.E.T.A. Optimizer Web Worker (Wasmoon Lua 5.4 WASM + Pyodide Python 3.12 WASM)
// Runs 100% locally in the visitor's browser with 0.00% Desktop PoB2 parity and zero backend server.

import { LuaFactory } from "https://cdn.jsdelivr.net/npm/wasmoon@1.16.0/+esm";
import pako from "https://cdn.jsdelivr.net/npm/pako@2.1.0/+esm";
import { loadPyodide } from "https://cdn.jsdelivr.net/pyodide/v0.27.5/full/pyodide.mjs";

const CACHE_NAME = "poe-engine-meta-wasm-v1";
const PYODIDE_INDEX_URLS = [
  "https://cdn.jsdelivr.net/pyodide/v0.27.5/full/",
  "https://fastly.jsdelivr.net/pyodide/v0.27.5/full/",
  "https://gcore.jsdelivr.net/pyodide/v0.27.5/full/",
];

let ready = false;
let booting = null;
let luaEngine = null;
let pyodide = null;
let wasmManifest = null;
let cachedPyBundle = null;

function post(type, payload = {}) {
  self.postMessage({ type, ...payload });
}

function setBootProgress(pct, label, detail = "") {
  post("boot_progress", { pct: Math.round(pct), label, detail });
}

async function fetchGzipJsonCached(url, expectedBytes, pctStart, pctEnd, label) {
  let cache = null;
  try {
    cache = await caches.open(CACHE_NAME);
  } catch {
    cache = null;
  }

  let rawBytes = null;
  if (cache) {
    const hit = await cache.match(url);
    if (hit) {
      setBootProgress(pctEnd, label, "Loaded from local browser cache");
      rawBytes = new Uint8Array(await hit.arrayBuffer());
    }
  }

  if (!rawBytes) {
    const resp = await fetch(url);
    if (!resp.ok) throw new Error(`Failed to fetch ${url} (${resp.status})`);
    const total = Number(resp.headers.get("content-length") || expectedBytes || 0);

    if (resp.body && resp.body.getReader) {
      const reader = resp.body.getReader();
      const chunks = [];
      let received = 0;
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        chunks.push(value);
        received += value.byteLength;
        const frac = total > 0 ? Math.min(1, received / total) : 0.5;
        const pct = pctStart + frac * (pctEnd - pctStart);
        const mbDone = (received / 1e6).toFixed(1);
        const mbTot = total > 0 ? ` / ${(total / 1e6).toFixed(1)} MB` : " MB";
        setBootProgress(pct, label, `Downloading ${mbDone}${mbTot} (cached locally after first run)`);
      }
      rawBytes = new Uint8Array(received);
      let offset = 0;
      for (const c of chunks) {
        rawBytes.set(c, offset);
        offset += c.byteLength;
      }
    } else {
      rawBytes = new Uint8Array(await resp.arrayBuffer());
    }

    if (cache) {
      try {
        await cache.put(url, new Response(rawBytes, { headers: { "Content-Type": "application/gzip" } }));
      } catch {}
    }
  }

  // Decompress if gzip magic bytes (0x1f 0x8b), otherwise decode plain JSON directly
  let text;
  if (rawBytes.length >= 2 && rawBytes[0] === 0x1f && rawBytes[1] === 0x8b) {
    text = pako.ungzip(rawBytes, { to: "string" });
  } else {
    text = new TextDecoder("utf-8").decode(rawBytes);
  }
  return JSON.parse(text);
}

async function initLuaPoB2(pobBundle) {
  const files = pobBundle.files || {};
  const fileIndex = new Map();
  for (const [k, v] of Object.entries(files)) {
    fileIndex.set(k.replace(/\\/g, "/").replace(/^\.\//, ""), v);
  }

  const readVirtual = (rel) => {
    if (!rel) return undefined;
    const clean = String(rel).replace(/\\/g, "/").replace(/^\.\//, "");
    if (fileIndex.has(clean)) return fileIndex.get(clean);
    return undefined;
  };

  setBootProgress(42, "Booting Lua 5.4 WebAssembly VM…", "Initializing Wasmoon runtime");
  const factory = new LuaFactory();
  const lua = await factory.createEngine();

  lua.global.set("__js_read_file", (p) => readVirtual(p));
  lua.global.set("__js_file_exists", (p) => readVirtual(p) !== undefined);
  lua.global.set("__js_time_ms", () => Math.floor(performance.now()));
  lua.global.set("__js_inflate", (str) => {
    try {
      const bytes = Uint8Array.from(str, (c) => c.charCodeAt(0) & 0xff);
      const out = pako.inflate(bytes);
      let s = "";
      for (let i = 0; i < out.length; i++) s += String.fromCharCode(out[i]);
      return s;
    } catch {
      return undefined;
    }
  });
  lua.global.set("__js_deflate", (str) => {
    try {
      const bytes = Uint8Array.from(str, (c) => c.charCodeAt(0) & 0xff);
      const out = pako.deflate(bytes);
      let s = "";
      for (let i = 0; i < out.length; i++) s += String.fromCharCode(out[i]);
      return s;
    } catch {
      return undefined;
    }
  });
  lua.global.set("__js_json_decode", (str) => {
    try { return JSON.parse(str); } catch { return undefined; }
  });
  lua.global.set("__js_json_encode", (val) => {
    try { return JSON.stringify(val); } catch { return "{}"; }
  });

  await lua.doString(`
    function __opt(obj, key)
      if obj == nil then return nil end
      return obj[key]
    end

    function __opt_call(obj, method, ...)
      if obj == nil then return nil end
      local fn = obj[method]
      if fn == nil then return nil end
      return fn(obj, ...)
    end

    -- Lua 5.1 tostring(5.0) -> "5" parity for string-keyed PoB2 tables
    do
      local _orig_tostring = tostring
      function tostring(v)
        if type(v) == "number" and math.type(v) == "float" and v == math.floor(v) and v > -1e15 and v < 1e15 then
          return _orig_tostring(math.tointeger(v))
        end
        return _orig_tostring(v)
      end
    end

    unpack = table.unpack
    loadstring = load
    table.getn = function(t) return #t end
    math.pow = function(a, b) return a ^ b end
    math.atan2 = math.atan
    math.ldexp = function(m, e) return m * (2.0 ^ e) end
    math.log10 = function(x) return math.log(x, 10) end
    math.mod = math.fmod
    table.new = function() return {} end
    table.clear = function(t) for k in pairs(t) do t[k] = nil end end
    package.preload["table.new"] = function() return table.new end
    package.preload["table.clear"] = function() return table.clear end

    do
      local _sformat = string.format
      function string.format(fmt, ...)
        local ok, res = pcall(_sformat, fmt, ...)
        if ok then return res end
        local args = { ... }
        local n = select("#", ...)
        local idx = 0
        local cleanFmt = tostring(fmt):gsub("%%%%", "")
        for spec in cleanFmt:gmatch("%%([%-%+#0 ]*%d*%.?%d*[a-zA-Z])") do
          idx = idx + 1
          local c = spec:sub(-1)
          local v = args[idx]
          if (c == "d" or c == "i" or c == "u" or c == "x" or c == "X" or c == "o") and type(v) == "number" then
            if v ~= v or v == math.huge or v == -math.huge then
              args[idx] = 0
            else
              args[idx] = math.floor(v)
            end
          end
        end
        return _sformat(fmt, table.unpack(args, 1, n))
      end
    end

    local function tobit(x)
      x = (math.floor(x) & 0xFFFFFFFF)
      if x >= 0x80000000 then x = x - 0x100000000 end
      return x
    end
    bit = {
      tobit = tobit,
      band = function(a, ...)
        local r = math.floor(a) & 0xFFFFFFFF
        for i = 1, select("#", ...) do r = r & (math.floor(select(i, ...)) & 0xFFFFFFFF) end
        return tobit(r)
      end,
      bor = function(a, ...)
        local r = math.floor(a) & 0xFFFFFFFF
        for i = 1, select("#", ...) do r = r | (math.floor(select(i, ...)) & 0xFFFFFFFF) end
        return tobit(r)
      end,
      bxor = function(a, ...)
        local r = math.floor(a) & 0xFFFFFFFF
        for i = 1, select("#", ...) do r = r ~ (math.floor(select(i, ...)) & 0xFFFFFFFF) end
        return tobit(r)
      end,
      bnot = function(a) return tobit(~(math.floor(a) & 0xFFFFFFFF)) end,
      lshift = function(a, n) return tobit((math.floor(a) & 0xFFFFFFFF) << (n & 31)) end,
      rshift = function(a, n) return tobit((math.floor(a) & 0xFFFFFFFF) >> (n & 31)) end,
      arshift = function(a, n)
        n = n & 31
        local x = tobit(a)
        if x < 0 then return tobit((x >> n) | (~0 << (32 - n))) end
        return tobit(x >> n)
      end,
      rol = function(a, n)
        n = n & 31
        local x = math.floor(a) & 0xFFFFFFFF
        return tobit((x << n) | (x >> (32 - n)))
      end,
      ror = function(a, n)
        n = n & 31
        local x = math.floor(a) & 0xFFFFFFFF
        return tobit((x >> n) | (x << (32 - n)))
      end,
      bswap = function(a)
        local x = math.floor(a) & 0xFFFFFFFF
        return tobit(((x & 0xFF) << 24) | ((x & 0xFF00) << 8) | ((x >> 8) & 0xFF00) | ((x >> 24) & 0xFF))
      end,
      tohex = function(a, n)
        n = n or 8
        local fmt = (n < 0) and ("%0" .. (-n) .. "X") or ("%0" .. n .. "x")
        return string.format(fmt, math.floor(a) & 0xFFFFFFFF)
      end,
    }
    package.preload["bit"] = function() return bit end

    jit = {
      opt = { start = function() end },
      on = function() end, off = function() end, flush = function() end,
      status = function() return false end,
      version = "Lua 5.4 WASM", version_num = 20100, arch = "wasm32", os = "Linux",
    }
    package.preload["jit"] = function() return jit end
    package.preload["jit.opt"] = function() return jit.opt end

    function io.open(path, mode)
      if mode and mode:find("w") then
        return {
          write = function(self) return self end,
          close = function() return true end,
          flush = function() return true end,
        }
      end
      local data = __js_read_file(path)
      if data == nil then return nil, tostring(path) .. ": No such file or directory" end
      local pos = 1
      local len = #data
      return {
        read = function(self, fmt)
          if pos > len then return nil end
          if fmt == "*a" or fmt == "*all" or fmt == "a" then
            local s = data:sub(pos); pos = len + 1; return s
          elseif fmt == "*l" or fmt == "l" or fmt == nil then
            local nl = data:find("\\n", pos, true)
            if nl then
              local line = data:sub(pos, nl - 1):gsub("\\r$", "")
              pos = nl + 1
              return line
            else
              local s = data:sub(pos); pos = len + 1; return s
            end
          elseif type(fmt) == "number" then
            local s = data:sub(pos, pos + fmt - 1)
            pos = pos + fmt
            return s
          end
          return nil
        end,
        lines = function(self) return function() return self:read("*l") end end,
        seek = function(self, whence, offset)
          offset = offset or 0
          if whence == "set" then pos = 1 + offset
          elseif whence == "cur" then pos = pos + offset
          elseif whence == "end" then pos = len + 1 + offset end
          return pos - 1
        end,
        close = function() return true end,
      }
    end

    function loadfile(path, mode, env)
      local data = __js_read_file(path)
      if data == nil then return nil, "cannot open " .. tostring(path) end
      if data:sub(1, 1) == "#" then data = data:gsub("^#[^\\n]*", "", 1) end
      if env ~= nil then return load(data, "@" .. tostring(path), mode or "t", env) end
      return load(data, "@" .. tostring(path), mode or "t")
    end

    function dofile(path)
      local chunk, err = loadfile(path)
      if not chunk then error(err, 2) end
      return chunk()
    end

    table.insert(package.searchers, 2, function(modname)
      local rel = modname:gsub("%.", "/")
      local candidates = { rel .. ".lua", rel .. "/init.lua", "Modules/" .. rel .. ".lua" }
      for _, c in ipairs(candidates) do
        if __js_file_exists(c) then
          local chunk, err = loadfile(c)
          if not chunk then return "\\n\\terror loading " .. c .. ": " .. tostring(err) end
          return chunk
        end
      end
      return "\\n\\tno virtual file for " .. modname
    end)

    function Inflate(s) return __js_inflate(s) end
    function Deflate(s) return __js_deflate(s) end
    function GetTime() return __js_time_ms() end
    function GetScriptPath() return "." end
    function GetRuntimePath() return "." end
    function GetUserPath() return "." end
    function MakeDir() return true end
    function NewFileSearch() return nil end
    function ConPrintf() end
    function ConPrintTable() end
    function ConExecute() end
    function ConClear() end
    function SpawnProcess() end
    function OpenURL() end
    function SetWindowTitle() end
    function Copy() end
    function Paste() return "" end
    function StripEscapes(t) return (tostring(t):gsub("%^%d", ""):gsub("%^x%x%x%x%x%x%x", "")) end
    os.getenv = function() return nil end
    -- Silence noisy missing-texture prints in headless browser mode
    local _orig_print = print
    print = function(a, ...)
      if type(a) == "string" and (a:find("Image '", 1, true) or a:find("missing asset", 1, true)) then return end
      return _orig_print(a, ...)
    end
  `);

  setBootProgress(52, "Initializing Headless Path of Building 2…", "Loading passive tree, gems & uniques");
  await lua.doString(`dofile("engine_bridge.lua")`);
  const initRaw = lua.doStringSync(`return ENGINE_INIT()`);
  const initRes = JSON.parse(initRaw);
  if (!initRes.ok) {
    throw new Error("Headless PoB2 init failed: " + (initRes.error || "unknown"));
  }
  return lua;
}

async function loadPyodideWithFallback() {
  let lastErr = null;
  for (let i = 0; i < PYODIDE_INDEX_URLS.length; i++) {
    const indexURL = PYODIDE_INDEX_URLS[i];
    try {
      const mirrorLabel = i === 0 ? "One-time browser runtime load" : `Retrying via backup CDN mirror (${i + 1}/${PYODIDE_INDEX_URLS.length})…`;
      setBootProgress(66 + i * 3, "Loading Python WASM (Pyodide)…", mirrorLabel);
      return await loadPyodide({ indexURL });
    } catch (err) {
      lastErr = err;
      if (i < PYODIDE_INDEX_URLS.length - 1) {
        await new Promise((r) => setTimeout(r, 450 * (i + 1)));
      }
    }
  }
  throw lastErr || new Error("Failed to load Python WASM runtime from CDN.");
}

async function initPyodideEngine(pyBundle, lua) {
  const py = await loadPyodideWithFallback();

  setBootProgress(80, "Installing NetworkX graph solver…", "Mounting M.E.T.A. optimizer modules");
  await py.loadPackage("networkx");

  // Unpack exact local poe2_engine Python package + cache JSONs into Pyodide FS
  py.FS.mkdirTree("/meta/src/poe2_engine");
  py.FS.mkdirTree("/meta/data/cache");
  for (const [rel, content] of Object.entries(pyBundle.pyFiles || {})) {
    py.FS.writeFile(`/meta/src/${rel}`, content, { encoding: "utf8" });
  }
  for (const [fname, content] of Object.entries(pyBundle.cacheFiles || {})) {
    py.FS.writeFile(`/meta/data/cache/${fname}`, content, { encoding: "utf8" });
  }

  // Synchronous JS -> Wasmoon Lua bridge callable directly from Python PoBWorker
  const wasmPobCall = (fnName, arg) => {
    const fn = lua.global.get(String(fnName));
    if (typeof fn !== "function") {
      throw new Error("Missing Lua bridge function: " + fnName);
    }
    const res = arg === null || arg === undefined ? fn() : fn(String(arg));
    return typeof res === "string" ? res : JSON.stringify(res);
  };

  const emitProgress = (msg) => post("progress", { message: String(msg) });
  const emitStep = (jsonStr) => {
    try {
      post("step", { info: JSON.parse(String(jsonStr)) });
    } catch {}
  };

  py.globals.set("_js_wasm_pob_call", wasmPobCall);
  py.globals.set("_js_emit_progress", emitProgress);
  py.globals.set("_js_emit_step", emitStep);

  setBootProgress(92, "Warming M.E.T.A. game data cache…", "Loading passive tree graph & gems");
  await py.runPythonAsync(`
import json, sys
from pathlib import Path

sys.path.insert(0, "/meta/src")

import poe2_engine.config as _cfg
_cfg.PROJECT_ROOT = Path("/meta")
_cfg.DATA_DIR = Path("/meta/data")
_cfg.CACHE_DIR = Path("/meta/data/cache")

from poe2_engine.pob_runtime import register_wasm_bridge
register_wasm_bridge(_js_wasm_pob_call)

from poe2_engine.data_extractor import load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.pob_optimizer import optimize_pob_xml

_META_GD = load_game_data(Path("/meta/data/cache"), auto_extract=False)
_META_ECON = load_economy_snapshot(cache_dir=Path("/meta/data/cache"), allow_network=False)

def _run_browser_optimize(params_json: str) -> str:
    p = json.loads(params_json)
    res = optimize_pob_xml(
        p["source"],
        mode="keep_gear",
        playstyle=p.get("playstyle", "softcore"),
        budget_name=p.get("budget", "endgame"),
        tree_iterations=int(p.get("tree_iterations", 25)),
        optimize_supports=bool(p.get("optimize_supports", True)),
        optimize_tree=bool(p.get("optimize_tree", True)),
        optimize_anoint=bool(p.get("optimize_anoint", True)),
        optimize_skill_kit=bool(p.get("optimize_skill_kit", False)),
        optimize_gear=bool(p.get("optimize_gear", False)),
        build_leveling=bool(p.get("build_leveling", False)),
        unlock_keystones_ascendancy=bool(p.get("unlock_keystones_ascendancy", False)),
        use_node_power=bool(p.get("use_node_power", False)),
        two_round=bool(p.get("two_round", False)),
        respec_penalty=float(p.get("respec_penalty", 0.0)),
        rng_seed=(int(p["rng_seed"]) if p.get("rng_seed") is not None else None),
        override_main_skill=(str(p.get("override_main_skill") or "").strip() or None),
        override_ascendancy=(str(p.get("override_ascendancy") or "").strip() or None),
        auto_fill_missing=bool(p.get("auto_fill_missing", True)),
        game_data=_META_GD,
        economy=_META_ECON,
        cache_dir=Path("/meta/data/cache"),
        progress_cb=lambda msg: _js_emit_progress(str(msg)),
        step_cb=lambda info: _js_emit_step(json.dumps(info)),
    )
    return json.dumps(res)
`);

  setBootProgress(100, "M.E.T.A. Browser Engine Ready", `PoB2 ${wasmManifest.treeVersion.replace("_", ".")} (${wasmManifest.pobChannel})`);
  return py;
}

async function ensureReady() {
  if (ready) return;
  if (booting) return booting;
  booting = (async () => {
    setBootProgress(5, "Checking M.E.T.A. bundle manifest…", "");
    const mfResp = await fetch("./data/wasm/manifest.json", { cache: "no-cache" });
    if (!mfResp.ok) throw new Error("WASM engine bundles are not exported yet (`poe2-engine export-site`).");
    wasmManifest = await mfResp.json();
    const v = encodeURIComponent(wasmManifest.version || "1");

    if (!luaEngine || !cachedPyBundle) {
      const pobBundle = await fetchGzipJsonCached(
        `./data/wasm/${wasmManifest.pob2Bundle}?v=${v}`,
        wasmManifest.pob2Bytes,
        8, 30,
        "Loading Headless PoB2 bundle…"
      );
      cachedPyBundle = await fetchGzipJsonCached(
        `./data/wasm/${wasmManifest.pyBundle}?v=${v}`,
        wasmManifest.pyBytes,
        30, 40,
        "Loading M.E.T.A. Python optimizer…"
      );
      if (!luaEngine) {
        luaEngine = await initLuaPoB2(pobBundle);
      }
    }
    pyodide = await initPyodideEngine(cachedPyBundle, luaEngine);
    ready = true;
    post("ready", { manifest: wasmManifest });
  })();
  try {
    await booting;
  } catch (err) {
    booting = null;
    throw err;
  }
}

self.onmessage = async (ev) => {
  const msg = ev.data || {};
  try {
    if (msg.type === "init") {
      await ensureReady();
      return;
    }
    if (msg.type === "optimize") {
      await ensureReady();
      const runFn = pyodide.globals.get("_run_browser_optimize");
      const outJson = runFn(JSON.stringify(msg.params || {}));
      const result = JSON.parse(String(outJson));
      post("result", { result });
    }
  } catch (err) {
    post("error", { error: err?.message || String(err) });
  }
};
