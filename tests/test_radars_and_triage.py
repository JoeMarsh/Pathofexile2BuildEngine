"""Fast deterministic unit & CLI smoke tests for offline patch-day radars & triage tools:
  - scripts/player_anomaly_radar.py (Radar #1)
  - scripts/pob_mod_audit.py (Radar #4)
  - scripts/patch_triage.py (#9 / Radar #2 & #3)
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import patch_triage
import player_anomaly_radar
import pob_mod_audit
from poe2_engine.mechanic_primitives import DEFAULT_INTERACTIONS_PATH
from poe2_engine.pob_runtime import BuildStats, EvaluationResult
from poe2_engine.pob_xml import encode_pob_code


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_eval(
    *,
    dps: float,
    ehp: float,
    ascendancy: str = "Acolyte of Chayula",
    main_skill: str = "Blade Vortex",
    keystones: list[str] | None = None,
    ok: bool = True,
) -> EvaluationResult:
    stats = BuildStats.from_dict(
        {
            "effectiveDPS": dps,
            "totalDPS": dps,
            "combinedDPS": dps,
            "fullDPS": dps,
            "totalEHP": ehp,
            "allocatedKeystones": list(keystones or ()),
        }
    )
    return EvaluationResult(
        ok=ok,
        character_level=95,
        class_name="Monk",
        ascendancy_name=ascendancy,
        main_skill_name=main_skill,
        used_passives=90,
        used_ascendancy=8,
        stats=stats,
    )


def _write_fixture_interactions(path: Path) -> Path:
    doc = {
        "schema_version": 1,
        "game_patch": "poe2_1.0",
        "interactions": [
            {
                "id": "blazing_vortex_copies",
                "status": "unverified_hypothesis",
                "producer": {"kind": "skill", "name": "Blazing Vortex", "primitive": "spawns_object"},
                "consumer": {"kind": "skill", "name": "Gas Arrow", "primitive": "projectile"},
                "summary": "Blazing Vortex copies projectile hits or gas explosions.",
                "pricing_constraints": {"interaction_mode": "chain_burst"},
                "evidence": {"patch": "poe2_1.0", "stat_ids": []},
                "verification_questions": ["Does one arrow into Blazing Vortex hit the boss twice?"],
                "coverage": {"priority": 1, "systems": {}},
            },
            {
                "id": "coupled_rule_a",
                "status": "unverified_hypothesis",
                "producer": {"kind": "skill", "name": "Living Bomb", "primitive": "spawns_remnant"},
                "consumer": {"kind": "skill", "name": "Comet", "primitive": "consumes_infusion"},
                "summary": "Coupled prerequisite A.",
                "pricing_constraints": {"interaction_mode": "remnant_pickup"},
                "evidence": {"patch": "poe2_1.0", "stat_ids": []},
                "verification_questions": ["Does Living Bomb drop a remnant on single-target boss hit?"],
                "coverage": {"priority": 1, "systems": {}},
            },
            {
                "id": "coupled_rule_b",
                "status": "unverified_hypothesis",
                "producer": {"kind": "skill", "name": "Comet", "primitive": "consumes_infusion"},
                "consumer": {"kind": "skill", "name": "Comet", "primitive": "spell_payoff"},
                "summary": "Coupled prerequisite B requiring A.",
                "pricing_constraints": {"interaction_mode": "remnant_pickup"},
                "evidence": {"patch": "poe2_1.0", "stat_ids": []},
                "verification_questions": ["Does Comet immediately consume the dropped Fire Infusion?"],
                "coverage": {"priority": 1, "systems": {}},
            },
            {
                "id": "mirage_archer_uptime_credit",
                "status": "unverified_hypothesis",
                "producer": {"kind": "skill", "name": "Projected Mirage", "primitive": "summons_proxy"},
                "consumer": {"kind": "tag", "name": "bow", "primitive": "attack"},
                "summary": "Mirage Archer uptime credit on bosses.",
                "pricing_constraints": {"interaction_mode": "conditional_buff"},
                "evidence": {"patch": "poe2_1.0", "stat_ids": []},
                "verification_questions": ["What fraction of a boss fight is Projected Mirage actively firing?"],
                "coverage": {"priority": 2, "systems": {}},
            },
            {
                "id": "ghost_dance_shroud_recovery",
                "status": "unverified_hypothesis",
                "producer": {"kind": "skill", "name": "Ghost Dance", "primitive": "shroud_recovery"},
                "consumer": {"kind": "tag", "name": "evasion", "primitive": "defense"},
                "summary": "Ghost Dance shroud recovery at boss start.",
                "pricing_constraints": {"interaction_mode": "conditional_state"},
                "evidence": {"patch": "poe2_1.0", "stat_ids": []},
                "verification_questions": ["Do you enter a pinnacle arena with 3 Ghost Shrouds?"],
                "coverage": {"priority": 2, "systems": {}},
            },
            {
                "id": "shard_scavenger_reload_lift",
                "status": "unverified_hypothesis",
                "producer": {"kind": "skill", "name": "Shard Scavenger", "primitive": "reload_skip"},
                "consumer": {"kind": "tag", "name": "crossbow", "primitive": "attack"},
                "summary": "Shard Scavenger reload lift.",
                "pricing_constraints": {"interaction_mode": "conditional_buff"},
                "evidence": {"patch": "poe2_1.0", "stat_ids": []},
                "verification_questions": ["Does Shard Scavenger reliably skip crossbow reload on boss?"],
                "coverage": {"priority": 3, "systems": {}},
            },
            {
                "id": "verified_resonance_rule",
                "status": "verified",
                "producer": {"kind": "skill", "name": "Resonance", "primitive": "charge_swap"},
                "consumer": {"kind": "tag", "name": "charge", "primitive": "charge"},
                "summary": "Verified keystone rule for testing tag resolution.",
                "pricing_constraints": {"interaction_mode": "conditional_state"},
                "evidence": {
                    "source": "PoE2 1.0 client passive tree",
                    "patch": "poe2_1.0",
                    "validation": "Confirmed on 1.0 client passive description and Preview.",
                    "stat_ids": ["resonance_charge_swap"],
                },
                "verification_questions": [],
                "coverage": {"priority": 2, "next": "Check charge generation.", "systems": {}},
            },
            {
                "id": "item_granted_main_skill",
                "status": "unverified_hypothesis",
                "producer": {"kind": "unique", "name": "Benevolence", "primitive": "grants_skill"},
                "consumer": {"kind": "skill", "name": "Tear Through Reality", "primitive": "item_skill"},
                "summary": "Generic fallback hypothesis for item-granted main skills.",
                "pricing_constraints": {"interaction_mode": "conditional_state"},
                "evidence": {"patch": "poe2_1.0", "stat_ids": []},
                "verification_questions": ["Does the item-granted skill scale with supports at expected level?"],
                "coverage": {"priority": 2, "systems": {}},
            },
            {
                "id": "disproved_flame_link",
                "status": "disproved",
                "producer": {"kind": "unique", "name": "Fake Broken Ring", "primitive": "on_kill"},
                "consumer": {"kind": "skill", "name": "Blade Vortex", "primitive": "hit"},
                "summary": "Disproved unique interaction.",
                "pricing_constraints": {"interaction_mode": "on_kill"},
                "evidence": {"patch": "poe2_1.0", "stat_ids": []},
                "verification_questions": [],
                "coverage": {"priority": 3, "systems": {}},
            },
        ],
    }
    path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1. Radar #1: scripts/player_anomaly_radar.py Tests
# ---------------------------------------------------------------------------


class _FakeAblationWorker:
    """Fast deterministic worker simulating exact DPS/EHP contributions of equipped/allocated pieces."""

    def __init__(self) -> None:
        self._current_spec: dict[str, Any] = {}
        self.calls: list[str] = []

    def _compute(self, spec: dict[str, Any]) -> EvaluationResult:
        base_dps = 100_000.0
        base_ehp = 50_000.0

        item_names = set()
        for it in spec.get("items") or ():
            lines = [ln.strip() for ln in str(it.get("raw") or "").splitlines() if ln.strip()]
            if len(lines) >= 2 and lines[0].lower() == "rarity: unique":
                item_names.add(lines[1])

        # High-impact unique gives +25% DPS; zero-gain uniques give 0%
        if "Astramentis" in item_names:
            base_dps *= 1.25
        # Winter's Bite and Fake Broken Ring intentionally yield 0% in engine!

        # Main skill supports & secondary groups
        skills = spec.get("skills") or []
        main_idx = max(0, int(spec.get("mainSocketGroup") or 1) - 1)
        main_supports = set()
        if main_idx < len(skills):
            for g in (skills[main_idx].get("gems") or ())[1:]:
                if g.get("enabled", True):
                    main_supports.add(g.get("name"))
        if "Elemental Armament II" in main_supports:
            base_dps *= 1.30
        # Burgeon II intentionally gives 0% DPS & 0% EHP!

        sec_skills = set()
        for i, grp in enumerate(skills):
            if i != main_idx and grp.get("enabled", True):
                gems = [g for g in (grp.get("gems") or ()) if g.get("enabled", True)]
                if gems:
                    sec_skills.add(gems[0].get("name"))
        if "Elemental Weakness" in sec_skills:
            base_dps *= 1.20
        # Blazing Vortex intentionally gives 0% DPS & 0% EHP!

        nodes = set(int(n) for n in (spec.get("nodes") or ()))
        # Node 1001 = Chaos Inoculation (+40% EHP); Node 1002 = Resonance (0% DPS & 0% EHP)
        if 1001 in nodes:
            base_ehp *= 1.40

        asc = str(spec.get("ascendancyName") or "Acolyte of Chayula")
        main_sk = skills[main_idx]["gems"][0]["name"] if (main_idx < len(skills) and skills[main_idx].get("gems")) else ""
        return _make_eval(dps=base_dps, ehp=base_ehp, ascendancy=asc, main_skill=main_sk)

    def evaluate_spec(self, spec: dict[str, Any], **kwargs: Any) -> EvaluationResult:
        self.calls.append("evaluate_spec")
        self._current_spec = json.loads(json.dumps(spec))
        return self._compute(self._current_spec)

    def evaluate_skills_fast(
        self,
        skills: list[dict[str, Any]],
        main_socket_group: int = 1,
        config: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> EvaluationResult:
        self.calls.append("evaluate_skills_fast")
        self._current_spec["skills"] = json.loads(json.dumps(skills))
        self._current_spec["mainSocketGroup"] = main_socket_group
        return self._compute(self._current_spec)

    def evaluate_tree_fast(
        self,
        class_id: int,
        ascendancy_id: int,
        nodes: list[int],
        attribute_choices: dict[str, int] | None = None,
        weapon_sets: dict[str, int] | None = None,
        active_weapon_set: int | None = None,
        **kwargs: Any,
    ) -> EvaluationResult:
        self.calls.append("evaluate_tree_fast")
        self._current_spec["nodes"] = list(nodes)
        return self._compute(self._current_spec)


def _sample_spec(build_id: str, ascendancy: str = "Acolyte of Chayula", main_skill: str = "Blade Vortex") -> dict[str, Any]:
    return {
        "id": build_id,
        "ascendancy": ascendancy,
        "main_skill": main_skill,
        "spec": {
            "level": 95,
            "classId": 5,
            "ascendancyId": 1,
            "ascendancyName": ascendancy,
            "nodes": [1001, 1002],
            "keystoneNodes": {"1001": "Chaos Inoculation", "1002": "Resonance"},
            "attributeChoices": {},
            "items": [
                {"slot": "Weapon 1", "raw": "Rarity: UNIQUE\nWinter's Bite\nKris\nHits with this Weapon Impale Frozen Enemies 5 times"},
                {"slot": "Amulet", "raw": "Rarity: UNIQUE\nAstramentis\nStellar Amulet\n+100 to all Attributes"},
                {"slot": "Ring 1", "raw": "Rarity: UNIQUE\nFake Broken Ring\nIron Ring\nPlaceholder disproved line"},
            ],
            "skills": [
                {
                    "label": "Main Skill",
                    "enabled": True,
                    "gems": [
                        {"name": main_skill, "level": 20, "enabled": True},
                        {"name": "Elemental Armament II", "level": 20, "enabled": True},
                        {"name": "Burgeon II", "level": 20, "enabled": True},
                    ],
                },
                {
                    "label": "Curse",
                    "enabled": True,
                    "gems": [{"name": "Elemental Weakness", "level": 20, "enabled": True}],
                },
                {
                    "label": "Vortex",
                    "enabled": True,
                    "gems": [{"name": "Blazing Vortex", "level": 20, "enabled": True}],
                },
            ],
            "mainSocketGroup": 1,
            "activeWeaponSet": 1,
            "config": {},
        },
    }


def test_player_anomaly_radar_flags_zero_gain_and_tags_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    interactions_path = _write_fixture_interactions(tmp_path / "verified_interactions.json")
    entries_path = tmp_path / "entries.jsonl"
    entries_path.write_text(
        json.dumps(_sample_spec("build_1", "Acolyte of Chayula", "Blade Vortex"))
        + "\n"
        + json.dumps(_sample_spec("build_2", "Infiltrator", "Gas Arrow"))
        + "\n",
        encoding="utf-8",
    )

    # Also test --pob-dir with an encoded share code
    pob_dir = tmp_path / "pobs"
    pob_dir.mkdir()
    sample_xml = """<?xml version="1.0" encoding="UTF-8"?>
