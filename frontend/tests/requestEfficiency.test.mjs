import assert from 'node:assert/strict'
import { mkdtemp, readFile, readdir, rm, writeFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { InfiniteQueryObserver, QueryClient, QueryObserver } from '@tanstack/react-query'
import axios from 'axios'
import { build } from 'esbuild'
import { syncVersionedLibAssets } from '../scripts/lib-assets.mjs'

const require = createRequire(import.meta.url)
const directory = fileURLToPath(new URL('..', import.meta.url))
const { outputFiles } = await build({
  absWorkingDir: directory, tsconfig: 'tsconfig.app.json',
  stdin: {
    contents: `export * from '@/lib/dashboardRefresh'
      export { createDashboardSnapshotReader, dashboardSnapshotReader } from '@/lib/dashboardSnapshot'
      export { createListReader } from '@/lib/listSnapshot'
      export { openLogAccess, logUserKey, readAdminUserTotal, loadLogUser } from '@/lib/listMetadata'
      export { getReagentBrandOptionsQueryOptions } from '@/lib/reagentBrandOptions'
      export { useSSEStore } from '@/store/sseStore'
      export { createLogsAPI, searchCompletionAPI } from '@/api/client'
      export { buildLocalListData, dashboardTabKey } from '@/lib/dashboardUtils'
      export { preserveSearchInputSpacing } from '@/lib/searchMatchMode'
      export { probeSSESession } from '@/lib/sseSessionProbe'
      export { api, inventoryAPI, reagentOrderAPI, consumableOrderAPI, commonShelfAPI, chemicalNameMapAPI, createInventoryTimelineAPI } from '@/api/client'
      export { useAuthStore } from '@/store/useStore'`,
    resolveDir: directory, loader: 'ts',
  },
  bundle: true, write: false, platform: 'node', format: 'cjs', packages: 'external',
  define: { 'import.meta.env': JSON.stringify({ DEV: false }) },
})
const mod = { exports: {} }
new Function('require', 'module', 'exports', outputFiles[0].text)(require, mod, mod.exports)
const {
  createDashboardSnapshotReader, buildLocalListData, dashboardTabKey, refreshDashboardQueries, refreshDashboardData,
  preserveSearchInputSpacing,
  probeSSESession, api, inventoryAPI, reagentOrderAPI, consumableOrderAPI, commonShelfAPI,
  chemicalNameMapAPI, createInventoryTimelineAPI, useAuthStore,
} = mod.exports

const summary = ['dashboard', 'personal', 'summary', '1-user']
const tab = ['dashboard', 'consumables']
const write = { headers: { 'x-dashboard-change': 'one' } }
const tag = `W/"${'a'.repeat(64)}"`
function queries(t, retry = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry, retryDelay: 0, staleTime: Infinity } } })
  t.after(() => client.clear())
  function watch(key, queryFn, initialData = 0) {
    const observer = new QueryObserver(client, { queryKey: key, queryFn, initialData })
    t.after(observer.subscribe(() => {}))
    return observer
  }
  return { client, watch }
}

test('table queries preserve current ASCII-space intent after another filter changes', () => {
  assert.equal(preserveSearchInputSpacing('乙醇', '乙醇 '), '乙醇 ')
  assert.equal(preserveSearchInputSpacing('乙醇', '乙醇'), '乙醇')
  assert.equal(preserveSearchInputSpacing(undefined, '乙醇 '), undefined)
})

test('dashboard list query keys retain prefix invalidation but isolate users and modes', () => {
  for (const name of ['reagents', 'consumables', 'borrows', 'stockin']) {
    const user = { id: 1, role: 'user' }
    const key = dashboardTabKey(name, false, user)
    assert.deepEqual(key.slice(0, -1), dashboardTabKey(name, false))
    assert.notDeepEqual(key, dashboardTabKey(name, false, { ...user, id: 2 }))
    assert.notDeepEqual(key, dashboardTabKey(name, false, { ...user, role: 'admin' }))
    assert.notDeepEqual(key, dashboardTabKey(name, true, user))
  }
})

