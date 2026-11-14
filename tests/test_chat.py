"""对话式运维测试：意图路由、SSE 事件序列、审批与执行闭环、只读权限。

对话是"能不能被绕过护栏"的关键面：这里逐条确认写动作必须落在处置服务上，
且 viewer 角色只能看不能动。
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.chat import ChatContext, get_chat_service
from app.chat.service import HELP_TEXT, route_intent
from app.chat.tools import TOOLS
from app.main import app
from app.models.enums import Severity
from app.storage import get_store
from tests.factories import make_anomaly, make_report, persist

client = TestClient(app)


def _events(resp) -> list[dict]:
    """把 SSE 正文拆成 [{event, data}]，顺便验证帧格式合法。"""
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    out: list[dict] = []
    for block in resp.text.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        event, data = "", ""
        for line in block.splitlines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data = line[6:]
        assert event, f"SSE 帧缺少 event 字段：{block!r}"
        out.append({"event": event, "data": json.loads(data) if data else None})
    return out


def _say(session_id: str, text: str) -> list[dict]:
    return _events(client.post(f"/api/v1/chat/sessions/{session_id}/messages", json={"text": text}))


def _new_session(alert_id: str = "") -> str:
    resp = client.post("/api/v1/chat/sessions", json={"alert_id": alert_id})
    assert resp.status_code == 200, resp.text
    return resp.json()["id"]


def _pending_scale(store, target: str) -> tuple[str, str]:
    """造一条 L2 处置单（扩缩容必须审批），返回 (alert_id, remediation_id)。"""
    anomaly = make_anomaly(target, severity=Severity.P1)
    report = make_report(anomaly, confidence=0.92)
    alert = persist(store, anomaly, report)
    body = client.post(
        "/api/v1/remediation",
        json={
            "alert_id": alert.id,
            "action_id": "k8s.deploy.scale",
            "params": {"namespace": "prod", "name": target, "replicas": 5},
        },
    ).json()
    assert body["decision"] == "approval", body
    return alert.id, body["remediation"]["id"]


# ---------------------------------------------------------------- 意图路由


@pytest.mark.parametrize(
    "text,expected",
    [
        ("/alerts", "list_alerts"),
        ("/pending", "list_pending"),
        ("/routing", "routing"),
        ("/switch", "switch"),
        ("看下最近的告警", "list_alerts"),
        ("现在什么态势", "overview"),
        ("有哪些待审批", "list_pending"),
        ("为什么 order-service 报 5xx", "explain"),
        ("有什么处置建议", "suggest"),
        ("能做什么动作", "list_actions"),
        ("分级路由是怎么配的", "routing"),
        ("处置开关现在什么状态", "switch"),
        ("看下 db-01 的磁盘", "query_metric"),
    ],
)
def test_route_intent_rules(text, expected):
    routed = route_intent(text)
    assert routed is not None, f"{text} 未命中规则"
    assert routed[0] == expected


def test_route_intent_ignores_freeform():
    # 规则覆盖不到就必须交给模型兜底，而不是硬塞一个工具
    assert route_intent("你觉得这套系统还有哪些改进空间") is None


def test_route_intent_extracts_ids():
    name, args = route_intent("通过 rem-261114081409-91aa33")
    assert name == "approve"
    assert args["remediation_id"] == "rem-261114081409-91aa33"

    name, args = route_intent("诊断一下 alert-261114081409-52b3a9 的根因")
    assert name == "explain"
    assert args["alert_id"] == "alert-261114081409-52b3a9"


# ---------------------------------------------------------------- 工具契约


def test_write_tools_are_not_marked_read_only():
    manifest = {t["name"]: t for t in client.get("/api/v1/chat/tools").json()["tools"]}
    assert manifest["overview"]["read_only"] is True
    for name in ("approve", "reject", "execute", "suggest"):
        assert manifest[name]["read_only"] is False, f"{name} 会写库/执行，不能标只读"


def test_every_routed_tool_exists():
    # 路由表里出现的工具名必须在 TOOLS 注册，否则对话会静默失效
    for text in ("/alerts", "/pending", "/exec", "/approve", "看告警", "有什么建议"):
        routed = route_intent(text)
        if routed is not None:
            assert routed[0] in TOOLS


# ---------------------------------------------------------------- 会话与流式


def test_session_lifecycle_and_slash_alerts():
    session_id = _new_session()
    detail = client.get(f"/api/v1/chat/sessions/{session_id}").json()
    assert detail["turn_count"] == 0

    events = _say(session_id, "/alerts")
    kinds = [e["event"] for e in events]
    # 顺序契约：先回显用户消息 → 广播工具调用 → 逐 token 输出 → 卡片 → done
    assert kinds[0] == "message"
    assert kinds[1] == "tool"
    assert "token" in kinds and kinds[-1] == "done"
    assert events[1]["data"]["name"] == "list_alerts"

    after = client.get(f"/api/v1/chat/sessions/{session_id}").json()
    assert after["turn_count"] == 1

    history = client.get(f"/api/v1/chat/sessions/{session_id}/messages").json()["items"]
    assert [m["role"] for m in history][:2] == ["system", "user"]
    assert history[-1]["role"] == "assistant"


def test_freeform_falls_back_to_help_text():
    session_id = _new_session()
    events = _say(session_id, "你觉得这套系统还有哪些改进空间")
    assert "tool" not in [e["event"] for e in events]      # 走的是模型兜底分支
    done = events[-1]["data"]
    assert done["role"] == "assistant"
    assert done["text"].strip()                             # 无论模型是否可用都要有答复
    assert done["tool"]["name"] == "freeform"
    if not done["text"].startswith(HELP_TEXT[:10]):
        assert len(done["text"]) > 0


def test_unknown_session_returns_404():
    assert client.get("/api/v1/chat/sessions/chat-000000-xx/messages").status_code == 404
    assert (
        client.post(
            "/api/v1/chat/sessions/chat-000000-xx/messages", json={"text": "hi"}
        ).status_code
        == 404
    )


# ---------------------------------------------------------------- 审批执行闭环


def test_approve_and_execute_through_chat():
    store = get_store()
    alert_id, rid = _pending_scale(store, "chat-pay-service")

    session_id = _new_session(alert_id)
    anchors = client.get(f"/api/v1/chat/sessions/{session_id}").json()["anchor"]
    assert anchors["target"] == "chat-pay-service"

    listed = _say(session_id, "有哪些待审批")
    cards = [e["data"] for e in listed if e["event"] == "card"]
    assert any(c["type"] == "approval" and c["data"]["remediation_id"] == rid for c in cards)

    approved = _say(session_id, f"通过 {rid}")
    done = approved[-1]["data"]
    assert "已批准" in done["text"]
    assert client.get(f"/api/v1/remediation/{rid}").json()["state"] == "approved"

    executed = _say(session_id, f"执行 {rid}")
    done = executed[-1]["data"]
    assert "执行完成" in done["text"]
    assert client.get(f"/api/v1/remediation/{rid}").json()["state"] == "succeeded"
    # 闭环：告警必须随之关闭
    assert client.get(f"/api/v1/alerts/{alert_id}").json()["status"] == "resolved"


def test_reject_through_chat_keeps_alert_open():
    store = get_store()
    alert_id, rid = _pending_scale(store, "chat-search-service")
    session_id = _new_session(alert_id)

    events = _say(session_id, f"驳回 {rid}")
    assert "已驳回" in events[-1]["data"]["text"]
    assert client.get(f"/api/v1/remediation/{rid}").json()["state"] == "rejected"
    # 驳回不是修好：告警不能被顺手关掉
    assert client.get(f"/api/v1/alerts/{alert_id}").json()["status"] != "resolved"


def test_viewer_cannot_execute_via_tools():
    """viewer 即便直接调工具也必须被拦，不能只靠前端藏按钮。"""
    import asyncio

    store = get_store()
    _, rid = _pending_scale(store, "chat-viewer-service")
    service = get_chat_service()
    session = service.create_session(actor="viewer", title="只读会话")

    async def run(tool: str) -> str:
        ctx = ChatContext(
            settings=service.settings,
            store=store,
            service=service.remediation,
            session=session,
            actor="viewer",
            role="viewer",
        )
        result = await TOOLS[tool].handler(ctx, remediation_id=rid)
        return result.text

    assert "无权" in asyncio.run(run("execute"))
    assert "无权" in asyncio.run(run("approve"))
    # 只读工具照常可用
    assert "态势" in asyncio.run(run("overview")) or "告警" in asyncio.run(run("overview"))
