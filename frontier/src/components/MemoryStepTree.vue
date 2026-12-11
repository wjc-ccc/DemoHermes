<script setup lang="ts">
import { computed } from 'vue'
import type { MemoryStep } from '@/types/traces'
defineOptions({ name: 'MemoryStepTree' })
const props = withDefaults(defineProps<{ steps: MemoryStep[]; parentId?: string | null; turnId?: string; depth?: number; showSources?: boolean }>(), { parentId: null, turnId: '', depth: 0, showSources: true })
const emit = defineEmits<{ source: [reference: string] }>()
const children = computed(() => props.steps.filter(s => s.parent_step_id === props.parentId).sort((a, b) => a.started_at - b.started_at))
const objects = (value: unknown): Record<string, unknown>[] => Array.isArray(value) ? value.filter(v => v && typeof v === 'object') as Record<string, unknown>[] : []
const pretty = (value: unknown) => JSON.stringify(value, null, 2)
const otherOutputs = (step: MemoryStep) => Object.fromEntries(Object.entries(step.outputs).filter(([key]) => !['candidates', 'selected', 'injections', 'decisions'].includes(key)))
const ownDecisions = (step: MemoryStep) => objects(step.outputs.decisions).filter(d => !props.turnId || Array.isArray(d.turn_ids) && d.turn_ids.includes(props.turnId))
const otherDecisions = (step: MemoryStep) => objects(step.outputs.decisions).filter(d => props.turnId && (!Array.isArray(d.turn_ids) || !d.turn_ids.includes(props.turnId)))
function refs(value: unknown): string[] {
  if (Array.isArray(value)) return [...new Set(value.flatMap(refs))]
  if (!value || typeof value !== 'object') return []
  return [...new Set(Object.entries(value).flatMap(([key, item]) => [
    ...(['source_ref', 'reference'].includes(key) && typeof item === 'string' ? [item] : []),
    ...(['source_refs', 'evidence_refs'].includes(key) && Array.isArray(item) ? item.filter((s): s is string => typeof s === 'string') : []),
    ...refs(item),
  ]))]
}
const time = (value: number) => new Date(value).toLocaleString()
</script>

<template>
  <ol class="execution-tree">
    <li v-for="step in children" :key="step.step_id">
      <details :open="depth < 1" class="execution-step">
        <summary><strong>{{ step.name }}</strong><span>{{ step.status }}</span><small>{{ time(step.started_at) }} · {{ step.duration_ms == null ? '耗时未知' : `${step.duration_ms} ms` }}</small></summary>
        <p v-if="step.error" class="step-error">{{ step.error }}</p>
        <p v-if="step.request_outcome">请求曝光：{{ step.request_outcome === 'confirmed' ? '已确认' : step.request_outcome === 'failed' ? '请求失败' : '未确认' }}</p>
        <div v-if="showSources" class="source-links"><button v-for="reference in refs([step.inputs, step.outputs, { source_refs: step.source_refs }])" :key="reference" class="btn" @click="emit('source', reference)">查看当前来源 {{ reference }}</button></div>
        <details v-if="Object.keys(step.inputs).length" class="evidence"><summary>执行输入</summary><pre>{{ pretty(step.inputs) }}</pre></details>
        <template v-if="objects(step.outputs.candidates).length">
          <h4>召回候选</h4>
          <div class="candidate-scroll"><table><thead><tr><th>source_ref</th><th>rank</th><th>score</th><th>selected</th><th>reason</th></tr></thead>
            <tbody><tr v-for="(candidate, index) in objects(step.outputs.candidates)" :key="index"><td>{{ candidate.source_ref || candidate.card_id }}</td><td>{{ candidate.rank ?? '—' }}</td><td>{{ candidate.score }}</td><td>{{ candidate.selected }}</td><td>{{ candidate.exclusion_reason || 'selected' }}</td></tr></tbody>
          </table></div>
          <details class="evidence"><summary>匹配词、评分与排序依据</summary><pre>{{ pretty(step.outputs.candidates) }}</pre></details>
        </template>
        <article v-for="(snapshot, index) in [...objects(step.outputs.selected), ...objects(step.outputs.injections)]" :key="index" class="snapshot">
          <strong>{{ snapshot.source_ref || snapshot.reason || 'framework' }}</strong><small v-if="snapshot.source_version"> · source_version={{ snapshot.source_version }}</small>
          <p v-if="snapshot.char_count != null">{{ snapshot.char_count }} 字符</p><pre>{{ snapshot.content }}</pre>
        </article>
        <template v-if="ownDecisions(step).length"><h4>本轮提取决定</h4><article v-for="(decision, index) in ownDecisions(step)" :key="index" class="decision"><strong>{{ decision.status }} · {{ decision.source_ref || '未生成卡片' }}</strong><pre>{{ pretty(decision) }}</pre></article></template>
        <details v-if="otherDecisions(step).length" class="evidence"><summary>其他轮次或批次级决定（{{ otherDecisions(step).length }}）</summary><pre>{{ pretty(otherDecisions(step)) }}</pre></details>
        <details v-if="Object.keys(otherOutputs(step)).length" class="evidence" :open="typeof step.outputs.content === 'string'"><summary>执行时快照与结果</summary><pre>{{ pretty(otherOutputs(step)) }}</pre></details>
        <MemoryStepTree :steps="steps" :parent-id="step.step_id" :turn-id="turnId" :depth="depth + 1" :show-sources="showSources" @source="emit('source', $event)" />
      </details>
    </li>
  </ol>
</template>

<style scoped>
.execution-tree{list-style:none;margin:12px 0;padding-left:18px;border-left:2px solid var(--border)}.execution-tree:empty{display:none}.execution-step{margin:10px 0;padding:10px;border:1px solid var(--border);border-radius:8px}.execution-step>summary{cursor:pointer;display:flex;align-items:center;gap:12px;flex-wrap:wrap}small{color:var(--text-dim)}pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px;max-height:420px;overflow:auto}.evidence{margin:10px 0}.evidence>summary{cursor:pointer;color:var(--text-dim)}.source-links{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}.source-links .btn{font-size:11px;overflow-wrap:anywhere;white-space:normal}.snapshot,.decision{padding:10px;margin-top:10px;border-left:3px solid var(--primary);background:var(--primary-soft)}.candidate-scroll{overflow:auto}table{border-collapse:collapse;width:100%;font-size:12px}th,td{text-align:left;padding:8px;border-bottom:1px solid var(--border)}.step-error{color:#d35959}h4{margin:14px 0 8px}p{font-size:12px}
</style>
