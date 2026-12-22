# Waystone device and practice workloads

## Data and reproducibility

The reference is Steam build 27491293. The catalogue comes from the installed game. The intermediate files stay outside version control. Follow the [local game index](local-game-index.md) setup for the tool dependencies. The reader requires a fresh path and does not overwrite an existing exchange.

```powershell
$env:PYTHONPATH = "$PWD/src;$PWD/scripts"
node scripts/read_game_tables.mjs $steam build/game-index/tools build/game-index/waystones.ndjson --maps
python scripts/extract_map_pool.py build/game-index/waystones.ndjson build/game-index/map_pool.py
git diff --no-index src/poe2_engine/map_pool.py build/game-index/map_pool.py
python -m pytest -n 0 tests/test_map_device.py tests/test_arbiter.py tests/test_flask_witness.py
```

Review eligibility and update the resolver before replacing the snapshot. The generated file contains eligible affix identifiers, family IDs, stat ranges, generation sides and first matching positive spawn weights. There are 32 eligible natural T15 rows in Mods domain 6. T15 has tags `high_level_map` and `map_key_high`. T16 uses `map_key_highest`. Domain 36 has eight tablet bases with different tag sets. The eligible rows have level 1 and no generation weight or level override. The catalogue guard fails if those assumptions change.

