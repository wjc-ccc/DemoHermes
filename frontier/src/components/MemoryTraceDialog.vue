<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { getMemoryTrace } from '@/api/traces'
import { formatCell } from '@/utils/format'
import { buildMemoryPresentation, duration } from '@/utils/memoryPresentation'
import { useTraceInspector } from '@/composables/useTraceInspector'
import TraceEvidencePane from './TraceEvidencePane.vue'
import MemoryCandidateTable from './MemoryCandidateTable.vue'
import type { MemoryTraceDetail } from '@/types/traces'
const props = defineProps<{ traceId: string }>()
const emit = defineEmits<{ close: [] }>()
const detail = ref<MemoryTraceDetail | null>(null), error = ref(''), loading = ref(false)
const model = computed(() => detail.value ? buildMemoryPresentation(detail.value) : null)
const { selection, selected, dialog, documentPane, reset: resetInspector, captureScroll, restoreScroll, inspect, closeEvidence, dismiss, trapFocus } = useTraceInspector(computed(() => model.value?.evidence), () => emit('close'))
let generation = 0
async function load(reset = false) {
  const current = ++generation
  if (reset) { detail.value = null; resetInspector() }
  else captureScroll()
  error.value = ''; loading.value = true
  try {
    const result = await getMemoryTrace(props.traceId)
    if (current !== generation) return
    if (result.ok && result.data) {
      detail.value = result.data
      await restoreScroll(() => current === generation)
    } else error.value = result.error || '读取本轮操作失败'
  } catch (cause) {
    if (current === generation) error.value = cause instanceof Error ? cause.message : '读取本轮操作失败'
  } finally { if (current === generation) loading.value = false }
}
watch(() => props.traceId, () => { void load(true) }, { immediate: true })
onBeforeUnmount(() => { generation++ })
</script>

