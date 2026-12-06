"""控制台静态产物：没打进镜像时必须能被立刻发现，而不是静默返回提示页。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.main import app


@pytest.fixture()
def client() -> TestClient:
    return TestClient(app)


def test_healthz_exposes_console_status(client):
    """/healthz 一眼看出控制台在不在，不用去翻容器文件系统。"""
    body = client.get("/healthz").json()
    console = body["console"]
    assert set(console) == {"built", "path", "assets"}
    assert console["path"].replace("\\", "/").endswith("frontend/dist")


def test_fallback_page_tells_how_to_rebuild(client, tmp_path, monkeypatch):
    """产物缺失时给出的说明必须指向「重建镜像」，而不是让人去改代码。"""
    monkeypatch.setattr(main_module, "CONSOLE_DIST", tmp_path / "missing")
    resp = client.get("/")
    assert resp.status_code == 200
    assert "docker compose build --no-cache" in resp.text
    assert "console.built" in resp.text


def test_missing_console_marks_deep_link_unavailable(client, tmp_path, monkeypatch):
    monkeypatch.setattr(main_module, "CONSOLE_DIST", tmp_path / "missing")
    resp = client.get("/remediation")
    assert resp.status_code == 503
    assert "控制台前端" in resp.text


def test_root_serves_built_console(client):
    if not (main_module.CONSOLE_DIST / "index.html").exists():
        pytest.skip("本地未构建前端产物")
    resp = client.get("/")
    assert resp.status_code == 200
    assert 'id="app"' in resp.text


def test_deep_link_falls_back_to_console(client):
    if not (main_module.CONSOLE_DIST / "index.html").exists():
        pytest.skip("本地未构建前端产物")
    # 把 /remediation?id=xxx 直接发给同事时要能打开控制台
    resp = client.get("/remediation")
    assert resp.status_code == 200
    assert 'id="app"' in resp.text


def test_api_and_assets_are_not_swallowed_by_fallback(client):
    # 兜底路由不能把真实的 404 变成 200 的 HTML
    assert client.get("/api/v1/does-not-exist").status_code == 404
    assert client.get("/assets/does-not-exist.js").status_code == 404
    assert client.get("/favicon.ico").status_code == 404
