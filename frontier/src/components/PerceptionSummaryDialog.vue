<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { getPerceptionSummary, getPerceptionRequestContext } from '@/api/traces'
import { formatCell } from '@/utils/format'
import { buildPerceptionPresentation, type PerceptionCall } from '@/utils/perceptionPresentation'
import { requestContextEvidence } from '@/utils/requestContextPresentation'
import type { TraceEvidence } from '@/types/traceReading'
import { useTraceInspector } from '@/composables/useTraceInspector'
import TraceEvidencePane from './TraceEvidencePane.vue'
import type { PerceptionTraceDetail } from '@/types/traces'

const props = defineProps<{ turnId: string; iteration?: number; record?: Record<string, unknown> }>()
const emit = defineEmits<{ close: [] }>()
const detail = ref<PerceptionTraceDetail | null>(null), iteration = ref(props.iteration)
const error = ref(''), loading = ref(false)
const contexts = ref(new Map<string, TraceEvidence>())
const model = computed(() => {
  if (!detail.value) return null
  const model = buildPerceptionPresentation(detail.value, props.record)
  for (const [key, context] of contexts.value) if (model.evidence.has(key)) model.evidence.set(key, context)
  return model
})
const { selection, selected, dialog, documentPane, reset, captureScroll, restoreScroll, inspect, closeEvidence, dismiss, trapFocus } = useTraceInspector(computed(() => model.value?.evidence), () => emit('close'))
let request = 0, contextEpoch = 0
const pendingContexts = new Set<string>(), failedContexts = new Set<string>()
async function load(clear = false) {
  const id = ++request
  if (clear) { detail.value = null; reset(); contexts.value.clear(); pendingContexts.clear(); failedContexts.clear(); contextEpoch++ } else captureScroll()
  loading.value = true; error.value = ''
  try {
    const result = await getPerceptionSummary(props.turnId, iteration.value)
    if (id !== request) return
    if (result.ok && result.data) { detail.value = result.data; await restoreScroll(() => id === request) }
    else error.value = result.error || '读取质量摘要失败'
  } catch (cause) {
    if (id === request) error.value = cause instanceof Error ? cause.message : '读取质量摘要失败'
  } finally { if (id === request) loading.value = false }
}
function change(event: Event) {
  iteration.value = Number((event.target as HTMLSelectElement).value)
  void load(true)
}
async function inspectContext(call: PerceptionCall, event: Event) {
  const key = call.contextKey, build = detail.value?.build
  if (!key || !build) return
  void inspect(key, undefined, event)
  if (pendingContexts.has(key) || contexts.value.has(key) && !failedContexts.has(key)) return
  const epoch = contextEpoch, turn = props.turnId, iteration = build.iteration
  pendingContexts.add(key)
  try {
    const result = await getPerceptionRequestContext(turn, iteration, call.purpose, call.attempt)
    if (epoch !== contextEpoch || turn !== props.turnId || !model.value?.evidence.has(key)) return
    if (!result.ok || !result.data) throw new Error(result.status === 404 ? '当前后端尚未提供上下文接口，重启后端后可读取新请求记录。' : result.error || '读取完整上下文失败')
    contexts.value.set(key, requestContextEvidence(result.data))
    failedContexts.delete(key)
  } catch (cause) {
    if (epoch !== contextEpoch || turn !== props.turnId || !model.value?.evidence.has(key)) return
    contexts.value.set(key, { ...model.value.evidence.get(key)!, content: cause instanceof Error ? cause.message : '读取完整上下文失败',
      notices: ['读取失败，请点击“查看完整上下文”重试。'] })
    failedContexts.add(key)
  } finally { if (epoch === contextEpoch) pendingContexts.delete(key) }
}
watch(() => [props.turnId, props.iteration], () => { iteration.value = props.iteration; void load(true) }, { immediate: true })
onBeforeUnmount(() => { request++; contextEpoch++ })
</script>

