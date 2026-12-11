<script setup lang="ts">
import { fieldLabel } from '@/utils/observation'
import { formatCell } from '@/utils/format'
import { ref } from 'vue'
import FieldValueDialog from './FieldValueDialog.vue'
withDefaults(defineProps<{ names: string[]; values: Record<string, unknown>; inspectNames?: string[] }>(), { inspectNames: () => [] })
const opened = ref<{ name: string; value: unknown } | null>(null)
</script>

<template>
  <dl class="trace-fields"><div v-for="name in names" :key="name"><dt :title="name">{{ fieldLabel(name) }}</dt><dd><button v-if="inspectNames.includes(name)" class="field-inspect" @click="opened = { name, value: values[name] }">点击查看<template v-if="Array.isArray(values[name])"> · {{ (values[name] as unknown[]).length }} 项</template></button><pre v-else-if="values[name] != null && typeof values[name] === 'object'">{{ JSON.stringify(values[name], null, 2) }}</pre><template v-else>{{ values[name] == null ? '—' : formatCell(name, values[name]) }}</template></dd></div></dl>
  <FieldValueDialog v-if="opened" :name="opened.name" :value="opened.value" @close="opened = null" />
</template>

<style scoped>
.trace-fields { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }.trace-fields>div { padding: 10px; background: var(--bg); border-radius: 6px; min-width: 0; }dt { color: var(--text-dim); font-size: 12px; overflow-wrap: anywhere; }dd { margin: 7px 0 0; font-size: 16px; overflow-wrap: anywhere; }pre { margin: 0; font-size: 12px; white-space: pre-wrap; overflow-wrap: anywhere; }
.field-inspect { border: 0; padding: 0; background: transparent; color: var(--primary); cursor: pointer; text-align: left; font: inherit; }
@media (max-width: 640px) { .trace-fields { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
</style>