[PoE2DB's Waystone list](https://poe2db.tw/Waystones) spans multiple tiers and includes entries whose current natural weight is zero. In particular, T15 can roll 15–19% extra lightning damage with 8% more pack size. The 20–24% roll belongs to T16. Additional projectiles have zero natural T15 weight. Ground effects share family 406. A rolled side never exceeds its cap. The map's additional random modifiers from tablets are recorded separately. The allowed family pool for these extra rolls is approximated by the unused T15 families.

[GGG's device change](https://www.pathofexile.com/forum/view-thread/3862213) and the [1.0 tablet guide](https://brandon-van-zyl.github.io/poe2-crafting-guide/endgame/tablets/) support three slots with six modifiers. The [revive reference](https://mgn.gg/poe2/endgame) gives five revives on blank Waystones and zero at six modifiers. The simulation uses a maximum of five softcore retries, decreasing by one per explicit modifier after the first. Hardcore always gets zero. Empty slots have a modelled chance to add league content. The [City option](https://poe2db.tw/us/City) supplies a fourth slot at 25% reduced explicit tablet effect. Integer rounding on fractional tablet effects is a working assumption.

## Scoring model

The normal endgame trainer uses the rolled suite. A low-budget screen samples six maps. Promotion uses 24 maps and finals use 80. Each additional repeat has a new fixed map seed, independent of player RNG. The complete seven workload weights, in order, are 25% juiced, 20% standard, 15% heavy, 15% juiced, 10% standard, 10% stress and 5% basic. Short screens renormalize the sampled rows. These are design weights, not measured player preferences. Explicit custom profiles and the existing offline interleaved route benchmark remain independent controls.

- Basic is a blank Waystone. Standard uses three or four modifiers and one or two magic tablets. Juiced uses six modifiers and three magic tablets. Heavy and stress use high rolls and four-affix rare tablets with Divine Power and Environment of the Exceptional. Some heavy samples enable the City option. Stress forces compatible damage or sustain combinations before filling the remaining slots.
- Roll values feed monster damage channels, elemental penetration, critical hits, armour, evasion, recovery, cooldown, thresholds, speed and ground exposure. [Monster effectiveness](https://poe2db.tw/us/Monster_Effectiveness) extends effective durability. Item rarity, drops and experience never grant player DPS. Proxies for curse uptime, status effects, defensive ratios, critical mitigation, boss affixes and league event sizes are approximate. The difficulty of a specific map is not calibrated from its labels alone.
- Routes start at 50 packs. Count, offsets, gap, magic population and additional encounters vary. The 8-monster centre, 3–24 m gaps, magic chance and partial obstruction are assumptions. Adjacent groups can take collateral damage and contribute pressure before arrival. The model carries lost HP forward once, pays pack recovery once and retains a minimum cleanup time. It does not grant a second proc, shotgun or shatter multiplier. The main simulation still groups rare fights after the ordinary contacts and ends with the map boss. It does not reconstruct terrain, league-specific AI or every encounter mechanic. Some tablet affixes only appear in the report.
- Measured maps/hour divides weighted completions by weighted elapsed time across successes and failures. A quick death gives no completed map credit. The compatibility report groups observed deaths or timeouts by modifier. It requires four observed runs. At least half unsuccessful is marked Avoid, any other failure Caution and no failures Deathless. The combinations are confounded, so the report cannot establish causality or guarantee a safe map.

The [earlier footprint study](wall-wave-audit.md) records the T15 footage and synthetic sensitivity. The open registry question `waystone_adjacent_pack_exposure` tracks the population calibration. Resolve this using complete runs stratified by layout, Waystone, Atlas, tablets, monsters, kills and time before and after each contact.

## Shared Lab contract

The private Lab consumes `practice_encounters()` and `arbiter_profile()`. In the private Lab checkout, set PYTHONPATH to the target engine's src folder, select the matching Preview, then run `python scripts/practice_encounters.py` after regenerating build profiles. This creates a local encounter catalogue with 28 T15 excerpts. Each uses three consecutive packs and one rare in an arena with staggered arrivals. A practice excerpt has one attempt. Real maps in the trainer consume the full workload. The Lab uses the same modifiers and build witnesses but its body collisions, AI, arena size and per-hit mitigation approximations differ. The separate [Arbiter audit](arbiter.md) records the evidence and limitations of the repeat-fight benchmark. Practice modes are independent of build-card previews and leaderboard rules.

## Standard recovery flasks

Steam Flasks rows for Ultimate Life and Mana reference BaseItemTypes 2668 and 2677. ComponentCharges keys FourFlaskLife9 and FourFlaskMana9 have capacity 75 and cost 10. The bases recover 920 life and 310 mana over 30 deciseconds. Mods FlaskIncreasedRecoveryAmount8 has a local 76–80% range. Preview Item.lua calculates the local roll and quality multiplicatively. At 20 quality, the zero-roll control yields 1,104 and 372. The generated 78% items yield 1,965.12 and 662.16. The bridge reads inactive equipped items without enabling temporary PoB effects.

Absent witnessed slots have zero uses. Unique special effects are excluded from the standard model. A legacy snapshot without any flask witness retains the historical quality-only fallback. Standard charges, cost, duration, local recovery, instant fraction and gain feed the simulator, and so do charges per second from belts and passives. Since v3.10 a kill gives 0.5 charges for a normal monster, 2 for magic, 10 for rare and 40 for unique, from the client's own text and monster modifiers. An ordinary flask stops when its resource is full, unless an effect such as Enduring Elixirs keeps it. Kill income is rarely the limit: 21 saved builds scored exactly the same with the old and new charges, while no income at all cost one of them 8.6 points. Carried fractions, the base Power of single monsters and the combination of charge modifiers remain open under `recovery_flask_charge_income`. The Lab reads local flask data from the matching exported PoB slots. Its stored practice loadouts have 180 dual-flask, 71 life-only and 7 mana-only variants. Legacy cards and ranked replays retain their original rules.

## Matched replay and throughput

The [spatial audit](wall-wave-audit.md) supplied two Smith of Kitava endgame evaluations and three rotation probes. Hold the Preview stats, rotation, geometry and pack options fixed. Run simulate_build_suite with seeds 1000 through 1029 for each input at 6 maps and 10 boss runs, then 80 maps and 80 boss runs. The table gives the mean of the 30 larger evaluations. Each column adds one change. The last column supplies the same standard 78% pair to every stats block to isolate the effect of using item data. This controlled comparison does not measure the distribution of flask rolls in the website catalogue.

| Setup | v3.5 sim | Maps | + Arbiter | + flasks | Maps/h before → final | Completion before → final |
|---|---:|---:|---:|---:|---:|---:|
| Wall + Sunder | 46.45 | 44.07 | 45.00 | 47.61 | 19.34 → 17.74 | 97.0% → 81.4% |
| Wall + Earthquake | 38.98 | 37.84 | 38.20 | 40.91 | 15.54 → 14.35 | 95.2% → 80.0% |
| Sunder | 32.27 | 24.73 | 25.95 | 27.84 | 13.93 → 11.15 | 93.5% → 67.9% |
| Wall + Earthshatter | 27.81 | 16.79 | 17.48 | 26.22 | 15.48 → 12.69 | 92.6% → 68.8% |
| Wall + Rolling Slam | 15.82 | 13.71 | 14.48 | 18.48 | 12.20 → 10.55 | 87.1% → 68.2% |

Wall + Sunder's deathless rate rose from 73.6% to 79.3% while completion fell. Losing retries on dangerous maps makes surviving the first attempt especially important. With fixed PoB scores of 50.24 and 51.99, applying joint_fitness to the mean simulations gives 48.15 → 48.80 for Wall + Sunder and 41.14 → 38.71 for solo Sunder. These are estimates for these inputs only.

Median simulation cost increased from 7.85 to 10.45 ms at screening and 61.29 to 105.48 ms at finals. This comparison alternated the two simulator versions in one process across five inputs and twelve seeds (1000–1011), after a warm-up per input and budget. Both versions received identical stats with the standard flask witness.

For a complete training episode use a fresh output directory per run and set PYTHONHASHSEED to 0 with Preview bc8bf09e0.

```powershell
python scripts/benchmark_packages.py --root build/encounter-trial --policy packages --seed 42 --skills Sunder --ascendancy "Smith of Kitava" --iterations 40 --episodes 1
```

The two baseline runs took 139.73 and 113.44 seconds. Maps alone took 101.39 seconds, maps plus Arbiter 108.42 seconds and the complete version 133.64 seconds. Episode fitness changed from 42.25 to 39.59, 39.86 and 40.11 respectively at the same 492,913 effective DPS. The complete run falls inside baseline variation. More interleaved episodes are needed to measure overall training throughput reliably.

## Live partner regression

The independent live Preview fixture in tests/test_skill_geometry_sim.py uses a different gear and support context from the frozen replays above. Its original seed 202601 with 14 maps and 12 boss runs gave Sunder 15.4 maps/hour versus Stampede 14.3, but only 65.8% versus 76.2% deathless and 34.03 versus 37.24 combined. A small screen can misrank a promising partner.

The regression now compares means across seeds 202601–202610 with 80 maps and 80 boss runs each, preserving the original paid damage, pack selection and safety checks. The softcore means are 41.81 for Sunder, 31.75 for Stampede and 43.66 for Earthquake, with 15.85, 12.83 and 14.07 maps/hour respectively. This is a comparison of partners on one build. It does not establish a universal winner.
