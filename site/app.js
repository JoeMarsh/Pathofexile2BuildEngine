import { PassiveTreeCanvas, resolveNodeForBuild } from "./tree_renderer.js?v=7";
import {
  listSavedBuilds,
  putSavedBuild,
  deleteSavedBuild,
  buildBackupBundle,
  parseBackupBundle,
} from "./saved_store.js?v=3";
import { buildChanges, matchingGearChecks } from "./build_updates.js?v=1";
import { engineCombos, forComboContext, matchesEngineCombo, markComparison, variantStageLinks, gainPercent, roleCode } from "./engine_combos.js?v=5";
import { importPob2CodeToSnapshot } from "./pob_importer.js?v=6";
import { initBuildCardTilt } from "./card_tilt_pbr.js?v=7";
import { initMetaOptimizer } from "./meta-optimizer.js?v=21";

const PAGE_SIZE = 12;

const state = {
  visibleBuilds: PAGE_SIZE,
  manifest: null,
  topo: null,
  catalog: null,
  index: null,
  exportsCache: new Map(),
  pendingExports: new Map(),
  savedMap: new Map(),

  tier: "endgame",
  playstyle: "softcore",
  oneButton: false,
  showUnqualified: false,
  onlyEngineCombos: false,
  onlySameSkill: false,
  onlyStarterViable: false,
  onlyNew10: false,
  dedupe: "unique", // "unique" | "all"
  classFilter: "",
  ascFilter: "",
  search: "",
  sortBy: "score",
  viewMode: "cards", // "cards" | "table"
  workspaceTab: "builds", // "builds" | "analytics"
  moreFiltersOpen: false,

  scatterAxis: "dps_ehp",
  hoverClass: "",
  scatterPoints: [],
  scatterHoverId: null,

  pinnedIds: [],
  activeBuildId: null,
  activePreferSaved: false,
  activeVariant: "softcore",
  inspectorTab: "overview",
  activeLevelingStageIdx: 0,
  treeStageIdx: -1, // -1 = full endgame tree, 0..N-1 = leveling stage preview
  tradeLeague: "Standard",
  tradeLeagues: ["Standard", "Hardcore"],

  matcher: {
    style: "softcore",
    tier: "endgame",
    flavor: "any",
  },
};

let inspectorTree = null;
let compareTree = null;
let toastTimer = null;
let cardTiltCtrl = null;

// ---------------------------------------------------------------------------
// Formatting & Utilities
// ---------------------------------------------------------------------------

function fmtCompact(v) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
  const n = Number(v);
  if (Math.abs(n) >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (Math.abs(n) >= 100_000) return `${(n / 1_000).toFixed(0)}k`;
  if (Math.abs(n) >= 10_000) return `${(n / 1_000).toFixed(1)}k`;
  if (Math.abs(n) >= 1_000) return `${(n / 1_000).toFixed(2)}k`;
  return Math.round(n).toLocaleString();
}

function fmtInt(v) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
  return Math.round(Number(v)).toLocaleString();
}

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function classColor(clsName) {
  return (state.manifest && state.manifest.classColors && state.manifest.classColors[clsName]) || "#e5b962";
}

let _new10Cache = null;
function getNew10Sets() {
  const n = state.manifest && state.manifest.newIn10;
  if (!n) return { cls: new Set(), asc: new Set(), gems: new Set(), bases: new Set(), uniques: new Set() };
  if (!_new10Cache || _new10Cache.src !== n) {
    _new10Cache = {
      src: n,
      cls: new Set(n.classes || []),
      asc: new Set(n.ascendancies || []),
      gems: new Set(n.gems || []),
      bases: new Set(n.bases || []),
      uniques: new Set(n.uniques || []),
    };
  }
  return _new10Cache;
}
function isNew10Class(name) { return getNew10Sets().cls.has(name); }
function isNew10Asc(name) { return getNew10Sets().asc.has(name); }
function isNew10Gem(name) { return getNew10Sets().gems.has(name); }
function isNew10Item(it) {
  if (!it) return false;
  const s = getNew10Sets();
  return s.uniques.has(it.name) || s.bases.has(it.base);
}

function slugifyAsset(name) {
  return String(name || "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "_")
    .replace(/^_+|_+$/g, "");
}

function ascendancyPortraitUrl(ascendancy, className) {
  const slug = slugifyAsset(ascendancy || className || "ranger");
  return `./assets/ascendancies/${slug}.webp`;
}

// Vertical focus, optional minimum artwork height and horizontal focus, in percent.
// A taller frame keeps faces clear of the title even on nearly uncropped cards.
const ASCENDANCY_BANNER_FOCUS = {
  "Abyssal Lich": [10],
  "Acolyte of Chayula": [55, 116],
  "Amazon": [38],
  "Assassin": [46, 125, 0],
  "Blood Mage": [18],
  "Chronomancer": [2, 114],
  "Deadeye": [4, 115],
  "Disciple of Varashta": [100, 150],
  "Gemling Legionnaire": [0, 130],
  "Infernalist": [6, 116],
  "Infiltrator": [25],
  "Invoker": [0, 125],
  "Knight": [16],
  "Lich": [10],
  "Martial Artist": [4],
  "Master at Arms": [18],
  "Oracle": [50, 124],
  "Pathfinder": [30],
  "Ritualist": [0, 120],
  "Shaman": [4, 115],
  "Smith of Kitava": [0, 122],
  "Spirit Walker": [48, 116],
  "Stormweaver": [21],
  "Tactician": [0, 130],
  "Titan": [10],
  "Warbringer": [0, 118],
  "Witchhunter": [0, 122],
};

function ascendancyBannerUrl(ascendancy, className) {
  const slug = slugifyAsset(ascendancy || className || "ranger");
  return `./assets/banners/${slug}.webp?v=2`;
}

function ascendancyBannerFocus(ascendancy) {
  const [y, height = 100, x = 50] = ASCENDANCY_BANNER_FOCUS[ascendancy] || [18];
  return { position: `${x}% ${y}%`, height, top: (100 - height) * y / 100 };
}

const ELEMENT_META = {
  lightning: {
    label: "Lightning",
    color: "#38bdf8",
    bg: "rgba(56, 189, 248, 0.14)",
    border: "rgba(56, 189, 248, 0.36)",
    svg: `<svg viewBox="0 0 20 20" width="12" height="12" fill="currentColor" aria-hidden="true"><path d="M11.6 1.5L4.2 11h4.9l-1 7.5 7.7-9.8h-5l.8-7.2z"/></svg>`,
  },
  fire: {
    label: "Fire",
    color: "#fb923c",
    bg: "rgba(251, 146, 60, 0.14)",
    border: "rgba(251, 146, 60, 0.38)",
    svg: `<svg viewBox="0 0 20 20" width="12" height="12" fill="currentColor" aria-hidden="true"><path d="M10.5 1.8c.2 2.4-1.2 4-2.5 5.4-1.4 1.5-2.5 2.8-2.5 5.1A4.7 4.7 0 0010.2 17a4.8 4.8 0 004.8-4.9c0-2.7-1.7-4.5-2.8-6-.3 1.2-1 2.1-1.9 2.5.4-1.8.8-4 .2-6.8z"/></svg>`,
  },
  cold: {
    label: "Cold",
    color: "#7dd3fc",
    bg: "rgba(125, 211, 252, 0.14)",
    border: "rgba(125, 211, 252, 0.36)",
    svg: `<svg viewBox="0 0 20 20" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M10 2v16M3.1 6l13.8 8M16.9 6L3.1 14M8 3.5L10 5l2-1.5M8 16.5L10 15l2 1.5"/></svg>`,
  },
  chaos: {
    label: "Chaos",
    color: "#c084fc",
    bg: "rgba(192, 132, 252, 0.14)",
    border: "rgba(192, 132, 252, 0.36)",
    svg: `<svg viewBox="0 0 20 20" width="12" height="12" fill="currentColor" aria-hidden="true"><path d="M10 2.2a7.8 7.8 0 100 15.6 7.8 7.8 0 000-15.6zm0 3.2a4.6 4.6 0 013.7 7.3 3.2 3.2 0 00-4.7-4.2 1.7 1.7 0 112.1 2.6 4.6 4.6 0 01-1.1-5.7z"/></svg>`,
  },
  minion: {
    label: "Minion",
    color: "#2dd4bf",
    bg: "rgba(45, 212, 191, 0.14)",
    border: "rgba(45, 212, 191, 0.36)",
    svg: `<svg viewBox="0 0 20 20" width="12" height="12" fill="currentColor" aria-hidden="true"><path d="M10 2.5C6.4 2.5 3.8 5 3.8 8.4c0 2.1 1 3.7 2.4 4.7V16a1 1 0 001 1h5.6a1 1 0 001-1v-2.9c1.4-1 2.4-2.6 2.4-4.7 0-3.4-2.6-5.9-6.2-5.9zM7.6 10a1.3 1.3 0 110-2.6 1.3 1.3 0 010 2.6zm4.8 0a1.3 1.3 0 110-2.6 1.3 1.3 0 010 2.6z"/></svg>`,
  },
  bleed: {
    label: "Bleed",
    color: "#fb7185",
    bg: "rgba(251, 113, 133, 0.14)",
    border: "rgba(251, 113, 133, 0.38)",
    svg: `<svg viewBox="0 0 20 20" width="12" height="12" fill="currentColor" aria-hidden="true"><path d="M10 2.2S4.5 8.5 4.5 12.4a5.5 5.5 0 0011 0C15.5 8.5 10 2.2 10 2.2z"/></svg>`,
  },
  totem: {
    label: "Totem",
    color: "#f59e0b",
    bg: "rgba(245, 158, 11, 0.14)",
    border: "rgba(245, 158, 11, 0.38)",
    svg: `<svg viewBox="0 0 20 20" width="12" height="12" fill="currentColor" aria-hidden="true"><path d="M7 2.5h6l1 3H6l1-3zm-.5 4.5h7v4h-7V7zm1 5.5h5L13 17H7l.5-4.5z"/></svg>`,
  },
  shapeshift: {
    label: "Primal",
    color: "#a3e635",
    bg: "rgba(163, 230, 53, 0.14)",
    border: "rgba(163, 230, 53, 0.36)",
    svg: `<svg viewBox="0 0 20 20" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M4.5 15.5L8.5 4.5M9.5 16L12.5 5M14.2 15l2-8.5"/></svg>`,
  },
  physical: {
    label: "Physical",
    color: "#e2e8f0",
    bg: "rgba(226, 232, 240, 0.11)",
    border: "rgba(226, 232, 240, 0.28)",
    svg: `<svg viewBox="0 0 20 20" width="12" height="12" fill="currentColor" aria-hidden="true"><path d="M15.8 2.8l1.4 1.4-8.4 8.4 1.5 1.5-1.2 1.2-2-2-2.6 2.6-1.4-1.4 2.6-2.6-2-2 1.2-1.2 1.5 1.5 8.4-8.4z"/></svg>`,
  },
};

function weaponIconSvg(weaponType) {
  const wt = String(weaponType || "").toLowerCase();
  if (wt.includes("crossbow")) {
    return `<svg viewBox="0 0 20 20" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 16L16 4M6 4c4.5 0 8.5 4 8.5 8.5M12 3.5l4.5.5-.5 4.5"/></svg>`;
  }
  if (wt.includes("bow")) {
    return `<svg viewBox="0 0 20 20" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 3.5c5.5 1.5 9 5 10.5 10.5M6 3.5L16.5 14M4 16l10-10M11 6h3v3"/></svg>`;
  }
  if (wt.includes("spear")) {
    return `<svg viewBox="0 0 20 20" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3.5 16.5L13 7M11.5 5.5l5-2-2 5-3-3z"/></svg>`;
  }
  if (wt.includes("mace")) {
    return `<svg viewBox="0 0 20 20" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 16l7.5-7.5M10 5l5 5 2-2-5-5-2 2z"/></svg>`;
  }
  if (wt.includes("staff")) {
    return `<svg viewBox="0 0 20 20" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M4 16L16 4M12.5 3.5l4 4M3.5 12.5l4 4"/></svg>`;
  }
  if (wt.includes("wand") || wt.includes("sceptre")) {
    return `<svg viewBox="0 0 20 20" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true"><path d="M4 16l8-8M14 3v3M14 9v1.5M10.5 6H12M16 6h1.5"/></svg>`;
  }
  return `<svg viewBox="0 0 20 20" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true"><circle cx="10" cy="10" r="5.5"/><path d="M10 2.5v2M10 15.5v2M2.5 10h2M15.5 10h2"/></svg>`;
}

function getBuildElementMeta(build) {
  const g = (state.catalog && state.catalog.gems && state.catalog.gems[build.mainSkill]) || {};
  const tags = new Set((g.tags || []).map((t) => String(t).toLowerCase()));
  const off = String(build.offenseProfile || "").toLowerCase();
  const sk = String(build.mainSkill || "").toLowerCase();

  if (tags.has("minion") || off === "minion_spirit" || sk.includes("skeletal") || sk.includes("minion")) return ELEMENT_META.minion;
  if (tags.has("totem") || sk.includes("totem")) return ELEMENT_META.totem;
  if (tags.has("shapeshift") || tags.has("bear") || tags.has("wolf")) return ELEMENT_META.shapeshift;
  if (tags.has("lightning") || sk.includes("lightning") || sk.includes("spark") || sk.includes("arc") || sk.includes("storm") || sk.includes("galvanic")) return ELEMENT_META.lightning;
  if (tags.has("fire") || off === "ignite" || sk.includes("fire") || sk.includes("flame") || sk.includes("ember") || sk.includes("incinerate")) return ELEMENT_META.fire;
  if (tags.has("cold") || sk.includes("ice") || sk.includes("frost") || sk.includes("glacial") || sk.includes("comet")) return ELEMENT_META.cold;
  if (tags.has("chaos") || off === "chaos_dot" || off === "poison" || sk.includes("essence drain") || sk.includes("hexblast")) return ELEMENT_META.chaos;
  if (off === "bleed") return ELEMENT_META.bleed;
  return ELEMENT_META.physical;
}

function getCardShimmerColor(elem, build) {
  const label = (elem && elem.label) || "Physical";
  if (label === "Lightning") return "#7cc4ff";
  if (label === "Cold") return "#a5e4ff";
  if (label === "Fire") return "#fb923c";
  if (label === "Minion") return "#5eead4";
  if (label === "Primal") return "#a3d977";
  if (label === "Chaos") return "#d8b4fe";
  if (label === "Bleed") return "#f47280";
  if (label === "Totem") return "#f5b041";
  // Physical / Top All-Rounder -> warm antique gold
  if (build && (build.viewRank <= 3 || build.viewScore >= 90)) return "#f2cb72";
  return "#e5b962";
}

function getCardTierSpec(build) {
  const rank = Number(build && build.viewRank) || 999;
  const score = Number(build && build.viewScore) || 0;
  if (rank <= 3 || score >= 90) {
    return { tier: "elite", boost: "1.18" };
  }
  if (rank <= 10 || score >= 82) {
    return { tier: "high", boost: "1.02" };
  }
  return { tier: "standard", boost: "0.86" };
}

function shortWeaponLabel(wt) {
  if (!wt) return "";
  if (wt === "Two Hand Mace") return "2H Mace";
  if (wt === "Quarterstaff") return "Staff";
  return wt;
}

const STAT_AXIS_LABELS = {
  str_stack: "STR Stack",
  dex_stack: "DEX Stack",
  int_stack: "INT Stack",
  mana_stack: "Mana Stack",
};

function formatStatAxisLabel(axis) {
  const key = String(axis || "").trim().toLowerCase();
  return STAT_AXIS_LABELS[key] || "";
}

function engineComboTooltip(dc) {
  if (!dc) return "";
  const parts = [];
  const label = dc.label || "Engine-Discovered Combo";
  if (dc.scope === "mapping" && !dc.loadout) parts.push("Mapping · requires a kill");
  const syn = Number(dc.synergy_ratio || 0);
  parts.push(syn > 1.01 ? `${label} (${syn.toFixed(2)}× synergy)` : label);
  if (Array.isArray(dc.pieces) && dc.pieces.length) {
    parts.push(`Pieces: ${dc.pieces.join(" + ")}`);
  }
  if (dc.summary) parts.push(String(dc.summary));
  if (dc.steps) parts.push(dc.steps.join(" → "));
  if (dc.metric) parts.push(String(dc.metric));
  if (dc.note) parts.push(String(dc.note));
  return parts.join(" · ");
}

function engineComboBadgeHtml(dc, compact = false) {
  if (!dc) return "";
  const syn = Number(dc.synergy_ratio || 0);
  const synTxt = syn > 1.05 ? ` · ${syn.toFixed(2)}×` : "";
  const tip = engineComboTooltip(dc);
  const labelTxt = dc.loadout ? (dc.scope === "mapping" ? "⚡ Mapping setup" : "⚡ Bossing setup") :
    dc.scope === "mapping" ? "⚡ Mapping Combo" :
    compact ? `⚡ Engine Combo${synTxt}` : dc.metric ? "⚡ Engine Combo · Boss" : `⚡ Engine-Discovered Combo${synTxt}`;
  return `<span class="engine-combo-badge ${compact ? "compact" : ""}" title="${esc(tip)}">${esc(labelTxt)}</span>`;
}

function renderComboCalloutHtml(dc) {
  if (!dc) return "";
  const syn = Number(dc.synergy_ratio || 0);
  const dpsLift = Number(dc.dps_lift || 0);
  const ehpLift = Number(dc.ehp_lift || 0);
  const axisLbl = formatStatAxisLabel(dc.stat_axis);
  const pieces = Array.isArray(dc.pieces) ? dc.pieces.filter(Boolean) : [];
  const liftPills = [];
  const mapping = dc.scope === "mapping";
  if (mapping) liftPills.push(`<span class="combo-lift-pill axis">Requires a kill · No lone-boss DPS</span>`);
  else if (dc.metric) liftPills.push(`<span class="combo-lift-pill dps" title="Configured PoB2 output for this mechanic. Included in the build calculation.">${esc(dc.metric)}</span>`);
  if (syn > 1.01) liftPills.push(`<span class="combo-lift-pill syn">${syn.toFixed(2)}× Synergy</span>`);
  if (dpsLift > 1.05) liftPills.push(`<span class="combo-lift-pill dps">${dpsLift.toFixed(2)}× DPS Lift</span>`);
  else if (dpsLift > 0 && dpsLift <= 0.95) liftPills.push(`<span class="combo-lift-pill loss">${dpsLift.toFixed(2)}× DPS</span>`);
  if (ehpLift > 1.05) liftPills.push(`<span class="combo-lift-pill ehp">${ehpLift.toFixed(2)}× EHP Lift</span>`);
  else if (ehpLift > 0 && ehpLift <= 0.95) liftPills.push(`<span class="combo-lift-pill loss">${ehpLift.toFixed(2)}× EHP</span>`);
  if (axisLbl) liftPills.push(`<span class="combo-lift-pill axis">${esc(axisLbl)}</span>`);

  return `
    <div class="combo-callout-head">
      <div class="combo-callout-title-row">
        <span class="engine-combo-badge">${mapping ? "⚡ Engine Combo · Mapping" : dc.metric ? "⚡ Engine Combo · Boss" : "⚡ Engine-Discovered Combo"}</span>
        <strong class="combo-callout-label">${esc(dc.label || "Emergent Synergy")}</strong>
      </div>
      ${liftPills.length ? `<div class="combo-callout-lifts">${liftPills.join("")}</div>` : ""}
    </div>
    ${pieces.length ? `<div class="combo-callout-pieces">${pieces.map((p) => `<span class="combo-piece-chip">${esc(p)}</span>`).join(`<span class="combo-piece-plus" aria-hidden="true">+</span>`)}</div>` : ""}
    ${dc.summary ? `<p class="combo-callout-summary">${esc(dc.summary)}</p>` : ""}
    ${dc.steps?.length ? `<ol class="combo-steps">${dc.steps.map(step => `<li>${esc(step)}</li>`).join("")}</ol>` : ""}
    ${dc.note ? `<p class="combo-callout-note"><strong>${mapping ? "Limits" : "Trade-off"}</strong> ${esc(dc.note)}</p>` : ""}
  `;
}

function renderRouteStats(pick) {
  const { baseRoute: base, route, alternatives = [] } = pick;
  const count = r => `${r.completed}/${r.attempts}`;
  const seconds = (r, key) => `${(r[key] / r.attempts).toFixed(1)}s`;
  const metrics = [
    ["Completed maps/hour", r => r.mapsPerHour.toFixed(2)],
    ["Mapping DPS", r => fmtInt(r.mappingDps)],
    ["Maps/h by batch", r => r.batchRates.map(n => n.toFixed(2)).join(" / ")],
    ["Completed", count],
    ["Deathless", r => `${r.deathless}/${r.attempts}`],
    ["Time per attempt", r => seconds(r, "elapsed")],
    ["Packs & rares", r => seconds(r, "combat")],
    ["Travel", r => seconds(r, "travel")],
    ["Map boss", r => seconds(r, "boss")],
  ];
  const changed = pick.status === "selected";
  return `<div class="route-stats">
    <p>Neutral T15 simulation · ${route.layouts} ${route.layouts === 1 ? "route" : "routes"} · ${route.attempts} attempts per setup · ${pick.trials} setups</p>
    <table><thead><tr><th>Metric</th><th>Guide</th>${changed ? "<th>Mapping pick</th>" : ""}</tr></thead>
      <tbody>${metrics.map(([label, show]) => `<tr><th>${label}</th><td>${show(base)}</td>${changed ? `<td>${show(route)}</td>` : ""}</tr>`).join("")}</tbody>
    </table>
    <p>Mapping DPS counts enemy life cleared during pack and rare combat. Maps/hour counts completed objectives over all elapsed time, including failed attempts, travel, retries and the boss.</p>
    ${alternatives.length ? `<details class="route-trials"><summary>Compare ${alternatives.length} alternatives</summary>
      <div class="route-scroll"><table><thead><tr><th>Changes</th><th>Map DPS</th><th>Maps/h</th><th>Clears</th></tr></thead>
      <tbody>${alternatives.map(a => `<tr><th>${esc(a.changes.join(" + "))}<small>${esc(a.reason)}</small></th>
        <td>${fmtCompact(a.mappingDps)}</td><td>${a.mapsPerHour.toFixed(2)}</td><td>${a.completed}/${route.attempts}</td></tr>`).join("")}</tbody></table></div>
    </details>` : ""}
  </div>`;
}

function renderLoadouts(build) {
  const search = build.loadouts;
  if (!search?.status) return "";
  const title = '<strong class="role-title">Engine Combo · Endgame setups</strong>';
  if (search.status !== "tested") {
    return `<div class="role-header">${title}<span>Guide retained · Could not reproduce a reliable baseline.</span></div>`;
  }
  const cards = ["boss", "mapping"].map(mode => {
    const pick = search[mode];
    const map = mode === "mapping";
    const label = map ? "Mapping" : "Bossing";
    if (pick?.baseline == null || (map && (pick.metric !== "mapsPerHour" || !pick.route || !pick.baseRoute))) {
      return `<div class="role-choice"><strong>${label}</strong> · No reliable comparison</div>`;
    }
    const changed = pick.status === "selected";
    const value = n => map ? n.toFixed(2) : fmtInt(n);
    const metric = map ? "simulated maps/h" : "sustained DPS";
    const gain = changed ? (pick.baseline ? `+${gainPercent(pick)}%` : "First clears") : "Keep guide";
    const headline = pick.changes.map(c => c.to).join(" + ") ||
      (pick.trials > 1 ? "No verified upgrade" : "Only the guide passed");
    const edits = pick.changes.map(c => `<li>
      <strong>${esc(c.target)}</strong> · ${c.from ? esc(c.from) + " → " : "Add "}${esc(c.to)}
      ${c.cost ? ` · ~${esc(c.cost)} Div` : ""}
      ${c.effect ? `<div>${esc(c.effect)}</div>` : ""}
      ${c.mechanics?.length ? `<div>Matched mechanics · ${esc(c.mechanics.map(m => m.replaceAll("_", " ")).join(", "))}</div>` : ""}
      ${pick.changes.length > 1 ? `<div>Without this swap · ${value(c.without)} ${metric}</div>` : ""}
    </li>`).join("");
    const extra = pick.interactionPct;
    const interaction = extra == null ? "" : extra === 0 ? "<p>The two changes scale independently.</p>" :
      `<p>Combined effect is ${Math.abs(extra).toFixed(2)}% ${extra < 0 ? "below" : "above"} the product of the two individual multipliers.</p>`;
    const limits = map
      ? "Upgrades must improve both batches, gain at least 0.5% overall and maintain completions. Hardcore upgrades require deathless runs. The map boss uses each setup’s own Pinnacle damage. Looting and hideout time are excluded. The guide leaderboard uses a separate weighted benchmark."
      : "Single target without adds. Accounts for setup and resource limits. Kill-triggered Herald damage is excluded.";
    return `<details class="role-choice role-${mode}">
      <summary><strong>${label}</strong> <b>${gain}</b> · ${map ? `${value(pick.value)} ${metric} · ${fmtCompact(pick.route.mappingDps)} DPS` : metric}
        <span>${esc(headline)}</span></summary>
      <div class="role-evidence">
        ${map ? renderRouteStats(pick) : `<p><strong>${value(pick.baseline)} → ${value(pick.value)} ${metric}</strong> · ${pick.trials} valid setups</p>`}
        <p>Shortlist · ${esc(search.pool?.skill)} skill changes · ${esc(search.pool?.support)} support changes · ${esc(search.pool?.unique)} unique changes</p>
        ${edits ? `<ul>${edits}</ul>` : ""}${interaction}
        ${pick.signals?.length ? `<p>${esc(pick.signals.join(" · "))}</p>` : ""}
        ${changed ? `<p>Effective HP · ${fmtInt(pick.baseEhp)} → ${fmtInt(pick.ehp)}</p>` : ""}
        ${changed && pick.maxHits ? `<p>Max hit (physical / elemental / chaos) · ${pick.baseMaxHits.map(fmtCompact).join(" / ")} → ${pick.maxHits.map(fmtCompact).join(" / ")}</p>` : ""}
        <p>${limits}</p>
        ${changed && roleCode(build, mode) ? `<button type="button" class="btn btn-sm btn-gold" data-role-code="${mode}">Copy ${map ? "mapping" : "boss"} PoB</button>` : ""}
      </div>
    </details>`;
  });
  return `<section class="role-panel"><div class="role-header">${title}
    <span>Best of ${search.attempted} setups considered · Stats and header Copy PoB use the guide</span>
    </div><div class="role-grid">${cards.join("")}</div></section>`;
}

function renderMarkComparison(choice) {
  const comparison = markComparison(choice);
  if (!comparison) return "";
  const { rows, delta } = comparison;
  const gain = delta > 0 ? ` · +${delta.toFixed(1)}% sustained boss DPS` : "";
  const showHerald = rows.some(t => t.herald);
  const showMark = rows.some(t => t.mark);
  const coverage = choice.groundPct != null
    ? ` Estimated Shocked Ground coverage is ${Number(choice.groundPct).toFixed(1)}% of hits against a stationary target.` : "";
  return `<details class="mark-comparison">
    <summary>Compare ${rows.length} tested setups${gain}</summary>
    <p>Ranked by estimated sustained boss DPS after setup time.${showHerald ? " Switching Heralds requires a supported mapping trigger, which also breaks DPS ties. Kills add no damage against a lone boss." : ""}${coverage}</p>
    <div class="mark-table-wrap"><table>
      <thead><tr><th>Setup</th>${showMark ? "<th>Mark</th>" : ""}${showHerald ? "<th>Herald</th>" : ""}<th>Boss DPS</th>${showHerald ? "<th>Mapping trigger</th>" : ""}</tr></thead>
      <tbody>${rows.map(t => `<tr class="${t.selected ? "chosen" : ""}">
        <td>${t.selected ? (t.original ? "Kept original" : "Selected") : t.original ? "Original" : "Tested"}</td>
        ${showMark ? `<td>${esc(t.mark || "None")}</td>` : ""}
        ${showHerald ? `<td>${esc(t.herald || "None")}</td>` : ""}
        <td>${Number(t.dps).toLocaleString("en-US")}</td>
        ${showHerald ? `<td>${t.mapping ? (t.herald === "Herald of Thunder" ? "Shocked kill" : "Shatter") : t.herald ? "Unproven" : "—"}</td>` : ""}
      </tr>`).join("")}</tbody>
    </table></div>
  </details>`;
}

function buildTradeUrl(slug, league = state.tradeLeague) {
  if (!slug) return "";
  const lg = (league || "Standard").trim() || "Standard";
  return `https://www.pathofexile.com/trade2/search/poe2/${encodeURIComponent(lg)}/${slug}`;
}

function initTradeLeagues() {
  const fromManifest = (state.manifest && Array.isArray(state.manifest.tradeLeagues) && state.manifest.tradeLeagues.length)
    ? state.manifest.tradeLeagues
    : ["Standard", "Hardcore"];
  state.tradeLeagues = fromManifest;
  let saved = "";
  try {
    saved = localStorage.getItem("poe2_trade_league") || "";
  } catch {
    saved = "";
  }
  state.customTradeLeague = Boolean(saved);
  state.tradeLeague = saved || fromManifest[0] || "Standard";
  syncTradeLeagueControls();
}

function syncTradeLeagueControls() {
  const sel = document.getElementById("tradeLeagueSelect");
  const customInp = document.getElementById("tradeLeagueCustom");
  if (!sel || !customInp) return;
  const known = state.tradeLeagues || ["Standard", "Hardcore"];
  const isKnown = known.includes(state.tradeLeague);
  sel.innerHTML = [
    ...known.map((lg) => `<option value="${esc(lg)}">${esc(lg)}</option>`),
    `<option value="__custom__">Custom League...</option>`,
  ].join("");
  if (isKnown) {
    sel.value = state.tradeLeague;
    customInp.hidden = true;
  } else {
    sel.value = "__custom__";
    customInp.hidden = false;
    customInp.value = state.tradeLeague;
  }
}

function setTradeLeague(newLeague) {
  const clean = (newLeague || "").trim() || "Standard";
  state.customTradeLeague = true;
  state.tradeLeague = clean;
  try {
    localStorage.setItem("poe2_trade_league", clean);
  } catch {
    // ignore storage errors
  }
  document.querySelectorAll("a[data-trade-slug]").forEach((a) => {
    a.href = buildTradeUrl(a.dataset.tradeSlug, clean);
  });
  document.querySelectorAll("[data-trade-league-label]").forEach((el) => {
    el.textContent = clean;
  });
}

function gearCardHtml(it, checkKey = "", isChecked = false) {
  const isUnique = it.rarity === "UNIQUE" || it.rarity === "RELIC";
  const tradeBtn = it.tradeSlug
    ? `<a class="trade-btn ${isUnique ? "unique-trade" : ""}" href="${esc(buildTradeUrl(it.tradeSlug))}" data-trade-slug="${esc(it.tradeSlug)}" target="_blank" rel="noopener" title="Search PoE2 Trade: ${esc(it.tradeSummary || it.name)}">PoE2 Trade ↗</a>`
    : "";
  const checkBtn = checkKey
    ? `<button type="button" class="gs-check-btn ${isChecked ? "checked" : ""}" data-gear-check="${esc(checkKey)}" title="Track equipped/bought progress for this slot">${isChecked ? "✓ Got" : "○ Got"}</button>`
    : "";
  return `<div class="gear-slot-card ${isUnique ? "unique" : ""} ${isChecked ? "equipped" : ""}">
    <div class="gs-top">
      <div class="gs-slot">${esc(it.slot)} · ${esc(it.rarity)}</div>
      <div class="gs-top-right">
        ${checkBtn}
        ${tradeBtn}
      </div>
    </div>
    <div class="gs-name">${esc(it.name)}${isNew10Item(it) ? ` <span class="badge-new10" title="New Item / Weapon Base in PoE2 1.0.0">NEW 1.0</span>` : ""}</div>
    <div class="gs-base">${esc(it.base)}</div>
    <ul class="gs-mods">${(it.mods || []).slice(0, 8).map((m) => `<li>${esc(m)}</li>`).join("")}</ul>
    ${it.tradeSummary ? `<div class="gs-trade-foot" title="${esc(it.tradeSummary)}">Filter: ${esc(it.tradeSummary)}</div>` : ""}
  </div>`;
}

function resolveLegacyBuildRef(rawId) {
  if (!rawId) return { id: rawId, stageIdx: undefined, variant: undefined };
  if (state.index?.builds?.[rawId] || state.savedMap.has(rawId)) {
    return { id: rawId, stageIdx: undefined, variant: undefined };
  }
  const mapped = state.index?.legacyAliases?.[rawId];
  if (!mapped) return { id: rawId, stageIdx: undefined, variant: undefined };
  const low = String(rawId).toLowerCase();
  let stageIdx;
  if (low.startsWith("league_start_") || low.startsWith("ssf_")) stageIdx = 4;
  else if (low.startsWith("mid_game_")) stageIdx = 5;
  let variant;
  if (low.includes("_softcore_")) variant = "softcore";
  else if (low.includes("_hardcore_")) variant = "hardcore";
  return { id: mapped, stageIdx, variant };
}

function resolveBuild(buildId, preferSaved = false) {
  const saved = state.savedMap.get(buildId);
  let live = state.index && state.index.builds ? state.index.builds[buildId] : null;
  if (!live && state.index?.legacyAliases?.[buildId]) {
    live = state.index.builds[state.index.legacyAliases[buildId]] || null;
  }
  if (preferSaved && saved && saved.build) return saved.build;
  return live || (saved && saved.build) || null;
}

function updateSavedCountUi() {
  const cnt = state.savedMap.size;
  const badge = document.getElementById("savedCountBadge");
  if (badge) {
    badge.textContent = String(cnt);
    badge.hidden = !cnt;
  }
  const listCnt = document.getElementById("savedListCount");
  if (listCnt) listCnt.textContent = String(cnt);
  if (state.activeBuildId) {
    const btn = document.getElementById("btnInspSave");
    if (btn) {
      const isSaved = state.savedMap.has(state.activeBuildId);
      btn.innerHTML = `${icon("save")}${isSaved ? "Saved" : "Save"}`;
      btn.setAttribute("aria-pressed", String(isSaved));
      btn.classList.toggle("is-saved", isSaved);
    }
  }
}

function showToast(msg) {
  const el = document.getElementById("toast");
  if (!el) return;
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 2600);
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  }
}

async function loadLiveExport(buildId) {
  if (state.exportsCache.has(buildId)) return state.exportsCache.get(buildId);
  if (state.pendingExports.has(buildId)) return state.pendingExports.get(buildId);
  const version = encodeURIComponent(state.manifest.generatedAt || state.manifest.treeVersion);
  const pending = fetch(`./data/exports/${encodeURIComponent(buildId)}.json?v=${version}`)
    .then(async res => {
      if (!res.ok) throw new Error(`Failed to load build export (${res.status})`);
      const data = await res.json();
      if (data.id !== buildId || !Array.isArray(data.gearSlots) || !Array.isArray(data.levelingStages)) {
        throw new Error("Incomplete build export.");
      }
      state.exportsCache.set(buildId, data);
      return data;
    })
    .finally(() => state.pendingExports.delete(buildId));
  state.pendingExports.set(buildId, pending);
  return pending;
}

async function loadBuildExport(buildId, preferSaved = false) {
  const saved = state.savedMap.get(buildId);
  const hasLive = Boolean(state.index && state.index.builds && state.index.builds[buildId]);
  if ((preferSaved || !hasLive) && saved && saved.exportData) {
    return inspectorRoute(saved.exportData, state.activeBuildId === buildId ? state.activeVariant : state.playstyle);
  }
  try {
    const key = state.activeBuildId === buildId ? state.activeVariant : state.playstyle;
    const exp = await loadLiveExport(buildId);
    return inspectorRoute(exp, state.activeBuildId === buildId ? state.activeVariant : key);
  } catch (err) {
    if (saved?.exportData && !hasUpdate(saved)) return inspectorRoute(saved.exportData, state.activeBuildId === buildId ? state.activeVariant : state.playstyle);
    throw err;
  }
}

function downloadBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// ---------------------------------------------------------------------------
// .build JSON & Client-Side Uncompressed ZIP Pack Builder
// ---------------------------------------------------------------------------

function stripBraces(txt) {
  return String(txt || "").replace(/\{/g, "(").replace(/\}/g, ")");
}

function sameNodeList(a, b) {
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
  const setB = new Set(b.map(Number));
  for (const n of a) {
    if (!setB.has(Number(n))) return false;
  }
  return true;
}

