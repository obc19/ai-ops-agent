# AI 运维智能体：自动处置 · 分级告警 · 对话式运维 设计说明

| 项 | 内容 |
| --- | --- |
| 文档性质 | 产品与交互设计说明（Product & Interaction Design），非实现手册 |
| 版本 | v1.0 |
| 适用对象 | 产品 / 架构 / 前端 / 后端 / SRE 值班负责人 |
| 对应代码基线 | `ai-ops-agent` 0.7.x（采集、检测、四 Agent 编排、告警、取证工作流、RAG 已落地） |
| 本次增量 | 处置执行层（Action）、分级路由、对话式工作台（ChatOps）、**双栈支持（传统服务器 + Prometheus 统一底座）** |

---

## 0. 结论摘要

1. **定位不是"更聪明的告警系统"，而是"能动手、但有护栏的值班同事"**。它的价值锚点不是诊断准确率，而是 **MTTR 的下降幅度**与 **误动作次数的绝对可控**。
2. **自动化的边界由"可逆性"决定，不由"AI 置信度"决定**。置信度只决定"要不要建议"，可逆性决定"能不能执行"。这条原则把 90% 的落地风险挡在设计阶段。
3. **对话是入口，不是旁路**。Web 对话里触发的任何动作，与自动处置走**同一条执行网关、同一套策略、同一份审计**；否则对话界面会成为绕过护栏的后门。
4. **双栈不是扩展项，而是覆盖面问题**。以 Prometheus 为统一指标底座，K8s 与物理机/虚拟机共用同一套分级、决策与对话链路；差异只体现在**执行通道**（K8s API 与主机 Agent），不体现在判断逻辑上——一旦判断逻辑分叉，产品就会分裂成两个半成品。

---

## 1. 产品定位

### 1.1 一句话定位

> 面向**云原生与传统服务器混合**的企业运维团队，提供**以故障闭环为单位**的 AI 运维智能体：以 Prometheus 为统一指标底座，自动发现、自动分级、自动处置可逆故障，不可逆故障拦截或转审批，全过程在 Web 对话工作台里可追溯、可接管。

**双栈是本产品的必要能力，不是可选项。** 国内多数企业的真实形态是「少量 K8s + 大量虚拟机/物理机 + 中间件与数据库仍在主机上」。只为 K8s 设计的 AIOps 在订单库、老 ERP、Windows 域控、自建 Nginx 这些负载前会直接失效——而那恰恰是夜间故障的主要来源。因此本设计把「主机侧信号 + 主机侧动作」与「K8s 侧信号 + K8s 侧动作」放在同等地位，二者共用同一套分级、决策、治理与对话链路（详见第 9 章）。

### 1.2 与传统 AIOps 方案的差异

传统 AIOps（含大多数"AI 告警"产品）的能力终点是**"更准的告警"**；本方案的终点是**"已恢复的故障"**。

| 维度 | 传统 AIOps / 智能告警 | 本方案 |
| --- | --- | --- |
| 能力终点 | 告警收敛、根因推荐 | 故障闭环（含执行与验证） |
| 覆盖环境 | 以 K8s 为主，传统服务器仅作为指标附加项 | **云原生与传统服务器同一套闭环**：主机、Pod、中间件同为一级公民，且能跨栈收敛根因 |
| 人机分工 | 人判断、人执行 | 机器执行可逆动作，人审批不可逆动作 |
| 输出物 | 告警条目 | 告警 + 证据链 + 处置单（含 diff、回滚方案、验证结果） |
| 失败处理 | 无（仅通知） | 后置验证失败 → 自动回滚 → 升级人工 |
| 安全边界 | 只读，谈不上风险 | 显式风险分级 + 拦截清单 + 四人眼审批 + 全局熔断 |
| 经验沉淀 | 无或人工写 wiki | 每次闭环（含动作参数与验证结果）自动进入知识库，反哺下次决策 |
| 交互形态 | 仪表盘（人找信息） | 对话式工作台（信息找人，指令可执行） |

**差异化护城河不在模型，在三件事**：可执行的动作目录（Action Catalog）、可验证的闭环（后置验证 + 回滚）、可审计的决策链（为什么这么判、为什么敢这么动）。

### 1.3 三条不可协商的产品不变量

| 不变量 | 含义 | 违反后的后果 |
| --- | --- | --- |
| **可解释** | 任何结论必须附带证据（指标片段 / 日志行 / 事件 / 上次同类处置记录）与置信度；无证据的结论只能标为"推测"且不触发动作 | 值班人员失去信任，产品退化为噪声源 |
| **可拦截** | 高危动作在策略层**硬拒绝**，不因"AI 很确信"或"审批人点了同意"而放行 | 一次事故即导致产品被下线 |
| **可回滚** | 凡允许自动执行的动作，必须声明 `undo`；无 `undo` 者不得进入自动执行集合 | 自动处置变成"自动扩大故障" |

### 1.4 明确定位边界（不做什么）

- **不做无人值守**：P0 永远有人被叫醒，机器只负责在人来之前把损失压住。
- **不做通用 RPA / 任意脚本执行**：只执行注册在 Action Catalog 里的原子动作，禁止自由 shell、禁止 `kubectl exec`；**传统服务器同理**——不允许"SSH 上去跑一条命令"，只接受白名单动作（见 9.4）。
- **不做数据修复**：数据订正、资金调账、库表结构变更永久排除在自动执行之外。
- **不做多云网络与安全组变更**：影响半径不可评估，一律拦截。
- **不以"减少人力"为卖点**：卖点是"同一批人扛住更多故障、且夜间被叫醒的次数下降"。

---

## 2. 现状盘点与差距（基于当前代码）

| 能力域 | 现状（已实现） | 差距（本设计要补） | 主要落点 |
| --- | --- | --- | --- |
| 信号接入（云原生） | `/proc`、拨测五段、K8s API、Prometheus/ES/Jaeger 只读 | 无（够用） | `app/collectors/` |
| 信号接入（传统服务器） | 已支持 `prometheus_adapter.py` 只读 `query_range`；已支持 `/ingest/alertmanager` 消费既有告警（含 severity→P0/P1/P2 映射） | **查询集写死在 `METRIC_QUERIES` 且以 `pod` 为主键**；无 exporter 分组（node / jmx / mysqld / redis / blackbox / windows）；无 Windows 支持；无"规则单一来源"约定，易与 Prometheus 规则重复定义 | `app/collectors/queries.py`、`config/rules-detection.yaml` |
| 主机侧处置 | 无 | **无主机执行通道**（Agent / 受限 SSH）、动作目录为空、无法处理"重启服务、清磁盘、摘 LB 后端"这类主机故障 | 新增 `app/remediation/host/` |
| 异常检测 | 阈值 / 环比 / 3σ / 日志规则 / K8s 事件规则 | 无 | `app/detection/` |
| 诊断 | 四 Agent + 编排（12s/Agent，45s 预算）+ 拓扑收敛 | 单轮推理，无工具调用循环 | `app/agents/` |
| 取证 | 声明式 workflow，**刻意只读** | **无执行能力（设计选择，需在保留的前提下旁路新增）** | `app/workflows/` |
| 分级告警 | P0/P1/P2、聚合计数、P0 不抑制、冷却期 | **无按级别路由**（`alert_channels` 是全局列表）；无分层展示；无值班升级链 | `app/alerting/`、`config/aiops.yaml` |
| 告警状态机 | 触发→通知→确认→关闭 | **无处置态**（待决策/待审批/执行中/验证中/已自愈） | `app/models/enums.py` |
| 权限 | 三角色静态 Token（viewer/operator/admin） | 无法表达"申请人 ≠ 审批人"，无法按对象/命名空间授权 | `app/api/deps.py` |
| 交互 | 5 个只读视图（总览/告警/诊断/知识/审计） | **无对话入口、无动作确认、无审批界面** | `frontend/src/views/` |

**关键架构判断**：不改造 `workflows` 添加 actions。理由：现有工作流的全部安全性来自"没有写能力"这一强约束，一旦放开，配置写错就等于生产事故。**新增独立的 Remediation 子系统**，与 workflows 并列，各自持有不同的权限与信任等级。这一点必须在代码结构与 SA 权限上物理隔离。

---

## 3. 功能模块划分

### 3.1 分层总览

