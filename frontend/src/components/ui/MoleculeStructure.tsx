import { useState, useEffect } from 'react'
import type { CSSProperties, HTMLAttributes } from 'react'
import { createPortal } from 'react-dom'
import {
  useFloating,
  autoUpdate,
  offset,
  shift,
  flip,
  size,
  useHover,
  useInteractions,
  useTransitionStyles,
} from '@floating-ui/react'
import { MoleculeSurface } from '@/components/ui/MoleculeSurface'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/Tooltip'
import { useIsMobile } from '@/hooks/useMobile'
import { getCachedSmiles, querySmiles } from '@/lib/chemicalProperties'
import { loadRDKitModule, renderMoleculeSvgInWorker } from '@/lib/rdkitLoader'
import type {
  Mol,
  MoleculeWorkerRenderResult,
  RDKitModule,
  StructureHighlightMatchMode,
  StructureHighlightQueryFormat,
} from '@/lib/rdkitLoader'
import { isSpecialCasValue } from '@/lib/validationSchemas'

const moleculeTransition = {
  duration: 200,
  initial: { transform: 'scale(0.9)', opacity: 0 },
  open: { transform: 'scale(1)', opacity: 1 },
  close: { transform: 'scale(0.9)', opacity: 0 },
}
const INLINE_IMAGE_TRANSITION =
  'width 200ms cubic-bezier(0.25, 0.1, 0.25, 1), height 200ms cubic-bezier(0.25, 0.1, 0.25, 1)'

export { MoleculeSurface }

interface MoleculeStructureProps {
  casNumber: string
  width?: number
  height?: number
  isDark?: boolean
  smiles?: string | null
  highlightQuery?: string | null
  highlightQueryFormat?: StructureHighlightQueryFormat
  highlightMatchMode?: StructureHighlightMatchMode
  // 在父浮层内放大，让父容器随结构图一起调整尺寸。
  inlineZoom?: boolean
  tooltipSideOffset?: number
}

type LoadingState = 'idle' | 'loading' | 'ready' | 'error'
type NaturalSize = { w: number; h: number }

type MoleculeSvgCacheValue = {
  svgDataUri: string
  zoomSvgDataUri: string
  svgNaturalSize: NaturalSize
  zoomNaturalSize: NaturalSize
}

type MoleculeSvgState = {
  svgDataUri: string
  zoomSvgDataUri: string
  svgNaturalSize: NaturalSize
  zoomNaturalSize: NaturalSize
  canZoom: boolean
}

type RDKitHighlightDetails = {
  atoms?: number[]
  bonds?: number[]
  [key: string]: unknown
}

// 内存级缓存随刷新失效，大段 SVG 不写入持久化存储。
const SVG_MAX_CACHE_SIZE = 100
const svgCache = new Map<string, MoleculeSvgCacheValue>()
const inFlightSvgRenders = new Map<string, Promise<MoleculeSvgCacheValue>>()
const MOLECULE_RENDER_CONCURRENCY = 3
const DUMMY_ATOM_SMARTS_PATTERN = /\[#0(:\d+)?\]/g

let activeMainThreadRenderCount = 0
type MoleculeRenderQueueItem<T = unknown> = {
  task: () => T | Promise<T>
  resolve: (value: T) => void
  reject: (reason?: unknown) => void
}
const mainThreadRenderQueue: MoleculeRenderQueueItem[] = []

function finishMainThreadRenderTask(): void {
  activeMainThreadRenderCount -= 1
  runNextMainThreadRenderTask()
}

function executeMainThreadRenderTask(item: MoleculeRenderQueueItem): void {
  activeMainThreadRenderCount += 1
  Promise.resolve()
    .then(item.task)
    .then(item.resolve, item.reject)
    .finally(finishMainThreadRenderTask)
}

function runNextMainThreadRenderTask(): void {
  while (
    activeMainThreadRenderCount < MOLECULE_RENDER_CONCURRENCY &&
    mainThreadRenderQueue.length > 0
  ) {
    const item = mainThreadRenderQueue.shift()
    if (item) executeMainThreadRenderTask(item)
  }
}

function enqueueMainThreadRender<T>(task: () => T | Promise<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    mainThreadRenderQueue.push({ task, resolve, reject } as MoleculeRenderQueueItem)
    runNextMainThreadRenderTask()
  })
}

