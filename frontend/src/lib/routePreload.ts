import { loadMoleculeStructure } from '@/lib/moleculePreload'

type BrowserIdleWindow = Window & {
  requestIdleCallback?: (callback: IdleRequestCallback, options?: IdleRequestOptions) => number
  cancelIdleCallback?: (handle: number) => void
}

export const routeImporters = {
  dashboard: () => import('@/pages/Dashboard').then((m) => ({ default: m.Dashboard })),
  inventory: () => import('@/pages/Inventory').then((m) => ({ default: m.InventoryPage })),
  inventoryTimeline: () => import('@/pages/InventoryOperationTimeline'),
  commonShelf: () => import('@/pages/CommonShelf').then((m) => ({ default: m.CommonShelfPage })),
  importPage: () => import('@/pages/Import').then((m) => ({ default: m.ImportPage })),
  cartImport: () => import('@/pages/CartImport').then((m) => ({ default: m.CartImportPage })),
  adminUsers: () => import('@/pages/AdminUsers').then((m) => ({ default: m.AdminUsersPage })),
  reagentOrders: () => import('@/pages/ReagentOrders').then((m) => ({ default: m.ReagentOrdersPage })),
  consumableOrders: () => import('@/pages/ConsumableOrders').then((m) => ({ default: m.ConsumableOrdersPage })),
  notFound: () => import('@/pages/NotFound').then((m) => ({ default: m.NotFoundPage })),
  devices: () => import('@/pages/DeviceManagement').then((m) => ({ default: m.default })),
  adminAnnouncements: () => import('@/pages/AnnouncementManagement').then((m) => ({ default: m.AnnouncementManagement })),
  logs: () => import('@/pages/OperationLogs').then((m) => ({ default: m.default })),
} as const

type RouteImporter = () => Promise<unknown>

const preloaded = new WeakSet<RouteImporter>()

function runPreload(importer: RouteImporter): void {
  if (preloaded.has(importer)) return
  preloaded.add(importer)
  importer().catch(() => {
    preloaded.delete(importer)
  })
}

const EXACT_ROUTE_IMPORTERS: Readonly<Record<string, RouteImporter>> = {
  '/': routeImporters.dashboard,
  '/inventory': routeImporters.inventory,
  '/reagents': routeImporters.reagentOrders,
  '/consumables': routeImporters.consumableOrders,
  '/common-shelf': routeImporters.commonShelf,
  '/import': routeImporters.importPage,
  '/cart-import': routeImporters.cartImport,
  '/admin/users': routeImporters.adminUsers,
  '/admin/announcements': routeImporters.adminAnnouncements,
  '/devices': routeImporters.devices,
  '/logs': routeImporters.logs,
  '/admin/logs': routeImporters.logs,
}

function resolveRouteImporter(pathname: string): RouteImporter | null {
  let end = pathname.length
  while (end > 1 && pathname[end - 1] === '/') {
    end -= 1
  }
  const normalized = pathname.slice(0, end) || '/'
  if (normalized in EXACT_ROUTE_IMPORTERS) {
    return EXACT_ROUTE_IMPORTERS[normalized]
  }
  if (normalized.startsWith('/inventory/')) return routeImporters.inventoryTimeline
  return null
}

export function preloadRouteForPath(pathname: string): void {
  const importer = resolveRouteImporter(pathname)
  if (importer) runPreload(importer)
}

export function getRoutePreloadProps(pathname: string) {
  const trigger = () => preloadRouteForPath(pathname)
  return {
    onMouseEnter: trigger,
    onFocus: trigger,
    onPointerDown: trigger,
  }
}

const CORE_ROUTES: readonly RouteImporter[] = [
  routeImporters.dashboard,
  routeImporters.inventory,
  routeImporters.reagentOrders,
  routeImporters.consumableOrders,
  routeImporters.commonShelf,
  loadMoleculeStructure,
]

let coreWarmupScheduled = false

/** 空闲时预热常用业务路由分包，不预加载 Ketcher/RDKit 等重型可选模块。 */
export function preloadCoreRoutesWhenIdle(): void {
  if (coreWarmupScheduled || typeof window === 'undefined') return
  coreWarmupScheduled = true
  const schedule = () => {
    for (const importer of CORE_ROUTES) {
      runPreload(importer)
    }
  }
  const browserWindow = window as BrowserIdleWindow
  if (typeof browserWindow.requestIdleCallback === 'function') {
    browserWindow.requestIdleCallback(schedule, { timeout: 2000 })
  } else {
    window.setTimeout(schedule, 1200)
  }
}