<template>
  <div class="perception-reading-mask trace-reading-mask" @click.self="dismiss" @keydown.esc.stop.prevent="dismiss">
    <section ref="dialog" class="perception-reading-dialog trace-reading-dialog" :class="{ 'has-inspector': selected }" role="dialog" aria-modal="true" aria-label="Perception 本轮操作" tabindex="-1" @keydown.tab="trapFocus">
      <header class="reading-header">
        <div>
          <h1>Perception <span>· {{ turnId }}</span></h1>
          <div v-if="detail && model" class="turn-meta">
            <span v-if="model.status" class="trace-status" :class="model.status">{{ model.status }}</span>
            <span v-if="model.createdAt != null">{{ formatCell('created_at', model.createdAt) }}</span>
            <span v-if="detail.build">构建 {{ model.duration }}</span>
            <label v-if="detail.iterations.length" class="iteration-picker">iteration
              <select :value="detail.build?.iteration ?? iteration" aria-label="iteration" @change="change">
                <option v-for="item in detail.iterations" :key="item.iteration" :value="item.iteration">{{ item.iteration }} · {{ item.status }}</option>
              </select>
            </label>
            <button type="button" class="text-action" :class="{ active: selected?.key === 'run' }" @click="inspect('run', undefined, $event)">运行信息</button>
          </div>
        </div>
        <div class="reading-actions">
          <button type="button" class="btn btn-ghost" :disabled="loading" @click="load()">{{ loading ? '读取中…' : '刷新' }}</button>
          <button type="button" class="btn btn-ghost" @click="emit('close')">关闭</button>
        </div>
      </header>
      <p v-if="error" class="load-error" role="alert">{{ error }}</p>
      <p v-if="!detail && loading" class="loading" role="status">正在读取本轮操作…</p>
      <div v-if="detail && model" class="reading-layout">
        <main ref="documentPane" class="reading-document" tabindex="-1" aria-label="本轮运行笔记">
          <p v-if="detail.unavailable_reason" class="empty">{{ detail.unavailable_reason === 'iteration_not_found' ? '找不到所选构建轮次。' : '该轮没有保存质量摘要。' }}</p>
          <template v-else-if="detail.build">
            <div class="run-summary"><p>{{ model.summary }}</p><p>{{ model.callsSummary }}</p></div>
            <section v-for="section in model.sections" :key="section.key" class="narrative-section" :aria-labelledby="`perception-${section.key}`">
              <h2 :id="`perception-${section.key}`">{{ section.title }}</h2>
              <article class="perception-entry" :class="{ 'is-selected': selected?.key === section.key }">
                <p class="section-description" :class="{ warning: section.key === 'anchor' && detail.build.anchor_status === 'raw_fallback' }">{{ section.description }}</p>
                <dl class="inline-metrics"><div v-for="metric in section.metrics" :key="metric.name"><dt>{{ metric.label }}</dt><dd :class="{ warning: metric.warning }">{{ metric.value }}</dd></div></dl>
                <p v-if="section.notice" class="inline-error" role="alert">{{ section.notice }}</p>
                <button type="button" class="text-action" @click="inspect(section.key, undefined, $event)">查看指标与证据</button>
              </article>
            </section>
            <section class="narrative-section" aria-labelledby="perception-calls">
              <h2 id="perception-calls">模型调用与用量</h2>
              <p class="usage-summary">主模型缓存命中率 <strong>{{ model.cache }}</strong><span>按 API 实际用量计算</span></p>
              <p v-if="!model.calls.length" class="empty">本次构建没有 API 调用记录。</p>
              <ol v-else class="operation-list">
                <li v-for="(call, index) in model.calls" :key="call.key" :class="{ 'is-selected': selected?.key === call.key }">
                  <div class="operation-heading"><strong><span class="operation-number">{{ index + 1 }}.</span>{{ call.title }}<code class="operation-tool">（{{ call.purpose }} · attempt {{ call.attempt }}）</code></strong><span class="operation-state" :class="{ warning: call.error }">{{ call.state }}</span><span class="operation-duration">{{ call.duration }}</span></div>
                  <p class="model-identity">{{ call.provider }} / <code>{{ call.model }}</code></p>
                  <dl class="inline-metrics call-metrics"><div><dt>输入 token</dt><dd>{{ call.input }}</dd></div><div><dt>输出 token</dt><dd>{{ call.output }}</dd></div><div><dt>缓存命中率</dt><dd>{{ call.cache }}</dd></div></dl>
                  <p v-if="call.error" class="inline-error" role="alert">{{ call.error }}</p>
                  <div class="operation-links"><button type="button" class="text-action" @click="inspect(call.key, undefined, $event)">查看调用</button><button v-if="call.contextKey" type="button" class="text-action" @click="inspectContext(call, $event)">查看完整上下文</button></div>
                </li>
              </ol>
            </section>
            <p class="snapshot-note">内容来自已保存的质量摘要。完整指标和 token 数可点击查看；缺失用量显示为 —。</p>
          </template>
        </main>
        <TraceEvidencePane v-if="selected && selection" :key="selected.key" :item="selected" :tab="selection.tab" @close="closeEvidence" @tab="selection.tab = $event" />
      </div>
    </section>
  </div>
</template>

<style scoped src="./traceReading.css"></style>
<style scoped>
.iteration-picker{display:flex;align-items:center;gap:6px}.iteration-picker select{padding:2px 5px;border:1px solid var(--border);border-radius:4px;background:var(--bg);color:var(--text);font:11px var(--mono)}
.perception-entry{padding:4px 6px 10px}.section-description{font-size:13px;line-height:1.8;margin:0 0 10px}.inline-metrics{display:flex;flex-wrap:wrap;gap:8px 24px;margin:8px 0 12px;font-size:12px}.inline-metrics>div{display:flex;gap:8px;align-items:baseline}.inline-metrics dt{color:var(--text-dim)}.inline-metrics dd{margin:0;font-family:var(--mono);overflow-wrap:anywhere}.usage-summary{font-size:13px;margin-bottom:10px}.usage-summary strong{font-family:var(--mono);font-weight:500;margin-left:8px}.usage-summary span{color:var(--text-dim);font-size:11px;margin-left:16px}.model-identity{font-size:12px;margin:7px 0;color:var(--text-dim);overflow-wrap:anywhere}.model-identity code{font:12px var(--mono);color:var(--text)}.call-metrics{gap:6px 20px}
</style>