test('dashboard AND searches each original visible field before counting, sorting and paging', () => {
  const rows = [
    { id: 1, name: '无水乙醇', cas_number: '64-17-5', applicant_name: '张三', brand: '品牌甲' },
    { id: 2, name: '乙醇', cas_number: '64-17-5', applicant_name: '李四', brand: '品牌甲' },
    { id: 3, name: '甲醇', cas_number: '67-56-1', applicant_name: '张三', brand: '品牌乙' },
  ]
  const fields = ['name', 'cas_number', 'applicant_name', 'brand']
  const run = (search, params = {}) => buildLocalListData(rows, { search, ...params }, fields)
  assert.deepEqual(run('64-17-5  张三').data, [rows[0]])
  assert.deepEqual(run('张三 乙醇 品牌甲', { search_field: 'all' }).data, [rows[0]])
  assert.equal(run('无水 乙醇').total, 1)
  assert.equal(run('乙醇 张三', { search_field: 'name' }).total, 0)
  assert.equal(run('乙醇 张三', { match_mode: 'exact' }).total, 0)
  assert.equal(buildLocalListData(rows, { search: '乙醇 张三' }, ['name']).total, 0)
  assert.deepEqual(run('乙醇 品牌甲', { sort_by: 'id', sort_order: 'desc', skip: 1, limit: 1 }),
    { data: [rows[0]], total: 2 })
  for (const key of ['borrower_name', 'temporary_keeper_name', 'specification']) {
    const data = [{ name: '试剂', [key]: 'ABC' }]
    assert.equal(buildLocalListData(data, { search: '试剂 abc' }, ['name', key]).total, 1)
  }
  const duplicateCase = [{ id: 4, name: 'Merck', brand: '', cas_number: '' }]
  assert.equal(buildLocalListData(duplicateCase, { search: 'Merck merck' }, ['name']).total, 1)
  assert.equal(buildLocalListData(duplicateCase, { search: 'Merck Merck' }, ['name']).total, 0)
})

test('a single SSE or consecutive distinct writes during initial load are not lost', async t => {
  for (const ids of [['single'], ['first', 'second'], [undefined]]) {
    const { client } = queries(t)
    const initial = Promise.withResolvers()
    let calls = 0
    const observer = new QueryObserver(client, {
      queryKey: summary, queryFn: () => ++calls === 1 ? initial.promise : 2,
    })
    t.after(observer.subscribe(() => {}))
    const pending = ids.map(id => refreshDashboardQueries(client, summary, id))
    initial.resolve(1)
    await Promise.all(pending)
    assert.equal(calls, 2)
    assert.equal(client.getQueryData(summary), 2)
  }
})

for (const sseFirst of [false, true]) {
  test(`same committed change refreshes the active tab and counts once, SSE first: ${sseFirst}`, async t => {
    const { client, watch } = queries(t)
    let lists = 0, counts = 0, other = 0
    watch([...tab, {}, 'all'], async () => ++lists)
    watch(summary, async () => ++counts)
    watch(['dashboard', 'admin', 'summary'], async () => ++other)
    client.setQueryData(['dashboard', 'inactive'], 12)
    const notify = id => refreshDashboardQueries(client, summary, id)
    const sse = () => notify('one')
    const http = () => refreshDashboardData(client, notify, tab, write)
    await Promise.all(sseFirst ? [sse(), http()] : [http(), sse()])
    await sse()
    assert.deepEqual([lists, counts, other], [1, 1, 1])
    assert.equal(client.getQueryState(['dashboard', 'inactive']).isInvalidated, true)
    await notify('two')
    await refreshDashboardQueries(client, summary)
    assert.equal(counts, 3)
  })
}

