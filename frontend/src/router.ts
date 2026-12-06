import { createRouter, createWebHashHistory } from 'vue-router'
import OverviewView from './views/OverviewView.vue'
import ChatView from './views/ChatView.vue'
import AlertsView from './views/AlertsView.vue'
import DiagnosesView from './views/DiagnosesView.vue'
import RemediationView from './views/RemediationView.vue'
import KnowledgeView from './views/KnowledgeView.vue'
import AuditView from './views/AuditView.vue'

export const router = createRouter({
  // 用 hash 路由，免去服务端 rewrite 配置
  history: createWebHashHistory(),
  routes: [
    { path: '/', name: 'overview', component: OverviewView, meta: { title: '总览' } },
    { path: '/chat', name: 'chat', component: ChatView, meta: { title: '对话式运维' } },
    { path: '/alerts', name: 'alerts', component: AlertsView, meta: { title: '告警' } },
    { path: '/diagnoses', name: 'diagnoses', component: DiagnosesView, meta: { title: '诊断' } },
    { path: '/remediation', name: 'remediation', component: RemediationView, meta: { title: '处置' } },
    { path: '/knowledge', name: 'knowledge', component: KnowledgeView, meta: { title: '知识库' } },
    { path: '/audit', name: 'audit', component: AuditView, meta: { title: '审计' } }
  ]
})
