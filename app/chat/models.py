"""对话域模型：会话、消息、卡片。

卡片是"可执行的结论"，不是装饰：动作卡必须自带 diff / 影响面 / 回滚方式，
审批卡必须自带参数哈希与有效期，否则不予渲染（DESIGN §7.3）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.utils.clock import fmt_local, utc_now
from app.utils.ids import new_id

CardType = Literal[
    "conclusion",   # 结论：根因 + 置信度 + 证据条数
    "evidence",     # 证据：指标/日志/事件片段
    "action",       # 动作：含 diff、影响面、回滚方式
    "approval",     # 审批：申请人、参数哈希、剩余有效期
    "progress",     # 进度：执行阶段
    "manual",       # 操作单：L3 或通道不可用时的人工步骤
    "report",       # 报告/概览
    "clarify",      # 追问
    "error",
]


class ChatCard(BaseModel):
    type: CardType = "report"
    title: str = ""
    data: dict[str, Any] = Field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        return {"type": self.type, "title": self.title, "data": self.data}


class ChatMessage(BaseModel):
    id: str = Field(default_factory=lambda: new_id("msg"))
    session_id: str = ""
    role: Literal["user", "assistant", "system"] = "assistant"
    kind: str = "text"                  # text | card | mixed
    text: str = ""
    cards: list[ChatCard] = Field(default_factory=list)
    tool: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "role": self.role,
            "kind": self.kind,
            "text": self.text,
            "cards": [c.public() for c in self.cards],
            "tool": self.tool,
            "at": fmt_local(self.created_at),
        }


class ChatSession(BaseModel):
    id: str = Field(default_factory=lambda: new_id("chat"))
    actor: str = "anonymous"
    title: str = ""
    alert_id: str = ""                  # 上下文锚点：一条会话绑定一条告警
    context: dict[str, Any] = Field(default_factory=dict)
    turn_count: int = 0
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    def touch(self) -> None:
        self.turn_count += 1
        self.updated_at = utc_now()

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "actor": self.actor,
            "title": self.title,
            "alert_id": self.alert_id,
            "anchor": self.context,
            "turn_count": self.turn_count,
            "created_at": fmt_local(self.created_at),
            "updated_at": fmt_local(self.updated_at),
        }
