"""告警渠道可用性：「没配地址」与「发不出去」必须分开。

线上踩过：``ALERT_CHANNELS`` 列了 4 个渠道但地址全是空，
日志打「投递完成：成功 无 / 共 4」，看起来像通道全面故障，
实际只是没配置 —— 值班会照着错误方向排查。
"""

from __future__ import annotations

from app.alerting.channels import split_channels
from app.alerting.notifier import Notifier
from app.config.settings import Settings
from tests.factories import make_alert, make_anomaly

ALL_CHANNELS = ["feishu", "dingtalk", "email", "webhook"]


def _offline(**kwargs) -> Settings:
    """真实模式（不回退 mock 接收端）的配置。"""
    params = {
        "mock_mode": False,
        "alert_channels": ",".join(ALL_CHANNELS),
        "feishu_webhook": "",
        "dingtalk_webhook": "",
        "alert_webhook_url": "",
        "smtp_host": "",
        "alert_email_to": "",
    }
    params.update(kwargs)
    return Settings(**params)


def test_unconfigured_channels_are_reported_missing():
    ready, missing = split_channels(ALL_CHANNELS, _offline())
    assert ready == []
    assert set(missing) == set(ALL_CHANNELS)


def test_configured_webhook_makes_channel_ready():
    ready, missing = split_channels(["feishu", "dingtalk"], _offline(feishu_webhook="https://x/hook"))
    assert [c.name for c in ready] == ["feishu"]
    assert missing == ["dingtalk"]


def test_web_channel_always_available():
    # 控制台渠道不需要外部地址：告警落库即已在工作台展示
    ready, missing = split_channels(["web"], _offline())
    assert [c.name for c in ready] == ["web"]
    assert missing == []


def test_email_needs_host_and_recipient():
    only_host = _offline(smtp_host="smtp.example.com")
    assert split_channels(["email"], only_host)[1] == ["email"]

    full = _offline(smtp_host="smtp.example.com", alert_email_to="oncall@example.com")
    assert [c.name for c in split_channels(["email"], full)[0]] == ["email"]


def test_mock_mode_treats_all_channels_as_available():
    settings = Settings(mock_mode=True, alert_channels=",".join(ALL_CHANNELS))
    ready, missing = split_channels(ALL_CHANNELS, settings)
    assert len(ready) == 4
    assert missing == []


async def test_dispatch_with_no_configured_channel_returns_empty():
    """未配置时不构造失败结果，避免 alert.notifications 里出现假的「发送失败」。"""
    settings = _offline()
    notifier = Notifier(settings)
    results = await notifier.dispatch(make_alert(make_anomaly()), channels=ALL_CHANNELS)
    assert results == []


async def test_dispatch_only_counts_configured_channels():
    settings = _offline(feishu_webhook="http://127.0.0.1:9/hook")
    notifier = Notifier(settings)
    results = await notifier.dispatch(
        make_alert(make_anomaly()), channels=["feishu", "dingtalk", "email"]
    )
    # 只有 feishu 参与投递（地址不可达 → 失败，但这是真的投递结果）
    assert [r.channel for r in results] == ["feishu"]
