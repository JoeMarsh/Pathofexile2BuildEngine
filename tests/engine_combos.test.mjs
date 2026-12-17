import assert from "node:assert/strict";
import test from "node:test";
import { engineCombos, forComboContext, markComparison, matchesEngineCombo, variantStageLinks, gainPercent, roleCode } from "../site/engine_combos.js";

test("role recommendations use their own share code and respect variant and stage", () => {
  const boss = { status: "kept", baseline: 1200, value: 1200 };
  const mapping = { status: "selected", metric: "mapsPerHour", baseline: 4, value: 5, changes: [{ to: "Chain III" }], pobCode: "map-sc" };
  const build = { mainSkill: "Snipe", loadouts: { boss: mapping } };
  const variant = { pobCode: "guide-sc", loadouts: { boss, mapping } };
  const sc = forComboContext(build, variant, true);
  assert.equal(roleCode(sc, "boss"), "guide-sc");
  assert.equal(roleCode(sc, "mapping"), "map-sc");
  assert.equal(gainPercent(mapping), "25.0");
  assert.equal(matchesEngineCombo(sc, "chain iii"), true);
  assert.deepEqual(engineCombos(sc).map(c => c.scope), ["mapping"]);
  assert.match(engineCombos(sc)[0].metric, /5.00 simulated T15 maps\/hour/);
  const old = { loadouts: { mapping: { ...mapping, metric: undefined } } };
  assert.equal(roleCode(old, "mapping"), "");
  assert.equal(engineCombos(old).length, 0);
  const firstClear = { loadouts: { mapping: { ...mapping, baseline: 0 } } };
  assert.equal(engineCombos(firstClear)[0].metric, "5.00 simulated T15 maps/hour");
  const hc = forComboContext(build, { pobCode: "hc", loadouts: { boss } }, true);
  assert.equal(roleCode(hc, "mapping"), "");
  assert.equal(matchesEngineCombo(hc, "chain"), false);
  assert.equal(roleCode(forComboContext(build, variant, false), "boss"), "");
  assert.equal(roleCode(forComboContext(build, {}, true), "boss"), "");
  assert.equal(roleCode({ loadoutBase: "guide", loadouts: { boss: { ...mapping, pobCode: null } } }, "boss"), "");
});

test("native downloads use the active variant's endgame gems even on a shared tree", () => {
  const stage = { skillGroups: [{ name: "Freezing Mark" }] };
  const variant = { skillGroups: [
    { role: "mark", gems: [{ n: "Sniper's Mark", l: 20, q: 20 }, { n: "Charged Mark" }] },
    { role: "spirit", gems: [{ n: "Herald of Thunder", l: 19, q: 10 }] },
  ] };
  assert.deepEqual(variantStageLinks(stage, variant, true), [
    { role: "mark", name: "Sniper's Mark", level: 20, quality: 20, supports: ["Charged Mark"] },
    { role: "spirit", name: "Herald of Thunder", level: 19, quality: 10, supports: [] },
  ]);
  assert.equal(variantStageLinks(stage, variant, false), stage.skillGroups);
  assert.equal(variantStageLinks(stage, null, true), stage.skillGroups);
});

test("the selected mapping tie-break leads the table, with a variant-specific measured gain", () => {
  const original = { mark: "Freezing Mark", herald: "Herald of Ice", original: true, dps: 100 };
  const ice = { ...original, mark: "Sniper's Mark", original: false, dps: 134 };
  const winner = { ...ice, herald: "Herald of Thunder", mapping: true };
  const choice = { ...winner, trials: [original, ice, winner] };
  const { rows, delta } = markComparison(choice);
  assert.equal(Math.round(delta), 34);
  assert.equal(rows[0].herald, winner.herald);
  assert.deepEqual(rows.map(r => r.selected), [true, false, false]);
  assert.equal(markComparison({ ...choice, trials: [ice, winner] }).delta, null);
  assert.equal(markComparison({ ...choice, trials: [winner] }), null);
  const build = { markSearch: choice };
  assert.equal(forComboContext({}, build, true).markSearch, choice);
  assert.equal(forComboContext(build, {}, true).markSearch, null);
  assert.equal(forComboContext(build, build, false).markSearch, null);
});

const mechanic = {
  label: "Cold hits → Ignite",
  pieces: ["The Three Dragons", "Snipe"],
  metric: "599,892 Ignite DPS",
};
const sc = { mechanicCombos: [mechanic], comboPartner: "", comboMechanic: "" };
const hc = { comboPartner: "Escape Shot", comboMechanic: "freeze" };

test("mechanics count for the filter and search even without a blueprint", () => {
  assert.deepEqual(engineCombos(sc), [mechanic]);
  assert.ok(matchesEngineCombo(sc, "ignite"));
  assert.ok(matchesEngineCombo(sc, "three dragons"));
  assert.equal(matchesEngineCombo(sc, "freeze"), false);
  assert.deepEqual(engineCombos({}), []);
});

test("switching playstyle or checkpoint clears inapplicable combo details", () => {
  const build = { ...sc };
  const hard = forComboContext(build, hc, true);
  assert.deepEqual(engineCombos(hard), []);
  assert.equal(hard.comboPartner, "Escape Shot");
  assert.deepEqual(engineCombos(forComboContext(hard, sc, true)), [mechanic]);
  assert.deepEqual(engineCombos(forComboContext(build, sc, false)), []);
  assert.deepEqual(engineCombos(build), [mechanic]);
});

test("measured blueprint lift remains separate from observed output", () => {
  const blueprint = { label: "Strength stack", synergy_ratio: 1.98 };
  const both = { ...sc, discovered_combo: blueprint };
  assert.deepEqual(engineCombos(both), [blueprint, mechanic]);
  assert.ok(matchesEngineCombo(both, "strength"));
  assert.deepEqual(engineCombos(forComboContext(both, sc, false)), []);
  assert.deepEqual(engineCombos(forComboContext(both, { ...hc, discovered_combo: null }, true)), []);
  assert.deepEqual(engineCombos({ discovered_combo: blueprint }), [blueprint]);
});
