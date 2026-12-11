import type { FilterValue } from './tables'
export interface TraceModule { module: string; label: string; persisted: boolean; note: string | null }
export interface TraceColumn { name: string; group?: string; description?: string }
export interface TraceSheet {
  module: string; persisted: boolean; note: string | null; columns: TraceColumn[]
  filter_options: Record<string, FilterValue[]>; rows: Record<string, unknown>[]
  total: number; limit: number; offset: number
}
export interface ModelCallSummary {
  purpose: string; attempt: number; provider: string | null; model: string | null
  duration_ms: number; finish_reason: string | null; error_text: string | null
  input_token_count: number | null; output_token_count: number | null; cached_input_tokens: number | null
  cache_hit_rate: number | null
}
export interface ContextBuildSummary {
  iteration: number; status: 'built' | 'failed'; error_text: string | null
  calls: ModelCallSummary[]; cache_hit_rate: number | null
  build_duration_ms?: number; anchor_status?: string; anchor_error_code?: string | null
  admission_mode?: string; [key: string]: unknown
}
export interface PerceptionTraceDetail {
  turn_id: string | null; trace: { version: number; trace_id: string } | null
  summary: Record<string, unknown>; window: Record<string, unknown> | null
  iterations: Array<{ iteration: number; status: string; error_text: string | null }>
  build: ContextBuildSummary | null; unavailable_reason: string | null
}
export interface ModelRequestContext {
  turn_id: string; iteration: number; purpose: string; attempt: number
  provider: string | null; model: string | null; started_at: number; finished_at: number
  status: string; error_text: string | null; format: string; payload: Record<string, unknown>
}
export interface PerceptionRequestContext {
  turn_id: string; iteration: number; purpose: string; attempt: number; available: boolean
  context: ModelRequestContext | null; unavailable_reason: string | null
}

export interface MemorySource {
  reference: string; available: boolean; table?: string; record?: Record<string, unknown>
  recorded_version?: string | null; current_version?: string | null; version_mismatch?: boolean
  content?: string; notice?: string
}
export interface MemoryUsage {
  call_count: number; input_token_count: number | null; output_token_count: number | null; incomplete: boolean
}
export interface MemoryTraceSummary {
  trace_id: string; turn_id: string; session_id: string; scope_key: string
  created_at: string | null; duration_ms: number; status: 'ok' | 'degraded' | 'failed'; turn_status: string
}
export interface MemoryRunSummary {
  run_id: string; name: string; status: string; started_at: number; finished_at: number | null
  duration_ms: number | null; job_ids: string[]; turn_ids: string[]; shared: boolean; error: string | null
}
export interface MemoryStep {
  step_id: string; name: string; parent_step_id: string | null; status: string
  started_at: number; finished_at: number | null; duration_ms: number | null
  inputs: Record<string, unknown>; outputs: Record<string, unknown>; error: string | null
  source_refs: string[]; turn_ids: string[]; request_outcome?: string
}
export interface MemoryRunDetail extends MemoryRunSummary {
  version: number; inputs: Record<string, unknown>; outputs: Record<string, unknown>; steps: MemoryStep[]
}
export interface MemoryTraceDetail {
  trace: MemoryTraceSummary; runs: MemoryRunSummary[]; steps: MemoryStep[]
  summary: { document_count: number; tool_call_count: number; tool_error_count: number;
    candidate_count: number; matched_count: number; selected_count: number; injected_source_count: number;
    memory_chars: number; request_chars: number; char_ratio: number | null; main_usage: MemoryUsage;
    foreground_available: boolean }
}