function getVariantStageTreeOverlay(b, exp, stageIdx) {
  const vRec = getActiveVariantRecord(b, exp, state.activeVariant);
  if (!vRec) return null;
  if (exp?.routes?.[state.activeVariant]) {
    return { vRec, stageTree: null, prevStageTree: null };
  }
  const stages = (exp && exp.levelingStages) || [];
  const hasStages = Array.isArray(vRec.stageTrees) && vRec.stageTrees.length === stages.length;
  if (hasStages && stageIdx >= 0 && stageIdx < stages.length && vRec.stageTrees[stageIdx]) {
    return {
      vRec,
      stageTree: vRec.stageTrees[stageIdx],
      prevStageTree: stageIdx > 0 ? vRec.stageTrees[stageIdx - 1] : null,
    };
  }
  return { vRec, stageTree: null, prevStageTree: null };
}

function buildStagePoe2Json(build, exp, stageIdx) {
  const stages = (exp && exp.levelingStages) || [];
  const stg = stages[stageIdx];
  if (!stg) return null;

  const vOverlay = getVariantStageTreeOverlay(build, exp, stageIdx);
  const vStg = vOverlay && vOverlay.stageTree ? vOverlay.stageTree : null;
  const vRec = vOverlay ? vOverlay.vRec : null;
  const hasVariantTree = Boolean(vStg);

  if (stg.poe2BuildJson) {
    return typeof stg.poe2BuildJson === "string" ? JSON.parse(stg.poe2BuildJson) : stg.poe2BuildJson;
  }
  const endgame = stageIdx === stages.length - 1;
  const baseExport = endgame && !hasVariantTree && exp.poe2BuildJson;
  if (baseExport && (!vRec?.pobCode || vRec.pobCode === exp.pobCode)) {
    return typeof exp.poe2BuildJson === "string" ? JSON.parse(exp.poe2BuildJson) : exp.poe2BuildJson;
  }

  const ascCluster = state.topo.ascendancyClusters[build.ascendancy] || {};
  const activeNodes = (vStg ? vStg.nodes : stg.nodes) || [];
  const ws1Set = new Set((vStg ? vStg.ws1 : stg.ws1) || []);
  const ws2Set = new Set((vStg ? vStg.ws2 : stg.ws2) || []);

  // Track which stage first allocated each node for clean in-game tooltips
  const firstSeen = new Map();
  for (let i = 0; i <= stageIdx; i++) {
    const s = stages[i];
    const sNodes = (hasVariantTree && vRec?.stageTrees?.[i]?.nodes) || s.nodes || [];
    for (const nid of sNodes) {
      if (!firstSeen.has(nid)) firstSeen.set(nid, s);
    }
  }

  const passives = [];
  for (const nid of activeNodes) {
    const nd = state.topo.nodes[String(nid)];
    if (!nd || !nd.sid) continue;
    const ws = ws1Set.has(nid) && !ws2Set.has(nid) ? 1 : ws2Set.has(nid) && !ws1Set.has(nid) ? 2 : 0;
    const fs = firstSeen.get(nid);
    const ws1Txt = (vRec && vRec.ws1Label) || build.ws1Label || "Weapon Set 1 (Main DPS)";
    const ws2Txt = (vRec && vRec.ws2Label) || build.ws2Label || (build.clearSkill ? `Weapon Set 2 (Clear: ${build.clearSkill})` : "Weapon Set 2");
    const wsTag = ws === 1 ? ` | ${ws1Txt}` : ws === 2 ? ` | ${ws2Txt}` : "";
    const note =
      fs && fs.stage === stg.stage
        ? `NEW in Stage ${stg.stage} (${stg.label}, Lv ${stg.level})${wsTag}`
        : `Keep from Stage ${fs ? fs.stage : 1} (${fs ? fs.label : "Start"}, Lv ${fs ? fs.level : 14})${wsTag}`;
    const chosen = stg.attrChoices?.[nid] && resolveNodeForBuild(nd, stg, nid)?.name;
    passives.push({
      id: nd.sid,
      weapon_set: ws,
      additional_text: stripBraces(chosen ? `${note} · ${chosen}` : note),
    });
  }

  const skills = [];
  const links = variantStageLinks(stg, vRec, endgame);
  for (const grp of links) {
    if (grp.innate || grp.role === "innate") continue;
    const gMeta = state.catalog.gems[grp.name];
    if (!gMeta || !gMeta.gid) continue;
    const sups = (grp.supports || [])
      .map((sn) => state.catalog.gems[sn] && state.catalog.gems[sn].gid)
      .filter(Boolean);
    const obj = {
      id: gMeta.gid,
      additional_text: stripBraces(`Level ${grp.level || 20}${grp.quality ? `, ${grp.quality}% Quality` : ""}`),
    };
    if (sups.length) obj.support_skills = sups;
    skills.push(obj);
  }

  if (baseExport && !vRec?.gearSlots?.length) return { ...baseExport, skills };
  const spirit = endgame && vRec?.skillGroups?.length
    ? links.filter(g => g.role === "spirit").map(g => g.name) : stg.spiritGems || [];
  return {
    name: stripBraces(`${build.ascendancy} ${build.mainSkill} - 0${stg.stage} ${stg.label} (Lv ${stg.level})`),
    ascendancy: ascCluster.internalId || "",
    author: "PoE2 Build Engine",
    description: stripBraces(
      `Stage ${stg.stage}/${stages.length}: ${stg.label} (Lv ${stg.level})\n` +
        `Active Skill: ${stg.skill} (${stg.unlockLabel || (stg.uncutTier > 0 ? `Uncut Skill Gem Lv ${stg.uncutTier}` : "Innate Skill")})\n` +
        `Supports: ${(stg.supports || []).join(", ") || "None"}\n` +
        `Spirit: ${spirit.join(", ") || "None"}\n` +
        `Passives: ${stg.passiveCount} (${respecText(stg)})` +
        (stg.playTip ? `\nHow to Play: ${stg.playTip}` : "")
    ),
    passives,
    skills,
    inventory_slots: [],
  };
}

const CRC_TABLE = (() => {
  const t = new Uint32Array(256);
  for (let i = 0; i < 256; i++) {
    let c = i;
    for (let k = 0; k < 8; k++) c = (c & 1) ? (0xedb88320 ^ (c >>> 1)) : (c >>> 1);
    t[i] = c >>> 0;
  }
  return t;
})();

function crc32(bytes) {
  let c = 0xffffffff;
  for (let i = 0; i < bytes.length; i++) c = CRC_TABLE[(c ^ bytes[i]) & 0xff] ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}

function createStoreZip(files) {
  const enc = new TextEncoder();
  const localParts = [];
  const centralParts = [];
  let offset = 0;

  for (const f of files) {
    const nameBytes = enc.encode(f.name);
    const dataBytes = enc.encode(f.content);
    const crc = crc32(dataBytes);

    const lh = new ArrayBuffer(30);
    const lv = new DataView(lh);
    lv.setUint32(0, 0x04034b50, true);
    lv.setUint16(4, 20, true);
    lv.setUint16(6, 0x0800, true); // UTF-8
    lv.setUint16(8, 0, true); // STORE
    lv.setUint16(10, 0, true);
    lv.setUint16(12, 0, true);
    lv.setUint32(14, crc, true);
    lv.setUint32(18, dataBytes.length, true);
    lv.setUint32(22, dataBytes.length, true);
    lv.setUint16(26, nameBytes.length, true);
    lv.setUint16(28, 0, true);
    localParts.push(new Uint8Array(lh), nameBytes, dataBytes);

    const ch = new ArrayBuffer(46);
    const cv = new DataView(ch);
    cv.setUint32(0, 0x02014b50, true);
    cv.setUint16(4, 20, true);
    cv.setUint16(6, 20, true);
    cv.setUint16(8, 0x0800, true);
    cv.setUint16(10, 0, true);
    cv.setUint16(12, 0, true);
    cv.setUint16(14, 0, true);
    cv.setUint32(16, crc, true);
    cv.setUint32(20, dataBytes.length, true);
    cv.setUint32(24, dataBytes.length, true);
    cv.setUint16(28, nameBytes.length, true);
    cv.setUint16(30, 0, true);
    cv.setUint16(32, 0, true);
    cv.setUint16(34, 0, true);
    cv.setUint16(36, 0, true);
    cv.setUint32(38, 0, true);
    cv.setUint32(42, offset, true);
    centralParts.push(new Uint8Array(ch), nameBytes);

    offset += 30 + nameBytes.length + dataBytes.length;
  }

  let centralSize = 0;
  for (const p of centralParts) centralSize += p.length;

  const eocd = new ArrayBuffer(22);
  const ev = new DataView(eocd);
  ev.setUint32(0, 0x06054b50, true);
  ev.setUint16(4, 0, true);
  ev.setUint16(6, 0, true);
  ev.setUint16(8, files.length, true);
  ev.setUint16(10, files.length, true);
  ev.setUint32(12, centralSize, true);
  ev.setUint32(16, offset, true);
  ev.setUint16(20, 0, true);

  return new Blob([...localParts, ...centralParts, new Uint8Array(eocd)], { type: "application/zip" });
}

// ---------------------------------------------------------------------------
// Active View Resolution & Filtering
// ---------------------------------------------------------------------------

function currentViewKey() {
  return `${state.tier}__${state.playstyle}__${state.oneButton ? "1b" : "all"}`;
}

function getCurrentViewMeta() {
  return (state.index && state.index.views && state.index.views[currentViewKey()]) || null;
}

function applyActiveLensToBuild(b, tierKey = state.tier, playstyleKey = state.playstyle) {
  if (!b || !b.unified) return b;
  if (playstyleKey === "hardcore" && b.hardcoreCheckpoints) {
    b = {...b, ...b.hardcoreSummary, checkpoints: b.hardcoreCheckpoints};
  }
  const vSum = (b.variantsSummary && (b.variantsSummary[playstyleKey] || b.variantsSummary.balanced)) || null;
  const cpKey = (tierKey === "league_start" || tierKey === "ssf") ? "starter" : (tierKey === "mid_game" ? "mid_game" : "endgame");
  const cp = (b.checkpoints && b.checkpoints[cpKey]) || null;
  const out = {
    ...b,
    budgetTier: tierKey,
    endgameDps: b.endgameDps || b.dps,
    endgameEhp: b.endgameEhp || b.ehp,
  };
  if (cpKey === "endgame" && vSum) {
    if (vSum.dps != null) out.dps = vSum.dps;
    if (vSum.ehp != null) out.ehp = vSum.ehp;
    if (vSum.physMaxHit != null) out.physMaxHit = vSum.physMaxHit;
    if (vSum.eleMaxHit != null) out.eleMaxHit = vSum.eleMaxHit;
    if (vSum.chaosMaxHit != null) out.chaosMaxHit = vSum.chaosMaxHit;
    if (vSum.bossKillPct != null) out.bossKillPct = vSum.bossKillPct;
    if (vSum.bossTtk != null) out.bossTtk = vSum.bossTtk;
    if (vSum.mapsPerHour != null) out.mapsPerHour = vSum.mapsPerHour;
    if (vSum.mapSurvivalPct != null) out.mapSurvivalPct = vSum.mapSurvivalPct;
    if (vSum.divines != null) out.divines = vSum.divines;
    if (vSum.uniquesCount != null) out.activeUniquesCount = vSum.uniquesCount;
  } else if (cp) {
    if (cp.dps != null) out.dps = cp.dps;
    if (cp.ehp != null) out.ehp = cp.ehp;
    if (cp.physMaxHit != null) out.physMaxHit = cp.physMaxHit;
    if (cp.eleMaxHit != null) out.eleMaxHit = cp.eleMaxHit;
    if (cp.bossKillPct != null) out.bossKillPct = cp.bossKillPct;
    if (cp.bossTtk != null) out.bossTtk = cp.bossTtk;
    if (cp.mapsPerHour != null) out.mapsPerHour = cp.mapsPerHour;
    if (cp.mapSurvivalPct != null) out.mapSurvivalPct = cp.mapSurvivalPct;
    if (cp.divines != null) out.divines = cp.divines;
    out.activeUniquesCount = cpKey === "starter" ? 0 : (cp.uniquesCount ?? (b.uniques?.length || 0));
    out.charLevel = cpKey === "starter" ? 88 : 92;
  }
  return forComboContext(out, vSum, cpKey === "endgame");
}

function toggleHCExploration() {
  const keys = ["classFilter", "ascFilter", "search", "oneButton", "dedupe",
    "onlyEngineCombos", "onlySameSkill", "onlyStarterViable", "onlyNew10"];
  if (!state.showUnqualified) {
    state.strictFilters = Object.fromEntries(keys.map(k => [k, state[k]]));
  } else {
    Object.assign(state, state.strictFilters);
    state.strictFilters = null;
    document.getElementById("searchInput").value = state.search;
  }
  state.showUnqualified = !state.showUnqualified;
}

function expandedHC() {
  return state.playstyle === "hardcore" && state.showUnqualified;
}

function hcDetails(build, stage) {
  const report = state.index.builds[build.id]?.hcChecks;
  if (!report) return "";
  const parts = [];
  for (const key of ["endgame", "starter", "mid_game"]) {
    const data = report[key];
    if (!data) continue;
    const label = {endgame: "HC endgame", starter: "Starter / SSF", mid_game: "Mid-game"}[key];
    const shared = key !== "endgame" && report.shared ? " · shared checkpoint" : "";
    const items = (data.failed || []).map(x => `<li>${esc(x)}</li>`);
    for (const msg of data.missing || []) items.push(`<li class="hc-missing">Missing result · ${esc(msg)}</li>`);
    parts.push(`<details ${key === "endgame" || key === stage ? "open" : ""}>
      <summary>${label}${shared} · ${data.failed?.length ? "Unqualified" : "Incomplete evidence"}</summary>
      <ul>${items.join("")}</ul></details>`);
  }
  return parts.length ? `<div class="hc-details">${parts.join("")}</div>` : "";
}

function getAllPoolRows(view) {
  if (!view) return [];
  const rows = [];
  for (const ent of view.entries) {
    const bRaw = state.index.builds[ent.id];
    if (!bRaw) continue;
    const b = applyActiveLensToBuild(bRaw);
    rows.push({
      ...b,
      rankAll: ent.rankAll || null,
      rankUnique: ent.rankUnique || null,
      rankAsc: ent.rankAsc || null,
      viewRank: ent.rankUnique || ent.rankAll || ent.rankAsc || 999,
      viewScore: ent.viewScore,
      niches: ent.niches || [],
      isDedicated1b: ent.isDedicated1b,
    });
  }
  rows.sort((a, b) => b.viewScore - a.viewScore || b.dps - a.dps);
  if (expandedHC()) {
    // Use the canonical build pools, before any budget or Hardcore exclusions.
    const pool = state.index.views[`endgame__balanced__${state.oneButton ? "1b" : "all"}`];
    const ranked = new Set(rows.map(r => r.id));
    for (const {id} of pool?.entries || []) {
      const raw = state.index.builds[id];
      if (ranked.has(id) || !raw?.variantsSummary?.hardcore) continue;
      const b = applyActiveLensToBuild(raw);
      rows.push({...b, unqualified: true, viewRank: Infinity, viewScore: 0, niches: [],
        endgameDps: raw.variantsSummary.hardcore.dps, isDedicated1b: !!raw.oneButton});
    }
  }
  return rows;
}

function dedupeBySkill(rows) {
  const seen = new Set();
  const out = [];
  for (const r of rows) {
    if (seen.has(r.mainSkill)) continue;
    seen.add(r.mainSkill);
    out.push(r);
  }
  return out;
}

function getViewRows(ignoreClassAndSearch = false) {
  const view = getCurrentViewMeta();
  if (!view) return [];

  // Filter the full pool before choosing the best build for each skill.
  let filtered = getAllPoolRows(view);
  if (state.workspaceTab === "analytics") filtered = filtered.filter(r => !r.unqualified);
  let searchRankMap = null;
  if (!ignoreClassAndSearch) {
    if (state.onlyEngineCombos) filtered = filtered.filter((r) => engineCombos(r).length);
    if (state.onlySameSkill) filtered = filtered.filter((r) => Boolean(r.sameSkillStartToEnd));
    if (state.onlyStarterViable) filtered = filtered.filter((r) => r.starterViable !== false);
    if (state.onlyNew10) filtered = filtered.filter((r) => Boolean(r.hasNew10 || isNew10Class(r.className) || isNew10Asc(r.ascendancy) || isNew10Gem(r.mainSkill)));
    if (state.classFilter) filtered = filtered.filter((r) => r.className === state.classFilter);
    if (state.ascFilter) filtered = filtered.filter((r) => r.ascendancy === state.ascFilter);
    if (state.search.trim()) {
      const q = state.search.trim().toLowerCase();
      searchRankMap = new Map();
      filtered = filtered.filter((r) => {
        const ms = r.mainSkill.toLowerCase();
        if (ms === q) { searchRankMap.set(r.id, 0); return true; }
        if (ms.startsWith(q) || ms.includes(q)) { searchRankMap.set(r.id, 1); return true; }
        if (r.ascendancy.toLowerCase().includes(q) || r.className.toLowerCase().includes(q)) {
          searchRankMap.set(r.id, 2);
          return true;
        }
        if (
          (r.anoint || "").toLowerCase().includes(q) ||
          (r.keystones || []).some((k) => k.toLowerCase().includes(q)) ||
          (r.uniques || []).some((u) => u.name.toLowerCase().includes(q))
        ) {
          searchRankMap.set(r.id, 3);
          return true;
        }
        if ((r.comboPartner || "").toLowerCase().includes(q)) { searchRankMap.set(r.id, 4); return true; }
        if ((r.skillGroups || []).some((g) => g.gems.some((gm) => gm.n.toLowerCase().includes(q)))) {
          searchRankMap.set(r.id, 4);
          return true;
        }
        if (matchesEngineCombo(r, q)) { searchRankMap.set(r.id, 4); return true; }
        return false;
      });
    }
  }
  state.lastPreDedupeCount = filtered.length;
  if (state.dedupe === "unique") filtered = dedupeBySkill(filtered);
  filtered.forEach((build, index) => {
    if (!build.unqualified) build.viewRank = index + 1;
    build._searchTier = searchRankMap?.get(build.id) ?? 0;
  });

  const sorters = {
    score: (a, b) => b.viewScore - a.viewScore || b.dps - a.dps,
    starter: (a, b) =>
      (Number(b.starterViable !== false) - Number(a.starterViable !== false)) ||
      (((b.powerCurve?.minPar || 0) + (b.powerCurve?.earlyPar || 0)) - ((a.powerCurve?.minPar || 0) + (a.powerCurve?.earlyPar || 0))) ||
      (b.viewScore - a.viewScore),
    dps: (a, b) => b.dps - a.dps,
    ehp: (a, b) => b.ehp - a.ehp,
    maps: (a, b) => b.mapsPerHour - a.mapsPerHour || b.viewScore - a.viewScore,
    ttk: (a, b) => a.bossTtk - b.bossTtk || b.bossKillPct - a.bossKillPct,
    value: (a, b) => (b.radar.value || 0) - (a.radar.value || 0),
  };
  const baseSort = sorters[state.sortBy] || sorters.score;
  filtered.sort((a, b) => Number(!!a.unqualified) - Number(!!b.unqualified) || ((a._searchTier || 0) - (b._searchTier || 0)) || baseSort(a, b));
  return filtered;
}

// ---------------------------------------------------------------------------
// Controls & KPI Rendering
// ---------------------------------------------------------------------------

function buildModes() {
  return state.manifest.tiers.filter((t) => t.key !== "super_budget");
}

function initExplorer() {
  const m = state.manifest;
  document.getElementById("corpusSummary").textContent = fmtInt(m.exportedBuildsCount);
  document.getElementById("simulationCount").textContent = fmtInt(m.totalArchiveEpisodes);
  document.getElementById("footerTreeVer").textContent = m.treeVersion.replace("_", ".");
  document.getElementById("btnPatchInfo").hidden = m.treeVersion !== "1_0";

  const classes = state.topo.classes.map((c) => c.name).sort();
  const classSelect = document.getElementById("classFilterSelect");
  for (const name of classes) classSelect.add(new Option(name, name));

  const tiers = document.getElementById("tierSwitcher");
  tiers.replaceChildren();
  for (const mode of buildModes()) {
    tiers.add(new Option(`${mode.label} · ${mode.short}`, mode.key));
  }
  tiers.value = state.tier;

  const playstyles = document.getElementById("playstyleSwitcher");
  playstyles.replaceChildren();
  for (const [key, info] of Object.entries(m.playstyles)) {
    const option = new Option(info.label, key);
    option.title = info.tooltip;
    playstyles.add(option);
  }
  playstyles.value = state.playstyle;
}

function renderTopBarAndControls() {
  const mode = state.manifest.tiers.find((t) => t.key === state.tier);
  document.getElementById("modeName").textContent = mode.label;
  document.getElementById("modeGoal").textContent = mode.short;
  const hcToggle = document.getElementById("btnUnqualified");
  hcToggle.hidden = state.playstyle !== "hardcore";
  hcToggle.setAttribute("aria-pressed", String(expandedHC()));
  const pool = getAllPoolRows(getCurrentViewMeta());
  const classes = new Set(pool.map(b => b.className));
  const classSelect = document.getElementById("classFilterSelect");
  for (const option of classSelect.options) {
    option.hidden = !!option.value && state.playstyle === "hardcore" && !classes.has(option.value);
  }
  if (!classes.has(state.classFilter)) state.classFilter = "";
  if (state.ascFilter && !pool.some(b => b.ascendancy === state.ascFilter &&
      (!state.classFilter || b.className === state.classFilter))) state.ascFilter = "";
  classSelect.value = state.classFilter;
  document.getElementById("playstyleSwitcher").title = state.manifest.playstyles[state.playstyle].tooltip;
  const obBtn = document.getElementById("btnOneButtonToggle");
  obBtn.setAttribute("aria-pressed", String(state.oneButton));

  const ecBtn = document.getElementById("btnEngineCombosToggle");
  if (ecBtn) ecBtn.setAttribute("aria-pressed", String(state.onlyEngineCombos));

  const ssBtn = document.getElementById("btnSameSkillToggle");
  if (ssBtn) ssBtn.setAttribute("aria-pressed", String(state.onlySameSkill));

  const svBtn = document.getElementById("btnStarterViableToggle");
  if (svBtn) svBtn.setAttribute("aria-pressed", String(state.onlyStarterViable));

  const n10Btn = document.getElementById("btnNew10Toggle");
  if (n10Btn) {
    const has10Manifest = Boolean(state.manifest && state.manifest.treeVersion !== "0_5");
    n10Btn.hidden = !has10Manifest;
    n10Btn.setAttribute("aria-pressed", String(state.onlyNew10));
  }

  document.querySelectorAll("#dedupeSwitcher .seg-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.dedupe === state.dedupe);
    b.setAttribute("aria-pressed", String(b.dataset.dedupe === state.dedupe));
  });

  // Sync collapsible More Filters drawer
  const drawer = document.getElementById("moreFiltersDrawer");
  const toggleBtn = document.getElementById("btnToggleMoreFilters");
  if (drawer && toggleBtn) {
    drawer.hidden = !state.moreFiltersOpen;
    toggleBtn.setAttribute("aria-expanded", String(state.moreFiltersOpen));
    toggleBtn.classList.toggle("open", state.moreFiltersOpen);
  }

  // Sync primary workspace tabs (Builds vs Meta Analytics)
  const isBuilds = state.workspaceTab === "builds";
  document.querySelectorAll("[data-ws-tab]").forEach((tab) => {
    const active = tab.dataset.wsTab === state.workspaceTab;
    tab.classList.toggle("active", active);
    if (active) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
  });
  document.getElementById("buildsSectionTitle").textContent = isBuilds ? "Build Explorer" : "Meta Analytics";
  document.querySelector(".explorer-tools").hidden = !isBuilds;
  const buildsSec = document.getElementById("buildsSection");
  const analyticsSec = document.getElementById("analyticsSection");
  buildsSec.hidden = !isBuilds;
  analyticsSec.hidden = isBuilds;
}

function renderFiltersAndProvenance() {
  const poolRows = getAllPoolRows(getCurrentViewMeta());
  const ascSet = new Set(poolRows
    .filter((r) => !state.classFilter || r.className === state.classFilter)
    .map((r) => r.ascendancy));
  const ascSel = document.getElementById("ascFilterSelect");
  const curAsc = state.ascFilter;
  ascSel.innerHTML = `<option value="">All Ascendancies</option>` +
    Array.from(ascSet).sort().map((a) => `<option value="${esc(a)}" ${a === curAsc ? "selected" : ""}>${esc(a)}${isNew10Asc(a) ? " (New 1.0)" : ""}</option>`).join("");

  // Provenance bar
  const view = getCurrentViewMeta();
  const prov = document.getElementById("viewProvenance");
  if (!view) {
    prov.innerHTML = `<span>No archive data for this view yet.</span>`;
  } else {
    const kindLabels = {
      dedicated: ["prov-dedicated", `Dedicated ${state.playstyle.toUpperCase()} Archive · ${fmtInt(view.episodes)} episodes · ${view.archetypes} archetypes`],
      rerank_preview: ["prov-preview", `Re-ranked Preview from Softcore Archive (${fmtInt(view.episodes)} eps) using ${state.playstyle} weights`],
      filtered_1b_preview: ["prov-preview", `1-Button Compatible Preview filtered from ${fmtInt(view.episodes)} Softcore episodes`],
      hybrid_1b_preview: ["prov-preview", `Dedicated 1-Button + Compatible Skills from ${fmtInt(view.episodes)} episodes`],
      rerank_1b_preview: ["prov-preview", `1-Button + ${state.playstyle} Re-ranked Preview (${fmtInt(view.episodes)} eps)`],
    };
    const [cls, txt] = kindLabels[view.sourceKind] || ["prov-preview", view.sourceKind];
    prov.innerHTML = `
      <span class="prov-badge ${cls}">${esc(txt)}</span>
      <span>${expandedHC() ? "Unqualified builds are unranked. Open one to see failed and missing HC checks." : "Open a build to view its passive tree and leveling guide."}</span>
    `;
  }

  const hasFilter = Boolean(
    state.classFilter || state.ascFilter || state.search.trim() || expandedHC() || state.oneButton || state.onlyEngineCombos || state.onlySameSkill || state.onlyStarterViable || state.onlyNew10 || state.dedupe !== "unique"
  );
  document.getElementById("btnResetFilters").hidden = !(expandedHC() || state.classFilter || state.ascFilter || state.search.trim() || state.onlyEngineCombos || state.onlySameSkill || state.onlyStarterViable || state.onlyNew10);
  const clearAllBtn = document.getElementById("btnClearAllFilters");
  if (clearAllBtn) clearAllBtn.hidden = !hasFilter;

  // Update Engine Combos filter pill count (gracefully hidden when 0 combos exist in current filtered scope)
  const ecCountEl = document.getElementById("engineCombosCount");
  if (ecCountEl) {
    let comboScope = poolRows.filter((r) => engineCombos(r).length);
    if (state.classFilter) comboScope = comboScope.filter((r) => r.className === state.classFilter);
    if (state.ascFilter) comboScope = comboScope.filter((r) => r.ascendancy === state.ascFilter);
    const comboCnt = state.dedupe === "unique" ? dedupeBySkill(comboScope).length : comboScope.length;
    ecCountEl.textContent = String(comboCnt);
    ecCountEl.hidden = comboCnt <= 0;
  }

  const ssCountEl = document.getElementById("sameSkillCount");
  if (ssCountEl) {
    let ssScope = poolRows.filter((r) => Boolean(r.sameSkillStartToEnd));
    if (state.classFilter) ssScope = ssScope.filter((r) => r.className === state.classFilter);
    if (state.ascFilter) ssScope = ssScope.filter((r) => r.ascendancy === state.ascFilter);
    const ssCnt = state.dedupe === "unique" ? dedupeBySkill(ssScope).length : ssScope.length;
    ssCountEl.textContent = String(ssCnt);
    ssCountEl.hidden = ssCnt <= 0;
  }

  const svCountEl = document.getElementById("starterViableCount");
  if (svCountEl) {
    let svScope = poolRows.filter((r) => r.starterViable !== false);
    if (state.classFilter) svScope = svScope.filter((r) => r.className === state.classFilter);
    if (state.ascFilter) svScope = svScope.filter((r) => r.ascendancy === state.ascFilter);
    const svCnt = state.dedupe === "unique" ? dedupeBySkill(svScope).length : svScope.length;
    svCountEl.textContent = String(svCnt);
    svCountEl.hidden = svCnt <= 0;
  }

  const n10CountEl = document.getElementById("new10Count");
  if (n10CountEl) {
    let n10Scope = poolRows.filter((r) => Boolean(r.hasNew10 || isNew10Class(r.className) || isNew10Asc(r.ascendancy) || isNew10Gem(r.mainSkill)));
    if (state.classFilter) n10Scope = n10Scope.filter((r) => r.className === state.classFilter);
    if (state.ascFilter) n10Scope = n10Scope.filter((r) => r.ascendancy === state.ascFilter);
    const n10Cnt = state.dedupe === "unique" ? dedupeBySkill(n10Scope).length : n10Scope.length;
    n10CountEl.textContent = String(n10Cnt);
    n10CountEl.hidden = n10Cnt <= 0;
  }

  // Count active drawer filters for the "More Filters" badge
  const drawerActiveItems = [];
  if (expandedHC()) drawerActiveItems.push({ key: "unqualified", label: "Including unqualified" });
  if (state.ascFilter) drawerActiveItems.push({ key: "asc", label: `Ascendancy: ${state.ascFilter}` });
  if (state.oneButton) drawerActiveItems.push({ key: "1b", label: "1-Button Only" });
  if (state.onlyEngineCombos) drawerActiveItems.push({ key: "combos", label: "Engine Combos" });
  if (state.onlySameSkill) drawerActiveItems.push({ key: "sameskill", label: "Same Skill Act 1→End" });
  if (state.onlyStarterViable) drawerActiveItems.push({ key: "starter", label: "Starter / SSF Viable" });
  if (state.onlyNew10) drawerActiveItems.push({ key: "new10", label: "New in 1.0" });
  if (state.dedupe === "all") drawerActiveItems.push({ key: "dedupe", label: "All builds" });

  const badge = document.getElementById("activeFiltersBadge");
  if (badge) {
    badge.textContent = String(drawerActiveItems.length);
    badge.hidden = drawerActiveItems.length === 0;
  }

  const chipsWrap = document.getElementById("activeFilterChips");
  if (chipsWrap) {
    if (drawerActiveItems.length > 0 && !state.moreFiltersOpen) {
      chipsWrap.hidden = false;
      chipsWrap.innerHTML =
        `<span class="af-label">Active:</span>` +
        drawerActiveItems
          .map(
            (it) =>
              `<button type="button" class="af-chip" data-clear-filter="${esc(it.key)}"><span>${esc(it.label)}</span><span aria-hidden="true">×</span></button>`
          )
          .join("") +
        `<button type="button" class="btn-link" data-clear-filter="all">Clear all</button>`;
    } else {
      chipsWrap.hidden = true;
      chipsWrap.innerHTML = "";
    }
  }
}

function renderHeroKpis(rows) {
  if (!rows.length) {
    ["kpiPeakDps", "kpiFastTtk", "kpiPeakMaps", "kpiPeakEhp"].forEach((id) => (document.getElementById(id).textContent = "—"));
    ["kpiPeakDpsSub", "kpiFastTtkSub", "kpiPeakMapsSub", "kpiPeakEhpSub"].forEach((id) => (document.getElementById(id).textContent = "No matching builds"));
    return;
  }
  const bestDps = rows.reduce((a, b) => (b.dps > a.dps ? b : a), rows[0]);
  const bestTtk = rows.reduce((a, b) => (b.bossTtk < a.bossTtk ? b : a), rows[0]);
  const bestMap = rows.reduce((a, b) => (b.mapsPerHour > a.mapsPerHour ? b : a), rows[0]);
  const bestEhp = rows.reduce((a, b) => (b.ehp > a.ehp ? b : a), rows[0]);

  document.getElementById("kpiPeakDps").textContent = fmtCompact(bestDps.dps);
  document.getElementById("kpiPeakDpsSub").textContent = `${bestDps.ascendancy} · ${bestDps.mainSkill}`;

  document.getElementById("kpiFastTtk").textContent = `${bestTtk.bossTtk.toFixed(1)}s`;
  document.getElementById("kpiFastTtkSub").textContent = `${bestTtk.ascendancy} · ${bestTtk.bossKillPct.toFixed(0)}% Arbiter kill`;

  document.getElementById("kpiPeakMaps").textContent = `${bestMap.mapsPerHour.toFixed(1)} / hr`;
  document.getElementById("kpiPeakMapsSub").textContent = `${bestMap.ascendancy} · ${bestMap.mainSkill}`;

  document.getElementById("kpiPeakEhp").textContent = fmtCompact(bestEhp.ehp);
  document.getElementById("kpiPeakEhpSub").textContent = `${bestEhp.ascendancy} · ${bestEhp.mainSkill}`;
}

// ---------------------------------------------------------------------------
// Interactive Scatter / Bubble Chart
// ---------------------------------------------------------------------------

