"""执行器契约：一个动作 = precheck → dry-run → execute → verify → rollback。

同一契约由两类实现承担（DESIGN §6.5）：
- ``k8s``：直连集群 API，靠 RBAC 与 catalog 双签；
- ``agent``：主机 Agent，靠 mTLS 与本地策略双签。

**决策层与治理层只认 ActionSpec，不感知通道**，否则双栈会退化成两套产品。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from app.config.settings import Settings, get_settings
from app.models.enums import ActionChannel
from app.models.remediation import ActionSpec, DiffEntry, ExecutionStep, VerifyResult


class ProviderUnavailable(RuntimeError):
    """通道不可用：必须显式降级，不允许"假装执行成功"。"""


@dataclass
class PrecheckResult:
    ok: bool = True
    detail: str = ""
    instances: int = 1


@dataclass
class ExecOutcome:
    ok: bool = True
    detail: str = ""
    steps: list[ExecutionStep] = field(default_factory=list)


class ActionProvider(ABC):
    channel: ActionChannel
    #: 是否支持"服务端策略 + 执行端策略"双签（自动执行的前提）
    dual_sign: bool = False

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    @property
    def available(self) -> bool:
        return True

    @property
    def unavailable_reason(self) -> str:
        return ""

    # ---------- 子类实现 ----------
    @abstractmethod
    async def precheck(
        self, action: ActionSpec, target: dict[str, Any], params: dict[str, Any]
    ) -> PrecheckResult: ...

    @abstractmethod
    async def dry_run(
        self, action: ActionSpec, target: dict[str, Any], params: dict[str, Any]
    ) -> list[DiffEntry]: ...

    @abstractmethod
    async def execute(
        self,
        action: ActionSpec,
        target: dict[str, Any],
        params: dict[str, Any],
        idempotency_key: str,
    ) -> ExecOutcome: ...

    @abstractmethod
    async def verify(
        self, action: ActionSpec, target: dict[str, Any], params: dict[str, Any], window: int
    ) -> VerifyResult: ...

    @abstractmethod
    async def rollback(
        self, action: ActionSpec, target: dict[str, Any], params: dict[str, Any]
    ) -> tuple[bool, str]: ...


class UnavailableProvider(ActionProvider):
    """未接通的通道：SSH 兜底、中间件 API 等。只允许生成操作单。"""

    def __init__(self, channel: ActionChannel, reason: str) -> None:
        super().__init__()
        self.channel = channel
        self._reason = reason

    @property
    def available(self) -> bool:
        return False

    @property
    def unavailable_reason(self) -> str:
        return self._reason

    async def precheck(self, action, target, params):  # noqa: ANN001
        raise ProviderUnavailable(self._reason)

    async def dry_run(self, action, target, params):  # noqa: ANN001
        raise ProviderUnavailable(self._reason)

    async def execute(self, action, target, params, idempotency_key):  # noqa: ANN001
        raise ProviderUnavailable(self._reason)

    async def verify(self, action, target, params, window):  # noqa: ANN001
        raise ProviderUnavailable(self._reason)

    async def rollback(self, action, target, params):  # noqa: ANN001
        raise ProviderUnavailable(self._reason)
