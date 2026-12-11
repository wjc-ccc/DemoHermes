<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { getMemoryRuns, getMemoryRun } from '@/api/traces'
import type { MemoryRunSummary, MemoryRunDetail } from '@/types/traces'
import MemoryStepTree from './MemoryStepTree.vue'
const emit = defineEmits<{ close: [] }>()
const cardId = ref(''), runId = ref(''), jobId = ref(''), error = ref(''), busy = ref(false)
const runs = ref<MemoryRunSummary[]>([]), selected = ref<MemoryRunDetail | null>(null)
const total = ref(0), offset = ref(0), limit = ref(50)
let generation = 0
async function search(start = 0) {
  const current = ++generation
  busy.value = true; selected.value = null; error.value = ''
  try {
    const result = await getMemoryRuns({ card_id: cardId.value || undefined, run_id: runId.value || undefined, job_id: jobId.value || undefined }, start)
    if (current !== generation) return
    if (result.ok && result.data) { runs.value = result.data.runs; total.value = result.data.total; offset.value = result.data.offset; limit.value = result.data.limit }
    else error.value = result.error || '读取失败'
  } finally { if (current === generation) busy.value = false }
}
async function inspect(id: string) {
  const current = ++generation
  selected.value = null
  const result = await getMemoryRun(id)
  if (current !== generation) return
  if (result.ok && result.data) selected.value = result.data
  else error.value = result.error || '读取失败'
}
onMounted(() => search())
</script>
<template>
  <div class="runs-mask" @click.self="emit('close')" @keydown.esc="emit('close')"><section role="dialog" aria-modal="true" aria-label="Memory 执行检索">
    <header><strong>Memory 执行检索</strong><button class="btn" @click="emit('close')">关闭</button></header>
    <p>包含没有可验证来源轮次的维护执行。</p>
    <form @submit.prevent="search()"><label>card_id <input v-model="cardId" /></label><label>run_id <input v-model="runId" /></label><label>job_id <input v-model="jobId" /></label><button class="btn" :disabled="busy">查找</button></form>
    <p v-if="error" role="alert">{{ error }}</p><p>{{ total }} 条执行</p>
    <article v-for="run in runs" :key="run.run_id"><button class="btn" @click="inspect(run.run_id)">{{ run.name }} · {{ run.status }} · {{ new Date(run.started_at).toLocaleString() }}</button><small>{{ run.turn_ids.length ? `关联 ${run.turn_ids.length} 轮` : '无来源轮次' }} · {{ run.run_id }}</small></article>
    <footer><button class="btn" :disabled="busy || offset === 0" @click="search(Math.max(0, offset - limit))">上一页</button><button class="btn" :disabled="busy || offset + limit >= total" @click="search(offset + limit)">下一页</button></footer>
    <template v-if="selected"><h3>{{ selected.name }} · {{ selected.status }}</h3><pre>{{ JSON.stringify(selected.inputs, null, 2) }}</pre><MemoryStepTree :steps="selected.steps" :show-sources="false" /><pre>{{ JSON.stringify(selected.outputs, null, 2) }}</pre></template>
  </section></div>
</template>
<style scoped>
.runs-mask{position:fixed;inset:0;z-index:50;background:#0006;display:grid;place-items:center;padding:20px}section{width:min(1100px,100%);max-height:90vh;overflow:auto;background:var(--panel);padding:22px;border-radius:12px;border:1px solid var(--border)}header,form,footer{display:flex;gap:10px;flex-wrap:wrap;align-items:center}header{justify-content:space-between}form input{width:160px;margin-left:6px}article{display:flex;flex-direction:column;gap:6px;padding:10px 0}small,p{color:var(--text-dim);font-size:12px}pre{white-space:pre-wrap;overflow-wrap:anywhere;max-height:400px;overflow:auto}footer{justify-content:flex-end}
</style>
