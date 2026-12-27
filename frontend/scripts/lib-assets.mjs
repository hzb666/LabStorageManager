import { createHash } from 'node:crypto'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  copyFile,
  mkdir,
  readFile,
  readdir,
  rm,
  stat,
  writeFile,
} from 'node:fs/promises'

const DEFAULT_LIB_DIR = path.resolve(process.cwd(), 'public/lib')
const DEFAULT_OUTPUT_FILE = path.resolve(process.cwd(), 'src/lib/staticAssets.ts')

const ASSET_DEFINITIONS = [
  {
    sourceName: 'RDKit_minimal.js',
    generatedName: (version) => `RDKit_minimal-${version}.js`,
    property: 'rdkitScriptUrl',
    preferenceValue: null,
  },
  {
    sourceName: 'RDKit_minimal.wasm',
    generatedName: (version) => `RDKit_minimal-${version}.wasm`,
    property: 'rdkitWasmUrl',
    preferenceValue: null,
  },
  {
    sourceName: 'rdkit-render-worker.js',
    generatedName: (version) => `rdkit-render-worker-${version}.js`,
    property: 'rdkitWorkerUrl',
    preferenceValue: null,
  },
  {
    sourceName: 'SourceHanSansCN-VF.woff2',
    generatedName: (version) => `SourceHanSansCN-VF-${version}.woff2`,
    property: 'localFontUrl',
    preferenceValue: (version) => `source-han-sans-cn-vf-${version}`,
  },
]

function contentVersion(content) {
  return createHash('sha256').update(content).digest('hex').slice(0, 16)
}

async function resolveVersions(libDir, override) {
  const entries = await Promise.all(ASSET_DEFINITIONS.map(async ({ sourceName }) => [
    sourceName, override || contentVersion(await readFile(path.join(libDir, sourceName))),
  ]))
  return Object.fromEntries(entries)
}

function escapeRegExp(value) {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

function createGeneratedFileMatcher(sourceName) {
  const parsed = path.parse(sourceName)
  return new RegExp(`^${escapeRegExp(parsed.name)}-(?:\\d{6}|[a-f0-9]{16})${escapeRegExp(parsed.ext)}$`)
}

function createAssetMap(versions) {
  const assets = {}

  for (const definition of ASSET_DEFINITIONS) {
    const version = versions[definition.sourceName]
    assets[definition.property] = `/lib/${definition.generatedName(version)}`
    if (definition.preferenceValue) {
      assets.localFontPreferenceValue = definition.preferenceValue(version)
    }
  }

  return assets
}

export function generateStaticAssetsModule({ version, assets }) {
  return [
    `export const LIB_ASSET_VERSION = '${version}'`,
    '',
    'export const LIB_ASSETS = {',
    `  rdkitScriptUrl: '${assets.rdkitScriptUrl}',`,
    `  rdkitWasmUrl: '${assets.rdkitWasmUrl}',`,
    `  rdkitWorkerUrl: '${assets.rdkitWorkerUrl}',`,
    `  localFontUrl: '${assets.localFontUrl}',`,
    `  localFontPreferenceValue: '${assets.localFontPreferenceValue}',`,
    '} as const',
    '',
  ].join('\n')
}

async function ensureSourceAssetsExist(libDir) {
  for (const definition of ASSET_DEFINITIONS) {
    const sourcePath = path.join(libDir, definition.sourceName)
    try {
      const sourceStat = await stat(sourcePath)
      if (!sourceStat.isFile()) {
        throw new Error(`${definition.sourceName} 不是文件`)
      }
    } catch {
      throw new Error(`缺少源资源文件: ${sourcePath}`)
    }
  }
}

async function removeStaleGeneratedAssets(libDir, versions) {
  const fileNames = await readdir(libDir)

  await Promise.all(
    ASSET_DEFINITIONS.flatMap((definition) =>
      fileNames
        .filter((fileName) => {
          const matcher = createGeneratedFileMatcher(definition.sourceName)
          return matcher.test(fileName) && fileName !== definition.generatedName(versions[definition.sourceName])
        })
        .map((fileName) => rm(path.join(libDir, fileName), { force: true }))
    )
  )
}

async function writeGeneratedAssets(libDir, versions) {
  await Promise.all(
    ASSET_DEFINITIONS.map(async (definition) => {
      const sourcePath = path.join(libDir, definition.sourceName)
      const generatedPath = path.join(libDir, definition.generatedName(versions[definition.sourceName]))
      await copyFile(sourcePath, generatedPath)
    })
  )
}

export async function syncVersionedLibAssets({
  libDir = DEFAULT_LIB_DIR,
  outputFile = DEFAULT_OUTPUT_FILE,
  version: override,
} = {}) {
  await ensureSourceAssetsExist(libDir)
  const versions = await resolveVersions(libDir, override)
  const version = override || contentVersion(JSON.stringify(versions))
  await writeGeneratedAssets(libDir, versions)
  await removeStaleGeneratedAssets(libDir, versions)

  const assets = createAssetMap(versions)
  await mkdir(path.dirname(outputFile), { recursive: true })
  await writeFile(outputFile, generateStaticAssetsModule({ version, assets }))

  return { version, assets }
}

async function main() {
  const result = await syncVersionedLibAssets({ version: process.env.LIB_ASSET_VERSION })
  console.log(`Generated versioned lib assets for ${result.version}`)
}

const isDirectExecution = process.argv[1] === fileURLToPath(import.meta.url)

if (isDirectExecution) {
  main().catch((error) => {
    console.error(error)
    process.exitCode = 1
  })
}
