// Read tables and text files of the installed client that the game index does not hold. Read only.
//   node scripts/client_files.mjs <steam> <tools> <out> tables GeometryAttack MonsterVarieties ...
//   node scripts/client_files.mjs <steam> <tools> <out> files metadata/monsters/monster.ot ...
//   node scripts/client_files.mjs <steam> <tools> <out> paths
// <tools> holds node_modules/pathofexile-dat and schema.json, see docs/research/local-game-index.md.
// Unnamed columns appear as c<index>. Their meaning is a guess until it is tested.
import { mkdir, readFile, writeFile } from 'node:fs/promises'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const [steam, tools, out, mode, ...want] = process.argv.slice(2)
if (!['tables', 'files', 'paths'].includes(mode)) throw Error('Use tables, files or paths')
const lib = name => import(pathToFileURL(path.resolve(tools, 'node_modules/pathofexile-dat/dist', name)))
const { FileLoader, readIndexBundle, decompressSliceInBundle, decompressedBundleSize } = await lib('bundles.js')
const bundles = path.resolve(steam, 'Bundles2')
const cache = new Map()
async function fetchFile(name) {
  const file = path.resolve(bundles, name)
  if (!file.startsWith(bundles + path.sep)) throw Error('Outside Bundles2: ' + name)
  if (!cache.has(name)) cache.set(name, await readFile(file))
  return cache.get(name)
}
await mkdir(out, { recursive: true })

async function tables() {
  const { readDatFile } = await lib('dat/dat-file.js')
  const { readColumn } = await lib('dat/reader.js')
  const { getHeaderLength } = await lib('dat/header.js')
  const schema = JSON.parse(await readFile(path.join(tools, 'schema.json'), 'utf8'))
  const loader = await FileLoader.create({ fetchFile })
  const header = (column, offset) => {
    const type = { array: column.array, interval: column.interval }
    const kind = column.type === 'enumrow' ? 'i32' : column.type
    if (/^[iu](8|16|32|64)$/.test(kind)) type.integer = { size: Number(kind.slice(1)) / 8, unsigned: kind[0] === 'u' }
    else if (/^f(32|64)$/.test(kind)) type.decimal = { size: Number(kind.slice(1)) / 8 }
    else if (kind === 'foreignrow' || kind === 'row') type.key = { foreign: kind === 'foreignrow' }
    else if (kind === 'bool') type.boolean = {}
    else if (kind === 'string') type.string = {}
    else if (!(type.array && !column.name)) throw Error('Unsupported type ' + kind)
    return { name: column.name, offset, type }
  }
  for (const name of want) {
    const def = schema.tables.find(t => t.name === name && (t.validFor & 2))
    const raw = def && await loader.tryGetFileContents(`Data/Balance/${name}.datc64`)
    if (!raw) { console.log(name, def ? 'is not in the client' : 'is not in the schema'); continue }
    const data = readDatFile('.datc64', raw)
    const result = { table: name, rowCount: data.rowCount, columns: {}, references: {}, skipped: [] }
    let offset = 0
    for (const [i, column] of data.rowCount ? def.columns.entries() : []) {
      const head = header(column, offset), key = column.name || 'c' + i
      offset += getHeaderLength(head, data)
      try {
        if (offset > data.rowLength) throw Error('past the row')
        result.columns[key] = readColumn(head, data)
        if (column.references) result.references[key] = column.references.table
      } catch { result.skipped.push(key) }
    }
    result.widthMatches = !data.rowCount || offset === data.rowLength
    await writeFile(path.join(out, name + '.json'), JSON.stringify(result, (_, v) => typeof v === 'bigint' ? Number(v) : v))
    console.log(name, data.rowCount, 'rows', result.widthMatches ? 'width ok' : `WIDTH ${offset} DIFFERS FROM ${data.rowLength}`, ...result.skipped)
  }
}

async function files() {
  const loader = await FileLoader.create({ fetchFile })
  for (const name of want) {
    const raw = await loader.tryGetFileContents(name)
    if (!raw) { console.log('is not in the client', name); continue }
    const bytes = Buffer.from(raw)
    const text = bytes[0] === 0xff && bytes[1] === 0xfe ? bytes.toString('utf16le').slice(1) : bytes.toString('latin1')
    await writeFile(path.join(out, name.replace(/[\\/]/g, '@')), text)
    console.log(bytes.length, 'bytes', name)
  }
}

async function paths() {
  const unpack = bundle => { const b = new Uint8Array(decompressedBundleSize(bundle)); decompressSliceInBundle(bundle, 0, b); return b }
  const index = readIndexBundle(unpack(await fetchFile('_.index.bin')))
  const parts = unpack(index.pathRepsBundle), view = new DataView(parts.buffer)
  const dirs = new DataView(index.dirsInfo.buffer, index.dirsInfo.byteOffset, index.dirsInfo.byteLength)
  const decoder = new TextDecoder(), found = []
  for (let at = 0; at < index.dirsInfo.byteLength; at += 20) {
    let p = dirs.getInt32(at + 8, true), inBase = false, bases = []
    const end = p + dirs.getInt32(at + 12, true)
    while (p < end) {
      const ref = view.getInt32(p, true); p += 4
      if (ref === 0) { inBase = !inBase; if (inBase) bases = []; continue }
      let stop = p; while (parts[stop] !== 0) stop++
      const text = (bases[ref - 1] ?? '') + decoder.decode(parts.subarray(p, stop)); p = stop + 1
      ;(inBase ? bases : found).push(text)
    }
  }
  await writeFile(path.join(out, 'paths.txt'), found.join('\n'))
  console.log(found.length, 'paths')
}

await { tables, files, paths }[mode]()
