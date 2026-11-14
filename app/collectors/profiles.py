"""Prometheus 指标组（metric profile）：把"查什么指标"从代码搬到配置。

背景（DESIGN §9.3）：原实现把查询写死在 ``queries.METRIC_QUERIES``，且以 ``pod`` 为主键，
接传统服务器时 target 会全部退化成 ``unknown``。profile 化之后：
- 新增一类负载（node / mysql / redis / jmx …）只加一个 YAML；
- target 主键可配（instance / nodename / pod），云原生与传统服务器共用同一套检测；
- 每个指标可声明阈值与动作提示，检测与处置由此对齐。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from app.config.settings import Settings, get_settings
from app.utils.logging import get_logger

logger = get_logger(__name__)


class MetricQuery(BaseModel):
    metric: str
    query: str
    unit: str = ""
    threshold: dict[str, float] = Field(default_factory=dict)
    action_hint: str = ""
    description: str = ""


class MetricProfile(BaseModel):
    profile: str
    selector: str = ""                     # 例如 job="node"，用于限定该组 target
    target_keys: list[str] = Field(default_factory=lambda: ["instance"])
    queries: list[MetricQuery] = Field(default_factory=list)

    def label_of(self, labels: dict[str, str]) -> str:
        """按 target_keys 顺序取第一个非空标签作为对象名。"""
        for key in self.target_keys:
            value = labels.get(key)
            if value:
                return value
        return "unknown"


def load_profiles(root: Path | None) -> list[MetricProfile]:
    if root is None or not Path(root).is_dir():
        return []
    profiles: list[MetricProfile] = []
    for path in sorted(Path(root).glob("*.yaml")):
        try:
            payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            logger.error("指标组解析失败，已跳过 %s：%s", path, exc)
            continue
        if not isinstance(payload, dict):
            logger.error("指标组格式不正确（应为映射），已跳过 %s", path)
            continue
        # 两种写法都支持：① 顶层直接是 profile 主体；② 包一层 profile: {...}
        if isinstance(payload.get("profile"), dict):
            body = payload["profile"]
        else:
            body = payload
        try:
            model = MetricProfile.model_validate(body)
        except Exception as exc:  # noqa: BLE001
            logger.error("指标组字段不合法，已跳过 %s：%s", path, exc)
            continue
        if not model.queries:
            logger.warning("指标组 %s 没有任何查询，已跳过", path)
            continue
        profiles.append(model)
    if profiles:
        logger.info(
            "指标组已加载：%s",
            ", ".join(f"{p.profile}({len(p.queries)})" for p in profiles),
        )
    return profiles


_profiles: list[MetricProfile] | None = None
_key: tuple[str, float] | None = None


def get_profiles(settings: Settings | None = None) -> list[MetricProfile]:
    global _profiles, _key
    cfg = settings or get_settings()
    root = cfg.profiles_root
    key = (str(root), root.stat().st_mtime if root.is_dir() else 0.0)
    if _profiles is None or _key != key:
        _profiles = load_profiles(root if root.is_dir() else None)
        _key = key
    return _profiles


def reset_profiles() -> None:
    global _profiles, _key
    _profiles = None
    _key = None


def all_queries(settings: Settings | None = None) -> list[tuple[MetricProfile, MetricQuery]]:
    return [(p, q) for p in get_profiles(settings) for q in p.queries]


def find_query(metric: str, settings: Settings | None = None) -> tuple[MetricProfile, MetricQuery] | None:
    """按指标名反查所属 profile —— 对话里只允许"模板 + 参数"，不允许自由拼 PromQL。"""
    for profile in get_profiles(settings):
        for query in profile.queries:
            if query.metric == metric:
                return profile, query
    return None


def substitute(query: str, params: dict[str, str]) -> str:
    """把模板里的 ``{instance}`` / ``{job}`` 等占位符换成参数值。

    只允许替换白名单占位符，且值做最小字符集校验（防注入 PromQL 聚合语法）。
    """
    out = query
    for key, value in params.items():
        if not key.isidentifier():
            continue
        safe = "".join(ch for ch in str(value) if ch.isalnum() or ch in "-._:/*")
        out = out.replace("{" + key + "}", safe)
    return out


def to_public(settings: Settings | None = None) -> dict[str, Any]:
    profiles = get_profiles(settings)
    return {
        "count": len(profiles),
        "profiles": [
            {
                "profile": p.profile,
                "selector": p.selector,
                "target_keys": p.target_keys,
                "metrics": [
                    {
                        "metric": q.metric,
                        "unit": q.unit,
                        "threshold": q.threshold,
                        "action_hint": q.action_hint,
                    }
                    for q in p.queries
                ],
            }
            for p in profiles
        ],
    }
