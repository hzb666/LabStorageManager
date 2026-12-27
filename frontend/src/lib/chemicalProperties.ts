import { chemicalAPI } from '@/api/client'

import { isSpecialCasValue } from './validationSchemas'
import {
  CHEMICAL_PROPERTIES_CACHE_MAX_SIZE,
  CHEMICAL_PROPERTIES_CACHE_EXPIRY_MS,
  PUBCHEM_RATE_LIMIT,
  PUBCHEM_RATE_WINDOW_MS,
} from './constants'

export interface ChemicalProperties {
  smiles?: string
  iupacName?: string
}

interface PUGRestProperty {
  SMILES?: string
  IUPACName?: string
}

interface CachedChemicalProperties {
  value: ChemicalProperties
  expiresAt: number
}

interface ChemicalPropertiesStorage {
  version: number
  data: Record<string, CachedChemicalProperties>
}

const CACHE_KEY = 'chemical_properties_cache'
const CHEMICAL_PROPERTIES_STORAGE_VERSION = 2

const memoryCache = new Map<string, CachedChemicalProperties>()
const inFlightRequests = new Map<string, Promise<ChemicalProperties | null>>()

// 进程内所有 PubChem 查询都走同一套时间窗，避免并发请求各自绕过限流。
const recentPubChemRequestTimestamps: number[] = []
let rateLimitQueue: Promise<void> = Promise.resolve()

// 归一化化学属性对象，缓存只写入受支持字段。
function normalizeChemicalProperties(value: Record<string, unknown>): ChemicalProperties {
  return {
    smiles: typeof value.smiles === 'string' ? value.smiles : undefined,
    iupacName: typeof value.iupacName === 'string' ? value.iupacName : undefined,
  }
}

// 解析 localStorage 中的缓存快照，兼容异常数据并给出空回退。
function parseStorageSnapshot(stored: string | null): ChemicalPropertiesStorage | null {
  if (!stored) return null

  const parsed = JSON.parse(stored) as ChemicalPropertiesStorage
  if (
    parsed?.version !== CHEMICAL_PROPERTIES_STORAGE_VERSION ||
    !parsed?.data ||
    typeof parsed.data !== 'object'
  ) {
    return null
  }

  return parsed
}

// 归一化并校验单条缓存记录，返回可用条目和是否需要回写标记。
function normalizeStorageEntry(
  rawEntry: unknown,
  now: number
): { entry: CachedChemicalProperties | null; shouldRewrite: boolean } {
  if (!rawEntry || typeof rawEntry !== 'object') {
    return { entry: null, shouldRewrite: true }
  }

  const entry = rawEntry as CachedChemicalProperties
  if (
    typeof entry.expiresAt !== 'number' ||
    !entry.value ||
    typeof entry.value !== 'object'
  ) {
    return { entry: null, shouldRewrite: true }
  }

  const normalizedValue = normalizeChemicalProperties(entry.value as Record<string, unknown>)
  const containsLegacyField = 'molecularWeight' in (entry.value as Record<string, unknown>)
  const expired = entry.expiresAt <= now
  if (expired) {
    return { entry: null, shouldRewrite: true }
  }

  return {
    entry: {
      value: normalizedValue,
      expiresAt: entry.expiresAt,
    },
    shouldRewrite: containsLegacyField,
  }
}

// 恢复历史缓存时也要做容量治理，避免旧快照把内存和 localStorage 一起撑大。
function trimHydratedCache(cache: Map<string, CachedChemicalProperties>): boolean {
  let trimmed = false
  while (cache.size > CHEMICAL_PROPERTIES_CACHE_MAX_SIZE) {
    const oldest = cache.keys().next()
    if (oldest.done) break
    cache.delete(oldest.value)
    trimmed = true
  }
  return trimmed
}

// 从 localStorage 读取并恢复缓存，必要时清洗后回写。
function loadFromStorage(): Map<string, CachedChemicalProperties> {
  try {
    const parsed = parseStorageSnapshot(localStorage.getItem(CACHE_KEY))
    if (!parsed) {
      localStorage.removeItem(CACHE_KEY)
      return new Map()
    }

    const now = Date.now()
    let shouldRewrite = false
    const hydrated = new Map<string, CachedChemicalProperties>()

    for (const [cas, rawEntry] of Object.entries(parsed.data)) {
      const normalized = normalizeStorageEntry(rawEntry, now)
      if (normalized.entry) {
        hydrated.set(cas, normalized.entry)
      }
      shouldRewrite = shouldRewrite || normalized.shouldRewrite
    }

    shouldRewrite = trimHydratedCache(hydrated) || shouldRewrite

    if (shouldRewrite) {
      saveToStorage(hydrated)
    }

    return hydrated
  } catch {
    return new Map()
  }
}

// 持久化缓存快照，用于跨刷新复用查询结果。
function saveToStorage(cache: Map<string, CachedChemicalProperties>): void {
  try {
    const data = Object.fromEntries(cache)
    localStorage.setItem(CACHE_KEY, JSON.stringify({
      version: CHEMICAL_PROPERTIES_STORAGE_VERSION,
      data,
    }))
  } catch (e) {
    console.warn('保存缓存失败:', e)
  }
}

