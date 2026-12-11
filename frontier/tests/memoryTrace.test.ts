import { createApp, h, ref, nextTick } from 'vue'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { afterEach, expect, test, vi } from 'vitest'
import ObserveView from '../src/views/ObserveView.vue'
import MemoryTraceDialog from '../src/components/MemoryTraceDialog.vue'
import { listTables, getTableRows } from '../src/api/tables'
import { listTraceModules, listTraces, getMemoryTrace, getMemoryRun, getMemoryRuns } from '../src/api/traces'
import { memoryFixture } from './memoryFixture'
import type { MemoryTraceDetail } from '../src/types/traces'
vi.mock('../src/api/tables', () => ({ listTables: vi.fn(), getTableRows: vi.fn() }))
vi.mock('../src/api/traces', () => ({ listTraceModules: vi.fn(), listTraces: vi.fn(), getMemoryTrace: vi.fn(), getMemoryRun: vi.fn(), getMemorySource: vi.fn(), getMemoryRuns: vi.fn() }))
afterEach(() => { document.body.innerHTML = ''; vi.clearAllMocks() })
const ok = <T,>(data: T) => ({ ok: true, status: 200, error: null, data })
const button = (root: ParentNode, text: string) => [...root.querySelectorAll<HTMLButtonElement>('button')].find(button => button.textContent?.trim() === text)!
async function mountObserve() {
  const detail = memoryFixture()
  vi.mocked(getTableRows).mockResolvedValue(ok({ database: 'agent', table: 'memory_jobs', columns: [{ name: 'job_id', type: 'TEXT', pk: true, notnull: true }], rows: [{ job_id: 'j1' }], total: 1, limit: 50, offset: 0, filter_options: {} }))
  vi.mocked(listTables).mockResolvedValue(ok({ modules: [{ id: 'trace', label: 'Trace', order: 1, traces: ['perception', 'memory'] }, { id: 'memory', label: 'Memory', order: 2, traces: [] }], field_groups: [], databases: [{ name: 'agent', tables: [{ name: 'memory_jobs', module_id: 'memory', columns: [] }] }] }))
  vi.mocked(listTraceModules).mockResolvedValue(ok({ modules: [{ module: 'perception', label: 'Perception', persisted: true, note: null }, { module: 'memory', label: 'Memory', persisted: true, note: null }] }))
  vi.mocked(listTraces).mockImplementation(async (module, limit, offset) => ok({ module, persisted: true, note: null, limit, offset,
    columns: ['trace_id', 'session_id', 'turn_id', 'created_at', 'status', 'details', 'duration_ms', 'document_count', 'candidate_count', 'selected_count', 'tool_call_count', 'tool_error_count'].map(name => ({ name, group: module === 'perception' ? 'Build quality' : name === 'duration_ms' ? 'Memory operations' : name === 'document_count' ? 'Automatic loading' : ['candidate_count', 'selected_count'].includes(name) ? 'Experience recall' : name.startsWith('tool_') ? 'Memory tools' : 'Build quality' })), filter_options: {},
    rows: module === 'memory' ? [{ ...detail.trace, ...detail.summary, details: 'Details' }] : [], total: module === 'memory' ? 1 : 0 }))
  vi.mocked(getMemoryTrace).mockResolvedValue(ok(detail))
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/observe/:module?', component: ObserveView }] })
  await router.push('/observe/trace?source=trace:memory'); await router.isReady()
  const host = document.createElement('div'); document.body.append(host)
  const app = createApp(ObserveView); app.use(createPinia()); app.use(router); app.mount(host)
  return { app, host, router }
}
async function mountDetail() {
  vi.mocked(getMemoryTrace).mockResolvedValue(ok(memoryFixture()))
  const host = document.createElement('div'); document.body.append(host)
  const onClose = vi.fn()
  const app = createApp(MemoryTraceDialog, { traceId: 'tr1', onClose }); app.mount(host)
  await vi.waitFor(() => expect(host.querySelector('.run-summary')).toBeTruthy())
  return { host, app, onClose }
}

