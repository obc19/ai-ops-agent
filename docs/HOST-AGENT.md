# 传统服务器执行端：主机 Agent

传统服务器（非 K8s）上的自动处置靠这一端落地。平台侧只下发**动作 ID + 结构化参数**，
Agent 在本机做第二次策略校验，两次都通过才动手。

## 1. 为什么不是 SSH

SSH 自由命令等于把 RCE 交给模型和配置：模型幻觉、配置写错、平台被攻破，任何一个都会变成
"在生产机上执行任意命令"。所以：

- **没有 shell 透传**：入口只有 `action_id`，参数逐项校验；
- **命令以 argv 数组执行**：`["systemctl", "restart", "nginx.service"]`，没有字符串拼接；
- **动作白名单**：平台侧 `config/actions.yaml` + 本机 `agent-policy.yaml` 双重限制；
- **没有"本地体验模式"**：缺签名密钥、缺策略文件、目标主机不匹配，一律拒绝启动或拒绝执行。

SSH 通道在代码里仍返回 `UnavailableProvider`（只生成操作单），是刻意的。

## 2. 部署拓扑

```
ai-ops-agent（平台）
    │  HTTPS + HMAC 签名（可选 mTLS 双向认证）
    ├── db-prod-01:9700    ← Agent（本机策略：只允许 nginx.service / /var/log）
    ├── web-03:9700        ← Agent（本机策略：只允许 /data/logs）
    └── erp-02             ← 只登记 channel: ssh，不出 Agent，动作只出操作单
```

两种接法：

- **直连**（推荐、机器少）：`hosts.yaml` 每台写 `agent_url`，平台按机器下发；
- **网关**（机器多）：全局 `REMEDIATION_AGENT_URL` 指向网关，由网关按 `target.instance` 转发。
  即使走网关，Agent 仍会校验 `target.instance` 是否是自己，投错会被拒绝。

## 3. 安装（每台传统服务器）

```bash
# 1) 运行时（Python 3.11+）
mkdir -p /opt/aiops-agent && cd /opt/aiops-agent
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt      # deploy/agent/requirements.txt

# 2) 代码：只需要 agent/ 目录
cp -r /path/to/repo/agent /opt/aiops-agent/agent

# 3) 配置
install -d /etc/aiops /var/lib/aiops-agent
install -m 600 /path/to/repo/deploy/agent/agent.env.example /etc/aiops/agent.env
install -m 644 /path/to/repo/deploy/agent/agent-policy.example.yaml /etc/aiops/agent-policy.yaml
vi /etc/aiops/agent.env        # 填 AGENT_TOKEN（openssl rand -hex 32，逐台独立）
vi /etc/aiops/agent-policy.yaml # hostname 必须与平台下发的 instance 一致

# 4) systemd
cp /path/to/repo/deploy/agent/aiops-agent.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now aiops-agent
systemctl status aiops-agent
```

策略文件的三条硬约束：

| 字段 | 语义 | 写错的后果 |
| --- | --- | --- |
| `hostname` / `aliases` | 本机标识，必须匹配 `target.instance` | 所有动作被拒（宁可不做，也不错投） |
| `allowed_units` | 允许重启的单元，逐个登记 | 空 = 不允许重启任何单元 |
| `allowed_paths` | 允许清理的目录，只认目录本身 | 空 = 不允许清理任何目录 |

## 4. 平台侧配置

```yaml
# config/aiops.yaml
remediation:
  enabled: true            # 打开总开关
  shadow_mode: false       # 关闭影子模式才真执行
  agent_url: ""            # 直连多机时留空，改在 hosts.yaml 里逐台写
  agent_token: ""           # 建议用环境变量 REMEDIATION_AGENT_TOKEN 注入
```

```yaml
# config/hosts.yaml（从 hosts.example.yaml 复制）
hosts:
  - instance: db-prod-01          # 必须等于 Agent 的 hostname / aliases
    channel: agent
    env: prod
    agent_url: https://10.0.0.21:9700
    actions_allow: [host.disk.cleanup, host.unit.restart]
```

`hosts.yaml` **存在即生效**，此时未登记的主机会被判为"未纳管"，只给建议。
不想启用纳管就不要创建这个文件。

### mTLS（跨机房/公网必需）

