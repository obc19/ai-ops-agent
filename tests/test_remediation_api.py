"""处置接口测试：目录视图、五道闸门的对外表现、审批与执行、高危动作操作单。

断言重点不是"接口返回 200"，而是**策略真的挡住了**：
P2 只给建议、L2 必须审批、L3 只出操作单、缺参数直接拒绝。
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app
from app.models.enums import Severity
from app.storage import get_store
from tests.factories import make_anomaly, make_report, persist

client = TestClient(app)

POD_PARAMS = {"namespace": "prod", "pod": "order-service-abc12"}


def _alert(store, target: str, severity: Severity = Severity.P1, confidence: float = 0.92):
    anomaly = make_anomaly(target, severity=severity)
    report = make_report(anomaly, confidence=confidence)
    return persist(store, anomaly, report)


def _propose(**payload) -> dict:
    resp = client.post("/api/v1/remediation", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_action_catalog_exposes_blocked_list():
    body = client.get("/api/v1/remediation/actions").json()
    ids = {a["id"] for a in body["actions"]}
    assert {"k8s.pod.restart", "host.disk.cleanup", "host.unit.restart"} <= ids
    # 高危动作必须同时出现在拦截清单里，否则等于留了后门
    assert "host.reboot" in body["blocked"]
    assert "k8s.namespace.delete" in body["blocked"]
    assert "*.batch.*" in body["blocked"]


def test_routing_table_exposes_levels_and_channels():
    body = client.get("/api/v1/remediation/routing").json()
    rules = {r["severity"]: r for r in body["rules"]}
    assert set(rules) == {"P0", "P1", "P2"}
    assert "phone" in rules["P0"]["channels"]
    # P2 是"不打扰"级别，既不走电话也不允许自动处置
    assert rules["P2"]["allow_auto_remediation"] is False


def test_propose_requires_alert_or_target():
    resp = client.post("/api/v1/remediation", json={"action_id": "k8s.pod.restart"})
    assert resp.status_code == 400


def test_p2_alert_only_gets_suggestion():
    alert = _alert(get_store(), "batch-worker", Severity.P2)
    body = _propose(alert_id=alert.id, action_id="k8s.pod.restart", params=POD_PARAMS)
    # P2 策略不允许自动处置：连处置单都不生成，只给建议
    assert body["decision"] == "suggest"
    assert body["remediation"] is None
    assert any(g["gate"] == "环境与策略" and not g["passed"] for g in body["gates"])


def test_low_risk_action_runs_end_to_end():
    alert = _alert(get_store(), "order-service")
    body = _propose(
        alert_id=alert.id, action_id="k8s.pod.restart", params=POD_PARAMS, execute=True
    )
    assert body["decision"] == "auto"
    assert body["risk"]["level"] == "L1"
    rem = body["remediation"]
    assert rem["state"] == "succeeded"
    assert body["executed"] == "succeeded"
    # 处置成功要把告警推到 resolved，形成闭环
    assert client.get(f"/api/v1/alerts/{alert.id}").json()["status"] == "resolved"


def test_medium_risk_requires_approval_then_executes():
    alert = _alert(get_store(), "pay-service", confidence=0.9)
    params = {"namespace": "prod", "name": "pay-service", "replicas": 6}
    body = _propose(alert_id=alert.id, action_id="k8s.deploy.scale", params=params)
    assert body["decision"] == "approval"
    assert body["risk"]["level"] == "L2"

    rid = body["remediation"]["id"]
    assert body["remediation"]["state"] == "pending_approval"
    # 未审批就执行必须被拒，且是状态冲突而不是 500
    assert client.post(f"/api/v1/remediation/{rid}/execute").status_code == 409

    approved = client.post(
        f"/api/v1/remediation/{rid}/approve", json={"approver": "sre-lead", "note": "扩容"}
    )
    assert approved.status_code == 200
    assert approved.json()["remediation"]["state"] == "approved"
    # 重复审批要被拒，避免"批两次"绕过审计
    assert (
        client.post(f"/api/v1/remediation/{rid}/approve", json={"approver": "x"}).status_code
        == 409
    )

    executed = client.post(f"/api/v1/remediation/{rid}/execute")
    assert executed.status_code == 200
    assert executed.json()["remediation"]["state"] == "succeeded"


def test_blocked_action_yields_operation_sheet():
    alert = _alert(get_store(), "db-node-01")
    body = _propose(alert_id=alert.id, action_id="host.reboot", params={"instance": "db-node-01"})
    assert body["decision"] == "blocked"
    assert body["risk"]["level"] == "L3"

    rid = body["remediation"]["id"]
    assert body["remediation"]["state"] == "blocked"
    # 拦截不是死路：必须给出人能直接执行的操作单
    sheet = client.get(f"/api/v1/remediation/{rid}/sheet").json()
    assert sheet["risk"] == "L3"
    assert sheet["commands"]
    assert "人工" in sheet["warning"]


def test_missing_params_fail_closed():
    alert = _alert(get_store(), "inventory-service")
    body = _propose(alert_id=alert.id, action_id="k8s.pod.restart")
    # 参数不全时宁可不执行：护栏拦下，且说清楚缺什么
    assert body["decision"] in {"blocked", "suggest"} or body["remediation"] is None
    details = " ".join(body["reasons"]) + " ".join(g["detail"] for g in body["gates"])
    assert "参数" in details or "未注册" in details


def test_action_params_filled_from_target():
    """namespace/name 属于「处置哪个对象」，应由目标自动补齐。

    不补齐的话，回滚类动作会稳定因「缺少必填参数」被护栏拦下，
    自动处置链路等于永远走不到审批。
    """
    alert = _alert(get_store(), "payment-service", confidence=0.9)
    body = _propose(alert_id=alert.id, action_id="k8s.deploy.rollback")
    assert body["decision"] == "approval"
    params = body["remediation"]["params"]
    assert params["namespace"] == "prod"
    assert params["name"] == "payment-service"


def test_unknown_action_reports_suggest():
    alert = _alert(get_store(), "search-service")
    body = _propose(alert_id=alert.id, action_id="k8s.pod.evict_random")
    assert body["decision"] == "suggest"
    assert body["remediation"] is None


def test_switch_roundtrip_is_audited():
    before = client.get("/api/v1/remediation/switch").json()
    try:
        resp = client.put("/api/v1/remediation/switch", json={"enabled": True, "shadow": True})
        assert resp.status_code == 200
        after = resp.json()
        assert after["enabled"] is True and after["shadow"] is True
        assert after["overridden"] is True
        assert after["updated_by"]
    finally:
        client.put(
            "/api/v1/remediation/switch",
            json={"enabled": before["enabled"], "shadow": before["shadow"]},
        )


def test_detail_404_for_missing_remediation():
    assert client.get("/api/v1/remediation/rem-000000000000-abcdef").status_code == 404
    assert client.get("/api/v1/remediation/rem-000000000000-abcdef/sheet").status_code == 404


def test_approver_identity_cannot_be_spoofed(monkeypatch):
    """启用鉴权后审批人只能来自令牌身份，请求体里的名字必须被忽略。

    否则任何持 operator 令牌的人都能把审批人填成别人的名字，
    「申请人 ≠ 审批人」的四人眼约束与审计追溯会同时失效。
    """
    from app.config.settings import get_settings

    cfg = get_settings()
    monkeypatch.setattr(cfg, "operator_token", "op-token-test")
    monkeypatch.setattr(cfg, "auth_token", "admin-token-test")
    monkeypatch.setattr(cfg, "viewer_token", "")

    store = get_store()
    alert = _alert(store, "audit-svc")
    op = {"X-Auth-Token": "op-token-test"}
    admin = {"X-Auth-Token": "admin-token-test"}
    resp = client.post(
        "/api/v1/remediation",
        json={
            "alert_id": alert.id,
            "action_id": "k8s.deploy.scale",
            "params": {"namespace": "prod", "name": "audit-svc", "replicas": 5},
        },
        headers=op,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["decision"] == "approval"
    rid = body["remediation"]["id"]

    # 伪造 approver 无效：身份被令牌钉成 operator，与申请人相同 → 四人眼拒绝
    spoofed = client.post(
        f"/api/v1/remediation/{rid}/approve",
        json={"approver": "someone-else", "note": "冒充他人"},
        headers=op,
    )
    assert spoofed.status_code == 403
    assert "四人眼" in spoofed.json()["detail"]

    # 换真实身份审批：请求体仍写别人名字，落库的必须是令牌身份
    approved = client.post(
        f"/api/v1/remediation/{rid}/approve",
        json={"approver": "someone-else", "note": "管理员审批"},
        headers=admin,
    )
    assert approved.status_code == 200, approved.text
    approvals = store.list_approvals(rid)
    assert approvals, "审批记录必须留痕"
    assert approvals[-1].approver == "admin"
    assert "someone-else" not in [a.approver for a in approvals]
