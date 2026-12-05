# Path of Exile 2 Build Engine (CLI + MCP Server + Day-0 Meta Finder)

An honest, patch-agnostic **Path of Exile 2** build discovery, simulation, and in-game leveling guide engine powered directly by **Headless Path of Building 2** (`PathOfBuildingCommunity/PathOfBuilding-PoE2`).

<img width="2302" height="1893" alt="Screenshot 2026-12-05 021038" src="https://github.com/user-attachments/assets/9b9d40fb-4dc0-4531-a77e-ad1770d57acc" />


- **Day-0 Patch / 1.0 Meta Discovery + v0.3.0 Theorycrafting Engine**: Pulls *every* real skill, ascendancy-granted skill (e.g. Djinn minions, Pathfinder Concoctions, Manifest Weapon), support, class, ascendancy, passive node, keystone, base, and unique straight from PoB2 (`poe2-engine update`). Auto-parses a **Producer → Consumer 2-skill combo graph** (Lightning Rod, Tempest Bell, Elemental Infusions, Drenched Plants, Whirlwinds, Corpses, Charges), pairs slow boss nukes with **Set-2 Map Clear Skills** (e.g. `Plasma Blast` + `Galvanic Shards`), searches both **Defense Profiles** (`es_hybrid`, `life_evasion`, `life_armour`) and **Offense Scaling Axes** (`hit_crit`, `bleed`, `ignite`, `poison`, `minion_spirit`), evaluates **2-unique synergy pairs**, and optimizes across CPU cores via **Adaptive Stagnation-Damped Factorized UCB1**, 48-hop cross-tree SA, and Connected Tree Crossover.
- **One-Button / Lazy Build Mode (`--one-button` / `--lazy`) & Focused Class/Ascendancy/Skill Finder (`poe2-engine build`)**: Find the best build for any single **Class** (to decide which ascendancy to pick), single **Ascendancy**, or single **Skill**, or toggle `--one-button` for true lazy builds (standalone 1-button skills + passive `Blasphemy` curse aura, zero manual debuff buttons, saved to separate `*_one_button.json` archives).
- **Zero Fake PoB Padding**: Evaluates against honest Lv 82 Pinnacle Bosses with strictly earned combat conditions (`infer_earned_config`), live PoB2 Curses/Marks/Exposure/Spirit buffs/Runes/Catalysts/Anoints/Jewels, Dual Weapon-Set Passive Splits, and a tick-by-tick Pinnacle Boss + Juiced T15 Waystone Map combat simulator.
- **In-Game Importable Leveling Guides**: Generates Act 1 → Endgame leveling roadmaps with automatic early-skill pivots, Uncut Gem unlock checks, gold-respec minimization, support-gem continuity, a **6-stage annotated PoE2 BuildPlanner `.build` loadout pack** (`--install-poe2`), and a **single unified multi-stage PoB2 share code**.
- **Local Browser Web GUI (`Launch_UI.bat` or `poe2-engine ui`)**: Zero Windows code-signing or SmartScreen warnings — runs locally on `http://127.0.0.1:8765` with real-time Server-Sent Events (SSE) streaming of live rankings, animated new-record flashes, an SVG live fitness evolution chart, MAP-Elites niche heatmap, worker ticker, 1-click **Improve This Build**, **Copy PoB2 Share Code**, and **Install `.build` Guide to PoE2**.
- **Built-in MCP Server (`poe2-engine-mcp`)**: Connect directly to **Claude Desktop, Cursor, Antigravity, Windsurf, or Claude Code** via stdio MCP.

---

## Zero-Effort Setup: Just Give This Prompt to Your AI

Copy and paste the block below into **Claude Code, Cursor, Antigravity, Codex, or Windsurf** — your AI will install everything, bootstrap Headless Path of Building 2, verify all 8 mechanical subsystems, and connect the MCP server for you:

```text
Set up Path of Exile 2 Build Engine on my machine so you can find meta builds, audit PoB2 share codes, and generate in-game PoE2 leveling guides for me:

1. Clone https://github.com/JoeMarsh/Pathofexile2BuildEngine.git (or use the current directory if already cloned) and create a Python 3.11+ virtual environment (.venv).
2. Install the package editable inside .venv (`uv pip install --python .venv/Scripts/python.exe -e .` or `.venv/Scripts/pip install -e .`).
3. Run `.venv/Scripts/poe2-engine setup` (this automatically clones PathOfBuildingCommunity/PathOfBuilding-PoE2 with its bundled LuaJIT runtime and extracts the active PoE2 passive tree, gems, bases, and uniques).
4. Run `.venv/Scripts/poe2-engine audit` and verify all 8/8 mechanical subsystems report PASS.
5. Run `.venv/Scripts/poe2-engine mcp-config` and add the printed `poe2-build-engine` MCP server entry to my AI client's MCP configuration (or tell me the exact file where to paste it).
6. Once verified, ask me whether I want to:
   (a) run a fresh Day-0 unrestricted meta discovery sweep (`poe2-engine train --budget league_start,endgame --episodes 400 --iterations 40 --workers 16 --reset`),
   (b) audit/simulate a PoB2 share code I paste, or
   (c) generate and install an Act 1 -> Endgame in-game PoE2 `.build` leveling guide (`poe2-engine guide --install-poe2`).
```

