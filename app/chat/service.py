"""对话服务：会话管理 + 意图路由 + 流式输出。

意图路由采用「规则优先、模型兜底」：
- 规则能覆盖的（看告警 / 审批 / 执行 / 查指标）绝不交给模型，避免参数被编造；
- 规则覆盖不到的开放问题才走 LLM，且只带只读上下文；
- 任何涉及写操作的意图都必须落到 ``RemediationService``，不存在第二条路径。
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, AsyncIterator

from app.chat.models import ChatCard, ChatMessage, ChatSession
from app.chat.tools import TOOLS, ChatContext, ToolResult
from app.config.settings import Settings, get_settings
from app.llm.client import LLMError, LLMUnavailable, chat_text
from app.remediation.service import RemediationService, get_remediation_service
from app.storage import get_store
from app.storage.store import Store
from app.utils.logging import get_logger

logger = get_logger(__name__)

ALERT_ID_RE = re.compile(r"alert-\d{12}-[0-9a-f]{6}")
REM_ID_RE = re.compile(r"rem-\d{12}-[0-9a-f]{6}")
INSTANCE_RE = re.compile(r"(?:instance|对象|主机)\s*[=:：]?\s*([a-zA-Z0-9._-]+)")

METRIC_HINTS: dict[str, str] = {
    "cpu": "host_cpu_used_ratio",
    "内存": "host_memory_used_ratio",
    "memory": "host_memory_used_ratio",
    "磁盘": "host_disk_used_ratio",
    "disk": "host_disk_used_ratio",
    "fd": "host_filefd_used_ratio",
    "5xx": "service_5xx_ratio",
    "延迟": "service_latency_p99",
}

HELP_TEXT = (
    "我可以做这几件事：\n"
    "1. 看告警与态势：「看下最近的告警」「当前态势」\n"
    "2. 讲清根因：「为什么 order-service 报 5xx」\n"
    "3. 给处置建议并走决策链：「能修吗」「生成处置建议」\n"
    "4. 走审批与执行：「待审批」「通过」「执行」\n"
    "5. 查指标（仅限已配置的指标组）：「看下 db-01 的磁盘」\n"
    "6. 查路由与开关：「分级路由」「处置开关」\n"
    "所有动作都会过同一套护栏，不会因为对话而绕过审批。"
)


class ChatService:
    def __init__(
        self,
        settings: Settings | None = None,
        store: Store | None = None,
        remediation: RemediationService | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.db = store or get_store()
        self.remediation = remediation or get_remediation_service()

    # ---------- 会话 ----------
    def create_session(
        self, actor: str = "anonymous", alert_id: str = "", title: str = ""
    ) -> ChatSession:
        session = ChatSession(actor=actor, alert_id=alert_id, title=title or "新会话")
        if alert_id:
            alert = self.db.get_alert(alert_id)
            if alert:
                session.context = {
                    "cluster": alert.cluster,
                    "namespace": alert.namespace,
                    "target": alert.target,
                    "severity": alert.severity.value,
                }
                session.title = title or f"{alert.target} · {alert.severity.value}"
        self.db.save_chat_session(session)
        # 注意：不能写成 f"...{f'...{d.get('x')}...'}"。
        # 3.12 起才允许 f-string 表达式里复用外层引号，镜像跑的是 3.11，会直接 SyntaxError。
        anchor = f"，上下文锚点：{session.context.get('target')}" if session.context else ""
        system = ChatMessage(
            session_id=session.id,
            role="system",
            kind="text",
            text=(
                f"会话已建立{anchor}。"
                "本会话内的写操作与自动处置共用同一套护栏与审计。"
            ),
        )
        self.db.append_chat_message(system)
        return session

    def get_session(self, session_id: str) -> ChatSession:
        session = self.db.get_chat_session(session_id)
        if session is None:
            raise KeyError(session_id)
        return session

    def list_sessions(self, limit: int = 30) -> list[ChatSession]:
        return self.db.list_chat_sessions(limit)

    def messages(self, session_id: str, limit: int = 100) -> list[ChatMessage]:
        self.get_session(session_id)
        return self.db.list_chat_messages(session_id, limit)

    # ---------- 主流程 ----------
    async def send(
        self, session_id: str, text: str, actor: str = "anonymous", role: str = "anonymous"
    ) -> AsyncIterator[dict[str, Any]]:
        session = self.get_session(session_id)
        user_msg = ChatMessage(session_id=session.id, role="user", text=text.strip())
        self.db.append_chat_message(user_msg)
        yield {"event": "message", "data": user_msg.public()}

        ctx = ChatContext(
            settings=self.settings,
            store=self.db,
            service=self.remediation,
            session=session,
            actor=actor,
            role=role,
        )

        routed = route_intent(text)
        if routed is None:
            result = await self._freeform(ctx, text)
            tool_name, args = "freeform", {}
        else:
            tool_name, args = routed
            spec = TOOLS[tool_name]
            yield {
                "event": "tool",
                "data": {"name": spec.name, "args": args, "read_only": spec.read_only},
            }
            try:
                result = await spec.handler(ctx, **args)
            except KeyError as exc:
                result = ToolResult(
                    text=f"对象不存在：{exc}",
                    cards=[ChatCard(type="error", title="未找到记录", data={})],
                )
            except Exception as exc:  # noqa: BLE001 - 对话不能因单个工具异常而中断
                logger.exception("对话工具 %s 执行失败：%s", tool_name, exc)
                result = ToolResult(
                    text=f"执行「{tool_name}」时出错：{type(exc).__name__}",
                    cards=[ChatCard(type="error", title="工具异常", data={"detail": str(exc)[:200]})],
                )

        assistant = ChatMessage(
            session_id=session.id,
            role="assistant",
            kind="mixed" if result.cards else "text",
            text=result.text,
            cards=result.cards,
            tool={"name": tool_name, "args": args, "data": result.data},
        )
        self.db.append_chat_message(assistant)

        for chunk in _chunks(result.text):
            yield {"event": "token", "data": {"text": chunk}}
            await asyncio.sleep(0)
        for card in result.cards:
            yield {"event": "card", "data": card.public()}

        session.touch()
        self.db.save_chat_session(session)
        yield {"event": "done", "data": assistant.public()}

    # ---------- 开放问题 ----------
    async def _freeform(self, ctx: ChatContext, text: str) -> ToolResult:
        if not self.settings.llm_enabled:
            return ToolResult(text=HELP_TEXT, cards=[])

        alerts, _ = ctx.store.list_alerts(limit=5)
        context_lines = [
            f"- [{a.severity.value}] {a.target} {a.metric}：{a.summary[:60]}"
            for a in alerts
        ]
        prompt = (
            "你是企业运维助手的对话层。只能基于下面提供的事实回答，不要编造指标或执行结果；"
            "涉及修改生产的问题，明确说明需要走审批。\n\n"
            f"当前告警：\n{chr(10).join(context_lines) or '（无）'}\n\n"
            f"用户问题：{text}"
        )
        try:
            answer = await chat_text(
                [{"role": "user", "content": prompt}], max_tokens=500
            )
        except LLMUnavailable:
            return ToolResult(text=HELP_TEXT, cards=[])
        except LLMError as exc:
            logger.warning("对话 LLM 调用失败：%s", exc)
            return ToolResult(
                text=HELP_TEXT + f"\n（模型暂不可用：{type(exc).__name__}）", cards=[]
            )
        return ToolResult(text=answer, cards=[])


def route_intent(text: str) -> tuple[str, dict[str, Any]] | None:
    """规则优先的意图路由：可预期、可测试、不会被模型编造参数。"""
    raw = text.strip()
    low = raw.lower()
    alert_id = _first(ALERT_ID_RE, raw)
    rem_id = _first(REM_ID_RE, raw)

    # 斜杠命令
    if raw.startswith("/"):
        parts = raw[1:].split()
        cmd, rest = parts[0].lower(), parts[1:]
        table = {
            "alerts": ("list_alerts", {}),
            "overview": ("overview", {}),
            "pending": ("list_pending", {}),
            "actions": ("list_actions", {}),
            "routing": ("routing", {}),
            "switch": ("switch", {}),
            "approve": ("approve", {"remediation_id": rest[0] if rest else rem_id}),
            "reject": ("reject", {"remediation_id": rest[0] if rest else rem_id}),
            "exec": ("execute", {"remediation_id": rest[0] if rest else rem_id}),
            "diag": ("explain", {"alert_id": rest[0] if rest else alert_id}),
            "metric": ("query_metric", {"metric": rest[0] if rest else ""}),
        }
        if cmd in table:
            return table[cmd]
        return None

    def has(*words: str) -> bool:
        return any(w in low for w in words)

    # 审批相关（必须先于"告警""执行"判定）
    if has("待审批", "待批", "pending"):
        return "list_pending", {}
    if has("通过", "同意", "批准", "approve") and not has("驳回"):
        return "approve", {"remediation_id": rem_id} if rem_id else {}
    if has("驳回", "拒绝", "不同意", "reject"):
        return "reject", {"remediation_id": rem_id} if rem_id else {}
    if has("执行", "开始处置", "动手") and not has("怎么执行", "如何执行"):
        return "execute", {"remediation_id": rem_id} if rem_id else {}

    if has("能修", "怎么修", "怎么处理", "处置建议", "有什么动作", "修复方案", "建议"):
        return "suggest", {"alert_id": alert_id} if alert_id else {}
    if has("根因", "为什么", "诊断", "原因", "分析"):
        return "explain", {"alert_id": alert_id} if alert_id else {}
    if has("指标", "cpu", "内存", "磁盘", "延迟", "qps", "5xx", "fd"):
        metric = next((v for k, v in METRIC_HINTS.items() if k in low), "")
        instance_match = INSTANCE_RE.search(raw)
        args: dict[str, Any] = {"metric": metric}
        if instance_match:
            args["instance"] = instance_match.group(1)
        return "query_metric", args
    if has("动作", "能做什么", "能力", "目录", "白名单"):
        return "list_actions", {}
    if has("路由", "分级", "值班", "响应时限", "升级"):
        return "routing", {}
    if has("开关", "影子", "熔断"):
        return "switch", {}
    if has("告警", "报警", "alert"):
        return "list_alerts", {}
    if has("概览", "态势", "总结", "巡检", "整体"):
        return "overview", {}
    return None


def _chunks(text: str, size: int = 28) -> list[str]:
    if not text:
        return []
    return [text[i : i + size] for i in range(0, len(text), size)]


def _first(pattern: re.Pattern[str], text: str) -> str:
    match = pattern.search(text)
    return match.group(0) if match else ""


_chat: ChatService | None = None


def get_chat_service() -> ChatService:
    global _chat
    if _chat is None:
        _chat = ChatService()
    return _chat


def reset_chat_service() -> None:
    global _chat
    _chat = None