test('a mutation refreshes the active dashboard tab after its old first load finishes', async t => {
  const { client } = queries(t)
  const initial = Promise.withResolvers()
  let calls = 0
  const observer = new QueryObserver(client, {
    queryKey: tab,
    queryFn: () => ++calls === 1 ? initial.promise : ['new'],
  })
  t.after(observer.subscribe(() => {}))
  const refresh = refreshDashboardData(client, () => {}, tab, write)
  initial.resolve(['old'])
  await refresh
  assert.equal(calls, 2)
  assert.deepEqual(client.getQueryData(tab), ['new'])
})

test('failed summary retries retain a follow-up check; real list failures still reject', async t => {
  const { client, watch } = queries(t, 1)
  let counts = 0, lists = 0, followup
  watch(summary, async () => {
    if (++counts < 3) throw new Error('temporary')
    return 9
  })
  watch([...tab, 'active'], async () => { lists++; throw new Error('list failed') })
  const notified = Promise.withResolvers()
  await assert.rejects(refreshDashboardData(client, id => {
    followup = refreshDashboardQueries(client, summary, id)
    notified.resolve()
  }, tab, write), /list failed/)
  await notified.promise
  await followup
  assert.equal(client.getQueryData(summary), 9)
  assert.deepEqual([lists, counts], [2, 3])
})

test('three concurrent notifications still allow recovery after two failed reads', async t => {
  const { client, watch } = queries(t)
  let calls = 0
  watch(summary, async () => {
    if (++calls < 3) throw new Error('temporary')
    return 11
  })
  await Promise.all(Array.from({ length: 3 }, () => refreshDashboardQueries(client, summary, 'one')))
  assert.equal(client.getQueryData(summary), 11)
  assert.equal(calls, 3)
})

test('an initial response started before the write cannot replace the follow-up read', async t => {
  const { client } = queries(t)
  const initial = Promise.withResolvers()
  let calls = 0, followup
  const observer = new QueryObserver(client, { queryKey: summary, queryFn: () => ++calls === 1 ? initial.promise : 2 })
  t.after(observer.subscribe(() => {}))
  const refresh = refreshDashboardData(client, id => { followup = refreshDashboardQueries(client, summary, id) })
  initial.resolve(1)
  await refresh
  await followup
  assert.equal(client.getQueryData(summary), 2)
})

test('an independent write during a refresh always gets a new read', async t => {
  const { client, watch } = queries(t)
  const first = Promise.withResolvers()
  let calls = 0
  watch(summary, () => ++calls === 1 ? first.promise : 2)
  const pending = refreshDashboardQueries(client, summary, 'first')
  await refreshDashboardQueries(client, summary, 'second')
  first.resolve(1)
  await pending
  assert.equal(client.getQueryData(summary), 2)
  assert.equal(calls, 2)
})

test('independent pages validate; one multi-page refetch downloads one snapshot without changing local paging', async t => {
  const { client } = queries(t)
  let reads = 0, downloaded = 0, version = tag
  let rows = Array.from({ length: 130 }, (_, id) => ({ id, name: `名称${id}` }))
  const read = createDashboardSnapshotReader(async config => {
    reads++
    if (config.headers?.['If-None-Match'] === version) {
      assert.equal(config.validateStatus(304), true)
      for (const status of [401, 403, 500]) assert.equal(config.validateStatus(status), false)
      return { status: 304, data: '', headers: { etag: version } }
    }
    downloaded += rows.length
    return { status: 200, data: { data: rows }, headers: { etag: version } }
  })
  const observer = new InfiniteQueryObserver(client, {
    queryKey: tab, initialPageParam: 0,
    queryFn: async ({ signal, pageParam }) => buildLocalListData((await read(signal)).data.data,
      { skip: pageParam, limit: 50, sort_by: 'id', sort_order: 'desc' }, ['name']),
    getNextPageParam: (last, pages) => pages.flatMap(p => p.data).length < last.total ? pages.length * 50 : undefined,
  })
  t.after(observer.subscribe(() => {}))
  await observer.refetch()
  await observer.fetchNextPage()
  await observer.fetchNextPage()
  assert.deepEqual(client.getQueryData(tab).pages.map(p => p.data.length), [50, 50, 30])
  assert.deepEqual([reads, downloaded], [3, 130])
  rows = rows.slice(2)
  version = `W/"${'b'.repeat(64)}"`
  await client.invalidateQueries({ queryKey: tab })
  assert.deepEqual([reads, downloaded], [4, 258])
  assert.deepEqual(client.getQueryData(tab).pages.flatMap(p => p.data), [...rows].reverse())
  await observer.refetch()
  assert.deepEqual([reads, downloaded], [5, 258])
})

