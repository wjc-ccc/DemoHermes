import { createApp, nextTick } from 'vue'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, expect, test, vi } from 'vitest'
import ObserveView from '../src/views/ObserveView.vue'
import { listTraceModules, listTraces } from '../src/api/traces'
import { getTableRows, listTables } from '../src/api/tables'

vi.mock('../src/api/traces', () => ({ listTraceModules: vi.fn(), listTraces: vi.fn() }))
vi.mock('../src/api/tables', () => ({ listTables: vi.fn(), getTableRows: vi.fn() }))

afterEach(() => { document.body.innerHTML = ''; vi.clearAllMocks() })

test('shows one Perception source backed by its unified trace table', async () => {
  vi.mocked(listTables).mockResolvedValue({ ok: true, status: 200, error: null, data: {
    modules: [{ id: 'trace', label: 'Trace', order: 0, traces: ['perception', 'memory'] }],
    field_groups: [], databases: [{ name: 'agent', tables: [
      { name: 'perception_traces', module_id: 'trace', columns: [] },
      { name: 'memory_traces', module_id: 'trace', columns: [] },
      { name: 'memory_runs', module_id: 'trace', columns: [] },
      { name: 'memory_trace_run_links', module_id: 'trace', columns: [] },
    ] }],
  } })
  vi.mocked(listTraceModules).mockResolvedValue({ ok: true, status: 200, error: null, data: { modules: [] } })
  vi.mocked(getTableRows).mockImplementation(async (database, table, limit, offset) => ({
    ok: true, status: 200, error: null,
    data: { database, table, columns: [], rows: [], total: 0, limit, offset, filter_options: {} },
  }))
  vi.mocked(listTraces).mockResolvedValue({ ok: true, status: 200, error: null, data: {
    module: 'perception', persisted: true, note: null,
    columns: [{ name: 'turn_id', group: 'Build quality' }], rows: [{ turn_id: 'one-turn' }],
    total: 1, limit: 50, offset: 0, filter_options: {},
  } })
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/observe/:module?', component: ObserveView }] })
  await router.push('/observe/trace'); await router.isReady()
  const host = document.createElement('div'); document.body.append(host)
  const app = createApp(ObserveView); app.use(createPinia()); app.use(router); app.mount(host)
  try {
    await vi.waitFor(() => expect(host.querySelector('tbody')?.textContent).toContain('one-turn'))
    expect([...host.querySelectorAll('.sources strong')].map(source => source.textContent)).toEqual(['Perception', 'Memory'])
    expect(listTraces).toHaveBeenCalled()
  } finally { app.unmount() }
})

test('keeps the grid and pagination mounted while switching tables and showing empty results', async () => {
  const columns = [{ name: 'id', type: 'TEXT', pk: true, notnull: true }]
  vi.mocked(listTables).mockResolvedValue({ ok: true, status: 200, error: null, data: {
    modules: [{ id: 'memory', label: '长期记忆', order: 0, traces: [] }],
    field_groups: ['标识与关联'],
    databases: [{ name: 'agent', tables: [
      { name: 'first', module_id: 'memory', columns },
      { name: 'second', module_id: 'memory', columns },
    ] }],
  } })
  vi.mocked(listTraceModules).mockResolvedValue({ ok: true, status: 200, error: null, data: { modules: [] } })
  let finishSecond!: () => void
  vi.mocked(getTableRows).mockImplementation(async (_database, table, limit, offset) => {
    if (table === 'second') await new Promise<void>(resolve => { finishSecond = resolve })
    return { ok: true, status: 200, error: null, data: {
      database: 'agent', table, columns, rows: table === 'first' ? [{ id: 'one' }] : [],
      total: table === 'first' ? 1 : 0, limit, offset, filter_options: {},
    } }
  })
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/observe/:module?', component: ObserveView }] })
  await router.push('/observe/memory'); await router.isReady()
  const host = document.createElement('div'); document.body.append(host)
  const app = createApp(ObserveView); app.use(createPinia()); app.use(router); app.mount(host)
  try {
    await vi.waitFor(() => expect(host.querySelector('tbody')?.textContent).toContain('one'))
    const grid = host.querySelector<HTMLDivElement>('.grid-wrap')!
    const pagination = host.querySelector('.observe-content footer')!
    grid.scrollLeft = 100; grid.scrollTop = 80
    await router.push('/observe/memory?source=agent:second'); await nextTick()
    expect(host.querySelector('.grid-wrap')).toBe(grid)
    expect(host.querySelector('.observe-content footer')).toBe(pagination)
    expect(grid.textContent).toContain('读取中')
    expect(grid.scrollLeft).toBe(0)
    expect(grid.scrollTop).toBe(0)
    finishSecond()
    await vi.waitFor(() => expect(grid.textContent).toContain('暂无记录'))
    expect(host.querySelector('.grid-wrap')).toBe(grid)
    expect(host.querySelector('.observe-content footer')).toBe(pagination)
  } finally { app.unmount() }
})
