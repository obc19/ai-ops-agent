"""测试用构造器：不依赖采集链路，直接造出「告警 + 诊断报告」用于决策与接口测试。"""

from __future__ import annotations

from datetime import timedelta

from app.models.alert import Alert, StatusChange
from app.models.diagnosis import DiagnosisReport, DiagnosisFragment
from app.models.enums import AgentKind, AlertStatus, DiagnosisStatus, Severity, SourceType
from app.models.events import AnomalyEvent, TimeWindow
from app.utils.clock import utc_now


def make_anomaly(
    target: str = "order-service",
    metric: str = "cpu_usage_percent",
    severity: Severity = Severity.P1,
    **extra,
) -> AnomalyEvent:
    now = utc_now()
    return AnomalyEvent(
        source=SourceType.METRIC,
        cluster=extra.pop("cluster", "prod-cluster"),
        namespace=extra.pop("namespace", "prod"),
        target=target,
        metric=metric,
        window=TimeWindow(start=now - timedelta(minutes=5), end=now),
        severity=severity,
        summary=extra.pop("summary", f"{target} 的 {metric} 异常"),
        rule_id=extra.pop("rule_id", "test-rule"),
        rule_name="测试规则",
        **extra,
    )


def make_report(
    anomaly: AnomalyEvent,
    confidence: float = 0.9,
    status: DiagnosisStatus = DiagnosisStatus.OK,
) -> DiagnosisReport:
    return DiagnosisReport(
        anomaly_id=anomaly.id,
        status=status,
        cluster=anomaly.cluster,
        namespace=anomaly.namespace,
        target=anomaly.target,
        summary=anomaly.summary,
        root_cause=f"{anomaly.target} 资源不足（测试构造）",
        confidence=confidence,
        suggestion=["重启实例", "观察 5 分钟"],
        fragments=[
            DiagnosisFragment(
                agent=AgentKind.METRIC,
                confidence=confidence,
                conclusion="指标异常",
                evidence=["cpu 95%"],
            )
        ],
        used_llm=False,
    )


def make_alert(
    anomaly: AnomalyEvent, report: DiagnosisReport | None = None, **extra
) -> Alert:
    alert = Alert(
        severity=anomaly.severity,
        cluster=anomaly.cluster,
        namespace=anomaly.namespace,
        target=anomaly.target,
        metric=anomaly.metric,
        window=anomaly.window,
        summary=anomaly.summary,
        root_cause=report.root_cause if report else "",
        diagnosis_id=report.id if report else "",
        anomaly_id=anomaly.id,
        group_key=anomaly.group_key(),
        channels=[],
        **extra,
    )
    alert.status_history.append(
        StatusChange(to_status=AlertStatus.NOTIFIED, actor="system", note="测试")
    )
    alert.status = AlertStatus.NOTIFIED
    return alert


def persist(store, anomaly: AnomalyEvent, report: DiagnosisReport | None = None) -> Alert:
    """把异常/报告/告警写进库，返回告警；告警状态置为已通知。"""
    store.save_anomaly(anomaly)
    if report is not None:
        store.save_diagnosis(report)
    alert = make_alert(anomaly, report)
    store.save_alert(alert)
    return alert
