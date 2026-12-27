import { LIB_ASSETS } from '@/lib/staticAssets'

export interface Mol {
  get_svg_with_highlights: (details: string) => string
  get_substruct_match?: (query: Mol) => string
  get_smarts?: () => string
  get_smiles?: () => string
  is_valid: () => boolean
  delete?: () => void
}

export type RDKitModule = {
  get_mol: (input: string) => Mol | null
  get_qmol?: (input: string) => Mol | null
  version: string
}

export type StructureHighlightQueryFormat = 'smarts' | 'molblock' | 'smiles'
export type StructureHighlightMatchMode = 'substructure' | 'exact'

export interface MoleculeWorkerRenderRequest {
  smiles: string
  width: number
  height: number
  includeBase?: boolean
  includeZoom?: boolean
  highlightQuery?: string | null
  highlightQueryFormat?: StructureHighlightQueryFormat
  highlightMatchMode?: StructureHighlightMatchMode
}

export interface MoleculeWorkerRenderResult {
  svg: string
  zoomSvg: string
  svgNaturalSize: { w: number; h: number }
  zoomNaturalSize: { w: number; h: number }
}

type WorkerResponseMessage = {
  id: number
  ok: boolean
  result?: MoleculeWorkerRenderResult
  error?: string
}

type PendingWorkerRequest = {
  resolve: (value: MoleculeWorkerRenderResult | undefined) => void
  reject: (reason?: unknown) => void
}

declare global {
  var RDKit: RDKitModule | undefined
  var initRDKitModule:
    | ((moduleConfig?: { locateFile?: (path: string) => string }) => Promise<RDKitModule>)
    | undefined
}

let rdkitLoaderPromise: Promise<RDKitModule> | null = null
let rdkitWorker: Worker | null = null
let workerDisabled = false
let nextWorkerRequestId = 1
const pendingWorkerRequests = new Map<number, PendingWorkerRequest>()

function rejectAllPendingWorkerRequests(error: Error): void {
  for (const pending of pendingWorkerRequests.values()) {
    pending.reject(error)
  }
  pendingWorkerRequests.clear()
}

function disableWorker(error: Error): void {
  workerDisabled = true
  if (rdkitWorker) {
    rdkitWorker.terminate()
    rdkitWorker = null
  }
  rejectAllPendingWorkerRequests(error)
}

function getRDKitWorker(): Worker | null {
  if (workerDisabled || typeof Worker === 'undefined') {
    return null
  }
  if (rdkitWorker) {
    return rdkitWorker
  }
  try {
    const worker = new Worker(LIB_ASSETS.rdkitWorkerUrl)
    worker.onmessage = (event: MessageEvent<WorkerResponseMessage>) => {
      const { id, ok, result, error } = event.data ?? {}
      const pending = pendingWorkerRequests.get(id)
      if (!pending) return
      pendingWorkerRequests.delete(id)
      if (ok) {
        pending.resolve(result)
      } else {
        pending.reject(new Error(error || '结构式渲染失败'))
      }
    }
    worker.onerror = () => {
      disableWorker(new Error('RDKit Worker 运行失败'))
    }
    worker.onmessageerror = () => {
      disableWorker(new Error('RDKit Worker 消息反序列化失败'))
    }
    rdkitWorker = worker
    return worker
  } catch {
    workerDisabled = true
    return null
  }
}

function sendWorkerMessage(payload: Record<string, unknown>): Promise<MoleculeWorkerRenderResult | undefined> {
  const worker = getRDKitWorker()
  if (!worker) {
    return Promise.reject(new Error('RDKit Worker 不可用'))
  }
  const id = nextWorkerRequestId
  nextWorkerRequestId += 1
  return new Promise((resolve, reject) => {
    pendingWorkerRequests.set(id, { resolve, reject })
    try {
      worker.postMessage({ id, ...payload })
    } catch (error) {
      pendingWorkerRequests.delete(id)
      reject(error instanceof Error ? error : new Error(String(error)))
    }
  })
}

function isWorkerBootstrapFailure(error: unknown): boolean {
  const message = error instanceof Error ? error.message : String(error)
  return (
    message.includes('RDKit Worker') ||
    message.includes('RDKit 模块未初始化') ||
    message.includes('importScripts') ||
    message.includes('Failed to execute') ||
    message.includes('Failed to fetch') ||
    message.includes('WebAssembly')
  )
}

export async function renderMoleculeSvgInWorker(
  request: MoleculeWorkerRenderRequest,
): Promise<MoleculeWorkerRenderResult | null> {
  if (!getRDKitWorker()) {
    return null
  }
  try {
    const result = await sendWorkerMessage({
      type: 'render',
      rdkitScriptUrl: LIB_ASSETS.rdkitScriptUrl,
      rdkitWasmUrl: LIB_ASSETS.rdkitWasmUrl,
      ...request,
    })
    return result ?? null
  } catch (error) {
    if (isWorkerBootstrapFailure(error)) {
      disableWorker(error instanceof Error ? error : new Error(String(error)))
      return null
    }
    throw error
  }
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

async function loadRDKitScript(): Promise<void> {
  const existingScript = document.querySelector<HTMLScriptElement>('#rdkit-script')
  if (existingScript) {
    if (globalThis.initRDKitModule) return
    existingScript.remove()
  }

  await new Promise<void>((resolve, reject) => {
    const script = document.createElement('script')
    script.id = 'rdkit-script'
    script.src = LIB_ASSETS.rdkitScriptUrl
    script.async = true
    script.onload = () => resolve()
    script.onerror = () => {
      script.remove()
      reject(new Error('RDKit 脚本加载失败'))
    }
    document.head.appendChild(script)
  })
}

async function initRDKit(): Promise<RDKitModule> {
  await loadRDKitScript()

  let retries = 0
  while (!globalThis.initRDKitModule && retries < 50) {
    await sleep(100)
    retries += 1
  }

  if (!globalThis.initRDKitModule) {
    document.querySelector('#rdkit-script')?.remove()
    throw new Error('RDKit 模块未初始化')
  }

  const rdkit = await globalThis.initRDKitModule({
    locateFile: (path) => {
      if (path.endsWith('.wasm')) {
        return LIB_ASSETS.rdkitWasmUrl
      }
      return `/lib/${path}`
    },
  })
  globalThis.RDKit = rdkit
  return rdkit
}

// RDKit 初始化保持 single-flight，页面空闲预热和结构图渲染共享同一实例。
export async function loadRDKitModule(): Promise<RDKitModule> {
  if (globalThis.RDKit) return globalThis.RDKit
  if (rdkitLoaderPromise) return rdkitLoaderPromise

  rdkitLoaderPromise = initRDKit().catch((error) => {
    rdkitLoaderPromise = null
    throw error
  })
  return rdkitLoaderPromise
}

export async function preloadRDKitModule(): Promise<void> {
  if (getRDKitWorker()) {
    try {
      await sendWorkerMessage({
        type: 'preload',
        rdkitScriptUrl: LIB_ASSETS.rdkitScriptUrl,
        rdkitWasmUrl: LIB_ASSETS.rdkitWasmUrl,
      })
      return
    } catch (error) {
      if (isWorkerBootstrapFailure(error)) {
        disableWorker(error instanceof Error ? error : new Error('RDKit Worker 预热失败'))
      } else {
        return
      }
    }
  }
  await loadRDKitModule()
}