function renderScatterChart(rows) {
  const canvas = document.getElementById("scatterCanvas");
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const w = canvas.clientWidth || 720;
  const h = canvas.clientHeight || 360;
  canvas.width = Math.round(w * dpr);
  canvas.height = Math.round(h * dpr);

  const ctx = canvas.getContext("2d");
  ctx.save();
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);

  const pad = { l: 58, r: 24, t: 20, b: 42 };
  const plotW = w - pad.l - pad.r;
  const plotH = h - pad.t - pad.b;

  if (!rows.length) {
    ctx.fillStyle = "#7c8aa3";
    ctx.font = "600 13px 'Plus Jakarta Sans', sans-serif";
    ctx.textAlign = "center";
    ctx.fillText("No builds match the current filters.", w / 2, h / 2);
    ctx.restore();
    state.scatterPoints = [];
    return;
  }

  const mode = state.scatterAxis;
  const subMap = {
    dps_ehp: "Effective DPS vs Total EHP (bubble size = T15 Maps/hr · dashed gold = Pareto frontier)",
    ttk_maps: "Pinnacle Boss TTK (faster right →) vs T15 Maps/hr (bubble size = Total EHP)",
    fit_cost: "Estimated gear cost vs Engine Score (bubble size = Effective DPS · top-left = best value)",
  };
  document.getElementById("scatterSubtitle").textContent = subMap[mode] || "";

  let xVals, yVals, sVals, xMin, xMax, yMin, yMax, xFn, yFn, xLabel, yLabel, xTicks, yTicks, higherXBest = true;

  if (mode === "dps_ehp") {
    xVals = rows.map((r) => Math.log10(Math.max(1000, r.dps)));
    yVals = rows.map((r) => Math.log10(Math.max(2000, r.ehp)));
    sVals = rows.map((r) => r.mapsPerHour);
    xMin = Math.min(...xVals) - 0.14;
    xMax = Math.max(...xVals) + 0.14;
    yMin = Math.min(...yVals) - 0.12;
    yMax = Math.max(...yVals) + 0.12;
    xFn = (v) => pad.l + ((v - xMin) / Math.max(0.1, xMax - xMin)) * plotW;
    yFn = (v) => pad.t + plotH - ((v - yMin) / Math.max(0.1, yMax - yMin)) * plotH;
    xLabel = "Effective DPS (log scale)";
    yLabel = "Total EHP (log scale)";
    xTicks = [10000, 30000, 100000, 300000, 1000000, 3000000].filter((t) => Math.log10(t) >= xMin && Math.log10(t) <= xMax).map((t) => ({ v: Math.log10(t), l: fmtCompact(t) }));
    yTicks = [5000, 10000, 25000, 50000, 100000, 250000].filter((t) => Math.log10(t) >= yMin && Math.log10(t) <= yMax).map((t) => ({ v: Math.log10(t), l: fmtCompact(t) }));
  } else if (mode === "ttk_maps") {
    // Reversed TTK so fastest boss kill is on the RIGHT (top-right = Apex!)
    xVals = rows.map((r) => r.bossTtk);
    yVals = rows.map((r) => r.mapsPerHour);
    sVals = rows.map((r) => Math.sqrt(Math.max(1000, r.ehp)));
    xMin = 0;
    xMax = Math.max(30, Math.min(125, Math.max(...xVals) + 5));
    yMin = Math.max(0, Math.min(...yVals) - 2);
    yMax = Math.max(...yVals) + 2.5;
    xFn = (v) => pad.l + ((xMax - v) / Math.max(1, xMax - xMin)) * plotW;
    yFn = (v) => pad.t + plotH - ((v - yMin) / Math.max(1, yMax - yMin)) * plotH;
    xLabel = "Pinnacle Boss TTK (faster →)";
    yLabel = "T15 Maps / hr";
    xTicks = [0, 15, 30, 60, 90, 120].filter((t) => t <= xMax).map((t) => ({ v: t, l: `${t}s` }));
    const yStep = yMax - yMin > 20 ? 5 : 4;
    yTicks = [];
    for (let yv = Math.ceil(yMin / yStep) * yStep; yv <= yMax; yv += yStep) yTicks.push({ v: yv, l: `${yv}` });
  } else {
    xVals = rows.map((r) => r.divines);
    yVals = rows.map((r) => r.viewScore);
    sVals = rows.map((r) => Math.log10(Math.max(1000, r.dps)));
    const rawMinCost = Math.min(...xVals);
    const rawMaxCost = Math.max(...xVals);
    const costSpan = Math.max(1, rawMaxCost - rawMinCost);
    const xStep = costSpan > 80 ? 25 : costSpan > 35 ? 10 : costSpan > 15 ? 5 : costSpan > 4 ? 1 : 0.5;
    xMin = rawMinCost > xStep * 2 ? Math.max(0, Math.floor((rawMinCost - costSpan * 0.14) / xStep) * xStep) : 0;
    xMax = Math.max(xMin + xStep, Math.ceil((rawMaxCost + costSpan * 0.12) / xStep) * xStep);
    yMin = Math.max(0, Math.min(...yVals) - 4);
    yMax = Math.max(...yVals) + 4;
    xFn = (v) => pad.l + ((v - xMin) / Math.max(0.5, xMax - xMin)) * plotW;
    yFn = (v) => pad.t + plotH - ((v - yMin) / Math.max(1, yMax - yMin)) * plotH;
    xLabel = "Estimated Cost (Divines)";
    yLabel = "Engine Score";
    higherXBest = false;
    xTicks = [];
    for (let xv = xMin; xv <= xMax + 0.001; xv += xStep) xTicks.push({ v: xv, l: `${Number(xv.toFixed(1))}d` });
    yTicks = [];
    for (let yv = Math.ceil(yMin / 10) * 10; yv <= yMax; yv += 10) yTicks.push({ v: yv, l: `${yv}` });
  }

  // Gridlines & ticks
  ctx.strokeStyle = "rgba(148, 163, 184, 0.11)";
  ctx.lineWidth = 1;
  ctx.font = "500 10.5px 'JetBrains Mono', monospace";
  ctx.fillStyle = "#7c8aa3";

  ctx.textAlign = "center";
  ctx.textBaseline = "top";
  for (const tk of xTicks) {
    const px = xFn(tk.v);
    ctx.beginPath();
    ctx.moveTo(px, pad.t);
    ctx.lineTo(px, pad.t + plotH);
    ctx.stroke();
    ctx.fillText(tk.l, px, pad.t + plotH + 6);
  }

  ctx.textAlign = "right";
  ctx.textBaseline = "middle";
  for (const tk of yTicks) {
    const py = yFn(tk.v);
    ctx.beginPath();
    ctx.moveTo(pad.l, py);
    ctx.lineTo(pad.l + plotW, py);
    ctx.stroke();
    ctx.fillText(tk.l, pad.l - 8, py);
  }

  // Axes titles
  ctx.fillStyle = "#94a3b8";
  ctx.font = "600 11px 'Plus Jakarta Sans', sans-serif";
  ctx.textAlign = "center";
  ctx.fillText(xLabel, pad.l + plotW / 2, h - 13);
  ctx.save();
  ctx.translate(15, pad.t + plotH / 2);
  ctx.rotate(-Math.PI / 2);
  ctx.fillText(yLabel, 0, 0);
  ctx.restore();

  // Quadrant hint labels
  ctx.font = "700 10px 'Plus Jakarta Sans', sans-serif";
  ctx.fillStyle = "rgba(229, 185, 98, 0.35)";
  ctx.textAlign = "right";
  if (mode === "dps_ehp") ctx.fillText("META APEX (HIGH DPS + HIGH EHP)", pad.l + plotW - 8, pad.t + 14);
  else if (mode === "ttk_maps") ctx.fillText("SPEED APEX (FAST BOSS + FAST MAPS)", pad.l + plotW - 8, pad.t + 14);
  else {
    ctx.textAlign = "left";
    ctx.fillText("HIGHEST VALUE / DIVINE", pad.l + 8, pad.t + 14);
  }

  // Compute screen coordinates
  const sMin = Math.min(...sVals);
  const sMax = Math.max(...sVals);
  const pts = rows.map((r, i) => {
    const normS = sMax > sMin ? (sVals[i] - sMin) / (sMax - sMin) : 0.5;
    return {
      build: r,
      x: xFn(xVals[i]),
      y: yFn(yVals[i]),
      rawX: xVals[i],
      rawY: yVals[i],
      r: 5.5 + normS * 9.5,
      color: classColor(r.className),
    };
  });

  // Pareto frontier (top-right in dps_ehp & ttk_maps; top-left in fit_cost)
  const sortedForPareto = [...pts].sort((a, b) =>
    higherXBest ? b.x - a.x || a.y - b.y : a.x - b.x || a.y - b.y
  );
  const frontier = [];
  let bestYScreen = Infinity;
  for (const p of sortedForPareto) {
    if (p.y < bestYScreen - 0.5) {
      frontier.push(p);
      bestYScreen = p.y;
    }
  }
  if (frontier.length >= 2) {
    frontier.sort((a, b) => a.x - b.x);
    ctx.save();
    ctx.setLineDash([5, 5]);
    ctx.strokeStyle = "rgba(229, 185, 98, 0.52)";
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    frontier.forEach((p, idx) => (idx === 0 ? ctx.moveTo(p.x, p.y) : ctx.lineTo(p.x, p.y)));
    ctx.stroke();
    ctx.restore();
  }

  // Draw bubbles first (non-hovered, then hovered on top), then crisp labels in a separate pass
  const frontierSet = new Set(frontier.map((p) => p.build.id));
  const drawQueue = [...pts].sort((a, b) => (a.build.id === state.scatterHoverId ? 1 : b.build.id === state.scatterHoverId ? -1 : 0));
  for (const p of drawQueue) {
    const dimmed = state.hoverClass && p.build.className !== state.hoverClass;
    const isHov = state.scatterHoverId === p.build.id;
    ctx.save();
    ctx.globalAlpha = dimmed ? 0.18 : 0.9;
    ctx.fillStyle = p.color;
    if (isHov || frontierSet.has(p.build.id)) {
      ctx.shadowColor = p.color;
      ctx.shadowBlur = isHov ? 16 : 8;
    }
    ctx.beginPath();
    ctx.arc(p.x, p.y, isHov ? p.r + 3 : p.r, 0, Math.PI * 2);
    ctx.fill();
    ctx.lineWidth = isHov ? 2.2 : frontierSet.has(p.build.id) ? 1.5 : 1;
    ctx.strokeStyle = isHov ? "#ffffff" : frontierSet.has(p.build.id) ? "#f7da92" : "rgba(7,9,14,0.75)";
    ctx.stroke();
    ctx.restore();
  }

  // Second pass: crisp collision-aware callout labels for Top 3 (or #1 on narrow mobile) & hovered dot
  const placedBoxes = [];
  const maxAutoLabels = w < 520 ? 1 : 3;
  ctx.font = "700 10.5px 'Plus Jakarta Sans', sans-serif";
  ctx.textBaseline = "middle";
  for (const p of drawQueue) {
    const isHov = state.scatterHoverId === p.build.id;
    if (p.build.viewRank > maxAutoLabels && !isHov) continue;
    if (state.hoverClass && p.build.className !== state.hoverClass && !isHov) continue;
    const lbl = `#${p.build.viewRank} ${p.build.mainSkill}`;
    const tw = ctx.measureText(lbl).width + 10;
    const th = 17;
    const candidates = [
      { bx: p.x + p.r + 6, by: p.y - th / 2 },
      { bx: p.x - p.r - 6 - tw, by: p.y - th / 2 },
      { bx: p.x - tw / 2, by: p.y - p.r - th - 5 },
      { bx: p.x - tw / 2, by: p.y + p.r + 5 },
      { bx: p.x + p.r + 5, by: p.y - p.r - th - 2 },
      { bx: p.x - p.r - 5 - tw, by: p.y - p.r - th - 2 },
      { bx: p.x + p.r + 5, by: p.y + p.r + 2 },
      { bx: p.x - p.r - 5 - tw, by: p.y + p.r + 2 },
    ];
    let chosen = null;
    let bestScore = Infinity;
    for (const c of candidates) {
      if (c.bx < pad.l + 2 || c.bx + tw > pad.l + plotW - 2 || c.by < pad.t + 2 || c.by + th > pad.t + plotH - 2) {
        continue;
      }
      let overlap = 0;
      for (const b of placedBoxes) {
        if (c.bx < b.bx + b.tw + 4 && c.bx + tw + 4 > b.bx && c.by < b.by + b.th + 3 && c.by + th + 3 > b.by) {
          overlap += 100;
        }
      }
      for (const other of pts) {
        if (other === p) continue;
        const cx = Math.max(c.bx, Math.min(other.x, c.bx + tw));
        const cy = Math.max(c.by, Math.min(other.y, c.by + th));
        const dist = Math.hypot(other.x - cx, other.y - cy);
        if (dist < other.r + 3) overlap += 18;
      }
      if (overlap < bestScore) {
        bestScore = overlap;
        chosen = c;
      }
    }
    if (!chosen) {
      chosen = {
        bx: Math.max(pad.l + 4, Math.min(pad.l + plotW - tw - 4, p.x - tw / 2)),
        by: Math.max(pad.t + 4, Math.min(pad.t + plotH - th - 4, p.y - p.r - th - 5)),
      };
    }
    placedBoxes.push({ bx: chosen.bx, by: chosen.by, tw, th });
    ctx.save();
    ctx.fillStyle = "rgba(7, 9, 14, 0.86)";
    ctx.strokeStyle = isHov ? "#ffffff" : "rgba(229, 185, 98, 0.48)";
    ctx.lineWidth = 1;
    ctx.beginPath();
    if (ctx.roundRect) ctx.roundRect(chosen.bx, chosen.by, tw, th, 5);
    else ctx.rect(chosen.bx, chosen.by, tw, th);
    ctx.fill();
    ctx.stroke();
    ctx.fillStyle = isHov ? "#ffffff" : "#f7da92";
    ctx.textAlign = "left";
    ctx.fillText(lbl, chosen.bx + 5, chosen.by + th / 2 + 0.5);
    ctx.restore();
  }

  ctx.restore();
  state.scatterPoints = pts;

  // Legend
  const presentClasses = Array.from(new Set(rows.map((r) => r.className))).sort();
  document.getElementById("scatterLegend").innerHTML = presentClasses
    .map(
      (cn) => `<span class="legend-item" data-leg-cls="${esc(cn)}"><i class="class-dot" style="background:${classColor(cn)}"></i>${esc(cn)}</span>`
    )
    .join("") + `<span class="legend-item" style="margin-left:auto;color:var(--gold-bright);">-- Pareto Frontier</span>`;
}

// ---------------------------------------------------------------------------
// Class & Ascendancy Meta Breakdown
// ---------------------------------------------------------------------------

function renderMetaBreakdown(rows) {
  const byCls = new Map();
  const byAsc = new Map();
  for (const r of rows) {
    if (!byCls.has(r.className)) byCls.set(r.className, { count: 0, peakScore: 0, peakDps: 0, mapSum: 0 });
    const c = byCls.get(r.className);
    c.count += 1;
    c.peakScore = Math.max(c.peakScore, r.viewScore);
    c.peakDps = Math.max(c.peakDps, r.dps);
    c.mapSum += r.mapsPerHour;

    if (!byAsc.has(r.ascendancy) || r.viewScore > byAsc.get(r.ascendancy).viewScore) {
      byAsc.set(r.ascendancy, r);
    }
  }

  const clsList = Array.from(byCls.entries()).sort((a, b) => b[1].count - a[1].count || b[1].peakScore - a[1].peakScore);
  const maxCnt = Math.max(1, ...clsList.map((x) => x[1].count));

  document.getElementById("classMetaBars").innerHTML = clsList
    .map(([cname, st]) => {
      const pct = Math.round((st.count / maxCnt) * 100);
      const col = classColor(cname);
      const avgMaps = (st.mapSum / st.count).toFixed(1);
      return `<div class="cls-bar-row ${state.classFilter === cname ? "active" : ""}" data-meta-cls="${esc(cname)}" tabindex="0" role="button" aria-pressed="${state.classFilter === cname}">
        <div class="cls-bar-top">
          <span class="cls-bar-name"><i class="class-dot" style="background:${col}"></i><span>${esc(cname)}</span><span class="cls-bar-cnt">(${st.count})</span></span>
          <span class="cls-bar-stats">Peak ${fmtCompact(st.peakDps)} DPS · ${avgMaps} m/hr · ${st.peakScore.toFixed(1)} pts</span>
        </div>
        <div class="cls-bar-track"><div class="cls-bar-fill" style="width:${pct}%;background:${col};"></div></div>
      </div>`;
    })
    .join("");

  const topAscs = Array.from(byAsc.values())
    .sort((a, b) => b.viewScore - a.viewScore)
    .slice(0, 9);
  document.getElementById("ascMetaChips").innerHTML = topAscs
    .map(
      (b) => `<button type="button" class="asc-chip ${state.ascFilter === b.ascendancy ? "active" : ""}" data-meta-asc="${esc(b.ascendancy)}">
        <span>${esc(b.ascendancy)}</span>
        <span class="mono">${b.viewScore.toFixed(1)}</span>
      </button>`
    )
    .join("");
}

// ---------------------------------------------------------------------------
// Build Cards & Table Rendering
// ---------------------------------------------------------------------------

const _MANDATORY_TWO_BTN_SKILLS = new Set([
  "detonate dead", "lightning warp", "hexblast", "living bomb", "twister",
  "essence drain", "contagion", "dark effigy", "falling thunder", "flicker strike",
  "snap", "cold snap", "lightning conduit", "soulrend", "soul extraction",
]);

function describeBuildPlaystyle(b) {
  const grps = b.skillGroups || [];
  const primarySkill =
    b.isImportedPob && !(state.catalog && state.catalog.gems && state.catalog.gems[b.mainSkill]) && grps[0]?.gems?.[0]?.n
      ? grps[0].gems[0].n
      : b.mainSkill;
  const gMeta = (state.catalog && state.catalog.gems && state.catalog.gems[primarySkill]) || {};
  const tags = new Set((gMeta.tags || []).map((t) => String(t).toLowerCase()));
  const desc = String(gMeta.desc || "").toLowerCase();
  const mlow = String(primarySkill || "").toLowerCase();
  const cp = String(b.comboPartner || "").trim();

  const spiritNames = [];
  const debuffNames = [];
  const empowerNames = [];
  let comboGrp = null;
  let triggerGrp = null;

  for (const grp of grps) {
    const g0 = grp.gems && grp.gems[0] ? grp.gems[0].n : "";
    if (!g0) continue;
    const lblLow = String(grp.label || "").toLowerCase();
    if (grp.role === "main" || grp.role === "clear" || grp.bossSetup === false) continue;
    if (grp.role === "spirit" || lblLow.includes("blasphemy")) {
      spiritNames.push(lblLow.includes("blasphemy") && grp.gems[1] ? `Blasphemy (${grp.gems[1].n})` : g0);
    } else if (grp.role === "trigger") {
      triggerGrp = grp;
    } else if (grp.role === "combo" || grp.role === "co_dps") {
      if (!comboGrp) comboGrp = grp;
    } else if (grp.role === "curse" || grp.role === "mark") {
      debuffNames.push(g0);
    } else {
      empowerNames.push(g0);
    }
  }

  const isChargeRelease =
    mlow === "flameblast" || mlow === "plasma blast" || mlow === "snipe" || mlow === "worldcutter" ||
    desc.includes("lengthy charging") || (tags.has("channelling") && tags.has("stages") && !tags.has("sustained"));
  const isMetaTrig = tags.has("meta") && tags.has("trigger");
  const isMandatory2Btn =
    !b.oneButton &&
    (_MANDATORY_TWO_BTN_SKILLS.has(mlow) || ((tags.has("payoff") || tags.has("conditional")) && !tags.has("totem") && !tags.has("minion") && Boolean(cp)));

  let feelLabel = "Smooth 1-Btn Clear";
  let feelClass = "feel-smooth";
  let feelTip = "Clears map packs with 1 button; extra skills are only for bosses & tanky rares.";

  if (b.oneButton || state.oneButton) {
    feelLabel = "Pure 1-Button";
    feelClass = "feel-smooth";
    feelTip = "Zero manual debuffs or combo buttons — 1 active skill for both mapping and bossing.";
  } else if (tags.has("minion")) {
    feelLabel = "Auto-Minion";
    feelClass = "feel-auto";
    feelTip = "Persistent minions fight automatically while you move; cast buffs/curses on rares & bosses.";
  } else if (tags.has("totem")) {
    feelLabel = "Totem Turret";
    feelClass = "feel-auto";
    feelTip = "Drop totems and focus on positioning while totems attack/cast continuously.";
  } else if (isMetaTrig) {
    feelLabel = "Auto-Trigger";
    feelClass = "feel-auto";
    feelTip = "Use your activator skill to build energy and auto-cast socketed spells.";
  } else if (isChargeRelease) {
    feelLabel = "Charge & Release";
    feelClass = "feel-charge";
    feelTip = "Hold to build stages/charge, then release for a heavy burst.";
  } else if (isMandatory2Btn) {
    feelLabel = "2-Button Combo";
    feelClass = "feel-combo";
    feelTip = "Regular setup → payoff skill interaction during combat.";
  } else if (comboGrp || debuffNames.length || empowerNames.length) {
    feelLabel = "1-Btn Clear + Boss Burst";
    feelClass = "feel-smooth";
    feelTip = "Smooth 1-button pack clearing; extra utility/combo buttons are only pressed on bosses & tanky rares.";
  }

  const bTag = (s) => `<b>${esc(s)}</b>`;
  const mainDisplay = b.skillMinionName ? `${primarySkill} (${b.skillMinionName})` : primarySkill;
  const payloadGem = (grps[0] && grps[0].gems ? grps[0].gems.slice(1) : []).find(
    (gm) => state.catalog && state.catalog.gems && state.catalog.gems[gm.n] && !state.catalog.gems[gm.n].isSup
  );
  let clearLine = "";
  if (b.clearSkill && !b.oneButton) {
    clearLine = `Use ${bTag(b.clearSkill)} (auto-swaps to Weapon Set 2) for pack clearing; ${bTag(mainDisplay)} on tanky rares.`;
  } else if (tags.has("minion")) {
    const spUnitNote = b.skillMinionName && b.skillMinionSpirit
      ? (b.skillMinionKind === "beast" ? ` (${b.skillMinionSpirit}% Max Spirit)` : ` (${b.skillMinionSpirit} Spirit each)`)
      : "";
    clearLine = `Your ${bTag(mainDisplay)}${esc(spUnitNote)} army clears packs automatically while you walk and loot.`;
  } else if (tags.has("totem")) {
    if (payloadGem && desc.includes("endurance charge") && desc.includes("consume")) {
      const chargeSrc = comboGrp && comboGrp.gems && comboGrp.gems[0] ? bTag(comboGrp.gems[0].n) : "Heavy Stun / Magma Barrier";
      clearLine = `Socket ${bTag(payloadGem.n)} inside ${bTag(primarySkill)}; build 3 Endurance Charges (${chargeSrc}) to raise totems whose spirit warriors slam packs with ${bTag(payloadGem.n)}.`;
    } else if (payloadGem) {
      clearLine = `Socket ${bTag(payloadGem.n)} inside ${bTag(primarySkill)} and place totems ahead of packs — totems automatically fire ${bTag(payloadGem.n)}.`;
    } else if (desc.includes("jagged ground") && desc.includes("cannot create jagged ground")) {
      clearLine = `Drop ${bTag(primarySkill)} onto Jagged Ground (created by ${comboGrp && comboGrp.gems && comboGrp.gems[0] ? bTag(comboGrp.gems[0].n) : bTag("Earthquake")}) so every totem slam triggers Jagged Ground eruptions.`;
    } else {
      clearLine = `Place ${bTag(primarySkill)} ahead of packs — totems clear while you keep moving.`;
    }
  } else if (isMetaTrig && triggerGrp && triggerGrp.gems[0]) {
    clearLine = `Spam ${bTag(triggerGrp.gems[0].n)} to build energy and auto-trigger ${bTag(primarySkill)}.`;
  } else if (mlow === "twister" && cp && !b.oneButton) {
    clearLine = `2-step loop: drop ${bTag(cp)} to spawn a whirlwind, then fire ${bTag(primarySkill)} through it.`;
  } else if ((mlow === "detonate dead" || mlow === "lightning warp" || mlow === "hexblast" || mlow === "living bomb") && cp && !b.oneButton) {
    clearLine = `2-step loop: cast ${bTag(cp)} first to prime targets/corpses, then detonate with ${bTag(primarySkill)}.`;
  } else if ((mlow === "essence drain" || mlow === "contagion" || mlow === "dark effigy") && cp && !b.oneButton) {
    clearLine = `Pair ${bTag(cp)} + ${bTag(primarySkill)} so Chaos DoTs spread/amplify across packs.`;
  } else if (tags.has("trap")) {
    clearLine = `1-button clear — throw ${bTag(primarySkill)} into packs; traps trigger automatically when enemies step near${mlow === "poison trap" ? " and coat the area in Poison Gas" : ""}.`;
  } else if (isChargeRelease) {
    clearLine = `Channel/charge ${bTag(primarySkill)} to max stages, then release to wipe packs.`;
  } else if (isMandatory2Btn && cp) {
    clearLine = `Weave ${bTag(cp)} (setup/charges) → ${bTag(primarySkill)} (payoff).`;
  } else {
    clearLine = `1-button clear — just use ${bTag(primarySkill)} pack-to-pack (no setup buttons needed on normal mobs).`;
  }

  let bossLine = "";
  if (b.oneButton || (!comboGrp && !debuffNames.length && !empowerNames.length)) {
    bossLine = `Same 1 button — keep ${bTag(primarySkill)} on the boss while focusing on dodging slams.`;
  } else {
    const steps = [];
    if (debuffNames.length) steps.push(`apply ${debuffNames.map(bTag).join(" + ")}`);
    if (empowerNames.length) steps.push(`pop ${empowerNames.slice(0, 2).map(bTag).join(" + ")}`);
    if (comboGrp && comboGrp.gems && comboGrp.gems[0]) {
      const cg0 = comboGrp.gems[0].n;
      if (cg0 === "Weaver's Trap") {
        const subTraps = comboGrp.gems
          .slice(1)
          .filter((gm) => state.catalog.gems[gm.n] && !state.catalog.gems[gm.n].isSup)
          .map((gm) => gm.n);
        steps.push(
          `throw ${bTag("Weaver's Trap")} (1 button triggers ${subTraps.map(bTag).join(" → ")} in order${mlow === "poison trap" ? " to expand & detonate gas clouds" : ""})`
        );
      } else if (cg0 === "Tempest Bell") {
        steps.push(`drop ${bTag("Tempest Bell")} and strike it`);
      } else if (cg0 === "Lightning Rod") {
        steps.push(`drop ${bTag("Lightning Rod")}s to chain bursts`);
      } else if (mlow === "poison trap" && cg0 === "Fire Trap") {
        steps.push(`throw ${bTag("Fire Trap")} to ignite & detonate gas clouds`);
      } else {
        steps.push(`weave ${bTag(cg0)}`);
      }
    }
    const mainVerb = tags.has("minion")
      ? `while ${bTag(primarySkill)} attacks`
      : tags.has("totem")
        ? `while keeping ${bTag(primarySkill)} totems active`
        : `then sustain ${bTag(primarySkill)}`;
    const joined = steps.join(" → ");
    bossLine = joined ? `${joined.charAt(0).toUpperCase() + joined.slice(1)} → ${mainVerb}.` : `Sustain ${bTag(primarySkill)} between boss mechanics.`;
  }

  const passiveLine = spiritNames.length
    ? `Toggle ON once (reserves Spirit, 0 buttons): ${spiritNames.map(bTag).join(", ")}.`
    : "";

  return { feelLabel, feelClass, feelTip, clearLine, bossLine, passiveLine };
}

function formatBoundMinionSuffix(b, includeCost = true) {
  if (!b || !b.skillMinionName) return "";
  if (!includeCost || !b.skillMinionSpirit) return `: ${b.skillMinionName}`;
  const costTxt = b.skillMinionKind === "beast" ? `${b.skillMinionSpirit}% Spirit` : `${b.skillMinionSpirit} Spirit ea`;
  return `: ${b.skillMinionName} (${costTxt})`;
}

function gemChipHtml(g, isMain = false, buildCtx = null, showCount = true) {
  const gm = state.catalog.gems[g.n] || {};
  const col = gm.color || "white";
  let countTag = "";
  if (showCount && g.c && g.c > 1) {
    const gTags = Array.isArray(gm.tags) ? gm.tags : [];
    const isTotem = gm.type === "Totem" || gTags.includes("totem");
    const isMinion = gm.type === "Minion" || gTags.includes("minion");
    const unitLbl = isTotem ? `${g.c} Totems` : isMinion ? `${g.c} Minions` : `${g.c}× Active`;
    const unitTip = isTotem
      ? `Summons up to ${g.c} active totems simultaneously (socket 1 gem)`
      : isMinion
      ? `Summons ${g.c} active minions simultaneously (socket 1 gem)`
      : `${g.c} active instances simultaneously (socket 1 gem)`;
    countTag = `<em class="gem-count-tag" title="${esc(unitTip)}">${esc(unitLbl)}</em>`;
  }
  const isBoundGem = isMain && buildCtx && buildCtx.skillMinionName && (g.n === "Summon Spectre" || g.n === "Tamed Companion");
  const minionSuffix = isBoundGem ? formatBoundMinionSuffix(buildCtx, true) : "";
  const n10Tag = isNew10Gem(g.n) ? `<em class="gem-10-tag" title="New Gem in PoE2 1.0.0">1.0</em>` : "";
  return `<span class="gem-chip g-${col} ${isMain ? "main-gem" : ""}" data-gem-tip="${esc(g.n)}">${esc(g.n + minionSuffix)}${countTag}${n10Tag}</span>`;
}

function icon(name) {
  return `<svg class="icon" aria-hidden="true"><use href="#i-${name}"/></svg>`;
}

function uniqueItemSummary(build) {
  if (build && build.unified && (state.tier === "league_start" || state.tier === "ssf")) {
    return "0 uniques";
  }
  const count = Number.isFinite(build?.activeUniquesCount) ? build.activeUniquesCount : (build.uniques?.length || 0);
  return count === 0 ? "No uniques" : `${count} unique${count === 1 ? "" : "s"}`;
}

function curveTagMeta(pc) {
  if (!pc || !pc.tag) return null;
  const t = String(pc.tag);
  if (t.includes("Smooth")) return { cls: "smooth", short: "Smooth 1→95" };
  if (t.includes("Early Cruiser")) return { cls: "early", short: "Early Cruiser" };
  if (t.includes("Early")) return { cls: "early", short: "Fast Starter" };
  if (t.includes("Late Bloomer")) return { cls: "spike", short: "Late Bloomer" };
  if (t.includes("Spike") || t.includes("Scaler")) return { cls: "spike", short: "Gear Scaler" };
  return { cls: "steady", short: "Steady Curve" };
}

