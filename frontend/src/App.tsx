import { lazy, Suspense, useEffect, useRef, useState } from 'react'
import { BrowserRouter, Routes, Route, Navigate, useLocation, Outlet, Link } from 'react-router-dom'
import { Layout } from '@/pages/Layout'
import { LoginRoute } from '@/components/LoginRoute'
import { MaintenancePage } from '@/pages/Maintenance'
import { CartImportLoadingScreen } from '@/components/CartImportLoadingScreen'
import { AuthDeferredShell } from '@/components/AuthDeferredShell'
import { useAuthStore } from '@/store/useStore'
import { ToastContainer } from '@/components/ui/Toast'
import { TooltipProvider } from '@/components/ui/Tooltip'
import { useTheme } from '@/hooks/useTheme'
import { ErrorBoundary } from '@/components/ErrorBoundary'
import { UserRoles } from '@/lib/constants'
import { canWriteNonPublicData } from '@/lib/permissions'
import {
  resolveRuntimeInventoryReadOnly,
  resolveRuntimeMaintenanceMode,
  resolveRuntimeSnapshotCreatedAt,
} from '@/lib/cacheVersionBootstrap'
import {
  InventoryReadOnlyContext,
  useInventoryReadOnly,
  useInventorySnapshotCreatedAt,
} from '@/lib/inventoryReadOnly'
import { formatDateTime } from '@/lib/utils'
import { routeImporters } from '@/lib/routePreload'

// 懒加载页面组件 - 复用 routePreload 以支持悬停/空闲预加载
const Dashboard = lazy(routeImporters.dashboard)
const InventoryPage = lazy(routeImporters.inventory)
const InventoryOperationTimelinePage = lazy(routeImporters.inventoryTimeline)
const CommonShelfPage = lazy(routeImporters.commonShelf)
const ImportPage = lazy(routeImporters.importPage)
const CartImportPage = lazy(routeImporters.cartImport)
const AdminUsersPage = lazy(routeImporters.adminUsers)
const ReagentOrdersPage = lazy(routeImporters.reagentOrders)
const ConsumableOrdersPage = lazy(routeImporters.consumableOrders)
const NotFoundPage = lazy(routeImporters.notFound)
const DeviceManagement = lazy(routeImporters.devices)
const AnnouncementManagement = lazy(routeImporters.adminAnnouncements)
const OperationLogsPage = lazy(routeImporters.logs)

function AuthCheckingScreen() {
  return <div className="min-h-svh flex items-center justify-center text-muted-foreground">正在验证登录状态...</div>
}

function RuntimeCheckingScreen() {
  return <div className="min-h-svh flex items-center justify-center text-muted-foreground">正在读取系统状态...</div>
}

function MaintenanceModeGate({ children }: Readonly<{ children: React.ReactNode }>) {
  const location = useLocation()
  const [maintenanceMode, setMaintenanceMode] = useState<boolean | null>(null)
  const [inventoryReadOnly, setInventoryReadOnly] = useState(false)
  const [snapshotCreatedAt, setSnapshotCreatedAt] = useState<string | null>(null)

  useEffect(() => {
    let active = true
    Promise.all([
      resolveRuntimeMaintenanceMode(),
      resolveRuntimeInventoryReadOnly(),
      resolveRuntimeSnapshotCreatedAt(),
    ])
      .then(([enabled, readOnly, snapshotTime]) => {
        if (active) {
          setInventoryReadOnly(readOnly)
          setSnapshotCreatedAt(snapshotTime)
          setMaintenanceMode(enabled)
        }
      })
      .catch(() => {
        if (active) {
          setMaintenanceMode(false)
        }
      })
    return () => {
      active = false
    }
  }, [])

  if (maintenanceMode === null) {
    return <RuntimeCheckingScreen />
  }
  if (!maintenanceMode) {
    return (
      <InventoryReadOnlyContext.Provider value={{ enabled: inventoryReadOnly, snapshotCreatedAt }}>
        {children}
      </InventoryReadOnlyContext.Provider>
    )
  }
  if (location.pathname !== '/maintenance') {
    return <Navigate to="/maintenance" replace />
  }
  return <MaintenancePage />
}

function ProtectedRoute({
  children,
  checkingFallback,
}: Readonly<{
  children: React.ReactNode
  checkingFallback?: React.ReactNode
}>) {
  const authStatus = useAuthStore((state) => state.authStatus)
  const isAuthenticated = useAuthStore((state) => state.isAuthenticated)
  if (authStatus === 'checking') {
    return <>{checkingFallback ?? <AuthCheckingScreen />}</>
  }
  if (!isAuthenticated) {
    return <Navigate to="/login" replace />
  }
  return <>{children}</>
}

