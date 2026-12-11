import type { MemoryStep, MemoryTraceDetail } from '@/types/traces'
import { formatDuration as duration } from './format'
export { formatDuration as duration } from './format'

type Data = Record<string, unknown>
import type { DiffLine } from '@/types/traceReading'
export type { TraceTab as MemoryTab, TraceEvidence as MemoryEvidence } from '@/types/traceReading'
import type { TraceEvidence as MemoryEvidence } from '@/types/traceReading'
export interface CandidateRow { key: string; preview: string; provenance: string; state: string; reason: string; score: string }
export interface DocumentRow { key: string; name: string; layer: string; state: string; notice: string; failed: boolean }
export interface RecallRow { key: string; query: string; rows: CandidateRow[]; selected: number; termsKey?: string; termCount: number; notice: string }
export interface OperationRow {
  key: string; title: string; toolName: string | null; state: string; duration: string; description: string; notice: string
  hits: CandidateRow[]; termsKey?: string; termCount: number; action: string; isTool: boolean; requestedWrite: boolean; confirmed: boolean
}
export interface MemoryPresentation {
  summary: string; toolsSummary: string; changeSummary: string; documents: DocumentRow[]; recalls: RecallRow[]
  operations: OperationRow[]; evidence: Map<string, MemoryEvidence>; notices: string[]
}
export const data = (value: unknown): Data => value && typeof value === 'object' && !Array.isArray(value) ? value as Data : {}
const rows = (value: unknown): Data[] => Array.isArray(value) ? value.filter(v => v && typeof v === 'object') as Data[] : []
const text = (value: unknown) => typeof value === 'string' ? value : ''
const json = (value: unknown) => JSON.stringify(value, null, 2)
const label = (value: unknown) => value == null ? '—' : typeof value === 'object' ? json(value) : String(value)
const shorten = (value: string, max = 180) => value.length > max ? value.slice(0, max) + '…' : value
const state = (step: MemoryStep) => ({ succeeded: '成功', loaded: '已加载', failed: '失败', skipped: '已跳过', running: '执行中', interrupted: '已中断' } as Data)[step.status] as string || step.status
const reasons: Record<string, string> = { no_keyword_match: '没有匹配词', recall_disabled: '卡片未启用', limit: '超出选择数量', pagination: '不在本次返回范围', empty_content: '空内容', empty_query: '查询为空', retriever_unavailable: '召回不可用' }
const reason = (value: unknown) => reasons[String(value)] || text(value)

/** 仅移除已知卡片渲染器的固定包装，原文单独保留，不改写记录。 */
export function memoryBody(original: string) {
  let value = original.replace(/\r\n/g, '\n')
  if (/^\[card:[^\n]+;[^\n]+\]\r?\n卡片：/.test(value)) value = value.slice(value.indexOf('\n') + 1)
  if (/^卡片：[^\n]+\r?\n类别：[^\n]+\r?\n版本：/.test(value)) {
    const start = value.indexOf('\n正文：\n')
    if (start >= 0) {
      value = value.slice(start + '\n正文：\n'.length)
      value = value.replace(/(?:\n结果类型：[^\n]*)?(?:\n引用：[^\n]*)*\s*$/, '')
    }
  }
  return value.trim()
}

export function lineDiff(before: string, after: string): DiffLine[] {
  if (before === after) return []
  const a = before.split('\n'), b = after.split('\n')
  let prefix = 0, suffix = 0
  while (prefix < a.length && prefix < b.length && a[prefix] === b[prefix]) prefix++
  while (suffix < a.length - prefix && suffix < b.length - prefix && a[a.length - suffix - 1] === b[b.length - suffix - 1]) suffix++
  return [
    ...a.slice(Math.max(0, prefix - 3), prefix).map(text => ({ kind: 'same' as const, text })),
    ...a.slice(prefix, a.length - suffix).map(text => ({ kind: 'removed' as const, text })),
    ...b.slice(prefix, b.length - suffix).map(text => ({ kind: 'added' as const, text })),
    ...b.slice(b.length - suffix, Math.min(b.length, b.length - suffix + 3)).map(text => ({ kind: 'same' as const, text })),
  ]
}