test('Details opens a short narrative, while public fields retain Perception names, order and click behavior', async () => {
  const { app, host, router } = await mountObserve()
  try {
    await vi.waitFor(() => expect(host.querySelectorAll('tbody tr')).toHaveLength(1))
    const grid = host.querySelector('.data-grid')
    expect([...host.querySelectorAll('thead tr:last-child th')].slice(0, 6).map(node => node.textContent)).toEqual(['trace_id', 'session_id', 'turn_id', 'created_at', 'status', 'details'])
    host.querySelector<HTMLButtonElement>('tbody td:first-child .cell')!.click(); await nextTick()
    expect(document.body.querySelector('.cell-dialog strong')?.textContent).toBe('trace_id')
    expect(getMemoryTrace).not.toHaveBeenCalled()
    document.body.querySelector<HTMLButtonElement>('.cell-dialog button')!.click(); await nextTick()
    host.querySelector<HTMLButtonElement>('.detail-link')!.click()
    await vi.waitFor(() => expect(document.querySelector('.run-summary')).toBeTruthy())
    const note = document.querySelector('.reading-document')!
    expect(note.textContent).toContain('加载了 2 份文档，从 3 张经验中选中 1 张')
    expect(note.textContent).toContain('读取个人手册1次、搜索记忆2次')
    expect(note.textContent).toContain('未记录到修改')
    expect([...note.querySelectorAll('.narrative-section > h2')].map(node => node.textContent)).toEqual(['自动加载', '经验自动召回', '工具操作'])
    expect(note.textContent).not.toMatch(/sensitive-|原始个人手册正文|print\("original"\)|base_score|重复注入正文|source_ref/)
    expect(note.querySelectorAll('.search-hits li')).toHaveLength(2)
    expect(note.querySelectorAll('.memory-candidates th')).toHaveLength(3)
    expect(document.querySelectorAll('[role="dialog"]')).toHaveLength(1)
    expect(getMemoryTrace).toHaveBeenCalledTimes(1)
    expect(getMemoryRun).not.toHaveBeenCalled()
    button(document.querySelector('.reading-header')!, '关闭').click(); await nextTick()
    await router.push('/observe/trace?source=trace:perception')
    await vi.waitFor(() => expect(listTraces).toHaveBeenLastCalledWith('perception', expect.any(Number), 0, {}))
    expect(host.querySelector('.data-grid')).toBe(grid)
  } finally { app.unmount() }
})

test('one inspector replaces evidence in place, renders Markdown and keeps original content exact', async () => {
  const { app, host } = await mountDetail()
  try {
    const note = host.querySelector<HTMLElement>('.reading-document')!; note.scrollTop = 180
    host.querySelector<HTMLButtonElement>('.document-list button')!.click(); await nextTick()
    expect(host.querySelector('.memory-markdown h2')?.textContent).toBe('项目约定')
    expect(host.querySelector('.memory-markdown pre code')?.textContent).toContain('print("original")')
    expect(host.querySelector('.document-list li')?.classList.contains('is-selected')).toBe(true)
    button(host.querySelector('.evidence-tabs')!, '原文').click(); await nextTick()
    expect(host.querySelector('.raw-content')?.textContent).toBe(memoryFixture().steps.find(step => step.step_id === 'project')!.outputs.content)
    button(host.querySelector('.evidence-tabs')!, '技术详情').click(); await nextTick()
    expect(host.querySelector('.raw-content')?.textContent).toContain('sensitive-hash-version')
    host.querySelector<HTMLButtonElement>('.score-action')!.click(); await nextTick()
    expect(host.querySelector('.raw-content')?.textContent).toContain('0.4899992110190195')
    expect(host.querySelectorAll('.memory-evidence')).toHaveLength(1)
    host.querySelector<HTMLButtonElement>('.candidate-preview')!.click(); await nextTick()
    expect(host.querySelector('.evidence-tabs .active')?.textContent).toBe('阅读')
    expect(host.querySelector('.memory-evidence')?.textContent).toContain('动作：使用项目解释器')
    expect(host.querySelector('.memory-evidence .memory-markdown')?.textContent).not.toContain('卡片：c1')
    button(host.querySelector('.evidence-tabs')!, '原文').click(); await nextTick()
    expect(host.querySelector('.raw-content')?.textContent).toContain('引用：tool:original-evidence')
    const terms = button(host, '查看分词 · 3 个'); terms.click(); await nextTick()
    expect([...host.querySelectorAll('.term-list code')].map(node => node.textContent)).toEqual(['比比', '蜡笔', '记忆'])
    host.querySelector<HTMLButtonElement>('.inspector-close')!.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await nextTick()
    expect(host.querySelector('.memory-evidence')).toBeNull()
    expect(note.scrollTop).toBe(180)
    expect(document.activeElement).toBe(terms)
    expect(host.querySelectorAll('[role="dialog"]')).toHaveLength(1)
  } finally { app.unmount() }
})

