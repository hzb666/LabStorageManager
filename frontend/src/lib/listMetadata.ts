import { CanceledError } from 'axios'
import type { QueryClient } from '@tanstack/react-query'
import { api, userAdminAPI, type LogsResponse } from '@/api/client'
import { getAuthFlowEpoch } from '@/store/useStore'

type LogUser = Pick<LogsResponse, 'username' | 'user_id'>
type UserPage = { totalWithoutFilter?: number }
const COUNT_SHARE_MS = 400
const FETCHING = 'fetching'

export function logUserKey(token: string) {
  return ['logs-user-info', getAuthFlowEpoch(), token] as const
}

/** 只在内存交接刚签发的标题信息，不把用户名或额外的访问凭据写入历史记录。 */
export async function openLogAccess(client: QueryClient, userId: number) {
  const epoch = getAuthFlowEpoch()
  const { data } = await userAdminAPI.generateLogsToken(userId)
  if (epoch === getAuthFlowEpoch() && data.user_id === userId && data.username) {
    client.setQueryData<LogUser>(logUserKey(data.token), { user_id: userId, username: data.username })
  }
  return data.token
}

export async function loadLogUser(token: string): Promise<LogUser> {
  const { data } = await api.post<LogsResponse>('/admin/users/logs/query', { token, skip: 0, limit: 0 })
  return { user_id: data.user_id, username: data.username }
}

async function waitForPage(page: Promise<UserPage>, signal: AbortSignal) {
  let timer: ReturnType<typeof setTimeout> | undefined
  let stop: () => void
  const timeout = new Promise<undefined>(resolve => {
    stop = () => resolve(undefined)
    timer = setTimeout(stop, COUNT_SHARE_MS)
    signal.addEventListener('abort', stop, { once: true })
  })
  try {
    return await Promise.race([page.catch(() => undefined), timeout])
  } finally {
    clearTimeout(timer)
    signal.removeEventListener('abort', stop!)
  }
}

/** 只借用同轮开始的用户列表读取。慢、失败或未覆盖写入的列表不能阻止原 count Query 补查。 */
export async function readAdminUserTotal(client: QueryClient, pageKey: readonly unknown[], signal: AbortSignal) {
  // 让同一次失效中的列表请求全部开始，避免绑定到刚被取消的旧请求。
  await Promise.resolve()
  const page = client.getQueryCache().find<UserPage>({ queryKey: pageKey, exact: true })
  const initialBeforeWrite = page?.state.isInvalidated && page.state.data === undefined
  if (!initialBeforeWrite && page?.state.fetchStatus === FETCHING && page.promise) {
    const result = await waitForPage(page.promise, signal)
    if (!signal.aborted && typeof result?.totalWithoutFilter === 'number') return result.totalWithoutFilter
  }
  if (signal.aborted) throw new CanceledError()
  const response = await userAdminAPI.list({ skip: 0, limit: 0 }, { signal })
  return response.data.total || 0
}
