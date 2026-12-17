# Path of Exile 2 Build Engine

> Powered by **M.E.T.A.** — *Mathematical Evolution of Theorycrafted Archetypes*

**Browse builds & optimize your own PoB2 live in-browser:** **[poeengine.com](https://poeengine.com)** (free, no ads — 100% client-side Headless PoB2 WASM optimizer, `pobb.in` paste support, leveling roadmaps, trade links & `.build` exports)

A patch-agnostic **Path of Exile 2** build discovery engine, Boss/Map encounter evaluator, and in-game `.build` leveling guide generator built on **Headless Path of Building 2** (`PathOfBuildingCommunity/PathOfBuilding-PoE2`).

![PoE2 Build Engine Live Web GUI](docs/meta-foundry-ui.jpg)

---

## Quick Start (Windows — Easiest)

Runs locally in your browser and auto-scales to your CPU threads:

1. Install **Python 3.11+** and **Git**, then clone or download this repo.
2. Double-click **`Launch_UI.bat`** (first run automatically creates `.venv`, installs dependencies, and downloads Headless Path of Building 2).
3. Your browser opens to **`http://127.0.0.1:8765`** — pick a budget/scope and click **Start Run** to watch builds evolve and rank live.

*(Or launch the Web GUI from terminal anytime: `.\.venv\Scripts\poe2-engine ui`)*

## Quick Start (Linux / macOS)

1. Install **Python 3.11+**, **Git**, and **LuaJIT 2.1** (Arch: `pacman -S luajit`, Debian/Ubuntu: `apt install libluajit-5.1-2`, macOS: `brew install luajit`).
2. Run **`./Launch_UI.sh`** (same first-run bootstrap as the Windows launcher), then open **`http://127.0.0.1:8765`**.

PoB2 only bundles a Windows `lua51.dll`, so on Linux/macOS the engine loads the system `libluajit-5.1` instead (override with `POE2_LUAJIT=/path/to/libluajit-5.1.so`). Windows-only Lua C modules are replaced by pure-Lua shims in `lua/compat/`.

> **Instant Pre-Trained Builds:** Download the latest `trained-archives.zip` from [Releases](https://github.com/JoeMarsh/Pathofexile2BuildEngine/releases) and extract it into `data/cache/` to browse builds immediately without waiting for a sweep.
>
> **Official PoB2 vs. Opt-In Preview Channel (`--pob-channel`):** By default, `poe2-engine setup` and `poe2-engine update` track official [`PathOfBuildingCommunity/PathOfBuilding-PoE2@dev`](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2) for 1:1 parity with vanilla Desktop PoB2. If you want early community PRs (new Uniques, Assassin `Necrotic Poison`, `Impale`, `Ambushing`) plus temporary Shadow `Trap` DPS/cooldown calc shims before they merge upstream, pass `--pob-channel preview` (`poe2-engine update --pob-channel preview`), which pulls [`JoeMarsh/PathOfBuilding-PoE2@poeengine-1.0`](https://github.com/JoeMarsh/PathOfBuilding-PoE2/tree/poeengine-1.0). *Disclaimer: Preview-channel numbers (especially Shadow Traps) may differ in stock Desktop PoB2 until those PRs merge upstream; switch back anytime with `poe2-engine update --pob-channel official`.*

---

## What It Does

- **Live Web Foundry (`Launch_UI.bat` / `poe2-engine ui`):** Zero-CLI Engine v2 dashboard with real-time ranked leaderboard, live SVG fitness curve, MAP-Elites niche grid, **Single-Build Optimize & Compare** (Keep Gear 3,500-Node Scan + Amulet Anoint or Full M.E.T.A. Upgrade), mounted Local Build Explorer (`/explore/`), 1-click **Copy PoB2**, and **Install `.build` Guide to PoE2**.
- **Patch-Agnostic (`poe2-engine update`):** Pulls all skills, ascendancy-granted skills, passives, keystones, bases, and uniques straight from PoB2 — auto-parses a **Producer → Consumer 2-skill combo graph**, pairs slow boss nukes with **Set-2 Map Clear Skills**, and searches **6 Defense Profiles** (`es_hybrid`, `evasion_es`, `ci_es`, `ci_evasion_es`, `life_evasion`, `life_armour`), **Offense Axes** (`hit_crit`, `elemental_hit`, `bleed`, `ignite`, `poison`, `chaos_dot`, `minion_spirit`), and **Stat-Stacker Axes** (`str_stack`, `dex_stack`, `int_stack`, `mana_stack`).
- **Fast Black-Box Combo Discovery (`poe2-engine discover-combos`):** Screens unique, keystone, ascendancy, support, and stat-stacker interactions in parallel LuaJIT PoB2 workers for superadditive synergy spikes, then locks winning blueprints into full MAP-Elites + Pinnacle/T15 combat verification.
- **Focused Modes:** Search all skills × all ascendancies, compare ascendancies for a **single Class**, find the best build for a **single Ascendancy or Skill**, toggle **One-Button / Lazy Build** mode (passive `Blasphemy` aura, zero manual curses/marks), or deep-polish one build from your Top 10.
- **Zero PoB-Warrior Padding:** Lv 82 Pinnacle Boss + Juiced T15 Waystone Map encounter model with strictly earned combat conditions (`infer_earned_config`), `0.00%` desktop PoB2 parity, real skill cadence windows, Deflection-aware Max Hit, and realistic trade/SSF tiers (`League Start` 2 Div → `Mid-Game` 25 Div → `Endgame` 150 Div, plus `SSF` 0 trade uniques).
- **In-Game Leveling Guides & PoB2 Auditor:** Generates Act 1 → Endgame roadmaps with 6 annotated PoE2 BuildPlanner `.build` files (`--install-poe2`) + 1 unified multi-stage PoB2 share code, and audits external streamer/poe.ninja share codes for config padding.

---

## Or Let Your AI Set It Up (MCP Server)

Paste this into **Claude Code, Cursor, Antigravity, Codex, or Windsurf** to install everything and connect the built-in `poe2-engine-mcp` server:

```text
Set up https://github.com/JoeMarsh/Pathofexile2BuildEngine.git on my machine:
1. Create a Python 3.11+ .venv and install editable (`pip install -e .`).
2. Run `.venv/Scripts/poe2-engine setup` and `.venv/Scripts/poe2-engine audit` (verify 9/9 PASS).
3. Run `.venv/Scripts/poe2-engine mcp-config` and add the `poe2-build-engine` MCP server to my AI config.
4. Tell me how to launch the Web GUI (`Launch_UI.bat` / `poe2-engine ui`) and ask what build or discovery run I want first.
```

---

<details>
<summary><b>CLI Cheat Sheet &amp; Patch Playbook</b></summary>

```powershell
# Launch local Web GUI (auto-opens http://127.0.0.1:8765)
.\.venv\Scripts\poe2-engine ui

# Sync latest PoB2 patch + verify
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

# Refresh static showcase website data in site/ from trained archives
.\.venv\Scripts\poe2-engine export-site
```

</details>

<details>
<summary><b>Static Build Showcase Website (GitHub Pages / Vercel)</b></summary>

The `site/` folder is a zero-build static web app featuring an interactive DPS/EHP/Clear Meta Explorer, interactive PoE2 passive tree constellation renderer (all classes & ascendancies), side-by-side build comparator, 3-click Build Matcher, PoB2 share code export, and 6-stage `.build` leveling pack downloads.

1. **Refresh `site/data/` after any training sweep or PoE2 patch:**
   ```powershell
   .\.venv\Scripts\poe2-engine export-site
   ```
   The endgame **Engine Combo** panel compares bossing and mapping for the chosen playstyle. Expand a setup to see the swaps, evidence and its PoB code. The main stats, rankings and header copy action still use the guide. Optimizer exports also include role-specific `.pob.txt` files for upgrades.

   - Bossing ranks sustained single-target damage without adds. Mapping ranks simulated completed T15 maps per elapsed hour. The offline Waystone pack supplies compact and extended routes across three layouts. Every eligible candidate runs the same two batches of 18 attempts. Without that optional pack the bundled T15 profile supplies a single synthetic route for six attempts.
   - Mapping DPS divides the life of cleared packs, magic monsters and rares by time in those fights, including time lost on failed contacts. The hourly rate includes travel, the map boss, portal retries and failed attempts through the last required objective. Looting and hideout time are excluded. The map boss uses the same candidate's conservative Pinnacle damage probe. These are simulation results. Coverage, action timing and incoming attacks are modeled.
   - The engine requires higher completed maps/hour in both batches, at least as many completions overall, a gain of at least 0.5%, and deathless trials for Hardcore upgrades. Mapping DPS breaks ties. The comparison lists the other legal setups and explains rejections. Changes apply to the role recommendations only. Training rewards and the public leaderboard keep their existing metrics.
   - The search keeps the main skill, weapon type and passive tree. It screens the local skill, support and unique catalogs for compatible changes, then tests a shortlist of singles, pairs and triples in PoB. Each selected component must improve the result compared with removing that swap. The combined improvement can come from independent effects. Only a positive interaction indicates performance above the product of individual gains.
   - By default the search uses depth 1. Increase `export-site --loadout-depth 3` up to depth 8 for a wider, slower search. Results reflect the candidates tested. The engine retains the guide if it cannot reproduce a baseline or reopen a winning export. Softcore allows up to a 5% drop in effective HP and each max hit. Hardcore requires those values to hold or improve.
   - Completed searches are cached per setup, playstyle, search settings, prices, engine inputs and local PoB revision. Running `export-site --no-pob` requires matching verified entries. Run the default export to rebuild missing entries.
2. **Preview locally:**
   ```powershell
   python -m http.server 8080 -d site
   ```
3. **Deploy automatically (live at [poeengine.com](https://poeengine.com)):**
   - **Vercel (Primary):** Configured via [`vercel.json`](vercel.json) (`outputDirectory: "site"`) and linked to `poeengine.com`. Pushing updated `site/` data to `main` (or running `npx vercel --prod`) deploys directly to `https://poeengine.com`.
   - **GitHub Pages (Mirror):** Enable **Settings → Pages → Source: GitHub Actions**; pushes touching `site/` automatically deploy via [`.github/workflows/deploy-site.yml`](.github/workflows/deploy-site.yml).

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

---

## License & Attribution

Licensed under the [Apache License 2.0](LICENSE) — free to use, modify, fork, and build on (including commercially), provided you keep the copyright and attribution in [NOTICE](NOTICE) (crediting **Joe Marsh** and linking back to [poeengine.com](https://poeengine.com) / this repository).
