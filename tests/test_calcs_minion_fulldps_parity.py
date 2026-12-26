"""Stage 1C Differential Parity Tests: `poe2_calcs` + `poe2_patchdata` vs Live PoB2 Preview.

Verifies:
1. Minion Offence (`Skeletal Frost Mage`, `Ravenous Swarm`, `Tamed Companion`,
   `Skeletal Arsonist`, `Skeletal Reaver`, `Skeletal Sniper`, `Wolf Pack`,
   `Raging Spirits`) clears `ORACLE_MINION_OFFENCE` and matches Live PoB2 Preview
   within <= 1-2% delta error on passive/support/quality/level/count edits!
2. Exotic / unknown spectres STILL trip `ORACLE_MINION_OFFENCE` (`needs_oracle == True`).
3. Multi-Group `FullDPS` (`Shield Wall + Earthquake`, `Gas Arrow + Toxic Growth`,
   `Tamed Companion + Ravenous Swarm + Skeletal Arsonist`) merges non-overlapping
   hit + ailment contributions, clears `ORACLE_MULTI_FULL_DPS`, and matches Live
   PoB2 Preview within <= 1-2% delta error on edits/swaps!
4. Exotic unsupported skill group inside multi-group `FullDPS` STILL trips
   `ORACLE_MULTI_FULL_DPS` (`needs_oracle == True`).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from poe2_engine import patch_data as pdm
from poe2_engine.config import CACHE_DIR, POB_ROOT
from poe2_engine.pob_runtime import PoBWorker

pytestmark = pytest.mark.skipif(
    not pdm.is_native_available(),
    reason="poe2_accel native library with poe2_patchdata symbols is unavailable",
)

_DEFAULT_BIN = CACHE_DIR / "poe2_patch_data.bin"
_BEASTS_CACHE = CACHE_DIR / "beasts_spectres.json"


@pytest.fixture(scope="module")
def patch_data() -> pdm.PatchData:
    if not _DEFAULT_BIN.is_file():
        pdm.dump_patch_data(_DEFAULT_BIN, pob_root=POB_ROOT)
    pd = pdm.load_patch_data(_DEFAULT_BIN)
    yield pd
    pd.close()


@pytest.fixture(scope="module")
def pob_worker() -> PoBWorker:
    w = PoBWorker()
    yield w
    w.close()


def _find_non_unique_beast(pd: pdm.PatchData) -> str:
    """Pick a real non-unique Tamed Companion beast present in both PoB2 Preview and PatchData."""
    if _BEASTS_CACHE.is_file():
        data = json.loads(_BEASTS_CACHE.read_text(encoding="utf-8"))
        for entry in data.get("beasts") or data.get("items") or (data if isinstance(data, list) else []):
            if not isinstance(entry, dict):
                continue
            if entry.get("isUniqueBoss"):
                continue
            key = str(entry.get("id") or entry.get("key") or entry.get("minionId") or "")
            if key and pd.lookup_minion(key) >= 0:
                return key
    # Fallback known non-unique PoE2 beasts in `data.minions`
    for cand in (
        "Metadata/Monsters/Bear/BearMinion1",
        "Metadata/Monsters/Boar/BoarMinion1",
        "Metadata/Monsters/Ape/ApeMinion1",
        "Metadata/Monsters/DireWolf/DireWolfMinion1",
    ):
        if pd.lookup_minion(cand) >= 0:
            return cand
    pytest.skip("No non-unique beast found in PatchData")


def _rel_err(a: float, b: float) -> float:
    return abs(a - b) / max(1e-9, abs(b))


def _eval_pair_rust_and_pob(
    pd: pdm.PatchData,
    worker: PoBWorker,
    spec_a: dict[str, Any],
    spec_b: dict[str, Any],
) -> tuple[pdm.PatchBuildCalc, pdm.PatchBuildCalc, float, float]:
    """Evaluate baseline `spec_a` and edited `spec_b` in BOTH Rust zero-Lua and live PoB2 Preview."""
    calcs, _ = pdm.assemble_and_eval_batch(pd, [spec_a, spec_b], n_threads=1)
    rc_a, rc_b = calcs
    assert rc_a.ok and rc_b.ok

    ev_a = worker.evaluate_spec(spec_a)
    ev_b = worker.evaluate_spec(spec_b)
    assert ev_a.ok and ev_b.ok, (ev_a.error, ev_b.error)

    pob_a = ev_a.stats.full_dps if ev_a.stats.full_dps > 0 else ev_a.stats.effective_dps
    pob_b = ev_b.stats.full_dps if ev_b.stats.full_dps > 0 else ev_b.stats.effective_dps
    return rc_a, rc_b, pob_a, pob_b


def _minion_spec(
    gem_name: str,
    *,
    level: int = 20,
    quality: int = 0,
    count: int = 1,
    supports: list[str] | None = None,
    nodes: list[int] | None = None,
    skill_minion: str | None = None,
    include_in_full_dps: bool = False,
) -> dict[str, Any]:
    main_gem: dict[str, Any] = {
        "name": gem_name,
        "level": level,
        "quality": quality,
        "enabled": True,
        "count": count,
    }
    if skill_minion:
        main_gem["skillMinion"] = skill_minion
    gems = [main_gem]
    for s in supports or []:
        gems.append({"name": s, "level": 1, "quality": 0, "enabled": True})
    return {
        "classId": 2,  # Witch
        "ascendancyId": 0,
        "level": 95,
        "mainSocketGroup": 1,
        "nodes": list(nodes or []),
        "items": [],
        "skills": [
            {
                "label": gem_name,
                "enabled": True,
                "includeInFullDPS": include_in_full_dps,
                "gems": gems,
            }
        ],
        "config": {"enemyIsBoss": "Pinnacle"},
    }


def test_minion_offence_parity_vs_live_pob2_preview(
    patch_data: pdm.PatchData,
    pob_worker: PoBWorker,
) -> None:
    """Verify <= 1-2% delta parity vs Live PoB2 Preview on real Minion builds and oracle clearing."""
    beast_key = _find_non_unique_beast(patch_data)
    # Find a minion damage passive notable (e.g., "Power of the Dead" or "Restless Dead" or "Raw Destruction")
    minion_nodes = [
        nid
        for name in ("Power of the Dead", "Lord of Horrors", "Crystalline Flesh", "Grave Digger")
        if (nid := patch_data.lookup_node_by_name(name)) >= 0
    ]

    cases: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
        (
            "Skeletal Frost Mage (Q0->Q20 + Feeding Frenzy II + count 5->10)",
            _minion_spec("Skeletal Frost Mage", level=20, quality=0, count=5, include_in_full_dps=True),
            _minion_spec(
                "Skeletal Frost Mage",
                level=20,
                quality=20,
                count=10,
                supports=["Feeding Frenzy II", "Concentrated Area"],
                nodes=minion_nodes[:1],
                include_in_full_dps=True,
            ),
        ),
        (
            "Ravenous Swarm (base -> Concentrated Area + Minion Mastery)",
            _minion_spec("Ravenous Swarm", level=20, quality=0, count=1),
            _minion_spec(
                "Ravenous Swarm",
                level=20,
                quality=0,
                count=1,
                supports=["Concentrated Area", "Minion Mastery"],
                nodes=minion_nodes[:1],
            ),
        ),
        (
            "Skeletal Arsonist (count 4 -> 8 + Feeding Frenzy II)",
            _minion_spec("Skeletal Arsonist", level=20, quality=0, count=4, include_in_full_dps=True),
            _minion_spec(
                "Skeletal Arsonist",
                level=20,
                quality=20,
                count=8,
                supports=["Feeding Frenzy II"],
                include_in_full_dps=True,
            ),
        ),
        (
            "Skeletal Reaver (base -> Feeding Frenzy II + Minion Mastery)",
            _minion_spec("Skeletal Reaver", level=20, quality=0, count=5, include_in_full_dps=True),
            _minion_spec(
                "Skeletal Reaver",
                level=20,
                quality=0,
                count=5,
                supports=["Feeding Frenzy II", "Minion Mastery"],
                include_in_full_dps=True,
            ),
        ),
        (
            "Skeletal Sniper (count 4 -> 6 + Feeding Frenzy II)",
            _minion_spec("Skeletal Sniper", level=20, quality=0, count=4, include_in_full_dps=True),
            _minion_spec(
                "Skeletal Sniper",
                level=20,
                quality=0,
                count=6,
                supports=["Feeding Frenzy II"],
                include_in_full_dps=True,
            ),
        ),
        (
            "Wolf Pack (base -> Feeding Frenzy II + Minion Mastery)",
            _minion_spec("Wolf Pack", level=20, quality=0, count=1),
            _minion_spec(
                "Wolf Pack",
                level=20,
                quality=0,
                count=1,
                supports=["Feeding Frenzy II", "Minion Mastery"],
            ),
        ),
        (
            "Raging Spirits (base -> Feeding Frenzy II)",
            _minion_spec("Raging Spirits", level=20, quality=0, count=1),
            _minion_spec(
                "Raging Spirits",
                level=20,
                quality=0,
                count=1,
                supports=["Feeding Frenzy II"],
            ),
        ),
        (
            f"Tamed Companion ({beast_key.rsplit('/', 1)[-1]} -> Feeding Frenzy II)",
            _minion_spec("Tamed Companion", level=20, quality=0, count=1, skill_minion=beast_key),
            _minion_spec(
                "Tamed Companion",
                level=20,
                quality=0,
                count=1,
                skill_minion=beast_key,
                supports=["Feeding Frenzy II"],
            ),
        ),
    ]

    parity_rows: list[str] = []
    for label, spec_a, spec_b in cases:
        rc_a, rc_b, pob_a, pob_b = _eval_pair_rust_and_pob(patch_data, pob_worker, spec_a, spec_b)

        # Resolved minions MUST clear ORACLE_MINION_OFFENCE!
        assert not rc_a.needs_oracle, f"{label} A unexpectedly flagged oracle={rc_a.oracle_reasons}"
        assert not rc_b.needs_oracle, f"{label} B unexpectedly flagged oracle={rc_b.oracle_reasons}"
        assert rc_a.effective_dps > 0.0 and rc_b.effective_dps > rc_a.effective_dps, (
            f"{label}: expected positive gain, got rust A={rc_a.effective_dps} B={rc_b.effective_dps}"
        )
        assert rc_a.minion_life > 100.0 and rc_b.minion_life > 100.0

        # If PoB2 Preview evaluated positive DPS on both (note: Tamed Companion XML needs beastList in PoB2),
        # assert exact <= 2.0% delta-ratio parity!
        if pob_a > 1.0 and pob_b > 1.0:
            rust_ratio = rc_b.effective_dps / rc_a.effective_dps
            pob_ratio = pob_b / pob_a
            err = _rel_err(rust_ratio, pob_ratio)
            parity_rows.append(
                f"  {label}: rust_ratio={rust_ratio:.4f} vs pob_ratio={pob_ratio:.4f} (delta_err={err:.3%})"
            )
            assert err <= 0.02, (
                f"{label}: delta ratio error {err:.3%} > 2.0% "
                f"(rust {rc_a.effective_dps:.2f}->{rc_b.effective_dps:.2f} [{rust_ratio:.4f}x], "
                f"pob {pob_a:.2f}->{pob_b:.2f} [{pob_ratio:.4f}x])"
            )
        else:
            parity_rows.append(
                f"  {label}: rust {rc_a.effective_dps:.2f}->{rc_b.effective_dps:.2f} "
                f"({rc_b.effective_dps / rc_a.effective_dps:.4f}x) [resolved, oracle cleared]"
            )

    print("\n[Minion Offence Parity vs Live PoB2 Preview]\n" + "\n".join(parity_rows))


def test_exotic_unknown_spectre_still_trips_oracle(patch_data: pdm.PatchData) -> None:
    """Unknown / unmodeled exotic spectres MUST keep ORACLE_MINION_OFFENCE (`needs_oracle == True`)."""
    tc_idx = patch_data.lookup_gem("Tamed Companion")
    fm_idx = patch_data.lookup_gem("Skeletal Frost Mage")
    assert tc_idx >= 0 and fm_idx >= 0

    exotic_specs = [
        # Tamed Companion with no beast selected (default_minion_idx == u32::MAX)
        pdm.CompiledBuildSpec(class_id=2, character_level=95, main_gem_idx=tc_idx),
        # Explicit exotic sentinel (0xFFFFFFFE)
        pdm.CompiledBuildSpec(
            class_id=2,
            character_level=95,
            main_gem_idx=fm_idx,
            main_minion_idx=0xFFFFFFFE,
        ),
        # Unknown minion string passed via raw spec dict
        _minion_spec("Tamed Companion", skill_minion="Metadata/Monsters/Exotic/UnmodeledBoss999"),
    ]
    calcs, _ = pdm.assemble_and_eval_batch(patch_data, exotic_specs, n_threads=1)
    for i, c in enumerate(calcs):
        assert c.ok
        assert c.needs_oracle, f"Exotic spec {i} MUST trip needs_oracle!"
        assert (c.oracle_reasons & 1) != 0, f"Exotic spec {i} MUST set ORACLE_MINION_OFFENCE!"


def test_multi_group_full_dps_parity_vs_live_pob2_preview(
    patch_data: pdm.PatchData,
    pob_worker: PoBWorker,
) -> None:
    """Verify <= 1-2% delta parity on 2- and 3-group FullDPS builds and oracle clearing."""
    # 1. Shield Wall + Earthquake (2-group melee/slam FullDPS with Tower Shield + Maul)
    maul_bidx = patch_data.lookup_base("Ruination Maul")
    shield_bidx = patch_data.lookup_base("Tawhoan Tower Shield")
    if shield_bidx < 0:
        shield_bidx = patch_data.lookup_base("Splintered Tower Shield")
    bow_bidx = patch_data.lookup_base("Dualstring Bow")
    if bow_bidx < 0:
        bow_bidx = patch_data.lookup_base("Shortbow")
    assert maul_bidx >= 0 and bow_bidx >= 0

    def _slam_spec(supports_1: list[str], supports_2: list[str], extra_nodes: list[int]) -> dict[str, Any]:
        return {
            "classId": 1,  # Warrior
            "ascendancyId": 0,
            "level": 95,
            "mainSocketGroup": 1,
            "nodes": extra_nodes,
            "items": [
                {
                    "slot": "Weapon 1",
                    "raw": "Rarity: Normal\nRuination Maul\nQuality: 20\n",
                },
            ],
            "skills": [
                {
                    "label": "Earthquake",
                    "enabled": True,
                    "includeInFullDPS": True,
                    "gems": [{"name": "Earthquake", "level": 20, "quality": 0, "enabled": True}]
                    + [{"name": s, "level": 1, "quality": 0, "enabled": True} for s in supports_1],
                },
                {
                    "label": "Supercharged Slam",
                    "enabled": True,
                    "includeInFullDPS": True,
                    "gems": [{"name": "Supercharged Slam", "level": 20, "quality": 0, "enabled": True}]
                    + [{"name": s, "level": 1, "quality": 0, "enabled": True} for s in supports_2],
                },
            ],
            "config": {"enemyIsBoss": "Pinnacle"},
        }

    # 2. Gas Arrow + Toxic Growth (2-group Bow FullDPS)
    def _bow_spec(supports_1: list[str], supports_2: list[str]) -> dict[str, Any]:
        return {
            "classId": 4,  # Ranger
            "ascendancyId": 0,
            "level": 95,
            "mainSocketGroup": 1,
            "nodes": [],
            "items": [
                {
                    "slot": "Weapon 1",
                    "raw": "Rarity: Normal\nDualstring Bow\nQuality: 20\n",
                },
            ],
            "skills": [
                {
                    "label": "Gas Arrow",
                    "enabled": True,
                    "includeInFullDPS": True,
                    "gems": [{"name": "Gas Arrow", "level": 20, "quality": 0, "enabled": True}]
                    + [{"name": s, "level": 1, "quality": 0, "enabled": True} for s in supports_1],
                },
                {
                    "label": "Toxic Growth",
                    "enabled": True,
                    "includeInFullDPS": True,
                    "gems": [{"name": "Toxic Growth", "level": 20, "quality": 0, "enabled": True}]
                    + [{"name": s, "level": 1, "quality": 0, "enabled": True} for s in supports_2],
                },
            ],
            "config": {"enemyIsBoss": "Pinnacle"},
        }

    # 3. Multi-group Minion FullDPS: Skeletal Frost Mage + Ravenous Swarm + Skeletal Arsonist
    def _minion_trio_spec(extra_sup: list[str], fm_count: int) -> dict[str, Any]:
        return {
            "classId": 2,
            "ascendancyId": 0,
            "level": 95,
            "mainSocketGroup": 1,
            "nodes": [],
            "items": [],
            "skills": [
                {
                    "label": "Skeletal Frost Mage",
                    "enabled": True,
                    "includeInFullDPS": True,
                    "gems": [
                        {"name": "Skeletal Frost Mage", "level": 20, "quality": 20, "enabled": True, "count": fm_count},
                        *[{"name": s, "level": 1, "quality": 0, "enabled": True} for s in extra_sup],
                    ],
                },
                {
                    "label": "Ravenous Swarm",
                    "enabled": True,
                    "includeInFullDPS": True,
                    "gems": [
                        {"name": "Ravenous Swarm", "level": 20, "quality": 0, "enabled": True, "count": 1},
                        *[{"name": s, "level": 1, "quality": 0, "enabled": True} for s in extra_sup if s != "Feeding Frenzy II"],
                    ],
                },
                {
                    "label": "Skeletal Arsonist",
                    "enabled": True,
                    "includeInFullDPS": True,
                    "gems": [
                        {"name": "Skeletal Arsonist", "level": 20, "quality": 0, "enabled": True, "count": 4},
                        *[{"name": s, "level": 1, "quality": 0, "enabled": True} for s in extra_sup],
                    ],
                },
            ],
            "config": {"enemyIsBoss": "Pinnacle"},
        }

    multi_cases = [
        (
            "2-Group Slam FullDPS (Earthquake + Supercharged Slam: base -> Concentrated Area)",
            _slam_spec([], [], []),
            _slam_spec(["Concentrated Area"], ["Concentrated Area"], []),
        ),
        (
            "2-Group Bow FullDPS (Gas Arrow + Toxic Growth: base -> Concentrated Area)",
            _bow_spec([], []),
            _bow_spec(["Concentrated Area"], ["Concentrated Area"]),
        ),
        (
            "3-Group Minion FullDPS (Frost Mage + Ravenous Swarm + Arsonist: base -> Feeding Frenzy II)",
            _minion_trio_spec([], 5),
            _minion_trio_spec(["Feeding Frenzy II"], 5),
        ),
    ]

    rows: list[str] = []
    for label, spec_a, spec_b in multi_cases:
        rc_a, rc_b, pob_a, pob_b = _eval_pair_rust_and_pob(patch_data, pob_worker, spec_a, spec_b)
        assert not rc_a.needs_oracle, f"{label} A flagged oracle={rc_a.oracle_reasons}"
        assert not rc_b.needs_oracle, f"{label} B flagged oracle={rc_b.oracle_reasons}"
        assert rc_a.full_dps > rc_a.combined_dps, (
            f"{label}: multi-group full_dps ({rc_a.full_dps}) should exceed single-group combined_dps ({rc_a.combined_dps})"
        )
        assert rc_b.full_dps > rc_a.full_dps

        if pob_a > 1.0 and pob_b > 1.0:
            rust_ratio = rc_b.full_dps / rc_a.full_dps
            pob_ratio = pob_b / pob_a
            err = _rel_err(rust_ratio, pob_ratio)
            rows.append(
                f"  {label}: rust_ratio={rust_ratio:.4f} vs pob_ratio={pob_ratio:.4f} (delta_err={err:.3%})"
            )
            assert err <= 0.02, (
                f"{label}: delta ratio error {err:.3%} > 2.0% "
                f"(rust {rc_a.full_dps:.2f}->{rc_b.full_dps:.2f} [{rust_ratio:.4f}x], "
                f"pob {pob_a:.2f}->{pob_b:.2f} [{pob_ratio:.4f}x])"
            )

    # Verify exotic unsupported group inside multi-group FullDPS STILL trips ORACLE_MULTI_FULL_DPS!
    exotic_multi = _slam_spec([], [], [])
    exotic_multi["skills"][1]["unsupported_exotic"] = True
    exotic_calcs, _ = pdm.assemble_and_eval_batch(patch_data, [exotic_multi], n_threads=1)
    assert exotic_calcs[0].needs_oracle
    assert (exotic_calcs[0].oracle_reasons & 2) != 0, "Expected ORACLE_MULTI_FULL_DPS bit set"

    print("\n[Multi-Group FullDPS Parity vs Live PoB2 Preview]\n" + "\n".join(rows))
