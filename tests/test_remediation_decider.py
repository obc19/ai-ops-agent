"""处置决策：五道闸门、风险定级、护栏降级、审批四人眼。"""

from __future__ import annotations

import pytest

from app.models.enums import DecisionKind, RemediationState, RiskLevel
from app.models.remediation import DiffEntry, Remediation, params_hash
from app.remediation.catalog import get_catalog, reset_catalog
from app.remediation.decider import DecisionInput, decide
from app.remediation.guards import GUARDS
from app.remediation.service import RemediationDenied, RemediationService
from tests.factories import make_anomaly, make_report


def _catalog(settings):
    reset_catalog()
    return get_catalog(settings.actions_path)


def _input(settings, catalog, **overrides):
    anomaly = overrides.pop("anomaly", None) or make_anomaly()
    report = overrides.pop("report", None) or make_report(anomaly, confidence=0.9)
    action = overrides.pop("action", None) or catalog.get("k8s.pod.restart")
    base = dict(
        settings=settings,
        catalog=catalog,
        anomaly=anomaly,
        report=report,
        action=action,
        params={"namespace": "prod", "pod": "order-service-abc"},
        target={"name": "order-service", "namespace": "prod", "key": "prod-cluster/prod/order-service"},
        env="prod",
        instances=1,
        provider_available=True,
        provider_dual_sign=True,
        kill_switch_open=True,
        diff=[DiffEntry(path="pod/x", before="a", after="b")],
    )
    base.update(overrides)
    return DecisionInput(**base)


def test_guard_count_is_thirteen():
    assert len(GUARDS) == 13


def test_risk_assessment_levels(settings):
    catalog = _catalog(settings)
    restart = catalog.assess(catalog.get("k8s.pod.restart"), env="prod", target="order-service")
    assert restart.level is RiskLevel.L1
    assert "重启单个 Pod" in restart.reason

    rollback = catalog.assess(catalog.get("k8s.deploy.rollback"), env="prod", target="order")
    assert rollback.level is RiskLevel.L2

    reboot = catalog.assess(catalog.get("host.reboot"), env="prod", target="db-01")
    assert reboot.level is RiskLevel.L3
    assert "回滚" in reboot.reason

    staging = catalog.assess(catalog.get("k8s.pod.restart"), env="staging", target="order")
    assert staging.level is RiskLevel.L1


def test_blocked_patterns(settings):
    catalog = _catalog(settings)
    assert catalog.is_blocked("k8s.namespace.delete") == "k8s.namespace.delete"
    assert catalog.is_blocked("something.batch.cleanup") == "*.batch.*"
    assert catalog.is_blocked("k8s.pod.restart") == ""


def test_decide_auto_when_all_gates_pass(settings):
    catalog = _catalog(settings)
    decision = decide(_input(settings, catalog))
    assert decision.kind is DecisionKind.AUTO
    assert decision.risk.level is RiskLevel.L1
    assert all(g.passed for g in decision.gates)


def test_decide_suggest_when_confidence_low(settings):
    catalog = _catalog(settings)
    anomaly = make_anomaly()
    decision = decide(
        _input(settings, catalog, anomaly=anomaly, report=make_report(anomaly, confidence=0.4))
    )
    assert decision.kind is DecisionKind.SUGGEST
    assert "置信度" in decision.blocked_by


def test_decide_suggest_when_diagnosis_degraded(settings):
    from app.models.enums import DiagnosisStatus

    catalog = _catalog(settings)
    anomaly = make_anomaly()
    decision = decide(
        _input(
            settings,
            catalog,
            anomaly=anomaly,
            report=make_report(anomaly, status=DiagnosisStatus.PARTIAL),
        )
    )
    assert decision.kind is DecisionKind.SUGGEST


def test_decide_blocked_for_l3_action(settings):
    catalog = _catalog(settings)
    decision = decide(_input(settings, catalog, action=catalog.get("k8s.namespace.delete")))
    assert decision.kind is DecisionKind.BLOCKED
    assert "拦截规则" in decision.reasons[0]


def test_decide_approval_for_l2_action(settings):
    catalog = _catalog(settings)
    decision = decide(
        _input(
            settings,
            catalog,
            action=catalog.get("k8s.deploy.rollback"),
            params={"namespace": "prod", "name": "order-service"},
        )
    )
    assert decision.kind is DecisionKind.APPROVAL
    assert decision.risk.level is RiskLevel.L2


def test_blast_radius_degrades_to_approval(settings):
    catalog = _catalog(settings)
    decision = decide(_input(settings, catalog, instances=9))
    assert decision.kind is DecisionKind.APPROVAL
    assert any("爆炸半径" in r for r in decision.reasons)


def test_empty_diff_degrades_to_suggest(settings):
    catalog = _catalog(settings)
    decision = decide(_input(settings, catalog, diff=[]))
    assert decision.kind is DecisionKind.SUGGEST


def test_duplicate_idempotency_key_blocks(settings):
    catalog = _catalog(settings)
    decision = decide(_input(settings, catalog, duplicate_of="rem-existing"))
    assert decision.kind is DecisionKind.BLOCKED
    assert any("幂等键" in r for r in decision.reasons)


def test_provider_unavailable_blocks(settings):
    catalog = _catalog(settings)
    decision = decide(
        _input(
            settings,
            catalog,
            provider_available=False,
            provider_detail="未配置 Agent",
        )
    )
    assert decision.kind is DecisionKind.BLOCKED


def test_freeze_window_degrades_to_approval(settings):
    catalog = _catalog(settings)
    decision = decide(_input(settings, catalog, freeze_window="Sat 00:00-24:00"))
    assert decision.kind is DecisionKind.APPROVAL


def test_p2_never_auto_executes(settings):
    from app.alerting.routing import get_routing
    from app.models.enums import Severity

    catalog = _catalog(settings)
    decision = decide(
        _input(settings, catalog, severity=Severity.P2, routing=get_routing(settings))
    )
    assert decision.kind is DecisionKind.SUGGEST


def test_four_eyes_denied(settings):
    service = RemediationService(settings=settings)
    rem = Remediation(
        action_id="k8s.pod.restart",
        target={"name": "svc-a", "key": "prod/svc-a"},
        params={"namespace": "prod", "pod": "svc-a-1"},
        params_hash=params_hash({"namespace": "prod", "pod": "svc-a-1"}),
        requested_by="alice",
    )
    rem.transition(RemediationState.PENDING_APPROVAL, actor="alice")
    service.db.save_remediation(rem)

    with pytest.raises(RemediationDenied):
        service.approve(rem.id, approver="alice", allow_self=False)

    approved = service.approve(rem.id, approver="bob", note="同意")
    assert approved.state is RemediationState.APPROVED
    assert approved.approved_by == "bob"


def test_approve_rejects_tampered_params(settings):
    from app.remediation.service import RemediationConflict

    service = RemediationService(settings=settings)
    rem = Remediation(
        action_id="k8s.pod.restart",
        target={"name": "svc-b", "key": "prod/svc-b"},
        params={"namespace": "prod", "pod": "svc-b-1"},
        params_hash=params_hash({"namespace": "prod", "pod": "svc-b-1"}),
        requested_by="alice",
    )
    rem.transition(RemediationState.PENDING_APPROVAL, actor="alice")
    service.db.save_remediation(rem)
    rem.params["pod"] = "svc-b-2"      # 审批前偷改参数
    service.db.save_remediation(rem)

    with pytest.raises(RemediationConflict):
        service.approve(rem.id, approver="bob")
