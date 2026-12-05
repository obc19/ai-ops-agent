"""Agent 本地策略：双签里的"第二签"。

平台侧的风险定级解决"该不该动"，这里解决"这台机器允不允许动"。
两者独立：平台被攻破、配置写错、或动作目录被改宽，都不能让本机越界。

策略文件缺失或关键白名单为空时，对应动作直接不可用（fail-closed），
不做"没配就放行"的兜底。
"""

from __future__ import annotations

import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_ACTIONS = ("host.unit.restart", "host.disk.cleanup")


@dataclass
class AgentPolicy:
    """一台机器允许执行什么。"""

    #: 本机标识，用于校验平台下发的 target.instance 是否是本机（防错投）
    hostname: str = field(default_factory=socket.gethostname)
    #: 额外允许的别名（例如 CMDB 里登记的短名、DNS 名）
    aliases: list[str] = field(default_factory=list)

    #: 允许执行的动作 ID；不在列表里的动作一律拒绝
    allowed_actions: list[str] = field(default_factory=lambda: list(DEFAULT_ACTIONS))
    #: 允许重启的 systemd 单元，必须显式登记；空 = 不允许重启任何单元
    allowed_units: list[str] = field(default_factory=list)
    #: 允许清理的目录，必须显式登记；空 = 不允许清理任何目录
    allowed_paths: list[str] = field(default_factory=list)

    #: 单次清理的熔断阈值：超过任一条即拒绝，要求人工介入
    max_cleanup_files: int = 2000
    max_cleanup_bytes: int = 5 * 1024**3
    #: 外部命令超时（秒）
    command_timeout: int = 60
    #: 是否允许在非 Linux 上启动（测试机 / 演练环境用）
    allow_non_linux: bool = False

    source: str = ""

    # ---------- 判定 ----------
    def accepts_instance(self, instance: str) -> bool:
        """平台下发的目标是否是本机。空值视为不匹配——宁可不执行，也不错投。"""
        if not instance:
            return False
        candidate = instance.strip().lower()
        names = {self.hostname.strip().lower(), *(a.strip().lower() for a in self.aliases)}
        return candidate in names

    def allows_action(self, action_id: str) -> bool:
        return action_id in set(self.allowed_actions)

    def allows_unit(self, unit: str) -> bool:
        return unit in set(self.allowed_units)

    def allows_path(self, path: str) -> bool:
        # 用 realpath 比较，避免 ../ 或符号链接绕过
        try:
            resolved = str(Path(path).resolve())
        except OSError:
            return False
        for allowed in self.allowed_paths:
            try:
                if resolved == str(Path(allowed).resolve()):
                    return True
            except OSError:
                continue
        return False

    def digest(self) -> str:
        """策略摘要，供心跳与审计比对（只看"哪些被允许"，不含密钥）。"""
        import hashlib
        import json

        payload = {
            "hostname": self.hostname,
            "actions": sorted(self.allowed_actions),
            "units": sorted(self.allowed_units),
            "paths": sorted(self.allowed_paths),
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

    def to_public(self) -> dict[str, Any]:
        return {
            "hostname": self.hostname,
            "aliases": list(self.aliases),
            "actions": list(self.allowed_actions),
            "units": list(self.allowed_units),
            "paths": list(self.allowed_paths),
            "digest": self.digest(),
        }


def load_policy(path: str | Path) -> AgentPolicy:
    """加载策略；文件缺失直接抛错（启动期就要失败，而不是运行期才发现）。"""
    file = Path(path)
    if not file.exists():
        raise FileNotFoundError(f"策略文件不存在：{file}")
    payload = yaml.safe_load(file.read_text(encoding="utf-8")) or {}
    if not isinstance(payload, dict):
        raise ValueError(f"策略文件格式不合法（应为映射）：{file}")

    def _strs(key: str, default: list[str] | None = None) -> list[str]:
        value = payload.get(key, default if default is not None else [])
        if value is None:
            return []
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        if not isinstance(value, list):
            raise ValueError(f"策略字段 {key} 应为字符串列表")
        return [str(item).strip() for item in value if str(item).strip()]

    policy = AgentPolicy(
        hostname=str(payload.get("hostname") or socket.gethostname()).strip(),
        aliases=_strs("aliases"),
        allowed_actions=_strs("allowed_actions", list(DEFAULT_ACTIONS)),
        allowed_units=_strs("allowed_units"),
        allowed_paths=_strs("allowed_paths"),
        max_cleanup_files=int(payload.get("max_cleanup_files") or 2000),
        max_cleanup_bytes=int(payload.get("max_cleanup_bytes") or 5 * 1024**3),
        command_timeout=int(payload.get("command_timeout") or 60),
        allow_non_linux=bool(payload.get("allow_non_linux") or False),
        source=str(file),
    )
    if policy.max_cleanup_files <= 0 or policy.max_cleanup_bytes <= 0:
        raise ValueError("清理阈值必须为正数")
    return policy
