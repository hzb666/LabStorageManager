import type { QueryClient } from '@tanstack/react-query'
import { useAuthStore } from '@/store/useStore'

import { buildBackendUrl } from '@/lib/apiConfig'
import {
  AUTH_NOTICE_KEY,
  CACHE_VERSION_RESET_NOTICE,
  CACHE_VERSION_STORAGE_KEY,
} from '@/lib/constants'
import { persistRuntimeTimeConfig, type RuntimeTimeConfig } from '@/lib/runtimeTimeConfig'
import { disconnectAllSSEConnections } from '@/lib/sseRuntime'
import { useSSEStore } from '@/store/sseStore'

type RuntimeCacheVersionResponse = {
  cache_version?: unknown
  maintenance_mode?: unknown
  inventory_read_only?: unknown
  snapshot_created_at?: unknown
  display_utc_offset?: unknown
  display_timezone?: unknown
}

type CacheVersionBootstrapResult = {
  redirected: boolean
}

type RuntimeBootstrapPayload = {
  cacheVersion: string | null
  maintenanceMode: boolean
  inventoryReadOnly: boolean
  snapshotCreatedAt: string | null
  timeConfig: RuntimeTimeConfig | null
}

const CACHE_VERSION_FETCH_TIMEOUT_MS = 2000
let runtimeBootstrapPromise: Promise<RuntimeBootstrapPayload | null> | null = null

function getErrorName(error: unknown): string {
  if (!error || typeof error !== 'object' || !('name' in error)) {
    return ''
  }
  const name = (error as { name?: unknown }).name
  return typeof name === 'string' ? name : ''
}

function isExpectedCacheVersionAbort(error: unknown): boolean {
  const errorName = getErrorName(error)
  return errorName === 'AbortError' || errorName === 'TimeoutError'
}

function readStoredCacheVersion(): string | null {
  try {
    const stored = globalThis.localStorage.getItem(CACHE_VERSION_STORAGE_KEY)?.trim()
    return stored || null
  } catch {
    return null
  }
}

function persistCacheVersion(version: string): void {
  try {
    globalThis.localStorage.setItem(CACHE_VERSION_STORAGE_KEY, version)
  } catch {
    // 忽略存储异常
  }
}

function persistInvalidationNotice(): void {
  try {
    globalThis.sessionStorage.setItem(AUTH_NOTICE_KEY, CACHE_VERSION_RESET_NOTICE)
  } catch {
    // 忽略存储异常
  }
}

function normalizeRuntimeTimeConfig(data: RuntimeCacheVersionResponse): RuntimeTimeConfig | null {
  const displayUtcOffset =
    typeof data.display_utc_offset === 'string'
      ? data.display_utc_offset.trim()
      : ''
  const displayTimeZone =
    typeof data.display_timezone === 'string'
      ? data.display_timezone.trim()
      : ''

  if (!displayUtcOffset || !displayTimeZone) {
    return null
  }

  return {
    displayUtcOffset,
    displayTimeZone,
  }
}

async function fetchRuntimeCacheVersion(): Promise<RuntimeBootstrapPayload> {
  const controller = new AbortController()
  const timeoutId = globalThis.setTimeout(() => {
    controller.abort(new DOMException('Cache version probe timed out', 'TimeoutError'))
  }, CACHE_VERSION_FETCH_TIMEOUT_MS)

  try {
    const response = await fetch(buildBackendUrl('/api/runtime/cache-version'), {
      cache: 'no-store',
      credentials: 'include',
      signal: controller.signal,
    })
    if (!response.ok) {
      throw new Error(`Failed to fetch runtime cache version: ${response.status}`)
    }

    const data = (await response.json()) as RuntimeCacheVersionResponse
    const cacheVersion =
      typeof data.cache_version === 'string'
        ? data.cache_version.trim()
        : ''

    return {
      cacheVersion: cacheVersion || null,
      maintenanceMode: data.maintenance_mode === true,
      inventoryReadOnly: data.inventory_read_only === true,
      snapshotCreatedAt: typeof data.snapshot_created_at === 'string'
        ? data.snapshot_created_at.trim() || null
        : null,
      timeConfig: normalizeRuntimeTimeConfig(data),
    }
  } finally {
    globalThis.clearTimeout(timeoutId)
  }
}

async function fetchRuntimeBootstrapPayload(): Promise<RuntimeBootstrapPayload | null> {
  try {
    return await fetchRuntimeCacheVersion()
  } catch (error) {
    if (isExpectedCacheVersionAbort(error)) {
      if (import.meta.env.DEV) {
        console.debug('Cache version bootstrap skipped:', error)
      }
      return null
    }
    console.error('Cache version bootstrap failed:', error)
    return null
  }
}