```
┌──────────────────────────────────────────────────────────────────┐
│  C 交互层  ChatOps 工作台（会话 / 卡片 / 审批 / 时间线）              │
├──────────────────────────────────────────────────────────────────┤
│  H 治理层  策略引擎 · 风险定级 · 审批 · 熔断 · 审计                   │
├──────────────────────────────────────────────────────────────────┤
│  A 执行层  Action Catalog · 双执行器（K8s API / 主机 Agent）          │
├──────────────────────────────────────────────────────────────────┤
│  P 决策层  分级 · 路由 · 升级 · 抑制 · 处置决策（自动/审批/拦截）      │
├──────────────────────────────────────────────────────────────────┤
│  R 认知层  四 Agent 编排 · 根因收敛 · RAG 经验                        │
├──────────────────────────────────────────────────────────────────┤
│  D 检测层  阈值 / 环比 / 3σ / 日志规则 / K8s 事件规则                 │
├──────────────────────────────────────────────────────────────────┤
│  S 接入层  Prometheus（node/jmx/blackbox）· K8s · 主机 /proc · 拨测    │
└──────────────────────────────────────────────────────────────────┘
        G 安全网关（脱敏，横切 R 与 C 的外发路径）
        K 知识层（横切 R 与 A：经验检索 / 处置回写）
        O 可观测（横切全部：审计、指标、自监控告警）
```

### 3.2 模块职责与职责边界

| 模块 | 职责（做什么） | 输入 → 输出 | **职责边界（不做什么）** |
| --- | --- | --- | --- |
| **S 接入层** | 只读采集，标准化为 Metric/Log/Trace/K8s/主机事件。**Prometheus 为统一指标底座**（node / jmx / mysqld / redis / nginx / blackbox / windows exporter），本机 `/proc` 与自建拨测仅作零依赖兜底 | 外部系统 → 标准事件 | 不判断异常、不写任何外部系统；未配置的源静默跳过；**不重复采集 Prometheus 已有的指标**，也不自建时序库 |
| **D 检测层** | 规则匹配与阈值判定，产出 `AnomalyEvent`（含 severity、对象、指标） | 事件 → 异常 | **不做根因推断**；不决定通知谁；规则只描述"异常"，不描述"怎么办" |
| **R 认知层** | 多 Agent 并行分析、拓扑收敛、根因合成，产出带证据与置信度的 `DiagnosisReport` | 异常 → 报告 | **不执行动作、不选择动作**；置信度低时如实降级为 `partial/failed`，不用模板话术掩盖 |
| **P 决策层** | 分级、路由、升级、抑制；依据"风险级 + 置信度 + 环境"产出处置决策（自动/审批/拦截/仅建议） | 报告 + 策略 → `Decision` | **不执行**；不发明动作（只能从 Catalog 选）；无匹配策略时默认"仅建议"（fail-safe） |
| **A 执行层** | 参数校验、dry-run、执行、进度上报、后置验证、失败回滚。**双执行器**：K8s API（云原生）/ 主机 Agent（传统服务器），对上暴露同一套 `ActionSpec` 契约 | `Decision` → `Execution` 记录 | **不做风险判定**（由 H 给结论）；不越权（K8s 用专用 SA + verbs 白名单，主机用 Agent 动作白名单）；不执行未注册动作；**不把执行器差异泄漏到决策层** |
| **H 治理层** | 风险定级、审批编排、熔断开关、变更窗口、审计写入 | 动作请求 → 放行/挂起/拒绝 | **不判断技术可行性**；不替人做决定；审批超时一律拒绝（fail-closed） |
| **C 交互层** | 会话编排、意图识别、卡片渲染、上下文管理、流式进度 | 用户语句 → 工具调用 → 卡片 | **不直连执行器**（必须经 H→A）；不缓存动作授权；不猜测缺失参数 |
| **K 知识层** | 经验语义检索；闭环后回写（问题/动作参数/验证结果） | 查询 ↔ 经验条目 | 不存原文敏感数据（入库前脱敏）；不自动"学习"未确认的处置 |
| **G 安全网关** | 外发前脱敏，失败则拦截并自告警 | 待外发内容 → 脱敏内容 | 不改动内部数据；不判断内容对错 |
| **O 可观测** | 决策链审计、执行指标、工具自监控 | 全链路事件 → 审计库/指标 | 审计记录不可由业务代码删改 |

### 3.3 关键架构决策（ADR 摘要）

| # | 决策 | 理由 | 代价 |
| --- | --- | --- | --- |
| ADR-1 | 取证 workflows 保持永久只读，执行能力落在独立 Remediation 子系统 | 保住"工作流配置错误不可能改坏生产"的强保证 | 两套 Provider 体系，代码量增加 |
| ADR-2 | 执行决策与执行动作分离（P 决策 → H 治理 → A 执行） | 风险判定集中一处，可单点审计与灰度 | 多一跳调用，链路变长 |
| ADR-3 | 执行器使用独立 ServiceAccount，与只读采集 SA 分离 | 采集侧被攻破不等于能改生产；按 namespace 限权 | 部署清单与权限维护成本上升 |
| ADR-4 | LLM 只产出"意图 + 参数建议"，不直接调用执行接口 | 模型不可信，需要确定性中间层做校验 | 对话多轮时需显式工具契约 |
| ADR-5 | 传统服务器默认走**主机 Agent**，不以 SSH 为主要执行通道 | SSH 自由命令等于把 RCE 能力交给模型和配置文件；Agent 只接收 `action_id` + 结构化参数，可在本地做二次校验 | 需部署与版本管理；存量机仍需受限 SSH 兜底 |
| ADR-6 | 指标以 Prometheus 为**单一事实来源**，本工具不落时序库 | 避免双份指标与"两边对不上"的扯皮；企业已有 Prometheus 时零迁移、零新增采集 | 无 Prometheus 的小环境只能靠 `/proc` + 拨测兜底，能力有损且必须如实标注 |

---

## 4. 分级告警模型

### 4.1 分级维度

现有实现只有 `severity` 单字段（P0/P1/P2）。建议**保留三级**（不新增 P3，避免 enum、规则文件、前端、策略全线改动），改用三个维度共同定级，并在告警对象上补齐两个字段：

| 维度 | 说明 | 取值 |
| --- | --- | --- |
| **影响面**（impact） | 受影响的对象与用户比例 | 全站 / 核心链路 / 单服务 / 单实例 |
| **紧迫度**（urgency） | 恶化速度与 SLO 剩余预算 | 分钟级耗尽 / 小时级 / 趋势性 |
| **可自愈性**（recoverability） | 是否存在可逆的标准动作 | 有 L1 动作 / 仅有 L2 / 无 |

定级规则（可配置，写在 `rules-detection.yaml` 的 `severity_matrix`）：

| 影响面 × 紧迫度 | 有 L1 可逆动作 | 仅 L2 | 无动作 |
| --- | --- | --- | --- |
| 全站 / 核心链路 × 分钟级 | **P0**（可自动止血，但必须同时叫人） | P0 + 审批 | P0 + 人工 |
| 核心链路 × 小时级 | P1（自动） | P1 + 审批 | P1 |
| 单服务降级 | P1 / P2 | P2 + 审批 | P2 |
| 单实例 / 趋势性 | P2（仅记录 + 建议） | P2 | P2 |

> 分级只影响"**谁被打扰、多快、能不能自动动**"，不影响"是否诊断"。诊断对所有级别一视同仁。

### 4.2 分级路由矩阵

现在 `alert_channels` 是一个全局逗号列表，四个渠道对所有级别同等轰炸——这是告警疲劳的根因。改为按级别路由（`config/routing.yaml`）：

| 级别 | 渠道 | 责任人 | 响应时限 | 重复通知 | 未响应升级 |
| --- | --- | --- | --- | --- | --- |
| **P0** | 电话/短信 + IM 群 @值班 + Web 强提醒 | 当班主值 + 备份 + 主管 | 5 min | 每 5 min 重发，直至 `confirmed` | 15 min 未确认 → 升级主管；30 min → 升级技术负责人 |
| **P1** | IM 群 @值班 + Web | 当班主值 | 15 min | 每 15 min | 30 min 未确认 → 按 P0 路由重发 |
| **P2** | Web 工作台 + 每日摘要 | 模块 owner（异步） | 4 h（工作时间） | 不重复，只累加 count | 不升级，转周报 |
| 静默观察 | 仅入库与趋势图 | 无 | — | 无 | 无 |

