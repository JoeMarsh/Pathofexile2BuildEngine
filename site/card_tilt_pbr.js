/**
 * Pooled WebGL 3D Card Tilt + True Matte-vs-Metal PBR Relighting + Separated Character Parallax
 * for poeengine.com build cards.
 *
 * Aesthetic: Dark Gothic PoE2 — Matte obsidian & fabric, forged-metal armor/weapon glints,
 * selective spell glow, and crisp 2-layer character-vs-background parallax. Zero plastic film.
 *
 * Performance & Browser Guarantees:
 * - Strictly AT MOST 1 WebGL context across the entire page (pooled single <canvas>).
 * - ZERO GPU / requestAnimationFrame loops when cards are idle (resting cards are pure static CSS).
 * - Automatic 3x3 Sobel normal + luminance/contrast specular fallback when PBR maps are unavailable.
 * - Automatic CSS-only specular fallback if WebGL is unavailable.
 * - Respects `prefers-reduced-motion: reduce` and disables tilt/parallax on coarse-pointer (touch) devices.
 */

// Spring physics tuned for silky 3D banner parallax & directional lighting (card stays rock-steady)
const SPRING_K = 180.0;
const SPRING_DAMP = 21.0;
const ACTIVE_IN_RATE = 11.0;
const ACTIVE_OUT_RATE = 7.2;

const PBR_BASE_URL = "./assets/banners_pbr";
const PBR_ASSET_VERSION = 5;

// All 27 active PoE2 1.0 ascendancies pre-registered so hover never misses PBR/parallax due to cache/race
const BUILTIN_PBR_SLUGS = [
  "abyssal_lich",
  "acolyte_of_chayula",
  "amazon",
  "assassin",
  "blood_mage",
  "chronomancer",
  "deadeye",
  "disciple_of_varashta",
  "gemling_legionnaire",
  "infernalist",
  "infiltrator",
  "invoker",
  "knight",
  "lich",
  "martial_artist",
  "master_at_arms",
  "oracle",
  "pathfinder",
  "ritualist",
  "shaman",
  "smith_of_kitava",
  "spirit_walker",
  "stormweaver",
  "tactician",
  "titan",
  "warbringer",
  "witchhunter",
];

const VERT_SRC = `
attribute vec2 aPos;
varying vec2 vUv;
void main() {
  vUv = aPos * 0.5 + 0.5;
  vUv.y = 1.0 - vUv.y;
  gl_Position = vec4(aPos, 0.0, 1.0);
}
`;

