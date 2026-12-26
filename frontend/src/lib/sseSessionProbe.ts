const PROBE_TIMEOUT_MS = 5000
let inFlight: { url: string; epoch: number; result: Promise<number | undefined> } | undefined

async function fetchSessionStatus(url: string) {
  const controller = new AbortController()
  const timeout = globalThis.setTimeout(() => controller.abort(), PROBE_TIMEOUT_MS)
  try {
    const response = await fetch(url, {
      method: 'GET', credentials: 'include', cache: 'no-store', signal: controller.signal,
    })
    return response.status
  } catch {
    // 网络故障和超时保持原有退避重连，不推断登录状态。
    return undefined
  } finally {
    globalThis.clearTimeout(timeout)
  }
}

/** 各连接独立重连，只共享同一次认证流程中尚未结束的探测。 */
export function probeSSESession(url: string, epoch: number): Promise<number | undefined> {
  if (inFlight?.epoch === epoch && inFlight.url === url) return inFlight.result
  const result = fetchSessionStatus(url).finally(() => {
    if (inFlight?.result === result) inFlight = undefined
  })
  inFlight = { url, epoch, result }
  return result
}
