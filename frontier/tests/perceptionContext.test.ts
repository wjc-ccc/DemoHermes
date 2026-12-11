import { afterEach, expect, it, vi } from 'vitest'
import { createApp, h, nextTick, ref } from 'vue'
import PerceptionSummaryDialog from '../src/components/PerceptionSummaryDialog.vue'
import { mapEmit } from '../src/utils/emitMapper'
import type { PerceptionTraceDetail } from '../src/types/traces'
import { buildPerceptionPresentation } from '../src/utils/perceptionPresentation'

afterEach(() => { vi.unstubAllGlobals(); document.body.innerHTML = '' })
it('retains turn and iteration for the Loop summary entry', () => {
  const step = mapEmit({ type: 'llm_request', turn_id: 't1', data: { iteration: 2 } })
  expect(step.turnId).toBe('t1'); expect(step.iteration).toBe(2)
})
it('renders a reading note and opens call counts or metrics in one inspector', async () => {
  const fetchMock = vi.fn(async (_input: unknown) => ({ ok: true, status: 200, json: async () => ({
    turn_id: 't1', trace: { version: 2, trace_id: 't1' }, summary: {}, window: null,
    iterations: [{ iteration: 2, status: 'built', error_text: null }], unavailable_reason: null,
    build: { iteration: 2, status: 'built', error_text: null, cache_hit_rate: 1 / 6, admission_projected_count: 3,
      calls: [{ purpose: 'main', attempt: 1, model: 'actual-model', duration_ms: 10,
        cache_hit_rate: 1 / 6, input_token_count: 120, output_token_count: null, cached_input_tokens: 20 },
        { purpose: 'anchor', attempt: 1, duration_ms: 1, cache_hit_rate: null, input_token_count: null, output_token_count: null, cached_input_tokens: null }] },
  }) }))
  vi.stubGlobal('fetch', fetchMock)
  const root = document.createElement('div'); document.body.append(root)
  const app = createApp(PerceptionSummaryDialog, { turnId: 't1', iteration: 2 }); app.mount(root)
  await vi.waitFor(() => expect(root.textContent).toContain('actual-model')); await nextTick()
  expect(String(fetchMock.mock.calls[0]?.[0])).toContain('iteration=2')
  expect([...root.querySelectorAll('.narrative-section > h2')].map(node => node.textContent)).toEqual(['上下文构建', '准入反馈', '历史压缩', '模型调用与用量'])
  expect(root.querySelector('.usage-summary')?.textContent).toContain('16.7%')
  expect(root.querySelectorAll('.call-metrics')[1]?.textContent).toContain('缓存命中率—')
  expect(root.querySelector('.trace-fields')).toBeNull()
  expect(root.querySelector('.raw-content')).toBeNull()
  expect(root.textContent).not.toContain('cache_read_input_tokens')
  button(root, '查看调用').click(); await nextTick()
  expect(root.querySelector('aside')?.textContent).toContain('input_token_count120')
  expect(root.querySelector('aside')?.textContent).toContain('cached_input_tokens20')
  root.querySelectorAll<HTMLButtonElement>('.perception-entry .text-action')[1]!.click(); await nextTick()
  expect(root.querySelectorAll('aside')).toHaveLength(1)
  expect(root.querySelector('aside')?.textContent).toContain('admission_projected_count3')
  expect(root.querySelectorAll('[role="dialog"]')).toHaveLength(1)
  expect(button(root, '查看完整上下文')).toBeTruthy()
  expect(root.textContent).not.toContain('复制')
  app.unmount()
})