const FRAG_SRC = `
precision highp float;

varying vec2 vUv;

uniform sampler2D uColorTex;
uniform sampler2D uPbrTex;
uniform sampler2D uBgTex;
uniform sampler2D uFgTex;

uniform vec2 uTilt;         // normalized (tx, ty) in [-1, 1]
uniform float uActive;      // 0.0 (rest) -> 1.0 (hovered)
uniform float uHasPbr;      // 1.0 if packed RGBA normal+metal+glow map loaded
uniform float uHasParallax; // 1.0 if separated bg + fg matte loaded
uniform vec3 uAccent;       // build element/accent color in sRGB [0..1]
uniform float uTierBoost;   // subtle rank/tier multiplier (~0.86 .. 1.18)
uniform vec2 uUvOffset;     // exact CSS object-fit:cover + object-position UV offset
uniform vec2 uUvScale;      // exact CSS object-fit:cover UV scale
uniform vec2 uTexelSize;    // 1.0 / vec2(imgW, imgH)

float luma(vec3 c) {
  return dot(c, vec3(0.2126, 0.7152, 0.0722));
}

vec3 applyRestingGrade(vec3 c, float active) {
  // Exact match to resting CSS .bc-banner-img filter: brightness(0.86) contrast(1.06) saturate(1.05)
  // Deep gothic shadows stay rich on hover (no milky shadow lift).
  float br = mix(0.86, 0.93, active);
  float ct = mix(1.06, 1.09, active);
  float sat = mix(1.05, 1.08, active);
  vec3 outC = c * br;
  outC = (outC - 0.5) * ct + 0.5;
  float g = luma(outC);
  outC = mix(vec3(g), outC, sat);
  return clamp(outC, 0.0, 1.0);
}

vec2 toCoverUv(vec2 screenUv, float zoom) {
  vec2 centered = (screenUv - 0.5) / zoom + 0.5;
  return uUvOffset + centered * uUvScale;
}

vec3 sobelNormal(vec2 uv) {
  vec2 t = uTexelSize * 1.15;
  float tl = luma(texture2D(uColorTex, clamp(uv + vec2(-t.x, -t.y), 0.001, 0.999)).rgb);
  float tc = luma(texture2D(uColorTex, clamp(uv + vec2( 0.0, -t.y), 0.001, 0.999)).rgb);
  float tr = luma(texture2D(uColorTex, clamp(uv + vec2( t.x, -t.y), 0.001, 0.999)).rgb);
  float ml = luma(texture2D(uColorTex, clamp(uv + vec2(-t.x,  0.0), 0.001, 0.999)).rgb);
  float mr = luma(texture2D(uColorTex, clamp(uv + vec2( t.x,  0.0), 0.001, 0.999)).rgb);
  float bl = luma(texture2D(uColorTex, clamp(uv + vec2(-t.x,  t.y), 0.001, 0.999)).rgb);
  float bc = luma(texture2D(uColorTex, clamp(uv + vec2( 0.0,  t.y), 0.001, 0.999)).rgb);
  float br = luma(texture2D(uColorTex, clamp(uv + vec2( t.x,  t.y), 0.001, 0.999)).rgb);

  float gx = -tl - 2.0 * ml - bl + tr + 2.0 * mr + br;
  float gy = -tl - 2.0 * tc - tr + bl + 2.0 * bc + br;

  float normalScale = 1.15;
  return normalize(vec3(-gx * normalScale, gy * normalScale, 0.85));
}

void main() {
  // Subtle zoom while hovered keeps 2-layer parallax UV shifts safely inside frame bounds
  float hoverZoom = mix(1.0, 1.055, uActive);
  vec2 baseUv = toCoverUv(vUv, hoverZoom);

  // Synced virtual light vector per spec
  vec3 L = normalize(vec3(-uTilt.x * 1.45 + 0.18, uTilt.y * 1.45 + 0.32, 0.72));
  vec3 V = vec3(0.0, 0.0, 1.0);
  vec3 H = normalize(L + V);

  vec3 albedo;
  vec2 samplePbrUv = baseUv;
  float fgAlpha = 0.0;
  float fgEdgeRim = 0.0;

  if (uHasParallax > 0.5) {
    // 2-layer separated character parallax:
    // Background recedes cleanly; original pixel-exact hero shifts forward with crisp stereo depth!
    vec2 bgShift = vec2(uTilt.x * 0.011, uTilt.y * 0.015) * uActive;
    vec2 fgShift = vec2(-uTilt.x * 0.025, -uTilt.y * 0.032) * uActive;

    vec2 bgUv = clamp(baseUv + bgShift, 0.001, 0.999);
    vec2 fgUv = clamp(baseUv + fgShift, 0.001, 0.999);

    vec3 bgCol = texture2D(uBgTex, bgUv).rgb;
    vec3 fgCol = texture2D(uColorTex, fgUv).rgb;
    fgAlpha = texture2D(uFgTex, fgUv).r;

    // Directional cast shadow from separated hero onto the inpainted background behind them
    vec2 shadowUv = clamp(bgUv + vec2(-L.x * 0.018, L.y * 0.018) * uActive, 0.001, 0.999);
    float shadowMask = texture2D(uFgTex, shadowUv).r;
    bgCol *= (1.0 - shadowMask * 0.48 * uActive);

    // Subtle depth separation: background recedes gently while hero stays vivid & crisp
    bgCol *= mix(1.0, 0.86, uActive);
    fgCol *= mix(1.0, 1.05, uActive);

    albedo = mix(bgCol, fgCol, fgAlpha);
    samplePbrUv = mix(bgUv, fgUv, step(0.35, fgAlpha));

    // Fine directional rim light strictly on the hero silhouette edge facing the virtual light
    float fgL = texture2D(uFgTex, clamp(fgUv - vec2(L.x, -L.y) * uTexelSize * 3.5, 0.001, 0.999)).r;
    fgEdgeRim = clamp((fgAlpha - fgL) * 2.1, 0.0, 1.0) * fgAlpha;
  } else {
    // Fallback single-layer subtle parallax (+/-4px max inside frame)
    vec2 shift = vec2(-uTilt.x * 0.010, -uTilt.y * 0.014) * uActive;
    samplePbrUv = clamp(baseUv + shift, 0.001, 0.999);
    albedo = texture2D(uColorTex, samplePbrUv).rgb;
  }

  vec3 graded = applyRestingGrade(albedo, uActive);
  vec3 linBase = pow(max(graded, vec3(0.0001)), vec3(2.2));

  // Surface normal & selective metallic / emissive masks
  vec3 N;
  float metalMask;
  float glowMask;

  if (uHasPbr > 0.5) {
    vec4 pbr = texture2D(uPbrTex, samplePbrUv);
    vec2 nxy = (pbr.rg * 2.0 - 1.0) * 1.35;
    N = normalize(vec3(nxy.x, nxy.y, 0.80));
    // Lift subtle metallic markings on darker ascendancies while keeping matte skin/cloth strictly 0
    metalMask = smoothstep(0.06, 0.68, pbr.b);
    glowMask = smoothstep(0.05, 0.72, pbr.a);
  } else {
    N = sobelNormal(samplePbrUv);
    float lum = luma(albedo);
    float warmCool = abs(albedo.r - albedo.b);
    float sat = max(max(albedo.r, albedo.g), albedo.b) - min(min(albedo.r, albedo.g), albedo.b);
    metalMask = smoothstep(0.34, 0.78, lum) * (0.55 + 0.45 * warmCool);
    glowMask = smoothstep(0.50, 0.90, lum) * smoothstep(0.22, 0.68, sat) * 0.55;
  }

  // Linear-space directional PBR relighting:
  // Matte surfaces (cloth/skin/stone) get subtle sculpted directional lighting ONLY — ZERO plastic gloss!
  // Forged metal surfaces (weapons/armor/trim) get crisp, tight, albedo-tinted metallic glints!
  float NdotL = max(dot(N, L), 0.0);
  float NdotH = max(dot(N, H), 0.0);

  // Sculpted directional relief on hero & environment (preserves deep obsidian shadows!)
  float reliefRange = mix(0.18, 0.30, fgAlpha);
  float diffuseMod = mix(1.0, (1.0 - reliefRange * 0.48) + reliefRange * 1.15 * NdotL, uActive);
  vec3 litBase = linBase * diffuseMod;

  // Build accent blended 35% with warm white (#FFF5DC)
  vec3 warmWhite = vec3(1.0, 0.961, 0.863);
  vec3 accentLin = pow(clamp(uAccent, 0.0, 1.0), vec3(2.2));
  vec3 warmWhiteLin = pow(warmWhite, vec3(2.2));
  vec3 lightTint = mix(accentLin, warmWhiteLin, 0.35);

  // True metallic conductor reflectance: metals reflect their own surface tint + light tint (never white plastic!)
  vec3 metalTint = mix(linBase * 2.2 + vec3(0.06), lightTint, 0.52);

  // Tight, crisp forged-metal glint strictly masked by metalMask (ZERO broad specular on skin/cloth!)
  float specEdge = pow(NdotH, 34.0) * 0.48 + pow(NdotH, 92.0) * 1.35;
  vec2 lightSpot = vec2(0.5 - uTilt.x * 0.34, 0.46 - uTilt.y * 0.30);
  float spotFalloff = exp(-dot(vUv - lightSpot, vUv - lightSpot) * 2.4);
  float specGate = mix(0.42, 1.25, spotFalloff);

  // Protect deep blacks so shadows never wash out
  float shadowProtect = smoothstep(0.025, 0.18, luma(graded));
  vec3 specEnergy = metalTint * specEdge * metalMask * specGate * shadowProtect * uTierBoost * 1.05;

  // Crisp subtle silhouette rim light on the separated hero edge facing the virtual light
  if (uHasParallax > 0.5) {
    specEnergy += lightTint * fgEdgeRim * (0.22 + 0.18 * uTierBoost) * specGate;
  }

  // Selective emissive spell / flame / rune glow bloom (flames, eyes, lightning, magic)
  float glowPulse = 0.36 + 0.34 * (0.5 + 0.5 * NdotL);
  vec3 glowColor = mix(linBase * 1.65 + vec3(0.05), lightTint, 0.25);
  vec3 emissiveEnergy = glowColor * glowMask * glowPulse * uTierBoost * 0.72;

  // Shadow-preserving soft highlight roll-off:
  // Keeps dark gothic blacks 100% obsidian (zero milky lift!) while rolling off bright metal/magic glints cleanly.
  vec3 addedLight = specEnergy + emissiveEnergy;
  vec3 rolledLight = (addedLight / (addedLight + vec3(0.65))) * 1.18;
  vec3 toneMapped = litBase + rolledLight;
  // Gentle shoulder compression strictly above 0.85 so nothing blows out to harsh solid white
  vec3 shoulder = mix(toneMapped, (toneMapped / (toneMapped + vec3(0.45))) * 1.32, smoothstep(vec3(0.75), vec3(1.4), toneMapped));

  vec3 finalLin = mix(linBase, shoulder, uActive);
  vec3 finalSrgb = pow(max(finalLin, vec3(0.0)), vec3(1.0 / 2.2));

  gl_FragColor = vec4(clamp(finalSrgb, 0.0, 1.0), 1.0);
}
`;

