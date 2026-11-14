"""枚举定义：与需求文档中的分级、状态一一对应。"""

from __future__ import annotations

from enum import StrEnum


class SourceType(StrEnum):
    METRIC = "metric"
    LOG = "log"
    TRACE = "trace"
    K8S = "k8s"


class Severity(StrEnum):
    P0 = "P0"
    P1 = "P1"
    P2 = "P2"

    @property
    def rank(self) -> int:
        return {"P0": 0, "P1": 1, "P2": 2}[self.value]

    @property
    def suppressible(self) -> bool:
        """P0 不参与抑制，直接升级。"""
        return self is not Severity.P0

    @property
    def is_page(self) -> bool:
        """是否需要打断人（P0/P1 需要，P2 走异步）。"""
        return self.rank <= 1


class RiskLevel(StrEnum):
    """动作风险级：由「可逆性」而非「AI 置信度」决定能否自动执行。

    L0 只读 / L1 低危可逆（可自动）/ L2 中危（需审批）/ L3 高危不可逆（永久拦截）
    """

    L0 = "L0"
    L1 = "L1"
    L2 = "L2"
    L3 = "L3"

    @property
    def rank(self) -> int:
        return {"L0": 0, "L1": 1, "L2": 2, "L3": 3}[self.value]

    @property
    def auto_allowed(self) -> bool:
        return self.rank <= 1

    @property
    def approval_required(self) -> bool:
        return self is RiskLevel.L2

    @property
    def blocked(self) -> bool:
        return self is RiskLevel.L3

    @classmethod
    def from_rank(cls, rank: int) -> "RiskLevel":
        return {0: cls.L0, 1: cls.L1, 2: cls.L2}.get(max(0, min(rank, 3)), cls.L3)

    @property
    def label(self) -> str:
        return {
            "L0": "只读",
            "L1": "低危可逆",
            "L2": "中危需审批",
            "L3": "高危拦截",
        }[self.value]


class ActionChannel(StrEnum):
    """执行通道：判断逻辑不感知该字段，只有执行层用它选 provider。"""

    K8S = "k8s"
    AGENT = "agent"
    SSH = "ssh"
    API = "api"


class DecisionKind(StrEnum):
    """处置决策的四种结局。"""

    AUTO = "auto"            # 直接自动执行（L0/L1 且护栏全过）
    APPROVAL = "approval"    # 挂起待审批（L2，或 L1 命中环境闸门）
    BLOCKED = "blocked"      # 策略层硬拒绝（L3 / 命中拦截清单）
    SUGGEST = "suggest"      # 仅建议，不产生处置单


class RemediationState(StrEnum):
    """处置单状态机；与告警状态机分离，避免语义过载。"""

    DRAFT = "draft"
    BLOCKED = "blocked"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    EXECUTING = "executing"
    VERIFYING = "verifying"
    ROLLING_BACK = "rolling_back"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    REJECTED = "rejected"

    @property
    def terminal(self) -> bool:
        return self in {
            RemediationState.SUCCEEDED,
            RemediationState.FAILED,
            RemediationState.REJECTED,
            RemediationState.BLOCKED,
        }


class ApprovalDecision(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"
    EXPIRE = "expire"


class AgentKind(StrEnum):
    METRIC = "metric"
    LOG = "log"
    TRACE = "trace"
    ROOT_CAUSE = "root_cause"


class DiagnosisStatus(StrEnum):
    OK = "ok"
    PARTIAL = "partial"
    FAILED = "failed"


class AlertStatus(StrEnum):
    """告警状态机：触发 → 通知 →（自愈中）→ 确认（处置中）→ 关闭。"""

    TRIGGERED = "triggered"
    NOTIFIED = "notified"
    AUTO_HEALING = "auto_healing"
    CONFIRMED = "confirmed"
    RESOLVED = "resolved"


class ExperienceStatus(StrEnum):
    DRAFT = "draft"
    CONFIRMED = "confirmed"
    ROLLED_BACK = "rolled_back"


class ChannelType(StrEnum):
    FEISHU = "feishu"
    DINGTALK = "dingtalk"
    EMAIL = "email"
    WEBHOOK = "webhook"