it('renders saved token counts and cache rates without requiring raw provider usage', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, status: 200, json: async () => ({
    turn_id: '15a2cbbb8812', trace: { version: 2, trace_id: '15a2cbbb8812' }, summary: {}, window: null,
    iterations: [{ iteration: 1, status: 'built', error_text: null }], unavailable_reason: null,
    build: { iteration: 1, status: 'built', error_text: null, cache_hit_rate: 22144 / 22379, calls: [
      { purpose: 'main', attempt: 1, provider: 'doubao', model: 'deepseek-v4-1-flash-261017',
        duration_ms: 1220, finish_reason: 'stop', input_token_count: 22379, output_token_count: 45,
          cached_input_tokens: 22144, cache_hit_rate: 22144 / 22379 },
    ] },
  }) })))
  const root = document.createElement('div'); document.body.append(root)
  const app = createApp(PerceptionSummaryDialog, { turnId: '15a2cbbb8812', iteration: 1 }); app.mount(root)
  try {
    await vi.waitFor(() => expect(root.textContent).toContain('deepseek-v4-1-flash-261017'))
    expect(root.textContent?.match(/98\.9%/g)).toHaveLength(2)
    expect(root.querySelector('.call-metrics')?.textContent).toContain('22,379')
    expect(root.querySelector('.call-metrics')?.textContent).toContain('45')
  } finally { app.unmount() }
})

const fixture = (turn = 't1', iteration = 1): PerceptionTraceDetail => ({
  turn_id: turn, trace: { version: 2, trace_id: turn }, summary: { status: 'degraded' }, window: null,
  iterations: [1, 2].map(iteration => ({ iteration, status: 'built', error_text: null })), unavailable_reason: null,
  build: { iteration, status: 'built', error_text: null, cache_hit_rate: null,
    build_duration_ms: 12, admission_mode: 'active', admission_judge_failures: 1, anchor_status: 'raw_fallback', anchor_error_code: 'anchor_timeout',
    calls: [{ purpose: 'main', attempt: 1, model: 'model-one', provider: 'provider', duration_ms: 15, finish_reason: null, error_text: 'provider_timeout', input_token_count: null, output_token_count: null, cached_input_tokens: null, cache_hit_rate: null }] },
})
const response = (data: PerceptionTraceDetail) => ({ ok: true, status: 200, json: async () => data })
const button = (root: ParentNode, label: string) => [...root.querySelectorAll<HTMLButtonElement>('button')].find(node => node.textContent?.trim() === label)!

it('preserves failure, fallback, unknown usage and exact public fields without changing records', () => {
  const detail = fixture(), before = JSON.stringify(detail)
  const model = buildPerceptionPresentation(detail, { session_id: 'session1', created_at: '2026-10-21T10:00:00' })
  expect(model.status).toBe('degraded')
  expect(model.sections[2]?.description).toBe('已回退到原始历史')
  expect(model.sections[2]?.notice).toBe('anchor_timeout')
  expect(model.calls[0]).toMatchObject({ input: '—', output: '—', cache: '—', state: '失败', error: 'provider_timeout' })
  expect(Object.keys(model.evidence.get('run')!.fields!).slice(0, 5)).toEqual(['trace_id', 'session_id', 'turn_id', 'created_at', 'status'])
  expect(model.evidence.get('run')?.fields).toMatchObject({ session_id: 'session1', created_at: '2026-10-21T10:00:00' })
  expect(JSON.stringify(detail)).toBe(before)
  detail.summary = {}; detail.build!.status = 'failed'; detail.build!.error_text = 'build_timeout'
  expect(buildPerceptionPresentation(detail).status).toBe('failed')
})