function hexToRgb01(hex) {
  const clean = String(hex || "#e5b962").trim().replace(/^#/, "");
  if (clean.length === 3) {
    return [
      parseInt(clean[0] + clean[0], 16) / 255,
      parseInt(clean[1] + clean[1], 16) / 255,
      parseInt(clean[2] + clean[2], 16) / 255,
    ];
  }
  if (clean.length >= 6) {
    return [
      parseInt(clean.slice(0, 2), 16) / 255,
      parseInt(clean.slice(2, 4), 16) / 255,
      parseInt(clean.slice(4, 6), 16) / 255,
    ];
  }
  return [0.898, 0.725, 0.384];
}

function parseObjectPosition(str) {
  const parts = String(str || "50% 18%").trim().split(/\s+/);
  const parseAxis = (tok, fallback) => {
    if (!tok) return fallback;
    if (tok === "left" || tok === "top") return 0;
    if (tok === "center") return 0.5;
    if (tok === "right" || tok === "bottom") return 1;
    const m = tok.match(/^(-?\d+(?:\.\d+)?)%$/);
    if (m) return Math.max(0, Math.min(1, parseFloat(m[1]) / 100));
    return fallback;
  };
  return [parseAxis(parts[0], 0.5), parseAxis(parts[1], 0.18)];
}

/**
 * Single pooled WebGL renderer shared across the entire page.
 * Creates at most ONE WebGL context ever, and caches textures by URL.
 */
class PooledBannerPbrRenderer {
  constructor() {
    this.canvas = document.createElement("canvas");
    this.canvas.className = "bc-pbr-canvas";
    this.canvas.setAttribute("aria-hidden", "true");
    this.gl = null;
    this.program = null;
    this.uniforms = {};
    this.textures = new Map(); // url -> { tex, ready, failed, width, height }
    this.dummyTex = null;
    this.available = false;
    this.attachedBanner = null;
    this.contextLost = false;
    this._initGl();
  }

  _initGl() {
    let gl = null;
    try {
      gl = this.canvas.getContext("webgl", {
        alpha: false,
        antialias: false,
        depth: false,
        stencil: false,
        powerPreference: "high-performance",
        preserveDrawingBuffer: false,
      });
    } catch {
      gl = null;
    }
    if (!gl) {
      this.available = false;
      document.documentElement.classList.add("no-webgl-pbr");
      return;
    }

    this.gl = gl;
    this.canvas.addEventListener("webglcontextlost", (e) => {
      e.preventDefault();
      this.contextLost = true;
      this.detach();
    });
    this.canvas.addEventListener("webglcontextrestored", () => {
      this.contextLost = false;
      this.textures.clear();
      this._buildPipeline();
    });

    this._buildPipeline();
  }

  _compileShader(type, src) {
    const gl = this.gl;
    const sh = gl.createShader(type);
    gl.shaderSource(sh, src);
    gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
      console.warn("[card_tilt_pbr] Shader compile error:", gl.getShaderInfoLog(sh));
      gl.deleteShader(sh);
      return null;
    }
    return sh;
  }

  _buildPipeline() {
    const gl = this.gl;
    const vs = this._compileShader(gl.VERTEX_SHADER, VERT_SRC);
    const fs = this._compileShader(gl.FRAGMENT_SHADER, FRAG_SRC);
    if (!vs || !fs) {
      this.available = false;
      document.documentElement.classList.add("no-webgl-pbr");
      return;
    }
    const prog = gl.createProgram();
    gl.attachShader(prog, vs);
    gl.attachShader(prog, fs);
    gl.linkProgram(prog);
    gl.deleteShader(vs);
    gl.deleteShader(fs);
    if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
      console.warn("[card_tilt_pbr] Program link error:", gl.getProgramInfoLog(prog));
      this.available = false;
      document.documentElement.classList.add("no-webgl-pbr");
      return;
    }

    this.program = prog;
    gl.useProgram(prog);

    const buf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buf);
    gl.bufferData(
      gl.ARRAY_BUFFER,
      new Float32Array([-1, -1, 1, -1, -1, 1, -1, 1, 1, -1, 1, 1]),
      gl.STATIC_DRAW
    );
    const aPos = gl.getAttribLocation(prog, "aPos");
    gl.enableVertexAttribArray(aPos);
    gl.vertexAttribPointer(aPos, 2, gl.FLOAT, false, 0, 0);

    const names = [
      "uColorTex", "uPbrTex", "uBgTex", "uFgTex",
      "uTilt", "uActive", "uHasPbr", "uHasParallax",
      "uAccent", "uTierBoost", "uUvOffset", "uUvScale", "uTexelSize",
    ];
    this.uniforms = {};
    for (const n of names) {
      this.uniforms[n] = gl.getUniformLocation(prog, n);
    }

    const dt = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, dt);
    gl.texImage2D(
      gl.TEXTURE_2D, 0, gl.RGBA, 1, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE,
      new Uint8Array([128, 128, 0, 0])
    );
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    this.dummyTex = dt;

    this.available = true;
    document.documentElement.classList.remove("no-webgl-pbr");
  }

  _uploadTexture(url, imgEl, isLinearData = false) {
    const gl = this.gl;
    const tex = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, tex);
    gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, false);
    gl.pixelStorei(gl.UNPACK_PREMULTIPLY_ALPHA_WEBGL, false);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, imgEl);
    const entry = {
      tex,
      ready: true,
      failed: false,
      width: imgEl.naturalWidth || 560,
      height: imgEl.naturalHeight || 380,
      isLinearData,
    };
    this.textures.set(url, entry);
    return entry;
  }

  ensureTexture(url, existingImgEl = null, onLoaded = null) {
    if (!url || !this.available || this.contextLost) return null;
    const cached = this.textures.get(url);
    if (cached) return cached;

    if (existingImgEl && existingImgEl.complete && existingImgEl.naturalWidth > 0) {
      try {
        return this._uploadTexture(url, existingImgEl);
      } catch {
        // fall through to Image() fetch
      }
    }

    const entry = { tex: null, ready: false, failed: false, width: 560, height: 380 };
    this.textures.set(url, entry);

    const img = new Image();
    img.decoding = "async";
    img.crossOrigin = "anonymous";
    img.onload = () => {
      if (!this.gl || this.contextLost) return;
      try {
        this._uploadTexture(url, img);
        if (onLoaded) onLoaded();
      } catch {
        entry.failed = true;
      }
    };
    img.onerror = () => {
      entry.failed = true;
    };
    img.src = url;
    return entry;
  }

  attachTo(bannerEl) {
    if (!this.available || this.contextLost || !bannerEl) return false;
    if (this.attachedBanner !== bannerEl) {
      const scrim = bannerEl.querySelector(".bc-banner-scrim");
      if (scrim) {
        bannerEl.insertBefore(this.canvas, scrim);
      } else {
        bannerEl.appendChild(this.canvas);
      }
      this.attachedBanner = bannerEl;
    }
    return true;
  }

  detach() {
    if (this.canvas.parentNode) {
      this.canvas.parentNode.removeChild(this.canvas);
    }
    this.attachedBanner = null;
  }

  render(params) {
    if (!this.available || this.contextLost || !this.attachedBanner) return false;
    const gl = this.gl;

    const {
      bannerEl,
      imgEl,
      colorUrl,
      pbrUrl,
      bgUrl,
      fgUrl,
      tx,
      ty,
      active,
      accentRgb,
      tierBoost,
      focusPos,
      onTextureReady,
    } = params;

    const colorEntry = this.ensureTexture(colorUrl, imgEl, onTextureReady);
    if (!colorEntry || !colorEntry.ready) {
      this.canvas.style.opacity = "0";
      return false;
    }

    const pbrEntry = pbrUrl ? this.ensureTexture(pbrUrl, null, onTextureReady) : null;
    const bgEntry = bgUrl ? this.ensureTexture(bgUrl, null, onTextureReady) : null;
    const fgEntry = fgUrl ? this.ensureTexture(fgUrl, null, onTextureReady) : null;

    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const cssW = Math.max(1, bannerEl.clientWidth);
    // The portrait can extend past the clipped banner to keep its focal point in view.
    const cssH = Math.max(1, this.canvas.clientHeight);
    const pxW = Math.round(cssW * dpr);
    const pxH = Math.round(cssH * dpr);

    if (this.canvas.width !== pxW || this.canvas.height !== pxH) {
      this.canvas.width = pxW;
      this.canvas.height = pxH;
    }

    gl.viewport(0, 0, pxW, pxH);
    gl.useProgram(this.program);

    const bannerAr = cssW / cssH;
    const imgAr = colorEntry.width / colorEntry.height;
    let uvScaleX = 1.0;
    let uvScaleY = 1.0;
    let uvOffX = 0.0;
    let uvOffY = 0.0;
    if (bannerAr > imgAr) {
      uvScaleY = imgAr / bannerAr;
      uvOffY = (1.0 - uvScaleY) * focusPos[1];
    } else {
      uvScaleX = bannerAr / imgAr;
      uvOffX = (1.0 - uvScaleX) * focusPos[0];
    }

    const hasPbr = Boolean(pbrEntry && pbrEntry.ready);
    const hasParallax = Boolean(bgEntry && bgEntry.ready && fgEntry && fgEntry.ready);

    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_2D, colorEntry.tex);
    gl.uniform1i(this.uniforms.uColorTex, 0);

    gl.activeTexture(gl.TEXTURE1);
    gl.bindTexture(gl.TEXTURE_2D, hasPbr ? pbrEntry.tex : this.dummyTex);
    gl.uniform1i(this.uniforms.uPbrTex, 1);

    gl.activeTexture(gl.TEXTURE2);
    gl.bindTexture(gl.TEXTURE_2D, hasParallax ? bgEntry.tex : this.dummyTex);
    gl.uniform1i(this.uniforms.uBgTex, 2);

    gl.activeTexture(gl.TEXTURE3);
    gl.bindTexture(gl.TEXTURE_2D, hasParallax ? fgEntry.tex : this.dummyTex);
    gl.uniform1i(this.uniforms.uFgTex, 3);

    gl.uniform2f(this.uniforms.uTilt, tx, ty);
    gl.uniform1f(this.uniforms.uActive, active);
    gl.uniform1f(this.uniforms.uHasPbr, hasPbr ? 1.0 : 0.0);
    gl.uniform1f(this.uniforms.uHasParallax, hasParallax ? 1.0 : 0.0);
    gl.uniform3f(this.uniforms.uAccent, accentRgb[0], accentRgb[1], accentRgb[2]);
    gl.uniform1f(this.uniforms.uTierBoost, tierBoost);
    gl.uniform2f(this.uniforms.uUvOffset, uvOffX, uvOffY);
    gl.uniform2f(this.uniforms.uUvScale, uvScaleX, uvScaleY);
    gl.uniform2f(this.uniforms.uTexelSize, 1.0 / colorEntry.width, 1.0 / colorEntry.height);

    gl.drawArrays(gl.TRIANGLES, 0, 6);

    const alpha = Math.min(1, active * 3.2);
    this.canvas.style.opacity = alpha.toFixed(3);
    return true;
  }
}