function renderBuildsList(rows) {
  const cards = state.viewMode === "cards";
  const resultCount = document.getElementById("buildsCountPill");
  const totalMatches = state.lastPreDedupeCount ?? rows.length;
  if (state.dedupe === "unique" && totalMatches > rows.length) {
    resultCount.textContent = `${fmtInt(rows.length)} ${rows.length === 1 ? "skill" : "skills"} (of ${fmtInt(totalMatches)} builds)`;
  } else {
    resultCount.textContent = `${fmtInt(rows.length)} ${rows.length === 1 ? "build" : "builds"}`;
  }
  resultCount.title = state.dedupe === "unique" ? "Showing best build per main skill. Open More Filters → All builds to see every variant." : "All matching builds";
  document.getElementById("btnViewCards").setAttribute("aria-pressed", String(cards));
  document.getElementById("btnViewTable").setAttribute("aria-pressed", String(!cards));
  document.getElementById("btnMoreBuilds").hidden = !cards || rows.length <= state.visibleBuilds;
  const grid = document.getElementById("buildsGrid");
  const tblWrap = document.getElementById("buildsTableWrap");
  if (cardTiltCtrl) cardTiltCtrl.resetAll();

  if (!rows.length) {
    grid.hidden = false;
    tblWrap.hidden = true;
    grid.innerHTML = `<div class="empty-builds-state">
      <strong>No builds match your current filters.</strong>
      <p>Try another build mode or clear a class, ascendancy, or search filter.</p>
      <button type="button" class="btn btn-sm btn-gold" data-clear-filter="all">Reset Filters</button>
    </div>`;
    return;
  }

  if (cards) {
    grid.hidden = false;
    tblWrap.hidden = true;
    document.getElementById("buildsTableBody").innerHTML = "";
    grid.innerHTML = rows.slice(0, state.visibleBuilds)
      .map((b) => {
        const col = classColor(b.className);
        const elem = getBuildElementMeta(b);
        const shimmerCol = getCardShimmerColor(elem, b);
        const tierSpec = getCardTierSpec(b);
        const pbrSlug = slugifyAsset(b.ascendancy || b.className || "ranger");
        const bannerSrc = ascendancyBannerUrl(b.ascendancy, b.className);
        const framing = ascendancyBannerFocus(b.ascendancy);
        const pinned = state.pinnedIds.includes(b.id);
        const saved = state.savedMap.has(b.id);
        const id = esc(b.id);
        const uniqueNames = (b.uniques || []).map((item) => item.name).join(", ");
        return `<div class="build-card-slot"><article class="build-card" style="--cls-color:${col};--el-color:${elem.color};--shimmer-color:${shimmerCol}" data-open-build="${esc(b.id)}" data-pbr-slug="${esc(pbrSlug)}" data-shimmer-color="${shimmerCol}" data-tier-boost="${tierSpec.boost}" data-card-tier="${tierSpec.tier}" tabindex="0">
          <div class="bc-banner" style="--art-height:${framing.height}%;--art-top:${framing.top}%">
            <img class="bc-banner-img" src="${esc(bannerSrc)}" alt="${esc(b.ascendancy)} artwork" width="560" height="380" style="object-position:${framing.position}" loading="lazy" />
            <div class="bc-banner-css-sheen" aria-hidden="true"></div>
            <div class="bc-banner-scrim" aria-hidden="true"></div>

            <div class="bc-banner-top">
              ${b.unqualified ? '<span class="bc-score hc-warning">Unqualified · see checks</span>' : `<span class="bc-score" title="Engine Score · Rank #${b.viewRank}" aria-label="Engine Score ${b.viewScore.toFixed(1)}">${icon("score")}${b.viewScore.toFixed(1)}</span>`}
              ${b.unqualified ? "" : engineComboBadgeHtml(engineCombos(b)[0], true)}
              <button type="button" class="bc-save" data-save-build="${id}" aria-pressed="${saved}" aria-label="${saved ? "Remove saved build" : "Save build"}" title="${saved ? "Remove saved build" : "Save build"}">${icon("save")}</button>
            </div>
            <div class="bc-banner-title">
              <h3 class="bc-skill"><a href="?build=${encodeURIComponent(b.id)}${state.playstyle === "hardcore" ? "&amp;variant=hardcore" : ""}" aria-label="${esc(b.mainSkill)} ${esc(b.ascendancy)} build">${esc(b.skillMinionName ? `${b.mainSkill}: ${b.skillMinionName}` : b.mainSkill)}</a></h3>
              <div class="bc-asc"><span>${esc(b.ascendancy)}</span> <span class="bc-asc-sep">·</span> ${esc(b.className)}${b.sameSkillStartToEnd ? ` <span class="bc-same-skill" title="${(b.unlockLevel || 1) <= 1 ? `Zero skill transitions — play ${esc(b.mainSkill)} from Level 1 straight through Endgame` : `Zero stage transitions — unlocks at Lv ${b.unlockLevel} in Act 1 and plays straight through Endgame`}${b.budgetTier !== "endgame" && b.endgameDps ? ` · Scales to ${fmtCompact(b.endgameDps)} DPS in Endgame` : ""}">${(b.unlockLevel || 1) <= 1 ? "Lv 1→End" : "Act 1→End"}</span>` : ""}${(() => { const cm = curveTagMeta(b.powerCurve); return cm && (cm.cls === "smooth" || cm.cls === "spike") ? ` <span class="bc-curve-tag ${cm.cls}" title="${esc(b.powerCurve.summary || b.powerCurve.tag)}">${esc(cm.short)}</span>` : ""; })()}</div>
            </div>
          </div>
          <div class="bc-body">
            <div class="bc-metrics">
              <div title="Effective damage per second"><span>${icon("swords")}DPS</span><strong>${fmtCompact(b.dps)}</strong></div>
              <div title="Effective hit pool"><span>${icon("shield")}EHP</span><strong>${fmtCompact(b.ehp)}</strong></div>
              <div title="${esc(uniqueNames || "No unique items equipped")}"><span>${icon("gem")}Gear</span><strong>${uniqueItemSummary(b)}</strong></div>
            </div>
            <div class="bc-footer">
              <button type="button" data-pin-build="${id}" aria-pressed="${pinned}" title="${pinned ? "Unpin build" : "Pin to compare"}">${icon("compare")}${pinned ? "Pinned" : "Compare"}</button>
              <button type="button" data-copy-pob="${id}" title="Copy Path of Building 2 code">${icon("copy")}Copy PoB</button>
              <span class="bc-inspect-cue" aria-hidden="true">${icon("arrow")}</span>
            </div>
          </div>
          <div class="bc-rim-glint" aria-hidden="true"></div>
        </article></div>`;
      })
      .join("");
  } else {
    grid.hidden = true;
    grid.innerHTML = "";
    tblWrap.hidden = false;
    document.getElementById("buildsTableBody").innerHTML = rows
      .map((b) => {
        const col = classColor(b.className);
        const elem = getBuildElementMeta(b);
        const portraitSrc = ascendancyPortraitUrl(b.ascendancy, b.className);
        const pinned = state.pinnedIds.includes(b.id);
        return `<tr data-open-build="${esc(b.id)}" tabindex="0">
          <td class="num"><strong>${b.unqualified ? "—" : `#${b.viewRank}`}</strong></td>
          <td>
            <div class="tbl-asc-cell">
              <img class="tbl-portrait" src="${esc(portraitSrc)}" alt="${esc(b.ascendancy)}" width="30" height="30" loading="lazy" style="border-color:${col}" />
              <div>
                <span style="color:${col};font-weight:700">${esc(b.ascendancy)}</span> ${(b.isNew10Class || isNew10Class(b.className) || isNew10Asc(b.ascendancy)) ? `<span class="badge-new10 badge-new10-cls">1.0</span>` : ""}<br>
                <small style="color:var(--muted)">${esc(b.className)} · Lv ${b.charLevel}</small>
              </div>
            </div>
          </td>
          <td>
            <div class="tbl-skill-cell">
              <span class="tbl-el-dot" style="color:${elem.color}" title="${esc(elem.label)}">${elem.svg}</span>
              <strong>${esc(b.skillMinionName ? `${b.mainSkill}: ${b.skillMinionName}` : b.mainSkill)}</strong>
              ${(b.isNew10Skill || isNew10Gem(b.mainSkill)) ? `<span class="badge-new10">1.0 SKILL</span>` : ""}
              ${b.sameSkillStartToEnd ? `<span class="micro-tag same-skill" title="${(b.unlockLevel || 1) <= 1 ? `Zero skill transitions — play ${esc(b.mainSkill)} from Level 1 straight through Endgame` : `Zero stage transitions — unlocks at Lv ${b.unlockLevel} in Act 1 and plays straight through Endgame`}">${(b.unlockLevel || 1) <= 1 ? "Lv 1→End" : "Act 1→End"}</span>` : ""}
              ${b.budgetTier !== "endgame" && b.endgameDps ? `<span class="micro-tag" style="color:var(--gold-bright)" title="Verified Endgame version reaches ${fmtCompact(b.endgameDps)} DPS">→ ${fmtCompact(b.endgameDps)} EG</span>` : ""}
              ${engineComboBadgeHtml(engineCombos(b)[0], true)}
              ${b.comboPartner && !state.oneButton ? `<span class="micro-tag combo">+${esc(b.comboPartner)}</span>` : ""}
            </div>
          </td>
          <td class="num text-green"><strong>${fmtCompact(b.dps)}</strong></td>
          <td class="num text-cyan">${fmtCompact(b.ehp)}</td>
          <td class="num">${b.bossKillPct.toFixed(0)}% / ${b.bossTtk.toFixed(1)}s</td>
          <td class="num">${b.mapsPerHour.toFixed(1)}</td>
          <td class="num">${b.uniques?.length || 0}</td>
          <td class="num text-gold"><strong>${b.unqualified ? "Unqualified" : b.viewScore.toFixed(1)}</strong></td>
          <td>
            <div style="display:flex;gap:5px">
              <button type="button" class="btn btn-sm btn-ghost-quiet btn-star ${state.savedMap.has(b.id) ? "saved" : ""}" data-save-build="${esc(b.id)}" title="Save snapshot">${state.savedMap.has(b.id) ? "★" : "☆"}</button>
              <button type="button" class="btn btn-sm btn-ghost-quiet ${pinned ? "is-pinned" : ""}" data-pin-build="${esc(b.id)}">${pinned ? "✓" : "Pin"}</button>
              <button type="button" class="btn btn-sm btn-ghost-quiet" data-copy-pob="${esc(b.id)}">PoB2</button>
            </div>
          </td>
        </tr>`;
      })
      .join("");
  }
}

function updatePinnedUi() {
  const badge = document.getElementById("compareCountBadge");
  badge.hidden = state.pinnedIds.length === 0;
  badge.textContent = `${state.pinnedIds.length}/2`;
  const bar = document.getElementById("pinnedBar");
  bar.hidden = state.pinnedIds.length === 0;
  document.getElementById("btnLaunchCompare").disabled = state.pinnedIds.length < 2;
  document.getElementById("pinnedChips").innerHTML = state.pinnedIds
    .map((id) => {
      const b = resolveBuild(id);
      if (!b) return "";
      return `<span class="pin-chip">
        <span>${esc(b.ascendancy)} · ${esc(b.mainSkill)}</span>
        <button type="button" data-unpin="${esc(id)}" aria-label="Remove pin">✕</button>
      </span>`;
    })
    .join("");
}

function renderAll() {
  state.visibleBuilds = PAGE_SIZE;
  renderTopBarAndControls();
  const rows = getViewRows();
  renderFiltersAndProvenance();
  if (state.workspaceTab === "analytics") {
    renderHeroKpis(rows);
    renderMetaBreakdown(getViewRows(true));
    requestAnimationFrame(() => renderScatterChart(rows));
  }
  renderBuildsList(rows);
  updatePinnedUi();
}

// ---------------------------------------------------------------------------
// 5-Axis Performance Radar SVG
// ---------------------------------------------------------------------------

function buildRadarSvg(radarA, radarB = null, labelA = "", labelB = "") {
  const axes = [
    { key: "bossing", label: "Bossing" },
    { key: "clear", label: "Map Clear" },
    { key: "tank", label: "Tankiness" },
    { key: "sustain", label: "Sustain" },
    { key: "value", label: "Budget Value" },
  ];
  const width = 330;
  const height = 240;
  const cx = width / 2;
  const cy = height / 2 + 8;
  const rMax = 74;

  const ptAt = (idx, pct) => {
    const a = -Math.PI / 2 + (idx * Math.PI * 2) / axes.length;
    const r = (Math.max(4, pct) / 100) * rMax;
    return [cx + Math.cos(a) * r, cy + Math.sin(a) * r];
  };

  const rings = [25, 50, 75, 100]
    .map((lvl) => {
      const pts = axes.map((_, i) => ptAt(i, lvl).join(",")).join(" ");
      return `<polygon points="${pts}" fill="none" stroke="rgba(148,163,184,0.16)" stroke-width="1" />`;
    })
    .join("");

  const spokes = axes
    .map((ax, i) => {
      const [x, y] = ptAt(i, 100);
      const [lx, ly] = ptAt(i, 120);
      const anchor = Math.abs(lx - cx) < 10 ? "middle" : lx > cx ? "start" : "end";
      return `
        <line x1="${cx}" y1="${cy}" x2="${x}" y2="${y}" stroke="rgba(148,163,184,0.16)" stroke-width="1" />
        <text x="${lx}" y="${ly}" fill="#b6c2d6" font-size="11" font-weight="700" text-anchor="${anchor}" dominant-baseline="middle">${ax.label}</text>
      `;
    })
    .join("");

  const polyFor = (rad, stroke, fill, strokeWidth = 2, dash = "") => {
    const pts = axes.map((ax, i) => ptAt(i, rad[ax.key] || 0).join(",")).join(" ");
    const dots = axes
      .map((ax, i) => {
        const [x, y] = ptAt(i, rad[ax.key] || 0);
        return `<circle cx="${x}" cy="${y}" r="3.5" fill="${stroke}" />`;
      })
      .join("");
    const dashAttr = dash ? ` stroke-dasharray="${dash}"` : "";
    return `<polygon points="${pts}" fill="${fill}" stroke="${stroke}" stroke-width="${strokeWidth}"${dashAttr} />${dots}`;
  };

  const polyA = polyFor(radarA, radarB ? "#f97316" : "#e5b962", radarB ? "rgba(249,115,22,0.18)" : "rgba(229,185,98,0.22)", radarB ? 2.6 : 2);
  const polyB = radarB ? polyFor(radarB, "#38bdf8", "rgba(56,189,248,0.18)", 2, "5 3") : "";

  const legend = radarB
    ? `<div style="display:flex;justify-content:center;gap:14px;font-size:11.5px;margin-top:4px;">
        <span style="color:#fb923c">● ${esc(labelA)}</span>
        <span style="color:#38bdf8">● ${esc(labelB)}</span>
      </div>`
    : `<div style="display:flex;justify-content:center;gap:10px;flex-wrap:wrap;font-size:11px;color:var(--muted);margin-top:2px;">
        ${axes.map((ax) => `<span>${ax.label}: <strong class="mono text-gold">${Math.round(radarA[ax.key] || 0)}</strong></span>`).join("")}
      </div>`;

  const inset = radarB ? 0 : 20;
  return `<svg viewBox="0 ${inset} ${width} ${height - 2 * inset}" width="320" height="230" style="max-width:100%;height:auto;" role="img" aria-label="Performance radar chart">
    ${rings}${spokes}${polyA}${polyB}
  </svg>${legend}`;
}

// ---------------------------------------------------------------------------
// Deep Build Inspector
// ---------------------------------------------------------------------------

let dialogOpener = null;

function openModal(id) {
  const el = document.getElementById(id);
  if (el.classList.contains("open")) return;
  dialogOpener = document.activeElement;
  el.classList.add("open");
  el.setAttribute("aria-hidden", "false");
  document.body.classList.add("modal-open");
  document.querySelectorAll("header, main, footer").forEach((section) => section.inert = true);
  el.querySelector(".modal-dialog").scrollTop = 0;
  el.querySelector(".insp-body").scrollTop = 0;
  el.querySelector(".modal-close").focus({ preventScroll: true });
}

function closeModal(id) {
  const el = document.getElementById(id);
  if (!el.classList.contains("open")) return;
  el.classList.remove("open");
  document.body.classList.remove("modal-open");
  document.querySelectorAll("header, main, footer").forEach((section) => section.inert = false);
  dialogOpener?.focus({ preventScroll: true });
  el.setAttribute("aria-hidden", "true");
}

function showInspectorTab(tab) {
  const normTab = tab === "gear" ? "leveling" : tab;
  state.inspectorTab = normTab;
  document.querySelectorAll("#inspectorNav button").forEach((btn) => {
    btn.setAttribute("aria-pressed", String(btn.dataset.btab === normTab));
  });
  document.getElementById("inspOverview").hidden = normTab !== "overview";
  document.getElementById("inspSkills").hidden = normTab !== "skills";
  document.getElementById("inspDetailsPane").hidden = normTab === "overview" || normTab === "skills";
  document.getElementById("exportActions").hidden = normTab !== "pobcode";
  document.getElementById("tradeActions").hidden = normTab === "pobcode";
  document.getElementById("btnDownloadAllStagesZip").hidden = normTab !== "leveling";
  document.querySelector("#inspectorModal .insp-body").scrollTop = 0;
}

function formatNodeImpactPillsHtml(imp, compact = false) {
  if (!Array.isArray(imp) || imp.length < 2) return "";
  const dpsPct = Number(imp[0] || 0);
  const ehpPct = Number(imp[1] || 0);
  const dSp = Number(imp[2] || 0);
  const dMr = Number(imp[3] || 0);
  const pills = [];
  if (dpsPct >= 999) {
    pills.push(`<span class="node-imp-pill dps">Enables Main DPS</span>`);
  } else if (Math.abs(dpsPct) >= 0.1) {
    const cls = dpsPct > 0 ? "dps" : "loss";
    const sign = dpsPct > 0 ? "+" : "";
    pills.push(`<span class="node-imp-pill ${cls}">${sign}${dpsPct.toFixed(1)}% DPS</span>`);
  }
  if (ehpPct >= 999) {
    pills.push(`<span class="node-imp-pill ehp">Core EHP Keystone</span>`);
  } else if (Math.abs(ehpPct) >= 0.1) {
    const cls = ehpPct > 0 ? "ehp" : "loss";
    const sign = ehpPct > 0 ? "+" : "";
    pills.push(`<span class="node-imp-pill ${cls}">${sign}${ehpPct.toFixed(1)}% EHP</span>`);
  }
  if (dSp !== 0) {
    const cls = dSp > 0 ? "sp" : "loss";
    const sign = dSp > 0 ? "+" : "";
    pills.push(`<span class="node-imp-pill ${cls}">${sign}${dSp} Spirit</span>`);
  }
  if (!compact && Math.abs(dMr) >= 1.5) {
    const cls = dMr > 0 ? "mana" : "loss";
    const sign = dMr > 0 ? "+" : "";
    pills.push(`<span class="node-imp-pill ${cls}">${sign}${dMr.toFixed(1)} Mana/s</span>`);
  }
  if (!pills.length) return "";
  return `<div class="node-imp-row${compact ? " compact" : ""}" title="Headless PoB2 marginal contribution on this build">${pills.join("")}</div>`;
}

function renderInspectorHighlights(b, exp = null) {
  const impacts = (exp && exp.nodeImpacts) || null;
  const hlCards = [];
  for (const nid of b.keystoneNodes || []) {
    const nd = state.topo.nodes[String(nid)];
    const res = resolveNodeForBuild(nd, b, nid);
    if (res) {
      const impHtml = impacts ? formatNodeImpactPillsHtml(impacts[String(nid)], true) : "";
      hlCards.push(`<div class="hl-card clickable" data-focus-node="${nid}">
        <div class="hl-head"><span class="hl-name">${esc(res.name)}</span><span class="hl-type">Keystone</span></div>
        ${impHtml}
        <ul class="hl-lines">${(res.stats || []).map((s) => `<li>${esc(s)}</li>`).join("")}</ul>
      </div>`);
    }
  }
  for (const nid of b.ascNotableNodes || []) {
    const nd = state.topo.nodes[String(nid)];
    const res = resolveNodeForBuild(nd, b, nid);
    if (res) {
      const impHtml = impacts ? formatNodeImpactPillsHtml(impacts[String(nid)], true) : "";
      hlCards.push(`<div class="hl-card clickable" data-focus-node="${nid}">
        <div class="hl-head"><span class="hl-name">${esc(res.name)}</span><span class="hl-type">Ascendancy Notable</span></div>
        ${impHtml}
        <ul class="hl-lines">${(res.stats || []).map((s) => `<li>${esc(s)}</li>`).join("")}</ul>
      </div>`);
    }
  }
  if (b.anoint) {
    const and = b.anointNodeId ? state.topo.nodes[String(b.anointNodeId)] : null;
    const res = and ? resolveNodeForBuild(and, b, b.anointNodeId) : null;
    const impHtml = impacts && b.anointNodeId ? formatNodeImpactPillsHtml(impacts[String(b.anointNodeId)], true) : "";
    hlCards.push(`<div class="hl-card ${b.anointNodeId ? "clickable" : ""}" ${b.anointNodeId ? `data-focus-node="${b.anointNodeId}"` : ""}>
      <div class="hl-head"><span class="hl-name" style="color:var(--violet)">${esc(b.anoint)}</span><span class="hl-type">Amulet Anoint</span></div>
      ${impHtml}
      ${res ? `<ul class="hl-lines">${(res.stats || []).map((s) => `<li>${esc(s)}</li>`).join("")}</ul>` : ""}
    </div>`);
  }
  for (const ag of b.ascGrantedSkills || []) {
    const gm = state.catalog.gems[ag.skill] || {};
    const impHtml = impacts && ag.nodeId ? formatNodeImpactPillsHtml(impacts[String(ag.nodeId)], true) : "";
    hlCards.push(`<div class="hl-card clickable" data-focus-node="${ag.nodeId}" style="border-color:rgba(56,189,248,0.45)">
      <div class="hl-head"><span class="hl-name" style="color:var(--cyan)">${esc(ag.skill)}</span><span class="hl-type">Ascendancy-Granted Skill</span></div>
      ${impHtml}
      ${gm.desc ? `<div style="font-size:11.5px;color:var(--text-soft)">${esc(gm.desc)}</div>` : ""}
    </div>`);
  }
  for (const u of b.uniques || []) {
    const um = state.catalog.uniques[u.name] || {};
    const lines = [...(um.implicits || []), ...(um.explicits || [])];
    const uSlug = u.tradeSlug || um.tradeSlug || "";
    const uTradeBtn = uSlug
      ? `<a class="trade-btn unique-trade" href="${esc(buildTradeUrl(uSlug))}" data-trade-slug="${esc(uSlug)}" target="_blank" rel="noopener" title="Search ${esc(u.name)} on PoE2 Trade">Trade ↗</a>`
      : "";
    hlCards.push(`<div class="hl-card" style="border-color:rgba(249,115,22,0.42)">
      <div class="hl-head">
        <span class="hl-name" style="color:#fb923c">${esc(u.name)}</span>
        <div style="display:flex;align-items:center;gap:6px">
          <span class="hl-type">${esc(u.slot)}</span>
          ${uTradeBtn}
        </div>
      </div>
      ${um.base ? `<div style="font-size:11px;color:var(--muted);margin-bottom:4px">${esc(um.base)}</div>` : ""}
      ${lines.length ? `<ul class="hl-lines">${lines.slice(0, 6).map((s) => `<li>${esc(s)}</li>`).join("")}</ul>` : ""}
    </div>`);
  }
  const el = document.getElementById("inspHighlights");
  if (el) {
    el.innerHTML = hlCards.length ? hlCards.join("") : `<div class="hint-muted">Pure rare gear + core notables.</div>`;
  }
}

function renderPowerCurveHtml(b, exp, activeStageIdx = -1, inLevelingTab = false) {
  const pc = (exp && exp.powerCurve) || (b && b.powerCurve) || null;
  const pts = (pc && Array.isArray(pc.points)) ? pc.points : [];
  if (pts.length < 3) return "";

  const cm = curveTagMeta(pc) || { cls: "steady", short: "Progression" };
  const w = pts.length >= 9 ? 396 : 360;
  const h = 154;
  const pad = { l: 34, r: 16, t: 18, b: 28 };
  const pw = w - pad.l - pad.r;
  const ph = h - pad.t - pad.b;
  const yMin = 0.25;
  const yMax = 2.45;
  const xAt = (i) => pad.l + (i / Math.max(1, pts.length - 1)) * pw;
  const yAt = (v) => pad.t + ph - ((Math.max(yMin, Math.min(yMax, Number(v || 1))) - yMin) / (yMax - yMin)) * ph;
  const yPar1 = yAt(1.0);

  // Survivability polyline (cyan)
  const defPtsStr = pts.map((p, i) => `${xAt(i).toFixed(1)},${yAt(p.def).toFixed(1)}`).join(" ");

  // Offense segments (gold; dashed when carrying with an early skill before pivot!)
  const offSegs = [];
  for (let i = 0; i < pts.length - 1; i++) {
    const p0 = pts[i];
    const p1 = pts[i + 1];
    const isCarrySeg = Boolean(p0.isCarry);
    offSegs.push(
      `<line x1="${xAt(i).toFixed(1)}" y1="${yAt(p0.off).toFixed(1)}" x2="${xAt(i + 1).toFixed(1)}" y2="${yAt(p1.off).toFixed(1)}" stroke="#e5b962" stroke-width="2.2" ${isCarrySeg ? 'stroke-dasharray="4 3" opacity="0.88"' : ""} stroke-linecap="round" />`
    );
  }

  const fallbackXLabels = pts.length === 9
    ? ["A1", "A2", "A3", "A4", "A5", "A6", "0-Uniq", "≤25D", "BiS"]
    : ["Lv14", "Lv28", "Lv45", "Lv65", "0-Uniq", "≤25D", "BiS"];
  const dotsHtml = pts
    .map((p, i) => {
      const cx = xAt(i).toFixed(1);
      const cyOff = yAt(p.off).toFixed(1);
      const cyDef = yAt(p.def).toFixed(1);
      const isSel = activeStageIdx === i;
      const noteStr = String(p.note || "");
      const hasPivot = noteStr.includes("Pivot");
      const hasSpike = noteStr.includes("Spike");
      const hasTrough = noteStr.includes("trough") || noteStr.includes("dip");
      const dotCol = hasPivot ? "#c084fc" : hasSpike ? "#fcd34d" : hasTrough ? "#fb923c" : "#e5b962";
      const bossLines = [];
      if (p.boss && p.boss.name) {
        const paceLbl = p.boss.pass60 ? "Clears @ 60% busy" : p.boss.pass100 ? "Clears @ 100% contact" : "Below schedule pace";
        bossLines.push(`Boss Check: ${p.boss.name} (Area Lv ${p.boss.lvl}) · ${Number(p.boss.pace || 0).toFixed(2)}× pace (${paceLbl})`);
        if (p.boss.slam && p.boss.slamMit != null) {
          const survLbl = p.boss.survives === false ? "1-SHOT RISK" : `${Number(p.boss.slamPct || 0).toFixed(0)}% of pool`;
          bossLines.push(`Worst Sampled Hit: ${p.boss.slam} (${fmtCompact(p.boss.slamMit)} mitigated · ${survLbl})`);
        }
        if (Array.isArray(p.boss.unk) && p.boss.unk.length) {
          bossLines.push(`Unsampled phases: ${p.boss.unk.join(", ")}`);
        }
        bossLines.push(`[Provisional · Steam ${pc.steamBuild || "27379638"}]`);
      }
      if (p.waystone && p.waystone.label) {
        const jDelta = p.waystone.juicedPct != null ? ` (+${Number(p.waystone.juicedPct).toFixed(0)}% vs neutral T15)` : "";
        bossLines.push(`Waystone Route: ${p.waystone.label} (Lv ${p.waystone.lvl}) · ${Number(p.waystone.objSec || 0).toFixed(0)}s objective · ${Number(p.waystone.rawMph || 0).toFixed(1)} raw maps/hr${jDelta}`);
        if (p.waystone.boss && p.waystone.mit != null) {
          const wsSurv = p.waystone.survives === false ? "1-SHOT RISK" : `${Number(p.waystone.poolPct || 0).toFixed(0)}% pool`;
          bossLines.push(`Map Boss Slam: ${p.waystone.boss} · ${p.waystone.skill} (${fmtCompact(p.waystone.mit)} dmg · ${wsSurv})`);
        }
        if (!(p.boss && p.boss.name)) {
          bossLines.push(`[Provisional · Steam ${pc.steamBuild || "27379638"}]`);
        }
      }
      const tip = `Stage ${p.stage} (${p.short}, Lv ${p.level}) · ${p.skill}${p.isCarry ? " [Leveling Carry]" : ""}\nPoB2 DPS: ${fmtCompact(p.dps)} (${Number(p.off).toFixed(2)}× Par)\nPoB2 EHP: ${fmtCompact(p.ehp)} (${Number(p.def).toFixed(2)}× Par)\nOverall: ${Number(p.par).toFixed(2)}× Par${bossLines.length ? `\n${bossLines.join("\n")}` : ""}${p.note ? `\n${p.note}` : ""}\nClick to inspect Stage ${p.stage} tree & gear`;
      const markerSym = hasPivot ? "★" : hasSpike ? "⚡" : hasTrough ? "!" : "";
      const xLbl = p.code || fallbackXLabels[i] || `S${p.stage}`;
      return `<g class="pc-dot-hit" data-curve-stage="${i}" tabindex="0" role="button" aria-label="Inspect Stage ${p.stage} Lv ${p.level}">
        <title>${esc(tip)}</title>
        <line x1="${cx}" y1="${pad.t}" x2="${cx}" y2="${pad.t + ph}" stroke="${isSel ? "rgba(229,185,98,0.45)" : "rgba(148,163,184,0.08)"}" stroke-width="${isSel ? "1.6" : "1"}" />
        <circle cx="${cx}" cy="${cyDef}" r="2.7" fill="#38bdf8" />
        ${isSel ? `<circle cx="${cx}" cy="${cyOff}" r="7.2" fill="none" stroke="#fef08a" stroke-width="1.6" />` : ""}
        <circle class="pc-dot-main" cx="${cx}" cy="${cyOff}" r="${isSel ? "5.0" : "4.0"}" fill="${dotCol}" stroke="#090c14" stroke-width="1.6" />
        ${markerSym ? `<text x="${cx}" y="${Math.max(11, Number(cyOff) - 8).toFixed(1)}" text-anchor="middle" font-size="9.5" fill="${dotCol}" font-weight="700">${markerSym}</text>` : ""}
        <text x="${cx}" y="${h - 8}" text-anchor="middle" font-size="${pts.length >= 9 ? "8.6" : "9.2"}" fill="${isSel ? "#fef08a" : "#8b9ab3"}" font-weight="${isSel ? "700" : "500"}">${esc(xLbl)}</text>
      </g>`;
    })
    .join("");

  const spikes = Array.isArray(pc.spikes) ? pc.spikes.filter(Boolean).slice(0, 2) : [];
  const provBadge = pc.provisionalBosses
    ? `<span class="pc-prov-pill" title="Acts 1–6 &amp; Lv 82 Xesht boss pace and single-slam checks use offline Steam ${esc(pc.steamBuild || "27379638")} snapshot data and are kept separate from leaderboard ranking scores.">Provisional Boss Sim</span>`
    : "";
  return `
    <div class="pc-head">
      <span class="pc-title">PoB2 Power Curve (${pts.length >= 9 ? "Acts 1–6 → BiS" : "Lv 14 → 95 BiS"}) ${provBadge}</span>
      <span class="pc-tag ${cm.cls}">${esc(pc.tag || cm.short)}</span>
    </div>
    ${pc.summary ? `<p class="pc-summary">${esc(pc.summary)}</p>` : ""}
    <div class="pc-svg-wrap">
      <svg class="pc-svg" viewBox="0 0 ${w} ${h}" role="img" aria-label="7-stage Headless PoB2 progression power curve">
        <rect x="${pad.l}" y="${pad.t}" width="${pw}" height="${Math.max(0, yPar1 - pad.t).toFixed(1)}" fill="rgba(61, 220, 151, 0.05)" />
        <line x1="${pad.l}" y1="${yAt(2.0).toFixed(1)}" x2="${pad.l + pw}" y2="${yAt(2.0).toFixed(1)}" stroke="rgba(148,163,184,0.11)" stroke-width="1" />
        <line x1="${pad.l}" y1="${yPar1.toFixed(1)}" x2="${pad.l + pw}" y2="${yPar1.toFixed(1)}" stroke="rgba(61, 220, 151, 0.48)" stroke-width="1.2" stroke-dasharray="4 3" />
        <line x1="${pad.l}" y1="${yAt(0.5).toFixed(1)}" x2="${pad.l + pw}" y2="${yAt(0.5).toFixed(1)}" stroke="rgba(251, 146, 60, 0.16)" stroke-width="1" />
        <text x="${pad.l - 5}" y="${yAt(2.0).toFixed(1)}" text-anchor="end" dominant-baseline="middle" font-size="9" fill="#7c8aa3">2.0×</text>
        <text x="${pad.l - 5}" y="${yPar1.toFixed(1)}" text-anchor="end" dominant-baseline="middle" font-size="9.5" fill="#6ee7b7" font-weight="700">Par</text>
        <text x="${pad.l - 5}" y="${yAt(0.5).toFixed(1)}" text-anchor="end" dominant-baseline="middle" font-size="9" fill="#7c8aa3">0.5×</text>
        <polyline points="${defPtsStr}" fill="none" stroke="#38bdf8" stroke-width="1.7" opacity="0.82" stroke-linejoin="round" />
        ${offSegs.join("")}
        ${dotsHtml}
      </svg>
    </div>
    <div class="pc-legend">
      <div class="pc-legend-items">
        <span><strong style="color:#e5b962">●</strong> Offense vs Par <small>(dashed = carry skill)</small></span>
        <span><strong style="color:#38bdf8">●</strong> EHP vs Par</span>
      </div>
      ${!inLevelingTab ? `<button type="button" class="btn-link" data-open-curve-tab="leveling" style="font-size:11px">Click any dot for stage gear →</button>` : `<span>Click any milestone dot to inspect stage</span>`}
    </div>
    ${spikes.length ? `<div class="pc-spikes">${spikes.map((sp) => `<span class="pc-spike-chip">${esc(sp)}</span>`).join("")}</div>` : ""}
  `;
}

function renderOverviewPowerCurve(b, exp) {
  const card = document.getElementById("inspPowerCurveCard");
  if (!card) return;
  const html = renderPowerCurveHtml(b, exp, state.treeStageIdx, false);
  if (!html) {
    card.hidden = true;
    card.innerHTML = "";
    return;
  }
  card.innerHTML = html;
  card.hidden = false;
}

function getActiveVariantRecord(b, exp, variantKey = state.activeVariant) {
  if (exp && exp.variants && exp.variants[variantKey]) return exp.variants[variantKey];
  if (b && b.variantsSummary && b.variantsSummary[variantKey]) return b.variantsSummary[variantKey];
  return null;
}

// A route view must always start with the original export. Switching back
// should not inherit the previous route's optional metadata or checkpoints.
const routeOrigins = new WeakMap();

function inspectorRoute(exp, key = state.activeVariant) {
  const base = routeOrigins.get(exp) || exp;
  const mode = key === "balanced" ? "softcore" : key;
  const route = base?.routes?.[mode];
  if (!route) return base;
  const view = { ...base, ...route, routeVariant: mode };
  routeOrigins.set(view, base);
  return view;
}

function routeBuild(build, exp) {
  if (!exp?.routeVariant) return build;
  const route = exp.routes[exp.routeVariant];
  const variant = exp.variants?.[exp.routeVariant];
  const stages = route.levelingStages || [];
  const startSkill = stages[0]?.skill || build.startSkill;
  const pivot = stages.find((stage) => stage.skill === build.mainSkill);
  return {
    ...build,
    startSkill,
    sameSkillStartToEnd: stages.length ? stages.every((s) => s.skill === build.mainSkill) : build.sameSkillStartToEnd,
    pivotLevel: startSkill !== build.mainSkill ? pivot?.level : undefined,
    attrChoices: variant?.attrChoices ?? build.attrChoices,
    uniques: variant?.uniques ?? build.uniques,
    powerCurve: route.powerCurve ?? build.powerCurve,
    ...route.metadata,
  };
}

function respecText(stage) {
  const count = Number(stage?.respecs || 0);
  const attrs = Number(stage?.attributeRespecs || 0);
  return `${count} respec${count === 1 ? "" : "s"}${attrs ? ` · ${attrs} attribute${attrs === 1 ? "" : "s"}` : ""}`;
}

function selectedStageIndex(exp) {
  const last = (exp?.levelingStages?.length || 0) - 1;
  return state.treeStageIdx < 0 ? last : Math.min(last, state.treeStageIdx);
}

function resolveInspectorStageIndices(exp) {
  const stages = (exp && Array.isArray(exp.levelingStages)) ? exp.levelingStages : [];
  const count = stages.length || 9;
  const foundStarter = stages.findIndex((s) => s && s.budgetKey === "starter");
  const foundMid = stages.findIndex((s) => s && s.budgetKey === "mid_game");
  const starterIdx = foundStarter >= 0 ? foundStarter : (count >= 9 ? 6 : 4);
  const midIdx = foundMid >= 0 ? foundMid : (count >= 9 ? 7 : 5);
  const endIdx = Math.max(0, count - 1);
  return { stages, count, starterIdx, midIdx, endIdx };
}

function resolveInspectorStageMode(exp, treeStageIdx = state.treeStageIdx) {
  const { stages, starterIdx, midIdx, endIdx } = resolveInspectorStageIndices(exp);
  if (treeStageIdx === -1 || (stages.length && treeStageIdx === endIdx)) {
    return { mode: "endgame", stageIdx: -1, stg: stages[endIdx] || null, starterIdx, midIdx, endIdx };
  }
  if (treeStageIdx === starterIdx) {
    return { mode: "starter", stageIdx: starterIdx, stg: stages[starterIdx] || null, starterIdx, midIdx, endIdx };
  }
  if (treeStageIdx === midIdx) {
    return { mode: "mid_game", stageIdx: midIdx, stg: stages[midIdx] || null, starterIdx, midIdx, endIdx };
  }
  if (treeStageIdx >= 0 && treeStageIdx < stages.length) {
    return { mode: "campaign", stageIdx: treeStageIdx, stg: stages[treeStageIdx] || null, starterIdx, midIdx, endIdx };
  }
  return { mode: "endgame", stageIdx: -1, stg: stages[endIdx] || null, starterIdx, midIdx, endIdx };
}

function convertStageGroupsToOverviewGroups(stg, b) {
  const sGroups = (stg && Array.isArray(stg.skillGroups)) ? stg.skillGroups : [];
  if (!sGroups.length) return b.skillGroups || [];
  const mainCount = b.skillGroups?.[0]?.gems?.[0]?.c;
  return sGroups
    .filter((g) => g && g.name && !g.innate && g.role !== "innate")
    .map((g, gi) => {
      const role = gi === 0 ? "main" : (g.role || "empower");
      const activeGemObj = {
        n: g.name,
        l: g.level || stg.level || 1,
        q: g.quality || 0,
      };
      if (gi === 0 && mainCount && mainCount > 1 && g.name === b.mainSkill) {
        activeGemObj.c = mainCount;
      }
      const supObjs = (g.supports || []).map((sn) => ({ n: sn, l: 1, q: 0 }));
      return {
        label: gi === 0 ? `Main Skill (Stage ${stg.stage})` : g.name,
        role,
        fullDps: gi === 0,
        ws: g.ws || (gi === 0 ? 1 : undefined),
        gems: [activeGemObj, ...supObjs],
      };
    });
}

function renderInspectorVariantBar(b, exp) {
  const bar = document.getElementById("inspVariantBar");
  if (!bar) return;
  const hasVariants = Boolean(exp?.variants || exp?.routes || b?.variantsSummary);
  if (!hasVariants || b.isImportedPob) {
    bar.hidden = true;
    bar.innerHTML = "";
    return;
  }
  const curRaw = state.activeVariant || "softcore";
  const cur = curRaw === "balanced" ? "softcore" : curRaw;
  const stageCtx = resolveInspectorStageMode(exp, state.treeStageIdx);
  const isEndgameStage = stageCtx.mode === "endgame";
  const hcOk = (exp?.routes?.hardcore?.metadata?.hcViable ?? b.hcViable) === true;
  const hcPill = hcOk
    ? `<span class="variant-hc-flag ok" title="Passes deterministic HC missed-dodge &amp; recovery stress tests + zero-death certification">HC ✓</span>`
    : `<span class="variant-hc-flag warn" title="Does not meet the strict zero-death Hardcore test">HC risk</span>`;
  const starterViable = exp?.routeVariant
    ? exp.routes[exp.routeVariant].metadata?.starterViable ?? exp.checkpoints?.starter?.viable
    : b.starterViable;
  const starterNote = starterViable == null ? "" : starterViable
    ? `<span class="micro-tag same-skill" title="Verified viable on 0-unique SSF / League Start gear">SSF Viable ✓</span>`
    : `<span class="micro-tag pivot-tag" title="Item/threshold-gated setup — check Progression &amp; Gear for early carry stages">Trade / Item-Gated</span>`;

  const vSc = getActiveVariantRecord(b, exp, "softcore") || getActiveVariantRecord(b, exp, "balanced");
  const vCur = getActiveVariantRecord(b, exp, cur);
  let variantDiffNote = "";
  if (isEndgameStage && cur === "hardcore" && vSc && vCur) {
    const differs = Math.round(Number(vCur.dps || 0)) !== Math.round(Number(vSc.dps || 0)) ||
      Math.round(Number(vCur.ehp || 0)) !== Math.round(Number(vSc.ehp || 0));
    variantDiffNote = differs
      ? `<span class="micro-tag ws" title="Uses a dedicated Hardcore defensive passive/gear/Spirit fork at Lv 95 Endgame BiS">Dedicated HC Fork</span>`
      : `<span class="micro-tag pivot-tag" title="Softcore setup already satisfies Hardcore defensive requirements">Shared SC/HC Setup</span>`;
  }

  const stgObj = stageCtx.stg || null;
  const respecBadge = (stgObj && Number(stgObj.respecs || 0) > 0)
    ? `<span class="micro-tag pivot-tag" title="Total points refunded at this stage">${respecText(stgObj)}</span>`
    : "";
  const earlyUniqBadge = (stgObj && Array.isArray(stgObj.tradeEarlyUniques) && stgObj.tradeEarlyUniques.length)
    ? `<span class="micro-tag ws" title="Trade leveling can equip this cheap unique early at its unlock level (SSF stays 0-Unique)">Trade Early Swap: ${esc(stgObj.tradeEarlyUniques.map((u) => u.name).join(", "))}</span>`
    : "";

  bar.hidden = false;
  bar.innerHTML = `
    <div class="insp-variant-left">
      <div class="insp-variant-group">
        <span class="insp-variant-lbl">Playstyle</span>
        <div class="variant-seg" role="group" aria-label="Choose playstyle">
          <button type="button" class="variant-btn ${cur === "softcore" ? "active" : ""}" data-insp-variant="softcore" title="Softcore: XP-safe Juiced T15 farming + fast Pinnacle boss burst">Softcore</button>
          <button type="button" class="variant-btn ${cur === "hardcore" ? "active" : ""}" data-insp-variant="hardcore" title="Hardcore: zero-death + deterministic missed-dodge stress test">Hardcore ${hcPill}</button>
        </div>
      </div>
    </div>
    <div class="insp-variant-meta">
      ${respecBadge}
      ${earlyUniqBadge}
      ${variantDiffNote}
      ${starterNote}
    </div>
    ${cur === "hardcore" ? hcDetails(b, stageCtx.mode) : ""}
  `;
}

function renderInspectorStatsAndSkillsForVariant(b, exp) {
  const stageCtx = resolveInspectorStageMode(exp, state.treeStageIdx);
  const stg = stageCtx.stg;
  const vRec = getActiveVariantRecord(b, exp, state.activeVariant);

  let effB = b;
  let hdrText = "Combat stats";
  let bossLbl = "Boss Kill / TTK";
  let bossVal = "";
  let mapLbl = "T15 Maps / hr";
  let mapVal = "";
  let activeCharLvl = b.charLevel || 95;

  if (stageCtx.mode === "starter" || stageCtx.mode === "mid_game") {
    const isStarter = stageCtx.mode === "starter";
    const cp = (exp?.checkpoints || b.checkpoints)?.[isStarter ? "starter" : "mid_game"] || {};
    const vStg = (!exp?.routes?.[state.activeVariant] && vRec && Array.isArray(vRec.stageTrees) && vRec.stageTrees[stageCtx.stageIdx]) || null;
    activeCharLvl = stg?.level || (isStarter ? 88 : 92);
    hdrText = isStarter
      ? `Combat stats · Starter / SSF (0-Uniq · Lv ${activeCharLvl})`
      : `Combat stats · Mid-Game (≤25D · Lv ${activeCharLvl})`;
    mapLbl = isStarter ? "T10 Maps / hr" : "T15 Maps / hr";
    const stgNodes = Array.isArray(vStg?.nodes) ? vStg.nodes : (Array.isArray(stg?.nodes) ? stg.nodes : []);
    const stgWs1 = vStg ? (vStg.ws1 || []) : (stg?.ws1 || []);
    const stgWs2 = vStg ? (vStg.ws2 || []) : (stg?.ws2 || []);
    const stgWs2Set = new Set(stgWs2.map(Number));
    const stgMain = [];
    const stgAsc = [];
    for (const nid of stgNodes) {
      const nd = state.topo?.nodes?.[String(nid)];
      if (nd && nd.a) stgAsc.push(nid);
      else if (!stgWs2Set.has(Number(nid))) stgMain.push(nid);
    }
    effB = {
      ...b,
      charLevel: activeCharLvl,
      dps: cp.dps ?? stg?.pobDps ?? b.dps,
      pobDps: stg?.rawPobDps ?? cp.dps ?? stg?.pobDps ?? cp.dps,
      ehp: cp.ehp ?? stg?.pobEhp ?? b.ehp,
      physMaxHit: cp.physMaxHit ?? stg?.physMaxHit ?? b.physMaxHit,
      eleMaxHit: cp.eleMaxHit ?? stg?.eleMaxHit ?? b.eleMaxHit,
      chaosMaxHit: cp.chaosMaxHit ?? stg?.chaosMaxHit ?? b.chaosMaxHit,
      life: stg?.life ?? null,
      es: stg?.es ?? null,
      fireRes: stg?.fireRes ?? null,
      coldRes: stg?.coldRes ?? null,
      lightningRes: stg?.lightningRes ?? null,
      chaosRes: stg?.chaosRes ?? null,
      evadePct: stg?.evadePct ?? null,
      deflectPct: stg?.deflectPct ?? b.deflectPct,
      blockPct: stg?.blockPct ?? null,
      critChance: stg?.critChance ?? null,
      critMult: stg?.critMult ?? null,
      speed: stg?.speed ?? null,
      moveSpeedPct: stg?.moveSpeedPct ?? null,
      lifeRegen: stg?.lifeRegen ?? null,
      manaRegen: stg?.manaRegen ?? null,
      spirit: stg?.spirit ?? null,
      spiritUnreserved: stg?.spiritUnreserved ?? null,
      bossKillPct: cp.bossKillPct ?? stg?.bossKillPct ?? 0,
      bossTtk: cp.bossTtk ?? stg?.bossTtk ?? 0,
      mapsPerHour: cp.mapsPerHour ?? stg?.mapsPerHour ?? 0,
      mapSurvivalPct: cp.mapSurvivalPct ?? stg?.mapSurvivalPct ?? 0,
      manaPct: cp.manaPct ?? stg?.manaPct ?? b.manaPct,
      skillGroups: stg ? convertStageGroupsToOverviewGroups(stg, b) : b.skillGroups,
      mainNodes: stgMain.length ? stgMain : b.mainNodes,
      ascNodes: stgAsc.length ? stgAsc : b.ascNodes,
      ws1Nodes: stgWs1,
      ws2Nodes: stgWs2,
      ws1Label: vStg ? (vRec.ws1Label || "") : b.ws1Label,
      ws2Label: vStg ? (vRec.ws2Label || "") : b.ws2Label,
      ws2Skills: vStg ? (vRec.ws2Skills || []) : b.ws2Skills,
    };
  } else if (stageCtx.mode === "campaign" && stg) {
    const vStg = (vRec && Array.isArray(vRec.stageTrees) && vRec.stageTrees[stageCtx.stageIdx]) || null;
    activeCharLvl = stg.level || 14;
    hdrText = `Combat stats · ${stg.label} (Lv ${activeCharLvl})`;
    const bc = stg.bossCheck || null;
    bossLbl = bc ? `Act Boss (${bc.boss})` : "Campaign Stage";
    bossVal = bc
      ? `${Number(bc.paceMult || 0).toFixed(2)}× pace · ${bc.survivesAllSampled === false ? "Slam risk" : "Survives"}`
      : `${stg.passiveCount || 0} pts · ${stg.ascPoints || 0} asc`;
    mapLbl = "Active Skill";
    mapVal = `${stg.skill || b.mainSkill} (${(stg.supports || []).length + 1}L)`;
    const stgNodes = Array.isArray(vStg?.nodes) ? vStg.nodes : (Array.isArray(stg.nodes) ? stg.nodes : []);
    const stgWs1 = vStg ? (vStg.ws1 || []) : (stg.ws1 || []);
    const stgWs2 = vStg ? (vStg.ws2 || []) : (stg.ws2 || []);
    const stgWs2Set = new Set(stgWs2.map(Number));
    const stgMain = [];
    const stgAsc = [];
    for (const nid of stgNodes) {
      const nd = state.topo?.nodes?.[String(nid)];
      if (nd && nd.a) stgAsc.push(nid);
      else if (!stgWs2Set.has(Number(nid))) stgMain.push(nid);
    }
    effB = {
      ...b,
      charLevel: activeCharLvl,
      dps: stg.pobDps ?? b.dps,
      pobDps: stg.rawPobDps ?? stg.pobDps ?? stg.pobDps,
      ehp: stg.pobEhp ?? b.ehp,
      physMaxHit: stg.physMaxHit ?? null,
      eleMaxHit: stg.eleMaxHit ?? null,
      chaosMaxHit: stg.chaosMaxHit ?? null,
      life: stg.life ?? null,
      es: stg.es ?? null,
      fireRes: stg.fireRes ?? null,
      coldRes: stg.coldRes ?? null,
      lightningRes: stg.lightningRes ?? null,
      chaosRes: stg.chaosRes ?? null,
      evadePct: stg.evadePct ?? null,
      deflectPct: stg.deflectPct ?? 0,
      blockPct: stg.blockPct ?? null,
      critChance: stg.critChance ?? null,
      critMult: stg.critMult ?? null,
      speed: stg.speed ?? null,
      moveSpeedPct: stg.moveSpeedPct ?? null,
      lifeRegen: stg.lifeRegen ?? null,
      manaRegen: stg.manaRegen ?? null,
      spirit: stg.spirit ?? null,
      spiritUnreserved: stg.spiritUnreserved ?? null,
      manaPct: 100,
      skillGroups: convertStageGroupsToOverviewGroups(stg, b),
      mainNodes: stgMain.length ? stgMain : b.mainNodes,
      ascNodes: stgAsc,
      ws1Nodes: stgWs1,
      ws2Nodes: stgWs2,
      ws1Label: vStg ? (vRec.ws1Label || "") : b.ws1Label,
      ws2Label: vStg ? (vRec.ws2Label || "") : b.ws2Label,
      ws2Skills: vStg ? (vRec.ws2Skills || []) : b.ws2Skills,
    };
  } else {
    const varName = (state.activeVariant || "balanced");
    const varCap = varName.charAt(0).toUpperCase() + varName.slice(1);
    activeCharLvl = b.charLevel || 95;
    hdrText = b.unified ? `Combat stats · Endgame BiS (${varCap} · Lv ${activeCharLvl})` : "Combat stats";
    const vHasOwnMain = Boolean(vRec && Array.isArray(vRec.mainNodes) && vRec.mainNodes.length);
    const vSameMainTree = !vHasOwnMain || sameNodeList(vRec.mainNodes, b.mainNodes);
    const vWs1 = vRec && Array.isArray(vRec.ws1Nodes) ? vRec.ws1Nodes : (vSameMainTree ? (b.ws1Nodes || []) : []);
    const vWs2 = vRec && Array.isArray(vRec.ws2Nodes) ? vRec.ws2Nodes : (vSameMainTree ? (b.ws2Nodes || []) : []);
    const vWs2Set = new Set(vWs2.map(Number));
    const vMainClean = vHasOwnMain
      ? vRec.mainNodes.filter((nid) => !vWs2Set.has(Number(nid)))
      : b.mainNodes;
    effB = vRec
      ? {
          ...b,
          dps: vRec.dps ?? b.dps,
          pobDps: vRec.pobDps ?? b.pobDps,
          ehp: vRec.ehp ?? b.ehp,
          physMaxHit: vRec.physMaxHit ?? b.physMaxHit,
          eleMaxHit: vRec.eleMaxHit ?? b.eleMaxHit,
          chaosMaxHit: vRec.chaosMaxHit ?? b.chaosMaxHit,
          life: vRec.life ?? b.life,
          es: vRec.es ?? b.es,
          fireRes: vRec.fireRes ?? b.fireRes,
          coldRes: vRec.coldRes ?? b.coldRes,
          lightningRes: vRec.lightningRes ?? b.lightningRes,
          chaosRes: vRec.chaosRes ?? b.chaosRes,
          evadePct: vRec.evadePct ?? b.evadePct,
          deflectPct: vRec.deflectPct ?? b.deflectPct,
          blockPct: vRec.blockPct ?? b.blockPct,
          critChance: vRec.critChance ?? b.critChance,
          critMult: vRec.critMult ?? b.critMult,
          speed: vRec.speed ?? b.speed,
          moveSpeedPct: vRec.moveSpeedPct ?? b.moveSpeedPct,
          lifeRegen: vRec.lifeRegen ?? b.lifeRegen,
          manaRegen: vRec.manaRegen ?? b.manaRegen,
          spirit: vRec.spirit ?? b.spirit,
          spiritUnreserved: vRec.spiritUnreserved ?? b.spiritUnreserved,
          bossKillPct: vRec.bossKillPct ?? b.bossKillPct,
          bossFirstAttemptPct: vRec.bossFirstAttemptPct ?? b.bossFirstAttemptPct,
          bossDeathlessPct: vRec.bossDeathlessPct ?? b.bossDeathlessPct,
          bossTtk: vRec.bossKillTtk ?? vRec.bossTtk ?? b.bossTtk,
          mapsPerHour: vRec.mapsPerHour ?? b.mapsPerHour,
          mapSurvivalPct: vRec.mapDeathlessPct ?? vRec.mapSurvivalPct ?? b.mapSurvivalPct,
          manaPct: vRec.manaPct ?? b.manaPct,
          skillGroups: Array.isArray(vRec.skillGroups) && vRec.skillGroups.length ? vRec.skillGroups : b.skillGroups,
          mainNodes: vMainClean,
          ascNodes: Array.isArray(vRec.ascNodes) && vRec.ascNodes.length ? vRec.ascNodes : b.ascNodes,
          ws1Nodes: vWs1,
          ws2Nodes: vWs2,
          ws1Label: vRec.ws1Label !== undefined ? vRec.ws1Label : (vSameMainTree ? b.ws1Label : ""),
          ws2Label: vRec.ws2Label !== undefined ? vRec.ws2Label : (vSameMainTree ? b.ws2Label : ""),
          ws2Skills: Array.isArray(vRec.ws2Skills) ? vRec.ws2Skills : (vSameMainTree ? (b.ws2Skills || []) : []),
          anoint: vRec.anoint || b.anoint,
          anointNodeId: vRec.anointNodeId ?? b.anointNodeId,
        }
      : b;
  }

  if (stg && exp?.routeVariant) {
    effB = {
      ...effB,
      mainSkill: stg.skill || b.mainSkill,
      attrChoices: stg.attrChoices ?? (stageCtx.mode === "endgame" ? b.attrChoices : {}),
      skillGroups: stg.skillGroups?.length ? convertStageGroupsToOverviewGroups(stg, b) : effB.skillGroups,
    };
  }
  effB = forComboContext(effB, vRec, stageCtx.mode === "endgame");
  if (effB.loadouts?.mapping?.route) mapLbl = "Weighted T15 maps / hr";
  renderInspectorBadges(effB);
  const hdrEl = document.getElementById("inspCombatHdr");
  if (hdrEl) hdrEl.textContent = hdrText;
  const subEl = document.getElementById("inspSubtitle");
  if (subEl) {
    const tierTxt = b.isImportedPob
      ? (b.hasSimulatedStats ? (b.unified ? "M.E.T.A. Optimized · Lv 1→95" : "M.E.T.A. Optimized") : "Imported from PoB2")
      : (b.unified ? "Unified Lv 1→95 Guide" : (b.budgetTier || "Endgame"));
    subEl.textContent = `${b.className} · Level ${activeCharLvl} · ${tierTxt} · ${stg?.weaponType || b.weaponType} · ${(b.defenseProfile || "").replaceAll("_", " ")}`;
  }

  const maxHitStr = effB.physMaxHit !== null && effB.physMaxHit !== undefined
    ? `${fmtCompact(effB.physMaxHit)} / ${fmtCompact(effB.eleMaxHit)} / ${effB.chaosMaxHit != null ? fmtCompact(effB.chaosMaxHit) : "—"}`
    : "Run PoB2 export";
  const poolStr = effB.life !== null && effB.life !== undefined ? `${fmtInt(effB.life)} / ${fmtInt(effB.es)}` : "—";
  const resStr = effB.fireRes !== null && effB.fireRes !== undefined ? `${effB.fireRes}/${effB.coldRes}/${effB.lightningRes}/${effB.chaosRes}%` : "—";
  const mitStr = effB.evadePct !== null && effB.evadePct !== undefined ? `${effB.evadePct}% / ${effB.deflectPct}% / ${effB.blockPct}%` : `Deflect ${effB.deflectPct ?? 0}%`;

  const rawPobDps = Number(effB.pobDps || 0);
  const effDpsLabel = (rawPobDps > effB.dps * 1.06)
    ? `${fmtCompact(effB.dps)} (${fmtCompact(rawPobDps)} PoB)`
    : fmtCompact(effB.dps);

  const isUnsimulatedImport = Boolean(
    b.isImportedPob
    && !effB.hasSimulatedStats
    && !Number(effB.bossTtk || 0)
    && !Number(effB.mapsPerHour || 0)
  );
  if (!bossVal) {
    if (isUnsimulatedImport) {
      bossVal = "Not simulated";
    } else {
      const ttkVal = Number(effB.bossTtk || 0).toFixed(1);
      if (effB.bossFirstAttemptPct != null) {
        bossLbl = "Boss Kill / 1st-Try";
        bossVal = `${ttkVal}s · ${Number(effB.bossFirstAttemptPct).toFixed(0)}% 1st · ${Number(effB.bossDeathlessPct ?? effB.bossFirstAttemptPct).toFixed(0)}% DL`;
      } else {
        bossVal = `${Number(effB.bossKillPct || 0).toFixed(0)}% · ${ttkVal}s`;
      }
    }
  }
  if (!mapVal) {
    mapVal = isUnsimulatedImport
      ? "Not simulated"
      : `${Number(effB.mapsPerHour || 0).toFixed(1)} (${Number(effB.mapSurvivalPct || 0).toFixed(1)}% DL)`;
  }

  const statItems = [
    ["Effective DPS", effDpsLabel, "text-green"],
    ["Total EHP", fmtCompact(effB.ehp), "text-cyan"],
    [bossLbl, bossVal, "text-gold"],
    [mapLbl, mapVal, "text-cyan"],
    ["Max Hit (P/E/C)", maxHitStr, ""],
    ["Life / ES", poolStr, ""],
    ["Res (F/C/L/Ch)", resStr, ""],
    ["Ev / Defl / Blk", mitStr, ""],
    ["Mana Uptime", `${Number(effB.manaPct || 0).toFixed(0)}%`, "text-green"],
    ["Crit / Speed", effB.critChance !== null && effB.critChance !== undefined ? `${effB.critChance}% (x${effB.critMult}) · ${effB.speed}/s` : "—", ""],
    ["Regen (Life/Mana)", effB.lifeRegen !== null && effB.lifeRegen !== undefined ? `${effB.lifeRegen}/s · ${effB.manaRegen}/s` : "—", ""],
    ["Move Spd / Spirit", effB.moveSpeedPct !== null && effB.moveSpeedPct !== undefined ? `+${effB.moveSpeedPct}% · ${effB.spiritUnreserved}/${effB.spirit}` : "—", ""],
  ];
  document.getElementById("inspStatGrid").innerHTML = statItems
    .map(([lbl, val, cls]) => `<div class="stat-cell"><div class="stat-lbl">${esc(lbl)}</div><div class="stat-val ${cls}">${esc(val)}</div></div>`)
    .join("");

  const pgEl = document.getElementById("inspPlayguide");
  if (pgEl) {
    const pg = { ...describeBuildPlaystyle(effB) };
    if (vRec?.rotationGuide) {
      pg.feelLabel = stg?.feelLabel || vRec.rotationGuide.feelLabel || pg.feelLabel;
      pg.feelTip = pg.feelLabel;
      if (stageCtx.mode === "campaign") {
        pg.clearLine = esc(stg.playTip);
        pg.bossLine = esc(stg.bossTip || stg.playTip);
      } else {
        pg.clearLine = esc(vRec.rotationGuide.clear);
        pg.bossLine = esc(vRec.rotationGuide.boss);
      }
    }
    if (exp?.routeVariant && stg) {
      if (stg.playTip) pg.clearLine = esc(stg.playTip);
      if (stg.bossTip) pg.bossLine = esc(stg.bossTip);
      if (stg.assumptions) pg.passiveLine = "";
    }
    pgEl.innerHTML = `
      <div class="insp-pg-head">
        <span class="insp-pg-title">Rotation &amp; Button Feel</span>
        <span class="micro-tag ${pg.feelClass}" title="${esc(pg.feelTip)}">${esc(pg.feelLabel)}</span>
      </div>
      <div class="insp-pg-rows">
        <div class="insp-pg-row"><strong class="pg-k">Map Clear:</strong> ${pg.clearLine}</div>
        <div class="insp-pg-row"><strong class="pg-k">Bosses &amp; Rares:</strong> ${pg.bossLine}</div>
        ${stg?.assumptions ? `<div class="insp-pg-row"><strong class="pg-k">Assumptions</strong> ${esc(stg.assumptions)}</div>` : ""}
        ${pg.passiveLine ? `<div class="insp-pg-row"><strong class="pg-k">Always-On:</strong> ${pg.passiveLine}</div>` : ""}
        ${effB.ws2Nodes && effB.ws2Nodes.length && (effB.ws2Skills?.length || effB.clearSkill)
          ? `<div class="insp-pg-row"><strong class="pg-k">Auto-Swap (${effB.ws1Nodes.length}/${effB.ws2Nodes.length} pts):</strong> In Skill Menu (<strong>G</strong>), assign <b>${esc(effB.mainSkill)}</b> to <strong style="color:#fb7185">Set I</strong> and <b>${esc((effB.ws2Skills && effB.ws2Skills.length ? effB.ws2Skills : [effB.clearSkill]).join(" + "))}</b> to <strong style="color:#38bdf8">Set II</strong> — lock your main weapon/offhand across both sets in Inventory for 0ms instant passive toggling (never drops Spirit or minions).</div>`
          : ""}
      </div>
    `;
    pgEl.hidden = false;
  }

  document.getElementById("inspGemGroups").innerHTML = (effB.skillGroups || [])
    .map((grp) => {
      const roleBadges = {
        main: "Main DPS",
        combo: "Combo Partner",
        co_dps: "Co-DPS",
        spirit: "Spirit Buff",
        curse: "Curse",
        mark: "Mark",
        empower: "Empower / Buff",
        trigger: "Trigger",
        clear: "Set-2 Clear",
      };
      const chips = grp.gems
        .map((g, gi) => {
          const isAct = gi === 0 || Boolean(state.catalog.gems[g.n] && !state.catalog.gems[g.n].isSup);
          return (gi > 0 ? `<span class="gem-link-line"></span>` : "") + gemChipHtml(g, isAct, grp.role === "main" && gi === 0 ? effB : null, gi === 0);
        })
        .join("");
      const wsBadge = effB.ws2Nodes && effB.ws2Nodes.length
        ? (grp.ws === 1
            ? `<span class="stg-badge" style="background:rgba(251,113,133,0.16);color:#fda4af;margin-right:6px" title="Assign strictly to Weapon Set I in PoE2 Skill Menu (G)">Set I</span>`
            : grp.ws === 2
              ? `<span class="stg-badge stg-badge-ws2" style="margin-right:6px" title="Assign strictly to Weapon Set II in PoE2 Skill Menu (G) to auto-trigger ${esc(effB.ws2Label || 'Weapon Set 2')} passives">Set II</span>`
              : "")
        : "";
      return `<div class="gem-group-row">
        <div class="gem-group-hdr">
          <span>${esc(grp.label)}</span>
          <span>${wsBadge}${esc(roleBadges[grp.role] || grp.role)}</span>
        </div>
        <div class="gem-chain">${chips}</div>
      </div>`;
    })
    .join("");

  updateTreeWsLegend(effB);
  return effB;
}

function renderInspectorBadges(b) {
  const savedRec = state.savedMap.get(state.activeBuildId);
  const preferSaved = state.activePreferSaved;
  const isLive = Boolean(state.index && state.index.builds && state.index.builds[state.activeBuildId]);
  const boundCostBadge = b.skillMinionName && b.skillMinionSpirit
    ? `<span class="micro-tag combo">${esc(b.skillMinionKind === "beast" ? `Beast: ${b.skillMinionName} (${b.skillMinionSpirit}% Spirit)` : `Spectre: ${b.skillMinionName} (${b.skillMinionSpirit} Spirit ea)`)}</span>`
    : "";
  const badges = [
    b.isImportedPob
      ? `<span class="saved-pill imported">PoB2 Import</span>`
      : `<span class="rank-badge">Fitness ${b.fitness.toFixed(1)}</span>`,
    engineComboBadgeHtml(engineCombos(b)[0]),
    b.sameSkillStartToEnd
      ? `<span class="micro-tag same-skill" title="${(b.unlockLevel || 1) <= 1 ? `Zero skill transitions — play ${esc(b.mainSkill)} from Level 1 straight through Endgame` : `Zero stage transitions — unlocks at Lv ${b.unlockLevel} in Act 1 and plays straight through Endgame`}">${(b.unlockLevel || 1) <= 1 ? "Same Skill Lv 1→End" : "Same Skill Act 1→End"}</span>`
      : (b.startSkill && b.startSkill !== b.mainSkill
          ? `<span class="micro-tag pivot-tag" title="${esc(b.mainSkill)}${b.unlockLevel ? ` unlocks at Lv ${Number(b.unlockLevel)}` : ""}">Start with ${esc(b.startSkill)}${b.unlockLevel ? ` · Unlock Lv ${Number(b.unlockLevel)}` : ""}${b.pivotLevel ? ` · Switch Lv ${Number(b.pivotLevel)}` : ""}</span>`
          : ""),
    b.budgetTier !== "endgame" && b.endgameDps
      ? (b.endgameBuildId && state.index && state.index.builds && state.index.builds[b.endgameBuildId]
          ? `<button type="button" class="micro-tag scale-tag" data-compare-endgame="${esc(b.id)}|${esc(b.endgameBuildId)}" title="Click to compare this ${esc(b.budgetTier.replace("_", " "))} build side-by-side against its Endgame version (${fmtCompact(b.endgameDps)} DPS${b.endgameEhp ? ` · ${fmtCompact(b.endgameEhp)} EHP` : ""})">Endgame Ceiling: ${fmtCompact(b.endgameDps)} DPS ⇄</button>`
          : `<span class="micro-tag scale-tag" style="cursor:default">Endgame Ceiling: ${fmtCompact(b.endgameDps)} DPS</span>`)
      : "",
    boundCostBadge,
    !isLive && !b.isImportedPob ? `<span class="saved-pill archived">Archived Snapshot · Retrain-Proof</span>` : "",
    isLive && preferSaved && savedRec ? `<span class="saved-pill archived">Viewing Saved Snapshot</span>` : "",
    b.comboPartner ? `<span class="micro-tag combo">Combo: ${esc(b.comboPartner)} (${esc(b.comboMechanic)})</span>` : "",
    b.oneButton ? `<span class="micro-tag ws">1-Button</span>` : "",
    b.ws2Nodes && b.ws2Nodes.length ? `<span class="micro-tag ws">WS1 ${b.ws1Nodes.length} / WS2 ${b.ws2Nodes.length}</span>` : "",
  ].filter(Boolean);
  document.getElementById("inspBadges").innerHTML = badges.join("");

  const comboCalloutEl = document.getElementById("inspComboCallout");
  if (comboCalloutEl) {
    const callouts = engineCombos(b).filter(dc => !dc.loadout).map(renderComboCalloutHtml);
    const roles = renderLoadouts(b);
    if (roles) callouts.unshift(roles);
    const comparison = renderMarkComparison(b.markSearch);
    if (comparison) callouts.push(comparison);
    if (b.skillMinionHint) {
      const mainCnt = b.skillGroups && b.skillGroups[0] && b.skillGroups[0].gems && b.skillGroups[0].gems[0] ? (b.skillGroups[0].gems[0].c || 1) : 1;
      const totSpNote = b.skillMinionKind === "spectre" && b.skillMinionSpirit && mainCnt > 1
        ? ` (${mainCnt}× × ${b.skillMinionSpirit} = ${mainCnt * b.skillMinionSpirit} base Spirit)`
        : "";
      callouts.push(
        `<div style="margin-top:${callouts.length ? "8px" : "0"};padding:9px 13px;border-radius:8px;background:rgba(56,189,248,0.10);border:1px solid rgba(56,189,248,0.38);color:#e0f2fe;font-size:12.5px;line-height:1.45">
          <strong style="color:#38bdf8">${b.skillMinionKind === "beast" ? "Captured Beast Target" : "Bound Spectre Target"}${esc(totSpNote)}:</strong> ${esc(b.skillMinionHint)}
        </div>`
      );
    }
    if (b.weaponType === "TrapTool" || b.weaponType === "Trap") {
      callouts.push(
        `<div style="margin-top:${callouts.length ? "8px" : "0"};padding:9px 13px;border-radius:8px;background:rgba(245,158,11,0.10);border:1px solid rgba(245,158,11,0.38);color:#fde68a;font-size:12.5px;line-height:1.45">
          <strong style="color:#fbbf24">1.0 Trap Early Preview (Disclaimer):</strong> Simulated on <a href="https://github.com/JoeMarsh/PathOfBuilding-PoE2/tree/poeengine-1.0" target="_blank" rel="noopener noreferrer" style="color:#fcd34d;text-decoration:underline">JoeMarsh/PathOfBuilding-PoE2@poeengine-1.0</a> (open 1.0 PoB2 PRs + Trap cooldown/rearm shims). In-game <strong>.build</strong> planner downloads &amp; <strong>PoE2 Trade</strong> links work right now; stock Desktop PoB2 share codes require PoB2's upcoming 1.0 Trap release (or <code>--pob-channel preview</code> in the CLI).
        </div>`
      );
    }
    if (callouts.length) {
      comboCalloutEl.innerHTML = callouts.join("");
      for (const button of comboCalloutEl.querySelectorAll("[data-role-code]")) {
        button.addEventListener("click", async () => {
          const mode = button.dataset.roleCode;
          const code = roleCode(b, mode);
          try {
            if (code && await copyText(code)) return showToast(`Copied ${mode} setup for PoB2`);
          } catch { /* Clipboard access can be disabled. */ }
          showToast("Could not copy the setup. Check clipboard access.");
        });
      }
      comboCalloutEl.hidden = false;
    } else {
      comboCalloutEl.innerHTML = "";
      comboCalloutEl.hidden = true;
    }
  }
}

function renderInspectorIdentity(b) {
  document.getElementById("btnInspDownloadBuild").title = "Download .build";
  document.getElementById("btnInspCopyPob").title = "Copy PoB2 code";
  const col = classColor(b.className);
  const titleSkill = b.customTitle || (b.skillMinionName ? `${b.mainSkill}: ${b.skillMinionName}` : b.mainSkill);
  document.getElementById("inspTitle").innerHTML =
    `${esc(titleSkill)} <span style="color:${col}">· ${esc(b.ascendancy)}</span>`;
  const tier = b.isImportedPob
    ? (b.hasSimulatedStats ? (b.unified ? "M.E.T.A. Optimized · Lv 1→95" : "M.E.T.A. Optimized") : "Imported from PoB2")
    : (b.unified ? "Unified Lv 1→95 Guide" : (b.budgetTier || "Endgame"));
  document.getElementById("inspSubtitle").textContent =
    `${b.className} · Level ${b.charLevel} · ${tier} · ${b.weaponType} · ${(b.defenseProfile || "").replaceAll("_", " ")}`;
  renderInspectorBadges(b);
}

async function openInspector(rawBuildId, opts = {}) {
  const resolvedRef = resolveLegacyBuildRef(rawBuildId);
  const buildId = resolvedRef.id;
  const preferSaved = Boolean(opts.preferSaved) || !Boolean(state.index && state.index.builds && state.index.builds[buildId]);
  const b = resolveBuild(buildId, preferSaved);
  if (!b) {
    showToast("Build not found in current archive or Saved Builds.");
    return;
  }
  state.activeBuildId = b.id || buildId;
  state.activePreferSaved = preferSaved;
  state.activeVariant = opts.variant || resolvedRef.variant || state.playstyle || "balanced";

  const savedRec = state.savedMap.get(state.activeBuildId);
  state.activeExport = (preferSaved && savedRec?.exportData)
    ? savedRec.exportData
    : (state.exportsCache.get(state.activeBuildId) || null);
  state.activeExport = inspectorRoute(state.activeExport);
  const explicitStage = Number.isFinite(opts.stageIdx) ? opts.stageIdx : resolvedRef.stageIdx;
  const sharedStage = Number.isFinite(explicitStage);
  const { starterIdx: starterIdxDef, midIdx: midIdxDef } = resolveInspectorStageIndices(state.activeExport);
  const lensDefaultStage = (state.tier === "league_start" || state.tier === "ssf")
    ? starterIdxDef
    : (state.tier === "mid_game" ? midIdxDef : 0);
  const lensDefaultTreeStage = (state.tier === "league_start" || state.tier === "ssf")
    ? starterIdxDef
    : (state.tier === "mid_game" ? midIdxDef : -1);
  state.activeLevelingStageIdx = sharedStage
    ? Math.max(0, explicitStage)
    : (savedRec?.activeStageIdx ?? lensDefaultStage);
  state.treeStageIdx = sharedStage
    ? Math.max(0, explicitStage)
    : (b.unified && !b.isImportedPob ? lensDefaultTreeStage : -1);
  showInspectorTab(opts.tab || (sharedStage ? "leveling" : "overview"));
  refreshUpdateBanner();
  if (preferSaved && needsExportCheck(savedRec)) {
    loadLiveExport(state.activeBuildId).then(refreshUpdateBanner).catch(() => {
      // The offline snapshot remains usable even if the update check fails.
    });
  }

  renderInspectorIdentity(routeBuild(b, state.activeExport));
  document.getElementById("btnInspPin").textContent = state.pinnedIds.includes(b.id) ? "Pinned ✓" : "Compare";
  updateSavedCountUi();

  // Radar, Variant Switcher, Power Curve & Variant Combat Metrics / Skills
  document.getElementById("inspRadarWrap").innerHTML = buildRadarSvg(b.radar);
  document.getElementById("inspPobFlag").textContent = b.pobVerified ? "PoB2 Verified ✓" : b.isImportedPob ? "Imported" : "Simulated";
  renderInspectorVariantBar(b, state.activeExport);
  renderOverviewPowerCurve(b, state.activeExport);
  const effB = renderInspectorStatsAndSkillsForVariant(b, state.activeExport);

  // Keystones, Ascendancy Notables, Anoint, Uniques
  renderInspectorHighlights(b, state.activeExport);

  const stageBarEl = document.getElementById("treeStageBar");
  if (stageBarEl) {
    stageBarEl.hidden = true;
    stageBarEl.innerHTML = "";
  }

  // Passive Tree HUD & Canvas
  document.getElementById("treeStatsHud").textContent =
    `${(effB.mainNodes || []).length} Main · ${ascPointCount(effB)} Asc` +
    (effB.ws2Nodes && effB.ws2Nodes.length ? ` · WS1 ${effB.ws1Nodes.length} / WS2 ${effB.ws2Nodes.length}` : "");

  openModal("inspectorModal");

  if (!inspectorTree) {
    inspectorTree = new PassiveTreeCanvas(document.getElementById("inspectorTreeCanvas"), state.topo, {
      statsHud: document.getElementById("treeStatsHud"),
      onHoverNode: (info, cx, cy) => renderTreeTooltip("treeNodeTooltip", info, cx, cy),
    });
  }
  inspectorTree.showWsSplit = document.getElementById("chkShowWsSplit").checked;
  inspectorTree.showLabels = document.getElementById("chkShowLabels").checked;
  inspectorTree.searchQuery = document.getElementById("treeNodeSearch").value;
  document.querySelectorAll("#treeCamMode .seg-btn").forEach((btn) => btn.classList.toggle("active", btn.dataset.cam === "fit"));
  inspectorTree.setBuild(effB, "fit");

  // Load heavy export payload lazily (or directly from saved IndexedDB snapshot if archived/preferred)
  document.getElementById("inspBottomContent").innerHTML = `<div style="padding:14px;color:var(--muted)">Loading leveling roadmap, gear blueprint &amp; PoB2 code...</div>`;
  try {
    const exp = await loadBuildExport(b.id, preferSaved);
    if (state.activeBuildId === b.id && state.activePreferSaved === preferSaved) {
      state.activeExport = exp;
      const { starterIdx: loadedStarterIdx, midIdx: loadedMidIdx, endIdx: loadedEndIdx } = resolveInspectorStageIndices(exp);
      if (!sharedStage && b.unified && !b.isImportedPob) {
        if (state.tier === "league_start" || state.tier === "ssf") {
          state.treeStageIdx = loadedStarterIdx;
          state.activeLevelingStageIdx = loadedStarterIdx;
        } else if (state.tier === "mid_game") {
          state.treeStageIdx = loadedMidIdx;
          state.activeLevelingStageIdx = loadedMidIdx;
        } else {
          state.treeStageIdx = -1;
        }
      }
      renderInspectorHighlights(b, exp);
      refreshUpdateBanner();
      if (exp.levelingStages?.length) {
        const targetTreeIdx = sharedStage
          ? Math.min(state.activeLevelingStageIdx, loadedEndIdx)
          : state.treeStageIdx;
        applyInspectorTreeStage(b, exp, targetTreeIdx);
      } else {
        renderInspectorVariantBar(b, exp);
        renderOverviewPowerCurve(b, exp);
        const effLoaded = renderInspectorStatsAndSkillsForVariant(b, exp);
        if (inspectorTree) inspectorTree.setBuild(effLoaded, "fit");
      }
      renderInspectorBottom(b, exp);
    }
  } catch (err) {
    document.getElementById("inspBottomContent").innerHTML = `<div style="padding:14px;color:var(--ember)">Failed to load export details: ${esc(err.message)}</div>`;
  }
}

function ascPointCount(btnBuild) {
  const nodes = (btnBuild && btnBuild.ascNodes) || [];
  const topoNodes = state.topo && state.topo.nodes;
  let pts = 0;
  for (const nid of nodes) {
    const nd = topoNodes && topoNodes[String(nid)];
    if (nd && (nd.free || nd.t === "a")) continue;
    pts += 1;
  }
  const lvl = Number((btnBuild && btnBuild.level) || 95);
  const cap = lvl >= 90 ? 8 : lvl >= 75 ? 6 : 4;
  return Math.min(cap, pts);
}

function updateTreeWsLegend(b) {
  const el1 = document.getElementById("treeLegendWs1");
  const el2 = document.getElementById("treeLegendWs2");
  if (!el1 || !el2) return;
  const hasWs2 = Boolean(b && Array.isArray(b.ws2Nodes) && b.ws2Nodes.length);
  if (!hasWs2) {
    el1.innerHTML = `<i class="dot-lg dot-ws1"></i> Weapon Set 1 (Main)`;
    el2.innerHTML = `<i class="dot-lg dot-ws2"></i> Weapon Set 2 (Utility / Clear)`;
    return;
  }
  const ws2Names = Array.isArray(b.ws2Skills) && b.ws2Skills.length
    ? b.ws2Skills.join(" + ")
    : (b.clearSkill || "Utility / Clear");
  el1.innerHTML = `<i class="dot-lg dot-ws1"></i> Weapon Set 1 (${esc(b.mainSkill || "Main")})`;
  el2.innerHTML = `<i class="dot-lg dot-ws2"></i> Weapon Set 2 (${esc(ws2Names)})`;
}

function renderTreeStageBar(b, exp) {
  const bar = document.getElementById("treeStageBar");
  if (!bar) return;
  const stages = (exp && exp.levelingStages) || [];
  if (!stages.length) {
    bar.hidden = true;
    bar.innerHTML = "";
    return;
  }
  bar.hidden = false;
  const activeTreeIdx = state.treeStageIdx;
  const lastIdx = stages.length - 1;
  const pillLabel = (s, idx) => {
    const sc = String(s.shortCode || `S${s.stage}`);
    if (idx === lastIdx || sc === "BiS") return `Endgame BiS <small>Lv ${s.level}</small>`;
    if (s.budgetKey === "starter" || sc === "0-Uniq") return `Starter / SSF <small>Lv ${s.level}</small>`;
    if (s.budgetKey === "mid_game" || sc === "≤25D") return `Mid ≤25D <small>Lv ${s.level}</small>`;
    return `${esc(sc)} <small>Lv ${s.level}</small>`;
  };
  bar.innerHTML = `
    <span class="tree-stage-lbl">Stage</span>
    ${stages
      .map((s, idx) => {
        const isAct = (idx === lastIdx) ? (activeTreeIdx === -1 || activeTreeIdx === lastIdx) : (activeTreeIdx === idx);
        const dataIdx = idx === lastIdx ? -1 : idx;
        return `<button type="button" class="tree-stage-pill ${isAct ? "active" : ""}" data-tree-stage="${dataIdx}" title="${esc(s.label)} (Lv ${s.level}) — ${s.passiveCount} passives (+${s.newNodesCount}), ${s.ascPoints} asc pts">${pillLabel(s, idx)}</button>`;
      })
      .join("")}
  `;
}

function syncGuideLocation(b, exp) {
  const mode = exp?.routeVariant || (state.activeVariant === "hardcore" ? "hardcore" : "softcore");
  if (!state.customTradeLeague && state.tradeLeagues?.length) {
    const leagues = state.tradeLeagues;
    state.tradeLeague = mode === "hardcore"
      ? leagues.find((name) => /^HC |^Hardcore$/i.test(name)) || leagues[0]
      : leagues[0];
    syncTradeLeagueControls();
  }
  if (!exp?.routes || state.activePreferSaved || !state.index?.builds?.[b.id]) return;
  const url = new URL(window.location.href);
  if (!url.searchParams.has("build")) return;
  url.searchParams.set("build", b.id);
  url.searchParams.set("variant", mode);
  url.searchParams.set("stage", String(selectedStageIndex(exp) + 1));
  window.history.replaceState({}, "", url);
}

function applyInspectorTreeStage(b, exp, stageIdx) {
  const stages = (exp && exp.levelingStages) || [];
  const normIdx = (stages.length && stageIdx === stages.length - 1) ? -1 : stageIdx;
  state.treeStageIdx = normIdx;
  syncGuideLocation(b, exp);
  b = routeBuild(b, exp);
  if (exp.routeVariant && stages.length) {
    state.activeLevelingStageIdx = selectedStageIndex(exp);
    renderInspectorIdentity(b);
    renderInspectorHighlights(b, exp);
    const active = stages[state.activeLevelingStageIdx];
    const label = `Stage ${active.stage} · ${active.skill}`;
    document.getElementById("btnInspDownloadBuild").title = `Download ${label} (.build)`;
    document.getElementById("btnInspCopyPob").title = `Copy ${label} PoB2 code`;
  }
  renderTreeStageBar(b, exp);
  renderInspectorVariantBar(b, exp);
  const effStatsBuild = renderInspectorStatsAndSkillsForVariant(b, exp);
  updateTreeWsLegend(effStatsBuild);
  const camBtn = document.querySelector("#treeCamMode .seg-btn.active");
  const camMode = (camBtn && camBtn.dataset.cam) || "fit";

  if (normIdx < 0 || normIdx >= stages.length) {
    const fullB = effStatsBuild;
    document.getElementById("treeStatsHud").textContent =
      `${(fullB.mainNodes || []).length} Main · ${ascPointCount(fullB)} Asc` +
      (fullB.ws2Nodes && fullB.ws2Nodes.length ? ` · WS1 ${fullB.ws1Nodes.length} / WS2 ${fullB.ws2Nodes.length}` : "");
    if (inspectorTree) inspectorTree.setBuild(fullB, camMode);
    renderOverviewPowerCurve(b, exp);
    return;
  }

  const stg = stages[stageIdx];
  const prev = stageIdx > 0 ? stages[stageIdx - 1] : null;
  const vOverlay = getVariantStageTreeOverlay(b, exp, stageIdx);
  const vStg = vOverlay && vOverlay.stageTree ? vOverlay.stageTree : null;
  const vPrevStg = vOverlay && vOverlay.prevStageTree ? vOverlay.prevStageTree : null;
  const vRec = vOverlay ? vOverlay.vRec : null;
  const prevNodesList = vStg ? (vPrevStg ? vPrevStg.nodes || [] : []) : (prev ? prev.nodes || [] : []);
  const prevSet = new Set(prevNodesList.map(Number));
  const isFinal = stageIdx === stages.length - 1;
  const stgNodes = (vStg ? vStg.nodes : stg.nodes) || [];
  const ws1Nodes = vStg
    ? (vStg.ws1 || [])
    : (isFinal ? (effStatsBuild.ws1Nodes || stg.ws1 || []) : (stg.ws1 || []));
  const ws2Nodes = vStg
    ? (vStg.ws2 || [])
    : (isFinal ? (effStatsBuild.ws2Nodes || stg.ws2 || []) : (stg.ws2 || []));
  const ws2Set = new Set(ws2Nodes.map(Number));
  const mainNodes = [];
  const ascNodes = [];
  for (const nid of stgNodes) {
    const nd = state.topo && state.topo.nodes ? state.topo.nodes[String(nid)] : null;
    if (nd && nd.a) ascNodes.push(nid);
    else if (!ws2Set.has(Number(nid))) mainNodes.push(nid);
  }
  const finalMain = isFinal && (effStatsBuild.mainNodes || []).length ? effStatsBuild.mainNodes : mainNodes;
  const finalAsc = isFinal && (effStatsBuild.ascNodes || []).length ? effStatsBuild.ascNodes : ascNodes;
  const newStageNodes = prev
    ? [...finalMain, ...finalAsc, ...ws1Nodes, ...ws2Nodes].filter((nid) => !prevSet.has(Number(nid)))
    : [];
  const newCnt = vStg ? Number(vStg.newNodesCount ?? newStageNodes.length) : Number(stg.newNodesCount ?? newStageNodes.length);
  const ascPts = vStg ? Number(vStg.ascPoints ?? stg.ascPoints ?? 0) : Number(stg.ascPoints ?? 0);

  const stageBuild = {
    ...effStatsBuild,
    mainNodes: finalMain,
    ascNodes: finalAsc,
    attrChoices: stg.attrChoices ?? (exp.routeVariant ? {} : b.attrChoices),
    ws1Nodes,
    ws2Nodes,
    ws1Label: vStg && vRec ? (vRec.ws1Label || "") : effStatsBuild.ws1Label,
    ws2Label: vStg && vRec ? (vRec.ws2Label || "") : effStatsBuild.ws2Label,
    ws2Skills: vStg && vRec ? (vRec.ws2Skills || []) : effStatsBuild.ws2Skills,
    anointNodeId: isFinal ? effStatsBuild.anointNodeId : null,
    newStageNodes,
  };
  document.getElementById("treeStatsHud").textContent =
    `Stage ${stg.stage} (Lv ${stg.level}) · ${finalMain.length} Main${prev ? ` (+${newCnt})` : ""} · ${ascPts} Asc` +
    (ws2Nodes.length ? ` · WS1 ${ws1Nodes.length} / WS2 ${ws2Nodes.length}` : "");
  if (inspectorTree) inspectorTree.setBuild(stageBuild, camMode);
  renderOverviewPowerCurve(b, exp);
}

function renderStageSkillsHtml(b, stages, activeIdx) {
  const stg = stages[activeIdx];
  if (!stg) return "";
  const prev = activeIdx > 0 ? stages[activeIdx - 1] : null;
  const isFinal = activeIdx === stages.length - 1;
  const groups = stg.skillGroups || [];
  const prevGroups = (prev && prev.skillGroups) || [];
  const prevSkillNames = new Set(prevGroups.map((g) => g.name));
  const prevSupBySkill = new Map(prevGroups.map((g) => [g.name, new Set(g.supports || [])]));
  const prevMainSups = new Set((prev && prev.supports) || []);
  const prevKeystones = new Set((prev && prev.keystones) || []);
  const prevAscNotables = new Set((prev && prev.ascNotables) || []);

  // Build ordered "What to upgrade in this stage" chips
  const upgChips = [];
  if (stg.respecs) upgChips.push(`<span class="stage-upg-chip upg-violet">${respecText(stg)}</span>`);
  if (stg.weaponType) upgChips.push(`<span class="stage-upg-chip">${esc(stg.weaponType)}</span>`);
  if (stg.pivotedFrom) {
    upgChips.push(`<span class="stage-upg-chip upg-violet">Pivot Skill: ${esc(stg.pivotedFrom)} → ${esc(stg.skill)}</span>`);
  }
  const curGemLv = groups[0] && groups[0].level ? groups[0].level : null;
  const prevGemLv = prevGroups[0] && prevGroups[0].level ? prevGroups[0].level : null;
  const curGemQ = groups[0] && groups[0].quality ? groups[0].quality : 0;
  const prevGemQ = prevGroups[0] && prevGroups[0].quality ? prevGroups[0].quality : 0;
  if (curGemLv && prevGemLv && curGemLv > prevGemLv) {
    upgChips.push(`<span class="stage-upg-chip upg-gold">Upgrade Gems: Lv ${prevGemLv} → Lv ${curGemLv}${curGemQ > prevGemQ ? ` (+${curGemQ}%Q)` : ""}</span>`);
  } else if (curGemLv && !prev) {
    upgChips.push(`<span class="stage-upg-chip upg-gold">Target Gem Lv ${curGemLv} · ${(stg.supports || []).length + 1}-Link</span>`);
  } else if (curGemQ > prevGemQ) {
    upgChips.push(`<span class="stage-upg-chip upg-gold">Quality Gems → ${curGemQ}%Q</span>`);
  }

  const curLinks = (stg.supports || []).length + 1;
  const prevLinks = prev ? (prev.supports || []).length + 1 : 0;
  if (prev && curLinks > prevLinks) {
    upgChips.push(`<span class="stage-upg-chip">+${curLinks - prevLinks} socket${curLinks - prevLinks === 1 ? "" : "s"} (${prevLinks}L → ${curLinks}L)</span>`);
  }

  // Added / upgraded supports on main skill
  if (prev) {
    const newMainSups = (stg.supports || []).filter((s) => !prevMainSups.has(s));
    if (newMainSups.length) {
      upgChips.push(`<span class="stage-upg-chip">+ Supports: ${newMainSups.map(esc).join(", ")}</span>`);
    }
  }

  // Newly added Spirit / Utility skills
  if (prev) {
    const addedSkills = groups.slice(1).map((g) => g.name).filter((n) => !prevSkillNames.has(n));
    if (addedSkills.length) {
      upgChips.push(`<span class="stage-upg-chip">+ Skills: ${addedSkills.slice(0, 4).map(esc).join(", ")}${addedSkills.length > 4 ? ` +${addedSkills.length - 4}` : ""}</span>`);
    }
  }

  // New Keystones & Ascendancy points
  const newKs = (stg.keystones || []).filter((k) => !prevKeystones.has(k));
  if (newKs.length) {
    upgChips.push(`<span class="stage-upg-chip upg-gold">Keystone: ${newKs.map(esc).join(", ")}</span>`);
  }
  const ascDelta = stg.ascPoints - (prev ? prev.ascPoints : 0);
  const newAscN = (stg.ascNotables || []).filter((n) => !prevAscNotables.has(n));
  if (ascDelta > 0) {
    upgChips.push(`<span class="stage-upg-chip upg-gold">+${ascDelta} Ascendancy${newAscN.length ? `: ${newAscN.map(esc).join(", ")}` : ` (${stg.ascPoints} total)`}</span>`);
  }

  // Progressive Weapon Set passive points chip whenever Set-2 points grow in this stage
  const curWsCnt = (stg.ws2 && stg.ws2.length) || 0;
  const prevWsCnt = prev && prev.ws2 ? prev.ws2.length : 0;
  if (curWsCnt > prevWsCnt) {
    const wsRoleShort = (b.ws2Label || "").replace(/^Weapon Set 2\s*/, "").replace(/^[()]+|[()]+$/g, "") || (b.clearSkill ? `Clear: ${b.clearSkill}` : "Swap");
    const wsDeltaTxt = prevWsCnt > 0 ? `${prevWsCnt} → ${curWsCnt} pts` : `${curWsCnt}/${curWsCnt} pts`;
    upgChips.push(`<span class="stage-upg-chip upg-ws2">Weapon Set Split (${esc(wsDeltaTxt)} · ${esc(wsRoleShort)})</span>`);
  } else if (isFinal && !curWsCnt && b.clearSkill) {
    upgChips.push(`<span class="stage-upg-chip upg-ws2">Weapon Set 2 Swap · Clear: ${esc(b.clearSkill)}</span>`);
  }

  // Render all skill groups for this stage
  const ws2SkillSetLow = new Set(((b.ws2Skills && b.ws2Skills.length ? b.ws2Skills : (b.clearSkill ? [b.clearSkill] : []))).map((s) => String(s).toLowerCase()));
  const skillCardsHtml = groups.length
    ? `<div class="stage-skill-grid">${groups
        .map((grp, gi) => {
          const isMain = gi === 0;
          const isWs2 = Boolean(!isMain && (grp.ws === 2 || (curWsCnt > 0 && ws2SkillSetLow.has(String(grp.name || "").toLowerCase())) || (b.clearSkill && grp.name === b.clearSkill)));
          const isNewGrp = Boolean(prev && !prevSkillNames.has(grp.name));
          const pSups = prevSupBySkill.get(grp.name) || new Set();
          const isInnate = Boolean(grp.innate || grp.role === "innate");
          const gRole = grp.role || (isMain ? "main" : "");
          const rolePill = isMain
            ? `<span class="stg-badge stg-badge-main">Main</span>`
            : isWs2
              ? `<span class="stg-badge stg-badge-ws2">Set 2</span>`
              : isInnate
                ? `<span class="stg-badge stg-badge-innate" title="Free innate weapon skill (uses 0 Uncut Skill Gems)">Innate</span>`
                : gRole === "spirit"
                  ? `<span class="stg-badge stg-badge-spirit">Spirit</span>`
                  : gRole === "combo" || gRole === "co_dps"
                    ? `<span class="stg-badge stg-badge-combo">Combo</span>`
                    : "";
          const newPill = !isMain && !isWs2 && isNewGrp ? `<span class="stg-badge stg-badge-new">New</span>` : "";
          const unlockPill = stg.stage === 1 && grp.unlockLevel && grp.unlockLevel > 1
            ? `<span class="stg-badge" style="background:rgba(245,158,11,0.16);color:#fcd34d" title="Unlocks at Character Level ${grp.unlockLevel}">Unlocks Lv ${grp.unlockLevel}</span>`
            : "";
          const roleBadge = `${rolePill}${newPill}${unlockPill}`;
          const grpDisplayName = isMain && b.skillMinionName && (grp.name === "Summon Spectre" || grp.name === "Tamed Companion")
            ? `${grp.name}${formatBoundMinionSuffix(b, true)}`
            : grp.name;
          const sups = grp.supports || [];
          const supsHtml = sups.length
            ? `<div class="stage-sk-sups">${sups
                .map((sn) => {
                  const supIsNew = Boolean(prev && !pSups.has(sn) && !isNewGrp);
                  const isPayloadAct = Boolean(state.catalog && state.catalog.gems && state.catalog.gems[sn] && !state.catalog.gems[sn].isSup);
                  const pillCls = `${supIsNew ? "is-new " : ""}${isPayloadAct ? "is-payload" : ""}`.trim();
                  const prefix = isPayloadAct ? "Socketed Skill: " : supIsNew ? "+ " : "";
                  return `<span class="stage-sup-pill ${pillCls}" data-gem-tip="${esc(sn)}">${prefix}${esc(sn)}</span>`;
                })
                .join("")}</div>`
            : `<div style="font-size:11px;color:var(--muted)">Unlinked / standalone</div>`;
          return `<div class="stage-skill-card ${isMain ? "is-main" : ""} ${isWs2 ? "is-ws2" : ""}">
            <div class="stage-sk-top">
              <span class="stage-sk-name">${esc(grpDisplayName)}${roleBadge}</span>
              <span class="stage-sk-lvl mono">Lv ${grp.level || 1}${grp.quality ? ` · ${grp.quality}%Q` : ""}</span>
            </div>
            ${supsHtml}
          </div>`;
        })
        .join("")}</div>`
    : `<div style="font-size:12px;color:var(--muted)">Main: <strong>${esc(stg.skill)}</strong> — ${(stg.supports || []).map(esc).join(" + ") || "No supports"}</div>`;

  return `
    <div class="stage-skills-box">
      <div class="stage-skills-hdr">
        <span>Stage ${stg.stage} Skills, Supports &amp; Upgrade Order (${groups.length || 1} Skill Group${(groups.length || 1) === 1 ? "" : "s"})</span>
        ${upgChips.length ? `<div class="stage-upgrade-list">${upgChips.join("")}</div>` : ""}
        ${prev ? `<small>Green highlights changes since Stage ${prev.stage}</small>` : ""}
      </div>
      ${stg.playTip ? `<div class="stage-play-tip"><strong>How to Trigger &amp; Play:</strong> ${esc(stg.playTip)}</div>` : ""}
      ${stg.bossTip ? `<div class="stage-play-tip"><strong>Boss rotation</strong> ${esc(stg.bossTip)}</div>` : ""}
      ${stg.assumptions ? `<div class="stage-play-tip"><strong>Assumptions</strong> ${esc(stg.assumptions)}</div>` : ""}
      ${skillCardsHtml}
    </div>
  `;
}

function lookupNodeUnlockStage(nodeId, node, resolved) {
  const exp = state.activeExport;
  if (!exp || !Array.isArray(exp.levelingStages) || !nodeId) return "";
  const nidNum = Number(nodeId);
  for (const stg of exp.levelingStages) {
    if (!node.a && Array.isArray(stg.nodes) && stg.nodes.includes(nidNum)) {
      return `Allocated in Stage ${stg.stage} · Lv ${stg.level} (${stg.label})`;
    }
    if (node.a && resolved && resolved.name && Array.isArray(stg.ascNotables)) {
      const baseName = resolved.name.split(" (")[0];
      if (stg.ascNotables.includes(resolved.name) || stg.ascNotables.includes(baseName)) {
        return `Unlocked in Stage ${stg.stage} · Lv ${stg.level} (${stg.label})`;
      }
    }
  }
  return "";
}

function renderTreeTooltip(tooltipId, info, clientX, clientY) {
  const tip = document.getElementById(tooltipId);
  if (!info) {
    tip.hidden = true;
    return;
  }
  const { id, node, resolved, status } = info;
  const typeLabel =
    node.t === "k" ? "Keystone" : node.t === "n" ? (node.a ? "Ascendancy Notable" : "Notable") : node.t === "j" ? "Jewel Socket" : node.t === "c" ? "Class Start" : node.t === "a" ? "Ascendancy Start" : "Passive";
  const stageHint = tooltipId === "treeNodeTooltip" && status && status !== "Unallocated"
    ? lookupNodeUnlockStage(id, node, resolved)
    : "";
  const activeExp = tooltipId === "treeNodeTooltip" && status && status !== "Unallocated"
    ? (state.activeExport || (state.activeBuildId ? state.exportsCache.get(state.activeBuildId) : null))
    : null;
  const impHtml = activeExp && activeExp.nodeImpacts
    ? formatNodeImpactPillsHtml(activeExp.nodeImpacts[String(id)], false)
    : "";
  tip.innerHTML = `
    <div class="tnt-title">${esc(resolved.name || typeLabel)}</div>
    <div class="tnt-meta">${esc(typeLabel)} · ${esc(status)}</div>
    ${impHtml}
    ${stageHint ? `<div class="tnt-stage" style="font-size:11px;color:var(--gold-bright);margin-top:3px">${esc(stageHint)}</div>` : ""}
    ${resolved.stats && resolved.stats.length ? `<ul class="tnt-stats">${resolved.stats.map((s) => `<li>${esc(s)}</li>`).join("")}</ul>` : ""}
  `;
  const parentRect = tip.parentElement.getBoundingClientRect();
  let left = clientX - parentRect.left + 16;
  let top = clientY - parentRect.top + 16;
  if (left + 290 > parentRect.width) left = Math.max(8, clientX - parentRect.left - 300);
  if (top + 180 > parentRect.height) top = Math.max(8, parentRect.height - 190);
  tip.style.left = `${left}px`;
  tip.style.top = `${top}px`;
  tip.hidden = false;
}

function isSameGearItem(a, b) {
  if (!a || !b) return false;
  if ((a.name || "") !== (b.name || "") || (a.base || "") !== (b.base || "")) return false;
  const ma = a.mods || [];
  const mb = b.mods || [];
  if (ma.length !== mb.length) return false;
  for (let i = 0; i < ma.length; i++) {
    if (ma[i] !== mb[i]) return false;
  }
  return true;
}

function filterVisibleGearSlots(rawSlots, allowDistinctSwaps) {
  const list = rawSlots || [];
  const w1 = list.find((x) => x.slot === "Weapon 1");
  const w2 = list.find((x) => x.slot === "Weapon 2");
  return list.filter((it) => {
    if (it.slot === "Weapon 1 Swap") {
      return Boolean(allowDistinctSwaps && !isSameGearItem(it, w1));
    }
    if (it.slot === "Weapon 2 Swap") {
      return Boolean(allowDistinctSwaps && !isSameGearItem(it, w2));
    }
    return true;
  });
}

function renderInspectorBottom(b, exp) {
  b = routeBuild(b, exp);
  if (state.inspectorTab === "overview" || state.inspectorTab === "skills") return;
  const wrap = document.getElementById("inspBottomContent");
  const savedRec = state.savedMap.get(b.id);
  const checkedGear = !state.activePreferSaved && hasUpdate(savedRec)
    ? matchingGearChecks(savedRec, exp)
    : savedRec?.checkedGear || {};

  if (state.inspectorTab === "leveling") {
    const stages = exp.levelingStages || [];
    const activeIdx = Math.min(Math.max(0, state.activeLevelingStageIdx || 0), Math.max(0, stages.length - 1));
    state.activeLevelingStageIdx = activeIdx;
    const activeStage = stages[activeIdx] || null;
    const isFinalStage = activeIdx === stages.length - 1;
    const vRec = getActiveVariantRecord(b, exp, state.activeVariant);
    const curPsRaw = (state.activeVariant || "softcore") === "balanced" ? "softcore" : (state.activeVariant || "softcore");
    const curPsLabel = curPsRaw === "hardcore" ? "Hardcore" : "Softcore";
    const hasDedicatedVariantGear = Boolean(isFinalStage && Array.isArray(vRec?.gearSlots) && vRec.gearSlots.length);
    const hasDedicatedVariantTree = Boolean(vRec && Array.isArray(vRec.stageTrees) && vRec.stageTrees.length === stages.length);
    const effWs1 = (isFinalStage && Array.isArray(vRec?.ws1Nodes)) ? vRec.ws1Nodes : (b.ws1Nodes || []);
    const effWs2 = (isFinalStage && Array.isArray(vRec?.ws2Nodes)) ? vRec.ws2Nodes : (b.ws2Nodes || []);
    const hasWeaponSwap = Boolean(effWs2.length || b.clearSkill);
    const rawStageGear = hasDedicatedVariantGear
      ? vRec.gearSlots
      : ((activeStage && activeStage.gearSlots) || (isFinalStage ? (exp.gearSlots || []) : []));
    const stageGear = filterVisibleGearSlots(rawStageGear, hasWeaponSwap && isFinalStage);
    const hasDistinctSwapItem = stageGear.some((it) => it.slot === "Weapon 1 Swap" || it.slot === "Weapon 2 Swap");
    const stageCapNote = activeStage
      ? (isFinalStage
          ? (hasDedicatedVariantGear
              ? `Endgame BiS · Dedicated ${curPsLabel} Gear`
              : `Endgame BiS · ${curPsRaw === "hardcore" ? "Shared SC/HC Gear" : "Full Gear + Uniques"}`)
          : `Req Level ≤ ${activeStage.level} · Shared SC/HC Gear${curPsRaw === "hardcore" && hasDedicatedVariantTree ? " · HC Tree Path" : ""}`)
      : "";
    const isSlotChecked = (slot) =>
      Boolean(checkedGear[`s${activeStage.stage}:${slot}`] || (isFinalStage && checkedGear[`endgame:${slot}`]));
    const stageCheckedCnt = activeStage
      ? stageGear.filter((it) => isSlotChecked(it.slot)).length
      : 0;
    const activeStagePobCode = isFinalStage && vRec?.pobCode ? vRec.pobCode : (activeStage?.pobCode || "");
    const wsHint = hasDistinctSwapItem
      ? "Swap weapon slots included below with PoE2 Trade links"
      : "Lock your main weapon/offhand across Weapon Sets I & II in inventory (no extra swap weapon needed)";
    const ws1Hdr = (isFinalStage && vRec?.ws1Label) || b.ws1Label || "Weapon Set 1 (Main DPS)";
    const ws2Hdr = (isFinalStage && vRec?.ws2Label) || b.ws2Label || (b.clearSkill ? "Weapon Set 2 (Clear)" : "Weapon Set 2 (Swap)");
    const ws2SkillsList = (isFinalStage && Array.isArray(vRec?.ws2Skills) && vRec.ws2Skills.length)
      ? vRec.ws2Skills
      : (b.ws2Skills && b.ws2Skills.length ? b.ws2Skills : []);
    const ws2SkillsTxt = ws2SkillsList.length ? ws2SkillsList.join(" + ") : (b.clearSkill || "Weapon Set 2");
    const wsBannerHtml = hasWeaponSwap && isFinalStage
      ? `<div class="ws-swap-banner">
          <span><strong style="color:#fb7185">${esc(ws1Hdr)}:</strong> ${esc(b.mainSkill)}${effWs1.length ? ` (${effWs1.length} pts)` : ""} &nbsp;·&nbsp; <strong style="color:var(--cyan)">${esc(ws2Hdr)}:</strong> ${esc(ws2SkillsTxt)}${effWs2.length ? ` (${effWs2.length} pts)` : ""}</span>
          <span style="font-size:11px;color:var(--muted)">${esc(wsHint)}</span>
        </div>`
      : "";

    const curveCardInLvl = renderPowerCurveHtml(b, exp, activeIdx, true);
    const bcAct = activeStage && activeStage.bossCheck ? activeStage.bossCheck : null;
    const wcAct = activeStage && activeStage.waystoneCheck ? activeStage.waystoneCheck : null;
    const bossCheckBannerHtml = bcAct
      ? `<div class="stage-boss-check-bar">
          <span class="sbc-lead"><strong>${esc(bcAct.boss)}</strong> <small class="mono">(Area Lv ${bcAct.areaLvl})</small></span>
          <span>Pace: <strong class="${bcAct.pass60 ? "text-green" : bcAct.pass100 ? "text-gold" : "text-warn"}">${Number(bcAct.paceMult || 0).toFixed(2)}×</strong> <small class="mono">(${fmtCompact(bcAct.dps)} vs ${fmtCompact(bcAct.reqDps70 || bcAct.reqDps60 || bcAct.reqDps100)} req · ${bcAct.pass60 ? "Clears @ 60% busy" : bcAct.pass100 ? "Clears @ 100% contact" : "Slow carry"})</small></span>
          ${bcAct.worstSkill && bcAct.worstMit != null ? `<span>·</span><span>Worst Slam: <strong>${esc(bcAct.worstSkill)}</strong> <small class="mono">(${fmtCompact(bcAct.worstMit)} dmg · <strong class="${bcAct.survivesAllSampled === false ? "text-warn" : Number(bcAct.worstPoolPct) >= 80 ? "text-gold" : "text-cyan"}">${bcAct.survivesAllSampled === false ? "1-Shot Risk" : `${Number(bcAct.worstPoolPct || 0).toFixed(0)}% pool`}</strong>)</small></span>` : ""}
          ${Array.isArray(bcAct.unknownForms) && bcAct.unknownForms.length ? `<span class="sbc-unk" title="Missing extracted attack profiles on: ${esc(bcAct.unknownForms.join(", "))}">* partial slam coverage</span>` : ""}
          <span class="pc-prov-pill" title="Offline Steam ${esc(bcAct.steamBuild || "27379638")} boss check (separate from build ranking scores)">Provisional</span>
        </div>`
      : "";
    const waystoneCheckBannerHtml = wcAct
      ? `<div class="stage-boss-check-bar">
          <span class="sbc-lead"><strong>${esc(wcAct.label)}</strong> <small class="mono">(Lv ${wcAct.areaLvl} · Acc ${wcAct.accuracyBase})</small></span>
          <span>Route Pace: <strong class="text-green">${Number(wcAct.objectiveSec || 0).toFixed(0)}s</strong> <small class="mono">(${Number(wcAct.completedMapsPerHour || 0).toFixed(1)} raw maps/hr${wcAct.juicedSlowdownPct != null ? ` · +${Number(wcAct.juicedSlowdownPct).toFixed(0)}% vs T15` : ""}${wcAct.cleanupAfterBoss ? " · incl. post-boss rare" : ""})</small></span>
          ${wcAct.worstBoss && wcAct.worstMit != null ? `<span>·</span><span>Map Boss Slam: <strong>${esc(wcAct.worstBoss)}</strong> <small class="mono">(${esc(wcAct.worstSkill)} · ${fmtCompact(wcAct.worstMit)} dmg · <strong class="${wcAct.survivesAllSampled === false ? "text-warn" : Number(wcAct.worstPoolPct) >= 80 ? "text-gold" : "text-cyan"}">${wcAct.survivesAllSampled === false ? "1-Shot Risk" : `${Number(wcAct.worstPoolPct || 0).toFixed(0)}% pool`}</strong>)</small></span>` : ""}
          <span class="pc-prov-pill" title="Offline Steam ${esc(wcAct.steamBuild || "27379638")} synthetic Waystone route check (separate from build ranking scores)">Provisional</span>
        </div>`
      : "";
    const stageMetricsHtml = activeStage && activeStage.pobDps != null
      ? `<div class="stage-pob-metrics">
          <span>PoB2 DPS: <strong class="text-green">${fmtCompact(activeStage.pobDps)}</strong></span>
          <span>·</span>
          <span>PoB2 EHP: <strong class="text-cyan">${fmtCompact(activeStage.pobEhp)}</strong></span>
          ${activeStage.overallPar != null ? `<span>·</span><span>Curve: <strong class="text-gold">${Number(activeStage.overallPar).toFixed(2)}× Par</strong></span>` : ""}
          ${activeStage.benchmarkLabel ? `<span>·</span><span style="color:var(--muted)">Benchmark: ${esc(activeStage.benchmarkLabel)}</span>` : ""}
          ${activeStage.bossKillPct != null ? `<span>·</span><span>Boss Kill: <strong>${Number(activeStage.bossKillPct).toFixed(0)}%</strong> · Map Surv: <strong>${Number(activeStage.mapSurvivalPct || 0).toFixed(0)}%</strong></span>` : ""}
          ${activeStage.curveNote ? `<span class="pc-spike-chip">${esc(activeStage.curveNote)}</span>` : ""}
        </div>
        ${bossCheckBannerHtml}
        ${waystoneCheckBannerHtml}
        ${activeStage.ciDeferredNote ? `<div class="stage-play-tip" style="margin-bottom:8px;border-color:rgba(56,189,248,0.4)"><strong style="color:#38bdf8">CI Transition Note:</strong> ${esc(activeStage.ciDeferredNote)}</div>` : ""}
        ${activeStage.gateNote ? `<div class="stage-play-tip" style="margin-bottom:8px;border-color:rgba(245,158,11,0.45)"><strong style="color:#fbbf24">Budget Scaling Note:</strong> ${esc(activeStage.gateNote)}</div>` : ""}`
      : "";

    wrap.innerHTML = `
      ${curveCardInLvl ? `<div class="power-curve-card in-leveling">${curveCardInLvl}</div>` : ""}
      <details class="stage-comparison">
        <summary>Compare all ${stages.length} progression &amp; budget stages</summary>
        <div style="overflow-x:auto">
        <table class="leveling-table">
          <thead>
            <tr>
              <th>Stage</th>
              <th>Lv</th>
              <th>Milestone</th>
              <th class="num">PoB2 DPS / EHP</th>
              <th>Active Skill &amp; Supports</th>
              <th>Spirit</th>
              <th>Passives and respecs</th>
              <th>Stage Gear &amp; Export</th>
            </tr>
          </thead>
          <tbody>
            ${stages
              .map((s, idx) => {
                const gCnt = (s.gearSlots || []).filter((x) => x.tradeSlug).length;
                return `<tr class="${idx === activeIdx ? "stage-row-active" : ""}">
                  <td class="mono"><strong>${s.stage}</strong></td>
                  <td class="mono">Lv ${s.level}</td>
                  <td>
                    <strong>${esc(s.label)}</strong>
                    ${s.overallPar != null ? `<div class="mono" style="font-size:11px;color:var(--gold-bright)">${Number(s.overallPar).toFixed(2)}× Par${s.curveNote ? ` · ${esc(s.curveNote)}` : ""}</div>` : ""}
                  </td>
                  <td class="num mono">
                    ${s.pobDps != null ? `<span class="text-green">${fmtCompact(s.pobDps)}</span> / <span class="text-cyan">${fmtCompact(s.pobEhp)}</span>` : "—"}
                  </td>
                  <td>
                    <strong>${esc(s.skill)}</strong> <small class="mono text-gold" title="${s.uncutTier > 0 ? `Unlocked with a Level ${s.uncutTier} Uncut Skill Gem in PoE2` : esc(s.unlockLabel && s.unlockLabel !== "Innate" ? `Unlocked via ${s.unlockLabel}` : "Innate / weapon-granted skill (no Uncut Gem required)")}">(${esc(s.unlockLabel || (s.uncutTier > 0 ? `Uncut Lv ${s.uncutTier}` : "Innate"))})</small>
                    ${s.skillGroups && s.skillGroups[0] && s.skillGroups[0].level ? `<small class="mono" style="color:var(--muted);margin-left:4px">Gem Lv ${s.skillGroups[0].level} · ${(s.supports || []).length + 1}L</small>` : ""}
                    ${s.pivotedFrom ? `<span class="pivot-pill">Pivot from ${esc(s.pivotedFrom)}</span>` : ""}
                    <div style="color:var(--text-soft);font-size:11.5px;margin-top:2px">${(s.supports || []).map(esc).join(" + ") || "—"}</div>
                  </td>
                  <td style="font-size:11.5px;color:var(--cyan)">${(s.spiritGems || []).map(esc).join(", ") || "—"}</td>
                  <td class="mono">${s.passiveCount} pts <small style="color:var(--green)">(+${s.newNodesCount})</small> · ${s.ascPoints} asc<br><small>${respecText(s)}</small></td>
                  <td>
                    <div style="display:flex;gap:5px;flex-wrap:wrap">
                      <button type="button" class="btn btn-sm ${idx === activeIdx ? "btn-gold" : ""}" data-select-stage="${idx}">Gear (${gCnt})</button>
                      ${s.pobCode ? `<button type="button" class="btn btn-sm" data-copy-stage-pob="${idx}" title="Copy Stage ${s.stage} PoB2 share code">PoB2</button>` : ""}
                      <button type="button" class="btn btn-sm" data-dl-stage="${idx}">.build</button>
                    </div>
                  </td>
                </tr>`;
              })
              .join("")}
          </tbody>
        </table>
        </div>
      </details>
      ${
        activeStage
          ? `<div class="stage-gear-drawer" id="stageGearDrawer">
              <div class="stage-gear-hdr">
                <div class="stage-gear-title">
                  <span>Stage ${activeStage.stage} · ${esc(activeStage.label)}</span>
                  <span class="stage-lvl-badge">${esc(stageCapNote)}</span>
                  ${stageGear.length ? `<span class="stage-lvl-badge" style="color:var(--green);border-color:rgba(61,220,151,0.4);background:rgba(61,220,151,0.12)">${stageCheckedCnt}/${stageGear.length} Equipped</span>` : ""}
                </div>
                <div style="display:flex;gap:6px;flex-wrap:wrap">
                  ${activeStagePobCode ? `<button type="button" class="btn btn-sm btn-gold" data-copy-stage-pob="${activeIdx}">Copy Stage PoB</button>` : ""}
                  <button type="button" class="btn btn-sm" data-dl-stage="${activeIdx}">Download stage ${activeStage.stage} (.build)</button>
                </div>
              </div>
              ${stageMetricsHtml}
              ${renderStageSkillsHtml(b, stages, activeIdx)}
              ${wsBannerHtml}
              ${
                stageGear.length
                  ? `<div class="gear-grid">${stageGear
                      .map((it) => {
                        const key = `s${activeStage.stage}:${it.slot}`;
                        return gearCardHtml(it, key, isSlotChecked(it.slot));
                      })
                      .join("")}</div>`
                  : `<div style="color:var(--muted);font-size:12px">No gear slots exported for this stage.</div>`
              }
            </div>`
          : ""
      }`;
  } else {
    const stageCtx = resolveInspectorStageMode(exp, state.treeStageIdx);
    const stageHasCode = (exp.routeVariant || stageCtx.mode !== "endgame") && Boolean(stageCtx.stg?.pobCode);
    const code = resolveExportPobCode(b.id, exp);
    const curPsLbl = (state.activeVariant || "softcore") === "hardcore" ? "Hardcore" : "Softcore";
    const varLbl = stageHasCode
      ? `${stageCtx.stg.label} (Lv ${stageCtx.stg.level})`
      : `${curPsLbl} Endgame BiS`;
    wrap.innerHTML = code
      ? `<textarea class="pob-code-area" readonly onclick="this.select()">${esc(code)}</textarea>
         <div class="insp-subtitle">Showing <strong>${esc(varLbl)}</strong> PoB2 code. Use Copy PoB to paste into Path of Building 2, or switch Playstyle &amp; Stage above.</div>`
      : `<div style="padding:12px;color:var(--muted)">No PoB2 code is available for this stage.</div>`;
  }
}

// ---------------------------------------------------------------------------
// Side-by-Side Build Comparator
// ---------------------------------------------------------------------------

function togglePin(buildId) {
  const idx = state.pinnedIds.indexOf(buildId);
  if (idx >= 0) {
    state.pinnedIds.splice(idx, 1);
  } else {
    if (state.pinnedIds.length >= 2) state.pinnedIds.shift();
    state.pinnedIds.push(buildId);
    const b = resolveBuild(buildId);
    if (b) showToast(`Pinned ${b.ascendancy} ${b.mainSkill} (${state.pinnedIds.length}/2)`);
  }
  updatePinnedUi();
  renderBuildsList(getViewRows(false));
  if (state.activeBuildId === buildId) {
    document.getElementById("btnInspPin").textContent = state.pinnedIds.includes(buildId) ? "Pinned ✓" : "Compare";
  }
}

function openComparator() {
  // Auto-seed from top 2 builds in view if user opens comparator with < 2 pins
  const rows = getViewRows(false);
  if (state.pinnedIds.length === 0 && rows.length >= 2) {
    state.pinnedIds = [rows[0].id, rows[1].id];
  } else if (state.pinnedIds.length === 1 && rows.length >= 2) {
    const other = rows.find((r) => r.id !== state.pinnedIds[0]);
    if (other) state.pinnedIds.push(other.id);
  }
  updatePinnedUi();
  if (state.pinnedIds.length < 2) {
    showToast("Pin 2 builds to compare side-by-side!");
    return;
  }

  const bA = resolveBuild(state.pinnedIds[0]);
  const bB = resolveBuild(state.pinnedIds[1]);
  if (!bA || !bB) return;

  const setA = new Set([...(bA.mainNodes || []), ...(bA.ascNodes || []), ...(bA.ws1Nodes || []), ...(bA.ws2Nodes || [])]);
  const setB = new Set([...(bB.mainNodes || []), ...(bB.ascNodes || []), ...(bB.ws1Nodes || []), ...(bB.ws2Nodes || [])]);
  let sharedCnt = 0;
  for (const n of setA) if (setB.has(n)) sharedCnt++;
  const onlyA = setA.size - sharedCnt;
  const onlyB = setB.size - sharedCnt;
  const unionCnt = sharedCnt + onlyA + onlyB;
  const jaccard = unionCnt > 0 ? Math.round((sharedCnt / unionCnt) * 100) : 0;

  const metrics = [
    ["Fitness Score", bA.fitness, bB.fitness, (v) => v.toFixed(1), true],
    ["Effective DPS", bA.dps, bB.dps, fmtCompact, true],
    ["Total EHP", bA.ehp, bB.ehp, fmtCompact, true],
    ["Boss Kill Rate", bA.bossKillPct, bB.bossKillPct, (v) => `${v.toFixed(0)}%`, true],
    ["Pinnacle TTK", bA.bossTtk, bB.bossTtk, (v) => `${v.toFixed(1)}s`, false],
    ["T15 Maps / hr", bA.mapsPerHour, bB.mapsPerHour, (v) => `${v.toFixed(1)}`, true],
    ["Mana Uptime", bA.manaPct, bB.manaPct, (v) => `${v.toFixed(0)}%`, true],
    ["Deflect Chance", bA.deflectPct, bB.deflectPct, (v) => `${v.toFixed(0)}%`, true],
    ["Phys Max Hit", bA.physMaxHit, bB.physMaxHit, fmtCompact, true],
    ["Ele Max Hit", bA.eleMaxHit, bB.eleMaxHit, fmtCompact, true],
    ["Est. gear cost", bA.divines, bB.divines, (v) => `${v} Div`, false],
  ];

  const rowsHtml = metrics
    .map(([lbl, va, vb, fmt, highWin]) => {
      const hasBoth = va !== null && vb !== null && va !== undefined && vb !== undefined;
      const aWin = hasBoth && (highWin ? va > vb : va < vb);
      const bWin = hasBoth && (highWin ? vb > va : vb < va);
      return `<tr>
        <td>${esc(lbl)}</td>
        <td class="num ${aWin ? "cmp-win" : ""}">${va !== null && va !== undefined ? fmt(va) : "—"}</td>
        <td class="num ${bWin ? "cmp-win" : ""}">${vb !== null && vb !== undefined ? fmt(vb) : "—"}</td>
      </tr>`;
    })
    .join("");

  // A matcher pick or pin may come from a different budget or playstyle.
  const available = new Map(rows.map((build) => [build.id, build]));
  for (const { build } of state.savedMap.values()) {
    if (build && !available.has(build.id)) available.set(build.id, build);
  }
  for (const build of [bA, bB]) available.set(build.id, build);
  const allViewBuilds = Array.from(available.values());
  const buildOptions = (selectedId) =>
    allViewBuilds
      .map((item) => {
        const tag = item.isImportedPob ? "PoB2 Import" : item.budgetTier;
        return `<option value="${esc(item.id)}" ${item.id === selectedId ? "selected" : ""}>${esc(item.ascendancy)} — ${esc(item.mainSkill)} (${esc(tag)}, ${fmtCompact(item.dps)} DPS)</option>`;
      })
      .join("");

  const renderSlotSkills = (b) =>
    (b.skillGroups || [])
      .slice(0, 4)
      .map((grp) => `<div style="margin-bottom:5px"><small style="color:var(--muted)">${esc(grp.label)}:</small> ${grp.gems.map((g, gi) => gemChipHtml(g, gi === 0, null, gi === 0)).join(" ")}</div>`)
      .join("");

  const body = document.getElementById("compareBody");
  body.innerHTML = `
    <div class="cmp-header-cards">
      <div class="cmp-build-banner a">
        <div class="sub-hdr" style="color:#fb923c">Build A (Ember Orange) · ${esc(bA.budgetTier)}</div>
        <select class="cmp-select" data-cmp-slot="0" aria-label="Select Build A">${buildOptions(bA.id)}</select>
        <div style="font-size:12px;color:var(--text-soft);margin-top:6px">Keystones: ${(bA.keystones || []).join(", ") || "None"} · Uniques: ${(bA.uniques || []).map((u) => u.name).join(", ") || "Rares"}</div>
      </div>
      <div class="cmp-build-banner b">
        <div class="sub-hdr" style="color:#38bdf8">Build B (Arcane Cyan) · ${esc(bB.budgetTier)}</div>
        <select class="cmp-select" data-cmp-slot="1" aria-label="Select Build B">${buildOptions(bB.id)}</select>
        <div style="font-size:12px;color:var(--text-soft);margin-top:6px">Keystones: ${(bB.keystones || []).join(", ") || "None"} · Uniques: ${(bB.uniques || []).map((u) => u.name).join(", ") || "Rares"}</div>
      </div>
    </div>

    <div class="cmp-grid">
      <div class="sub-panel">
        <div class="sub-hdr">Overlaid Performance &amp; Stat Delta</div>
        <div style="text-align:center;margin-bottom:10px;">
          ${buildRadarSvg(bA.radar, bB.radar, `${bA.ascendancy} ${bA.mainSkill}`, `${bB.ascendancy} ${bB.mainSkill}`)}
        </div>
        <table class="cmp-table">
          <thead><tr><th>Metric</th><th class="num">Build A</th><th class="num">Build B</th></tr></thead>
          <tbody>${rowsHtml}</tbody>
        </table>
      </div>

      <div class="tree-card">
        <div class="sub-hdr">
          <span>Overlaid Passive Constellation Diff</span>
          <span class="mono" style="color:var(--text-soft);text-transform:none">${sharedCnt} shared (${jaccard}%) · ${onlyA} only A · ${onlyB} only B</span>
        </div>
        <div class="tree-canvas-wrap">
          <canvas id="compareTreeCanvas"></canvas>
          <div class="tree-node-tooltip" id="cmpNodeTooltip" hidden></div>
        </div>
        <div class="tree-legend">
          <span><i class="dot-lg" style="background:#fef08a"></i> Shared Path (${sharedCnt})</span>
          <span><i class="dot-lg" style="background:#f97316"></i> Only Build A (${onlyA})</span>
          <span><i class="dot-lg" style="background:#38bdf8"></i> Only Build B (${onlyB})</span>
        </div>
      </div>
    </div>

    <div class="cmp-header-cards">
      <div class="sub-panel">
        <div class="sub-hdr" style="color:#fb923c">${esc(bA.ascendancy)} — Skill Links &amp; Ascendancy</div>
        ${renderSlotSkills(bA)}
        <div style="font-size:11.5px;color:var(--gold-bright);margin-top:6px">Anoint: ${esc(bA.anoint || "None")}</div>
      </div>
      <div class="sub-panel">
        <div class="sub-hdr" style="color:#38bdf8">${esc(bB.ascendancy)} — Skill Links &amp; Ascendancy</div>
        ${renderSlotSkills(bB)}
        <div style="font-size:11.5px;color:var(--gold-bright);margin-top:6px">Anoint: ${esc(bB.anoint || "None")}</div>
      </div>
    </div>
  `;

  renderBuildsList(rows);
  openModal("compareModal");
  if (compareTree) compareTree.destroy();
  compareTree = new PassiveTreeCanvas(document.getElementById("compareTreeCanvas"), state.topo, {
    onHoverNode: (info, cx, cy) => renderTreeTooltip("cmpNodeTooltip", info, cx, cy),
  });
  compareTree.setComparison(bA, bB);
}

// ---------------------------------------------------------------------------
// Find My Build 3-Click Matcher
// ---------------------------------------------------------------------------

function scoreMatcherCandidates() {
  const { style, tier, flavor } = state.matcher;
  const is1b = style === "one_button";
  const ps = is1b ? "softcore" : (style === "balanced" ? "softcore" : style);
  const viewKey = `${tier}__${ps}__${is1b ? "1b" : "all"}`;
  const view = state.index.views[viewKey] || state.index.views[`${tier}__balanced__${is1b ? "1b" : "all"}`] || getCurrentViewMeta();
  if (!view) return [];

  let pool = view.entries
    .map((e) => {
      const bRaw = state.index.builds[e.id];
      if (!bRaw) return null;
      const b = applyActiveLensToBuild(bRaw, tier, ps);
      return { ...b, viewScore: e.viewScore };
    })
    .filter(Boolean);

  if (flavor !== "any") {
    const classNames = new Set((state.topo.classes || []).map((c) => c.name));
    if (classNames.has(flavor)) {
      const sub = pool.filter((b) => b.className === flavor);
      if (sub.length) pool = sub;
    } else {
      const sub = pool.filter((b) => {
        const g = state.catalog.gems[b.mainSkill] || {};
        const tags = new Set(g.tags || []);
        if (flavor === "ranged") return ["Bow", "Crossbow"].includes(b.weaponType) || (tags.has("projectile") && tags.has("attack"));
        if (flavor === "melee") return ["Spear", "Quarterstaff", "Mace", "Talisman"].includes(b.weaponType) || tags.has("melee");
        if (flavor === "spell") return tags.has("spell") || tags.has("trigger");
        if (flavor === "minion") return tags.has("minion") || tags.has("totem");
        if (flavor === "dot") return ["chaos_dot", "poison", "bleed", "ignite"].includes(b.offenseProfile) || tags.has("chaos");
        return true;
      });
      if (sub.length) pool = sub;
    }
  }

  // Unique main skills for top 3 diversity
  const picks = [];
  const usedSkills = new Set();
  for (const b of pool.sort((a, c) => c.viewScore - a.viewScore)) {
    if (usedSkills.has(b.mainSkill)) continue;
    usedSkills.add(b.mainSkill);
    picks.push(b);
    if (picks.length >= 3) break;
  }
  return picks;
}

function renderMatcherModal() {
  const m = state.matcher;
  const styles = [
    ["softcore", "Softcore", "XP-safe T15 speed and boss burst"],
    ["hardcore", "Hardcore", "Zero-death survival first"],
    ["one_button", "One button", "Simple skill rotation"],
  ];
  const flavors = [
    ["any", "Any skill", "Best overall matches"],
    ["ranged", "Ranged", "Bows and crossbows"],
    ["melee", "Melee", "Close combat and slams"],
    ["spell", "Spells", "Cast or trigger spells"],
    ["minion", "Minions and totems", "Summon allies"],
    ["dot", "Chaos and ailments", "Poison, bleed, or ignite"],
  ];

  const picks = scoreMatcherCandidates();

  document.getElementById("matcherBody").innerHTML = `
    <div class="matcher-step">
      <h3>1. Choose Your Playstyle</h3>
      <div class="matcher-opts">
        ${styles.map(([k, title, sub]) => `<button type="button" class="matcher-opt ${m.style === k ? "active" : ""}" aria-pressed="${m.style === k}" data-m-style="${k}"><strong>${title}</strong><span>${sub}</span></button>`).join("")}
      </div>
    </div>
    <div class="matcher-step">
      <h3>2. Choose a Build Mode</h3>
      <div class="matcher-opts">
        ${buildModes().map(({ key, label, short, level }) => `<button type="button" class="matcher-opt ${m.tier === key ? "active" : ""}" aria-pressed="${m.tier === key}" data-m-tier="${esc(key)}">
          <strong>${esc(label)} · Lv ${esc(level)}</strong><span>${esc(short)}</span>
        </button>`).join("")}
      </div>
    </div>
    <div class="matcher-step">
      <h3>3. Choose a Skill Type</h3>
      <div class="matcher-opts cols-3">
        ${flavors.map(([k, title, sub]) => `<button type="button" class="matcher-opt ${m.flavor === k ? "active" : ""}" aria-pressed="${m.flavor === k}" data-m-flavor="${k}"><strong>${title}</strong><span>${sub}</span></button>`).join("")}
      </div>
    </div>

    <div class="sub-hdr" style="margin-top:6px">
      <span>Your best matches</span>
      ${picks.length >= 2 ? `<button type="button" class="btn btn-sm btn-compare" id="btnMatcherCmp">Compare #1 vs #2</button>` : ""}
    </div>
    <div class="matcher-results">
      ${picks
        .map((b, i) => {
          const reasons = [
            `${fmtCompact(b.dps)} DPS · ${b.bossKillPct.toFixed(0)}% Arbiter kill (${b.bossTtk.toFixed(1)}s)`,
            `${fmtCompact(b.ehp)} EHP · ${b.mapsPerHour.toFixed(1)} T15 maps/hr`,
            `${uniqueItemSummary(b)} · ${b.manaPct.toFixed(0)}% mana sustain`,
          ];
          const elem = getBuildElementMeta(b);
          const portraitSrc = ascendancyPortraitUrl(b.ascendancy, b.className);
          const col = classColor(b.className);
          return `<div class="match-card" style="--cls-color:${col}">
            <div style="display:flex;justify-content:space-between;align-items:center">
              <span class="rank-badge">#${i + 1} Match</span>
              <span class="mono text-gold">${b.viewScore.toFixed(1)} pts</span>
            </div>
            <div class="match-card-id">
              <div class="bc-portrait-wrap bc-portrait-sm">
                <img class="bc-portrait" src="${esc(portraitSrc)}" alt="${esc(b.ascendancy)}" width="48" height="48" loading="lazy" />
                <span class="bc-el-pip bc-el-pip-sm" style="color:${elem.color};border-color:${elem.border}">${elem.svg}</span>
              </div>
              <div style="min-width:0">
                <strong style="font-size:15px;display:block;line-height:1.25">${esc(b.mainSkill)}</strong>
                <div style="font-size:12px;color:${col};font-weight:600">${esc(b.ascendancy)} · ${esc(shortWeaponLabel(b.weaponType))}</div>
              </div>
            </div>
            <ul class="match-reasons">${reasons.map((r) => `<li>${esc(r)}</li>`).join("")}</ul>
            <button type="button" class="btn btn-sm btn-gold" data-open-build="${esc(b.id)}">Inspect Build →</button>
          </div>`;
        })
        .join("")}
    </div>
  `;
}

// ---------------------------------------------------------------------------
// Retrain-Proof Saved Build Snapshots, Gear Checklists & PoB2 Importer
// ---------------------------------------------------------------------------

async function loadSavedSnapshotsIntoState() {
  const rows = await listSavedBuilds();
  state.savedMap = new Map(rows.map((r) => [r.savedId, r]));
  updateSavedCountUi();
}

function hasUpdate(rec) {
  return Boolean(rec && buildChanges(rec, state.index.builds[rec.savedId], state.exportsCache.get(rec.savedId)).length);
}

function needsExportCheck(rec) {
  return rec && !rec.build.isImportedPob && state.index.builds[rec.savedId] &&
    (!rec.sourceVersion || rec.sourceVersion !== state.manifest.generatedAt) &&
    !state.exportsCache.has(rec.savedId) && !hasUpdate(rec);
}

function refreshUpdateBanner() {
  const banner = document.getElementById("savedUpdateBanner");
  banner.hidden = !hasUpdate(state.savedMap.get(state.activeBuildId));
  document.getElementById("savedUpdateMessage").textContent = state.activePreferSaved
    ? "You’re viewing your saved version."
    : "You’re viewing the latest version. Your saved build is unchanged.";
}

// Load older exports only when the player opens Saved, never at site startup.
async function checkSavedCards() {
  const list = document.getElementById("savedBuildsList");
  for (const button of list.querySelectorAll("[data-refresh-saved]")) {
    if (!button.isConnected || !list.closest(".open")) return;
    const id = button.dataset.refreshSaved;
    if (!needsExportCheck(state.savedMap.get(id))) continue;
    try {
      await loadLiveExport(id);
      if (!button.isConnected || !hasUpdate(state.savedMap.get(id))) continue;
      const pill = button.closest(".saved-card").querySelector(".saved-pill");
      pill.className = "saved-pill update";
      pill.textContent = "Update available";
      button.hidden = false;
    } catch {
      // Don't block the rest of the library when one export is unavailable.
    }
  }
}

async function reviewSavedUpdate(id) {
  const rec = state.savedMap.get(id);
  if (!hasUpdate(rec)) return;
  const dialog = document.getElementById("updateDialog");
  const accept = document.getElementById("btnAcceptUpdate");
  const error = document.getElementById("updateError");
  const live = state.index.builds[id];
  const old = rec.build;
  dialog.dataset.buildId = id;
  accept.disabled = true;
  error.hidden = true;
  document.getElementById("updateBuildName").textContent = `${old.mainSkill} · ${old.ascendancy}`;
  document.getElementById("updateStats").innerHTML = `<table aria-label="Build comparison">
    <thead><tr><th>Stat</th><th>Saved</th><th>Latest</th></tr></thead>
    <tbody>${[["DPS", "dps"], ["EHP", "ehp"]].map(([label, key]) =>
      `<tr><th scope="row">${label}</th><td>${fmtCompact(old[key])}</td><td>${fmtCompact(live[key])}</td></tr>`).join("")}</tbody>
  </table>`;
  const changes = document.getElementById("updateChanges");
  const progress = document.getElementById("updateProgress");
  changes.textContent = "Checking the latest build…";
  progress.textContent = "";
  dialog.showModal();
  try {
    // A cached saved export must never masquerade as a successful update.
    const exp = await loadLiveExport(id);
    if (!dialog.open || dialog.dataset.buildId !== id) return;
    const labels = buildChanges(rec, live, exp);
    changes.textContent = `Changes to ${labels.join(" · ")}`;
    const reset = Object.keys(rec.checkedGear).length - Object.keys(matchingGearChecks(rec, exp)).length;
    progress.textContent = "This replaces your saved version. Your note, leveling progress and matching gear checks carry over." +
      (reset ? ` ${reset} changed or removed ${reset === 1 ? "item will" : "items will"} be unchecked.` : "");
    accept.disabled = false;
  } catch {
    changes.textContent = "Couldn’t load the latest version. Your saved build is unchanged.";
  }
}

async function acceptSavedUpdate() {
  const dialog = document.getElementById("updateDialog");
  const id = dialog.dataset.buildId;
  const rec = state.savedMap.get(id);
  const exp = state.exportsCache.get(id);
  if (!hasUpdate(rec) || !exp) return;
  const accept = document.getElementById("btnAcceptUpdate");
  const keep = document.getElementById("btnKeepSaved");
  accept.disabled = keep.disabled = true;
  try {
    const updated = await putSavedBuild({
      ...rec, build: state.index.builds[id], exportData: exp,
      sourceVersion: state.manifest.generatedAt, savedAt: new Date().toISOString(),
      treeVersion: state.manifest.treeVersion,
      activeStageIdx: Math.min(rec.activeStageIdx, Math.max(0, exp.levelingStages.length - 1)),
      checkedGear: matchingGearChecks(rec, exp),
    });
    state.savedMap.set(id, updated);
  } catch {
    const error = document.getElementById("updateError");
    error.textContent = "Couldn’t save the update. Your previous version is unchanged.";
    error.hidden = false;
    return;
  } finally {
    accept.disabled = keep.disabled = false;
  }
  dialog.close();
  if (document.getElementById("savedModal").classList.contains("open")) renderSavedModal();
  if (document.getElementById("inspectorModal").classList.contains("open") && state.activeBuildId === id) {
    await openInspector(id, { preferSaved: true, tab: state.inspectorTab });
  }
  showToast("Saved build updated.");
}

async function saveFullBuildSnapshot(buildId, { silent = false } = {}) {
  const existing = state.savedMap.get(buildId);
  if (existing) return existing;
  const b = resolveBuild(buildId);
  if (!b) return null;
  const exp = await loadLiveExport(buildId);
  const rec = await putSavedBuild({
    savedId: buildId,
    savedAt: new Date().toISOString(),
    sourceVersion: state.manifest.generatedAt,
    treeVersion: (state.manifest && state.manifest.treeVersion) || "0_5",
    activeStageIdx: state.activeBuildId === buildId ? state.activeLevelingStageIdx : 0,
    build: b,
    exportData: exp,
  });
  state.savedMap.set(rec.savedId, rec);
  updateSavedCountUi();
  renderBuildsList(getViewRows(false));
  if (!silent) showToast(`Saved full snapshot: ${b.ascendancy} ${b.mainSkill}`);
  return rec;
}

async function toggleSaveBuild(buildId) {
  if (state.savedMap.has(buildId)) {
    const rec = state.savedMap.get(buildId);
    await deleteSavedBuild(buildId);
    state.savedMap.delete(buildId);
    refreshUpdateBanner();
    updateSavedCountUi();
    renderBuildsList(getViewRows(false));
    showToast(`Removed ${rec?.build?.mainSkill || "build"} from Saved Builds`);
  } else {
    try {
      await saveFullBuildSnapshot(buildId);
    } catch (err) {
      showToast(`Failed to save snapshot: ${err.message}`);
    }
  }
}

async function toggleGearCheck(checkKey) {
  if (!state.activeBuildId) return;
  let rec = state.savedMap.get(state.activeBuildId);
  if (!state.activePreferSaved && hasUpdate(rec)) {
    showToast("Update your saved version before tracking gear from this version.");
    reviewSavedUpdate(state.activeBuildId);
    return;
  }
  if (!rec) {
    rec = await saveFullBuildSnapshot(state.activeBuildId, { silent: true });
    if (!rec) return;
    showToast("Auto-saved build snapshot to track your gear checklist!");
  }
  const nextChecked = { ...(rec.checkedGear || {}) };
  if (nextChecked[checkKey]) delete nextChecked[checkKey];
  else nextChecked[checkKey] = true;
  const updated = await putSavedBuild({
    ...rec,
    activeStageIdx: state.activeLevelingStageIdx || 0,
    checkedGear: nextChecked,
  });
  state.savedMap.set(updated.savedId, updated);
  const b = resolveBuild(state.activeBuildId, state.activePreferSaved);
  const exp = await loadBuildExport(state.activeBuildId, state.activePreferSaved);
  if (b && exp) renderInspectorBottom(b, exp);
}

async function handleShareBuild(buildId) {
  const isLive = Boolean(state.index && state.index.builds && state.index.builds[buildId]);
  if (!isLive) {
    showToast("Saved/imported snapshot — use Export Backup (.json) in Saved Builds to share!");
    return;
  }
  const url = new URL(window.location.href);
  url.search = "";
  url.searchParams.set("build", buildId);
  if (state.activeBuildId === buildId) {
    const exp = state.activeExport;
    if (exp?.routes) url.searchParams.set("variant", exp.routeVariant || (state.activeVariant === "hardcore" ? "hardcore" : "softcore"));
    if (exp?.routeVariant || state.inspectorTab === "leveling" || state.treeStageIdx >= 0) {
      const idx = exp?.routeVariant ? selectedStageIndex(exp) : state.activeLevelingStageIdx;
      if (idx >= 0) url.searchParams.set("stage", String(idx + 1));
    }
  }
  await copyText(url.toString());
  showToast("Copied direct build link to clipboard!");
}

function renderSavedModal() {
  const listEl = document.getElementById("savedBuildsList");
  const records = Array.from(state.savedMap.values()).sort((a, b) =>
    String(b.savedAt || "").localeCompare(String(a.savedAt || ""))
  );
  updateSavedCountUi();

  if (!records.length) {
    listEl.innerHTML = `<div class="saved-empty">
      Select the bookmark on a build card or import a PoB2 code to save your first build.
    </div>`;
    return;
  }

  listEl.innerHTML = records
    .map((rec) => {
      const b = rec.build;
      const live = state.index && state.index.builds ? state.index.builds[rec.savedId] : null;
      const isImported = Boolean(b.isImportedPob);
      const isArchived = !isImported && !live;
      const liveDiffers = hasUpdate(rec);
      const pillClass = isImported ? "imported" : isArchived ? "archived" : liveDiffers ? "update" : "live";
      const pillText = isImported
        ? "PoB2 Import"
        : isArchived
          ? "Archived Snapshot · Preserved across retrain"
          : liveDiffers ? "Update available" : "Saved version";
      const savedDate = rec.savedAt ? new Date(rec.savedAt).toLocaleDateString() : "";
      const checkedCnt = Object.keys(rec.checkedGear || {}).length;
      const stageNum = (rec.activeStageIdx || 0) + 1;

      return `<div class="saved-card ${isArchived ? "archived" : isImported ? "imported" : ""}">
        <div class="saved-card-top">
          <div>
            <div class="saved-card-title">
              <span style="color:${classColor(b.className)}">${esc(b.ascendancy)}</span> — ${esc(b.customTitle || b.mainSkill)}
            </div>
            <div class="saved-card-meta">
              ${esc(b.className)} · Lv ${b.charLevel} · <strong class="text-green">${fmtCompact(b.dps)} DPS</strong> · <strong class="text-cyan">${fmtCompact(b.ehp)} EHP</strong> · Stage ${stageNum}${checkedCnt ? ` · ${checkedCnt} gear ✓` : ""} · Saved ${esc(savedDate)}
            </div>
          </div>
          <span class="saved-pill ${pillClass}">${esc(pillText)}</span>
        </div>
        <div class="saved-card-foot">
          <input type="text" class="saved-note-input" data-saved-note="${esc(rec.savedId)}" value="${esc(rec.note || "")}" placeholder="Add note (e.g. League starter, Act 2)..." />
          <div class="saved-card-btns">
            <button type="button" class="btn btn-sm btn-gold" data-open-saved="${esc(rec.savedId)}">Inspect</button>
            <button type="button" class="btn btn-sm" data-pin-build="${esc(rec.savedId)}">${state.pinnedIds.includes(rec.savedId) ? "Pinned ✓" : "Pin"}</button>
            <button type="button" class="btn btn-sm btn-cyan" data-refresh-saved="${esc(rec.savedId)}" ${liveDiffers ? "" : "hidden"}>Review update</button>
            <button type="button" class="btn btn-sm" data-export-one-saved="${esc(rec.savedId)}">.json</button>
            <button type="button" class="btn btn-sm" data-del-saved="${esc(rec.savedId)}" style="color:#fca5a5">Delete</button>
          </div>
        </div>
      </div>`;
    })
    .join("");
  // Also check backups imported while the library is open.
  queueMicrotask(checkSavedCards);
}

// ---------------------------------------------------------------------------
// Event Wiring & Actions
// ---------------------------------------------------------------------------

function resolveExportPobCode(buildId, exp) {
  if (!exp) return "";
  const isCurrentInsp = state.activeBuildId === buildId && document.getElementById("inspectorModal")?.classList.contains("open");
  exp = inspectorRoute(exp, isCurrentInsp ? state.activeVariant : state.playstyle);
  const stgs = Array.isArray(exp.levelingStages) ? exp.levelingStages : [];
  if (isCurrentInsp) {
    const stageCtx = resolveInspectorStageMode(exp, state.treeStageIdx);
    if (exp.routeVariant && stageCtx.stg) {
      return stageCtx.stg.pobCode || (stageCtx.mode === "endgame" ? exp.pobCode : "") || "";
    }
    if (stageCtx.mode !== "endgame" && stageCtx.stg?.pobCode) {
      return stageCtx.stg.pobCode;
    }
    const vKey = state.activeVariant || "balanced";
    return exp.variants?.[vKey]?.pobCode || exp.pobCode || "";
  }
  if (state.tier === "league_start" || state.tier === "ssf") {
    const sStarter = stgs.find((s) => s && s.budgetKey === "starter") || stgs[stgs.length - 3];
    if (sStarter && sStarter.pobCode) return sStarter.pobCode;
  }
  if (state.tier === "mid_game") {
    const sMid = stgs.find((s) => s && s.budgetKey === "mid_game") || stgs[stgs.length - 2];
    if (sMid && sMid.pobCode) return sMid.pobCode;
  }
  const vKey = state.playstyle || "balanced";
  return exp.variants?.[vKey]?.pobCode || exp.pobCode || "";
}

async function handleCopyPob(buildId) {
  try {
    const canonicalId = resolveLegacyBuildRef(buildId).id;
    const exp = await loadBuildExport(canonicalId, state.activeBuildId === canonicalId && state.activePreferSaved);
    const code = resolveExportPobCode(canonicalId, exp);
    if (!code) {
      showToast("PoB2 code unavailable for this snapshot.");
      return;
    }
    await copyText(code);
    showToast("Copied PoB2 share code to clipboard!");
  } catch (err) {
    showToast(`Failed to copy PoB2 code: ${err.message}`);
  }
}

async function handleOpenNinja(buildId) {
  try {
    const canonicalId = resolveLegacyBuildRef(buildId).id;
    const exp = await loadBuildExport(canonicalId, state.activeBuildId === canonicalId && state.activePreferSaved);
    const code = resolveExportPobCode(canonicalId, exp);
    if (code) {
      await copyText(code);
      showToast("PoB2 code copied! Paste into poe.ninja/poe2/pob.");
    }
    window.open("https://poe.ninja/poe2/pob", "_blank", "noopener,noreferrer");
  } catch {
    window.open("https://poe.ninja/poe2/pob", "_blank", "noopener,noreferrer");
  }
}

function stageFilename(b, exp, stg, ver) {
  const mode = exp.routeVariant ? ` ${exp.routeVariant}` : "";
  const num = String(stg.stage).padStart(2, "0");
  return `${b.ascendancy} ${b.mainSkill}${mode} - ${num} ${stg.label} Lv${stg.level} [${ver}].build`.replace(/[\\/:*?"<>|]/g, "-");
}

async function handleDownloadStage(buildId, stageIdx = null) {
  const preferSaved = state.activeBuildId === buildId && state.activePreferSaved;
  const b = resolveBuild(buildId, preferSaved);
  if (!b) return;
  const exp = await loadBuildExport(buildId, preferSaved);
  const stages = exp.levelingStages || [];
  const idx = stageIdx ?? (state.activeBuildId === buildId ? selectedStageIndex(exp) : stages.length - 1);
  const jsonObj = buildStagePoe2Json(routeBuild(b, exp), exp, idx);
  if (!jsonObj) return;
  const stg = stages[idx];
  const ver = (state.manifest.treeVersion || "0_5").replace("_", ".");
  const fname = stageFilename(b, exp, stg, ver);
  downloadBlob(new Blob([JSON.stringify(jsonObj, null, 2)], { type: "application/json" }), fname);
  showToast(`Downloaded ${fname}`);
}

async function handleDownloadAllZip(buildId) {
  const preferSaved = state.activeBuildId === buildId && state.activePreferSaved;
  const b = resolveBuild(buildId, preferSaved);
  if (!b) return;
  const exp = await loadBuildExport(buildId, preferSaved);
  const stages = exp.levelingStages || [];
  const ver = (state.manifest.treeVersion || "0_5").replace("_", ".");
  const files = stages
    .map((stg, i) => {
      const obj = buildStagePoe2Json(routeBuild(b, exp), exp, i);
      if (!obj) return null;
      return {
        name: stageFilename(b, exp, stg, ver),
        content: JSON.stringify(obj, null, 2),
      };
    })
    .filter(Boolean);
  if (!files.length) return;
  const zipBlob = createStoreZip(files);
  const safeSlug = `${b.ascendancy}_${b.mainSkill}${exp.routeVariant ? `_${exp.routeVariant}` : ""}_leveling_pack`.replace(/[^a-zA-Z0-9_-]+/g, "_");
  downloadBlob(zipBlob, `${safeSlug}.zip`);
  showToast(`Downloaded ${files.length}-stage .build pack (${safeSlug}.zip)`);
}

function bindEvents() {
  document.getElementById("tierSwitcher").addEventListener("change", (e) => {
    state.tier = e.target.value;
    state.ascFilter = "";
    renderAll();
  });
  document.getElementById("playstyleSwitcher").addEventListener("change", (e) => {
    if (expandedHC()) toggleHCExploration();
    state.playstyle = e.target.value;
    renderAll();
  });

  document.getElementById("btnUnqualified").addEventListener("click", () => {
    toggleHCExploration();
    renderAll();
  });

  document.getElementById("btnOneButtonToggle").addEventListener("click", () => {
    state.oneButton = !state.oneButton;
    renderAll();
  });

  document.getElementById("btnEngineCombosToggle")?.addEventListener("click", () => {
    state.onlyEngineCombos = !state.onlyEngineCombos;
    renderAll();
  });

  document.getElementById("btnSameSkillToggle")?.addEventListener("click", () => {
    state.onlySameSkill = !state.onlySameSkill;
    renderAll();
  });

  document.getElementById("btnStarterViableToggle")?.addEventListener("click", () => {
    state.onlyStarterViable = !state.onlyStarterViable;
    renderAll();
  });

  document.getElementById("btnNew10Toggle")?.addEventListener("click", () => {
    state.onlyNew10 = !state.onlyNew10;
    renderAll();
  });

  document.getElementById("dedupeSwitcher").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-dedupe]");
    if (!btn) return;
    state.dedupe = btn.dataset.dedupe;
    renderAll();
  });

  // Filters
  document.getElementById("classFilterSelect").addEventListener("change", (e) => {
    state.classFilter = e.target.value;
    state.ascFilter = "";
    renderAll();
  });

  document.getElementById("ascFilterSelect").addEventListener("change", (e) => {
    state.ascFilter = e.target.value;
    renderAll();
  });

  document.getElementById("searchInput").addEventListener("input", (e) => {
    state.search = e.target.value;
    renderAll();
  });

  document.getElementById("sortSelect").addEventListener("change", (e) => {
    state.sortBy = e.target.value;
    renderAll();
  });

  for (const [id, mode] of [["btnViewCards", "cards"], ["btnViewTable", "table"]]) {
    document.getElementById(id).addEventListener("click", () => {
      state.viewMode = mode;
      renderBuildsList(getViewRows());
    });
  }
  document.getElementById("btnMoreBuilds").addEventListener("click", () => {
    state.visibleBuilds += PAGE_SIZE;
    renderBuildsList(getViewRows());
  });

  // Collapsible More Filters Drawer & Workspace Tabs
  document.getElementById("btnToggleMoreFilters")?.addEventListener("click", () => {
    state.moreFiltersOpen = !state.moreFiltersOpen;
    renderTopBarAndControls();
    renderFiltersAndProvenance();
  });

  const resetAllFilters = () => {
    state.classFilter = "";
    state.ascFilter = "";
    state.search = "";
    state.showUnqualified = false;
    state.oneButton = false;
    state.onlyEngineCombos = false;
    state.onlySameSkill = false;
    state.onlyStarterViable = false;
    state.onlyNew10 = false;
    state.dedupe = "unique";
    const sInp = document.getElementById("searchInput");
    if (sInp) sInp.value = "";
    renderAll();
  };

  document.getElementById("btnClearAllFilters").addEventListener("click", resetAllFilters);
  document.getElementById("btnResetFilters").addEventListener("click", resetAllFilters);

  const menu = document.getElementById("btnMenu");
  const nav = document.getElementById("workspaceTabSwitcher");
  function setMenu(open) {
    menu.setAttribute("aria-expanded", String(open));
    nav.classList.toggle("open", open);
  }
  menu.addEventListener("click", () => setMenu(!nav.classList.contains("open")));
  document.addEventListener("click", (e) => {
    if (!menu.contains(e.target)) setMenu(false);
  });
  nav.addEventListener("click", (e) => {
    const tab = e.target.closest("[data-ws-tab]");
    if (!tab) return;
    if (tab.dataset.wsTab !== state.workspaceTab) {
      state.workspaceTab = tab.dataset.wsTab;
      renderAll();
    }
    document.getElementById("explorer").scrollIntoView();
  });

  // Meta breakdown clicks
  document.getElementById("classMetaBars").addEventListener("click", (e) => {
    const row = e.target.closest("[data-meta-cls]");
    if (!row) return;
    state.classFilter = state.classFilter === row.dataset.metaCls ? "" : row.dataset.metaCls;
    state.ascFilter = "";
    renderAll();
  });

  document.getElementById("ascMetaChips").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-meta-asc]");
    if (!btn) return;
    state.ascFilter = state.ascFilter === btn.dataset.metaAsc ? "" : btn.dataset.metaAsc;
    state.classFilter = "";
    renderAll();
  });

  // Scatter interactions
  document.getElementById("scatterAxisSwitcher").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-axis]");
    if (!btn) return;
    state.scatterAxis = btn.dataset.axis;
    document.querySelectorAll("#scatterAxisSwitcher .seg-btn").forEach((x) => x.classList.toggle("active", x === btn));
    renderScatterChart(getViewRows(false));
  });

  document.getElementById("scatterLegend").addEventListener("mouseover", (e) => {
    const item = e.target.closest("[data-leg-cls]");
    const next = item ? item.dataset.legCls : "";
    if (next !== state.hoverClass) {
      state.hoverClass = next;
      renderScatterChart(getViewRows(false));
    }
  });
  document.getElementById("scatterLegend").addEventListener("mouseleave", () => {
    if (state.hoverClass) {
      state.hoverClass = "";
      renderScatterChart(getViewRows(false));
    }
  });

  const scatterCanvas = document.getElementById("scatterCanvas");
  const scatterTip = document.getElementById("scatterTooltip");
  scatterCanvas.addEventListener("mousemove", (e) => {
    const rect = scatterCanvas.getBoundingClientRect();
    const px = e.clientX - rect.left;
    const py = e.clientY - rect.top;
    let best = null;
    let bestD = Infinity;
    for (const p of state.scatterPoints) {
      const d = Math.hypot(px - p.x, py - p.y);
      if (d <= p.r + 7 && d < bestD) {
        bestD = d;
        best = p;
      }
    }
    const nextId = best ? best.build.id : null;
    if (nextId !== state.scatterHoverId) {
      state.scatterHoverId = nextId;
      renderScatterChart(getViewRows(false));
    }
    if (best) {
      const b = best.build;
      scatterTip.innerHTML = `
        <div class="stt-head">#${b.viewRank} ${esc(b.ascendancy)} — ${esc(b.mainSkill)}</div>
        <div style="color:${classColor(b.className)};font-size:11px;font-weight:600">${esc(b.className)} · Score ${b.viewScore.toFixed(1)}</div>
        <div class="stt-grid">
          <span>Effective DPS</span><strong class="text-green">${fmtCompact(b.dps)}</strong>
          <span>Total EHP</span><strong class="text-cyan">${fmtCompact(b.ehp)}</strong>
          <span>Boss Kill / TTK</span><strong class="text-gold">${b.bossKillPct.toFixed(0)}% / ${b.bossTtk.toFixed(1)}s</strong>
          <span>T15 Maps/hr</span><strong>${b.mapsPerHour.toFixed(1)}</strong>
          <span>Est. gear cost</span><strong>${b.divines} Div</strong>
        </div>
        <div style="margin-top:6px;font-size:10.5px;color:var(--muted)">Click to inspect · Shift+Click to pin</div>
      `;
      let left = px + 14;
      let top = py + 14;
      if (left + 260 > rect.width) left = Math.max(8, px - 265);
      if (top + 165 > rect.height) top = Math.max(8, rect.height - 170);
      scatterTip.style.left = `${left}px`;
      scatterTip.style.top = `${top}px`;
      scatterTip.hidden = false;
      scatterCanvas.style.cursor = "pointer";
    } else {
      scatterTip.hidden = true;
      scatterCanvas.style.cursor = "crosshair";
    }
  });
  scatterCanvas.addEventListener("mouseleave", () => {
    scatterTip.hidden = true;
    if (state.scatterHoverId) {
      state.scatterHoverId = null;
      renderScatterChart(getViewRows(false));
    }
  });
  scatterCanvas.addEventListener("click", (e) => {
    if (!state.scatterHoverId) return;
    if (e.shiftKey) togglePin(state.scatterHoverId);
    else openInspector(state.scatterHoverId);
  });

  // Build card / table / matcher clicks (event delegation)
  document.addEventListener("click", (e) => {
    const clearFilterBtn = e.target.closest("[data-clear-filter]");
    if (clearFilterBtn) {
      const k = clearFilterBtn.dataset.clearFilter;
      if (k === "all") {
        resetAllFilters();
        return;
      } else if (k === "new10") {
        state.onlyNew10 = false;
      } else if (k === "unqualified") {
        toggleHCExploration();
      } else if (k === "asc") {
        state.ascFilter = "";
      } else if (k === "1b") {
        state.oneButton = false;
      } else if (k === "combos") {
        state.onlyEngineCombos = false;
      } else if (k === "sameskill") {
        state.onlySameSkill = false;
      } else if (k === "starter") {
        state.onlyStarterViable = false;
      } else if (k === "dedupe") {
        state.dedupe = "unique";
      }
      renderAll();
      return;
    }
    const cmpEgBtn = e.target.closest("[data-compare-endgame]");
    if (cmpEgBtn) {
      e.stopPropagation();
      const [curId, egId] = String(cmpEgBtn.dataset.compareEndgame || "").split("|");
      if (curId && egId) {
        state.pinnedIds = [curId, egId];
        updatePinnedUi();
        closeModal("inspectorModal");
        openComparator();
      }
      return;
    }
    const saveBtn = e.target.closest("[data-save-build]");
    if (saveBtn) {
      e.stopPropagation();
      toggleSaveBuild(saveBtn.dataset.saveBuild);
      return;
    }
    const pinBtn = e.target.closest("[data-pin-build]");
    if (pinBtn) {
      e.stopPropagation();
      togglePin(pinBtn.dataset.pinBuild);
      if (document.getElementById("savedModal").classList.contains("open")) renderSavedModal();
      return;
    }
    const copyBtn = e.target.closest("[data-copy-pob]");
    if (copyBtn) {
      e.stopPropagation();
      handleCopyPob(copyBtn.dataset.copyPob);
      return;
    }
    const unpinBtn = e.target.closest("[data-unpin]");
    if (unpinBtn) {
      togglePin(unpinBtn.dataset.unpin);
      return;
    }
    const openEl = e.target.closest("[data-open-build]");
    if (openEl) {
      if (e.target.closest(".bc-skill a")) {
        if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
        e.preventDefault();
      }
      closeModal("matcherModal");
      openInspector(openEl.dataset.openBuild);
      return;
    }
    const closeBtn = e.target.closest("[data-close-modal]");
    if (closeBtn) {
      closeModal(closeBtn.dataset.closeModal);
      return;
    }
    if (e.target.classList.contains("modal-backdrop")) {
      closeModal(e.target.id);
    }
  });

  // Inspector controls
  document.getElementById("btnInspSave").addEventListener("click", () => {
    if (state.activeBuildId) toggleSaveBuild(state.activeBuildId);
  });
  document.getElementById("btnInspShare").addEventListener("click", () => {
    if (state.activeBuildId) handleShareBuild(state.activeBuildId);
  });
  document.getElementById("btnInspPin").addEventListener("click", () => {
    if (state.activeBuildId) togglePin(state.activeBuildId);
  });
  document.getElementById("btnInspCopyPob").addEventListener("click", () => {
    if (state.activeBuildId) handleCopyPob(state.activeBuildId);
  });
  document.getElementById("btnInspOptimize")?.addEventListener("click", async () => {
    if (!state.activeBuildId || !metaOptimizer) return;
    try {
      const canonicalId = resolveLegacyBuildRef(state.activeBuildId).id;
      const exp = await loadBuildExport(canonicalId, state.activePreferSaved);
      const code = resolveExportPobCode(canonicalId, exp);
      if (!code) {
        showToast("PoB2 code unavailable for this build.");
        return;
      }
      const b = (state.activePreferSaved && state.savedMap.get(canonicalId)?.build)
        || state.index?.builds?.[canonicalId]
        || state.savedMap.get(canonicalId)?.build;
      const lbl = b ? `${b.ascendancy} — ${b.mainSkill}` : canonicalId;
      closeModal("inspectorModal");
      metaOptimizer.openWithCode(code, lbl, false, canonicalId);
    } catch (err) {
      showToast(`Failed to load build into optimizer: ${err.message}`);
    }
  });
  document.getElementById("btnInspNinja").addEventListener("click", () => {
    if (state.activeBuildId) handleOpenNinja(state.activeBuildId);
  });
  document.getElementById("btnInspDownloadBuild").addEventListener("click", () => {
    if (state.activeBuildId) handleDownloadStage(state.activeBuildId, null);
  });
  document.getElementById("btnDownloadAllStagesZip").addEventListener("click", () => {
    if (state.activeBuildId) handleDownloadAllZip(state.activeBuildId);
  });

  document.getElementById("treeCamMode").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-cam]");
    if (!btn || !inspectorTree) return;
    document.querySelectorAll("#treeCamMode .seg-btn").forEach((x) => x.classList.toggle("active", x === btn));
    inspectorTree.setCameraMode(btn.dataset.cam);
  });
  document.getElementById("chkShowWsSplit").addEventListener("change", (e) => {
    if (inspectorTree) {
      inspectorTree.showWsSplit = e.target.checked;
      inspectorTree.requestDraw();
    }
  });
  document.getElementById("chkShowLabels").addEventListener("change", (e) => {
    if (inspectorTree) {
      inspectorTree.showLabels = e.target.checked;
      inspectorTree.requestDraw();
    }
  });
  document.getElementById("treeNodeSearch").addEventListener("input", (e) => {
    if (inspectorTree) {
      inspectorTree.searchQuery = e.target.value;
      inspectorTree.requestDraw();
    }
  });
  document.getElementById("btnTreeZoomIn").addEventListener("click", () => inspectorTree && inspectorTree.zoomCenter(1.25));
  document.getElementById("btnTreeZoomOut").addEventListener("click", () => inspectorTree && inspectorTree.zoomCenter(0.8));
  document.getElementById("btnTreeReset").addEventListener("click", () => inspectorTree && inspectorTree.setCameraMode(inspectorTree.mode));

  document.getElementById("inspHighlights").addEventListener("click", (e) => {
    const card = e.target.closest("[data-focus-node]");
    if (!card || !inspectorTree) return;
    showInspectorTab("overview");
    inspectorTree.setBuild(inspectorTree.build, inspectorTree.mode);
    inspectorTree.focusNode(Number(card.dataset.focusNode));
  });

  document.getElementById("inspectorNav").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-btab]");
    if (!btn || !state.activeBuildId) return;
    showInspectorTab(btn.dataset.btab);
    if (btn.dataset.btab === "overview") {
      // Fit the stage to the visible canvas, including on narrow screens.
      inspectorTree.setBuild(inspectorTree.build, inspectorTree.mode);
      return;
    }
    if (btn.dataset.btab === "skills") return;
    const b = resolveBuild(state.activeBuildId, state.activePreferSaved);
    const wrap = document.getElementById("inspBottomContent");
    wrap.textContent = "Loading build details…";
    try {
      const exp = await loadBuildExport(b.id, state.activePreferSaved);
      if (state.activeBuildId === b.id) renderInspectorBottom(b, exp);
    } catch (err) {
      wrap.textContent = `Could not load build details. ${err.message}`;
    }
  });

  document.getElementById("inspVariantBar")?.addEventListener("click", async (e) => {
    const bBtn = e.target.closest("[data-insp-budget]");
    const vBtn = e.target.closest("[data-insp-variant]");
    if ((!bBtn && !vBtn) || !state.activeBuildId) return;
    const b = resolveBuild(state.activeBuildId, state.activePreferSaved);
    let exp = state.activeExport || (await loadBuildExport(state.activeBuildId, state.activePreferSaved).catch(() => null));
    if (!b) return;
    const { starterIdx, midIdx } = resolveInspectorStageIndices(exp);

    if (bBtn) {
      const bk = bBtn.dataset.inspBudget;
      if (bk === "campaign") return;
      const nextIdx = bk === "starter" ? starterIdx : (bk === "mid_game" ? midIdx : -1);
      if (nextIdx >= 0) state.activeLevelingStageIdx = nextIdx;
      if (exp) {
        applyInspectorTreeStage(b, exp, nextIdx);
        renderInspectorBottom(b, exp);
      } else {
        state.treeStageIdx = nextIdx;
        renderInspectorVariantBar(b, null);
        renderInspectorStatsAndSkillsForVariant(b, null);
      }
      return;
    }

    if (vBtn) {
      state.activeVariant = vBtn.dataset.inspVariant;
      if (exp?.routes) {
        exp = inspectorRoute(exp);
        state.activeExport = exp;
        if (exp.levelingStages?.length) {
          applyInspectorTreeStage(b, exp, selectedStageIndex(exp));
          renderInspectorBottom(b, exp);
          return;
        }
      }
      if (exp && exp.levelingStages?.length) {
        applyInspectorTreeStage(b, exp, state.treeStageIdx);
        renderInspectorHighlights(b, exp);
      } else {
        renderInspectorVariantBar(b, exp);
        const effB = renderInspectorStatsAndSkillsForVariant(b, exp);
        if (inspectorTree) {
          const camBtn = document.querySelector("#treeCamMode .seg-btn.active");
          inspectorTree.setBuild(effB, (camBtn && camBtn.dataset.cam) || "fit");
        }
      }
      if (exp) renderInspectorBottom(b, exp);
    }
  });

  document.getElementById("inspectorModal")?.addEventListener("click", async (e) => {
    const openTabBtn = e.target.closest("[data-open-curve-tab]");
    if (openTabBtn && state.activeBuildId) {
      showInspectorTab("leveling");
      const b = resolveBuild(state.activeBuildId, state.activePreferSaved);
      const exp = await loadBuildExport(state.activeBuildId, state.activePreferSaved);
      if (b && exp) renderInspectorBottom(b, exp);
      return;
    }
    const curveDot = e.target.closest("[data-curve-stage]");
    if (curveDot && state.activeBuildId) {
      const idx = Number(curveDot.dataset.curveStage);
      state.activeLevelingStageIdx = idx;
      const b = resolveBuild(state.activeBuildId, state.activePreferSaved);
      const exp = await loadBuildExport(state.activeBuildId, state.activePreferSaved);
      if (b && exp) {
        applyInspectorTreeStage(b, exp, idx);
        if (state.inspectorTab === "leveling") renderInspectorBottom(b, exp);
        else showToast(`Previewing Stage ${idx + 1} (Lv ${exp.levelingStages?.[idx]?.level || ""}) on tree — open Progression & Gear for stage gear`);
      }
      return;
    }
    const copyStgBtn = e.target.closest("[data-copy-stage-pob]");
    if (copyStgBtn && state.activeBuildId) {
      const idx = Number(copyStgBtn.dataset.copyStagePob);
      const b = resolveBuild(state.activeBuildId, state.activePreferSaved);
      const exp = await loadBuildExport(state.activeBuildId, state.activePreferSaved);
      const stages = exp?.levelingStages || [];
      const stg = stages[idx];
      const vRec = b && exp ? getActiveVariantRecord(b, exp, state.activeVariant) : null;
      const isFinalStg = stages.length > 0 && idx === stages.length - 1;
      const code = (isFinalStg && vRec?.pobCode) ? vRec.pobCode : stg?.pobCode;
      if (code && stg) {
        await copyText(code);
        showToast(`Copied Stage ${stg.stage} (${stg.label}) PoB2 share code!`);
      }
    }
  });

  document.getElementById("treeStageBar").addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-tree-stage]");
    if (!btn || !state.activeBuildId) return;
    const idx = Number(btn.dataset.treeStage);
    const b = resolveBuild(state.activeBuildId, state.activePreferSaved);
    const exp = await loadBuildExport(state.activeBuildId, state.activePreferSaved);
    if (!b || !exp) return;
    const stagesLen = (exp.levelingStages || []).length;
    const syncIdx = idx >= 0 ? idx : Math.max(0, stagesLen - 1);
    state.activeLevelingStageIdx = syncIdx;
    applyInspectorTreeStage(b, exp, idx);
    renderInspectorBottom(b, exp);
    const savedRec = state.savedMap.get(state.activeBuildId);
    if (savedRec && (state.activePreferSaved || !hasUpdate(savedRec))) {
      const updated = await putSavedBuild({ ...savedRec, activeStageIdx: syncIdx });
      state.savedMap.set(updated.savedId, updated);
    }
  });

  document.getElementById("inspBottomContent").addEventListener("click", async (e) => {
    const checkBtn = e.target.closest("[data-gear-check]");
    if (checkBtn) {
      e.stopPropagation();
      await toggleGearCheck(checkBtn.dataset.gearCheck);
      return;
    }
    const stgBtn = e.target.closest("[data-select-stage]");
    if (stgBtn && state.activeBuildId) {
      state.activeLevelingStageIdx = Number(stgBtn.dataset.selectStage);
      const savedRec = state.savedMap.get(state.activeBuildId);
      if (savedRec && (state.activePreferSaved || !hasUpdate(savedRec))) {
        const updated = await putSavedBuild({ ...savedRec, activeStageIdx: state.activeLevelingStageIdx });
        state.savedMap.set(updated.savedId, updated);
      }
      const b = resolveBuild(state.activeBuildId, state.activePreferSaved);
      const exp = await loadBuildExport(state.activeBuildId, state.activePreferSaved);
      if (b && exp) {
        applyInspectorTreeStage(b, exp, state.activeLevelingStageIdx);
        renderInspectorBottom(b, exp);
        document.querySelector(".stage-pill.active")?.focus({ preventScroll: true });
      }
      return;
    }
    const dlBtn = e.target.closest("[data-dl-stage]");
    if (dlBtn && state.activeBuildId) {
      handleDownloadStage(state.activeBuildId, Number(dlBtn.dataset.dlStage));
    }
  });

  const tradeSel = document.getElementById("tradeLeagueSelect");
  const tradeCustom = document.getElementById("tradeLeagueCustom");
  if (tradeSel && tradeCustom) {
    tradeSel.addEventListener("change", () => {
      if (tradeSel.value === "__custom__") {
        tradeCustom.hidden = false;
        tradeCustom.focus();
      } else {
        tradeCustom.hidden = true;
        setTradeLeague(tradeSel.value);
        showToast(`PoE2 Trade league set to ${state.tradeLeague}`);
      }
    });
    tradeCustom.addEventListener("input", () => {
      if (tradeCustom.value.trim()) setTradeLeague(tradeCustom.value.trim());
    });
  }

  // Rich Gem Hover Tooltip
  const richTip = document.getElementById("richTooltip");
  document.addEventListener("mouseover", (e) => {
    const el = e.target.closest("[data-gem-tip]");
    if (!el) return;
    const gname = el.dataset.gemTip;
    const g = state.catalog.gems[gname];
    if (!g) return;
    richTip.innerHTML = `
      <div class="rt-title">${esc(gname)}</div>
      <div class="rt-sub">${esc(g.type)} · Tier ${g.tier}${g.spirit ? ` · ${g.spirit} Spirit` : ""}${g.castTime ? ` · ${g.castTime}s Cast` : ""}</div>
      <div class="rt-body">${esc(g.desc || (g.tags || []).join(", "))}</div>
    `;
    const rect = el.getBoundingClientRect();
    richTip.style.left = `${Math.min(window.innerWidth - 350, Math.max(8, rect.left))}px`;
    const topPos = rect.top > 120 ? rect.top - 106 : rect.bottom + 8;
    richTip.style.top = `${Math.max(8, Math.min(window.innerHeight - 120, topPos))}px`;
    richTip.hidden = false;
  });
  document.addEventListener("mouseout", (e) => {
    if (e.target.closest("[data-gem-tip]")) richTip.hidden = true;
  });

  // Comparator & Matcher & Methodology Modals
  document.getElementById("compareBody").addEventListener("change", (e) => {
    const sel = e.target.closest("[data-cmp-slot]");
    if (!sel) return;
    const slotIdx = Number(sel.dataset.cmpSlot);
    state.pinnedIds[slotIdx] = sel.value;
    openComparator();
  });
  document.getElementById("btnOpenCompare").addEventListener("click", openComparator);
  document.getElementById("btnLaunchCompare").addEventListener("click", openComparator);
  document.getElementById("btnCompareSwap").addEventListener("click", () => {
    if (state.pinnedIds.length === 2) {
      state.pinnedIds.reverse();
      openComparator();
    }
  });
  document.getElementById("btnCompareClear").addEventListener("click", () => {
    state.pinnedIds = [];
    updatePinnedUi();
    renderBuildsList(getViewRows(false));
    closeModal("compareModal");
  });

  document.getElementById("btnOpenMatcher").addEventListener("click", () => {
    renderMatcherModal();
    openModal("matcherModal");
  });
  document.getElementById("matcherBody").addEventListener("click", (e) => {
    const st = e.target.closest("[data-m-style]");
    const tr = e.target.closest("[data-m-tier]");
    const fl = e.target.closest("[data-m-flavor]");
    if (st) state.matcher.style = st.dataset.mStyle;
    else if (tr) state.matcher.tier = tr.dataset.mTier;
    else if (fl) state.matcher.flavor = fl.dataset.mFlavor;
    else if (e.target.id === "btnMatcherCmp") {
      const picks = scoreMatcherCandidates();
      if (picks.length >= 2) {
        state.pinnedIds = [picks[0].id, picks[1].id];
        closeModal("matcherModal");
        openComparator();
      }
      return;
    } else return;
    renderMatcherModal();
    const group = st ? "style" : tr ? "tier" : "flavor";
    document.querySelector(`#matcherBody [data-m-${group}].active`)?.focus({ preventScroll: true });
  });

  // Saved Builds & PoB2 Importer Modal
  const updateDialog = document.getElementById("updateDialog");
  document.getElementById("btnReviewUpdate").addEventListener("click", () => reviewSavedUpdate(state.activeBuildId));
  document.getElementById("btnKeepSaved").addEventListener("click", () => updateDialog.close());
  document.getElementById("btnAcceptUpdate").addEventListener("click", acceptSavedUpdate);
  updateDialog.addEventListener("cancel", e => {
    if (document.getElementById("btnKeepSaved").disabled) e.preventDefault();
  });
  document.getElementById("btnOpenSaved").addEventListener("click", () => {
    renderSavedModal();
    openModal("savedModal");
  });

  const metaOptimizer = initMetaOptimizer({
    openModal,
    closeModal,
    showToast,
    copyText,
    getActiveSkills: () => {
      const gems = state.catalog?.gems || {};
      return Object.entries(gems)
        .filter(([, g]) => g && !g.isSup && !g.isSpirit)
        .map(([name]) => name)
        .sort();
    },
    onImportOptimized: async (pobCode, title, existingSavedId = null, optMeta = null, srcBuildId = null) => {
      try {
        if (existingSavedId && state.savedMap.has(existingSavedId)) {
          openInspector(existingSavedId, { preferSaved: true });
          return existingSavedId;
        }
        const rec = await importPob2CodeToSnapshot(pobCode, state.topo, title, optMeta);
        // Priority 1: Freshly rebuilt zero-respec Act 1 -> 95 leveling roadmap anchored directly to the newly optimized tree!
        const rebuiltStages = Array.isArray(optMeta?.leveling_stages) ? optMeta.leveling_stages : [];
        if (rebuiltStages.length >= 2) {
          const priorStages = rebuiltStages.slice(0, -1).map((s) => JSON.parse(JSON.stringify(s)));
          const prevStage = priorStages[priorStages.length - 1];
          const optStage = rec.exportData.levelingStages[0];
          const prevNodeSet = new Set((prevStage?.nodes || []).map(Number));
          const newNodeSet = new Set((optStage?.nodes || []).map(Number));
          let respecs = 0;
          for (const n of prevNodeSet) {
            if (!newNodeSet.has(n)) respecs += 1;
          }
          let newCnt = 0;
          for (const n of newNodeSet) {
            if (!prevNodeSet.has(n)) newCnt += 1;
          }
          optStage.stage = priorStages.length + 1;
          optStage.label = "Endgame BiS (M.E.T.A. Optimized)";
          optStage.gearTier = "endgame";
          optStage.respecs = respecs;
          optStage.newNodesCount = newCnt;
          rec.exportData.levelingStages = [...priorStages, optStage];
          rec.activeStageIdx = rec.exportData.levelingStages.length - 1;
          rec.build.unified = true;
          if (srcBuildId) rec.build.sourceBuildId = srcBuildId;
        } else if (srcBuildId) {
          // Priority 2: Carry forward Stages 1-8 from the source site build (same Class + Ascendancy + Main Skill)
          try {
            const srcBuild = state.index?.builds?.[srcBuildId] || state.savedMap.get(srcBuildId)?.build;
            const srcExp = await loadBuildExport(srcBuildId, false);
            const srcStages = Array.isArray(srcExp?.levelingStages) ? srcExp.levelingStages : [];
            const sameIdentity = srcBuild && (
              String(srcBuild.className || "").toLowerCase() === String(rec.build.className || "").toLowerCase()
              && String(srcBuild.ascendancy || "").toLowerCase() === String(rec.build.ascendancy || "").toLowerCase()
              && String(srcBuild.mainSkill || "").toLowerCase() === String(rec.build.mainSkill || "").toLowerCase()
            );
            if (sameIdentity && srcStages.length >= 2) {
              const priorStages = srcStages.slice(0, -1).map((s) => JSON.parse(JSON.stringify(s)));
              const prevStage = priorStages[priorStages.length - 1];
              const optStage = rec.exportData.levelingStages[0];
              const prevNodeSet = new Set((prevStage?.nodes || []).map(Number));
              const newNodeSet = new Set((optStage?.nodes || []).map(Number));
              let respecs = 0;
              for (const n of prevNodeSet) {
                if (!newNodeSet.has(n)) respecs += 1;
              }
              let newCnt = 0;
              for (const n of newNodeSet) {
                if (!prevNodeSet.has(n)) newCnt += 1;
              }
              optStage.stage = priorStages.length + 1;
              optStage.label = "Endgame BiS (M.E.T.A. Optimized)";
              optStage.gearTier = "endgame";
              optStage.respecs = respecs;
              optStage.newNodesCount = newCnt;
              rec.exportData.levelingStages = [...priorStages, optStage];
              rec.activeStageIdx = rec.exportData.levelingStages.length - 1;
              rec.build.unified = true;
              rec.build.sourceBuildId = srcBuildId;
            }
          } catch (_carryErr) {
            // Fall back cleanly to single-stage snapshot if source export unavailable
          }
        }
        const saved = await putSavedBuild(rec);
        state.savedMap.set(saved.savedId, saved);
        updateSavedCountUi();
        showToast(`Saved "${title}" to your browser builds!`);
        openInspector(saved.savedId, { preferSaved: true });
        return saved.savedId;
      } catch (err) {
        showToast(`Could not open optimized build: ${err.message}`);
        return null;
      }
    },
  });

  document.getElementById("btnImportOptimize")?.addEventListener("click", () => {
    const inp = document.getElementById("pobImportInput");
    const errEl = document.getElementById("pobImportError");
    const code = (inp?.value || "").trim();
    if (!code) {
      if (errEl) { errEl.textContent = "Paste a PoB2 share code or XML first."; errEl.hidden = false; }
      return;
    }
    if (errEl) errEl.hidden = true;
    const customName = (document.getElementById("pobImportName")?.value || "").trim();
    closeModal("importModal");
    metaOptimizer.openWithCode(code, customName || "Imported PoB2 Build", true);
  });

  const openBlankOptimizer = () => {
    document.getElementById("workspaceTabSwitcher")?.classList.remove("open");
    document.getElementById("btnMenu")?.setAttribute("aria-expanded", "false");
    metaOptimizer.openWithCode("", "", false);
    setTimeout(() => document.getElementById("optPobInput")?.focus(), 60);
  };
  document.getElementById("btnNavOptimizer")?.addEventListener("click", openBlankOptimizer);
  document.getElementById("btnHeroOptimize")?.addEventListener("click", openBlankOptimizer);

  const launchPromoOptimize = () => {
    const inp = document.getElementById("promoPobInput");
    const code = (inp?.value || "").trim();
    if (code) {
      inp.value = "";
      metaOptimizer.openWithCode(code, "Your PoB2 Build", true);
    } else {
      openBlankOptimizer();
    }
  };
  document.getElementById("btnPromoOptimize")?.addEventListener("click", launchPromoOptimize);
  document.getElementById("promoPobInput")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      launchPromoOptimize();
    }
  });
  document.getElementById("btnPromoSample")?.addEventListener("click", async () => {
    try {
      const buildsMap = state.index?.builds || {};
      const preferredIds = ["1b_abyssal_lich_gathering_storm", "abyssal_lich_gathering_storm"];
      const sampleId =
        preferredIds.find((id) => buildsMap[id]) ||
        Object.keys(buildsMap).find((id) => buildsMap[id]?.budgetTier === "endgame") ||
        Object.keys(buildsMap)[0];
      if (!sampleId) {
        openBlankOptimizer();
        return;
      }
      const b = buildsMap[sampleId];
      const exp = await loadBuildExport(sampleId, false);
      const code = resolveExportPobCode(sampleId, exp);
      if (!code) {
        showToast("Sample build has no PoB2 export yet — paste any PoB2 code to start!");
        openBlankOptimizer();
        return;
      }
      metaOptimizer.openWithCode(code, `Sample: ${b.ascendancy} — ${b.mainSkill}`, true);
    } catch (err) {
      showToast(`Could not load sample build: ${err.message}`);
    }
  });

  document.getElementById("btnRunPobImport").addEventListener("click", async () => {
    const inp = document.getElementById("pobImportInput");
    const nameInp = document.getElementById("pobImportName");
    const errEl = document.getElementById("pobImportError");
    errEl.hidden = true;
    try {
      const resolved = await metaOptimizer.resolvePobSource(inp.value);
      const rec = await importPob2CodeToSnapshot(resolved.code, state.topo, nameInp.value);
      const saved = await putSavedBuild(rec);
      state.savedMap.set(saved.savedId, saved);
      updateSavedCountUi();
      inp.value = "";
      nameInp.value = "";
      closeModal("importModal");
      showToast(`Imported ${saved.build.ascendancy} ${saved.build.mainSkill} from PoB2!`);
      openInspector(saved.savedId, { preferSaved: true });
    } catch (err) {
      errEl.textContent = err.message || "Failed to import PoB2 code.";
      errEl.hidden = false;
    }
  });

  document.getElementById("btnExportSavedJson").addEventListener("click", () => {
    const records = Array.from(state.savedMap.values());
    if (!records.length) {
      showToast("No saved builds to export yet.");
      return;
    }
    const day = new Date().toISOString().slice(0, 10);
    downloadBlob(new Blob([buildBackupBundle(records)], { type: "application/json" }), `poeengine_saved_builds_${day}.json`);
    showToast(`Exported ${records.length} saved build snapshot(s)!`);
  });

  const savedFileInp = document.getElementById("savedJsonFileInput");
  document.getElementById("btnImportSavedJson").addEventListener("click", () => savedFileInp.click());
  savedFileInp.addEventListener("change", async () => {
    const file = savedFileInp.files && savedFileInp.files[0];
    if (!file) return;
    try {
      const text = await file.text();
      const imported = parseBackupBundle(text);
      for (const rec of imported) {
        const saved = await putSavedBuild(rec);
        state.savedMap.set(saved.savedId, saved);
      }
      renderSavedModal();
      renderBuildsList(getViewRows(false));
      showToast(`Imported ${imported.length} build snapshot(s) into Saved Builds!`);
    } catch (err) {
      showToast(`Import failed: ${err.message}`);
    } finally {
      savedFileInp.value = "";
    }
  });

  document.getElementById("savedBuildsList").addEventListener("click", async (e) => {
    const openBtn = e.target.closest("[data-open-saved]");
    if (openBtn) {
      closeModal("savedModal");
      openInspector(openBtn.dataset.openSaved, { preferSaved: true });
      return;
    }
    const refreshBtn = e.target.closest("[data-refresh-saved]");
    if (refreshBtn) {
      await reviewSavedUpdate(refreshBtn.dataset.refreshSaved);
      return;
    }
    const expOneBtn = e.target.closest("[data-export-one-saved]");
    if (expOneBtn) {
      const rec = state.savedMap.get(expOneBtn.dataset.exportOneSaved);
      if (rec) {
        const slug = `${rec.build.ascendancy}_${rec.build.mainSkill}`.replace(/[^a-zA-Z0-9_-]+/g, "_");
        downloadBlob(new Blob([buildBackupBundle([rec])], { type: "application/json" }), `poeengine_${slug}.json`);
        showToast(`Exported ${rec.build.mainSkill} snapshot (.json)`);
      }
      return;
    }
    const delBtn = e.target.closest("[data-del-saved]");
    if (delBtn) {
      await toggleSaveBuild(delBtn.dataset.delSaved);
      renderSavedModal();
    }
  });

  document.getElementById("savedBuildsList").addEventListener("change", async (e) => {
    const noteInp = e.target.closest("[data-saved-note]");
    if (!noteInp) return;
    const rec = state.savedMap.get(noteInp.dataset.savedNote);
    if (!rec) return;
    const updated = await putSavedBuild({ ...rec, note: noteInp.value.trim() });
    state.savedMap.set(updated.savedId, updated);
  });

  document.getElementById("btnMethodology").addEventListener("click", () => openModal("methodModal"));
  document.getElementById("btnPatchInfo").addEventListener("click", () => openModal("patchModal"));
  document.getElementById("btnImportPob").addEventListener("click", () => {
    document.getElementById("pobImportError").hidden = true;
    openModal("importModal");
    document.getElementById("pobImportInput").focus();
  });

  window.addEventListener("keydown", (e) => {
    if (updateDialog.open) return;
    if (e.key === "Escape") {
      setMenu(false);
      const dialog = document.querySelector(".modal-backdrop.open");
      if (dialog) closeModal(dialog.id);
      return;
    }
    if (e.key === "/" && !e.metaKey && !e.ctrlKey && !e.altKey && e.target instanceof Element &&
        !document.body.classList.contains("modal-open") && !e.target.matches("input, textarea, select, [contenteditable]")) {
      e.preventDefault();
      document.getElementById("searchInput").focus();
      return;
    }
    if ((e.key === "Enter" || e.key === " ") && e.target) {
      const clsRow = e.target.closest(".cls-bar-row[data-meta-cls]");
      if (clsRow) {
        e.preventDefault();
        clsRow.click();
        return;
      }
      const openEl = e.target.closest("article[data-open-build], tr[data-open-build]");
      if (openEl && e.target === openEl) {
        e.preventDefault();
        openInspector(openEl.dataset.openBuild);
      }
    }
  });
  window.addEventListener("resize", () => {
    if (state.workspaceTab === "analytics") renderScatterChart(getViewRows(false));
  });
}

