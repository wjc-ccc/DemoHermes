import { createApp } from 'vue'
import { afterEach, expect, test, vi } from 'vitest'
import ObservationGrid from '../src/components/ObservationGrid.vue'
import { fieldLabel } from '../src/utils/observation'
import { getMemoryTrace, getMemoryRun, getMemorySource } from '../src/api/traces'

afterEach(() => { document.body.innerHTML = ''; vi.unstubAllGlobals() })

test('trace, execution and source requests use domain-qualified IDs in actual HTTP queries', async () => {
  const fetchMock = vi.fn(async (_url: unknown) => ({ ok: true, status: 200, json: async () => ({}) }))
  vi.stubGlobal('fetch', fetchMock)
  await getMemoryTrace('trace-one')
  await getMemoryRun('run-one','trace-one')
  await getMemorySource('trace-one', 'card:card-one')
  for (const [address] of fetchMock.mock.calls) {
    const url = new URL(String(address), 'http://localhost')
    expect(url.searchParams.get('trace_id')).toBe('trace-one')
    expect(url.searchParams.has('id')).toBe(false)
  }
})

test('perception grid formats cache rates as percentages and leaves unknown usage empty', () => {
  const host = document.createElement('div'); document.body.append(host)
  const app = createApp(ObservationGrid, {
    columns: [{ name: 'cache_hit_rate', group: 'API usage' }],
    rows: [{ cache_hit_rate: 0.625 }, { cache_hit_rate: 0 }, { cache_hit_rate: null }],
    groups: ['API usage'], filters: {}, options: {}, sourceKey: 'perception',
  })
  app.mount(host)
  try {
    expect([...host.querySelectorAll('tbody .cell')].map(cell => cell.textContent?.trim())).toEqual(['62.5%', '0.0%', '—'])
  } finally { app.unmount() }
})

test('tables, filters and cell details use the exact canonical field names', async () => {
  const names = ['scope_key', 'session_id', 'card_id', 'job_id', 'document_id', 'event_id', 'created_at', 'status']
  for (const name of names) expect(fieldLabel(name)).toBe(name)
  expect(fieldLabel('admission_projected_count')).toBe('admission_projected_count')
  const host = document.createElement('div'); document.body.append(host)
  const app = createApp(ObservationGrid, {
    columns: names.map(name => ({ name, group: 'Identity & relations' })),
    rows: [{ scope_key: 'scope', session_id: 'session', card_id: 'card', job_id: 'job', document_id: 'doc', event_id: 'event', status: 'active' }],
    groups: ['Identity & relations'], filters: {}, options: { status: ['active', null, ''] }, sourceKey: 'records',
  })
  app.mount(host)
  try {
    const headers = [...host.querySelectorAll('thead tr:last-child th')]
    names.slice(0, -1).forEach((name, index) => expect(headers[index]?.textContent?.trim()).toBe(name))
    const filter = host.querySelector<HTMLSelectElement>('select[aria-label="Filter status"]')!
    expect(filter.options[0]?.textContent).toBe('status · All')
    expect([...filter.options].map(option => option.textContent)).toContain('status · null')
    expect([...filter.options].map(option => option.textContent)).toContain('status · empty_string')
    expect(headers.every(header => !/[\u3400-\u9fff]/.test(header.textContent || ''))).toBe(true)
    host.querySelector<HTMLButtonElement>('tbody td .cell')!.click()
    await Promise.resolve()
    expect(document.querySelector('.cell-dialog strong')?.textContent).toBe('scope_key')
  } finally { app.unmount() }
})
