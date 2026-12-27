"""Independent qualification of one finalist, and the record that travels with it.

The trainer screens and polishes candidates on its own seeds. That is search. Qualification is a
separate held-out run of the exact priced boss and map evaluations through `certify_build`, at a
stage that may be presented for the role. Its result never feeds selection: fitness, archive
admission and bandit rewards are computed before it runs and do not read it.

The assessment is stored on the archive entry and checked again wherever it is used. A contender
stage, a missing or legacy report, an incomplete workload, a different role, other inputs or a
build whose reopened numbers differ from the assessed ones cannot confer qualification.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from typing import Any

from .certification import (PROGRESSIVE_BUDGETS, QUALIFYING_STAGES, CertificationCache, CertificationReport,
                            _evaluation_identity, _record_defects, certify_build, is_release_certified)
from .pob_xml import encode_pob_code
from .scoring import normalize_playstyle

SCHEMA = 1
# Numbers that identify the assessed build when its final file is reopened. Relative tolerance below.
FINGERPRINT_FIELDS = (
    "effective_dps", "total_ehp", "life", "energy_shield", "mana", "spirit", "spirit_unreserved",
    "phys_max_hit", "fire_max_hit", "cold_max_hit", "lightning_max_hit", "chaos_max_hit",
    "fire_res", "cold_res", "lightning_res", "chaos_res", "armour", "evasion", "block_chance",
    "str_val", "dex_val", "int_val",
)
FINGERPRINT_RELATIVE_TOLERANCE = 1e-4
FINGERPRINT_ABSOLUTE_TOLERANCE = 0.51  # PoB rounds some displayed pools to whole numbers


def default_stage(role: str) -> str:
    return "hc_finalist" if normalize_playstyle(role) == "hardcore" else "sc_finalist"


def build_fingerprint(evaluation: Any) -> dict[str, Any]:
    """Identity of the plain calculator result for a build: class, skill and its headline numbers."""
    stats = evaluation.stats
    return {
        "class": getattr(evaluation, "class_name", ""), "ascendancy": getattr(evaluation, "ascendancy_name", ""),
        "main_skill": getattr(evaluation, "main_skill_name", ""),
        "stats": {name: float(getattr(stats, name)) for name in FINGERPRINT_FIELDS},
    }


STRUCTURE_FIELDS = ("supports", "socketGroups", "equipped", "usedPassives", "usedAscendancy", "weaponSetsUsed", "passiveNodeDigest")


def xml_fingerprint(worker: Any, xml: str | bytes) -> dict[str, Any]:
    """Fingerprint of a build file as PoB loads it: headline numbers plus what is socketed and worn.

    The same function is used on the assessed build and on the exported file, so any difference is
    a difference between the two builds and not between two ways of evaluating one.
    """
    from .artifact_check import artifact_id, reopen, structure

    try:
        text = xml.decode("utf-8") if isinstance(xml, bytes) else xml
        identity = artifact_id(text)
        # Parse the bytes here first. The calculator can answer for a previously loaded build when
        # it is handed a file it cannot read, so its "ok" alone does not show this file was loaded.
        parsed = structure(text)
        if not parsed.get("class") or not (parsed.get("tree") or {}).get("nodes"):
            return {"error": "file has no class or passive tree"}
        evaluation = worker.evaluate_xml(text)
        if not evaluation.ok:
            return {"error": str(evaluation.error)[:200]}
        opened = reopen(worker, text)
    except Exception as exc:  # a file PoB or the reader cannot take is a finding, never a crash or a pass
        return {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    if not opened.get("ok"):
        return {"error": "import_failed: " + str(opened.get("error", ""))[:160]}
    out = build_fingerprint(evaluation)
    if out["class"] != parsed.get("class") or (parsed.get("ascendancy") and out["ascendancy"] != parsed["ascendancy"]):
        return {"error": f"calculator answered for {out['class']}/{out['ascendancy']}, the file is {parsed.get('class')}/{parsed.get('ascendancy')}"}
    out["structure"] = {k: opened.get(k) for k in STRUCTURE_FIELDS}
    out["structure"]["socketGroups"] = sorted(
        (g.get("label", ""), tuple(g.get("gems") or ())) for g in opened.get("socketGroups") or ())
    out["structure"] = json.loads(json.dumps(out["structure"]))
    out["import_problems"] = list(opened.get("problems") or ()) if opened.get("ok") else ["import_failed"]
    out["artifact_id"] = identity
    return out


def fingerprint_differences(assessed: dict[str, Any] | None, reopened: dict[str, Any] | None) -> list[str]:
    if not assessed or not reopened or "stats" not in assessed or "stats" not in reopened:
        return ["no_fingerprint"]
    out = [f"{k}:{assessed.get(k)!r}!={reopened.get(k)!r}" for k in ("class", "ascendancy", "main_skill")
           if assessed.get(k) != reopened.get(k)]
    if ("structure" in assessed) != ("structure" in reopened):
        out.append("structure:recorded_on_one_side_only")
    elif "structure" in assessed:
        out += [f"{k}:differs" for k in STRUCTURE_FIELDS if assessed["structure"].get(k) != reopened["structure"].get(k)]
    a, b = assessed.get("stats") or {}, reopened.get("stats") or {}
    for name in FINGERPRINT_FIELDS:
        if name not in a or name not in b:
            out.append(f"{name}:missing")
            continue
        x, y = float(a[name]), float(b[name])
        if abs(x - y) > max(FINGERPRINT_ABSOLUTE_TOLERANCE, FINGERPRINT_RELATIVE_TOLERANCE * max(abs(x), abs(y))):
            out.append(f"{name}:{x:g}!={y:g}")
    return out


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()[:24]


def encounter_inputs(encounter: Any) -> dict[str, Any]:
    names = ("rare_stats", "main_geometry", "clear_geometry", "partner_geometry", "pack_clear_options")
    return {n: getattr(encounter, n) for n in names if getattr(encounter, n, None) is not None}


def assess(encounter: Any, plain_evaluation: Any, *, role: str, stage: str | None = None,
           cache: CertificationCache | None = None, inputs: dict[str, Any] | None = None,
           selection_seeds: Any = None, map_runs_override: int | None = None,
           boss_runs_override: int | None = None, worker: Any = None) -> dict[str, Any]:
    """Run the held-out workload on the priced encounter and return the record to persist.

    `plain_evaluation` is the calculator result of the final build with nothing added. It supplies
    the fingerprint that the exported file is later reopened against. With `worker`, the fingerprint
    is taken by loading the build's own file, exactly as the export check will.
    """
    ps = normalize_playstyle(role)
    stage = stage or default_stage(ps)
    report = certify_build(
        encounter.boss_for_sim, encounter.main_gem, playstyle=ps, stage=stage, tier_name=encounter.budget_name,
        map_evaluation=encounter.map_eval_for_sim, clear_gem=encounter.active_clear_gem,
        combo_rotation_mult=encounter.eff_combo_mult, cache=cache, encounter_inputs=encounter_inputs(encounter),
        map_runs_override=map_runs_override, boss_runs_override=boss_runs_override,
    )
    from .certification import HELD_OUT_SEED_HC, HELD_OUT_SEED_SC

    return {
        "schema": SCHEMA,
        "role": ps,
        "stage": stage,
        "stage_minima": {"map": PROGRESSIVE_BUDGETS[stage][0], "boss": PROGRESSIVE_BUDGETS[stage][1]},
        "qualifying": bool(is_release_certified(report, ps)),
        "report": report.to_dict(),
        "seeds": {"held_out": HELD_OUT_SEED_HC if ps == "hardcore" else HELD_OUT_SEED_SC, "selection": selection_seeds},
        "independent_of_selection": True,
        "evaluation_digest": _digest({"boss": _evaluation_identity(encounter.boss_for_sim),
                                      "map": _evaluation_identity(encounter.map_eval_for_sim)}),
        "build_fingerprint": (xml_fingerprint(worker, plain_evaluation.pob_xml)
                              if worker is not None and getattr(plain_evaluation, "pob_xml", None)
                              else build_fingerprint(plain_evaluation)),
        "inputs": dict(inputs) if inputs else None,
        "from_cache": bool(report.from_cache),
        # The assessed build's own file, so the exact bytes that passed can be offered and rechecked.
        "assessed_code": (encode_pob_code(plain_evaluation.pob_xml)
                          if worker is not None and getattr(plain_evaluation, "pob_xml", None) else None),
    }


def problems(assessment: Any, *, role: str, manifest_id: str | None = None,
             reopened_fingerprint: dict[str, Any] | None = None, require_inputs: bool = True) -> list[str]:
    """Every reason this stored assessment cannot confer qualification for `role`. Empty means it can.

    `manifest_id` is the identity of the inputs in force now. `reopened_fingerprint` is taken from
    the final exported file. Pass both wherever a qualified claim is about to be made.
    """
    ps = normalize_playstyle(role)
    if assessment is None:
        return ["qualification_not_recorded"]
    if not isinstance(assessment, dict) or assessment.get("schema") != SCHEMA or not isinstance(assessment.get("report"), dict):
        return ["qualification_record_unreadable"]
    out: list[str] = []
    report = assessment["report"]
    stage = str(assessment.get("stage") or "")
    if assessment.get("role") != ps or report.get("playstyle") != ps:
        out.append(f"assessed_for_{assessment.get('role') or 'unrecorded'}_not_{ps}")
    if stage != report.get("stage"):
        out.append("stage_disagrees_with_report")
    if stage not in QUALIFYING_STAGES.get(ps, ()):
        out.append(f"stage_{stage or 'unrecorded'}_is_not_qualifying")
    known = set(CertificationReport.__dataclass_fields__)
    if set(report) - known:
        out.append("report_has_unknown_fields")
    elif stage in PROGRESSIVE_BUDGETS:
        out += [f"report_defect:{d}" for d in _record_defects(report, stage)]
        try:
            if not out and not is_release_certified(CertificationReport(**report), ps):
                out.append("not_release_certified")
        except TypeError:
            out.append("report_incomplete")
    if report.get("certified") is not True:
        out += [f"gate:{g}" for g in report.get("failed_gates") or ["not_certified"]]
    if assessment.get("qualifying") is not True and not out:
        out.append("recorded_as_not_qualifying")
    if assessment.get("independent_of_selection") is not True:
        out.append("not_marked_independent")
    inputs = assessment.get("inputs")
    if require_inputs:
        if not isinstance(inputs, dict) or not inputs.get("manifest_id"):
            out.append("assessed_without_a_manifest")
        elif manifest_id is not None and inputs.get("manifest_id") != manifest_id:
            out.append("assessed_under_other_inputs")
        elif inputs.get("historical"):
            out.append("assessed_in_a_historical_or_analysis_run")
    if reopened_fingerprint is not None:
        diff = fingerprint_differences(assessment.get("build_fingerprint"), reopened_fingerprint)
        if diff:
            out.append("assessment_is_for_a_different_build(" + ",".join(diff[:4]) + ")")
    return out


def summary(assessment: Any) -> dict[str, Any] | None:
    """The compact part of an assessment an export may show next to a claim."""
    if not isinstance(assessment, dict) or not isinstance(assessment.get("report"), dict):
        return None
    r = assessment["report"]
    keys = ("map_runs_requested", "map_runs_completed", "boss_runs_requested", "boss_runs_completed",
            "map_deathless_rate", "map_completion_rate", "boss_kill_rate", "boss_first_attempt_rate",
            "boss_deathless_rate", "mana_uptime", "failed_gates", "exposure", "sim_version", "cache_key")
    return {"role": assessment.get("role"), "stage": assessment.get("stage"), "seeds": assessment.get("seeds"),
            "inputs": assessment.get("inputs"), **{k: r.get(k) for k in keys}}


# --- claims on exported files ---------------------------------------------------------------------------

QUALIFIED_CLAIM, RESEARCH_CLAIM = "qualified", "research"
ROLE_VARIANTS = ("softcore", "hardcore")  # "balanced" and the default record are presentation aliases, never claims
PRICE_RELATIVE_TOLERANCE = 0.01


def _xml_items(xml: str | bytes) -> dict[str, Any]:
    from .artifact_check import structure

    return {"items": [{"slot": slot, "raw": raw} for slot, raw in (structure(xml).get("slots") or {}).items()]}


def _file_gate(worker: Any, xml: str | bytes, assessment: dict[str, Any], *, role: str, manifest_id: str | None,
               bases: dict[str, Any] | None, price: Any, assessed_price: Any,
               budget_divines: float | None) -> tuple[list[str], dict[str, Any]]:
    """Everything one exact file must satisfy to be called qualified. Returns (reasons, details)."""
    from .artifact_check import rare_witnesses

    reasons: list[str] = []
    details: dict[str, Any] = {}
    reopened = xml_fingerprint(worker, xml)
    if "error" in reopened:
        return ["reopen_failed:" + reopened["error"]], details
    reasons += [f"import:{p}" for p in reopened["import_problems"]]
    reasons += problems(assessment, role=role, manifest_id=manifest_id, reopened_fingerprint=reopened)
    if bases is not None:
        rares = rare_witnesses(_xml_items(xml), bases)
        reasons += [f"rare_witness:{r['slot']}:{r['state']}" for r in rares if r["state"] != "resolved"]
        details["rare_witnesses"] = {"rares": len(rares), "resolved": sum(r["state"] == "resolved" for r in rares)}
    else:
        reasons.append("rare_witness:no_base_catalogue")
    if not isinstance(price, (int, float)) or isinstance(price, bool):
        reasons.append("price:missing")
    elif assessed_price is None or abs(float(price) - float(assessed_price)) > max(0.05, PRICE_RELATIVE_TOLERANCE * abs(float(assessed_price))):
        reasons.append(f"price:exported_{price}_assessed_{assessed_price}")
    elif budget_divines is not None and float(price) > float(budget_divines) + 1e-9:
        reasons.append(f"price:over_budget_{price}>{budget_divines}")
    details["price"] = {"divines": price, "assessed_divines": assessed_price, "budget_divines": budget_divines,
                        "basis": "engine estimate, not a market quote"}
    details["reopened"] = {"artifact_id": reopened["artifact_id"], "stats": reopened["stats"],
                           **{k: reopened[k] for k in ("class", "ascendancy", "main_skill")}}
    return reasons, details


def _unique(reasons: list[str]) -> list[str]:
    seen: list[str] = []
    return [r for r in reasons if not (r in seen or seen.append(r))]


def export_claims(payload: dict[str, Any], sources: dict[str, Any], *, get_worker: Any, manifest_id: str | None,
                  unpinned_reason: str = "", blanket_reasons: tuple[str, ...] = (), bases: dict[str, Any] | None = None,
                  budget_divines: float | None = None) -> dict[str, dict[str, Any]]:
    """Decide, from final bytes, which exact files of each role variant may be called qualified.

    `sources` maps a role to the archive entry that variant was built from. A claim needs the entry
    to hold a full pass for that role under `manifest_id`, and the file on offer to be that same
    build: its stamp must match its bytes, PoB must reopen it without a problem, its numbers,
    sockets, gear and weapon sets must equal the assessed ones, every rare must have a legal affix
    witness and its price must be the assessed one, within budget.

    Two files are considered per role variant. The variant's own import code is the guide build the
    exporter derived. When that is not the assessed build, the assessed build's own file (stored with
    the assessment) is checked the same way and, if it passes, offered as `qualifiedArtifact` next to
    the guide, which stays research. Every variant record gets a `qualification` object either way.
    """
    from .artifact_check import artifact_id, decode_pob_code, section_digests, structure, verify_export

    findings: list[dict[str, str]] | None = None
    claims: dict[str, dict[str, Any]] = {}
    for name, row in [("default", payload)] + [(n, v) for n, v in (payload.get("variants") or {}).items() if isinstance(v, dict)]:
        row.pop("qualifiedArtifact", None)
        if name not in ROLE_VARIANTS:
            if name in ("default", "balanced"):
                row["qualification"] = {"claim": RESEARCH_CLAIM, "role": None, "reasons": ["alias_record_carries_no_claim"]}
            continue
        entry = sources.get(name)
        base = [r for r in (unpinned_reason, *blanket_reasons) if r]
        if entry is None:
            base.append("no_source_entry_for_role")
        else:
            from .qualification import role_qualification
            base += list(role_qualification(entry, role=name, manifest_id=manifest_id).reasons)
        art = row.get("artifact") if isinstance(row.get("artifact"), dict) else {}
        claim: dict[str, Any] = {"claim": RESEARCH_CLAIM, "role": name, "artifact_id": art.get("id"), "manifest_id": manifest_id}
        reasons = list(base) + ([] if row.get("pobCode") else ["no_import_code"])
        if not reasons:
            worker = get_worker()
            if findings is None:
                findings = verify_export(payload, worker)
            reasons += [f"{f['claim']}:{f['detail']}"[:200] for f in findings if f.get("variant") == name]
            if not reasons:
                more, details = _file_gate(worker, decode_pob_code(row["pobCode"]), entry.qualification, role=name,
                                           manifest_id=manifest_id, bases=bases, price=row.get("divines"),
                                           assessed_price=getattr(entry, "estimated_divines", None), budget_divines=budget_divines)
                reasons += more
                claim.update(details)
        claim["reasons"] = _unique(reasons)
        if not claim["reasons"]:
            claim["claim"] = QUALIFIED_CLAIM
            claim["assessment"] = summary(entry.qualification)
        elif not base and isinstance(entry.qualification.get("assessed_code"), str):
            # The guide is another build. Check the assessed build's own file and offer it if it stands.
            code = entry.qualification["assessed_code"]
            file_reasons: list[str] = []
            details: dict[str, Any] = {}
            try:
                xml = decode_pob_code(code)
                if artifact_id(xml) != (entry.qualification.get("build_fingerprint") or {}).get("artifact_id"):
                    file_reasons.append("artifact:stored file is not the assessed artifact")
            except Exception as exc:
                file_reasons.append(f"artifact:stored file does not decode:{type(exc).__name__}")
            if not file_reasons:
                price = getattr(entry, "estimated_divines", None)
                file_reasons, details = _file_gate(get_worker(), xml, entry.qualification, role=name, manifest_id=manifest_id,
                                                   bases=bases, price=price, assessed_price=price, budget_divines=budget_divines)
            if not file_reasons:
                row["qualifiedArtifact"] = {
                    "claim": QUALIFIED_CLAIM, "role": name, "pobCode": code, "manifest_id": manifest_id,
                    "artifact": {"id": artifact_id(xml), "sections": section_digests(structure(xml)), "variant": name},
                    "artifact_id": artifact_id(xml), "assessment": summary(entry.qualification),
                    "guide_variant_differs": claim["reasons"], **details,
                }
            else:
                claim["assessed_file_reasons"] = _unique(file_reasons)
        row["qualification"] = claim
        claims[name] = claim
    return claims


def claim_rows(bid: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per file a record makes a statement about: the guide variant and any assessed file."""
    out = []
    for name, row in (payload.get("variants") or {}).items():
        if not isinstance(row, dict) or name not in ROLE_VARIANTS:
            continue
        c = row.get("qualification") or {}
        out.append({"build": bid, "variant": name, "role": name, "file": "variant", "claim": c.get("claim"),
                    "reasons": c.get("reasons") or [], "artifact_id": c.get("artifact_id"),
                    "manifest_id": c.get("manifest_id"), "assessment": c.get("assessment")})
        q = row.get("qualifiedArtifact")
        if isinstance(q, dict):
            out.append({"build": bid, "variant": name, "role": name, "file": "assessed", "claim": q.get("claim"),
                        "reasons": [], "artifact_id": q.get("artifact_id"), "manifest_id": q.get("manifest_id"),
                        "assessment": q.get("assessment"), "guide_variant_differs": q.get("guide_variant_differs")})
    return out