```bash
# Agent 端
uvicorn agent.main:create_app_from_env --factory \
  --host 0.0.0.0 --port 9700 \
  --ssl-keyfile /etc/aiops/tls/agent.key \
  --ssl-certfile /etc/aiops/tls/agent.crt \
  --ssl-ca-certs /etc/aiops/tls/ca.crt \
  --ssl-cert-reqs 2          # 2 = 必须提供客户端证书
```

```bash
# 平台端（三者齐备才启用；只配一半会直接判"通道不可用"）
REMEDIATION_AGENT_CERT=/etc/aiops/tls/client.crt
REMEDIATION_AGENT_KEY=/etc/aiops/tls/client.key
REMEDIATION_AGENT_CA=/etc/aiops/tls/ca.crt
```

## 5. 验证

```bash
# 探活（不验签，只含策略摘要）
curl -sS http://127.0.0.1:9700/v1/health | python3 -m json.tool

# 带签名的预检：body 必须与签名内容逐字节一致
BODY='{"action_id":"host.disk.cleanup","target":{"instance":"db-prod-01"},"params":{"instance":"db-prod-01","path":"/var/log","older_than_days":7},"idempotency_key":""}'
SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$AGENT_TOKEN" -r | cut -d' ' -f1)
curl -sS -X POST http://127.0.0.1:9700/v1/precheck \
  -H "X-AIOPS-Signature: $SIG" -H 'Content-Type: application/json' -d "$BODY"
# 期望 {"ok":true,"detail":"/var/log 下超过 7 天的普通文件 N 个…","instances":1}
```

端到端（平台侧）：

```bash
# 注入一条主机磁盘告警 → 发起处置 → 应看到 auto/approval，而不是 blocked
curl -X POST http://127.0.0.1:18080/api/v1/remediation -H 'Content-Type: application/json' \
  -d '{"alert_id":"<id>","action_id":"host.disk.cleanup",
       "params":{"instance":"db-prod-01","path":"/var/log","older_than_days":7}}'
```

## 6. 排错

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `401 验签失败` | token 不一致，或 body 被反代改写（如压缩、重排） | 核对 `AGENT_TOKEN`；反代关闭 body 改写 |
| `目标 X 不是本机` | 策略 `hostname/aliases` 与 `target.instance` 不一致 | 对齐两边（CMDB 短名、DNS 名都写进 aliases） |
| `单元未加载（LoadState=not-found）` | 单元名写错或未安装 | `systemctl list-unit-files | grep <name>` |
| `未在 allowed_units 中登记` | 策略没放行 | 显式登记后 `systemctl restart aiops-agent` |
| `超过本机熔断阈值` | 单次命中文件数/体积过大 | 缩小 `older_than_days` 或人工清理；不要为过阈值而调大阈值 |
| 决策一直是 `suggest` | `hosts.yaml` 里 `action_mode: suggest_only`，或未登记该主机 | 改 `auto` 或补登记 |
| 执行成功但验证失败 | 清理后磁盘仍未达标 / 服务起来又挂 | 看处置单的 `verify.checks`，按失败项处理 |

## 7. 以非 root 运行（可选加固）

默认 service 用 root，因为要重启 systemd 单元。若要降权：

```bash
useradd -r -s /sbin/nologin aiops
# /etc/sudoers.d/aiops-agent
aiops ALL=(root) NOPASSWD: /bin/systemctl restart nginx.service, \
                           /bin/systemctl is-active nginx.service, \
                           /bin/systemctl show -p LoadState --value nginx.service
```

然后把 `aiops-agent.service` 的 `User=` 改为 `aiops`，并把 `agent/actions.py` 中的
`["systemctl", ...]` 改成 `["sudo", "-n", "systemctl", ...]`。
**每个允许的单元都要单独授权**，不要写 `systemctl restart *`——那等于把白名单又打开了。

## 8. 安全边界（明确不做的事）

- 不接受任意命令、不接受脚本路径、不执行 `kubectl exec`；
- 不递归删除，不跟随符号链接，只删目录下**一层**的普通文件；
- 删除不可恢复：`rollback` 对磁盘清理会返回 `ok=false`，让平台如实记录"无法回滚"，
  而不是谎报成功；
- 不做文件内容修改、不做配置变更、不做数据修复。