test('errors are not cached and a stale or canceled response cannot replace a newer snapshot', async () => {
  let calls = 0
  const older = Promise.withResolvers()
  const read = createDashboardSnapshotReader(async config => {
    if (++calls === 1) return older.promise
    if (calls === 2) throw new Error('offline')
    if (calls === 3) return { status: 200, headers: { etag: tag }, data: { data: [2] } }
    if (calls === 4) {
      assert.equal(config.headers['If-None-Match'], tag)
      return { status: 304, headers: {} }
    }
    assert.equal(config.headers, undefined)
    return { status: 200, headers: {}, data: { data: [3] } }
  })
  const controller = new AbortController()
  const pending = read(controller.signal)
  const signal = new AbortController().signal
  await assert.rejects(read(signal), /offline/)
  assert.deepEqual((await read(signal)).data.data, [2])
  controller.abort()
  older.resolve({ status: 200, headers: {}, data: { data: [1] } })
  await assert.rejects(pending, axios.isCancel)
  assert.deepEqual((await read()).data.data, [2])
  useAuthStore.getState().setUnauthenticated()
  assert.deepEqual((await read(signal)).data.data, [3])
})

test('list adapters forward cancellation without serializing it or changing inventory search intent', async t => {
  const previous = api.defaults.adapter
  t.after(() => { api.defaults.adapter = previous })
  for (const adapter of [inventoryAPI, consumableOrderAPI, reagentOrderAPI, commonShelfAPI, chemicalNameMapAPI, createInventoryTimelineAPI('example')]) {
    const controller = new AbortController()
    const started = Promise.withResolvers()
    api.defaults.adapter = config => new Promise((_, reject) => {
      started.resolve(config)
      config.signal.addEventListener('abort', () => reject(new axios.CanceledError()), { once: true })
    })
    const pending = adapter.list({ search: 'abc' }, { signal: controller.signal, searchIntent: 'user' })
    const config = await started.promise
    assert.equal(config.signal, controller.signal)
    assert.equal(config.params.signal, undefined)
    assert.equal(config.headers.get('X-Search-Intent'), adapter === inventoryAPI ? 'user' : undefined)
    controller.abort()
    await assert.rejects(pending, axios.isCancel)
  }
})

const pageHeader = 'x-list-snapshot'
const digest = 'a'.repeat(64)
const user = { id: 1, role: 'user', username: 'fixture' }
function loggedIn(t) {
  const original = api.defaults.adapter
  useAuthStore.getState().setAuth(user)
  t.after(() => {
    api.defaults.adapter = original
    mod.exports.useSSEStore.getState().reset()
    useAuthStore.getState().setUnauthenticated()
  })
}

function page(data, hash = digest) {
  return { status: 200, headers: { [pageHeader]: hash }, data: { data, total: data.length } }
}

const unchanged = { status: 204, headers: { [pageHeader]: digest }, data: '' }

test('every page checks with the server; local edits never alter the validated copy', async t => {
  loggedIn(t)
  const requests = []
  const read = mod.exports.createListReader({ get: async (_, config) => {
    const header = config.headers['X-List-Snapshot']
    requests.push(header)
    return header === digest ? unchanged : page([{ name: '原始值', value: 0.000123456789 }])
  } }, '/inventory/')
  const base = await read({ params: { skip: 0 } })
  base.data.data[0].name = 'local'
  await read({ params: { search: '64' } })
  const next = await read({ params: { search: '64-17' } })
  assert.equal(next.status, 200)
  assert.equal(next.data.data[0].value, 0.000123456789)
  const restored = await read({})
  assert.equal(restored.data.data[0].name, '原始值')
  await read({ params: { skip: 50 } })
  useAuthStore.getState().setAuth(user)
  await read({})
  assert.deepEqual(requests, ['new', 'new', digest, digest, 'new', 'new'])
})

