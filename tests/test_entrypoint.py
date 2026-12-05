"""容器入口脚本的行为约束。

这里不是测 Docker（CI 里未必有），而是锁住两条最容易改坏的规则：
1. 非 root 启动时必须原样透传命令，不能尝试 chown / 建目录（K8s runAsNonRoot 依赖这点）
2. 脚本必须语法合法，且在所有降权手段缺失时选择失败退出而不是以 root 运行
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "entrypoint.sh"
SH = shutil.which("sh") or "/bin/sh"

pytestmark = pytest.mark.skipif(
    shutil.which("sh") is None, reason="需要 POSIX shell（Windows 下用 Git Bash）"
)


def _run(args: list[str], data_dir: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["DATA_DIR"] = str(data_dir)
    return subprocess.run(
        [SH, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def test_script_is_syntactically_valid():
    result = subprocess.run(
        [SH, "-n", str(SCRIPT)], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr


def test_non_root_passes_command_through_untouched(tmp_path: Path):
    """非 root（K8s runAsUser）不该有任何特权动作：不建目录、不改属主。"""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("当前是 root，会走特权分支")

    data_dir = tmp_path / "data"
    result = _run(["echo", "passthrough-ok"], data_dir)

    assert result.returncode == 0, result.stderr
    assert "passthrough-ok" in result.stdout
    assert not data_dir.exists(), "非 root 分支不应创建数据目录"


def test_non_root_preserves_exit_code(tmp_path: Path):
    """透传要保留子进程退出码，否则容器永远「启动成功」。"""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("当前是 root，会走特权分支")

    result = _run(["sh", "-c", "exit 7"], tmp_path / "data")
    assert result.returncode == 7


def test_refuses_to_run_as_root_without_demotion_tools(tmp_path: Path, monkeypatch):
    """降权手段全部缺失时必须 exit 1，不能静默以 root 运行应用。

    通过伪造 id/chown/stat 让脚本以为自己是以 root 启动，再把 PATH 收窄到
    只剩 id/chown/stat，模拟一个既无 setpriv 又无 python/su 的极端镜像。
    """
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()

    def stub(name: str, body: str) -> None:
        path = fake_bin / name
        path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        path.chmod(0o755)

    stub("id", "echo 0\n")
    stub("chown", "exit 0\n")
    stub("stat", "echo 1000\n")

    env = {"PATH": str(fake_bin), "DATA_DIR": str(tmp_path / "data")}
    result = subprocess.run(
        [SH, str(SCRIPT), "echo", "should-not-run"],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )

    assert result.returncode == 1
    assert "should-not-run" not in result.stdout
    assert "拒绝以 root 身份运行" in result.stderr
