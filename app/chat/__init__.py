"""Web 对话式运维（ChatOps）。

对外只暴露 ``ChatService``：会话、消息、流式事件；
工具集在 ``tools``，意图路由在 ``service.route_intent``。
"""

from app.chat.models import ChatCard, ChatMessage, ChatSession
from app.chat.service import ChatService, get_chat_service, reset_chat_service, route_intent
from app.chat.tools import TOOLS, ChatContext, ToolResult, tool_manifest

__all__ = [
    "ChatCard",
    "ChatContext",
    "ChatMessage",
    "ChatService",
    "ChatSession",
    "TOOLS",
    "ToolResult",
    "get_chat_service",
    "reset_chat_service",
    "route_intent",
    "tool_manifest",
]