export class BuildCardTiltController {
  constructor(gridEl) {
    this.gridEl = gridEl;
    this.renderer = new PooledBannerPbrRenderer();
    this.availablePbrSlugs = new Set(BUILTIN_PBR_SLUGS);
    this.manifestVersion = PBR_ASSET_VERSION;

    this.activeCards = new Map(); // cardEl -> spring state
    this.hoveredCard = null;
    this.webglOwner = null;
    this.rafId = 0;
    this.lastTs = 0;
    this.disabled = false;

    this._mqReduced = window.matchMedia("(prefers-reduced-motion: reduce)");
    this._mqCoarse = window.matchMedia("(pointer: coarse)");
    this._syncAccessibility();

    this._onMqChange = () => this._syncAccessibility();
    if (this._mqReduced.addEventListener) {
      this._mqReduced.addEventListener("change", this._onMqChange);
      this._mqCoarse.addEventListener("change", this._onMqChange);
    }

    this._loadPbrManifest();
    this._bindEvents();
  }

  _syncAccessibility() {
    this.disabled = Boolean(this._mqReduced.matches || this._mqCoarse.matches);
    document.documentElement.classList.toggle("card-tilt-disabled", this.disabled);
    if (this.disabled) {
      this.resetAll();
    }
  }

  async _loadPbrManifest() {
    try {
      const resp = await fetch(`${PBR_BASE_URL}/manifest.json?v=${PBR_ASSET_VERSION}`, {
        cache: "no-cache",
      });
      if (!resp.ok) return;
      const data = await resp.json();
      if (data && Array.isArray(data.slugs)) {
        this.availablePbrSlugs = new Set(data.slugs);
        this.manifestVersion = data.version || PBR_ASSET_VERSION;
        for (const st of this.activeCards.values()) {
          if (!st.pbrUrl) {
            const urls = this._getAssetUrlsForCard(st.cardEl);
            st.pbrUrl = urls.pbrUrl;
            st.bgUrl = urls.bgUrl;
            st.fgUrl = urls.fgUrl;
          }
        }
        if (this.activeCards.size > 0) this._kickLoop();
      }
    } catch {
      // Built-in slug list + Sobel fallback keep working seamlessly
    }
  }

