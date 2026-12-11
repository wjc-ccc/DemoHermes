<script setup lang="ts">
import { computed } from 'vue'
import { fieldLabel } from '@/utils/observation'
const props = defineProps<{ name: string; value: unknown }>()
const emit = defineEmits<{ close: [] }>()
const content = computed(() => typeof props.value === 'string' ? props.value : JSON.stringify(props.value, null, 2))
</script>

<template>
  <Teleport to="body"><div class="cell-mask" @click.self="emit('close')" @keydown.esc.stop="emit('close')">
    <section class="cell-dialog" role="dialog" aria-modal="true" :aria-label="fieldLabel(name)">
      <header><strong>{{ fieldLabel(name) }}</strong><button class="btn btn-ghost" autofocus @click="emit('close')">关闭</button></header>
      <pre>{{ content }}</pre>
    </section>
  </div></Teleport>
</template>

<style scoped>
.cell-mask { position: fixed; inset: 0; z-index: 80; background: #0006; display: grid; place-items: center; padding: 20px; }
.cell-dialog { width: min(800px, 100%); max-height: 85vh; overflow: auto; background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 18px; }
header { display: flex; justify-content: space-between; align-items: center; gap: 12px; }pre { white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.7; }
</style>
