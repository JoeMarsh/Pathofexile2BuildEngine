// Keep measured changes, observed mechanics and blueprint lifts separate.
export function engineCombos(build) {
  const mechanics = Array.isArray(build?.mechanicCombos) ? build.mechanicCombos : [];
  const all = build?.discovered_combo ? [build.discovered_combo, ...mechanics] : [...mechanics];
  for (const mode of ["boss", "mapping"]) {
    const pick = build?.loadouts?.[mode];
    if (pick?.status !== "selected" || !pick.changes?.length) continue;
    if (mode === "mapping" && pick.metric !== "mapsPerHour") continue;
    all.push({
      loadout: true, scope: mode, label: mode === "boss" ? "Bossing setup" : "Mapping setup",
      pieces: [build.mainSkill, ...pick.changes.map(c => c.to)].filter(Boolean),
      metric: mode === "boss" ? `+${gainPercent(pick)}% sustained DPS`
        : `${pick.value.toFixed(2)} simulated T15 maps/hour${pick.baseline ? ` (+${gainPercent(pick)}%)` : ""}`,
    });
  }
  return all;
}

export function gainPercent(pick) {
  return pick?.baseline > 0 ? (100 * (pick.value / pick.baseline - 1)).toFixed(1) : null;
}

export function roleCode(build, mode) {
  const pick = build?.loadouts?.[mode];
  if (mode === "mapping" && pick?.metric !== "mapsPerHour") return "";
  if (pick?.status === "selected") return pick.pobCode || "";
  if (pick?.status === "kept") return build.loadoutBase || "";
  return "";
}

export function forComboContext(build, variant, endgame) {
  if (!endgame) {
    return { ...build, mechanicCombos: [], markSearch: null, loadouts: null, loadoutBase: "",
      discovered_combo: null, comboPartner: "", comboMechanic: "" };
  }
  if (!variant) return build;
  return {
    ...build,
    loadouts: variant.loadouts || null,
    loadoutBase: variant.pobCode || "",
    markSearch: variant.markSearch || null,
    discovered_combo: Object.hasOwn(variant, "discovered_combo") ? variant.discovered_combo : build.discovered_combo,
    mechanicCombos: variant.mechanicCombos || [],
    comboPartner: variant.comboPartner ?? build.comboPartner,
    comboMechanic: variant.comboMechanic ?? build.comboMechanic,
  };
}

export function markComparison(choice) {
  if (!choice || !Array.isArray(choice.trials) || choice.trials.length < 2) return null;
  const baseline = choice.trials.find(t => t.original);
  const delta = baseline?.dps > 0 ? 100 * (choice.dps / baseline.dps - 1) : null;
  const rows = choice.trials.map(t => ({
    ...t, selected: t.mark === choice.mark && t.herald === choice.herald,
  })).sort((a, b) => Number(b.selected) - Number(a.selected) || b.dps - a.dps);
  return { rows, delta };
}

// Dedicated variants can share a tree and still have different skills.
export function variantStageLinks(stage, variant, endgame) {
  if (!endgame || !variant?.skillGroups?.length) return stage.skillGroups || [];
  return variant.skillGroups.filter(group => group.gems?.length).map(group => {
    const [main, ...supports] = group.gems;
    return {
      role: group.role, name: main.n, level: main.l, quality: main.q,
      supports: supports.map(gem => gem.n),
    };
  });
}

export function matchesEngineCombo(build, query) {
  return engineCombos(build).some((combo) =>
    [combo.label, combo.summary, combo.stat_axis, combo.metric, combo.scope, ...(combo.steps || []), ...(combo.pieces || [])]
      .some((value) => String(value || "").toLowerCase().includes(query))
  );
}