  _getAssetUrlsForCard(cardEl) {
    const slug = cardEl.dataset.pbrSlug || "";
    const explicitNormal = cardEl.dataset.normalMaskUrl || "";
    const hasPack = Boolean(slug && this.availablePbrSlugs.has(slug));
    const v = this.manifestVersion;
    return {
      pbrUrl: explicitNormal || (hasPack ? `${PBR_BASE_URL}/${slug}_pbr.webp?v=${v}` : ""),
      bgUrl: hasPack ? `${PBR_BASE_URL}/${slug}_bg.webp?v=${v}` : "",
      fgUrl: hasPack ? `${PBR_BASE_URL}/${slug}_fg.webp?v=${v}` : "",
    };
  }

  _ensureState(cardEl) {
    let st = this.activeCards.get(cardEl);
    if (st) return st;

    const slotEl = cardEl.closest(".build-card-slot") || cardEl.parentElement;
    const bannerEl = cardEl.querySelector(".bc-banner");
    const imgEl = cardEl.querySelector(".bc-banner-img");
    const accentHex = cardEl.dataset.shimmerColor || "#e5b962";
    const tierBoost = parseFloat(cardEl.dataset.tierBoost || "1.0") || 1.0;
    const focusPos = parseObjectPosition(imgEl ? imgEl.style.objectPosition : "50% 18%");
    const urls = this._getAssetUrlsForCard(cardEl);

    st = {
      cardEl,
      slotEl,
      bannerEl,
      imgEl,
      colorUrl: imgEl ? imgEl.getAttribute("src") || "" : "",
      pbrUrl: urls.pbrUrl,
      bgUrl: urls.bgUrl,
      fgUrl: urls.fgUrl,
      accentRgb: hexToRgb01(accentHex),
      tierBoost,
      focusPos,

      hovered: false,
      tx: 0,
      ty: 0,
      vx: 0,
      vy: 0,
      targetTx: 0,
      targetTy: 0,
      active: 0,
      rect: null,
    };
    this.activeCards.set(cardEl, st);
    return st;
  }

