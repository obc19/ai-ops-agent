"""数据目录不可写时的报错必须能直接照做。

背景：容器里 `-v ./data:/data` 会用宿主机目录属主覆盖镜像内的 chown，
appuser(1000) 写不进 /data，启动即崩，原始报错只有一句
`sqlite3.OperationalError: unable to open database file`——
不区分「目录不存在 / 不可写 / 磁盘满」，运维只能靠猜。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.storage.store import Store


def test_creates_database_in_writable_dir(tmp_path: Path):
    store = Store(tmp_path / "aiops.db")
    assert (tmp_path / "aiops.db").exists()
    # 建表也一并完成，能正常查询
    assert store.list_alerts(limit=1) is not None


def test_missing_parent_is_created(tmp_path: Path):
    nested = tmp_path / "a" / "b" / "c"
    Store(nested / "aiops.db")
    assert nested.is_dir()


def test_parent_path_blocked_by_file_raises_actionable_error(tmp_path: Path):
    """父路径被同名文件占住时，报错要说清是哪个目录、怎么修。"""
    blocker = tmp_path / "blocker"
    blocker.write_text("not a dir", encoding="utf-8")

    with pytest.raises(RuntimeError) as exc:
        Store(blocker / "sub" / "aiops.db")

    message = str(exc.value)
    assert "无法创建数据目录" in message
    assert str(blocker / "sub") in message
    assert "chown" in message


def test_unwritable_dir_message_mentions_chown(monkeypatch, tmp_path: Path):
    """目录存在但不可写时，必须给出 chown 1000:1000 这条具体动作。"""
    store = Store(tmp_path / "aiops.db")
    monkeypatch.setattr(os, "access", lambda *args, **kwargs: False)

    message = store._describe_open_error("unable to open database file")

    assert "不可写" in message
    assert str(tmp_path) in message
    assert "chown -R 1000:1000" in message


def test_other_sqlite_errors_pass_through(monkeypatch, tmp_path: Path):
    """只有「打不开」需要翻译，其它错误（如锁冲突）保持原样，别误导排障方向。"""
    store = Store(tmp_path / "aiops.db")
    message = store._describe_open_error("database is locked")
    assert "database is locked" in message
    assert "chown" not in message


def test_connect_failure_is_wrapped_as_operational_error(monkeypatch, tmp_path: Path):
    """翻译后的异常仍应是 sqlite3.OperationalError，避免上层捕获逻辑被打断。"""
    import sqlite3

    store = Store(tmp_path / "aiops.db")

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(sqlite3, "connect", boom)
    with pytest.raises(sqlite3.OperationalError) as exc:
        with store.connect():
            pass
    assert "打开数据库失败" in str(exc.value)
