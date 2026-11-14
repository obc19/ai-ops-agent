<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { api, chatStream, severityClass, statusLabel } from '../api'

interface Card {
  type: string
  title: string
  data: any
}

interface Msg {
  id: string
  role: string
  text: string
  cards: Card[]
  toolName?: string
  streaming?: boolean
  at?: string
}

const sessions = ref<any[]>([])
const currentId = ref('')
const messages = ref<Msg[]>([])
const input = ref('')
const busy = ref(false)
const error = ref('')
const switchState = ref<any>(null)
const thread = ref<HTMLElement | null>(null)

// 写操作不直接发：先确认，避免"手滑批了一条生产变更"
const pendingCommand = ref('')
const pendingHint = ref('')
let controller: AbortController | null = null

const QUICK = [
  { label: '当前态势', text: '现在什么态势' },
  { label: '最近告警', text: '看下最近的告警' },
  { label: '待审批', text: '有哪些待审批' },
  { label: '分级路由', text: '分级路由是怎么配的' },
  { label: '动作目录', text: '能做什么动作' },
  { label: '处置开关', text: '处置开关现在什么状态' }
]

const WRITE_COMMANDS = [/^通过\s/, /^批准\s/, /^驳回\s/, /^拒绝\s/, /^执行\s/]

const switchText = computed(() => {
  const s = switchState.value
  if (!s) return '处置开关：未知'
  if (!s.enabled && !s.shadow) return '自动处置：已关闭'
  if (s.shadow) return `自动处置：${s.enabled ? '已开启' : '未开启'} · 影子模式（只记录不执行）`
  return '自动处置：已开启 · 真实执行'
})

const switchClass = computed(() => {
  const s = switchState.value
  if (!s) return 'chip'
  if (!s.enabled && !s.shadow) return 'chip chip-off'
  return s.shadow ? 'chip chip-warn' : 'chip chip-live'
})

function scrollToEnd() {
  nextTick(() => {
    if (thread.value) thread.value.scrollTop = thread.value.scrollHeight
  })
}

watch(() => messages.value.length, scrollToEnd)
watch(
  () => messages.value.map((m) => m.text.length + m.cards.length).join(','),
  scrollToEnd
)

async function loadStatus() {
  try {
    switchState.value = await api.remediationSwitch()
  } catch {
    switchState.value = null
  }
}

async function loadSessions() {
  const resp = await api.chatSessions()
  sessions.value = resp.items || []
}

async function newSession(alertId = '') {
  const session = await api.chatCreateSession(alertId)
  await loadSessions()
  await openSession(session.id)
}

async function openSession(id: string) {
  currentId.value = id
  const resp = await api.chatMessages(id)
  messages.value = (resp.items || []).map(toMsg)
  scrollToEnd()
}

function toMsg(raw: any): Msg {
  return {
    id: raw.id,
    role: raw.role,
    text: raw.text || '',
    cards: raw.cards || [],
    at: raw.at
  }
}

function needsConfirm(text: string): boolean {
  const t = text.trim()
  return WRITE_COMMANDS.some((re) => re.test(t))
}

function confirmHint(text: string): string {
  const t = text.trim()
  if (/^驳回|^拒绝/.test(t)) return '驳回后该处置单作废，需要重新发起。确认驳回？'
  if (/^执行/.test(t)) return '确认执行该处置？执行结果会写审计，失败会自动回滚。'
  return '确认通过审批？参数哈希已冻结，通过后按有效期生效。'
}

async function submit(text: string) {
  const content = text.trim()
  if (!content || busy.value || !currentId.value) return
  if (needsConfirm(content)) {
    pendingCommand.value = content
    pendingHint.value = confirmHint(content)
    return
  }
  await run(content)
}

async function confirmPending() {
  const command = pendingCommand.value
  pendingCommand.value = ''
  pendingHint.value = ''
  if (command) await run(command)
}

function cancelPending() {
  pendingCommand.value = ''
  pendingHint.value = ''
}

