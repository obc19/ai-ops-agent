"""容器内排查模型连通性：python -m app.cli.netcheck [--json]

存在的理由：python:*-slim 镜像里没有 curl / dig / nc，
用户在服务器上「连不上模型」时，手上只有 Python。这条命令把
配置 → 代理 → DNS → TCP → HTTP 五段一次跑完并给出结论。
"""

from __future__ import annotations

import asyncio
import json
import sys

from app.llm.diagnose import diagnose

MARK = {True: "通过", False: "失败"}


def render(result: dict) -> str:
    lines = [f"结论：{result['summary']}", f"判定：{result['verdict']}", ""]
    for stage in result.get("stages", []):
        lines.append(f"  [{MARK[stage['ok']]}] {stage['stage']:<7} {stage['detail']}")
    if result.get("hints"):
        lines.append("")
        for hint in result["hints"]:
            lines.append(f"  → {hint}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    result = asyncio.run(diagnose())
    if "--json" in args:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(render(result))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
