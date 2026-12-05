"""主机 Agent 执行通道（传统服务器默认通道）。

为什么不是 SSH：SSH 自由命令等于把 RCE 交给模型与配置。
Agent 只接收 ``action_id`` + 结构化参数，并在本地做二次校验（双签），
心跳缺失时整机降级为"仅建议"——这些约束在协议层就要体现，而不是靠约定。
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import httpx

from app.models.enums import ActionChannel
from app.models.remediation import (
    ActionSpec,
    DiffEntry,
    ExecutionStep,
    VerifyResult,
)
from app.remediation.providers.base import (
    ActionProvider,
    ExecOutcome,
    PrecheckResult,
    ProviderUnavailable,
)
from app.utils.logging import get_logger

logger = get_logger(__name__)


class HostAgentProvider(ActionProvider):
    channel = ActionChannel.AGENT
    dual_sign = True   # 服务端策略 + Agent 本地策略

    @property
    def available(self) -> bool:
        if not (self.settings.remediation_agent_url and self.settings.remediation_agent_token):
            return False
        # 只配证书不配私钥（或反之）时握手必然失败，提前判不可用，别等到执行才报错
        has_cert = bool(self.settings.remediation_agent_cert)
        has_key = bool(self.settings.remediation_agent_key)
        return has_cert == has_key

    @property
    def unavailable_reason(self) -> str:
        if not self.settings.remediation_agent_url:
            return "未配置主机 Agent 网关（REMEDIATION_AGENT_URL），主机动作不可执行"
        if not self.settings.remediation_agent_token:
            return "未配置 Agent 签名密钥（REMEDIATION_AGENT_TOKEN），拒绝下发"
        has_cert = bool(self.settings.remediation_agent_cert)
        has_key = bool(self.settings.remediation_agent_key)
        if has_cert and not has_key:
            return "已配置客户端证书但缺少私钥（REMEDIATION_AGENT_KEY）"
        if has_key and not has_cert:
            return "已配置客户端私钥但缺少证书（REMEDIATION_AGENT_CERT）"
        return ""

    def _client_kwargs(self) -> dict[str, Any]:
        """mTLS 参数：三者齐备才带上，否则保持普通 HTTPS。"""
        kwargs: dict[str, Any] = {"timeout": 30.0, "trust_env": False}
        cert = self.settings.remediation_agent_cert
        key = self.settings.remediation_agent_key
        ca = self.settings.remediation_agent_ca
        if cert and key:
            kwargs["cert"] = (cert, key)
        if ca:
            kwargs["verify"] = ca
        return kwargs

    def _sign(self, body: bytes) -> str:
        return hmac.new(
            self.settings.remediation_agent_token.encode("utf-8"), body, hashlib.sha256
        ).hexdigest()

    async def _call(self, op: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.available:
            raise ProviderUnavailable(self.unavailable_reason)
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        url = f"{self.settings.remediation_agent_url.rstrip('/')}/v1/{op}"
        try:
            async with httpx.AsyncClient(**self._client_kwargs()) as client:
                resp = await client.post(
                    url,
                    content=body,
                    headers={
                        "Content-Type": "application/json",
                        "X-AIOPS-Signature": self._sign(body),
                    },
                )
            if resp.status_code >= 400:
                raise ProviderUnavailable(f"Agent 返回 HTTP {resp.status_code}")
            return resp.json()
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"Agent 不可达：{type(exc).__name__}") from exc

    def _payload(self, action: ActionSpec, target: dict, params: dict, key: str = "") -> dict:
        return {
            "action_id": action.id,
            "target": target,
            "params": params,
            "idempotency_key": key,
        }

    async def precheck(self, action, target, params) -> PrecheckResult:  # noqa: ANN001
        data = await self._call("precheck", self._payload(action, target, params))
        return PrecheckResult(
            ok=bool(data.get("ok", False)),
            detail=str(data.get("detail", ""))[:200],
            instances=int(data.get("instances") or 1),
        )

    async def dry_run(self, action, target, params) -> list[DiffEntry]:  # noqa: ANN001
        data = await self._call("dry-run", self._payload(action, target, params))
        return [DiffEntry.model_validate(item) for item in data.get("diff") or []]

    async def execute(self, action, target, params, idempotency_key) -> ExecOutcome:  # noqa: ANN001
        data = await self._call(
            "execute", self._payload(action, target, params, idempotency_key)
        )
        steps = [ExecutionStep.model_validate(s) for s in data.get("steps") or []]
        return ExecOutcome(
            ok=bool(data.get("ok", False)), detail=str(data.get("detail", ""))[:300], steps=steps
        )

    async def verify(self, action, target, params, window) -> VerifyResult:  # noqa: ANN001
        data = await self._call("verify", self._payload(action, target, params))
        return VerifyResult(
            passed=bool(data.get("passed", False)),
            window_seconds=int(data.get("window") or window),
            checks=list(data.get("checks") or []),
            detail=str(data.get("detail", ""))[:300],
        )

    async def rollback(self, action, target, params) -> tuple[bool, str]:  # noqa: ANN001
        data = await self._call("rollback", self._payload(action, target, params))
        return bool(data.get("ok", False)), str(data.get("detail", ""))[:300]
