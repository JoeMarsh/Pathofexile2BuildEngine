/**
 * Interactive Path of Exile 2 (1.0) Passive Tree & Ascendancy Constellation Renderer.
 * Supports HiDPI Canvas pan/zoom, orbital curved edges, Weapon Set 1/2 split,
 * Ascendancy spotlight, Keystone/Jewel/Anoint highlights, Compare overlay diff,
 * unlockConstraint / variantRequirement gating (e.g. Oracle's The Unseen Path),
 * and pre-baked ultra-fast mini card thumbnails.
 */

export function isNodeVisibleForBuild(nid, nd, build, allocSet) {
  if (!nd) return false;
  if (nd.uca && (!build || build.ascendancy !== nd.uca)) return false;
  if (nd.uc && (!allocSet || !nd.uc.every((reqId) => allocSet.has(reqId)))) return false;
  if (nd.vr) {
    if (!allocSet || !allocSet.has(nd.vr[0])) return false;
    if (nd.vr[1] && !allocSet.has(Number(nid))) {
      const chosen = build && build.attrChoices && Number(build.attrChoices[String(nd.vr[0])]);
      if (chosen && chosen !== nd.vr[1]) return false;
    }
  }
  return true;
}

export function resolveNodeForBuild(node, build, nid = null) {
  if (!node) return null;
  let name = node.n || "";
  let stats = node.s || [];
  let isNotable = node.t === "n";
  if (node.sw && build) {
    const sw = node.sw[build.ascendancy] || node.sw[build.className];
    if (sw) {
      name = sw.n || name;
      stats = sw.s || stats;
      isNotable = !!sw.isNotable;
    }
  }
  const nidKey = nid !== null && nid !== undefined ? String(nid) : null;
  const rawChoice = nidKey && build && build.attrChoices ? Number(build.attrChoices[nidKey] || 0) : 0;
  if (node.ao && node.ao.length) {
    const opt = rawChoice ? node.ao.find((o) => o.i === rawChoice) : null;
    if (opt) {
      name = opt.n || name;
      if (opt.s && opt.s.length) stats = opt.s;
    }
  } else if (node.vo && node.vo.length) {
    let opt = rawChoice ? node.vo.find((v) => v.e === rawChoice || v.i === rawChoice) : null;
    if (!opt && nidKey && build) {
      const nidNum = Number(nidKey);
      const isAlloc =
        (build.mainNodes && build.mainNodes.includes(nidNum)) ||
        (build.ws1Nodes && build.ws1Nodes.includes(nidNum)) ||
        (build.ws2Nodes && build.ws2Nodes.includes(nidNum)) ||
        (build.ascNodes && build.ascNodes.includes(nidNum));
      if (isAlloc) opt = node.vo[0];
    }
    if (opt) {
      name = opt.n ? `${name} (${opt.n})` : name;
      if (opt.s && opt.s.length) stats = opt.s;
    } else if (!stats.length) {
      stats = node.vo
        .map((v) => (v.n ? `${v.n}: ${(v.s || []).join("; ")}` : (v.s || []).join("; ")))
        .filter(Boolean);
    }
  }
  return { name, stats, isNotable };
}

function drawEdgePath(ctx, n1, n2, orbit, orbitRadii) {
  const x1 = n1.x;
  const y1 = n1.y;
  const x2 = n2.x;
  const y2 = n2.y;
  if (orbit && orbit !== 0) {
    const r = orbitRadii[Math.abs(orbit)];
    if (r) {
      const dx = x2 - x1;
      const dy = y2 - y1;
      const dist = Math.hypot(dx, dy);
      if (dist > 1e-2 && dist < r * 2) {
        const perp = Math.sqrt(Math.max(0, r * r - (dist * dist) / 4)) * (orbit > 0 ? 1 : -1);
        const cx = x1 + dx / 2 + perp * (dy / dist);
        const cy = y1 + dy / 2 - perp * (dx / dist);
        const a1 = Math.atan2(y1 - cy, x1 - cx);
        const a2 = Math.atan2(y2 - cy, x2 - cx);
        let diff = ((a2 - a1 + Math.PI) % (Math.PI * 2)) - Math.PI;
        if (diff < -Math.PI) diff += Math.PI * 2;
        ctx.moveTo(x1, y1);
        ctx.arc(cx, cy, r, a1, a1 + diff, diff < 0);
        return;
      }
    }
  }
  ctx.moveTo(x1, y1);
  ctx.lineTo(x2, y2);
}