function resolveRuntimeBootstrapPayload(): Promise<RuntimeBootstrapPayload | null> {
  runtimeBootstrapPromise ??= fetchRuntimeBootstrapPayload()
  return runtimeBootstrapPromise
}

export async function resolveRuntimeMaintenanceMode(): Promise<boolean> {
  const payload = await resolveRuntimeBootstrapPayload()
  return payload?.maintenanceMode ?? false
}

export async function resolveRuntimeInventoryReadOnly(): Promise<boolean> {
  const payload = await resolveRuntimeBootstrapPayload()
  return payload?.inventoryReadOnly ?? false
}

export async function resolveRuntimeSnapshotCreatedAt(): Promise<string | null> {
  const payload = await resolveRuntimeBootstrapPayload()
  return payload?.snapshotCreatedAt ?? null
}

async function clearCacheStorage(): Promise<void> {
  if (!('caches' in globalThis)) {
    return
  }

  const cacheKeys = await globalThis.caches.keys()
  await Promise.allSettled(cacheKeys.map((key) => globalThis.caches.delete(key)))
}

async function clearIndexedDb(): Promise<void> {
  if (!('indexedDB' in globalThis) || typeof globalThis.indexedDB.databases !== 'function') {
    return
  }

  const databases = await globalThis.indexedDB.databases()
  const deleteJobs = databases
    .map((database) => database.name)
    .filter((name): name is string => Boolean(name))
    .map((name) => new Promise<void>((resolve) => {
      const request = globalThis.indexedDB.deleteDatabase(name)
      request.onsuccess = () => resolve()
      request.onerror = () => resolve()
      request.onblocked = () => resolve()
    }))

  await Promise.allSettled(deleteJobs)
}

async function hasPersistentClientState(): Promise<boolean> {
  try {
    if (globalThis.localStorage.length > 0 || globalThis.sessionStorage.length > 0) {
      return true
    }
  } catch {
    return true
  }

  if ('caches' in globalThis) {
    const cacheKeys = await globalThis.caches.keys()
    if (cacheKeys.length > 0) {
      return true
    }
  }

  if ('indexedDB' in globalThis && typeof globalThis.indexedDB.databases === 'function') {
    const databases = await globalThis.indexedDB.databases()
    if (databases.some((database) => Boolean(database.name))) {
      return true
    }
  }

  return false
}

async function requestBackendLogout(): Promise<void> {
  try {
    await fetch(buildBackendUrl('/api/users/logout'), {
      method: 'POST',
      credentials: 'include',
      headers: {
        'Content-Type': 'application/json',
      },
    })
  } catch {
    // 忽略网络异常，后端启动时已处理旧会话失效。
  }
}

async function clearClientState(queryClient: QueryClient): Promise<void> {
  useAuthStore.getState().setUnauthenticated()
  disconnectAllSSEConnections()
  useSSEStore.getState().reset()
  queryClient.clear()
  await requestBackendLogout()

  try {
    globalThis.localStorage.clear()
  } catch {
    // 忽略存储异常
  }

  try {
    globalThis.sessionStorage.clear()
  } catch {
    // 忽略存储异常
  }

  await Promise.allSettled([
    clearCacheStorage(),
    clearIndexedDb(),
  ])
}

function persistRuntimeBootstrapState(
  cacheVersion: string | null,
  timeConfig: RuntimeTimeConfig | null,
): void {
  if (cacheVersion) {
    persistCacheVersion(cacheVersion)
  }
  persistRuntimeTimeConfig(timeConfig)
}

export function hasStoredCacheVersion(): boolean {
  return readStoredCacheVersion() !== null
}

export async function bootstrapCacheVersion(queryClient: QueryClient): Promise<CacheVersionBootstrapResult> {
  const payload = await resolveRuntimeBootstrapPayload()
  if (!payload) {
    return { redirected: false }
  }

  const { cacheVersion: currentCacheVersion, maintenanceMode, timeConfig } = payload
  if (maintenanceMode) {
    return { redirected: false }
  }

  if (!currentCacheVersion) {
    persistRuntimeBootstrapState(null, timeConfig)
    return { redirected: false }
  }

  const storedCacheVersion = readStoredCacheVersion()
  if (storedCacheVersion === currentCacheVersion) {
    persistRuntimeBootstrapState(currentCacheVersion, timeConfig)
    return { redirected: false }
  }

  const hasStoredState = storedCacheVersion !== null || await hasPersistentClientState()
  if (!hasStoredState) {
    persistRuntimeBootstrapState(currentCacheVersion, timeConfig)
    return { redirected: false }
  }

  await clearClientState(queryClient)
  persistRuntimeBootstrapState(currentCacheVersion, timeConfig)
  persistInvalidationNotice()

  if (globalThis.location.pathname !== '/login') {
    globalThis.location.replace('/login')
    return { redirected: true }
  }

  return { redirected: false }
}