test('compact search restores all fields, saves the decoded snapshot and accepts changed or legacy pages', async t => {
  loggedIn(t)
  const calls = []
  const changedDigest = 'b'.repeat(64)
  const read = mod.exports.createListReader({ get: async (_, config) => {
    calls.push([config.headers['X-List-Format'], config.headers['X-List-Snapshot']])
    const compact = (notes, hash) => ({
      status: 200, headers: { [pageHeader]: hash }, data: {
        format: 'columns-v1', columns: ['id', 'notes', 'flag', 'precision'],
        data: [[9, notes, false, 0.000123456789]], total: 51, skip: 0, limit: 1,
      },
    })
    if (calls.length === 1) return compact(null, digest)
    if (calls.length === 2) return unchanged
    if (calls.length === 3) return compact('修改后', changedDigest)
    return page([{ id: 10, notes: null }])
  } }, '/inventory/', true)
  const config = { params: { search: '乙醇' } }
  const first = await read(config)
  assert.deepEqual(first.data, {
    data: [{ id: 9, notes: null, flag: false, precision: 0.000123456789 }], total: 51, skip: 0, limit: 1,
  })
  first.data.data[0].notes = 'local edit'
  assert.equal((await read(config)).data.data[0].notes, null)
  assert.equal((await read(config)).data.data[0].notes, '修改后')
  assert.deepEqual((await read(config)).data.data, [{ id: 10, notes: null }])
  await read({})
  assert.deepEqual(calls, [
    ['columns-v1', 'new'], ['columns-v1', digest], ['columns-v1', digest],
    ['columns-v1', changedDigest], [undefined, 'new'],
  ])
})

test('lost headers retry one plain read; old servers, errors and changed accounts never become cache hits', async t => {
  loggedIn(t)
  const pending = Promise.withResolvers()
  const requests = []
  const read = mod.exports.createListReader({ get: async (_, config) => {
    requests.push(config.headers?.['X-List-Snapshot'])
    switch (requests.length) {
      case 1: return page([1])
      case 2: return { ...unchanged, headers: {} }
      case 3: return { ...page([2]), headers: {} }
      case 4: throw new Error('offline')
      default: return pending.promise
    }
  } }, '/test')
  await read({})
  assert.deepEqual((await read({})).data.data, [2])
  await assert.rejects(read({}), /offline/)
  const old = read({})
  useAuthStore.getState().setAuth({ ...user, id: 2 })
  pending.resolve(unchanged)
  await assert.rejects(old, axios.isCancel)
  assert.deepEqual(requests, ['new', digest, undefined, digest, digest])
})

test('dashboard remount revalidates the same endpoint, never another permission mode', async t => {
  loggedIn(t)
  const calls = []
  const get = async config => {
    calls.push(config.headers?.['If-None-Match'])
    return config.headers ? { status: 304, headers: { etag: tag } } : { status: 200, data: { data: [1] }, headers: { etag: tag } }
  }
  await mod.exports.dashboardSnapshotReader(get)()
  await mod.exports.dashboardSnapshotReader(get)()
  await mod.exports.dashboardSnapshotReader(config => get(config))()
  useAuthStore.getState().setAuth({ ...user, role: 'admin' })
  await mod.exports.dashboardSnapshotReader(get)()
  assert.deepEqual(calls, [undefined, tag, undefined, undefined])
})

