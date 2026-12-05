"""Agent HTTP 入口：五个端点，与平台侧 ``providers/host.py`` 一一对应。

    POST /v1/precheck   → {ok, detail, instances}
    POST /v1/dry-run    → {diff: [...]}
    POST /v1/execute    → {ok, detail, steps: [...]}
    POST /v1/verify     → {passed, window, checks: [...], detail}
    POST /v1/rollback   → {ok, detail}
    GET  /v1/health     → 探活与策略摘要（不验签，只含非敏感信息）

启动方式（必须用工厂，避免导入即启动）：

    AGENT_TOKEN=... AGENT_POLICY=/etc/aiops/agent-policy.yaml \\
    uvicorn agent.main:create_app_from_env --factory --host 0.0.0.0 --port 9700 \\
        --ssl-keyfile ... --ssl-certfile ... --ssl-ca-certs ... --ssl-cert-reqs 2
"""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request

from agent import __version__, runner, security
from agent.actions import ACTIONS, ActionRejected, HostAction, Payload, parse_payload
from agent.config import AgentPolicy, load_policy
from agent.state import AgentState

_STARTED = time.monotonic()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _reject(op: str, exc: Exception, window: int = 300) -> dict[str, Any]:
    """把"本机拒绝"翻译成各端点约定的失败结构，而不是 HTTP 错误。

    为什么不用 4xx：客户端把 >=400 统一当作"通道不可用"，会让决策层丢掉具体原因。
    返回 200 + ok=false，平台才能把原因写进处置单与审计。
    """
    detail = str(exc)
    if op == "precheck":
        return {"ok": False, "detail": detail, "instances": 1}
    if op == "dry-run":
        # dry-run 没有 ok 字段：返回空 diff 会让上层判"无变更"而放弃，
        # 这里必须显式失败，否则"本机拒绝"会被误读成"已经满足期望状态"
        raise HTTPException(status_code=422, detail=detail)
    if op == "execute":
        return {"ok": False, "detail": detail, "steps": []}
    if op == "verify":
        return {"passed": False, "window": window, "checks": [], "detail": detail}
    return {"ok": False, "detail": detail}


def create_app(policy: AgentPolicy, state: AgentState, token: str) -> FastAPI:
    """装配应用。依赖全部注入，便于测试。"""
    if not token:
        raise ValueError("Agent 签名密钥为空：拒绝启动")

    app = FastAPI(
        title="aiops host agent",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    async def signed(request: Request) -> Payload:
        body = await request.body()
        if len(body) > security.MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="请求体过大")
        if not security.verify(token, body, request.headers.get("X-AIOPS-Signature", "")):
            # 不区分"没带签名"与"签名算错"，避免给探测者反馈
            raise HTTPException(status_code=401, detail="验签失败")
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail="请求体不是合法 JSON") from exc
        try:
            return parse_payload(data)
        except ActionRejected as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def action_or_reject(payload: Payload) -> HostAction:
        action = ACTIONS.get(payload.action_id)
        if action is None:
            raise ActionRejected(f"动作 {payload.action_id} 未在本机登记")
        action.guard(payload, policy)
        return action

    def route(op: str, payload: Payload) -> dict[str, Any]:
        action = action_or_reject(payload)
        if op == "precheck":
            return action.precheck(payload, policy, state)
        if op == "dry-run":
            return action.dry_run(payload, policy, state)
        if op == "execute":
            return action.execute(payload, policy, state)
        if op == "verify":
            return action.verify(payload, policy, state)
        if op == "rollback":
            return action.rollback(payload, policy, state)
        raise HTTPException(status_code=404, detail="未知操作")

    def _window(payload: Payload) -> int:
        action = ACTIONS.get(payload.action_id)
        return action.verify_window if action else 300

    # ---------- execute 单独处理：它需要幂等 ----------
    @app.post("/v1/execute", summary="执行动作（幂等）")
    async def execute(payload: Payload = Depends(signed)) -> dict[str, Any]:  # noqa: B008
        key = payload.idempotency_key
        if key:
            cached = state.get_result(key, "execute")
            if cached is not None:
                cached["detail"] = f"[幂等重放] {cached.get('detail', '')}"
                return cached
        try:
            result = route("execute", payload)
        except ActionRejected as exc:
            return _reject("execute", exc)
        if key:
            state.save_result(key, "execute", result)
        return result

    @app.post("/v1/precheck", summary="前置校验（本机是否允许）")
    async def precheck(payload: Payload = Depends(signed)) -> dict[str, Any]:  # noqa: B008
        try:
            return route("precheck", payload)
        except ActionRejected as exc:
            return _reject("precheck", exc)

    @app.post("/v1/dry-run", summary="预演差异（不执行）")
    async def dry_run(payload: Payload = Depends(signed)) -> dict[str, Any]:  # noqa: B008
        try:
            return route("dry-run", payload)
        except ActionRejected as exc:
            return _reject("dry-run", exc)

    @app.post("/v1/verify", summary="后置验证")
    async def verify(payload: Payload = Depends(signed)) -> dict[str, Any]:  # noqa: B008
        try:
            return route("verify", payload)
        except ActionRejected as exc:
            return _reject("verify", exc, _window(payload))

    @app.post("/v1/rollback", summary="回滚")
    async def rollback(payload: Payload = Depends(signed)) -> dict[str, Any]:  # noqa: B008
        try:
            return route("rollback", payload)
        except ActionRejected as exc:
            return _reject("rollback", exc)

    @app.get("/v1/health", summary="探活与策略摘要")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "agent": __version__,
            "time": _now(),
            "hostname": policy.hostname,
            "uptime_seconds": round(time.monotonic() - _STARTED, 1),
            "linux": runner.is_linux(),
            "systemd": runner.has_systemctl(),
            "policy": policy.to_public(),
            # 只列本机策略真正放行的动作；实现层注册的都在 policy.actions 之外单独给出
            "actions": sorted(a for a in ACTIONS if policy.allows_action(a)),
            "implemented": sorted(ACTIONS),
        }

    return app


def create_app_from_env() -> FastAPI:
    """生产装配：任何关键配置缺失都直接退出，不带病启动。"""
    token = os.environ.get("AGENT_TOKEN", "").strip()
    if not token:
        raise SystemExit("拒绝启动：未设置 AGENT_TOKEN（Agent 不接受无签名模式）")

    policy_path = os.environ.get("AGENT_POLICY", "agent-policy.yaml")
    try:
        policy = load_policy(policy_path)
    except (FileNotFoundError, ValueError) as exc:
        raise SystemExit(f"拒绝启动：{exc}") from exc

    if not runner.is_linux() and not policy.allow_non_linux:
        raise SystemExit(
            "拒绝启动：当前系统不是 Linux，且策略未设置 allow_non_linux: true。"
            "该开关只建议用于演练机。"
        )

    state_path = os.environ.get("AGENT_STATE", "agent-state.db")
    state = AgentState(state_path)
    state.purge(7)
    return create_app(policy, state, token)


if __name__ == "__main__":  # pragma: no cover - 手工启动入口
    import uvicorn

    uvicorn.run(
        create_app_from_env(),
        host=os.environ.get("AGENT_HOST", "127.0.0.1"),
        port=int(os.environ.get("AGENT_PORT", "9700")),
        log_level=os.environ.get("AGENT_LOG_LEVEL", "info").lower(),
    )
