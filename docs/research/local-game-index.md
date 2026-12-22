# Local game mechanics index

Use the local SQLite index for repeated lookups of skill stats, level scaling, quality, costs, item modifiers, passive effects and game constants. Keep the original Steam bundles as the source for occasional questions. Add a table to the extractor when it answers a recurring question and its columns can be validated. No assets, character PoBs or prices enter the index.

## Checking a snapshot

Follow the [mechanics evidence checks](discovery-method.md#checking-a-mechanic) when using these values. The Steam ID identifies files. Confirm the corresponding game patch separately. Only accept online mechanics evidence for PoE2 1.0.0 or later that applies to that patch. Keep the SQLite database, Steam files and extracted data local.

## Measurement

On 18 December 2026 the local Steam build was 27464856. Of the 1,393 schema entries marked compatible with PoE2, 1,096 table paths matched the installed Data/Balance bundle directory. The index decoded selected columns from 22 of those tables. A path match alone says nothing about whether all its columns are understood. The index includes internal, disabled, player and monster records. Raw row counts do not represent obtainable gems or gear.

| Measurement | Result |
|---|---:|
| Source rows | 226,077 |
| Normalized stat relationships | 129,322 |
| Stat IDs | 30,151 |
| Effect stat sets | 9,981 |
| Level-specific stat set rows | 60,242 |
| Modifiers | 18,698 |
| Passive records | 10,948 |
| Database | 88,125,440 bytes, about 84 MiB |
| Rebuild with warm OS cache, excluding tool setup | 4.07 seconds |

Measured with one open Python connection, 1,000 calls per skill, warm cache. Median and 95th-percentile times include reading, joining and decoding each skill's rows. Starting a Python process for each lookup would add overhead.

| Skill | Median | p95 |
|---|---:|---:|
| Eviscerate | 0.67 ms | 1.57 ms |
| Engage | 0.72 ms | 1.28 ms |
| Medved's Felling | 0.63 ms | 1.23 ms |

## Use the existing index

Run from the repository root with the engine environment active. Set the paths for this machine. If another checkout already holds the database, point `$db` at that file. A missing database requires the setup below. The CLI opens lookups read-only. Stop on a failed freshness check.

~~~powershell
$env:PYTHONPATH = "$PWD/src"
$steam = "F:/SteamLibrary/steamapps/common/Path of Exile 2"
$db = "build/game-index/game.sqlite"
$lookup = @("scripts/game_index.py", "--db", $db, "--steam", $steam)
python @lookup info
if ($LASTEXITCODE -ne 0) { throw "Check the client and database before continuing." }
python @lookup search "Withering Presence" --table GrantedEffects
python @lookup skill WitheringPresencePlayer --level 21
python @lookup skill Comet --level 20
python @lookup sources enable_third_weapon_set
~~~

For example, the measured client has both `WitheringPresencePlayer` and `UniqueWitheringPresencePlayer`. Inspect the current rows with `python @lookup row GrantedEffects 449`, substituting the returned row ID. In the pilot the regular level 21 skill had a 1,400 ms pulse interval. The interval alone cannot establish ten sustained Wither stacks.

Use the returned row number from the current search after a patch. A `rid` is a zero-based table row. Passive tree graph IDs are separate fields. Search prefers exact names, then prefixes and finally substrings. For precise reverse lookups, `sources` expects the full stat ID, preserving punctuation.

~~~python
from pathlib import Path
from poe2_engine.game_index import GameIndex

steam = Path("F:/SteamLibrary/steamapps/common/Path of Exile 2")
with GameIndex(Path("build/game-index/game.sqlite"), steam=steam) as game:
    skill = game.skill("Engage", level=20)
    print(skill["effect"]["Id"])
    print(skill["parts"][0]["stats"])
    for row in game.search("Greentusk", table="Mods"):
        print(game.facts(row["source"], row["rid"]))
    print(game.sources("enable_third_weapon_set"))
~~~

Open one connection per worker thread. Use the socketable gem relation to distinguish player skills from monster skills that share a name. Single-level supports resolve to level 1. For ambiguous names use the internal GrantedEffects ID. Effects retain separate stat sets. An implicit flag carries no numeric value, a modifier range has low and high values, and quality fields retain their raw per-mille units. Raw numbers still require the relevant game rules, scaling and eligibility checks. The generic `row` command shows selected original columns alongside their normalized stat links.

## When the index has no answer

The index holds about 34 tables. The installed client has about 1,100 readable ones, and text files for monsters, objects and animations. On 22 December 2026 only 5 of 210 audit claims cited such a file. Several estimates in the simulator were guesses although the client had the number, for example the reach of a Minion's attack. Look in the client before you estimate or call a claim blocked.

~~~powershell
$tools = "build/game-index/tools"
node scripts/client_files.mjs $steam $tools build/client tables GeometryAttack MonsterVarieties PackFormation
node scripts/client_files.mjs $steam $tools build/client paths
node scripts/client_files.mjs $steam $tools build/client files metadata/monsters/monster.ot
~~~

Each call takes a few seconds and only reads. `schema.json` in the tools folder lists the table names. Useful places:

| Question | Where |
|---|---|
| What does a Minion or monster attack with, how large is it, when does it notice the player | `MonsterVarieties`, then its `GrantedEffects` and their stat sets |
| Shape of an attack, delay, projectiles of a monster | `GeometryAttack`, `GeometryTrigger`, `GeometryProjectiles`, `MonsterProjectileAttack` |
| How far apart ranks of a patrol stand | `PackFormation`, scripted groups only |
| Exact wording of a keyword | `KeywordPopups` |
| When a hit lands in an animation | `.act`, `.ao` and `.aoc` files, found with `paths` |

Unnamed columns are printed as `c` with a number. Their meaning is a guess until it is tested against known rows. Monster behaviour, server timing and the spread of ordinary packs are not in the client. Say in the evidence whether a value comes from the index, a client file, Preview or the web. Keep the output out of Git.

## Rebuild after a patch

Python 3.11 or later and Node 20 or later are required for extraction. The pilot used Python 3.12.13 and Node 24.13.1. The reader uses the pinned layout of [pathofexile-dat](https://www.npmjs.com/package/pathofexile-dat) and the [community table schema](https://github.com/poe-tool-dev/dat-schema). Only setup downloads tools and the public schema. Extraction reads the local client files. The pilot used schema format 7 with SHA-256 `232de549d8cc2851cd1d96be8591c9316722b0f517d765c6a949d35465ec1623`. Retain the matching schema for historical reproduction. The latest release may change.

~~~powershell
$env:PYTHONPATH = "$PWD/src"
$steam = "F:\SteamLibrary\steamapps\common\Path of Exile 2"
npm.cmd install --prefix build/game-index/tools --ignore-scripts --no-audit --no-fund pathofexile-dat@15.2.0 pathofexile-dat-schema@8.0.0 ooz-wasm@2.0.0
curl.exe -fsSL "https://github.com/poe-tool-dev/dat-schema/releases/download/latest/schema.min.json" -o build/game-index/tools/schema.json
python scripts/game_index.py --steam $steam build
python -m pytest -q tests/test_game_index.py
~~~

To retain a prior snapshot, add `--db build/game-index/other.sqlite` before the command. Use a destination outside the game directory. The importer checks the Steam manifest if present, bundle index size and modification time, schema version and row widths, stat pair counts and references. It builds in a temporary directory, validates the DB and replaces the local cache only after success. A schema mismatch requires checking the affected table and reader. Do not silently accept changed layouts.

## What the pilot established

- The installed Eviscerate data requires one Frenzy charge, forbids gaining Frenzy during use and grants three base strikes per consumed charge. Normal quality adds 50 per mille per quality point to that strike count. Kill-dependent extensions remain separate.
- Level 20 Engage lists three Frenzy charges for a qualifying Parried consumption. Its primary stat set includes a restriction on applying Parried. The Greentusk modifier has separate main-hand and off-hand aliases. Those aliases alone cannot prove server-side event ordering or the number of activations.
- Medved's Felling exposes a 20% maximum Rage gain on melee hit, 1% life per five Rage and 5% increased attack speed per five Rage. This evidence supplies the numbers. Combat simulation must still check payment and hit eligibility.
- Manifold Master exposes a third weapon set and a 20% reduction in global weapon attribute requirements. Its passive tree graph ID is 50042 on this build.
- The balance tables do not establish the full market value of a build, the roll distribution for every unique, actual boss behaviour, server-only code or the order of events during a weapon swap. Treat unverified interactions as open questions. Keep reference exports separate from blind training.
