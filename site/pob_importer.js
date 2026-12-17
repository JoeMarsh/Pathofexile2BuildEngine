/**
 * 100% client-side Path of Building 2 share code & XML importer.
 *
 * Decodes standard PoB2 share codes (URL-safe Base64 -> zlib deflate -> XML)
 * using the browser's native DecompressionStream('deflate') + DOMParser,
 * maps allocated passive nodes onto the 0_5 tree topology, parses skills & gear,
 * and generates live PoE2 Trade2 B64Gzip slugs via CompressionStream('gzip').
 */

const TRADE_STAT_IDS = {
  pseudo_life: "pseudo.pseudo_total_life",
  pseudo_ele_res: "pseudo.pseudo_total_elemental_resistance",
  pseudo_chaos_res: "pseudo.pseudo_total_chaos_resistance",
  move_speed: "explicit.stat_2250533757",
  spirit_a: "explicit.stat_2704225257",
  spirit_b: "explicit.stat_3981240776",
  attack_speed: "explicit.stat_681332047",
  cast_speed: "explicit.stat_2891184298",
  spell_damage: "explicit.stat_2974417149",
  lvl_minion: "explicit.stat_2162097452",
  lvl_spell: "explicit.stat_124131830",
  lvl_lightning_spell: "explicit.stat_1545858329",
  lvl_cold_spell: "explicit.stat_2254480358",
  lvl_fire_spell: "explicit.stat_591105508",
  lvl_chaos_spell: "explicit.stat_4226189338",
  lvl_projectile: "explicit.stat_1202301673",
  lvl_melee: "explicit.stat_9187492",
};

const SLOT_CATEGORIES = {
  "Body Armour": "armour.chest",
  Helmet: "armour.helmet",
  Gloves: "armour.gloves",
  Boots: "armour.boots",
  Amulet: "accessory.amulet",
  "Ring 1": "accessory.ring",
  "Ring 2": "accessory.ring",
  "Ring 3": "accessory.ring",
  Belt: "accessory.belt",
  "Flask 1": "flask.life",
  "Flask 2": "flask.mana",
  "Charm 1": "flask.charm",
  "Charm 2": "flask.charm",
  "Charm 3": "flask.charm",
};

function base64UrlToBytes(b64) {
  let clean = b64.trim().replace(/\s+/g, "").replace(/-/g, "+").replace(/_/g, "/");
  const pad = clean.length % 4;
  if (pad) clean += "=".repeat(4 - pad);
  const bin = atob(clean);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return bytes;
}

function bytesToBase64Url(bytes) {
  let bin = "";
  for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_");
}

async function streamTransform(bytes, format, mode = "decompress") {
  const Ctor = mode === "compress" ? CompressionStream : DecompressionStream;
  if (typeof Ctor === "undefined") {
    throw new Error(`Browser missing native ${mode === "compress" ? "CompressionStream" : "DecompressionStream"} support.`);
  }
  const stream = new Blob([bytes]).stream().pipeThrough(new Ctor(format));
  const buf = await new Response(stream).arrayBuffer();
  return new Uint8Array(buf);
}

export async function decodePobCodeToXml(rawInput) {
  const trimmed = String(rawInput || "").trim();
  if (!trimmed) throw new Error("Paste a Path of Building 2 share code or XML first.");
  if (trimmed.startsWith("<?xml") || trimmed.startsWith("<PathOfBuilding")) {
    return trimmed;
  }
  const bytes = base64UrlToBytes(trimmed);
  for (const fmt of ["deflate", "deflate-raw", "gzip"]) {
    try {
      const out = await streamTransform(bytes, fmt, "decompress");
      const text = new TextDecoder("utf-8").decode(out);
      if (text.includes("<PathOfBuilding")) return text;
    } catch {
      // try next stream format
    }
  }
  throw new Error("Could not decode PoB2 share code. Paste the full export string from Path of Building 2 (not a URL).");
}

async function encodeTrade2SlugBrowser(queryObj) {
  try {
    const raw = new TextEncoder().encode(JSON.stringify(queryObj));
    const gz = await streamTransform(raw, "gzip", "compress");
    return bytesToBase64Url(gz);
  } catch {
    return "";
  }
}

