"""外部命令执行封装：argv 数组、超时、输出截断。

三条硬约束：
- 永远 ``shell=False``：参数以数组传递，没有字符串拼接就没有注入面；
- 有超时：卡住的 ``systemctl`` 不能把 Agent 的线程池占满；
- 输出截断：避免把几 MB 的日志塞进响应体。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from dataclasses import dataclass

_MAX_OUTPUT = 2000


@dataclass
class CommandResult:
    ok: bool
    code: int
    stdout: str = ""
    stderr: str = ""

    @property
    def detail(self) -> str:
        text = (self.stdout or self.stderr or "").strip()
        return text[:_MAX_OUTPUT]


def is_linux() -> bool:
    return sys.platform.startswith("linux")


def has_systemctl() -> bool:
    return is_linux() and shutil.which("systemctl") is not None


def run(argv: list[str], timeout: int = 60) -> CommandResult:
    """执行一条命令。不做任何 shell 解释。"""
    try:
        proc = subprocess.run(  # noqa: S603 - argv 数组，无 shell
            argv,
            capture_output=True,
            text=True,
            timeout=max(int(timeout), 1),
            check=False,
        )
    except FileNotFoundError:
        return CommandResult(ok=False, code=127, stderr=f"命令不存在：{argv[0]}")
    except subprocess.TimeoutExpired:
        return CommandResult(ok=False, code=-1, stderr=f"命令超时（>{timeout}s）：{' '.join(argv)}")
    except OSError as exc:  # 权限不足等
        return CommandResult(ok=False, code=-1, stderr=f"执行失败：{exc}")

    return CommandResult(
        ok=proc.returncode == 0,
        code=proc.returncode,
        stdout=(proc.stdout or "").strip()[:_MAX_OUTPUT],
        stderr=(proc.stderr or "").strip()[:_MAX_OUTPUT],
    )
