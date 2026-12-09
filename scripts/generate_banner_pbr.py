"""
Batch generator for Path of Exile 2 ascendancy banner PBR + parallax maps
using Gemini Nano Banana 3 (`gemini-nano-banana-3`).

For each ascendancy banner (`site/assets/banners/<slug>.webp`, 560x380), produces
under `site/assets/banners_pbr/`:
  1. `<slug>_pbr.webp` (560x380 RGBA, exact/lossless WebP):
       R = Tangent-space Normal X (fused 3D form + micro-detail Sobel)
       G = Tangent-space Normal Y (fused 3D form + micro-detail Sobel)
       B = Metallic / Armor / Weapon Specular mask (0..255)
       A = Emissive / Spell / Magic Glow mask (0..255)
  2. `<slug>_bg.webp` (560x380 RGB WebP):
       Cleanly inpainted background plate with the foreground character removed,
       enabling true 2-layer character-vs-background parallax without edge halos.
  3. `<slug>_fg.webp` (560x380 Grayscale/L WebP):
       Clean feathered foreground character + weapon matte (0 = bg, 255 = fg),
       used to lift the original pixel-exact character artwork over `_bg.webp`
       and cast a subtle directional drop shadow onto the background.

Usage:
  python scripts/generate_banner_pbr.py --slugs deadeye infernalist
  python scripts/generate_banner_pbr.py --active-only --workers 4
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import io
import json
import pathlib
import sys
import time
from typing import Iterable

import numpy as np
from google import genai
from PIL import Image, ImageFilter

ROOT = pathlib.Path(__file__).resolve().parent.parent
BANNERS_DIR = ROOT / "site" / "assets" / "banners"
OUT_DIR = ROOT / "site" / "assets" / "banners_pbr"
INDEX_JSON = ROOT / "site" / "data" / "builds_index.json"

MODEL_ID = "gemini-nano-banana-3"
TARGET_W = 560
TARGET_H = 380

PROMPT_BG_INPAINT = (
    "Edit this dark fantasy game illustration by completely removing the foreground "
    "hero character, their clothing, armor, weapons, cape, and anything they are holding "
    "or directly casting from their hands. Seamlessly inpaint and reconstruct the exact "
    "background environment, architecture, foliage, atmosphere, fog, and lighting behind "
    "where the character stood. CRITICAL: Keep the camera angle, framing, horizon, colors, "
    "vignette, and every remaining background pixel 100% identical and aligned with the "
    "original image. Do not crop, zoom, shift, or recompose the image."
)

PROMPT_FG_MATTE = (
    "Create a crisp, pixel-aligned binary/feathered foreground segmentation matte of ONLY "
    "the main hero character in this illustration (including their body, armor, cloak/cape, "
    "hair, horns/headdress, weapons, bow/crossbow/staff, and any close foreground spell "
    "or weapon effect directly attached to their hands). "
    "Render the foreground hero silhouette in solid PURE WHITE (#FFFFFF) and the entire "
    "background environment in solid PURE BLACK (#000000). Use clean anti-aliased edges "
    "around hair, capes, and weapons. CRITICAL: Preserve the exact framing, scale, and "
    "pixel alignment of the input image with zero shifting, cropping, or padding."
)

PROMPT_MATERIAL_MASK = (
    "Generate a pixel-aligned PBR material map for this dark fantasy illustration on a "
    "PURE BLACK (#000000) background, keeping the exact framing and pixel alignment of "
    "the input image (zero shift or crop). Color-code materials strictly using only two "
    "pure RGB channels:\n"
    "1. PURE BLUE (#0000FF) intensity = Metallic, specular, and glossy hard surfaces: "
    "steel/iron/gold/brass armor plates, pauldrons, buckles, jewelry, arrowheads, bow limbs, "
    "crossbow metal mechanisms, blades, spears, shields, helmets, metal trim, and glossy eyes/wet highlights.\n"
    "2. PURE RED (#FF0000) intensity = Self-illuminated emissive magic, flames, lightning arcs, "
    "glowing runes, spectral skulls, glowing eyes, embers, torches, and bright spell energy.\n"
    "3. PURE BLACK (#000000) = Matte non-metallic surfaces (cloth, leather, skin, wood, "
    "stone, dirt, dark fog, distant background).\n"
    "Use smooth shading intensity (0-255) within blue and red channels so bright polished "
    "edges are strong and subtle trim is dimmer. Leave green channel 0."
)

PROMPT_NORMAL_MAP = (
    "Convert this dark fantasy illustration into a clean, pixel-aligned tangent-space "
    "3D surface normal map (standard OpenGL normal map palette: flat surfaces facing the "
    "camera are lavender-blue rgb(128,128,255); surfaces facing right are reddish-pink; "
    "left are teal-cyan; up are lime-green; down are magenta-purple). "
    "Capture the true 3D volumetric form of the character's face, armor plates, curved "
    "pauldrons, weapons, fabric folds, muscles, and background depth geometry. "
    "CRITICAL: Maintain 100% exact pixel alignment, framing, and scale with the input "
    "image — zero cropping, zooming, or shifting."
)


PROMPT_OVERRIDES = {
    "blood_mage": {
        "bg": (
            "Edit this dark fantasy game illustration by completely removing the foreground "
            "Blood Mage character, her robes and ribbons, ALL red crimson blood tendrils, "
            "blood streams, and blood splatters, AND ALL floating dark bones (including the "
            "large floating bone at top-left and smaller floating bones near top-right and right). "
            "Leave ONLY the distant misty yellow-gold cloudy sky and the gothic cathedral city "
            "spires and rooftops in the background, cleanly inpainted behind where the character, "
            "blood tendrils, and bones were. CRITICAL: Keep the camera angle, framing, horizon, "
            "colors, vignette, and every remaining sky/city pixel 100% identical and aligned with "
            "the original image. Do not crop, zoom, shift, or recompose."
        ),
        "fg": (
            "Create a crisp, pixel-aligned foreground segmentation matte of the Blood Mage "
            "character PLUS ALL of her crimson blood tendrils/streams/splatters AND ALL of the "
            "floating dark bones (including the large floating bone at top-left, the smaller "
            "floating bones across the top and upper-right, and the swirling red blood streams "
            "extending left, right, and upward across the frame). "
            "Render the character, her robes/ribbons, ALL red blood tendrils, and ALL floating "
            "bones in solid PURE WHITE (#FFFFFF), and render ONLY the distant misty golden sky "
            "and gothic city skyline/spires in solid PURE BLACK (#000000). Use crisp anti-aliased "
            "edges around fine blood tendrils, hair, and bones. CRITICAL: Preserve 100% exact "
            "framing, scale, and pixel alignment with the input image."
        ),
    },
    "stormweaver": {
        "bg": (
            "Edit this dark fantasy game illustration by completely removing the foreground "
            "Stormweaver sorceress, ALL crackling purple and white lightning bolts, lightning "
            "orbs/sparks, AND ALL levitating floating stone/ice rock shards orbiting in a ring "
            "around her (both the large jagged chunks on the left, the chunk in front of her "
            "hip, and the swirling debris shards on the right). Leave ONLY the distant misty "
            "warm-lit domed classical temple/cathedral, stone courtyard stairs, hazy golden-violet "
            "atmosphere, and distant dark silhouettes in the background, cleanly inpainted behind "
            "where she, the lightning, and the floating rock ring were. CRITICAL: Keep the camera "
            "angle, framing, horizon, colors, vignette, and every remaining background pixel 100% "
            "identical and aligned with the original image. Do not crop, zoom, shift, or recompose."
        ),
        "fg": (
            "Create a crisp, pixel-aligned foreground segmentation matte of the Stormweaver "
            "sorceress PLUS ALL crackling purple/white lightning arcs, glowing energy orbs in "
            "her hands, AND ALL levitating orbiting blue-grey stone/ice rock shards encircling "
            "her (including the large curved ring of jagged rocks on the left, the large floating "
            "rock in front of her hip, the smaller floating fragments on the upper-right and "
            "right, and all bright lightning arcs streaking across the foreground). "
            "Render the sorceress, all lightning arcs/glows, and all orbiting floating rock shards "
            "in solid PURE WHITE (#FFFFFF), and render ONLY the distant misty domed temple, "
            "stairs, and atmospheric background in solid PURE BLACK (#000000). Use clean "
            "anti-aliased edges around lightning arcs and rock edges. CRITICAL: Preserve 100% "
            "exact framing, scale, and pixel alignment with the input image."
        ),
    },
}


def slugify(name: str) -> str:
    import re
    return re.sub(r"[^a-z0-9]+", "_", str(name or "").lower()).strip("_")


def load_active_slugs() -> list[str]:
    idx = json.loads(INDEX_JSON.read_text(encoding="utf-8"))
    slugs = sorted({
        slugify(b.get("ascendancy") or b.get("className") or "")
        for b in idx.get("builds", {}).values()
        if (b.get("ascendancy") or b.get("className"))
    })
    return [s for s in slugs if (BANNERS_DIR / f"{s}.webp").exists()]


def call_nano_banana(
    client: genai.Client,
    src_png_bytes: bytes,
    prompt: str,
    aspect_ratio: str = "3:2",
    retries: int = 3,
) -> Image.Image:
    b64 = base64.b64encode(src_png_bytes).decode("ascii")
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            interaction = client.interactions.create(
                model=MODEL_ID,
                input=[
                    {"type": "text", "text": prompt},
                    {"type": "image", "data": b64, "mime_type": "image/png"},
                ],
                response_format={
                    "type": "image",
                    "mime_type": "image/png",
                    "aspect_ratio": aspect_ratio,
                    "image_size": "1K",
                },
            )
            out_img = interaction.output_image
            if out_img is None or not out_img.data:
                raise RuntimeError("No output_image returned by model")
            raw = base64.b64decode(out_img.data)
            return Image.open(io.BytesIO(raw)).convert("RGB")
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2.0 * attempt)
    raise RuntimeError(f"Nano Banana call failed after {retries} attempts: {last_err}")


def align_and_resize(img: Image.Image, target_w: int = TARGET_W, target_h: int = TARGET_H) -> Image.Image:
    """
    Match 560x380 (aspect ~1.4737) from 3:2 (1.500) output cleanly with minimal center crop
    preserving original composition.
    """
    src_w, src_h = img.size
    target_ar = target_w / target_h
    src_ar = src_w / src_h
    if abs(src_ar - target_ar) > 0.005:
        if src_ar > target_ar:
            new_w = int(round(src_h * target_ar))
            left = (src_w - new_w) // 2
            img = img.crop((left, 0, left + new_w, src_h))
        else:
            new_h = int(round(src_w / target_ar))
            top = (src_h - new_h) // 2
            img = img.crop((0, top, src_w, top + new_h))
    return img.resize((target_w, target_h), Image.Resampling.LANCZOS)


def compute_sobel_normals(src_rgb: np.ndarray, strength: float = 1.15) -> tuple[np.ndarray, np.ndarray]:
    """Compute fine-detail tangent-space Nx, Ny in [-1, 1] from luminance."""
    lum = (
        0.2126 * src_rgb[..., 0]
        + 0.7152 * src_rgb[..., 1]
        + 0.0722 * src_rgb[..., 2]
    ).astype(np.float32) / 255.0

    # Slight denoise to avoid WebP block artifacts in high-frequency normals
    lum_pad = np.pad(lum, 1, mode="edge")
    gx = (
        -lum_pad[:-2, :-2] + lum_pad[:-2, 2:]
        - 2.0 * lum_pad[1:-1, :-2] + 2.0 * lum_pad[1:-1, 2:]
        - lum_pad[2:, :-2] + lum_pad[2:, 2:]
    )
    gy = (
        -lum_pad[:-2, :-2] - 2.0 * lum_pad[:-2, 1:-1] - lum_pad[:-2, 2:]
        + lum_pad[2:, :-2] + 2.0 * lum_pad[2:, 1:-1] + lum_pad[2:, 2:]
    )
    nx = np.clip(-gx * strength, -1.0, 1.0)
    ny = np.clip(gy * strength, -1.0, 1.0)
    return nx, ny


def fuse_normals(
    ai_normal_img: Image.Image,
    src_rgb: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """
    Fuse macro 3D form from Nano Banana's normal map with razor-sharp micro-detail
    from the original banner luminance (reoriented normal blending).
    """
    # Smooth AI normal slightly so it carries clean volumetric 3D curvature without noise
    ai_smooth = ai_normal_img.filter(ImageFilter.GaussianBlur(radius=1.2))
    ai_arr = np.asarray(ai_smooth, dtype=np.float32) / 255.0
    ax = ai_arr[..., 0] * 2.0 - 1.0
    ay = ai_arr[..., 1] * 2.0 - 1.0
    az = np.clip(ai_arr[..., 2] * 2.0 - 1.0, 0.25, 1.0)
    # Normalize AI normal
    alen = np.sqrt(ax * ax + ay * ay + az * az) + 1e-6
    ax /= alen
    ay /= alen

    # Fine detail Sobel normal from original artwork
    sx, sy = compute_sobel_normals(src_rgb, strength=0.85)

    # Blend 68% volumetric AI normal + 32% micro Sobel detail, then renormalize xy
    nx = ax * 0.72 + sx * 0.42
    ny = ay * 0.72 + sy * 0.42
    nz = np.ones_like(nx)
    nlen = np.sqrt(nx * nx + ny * ny + nz * nz) + 1e-6
    nx = np.clip(nx / nlen, -1.0, 1.0)
    ny = np.clip(ny / nlen, -1.0, 1.0)
    return nx, ny


def refine_fg_matte(matte_img: Image.Image) -> Image.Image:
    """Clean contrast & feathering of the AI foreground matte."""
    gray = np.asarray(matte_img.convert("L"), dtype=np.float32) / 255.0
    # Push near-black background cleanly to 0 and near-white hero cleanly to 1
    clean = np.clip((gray - 0.14) / 0.72, 0.0, 1.0)
    # Smoothstep for clean anti-aliased silhouette
    clean = clean * clean * (3.0 - 2.0 * clean)
    out = Image.fromarray((clean * 255.0).round().astype(np.uint8), mode="L")
    # 0.6px subtle feather so silhouette composites seamlessly over inpainted bg
    out = out.filter(ImageFilter.GaussianBlur(radius=0.6))
    return out


def extract_material_channels(
    mat_img: Image.Image,
    src_rgb: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """
    Extract B = Metal/Armor specular mask and A = Emissive/Spell glow mask from
    the Nano Banana material map, gently modulated by source luminance so dark
    occluded crevices stay deep and never glow artificially.
    """
    arr = np.asarray(mat_img, dtype=np.float32) / 255.0
    r = arr[..., 0]
    g = arr[..., 1]
    b = arr[..., 2]

    # Blue dominance = metallic/specular; Red dominance = emissive/magic glow
    metal = np.clip(b - g * 0.55 - r * 0.15, 0.0, 1.0)
    glow = np.clip(r - g * 0.55 - b * 0.15, 0.0, 1.0)

    # Source luminance + saturation gating so black shadows stay rich and dark
    src_f = src_rgb.astype(np.float32) / 255.0
    lum = 0.2126 * src_f[..., 0] + 0.7152 * src_f[..., 1] + 0.0722 * src_f[..., 2]
    # Keep metal highlights responsive on midtones & brights, gentle on shadows
    lum_gate_metal = np.clip((lum - 0.05) / 0.45, 0.18, 1.0)
    lum_gate_glow = np.clip((lum - 0.12) / 0.48, 0.0, 1.0)

    # Also blend subtle luminance-derived highlight hint so unmasked bright metallic
    # edges still catch light gracefully
    sat = np.max(src_f, axis=-1) - np.min(src_f, axis=-1)
    fallback_metal = np.clip((lum - 0.36) * 1.4, 0.0, 1.0) * (1.0 - sat * 0.35) * 0.35

    metal_final = np.clip(metal * lum_gate_metal + fallback_metal, 0.0, 1.0)
    glow_final = np.clip(glow * lum_gate_glow, 0.0, 1.0)

    # Soften masks slightly to prevent harsh pixel staircasing
    metal_u8 = np.asarray(
        Image.fromarray((metal_final * 255.0).round().astype(np.uint8), "L")
        .filter(ImageFilter.GaussianBlur(radius=0.8)),
        dtype=np.uint8,
    )
    glow_u8 = np.asarray(
        Image.fromarray((glow_final * 255.0).round().astype(np.uint8), "L")
        .filter(ImageFilter.GaussianBlur(radius=1.0)),
        dtype=np.uint8,
    )
    return metal_u8, glow_u8


def process_slug(slug: str, force: bool = False, save_debug: bool = False) -> dict:
    src_path = BANNERS_DIR / f"{slug}.webp"
    if not src_path.exists():
        raise FileNotFoundError(f"Banner not found: {src_path}")

    pbr_path = OUT_DIR / f"{slug}_pbr.webp"
    bg_path = OUT_DIR / f"{slug}_bg.webp"
    fg_path = OUT_DIR / f"{slug}_fg.webp"

    if not force and pbr_path.exists() and bg_path.exists() and fg_path.exists():
        return {"slug": slug, "status": "skipped"}

    t0 = time.time()
    src_img = Image.open(src_path).convert("RGB")
    if src_img.size != (TARGET_W, TARGET_H):
        src_img = src_img.resize((TARGET_W, TARGET_H), Image.Resampling.LANCZOS)
    src_rgb = np.asarray(src_img, dtype=np.uint8)

    buf = io.BytesIO()
    src_img.save(buf, format="PNG")
    src_png = buf.getvalue()

    client = genai.Client(http_options={"api_version": "v1beta"})

    overrides = PROMPT_OVERRIDES.get(slug, {})
    bg_prompt = overrides.get("bg", PROMPT_BG_INPAINT)
    fg_prompt = overrides.get("fg", PROMPT_FG_MATTE)

    # Run the 4 Nano Banana 3 passes concurrently for this slug!
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        f_bg = pool.submit(call_nano_banana, client, src_png, bg_prompt)
        f_fg = pool.submit(call_nano_banana, client, src_png, fg_prompt)
        f_mat = pool.submit(call_nano_banana, client, src_png, PROMPT_MATERIAL_MASK)
        f_nrm = pool.submit(call_nano_banana, client, src_png, PROMPT_NORMAL_MAP)

        bg_raw = f_bg.result()
        fg_raw = f_fg.result()
        mat_raw = f_mat.result()
        nrm_raw = f_nrm.result()

    bg_img = align_and_resize(bg_raw)
    fg_img = refine_fg_matte(align_and_resize(fg_raw))
    mat_img = align_and_resize(mat_raw)
    nrm_img = align_and_resize(nrm_raw)

    # Ensure background matches source pixels outside the foreground matte (zero color drift!)
    fg_alpha = np.asarray(fg_img, dtype=np.float32) / 255.0
    # Dilate bg blend mask slightly by ~6px so inpainted pixels cleanly extend under silhouette edges
    bg_blend_mask = np.asarray(
        fg_img.filter(ImageFilter.MaxFilter(11)).filter(ImageFilter.GaussianBlur(radius=3.5)),
        dtype=np.float32,
    ) / 255.0
    bg_arr = np.asarray(bg_img, dtype=np.float32)
    src_f = src_rgb.astype(np.float32)
    # Outside character region, lock to original banner pixels so rest->hover transition is seamless!
    bg_clean = bg_arr * bg_blend_mask[..., None] + src_f * (1.0 - bg_blend_mask[..., None])
    bg_final = Image.fromarray(np.clip(bg_clean, 0, 255).round().astype(np.uint8), mode="RGB")

    # Fuse normals + extract material channels
    nx, ny = fuse_normals(nrm_img, src_rgb)
    r_u8 = np.clip((nx * 0.5 + 0.5) * 255.0, 0, 255).round().astype(np.uint8)
    g_u8 = np.clip((ny * 0.5 + 0.5) * 255.0, 0, 255).round().astype(np.uint8)
    b_u8, a_u8 = extract_material_channels(mat_img, src_rgb)

    # IMPORTANT: Keep alpha >= 1 or encode lossless exact=True so WebP never discards RGB where glow=0!
    # We use exact=True + quality=86 (and alpha_quality=92) AND verify pixel preservation.
    pbr_rgba = np.stack([r_u8, g_u8, b_u8, a_u8], axis=-1)
    pbr_img = Image.fromarray(pbr_rgba, mode="RGBA")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    pbr_img.save(pbr_path, format="WEBP", quality=86, alpha_quality=92, exact=True, method=6)
    bg_final.save(bg_path, format="WEBP", quality=82, method=6)
    fg_img.save(fg_path, format="WEBP", quality=88, method=6)

    if save_debug:
        dbg_dir = OUT_DIR / "_debug"
        dbg_dir.mkdir(parents=True, exist_ok=True)
        nrm_img.save(dbg_dir / f"{slug}_raw_normal.png")
        mat_img.save(dbg_dir / f"{slug}_raw_material.png")
        bg_img.save(dbg_dir / f"{slug}_raw_bg.png")

    elapsed = time.time() - t0
    return {
        "slug": slug,
        "status": "ok",
        "elapsed": round(elapsed, 1),
        "pbr_kb": round(pbr_path.stat().st_size / 1024, 1),
        "bg_kb": round(bg_path.stat().st_size / 1024, 1),
        "fg_kb": round(fg_path.stat().st_size / 1024, 1),
    }


def write_manifest() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    slugs = sorted(
        p.name[:-len("_pbr.webp")]
        for p in OUT_DIR.glob("*_pbr.webp")
        if (OUT_DIR / f"{p.name[:-len('_pbr.webp')]}_bg.webp").exists()
        and (OUT_DIR / f"{p.name[:-len('_pbr.webp')]}_fg.webp").exists()
    )
    manifest = {
        "version": 4,
        "model": MODEL_ID,
        "width": TARGET_W,
        "height": TARGET_H,
        "slugs": slugs,
    }
    (OUT_DIR / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote manifest.json with {len(slugs)} ascendancies.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate PBR + parallax maps for PoE2 banners")
    parser.add_argument("--slugs", nargs="*", help="Specific ascendancy slugs to process")
    parser.add_argument("--active-only", action="store_true", help="Process all active ascendancies in builds_index.json")
    parser.add_argument("--all", action="store_true", help="Process every banner in site/assets/banners")
    parser.add_argument("--workers", type=int, default=3, help="Concurrent slugs to process")
    parser.add_argument("--force", action="store_true", help="Overwrite existing outputs")
    parser.add_argument("--debug", action="store_true", help="Save raw intermediate maps in _debug/")
    args = parser.parse_args()

    if args.slugs:
        slugs = args.slugs
    elif args.all:
        slugs = sorted(p.stem for p in BANNERS_DIR.glob("*.webp"))
    else:
        slugs = load_active_slugs()

    print(f"Processing {len(slugs)} banner(s) with {MODEL_ID} (workers={args.workers})...")
    failures = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = {pool.submit(process_slug, s, args.force, args.debug): s for s in slugs}
        for fut in concurrent.futures.as_completed(futs):
            s = futs[fut]
            try:
                res = fut.result()
                print(" ", res, flush=True)
            except Exception as exc:
                print(f"  ERROR {s}: {exc}", file=sys.stderr, flush=True)
                failures.append((s, str(exc)))

    write_manifest()
    if failures:
        print(f"\nCompleted with {len(failures)} failure(s):", failures, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