// 从 RDKit 输出的 SVG 字符串中提取原始宽高，用于判断是否可放大。
function extractNaturalSize(svgString: string): NaturalSize {
  const widthMatch = /width=['"]([\d.]+)(?:px)?['"]/.exec(svgString)
  const heightMatch = /height=['"]([\d.]+)(?:px)?['"]/.exec(svgString)
  return {
    w: widthMatch ? Number.parseFloat(widthMatch[1]) : 0,
    h: heightMatch ? Number.parseFloat(heightMatch[1]) : 0,
  }
}

// 将 SVG 文本安全编码为 data URI，供 img 标签直接渲染并缓存复用。
function svgToDataUri(svgString: string): string {
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svgString)}`
}

function hashString(value: string): string {
  let hash = 0
  for (let index = 0; index < value.length; index += 1) {
    hash = (hash * 31 + value.charCodeAt(index)) | 0
  }
  return Math.abs(hash).toString(36)
}

// 生成缓存键，确保同一结构、尺寸、高亮与渲染模式下复用编码结果。
function createCacheKey(args: {
  smiles: string
  width: number
  height: number
  inlineZoom: boolean
  highlightQuery?: string | null
  highlightQueryFormat?: StructureHighlightQueryFormat
  highlightMatchMode?: StructureHighlightMatchMode
}): string {
  const {
    smiles,
    width,
    height,
    inlineZoom,
    highlightQuery,
    highlightQueryFormat,
    highlightMatchMode,
  } = args
  const normalizedHighlightQuery = highlightQuery?.trim()
  const highlightKey = normalizedHighlightQuery
    ? `${highlightMatchMode ?? 'substructure'}_${highlightQueryFormat ?? 'molblock'}_${hashString(normalizedHighlightQuery)}`
    : 'plain'
  const sizeKey = inlineZoom ? 'inline' : `${width}x${height}`
  return `${smiles}_${sizeKey}_${highlightKey}`
}

function toMoleculeSvgState(
  cached: MoleculeSvgCacheValue,
  width: number,
  height: number,
): MoleculeSvgState {
  return {
    ...cached,
    canZoom: cached.zoomNaturalSize.w > width || cached.zoomNaturalSize.h > height,
  }
}

// 读取缓存并刷新 LRU 顺序，命中时直接返回可渲染数据。
function readCachedSvgState(
  cacheKey: string,
  width: number,
  height: number,
): MoleculeSvgState | null {
  const cached = svgCache.get(cacheKey)
  if (!cached) return null

  svgCache.delete(cacheKey)
  svgCache.set(cacheKey, cached)
  return toMoleculeSvgState(cached, width, height)
}

// 写入渲染缓存并在超限时淘汰最早条目，控制内存上限。
function writeCachedSvgState(cacheKey: string, value: MoleculeSvgCacheValue): void {
  svgCache.delete(cacheKey)
  if (svgCache.size >= SVG_MAX_CACHE_SIZE) {
    const oldest = svgCache.keys().next()
    if (!oldest.done) {
      svgCache.delete(oldest.value)
    }
  }
  svgCache.set(cacheKey, value)
}

function encodeRenderedResult(result: MoleculeWorkerRenderResult): MoleculeSvgCacheValue {
  const zoomSvgDataUri = svgToDataUri(result.zoomSvg)
  const svgDataUri = result.svg === result.zoomSvg ? zoomSvgDataUri : svgToDataUri(result.svg)
  return {
    svgDataUri,
    zoomSvgDataUri,
    svgNaturalSize: result.svgNaturalSize,
    zoomNaturalSize: result.zoomNaturalSize,
  }
}

function parseRDKitHighlightDetails(rawDetails: string): RDKitHighlightDetails | null {
  if (!rawDetails) return null

  try {
    const details = JSON.parse(rawDetails) as RDKitHighlightDetails
    const hasAtoms = Array.isArray(details.atoms) && details.atoms.length > 0
    const hasBonds = Array.isArray(details.bonds) && details.bonds.length > 0
    return hasAtoms || hasBonds ? details : null
  } catch {
    return null
  }
}

function createHighlightQueryMol(
  rdkit: RDKitModule,
  query: string,
  queryFormat?: StructureHighlightQueryFormat,
  matchMode?: StructureHighlightMatchMode,
): Mol | null {
  if (queryFormat === 'smarts') {
    const normalizedQuery = normalizeSmartsHighlightQuery(rdkit, query, matchMode)
    return rdkit.get_qmol?.(normalizedQuery) ?? rdkit.get_mol(normalizedQuery)
  }

  return rdkit.get_mol(query)
}

function normalizeWildcardSmarts(query: string): string {
  return query.replace(
    DUMMY_ATOM_SMARTS_PATTERN,
    (_match, atomMap: string | undefined) => `[*${atomMap ?? ''}]`,
  )
}

function createValidQueryMol(rdkit: RDKitModule, query: string): Mol | null {
  const mol = rdkit.get_qmol?.(query) ?? rdkit.get_mol(query)
  if (mol?.is_valid()) {
    return mol
  }
  mol?.delete?.()
  return null
}

function normalizeExactRGroupSmarts(rdkit: RDKitModule, wildcardQuery: string): string | null {
  let queryMol: Mol | null = null
  let normalizedMol: Mol | null = null
  try {
    queryMol = createValidQueryMol(rdkit, wildcardQuery)
    const normalizedSmiles = queryMol?.get_smiles?.()
    if (!queryMol || !normalizedSmiles) {
      return null
    }

    normalizedMol = rdkit.get_mol(normalizedSmiles)
    const normalizedSmarts = normalizedMol?.get_smarts?.()
    if (!normalizedMol?.is_valid() || !normalizedSmarts) {
      return null
    }
    return normalizeWildcardSmarts(normalizedSmarts)
  } catch {
    return null
  } finally {
    queryMol?.delete?.()
    normalizedMol?.delete?.()
  }
}

function normalizeSmartsHighlightQuery(
  rdkit: RDKitModule,
  query: string,
  matchMode?: StructureHighlightMatchMode,
): string {
  const wildcardQuery = normalizeWildcardSmarts(query)
  if (matchMode !== 'exact') {
    return wildcardQuery
  }
  return normalizeExactRGroupSmarts(rdkit, wildcardQuery) ?? wildcardQuery
}

function getHighlightDetails(
  rdkit: RDKitModule,
  mol: Mol,
  highlightQuery?: string | null,
  highlightQueryFormat?: StructureHighlightQueryFormat,
  highlightMatchMode?: StructureHighlightMatchMode,
): RDKitHighlightDetails | null {
  const query = highlightQuery?.trim()
  if (!query || !mol.get_substruct_match) return null
  let queryMol: Mol | null = null
  try {
    queryMol = createHighlightQueryMol(rdkit, query, highlightQueryFormat, highlightMatchMode)
    if (!queryMol?.is_valid()) {
      return null
    }

    return parseRDKitHighlightDetails(mol.get_substruct_match(queryMol))
  } catch {
    return null
  } finally {
    queryMol?.delete?.()
  }
}

function createRDKitRenderOptions(
  width: number,
  height: number,
  highlightDetails: RDKitHighlightDetails | null,
) {
  const baseOptions = {
    width,
    height,
    bondLineWidth: 1.5,
    addStereoAnnotation: false,
  }

  if (!highlightDetails) {
    return baseOptions
  }

  return {
    ...highlightDetails,
    ...baseOptions,
    highlightColour: [1, 0.68, 0.18],
    highlightBondWidthMultiplier: 18,
    highlightRadius: 0.35,
  }
}

// 仅在 Worker 不可用时作为主线程回退渲染。
function renderMoleculeSvgWithRDKit(args: {
  rdkit: RDKitModule
  smiles: string
  width: number
  height: number
  inlineZoom: boolean
  highlightQuery?: string | null
  highlightQueryFormat?: StructureHighlightQueryFormat
  highlightMatchMode?: StructureHighlightMatchMode
}): MoleculeWorkerRenderResult {
  const {
    rdkit,
    smiles,
    width,
    height,
    inlineZoom,
    highlightQuery,
    highlightQueryFormat,
    highlightMatchMode,
  } = args
  let mol: Mol | null = null
  try {
    mol = rdkit.get_mol(smiles)
    if (!mol?.is_valid()) {
      throw new Error('无效的分子结构')
    }

    const highlightDetails = getHighlightDetails(
      rdkit,
      mol,
      highlightQuery,
      highlightQueryFormat,
      highlightMatchMode,
    )
    const zoomSvg = mol.get_svg_with_highlights(
      JSON.stringify(createRDKitRenderOptions(-1, -1, highlightDetails)),
    )
    const zoomNaturalSize = extractNaturalSize(zoomSvg)
    if (inlineZoom) {
      return { svg: zoomSvg, zoomSvg, svgNaturalSize: zoomNaturalSize, zoomNaturalSize }
    }
    const svg = mol.get_svg_with_highlights(
      JSON.stringify(createRDKitRenderOptions(width, height, highlightDetails)),
    )
    return { svg, zoomSvg, svgNaturalSize: extractNaturalSize(svg), zoomNaturalSize }
  } finally {
    mol?.delete?.()
  }
}

async function renderAndCacheMoleculeSvg(args: {
  cacheKey: string
  smiles: string
  width: number
  height: number
  inlineZoom: boolean
  highlightQuery?: string | null
  highlightQueryFormat?: StructureHighlightQueryFormat
  highlightMatchMode?: StructureHighlightMatchMode
}): Promise<MoleculeSvgCacheValue> {
  const existing = inFlightSvgRenders.get(args.cacheKey)
  if (existing) return existing

  const task = (async () => {
    const workerResult = await renderMoleculeSvgInWorker({
      smiles: args.smiles,
      width: args.width,
      height: args.height,
      includeBase: !args.inlineZoom,
      includeZoom: true,
      highlightQuery: args.highlightQuery,
      highlightQueryFormat: args.highlightQueryFormat,
      highlightMatchMode: args.highlightMatchMode,
    })
    let rawResult = workerResult
    if (!rawResult) {
      const rdkit = await loadRDKitModule()
      rawResult = await enqueueMainThreadRender(() =>
        renderMoleculeSvgWithRDKit({
          rdkit,
          smiles: args.smiles,
          width: args.width,
          height: args.height,
          inlineZoom: args.inlineZoom,
          highlightQuery: args.highlightQuery,
          highlightQueryFormat: args.highlightQueryFormat,
          highlightMatchMode: args.highlightMatchMode,
        }),
      )
    }
    const encoded = encodeRenderedResult(rawResult)
    writeCachedSvgState(args.cacheKey, encoded)
    return encoded
  })().finally(() => {
    inFlightSvgRenders.delete(args.cacheKey)
  })

  inFlightSvgRenders.set(args.cacheKey, task)
  return task
}

function getInitialSourceState(
  casNumber: string,
  smilesOverride?: string | null,
): { smiles: string; loadingState: LoadingState; error: string } {
  const normalizedSmilesOverride = smilesOverride?.trim()
  if (normalizedSmilesOverride) {
    return { smiles: normalizedSmilesOverride, loadingState: 'loading', error: '' }
  }
  if (!casNumber) {
    return { smiles: '', loadingState: 'idle', error: '' }
  }
  if (isSpecialCasValue(casNumber)) {
    return { smiles: '', loadingState: 'error', error: '生物试剂不适用' }
  }
  const cachedSmiles = getCachedSmiles(casNumber)
  if (cachedSmiles) {
    return { smiles: cachedSmiles, loadingState: 'loading', error: '' }
  }
  return { smiles: '', loadingState: 'loading', error: '' }
}

// 基于 CAS 查询 SMILES，并同步维护加载态、错误态与渲染前置数据。
function useMoleculeSourceState(casNumber: string, smilesOverride?: string | null) {
  const [smiles, setSmiles] = useState(() => getInitialSourceState(casNumber, smilesOverride).smiles)
  const [loadingState, setLoadingState] = useState<LoadingState>(
    () => getInitialSourceState(casNumber, smilesOverride).loadingState,
  )
  const [error, setError] = useState(() => getInitialSourceState(casNumber, smilesOverride).error)

  useEffect(() => {
    const normalizedSmilesOverride = smilesOverride?.trim()
    if (normalizedSmilesOverride) {
      let cancelled = false
      queueMicrotask(() => {
        if (cancelled) return
        setError('')
        setSmiles(normalizedSmilesOverride)
        setLoadingState('loading')
      })
      return () => {
        cancelled = true
      }
    }

    if (!casNumber) return

    let cancelled = false

    const applySpecialCasState = () => {
      setSmiles('')
      setError('生物试剂不适用')
      setLoadingState('error')
    }

    const fetchSmiles = async () => {
      if (isSpecialCasValue(casNumber)) {
        if (!cancelled) {
          applySpecialCasState()
        }
        return
      }

      const cachedSmiles = getCachedSmiles(casNumber)
      if (cachedSmiles) {
        if (!cancelled) {
          setError('')
          setSmiles(cachedSmiles)
        }
        return
      }

      setError('')
      setSmiles('')
      setLoadingState('loading')
      try {
        const fetchedSmiles = await querySmiles(casNumber)
        if (cancelled) return

        if (!fetchedSmiles) {
          setError('未找到对应的化合物')
          setLoadingState('error')
          return
        }

        setSmiles(fetchedSmiles)
      } catch {
        if (cancelled) return
        setError('未找到对应的化合物')
        setLoadingState('error')
      }
    }

    void fetchSmiles()
    return () => {
      cancelled = true
    }
  }, [casNumber, smilesOverride])

  return { smiles, loadingState, setLoadingState, error, setError }
}

const EMPTY_SVG_STATE: MoleculeSvgState = {
  svgDataUri: '',
  zoomSvgDataUri: '',
  svgNaturalSize: { w: 0, h: 0 },
  zoomNaturalSize: { w: 0, h: 0 },
  canZoom: false,
}

// 根据 SMILES 渲染 SVG 并结合缓存/并发去重回填视图数据。
function useMoleculeSvgState(args: {
  smiles: string
  width: number
  height: number
  inlineZoom: boolean
  highlightQuery?: string | null
  highlightQueryFormat?: StructureHighlightQueryFormat
  highlightMatchMode?: StructureHighlightMatchMode
  setLoadingState: (state: LoadingState) => void
  setError: (value: string) => void
}) {
  const {
    smiles,
    width,
    height,
    inlineZoom,
    highlightQuery,
    highlightQueryFormat,
    highlightMatchMode,
    setLoadingState,
    setError,
  } = args
  const cacheKey = smiles
    ? createCacheKey({
        smiles,
        width,
        height,
        inlineZoom,
        highlightQuery,
        highlightQueryFormat,
        highlightMatchMode,
      })
    : ''
  const [svgState, setSvgState] = useState<MoleculeSvgState>(() =>
    cacheKey ? readCachedSvgState(cacheKey, width, height) ?? EMPTY_SVG_STATE : EMPTY_SVG_STATE,
  )

  useEffect(() => {
    if (!smiles || !cacheKey) return

    let isActive = true
    setError('')

    const renderMolecule = async () => {
      try {
        const cachedState = readCachedSvgState(cacheKey, width, height)
        if (cachedState) {
          if (!isActive) return
          setSvgState(cachedState)
          setLoadingState('ready')
          return
        }

        const encoded = await renderAndCacheMoleculeSvg({
          cacheKey,
          smiles,
          width,
          height,
          inlineZoom,
          highlightQuery,
          highlightQueryFormat,
          highlightMatchMode,
        })
        if (!isActive) return
        setSvgState(toMoleculeSvgState(encoded, width, height))
        setLoadingState('ready')
      } catch (err) {
        if (!isActive) return
        setError(err instanceof Error ? err.message : '结构式渲染失败')
        setLoadingState('error')
      }
    }

    void renderMolecule()
    return () => {
      isActive = false
    }
  }, [
    cacheKey,
    smiles,
    width,
    height,
    inlineZoom,
    highlightQuery,
    highlightQueryFormat,
    highlightMatchMode,
    setLoadingState,
    setError,
  ])

  if (!smiles) {
    // CAS 切换后先清空旧图，避免下一次查询完成前短暂闪出上一条结构。
    return EMPTY_SVG_STATE
  }

  if (!svgState.svgDataUri && cacheKey) {
    return readCachedSvgState(cacheKey, width, height) ?? EMPTY_SVG_STATE
  }

  return svgState
}

// 统一管理悬浮放大层交互，保持主组件只关心渲染组合。
function useMoleculeZoom(canZoom: boolean) {
  const [isOpen, setIsOpen] = useState(false)
  const { refs, floatingStyles, context } = useFloating({
    open: isOpen && canZoom,
    onOpenChange: setIsOpen,
    placement: 'bottom-start',
    strategy: 'fixed',
    middleware: [
      offset(({ rects }) => ({
        mainAxis: -rects.reference.height,
        crossAxis: 0,
      })),
      flip({
        padding: 16,
        fallbackPlacements: ['top-start'],
      }),
      shift({
        padding: 16,
        mainAxis: false,
        crossAxis: true,
      }),
      size({
        padding: 16,
        apply({ availableWidth, elements }) {
          Object.assign(elements.floating.style, {
            maxWidth: `${availableWidth}px`,
            maxHeight: 'calc(100vh - 32px)',
          })
        },
      }),
    ],
    whileElementsMounted: autoUpdate,
  })

  const hover = useHover(context, {
    delay: { open: 50, close: 0 },
    enabled: canZoom,
  })
  const { getReferenceProps, getFloatingProps } = useInteractions([hover])
  const { isMounted, styles: transitionStyles } = useTransitionStyles(context, moleculeTransition)

  return {
    refs,
    floatingStyles,
    getReferenceProps,
    getFloatingProps,
    isMounted,
    isOpen: isOpen && canZoom,
    transitionStyles,
  }
}

// 根据深浅色强制策略生成结构图滤镜 class，避免 JSX 内多层条件。
function getFilterClass(isDark: boolean | undefined): string {
  if (isDark === true) return '[filter:invert(0.93)_hue-rotate(180deg)]'
  if (isDark === false) return ''
  return 'dark:[filter:invert(0.93)_hue-rotate(180deg)]'
}

function getBaseSurfaceClass(isDark: boolean | undefined): string {
  const darkClass = isDark === true ? 'bg-[#121212]' : ''
  return `flex items-center justify-center rounded-md bg-white dark:bg-[#121212] ${darkClass}`
}

// 渲染加载占位，复用统一背景和尺寸布局。
function MoleculeLoadingView(props: {
  width: number
  height: number
  isDark?: boolean
  quiet?: boolean
}) {
  const { width, height, isDark, quiet } = props
  if (quiet) {
    return <div className={getBaseSurfaceClass(isDark)} style={{ width, height }} />
  }

  return (
    <div className={getBaseSurfaceClass(isDark)} style={{ width, height }}>
      <div className="flex items-center gap-2 text-muted-foreground text-sm">
        <div className="w-4 h-4 border-2 border-blue-500/30 border-t-blue-500 rounded-full animate-spin" />
        <span>加载中...</span>
      </div>
    </div>
  )
}

// 渲染错误占位，集中处理失败文案的展示容器。
function MoleculeErrorView(props: {
  width: number
  height: number
  isDark?: boolean
  error: string
}) {
  const { width, height, isDark, error } = props
  return (
    <div className={getBaseSurfaceClass(isDark)} style={{ width, height }}>
      <span className="text-gray-500 text-sm">{error}</span>
    </div>
  )
}

// 渲染可点击的结构图主体，并绑定提示与悬浮交互。
function MoleculePreview(props: {
  width: number
  height: number
  svgDataUri: string
  naturalSize: NaturalSize
  filterClass: string
  canZoom: boolean
  casNumber: string
  setReference: (node: HTMLElement | null) => void
  referenceProps: HTMLAttributes<HTMLDivElement>
  tooltipSideOffset?: number
  animateInline?: boolean
  enlarged?: boolean
}) {
  const {
    width,
    height,
    svgDataUri,
    naturalSize,
    filterClass,
    canZoom,
    casNumber,
    setReference,
    referenceProps,
    tooltipSideOffset,
    animateInline,
    enlarged,
  } = props
  const imageScale = Math.min(
    1,
    Math.max(0, width - 16) / Math.max(1, naturalSize.w),
    Math.max(0, height - 16) / Math.max(1, naturalSize.h),
  )

  // 打开 ChemicalBook 详情页，保持原有点击行为不变。
  const handleClick = () => {
    if (casNumber) {
      window.open(
        `https://www.chemicalbook.com/CAS_${casNumber}.htm`,
        '_blank',
        'noopener,noreferrer',
      )
    }
  }

  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <div
          ref={setReference}
          {...referenceProps}
          onClick={handleClick}
          className={`relative flex items-center justify-center p-2 rounded-md overflow-hidden bg-white ${filterClass} ${canZoom ? 'cursor-zoom-in' : 'cursor-pointer'}`}
          style={{ width, height, transition: animateInline ? INLINE_IMAGE_TRANSITION : undefined }}
        >
          {animateInline ? (
            <img
              src={svgDataUri}
              alt="分子结构"
              className={`block shrink-0 object-contain${enlarged ? ' molecule-inline-zoom-in' : ''}`}
              style={{
                width: naturalSize.w * imageScale,
                height: naturalSize.h * imageScale,
                transition: INLINE_IMAGE_TRANSITION,
              }}
              draggable={false}
            />
          ) : (
            <img src={svgDataUri} alt="分子结构" className="max-w-full max-h-full" draggable={false} />
          )}
        </div>
      </TooltipTrigger>
      <TooltipContent side="left" sideOffset={tooltipSideOffset}>点击查看详情</TooltipContent>
    </Tooltip>
  )
}