it('restores reading scroll and focus, replaces evidence, and closes one layer per Escape', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => response(fixture())))
  const opener = document.createElement('button'); document.body.append(opener); opener.focus()
  const root = document.createElement('div'); document.body.append(root)
  const onClose = vi.fn(), app = createApp(PerceptionSummaryDialog, { turnId: 't1', onClose }); app.mount(root)
  try {
    await vi.waitFor(() => expect(root.querySelector('.run-summary')).toBeTruthy())
    const note = root.querySelector<HTMLElement>('.reading-document')!; note.scrollTop = 200
    const trigger = root.querySelector<HTMLButtonElement>('.perception-entry button')!
    trigger.click(); await nextTick()
    expect(root.querySelector('.has-inspector')).toBeTruthy()
    expect(root.querySelector('.perception-entry.is-selected')).toBeTruthy()
    button(root, '运行信息').click(); await nextTick()
    button(root.querySelector('aside')!, '原始记录').click(); await nextTick()
    expect(root.querySelector('.raw-content')?.textContent).toBe(JSON.stringify(fixture(), null, 2))
    trigger.click(); await nextTick()
    root.querySelector('.inspector-close')!.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); await nextTick()
    expect(root.querySelector('aside')).toBeNull(); expect(onClose).not.toHaveBeenCalled()
    expect(note.scrollTop).toBe(200); expect(document.activeElement).toBe(trigger)
    trigger.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); await nextTick()
    expect(onClose).toHaveBeenCalledOnce()
  } finally { app.unmount() }
  expect(document.activeElement).toBe(opener)
})

it('preserves selection on refresh, clears on iteration/turn changes and ignores stale responses', async () => {
  let finishOld!: (result: ReturnType<typeof response>) => void
  const fetchMock = vi.fn(async (input: unknown) => {
    const url = new URL(String(input), 'http://localhost')
    const turn = url.searchParams.get('turn_id')!, iteration = Number(url.searchParams.get('iteration') || 1)
    if (turn === 'old') return await new Promise<ReturnType<typeof response>>(resolve => { finishOld = resolve })
    return response(fixture(turn, iteration))
  })
  vi.stubGlobal('fetch', fetchMock)
  const turn = ref('t1'), root = document.createElement('div'); document.body.append(root)
  const app = createApp({ setup: () => () => h(PerceptionSummaryDialog, { turnId: turn.value }) }); app.mount(root)
  try {
    await vi.waitFor(() => expect(root.querySelector('.run-summary')).toBeTruthy())
    button(root, '运行信息').click(); await nextTick(); button(root, '刷新').click()
    await vi.waitFor(() => expect(button(root, '刷新').disabled).toBe(false))
    expect(root.querySelector('aside')).toBeTruthy()
    const select = root.querySelector<HTMLSelectElement>('select')!; select.value = '2'; select.dispatchEvent(new Event('change')); await nextTick()
    await vi.waitFor(() => expect(root.querySelector('.run-summary')?.textContent).toContain('iteration 2'))
    expect(root.querySelector('aside')).toBeNull()
    turn.value = 'old'; await nextTick()
    await vi.waitFor(() => expect(finishOld).toBeTypeOf('function'))
    turn.value = 'new'; await nextTick()
    await vi.waitFor(() => expect(root.querySelector('h1')?.textContent).toContain('new'))
    await vi.waitFor(() => expect(root.querySelector('.run-summary')?.textContent).toContain('iteration 1'))
    finishOld(response(fixture('old', 2))); await nextTick(); await nextTick()
    button(root, '运行信息').click(); await nextTick()
    expect(root.querySelector('aside')?.textContent).toContain('new')
    expect(root.querySelector('aside')?.textContent).not.toContain('old')
  } finally { app.unmount() }
})