约束（与现有实现的对齐）：
- 保持 **P0 不参与抑制**（现 `Severity.suppressible`）与聚合窗口（现 `alert_group_window=300s`）、冷却期（`alert_cooldown=300s`）。
- 升级只能升不能降；同一 `group_key` 内出现更高级别 → 提级并立即重发（现 `AlertPolicy.register` 已有该分支，只需把渠道选择从"全局"改为"按级别"）。
- 路由失败（渠道全挂）→ 落 Web 并生成 P1 自监控告警，不得静默丢弃。

### 4.3 分层展示（解决"看不完"）

告警在工作台按三级信息密度分层，**默认首屏只出现需要人决策的东西**：

1. **态势条（L0，常驻顶部）**：一行结论——"当前 P0×1、P1×3、自动处置中×2、待你审批×1"。只放计数与最短跳转。
2. **决策队列（L1，首屏主体）**：只列 **P0/P1 未确认** + **待审批** + **执行中**。P2 折叠进"待观察"，默认不占屏。按"影响面 × 等待时长"排序，不按时间倒序（时间倒序会让人先看最新的、忽略最严重的）。
3. **详情抽屉（L2）**：单条告警的完整证据链——异常曲线、命中规则、三个 Agent 结论、取证结果、拓扑位置、历史同类处置、可执行动作卡。

> 设计取舍：不做"全量告警列表"作为首页。全量列表是监控系统的形态，不是**值班决策界面**的形态。完整列表仍然保留在"告警"页供检索与复盘。

---

## 5. 关键流程

### 5.1 端到端闭环（七步）

```
① 发现            ② 分级            ③ 诊断
采集(10s轮询)  →  影响面×紧迫度   →  四Agent并行 + 取证 + RAG
                      ↓ severity          ↓ 证据 + 置信度
                  路由矩阵            ④ 处置决策（P层）
                                           ├── 风险 L0/L1 且护栏全过 → 自动执行
                                           ├── 风险 L2          → 挂起待审批
                                           ├── 风险 L3          → 拦截，仅出操作单
                                           └── 置信度不足/无匹配动作 → 仅建议
                                                 ↓
⑤ 执行（A层）  前置校验 → dry-run diff → 执行 → 流式进度
                                                 ↓
⑥ 验证（A层）  观察窗 ≤5min：指标回归 + 拨测恢复 + 无新 P0
                    ├── 通过 → 告警转「已自愈」，工单关闭
                    └── 失败 → 自动回滚 → 升级 P0 + 转人工
                                                 ↓
⑦ 闭环（K层）  人工确认处置有效 → 经验入库（含动作参数与验证指标）→ 供下次决策
```

### 5.2 双状态机

现有 `AlertStatus`（触发/通知/确认/关闭）只能表达"告警生命周期"，表达不了"处置生命周期"。**新增独立的处置单状态机**，与告警状态机通过 `alert_id` 关联，不合并（合并会让告警状态语义过载）：

**告警状态机（保持，微调）**
`triggered → notified → confirmed(处置中) → resolved`，新增 `auto_healing`（自愈中）作为 `notified` 的分支态，自愈成功回 `resolved` 并标注 `resolved_by=system`。

**处置单（Remediation）状态机（新增）**
```
draft ──plan──> pending_approval ──approve──> approved ──start──> executing
  │                   │                                            │
  │                   └──reject/timeout──> rejected                ├──ok──> verifying
  │                                                                │          ├─pass─> succeeded
  └──blocked(策略拦截)                                              │          └─fail─> rolling_back ─> failed
                                                                   └──error──> failed
```
非法流转一律 409（沿用 `InvalidTransition` 的风格），每次流转写 `StatusChange` + 审计。

### 5.3 处置决策流程（P 层判定顺序）

判定**必须短路**，顺序即优先级，前一步给出结论就不再往下走：

1. **环境闸门**：目标是否 `prod`？是否处于发布冻结期/大促窗口？→ 命中则 L1 一律升级为需审批。
2. **动作闸门**：动作是否在 Catalog？是否属 L3 拦截清单？→ 拦截清单命中直接 `blocked`，**不进入审批**。
3. **可逆性闸门**：动作是否声明 `undo`？无 `undo` → 只能 `blocked` 或 `pending_approval`（永不自动）。
4. **置信度闸门**：`report.status == ok` 且 `confidence ≥ 0.75` 且根因唯一（非多候选）→ 通过；否则 → 仅建议。
5. **护栏闸门**：爆炸半径、速率、并发、幂等键、前置校验 → 任一不过 → 降级为审批或仅建议。

> 顺序的含义：**先问"该不该动"，再问"AI 有多确信"。** 反过来写是大多数自动化产品出事的写法。

### 5.4 四条关键时序

| 场景 | 时序要点 | 失败兜底 |
| --- | --- | --- |
| 自动止血成功 | 决策(≤3s) → 执行(≤60s) → 验证(≤5min) → 自愈关闭 + IM 静默记录（不打扰人） | 验证超时视为失败 |
| 审批通过 | 挂起 → 推送审批卡（含参数哈希）→ 人批准 → 执行 | 审批 10 min 过期 → 自动驳回，需重新申请 |
| 审批拒绝/超时 | 转人工处置，处置单 `rejected`，告警保持 `notified` 并要求 `confirmed` | — |
| 执行失败 | 执行器捕获 → 回滚 → 回滚成功则 `failed`，回滚失败则 **P0 双发**（业务 + 工具自身）+ 升级人工 | 回滚失败必须电话级通知 |

---

## 6. 自动化处置子系统（核心增量）

### 6.1 动作目录（Action Catalog）

两级结构，均由配置声明，代码不硬编码：

**原子动作（Action）**——最小可执行单元，一个动作 = 一次确定性的 API 调用 + 一个 `undo`。

| 风险级 | 示例 | 默认处置 |
| --- | --- | --- |
| **L0 只读** | 查 Pod 状态、拉日志、查最近发布、查拓扑、查历史处置 | 无条件自动（本来就是取证） |
| **L1 低危可逆** | K8s：重启单个 Pod、摘除单实例流量、扩容 +1 副本、重置连接池<br>主机：重启单个 systemd 单元、清理 `/tmp` 与过期日志、日志轮转、释放僵尸进程、摘除单个 LB 后端 | **自动执行**（护栏全过时） |
| **L2 中危** | K8s：滚动重启整个 Deployment、副本数翻倍、回滚上一版本、调整限流阈值<br>主机：重启承载多实例的中间件服务、扩容数据盘并挂载、调整内核 `somaxconn` 类运行参数 | **必须审批**（生产环境双人复核） |
| **L3 高危/不可逆** | K8s：删除/重建资源、缩容至 0、改 NetworkPolicy/安全组、跨集群操作<br>主机：`reboot`、改内核启动参数/`fstab`、防火墙与路由变更、DB 主从切换、DB 结构与数据变更、批量（>N 台） | **永久拦截**，只产出操作单（含命令与影响面），由人执行 |

**剧本（Runbook）**——原子动作的有序组合 + 分支条件，例如"CrashLoop 处置"：`查崩溃日志 → 若镜像拉取失败则改镜像 tag（L2）→ 否则重启 Pod（L1）→ 验证就绪`。传统环境同理，"磁盘告警处置"：`查 du → 若 /var/log 占比 >60% 则日志轮转（L1）→ 否则列出大文件并出操作单（L3，删数据永不自动）→ 复查使用率`。剧本的**风险级取所有步骤的最大值**，任一步骤为 L2 则整条剧本需审批。剧本允许跨栈编排（如"扩副本 → 摘 LB 后端 → 重启主机上的 DB 连接池"），但跨栈不降低风险级，只增加 dry-run 的展示要求。

### 6.2 风险定级规则

不用单一分数（不可解释），用**四要素取最大值 + 可逆性修正**：

```
base   = max( 动作固有风险, 环境放大器, 半径放大器 )
risk   = base 上调一级 if 无 undo ；下调一级 if 仅在灰度/预发环境
```

| 要素 | 取值示例 |
| --- | --- |
| 动作固有风险 | 重启 Pod / 单个 systemd 单元=1，滚动重启 / 重启多实例中间件=2，回滚版本=2，删资源 / `reboot`=3 |
| 环境放大器 | prod=+1，staging=0，dev=-1 |
| 半径放大器 | 单实例=0，单服务=+1，命名空间 / 主机组=+1，集群 / 整机房=+2 |

