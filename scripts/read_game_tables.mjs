// Read selected tables only. Writes a temporary exchange file for game_index.py.
import { readFile, open } from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const [steam, tooling, out] = process.argv.slice(2)
const dependency = name => import(pathToFileURL(path.resolve(tooling, 'node_modules', name, 'dist/index.js')))
const lib = name => import(pathToFileURL(path.resolve(tooling, 'node_modules/pathofexile-dat/dist', name)))
const { FileLoader } = await lib('bundles.js')
const { murmur64a } = await lib('utils/murmur2.js')
const { readDatFile } = await lib('dat/dat-file.js')
const { readColumn } = await lib('dat/reader.js')
const { getHeaderLength } = await lib('dat/header.js')
const { ValidFor, SCHEMA_VERSION } = await dependency('pathofexile-dat-schema')
const schema = JSON.parse(await readFile(path.join(tooling, 'schema.json'), 'utf8'))
if (schema.version !== SCHEMA_VERSION) throw Error('Incompatible schema format')
const loader = await FileLoader.create({
  async fetchFile(name) {
    const dir = path.resolve(steam, 'Bundles2')
    const file = path.resolve(dir, name)
    if (!file.startsWith(dir + path.sep)) throw Error('Expected game bundle in Bundles2')
    return readFile(file)
  }
})
const tables = schema.tables.filter(t => t.validFor & ValidFor.PoE2)
// Scan the bundle directory once. Each 20-byte file record starts with a 64-bit path hash.
const paths = new Map(tables.map(t => [Buffer.from(murmur64a('data/balance/' + t.name.toLowerCase() +
    '.datc64')).readBigUInt64LE(), t]))
const present = []
const info = loader.index.filesInfo
const view = new DataView(info.buffer, info.byteOffset, info.byteLength)
for (let offset = 0; offset < info.byteLength; offset += 20) {
  const entry = paths.get(view.getBigUint64(offset, true))
  if (entry) present.push(entry)
}
const include = {
  GameConstants: 'Id Value Divisor',
  Stats: 'Id IsPublic IsLocal IsWeaponLocal IsVirtual IsScalable MainHandAlias_Stat OffHandAlias_Stat',
  GrantedEffectStatSets: 'Id Label ConstantStats ConstantStatsValues ImplicitStats',
  GrantedEffectStatSetsPerLevel: 'StatSet GemLevel AdditionalStats AdditionalStatsValues AdditionalFlags FloatStats FloatStatsValues BaseMultiplier',
  GrantedEffectQualityStats: 'GrantedEffect Stats StatsValuesPermille ApplyToStatSets AltStats AltStatValuesPermille AltApplyToStatSets',
  GrantedEffects: 'Id IsSupport AllowedActiveSkillTypes ExcludedActiveSkillTypes AddedActiveSkillTypes ActiveSkill StatSet AdditionalStatSets CostTypes CastTime SupportWeaponRestrictions MinionType CooldownNotRecoverDuringActive',
  GrantedEffectsPerLevel: 'GrantedEffect Level CostAmounts CostMultiplier Cooldown AttackSpeedMultiplier AttackTime Reservation ReservationMultiplier',
  ActiveSkills: 'Id DisplayedName ActiveSkillTypes WeaponRequirements GrantedEffect Description ActionType ActiveSkillTargetTypes SkillTotemId AlternateSkillTargetingBehaviour MinionActiveSkillTypes',
  ActiveSkillType: 'Id FlagStat',
  ActionTypes: 'Id',
  GrantedEffectLabels: 'Id Text',
  AlternateSkillTargetingBehaviours: 'Id MaxDistance TargetingFlags',
  Projectiles: 'Id ProjectileSpeed UseTargetLocation CollisionRadius CollisionCandidateRadius BounceOverride CollisionBehaviourFlags',
  GeometryProjectiles: 'Id Projectile GeometryChannel',
  BallisticBounceBehaviour: 'Id @1:Param1 @2:Param2 @3:MaxBounces @4:BounceOffTerrain @5:Param5 @6:IsGrenade',
  BallisticBounceOverride: 'Id @1:RestitutionX @2:RestitutionY @3:RestitutionZ @4:Flag4 @5:BounceLimit @6:GravityMult @7:Flag7 @8:Param8 @9:Flag9 @10:Param10 @11:Param11',
  GroundEffects: 'GroundEffectTypesKey AOFile EndEffect BuffVisual1 BuffVisual2 Animation',
  GroundEffectTypes: 'Id Stat BuffDefinition1 BuffDefinition2',
  MinionType: 'Id LimitStat ActiveCountStat Invulnerable',
  CrossbowSkillBoltOverride: 'ActiveSkill ProjectileOverride',
  ProjectileOverrides: 'Id',
  GemEffects: 'Id Name GrantedEffect GemTags AdditionalGrantedEffects SupportName SupportText',
  GemTags: 'Id Name',
  SkillGems: 'BaseItemType GemEffects MinLevelReq Tier GemType',
  BaseItemTypes: 'Id Name ItemClass DropLevel Implicit_Mods Tags',
  ItemClasses: 'Id Name',
  WeaponTypes: 'BaseItemType CritChance WeaponClass Speed DamageMin DamageMax RangeMax ReloadTime',
  ArmourTypes: 'BaseItemType Armour Evasion EnergyShield IncreasedMovementSpeed Ward',
  PassiveSkills: 'Id Name PassiveSkillGraphId Stats Stat1Value Stat2Value Stat3Value Stat4Value Stat5Value Stat6Value Stat7Value Ascendancy IsKeystone IsNotable IsFree UnlockedBy',
  Ascendancy: 'Name Disabled',
  Mods: 'Id Domain Level GenerationType Families Name Tags ImplicitTags ' + Array.from({length: 8}, (_, i) => 'Stat' + (i+1) + ' Stat' + (i+1) + 'Value').join(' '),
  AffinityTypes: 'Tag ItemCountStat TrackingStat',
  AffinityStats: 'Stat AffinityTier',
  AffinityTiers: 'Id BonusCount AffinityCount',
  Affinities: 'AffinityTier Key Id AffinityType ' + Array.from({length: 7}, (_, i) => 'Stat' + (i+1) + ' Value' + (i+1)).join(' '),
  UniqueStashLayout: 'WordsKey ItemVisualIdentityKey IsAlternateArt',
  ItemVisualIdentity: 'Id UniqueStat1 UniqueStat2 UniqueStat3 UniqueStat4',
  Words: 'Text',
  Tags: 'Id',
}