<PathOfBuilding2>
  <Build ascendClassName="Infiltrator" level="95" mainSocketGroup="1"/>
  <Tree activeSpec="1"><Spec classId="4" ascendClassId="2" nodes="1001"/></Tree>
  <Items activeItemSet="1">
    <Item id="1">Rarity: UNIQUE
Winter's Bite
Kris
Hits with this Weapon Impale Frozen Enemies 5 times</Item>
    <ItemSet id="1"><Slot name="Weapon 1" itemId="1"/></ItemSet>
  </Items>
  <Skills activeSkillSet="1">
    <SkillSet id="1">
      <Skill enabled="true">
        <Gem nameSpec="Gas Arrow" level="20" enabled="true"/>
        <Gem nameSpec="Burgeon II" level="20" enabled="true"/>
      </Skill>
    </SkillSet>
  </Skills>
</PathOfBuilding2>"""
    (pob_dir / "player_share.txt").write_text(encode_pob_code(sample_xml), encoding="utf-8")

    # Weighted ninja CSV
    ninja_csv = tmp_path / "ninja.csv"
    ninja_csv.write_text(
        "ascendancy,main_skill,characters,share_pct,co_skills,linked_gems\n"
        'Acolyte of Chayula,Blade Vortex,3498,2.82,"Blazing Vortex 64%","Burgeon II 88%, Elemental Armament II 95%"\n'
        'Infiltrator,Gas Arrow,6645,5.36,"Blazing Vortex 98%","Elemental Armament II 99%"\n',
        encoding="utf-8",
    )

    fake_worker = _FakeAblationWorker()
    report = player_anomaly_radar.run_radar(
        entries_path=entries_path,
        pob_dir=pob_dir,
        ninja_csv=ninja_csv,
        cache_dir=tmp_path,  # no cache files -> uses standalone spec/XML paths cleanly
        interactions_path=interactions_path,
        worker=fake_worker,
    )

    assert report["summary"]["builds_total"] == 3
    assert report["summary"]["builds_ok"] == 3
    assert "evaluate_skills_fast" in fake_worker.calls
    assert "evaluate_tree_fast" in fake_worker.calls

    anomalies_by_name = {a["name"]: a for a in report["anomalies"]}
    # Zero-gain items MUST be flagged
    assert "Winter's Bite" in anomalies_by_name
    assert "Burgeon II" in anomalies_by_name
    assert "Blazing Vortex" in anomalies_by_name
    assert "Resonance" in anomalies_by_name
    assert "Fake Broken Ring" in anomalies_by_name

    # High-impact items MUST NOT be flagged
    assert "Astramentis" not in anomalies_by_name
    assert "Elemental Armament II" not in anomalies_by_name
    assert "Chaos Inoculation" not in anomalies_by_name
    assert "Elemental Weakness" not in anomalies_by_name

    # Verify exact registry tag mapping
    assert anomalies_by_name["Winter's Bite"]["registry_status"] == "UNKNOWN (new gap!)"
    assert anomalies_by_name["Burgeon II"]["registry_status"] == "UNKNOWN (new gap!)"
    assert anomalies_by_name["Blazing Vortex"]["registry_status"] == "unverified_hypothesis"
    assert "blazing_vortex_copies" in anomalies_by_name["Blazing Vortex"]["matched_rule_ids"]
    assert anomalies_by_name["Resonance"]["registry_status"] == "verified"
    assert anomalies_by_name["Fake Broken Ring"]["registry_status"] == "disproved"

    # Verify CLI --limit, --json-out, --md-out
    json_out = tmp_path / "radar1.json"
    md_out = tmp_path / "radar1.md"
    monkeypatch.setattr(player_anomaly_radar, "PoBWorker", lambda *a, **kw: _FakeAblationWorker())
    # Add close() on fake worker for closing() context manager
    _FakeAblationWorker.close = lambda self: None  # type: ignore[attr-defined]
    rc = player_anomaly_radar.main(
        [
            "--entries",
            str(entries_path),
            "--ninja-csv",
            str(ninja_csv),
            "--cache",
            str(tmp_path),
            "--interactions",
            str(interactions_path),
            "--limit",
            "1",
            "--json-out",
            str(json_out),
            "--md-out",
            str(md_out),
        ]
    )
    assert rc == 0
    written = json.loads(json_out.read_text(encoding="utf-8"))
    assert written["summary"]["builds_total"] == 1
    md_txt = md_out.read_text(encoding="utf-8")
    assert "Radar #1" in md_txt
    assert "Winter's Bite" in md_txt
    assert "UNKNOWN (new gap!)" in md_txt


# ---------------------------------------------------------------------------
# 2. Radar #4: scripts/pob_mod_audit.py Tests
# ---------------------------------------------------------------------------


def _build_fixture_sqlite(db_path: Path) -> Path:
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE records (source TEXT, rid INTEGER, label TEXT, data TEXT);
        CREATE TABLE effect_levels (effect INTEGER, level INTEGER, rid INTEGER);
        CREATE TABLE skill_types (active_skill INTEGER, type_id TEXT);
        CREATE TABLE stats (rid INTEGER, name TEXT, main INTEGER, off INTEGER);
        CREATE TABLE facts (owner TEXT, owner_id INTEGER, source TEXT, rid INTEGER, level INTEGER, kind TEXT, stat INTEGER, low REAL, high REAL);
        """
    )
    # Present in PoB: Lightning Arrow
    conn.execute("INSERT INTO records VALUES ('BaseItemTypes', 1, 'Lightning Arrow', ?)", (json.dumps({"Id": "Metadata/Items/Gems/SkillGemLightningArrow"}),))
    conn.execute("INSERT INTO records VALUES ('ActiveSkills', 1, 'Lightning Arrow', ?)", (json.dumps({"Id": "lightning_arrow", "DisplayedName": "Lightning Arrow"}),))
    conn.execute("INSERT INTO records VALUES ('GrantedEffects', 1, 'LightningArrowPlayer', ?)", (json.dumps({"Id": "LightningArrowPlayer", "IsSupport": 0, "ActiveSkill": 1, "CastTime": 500, "StatSet": 1}),))
    conn.execute("INSERT INTO records VALUES ('GemEffects', 1, 'LightningArrow', ?)", (json.dumps({"GrantedEffect": 1, "AdditionalGrantedEffects": []}),))
    conn.execute("INSERT INTO records VALUES ('SkillGems', 1, 'Lightning Arrow', ?)", (json.dumps({"BaseItemType": 1, "GemEffects": [1]}),))
    conn.execute("INSERT INTO effect_levels VALUES (1, 20, 100)")

    # Missing in PoB: Toxic Residue (new 1.0.1 support)
    conn.execute("INSERT INTO records VALUES ('BaseItemTypes', 2, 'Toxic Residue', ?)", (json.dumps({"Id": "Metadata/Items/Gems/SupportGemToxicResidue"}),))
    conn.execute("INSERT INTO records VALUES ('GrantedEffects', 2, 'SupportToxicResiduePlayer', ?)", (json.dumps({"Id": "SupportToxicResiduePlayer", "IsSupport": 1, "ActiveSkill": None, "CastTime": 0, "StatSet": 2}),))
    conn.execute("INSERT INTO records VALUES ('GemEffects', 2, 'ToxicResidue', ?)", (json.dumps({"GrantedEffect": 2, "AdditionalGrantedEffects": []}),))
    conn.execute("INSERT INTO records VALUES ('SkillGems', 2, 'Toxic Residue', ?)", (json.dumps({"BaseItemType": 2, "GemEffects": [2]}),))
    conn.execute("INSERT INTO effect_levels VALUES (2, 1, 101)")

    # Placeholder that MUST be ignored: Coming Soon / DoLiterallyNothingPlayer
    conn.execute("INSERT INTO records VALUES ('BaseItemTypes', 3, 'Coming Soon', ?)", (json.dumps({"Id": "Metadata/Items/Gems/Unknown1"}),))
    conn.execute("INSERT INTO records VALUES ('GrantedEffects', 3, 'DoLiterallyNothingPlayer', ?)", (json.dumps({"Id": "DoLiterallyNothingPlayer", "IsSupport": 0}),))
    conn.execute("INSERT INTO records VALUES ('GemEffects', 3, 'Unknown1', ?)", (json.dumps({"GrantedEffect": 3}),))
    conn.execute("INSERT INTO records VALUES ('SkillGems', 3, 'Coming Soon', ?)", (json.dumps({"BaseItemType": 3, "GemEffects": [3]}),))

    # Skill-granting support present in PoB & SQLite (unregistered in verified_interactions.json!)
    conn.execute("INSERT INTO records VALUES ('ActiveSkillType', 1, 'Attack', ?)", (json.dumps({"Id": "Attack"}),))
    conn.execute("INSERT INTO records VALUES ('BaseItemTypes', 4, 'Novel Trigger Support', ?)", (json.dumps({"Id": "Metadata/Items/Gems/SupportGemNovelTrigger"}),))
    conn.execute(
        "INSERT INTO records VALUES ('GrantedEffects', 4, 'SupportNovelTriggerPlayer', ?)",
        (
            json.dumps(
                {
                    "Id": "SupportNovelTriggerPlayer",
                    "IsSupport": 1,
                    "CastTime": 0,
                    "AllowedActiveSkillTypes": [1],
                    "ExcludedActiveSkillTypes": [],
                    "AddedActiveSkillTypes": [],
                }
            ),
        ),
    )
    conn.execute("INSERT INTO records VALUES ('ActiveSkills', 5, 'Novel Burst', ?)", (json.dumps({"Id": "novel_burst", "DisplayedName": "Novel Burst"}),))
    conn.execute("INSERT INTO records VALUES ('GrantedEffects', 5, 'TriggeredNovelBurstPlayer', ?)", (json.dumps({"Id": "TriggeredNovelBurstPlayer", "IsSupport": 0, "ActiveSkill": 5, "CastTime": 700, "StatSet": 5}),))
    conn.execute("INSERT INTO records VALUES ('GemEffects', 4, 'NovelTrigger', ?)", (json.dumps({"GrantedEffect": 4, "AdditionalGrantedEffects": [5]}),))
    conn.execute("INSERT INTO records VALUES ('SkillGems', 4, 'Novel Trigger Support', ?)", (json.dumps({"BaseItemType": 4, "GemEffects": [4]}),))
    conn.execute("INSERT INTO effect_levels VALUES (4, 1, 102)")
    conn.execute("INSERT INTO effect_levels VALUES (5, 20, 103)")

    conn.commit()
    conn.close()
    return db_path