function drawDiamond(ctx, x, y, r) {
  ctx.beginPath();
  ctx.moveTo(x, y - r);
  ctx.lineTo(x + r, y);
  ctx.lineTo(x, y + r);
  ctx.lineTo(x - r, y);
  ctx.closePath();
}

function drawHexagon(ctx, x, y, r) {
  ctx.beginPath();
  for (let i = 0; i < 6; i++) {
    const a = (Math.PI / 3) * i - Math.PI / 6;
    const px = x + Math.cos(a) * r;
    const py = y + Math.sin(a) * r;
    if (i === 0) ctx.moveTo(px, py);
    else ctx.lineTo(px, py);
  }
  ctx.closePath();
}

// Pre-baked offscreen mini silhouette cache keyed by pixel size
const _MINI_BG_CACHE = new Map();

function getMiniBackground(topo, widthPx, heightPx) {
  const key = `${widthPx}x${heightPx}`;
  if (_MINI_BG_CACHE.has(key)) return _MINI_BG_CACHE.get(key);

  const off = document.createElement("canvas");
  off.width = widthPx;
  off.height = heightPx;
  const ctx = off.getContext("2d");

  const [minX, maxX, minY, maxY] = topo.mainBounds;
  const pad = 1100;
  const spanX = maxX - minX + pad * 2;
  const spanY = maxY - minY + pad * 2;
  const scale = Math.min(widthPx / spanX, heightPx / spanY);
  const cx = (minX + maxX) / 2;
  const cy = (minY + maxY) / 2;

  ctx.save();
  ctx.translate(widthPx / 2, heightPx / 2);
  ctx.scale(scale, scale);
  ctx.translate(-cx, -cy);

  ctx.beginPath();
  for (const edge of topo.edges) {
    const n1 = topo.nodes[String(edge[0])];
    const n2 = topo.nodes[String(edge[1])];
    if (!n1 || !n2 || n1.a || n2.a || n1.uc || n2.uc || n1.vr || n2.vr) continue;
    drawEdgePath(ctx, n1, n2, edge[2] || 0, topo.orbitRadii);
  }
  ctx.strokeStyle = "rgba(124, 138, 163, 0.22)";
  ctx.lineWidth = Math.max(1.0 / scale, 22);
  ctx.stroke();

  ctx.fillStyle = "rgba(148, 163, 184, 0.24)";
  for (const nid in topo.nodes) {
    const nd = topo.nodes[nid];
    if (nd.a || nd.uc || nd.vr) continue;
    const r = nd.t === "k" ? 170 : nd.t === "n" ? 95 : 42;
    ctx.beginPath();
    ctx.arc(nd.x, nd.y, r, 0, Math.PI * 2);
    ctx.fill();
  }
  ctx.restore();

  _MINI_BG_CACHE.set(key, { canvas: off, scale, cx, cy });
  return _MINI_BG_CACHE.get(key);
}

