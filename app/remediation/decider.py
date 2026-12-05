"""处置决策（P 层）：五道闸门短路，输出唯一结论。

闸门顺序即优先级（**先问"该不该动"，再问"AI 有多确信"**）：
    环境与策略 → 动作准入 → 可逆性 → 置信度 → 护栏

为什么顺序不能换：把置信度放前面，等于允许"模型很确信"去覆盖"策略不允许"，
这是绝大多数自动化运维产品出事故的写法。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.alerting.routing import RoutingTable
from app.config.settings import Settings
from app.models.diagnosis import DiagnosisReport
from app.models.enums import DecisionKind, RiskLevel, Severity
from app.models.events import AnomalyEvent
from app.models.remediation import ActionSpec, Decision, GateResult, RiskAssessment
from app.remediation.catalog import ActionCatalog
from app.remediation.guards import GuardContext, run_guards, worst_effect
from app.utils.logging import get_logger

logger = get_logger(__name__)

GATES = ("环境与策略", "动作准入", "可逆性", "置信度", "护栏")


@dataclass
class DecisionInput:
    settings: Settings
    catalog: ActionCatalog
    routing: RoutingTable | None = None
    anomaly: AnomalyEvent | None = None
    report: DiagnosisReport | None = None
    severity: Severity = Severity.P1
    action: ActionSpec | None = None
    params: dict[str, Any] = field(default_factory=dict)
    target: dict[str, Any] = field(default_factory=dict)
    env: str = "prod"
    instances: int = 1
    freeze_window: str = ""
    recent_same_target: int = 0
    inflight: int = 0
    duplicate_of: str = ""
    diff: list | None = None
    provider_available: bool = True
    provider_detail: str = ""
    provider_dual_sign: bool = False
    kill_switch_open: bool = True
    #: 主机纳管策略（hosts.yaml）：未登记 / suggest_only / actions_allow
    host_policy: dict[str, Any] | None = None


def decide(inp: DecisionInput) -> Decision:
    gates: list[GateResult] = []
    reasons: list[str] = []
    risk = (
        inp.catalog.assess(
            inp.action, env=inp.env, target=_target_name(inp.target), instances=inp.instances
        )
        if inp.action
        else RiskAssessment()
    )

    # ---- 闸门 1：环境与策略 ----
    policy_gate, policy_effect = _gate_env(inp)
    gates.append(policy_gate)
    if policy_effect:
        reasons.append(policy_gate.detail)
    if policy_effect == "blocked":
        return _finish(DecisionKind.BLOCKED, inp, risk, gates, reasons, policy_gate.detail)
    if policy_effect == "suggest":
        # 策略说不许自动处置，就必须在这里短路：后面哪怕置信度 0.99、
        # 风险 L1、13 条护栏全过，都不能翻案。
        return _finish(DecisionKind.SUGGEST, inp, risk, gates, reasons, policy_gate.detail)

    # ---- 闸门 2：动作准入 ----
    action_gate, action_blocked = _gate_action(inp)
    gates.append(action_gate)
    if action_blocked:
        reasons.append(action_gate.detail)
        return _finish(DecisionKind.BLOCKED, inp, risk, gates, reasons, action_gate.detail)

    # ---- 闸门 3：可逆性 ----
    undo_gate, undo_effect = _gate_reversibility(inp, risk)
    gates.append(undo_gate)
    if undo_effect == "blocked":
        reasons.append(undo_gate.detail)
        return _finish(DecisionKind.BLOCKED, inp, risk, gates, reasons, undo_gate.detail)
    if undo_effect == "approval":
        reasons.append(undo_gate.detail)

    # ---- 闸门 4：置信度 ----
    conf_gate, conf_effect = _gate_confidence(inp)
    gates.append(conf_gate)
    if conf_effect == "suggest":
        reasons.append(conf_gate.detail)
        return _finish(DecisionKind.SUGGEST, inp, risk, gates, reasons, conf_gate.detail)

    # ---- 闸门 5：护栏 ----
    guard_ctx = GuardContext(
        settings=inp.settings,
        catalog=inp.catalog,
        action=inp.action,
        params=inp.params,
        target=inp.target,
        report=inp.report,
        anomaly=inp.anomaly,
        severity=inp.severity,
        env=inp.env,
        instances=inp.instances,
        recent_same_target=inp.recent_same_target,
        inflight=inp.inflight,
        duplicate_of=inp.duplicate_of,
        diff=inp.diff,
        provider_available=inp.provider_available,
        provider_detail=inp.provider_detail,
        provider_dual_sign=inp.provider_dual_sign,
        freeze_window=inp.freeze_window,
        kill_switch_open=inp.kill_switch_open,
    )
    guard_results = run_guards(guard_ctx)
    failed = [g for g in guard_results if not g.ok]
    effect = worst_effect(guard_results)
    gates.append(
        GateResult(
            gate="护栏",
            passed=not failed,
            detail="；".join(f"{g.name}：{g.detail}" for g in failed) if failed else "13 条护栏全部通过",
            effect=effect,
        )
    )
    reasons.extend(f"{g.name}：{g.detail}" for g in failed)

    if effect == "blocked":
        return _finish(DecisionKind.BLOCKED, inp, risk, gates, reasons, "护栏拒绝")
    if effect == "suggest":
        return _finish(DecisionKind.SUGGEST, inp, risk, gates, reasons, "护栏要求仅建议")
    if effect == "approval" or policy_effect == "approval" or undo_effect == "approval":
        return _finish(DecisionKind.APPROVAL, inp, risk, gates, reasons, "需人工审批")

    # 全部放行后，再按风险级定性（L2 仍需审批、L3 永不放行）
    if risk.level.blocked:
        return _finish(
            DecisionKind.BLOCKED, inp, risk, gates, reasons, f"风险级 {risk.level.value} 永久拦截"
        )
    if risk.level is RiskLevel.L2:
        return _finish(DecisionKind.APPROVAL, inp, risk, gates, reasons, "风险级 L2，需审批")
    if not risk.level.auto_allowed:
        return _finish(DecisionKind.SUGGEST, inp, risk, gates, reasons, "风险级不允许自动执行")

    return _finish(DecisionKind.AUTO, inp, risk, gates, reasons, "护栏全过，可自动执行")


def _finish(
    kind: DecisionKind,
    inp: DecisionInput,
    risk: RiskAssessment,
    gates: list[GateResult],
    reasons: list[str],
    blocked_by: str,
) -> Decision:
    decision = Decision(
        kind=kind,
        action_id=inp.action.id if inp.action else "",
        risk=risk,
        reasons=reasons,
        gates=gates,
        blocked_by=blocked_by if kind in {DecisionKind.BLOCKED, DecisionKind.SUGGEST} else "",
    )
    logger.info(
        "处置决策：%s → %s（%s）｜%s",
        inp.action.id if inp.action else "-",
        kind.value,
        risk.level.value,
        blocked_by,
    )
    return decision


def _gate_env(inp: DecisionInput) -> tuple[GateResult, str]:
    """环境闸门：主机纳管策略 → 级别策略 → 冻结期。

    主机策略排在最前：一台机器是否被纳管、是否只读，优先于"这条告警是什么级别"。
    """
    host = inp.host_policy or {}
    if host.get("enforced"):
        instance = host.get("instance") or "未知主机"
        if not host.get("found"):
            return (
                GateResult(
                    gate="环境与策略",
                    passed=False,
                    detail=f"{instance} 未在纳管清单 hosts.yaml 中登记，不允许自动处置",
                    effect="suggest",
                ),
                "suggest",
            )
        if host.get("action_mode") == "suggest_only":
            return (
                GateResult(
                    gate="环境与策略",
                    passed=False,
                    detail=f"{instance} 在清单中标记为 suggest_only（只给建议），不执行任何动作",
                    effect="suggest",
                ),
                "suggest",
            )
        allow = host.get("actions_allow") or []
        if allow and inp.action and host.get("action_listed") is False:
            return (
                GateResult(
                    gate="环境与策略",
                    passed=False,
                    detail=f"动作 {inp.action.id} 不在 {instance} 的 actions_allow 内",
                    effect="blocked",
                ),
                "blocked",
            )
    if inp.routing and not inp.routing.allows_auto(inp.severity):
        return (
            GateResult(
                gate="环境与策略",
                passed=False,
                detail=f"{inp.severity.value} 在该环境只允许建议，不允许自动处置",
                effect="suggest",
            ),
            "suggest",
        )
    if inp.settings.freeze_windows and inp.freeze_window:
        return (
            GateResult(
                gate="环境与策略",
                passed=True,
                detail=f"处于冻结期（{inp.freeze_window}），自动执行降级为审批",
                effect="approval",
            ),
            "approval",
        )
    return (
        GateResult(gate="环境与策略", passed=True, detail=f"环境 {inp.env}，未处于冻结期"),
        "",
    )


def _gate_action(inp: DecisionInput) -> tuple[GateResult, bool]:
    if inp.action is None:
        return (
            GateResult(
                gate="动作准入",
                passed=False,
                detail="未匹配到任何已注册动作，只能给建议",
                effect="blocked",
            ),
            True,
        )
    blocked_by = inp.catalog.is_blocked(inp.action.id)
    if blocked_by:
        return (
            GateResult(
                gate="动作准入",
                passed=False,
                detail=f"动作 {inp.action.id} 命中拦截规则 `{blocked_by}`，不进入审批也不执行",
                effect="blocked",
            ),
            True,
        )
    return (
        GateResult(
            gate="动作准入", passed=True, detail=f"动作 {inp.action.id} 在目录内且未被拦截"
        ),
        False,
    )


def _gate_reversibility(inp: DecisionInput, risk: RiskAssessment) -> tuple[GateResult, str]:
    action = inp.action
    if action is None:
        return GateResult(gate="可逆性", passed=False, detail="无动作"), "blocked"
    if not action.reversible:
        effect = "blocked" if action.intrinsic_risk >= 3 else "approval"
        return (
            GateResult(
                gate="可逆性",
                passed=False,
                detail="动作声明为不可逆，按策略不放行",
                effect=effect,
            ),
            effect,
        )
    if not action.undo:
        return (
            GateResult(
                gate="可逆性",
                passed=False,
                detail="动作未声明 undo，无法保证回滚，降级为审批",
                effect="approval",
            ),
            "approval",
        )
    return (
        GateResult(gate="可逆性", passed=True, detail=f"可通过 {action.undo} 回滚"),
        "",
    )


def _gate_confidence(inp: DecisionInput) -> tuple[GateResult, str]:
    report = inp.report
    threshold = inp.settings.remediation_confidence_threshold
    if report is None:
        return (
            GateResult(
                gate="置信度", passed=False, detail="没有诊断报告，不得自动处置", effect="suggest"
            ),
            "suggest",
        )
    if report.status.value != "ok":
        return (
            GateResult(
                gate="置信度",
                passed=False,
                detail=f"诊断状态为 {report.status.value}（降级），只给建议",
                effect="suggest",
            ),
            "suggest",
        )
    if report.confidence < threshold:
        return (
            GateResult(
                gate="置信度",
                passed=False,
                detail=f"置信度 {report.confidence:.2f} 低于阈值 {threshold:.2f}，只给建议",
                effect="suggest",
            ),
            "suggest",
        )
    if (report.correlation or {}).get("unconverged"):
        return (
            GateResult(
                gate="置信度",
                passed=False,
                detail="多条异常未收敛到唯一根因，禁止自动处置",
                effect="suggest",
            ),
            "suggest",
        )
    return (
        GateResult(
            gate="置信度",
            passed=True,
            detail=f"置信度 {report.confidence:.2f} ≥ 阈值 {threshold:.2f}，根因唯一",
        ),
        "",
    )


def _target_name(target: dict[str, Any]) -> str:
    return str(target.get("name") or target.get("instance") or target.get("pod") or "")