function cardBody(card: Data) {
  const payload = data(card.payload)
  if (typeof payload.content === 'string') return payload.content
  if (Object.keys(payload).length) return ['applicability', 'action', 'outcome', 'limitations'].map((key, i) => `${['条件', '动作', '结果', '限制'][i]}：${text(payload[key])}`).join('\n')
  return text(card.content)
}

function cardReading(body: string) {
  return /^(条件|动作|结果|限制)：/m.test(body) ? body.replace(/^(条件|动作|结果|限制)：/gm, '- **$1**：') : body
}

function changedFields(before: Data, after: Data) {
  const old = { ...data(before.payload), status: before.status, revision: before.revision, keywords: before.keywords }
  const current = { ...data(after.payload), status: after.status, revision: after.revision, keywords: after.keywords }
  return [...new Set([...Object.keys(old), ...Object.keys(current)])].filter(key => json(data(old)[key]) !== json(data(current)[key]))
    .map(field => ({ field, before: data(old)[field], after: data(current)[field] }))
}

function operationArguments(step: MemoryStep) { return data(step.inputs.arguments) }
function refs(step: MemoryStep) {
  return [...step.source_refs, text(step.inputs.source_ref), text(step.outputs.source_ref)].filter(ref => ref.startsWith('tool:'))
}

