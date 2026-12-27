/** DataTable 表体组件。 */
import React, { memo, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { flexRender } from '@tanstack/react-table'
import type { Row, Cell } from '@tanstack/react-table'
import type { Virtualizer } from '@tanstack/react-virtual'
import { Loader2 } from 'lucide-react'
import { cn } from '@/lib/utils'

const EXPANDED_ROW_TRANSITION_MS = 150
const EXPANDED_ROW_UNMOUNT_FALLBACK_MS = EXPANDED_ROW_TRANSITION_MS + 50

function snapExpandedRow(el: HTMLDivElement, gridTemplateRows: string, opacity: string) {
  el.style.transition = 'none'
  el.style.gridTemplateRows = gridTemplateRows
  el.style.opacity = opacity
  el.getBoundingClientRect()
  el.style.transition = ''
}

function AnimatedExpandedRow<TData>({
  isExpanded,
  rowId,
  original,
  renderExpandedRow,
}: Readonly<{
  isExpanded: boolean
  rowId: string
  original: TData
  renderExpandedRow: (row: TData) => React.ReactNode
}>) {
  const [snapshot, setSnapshot] = useState<{
    rowId: string
    original: TData
    renderExpandedRow: (row: TData) => React.ReactNode
  } | null>(() => (isExpanded ? { rowId, original, renderExpandedRow } : null))
  const containerRef = useRef<HTMLDivElement | null>(null)
  const prevExpandedRef = useRef(isExpanded)
  const isCollapsingRef = useRef(false)

  useEffect(() => {
    if (!isExpanded) return undefined
    const frame = window.requestAnimationFrame(() => {
      setSnapshot({ rowId, original, renderExpandedRow })
    })
    return () => window.cancelAnimationFrame(frame)
  }, [isExpanded, rowId, original, renderExpandedRow])

  useLayoutEffect(() => {
    const el = containerRef.current
    const wasExpanded = prevExpandedRef.current
    prevExpandedRef.current = isExpanded
    if (!el) {
      isCollapsingRef.current = false
      return undefined
    }
    if (isExpanded) {
      if (wasExpanded) {
        snapExpandedRow(el, '1fr', '1')
        isCollapsingRef.current = false
        return undefined
      }
      if (!isCollapsingRef.current) {
        snapExpandedRow(el, '0fr', '0')
      }
      isCollapsingRef.current = false
      el.style.gridTemplateRows = '1fr'
      el.style.opacity = '1'
      return undefined
    }
    isCollapsingRef.current = true
    el.style.gridTemplateRows = '0fr'
    el.style.opacity = '0'
    const timer = window.setTimeout(() => {
      isCollapsingRef.current = false
      setSnapshot(null)
    }, EXPANDED_ROW_UNMOUNT_FALLBACK_MS)
    return () => window.clearTimeout(timer)
  }, [isExpanded, rowId])

  const isStaleRecycledSnapshot = !isExpanded && snapshot !== null && snapshot.rowId !== rowId
  let activeSnapshot = isStaleRecycledSnapshot ? null : snapshot
  if (isExpanded) {
    activeSnapshot = { rowId, original, renderExpandedRow }
  }
  if (!activeSnapshot) return null

  return (
    <div
      ref={containerRef}
      className="grid bg-muted/30 border-b dark:bg-input/30 border-border transition-[grid-template-rows,opacity] duration-150 ease-[cubic-bezier(0,0,0.2,1)]"
      onTransitionEnd={(event) => {
        if (
          event.target === event.currentTarget &&
          event.propertyName === 'grid-template-rows' &&
          !isExpanded
        ) {
          isCollapsingRef.current = false
          setSnapshot(null)
        }
      }}
    >
      <div className="overflow-hidden min-h-0">
        <MemoizedExpandedRow
          key={activeSnapshot.rowId}
          original={activeSnapshot.original}
          renderExpandedRow={activeSnapshot.renderExpandedRow}
        />
      </div>
    </div>
  )
}

// ============================================================================
// InnerRow 及相关子组件
// ============================================================================

interface MemoizedExpandedRowProps<TData> {
  original: TData
  renderExpandedRow: (row: TData) => React.ReactNode
}

// 包装展开内容，避免同一行的展开区在原始数据未变化时重复渲染。
const MemoizedExpandedRow = memo(
  // 仅在展开行原始数据变化时重新渲染展开内容。
  <TData,>({ original, renderExpandedRow }: MemoizedExpandedRowProps<TData>) => {
    return <>{renderExpandedRow(original)}</>
  },
  (prevProps, nextProps) =>
    prevProps.original === nextProps.original &&
    prevProps.renderExpandedRow === nextProps.renderExpandedRow
) as <TData>(props: MemoizedExpandedRowProps<TData>) => React.JSX.Element

// 渲染单行数据及其展开区，并处理强调标记和点击展开逻辑。
function InnerRowComponent<TData>({
  row,
  isExpanded,
  renderExpandedRow,
  disableExpandedRowAnimation,
  noteField,
  onRowClick,
}: Readonly<{
  row: Row<TData>
  isExpanded: boolean
  renderExpandedRow?: (row: TData) => React.ReactNode
  disableExpandedRowAnimation?: boolean
  noteField?: string
  onRowClick?: (e: React.MouseEvent<HTMLDivElement>, row: Row<TData>) => void
}>) {
  const original = row.original
  const pointerStart = useRef<{ x: number; y: number } | null>(null)

  const noteValue = noteField
    ? ((original as Record<string, unknown>)?.[noteField] as string | undefined)
    : undefined
  const hasNote = Boolean(noteValue)
  const isHighlighted = noteValue?.startsWith('[强调]') || false

  // 点击行时优先走外部点击处理，缺省时使用默认展开切换。
  const handleToggle = useCallback(
    (e: React.MouseEvent<HTMLDivElement>) => {
      const start = pointerStart.current
      pointerStart.current = null
      if (e.detail > 0 && start && Math.hypot(e.clientX - start.x, e.clientY - start.y) > 3) {
        const selection = e.currentTarget.ownerDocument.getSelection()
        // Only suppress the click that finishes a text-selection drag in this row.
        if (selection && !selection.isCollapsed && selection.rangeCount
          && selection.getRangeAt(0).intersectsNode(e.currentTarget)) return
      }
      if (onRowClick) {
        onRowClick(e, row)
      } else if (renderExpandedRow && row.getCanExpand()) {
        row.toggleExpanded()
      }
    },
    [onRowClick, renderExpandedRow, row]
  )

  let expandedSection: React.ReactNode = null
  if (renderExpandedRow) {
    if (disableExpandedRowAnimation) {
      if (isExpanded) {
        expandedSection = (
          <div className="bg-muted/30 border-b dark:bg-input/30 border-border">
            <MemoizedExpandedRow
              key={row.id}
              original={original}
              renderExpandedRow={renderExpandedRow}
            />
          </div>
        )
      }
    } else {
      expandedSection = (
        <AnimatedExpandedRow
          isExpanded={isExpanded}
          rowId={row.id}
          original={original}
          renderExpandedRow={renderExpandedRow}
        />
      )
    }
  }

  return (
    <div className="w-full">
      <div
        className={cn(
          'flex w-full transition-colors items-center border-b hover:bg-accent dark:hover:bg-input',
          renderExpandedRow && 'cursor-pointer',
          isExpanded ? 'border-transparent' : 'border-border'
        )}
        onPointerDownCapture={(e) => {
          pointerStart.current = e.button === 0 ? { x: e.clientX, y: e.clientY } : null
        }}
        onPointerCancelCapture={() => { pointerStart.current = null }}
        onClick={handleToggle}
      >
        {row.getVisibleCells().map((cell: Cell<TData, unknown>, index: number) => {
          const isFirstCol = index === 0
          const showAccentLine = isFirstCol && hasNote && !isExpanded

          return (
            <div
              key={cell.id}
              className={cn(
                'p-3 text-base break-all flex items-center relative transition-colors',
                isFirstCol && 'border-l-4 border-transparent'
              )}
              style={{
                flex: `var(--col-${cell.column.id}-flex)`,
                minWidth: `var(--col-${cell.column.id}-min)`,
                display: `var(--col-${cell.column.id}-display)`,
              }}
            >
              {isFirstCol && (
                <div
                  className={cn(
                    'absolute -left-1 top-1/2 -translate-y-1/2 w-1 h-[75%] rounded-r-[2px]',
                    isHighlighted ? 'bg-amber-400 dark:bg-amber-600' : 'bg-slate-300 dark:bg-slate-500',
                    'transition-all duration-300 ease-in-out origin-center',
                    showAccentLine ? 'opacity-100 scale-y-100' : 'opacity-0 scale-y-0'
                  )}
                />
              )}
              {flexRender(cell.column.columnDef.cell, cell.getContext())}
            </div>
          )
        })}
      </div>

      {expandedSection}
    </div>
  )
}

// 记忆化行组件，减少表格滚动和展开时的重复渲染。
const InnerRow = memo(InnerRowComponent, (prevProps, nextProps) => {
  return (
    prevProps.row.id === nextProps.row.id &&
    prevProps.row.original === nextProps.row.original &&
    prevProps.isExpanded === nextProps.isExpanded &&
    prevProps.renderExpandedRow === nextProps.renderExpandedRow &&
    prevProps.disableExpandedRowAnimation === nextProps.disableExpandedRowAnimation &&
    prevProps.noteField === nextProps.noteField &&
    prevProps.onRowClick === nextProps.onRowClick
  )
}) as typeof InnerRowComponent

// ============================================================================
// DataTableBody 主组件
// ============================================================================

interface DataTableBodyProps<TData> {
  rows: Row<TData>[]
  renderExpandedRow?: (row: TData) => React.ReactNode
  disableExpandedRowAnimation?: boolean
  noteField?: string
  shouldUseVirtualization: boolean
  rowVirtualizer: Virtualizer<HTMLDivElement, Element>
  minTableWidth: number
  handleRowClick: (e: React.MouseEvent<HTMLDivElement>, row: Row<TData>) => void
  // 加载更多 & 空状态
  isFetchingNextPage?: boolean
  hasNextPage?: boolean
  total?: number
  searchKeyword?: string
  endMessage?: string
}

// 解析表格底部提示文案，避免在已有结果时误显示空状态。
function getFooterMessage(
  rowCount: number,
  total?: number,
  searchKeyword?: string,
  endMessage?: string
): string | null {
  if (rowCount === 0) {
    if (searchKeyword) {
      return `未找到匹配"${searchKeyword}"的记录`
    }

    return '暂无数据'
  }

  if (endMessage) {
    return endMessage
  }

  if (total !== undefined && total > 0) {
    return `已加载全部 ${rowCount} 条记录`
  }

  return null
}

// 在虚拟化和普通渲染之间切换，并负责空态与分页加载态展示。
export function DataTableBody<TData>({
  rows,
  renderExpandedRow,
  disableExpandedRowAnimation,
  noteField,
  shouldUseVirtualization,
  rowVirtualizer,
  minTableWidth,
  handleRowClick,
  isFetchingNextPage,
  hasNextPage,
  total,
  searchKeyword,
  endMessage,
}: Readonly<DataTableBodyProps<TData>>) {
  const footerMessage = getFooterMessage(rows.length, total, searchKeyword, endMessage)

  return (
    <>
      <div
        style={{
          height: shouldUseVirtualization ? `${rowVirtualizer.getTotalSize()}px` : 'auto',
          width: '100%',
          minWidth: `${minTableWidth}px`,
          position: shouldUseVirtualization ? 'relative' : 'static',
        }}
      >
        {shouldUseVirtualization ? (
          rowVirtualizer.getVirtualItems().map((virtualRow) => {
            const row = rows[virtualRow.index]

            return (
              <div
                key={virtualRow.key}
                className="absolute top-0 left-0 w-full"
                style={{
                  transform: `translateY(${Math.round(virtualRow.start)}px)`,
                }}
              >
                <div
                  ref={rowVirtualizer.measureElement}
                  data-index={virtualRow.index}
                  style={{ contain: 'layout paint' }}
                >
                  <InnerRow
                    row={row}
                    isExpanded={row.getIsExpanded()}
                    renderExpandedRow={renderExpandedRow}
                    disableExpandedRowAnimation={disableExpandedRowAnimation}
                    noteField={noteField}
                    onRowClick={handleRowClick}
                  />
                </div>
              </div>
            )
          })
        ) : (
          rows.map((row, index) => (
            // 外层表示稳定的视觉槽位，让 hover 过渡留在鼠标位置；单元格和展开内容仍按 row.id 重建。
            <div key={`row-slot-${index}`} className="w-full">
              <InnerRow
                row={row}
                isExpanded={row.getIsExpanded()}
                renderExpandedRow={renderExpandedRow}
                disableExpandedRowAnimation={disableExpandedRowAnimation}
                noteField={noteField}
                onRowClick={handleRowClick}
              />
            </div>
          ))
        )}
      </div>

      {isFetchingNextPage && (
        <div className="flex items-center justify-center pt-4 text-muted-foreground">
          <Loader2 className="w-5 h-5 animate-spin mr-2" />
          <span>加载更多...</span>
        </div>
      )}

      {!hasNextPage && !isFetchingNextPage && footerMessage && (
        <div className="text-center pt-4 text-muted-foreground text-base">
          {footerMessage}
        </div>
      )}
    </>
  )
}