export function renderMiniTreeCanvas(canvas, topo, build) {
  if (!canvas || !topo || !build) return;
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const cssW = canvas.clientWidth || 84;
  const cssH = canvas.clientHeight || 84;
  const w = Math.round(cssW * dpr);
  const h = Math.round(cssH * dpr);
  if (canvas.width !== w || canvas.height !== h) {
    canvas.width = w;
    canvas.height = h;
  }
  const ctx = canvas.getContext("2d");
  ctx.clearRect(0, 0, w, h);

  const bg = getMiniBackground(topo, w, h);
  ctx.drawImage(bg.canvas, 0, 0);

  const mainSet = new Set(build.mainNodes || []);
  const ascSet = new Set(build.ascNodes || []);
  const ws1Set = new Set(build.ws1Nodes || []);
  const ws2Set = new Set(build.ws2Nodes || []);
  const allocSet = new Set([...mainSet, ...ws1Set, ...ws2Set]);
  const fullAllocSet = new Set([...allocSet, ...ascSet]);

  ctx.save();
  ctx.translate(w / 2, h / 2);
  ctx.scale(bg.scale, bg.scale);
  ctx.translate(-bg.cx, -bg.cy);

  // Allocated edges
  ctx.lineCap = "round";
  ctx.beginPath();
  for (const edge of topo.edges) {
    const a = edge[0];
    const b = edge[1];
    if (!allocSet.has(a) || !allocSet.has(b)) continue;
    const n1 = topo.nodes[String(a)];
    const n2 = topo.nodes[String(b)];
    if (!n1 || !n2 || n1.a || n2.a) continue;
    if (!isNodeVisibleForBuild(a, n1, build, fullAllocSet) || !isNodeVisibleForBuild(b, n2, build, fullAllocSet)) continue;
    drawEdgePath(ctx, n1, n2, edge[2] || 0, topo.orbitRadii);
  }
  ctx.strokeStyle = "rgba(247, 218, 146, 0.85)";
  ctx.lineWidth = Math.max(1.4 / bg.scale, 80);
  ctx.stroke();

  // Allocated nodes
  for (const nid of allocSet) {
    const nd = topo.nodes[String(nid)];
    if (!nd || nd.a || !isNodeVisibleForBuild(nid, nd, build, fullAllocSet)) continue;
    let color = "#f7da92";
    if (ws1Set.has(nid) && !ws2Set.has(nid)) color = "#fb7185";
    else if (ws2Set.has(nid) && !ws1Set.has(nid)) color = "#38bdf8";
    const rad = nd.t === "k" ? 240 : nd.t === "n" ? 150 : nd.t === "j" ? 175 : 95;
    ctx.fillStyle = color;
    ctx.beginPath();
    ctx.arc(nd.x, nd.y, rad, 0, Math.PI * 2);
    ctx.fill();
  }

  // Anoint ring
  if (build.anointNodeId) {
    const and = topo.nodes[String(build.anointNodeId)];
    if (and) {
      ctx.strokeStyle = "#c084fc";
      ctx.lineWidth = Math.max(1.5 / bg.scale, 90);
      ctx.beginPath();
      ctx.arc(and.x, and.y, 260, 0, Math.PI * 2);
      ctx.stroke();
    }
  }
  ctx.restore();
}

export class PassiveTreeCanvas {
  constructor(canvas, topo, options = {}) {
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this.topo = topo;
    this.onHoverNode = options.onHoverNode || (() => {});
    this.statsHud = options.statsHud;
    this.build = null;
    this.compareBuildB = null;
    this.camX = 0;
    this.camY = 0;
    this.scale = 0.03;
    this.mode = "fit";
    this.showWsSplit = true;
    this.showLabels = true;
    this.searchQuery = "";
    this.highlightNodeId = null;
    this.pulseUntil = 0;
    this.hoveredNodeId = null;

    this._dragging = false;
    this._lastPtr = { x: 0, y: 0 };
    this._raf = null;

    this._nodeIds = Object.keys(topo.nodes);
    this._bindEvents();
  }

  _bindEvents() {
    this._ro = new ResizeObserver(() => {
      if (!this.canvas.clientWidth || !this.canvas.clientHeight) return;
      this._resize();
      if (this.build && !this._manualCamera) this.setCameraMode(this.mode);
    });
    this._ro.observe(this.canvas.parentElement || this.canvas);

    this.canvas.addEventListener("wheel", (e) => {
      e.preventDefault();
      const rect = this.canvas.getBoundingClientRect();
      const px = e.clientX - rect.left;
      const py = e.clientY - rect.top;
      const factor = e.deltaY < 0 ? 1.18 : 1 / 1.18;
      this.zoomAt(px, py, factor);
    }, { passive: false });

    this.canvas.addEventListener("pointerdown", (e) => {
      this._dragging = true;
      this._lastPtr = { x: e.clientX, y: e.clientY };
      this.canvas.setPointerCapture(e.pointerId);
    });

    this.canvas.addEventListener("pointermove", (e) => {
      const rect = this.canvas.getBoundingClientRect();
      const px = e.clientX - rect.left;
      const py = e.clientY - rect.top;
      if (this._dragging) {
        const dx = e.clientX - this._lastPtr.x;
        const dy = e.clientY - this._lastPtr.y;
        if (dx || dy) this._manualCamera = true;
        this._lastPtr = { x: e.clientX, y: e.clientY };
        this.camX -= dx / this.scale;
        this.camY -= dy / this.scale;
        this.requestDraw();
        this.onHoverNode(null, 0, 0);
        return;
      }
      this._hitTest(px, py, e.clientX, e.clientY);
    });

    const endDrag = () => {
      this._dragging = false;
    };
    this.canvas.addEventListener("pointerup", endDrag);
    this.canvas.addEventListener("pointerleave", () => {
      this._dragging = false;
      this.hoveredNodeId = null;
      this.onHoverNode(null, 0, 0);
      this.requestDraw();
    });
  }

