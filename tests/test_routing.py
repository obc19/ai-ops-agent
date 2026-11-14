"""分级告警路由：渠道展开、可用性过滤、回退、冻结期。"""

from __future__ import annotations

from datetime import datetime

import pytest

from app.alerting.notifier import Notifier
from app.alerting.routing import (
    RoutingRule,
    RoutingTable,
    active_freeze_window,
    get_routing,
    reset_routing,
)
from app.models.enums import Severity
from tests.factories import make_alert, make_anomaly


def test_config_rules_loaded(settings):
    table = RoutingTable.load(settings.routing_path, settings)
    assert set(Severity) <= set(table.rules)
    # P0 的语义名要展开成真实渠道，否则会静默丢通知
    assert set(table.expand(Severity.P0)) == {"feishu", "dingtalk", "phone", "web"}
    assert table.rule(Severity.P0).ack_sla_minutes == 5
    assert table.allows_auto(Severity.P1) is True
    assert table.allows_auto(Severity.P2) is False


def test_resolve_filters_unconfigured_channels(settings):
    cfg = settings.model_copy(update={"alert_channels": "feishu,web", "phone_webhook": ""})
    table = RoutingTable.load(settings.routing_path, cfg)
    # 未配置电话 → phone 不参与路由，但 IM 与工作台仍在
    assert table.resolve_channels(Severity.P0, cfg) == ["feishu", "web"]


def test_resolve_falls_back_to_global_channels(settings):
    cfg = settings.model_copy(update={"alert_channels": "email"})
    table = RoutingTable({Severity.P1: RoutingRule(Severity.P1, channels=())})
    assert table.resolve_channels(Severity.P1, cfg) == ["email"]


def test_p2_never_pages(settings):
    table = get_routing(settings)
    cfg = settings.model_copy(update={"alert_channels": "feishu,dingtalk,email,webhook"})
    assert table.resolve_channels(Severity.P2, cfg) == ["web"]


def test_freeze_window_matching(settings):
    cfg = settings.model_copy(update={"remediation_freeze_windows": "Sat 00:00-24:00"})
    saturday = datetime(2026, 11, 14, 10, 0)
    monday = datetime(2026, 11, 16, 10, 0)
    assert active_freeze_window(cfg, saturday) == "Sat 00:00-24:00"
    assert active_freeze_window(cfg, monday) == ""


def test_invalid_freeze_window_is_ignored(settings):
    cfg = settings.model_copy(update={"remediation_freeze_windows": "garbage"})
    assert active_freeze_window(cfg, datetime(2026, 11, 14, 10, 0)) == ""


@pytest.mark.asyncio
async def test_notifier_writes_effective_channels(settings):
    reset_routing()
    table = get_routing(settings)
    notifier = Notifier(settings, table)
    alert = make_alert(make_anomaly(severity=Severity.P0, target="api-gateway"))
    names = notifier.channels_for(alert)
    assert names == table.resolve_channels(Severity.P0, settings)
    assert alert.channels == names