  _bindEvents() {
    if (!this.gridEl) return;

    this.gridEl.addEventListener("pointerover", (e) => {
      if (this.disabled || e.pointerType === "touch") return;
      const cardEl = e.target.closest(".build-card");
      if (!cardEl || !this.gridEl.contains(cardEl)) return;
      if (this.hoveredCard === cardEl) return;

      if (this.hoveredCard && this.hoveredCard !== cardEl) {
        const prev = this.activeCards.get(this.hoveredCard);
        if (prev) {
          prev.hovered = false;
          prev.targetTx = 0;
          prev.targetTy = 0;
        }
      }

      this.hoveredCard = cardEl;
      const st = this._ensureState(cardEl);
      st.hovered = true;
      st.rect = (st.slotEl || cardEl).getBoundingClientRect();
      this._updatePointerTarget(st, e.clientX, e.clientY);

      if (this.renderer.available && st.bannerEl) {
        if (this.webglOwner && this.webglOwner !== cardEl) {
          this.webglOwner.classList.remove("is-webgl-pbr");
        }
        if (this.renderer.attachTo(st.bannerEl)) {
          this.webglOwner = cardEl;
          cardEl.classList.add("is-webgl-pbr");
        }
      }

      cardEl.classList.add("is-tilting");
      this._kickLoop();
    });

    this.gridEl.addEventListener("pointermove", (e) => {
      if (this.disabled || e.pointerType === "touch") return;
      const cardEl = e.target.closest(".build-card");
      if (!cardEl || !this.gridEl.contains(cardEl)) return;

      const st = this._ensureState(cardEl);
      if (!st.hovered) {
        st.hovered = true;
        this.hoveredCard = cardEl;
        cardEl.classList.add("is-tilting");
        if (this.renderer.available && st.bannerEl && this.webglOwner !== cardEl) {
          if (this.webglOwner) this.webglOwner.classList.remove("is-webgl-pbr");
          if (this.renderer.attachTo(st.bannerEl)) {
            this.webglOwner = cardEl;
            cardEl.classList.add("is-webgl-pbr");
          }
        }
      }

      st.rect = (st.slotEl || cardEl).getBoundingClientRect();
      this._updatePointerTarget(st, e.clientX, e.clientY);
      this._kickLoop();
    });

    this.gridEl.addEventListener("pointerout", (e) => {
      const cardEl = e.target.closest(".build-card");
      if (!cardEl) return;
      const toEl = e.relatedTarget;
      if (toEl && cardEl.contains(toEl)) return;

      const st = this.activeCards.get(cardEl);
      if (st) {
        st.hovered = false;
        st.targetTx = 0;
        st.targetTy = 0;
        this._kickLoop();
      }
      if (this.hoveredCard === cardEl) {
        this.hoveredCard = null;
      }
    });

    window.addEventListener(
      "scroll",
      () => {
        if (!this.activeCards.size) return;
        for (const st of this.activeCards.values()) {
          st.rect = null;
        }
      },
      { passive: true }
    );
  }

