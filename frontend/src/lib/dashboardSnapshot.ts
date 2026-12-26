import { CanceledError, type AxiosRequestConfig, type AxiosResponse } from 'axios'
import { getAuthFlowEpoch, useAuthStore } from '@/store/useStore'

const NOT_MODIFIED = 304
const SNAPSHOT_TAG = /^W\/"[a-f0-9]{64}"$/

type Snapshot = { epoch: number; data: { data?: unknown }; tag?: string }
type FetchSnapshot = (config?: AxiosRequestConfig) => Promise<AxiosResponse<Snapshot['data']>>

function checkScope(epoch: number, signal?: AbortSignal) {
  if (signal?.aborted || epoch !== getAuthFlowEpoch()) throw new CanceledError()
}

function snapshotFromResponse(response: AxiosResponse<Snapshot['data']>, epoch: number, previous?: Snapshot) {
  if (response.status === NOT_MODIFIED) {
    if (!previous?.tag) throw new Error('仪表盘快照校验失败')
    return previous
  }
  const tag = response.headers.etag
  return { epoch, data: response.data, tag: typeof tag === 'string' && SNAPSHOT_TAG.test(tag) ? tag : undefined }
}

type Reader = ReturnType<typeof createDashboardSnapshotReader>
const readers = new WeakMap<object, Map<FetchSnapshot, Reader>>()

/** 同一登录用户切回页签时复用校验器；八种权限/页签使用各自的稳定 API 函数。 */
export function dashboardSnapshotReader(fetchSnapshot: FetchSnapshot) {
  const user = useAuthStore.getState().user
  if (!user) return createDashboardSnapshotReader(fetchSnapshot)
  const scoped = readers.get(user) ?? new Map<FetchSnapshot, Reader>()
  readers.set(user, scoped)
  const reader = scoped.get(fetchSnapshot) ?? createDashboardSnapshotReader(fetchSnapshot)
  scoped.set(fetchSnapshot, reader)
  return reader
}

/** 不持久化；重新挂载与独立请求均先验证，绝不把本地快照当作新鲜响应。 */
export function createDashboardSnapshotReader(fetchSnapshot: FetchSnapshot) {
  let last: Snapshot | undefined
  let revision = 0
  // 同轮无限查询重取的各页共享 signal；另一次翻页、变更或主动刷新会收到新的 signal。
  const batches = new WeakMap<AbortSignal, Snapshot>()

  return async (signal?: AbortSignal) => {
    const epoch = getAuthFlowEpoch()
    checkScope(epoch, signal)
    const batch = signal && batches.get(signal)
    if (batch?.epoch === epoch) return batch

    const request = ++revision
    const previous = last?.epoch === epoch ? last : undefined
    const response = await fetchSnapshot({
      signal,
      ...(previous?.tag && {
        headers: { 'If-None-Match': previous.tag },
        validateStatus: (status: number) => (status >= 200 && status < 300) || status === NOT_MODIFIED,
      }),
    })
    checkScope(epoch, signal)
    const snapshot = snapshotFromResponse(response, epoch, previous)
    if (request === revision) last = snapshot
    if (signal) batches.set(signal, snapshot)
    return snapshot
  }
}
