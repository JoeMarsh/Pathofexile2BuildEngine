---
name: poe2-build-engine
description: Discover, evaluate, simulate, audit, and generate in-game importable Path of Exile 2 builds and Act 1 to Endgame leveling guides backed by live Headless Path of Building 2. Use when the user asks to find PoE2 meta builds (including Day-0 new patch / 1.0 discovery), compare budgets (SSF to Endgame), audit a PoB2 share code, or install an Act 1 to Endgame .build leveling guide into Path of Exile 2.
---

# Path of Exile 2 Build Engine Skill

This repository powers honest, patch-agnostic **Path of Exile 2** build discovery and leveling guide generation backed by live **Headless Path of Building 2** (`PathOfBuildingCommunity/PathOfBuilding-PoE2`).

## First-Time Setup / New Patch Day (PoE2 1.0)

1. Ensure `.venv` exists and the package is installed editable:
   - `python -m venv .venv`
   - `.\.venv\Scripts\pip install -e .` (or `uv pip install --python .venv/Scripts/python.exe -e .`)
2. Bootstrap or update Path of Building 2 + extract game data:
   - First time: `.\.venv\Scripts\poe2-engine setup`
   - On a new patch (e.g. PoE2 1.0): `.\.venv\Scripts\poe2-engine update`
3. Verify all 8 mechanical subsystems pass live PoB2 introspection:
   - `.\.venv\Scripts\poe2-engine audit`
4. Print ready-to-paste MCP server JSON for the user's AI client:
   - `.\.venv\Scripts\poe2-engine mcp-config`

## Core Workflows (CLI or MCP)

### 1. Day-0 Unrestricted Meta Discovery (Zero Curated Skill Bias)
- CLI:
  `.\.venv\Scripts\poe2-engine train --budget league_start,endgame --episodes 400 --iterations 40 --workers 16 --top 10 --reset`
- MCP:
  Call `poe2_start_discovery(budget="endgame", episodes=400, iterations=40, workers=16, all_skills=True, mode="seeded", reset=True)` and monitor with `poe2_discovery_status(job_id=...)`.
- Notes:
  - `--all-skills` is the default on `train` and sweeps all viable player skills + ascendancy-granted main skills (`Kelari`/`Navira`/`Ruzhan` Djinns, Pathfinder Concoctions, `Manifest Weapon`, etc.) across all ascendancies using PoB2 affinity-ranked Pass-1, Factorized Skill x Ascendancy UCB1, live Producer -> Consumer 2-skill combos, 48-hop cross-tree SA, Connected Tree Crossover, and searchable defense profiles.
  - Add `--one-button` / `--lazy` (MCP: `one_button=True`) to search true 1-button lazy builds (zero manual Curse/Mark/Combo buttons, passive `Blasphemy` curse aura when Spirit fits, stored in separate `map_elites_<tier>_one_button.json` archives).
  - Patch `0.5` multi-hit overlaps auto-disable whenever `tree_version != "0_5"` (or with `--strict-single-hit`), keeping Day-0 PoE2 `1.0` sweeps strictly neutral.
  - Archives persist in `data/cache/map_elites_<tier>.json`; omit `--reset` to continue deepening an existing archive.

### 1b. Focused Single-Class, Single-Ascendancy, or Single-Skill Finder & Combo Graph
- Best build/ascendancy for a single **Class** (helps pick an ascendancy):
  `.\.venv\Scripts\poe2-engine build --class Ranger --budget endgame` (add `--from-archive` for instant lookup)
- Best build for a single **Ascendancy** or single **Skill**:
  `.\.venv\Scripts\poe2-engine build --ascendancy "Martial Artist" --budget endgame`
  `.\.venv\Scripts\poe2-engine build --skill "Lightning Arrow" --budget endgame`
- Inspect live PoB2-parsed Producer -> Consumer combos & ascendancy-granted skills:
  `.\.venv\Scripts\poe2-engine combos --top 35 --ascendancy-skills`
- MCP equivalents: `poe2_find_build_for(class_name=..., ascendancy=..., skill=..., one_button=..., from_archive=...)` and `poe2_list_combos(...)`.

### 2. Querying Top Builds Across Budgets & Goals
- Unrestricted top builds (deduplicates only exact `(Ascendancy, Skill)` pairs):
  `.\.venv\Scripts\poe2-engine best --budgets league_start,endgame --goals mapping,bossing --top 10 --export`
- 1-build-per-skill tier-list view:
  `.\.venv\Scripts\poe2-engine best --budgets endgame --goals all_rounder --top 10 --unique-skills`
- MCP equivalent: `poe2_best_builds(...)`.
- Supported budgets: `ssf`, `super_budget`, `league_start`, `mid_game`, `endgame`, comma lists, or `all`.
- Supported goals: `bossing`, `mapping`, `tank`, `value`, `dps`, `all_rounder`, or `all`.

### 3. Auditing or Simulating Any External PoB2 Share Code / XML
- Evaluate honest stats: `.\.venv\Scripts\poe2-engine evaluate <code_or_xml>` (MCP: `poe2_evaluate_pob`)
- Boss + T15 Map Monte Carlo sim: `.\.venv\Scripts\poe2-engine sim <code_or_xml>` (MCP: `poe2_simulate_pob`)
- Audit streamer/poe.ninja build for config padding: `.\.venv\Scripts\poe2-engine audit-pob <code_or_xml>` (MCP: `poe2_audit_pob`)

### 4. Generating an In-Game Importable PoE2 Leveling Guide
- Anchor Act 1 -> Endgame directly to a winning trained build (with automatic early-skill selection, Uncut Gem unlock checks, gold-respec minimization, support-gem continuity, 6 annotated `.build` loadouts, and 1 unified multi-stage PoB2 share code):
  `.\.venv\Scripts\poe2-engine guide --budget endgame --rank 1 --install-poe2`
  or target a specific build:
  `.\.venv\Scripts\poe2-engine guide --budget endgame --ascendancy "Gemling Legionnaire" --skill "Twister" --install-poe2`
- MCP equivalent: `poe2_generate_guide(budget="endgame", rank=1, install_poe2=True)`.
- `--install-poe2` copies the 6 annotated `.build` files directly into `Documents\My Games\Path of Exile 2\BuildPlanner\`.

## Integrity Rules
- Never pad PoB2 config flags (`infer_earned_config` only enables conditions mathematically earned by the build).
- Never bypass SSF constraints (`ssf` tier strictly enforces `0` trade uniques and `0.0 Div` cost).
- Always run `poe2-engine audit` after updating PoB2 data for a new patch.