  destroy() {
    if (this._ro) this._ro.disconnect();
    if (this._raf) cancelAnimationFrame(this._raf);
  }

  _resize() {
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const w = this.canvas.clientWidth || 640;
    const h = this.canvas.clientHeight || 440;
    this.canvas.width = Math.round(w * dpr);
    this.canvas.height = Math.round(h * dpr);
    this.dpr = dpr;
    this.cssW = w;
    this.cssH = h;
    this.requestDraw();
  }

  setBuild(build, camMode = "fit") {
    this.build = build;
    this.compareBuildB = null;
    this._rebuildSets();
    this._resize();
    this.setCameraMode(camMode);
  }

  setComparison(buildA, buildB) {
    this.build = buildA;
    this.compareBuildB = buildB;
    this._rebuildSets();
    this._resize();
    this.setCameraMode("fit");
  }

  _rebuildSets() {
    const bA = this.build;
    const bB = this.compareBuildB;
    this.mainSet = new Set(bA ? bA.mainNodes || [] : []);
    this.ascSet = new Set(bA ? bA.ascNodes || [] : []);
    this.ws1Set = new Set(bA ? bA.ws1Nodes || [] : []);
    this.ws2Set = new Set(bA ? bA.ws2Nodes || [] : []);
    this.newStageSet = new Set(bA ? bA.newStageNodes || [] : []);
    this.allocA = new Set([...this.mainSet, ...this.ascSet, ...this.ws1Set, ...this.ws2Set]);

    if (bB) {
      this.allocB = new Set([
        ...(bB.mainNodes || []),
        ...(bB.ascNodes || []),
        ...(bB.ws1Nodes || []),
        ...(bB.ws2Nodes || []),
      ]);
    } else {
      this.allocB = new Set();
    }
  }

  setCameraMode(mode) {
    this._manualCamera = false;
    this.mode = mode;
    const w = this.cssW || this.canvas.clientWidth || 640;
    const h = this.cssH || this.canvas.clientHeight || 440;

    if (mode === "asc" && this.build && this.topo.ascendancyClusters[this.build.ascendancy]) {
      const cl = this.topo.ascendancyClusters[this.build.ascendancy];
      const [x0, x1, y0, y1] = cl.bounds;
      const pad = 700;
      this.camX = (x0 + x1) / 2;
      this.camY = (y0 + y1) / 2;
      this.scale = Math.min(w / Math.max(1200, x1 - x0 + pad * 2), h / Math.max(1200, y1 - y0 + pad * 2));
      this.requestDraw();
      return;
    }

    if (mode === "fit" && this.allocA.size > 0) {
      let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
      const combine = this.compareBuildB ? new Set([...this.allocA, ...this.allocB]) : this.allocA;
      for (const nid of combine) {
        const nd = this.topo.nodes[String(nid)];
        if (!nd || (nd.a && !this.compareBuildB)) continue;
        if (nd.x < minX) minX = nd.x;
        if (nd.x > maxX) maxX = nd.x;
        if (nd.y < minY) minY = nd.y;
        if (nd.y > maxY) maxY = nd.y;
      }
      if (this.build && this.build.anointNodeId) {
        const and = this.topo.nodes[String(this.build.anointNodeId)];
        if (and) {
          minX = Math.min(minX, and.x);
          maxX = Math.max(maxX, and.x);
          minY = Math.min(minY, and.y);
          maxY = Math.max(maxY, and.y);
        }
      }
      if (Number.isFinite(minX)) {
        const pad = 2200;
        this.camX = (minX + maxX) / 2;
        this.camY = (minY + maxY) / 2;
        this.scale = Math.min(w / Math.max(4000, maxX - minX + pad * 2), h / Math.max(4000, maxY - minY + pad * 2));
        this.requestDraw();
        return;
      }
    }

    // Full tree fallback
    const [x0, x1, y0, y1] = this.topo.bounds;
    const pad = 1200;
    this.camX = (x0 + x1) / 2;
    this.camY = (y0 + y1) / 2;
    this.scale = Math.min(w / (x1 - x0 + pad * 2), h / (y1 - y0 + pad * 2));
    this.requestDraw();
  }

