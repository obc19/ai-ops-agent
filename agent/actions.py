"""白名单动作实现：只做两件事——重启已登记单元、清理已登记目录的过期文件。

安全边界由三层叠加，缺一层都不够：

1. **平台侧**：``config/actions.yaml`` 用 pattern/enum 限定参数取值；
2. **本机策略**：``allowed_units`` / ``allowed_paths`` 决定这台机器允不允许；
3. **实现层**：不拼 shell、不递归、不跟符号链接、有熔断阈值。

任何一层拒绝都会返回"不可执行"，不会降级成"尽力而为"。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent import runner
from agent.config import AgentPolicy
from agent.state import AgentState

#: 与平台侧 config/actions.yaml 的 pattern 保持一致（本机再校验一次）
UNIT_RE = re.compile(r"^[a-z0-9@._-]+\.service$")
INSTANCE_RE = re.compile(r"^[a-zA-Z0-9._-]+$")

#: 单个响应里最多列多少条文件明细，其余汇总
MAX_DIFF_ITEMS = 50


def _fmt_size(size: int) -> str:
    """按量级选单位：日志清理常常只有几 KB，统一写 MiB 会显示成 0.0 误导人。"""
    if size >= 1024**3:
        return f"{size / 1024**3:.2f} GiB"
    if size >= 1024**2:
        return f"{size / 1024**2:.1f} MiB"
    if size >= 1024:
        return f"{size / 1024:.0f} KiB"
    return f"{size} 字节"


class ActionRejected(Exception):
    """本机拒绝执行：原因必须传回平台，让决策层落成 blocked 而不是"执行失败"。"""


@dataclass
class Payload:
    action_id: str
    target: dict[str, Any]
    params: dict[str, Any]
    idempotency_key: str = ""

    def instance(self) -> str:
        return str(self.target.get("instance") or self.target.get("name") or "")


def parse_payload(raw: dict[str, Any]) -> Payload:
    if not isinstance(raw, dict):
        raise ActionRejected("请求体必须是 JSON 对象")
    action_id = str(raw.get("action_id") or "")
    if not action_id:
        raise ActionRejected("缺少 action_id")
    target = raw.get("target") or {}
    params = raw.get("params") or {}
    if not isinstance(target, dict) or not isinstance(params, dict):
        raise ActionRejected("target / params 必须是对象")
    return Payload(
        action_id=action_id,
        target=target,
        params=params,
        idempotency_key=str(raw.get("idempotency_key") or ""),
    )


def _baseline_key(payload: Payload) -> str:
    raw = json.dumps(
        {"a": payload.action_id, "i": payload.instance(), "p": payload.params},
        ensure_ascii=False,
        sort_keys=True,
    ).encode("utf-8")
    return f"{payload.action_id}|{hashlib.sha256(raw).hexdigest()[:24]}"


class HostAction:
    id: str = ""
    verify_window: int = 300

    # ---------- 通用前置：动作与主机必须对得上 ----------
    def guard(self, payload: Payload, policy: AgentPolicy) -> None:
        if payload.action_id != self.id:
            raise ActionRejected(f"动作 {payload.action_id} 与本机实现不符")
        if not policy.allows_action(self.id):
            raise ActionRejected(f"动作 {self.id} 未在本机策略登记，拒绝执行")
        instance = payload.instance()
        if not INSTANCE_RE.match(instance):
            raise ActionRejected("目标标识不合法或缺失")
        if not policy.accepts_instance(instance):
            raise ActionRejected(f"目标 {instance} 不是本机（本机 {policy.hostname}），拒绝执行")

    # 子类实现
    def precheck(self, payload: Payload, policy: AgentPolicy, state: AgentState) -> dict[str, Any]:
        raise NotImplementedError

    def dry_run(self, payload: Payload, policy: AgentPolicy, state: AgentState) -> dict[str, Any]:
        raise NotImplementedError

    def execute(self, payload: Payload, policy: AgentPolicy, state: AgentState) -> dict[str, Any]:
        raise NotImplementedError

    def verify(self, payload: Payload, policy: AgentPolicy, state: AgentState) -> dict[str, Any]:
        raise NotImplementedError

    def rollback(self, payload: Payload, policy: AgentPolicy, state: AgentState) -> dict[str, Any]:
        raise NotImplementedError


# =====================================================================
# host.unit.restart —— 重启单个已登记的 systemd 单元
# =====================================================================
class UnitRestart(HostAction):
    id = "host.unit.restart"
    verify_window = 180

    def _unit(self, payload: Payload, policy: AgentPolicy) -> str:
        unit = str(payload.params.get("unit") or "").strip()
        if not UNIT_RE.match(unit):
            raise ActionRejected(f"单元名不合法：{unit!r}（应为 xxx.service）")
        if not policy.allows_unit(unit):
            raise ActionRejected(f"单元 {unit} 未在本机策略 allowed_units 中登记")
        if not runner.has_systemctl():
            raise ActionRejected("本机不可用 systemd（systemctl 不存在或非 Linux）")
        return unit

    def precheck(self, payload, policy, state):  # noqa: ANN001
        try:
            unit = self._unit(payload, policy)
        except ActionRejected as exc:
            return {"ok": False, "detail": str(exc), "instances": 1}

        shown = runner.run(
            ["systemctl", "show", "-p", "LoadState", "--value", unit],
            timeout=policy.command_timeout,
        )
        load_state = shown.stdout.strip()
        if load_state != "loaded":
            return {
                "ok": False,
                "detail": f"单元 {unit} 未加载（LoadState={load_state or 'unknown'}）",
                "instances": 1,
            }
        active = runner.run(["systemctl", "is-active", unit], timeout=policy.command_timeout)
        return {
            "ok": True,
            "detail": f"{unit} 当前状态 {active.stdout.strip() or 'unknown'}，可重启",
            "instances": 1,
        }

    def dry_run(self, payload, policy, state):  # noqa: ANN001
        unit = self._unit(payload, policy)
        active = runner.run(["systemctl", "is-active", unit], timeout=policy.command_timeout)
        return {
            "diff": [
                {
                    "path": f"systemd://{unit}",
                    "before": active.stdout.strip() or "unknown",
                    "after": "active（重启后）",
                }
            ]
        }

    def execute(self, payload, policy, state):  # noqa: ANN001
        unit = self._unit(payload, policy)
        started = time.monotonic()
        result = runner.run(
            ["systemctl", "restart", unit], timeout=policy.command_timeout
        )
        elapsed = (time.monotonic() - started) * 1000
        steps = [
            {
                "name": f"systemctl restart {unit}",
                "ok": result.ok,
                "detail": result.detail,
                "elapsed_ms": round(elapsed, 1),
            }
        ]
        return {
            "ok": result.ok,
            "detail": f"{unit} 重启{'完成' if result.ok else '失败'}：{result.detail}",
            "steps": steps,
        }

    def verify(self, payload, policy, state):  # noqa: ANN001
        unit = self._unit(payload, policy)
        active = runner.run(["systemctl", "is-active", unit], timeout=policy.command_timeout)
        state_text = active.stdout.strip()
        checks = [
            {
                "name": f"{unit} 处于 active",
                "ok": state_text == "active",
                "detail": f"当前 {state_text or 'unknown'}",
            }
        ]
        return {
            "passed": all(c["ok"] for c in checks),
            "window": self.verify_window,
            "checks": checks,
            "detail": "；".join(f"{c['name']}: {c['detail']}" for c in checks),
        }

    def rollback(self, payload, policy, state):  # noqa: ANN001
        unit = self._unit(payload, policy)
        result = runner.run(["systemctl", "restart", unit], timeout=policy.command_timeout)
        return {
            "ok": result.ok,
            "detail": f"对 {unit} 再次重启以恢复：{result.detail}",
        }


# =====================================================================
# host.disk.cleanup —— 清理已登记目录下超过 N 天的普通文件
# =====================================================================
@dataclass
class _FileEntry:
    path: Path
    size: int
    mtime: float


class DiskCleanup(HostAction):
    id = "host.disk.cleanup"
    verify_window = 480

    def _target_dir(self, payload: Payload, policy: AgentPolicy) -> Path:
        raw = str(payload.params.get("path") or "").strip()
        if not raw:
            raise ActionRejected("缺少 path 参数")
        target = Path(raw)
        if not target.is_dir():
            raise ActionRejected(f"目录不存在或不是目录：{raw}")
        # 必须是已登记目录本身，不接受子目录——缩小误删半径
        if not policy.allows_path(str(target)):
            raise ActionRejected(f"目录 {raw} 未在本机策略 allowed_paths 中登记")
        return target

    def _days(self, payload: Payload) -> int:
        raw = payload.params.get("older_than_days", 7)
        try:
            days = int(raw)
        except (TypeError, ValueError) as exc:
            raise ActionRejected(f"older_than_days 不合法：{raw!r}") from exc
        if not 1 <= days <= 30:
            raise ActionRejected("older_than_days 必须在 1..30 之间")
        return days

    def _scan(self, target: Path, days: int) -> tuple[list[_FileEntry], int]:
        """只扫一层、只认普通文件、不跟随符号链接。返回（命中列表，跳过数）。"""
        cutoff = time.time() - days * 86400
        hits: list[_FileEntry] = []
        skipped = 0
        try:
            for child in target.iterdir():
                try:
                    if child.is_symlink() or not child.is_file():
                        skipped += 1
                        continue
                    st = child.stat()
                except OSError:
                    skipped += 1
                    continue
                if st.st_mtime >= cutoff:
                    continue
                hits.append(_FileEntry(path=child, size=st.st_size, mtime=st.st_mtime))
        except PermissionError as exc:
            raise ActionRejected(f"无权读取目录 {target}：{exc}") from exc
        return hits, skipped

    def precheck(self, payload, policy, state):  # noqa: ANN001
        try:
            target = self._target_dir(payload, policy)
            days = self._days(payload)
            hits, _ = self._scan(target, days)
        except ActionRejected as exc:
            return {"ok": False, "detail": str(exc), "instances": 1}

        total = sum(item.size for item in hits)
        if len(hits) > policy.max_cleanup_files:
            return {
                "ok": False,
                "detail": (
                    f"命中 {len(hits)} 个文件，超过本机熔断阈值 "
                    f"{policy.max_cleanup_files}，拒绝自动清理"
                ),
                "instances": 1,
            }
        if total > policy.max_cleanup_bytes:
            return {
                "ok": False,
                "detail": (
                    f"将释放 {total / 1024**3:.2f} GiB，超过本机熔断阈值 "
                    f"{policy.max_cleanup_bytes / 1024**3:.2f} GiB，拒绝自动清理"
                ),
                "instances": 1,
            }
        return {
            "ok": True,
            "detail": f"{target} 下超过 {days} 天的普通文件 {len(hits)} 个，"
            f"合计 {_fmt_size(total)}",
            "instances": 1,
        }

    def dry_run(self, payload, policy, state):  # noqa: ANN001
        target = self._target_dir(payload, policy)
        days = self._days(payload)
        hits, skipped = self._scan(target, days)
        entries = [
            {
                "path": str(item.path),
                "before": f"{item.size} 字节，mtime={time.strftime('%Y-%m-%d %H:%M', time.localtime(item.mtime))}",
                "after": "删除",
            }
            for item in hits[:MAX_DIFF_ITEMS]
        ]
        if len(hits) > MAX_DIFF_ITEMS:
            entries.append(
                {
                    "path": f"……另有 {len(hits) - MAX_DIFF_ITEMS} 个文件（略）",
                    "before": "—",
                    "after": "删除",
                }
            )
        if skipped:
            entries.append(
                {
                    "path": f"{skipped} 个非普通文件/符号链接/不可读项",
                    "before": "跳过",
                    "after": "保留",
                }
            )
        return {"diff": entries}

    def execute(self, payload, policy, state):  # noqa: ANN001
        target = self._target_dir(payload, policy)
        days = self._days(payload)
        hits, _ = self._scan(target, days)

        total = sum(item.size for item in hits)
        if len(hits) > policy.max_cleanup_files or total > policy.max_cleanup_bytes:
            # 决策与执行之间文件可能变多，执行前再卡一次
            raise ActionRejected("命中量在预检后超过熔断阈值，拒绝执行，请人工确认")

        key = _baseline_key(payload)
        state.save_baseline(
            key,
            {
                "path": str(target),
                "files": len(hits),
                "bytes": total,
                "started_at": time.time(),
            },
        )

        removed = 0
        freed = 0
        failures: list[str] = []
        for item in hits:
            try:
                os.unlink(item.path)
                removed += 1
                freed += item.size
            except OSError as exc:
                failures.append(f"{item.path.name}: {exc}")

        steps = [
            {
                "name": f"清理 {target}",
                "ok": not failures,
                "detail": f"删除 {removed}/{len(hits)} 个文件，释放 {_fmt_size(freed)}"
                + (f"；失败 {len(failures)} 个：{'; '.join(failures[:3])}" if failures else ""),
                "elapsed_ms": 0.0,
            }
        ]
        return {
            "ok": not failures,
            "detail": f"已删除 {removed} 个文件，释放 {_fmt_size(freed)}"
            + (f"；{len(failures)} 个失败" if failures else ""),
            "steps": steps,
        }

    def verify(self, payload, policy, state):  # noqa: ANN001
        target = self._target_dir(payload, policy)
        baseline = state.get_baseline(_baseline_key(payload))

        current_bytes = 0
        current_files = 0
        try:
            for child in target.iterdir():
                try:
                    if child.is_symlink() or not child.is_file():
                        continue
                    current_bytes += child.stat().st_size
                    current_files += 1
                except OSError:
                    continue
        except PermissionError:
            pass

        checks: list[dict[str, Any]] = []
        if baseline:
            before = int(baseline.get("bytes") or 0)
            checks.append(
                {
                    "name": "目录占用下降",
                    "ok": current_bytes < before or before == 0,
                    "detail": f"清理前 {_fmt_size(before)} → 现在 {_fmt_size(current_bytes)}",
                }
            )
        else:
            checks.append(
                {
                    "name": "目录占用下降",
                    "ok": False,
                    "detail": "缺少执行前基线，无法确认清理效果（可能非本 Agent 执行）",
                }
            )

        usage = shutil.disk_usage(target)
        free_ratio = usage.free / usage.total if usage.total else 0
        checks.append(
            {
                "name": "磁盘可用空间",
                "ok": free_ratio >= 0.05,
                "detail": f"可用 {free_ratio * 100:.1f}%（{usage.free / 1024**3:.1f} GiB）",
            }
        )

        return {
            "passed": all(c["ok"] for c in checks),
            "window": self.verify_window,
            "checks": checks,
            "detail": "；".join(f"{c['name']}: {c['detail']}" for c in checks),
        }

    def rollback(self, payload, policy, state):  # noqa: ANN001
        # 诚实回答：删掉的过期文件不会回来。不谎报 ok=True 让上层以为已恢复。
        return {
            "ok": False,
            "detail": "过期文件已删除，无法恢复；轮转文件未受影响，需人工评估是否补充保留",
        }


ACTIONS: dict[str, HostAction] = {
    UnitRestart.id: UnitRestart(),
    DiskCleanup.id: DiskCleanup(),
}