  _updatePointerTarget(st, clientX, clientY) {
    const r = st.rect || (st.slotEl || st.cardEl).getBoundingClientRect();
    if (!r.width || !r.height) return;
    const nx = ((clientX - r.left) / r.width) * 2 - 1;
    const ny = ((clientY - r.top) / r.height) * 2 - 1;
    st.targetTx = Math.max(-1, Math.min(1, nx));
    st.targetTy = Math.max(-1, Math.min(1, ny));
  }

  _kickLoop() {
    if (this.rafId || this.disabled) return;
    this.lastTs = performance.now();
    this.rafId = requestAnimationFrame((ts) => this._tick(ts));
  }

  _tick(ts) {
    this.rafId = 0;
    const dt = Math.min(0.05, Math.max(0.001, (ts - this.lastTs) / 1000));
    this.lastTs = ts;

    const toRemove = [];

    for (const [cardEl, st] of this.activeCards.entries()) {
      if (!cardEl.isConnected) {
        toRemove.push(cardEl);
        continue;
      }

      const ax = (st.targetTx - st.tx) * SPRING_K - st.vx * SPRING_DAMP;
      const ay = (st.targetTy - st.ty) * SPRING_K - st.vy * SPRING_DAMP;
      st.vx += ax * dt;
      st.vy += ay * dt;
      st.tx += st.vx * dt;
      st.ty += st.vy * dt;

      const targetActive = st.hovered ? 1.0 : 0.0;
      const rate = st.hovered ? ACTIVE_IN_RATE : ACTIVE_OUT_RATE;
      st.active += (targetActive - st.active) * (1.0 - Math.exp(-rate * dt));

      const settled =
        !st.hovered &&
        st.active < 0.004 &&
        Math.abs(st.tx) < 0.002 &&
        Math.abs(st.ty) < 0.002 &&
        Math.abs(st.vx) < 0.005 &&
        Math.abs(st.vy) < 0.005;

      if (settled) {
        this._clearCardStyles(st);
        toRemove.push(cardEl);
        continue;
      }

      this._applyCardFrame(st);
    }

    for (const cardEl of toRemove) {
      if (this.webglOwner === cardEl) {
        cardEl.classList.remove("is-webgl-pbr");
        this.renderer.detach();
        this.webglOwner = null;
      }
      this.activeCards.delete(cardEl);
    }

    if (this.activeCards.size > 0 && !this.disabled) {
      this.rafId = requestAnimationFrame((nextTs) => this._tick(nextTs));
    }
  }

