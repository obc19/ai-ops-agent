"""告警分发：按级别路由 + 并发投递多渠道，任一成功即视为送达。

路由逻辑在 ``app.alerting.routing``：这里只负责「拿到该级别应有的渠道 → 发出去」。
"""

from __future__ import annotations

import asyncio

from app.alerting.channels import split_channels
from app.alerting.routing import RoutingTable, get_routing
from app.config.settings import Settings, get_settings
from app.models.alert import Alert, NotificationResult
from app.utils.logging import get_logger

logger = get_logger(__name__)


class Notifier:
    def __init__(
        self, settings: Settings | None = None, routing: RoutingTable | None = None
    ) -> None:
        self.settings = settings or get_settings()
        self.routing = routing or get_routing(self.settings)

    def channels_for(self, alert: Alert) -> list[str]:
        """该告警按路由应该走的渠道（已与已配置能力取交集）。"""
        names = self.routing.resolve_channels(alert.severity, self.settings)
        alert.channels = names
        return names

    async def dispatch(
        self, alert: Alert, channels: list[str] | None = None
    ) -> list[NotificationResult]:
        names = channels if channels is not None else self.channels_for(alert)
        targets, missing = split_channels(names, self.settings)
        if not targets:
            # 没配地址 ≠ 发不出去。这种情况告警仍在控制台可见，
            # 若按「投递失败」记录，值班会误判成通知通道故障去排查。
            logger.info(
                "告警 %s（%s）仅站内可见：渠道 %s 均未配置投递地址（改 .env 或 config/aiops.yaml 后重启生效）",
                alert.id,
                alert.severity.value,
                ", ".join(missing) or "无",
            )
            return []
        results = await asyncio.gather(
            *(channel.send(alert) for channel in targets), return_exceptions=True
        )
        final: list[NotificationResult] = []
        for channel, result in zip(targets, results):
            if isinstance(result, NotificationResult):
                final.append(result)
            else:
                logger.error("%s 渠道异常：%s", channel.name, result)
                final.append(
                    NotificationResult(channel=channel.name, ok=False, detail=str(result)[:150])
                )
        succeeded = [r.channel for r in final if r.ok]
        logger.info(
            "告警 %s（%s）投递完成：成功 %s / 共 %d%s",
            alert.id,
            alert.severity.value,
            succeeded or "无",
            len(final),
            f"（未配置跳过：{', '.join(missing)}）" if missing else "",
        )
        return final
