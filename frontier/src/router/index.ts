import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'
import ChatView from '@/views/ChatView.vue'

const routes: RouteRecordRaw[] = [
  { path: '/', name: 'chat', component: ChatView },
  { path: '/observe/:module?', name: 'observe', component: () => import('@/views/ObserveView.vue') },
  { path: '/tables', redirect: { name: 'observe', params: { module: 'conversation' } } },
  { path: '/traces', redirect: { name: 'observe', params: { module: 'trace' } } },
  { path: '/observe/perception', redirect: '/observe/trace?source=trace:perception' },
]

const router = createRouter({
  history: createWebHistory(),
  routes,
})

export default router