定级结果 **必须回显在动作卡上**并附一句人话理由（"该动作会重启 order-service 全部 3 个副本，属中危，需审批"），不可只显示 `risk=2`。

### 6.3 护栏清单（13 条，缺一不可）

| # | 护栏 | 默认值 | 违反后果 |
| --- | --- | --- | --- |
| 1 | 动作白名单 | 仅 Catalog 内 `action_id` | 拒绝 |
| 2 | 参数校验 | 目标须匹配命名空间/标签白名单，禁通配符 `*` | 拒绝 |
| 3 | 爆炸半径 | 单次 ≤ 影响 1 个服务 或 ≤ 3 个实例 | 降级为审批 |
| 4 | 速率与并发 | 同对象 10 min 内 ≤1 次；全局并发 ≤2 | 排队或拒绝 |
| 5 | 变更窗口 | 发布冻结期、大促、财务结账期禁止 L1 | 降级为审批 |
| 6 | 前置校验 | 置信度 ≥0.75、根因唯一、目标健康、无进行中的发布 | 降级为仅建议 |
| 7 | 最小权限 | K8s：专用 SA，verbs 白名单（按动作细分），namespace 限定；主机：Agent 动作白名单 + 受限 SSH 的命令白名单 | 拒绝（403 记审计） |
| 8 | dry-run | 先输出将变更的对象 diff（如 `replicas: 2 → 3`） | 无 diff 不得执行 |
| 9 | 幂等键 | `alert_id + action_id + target`，同一故障周期只执行一次 | 重复请求直接返回上次结果 |
| 10 | 后置验证 | 观察窗 ≤5 min：原指标回归 + 拨测恢复 + 无新增 P0 | 触发回滚 |
| 11 | 回滚契约 | 每个 L1/L2 动作必须声明 `undo` 与回滚超时 | 无 `undo` 不得自动 |
| 12 | 全局熔断 | 控制台一键 `remediation_enabled=false`，默认**关闭**（观察期） | 所有动作转仅建议 |
| 13 | 双签校验 | 服务端策略与执行端（K8s SA / 主机 Agent）各自独立校验目标、半径、参数，两侧都放行才执行 | 拒绝，且 Agent 侧留独立审计 |

> 第 12 条是落地策略的关键：**新部署默认不自动动手**。团队必须先跑够"影子模式"（只记录"如果自动执行会做什么"）并核对准确率，才允许打开开关。这把"上线第一天就自动重启生产"的风险直接消除。

### 6.4 审批模型

| 项 | 规则 |
| --- | --- |
| 角色 | 申请人（operator/触发者）与审批人（approver）**必须不同人**（四人眼原则） |
| 审批内容 | 参数快照 + 参数哈希，批准即冻结；执行时哈希不符则拒绝执行 |
| 复核要求 | prod 环境 L2 → 需 1 名审批人 + 1 名复核人（可由 admin 单人代批并记异常审计） |
| 有效期 | 审批通过后 10 min 内未执行自动失效 |
| 超时策略 | 审批挂起 10 min 无人处理 → 自动驳回（fail-closed），不默认放行 |
| 可追溯 | 审批理由为必填（自由文本），进审计与处置单 |
| 移动端 | 允许 P0 场景单手快速审批，但需二次生物/密码验证 |

### 6.5 执行器契约（Provider 接口）

```
describe() -> ActionSpec        # 风险要素、参数 schema、影响半径估算
precheck(target, params) -> CheckResult   # 前置校验（只读）
dry_run(target, params) -> Diff           # 必填，无 diff 视为不通过
execute(target, params, idempotency_key) -> ExecResult
verify(target, params, window) -> VerifyResult   # 默认实现：同指标回归 + 无新 P0
rollback(target, params, snapshot) -> ExecResult  # 必须幂等
```

约束：`execute` 内部**不得**再调用 LLM、不得执行任意命令；所有外部调用必须走 timeout；每个方法都必须能在 60s 内返回或明确超时。

同一契约由两类实现承担：`k8s.*` provider 直连集群 API，`host.*` provider 经主机 Agent 下发。**决策层与治理层只认 `ActionSpec`，不感知执行通道**——判断"这条故障该不该动、能不能自动"的逻辑不允许出现 `if env == 'k8s'` 之类的分支，否则双栈会退化成两套产品。

### 6.6 新增数据模型（草案）

```
Remediation(处置单)
  id, alert_id, diagnosis_id, action_id, runbook_id
  target{cluster, namespace, kind, name}
  params, params_hash, diff
  risk_level(L0..L3), risk_reason
  state(draft|pending_approval|approved|executing|verifying|rolling_back|succeeded|failed|rejected|blocked)
  requested_by, requested_at, approved_by, approved_at, approve_note
  execution{started_at, finished_at, steps[], logs_ref}
  verify{window, metrics[], passed, evidence}
  rollback{triggered, ok, snapshot_ref}
  idempotency_key, created_at
Approval(审批)
  id, remediation_id, applicant, approver, decision(approve|reject|expire), note, decided_at, params_hash
```

存储沿用现有 SQLite 仓储（`app/storage/store.py`），但需新增两张表与索引 `(alert_id)`、`(state)`。

---

## 7. Web 端对话式运维交互设计

### 7.1 交互范式：会话即工作台（三流合一）

一条纵向时间线里同时承载三种来源，用视觉层区分，**不用三个 tab**（切 tab 会丢失因果上下文）：

| 流 | 视觉 | 内容 |
| --- | --- | --- |
| **系统事件流** | 细线、灰底、可折叠 | 检测命中、告警生成、自动执行开始/结束、验证结果 |
| **AI 建议流** | 卡片、左侧标识 | 结论 + 证据 + 动作建议 + 追问 |
| **人工指令流** | 右侧气泡 | 人的提问、批准、拒绝、指令 |

上下文中常驻一个 **"当前对象锚点"**（如 `order-service / prod / P1`），所有追问默认作用于该锚点；切换锚点必须显式操作，避免"以为在说 A，其实动了 B"。

### 7.2 页面结构

```
┌────────────┬────────────────────────────────────┬──────────────┐
│ 会话列表    │  态势条：P0×1  P1×3  自动×2  待批×1    │ 上下文抽屉     │
│            ├────────────────────────────────────┤              │
│ · 当前故障  │  [系统] 14:02 检测到 order-service 5xx↑ │ · 指标曲线     │
│ · 巡检      │  [AI]   结论卡（置信度 0.82）           │ · 相关告警     │
│ · 复盘      │  [AI]   动作卡（L1 重启 Pod / L2 回滚）  │ · 拓扑位置     │
│            │  [人]   "先看下是不是刚发版"             │ · 历史处置     │
│            │  [AI]   证据卡 + 追问                   │ · 审计         │
│            │  ────────────────────────────────      │              │
│            │  [输入框] 支持 /命令  附件  发送         │              │
└────────────┴────────────────────────────────────┴──────────────┘
```

移动端降级为：态势条 + 审批卡 + 语音转文字输入；不支持在手机上查看完整证据链（屏幕不够，容易误判）。

### 7.3 消息（卡片）类型谱

| 卡片 | 必含字段 | 交互 |
| --- | --- | --- |
| **结论卡** | 根因一句话、置信度、证据条数、影响面、`诊断ID` 跳转 | 展开证据 / 追问为什么 |
| **证据卡** | 来源（metric/log/trace/k8s）、时间窗、原始片段（脱敏后）、"这条证据支持什么结论" | 下钻原始数据 |
| **动作卡** | 动作名与风险级 + 人话理由、目标、**dry-run diff**、影响面、预计耗时、**回滚方式**、不执行的后果 | 执行（L1 直接）/ 申请审批（L2）/ 复制操作单（L3） |
| **审批卡** | 申请人、参数哈希、剩余有效期、风险理由、历史同类成功率 | 通过 / 驳回（必填理由）/ 转交 |
| **进度卡** | 阶段（校验→执行→验证→完成/回滚）、当前步骤、耗时 | 中止（仅未开始步骤可取消） |
| **澄清卡** | AI 的问题 + 2-4 个候选 | 选择 / 自由输入 |
| **计划卡** | 多步 runbook 的 checklist，每步风险级与预计影响 | 逐步确认（不允许"全部执行"一键） |
| **报告卡** | 巡检/复盘摘要，可导出 Markdown | 导出 / 分享 |