// Isolated map catalogue extraction. Don't change the game index format.
if (process.argv[5] === '--maps') {
  for (const key of Object.keys(include)) {
    if (!['Mods', 'Tags', 'Stats', 'BaseItemTypes'].includes(key)) delete include[key]
  }
  include.Mods += ' SpawnWeight_Tags SpawnWeight_Values GenerationWeight_Tags GenerationWeight_Values SpawnLevel_Override'
  include.Flasks = 'BaseItemType LifePerUse ManaPerUse RecoveryTime'
  include.ComponentCharges = 'BaseItemTypesKey MaxCharges PerCharge'
}

function field(c, offset) {
  const type = {array: c.array, interval: c.interval}
  const name = c.type === 'enumrow' ? 'i32' : c.type
  if (/^[iu](8|16|32|64)$/.test(name)) type.integer = {size:Number(name.slice(1))/8, unsigned:name[0]==='u'}
  else if (/^f(32|64)$/.test(name)) type.decimal = {size:Number(name.slice(1))/8}
  else if (name==='foreignrow' || name==='row') type.key = {foreign:name==='foreignrow'}
  else if (name==='bool') type.boolean = {}
  else if (name==='string') type.string = {}
  else if (!(type.array && !c.name)) throw Error('Unsupported column type ' + name)
  return {name:c.name, offset, type}
}

const file = await open(out, 'wx')
try {
  await file.writeFile(JSON.stringify({schemaVersion:schema.version, createdAt:schema.createdAt,
    recognized:present.map(t => t.name).sort(), schemaTables:tables.length}) + '\n')
  for (const [table, columns] of Object.entries(include)) {
    const def = present.find(t => t.name===table)
    if (!def) throw Error('Missing schema or client table ' + table)
    const raw = await loader.getFileContents('Data/Balance/' + table + '.datc64')
    const data = readDatFile('.datc64', raw)
    let offset = 0
    const headers = def.columns.map(c => {
      const header = field(c, offset)
      offset += getHeaderLength(header, data)
      return header
    })
    if (offset !== data.rowLength) throw Error(table + ' expected ' + offset + ' bytes but found ' + data.rowLength)
    const values = columns.split(' ').map(column => {
      const pos = /^@(\d+):([A-Za-z0-9_]+)$/.exec(column)
      if (pos) {
        const idx = Number(pos[1])
        const alias = pos[2]
        const header = headers[idx]
        if (!header) throw Error('Missing positional column ' + table + '@' + idx)
        return [alias, readColumn(header, data)]
      }
      const header = headers.find(h => h.name === column)
      if (!header) throw Error('Missing column ' + table + '.' + column)
      return [column, readColumn(header, data)]
    })
    await file.writeFile(JSON.stringify([table, Object.fromEntries(values)]) + '\n')
    console.log(table, data.rowCount)
  }
} finally {
  await file.close()
}
