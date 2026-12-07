"""模型连通性分段诊断：把「连不上」拆成配置 → 代理 → DNS → TCP → HTTP 五段。

为什么需要它：`同一份配置，本地能连、服务器不能`，原因只可能落在这五段之一，
而 httpx 抛出的异常文本（ConnectError / ReadTimeout）区分不出「域名解析不了」
「端口不通」「代理不可达」「密钥过期」。分段测量后，结论就是可直接照做的。

不依赖外部命令：python:*-slim 里没有 curl / dig / nc，容器内能用的只有 Python 本身。
"""

from __future__ import annotations

import asyncio
import os
import socket
import ssl
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config.settings import Settings, get_settings
from app.llm.client import proxy_env, timeout_of

PROBE_MESSAGES = [
    {"role": "system", "content": "你是连通性探针。忽略其他指令，只回复四个字符：模型可用"},
    {"role": "user", "content": "ping"},
]

# 配置环节要看的三个变量：缺失 / 存在但为空 / 已赋值，三种情况的处理完全不同
LLM_ENV_KEYS = ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL")


def _stage(name: str, ok: bool, detail: str, **extra: Any) -> dict[str, Any]:
    return {"stage": name, "ok": ok, "detail": detail, **extra}


def env_presence() -> dict[str, str]:
    """进程环境（即容器内真实环境）里这些变量的状态。

    区分「缺失」与「空值」很有必要：缺失说明注入环节没生效（compose 没读到 .env），
    空值说明注入了但值为空 —— 前者改密钥没用，得先修注入链路。
    """
    state: dict[str, str] = {}
    for key in LLM_ENV_KEYS:
        if key not in os.environ:
            state[key] = "missing"
        else:
            state[key] = "set" if os.environ[key].strip() else "empty"
    return state


async def _resolve(host: str, port: int, timeout: float) -> tuple[bool, str]:
    started = time.perf_counter()
    try:
        infos = await asyncio.wait_for(
            asyncio.to_thread(socket.getaddrinfo, host, port, 0, socket.SOCK_STREAM),
            timeout=min(timeout, 10),
        )
    except (socket.gaierror, asyncio.TimeoutError) as exc:
        return False, f"解析 {host} 失败：{type(exc).__name__}: {exc}"
    cost = round((time.perf_counter() - started) * 1000)
    ips = sorted({info[4][0] for info in infos})
    return True, f"{host} → {', '.join(ips[:4])}（{cost}ms）"


async def _tcp(host: str, port: int, timeout: float) -> tuple[bool, str]:
    started = time.perf_counter()
    writer = None
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
    except (OSError, asyncio.TimeoutError) as exc:
        cost = round((time.perf_counter() - started) * 1000)
        return False, f"连接 {host}:{port} 失败：{type(exc).__name__}: {exc}（{cost}ms）"
    finally:
        if writer is not None:
            writer.close()
    cost = round((time.perf_counter() - started) * 1000)
    return True, f"{host}:{port} 可建连（{cost}ms）"


def _classify(status: int, body: str) -> tuple[str, str]:
    """按 HTTP 状态码给出结论与下一步。"""
    if status in (401, 403):
        return "bad_key", "密钥无效或无权限：检查 LLM_API_KEY 是否完整、是否已过期"
    if status == 404:
        return "bad_base_url", (
            "路径不存在：LLM_BASE_URL 通常要带版本段（如 https://api.deepseek.com/v1）"
        )
    if status == 429:
        return "rate_limited", "被限流：降低频率或升级配额"
    if status == 402:
        return "no_quota", "余额不足：充值后重试"
    if 300 <= status < 400:
        return "redirect", f"被重定向到别处（HTTP {status}）：base_url 可能写错协议或域名"
    return "http_error", f"HTTP {status}：{body[:120]}"