### 7.4 关键交互准则（每条附理由）

1. **无证据不下结论**：结论卡必带"依据"入口。理由：失去可核验性，专家会在第三次使用时彻底不信。
2. **动作卡必须同时写清"不做的后果"与"做失败的后果"**。理由：只有收益没有代价的建议，会诱导人盲目点"执行"。
3. **危险动作禁止批量确认、禁止"记住我的选择"**。理由：肌肉记忆是审批环节最大的失效原因。
4. **参数缺失一律追问，禁止默认取"最近一次"**。理由：默认值在故障场景下等于随机行为。
5. **对话触发的动作与自动处置走同一网关**（同一 `Remediation` 模型、同一策略、同一审计）。理由：否则对话就是护栏的旁路。
6. **只读优先**：任何"帮我修一下"的请求，先返回只读排查结论，再给动作候选。理由：多数"修一下"其实是误判，先看再动成本最低。
7. **流式 + 可中断**：思考过程、工具调用、执行进度全部流式；用户可 `Esc` 中止，未开始的步骤不再执行。
8. **上下文双锚**：会话绑定 `alert_id`/`diagnosis_id`；跨对象操作需显式切换并二次确认目标。
9. **全部留痕**：每轮的用户输入、检索命中、工具调用、模型输出、动作决策进审计，可按会话回放。理由：事故复盘与合规都需要"当时为什么这么判"。
10. **失败要说人话**：执行失败时给出"已回滚/未能回滚、当前状态、下一步建议"，不抛原始堆栈；同时给出"需要人工接管的具体命令"。

### 7.5 会话与工单的关系

- **会话 = 交互载体**，可以随意新建、并行、失效。
- **工单（Incident）= 闭环与度量载体**，一个工单可关联多个会话；工单承载 SLA、处置单、复盘结论与知识回写。
- 禁止把"会话结束"当作"故障结束"：故障关闭只由告警 `resolved` + 验证通过驱动。

### 7.6 权限与"人在环"

| 角色 | 可问 | 可触发 L1 | 可申请 L2 | 可审批 L2 | 可见范围 |
| --- | --- | --- | --- | --- | --- |
| viewer | ✓（只读） | ✗ | ✗ | ✗ | 本团队 |
| operator | ✓ | ✓（护栏内） | ✓ | ✗ | 本团队 |
| approver | ✓ | ✓ | ✓ | ✓（非本人申请） | 本团队 |
| admin | ✓ | ✓ | ✓ | ✓ + 可代批（记异常审计） | 全部 |

约束：现有三角色静态 Token 无法表达"申请人 ≠ 审批人"与"按团队可见"，需引入 `user/role/team` 三元组与对象级授权；在引入之前，**审批功能只能以 admin 单人模式运行并明确标注风险**。

### 7.7 降级路径

| 故障 | 降级行为 |
| --- | --- |
| LLM 不可用 / 未配 key | 对话退化为"命令面板 + 规则建议"：仍可检索告警、查证据、执行已授权的 L1 动作（动作不依赖 LLM） |
| 执行器不可达 | 动作卡降级为"生成操作单"（只读命令清单），提示人工执行 |
| **主机 Agent 离线 / 证书过期** | 该主机动作一律转"仅建议 + 操作单"；**不重试、不排队补执行**（避免恢复后集中补动作），并在覆盖度面板标红 |
| 知识库为空 | 结论卡不显示"历史处置"，不编造相似案例 |
| 拓扑缺失 | 不做根因收敛，明确标注"未收敛，可能有多条独立故障"（沿用现有 `available=false` 策略） |

### 7.8 接口草案（对齐现有 FastAPI 结构）

```
POST /api/v1/chat/sessions                 创建会话（绑定 alert_id/可选 diagnosis_id）
GET  /api/v1/chat/sessions/{id}/messages   历史消息（支持回放）
POST /api/v1/chat/sessions/{id}/messages   发送消息 → SSE 流式返回（token/tool/card 事件）
POST /api/v1/remediations                  创建处置单（P 层决策产出，幂等键必填）
POST /api/v1/remediations/{id}/approve     审批通过（校验 params_hash 与身份）
POST /api/v1/remediations/{id}/reject      驳回（理由必填）
POST /api/v1/remediations/{id}/abort       中止（仅未开始步骤）
GET  /api/v1/remediations/{id}             处置单详情（含 diff、进度、验证结果）
POST /api/v1/system/remediation-switch     全局熔断开关（admin）
GET  /api/v1/routing                       当前分级路由矩阵（只读，便于核对配置）
```

均在 `app/api/routes/` 下新增 `chat.py`、`remediations.py`；鉴权沿用 `require_auth` 并扩展为 `require_role`。

---

## 8. 职责边界矩阵（一句话版）

| 模块 | 做 | 不做 | 越界的典型后果 |
| --- | --- | --- | --- |
| 检测 | 判"异常" | 判"根因"、判"怎么办" | 规则里塞处置逻辑 → 规则爆炸、无法解释 |
| 诊断 | 给结论与证据 | 选动作、执行 | Agent 直接调 API → 无法审计、无法拦截 |
| 决策 | 选动作 + 定处置方式 | 执行、改参数 | 决策层内置动作实现 → 风险判定散落各处 |
| 执行 | 校验、执行、验证、回滚 | 判风险、绕过策略 | 执行器自带"聪明逻辑" → 行为不可预测 |
| 治理 | 放行/挂起/拒绝、审计 | 判断技术可行性 | 治理层写业务逻辑 → 策略文件变成代码 |
| 交互 | 意图 → 工具调用 → 卡片 | 直连执行器、缓存授权 | 对话绕过审批 → 护栏形同虚设 |
| 知识 | 检索、回写 | 自动学习未确认处置 | 把失败处置当经验 → 越用越错 |

---

## 9. 混合环境支持：云原生 + 传统服务器（Prometheus 为统一底座）

### 9.1 目标形态

一套产品、一套闭环，同时覆盖两类资产：

```
                    ┌──────────── 同一套：分级 / 决策 / 治理 / 对话 / 审计 ────────────┐
                    │                                                              │
  云原生栈            │                                              传统服务器栈      │
  K8s 集群            │                                              物理机 / 虚拟机   │
  Pod / Deployment   ─┤                                              systemd 服务     │
  HPA / Service      │                                              Nginx / MySQL    │
                    │                                              Redis / MQ       │
  执行：K8s API       │                                              执行：主机 Agent  │
                    └──────────────────────────────────────────────────────────────┘
                              ↑ 统一指标与告警事实来源 ↑
                        Prometheus（+ Alertmanager）· exporter 体系
```

**为什么必须这样设计**：只做 K8s 的产品，会在"订单库连接数打满""Nginx 后端挂了一个""磁盘写满导致日志服务停摆"这类最常发生的夜间故障前完全失效，而这类故障恰好最适合自动处置（可逆、动作明确）。反过来，只做主机监控的产品又接不住云原生的弹性与声明式变更。**双栈的价值点不是"两个都能看"，而是"能跨栈定位"**——K8s 里的服务变慢，根因在它依赖的主机数据库磁盘上，这个结论只有双栈才能给出。

### 9.2 双栈能力矩阵

| 维度 | 云原生栈 | 传统服务器栈 |
| --- | --- | --- |
| 主要信号 | Prometheus（cAdvisor / kube-state-metrics）、K8s API 事件、Jaeger | Prometheus（node / jmx / mysqld / redis / nginx / windows exporter）、blackbox 拨测 |
| 零依赖兜底 | `/proc`（容器视角，需挂宿主 `/proc`） | `/proc` 本机直读、自建五段拨测 |
| 拓扑来源 | Jaeger span 父子关系（首选）+ 手工声明 | Prometheus `job/instance` 标签 + CMDB + 手工声明（**无 trace**） |
| 执行通道 | K8s API（ServiceAccount，verbs 白名单） | 主机 Agent（默认）/ 受限 SSH（兜底）/ 中间件 API |
| 典型自动动作（L1） | 重启 Pod、摘单个实例流量、扩 +1 副本 | 重启单个 systemd 单元、日志轮转、清理 `/tmp`、清僵尸进程、摘单个 LB 后端 |
| 典型审批动作（L2） | 滚动重启 Deployment、版本回滚、副本翻倍 | 重启多实例中间件、扩容数据盘、调运行参数 |
| 永久拦截（L3） | 删资源、缩容 0、改 NetworkPolicy | `reboot`、改 `fstab`/内核参数、防火墙、DB 主从切换、删数据 |
| 验证据点 | Pod Ready、副本就绪、5xx 率、P99 | 端口存活 + 进程数、服务健康检查、`probe_success`、慢查询/连接数 |
| 主要盲区 | 无 metrics-server 时缺 CPU/内存用量 | 未装 exporter 的存量进程；Windows 动作能力弱 |