test('only known non-audited GETs omit the actor, mutations and search slots remain intact', async t => {
  loggedIn(t)
  mod.exports.useSSEStore.getState().registerConnection('tab', 'actor')
  const ids = []
  api.defaults.adapter = async config => {
    ids.push(config.headers.get('X-SSE-Client-Id'))
    return { ...page([]), config }
  }
  await mod.exports.searchCompletionAPI.getInline({ endpoint: '/inventory/', q: 'abc' })
  await inventoryAPI.getMyBorrows()
  await api.get('/unknown')
  await inventoryAPI.list({ search: 'abc' }, { searchIntent: 'user' })
  await commonShelfAPI.list({ search: 'abc' })
  await api.post('/reagent-brands', { name: 'fixture' })
  assert.deepEqual(ids, [undefined, undefined, 'actor', 'actor', 'actor', 'actor'])
})

test('brand projection and legacy response yield identical choices and ordering', async t => {
  loggedIn(t)
  const result = ['B', '品牌 A']
  for (const rows of [result, result.map(name => ({ name }))]) {
    api.defaults.adapter = async config => {
      assert.equal(config.params.names_only, true)
      assert.equal(config.params.sort_by, 'name')
      return { ...page(rows), config }
    }
    assert.deepEqual(await mod.exports.getReagentBrandOptionsQueryOptions().queryFn(), result.map(name => ({ label: name, value: name })))
  }
})

test('admin count shares a running query only, falls back for missing or failed pages, and respects abort', async t => {
  loggedIn(t)
  const { client } = queries(t)
  const key = ['adminUsers', 'list']
  let fallbacks = 0
  api.defaults.adapter = async config => {
    fallbacks++
    assert.equal(config.params.limit, 0)
    return { ...page([1, 2]), config }
  }
  const controller = new AbortController()
  const count = () => mod.exports.readAdminUserTotal(client, key, controller.signal)
  for (const outcome of [0, 100, undefined, 'error']) {
    const result = Promise.withResolvers()
    const pending = client.fetchQuery({ queryKey: key, queryFn: () => result.promise, staleTime: 0 }).catch(() => {})
    const total = count()
    await Promise.resolve()
    if (outcome === 'error') result.reject(new Error('read failed'))
    else result.resolve({ totalWithoutFilter: outcome })
    assert.equal(await total, typeof outcome === 'number' ? outcome : 2)
    await pending
  }
  assert.equal(await count(), 2)
  controller.abort()
  await assert.rejects(count(), axios.isCancel)
  assert.equal(fallbacks, 3)
})

test('a stalled admin page cannot block the count and cancellation never triggers fallback', async t => {
  loggedIn(t)
  t.mock.timers.enable({ apis: ['setTimeout'] })
  const { client } = queries(t)
  const key = ['adminUsers', 'slow']
  const result = Promise.withResolvers()
  let calls = 0
  api.defaults.adapter = async config => { calls++; return { ...page([1]), config } }
  const pending = client.fetchQuery({ queryKey: key, queryFn: () => result.promise })
  const controller = new AbortController()
  const canceled = mod.exports.readAdminUserTotal(client, key, controller.signal)
  await Promise.resolve()
  controller.abort()
  await assert.rejects(canceled, axios.isCancel)
  assert.equal(calls, 0)
  const total = mod.exports.readAdminUserTotal(client, key, new AbortController().signal)
  await Promise.resolve()
  t.mock.timers.tick(1000)
  assert.equal(await total, 1)
  assert.equal(calls, 1)
  result.resolve({ totalWithoutFilter: 4 })
  await pending
})

test('log title uses issued metadata, keeps the detail POST and supports standalone reload', async t => {
  loggedIn(t)
  const { client } = queries(t)
  const calls = []
  api.defaults.adapter = async config => {
    calls.push(config.url)
    const data = { token: 'fixture', username: 'Tester', user_id: 1, data: [{ full_data: { value: 'detail' } }], total: 1 }
    return { status: 200, headers: {}, config, data }
  }
  const token = await mod.exports.openLogAccess(client, 1)
  const expected = { user_id: 1, username: 'Tester' }
  assert.deepEqual(client.getQueryData(mod.exports.logUserKey(token)), expected)
  const logs = mod.exports.createLogsAPI(token, info => assert.deepEqual(info, expected))
  assert.equal((await logs.list({ skip: 0, limit: 50 })).data.data[0].full_data.value, 'detail')
  assert.deepEqual(calls, ['/admin/users/1/logs-token', '/admin/users/logs/query'])
  useAuthStore.getState().setUnauthenticated()
  assert.equal(client.getQueryData(mod.exports.logUserKey(token)), undefined)
  assert.deepEqual(await mod.exports.loadLogUser(token), expected)
})