test('Escape first closes evidence, then the whole turn, and runtime evidence remains available', async () => {
  const { app, host, onClose } = await mountDetail()
  try {
    button(host, '运行信息').click(); await nextTick()
    expect(host.querySelector('.run-fields')?.textContent).toContain('turn_status')
    button(host.querySelector('.evidence-tabs')!, '原文').click(); await nextTick()
    expect(host.querySelector('.raw-content')?.textContent).toContain('model.request')
    const root = host.querySelector('.memory-reading-dialog')!
    root.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); await nextTick()
    expect(onClose).not.toHaveBeenCalled()
    root.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); await nextTick()
    expect(onClose).toHaveBeenCalledTimes(1)
  } finally { app.unmount() }
})

test('refresh keeps a selected item and tab, removes vanished selections, and rejects stale responses', async () => {
  let resolveOld!: (value: ReturnType<typeof ok<MemoryTraceDetail>>) => void
  vi.mocked(getMemoryTrace).mockImplementation(id => id === 'old' ? new Promise(resolve => { resolveOld = resolve }) : Promise.resolve(ok(memoryFixture())))
  const host = document.createElement('div'); document.body.append(host)
  const id = ref('old')
  const app = createApp({ setup: () => () => h(MemoryTraceDialog, { traceId: id.value }) }); app.mount(host)
  try {
    id.value = 'tr1'; await nextTick()
    const stale = memoryFixture(); stale.trace.turn_id = 'stale-turn'; resolveOld(ok(stale))
    await vi.waitFor(() => expect(host.querySelector('.run-summary')).toBeTruthy())
    expect(host.textContent).not.toContain('stale-turn')
    host.querySelector<HTMLButtonElement>('.document-list button')!.click(); await nextTick()
    button(host.querySelector('.evidence-tabs')!, '原文').click(); await nextTick()
    const refreshed = memoryFixture(); refreshed.steps.find(step => step.step_id === 'project')!.outputs.content = '# 更新后正文'
    vi.mocked(getMemoryTrace).mockResolvedValue(ok(refreshed))
    button(host.querySelector('.reading-header')!, '刷新').click()
    await vi.waitFor(() => expect(host.querySelector('.raw-content')?.textContent).toBe('# 更新后正文'))
    expect(host.querySelector('.evidence-tabs .active')?.textContent).toBe('原文')
    vi.mocked(getMemoryTrace).mockResolvedValue(ok({ ...refreshed, steps: [] }))
    button(host.querySelector('.reading-header')!, '刷新').click()
    await vi.waitFor(() => expect(host.querySelector('.memory-evidence')).toBeNull())
    expect(host.textContent).toContain('本轮没有 Markdown 加载记录。')
    expect(host.textContent).toContain('本轮没有调用 Memory 工具。')
  } finally { app.unmount() }
})

test('Memory jobs remain an independent table with the existing asynchronous inspector', async () => {
  vi.mocked(getMemoryRuns).mockResolvedValue(ok({ runs: [], total: 0, limit: 50, offset: 0 }))
  const { app, host, router } = await mountObserve()
  try {
    await router.push('/observe/memory?source=agent:memory_jobs')
    await vi.waitFor(() => expect(host.textContent).toContain('j1'))
    button(host, '查看异步执行').click()
    await vi.waitFor(() => expect(document.body.textContent).toContain('Memory 执行检索'))
    expect(getMemoryRuns).toHaveBeenCalledTimes(1)
  } finally { app.unmount() }
})

test('a failed refresh preserves the reading context and reports the error without emptying the note', async () => {
  const { app, host } = await mountDetail()
  try {
    host.querySelector<HTMLButtonElement>('.document-list button')!.click(); await nextTick()
    vi.mocked(getMemoryTrace).mockResolvedValue({ ok: false, status: 500, data: null, error: '读取服务暂不可用' })
    button(host.querySelector('.reading-header')!, '刷新').click()
    await vi.waitFor(() => expect(host.querySelector('[role="alert"]')?.textContent).toBe('读取服务暂不可用'))
    expect(host.querySelector('.run-summary')?.textContent).toContain('加载了 2 份文档')
    expect(host.querySelector('.memory-evidence h2')?.textContent).toBe('PROJECT.md')
  } finally { app.unmount() }
})
