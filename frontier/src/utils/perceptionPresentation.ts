import type { PerceptionTraceDetail } from '@/types/traces'
import type { TraceEvidence } from '@/types/traceReading'
import { formatDuration as duration } from './format'
import { contextKey } from './requestContextPresentation'

type Data = Record<string, unknown>
export interface PerceptionMetric { name: string; label: string; value: string; warning: boolean }
export interface PerceptionSection { key: string; title: string; description: string; metrics: PerceptionMetric[]; notice: string }
export interface PerceptionCall {
  key: string; title: string; purpose: string; attempt: number; provider: string; model: string
  duration: string; state: string; input: string; output: string; cache: string; error: string; contextKey?: string
}
const count = (value: unknown): number | null => typeof value === 'number' && Number.isInteger(value) && value >= 0 ? value : null
const number = (value: unknown) => count(value)?.toLocaleString('en-US') ?? '—'
export const percent = (value: number | null | undefined) => value == null ? '—' : `${(value * 100).toFixed(1)}%`
const raw = (value: unknown) => JSON.stringify(value, null, 2)
const anchorLabels: Record<string, string> = { not_needed: '无需压缩', reused: '复用已有压缩', created: '已创建压缩', extended: '已扩展压缩', raw_fallback: '已回退到原始历史' }
const purposeLabels: Record<string, string> = { main: '主模型', anchor: '历史压缩', admission: '准入评估', judge: '准入评估' }