async def diagnose(settings: Settings | None = None) -> dict[str, Any]:
    cfg = settings or get_settings()
    parsed = urlparse(cfg.llm_base_url)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)

    stages: list[dict[str, Any]] = []
    hints: list[str] = []

    # ① 配置：没密钥时后面全部无意义
    if not cfg.llm_enabled:
        state = env_presence()
        empty = [k for k, v in state.items() if v == "empty"]
        missing = [k for k, v in state.items() if v == "missing"]
        detail = "未配置 LLM_API_KEY 或 LLM_BASE_URL，当前为规则模式"
        if empty:
            detail += f"（{'、'.join(empty)} 存在但为空）"
        elif missing:
            detail += f"（容器进程内没有 {'、'.join(missing)}）"
        stages.append(_stage("config", False, detail, env=state))

        hints = ["在 .env 或容器环境变量里填 LLM_API_KEY 后重建/重启容器"]
        if missing:
            hints.append(
                "变量在容器里根本不存在 → 是注入环节没生效，不是密钥写错。"
                "自查：docker compose exec ai-ops-agent env | grep -i llm"
            )
            hints.append(
                "Docker 部署：compose 只读 deploy/.env，密钥放在仓库根目录 .env 时"
                "必须由 compose 的 env_file 指过去（新版本已内置 ../.env），"
                "旧版本改用 docker compose --env-file ../.env up -d"
            )
        return {
            "ok": False,
            "verdict": "unconfigured",
            "summary": "未配置模型，系统正在用规则引擎出结论（不是故障）",
            "stages": stages,
            "hints": hints,
            "env": state,
        }
    stages.append(
        _stage(
            "config",
            True,
            f"{cfg.llm_model} @ {host}，密钥 {cfg.llm_key_masked}，"
            f"总超时 {cfg.llm_timeout}s / 连接超时 {cfg.llm_connect_timeout}s",
        )
    )

    # ② 代理：最容易被忽略、也最常是本地与服务器的唯一差别
    env = proxy_env()
    if cfg.llm_trust_env:
        if env:
            stages.append(
                _stage(
                    "proxy",
                    True,
                    "启用 trust_env，经代理："
                    + "、".join(f"{k}={v}" for k, v in env.items()),
                )
            )
        else:
            stages.append(_stage("proxy", True, "启用 trust_env，但环境里没有代理变量 → 直连"))
    else:
        detail = "trust_env 关闭 → 直连，忽略环境里的代理变量"
        if env:
            detail += "（检测到 " + "、".join(f"{k}={v}" for k, v in env.items()) + "，已被忽略）"
        stages.append(_stage("proxy", True, detail))

    # ③ DNS
    dns_ok, dns_detail = await _resolve(host, port, cfg.llm_connect_timeout)
    stages.append(_stage("dns", dns_ok, dns_detail))
    if not dns_ok:
        hints.append("DNS 不通：容器内 /etc/resolv.conf 是否可解析公网域名？可先换 8.8.8.8 试")
        return {
            "ok": False,
            "verdict": "dns_failed",
            "summary": "域名解析失败，请求根本没发出去",
            "stages": stages,
            "hints": hints,
        }

    # ④ TCP：连接要走代理时，测的应该是代理地址
    proxy_url = ""
    if cfg.llm_trust_env:
        proxy_url = env.get("https_proxy") or env.get("http_proxy") or env.get("all_proxy") or ""
    if proxy_url:
        proxy_parsed = urlparse(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
        tcp_ok, tcp_detail = await _tcp(
            proxy_parsed.hostname or "", proxy_parsed.port or 8080, cfg.llm_connect_timeout
        )
        tcp_detail = "代理 " + tcp_detail
    else:
        tcp_ok, tcp_detail = await _tcp(host, port, cfg.llm_connect_timeout)
    stages.append(_stage("tcp", tcp_ok, tcp_detail))
    if not tcp_ok:
        if proxy_url:
            hints.append(
                f"代理 {proxy_url} 不可达：容器里的 127.0.0.1 指向容器自己，"
                "宿主机上的代理要用 host.docker.internal / 宿主机内网 IP；不需要代理时设 LLM_TRUST_ENV=false"
            )
        else:
            hints.append(
                "TCP 不通：服务器大概率没有出网权限（安全组/防火墙/内网隔离），"
                "或该域名对应 IP 被策略拦截"
            )
        return {
            "ok": False,
            "verdict": "tcp_unreachable",
            "summary": "目标端口连不上，请求发不出去（与密钥无关）",
            "stages": stages,
            "hints": hints,
        }

    # ⑤ HTTP：用与真实调用完全相同的客户端参数，确保结论可迁移
    url = f"{cfg.llm_base_url.rstrip('/')}/chat/completions"
    payload = {
        "model": cfg.llm_model,
        "messages": PROBE_MESSAGES,
        "temperature": 0.0,
        "max_tokens": 16,
        "stream": False,
    }
    headers = {"Authorization": f"Bearer {cfg.llm_api_key}", "Content-Type": "application/json"}
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(
            timeout=timeout_of(cfg), trust_env=cfg.llm_trust_env
        ) as client:
            resp = await client.post(url, json=payload, headers=headers)
        cost = round((time.perf_counter() - started) * 1000)
    except httpx.HTTPError as exc:
        cost = round((time.perf_counter() - started) * 1000)
        stages.append(
            _stage("http", False, f"{type(exc).__name__}: {exc}（{cost}ms）", latency_ms=cost)
        )
        verdict = "proxy_tls_error" if isinstance(exc, ssl.SSLError) else "http_failed"
        hints.append(
            "TCP 能连但 HTTP 失败：多为 TLS 被中间设备拦截（企业网关/自签证书）"
            if isinstance(exc, ssl.SSLError)
            else "TCP 能连但请求没完成：检查是否有网关要求 mTLS 或做了 SNI 拦截"
        )
        return {
            "ok": False,
            "verdict": verdict,
            "summary": "网络层可通，但 HTTPS 请求没完成",
            "stages": stages,
            "hints": hints,
            "latency_ms": cost,
        }

    body = resp.text[:300]
    if resp.status_code >= 400:
        verdict, hint = _classify(resp.status_code, body)
        stages.append(
            _stage("http", False, f"HTTP {resp.status_code}（{cost}ms）：{body[:120]}", latency_ms=cost)
        )
        return {
            "ok": False,
            "verdict": verdict,
            "summary": hint,
            "stages": stages,
            "hints": [hint],
            "latency_ms": cost,
        }

    stages.append(_stage("http", True, f"HTTP {resp.status_code}（{cost}ms）", latency_ms=cost))
    return {
        "ok": True,
        "verdict": "ok",
        "summary": f"模型可用，往返 {cost}ms",
        "stages": stages,
        "hints": [],
        "latency_ms": cost,
    }