### 9.3 Prometheus 作为统一指标与告警底座

**定位**：Prometheus 是**唯一指标事实来源**（ADR-6）。本工具不落时序库、不重复采集它已有的指标，只做三件事：查询（诊断取证）、消费告警（Alertmanager webhook）、下发动作。

**exporter 覆盖矩阵**（按负载类型建"指标组"，而非按代码写死查询）：

| 负载类型 | exporter | 关键指标 | 典型故障 → 动作候选 |
| --- | --- | --- | --- |
| Linux 主机 | node_exporter | `node_load1`、`filesystem_avail_bytes`、`filefd_allocated`、`timex_offset_seconds`、`conntrack` | 磁盘满 → 日志轮转（L1）；fd 耗尽 → 重启单元（L1/L2）；时钟漂移 → NTP 修复（L2） |
| Windows 主机 | windows_exporter | `logical_disk_free_bytes`、`service_state` | 服务停止 → 重启服务（L1）；磁盘满 → 清日志（L1） |
| Java 应用/中间件 | jmx_exporter | `jvm_memory_used_ratio`、`gc_pause_seconds`、`thread_count` | 频繁 FullGC → 重启中间件（L2） |
| MySQL | mysqld_exporter | `threads_connected`、`slave_lag_seconds`、`innodb_row_lock_wait` | 连接打满 → 连接池重置（L1）；主从延迟 → 切换（L3） |
| Redis | redis_exporter | `used_memory_ratio`、`evicted_keys`、`rejected_connections` | 逼近 maxmemory → 驱逐策略调整（L2） |
| Nginx / HAProxy | nginx-exporter / haproxy_exporter | `upstream_5xx`、`upstream_queue` | 单后端异常 → 摘除后端（L1） |
| 网络拨测 | blackbox_exporter | `probe_success`、`probe_duration_seconds{phase}` | 仅判定，不执行；细分到 DNS/建连/TLS 用现有自建拨测兜底 |
| 消息队列 | kafka_exporter / rabbitmq_exporter | `consumer_lag`、`under_replicated_partitions` | 消费堆积 → 扩消费者（L2） |

**指标组（metric profile）——把查询从代码搬到配置**：

现有实现把查询清单写死在 `app/collectors/queries.py::METRIC_QUERIES`，且以 `pod` 为主键取 target，接传统服务器会产生 `unknown` 目标。改为按 profile 声明：

```yaml
# config/profiles/node.yaml
profile: node
selector: job="node"                 # 只抓这一类 target
target_keys: [instance, nodename]    # 传统服务器以 instance 为主键
queries:
  - metric: host_disk_used_ratio
    query: 1 - node_filesystem_avail_bytes{fstype!~"tmpfs|overlay"} / node_filesystem_size_bytes
    unit: percent
    threshold: {warning: 0.80, critical: 0.90}
    action_hint: host.disk.cleanup
  - metric: host_filefd_used_ratio
    query: node_filefd_allocated / node_filefd_maximum
    unit: percent
    threshold: {warning: 0.85, critical: 0.95}
    action_hint: host.unit.restart
```

改造后新增一类负载只需加一个 YAML，不动代码——这是"能接传统服务器"与"只能接 K8s"的分水岭。

**告警规则的单一事实来源**（避免双份规则引发双份处置）：

| 模式 | 适用 | 规则写在哪 | 本工具职责 |
| --- | --- | --- | --- |
| **A（推荐）** | 已有 Prometheus + Alertmanager | Prometheus alerting rules | 只消费 `/ingest/alertmanager`，**不再自行判断阈值**；本地 `rules-detection.yaml` 仅保留 Prometheus 表达不了的部分（跨源关联、拓扑收敛、RAG 比对） |
| **B** | 有 Prometheus 但无 Alertmanager | 本工具 `rules-detection.yaml` | Prometheus 只作查询后端 |
| **禁止** | — | 两边写同一阈值 | 必然出现同故障双告警、双处置，处置叠加即事故 |

**告警级别映射与冲突处理**：沿用现有 `SEVERITY_MAP`（critical/fatal→P0，warning→P1，info/notice→P2），补充两条规则：
1. 外部告警已带 `severity` 时**以外部为准**，本工具只允许按影响面**上调**，**绝不下调**（禁止"AI 把 P0 判成 P2"）；
2. 外部无 `severity` 时按 4.1 的三维定级补齐，并在告警上标注 `severity_source=local`，便于复盘时区分责任归属。

**PromQL 护栏（对话场景必须遵守）**：模型**不得自由拼 PromQL**。原因有三：`{__name__=~".+"}` 之类查询可打爆 Prometheus；任意查询成本不可预估；结果无法解释。只允许"从 profile 模板选 + 填参数（实例、job、时间窗）"，模板外的查询走人工只读入口并留审计。

### 9.4 传统服务器的执行通道（本方案最大风险点）

K8s 的执行有天然护栏（RBAC、声明式、可回滚）；传统服务器没有，**一旦放开 SSH 就等于把 RCE 交给模型和配置文件**。三条通道，默认第一条：

| 通道 | 适用 | 授权方式 | 可执行上限 | 主要风险 |
| --- | --- | --- | --- | --- |
| **主机 Agent（默认）** | 长期纳管的 Linux / Windows 主机 | mTLS 双向证书 + 动作白名单 + 本地策略二次校验 | L1 自动 / L2 审批 | 需部署与升级；Agent 被攻破等于该主机失守 |
| **受限 SSH（兜底）** | 无法装 Agent 的存量机 | 专用账号 + `sudoers` 只允许固定脚本绝对路径 | **仅 L2 审批后** | 凭据集中管理是单点；任何参数拼接即 RCE |
| **中间件 / 云 API** | 数据库、LB、云主机 | AK / 临时凭证，最小策略 | L1–L2 | 凭证轮转与越权 |

**主机 Agent 的 8 条设计要点**（缺一条就不该上线）：

1. **只接收 `action_id` + 结构化参数，永不接收命令行字符串**——这是与 SSH 方案的本质区别；
2. 服务端策略与 Agent 本地策略**双签**：目标、影响半径、参数各自校验，两侧都放行才执行；
3. mTLS 双向认证，Agent 固定信任上游证书，不信任任意来源；
4. 心跳 30s，连续 3 次缺失 → 该主机所有动作**降级为仅建议**（fail-closed），恢复后仍需幂等键 + 冷却期拦截，防止"网络抖动恢复后集中补执行"；
5. systemd 托管、只读根文件系统、独立低权账号运行；
6. 动作清单由服务端下发并缓存，**离线时可执行已缓存且已批准的动作**，版本不符则拒绝；
7. 本地 append-only 审计，防止"服务端审计被绕过"；
8. 本地文件标志位即全局停机开关，不依赖网络可达。

**受限 SSH 的五条硬规则**：专用账号（禁登录 shell，`nologin` + `command=` 绑定）→ `sudoers` 仅白名单脚本绝对路径 → 禁 PTY 交互 → 参数以结构化 JSON 走 stdin 由固定脚本解析（**禁止拼接**）→ 记录脚本哈希与执行时间。任一不满足，该主机只能"仅建议"。

**Windows 差异**：无 systemd、无 `/proc`，动作目录仅保留"重启服务 + 清理日志 + 磁盘巡检"，`reboot` 一律 L3；指标经 windows_exporter 接入，不做主机 Agent 的深度采集。

### 9.5 混合拓扑与跨栈根因收敛

传统环境没有 trace，拓扑必须靠标签与登记信息构建，三层结构：

```
主机层（instance）  →  服务/进程层（job / unit / 端口）  →  依赖层（upstream / 下游服务）
```

来源优先级：**Prometheus 标签**（`job`、`instance`、`pod`、`namespace`、`node`）> **CMDB 静态登记** > **手工 `topology.dependencies`**。

跨栈关联的关键是 `node` 标签：Pod 的 `spec.nodeName` 与主机的 `instance/nodename` 对齐后，"Pod 异常"与"宿主机磁盘满"才能被判定为同一条因果链。

