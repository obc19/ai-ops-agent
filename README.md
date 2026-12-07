# ai-ops-agent

**轻量级 AI 智能体故障排查工具**：统一接入指标、日志、链路与集群事件，由多个诊断 Agent 协同定位根因，自动分级告警，并把人工确认过的经验沉淀进本地知识库，通过 RAG 越用越准。

<p>
<img alt="release" src="https://img.shields.io/github/v/release/obc19/ai-ops-agent">
<img alt="ci" src="https://img.shields.io/github/actions/workflow/status/obc19/ai-ops-agent/ci.yml?branch=main">
<img alt="python" src="https://img.shields.io/badge/python-3.11%2B-3776ab">
<img alt="license" src="https://img.shields.io/badge/license-MIT-green">
</p>

- 仓库：<https://github.com/obc19/ai-ops-agent>　｜　协议：[MIT](LICENSE)
- 镜像：`ghcr.io/obc19/ai-ops-agent:0.7.0`（公开，支持 linux/amd64 与 linux/arm64，压缩后约 54MB）
- 完整使用手册：[docs/USAGE.md](docs/USAGE.md)

---

## 这是什么

线上故障发生时，值班同学要在指标、日志、链路、集群事件之间来回跳，凭经验拼出根因，再写成告警。这套动作重复、耗时、且严重依赖个人经验。

ai-ops-agent 把它自动化：**监测服务器状态 → 异常检测 → 多 Agent 定位根因 → 给出可执行修复方案 → 分级告警 → 人工确认后沉淀经验**。

它自带三类「一定有信号」的数据源，不依赖任何外部监控组件：

- **服务器本体**：直读 `/proc`，采集负载、CPU、IO 等待、内存、Swap、磁盘、fd、连接数、僵尸进程
- **主动拨测**：自己定时访问你配置的 URL，把一次访问拆成 DNS / 建立连接 / TLS / 首字节 / 总耗时五段
- **K8s 原生**：直读集群 API，采集 Pod 重启 / 未就绪 / 容器失败原因、节点 Ready 与资源压力、Deployment 副本缺口、Warning 事件

其余数据源（Prometheus / Elasticsearch / Jaeger）只读外接，未配置的自动跳过。

