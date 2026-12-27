export const loadMoleculeStructure = () =>
  import('@/components/ui/MoleculeStructure').then((m) => ({ default: m.MoleculeStructure }))

export function preloadMoleculeStructure(): void {
  loadMoleculeStructure().catch(() => undefined)
}
