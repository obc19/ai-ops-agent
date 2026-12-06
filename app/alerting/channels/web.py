"""Web 工作台渠道：告警本来就会出现在控制台，这里只做「已展示」的留痕。

为什么不直接跳过：流水线用「任一渠道成功」判定是否已通知。
若把控制台渠道算作不成功，会退化成"系统里看得见但状态永远没通知"，
值班复盘时无法区分「没人看」和「没发出去」。
"""

from __future__ import annotations

from app.alerting.channels.base import BaseChannel
from app.models.alert import Alert


class WebChannel(BaseChannel):
    name = "web"

    @property
    def configured_url(self) -> str:
        return ""

    @property
    def configured(self) -> bool:
        # 控制台渠道不需要任何外部地址，告警落库即已展示
        return True

    def build_payload(self, alert: Alert) -> dict:
        return {
            "alert_id": alert.id,
            "severity": alert.severity.value,
            "summary": alert.summary,
            "target": alert.target,
            "status": alert.status.value,
        }

    async def send(self, alert):  # noqa: ANN001 - 与基类签名一致
        from app.models.alert import NotificationResult

        return NotificationResult(channel=self.name, ok=True, detail="控制台已展示")