function inferCategoryForItem(slot, base) {
  if (SLOT_CATEGORIES[slot]) return SLOT_CATEGORIES[slot];
  if (slot.toLowerCase().includes("jewel")) return "jewel";
  const low = (base || "").toLowerCase();
  if (low.includes("buckler")) return "armour.buckler";
  if (low.includes("shield")) return "armour.shield";
  if (low.includes("quiver")) return "armour.quiver";
  if (low.includes("focus")) return "armour.focus";
  if (low.includes("sceptre")) return "weapon.sceptre";
  if (low.includes("wand")) return "weapon.wand";
  if (low.includes("quarterstaff")) return "weapon.warstaff";
  if (low.includes("staff")) return "weapon.staff";
  if (low.includes("crossbow")) return "weapon.crossbow";
  if (low.includes("bow")) return "weapon.bow";
  if (low.includes("talisman")) return "weapon.talisman";
  if (low.includes("spear")) return "weapon.spear";
  if (low.includes("flail")) return "weapon.flail";
  if (low.includes("mace") || low.includes("maul") || low.includes("hammer")) {
    return low.includes("great") || low.includes("maul") ? "weapon.twomace" : "weapon.onemace";
  }
  if (low.includes("life flask")) return "flask.life";
  if (low.includes("mana flask")) return "flask.mana";
  if (low.includes("charm")) return "flask.charm";
  return null;
}

function matchNum(rx, mods) {
  for (const m of mods) {
    const hit = rx.exec(m);
    if (hit) return Number(hit[1]);
  }
  return null;
}

async function buildBrowserTradeSpec(it) {
  const rarity = (it.rarity || "RARE").toUpperCase();
  const mods = it.mods || [];
  if (rarity === "UNIQUE" || rarity === "RELIC") {
    const name = (it.name || it.base || "").replace(/^Foulborn\s+/i, "").trim();
    if (!name) return null;
    const q = { status: { option: "available" }, name, stats: [{ type: "and", filters: [] }] };
    const slug = await encodeTrade2SlugBrowser(q);
    return slug ? { slug, summary: `Unique: ${name}` } : null;
  }

  const cat = inferCategoryForItem(it.slot || "", it.base || "");
  if (!cat) return null;

  if (cat.startsWith("flask")) {
    const q = {
      status: { option: "available" },
      type: it.base,
      filters: { type_filters: { filters: { category: { option: cat } } } },
      stats: [{ type: "and", filters: [] }],
    };
    const slug = await encodeTrade2SlugBrowser(q);
    return slug ? { slug, summary: it.base || it.slot } : null;
  }

  const andFilters = [];
  const extraGroups = [];
  const parts = [it.slot];

  const ms = matchNum(/(\d+)% increased Movement Speed/i, mods);
  if (ms && cat === "armour.boots") {
    const v = ms <= 20 ? ms : Math.max(20, ms - 5);
    andFilters.push({ id: TRADE_STAT_IDS.move_speed, value: { min: v } });
    parts.push(`${v}% MS`);
  }
  const life = matchNum(/\+(\d+) to maximum Life/i, mods);
  if (life) {
    const v = Math.max(25, Math.floor(life * 0.65));
    andFilters.push({ id: TRADE_STAT_IDS.pseudo_life, value: { min: v } });
    parts.push(`+${v} Life`);
  }
  let eleRes = 0;
  for (const el of ["Fire", "Cold", "Lightning"]) {
    const rv = matchNum(new RegExp(`\\+(\\d+)% to ${el} Resistance`, "i"), mods);
    if (rv) eleRes += rv;
  }
  if (eleRes >= 20) {
    const v = Math.max(15, Math.floor(eleRes * 0.52));
    andFilters.push({ id: TRADE_STAT_IDS.pseudo_ele_res, value: { min: v } });
    parts.push(`+${v}% Ele Res`);
  }
  const spirit = matchNum(/\+(\d+) to Spirit/i, mods);
  if (spirit && spirit >= 20) {
    const v = Math.max(20, Math.floor(spirit * 0.68));
    extraGroups.push({
      type: "count",
      value: { min: 1 },
      filters: [
        { id: TRADE_STAT_IDS.spirit_a, value: { min: v } },
        { id: TRADE_STAT_IDS.spirit_b, value: { min: v } },
      ],
    });
    parts.push(`+${v} Spirit`);
  }

  const lvlChecks = [
    [/\+(\d+) to Level of all Minion Skills/i, TRADE_STAT_IDS.lvl_minion, "+Minion"],
    [/\+(\d+) to Level of all Lightning Spell Skills/i, TRADE_STAT_IDS.lvl_lightning_spell, "+Light Spell"],
    [/\+(\d+) to Level of all Cold Spell Skills/i, TRADE_STAT_IDS.lvl_cold_spell, "+Cold Spell"],
    [/\+(\d+) to Level of all Fire Spell Skills/i, TRADE_STAT_IDS.lvl_fire_spell, "+Fire Spell"],
    [/\+(\d+) to Level of all Chaos Spell Skills/i, TRADE_STAT_IDS.lvl_chaos_spell, "+Chaos Spell"],
    [/\+(\d+) to Level of all Spell Skills/i, TRADE_STAT_IDS.lvl_spell, "+Spell"],
    [/\+(\d+) to Level of all Projectile Skills/i, TRADE_STAT_IDS.lvl_projectile, "+Proj"],
    [/\+(\d+) to Level of all Melee Skills/i, TRADE_STAT_IDS.lvl_melee, "+Melee"],
  ];
  for (const [rx, sid, lbl] of lvlChecks) {
    const lv = matchNum(rx, mods);
    if (lv && lv >= 1) {
      const target = Math.max(1, lv - 1);
      andFilters.push({ id: sid, value: { min: target } });
      parts.push(`+${target} ${lbl.replace("+", "")}`);
      break;
    }
  }

  const q = {
    status: { option: "available" },
    filters: {
      type_filters: {
        filters: {
          category: { option: cat },
          rarity: { option: rarity === "NORMAL" ? "normal" : "nonunique" },
        },
      },
    },
    stats: [{ type: "and", filters: andFilters }, ...extraGroups],
  };
  const slug = await encodeTrade2SlugBrowser(q);
  return slug ? { slug, summary: parts.join(" · ") } : null;
}

