<script setup lang="ts">
import { computed } from 'vue'
import { renderMemoryMarkdown } from '@/utils/markdown'
const props = defineProps<{ content: string }>()
const rendered = computed(() => renderMemoryMarkdown(props.content))
</script>

<template><div class="memory-markdown" v-html="rendered" /></template>

<style scoped>
.memory-markdown{font-size:14px;line-height:1.8;overflow-wrap:anywhere;color:var(--text)}.memory-markdown :deep(p){margin:10px 0}.memory-markdown :deep(h1){font-size:21px;margin:22px 0 12px}.memory-markdown :deep(h2){font-size:18px;margin:20px 0 10px}.memory-markdown :deep(h3){font-size:15px;margin:18px 0 8px}.memory-markdown :deep(h4),.memory-markdown :deep(h5),.memory-markdown :deep(h6){font-size:14px;margin:14px 0 8px}.memory-markdown :deep(ul),.memory-markdown :deep(ol){padding-left:24px;margin:10px 0}.memory-markdown :deep(li){margin:4px 0}.memory-markdown :deep(blockquote){padding:4px 14px;margin:12px 0;border-left:3px solid var(--border);color:var(--text-dim)}.memory-markdown :deep(code){font:12px/1.7 var(--mono);background:var(--bg);padding:2px 4px;border-radius:4px}.memory-markdown :deep(pre){margin:12px 0;padding:14px;background:var(--bg);border:1px solid var(--border);border-radius:6px;overflow:auto}.memory-markdown :deep(pre code){padding:0;background:none}.memory-markdown :deep(table){display:block;max-width:100%;overflow:auto;border-collapse:collapse;margin:12px 0;font-size:12px}.memory-markdown :deep(th),.memory-markdown :deep(td){padding:8px 10px;border:1px solid var(--border);text-align:left}.memory-markdown :deep(a){color:var(--primary);text-decoration:underline}.memory-markdown :deep(hr){border:0;border-top:1px solid var(--border);margin:18px 0}.memory-markdown :deep(.markdown-image){color:var(--text-dim);font-size:12px}
</style>
