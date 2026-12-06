"""处置服务（门面）：对话与流水线共用的唯一入口。

一条铁律：**对话触发的动作与自动处置走同一条路径**——同一套决策、同一套护栏、
同一套审计。否则 Web 对话就成了绕过护栏的后门（DESIGN §7.4 第 5 条）。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from app.alerting.routing import RoutingTable, get_routing
from app.config.settings import Settings, get_settings
from app.models.alert import Alert
from app.models.diagnosis import DiagnosisReport
from app.models.enums import (
    ActionChannel,
    ApprovalDecision,
    DecisionKind,
    RemediationState,
    Severity,
)
from app.models.events import AnomalyEvent
from app.models.remediation import (
    Approval,
    Decision,
    DiffEntry,
    Remediation,
    RiskAssessment,
    params_hash,
)
from app.remediation.catalog import ActionCatalog, get_catalog
from app.remediation.decider import DecisionInput, decide
from app.remediation.executor import RemediationExecutor
from app.remediation.hosts import HostSpec, get_hosts
from app.remediation.providers import (
    ProviderUnavailable,
    UnavailableProvider,
    get_provider,
)
from app.storage import get_store
from app.storage.store import Store
from app.utils.clock import utc_now
from app.utils.logging import get_logger

logger = get_logger(__name__)

SWITCH_KEY = "remediation.switch"


class RemediationConflict(RuntimeError):
    """状态/权限冲突，由 API 转 409/403。"""


class RemediationDenied(PermissionError):
    """审批越权（如自己批自己）。"""


class RemediationService:
    def __init__(
        self,
        settings: Settings | None = None,
        store: Store | None = None,
        catalog: ActionCatalog | None = None,
        routing: RoutingTable | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.db = store or get_store()
        self.catalog = catalog or get_catalog(self.settings.actions_path)
        self.routing = routing or get_routing(self.settings)
        self.executor = RemediationExecutor(self.settings, self.db, self.catalog)

    # ---------- 运行时开关（不改配置即可熔断）----------
    def switch_state(self) -> dict[str, Any]:
        override = self.db.kv_get(SWITCH_KEY, {}) or {}
        return {
            "enabled": bool(override.get("enabled", self.settings.remediation_enabled)),
            "shadow": bool(override.get("shadow", self.settings.remediation_shadow_mode)),
            "overridden": bool(override),
            "updated_by": override.get("updated_by", ""),
            "updated_at": override.get("updated_at", ""),
        }

    def set_switch(
        self, enabled: bool | None = None, shadow: bool | None = None, actor: str = "admin"
    ) -> dict[str, Any]:
        state = self.switch_state()
        payload = {
            "enabled": state["enabled"] if enabled is None else bool(enabled),
            "shadow": state["shadow"] if shadow is None else bool(shadow),
            "updated_by": actor,
            "updated_at": utc_now().isoformat(),
        }
        self.db.kv_set(SWITCH_KEY, payload)
        self.db.append_audit(
            "remediation_switch", payload, actor=actor, target="remediation"
        )
        logger.warning(
            "处置开关已变更：enabled=%s shadow=%s（by %s）",
            payload["enabled"],
            payload["shadow"],
            actor,
        )
        return self.switch_state()

    @property
    def active(self) -> bool:
        """真正允许动生产：开关打开且非影子模式。"""
        state = self.switch_state()
        return bool(state["enabled"] and not state["shadow"])

    # ---------- 目标与事实 ----------
    @staticmethod
    def build_target(anomaly: AnomalyEvent) -> dict[str, Any]:
        name = anomaly.target
        return {
            "cluster": anomaly.cluster,
            "namespace": anomaly.namespace,
            "name": name,
            "instance": name,
            "key": f"{anomaly.cluster}/{anomaly.namespace}/{name}",
        }

    def _provider_for(self, action: Any, host: HostSpec | None) -> Any:
        """按主机清单选通道。

        - 只登记了 ssh 的机器：通道未启用，只能出操作单（不假装能执行）；
        - 配了 per-host ``agent_url``：按机器下发，避免多台服务器全挤到同一个 Agent；
        - 其余情况沿用全局配置。
        """
        if host is not None:
            if host.channel == "ssh":
                return UnavailableProvider(
                    ActionChannel.SSH,
                    f"{host.instance} 只登记了受限 SSH 通道（未启用），只能生成操作单",
                )
            if host.agent_url:
                scoped = self.settings.model_copy(
                    update={"remediation_agent_url": host.agent_url}
                )
                return get_provider(action.channel, scoped)
        return get_provider(action.channel, self.settings)

    def _facts(self, target: dict[str, Any], key: str) -> dict[str, Any]:
        now = utc_now()
        since = now - timedelta(seconds=self.settings.remediation_cooldown)
        target_key = str(target.get("key") or "")
        duplicate = self.db.find_remediation_by_key(key, now - timedelta(days=1))
        return {
            "recent_same_target": self.db.count_recent_remediations(target_key, since),
            "inflight": self.db.count_active_remediations(),
            "duplicate_of": duplicate.id if duplicate and duplicate.state.value in {
                "executing", "verifying", "approved", "succeeded", "pending_approval"
            } else "",
        }

    @staticmethod
    def idempotency_key(alert_id: str, action_id: str, target: dict[str, Any]) -> str:
        return f"{alert_id or 'adhoc'}:{action_id}:{target.get('key') or target.get('name')}"

    # ---------- 评估 ----------
    async def evaluate(
        self,
        *,
        alert: Alert | None,
        report: DiagnosisReport | None,
        anomaly: AnomalyEvent,
        action_id: str = "",
        params: dict[str, Any] | None = None,
        actor: str = "system",
    ) -> tuple[Remediation | None, Decision]:
        action = self.catalog.get(action_id) if action_id else self.catalog.match(anomaly)
        target = self.build_target(anomaly)
        env = str((anomaly.context or {}).get("env") or "prod")
        severity = alert.severity if alert else anomaly.severity

        if action is None and action_id:
            # 显式点名了动作却拿不到：要么命中拦截清单（明确拒绝），要么根本没注册
            blocked_by = self.catalog.is_blocked(action_id)
            decision = Decision(
                kind=DecisionKind.BLOCKED if blocked_by else DecisionKind.SUGGEST,
                action_id=action_id,
                reasons=[
                    f"动作 {action_id} 命中拦截规则 `{blocked_by}`，永不执行"
                    if blocked_by
                    else f"动作 {action_id} 未在动作目录中注册，无法执行"
                ],
                risk=RiskAssessment(),
                blocked_by=blocked_by or "未注册动作",
            )
            return None, decision

        if action is None:
            decision = Decision(
                kind=DecisionKind.SUGGEST,
                reasons=["未匹配到已注册动作，只能给建议"],
                risk=RiskAssessment(),
            )
            return None, decision

        supplied = dict(params or {})
        # 动作参数里与本对象同名的键默认取对象自身：``回滚上一版本`` 需要
        # namespace/name，而这两项本来就是「要处置哪个对象」的一部分。
        # 不补齐的话，自动处置会因为「缺少必填参数」被护栏拦下，等于永远动不了。
        for key in ("cluster", "namespace", "name", "instance"):
            if key not in supplied and target.get(key):
                supplied[key] = target[key]
        normalized = action.normalized(supplied)

        # 主机纳管策略（hosts.yaml）：决定这台机器能不能动、走哪条通道、发给哪个 Agent
        registry = get_hosts(self.settings)
        instance_name = str(target.get("instance") or target.get("name") or "")
        host = registry.get(instance_name)
        host_policy = registry.policy_for(instance_name, action.id)

        provider = self._provider_for(action, host)
        available = provider.available
        detail = provider.unavailable_reason
        instances = 1
        if available:
            try:
                pre = await provider.precheck(action, target, normalized)
                available = pre.ok
                detail = pre.detail
                instances = max(pre.instances, 1)
            except ProviderUnavailable as exc:
                available, detail = False, str(exc)

        key = self.idempotency_key(alert.id if alert else "", action.id, target)
        facts = self._facts(target, key)
        switch = self.switch_state()

        # dry-run 必须发生在决策之前：护栏要拿"这次到底会改什么"当判据。
        # 先决策再补差异，等于让 dry-run 护栏空转（diff 恒为 None → 永远拒绝）。
        diff: list[DiffEntry] = []
        if available:
            try:
                diff = await provider.dry_run(action, target, normalized)
            except ProviderUnavailable as exc:
                available, detail = False, str(exc)
            except Exception as exc:  # noqa: BLE001 - 预演失败不阻断决策，交给护栏判定
                logger.warning("dry-run 预演失败（%s）：%s", action.id, exc)
                diff = []

        decision = decide(
            DecisionInput(
                settings=self.settings,
                catalog=self.catalog,
                routing=self.routing,
                anomaly=anomaly,
                report=report,
                severity=severity,
                action=action,
                params=normalized,
                target=target,
                env=env,
                instances=instances,
                freeze_window=_freeze(self.settings),
                provider_available=available,
                provider_detail=detail,
                provider_dual_sign=provider.dual_sign,
                kill_switch_open=bool(switch["enabled"] or switch["shadow"]),
                host_policy=host_policy,
                diff=diff,
                **facts,
            )
        )

        if decision.kind is DecisionKind.SUGGEST:
            return None, decision

        rem = Remediation(
            alert_id=alert.id if alert else "",
            diagnosis_id=report.id if report else "",
            action_id=action.id,
            action_name=action.display_name,
            target=target,
            params=normalized,
            params_hash=params_hash(normalized),
            risk=decision.risk,
            decision_kind=decision.kind,
            requested_by=actor,
            idempotency_key=key,
            note="；".join(decision.reasons[-2:])[:300],
        )

        # 差异随处置单一起冻结：审批人看到的就是执行前的现场，执行时不会重新预演
        if decision.kind in {DecisionKind.AUTO, DecisionKind.APPROVAL}:
            rem.diff = diff

        if decision.kind is DecisionKind.BLOCKED:
            rem.transition(RemediationState.BLOCKED, actor="system", note=decision.blocked_by)
        elif decision.kind is DecisionKind.APPROVAL:
            rem.transition(RemediationState.PENDING_APPROVAL, actor="system", note="等待审批")
        elif decision.kind is DecisionKind.SUGGEST:
            return None, decision

        self.db.save_remediation(rem)
        self.db.append_audit(
            "remediation_proposed",
            {
                "remediation_id": rem.id,
                "action": action.id,
                "decision": decision.kind.value,
                "risk": decision.risk.level.value,
                "state": rem.state.value,
                "reasons": decision.reasons[-3:],
            },
            actor=actor,
            target=str(target.get("name") or ""),
        )
        return rem, decision

    # ---------- 自动处置 ----------
    async def auto_handle(
        self, alert: Alert, report: DiagnosisReport | None, anomaly: AnomalyEvent
    ) -> Remediation | None:
        state = self.switch_state()
        if not state["enabled"] and not state["shadow"]:
            return None
        rem, decision = await self.evaluate(
            alert=alert, report=report, anomaly=anomaly, actor="system"
        )
        if rem is None:
            return None

        if decision.kind is not DecisionKind.AUTO:
            return rem

        if not self.active:
            rem.shadow = True
            rem.note = (rem.note + "｜影子模式：只记录不执行").strip("｜")
            self.db.save_remediation(rem)
            return rem

        self._alert_to(alert, "auto_healing", "系统开始自动处置")
        rem = await self.executor.run(rem, actor="system")
        self._sync_alert(alert, rem)
        return rem

    # ---------- 审批与执行 ----------
    def approve(
        self, remediation_id: str, approver: str, note: str = "", allow_self: bool = False
    ) -> Remediation:
        rem = self._require(remediation_id)
        if rem.state is not RemediationState.PENDING_APPROVAL:
            raise RemediationConflict(f"当前状态为 {rem.state.value}，不可审批")
        if rem.approval_expires_at and utc_now() > rem.approval_expires_at:
            self._expire(rem, "审批超时")
            raise RemediationConflict("审批已过期，请重新发起")

        if approver == rem.requested_by and not allow_self:
            raise RemediationDenied("申请人不能审批自己发起的处置（四人眼原则）")
        if params_hash(rem.params) != rem.params_hash:
            raise RemediationConflict("参数已被改动，审批内容失效，请重新发起")

        rem.approved_by = approver
        rem.approved_at = utc_now()
        rem.approve_note = note
        rem.approval_expires_at = utc_now() + timedelta(
            seconds=self.settings.remediation_approval_ttl
        )
        rem.transition(RemediationState.APPROVED, actor=approver, note=note or "审批通过")
        self.db.save_remediation(rem)
        self.db.save_approval(
            Approval(
                remediation_id=rem.id,
                applicant=rem.requested_by,
                approver=approver,
                decision=ApprovalDecision.APPROVE,
                note=note,
                params_hash=rem.params_hash,
            )
        )
        self.db.append_audit(
            "remediation_approved",
            {"remediation_id": rem.id, "note": note, "ttl": self.settings.remediation_approval_ttl},
            actor=approver,
        )
        return rem

    def reject(self, remediation_id: str, approver: str, note: str = "") -> Remediation:
        rem = self._require(remediation_id)
        if rem.state not in {
            RemediationState.PENDING_APPROVAL,
            RemediationState.APPROVED,
        }:
            raise RemediationConflict(f"当前状态为 {rem.state.value}，不可驳回")
        rem.transition(RemediationState.REJECTED, actor=approver, note=note or "人工驳回")
        self.db.save_remediation(rem)
        self.db.save_approval(
            Approval(
                remediation_id=rem.id,
                applicant=rem.requested_by,
                approver=approver,
                decision=ApprovalDecision.REJECT,
                note=note,
                params_hash=rem.params_hash,
            )
        )
        self.db.append_audit(
            "remediation_rejected", {"remediation_id": rem.id, "note": note}, actor=approver
        )
        return rem

    async def execute(self, remediation_id: str, actor: str = "operator") -> Remediation:
        rem = self._require(remediation_id)
        if rem.shadow:
            raise RemediationConflict("影子模式下不执行，请先关闭影子模式")
        if rem.state is RemediationState.PENDING_APPROVAL:
            raise RemediationConflict("尚未审批，不能执行")
        if rem.state is RemediationState.APPROVED:
            if rem.approval_expires_at and utc_now() > rem.approval_expires_at:
                self._expire(rem, "审批已过期，执行被拒绝")
                raise RemediationConflict("审批已过期，请重新发起")
        elif not (rem.state is RemediationState.DRAFT and rem.decision_kind is DecisionKind.AUTO):
            raise RemediationConflict(f"当前状态为 {rem.state.value}，不可执行")

        await self._maybe_alert(rem.alert_id, "auto_healing", f"{actor} 触发执行")
        rem = await self.executor.run(rem, actor=actor)
        await self._sync_alert_by_id(rem.alert_id, rem)
        return rem

    # ---------- 查询 ----------
    def _require(self, remediation_id: str) -> Remediation:
        rem = self.db.get_remediation(remediation_id)
        if rem is None:
            raise KeyError(remediation_id)
        return rem

    def get(self, remediation_id: str) -> Remediation:
        return self._require(remediation_id)

    def list(
        self,
        state: str | None = None,
        limit: int = 50,
        alert_id: str | None = None,
    ) -> list[Remediation]:
        return self.db.list_remediations(state=state, limit=limit, alert_id=alert_id)

    def pending_approvals(self) -> list[Remediation]:
        return [
            r
            for r in self.db.list_remediations(state=RemediationState.PENDING_APPROVAL.value, limit=100)
        ]

    # ---------- 告警联动 ----------
    def _alert_to(self, alert: Alert | None, status: str, note: str) -> None:
        if alert is None:
            return
        from app.models.alert import InvalidTransition
        from app.models.enums import AlertStatus

        try:
            alert.transition(AlertStatus(status), actor="system", note=note)
            self.db.save_alert(alert)
        except InvalidTransition as exc:
            logger.info("告警状态未变更（%s）：%s", note, exc)

    async def _maybe_alert(self, alert_id: str, status: str, note: str) -> None:
        if not alert_id:
            return
        alert = self.db.get_alert(alert_id)
        self._alert_to(alert, status, note)

    async def _sync_alert_by_id(self, alert_id: str, rem: Remediation) -> None:
        if not alert_id:
            return
        alert = self.db.get_alert(alert_id)
        self._sync_alert(alert, rem)

    def _sync_alert(self, alert: Alert | None, rem: Remediation) -> None:
        if alert is None:
            return
        if rem.state is RemediationState.SUCCEEDED:
            self._alert_to(alert, "resolved", f"自动处置成功：{rem.action_id}")
        elif rem.state is RemediationState.FAILED:
            note = "自动处置失败，转人工"
            if rem.execution and rem.execution.rollback.attempted:
                note = "自动处置失败已回滚，转人工"
            self._alert_to(alert, "notified", note)

    def _expire(self, rem: Remediation, note: str) -> None:
        try:
            rem.transition(RemediationState.REJECTED, actor="system", note=note)
            self.db.save_remediation(rem)
            self.db.save_approval(
                Approval(
                    remediation_id=rem.id,
                    applicant=rem.requested_by,
                    approver="system",
                    decision=ApprovalDecision.EXPIRE,
                    note=note,
                    params_hash=rem.params_hash,
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("处置 %s 过期处理失败：%s", rem.id, exc)

    # ---------- 操作单（L3 / 通道不可用时的唯一出口）----------
    @staticmethod
    def operation_sheet(rem: Remediation) -> dict[str, Any]:
        name = str(rem.target.get("name") or rem.target.get("instance") or "")
        ns = str(rem.target.get("namespace") or "default")
        params = rem.params
        commands: list[str] = []
        if rem.action_id.startswith("k8s.") and "restart" in rem.action_id:
            commands = [f"kubectl -n {ns} delete pod {name}"]
        elif rem.action_id.startswith("k8s.") and "scale" in rem.action_id:
            commands = [f"kubectl -n {ns} scale deploy {name} --replicas={params.get('replicas')}"]
        elif rem.action_id.startswith("k8s.") and "rollback" in rem.action_id:
            commands = [f"kubectl -n {ns} rollout undo deploy {name}"]
        elif rem.action_id.startswith("host.") and "unit" in rem.action_id:
            commands = [f"systemctl restart {params.get('unit') or name}"]
        elif rem.action_id.startswith("host.") and "disk" in rem.action_id:
            commands = [
                f"logrotate -f /etc/logrotate.d/{name}",
                f"find {params.get('path') or '/var/log'} -type f -mtime +{params.get('older_than_days', 7)} -delete",
            ]
        else:
            commands = [f"# 该动作未提供自动化实现：{rem.action_id}"]

        return {
            "remediation_id": rem.id,
            "action": rem.action_name or rem.action_id,
            "target": {"cluster": rem.target.get("cluster"), "namespace": ns, "name": name},
            "risk": rem.risk.level.value,
            "reason": rem.risk.reason,
            "commands": commands,
            "warning": "高危或不可逆动作不自动执行：请人工核对影响面后执行，并保留回滚证据",
        }


def _freeze(settings: Settings) -> str:
    from app.alerting.routing import active_freeze_window

    return active_freeze_window(settings)


_service: RemediationService | None = None


def get_remediation_service() -> RemediationService:
    global _service
    if _service is None:
        _service = RemediationService()
    return _service


def reset_remediation_service() -> None:
    global _service
    _service = None


__all__ = [
    "RemediationConflict",
    "RemediationDenied",
    "RemediationService",
    "get_remediation_service",
    "reset_remediation_service",
]
