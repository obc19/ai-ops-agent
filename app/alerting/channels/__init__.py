"""通知渠道注册表：新增渠道只需实现 BaseChannel 并在此登记。"""

from __future__ import annotations

from app.alerting.channels.base import BaseChannel
from app.alerting.channels.dingtalk import DingTalkChannel
from app.alerting.channels.email import EmailChannel
from app.alerting.channels.feishu import FeishuChannel
from app.alerting.channels.phone import PhoneChannel
from app.alerting.channels.web import WebChannel
from app.alerting.channels.webhook import WebhookChannel

CHANNEL_TYPES: dict[str, type[BaseChannel]] = {
    "feishu": FeishuChannel,
    "dingtalk": DingTalkChannel,
    "email": EmailChannel,
    "webhook": WebhookChannel,
    "web": WebChannel,
    "phone": PhoneChannel,
}


def split_channels(
    names: list[str], settings=None
) -> tuple[list[BaseChannel], list[str]]:
    """把路由渠道拆成（可投递, 未配置的名字）。

    分开返回是为了让调用方能准确说清「谁没配」，而不是把未配置也算成发送失败。
    """
    ready: list[BaseChannel] = []
    missing: list[str] = []
    for name in names:
        key = name.strip().lower()
        cls = CHANNEL_TYPES.get(key)
        if cls is None:
            continue
        channel = cls(settings) if settings is not None else cls()
        if channel.configured:
            ready.append(channel)
        else:
            missing.append(channel.name)
    return ready, missing


def build_channels(names: list[str], settings=None) -> list[BaseChannel]:
    """只构建**已配置**的渠道；未配置的由 ``split_channels`` 单独报出。"""
    ready, _ = split_channels(names, settings)
    return ready


__all__ = [
    "BaseChannel",
    "CHANNEL_TYPES",
    "build_channels",
    "split_channels",
    "FeishuChannel",
    "DingTalkChannel",
    "EmailChannel",
    "WebhookChannel",
    "WebChannel",
    "PhoneChannel",
]
