"""End-to-end verification tests: extraction, endgame optimization, UI/MCP/CLI, and site exports."""

from __future__ import annotations

from contextlib import nullcontext
import json
from pathlib import Path

from poe2_engine.config import CACHE_DIR
from poe2_engine.data_extractor import extract_all_data, load_game_data
from poe2_engine.economy import load_economy_snapshot
from poe2_engine.leveling import solve_leveling_progression
from poe2_engine.optimizer import run_endgame_optimization, save_optimization_outputs
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import decode_pob_code, encode_pob_code


def test_extract_and_load_game_data(tmp_path: Path, pob_worker) -> None:
    # Other workers load the shared cache while this test rewrites every file.
    res = extract_all_data(tmp_path, worker=pob_worker)
    assert res["ok"] is True
    gd = load_game_data(tmp_path, auto_extract=False)
    assert len(gd.classes) >= 6
    assert len(gd.nodes) > 4000
    assert len(gd.active_gems) > 200
    assert len(gd.support_gems) > 200
    assert "Lightning Arrow" in gd.gems_by_name
    assert gd.gems_by_name["Lightning Arrow"].tier >= 1


def test_endgame_optimization_and_roundtrip_exports(tmp_path: Path, game_data, economy, pob_worker) -> None:
    gd = game_data
    econ = economy

    winners = run_endgame_optimization(
        game_data=gd,
        economy=econ,
        budget_name="league_start",
        top_n=3,
        screen_limit=6,
        refine_top_k=3,
        tree_iterations=8,
    )
    assert len(winners) == 3

    # Verify diversity (distinct ascendancy + skill pairs)
    pairs = {(w.ascendancy.name, w.main_gem.name) for w in winners}
    assert len(pairs) == 3

    for w in winners:
        assert w.evaluation.ok is True
        assert w.evaluation.stats.effective_dps > 0
        assert w.evaluation.stats.life + w.evaluation.stats.energy_shield > 500
        assert len(w.main_nodes) > 10
        assert w.pob_code
        # Verify PoB share code round-trip
        xml_roundtrip = decode_pob_code(w.pob_code)
        assert "<PathOfBuilding2>" in xml_roundtrip or "<PathOfBuilding>" in xml_roundtrip
        assert encode_pob_code(xml_roundtrip) == w.pob_code
        # Verify PoE2 native .build JSON export
        assert w.evaluation.poe2_build_json
        parsed = json.loads(w.evaluation.poe2_build_json)
        assert "skills" in parsed

    # Verify XML re-evaluation via PoBWorker
    with nullcontext(pob_worker) as worker:
        re_eval = worker.evaluate_xml(winners[0].evaluation.pob_xml or "")
        assert re_eval.ok is True
        assert re_eval.stats.effective_dps > 0

    out_dir = save_optimization_outputs(winners, "league_start", out_dir=tmp_path)
    assert (out_dir / "report.md").exists()
    assert (out_dir / "summary.json").exists()


