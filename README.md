# Path of Exile 2 Build Engine

An honest, patch-agnostic **Path of Exile 2** build discovery, combat simulation, and in-game leveling guide engine powered directly by **Headless Path of Building 2** (`PathOfBuildingCommunity/PathOfBuilding-PoE2`).

<img width="2302" height="1893" alt="Screenshot 2026-12-05 021038" src="https://github.com/user-attachments/assets/9b9d40fb-4dc0-4531-a77e-ad1770d57acc" />

---

## Quick Start (Windows — Easiest)

No unsigned `.exe` SmartScreen warnings, auto-scales to your CPU threads:

1. Install **Python 3.11+** and **Git**, then clone or download this repo.
2. Double-click **`Launch_UI.bat`** (first run automatically creates `.venv`, installs dependencies, and downloads Headless Path of Building 2).
3. Your browser opens to **`http://127.0.0.1:8765`** — pick a budget/scope and click **Start Run** to watch builds evolve and rank live.

*(Or launch the Web GUI from terminal anytime: `.\.venv\Scripts\poe2-engine ui`)*

> **Instant Pre-Trained Builds:** Download `poe2-0.5-v2-trained-archives.zip` from [Releases](https://github.com/JoeMarsh/Pathofexile2BuildEngine/releases) and extract it into `data/cache/` to browse builds immediately without waiting for a sweep.

---

## What It Does

- **Live Web Foundry (`Launch_UI.bat` / `poe2-engine ui`):** Real-time ranked leaderboard, live SVG fitness curve, MAP-Elites niche grid, worker ticker, 1-click **Improve This Build**, **Copy PoB2 Share Code**, and **Install `.build` Guide to PoE2**.
- **Day-0 Patch / 1.0 Ready (`poe2-engine update`):** Pulls all skills, ascendancy-granted skills, passives, keystones, bases, and uniques straight from PoB2 — auto-parses a **Producer → Consumer 2-skill combo graph**, pairs slow boss nukes with **Set-2 Map Clear Skills**, and searches both **Defense Profiles** (`es_hybrid`, `life_evasion`, `life_armour`) and **Offense Axes** (`hit_crit`, `bleed`, `ignite`, `poison`, `minion_spirit`).
- **Focused Modes:** Search all skills × all ascendancies, compare ascendancies for a **single Class**, find the best build for a **single Ascendancy or Skill**, toggle **One-Button / Lazy Build** mode (passive `Blasphemy` aura, zero manual curses/marks), or deep-polish one build from your Top 10.
- **Zero PoB-Warrior Padding:** Lv 82 Pinnacle Boss + Juiced T15 Waystone Map combat simulator with strictly earned combat conditions (`infer_earned_config`), real skill cadence windows, Deflection-aware Max Hit, and 5 honest budget tiers (`ssf` 0 Div → `endgame` 150 Div).
- **In-Game Leveling Guides & PoB2 Auditor:** Generates Act 1 → Endgame roadmaps with 6 annotated PoE2 BuildPlanner `.build` files (`--install-poe2`) + 1 unified multi-stage PoB2 share code, and audits external streamer/poe.ninja share codes for config padding.

---

## Or Let Your AI Set It Up (MCP Server)

Paste this into **Claude Code, Cursor, Antigravity, Codex, or Windsurf** to install everything and connect the built-in `poe2-engine-mcp` server:

```text
Set up https://github.com/JoeMarsh/Pathofexile2BuildEngine.git on my machine:
1. Create a Python 3.11+ .venv and install editable (`pip install -e .`).
2. Run `.venv/Scripts/poe2-engine setup` and `.venv/Scripts/poe2-engine audit` (verify 8/8 PASS).
3. Run `.venv/Scripts/poe2-engine mcp-config` and add the `poe2-build-engine` MCP server to my AI config.
4. Tell me how to launch the Web GUI (`Launch_UI.bat` / `poe2-engine ui`) and ask what build or discovery run I want first.
```

---

<details>
<summary><b>CLI Cheat Sheet &amp; Day-0 Patch Playbook</b></summary>

```powershell
# Launch local Web GUI (auto-opens http://127.0.0.1:8765)
.\.venv\Scripts\poe2-engine ui

# Day-0 new patch / PoE2 1.0 update + verification
.\.venv\Scripts\poe2-engine update
.\.venv\Scripts\poe2-engine audit

# Unrestricted meta sweep (default: 400 eps, 40 SA steps, auto CPU workers; omit --reset to keep deepening)
.\.venv\Scripts\poe2-engine train --budget league_start,endgame --episodes 400 --reset

# Browse leaderboards (tiers: ssf, super_budget, league_start, mid_game, endgame, all)
.\.venv\Scripts\poe2-engine best --budgets endgame --goals all_rounder --top 10 --unique-skills
.\.venv\Scripts\poe2-engine best --budgets endgame --goals all_rounder --one-button --unique-skills --top 10

# Focused Class / Ascendancy / Skill finder & single-build deep polisher
.\.venv\Scripts\poe2-engine build --class Ranger --budget endgame
.\.venv\Scripts\poe2-engine build --ascendancy "Martial Artist" --budget endgame
.\.venv\Scripts\poe2-engine build --skill "Lightning Arrow" --budget endgame
.\.venv\Scripts\poe2-engine improve --rank 1 --unique-skills --budget endgame

# Inspect live PoB2 Producer -> Consumer combos & ascendancy-granted skills
.\.venv\Scripts\poe2-engine combos --top 35 --ascendancy-skills

# Generate & install Act 1 -> Endgame PoE2 BuildPlanner .build pack + unified PoB2 share code
.\.venv\Scripts\poe2-engine guide --budget endgame --rank 1 --install-poe2
```

</details>

<details>
<summary><b>MCP Tools (12 Tools) &amp; Portable AI Skill</b></summary>

Run `poe2-engine mcp-config` to print the JSON snippet for your AI client, or copy [`skills/poe2-build-engine/SKILL.md`](skills/poe2-build-engine/SKILL.md) into your agent's skills directory.

| Tool | What It Does |
|---|---|
| `poe2_engine_status` | PoB2 tree version, extracted counts, and trained tier archives |
| `poe2_update_pob2` | Pulls latest `PathOfBuilding-PoE2` patch and re-extracts game data |
| `poe2_best_builds` | Instant archive lookup by budget, goal, `unique_skills`, `one_button`, or filters |
| `poe2_find_build_for` | Best build(s) for a single Class, Ascendancy, or Skill (archive or live sweep) |
| `poe2_improve_build` | Deeply polishes one specific build from its saved archive elite |
| `poe2_list_combos` | Live PoB2 Producer → Consumer 2-skill combos & ascendancy-granted skills |
| `poe2_evaluate_pob` / `poe2_simulate_pob` / `poe2_audit_pob` | Evaluate, Boss/T15-sim, or PoB-warrior audit any external PoB2 share code |
| `poe2_generate_guide` | Act 1 → Endgame leveling guide, 6 `.build` loadouts (`install_poe2`), & unified PoB2 code |
| `poe2_start_discovery` / `poe2_discovery_status` | Launch & monitor async multi-core discovery sweeps |

</details>

<details>
<summary><b>Development &amp; Tests</b></summary>

```powershell
python -m venv .venv
.\.venv\Scripts\pip install -e ".[dev]"
.\.venv\Scripts\poe2-engine setup
.\.venv\Scripts\pytest -v
```

</details>
