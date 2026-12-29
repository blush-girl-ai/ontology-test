"""真实 stdio 子进程握手测试 —— VSCode 走的就是这条路。

进程内 `Client(MCPServer)` 覆盖不到的问题（模块导入路径、stdout 被污染、
环境变量注入）在这里验。

    .\\.venv\\Scripts\\python.exe tests\\stdio_test.py
"""

from __future__ import annotations

import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import anyio
from mcp import Client
from mcp.client.stdio import StdioServerParameters

FAILURES: list[str] = []


def check(name: str, ok: object, detail: str = "") -> None:
    print(("PASS  " if ok else "FAIL  ") + name + (f"  — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(name)


async def main() -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mes_ontology.server"],
        cwd=ROOT,
        env={**os.environ},
    )
    async with Client(params) as client:
        tools = await client.list_tools()
        names = sorted(t.name for t in tools.tools)
        check("stdio 握手成功且 14 个工具可见", len(names) == 14, str(names))

        r = await client.call_tool(
            "trace_lot", {"lot_code": "CELL-LOT-2612-A02", "direction": "forward"}
        )
        sc = getattr(r, "structured_content", None)
        if sc is None and r.content:
            sc = json.loads(r.content[0].text)
        check(
            "stdio 调用 trace_lot 返回结构化结果",
            isinstance(sc, dict) and sc.get("distinct_lots") == 6,
            str(sc.get("distinct_lots") if isinstance(sc, dict) else sc),
        )

        r = await client.call_tool("readonly_sql", {"sql": "SELECT count(*) FROM triples"})
        sc = getattr(r, "structured_content", None) or json.loads(r.content[0].text)
        check("stdio 调用 readonly_sql 读到 1073 行", sc.get("rows") == [[1073]], str(sc.get("rows")))

    if FAILURES:
        raise SystemExit(1)
    print("\nstdio 全部通过")


anyio.run(main)