it('loads full context only on click and keeps original request exact and inactive', async () => {
  const text = '# Full system\n\nHEAD-' + '完整正文🙂\n'.repeat(500) + '-TAIL\n\n<script>window.bad=true</script>\n![](https://example.invalid/image.png)'
  const payload = { model: 'm1', system: text, messages: [
    { role: 'user', content: [{ type: 'text', text: '完整问题' }] },
    { role: 'assistant', content: [{ type: 'tool_use', id: 'c1', name: 'read', input: { path: 'file.md' } }] },
    { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'c1', content: '完整工具返回' }] },
  ], tools: [{ name: 'read', input_schema: { type: 'object' } }], max_tokens: 128 }
  const fetchMock = vi.fn(async (input: unknown) => {
    if (!String(input).includes('/perception/context')) return response(fixture())
    return { ok: true, status: 200, json: async () => ({ turn_id: 't1', iteration: 1, purpose: 'main', attempt: 1, available: true, unavailable_reason: null,
      context: { turn_id: 't1', iteration: 1, purpose: 'main', attempt: 1, format: 'anthropic_messages', payload, status: 'succeeded', error_text: null } }) }
  })
  vi.stubGlobal('fetch', fetchMock)
  const root = document.createElement('div'); document.body.append(root)
  const app = createApp(PerceptionSummaryDialog, { turnId: 't1' }); app.mount(root)
  try {
    await vi.waitFor(() => expect(root.querySelector('.run-summary')).toBeTruthy())
    expect(fetchMock).toHaveBeenCalledTimes(1); expect(root.textContent).not.toContain('HEAD-')
    button(root, '查看完整上下文').click()
    await vi.waitFor(() => expect(root.querySelector('aside')?.textContent).toContain('-TAIL'))
    const url = new URL(String(fetchMock.mock.calls[1]?.[0]), 'http://localhost')
    expect(Object.fromEntries(url.searchParams)).toMatchObject({ turn_id: 't1', iteration: '1', purpose: 'main', attempt: '1' })
    expect(root.querySelector('aside')?.textContent).toContain('完整工具返回')
    expect(root.querySelector('aside')?.textContent).toContain('input_schema')
    expect(root.querySelectorAll('img, script')).toHaveLength(0)
    button(root.querySelector('aside')!, '原始请求').click(); await nextTick()
    expect(root.querySelector('.raw-content')?.textContent).toBe(JSON.stringify(payload, null, 2))
    expect(root.querySelectorAll('[role="dialog"]')).toHaveLength(1)
    button(root, '查看完整上下文').click(); await nextTick(); expect(fetchMock).toHaveBeenCalledTimes(2)
  } finally { app.unmount() }
})

it('shows unsaved context honestly and ignores a late context from another turn', async () => {
  let finish!: (result: { ok: boolean; status: number; json: () => Promise<unknown> }) => void
  vi.stubGlobal('fetch', vi.fn(async (input: unknown) => {
    const url = new URL(String(input), 'http://localhost'), turn = url.searchParams.get('turn_id')!
    if (!url.pathname.endsWith('/perception/context')) return response(fixture(turn))
    if (turn === 'old') return await new Promise(resolve => { finish = resolve })
    return { ok: true, status: 200, json: async () => ({ turn_id: turn, iteration: 1, purpose: 'main', attempt: 1, available: false, context: null, unavailable_reason: 'request_context_not_saved' }) }
  }))
  const turn = ref('old'), root = document.createElement('div'); document.body.append(root)
  const app = createApp({ setup: () => () => h(PerceptionSummaryDialog, { turnId: turn.value }) }); app.mount(root)
  try {
    await vi.waitFor(() => expect(root.querySelector('.run-summary')).toBeTruthy())
    button(root, '查看完整上下文').click(); await nextTick()
    await vi.waitFor(() => expect(finish).toBeTypeOf('function'))
    turn.value = 'new'; await nextTick()
    await vi.waitFor(() => expect(root.querySelector('.run-summary')).toBeTruthy())
    button(root, '查看完整上下文').click()
    await vi.waitFor(() => expect(root.querySelector('aside')?.textContent).toContain('历史记录无法完整还原'))
    finish({ ok: true, status: 200, json: async () => ({ turn_id: 'old', iteration: 1, purpose: 'main', attempt: 1, available: true,
      context: { format: 'model_input', payload: { messages: [{ role: 'user', content: 'OLD PRIVATE CONTEXT' }] } } }) })
    await nextTick(); await nextTick()
    expect(root.textContent).not.toContain('OLD PRIVATE CONTEXT')
  } finally { app.unmount() }
})