// 渲染悬浮放大层，复用浮层定位样式并保持原过渡效果。
function MoleculeZoomPortal(props: {
  shouldRender: boolean
  setFloating: (node: HTMLElement | null) => void
  floatingProps: HTMLAttributes<HTMLDivElement>
  floatingStyles: CSSProperties
  transitionStyles: CSSProperties
  width: number
  height: number
  zoomSvgDataUri: string
  filterClass: string
  isDark?: boolean
}) {
  const {
    shouldRender,
    setFloating,
    floatingProps,
    floatingStyles,
    transitionStyles,
    width,
    height,
    zoomSvgDataUri,
    filterClass,
    isDark,
  } = props

  if (!shouldRender) return null

  const forceDarkClass =
    isDark === true
      ? 'bg-[#121212]! shadow-[0_10px_40px_rgba(0,0,0,0.6)]!'
      : ''
  const forceLightClass =
    isDark === false
      ? 'bg-white! shadow-[0_8px_30px_rgb(0,0,0,0.08)]!'
      : ''

  return createPortal(
    <div
      ref={setFloating}
      {...floatingProps}
      className="pointer-events-none z-9999"
      style={{
        ...floatingStyles,
        width: 'max-content',
        height: 'max-content',
        willChange: 'transform',
      }}
    >
      <MoleculeSurface
        className={`
          flex items-center justify-center p-4
          ${forceDarkClass}
          ${forceLightClass}
        `}
        style={{
          ...transitionStyles,
          transformOrigin: 'top left',
          minWidth: width,
          minHeight: height,
          maxWidth: '100%',
          maxHeight: '100%',
          overflow: 'hidden',
          willChange: 'transform, opacity',
        }}
      >
        <div className={`w-full h-full flex items-center justify-center [&>svg]:max-w-full! [&>svg]:h-auto! ${filterClass}`}>
          <img
            src={zoomSvgDataUri}
            alt="分子结构放大图"
            className="max-w-full h-auto"
            draggable={false}
          />
        </div>
      </MoleculeSurface>
    </div>,
    document.body,
  )
}