def _stats_differ(recorded: dict[str, Any], reopened: dict[str, Any]) -> bool:
    keys = ("class", "ascendancy", "main_skill", "stats")
    return bool(fingerprint_differences({k: recorded.get(k) for k in keys}, {k: reopened.get(k) for k in keys}))


def check_site(data_dir: Any, worker: Any = None) -> list[str]:
    """Re-read a written export and report anything that claims qualification without the evidence.

    Checks the qualified list against every export record and the build index, recomputes each
    artifact identity from the stored import code and, with a worker, reopens each qualified file
    and compares it with the numbers its claim recorded.
    """
    from pathlib import Path

    from .artifact_check import artifact_id, decode_pob_code

    data_dir = Path(data_dir)
    out: list[str] = []
    try:
        listed = json.loads((data_dir / "qualified.json").read_text(encoding="utf-8"))
        index = json.loads((data_dir / "builds_index.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"site_unreadable:{type(exc).__name__}:{exc}"]
    expected = {(r["build"], r["variant"], r["file"]): r for r in listed.get("variants", ())}
    found: set[tuple[str, str, str]] = set()
    for path in sorted((data_dir / "exports").glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        bid = payload.get("id") or path.stem
        rows = [("default", payload)] + [(n, v) for n, v in (payload.get("variants") or {}).items() if isinstance(v, dict)]
        for name, row in rows:
            offers = [("variant", row.get("qualification"), row.get("pobCode"), (row.get("artifact") or {}).get("id")),
                      ("assessed", row.get("qualifiedArtifact"), (row.get("qualifiedArtifact") or {}).get("pobCode"),
                       ((row.get("qualifiedArtifact") or {}).get("artifact") or {}).get("id"))]
            for kind, claim, code, stamp in offers:
                tag = f"{bid}/{name}/{kind}"
                if not isinstance(claim, dict) or claim.get("claim") != QUALIFIED_CLAIM:
                    if (bid, name, kind) in expected:
                        out.append(f"{tag}:listed_but_export_makes_no_claim")
                    continue
                found.add((bid, name, kind))
                want = expected.get((bid, name, kind))
                if name not in ROLE_VARIANTS:
                    out.append(f"{tag}:alias_record_claims_qualification")
                if want is None:
                    out.append(f"{tag}:claims_qualification_but_is_not_listed")
                    continue
                try:
                    xml = decode_pob_code(code or "")
                    actual = artifact_id(xml)
                except Exception as exc:
                    out.append(f"{tag}:import_code_unreadable:{type(exc).__name__}")
                    continue
                if not (actual == claim.get("artifact_id") == want.get("artifact_id") == stamp
                        == (claim.get("reopened") or {}).get("artifact_id")):
                    out.append(f"{tag}:bytes_are_not_the_qualified_artifact")
                    continue
                if worker is not None:
                    reopened = xml_fingerprint(worker, xml)
                    if "error" in reopened or reopened.get("import_problems"):
                        out.append(f"{tag}:does_not_reopen_cleanly")
                    elif _stats_differ(claim.get("reopened") or {}, reopened):
                        out.append(f"{tag}:reopened_numbers_differ_from_the_claim")
        card = (index.get("builds") or {}).get(bid)
        roles = sorted(n for b, n, k in found if b == bid and k == "variant")
        files = sorted({n for b, n, k in found if b == bid})
        if card is None:
            if files:
                out.append(f"{bid}:qualified_export_has_no_index_card")
        else:
            if sorted(card.get("qualifiedRoles") or ()) != roles:
                out.append(f"{bid}:index_card_roles_{sorted(card.get('qualifiedRoles') or ())}_differ_from_exports_{roles}")
            if sorted(card.get("qualifiedFiles") or ()) != files:
                out.append(f"{bid}:index_card_files_{sorted(card.get('qualifiedFiles') or ())}_differ_from_exports_{files}")
    exported = {b for b, _, _ in found}
    for bid, card in (index.get("builds") or {}).items():
        if (card.get("qualifiedRoles") or card.get("qualifiedFiles")) and bid not in exported:
            out.append(f"{bid}:index_card_claims_qualification_without_an_export_claim")
        for ps, v in (card.get("variantsSummary") or {}).items():
            if isinstance(v, dict) and (v.get("qualification") or {}).get("claim") == QUALIFIED_CLAIM and (bid, ps, "variant") not in found:
                out.append(f"{bid}/{ps}:index_summary_claims_qualification_without_an_export_claim")
    out += [f"{b}/{n}/{k}:listed_but_missing_from_exports" for b, n, k in sorted(set(expected) - found)]
    return sorted(set(out))
