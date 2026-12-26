"""Radar #1 — Automated "Player vs. Engine" Drop-One Anomaly Radar.

Strictly read-only offline diagnostic tool. Accepts real player builds (archived/imported
specs JSONL, PoB XML/share-code directory, or archive JSON) plus optional poe.ninja CSV
adoption weights, runs fast drop-one counterfactual ablations across:
  1. Equipped unique items
  2. Linked support gems on the main skill
  3. Allocated passive tree keystones
  4. Secondary skill groups

Aggregates `delta_dps_pct` and `delta_ehp_pct` by piece across builds and flags
anomalies where players equip/allocate a piece yet the engine measures <= 0.5% DPS gain
AND <= 0.5% EHP gain. Cross-references `verified_interactions.json` to tag each anomaly
as `verified`, `unverified_hypothesis`, `disproved`, or `UNKNOWN (new gap!)`.

Usage:
    python scripts/player_anomaly_radar.py --entries cohort/entries.jsonl --json-out out.json --md-out out.md
    python scripts/player_anomaly_radar.py --pob-dir refs/ --ninja-csv docs/research/ninja-top20.csv --limit 10
"""

from __future__ import annotations

import argparse
from contextlib import closing
from copy import deepcopy
import csv
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import re
import sys
from typing import Any, Protocol
import xml.etree.ElementTree as ET

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from poe2_engine.config import CACHE_DIR, HONEST_BOSS_CONFIG
from poe2_engine.data_extractor import GameData, load_game_data
from poe2_engine.economy import EconomySnapshot
from poe2_engine.mechanic_primitives import (
    DEFAULT_INTERACTIONS_PATH,
    InteractionRegistry,
    load_verified_interactions,
)
from poe2_engine.pob_runtime import EvaluationResult, PoBWorker
from poe2_engine.pob_xml import decode_pob_code, load_xml_or_code

_PCT_ITEM_RE = re.compile(r"([A-Za-z0-9' -]+?)\s+(\d+(?:\.\d+)?)%")
_CLEAR_UTILITY_KEYWORDS: tuple[str, ...] = (
    "chain",
    "fork",
    "pierce",
    "ricochet",
    "magnified area",
    "area of effect",
    "ancestral call",
    "proliferation",
    "spread",
    "blink",
    "dash",
    "leap",
    "whirling",
    "shield charge",
    "movement",
    "cull",
    "rarity",
    "clarity",
    "vitality",
    "herald",
    "cast on",
    "blasphemy",
)


class AblationWorker(Protocol):
    """Minimal worker protocol satisfied by `PoBWorker` and lightweight test doubles."""

    def evaluate_spec(self, spec: dict[str, Any], **kwargs: Any) -> EvaluationResult: ...

    def evaluate_skills_fast(
        self,
        skills: list[dict[str, Any]],
        main_socket_group: int = 1,
        config: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> EvaluationResult: ...

    def evaluate_tree_fast(
        self,
        class_id: int,
        ascendancy_id: int,
        nodes: list[int],
        attribute_choices: dict[str, int] | None = None,
        weapon_sets: dict[str, int] | None = None,
        active_weapon_set: int | None = None,
        **kwargs: Any,
    ) -> EvaluationResult: ...


@dataclass(frozen=True)
class BuildInput:
    build_id: str
    source: str
    ascendancy: str
    main_skill: str
    spec: dict[str, Any]
    player_weight: float = 1.0


@dataclass(frozen=True)
class BuildPiece:
    kind: str  # "unique" | "support" | "keystone" | "secondary_skill"
    name: str
    slot_or_index: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PieceAblation:
    build_id: str
    ascendancy: str
    main_skill: str
    kind: str
    name: str
    slot_or_index: str
    base_dps: float
    ablated_dps: float
    base_ehp: float
    ablated_ehp: float
    delta_dps_pct: float
    delta_ehp_pct: float
    method: str
    ok: bool = True
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "build_id": self.build_id,
            "ascendancy": self.ascendancy,
            "main_skill": self.main_skill,
            "kind": self.kind,
            "name": self.name,
            "slot_or_index": self.slot_or_index,
            "base_dps": round(self.base_dps, 2),
            "ablated_dps": round(self.ablated_dps, 2),
            "base_ehp": round(self.base_ehp, 2),
            "ablated_ehp": round(self.ablated_ehp, 2),
            "delta_dps_pct": round(self.delta_dps_pct, 4),
            "delta_ehp_pct": round(self.delta_ehp_pct, 4),
            "method": self.method,
            "ok": self.ok,
            "error": self.error,
        }


@dataclass
class NinjaWeights:
    archetype_chars: dict[tuple[str, str], float] = field(default_factory=dict)
    skill_chars: dict[str, float] = field(default_factory=dict)
    piece_chars: dict[str, float] = field(default_factory=dict)
    piece_adoption_pct: dict[str, float] = field(default_factory=dict)

    def build_weight(self, ascendancy: str, main_skill: str) -> float:
        asc = (ascendancy or "").strip().lower()
        sk = (main_skill or "").strip().lower()
        if (asc, sk) in self.archetype_chars:
            return self.archetype_chars[(asc, sk)]
        if sk in self.skill_chars:
            return self.skill_chars[sk]
        return 1.0

    def direct_piece_chars(self, piece_name: str) -> float:
        return self.piece_chars.get((piece_name or "").strip().lower(), 0.0)

    def direct_piece_pct(self, piece_name: str) -> float | None:
        return self.piece_adoption_pct.get((piece_name or "").strip().lower())