def _build_fixture_cache_and_pob(tmp_path: Path) -> tuple[Path, Path]:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()

    gems_doc = {
        "skillTypes": {"Attack": 1, "Projectile": 2, "Spell": 3},
        "active": [
            {
                "id": "LightningArrow",
                "name": "Lightning Arrow",
                "grantedEffectId": "LightningArrowPlayer",
                "gameId": "Metadata/Items/Gems/SkillGemLightningArrow",
                "tags": ["attack", "projectile", "lightning"],
                "castTime": 0.5,
                "tier": 1,
                "fromItem": False,
                "isSupport": False,
                "skillTypes": [1, 2],
            },
            {
                "id": "RemovedLegacy",
                "name": "Removed Legacy Skill",
                "grantedEffectId": "RemovedLegacyPlayer",
                "gameId": "Metadata/Items/Gems/SkillGemRemovedLegacy",
                "tags": ["spell"],
                "castTime": 0.8,
                "tier": 1,
                "fromItem": False,
                "isSupport": False,
                "skillTypes": [3],
            },
            {
                "id": "NovelBurst",
                "name": "Novel Burst",
                "grantedEffectId": "TriggeredNovelBurstPlayer",
                "tags": ["spell"],
                "castTime": 0.7,
                "tier": 0,
                "fromItem": True,
                "isSupport": False,
                "skillTypes": [3],
            },
            {
                "id": "SolarBeam",
                "name": "Solar Beam",
                "grantedEffectId": "SolarBeamItemPlayer",
                "tags": ["spell", "fire"],
                "castTime": 0.9,
                "tier": 0,
                "fromItem": True,
                "isSupport": False,
                "skillTypes": [3],
            },
        ],
        "support": [
            {
                "id": "NovelTriggerSupport",
                "name": "Novel Trigger Support",
                "grantedEffectId": "SupportNovelTriggerPlayer",
                "gameId": "Metadata/Items/Gems/SupportGemNovelTrigger",
                "tags": ["support"],
                "tier": 2,
                "isSupport": True,
                "description": "Triggers Novel Burst on Hit.",
                "requireSkillTypes": [1],
                "excludeSkillTypes": [],
                "addSkillTypes": [],
                "extraEffects": [],
            }
        ],
    }
    (cache_dir / "gems.json").write_text(json.dumps(gems_doc), encoding="utf-8")

    uniques_doc = {
        "uniques": [
            {
                "name": "Winter's Bite",
                "base": "Kris",
                "category": "dagger",
                "raw": "Winter's Bite\nKris\nImplicits: 0\nHits with this Weapon Impale Frozen Enemies 5 times\n+(20-40) to maximum Life\n+50% increased Magnitude of Ignite inflicted with this weapon\n",
            },
            {
                "name": "Sunbinder Staff",
                "base": "Pyrophyte Staff",
                "category": "staff",
                "raw": "Sunbinder Staff\nPyrophyte Staff\nImplicits: 0\nGrants Skill: Level 18 Solar Beam\n100% of Cold Damage Converted to Fire Damage\n",
            },
        ]
    }
    (cache_dir / "uniques.json").write_text(json.dumps(uniques_doc), encoding="utf-8")

    tree_doc = {
        "treeVersion": "1_0",
        "classes": [
            {"id": 2, "name": "Ranger", "startNodeId": 1, "ascendancies": [{"id": 1, "name": "Deadeye", "startNodeId": 2}]}
        ],
        "nodes": {
            "1": {"id": 1, "name": "Ranger Start", "isClassStart": True, "linked": [2], "stats": []},
            "2": {"id": 2, "name": "Deadeye Start", "isAscendancyStart": True, "ascendancyName": "Deadeye", "linked": [1, 10], "stats": []},
            "10": {
                "id": 10,
                "name": "Mystery Keystone",
                "isKeystone": True,
                "linked": [2],
                "stats": ["Completely Unparsed Keystone Mechanic"],
            },
        },
        "orbitRadii": [0, 82, 162],
    }
    (cache_dir / "tree.json").write_text(json.dumps(tree_doc), encoding="utf-8")
    (cache_dir / "bases.json").write_text(json.dumps({"bases": []}), encoding="utf-8")
    (cache_dir / "constants.json").write_text(json.dumps({}), encoding="utf-8")

    # Synthetic PoB2 src/Data tree
    pob_root = tmp_path / "pob"
    data_dir = pob_root / "src" / "Data"
    (data_dir / "Uniques").mkdir(parents=True)
    (data_dir / "Skills").mkdir(parents=True)

    (data_dir / "ModCache.lua").write_text(
        'local c = {}\n'
        'c["Hits with this Weapon Impale Frozen Enemies 5 times"]={nil,"Hits with this Weapon Impale Frozen Enemies 5 times"}\n'
        'c[" enemy affected by Abyssal Wasting 10% chance to inflict Withered with Hits against targets affected by Abyssal Wasting"]={nil,"concat"}\n'
        'c["+30 to maximum Life"]={{name="Life",type="BASE",value=30},nil}\n',
        encoding="utf-8",
    )
    (data_dir / "Uniques" / "helmet.lua").write_text(
        "return {\n"
        "[[\nRadiant Grief\nLace Hood\nImplicits: 0\n"
        "{version:3}Increases and Reductions to Light Radius also\n"
        "{version:3}apply to Ignite Magnitude\n"
        "]]\n}\n",
        encoding="utf-8",
    )
    (data_dir / "SkillStatMap.lua").write_text(
        'return {\n  ["base_projectile_speed_+%"] = { mod("ProjectileSpeed", "INC", nil) },\n}\n',
        encoding="utf-8",
    )
    (data_dir / "Skills" / "act_int.lua").write_text(
        'skills["EtherealKnivesPlayer"] = {\n'
        '  stats = {\n'
        '    "base_projectile_speed_+%",\n'
        '    "active_skill_projectile_count_+%_final_while_dual_wielding",\n'
        '    "visual_hit_effect_chaos_is_green",\n'
        '  },\n'
        '}\n',
        encoding="utf-8",
    )
    (data_dir / "Gems.lua").write_text(
        'return {\n  ["LA"] = { name = "Lightning Arrow", grantedEffectId = "LightningArrowPlayer" },\n}\n',
        encoding="utf-8",
    )

    return cache_dir, pob_root