function parseRawPobItem(rawText, slotName) {
  const lines = String(rawText || "")
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean);
  let rarity = "RARE";
  let selectedVariant = null;
  for (const ln of lines) {
    const vm = ln.match(/^Selected Variant:\s*(\d+)/i);
    if (vm) {
      selectedVariant = vm[1];
      break;
    }
  }
  const body = [];
  const skipPrefixes = [
    "Item Level:", "Quality:", "Sockets:", "Catalyst:", "CatalystQuality:",
    "Implicits:", "Variant:", "Version:", "Selected ", "Has Alt", "Source:",
    "League:", "Radius:", "Limited to:", "Unique ID:", "LevelReq:", "Armour:",
    "Evasion:", "Energy Shield:", "Physical Damage:", "Critical Hit Chance:",
    "Attacks per Second:", "Weapon Range:", "Crafted:", "Prefix:", "Suffix:", "Charm Slots:", "EnergyShieldBasePercentile:", "ArmourBasePercentile:", "EvasionBasePercentile:",
  ];
  for (const ln of lines) {
    if (ln.startsWith("Rarity:")) {
      rarity = ln.slice(7).trim().toUpperCase();
      continue;
    }
    if (skipPrefixes.some((p) => ln.startsWith(p))) continue;
    if (selectedVariant !== null) {
      const vtag = ln.match(/\{variant:([0-9,]+)\}/i);
      if (vtag && !vtag[1].split(",").includes(selectedVariant)) continue;
    }
    const cleaned = ln.replace(/\{[^}]+\}/g, "").trim();
    if (cleaned) body.push(cleaned);
  }
  let name = slotName;
  let base = "";
  let mods = [];
  if (rarity === "NORMAL" || rarity === "MAGIC") {
    base = body[0] || slotName;
    name = base;
    mods = body.slice(1);
  } else {
    name = body[0] || slotName;
    base = body[1] || "";
    mods = body.slice(2);
  }
  return { slot: slotName, name, base, rarity, mods: mods.slice(0, 12) };
}