> **Platform Note:** Windows works completely out of the box because `PathOfBuildingCommunity/PathOfBuilding-PoE2` bundles `runtime/lua51.dll`. Requires **Git** and **Python 3.11+**.

---

## Easiest Way to Run (Windows): Double-Click `Launch_UI.bat`

No terminal needed, no unsigned `.exe` SmartScreen warnings:
1. Install **Python 3.11+** and **Git**, then clone or download this repo.
2. Double-click **`Launch_UI.bat`** — it automatically creates `.venv`, installs dependencies, bootstraps Headless Path of Building 2 on first run, and opens the live Web GUI at `http://127.0.0.1:8765`.
3. Or launch from terminal anytime: `.\.venv\Scripts\poe2-engine ui`

---

## Manual 3-Command Setup

```powershell
# 1. Create venv & install (includes CLI + MCP server)
python -m venv .venv
.\.venv\Scripts\pip install -e .

# 2. Clone PathOfBuilding-PoE2 + extract tree, gems, bases, and uniques
.\.venv\Scripts\poe2-engine setup

# 3. Verify all 8 live PoB2 subsystems pass
.\.venv\Scripts\poe2-engine audit
```

---

## Connecting the MCP Server to Your AI

Run `poe2-engine mcp-config` to print the exact path for your virtual environment, then paste it into your AI client's MCP config (`claude_desktop_config.json`, `.cursor/mcp.json`, Antigravity MCP config, etc.):

```json
{
  "mcpServers": {
    "poe2-build-engine": {
      "command": "C:/path/to/Pathofexile2BuildEngine/.venv/Scripts/poe2-engine-mcp.exe",
      "args": []
    }
  }
}
```

### Available MCP Tools

| Tool | Speed | What It Does |
|---|---|---|
| `poe2_engine_status` | `< 50 ms` | Shows PoB2 tree version, extracted counts, and all trained tier archives |
| `poe2_update_pob2` | `~5-15 s` | Pulls the latest `PathOfBuilding-PoE2` patch (e.g. PoE2 1.0) and re-extracts game data |
| `poe2_best_builds` | `< 50 ms` | Queries trained archives by budget (`ssf`, `super_budget`, `league_start`, `mid_game`, `endgame`, `all`), goal (`bossing`, `mapping`, `tank`, `value`, `dps`, `all_rounder`), `unique_skills=True/False`, `one_button=True/False`, or class/ascendancy/skill |
| `poe2_find_build_for` | `< 50 ms` / Async | Finds the best build(s) for a single **Class** (compare ascendancies), single **Ascendancy**, or single **Skill** (instant archive lookup or focused affinity-ranked sweep, with `one_button` option) |
| `poe2_improve_build` | Async | Deeply optimizes **ONE specific build** (by `--rank` from your Top N list or `ascendancy` + `skill`) starting from its saved archive elite |
| `poe2_list_combos` | `< 50 ms` | Inspects the live PoB2-parsed **Producer → Consumer 2-skill combo graph** & ascendancy-granted main skills |
| `poe2_evaluate_pob` | `~2 s` | Evaluates any PoB2 share code / XML in live Headless PoB2 |
| `poe2_simulate_pob` | `~3 s` | Runs Pinnacle Boss + Juiced T15 Waystone Map Monte Carlo sim on any PoB2 code |
| `poe2_audit_pob` | `~3 s` | Diffs a streamer / `poe.ninja` PoB2 code against honest settings and flags fake config padding |
| `poe2_generate_guide` | `~30 s` | Builds an Act 1 → Endgame leveling guide (`one_button=True/False`), 6-stage PoE2 `.build` pack (optional `install_poe2=True`), and unified multi-stage PoB2 share code |
| `poe2_start_discovery` | Instant | Launches a background Day-0 unrestricted `--all-skills` MAP-Elites training sweep (`one_button=True/False`, returns `job_id`, never hits MCP timeouts) |
| `poe2_discovery_status` | `< 50 ms` | Monitors live progress, log tail, and top discovered builds of background discovery jobs |