class _FakeModProbeWorker:
    def evaluate_spec(self, spec: dict[str, Any], **kwargs: Any) -> Any:
        return _make_eval(dps=50_000.0, ehp=25_000.0)

    def export_moddb_snapshot(
        self,
        include_nodes: list[int] | str | None = None,
        include_candidate_mod_lines: list[str] | None = None,
        use_calculator_env: bool = False,
    ) -> dict[str, Any]:
        out = []
        for ln in include_candidate_mod_lines or ():
            if "Impale Frozen" in ln or "Unparsed Keystone" in ln:
                out.append({"line": ln, "extra": ln, "unsupported": True, "mods": []})
            elif "Magnitude of Ignite" in ln:
                out.append({"line": ln, "extra": None, "unsupported": False, "mods": [{"stat": "AilmentMagnitude"}]})
            else:
                out.append({"line": ln, "extra": None, "unsupported": False, "mods": [{"stat": "Life"}]})
        return {"ok": True, "candidateMods": out}

    def score_candidate_mods(
        self,
        mod_lines: list[str],
        use_full_dps: bool | None = None,
        fast: bool = True,
    ) -> dict[str, Any]:
        scores = {}
        for ln in mod_lines:
            if "Magnitude of Ignite" in ln:
                # Simulates PoB2 Bug #2: parsed cleanly but WeaponMask drops its effect to 0!
                scores[ln] = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
            else:
                scores[ln] = [0.05, 0.02, 0.01, 0.01, 0.0, 0.0]
        return {"ok": True, "scores": scores}

    def close(self) -> None:
        return None


