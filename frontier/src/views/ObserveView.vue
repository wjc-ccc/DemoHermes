<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useTableStore } from '@/stores/tables'
import { useTraceStore } from '@/stores/traces'
import ObservationGrid from '@/components/ObservationGrid.vue'
import PerceptionSummaryDialog from '@/components/PerceptionSummaryDialog.vue'
import MemoryTraceDialog from '@/components/MemoryTraceDialog.vue'
import MemoryRunsDialog from '@/components/MemoryRunsDialog.vue'
import { tableKey } from '@/utils/observation'
import type { FilterValue, TableSummary } from '@/types/tables'

const tables = useTableStore(), traces = useTraceStore()
const route = useRoute(), router = useRouter()
const ready = ref(false), busy = ref(false), detailTurn = ref(''), detailTrace = ref('')
const perceptionRecord = ref<Record<string, unknown>>()
const traceTurn = ref(''), traceSession = ref('')
const showMemoryRuns = ref(false)
let sourceRequestId = 0
const moduleId = computed(() => typeof route.params.module === 'string' ? route.params.module : 'trace')
const modules = computed(() => [...tables.modules].sort((a, b) => a.order - b.order))
const sources = computed(() => {
  const module = modules.value.find(item => item.id === moduleId.value)
  return [
    ...(module?.traces || []).map(name => ({ key: `trace:${name}`, label: name === 'perception' ? 'Perception' : 'Memory', database: '', table: null as TableSummary | null, trace: name, description: name === 'perception' ? '构建、准入、压缩与 API 真实用量' : '一轮一条记录，查看 Markdown 自动加载、经验召回及 Memory 工具操作' })),
    ...tables.databases.flatMap(db => db.tables.filter(table => (table.module_id || 'other') === moduleId.value && !['perception_traces', 'memory_traces', 'memory_runs', 'memory_trace_run_links'].includes(table.name)).map(table => ({ key: tableKey(db.name, table), label: table.name, database: db.name, table, trace: '', description: table.description || '' }))).sort((a, b) => (a.table?.order ?? 999) - (b.table?.order ?? 999) || a.label.localeCompare(b.label)),
  ]
})
const selected = computed(() => sources.value.find(item => item.key === route.query.source) || sources.value[0])
const isTrace = computed(() => Boolean(selected.value?.trace))
const page = computed(() => {
  const source = selected.value
  if (!source) return null
  if (source.trace) return traces.sheet?.module === source.trace ? traces.sheet : null
  return tables.page?.database === source.database && tables.page.table === source.table?.name ? tables.page : null
})
const filters = computed(() => isTrace.value ? traces.filters : tables.filters)
const groups = computed(() => selected.value?.trace === 'perception' ? ['Build quality', 'Admission feedback', 'History compaction', 'API usage']
  : selected.value?.trace === 'memory' ? ['Build quality', 'Memory operations', 'Automatic loading', 'Experience recall', 'Memory tools'] : tables.fieldGroups)
const columns = computed(() => page.value?.columns || selected.value?.table?.columns || [])
const error = computed(() => isTrace.value ? traces.error : tables.error)
const disabled = computed(() => tables.disabled || traces.disabled)
watch(() => traces.filters, value => {
  traceTurn.value = typeof value.turn_id === 'string' ? value.turn_id : ''
  traceSession.value = typeof value.session_id === 'string' ? value.session_id : ''
}, { deep: true })

