<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import { api } from '../api'

const route = useRoute()

const items = ref<any[]>([])
const sw = ref<any>({})
const state = ref('')
const loading = ref(false)
const error = ref('')
const detail = ref<any>(null)
const sheet = ref<any>(null)
const busy = ref('')
const note = ref('')

const RISK_CLASS: Record<string, string> = { L0: 'ok', L1: 'p2', L2: 'p1', L3: 'p0' }
const STATE_CLASS: Record<string, string> = {
  blocked: 'p0',
  failed: 'p0',
  pending_approval: 'p1',
  approved: 'p2',
  executing: 'p2',
  verifying: 'p2',
  rolling_back: 'p2',
  succeeded: 'ok'
}

const pendingCount = computed(
  () => items.value.filter((r) => r.state === 'pending_approval').length
)
const canApprove = computed(() => detail.value?.state === 'pending_approval')
const canExecute = computed(() => detail.value?.state === 'approved')
const isBlocked = computed(() => detail.value?.state === 'blocked')
const approvalHint = computed(() => {
  const d = detail.value
  if (!d) return ''
  if (d.state === 'blocked') return '未进入审批：高危动作被拦截，只输出操作单'
  if (d.state === 'pending_approval') return '等待审批：审批人取自令牌身份，不能与申请人相同'
  if (d.state === 'draft') return '尚未提交审批'
  return '无审批记录'
})

function riskClass(level: string) {
  return RISK_CLASS[level] || 'gray'
}
function stateClass(s: string) {
  return STATE_CLASS[s] || 'gray'
}
function pretty(value: any) {
  if (value === null || value === undefined) return '—'
  return typeof value === 'string' ? value : JSON.stringify(value)
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const params: Record<string, any> = { limit: 100 }
    if (state.value) params.state = state.value
    const data = await api.remediations(params)
    items.value = data.items || []
    sw.value = data.switch || {}
  } catch (e: any) {
    error.value = e.message || String(e)
  } finally {
    loading.value = false
  }
}

async function open(item: any) {
  error.value = ''
  note.value = ''
  sheet.value = null
  try {
    detail.value = await api.remediation(item.id)
  } catch (e: any) {
    error.value = e.message || String(e)
  }
}

async function loadSheet() {
  if (!detail.value) return
  try {
    sheet.value = await api.remediationSheet(detail.value.id)
  } catch (e: any) {
    error.value = e.message || String(e)
  }
}

async function act(kind: 'approve' | 'reject' | 'execute') {
  if (!detail.value) return
  if (kind === 'reject' && !note.value.trim()) {
    error.value = '驳回必须填写理由：它会进入审计，也是后续复盘依据'
    return
  }
  busy.value = kind
  error.value = ''
  try {
    if (kind === 'approve') await api.remediationApprove(detail.value.id, note.value)
    else if (kind === 'reject') await api.remediationReject(detail.value.id, note.value)
    else await api.remediationExecute(detail.value.id)
    const id = detail.value.id
    await load()
    await open({ id })
  } catch (e: any) {
    error.value = e.message || String(e)
  } finally {
    busy.value = ''
  }
}

onMounted(async () => {
  await load()
  // 支持 ?id=rem-xxx 深链：值班把处置单链接直接发给审批人，对方打开即见详情
  const deepLink = String(route.query.id || '').trim()
  if (deepLink) await open({ id: deepLink })
})
</script>

