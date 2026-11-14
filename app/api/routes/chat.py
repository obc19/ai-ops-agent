"""对话式运维接口：会话、消息回放、SSE 流式对话、工具清单。"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.api.deps import Role, current_role, require_auth
from app.chat import get_chat_service, tool_manifest
from app.config.settings import get_settings

router = APIRouter(prefix="/chat", tags=["chat"])


def _json_default(value: Any) -> Any:
    """卡片里可能带 datetime（验证时间、审批有效期），SSE 必须能编码。

    不做这一步的话，一个带时间戳的卡片就会让整条流抛 TypeError 中断，
    前端表现为"说到一半没动静了"，且没有任何错误可看。
    """
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    return str(value)


class SessionCreate(BaseModel):
    alert_id: str = Field(default="", description="绑定一条告警作为上下文锚点")
    title: str = ""


class MessageIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


@router.get("/tools", summary="对话可用工具清单（白名单）")
async def tools(_: str = Depends(require_auth)) -> dict:
    return {"count": len(tool_manifest()), "tools": tool_manifest()}


@router.post("/sessions", summary="创建会话")
async def create_session(
    payload: SessionCreate, actor: str = Depends(require_auth)
) -> dict:
    if not get_settings().chat_enabled:
        raise HTTPException(status_code=503, detail="对话功能未启用（CHAT_ENABLED=false）")
    session = get_chat_service().create_session(
        actor=actor, alert_id=payload.alert_id, title=payload.title
    )
    return session.public()


@router.get("/sessions", summary="会话列表")
async def list_sessions(
    limit: int = Query(default=30, ge=1, le=100), _: str = Depends(require_auth)
) -> dict:
    items = get_chat_service().list_sessions(limit)
    return {"count": len(items), "items": [s.public() for s in items]}


@router.get("/sessions/{session_id}", summary="会话详情")
async def get_session(session_id: str, _: str = Depends(require_auth)) -> dict:
    try:
        return get_chat_service().get_session(session_id).public()
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="会话不存在") from exc


@router.get("/sessions/{session_id}/messages", summary="历史消息（可回放）")
async def list_messages(
    session_id: str,
    limit: int = Query(default=100, ge=1, le=500),
    _: str = Depends(require_auth),
) -> dict:
    try:
        items = get_chat_service().messages(session_id, limit)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="会话不存在") from exc
    return {"count": len(items), "items": [m.public() for m in items]}


@router.post("/sessions/{session_id}/messages", summary="发送消息（SSE 流式返回）")
async def send_message(
    session_id: str,
    payload: MessageIn,
    actor: str = Depends(require_auth),
    role: Role = Depends(current_role),
):
    service = get_chat_service()
    try:
        service.get_session(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="会话不存在") from exc

    async def gen() -> AsyncIterator[str]:
        async for event in service.send(
            session_id, payload.text, actor=actor, role=role.value
        ):
            yield (
                f"event: {event['event']}\n"
                f"data: {json.dumps(event['data'], ensure_ascii=False, default=_json_default)}\n\n"
            )

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