def test_mcp_server_tools_and_setup_status(tmp_path: Path) -> None:
    from poe2_engine.mcp_server import (
        create_mcp_server,
        poe2_best_builds,
        poe2_discovery_status,
        poe2_engine_status,
        poe2_evaluate_pob,
    )

    # 1. Verify status helper & MCP server creation
    st = poe2_engine_status()
    assert st["pob2_ready"] is True
    assert st["cache_ready"] is True
    assert st["tree_version"]

    server = create_mcp_server()
    assert server is not None

    # 2. Verify discovery status returns cleanly
    ds = poe2_discovery_status()
    assert ds["ok"] is True

    # 3. Verify best builds MCP tool works on trained archive (if present)
    res_best = poe2_best_builds(budgets="endgame", goals="all_rounder", top_n=3, unique_skills=True)
    assert res_best["ok"] is True

    # 4. Verify isolated stdio-safe PoB2 worker evaluates a real XML cleanly without corrupting stdout
    xml_candidates = sorted(
        (Path(st["project_root"]) / "data" / "output").rglob("*.xml"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if xml_candidates:
        ev = poe2_evaluate_pob(str(xml_candidates[0]))
        assert ev["ok"] is True
        assert ev["stats"]["effective_dps"] > 0


def test_web_ui_endpoints_and_html() -> None:
    from starlette.testclient import TestClient
    from poe2_engine.web_ui import create_web_app

    client = TestClient(create_web_app())
    r_home = client.get("/")
    assert r_home.status_code == 200
    assert "PoE2 Build Engine" in r_home.text and "Live Evolution Arena" in r_home.text

    r_boot = client.get("/api/bootstrap")
    assert r_boot.status_code == 200
    boot = r_boot.json()
    assert boot["ok"] is True
    assert len(boot["classes"]) >= 8
    assert len(boot["skills"]) >= 140

    r_lb = client.get("/api/leaderboard?budgets=endgame&goals=all_rounder&top=5&unique_skills=true")
    assert r_lb.status_code == 200
    assert r_lb.json()["ok"] is True

    r_combos = client.get("/api/combos?skill=Lightning")
    assert r_combos.status_code == 200
    cj = r_combos.json()
    assert cj["ok"] is True and len(cj["combos"]) >= 1 and len(cj["ascendancy_skills"]) >= 10


def test_site_exporter_topology_and_static_export(tmp_path: Path, game_data) -> None:
    from poe2_engine.lifecycle_curve import UNIFIED_LIFECYCLE_CHECKPOINTS
    from poe2_engine.site_exporter import build_tree_topology, export_static_site

    gd = game_data
    topo = build_tree_topology(CACHE_DIR)
    assert topo["treeVersion"] == gd.tree_version
    assert len(topo["nodes"]) >= 4900
    assert len(topo["edges"]) > 5000
    assert len(topo["classes"]) == len(gd.classes)
    assert "Abyssal Lich" in topo["ascendancyClusters"]
    if gd.tree_version != "0_5":
        cls_names = {c["name"] for c in topo["classes"]}
        assert {"Duelist", "Shadow"} <= cls_names
        assert {"Master at Arms", "Knight", "Assassin", "Infiltrator"} <= set(topo["ascendancyClusters"])
    # Verify every node has valid coordinates & stringId for .build export
    for nid, nd in topo["nodes"].items():
        assert isinstance(nd["x"], (int, float)) and isinstance(nd["y"], (int, float))
        assert nd["sid"], f"Node {nid} missing stringId"

    if not list(CACHE_DIR.glob("map_elites_*.json")):
        import pytest

        pytest.skip("No trained map_elites_*.json archives in data/cache/ (topology verified above)")

    try:
        res = export_static_site(
            out_dir=tmp_path,
            cache_dir=CACHE_DIR,
            top_per_view=2,
            enrich_pob=False,
        )
    except RuntimeError as exc:
        if "Site refresh incomplete" in str(exc):
            import pytest

            pytest.skip("local site_eval_cache.json needs fresh export-site enrichment")
        raise
    assert res["ok"] is True
    assert res["exported_builds"] >= 4
    assert (tmp_path / ".nojekyll").exists()
    manifest = json.loads((tmp_path / "data" / "manifest.json").read_text(encoding="utf-8"))
    index = json.loads((tmp_path / "data" / "builds_index.json").read_text(encoding="utf-8"))
    catalog = json.loads((tmp_path / "data" / "catalog.json").read_text(encoding="utf-8"))
    assert manifest["treeVersion"] == gd.tree_version
    assert isinstance(manifest.get("tradeLeagues"), list) and "Standard" in manifest["tradeLeagues"]
    assert len(index["views"]) >= 6
    assert len(catalog["gems"]) >= 5
    first_bid = next(iter(index["builds"]))
    exp = json.loads((tmp_path / "data" / "exports" / f"{first_bid}.json").read_text(encoding="utf-8"))
    expected_levels = [cp.level for cp in UNIFIED_LIFECYCLE_CHECKPOINTS]
    assert [stage["level"] for stage in exp["levelingStages"]] == expected_levels
    assert index.get("unified") is True
    assert [point["level"] for point in exp["powerCurve"]["points"]] == expected_levels
    assert "variants" in exp and {"balanced", "softcore", "hardcore"} <= set(exp["variants"].keys())
    assert exp["levelingStages"][0]["respecs"] == 0
    assert any(it.get("tradeSlug") for it in exp["gearSlots"])
    for stg in exp["levelingStages"]:
        assert len(stg.get("gearSlots", [])) >= 7
        assert all(it.get("tradeSlug") for it in stg["gearSlots"])


def test_poe2_trade_links_and_leveling_stage_gear(game_data) -> None:
    import re
    from poe2_engine.config import POB_SRC
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.site_exporter import _parse_item_summary
    from poe2_engine.trade_links import (
        STAT_IDS,
        build_item_trade_spec,
        build_trade2_url,
        decode_trade2_query,
    )

    # 1. Every stat ID in STAT_IDS must exist verbatim in GGG's official TradeSiteStats.lua
    stats_lua = (POB_SRC / "Data" / "TradeSiteStats.lua").read_text(encoding="utf-8")
    valid_ids = set(re.findall(r'\["id"\]\s*=\s*"([^"]+)"', stats_lua))
    for key, sid in STAT_IDS.items():
        assert sid in valid_ids, f"STAT_IDS[{key!r}]={sid!r} not found in TradeSiteStats.lua"

    # 2. Unique search encodes/decodes cleanly and targets exact name without over-constraining rolls
    u_spec = build_item_trade_spec(
        {"slot": "Belt", "name": "Headhunter", "base": "Heavy Belt", "rarity": "UNIQUE", "mods": []},
    )
    assert u_spec is not None
    u_q = decode_trade2_query(u_spec["slug"])
    assert u_q["name"] == "Headhunter"
    assert u_q["status"]["option"] == "available"
    u_url = build_trade2_url(u_spec["slug"], league="Runes of Aldur")
    assert u_url.startswith("https://www.pathofexile.com/trade2/search/poe2/Runes%20of%20Aldur/")

    # 3. Synthesized leveling & endgame gear across Attack, Spell, and Minion archetypes produce valid Trade2 queries
    gd = game_data
    for skill_name, asc_name, tier_name, lvl in [
        ("Lightning Arrow", "Deadeye", "campaign_early", 14),
        ("Lightning Arrow", "Deadeye", "campaign_mid", 45),
        ("Spark", "Stormweaver", "endgame", 95),
        ("Skeletal Arsonist", "Infernalist", "starter", 65),
        ("Boneshatter", "Smith of Kitava", "endgame", 95),
    ]:
        gem = gd.find_gem(skill_name)
        plan = synthesize_gear_plan(gd, gem, tier_name=tier_name, char_level=lvl, ascendancy_name=asc_name)
        for raw_it in plan.items:
            slot = raw_it["slot"]
            if slot in ("Weapon 1 Swap", "Weapon 2 Swap"):
                continue
            parsed = _parse_item_summary(raw_it["raw"], slot)
            spec = build_item_trade_spec(parsed, gd=gd, max_level=lvl, stage_tier=tier_name)
            assert spec is not None, f"Missing trade spec for {skill_name} {tier_name} {slot}"
            q = decode_trade2_query(spec["slug"])
            assert q["status"]["option"] == "available"
            # Verify level cap enforced on leveling stages (<= 84)
            if lvl <= 84:
                assert q["filters"]["req_filters"]["filters"]["lvl"]["max"] == lvl
            # Verify every stat ID inside decoded query is an official PoE2 stat ID
            for grp in q.get("stats", []):
                for flt in grp.get("filters", []):
                    assert flt["id"] in valid_ids, f"Invalid stat ID {flt['id']} in {skill_name} {slot}"
        if plan.jewel_raw:
            j_parsed = _parse_item_summary(plan.jewel_raw, "Jewel")
            j_spec = build_item_trade_spec(j_parsed, gd=gd, max_level=lvl, stage_tier=tier_name)
            assert j_spec is not None
            j_q = decode_trade2_query(j_spec["slug"])
            assert j_q["filters"]["type_filters"]["filters"]["category"]["option"] == "jewel"
            assert j_q["type"] in ("Ruby", "Emerald", "Sapphire")


def test_audit_site_exports_scanner_detects_and_clears_violations(tmp_path: Path, game_data) -> None:
    import base64
    import zlib
    from poe2_engine.audit import audit_site_exports

    gd = game_data

    def _pack(xml: str) -> str:
        return base64.urlsafe_b64encode(zlib.compress(xml.encode("utf-8"))).decode("ascii")

    # Clean build -> 0 violations (allocate Gathering Winds so Deadeye Tailwind is earned)
    gw_nid = next(nid for nid, nd in gd.nodes.items() if str(nd.get("name", "")).strip() == "Gathering Winds")
    clean_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<PathOfBuilding2>
  <Build ascendClassName="Deadeye"/>
  <Tree><Spec nodes="{gw_nid}"/></Tree>
  <Items>
    <Item id="1">Rarity: RARE\nTest Bow\nFanatic Bow</Item>
    <ItemSet><Slot name="Weapon 1" itemId="1"/></ItemSet>
  </Items>
  <Skills><SkillSet>
    <Skill label="Main Skill" enabled="true"><Gem nameSpec="Twister" enabled="true"/></Skill>
    <Skill label="Empower (Barrage)" enabled="true"><Gem nameSpec="Barrage" enabled="true"/></Skill>
  </SkillSet></Skills>
  <Config><ConfigSet><Input name="multiplierTailwind" number="3"/></ConfigSet></Config>
</PathOfBuilding2>"""
    (tmp_path / "endgame_balanced_std_deadeye_twister.json").write_text(
        json.dumps({"id": "endgame_balanced_std_deadeye_twister", "pobCode": _pack(clean_xml)}),
        encoding="utf-8",
    )
    rep_clean = audit_site_exports(tmp_path, gd)
    assert rep_clean.scanned_files == 1 and rep_clean.ok, rep_clean.violations

    # Broken build -> catches cross-weapon utility, 1b Fortifying Cry, Brutality + Ele Weakness, wrong asc Tailwind
    bad_xml = """<?xml version="1.0" encoding="UTF-8"?>
<PathOfBuilding2>
  <Build ascendClassName="Warbringer"/>
  <Tree><Spec nodes=""/></Tree>
  <Items>
    <Item id="1">Rarity: RARE\nTest Bow\nFanatic Bow</Item>
    <ItemSet><Slot name="Weapon 1" itemId="1"/></ItemSet>
  </Items>
  <Skills><SkillSet>
    <Skill label="Main Skill" enabled="true">
      <Gem nameSpec="Fortifying Cry" enabled="true"/>
      <Gem nameSpec="Brutality III" enabled="true"/>
    </Skill>
    <Skill label="Empower (Emergency Reload)" enabled="true"><Gem nameSpec="Emergency Reload" enabled="true"/></Skill>
    <Skill label="Curse (Elemental Weakness)" enabled="true"><Gem nameSpec="Elemental Weakness" enabled="true"/></Skill>
  </SkillSet></Skills>
  <Config><ConfigSet><Input name="multiplierTailwind" number="3"/></ConfigSet></Config>
</PathOfBuilding2>"""
    (tmp_path / "endgame_balanced_1b_warbringer_fortifying_cry.json").write_text(
        json.dumps({"id": "endgame_balanced_1b_warbringer_fortifying_cry", "pobCode": _pack(bad_xml)}),
        encoding="utf-8",
    )
    rep_bad = audit_site_exports(tmp_path, gd)
    assert rep_bad.scanned_files == 2 and not rep_bad.ok
    assert "one_button_requires_setup" in rep_bad.violations
    assert "cross_weapon_utility" in rep_bad.violations
    assert "brutality_dead_ele_utility" in rep_bad.violations
    assert "wrong_ascendancy_config" in rep_bad.violations


def test_extracted_item_bases_have_display_names_not_metadata_ids(game_data) -> None:
    gd = game_data
    assert len(gd.bases) > 500
    assert not any(str(b.get("name", "")).startswith("Metadata/") for b in gd.bases)
    for required_type in ("Bow", "Wand", "Amulet", "Ring", "Body Armour", "Sceptre"):
        assert len(gd.bases_by_type.get(required_type, [])) >= 3, f"Missing extracted bases for {required_type}"


def test_issue5_cli_build_use_combos_and_issue6_mcp_audit_pob(tmp_path: Path, game_data, economy, pob_worker) -> None:
    """Regression test for GitHub Issues #5 (cli.build use_combos NameError) and #6 (poe2_audit_pob to_dict & share-code/path inputs)."""
    import inspect
    from typer.testing import CliRunner

    from poe2_engine.audit import AuditCheck, EngineAuditReport, PoBDiffReport
    from poe2_engine.cli import app, build as cli_build_cmd
    from poe2_engine.config import HONEST_BOSS_CONFIG
    from poe2_engine.gear import synthesize_gear_plan
    from poe2_engine.mcp_server import poe2_audit_pob
    from poe2_engine.optimizer import _build_spec_dict, _pick_spirit_gems

    # 1. Issue #5: cli.build defines `use_combos` parameter and CLI accepts --use-combos / --no-use-combos
    sig = inspect.signature(cli_build_cmd)
    assert "use_combos" in sig.parameters
    runner = CliRunner()
    help_res = runner.invoke(app, ["build", "--help"])
    assert help_res.exit_code == 0
    assert "--use-combos" in help_res.stdout and "--no-use-combos" in help_res.stdout

    # 2. Issue #6: AuditCheck, EngineAuditReport, and PoBDiffReport implement JSON-serializable .to_dict()
    chk = AuditCheck(subsystem="Test", status="PASS", details="ok")
    eng_rep = EngineAuditReport(tree_version="1_0", checks=[chk], sample_builds={"Test": {"dps": 1.0}})
    diff_rep = PoBDiffReport(
        reference_class="Ranger",
        reference_ascendancy="Deadeye",
        reference_skill="Ice Shot",
        reference_level=95,
        reference_stats={"effectiveDPS": 1000.0},
        reference_inspection={},
        potential_padding_flags=[],
        engine_match_tier="endgame",
        engine_stats={"effective_dps": 1200.0},
        gaps_detected=[],
    )
    assert json.loads(json.dumps(chk.to_dict()))["status"] == "PASS"
    assert json.loads(json.dumps(eng_rep.to_dict()))["checks"][0]["subsystem"] == "Test"
    assert json.loads(json.dumps(diff_rep.to_dict()))["reference_ascendancy"] == "Deadeye"

    # 3. Live poe2_audit_pob supports raw XML, PoB2 share codes, AND .xml file paths without falling back to default Punch
    gd = game_data
    econ = economy
    ranger = gd.find_class("Ranger")
    de = gd.find_ascendancy(ranger, "Deadeye")
    gem = gd.find_gem("Ice Shot")
    gear = synthesize_gear_plan(gd, gem, tier_name="endgame", char_level=95, economy=econ, ascendancy_name="Deadeye")
    sp = _pick_spirit_gems(gd, gem, max_spirit=180, defense_profile=gear.defense_profile)
    with nullcontext(pob_worker) as w:
        ev = w.evaluate_spec(
            _build_spec_dict(
                ranger, de, 95, gem, [], sp, gear, [], {}, 20, 20, HONEST_BOSS_CONFIG,
                include_exports=True, game_data=gd,
            )
        )
        assert ev.ok and ev.pob_xml

    xml_text = ev.pob_xml
    share_code = encode_pob_code(xml_text)
    xml_file = tmp_path / "deadeye_ice_shot.xml"
    xml_file.write_text(xml_text, encoding="utf-8")

    for payload in (xml_text, share_code, str(xml_file)):
        res = poe2_audit_pob(payload, budget_tier="endgame")
        assert res["ok"] is True
        aud = res["audit"]
        assert aud["reference_class"] == "Ranger"
        assert aud["reference_ascendancy"] == "Deadeye"
        assert aud["reference_skill"] == "Ice Shot"
        assert aud["reference_level"] == 95
        assert float(aud["reference_stats"]["effectiveDPS"]) > 0
