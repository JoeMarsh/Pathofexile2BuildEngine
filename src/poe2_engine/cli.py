"""CLI entry point for the Path of Exile 2 Build Engine."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.table import Table

from poe2_engine.audit import (
    audit_reference_pob,
    audit_site_exports,
    run_engine_mechanical_audit,
    scan_patch_special_cases,
)
from poe2_engine.config import BUDGET_TIERS, CACHE_DIR, OUTPUT_DIR
from poe2_engine.data_extractor import extract_all_data, load_game_data
from poe2_engine.economy import fetch_economy_snapshot, load_economy_snapshot
from poe2_engine.leveling import (
    default_poe2_build_planner_dir,
    save_leveling_report,
    solve_leveling_progression,
)
from poe2_engine.optimizer import run_endgame_optimization, save_optimization_outputs
from poe2_engine.pob_runtime import PoBWorker
from poe2_engine.pob_xml import load_xml_or_code
from poe2_engine.scoring import normalize_playstyle
from poe2_engine.setup_helper import bootstrap_pob2, get_engine_status
from poe2_engine.site_exporter import export_static_site
from poe2_engine.sim import simulate_build_suite
from poe2_engine.synergy import extract_ascendancy_granted_skills, get_synergy_graph
from poe2_engine.trainer import (
    ArchiveEntry,
    MAPElitesArchive,
    archive_path_for_budget,
    query_multi_category_elites,
    resolve_budget_list,
    resolve_goal_list,
    run_discovered_combo_promotion,
    save_multi_category_report,
    train_on_simulator,
)
from poe2_engine.tune_search import (
    VALID_SEARCH_BACKENDS,
    normalize_search_backend,
    resolve_search_backend,
    tune_entry,
)

app = typer.Typer(
    name="poe2-engine",
    help="Path of Exile 2 Build Generator & Optimizer backed by Headless Path of Building 2.",
    no_args_is_help=True,
)
console = Console()

_ACCEL_NOTICE_EMITTED = False
_PORTABLE_ACCEL_NOTICE = (
    "Note: running in portable Python mode "
    "(optional native accelerator not installed; run scripts/build_native_accel.py to build)."
)


def _maybe_emit_portable_accel_notice() -> None:
    """Emit a one-time stderr note when running CLI/UI without the optional native accelerator."""
    global _ACCEL_NOTICE_EMITTED
    if _ACCEL_NOTICE_EMITTED:
        return
    if "pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST"):
        return
    if sys.platform == "emscripten" or "pyodide" in sys.modules:
        return
    if os.environ.get("POE2_QUIET_ACCEL", "").strip().lower() in ("1", "true", "yes", "on"):
        return
    if os.environ.get("POE2_USE_RUST_ACCEL", "").strip().lower() in ("0", "false", "no", "off"):
        return
    try:
        from poe2_engine import native_accel

        available = native_accel.is_available()
    except Exception:
        available = False
    _ACCEL_NOTICE_EMITTED = True
    if not available:
        print(_PORTABLE_ACCEL_NOTICE, file=sys.stderr, flush=True)


@app.callback()
def _cli_startup() -> None:
    _maybe_emit_portable_accel_notice()


def _resolve_cli_backend(backend: str) -> tuple[str, str, str | None]:
    """Validate `--backend` / `POE2_SEARCH_BACKEND` and resolve fallback cleanly."""
    try:
        normalize_search_backend(backend)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--backend")
    eff, req, reason = resolve_search_backend(backend)
    if reason is not None:
        console.print(
            f"[yellow]Search backend '{req}' unavailable ({reason}); falling back cleanly to '{eff}'.[/yellow]"
        )
    return eff, req, reason


@app.command()
def extract() -> None:
    """Extract passive tree graph, classes/ascendancies, gems, bases, and uniques from PoB2."""
    with console.status("Booting headless PoB2 and extracting game data..."):
        res = extract_all_data(CACHE_DIR)
    counts = res.get("counts", {})
    console.print(
        f"[bold green]Extracted PoB2 tree {res.get('treeVersion')}[/bold green] into [cyan]{CACHE_DIR}[/cyan]\n"
        f"  Classes: {counts.get('classes')} | Active Gems: {counts.get('activeGems')} | "
        f"Supports: {counts.get('supportGems')} | Bases: {counts.get('bases')} | Uniques: {counts.get('uniques')}"
    )


@app.command()
def economy(
    league: str = typer.Option("Standard", help="PoE2 league name for poe.ninja economy snapshot."),
) -> None:
    """Fetch and cache live item/currency prices from poe.ninja PoE2 economy endpoints."""
    with console.status(f"Fetching poe.ninja economy snapshot for '{league}'..."):
        snap = fetch_economy_snapshot(league=league, cache_dir=CACHE_DIR)
    console.print(
        f"[bold green]Economy snapshot saved[/bold green] (source: [cyan]{snap.source}[/cyan])\n"
        f"  League: {snap.league} | Divine ≈ {snap.divine_in_exalts:.1f} Exalts | "
        f"Unique prices cached: {len(snap.unique_prices_divine)}"
    )


@app.command()
def catalog(
    skills_limit: int = typer.Option(25, help="Max sample active skills to show."),
) -> None:
    """List available PoE2 classes, ascendancies, and sample active skills from extracted PoB2 data."""
    gd = load_game_data()
    t = Table(title=f"PoE2 Classes & Ascendancies (Tree {gd.tree_version})")
    t.add_column("ID", justify="right")
    t.add_column("Class", style="bold cyan")
    t.add_column("Ascendancies")
    for cls in gd.classes.values():
        t.add_row(str(cls.id), cls.name, ", ".join(a.name for a in cls.ascendancies))
    console.print(t)
    console.print(
        f"\n[bold]Loaded:[/bold] {len(gd.nodes)} tree nodes, {len(gd.active_gems)} active/spirit gems, "
        f"{len(gd.support_gems)} supports, {len(gd.uniques)} uniques."
    )
    sample = [g for g in gd.active_gems if g.spirit_cost == 0][:skills_limit]
    console.print("[dim]Sample skills:[/dim] " + ", ".join(g.name for g in sample))


@app.command()
def evaluate(
    source: str = typer.Argument(..., help="Path to a PoB2 XML file, raw XML string, or PoB share code."),
) -> None:
    """Evaluate an existing PoB2 build (XML or share code) through Headless PoB2."""
    xml_text = load_xml_or_code(source)
    with console.status("Evaluating build in Headless PoB2..."):
        w = PoBWorker()
        try:
            res = w.evaluate_xml(xml_text)
        finally:
            w.close()
    if not res.ok:
        console.print(f"[bold red]Evaluation failed:[/bold red] {res.error}")
        raise typer.Exit(code=1)
    s = res.stats
    console.print(
        f"[bold green]{res.class_name} / {res.ascendancy_name}[/bold green] (Lv {res.character_level}) — "
        f"Main Skill: [cyan]{res.main_skill_name}[/cyan]\n"
        f"  Effective DPS: [bold]{s.effective_dps:,.1f}[/bold] | Speed: {s.speed:.2f}/s | Crit: {s.crit_chance:.1f}% (x{s.crit_multiplier:.2f})\n"
        f"  Life: {s.life:,.0f} | ES: {s.energy_shield:,.0f} | EHP: [bold]{s.total_ehp:,.0f}[/bold] | Spirit: {s.spirit_unreserved:.0f}/{s.spirit:.0f}\n"
        f"  Max Hit (Phys / Min Ele / Chaos): {s.phys_max_hit:,.0f} / {s.min_ele_max_hit:,.0f} / {s.chaos_max_hit:,.0f}\n"
        f"  Mitigation: Evade {s.evade_chance:.0f}% | Deflect {s.deflect_chance:.0f}% ({s.deflect_effect:.0f}% eff) | Block {s.block_chance:.0f}%\n"
        f"  Sustain: Life Regen {s.life_regen:.0f}/s | Leech {s.life_leech_rate:.0f} Life/s, {s.mana_leech_rate:.0f} Mana/s | Mana Regen {s.mana_regen:.0f}/s | ES Recharge {s.es_recharge_rate:.0f}/s ({s.es_recharge_delay:.2f}s)\n"
        f"  Resists (F/C/L/Ch): {s.fire_res:.0f}% / {s.cold_res:.0f}% / {s.lightning_res:.0f}% / {s.chaos_res:.0f}%\n"
        f"  Passives: {res.used_passives} (WS1: {res.weapon_set1_used}, WS2: {res.weapon_set2_used}) | Asc: {res.used_ascendancy}\n"
        f"  Attributes (Have / Req): Str {s.str_val:.0f}/{s.req_str:.0f} | Dex {s.dex_val:.0f}/{s.req_dex:.0f} | Int {s.int_val:.0f}/{s.req_int:.0f}"
    )


@app.command()
def optimize(
    top: int = typer.Option(5, help="Number of diverse top builds to produce."),
    budget: str = typer.Option(
        "league_start",
        help="Budget tier: ssf, super_budget, league_start, mid_game, or endgame.",
    ),
    ssf: bool = typer.Option(False, "--ssf", help="Solo Self-Found mode (pure craftable rares, 0 trade uniques)."),
    max_divines: Optional[float] = typer.Option(None, "--max-divines", help="Optional custom Divine Orb budget cap."),
    level: Optional[int] = typer.Option(None, "--level", help="Optional character level override (50-100, e.g. --level 95 on league_start or ssf to play a budget gear set to endgame; unlocks 8 Ascendancy pts at Lv >= 90)."),
    screen_limit: int = typer.Option(18, help="Max archetypes screened in Stage A."),
    refine_k: int = typer.Option(8, help="Top candidates promoted to Stage B deep optimization."),
    iterations: int = typer.Option(25, help="Simulated annealing passive tree steps per Stage B candidate."),
    class_name: Optional[str] = typer.Option(None, "--class", help="Optional class filter (e.g., Ranger)."),
    ascendancy: Optional[str] = typer.Option(None, help="Optional ascendancy filter (e.g., Deadeye)."),
    skill: Optional[str] = typer.Option(None, help="Optional main skill filter (e.g., Lightning Arrow)."),
    all_skills: bool = typer.Option(False, help="Enumerate all active skills instead of curated archetype seeds."),
    no_uniques: bool = typer.Option(False, "--no-uniques", help="Disable unique item synergy search."),
    no_weapon_sets: bool = typer.Option(False, "--no-weapon-sets", help="Disable dual weapon-set passive split."),
    league: str = typer.Option("Standard", help="League for cached economy pricing."),
) -> None:
    """Run Stage A + Stage B multi-archetype optimization to find the Top N builds."""
    eff_budget = "ssf" if ssf else budget
    if eff_budget not in BUDGET_TIERS:
        console.print(f"[red]Unknown budget '{eff_budget}'. Choose from: {', '.join(BUDGET_TIERS)}[/red]")
        raise typer.Exit(code=1)

    gd = load_game_data()
    econ = load_economy_snapshot(league=league, allow_network=False)

    with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}"), console=console) as prog:
        task_id = prog.add_task("Starting headless PoB2 optimizer...")

        def _cb(stage: str, cur: int, total: int, label: str) -> None:
            prefix = "Stage A Screening" if stage == "screen" else "Stage B Deep Opt"
            prog.update(task_id, description=f"[cyan]{prefix}[/cyan] [{cur}/{total}] {label}")

        winners = run_endgame_optimization(
            game_data=gd,
            economy=econ,
            budget_name=eff_budget,
            top_n=top,
            screen_limit=screen_limit,
            refine_top_k=refine_k,
            tree_iterations=iterations,
            class_filter=class_name,
            ascendancy_filter=ascendancy,
            skill_filter=skill,
            all_skills=all_skills,
            max_divines_override=max_divines,
            enable_uniques=not no_uniques and not ssf,
            enable_weapon_sets=not no_weapon_sets,
            progress_cb=_cb,
        )

    out_dir = save_optimization_outputs(winners, budget_name=eff_budget, out_dir=OUTPUT_DIR)

    table = Table(title=f"Top {len(winners)} PoE2 Builds ({eff_budget} — Pinnacle Boss Config)")
    table.add_column("#", justify="right")
    table.add_column("Niche", style="magenta")
    table.add_column("Ascendancy", style="bold cyan")
    table.add_column("Main Skill", style="bold")
    table.add_column("DPS", justify="right", style="green")
    table.add_column("EHP", justify="right")
    table.add_column("Phys/Ele MaxHit", justify="right")
    table.add_column("Budget / Uniques", justify="left")
    table.add_column("WS Split", justify="center")
    table.add_column("Score", justify="right", style="bold yellow")

    for b in winners:
        s = b.evaluation.stats
        u_names = ", ".join(u["name"] for u in b.gear_plan.equipped_uniques) if b.gear_plan.equipped_uniques else "Rares"
        bud = "SSF" if eff_budget == "ssf" else f"~{b.gear_plan.estimated_divines:.1f}d"
        ws_txt = f"{len(b.weapon_set1_nodes)}/{len(b.weapon_set2_nodes)}" if b.weapon_set2_nodes else "-"
        table.add_row(
            str(b.rank),
            b.niche,
            b.ascendancy.name,
            b.main_gem.name,
            f"{s.effective_dps:,.0f}",
            f"{s.total_ehp:,.0f}",
            f"{s.phys_max_hit:,.0f} / {s.min_ele_max_hit:,.0f}",
            f"{bud} ({u_names})",
            ws_txt,
            f"{b.score.overall:.1f}",
        )
    console.print(table)
    console.print(f"\n[bold green]Saved XML, PoB2 Share Codes, PoE2 .build JSON & report to:[/bold green] [cyan]{out_dir}[/cyan]")


@app.command()
def leveling(
    class_name: str = typer.Option(..., "--class", help="Class name (e.g., Ranger, Sorceress, Warrior)."),
    ascendancy: str = typer.Option(..., help="Target ascendancy (e.g., Deadeye, Stormweaver, Titan)."),
    skill: str = typer.Option(..., help="Target endgame skill (e.g., Lightning Arrow, Spark, Earthquake)."),
    iterations: int = typer.Option(12, help="Passive tree SA steps per checkpoint."),
    respec_penalty: float = typer.Option(0.35, help="Penalty per respecced passive node between checkpoints."),
    league: str = typer.Option("Standard", help="League for cached economy pricing."),
) -> None:
    """Solve a smooth Act 1 -> Maps leveling progression with gem unlocks and respec minimization."""
    gd = load_game_data()
    econ = load_economy_snapshot(league=league, allow_network=False)

    with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}"), console=console) as prog:
        task_id = prog.add_task("Solving leveling progression...")

        def _cb(cur: int, total: int, label: str) -> None:
            prog.update(task_id, description=f"[cyan]Stage C Leveling[/cyan] [{cur}/{total}] {label}")

        cps = solve_leveling_progression(
            game_data=gd,
            economy=econ,
            class_name=class_name,
            ascendancy_name=ascendancy,
            target_skill_name=skill,
            tree_iterations=iterations,
            respec_penalty=respec_penalty,
            progress_cb=_cb,
        )

    out_dir = save_leveling_report(
        class_name, ascendancy, skill, cps, out_dir=OUTPUT_DIR, tree_version=gd.tree_version
    )

    table = Table(title=f"Leveling Progression: {class_name}/{ascendancy} -> {skill}")
    table.add_column("Lv", justify="right")
    table.add_column("Stage", style="cyan")
    table.add_column("Active Skill", style="bold")
    table.add_column("Supports")
    table.add_column("Passives (Respec)", justify="right")
    table.add_column("DPS", justify="right", style="green")
    table.add_column("Life/ES", justify="right")
    table.add_column("EHP", justify="right")

    for r in cps:
        s = r.evaluation.stats
        table.add_row(
            str(r.checkpoint.level),
            r.checkpoint.label,
            r.active_gem.name + (f" (<- {r.pivoted_from})" if r.pivoted_from else ""),
            ", ".join(g.name for g in r.support_gems) or "-",
            f"{len(r.main_nodes)} ({r.respecced_nodes})",
            f"{s.effective_dps:,.0f}",
            f"{s.life:,.0f} / {s.energy_shield:,.0f}",
            f"{s.total_ehp:,.0f}",
        )
    console.print(table)
    console.print(f"\n[bold green]Saved leveling roadmap, PoE2 .build pack & unified PoB2 code to:[/bold green] [cyan]{out_dir}[/cyan]")


@app.command()
def guide(
    budget: str = typer.Option(
        "endgame",
        help="Trained archive budget tier to anchor Stage 6 to (ssf, super_budget, league_start, mid_game, endgame).",
    ),
    rank: int = typer.Option(1, help="Pick the #N ranked build from the trained archive when --ascendancy/--skill aren't specified."),
    class_name: Optional[str] = typer.Option(None, "--class", help="Optional class name (auto-inferred from archive when available)."),
    ascendancy: Optional[str] = typer.Option(None, help="Target ascendancy (e.g., 'Gemling Legionnaire', 'Witchhunter', 'Infernalist')."),
    skill: Optional[str] = typer.Option(None, help="Target endgame skill (e.g., 'Twister', 'Hexblast', 'Detonate Dead')."),
    iterations: int = typer.Option(12, help="Passive tree SA steps per leveling checkpoint."),
    respec_penalty: float = typer.Option(0.35, help="Penalty per respecced passive node between stages."),
    install_poe2: bool = typer.Option(
        False,
        "--install-poe2",
        help="Copy all 6 annotated .build loadouts directly into Documents\\My Games\\Path of Exile 2\\BuildPlanner\\.",
    ),
    one_button: bool = typer.Option(
        False,
        "--one-button",
        "--lazy",
        help="Generate a 1-button / lazy-build guide (anchors to the 1-button archive if available and strips manual debuff buttons).",
    ),
    league: str = typer.Option("Standard", help="League for cached economy pricing."),
) -> None:
    """Generate an Act 1 -> Endgame PoE2 in-game importable .build leveling pack + unified multi-stage PoB2 code."""
    gd = load_game_data()
    econ = load_economy_snapshot(league=league, allow_network=False)

    # Resolve target endgame elite from the trained archive (if available)
    endgame_entry = None
    arch_path = archive_path_for_budget(budget, one_button=one_button)
    if not arch_path.exists() and one_button:
        arch_path = archive_path_for_budget(budget, one_button=False)
    if arch_path.exists():
        arch = MAPElitesArchive(path=arch_path)
        pool = list(arch.archetypes.values())
        if ascendancy and skill:
            key_match = next(
                (e for e in pool if e.ascendancy_name.lower() == ascendancy.strip().lower() and e.main_skill.lower() == skill.strip().lower()),
                None,
            )
            endgame_entry = key_match
        elif not ascendancy and not skill and pool:
            ranked = sorted(pool, key=lambda e: e.fitness, reverse=True)
            idx = max(0, min(len(ranked) - 1, rank - 1))
            endgame_entry = ranked[idx]
        elif ascendancy and not skill and pool:
            sub = sorted([e for e in pool if e.ascendancy_name.lower() == ascendancy.strip().lower()], key=lambda e: e.fitness, reverse=True)
            if sub:
                endgame_entry = sub[max(0, min(len(sub) - 1, rank - 1))]
        elif skill and not ascendancy and pool:
            sub = sorted([e for e in pool if e.main_skill.lower() == skill.strip().lower()], key=lambda e: e.fitness, reverse=True)
            if sub:
                endgame_entry = sub[max(0, min(len(sub) - 1, rank - 1))]

    if endgame_entry is not None:
        eff_class = endgame_entry.class_name
        eff_asc = endgame_entry.ascendancy_name
        eff_skill = endgame_entry.main_skill
        console.print(
            f"[bold cyan]Anchoring Leveling Guide to trained '{budget}' elite:[/bold cyan] "
            f"[bold]{eff_class}/{eff_asc} — {eff_skill}[/bold] "
            f"(Endgame DPS: {endgame_entry.effective_dps:,.0f} | Fitness: {endgame_entry.fitness:.1f})"
        )
    else:
        if not ascendancy or not skill:
            console.print("[red]No matching trained archive entry found. Pass --class, --ascendancy, and --skill.[/red]")
            raise typer.Exit(code=1)
        eff_asc = ascendancy
        eff_skill = skill
        if class_name:
            eff_class = class_name
        else:
            found_cls = next((c.name for c in gd.classes.values() if any(a.name.lower() == eff_asc.lower() for a in c.ascendancies)), None)
            if not found_cls:
                console.print(f"[red]Could not infer class for ascendancy '{eff_asc}'. Pass --class.[/red]")
                raise typer.Exit(code=1)
            eff_class = found_cls

    with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}"), console=console) as prog:
        tid = prog.add_task("Building Act 1 -> Endgame importable leveling guide...")

        def _cb(cur: int, total: int, label: str) -> None:
            prog.update(tid, description=f"[cyan]Guide Builder[/cyan] [{cur}/{total}] {label}")

        cps = solve_leveling_progression(
            game_data=gd,
            economy=econ,
            class_name=eff_class,
            ascendancy_name=eff_asc,
            target_skill_name=eff_skill,
            tree_iterations=iterations,
            respec_penalty=respec_penalty,
            endgame_entry=endgame_entry,
            budget_name=budget,
            one_button=one_button,
            progress_cb=_cb,
        )

    out_dir = save_leveling_report(
        eff_class,
        eff_asc,
        eff_skill,
        cps,
        out_dir=OUTPUT_DIR,
        tree_version=gd.tree_version,
        install_to_poe2=install_poe2,
    )

    table = Table(title=f"PoE2 Importable Leveling Guide: {eff_class}/{eff_asc} -> {eff_skill}")
    table.add_column("Stage", justify="right")
    table.add_column("Lv", justify="right")
    table.add_column("Milestone", style="cyan")
    table.add_column("Active Skill", style="bold")
    table.add_column("Supports")
    table.add_column("Passives (Respec)", justify="right")
    table.add_column("DPS", justify="right", style="green")
    table.add_column("Life / ES", justify="right")
    table.add_column("EHP", justify="right")

    for i, r in enumerate(cps, start=1):
        s = r.evaluation.stats
        table.add_row(
            str(i),
            str(r.checkpoint.level),
            r.checkpoint.label,
            r.active_gem.name + (f" (<- {r.pivoted_from})" if r.pivoted_from else ""),
            ", ".join(g.name for g in r.support_gems) or "-",
            f"{len(r.main_nodes)} ({r.respecced_nodes})",
            f"{s.effective_dps:,.0f}",
            f"{s.life:,.0f} / {s.energy_shield:,.0f}",
            f"{s.total_ehp:,.0f}",
        )
    console.print(table)
    console.print(f"\n[bold green]Saved full guide + PoE2 .build pack + unified PoB2 share code to:[/bold green] [cyan]{out_dir}[/cyan]")
    console.print(f"  • PoE2 In-Game `.build` pack: [cyan]{out_dir / 'poe2_build_planner'}[/cyan]")
    console.print(f"  • Unified Multi-Stage PoB2 code: [cyan]{out_dir / 'unified_leveling_guide.pob.txt'}[/cyan]")
    if install_poe2:
        console.print(f"  • [bold green]Installed directly into PoE2 BuildPlanner:[/bold green] [cyan]{default_poe2_build_planner_dir()}[/cyan]")


@app.command()
def sim(
    source: str = typer.Argument(..., help="Path to a PoB2 XML file, raw XML string, or PoB share code."),
    boss_runs: int = typer.Option(12, help="Monte Carlo runs for Pinnacle Boss encounter."),
    map_runs: int = typer.Option(8, help="Monte Carlo runs for Juiced T15 Waystone map."),
    playstyle: str = typer.Option(
        "balanced",
        "--playstyle",
        "-p",
        help="Scoring & sim ruleset: 'softcore' (sc: zoom/DPS + 1 portal revive), 'balanced' (default all-rounder), or 'hardcore' (hc: strict zero-death tank).",
    ),
) -> None:
    """Simulate an existing PoB2 build against Pinnacle Bosses and Juiced T15 Waystone Maps."""
    xml_text = load_xml_or_code(source)
    gd = load_game_data()
    with console.status("Evaluating in PoB2 and running Boss + Map Combat Simulator..."):
        w = PoBWorker()
        try:
            res = w.evaluate_xml(xml_text)
        finally:
            w.close()
    if not res.ok:
        console.print(f"[bold red]Evaluation failed:[/bold red] {res.error}")
        raise typer.Exit(code=1)

    gem = gd.gems_by_name.get(res.main_skill_name)
    report = simulate_build_suite(res, main_gem=gem, boss_runs=boss_runs, map_runs=map_runs, playstyle=normalize_playstyle(playstyle))
    b = report.pinnacle_boss
    m = report.t15_map

    console.print(
        f"\n[bold cyan]{res.class_name} / {res.ascendancy_name}[/bold cyan] — [bold]{res.main_skill_name}[/bold] "
        f"(PoB DPS: {res.stats.effective_dps:,.0f} | EHP: {res.stats.total_ehp:,.0f})\n"
    )
    t = Table(title="PoE2 Boss & Map Combat Simulation")
    t.add_column("Encounter", style="bold")
    t.add_column("Clear / Kill Rate", justify="right")
    t.add_column("Survival Rate", justify="right")
    t.add_column("Avg Time", justify="right")
    t.add_column("Throughput / Sustain", justify="right")
    t.add_column("Sim Score", justify="right", style="bold yellow")

    t.add_row(
        b.encounter_name,
        f"{b.kill_rate * 100:.0f}%",
        f"{b.survival_rate * 100:.0f}%",
        f"{b.avg_ttk_seconds:.1f}s TTK",
        f"Mana {b.mana_uptime * 100:.0f}% | 1-shots: {b.one_shot_deaths}",
        f"{b.boss_score:.1f}",
    )
    t.add_row(
        m.map_name,
        f"{m.completion_rate * 100:.0f}%",
        f"{m.survival_rate * 100:.0f}%",
        f"{m.avg_clear_seconds:.1f}s",
        f"{m.maps_per_hour:.1f} maps/hr (cov {m.coverage_factor}x)",
        f"{m.map_score:.1f}",
    )
    console.print(t)
    console.print(
        f"[bold]Combined Sim Score:[/bold] {report.combined_sim_score:.1f} "
        f"(Bosser {report.bosser_sim_score:.1f} | Mapper {report.mapper_sim_score:.1f} | Tank {report.tank_sim_score:.1f})"
    )
    for note in report.notes:
        console.print(f"  [dim]• {note}[/dim]")


def _open_run(run_dir: Optional[Path], steam_dir: Optional[Path]):
    """Resume the pinned run in `run_dir`, or create it. None when no run folder was asked for."""
    if run_dir is None:
        if steam_dir is not None:
            raise typer.BadParameter("--steam-dir needs --run-dir")
        return None
    from .run_context import RunContext, RunError
    try:
        if steam_dir is not None:
            run = RunContext.open(run_dir, mode="production", steam=steam_dir)
        else:
            run = RunContext.open(run_dir, historical_reason="started from the CLI without validating the installed client")
    except RunError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    console.print(f"Run {run.run_id} · manifest {run.manifest_id} · {run.label}")
    return run


@app.command()
def train(
    search_policy: str = typer.Option(
        "current", "--search-policy",
        help="current, evolution, coverage, packages or hybrid. Experimental policies use separate archives.",
    ),
    search_seed: Optional[int] = typer.Option(None, "--search-seed", help="Seed the search RNG."),
    discovery_only: bool = typer.Option(False, "--discovery-only",
                                       help="Log discovery inputs and eligible proposals without training."),
    episodes: int = typer.Option(
        800,
        help="Training episodes per budget tier (200=~3m fast sweep, 400=~7m standard, 800=~13m recommended full meta).",
    ),
    budget: str = typer.Option(
        "league_start",
        help="Budget tier(s): ssf, super_budget, league_start, mid_game, endgame, comma-separated list, or 'all'.",
    ),
    ssf: bool = typer.Option(False, "--ssf", help="Solo Self-Found mode (pure craftable rares, 0 trade uniques)."),
    max_divines: Optional[float] = typer.Option(None, "--max-divines", help="Optional custom Divine Orb budget cap."),
    level: Optional[int] = typer.Option(None, "--level", help="Optional character level override (50-100, e.g. --level 95 on league_start or ssf to play a budget gear set to endgame; unlocks 8 Ascendancy pts at Lv >= 90)."),
    mode: str = typer.Option("seeded", help="Training start mode: 'seeded' (recommended: live PoB2 supports on ep 1) or 'from_zero'."),
    top: int = typer.Option(10, help="Number of top builds to export per tier."),
    iterations: int = typer.Option(40, help="Fast PoB2 passive tree SA steps per episode (40 activates 48-hop cross-tree SA + 10-hop Keystones)."),
    all_skills: bool = typer.Option(
        True,
        "--all-skills/--curated",
        help="Search ALL real PoE2 skills across ALL ascendancies (Day-0 meta discovery) vs curated class seeds.",
    ),
    crossover: bool = typer.Option(
        True,
        "--crossover/--no-crossover",
        help="Splice connected passive tree branches between strong same-class elites before SA.",
    ),
    workers: int = typer.Option(
        min(16, max(1, (os.cpu_count() or 4) // 2)),
        help="Parallel PoB2 LuaJIT worker processes across CPU cores (use 1 for single-threaded).",
    ),
    class_name: Optional[str] = typer.Option(None, "--class", help="Optional class filter."),
    ascendancy: Optional[str] = typer.Option(None, help="Optional ascendancy filter."),
    skill: Optional[str] = typer.Option(None, help="Optional skill filter."),
    no_uniques: bool = typer.Option(False, "--no-uniques", help="Disable unique item synergy search."),
    no_weapon_sets: bool = typer.Option(False, "--no-weapon-sets", help="Disable dual weapon-set passive split."),
    strict_single_hit: bool = typer.Option(
        False,
        "--strict-single-hit",
        help="Disable patch 0.5 multi-hit overlap multipliers (auto-disabled automatically on PoE2 1.0+ trees).",
    ),
    one_button: bool = typer.Option(
        False,
        "--one-button",
        "--lazy",
        help="One-Button / Lazy Build mode: searches only standalone 1-button, passive minion, totem, and auto-trigger builds with zero manual Curse/Mark/Combo buttons (uses passive Blasphemy aura when Spirit fits; saves to separate *_one_button.json archive).",
    ),
    playstyle: str = typer.Option(
        "balanced",
        "--playstyle",
        "-p",
        help="Playstyle ruleset: 'softcore' (sc: max DPS/zoom/maps-hr, 1 portal revive, separate *_sc.json archive), 'balanced' (default all-rounder), or 'hardcore' (hc: strict Max-Hit & zero-death tank, separate *_hc.json archive).",
    ),
    reset: bool = typer.Option(False, help="Reset the target MAP-Elites archive(s) before training."),
    use_combos: bool = typer.Option(
        True,
        "--use-combos/--no-use-combos",
        help="Automatically inject budget-legal Composable Mechanism & Legal-Exploit packages into the MAP-Elites queue.",
    ),
    seed_ratio: float = typer.Option(
        0.75,
        "--seed-ratio",
        help="Share of episodes seeded from Composable Mechanism/Exploit packages (default 0.75 = 75% mechanism packages + 25% pure breadth).",
    ),
    run_dir: Optional[Path] = typer.Option(None, "--run-dir",
        help="Private run folder. Pins inputs with a manifest and keeps every archive, cache, stream and output inside it."),
    steam_dir: Optional[Path] = typer.Option(None, "--steam-dir",
        help="With --run-dir: installed game folder used to validate the game index. Without it the run is labelled analysis."),
    backend: str = typer.Option(
        "auto",
        "--backend",
        envvar="POE2_SEARCH_BACKEND",
        help=f"Search backend ({', '.join(VALID_SEARCH_BACKENDS)}). Default 'auto' uses Wave-2 Python/CSR/ModDB; 'rust-native'/'gpu-megabatch' opt into the Zero-Lua 3-Tier Rust/GPU Funnel with live PoB2 certification.",
    ),
    batch_native: Optional[bool] = typer.Option(
        None,
        "--batch-native/--no-batch-native",
        help="Use Stage-3 Batched Multi-Archetype Native Scheduler (auto-enabled for rust-native/gpu-megabatch when poe2_patch_data.bin is present).",
    ),
    batch_size: int = typer.Option(
        128,
        "--batch-size",
        help="Archetypes per batch cycle when --batch-native is active (64..512).",
    ),
    league: str = typer.Option("Standard", help="League for cached economy pricing."),
) -> None:
    """Train persistent per-tier MAP-Elites archives in parallel (supports single tier, comma list, or --budget all)."""
    run = _open_run(run_dir, steam_dir)
    if mode not in ("seeded", "from_zero"):
        console.print("[red]--mode must be 'seeded' or 'from_zero'[/red]")
        raise typer.Exit(code=1)

    eff_backend, _, _ = _resolve_cli_backend(backend)
    try:
        target_budgets = ["ssf"] if ssf else resolve_budget_list(budget)
        eff_playstyle = normalize_playstyle(playstyle)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    from .discovery_scheduler import POLICIES
    if discovery_only and reset:
        raise typer.BadParameter("Cannot combine --discovery-only with --reset")
    if search_policy not in POLICIES:
        raise typer.BadParameter(f"Select one of {', '.join(POLICIES)}", param_hint="--search-policy")
    run_cache = run.cache_dir if run is not None else CACHE_DIR
    gd = load_game_data(run_cache, auto_extract=False) if run is not None else load_game_data()
    econ = load_economy_snapshot(league=league, cache_dir=run_cache, allow_network=False)

    for tier_idx, eff_budget in enumerate(target_budgets, start=1):
        archive = archive_path_for_budget(eff_budget, run_cache, one_button, eff_playstyle)
        if search_policy != "current":
            partition = Path(search_policy) / eff_playstyle / archive.stem
            archive = run_cache / "experiments" / partition / archive.name
        console.print(f"Discovery log {archive.with_suffix('.discovery.jsonl')}")
        with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}"), console=console) as prog:
            action = "Previewing proposals" if discovery_only else f"Booting {workers} workers"
            tid = prog.add_task(f"[{tier_idx}/{len(target_budgets)}] {action} for '{eff_budget}'...")

            def _cb(cur: int, total: int, label: str, _b: str = eff_budget, _ti: int = tier_idx) -> None:
                prog.update(tid, description=f"[cyan][{_ti}/{len(target_budgets)} {_b}] Ep [{cur}/{total}][/cyan] {label}")

            summary = train_on_simulator(
                game_data=gd,
                economy=econ,
                episodes=episodes,
                budget_name=eff_budget,
                top_n=top,
                tree_iterations=iterations,
                mode=mode,
                class_filter=class_name,
                ascendancy_filter=ascendancy,
                skill_filter=skill,
                all_skills=all_skills,
                reset_archive=reset,
                workers=workers,
                max_divines_override=max_divines,
                enable_uniques=not no_uniques and eff_budget != "ssf",
                enable_weapon_sets=not no_weapon_sets,
                enable_crossover=crossover,
                strict_single_hit=strict_single_hit,
                one_button=one_button,
                playstyle=eff_playstyle,
                char_level_override=level,
                use_discovered_combos=use_combos,
                mechanism_seed_ratio=seed_ratio,
                progress_cb=_cb,
                search_policy=search_policy,
                rng_seed=search_seed,
                discovery_only=discovery_only,
                run=run,
                backend=eff_backend,
                **(
                    {"batch_native": batch_native, "batch_size": batch_size}
                    if batch_native is not None or batch_size != 128
                    else {}
                ),
            )

        if discovery_only:
            info = summary.discovery or {}
            console.print(f"{info.get('eligible')} eligible combinations, {info.get('proposals')} proposals. "
                          f"Mechanism cache {info.get('cache', {}).get('status', 'unchecked')}. "
                          "No training episodes ran.")
            continue
        if summary.discovery:
            counts = summary.discovery["review_leads"]
            console.print(f"Mechanics review found {len(counts)} distinct leads in the training log. "
                          f"Inventory errors {summary.discovery['inventory_errors']}.")
            if counts:
                console.print("Most frequent leads " + ", ".join(
                    f"{key} ({n})" for key, n in sorted(counts.items(), key=lambda pair: -pair[1])[:5]))
        eps_sec = summary.episodes_run / max(0.1, summary.elapsed_seconds)
        ps_prefix = f"{eff_playstyle}/" if eff_playstyle != "balanced" else ""
        scope_lbl = ps_prefix + ("1-button/" if one_button else "") + ("all-skills" if all_skills else "curated")
        table = Table(
            title=f"MAP-Elites Top {len(summary.top_elites)} ({mode}/{scope_lbl}, {eff_budget}, {summary.workers_used} workers, "
            f"{summary.elapsed_seconds:.1f}s @ {eps_sec:.2f} ep/s) — "
            f"{summary.total_archive_episodes} total eps | {summary.cells_filled} cells | {summary.archetypes_explored} archetypes"
        )
        table.add_column("Niche", style="magenta")
        table.add_column("Ascendancy", style="bold cyan")
        table.add_column("Skill", style="bold")
        table.add_column("Cell", style="dim")
        table.add_column("PoB DPS", justify="right", style="green")
        table.add_column("Boss Kill / TTK", justify="right")
        table.add_column("Mana / Deflect", justify="right")
        table.add_column("T15 Maps/hr", justify="right")
        table.add_column("Uniques / WS", justify="left")
        table.add_column("Fitness", justify="right", style="bold yellow")

        for niche, e in summary.top_elites:
            u_txt = ", ".join(u["name"] for u in e.equipped_uniques) if e.equipped_uniques else ("SSF" if eff_budget == "ssf" else "Rares")
            ws_txt = f"WS {len(e.weapon_set1_nodes)}/{len(e.weapon_set2_nodes)}" if e.weapon_set2_nodes else "Unified"
            table.add_row(
                niche,
                e.ascendancy_name,
                e.main_skill,
                e.behavior_cell,
                f"{e.effective_dps:,.0f}",
                f"{e.pinnacle_kill_rate * 100:.0f}% / {e.pinnacle_ttk:.1f}s",
                f"{e.mana_uptime * 100:.0f}% / {e.deflect_chance:.0f}%",
                f"{e.maps_per_hour:.1f}",
                f"{u_txt} | {ws_txt}",
                f"{e.fitness:.1f}",
            )
        console.print(table)
        if summary.export_dir:
            console.print(f"[bold green]Exported '{eff_budget}' Top {len(summary.top_elites)} builds to:[/bold green] [cyan]{summary.export_dir}[/cyan]\n")


@app.command()
def best(
    budgets: str = typer.Option(
        "all",
        help="Comma-separated budget categories (e.g., 'league_start,endgame', 'ssf,mid_game', 'super_budget', or 'all').",
    ),
    goals: str = typer.Option(
        "mapping,bossing",
        help="Comma-separated playstyle goals (bossing, mapping, tank, value, dps, all_rounder, or 'all').",
    ),
    match: str = typer.Option(
        "all",
        help="Cross-tier matching mode: 'all' (archetype must excel across ALL listed budgets, e.g. league_start->endgame) or 'any' (union pool).",
    ),
    top: int = typer.Option(5, help="Number of top builds to return."),
    class_name: Optional[str] = typer.Option(None, "--class", help="Optional class filter."),
    ascendancy: Optional[str] = typer.Option(None, help="Optional ascendancy filter."),
    skill: Optional[str] = typer.Option(None, help="Optional main skill filter."),
    unique_skills: bool = typer.Option(
        False,
        "--unique-skills",
        help="Show only the #1 best ascendancy per distinct Main Skill (tier-list overview mode).",
    ),
    one_button: bool = typer.Option(
        False,
        "--one-button",
        "--lazy",
        help="One-Button / Lazy Build view: queries dedicated 1-button archives if trained, or filters standard archives to true 1-button-viable skills.",
    ),
    playstyle: str = typer.Option(
        "balanced",
        "--playstyle",
        "-p",
        help="Playstyle view: 'softcore' (sc), 'balanced' (default), or 'hardcore' (hc). Reads dedicated SC/HC archives if trained, or instantly re-ranks Balanced archive with SC/HC weights.",
    ),
    export: bool = typer.Option(False, "--export", help="Also export PoB2 XML, Share Codes & .build JSON for each matched tier."),
    league: str = typer.Option("Standard", help="League for cached economy pricing when exporting."),
) -> None:
    """Find the best builds combining MULTIPLE budget tiers and playstyle goals from trained MAP-Elites archives."""
    try:
        b_list = resolve_budget_list(budgets)
        g_list = resolve_goal_list(goals)
        eff_playstyle = normalize_playstyle(playstyle)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    if match not in ("all", "any"):
        console.print("[red]--match must be 'all' or 'any'[/red]")
        raise typer.Exit(code=1)

    matches = query_multi_category_elites(
        budgets=b_list,
        goals=g_list,
        top_n=top,
        match_mode=match,
        class_filter=class_name,
        ascendancy_filter=ascendancy,
        skill_filter=skill,
        diverse=True,
        unique_skills=unique_skills,
        one_button=one_button,
        playstyle=eff_playstyle,
    )
    if not matches:
        hint_flag = " --one-button" if one_button else ""
        console.print(
            f"[yellow]No trained archive entries found matching budgets={','.join(b_list)} (match={match}). "
            f"Run `poe2-engine train --budget {','.join(b_list)}{hint_flag}` first.[/yellow]"
        )
        raise typer.Exit(code=0)

    mode_lbl = " [1-Button / Lazy]" if one_button else ""
    table = Table(
        title=f"Best PoE2 Builds{mode_lbl} — Budgets: {', '.join(b_list)} ({match}) | Goals: {', '.join(g_list)}"
    )
    table.add_column("#", justify="right")
    table.add_column("Ascendancy", style="bold cyan")
    table.add_column("Main Skill", style="bold")
    table.add_column("Tier Breakdown (DPS | Maps/hr | Mana | Score)")
    table.add_column("Combined", justify="right", style="bold yellow")

    for m in matches:
        parts = []
        for bname, e in m.entries_by_tier.items():
            parts.append(
                f"[cyan]{bname}[/cyan]: {e.effective_dps:,.0f} DPS | {e.maps_per_hour:.1f} m/hr | "
                f"{e.mana_uptime*100:.0f}% mana | sc {m.per_tier_scores.get(bname, 0.0):.1f}"
            )
        table.add_row(
            str(m.rank),
            f"{m.class_name}/{m.ascendancy_name}",
            m.main_skill,
            "\n".join(parts),
            f"{m.combined_score:.1f}",
        )
    console.print(table)

    gd = load_game_data() if export else None
    econ = load_economy_snapshot(league=league, allow_network=False) if export else None
    out_dir = save_multi_category_report(
        matches,
        budgets_label=",".join(b_list),
        goals_label=",".join(g_list),
        game_data=gd,
        economy=econ,
        export_pob=export,
    )
    console.print(f"\n[bold green]Saved multi-category report{' + PoB2 exports' if export else ''} to:[/bold green] [cyan]{out_dir}[/cyan]")


@app.command()
def combos(
    skill: Optional[str] = typer.Option(None, "--skill", help="Optional substring filter on main skill name."),
    top: int = typer.Option(35, help="Maximum number of Producer -> Consumer combos to display."),
    ascendancy_skills: bool = typer.Option(
        False,
        "--ascendancy-skills",
        help="Also list all ascendancy-granted offensive/minion main skills parsed from PoB2's tree.",
    ),
) -> None:
    """Inspect the live PoB2-parsed Producer -> Consumer 2-skill combo graph (patch-agnostic, works on Day 0 of 1.0)."""
    gd = load_game_data()
    sg = get_synergy_graph(gd)
    pairs = sg.list_combos(skill_filter=skill, limit=max(1, top))
    table = Table(title=f"PoE2 Producer -> Consumer Synergy Graph (tree {gd.tree_version}, {len(pairs)} pairs)")
    table.add_column("Main Skill", style="bold cyan")
    table.add_column("Partner Skill", style="bold green")
    table.add_column("Mechanic", style="magenta")
    table.add_column("Role")
    table.add_column("Co-DPS", justify="center")
    table.add_column("Rot Mult", justify="right")
    table.add_column("Earned PoB2 Config", style="dim")

    for p in pairs:
        table.add_row(
            p.main_skill,
            p.partner_skill,
            p.mechanic,
            p.role,
            "Yes" if p.include_partner_in_full_dps else "Enabler",
            f"{p.rotation_dps_mult:.2f}x",
            ", ".join(f"{k}={v}" for k, v in p.earned_config.items()) or "-",
        )
    console.print(table)

    if ascendancy_skills:
        granted = extract_ascendancy_granted_skills(gd)
        gtab = Table(title=f"Ascendancy-Granted Main Skills ({len(granted)})")
        gtab.add_column("Ascendancy", style="bold cyan")
        gtab.add_column("Granted Skill", style="bold")
        gtab.add_column("Node ID", justify="right", style="dim")
        for (aname, sname), nid in sorted(granted.items()):
            gtab.add_row(aname, sname, str(nid))
        console.print(gtab)


@app.command("discover-combos")
def discover_combos_cmd(
    budget: str = typer.Option(
        "endgame",
        "--budget",
        help="Target budget tier for combo legality & optional MAP-Elites promotion (league_start, mid_game, endgame).",
    ),
    playstyle: str = typer.Option(
        "balanced",
        "--playstyle",
        "-p",
        help="Playstyle ruleset for MAP-Elites promotion: 'softcore', 'balanced', or 'hardcore'.",
    ),
    workers: int = typer.Option(16, "--workers", help="Parallel Headless PoB2 worker processes."),
    max_probes: int = typer.Option(1200, "--max-probes", help="Maximum black-box superadditivity candidate probes."),
    top: int = typer.Option(40, "--top", help="Top discovered combo blueprints to keep & save."),
    min_synergy: float = typer.Option(1.18, "--min-synergy", help="Minimum measured superadditivity ratio (e.g. 1.18 = +18% multiplicative)."),
    promote: bool = typer.Option(
        True,
        "--promote/--no-promote",
        help="Run full MAP-Elites optimization on discovered blueprints and merge genuine winners into the archive.",
    ),
    episodes_per_combo: int = typer.Option(3, "--episodes-per-combo", help="Full MAP-Elites episodes per blueprint during promotion."),
    iterations: int = typer.Option(55, "--iterations", help="Passive tree SA iterations per promotion episode."),
    league: str = typer.Option("Standard", "--league", help="League for cached economy pricing."),
) -> None:
    """Discover emergent PoE2 Unique/Keystone/Stat-Stacker combos via fast black-box PoB2 probing & auto-promote winners."""
    from poe2_engine.combo_discovery import DISCOVERED_COMBOS_FILENAME, discover_combos

    try:
        eff_budget = resolve_budget_list(budget)[0]
        eff_playstyle = normalize_playstyle(playstyle)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    gd = load_game_data()
    econ = load_economy_snapshot(league=league, allow_network=False)

    with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}"), console=console) as prog:
        tid = prog.add_task(f"Probing up to {max_probes} PoE2 combo interactions across {workers} workers...")

        def _disc_cb(cur: int, total: int, label: str) -> None:
            prog.update(tid, description=f"[cyan]Combo Probe [{cur}/{total}][/cyan] {label}")

        blueprints = discover_combos(
            game_data=gd,
            economy=econ,
            budget_name=eff_budget,
            workers=workers,
            max_probes=max_probes,
            top_k=top,
            min_synergy=min_synergy,
            cache_dir=CACHE_DIR,
            progress_cb=_disc_cb,
        )

    if not blueprints:
        console.print(
            f"[yellow]No combos cleared min_synergy={min_synergy:.2f}x within {max_probes} probes ({eff_budget}).[/yellow]"
        )
        raise typer.Exit(code=0)

    promo_res: dict[str, object] | None = None
    promoted_ids: set[str] = set()
    results_by_id: dict[str, dict[str, object]] = {}
    if promote:
        with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}"), console=console) as prog:
            pid = prog.add_task(
                f"Promoting {len(blueprints)} combo blueprints ({episodes_per_combo} eps × {iterations} SA) into '{eff_budget}' archive..."
            )

            def _promo_cb(cur: int, total: int, label: str) -> None:
                prog.update(pid, description=f"[magenta]MAP-Elites Promote [{cur}/{total}][/magenta] {label}")

            promo_res = run_discovered_combo_promotion(
                blueprints=blueprints,
                game_data=gd,
                economy=econ,
                budget_name=eff_budget,
                playstyle=eff_playstyle,
                workers=workers,
                iterations=iterations,
                episodes_per_combo=episodes_per_combo,
                cache_dir=CACHE_DIR,
                progress_cb=_promo_cb,
            )
            promoted_ids = set(promo_res.get("promoted_ids") or ())
            results_by_id = dict(promo_res.get("results_by_id") or {})

    table = Table(
        title=f"Engine-Discovered PoE2 Combos ({eff_budget} / {eff_playstyle} — {len(blueprints)} found)"
    )
    table.add_column("Label", style="bold yellow")
    table.add_column("Ascendancy", style="bold cyan")
    table.add_column("Skill", style="bold")
    table.add_column("Pieces")
    table.add_column("Synergy", justify="right", style="magenta")
    table.add_column("DPS Lift", justify="right", style="green")
    table.add_column("Promoted?", justify="center")

    for bp in blueprints:
        pieces_txt = " + ".join(bp.pieces) if bp.pieces else " + ".join(
            [*bp.locked_uniques, *bp.locked_keystones, *bp.locked_supports]
            + ([bp.stat_axis] if bp.stat_axis else [])
        )
        if not promote:
            prom_txt = "[dim]Skipped[/dim]"
        elif bp.id in promoted_ids:
            rec = results_by_id.get(bp.id) or {}
            fit_v = rec.get("fitness")
            prom_txt = f"[bold green]✓ YES[/bold green]" + (f" ({float(fit_v):.1f})" if fit_v is not None else "")
        elif bp.id in results_by_id:
            rec = results_by_id.get(bp.id) or {}
            fit_v = rec.get("fitness")
            prom_txt = f"[dim]No[/dim]" + (f" [dim]({float(fit_v):.1f})[/dim]" if fit_v is not None else "")
        else:
            prom_txt = "[dim]Budget/N/A[/dim]"

        table.add_row(
            bp.label,
            bp.ascendancy_name,
            bp.main_skill,
            pieces_txt or "-",
            f"{bp.synergy_ratio:.2f}×",
            f"{bp.dps_lift:.2f}×",
            prom_txt,
        )
    console.print(table)
    console.print(
        f"\n[bold green]Saved {len(blueprints)} combo blueprint(s) to:[/bold green] "
        f"[cyan]{CACHE_DIR / DISCOVERED_COMBOS_FILENAME}[/cyan]"
    )
    if promo_res is not None:
        console.print(
            f"[bold magenta]MAP-Elites Promotion:[/bold magenta] "
            f"[bold green]{promo_res.get('promoted_count', 0)}/{promo_res.get('tested_count', 0)}[/bold green] "
            f"won their archive cell ({promo_res.get('episodes_run', 0)} eps in {promo_res.get('elapsed_seconds', 0)}s) → "
            f"[cyan]{promo_res.get('archive_path')}[/cyan]"
        )


@app.command()
def build(
    class_name: Optional[str] = typer.Option(
        None,
        "--class",
        "-c",
        help="Find the best build(s) & Ascendancy for a single base Class (e.g. 'Ranger', 'Witch', 'Monk', 'Sorceress', 'Mercenary', 'Warrior', 'Huntress', 'Druid').",
    ),
    ascendancy: Optional[str] = typer.Option(
        None,
        "--ascendancy",
        "-a",
        help="Find the best build(s) for a specific Ascendancy (e.g. 'Deadeye', 'Martial Artist', 'Disciple of Varashta').",
    ),
    skill: Optional[str] = typer.Option(
        None,
        "--skill",
        "-s",
        help="Find the best build(s) & Ascendancy for a specific Skill (e.g. 'Lightning Arrow', 'Ice Shot', 'Whirling Assault').",
    ),
    budget: str = typer.Option(
        "endgame",
        help="Target budget tier: ssf, super_budget, league_start, mid_game, endgame.",
    ),
    level: Optional[int] = typer.Option(None, "--level", help="Optional character level override (50-100, e.g. --level 95 on a 2-Div or SSF budget)."),
    one_button: bool = typer.Option(
        False,
        "--one-button",
        "--lazy",
        help="One-Button / Lazy Build mode (standalone 1-button skills + passive Blasphemy aura, zero manual debuff buttons).",
    ),
    playstyle: str = typer.Option(
        "balanced",
        "--playstyle",
        "-p",
        help="Playstyle ruleset: 'softcore' (sc), 'balanced' (default), or 'hardcore' (hc).",
    ),
    from_archive: bool = typer.Option(
        False,
        "--from-archive",
        help="Instant (<50ms) lookup from existing trained archive instead of running a focused PoB2 discovery sweep.",
    ),
    episodes: Optional[int] = typer.Option(
        None,
        help="Focused episodes to run (smart defaults: 100 for a Class, 80 for an Ascendancy, 46 for a Skill across all 23 ascendancies, 24 for Class+Skill, 12 for Ascendancy+Skill).",
    ),
    iterations: int = typer.Option(32, help="Passive tree SA steps per episode."),
    top: int = typer.Option(5, help="Number of top matching builds to return & export."),
    workers: int = typer.Option(
        min(16, max(1, (os.cpu_count() or 4) // 2)),
        help="Parallel PoB2 LuaJIT worker processes.",
    ),
    guide: bool = typer.Option(
        False,
        "--guide",
        help="Also generate an Act 1 -> Endgame importable .build leveling guide for the #1 winner.",
    ),
    install_poe2: bool = typer.Option(
        False,
        "--install-poe2",
        help="When --guide is set, copy all 6 .build files directly into PoE2's BuildPlanner folder.",
    ),
    use_combos: bool = typer.Option(
        True,
        "--use-combos/--no-use-combos",
        help="Automatically inject budget-legal Composable Mechanism & Legal-Exploit packages into the MAP-Elites queue.",
    ),
    seed_ratio: float = typer.Option(
        0.75,
        "--seed-ratio",
        help="Share of episodes seeded from Composable Mechanism/Exploit packages (default 0.75 = 75% mechanism packages + 25% pure breadth).",
    ),
    league: str = typer.Option("Standard", help="League for cached economy pricing."),
) -> None:
    """Find the best build for a single Class, single Ascendancy, OR single Skill (or any combination)."""
    if not class_name and not ascendancy and not skill:
        console.print("[red]Specify at least one of --class, --ascendancy, or --skill (e.g. `poe2-engine build --class Ranger`, `--ascendancy Deadeye`, or `--skill \"Lightning Arrow\"`).[/red]")
        raise typer.Exit(code=1)

    try:
        eff_budget = resolve_budget_list(budget)[0]
        eff_playstyle = normalize_playstyle(playstyle)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    target_desc = " / ".join(x for x in (class_name, ascendancy, skill) if x)
    mode_lbl = (f" [{eff_playstyle.title()}]" if eff_playstyle != "balanced" else "") + (" [1-Button]" if one_button else "")

    if from_archive:
        matches = query_multi_category_elites(
            budgets=[eff_budget],
            goals=["all_rounder"],
            top_n=top,
            match_mode="any",
            class_filter=class_name,
            ascendancy_filter=ascendancy,
            skill_filter=skill,
            diverse=True,
            unique_skills=False,
            one_button=one_button,
            playstyle=eff_playstyle,
        )
        if not matches:
            console.print(
                f"[yellow]No archived '{eff_budget}' builds found for {target_desc}{mode_lbl}. "
                f"Re-run without --from-archive to run a focused PoB2 discovery sweep.[/yellow]"
            )
            raise typer.Exit(code=0)

        table = Table(title=f"Best Archived Builds for {target_desc}{mode_lbl} ({eff_budget})")
        table.add_column("#", justify="right")
        table.add_column("Ascendancy", style="bold cyan")
        table.add_column("Main Skill", style="bold")
        table.add_column("PoB DPS", justify="right", style="green")
        table.add_column("Boss Kill / TTK", justify="right")
        table.add_column("T15 Maps/hr", justify="right")
        table.add_column("Fitness", justify="right", style="bold yellow")
        for m in matches:
            e = m.primary_entry
            table.add_row(
                str(m.rank),
                f"{e.class_name}/{e.ascendancy_name}",
                e.main_skill,
                f"{e.effective_dps:,.0f}",
                f"{e.pinnacle_kill_rate * 100:.0f}% / {e.pinnacle_ttk:.1f}s",
                f"{e.maps_per_hour:.1f}",
                f"{e.fitness:.1f}",
            )
        console.print(table)
        winner_entry = matches[0].primary_entry
    else:
        gd = load_game_data()
        econ = load_economy_snapshot(league=league, allow_network=False)
        if episodes is not None:
            eff_eps = episodes
        elif ascendancy and skill:
            eff_eps = 12
        elif class_name and skill:
            eff_eps = 24
        elif skill:
            eff_eps = 46
        elif ascendancy:
            eff_eps = 80
        else:
            eff_eps = 100

        with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}"), console=console) as prog:
            tid = prog.add_task(f"Searching best {target_desc}{mode_lbl} ({eff_budget}) across {workers} workers...")

            def _cb(cur: int, total: int, label: str) -> None:
                prog.update(tid, description=f"[cyan][{target_desc}] Ep [{cur}/{total}][/cyan] {label}")

            summary = train_on_simulator(
                game_data=gd,
                economy=econ,
                episodes=eff_eps,
                budget_name=eff_budget,
                top_n=top,
                tree_iterations=iterations,
                mode="seeded",
                class_filter=class_name,
                ascendancy_filter=ascendancy,
                skill_filter=skill,
                all_skills=True,
                workers=workers,
                enable_uniques=eff_budget != "ssf",
                enable_weapon_sets=True,
                enable_crossover=True,
                one_button=one_button,
                playstyle=eff_playstyle,
                char_level_override=level,
                use_discovered_combos=use_combos,
                mechanism_seed_ratio=seed_ratio,
                progress_cb=_cb,
            )

        table = Table(
            title=f"Best Builds for {target_desc}{mode_lbl} ({eff_budget}, {summary.episodes_run} eps in {summary.elapsed_seconds:.1f}s)"
        )
        table.add_column("Niche", style="magenta")
        table.add_column("Ascendancy", style="bold cyan")
        table.add_column("Main Skill", style="bold")
        table.add_column("PoB DPS", justify="right", style="green")
        table.add_column("Boss Kill / TTK", justify="right")
        table.add_column("Mana / Deflect", justify="right")
        table.add_column("T15 Maps/hr", justify="right")
        table.add_column("Fitness", justify="right", style="bold yellow")
        for niche, e in summary.top_elites:
            table.add_row(
                niche,
                e.ascendancy_name,
                e.main_skill,
                f"{e.effective_dps:,.0f}",
                f"{e.pinnacle_kill_rate * 100:.0f}% / {e.pinnacle_ttk:.1f}s",
                f"{e.mana_uptime * 100:.0f}% / {e.deflect_chance:.0f}%",
                f"{e.maps_per_hour:.1f}",
                f"{e.fitness:.1f}",
            )
        console.print(table)
        if summary.export_dir:
            console.print(f"[bold green]Exported PoB2 XML, share codes & .build files to:[/bold green] [cyan]{summary.export_dir}[/cyan]")
        winner_entry = summary.top_elites[0][1] if summary.top_elites else None

    if guide and winner_entry is not None:
        gd = load_game_data()
        econ = load_economy_snapshot(league=league, allow_network=False)
        with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}"), console=console) as prog:
            tid = prog.add_task(f"Generating Act 1 -> Endgame guide for {winner_entry.ascendancy_name} {winner_entry.main_skill}...")
            cps = solve_leveling_progression(
                game_data=gd,
                economy=econ,
                class_name=winner_entry.class_name,
                ascendancy_name=winner_entry.ascendancy_name,
                target_skill_name=winner_entry.main_skill,
                tree_iterations=8,
                endgame_entry=winner_entry,
                budget_name=eff_budget,
                one_button=one_button,
                progress_cb=lambda c, t, l: prog.update(tid, description=f"[cyan]Guide [{c}/{t}][/cyan] {l}"),
            )
        g_dir = save_leveling_report(
            winner_entry.class_name,
            winner_entry.ascendancy_name,
            winner_entry.main_skill,
            cps,
            out_dir=OUTPUT_DIR,
            tree_version=gd.tree_version,
            install_to_poe2=install_poe2,
        )
        console.print(f"[bold green]Saved leveling guide + .build pack to:[/bold green] [cyan]{g_dir}[/cyan]")


@app.command()
def improve(
    rank: int = typer.Option(
        1,
        "--rank",
        "-r",
        help="Pick the #N ranked build from the archive when --ascendancy/--skill are omitted (use --unique-skills to match the unique-skills Top N list).",
    ),
    ascendancy: Optional[str] = typer.Option(None, "--ascendancy", "-a", help="Specific Ascendancy to refine (e.g. 'Blood Mage', 'Gemling Legionnaire')."),
    skill: Optional[str] = typer.Option(None, "--skill", "-s", help="Specific Main Skill to refine (e.g. 'Arc', 'Twister', 'Ice Shot')."),
    budget: str = typer.Option("endgame", help="Target budget tier: ssf, super_budget, league_start, mid_game, endgame."),
    level: Optional[int] = typer.Option(None, "--level", help="Optional character level override (50-100, e.g. --level 95 on a budget tier)."),
    unique_skills: bool = typer.Option(
        False,
        "--unique-skills",
        help="When selecting by --rank, pick from the 1-build-per-skill leaderboard (matching `best --unique-skills`).",
    ),
    one_button: bool = typer.Option(
        False,
        "--one-button",
        "--lazy",
        help="Refine inside the One-Button / Lazy Build archive (zero manual debuff buttons, passive Blasphemy aura).",
    ),
    playstyle: str = typer.Option(
        "balanced",
        "--playstyle",
        "-p",
        help="Playstyle ruleset: 'softcore' (sc), 'balanced' (default), or 'hardcore' (hc).",
    ),
    episodes: int = typer.Option(32, help="Parallel deep refinement episodes on this single build (default 32 = 2 full 16-core waves, ~35s)."),
    iterations: int = typer.Option(60, help="Deep PoB2 passive tree SA steps per episode (default 60 for 48-hop cross-tree + 10-hop Keystone polish)."),
    workers: int = typer.Option(
        min(16, max(1, (os.cpu_count() or 4) // 2)),
        help="Parallel PoB2 LuaJIT worker processes exploring different mutations of this build simultaneously.",
    ),
    guide: bool = typer.Option(False, "--guide", help="Also generate an updated Act 1 -> Endgame .build leveling guide after improving."),
    install_poe2: bool = typer.Option(False, "--install-poe2", help="When --guide is set, copy all 6 .build files directly into PoE2's BuildPlanner folder."),
    league: str = typer.Option("Standard", help="League for cached economy pricing."),
) -> None:
    """Deeply optimize ONE specific build (by --rank from your Top N list, or by --ascendancy + --skill) and show Before -> After gains."""
    try:
        eff_budget = resolve_budget_list(budget)[0]
        eff_playstyle = normalize_playstyle(playstyle)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    gd = load_game_data()
    econ = load_economy_snapshot(league=league, allow_network=False)

    # Resolve target build from existing archive (or explicit ascendancy + skill)
    before_entry = None
    if ascendancy and skill:
        arch = MAPElitesArchive(path=archive_path_for_budget(eff_budget, one_button=one_button, playstyle=eff_playstyle))
        before_entry = next(
            (
                e
                for e in arch.archetypes.values()
                if e.ascendancy_name.lower() == ascendancy.strip().lower()
                and e.main_skill.lower() == skill.strip().lower()
            ),
            None,
        )
        target_asc = before_entry.ascendancy_name if before_entry else ascendancy
        target_skill = before_entry.main_skill if before_entry else skill
    else:
        matches = query_multi_category_elites(
            budgets=[eff_budget],
            goals=["all_rounder"],
            top_n=max(1, rank),
            match_mode="any",
            ascendancy_filter=ascendancy,
            skill_filter=skill,
            diverse=True,
            unique_skills=unique_skills,
            one_button=one_button,
            playstyle=eff_playstyle,
        )
        if not matches or len(matches) < rank:
            console.print(
                f"[red]Could not find rank #{rank} in '{eff_budget}' archive"
                f"{' (1-button)' if one_button else ''}. Pass --ascendancy and --skill or train first.[/red]"
            )
            raise typer.Exit(code=1)
        before_entry = matches[rank - 1].primary_entry
        target_asc = before_entry.ascendancy_name
        target_skill = before_entry.main_skill

    mode_lbl = " [1-Button]" if one_button else ""
    if before_entry is not None:
        console.print(
            f"[bold cyan]Improving{mode_lbl}:[/bold cyan] [bold]{before_entry.class_name}/{target_asc} — {target_skill}[/bold] "
            f"(Current: {before_entry.effective_dps:,.0f} DPS | {before_entry.pinnacle_kill_rate*100:.0f}% boss | "
            f"{before_entry.maps_per_hour:.1f} m/hr | Fitness [bold yellow]{before_entry.fitness:.1f}[/bold yellow])"
        )
    else:
        console.print(f"[bold cyan]Optimizing new build{mode_lbl}:[/bold cyan] [bold]{target_asc} — {target_skill}[/bold]")

    with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}"), console=console) as prog:
        tid = prog.add_task(f"Running {episodes} deep polish episodes ({iterations} SA steps) on {target_asc} {target_skill}...")

        def _cb(cur: int, total: int, label: str) -> None:
            prog.update(tid, description=f"[cyan][Improve {target_asc} {target_skill}] Ep [{cur}/{total}][/cyan] {label}")

        summary = train_on_simulator(
            game_data=gd,
            economy=econ,
            episodes=episodes,
            budget_name=eff_budget,
            top_n=1,
            tree_iterations=iterations,
            mode="seeded",
            ascendancy_filter=target_asc,
            skill_filter=target_skill,
            all_skills=True,
            workers=workers,
            enable_uniques=eff_budget != "ssf",
            enable_weapon_sets=True,
            enable_crossover=True,
            one_button=one_button,
            playstyle=eff_playstyle,
            char_level_override=level,
            progress_cb=_cb,
        )

    after_entry = summary.top_elites[0][1] if summary.top_elites else None
    if after_entry is None:
        console.print("[red]No evaluation produced for this build.[/red]")
        raise typer.Exit(code=1)

    cmp_table = Table(
        title=f"Build Polish Summary: {after_entry.class_name}/{target_asc} — {target_skill}{mode_lbl} ({episodes} eps @ {iterations} SA in {summary.elapsed_seconds:.1f}s)"
    )
    cmp_table.add_column("Metric", style="bold")
    cmp_table.add_column("Before", justify="right", style="dim")
    cmp_table.add_column("After", justify="right", style="bold green")
    cmp_table.add_column("Delta", justify="right", style="bold yellow")

    def _fmt_delta(a: float, b: float, suffix: str = "", fmt: str = ",.0f") -> str:
        d = b - a
        sign = "+" if d > 0 else ""
        return f"{sign}{format(d, fmt)}{suffix}"

    if before_entry is not None:
        cmp_table.add_row("Fitness", f"{before_entry.fitness:.1f}", f"{after_entry.fitness:.1f}", _fmt_delta(before_entry.fitness, after_entry.fitness, "", ".1f"))
        cmp_table.add_row("PoB DPS", f"{before_entry.effective_dps:,.0f}", f"{after_entry.effective_dps:,.0f}", _fmt_delta(before_entry.effective_dps, after_entry.effective_dps))
        cmp_table.add_row("Total EHP", f"{before_entry.total_ehp:,.0f}", f"{after_entry.total_ehp:,.0f}", _fmt_delta(before_entry.total_ehp, after_entry.total_ehp))
        cmp_table.add_row("Boss Kill / TTK", f"{before_entry.pinnacle_kill_rate*100:.0f}% / {before_entry.pinnacle_ttk:.1f}s", f"{after_entry.pinnacle_kill_rate*100:.0f}% / {after_entry.pinnacle_ttk:.1f}s", _fmt_delta(before_entry.pinnacle_kill_rate*100, after_entry.pinnacle_kill_rate*100, "%", ".0f"))
        cmp_table.add_row("T15 Maps/hr", f"{before_entry.maps_per_hour:.1f}", f"{after_entry.maps_per_hour:.1f}", _fmt_delta(before_entry.maps_per_hour, after_entry.maps_per_hour, "", ".1f"))
        cmp_table.add_row("Mana / Deflect", f"{before_entry.mana_uptime*100:.0f}% / {before_entry.deflect_chance:.0f}%", f"{after_entry.mana_uptime*100:.0f}% / {after_entry.deflect_chance:.0f}%", "-")
        cmp_table.add_row("Defense Profile", before_entry.defense_profile or "-", after_entry.defense_profile or "-", "-")
        cmp_table.add_row("Supports", ", ".join(before_entry.supports) or "-", ", ".join(after_entry.supports) or "-", "-")
    else:
        cmp_table.add_row("Fitness", "-", f"{after_entry.fitness:.1f}", "NEW")
        cmp_table.add_row("PoB DPS", "-", f"{after_entry.effective_dps:,.0f}", "NEW")
        cmp_table.add_row("Boss Kill / TTK", "-", f"{after_entry.pinnacle_kill_rate*100:.0f}% / {after_entry.pinnacle_ttk:.1f}s", "-")
        cmp_table.add_row("T15 Maps/hr", "-", f"{after_entry.maps_per_hour:.1f}", "-")
        cmp_table.add_row("Supports", "-", ", ".join(after_entry.supports) or "-", "-")

    console.print(cmp_table)
    if summary.export_dir:
        console.print(f"[bold green]Exported polished PoB2 XML, share code & .build file to:[/bold green] [cyan]{summary.export_dir}[/cyan]")

    if guide:
        with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}"), console=console) as prog:
            tid = prog.add_task(f"Generating Act 1 -> Endgame guide for polished {target_asc} {target_skill}...")
            cps = solve_leveling_progression(
                game_data=gd,
                economy=econ,
                class_name=after_entry.class_name,
                ascendancy_name=after_entry.ascendancy_name,
                target_skill_name=after_entry.main_skill,
                tree_iterations=8,
                endgame_entry=after_entry,
                budget_name=eff_budget,
                one_button=one_button,
                progress_cb=lambda c, t, l: prog.update(tid, description=f"[cyan]Guide [{c}/{t}][/cyan] {l}"),
            )
        g_dir = save_leveling_report(
            after_entry.class_name,
            after_entry.ascendancy_name,
            after_entry.main_skill,
            cps,
            out_dir=OUTPUT_DIR,
            tree_version=gd.tree_version,
            install_to_poe2=install_poe2,
        )
        console.print(f"[bold green]Saved leveling guide + .build pack to:[/bold green] [cyan]{g_dir}[/cyan]")


@app.command()
def ui(
    port: int = typer.Option(8765, help="Local HTTP port for the Web GUI (default 8765)."),
    host: str = typer.Option("127.0.0.1", help="Local bind host (keep 127.0.0.1 for local-only access)."),
    no_browser: bool = typer.Option(False, "--no-browser", help="Start the server without auto-opening your browser."),
) -> None:
    """Launch the local PoE2 Build Engine Web GUI with live animated training, rankings, and 1-click PoB2/guide exports."""
    from poe2_engine.web_ui import launch_web_ui

    url = f"http://{host}:{port}"
    console.print(f"[bold green]Starting PoE2 Build Engine Web GUI at[/bold green] [bold cyan]{url}[/bold cyan]")
    console.print("[dim]Press Ctrl+C to stop the server.[/dim]")
    launch_web_ui(host=host, port=port, open_browser=not no_browser)


@app.command()
def audit(
    league: str = typer.Option("Standard", help="League for cached economy pricing."),
) -> None:
    """Run an automated PoB2 mechanical coverage audit across slots, supports, minions, earned config, & ascendancies."""
    gd = load_game_data()
    econ = load_economy_snapshot(league=league, allow_network=False)
    with console.status("Running Headless PoB2 mechanical coverage audit..."):
        rep = run_engine_mechanical_audit(gd, econ)

    t = Table(title=f"PoE2 Build Engine Mechanical Coverage Audit (Tree {rep.tree_version})")
    t.add_column("Subsystem", style="bold")
    t.add_column("Status", justify="center")
    t.add_column("Live PoB2 Verification Details")
    for chk in rep.checks:
        st_color = "green" if chk.status == "PASS" else ("yellow" if chk.status == "PARTIAL" else "red")
        t.add_row(chk.subsystem, f"[bold {st_color}]{chk.status}[/bold {st_color}]", chk.details)
    console.print(t)


@app.command("audit-exports")
def audit_exports(
    exports_dir: Path = typer.Option(Path("site/data/exports"), help="Directory containing exported build JSON files."),
    strict: bool = typer.Option(False, help="Exit with code 1 if any mechanical invariant violations are found."),
) -> None:
    """Scan all exported PoB2 build JSONs for mechanical, weapon, keystone, and earned-config invariants."""
    gd = load_game_data()
    with console.status(f"Auditing exported PoB2 XMLs in {exports_dir}..."):
        rep = audit_site_exports(exports_dir, gd)

    t = Table(title=f"PoE2 Exported Builds Mechanical Audit ({rep.scanned_files:,} builds scanned)")
    t.add_column("Invariant Category", style="bold")
    t.add_column("Count", justify="right")
    t.add_column("Sample Violations")
    if rep.ok:
        t.add_row("All 10 Mechanical Invariants", "[bold green]0[/bold green]", "[green]PASS — zero violations[/green]")
    else:
        for cat, items in sorted(rep.violations.items(), key=lambda kv: -len(kv[1])):
            sample = " | ".join(items[:3])
            t.add_row(cat, f"[bold red]{len(items)}[/bold red]", sample)
    console.print(t)
    if strict and not rep.ok:
        raise typer.Exit(code=1)


@app.command("audit-pob")
def audit_pob(
    source: str = typer.Argument(..., help="Path to a PoB2 XML file, raw XML string, or poe.ninja/Maxroll PoB share code."),
    budget: str = typer.Option("endgame", help="Engine archive budget tier to compare against."),
) -> None:
    """Inspect any external PoB2 share code / XML and diff its multipliers, slots, uniques, & config vs our engine."""
    xml_text = load_xml_or_code(source)
    with console.status("Inspecting reference PoB2 build and diffing against engine archive..."):
        diff = audit_reference_pob(xml_text, budget_tier=budget)

    rs = diff.reference_stats
    insp = diff.reference_inspection
    console.print(
        f"\n[bold cyan]Reference PoB2 Build:[/bold cyan] {diff.reference_class} / [bold]{diff.reference_ascendancy}[/bold] "
        f"(Lv {diff.reference_level}) — [bold]{diff.reference_skill}[/bold]\n"
        f"  DPS: [green]{rs.get('effectiveDPS', 0):,.0f}[/green] (AvgDmg {rs.get('averageDamage', 0):,.0f} × Spd {rs.get('speed', 0):.2f}/s | "
        f"Crit {rs.get('critChance', 0):.1f}% × {rs.get('critMultiplier', 0):.2f})\n"
        f"  EHP: {rs.get('totalEHP', 0):,.0f} | Life {rs.get('life', 0):,.0f} | ES {rs.get('energyShield', 0):,.0f} | "
        f"Deflect {rs.get('deflectChance', 0):.0f}% | Jewel Sockets: {insp.get('jewelSocketsAllocated', 0)}\n"
        f"  Active Config Inputs: {len(insp.get('configInputs', {}))} | Potential Stat-Padding Flags: "
        + (", ".join(diff.potential_padding_flags) if diff.potential_padding_flags else "[green]None[/green]")
    )
    if diff.engine_stats:
        es = diff.engine_stats
        console.print(
            f"\n[bold magenta]Matched Engine Archive ({diff.engine_match_tier}):[/bold magenta] {es['archetype']}\n"
            f"  DPS: {es['effective_dps']:,.0f} | EHP: {es['total_ehp']:,.0f} | Maps/hr: {es['maps_per_hour']:.1f} | "
            f"Mana: {es['mana_uptime']*100:.0f}% | Deflect: {es['deflect_chance']:.0f}% | Anoint: {es.get('anoint') or '-'}"
        )
    console.print("\n[bold]Audit Findings & Multiplier Gaps:[/bold]")
    for g in diff.gaps_detected:
        console.print(f"  • {g}")


@app.command()
def setup(
    skip_extract: bool = typer.Option(False, "--skip-extract", help="Skip extracting tree/gems/uniques after cloning PoB2."),
    pob_channel: str = typer.Option(
        "official",
        "--pob-channel",
        help="PoB2 channel: 'official' (default: PathOfBuildingCommunity/PathOfBuilding-PoE2@dev) or 'preview' (opt-in: JoeMarsh/PathOfBuilding-PoE2@poeengine-1.0 with open 1.0 PRs + Shadow Trap shims).",
    ),
) -> None:
    """One-command first-time setup: clones PathOfBuilding-PoE2 (+ bundled LuaJIT) and extracts game data."""
    with console.status(f"Bootstrapping PathOfBuilding-PoE2 ({pob_channel}) and extracting game data..."):
        res = bootstrap_pob2(update=False, extract_cache=not skip_extract, channel=pob_channel)
    if not res.get("ok"):
        console.print(f"[bold red]Setup failed:[/bold red] {res.get('error')}")
        raise typer.Exit(code=1)
    counts = res.get("counts") or {}
    console.print(
        f"[bold green]Setup complete ({res.get('action')}, channel={res.get('pob_channel')})![/bold green]\n"
        f"  PoB2 Path: [cyan]{res.get('pob_root')}[/cyan] ({res.get('pob_branch')})\n"
        f"  Tree Version: [bold]{res.get('tree_version') or 'ready'}[/bold]"
        + (
            f" | Classes: {counts.get('classes')} | Active Gems: {counts.get('activeGems')} | "
            f"Supports: {counts.get('supportGems')} | Uniques: {counts.get('uniques')}"
            if counts
            else ""
        )
    )
    if res.get("disclaimer"):
        console.print(f"\n[yellow]Disclaimer: {res['disclaimer']}[/yellow]")
    console.print("\nNext steps: run [cyan]poe2-engine audit[/cyan] to verify all 8 subsystems, or [cyan]poe2-engine mcp-config[/cyan] to connect your AI!")


@app.command()
def update(
    pob_channel: str = typer.Option(
        "official",
        "--pob-channel",
        help="PoB2 channel: 'official' (default: PathOfBuildingCommunity/PathOfBuilding-PoE2@dev) or 'preview' (opt-in: JoeMarsh/PathOfBuilding-PoE2@poeengine-1.0 with open 1.0 PRs + Shadow Trap shims).",
    ),
) -> None:
    """Pull the latest PathOfBuilding-PoE2 patch data (e.g. PoE2 1.0 launch day!) and re-extract cache."""
    with console.status(f"Pulling latest PathOfBuilding-PoE2 ({pob_channel}) and re-extracting game data..."):
        res = bootstrap_pob2(update=True, extract_cache=True, channel=pob_channel)
    if not res.get("ok"):
        console.print(f"[bold red]Update failed:[/bold red] {res.get('error')}")
        raise typer.Exit(code=1)
    counts = res.get("counts") or {}
    console.print(
        f"[bold green]Updated PathOfBuilding-PoE2 ({res.get('action')}, channel={res.get('pob_channel')}) — Tree {res.get('tree_version')}![/bold green]\n"
        f"  Classes: {counts.get('classes')} | Active Gems: {counts.get('activeGems')} | "
        f"Supports: {counts.get('supportGems')} | Uniques: {counts.get('uniques')}\n"
        f"  Ready for Day-0 meta discovery: [cyan]poe2-engine train --budget league_start,endgame --episodes 800 --iterations 40 --workers 16 --reset[/cyan]"
    )
    if res.get("disclaimer"):
        console.print(f"[yellow]Disclaimer: {res['disclaimer']}[/yellow]")
    try:
        gd_new = load_game_data(CACHE_DIR, auto_extract=False)
        scan = scan_patch_special_cases(gd_new)
        console.print(
            f"\n[bold cyan]Patch Special-Case Scan (Tree {scan['tree_version']}):[/bold cyan]\n"
            f"  • Auto-modeled delayed-damage stagger ({len(scan['auto_modeled_stagger'])}): {', '.join(scan['auto_modeled_stagger']) or 'None'}\n"
            f"  • Auto-modeled dodge/flask restrictions ({len(scan['auto_modeled_restrictions'])}): {', '.join(scan['auto_modeled_restrictions']) or 'None'}\n"
            f"  • Patch watchlist for review ({len(scan['patch_watchlist'])}): {', '.join(scan['patch_watchlist']) or 'None'}"
        )
    except Exception:
        pass


@app.command("mcp-config")
def mcp_config() -> None:
    """Print ready-to-paste MCP server JSON config for Claude Desktop, Cursor, Antigravity, and Windsurf."""
    import json as _json

    st = get_engine_status()
    exe = st["mcp_entrypoint"]
    snippet = {
        "mcpServers": {
            "poe2-build-engine": {
                "command": exe,
                "args": [],
            }
        }
    }
    console.print("[bold cyan]Paste this into your AI client's MCP config (Claude Desktop / Cursor / Antigravity / Windsurf):[/bold cyan]\n")
    console.print(_json.dumps(snippet, indent=2))


@app.command("promote-tiers")
def promote_tiers(
    workers: int = typer.Option(24, "--workers", help="Parallel Headless PoB2 workers (0 = auto)."),
) -> None:
    """Cascade monotonic upward budget-tier promotions (SSF -> League Start -> Mid-Game -> Endgame)."""
    from poe2_engine.tier_promotion import promote_archives_upward

    res = promote_archives_upward(cache_dir=CACHE_DIR, workers=workers, progress_cb=lambda m: console.print(f"[cyan]{m}[/cyan]"))
    console.print(f"[bold green]Upward tier promotion complete in {res['elapsed_seconds']}s![/bold green]")


@app.command("export-site")
def export_site(
    out_dir: Path = typer.Option(Path("site"), "--out-dir", help="Target showcase static site directory."),
    experimental_cache_dir: Path | None = typer.Option(None, "--experimental-cache-dir",
        help="Separate research archive directory for unranked, paired scenarios."),
    top: int = typer.Option(20, "--top", help="Top builds exported per tier/playstyle view (both Unique Skills & All Ascendancies)."),
    no_pob: bool = typer.Option(False, "--no-pob", help="Use verified cached builds only. Stop if any build needs a new PoB2 evaluation."),
    promote: bool = typer.Option(False, "--promote/--no-promote", help="Run legacy upward tier promotion before exporting."),
    max_new_evals: int = typer.Option(2500, "--max-new-evals", help="Cap on uncached guide evaluations. Role trials run separately."),
    loadout_depth: int = typer.Option(1, "--loadout-depth", min=1, max=8,
                                    help="Breadth of the boss and mapping combination search per variant."),
    run_dir: Optional[Path] = typer.Option(None, "--run-dir",
        help="Private run folder. Pins inputs with a manifest and keeps every archive, cache, stream and output inside it."),
    steam_dir: Optional[Path] = typer.Option(None, "--steam-dir",
        help="With --run-dir: installed game folder used to validate the game index. Without it the run is labelled analysis."),
) -> None:
    """Export trained archives + real PoE2 passive tree topology into static JSON for site/."""
    run = _open_run(run_dir, steam_dir)
    if run is not None and promote:
        raise typer.BadParameter("--promote rewrites the default archives. It cannot be combined with --run-dir.")
    if promote:
        from poe2_engine.tier_promotion import promote_archives_upward

        promote_archives_upward(cache_dir=CACHE_DIR, progress_cb=lambda m: console.print(f"[cyan]{m}[/cyan]"))

    with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}"), console=console) as prog:
        tid = prog.add_task("Exporting passive tree topology and trained archives...")

        def _cb(cur: int, total: int, label: str) -> None:
            prog.update(tid, description=f"[cyan]PoB2 Export [{cur}/{total}][/cyan] {label}")

        if run is not None and out_dir == Path("site"):
            out_dir = run.site_dir
        res = export_static_site(
            run=run,
            out_dir=out_dir,
            cache_dir=run.cache_dir if run is not None else CACHE_DIR,
            experimental_cache_dir=experimental_cache_dir,
            top_per_view=top,
            enrich_pob=not no_pob,
            max_new_evals=max_new_evals,
            loadout_depth=loadout_depth,
            progress_cb=_cb,
        )

    console.print(
        f"[bold green]Static site data exported![/bold green] ([cyan]{res['out_dir']}[/cyan], {res['elapsed_seconds']}s)\n"
        f"  Tree Version: [bold]{res['tree_version']}[/bold] | Views: {res['views']} | "
        f"Unique Builds: {res['exported_builds']} | PoB2 Enriched: {res['pob_enriched']} "
        f"(new evals: {res['new_pob_evals']}, new loadout searches: {res['new_loadout_searches']})\n"
        f"  Build index: [cyan]{out_dir / 'data' / 'builds_index.json'}[/cyan]"
    )


@app.command("discover-mechanisms")
def discover_mechanisms(
    max_seeds: int = typer.Option(120, "--max-seeds", help="Maximum composed `(Offense + Utility + Defense)` build seeds to emit."),
    league: str = typer.Option("Standard", help="League for cached economy pricing."),
    promote_budget: Optional[str] = typer.Option(None, "--promote-budget", help="Optionally run immediate MAP-Elites promotion for this budget tier."),
    workers: int = typer.Option(8, "--workers", help="Parallel Headless PoB2 workers for blind discovery and optional promotion."),
    thorough: bool = typer.Option(False, "--thorough/--standard", help="Run thorough pairwise superadditive unique sweep (K=14 vs K=6)."),
) -> None:
    """Blindly sweep 100% of PoE2 skills, mechanics, combos & rare bases once per patch and compose verified build seeds."""
    from poe2_engine.mechanism_engine import MECHANISMS_V2_FILENAME, discover_and_cache_mechanisms, load_or_discover_mechanism_seeds

    gd = load_game_data()
    econ = load_economy_snapshot(league=league, allow_network=False)
    with console.status("Mining blind full-catalog PoB2 Mechanics, Combos & Rare Bases...") as status:
        res = discover_and_cache_mechanisms(
            gd,
            econ,
            cache_dir=CACHE_DIR,
            max_seeds=max_seeds,
            workers=workers,
            thorough=thorough,
            progress_cb=lambda msg: status.update(f"[cyan]{msg}[/cyan]"),
        )

    counts = res.get("counts", {})
    console.print(
        f"[bold green]Blind Full-Catalog Discovery v2 complete in {res['elapsed_seconds']}s![/bold green] "
        f"([cyan]{CACHE_DIR / MECHANISMS_V2_FILENAME}[/cyan])\n"
        f"  Skills Swept: [bold]{counts.get('skills_swept')}[/bold] | "
        f"Optimal Base Profiles: [bold]{counts.get('optimal_base_profiles')}[/bold]\n"
        f"  Bricks: [bold]{counts.get('total_bricks')}[/bold] "
        f"(Offense: {counts.get('offense_bricks')} | Utility: {counts.get('utility_bricks')} | Defense: {counts.get('defense_bricks')})\n"
        f"  Composed Cross-Ascendancy Seeds: [bold]{counts.get('composed_seeds')}[/bold] "
        f"(PoB2-Verified: {counts.get('pob_verified_seeds')} | SSF-Legal: {counts.get('ssf_legal_seeds')})"
    )

    opt_bases = (res.get("optimal_bases") or {}).get("weapons") or {}
    if opt_bases:
        base_tbl = Table(title="Top Blind-Discovered Rare Weapon Bases (Headless PoB2)")
        base_tbl.add_column("Weapon :: Profile", style="magenta")
        base_tbl.add_column("#1 Rare Base", style="bold green")
        base_tbl.add_column("Lv", justify="right")
        base_tbl.add_column("Implicit", style="dim")
        shown_w: set[str] = set()
        for wkey in sorted(opt_bases.keys()):
            if wkey.endswith("::default") and any(k.startswith(wkey.split("::")[0] + "::") and not k.endswith("::default") for k in opt_bases):
                continue
            rows = opt_bases.get(wkey) or []
            if not rows:
                continue
            top_r = rows[0]
            sig = f"{wkey.split('::')[0]}::{top_r.get('name')}"
            if sig in shown_w and len(shown_w) >= 12:
                continue
            shown_w.add(sig)
            base_tbl.add_row(
                wkey,
                str(top_r.get("name")),
                str(top_r.get("req_level")),
                str(top_r.get("implicit", "") or "—"),
            )
            if len(shown_w) >= 16:
                break
        console.print(base_tbl)

    b_table = Table(title="Top Discovered Mechanism & Legal-Exploit Bricks")
    b_table.add_column("Cat", style="magenta")
    b_table.add_column("Kind", style="dim")
    b_table.add_column("Mechanism Brick", style="bold cyan")
    b_table.add_column("DPS x", justify="right", style="green")
    b_table.add_column("EHP x", justify="right")
    b_table.add_column("Synergy", justify="right", style="yellow")
    b_table.add_column("Host", style="dim")
    for b in (res.get("bricks") or [])[:22]:
        b_table.add_row(
            str(b.get("category")),
            str(b.get("kind")),
            str(b.get("name")),
            f"{float(b.get('dps_mult', 1.0)):.2f}x",
            f"{float(b.get('ehp_mult', 1.0)):.2f}x",
            f"{float(b.get('synergy_ratio', 1.0)):.2f}x",
            str(b.get("verified_host")),
        )
    console.print(b_table)

    if promote_budget:
        seeds = load_or_discover_mechanism_seeds(gd, econ, cache_dir=CACHE_DIR, budget_name=promote_budget, auto_discover=False)
        promo = run_discovered_combo_promotion(
            [s.to_blueprint_dict() for s in seeds],
            game_data=gd,
            economy=econ,
            budget_name=promote_budget,
            workers=workers,
            cache_dir=CACHE_DIR,
        )
        console.print(
            f"[bold green]Promoted {promo['promoted_count']}/{promo['tested_count']} composed seeds into '{promote_budget}' archive![/bold green]"
        )


@app.command("benchmark-campaign-bosses")
def benchmark_campaign_bosses_cmd(
    build_ids: Optional[str] = typer.Option(
        None,
        "--build-ids",
        help="Comma-separated exported build IDs to evaluate (defaults to top N starterViable builds from site/data/builds_index.json).",
    ),
    top_n: int = typer.Option(6, "--top-n", help="Number of top exported starter builds to benchmark when --build-ids is omitted."),
    pack_path: Optional[Path] = typer.Option(
        None,
        "--pack-path",
        help="Offline campaign boss benchmark directory or .zip archive (defaults to data/benchmarks/campaign_bosses_27379638).",
    ),
    site_dir: Path = typer.Option(Path("site"), "--site-dir", help="Exported site directory containing data/exports/*.json."),
    roadmap_checkpoints: bool = typer.Option(
        False,
        "--roadmap-checkpoints/--act-matched-levels",
        help="Evaluate existing roadmap checkpoint levels (14/28/45/65) instead of on-level Act player levels (15/31/45/53/60/64).",
    ),
    level_offset: int = typer.Option(
        0,
        "--level-offset",
        help="Player level offset relative to Act area level (e.g. -2 under-leveled or +2 over-leveled; enemy area_level stays fixed).",
    ),
    out_json: Optional[Path] = typer.Option(None, "--out-json", help="Optional path to write full JSON benchmark results."),
    out_md: Optional[Path] = typer.Option(None, "--out-md", help="Optional path to write Markdown summary report."),
) -> None:
    """Run reproducible offline Act 1-6 campaign boss pace & single-hit tolerance benchmark (separate from ranking)."""
    from poe2_engine.campaign_boss_benchmark import (
        EXPECTED_ACT_AREA_LEVELS,
        benchmark_build_against_campaign_bosses,
        format_campaign_boss_report_md,
        load_campaign_boss_pack,
        load_exported_build_json,
        validate_campaign_boss_pack,
    )

    pack = load_campaign_boss_pack(pack_path)
    validation = validate_campaign_boss_pack(pack)
    console.print(
        f"[bold green]Validated offline campaign boss pack[/bold green] "
        f"({pack.source_path}, {validation['encounters']} fights, {validation['pools']} pools, "
        f"{validation['hit_tests']} hit tests)"
    )

    if build_ids:
        chosen_ids = [b.strip() for b in build_ids.split(",") if b.strip()]
    else:
        idx_file = site_dir / "data" / "builds_index.json"
        if not idx_file.is_file():
            raise typer.BadParameter(f"Missing {idx_file}; pass --build-ids or export site first.")
        idx_doc = json.loads(idx_file.read_text(encoding="utf-8"))
        cands = list((idx_doc.get("builds") or {}).values())
        starters = [b for b in cands if b.get("starterViable")]
        pool = starters if starters else cands
        pool.sort(key=lambda b: float(b.get("fitness", -1e9)), reverse=True)
        chosen_ids = [str(b["id"]) for b in pool[: max(1, top_n)]]

    gd = load_game_data()
    econ = load_economy_snapshot(allow_network=False)
    player_lvl_map = (
        None
        if roadmap_checkpoints
        else {act_idx + 1: max(1, area_lv + level_offset) for act_idx, area_lv in enumerate(EXPECTED_ACT_AREA_LEVELS)}
    )

    reports: list[dict[str, Any]] = []
    worker = PoBWorker()
    for bid in chosen_ids:
        bdoc = load_exported_build_json(bid, site_dir=site_dir)
        rep = benchmark_build_against_campaign_bosses(
            worker,
            gd,
            econ,
            pack,
            bdoc,
            player_levels_by_act=player_lvl_map,
            use_roadmap_checkpoints=roadmap_checkpoints,
        )
        reports.append(rep)
        passed_100 = sum(1 for a in rep["acts"] if a["pace"]["active_100"]["all_pools_cleared_on_schedule"])
        passed_60 = sum(1 for a in rep["acts"] if a["pace"]["busy_60"]["all_pools_cleared_on_schedule"])
        console.print(
            f"  [cyan]{bid}[/cyan]: {passed_100}/6 Acts on 100% active schedule | {passed_60}/6 Acts at 60% busy uptime"
        )

    md_text = format_campaign_boss_report_md(validation, reports)
    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps({"validation": validation, "reports": reports}, indent=2), encoding="utf-8")
        console.print(f"[green]Wrote JSON benchmark output:[/green] {out_json}")
    if out_md is not None:
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(md_text, encoding="utf-8")
        console.print(f"[green]Wrote Markdown benchmark report:[/green] {out_md}")
    else:
        console.print(md_text)


@app.command("benchmark-waystone-maps")
def benchmark_waystone_maps_cmd(
    pack_path: Path | None = typer.Option(
        None,
        "--pack",
        help="Path to extracted Waystone pack directory or Neon-PoE2-Acts-Maps-Xesht82-2026-12-15.zip.",
    ),
    check_only: bool = typer.Option(
        False,
        "--check-only",
        help="Run offline integrity validation only (5 scenarios, 30 routes, 610 hit tests).",
    ),
    out_json: Path | None = typer.Option(
        None,
        "--out-json",
        help="Optional output path for structured JSON benchmark results.",
    ),
) -> None:
    """Validate and benchmark offline Waystone mapping scenarios (`t1..t15_juiced`, non-ranking)."""
    from poe2_engine.waystone_map_benchmark import (
        load_waystone_map_pack,
        validate_waystone_map_pack,
    )

    wpack = load_waystone_map_pack(pack_path)
    val = validate_waystone_map_pack(wpack)
    console.print(
        f"[green]Waystone Pack Validated ({wpack.source_kind}):[/green] "
        f"Steam {val['steam_build']} · {val['scenarios']} scenarios · {val['routes']} routes · "
        f"{val['video_samples']} video samples · {val['areas']} areas · {val['hit_tests']} hit tests"
    )
    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps({"benchmark_enabled_in_ranking": False, "validation": val}, indent=2), encoding="utf-8")
        console.print(f"[green]Wrote JSON validation output:[/green] {out_json}")
    if check_only:
        return


@app.command()
def tune(
    budget: str = typer.Option(
        "endgame",
        "--budget",
        help="Target archive budget tier: ssf, super_budget, league_start, mid_game, endgame.",
    ),
    rank: int = typer.Option(
        1,
        "--rank",
        "-r",
        help="Pick the #N ranked verified build from the archive when --ascendancy/--skill are omitted.",
    ),
    ascendancy: Optional[str] = typer.Option(None, "--ascendancy", "-a", help="Optional ascendancy filter."),
    skill: Optional[str] = typer.Option(None, "--skill", "-s", help="Optional main skill filter."),
    one_button: bool = typer.Option(False, "--one-button", "--lazy", help="Tune inside the 1-button archive."),
    playstyle: str = typer.Option(
        "balanced",
        "--playstyle",
        "-p",
        help="Playstyle ruleset: 'softcore' (sc), 'balanced', or 'hardcore' (hc).",
    ),
    seconds: float = typer.Option(60.0, "--seconds", help="Time budget in seconds for tuning."),
    depth: int = typer.Option(0, "--depth", help="Tuning search depth (0 = initial pass, 1+ = deeper lists/triggers)."),
    boss_runs: int = typer.Option(120, "--boss-runs", help="Boss Monte Carlo trials for official pricing."),
    map_runs: int = typer.Option(84, "--map-runs", help="Map Monte Carlo trials for official pricing."),
    seed: int = typer.Option(50_000, "--seed", help="Simulation seed for official pricing."),
    max_divines: Optional[float] = typer.Option(None, "--max-divines", help="Optional custom Divine Orb budget cap."),
    supports_first: bool = typer.Option(False, "--supports-first", help="Screen support swaps before tree/affix edits."),
    archive_path: Optional[Path] = typer.Option(None, "--archive", help="Optional explicit MAP-Elites archive JSON path."),
    backend: str = typer.Option(
        "auto",
        "--backend",
        envvar="POE2_SEARCH_BACKEND",
        help=f"Search backend ({', '.join(VALID_SEARCH_BACKENDS)}). 'rust-native'/'gpu-megabatch' activate Arch-5 coupled beam with archive-threshold certification gating.",
    ),
    league: str = typer.Option("Standard", help="League for cached economy pricing."),
) -> None:
    """Tune an exact saved archive loadout via Python edits or Arch-5 native coupled beam with live PoB2 certification."""
    eff_backend, req_backend, _ = _resolve_cli_backend(backend)
    try:
        eff_budget = resolve_budget_list(budget)[0]
        eff_playstyle = normalize_playstyle(playstyle)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    target_archive_path = (
        archive_path
        if archive_path is not None
        else archive_path_for_budget(eff_budget, CACHE_DIR, one_button=one_button, playstyle=eff_playstyle)
    )
    if not target_archive_path.exists():
        console.print(f"[red]Archive not found: {target_archive_path}[/red]")
        raise typer.Exit(code=1)
    arch = MAPElitesArchive(path=target_archive_path)
    arch.require_loaded()
    pool = [e for e in arch.archetypes.values() if e.verified is True]
    if ascendancy:
        af = ascendancy.strip().lower()
        pool = [e for e in pool if e.ascendancy_name.lower() == af]
    if skill:
        sf = skill.strip().lower()
        pool = [e for e in pool if e.main_skill.lower() == sf]
    pool.sort(key=lambda e: e.fitness, reverse=True)
    if not pool:
        console.print("[red]No matching verified archive build found to tune.[/red]")
        raise typer.Exit(code=1)
    idx = max(0, min(len(pool) - 1, rank - 1))
    target = pool[idx]
    cell_elite = arch.cells.get(target.behavior_cell)
    archive_best = float(target.fitness)
    if cell_elite is not None and cell_elite.verified is True:
        archive_best = min(archive_best, float(cell_elite.fitness))

    gd = load_game_data()
    econ = load_economy_snapshot(league=league, allow_network=False)
    w = PoBWorker()
    try:
        tuned_raw, info = tune_entry(
            w,
            gd,
            econ,
            target.to_dict(),
            seed=seed,
            boss_runs=boss_runs,
            map_runs=map_runs,
            seconds=seconds,
            depth=depth,
            max_divines=max_divines,
            supports_first=supports_first,
            backend=eff_backend,
            archive_best_fitness=archive_best,
        )
    finally:
        w.close()

    tuned_entry = ArchiveEntry.from_dict(tuned_raw)
    improved = tuned_entry.verified is True and tuned_entry.fitness > target.fitness
    if improved:
        arch.record(tuned_entry)
        arch.save()
    console.print(
        f"[bold cyan]Tune Complete[/bold cyan] ({target.ascendancy_name} — {target.main_skill}) | "
        f"backend={info.get('backend', eff_backend)} (requested={req_backend}) | "
        f"fitness {info.get('start', target.fitness):.2f} -> [bold green]{info.get('end', tuned_entry.fitness):.2f}[/bold green] "
        f"({info.get('seconds', 0.0)}s, saved={'yes' if improved else 'no'})"
    )


@app.command("train-unified")
def train_unified_cmd(
    episodes: int = typer.Option(240, help="Total episodes across the unified Gate A -> Multi-Fork campaign."),
    workers: int = typer.Option(6, help="Parallel PoB2 worker processes."),
    iterations: int = typer.Option(40, help="Tree optimizer SA iterations per episode."),
    reset: bool = typer.Option(False, help="Reset Endgame SC, HC, and SSF archives for a clean v3 retrain."),
    one_button: bool = typer.Option(False, "--one-button", help="Train 1-button archives."),
    class_name: str | None = typer.Option(None, "--class", help="Optional class filter."),
    ascendancy: str | None = typer.Option(None, "--ascendancy", help="Optional ascendancy filter."),
    skill: str | None = typer.Option(None, "--skill", help="Optional skill filter."),
    backend: str = typer.Option(
        "auto",
        "--backend",
        envvar="POE2_SEARCH_BACKEND",
        help=f"Search backend ({', '.join(VALID_SEARCH_BACKENDS)}).",
    ),
    league: str = typer.Option("Standard", help="Economy league snapshot."),
) -> None:
    """Run the v3 Gate A -> Multi-Fork unified discovery campaign (Endgame SC + HC + Maxed SSF)."""
    import json

    from poe2_engine.trainer import run_unified_fork_campaign

    eff_backend, _, _ = _resolve_cli_backend(backend)
    gd = load_game_data()
    econ = load_economy_snapshot(league=league, allow_network=False)
    console.print(
        f"[bold cyan]Starting v3 Unified Gate-Fork Campaign[/bold cyan] "
        f"(episodes={episodes}, workers={workers}, reset={reset}, one_button={one_button}, backend={eff_backend})"
    )
    res = run_unified_fork_campaign(
        game_data=gd,
        economy=econ,
        total_episodes=episodes,
        workers=workers,
        tree_iterations=iterations,
        reset_archives=reset,
        one_button=one_button,
        class_filter=class_name,
        ascendancy_filter=ascendancy,
        skill_filter=skill,
        backend=eff_backend,
    )
    console.print(f"[bold green]Unified Gate-Fork Campaign Complete:[/bold green] {json.dumps(res, indent=2)}")


@app.command("train-batch")
def train_batch_cmd(
    lanes: str = typer.Option(
        "all",
        "--lanes",
        help="Comma-separated lane names or 'all' (endgame, endgame_hc, endgame_one_button, endgame_ssf, mid_game, league_start).",
    ),
    backend: str = typer.Option(
        "gpu-megabatch",
        "--backend",
        envvar="POE2_SEARCH_BACKEND",
        help="Native funnel backend: 'gpu-megabatch' (RTX CUDA Tier-A + CPU fallback) or 'rust-native' (CPU AVX-512).",
    ),
    seconds: Optional[float] = typer.Option(
        None,
        "--seconds",
        help="Wall-clock training budget in seconds (e.g. 30, 600).",
    ),
    episodes: Optional[int] = typer.Option(
        None,
        "--episodes",
        help="Maximum logical episodes across all selected lanes (optional alongside --seconds).",
    ),
    workers: int = typer.Option(
        min(8, max(1, (os.cpu_count() or 4) // 2)),
        "--workers",
        help="Parallel live PoB2 Tier-C certification workers.",
    ),
    batch_size: int = typer.Option(
        128,
        "--batch-size",
        help="Diverse (Ascendancy x Skill x Lane) tasks per batch cycle (64..512).",
    ),
    candidates_per_task: int = typer.Option(
        64,
        "--candidates-per-task",
        help="Coupled candidates screened per archetype per batch cycle.",
    ),
    cache_dir: Path = typer.Option(
        CACHE_DIR,
        "--cache-dir",
        help="Cache directory holding lane map_elites_<lane>.json archives.",
    ),
    class_name: Optional[str] = typer.Option(None, "--class", help="Optional class filter."),
    ascendancy: Optional[str] = typer.Option(None, "--ascendancy", help="Optional ascendancy filter."),
    skill: Optional[str] = typer.Option(None, "--skill", help="Optional skill filter."),
    all_skills: bool = typer.Option(True, "--all-skills/--curated", help="Search all real PoE2 skills vs curated."),
    reset: bool = typer.Option(False, "--reset", help="Reset target lane archives before training."),
    gate_margin: float = typer.Option(2.0, "--gate-margin", help="Same-scale Tier-B incumbent gate margin."),
    seed: Optional[int] = typer.Option(None, "--seed", help="Deterministic RNG seed."),
    league: str = typer.Option("Standard", "--league", help="Economy league snapshot."),
    json_out: Optional[Path] = typer.Option(None, "--json-out", help="Optional path to write JSON metrics report."),
) -> None:
    """Stage 3 Batched Multi-Archetype 6-Lane Native Training Scheduler (Zero-Lua Tier A/B + Parallel Tier C)."""
    import json

    from poe2_engine.batch_trainer import run_batch_training

    eff_backend, _, fb_reason = _resolve_cli_backend(backend)
    if eff_backend not in ("rust-native", "gpu-megabatch"):
        console.print(
            f"[red]train-batch requires native Rust/GPU funnel backend ('rust-native' or 'gpu-megabatch'); "
            f"resolved={eff_backend!r} ({fb_reason or 'disabled'}).[/red]"
        )
        raise typer.Exit(code=1)

    if seconds is None and episodes is None:
        seconds = 60.0

    has_local_gd = (cache_dir / "gems.json").exists()
    has_local_econ = (cache_dir / f"economy_{league}.json").exists()
    pd_path = (cache_dir / "poe2_patch_data.bin") if (cache_dir / "poe2_patch_data.bin").is_file() else None
    gd = load_game_data(cache_dir) if has_local_gd else load_game_data()
    econ = (
        load_economy_snapshot(league=league, cache_dir=cache_dir, allow_network=False)
        if has_local_econ
        else load_economy_snapshot(league=league, allow_network=False)
    )
    console.print(
        f"[bold cyan]Starting Stage-3 Batched 6-Lane Native Trainer[/bold cyan] "
        f"(lanes={lanes}, backend={eff_backend}, seconds={seconds}, episodes={episodes}, "
        f"workers={workers}, batch_size={batch_size}, cache_dir={cache_dir})"
    )
    report = run_batch_training(
        lanes=lanes,
        backend=eff_backend,
        seconds=seconds,
        episodes=episodes,
        workers=workers,
        batch_size=batch_size,
        candidates_per_task=candidates_per_task,
        cache_dir=cache_dir,
        patch_data_path=pd_path,
        game_data=gd,
        economy=econ,
        league=league,
        class_filter=class_name,
        ascendancy_filter=ascendancy,
        skill_filter=skill,
        all_skills=all_skills,
        reset_archives=reset,
        gate_margin=gate_margin,
        rng_seed=seed,
    )
    payload = report.to_dict()
    if json_out is not None:
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    console.print(f"[bold green]Batched Native Training Complete:[/bold green]\n{json.dumps(payload, indent=2)}")


if __name__ == "__main__":
    app()