test('concurrent SSE probes share only an in-flight request for the same authentication epoch', async t => {
  const first = Promise.withResolvers(), next = Promise.withResolvers()
  let calls = 0
  t.mock.method(globalThis, 'fetch', (_url, config) => {
    assert.equal(config.cache, 'no-store')
    assert.equal(config.credentials, 'include')
    calls++
    if (calls > 2) throw new Error('network')
    return calls === 1 ? first.promise : next.promise
  })
  const a = probeSSESession('/users/me', 1)
  assert.equal(a, probeSSESession('/users/me', 1))
  const b = probeSSESession('/users/me', 2)
  first.resolve({ status: 401 })
  assert.equal(await a, 401)
  assert.equal(b, probeSSESession('/users/me', 2))
  next.resolve({ status: 403 })
  assert.equal(await b, 403)
  assert.equal(await probeSSESession('/users/me', 2), undefined)
  assert.equal(calls, 3)
})

test('a slow response from a previous user is never returned to the next user', async () => {
  const pending = Promise.withResolvers()
  const read = createDashboardSnapshotReader(() => pending.promise)
  const first = read(new AbortController().signal)
  useAuthStore.getState().setUnauthenticated()
  pending.resolve({ status: 200, data: { data: [1] }, headers: { etag: tag } })
  await assert.rejects(first, axios.isCancel)
})

test('a shared SSE timeout releases the probe and lets each subscriber retry', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] })
  let calls = 0
  t.mock.method(globalThis, 'fetch', (_url, { signal }) => {
    if (++calls > 1) return Promise.resolve({ status: 200 })
    return new Promise((_, reject) => signal.addEventListener('abort', () => reject(signal.reason)))
  })
  const a = probeSSESession('/users/me', 10)
  const b = probeSSESession('/users/me', 10)
  t.mock.timers.tick(5000)
  assert.deepEqual(await Promise.all([a, b]), [undefined, undefined])
  assert.equal(await probeSSESession('/users/me', 10), 200)
  assert.equal(calls, 2)
})

test('resource names depend on each file, remain stable and support a legacy explicit version', async t => {
  const libDir = await mkdtemp(path.join(tmpdir(), 'lab-assets-'))
  t.after(() => rm(libDir, { recursive: true, force: true }))
  const outputFile = path.join(libDir, 'assets.ts')
  for (const file of ['RDKit_minimal.js', 'RDKit_minimal.wasm', 'rdkit-render-worker.js', 'SourceHanSansCN-VF.woff2']) {
    await writeFile(path.join(libDir, file), file)
  }
  const sync = version => syncVersionedLibAssets({ libDir, outputFile, version })
  const legacy = await sync('261111')
  assert.equal(legacy.assets.localFontPreferenceValue, 'source-han-sans-cn-vf-261111')
  const first = await sync()
  assert.deepEqual(await sync(), first)
  await writeFile(path.join(libDir, 'RDKit_minimal.wasm'), 'updated')
  const after = await sync()
  assert.notEqual(first.version, after.version)
  assert.notEqual(first.assets.rdkitWasmUrl, after.assets.rdkitWasmUrl)
  assert.equal(first.assets.rdkitScriptUrl, after.assets.rdkitScriptUrl)
  assert.equal(first.assets.rdkitWorkerUrl, after.assets.rdkitWorkerUrl)
  assert.equal(first.assets.localFontPreferenceValue, after.assets.localFontPreferenceValue)
  assert.ok((await readFile(outputFile, 'utf8')).includes(after.assets.localFontUrl))
  assert.equal((await readdir(libDir)).filter(file => file.endsWith('.wasm')).length, 2)
})
