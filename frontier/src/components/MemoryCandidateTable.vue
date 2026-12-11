<script setup lang="ts">
import type { CandidateRow, MemoryTab } from '@/utils/memoryPresentation'
defineProps<{ rows: CandidateRow[]; selectedKey?: string }>()
const emit = defineEmits<{ inspect: [key: string, tab?: MemoryTab, event?: Event] }>()
</script>

<template>
  <table class="memory-candidates"><thead><tr><th>选择结果</th><th>卡片内容</th><th>评分</th></tr></thead><tbody><tr v-for="row in rows" :key="row.key" :class="{ 'is-selected': selectedKey === row.key }"><td><span :class="{ chosen: row.state === '已选中' }">{{ row.state }}</span><small v-if="row.reason">{{ row.reason }}</small></td><td><button type="button" class="text-action candidate-preview" title="查看完整卡片" @click="emit('inspect', row.key, undefined, $event)">{{ row.preview }}</button><small>{{ row.provenance }}</small></td><td><button type="button" class="text-action score-action" title="查看完整评分依据" @click="emit('inspect', row.key, 'technical', $event)">{{ row.score }}</button></td></tr></tbody></table>
</template>

<style scoped>
.memory-candidates{width:100%;border-collapse:collapse;table-layout:fixed;font-size:12px}th{text-align:left;color:var(--text-dim);font-size:11px;font-weight:400;padding:8px 10px;border-bottom:1px solid var(--border)}th:first-child{width:20%}th:last-child{width:14%}td{padding:12px 10px;vertical-align:top;border-bottom:1px solid var(--border);overflow-wrap:anywhere}.chosen{color:var(--primary);font-weight:500}small{display:block;font-size:10px;line-height:1.6;color:var(--text-dim);margin-top:4px}.text-action{border:0;padding:0;background:transparent;font:inherit;color:var(--primary);text-align:left;cursor:pointer}.text-action:hover{text-decoration:underline}.candidate-preview{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;line-height:1.7;color:var(--text);overflow-wrap:anywhere}.score-action{font-family:var(--mono)}.is-selected{background:var(--primary-soft)}@media(max-width:600px){th:first-child{width:22%}th:last-child{width:19%}td,th{padding-left:6px;padding-right:6px}}
</style>
