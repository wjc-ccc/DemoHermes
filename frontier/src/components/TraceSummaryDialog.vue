<script setup lang="ts">
defineProps<{ title: string; subtitle: string; nested?: boolean }>()
const emit = defineEmits<{ close: [] }>()
</script>

<template>
  <div class="summary-mask" :class="{ nested }" @click.self="emit('close')" @keydown.esc.stop="emit('close')">
    <section class="summary-dialog" role="dialog" aria-modal="true" :aria-label="title">
      <header><div><h2>{{ title }}</h2><small>{{ subtitle }}</small></div><div class="summary-actions"><slot name="actions" /><button class="btn btn-ghost" autofocus @click="emit('close')">关闭</button></div></header>
      <slot />
    </section>
  </div>
</template>

<style scoped>
.summary-mask { position: fixed; inset: 0; z-index: 60; background: #0007; display: grid; place-items: center; padding: 20px; }
.summary-mask.nested { z-index: 70; }
.summary-dialog { width: min(960px, 100%); max-height: 90vh; overflow: auto; border: 1px solid var(--border); border-radius: 14px; padding: 24px; background: var(--panel); }
header { display: flex; align-items: center; justify-content: space-between; gap: 16px; }header>div { min-width: 0; }.summary-actions { display: flex; align-items: center; gap: 8px; }h2 { font-size: 19px; margin: 0 0 6px; }small { color: var(--text-dim); overflow-wrap: anywhere; }
@media (max-width: 640px) { .summary-mask { padding: 8px; }.summary-dialog { padding: 16px; }header { flex-wrap: wrap; } }
</style>
