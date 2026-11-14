"""分级告警路由：按 severity 决定「谁被打扰、多快、能不能自动动手」。

与旧实现（全局 ``alert_channels`` 一份列表打所有级别）的区别：
- 渠道选择下沉到配置（``config/routing.yaml``），改路由不用改代码；
- 每级附带响应时限、重复通知间隔、升级时限与是否允许自动处置；
- 名字对不上时**回到全局渠道**，绝不出现"配置写错导致没人被通知"。

坑位说明：``phone`` / ``im_group_at_all`` 这类"业务语义名"不能直接当渠道用，
必须先展开成真实渠道再与已配置能力取交集，否则 P0 会静默丢通知。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from app.config.settings import Settings, get_settings
from app.models.enums import Severity
from app.utils.logging import get_logger

logger = get_logger(__name__)

# 业务语义名 → 真实渠道（取交集后仍为空则回退全局渠道）
CHANNEL_ALIASES: dict[str, tuple[str, ...]] = {
    "im_group_at_oncall": ("feishu", "dingtalk"),
    "im_group_at_all": ("feishu", "dingtalk"),
    "web_banner": ("web",),
    "web": ("web",),
    "phone": ("phone",),
    "sms": ("phone",),
    "email": ("email",),
    "webhook": ("webhook",),
    "daily_digest": (),          # 日报不是推送渠道，仅作元信息
}

# 控制台内展示：无外部地址也算送达（告警确实出现在工作台）
VIRTUAL_CHANNELS = {"web"}

_WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


@dataclass(frozen=True)
class RoutingRule:
    severity: Severity
    channels: tuple[str, ...] = ()
    responders: tuple[str, ...] = ()
    ack_sla_minutes: int = 15
    repeat_minutes: int = 15
    escalate_after_minutes: int = 30
    allow_auto_remediation: bool = True

    def to_public(self) -> dict[str, Any]:
        return {
            "severity": self.severity.value,
            "channels": list(self.channels),
            "responders": list(self.responders),
            "ack_sla_minutes": self.ack_sla_minutes,
            "repeat_minutes": self.repeat_minutes,
            "escalate_after_minutes": self.escalate_after_minutes,
            "allow_auto_remediation": self.allow_auto_remediation,
        }


DEFAULT_RULES: dict[Severity, RoutingRule] = {
    Severity.P0: RoutingRule(
        Severity.P0,
        channels=("im_group_at_all", "phone", "web_banner"),
        responders=("primary_oncall", "backup_oncall", "manager"),
        ack_sla_minutes=5,
        repeat_minutes=5,
        escalate_after_minutes=15,
        allow_auto_remediation=True,
    ),
    Severity.P1: RoutingRule(
        Severity.P1,
        channels=("im_group_at_oncall", "web"),
        responders=("primary_oncall",),
        ack_sla_minutes=15,
        repeat_minutes=15,
        escalate_after_minutes=30,
        allow_auto_remediation=True,
    ),
    Severity.P2: RoutingRule(
        Severity.P2,
        channels=("web", "daily_digest"),
        responders=("module_owner",),
        ack_sla_minutes=240,
        repeat_minutes=0,
        escalate_after_minutes=0,
        allow_auto_remediation=False,
    ),
}


class RoutingTable:
    """路由表：默认值兜底，配置文件覆盖单级。"""

    def __init__(
        self,
        rules: dict[Severity, RoutingRule] | None = None,
        source: str = "default",
        warnings: list[str] | None = None,
    ) -> None:
        self.rules = dict(DEFAULT_RULES)
        if rules:
            self.rules.update(rules)
        self.source = source
        self.warnings = warnings or []

    # ---------- 加载 ----------
    @classmethod
    def load(cls, path: Path | None, settings: Settings | None = None) -> "RoutingTable":
        if path is None or not Path(path).is_file():
            return cls(source="default")
        try:
            payload = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            logger.error("路由配置解析失败，使用默认路由：%s（%s）", path, exc)
            return cls(source=f"default（{path} 解析失败）", warnings=[str(exc)])

        body = payload.get("routing") or payload
        rules: dict[Severity, RoutingRule] = {}
        warnings: list[str] = []
        for key, raw in (body or {}).items():
            sev = _as_severity(key)
            if sev is None:
                warnings.append(f"未知级别：{key}")
                continue
            if not isinstance(raw, dict):
                warnings.append(f"{key} 的配置不是映射，已忽略")
                continue
            base = DEFAULT_RULES[sev]
            rules[sev] = RoutingRule(
                severity=sev,
                channels=tuple(_as_list(raw.get("channels", base.channels))),
                responders=tuple(_as_list(raw.get("responders", base.responders))),
                ack_sla_minutes=_as_int(
                    raw.get("ack_sla_minutes"), base.ack_sla_minutes
                ),
                repeat_minutes=_as_int(raw.get("repeat_minutes"), base.repeat_minutes),
                escalate_after_minutes=_as_int(
                    raw.get("escalate_after_minutes"), base.escalate_after_minutes
                ),
                allow_auto_remediation=bool(
                    raw.get("allow_auto_remediation", base.allow_auto_remediation)
                ),
            )
        if warnings:
            logger.warning("路由配置存在问题：%s", "；".join(warnings))
        return cls(rules, source=str(path), warnings=warnings)

    # ---------- 查询 ----------
    def rule(self, severity: Severity) -> RoutingRule:
        return self.rules.get(severity, DEFAULT_RULES[Severity.P1])

    def expand(self, severity: Severity) -> list[str]:
        """展开语义别名，不做可用性过滤（便于 /routing 展示真实意图）。"""
        out: list[str] = []
        for name in self.rule(severity).channels:
            targets = CHANNEL_ALIASES.get(name, (name,))
            for target in targets:
                if target and target not in out:
                    out.append(target)
        return out

    def resolve_channels(self, severity: Severity, settings: Settings) -> list[str]:
        """展开 → 与已配置渠道取交集 → 空则回退全局配置（fail-safe）。"""
        configured = {c.strip() for c in settings.alert_channels.split(",") if c.strip()}
        available = configured | VIRTUAL_CHANNELS
        if settings.phone_webhook:
            available.add("phone")
        picked = [c for c in self.expand(severity) if c in available]
        if not picked:
            logger.warning(
                "%s 的路由渠道均未配置，回退全局渠道：%s", severity.value, sorted(configured)
            )
            picked = sorted(configured) or ["web"]
        return picked

    def allows_auto(self, severity: Severity) -> bool:
        return self.rule(severity).allow_auto_remediation

    def to_public(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "warnings": self.warnings,
            "rules": [self.rule(s).to_public() | {"effective_channels": self.expand(s)}
                      for s in (Severity.P0, Severity.P1, Severity.P2)],
        }


def _as_severity(key: Any) -> Severity | None:
    try:
        return Severity(str(key).upper())
    except ValueError:
        return None


def _as_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return []


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ---------- 冻结期 ----------
def _parse_window(text: str) -> tuple[int, int, int, int, int] | None:
    """解析 ``Sat 00:00-24:00``；解析不了返回 None（宁可放行，不误锁生产）。"""
    parts = text.replace("：", ":").split()
    if len(parts) != 2:
        return None
    day = _WEEKDAYS.get(parts[0][:3].lower())
    if day is None:
        return None
    span = parts[1].split("-")
    if len(span) != 2:
        return None
    try:
        sh, sm = (int(x) for x in span[0].split(":"))
        eh, em = (int(x) for x in span[1].split(":"))
    except ValueError:
        return None
    return day, sh, sm, eh, em


def active_freeze_window(settings: Settings, now: datetime | None = None) -> str:
    """返回命中的冻结期原文；未命中返回空串。"""
    moment = now or datetime.now()
    for text in settings.freeze_windows:
        parsed = _parse_window(text)
        if parsed is None:
            continue
        day, sh, sm, eh, em = parsed
        if moment.weekday() != day:
            continue
        current = moment.hour * 60 + moment.minute
        if sh * 60 + sm <= current < eh * 60 + em:
            return text
    return ""


_routing: RoutingTable | None = None
_routing_key: tuple[str, float] | None = None


def get_routing(settings: Settings | None = None) -> RoutingTable:
    """按文件 mtime 缓存，改配置无需重启。"""
    global _routing, _routing_key
    cfg = settings or get_settings()
    path = cfg.routing_path
    key = (str(path), path.stat().st_mtime if path.is_file() else 0.0)
    if _routing is None or _routing_key != key:
        _routing = RoutingTable.load(path if path.is_file() else None, cfg)
        _routing_key = key
        logger.info("路由表已加载：%s（来源 %s）", len(_routing.rules), _routing.source)
    return _routing


def reset_routing() -> None:
    global _routing, _routing_key
    _routing = None
    _routing_key = None


@dataclass
class EscalationPlan:
    """留档：某条告警按路由应该多快被响应、超时该找谁。"""

    rule: RoutingRule = field(default_factory=lambda: DEFAULT_RULES[Severity.P1])
    freeze_window: str = ""

    def to_public(self) -> dict[str, Any]:
        return self.rule.to_public() | {"freeze_window": self.freeze_window}
