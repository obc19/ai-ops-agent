"""调度去重：未恢复的同一异常不得按检测周期反复调用大模型。

线上表现：自监控拨测端口写错后，每 10s 一轮都在「编排开始 → 编排完成」，
持续故障一天 ≈ 8640 次模型调用，而告警其实早就聚合掉了。
去重必须发生在诊断**之前**，否则省不掉任何开销。
"""

from __future__ import annotations

from app.services.pipeline import DiagnosisPipeline
from tests.factories import make_anomaly, make_report


def _pipeline_with_counter():
    pipe = DiagnosisPipeline()
    calls: list[str] = []

    async def fake_run(anomaly, correlation=None):  # noqa: ANN001 - 替身签名对齐
        calls.append(anomaly.id)
        report = make_report(anomaly)
        pipe.db.save_diagnosis(report)
        return report

    pipe.orchestrator.run = fake_run  # type: ignore[method-assign]
    return pipe, calls


async def test_scheduler_dedupes_active_anomaly():
    pipe, calls = _pipeline_with_counter()
    anomaly = make_anomaly(target="svc-dedupe")

    first = await pipe.handle_anomaly(anomaly, notify=False, dedupe_active=True)
    second = await pipe.handle_anomaly(anomaly, notify=False, dedupe_active=True)
    third = await pipe.handle_anomaly(anomaly, notify=False, dedupe_active=True)

    assert first.alert_is_new is True and first.suppressed is False
    assert second.suppressed is True and second.alert_is_new is False
    assert third.suppressed is True

    # 关键断言：只有第一轮真的做了诊断
    assert len(calls) == 1
    # 被抑制的轮次复用上次报告，而不是空报告
    assert second.report.id == first.report.id


async def test_suppressed_round_still_accumulates_count():
    pipe, _ = _pipeline_with_counter()
    anomaly = make_anomaly(target="svc-count")

    first = await pipe.handle_anomaly(anomaly, notify=False, dedupe_active=True)
    await pipe.handle_anomaly(anomaly, notify=False, dedupe_active=True)
    await pipe.handle_anomaly(anomaly, notify=False, dedupe_active=True)

    fresh = pipe.db.get_alert(first.alert.id)
    assert fresh is not None and fresh.count == 3


async def test_manual_detect_always_reruns_diagnosis():
    """手动触发诊断（API）不走去重，必须拿最新结论。"""
    pipe, calls = _pipeline_with_counter()
    anomaly = make_anomaly(target="svc-manual")

    await pipe.handle_anomaly(anomaly, notify=False)
    second = await pipe.handle_anomaly(anomaly, notify=False)

    assert len(calls) == 2
    assert second.suppressed is False
    assert second.alert_is_new is False


async def test_new_anomaly_in_same_window_is_diagnosed():
    """不同对象（不同 group_key）不受去重影响。"""
    pipe, calls = _pipeline_with_counter()
    await pipe.handle_anomaly(make_anomaly(target="svc-a"), notify=False, dedupe_active=True)
    await pipe.handle_anomaly(make_anomaly(target="svc-b"), notify=False, dedupe_active=True)
    assert len(calls) == 2
