"""执行器：把处置单从「已批准」推到「已完成/已回滚」，全程留痕。

硬约束（缺一不可）：
- 前置校验不过 → 不执行；
- 无 dry-run 差异 → 不执行；
- 验证不过 → **必须回滚**；回滚失败 → 直接发 P0 自告警（业务 + 工具自身）；
- 任何异常都要落成 ``FAILED`` 并写审计，不允许"卡在执行中"。
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from app.alerting.policy import raise_system_alert
from app.config.settings import Settings, get_settings
from app.models.enums import RemediationState, Severity
from app.models.remediation import (
    ExecutionRecord,
    ExecutionStep,
    Remediation,
    RollbackResult,
)
from app.remediation.catalog import ActionCatalog, get_catalog
from app.remediation.providers import ActionProvider, ProviderUnavailable, get_provider
from app.storage.store import Store
from app.storage import get_store
from app.utils.clock import utc_now
from app.utils.logging import get_logger

logger = get_logger(__name__)

# 同步复核上限：真实观察窗由后台任务持续复核，请求路径不能挂 5 分钟
SYNC_VERIFY_CAP = 2.0


class RemediationError(RuntimeError):
    """执行阶段的业务失败（区别于通道不可用）。"""


class RemediationExecutor:
    def __init__(
        self,
        settings: Settings | None = None,
        store: Store | None = None,
        catalog: ActionCatalog | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.db = store or get_store()
        self.catalog = catalog or get_catalog(self.settings.actions_path)

    async def run(
        self,
        rem: Remediation,
        *,
        actor: str = "system",
        provider: ActionProvider | None = None,
    ) -> Remediation:
        action = self.catalog.get(rem.action_id)
        if action is None:
            return self._fail(rem, f"动作 {rem.action_id} 不在目录中", actor)

        provider = provider or get_provider(action.channel, self.settings)
        rem.execution = ExecutionRecord(provider=type(provider).__name__)
        self._record(rem, RemediationState.EXECUTING, actor, "开始执行")
        self.db.save_remediation(rem)

        try:
            pre = await provider.precheck(action, rem.target, rem.params)
            rem.execution.steps.append(
                ExecutionStep(name="precheck", ok=pre.ok, detail=pre.detail)
            )
            if not pre.ok:
                raise RemediationError(f"前置校验失败：{pre.detail}")

            if not rem.diff:
                rem.diff = await provider.dry_run(action, rem.target, rem.params)
            if not rem.diff:
                raise RemediationError("dry-run 未产生变更，已放弃执行")
            rem.execution.steps.append(
                ExecutionStep(name="dry-run", ok=True, detail=f"{len(rem.diff)} 处变更")
            )

            outcome = await provider.execute(
                action, rem.target, rem.params, rem.idempotency_key
            )
            rem.execution.steps.extend(outcome.steps)
            if not outcome.ok:
                raise RemediationError(outcome.detail or "执行失败")

            self._record(rem, RemediationState.VERIFYING, actor, "开始后置验证")
            self.db.save_remediation(rem)
            # 真实观察窗异步复核；这里只做同步复核，避免阻塞请求
            window = min(float(action.verify.window or 0), SYNC_VERIFY_CAP)
            if window > 0:
                await asyncio.sleep(window)
            verify = await provider.verify(
                action, rem.target, rem.params, int(action.verify.window or 0)
            )
            rem.verify = verify
            if verify.passed:
                rem.execution.finished_at = utc_now()
                self._record(rem, RemediationState.SUCCEEDED, actor, "验证通过")
                self.db.save_remediation(rem)
                self.db.append_audit(
                    "remediation_succeeded",
                    {"remediation_id": rem.id, "action": rem.action_id, "detail": verify.detail},
                    actor=actor,
                    target=str(rem.target.get("name") or rem.target.get("instance") or ""),
                )
                return rem

            # ---- 验证失败：回滚 ----
            self._record(
                rem, RemediationState.ROLLING_BACK, actor, f"验证失败：{verify.detail}"
            )
            self.db.save_remediation(rem)
            ok, detail = await provider.rollback(action, rem.target, rem.params)
            rem.execution.rollback = RollbackResult(
                attempted=True, ok=ok, detail=detail, at=utc_now()
            )
            rem.execution.finished_at = utc_now()
            if ok:
                self._record(rem, RemediationState.FAILED, actor, f"已回滚：{detail}")
            else:
                self._record(rem, RemediationState.FAILED, actor, f"回滚失败：{detail}")
                raise_system_alert(
                    metric="remediation_rollback_failed",
                    summary=f"处置 {rem.id} 回滚失败，需人工接管：{rem.action_id}",
                    severity=Severity.P0,
                    detail=detail,
                    suggestion=["立即人工介入恢复", "核对目标当前状态", "关闭自动处置开关"],
                    store=self.db,
                )
            self.db.save_remediation(rem)
            self.db.append_audit(
                "remediation_failed",
                {"remediation_id": rem.id, "verify": verify.model_dump(mode="json"),
                 "rollback_ok": ok},
                actor=actor,
            )
            return rem

        except ProviderUnavailable as exc:
            return self._fail(rem, f"执行通道不可用：{exc}", actor, degrade="manual")
        except RemediationError as exc:
            return self._fail(rem, str(exc), actor)
        except Exception as exc:  # noqa: BLE001 - 任何异常都要落状态，不能卡住
            logger.exception("处置执行异常：%s", exc)
            return self._fail(rem, f"执行异常：{type(exc).__name__}: {exc}"[:300], actor)

    # ---------- 内部 ----------
    def _record(
        self, rem: Remediation, target: RemediationState, actor: str, note: str
    ) -> None:
        try:
            rem.transition(target, actor=actor, note=note)
        except Exception as exc:  # noqa: BLE001 - 状态机冲突时以落库为准，不丢现场
            logger.warning("处置 %s 状态流转失败（忽略）：%s", rem.id, exc)

    def _fail(
        self, rem: Remediation, reason: str, actor: str, degrade: str = ""
    ) -> Remediation:
        if rem.execution is None:
            rem.execution = ExecutionRecord(provider="")
        rem.execution.error = reason
        rem.execution.finished_at = utc_now()
        rem.note = (rem.note + f"｜{reason}").strip("｜")
        self._record(rem, RemediationState.FAILED, actor, reason)
        self.db.save_remediation(rem)
        self.db.append_audit(
            "remediation_failed",
            {"remediation_id": rem.id, "reason": reason, "degrade": degrade},
            actor=actor,
        )
        logger.warning("处置 %s 失败：%s", rem.id, reason)
        return rem

    # ---------- 对外小工具 ----------
    async def preview_diff(
        self, rem: Remediation, provider: ActionProvider | None = None
    ) -> list[Any]:
        """供动作卡展示：执行前先算差异，失败不阻断（返回空表示"无法预演"）。"""
        action = self.catalog.get(rem.action_id)
        if action is None:
            return []
        provider = provider or get_provider(action.channel, self.settings)
        try:
            return await provider.dry_run(action, rem.target, rem.params)
        except ProviderUnavailable as exc:
            logger.info("dry-run 不可用：%s", exc)
            return []