def test_pob_mod_audit_detects_missing_gems_unparsed_mods_and_unregistered_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _build_fixture_sqlite(tmp_path / "game.sqlite")
    cache_dir, pob_root = _build_fixture_cache_and_pob(tmp_path)
    interactions_path = _write_fixture_interactions(tmp_path / "verified_interactions.json")

    report = pob_mod_audit.run_audit(
        db_path=db_path,
        cache_dir=cache_dir,
        pob_root=pob_root,
        interactions_path=interactions_path,
        quick=True,
        score_mods=True,
        worker=_FakeModProbeWorker(),
    )

    # 1. Missing gems diff
    gem_diff = report["gem_diff"]
    assert gem_diff["ok"] is True
    missing_names = {g["name"] for g in gem_diff["missing_in_pob"]}
    assert "Toxic Residue" in missing_names
    assert "Coming Soon" not in missing_names
    stale_names = {g["name"] for g in gem_diff["missing_in_sqlite"]}
    assert "Removed Legacy Skill" in stale_names

    # 2. Static PoB2 scan (ModCache nil, split unique lines, SkillStatMap unmapped vs cosmetic)
    static = report["static_pob_scan"]
    assert static["mod_cache"]["nil_entries_count"] == 2
    assert static["mod_cache"]["concat_pollution_count"] == 1
    assert static["unique_split_lines"]["count"] >= 1
    assert static["unique_split_lines"]["samples"][0]["unique"] == "Radiant Grief"
    unmapped_stats = {s["stat_id"] for s in static["skill_stat_map"]["samples"]}
    assert "active_skill_projectile_count_+%_final_while_dual_wielding" in unmapped_stats
    assert "visual_hit_effect_chaos_is_green" not in unmapped_stats
    assert static["skill_stat_map"]["cosmetic_filtered_count"] == 1

    # 3. Live mod probe (unparsed nil + zero-effect parsed via ENGINE_SCORE_MODS)
    lp = report["live_mod_probe"]
    assert lp["ok"] is True
    unparsed_lines = {u["probe_line"] for u in lp["unparsed_nil"]}
    assert "Hits with this Weapon Impale Frozen Enemies 5 times" in unparsed_lines
    assert "Completely Unparsed Keystone Mechanic" in unparsed_lines
    zero_eff_lines = {z["probe_line"] for z in lp["zero_effect_parsed"]}
    assert "+50% increased Magnitude of Ignite inflicted with this weapon" in zero_eff_lines

    # 4. Unregistered combo edges
    ce = report["combo_edges_diff"]
    assert ce["ok"] is True
    unreg_sups = {r["source_name"] for r in ce["unregistered_skill_granting_supports"]}
    unreg_items = {r["source_name"] for r in ce["unregistered_skill_granting_items"]}
    assert "Novel Trigger Support" in unreg_sups
    assert "Sunbinder Staff" in unreg_items

    # 5. CLI smoke write valid JSON + Markdown
    json_out = tmp_path / "audit.json"
    md_out = tmp_path / "audit.md"
    monkeypatch.setattr(pob_mod_audit, "PoBWorker", lambda *a, **kw: _FakeModProbeWorker())
    rc = pob_mod_audit.main(
        [
            "--db",
            str(db_path),
            "--cache",
            str(cache_dir),
            "--pob-root",
            str(pob_root),
            "--interactions",
            str(interactions_path),
            "--quick",
            "--json-out",
            str(json_out),
            "--md-out",
            str(md_out),
        ]
    )
    assert rc == 0
    written = json.loads(json_out.read_text(encoding="utf-8"))
    assert written["gem_diff"]["missing_in_pob_count"] == 1
    md_txt = md_out.read_text(encoding="utf-8")
    assert "Radar #4" in md_txt
    assert "Toxic Residue" in md_txt
    assert "Novel Trigger Support" in md_txt


