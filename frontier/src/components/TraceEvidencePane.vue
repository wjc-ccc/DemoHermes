<script setup lang="ts">
import { computed } from 'vue'
import MemoryMarkdown from './MemoryMarkdown.vue'
import TraceContextContent from './TraceContextContent.vue'
import { formatCell } from '@/utils/format'
import type { TraceEvidence, TraceTab } from '@/types/traceReading'
const props = defineProps<{ item: TraceEvidence; tab: TraceTab }>()
const emit = defineEmits<{ close: []; tab: [value: TraceTab] }>()
const labels: Record<TraceTab, string> = { reading: '阅读', raw: '原文', technical: '技术详情', result: '结果', payload: '参数与返回', terms: '分词' }
const tabLabel = (tab: TraceTab) => props.item.tabLabels?.[tab] || labels[tab]
const current = computed(() => props.item.tabs.includes(props.tab) ? props.tab : props.item.tabs[0])
const pretty = (value: unknown) => value == null ? '—' : typeof value === 'object' ? JSON.stringify(value, null, 2) : String(value)
</script>

<template>
  <aside class="trace-evidence memory-evidence" aria-label="单项证据">
    <header class="evidence-header"><div><h2>{{ item.title }}</h2><p>{{ item.subtitle }}</p></div><button type="button" class="btn btn-ghost inspector-close" @click="emit('close')"><span class="wide-close">关闭详情</span><span class="narrow-close">返回本轮操作</span></button></header>
    <nav class="evidence-tabs" role="tablist" aria-label="证据视图"><button v-for="tab in item.tabs" :key="tab" type="button" role="tab" :aria-selected="current === tab" :class="{ active: current === tab }" @click="emit('tab', tab)">{{ tabLabel(tab) }}</button></nav>
    <div class="evidence-body" role="tabpanel" :aria-label="tabLabel(current!)">
      <template v-if="current === 'reading' || current === 'result'">
        <p v-for="notice in item.notices" :key="notice" class="evidence-notice">{{ notice }}</p>
        <dl v-if="item.fields" class="run-fields"><div v-for="(value, name) in item.fields" :key="name"><dt>{{ name }}</dt><dd>{{ value == null ? '—' : formatCell(String(name), value) }}</dd></div></dl>
        <template v-if="item.changes?.length"><h3>已确认的变更</h3><div v-for="change in item.changes.filter(change => change.field !== 'content')" :key="change.field" class="change"><strong>{{ change.field }}</strong><pre class="removed">− {{ pretty(change.before) }}</pre><pre class="added">+ {{ pretty(change.after) }}</pre></div><div v-if="item.diff?.length" class="diff" aria-label="正文差异"><pre v-for="(line, index) in item.diff" :key="index" :class="line.kind">{{ line.kind === 'added' ? '+' : line.kind === 'removed' ? '−' : ' ' }} {{ line.text }}</pre></div><h3>记录正文</h3></template>
        <TraceContextContent v-if="item.context" :payload="item.context" /><MemoryMarkdown v-else-if="item.markdown && item.content" :content="item.content" /><pre v-else-if="item.content" class="plain-content">{{ item.content }}</pre><p v-else-if="!item.fields" class="empty">此项没有保存正文。</p>
      </template>
      <pre v-else-if="current === 'raw' || current === 'payload'" class="raw-content">{{ item.original }}</pre>
      <pre v-else-if="current === 'technical'" class="raw-content">{{ pretty(item.technical) }}</pre>
      <ul v-else-if="current === 'terms'" class="term-list"><li v-for="(term, index) in item.terms" :key="index"><code>{{ term }}</code></li></ul>
    </div>
  </aside>
</template>

<style scoped>
.memory-evidence{display:flex;flex-direction:column;min-width:0;min-height:0;border-left:1px solid var(--border);background:var(--panel)}.evidence-header{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;padding:20px 20px 12px}.evidence-header>div{min-width:0}h2{font-size:16px;line-height:1.5}h3{font-size:13px;margin:18px 0 10px}.evidence-header p{font-size:11px;color:var(--text-dim);overflow-wrap:anywhere;margin-top:5px}.inspector-close{flex-shrink:0;font-size:11px;padding:5px}.narrow-close{display:none}.evidence-tabs{display:flex;gap:18px;padding:0 20px;border-bottom:1px solid var(--border)}.evidence-tabs button{border:0;border-bottom:2px solid transparent;background:none;color:var(--text-dim);font-family:inherit;font-size:12px;line-height:1.5;padding:10px 0;cursor:pointer}.evidence-tabs .active{color:var(--primary);border-bottom-color:var(--primary)}.evidence-body{flex:1;min-height:0;overflow:auto;padding:16px 20px 24px;overscroll-behavior:contain}.evidence-notice{font-size:12px;color:var(--text-dim);background:var(--bg);padding:9px 12px;border-left:2px solid var(--border);margin-bottom:14px;white-space:pre-wrap;overflow-wrap:anywhere}.run-fields{display:grid;gap:12px}.run-fields>div{border-bottom:1px solid var(--border);padding-bottom:12px}dt{color:var(--text-dim);font-size:11px}dd{font-size:12px;line-height:1.7;overflow-wrap:anywhere;margin-top:4px}.raw-content,.plain-content,.change pre,.diff pre{font:12px/1.75 var(--mono);white-space:pre-wrap;overflow-wrap:anywhere}.empty{font-size:12px;color:var(--text-dim)}.term-list{list-style:none;display:flex;flex-wrap:wrap;gap:8px}.term-list code{padding:5px 9px;background:var(--bg);border:1px solid var(--border);border-radius:4px;font:12px var(--mono)}.change{margin:12px 0;font-size:12px}.change strong{display:block;margin-bottom:5px}.removed{background:#fff0f0;color:#a12a2a}.added{background:#eaf8ef;color:#20643b}.diff{margin:12px 0;border:1px solid var(--border);border-radius:5px;overflow:hidden}.diff pre{padding:0 8px}.diff .same{color:var(--text-dim)}
@media(max-width:1099px){.memory-evidence{border-left:0;flex:1}.wide-close{display:none}.narrow-close{display:inline}}
</style>