  zoomAt(px, py, factor) {
    this._manualCamera = true;
    const w = this.cssW || this.canvas.clientWidth || 640;
    const h = this.cssH || this.canvas.clientHeight || 440;
    const worldX = (px - w / 2) / this.scale + this.camX;
    const worldY = (py - h / 2) / this.scale + this.camY;
    this.scale = Math.min(0.42, Math.max(0.012, this.scale * factor));
    this.camX = worldX - (px - w / 2) / this.scale;
    this.camY = worldY - (py - h / 2) / this.scale;
    this.requestDraw();
  }

  zoomCenter(factor) {
    const w = this.cssW || this.canvas.clientWidth || 640;
    const h = this.cssH || this.canvas.clientHeight || 440;
    this.zoomAt(w / 2, h / 2, factor);
  }

  focusNode(nid) {
    const nd = this.topo.nodes[String(nid)];
    if (!nd) return;
    this._manualCamera = true;
    this.camX = nd.x;
    this.camY = nd.y;
    this.scale = Math.max(this.scale, nd.a ? 0.14 : 0.085);
    this.highlightNodeId = nid;
    this.pulseUntil = performance.now() + 2000;
    this.requestDraw();
  }

  _screenToWorld(px, py) {
    const w = this.cssW || this.canvas.clientWidth || 640;
    const h = this.cssH || this.canvas.clientHeight || 440;
    return {
      x: (px - w / 2) / this.scale + this.camX,
      y: (py - h / 2) / this.scale + this.camY,
    };
  }

  _hitTest(px, py, clientX, clientY) {
    const world = this._screenToWorld(px, py);
    const hitRadius = Math.max(11 / this.scale, 130);
    let bestId = null;
    let bestScore = Infinity;

    for (const nidStr of this._nodeIds) {
      const nd = this.topo.nodes[nidStr];
      const nidNum = Number(nidStr);
      if (!this._isVisible(nidNum, nd)) continue;
      const dx = nd.x - world.x;
      const dy = nd.y - world.y;
      const d = Math.hypot(dx, dy);
      const nodeBonus = nd.t === "k" ? 1.5 : nd.t === "n" || nd.t === "j" ? 1.25 : 1.0;
      const thresh = hitRadius * nodeBonus;
      if (d <= thresh) {
        const nid = Number(nidStr);
        const allocBoost = this.allocA.has(nid) || this.allocB.has(nid) ? 0.65 : 1.0;
        const score = d * allocBoost;
        if (score < bestScore) {
          bestScore = score;
          bestId = nid;
        }
      }
    }

    if (bestId !== this.hoveredNodeId) {
      this.hoveredNodeId = bestId;
      this.requestDraw();
    }

    if (bestId !== null) {
      const nd = this.topo.nodes[String(bestId)];
      const resolved = resolveNodeForBuild(nd, this.build, bestId);
      let status = "Unallocated";
      if (this.compareBuildB) {
        const inA = this.allocA.has(bestId);
        const inB = this.allocB.has(bestId);
        status = inA && inB ? "Shared (Both Builds)" : inA ? `Only ${this.build.ascendancy}` : inB ? `Only ${this.compareBuildB.ascendancy}` : "Unallocated";
      } else if (this.build) {
        const inWs1 = this.ws1Set.has(bestId);
        const inWs2 = this.ws2Set.has(bestId);
        if (this.build.anointNodeId === bestId) status = "Amulet Anoint";
        else if (inWs1 && !inWs2) status = this.build.ws1Label || "Weapon Set 1 (Main DPS)";
        else if (inWs2 && !inWs1) status = this.build.ws2Label || "Weapon Set 2";
        else if (this.newStageSet && this.newStageSet.has(bestId)) status = this.ascSet.has(bestId) ? `New Ascendancy (${this.build.ascendancy})` : "New in This Stage";
        else if (this.ascSet.has(bestId)) status = `Ascendancy (${this.build.ascendancy})`;
        else if (this.mainSet.has(bestId)) status = "Allocated Core";
      }
      this.onHoverNode({ id: bestId, node: nd, resolved, status }, clientX, clientY);
    } else {
      this.onHoverNode(null, 0, 0);
    }
  }

  requestDraw() {
    if (this._raf) return;
    this._raf = requestAnimationFrame(() => {
      this._raf = null;
      this.draw();
    });
  }

  _isVisible(nid, nd) {
    if (!nd) return false;
    if (!nd.uc && !nd.uca && !nd.vr) return true;
    if (isNodeVisibleForBuild(nid, nd, this.build, this.allocA)) return true;
    if (this.compareBuildB && isNodeVisibleForBuild(nid, nd, this.compareBuildB, this.allocB)) return true;
    return false;
  }

