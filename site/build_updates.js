// Compare the setup, ignoring rankings, prices, generated trade URLs and dates.
function same(a, b) {
  if (a === b) return true;
  if (!a || !b || typeof a !== "object" || typeof b !== "object") return false;
  const keys = Object.keys(a);
  return keys.length === Object.keys(b).length &&
    keys.every(k => Object.hasOwn(b, k) && same(a[k], b[k]));
}

function itemSpec(item) {
  return [item.slot, item.rarity, item.name, item.base, item.mods];
}

function stageSpec(stage) {
  return { ...stage, gearSlots: stage.gearSlots?.map(itemSpec) };
}

export function buildChanges(saved, live, latestExport) {
  if (!saved || !live || saved.build.isImportedPob || saved.build.id !== live.id) return [];
  const old = saved.build;
  const changed = (...keys) => keys.some(key => !same(old[key], live[key]));
  const changes = [];
  if (changed("charLevel", "weaponType", "defenseProfile", "oneButton")) changes.push("Setup");
  if (changed("dps", "ehp", "life", "es", "manaPct", "fireRes", "coldRes", "lightningRes", "chaosRes",
    "physMaxHit", "eleMaxHit", "chaosMaxHit", "bossKillPct", "mapsPerHour")) changes.push("Stats");
  if (changed("skillGroups", "clearSkill", "comboPartner", "skillMinionName")) changes.push("Skills");
  if (changed("mainNodes", "ascNodes", "ws1Nodes", "ws2Nodes", "anoint")) changes.push("Passive tree");
  const prev = saved.exportData;
  const uniques = build => build.uniques?.map(item => [item.slot, item.name]);
  if (!same(uniques(old), uniques(live)) ||
    (latestExport && !same(prev.gearSlots?.map(itemSpec), latestExport.gearSlots?.map(itemSpec)))) changes.push("Gear");
  if (latestExport && !same(prev.levelingStages?.map(stageSpec), latestExport.levelingStages?.map(stageSpec))) {
    changes.push("Leveling");
  }
  if (latestExport && !changes.length &&
    (prev.pobCode !== latestExport.pobCode || !same(prev.poe2BuildJson, latestExport.poe2BuildJson))) {
    changes.push("Build export");
  }
  return changes;
}

// A slot alone isn't enough to identify an item when a build is revised.
export function matchingGearChecks(saved, latestExport) {
  const checks = {};
  function match(prefix, before = [], after = []) {
    for (const item of after) {
      const key = prefix + ":" + item.slot;
      if (!saved.checkedGear?.[key]) continue;
      const previous = before.find(old => old.slot === item.slot);
      if (previous && same(itemSpec(previous), itemSpec(item))) checks[key] = true;
    }
  }
  match("endgame", saved.exportData.gearSlots, latestExport.gearSlots);
  for (const stage of latestExport.levelingStages || []) {
    const old = saved.exportData.levelingStages?.find(entry => entry.stage === stage.stage);
    if (old) match("s" + stage.stage, old.gearSlots, stage.gearSlots);
  }
  return checks;
}
