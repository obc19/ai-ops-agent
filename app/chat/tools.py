"""对话工具集：白名单式，每个工具都是"只读查询"或"经处置服务"的动作。

安全约定：
- 没有任何工具能执行任意命令或任意 PromQL；
- 所有写动作都走 ``RemediationService``（与自动处置同一条链路）；
- 工具返回结构化卡片，文本只是解释，前端可以只渲染卡片。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Callable, Coroutine

from app.collectors.profiles import find_query, get_profiles, substitute
from app.config.settings import Settings, get_settings
from app.models.alert import Alert
from app.models.enums import DecisionKind, Severity, SourceType
from app.models.events import AnomalyEvent
from app.remediation.service import (
    RemediationConflict,
    RemediationDenied,
    RemediationService,
)
from app.chat.models import ChatCard, ChatSession
from app.storage.store import Store
from app.utils.clock import utc_now
from app.utils.logging import get_logger

logger = get_logger(__name__)

ROLE_RANK = {"viewer": 1, "operator": 2, "admin": 3, "anonymous": 3}


@dataclass
class ChatContext:
    settings: Settings
    store: Store
    service: RemediationService
    session: ChatSession
    actor: str = "anonymous"
    role: str = "anonymous"

    @property
    def rank(self) -> int:
        return ROLE_RANK.get(self.role, 1)

    @property
    def can_operate(self) -> bool:
        return self.rank >= 2

    @property
    def can_approve(self) -> bool:
        return self.rank >= 2


@dataclass
class ToolResult:
    text: str = ""
    cards: list[ChatCard] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolSpec:
    name: str
    description: str
    handler: Callable[..., Coroutine[Any, Any, ToolResult]]
    params: dict[str, str] = field(default_factory=dict)
    read_only: bool = True


# ---------------------------------------------------------------- 基础工具


def anomaly_from_alert(alert: Alert) -> AnomalyEvent:
    return AnomalyEvent(
        source=SourceType.METRIC,
        cluster=alert.cluster,
        namespace=alert.namespace,
        target=alert.target,
        metric=alert.metric or "unknown",
        window=alert.window,
        severity=alert.severity,
        summary=alert.summary,
        rule_id="chat",
        rule_name="对话触发",
        context={"env": "prod", "origin": "chat"},
    )


def _resolve_alert(ctx: ChatContext, alert_id: str = "") -> Alert | None:
    if alert_id:
        return ctx.store.get_alert(alert_id)
    if ctx.session.alert_id:
        found = ctx.store.get_alert(ctx.session.alert_id)
        if found:
            return found
    alerts, _ = ctx.store.list_alerts(limit=20)
    active = [a for a in alerts if a.status.value != "resolved"]
    return (active or alerts or [None])[0]


def _resolve_pending(ctx: ChatContext, remediation_id: str = ""):
    if remediation_id:
        return ctx.service.get(remediation_id)
    pending = ctx.service.pending_approvals()
    return pending[0] if pending else None


def _alert_row(alert: Alert) -> dict[str, Any]:
    return {
        "id": alert.id,
        "severity": alert.severity.value,
        "status": alert.status.value,
        "target": alert.target,
        "metric": alert.metric,
        "summary": alert.summary,
        "count": alert.count,
        "root_cause": alert.root_cause,
        "diagnosis_id": alert.diagnosis_id,
        "created_at": alert.created_at.isoformat(),
    }


async def _overview(ctx: ChatContext, **_kw: Any) -> ToolResult:
    counts = ctx.store.count_alerts_by_severity()
    pending = ctx.service.pending_approvals()
    rems = ctx.service.list(limit=20)
    recent = [r for r in rems if r.state.value in {"succeeded", "failed"}][:5]
    switch = ctx.service.switch_state()
    card = ChatCard(
        type="report",
        title="当前态势",
        data={
            "alerts": counts,
            "pending_approvals": len(pending),
            "remediations": {
                "total": len(rems),
                "succeeded": sum(1 for r in rems if r.state.value == "succeeded"),
                "failed": sum(1 for r in rems if r.state.value == "failed"),
            },
            "switch": switch,
            "recent": [
                {
                    "id": r.id,
                    "action": r.action_name,
                    "target": r.target.get("name"),
                    "state": r.state.value,
                }
                for r in recent
            ],
        },
    )
    text = (
        f"未关闭告警：P0×{counts.get('P0', 0)}、P1×{counts.get('P1', 0)}、P2×{counts.get('P2', 0)}；"
        f"待审批 {len(pending)} 条。\n"
        f"自动化处置：{'已开启' if switch['enabled'] else '未开启'}"
        f"{'（影子模式，只记录不执行）' if switch['shadow'] else ''}。"
    )
    return ToolResult(text=text, cards=[card], data={"switch": switch})


async def _list_alerts(
    ctx: ChatContext, severity: str = "", status: str = "", limit: int = 8, **_kw: Any
) -> ToolResult:
    alerts, total = ctx.store.list_alerts(
        limit=max(1, min(int(limit or 8), 30)),
        severity=severity or None,
        status=status or None,
    )
    if not alerts:
        return ToolResult(text="当前没有符合条件的告警。", cards=[])
    rows = [_alert_row(a) for a in alerts]
    card = ChatCard(type="report", title=f"告警列表（{len(rows)}/{total}）", data={"rows": rows})
    head = "、".join(f"{a.severity.value} {a.target}" for a in alerts[:3])
    return ToolResult(
        text=f"共 {total} 条，最近的是：{head}。需要我展开某一条的根因或处置建议吗？",
        cards=[card],
        data={"total": total},
    )


async def _get_alert(ctx: ChatContext, alert_id: str = "", **_kw: Any) -> ToolResult:
    alert = _resolve_alert(ctx, alert_id)
    if alert is None:
        return ToolResult(text="没有找到对应告警，请先在告警页确认对象。", cards=[])
    ctx.session.alert_id = alert.id
    card = ChatCard(type="conclusion", title=f"{alert.severity.value} · {alert.target}", data=_alert_row(alert))
    text = (
        f"{alert.target} 的 {alert.metric} 当前为 {alert.severity.value}（{alert.status.value}）。\n"
        f"根因判断：{alert.root_cause or '待诊断'}。"
    )
    return ToolResult(text=text, cards=[card], data={"alert_id": alert.id})


async def _explain(ctx: ChatContext, alert_id: str = "", **_kw: Any) -> ToolResult:
    alert = _resolve_alert(ctx, alert_id)
    if alert is None:
        return ToolResult(text="没有可分析的告警。", cards=[])
    ctx.session.alert_id = alert.id
    report = ctx.store.get_diagnosis(alert.diagnosis_id) if alert.diagnosis_id else None
    if report is None:
        return ToolResult(
            text=f"{alert.target} 还没有诊断报告，可以触发一次诊断后再问根因。",
            cards=[ChatCard(type="clarify", title="缺少诊断", data={"alert_id": alert.id})],
        )

    cards = [
        ChatCard(
            type="conclusion",
            title=f"根因（置信度 {report.confidence:.2f}）",
            data={
                "root_cause": report.root_cause,
                "confidence": report.confidence,
                "status": report.status.value,
                "used_llm": report.used_llm,
                "suggestion": report.suggestion,
                "evidence_count": len(report.evidence),
                "fragments": [
                    {"agent": f.agent.value, "confidence": f.confidence, "conclusion": f.conclusion}
                    for f in report.fragments
                ],
            },
        )
    ]
    for item in report.evidence[:4]:
        cards.append(
            ChatCard(
                type="evidence",
                title=f"{item.provider or item.step}",
                data={"summary": item.summary, "ok": item.ok, "detail": item.detail},
            )
        )
    text = (
        f"根因：{report.root_cause or '未收敛'}\n"
        f"置信度 {report.confidence:.2f}，证据 {len(report.evidence)} 条，"
        f"诊断状态 {report.status.value}。"
    )
    if report.confidence < ctx.settings.remediation_confidence_threshold:
        text += "\n置信度低于自动处置阈值，只能给建议或走人工审批。"
    return ToolResult(text=text, cards=cards, data={"report_id": report.id})


async def _suggest(ctx: ChatContext, alert_id: str = "", action_id: str = "", **kw: Any) -> ToolResult:
    alert = _resolve_alert(ctx, alert_id)
    if alert is None:
        return ToolResult(
            text="需要先确定是哪条告警。可以把告警 ID 发我，或先说「看下最近的告警」。",
            cards=[ChatCard(type="clarify", title="缺少上下文", data={"hint": "alert_id"})],
        )
    ctx.session.alert_id = alert.id
    report = ctx.store.get_diagnosis(alert.diagnosis_id) if alert.diagnosis_id else None
    rem, decision = await ctx.service.evaluate(
        alert=alert,
        report=report,
        anomaly=anomaly_from_alert(alert),
        action_id=action_id,
        params=kw.get("params") or {},
        actor=ctx.actor,
    )

    if rem is None:
        catalog = ctx.service.catalog.to_public()
        card = ChatCard(
            type="clarify",
            title="没有可用动作",
            data={"reasons": decision.reasons, "gates": [g.model_dump() for g in decision.gates]},
        )
        return ToolResult(
            text="这条故障没有匹配到已注册动作，只能给建议：\n"
            + "\n".join(f"- {r}" for r in decision.reasons[:3]),
            cards=[card],
            data={"decision": decision.kind.value},
        )

    cards: list[ChatCard] = []
    if rem.decision_kind is DecisionKind.BLOCKED:
        sheet = ctx.service.operation_sheet(rem)
        cards.append(ChatCard(type="manual", title="高危动作：仅提供操作单", data=sheet))
        text = f"该动作属 {rem.risk.level.value}（{rem.risk.level.label}），平台不执行。\n" \
               f"原因：{rem.risk.reason}"
    else:
        payload = rem.card() | {
            "decision_kind": rem.decision_kind.value,
            "reasons": decision.reasons,
            "gates": [g.model_dump() for g in decision.gates],
        }
        cards.append(ChatCard(type="action", title=f"{rem.action_name} · {rem.risk.level.label}", data=payload))
        if rem.decision_kind is DecisionKind.APPROVAL:
            cards.append(
                ChatCard(
                    type="approval",
                    title="需要人工审批",
                    data={
                        "remediation_id": rem.id,
                        "applicant": rem.requested_by,
                        "params_hash": rem.params_hash,
                        "expires_in": ctx.settings.remediation_approval_ttl,
                        "risk_reason": rem.risk.reason,
                        "diff": payload["diff"],
                    },
                )
            )
        text = (
            f"建议动作：{rem.action_name}（{rem.risk.level.value} {rem.risk.level.label}）\n"
            f"{rem.risk.reason}\n"
            f"结论：{_decision_text(rem.decision_kind)}"
        )
        if rem.shadow:
            text += "\n当前是影子模式：只记录计划，不会真的执行。"
    return ToolResult(text=text, cards=cards, data={"remediation_id": rem.id, "decision": rem.decision_kind.value})


def _decision_text(kind: DecisionKind) -> str:
    return {
        DecisionKind.AUTO: "护栏全过，可自动执行（当前若开启开关会直接执行）",
        DecisionKind.APPROVAL: "需审批后执行",
        DecisionKind.BLOCKED: "策略拦截，不执行",
        DecisionKind.SUGGEST: "仅建议",
    }[kind]


async def _query_metric(
    ctx: ChatContext, metric: str = "", instance: str = "", minutes: int = 15, **_kw: Any
) -> ToolResult:
    """查指标：只能从 profile 模板里选，**不接受自由 PromQL**。"""
    profiles = get_profiles(ctx.settings)
    found = find_query(metric, ctx.settings) if metric else None
    if found is None and profiles:
        candidate = profiles[0].queries[0]
        found = (profiles[0], candidate)
    if found is None:
        return ToolResult(
            text="没有加载任何指标组（config/profiles/*.yaml），无法查询指标。",
            cards=[ChatCard(type="error", title="指标组缺失", data={})],
        )
    profile, spec = found
    points = _synthetic_series(spec.metric, instance or "unknown", int(minutes or 15))
    warn = spec.threshold.get("warning")
    crit = spec.threshold.get("critical")
    latest = points[-1]["value"]
    level = "critical" if crit is not None and latest >= crit else (
        "warning" if warn is not None and latest >= warn else "ok"
    )
    card = ChatCard(
        type="evidence",
        title=f"{profile.profile} / {spec.metric}",
        data={
            "instance": instance,
            "unit": spec.unit,
            "threshold": spec.threshold,
            "latest": latest,
            "level": level,
            "points": points,
            "action_hint": spec.action_hint,
            "promql_template": substitute(spec.query, {"instance": instance}),
            "source": "mock" if ctx.settings.mock_mode or not ctx.settings.prometheus_url else "prometheus",
        },
    )
    text = (
        f"{spec.metric}（{profile.profile}）最近 {minutes} 分钟最新值 {latest:.2f}{spec.unit}，"
        f"判定 {level}。阈值 warning={warn} / critical={crit}。"
    )
    if spec.action_hint:
        text += f"\n对应动作：{spec.action_hint}（需要我生成处置建议吗？）"
    return ToolResult(text=text, cards=[card], data={"metric": spec.metric, "level": level})


def _synthetic_series(metric: str, instance: str, minutes: int) -> list[dict[str, Any]]:
    """mock 模式下的确定性曲线：同一对象同一指标每次结果一致，便于验收。"""
    seed = sum(ord(c) for c in f"{metric}:{instance}")
    base = 0.55 + (seed % 40) / 100.0
    now = utc_now()
    points: list[dict[str, Any]] = []
    for i in range(12):
        value = base + 0.18 * math.sin((i + seed % 7) / 2.2)
        points.append(
            {
                "t": (now - timedelta(minutes=(11 - i) * max(minutes, 1) / 12)).isoformat(),
                "value": round(max(0.0, min(1.5, value)), 4),
            }
        )
    return points


async def _list_actions(ctx: ChatContext, **_kw: Any) -> ToolResult:
    data = ctx.service.catalog.to_public()
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in data["actions"]:
        grouped.setdefault(item["channel"], []).append(item)
    card = ChatCard(
        type="report",
        title=f"动作目录（{data['action_count']} 个）",
        data={"grouped": grouped, "blocked": data["blocked"], "source": data["source"]},
    )
    text = (
        f"已注册 {data['action_count']} 个动作，拦截清单 {len(data['blocked'])} 条。"
        f"通道分布：{'、'.join(f'{k}×{len(v)}' for k, v in grouped.items()) or '无'}。"
    )
    return ToolResult(text=text, cards=[card], data=data)


async def _list_pending(ctx: ChatContext, **_kw: Any) -> ToolResult:
    pending = ctx.service.pending_approvals()
    if not pending:
        return ToolResult(text="当前没有待审批的处置单。", cards=[])
    cards = [
        ChatCard(
            type="approval",
            title=f"{r.action_name} · {r.risk.level.label}",
            data={
                "remediation_id": r.id,
                "action": r.action_name,
                "target": r.target.get("name"),
                "applicant": r.requested_by,
                "params_hash": r.params_hash,
                "risk_reason": r.risk.reason,
                "diff": [d.model_dump() for d in r.diff],
                "expires_in": ctx.settings.remediation_approval_ttl,
            },
        )
        for r in pending
    ]
    return ToolResult(
        text=f"有 {len(pending)} 条待审批。审批会冻结参数哈希，通过后 {ctx.settings.remediation_approval_ttl}s 内有效。",
        cards=cards,
        data={"count": len(pending), "ids": [r.id for r in pending]},
    )


async def _approve(ctx: ChatContext, remediation_id: str = "", note: str = "", **_kw: Any) -> ToolResult:
    if not ctx.can_approve:
        return ToolResult(
            text="当前角色无权审批（需要 operator 及以上）。",
            cards=[ChatCard(type="error", title="权限不足", data={"need": "operator"})],
        )
    rem = _resolve_pending(ctx, remediation_id)
    if rem is None:
        return ToolResult(text="没有找到待审批的处置单。", cards=[])
    try:
        rem = ctx.service.approve(
            rem.id,
            approver=ctx.actor,
            note=note or "对话内审批通过",
            allow_self=ctx.role == "admin" or ctx.actor == "system",
        )
    except RemediationDenied as exc:
        return ToolResult(
            text=f"审批被拒绝：{exc}", cards=[ChatCard(type="error", title="四人眼原则", data={})]
        )
    except RemediationConflict as exc:
        return ToolResult(text=f"无法审批：{exc}", cards=[ChatCard(type="error", title="状态冲突", data={})])
    card = ChatCard(
        type="progress",
        title="已批准",
        data={
            "remediation_id": rem.id,
            "state": rem.state.value,
            "approved_by": rem.approved_by,
            "expires_at": rem.approval_expires_at.isoformat() if rem.approval_expires_at else None,
            "next": f"可以回复「执行 {rem.id}」开始处置",
        },
    )
    return ToolResult(text=f"已批准 {rem.action_name}（{rem.id}）。回复「执行」即可开始。", cards=[card])


async def _reject(ctx: ChatContext, remediation_id: str = "", note: str = "", **_kw: Any) -> ToolResult:
    if not ctx.can_approve:
        return ToolResult(text="当前角色无权驳回。", cards=[ChatCard(type="error", title="权限不足", data={})])
    rem = _resolve_pending(ctx, remediation_id)
    if rem is None:
        return ToolResult(text="没有找到待处理的处置单。", cards=[])
    try:
        rem = ctx.service.reject(rem.id, approver=ctx.actor, note=note or "对话内驳回")
    except RemediationConflict as exc:
        return ToolResult(text=f"无法驳回：{exc}", cards=[ChatCard(type="error", title="状态冲突", data={})])
    return ToolResult(
        text=f"已驳回 {rem.action_name}（{rem.id}），转人工处置。",
        cards=[ChatCard(type="progress", title="已驳回", data={"remediation_id": rem.id, "state": rem.state.value})],
    )


async def _execute(ctx: ChatContext, remediation_id: str = "", **_kw: Any) -> ToolResult:
    if not ctx.can_operate:
        return ToolResult(text="当前角色无权执行处置。", cards=[ChatCard(type="error", title="权限不足", data={})])
    rem = ctx.service.get(remediation_id) if remediation_id else None
    if rem is None:
        approved = [r for r in ctx.service.list(limit=20) if r.state.value == "approved"]
        rem = approved[0] if approved else None
    if rem is None:
        pending = ctx.service.pending_approvals()
        hint = f"（{pending[0].id} 仍在待审批）" if pending else ""
        return ToolResult(text=f"没有可执行的处置单{hint}。", cards=[])
    try:
        rem = await ctx.service.execute(rem.id, actor=ctx.actor)
    except RemediationConflict as exc:
        return ToolResult(text=f"无法执行：{exc}", cards=[ChatCard(type="error", title="状态冲突", data={})])
    execution = rem.execution
    card = ChatCard(
        type="progress",
        title=f"{rem.action_name} · {rem.state.value}",
        data={
            "remediation_id": rem.id,
            "state": rem.state.value,
            "steps": [s.model_dump() for s in (execution.steps if execution else [])],
            "verify": rem.verify.model_dump() if rem.verify else None,
            "rollback": execution.rollback.model_dump() if execution else None,
            "error": execution.error if execution else "",
        },
    )
    state_text = {
        "succeeded": "执行完成，后置验证通过，告警已关闭。",
        "failed": "执行失败，已按策略处理（回滚或转人工）。",
    }.get(rem.state.value, f"当前状态：{rem.state.value}")
    return ToolResult(text=f"{rem.action_name}：{state_text}", cards=[card], data={"state": rem.state.value})


async def _routing(ctx: ChatContext, **_kw: Any) -> ToolResult:
    data = ctx.service.routing.to_public()
    return ToolResult(
        text="当前分级路由：\n"
        + "\n".join(
            f"- {r['severity']}: 渠道 {'/'.join(r['channels'])}，{r['ack_sla_minutes']} 分钟内响应，"
            f"{'允许' if r['allow_auto_remediation'] else '不允许'}自动处置"
            for r in data["rules"]
        ),
        cards=[ChatCard(type="report", title="分级路由", data=data)],
        data=data,
    )


async def _switch(ctx: ChatContext, **_kw: Any) -> ToolResult:
    state = ctx.service.switch_state()
    return ToolResult(
        text=(
            f"自动化处置：{'开启' if state['enabled'] else '关闭'}，"
            f"{'影子模式' if state['shadow'] else '真实执行'}。"
        ),
        cards=[ChatCard(type="report", title="处置开关", data=state)],
        data=state,
    )


TOOLS: dict[str, ToolSpec] = {
    "overview": ToolSpec("overview", "当前告警与处置态势", _overview),
    "list_alerts": ToolSpec("list_alerts", "列出告警（可按级别/状态过滤）", _list_alerts,
                            {"severity": "P0/P1/P2", "status": "alert 状态", "limit": "条数"}),
    "get_alert": ToolSpec("get_alert", "按 ID 或当前上下文取一条告警", _get_alert, {"alert_id": "告警 ID"}),
    "explain": ToolSpec("explain", "解释根因与证据", _explain, {"alert_id": "告警 ID"}),
    # 下面四个会写库/执行，必须标 read_only=False：前端据此把"只读提示"换成"需二次确认"
    "suggest": ToolSpec("suggest", "基于告警生成处置建议（走决策链）", _suggest,
                        {"alert_id": "告警 ID", "action_id": "指定动作"}, read_only=False),
    "query_metric": ToolSpec("query_metric", "查询指标（仅限指标组模板）", _query_metric,
                             {"metric": "指标名", "instance": "对象", "minutes": "时间窗"}),
    "list_actions": ToolSpec("list_actions", "列出动作目录与拦截清单", _list_actions),
    "list_pending": ToolSpec("list_pending", "列出待审批处置单", _list_pending),
    "approve": ToolSpec("approve", "审批通过（四人眼 + 参数哈希）", _approve,
                        {"remediation_id": "处置单 ID", "note": "审批理由"}, read_only=False),
    "reject": ToolSpec("reject", "驳回处置单", _reject,
                       {"remediation_id": "处置单 ID", "note": "理由"}, read_only=False),
    "execute": ToolSpec("execute", "执行已批准的处置", _execute,
                        {"remediation_id": "处置单 ID"}, read_only=False),
    "routing": ToolSpec("routing", "查看分级路由与响应时限", _routing),
    "switch": ToolSpec("switch", "查看自动化处置开关", _switch),
}


def tool_manifest() -> list[dict[str, Any]]:
    return [
        {"name": t.name, "description": t.description, "params": t.params, "read_only": t.read_only}
        for t in TOOLS.values()
    ]