async function selectSource() {
  if (!ready.value || !selected.value) return
  detailTurn.value = ''
  perceptionRecord.value = undefined
  detailTrace.value = ''
  const requestId = ++sourceRequestId
  busy.value = true
  try {
    const source = selected.value
    if (source.trace) await traces.select(source.trace)
    else if (source.table) await tables.select(source.database, source.table)
  } finally { if (requestId === sourceRequestId) busy.value = false }
}
watch(() => [moduleId.value, route.query.source], () => { void selectSource() })
async function refresh() {
  busy.value = true
  try {
    await Promise.all([tables.refresh(), traces.refresh()])
    ready.value = true
    if (!modules.value.some(item => item.id === moduleId.value) && modules.value[0]) {
      await router.replace(`/observe/${modules.value[0].id}`)
    }
    await selectSource()
  } finally { busy.value = false }
}
async function filter(name: string, value: FilterValue | undefined) {
  busy.value = true
  try { await (isTrace.value ? traces.setFilter(name, value) : tables.setFilter(name, value)) }
  finally { busy.value = false }
}
async function paginate(direction: 'prev' | 'next') {
  busy.value = true
  try { await (isTrace.value ? traces[direction]() : tables[direction]()) }
  finally { busy.value = false }
}
function details(row: Record<string, unknown>) {
  if (selected.value?.trace === 'perception' && typeof row.turn_id === 'string') { detailTurn.value = row.turn_id; perceptionRecord.value = row }
  if (selected.value?.trace === 'memory' && typeof row.trace_id === 'string') detailTrace.value = row.trace_id
}
async function filterId(name: 'turn_id' | 'session_id', id: string) {
  detailTrace.value = ''
  if (name === 'turn_id') traceTurn.value = id; else traceSession.value = id
  await filter(name, id || undefined)
}
onMounted(refresh)
</script>

<template>
  <main class="observe-view">
    <header class="observe-header"><div><h1>模块观察</h1><p>按模块查看运行事实与质量反馈</p></div><button class="btn" :disabled="busy" @click="refresh">{{ busy ? '读取中…' : '刷新' }}</button></header>
    <p v-if="disabled" role="status">观察接口未启用，请启用 memory debug。</p>
    <template v-else>
      <nav class="module-nav" aria-label="观察模块"><RouterLink v-for="module in modules" :key="module.id" :to="`/observe/${module.id}`" :class="{ active: module.id === moduleId }">{{ module.label }}</RouterLink></nav>
      <div class="observe-layout">
        <aside class="sources" aria-label="数据来源"><RouterLink v-for="source in sources" :key="source.key" :to="{ path: `/observe/${moduleId}`, query: { source: source.key } }" :class="{ active: source.key === selected?.key }"><strong>{{ source.label }}</strong><small>{{ source.database || (source.trace === 'memory' ? '轮次过程' : '质量摘要') }}</small></RouterLink><p v-if="!sources.length">此模块暂无记录源。</p></aside>
        <section class="observe-content" :aria-busy="busy">
          <div class="source-heading"><h2>{{ selected?.label || '暂无数据来源' }}</h2><p>{{ selected?.description }}</p></div>
          <div class="source-toolbar" :class="{ 'memory-toolbar': selected?.trace === 'memory' }">
            <div class="observe-meta"><span>{{ page ? `${page.total} 行 · ${page.total ? page.offset + 1 : 0}–${Math.min(page.offset + page.limit, page.total)}` : busy ? '读取中…' : '0 行' }}</span><span>{{ isTrace ? '已持久化的运行摘要' : selected?.database }}</span></div>
            <p v-if="error" class="source-error" role="alert">{{ error }}</p>
            <form v-else-if="selected?.trace === 'memory'" class="trace-filters" @submit.prevent="filterId('turn_id', traceTurn)"><div class="trace-query"><label>turn_id <input v-model="traceTurn" placeholder="All turns" /></label><button class="btn" :disabled="busy">筛选轮次</button></div><div class="trace-query"><label>session_id <input v-model="traceSession" placeholder="All sessions" /></label><button type="button" class="btn" :disabled="busy" @click="filterId('session_id', traceSession)">筛选会话</button></div></form>
            <button v-else-if="selected?.table?.name === 'memory_jobs'" class="btn" @click="showMemoryRuns = true">查看异步执行</button>
          </div>
          <div class="grid-frame">
            <ObservationGrid :columns="columns" :rows="page?.rows || []" :groups="groups" :filters="filters" :options="page?.filter_options || {}" :source-key="selected?.key || moduleId" :loading="busy" @filter="filter" @details="details" />
          </div>
          <footer><button class="btn" :disabled="busy || !page?.offset" @click="paginate('prev')">上一页</button><button class="btn" :disabled="busy || !page || page.offset + page.limit >= page.total" @click="paginate('next')">下一页</button></footer>
        </section>
      </div>
    </template>
    <Teleport to="body"><PerceptionSummaryDialog v-if="detailTurn" :turn-id="detailTurn" :record="perceptionRecord" @close="detailTurn = ''" /></Teleport>
    <Teleport to="body"><MemoryTraceDialog v-if="detailTrace" :trace-id="detailTrace" @close="detailTrace = ''" /></Teleport>
    <Teleport to="body"><MemoryRunsDialog v-if="showMemoryRuns" @close="showMemoryRuns = false" /></Teleport>
  </main>
