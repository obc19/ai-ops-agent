"""传统服务器纳管清单：决定"这台机器允许什么、走哪条通道、下发到哪个 Agent"。

为什么必须在决策前读它：

``hosts.example.yaml`` 里写的 ``action_mode: suggest_only``、``actions_allow``、
``channel: ssh`` 如果只停留在注释层，配置就是在骗人——运维以为锁住了，
实际照样自动重启。所以这份清单是决策输入，不是文档。

区分两种情况：
- **未启用纳管**（没有 hosts.yaml）：维持原有行为，不因"未登记"而拒绝；
- **已启用纳管**（文件存在）：未登记的主机一律不自动处置（fail-closed）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from app.config.settings import Settings, get_settings


@dataclass
class HostSpec:
    instance: str
    channel: str = "agent"
    env: str = "prod"
    team: str = ""
    action_mode: str = "auto"          # auto | suggest_only
    actions_allow: list[str] = field(default_factory=list)
    agent_url: str = ""                # 该主机的 Agent 地址；留空用全局 remediation_agent_url

    @property
    def suggest_only(self) -> bool:
        return self.action_mode == "suggest_only"

    def allows(self, action_id: str) -> bool:
        # 空列表 = 不限制（与"未登记"区分开）
        return not self.actions_allow or action_id in self.actions_allow

    def to_public(self) -> dict[str, Any]:
        return {
            "instance": self.instance,
            "channel": self.channel,
            "env": self.env,
            "team": self.team,
            "action_mode": self.action_mode,
            "actions_allow": list(self.actions_allow),
            "has_agent_url": bool(self.agent_url),
        }


class HostRegistry:
    def __init__(self, hosts: dict[str, HostSpec], managed: bool, source: str = "") -> None:
        self.hosts = hosts
        self.managed = managed
        self.source = source

    @property
    def enabled(self) -> bool:
        return self.managed

    def get(self, instance: str) -> HostSpec | None:
        return self.hosts.get(instance.strip()) if instance else None

    def policy_for(self, instance: str, action_id: str) -> dict[str, Any]:
        """给决策层的主机策略视图。"""
        host = self.get(instance)
        return {
            "enforced": self.managed,
            "found": host is not None,
            "instance": instance,
            "action_mode": host.action_mode if host else "",
            "actions_allow": list(host.actions_allow) if host else [],
            "channel": host.channel if host else "",
            "action_listed": host.allows(action_id) if host else None,
        }

    def to_public(self) -> dict[str, Any]:
        return {
            "managed": self.managed,
            "source": self.source,
            "count": len(self.hosts),
            "hosts": [h.to_public() for h in self.hosts.values()],
        }


def load_hosts(path: Path | str) -> HostRegistry:
    file = Path(path)
    if not file.exists():
        # 没有清单不等于"所有主机都放行"，而是"未启用纳管"，行为保持原样
        return HostRegistry({}, managed=False)

    payload = yaml.safe_load(file.read_text(encoding="utf-8")) or {}
    items = payload.get("hosts") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise ValueError(f"{file} 格式不合法：应包含 hosts 列表")

    hosts: dict[str, HostSpec] = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError(f"{file} 中存在非映射的 host 条目")
        instance = str(item.get("instance") or "").strip()
        if not instance:
            raise ValueError(f"{file} 中存在缺少 instance 的条目")
        if instance in hosts:
            raise ValueError(f"{file} 中 instance 重复：{instance}")

        mode = str(item.get("action_mode") or "auto").strip()
        if mode not in {"auto", "suggest_only"}:
            raise ValueError(f"{instance} 的 action_mode 非法：{mode}（auto / suggest_only）")
        channel = str(item.get("channel") or "agent").strip()
        if channel not in {"agent", "ssh"}:
            raise ValueError(f"{instance} 的 channel 非法：{channel}（agent / ssh）")

        allow = item.get("actions_allow") or []
        if isinstance(allow, str):
            allow = [part.strip() for part in allow.split(",") if part.strip()]

        hosts[instance] = HostSpec(
            instance=instance,
            channel=channel,
            env=str(item.get("env") or "prod"),
            team=str(item.get("team") or ""),
            action_mode=mode,
            actions_allow=[str(a).strip() for a in allow if str(a).strip()],
            agent_url=str(item.get("agent_url") or "").strip(),
        )
    return HostRegistry(hosts, managed=True, source=str(file))


_cache: dict[str, tuple[float, HostRegistry]] = {}


def get_hosts(settings: Settings | None = None) -> HostRegistry:
    """按文件 mtime 缓存，改清单不用重启。"""
    cfg = settings or get_settings()
    path = cfg.hosts_path
    key = str(path)
    if not path.exists():
        return HostRegistry({}, managed=False)
    mtime = path.stat().st_mtime
    cached = _cache.get(key)
    if cached and cached[0] == mtime:
        return cached[1]
    registry = load_hosts(path)
    _cache[key] = (mtime, registry)
    return registry


def clear_cache() -> None:
    _cache.clear()