<template>
  <div class="memory-reading-mask trace-reading-mask" @click.self="dismiss" @keydown.esc.stop.prevent="dismiss">
    <section ref="dialog" class="memory-reading-dialog trace-reading-dialog" :class="{ 'has-inspector': selected }" role="dialog" aria-modal="true" aria-label="Memory 本轮操作" tabindex="-1" @keydown.tab="trapFocus">
      <header class="reading-header"><div><h1>Memory <span>· {{ detail?.trace.turn_id || traceId }}</span></h1><div v-if="detail" class="turn-meta"><span class="trace-status" :class="detail.trace.status">{{ detail.trace.status }}</span><span>{{ formatCell('created_at', detail.trace.created_at) }}</span><span>{{ duration(detail.trace.duration_ms) }}</span><button type="button" class="text-action" :class="{ active: selected?.key === 'run' }" @click="inspect('run', undefined, $event)">运行信息</button></div></div><div class="reading-actions"><button type="button" class="btn btn-ghost" :disabled="loading" @click="load()">{{ loading ? '读取中…' : '刷新' }}</button><button type="button" class="btn btn-ghost" @click="emit('close')">关闭</button></div></header>
      <p v-if="error" class="load-error" role="alert">{{ error }}</p>
      <p v-if="!detail && loading" class="loading" role="status">正在读取本轮操作…</p>
      <div v-if="detail && model" class="reading-layout">
        <main ref="documentPane" class="reading-document" tabindex="-1" aria-label="本轮运行笔记">
          <div class="run-summary"><p>{{ model.summary }}</p><p>{{ model.toolsSummary }}<span class="change-summary">{{ model.changeSummary }}</span></p></div>
          <p v-if="!detail.summary.foreground_available" class="inline-notice">本轮没有保存前台操作记录。</p>
          <p v-for="notice in model.notices" :key="notice" class="inline-error" role="alert">{{ notice }}</p>
          <section class="narrative-section" aria-labelledby="memory-documents"><h2 id="memory-documents">自动加载</h2><p v-if="!model.documents.length" class="empty">本轮没有 Markdown 加载记录。</p><ul v-else class="document-list"><li v-for="document in model.documents" :key="document.key" :class="{ 'is-selected': selected?.key === document.key }"><div class="document-line"><code>{{ document.name }}</code><span class="document-layer">{{ document.layer }}</span><span :class="document.failed ? 'warning' : 'muted'">{{ document.state }}</span><button type="button" class="text-action" @click="inspect(document.key, undefined, $event)">{{ document.state.startsWith('已加载') ? '阅读' : '详情' }}</button></div><p v-if="document.notice" class="inline-error">{{ document.notice }}</p></li></ul></section>
          <section class="narrative-section" aria-labelledby="memory-recalls"><h2 id="memory-recalls">经验自动召回</h2><p v-if="!model.recalls.length" class="empty">本轮没有经验自动召回记录。</p><article v-for="recall in model.recalls" :key="recall.key" class="recall-record"><blockquote>{{ recall.query || '（空查询）' }}</blockquote><div class="recall-meta"><span>{{ recall.rows.length }} 张候选 · 选中 {{ recall.selected }} 张</span><button v-if="recall.termsKey" type="button" class="text-action" :class="{ active: selected?.key === recall.termsKey }" @click="inspect(recall.termsKey, undefined, $event)">查看分词 · {{ recall.termCount }} 个</button><button type="button" class="text-action subtle" @click="inspect(recall.key, 'technical', $event)">召回证据</button></div><p v-if="recall.notice" class="inline-error">{{ recall.notice }}</p><MemoryCandidateTable v-if="recall.rows.length" :rows="recall.rows" :selected-key="selected?.key" @inspect="inspect" /><p v-else class="empty">本次未选中经验。</p></article></section>
          <section class="narrative-section" aria-labelledby="memory-operations"><h2 id="memory-operations">工具操作</h2><p v-if="!model.operations.length" class="empty">本轮没有调用 Memory 工具。</p><ol v-else class="operation-list"><li v-for="(operation, index) in model.operations" :key="operation.key" :class="{ 'is-selected': selected?.key === operation.key }"><div class="operation-heading"><strong><span class="operation-number">{{ operation.isTool ? `${model.operations.slice(0, index + 1).filter(item => item.isTool).length}.` : '·' }}</span>{{ operation.title }}<code v-if="operation.toolName" class="operation-tool">（{{ operation.toolName }}）</code></strong><span class="operation-state" :class="{ warning: operation.notice }">{{ operation.state }}</span><span class="operation-duration">{{ operation.duration }}</span></div><p class="operation-description">{{ operation.description }}</p><p v-if="operation.notice" class="inline-error">{{ operation.notice }}</p><ul v-if="operation.hits.length" class="search-hits"><li v-for="hit in operation.hits" :key="hit.key" :class="{ 'is-selected': selected?.key === hit.key }"><button type="button" class="text-action hit-preview" @click="inspect(hit.key, undefined, $event)">{{ hit.preview }}</button><small>{{ hit.provenance }} · 命中</small></li></ul><div class="operation-links"><button type="button" class="text-action" @click="inspect(operation.key, undefined, $event)">{{ operation.confirmed ? '查看变更' : operation.action === 'read' || operation.action === 'manual_get' ? '查看正文' : '查看详情' }}</button><button v-if="operation.termsKey" type="button" class="text-action" @click="inspect(operation.termsKey, undefined, $event)">查看分词 · {{ operation.termCount }} 个</button></div></li></ol></section>
          <p class="snapshot-note">内容来自本轮记录。完整正文、版本及原始证据可点击查看。</p>
        </main>
        <TraceEvidencePane v-if="selected && selection" :key="selected.key" :item="selected" :tab="selection.tab" @close="closeEvidence" @tab="selection.tab = $event" />
      </div>
    </section>
  </div>
</template>

<style scoped src="./traceReading.css"></style>
