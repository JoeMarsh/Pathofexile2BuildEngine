/**
 * Retrain-proof full build snapshot store backed by IndexedDB
 * (with automatic localStorage fallback if IndexedDB is unavailable).
 *
 * Each record stores the complete self-contained build summary AND full export
 * payload (PoB2 share code, gear slots, 6 leveling stages, PoE2 Trade slugs,
 * and .build JSON) so saved builds remain 100% inspectable & downloadable even
 * after future retraining sweeps rotate builds out of `site/data/`.
 */

const DB_NAME = "poeengine_saved_builds_v1";
const DB_VERSION = 1;
const STORE_NAME = "snapshots";
const LS_FALLBACK_KEY = "poeengine_saved_snapshots_fallback_v1";

let dbPromise = null;

function openDb() {
  if (dbPromise) return dbPromise;
  dbPromise = new Promise((resolve, reject) => {
    if (typeof indexedDB === "undefined") {
      reject(new Error("IndexedDB unavailable"));
      return;
    }
    const req = indexedDB.open(DB_NAME, DB_VERSION);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(STORE_NAME)) {
        db.createObjectStore(STORE_NAME, { keyPath: "savedId" });
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error || new Error("IndexedDB open failed"));
  });
  return dbPromise;
}

function readFallbackMap() {
  try {
    const raw = localStorage.getItem(LS_FALLBACK_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

function writeFallbackMap(mapObj) {
  localStorage.setItem(LS_FALLBACK_KEY, JSON.stringify(mapObj));
}

export async function listSavedBuilds() {
  try {
    const db = await openDb();
    const rows = await new Promise((resolve, reject) => {
      const tx = db.transaction(STORE_NAME, "readonly");
      const req = tx.objectStore(STORE_NAME).getAll();
      req.onsuccess = () => resolve(req.result || []);
      req.onerror = () => reject(req.error);
    });
    return rows.sort((a, b) => String(b.savedAt || "").localeCompare(String(a.savedAt || "")));
  } catch {
    const rows = Object.values(readFallbackMap());
    return rows.sort((a, b) => String(b.savedAt || "").localeCompare(String(a.savedAt || "")));
  }
}

export async function putSavedBuild(record) {
  const clean = {
    savedId: String(record.savedId),
    savedAt: record.savedAt || new Date().toISOString(),
    sourceVersion: record.sourceVersion || null,
    treeVersion: record.treeVersion || "0_5",
    note: String(record.note || ""),
    activeStageIdx: Number.isFinite(record.activeStageIdx) ? record.activeStageIdx : 0,
    checkedGear: record.checkedGear && typeof record.checkedGear === "object" ? record.checkedGear : {},
    build: record.build,
    exportData: record.exportData,
  };
  const db = await openDb().catch(() => null);
  if (!db) {
    const map = readFallbackMap();
    map[clean.savedId] = clean;
    writeFallbackMap(map);
    return clean;
  }
  // A failed transaction must leave the existing snapshot intact in the same store.
  await new Promise((resolve, reject) => {
    const tx = db.transaction(STORE_NAME, "readwrite");
    tx.objectStore(STORE_NAME).put(clean);
    tx.oncomplete = () => resolve();
    tx.onabort = () => reject(tx.error || new Error("Could not save this build."));
  });
  return clean;
}

export async function deleteSavedBuild(savedId) {
  try {
    const db = await openDb();
    await new Promise((resolve, reject) => {
      const tx = db.transaction(STORE_NAME, "readwrite");
      tx.objectStore(STORE_NAME).delete(String(savedId));
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
  } catch {
    const map = readFallbackMap();
    delete map[String(savedId)];
    writeFallbackMap(map);
  }
}

export function buildBackupBundle(records) {
  return JSON.stringify(
    {
      app: "poeengine",
      schemaVersion: 1,
      exportedAt: new Date().toISOString(),
      builds: records,
    },
    null,
    2
  );
}

export function parseBackupBundle(jsonText) {
  const parsed = JSON.parse(jsonText);
  let list = [];
  if (parsed && Array.isArray(parsed.builds)) {
    list = parsed.builds;
  } else if (Array.isArray(parsed)) {
    list = parsed;
  } else if (parsed && parsed.build && parsed.exportData) {
    list = [parsed];
  } else {
    throw new Error("Unrecognized PoE Engine backup JSON format.");
  }
  const valid = [];
  for (const item of list) {
    if (!item || !item.build || !item.build.id || !item.exportData) continue;
    valid.push({
      savedId: String(item.savedId || item.build.id),
      savedAt: item.savedAt || new Date().toISOString(),
      sourceVersion: item.sourceVersion || null,
      treeVersion: item.treeVersion || "0_5",
      note: String(item.note || ""),
      activeStageIdx: Number.isFinite(item.activeStageIdx) ? item.activeStageIdx : 0,
      checkedGear: item.checkedGear && typeof item.checkedGear === "object" ? item.checkedGear : {},
      build: item.build,
      exportData: item.exportData,
    });
  }
  if (!valid.length) {
    throw new Error("No valid PoE Engine build snapshots found in file.");
  }
  return valid;
}