  _nodeColor(nid, nd) {
    if (this.compareBuildB) {
      const inA = this.allocA.has(nid);
      const inB = this.allocB.has(nid);
      if (inA && inB) return "#fef08a";
      if (inA) return "#f97316";
      if (inB) return "#38bdf8";
      return null;
    }
    if (this.build && this.build.anointNodeId === nid && !this.allocA.has(nid)) {
      return "#c084fc";
    }
    if (!this.allocA.has(nid)) return null;
    if (this.showWsSplit) {
      const w1 = this.ws1Set.has(nid);
      const w2 = this.ws2Set.has(nid);
      if (w1 && !w2) return "#fb7185";
      if (w2 && !w1) return "#38bdf8";
    }
    if (this.newStageSet && this.newStageSet.has(nid)) return "#3ddc97";
    if (nd.t === "j") return "#3ddc97";
    if (nd.a) return "#f5cd79";
    return "#f7da92";
  }

  draw() {
    const ctx = this.ctx;
    if (!ctx || !this.canvas.width) return;
    const dpr = this.dpr || 1;
    const w = this.cssW || this.canvas.clientWidth;
    const h = this.cssH || this.canvas.clientHeight;

    ctx.save();
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    ctx.translate(w / 2, h / 2);
    ctx.scale(this.scale, this.scale);
    ctx.translate(-this.camX, -this.camY);

    const invScale = 1 / this.scale;
    const isCompare = !!this.compareBuildB;
    const q = (this.searchQuery || "").trim().toLowerCase();

    // 1. Ascendancy cluster spotlight aura for active build
    if (this.build && this.topo.ascendancyClusters[this.build.ascendancy]) {
      const cl = this.topo.ascendancyClusters[this.build.ascendancy];
      const [x0, x1, y0, y1] = cl.bounds;
      const cx = (x0 + x1) / 2;
      const cy = (y0 + y1) / 2;
      const rad = Math.max(x1 - x0, y1 - y0) * 0.68;
      const grad = ctx.createRadialGradient(cx, cy, rad * 0.1, cx, cy, rad);
      grad.addColorStop(0, "rgba(229, 185, 98, 0.14)");
      grad.addColorStop(1, "rgba(229, 185, 98, 0)");
      ctx.fillStyle = grad;
      ctx.beginPath();
      ctx.arc(cx, cy, rad, 0, Math.PI * 2);
      ctx.fill();
    }

    // 2. Unallocated edges (batched into 1 path for speed)
    ctx.beginPath();
    for (const edge of this.topo.edges) {
      const a = edge[0];
      const b = edge[1];
      const activeA = this.allocA.has(a) && this.allocA.has(b);
      const activeB = isCompare && this.allocB.has(a) && this.allocB.has(b);
      if (activeA || activeB) continue;
      const n1 = this.topo.nodes[String(a)];
      const n2 = this.topo.nodes[String(b)];
      if (!n1 || !n2 || !this._isVisible(a, n1) || !this._isVisible(b, n2)) continue;
      drawEdgePath(ctx, n1, n2, edge[2] || 0, this.topo.orbitRadii);
    }
    ctx.strokeStyle = "rgba(124, 138, 163, 0.19)";
    ctx.lineWidth = Math.max(invScale * 0.9, 18);
    ctx.stroke();

    // 3. Allocated edges grouped by color
    const edgeBuckets = new Map();
    for (const edge of this.topo.edges) {
      const a = edge[0];
      const b = edge[1];
      const n1 = this.topo.nodes[String(a)];
      const n2 = this.topo.nodes[String(b)];
      if (!n1 || !n2 || !this._isVisible(a, n1) || !this._isVisible(b, n2)) continue;
      let color = null;
      if (isCompare) {
        const inA = this.allocA.has(a) && this.allocA.has(b);
        const inB = this.allocB.has(a) && this.allocB.has(b);
        if (inA && inB) color = "#fef08a";
        else if (inA) color = "#f97316";
        else if (inB) color = "#38bdf8";
      } else if (this.allocA.has(a) && this.allocA.has(b)) {
        if (this.showWsSplit && (this.ws1Set.has(a) || this.ws1Set.has(b)) && !(this.ws2Set.has(a) || this.ws2Set.has(b))) {
          color = "#fb7185";
        } else if (this.showWsSplit && (this.ws2Set.has(a) || this.ws2Set.has(b)) && !(this.ws1Set.has(a) || this.ws1Set.has(b))) {
          color = "#38bdf8";
        } else if (this.newStageSet && (this.newStageSet.has(a) || this.newStageSet.has(b))) {
          color = "#3ddc97";
        } else {
          color = "#f7da92";
        }
      }
      if (!color) continue;
      if (!edgeBuckets.has(color)) edgeBuckets.set(color, []);
      edgeBuckets.get(color).push(edge);
    }

    ctx.lineCap = "round";
    for (const [color, list] of edgeBuckets.entries()) {
      ctx.beginPath();
      for (const edge of list) {
        drawEdgePath(ctx, this.topo.nodes[String(edge[0])], this.topo.nodes[String(edge[1])], edge[2] || 0, this.topo.orbitRadii);
      }
      ctx.strokeStyle = color;
      ctx.shadowColor = color;
      ctx.shadowBlur = 8;
      ctx.lineWidth = Math.max(invScale * 2.4, 42);
      ctx.stroke();
    }
    ctx.shadowBlur = 0;

    // 4. Unallocated nodes (dim landmarks)
    for (const nidStr of this._nodeIds) {
      const nid = Number(nidStr);
      const nd = this.topo.nodes[nidStr];
      if (!this._isVisible(nid, nd)) continue;
      if (this._nodeColor(nid, nd) !== null) continue;
      const rad = nd.t === "k" ? 130 : nd.t === "n" ? 72 : nd.t === "j" ? 95 : nd.t === "c" || nd.t === "a" ? 115 : 36;
      if (nd.t === "k") {
        drawDiamond(ctx, nd.x, nd.y, rad);
        ctx.fillStyle = "rgba(180, 145, 85, 0.22)";
        ctx.fill();
        ctx.strokeStyle = "rgba(229, 185, 98, 0.35)";
        ctx.lineWidth = Math.max(invScale * 1.1, 18);
        ctx.stroke();
      } else if (nd.t === "j") {
        drawHexagon(ctx, nd.x, nd.y, rad);
        ctx.fillStyle = "rgba(61, 220, 151, 0.16)";
        ctx.fill();
      } else {
        ctx.fillStyle = nd.t === "n" ? "rgba(148, 163, 184, 0.32)" : "rgba(124, 138, 163, 0.22)";
        ctx.beginPath();
        ctx.arc(nd.x, nd.y, rad, 0, Math.PI * 2);
        ctx.fill();
      }
    }

    // 5. Allocated / Anointed nodes + Labels
    const labelQueue = [];
    for (const nidStr of this._nodeIds) {
      const nid = Number(nidStr);
      const nd = this.topo.nodes[nidStr];
      if (!this._isVisible(nid, nd)) continue;
      const color = this._nodeColor(nid, nd);
      const resolved = resolveNodeForBuild(nd, this.build, nid);
      const isMatch = q && (resolved.name.toLowerCase().includes(q) || (resolved.stats || []).some((s) => s.toLowerCase().includes(q)));

      if (color) {
        const rad = nd.t === "k" ? 185 : nd.t === "n" ? 112 : nd.t === "j" ? 128 : nd.t === "c" || nd.t === "a" ? 135 : 58;
        ctx.shadowColor = color;
        ctx.shadowBlur = nd.t === "k" || nd.t === "n" || nd.t === "j" ? 12 : 6;
        if (nd.t === "k") {
          drawDiamond(ctx, nd.x, nd.y, rad);
          ctx.fillStyle = color;
          ctx.fill();
          ctx.lineWidth = Math.max(invScale * 1.6, 26);
          ctx.strokeStyle = "#ffffff";
          ctx.stroke();
          if (this.showLabels && !isCompare) labelQueue.push({ x: nd.x, y: nd.y - rad - 45, text: resolved.name, color: "#f7da92" });
        } else if (nd.t === "j") {
          drawHexagon(ctx, nd.x, nd.y, rad);
          ctx.fillStyle = color;
          ctx.fill();
          ctx.lineWidth = Math.max(invScale * 1.4, 24);
          ctx.strokeStyle = "#d1fae5";
          ctx.stroke();
        } else {
          ctx.fillStyle = color;
          ctx.beginPath();
          ctx.arc(nd.x, nd.y, rad, 0, Math.PI * 2);
          ctx.fill();
          if (nd.ao?.length && this.build?.attrChoices?.[nid] && this.scale > 0.1 && this.showLabels && !isCompare) {
            labelQueue.push({ x: nd.x, y: nd.y - rad - 36, text: resolved.name, color: "#eef2f9" });
          }
          if (nd.t === "n" && (this.scale > 0.055 || (nd.a && this.mode === "asc")) && this.showLabels) {
            labelQueue.push({ x: nd.x, y: nd.y - rad - 36, text: resolved.name, color: nd.a ? "#7dd3fc" : "#eef2f9" });
          }
        }
        if (this.build && this.build.anointNodeId === nid) {
          ctx.shadowBlur = 10;
          ctx.shadowColor = "#c084fc";
          ctx.strokeStyle = "#c084fc";
          ctx.lineWidth = Math.max(invScale * 2.2, 40);
          ctx.beginPath();
          ctx.arc(nd.x, nd.y, rad + 65, 0, Math.PI * 2);
          ctx.stroke();
          if (this.showLabels) labelQueue.push({ x: nd.x, y: nd.y - rad - 55, text: `Anoint: ${resolved.name}`, color: "#d8b4fe" });
        }
        ctx.shadowBlur = 0;
      }

      if (isMatch) {
        ctx.strokeStyle = "#38bdf8";
        ctx.lineWidth = Math.max(invScale * 2.4, 48);
        ctx.beginPath();
        ctx.arc(nd.x, nd.y, 190, 0, Math.PI * 2);
        ctx.stroke();
      }
    }

    // 6. Hovered or Pulsing Focus Ring
    const now = performance.now();
    if (this.hoveredNodeId !== null) {
      const hnd = this.topo.nodes[String(this.hoveredNodeId)];
      if (hnd) {
        ctx.strokeStyle = "#ffffff";
        ctx.lineWidth = Math.max(invScale * 2.2, 42);
        ctx.beginPath();
        ctx.arc(hnd.x, hnd.y, 195, 0, Math.PI * 2);
        ctx.stroke();
      }
    }
    if (this.highlightNodeId !== null && now < this.pulseUntil) {
      const pnd = this.topo.nodes[String(this.highlightNodeId)];
      if (pnd) {
        const phase = ((this.pulseUntil - now) % 600) / 600;
        ctx.strokeStyle = `rgba(247, 218, 146, ${0.4 + 0.6 * phase})`;
        ctx.lineWidth = Math.max(invScale * 3, 60);
        ctx.beginPath();
        ctx.arc(pnd.x, pnd.y, 210 + (1 - phase) * 260, 0, Math.PI * 2);
        ctx.stroke();
        this.requestDraw();
      }
    }

    // 7. Crisp screen-space labels for Keystones / Anoints / zoomed Notables
    if (labelQueue.length > 0) {
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.font = "700 11px 'Plus Jakarta Sans', sans-serif";
      ctx.textAlign = "center";
      ctx.textBaseline = "bottom";
      const hud = this.statsHud;
      const hudRight = hud ? hud.offsetLeft + hud.offsetWidth + 4 : 0;
      const hudBottom = hud ? hud.offsetTop + hud.offsetHeight + 4 : 0;
      for (const lbl of labelQueue.slice(0, 24)) {
        const rawSx = (lbl.x - this.camX) * this.scale + w / 2;
        const rawSy = (lbl.y - this.camY) * this.scale + h / 2;
        if (rawSx < -60 || rawSx > w + 60 || rawSy < -30 || rawSy > h + 30) continue;
        const tw = ctx.measureText(lbl.text).width + 12;
        const th = 18;
        const bx = Math.max(6, Math.min(w - tw - 6, rawSx - tw / 2));
        let by = Math.max(6, Math.min(h - th - 6, rawSy - th));
        if (bx < hudRight && by < hudBottom) by = Math.max(hudBottom, rawSy + 14);
        ctx.fillStyle = "rgba(7, 9, 14, 0.88)";
        ctx.strokeStyle = "rgba(229, 185, 98, 0.45)";
        ctx.lineWidth = 1;
        ctx.beginPath();
        if (ctx.roundRect) ctx.roundRect(bx, by, tw, th, 5);
        else ctx.rect(bx, by, tw, th);
        ctx.fill();
        ctx.stroke();
        ctx.fillStyle = lbl.color;
        ctx.fillText(lbl.text, bx + tw / 2, by + th - 3);
      }
    }

    ctx.restore();
  }
}
