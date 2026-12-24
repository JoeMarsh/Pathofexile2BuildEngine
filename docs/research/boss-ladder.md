# Boss ladder

The endgame boss test is a ladder of five 1.0 fights, easiest first. It replaces the four-boss suite in which every boss had to be beaten. A build qualifies on the lower rungs and gets credit for how far up it goes. Scripts live in `poe2_engine.pinnacle`, rungs and minimums in `poe2_engine.sim` (`PINNACLE_SUITE_KEYS`, `QUALIFYING_MINIMUM`, `ladder_result`).

| Rung | Boss | Level | Life and shield | Damage to kill | Phases | Tests |
|---|---|---|---|---|---|---|
| 1 | Hask, the Fallen Son | 79, tier 15 map boss | 1.80M | 1.80M | 1 | Basic damage |
| 2 | Sevira, Sovereign of Silas | 80 | 5.41M | 10.0M | 2, one refill at 15% | Large physical hits |
| 3 | Xesht, quest version | 79 | 10.38M | 10.4M | 1 | One long bar |
| 4 | The Arbiter of Divinity, repeat | 82 | 9.46M | 18.0M | 2, one refill at 10% | Many overlapping hits, lightning |
| 5 | The Arbiter of Ash, repeat | 82 | 9.40M | 15.3M | 2, one refill at 37% | Position checks that kill, long absences |

Divinity needs more damage than Ash. It sits below Ash because its largest hits are about a tenth of the Ash corridor, and saved builds beat it more often in the simulator. The Arbiter of Ash keeps its own page: [arbiter.md](arbiter.md).

## What a build has to beat

| Budget | Bosses | Maps |
|---|---|---|
| Endgame, SSF | Rungs 1 and 2 | Up to juiced T15 |
| Mid | Rung 1 | Up to standard T15 |
| Lower budgets | The boss and map of their own tier | The same |

A rung is beaten when at least 88% of first attempts win. Harder rungs never disqualify a build. They count toward its score, so strong builds still rank first. Map difficulty works the same way: semi juiced, juiced and full. Full is a stretch goal. It lacks rare monster modifiers and second bosses, so treat it as a lower bound (see [t15-map-content.md](t15-map-content.md)).

## Where the numbers come from

- **Life.** Client `DefaultMonsterStats.MonsterLife` for the level, times the variety's life multiplier, times 29 (`MonsterUnique2`, 2,800% more). `MonsterTypes.EnergyShieldFromLife` turns 5% to 25% of it into energy shield. The result was compared with damage counters on 1.0 footage: Hask 1.79M to 1.80M, Sevira 3.59M to 3.62M on both bars, Xesht 9.79M to 9.92M, Divinity 8.49M to 8.58M on both bars, Ash 9.39M to 9.41M against 9.46M computed.
- **Damage.** Client `DefaultMonsterStats.Damage` times the variety's damage multiplier, times the percentage and conversion on each skill record.
- **Damage cut of 35%.** The client modifier `MonsterUnique5` sits in the same set as the life modifier that fits every boss. The scripts apply it to all five. No landed hit has confirmed it. Registry rule `unique_monster_damage_cut`.
- **Refills and pauses.** Sevira's first bar locked at 9.5, 14, 15.5 and 21% in four fights. She then cannot be hurt for 21 to 29 seconds, walking included, and fights on with a full bar. The scripts use 15% and 21 seconds. Divinity stops at 10% and refills with shield.
- **Attack timing.** Cooldowns, shared cooldowns, animation lengths and most contact times are client records. See the next section. Registry rule `ladder_boss_attack_timing`.

## How a boss chooses its next attack

GGG's fights are neither fully scripted nor fully random. The opener and the change of phase are fixed. In between the boss picks among the attacks that are off cooldown and in range. An attack lasts as long as its animation and its hits land at fixed points of it, as [GGG describes](https://www.youtube.com/watch?v=MxyufdrIQn8&t=1876s). The weights live in AI scripts that the client does not contain. Patch notes show that they exist: one fix made a monster ["less likely to repeatedly use"](https://www.pathofexile.com/forum/view-thread/3695606) a skill.

Sevira's second bar was timed frame by frame for 58 seconds.

| Model | Fits her 22 choices |
|---|---|
| Even random pick among ready attacks | Yes |
| Fixed priority | No |
| Our former fixed list | No, 10 of 37 attacks matched |