<template>
  <div class="banner" :class="sw.enabled ? 'banner-ok' : 'banner-warn'">
    <div class="banner-head">
      <div>
        <strong>自动处置：{{ sw.enabled ? '已开启' : '未开启（影子模式）' }}</strong>
        <span class="dim">
          ｜{{ sw.shadow ? '只记录建议，不动生产' : '决策为 auto 时会真实执行' }}
        </span>
      </div>
      <span v-if="pendingCount" class="tag p1">待审批 {{ pendingCount }}</span>
    </div>
    <p class="dim">
      风险等级由「可逆性与动作固有风险」决定，不由模型置信度决定：L0 只读、L1 可回滚、
      L2 需审批、L3 一律拦截只出操作单。审批人与申请人必须是不同身份。
    </p>
  </div>

  <div class="card">
    <div class="row" style="margin-bottom: 12px">
      <select v-model="state" @change="load">
        <option value="">全部状态</option>
        <option value="pending_approval">待审批</option>
        <option value="approved">已批准</option>
        <option value="succeeded">已完成</option>
        <option value="blocked">已拦截</option>
        <option value="failed">已失败</option>
        <option value="rejected">已驳回</option>
      </select>
      <button @click="load">刷新</button>
      <div class="spacer"></div>
      <span class="muted">共 {{ items.length }} 单</span>
    </div>

    <div v-if="error" class="error">{{ error }}</div>

    <table v-if="items.length">
      <thead>
        <tr>
          <th>动作</th>
          <th>对象</th>
          <th>风险</th>
          <th>状态</th>
          <th>可回滚</th>
          <th>影子</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="r in items" :key="r.id" @click="open(r)">
          <td>{{ r.action }}</td>
          <td class="mono">{{ r.target || '—' }}</td>
          <td>
            <span :class="'tag ' + riskClass(r.risk_level)">{{ r.risk_level }}</span>
            <span class="muted" style="margin-left: 6px">{{ r.risk_label }}</span>
          </td>
          <td><span :class="'tag ' + stateClass(r.state)">{{ r.state_label }}</span></td>
          <td class="muted">{{ r.rollback }}</td>
          <td class="muted">{{ r.shadow ? '是' : '否' }}</td>
        </tr>
      </tbody>
    </table>
    <div v-else class="empty">{{ loading ? '加载中…' : '暂无处置单（开关未开启时只记录建议）' }}</div>
  </div>

  <div v-if="detail" class="card">
    <div class="row" style="margin-bottom: 10px">
      <h2 style="margin: 0">{{ detail.action_name || detail.action_id }}</h2>
      <span :class="'tag ' + riskClass(detail.risk.level)">
        {{ detail.risk.level }} {{ detail.risk.label }}
      </span>
      <div class="spacer"></div>
      <button @click="detail = null; note = ''">关闭</button>
    </div>

    <div class="row" style="margin-bottom: 10px">
      <span class="tag gray">对象 {{ detail.target.name || detail.target.instance || '—' }}</span>
      <span class="tag gray">决策 {{ detail.decision_kind }}</span>
      <span class="tag gray">申请人 {{ detail.requested_by }}</span>
      <span class="tag gray">{{ detail.requested_at }}</span>
      <span v-if="detail.shadow" class="tag p1">影子</span>
    </div>

    <div v-if="isBlocked" class="error">
      已拦截：{{ detail.risk.reason || '未通过安全闸门' }}。L3 动作只输出操作单，需人工执行。
      <div style="margin-top: 8px">
        <button @click="loadSheet">查看人工操作单</button>
      </div>
    </div>
    <p v-else class="muted" style="margin: 0 0 12px">{{ detail.risk.reason }}</p>

    <div v-if="sheet" class="sheet">
      <p class="sheet-warn">{{ sheet.warning }}</p>
      <pre class="banner-code">{{ (sheet.commands || []).join('\n') }}</pre>
    </div>

    <h3 class="sec">变更预览</h3>
    <table v-if="detail.diff.length">
      <thead>
        <tr><th>路径</th><th>变更前</th><th>变更后</th></tr>
      </thead>
      <tbody>
        <tr v-for="d in detail.diff" :key="d.path">
          <td class="mono">{{ d.path }}</td>
          <td class="mono muted">{{ pretty(d.before) }}</td>
          <td class="mono">{{ pretty(d.after) }}</td>
        </tr>
      </tbody>
    </table>
    <div v-else class="muted" style="margin-bottom: 12px">无变更预览（该动作没有可 dry-run 的差异）</div>

    <h3 class="sec">参数</h3>
    <pre class="banner-code">{{ JSON.stringify(detail.params, null, 2) }}</pre>

    <h3 class="sec">审批</h3>
    <p v-if="detail.approved_by" class="muted" style="margin: 0 0 10px">
      {{ detail.approved_by }} 于 {{ detail.approved_at }} 批准
      <span v-if="detail.approval_expires_at">（有效期至 {{ detail.approval_expires_at }}）</span>
      <br />{{ detail.approve_note }}
    </p>
    <p v-else class="muted" style="margin: 0 0 10px">{{ approvalHint }}</p>

    <div v-if="canApprove || canExecute" class="row" style="margin: 10px 0 4px">
      <input
        v-if="canApprove"
        v-model="note"
        placeholder="审批意见（驳回必填）"
        style="flex: 1; min-width: 220px"
      />
      <button
        v-if="canApprove"
        class="btn-primary"
        :disabled="!!busy"
        @click="act('approve')"
      >{{ busy === 'approve' ? '提交中…' : '通过' }}</button>
      <button v-if="canApprove" :disabled="!!busy" @click="act('reject')">
        {{ busy === 'reject' ? '提交中…' : '驳回' }}
      </button>
      <button v-if="canExecute" class="btn-primary" :disabled="!!busy" @click="act('execute')">
        {{ busy === 'execute' ? '执行中…' : '执行' }}
      </button>
      <span class="muted" style="font-size: 12px">
        {{ canApprove ? '审批人将取自当前令牌身份，不能与申请人相同' : '已批准，执行前请确认对象与参数' }}
      </span>
    </div>

    <template v-if="detail.execution">
      <h3 class="sec">执行记录</h3>
      <p class="muted" style="margin: 0 0 8px">
        通道 {{ detail.execution.provider || '—' }}
        <span v-if="detail.execution.error">｜{{ detail.execution.error }}</span>
      </p>
      <table v-if="detail.execution.steps.length">
        <thead><tr><th>步骤</th><th>结果</th><th>说明</th></tr></thead>
        <tbody>
          <tr v-for="(s, i) in detail.execution.steps" :key="i">
            <td>{{ s.name }}</td>
            <td>
              <span :class="'tag ' + (s.ok ? 'ok' : 'p0')">{{ s.ok ? '成功' : '失败' }}</span>
            </td>
            <td class="muted">{{ s.detail || s.error || '' }}</td>
          </tr>
        </tbody>
      </table>
    </template>

    <template v-if="detail.verify">
      <h3 class="sec">执行后验证</h3>
      <p class="muted" style="margin: 0 0 8px">
        <span :class="'tag ' + (detail.verify.passed ? 'ok' : 'p0')">
          {{ detail.verify.passed ? '已恢复' : '未恢复' }}
        </span>
        ｜{{ detail.verify.detail }}
      </p>
    </template>

    <h3 class="sec">状态历史</h3>
    <table v-if="detail.history.length">
      <thead><tr><th>流转</th><th>操作人</th><th>说明</th></tr></thead>
      <tbody>
        <tr v-for="(h, i) in detail.history" :key="i">
          <td class="mono">
            {{ h.from_state || '—' }} → {{ h.to_state }}
          </td>
          <td>{{ h.actor }}</td>
          <td class="muted">{{ h.note }}</td>
        </tr>
      </tbody>
    </table>
    <p class="muted" style="font-size: 12px; margin: 12px 0 0">
      处置单 {{ detail.id }}｜幂等键 {{ detail.idempotency_key || '—' }}｜更新于 {{ detail.updated_at }}
    </p>
  </div>
</template>

<style scoped>
.sec {
  font-size: 12px;
  color: var(--muted);
  font-weight: 600;
  margin: 18px 0 8px;
}
.sheet {
  margin: 10px 0 4px;
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 12px;
  background: #fafbfe;
}
.sheet-warn {
  margin: 0 0 8px;
  font-size: 12.5px;
  color: #9a3412;
}
</style>
