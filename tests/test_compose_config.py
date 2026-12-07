"""compose 的配置注入回归：防止「.env 里填了密钥，容器里却没有」再发生。

背景：deploy/docker-compose.yml 曾把用户配置写成 ``${LLM_API_KEY:-}`` 这种插值。
compose 的插值只从「compose 文件所在目录」的 .env 取值，在 deploy/ 下执行时
仓库根目录的 .env 完全读不到 → 插值退化成空串；而 environment 的优先级高于
env_file，这个空串还会**反过来覆盖** env_file 注入的正确值。
表现就是：用户明明填了 LLM_API_KEY，容器里却是空，系统一直报「未配置模型」。
"""

from __future__ import annotations

from pathlib import Path

import yaml

COMPOSE = Path(__file__).resolve().parents[1] / "deploy" / "docker-compose.yml"

# 这些属于用户配置，必须由 .env 提供。一旦出现在 environment 里，
# 它的空默认值就会把 .env 覆盖成空（AUTH_TOKEN 被覆盖还会导致鉴权全放行）。
USER_CONFIG_KEYS = {
    "LLM_API_KEY",
    "LLM_BASE_URL",
    "LLM_MODEL",
    "LLM_TRUST_ENV",
    "AUTH_TOKEN",
    "OPERATOR_TOKEN",
    "VIEWER_TOKEN",
    "MOCK_MODE",
    "PROMETHEUS_URL",
    "ELASTICSEARCH_URL",
    "FEISHU_WEBHOOK",
    "DINGTALK_WEBHOOK",
    "ALERT_WEBHOOK_URL",
    "SMTP_HOST",
    "SMTP_PASSWORD",
}


def _service() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]["ai-ops-agent"]


def _env_map() -> dict:
    env = _service().get("environment") or {}
    if isinstance(env, list):  # KEY=VALUE 列表写法
        return dict(item.split("=", 1) for item in env)
    return env


def test_env_file_points_to_repo_root_env():
    """env_file 按路径读取，与工作目录无关 —— 这是根目录 .env 能被读到的唯一可靠方式。"""
    entries = _service()["env_file"]
    paths = [e if isinstance(e, str) else e.get("path") for e in entries]
    assert "../.env" in paths


def test_env_file_is_optional_so_fresh_clone_still_starts():
    """没有 .env 时也要能起来（默认 mock 模式），否则 clone 后第一条命令就失败。"""
    for entry in _service()["env_file"]:
        if isinstance(entry, dict) and entry.get("path") == "../.env":
            assert entry.get("required") is False


def test_environment_does_not_clobber_user_config():
    clobbered = set(_env_map()) & USER_CONFIG_KEYS
    assert not clobbered, f"这些项会被 compose 的空默认值覆盖: {sorted(clobbered)}"


def test_environment_has_no_interpolation():
    """environment 里出现 ${...} 说明值来自错误目录的 .env，必然与 env_file 打架。

    在 deploy/ 下执行时根目录 .env 读不到，插值会一律退化成空串。
    """
    offenders = [k for k, v in _env_map().items() if isinstance(v, str) and "${" in v]
    assert not offenders, f"environment 里不应再有插值: {offenders}"


def test_port_mapping_matches_container_port():
    """容器监听端口与宿主机映射必须一致，否则页面与健康检查全错位。"""
    svc = _service()
    (mapping,) = svc["ports"]
    host, container = mapping.split(":")
    assert container == svc["environment"]["PORT"], mapping
    assert host == container, mapping
