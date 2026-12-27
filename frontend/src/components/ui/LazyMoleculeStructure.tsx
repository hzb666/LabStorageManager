import { lazy, Suspense, type ComponentProps } from 'react'
import { loadMoleculeStructure } from '@/lib/moleculePreload'

const LazyMolecule = lazy(loadMoleculeStructure)

/** 按需加载分子结构组件，占位保持相同宽高避免展开行抖动。 */
export function LazyMoleculeStructure(props: Readonly<ComponentProps<typeof LazyMolecule>>) {
  const width = props.width ?? 300
  const height = props.height ?? 200
  return (
    <Suspense fallback={<div style={{ width, height }} />}>
      <LazyMolecule {...props} />
    </Suspense>
  )
}
