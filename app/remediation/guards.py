"""13 条护栏：任何一条不放行，就降级（审批 / 仅建议）或直接拒绝。

设计要点：
- 护栏是**纯函数 + 上下文**，不碰网络、不写库，便于单测与审计复算；
- 每条护栏都给出 ``effect``，由决策层取"最严重"的那个，而不是简单布尔与；
- 宁可降级也不放行：``blocked > approval > suggest``。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from app.config.settings import Settings
from app.models.diagnosis import DiagnosisReport
from app.models.enums import Severity
from app.models.events import AnomalyEvent
from app.models.remediation import ActionSpec, DiffEntry
from app.remediation.catalog import ActionCatalog

EFFECT_RANK = {"blocked": 3, "approval": 2, "suggest": 1, "": 0}


@dataclass
class GuardContext:
    settings: Settings
    catalog: ActionCatalog
    action: ActionSpec
    params: dict[str, Any] = field(default_factory=dict)
    target: dict[str, Any] = field(default_factory=dict)
    report: DiagnosisReport | None = None
    anomaly: AnomalyEvent | None = None
    severity: Severity = Severity.P1
    env: str = "prod"
    instances: int = 1
    recent_same_target: int = 0
    inflight: int = 0
    duplicate_of: str = ""
    diff: list[DiffEntry] | None = None
    provider_available: bool = True
    provider_detail: str = ""
    provider_dual_sign: bool = False
    freeze_window: str = ""
    #: 熔断开关：服务层判定（enabled 或 shadow 都视为"可评估"，真正执行另有闸门）
    kill_switch_open: bool = True

    @property
    def target_name(self) -> str:
        return str(self.target.get("name") or self.target.get("instance") or "")


@dataclass
class GuardResult:
    name: str
    ok: bool
    detail: str = ""
    effect: str = "blocked"

    def to_public(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail, "effect": self.effect}


def _ok(name: str) -> GuardResult:
    return GuardResult(name=name, ok=True)


def guard_action_whitelist(ctx: GuardContext) -> GuardResult:
    name = "动作白名单"
    if ctx.catalog.get(ctx.action.id) is None:
        return GuardResult(name, False, f"动作 {ctx.action.id} 未在目录中注册")
    blocked_by = ctx.catalog.is_blocked(ctx.action.id)
    if blocked_by:
        return GuardResult(
            name, False, f"动作 {ctx.action.id} 命中拦截规则 `{blocked_by}`，永不自动执行"
        )
    return _ok(name)


def guard_param_validation(ctx: GuardContext) -> GuardResult:
    name = "参数校验"
    errors = ctx.action.validate_params(ctx.params)
    if errors:
        return GuardResult(name, False, "；".join(errors))
    return _ok(name)


def guard_blast_radius(ctx: GuardContext) -> GuardResult:
    name = "爆炸半径"
    limit = ctx.settings.remediation_max_blast_radius
    if ctx.instances > limit:
        return GuardResult(
            name,
            False,
            f"本次影响 {ctx.instances} 个实例，超过上限 {limit}，需人工确认",
            effect="approval",
        )
    if ctx.action.radius == "cluster":
        return GuardResult(name, False, "集群级动作不允许自动执行", effect="approval")
    return _ok(name)


def guard_rate_limit(ctx: GuardContext) -> GuardResult:
    name = "速率与并发"
    if ctx.recent_same_target > 0:
        return GuardResult(
            name,
            False,
            f"同一目标在 {ctx.settings.remediation_cooldown}s 冷却期内已处置过，拒绝重复执行",
        )
    if ctx.inflight >= ctx.settings.remediation_max_concurrent:
        return GuardResult(
            name, False, f"并发处置已达上限 {ctx.settings.remediation_max_concurrent}，稍后重试"
        )
    return _ok(name)


def guard_change_window(ctx: GuardContext) -> GuardResult:
    name = "变更窗口"
    if ctx.freeze_window:
        return GuardResult(
            name, False, f"当前处于冻结期（{ctx.freeze_window}），自动执行降级为审批",
            effect="approval",
        )
    return _ok(name)


def guard_preconditions(ctx: GuardContext) -> GuardResult:
    name = "前置校验"
    ctx_extra = (ctx.anomaly.context if ctx.anomaly else {}) or {}
    if ctx_extra.get("rollout_in_progress"):
        return GuardResult(name, False, "目标服务正在发布中，处置会与发布冲突", effect="approval")
    if ctx_extra.get("maintenance"):
        return GuardResult(name, False, "目标处于计划维护窗口，跳过自动处置", effect="suggest")
    if not ctx.target_name:
        return GuardResult(name, False, "缺少执行目标")
    return _ok(name)


def guard_least_privilege(ctx: GuardContext) -> GuardResult:
    name = "最小权限"
    if not ctx.provider_available:
        return GuardResult(
            name,
            False,
            ctx.provider_detail or f"通道 {ctx.action.channel.value} 不可用，无法执行",
        )
    return _ok(name)


def guard_dry_run(ctx: GuardContext) -> GuardResult:
    name = "dry-run"
    if ctx.diff is None:
        return GuardResult(name, False, "未生成 dry-run 差异，禁止执行")
    if not ctx.diff:
        return GuardResult(
            name, False, "dry-run 未产生任何变更（目标可能已处于期望状态）", effect="suggest"
        )
    return _ok(name)


def guard_idempotency(ctx: GuardContext) -> GuardResult:
    name = "幂等键"
    if ctx.duplicate_of:
        return GuardResult(name, False, f"相同幂等键已有处置单 {ctx.duplicate_of}，拒绝重复执行")
    return _ok(name)


def guard_verify_declared(ctx: GuardContext) -> GuardResult:
    name = "后置验证"
    if not ctx.action.verify.expect:
        return GuardResult(
            name, False, "动作未声明验证断言，无法判断是否真的修好", effect="suggest"
        )
    return _ok(name)


def guard_rollback_contract(ctx: GuardContext) -> GuardResult:
    name = "回滚契约"
    if not ctx.action.reversible:
        return GuardResult(name, False, "动作声明为不可逆，必须人工审批", effect="approval")
    if not ctx.action.undo:
        return GuardResult(name, False, "动作未声明 undo，无法保证可回滚", effect="approval")
    return _ok(name)


def guard_kill_switch(ctx: GuardContext) -> GuardResult:
    name = "全局熔断"
    if not ctx.kill_switch_open:
        return GuardResult(
            name, False, "自动化处置总开关未开启（观察期），仅记录建议", effect="suggest"
        )
    return _ok(name)


def guard_dual_sign(ctx: GuardContext) -> GuardResult:
    name = "双签校验"
    if not ctx.provider_dual_sign:
        return GuardResult(
            name,
            False,
            "执行端不支持本地二次校验（服务端+执行端双签），不允许自动执行",
            effect="approval",
        )
    return _ok(name)


GUARDS: list[tuple[str, Callable[[GuardContext], GuardResult]]] = [
    ("动作白名单", guard_action_whitelist),
    ("参数校验", guard_param_validation),
    ("爆炸半径", guard_blast_radius),
    ("速率与并发", guard_rate_limit),
    ("变更窗口", guard_change_window),
    ("前置校验", guard_preconditions),
    ("最小权限", guard_least_privilege),
    ("dry-run", guard_dry_run),
    ("幂等键", guard_idempotency),
    ("后置验证", guard_verify_declared),
    ("回滚契约", guard_rollback_contract),
    ("全局熔断", guard_kill_switch),
    ("双签校验", guard_dual_sign),
]


def run_guards(ctx: GuardContext) -> list[GuardResult]:
    return [fn(ctx) for _, fn in GUARDS]


def worst_effect(results: list[GuardResult]) -> str:
    """取最严重的降级方向；全通过返回空串。"""
    worst = ""
    for item in results:
        if item.ok:
            continue
        if EFFECT_RANK.get(item.effect, 0) > EFFECT_RANK.get(worst, 0):
            worst = item.effect
    return worst
