# 交付就绪评估

> 评估时间：2026-12-05　版本：0.7.0　代码基线：`61fb3b0` + 本轮修复
> 结论口径：**"能上线"= 能在真实环境里被值班工程师安全使用**，不以"功能都在"为标准。

## 结论

核心闭环（发现 → 分级 → 决策 → 审批 → 执行 → 验证 → 回滚 → 告警同步）已经完整打通，
单集群、K8s 动作、有 LLM 的环境可以进入试点。

但距离"企业级正式交付"仍有 **4 个阻断项**，其中最关键的一条是：
**传统业务服务器的执行端（Agent 服务端）尚未实现**，这使得第二轮需求里的"支持传统服务器"
目前只做到"监控 + 操作单"，没做到"自动执行"。

| 交付形态 | 还差 | 预估 |
| --- | --- | --- |
| A. 单集群试点（K8s 动作 + 人工兜底） | 2 项：真机联调、鉴权强制 | 2–3 人日 |
| B. 企业级正式上线（含传统服务器、合规） | 4 项阻断 + 4 项重要 | 6–8 人日 |

---

## 一、已完成（有可验证证据）

| 能力 | 证据 |
| --- | --- |
| 五道闸门 + 13 条护栏 + 风险四级 | `app/remediation/{decider,guards,catalog}.py`，16 个判定用例 |
| 处置状态机 / 四人眼 / 参数哈希 / TTL | `app/models/remediation.py` + `service.py`，非法流转拒绝 |
| 双通道执行与失败回滚 | `providers/{k8s,host}.py` + `executor.py`，回滚失败发 P0 |
| 分级告警按 severity 路由 | `config/routing.yaml` + `alerting/routing.py`，7 个用例 |
| 传统服务器指标采集 | `config/profiles/*.yaml`，`target_keys` 支持 instance/nodename |
| 对话式运维（13 工具 + SSE） | `app/chat/` + `ChatView.vue`，23 个用例含越权拦截 |
| 审计留痕 | `store.append_audit` 在决策/审批/执行/回滚共 7 处调用 |
| 容器化交付 | 多阶段 Dockerfile、非 root、HEALTHCHECK、compose、K8s YAML |
| 数据保留 | `store.purge`，按 `RETENTION_DAYS` 清理 |
| 测试基线 | 192 项，全绿（本轮修复 1 例环境依赖问题后） |

**本轮已修掉的两个真实风险**

1. **审批人身份可伪造**：`approve` 原本取 `payload.approver or actor`，任何持 operator 令牌的人
   都能把审批人写成别人的名字，四人眼与审计追溯同时失效。现改为"身份只认令牌，匿名模式才允许代填"，
   并补了对抗性用例（伪造被 403 拦、落库记录为真实角色）。
2. **明文密钥进入受版本控制的配置**：`config/aiops.yaml` 里写过真实 `sk-` 密钥。已迁到被
   `.gitignore` 覆盖的 `.env`，配置文件置空。该密钥从未被提交，无需轮换；但仍建议在控制台确认无异常调用。

---

## 二、阻断项（不做不能对外交付）

### P0-1　主机 Agent 服务端缺失

- 现状：`providers/host.py` 只有**客户端**——它会带 HMAC 签名去调用 `REMEDIATION_AGENT_URL`，
  但仓库里没有可部署的 Agent 服务端。未配该地址时通道判为不可用，决策降级为"仅出操作单"。
- 影响：`host.disk.cleanup`、`host.unit.restart` 这类传统服务器动作**永远不会被执行**，
  与"支持传统业务服务器"的需求只兑现了一半。
- 需要做：独立小服务（FastAPI/Go 均可）——mTLS、校验 HMAC、白名单动作、本地二次校验、
  心跳上报、执行结果回传。协议在 `host.py` 里已定，服务端照着实现即可。
- 验收：一台测试虚拟机上，`host.unit.restart` 走完 审批→执行→验证 并成功；拔掉 Agent 后自动降级为操作单。
- 预估：1.5–2 人日（含部署与演练）。

### P0-2　真实环境零联调

- 现状：现有 192 项测试全部运行在 mock 数据源上；`K8sProvider` 的真实写入分支
  （delete pod / patch replicas / annotation 回滚）与 Prometheus profile 查询都**没有对真实集群跑过**。
- 影响：这是当前最大的未知风险。mock 全绿只能证明逻辑自洽，不能证明 API 版本、RBAC、
  标签命名、PromQL 语法在真实环境成立。
- 需要做：准备 1 个测试命名空间 + 1 台测试机 + 1 个 Prometheus 实例，把三段链路各跑一遍；
  重点验证 `verify` 以 `readyReplicas` 为硬证据的判定是否符合实际时序。
- 预估：1–2 人日（不含环境申请时间），修复发现的问题另计。

### P0-3　鉴权默认全放行，且无启动自检