  _applyCardFrame(st) {
    const { cardEl, tx, ty, active, tierBoost } = st;

    // Card stays 100% flat & rock-steady (zero button shift, native razor-sharp text),
    // while shadow, 1px metallic rim glint, and 2-layer banner diorama parallax track the pointer.
    const shX = (-tx * 8 * active).toFixed(1);
    const shY = (10 + 8 * active - ty * 6 * active).toFixed(1);
    const shBlur = (22 + 16 * active).toFixed(1);
    const shAlpha = (0.28 + 0.24 * active).toFixed(3);
    const rimAlpha = (0.14 * active * tierBoost).toFixed(3);
    cardEl.style.boxShadow =
      `${shX}px ${shY}px ${shBlur}px rgba(0, 0, 0, ${shAlpha}), ` +
      `0 0 0 1px color-mix(in srgb, var(--shimmer-color, var(--gold)) ${Math.round(rimAlpha * 100)}%, transparent)`;

    const glintX = (50 - tx * 46).toFixed(2);
    const glintY = (50 - ty * 46).toFixed(2);
    const angleDeg = (Math.atan2(-ty - 0.18, -tx + 0.12) * 180 / Math.PI + 90).toFixed(1);

    cardEl.style.setProperty("--tx", tx.toFixed(4));
    cardEl.style.setProperty("--ty", ty.toFixed(4));
    cardEl.style.setProperty("--tilt-active", active.toFixed(4));
    cardEl.style.setProperty("--glint-x", `${glintX}%`);
    cardEl.style.setProperty("--glint-y", `${glintY}%`);
    cardEl.style.setProperty("--glint-angle", `${angleDeg}deg`);

    if (this.webglOwner === cardEl && this.renderer.available) {
      this.renderer.render({
        bannerEl: st.bannerEl,
        imgEl: st.imgEl,
        colorUrl: st.colorUrl,
        pbrUrl: st.pbrUrl,
        bgUrl: st.bgUrl,
        fgUrl: st.fgUrl,
        tx,
        ty,
        active,
        accentRgb: st.accentRgb,
        tierBoost,
        focusPos: st.focusPos,
        onTextureReady: () => this._kickLoop(),
      });
    }
  }

  _clearCardStyles(st) {
    const { cardEl } = st;
    cardEl.classList.remove("is-tilting", "is-webgl-pbr");
    cardEl.style.boxShadow = "";
    cardEl.style.removeProperty("--tx");
    cardEl.style.removeProperty("--ty");
    cardEl.style.removeProperty("--tilt-active");
    cardEl.style.removeProperty("--glint-x");
    cardEl.style.removeProperty("--glint-y");
    cardEl.style.removeProperty("--glint-angle");
  }

  resetAll() {
    if (this.rafId) {
      cancelAnimationFrame(this.rafId);
      this.rafId = 0;
    }
    for (const st of this.activeCards.values()) {
      if (st.cardEl && st.cardEl.isConnected) {
        this._clearCardStyles(st);
      }
    }
    this.activeCards.clear();
    this.hoveredCard = null;
    if (this.webglOwner) {
      this.webglOwner.classList.remove("is-webgl-pbr");
      this.webglOwner = null;
    }
    this.renderer.detach();
  }
}

export function initBuildCardTilt(gridEl) {
  if (!gridEl) return null;
  return new BuildCardTiltController(gridEl);
}