</template>

<style scoped>
.observe-view { flex: 1; display: flex; flex-direction: column; padding: 28px; width: 100%; min-width: 0; min-height: 0; overflow: hidden; }
.observe-header { flex: none; display: flex; justify-content: space-between; align-items: center; gap: 20px; }
.observe-header > .btn { min-width: 90px; }
h1 { font-size: 23px; margin: 0 0 8px; }
p { color: var(--text-dim); font-size: 13px; }
.module-nav { flex: none; display: flex; gap: 8px; overflow: auto; margin: 24px 0 20px; padding-bottom: 8px; }
.module-nav a { padding: 9px 16px; border: 1px solid var(--border); border-radius: 8px; color: var(--text-dim); white-space: nowrap; text-decoration: none; }
.module-nav .active { color: var(--primary); background: var(--primary-soft); border-color: var(--primary); }
.observe-layout { flex: 1; min-height: 0; display: grid; grid-template-columns: 215px minmax(0, 1fr); grid-template-rows: minmax(0, 1fr); gap: 24px; }
.sources { min-height: 0; overflow: auto; scrollbar-gutter: stable; display: flex; flex-direction: column; gap: 6px; }
.sources a { flex-shrink: 0; display: flex; flex-direction: column; gap: 6px; text-decoration: none; color: var(--text); border: 1px solid transparent; border-radius: 8px; padding: 12px; overflow-wrap: anywhere; }
.sources strong { font-size: 12px; font-weight: 500; }
.sources small { font-size: 10px; color: var(--text-dim); }
.sources a.active { background: var(--primary-soft); border-color: var(--border); color: var(--primary); }
.observe-content { display: flex; flex-direction: column; min-width: 0; min-height: 0; overflow: hidden; }
.source-heading { flex: 0 0 60px; min-height: 0; overflow: hidden; }
.source-heading h2 { margin: 0 0 6px; font-size: 17px; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.source-heading p { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; line-height: 17px; }
.source-toolbar { flex: 0 0 76px; min-width: 0; overflow: hidden; }
.observe-meta { height: 26px; display: flex; justify-content: space-between; align-items: center; color: var(--text-dim); font-size: 11px; gap: 12px; }
.source-error { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; line-height: 38px; }
.memory-toolbar { flex: 0 0 auto; overflow: visible; padding-bottom: 10px; }
.trace-filters { min-height: 42px; display: flex; flex-wrap: wrap; gap: 6px 10px; align-items: center; font-size: 12px; }
.trace-query { display: flex; align-items: center; gap: 6px; }
.trace-filters label, .trace-filters .btn { flex-shrink: 0; white-space: nowrap; }
.trace-filters input { margin-left: 6px; width: 130px; }
.grid-frame { flex: 1; min-height: 0; min-width: 0; }
footer { flex: 0 0 50px; display: flex; justify-content: flex-end; align-items: flex-end; gap: 8px; }
@media (max-width: 700px) {
  .observe-view { padding: 16px; }
  .observe-layout { grid-template-columns: minmax(0, 1fr); grid-template-rows: 80px minmax(0, 1fr); gap: 16px; }
  .sources { flex-direction: row; scrollbar-gutter: auto; }
  .sources a { max-width: 220px; }
  .module-nav { margin-top: 18px; }
  .observe-header p { max-width: 220px; }
}
</style>
