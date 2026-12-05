"""处置接口：提议、审批、执行、操作单，以及动作目录与分级路由的只读视图。

写操作全部走 ``RemediationService``，与自动处置同一条链路；
审批在服务层做「四人眼 + 参数哈希 + 过期拒绝」，接口层只负责把冲突翻译成 4xx。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.api.deps import Role, current_role, require_admin, require_auth, require_operator
from app.models.events import AnomalyEvent, TimeWindow
from app.remediation.service import (
    RemediationConflict,
    RemediationDenied,
    get_remediation_service,
)
from app.utils.clock import utc_now

router = APIRouter(prefix="/remediation", tags=["remediation"])


class ProposeRequest(BaseModel):
    alert_id: str = ""
    action_id: str = Field(default="", description="留空则按异常自动匹配")
    params: dict[str, Any] = Field(default_factory=dict)
    target: str = Field(default="", description="无告警时手工指定对象")
    metric: str = "manual"
    execute: bool = Field(default=False, description="决策为 auto 且开关打开时立即执行")


class ApproveRequest(BaseModel):
    approver: str = Field(default="", description="审批人名称（留空用当前角色）")
    note: str = ""


class RejectRequest(BaseModel):
    approver: str = ""
    note: str = ""


class SwitchRequest(BaseModel):
    enabled: bool | None = None
    shadow: bool | None = None


@router.get("", summary="处置单列表")
async def list_remediations(
    state: str = Query(default="", description="按状态过滤"),
    limit: int = Query(default=50, ge=1, le=200),
    alert_id: str = Query(default=""),
    _: str = Depends(require_auth),
) -> dict:
    service = get_remediation_service()
    items = service.list(state=state or None, limit=limit, alert_id=alert_id or None)
    return {
        "count": len(items),
        "items": [r.card() for r in items],
        "switch": service.switch_state(),
    }


@router.get("/pending", summary="待审批列表")
async def pending(_: str = Depends(require_auth)) -> dict:
    items = get_remediation_service().pending_approvals()
    return {"count": len(items), "items": [r.card() for r in items]}


@router.get("/actions", summary="动作目录（含拦截清单）")
async def actions(_: str = Depends(require_auth)) -> dict:
    return get_remediation_service().catalog.to_public()


@router.get("/routing", summary="分级路由与响应时限")
async def routing(_: str = Depends(require_auth)) -> dict:
    return get_remediation_service().routing.to_public()


@router.get("/switch", summary="处置开关状态")
async def switch_state(_: str = Depends(require_auth)) -> dict:
    return get_remediation_service().switch_state()


@router.put("/switch", summary="运行时熔断开关（admin）")
async def set_switch(payload: SwitchRequest, actor: str = Depends(require_admin)) -> dict:
    return get_remediation_service().set_switch(payload.enabled, payload.shadow, actor=actor)


@router.post("", summary="生成处置单（走五道闸门）")
async def propose(payload: ProposeRequest, actor: str = Depends(require_operator)) -> dict:
    service = get_remediation_service()
    store = service.db

    alert = store.get_alert(payload.alert_id) if payload.alert_id else None
    if alert is None and not payload.target:
        raise HTTPException(status_code=400, detail="需要 alert_id 或 target 之一")

    if alert is not None:
        anomaly = AnomalyEvent(
            source="metric",
            cluster=alert.cluster,
            namespace=alert.namespace,
            target=alert.target,
            metric=alert.metric or payload.metric,
            window=alert.window,
            severity=alert.severity,
            summary=alert.summary,
            rule_id="manual",
        )
        report = store.get_diagnosis(alert.diagnosis_id) if alert.diagnosis_id else None
    else:
        now = utc_now()
        anomaly = AnomalyEvent(
            source="metric",
            target=payload.target,
            metric=payload.metric,
            window=TimeWindow(start=now, end=now),
            summary=f"{payload.target} 手工发起处置",
            rule_id="manual",
        )
        report = None

    rem, decision = await service.evaluate(
        alert=alert,
        report=report,
        anomaly=anomaly,
        action_id=payload.action_id,
        params=payload.params,
        actor=actor,
    )
    result: dict[str, Any] = {
        "decision": decision.kind.value,
        "risk": {
            "level": decision.risk.level.value,
            "label": decision.risk.level.label,
            "reason": decision.risk.reason,
        },
        "gates": [g.model_dump() for g in decision.gates],
        "reasons": decision.reasons,
        "remediation": rem.card() if rem else None,
    }

    if rem is not None and payload.execute and decision.kind.value == "auto":
        try:
            rem = await service.execute(rem.id, actor=actor)
            result["remediation"] = rem.card()
            result["executed"] = rem.state.value
        except RemediationConflict as exc:
            result["execute_error"] = str(exc)
    return result


@router.get("/{remediation_id}", summary="处置单详情")
async def detail(remediation_id: str, _: str = Depends(require_auth)) -> dict:
    try:
        return get_remediation_service().get(remediation_id).public()
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="处置单不存在") from exc


@router.get("/{remediation_id}/sheet", summary="操作单（L3 / 通道不可用时的人工步骤）")
async def sheet(remediation_id: str, _: str = Depends(require_auth)) -> dict:
    try:
        rem = get_remediation_service().get(remediation_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="处置单不存在") from exc
    return get_remediation_service().operation_sheet(rem)


@router.post("/{remediation_id}/approve", summary="审批通过")
async def approve(
    remediation_id: str,
    payload: ApproveRequest,
    actor: str = Depends(require_operator),
    role: Role = Depends(current_role),
) -> dict:
    # 审批人只能取自令牌身份：请求体里的 approver 仅在「未启用鉴权的本地体验模式」下作为代填。
    # 否则任何持 operator 令牌的人都能把审批人写成别人的名字，四人眼与审计追溯同时失效。
    approver = actor if actor != "anonymous" else (payload.approver or actor)
    try:
        rem = get_remediation_service().approve(
            remediation_id, approver=approver, note=payload.note, allow_self=role is Role.ADMIN
        )
    except RemediationDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except RemediationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="处置单不存在") from exc
    return {"ok": True, "remediation": rem.public()}


@router.post("/{remediation_id}/reject", summary="驳回")
async def reject(
    remediation_id: str,
    payload: RejectRequest,
    actor: str = Depends(require_operator),
) -> dict:
    audit_approver = actor if actor != "anonymous" else (payload.approver or actor)
    try:
        rem = get_remediation_service().reject(
            remediation_id, approver=audit_approver, note=payload.note
        )
    except RemediationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="处置单不存在") from exc
    return {"ok": True, "remediation": rem.public()}


@router.post("/{remediation_id}/execute", summary="执行已批准的处置")
async def execute(remediation_id: str, actor: str = Depends(require_operator)) -> dict:
    try:
        rem = await get_remediation_service().execute(remediation_id, actor=actor)
    except RemediationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="处置单不存在") from exc
    return {"ok": True, "remediation": rem.public()}
