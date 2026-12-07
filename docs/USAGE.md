# ai-ops-agent 使用文档

> 适用版本：**v0.7.0**　｜　协议：MIT　｜　仓库：<https://github.com/obc19/ai-ops-agent>

本文覆盖从零安装到日常使用的全部环节：项目能做什么、需要什么环境、怎么装、怎么配、怎么用、出问题怎么查。只想先跑起来看效果，直接跳到 [3.1 用 Docker Compose 启动](#31-用-docker-compose-启动推荐) 或 [3.4 用源码启动](#34-用源码启动本地开发)。

**目录**

1. [项目简介](#1-项目简介)
2. [环境依赖](#2-环境依赖)
3. [安装与启动](#3-安装与启动)
4. [配置：文件挂载与环境变量](#4-配置文件挂载--环境变量覆盖)
5. [基本用法](#5-基本用法)
6. [常见使用示例](#6-常见使用示例)
7. [数据、备份与运维](#7-数据备份与运维)
8. [故障排查](#8-故障排查)
9. [自测与验收](#9-自测与验收)
10. [能力边界](#10-能力边界)

---

## 1. 项目简介

### 1.1 它解决什么问题

线上出故障时，值班同学要在指标、日志、链路、集群事件四个系统之间来回跳，凭经验拼出根因，再把结论写成告警发出去。这套动作重复、耗时、且高度依赖个人经验。

ai-ops-agent 把这套动作自动化：**统一采集 → 自动检测异常 → 多 Agent 协同定位根因 → 分级告警 → 人工确认后沉淀经验**。经验入库后，下一次相似故障会通过 RAG 命中历史结论，越用越准。

### 1.2 它是什么、不是什么

| 是 | 不是 |
| --- | --- |
| 一个**消费方**工具：读取 Prometheus / Elasticsearch / Jaeger / Kubernetes 的只读 API | 不是采集器，不替代 node-exporter、fluent-bit、OTel Collector |
| 单容器应用，进程内包含采集、检测、诊断、告警、控制台 | 不是需要一整套微服务编排的平台 |
| 默认 mock 模式，无外部依赖即可跑通全链路 | 不是在 mock 模式下就能替代真实故障演练 |
| 支持自动诊断与建议，最终处置仍需人确认 | 不做自动重启 / 扩缩容等写操作 |

### 1.3 工作原理

```
Prometheus ┐
ELK/ES     ├─ 只读查询 ─→ 采集适配器 ─→ 标准化事件 ─→ 异常检测（阈值/环比/3σ/日志规则）
Jaeger     │                                                    │
K8s events ┘                                                    ▼
                                              编排中枢（超时 12s/Agent，总预算 45s）
                                     ┌──────────────┬──────────────┐
                                 指标 Agent      日志 Agent      链路 Agent
                                     └──────────────┴──────┬───────┘
                                                           ▼
                                      根因 Agent + RAG 检索历史经验
                                                           ▼
                                脱敏网关（外发前脱敏；失败一律拦截）
                                                           ▼
                                        脱敏后内容 → 外部 LLM（必配）
                                                           ▼
                                        P0/P1/P2 分级告警 → 飞书/钉钉/邮件/Webhook
                                                           ▼
                                        人工确认 → 经验草稿 → 入库 → 反哺下次诊断
```

关键设计取舍：

- **数据源全外接**：镜像里不捆绑 Prometheus / ES / LLM。换环境只改环境变量，不改代码。
- **脱敏只做外发前**：内部计算用原始数据，只有送 LLM / embedding 时才脱敏，避免内部链路丢信息。
- **脱敏失败 fail-closed**：网关规则异常或残留敏感值未清干净时，直接拦截外发并生成 P1 自告警，不冒险放行。
- **单副本运行**：采集调度与 SQLite 都在进程内，多副本会重复检测、重复告警、分裂知识库。

---

## 2. 环境依赖

### 2.1 运行方式一：Docker（推荐）

| 项 | 要求 |
| --- | --- |
| Docker | 20.10+（使用 compose 需 v2 插件） |
| 内存 | 建议分配 512MB（设计目标：空闲占用 ≤256MB） |
| 磁盘 | 镜像 <300MB（含前端产物）+ 数据目录（按 `RETENTION_DAYS` 增长） |
| 网络 | 容器需能访问数据源地址与 LLM 地址；控制台端口 18080 |

无需预装 Python、Node，前端产物已打包在镜像内。

### 2.2 运行方式二：源码

| 项 | 要求 | 说明 |
| --- | --- | --- |
| Python | **3.11+** | `pyproject.toml` 已声明 `requires-python >=3.11` |
| Node.js | 20+（仅构建前端需要） | 只跑后端 API 可不装，页面会提示「前端尚未构建」 |
| 依赖包 | 见 `deploy/requirements.txt` | FastAPI / uvicorn / httpx / Pydantic v2 / PyYAML / pytest |
| 操作系统 | Linux / macOS / Windows | Windows 控制台需注意编码，见 [8. 故障排查](#8-故障排查) |

### 2.3 外部依赖（按需接入）

数据源**全部可选**，没配的模块自动跳过，不影响其他链路。但 **LLM 不是可选项**——它是这个项目叫「AI」Ops 的原因。

| 依赖 | 用途 | 相关变量 |
| --- | --- | --- |
| **外部 LLM**（DeepSeek 等 OpenAI 兼容接口） | **诊断 / 根因 / 报告撰写，必配** | `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY` |
| Prometheus | 指标查询（每轮 4 个 PromQL），**可选** | `PROMETHEUS_URL` |
| Elasticsearch（ELK） | 日志检索（4 条日志规则），**可选** | `ELASTICSEARCH_URL` / `ELASTICSEARCH_INDEX` |
| Jaeger | 链路查询，**可选** | `JAEGER_URL` + `ENABLE_TRACE_AGENT=true` |
| Kubernetes apiserver | Pod/节点/副本/事件（**裸集群的主信号**） | K8s 内运行零配置自动启用；集群外配 `KUBERNETES_API_URL` / `KUBERNETES_TOKEN` |
| metrics-server | 仅补 Pod/Node 的 CPU、内存用量，**可选** | 集群侧组件，装了自动识别 |
| Embedding 接口 | 经验向量化 | `EMBEDDING_BASE_URL` / `EMBEDDING_MODEL` / `EMBEDDING_API_KEY` |
| 飞书 / 钉钉 / SMTP / Webhook | 告警送达 | `FEISHU_WEBHOOK` 等，见 [4.12](#412-告警渠道) |

> **不配 LLM 会发生什么（必须知道）**：Agent 全部走内置规则，结论是「命中固定条件 → 套模板」，没有推理；报告置信度天然偏低，末尾标注 `LLM 参与：否`。
> 此时链路仍然完整可跑，告警照发，但它已经不是 AI 分析了。系统会通过三种方式提醒你：
>
> 1. 启动日志打印一段带 `====` 框的 WARNING；
> 2. 控制台顶部红色横幅，写明「当前没有接入大模型」并给出配置片段；
> 3. `GET /healthz` 返回 `"llm": {"configured": false, "mode": "rules"}`。
>
> 不配 embedding 时用内置哈希向量兜底，RAG 仍可用但语义精度有限——这条影响小，可以后补。

---

## 3. 安装与启动

### 3.0 先准备模型（否则后面的「AI 分析」只是规则模板）

任选一个 OpenAI 兼容服务，拿到三样东西：`API Key`、`Base URL`、`模型名`。

| 服务 | `LLM_BASE_URL` | `LLM_MODEL` 示例 |
| --- | --- | --- |
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat` |
| 阿里通义 | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` |
| 月之暗面 Kimi | `https://api.moonshot.cn/v1` | `moonshot-v1-8k` |
| 智谱 | `https://open.bigmodel.cn/api/paas/v4` | `glm-4-plus` |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini` |
| 自建 vLLM / Ollama | `http://<host>:8000/v1` | 部署时的模型名 |

写好 `.env`（仓库根目录有 `.env.example` 可直接复制）：

```bash
LLM_API_KEY=sk-xxxxxxxx
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_MODEL=deepseek-chat
```

> 密钥只走环境变量，不进配置文件、不进镜像、不在接口里回显（`/api/v1/system/llm` 只返回打码值 `sk-x…abcd`）。

### 3.1 用 Docker Compose 启动（推荐）

```bash
git clone https://github.com/obc19/ai-ops-agent.git
cd ai-ops-agent && cp .env.example .env    # 密钥写这里（仓库根目录）
cd deploy
docker compose up -d --build               # compose 已用 env_file 指向 ../.env
docker compose logs -f ai-ops-agent        # 看启动日志
```

> 改完 `.env` 要 `docker compose up -d --force-recreate`：容器只在创建时读取环境变量，
> `restart` 不会更新。用 `docker compose exec ai-ops-agent env | grep -i llm` 确认值真的进容器了。

启动日志里应有一行：`模型已接入：deepseek-chat @ api.deepseek.com（密钥 sk-x…abcd）`。
如果看到的是 `====` 框住的「未检测到 LLM_API_KEY」，说明环境变量没传进容器。

打开 <http://127.0.0.1:18080> 即为控制台。默认 `MOCK_MODE=true`，无需任何数据源即可看到完整链路。

停止与清理：

```bash
docker compose down          # 停止并移除容器，数据保留在 deploy/data
```

### 3.2 用单容器启动

```bash
docker run -d --name ai-ops-agent -p 18080:18080 \
  -e MOCK_MODE=true \
  -e LLM_API_KEY=sk-xxxxxxxx \
  -e LLM_BASE_URL=https://api.deepseek.com/v1 \
  -e LLM_MODEL=deepseek-chat \
  -v $(pwd)/data:/data \
  ghcr.io/obc19/ai-ops-agent:latest

docker logs -f ai-ops-agent | head -5     # 确认「模型已接入」
```

接真实环境时把环境变量换成实际值（建议用 `--env-file .env` 传入，模板见仓库根目录 `.env.example`）：

```bash
docker run -d --name ai-ops-agent -p 18080:18080 \
  -e MOCK_MODE=false \
  -e PROMETHEUS_URL=http://prometheus.monitoring:9090 \
  -e ELASTICSEARCH_URL=http://elasticsearch.logging:9200 \
  -e LLM_API_KEY=sk-xxxx \
  -v /opt/aiops/data:/data \
  ghcr.io/obc19/ai-ops-agent:latest
```

### 3.3 部署到 Kubernetes

清单在 `deploy/k8s/`，按序号执行：

```bash
# 1) 命名空间 + 只读 ClusterRole/ServiceAccount
kubectl apply -f deploy/k8s/00-namespace-rbac.yaml

# 2) 凭据（Token 与 LLM Key 走 Secret，不写进清单）
kubectl -n aiops create secret generic ai-ops-agent-secrets \
  --from-literal=operator-token='<operator-token>' \
  --from-literal=viewer-token='<viewer-token>' \
  --from-literal=llm-api-key='<llm-api-key>'

# 3) 配置目录（仓库 config/ 整目录，不内联、不复制）
kubectl -n aiops create configmap ai-ops-agent-config \
  --from-file=config/aiops.yaml \
  --from-file=config/rules-detection.yaml \
  --from-file=config/rules-desensitize.yaml

# 4) PVC / Deployment / Service / Ingress / NetworkPolicy
kubectl apply -f deploy/k8s/10-config.yaml
kubectl apply -f deploy/k8s/20-workload.yaml
kubectl apply -f deploy/k8s/30-ingress-networkpolicy.yaml

kubectl -n aiops rollout status deploy/ai-ops-agent
kubectl -n aiops port-forward svc/ai-ops-agent 18080:18080
```

ConfigMap 挂到 `/etc/aiops`，`CONFIG_DIR` 已在清单里指好。没建这个 ConfigMap 也能起（`optional: true`），
此时用镜像内置的 `/app/config` 默认值。改配置后 `kubectl rollout restart deploy/ai-ops-agent` 生效。

集群内运行时有两个便利点：

- **K8s 适配器免配置**：自动读取 ServiceAccount 挂载的 token 与 `ca.crt`，直连 `https://kubernetes.default.svc`，不用填 `KUBERNETES_API_URL`。
- **RBAC 只读**：`00-namespace-rbac.yaml` 里的 ClusterRole 仅含 `get / list / watch`，不会对集群做任何写操作。

> **必须单副本**：`replicas: 1` + `strategy: Recreate` 不是示例值，而是架构约束（进程内调度 + SQLite 单写 + PVC 是 `ReadWriteOnce`）。要 HA 需先把状态外置到 PostgreSQL，再给调度加选主。

### 3.4 用源码启动（本地开发）

```bash
python -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r deploy/requirements.txt

MOCK_MODE=true PORT=18080 python -m app.main
```

PowerShell 不支持前置赋值，改用：

```powershell
$env:MOCK_MODE="true"; $env:PORT="18080"; $env:LLM_API_KEY="sk-xxxxxxxx"
python -m app.main
```

前端两种模式：

```bash
cd frontend
npm install
npm run dev     # 开发用：http://127.0.0.1:5173，热更新，/api 已代理到 18080
npm run build   # 构建产物，之后由 FastAPI 在 / 直接托管
```

装成命令后用 `ops-cli` 代替 `python -m app.cli.ops_cli`：

```bash
pip install -e .        # 用 editable 安装，CLI 才能找到仓库里的 config/
```

> `ops-cli` 需要读取 `config/`。用 `pip install .`（非 editable）装到 site-packages 时，
> 请显式指定配置目录：`export CONFIG_DIR=/path/to/aiops-agent/config`。

### 3.5 验证模型确实连通（3 秒，不用等诊断跑完）

服务起来后先做这一步，能省掉后面 90% 的「为什么报告像模板」的排查。

```bash
curl -X POST http://127.0.0.1:18080/api/v1/system/llm-test
```

成功：

```json
{"configured": true, "model": "deepseek-chat", "provider": "api.deepseek.com",
 "latency_ms": 812, "ok": true, "reply": "模型可用", "error": ""}
```

失败时会直接告诉你卡在哪一层，`error` 形如：

| 返回 | 含义 | 处理 |
| --- | --- | --- |
| `ok:false, error:"未配置模型密钥…"` | 环境变量没传进去 | 检查 `docker exec <c> env \| grep LLM` |
| `HTTP 401` | 密钥错 / 已失效 / 欠费 | 换 key |
| `HTTP 404` | `LLM_MODEL` 名字不对 | 按服务商文档改模型名 |
| `HTTP 400 ... model` | 该服务不支持这个模型名 | 同上 |
| `网络错误：ConnectTimeout` | 容器出不了网 / 需要代理 | 检查出口，或在 `LLM_BASE_URL` 用可达的代理地址 |

控制台等价操作：顶部绿色横幅右侧「测试连接」按钮，结果直接显示往返耗时；未配置时顶部是红色横幅。

### 3.6 启动后确认

| 地址 | 用途 |
| --- | --- |
| `http://127.0.0.1:18080/` | 控制台（总览 / 告警 / 诊断 / 知识库 / 审计） |
| `http://127.0.0.1:18080/docs` | OpenAPI 交互文档，可直接试调接口 |
| `http://127.0.0.1:18080/healthz` | 健康检查：调度器状态、已跑轮次、运行时长、**模型是否接入** |

```bash
curl -s http://127.0.0.1:18080/healthz
# {"status":"ok","version":"0.3.0","mock_mode":true,"scheduler_running":true,
#  "scheduler_rounds":8,"uptime_seconds":82.4,
#  "llm":{"configured":true,"model":"deepseek-chat","provider":"api.deepseek.com","mode":"llm"}}
```

`llm.mode` 为 `rules` 就说明当前没接模型——此时 `/api/v1/system/llm-test` 会给出具体原因。

`curl` 走本地代理导致 502 时，加 `--noproxy '*'` 或设 `NO_PROXY=127.0.0.1,localhost`。

---

## 4. 配置：文件挂载 + 环境变量覆盖

配置不再散落在代码里，也不再依赖仓库内的相对路径。**唯一事实来源是 `config/` 目录**，
运行时整目录挂载到容器即可，改配置不用重打镜像。

### 4.0 配置来源与优先级

```
构造参数  >  环境变量  >  .env  >  config/aiops.yaml  >  代码默认值
```

- **日常改配置**：编辑 `config/aiops.yaml`，重启容器生效。
- **临时覆盖某一项**：加环境变量，例如 `-e LLM_API_KEY=sk-xxx` 会盖掉文件里的 `llm.api_key`。
- 优先级高的赢，不存在「文件改了环境变量没生效」的歧义。

**配置文件发现顺序**（第一个存在的生效）：

| 顺序 | 位置 | 用途 |
| --- | --- | --- |
| 1 | `CONFIG_FILE` 指定的文件 | 完全自定义路径 |
| 2 | `CONFIG_DIR`/aiops.yaml | 挂载到非常规路径时用 |
| 3 | `/etc/aiops/aiops.yaml` | **容器挂载约定路径**（推荐） |
| 4 | `/app/config/aiops.yaml` | 镜像内置默认值 |

规则文件（检测规则、脱敏规则）与 `clusters.yaml` 的解析顺序相同：
**挂载目录优先 → 镜像内置兜底**。所以只挂 `aiops.yaml`、不带规则文件也能正常跑。

### 4.1 config/ 目录结构

```
config/
├── aiops.yaml              # 主配置：运行模式、数据源、模型、告警、鉴权、超时
├── rules-detection.yaml    # 检测规则：阈值 / 环比 / 3σ 基线 / 日志正则
├── rules-desensitize.yaml  # 脱敏规则：IP、Token、账号、主机名等
├── clusters.example.yaml   # 多集群模板，复制为 clusters.yaml 才生效
└── .env.example → 根目录   # 环境变量清单（仅覆盖时使用）
```

`config/` 里**没有任何密钥**，可以安全地进 Git；密钥通过环境变量或 Secret 注入。

### 4.2 三种挂载方式

**Docker（单容器）**

```bash
docker run -d --name ai-ops-agent -p 18080:18080 \
  -v $(pwd)/config:/etc/aiops:ro \
  -e LLM_API_KEY=sk-xxxx \
  -v $(pwd)/data:/data \
  ghcr.io/obc19/ai-ops-agent:latest
```

**Docker Compose**

`deploy/docker-compose.yml` 里已写好挂载，直接：

```bash
cd deploy && docker compose up -d --build     # 用户配置由 env_file: ../.env 注入
```

**Kubernetes**

ConfigMap 整目录挂载（仓库 `config/` 是唯一来源，不内联、不复制）：

```bash
kubectl -n aiops create configmap ai-ops-agent-config \
  --from-file=config/aiops.yaml \
  --from-file=config/rules-detection.yaml \
  --from-file=config/rules-desensitize.yaml
kubectl -n aiops rollout restart deploy/ai-ops-agent     # 改完配置重启生效
```

**不想挂载也能跑**：镜像内置了同一份 `config/`，不挂载时用内置默认值。
挂载的意义是「不改镜像就能改行为」。

### 4.3 修改后如何生效

| 内容 | 生效方式 |
| --- | --- |
| `aiops.yaml` 绝大多数项 | 重启进程 / 容器（`kubectl rollout restart`） |
| 检测规则、脱敏规则 | 同上；规则文件损坏时 **fail-closed**（跳过检测并告警），不会误判 |
| 环境变量 | 重启容器 |

> 配置写错不会让服务起不来：解析失败只打 ERROR 日志并回退到环境变量与默认值。
> 但**字段名写错会被明确告警**（`配置文件 ... 中存在无法识别的字段（已忽略）：xxx`），
> 避免「看起来配了、其实没生效」。

### 4.4 常见配置片段

```yaml
# 接真实数据源
runtime: {mock_mode: false}
sources:
  prometheus_url: http://prometheus.monitoring:9090
  elasticsearch_url: http://elasticsearch.logging:9200

# 换模型（任意 OpenAI 兼容服务）
llm:
  base_url: https://dashscope.aliyuncs.com/compatible-mode/v1
  model: qwen-plus

# 收紧检测
detection: {interval: 5, alert_cooldown: 600}
```

### 4.5 字段参考（对应 aiops.yaml 分区）


| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `MOCK_MODE` | `true` | `true` 用内置 mock 数据源，无需外部依赖；`false` 走真实数据源 |
| `HOST` / `PORT` | `0.0.0.0` / `18080` | 监听地址与端口，控制台与 API 共用 |
| `DATA_DIR` | `./data` | SQLite、向量库、审计日志的存放目录 |
| `LOG_LEVEL` | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` |
| `DETECT_INTERVAL` | `10` | 轮询检测周期（秒），决定故障发现延迟 |
| `RETENTION_DAYS` | `30` | 告警 / 诊断 / 审计的保留天数（经验不自动清理） |

### 4.6 服务器本体与主动拨测

这两个是平台**自带**的信号源，不依赖任何外部监控组件。

**服务器本体**（`server:` 段）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `SERVER_ENABLED` | `true` | 采集开关 |
| `SERVER_PROC_ROOT` | `/proc` | 读哪个 `/proc`。容器内看宿主机填 `/host/proc` |
| `SERVER_DISK_PATHS` | `/` | 磁盘使用率路径，多个用逗号分隔 |
| `SERVER_SAMPLE_INTERVAL_MS` | `300` | 两次 CPU 采样间隔，用于算瞬时使用率 |

全部指标来自 `/proc`，**只读、不执行任何命令**：

| 指标 | 含义 | 默认阈值 |
| --- | --- | --- |
| `host_load_per_core` | 每核负载 | ≥2 警告 / ≥4 严重 |
| `host_cpu_usage_percent` | CPU 使用率 | ≥85 / ≥95 |
| `host_cpu_iowait_percent` | IO 等待占比 | ≥20 |
| `host_memory_used_percent` | 内存使用率 | ≥90 |
| `host_swap_used_percent` | Swap 使用率 | ≥30 |
| `host_disk_used_percent` | 磁盘使用率 | ≥85 / ≥95 |
| `host_fd_used_percent` | 文件描述符使用率 | ≥80 / ≥90 |
| `host_tcp_established` | 已建立连接数 | 环比 +200% |
| `host_process_count` | 进程数 | — |
| `host_zombie_processes` | 僵尸进程数 | ≥10 |

容器里要看宿主机（而不是容器自身）：

```bash
docker run -v /proc:/host/proc:ro -v /:/host/root:ro \
  -e SERVER_PROC_ROOT=/host/proc -e SERVER_DISK_PATHS=/host/root \
  ghcr.io/obc19/ai-ops-agent:latest
```

K8s 清单已内置 `hostPath: /proc` 只读挂载，无需额外配置。

> **两种看不到节点的情况**：一是没挂 `/proc`，此时只监测容器自身，`GET /api/v1/host` 会返回
> `available:false` 并在原因里写明；二是在 Docker Desktop（Windows / macOS）里跑，
> `/proc` 属于虚拟机，不是你的宿主系统。

**主动拨测**（`probes.yaml`）

```yaml
targets:
  - name: web-prod
    url: https://www.example.com/
    expect_status: 200
```

平台按检测周期访问这些 URL，并把一次访问拆成五段，用来回答「用户说慢，慢在哪」：

| 指标 | 含义 | 指向的问题 |
| --- | --- | --- |
| `probe_dns_ms` | DNS 解析 | 解析链路 / 内网 DNS |
| `probe_connect_ms` | TCP 建连 | 网络链路 / 防火墙 |
| `probe_tls_ms` | TLS 握手 | 证书 / 加密协商 |
| `probe_ttfb_ms` | 首字节时间 | **服务端处理** |
| `probe_total_ms` | 端到端总耗时 | 用户感知 |
| `probe_ok` | 状态码是否符合预期 | 可用性 |

默认阈值：总耗时 ≥1500ms 警告 / ≥3000ms 严重，TTFB ≥800ms，DNS ≥200ms，建连 ≥300ms，
`probe_ok=0` 直接 P0。

两个实现细节值得知道：首次请求会**预热后丢弃**（否则冷启动开销会把建连耗时虚高 300ms 并误报）；
请求失败时**只报 `probe_ok` 一条**，不再叠加 total / ttfb 分段告警。

### 4.7 服务依赖拓扑与根因收敛

这是**把 N 条告警压成 1 条**的地方：多个服务同时异常时，靠调用关系判断谁是源头、谁是被带垮的。

**为什么需要它**

没有拓扑时，5 个服务一起异常就产生 5 条告警、5 份报告，每份都在独立猜根因，
人还是得自己去判断「其实是 payment 挂了把 order 拖垮」。

**数据从哪来**（按优先级合并）

| 来源 | 怎么获得 | 适用 |
| --- | --- | --- |
| 链路推导（首选） | 配 `JAEGER_URL`，平台从 span 的父子关系自动抽取 | 有分布式链路追踪 |
| 手工声明 | `topology.dependencies` | 无 trace、或异步调用（MQ / 定时任务） |
| 都没有 | 空图 | **收敛自动退化为不收敛**，不猜测 |

手工声明的写法（`config/aiops.yaml`）：

```yaml
topology:
  enabled: true
  refresh_seconds: 300          # 缓存时长；0 = 每次都用最新的
  escalate_by_impact: true      # 根因被 N 个下游连带时提升等级
  dependencies:
    api-gateway: [order-service]
    order-service: [payment-service, user-service]
```

**收敛规则**

按拓扑序（上游 → 下游）遍历异常对象：若它的某个直接上游也在异常集合里，就并入上游所在的群；
否则它自己就是源头，新建一个群。

| 场景 | 结果 |
| --- | --- |
| gateway / order / payment 全异常 | 1 组，根因 `gateway` |
| gateway 正常，order / payment 异常 | 1 组，根因 `order` |
| payment 与 user 各自异常，order 正常 | **2 组**（没有依赖关系，不合并） |
| 同一对象 3 个指标异常 | 1 组（先合并为单个异常节点） |
| 完全没有拓扑数据 | 每条独立成案，理由里写明「未做关联」 |

`escalate_by_impact=true` 时，若根因自身是 P2 但带垮了一个 P0 的下游，
根因会被提升为 P0，摘要里注明「因影响 N 个下游，等级由 P2 提升至 P0」。

**看效果**

```bash
curl -s http://127.0.0.1:18080/api/v1/topology | jq '.path'
```

```
api-gateway
  └─ order-service
    └─ payment-service
    └─ user-service
```

诊断报告的「同源影响」一节会列出被抑制的异常，「服务拓扑」一节给出该对象的上下游位置。
控制台的诊断列表里，收敛过的报告带「收敛 +N」标记。

> **拓扑为空时怎么办**：`GET /api/v1/topology` 会返回 `hint` 说明三种来源。
> 最常见的坑是 Jaeger 采样率太低——拓扑回看窗口是 2 小时，远超检测的 5 分钟窗口，
> 就是为了把低频调用也捞进来。

### 4.8 数据源（单集群）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `PROMETHEUS_URL` | 空 | Prometheus 地址，如 `http://prometheus:9090`，留空跳过该适配器 |
| `ELASTICSEARCH_URL` | 空 | ES 地址，留空跳过 |
| `ELASTICSEARCH_INDEX` | `app-logs-*` | 日志索引通配 |
| `ELASTICSEARCH_USERNAME` / `ELASTICSEARCH_PASSWORD` | 空 | ES 基础认证（可选） |
| `JAEGER_URL` | 空 | Jaeger 查询地址 |
| `KUBERNETES_API_URL` / `KUBERNETES_TOKEN` | 空 | apiserver 地址与 Bearer Token；集群内运行可留空自动发现 |
| `KUBERNETES_CA_FILE` / `KUBERNETES_TOKEN_FILE` | 空 | 自定义 SA 挂载路径，留空用默认 `/var/run/secrets/kubernetes.io/serviceaccount/` |
| `KUBERNETES_NAMESPACES` | 空 | 只采这些命名空间的 Pod/Deployment，逗号分隔；留空=全部 |
| `TLS_VERIFY` | `true` | 数据源为自签证书时设 `false`，仅限可信内网 |
| `ENABLE_TRACE_AGENT` | `false` | 链路 Agent 开关 |
| `ENABLE_K8S_ADAPTER` | `false` | K8s 采集开关；**集群内检测到 ServiceAccount、或配了 `KUBERNETES_API_URL` 时自动启用**，通常无需设置 |

#### 只有裸 K8s 集群（没有 Prometheus / ELK）时的实际能力

不需要额外装任何东西，`/api/v1/cluster` 与控制台「K8s 集群状态」卡片即可给出：

| 能看到 | 数据来源 | 典型故障 |
| --- | --- | --- |
| Pod 重启次数、容器失败原因 | `/api/v1/pods` 的 `containerStatuses[].state/lastState` | CrashLoopBackOff、OOMKilled、ImagePullBackOff、缺 ConfigMap |
| Pod 未就绪 / Pending 原因 | `status.conditions[PodScheduled]` | 资源不足、亲和性不满足、PVC 未绑定 |
| 节点 Ready / 内存压力 / 磁盘压力 | `/api/v1/nodes` 的 `conditions` | 节点失联、节点开始驱逐 Pod |
| 期望副本 vs 就绪副本 | `/apis/apps/v1/deployments` | 发布卡住、扩容不生效、服务能力下降 |
| Warning 事件与次数 | `/api/v1/events?fieldSelector=type!=Normal` | FailedScheduling、Evicted、Unhealthy |
| Pod/Node CPU、内存用量 | `metrics.k8s.io`（**需 metrics-server**） | 贴着 limit 跑、OOM 前兆 |

装 metrics-server 的那一行是唯一需要额外组件的；`kubectl top` 能用就说明它已经在跑。
没装时适配器会**静默降级并在健康页标注**，不会用 0 或空图冒充「正常」。

对应的检测规则在 `config/rules-detection.yaml` 的 `thresholds`（`k8s_*` 指标）与
`k8s_events`（按 reason 白名单，含 `hint` 字段用于给管理员提示排查方向）两段，可直接改阈值/加 reason，无需改代码。


### 4.9 取证工作流

检测出异常后，按 `config/workflows.yaml` 自动采集现场证据，结果写进诊断报告的「自动取证」一节。
结构参考 [keephq/keep](https://github.com/keephq/keep) 的 workflow（triggers → steps → actions），
但**只保留 triggers 与 steps**：本平台只读，不执行 actions。

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `WORKFLOW_ENABLED` | `true` | 取证总开关 |
| `WORKFLOW_CONFIG` | 空 | 工作流文件路径，留空用 `<配置目录>/workflows.yaml` |
| `WORKFLOW_TIMEOUT` | `12` | 单次诊断的取证总预算（秒） |
| `WORKFLOW_STEP_TIMEOUT` | `6` | 单个步骤超时（秒） |

**触发器**（字段之间 AND，字段内列表 OR；不写条件的 workflow 不会触发）：

```yaml
triggers:
  - rules: ["k8s-crashloop", "k8s-*"]   # 匹配 anomaly.metric 或 rule_id，支持通配符
    severity: ["P0", "P1"]
    source: ["k8s"]                     # metric / log / trace / k8s
    target_regex: "-7d9f8c$"
```

**采集器**（全部只读 GET）：

| Provider | 需要的参数 | 产出 |
| --- | --- | --- |
| `k8s.pod` | `namespace` `name` | 相位、节点、重启次数、容器当前/上一次状态与退出码、资源 limit |
| `k8s.logs` | `namespace` `pod`；可选 `container` `tail_lines` `previous` | 日志尾部；`previous=true` 取崩溃前的上一个容器实例 |
| `k8s.rollout` | `namespace`；可选 `workload` `target` | 最近一次发布（ReplicaSet 创建时间）、镜像版本、就绪副本 |
| `http.get` | `url`；可选 `timeout` | 状态码、耗时、响应前 500 字（探不通也算一条证据） |

**模板变量**：`{{ anomaly.cluster }}` `{{ anomaly.namespace }}` `{{ anomaly.target }}`
`{{ anomaly.metric }}` `{{ anomaly.severity }}` `{{ anomaly.rule_id }}`，
以及引用前序步骤结果的 `{{ steps.<步骤名>.<字段> }}`。

**护栏**：单次诊断最多 3 个工作流 × 8 步；超时直接放弃并记一条「取证超时」；
任何一步失败都转成 `ok=false` 的证据条目，不抛出、不影响诊断。
排查配置有没有生效：`GET /api/v1/workflows`（会列出已加载的定义、触发器、步骤与可用 Provider）。


### 4.10 多集群

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `CLUSTERS_CONFIG` | 空 | YAML 文件路径（如 `/etc/aiops/clusters.yaml`）或直接内联 YAML；留空视为单集群 |
| `DEFAULT_CLUSTER` / `DEFAULT_NAMESPACE` | `prod-cluster` / `prod` | 单集群模式下的归属名 |

示例见 `config/clusters.example.yaml`：

```yaml
clusters:
  - name: prod-cluster
    namespace: prod
    prometheus_url: http://prometheus.prod:9090
    elasticsearch_url: http://elasticsearch.prod:9200
    elasticsearch_index: app-logs-*
    jaeger_url: ""
    kubernetes_api_url: ""
  - name: staging
    namespace: staging
    prometheus_url: http://prometheus.staging:9090
```

未配置的数据源自动跳过；`GET /api/v1/clusters/sources` 可查看实际生效的集群与数据源。

### 4.11 模型与知识库

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `LLM_BASE_URL` / `LLM_MODEL` | DeepSeek / `deepseek-chat` | 诊断使用的模型（OpenAI 兼容接口），敏感数据脱敏后同样经此外发 |
| `LLM_API_KEY` | 空 | 留空则不调用 LLM，Agent 全部走规则结论 |
| `LLM_TIMEOUT` | `20` | 单次 LLM 超时（秒） |
| `EMBEDDING_BASE_URL` / `EMBEDDING_MODEL` / `EMBEDDING_API_KEY` | 空 | OpenAI 兼容 embedding；留空用本地哈希向量兜底 |
| `EMBEDDING_DIM` | `8` | 兜底哈希向量维度 |
| `KNOWLEDGE_BACKEND` | `simple` | `simple`（内嵌）/ `chroma` / `faiss` |
| `KNOWLEDGE_TOP_K` | `3` | RAG 检索返回条数 |
| `KNOWLEDGE_DEDUP_THRESHOLD` | `0.92` | 经验去重相似度阈值（同对象才判重） |
| `RAG_MIN_SCORE` | `0.15` | 经验命中最低分；接真实 embedding 后可调高 |

### 4.12 告警渠道

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `ALERT_CHANNELS` | `feishu,dingtalk,email,webhook` | 启用哪些渠道，逗号分隔 |
| `FEISHU_WEBHOOK` | 空 | 飞书机器人 Webhook |
| `FEISHU_SECRET` | 空 | 飞书「加签」密钥（开启加签时必填） |
| `DINGTALK_WEBHOOK` | 空 | 钉钉机器人 Webhook |
| `DINGTALK_SECRET` | 空 | 钉钉「加签」密钥 |
| `ALERT_WEBHOOK_URL` | 空 | 通用 Webhook 地址 |
| `SMTP_HOST` / `SMTP_PORT` | 空 / `465` | 邮件服务器 |
| `SMTP_USER` / `SMTP_PASSWORD` / `SMTP_USE_TLS` | 空 / `true` | 邮件认证与 TLS |
| `ALERT_EMAIL_FROM` / `ALERT_EMAIL_TO` | 空 | 发件人 / 收件人（多个用逗号分隔） |
| `ALERT_GROUP_WINDOW` | `300` | 聚合窗口（秒）：同对象同指标在此窗口内合并 |
| `ALERT_COOLDOWN` | `300` | 通知冷却（秒）：避免同一告警反复推送 |

> mock 模式下所有通知打到内置接收端 `/_mock/sink`，方便本地验收，不会真的发到群里。

### 4.13 鉴权

| 变量 | 角色 | 权限 |
| --- | --- | --- |
| `AUTH_TOKEN` | admin | 全部权限，含注册集群、操作 mock 控制面 |
| `OPERATOR_TOKEN` | operator | 读 + 执行（触发诊断、确认/关闭告警、确认/回滚经验） |
| `VIEWER_TOKEN` | viewer | 只读 |

- 三个都不配 = **本地体验模式**，全部放行（审计里 actor 记为 `anonymous`）。
- 配了任意一个即开启鉴权：`GET` 需要 viewer，写操作需要 operator 及以上。
- 传递方式：`Authorization: Bearer <token>` 或 `X-Auth-Token: <token>`。
- 控制台右上角有输入框，填 Token 后保存即可（存在浏览器本地）。

### 4.14 Agent 超时与检测规则

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `AGENT_TIMEOUT` | `12` | 单 Agent 超时（秒），超时降级不阻塞整体 |
| `DIAGNOSIS_BUDGET` | `45` | 单次诊断总预算（秒），保证端到端 ≤60s |
| `MOCK_SINK_BASE` | 空 | mock 通知接收端地址，默认跟随 `PORT` |

检测规则本身在 `app/detection/rules.yaml`（阈值、环比、3σ、日志关键词/正则），可直接改文件后重启生效。

### 4.15 自动化处置与分级路由

这一块默认**完全关闭**，且即使打开也先跑影子模式。上线第一天不会自动重启你的生产 Pod。

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `REMEDIATION_ENABLED` | `false` | 总开关；关着时只做决策与记录，不执行 |
| `REMEDIATION_SHADOW_MODE` | `true` | 影子模式：算得出"本来会执行什么"，但不真执行 |
| `REMEDIATION_ACTIONS` | `actions.yaml` | 动作目录（哪些动作允许被触发） |
| `REMEDIATION_HOSTS` | `hosts.yaml` | 传统服务器纳管清单（主机 Agent 通道） |
| `REMEDIATION_MAX_BLAST_RADIUS` | `3` | 单次影响实例数上限，超过转审批 |
| `REMEDIATION_MAX_CONCURRENT` | `2` | 并发处置上限 |
| `REMEDIATION_COOLDOWN` | `600` | 同目标冷却期（秒），期内拒绝重复处置 |
| `REMEDIATION_CONFIDENCE_THRESHOLD` | `0.75` | 低于此置信度只给建议 |
| `REMEDIATION_APPROVAL_TTL` | `600` | 审批有效期（秒），过期自动驳回 |
| `REMEDIATION_FREEZE_WINDOWS` | 空 | 变更冻结期，如 `sat,sun` 或 `01:00-06:00` |
| `REMEDIATION_AGENT_URL` / `REMEDIATION_AGENT_TOKEN` | 空 | 主机 Agent 地址与 HMAC 密钥 |

**风险定级**由动作本身决定，不由模型置信度决定：

```
base  = max(动作固有风险, 环境放大器, 影响半径放大器)
level = base + (无 undo ? 1 : 0) - (staging/dev ? 1 : 0)
```

| 级别 | 含义 | 系统行为 |
| --- | --- | --- |
| L0 | 只读 | 直接执行，不留处置单 |
| L1 | 低危可逆（重启单个 Pod / 单个 systemd 单元 / 日志轮转） | 六道闸门全过则自动执行 |
| L2 | 中危（扩缩容 / 回滚版本 / 影响整服务） | 必须人工审批 |
| L3 | 高危或不可逆（reboot / 删 namespace / 主从切换 / 批量脚本） | **永久拦截**，只生成操作单 |

`config/actions.yaml` 的 `blocked` 清单支持通配符（如 `*.batch.*`），命中即拒绝，连审批入口都不给。

**分级路由**在 `config/routing.yaml`：

```yaml
rules:
  - severity: P0
    channels: [im_group_at_all, phone, web_banner]   # 语义名，展开成真实渠道
    ack_sla_minutes: 5
    allow_auto_remediation: true
  - severity: P2
    channels: [web, daily_digest]
    allow_auto_remediation: false                     # 低级别一律人工
```

- 渠道名是**语义名**，会展开成 `im_group_at_all → feishu/dingtalk`、`web_banner → web` 再与已配置渠道求交集；
  交集为空时**回退全局 `ALERT_CHANNELS`**，不会因为写错一个名字就让 P0 静默丢通知。
- `web` 是虚拟渠道，只表示「控制台里已展示」，不产生外发。

**运行时熔断**：开关状态存库，改它不用改配置也不用重启。

```bash
curl -X PUT http://127.0.0.1:18080/api/v1/remediation/switch \
  -H 'Content-Type: application/json' -d '{"enabled": true, "shadow": true}'
```

### 4.16 指标组 profile：云原生与**传统服务器**共用一套采集

传统服务器没有 `pod` 标签，写死以 pod 为主键会让主机 target 全变成 `unknown`。
`config/profiles/*.yaml` 把「查哪些指标、怎么过滤目标」做成 profile：

```yaml
profile: node
target_keys: [instance, nodename]     # 传统服务器：按 instance / nodename 定位
queries:
  - metric: host_disk_used_ratio
    query: '1 - node_filesystem_avail_bytes{instance="{instance}"} / node_filesystem_size_bytes{instance="{instance}"}'
    unit: ""
    threshold: {warning: 0.80, critical: 0.92}
    action_hint: host.disk.cleanup
```

- `target_keys` 决定用哪个标签做 target，云原生用 pod、主机用 instance/nodename。
- `action_hint` 把指标和动作目录连起来，告警一落地就知道有哪些候选动作。
- 查询模板只做**白名单字符替换**，参数里的引号/花括号会被过滤——**不允许模型自由拼 PromQL**。

---

## 5. 基本用法

### 5.1 控制台

| 页面 | 能看到什么 |
| --- | --- |
| 总览 | 告警/诊断统计、集群与数据源健康度、运行模式（Mock 会明确标注）、mock 注入的故障 |
| 对话式运维 | 用自然语言看态势、问根因、出建议、审批与执行；右侧流式输出，卡片带 diff 与影响面 |
| 告警 | 按级别（P0/P1/P2）与状态过滤；点开看详情与 Markdown 报告；确认 / 关闭 / 复发重开 |
| 诊断 | 诊断列表与完整报告（Markdown 预览可切源码），含各 Agent 依据与 RAG 命中经验 |
| 知识库 | 经验草稿 / 已确认 / 已回滚，支持语义检索与回滚 |
| 审计 | 全量操作留痕；`egress_only` 可只看数据外发记录 |

### 5.2 API

Base 路径 `/api/v1`，交互式文档 `/docs`。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/overview` | 全局总览（统计、数据源健康、运行模式） |
| POST / GET | `/clusters` | 注册集群 / 集群列表 |
| GET | `/clusters/sources` | 已配置集群与其数据源（凭据脱敏） |
| GET | `/clusters/{name}/health` | 集群数据源健康度 |
| POST | `/diagnostics` | 手工构造异常并触发诊断 |
| POST | `/diagnostics/detect` | 立即跑一轮采集 + 检测 + 诊断 |
| GET | `/diagnostics` / `/diagnostics/{id}` | 诊断列表 / 详情 |
| GET | `/diagnostics/{id}/markdown` | 导出 Markdown 报告 |
| GET | `/alerts` | 告警列表（可按 severity / status / cluster 过滤） |
| GET | `/alerts/{id}` / `/alerts/{id}/markdown` | 告警详情 / Markdown |
| POST | `/alerts/{id}/confirm` · `/resolve` · `/reopen` · `/renotify` | 确认 · 关闭 · 复发重开 · 重发 |
| GET | `/knowledge` / `/knowledge/stats` / `/knowledge/search` | 经验列表 / 统计 / 语义检索 |
| GET | `/knowledge/{id}` | 经验详情 |
| POST | `/knowledge` | 由诊断报告生成经验草稿 |
| POST | `/knowledge/{id}/confirm` · `/rollback` | 确认入库 · 回滚 |
| POST | `/ingest/alertmanager` | 接收 Alertmanager Webhook，直接进入诊断闭环 |
| GET | `/audit` | 审计日志（`egress_only=true` 只看外发） |

Mock 控制面（仅 mock 模式有意义）：`POST /_mock/fault`、`POST /_mock/reset`、`GET /_mock/faults`、`GET /_mock/sink`、`DELETE /_mock/sink`、`POST /_mock/echo`。

### 5.3 命令行

`ops-cli` 是对 REST API 的封装，默认连 `http://127.0.0.1:18080`。

```bash
ops-cli --api http://127.0.0.1:18080 --token <TOKEN> <子命令>

ops-cli health                       # 健康检查
ops-cli overview                     # 全局总览
ops-cli detect                       # 立即跑一轮采集与检测
ops-cli diagnose --target order-service --metric cpu_usage_percent --severity P1
ops-cli alerts --severity P0 --status notified
ops-cli alert-confirm <告警ID> --by alice --note "已扩容"
ops-cli alert-resolve <告警ID> --by alice
ops-cli alert-reopen  <告警ID> --by alice
ops-cli clusters                     # 已配置集群与数据源
ops-cli ingest --file alert.json     # 把 Alertmanager 告警灌入闭环
ops-cli report <诊断ID>              # 打印诊断报告 Markdown
ops-cli knowledge list --status draft
ops-cli knowledge stats
ops-cli knowledge search --query "CPU 飙升"
ops-cli knowledge confirm <经验ID> --by alice
ops-cli knowledge rollback <经验ID> --reason "重复经验"
ops-cli audit --limit 50 --egress
```

> 告警「重发」（`POST /alerts/{id}/renotify`）目前只有 API，CLI 未提供对应子命令。

### 5.4 对话式运维

控制台左侧「对话式运维」就是入口，也可以直接用 API / `curl` 走 SSE。

**能问什么**（规则优先，命中即执行，不经过模型）：

| 你说 | 触发 |
| --- | --- |
| `看下最近的告警` / `/alerts` | 列告警 |
| `现在什么态势` / `/overview` | 概览卡（含开关状态） |
| `为什么 order-service 报 5xx` | 打开该告警的诊断报告与证据 |
| `有什么处置建议` / `能修吗` | 走五道闸门，出动作卡或审批卡 |
| `有哪些待审批` / `/pending` | 待审批列表（卡片自带参数哈希与有效期） |
| `通过 rem-xxx` / `驳回 rem-xxx` / `执行 rem-xxx` | 审批与执行，全部落到处置服务 |
| `看下 db-01 的磁盘` | 查指标（**只限指标组模板**，不接受自由 PromQL） |
| `分级路由` / `处置开关` / `动作目录` | 看策略 |

规则覆盖不到的开放问题才交给模型，且只带只读上下文；模型不可用时退回帮助文案，不会静默失败。

**流式协议**（`POST /api/v1/chat/sessions/{id}/messages`，`text/event-stream`）：

```
event: message   ← 回显用户消息
event: tool      ← 本次调用了哪个工具、是否只读
event: token     ← 文本增量
event: card      ← 结构化卡片（conclusion/evidence/action/approval/progress/manual/report/clarify/error）
event: done      ← 完整消息（含全部卡片），前端以此为准覆盖草稿
```

```bash
SID=$(curl -s -X POST http://127.0.0.1:18080/api/v1/chat/sessions \
  -H 'Content-Type: application/json' -d '{"alert_id":"<告警ID>"}' | jq -r .id)

curl -N -X POST "http://127.0.0.1:18080/api/v1/chat/sessions/$SID/messages" \
  -H 'Content-Type: application/json' -d '{"text":"能修吗"}'
```

**边界**（这几条是硬约束，不是建议）：

- 对话里没有「执行任意命令」的工具，13 个工具全部是白名单：查询类 9 个、写操作类 4 个。
- 写工具与自动处置**共用同一条链路**：同一套护栏、同一套审批、同一份审计。
- `viewer` 角色能问不能动；后端会拦，不是前端藏按钮。
- 前端对 `通过/驳回/执行` 这类指令先弹二次确认，避免手滑批了一条生产变更。

---

## 6. 常见使用示例

### 6.1 五分钟跑通完整闭环（mock 模式）

```bash
# 1) 启动（mock 模式）
docker run -d --name ai-ops-agent -p 18080:18080 -e MOCK_MODE=true \
  -v $(pwd)/data:/data ghcr.io/obc19/ai-ops-agent:latest

# 2) 注入一个 CPU 故障：order-service
curl -s -X POST http://127.0.0.1:18080/_mock/fault \
  -H "Content-Type: application/json" \
  -d '{"target":"order-service","metric":"cpu_usage_percent","severity":"P0","magnitude":3.0}'

# 3) 等一个检测周期（默认 10s），或者立刻强制检测
curl -s -X POST http://127.0.0.1:18080/api/v1/diagnostics/detect \
  -H "Content-Type: application/json" -d '{"notify":true}'

# 4) 看告警与诊断
curl -s "http://127.0.0.1:18080/api/v1/alerts?severity=P0"
curl -s "http://127.0.0.1:18080/api/v1/diagnostics" | head -c 400

# 5) mock 模式下四个渠道的通知都进了接收端
curl -s http://127.0.0.1:18080/_mock/sink | head -c 400

# 6) 清场
curl -s -X POST http://127.0.0.1:18080/_mock/reset
```

### 6.2 接入真实 Prometheus + Elasticsearch

```bash
export MOCK_MODE=false
export PROMETHEUS_URL=http://prometheus.monitoring.svc:9090
export ELASTICSEARCH_URL=http://elasticsearch.logging.svc:9200
export ELASTICSEARCH_INDEX='app-logs-*'
export LLM_API_KEY=sk-xxxxxxxx
python -m app.main
```

验证：

```bash
curl -s http://127.0.0.1:18080/api/v1/clusters/sources   # 看数据源是否配好
curl -s http://127.0.0.1:18080/api/v1/clusters/prod-cluster/health
```

> 查询语句来自 `config/profiles/*.yaml`：云原生默认按 `namespace` / `pod` 聚合。
> 如果目标指标没有 `pod` 标签（例如传统服务器只有 `instance` / `nodename`），
> 在该 profile 里把 `target_keys` 改成 `[instance, nodename]` 即可，见 §4.16。

### 6.3 接收 Alertmanager 告警

Alertmanager 配置：

```yaml
receivers:
  - name: aiops
    webhook_configs:
      - url: http://ai-ops-agent.aiops.svc:18080/api/v1/ingest/alertmanager
        send_resolved: false
```

开启鉴权时，Webhook 无法带自定义头可改用 `X-Auth-Token` 查询参数或关闭该路径鉴权（二选一，推荐在内网部署并把 NetworkPolicy 收紧）。

灌进来的告警会被映射为异常事件（`critical→P0`、`warning→P1`、`info→P2`），复用同一套诊断、告警与知识库流程。

命令行也能手工灌入：

```bash
ops-cli ingest --file alert.json
ops-cli ingest --target payment-service --severity P1 --summary "5xx 激增"
```

### 6.4 飞书 / 钉钉机器人加签

机器人开启「加签」后，把密钥配上即可，签名由后端计算：

```bash
export FEISHU_WEBHOOK='https://open.feishu.cn/open-apis/bot/v2/hook/xxx'
export FEISHU_SECRET='<飞书加签密钥>'

export DINGTALK_WEBHOOK='https://oapi.dingtalk.com/robot/send?access_token=xxx'
export DINGTALK_SECRET='<钉钉加签密钥>'
```

飞书的签名放在请求体 `timestamp` + `sign` 字段，钉钉放在 URL query，均已实现。只想开某一个渠道：

```bash
export ALERT_CHANNELS=feishu
```

### 6.5 经验沉淀与 RAG 命中

```bash
# 1) 用一条诊断报告生成经验草稿
curl -s -X POST http://127.0.0.1:18080/api/v1/knowledge \
  -H "Content-Type: application/json" -d '{"diagnosis_id":"<诊断ID>"}'

# 2) 人工确认入库（confirmed_by 必填）
curl -s -X POST http://127.0.0.1:18080/api/v1/knowledge/<经验ID>/confirm \
  -H "Content-Type: application/json" -d '{"confirmed_by":"alice"}'

# 3) 再次触发同类故障，报告里会出现 rag_hits
curl -s -X POST http://127.0.0.1:18080/_mock/fault \
  -H "Content-Type: application/json" -d '{"target":"order-service"}'
```

确认入库前经验文本会先脱敏；同一对象（同集群 + 同 target）的相似经验会被判重，跨对象则各自留存。误入库可回滚：

```bash
ops-cli knowledge rollback <经验ID> --reason "重复经验"
```

### 6.6 多集群接入

```bash
cp config/clusters.example.yaml config/clusters.yaml
# 编辑 clusters.yaml 填各集群地址，然后重启服务
```

`config/clusters.yaml` 存在即自动加载，**不用配 `CLUSTERS_CONFIG`**。
放在别处时再用 `CLUSTERS_CONFIG=/path/to/clusters.yaml` 指定。

事件与告警都会带集群维度，控制台与 API 可按集群过滤；`GET /api/v1/clusters/sources` 列出所有生效的集群和数据源。

### 6.7 开启鉴权后的调用

```bash
export AUTH_TOKEN=admin-token-xxx
export OPERATOR_TOKEN=op-token-xxx
export VIEWER_TOKEN=view-token-xxx

# 只读接口用 viewer 即可
curl -s -H "Authorization: Bearer view-token-xxx" http://127.0.0.1:18080/api/v1/alerts

# 写操作用 operator
curl -s -X POST -H "X-Auth-Token: op-token-xxx" \
  -H "Content-Type: application/json" \
  -d '{"confirmed_by":"alice"}' \
  http://127.0.0.1:18080/api/v1/alerts/<告警ID>/confirm
```

### 6.8 敏感数据的外发行为

本项目不再内置本地模型通道，全部诊断请求都走外部 API。脱敏网关是唯一出口，行为固定为：

| 情形 | 行为 |
| --- | --- |
| 内容未命中敏感规则 | 原文外发 |
| 内容命中敏感规则 | **先脱敏再外发**，审计记录 `channel=external-redacted` 与命中的规则明细 |
| 脱敏引擎异常 | 拦截（fail-closed），不外发，写审计 + 触发 P1 自监控告警 |
| 脱敏后二次扫描仍命中 | 拦截（fail-closed），同上 |

验证方式（每一步都可查）：

```bash
# 1) 看外发通道与命中的敏感规则
curl -s "http://127.0.0.1:18080/api/v1/audit?egress_only=true&limit=10" | python3 -m json.tool
# 2) 看是否发生过拦截
curl -s "http://127.0.0.1:18080/api/v1/audit?action=llm_egress_blocked&limit=10"
```

> 需要「敏感数据完全不出网」的组织，应改为在**内网自建一个 OpenAI 兼容端点**（如 vLLM + Qwen），
> 把 `LLM_BASE_URL` 指向它即可，代码无需改动——这与"本地模型"是同一件事，只是不再作为独立配置项存在。

---

### 6.9 排查「一台 web 服务器访问变慢」

这是最典型的场景：运维收到反馈说站点慢，但服务端指标看着还行。完整流程如下。

**第一步：让平台能看见这台机器**

```bash
docker run -d -p 18080:18080 \
  -v /proc:/host/proc:ro \
  -v /:/host/root:ro \
  -e SERVER_PROC_ROOT=/host/proc \
  -e SERVER_DISK_PATHS=/host/root \
  -v $(pwd)/config:/etc/aiops:ro \
  -e LLM_API_KEY=sk-xxxxxxxx \
  ghcr.io/obc19/ai-ops-agent:latest
```

**第二步：把站点加进拨测**

编辑 `config/probes.yaml`：

```yaml
targets:
  - name: web-prod
    url: https://www.example.com/
    expect_status: 200
```

**第三步：看控制台首屏**

「服务器状态」卡片给出节点负载 / IO 等待 / 内存 / fd / 连接数；
「拨测」卡片给出每个目标的五段耗时。慢的那一刻，直接看哪一段数值最大：

| 观察到的现象 | 说明什么 |
| --- | --- |
| `probe_ttfb_ms` 大，其余正常 | 服务端处理慢，不是网络问题 |
| `probe_dns_ms` 大 | 解析慢，查 `/etc/resolv.conf` 与内网 DNS |
| `probe_connect_ms` 大 | 建连慢，查网络链路 / 防火墙 / SYN 队列 |
| `probe_tls_ms` 大 | 加密协商慢，查证书链与算法套件 |
| 全部很小但 `probe_ok=0` | 服务出错，不是慢 |
| `host_cpu_iowait_percent` 高 | 磁盘是瓶颈，`iostat -x` 接着看 |

**第四步：读诊断报告里的处置步骤**

告警生成后，报告末尾的「处置建议」是可直接执行的动作，例如磁盘写满时给的是：

```
1. df -h 定位是哪个分区写满，du -sh /* | sort -h 找大目录
2. 检查日志是否未切割：journalctl --vacuum-size=500M，清理旧日志与压缩包
3. 清理 core dump、临时文件、无用镜像（docker system prune）
4. 长期措施：扩容磁盘、配置日志轮转与容量告警阈值
```

平台只到这里为止——**执行由你来做**。这是刻意的：只读采集 + 建议，不碰任何写操作。

## 7. 数据、备份与运维

| 文件（位于 `DATA_DIR`） | 内容 |
| --- | --- |
| `aiops.db` | SQLite：告警、诊断、经验、集群、审计索引 |
| `vectors.json` | 内嵌向量库（`KNOWLEDGE_BACKEND=simple` 时） |
| `audit.jsonl` | 审计流水，逐行 JSON |

- **备份**：停容器后打包 `DATA_DIR` 即可（`tar czf aiops-data.tgz data/`），恢复时原路放回。
- **清理**：告警/诊断/审计按 `RETENTION_DAYS` 自动过期，经验不会自动删；要清空全部数据直接删 `DATA_DIR`。
- **升级**：`docker compose pull && docker compose up -d`，SQLite 表结构向后兼容；升级前建议先备份 `DATA_DIR`。
- **健康检查**：容器内置 `HEALTHCHECK` 打 `/healthz`；K8s 清单已配 readiness/liveness 探针。
- **容量参考**：单实例 ≤1000 Pod 的集群开箱可用；1000~3000 建议调大 `DETECT_INTERVAL` 或在 PromQL 侧收敛 namespace。

---

## 8. 故障排查

| 现象 | 原因与处理 |
| --- | --- |
| 容器启动即退出，日志 `sqlite3.OperationalError: unable to open database file` | `-v ./data:/data` 会用宿主机目录的属主覆盖镜像内的权限，容器内 `appuser`(1000) 写不进去。镜像自带的 entrypoint 在 root 启动时会自动修正属主；若仍失败（NFS、`docker run --user` 指定非 root、只读挂载绕过了修正），在宿主机执行 `chown -R 1000:1000 ./data` 后重启容器 |
| 打开首页只看到「后端已启动，前端控制台尚未构建」 | 源码方式运行且没构建前端。执行 `cd frontend && npm install && npm run build` 后刷新 |
| Windows 控制台日志中文乱码 | 控制台代码页为 936。启动前 `set PYTHONIOENCODING=utf-8`（PowerShell：`$env:PYTHONIOENCODING="utf-8"`） |
| 端口被占用 | 换端口 `--server.port` 不适用本项目，直接 `PORT=18081 python -m app.main`；注意前端 dev 代理写死 18080，换端口需同步改 `frontend/vite.config.ts` |
| `curl` 访问 127.0.0.1 报 502 / 连不上 | 系统代理拦截了回环地址。加 `--noproxy '*'`，或设 `NO_PROXY=127.0.0.1,localhost`。应用内部对数据源与渠道的 HTTP 调用已统一 `trust_env=False`，不受影响 |
| 告警「发了但收不到」 | mock 模式下通知只进 `/_mock/sink`；真实模式检查 `ALERT_CHANNELS` 是否包含该渠道、Webhook 是否可达、加签密钥是否正确 |
| 告警反复重发 | 调大 `ALERT_COOLDOWN`；P0 不参与抑制，会按升级策略重新通知，属预期行为 |
| 数据源显示不可达 | `GET /api/v1/clusters/{name}/health` 看具体错误；自签证书先设 `TLS_VERIFY=false` 验证是否为证书问题 |
| K8s 内访问 apiserver 403 | RBAC 权限不足。用的是只读 ClusterRole，若改为自定义角色，确认包含 `get/list/watch` |
| 诊断报告置信度低 / 没有 RAG 命中 | 未配 `LLM_API_KEY` 时走规则结论，置信度天然偏低；经验库为空或 `RAG_MIN_SCORE` 过高也会无命中，可下调阈值或先沉淀几条经验 |
| 页面强刷后样式没变 | 静态资源文件名带 hash，普通刷新即可；个别浏览器缓存严格时用 Ctrl+F5 |

---

## 9. 自测与验收

```bash
python tools/demo.py            # 或 make demo，端到端自证 8 条验收标准
python tools/verify_workflows.py  # 无集群验证取证工作流（假 apiserver + 真实诊断）
python -m pytest -q             # 单元与接口测试
```

`demo.py` 会自动拉起 mock LLM 与本地服务，逐条验证：

| # | 验收项 | 判定方式 |
| --- | --- | --- |
| 1 | 三类数据源可接入可查询且可外接 | `/overview` 中适配器 `reachable=true` |
| 2 | 模拟故障 60s 内完成诊断并分级告警 | 注入 CPU 故障 → 计时 `/diagnostics/detect` |
| 3 | `docker compose up` 一键启动 | 有 Docker 时实际构建启动，否则 SKIP |
| 4 | 镜像 ≤300MB、启动 ≤5s | `docker image inspect` + `/healthz` 计时，否则 SKIP |
| 5 | 脱敏后外发不含原始敏感值 | mock LLM 捕获请求体，断言无 IP / Token / 邮箱 |
| 6 | 经验确认入库并被 RAG 命中 | 确认 → 再触发相似故障 → 断言 `rag_hits` 非空 |
| 7 | 至少一种渠道成功送达 | 内置接收端 `/_mock/sink` 断言四渠道 payload |
| 8 | 开源要素齐备 | LICENSE / README / CONTRIBUTING / SECURITY / CI 存在性 |

无 Docker 的环境下第 3、4 项自动跳过，其余应全通过。

---

## 11. 附：仓库结构对照（v0.4 重构）

为了让「程序」和「配置 / 文档 / 脚本」彻底分开，仓库做了一次结构收敛。老脚本如果引用了旧路径，按这张表改：

| 旧路径 | 新路径 | 说明 |
| --- | --- | --- |
| `requirements.txt` | `deploy/requirements.txt` | 依赖清单归到构建目录，镜像里用完即删 |
| `scripts/demo.py` | `tools/demo.py` | 开发脚本与运行时 `app/` 分离，不打进镜像 |
| `USAGE.md` | `docs/USAGE.md` | 文档统一进 `docs/` |
| `CHANGELOG.md` | `docs/CHANGELOG.md` | 同上 |
| `CONTRIBUTING.md` | `docs/CONTRIBUTING.md` | 同上 |
| `SECURITY.md` | `docs/SECURITY.md` | 同上 |
| `app/detection/rules.yaml` | `config/rules-detection.yaml` | **规则文件从代码包移出**，改为配置目录读取 |
| `app/gateway/rules.yaml` | `config/rules-desensitize.yaml` | 同上 |
| `deploy/clusters.example.yaml` | `config/clusters.example.yaml` | 与其它配置放一起 |

保留在根目录的：`README.md`（门面）、`LICENSE`、`Makefile`、`pyproject.toml`（打包元数据，PEP 621 要求在根）、`.env.example`（环境变量清单）。

**没有移出仓库的东西**：`requirements.txt` 与 `pyproject.toml` 是构建与安装的输入，移出仓库会让 `docker build`、`pip install -e .` 直接失效，所以只做「归位 + 不进运行镜像」，不做「移出仓库」。同理 `frontend/package.json` 必须留在前端目录（npm 约定）。

**关键变化**：此前有两处配置是「写死路径指向仓库内文件」——检测规则和脱敏规则分别是 `app/detection/rules.yaml`、`app/gateway/rules.yaml`。现在它们由 `Settings.detection_rules_path` / `desensitize_rules_path` 从配置目录解析，
顺序是「挂载目录 → 镜像内置」，所以改规则只需要改挂载目录里的 YAML，重启即可，不用重建镜像。


---

## 10. 能力边界

- **诊断不自动处置**：只给结论与建议，重启、扩缩容等写操作需人工执行。
- **单副本**：进程内调度 + SQLite 单写，多副本会重复检测与重复告警。
- **Agent 为单轮推理**：规则 + LLM 双路径，尚未做多轮工具调用与自主规划。
- **链路 / K8s 适配器默认关闭**：需显式打开 `ENABLE_TRACE_AGENT` / `ENABLE_K8S_ADAPTER`。
- **内嵌向量库适合中小规模**：经验上万条建议切 `KNOWLEDGE_BACKEND=chroma`。
- **不产出 PDF**：报告为内部 JSON + 对外 Markdown（`/diagnostics/{id}/markdown`）。

路线图（自动处置、告警 AI 降噪、多租户 RBAC、Helm 与多副本、插件市场）见 [README](../README.md#路线图)。

---

其他文档：[README](../README.md)　｜　[贡献指南](CONTRIBUTING.md)　｜　[安全说明](SECURITY.md)　｜　[变更记录](CHANGELOG.md)
