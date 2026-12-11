<script setup lang="ts">
import { computed } from 'vue'
import MemoryMarkdown from './MemoryMarkdown.vue'
const props = defineProps<{ payload: Record<string, unknown> }>()
const object = (value: unknown): Record<string, unknown> => value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {}
const messages = computed(() => Array.isArray(props.payload.messages) ? props.payload.messages.map(object) : [])
const blocks = (content: unknown) => typeof content === 'string' ? [{ type: 'text', text: content }]
  : Array.isArray(content) ? content.map(object) : content == null ? [] : [{ value: content }]
const pretty = (value: unknown) => JSON.stringify(value, null, 2)
const parameters = computed(() => Object.fromEntries(Object.entries(props.payload).filter(([key]) => !['system', 'messages', 'tools'].includes(key))))
</script>

<template>
  <div class="request-context">
    <section v-if="payload.system != null" class="context-message"><h3>system</h3><template v-for="(block, index) in blocks(payload.system)" :key="index"><MemoryMarkdown v-if="typeof block.text === 'string'" :content="block.text" /><pre v-else>{{ pretty(block) }}</pre></template></section>
    <section v-for="(message, index) in messages" :key="index" class="context-message">
      <h3>{{ index + 1 }}. {{ message.role || 'message' }}<small v-if="message.tool_call_id"> · {{ message.tool_call_id }}</small></h3>
      <template v-for="(block, blockIndex) in blocks(message.content)" :key="blockIndex"><MemoryMarkdown v-if="typeof block.text === 'string'" :content="block.text" /><pre v-else>{{ pretty(block) }}</pre></template>
      <pre v-if="Object.keys(message).some(key => !['role', 'content'].includes(key))" class="message-data">{{ pretty(Object.fromEntries(Object.entries(message).filter(([key]) => !['role', 'content'].includes(key)))) }}</pre>
    </section>
    <section v-if="payload.tools != null" class="context-message"><h3>工具定义 · {{ Array.isArray(payload.tools) ? payload.tools.length : '—' }}</h3><pre>{{ pretty(payload.tools) }}</pre></section>
    <section v-if="Object.keys(parameters).length" class="context-message"><h3>请求参数</h3><pre>{{ pretty(parameters) }}</pre></section>
    <p v-if="!messages.length && payload.system == null" class="context-empty">本次请求没有消息正文。</p>
  </div>
</template>

<style scoped>
.context-message+.context-message{margin-top:24px;border-top:1px solid var(--border);padding-top:16px}h3{font:600 12px/1.7 var(--mono);margin:0 0 12px;overflow-wrap:anywhere}h3 small{font-size:10px;font-weight:400;color:var(--text-dim)}pre{font:11px/1.8 var(--mono);white-space:pre-wrap;overflow-wrap:anywhere}.message-data{margin-top:12px;background:var(--bg);padding:8px}.context-empty{color:var(--text-dim);font-size:12px}
</style>
