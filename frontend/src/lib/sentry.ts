import { getBackendOrigin } from '@/lib/apiConfig'

const DEFAULT_TRACES_SAMPLE_RATE = 0.05
const DEFAULT_REPLAYS_SESSION_SAMPLE_RATE = 0
const DEFAULT_REPLAYS_ON_ERROR_SAMPLE_RATE = 0

type BrowserIdleWindow = Window & {
  requestIdleCallback?: (callback: IdleRequestCallback, options?: IdleRequestOptions) => number
}

function parseSampleRate(value: string | undefined, fallback: number): number {
  if (!value?.trim()) {
    return fallback
  }

  const parsed = Number(value)
  if (!Number.isFinite(parsed)) {
    return fallback
  }
  return Math.min(Math.max(parsed, 0), 1)
}

function getOptionalEnv(value: string | undefined): string | undefined {
  const normalized = value?.trim()
  return normalized || undefined
}

export function initSentry(): void {
  const dsn = getOptionalEnv(import.meta.env.VITE_SENTRY_DSN)
  if (!dsn) {
    return
  }

  const environment = getOptionalEnv(import.meta.env.VITE_SENTRY_ENVIRONMENT) ?? import.meta.env.MODE
  const release = getOptionalEnv(import.meta.env.VITE_SENTRY_RELEASE)
  const tracesSampleRate = parseSampleRate(
    import.meta.env.VITE_SENTRY_TRACES_SAMPLE_RATE,
    DEFAULT_TRACES_SAMPLE_RATE,
  )
  const replaysSessionSampleRate = parseSampleRate(
    import.meta.env.VITE_SENTRY_REPLAYS_SESSION_SAMPLE_RATE,
    DEFAULT_REPLAYS_SESSION_SAMPLE_RATE,
  )
  const replaysOnErrorSampleRate = parseSampleRate(
    import.meta.env.VITE_SENTRY_REPLAYS_ON_ERROR_SAMPLE_RATE,
    DEFAULT_REPLAYS_ON_ERROR_SAMPLE_RATE,
  )
  const needsReplay = replaysSessionSampleRate > 0 || replaysOnErrorSampleRate > 0

  const start = () => {
    import('@sentry/react')
      .then((Sentry) => {
        const integrations = needsReplay
          ? [Sentry.browserTracingIntegration(), Sentry.replayIntegration()]
          : [Sentry.browserTracingIntegration()]
        Sentry.init({
          dsn,
          environment,
          release,
          sendDefaultPii: false,
          integrations,
          tracesSampleRate,
          replaysSessionSampleRate,
          replaysOnErrorSampleRate,
          tracePropagationTargets: [
            /^\//,
            getBackendOrigin(),
          ],
        })
      })
      .catch(() => {
        // 监控 SDK 按需加载失败不影响业务启动。
      })
  }

  const browserWindow = typeof window === 'undefined' ? undefined : (window as BrowserIdleWindow)
  if (typeof browserWindow?.requestIdleCallback === 'function') {
    browserWindow.requestIdleCallback(start, { timeout: 2000 })
  } else {
    globalThis.setTimeout(start, 0)
  }
}
