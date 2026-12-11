<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import ColumnFilter from './ColumnFilter.vue'
import FieldValueDialog from './FieldValueDialog.vue'
import { formatCell } from '@/utils/format'
import { fieldLabel, orderedColumns } from '@/utils/observation'
import type { FilterValue } from '@/types/tables'

const props = defineProps<{
  columns: Array<{ name: string; group?: string; description?: string }>
  rows: Record<string, unknown>[]; groups: string[]; filters: Record<string, FilterValue>
  options: Record<string, FilterValue[]>; sourceKey: string; loading?: boolean
}>()
const emit = defineEmits<{ filter: [name: string, value: FilterValue | undefined]; details: [row: Record<string, unknown>] }>()
const columns = computed(() => orderedColumns(props.columns, props.groups))
const bands = computed(() => {
  const result: Array<{ name: string; count: number }> = []
  for (const column of columns.value) {
    const name = column.group || 'Other'
    const last = result.at(-1)
    if (last?.name === name) last.count++
    else result.push({ name, count: 1 })
  }
  return result
})
const opened = ref<{ name: string; value: string } | null>(null)
const gridWrap = ref<HTMLDivElement | null>(null)
watch(() => props.sourceKey, () => {
  opened.value = null
  if (gridWrap.value) {
    gridWrap.value.scrollLeft = 0
    gridWrap.value.scrollTop = 0
  }
})
watch(() => props.rows, () => {
  opened.value = null
  if (gridWrap.value) gridWrap.value.scrollTop = 0
})
function display(name: string, value: unknown) {
  if (['readback_miss_rate', 'cache_hit_rate'].includes(name) && typeof value === 'number') return `${(value * 100).toFixed(1)}%`
  return formatCell(name, value) || '—'
}
</script>

<template>
  <div ref="gridWrap" class="grid-wrap" role="region" aria-label="数据表格" :aria-busy="loading">
    <table class="data-grid" :style="{ '--column-count': Math.max(columns.length, 1) }">
    <thead>
      <tr class="bands"><th v-for="band in bands" :key="band.name" :colspan="band.count">{{ band.name }}</th></tr>
      <tr><th v-for="column in columns" :key="column.name" :title="column.description && column.description !== column.name ? `${column.name}\n${column.description}` : column.name">
        <ColumnFilter v-if="options[column.name]?.length" :name="column.name" :options="options[column.name]"
          :active="Object.hasOwn(filters, column.name)" :value="filters[column.name]"
          @change="emit('filter', column.name, $event)" />
        <template v-else>{{ fieldLabel(column.name) }}</template>
      </th></tr>
    </thead>
    <tbody><tr v-for="(row, index) in rows" :key="index">
      <td v-for="column in columns" :key="column.name">
        <button v-if="column.name === 'details'" class="cell detail-link" @click="emit('details', row)">{{ row.details || '查看详情' }}</button>
        <button v-else class="cell" :disabled="row[column.name] == null"
          @click="opened = { name: column.name, value: typeof row[column.name] === 'object' ? JSON.stringify(row[column.name], null, 2) : display(column.name, row[column.name]) }">
          {{ display(column.name, row[column.name]) }}
        </button>
      </td>
    </tr></tbody>
    </table>
    <div v-if="loading" class="grid-state loading" role="status">读取中…</div>
    <div v-else-if="!rows.length" class="grid-state" role="status">暂无记录</div>
  </div>
  <FieldValueDialog v-if="opened" :name="opened.name" :value="opened.value" @close="opened = null" />
</template>

<style scoped>
.grid-wrap { position: relative; width: 100%; height: 100%; min-width: 0; min-height: 0; overflow: scroll; scrollbar-gutter: stable; overscroll-behavior: contain; border: 1px solid var(--border); border-radius: 8px; background: var(--panel); }
.data-grid { border-collapse: separate; border-spacing: 0; table-layout: fixed; min-width: 100%; width: calc(var(--column-count) * 200px); font-size: 12px; }
th, td { border-right: 1px solid var(--border); border-bottom: 1px solid var(--border); text-align: left; overflow: hidden; }
th { position: sticky; top: 28px; z-index: 2; height: 44px; padding: 8px 10px; background: var(--bg); white-space: nowrap; text-overflow: ellipsis; }
.bands th { top: 0; z-index: 3; height: 28px; padding: 6px 10px; line-height: 16px; color: var(--text-dim); font-size: 11px; letter-spacing: .04em; }
td { height: 42px; padding: 0; }
.cell { display: block; border: 0; width: 100%; height: 42px; padding: 11px 10px; background: transparent; color: inherit; text-align: left; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; cursor: pointer; font: inherit; }
.grid-state { position: absolute; inset: 72px 8px 8px 0; display: grid; place-items: center; color: var(--text-dim); font-size: 13px; }
.grid-state.loading { z-index: 4; background: var(--panel); opacity: .9; }
.cell:hover { background: var(--primary-soft); }.cell:disabled { color: var(--text-dim); cursor: default; }.detail-link { color: var(--primary); }
</style>
