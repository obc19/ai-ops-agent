"""主机 Agent 服务端：在被管的传统服务器上执行白名单动作。

设计原则（与平台侧 ``app/remediation/providers/host.py`` 成对出现）：

1. **只认动作，不认命令**：入口只有一个 ``action_id`` + 结构化参数，没有 shell 透传；
2. **双签**：平台说可以做，本机策略也要说可以，任一拒绝即拒绝；
3. **fail-closed**：缺签名密钥、缺策略文件、动作未登记、目标主机不匹配，一律拒绝，
   不提供"本地体验模式"——Agent 部署在生产机器上，宽松默认等于后门。
"""

from __future__ import annotations

__version__ = "0.1.0"