/** 一个只读转换入口，把完整运行证据组织成可阅读的正文和单项证据。 */
export function buildMemoryPresentation(detail: MemoryTraceDetail): MemoryPresentation {
  const evidence = new Map<string, MemoryEvidence>()
  const steps = [...detail.steps].sort((a, b) => a.started_at - b.started_at)
  const byId = new Map(steps.map(step => [step.step_id, step]))
  function rootTool(step: MemoryStep): MemoryStep | undefined {
    const visited = new Set<string>()
    let current: MemoryStep | undefined = step, found: MemoryStep | undefined
    while (current && !visited.has(current.step_id)) {
      visited.add(current.step_id)
      if (current.name.startsWith('memory_')) found = current
      current = current.parent_step_id ? byId.get(current.parent_step_id) : undefined
    }
    return found
  }
  const base = (step: MemoryStep, kind: MemoryEvidence['kind'], title: string): MemoryEvidence => ({
    key: step.step_id, kind, title, subtitle: step.name, content: '', original: json(step), technical: step,
    tabs: ['reading', 'raw', 'technical'], notices: [],
  })
  function terms(step: MemoryStep) {
    const words = Array.isArray(step.outputs.terms) ? step.outputs.terms.filter((value): value is string => typeof value === 'string') : []
    if (!words.length) return { termsKey: undefined, termCount: 0 }
    const key = `${step.step_id}:terms`
    evidence.set(key, { key, kind: 'terms', title: '实际分词', subtitle: text(step.inputs.query) || text(operationArguments(step).query),
      content: '', original: json(step.outputs.terms), technical: { step_id: step.step_id, terms: step.outputs.terms }, tabs: ['terms', 'raw'], notices: [], terms: words })
    return { termsKey: key, termCount: words.length }
  }
  function candidates(step: MemoryStep, search = false): CandidateRow[] {
    const selected = rows(step.outputs.selected), hits = rows(data(step.outputs.result).hits)
    const candidates = rows(step.outputs.candidates)
    const values: Data[] = search ? hits.length ? hits : candidates.filter(row => row.selected !== false) : candidates.length ? candidates : selected.map(row => ({ ...row, selected: true }))
    return values.map((raw, index) => {
      const reference = text(raw.source_ref) || text(raw.reference) || (raw.card_id ? `card:${raw.card_id}` : '')
      const version = label(raw.source_version ?? raw.revision)
      const originalCandidate = candidates.find(row => row.source_ref === reference && label(row.source_version ?? row.revision) === version)
      const chosen = selected.find(row => row.source_ref === reference && label(row.source_version ?? row.revision) === version)
      const snapshot: Data = { ...originalCandidate, ...raw }
      const original = text(snapshot.content) || text(chosen?.content) || text(raw.snippet)
      const origin = text(snapshot.content) ? text(snapshot.content_origin) || 'execution_snapshot' : chosen?.content ? 'execution_snapshot' : raw.snippet ? 'search_excerpt' : 'not_recorded'
      const notices: Record<string, string> = { execution_snapshot: '执行时快照', current_same_revision: '同版本正文（旧记录未保存正文）', search_excerpt: '执行时检索片段', not_recorded: '未保存该版本正文，不能用最新版本替代。' }
      const originLabel: Record<string, string> = { execution_snapshot: '快照', current_same_revision: '同版本正文', search_excerpt: '检索片段', not_recorded: '正文不可用' }
      const body = original ? memoryBody(original) : '未保存该版本正文'
      const key = `${step.step_id}:candidate:${reference}:${version}:${index}`
      evidence.set(key, { key, kind: 'candidate', title: reference.startsWith('card:') ? '记忆卡片' : '检索来源', subtitle: `${reference || '未记录引用'} · v${version}`,
        content: cardReading(body), original: original || '未保存该版本正文', technical: snapshot, tabs: ['reading', 'raw', 'technical'], notices: [notices[origin] || origin], markdown: true })
      const score = snapshot.score
      return { key, preview: shorten(body.replace(/^#{1,6}\s/gm, '').replace(/\n+/g, ' '), 240),
        provenance: `${version === '—' ? '' : `v${version} · `}${originLabel[origin] || origin}`,
        state: search ? '命中' : snapshot.selected ? '已选中' : '未选中', reason: search ? '' : reason(snapshot.exclusion_reason),
        score: typeof score === 'number' && Number.isFinite(score) ? score.toPrecision(4) : '—' }
    })
  }
  const documents = steps.filter(step => step.name === 'markdown.read' && !rootTool(step)).map(step => {
    const source = text(step.inputs.source), path = text(step.inputs.path)
    const name = source.includes(':') ? source.slice(source.indexOf(':') + 1) : path.split(/[\\/]/).pop() || 'Markdown 文档'
    const item = base(step, 'document', name)
    item.content = text(step.outputs.content); item.original = item.content; item.markdown = true
    const diagnostic = rows(step.outputs.diagnostics).map(row => text(row.message) || text(row.code)).join('；')
    const notice = step.error || diagnostic || ''
    item.notices = [step.outputs.fallback ? '读取失败，使用上次有效版本。' : '', notice].filter(Boolean)
    evidence.set(item.key, item)
    return { key: item.key, name, layer: ({ policy: '规则', project: '项目规则', user: '个人记忆' } as Data)[text(step.inputs.layer)] as string || text(step.inputs.layer),
      state: step.status === 'skipped' ? `已跳过${step.outputs.reason ? `：${reason(step.outputs.reason)}` : ''}` : step.outputs.fallback ? '已加载 · 回退有效版本' : state(step),
      notice: shorten(notice), failed: step.status === 'failed' || Boolean(step.outputs.fallback) }
  })
  const recalls = steps.filter(step => step.name === 'memory.recall' && !rootTool(step)).map(step => {
    const item = base(step, 'operation', '自动召回证据')
    item.tabs = ['result', 'payload', 'technical']; item.content = `候选 ${rows(step.outputs.candidates).length} 张。`
    evidence.set(item.key, item)
    const result = candidates(step)
    return { key: item.key, query: text(step.inputs.query), rows: result, selected: result.filter(row => row.state === '已选中').length,
      ...terms(step), notice: shorten(step.error || (step.status === 'skipped' ? reason(step.outputs.reason) : '')) }
  })
  const roots = steps.filter(step => step.name.startsWith('memory_') && rootTool(step)?.step_id === step.step_id)
  const commits = steps.filter(step => step.name === 'memory.edit_commit')
  const linked = new Set<string>()
  function operation(step: MemoryStep, isTool: boolean): OperationRow {
    const args = operationArguments(step), result = data(step.outputs.result), request = text(args.operation)
    const children = steps.filter(child => child.step_id !== step.step_id && rootTool(child)?.step_id === step.step_id)
    const receipts = commits.filter(commit => refs(commit).some(ref => refs(step).includes(ref)))
    receipts.forEach(receipt => linked.add(receipt.step_id))
    const cardCommit = receipts.find(receipt => receipt.status === 'succeeded' && receipt.outputs.saved != null)
    const manualCommit = children.find(child => ['markdown.replace', 'markdown.restore'].includes(child.name) && child.status === 'succeeded')
    let action = step.name === 'memory_search' ? 'search' : step.name === 'memory_read' ? 'read' : request || 'other'
    if (!isTool && step.name === 'memory.edit_commit') action = 'unlinked_commit'
    const titles: Record<string, string> = { search: '搜索记忆', read: '读取记忆', manual_get: '读取个人手册', card_update: '更新记忆卡片', card_delete: '删除记忆卡片', manual_replace: '替换个人手册', manual_restore: '恢复个人手册', unlinked_commit: '卡片提交证据（未关联到调用）' }
    const title = titles[action] || step.name
    const requestedWrite = ['card_update', 'card_delete', 'manual_replace', 'manual_restore'].includes(action)
    const confirmed = Boolean(cardCommit || manualCommit || ['manual_replace', 'manual_restore'].includes(action) && step.status === 'succeeded' && result.hash || action === 'unlinked_commit' && step.status === 'succeeded' && step.outputs.saved)
    let operationState = state(step)
    if (requestedWrite) operationState = confirmed ? ['card_update', 'card_delete'].includes(action) ? '已提交' : '已生效' : step.status === 'failed' ? '失败' : step.outputs.pending_mutation ? '已暂存，未确认提交' : '未记录提交结果'
    const sourceNames: Record<string, string> = { all: '全部资料', card: '卡片', history: '历史消息', raw: '原始资料' }
    const hits = action === 'search' ? candidates(step, true) : []
    let description = ''
    if (action === 'search') description = `查询“${text(args.query) || '来源消息反查'}”，范围：${sourceNames[text(args.source) || 'all'] || text(args.source)}，${step.status === 'failed' && !step.outputs.result && !hits.length ? '未取得返回结果' : `返回 ${hits.length} 条`}。`
    else if (action === 'manual_get') description = `读取 MEMORY.md${result.revision != null ? `，版本 ${label(result.revision)}` : ''}。`
    else if (action === 'read') description = `读取 ${text(args.reference) || '指定记忆'}${result.total_chars != null ? `，本页 ${text(result.content).length} / ${label(result.total_chars)} 字符` : ''}${result.next_offset != null ? '，还有后续内容' : ''}。`
    else if (['card_update', 'card_delete'].includes(action)) description = `${action === 'card_delete' ? '删除' : '更新'}卡片 ${text(args.card_id)}${args.expected_revision != null ? `，预期版本 ${label(args.expected_revision)}` : ''}。`
    else if (action === 'manual_restore') description = `恢复 MEMORY.md 至版本 ${label(args.revision)}${args.reason ? `：${text(args.reason)}` : ''}。`
    else if (action === 'manual_replace') description = `替换 MEMORY.md${args.reason ? `：${text(args.reason)}` : ''}。`
    else description = '查看原始记录核查实际参数和结果。'
    const item = base(step, 'operation', title)
    item.tabs = ['result', 'payload', 'technical']
    const content = text(result.content) || text(step.outputs.content)
    item.content = action === 'search' ? hits.map(hit => hit.preview).join('\n\n') || (step.status === 'failed' ? '未取得返回结果。' : '本次没有返回命中。') : content ? memoryBody(content) : description
    item.original = json({ arguments: step.inputs.arguments ?? step.inputs, outputs: step.outputs })
    item.technical = { call: step, related_steps: children, commits: receipts }
    item.markdown = Boolean(content) && action !== 'other'
    item.notices = [step.error || '', requestedWrite && !confirmed ? operationState : '', !isTool ? '此记录没有可核实的工具调用关联，不计为一次工具调用。' : '', confirmed && step.status === 'failed' ? '修改已记录生效，但工具后续执行失败。' : ''].filter(Boolean)
    const commit = cardCommit || (action === 'unlinked_commit' ? step : undefined)
    if (commit && commit.outputs.saved) {
      const before = data(commit.inputs.previous), after = data(commit.outputs.saved)
      item.changes = changedFields(before, after); item.diff = lineDiff(cardBody(before), cardBody(after))
      item.content = cardBody(after) || cardBody(before) || description
      item.technical = { call: step, related_steps: children, commits: receipts, commit }
      item.markdown = true
    } else if (manualCommit) {
      const before = text(manualCommit.inputs.content), after = text(manualCommit.outputs.content)
      item.changes = [{ field: 'content', before, after }]; item.diff = lineDiff(before, after); item.content = after; item.markdown = true
    }
    evidence.set(item.key, item)
    return { key: item.key, title, toolName: isTool ? step.name : null, state: operationState, duration: duration(step.duration_ms), description,
      notice: shorten(item.notices.join('；')), hits, ...terms(step), action, isTool, requestedWrite, confirmed }
  }
  const operations = roots.map(step => operation(step, true))
  for (const commit of commits.filter(step => !linked.has(step.step_id))) operations.push(operation(commit, false))
  for (const step of steps.filter(step => !rootTool(step) && !['memory.freeze', 'markdown.read', 'memory.recall', 'model.request', 'memory.edit_commit'].includes(step.name) && !roots.includes(step))) operations.push(operation(step, false))
  operations.sort((a, b) => (byId.get(a.key)?.started_at || 0) - (byId.get(b.key)?.started_at || 0))
  evidence.set('run', { key: 'run', kind: 'run', title: '本轮运行信息', subtitle: detail.trace.turn_id,
    fields: detail.trace as unknown as Data, content: '', original: json(detail), technical: detail, tabs: ['reading', 'raw'], notices: [] })
  const calls = operations.filter(operation => operation.isTool)
  const groups = new Map<string, number>()
  for (const call of calls) groups.set(call.title, (groups.get(call.title) || 0) + 1)
  const toolsSummary = calls.length ? `工具${[...groups].map(([title, count]) => `${title}${count}次`).join('、')}。` : '本轮没有调用 Memory 工具。'
  const confirmed = operations.filter(operation => operation.confirmed).length
  const pending = operations.filter(operation => operation.requestedWrite && !operation.confirmed).length
  const changeSummary = confirmed ? `记录到 ${confirmed} 处已生效修改${pending ? `，另有 ${pending} 次修改请求未确认提交` : ''}。` : pending ? `未记录到已提交修改；${pending} 次修改请求未确认提交。` : '未记录到修改。'
  const notices = [...new Set(detail.runs.map(run => run.error).filter((error): error is string => Boolean(error)))].map(value => shorten(value))
  return { summary: `加载了 ${detail.summary.document_count} 份文档，从 ${detail.summary.candidate_count} 张经验中选中 ${detail.summary.selected_count} 张。`, toolsSummary, changeSummary, documents, recalls, operations, evidence, notices }
}
