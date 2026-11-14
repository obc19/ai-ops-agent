"""处置域模型：动作规格、风险定级、决策、处置单与审批。

设计约束（与 DESIGN-remediation-and-chatops.md 对齐）：
- 动作由配置声明（ActionSpec），代码不硬编码动作语义；
- 风险级只由「可逆性 / 环境 / 半径」决定，不由模型置信度决定；
- 处置单状态机独立于告警状态机，任何流转都留痕。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from app.models.enums import (
    ActionChannel,
    ApprovalDecision,
    DecisionKind,
    RemediationState,
    RiskLevel,
)
from app.utils.clock import utc_now
from app.utils.ids import new_id
from app.workflows.models import Trigger


def params_hash(params: dict[str, Any]) -> str:
    """参数快照哈希：审批即冻结，执行时不一致则拒绝。"""
    payload = json.dumps(params, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


class ParamSpec(BaseModel):
    """动作参数声明：白名单式校验，拒绝任何未声明的键。"""

    type: str = "string"          # string | int | bool
    required: bool = False
    pattern: str = ""
    enum: list[str] = Field(default_factory=list)
    default: Any = None
    max: int | None = None
    min: int | None = None

    def coerce(self, value: Any) -> Any:
        if self.type == "int":
            if isinstance(value, bool):
                raise ValueError("布尔值不能作为整数参数")
            return int(value)
        if self.type == "bool":
            if isinstance(value, str):
                return value.strip().lower() in {"1", "true", "yes", "on"}
            return bool(value)
        return str(value)

    def check(self, value: Any) -> str:
        """返回错误描述；通过则返回空串。"""
        try:
            typed = self.coerce(value)
        except (TypeError, ValueError):
            return f"参数类型应为 {self.type}"
        if self.type == "string":
            if self.pattern and not re.fullmatch(self.pattern, str(typed)):
                return f"参数格式不合法（需匹配 {self.pattern}）"
            if self.enum and str(typed) not in self.enum:
                return f"参数取值必须在 {self.enum} 内"
        if self.type == "int":
            if self.max is not None and typed > self.max:
                return f"参数超过上限 {self.max}"
            if self.min is not None and typed < self.min:
                return f"参数低于下限 {self.min}"
        return ""


class VerifySpec(BaseModel):
    """后置验证：观察窗 + 期望断言（由 provider 解释）。"""

    window: int = Field(default=300, ge=0, le=3600)
    expect: list[str] = Field(default_factory=list)


class ActionSpec(BaseModel):
    """原子动作：一次确定性调用 + 一个 undo。"""

    model_config = ConfigDict(populate_by_name=True)

    id: str
    name: str = ""
    description: str = ""
    channel: ActionChannel = ActionChannel.K8S
    # YAML 里写 risk:（与设计文档一致），代码里用 intrinsic_risk
    intrinsic_risk: int = Field(
        default=1, ge=0, le=3, validation_alias=AliasChoices("intrinsic_risk", "risk")
    )
    reversible: bool = True
    undo: str = ""
    radius: str = "instance"          # instance | service | namespace | cluster
    timeout: float = Field(default=30.0, gt=0)
    requires_approval: bool = False
    params: dict[str, ParamSpec] = Field(default_factory=dict)
    verify: VerifySpec = Field(default_factory=VerifySpec)
    # 触发条件：与异常对象的 metric / rule_id / severity / target 匹配（支持通配符）
    triggers: list[Trigger] = Field(default_factory=list)

    @property
    def display_name(self) -> str:
        return self.name or self.id

    def matched_by(self, anomaly) -> bool:
        return any(t.matches(anomaly) for t in self.triggers if not t.is_empty())

    def validate_params(self, params: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        unknown = set(params) - set(self.params)
        if unknown:
            errors.append(f"未声明的参数：{sorted(unknown)}")
        for key, spec in self.params.items():
            if key not in params:
                if spec.required and spec.default is None:
                    errors.append(f"缺少必填参数：{key}")
                continue
            detail = spec.check(params[key])
            if detail:
                errors.append(f"{key}: {detail}")
        return errors

    def normalized(self, params: dict[str, Any]) -> dict[str, Any]:
        """补齐默认值并做类型转换，供 dry-run 与执行使用同一份参数。"""
        out: dict[str, Any] = {}
        for key, spec in self.params.items():
            if key in params:
                out[key] = spec.coerce(params[key])
            elif spec.default is not None:
                out[key] = spec.default
        return out


class RiskAssessment(BaseModel):
    level: RiskLevel = RiskLevel.L1
    reason: str = ""
    factors: dict[str, int] = Field(default_factory=dict)
    env: str = "prod"

    @property
    def can_auto(self) -> bool:
        return self.level.auto_allowed


class GateResult(BaseModel):
    """五道闸门中单道的结果；顺序即优先级。"""

    gate: str
    passed: bool
    detail: str = ""
    effect: str = ""      # auto | approval | blocked | suggest


class Decision(BaseModel):
    """P 层产出：只有四种结局，不允许"再看看"这种模糊态。"""

    kind: DecisionKind = DecisionKind.SUGGEST
    action_id: str = ""
    risk: RiskAssessment = Field(default_factory=RiskAssessment)
    reasons: list[str] = Field(default_factory=list)
    gates: list[GateResult] = Field(default_factory=list)
    blocked_by: str = ""

    @property
    def executable_now(self) -> bool:
        return self.kind is DecisionKind.AUTO


class DiffEntry(BaseModel):
    path: str
    before: Any = None
    after: Any = None


class ExecutionStep(BaseModel):
    name: str
    ok: bool = True
    detail: str = ""
    elapsed_ms: float = 0.0
    at: datetime = Field(default_factory=utc_now)


class VerifyResult(BaseModel):
    passed: bool = False
    window_seconds: int = 0
    checks: list[dict[str, Any]] = Field(default_factory=list)
    detail: str = ""
    checked_at: datetime = Field(default_factory=utc_now)

    @property
    def failed_checks(self) -> list[str]:
        return [str(c.get("name")) for c in self.checks if not c.get("ok")]


class RollbackResult(BaseModel):
    attempted: bool = False
    ok: bool = False
    detail: str = ""
    at: datetime | None = None


class ExecutionRecord(BaseModel):
    started_at: datetime = Field(default_factory=utc_now)
    finished_at: datetime | None = None
    provider: str = ""
    steps: list[ExecutionStep] = Field(default_factory=list)
    error: str = ""
    rollback: RollbackResult = Field(default_factory=RollbackResult)

    @property
    def duration_ms(self) -> float:
        if not self.finished_at:
            return 0.0
        return round((self.finished_at - self.started_at).total_seconds() * 1000, 1)


class StateChange(BaseModel):
    from_state: RemediationState | None = None
    to_state: RemediationState
    actor: str = "system"
    note: str = ""
    at: datetime = Field(default_factory=utc_now)


# 与 DESIGN §5.2 一致：非法流转一律拒绝，由 API 转 409
ALLOWED_STATES: dict[RemediationState, set[RemediationState]] = {
    RemediationState.DRAFT: {
        RemediationState.PENDING_APPROVAL,
        RemediationState.BLOCKED,
        RemediationState.APPROVED,
        RemediationState.EXECUTING,
    },
    RemediationState.BLOCKED: set(),
    RemediationState.PENDING_APPROVAL: {
        RemediationState.APPROVED,
        RemediationState.REJECTED,
        RemediationState.BLOCKED,
    },
    RemediationState.APPROVED: {RemediationState.EXECUTING, RemediationState.REJECTED},
    RemediationState.EXECUTING: {
        RemediationState.VERIFYING,
        RemediationState.FAILED,
        RemediationState.ROLLING_BACK,
    },
    RemediationState.VERIFYING: {
        RemediationState.SUCCEEDED,
        RemediationState.ROLLING_BACK,
        RemediationState.FAILED,
    },
    RemediationState.ROLLING_BACK: {RemediationState.FAILED, RemediationState.SUCCEEDED},
    RemediationState.SUCCEEDED: set(),
    RemediationState.FAILED: set(),
    RemediationState.REJECTED: set(),
}


class InvalidStateTransition(RuntimeError):
    def __init__(self, current: RemediationState, target: RemediationState) -> None:
        self.current = current
        self.target = target
        super().__init__(f"处置单不允许从 {current.value} 流转到 {target.value}")


class Approval(BaseModel):
    id: str = Field(default_factory=lambda: new_id("apv"))
    remediation_id: str
    applicant: str = ""
    approver: str = ""
    decision: ApprovalDecision = ApprovalDecision.APPROVE
    note: str = ""
    params_hash: str = ""
    decided_at: datetime = Field(default_factory=utc_now)


class Remediation(BaseModel):
    """处置单：一次「要不要动、怎么动、动完是否有效」的完整记录。"""

    id: str = Field(default_factory=lambda: new_id("rem"))
    alert_id: str = ""
    diagnosis_id: str = ""
    action_id: str = ""
    action_name: str = ""
    runbook_id: str = ""
    target: dict[str, Any] = Field(default_factory=dict)
    params: dict[str, Any] = Field(default_factory=dict)
    params_hash: str = ""
    diff: list[DiffEntry] = Field(default_factory=list)
    risk: RiskAssessment = Field(default_factory=RiskAssessment)
    decision_kind: DecisionKind = DecisionKind.SUGGEST
    state: RemediationState = RemediationState.DRAFT
    requested_by: str = "system"
    requested_at: datetime = Field(default_factory=utc_now)
    approved_by: str = ""
    approved_at: datetime | None = None
    approve_note: str = ""
    approval_expires_at: datetime | None = None
    execution: ExecutionRecord | None = None
    verify: VerifyResult | None = None
    idempotency_key: str = ""
    shadow: bool = False
    note: str = ""
    expires_hit: bool = False
    history: list[StateChange] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    # ---------- 状态机 ----------
    def transition(
        self, target: RemediationState, actor: str = "system", note: str = ""
    ) -> "Remediation":
        if target is self.state:
            return self
        if target not in ALLOWED_STATES.get(self.state, set()):
            raise InvalidStateTransition(self.state, target)
        self.history.append(
            StateChange(from_state=self.state, to_state=target, actor=actor, note=note)
        )
        self.state = target
        self.updated_at = utc_now()
        return self

    @property
    def pending(self) -> bool:
        return self.state in {RemediationState.PENDING_APPROVAL, RemediationState.APPROVED}

    def public(self) -> dict[str, Any]:
        from app.utils.clock import fmt_local

        return {
            "id": self.id,
            "alert_id": self.alert_id,
            "diagnosis_id": self.diagnosis_id,
            "action_id": self.action_id,
            "action_name": self.action_name,
            "target": self.target,
            "params": self.params,
            "params_hash": self.params_hash,
            "diff": [d.model_dump(mode="json") for d in self.diff],
            "risk": {
                "level": self.risk.level.value,
                "label": self.risk.level.label,
                "reason": self.risk.reason,
                "factors": self.risk.factors,
                "env": self.risk.env,
            },
            "decision_kind": self.decision_kind.value,
            "state": self.state.value,
            "requested_by": self.requested_by,
            "requested_at": fmt_local(self.requested_at),
            "approved_by": self.approved_by,
            "approved_at": fmt_local(self.approved_at) if self.approved_at else None,
            "approve_note": self.approve_note,
            "approval_expires_at": (
                fmt_local(self.approval_expires_at) if self.approval_expires_at else None
            ),
            "execution": self.execution.model_dump(mode="json") if self.execution else None,
            "verify": self.verify.model_dump(mode="json") if self.verify else None,
            "shadow": self.shadow,
            "note": self.note,
            "history": [h.model_dump(mode="json") for h in self.history],
            "created_at": fmt_local(self.created_at),
            "updated_at": fmt_local(self.updated_at),
        }

    def card(self) -> dict[str, Any]:
        """对话/列表用的精简卡片：动作卡需要的字段一个不少，且不含内部实现。"""
        return {
            "id": self.id,
            "action": self.action_name or self.action_id,
            "action_id": self.action_id,
            "target": self.target.get("name") or self.target.get("instance") or "",
            "risk_level": self.risk.level.value,
            "risk_label": self.risk.level.label,
            "risk_reason": self.risk.reason,
            "state": self.state.value,
            "state_label": STATE_LABELS.get(self.state, self.state.value),
            "params": self.params,
            "diff": [
                {
                    "path": d.path,
                    "before": d.before,
                    "after": d.after,
                }
                for d in self.diff
            ],
            "reversible": self.risk.level.rank <= 2,
            "rollback": "支持" if self.risk.level.rank <= 2 else "不支持（需人工恢复）",
            "shadow": self.shadow,
            "idempotency_key": self.idempotency_key,
        }


STATE_LABELS: dict[RemediationState, str] = {
    RemediationState.DRAFT: "已生成",
    RemediationState.BLOCKED: "已拦截",
    RemediationState.PENDING_APPROVAL: "待审批",
    RemediationState.APPROVED: "已批准",
    RemediationState.EXECUTING: "执行中",
    RemediationState.VERIFYING: "验证中",
    RemediationState.ROLLING_BACK: "回滚中",
    RemediationState.SUCCEEDED: "已完成",
    RemediationState.FAILED: "已失败",
    RemediationState.REJECTED: "已驳回",
}