function ProtectedLayoutRoute() {
  const inventoryReadOnly = useInventoryReadOnly()
  const snapshotCreatedAt = useInventorySnapshotCreatedAt()
  const authStatus = useAuthStore((state) => state.authStatus)
  const isAuthenticated = useAuthStore((state) => state.isAuthenticated)
  const user = useAuthStore((state) => state.user)

  if (authStatus === 'checking' && user && !inventoryReadOnly) {
    // 硬刷新校验会话时继续显示 Layout 外壳，业务内容区等待校验完成。
    return <Layout deferOutlet />
  }
  if (authStatus === 'checking') {
    return <AuthCheckingScreen />
  }
  if (!isAuthenticated) {
    return <Navigate to="/login" replace />
  }

  if (inventoryReadOnly) {
    return (
      <div className="min-h-svh bg-background text-foreground">
        <header className="flex flex-wrap items-center justify-between gap-3 border-b bg-muted px-6 py-4">
          <span>
            系统维护中，库存仅供查询
            {snapshotCreatedAt ? `（数据截至 ${formatDateTime(snapshotCreatedAt)}）` : ''}
          </span>
          <Link to="/login?switch=1" className="text-primary hover:underline">切换账户</Link>
        </header>
        <main className="p-4 md:p-6"><Outlet /></main>
      </div>
    )
  }
  return <Layout />
}

function AdminRoute({ children }: Readonly<{ children: React.ReactNode }>) {
  const user = useAuthStore((state) => state.user)
  if (user?.role !== UserRoles.ADMIN) {
    return <Navigate to="/" replace />
  }
  return <>{children}</>
}

function NonPublicRoute({ children }: Readonly<{ children: React.ReactNode }>) {
  const user = useAuthStore((state) => state.user)
  if (!canWriteNonPublicData(user?.role)) {
    return <Navigate to="/" replace />
  }
  return <>{children}</>
}

function AppContent() {
  const inventoryReadOnly = useInventoryReadOnly()
  const location = useLocation()
  const initialLocation = useRef(location)
  const bootstrapAuth = useAuthStore((state) => state.bootstrapAuth)
  useEffect(() => {
    const { pathname, search } = initialLocation.current
    if (pathname === '/login' && new URLSearchParams(search).get('switch') === '1') return
    if (useAuthStore.getState().authStatus !== 'checking') return
    void bootstrapAuth()
  }, [bootstrapAuth])

  if (inventoryReadOnly && location.pathname !== '/login' && location.pathname !== '/inventory') {
    return <Navigate to="/inventory" replace />
  }

  return (
    <TooltipProvider>
      <ToastContainer />
      <Routes>
          <Route path="/login" element={<LoginRoute />} />
          <Route
            path="/cart-import"
            element={
              <ProtectedRoute checkingFallback={<CartImportLoadingScreen />}>
                <Suspense fallback={<CartImportLoadingScreen />}>
                  <CartImportPage />
                </Suspense>
              </ProtectedRoute>
            }
          />
          <Route path="*" element={<NotFoundPage />} />
          <Route
            path="/"
            element={<ProtectedLayoutRoute />}
          >
            <Route index element={
              <Suspense fallback={<AuthDeferredShell pathname="/" />}>
                <Dashboard />
              </Suspense>
            } />
            <Route path="reagents" element={
              <Suspense fallback={<AuthDeferredShell pathname="/reagents" />}>
                <ReagentOrdersPage />
              </Suspense>
            } />
            <Route path="consumables" element={
              <Suspense fallback={<AuthDeferredShell pathname="/consumables" />}>
                <ConsumableOrdersPage />
              </Suspense>
            } />
            <Route path="inventory" element={
              <Suspense fallback={<AuthDeferredShell pathname="/inventory" />}>
                <InventoryPage />
              </Suspense>
            } />
            <Route path="inventory/:internalCode" element={
              <Suspense fallback={<AuthDeferredShell pathname="/inventory" />}>
                <InventoryOperationTimelinePage />
              </Suspense>
            } />
            <Route path="common-shelf" element={
              <Suspense fallback={<AuthDeferredShell pathname="/common-shelf" />}>
                <CommonShelfPage />
              </Suspense>
            } />
            <Route path="import" element={
              <NonPublicRoute>
                <Suspense fallback={<AuthDeferredShell pathname="/import" />}>
                  <ImportPage />
                </Suspense>
              </NonPublicRoute>
            } />
            <Route
              path="admin/users"
              element={
                <AdminRoute>
                  <Suspense fallback={<AuthDeferredShell pathname="/admin/users" />}>
                    <AdminUsersPage />
                  </Suspense>
                </AdminRoute>
              }
            />
            <Route
              path="admin/announcements"
              element={
                <AdminRoute>
                  <Suspense fallback={<AuthDeferredShell pathname="/admin/announcements" />}>
                    <AnnouncementManagement />
                  </Suspense>
                </AdminRoute>
              }
            />
            <Route path="devices" element={
              <Suspense fallback={<AuthDeferredShell pathname="/devices" />}>
                <DeviceManagement />
              </Suspense>
            } />
            <Route path="logs" element={
              <NonPublicRoute>
                <Suspense fallback={<AuthDeferredShell pathname="/logs" />}>
                  <OperationLogsPage />
                </Suspense>
              </NonPublicRoute>
            } />
            <Route
              path="admin/logs"
              element={
                <AdminRoute>
                  <Suspense fallback={<AuthDeferredShell pathname="/admin/logs" />}>
                    <OperationLogsPage />
                  </Suspense>
                </AdminRoute>
              }
            />
          </Route>
      </Routes>
    </TooltipProvider>
  )
}

function AppRouter() {
  useTheme()

  return (
    <BrowserRouter>
      <MaintenanceModeGate>
        <AppContent />
      </MaintenanceModeGate>
    </BrowserRouter>
  )
}

function App() {
  return (
    <ErrorBoundary>
      <AppRouter />
    </ErrorBoundary>
  )
}

export default App