- 现状：`resolve_role()` 在三个 token 都未配置时返回 `ADMIN`。这是刻意的本地体验设计，
  但生产环境部署时**没有任何机制阻止**以匿名管理员身份暴露在网络上。
- 影响：一次疏忽的部署就等于把执行接口公开（虽然默认 `shadow_mode` 兜底，但仍可审批与切换开关）。
- 需要做：增加"生产模式"判定（如 `MOCK_MODE=false` 且未配 `AUTH_TOKEN` 时启动即失败或打红条），
  并把 `AUTH_TOKEN` 设为 compose / K8s 清单的必填项。
- 预估：0.5 人日。

### P0-4　前端缺处置单视图

- 现状：处置单只能在对话页里审批与执行；侧边栏没有"处置"入口，告警列表也不显示某条告警是否已生成处置单。
- 影响：值班场景下"当前有哪些待审批、执行到哪一步、失败的是哪些"没有一览视图，
  只能靠翻对话历史。对话式交互是亮点，但不能替代列表。
- 需要做：一个只读列表页（待审批 / 执行中 / 失败 / 已回滚）+ 详情抽屉；审批动作仍复用现有接口。
- 预估：1 人日（API 已齐备）。

---

## 三、重要项（可上线后补，但要排期）

| # | 项 | 现状与影响 | 预估 |
| --- | --- | --- | --- |
| P1-1 | 自监控缺失 | 没有 `/metrics`。平台自己挂了、处置队列堵了，外部无人知晓 | 1 人日 |
| P1-2 | 会话与审批无保留期 | `purge` 只清 alerts/diagnoses/anomalies/audit；`chat_*`、`approvals` 会无限增长 | 0.5 人日 |
| P1-3 | 单副本约束 | `replicas: 1` + Recreate，调度器无 leader 选举；扩副本会重复检测 | 1–2 人日 |
| P1-4 | 审批身份粒度=角色 | 静态 Token 只能区分 viewer/operator/admin，无法区分"张三批的" | 2–3 人日（接 OIDC） |
| P1-5 | 无 Helm / 无迁移机制 | 改配置要改 YAML；SQLite 新增表靠 `IF NOT EXISTS`，未来加列需手写 ALTER | 1 人日 |
| P1-6 | 日志无 trace_id | 一次告警跨采集/诊断/处置的日志无法串联，排障靠时间戳对齐 | 1 人日 |

## 四、可延后（P2）

- 前端无自动化测试，布局靠人工截图验证（当前用无头 Edge 回归）。
- 窄屏未适配（<1100px 布局会拥挤）。
- 无压力测试：单轮检测的并发上限、SQLite 在 10 万级告警下的查询表现未测。
- 国际化、暗色主题。

---

## 五、建议路径

**第 1 步（1 周内，可试点）**
1. 鉴权自检（P0-3）→ 2. 前端处置列表（P0-4）→ 3. 真机联调（P0-2）。
   此时可用范围：K8s 集群内动作，传统服务器只出操作单。

**第 2 步（2 周内，可正式交付）**
4. 主机 Agent 服务端（P0-1）→ 5. `/metrics` 与清理策略（P1-1/1-2）→ 6. 文档补齐演练手册。

**第 3 步（按需）**
OIDC 身份、Helm、多副本。这三项属于规模化阶段，不是首交付的必要条件。

---

## 六、验收命令

```bash
# 1. 测试基线（应为 192 passed）
.venv/Scripts/python.exe -m pytest -o addopts="" -q

# 2. 前端构建
cd frontend && npm run build

# 3. 端到端闭环（mock）
curl -X POST http://127.0.0.1:8080/_mock/fault -H "Content-Type: application/json" -d '{"target":"order-service"}'
curl -X POST http://127.0.0.1:8080/api/v1/diagnostics/detect -H "Content-Type: application/json" -d '{"notify":false}'
# 取告警 ID 后发起 L2 处置，确认 decision=approval，再 approve → execute → succeeded

# 4. 拦截路径
curl -X POST http://127.0.0.1:8080/api/v1/remediation -H "Content-Type: application/json" \
  -d '{"alert_id":"<id>","action_id":"host.reboot"}'   # 期望 blocked + 操作单

# 5. 权限（配置 OPERATOR_TOKEN 后）
curl -X POST http://127.0.0.1:8080/api/v1/remediation/<rid>/execute -H "X-Auth-Token: <viewer>"   # 期望 403
```

## 七、需要你确认的三件事

1. **传统服务器是否在首交付范围内**——如果是，P0-1 必须做，工期 +2 天；如果可先只出操作单，可暂缓。
2. **身份体系**——继续用共享的三角色静态 Token，还是接入 OIDC / LDAP？后者影响 P1-4 的排期。
3. **部署形态**——单副本 + 本地 SQLite 是否可接受？如果要高可用，P1-3 会从"重要"升级为"阻断"。
