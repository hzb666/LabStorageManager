import { lazy, Suspense, type ComponentProps } from 'react'
import { useIsMobile } from '@/hooks/useMobile'
import { loadMoleculeStructure } from '@/lib/moleculePreload'

const LazyMolecule = lazy(loadMoleculeStructure)

/** 按需加载分子结构组件，占位保持相同宽高与底色避免展开行抖动和闪烁。 */
export function LazyMoleculeStructure(props: Readonly<ComponentProps<typeof LazyMolecule>>) {
  const isMobile = useIsMobile()
  if (isMobile) return null
  const width = props.width ?? 300
  const height = props.height ?? 200
  const fallbackClassName = props.isDark === true
    ? 'flex items-center justify-center rounded-md bg-[#121212]'
    : 'flex items-center justify-center rounded-md bg-white dark:bg-[#121212]'
  return (
    <Suspense fallback={<div className={fallbackClassName} style={{ width, height }} />}>
      <LazyMolecule {...props} />
    </Suspense>
  )
}