export function buildPerceptionPresentation(detail: PerceptionTraceDetail, record: Data = {}) {
  const build = detail.build, metrics = (build || {}) as Data, evidence = new Map<string, TraceEvidence>()
  const calls = (build?.calls || []).map((call, index): PerceptionCall => {
    const key = `call:${build!.iteration}:${index}`
    const incoming = count(call.input_token_count)
    const outgoing = count(call.output_token_count)
    const cached = count(call.cached_input_tokens)
    const rate = call.cache_hit_rate
    const title = purposeLabels[call.purpose] || call.purpose
    const tokens = { input_token_count: incoming, output_token_count: outgoing, cached_input_tokens: cached }
    const requestKey = call.purpose === 'main' ? contextKey(build!.iteration, call.purpose, call.attempt) : undefined
    if (requestKey) evidence.set(requestKey, { key: requestKey, kind: 'context', title: '完整模型上下文',
      subtitle: `iteration ${build!.iteration} · ${call.purpose} · attempt ${call.attempt}`,
      content: '正在读取完整上下文…', original: '', technical: null, tabs: ['reading'], tabLabels: { reading: '上下文' }, notices: [] })
    evidence.set(key, { key, kind: 'call', title: `${title} · attempt ${call.attempt}`, subtitle: `${call.provider || '—'} / ${call.model || '—'}`,
      tabs: ['reading', 'technical'], tabLabels: { reading: '调用结果' },
      notices: call.error_text ? [call.error_text] : [], content: '', original: raw(tokens), technical: call,
      fields: { purpose: call.purpose, attempt: call.attempt, provider: call.provider, model: call.model,
        duration_ms: call.duration_ms, finish_reason: call.finish_reason, error_text: call.error_text,
        ...tokens, cache_hit_rate: percent(rate) } })
    return { key, title, purpose: call.purpose, attempt: call.attempt, provider: call.provider || '—', model: call.model || '—',
      duration: duration(call.duration_ms), state: call.error_text ? '失败' : '成功',
      input: number(incoming), output: number(outgoing), cache: percent(rate), error: call.error_text || '', contextKey: requestKey }
  })
  function section(key: string, title: string, description: string, specs: Array<[string, string]>, warningNames: string[] = [], notice = '', evidenceNames: string[] = []): PerceptionSection {
    const selected = Object.fromEntries([...evidenceNames, ...specs.map(([name]) => name)].map(name => [name, metrics[name] ?? null]))
    evidence.set(key, { key, kind: 'metrics', title, subtitle: `iteration ${build?.iteration ?? '—'}`, content: '',
      original: raw(selected), technical: { iteration: build?.iteration, status: build?.status, error_text: build?.error_text, metrics: selected },
      tabs: ['reading', 'technical'], tabLabels: { reading: '指标' }, fields: selected, notices: notice ? [notice] : [] })
    return { key, title, description, notice, metrics: specs.map(([name, label]) => ({ name, label,
      value: name.endsWith('_ms') ? duration(count(metrics[name])) : number(metrics[name]),
      warning: warningNames.includes(name) && (count(metrics[name]) ?? 0) > 0 })) }
  }
  const sections = [
    section('build', '上下文构建', build?.status === 'failed' ? '本次上下文构建失败。' : build ? '本次上下文已构建。' : '没有保存本次构建记录。', [
      ['build_duration_ms', '构建耗时'], ['protected_error_missing_count', '受保护错误缺失'],
      ['trigger_input_tokens', '触发输入 token'], ['compression_trigger_tokens', '压缩触发阈值'],
    ], ['protected_error_missing_count'], build?.error_text || ''),
    section('admission', '准入反馈', metrics.admission_mode === 'off' ? '本次未启用准入评估。'
      : metrics.admission_mode === 'shadow' ? '本次记录影子评估结果。' : metrics.admission_mode === 'active' ? '本次已启用准入评估。' : '本次未记录准入模式。', [
      ['admission_candidates', '候选'], ['admission_judged_count', '已评估'], ['admission_rule_count', '规则处理'],
      ['admission_trimmed_count', '已裁剪'], ['admission_deferred_count', '已延后'], ['admission_projected_count', '已投影'],
      ['admission_missed_count', '回读未命中'], ['admission_judge_failures', '评估失败'], ['admission_judge_latency_ms', '评估耗时'],
    ], ['admission_missed_count', 'admission_judge_failures'], '', ['admission_mode']),
    section('anchor', '历史压缩', anchorLabels[String(metrics.anchor_status)] || (metrics.anchor_status ? String(metrics.anchor_status) : '本次没有保存压缩状态。'), [
      ['anchor_covered_turns', '覆盖轮次'], ['anchor_builder_attempts', '压缩尝试'],
    ], [], typeof metrics.anchor_error_code === 'string' ? metrics.anchor_error_code : '', ['anchor_status', 'anchor_error_code']),
  ]
  const status = ['ok', 'degraded', 'failed'].includes(String(detail.summary.status)) ? String(detail.summary.status)
    : build?.status === 'failed' || (build?.calls[build.calls.length - 1]?.error_text) ? 'failed'
    : metrics.anchor_status === 'raw_fallback' || ['protected_error_missing_count', 'admission_missed_count', 'admission_judge_failures'].some(name => (count(metrics[name]) ?? 0) > 0) ? 'degraded'
    : build ? 'ok' : ''
  const fields = { trace_id: detail.trace?.trace_id ?? record.trace_id ?? null, session_id: record.session_id ?? null,
    turn_id: detail.turn_id ?? record.turn_id ?? null, created_at: record.created_at ?? null, status: status || null,
    iteration: build?.iteration ?? null, build_status: build?.status ?? null, build_duration_ms: metrics.build_duration_ms ?? null }
  evidence.set('run', { key: 'run', kind: 'run', title: '运行信息', subtitle: detail.turn_id || '', content: '', original: raw(detail), technical: detail,
    tabs: ['reading', 'raw'], tabLabels: { reading: '概览', raw: '原始记录' }, fields, notices: [] })
  return { status, createdAt: record.created_at, duration: duration(count(metrics.build_duration_ms)), sections, calls, evidence,
    summary: build ? `本轮保存 ${detail.iterations.length} 次上下文构建，当前查看 iteration ${build.iteration}。` : '本轮没有可展示的构建摘要。',
    callsSummary: `本次构建记录 ${calls.length} 次模型调用，其中主模型 ${calls.filter(call => call.purpose === 'main').length} 次。`,
    cache: percent(build?.cache_hit_rate) }
}
