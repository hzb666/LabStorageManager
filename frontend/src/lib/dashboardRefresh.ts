import type { Query, QueryClient } from '@tanstack/react-query'
import type { AxiosResponse } from 'axios'
import { getAuthFlowEpoch } from '@/store/useStore'

export const PERSONAL_SUMMARY_QUERY_KEY = ['dashboard', 'personal', 'summary'] as const
const DASHBOARD_KEY = ['dashboard']
const CHANGE_HEADER = 'x-dashboard-change'
export type DashboardChange = string | symbol
export type DashboardWrite = Pick<AxiosResponse, 'headers'>
export type DashboardRefresh = (write?: DashboardWrite) => Promise<void>

type Refresh = { change: DashboardChange; epoch: number; work: Promise<boolean> }
// 仅记录当前 Query 的最后一次刷新，不跨账号、Query 生命周期或不同写入复用。
const refreshes = new WeakMap<Query, Refresh>()

function startsWithKey(key: readonly unknown[], prefix: readonly string[]) {
  return prefix.every((part, index) => key[index] === part)
}

function refreshOne(
  client: QueryClient, query: Query, change: DashboardChange, throwOnError: boolean,
) {
  const epoch = getAuthFlowEpoch()
  const before = query.state.dataUpdateCount
  // 无初始数据时 TanStack 会沿用变更前的请求，不能把它算作已覆盖这次变更。
  const alreadyLoading = query.state.data === undefined && query.state.fetchStatus !== 'idle'
  const filters = { queryKey: query.queryKey, exact: true }
  const work = client.invalidateQueries(filters, { throwOnError }).then(async () => {
    if (alreadyLoading) {
      // 一次通知也要覆盖变更前的首屏读取。后到的变更接管补查。
      if (getAuthFlowEpoch() !== epoch || !query.isActive()
        || refreshes.get(query)?.change !== change
        || query.state.fetchStatus !== 'idle') return false
      const initialCount = query.state.dataUpdateCount
      await client.invalidateQueries(filters, { throwOnError })
      return query.state.dataUpdateCount > initialCount && query.state.status === 'success'
    }
    return query.state.dataUpdateCount > before && query.state.status === 'success'
  })
  refreshes.set(query, { change, epoch, work })
  return work
}

async function refreshOnce(
  client: QueryClient, query: Query, change: DashboardChange, throwOnError: boolean,
) {
  let current = refreshes.get(query)
  while (current?.change === change && current.epoch === getAuthFlowEpoch()) {
    const success = await current.work
    if (current.epoch !== getAuthFlowEpoch() || !query.isActive()) return
    const next = refreshes.get(query)
    if (next === current) {
      if (success && !query.state.isInvalidated && query.state.status === 'success') return
      break
    }
    // 同一变更的补查尚在进行时等待结果；不同变更已接管时不取消新查询。
    if (next?.change !== change) return
    current = next
  }
  await refreshOne(client, query, change, throwOnError)
}

/** 只有明确属于相同写入的 HTTP / SSE / 统计通知共享刷新，失败时保留后续补查。 */
export async function refreshDashboardQueries(
  client: QueryClient,
  queryKey: readonly string[],
  change?: DashboardChange,
  excludedTab?: readonly string[],
  throwOnError = false,
) {
  const filters = { queryKey, predicate: (query: Query) => !excludedTab || !startsWithKey(query.queryKey, excludedTab) }
  const revision = change ?? Symbol()
  const active = client.getQueryCache().findAll({ ...filters, type: 'active' })
  await Promise.all([
    client.invalidateQueries({ ...filters, type: 'inactive', refetchType: 'none' }),
    ...active.map((query) => refreshOnce(client, query, revision, throwOnError)),
  ])
}

export async function refreshDashboardData(
  client: QueryClient,
  notify: (change: DashboardChange) => void,
  tabKey?: readonly string[],
  write?: DashboardWrite,
) {
  const id = write?.headers?.[CHANGE_HEADER]
  const change = typeof id === 'string' && id ? id : Symbol()
  const currentTab = tabKey
    ? refreshDashboardQueries(client, tabKey, change, undefined, true)
    : Promise.resolve()
  const remaining = refreshDashboardQueries(client, DASHBOARD_KEY, change, tabKey)
  await Promise.all([
    currentTab,
    remaining.then(() => notify(change)),
  ])
}
