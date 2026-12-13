import assert from "node:assert/strict";
import test from "node:test";
import { buildChanges, matchingGearChecks } from "../site/build_updates.js";
import { buildBackupBundle, parseBackupBundle } from "../site/saved_store.js";

function snapshot() {
  const boots = { slot: "Boots", base: "Boots", mods: ["+20 to maximum Life"] };
  return {
    savedId: "example",
    sourceVersion: "v1",
    build: { id: "example", dps: 100, mainNodes: [3], uniques: [{ name: "Example", slot: "Helmet" }] },
    exportData: {
      gearSlots: [structuredClone(boots)],
      levelingStages: [{ stage: 1, gearSlots: [boots] }],
    },
    checkedGear: { "endgame:Boots": true, "s1:Boots": true },
  };
}

test("ranking, pricing and trade link changes leave the saved setup current", () => {
  const saved = snapshot();
  const { build, exportData } = snapshot();
  build.fitness = 87;
  build.uniques[0].price = 5;
  exportData.gearSlots[0].tradeUrl = "new";
  assert.deepEqual(buildChanges(saved, build, exportData), []);
  assert.deepEqual(matchingGearChecks(saved, exportData), saved.checkedGear);
});

test("updates can be detected before loading an export, excluding archives and imports", () => {
  const saved = snapshot();
  const live = { ...saved.build, dps: 200, mainNodes: [4], skillGroups: ["New skill"] };
  assert.deepEqual(buildChanges(saved, live), ["Stats", "Skills", "Passive tree"]);
  assert.deepEqual(buildChanges(saved, undefined), []);
  assert.deepEqual(buildChanges(saved, { ...live, id: "other" }), []);
  saved.build.isImportedPob = true;
  assert.deepEqual(buildChanges(saved, live), []);
});

test("a new mod only clears the check for that item and stage", () => {
  const saved = snapshot();
  const { build, exportData } = snapshot();
  exportData.levelingStages[0].gearSlots[0].mods = ["+30 to maximum Life"];
  assert.deepEqual(buildChanges(saved, build, exportData), ["Leveling"]);
  assert.deepEqual(matchingGearChecks(saved, exportData), { "endgame:Boots": true });
  exportData.gearSlots = [];
  assert.deepEqual(buildChanges(saved, build, exportData), ["Gear", "Leveling"]);
  assert.deepEqual(matchingGearChecks(saved, exportData), {});
});

test("backups round-trip the source version and older backups still load", () => {
  const saved = snapshot();
  const [restored] = parseBackupBundle(buildBackupBundle([saved]));
  assert.equal(restored.sourceVersion, saved.sourceVersion);
  assert.deepEqual(restored.checkedGear, saved.checkedGear);
  delete saved.sourceVersion;
  assert.equal(parseBackupBundle(JSON.stringify(saved))[0].sourceVersion, null);
});
