<script setup lang="ts">
import { RouterLink } from 'vue-router'
import { useChatStore } from '@/stores/chat'

const chat = useChatStore()
</script>

<template>
  <header class="topbar">
    <div class="topbar-right">
      <RouterLink class="btn btn-ghost" to="/" active-class="btn-active">对话</RouterLink>
      <RouterLink class="btn btn-ghost" to="/observe/trace" active-class="btn-active">模块观察</RouterLink>
      <button class="btn btn-ghost" title="重开当前会话" @click="chat.newSession()">新会话</button>
    </div>
  </header>
</template>