# ---------------------------------------------------------------------------
# 3. Patch-Day Triage: scripts/patch_triage.py Tests
# ---------------------------------------------------------------------------


def test_patch_triage_drop_one_minmax_bounds_and_zero_mutation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    interactions_path = _write_fixture_interactions(tmp_path / "verified_interactions.json")
    entries_path = tmp_path / "cohort.jsonl"
    cohort_rows = [
        {"id": "build_vortex", "entry": {"ascendancy_name": "Infiltrator", "main_skill": "Gas Arrow", "fitness": 41.0}},
        {"id": "build_comet", "entry": {"ascendancy_name": "Stormweaver", "main_skill": "Comet", "fitness": 44.0}},
        {"id": "build_bow", "entry": {"ascendancy_name": "Deadeye", "main_skill": "Ice Shot", "fitness": 46.0}},
    ]
    entries_path.write_text("\n".join(json.dumps(r) for r in cohort_rows) + "\n", encoding="utf-8")

    # Capture strict integrity hashes BEFORE running triage
    fixture_vi_hash_before = _sha256(interactions_path)
    repo_vi_hash_before = _sha256(DEFAULT_INTERACTIONS_PATH)
    entries_hash_before = _sha256(entries_path)

    def _deterministic_evaluator(
        row: dict[str, Any],
        enabled_rules: frozenset[str],
        bound_mode: str,
    ) -> patch_triage.EvalOutcome:
        bid = row["id"]
        base = float(row["entry"]["fitness"])
        score = base
        applied: set[str] = set()

        if bid == "build_vortex":
            # High-floor standalone rule: +7.0 nominal -> [3.5 .. 10.5] -> #1 VERIFY NOW
            if "blazing_vortex_copies" in enabled_rules:
                applied.add("blazing_vortex_copies")
                score += 7.0
            # Low-ceiling rule: +1.0 nominal -> [0.33 .. 1.0] -> PARK (low ceiling)
            if "ghost_dance_shroud_recovery" in enabled_rules:
                applied.add("ghost_dance_shroud_recovery")
                score += 1.0
        elif bid == "build_comet":
            # Coupled prerequisites: A and B give 0 standalone, +6.0 together!
            if "coupled_rule_a" in enabled_rules:
                applied.add("coupled_rule_a")
            if "coupled_rule_b" in enabled_rules:
                applied.add("coupled_rule_b")
            if {"coupled_rule_a", "coupled_rule_b"} <= enabled_rules:
                score += 6.0
        elif bid == "build_bow":
            # Wide-bounds rule: +2.5 nominal, conservative 0.35x = +0.875 (< 2), optimistic 1.25x = +3.125 (>= 2)
            if "mirage_archer_uptime_credit" in enabled_rules:
                applied.add("mirage_archer_uptime_credit")
                score += 2.5

        return patch_triage.EvalOutcome(score=score, applied_rules=frozenset(applied), ok=True)

    report = patch_triage.run_triage(
        entries_path=entries_path,
        interactions_path=interactions_path,
        lift_threshold=2.0,
        verify_floor=2.0,
        evaluator=_deterministic_evaluator,
    )

    by_id = {r["rule_id"]: r for r in report["rules"]}

    # 1. High-floor standalone rule -> #1 VERIFY NOW
    bv = by_id["blazing_vortex_copies"]
    assert bv["triage_status"] == "#1 VERIFY NOW"
    assert bv["max_marginal_lift"] == pytest.approx(7.0)
    assert bv["max_standalone_lift"] == pytest.approx(7.0)
    assert bv["coupling"] == "standalone"
    assert bv["sensitivity_bounds"]["conservative_min"] == pytest.approx(3.5)
    assert bv["sensitivity_bounds"]["optimistic_max"] == pytest.approx(10.5)
    assert bv["rank_impact"]["reversals"] > 0

    # 2. Coupled prerequisite pair -> exact drop-one recovers +6.0 marginal despite 0.0 standalone!
    ca = by_id["coupled_rule_a"]
    cb = by_id["coupled_rule_b"]
    assert ca["max_marginal_lift"] == pytest.approx(6.0)
    assert ca["max_standalone_lift"] == pytest.approx(0.0)
    assert ca["coupling"] == "coupled_prerequisite"
    assert cb["max_marginal_lift"] == pytest.approx(6.0)
    assert cb["coupling"] == "coupled_prerequisite"
    assert ca["triage_status"] == "#1 VERIFY NOW"

    # 3. Wide-bounds rule -> VERIFY SOON (wide bounds)
    ma = by_id["mirage_archer_uptime_credit"]
    assert ma["triage_status"] == "VERIFY SOON (wide bounds)"
    assert ma["sensitivity_bounds"]["conservative_min"] < 2.0
    assert ma["sensitivity_bounds"]["optimistic_max"] >= 2.0

    # 4. Low-ceiling rule -> PARK (low ceiling)
    gd = by_id["ghost_dance_shroud_recovery"]
    assert gd["triage_status"] == "PARK (low ceiling)"
    assert gd["sensitivity_bounds"]["optimistic_max"] < 2.0

    # 5. Unreached rule -> UNREACHED (needs targeted build)
    ss = by_id["shard_scavenger_reload_lift"]
    assert ss["triage_status"] == "UNREACHED (needs targeted build)"
    assert ss["builds_reached"] == 0

    # 6. Ordering: #1 VERIFY NOW must appear before VERIFY SOON, PARK, UNREACHED
    ordered_statuses = [r["triage_status"] for r in report["rules"]]
    assert ordered_statuses.index("#1 VERIFY NOW") < ordered_statuses.index("VERIFY SOON (wide bounds)")
    assert ordered_statuses.index("VERIFY SOON (wide bounds)") < ordered_statuses.index("PARK (low ceiling)")
    assert ordered_statuses.index("PARK (low ceiling)") < ordered_statuses.index("UNREACHED (needs targeted build)")

    # 7. Disproved rules must be rejected if requested via --rules
    with pytest.raises(ValueError, match="Disproved"):
        patch_triage.run_triage(
            entries_path=entries_path,
            rules=["disproved_flame_link"],
            interactions_path=interactions_path,
            evaluator=_deterministic_evaluator,
        )

    # 8. CLI JSON + Markdown output smoke test
    json_out = tmp_path / "triage.json"
    md_out = tmp_path / "triage.md"
    orig_run_triage = patch_triage.run_triage
    monkeypatch.setattr(
        patch_triage,
        "run_triage",
        lambda **kw: orig_run_triage(**{**kw, "evaluator": _deterministic_evaluator}),
    )
    rc = patch_triage.main(
        [
            "--entries",
            str(entries_path),
            "--interactions",
            str(interactions_path),
            "--rules",
            "blazing_vortex_copies,ghost_dance_shroud_recovery",
            "--json-out",
            str(json_out),
            "--md-out",
            str(md_out),
        ]
    )
    assert rc == 0
    written = json.loads(json_out.read_text(encoding="utf-8"))
    assert written["training_credit"] is False
    assert {r["rule_id"] for r in written["rules"]} == {"blazing_vortex_copies", "ghost_dance_shroud_recovery"}
    md_txt = md_out.read_text(encoding="utf-8")
    assert "#1 VERIFY NOW" in md_txt
    assert "PARK (low ceiling)" in md_txt

    # 9. STRICT ZERO MUTATION check on verified_interactions.json and input cohort!
    assert _sha256(interactions_path) == fixture_vi_hash_before
    assert _sha256(DEFAULT_INTERACTIONS_PATH) == repo_vi_hash_before
    assert _sha256(entries_path) == entries_hash_before
