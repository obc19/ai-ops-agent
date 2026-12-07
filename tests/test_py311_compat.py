"""守护「能被 python:3.11 解析」这条底线。

背景：本机开发用的是 3.13，镜像跑的是 python:3.11-slim。
3.12 起 PEP 701 放开了 f-string 表达式的词法限制——表达式里可以复用外层引号、
可以出现反斜杠、可以写注释；这些写法在 3.11 上是 SyntaxError。

它在本地永远不会报错（3.13 编得过），只有进了容器才会在 import 阶段炸掉，
表现为容器启动即退出。所以这里用 tokenize 做静态扫描，把这类问题拦在提交前。

注意：`ast.parse(..., feature_version=(3, 11))` 抓不到这个问题（feature_version
只约束语法产生式，不约束 f-string 的词法），因此不能图省事用它代替。
"""

from __future__ import annotations

import io
import token
import tokenize
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCAN_DIRS = ("app", "agent")

FSTRING_START = getattr(token, "FSTRING_START", -1)
FSTRING_END = getattr(token, "FSTRING_END", -1)


def _quote_of(fstring_start: str) -> str:
    """从 `f'` / `rf\"\"\"` 这类前缀里取出引号。"""
    body = fstring_start.lstrip("fFrRbBuU")
    if body.startswith(('"""', "'''")):
        return body[:3]
    return body[:1]


def scan_source(src: str, name: str = "<src>") -> list[str]:
    """返回该源码里所有「3.12 才合法」的写法描述。"""
    if FSTRING_START < 0:  # pragma: no cover - 3.12 以下没有这些 token
        pytest.skip("当前解释器 tokenize 不提供 FSTRING_* token")

    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(src).readline))
    except SyntaxError as exc:  # 源码本身就写错了，交给别的检查
        return [f"{name}: 无法 tokenize（{exc}）"]

    problems: list[str] = []
    stack: list[str] = []  # 尚未闭合的 f-string 的外层引号
    for tok in tokens:
        if tok.type == FSTRING_START:
            outer = _quote_of(tok.string)
            if stack and outer == stack[-1]:
                problems.append(f"{name}:{tok.start[0]} 嵌套 f-string 重复使用 {outer} 引号")
            stack.append(outer)
            continue
        if tok.type == FSTRING_END:
            if stack:
                stack.pop()
            continue
        if not stack:
            continue

        outer = stack[-1]
        if tok.type == token.STRING:
            if tok.string.startswith(outer):
                problems.append(
                    f"{name}:{tok.start[0]} 表达式内字符串重复使用外层引号 {outer}：{tok.string[:40]}"
                )
            if "\\" in tok.string:
                problems.append(f"{name}:{tok.start[0]} 表达式内字符串含反斜杠：{tok.string[:40]}")
        elif tok.type == tokenize.COMMENT:
            problems.append(f"{name}:{tok.start[0]} 表达式内出现注释")
        elif tok.type == token.OP and "\\" in tok.string:
            problems.append(f"{name}:{tok.start[0]} 表达式内出现反斜杠")
    return problems


def test_scanner_catches_known_bad_snippet():
    """先证明扫描器有效，否则下面的「干净」结论毫无意义。"""
    bad = (
        'text = f"已建立{f\'，锚点：{ctx.get(\'target\')}\' if ctx else \'\'}。"\n'
        'other = f"{name.replace(\'a\', \'b\')}"\n'
    )
    hits = scan_source(bad, "bad.py")
    assert any("重复使用外层引号" in h for h in hits), hits
    assert any("嵌套 f-string" in h or "重复使用外层引号" in h for h in hits), hits


def test_scanner_accepts_legal_311_forms():
    """正常的 f-string 不能被误报，否则这个用例会变成噪音被人关掉。"""
    good = (
        "a = f\"{d.get('x')}\"\n"          # 内层换一种引号：3.11 合法
        "b = f'{d[\"x\"]}'\n"              # 同上，反向
        "c = f\"{x + y}\"\n"               # 普通表达式
        "d = f\"{v}\" + f\"{w}\"\n"        # 并列而非嵌套
    )
    assert scan_source(good, "good.py") == []


@pytest.mark.parametrize("dirname", SCAN_DIRS)
def test_sources_are_python311_compatible(dirname):
    """app/ 与 agent/ 下所有源码都必须能在 3.11 上解析。"""
    offenders: list[str] = []
    for path in sorted((PROJECT_ROOT / dirname).rglob("*.py")):
        src = path.read_text(encoding="utf-8", errors="replace")
        offenders.extend(scan_source(src, str(path.relative_to(PROJECT_ROOT))))

    assert not offenders, (
        "以下写法在 3.12+ 合法、在 3.11（镜像版本）是 SyntaxError，"
        "会导致容器启动即退出：\n  " + "\n  ".join(offenders)
    )