> **没有 Prometheus、也没有 ELK 能用吗？** 能。上面三类都是零依赖的，
> K8s 那一路只需要一个 ServiceAccount（RBAC 清单已给），装不装 metrics-server 都能工作——
> 装了多一条 CPU/内存用量曲线，没装就退化成「事件 + 重启次数 + 就绪状态 + 副本缺口」，
> 控制台会明确标注当前处于哪一档。详见 [无 Prometheus / 无 ELK 模式](#无-prometheus--无-elk-模式)。

默认 **mock 模式**，不接任何外部系统就能跑通全链路，方便先看效果再落地。

> [!IMPORTANT]
> **这个项目的「AI」是真的在调大模型。** 诊断、根因推断、报告撰写都走 LLM 推理。
> 但模型密钥必须由你自己提供——它是计费凭证，不能随镜像分发。
> **不填 `LLM_API_KEY` 时系统会退化成「规则模式」**：链路照样跑通、告警照样发，但结论是命中固定条件后套模板，没有推理能力。
> 为了让这件事不会被忽略，未配置时控制台顶部会有一条红色横幅、启动日志会打醒目告警、`/healthz` 也会返回 `llm.configured=false`。


---

## 主要特性

**接入与检测**

- **服务器本体**：直读 `/proc`，零外部依赖，覆盖负载、CPU、IO 等待、内存、Swap、磁盘、fd、连接数、僵尸进程
- **主动拨测**：自己访问目标 URL，分五段计时（DNS / 建连 / TLS / TTFB / 总耗时），直接回答「慢在哪一段」
- **K8s 原生信号**：只读集群 API 拿 Pod 重启次数、容器失败原因（CrashLoopBackOff / OOMKilled / ImagePullBackOff）、
  节点 Ready 与 MemoryPressure/DiskPressure、Deployment 副本缺口、Warning 事件；集群内运行零配置自动启用，
  metrics-server 存在时自动补 CPU/内存用量，不存在则静默降级
- 其余数据源只读外接：Prometheus / Elasticsearch / Jaeger，未配置的源自动跳过
- 多集群：一份 YAML 描述多个集群，事件与告警天然带集群维度
- 四级检测：静态阈值、环比激增、3σ 滑动基线、日志关键词与正则（规则在 `config/rules-detection.yaml`）

**诊断**

- **服务依赖拓扑**：从 Jaeger span 的父子关系自动推导调用图，也可在配置里手工声明兜底
- **自动取证工作流**：声明式 YAML（trigger → steps），按异常类型自动去拉 Pod 状态、崩溃前日志、
  最近一次发布与镜像版本，证据进报告也进 LLM；**严格只读，没有任何执行动作**
- **根因收敛**：多个服务同时异常时按拓扑判定源头，**N 条告警压成 1 条**
  （根因 + 受影响列表），无拓扑数据时退化为不收敛，绝不硬并
- 四类 Agent：指标 / 日志 / 链路 / 根因，每条结论都带「置信度 + 依据」
- 编排中枢负责超时控制（单 Agent 12s、总预算 45s）与失败降级，保证单次诊断 ≤60s
- 模型层只认 `base_url + model + key`，DeepSeek / 通义 / Kimi / 智谱 / OpenAI / 自建 vLLM 皆可
- 内置连通性探针：控制台点「测试连接」或 `POST /api/v1/system/llm-test`，一次真实请求验证密钥、网络、模型名

**安全**

- 脱敏网关只在外发前动数据：识别 IP / Token / 账号 / 主机名，命中敏感内容则**脱敏后**再外发，审计记录原文与脱敏后预览
- 脱敏失败 **fail-closed**：规则异常或残留敏感值未清干净时直接拦截，并生成 P1 自告警
- 三角色静态鉴权（viewer / operator / admin），审计日志全覆盖，`egress_only` 可只看数据外发

**告警与闭环**

- P0 / P1 / P2 分级，飞书 / 钉钉（均支持加签）/ 邮件 / Webhook 四渠道
- **按级别路由**（`config/routing.yaml`）：P0 群里 @ 到人 + 电话 + 页面横幅并限时响应，P2 只进 Web 与日报，
  渠道名写错时回退全局渠道而不是静默丢通知；支持变更冻结期
- 同对象同指标聚合，P0 不抑制可升级；状态机「触发 → 通知 → 处置中 → 已关闭」全程留痕，支持复发重开
- `POST /ingest/alertmanager` 直接消费 Alertmanager Webhook，复用同一套诊断与知识库
- 经验「草稿 → 人工确认 → 入库 → 语义检索 → 可回滚」，入库前先脱敏

**自动化处置（默认关闭 + 影子模式）**

- 风险四分级 **L0 只读 / L1 低危可逆（自动）/ L2 中危（审批）/ L3 高危（永久拦截）**，
  由「可逆性 + 环境 + 影响半径」定级，**不看 AI 置信度**
- 五道闸门短路：环境与策略 → 动作准入 → 可逆性 → 置信度 → 13 条护栏；
  任一不放行就降级（审批 / 仅建议 / 拒绝），先问「该不该动」再问「模型有多确信」
- 动作必须是 `config/actions.yaml` 里登记过的（重启 Pod / 单机 systemd 单元 / 日志轮转 / 扩缩容 / 回滚），
  没有任何「自由命令」入口；`blocked` 清单（reboot、删 namespace、主从切换、批量脚本）只出**人工操作单**
- 执行全程留痕：前置校验 → dry-run 差异 → 执行 → 后置验证 → **验证不过必回滚**，回滚失败直接发 P0 自告警
- L2 走四人眼审批（申请人 ≠ 审批人）+ 参数哈希冻结 + 审批 TTL，参数被改动即失效
- 双执行通道：K8s API（RBAC verbs 白名单 + catalog 双签）/ 主机 Agent（mTLS + HMAC，只收动作 ID 与结构化参数）
- 主机 Agent 可独立部署在传统服务器上（`agent/`，只依赖 fastapi/uvicorn/PyYAML）：
  不拼 shell、不递归删除、不跟符号链接，本机策略与平台策略**双签**，见 `docs/HOST-AGENT.md`
- `config/hosts.yaml` 真的影响决策：未登记主机只给建议，`suggest_only` 不执行，
  `actions_allow` 之外直接拦，`channel: ssh` 降级为操作单；配 `agent_url` 可按机器下发
- 运行时熔断开关存库，改开关不用改配置、不用重启

**对话式运维（ChatOps）**

- 一个 Web 页面用自然语言完成「看态势 → 问根因 → 出建议 → 审批 → 执行」，
  斜杠命令与中文关键词**规则优先**路由，规则覆盖不到才交给模型，避免参数被编造
- 所有写动作都落到同一个 `RemediationService`，对话**不是绕过护栏的后门**
- SSE 流式输出：`message / tool / token / card / done` 五类事件，卡片自带 diff、影响面、参数哈希与回滚方式
- 前端对写操作做二次确认，viewer 角色只能看不能动（后端同样校验）

**交付形态**

- 单镜像 all-in-one：后端 + 控制台 + 调度器同一进程，同源同端口，无额外 nginx
- 控制台：Vue 3 + TS，集群总览 / 对话式运维 / 告警 / 诊断报告 / 知识库 / 审计
- 一条命令起步：`docker compose up -d`，默认 mock 模式开箱即用

---

## 架构

```
Prometheus   Elasticsearch   Jaeger   Kubernetes
     │             │           │          │   只读 API 查询
     └─────────────┴───────────┴──────────┘
                          │
                采集适配器（插件式，无状态）
                          │  标准化事件 Metric / Log / Trace / K8s
                异常检测（阈值 / 环比 / 3σ / 日志规则 / K8s 事件规则）
                          │
          编排中枢 Orchestrator（12s per Agent，45s 预算）
        ┌─────────────┬─────────────┬─────────────┐
     指标 Agent     日志 Agent     链路 Agent
        └─────────────┴─────────────┴──────┬──────┘
                                          │ 诊断片段（置信度 + 依据）
                            根因 Agent + RAG 检索历史经验
                                          │
                  脱敏网关（外发前脱敏；失败拦截）
                                 │
                          脱敏后内容 → 外部 LLM（OpenAI 兼容）
                                 │
                     分级告警 P0/P1/P2 → 飞书 / 钉钉 / 邮件 / Webhook
                                          │ 人工确认
                            经验入本地向量库 → 反哺下一次诊断
```

单个实例即可覆盖整个集群：采集是只读拉取，一次查询天然是全局视角，无需在每台机器上部署。

---

## 无 Prometheus / 无 ELK 模式

很多集群只有 K8s 本身，没上监控栈。下面这张表说明**每一层信号从哪来、缺了会失去什么**，
这样你能判断哪些故障还能被定位、哪些会瞎。

| 信号 | 来源 | 需要装什么 | 失去它意味着 |
| --- | --- | --- | --- |
| 服务器负载 / CPU / 内存 / 磁盘 / fd / 连接数 / 僵尸进程 | 直读 `/proc` | 无 | — |
| 用户视角的慢（DNS / 建连 / TLS / TTFB） | 平台自己发起 HTTP 拨测 | 无（填 `config/probes.yaml`） | 无法区分「服务慢」和「网络慢」 |
| Pod 重启次数、容器失败原因、Ready 状态 | `GET /api/v1/pods` | 无 | 无法判断 CrashLoop / OOM 循环 |
| 节点 Ready、MemoryPressure / DiskPressure | `GET /api/v1/nodes` | 无 | 无法判断故障在节点还是业务 |
| Deployment 期望副本 vs 就绪副本 | `GET /apis/apps/v1/deployments` | 无 | 无法判断「服务能力掉了多少」 |
| Warning 事件（FailedScheduling / Evicted / Unhealthy） | `GET /api/v1/events` | 无 | 少一块最直接的现场描述 |
| Pod / Node 的 CPU、内存用量 | `metrics.k8s.io` | **metrics-server**（K8s 标准附加组件，`kubectl top` 依赖它） | 只能定性「在重启」，说不出「快撞 limit 了」 |
| 业务指标（QPS / 延迟 / 错误率）、JVM / 中间件指标 | Prometheus 或任何兼容查询的端点 | Prometheus（或 VictoriaMetrics 等） | 无法从业务视角发现「没报错但变慢了」 |
| 应用日志与日志规则 | Elasticsearch / OpenSearch | ELK / EFK | 4 类日志规则（超时 / OOM / 5xx / 磁盘）全部失效 |
| 服务调用拓扑 | Jaeger 或 `topology.dependencies` 手工声明 | Jaeger（可选手工兜底） | 多服务同时异常时无法收敛成单一根因 |

**关键点：故障定位的主干并不依赖监控栈。** Pod 为什么起不来、节点为什么不可用、
副本为什么掉了 —— 这些 K8s API 自己就能回答，Prometheus 和 ELK 反而拿不到
（ELK 看不到 `OOMKilled`，因为容器已经死了，日志还没落盘）。

开启方式（集群内零配置）：

```bash
# 部署到 K8s 里时，适配器检测到 ServiceAccount 会自动启用，无需改配置
kubectl apply -f deploy/k8s/00-namespace-rbac.yaml   # 只读 RBAC，无任何写权限
# 想限定只看某些命名空间：
#   config/aiops.yaml → sources.kubernetes_namespaces: "prod,web"
```

集群外运行则显式配置：

```bash
export KUBERNETES_API_URL=https://k8s.example.com:6443
export KUBERNETES_TOKEN=<只读 ServiceAccount 的 token>
export ENABLE_K8S_ADAPTER=true
```

控制台「K8s 集群状态」卡片会直接标出当前档位：
`metrics-server 可用（含 CPU/内存用量）` 或 `未安装（事件与状态不受影响）`，
不会用 0 或者空图冒充「一切正常」。同一份数据也在 `GET /api/v1/cluster`。

### 单台 Linux 主机（无 K8s、无 Prometheus、无 ELK）

最裸的部署形态：一台普通业务服务器，没装任何监控组件。平台照样能告警、能处置。

```bash
# 1. 起平台（非集群模式：显式关掉 K8s 采集，不配 Prometheus）
docker run -d --name aiops -p 18080:18080 \
  -e MOCK_MODE=false \
  -e ENABLE_K8S_ADAPTER=false \
  -e SERVER_ENABLED=true \
  -e SERVER_PROC_ROOT=/host/proc \
  -e SERVER_DISK_PATHS=/host/root \
  -e PROBE_ENABLED=true \
  -v $(pwd)/data:/data \
  -v $(pwd)/config:/etc/aiops:ro \
  -v /proc:/host/proc:ro \
  -v /:/host/root:ro \
  ghcr.io/obc19/ai-ops-agent:latest

# 2. 填拨测目标（唯一需要手改的文件）
vi config/probes.yaml    # 填你的服务 URL，留空则跳过拨测
docker restart aiops

# 3. 装主机 Agent（可选，装完才能自动执行 host.* 动作）
#    见 docs/HOST-AGENT.md
```

这个形态下的信号来源与能力边界：

| 能做什么 | 靠什么 | 需要额外装什么 |
| --- | --- | --- |
| CPU / 内存 / 磁盘 / fd / 连接数 / 僵尸进程告警 | 只读 `/proc` | 无 |
| 服务「打不开」告警（P0） | 平台自己发 HTTP 拨测 | 无 |
| 服务「慢在哪一段」（DNS / 建连 / TLS / TTFB） | 拨测分段计时 | 无 |
| 日志超时 / OOM / 5xx 类告警 | Elasticsearch | ELK / EFK |
| 业务指标（QPS、P99、错误率） | Prometheus 兼容端点 | Prometheus |
| 主机动作自动执行（清日志、重启服务） | 主机 Agent | 装 Agent |
| K8s 相关一切 | K8s API | 不适用 |

**失去 Prometheus 不等于失去告警能力**：阈值规则放在 `config/rules-detection.yaml`，
其中 `host_*` 与 `probe_*` 两组共 20 余条规则不依赖任何外部系统，开箱即用。
失去的是「业务视角的指标」（QPS / 延迟 / 错误率）与 JVM / 中间件指标——
这些数据只有应用自己暴露，平台不会替你凭空造。

实测（无 Prometheus、无 K8s、无 ELK、只开拨测）：

```
启用采集适配器：['probe@prod-cluster']
检出：P0  bare-down  「probe_ok 为 0.0，拨测失败（服务不可用）」
路由：feishu / dingtalk / web → 状态推进到 notified
```

> 数据源没配就是没配：`GET /api/v1/overview` 的 `sources` 里会明确写
> `configured: false` 或 `reachable: false` 及原因（连接失败 / 未启用），不会用 0 冒充正常。

---

## 自动取证（工作流）

发现问题后，平台不该只丢一句「可能是内存不足」就让人自己去翻。
`config/workflows.yaml` 用声明式方式描述「什么异常 → 采什么证据」，参考了
[keephq/keep](https://github.com/keephq/keep) 的 workflow 结构，但**去掉了 actions**：

```yaml
workflows:
  - id: k8s-crash-evidence
    triggers:
      - rules: ["k8s-crashloop", "k8s-oomkilled"]   # 支持通配符 k8s-*
        source: ["k8s"]
    steps:
      - name: pod-detail
        provider: k8s.pod                            # 状态、重启次数、上次退出原因、limit
        with: {namespace: "{{ anomaly.namespace }}", name: "{{ anomaly.target }}"}
      - name: crash-logs
        provider: k8s.logs                           # previous=true 取上一个容器实例
        with: {namespace: "{{ anomaly.namespace }}", pod: "{{ anomaly.target }}", tail_lines: 80}
      - name: recent-release
        provider: k8s.rollout                        # 最近一次发布在多久之前、镜像是什么
        with: {namespace: "{{ anomaly.namespace }}", target: "{{ anomaly.target }}"}
```

一次 CrashLoop 告警，报告里会直接多出三行一手事实：

> `k8s.pod` Pod 处于 Running；调度在节点 node-1；累计重启 6 次；容器 app 上次因 OOMKilled（退出码 137）终止；limit `{'cpu': '1', 'memory': '512Mi'}`
> `k8s.logs` 取到上一个容器实例最近 80 行日志；命中「内存溢出」
> `k8s.rollout` 最近一次发布：order-service 的 ReplicaSet 创建于 10-30 01:52，镜像 `registry/order:1.4.2`（就绪 1/3）

这些证据同时进规则结论、进 LLM prompt，所以「是不是刚发版」这种问题不需要人再问一遍。

**为什么没有 actions**：这个平台的定位是「诊断 + 方案，人来修」。工作流只做只读 GET，
连 `kubectl exec` 都没有，配置写错最坏结果是取证失败，不可能改坏生产。
护栏：单次诊断最多 3 个工作流 × 8 步，单步 6s、总预算 12s，任一步失败只记一条 `ok=false` 不影响诊断。

可用采集器：`k8s.pod` / `k8s.logs` / `k8s.rollout` / `http.get`。
`GET /api/v1/workflows` 可以直接看当前加载了哪些、会匹配什么、能采什么。

---

## 快速开始

### 0. 先配模型（唯一必做的一步）

没有它，后面几步照样能跑，但你看到的是规则模板，不是 AI 分析。

密钥走环境变量（不进文件、不进镜像），其余设置都在 `config/aiops.yaml`：

```bash
cp .env.example .env
# 编辑 .env，填入密钥（DeepSeek 控制台申请，或任意 OpenAI 兼容服务）
#   LLM_API_KEY=sk-xxxxxxxx
# 模型名与服务地址改 config/aiops.yaml 的 llm: 段即可，不用碰代码
```

> **Docker 部署时 `.env` 放在仓库根目录即可，不用再加参数。**
> `deploy/docker-compose.yml` 用 `env_file: ../.env` 按路径读取，与你在哪个目录执行无关
>（此写法需要 Compose v2.24+，`docker compose version` 自查）。
> 改完 `.env` 必须 `docker compose up -d --force-recreate` —— 容器只在创建时读环境变量，
> 光 `restart` 不会更新。
> 老版本 Compose 若报 `env_file 应为字符串`，改用 `docker compose --env-file ../.env up -d`。

验证是否真的接上了（不用等诊断跑完）：

```bash
curl -X POST http://127.0.0.1:18080/api/v1/system/llm-test \
  -H "Content-Type: application/json"
# {"configured":true,"model":"deepseek-chat","ok":true,"latency_ms":780,"reply":"模型可用",...}
```

`ok:false` 时 `error` 字段会直接说是密钥错（401）、模型名错（404）、还是网络不通；
返回里还带 `diagnosis`（分段结论）与 `proxy_env`（环境里的代理变量）。

> **同一份 .env，本地能连上模型、服务器连不上？**
> 配置只决定「请求发给谁」，通不通取决于「从哪发」。服务器上先跑一次分段诊断，
> 它会依次测：配置 → 代理 → DNS → TCP → HTTP，并直接给出判定：
>
> ```bash
> docker compose exec ai-ops-agent python -m app.cli.netcheck
> # 结论：目标端口连不上，请求发不出去（与密钥无关）
> # 判定：tcp_unreachable
> #   [通过] dns     api.deepseek.com → 116.169.184.167（67ms）
> #   [失败] tcp     连接 api.deepseek.com:443 失败：ConnectTimeout（8000ms）
> #   → TCP 不通：服务器大概率没有出网权限（安全组/防火墙/内网隔离）
> ```
>
> 三种高频原因，对应三种判定：
>
> | 判定 | 含义 | 处理 |
> |---|---|---|
> | `tcp_unreachable` + 提示里出现代理 | 继承了不可达的代理（容器里 `127.0.0.1` 指容器自己） | 设 `LLM_TRUST_ENV=false`（默认值）直连，或把代理写成宿主机内网 IP |
> | `tcp_unreachable` 且无代理 | 服务器没有出网权限 | 放行安全组/防火墙到模型域名 443，或配置可用的正向代理后 `LLM_TRUST_ENV=true` |
> | `bad_key` / `bad_base_url` | 网络是通的，配置写错 | 401 查密钥，404 查 `LLM_BASE_URL` 是否带 `/v1` |
>
> 顺带说明一个默认值：模型请求**不继承** `HTTP(S)_PROXY`（`LLM_TRUST_ENV=false`），
> 与项目内其他所有 HTTP 调用一致。很多机器为装依赖设过 `http_proxy=http://127.0.0.1:7890`，
> 这个地址在容器里指向容器自身，继承后必然连不上，而本机却毫无问题 —— 这正是「本地能连、服务器不能」的典型来源。


### 1. Docker Compose（推荐）

```bash
git clone https://github.com/obc19/ai-ops-agent.git
cd ai-ops-agent
cp .env.example .env            # 密钥、数据源、告警渠道都写这里（根目录，compose 会自动读）
cd deploy
docker compose up -d --build    # 不需要 --env-file，compose 里已指向 ../.env
# 打开 http://127.0.0.1:18080
```

> **密钥明明填了，`netcheck` 还是报「未配置」？**
> 先分清是「变量没进容器」还是「密钥无效」，一条命令即可：
>
> ```bash
> docker compose exec ai-ops-agent env | grep -i llm     # 有值 → 注入正常；空/没有 → 注入链路问题
> docker compose config | grep -i -A2 llm                # 看 compose 实际解析出的值
> ```
>
> 若无值：确认 `.env` 在**仓库根目录**（不是 `deploy/` 下）、已 `--force-recreate`、
> 且 `grep -n "env_file" deploy/docker-compose.yml` 指向 `../.env`（旧版本没有这段）。
> 新版 `python -m app.cli.netcheck` 会直接把「缺失」和「存在但为空」分开报，并给出对应处理。

> **页面打开只有一行「后端已启动」的提示，没有控制台？**
> 说明**运行中的镜像里没有前端产物**（前端是构建镜像第一阶段用 `vite build` 产出的，不是源码运行时才编的）。
> 两个叠加的原因：代码不是最新的（旧 Dockerfile 没有前端阶段），以及 `docker compose up -d` 只重建容器、不重建镜像。
> 按顺序走一遍：
>
> ```bash
> cd ai-ops-agent
> git pull                                              # ① 代码先最新，别拿旧 Dockerfile 重建
> grep -c "frontend-build" deploy/Dockerfile             # ② 必须是 2；是 0 就说明拉到的代码太旧
> cd deploy
> docker compose exec ai-ops-agent ls /app/frontend/dist # ③ 看当前镜像里到底有没有产物
> docker compose build --no-cache                        # ④ 重建（省 --no-cache 会复用旧层）
> docker compose up -d
> curl -s http://127.0.0.1:18080/healthz | grep -o '"console":{[^}]*}'   # ⑤ built 必须为 true
> ```
>
> - ② 为 0：远端还没有新代码，先在开发机 `git push`，服务器再 pull；
> - ④ 的日志里应该看到两个 `FROM`（`node:20-alpine` + `python:3.13-slim`）；
> - ⑤ 还是 `"built":false`：镜像没换掉，看 `docker compose config | grep image` 是不是指向了某个远端 tag。

> **启动即退出、日志里有 `unable to open database file`？**
> `-v ./data:/data` 会用宿主机目录的属主覆盖镜像内的权限，容器里的 `appuser`(1000) 写不进去。
> 镜像的 entrypoint 会在 root 启动时自动修正属主，正常情况下不用管；
> 若你的环境用了 NFS、`--user` 指定非 root 或只读挂载，手工执行一次：
>
> ```bash
> chown -R 1000:1000 deploy/data
> docker compose up -d --force-recreate
> ```
>
> 数据在 `deploy/data/aiops.db`，是 SQLite 单文件，备份直接拷这个文件即可。

### 2. 单容器

```bash
# 先构建镜像：控制台前端是在这一步编进镜像的，不构建就没有界面
docker build -f deploy/Dockerfile -t ai-ops-agent:latest .

docker run -d --name ai-ops-agent -p 18080:18080 \
  -e LLM_API_KEY=sk-xxxxxxxx \
  -e LLM_BASE_URL=https://api.deepseek.com/v1 \
  -e LLM_MODEL=deepseek-chat \
  -v $(pwd)/data:/data \
  -v $(pwd)/config:/etc/aiops:ro \
  -v /proc:/host/proc:ro \
  -e SERVER_PROC_ROOT=/host/proc \
  ai-ops-agent:latest
```

> 打开页面只有一行「后端已启动」提示 = 你跑的镜像不含前端产物，按上一节的第 2 步重建即可。

> **`-v /proc:/host/proc:ro` 是「监测服务器状态」的关键。**
> 不挂它，平台只能看到容器自己的负载与内存，节点真实状态是看不到的。
> 想同时看节点磁盘，再加 `-v /:/host/root:ro -e SERVER_DISK_PATHS=/host/root`。
> Docker Desktop（Windows / macOS）里 `/proc` 属于虚拟机，不是你的宿主系统，此时这项指标意义有限。

### 3. Kubernetes

```bash
kubectl apply -f deploy/k8s/00-namespace-rbac.yaml
kubectl -n aiops create secret generic ai-ops-agent-secrets \
  --from-literal=llm-api-key='sk-xxxxxxxx' \
  --from-literal=operator-token='<token>' --from-literal=viewer-token='<token>'
kubectl apply -f deploy/k8s/
kubectl -n aiops port-forward svc/ai-ops-agent 18080:18080
```

### 4. 源码（本地开发）

前后端分开跑，改前端代码即时热更新。

**后端**（`http://127.0.0.1:18080`，mock 模式无需任何外部依赖）：

```bash
python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r deploy/requirements.txt
cp .env.example .env                              # 填 LLM_API_KEY（不填退化为规则模式）
python -m app.main
```

也可以 `MOCK_MODE=true PORT=18080 python -m app.main`。仓库里有 Makefile（`make dev` / `make test`），
但 Windows 默认没装 make，直接用上面的 python 命令即可。

**前端**（另开一个终端，`http://localhost:5173`，`/api`、`/_mock` 自动代理到 18080）：

```bash
cd frontend
npm install
npm run dev
```

> 用 `localhost` 而不是 `127.0.0.1` 打开 5173：Vite 默认只监听 IPv6 的 `::1`，
> 在部分环境里 `127.0.0.1:5173` 会连不上而 `localhost:5173` 正常。

**单端口模式**（前端构建产物由 FastAPI 直接托管，只暴露 18080）：

```bash
cd frontend && npm run build && cd ..
python -m app.main
```

`frontend/dist/index.html` 存在时 `/` 返回控制台、`/assets` 由后端挂载；不存在时返回一个静态提示页。

**改端口**：`PORT=8001 python -m app.main`，同时把 `frontend/vite.config.ts` 里 proxy 的
`target` 改成同一个地址，否则前端 dev 页面的请求会打到空端口。

**测试与自证**：

```bash
python -m pytest -q      # 单元 + 接口测试
python tools/demo.py     # 端到端：注入故障 → 诊断 → 分级告警 → 入库
```

**处置与对话的默认开关**（保守起步，要真动手需显式打开）：

```yaml
# config/aiops.yaml
remediation:
  enabled: false      # 总开关
  shadow_mode: true   # 影子模式：全链路照跑，只记录"本来会做什么"
chat:
  enabled: true       # 对话页；未配 LLM_API_KEY 时只有规则能覆盖的指令可用
```

三档语义：`enabled=false + shadow=false` 完全不介入；`enabled=false + shadow=true`（默认）
判定并留痕但不执行；`enabled=true + shadow=false` 才真正执行。
运行时可 `PUT /api/v1/remediation/switch` 切换（写库，不用重启）。

### 确认跑的是 AI 而不是规则

诊断详情页报告末尾会写 `LLM 参与：是/否`；审计页能看到 `llm_egress` 记录（模型名、脱敏命中项、往返内容预览）。

```bash
curl "http://127.0.0.1:18080/api/v1/audit?egress_only=true"
```

### 看一眼完整闭环

注入故障 → 自动检测诊断 → 分级告警 → 确认入库：

```bash
curl -X POST http://127.0.0.1:18080/_mock/fault \
  -H "Content-Type: application/json" -d '{"target":"order-service","severity":"P0"}'

curl -X POST http://127.0.0.1:18080/api/v1/diagnostics/detect \
  -H "Content-Type: application/json" -d '{"notify":true}'

ops-cli alerts && ops-cli report <诊断ID>
```

更多场景（接真实 Prometheus、Alertmanager 接入、飞书加签、多集群、鉴权、模型配置与排错）见 **[docs/USAGE.md](docs/USAGE.md#6-常见使用示例)**。

---

## 配置：挂载一个目录就够了

所有可变项都在仓库根目录的 `config/` 里，运行时整目录挂载到 `/etc/aiops`：

```bash
docker run -v $(pwd)/config:/etc/aiops:ro ... ai-ops-agent:latest
```

```
config/
├── aiops.yaml              # 主配置：运行模式 / 数据源 / 服务器 / 模型 / 告警 / 鉴权 / 超时
├── rules-detection.yaml    # 检测规则：阈值、环比、3σ 基线、日志正则（含服务器层与拨测层）
├── rules-desensitize.yaml  # 脱敏规则：IP、Token、账号、主机名
├── probes.yaml             # 主动拨测目标：要监控的 URL 列表
└── clusters.example.yaml   # 多集群模板，复制为 clusters.yaml 才生效
```

优先级：**环境变量 > `.env` > `config/aiops.yaml` > 代码默认值**。
所以「文件里写常态、环境变量做临时覆盖」两套都成立，老部署方式不会失效。
字段含义与完整示例见 [USAGE.md 第 4 章](docs/USAGE.md#4-配置文件挂载--环境变量覆盖)。

| 常改的项 | 位置 |
| --- | --- |
| `LLM_API_KEY` | 建议环境变量（密钥不进文件），模型名/地址在 `llm:` |
| 数据源地址 | `sources:` 段 |
| 宿主机 `/proc` 路径、磁盘路径 | `server:` 段 |
| 要拨测的 URL | `probes.yaml` 的 `targets:` |
| 检测周期、告警冷却 | `detection:` 段 |
| 检测阈值（含服务器层） | `rules-detection.yaml` |
| 告警渠道 Webhook | `alerting:` 段 |
| 三角色 Token | `auth:` 段或环境变量 |

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `MOCK_MODE` | `true` | 用内置 mock 数据源，无需外部依赖 |
| `PORT` / `DATA_DIR` | `18080` / `./data` | 服务端口与数据目录（SQLite、向量库、审计） |
| `SERVER_ENABLED` | `true` | 服务器本体采集开关 |
| `SERVER_PROC_ROOT` | `/proc` | 读哪个 `/proc`；容器内看宿主机填 `/host/proc` |
| `SERVER_DISK_PATHS` | `/` | 磁盘使用率路径，逗号分隔 |
| `PROBE_ENABLED` / `PROBE_CONFIG` | `true` / 空 | 拨测开关与目标文件路径 |
| `PROMETHEUS_URL` / `ELASTICSEARCH_URL` / `JAEGER_URL` | 空 | 数据源地址，留空则该适配器跳过（**都不是必需**） |
| `ENABLE_K8S_ADAPTER` | `false` | K8s 采集开关；集群内检测到 ServiceAccount、或配了 `KUBERNETES_API_URL` 时**自动启用**，无需设置 |
| `KUBERNETES_API_URL` / `KUBERNETES_TOKEN` | 空 | 集群外运行时的 API 地址与只读 token |
| `KUBERNETES_NAMESPACES` | 空 | 只看这些命名空间的 Pod/Deployment，逗号分隔；留空=全部 |
| `ENABLE_TRACE_AGENT` | `false` | 链路 Agent 开关（需要 Jaeger 或手工拓扑） |
| `LLM_API_KEY` | 空 | **必填**。不填则退化为规则模式（无 AI 推理） |
| `LLM_BASE_URL` / `LLM_MODEL` | DeepSeek | 任意 OpenAI 兼容服务 |
| `EMBEDDING_BASE_URL` / `EMBEDDING_MODEL` | 空 | 经验向量化，留空用哈希向量兜底 |
| `KNOWLEDGE_BACKEND` | `simple` | `simple` / `chroma` / `faiss` |
| `DETECT_INTERVAL` | `10` | 轮询周期（秒），决定检测延迟 |
| `ALERT_CHANNELS` | 四渠道全开 | 逗号分隔，如 `feishu,webhook` |
| `CLUSTERS_CONFIG` | 空 | 多集群 YAML 路径或内联内容 |
| `AUTH_TOKEN` / `OPERATOR_TOKEN` / `VIEWER_TOKEN` | 空 | 三角色 Token，全空则本地体验模式 |

---

## 项目结构

```
config/                     # 唯一配置源（挂载到 /etc/aiops 即可整体替换）
├── aiops.yaml              #   主配置
├── rules-detection.yaml    #   检测规则
├── rules-desensitize.yaml  #   脱敏规则
├── workflows.yaml          #   取证工作流（trigger → steps，只读）
├── probes.yaml             #   主动拨测目标
└── clusters.example.yaml   #   多集群模板

app/                        # 运行时程序，不含任何配置值
├── main.py                 #   FastAPI 入口（API + 静态控制台 + 健康检查）
├── config/                 #   Pydantic 配置、YAML 配置源、常量、多集群加载
├── models/                 #   事件 / 诊断 / 告警 / 经验 / 集群模型
├── collectors/             #   采集适配器（Prometheus / ES / Jaeger / K8s / 服务器 / 拨测）
├── detection/              #   异常检测（阈值 / 基线 / 日志规则 / K8s 事件规则）
├── gateway/                #   数据安全网关（脱敏 + 分流路由 + 审计）
├── agents/                 #   四类 Agent + 编排中枢 + 报告渲染
├── workflows/              #   取证工作流（触发器 / 只读 Provider / 执行护栏）
├── alerting/               #   告警策略 / 聚合升级 / 多渠道通知
├── knowledge/              #   向量库 / RAG / 经验流转
├── storage/                #   SQLite 仓储
├── api/                    #   REST 路由
├── cli/                    #   命令行工具 ops-cli
├── mock/                   #   mock 世界（可注入故障）
├── services/               #   诊断闭环流水线
└── scheduler.py            #   轮询检测调度

frontend/                   # Vue 3 + TS 控制台（构建产物打进镜像）
deploy/                     # 构建与部署：Dockerfile / compose / k8s 清单 / requirements.txt
docs/                       # 使用手册、变更日志、贡献指南、安全说明
tools/                      # 开发脚本：demo.py 端到端自证、verify_workflows.py 无集群验证取证（不打进镜像）
tests/                      # pytest
```

**仓库根目录只留门面**：`README.md`、`LICENSE`、`Makefile`、`pyproject.toml`（打包元数据，必须在根）、`.env.example`。
文档进 `docs/`、依赖清单进 `deploy/`、脚本进 `tools/`，运行时镜像只 COPY `app/` + `config/` + 前端产物。

---

## 文档

| 文档 | 内容 |
| --- | --- |
| [docs/USAGE.md](docs/USAGE.md) | **完整使用手册**：环境依赖、四种安装方式、全部配置项、控制台/API/CLI 用法、8 个典型场景、运维与故障排查 |
| [docs/CHANGELOG.md](docs/CHANGELOG.md) | 版本变更记录 |
| [docs/CONTRIBUTING.md](docs/CONTRIBUTING.md) | 开发环境、代码规范、提交约定 |
| [docs/SECURITY.md](docs/SECURITY.md) | 漏洞报告方式与安全边界 |
| [.env.example](.env.example) | 全部环境变量模板，复制为 `.env` 即可用 |
| [config/aiops.yaml](config/aiops.yaml) | 主配置模板，全部字段带注释 |
| [config/clusters.example.yaml](config/clusters.example.yaml) | 多集群配置示例 |

---

## 已知边界

- **诊断不自动处置**：只给结论与可执行步骤，重启、扩缩容等写操作由管理员执行
- **收敛依赖拓扑质量**：拓扑来自 span 父子关系，采样率过低或有大量异步调用（MQ、定时任务）时会漏边，
  需要手工补 `topology.dependencies`；没有拓扑时不会猜测
- **服务器监测依赖 `/proc`**：Linux 才有；容器需挂载宿主机 `/proc`，Docker Desktop 下只能看到虚拟机
- **看不到客户端侧**：拨测覆盖 DNS / 建连 / TLS / 首字节，但前端渲染、CDN 命中、真实用户分布不在范围内
- **单副本运行**：进程内调度 + SQLite 单写，多副本会重复检测、重复告警、分裂知识库
- **Agent 为单轮推理**：规则与 LLM 双路径，尚未做多轮工具调用与自主规划
- **模型密钥需自带**：镜像不含任何密钥，未配置时降级为规则模式（横幅与 `/healthz` 会明示）
- **链路 / K8s 适配器默认关闭**：需显式开启对应开关
- **内嵌向量库适合中小规模**：经验上万条建议切 `KNOWLEDGE_BACKEND=chroma`
- **报告不产出 PDF**：提供 JSON 与 Markdown（`GET /api/v1/diagnostics/{id}/markdown`）

## 路线图

- [ ] 自动处置 / 自愈（重启、扩缩容）
- [ ] 告警降噪的 AI 关联分析
- [ ] 多租户与细粒度 RBAC
- [ ] Helm Chart 与多副本部署
- [ ] 插件市场与社区采集器生态
- [ ] 多轮工具调用（让 Agent 自己查指标，而不是一次性喂上下文）

## 许可

[MIT](LICENSE)
