"""Phase A.1 end-to-end acceptance on fixed, pre-registered controls. No search campaign, no publishing.

    python scripts/phase_a1_acceptance.py --out FRESH_DIR --controls CONTROLS_DIR \
        --source-archive ARCHIVE.json --steam GAME_DIR --db game.sqlite [--runs 2] [--workers 4]

Every run gets its own pinned run folders under FRESH_DIR/run-N. Nothing is read from or written to
the checkout's live data: default paths are moved into FRESH_DIR before the engine is imported, and
the source archive is only read. Each run drives the real application paths:

  replay      archive_reprice.reprice_entry with qualify=True for every panel entry and control
  archive     MAPElitesArchive save, reload and recovery from the previous generation
  export      site_exporter.export_static_site(run=...) and finalist_qualification.check_site
  reimport    every qualified file is decoded and reopened in Preview
  trainer     trainer.train_on_simulator(run=...) with the tournament on, serial then pooled resume
  stream      candidate_stream read, replay and digest of what the trainer recorded

The panel and the negative controls come from CONTROLS_DIR (preregistration.json and its amendment).
The script changes no threshold and reports every result. Runs are compared field by field at the end.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPLAY_SEED, REPLAY_BOSS, REPLAY_MAP = 424_242, 80, 80
TRAIN_SEED = 20_261_221
VOLATILE_KEYS = {"run_id", "updated_at", "worker_seconds", "wall_seconds", "elapsed_seconds", "captured_at", "seconds",
                 "created_at", "generatedAt", "last_improved_at", "timestamp"}


def _sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]


def _clean(value):
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, dict):
        return {str(k): _clean(v) for k, v in value.items() if k not in VOLATILE_KEYS}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_clean(v) for v in value)
    return value


def _assessment_line(entry) -> dict:
    q = entry.qualification
    if not q:
        return {"assessed": False}
    r = q["report"]
    return {"assessed": True, "role": q["role"], "stage": q["stage"], "qualifying": q["qualifying"],
            "maps": [r["map_runs_requested"], r["map_runs_completed"]], "bosses": [r["boss_runs_requested"], r["boss_runs_completed"]],
            "map_deathless_rate": r["map_deathless_rate"], "boss_first_attempt_rate": r["boss_first_attempt_rate"],
            "mana_uptime": r["mana_uptime"], "failed_gates": r["failed_gates"], "held_out_seed": q["seeds"]["held_out"],
            "cache_key": r["cache_key"], "exposure": r.get("exposure"), "assessed_artifact": (q.get("build_fingerprint") or {}).get("artifact_id")}


def one_run(run_dir: Path, args, controls: dict) -> dict:
    from poe2_engine import archive_store, candidate_stream as cs, finalist_qualification as fq, qualification, trainer
    from poe2_engine.archive_reprice import Rejected, reprice_entry
    from poe2_engine.artifact_check import artifact_id, decode_pob_code
    from poe2_engine.certification import CertificationCache
    from poe2_engine.data_extractor import load_game_data
    from poe2_engine.economy import load_economy_snapshot
    from poe2_engine.pob_runtime import PoBWorker
    from poe2_engine.run_context import RunContext, RunLockedError, SharedPathError, StaleRunError
    from poe2_engine.site_exporter import export_static_site
    from poe2_engine.trainer import ArchiveEntry, MAPElitesArchive, train_on_simulator

    checks: dict[str, bool] = {}
    out: dict = {"checks": checks}
    source = json.loads(Path(args.source_archive).read_bytes())["archetypes"]
    catalogue = ROOT / "data" / "cache"
    protect = [Path(p) for p in args.protect]

    def new_run(name: str, **kw) -> RunContext:
        return RunContext.create(run_dir / name, catalogue_source=catalogue, mode="production", steam=Path(args.steam),
                                 game_index_db=Path(args.db), market_file="economy_Standard.json", protect=protect,
                                 seeds=[REPLAY_SEED, 710_391, 918_273], **kw)

    ctx = new_run("run", workload={"controls": controls["digest"], "purpose": "phase A.1 acceptance"})
    out["run"] = {"manifest_id": ctx.manifest_id, "identity": ctx.identity(), "current_production": ctx.current_production(),
                  "market": ctx.manifest.get("market"), "client": ctx.manifest["client"].get("validation")}
    checks["run_is_current_production"] = ctx.current_production()
    gd = load_game_data(ctx.cache_dir, auto_extract=False)
    econ = load_economy_snapshot(cache_dir=ctx.cache_dir, allow_network=False)
    worker = PoBWorker()
    cert_cache = CertificationCache(path=ctx.certification_cache_path)

    def replay(raw: dict, **kw) -> tuple[ArchiveEntry | None, str]:
        try:
            data, _ = reprice_entry(worker, gd, econ, raw, seed=REPLAY_SEED, boss_runs=REPLAY_BOSS, map_runs=REPLAY_MAP,
                                    inputs=ctx.identity(), qualification_cache=cert_cache, **kw)
        except Rejected as exc:
            return None, str(exc)
        return ArchiveEntry.from_dict(data), ""

    # --- replay and independent qualification of the panel and the controls ---------------------------
    panel_keys = list(dict.fromkeys(controls["first_panel"] + controls["second_panel"]))
    archives = {name: MAPElitesArchive(path=ctx.cache_dir / name) for name in (
        "map_elites_endgame.json", "map_elites_endgame_hc.json", "map_elites_endgame_one_button.json")}
    for a in archives.values():
        a.inputs = ctx.identity()
    panel: dict[str, dict] = {}
    with ctx:
        for key in panel_keys:
            entry, why = replay(source[key], qualify=True)
            panel[key] = {"rejected": why} if entry is None else {
                "fitness": entry.fitness, "stored_fitness": source[key]["fitness"], "divines": entry.estimated_divines,
                "verified": entry.verified, "trial_account": entry.trial_account, **_assessment_line(entry)}
            if entry is not None:
                archives["map_elites_endgame.json"].record(entry)
        # weak legal: the lowest stored-fitness eligible entry that still deals damage
        eligible = sorted(((float(e["fitness"]), k) for k, e in source.items()
                           if e.get("verified") is True and not e.get("verification_violations") and not e.get("one_button")
                           and e.get("playstyle", "softcore") in ("softcore", "balanced") and float(e.get("effective_dps", 0)) > 1.0))
        # Verification is not a held-out result, so the first weak entry that is still legal today is used.
        weak, weak_key, skipped_weak = None, "", []
        for _, weak_key in eligible[:12]:
            weak, why = replay(source[weak_key], qualify=True)
            if weak is not None:
                break
            skipped_weak.append({"key": weak_key, "rejected": why})
        out["weak_legal"] = {"key": weak_key, "skipped_as_no_longer_legal": skipped_weak, **(
            {"rejected": why} if weak is None else {"fitness": weak.fitness, **_assessment_line(weak)})}
        if weak is not None:
            archives["map_elites_endgame.json"].record(weak)
        checks["weak_legal_build_is_assessed_and_does_not_qualify"] = weak is not None and not weak.qualification["qualifying"]
        # illegal: the first panel loadout with passives it cannot afford or connect
        illegal_raw = copy.deepcopy(source[panel_keys[0]])
        allocated = set(illegal_raw["main_nodes"])
        extra = [int(n) for n in sorted(gd.nodes, key=int) if int(n) not in allocated and not gd.nodes[n].get("ascendancyName")][:40]
        illegal_raw["main_nodes"] = illegal_raw["main_nodes"] + extra  # forty more passives than the character has points for
        illegal, why = replay(illegal_raw, qualify=True)
        out["illegal"] = {"rejected": why, "entered_archive": illegal is not None and illegal.verified}
        checks["illegal_variant_is_rejected_before_trials"] = illegal is None
        # missing evidence: the next ranked eligible entry, replayed without qualification, then flagged by hand
        ranked = [k for _, k in sorted((-f, k) for f, k in eligible)]
        taken = {source[k]["main_skill"] for k in panel_keys} | {source[weak_key]["main_skill"]}
        missing_key = next(k for k in ranked if source[k]["main_skill"] not in taken)
        missing, why = replay(source[missing_key])
        out["missing_evidence"] = {"key": missing_key, "rejected": why}
        if missing is not None:
            missing.certified, missing.certification_stage = True, "sc_finalist"  # a bare flag with nothing behind it
            archives["map_elites_endgame.json"].record(missing)
        # hardcore: the first panel loadout presented for the hardcore role
        hc_raw = dict(copy.deepcopy(source[panel_keys[0]]), playstyle="hardcore")
        hc, why = replay(hc_raw, qualify=True)
        out["failed_hc"] = {"rejected": why} if hc is None else {"fitness": hc.fitness, "hc_stress_passed": hc.hc_stress_passed, **_assessment_line(hc)}
        if hc is not None:
            archives["map_elites_endgame_hc.json"].record(hc)
        checks["hardcore_role_does_not_qualify_by_default"] = hc is None or not hc.qualification["qualifying"]
        # one-button: the stripped copy of the second panel's last entry, through the same verifier and workload
        ob_raw = dict(copy.deepcopy(source[controls["second_panel"][-1]]), one_button=True, clear_skill="", combo_partner="", combo_mechanic="")
        ob, why = replay(ob_raw, qualify=True, derived_one_button=True)
        out["one_button"] = {"rejected": why} if ob is None else {
            "fitness": ob.fitness, "one_button": ob.one_button, "button_count": ob.button_count, "clear_skill": ob.clear_skill,
            "combo_partner": ob.combo_partner, "weapon_set_nodes": [len(ob.weapon_set1_nodes), len(ob.weapon_set2_nodes)], **_assessment_line(ob)}
        if ob is not None:
            archives["map_elites_endgame_one_button.json"].record(ob)
            checks["one_button_entry_keeps_the_one_button_constraint"] = bool(ob.one_button) and not ob.clear_skill and not ob.combo_partner \
                and not ob.weapon_set1_nodes and not ob.weapon_set2_nodes
        else:
            checks["one_button_entry_keeps_the_one_button_constraint"] = bool(why)  # refused by the one-button verifier
        for a in archives.values():
            if a.archetypes:
                a.save()
    out["panel"] = panel
    passed_sim = sorted(k for k, v in panel.items() if v.get("qualifying"))
    out["panel_passed_held_out"] = passed_sim
    checks["every_assessment_ran_the_full_finalist_workload"] = all(
        v["maps"] == [280, 280] and v["bosses"] == [140, 140] for v in panel.values() if v.get("assessed"))

    # --- archive reload and recovery -------------------------------------------------------------------
    main_path = ctx.cache_dir / "map_elites_endgame.json"
    before = {k: (e.qualification, e.trial_account, e.inputs, e.certified, e.certification_stage)
              for k, e in archives["map_elites_endgame.json"].archetypes.items()}
    reloaded = MAPElitesArchive(path=main_path)
    reloaded.require_loaded()
    after = {k: (e.qualification, e.trial_account, e.inputs, e.certified, e.certification_stage) for k, e in reloaded.archetypes.items()}
    checks["qualification_and_trials_survive_archive_reload"] = json.loads(json.dumps(before)) == json.loads(json.dumps(after)) and reloaded.inputs == ctx.identity()
    checks["bare_certified_flag_confers_nothing"] = missing is None or (
        not qualification.role_qualification(reloaded.archetypes[missing_key], manifest_id=ctx.manifest_id).qualified
        and "qualification_not_recorded" in qualification.role_qualification(reloaded.archetypes[missing_key], manifest_id=ctx.manifest_id).reasons)
    rec = run_dir / "recovery"
    rec.mkdir()
    shutil.copyfile(main_path, rec / main_path.name)
    good = MAPElitesArchive(path=rec / main_path.name)
    good.total_episodes += 1
    good.save()  # second generation, so a previous one exists
    damaged = (rec / main_path.name).read_bytes()
    (rec / main_path.name).write_bytes(damaged[: len(damaged) // 2])
    broken = MAPElitesArchive(path=rec / main_path.name)
    refused = False
    try:
        broken.save()
    except Exception:
        refused = True
    archive_store.restore_last_good(rec / main_path.name, MAPElitesArchive.parse_payload)
    restored = MAPElitesArchive(path=rec / main_path.name)
    checks["damaged_archive_is_detected_and_not_overwritten"] = broken.load_error is not None and refused
    checks["archive_recovers_from_previous_generation"] = restored.load_error is None and {
        k: e.qualification for k, e in restored.archetypes.items()} == {k: e.qualification for k, e in reloaded.archetypes.items()}

    # --- real export, site check and reimport ----------------------------------------------------------
    worker.close()
    res = export_static_site(run=ctx, top_per_view=8, workers=args.workers)
    worker = PoBWorker()
    data_dir = ctx.site_dir / "data"
    listed = json.loads((data_dir / "qualified.json").read_text(encoding="utf-8"))
    out["export"] = {"builds": res["exported_builds"], "views": res["views"],
                     "qualified": [{k: r[k] for k in ("build", "variant", "file", "artifact_id")} for r in listed["variants"]],
                     "research": listed["research"], "inputs": listed["inputs"]}
    site_problems = fq.check_site(data_dir, worker)
    out["export"]["site_check"] = site_problems
    checks["written_site_is_consistent"] = site_problems == []
    from poe2_engine.site_exporter import _slugify as slug
    ob_ok = ob is not None and bool(ob.qualification["qualifying"])
    ob_bid = "1b_" + slug(controls["second_panel"][-1])
    qualified_builds = {r["build"] for r in listed["variants"]}
    reimport = []
    files_dir = run_dir / "qualified-files"
    files_dir.mkdir()
    for r in listed["variants"]:
        payload = json.loads((data_dir / "exports" / f"{r['build']}.json").read_text(encoding="utf-8"))
        row = payload["variants"][r["variant"]]
        offer = row if r["file"] == "variant" else row["qualifiedArtifact"]
        xml = decode_pob_code(offer["pobCode"])
        (files_dir / f"{r['build']}.{r['variant']}.{r['file']}.xml").write_text(xml if isinstance(xml, str) else xml.decode("utf-8"), encoding="utf-8")
        ev = worker.evaluate_xml(xml if isinstance(xml, str) else xml.decode("utf-8"))
        fp = fq.xml_fingerprint(worker, xml)
        claim = offer if r["file"] == "assessed" else row["qualification"]
        reimport.append({"build": r["build"], "variant": r["variant"], "file": r["file"], "ok": bool(ev.ok),
                         "artifact_matches": artifact_id(xml) == r["artifact_id"] == claim["reopened"]["artifact_id"],
                         "import_problems": fp.get("import_problems"), "numbers_match_claim": not fq._stats_differ(claim["reopened"], fp),
                         "effective_dps": ev.stats.effective_dps if ev.ok else None, "assessment": r["assessment"],
                         "guide_variant_differs": r.get("guide_variant_differs")})
    out["reimport"] = reimport
    checks["every_qualified_file_reimports_as_claimed"] = all(
        r["ok"] and r["artifact_matches"] and r["numbers_match_claim"] and not r["import_problems"] for r in reimport)
    checks["only_held_out_passes_are_qualified"] = qualified_builds <= ({slug(k) for k in passed_sim} | ({ob_bid} if ob_ok else set()))
    research = {(r["build"], r["variant"], r["file"]): r["reasons"] for r in listed["research"]}
    for key in panel_keys:
        if not panel[key].get("qualifying") and panel[key].get("assessed"):
            reasons = research.get((slug(key), "softcore", "variant"), [])
            checks[f"failed_gate_is_reported_for_{slug(key)}"] = any(r.startswith("gate:") for r in reasons)
    if missing is not None:
        checks["missing_evidence_is_research_only"] = "qualification_not_recorded" in research.get((slug(missing_key), "softcore", "variant"), [])
    checks["derived_one_button_copies_are_never_qualified"] = all(
        b == ob_bid for b in qualified_builds if b.startswith("1b_")) and all(
        "derived_variant_not_assessed" in reasons for (b, v, f), reasons in research.items()
        if b.startswith("1b_") and b != ob_bid and f == "variant")
    out["one_button"]["export"] = {"build": ob_bid, "qualified": ob_bid in qualified_builds,
                                   "reasons": research.get((ob_bid, "softcore", "variant"))}
    out["positive"] = {"qualified_files": len(listed["variants"]), "builds": sorted(qualified_builds)}
    checks["at_least_one_full_genuine_role_pass"] = bool(listed["variants"]) and checks["every_qualified_file_reimports_as_claimed"]

    # --- tampering with the written site ------------------------------------------------------------------
    tamper: dict[str, list[str]] = {}

    def tampered(name: str, edit) -> None:
        d = run_dir / "tamper" / name
        shutil.copytree(data_dir, d, ignore=shutil.ignore_patterns("tree_*.json", "catalog.json", "*.wasm", "*.js"))
        edit(d)
        tamper[name] = fq.check_site(d, worker)

    def _edit_json(path: Path, fn) -> None:
        raw = json.loads(path.read_text(encoding="utf-8"))
        fn(raw)
        path.write_text(json.dumps(raw), encoding="utf-8")

    any_export = sorted((data_dir / "exports").glob("*.json"))[0]
    tampered("research_variant_relabelled", lambda d: _edit_json(d / "exports" / any_export.name, lambda p: p["variants"]["hardcore"].update(
        qualification={"claim": "qualified", "role": "hardcore", "reasons": []})))
    tampered("index_card_relabelled", lambda d: _edit_json(d / "builds_index.json", lambda p: next(iter(p["builds"].values())).update(
        qualifiedRoles=["softcore"], qualifiedFiles=["softcore"])))
    tampered("alias_record_relabelled", lambda d: _edit_json(d / "exports" / any_export.name, lambda p: p.update(
        qualification={"claim": "qualified", "role": "softcore", "reasons": []})))
    if listed["variants"]:
        q = listed["variants"][0]
        target = lambda p: p["variants"][q["variant"]] if q["file"] == "variant" else p["variants"][q["variant"]]["qualifiedArtifact"]  # noqa: E731
        guide_code = json.loads((data_dir / "exports" / f"{q['build']}.json").read_text(encoding="utf-8"))["variants"]["hardcore"]["pobCode"]
        tampered("qualified_bytes_swapped", lambda d: _edit_json(d / "exports" / f"{q['build']}.json", lambda p: target(p).update(pobCode=guide_code)))
        tampered("qualified_bytes_corrupted", lambda d: _edit_json(d / "exports" / f"{q['build']}.json", lambda p: target(p).update(
            pobCode=target(p)["pobCode"][:40] + "AAAA" + target(p)["pobCode"][44:])))
        tampered("removed_from_list", lambda d: _edit_json(d / "qualified.json", lambda p: p.update(variants=[])))

        def restamp(p):  # swap the bytes and restamp every identity field to match the new bytes
            t = target(p)
            new_id = artifact_id(decode_pob_code(guide_code))
            t.update(pobCode=guide_code, artifact_id=new_id, artifact=dict(t["artifact"], id=new_id))
            if q["file"] == "variant":
                t["qualification"].update(artifact_id=new_id)
                t["qualification"]["reopened"]["artifact_id"] = new_id
            else:
                t["reopened"]["artifact_id"] = new_id
        tampered("bytes_swapped_and_restamped", lambda d: (
            _edit_json(d / "exports" / f"{q['build']}.json", restamp),
            _edit_json(d / "qualified.json", lambda p: p["variants"][0].update(artifact_id=artifact_id(decode_pob_code(guide_code))))))
    out["tamper"] = tamper
    checks["every_tampered_site_is_flagged"] = all(tamper.values())
    worker.close()

    # --- tampering before export: the stored assessment points at another file -----------------------------
    if listed["variants"]:
        q = listed["variants"][0]
        key = next(k for k in panel_keys if slug(k) == q["build"])
        forged = MAPElitesArchive(path=main_path)
        entry = forged.archetypes[key]
        original = copy.deepcopy(entry.qualification)
        entry.qualification["assessed_code"] = guide_code
        entry.qualification["build_fingerprint"]["artifact_id"] = artifact_id(decode_pob_code(guide_code))
        forged.save()
        export_static_site(run=ctx, out_dir=ctx.root / "site-forged", top_per_view=8, workers=args.workers)
        forged_list = json.loads((ctx.root / "site-forged" / "data" / "qualified.json").read_text(encoding="utf-8"))
        out["forged_assessment"] = {"qualified": [r["build"] for r in forged_list["variants"]],
                                    "payload": json.loads((ctx.root / "site-forged" / "data" / "exports" / f"{q['build']}.json").read_text(
                                        encoding="utf-8"))["variants"][q["variant"]]["qualification"].get("assessed_file_reasons")}
        checks["post_verification_mutation_is_quarantined"] = q["build"] not in out["forged_assessment"]["qualified"]
        checks["valid_siblings_survive_a_quarantine"] = {r["build"] for r in forged_list["variants"]} == qualified_builds - {q["build"]}
        entry.qualification = original
        forged.save()

    # --- stale and foreign inputs ---------------------------------------------------------------------------
    other = new_run("run-other-inputs", workload={"controls": controls["digest"], "purpose": "another cohort"})
    shutil.copyfile(main_path, other.cache_dir / main_path.name)
    stale: dict = {"other_manifest": other.manifest_id != ctx.manifest_id}
    try:
        export_static_site(run=other, top_per_view=8, workers=1)
        other_list = json.loads((other.site_dir / "data" / "qualified.json").read_text(encoding="utf-8"))
        other_q = json.loads((other.site_dir / "data" / "qualification.json").read_text(encoding="utf-8"))
        stale["export"] = {"qualified": len(other_list["variants"]), "listed": len(other_list["research"]),
                           "exclusion_reasons": other_q["summary"].get("softcore", {}).get("exclusion_reasons")}
        stale["quarantined"] = not other_list["variants"] and not other_list["research"]
    except Exception as exc:  # an export with nothing admissible may stop. That is also a refusal.
        stale["export"] = {"stopped": f"{type(exc).__name__}: {str(exc)[:200]}"}
        stale["quarantined"] = not (other.site_dir / "data" / "qualified.json").exists()
    try:
        train_on_simulator(gd, econ, episodes=1, budget_name="endgame", run=other, workers=1, top_n=0)
        stale["trainer_refused"] = False
    except StaleRunError as exc:
        stale["trainer_refused"] = str(exc)[:160]
    registry = run_dir / "registry-copy.json"
    from poe2_engine.mechanic_primitives import DEFAULT_INTERACTIONS_PATH
    registry.write_bytes(DEFAULT_INTERACTIONS_PATH.read_bytes())
    pinned = new_run("run-registry", registry_path=registry)
    raw = json.loads(registry.read_text(encoding="utf-8"))
    raw["interactions"][0]["summary"] += " (edited after pinning)"
    registry.write_text(json.dumps(raw), encoding="utf-8")
    try:
        RunContext.resume(pinned.root)
        stale["resume_refused"] = False
    except StaleRunError as exc:
        stale["resume_refused"] = str(exc)[:160]
    replayed = RunContext.resume(pinned.root, purpose="historical_replay")
    stale["historical_replay"] = {"label": replayed.label, "current_production": replayed.current_production(),
                                  "changed": [c["component"] for c in replayed.changes]}
    isolation: dict = {}
    for name, attempt in (("live_cache", lambda: RunContext.create(protect[0] / "cache" / "acceptance-probe", catalogue_source=catalogue,
                                                                     historical_reason="probe", game_index_db=Path(args.db), protect=protect)),
                          ("existing_campaign", lambda: RunContext.create(protect[1] / "acceptance-probe", catalogue_source=catalogue,
                                                                            historical_reason="probe", game_index_db=Path(args.db), protect=protect)),
                          ("outside_path", lambda: train_on_simulator(gd, econ, episodes=1, run=RunContext.resume(ctx.root),
                                                                      archive_path=run_dir / "elsewhere.json"))):
        try:
            attempt()
            isolation[name] = False
        except SharedPathError as exc:
            isolation[name] = str(exc)[:120]
    held = RunContext.resume(ctx.root).lock()
    try:
        export_static_site(run=RunContext.resume(ctx.root), top_per_view=1, workers=1)
        isolation["second_user_of_a_busy_run"] = False
    except RunLockedError as exc:
        isolation["second_user_of_a_busy_run"] = str(exc)[:80].replace(str(os.getpid()), "PID")
    held.unlock()
    out["stale"], out["isolation"] = stale, isolation
    checks["archive_from_other_inputs_is_quarantined"] = bool(stale["quarantined"]) and bool(stale["trainer_refused"])
    checks["resume_after_registry_change_is_refused"] = bool(stale["resume_refused"])
    checks["historical_replay_is_labelled_and_cannot_qualify"] = stale["historical_replay"]["label"].startswith("historical") and not stale["historical_replay"]["current_production"]
    checks["live_and_campaign_paths_are_refused"] = all(isolation.values())

    # --- the trainer's own finalist path, serial then pooled resume, with recording -------------------------
    asc, skill = controls["second_panel"][-1].split("::")
    train_kw = dict(episodes=3, budget_name="endgame", top_n=1, tree_iterations=6, ascendancy_filter=asc, skill_filter=skill,
                    tournament=True, use_discovered_combos=False, rng_seed=TRAIN_SEED)
    tctx = new_run("run-train", workload={"controls": controls["digest"], "purpose": "trainer finalist path"})
    tgd = load_game_data(tctx.cache_dir, auto_extract=False)
    tecon = load_economy_snapshot(cache_dir=tctx.cache_dir, allow_network=False)
    train_on_simulator(tgd, tecon, run=tctx, workers=1, **train_kw)
    tpath = tctx.cache_dir / "map_elites_endgame.json"
    serial_archive = MAPElitesArchive(path=tpath)
    stream_path = tctx.stream_dir / "map_elites_endgame.jsonl"
    serial_rows = cs.read(stream_path)
    train_on_simulator(tgd, tecon, run=RunContext.resume(tctx.root), workers=2, **dict(train_kw, episodes=2))
    rows = cs.read(stream_path)
    final_archive = MAPElitesArchive(path=tpath)
    finals = [r for r in rows if (r.get("screening") or {}).get("kind") == "finals_promotion"]
    assessed = [r for r in rows if (r.get("independent_qualification") or {}).get("state") in ("passed", "failed")]
    elite = next(iter(final_archive.archetypes.values()), None)
    out["trainer"] = {
        "manifest_id": tctx.manifest_id, "episodes": final_archive.total_episodes, "rows": len(rows),
        "kinds": [(r.get("screening") or {}).get("kind") for r in rows], "operators": [r["proposal"]["operator"] for r in rows],
        "qualified_for_selection": [r["qualified"] for r in rows], "rejections": [r["rejection"] for r in rows],
        "independent": [(r.get("independent_qualification") or {}).get("state") for r in rows],
        "objectives_measured": [all(r["objectives"].get(k) is not None for k in cs.OBJECTIVES) if r["objectives"] else False for r in rows],
        "parents": [r["proposal"]["parent"] is not None for r in rows], "seeds": [r["seeds"] for r in rows],
        "trials": [[r["resources"].get("boss_trials"), r["resources"].get("map_trials")] for r in rows],
        "scalars": [r["scalar"] for r in rows], "content_digest": cs.content_digest(rows),
        "elite": None if elite is None else {"key": elite.archetype_key, "fitness": elite.fitness, "trial_kind": (elite.trial_account or {}).get("kind"),
                                             "inputs": elite.inputs, **_assessment_line(elite)},
        "replay_selected": cs.replay(rows, cs.select_scalar)["selected"],
        "replay_frontier": cs.replay(rows, cs.select_frontier)["selected"],
    }
    checks["trainer_small_run_never_claims_qualification"] = not finals and not assessed and (elite is None or elite.qualification is None)
    checks["trainer_stream_has_no_gap_or_duplicate"] = [r["seq"] for r in rows] == list(range(len(rows))) and sorted(
        r["episode"] for r in rows) == list(range(final_archive.total_episodes)) and rows[: len(serial_rows)] == serial_rows
    checks["trainer_stream_replays_identically"] = cs.replay(rows, cs.select_scalar) == cs.replay(cs.read(stream_path), cs.select_scalar)
    checks["trainer_rows_carry_manifest_seeds_cost_and_parent"] = all(
        r["manifest_id"] == tctx.manifest_id and r["seeds"].get("task") is not None and "worker_seconds" in r["resources"] for r in rows)
    checks["trainer_entries_are_stamped_with_the_run"] = elite is not None and elite.inputs == tctx.identity() and final_archive.inputs == tctx.identity()
    # recording off, same seed, unpinned: selection must be identical to the pinned serial run
    plain = run_dir / "plain"
    plain_cache = plain / "cache"
    plain_cache.mkdir(parents=True)
    for f in (tctx.cache_dir).iterdir():
        if f.is_file() and not f.name.startswith(("map_elites", "sim_experience", "mechanism_verifier", "site_eval")) and f.suffix == ".json":
            shutil.copyfile(f, plain_cache / f.name)
    train_on_simulator(tgd, tecon, workers=1, cache_dir=plain_cache, archive_path=plain_cache / "map_elites_endgame.json",
                       experience_path=plain / "experience.jsonl", out_dir=plain / "out", qualify_finalists=False, **train_kw)
    plain_archive = MAPElitesArchive(path=plain_cache / "map_elites_endgame.json")

    def selection_view(archive: MAPElitesArchive) -> dict:
        drop = {"inputs", "qualification", "certified", "certification_stage", "updated_at"}
        return {"cells": {k: {f: v for f, v in e.to_dict().items() if f not in drop} for k, e in archive.cells.items()},
                "archetypes": {k: {f: v for f, v in e.to_dict().items() if f not in drop} for k, e in archive.archetypes.items()},
                "arm_pulls": dict(archive.arm_pulls), "episodes": archive.total_episodes}
    checks["recording_and_qualification_leave_selection_unchanged"] = _clean(selection_view(plain_archive)) == _clean(selection_view(serial_archive))
    out["trainer"]["selection_digest"] = {"pinned_recorded": _sha(_clean(selection_view(serial_archive))),
                                          "unpinned_unrecorded": _sha(_clean(selection_view(plain_archive)))}

    # --- the trainer's own finalist path: the smallest run in which the tournament reaches its finals stage ---
    if args.tournament_episodes:
        fctx = new_run("run-finals", workload={"controls": controls["digest"], "purpose": "trainer finals stage, bounded path test"})
        fgd = load_game_data(fctx.cache_dir, auto_extract=False)
        fecon = load_economy_snapshot(cache_dir=fctx.cache_dir, allow_network=False)
        summary = train_on_simulator(fgd, fecon, run=fctx, workers=1, episodes=args.tournament_episodes, budget_name="endgame", top_n=1,
                                     tree_iterations=2, tournament=True, use_discovered_combos=False, rng_seed=TRAIN_SEED)
        frows = cs.read(fctx.stream_dir / "map_elites_endgame.jsonl")
        farchive = MAPElitesArchive(path=fctx.cache_dir / "map_elites_endgame.json")
        kinds = [(r.get("screening") or {}).get("kind") for r in frows]
        ffinals = [r for r in frows if (r.get("screening") or {}).get("kind") == "finals_promotion"]
        states = [(r.get("independent_qualification") or {}).get("state") for r in ffinals]
        stored = {k: e for k, e in farchive.archetypes.items() if e.qualification}
        passes = sorted(k for k, e in stored.items() if e.qualification["qualifying"])
        out["trainer_finals"] = {
            "manifest_id": fctx.manifest_id, "episodes": farchive.total_episodes, "rows": len(frows), "tournament_engaged": summary.tournament_status is not None,
            "kinds": {k: kinds.count(k) for k in sorted(set(map(str, kinds)))}, "rejected_rows": sum(not r["qualified"] for r in frows),
            "finals_rows": len(ffinals), "finals_admissible": sum(r["qualified"] for r in ffinals),
            "independent_states": {s: states.count(s) for s in sorted(set(map(str, states)))},
            "stored_assessments": {k: _assessment_line(e) for k, e in sorted(stored.items())}, "passes": passes,
            "content_digest": cs.content_digest(frows), "selected": cs.replay(frows, cs.select_scalar)["selected"],
        }
        checks["trainer_finalist_path_reaches_independent_qualification"] = bool(ffinals) and all(
            r["independent_qualification"]["state"] in ("passed", "failed") for r in ffinals if r["qualified"]) and any(r["qualified"] for r in ffinals)
        checks["trainer_assessments_are_full_workloads_under_the_run"] = bool(stored) and all(
            v["maps"] == [280, 280] and v["bosses"] == [140, 140] and v["stage"] == "sc_finalist" for v in out["trainer_finals"]["stored_assessments"].values()) and all(
            e.qualification["inputs"] == fctx.identity() and (e.trial_account or {}).get("kind") == "finals_promotion" for e in stored.values())
        checks["screens_and_standard_promotions_are_never_assessed"] = all(
            (r.get("independent_qualification") or {}).get("state") == "not_run" for r in frows if (r.get("screening") or {}).get("kind") != "finals_promotion")
        checks["trainer_finals_stream_is_complete"] = [r["seq"] for r in frows] == list(range(len(frows))) and sorted(
            r["episode"] for r in frows) == list(range(args.tournament_episodes))
        if passes:
            export_static_site(run=fctx, top_per_view=4, workers=args.workers)
            fworker = PoBWorker()
            flist = json.loads((fctx.site_dir / "data" / "qualified.json").read_text(encoding="utf-8"))
            out["trainer_finals"]["export"] = {"qualified": [{k: r[k] for k in ("build", "variant", "file", "artifact_id")} for r in flist["variants"]],
                                               "site_check": fq.check_site(fctx.site_dir / "data", fworker)}
            fworker.close()
        else:
            out["trainer_finals"]["export"] = "skipped: no trained finalist passed the held-out workload"

    # --- nothing outside the run folders was written ---------------------------------------------------------
    default_data = Path(os.environ["POE2_DATA_DIR"])
    out["default_data_writes"] = sorted(str(p.relative_to(default_data)) for p in default_data.rglob("*") if p.is_file())
    return _clean(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--controls", type=Path, required=True)
    ap.add_argument("--source-archive", type=Path, required=True)
    ap.add_argument("--steam", type=Path, required=True)
    ap.add_argument("--db", type=Path, required=True)
    ap.add_argument("--protect", action="append", default=[], help="Folder no run may be created in. First: live data. Second: a campaign.")
    ap.add_argument("--runs", type=int, default=2)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--tournament-episodes", type=int, default=100,
                    help="Size of the bounded trainer run that reaches the finals stage. The tournament needs at least 100. 0 skips it.")
    args = ap.parse_args()
    out = args.out.resolve()
    if out.exists() and any(out.iterdir()):
        print(f"{out} is not empty. Give a fresh folder.", file=sys.stderr)
        return 2
    out.mkdir(parents=True, exist_ok=True)
    pre = json.loads((args.controls / "preregistration.json").read_text(encoding="utf-8"))
    amend = json.loads((args.controls / "preregistration-amendment-1.json").read_text(encoding="utf-8"))
    source_sha = hashlib.sha256(args.source_archive.read_bytes()).hexdigest()
    if source_sha != pre["source_archive"]["sha256"]:
        print("The source archive is not the one the controls were registered against.", file=sys.stderr)
        return 2
    controls = {"first_panel": pre["positive_panel"], "second_panel": amend["second_panel"],
                "digest": _sha({"pre": pre, "amendment": amend})}
    results = []
    for i in range(1, args.runs + 1):
        t0 = time.time()
        result = one_run(out / f"run-{i}", args, controls)
        (out / f"run-{i}" / "result.json").write_text(json.dumps(result, indent=1, sort_keys=True), encoding="utf-8")
        results.append(result)
        print(f"run {i}: {sum(result['checks'].values())}/{len(result['checks'])} checks, digest {_sha(result)}, {time.time() - t0:.0f}s", flush=True)
        for name, ok in sorted(result["checks"].items()):
            if not ok:
                print(f"  FAILED {name}", flush=True)

    def differences(a, b, path=""):
        if type(a) is not type(b):
            return [path]
        if isinstance(a, dict):
            return [d for k in sorted(set(a) | set(b)) for d in differences(a.get(k), b.get(k), f"{path}/{k}")]
        if isinstance(a, list):
            return [path] if len(a) != len(b) else [d for i, (x, y) in enumerate(zip(a, b)) for d in differences(x, y, f"{path}[{i}]")]
        return [] if a == b else [path]

    diffs = [d for r in results[1:] for d in differences(results[0], r)]
    summary = {"runs": len(results), "digests": [_sha(r) for r in results], "identical": not diffs, "differences": diffs[:60],
               "checks": results[0]["checks"], "all_checks_pass": all(all(r["checks"].values()) for r in results),
               "positive": results[0].get("positive"), "source_archive_sha256": source_sha, "controls_digest": controls["digest"]}
    (out / "comparison.json").write_text(json.dumps(summary, indent=1, sort_keys=True), encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ("identical", "all_checks_pass", "digests", "positive")}))
    return 0 if summary["identical"] and summary["all_checks_pass"] else 1


if __name__ == "__main__":
    # Default mutable paths leave the checkout before the engine is imported.
    _out = next((sys.argv[i + 1] for i, a in enumerate(sys.argv[:-1]) if a == "--out"), None)
    if _out:
        os.environ["POE2_DATA_DIR"] = str(Path(_out).resolve() / "default-data")
    sys.path[:0] = [str(ROOT / "src"), str(ROOT / "scripts")]
    raise SystemExit(main())
