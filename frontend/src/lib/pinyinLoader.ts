type PinyinModule = typeof import('pinyin-pro')
type PinyinFn = PinyinModule['pinyin']

let cachedPinyinFn: PinyinFn | null = null
let loadPromise: Promise<PinyinFn> | null = null
const listeners = new Set<() => void>()

export function getPinyinFnSync(): PinyinFn | null {
  return cachedPinyinFn
}

export function loadPinyinModule(): Promise<PinyinFn> {
  if (cachedPinyinFn) {
    return Promise.resolve(cachedPinyinFn)
  }
  loadPromise ??= import('pinyin-pro').then((mod) => {
    cachedPinyinFn = mod.pinyin
    for (const listener of listeners) {
      listener()
    }
    listeners.clear()
    return cachedPinyinFn
  }).catch((error) => {
    loadPromise = null
    throw error
  })
  return loadPromise
}

export function subscribePinyinReady(listener: () => void): () => void {
  if (cachedPinyinFn) {
    let cancelled = false
    queueMicrotask(() => {
      if (!cancelled) listener()
    })
    return () => {
      cancelled = true
    }
  }
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}