> All LuaJIT/PoB2 calls inside `poe2-engine-mcp` run in isolated child subprocesses so C-level Lua output never corrupts the MCP stdio JSON-RPC stream.

---

## Day-0 New Patch / PoE2 1.0 Meta Discovery Playbook

When a brand-new patch or **PoE2 1.0** drops and Path of Building 2 updates:

```powershell
# 1. Pull latest PoB2 tree/gems/classes/uniques and re-extract cache
.\.venv\Scripts\poe2-engine update

# 2. Verify all 8 mechanical subsystems against the new patch data
.\.venv\Scripts\poe2-engine audit

# 3. Discover the new meta across ALL skills x ALL ascendancies (~6-8 min per tier on 16 cores)
#    (Patch 0.5 multi-hit overlaps auto-disable on any new tree version for pure Day-0 neutrality!)
.\.venv\Scripts\poe2-engine train --budget league_start,endgame --episodes 400 --iterations 40 --workers 16 --top 10 --reset

# 4. Query top cross-tier League-Start -> Endgame builds (or add --unique-skills for a 1-per-skill tier list)
.\.venv\Scripts\poe2-engine best --budgets league_start,endgame --goals mapping,bossing --top 10 --export
.\.venv\Scripts\poe2-engine best --budgets endgame --goals all_rounder --top 10 --unique-skills

# 5. Generate an Act 1 -> Endgame guide for the #1 discovered build and install into PoE2 in-game BuildPlanner!
.\.venv\Scripts\poe2-engine guide --budget endgame --rank 1 --install-poe2

# 6. Focused Class / Ascendancy / Skill finder, One-Button Lazy mode, & Producer -> Consumer combos:
.\.venv\Scripts\poe2-engine combos --top 35 --ascendancy-skills
.\.venv\Scripts\poe2-engine build --class Ranger --budget endgame                 # compare Ranger ascendancies
.\.venv\Scripts\poe2-engine build --ascendancy "Martial Artist" --budget endgame  # best build for one ascendancy
.\.venv\Scripts\poe2-engine build --skill "Lightning Arrow" --budget endgame      # best ascendancy for one skill
.\.venv\Scripts\poe2-engine improve --rank 1 --unique-skills --budget endgame      # deeply polish one specific build (Before -> After)
.\.venv\Scripts\poe2-engine best --budgets endgame --goals all_rounder --one-button --unique-skills --top 10
.\.venv\Scripts\poe2-engine train --budget endgame --one-button --episodes 250 --workers 16
```

### Recommended Training Presets (Per Tier)

| Preset | Flags | Time (16 cores / 8 cores) | Best For |
|---|---|---:|---|
| **Quick First Sweep** | `--episodes 200 --iterations 25` | `~3 min / ~6 min` | Sweeps **100% of all 160+ skills** at least once to spot immediate Day-0 standouts |
| **Recommended Default** | `--episodes 400 --iterations 40` *(default!)* | `~7 min / ~13 min` | Sweeps all skills + Factorized UCB1 cross-breeding + **48-hop cross-tree SA & Tree Crossover** |
| **Deep Off-Meta Hunt** | `--episodes 1000 --iterations 40` | `~18 min / ~35 min` | Multi-generation Tree Crossover, cross-defense pivots (CI/ES Rangers, etc.), deep sleepers |
| **Overnight All-Tiers** | `--budget all --episodes 1000 --iterations 50` | `~1.5 hrs / ~3 hrs` | Full `ssf` → `endgame` meta map across every budget bracket |

> **Tip for First-Time Lists:** Run `poe2-engine best --budgets endgame --goals all_rounder --top 10 --unique-skills` for a clean **Top 10 distinct skills** tier-list overview, then run without `--unique-skills` to see every top Ascendancy variant for the winning skills.

### Budget Tiers Supported
- `ssf` (`0 Div`, pure self-found craftable rares, strictly zero trade uniques)
- `super_budget` (`0.5 Div` Day-1 starter)
- `league_start` (`2 Div`, 4-link/5-link starter)
- `mid_game` (`25 Div`, 5-link + mid uniques + catalysts/anoints/jewels)
- `endgame` (`150 Div`, full endgame rares/uniques, Soul Cores, 20% Catalysts, Dual Weapon-Set 24/24 split)

---

## Portable AI Skill (`SKILL.md`)

For agents that support skills (Antigravity, Claude Code, Cursor, Codex, Gemini CLI), copy [`skills/poe2-build-engine/SKILL.md`](skills/poe2-build-engine/SKILL.md) into your agent's skills directory so your AI automatically knows the full Day-0 workflow, CLI flags, and MCP tools.

## Development & Tests

```powershell
.\.venv\Scripts\pip install -e ".[dev]"
.\.venv\Scripts\pytest -v
```