def load_ninja_weights(csv_path: Path | None) -> NinjaWeights:
    """Parse poe.ninja archetype CSV (`ninja-top20.csv` / `top50.csv`) or piece-adoption CSV."""
    weights = NinjaWeights()
    if csv_path is None or not csv_path.is_file():
        return weights

    with csv_path.open(encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            if not row:
                continue
            low = {str(k).strip().lower(): (v or "").strip() for k, v in row.items() if k is not None}
            chars_raw = low.get("characters") or low.get("chars") or low.get("count") or "0"
            try:
                chars = float(chars_raw.replace(",", ""))
            except ValueError:
                chars = 0.0

            # Piece-level adoption CSV support (e.g. piece/name/item/gem/keystone, adoption_pct/share_pct, characters)
            piece_name = (
                low.get("piece")
                or low.get("piece_name")
                or low.get("item")
                or low.get("unique")
                or low.get("gem")
                or low.get("keystone")
                or low.get("name")
                or ""
            )
            if piece_name:
                key = piece_name.lower()
                if chars > 0:
                    weights.piece_chars[key] = weights.piece_chars.get(key, 0.0) + chars
                pct_raw = low.get("adoption_pct") or low.get("share_pct") or low.get("pct") or ""
                if pct_raw:
                    try:
                        pct_val = float(pct_raw.rstrip("%"))
                        weights.piece_adoption_pct[key] = max(pct_val, weights.piece_adoption_pct.get(key, 0.0))
                    except ValueError:
                        pass

            # Archetype-level CSV support (ninja-top20.csv / top50.csv)
            asc = low.get("ascendancy") or low.get("class") or ""
            skill = low.get("main_skill") or low.get("ninja_skill") or low.get("skill") or ""
            if asc and skill and chars > 0:
                k = (asc.lower(), skill.lower())
                weights.archetype_chars[k] = weights.archetype_chars.get(k, 0.0) + chars
                weights.skill_chars[skill.lower()] = weights.skill_chars.get(skill.lower(), 0.0) + chars

                # Extract linked support & co-skill adoption counts when present
                for col in ("linked_gems", "co_skills", "uniques", "keystones"):
                    blob = low.get(col) or ""
                    for m in _PCT_ITEM_RE.finditer(blob):
                        pname = m.group(1).strip().lstrip(",").strip()
                        pct = float(m.group(2))
                        if pname:
                            pkey = pname.lower()
                            weights.piece_chars[pkey] = weights.piece_chars.get(pkey, 0.0) + chars * (pct / 100.0)
                            weights.piece_adoption_pct[pkey] = max(pct, weights.piece_adoption_pct.get(pkey, 0.0))
    return weights


def _eval_dps(ev: EvaluationResult) -> float:
    if not ev.ok:
        return 0.0
    st = ev.stats
    return max(
        0.0,
        float(st.effective_dps or 0.0),
        float(st.combined_dps or 0.0),
        float(st.full_dps or 0.0),
        float(st.total_dps or 0.0) + float(st.total_dot_dps or 0.0),
    )


def _eval_ehp(ev: EvaluationResult) -> float:
    if not ev.ok:
        return 0.0
    return max(0.0, float(ev.stats.total_ehp or 0.0))


def _pct_contribution(base_val: float, ablated_val: float) -> float:
    """Percent contribution of the removed piece: `(base - ablated) / base * 100`."""
    if base_val <= 1e-9:
        return 0.0
    val = ((base_val - ablated_val) / base_val) * 100.0
    return val if math.isfinite(val) else 0.0


def _active_xml_child(parent: ET.Element | None, tag: str, attr: str) -> ET.Element | None:
    if parent is None:
        return None
    target = parent.get(attr, "1")
    children = parent.findall(tag)
    if not children:
        return None
    for ch in children:
        if ch.get("id", "1") == target:
            return ch
    return children[0]


def xml_to_ablation_spec(xml_text: str, game_data: GameData | None = None) -> tuple[dict[str, Any], str, str]:
    """Convert PoB2 XML into an `evaluate_spec`-compatible dict, returning `(spec, ascendancy, main_skill)`."""
    doc = ET.fromstring(xml_text.strip())
    build_el = doc.find("Build")
    asc_name = (build_el.get("ascendClassName") if build_el is not None else "") or ""

    if game_data is not None:
        try:
            from poe2_engine.rotation_import import _seed

            spec = _seed(game_data, doc)
            main_sk = ""
            if spec.get("skills") and spec["skills"][0].get("gems"):
                main_sk = str(spec["skills"][0]["gems"][0].get("name") or "")
            return spec, asc_name, main_sk
        except Exception:
            pass

    # Standalone lightweight XML -> spec parser (handles synthetic/partial XMLs cleanly)
    level = int((build_el.get("level") if build_el is not None else "95") or "95")
    main_group_idx = int((build_el.get("mainSocketGroup") if build_el is not None else "1") or "1")
    tree_el = doc.find("Tree")
    specs = tree_el.findall("Spec") if tree_el is not None else []
    active_spec_i = max(0, int((tree_el.get("activeSpec") if tree_el is not None else "1") or "1") - 1)
    tree_spec = specs[active_spec_i] if active_spec_i < len(specs) else (specs[0] if specs else None)

    class_id = int((tree_spec.get("classId") if tree_spec is not None else "0") or "0")
    asc_id = int((tree_spec.get("ascendClassId") if tree_spec is not None else "0") or "0")
    nodes: list[int] = []
    if tree_spec is not None and tree_spec.get("nodes"):
        nodes = [int(x) for x in tree_spec.get("nodes", "").split(",") if x.strip().isdigit()]

    attr_choices: dict[str, int] = {}
    weapon_sets: dict[str, int] = {}
    if tree_spec is not None:
        attrs = tree_spec.find("Overrides/AttributeOverride")
        if attrs is not None:
            for idx, key in enumerate(("strNodes", "dexNodes", "intNodes"), 1):
                for nid in (attrs.get(key) or "").split(","):
                    if nid.strip().isdigit():
                        attr_choices[nid.strip()] = idx
        for ov in tree_spec.findall("Overrides/VariantOverride"):
            nid = (ov.get("nodeId") or "").strip()
            eff = (ov.get("effectId") or "").strip()
            if nid and eff.isdigit():
                attr_choices[nid] = int(eff)
        for ws in (1, 2, 3):
            ws_el = tree_spec.find(f"WeaponSet{ws}")
            if ws_el is not None:
                for nid in (ws_el.get("nodes") or "").split(","):
                    if nid.strip().isdigit():
                        weapon_sets[nid.strip()] = ws

    items_list: list[dict[str, Any]] = []
    items_el = doc.find("Items")
    if items_el is not None:
        raw_by_id = {
            (it.get("id") or ""): (it.text or "").strip()
            for it in items_el.findall("Item")
            if it.get("id") and (it.text or "").strip()
        }
        item_set = _active_xml_child(items_el, "ItemSet", "activeItemSet")
        slot_elems = item_set.findall("Slot") if item_set is not None else items_el.findall("Slot")
        for sl in slot_elems:
            iid = sl.get("itemId") or ""
            sname = sl.get("name") or ""
            if sname and iid in raw_by_id:
                items_list.append({"slot": sname, "raw": raw_by_id[iid]})
        if tree_spec is not None:
            for sock in tree_spec.findall("Sockets/Socket"):
                iid = sock.get("itemId") or ""
                nid = sock.get("nodeId") or ""
                if nid and iid in raw_by_id:
                    items_list.append({"slot": f"Jewel {nid}", "raw": raw_by_id[iid]})

    skills_list: list[dict[str, Any]] = []
    skills_el = doc.find("Skills")
    skill_set = _active_xml_child(skills_el, "SkillSet", "activeSkillSet")
    raw_groups = skill_set.findall("Skill") if skill_set is not None else (skills_el.findall("Skill") if skills_el is not None else [])
    remapped_main = 1
    for orig_idx, grp in enumerate(raw_groups, 1):
        if grp.get("enabled") == "false":
            continue
        gems_out = []
        for g in grp.findall("Gem"):
            if g.get("enabled") == "false":
                continue
            gname = (g.get("nameSpec") or g.get("skillId") or "").strip()
            if not gname:
                continue
            gems_out.append(
                {
                    "name": gname,
                    "level": int(g.get("level") or "20"),
                    "quality": int(g.get("quality") or "0"),
                    "enabled": True,
                }
            )
        if not gems_out:
            continue
        skills_list.append(
            {
                "label": grp.get("label") or "",
                "enabled": True,
                "includeInFullDPS": grp.get("includeInFullDPS") == "true",
                "gems": gems_out,
            }
        )
        if orig_idx == main_group_idx:
            remapped_main = len(skills_list)

    main_sk = ""
    if skills_list and 1 <= remapped_main <= len(skills_list):
        main_sk = str(skills_list[remapped_main - 1]["gems"][0]["name"])
    elif skills_list:
        remapped_main = 1
        main_sk = str(skills_list[0]["gems"][0]["name"])

    spec = {
        "level": level,
        "classId": class_id,
        "ascendancyId": asc_id,
        "nodes": nodes,
        "attributeChoices": attr_choices,
        "weaponSets": weapon_sets,
        "items": items_list,
        "skills": skills_list,
        "mainSocketGroup": remapped_main,
        "activeWeaponSet": 1,
        "config": dict(HONEST_BOSS_CONFIG),
        "includeGroupWitness": False,
        "includeExports": False,
    }
    return spec, asc_name, main_sk


def _entry_to_build_input(
    record: dict[str, Any],
    idx: int,
    source: str,
    game_data: GameData | None,
    economy: EconomySnapshot | None,
    ninja_weights: NinjaWeights,
) -> BuildInput | None:
    """Convert an arbitrary JSONL/archive row into a `BuildInput`."""
    # Direct spec row: {"id": ..., "spec": {...}} or raw spec dict
    if isinstance(record.get("spec"), dict) or isinstance(record.get("audit_spec"), dict):
        spec = deepcopy(record.get("spec") or record["audit_spec"])
        entry = record.get("entry") or {}
        asc = str(record.get("ascendancy") or entry.get("ascendancy_name") or "")
        main_idx = max(0, int(spec.get("mainSocketGroup") or 1) - 1)
        skills = spec.get("skills") or []
        main_sk = str(record.get("main_skill") or entry.get("main_skill") or "")
        if not main_sk and main_idx < len(skills) and skills[main_idx].get("gems"):
            main_sk = str(skills[main_idx]["gems"][0].get("name") or "")
        bid = str(record.get("id") or record.get("name") or f"{asc}:{main_sk}#{idx}")
        return BuildInput(
            build_id=bid,
            source=source,
            ascendancy=asc,
            main_skill=main_sk,
            spec=spec,
            player_weight=ninja_weights.build_weight(asc, main_sk),
        )

    if "skills" in record and "items" in record and "nodes" in record:
        spec = deepcopy(record)
        asc = str(record.get("ascendancyName") or record.get("ascendancy") or "")
        main_idx = max(0, int(spec.get("mainSocketGroup") or 1) - 1)
        skills = spec.get("skills") or []
        main_sk = ""
        if main_idx < len(skills) and skills[main_idx].get("gems"):
            main_sk = str(skills[main_idx]["gems"][0].get("name") or "")
        bid = str(record.get("id") or record.get("name") or f"spec#{idx}")
        return BuildInput(
            build_id=bid,
            source=source,
            ascendancy=asc,
            main_skill=main_sk,
            spec=spec,
            player_weight=ninja_weights.build_weight(asc, main_sk),
        )

    # PoB code / XML row: {"code": "...", "url": "..."} or {"pob_xml": "..."}
    raw_xml_or_code = record.get("pob_xml") or record.get("xml") or record.get("code")
    if isinstance(raw_xml_or_code, str) and raw_xml_or_code.strip():
        xml_txt = load_xml_or_code(raw_xml_or_code)
        spec, asc, main_sk = xml_to_ablation_spec(xml_txt, game_data=game_data)
        bid = str(record.get("id") or record.get("url") or f"{asc}:{main_sk}#{idx}")
        return BuildInput(
            build_id=bid,
            source=source,
            ascendancy=asc,
            main_skill=main_sk,
            spec=spec,
            player_weight=ninja_weights.build_weight(asc, main_sk),
        )

    # Archived entry row: {"id": ..., "entry": {...}} (reprice_cohort format) or direct ArchiveEntry dict
    entry_doc = record.get("entry") if isinstance(record.get("entry"), dict) else record
    if isinstance(entry_doc, dict) and "main_skill" in entry_doc and "class_id" in entry_doc:
        if game_data is None:
            return None
        from poe2_engine.site_exporter import _reconstruct_spec_and_gear
        from poe2_engine.trainer import ArchiveEntry

        ae = ArchiveEntry.from_dict(entry_doc)
        econ = economy or EconomySnapshot(league="audit", fetched_at=0.0, source="radar")
        spec, _, _, _ = _reconstruct_spec_and_gear(
            game_data,
            econ,
            ae,
            ae.budget_tier,
            ae.one_button,
            include_exports=False,
            preserve_saved_split=True,
        )
        bid = str(record.get("id") or ae.archetype_key or f"{ae.ascendancy_name}:{ae.main_skill}#{idx}")
        return BuildInput(
            build_id=bid,
            source=source,
            ascendancy=ae.ascendancy_name,
            main_skill=ae.main_skill,
            spec=spec,
            player_weight=ninja_weights.build_weight(ae.ascendancy_name, ae.main_skill),
        )
    return None


def load_builds(
    entries_path: Path | None = None,
    pob_dir: Path | None = None,
    *,
    game_data: GameData | None = None,
    economy: EconomySnapshot | None = None,
    ninja_weights: NinjaWeights | None = None,
    limit: int | None = None,
) -> list[BuildInput]:
    """Load builds from `--entries` JSONL/archive JSON and/or `--pob-dir` directory."""
    weights = ninja_weights or NinjaWeights()
    builds: list[BuildInput] = []

    if entries_path is not None:
        if not entries_path.is_file():
            raise FileNotFoundError(f"Entries file not found: {entries_path}")
        if entries_path.suffix.lower() == ".jsonl":
            with entries_path.open(encoding="utf-8-sig") as fh:
                for idx, line in enumerate(fh, 1):
                    if limit is not None and len(builds) >= limit:
                        break
                    s = line.strip()
                    if not s:
                        continue
                    rec = json.loads(s)
                    b = _entry_to_build_input(rec, idx, str(entries_path), game_data, economy, weights)
                    if b is not None:
                        builds.append(b)
        else:
            payload = json.loads(entries_path.read_text(encoding="utf-8-sig"))
            records: list[dict[str, Any]] = []
            if isinstance(payload, list):
                records = [r for r in payload if isinstance(r, dict)]
            elif isinstance(payload, dict) and ("archetypes" in payload or "cells" in payload):
                for table in ("archetypes", "cells"):
                    for key, doc in (payload.get(table) or {}).items():
                        records.append({"id": key, "entry": doc})
            elif isinstance(payload, dict):
                records = [payload]
            for idx, rec in enumerate(records, 1):
                if limit is not None and len(builds) >= limit:
                    break
                b = _entry_to_build_input(rec, idx, str(entries_path), game_data, economy, weights)
                if b is not None:
                    builds.append(b)

    if pob_dir is not None:
        if not pob_dir.is_dir():
            raise FileNotFoundError(f"PoB directory not found: {pob_dir}")
        exts = {".xml", ".txt", ".pob", ".json"}
        for idx, path in enumerate(sorted(pob_dir.iterdir()), 1):
            if limit is not None and len(builds) >= limit:
                break
            if not path.is_file() or path.suffix.lower() not in exts:
                continue
            if path.suffix.lower() == ".json":
                rec = json.loads(path.read_text(encoding="utf-8-sig"))
                if isinstance(rec, dict):
                    rec.setdefault("id", path.stem)
                    b = _entry_to_build_input(rec, idx, str(path), game_data, economy, weights)
                    if b is not None:
                        builds.append(b)
            else:
                text = path.read_text(encoding="utf-8-sig").strip()
                if not text:
                    continue
                xml_txt = text if text.startswith("<") else decode_pob_code(text)
                spec, asc, main_sk = xml_to_ablation_spec(xml_txt, game_data=game_data)
                builds.append(
                    BuildInput(
                        build_id=path.stem,
                        source=str(path),
                        ascendancy=asc,
                        main_skill=main_sk,
                        spec=spec,
                        player_weight=weights.build_weight(asc, main_sk),
                    )
                )

    return builds


def _parse_unique_name(raw_item: str) -> str | None:
    lines = [ln.strip() for ln in (raw_item or "").splitlines() if ln.strip()]
    if len(lines) < 2:
        return None
    if lines[0].lower() == "rarity: unique":
        return lines[1]
    return None


def extract_build_pieces(
    spec: dict[str, Any],
    base_eval: EvaluationResult,
    game_data: GameData | None = None,
) -> list[BuildPiece]:
    """Identify all equipped uniques, main-skill supports, keystones, and secondary skill groups."""
    pieces: list[BuildPiece] = []

    # 1. Equipped Uniques (slots + uniqueJewel + socketJewels)
    for idx, item in enumerate(spec.get("items") or ()):
        if not isinstance(item, dict):
            continue
        uname = _parse_unique_name(str(item.get("raw") or ""))
        if uname:
            pieces.append(
                BuildPiece(
                    kind="unique",
                    name=uname,
                    slot_or_index=str(item.get("slot") or f"item#{idx}"),
                    detail={"item_index": idx, "location": "items"},
                )
            )
    if isinstance(spec.get("uniqueJewel"), str) and spec["uniqueJewel"].strip():
        uname = _parse_unique_name(spec["uniqueJewel"])
        if uname:
            pieces.append(
                BuildPiece(
                    kind="unique",
                    name=uname,
                    slot_or_index="Unique Jewel",
                    detail={"location": "uniqueJewel"},
                )
            )
    for sock_id, raw_j in (spec.get("socketJewels") or {}).items():
        if isinstance(raw_j, str):
            uname = _parse_unique_name(raw_j)
            if uname:
                pieces.append(
                    BuildPiece(
                        kind="unique",
                        name=uname,
                        slot_or_index=f"Jewel {sock_id}",
                        detail={"location": "socketJewels", "socket_id": str(sock_id)},
                    )
                )

    # 2. Linked Support Gems on Main Skill & 4. Secondary Skill Groups
    skills = spec.get("skills") or []
    main_idx = max(0, int(spec.get("mainSocketGroup") or 1) - 1)
    if main_idx < len(skills):
        main_grp = skills[main_idx]
        gems = main_grp.get("gems") or []
        for g_idx, g in enumerate(gems):
            if g_idx == 0 or not isinstance(g, dict) or g.get("enabled") is False:
                continue
            gname = str(g.get("name") or "").strip()
            if not gname:
                continue
            if game_data is not None:
                gm = game_data.gems_by_name.get(gname)
                if gm is not None and not gm.is_support:
                    continue
            pieces.append(
                BuildPiece(
                    kind="support",
                    name=gname,
                    slot_or_index=f"group[{main_idx + 1}].gem[{g_idx}]",
                    detail={"group_index": main_idx, "gem_index": g_idx},
                )
            )

    for grp_idx, grp in enumerate(skills):
        if grp_idx == main_idx or not isinstance(grp, dict) or grp.get("enabled") is False:
            continue
        gems = [g for g in (grp.get("gems") or ()) if isinstance(g, dict) and g.get("enabled") is not False]
        if not gems:
            continue
        lead_name = str(gems[0].get("name") or grp.get("label") or "").strip()
        if not lead_name:
            continue
        pieces.append(
            BuildPiece(
                kind="secondary_skill",
                name=lead_name,
                slot_or_index=f"group[{grp_idx + 1}]",
                detail={"group_index": grp_idx},
            )
        )

    # 3. Allocated Keystones
    nodes_int = [int(n) for n in (spec.get("nodes") or ())]
    ks_seen: set[int] = set()
    ks_by_name_from_eval = {str(k).strip().lower(): str(k).strip() for k in (base_eval.stats.allocated_keystones or ())}
    if game_data is not None:
        for nid in nodes_int:
            nd = game_data.nodes.get(nid)
            if isinstance(nd, dict) and nd.get("isKeystone"):
                ks_name = str(nd.get("name") or nid)
                ks_seen.add(nid)
                pieces.append(
                    BuildPiece(
                        kind="keystone",
                        name=ks_name,
                        slot_or_index=f"node:{nid}",
                        detail={"node_id": nid},
                    )
                )
    # Fallback when GameData isn't loaded or keystone metadata is supplied via spec['keystoneNodes']
    spec_ks_map = spec.get("keystoneNodes") or {}
    if isinstance(spec_ks_map, dict):
        for nid_k, ks_name in spec_ks_map.items():
            nid = int(nid_k)
            if nid in nodes_int and nid not in ks_seen:
                ks_seen.add(nid)
                pieces.append(
                    BuildPiece(
                        kind="keystone",
                        name=str(ks_name),
                        slot_or_index=f"node:{nid}",
                        detail={"node_id": nid},
                    )
                )
    if not ks_seen and ks_by_name_from_eval and game_data is not None:
        for nid in nodes_int:
            nd = game_data.nodes.get(nid)
            if isinstance(nd, dict):
                nm = str(nd.get("name") or "").strip()
                if nm.lower() in ks_by_name_from_eval:
                    pieces.append(
                        BuildPiece(
                            kind="keystone",
                            name=nm,
                            slot_or_index=f"node:{nid}",
                            detail={"node_id": nid},
                        )
                    )

    return pieces


def ablate_build(
    worker: AblationWorker,
    build: BuildInput,
    game_data: GameData | None = None,
) -> dict[str, Any]:
    """Run fast drop-one ablations on one build using `evaluate_tree_fast`, `evaluate_skills_fast`, and `evaluate_spec`."""
    spec = build.spec
    base_eval = worker.evaluate_spec(spec)
    if not base_eval.ok:
        return {
            "build_id": build.build_id,
            "ascendancy": build.ascendancy,
            "main_skill": build.main_skill,
            "player_weight": build.player_weight,
            "ok": False,
            "error": base_eval.error or "baseline_eval_failed",
            "base_dps": 0.0,
            "base_ehp": 0.0,
            "ablations": [],
        }

    base_dps = _eval_dps(base_eval)
    base_ehp = _eval_ehp(base_eval)
    asc = build.ascendancy or base_eval.ascendancy_name
    main_sk = build.main_skill or base_eval.main_skill_name
    pieces = extract_build_pieces(spec, base_eval, game_data=game_data)

    ablations: list[PieceAblation] = []
    main_group = int(spec.get("mainSocketGroup") or 1)
    base_nodes = [int(n) for n in (spec.get("nodes") or ())]
    base_skills = spec.get("skills") or []

    # Group by evaluation path so fast in-place PoB state stays consistent and clean!
    keystone_pieces = [p for p in pieces if p.kind == "keystone"]
    skill_pieces = [p for p in pieces if p.kind in ("support", "secondary_skill")]
    unique_pieces = [p for p in pieces if p.kind == "unique"]

    # A) Keystones via evaluate_tree_fast (then restore baseline tree)
    tree_dirty = False
    for p in keystone_pieces:
        nid = int(p.detail["node_id"])
        ablated_nodes = [n for n in base_nodes if n != nid]
        method = "evaluate_tree_fast"
        try:
            ev = worker.evaluate_tree_fast(
                int(spec.get("classId") or 0),
                int(spec.get("ascendancyId") or 0),
                ablated_nodes,
                attribute_choices=spec.get("attributeChoices") or {},
                weapon_sets=spec.get("weaponSets"),
                active_weapon_set=spec.get("activeWeaponSet"),
            )
            tree_dirty = True
        except Exception:
            method = "evaluate_spec"
            alt = deepcopy(spec)
            alt["nodes"] = ablated_nodes
            ev = worker.evaluate_spec(alt)
        ab_dps, ab_ehp = _eval_dps(ev), _eval_ehp(ev)
        ablations.append(
            PieceAblation(
                build_id=build.build_id,
                ascendancy=asc,
                main_skill=main_sk,
                kind=p.kind,
                name=p.name,
                slot_or_index=p.slot_or_index,
                base_dps=base_dps,
                ablated_dps=ab_dps,
                base_ehp=base_ehp,
                ablated_ehp=ab_ehp,
                delta_dps_pct=_pct_contribution(base_dps, ab_dps),
                delta_ehp_pct=_pct_contribution(base_ehp, ab_ehp),
                method=method,
                ok=ev.ok,
                error=ev.error,
            )
        )
    if tree_dirty and skill_pieces:
        # Restore baseline tree before running fast skill swaps on the loaded build
        worker.evaluate_tree_fast(
            int(spec.get("classId") or 0),
            int(spec.get("ascendancyId") or 0),
            base_nodes,
            attribute_choices=spec.get("attributeChoices") or {},
            weapon_sets=spec.get("weaponSets"),
            active_weapon_set=spec.get("activeWeaponSet"),
        )

    # B) Main-skill supports & secondary skill groups via evaluate_skills_fast
    for p in skill_pieces:
        ablated_skills = deepcopy(base_skills)
        if p.kind == "support":
            gi = int(p.detail["group_index"])
            gemi = int(p.detail["gem_index"])
            ablated_skills[gi]["gems"] = [g for i, g in enumerate(ablated_skills[gi]["gems"]) if i != gemi]
        else:
            gi = int(p.detail["group_index"])
            ablated_skills[gi]["enabled"] = False
            for g in ablated_skills[gi].get("gems") or ():
                if isinstance(g, dict):
                    g["enabled"] = False
        method = "evaluate_skills_fast"
        try:
            ev = worker.evaluate_skills_fast(
                ablated_skills,
                main_socket_group=main_group,
                config=spec.get("config"),
            )
        except Exception:
            method = "evaluate_spec"
            alt = deepcopy(spec)
            alt["skills"] = ablated_skills
            ev = worker.evaluate_spec(alt)
        ab_dps, ab_ehp = _eval_dps(ev), _eval_ehp(ev)
        ablations.append(
            PieceAblation(
                build_id=build.build_id,
                ascendancy=asc,
                main_skill=main_sk,
                kind=p.kind,
                name=p.name,
                slot_or_index=p.slot_or_index,
                base_dps=base_dps,
                ablated_dps=ab_dps,
                base_ehp=base_ehp,
                ablated_ehp=ab_ehp,
                delta_dps_pct=_pct_contribution(base_dps, ab_dps),
                delta_ehp_pct=_pct_contribution(base_ehp, ab_ehp),
                method=method,
                ok=ev.ok,
                error=ev.error,
            )
        )

    # C) Equipped Uniques via evaluate_spec (full item reload)
    for p in unique_pieces:
        alt = deepcopy(spec)
        loc = p.detail.get("location")
        if loc == "items":
            drop_i = int(p.detail["item_index"])
            alt["items"] = [it for i, it in enumerate(alt.get("items") or ()) if i != drop_i]
        elif loc == "uniqueJewel":
            alt["uniqueJewel"] = ""
        elif loc == "socketJewels":
            sk = str(p.detail["socket_id"])
            if isinstance(alt.get("socketJewels"), dict):
                alt["socketJewels"].pop(sk, None)
        ev = worker.evaluate_spec(alt)
        ab_dps, ab_ehp = _eval_dps(ev), _eval_ehp(ev)
        ablations.append(
            PieceAblation(
                build_id=build.build_id,
                ascendancy=asc,
                main_skill=main_sk,
                kind=p.kind,
                name=p.name,
                slot_or_index=p.slot_or_index,
                base_dps=base_dps,
                ablated_dps=ab_dps,
                base_ehp=base_ehp,
                ablated_ehp=ab_ehp,
                delta_dps_pct=_pct_contribution(base_dps, ab_dps),
                delta_ehp_pct=_pct_contribution(base_ehp, ab_ehp),
                method="evaluate_spec",
                ok=ev.ok,
                error=ev.error,
            )
        )

    return {
        "build_id": build.build_id,
        "ascendancy": asc,
        "main_skill": main_sk,
        "player_weight": build.player_weight,
        "ok": True,
        "error": None,
        "base_dps": round(base_dps, 2),
        "base_ehp": round(base_ehp, 2),
        "ablations": [a.to_dict() for a in ablations],
    }


def match_piece_to_registry(
    piece_name: str,
    piece_kind: str,
    registry: InteractionRegistry,
) -> tuple[str, list[str]]:
    """Cross-reference a piece name against `verified_interactions.json`.

    Returns `(tag, matched_rule_ids)` where `tag` is one of:
      - `"unverified_hypothesis"`
      - `"verified"`
      - `"disproved"`
      - `"UNKNOWN (new gap!)"`
    """
    low = (piece_name or "").strip().lower()
    if not low:
        return "UNKNOWN (new gap!)", []

    exact_matches = []
    text_matches = []
    # Word-boundary regex for secondary text match when a unique/keystone/support is named in summary
    word_re = re.compile(r"(?<![a-z0-9])" + re.escape(low) + r"(?![a-z0-9])", re.IGNORECASE)

    for rule in registry.interactions:
        prod_tokens = {t.strip().lower() for t in rule.producer.tokens}
        cons_tokens = {t.strip().lower() for t in rule.consumer.tokens}
        if low in prod_tokens or low in cons_tokens:
            exact_matches.append(rule)
            continue
        # Only fall back to summary/id match for multi-char specific names (>= 5 chars)
        if len(low) >= 5 and (word_re.search(rule.summary) or low.replace(" ", "_").replace("'", "") in rule.id):
            text_matches.append(rule)

    matched = exact_matches if exact_matches else text_matches
    if not matched:
        return "UNKNOWN (new gap!)", []

    rule_ids = [r.id for r in matched]
    statuses = {r.status for r in matched}
    # If any matched rule is an unverified hypothesis (or credit-blocked), surface it first since
    # that directly explains why official evaluation gives zero credit.
    if "unverified_hypothesis" in statuses or any(r.status == "verified" and not r.is_verified for r in matched):
        return "unverified_hypothesis", rule_ids
    if "disproved" in statuses:
        return "disproved", rule_ids
    if "verified" in statuses:
        return "verified", rule_ids
    return "UNKNOWN (new gap!)", rule_ids


def _diagnostic_hint(piece_kind: str, piece_name: str, registry_tag: str) -> str:
    low = (piece_name or "").strip().lower()
    if registry_tag == "unverified_hypothesis":
        return "known_unverified_hypothesis (0 official credit by policy)"
    if registry_tag == "disproved":
        return "disproved_mechanic (blocked by registry)"
    if any(kw in low for kw in _CLEAR_UTILITY_KEYWORDS):
        return "likely_map_clear_or_utility_only"
    if piece_kind == "unique":
        return "possible_pob2_modcache_nil_or_unmodeled_unique_mechanic"
    if piece_kind == "keystone":
        return "possible_unparsed_keystone_or_situational_defense"
    if piece_kind == "support":
        return "possible_unmodeled_support_condition_or_clear_support"
    return "possible_unmodeled_combo_or_utility_skill"


def aggregate_anomalies(
    build_reports: list[dict[str, Any]],
    registry: InteractionRegistry,
    ninja_weights: NinjaWeights | None = None,
    *,
    dps_threshold: float = 0.5,
    ehp_threshold: float = 0.5,
) -> dict[str, Any]:
    """Aggregate drop-one ablations across builds and flag zero-gain anomalies."""
    weights = ninja_weights or NinjaWeights()
    buckets: dict[tuple[str, str], list[tuple[dict[str, Any], float]]] = {}
    for rep in build_reports:
        if not rep.get("ok"):
            continue
        bw = float(rep.get("player_weight") or 1.0)
        for ab in rep.get("ablations") or ():
            key = (str(ab["kind"]), str(ab["name"]))
            buckets.setdefault(key, []).append((ab, bw))

    all_pieces: list[dict[str, Any]] = []
    anomalies: list[dict[str, Any]] = []

    for (kind, name), obs_list in sorted(buckets.items()):
        dps_vals = [float(o["delta_dps_pct"]) for o, _ in obs_list]
        ehp_vals = [float(o["delta_ehp_pct"]) for o, _ in obs_list]
        zero_obs = [
            o
            for o, _ in obs_list
            if float(o["delta_dps_pct"]) <= dps_threshold and float(o["delta_ehp_pct"]) <= ehp_threshold
        ]
        mean_dps = sum(dps_vals) / len(dps_vals)
        mean_ehp = sum(ehp_vals) / len(ehp_vals)
        max_dps = max(dps_vals)
        max_ehp = max(ehp_vals)
        cohort_weight = sum(w for _, w in obs_list)
        direct_chars = weights.direct_piece_chars(name)
        weighted_chars = round(max(cohort_weight, direct_chars), 1)
        direct_pct = weights.direct_piece_pct(name)

        reg_tag, rule_ids = match_piece_to_registry(name, kind, registry)
        is_anomaly = bool(
            len(zero_obs) > 0 and mean_dps <= dps_threshold and mean_ehp <= ehp_threshold
        )

        row = {
            "kind": kind,
            "name": name,
            "occurrences": len(obs_list),
            "zero_effect_count": len(zero_obs),
            "zero_effect_rate": round(len(zero_obs) / len(obs_list), 4),
            "mean_delta_dps_pct": round(mean_dps, 4),
            "max_delta_dps_pct": round(max_dps, 4),
            "mean_delta_ehp_pct": round(mean_ehp, 4),
            "max_delta_ehp_pct": round(max_ehp, 4),
            "weighted_player_chars": weighted_chars,
            "ninja_adoption_pct": direct_pct,
            "registry_status": reg_tag,
            "matched_rule_ids": rule_ids,
            "is_anomaly": is_anomaly,
            "diagnostic_hint": _diagnostic_hint(kind, name, reg_tag) if is_anomaly else "measured_positive_impact",
            "sample_builds": sorted({str(o["build_id"]) for o in zero_obs})[:8],
        }
        all_pieces.append(row)
        if is_anomaly:
            anomalies.append(row)

    # Sort anomalies: highest player weight & occurrences first, surfacing UNKNOWN gaps at equal weight
    anomalies.sort(
        key=lambda r: (
            -float(r["weighted_player_chars"]),
            -int(r["zero_effect_count"]),
            0 if r["registry_status"] == "UNKNOWN (new gap!)" else 1,
            r["kind"],
            r["name"],
        )
    )
    all_pieces.sort(
        key=lambda r: (
            0 if r["is_anomaly"] else 1,
            -float(r["weighted_player_chars"]),
            -int(r["occurrences"]),
            r["name"],
        )
    )

    tag_counts: dict[str, int] = {}
    for a in anomalies:
        t = str(a["registry_status"])
        tag_counts[t] = tag_counts.get(t, 0) + 1

    return {
        "tool": "player_anomaly_radar",
        "game_patch": registry.game_patch,
        "thresholds": {
            "dps_pct": dps_threshold,
            "ehp_pct": ehp_threshold,
        },
        "summary": {
            "builds_total": len(build_reports),
            "builds_ok": sum(1 for r in build_reports if r.get("ok")),
            "builds_failed": sum(1 for r in build_reports if not r.get("ok")),
            "distinct_pieces_tested": len(all_pieces),
            "anomalies_flagged": len(anomalies),
            "anomalies_by_registry_status": tag_counts,
        },
        "anomalies": anomalies,
        "all_pieces": all_pieces,
        "builds": build_reports,
    }


def render_markdown(report: dict[str, Any]) -> str:
    """Render a concise Markdown report for Radar #1."""
    s = report["summary"]
    th = report["thresholds"]
    lines = [
        "# Radar #1 — Player vs. Engine Drop-One Anomaly Report",
        "",
        f"- **Game Patch:** `{report.get('game_patch', 'unknown')}`",
        f"- **Builds Evaluated:** {s['builds_ok']} ok / {s['builds_total']} total ({s['builds_failed']} failed)",
        f"- **Distinct Pieces Ablated:** {s['distinct_pieces_tested']}",
        f"- **Anomalies Flagged (`<= {th['dps_pct']}%` DPS AND `<= {th['ehp_pct']}%` EHP):** **{s['anomalies_flagged']}**",
        f"- **By Registry Tag:** `{json.dumps(s['anomalies_by_registry_status'], sort_keys=True)}`",
        "",
        "## Flagged Anomalies",
        "",
    ]
    anomalies = report.get("anomalies") or []
    if not anomalies:
        lines.append("_No zero-gain anomalies detected across the evaluated builds._")
    else:
        lines.extend(
            [
                "| Kind | Piece | Builds (Zero/Tot) | Weighted Chars | Mean DPS% | Mean EHP% | Registry Tag | Rule IDs | Diagnostic Hint |",
                "|---|---|---:|---:|---:|---:|---|---|---|",
            ]
        )
        for a in anomalies:
            rules_str = ", ".join(a["matched_rule_ids"][:3]) if a["matched_rule_ids"] else "—"
            lines.append(
                f"| `{a['kind']}` | **{a['name']}** | {a['zero_effect_count']}/{a['occurrences']} "
                f"| {a['weighted_player_chars']:.1f} | {a['mean_delta_dps_pct']:+.2f}% "
                f"| {a['mean_delta_ehp_pct']:+.2f}% | `{a['registry_status']}` | `{rules_str}` "
                f"| {a['diagnostic_hint']} |"
            )

    lines.extend(["", "## Per-Build Baseline Summary", ""])
    lines.append("| Build ID | Ascendancy | Main Skill | Status | Base DPS | Base EHP | Pieces Ablated |")
    lines.append("|---|---|---|---|---:|---:|---:|")
    for b in report.get("builds") or ():
        st = "OK" if b.get("ok") else f"ERR: {b.get('error')}"
        lines.append(
            f"| `{b['build_id']}` | {b.get('ascendancy') or '—'} | {b.get('main_skill') or '—'} "
            f"| {st} | {b.get('base_dps', 0.0):,.0f} | {b.get('base_ehp', 0.0):,.0f} "
            f"| {len(b.get('ablations') or ())} |"
        )
    lines.append("")
    return "\n".join(lines)


def run_radar(
    *,
    entries_path: Path | None = None,
    pob_dir: Path | None = None,
    ninja_csv: Path | None = None,
    cache_dir: Path = CACHE_DIR,
    interactions_path: Path = DEFAULT_INTERACTIONS_PATH,
    dps_threshold: float = 0.5,
    ehp_threshold: float = 0.5,
    limit: int | None = None,
    worker: AblationWorker | None = None,
    game_data: GameData | None = None,
) -> dict[str, Any]:
    """Run Radar #1 end-to-end and return the structured report dictionary."""
    registry = load_verified_interactions(interactions_path)
    ninja_weights = load_ninja_weights(ninja_csv)
    gd = game_data
    if gd is None and (cache_dir / "gems.json").is_file() and (cache_dir / "tree.json").is_file():
        gd = load_game_data(cache_dir, auto_extract=False)

    builds = load_builds(
        entries_path=entries_path,
        pob_dir=pob_dir,
        game_data=gd,
        ninja_weights=ninja_weights,
        limit=limit,
    )

    build_reports: list[dict[str, Any]] = []
    if worker is not None:
        for b in builds:
            build_reports.append(ablate_build(worker, b, game_data=gd))
    else:
        with closing(PoBWorker()) as live_worker:
            for b in builds:
                build_reports.append(ablate_build(live_worker, b, game_data=gd))

    return aggregate_anomalies(
        build_reports,
        registry,
        ninja_weights,
        dps_threshold=dps_threshold,
        ehp_threshold=ehp_threshold,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--entries", type=Path, default=None, help="JSONL of archived/imported specs or archive JSON.")
    ap.add_argument("--pob-dir", type=Path, default=None, help="Directory of PoB XML, share code, or {url,code} JSON files.")
    ap.add_argument("--ninja-csv", type=Path, default=None, help="Optional poe.ninja CSV to weight anomalies by player adoption.")
    ap.add_argument("--cache", type=Path, default=CACHE_DIR, help="PoB2 extracted cache directory (default: data/cache).")
    ap.add_argument("--interactions", type=Path, default=DEFAULT_INTERACTIONS_PATH, help="Path to verified_interactions.json.")
    ap.add_argument("--dps-threshold", type=float, default=0.5, help="Max DPS gain %% to flag as zero-effect (default: 0.5).")
    ap.add_argument("--ehp-threshold", type=float, default=0.5, help="Max EHP gain %% to flag as zero-effect (default: 0.5).")
    ap.add_argument("--limit", type=int, default=None, help="Process at most N builds for fast spot checks.")
    ap.add_argument("--json-out", type=Path, default=None, help="Write structured JSON report to this path.")
    ap.add_argument("--md-out", type=Path, default=None, help="Write Markdown report to this path.")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_arg_parser()
    args = ap.parse_args(argv)
    if args.entries is None and args.pob_dir is None:
        ap.error("Provide at least one of --entries or --pob-dir.")

    report = run_radar(
        entries_path=args.entries,
        pob_dir=args.pob_dir,
        ninja_csv=args.ninja_csv,
        cache_dir=args.cache,
        interactions_path=args.interactions,
        dps_threshold=args.dps_threshold,
        ehp_threshold=args.ehp_threshold,
        limit=args.limit,
    )

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    md_text = render_markdown(report)
    if args.md_out is not None:
        args.md_out.parent.mkdir(parents=True, exist_ok=True)
        args.md_out.write_text(md_text, encoding="utf-8")

    s = report["summary"]
    print(
        f"[player_anomaly_radar] builds={s['builds_ok']}/{s['builds_total']} "
        f"pieces={s['distinct_pieces_tested']} anomalies={s['anomalies_flagged']} "
        f"tags={s['anomalies_by_registry_status']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