function getInlinePreview(
  inlineZoom: boolean,
  enlarged: boolean,
  preview: {
    width: number
    height: number
    svgState: MoleculeSvgState
  },
) {
  const { svgState } = preview
  if (inlineZoom && enlarged) {
    const naturalSize = svgState.zoomNaturalSize
    const width = Math.max(preview.width, naturalSize.w + 16)
    const height = Math.max(preview.height, naturalSize.h + 16)
    const scale = Math.max(
      0,
      Math.min(1, (window.innerWidth - 40) / width, (window.innerHeight - 40) / height),
    )
    return {
      width: width * scale,
      height: height * scale,
      svgDataUri: svgState.zoomSvgDataUri,
      naturalSize,
    }
  }
  return {
    width: preview.width,
    height: preview.height,
    svgDataUri: inlineZoom ? svgState.zoomSvgDataUri : svgState.svgDataUri,
    naturalSize: inlineZoom ? svgState.zoomNaturalSize : svgState.svgNaturalSize,
  }
}

// 仅在桌面端渲染 CAS 对应分子结构，并在可放大时提供悬浮放大预览。
function DesktopMoleculeStructure({
  casNumber,
  width = 300,
  height = 200,
  isDark,
  smiles: smilesOverride,
  highlightQuery,
  highlightQueryFormat,
  highlightMatchMode,
  inlineZoom = false,
  tooltipSideOffset,
}: Readonly<MoleculeStructureProps>) {
  const { smiles, loadingState, setLoadingState, error, setError } =
    useMoleculeSourceState(casNumber, smilesOverride)
  const svgState = useMoleculeSvgState({
    smiles,
    width,
    height,
    inlineZoom,
    highlightQuery,
    highlightQueryFormat,
    highlightMatchMode,
    setLoadingState,
    setError,
  })
  const zoom = useMoleculeZoom(svgState.canZoom)
  const filterClass = getFilterClass(isDark)
  const preview = getInlinePreview(inlineZoom, zoom.isOpen, { width, height, svgState })

  if (!casNumber) return null
  if (error || loadingState === 'error') {
    return (
      <MoleculeErrorView
        width={width}
        height={height}
        isDark={isDark}
        error={error}
      />
    )
  }
  if (!svgState.svgDataUri) {
    return (
      <MoleculeLoadingView
        width={width}
        height={height}
        isDark={isDark}
        quiet={Boolean(smilesOverride)}
      />
    )
  }

  return (
    <>
      <MoleculePreview
        width={preview.width}
        height={preview.height}
        svgDataUri={preview.svgDataUri}
        naturalSize={preview.naturalSize}
        filterClass={filterClass}
        canZoom={svgState.canZoom}
        casNumber={casNumber}
        setReference={zoom.refs.setReference}
        referenceProps={zoom.getReferenceProps()}
        tooltipSideOffset={tooltipSideOffset}
        animateInline={inlineZoom}
        enlarged={zoom.isOpen}
      />
      <MoleculeZoomPortal
        shouldRender={!inlineZoom && zoom.isMounted && svgState.canZoom}
        setFloating={zoom.refs.setFloating}
        floatingProps={zoom.getFloatingProps()}
        floatingStyles={zoom.floatingStyles}
        transitionStyles={zoom.transitionStyles}
        width={width}
        height={height}
        zoomSvgDataUri={svgState.zoomSvgDataUri}
        filterClass={filterClass}
        isDark={isDark}
      />
    </>
  )
}

export function MoleculeStructure(props: Readonly<MoleculeStructureProps>) {
  const isMobile = useIsMobile()
  if (isMobile) return null

  return <DesktopMoleculeStructure {...props} />
}

export default MoleculeStructure