async function run(content: string) {
  busy.value = true
  error.value = ''
  messages.value.push({ id: `local-u-${Date.now()}`, role: 'user', text: content, cards: [] })
  const draft: Msg = {
    id: `local-a-${Date.now()}`,
    role: 'assistant',
    text: '',
    cards: [],
    streaming: true
  }
  messages.value.push(draft)
  controller = new AbortController()
  try {
    await chatStream(
      currentId.value,
      content,
      {
        onEvent: (event, data) => {
          if (event === 'tool' && data) {
            draft.toolName = data.read_only ? data.name : `${data.name} · 写入`
          } else if (event === 'token' && data) {
            draft.text += data.text || ''
          } else if (event === 'card' && data) {
            draft.cards.push(data)
          } else if (event === 'done' && data) {
            draft.id = data.id || draft.id
            draft.text = data.text || draft.text
            draft.cards = data.cards || draft.cards
            draft.toolName = ''
          }
        }
      },
      controller.signal
    )
  } catch (e: any) {
    if (e?.name === 'AbortError') draft.text += '\n（已中断）'
    else error.value = e.message || String(e)
  } finally {
    draft.streaming = false
    busy.value = false
    controller = null
    loadSessions()
    loadStatus()
    scrollToEnd()
  }
}

function stop() {
  controller?.abort()
}

function send() {
  const text = input.value
  input.value = ''
  submit(text)
}

function chip(text: string) {
  submit(text)
}

function onKeydown(event: KeyboardEvent) {
  if (event.key === 'Enter' && !event.shiftKey) {
    event.preventDefault()
    send()
  }
}

function riskClass(level?: string): string {
  if (level === 'L3') return 'tag p0'
  if (level === 'L2') return 'tag p1'
  if (level === 'L1') return 'tag ok'
  return 'tag gray'
}

/** 卡片里的 target 有时是对象（动作卡），有时是字符串（待审批卡），统一成一行。 */
function targetText(target: any): string {
  if (!target) return '-'
  if (typeof target === 'string') return target
  const name = target.name || target.instance || '-'
  return target.namespace ? `${target.namespace} / ${name}` : String(name)
}

function stateClass(state?: string): string {
  if (state === 'succeeded' || state === 'resolved' || state === 'approved') return 'tag ok'
  if (state === 'failed' || state === 'rejected' || state === 'blocked') return 'tag p0'
  if (state === 'pending_approval') return 'tag p1'
  return 'tag gray'
}

function sparkline(points: any[]): string {
  if (!points || points.length < 2) return ''
  const values = points.map((p) => Number(p.value) || 0)
  const min = Math.min(...values)
  const max = Math.max(...values)
  const span = max - min || 1
  return values
    .map((v, i) => {
      const x = (i / (values.length - 1)) * 100
      const y = 28 - ((v - min) / span) * 24
      return `${x.toFixed(2)},${y.toFixed(2)}`
    })
    .join(' ')
}

function copy(text: string) {
  navigator.clipboard?.writeText(text).catch(() => undefined)
}

onMounted(async () => {
  try {
    await loadStatus()
    await loadSessions()
    if (sessions.value.length) await openSession(sessions.value[0].id)
    else await newSession()
  } catch (e: any) {
    error.value = e.message || String(e)
  }
})
</script>