典型跨栈结论（纯 K8s 方案给不出）：

> order-service 5xx 升高（P1）→ 下游依赖 mysql-prod-01（主机）→ 该主机 `filesystem_avail_bytes` 归零 → **根因在主机层，处置为日志轮转（L1），而非重启服务**。

约束：无拓扑时**沿用现有"不硬并"策略**，明确标注"未收敛，可能为多条独立故障"。传统环境误并风险高于云原生（静态拓扑易过期），因此阈值应更保守。

### 9.6 部署形态（不要求 K8s）

| 形态 | 适用 | 说明 |
| --- | --- | --- |
| 单机二进制 + systemd | 老环境、无容器运行时 | 唯一进程 + SQLite，同源同端口 |
| Docker Compose（单机） | 大多数中小企业 | 现有 `deploy/docker-compose.yml` 直接可用 |
| K8s 清单 | 已有集群 | 现有 `deploy/k8s/` 清单 |
| **离线内网** | 无外网的传统企业 | 镜像 `docker save/load` 导入；模型走内网 vLLM / Ollama，`llm.base_url` 指内网；**不依赖任何外网回调** |

规模建议：单实例 ≤ 300 台主机 / ≤ 5 万活跃序列（Prometheus 侧承担时序存储）；检测周期 10s 时单轮查询条数由 profile 数量决定，超过 40 条应放宽周期或改用 recording rules 预聚合。

### 9.7 该形态下的额外约束

- **未装 exporter 的存量进程是盲区**：只能靠端口探测与日志规则，必须在覆盖度面板显式标注"已纳管 / 有指标 / 仅有端口"三档，**不得用 0 或空图冒充正常**（沿用现有"不拿空图说一切正常"的原则）。
- **凭据是新资产**：SSH 凭据、Agent 证书、云 AK 一律不得写入 `config/*.yaml` 明文，只走环境变量或 Vault/KMS；现有配置中 `smtp_password` 等字段同理。
- **Agent 版本漂移**：动作清单与 Agent 版本绑定，服务端检测到不匹配即拒绝执行，避免"旧 Agent 执行了新语义的动作"。
- **传统环境验证更弱**：缺少 trace 与统一 SLO，后置验证以"指标回归 + 端口存活 + 健康检查"三段为准，观察窗默认放宽到 8 分钟。
- **审计双份**：服务端审计 + Agent 本地审计，两者不一致时以**本地审计为准**（防服务端被绕过）。

---

## 10. 适用约束

### 10.1 适用场景

- **资产形态**：已容器化（K8s 优先）**或**传统服务器已由配置管理/标准化脚本纳管（systemd 单元、统一部署路径、固定日志位置）。两者混合是本产品的常态目标，不是边界情况；
- **监控底座**：有 Prometheus（+ Alertmanager 更佳）覆盖待纳管资产；无 Prometheus 时退化为"`/proc` + 拨测"的小规模形态，能力有损且必须显式标注；
- 有稳定的监控基线（至少能判断"正常值是多少"），否则验证环节无锚点；
- 有明确 SLO 与值班制度，能承接"机器止血 + 人来收尾"的分工；
- 故障类型集中在**容量、发布、依赖抖动、实例级故障**这四类（这四类恰好可逆，云原生与传统服务器同理）。

### 10.2 不适用场景（应明确拒绝客户）

- **强监管不可自动化变更**：核心账务、清算、医疗设备控制链路——L1 也不应开启；
- **不可逆数据操作**：任何涉及数据订正、删除、库表结构变更的故障；
- **纯手工运维的"雪花服务器"**：接监控可以（只读 + 建议），但**自动处置不成立**——操作无法 diff、无法回滚，配置无法复现；
- **跨云网络与安全策略变更**：影响半径无法评估；
- **无基线的全新业务**：3σ 基线不存在，检测与验证都不可靠。

> 注意区分"能接"与"能动手"：传统服务器**接入与诊断不设门槛**（只要有 Prometheus 或端口可达），**自动执行**才要求标准化纳管。把这两件事混为一谈，会得出"不支持老系统"的错误结论。

### 10.3 技术与部署约束（现状决定的硬边界）

| 约束 | 现状 | 影响 |
| --- | --- | --- |
| 单副本 + SQLite 单写 | 进程内调度 | **不能水平扩容**；多副本会重复检测、重复执行（处置场景下这是危险缺陷，必须先迁出外置 DB + 分布式锁） |
| Agent 单轮推理 | 无工具调用循环 | 对话需要多轮工具调用能力，需新增带预算的 tool-loop（建议 ≤6 轮 / ≤45s） |
| 无细粒度 RBAC | 三角色 Token | 审批与多团队可见性无法合规落地 |
| K8s 执行权限 | 现有 SA 只读 | 需新增写权限 SA 并严格限定 verbs/namespace，**与采集 SA 物理分离** |
| 主机执行通道 | 无 | 需新增 Agent（部署、升级、证书轮转）与受限 SSH 兜底；两者都是**新的攻击面**，必须按 9.4 的 8 条要点实现 |
| 指标查询集 | `METRIC_QUERIES` 硬编码、以 `pod` 为主键 | 接传统服务器前必须改为 profile 化（9.3），否则 `instance` 目标全部退化为 `unknown` |
| Windows 支持 | 无 | 仅 windows_exporter 指标 + 服务重启/清日志动作，能力显著弱于 Linux，需在界面标注 |
| 无 Prometheus 环境 | 依赖 `/proc` 与自建拨测 | 只能覆盖本机与拨测目标，跨主机关联不可能成立 |
| LLM 为外部依赖 | 需自备 key | 执行链路必须与 LLM 解耦（LLM 挂了仍能执行已批准动作）；离线内网需自建 vLLM |
| 脱敏在网关 | 外发前脱敏 | 对话内容与 PromQL 查询结果外发给模型前同样必须过网关；失败即拦截（沿用 fail-closed） |

### 10.4 规模与性能预期

- 单实例覆盖：≤ 50 个 K8s 节点 / ≤ 2000 Pod / ≤ 500 个服务 **或** ≤ 300 台传统主机；混合部署时按"指标序列数"折算，超过 5 万活跃序列需分片或改用 recording rules 预聚合。
- 检测延迟：轮询周期（默认 10s）+ 诊断（≤45s）+ 决策（≤3s）≈ **1 分钟内产出处置决策**。
- 自动处置全链路（含验证观察窗）目标 P90 ≤ 8 min；传统环境因验证手段弱，观察窗放宽到 8 min 起。
- 对话首 token ≤ 2s，单轮工具调用 ≤ 3 次（超出则先给阶段性结论）。

---

## 11. 落地路线（每阶段独立可验收）

| 阶段 | 交付 | 验收口径 | 风险控制 |
| --- | --- | --- | --- |
| **M1 分级与展示** | 分级矩阵、路由矩阵、态势条 + 决策队列、**Prometheus 指标组 profile 化 + Alertmanager 级别映射** | 告警噪声比（生成→需人处理）下降 ≥50%；P0 平均响应 ≤5 min；传统主机纳管覆盖率可见 | 纯展示与路由，无执行风险 |
| **M2 对话只读** | ChatOps 会话、结论/证据卡、下钻、审计回放 | 值班人员 80% 的排查动作可在会话内完成，不再切 4 个系统 | LLM 不可用时降级为命令面板 |
| **M3 影子执行** | Action Catalog（L0/L1）、dry-run、处置单、**熔断默认关闭**、**主机 Agent 上线但仅只读 + 心跳接入** | 影子模式下"建议动作"与人工实际动作一致率 ≥80%；Agent 在线率 ≥99% | 不真执行，只记录 |
| **M4 低危自动** | 打开 L1（先灰度 1 个 namespace + 1 组非核心主机）、后置验证、自动回滚 | 一次成功率 ≥90%，误动作率 ≤2%，MTTR P90 下降 ≥30% | 爆炸半径硬限 + 熔断 + 可随时退回 M3 |
| **M5 审批闭环** | L2 审批、四人眼、工单、知识回写；**受限 SSH 仅在此阶段对存量机开放** | 审批时延 P90 ≤10 min；闭环经验复用率 ≥30% | L3 永久拦截不开放 |

