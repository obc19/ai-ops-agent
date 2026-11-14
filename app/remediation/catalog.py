"""动作目录：从 ``config/actions.yaml`` 装载动作，并做风险定级。

风险定级口径（DESIGN §6.2）——**不用单一打分，用四要素取最大值 + 可逆性修正**：

    base = max(动作固有风险, 环境放大器, 半径放大器)
    risk = base + (1 if 无 undo else 0) - (1 if 环境为 staging/dev else 0)

这样任何一个要素变差都不会被其他项"平均掉"，且结论能用人话解释。
"""

from __future__ import annotations

from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Iterable

import yaml

from app.models.enums import RiskLevel
from app.models.remediation import ActionSpec, RiskAssessment
from app.utils.logging import get_logger

logger = get_logger(__name__)

ENV_AMPLIFIER = {"prod": 1, "production": 1, "staging": 0, "pre": 0, "dev": -1, "test": -1}
RADIUS_AMPLIFIER = {"instance": 0, "service": 1, "namespace": 1, "cluster": 2}

RADIUS_TEXT = {
    "instance": "单个实例",
    "service": "整个服务",
    "namespace": "整个命名空间",
    "cluster": "整个集群",
}


class ActionCatalog:
    """动作白名单 + 拦截清单；所有执行都必须先过这里。"""

    def __init__(
        self,
        actions: Iterable[ActionSpec] = (),
        blocked: Iterable[str] = (),
        source: str = "default",
        warnings: list[str] | None = None,
    ) -> None:
        self._actions: dict[str, ActionSpec] = {a.id: a for a in actions}
        self._blocked: list[str] = [b for b in blocked if b]
        self.source = source
        self.warnings = warnings or []

    # ---------- 加载 ----------
    @classmethod
    def load(cls, path: Path | None) -> "ActionCatalog":
        if path is None or not Path(path).is_file():
            logger.warning("未找到动作目录（%s），所有动作都将不可用", path)
            return cls(source="empty")

        try:
            payload = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            logger.error("动作目录解析失败，处置能力不可用：%s（%s）", path, exc)
            return cls(source=f"invalid（{exc}）", warnings=[str(exc)])

        actions: list[ActionSpec] = []
        warnings: list[str] = []
        seen: set[str] = set()
        for raw in payload.get("actions") or []:
            if not isinstance(raw, dict) or not raw.get("id"):
                warnings.append(f"动作缺少 id，已跳过：{raw!r}"[:120])
                continue
            try:
                spec = ActionSpec.model_validate(raw)
            except Exception as exc:  # noqa: BLE001 - 单条配错不影响其余动作
                warnings.append(f"动作 {raw.get('id')} 解析失败：{exc}"[:160])
                continue
            if spec.id in seen:
                warnings.append(f"动作 {spec.id} 重复定义，后者被忽略")
                continue
            seen.add(spec.id)
            actions.append(spec)

        blocked = [str(x) for x in (payload.get("blocked") or [])]
        if warnings:
            logger.warning("动作目录存在问题：%s", "；".join(warnings))
        logger.info(
            "动作目录已加载：%d 个动作，%d 条拦截规则（来源 %s）",
            len(actions),
            len(blocked),
            path,
        )
        return cls(actions, blocked, source=str(path), warnings=warnings)

    # ---------- 查询 ----------
    def get(self, action_id: str) -> ActionSpec | None:
        return self._actions.get(action_id)

    def list(self) -> list[ActionSpec]:
        return list(self._actions.values())

    def is_blocked(self, action_id: str) -> str:
        """命中拦截清单则返回匹配到的模式，否则空串。"""
        for pattern in self._blocked:
            if pattern == action_id or fnmatch(action_id, pattern):
                return pattern
        return ""

    def match(self, anomaly) -> ActionSpec | None:
        """按异常匹配动作；命中多个时取风险最低的（先试轻的）。"""
        candidates = [a for a in self._actions.values() if a.matched_by(anomaly)]
        if not candidates:
            return None
        candidates.sort(key=lambda a: (a.intrinsic_risk, a.id))
        return candidates[0]

    # ---------- 风险定级 ----------
    def assess(
        self,
        action: ActionSpec,
        *,
        env: str = "prod",
        target: str = "",
        instances: int = 1,
    ) -> RiskAssessment:
        env_key = (env or "prod").lower()
        env_amp = ENV_AMPLIFIER.get(env_key, 1)
        radius_amp = RADIUS_AMPLIFIER.get(action.radius, 1)

        base = max(action.intrinsic_risk, env_amp, radius_amp)
        factors = {
            "intrinsic": action.intrinsic_risk,
            "env": env_amp,
            "radius": radius_amp,
        }
        score = base
        notes: list[str] = []
        if not (action.reversible and action.undo):
            score += 1
            notes.append("缺少可执行的回滚路径")
        if env_amp < 0:
            score -= 1
            notes.append(f"{env_key} 环境风险下调")
        if instances > 1:
            # 多实例同动属于"半径放大器"的人工补充：不升级到 L3，但至少 L2
            score = max(score, 2)
            notes.append(f"本次影响 {instances} 个实例")

        level = RiskLevel.from_rank(score)
        reason = self._reason(action, level, env_key, target, notes)
        return RiskAssessment(level=level, reason=reason, factors=factors, env=env_key)

    @staticmethod
    def _reason(
        action: ActionSpec, level: RiskLevel, env: str, target: str, notes: list[str]
    ) -> str:
        radius = RADIUS_TEXT.get(action.radius, action.radius)
        head = f"该动作会在 {env} 对{(' ' + target) if target else ''}执行「{action.display_name}」，影响{radius}"
        tail = f"，属{level.label}"
        if notes:
            tail += f"（{'；'.join(notes)}）"
        return head + tail

    def to_public(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "warnings": self.warnings,
            "action_count": len(self._actions),
            "blocked": list(self._blocked),
            "actions": [
                {
                    "id": a.id,
                    "name": a.display_name,
                    "channel": a.channel.value,
                    "intrinsic_risk": a.intrinsic_risk,
                    "reversible": a.reversible,
                    "undo": a.undo,
                    "radius": a.radius,
                    "requires_approval": a.requires_approval,
                    "params": {k: v.model_dump() for k, v in a.params.items()},
                    "verify": a.verify.model_dump(),
                }
                for a in sorted(self._actions.values(), key=lambda x: (x.channel, x.id))
            ],
        }


_catalog: ActionCatalog | None = None
_catalog_key: tuple[str, float] | None = None


def get_catalog(path: Path | None = None) -> ActionCatalog:
    """按文件 mtime 缓存；改 actions.yaml 无需重启。"""
    global _catalog, _catalog_key
    if path is None:
        from app.config.settings import get_settings

        path = get_settings().actions_path
    key = (str(path), Path(path).stat().st_mtime if Path(path).is_file() else 0.0)
    if _catalog is None or _catalog_key != key:
        _catalog = ActionCatalog.load(Path(path) if Path(path).is_file() else None)
        _catalog_key = key
    return _catalog


def reset_catalog() -> None:
    global _catalog, _catalog_key
    _catalog = None
    _catalog_key = None