// 读取单条缓存并执行过期清理，同时维持 LRU 顺序。
function getCachedProperties(casNumber: string): ChemicalProperties | null {
  const cached = memoryCache.get(casNumber)
  if (!cached) return null

  if (cached.expiresAt <= Date.now()) {
    memoryCache.delete(casNumber)
    saveToStorage(memoryCache)
    return null
  }

  memoryCache.delete(casNumber)
  memoryCache.set(casNumber, cached)
  return cached.value
}

// 写入单条缓存，统一做字段归一化与容量裁剪。
function setCachedProperties(casNumber: string, data: ChemicalProperties): void {
  const normalizedData = normalizeChemicalProperties(data as Record<string, unknown>)

  if (memoryCache.has(casNumber)) {
    memoryCache.delete(casNumber)
  }

  while (memoryCache.size >= CHEMICAL_PROPERTIES_CACHE_MAX_SIZE) {
    const oldest = memoryCache.keys().next()
    if (oldest.done) break
    memoryCache.delete(oldest.value)
  }

  memoryCache.set(casNumber, {
    value: normalizedData,
    expiresAt: Date.now() + CHEMICAL_PROPERTIES_CACHE_EXPIRY_MS,
  })
  saveToStorage(memoryCache)
}

// 提供可 await 的延时工具，用于限流等待窗口。
function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

// 获取 PubChem 请求令牌，确保窗口期内请求数不超过限制。
async function acquirePubChemSlot(): Promise<void> {
  while (true) {
    const now = Date.now()

    while (
      recentPubChemRequestTimestamps.length > 0 &&
      now - recentPubChemRequestTimestamps[0] >= PUBCHEM_RATE_WINDOW_MS
    ) {
      recentPubChemRequestTimestamps.shift()
    }

    if (recentPubChemRequestTimestamps.length < PUBCHEM_RATE_LIMIT) {
      recentPubChemRequestTimestamps.push(now)
      return
    }

    const oldest = recentPubChemRequestTimestamps[0]
    const waitMs = PUBCHEM_RATE_WINDOW_MS - (now - oldest) + 1
    await sleep(waitMs)
  }
}

// 串行化限流队列，避免并发请求绕过速率窗口。
async function withPubChemRateLimit<T>(task: () => Promise<T>): Promise<T> {
  const slotReady = rateLimitQueue.then(async () => {
    await acquirePubChemSlot()
  })

  rateLimitQueue = slotReady.then(
    () => undefined,
    () => undefined
  )

  await slotReady
  return task()
}

const storageCache = loadFromStorage()
storageCache.forEach((entry, key) => memoryCache.set(key, entry))

async function queryBackendCachedCompoundData(
  casNumber: string
): Promise<ChemicalProperties | null> {
  try {
    const response = await chemicalAPI.getInfo(casNumber, {
      skipChinese: true,
      cacheOnly: true,
    })
    const data: ChemicalProperties = {
      smiles: response.data.smiles ?? undefined,
      iupacName: response.data.english_name ?? undefined,
    }

    if (!data.smiles) {
      return null
    }

    setCachedProperties(casNumber, data)
    return data
  } catch {
    return null
  }
}

// 查询并缓存 SMILES/IUPACName；特殊 CAS 直接跳过外部查询。
export async function queryCompoundData(casNumber: string): Promise<ChemicalProperties | null> {
  if (!casNumber) return null
  if (isSpecialCasValue(casNumber)) return null

  const cached = getCachedProperties(casNumber)
  if (cached) {
    return cached
  }

  const existingRequest = inFlightRequests.get(casNumber)
  if (existingRequest) return existingRequest

  const requestPromise = (async () => {
    try {
      const backendCached = await queryBackendCachedCompoundData(casNumber)
      if (backendCached) {
        return backendCached
      }

      const restUrl = `https://pubchem.ncbi.nlm.nih.gov/rest/pug/compound/name/${encodeURIComponent(casNumber)}/property/SMILES,IUPACName/JSON`
      const restRes = await withPubChemRateLimit(() =>
        fetch(restUrl, { headers: { Accept: 'application/json' } })
      )
      if (!restRes.ok) throw new Error('PUG REST 请求失败')

      const restData = await restRes.json()
      const props: PUGRestProperty = restData?.PropertyTable?.Properties?.[0]
      if (!props) throw new Error('未找到化合物')

      const result: ChemicalProperties = {
        smiles: props.SMILES,
        iupacName: props.IUPACName,
      }

      if (result.smiles) {
        setCachedProperties(casNumber, result)
      }

      return result
    } catch (err) {
      console.error('查询化合物属性失败:', err)
      return null
    } finally {
      inFlightRequests.delete(casNumber)
    }
  })()

  inFlightRequests.set(casNumber, requestPromise)
  return requestPromise
}

// 同步读取内存缓存中的 SMILES（已过期则返回 null）。
export function getCachedSmiles(casNumber: string): string | null {
  const normalized = casNumber.trim()
  if (!normalized || isSpecialCasValue(normalized)) return null
  return getCachedProperties(normalized)?.smiles ?? null
}

// 获取 SMILES
export async function querySmiles(casNumber: string): Promise<string | null> {
  const data = await queryCompoundData(casNumber)
  return data?.smiles ?? null
}

export async function queryChemicalProperties(casNumber: string): Promise<ChemicalProperties | null> {
  return queryCompoundData(casNumber)
}