// ---------------------------------------------------------------------------
// Boot
// ---------------------------------------------------------------------------

async function boot() {
  try {
    const manifest = await fetch("./data/manifest.json", { cache: "no-cache" }).then((r) => r.json());
    const v = encodeURIComponent(manifest.generatedAt || manifest.treeVersion || "1_0");
    const [topo, catalog, index] = await Promise.all([
      fetch(`./data/${manifest.treeFile}?v=${v}`).then((r) => r.json()),
      fetch(`./data/catalog.json?v=${v}`).then((r) => r.json()),
      fetch(`./data/builds_index.json?v=${v}`).then((r) => r.json()),
    ]);
    state.manifest = manifest;
    state.topo = topo;
    state.catalog = catalog;
    state.index = index;

    initTradeLeagues();
    initExplorer();
    cardTiltCtrl = initBuildCardTilt(document.getElementById("buildsGrid"));
    await loadSavedSnapshotsIntoState();
    state.search = document.getElementById("searchInput").value;
    bindEvents();
    renderAll();

    const params = new URLSearchParams(window.location.search);
    if (params.get("thanks") === "1") {
      showToast("Thank you for supporting PoE Engine! Good luck in Wraeclast!");
      params.delete("thanks");
      const cleanUrl = window.location.pathname + (params.toString() ? `?${params.toString()}` : "") + window.location.hash;
      window.history.replaceState({}, "", cleanUrl);
    }
    const buildParam = params.get("build");
    if (buildParam) {
      const stgNum = Number(params.get("stage"));
      const variant = params.get("variant");
      openInspector(buildParam, {
        variant: ["hardcore", "softcore"].includes(variant) ? variant : undefined,
        stageIdx: Number.isFinite(stgNum) && stgNum >= 1 ? stgNum - 1 : undefined,
      });
    }
  } catch (err) {
    document.getElementById("buildsCountPill").textContent = `Could not load builds. ${err.message}`;
  }
}

boot();
