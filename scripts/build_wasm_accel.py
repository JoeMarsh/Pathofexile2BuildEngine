"""Builder & verifier for browser-ready `poe2_accel.wasm` (`wasm32-unknown-unknown`).

Builds `native/poe2_wasm/crates/poe2_wasm_cdylib` (`crate-type = ["cdylib"]`) with
`opt-level = "z"`, `lto = true`, `strip = true`, and zero external Rust crates.
Automatically ensures `native/poe2_wasm/data/paste_templates.bin` is present (running
`scripts/generate_paste_trie.py` when missing or `--regenerate-trie` is passed).

Compiled `.wasm` outputs and `target/` remain out of Git via `native/poe2_wasm/.gitignore`.

Usage:
    python scripts/build_wasm_accel.py [--jobs 4] [--regenerate-trie] [--pob-root PATH]
                                       [--out-dir DIR] [--verify-node] [--max-bytes 512000]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WASM_WORKSPACE = ROOT / "native" / "poe2_wasm"
DEFAULT_DATA_BIN = WASM_WORKSPACE / "data" / "paste_templates.bin"
DEFAULT_OUT_DIR = WASM_WORKSPACE / "dist"
WASM_TARGET = "wasm32-unknown-unknown"
WASM_FILENAME = "poe2_accel.wasm"
DEFAULT_MAX_BYTES = 576_000  # 562.5 KiB ceiling (accommodates 1.0.1 Wave-2 templates + v3.39 sim parity)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _format_size(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n:,} bytes ({n / (1024 * 1024):.2f} MiB)"
    if n >= 1024:
        return f"{n:,} bytes ({n / 1024:.1f} KiB)"
    return f"{n:,} bytes"


def _require_cargo() -> str:
    cargo = shutil.which("cargo")
    if not cargo:
        raise RuntimeError("`cargo` not found on PATH. Install Rust via https://rustup.rs/.")
    return cargo


def _ensure_wasm_target() -> None:
    rustup = shutil.which("rustup")
    if not rustup:
        return
    proc = subprocess.run(
        [rustup, "target", "list", "--installed"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and WASM_TARGET not in proc.stdout.split():
        raise RuntimeError(
            f"Rust target `{WASM_TARGET}` is not installed. Run: rustup target add {WASM_TARGET}"
        )


def _atomic_copy(src: Path, dst_dir: Path, filename: str) -> Path:
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / filename
    fd, tmp_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=str(dst_dir))
    tmp_path = Path(tmp_name)
    try:
        os.close(fd)
        shutil.copy2(src, tmp_path)
        os.replace(tmp_path, dst)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return dst


def ensure_template_table(*, regenerate: bool = False, pob_root: Path | None = None) -> Path:
    if DEFAULT_DATA_BIN.is_file() and not regenerate:
        return DEFAULT_DATA_BIN
    gen_script = ROOT / "scripts" / "generate_paste_trie.py"
    cmd = [sys.executable, str(gen_script)]
    if pob_root is not None:
        cmd.extend(["--pob-root", str(pob_root)])
    print(f"+ {' '.join(cmd)}", flush=True)
    proc = subprocess.run(cmd, cwd=str(ROOT), check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"generate_paste_trie.py failed with exit code {proc.returncode}")
    if not DEFAULT_DATA_BIN.is_file():
        raise FileNotFoundError(f"Expected generated template binary: {DEFAULT_DATA_BIN}")
    return DEFAULT_DATA_BIN


def build_wasm_accel(
    *,
    debug: bool = False,
    jobs: int = 4,
    out_dir: Path | None = DEFAULT_OUT_DIR,
    no_copy: bool = False,
    no_embed: bool = False,
    regenerate_trie: bool = False,
    pob_root: Path | None = None,
    max_bytes: int | None = DEFAULT_MAX_BYTES,
) -> Path:
    """Compile `poe2_accel.wasm` for `wasm32-unknown-unknown` and return the artifact path."""
    cargo = _require_cargo()
    _ensure_wasm_target()
    if not no_embed:
        ensure_template_table(regenerate=regenerate_trie, pob_root=pob_root)

    capped_jobs = max(1, min(4, int(jobs)))
    cmd = [
        cargo,
        "build",
        "--target",
        WASM_TARGET,
        "-p",
        "poe2_wasm_cdylib",
        "-j",
        str(capped_jobs),
    ]
    if not debug:
        cmd.append("--release")
    if no_embed:
        cmd.append("--no-default-features")

    print(f"+ {' '.join(cmd)}  (cwd={WASM_WORKSPACE})", flush=True)
    proc = subprocess.run(cmd, cwd=str(WASM_WORKSPACE), check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Cargo wasm build failed with exit code {proc.returncode}")

    profile = "debug" if debug else "release"
    built = WASM_WORKSPACE / "target" / WASM_TARGET / profile / WASM_FILENAME
    if not built.is_file():
        raise FileNotFoundError(f"Expected built WASM binary not found: {built}")

    # Validate WASM binary magic header `\0asm`
    magic = built.read_bytes()[:4]
    if magic != b"\x00asm":
        raise RuntimeError(f"Invalid WASM magic header in {built}: {magic!r}")

    size = built.stat().st_size
    if not debug and max_bytes is not None and size > max_bytes:
        raise RuntimeError(
            f"{WASM_FILENAME} exceeds size budget: {size:,} bytes > {max_bytes:,} bytes"
        )

    final_path = built
    if not no_copy and out_dir is not None:
        final_path = _atomic_copy(built, out_dir, WASM_FILENAME)

    checksum = sha256_file(final_path)
    print(f"Built {WASM_FILENAME}: {final_path}")
    print(f"  Size:   {_format_size(size)}")
    print(f"  SHA256: {checksum}")
    return final_path


def verify_node_smoke(wasm_path: Path) -> dict[str, object]:
    """Run a live Node.js `WebAssembly.instantiate` smoke test against `wasm_path`."""
    node = shutil.which("node")
    if not node:
        raise RuntimeError("`node` not found on PATH; cannot run live Node.js WASM verification.")

    js = r"""
