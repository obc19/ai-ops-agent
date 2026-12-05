"""主机 Agent 服务端测试。

分两层：
1. **应用层**（TestClient）：验签、策略、动作、幂等、熔断、诚实回滚；
2. **协议层**（真实 uvicorn + 平台侧 HostAgentProvider）：证明两端签名与字段完全对齐——
   这是最容易"各自单测都过、连起来就 401"的地方。
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from agent import runner
from agent.config import AgentPolicy, load_policy
from agent.main import create_app
from agent.runner import CommandResult
from agent.security import sign
from agent.state import AgentState

TOKEN = "unit-test-secret"


# ---------------------------------------------------------------- 夹具
@pytest.fixture
def logs_dir(tmp_path: Path) -> Path:
    target = tmp_path / "logs"
    target.mkdir()
    return target


@pytest.fixture
def policy(logs_dir: Path) -> AgentPolicy:
    return AgentPolicy(
        hostname="test-host",
        aliases=["th"],
        allowed_actions=["host.unit.restart", "host.disk.cleanup"],
        allowed_units=["nginx.service"],
        allowed_paths=[str(logs_dir)],
        max_cleanup_files=5,
        max_cleanup_bytes=1024 * 1024,
    )


@pytest.fixture
def state(tmp_path: Path) -> AgentState:
    return AgentState(str(tmp_path / "state.db"))


@pytest.fixture
def client(policy: AgentPolicy, state: AgentState) -> TestClient:
    return TestClient(create_app(policy, state, TOKEN))


def _body(payload: dict) -> bytes:
    # 与平台侧 host.py 完全一致的序列化方式：sort_keys + UTF-8
    return json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")


def call(client: TestClient, op: str, payload: dict, token: str = TOKEN, raw: bytes | None = None):
    body = raw if raw is not None else _body(payload)
    return client.post(
        f"/v1/{op}",
        content=body,
        headers={"X-AIOPS-Signature": sign(token, body), "Content-Type": "application/json"},
    )


def _old_file(directory: Path, name: str, size: int = 1024, days: int = 30) -> Path:
    path = directory / name
    path.write_bytes(b"x" * size)
    past = time.time() - days * 86400
    os.utime(path, (past, past))
    return path


def _disk_payload(logs_dir: Path, days: int = 7) -> dict:
    return {
        "action_id": "host.disk.cleanup",
        "target": {"instance": "test-host"},
        "params": {"instance": "test-host", "path": str(logs_dir), "older_than_days": days},
        "idempotency_key": "",
    }


# ---------------------------------------------------------------- 验签
def test_rejects_missing_signature(client: TestClient, logs_dir: Path):
    resp = client.post("/v1/precheck", content=_body(_disk_payload(logs_dir)))
    assert resp.status_code == 401


def test_rejects_wrong_token(client: TestClient, logs_dir: Path):
    resp = call(client, "precheck", _disk_payload(logs_dir), token="wrong-secret")
    assert resp.status_code == 401


def test_rejects_tampered_body(client: TestClient, logs_dir: Path):
    """签名对原始字节生效：改一个字符就必须失败。"""
    original = _body(_disk_payload(logs_dir))
    signature = sign(TOKEN, original)
    tampered = original.replace(b"test-host", b"other-host")
    resp = client.post(
        "/v1/precheck",
        content=tampered,
        headers={"X-AIOPS-Signature": signature, "Content-Type": "application/json"},
    )
    assert resp.status_code == 401


def test_rejects_oversized_body(client: TestClient):
    big = b'{"action_id":"' + b"x" * (70 * 1024) + b'"}'
    resp = client.post("/v1/precheck", content=big, headers={"X-AIOPS-Signature": sign(TOKEN, big)})
    assert resp.status_code == 413


def test_app_requires_token(policy: AgentPolicy, state: AgentState):
    with pytest.raises(ValueError):
        create_app(policy, state, "")


# ---------------------------------------------------------------- 策略（双签第二票）
def test_precheck_rejects_unknown_action(client: TestClient):
    body = {"action_id": "host.reboot", "target": {"instance": "test-host"}, "params": {}}
    resp = call(client, "precheck", body)
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False
    assert "未在本机登记" in data["detail"]


def test_precheck_rejects_instance_mismatch(client: TestClient, logs_dir: Path):
    payload = _disk_payload(logs_dir)
    payload["target"] = {"instance": "db-99"}
    data = call(client, "precheck", payload).json()
    assert data["ok"] is False
    assert "不是本机" in data["detail"]


def test_precheck_rejects_unregistered_path(client: TestClient, tmp_path: Path):
    other = tmp_path / "other"
    other.mkdir()
    payload = {
        "action_id": "host.disk.cleanup",
        "target": {"instance": "test-host"},
        "params": {"instance": "test-host", "path": str(other)},
    }
    data = call(client, "precheck", payload).json()
    assert data["ok"] is False
    assert "allowed_paths" in data["detail"]


def test_precheck_rejects_unregistered_unit(client: TestClient):
    payload = {
        "action_id": "host.unit.restart",
        "target": {"instance": "test-host"},
        "params": {"instance": "test-host", "unit": "sshd.service"},
    }
    data = call(client, "precheck", payload).json()
    assert data["ok"] is False
    assert "allowed_units" in data["detail"]


def test_precheck_rejects_bad_unit_name(client: TestClient):
    payload = {
        "action_id": "host.unit.restart",
        "target": {"instance": "test-host"},
        "params": {"instance": "test-host", "unit": "nginx.service; rm -rf /"},
    }
    data = call(client, "precheck", payload).json()
    assert data["ok"] is False
    assert "不合法" in data["detail"]


# ---------------------------------------------------------------- 磁盘清理
def test_dry_run_lists_only_old_files(client: TestClient, logs_dir: Path):
    _old_file(logs_dir, "old.log", days=30)
    fresh = logs_dir / "fresh.log"
    fresh.write_bytes(b"y" * 10)

    data = call(client, "dry-run", _disk_payload(logs_dir, days=7)).json()
    paths = [item["path"] for item in data["diff"]]
    assert any("old.log" in p for p in paths)
    assert not any("fresh.log" in p for p in paths)


def test_execute_deletes_and_is_idempotent(client: TestClient, logs_dir: Path):
    old = _old_file(logs_dir, "a.log", size=2048)
    payload = _disk_payload(logs_dir)
    payload["idempotency_key"] = "idem-001"

    first = call(client, "execute", payload).json()
    assert first["ok"] is True
    assert not old.exists()

    # 同一个幂等键重放：不能再删一次，也不能报错
    second = call(client, "execute", payload).json()
    assert second["ok"] is True
    assert second["detail"].startswith("[幂等重放]")


def test_execute_rejects_over_threshold(client: TestClient, logs_dir: Path, policy: AgentPolicy):
    for i in range(policy.max_cleanup_files + 1):
        _old_file(logs_dir, f"f{i}.log", size=10)
    data = call(client, "execute", _disk_payload(logs_dir)).json()
    assert data["ok"] is False
    assert "熔断阈值" in data["detail"]


def test_symlink_is_not_followed(client: TestClient, logs_dir: Path, tmp_path: Path):
    outside = tmp_path / "important.db"
    outside.write_bytes(b"k" * 100)
    past = time.time() - 90 * 86400
    os.utime(outside, (past, past))

    link = logs_dir / "link.db"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("当前系统不支持创建符号链接")

    call(client, "execute", _disk_payload(logs_dir)).json()
    assert outside.exists(), "符号链接指向的文件绝不能被删除"


def test_verify_reports_shrink(client: TestClient, logs_dir: Path):
    _old_file(logs_dir, "old.log", size=4096)
    payload = _disk_payload(logs_dir)
    payload["idempotency_key"] = "idem-verify"
    call(client, "execute", payload)

    data = call(client, "verify", _disk_payload(logs_dir)).json()
    names = {c["name"] for c in data["checks"]}
    assert "目录占用下降" in names
    shrink = next(c for c in data["checks"] if c["name"] == "目录占用下降")
    assert shrink["ok"] is True


def test_rollback_is_honest_about_deletion(client: TestClient, logs_dir: Path):
    """删掉的日志回不来：必须 ok=false，不能谎报已恢复。"""
    _old_file(logs_dir, "gone.log")
    call(client, "execute", _disk_payload(logs_dir))
    data = call(client, "rollback", _disk_payload(logs_dir)).json()
    assert data["ok"] is False
    assert "无法恢复" in data["detail"]


# ---------------------------------------------------------------- systemd（本机非 Linux 时打桩）
def test_unit_restart_flow(client: TestClient, monkeypatch):
    calls: list[list[str]] = []

    def fake_run(argv, timeout=60):  # noqa: ANN001
        calls.append(argv)
        if argv[1] == "show":
            return CommandResult(ok=True, code=0, stdout="loaded")
        if argv[1] == "is-active":
            return CommandResult(ok=True, code=0, stdout="active")
        if argv[1] == "restart":
            return CommandResult(ok=True, code=0, stdout="")
        return CommandResult(ok=False, code=1, stderr="unexpected")

    monkeypatch.setattr(runner, "run", fake_run)
    monkeypatch.setattr(runner, "has_systemctl", lambda: True)

    payload = {
        "action_id": "host.unit.restart",
        "target": {"instance": "test-host"},
        "params": {"instance": "test-host", "unit": "nginx.service"},
        "idempotency_key": "idem-unit",
    }
    assert call(client, "precheck", payload).json()["ok"] is True
    assert call(client, "execute", payload).json()["ok"] is True
    assert call(client, "verify", payload).json()["passed"] is True
    # 所有调用都是 argv 数组，没有 shell 拼接
    assert ["systemctl", "restart", "nginx.service"] in calls


def test_unit_restart_rejects_when_unit_absent(client: TestClient, monkeypatch):
    monkeypatch.setattr(runner, "has_systemctl", lambda: True)
    monkeypatch.setattr(
        runner,
        "run",
        lambda argv, timeout=60: CommandResult(ok=False, code=4, stdout="not-found"),
    )
    payload = {
        "action_id": "host.unit.restart",
        "target": {"instance": "test-host"},
        "params": {"instance": "test-host", "unit": "nginx.service"},
    }
    data = call(client, "precheck", payload).json()
    assert data["ok"] is False
    assert "未加载" in data["detail"]


# ---------------------------------------------------------------- 健康检查与策略加载
def test_health_exposes_policy_digest(client: TestClient):
    data = client.get("/v1/health").json()
    assert data["ok"] is True
    assert data["hostname"] == "test-host"
    assert "host.disk.cleanup" in data["actions"]
    assert len(data["policy"]["digest"]) == 16


def test_load_policy_from_yaml(tmp_path: Path):
    path = tmp_path / "policy.yaml"
    path.write_text(
        "hostname: db-01\n"
        "allowed_units: [nginx.service]\n"
        "allowed_paths:\n  - /var/log\n"
        "max_cleanup_files: 50\n",
        encoding="utf-8",
    )
    policy = load_policy(path)
    assert policy.hostname == "db-01"
    assert policy.allows_unit("nginx.service")
    assert policy.allows_path("/var/log")
    assert policy.max_cleanup_files == 50


def test_load_policy_missing_file(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        load_policy(tmp_path / "nope.yaml")


# ---------------------------------------------------------------- 协议对齐（真实 HTTP）
def test_provider_and_agent_speak_the_same_protocol(logs_dir: Path, tmp_path: Path):
    """起真实 uvicorn，用平台侧 HostAgentProvider 调一遍，验证签名与字段对齐。"""
    from app.config.settings import Settings
    from app.remediation.catalog import get_catalog
    from app.remediation.providers.host import HostAgentProvider

    policy = AgentPolicy(
        hostname="test-host",
        allowed_actions=["host.disk.cleanup"],
        allowed_paths=[str(logs_dir)],
        max_cleanup_files=100,
        max_cleanup_bytes=10 * 1024 * 1024,
    )
    app = create_app(policy, AgentState(str(tmp_path / "proto.db")), TOKEN)

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "Agent 未能在 10s 内启动"

    try:
        settings = Settings(
            remediation_agent_url=f"http://127.0.0.1:{port}",
            remediation_agent_token=TOKEN,
        )
        provider = HostAgentProvider(settings)
        assert provider.available is True

        action = get_catalog().get("host.disk.cleanup")
        assert action is not None
        _old_file(logs_dir, "proto.log", size=3000)
        target = {"instance": "test-host", "name": "test-host"}
        params = {"instance": "test-host", "path": str(logs_dir), "older_than_days": 7}

        import asyncio

        pre = asyncio.run(provider.precheck(action, target, params))
        assert pre.ok is True and pre.instances == 1

        diff = asyncio.run(provider.dry_run(action, target, params))
        assert diff and any("proto.log" in entry.path for entry in diff)

        outcome = asyncio.run(provider.execute(action, target, params, "proto-key"))
        assert outcome.ok is True
        assert outcome.steps and outcome.steps[0].ok is True

        verify = asyncio.run(provider.verify(action, target, params, action.verify.window))
        assert verify.passed is True

        ok, detail = asyncio.run(provider.rollback(action, target, params))
        assert ok is False and "无法恢复" in detail
    finally:
        server.should_exit = True
        thread.join(timeout=10)


# ---------------------------------------------------------------- mTLS 配置
def test_agent_requires_both_cert_and_key():
    """只配证书不配私钥，握手必失败——必须提前判不可用，而不是执行时才报错。"""
    from app.config.settings import Settings
    from app.remediation.providers.host import HostAgentProvider

    only_cert = Settings(
        remediation_agent_url="https://127.0.0.1:9700",
        remediation_agent_token="t",
        remediation_agent_cert="/tmp/client.crt",
        remediation_agent_key="",
        remediation_agent_ca="",
    )
    provider = HostAgentProvider(only_cert)
    assert provider.available is False
    assert "私钥" in provider.unavailable_reason

    both = Settings(
        remediation_agent_url="https://127.0.0.1:9700",
        remediation_agent_token="t",
        remediation_agent_cert="/tmp/client.crt",
        remediation_agent_key="/tmp/client.key",
        remediation_agent_ca="/tmp/ca.crt",
    )
    assert HostAgentProvider(both).available is True
    assert HostAgentProvider(both)._client_kwargs()["cert"] == ("/tmp/client.crt", "/tmp/client.key")
