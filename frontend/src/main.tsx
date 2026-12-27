import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
// 1. 引入 TanStack Query 需要的 Provider 和 Client
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import '@/lib/browserProcessShim'
import './index.css'
import App from './App.tsx'
import { bootstrapCacheVersion, hasStoredCacheVersion } from '@/lib/cacheVersionBootstrap'
import { preloadRouteForPath } from '@/lib/routePreload'
import { initSentry } from '@/lib/sentry'
import { useAuthStore } from '@/store/useStore'

if (import.meta.env.DEV) {
  const LSM_BANNER = [
    '╔═══════════════════════════════════════════╗',
    '║                                           ║',
    '║     ██╗        ███████╗   ███╗   ███╗     ║',
    '║     ██║        ██╔════╝   ████╗ ████║     ║',
    '║     ██║        ███████╗   ██╔████╔██║     ║',
    '║     ██║        ╚════██║   ██║╚██╔╝██║     ║',
    '║     ███████╗   ███████║   ██║ ╚═╝ ██║     ║',
    '║     ╚══════╝   ╚══════╝   ╚═╝     ╚═╝     ║',
    '║                                           ║',
    '╚══════      Lab Storage Manager      ══════╝'
  ].join('\n')

  console.log(
    '%c' + LSM_BANNER,
    'color: #3b82f6; font-weight: bold; font-family: "Courier New", Courier, monospace; font-size: 12px; line-height: 12px;'
  )
}

initSentry()

// 2. 创建一个 QueryClient 实例
const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      refetchOnWindowFocus: false, // 推荐配置：切换浏览器标签页时不自动重新请求
      retry: 1,                    // 失败时默认重试 1 次
      gcTime: 15 * 60 * 1000,      // 路由往返保留查询缓存 15 分钟
    },
  },
})

function startCacheVersionBootstrap(): void {
  bootstrapCacheVersion(queryClient).catch((error) => {
    console.error('Cache version bootstrap failed:', error)
  })
}

function startApplication(): void {
  const rootElement = document.getElementById('root')
  if (!rootElement) {
    throw new Error('Root element not found')
  }

  // 并行启动运行时状态检查、当前路由分包预加载与会话校验，消除串行瀑布流。
  const { pathname, search } = globalThis.location
  preloadRouteForPath(pathname)
  startCacheVersionBootstrap()
  if (hasStoredCacheVersion() && !(pathname === '/login' && new URLSearchParams(search).get('switch') === '1')) {
    useAuthStore.getState().bootstrapAuth().catch(() => undefined)
  }

  createRoot(rootElement).render(
    <StrictMode>
      {/* 3. 使用 QueryClientProvider 包裹你的 App，并传入 queryClient */}
      <QueryClientProvider client={queryClient}>
        <App />
      </QueryClientProvider>
    </StrictMode>,
  )
}

startApplication()