> **不建议跳过 M3。** 影子模式是唯一能以零风险方式获得"AI 决策与人工决策偏差"数据的阶段，跳过后 M4 的护栏参数只能靠猜。
>
> **双栈不是并行两套。** 先把云原生的 L1 跑稳，再用同一套护栏接主机侧；主机侧上线顺序必须是 **Agent 只读 → Agent L1 → 受限 SSH 兜底**，反向顺序（先 SSH）会让项目在第一台老机器上失去信任。

---

## 12. 度量与验收指标

| 指标 | 定义 | 目标 |
| --- | --- | --- |
| MTTR（P50/P90） | 故障开始 → 告警 resolved | 较基线下降 ≥30% |
| 自动处置率 | 自动完成闭环的故障 / 可自动类故障 | ≥40%（M4 后） |
| 一次成功率 | 执行后验证通过且未回滚 | ≥90% |
| 误动作率 | 触发回滚或引发新告警的比例 | ≤2%（红线，超标即关闭自动执行） |
| 告警噪声比 | 需人处理的告警 / 生成告警 | ≤30% |
| 审批时延 | 挂起 → 决策 | P90 ≤10 min |
| 拦截命中 | L3 被拦截的次数（越高说明策略有效） | 监控趋势，异常升高需复盘 |
| 建议采纳率 | 人工执行的建议 / 给出的建议 | ≥50% |
| 决策可解释率 | 带完整证据链的结论占比 | 100%（硬性） |
| 资产纳管覆盖率 | 有指标的主机/服务 ÷ 纳管资产 | ≥95%（并公开缺口清单，不用空图冒充正常） |
| 跨栈根因占比 | 根因判在另一栈（K8s ↔ 主机）的故障比例 | 监控趋势；≥15% 说明双栈确实产生了不可替代价值 |
| Agent 在线率 | 心跳正常时长占比 | ≥99%；离线主机动作自动降级为仅建议 |

---

## 附录 A：配置样例

```yaml
# config/actions.yaml（新增）
actions:
  - id: k8s.pod.restart
    name: 重启单个 Pod
    risk: 1                    # 固有风险 1..3
    reversible: true
    undo: k8s.pod.restart      # 幂等，同一动作可反向再执行一次
    params:
      namespace: {type: string, required: true}
      pod:       {type: string, required: true, pattern: "^[a-z0-9-]+$"}
    radius: instance           # instance | service | namespace | cluster
    timeout: 30
    verify:
      window: 180
      expect: ["pod.ready", "metric.5xx_rate < baseline*1.2"]

  - id: k8s.deploy.rollback
    name: 回滚上一版本
    risk: 2
    reversible: true
    undo: k8s.deploy.rollforward
    radius: service
    requires_approval: true
    verify: {window: 300, expect: ["deploy.ready_replicas == desired", "probe.ok"]}

  # ---------- 传统服务器（经主机 Agent，channel=agent）----------
  - id: host.disk.cleanup
    name: 日志轮转与过期日志清理
    channel: agent             # agent | ssh | api；决策层不感知该字段
    risk: 1
    reversible: true
    undo: none                 # 删除类动作不可撤销，故只允许"轮转/压缩"，禁止 rm
    params:
      instance: {type: string, required: true}
      path:     {type: string, required: true, enum: ["/var/log", "/tmp", "/data/logs"]}
      older_than_days: {type: int, default: 7, max: 30}
    radius: instance
    timeout: 60
    verify:
      window: 480             # 传统环境验证手段弱，观察窗放宽到 8 min
      expect: ["host_disk_used_ratio < warning", "node_filesystem_avail_bytes > 10%"]

  - id: host.unit.restart
    name: 重启单个 systemd 单元
    channel: agent
    risk: 1
    reversible: true
    undo: host.unit.restart
    params:
      instance: {type: string, required: true}
      unit:     {type: string, required: true, pattern: "^[a-z0-9@._-]+\\.service$"}
    radius: instance
    requires_approval: false
    verify: {window: 180, expect: ["unit.active == running", "port.open"]}

# L3：只登记，不执行（用于生成操作单）
blocked:
  - k8s.namespace.delete
  - k8s.pvc.delete
  - k8s.networkpolicy.update
  - host.reboot               # 重启整机：影响半径跨服务，永久拦截
  - host.fstab.update
  - host.kernel_param.update
  - host.firewall.update
  - db.failover               # 主从切换
  - db.schema.migrate
  - "*.batch.*"               # 任何批量动作
```

```yaml
# config/hosts.yaml（新增）—— 传统服务器纳管清单
hosts:
  - instance: db-prod-01
    job: node
    channel: agent
    actions_allow: [host.disk.cleanup, host.unit.restart]   # 主机级动作白名单
    labels: {team: dba, env: prod}
  - instance: erp-app-02
    channel: ssh                      # 兜底通道：仅 L2 审批后可用
    ssh:
      user: aiops-ro
      key_ref: "vault://aiops/ssh/erp-app-02"    # 只存引用，不存明文
      script_allow: ["/opt/aiops/bin/rotate-logs.sh"]
    labels: {team: erp, env: prod, action_mode: suggest_only}  # 雪花机：只建议
```

```yaml
# config/routing.yaml（新增）
routing:
  P0:
    channels: [phone, im_group_at_all, web_banner]
    responders: [primary_oncall, backup_oncall, manager]
    ack_sla_minutes: 5
    repeat_minutes: 5
    escalate_after_minutes: 15
    allow_auto_remediation: true
  P1:
    channels: [im_group_at_oncall, web]
    responders: [primary_oncall]
    ack_sla_minutes: 15
    repeat_minutes: 15
    escalate_after_minutes: 30
    allow_auto_remediation: true
  P2:
    channels: [web, daily_digest]
    responders: [module_owner]
    ack_sla_minutes: 240
    repeat_minutes: 0
    allow_auto_remediation: false     # P2 只建议，不动手
```

```yaml
# config/aiops.yaml 追加
remediation:
  enabled: false               # 全局熔断，默认关闭（影子模式）
  shadow_mode: true            # 只记录"会做什么"，不执行
  max_blast_radius_instances: 3
  max_concurrent: 2
  per_target_cooldown: 600     # 同对象冷却 600s
  approval_ttl: 600            # 审批有效期
  freeze_windows: ["Sat 00:00-24:00"]   # 发布冻结期，命中则 L1 降级为审批
```

## 附录 B：与现有代码的映射

| 新增能力 | 复用现有 | 需要新增 |
| --- | --- | --- |
| 分级矩阵 | `app/models/enums.py::Severity`、`app/detection/` | `severity_matrix` 规则段；`AnomalyEvent` 增加 `impact/urgency` |
| 分级路由 | `app/alerting/notifier.py` | 按 severity 选渠道；`config/routing.yaml`；`phone` 渠道实现 |
| 处置单 | `AlertPolicy`、`StatusChange` 风格、`SQLite store` | `Remediation`/`Approval` 模型与两张表 |
| 动作目录 | `app/workflows/providers.py` 的 Provider 契约风格 | `app/remediation/`（catalog/executor/guard/verify） |
| 决策层 | `DiagnosisReport.confidence/suggestion` | `app/remediation/decider.py`（5 道闸门短路） |
| 对话 | `app/llm/client.py`、`app/gateway/` 脱敏 | `app/chat/`（session/tools/stream）、SSE 路由 |
| 前端 | 现有 5 个视图与 `api.ts` | `ChatView.vue`、`ApprovalView.vue`、动作卡/审批卡组件 |
| **双栈指标组** | `app/collectors/prometheus_adapter.py`（`query_range` 已可用）、`queries.py` | `config/profiles/*.yaml`；target 主键可配（`pod` / `instance` / `nodename`）；诊断侧按 profile 选查询 |
| **外部告警接入** | `app/api/routes/ingest.py::SEVERITY_MAP`（已可用） | "只上调不下调"规则、`severity_source` 标记、与本地规则的去重 |
| **主机执行** | Provider 契约（`app/workflows/providers.py` 的接口风格） | `app/remediation/host/`（Agent 协议、受限 SSH、双签校验）、`deploy/agent/`（systemd unit + 证书签发） |
| **主机纳管** | 无 | `config/hosts.yaml`、Agent 心跳与在线率、`action_mode: suggest_only` 降级标记 |
| **混合拓扑** | `app/topology/`（span 推导 + 手工声明） | 从 Prometheus 标签（`job/instance/pod/node`）推导主机-服务层，与现有图合并 |