<template>
  <div class="chat">
    <aside class="chat-side">
      <button class="btn-primary" @click="newSession()">+ 新建会话</button>
      <div v-if="switchState" :class="switchClass" style="margin: 10px 0 4px">{{ switchText }}</div>
      <div class="chat-side-title">会话</div>
      <div class="chat-sessions">
        <div
          v-for="s in sessions"
          :key="s.id"
          :class="['chat-session', s.id === currentId ? 'active' : '']"
          @click="openSession(s.id)"
        >
          <div class="title">{{ s.title || '新会话' }}</div>
          <div class="meta">
            {{ s.turn_count }} 轮 · {{ s.actor }}
            <span v-if="s.anchor?.target"> · {{ s.anchor.target }}</span>
          </div>
        </div>
        <div v-if="!sessions.length" class="empty" style="padding: 12px 0">还没有会话</div>
      </div>
      <div class="chat-side-title">快捷指令</div>
      <div class="chat-chips">
        <button v-for="q in QUICK" :key="q.text" class="chip-btn" @click="chip(q.text)">
          {{ q.label }}
        </button>
      </div>
    </aside>

    <section class="chat-main">
      <div class="chat-thread" ref="thread">
        <div v-for="m in messages" :key="m.id" :class="['msg', `msg-${m.role}`]">
          <div class="msg-role">
            <span v-if="m.role === 'user'">我</span>
            <span v-else-if="m.role === 'system'">系统</span>
            <span v-else>AIOps</span>
            <span v-if="m.toolName" class="mono tool-tag">{{ m.toolName }}</span>
            <span v-if="m.at" class="muted" style="margin-left: auto">{{ m.at }}</span>
          </div>

          <div v-if="m.text" class="msg-text">{{ m.text }}<span v-if="m.streaming" class="caret">▍</span></div>
          <div v-else-if="m.streaming" class="msg-text muted">正在查询…</div>

          <!-- 卡片：每类都给"能不能动手"的明确信息 -->
          <div v-for="(c, i) in m.cards" :key="`${m.id}-${i}`" :class="['card-mini', `card-${c.type}`]">
            <div class="card-mini-head">
              <strong>{{ c.title }}</strong>
              <span v-if="c.data?.risk?.level || c.data?.risk" :class="riskClass(c.data?.risk?.level || c.data?.risk)">
                {{ c.data?.risk?.level || c.data?.risk }} {{ c.data?.risk?.label || '' }}
              </span>
              <span v-if="c.data?.state" :class="stateClass(c.data.state)">{{ c.data.state }}</span>
            </div>

            <!-- 结论卡 -->
            <template v-if="c.type === 'conclusion'">
              <div v-if="c.data.root_cause" class="kv"><span>根因</span><div>{{ c.data.root_cause }}</div></div>
              <div v-if="c.data.confidence !== undefined" class="kv">
                <span>置信度</span>
                <div>
                  <div class="bar"><i :style="{ width: `${Math.min(100, (c.data.confidence || 0) * 100)}%` }" /></div>
                  <span class="mono">{{ Number(c.data.confidence).toFixed(2) }}</span>
                  <span class="muted"> · {{ c.data.status }}</span>
                </div>
              </div>
              <div v-if="c.data.suggestion?.length" class="kv">
                <span>建议</span>
                <div>
                  <div v-for="(s, k) in c.data.suggestion" :key="k">· {{ s }}</div>
                </div>
              </div>
              <div v-if="c.data.fragments?.length" class="kv">
                <span>子分析</span>
                <div>
                  <div v-for="(f, k) in c.data.fragments" :key="k" class="muted">
                    {{ f.agent }}（{{ Number(f.confidence).toFixed(2) }}）：{{ f.conclusion }}
                  </div>
                </div>
              </div>
            </template>

            <!-- 证据卡 -->
            <template v-else-if="c.type === 'evidence'">
              <div v-if="c.data.summary" class="kv"><span>摘要</span><div>{{ c.data.summary }}</div></div>
              <div v-if="c.data.latest !== undefined" class="kv">
                <span>最新值</span>
                <div>
                  <strong>{{ c.data.latest }}{{ c.data.unit || '' }}</strong>
                  <span class="muted"> · 判定 {{ c.data.level }}</span>
                  <span class="muted" v-if="c.data.instance"> · {{ c.data.instance }}</span>
                </div>
              </div>
              <svg v-if="c.data.points?.length" class="spark" viewBox="0 0 100 32" preserveAspectRatio="none">
                <polyline :points="sparkline(c.data.points)" fill="none" stroke="#2f6fed" stroke-width="1.4" />
              </svg>
              <div v-if="c.data.threshold" class="kv muted">
                <span>阈值</span>
                <div>warning {{ c.data.threshold.warning }} / critical {{ c.data.threshold.critical }}</div>
              </div>
              <div v-if="c.data.action_hint" class="kv"><span>对应动作</span><div>{{ c.data.action_hint }}</div></div>
              <div v-if="c.data.promql_template" class="kv">
                <span>查询</span>
                <div class="mono clamp">{{ c.data.promql_template }}</div>
              </div>
              <div v-if="c.data.detail" class="muted clamp">{{ c.data.detail }}</div>
            </template>

            <!-- 动作卡 / 审批卡：必须带影响面与回滚方式 -->
            <template v-else-if="c.type === 'action' || c.type === 'approval'">
              <div v-if="c.data.action_name || c.data.action" class="kv">
                <span>动作</span><div>{{ c.data.action_name || c.data.action }}</div>
              </div>
              <div v-if="c.data.target" class="kv">
                <span>对象</span>
                <div class="mono">{{ targetText(c.data.target) }}</div>
              </div>
              <div v-if="c.data.risk_reason || c.data.reasons" class="kv">
                <span>定级理由</span>
                <div>{{ c.data.risk_reason || (c.data.reasons || []).join('；') }}</div>
              </div>
              <div v-if="c.data.diff?.length" class="kv">
                <span>将变更</span>
                <div>
                  <div v-for="(d, k) in c.data.diff" :key="k" class="mono diff-row">
                    <span class="muted">{{ d.path }}</span>
                    <span class="before">{{ d.before }}</span>
                    <span>→</span>
                    <span class="after">{{ d.after }}</span>
                  </div>
                </div>
              </div>
              <div v-if="c.type === 'approval'" class="kv">
                <span>审批信息</span>
                <div class="mono">
                  申请人 {{ c.data.applicant }} · 哈希 {{ (c.data.params_hash || '').slice(0, 12) }} ·
                  有效期 {{ c.data.expires_in }}s
                </div>
              </div>
              <div v-if="c.type === 'approval' && c.data.remediation_id" class="row" style="margin-top: 8px">
                <button class="btn-primary" @click="submit(`通过 ${c.data.remediation_id}`)">批准</button>
                <button @click="submit(`驳回 ${c.data.remediation_id}`)">驳回</button>
                <span class="muted mono">{{ c.data.remediation_id }}</span>
              </div>
            </template>

            <!-- 执行进度 -->
            <template v-else-if="c.type === 'progress'">
              <div v-if="c.data.verify" class="kv">
                <span>验证</span>
                <div>{{ c.data.verify.passed ? '通过' : '未通过' }} · {{ c.data.verify.detail }}</div>
              </div>
              <div v-if="c.data.rollback" class="kv">
                <span>回滚</span>
                <div>{{ c.data.rollback.attempted ? (c.data.rollback.ok ? '已回滚' : '回滚失败') : '未触发' }}</div>
              </div>
              <div v-if="c.data.error" class="error" style="margin: 8px 0 0">{{ c.data.error }}</div>
              <div v-if="c.data.steps?.length" class="steps">
                <div v-for="(s, k) in c.data.steps" :key="k" class="step">
                  <span :class="s.ok ? 'dot-ok' : 'dot-bad'">●</span>
                  <span class="mono">{{ s.name }}</span>
                  <span class="muted">{{ s.detail }}</span>
                </div>
              </div>
              <div v-if="c.data.next" class="muted" style="margin-top: 6px">{{ c.data.next }}</div>
            </template>

            <!-- 操作单 -->
            <template v-else-if="c.type === 'manual'">
              <pre class="cmd">{{ (c.data.commands || []).join('\n') }}</pre>
              <div class="row" style="margin-top: 6px">
                <button @click="copy((c.data.commands || []).join('\n'))">复制命令</button>
                <span class="muted">{{ c.data.warning }}</span>
              </div>
            </template>

            <!-- 报告 / 列表 -->
            <template v-else-if="c.type === 'report'">
              <template v-if="c.data.rows?.length">
                <table>
                  <thead>
                    <tr><th>级别</th><th>对象</th><th>指标</th><th>状态</th><th>摘要</th></tr>
                  </thead>
                  <tbody>
                    <tr v-for="r in c.data.rows" :key="r.id">
                      <td><span :class="severityClass(r.severity)">{{ r.severity }}</span></td>
                      <td>{{ r.target }}</td>
                      <td class="mono">{{ r.metric }}</td>
                      <td>{{ statusLabel(r.status) }}</td>
                      <td class="muted clamp">{{ r.summary }}</td>
                    </tr>
                  </tbody>
                </table>
              </template>
              <template v-else>
                <div v-if="c.data.alerts" class="kv">
                  <span>未关闭告警</span>
                  <div>
                    P0 {{ c.data.alerts.P0 || 0 }} · P1 {{ c.data.alerts.P1 || 0 }} · P2 {{ c.data.alerts.P2 || 0 }}
                  </div>
                </div>
                <div v-if="c.data.pending_approvals !== undefined" class="kv">
                  <span>待审批</span><div>{{ c.data.pending_approvals }} 条</div>
                </div>
                <div v-if="c.data.remediations" class="kv">
                  <span>处置</span>
                  <div>
                    共 {{ c.data.remediations.total }} · 成功 {{ c.data.remediations.succeeded }} ·
                    失败 {{ c.data.remediations.failed }}
                  </div>
                </div>
                <div v-if="c.data.switch" class="kv">
                  <span>开关</span>
                  <div>
                    {{ c.data.switch.enabled ? '开启' : '关闭' }}
                    {{ c.data.switch.shadow ? '· 影子模式' : '' }}
                  </div>
                </div>
                <div v-if="c.data.rules?.length" class="rules">
                  <div v-for="r in c.data.rules" :key="r.severity" class="rule">
                    <span :class="severityClass(r.severity)">{{ r.severity }}</span>
                    <span>{{ (r.channels || []).join(' / ') }}</span>
                    <span class="muted">{{ r.ack_sla_minutes }} 分钟内响应</span>
                    <span :class="r.allow_auto_remediation ? 'tag ok' : 'tag gray'">
                      {{ r.allow_auto_remediation ? '可自动处置' : '仅人工' }}
                    </span>
                  </div>
                </div>
                <div v-if="c.data.recent?.length" class="steps">
                  <div v-for="r in c.data.recent" :key="r.id" class="step">
                    <span :class="stateClass(r.state)">{{ r.state }}</span>
                    <span>{{ r.action }}</span>
                    <span class="muted">{{ r.target }}</span>
                  </div>
                </div>
                <pre v-if="c.data.grouped" class="mono clamp">{{ JSON.stringify(c.data.grouped, null, 1) }}</pre>
                <pre v-else-if="!c.data.rows && !c.data.alerts && !c.data.rules && !c.data.grouped && !c.data.recent"
                     class="mono clamp">{{ JSON.stringify(c.data, null, 1) }}</pre>
              </template>
            </template>

            <!-- 追问 / 错误 -->
            <template v-else-if="c.type === 'clarify'">
              <div v-for="(r, k) in c.data.reasons || []" :key="k" class="muted">· {{ r }}</div>
              <div v-if="c.data.gates?.length" class="steps">
                <div v-for="(g, k) in c.data.gates" :key="k" class="step">
                  <span :class="g.passed ? 'dot-ok' : 'dot-bad'">●</span>
                  <span class="mono">{{ g.gate }}</span>
                  <span class="muted">{{ g.detail }}</span>
                </div>
              </div>
            </template>
            <template v-else-if="c.type === 'error'">
              <!-- 标题已经说明问题，data 为空时不要补一句没有信息量的"出错了" -->
              <div v-if="c.data?.detail || c.data?.message" class="error">
                {{ c.data.detail || c.data.message }}
              </div>
            </template>
            <template v-else>
              <pre class="mono clamp">{{ JSON.stringify(c.data, null, 1) }}</pre>
            </template>
          </div>
        </div>
        <div v-if="!messages.length" class="empty">
          直接说人话就行：<br />「现在什么态势」「为什么 order-service 报 5xx」「有哪些待审批」
        </div>
      </div>

      <div v-if="error" class="error" style="margin: 0 0 10px">{{ error }}</div>

      <div v-if="pendingCommand" class="confirm">
        <div>{{ pendingHint }}</div>
        <div class="row" style="margin-top: 8px">
          <button class="btn-primary" @click="confirmPending">确认</button>
          <button @click="cancelPending">取消</button>
          <span class="mono muted">{{ pendingCommand }}</span>
        </div>
      </div>

      <div class="chat-input">
        <textarea
          v-model="input"
          :disabled="busy || !currentId"
          placeholder="问点什么，或直接下指令（例如：看下最近的告警 / 通过 rem-xxx / 执行 rem-xxx）"
          rows="2"
          @keydown="onKeydown"
        />
        <div class="chat-input-actions">
          <button v-if="busy" @click="stop">停止</button>
          <button class="btn-primary" :disabled="busy || !input.trim()" @click="send">发送</button>
        </div>
      </div>
      <div class="chat-foot muted">
        Enter 发送，Shift+Enter 换行。所有写操作都会过同一套护栏：L1 自动、L2 审批、L3 只出操作单。
      </div>
    </section>
  </div>
</template>
