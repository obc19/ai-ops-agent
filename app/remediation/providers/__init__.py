"""执行通道注册表：新增通道只需实现 ActionProvider 并在此登记。

注意：SSH 与中间件 API 目前一律返回"不可用"——**宁可只给操作单，也不放开自由命令**。
需要时再按 DESIGN §9.4 的五条硬规则单独实现，不给通用命令入口。
"""

from __future__ import annotations

from app.config.settings import Settings, get_settings
from app.models.enums import ActionChannel
from app.remediation.providers.base import (
    ActionProvider,
    ExecOutcome,
    PrecheckResult,
    ProviderUnavailable,
    UnavailableProvider,
)
from app.remediation.providers.host import HostAgentProvider
from app.remediation.providers.k8s import K8sProvider


def get_provider(channel: ActionChannel, settings: Settings | None = None) -> ActionProvider:
    cfg = settings or get_settings()
    if channel is ActionChannel.K8S:
        return K8sProvider(cfg)
    if channel is ActionChannel.AGENT:
        return HostAgentProvider(cfg)
    if channel is ActionChannel.SSH:
        return UnavailableProvider(
            ActionChannel.SSH, "受限 SSH 通道未启用：该主机只能生成操作单，由人工执行"
        )
    return UnavailableProvider(
        ActionChannel.API, "中间件/云 API 通道未配置凭据，暂不可执行"
    )


__all__ = [
    "ActionProvider",
    "ExecOutcome",
    "HostAgentProvider",
    "K8sProvider",
    "PrecheckResult",
    "ProviderUnavailable",
    "UnavailableProvider",
    "get_provider",
]
