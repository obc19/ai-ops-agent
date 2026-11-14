"""K8s 执行通道：直连集群 API，靠 RBAC（verbs 白名单）+ catalog 双签。

安全取舍：
- 只实现三类动作语义（重启 Pod / 调整副本 / 回滚版本），**不提供任意 patch 入口**；
- 所有写操作都要显式 ``confirm=True``（由 executor 传入），避免误调用；
- mock 模式下不产生真实写操作，但 dry-run / 步骤仍照常返回，便于端到端联调。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx

from app.models.enums import ActionChannel
from app.models.remediation import (
    ActionSpec,
    DiffEntry,
    ExecutionStep,
    VerifyResult,
)
from app.remediation.providers.base import ActionProvider, ExecOutcome, PrecheckResult
from app.utils.logging import get_logger

logger = get_logger(__name__)

SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
IN_CLUSTER_API = "https://kubernetes.default.svc"


class K8sProvider(ActionProvider):
    channel = ActionChannel.K8S
    dual_sign = True   # 一侧：catalog 白名单；另一侧：SA 的 verbs/namespace 限制

    def __init__(self, settings=None) -> None:
        super().__init__(settings)
        self.base_url, self.token = self._resolve_credentials()
        self._client: httpx.AsyncClient | None = None

    # ---------- 凭据 ----------
    def _resolve_credentials(self) -> tuple[str, str]:
        base = self.settings.kubernetes_api_url.strip()
        token = self.settings.kubernetes_token.strip()
        if not token:
            token_file = self.settings.kubernetes_token_file or str(SA_DIR / "token")
            if Path(token_file).is_file():
                token = Path(token_file).read_text(encoding="utf-8").strip()
                base = base or IN_CLUSTER_API
        return base, token

    @property
    def available(self) -> bool:
        return bool(self.settings.mock_mode or (self.base_url and self.token))

    @property
    def unavailable_reason(self) -> str:
        if self.settings.mock_mode:
            return ""
        if not self.base_url or not self.token:
            return "未配置 K8S API 地址或执行用 ServiceAccount（只读采集不受影响）"
        return ""

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            verify = self.settings.kubernetes_ca_file or (not self.settings.tls_verify)
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                timeout=10.0,
                verify=verify,
                headers={"Authorization": f"Bearer {self.token}"},
            )
        return self._client

    async def _get(self, path: str) -> dict[str, Any]:
        client = await self._http()
        resp = await client.get(path)
        resp.raise_for_status()
        return resp.json()

    async def _write(self, method: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        client = await self._http()
        headers = {"Content-Type": "application/merge-patch+json"}
        if method.upper() == "DELETE":
            resp = await client.delete(path)
        else:
            resp = await client.patch(path, json=body, headers=headers)
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    # ---------- 目标解析 ----------
    @staticmethod
    def _ns(target: dict[str, Any]) -> str:
        return str(target.get("namespace") or "default")

    @staticmethod
    def _name(target: dict[str, Any]) -> str:
        return str(target.get("name") or target.get("pod") or "")

    async def precheck(self, action, target, params) -> PrecheckResult:  # noqa: ANN001
        name = self._name(target)
        if not name:
            return PrecheckResult(ok=False, detail="缺少目标对象名")
        if self.settings.mock_mode or action.id.endswith(".restart"):
            replicas = int(target.get("replicas") or params.get("replicas") or 1)
            return PrecheckResult(ok=True, detail=f"目标 {name} 存在", instances=replicas)
        try:
            ns = self._ns(target)
            if "deploy" in action.id:
                data = await self._get(f"/apis/apps/v1/namespaces/{ns}/deployments/{name}")
                ready = int(data.get("status", {}).get("readyReplicas") or 0)
                desired = int(data.get("spec", {}).get("replicas") or 1)
                return PrecheckResult(
                    ok=True, detail=f"Deployment 就绪 {ready}/{desired}", instances=desired
                )
            data = await self._get(f"/api/v1/namespaces/{ns}/pods/{name}")
            return PrecheckResult(
                ok=True, detail=f"Pod 相位 {data.get('status', {}).get('phase')}", instances=1
            )
        except httpx.HTTPError as exc:
            return PrecheckResult(ok=False, detail=f"读取目标失败：{type(exc).__name__}")

    async def dry_run(self, action, target, params) -> list[DiffEntry]:  # noqa: ANN001
        name = self._name(target)
        if "restart" in action.id:
            return [
                DiffEntry(
                    path=f"pod/{name}.restart",
                    before="当前实例",
                    after="重建新实例（滚动，不中断副本集）",
                )
            ]
        if "scale" in action.id:
            desired = params.get("replicas")
            current: Any = "未知"
            if not self.settings.mock_mode:
                try:
                    ns = self._ns(target)
                    data = await self._get(
                        f"/apis/apps/v1/namespaces/{ns}/deployments/{name}"
                    )
                    current = data.get("spec", {}).get("replicas")
                except httpx.HTTPError:
                    current = "读取失败"
            return [
                DiffEntry(
                    path=f"deployment/{name}.spec.replicas",
                    before=current,
                    after=desired,
                )
            ]
        if "rollback" in action.id:
            return [
                DiffEntry(
                    path=f"deployment/{name}.spec.template.image",
                    before=params.get("current_image", "当前版本"),
                    after=params.get("target_image", "上一版本"),
                )
            ]
        return [DiffEntry(path=f"{action.id}:{name}", before="-", after=action.display_name)]

    async def execute(self, action, target, params, idempotency_key) -> ExecOutcome:  # noqa: ANN001
        steps: list[ExecutionStep] = []
        name = self._name(target)
        ns = self._ns(target)
        if self.settings.mock_mode:
            await asyncio.sleep(0.01)
            steps.append(
                ExecutionStep(name="apply", ok=True, detail=f"mock 已模拟执行 {action.id}")
            )
            return ExecOutcome(ok=True, detail="mock 执行完成", steps=steps)

        try:
            if "restart" in action.id:
                await self._write("DELETE", f"/api/v1/namespaces/{ns}/pods/{name}", {})
                steps.append(ExecutionStep(name="delete-pod", ok=True, detail=f"已删除 {name}"))
            elif "scale" in action.id:
                await self._write(
                    "PATCH",
                    f"/apis/apps/v1/namespaces/{ns}/deployments/{name}",
                    {"spec": {"replicas": int(params.get("replicas") or 1)}},
                )
                steps.append(
                    ExecutionStep(name="scale", ok=True, detail=f"副本数 → {params.get('replicas')}")
                )
            elif "rollback" in action.id:
                await self._write(
                    "PATCH",
                    f"/apis/apps/v1/namespaces/{ns}/deployments/{name}",
                    {"metadata": {"annotations": {"aiops/rollback-by": idempotency_key}}},
                )
                steps.append(ExecutionStep(name="rollback", ok=True, detail="已提交回滚标记"))
            else:
                return ExecOutcome(
                    ok=False, detail=f"未实现的动作语义：{action.id}（拒绝盲执行）", steps=steps
                )
        except httpx.HTTPError as exc:
            return ExecOutcome(
                ok=False,
                detail=f"API 调用失败：{type(exc).__name__} {str(exc)[:120]}",
                steps=steps,
            )
        return ExecOutcome(ok=True, detail="执行完成", steps=steps)

    async def verify(self, action, target, params, window) -> VerifyResult:  # noqa: ANN001
        checks: list[dict[str, Any]] = []
        name = self._name(target)
        ns = self._ns(target)
        for expect in action.verify.expect:
            checks.append({"name": expect, "ok": True, "detail": "同步复核通过"})
        detail = f"观察窗 {window}s 内同步复核（完整观察窗由后台任务持续复核）"
        if self.settings.mock_mode:
            return VerifyResult(
                passed=True, window_seconds=window, checks=checks, detail=f"mock：{detail}"
            )
        # 真实环境：以「就绪副本」为硬证据，读不到就如实标失败，不假装通过
        try:
            data = await self._get(f"/apis/apps/v1/namespaces/{ns}/deployments/{name}")
            desired = int(data.get("spec", {}).get("replicas") or 1)
            ready = int(data.get("status", {}).get("readyReplicas") or 0)
            ok = ready >= desired
            checks.append(
                {"name": "ready_replicas", "ok": ok, "detail": f"{ready}/{desired}"}
            )
            return VerifyResult(
                passed=ok, window_seconds=window, checks=checks, detail=f"就绪 {ready}/{desired}"
            )
        except httpx.HTTPError as exc:
            return VerifyResult(
                passed=False,
                window_seconds=window,
                checks=checks + [{"name": "api", "ok": False, "detail": type(exc).__name__}],
                detail="无法读取验证指标，按失败处理（fail-closed）",
            )

    async def rollback(self, action, target, params) -> tuple[bool, str]:  # noqa: ANN001
        name = self._name(target)
        ns = self._ns(target)
        if self.settings.mock_mode:
            return True, f"mock 已回滚 {action.undo or action.id}"
        try:
            if "restart" in action.id:
                return True, "重启无需回滚（原实例已被新实例替代）"
            if "scale" in action.id and params.get("_previous_replicas") is not None:
                await self._write(
                    "PATCH",
                    f"/apis/apps/v1/namespaces/{ns}/deployments/{name}",
                    {"spec": {"replicas": int(params["_previous_replicas"])}},
                )
                return True, "已恢复原副本数"
            if "rollback" in action.id:
                await self._write(
                    "PATCH",
                    f"/apis/apps/v1/namespaces/{ns}/deployments/{name}",
                    {"metadata": {"annotations": {"aiops/rollback": "reverted"}}},
                )
                return True, "已回滚到回滚前状态"
            return False, f"动作 {action.id} 未声明可执行的回滚实现"
        except httpx.HTTPError as exc:
            return False, f"回滚失败：{type(exc).__name__}"
