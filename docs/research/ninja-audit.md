# Unlimited Ninja mechanics audit

Can the generator start from an ascendancy and primary skill and produce a working build a theorycrafter would accept? Compare it with several real characters after generation. Record which decisions worked, which alternatives were reachable and which interactions still need proof.

The [frozen roster](ninja-top20.csv) supplies ranks SC01 through SC20 and HC01 through HC05. A family is a league, ascendancy and skill. The same skill in another league has an independent run and separate references. Unranked rows are excluded. The default is **20 independent seed attempts per family**, or 500 attempts across 25 families. Several attempts can converge. Record both the attempts and the distinct build count.

Start with [the Eviscerate handoff](neon-helium-handoff.md). Progress one family at a time. This is a local research command. It never writes a training population, changes the ordinary tiers, updates PoB, exports a catalogue or publishes.

## What changes in this experiment

- Remove the total and per-item currency ceilings. Use an empty, deterministic economy with no player inventory, price feed or spending bands. The engine can still record internal item estimates and use fallback values in inventory logic and tie breaks. Do not interpret these as market observations. No purchase target, equipment appraisal or price comparison decides the audit result.
- Keep the endgame template, legal item rolls, level, sockets, passives, weapon sets and resource payments. Unlimited currency does not create missing item variants, guarantee access to every roll, grant infinite mana or make the search exhaustive.
- Keep the regular SC or HC fitness objective, dependency search, layout exploration, 12 tree iterations and six-map screen. Survival and DPS are diagnostics. There is no minimum deathless rate, target similarity reward or price penalty in the audit verdict. The generator never reads reference exports or a player-derived seed. Use independent starts without parents or a blueprint.
- The [priced benchmark](discovery-benchmark.md) and normal training remain available separately. No campaign, training archive, website certification or economic conclusions are part of this test.

## Run one family

Use a checkout with the local Preview, its matching game cache and the project Python environment. In PowerShell from the engine root run the following. Substitute the approved paths if your checkout uses a different layout.

~~~powershell
$py = (Resolve-Path .venv/Scripts/python.exe).Path
$env:PYTHONPATH = "$PWD/src"
$env:PYTHONHASHSEED = "0"
$env:POE2_POB_ROOT = (Resolve-Path vendor/PathOfBuilding-PoE2).Path
git rev-parse HEAD
git -C $env:POE2_POB_ROOT rev-parse HEAD
& $py scripts/ninja_audit.py list
~~~

Before inspecting candidates, register the family, patch, revisions, seed range, worker count, reference cohort and checks in a local note. Have a separate reviewer freeze several reference exports, ideally five distinct characters per family. Preserve different play styles and report any sampling bias. One JSON file per character must contain its original poe.ninja character URL in `url` and exported PoB string in `code`. Use stable nonnumeric filenames. Keep this folder outside the run, with no extra JSON files. Never commit it. The generator needs only the family ID and a fresh seed window. Examples use the first SC family.

~~~powershell
$family = "SC01"
$seed = 751001
& $py scripts/ninja_audit.py generate $family --seed $seed --count 20 --workers 2
if ($LASTEXITCODE) { throw "Generation failed" }
$run = "build/ninja-audit/$family/$seed"
Get-Content "$run/frozen.json"
~~~

The command refuses to overwrite a run. Keep failed attempts. A missing freeze file means generation did not finish. Preserve that directory, record the interruption and register a different seed range. Never retry only the winners. The run freezes plans, trial contents, engine and script fingerprints, Preview, data and Python version.

Only after the freeze, supply the reference folder. The same review command can resume interrupted probes with the original inputs. A changed environment, trial, reference manifest or probe plan requires investigation. Never edit a frozen manifest to force a match.

~~~powershell
$refs = (Resolve-Path build/anchor/refs).Path
& $py scripts/ninja_audit.py review $family --seed $seed --references $refs --probe-workers 2
if ($LASTEXITCODE) { throw "Review incomplete. Check the run logs" }
Get-Content "$run/summary.json"
Import-Csv "$run/best.csv" | Format-Table player,seed,score,tree,asc,gear,links
~~~

The example reference folder is for SC01 only. Use separate same-league cohorts for all other families. SC01 and HC03 both use Master at Arms and Eviscerate. Never reuse SC imports as HC evidence.

## Read the evidence in order

1. **Legal attempts.** Read `outcomes.json`, `codes/archive.json` and `codes/imports.json`. Check the original plan against the rebuilt tree, weapon sets, items, links, socket assignments, required payments and witnessed DPS. Reload the selected share code in Preview. Keep rejected attempts in the denominator. The command stops if none survive.
2. **Discovery frequency.** Report verified attempts out of all starts, distinct specs from `distinct.json`, and the fitness winner from `summary.json` and `performance.csv`. Track how many independent seeds meet the declared core mechanic checks. Several players can select the same seed. A repeated seed is one discovery.
3. **Player comparisons.** Inspect `sources.json` and flag import warnings first. Every accepted seed is compared with every reference. With 20 accepted starts and five references expect 100 rows in `comparisons.csv`. Each row in `best.csv` maximises structural overlap for one player, breaking ties by lower seed. The score averages available groups for tree, ascendancy, gear and skills. Each uses symmetric overlap of the compared sets. Inspect `differences.csv` and exact rolls separately. Similarity does not prove mechanics, optimality or affordability.
4. **Why it differed.** Follow each material difference in `inventory.csv` through `events.json` to the original decision. Look for an actual comparison with the preferred option. Mark absent evidence **unobserved**. `investigate.csv` prioritises follow-up. The review probes one recurring difference per category per closest pair. Read `sample/preferences.csv` and `sample/records.jsonl` when probes exist. The diagnostic mode called `paid` checks in-game payments. A forced result cannot establish organic selection.
5. **Resolve or stop.** Follow [mechanic verification and paired controls](discovery-method.md#checking-a-mechanic). Test an effect on and off, expose prerequisites and opportunity costs, and repeat on the intact player if making a claim about their choice. Check uncertain interactions against matching game data, versioned online evidence and in-game observations where necessary. Test generic fixes on matched seeds and then on a newly registered holdout. Keep the original result. Record unresolved conditions and fixes per family.

The summary always requires a mechanics review. Report success only when a naturally selected, reimported build passes the core checks and a reviewer can explain the interactions. A single passing seed demonstrates reachability. Report the actual frequency before claiming repeatability. Stop on material unknowns, invalid sources or unexplained discrepancies.