export async function importPob2CodeToSnapshot(rawCodeOrXml, topo, customName = "", simMeta = null) {
  const xmlText = await decodePobCodeToXml(rawCodeOrXml);
  const doc = new DOMParser().parseFromString(xmlText, "text/xml");
  if (doc.querySelector("parsererror")) {
    throw new Error("Invalid PoB2 XML inside share code.");
  }

  const buildEl = doc.querySelector("Build");
  if (!buildEl) throw new Error("Missing <Build> element in PoB2 XML.");

  const className = buildEl.getAttribute("className") || "Unknown";
  const ascendancy = buildEl.getAttribute("ascendClassName") || className;
  const charLevel = Number(buildEl.getAttribute("level") || 90) || 90;
  const mainSocketGroup = Number(buildEl.getAttribute("mainSocketGroup") || 1) || 1;

  const statMap = {};
  doc.querySelectorAll("Build > PlayerStat").forEach((el) => {
    const k = el.getAttribute("stat");
    const v = Number(el.getAttribute("value"));
    if (k && Number.isFinite(v)) statMap[k] = v;
  });

  // Tree nodes (active Spec)
  const treeEl = doc.querySelector("Tree");
  const activeSpecIdx = Math.max(0, (Number(treeEl?.getAttribute("activeSpec") || 1) || 1) - 1);
  const specs = Array.from(doc.querySelectorAll("Tree > Spec"));
  const specEl = specs[activeSpecIdx] || specs[0];
  const rawNodes = (specEl?.getAttribute("nodes") || "")
    .split(",")
    .map((s) => Number(s.trim()))
    .filter((n) => Number.isFinite(n) && n > 0);

  const mainNodes = [];
  const ascNodes = [];
  const keystoneNodes = [];
  const keystones = [];
  const ascNotableNodes = [];
  for (const nid of rawNodes) {
    const nd = topo?.nodes?.[String(nid)];
    if (nd && nd.a) {
      ascNodes.push(nid);
      if (nd.t === "n") ascNotableNodes.push(nid);
    } else {
      mainNodes.push(nid);
      if (nd && nd.t === "k") {
        keystoneNodes.push(nid);
        if (nd.n) keystones.push(nd.n);
      }
    }
  }

  // Weapon set split nodes & Attribute / 1.0 MultipleChoiceVariant overrides
  const ws1Nodes = [];
  const ws2Nodes = [];
  const attrChoices = {};
  const parseIdList = (str) =>
    (str || "")
      .split(",")
      .map((s) => Number(s.trim()))
      .filter((n) => Number.isFinite(n) && n > 0);
  if (specEl) {
    specEl.querySelectorAll("Overrides > *, WeaponSet1, WeaponSet2, Sets > Set").forEach((el) => {
      const tag = el.tagName.toLowerCase();
      const idAttr = el.getAttribute("id") || "";
      if (tag === "weaponset1" || (tag === "set" && idAttr === "1")) {
        ws1Nodes.push(...parseIdList(el.getAttribute("nodes")));
      } else if (tag === "weaponset2" || (tag === "set" && idAttr === "2")) {
        ws2Nodes.push(...parseIdList(el.getAttribute("nodes")));
      } else if (tag === "variantoverride") {
        const nid = Number(el.getAttribute("nodeId") || 0);
        const effId = Number(el.getAttribute("effectId") || el.getAttribute("variantId") || 0);
        if (nid > 0 && effId > 0) attrChoices[String(nid)] = effId;
      } else if (tag === "attributeoverride") {
        for (const nid of parseIdList(el.getAttribute("strNodes"))) attrChoices[String(nid)] = 1;
        for (const nid of parseIdList(el.getAttribute("dexNodes"))) attrChoices[String(nid)] = 2;
        for (const nid of parseIdList(el.getAttribute("intNodes"))) attrChoices[String(nid)] = 3;
      }
    });
  }

  // Skills (active SkillSet)
  const skillsRoot = doc.querySelector("Skills");
  const activeSkillSetId = skillsRoot?.getAttribute("activeSkillSet");
  const skillSets = Array.from(doc.querySelectorAll("Skills > SkillSet"));
  const skillContainer =
    skillSets.find((s) => s.getAttribute("id") === activeSkillSetId) || skillSets[0] || skillsRoot;
  const skillEls = Array.from(skillContainer ? skillContainer.querySelectorAll(":scope > Skill") : []);
  const skillGroups = [];
  const spiritNamesMeta = new Set(
    (Array.isArray(simMeta?.spirit_gems) ? simMeta.spirit_gems : []).map((s) => String(s || "").trim().toLowerCase())
  );
  const KNOWN_SPIRIT_PREFIXES = [
    "herald of ", "wind dancer", "ghost dance", "trinity", "combat frenzy", "charge regulation",
    "charge infusion", "berserk", "eternal rage", "scavenged plating", "archmage", "convalescence",
    "lingering illusion", "overwhelming presence", "time of need", "magma barrier", "iron ward",
    "blasphemy", "grim feast", "blink", "cast on ", "cast when ", "withering presence",
    "barkskin", "alchemist's boon", "attrition", "raging spirits", "elemental conflux",
  ];
  const isSpiritGroup = (lbl, leadName) => {
    const ll = String(lbl || "").trim().toLowerCase();
    const gl = String(leadName || "").trim().toLowerCase();
    if (spiritNamesMeta.has(gl)) return true;
    if (ll.startsWith("spirit") || ll.startsWith("passive aura")) return true;
    return KNOWN_SPIRIT_PREFIXES.some((p) => gl === p || gl.startsWith(p));
  };
  let mainSkill = "Imported Build";
  const seenItemGranted = new Set();

  skillEls.forEach((sk, idx) => {
    if (sk.getAttribute("enabled") === "false") return;
    const gems = [];
    sk.querySelectorAll("Gem").forEach((g) => {
      if (g.getAttribute("enabled") === "false") return;
      const gname = (g.getAttribute("nameSpec") || g.getAttribute("skillId") || "").trim();
      if (!gname) return;
      const rec = {
        n: gname,
        l: Number(g.getAttribute("level") || 20) || 20,
        q: Number(g.getAttribute("quality") || 0) || 0,
      };
      const cnt = Number(g.getAttribute("count") || 1);
      if (cnt > 1) rec.c = cnt;
      gems.push(rec);
    });
    if (!gems.length) return;
    const isMain = idx + 1 === mainSocketGroup || (skillGroups.length === 0 && !mainSkill);
    const srcAttr = (sk.getAttribute("source") || "").trim();
    // Skip PoB2's auto-generated unlinked weapon/shield default skills (Mace Strike, Raise Shield, Parry, Sword Slash, etc.)
    if (!isMain && srcAttr) {
      const leadKey = gems[0].n.toLowerCase();
      if (gems.length <= 1 || seenItemGranted.has(leadKey)) return;
      seenItemGranted.add(leadKey);
    }
    if (idx + 1 === mainSocketGroup || (skillGroups.length === 0 && mainSkill === "Imported Build")) {
      mainSkill = gems[0].n;
    }
    const label = sk.getAttribute("label") || (isMain ? "Main Skill" : gems[0].n);
    const role = isMain
      ? "main"
      : isSpiritGroup(label, gems[0].n)
        ? "spirit"
        : sk.getAttribute("includeInFullDPS") === "true"
          ? "co_dps"
          : "utility";
    skillGroups.push({
      label,
      role,
      fullDps: sk.getAttribute("includeInFullDPS") === "true",
      gems,
    });
  });

  // Move main socket group to index 0 for clean display
  const mainIdx = skillGroups.findIndex((g) => g.role === "main");
  if (mainIdx > 0) {
    const [m] = skillGroups.splice(mainIdx, 1);
    skillGroups.unshift(m);
  }

  // Items (active ItemSet)
  const itemsRoot = doc.querySelector("Items");
  const activeItemSetId = itemsRoot?.getAttribute("activeItemSet");
  const itemById = new Map();
  doc.querySelectorAll("Items > Item").forEach((el) => {
    const id = el.getAttribute("id");
    if (id) itemById.set(id, el.textContent || "");
  });
  const itemSets = Array.from(doc.querySelectorAll("Items > ItemSet"));
  const slotHost = itemSets.find((s) => s.getAttribute("id") === activeItemSetId) || itemSets[0] || itemsRoot;

  const gearSlots = [];
  const uniques = [];
  let weaponType = "Custom";
  let anoint = "";

  const slotEls = Array.from(slotHost ? slotHost.querySelectorAll("Slot") : []);
  for (const sl of slotEls) {
    const slotName = sl.getAttribute("name") || "";
    const itemId = sl.getAttribute("itemId") || "0";
    if (!slotName || itemId === "0" || slotName.includes("Swap") || slotName.startsWith("Arm ") || slotName.startsWith("Leg ")) {
      continue;
    }
    const raw = itemById.get(itemId);
    if (!raw) continue;
    const parsed = parseRawPobItem(raw, slotName);
    if (slotName === "Weapon 1" && parsed.base) weaponType = parsed.base;
    if (slotName === "Amulet") {
      const anLine = parsed.mods.find((m) => /^Allocates\s+/i.test(m));
      if (anLine) anoint = anLine.replace(/^Allocates\s+/i, "").trim();
    }
    const tradeSpec = await buildBrowserTradeSpec(parsed);
    if (tradeSpec) {
      parsed.tradeSlug = tradeSpec.slug;
      parsed.tradeSummary = tradeSpec.summary;
    }
    gearSlots.push(parsed);
    if (parsed.rarity === "UNIQUE" || parsed.rarity === "RELIC") {
      uniques.push({
        name: parsed.name,
        slot: slotName,
        divines: 0,
        tradeSlug: parsed.tradeSlug || "",
      });
    }
  }

  const dps = Math.round(statMap.FullDPS || statMap.CombinedDPS || statMap.TotalDPS || 0);
  const ehp = Math.round(statMap.TotalEHP || 0);
  const physMaxHit = Math.round(statMap.PhysicalMaximumHitTaken || 0);
  const eleVals = [statMap.FireMaximumHitTaken, statMap.ColdMaximumHitTaken, statMap.LightningMaximumHitTaken].filter(
    (v) => Number.isFinite(v) && v > 0
  );
  const eleMaxHit = eleVals.length ? Math.round(Math.min(...eleVals)) : 0;
  const chaosMaxHit = Math.round(statMap.ChaosMaximumHitTaken || 0);
  const life = Math.round(statMap.Life || 0);
  const es = Math.round(statMap.EnergyShield || 0);
  const moveSpeedPct = statMap.EffectiveMovementSpeedMod ? Math.round((statMap.EffectiveMovementSpeedMod - 1) * 100) : 0;

  // Approximate honest 0-100 visual radar from PoB2 XML stats
  const radar = {
    bossing: Math.min(100, Math.round(Math.log10(1 + dps / 5000) * 34)),
    clear: Math.min(100, Math.round(Math.log10(1 + dps / 8000) * 28 + Math.max(0, moveSpeedPct) * 0.7)),
    tank: Math.min(100, Math.round(Math.log10(1 + ehp / 2500) * 42)),
    sustain: Math.min(100, Math.round(45 + Math.log10(1 + (statMap.LifeRegenRecovery || 0) + (statMap.ManaRegenRecovery || 0)) * 18)),
    value: 75,
  };

  const savedId = `pob_import_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
  const customTitle = customName.trim();
  const anointNodeId = anoint && topo?.notablesByName ? topo.notablesByName[anoint.toLowerCase()] || null : null;

  const simStats = simMeta && typeof simMeta === "object" ? (simMeta.stats || null) : null;
  const hasSimulatedStats = Boolean(
    simStats && (
      simStats.boss_ttk != null
      || simStats.boss_kill_pct != null
      || simStats.maps_per_hour != null
    )
  );
  const effDpsFinal = hasSimulatedStats && Number(simStats.dps) > 0 ? Number(simStats.dps) : dps;
  const effEhpFinal = hasSimulatedStats && Number(simStats.ehp) > 0 ? Number(simStats.ehp) : ehp;
  const bossKillPct = hasSimulatedStats ? Number(simStats.boss_kill_pct ?? 0) : 0;
  const bossFirstAttemptPct = hasSimulatedStats && simStats.boss_first_attempt_pct != null
    ? Number(simStats.boss_first_attempt_pct)
    : null;
  const bossDeathlessPct = hasSimulatedStats && simStats.boss_deathless_pct != null
    ? Number(simStats.boss_deathless_pct)
    : null;
  const bossTtk = hasSimulatedStats ? Number(simStats.boss_ttk ?? 0) : 0;
  const mapsPerHour = hasSimulatedStats ? Number(simStats.maps_per_hour ?? 0) : 0;
  const mapSurvivalPct = hasSimulatedStats ? Number(simStats.map_deathless_pct ?? 0) : 0;
  const fitnessVal = simMeta && Number(simMeta.score) > 0
    ? Number(simMeta.score)
    : Math.round((radar.bossing + radar.clear + radar.tank) / 3);

  const buildObj = {
    id: savedId,
    isImportedPob: true,
    hasSimulatedStats,
    archetypeKey: `${ascendancy}::${mainSkill}`,
    className,
    ascendancy,
    mainSkill,
    customTitle,
    budgetTier: "imported",
    charLevel,
    defenseProfile: es > life * 0.8 ? "es_hybrid" : (statMap.Armour || 0) > (statMap.Evasion || 0) ? "life_armour" : "life_evasion",
    offenseProfile: "imported_pob",
    weaponType,
    divines: 0,
    fitness: fitnessVal,
    dps: effDpsFinal,
    pobDps: dps > effDpsFinal * 1.06 ? dps : effDpsFinal,
    ehp: effEhpFinal,
    bossKillPct,
    bossFirstAttemptPct,
    bossDeathlessPct,
    bossTtk,
    mapsPerHour,
    mapSurvivalPct,
    hcStressPassed: hasSimulatedStats ? Boolean(simStats.hc_stress_passed) : false,
    hcStressMargin: hasSimulatedStats ? Number(simStats.hc_stress_margin ?? 0) : 0,
    manaPct: 100,
    deflectPct: Math.round(statMap.DeflectChance || 0),
    physMaxHit: physMaxHit || null,
    eleMaxHit: eleMaxHit || null,
    chaosMaxHit: chaosMaxHit || null,
    life: life || null,
    es: es || null,
    evadePct: Math.round(statMap.EvadeChance || 0),
    blockPct: Math.round(statMap.EffectiveBlockChance || 0),
    fireRes: Math.round(statMap.FireResist || 0),
    coldRes: Math.round(statMap.ColdResist || 0),
    lightningRes: Math.round(statMap.LightningResist || 0),
    chaosRes: Math.round(statMap.ChaosResist || 0),
    critChance: statMap.CritChance !== undefined ? Number(statMap.CritChance.toFixed(1)) : null,
    critMult: statMap.CritMultiplier !== undefined ? Number(statMap.CritMultiplier.toFixed(2)) : null,
    speed: statMap.Speed !== undefined ? Number(statMap.Speed.toFixed(2)) : null,
    moveSpeedPct,
    lifeRegen: Math.round(statMap.LifeRegenRecovery || 0),
    manaRegen: Math.round(statMap.ManaRegenRecovery || 0),
    spirit: Math.round(statMap.Spirit || 0),
    spiritUnreserved: Math.round(statMap.SpiritUnreserved || 0),
    pobVerified: true,
    radar,
    comboPartner: "",
    comboMechanic: "",
    clearSkill: "",
    oneButton: false,
    skillGroups,
    keystones,
    keystoneNodes,
    ascNotableNodes,
    ascGrantedSkills: [],
    anoint,
    anointNodeId,
    uniques,
    mainNodes,
    ascNodes,
    ws1Nodes,
    ws2Nodes,
    attrChoices,
  };

  const singleStage = {
    stage: 1,
    level: charLevel,
    label: hasSimulatedStats ? "M.E.T.A. Optimized Snapshot" : "Imported PoB2 Snapshot",
    gearTier: "imported",
    skill: mainSkill,
    uncutTier: 13,
    pivotedFrom: null,
    supports: skillGroups[0] ? skillGroups[0].gems.slice(1).map((g) => g.n) : [],
    spiritGems: skillGroups.filter((g) => g.role === "spirit" && g.gems?.[0]?.n).map((g) => g.gems[0].n),
    passiveCount: mainNodes.length,
    ascPoints: ascNodes.filter((nid) => {
      const nd = topo?.nodes?.[String(nid)];
      return !(nd && (nd.free || nd.t === "a"));
    }).length,
    newNodesCount: mainNodes.length,
    respecs: 0,
    ...(hasSimulatedStats ? {
      bossKillPct,
      bossFirstAttemptPct,
      bossDeathlessPct,
      bossTtk,
      mapsPerHour,
      mapSurvivalPct,
    } : {}),
    keystones,
    ascNotables: ascNotableNodes.map((nid) => topo?.nodes?.[String(nid)]?.n).filter(Boolean),
    nodes: [...mainNodes, ...ws2Nodes, ...ascNodes],
    ws1: ws1Nodes,
    ws2: ws2Nodes,
    skillGroups: skillGroups.map((g) => ({
      name: g.gems[0].n,
      supports: g.gems.slice(1).map((x) => x.n),
      level: g.gems[0].l,
      quality: g.gems[0].q,
    })),
    gearSlots,
  };

  const exportData = {
    id: savedId,
    pobCode: rawCodeOrXml.trim().startsWith("<") ? "" : rawCodeOrXml.trim(),
    poe2BuildJson: null,
    gearSlots,
    levelingStages: [singleStage],
  };

  return {
    savedId,
    savedAt: new Date().toISOString(),
    treeVersion: topo?.treeVersion || "0_5",
    note: "Imported from PoB2",
    activeStageIdx: 0,
    checkedGear: {},
    build: buildObj,
    exportData,
  };
}
