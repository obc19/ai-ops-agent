"""模型连通性诊断与代理继承的回归用例。

背景：同一份 .env，本地能连模型、服务器连不上。原因基本落在
「继承了一个不可达的代理」或「没有出网权限」这两处，而 httpx 的报错看不出区别。
这里用真实本地 HTTP 服务 + 真实本地端口验证每一段的判定。
"""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest

from app.config.settings import Settings
from app.llm.client import chat_text, proxy_env
from app.llm.diagnose import diagnose, env_presence

LLM_KEYS = ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL")

CONFIG = {"status": 200, "body": {"choices": [{"message": {"content": "模型可用"}}]}}


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 - 标准库命名
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        payload = json.dumps(CONFIG["body"]).encode()
        self.send_response(CONFIG["status"])
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args) -> None:  # 静音测试输出
        return


@pytest.fixture()
def fake_llm():
    server = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    CONFIG["status"] = 200
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        server.server_close()


def _settings(base_url: str, **kwargs) -> Settings:
    return Settings(
        llm_api_key="sk-test-1234",
        llm_base_url=base_url,
        llm_timeout=5.0,
        llm_connect_timeout=1.0,
        **kwargs,
    )


def _stage(result: dict, name: str) -> dict:
    return next(s for s in result["stages"] if s["stage"] == name)


def test_unconfigured_returns_rule_mode_hint():
    result = asyncio.run(diagnose(Settings(llm_api_key="", llm_base_url="https://x/v1")))
    assert result["verdict"] == "unconfigured"
    assert result["ok"] is False
    assert _stage(result, "config")["ok"] is False


def test_unconfigured_points_at_injection_not_at_the_key(monkeypatch):
    """「.env 里明明填了，容器却报未配置」是注入链路断了，提示必须指向 env_file。

    否则用户只会反复换密钥 —— 而密钥从没进过容器。
    """
    for key in LLM_KEYS:
        monkeypatch.delenv(key, raising=False)
    result = asyncio.run(diagnose(Settings(llm_api_key="", llm_base_url="https://x/v1")))
    assert result["env"]["LLM_API_KEY"] == "missing"
    joined = " ".join(result["hints"])
    assert "env_file" in joined
    assert "env | grep -i llm" in joined


def test_empty_env_is_distinguished_from_missing(monkeypatch):
    """空值 vs 缺失：一个是要改值，一个是要先修注入。"""
    monkeypatch.setenv("LLM_API_KEY", "   ")
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    presence = env_presence()
    assert presence["LLM_API_KEY"] == "empty"
    assert presence["LLM_BASE_URL"] == "missing"

    result = asyncio.run(diagnose(Settings(llm_api_key="", llm_base_url="https://x/v1")))
    assert "存在但为空" in _stage(result, "config")["detail"]


def test_ok_when_every_stage_passes(fake_llm):
    result = asyncio.run(diagnose(_settings(fake_llm)))
    assert result["ok"] is True, result
    assert result["verdict"] == "ok"
    # 五段都要有结论，缺一段说明诊断本身不可信
    assert [s["stage"] for s in result["stages"]] == ["config", "proxy", "dns", "tcp", "http"]


def test_closed_port_is_classified_as_tcp_unreachable():
    result = asyncio.run(diagnose(_settings("http://127.0.0.1:9/v1")))
    assert result["verdict"] == "tcp_unreachable"
    assert _stage(result, "dns")["ok"] is True  # IP 不需要解析也能过
    assert _stage(result, "tcp")["ok"] is False
    # 端口不通时不该有 http 段，避免把「没发出去」误读成「密钥错了」
    assert all(s["stage"] != "http" for s in result["stages"])


def test_bad_key_is_distinguished_from_network(fake_llm):
    CONFIG["status"] = 401
    CONFIG["body"] = {"error": {"message": "Authentication Fails"}}
    result = asyncio.run(diagnose(_settings(fake_llm)))
    assert result["verdict"] == "bad_key"
    assert _stage(result, "tcp")["ok"] is True


def test_wrong_base_url_path_is_reported(fake_llm):
    CONFIG["status"] = 404
    CONFIG["body"] = {"detail": "Not Found"}
    result = asyncio.run(diagnose(_settings(fake_llm)))
    assert result["verdict"] == "bad_base_url"


def test_unreachable_proxy_is_named_in_hint(monkeypatch):
    """容器里 127.0.0.1 是容器自己：继承宿主机代理地址必然连不上。"""
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    result = asyncio.run(diagnose(_settings("https://api.deepseek.com/v1", llm_trust_env=True)))
    assert result["verdict"] == "tcp_unreachable"
    joined = " ".join(result["hints"])
    assert "127.0.0.1" in joined and "容器" in joined


def test_proxy_is_ignored_by_default(monkeypatch, fake_llm):
    """默认直连：环境里就算有代理，也不该影响模型请求。"""
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
    result = asyncio.run(diagnose(_settings(fake_llm)))
    assert result["ok"] is True, result
    assert "已被忽略" in _stage(result, "proxy")["detail"]


def test_proxy_env_reads_both_cases(monkeypatch):
    monkeypatch.delenv("http_proxy", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://10.0.0.5:3128")
    assert proxy_env().get("http_proxy") == "http://10.0.0.5:3128"


def test_chat_text_passes_trust_env_and_split_timeout(monkeypatch):
    """真正发请求的客户端必须和诊断用同一套参数，否则诊断结论不可迁移。"""
    captured: dict = {}

    class _FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    reply = asyncio.run(chat_text([{"role": "user", "content": "hi"}], settings=_settings("http://x/v1")))
    assert reply == "ok"
    assert captured["trust_env"] is False
    assert captured["timeout"].connect == 1.0
