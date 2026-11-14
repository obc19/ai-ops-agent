"""电话/短信渠道：P0 才用，走自建语音网关或第三方 HTTP API。

未配置 ``PHONE_WEBHOOK`` 时不参与路由（路由层会过滤），因此本类不需要 mock 兜底——
"假装打过电话"比"没打电话"更危险。
"""

from __future__ import annotations

from time import perf_counter

import httpx

from app.alerting.channels.base import BaseChannel
from app.models.alert import Alert, NotificationResult
from app.utils.logging import get_logger

logger = get_logger(__name__)


class PhoneChannel(BaseChannel):
    name = "phone"
    timeout = 5.0

    @property
    def configured_url(self) -> str:
        return self.settings.phone_webhook

    def build_payload(self, alert: Alert) -> dict:
        return {
            "text": self.summary_line(alert),
            "severity": alert.severity.value,
            "alert_id": alert.id,
            "target": alert.target,
            "secret": self.settings.phone_secret or None,
        }

    async def send(self, alert: Alert) -> NotificationResult:
        url = self.configured_url
        if not url:
            return NotificationResult(channel=self.name, ok=False, detail="未配置电话通道")
        started = perf_counter()
        try:
            async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
                resp = await client.post(url, json=self.build_payload(alert))
            ok = resp.status_code < 400
            detail = f"HTTP {resp.status_code}"
        except httpx.HTTPError as exc:
            ok, detail = False, f"拨打失败：{type(exc).__name__}"
        if not ok:
            logger.error("P0 电话通道失败（需立即人工介入）：%s", detail)
        return NotificationResult(
            channel=self.name,
            ok=ok,
            detail=detail,
            latency_ms=round((perf_counter() - started) * 1000, 1),
        )
