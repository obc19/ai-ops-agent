"""执行端状态：幂等去重 + 验证基线。

为什么 Agent 需要自己的状态：

- **幂等**：平台的 ``execute`` 带 idempotency_key，网络重试必须返回首次结果，
  不能把同一个重启做两遍；
- **基线**：平台侧 ``verify`` 请求不带执行上下文（协议如此），要知道"清理前有多大"，
  只能在 execute 时落一份基线，verify 时取出来比对。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS idempotency (
    key TEXT PRIMARY KEY,
    operation TEXT NOT NULL,
    response TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS baseline (
    key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def _now() -> datetime:
    return datetime.now(UTC)


class AgentState:
    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.RLock()
        with self.connect() as conn:
            conn.executescript(SCHEMA)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    # ---------- 幂等 ----------
    def get_result(self, key: str, operation: str) -> dict[str, Any] | None:
        if not key:
            return None
        with self._lock, self.connect() as conn:
            row = conn.execute(
                "SELECT response FROM idempotency WHERE key = ? AND operation = ?",
                (key, operation),
            ).fetchone()
        return json.loads(row["response"]) if row else None

    def save_result(self, key: str, operation: str, response: dict[str, Any]) -> None:
        if not key:
            return
        with self._lock, self.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO idempotency(key, operation, response, created_at)"
                " VALUES(?,?,?,?)",
                (key, operation, json.dumps(response, ensure_ascii=False), _now().isoformat()),
            )

    # ---------- 基线 ----------
    def save_baseline(self, key: str, payload: dict[str, Any]) -> None:
        with self._lock, self.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO baseline(key, payload, created_at) VALUES(?,?,?)",
                (key, json.dumps(payload, ensure_ascii=False), _now().isoformat()),
            )

    def get_baseline(self, key: str) -> dict[str, Any] | None:
        with self._lock, self.connect() as conn:
            row = conn.execute("SELECT payload FROM baseline WHERE key = ?", (key,)).fetchone()
        return json.loads(row["payload"]) if row else None

    def purge(self, days: int = 7) -> None:
        cutoff = (_now() - timedelta(days=days)).isoformat()
        with self._lock, self.connect() as conn:
            conn.execute("DELETE FROM idempotency WHERE created_at < ?", (cutoff,))
            conn.execute("DELETE FROM baseline WHERE created_at < ?", (cutoff,))
