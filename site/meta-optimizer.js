// Client-Side Live M.E.T.A. Optimizer Controller for poeengine.com
// Runs Pyodide + Wasmoon Lua 5.4 WASM inside ./meta-worker.js (100% in-browser, $0 server).

import { decodePobCodeToXml } from "./pob_importer.js";

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function fmtNum(n) {
  const v = Number(n || 0);
  if (!isFinite(v)) return "0";
  if (Math.abs(v) >= 1e6) return (v / 1e6).toFixed(2) + "M";
  if (Math.abs(v) >= 1e4) return (v / 1e3).toFixed(1) + "K";
  return Math.round(v).toLocaleString();
}

function fmtDelta(obj, invertGood = false) {
  if (!obj) return `<span class="meta-delta-flat">—</span>`;
  const diff = Number(obj.diff || 0);
  const pct = Number(obj.pct || 0);
  if (Math.abs(diff) < 0.05 && Math.abs(pct) < 0.1) return `<span class="meta-delta-flat">0%</span>`;
  const good = invertGood ? diff < 0 : diff > 0;
  const sign = diff > 0 ? "+" : "";
  return `<span class="${good ? "meta-delta-pos" : "meta-delta-neg"}">${sign}${pct.toFixed(1)}%</span>`;
}

export function initMetaOptimizer({ openModal, closeModal, showToast, copyText, onImportOptimized, getActiveSkills }) {
  let worker = null;
  let workerReady = false;
  let running = false;
  let lastResult = null;
  let lastSavedId = null;
  let sourceBuildId = null;
  let liveCurve = [];
  let liveFeed = [];
  let baselineStats = null;
  let bestSoFar = null;
  let startTs = 0;
  let timerId = null;
  let deeperPassCount = 0;
  let skillParseTimer = null;
  let lastParsedSource = "";

  const $ = (id) => document.getElementById(id);

  function resetTargetSkillPicker() {
    const wrap = $("optTargetSkillWrap");
    const sel = $("optTargetSkill");
    const hint = $("optTargetSkillHint");
    lastParsedSource = "";
    if (sel) sel.innerHTML = `<option value="">Auto-detect primary skill</option>`;
    if (hint) hint.textContent = "";
    if (wrap) wrap.hidden = true;
  }

  async function parseActiveSkillsFromPob(rawSource) {
    const raw = String(rawSource || "").trim();
    if (!raw || raw.length < 24 || extractPobbId(raw)) return null;
    try {
      const xmlText = await decodePobCodeToXml(raw);
      const doc = new DOMParser().parseFromString(xmlText, "application/xml");
      if (doc.querySelector("parsererror")) return null;

      const buildEl = doc.querySelector("Build");
      const mainSocketGroup = Math.max(1, Number(buildEl?.getAttribute("mainSocketGroup") || 1) || 1);
      const skillsRoot = doc.querySelector("Skills");
      if (!skillsRoot) return null;
      const activeSkillSetId = skillsRoot.getAttribute("activeSkillSet");
      const skillSets = Array.from(doc.querySelectorAll("Skills > SkillSet"));
      const skillHost = skillSets.find((s) => s.getAttribute("id") === activeSkillSetId) || skillSets[0] || skillsRoot;
      const skillEls = Array.from(skillHost ? skillHost.querySelectorAll("Skill") : []);
      if (!skillEls.length) return null;

      const knownActive = new Set(
        (typeof getActiveSkills === "function" ? (getActiveSkills() || []) : [])
          .map((n) => String(n || "").trim().toLowerCase())
          .filter(Boolean)
      );

      const detected = [];
      const seen = new Set();
      let currentMain = "";

      skillEls.forEach((sk, idx) => {
        if (sk.getAttribute("enabled") === "false") return;
        const gemEls = Array.from(sk.querySelectorAll("Gem")).filter((g) => g.getAttribute("enabled") !== "false");
        if (!gemEls.length) return;

        const isMainGrp = idx + 1 === mainSocketGroup;
        const activeInGrp = [];
        let supportCount = 0;

        gemEls.forEach((g, gIdx) => {
          const name = (g.getAttribute("nameSpec") || g.getAttribute("skillId") || "").trim();
          if (!name) return;
          const gemId = g.getAttribute("gemId") || "";
          const skillId = g.getAttribute("skillId") || "";
          const isSupport =
            /SupportGem/i.test(gemId) ||
            /^Support/i.test(skillId) ||
            (gIdx > 0 && knownActive.size > 0 && !knownActive.has(name.toLowerCase()));
          if (isSupport) {
            supportCount += 1;
          } else {
            activeInGrp.push(name);
          }
        });

        const primaryName = activeInGrp[0] || (gemEls[0]?.getAttribute("nameSpec") || "").trim();
        if (!primaryName) return;
        if (isMainGrp && !currentMain) currentMain = primaryName;

        for (const nm of activeInGrp.length ? activeInGrp : [primaryName]) {
          const key = nm.toLowerCase();
          if (seen.has(key)) continue;
          seen.add(key);
          detected.push({
            name: nm,
            groupIndex: idx + 1,
            links: supportCount + 1,
            isCurrentMain: isMainGrp && nm === primaryName,
          });
        }
      });

      if (!detected.length) return null;
      return { currentMain: currentMain || detected[0].name, skills: detected };
    } catch {
      return null;
    }
  }

  async function syncDetectedSkills(rawSource, preserveSelection = true) {
    const raw = String(rawSource || "").trim();
    if (!raw) {
      resetTargetSkillPicker();
      return;
    }
    if (raw === lastParsedSource) return;
    const parsed = await parseActiveSkillsFromPob(raw);
    const wrap = $("optTargetSkillWrap");
    const sel = $("optTargetSkill");
    const hint = $("optTargetSkillHint");
    if (!wrap || !sel) return;
    if (!parsed || !parsed.skills.length) {
      resetTargetSkillPicker();
      return;
    }
    lastParsedSource = raw;
    const prevVal = preserveSelection ? (sel.value || "") : "";
    const autoLabel = parsed.currentMain
      ? `Auto (${parsed.currentMain} · PoB active group)`
      : "Auto-detect primary skill";
    const opts = [
      `<option value="">${esc(autoLabel)}</option>`,
      ...parsed.skills.map((s) => {
        const meta = [];
        if (s.isCurrentMain) meta.push("Current");
        if (s.links > 1) meta.push(`${s.links}-link`);
        const suffix = meta.length ? ` (${meta.join(" · ")})` : "";
        return `<option value="${esc(s.name)}">${esc(s.name)}${esc(suffix)}</option>`;
      }),
    ];
    sel.innerHTML = opts.join("");
    if (prevVal && parsed.skills.some((s) => s.name.toLowerCase() === prevVal.toLowerCase())) {
      const match = parsed.skills.find((s) => s.name.toLowerCase() === prevVal.toLowerCase());
      sel.value = match ? match.name : "";
    } else {
      sel.value = "";
    }
    if (hint) {
      hint.textContent = parsed.skills.length > 1
        ? `(${parsed.skills.length} active skills detected — pick one to lock & maximize)`
        : "(1 active skill detected)";
    }
    wrap.hidden = false;
  }

  function extractPobbId(raw) {
    const s = String(raw || "").trim();
    const m = /^(?:https?:\/\/)?(?:www\.)?pobb\.in\/([A-Za-z0-9_-]{4,32})(?:\/raw)?\/?(?:[?#].*)?$/i.exec(s);
    return m ? m[1] : null;
  }

  async function resolvePobSource(raw) {
    const pobbId = extractPobbId(raw);
    if (!pobbId) return { code: String(raw || "").trim(), pobbId: null };
    const resp = await fetch(`/api/pobb?id=${encodeURIComponent(pobbId)}`);
    const data = await resp.json().catch(() => null);
    if (!resp.ok || !data?.ok || !data?.code) {
      throw new Error(data?.error || `Could not fetch pobb.in/${pobbId}. Try copying the raw PoB code from pobb.in.`);
    }
    return { code: data.code.trim(), pobbId };
  }

  function hideSetupBox() {
    const box = $("optSetupBox");
    if (box) box.hidden = true;
  }

  function showSetupBox(res) {
    const box = $("optSetupBox");
    const msg = $("optSetupMsg");
    const skInp = $("optOverrideSkill");
    const skList = $("optSkillList");
    const ascSel = $("optOverrideAsc");
    if (!box) return;
    if (msg) msg.textContent = res.error || "This PoB2 export is missing skills/gear. Pick a Main Skill & Ascendancy to auto-fill.";
    if (skList && typeof getActiveSkills === "function") {
      const skills = getActiveSkills() || [];
      skList.innerHTML = skills.map((n) => `<option value="${esc(n)}"></option>`).join("");
    }
    if (skInp) skInp.value = res.suggested_skill || "";
    if (ascSel) {
      const ascs = Array.isArray(res.ascendancies) && res.ascendancies.length ? res.ascendancies : ["Tactician"];
      ascSel.innerHTML = ascs
        .map((a) => `<option value="${esc(a)}" ${a === res.suggested_ascendancy ? "selected" : ""}>${esc(a)}</option>`)
        .join("");
    }
    box.hidden = false;
    skInp?.focus();
  }

  const OPT_PRESETS = {
    tune: {
      supports: true,
      skillKit: false,
      tree: true,
      unlockKeystones: false,
      anoint: true,
      gear: false,
      leveling: false,
      minRespec: true,
    },
    max_skill: {
      supports: true,
      skillKit: true,
      tree: true,
      unlockKeystones: true,
      anoint: true,
      gear: false,
      leveling: true,
      minRespec: false,
    },
    full_overhaul: {
      supports: true,
      skillKit: true,
      tree: true,
      unlockKeystones: true,
      anoint: true,
      gear: true,
      leveling: true,
      minRespec: false,
    },
  };

  function getCheckboxState() {
    return {
      supports: $("optSupportsChk")?.checked !== false,
      skillKit: Boolean($("optSkillKitChk")?.checked),
      tree: $("optTreeChk")?.checked !== false,
      unlockKeystones: Boolean($("optUnlockKeystonesChk")?.checked),
      anoint: $("optAnointChk")?.checked !== false,
      gear: Boolean($("optGearChk")?.checked),
      leveling: Boolean($("optLevelingChk")?.checked),
      minRespec: Boolean($("optMinRespec")?.checked),
    };
  }

  function syncPresetUi() {
    const cur = getCheckboxState();
    let matchedKey = "";
    for (const [key, cfg] of Object.entries(OPT_PRESETS)) {
      if (Object.keys(cfg).every((k) => Boolean(cur[k]) === Boolean(cfg[k]))) {
        matchedKey = key;
        break;
      }
    }
    document.querySelectorAll(".meta-preset-btn[data-opt-preset]").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.optPreset === matchedKey);
    });
    const sumEl = $("optModeSummary");
    if (sumEl) {
      const active = [];
      if (cur.supports) active.push("Supports");
      if (cur.skillKit) active.push("Skill Kit");
      if (cur.tree) active.push(cur.unlockKeystones ? "Tree + Keystones/Asc" : "Tree");
      if (cur.anoint) active.push("Anoint");
      if (cur.gear) active.push("Gear & Uniques");
      if (cur.leveling) active.push("Act 1→95 Leveling");
      const gearPrefix = cur.gear ? "Slot-by-slot Gear Upgrades" : "Keeps your exact gear";
      sumEl.textContent = active.length
        ? `${gearPrefix} · optimizing ${active.join(", ")}`
        : "Select at least one option above to optimize";
    }
  }

  function applyOptPreset(key) {
    const cfg = OPT_PRESETS[key];
    if (!cfg) return;
    if ($("optSupportsChk")) $("optSupportsChk").checked = cfg.supports;
    if ($("optSkillKitChk")) $("optSkillKitChk").checked = cfg.skillKit;
    if ($("optTreeChk")) $("optTreeChk").checked = cfg.tree;
    if ($("optUnlockKeystonesChk")) $("optUnlockKeystonesChk").checked = cfg.unlockKeystones;
    if ($("optAnointChk")) $("optAnointChk").checked = cfg.anoint;
    if ($("optGearChk")) $("optGearChk").checked = cfg.gear;
    if ($("optLevelingChk")) $("optLevelingChk").checked = cfg.leveling;
    if ($("optMinRespec")) $("optMinRespec").checked = cfg.minRespec;
    syncPresetUi();
  }

  function spawnWorker() {
    if (worker) {
      try { worker.terminate(); } catch {}
    }
    workerReady = false;
    worker = new Worker("./meta-worker.js?v=10", { type: "module" });
    worker.onmessage = handleWorkerMsg;
    worker.onerror = (err) => {
      setRunning(false);
      showError(err?.message || "Browser optimizer worker crashed. Try refreshing.");
    };
  }

  function showError(msg) {
    const el = $("optError");
    if (!el) return;
    el.hidden = false;
    el.textContent = msg;
  }

  function clearError() {
    const el = $("optError");
    if (el) { el.hidden = true; el.textContent = ""; }
  }

  function setRunning(isRunning) {
    running = isRunning;
    const btnStart = $("btnStartBrowserOpt");
    const btnStop = $("btnStopBrowserOpt");
    const liveBar = $("optLiveBar");
    const liveDot = $("optLiveDot");
    if (btnStart) btnStart.disabled = isRunning;
    if (btnStop) btnStop.hidden = !isRunning;
    if (liveBar) liveBar.hidden = !isRunning;
    if (liveDot) liveDot.classList.toggle("is-done", !isRunning);
    if (isRunning) {
      startTs = performance.now();
      clearInterval(timerId);
      timerId = setInterval(() => {
        const el = $("optLiveElapsed");
        if (el) el.textContent = `${((performance.now() - startTs) / 1000).toFixed(1)}s`;
      }, 200);
    } else {
      clearInterval(timerId);
    }
  }

  function flashTile(id) {
    const el = $(id);
    if (!el) return;
    el.classList.remove("meta-tile-flash");
    void el.offsetWidth;
    el.classList.add("meta-tile-flash");
  }

  function renderLiveCurve() {
    const svg = $("optSparkSvg");
    if (!svg || liveCurve.length < 2) return;
    const W = 540, H = 124, padX = 14, padTop = 22, padBot = 14;
    const bestYs = liveCurve.map((p) => p.best);
    const minBest = Math.min(...bestYs), maxBest = Math.max(...bestYs);
    const saneCands = liveCurve.map((p) => p.cand).filter((v) => v >= minBest - Math.max(8, (maxBest - minBest) * 2));
    const minY = Math.min(minBest, ...(saneCands.length ? saneCands : [minBest])) - 0.4;
    const maxY = maxBest + Math.max(0.4, (maxBest - minBest) * 0.12);
    const spanY = Math.max(1.0, maxY - minY);
    const maxStep = Math.max(1, liveCurve.length - 1);
    const sx = (i) => padX + (i / maxStep) * (W - padX * 2);
    const sy = (y) => {
      const clamped = Math.max(minY, Math.min(maxY, y));
      return H - padBot - ((clamped - minY) / spanY) * (H - padTop - padBot);
    };

    const bestPath = liveCurve.map((p, i) => `${i ? "L" : "M"}${sx(i).toFixed(1)},${sy(p.best).toFixed(1)}`).join(" ");
    const areaPath = `${bestPath} L${sx(liveCurve.length - 1).toFixed(1)},${H - padBot} L${sx(0).toFixed(1)},${H - padBot} Z`;
    const candDots = liveCurve.map((p, i) => {
      const r = p.improved ? 4 : 2.1;
      const fill = p.improved ? "#ffe2aa" : "rgba(148,163,184,0.42)";
      return `<circle cx="${sx(i).toFixed(1)}" cy="${sy(p.cand).toFixed(1)}" r="${r}" fill="${fill}"/>`;
    }).join("");
    const last = liveCurve[liveCurve.length - 1];
    const lx = sx(liveCurve.length - 1).toFixed(1);
    const ly = sy(last.best).toFixed(1);

    svg.innerHTML = `
      <defs>
        <linearGradient id="metaSparkGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#eabe79" stop-opacity="0.32"/>
          <stop offset="100%" stop-color="#eabe79" stop-opacity="0"/>
        </linearGradient>
      </defs>
      <path d="${areaPath}" fill="url(#metaSparkGrad)"/>
      ${candDots}
      <path d="${bestPath}" fill="none" stroke="#eabe79" stroke-width="2.2"/>
      <circle cx="${lx}" cy="${ly}" r="5.5" fill="#ffe2aa" opacity="0.35"/>
      <circle cx="${lx}" cy="${ly}" r="3.2" fill="#ffe2aa"/>
      <text x="${W - 8}" y="13" text-anchor="end" fill="#ffe2aa" font-size="10.5" font-family="monospace">Best ${maxBest.toFixed(1)}</text>
    `;
  }

  function renderLiveFeed() {
    const el = $("optLiveFeed");
    if (!el) return;
    if (!liveFeed.length) {
      el.innerHTML = `<div class="meta-feed-empty">Evaluating support gems &amp; passive tree branches in Headless PoB2…</div>`;
      return;
    }
    el.innerHTML = liveFeed.slice(0, 8).map((item) => `
      <div class="meta-feed-row ${item.improved ? "is-best" : ""}">
        <span class="meta-feed-tag">${item.improved ? "✦ UPGRADE" : "·"}</span>
        <span class="meta-feed-msg">${esc(item.message)}</span>
        <span class="meta-feed-stat">${fmtNum(item.dps)} DPS · ${fmtNum(item.ehp)} EHP</span>
      </div>
    `).join("");
  }

  function updateLiveTiles(info) {
    const dpsEl = $("optLiveDps");
    const ehpEl = $("optLiveEhp");
    const scEl = $("optLiveScore");
    const stEl = $("optLiveStep");
    const dpsDeltaEl = $("optLiveDpsDelta");
    const ehpDeltaEl = $("optLiveEhpDelta");

    const curScore = Number(info.best_score || 0);
    const curDps = Number(info.dps || 0);
    const curEhp = Number(info.ehp || 0);
    const candDps = Number(info.cand_dps ?? curDps);
    const candEhp = Number(info.cand_ehp ?? curEhp);

    if (info.phase === "baseline" || !baselineStats) {
      baselineStats = { dps: curDps, ehp: curEhp, score: curScore };
      bestSoFar = { dps: curDps, ehp: curEhp, score: curScore };
    } else if (curScore > bestSoFar.score + 0.05) {
      bestSoFar = { dps: curDps, ehp: curEhp, score: curScore };
      flashTile("optTileDps");
      flashTile("optTileScore");
    }

    const base = baselineStats;
    const best = bestSoFar;
    if (dpsEl) dpsEl.textContent = fmtNum(best.dps);
    if (ehpEl) ehpEl.textContent = fmtNum(best.ehp);
    if (scEl) scEl.textContent = Number(best.score).toFixed(1);
    if (stEl) {
      stEl.textContent = info.phase === "skill_kit"
        ? `Skill Kit ${info.step}/${info.total}`
        : info.phase === "gear"
          ? `Gear ${info.step}/${info.total}`
          : info.phase === "supports"
            ? `Supports ${info.step}/${info.total}`
            : info.phase === "node_scan"
              ? `Node Scan ${info.step}/${info.total}`
              : info.phase === "pareto"
                ? `Global ${info.step}/${info.total}`
                : info.phase === "tree"
                  ? `Polish ${info.step}/${info.total}`
                  : info.phase === "anoint"
                    ? `Anoint ${info.step}/${info.total}`
                    : "Baseline";
    }
    const showTesting = info.phase === "skill_kit" || info.phase === "gear" || info.phase === "tree" || info.phase === "pareto" || info.phase === "anoint";
    if (dpsDeltaEl && base.dps > 0) {
      const pct = ((best.dps - base.dps) / base.dps) * 100;
      const deltaHtml = Math.abs(pct) < 0.1
        ? `<span class="meta-delta-flat">0%</span>`
        : `<span class="${pct > 0 ? "meta-delta-pos" : "meta-delta-neg"}">${pct > 0 ? "+" : ""}${pct.toFixed(1)}%</span>`;
      const testing = showTesting ? ` · test ${fmtNum(candDps)}` : "";
      dpsDeltaEl.innerHTML = `${deltaHtml}${testing}`;
    }
    if (ehpDeltaEl && base.ehp > 0) {
      const pct = ((best.ehp - base.ehp) / base.ehp) * 100;
      const deltaHtml = Math.abs(pct) < 0.1
        ? `<span class="meta-delta-flat">0%</span>`
        : `<span class="${pct > 0 ? "meta-delta-pos" : "meta-delta-neg"}">${pct > 0 ? "+" : ""}${pct.toFixed(1)}%</span>`;
      const testing = showTesting ? ` · test ${fmtNum(candEhp)}` : "";
      ehpDeltaEl.innerHTML = `${deltaHtml}${testing}`;
    }
  }

  function renderComparison(d) {
    const o = d.original, n = d.optimized, dl = d.deltas || {}, ch = d.changes || {};
    const os = o.stats || {}, ns = n.stats || {};
    const fmtWarn = (ws) =>
      Array.isArray(ws) && ws.length
        ? `<div class="meta-score-warns">${ws.map((w) => `<span class="meta-warn-pill">${esc(w)}</span>`).join("")}</div>`
        : "";
    const metrics = [
      ["Engine Score", `${Number(o.score).toFixed(1)}${fmtWarn(o.warnings)}`, `${Number(n.score).toFixed(1)}${fmtWarn(n.warnings)}`, dl.score, false, true],
      ["Effective DPS", fmtNum(os.dps), fmtNum(ns.dps), dl.dps, false, false],
      ["Total EHP", fmtNum(os.ehp), fmtNum(ns.ehp), dl.ehp, false, false],
      ["Life / ES", `${fmtNum(os.life)} / ${fmtNum(os.es)}`, `${fmtNum(ns.life)} / ${fmtNum(ns.es)}`, dl.ehp, false, false],
      ["Phys Max Hit", fmtNum(os.phys_max_hit), fmtNum(ns.phys_max_hit), dl.phys_max_hit, false, false],
      ["Ele Max Hit", fmtNum(os.ele_max_hit), fmtNum(ns.ele_max_hit), dl.ele_max_hit, false, false],
      ["Pinnacle 1st-Try %", `${os.boss_first_attempt_pct ?? os.boss_kill_pct}%`, `${ns.boss_first_attempt_pct ?? ns.boss_kill_pct}%`, dl.boss_first_attempt_pct ?? dl.boss_kill_pct, false, false],
      ["Pinnacle Kill Time", `${os.boss_ttk}s`, `${ns.boss_ttk}s`, dl.boss_ttk, true, false],
      ["T15 Maps / hr", `${os.maps_per_hour}`, `${ns.maps_per_hour}`, dl.maps_per_hour, false, false],
      ...(os.map_deathless_pct != null || ns.map_deathless_pct != null
        ? [["T15 Deathless %", `${os.map_deathless_pct ?? "—"}%`, `${ns.map_deathless_pct ?? "—"}%`, dl.map_deathless_pct ?? null, false, false]]
        : []),
      ...(os.hc_stress_passed != null || ns.hc_stress_passed != null
        ? [["HC Stress Test", os.hc_stress_passed ? "Pass" : "Fail", ns.hc_stress_passed ? "Pass" : "Fail", null, false, false]]
        : []),
      ["Resists (F/C/L/Ch)", `${os.fire_res}/${os.cold_res}/${os.lightning_res}/${os.chaos_res}`, `${ns.fire_res}/${ns.cold_res}/${ns.lightning_res}/${ns.chaos_res}`, null, false, false],
      ["Passives Used", `${o.passives_used} (+${o.asc_nodes_used} asc)`, `${n.passives_used} (+${n.asc_nodes_used} asc)`, null, false, false],
    ];

    const chips = (added, removed, empty) => {
      const out = [];
      (added || []).forEach((x) => out.push(`<span class="meta-chip meta-chip-add">+ ${esc(x)}</span>`));
      (removed || []).forEach((x) => out.push(`<span class="meta-chip meta-chip-rem">− ${esc(x)}</span>`));
      return out.length ? out.join("") : `<span class="meta-chip-empty">${empty}</span>`;
    };

    const notices = Array.isArray(d.notices) ? d.notices.filter(Boolean) : [];
    const skillKitUsed = Boolean($("optSkillKitChk")?.checked);
    const gearUsed = Boolean($("optGearChk")?.checked);
    const gearChanges = Array.isArray(ch.gear_changes) ? ch.gear_changes : [];
    const hasSkillKitChanges = Boolean(
      (ch.spirit_added && ch.spirit_added.length) ||
      (ch.spirit_removed && ch.spirit_removed.length) ||
      (ch.skills_added && ch.skills_added.length) ||
      (ch.skills_removed && ch.skills_removed.length) ||
      skillKitUsed
    );
    const hasGearDiff = Boolean(gearChanges.length || gearUsed);
    const convergeTip = (!d.improved && (!skillKitUsed || !gearUsed))
      ? `<div class="meta-notice-bar"><strong>Want bigger gains?</strong> Try the <b>${!skillKitUsed ? "Max Out Skill" : "Full Overhaul"}</b> preset above${!gearUsed ? " (or enable <b>Gear &amp; Uniques</b>)" : ""} to unlock Spirit buffs, debuffs, full tree respec, and gear upgrades for <b>${esc(n.main_skill)}</b>.</div>`
      : "";
    const resultEl = $("optComparison");
    resultEl.hidden = false;
    resultEl.innerHTML = `
      ${notices.length ? `<div class="meta-notice-bar"><strong>Smart Import Notes:</strong> ${esc(notices.join(" · "))}</div>` : ""}
      ${convergeTip}
      <div class="meta-cmp-banner">
        <div>
          <div class="meta-cmp-headline">
            <span class="meta-pill ${d.improved ? "meta-pill-green" : "meta-pill-gold"}">${d.improved ? "Optimized" : "Already Strong"}</span>
            <strong>${esc(n.ascendancy_name || n.class_name)} — ${esc(n.main_skill)}</strong>
            <span class="meta-cmp-meta">${d.elapsed_seconds}s · ${ch.respec_points || 0} respec pts · 100% browser WASM</span>
          </div>
          <div class="meta-cmp-deltas">
            DPS ${fmtDelta(dl.dps)} · EHP ${fmtDelta(dl.ehp)} · Score ${fmtDelta(dl.score)} · Maps/hr ${fmtDelta(dl.maps_per_hour)}
          </div>
        </div>
        <div class="meta-cmp-actions">
          <button type="button" class="btn btn-sm btn-gold" id="btnCopyBrowserOptPob">Copy Optimized PoB2</button>
          <button type="button" class="btn btn-sm btn-cyan" id="btnViewBrowserOptTree">${lastSavedId ? "Saved · Inspect" : "Save &amp; Inspect"}</button>
          <button type="button" class="btn btn-sm" id="btnBrowserOptAgain">Optimize Deeper →</button>
        </div>
      </div>

      <div class="meta-cmp-table-wrap">
        <table class="meta-cmp-table">
          <thead>
            <tr>
              <th>Metric</th>
              <th class="num">${esc(o.label || "Original")}</th>
              <th class="num">M.E.T.A. Optimized</th>
              <th class="num">Delta</th>
            </tr>
          </thead>
          <tbody>
            ${metrics.map(([lbl, a, b, dlObj, inv, isHtml]) => `
              <tr>
                <td><b>${esc(lbl)}</b></td>
                <td class="num muted">${isHtml ? a : esc(a)}</td>
                <td class="num strong">${isHtml ? b : esc(b)}</td>
                <td class="num">${dlObj ? fmtDelta(dlObj, inv) : '<span class="meta-delta-flat">—</span>'}</td>
              </tr>
            `).join("")}
          </tbody>
        </table>
      </div>

      <div class="meta-diff-grid">
        <div class="meta-diff-card">
          <h4>Support Gems Diff</h4>
          <div class="meta-diff-chips">${chips(ch.supports_added, ch.supports_removed, "No support changes — current links kept.")}</div>
          <div class="meta-diff-note"><b>Active Links:</b> ${esc((n.supports || []).join(", ") || "None")}</div>
        </div>
        <div class="meta-diff-card">
          <h4>Passive Tree Diff (${ch.respec_points || 0} Respec · +${ch.nodes_added_count || 0} / −${ch.nodes_removed_count || 0})</h4>
          <div class="meta-diff-chips">${chips([...(ch.keystones_added || []), ...(ch.notables_added || [])], [...(ch.keystones_removed || []), ...(ch.notables_removed || [])], "No notable/keystone changes — original tree kept.")}</div>
        </div>
        ${hasSkillKitChanges ? `
          <div class="meta-diff-card" style="grid-column: 1 / -1;">
            <h4>Skill Kit Diff (Spirit Buffs &amp; Utility / Debuffs)</h4>
            <div class="meta-diff-chips">${chips(
              [...(ch.spirit_added || []).map((x) => `Spirit: ${x}`), ...(ch.skills_added || [])],
              [...(ch.spirit_removed || []).map((x) => `Spirit: ${x}`), ...(ch.skills_removed || [])],
              "No Spirit or utility skill changes — existing skill kit kept."
            )}</div>
            <div class="meta-diff-note"><b>Active Spirit Buffs:</b> ${esc((n.spirit_gems || []).join(", ") || "None")}</div>
          </div>
        ` : ""}
        ${hasGearDiff ? `
          <div class="meta-diff-card" style="grid-column: 1 / -1;">
            <h4>Gear &amp; Uniques Diff (${gearChanges.length} slot${gearChanges.length === 1 ? "" : "s"} upgraded)</h4>
            ${gearChanges.length
              ? `<div class="meta-gear-diff-list">${gearChanges.map((g) => `
                  <div class="meta-gear-diff-row">
                    <span class="meta-gear-slot-tag">${esc(g.slot)}</span>
                    <span class="meta-chip meta-chip-rem">− ${esc(g.before)}</span>
                    <span class="meta-chip meta-chip-add">+ ${g.rarity === "UNIQUE" ? "Unique: " : ""}${esc(g.after)}</span>
                  </div>
                `).join("")}</div>`
              : `<div class="meta-diff-chips"><span class="meta-chip-empty">Your existing gear already beats or matches every tested upgrade in this budget tier.</span></div>`
            }
          </div>
        ` : ""}
        ${(ch.anoint_before || ch.anoint_after) ? `
          <div class="meta-diff-card" style="grid-column: 1 / -1;">
            <h4>Amulet Anoint Diff</h4>
            <div class="meta-diff-chips">
              ${ch.anoint_after && ch.anoint_after !== ch.anoint_before
                ? `${ch.anoint_before ? `<span class="meta-chip meta-chip-rem">− Allocates ${esc(ch.anoint_before)}</span>` : ""}<span class="meta-chip meta-chip-add">+ Allocates ${esc(ch.anoint_after)}</span>`
                : `<span class="meta-chip-empty">Kept current anoint: Allocates ${esc(ch.anoint_after || ch.anoint_before)}</span>`
              }
            </div>
          </div>
        ` : ""}
      </div>
    `;

    $("btnCopyBrowserOptPob")?.addEventListener("click", async () => {
      if (!lastResult?.optimized?.pob_code) return;
      await copyText(lastResult.optimized.pob_code);
      showToast("Copied optimized PoB2 share code!");
    });
    $("btnViewBrowserOptTree")?.addEventListener("click", async () => {
      if (!lastResult?.optimized?.pob_code || !onImportOptimized) return;
      const opt = lastResult.optimized;
      const title = `${opt.main_skill} (M.E.T.A. Optimized)`;
      closeModal("optimizerModal");
      const sid = await onImportOptimized(opt.pob_code, title, lastSavedId, opt, sourceBuildId);
      if (sid) {
        lastSavedId = sid;
        const btn = $("btnViewBrowserOptTree");
        if (btn) btn.textContent = "Saved · Inspect";
      }
    });
    $("btnBrowserOptAgain")?.addEventListener("click", () => {
      if (!lastResult?.optimized?.pob_code) return;
      deeperPassCount += 1;
      $("optPobInput").value = lastResult.optimized.pob_code;
      syncDetectedSkills(lastResult.optimized.pob_code, true);
      const depthEl = $("optDepth");
      const minRespecEl = $("optMinRespec");
      const relaxedRespec = Boolean(minRespecEl && minRespecEl.checked);
      if (relaxedRespec) {
        minRespecEl.checked = false;
        syncPresetUi();
      }
      if (depthEl && depthEl.value !== "max_out") {
        depthEl.value = "max_out";
        showToast(relaxedRespec
          ? "Switched to Max Out & unlocked full tree respec for deeper pass!"
          : "Switched to Max Out on your upgraded build!");
      } else {
        showToast(relaxedRespec
          ? "Unlocked full tree respec + fresh search seed for deeper pass!"
          : `Running deeper Max Out pass #${deeperPassCount + 1} with a fresh search seed!`);
      }
      startOptimize({ isDeeperPass: true });
    });
  }

  function handleWorkerMsg(ev) {
    const msg = ev.data || {};
    if (msg.type === "boot_progress") {
      const wrap = $("optBootWrap");
      if (wrap) wrap.hidden = false;
      const fill = $("optBootFill");
      if (fill) fill.style.width = `${Math.max(4, Math.min(100, msg.pct || 0))}%`;
      if ($("optBootLabel")) $("optBootLabel").textContent = msg.label || "Loading M.E.T.A.…";
      if ($("optBootDetail")) $("optBootDetail").textContent = msg.detail || "";
    } else if (msg.type === "ready") {
      workerReady = true;
      const mf = msg.manifest || {};
      const badge = $("optRuntimeBadge");
      if (badge) {
        badge.textContent = `Browser WASM Ready · PoB2 ${(mf.treeVersion || "1_0").replace("_", ".")} (${mf.pobChannel || "preview"})`;
      }
      setTimeout(() => {
        const wrap = $("optBootWrap");
        if (wrap) wrap.hidden = true;
      }, 650);
    } else if (msg.type === "progress") {
      const liveStatus = $("optLiveStatus");
      const text = msg.message || "";
      if (liveStatus) liveStatus.textContent = text;
      const stEl = $("optLiveStep");
      if (stEl && text) {
        const low = text.toLowerCase();
        if (low.includes("decoding")) stEl.textContent = "Baseline…";
        else if (low.includes("skill kit")) stEl.textContent = "Skill Kit…";
        else if (low.includes("gear")) stEl.textContent = "Gear…";
        else if (low.includes("support")) stEl.textContent = "Supports…";
        else if (low.includes("finalizing")) stEl.textContent = "Finalizing…";
        else if (low.includes("anoint")) stEl.textContent = "Anoints…";
        else if (low.includes("leveling")) stEl.textContent = "Leveling…";
        else if (low.includes("benchmark")) stEl.textContent = "Simulating…";
      }
    } else if (msg.type === "step") {
      const info = msg.info || {};
      const arena = $("optLiveArena");
      if (arena) arena.hidden = false;
      if (info.phase === "baseline" && info.original) {
        const sub = $("optSubtitle");
        const ascNm = info.original.ascendancy_name || info.original.class_name || "";
        const skNm = info.original.main_skill || "";
        if (sub && ascNm && skNm) {
          sub.textContent = `Optimizing: ${ascNm} — ${skNm} · Keeps your exact gear (Supports + Passive Tree + Anoint) 100% locally in your browser.`;
        }
      }
      updateLiveTiles(info);
      if (info.phase !== "node_scan") {
        const monotonicBest = bestSoFar ? bestSoFar.score : Number(info.best_score || 0);
        liveCurve.push({ best: monotonicBest, cand: Number(info.cand_score || 0), improved: !!info.improved && Number(info.best_score || 0) >= monotonicBest - 0.01 });
        if (info.message) {
          liveFeed.unshift({ message: info.message, dps: info.dps, ehp: info.ehp, improved: !!info.improved && Number(info.best_score || 0) >= monotonicBest - 0.01 });
        }
        renderLiveCurve();
        renderLiveFeed();
      }
    } else if (msg.type === "result") {
      setRunning(false);
      const res = msg.result;
      if (!res || !res.ok) {
        if (!liveCurve.length && $("optLiveArena")) $("optLiveArena").hidden = true;
        if (res?.needs_setup) {
          clearError();
          showSetupBox(res);
          return;
        }
        showError(res?.error || "Optimization failed.");
        return;
      }
      hideSetupBox();
      lastResult = res;
      if ($("optLiveStatus")) {
        $("optLiveStatus").textContent = res.improved
          ? `Finished in ${res.elapsed_seconds}s — upgraded build ready!`
          : `Finished in ${res.elapsed_seconds}s — your build is already strong!`;
      }
      if ($("optLiveDps")) $("optLiveDps").textContent = fmtNum(res.optimized?.stats?.dps);
      if ($("optLiveEhp")) $("optLiveEhp").textContent = fmtNum(res.optimized?.stats?.ehp);
      if ($("optLiveScore")) $("optLiveScore").textContent = Number(res.optimized?.score || 0).toFixed(1);
      if ($("optLiveStep")) $("optLiveStep").textContent = "Complete";
      if ($("optLiveDpsDelta")) $("optLiveDpsDelta").innerHTML = fmtDelta(res.deltas?.dps);
      if ($("optLiveEhpDelta")) $("optLiveEhpDelta").innerHTML = fmtDelta(res.deltas?.ehp);
      renderComparison(res);
      showToast(res.improved ? `Optimized in ${res.elapsed_seconds}s!` : `Check complete (${res.elapsed_seconds}s)`);
    } else if (msg.type === "error") {
      setRunning(false);
      const wrap = $("optBootWrap");
      if (wrap) wrap.hidden = true;
      if (!liveCurve.length && $("optLiveArena")) $("optLiveArena").hidden = true;
      const rawErr = String(msg.error || "Unknown browser optimizer error.");
      const isCdnErr = /dynamically imported module|failed to fetch|networkerror|load failed/i.test(rawErr);
      showError(
        isCdnErr
          ? `Could not download the Python WASM runtime from CDN (tried 3 mirrors). Tap Start Live Optimization to retry, or switch off strict ad/script blockers / try another browser. (${rawErr})`
          : rawErr
      );
    }
  }

  async function startOptimize(overrides = null) {
    clearError();
    if (!overrides) hideSetupBox();
    const rawSource = ($("optPobInput")?.value || "").trim();
    if (!rawSource) {
      showError("Paste a Path of Building 2 share code, XML, or pobb.in link first.");
      return;
    }
    let source = rawSource;
    if (extractPobbId(rawSource)) {
      const liveArena = $("optLiveArena");
      if (liveArena) liveArena.hidden = false;
      if ($("optLiveStatus")) $("optLiveStatus").textContent = "Fetching PoB2 build from pobb.in…";
      setRunning(true);
      try {
        const fetched = await resolvePobSource(rawSource);
        source = fetched.code;
        if ($("optPobInput")) $("optPobInput").value = source;
        await syncDetectedSkills(source, true);
        if ($("optSubtitle") && fetched.pobbId) {
          $("optSubtitle").textContent = `Loaded from pobb.in/${fetched.pobbId} · Optimizes your exact gear (or auto-fills missing gear/ascendancy) 100% in your browser.`;
        }
      } catch (err) {
        setRunning(false);
        if ($("optLiveArena")) $("optLiveArena").hidden = true;
        showError(err?.message || "Failed to fetch pobb.in link.");
        return;
      }
    }

    if (!worker) spawnWorker();
    liveCurve = [];
    liveFeed = [];
    baselineStats = null;
    bestSoFar = null;
    lastSavedId = null;
    if ($("optLiveDps")) $("optLiveDps").textContent = "—";
    if ($("optLiveEhp")) $("optLiveEhp").textContent = "—";
    if ($("optLiveScore")) $("optLiveScore").textContent = "—";
    if ($("optLiveStep")) $("optLiveStep").textContent = "Starting…";
    if ($("optLiveDpsDelta")) $("optLiveDpsDelta").textContent = "—";
    if ($("optLiveEhpDelta")) $("optLiveEhpDelta").textContent = "—";
    if ($("optSparkSvg")) {
      $("optSparkSvg").innerHTML = `<text x="270" y="66" text-anchor="middle" fill="#8892a4" font-size="12">Live evolution curve appears as PoB2 evaluates steps…</text>`;
    }
    $("optComparison").hidden = true;
    $("optLiveArena").hidden = false;
    $("optLiveStatus").textContent = workerReady ? "Evaluating original PoB2 build…" : "Loading M.E.T.A. Browser Engine (cached locally after first run)…";
    if (!workerReady) $("optBootWrap").hidden = false;
    renderLiveFeed();
    setRunning(true);

    const depthPreset = $("optDepth")?.value || "max_out";
    const depthCfg = depthPreset === "quick"
      ? { tree_iterations: 15, use_node_power: false, two_round: false }
      : { tree_iterations: 60, use_node_power: true, two_round: true };
    const targetSkill = (overrides?.mainSkill || ($("optTargetSkill")?.value || "")).trim();
    if (!overrides?.isDeeperPass) deeperPassCount = 0;
    const rngSeed = deeperPassCount > 0 ? (42 + deeperPassCount * 97) : 42;

    worker.postMessage({
      type: "optimize",
      params: {
        source,
        playstyle: $("optPlaystyle")?.value || "softcore",
        budget: $("optBudget")?.value || "endgame",
        tree_iterations: depthCfg.tree_iterations,
        use_node_power: depthCfg.use_node_power,
        two_round: depthCfg.two_round,
        optimize_supports: $("optSupportsChk")?.checked !== false,
        optimize_tree: $("optTreeChk")?.checked !== false,
        optimize_anoint: $("optAnointChk")?.checked !== false,
        optimize_skill_kit: Boolean($("optSkillKitChk")?.checked),
        optimize_gear: Boolean($("optGearChk")?.checked),
        build_leveling: Boolean($("optLevelingChk")?.checked),
        unlock_keystones_ascendancy: Boolean($("optUnlockKeystonesChk")?.checked),
        respec_penalty: $("optMinRespec")?.checked ? 0.22 : 0.0,
        rng_seed: rngSeed,
        auto_fill_missing: true,
        override_main_skill: targetSkill,
        override_ascendancy: overrides?.ascendancy || "",
      },
    });
  }

  function stopOptimize() {
    if (!running) return;
    spawnWorker();
    setRunning(false);
    if ($("optLiveStatus")) $("optLiveStatus").textContent = "Optimization cancelled.";
    showToast("Stopped browser optimization.");
  }

  function clearOptimizer(focusInput = false) {
    if (running) stopOptimize();
    clearError();
    hideSetupBox();
    if ($("optPobInput")) $("optPobInput").value = "";
    liveCurve = [];
    liveFeed = [];
    baselineStats = null;
    bestSoFar = null;
    lastResult = null;
    lastSavedId = null;
    sourceBuildId = null;
    deeperPassCount = 0;
    resetTargetSkillPicker();
    if ($("optLiveArena")) $("optLiveArena").hidden = true;
    if ($("optComparison")) {
      $("optComparison").hidden = true;
      $("optComparison").innerHTML = "";
    }
    const sub = $("optSubtitle");
    if (sub) {
      sub.textContent = "Runs real Headless Path of Building 2 + M.E.T.A. 100% client-side in WebAssembly (zero install, zero server).";
    }
    if (focusInput) $("optPobInput")?.focus();
  }

  function openWithCode(pobCode, label = "", autoStart = false, srcBuildId = null) {
    const incoming = (pobCode || "").trim();
    const current = ($("optPobInput")?.value || "").trim();
    if (!running && (!incoming || incoming !== current)) {
      clearOptimizer(false);
    } else {
      clearError();
    }
    sourceBuildId = srcBuildId || null;
    if ($("optPobInput")) $("optPobInput").value = incoming;
    if (incoming) syncDetectedSkills(incoming, false);
    else resetTargetSkillPicker();
    const sub = $("optSubtitle");
    if (sub) {
      sub.textContent = label
        ? `Loaded: ${label} · Optimizes your exact gear (Supports + Passive Tree + Anoint) 100% locally in your browser.`
        : "Runs real Headless Path of Building 2 + M.E.T.A. 100% client-side in WebAssembly (zero install, zero server).";
    }
    openModal("optimizerModal");
    if (autoStart && incoming) startOptimize();
  }

  document.querySelectorAll(".meta-preset-btn[data-opt-preset]").forEach((btn) => {
    btn.addEventListener("click", () => applyOptPreset(btn.dataset.optPreset));
  });
  ["optSupportsChk", "optSkillKitChk", "optTreeChk", "optUnlockKeystonesChk", "optAnointChk", "optGearChk", "optLevelingChk", "optMinRespec"].forEach((id) => {
    $(id)?.addEventListener("change", syncPresetUi);
  });
  syncPresetUi();

  $("btnClearBrowserOpt")?.addEventListener("click", () => clearOptimizer(true));
  $("optPobInput")?.addEventListener("input", () => {
    deeperPassCount = 0;
    sourceBuildId = null;
    const sub = $("optSubtitle");
    if (sub && sub.textContent?.startsWith("Loaded:")) {
      sub.textContent = "Custom PoB2 import · Optimizes your exact gear (Supports + Passive Tree + Anoint) 100% locally in your browser.";
    }
    clearTimeout(skillParseTimer);
    skillParseTimer = setTimeout(() => {
      syncDetectedSkills($("optPobInput")?.value || "", true);
    }, 180);
  });
  $("btnStartBrowserOpt")?.addEventListener("click", () => startOptimize());
  $("btnStopBrowserOpt")?.addEventListener("click", stopOptimize);
  $("btnOptAutoFillRun")?.addEventListener("click", () => {
    const sk = ($("optOverrideSkill")?.value || "").trim();
    if (!sk) {
      showError("Pick or type a Main Skill name first (e.g. Permafrost Bolts).");
      $("optOverrideSkill")?.focus();
      return;
    }
    const asc = ($("optOverrideAsc")?.value || "").trim();
    hideSetupBox();
    startOptimize({ mainSkill: sk, ascendancy: asc });
  });

  return { openWithCode, startOptimize, clearOptimizer, resolvePobSource };
}