const fs = require('fs');
const bytes = fs.readFileSync(process.argv[1]);
(async () => {
  const { instance } = await WebAssembly.instantiate(bytes, {});
  const e = instance.exports;
  const required = [
    'memory', 'wasm_alloc', 'wasm_free', 'poe2_wasm_version', 'poe2_wasm_template_count',
    'poe2_wasm_graph_exchange_path', 'poe2_wasm_sim_boss_batch', 'poe2_wasm_sim_combat_batch',
    'poe2_wasm_moddb_eval_batch',
    'poe2_wasm_paste_init', 'poe2_wasm_paste_parse_item', 'poe2_wasm_paste_evaluate_upgrade'
  ];
  for (const name of required) {
    if (!(name in e)) throw new Error('Missing WASM export: ' + name);
  }
  const version = e.poe2_wasm_version();
  const templates = e.poe2_wasm_template_count();
  const raw = [
    'Item Class: Rings',
    'Rarity: Rare',
    'Entropy Band',
    'Amethyst Ring',
    '--------',
    'Item Level: 82',
    '--------',
    '+13% to Chaos Resistance (implicit)',
    '--------',
    '+78 to maximum Life',
    '+42% to Fire Resistance',
    'Adds 12 to 24 Lightning Damage to Attacks',
    'Exotic Unrecognized Quantum Stat',
    '--------',
    'Corrupted'
  ].join('\n');
  const enc = new TextEncoder().encode(raw);
  const inPtr = e.wasm_alloc(enc.length);
  new Uint8Array(e.memory.buffer, inPtr, enc.length).set(enc);
  const outCap = 32768;
  const outPtr = e.wasm_alloc(outCap);
  const n = e.poe2_wasm_paste_parse_item(inPtr, enc.length, outPtr, outCap);
  if (n <= 0) throw new Error('poe2_wasm_paste_parse_item failed with code ' + n);
  const jsonText = new TextDecoder().decode(new Uint8Array(e.memory.buffer, outPtr, n));
  e.wasm_free(inPtr, enc.length);
  e.wasm_free(outPtr, outCap);
  const parsed = JSON.parse(jsonText);
  console.log(JSON.stringify({
    version,
    templates,
    exports_count: Object.keys(e).length,
    name: parsed.name,
    base_name: parsed.base_name,
    corrupted: parsed.corrupted,
    mods_count: parsed.mods.length,
    unrecognized_lines: parsed.unrecognized_lines
  }));
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(
        [node, "-e", js, str(wasm_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Node.js WASM smoke test failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}"
        )
    result = json.loads(proc.stdout.strip())
    print("Node.js WebAssembly.instantiate smoke test PASSED:", json.dumps(result))
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build compact browser-ready poe2_accel.wasm (wasm32-unknown-unknown)."
    )
    parser.add_argument("--debug", action="store_true", help="Build debug profile instead of release.")
    parser.add_argument("--jobs", type=int, default=4, help="Max cargo build jobs (capped at 4).")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="Copy built .wasm here.")
    parser.add_argument("--no-copy", action="store_true", help="Keep .wasm only under target/.")
    parser.add_argument("--no-embed", action="store_true", help="Build without embedded paste_templates.bin.")
    parser.add_argument("--regenerate-trie", action="store_true", help="Regenerate paste_templates.bin first.")
    parser.add_argument("--pob-root", default=None, help="PoB2 Preview root when regenerating trie.")
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=DEFAULT_MAX_BYTES,
        help="Fail if release .wasm exceeds this byte budget (0 to disable).",
    )
    parser.add_argument("--verify-node", action="store_true", help="Run Node.js WebAssembly.instantiate smoke test.")
    args = parser.parse_args(argv)

    wasm_path = build_wasm_accel(
        debug=args.debug,
        jobs=args.jobs,
        out_dir=Path(args.out_dir) if args.out_dir else None,
        no_copy=args.no_copy,
        no_embed=args.no_embed,
        regenerate_trie=args.regenerate_trie,
        pob_root=Path(args.pob_root) if args.pob_root else None,
        max_bytes=args.max_bytes if args.max_bytes > 0 else None,
    )
    if args.verify_node:
        verify_node_smoke(wasm_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
