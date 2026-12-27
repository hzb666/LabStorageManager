import { CanceledError, type AxiosInstance, type AxiosRequestConfig } from 'axios'
import { getAuthFlowEpoch, useAuthStore } from '@/store/useStore'

const HEADER = 'X-List-Snapshot'
const FORMAT_HEADER = 'X-List-Format'
const COLUMN_FORMAT = 'columns-v1'
const DIGEST = /^[a-f0-9]{64}$/
const UNCHANGED = 204
const MAX_PAGES = 3

type Page<T> = { digest: string; data: T }
type Scope<T> = { epoch: number; pages: Map<number, Page<T>> }

function rememberPage<T>(pages: Map<number, Page<T>>, offset: number, page: Page<T>) {
  pages.delete(offset)
  pages.set(offset, page)
  if (pages.size > MAX_PAGES) pages.delete(pages.keys().next().value!)
}

function getPages<T>(scopes: WeakMap<object, Scope<T>>, epoch: number) {
  const { user, isAuthenticated } = useAuthStore.getState()
  if (!user || !isAuthenticated || typeof structuredClone !== 'function') return undefined
  const existing = scopes.get(user)
  if (existing?.epoch === epoch) return existing.pages
  const pages = new Map<number, Page<T>>()
  scopes.set(user, { epoch, pages })
  return pages
}

// 分开保留基础列表和搜索页，清空搜索时仍可校验基础页；不保存原始查询词。
function pageSlot(config: AxiosRequestConfig) {
  const skip = Number(config.params?.skip ?? 0)
  return config.params?.search ? -skip - 1 : skip
}

function checkScope(config: AxiosRequestConfig, epoch: number) {
  if (config.signal?.aborted || epoch !== getAuthFlowEpoch()) throw new CanceledError()
}

function unpackColumns<T>(value: T): T {
  if (!value || typeof value !== 'object' || !('format' in value) || value.format !== COLUMN_FORMAT) return value
  const payload = value as typeof value & { columns: string[]; data: unknown[][] }
  const { columns, data } = payload
  if (!Array.isArray(columns) || columns.some(column => typeof column !== 'string')
    || new Set(columns).size !== columns.length || !Array.isArray(data)
    || data.some(row => !Array.isArray(row) || row.length !== columns.length)) {
    throw new TypeError('Invalid column list response')
  }
  const metadata = { ...payload } as Record<string, unknown>
  delete metadata.format
  delete metadata.columns
  return { ...metadata, data: data.map(row => Object.fromEntries(columns.map((column, index) => [column, row[index]]))) } as T
}

type CompactMode = boolean | 'all'

function wantsCompactResponse(mode: CompactMode, config: AxiosRequestConfig) {
  if (mode === 'all') return true
  const search: unknown = config.params?.search
  return mode && typeof search === 'string' && search.length > 0
}

/** 每个端点只留最近几页的独立副本。摘要不是查询键，每次都由服务端重新执行并比较正文。 */
export function createListReader<T>(client: AxiosInstance, path: string, compactMode: CompactMode = false) {
  const scopes = new WeakMap<object, Scope<T>>()
  return async (config: AxiosRequestConfig) => {
    const epoch = getAuthFlowEpoch()
    const pages = getPages(scopes, epoch)
    if (!pages) return client.get<T>(path, config)
    const offset = pageSlot(config)
    const previous = pages.get(offset)
    const compact = wantsCompactResponse(compactMode, config)
    const response = await client.get<T>(path, {
      ...config,
      headers: {
        ...config.headers,
        [HEADER]: previous?.digest ?? 'new',
        ...(compact ? { [FORMAT_HEADER]: COLUMN_FORMAT } : {}),
      },
    })
    checkScope(config, epoch)
    const digest = response.headers[HEADER.toLowerCase()]
    if (response.status === UNCHANGED) {
      // 某些代理不透传自定义头，退回原始请求，不能把空 204 当成空列表。
      if (!previous || digest !== previous.digest) {
        const full = await client.get<T>(path, config)
        checkScope(config, epoch)
        return full
      }
      return { ...response, status: 200, statusText: 'OK', data: structuredClone(previous.data) }
    }
    const data = compact ? unpackColumns(response.data) : response.data
    if (typeof digest === 'string' && DIGEST.test(digest) && pages.get(offset) === previous) {
      rememberPage(pages, offset, { digest, data: structuredClone(data) })
    }
    return data === response.data ? response : { ...response, data }
  }
}
