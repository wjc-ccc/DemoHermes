import type { FilterValue } from '@/types/tables'
import type { PerceptionTraceDetail, TraceModule, TraceSheet } from '@/types/traces'
import { request } from './client'

/**
 * 目的：读取已注册的 trace 模式。加模式只增加这一列表里的项。
 * 得到：{ ok, data: { modules }, error, status }
 */
export async function listTraceModules() {
  return request<{ modules: TraceModule[] }>('/api/debug/traces/modules')
}

/**
 * 目的：按模式读取 trace 表，字段沿用后端的 event_id / trace_id 等规范名称。
 * 得到：{ ok, data: TraceSheet, error, status }
 */
export async function listTraces(
  module: string, limit: number, offset: number,
  filters: Record<string, FilterValue> = {},
) {
  return request<TraceSheet>('/api/debug/traces', {
    query: { module, limit, offset, filters: JSON.stringify(filters) },
  })
}

export async function getPerceptionSummary(turnId: string, iteration?: number) {
  const result = await request<PerceptionTraceDetail>('/api/debug/memory/trace', {
    query: { turn_id: turnId, iteration },
  })
  return result
}

export function getPerceptionRequestContext(turnId: string, iteration: number, purpose: string, attempt: number) {
  return request<import('@/types/traces').PerceptionRequestContext>('/api/debug/traces/perception/context', {
    query: { turn_id: turnId, iteration, purpose, attempt },
  })
}

export function getMemoryTrace(traceId: string) {
  return request<import('@/types/traces').MemoryTraceDetail>('/api/debug/traces/memory', { query: { trace_id: traceId } })
}
export function getMemoryRun(runId: string, traceId?: string) {
  return request<import('@/types/traces').MemoryRunDetail>('/api/debug/traces/memory/run', { query: { run_id: runId, trace_id: traceId } })
}
export function getMemorySource(traceId: string, sourceRef: string) {
  return request<import('@/types/traces').MemorySource>('/api/debug/traces/memory/source', { query: { trace_id: traceId, source_ref: sourceRef } })
}
export function getMemoryRuns(filters: { card_id?: string; job_id?: string; run_id?: string }, offset = 0) {
  return request<{ runs: import('@/types/traces').MemoryRunSummary[]; total: number; limit: number; offset: number }>(
    '/api/debug/traces/memory/runs', { query: { ...filters, offset } })
}