In 16 of 20 cases the next attack began within 0.3 seconds. The others took 1.5 to 1.8 seconds longer, perhaps to walk. `pinnacle.choose_action` plays this model for all five bosses. In the simulator Sevira makes 22 attacks and 30 contacts in the same time, as on the footage. The former lists repeated every 14 to 18 seconds and ignored cooldowns of up to 45 seconds.

Hask was checked as well, on 22 December. Minions hide him in the only 1.0 kill found, so three fights of [Azarian](https://www.youtube.com/watch?v=f2wklRxzi8Q&t=2s) were timed instead ([second](https://www.youtube.com/watch?v=jrqO0y0lOac&t=14s), [third, at range](https://www.youtube.com/watch?v=x_z7VzxWLA8&t=10s)). He shares Hask's animations, skills and cooldowns. The same AI is assumed. Across 70 choices in the two close fights an even pick fits: 27 plain swings against 21 expected, where 15 to 27 is normal. The best fixed order explains no more choices than shuffled data does. The bosses attack 17 to 19 times a minute up close and 12 to 14 at range, where they never swing and walk for about a second between attacks.

Xesht and the two Arbiters use the same model without this check. Range and the player's position are not modelled, so a ranged player faces somewhat more attacks here than in the game.

Footage, read on 2026-12-21: Hask [48 second kill](https://www.youtube.com/watch?v=9ah-BfIb0v4&t=4122s), Sevira [attacks](https://www.youtube.com/watch?v=JljflOf3qU4&t=20s), [refill](https://www.youtube.com/watch?v=ZfNQ4_jUk38&t=67s) and [deaths](https://www.youtube.com/watch?v=Ea8LWd39q9Q&t=430s), Xesht [longest kill found](https://www.youtube.com/watch?v=ye3Qd-OyOAI&t=226s), Divinity [twenty minutes with deaths](https://www.youtube.com/watch?v=hnqcBhZGW5I&t=60s) and [with a damage counter](https://www.youtube.com/watch?v=9nSXzdPSqOo&t=9s). Uploaded kills are a biased sample, so no win rate was fitted to them.

## Sevira since patch 1.0.1

The client of 1.0.1 (build 27615557) gives her half as much life again and a damage factor of 3 instead of 4. Most of her attacks changed with it, and the script follows since rules v3.24.

| Attack | Before | Since 1.0.1 |
|---|---|---|
| Swing | 130% | the same |
| Delayed bite | 280% | the same, 50% more in the centre, cannot be rolled, evaded or blocked |
| Two-part cleave | 162% and 162% | 162% and 100%. The second leaves 150% of its damage as Corrupted Blood |
| Bat slam | 162% | the same, 33% more in the centre |
| Triple cleave, last hit | 280% | 200%, 30% more in the centre, leaves 50% as Corrupted Blood |
| Drain beam | 2,723 before the damage cut | the same, its weakest hit leaves 50% as Corrupted Blood |
| Bleeding ground | a burst of 545, left out | a burst of 2,042, 33% more in the centre. The ground itself is still left out |
| Wave dash | 280% twice | 175% twice. The first leaves 75% as Corrupted Blood |

Corrupted Blood holds at most half of the maximum life. A later loss of life takes the same amount once more and uses the debuff up. The script adds half of each centre bonus, because nobody has counted where players stand. The bite always lands in the simulator, although a player may walk out of it. Attack times and cooldowns still come from footage of 1.0.0.

## Bosses left out

- Olroth has 3.17M life in 1.0, less than one Sevira bar.
- The Raven Trickster is the reserve for rung 3. It has 58 skill records and mixed elements.
- The Bodach has the most life, but a layer of unknown size covers the bar and grows back.
- The Aberration, the King in the Mists, Geonor, Doryani, Manoki and Jamanra have several forms or almost no 1.0 footage.
- 1.0 has no Uber tier. Each pinnacle boss has a quest version at 79 (74 for Ash) and a repeat version at 82.

## Known gaps

- Divinity's clones, Sevira's lingering ground and her bat swarm of about 16 seconds are missing.
- Xesht may change attacks part way. The footage is too short to tell.
- Every boss uses the same avoidance model with different hits.
- Xesht's shield counts as life, so damage that skips energy shield gets no advantage there.
