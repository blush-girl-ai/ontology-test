"""导出可视化数据（与 MCP Server 共用 store.py，不重复 SQL）。

同时写两份：
- `web/graph.json` —— 供 VSCode / 其它工具查看；
- `web/graph.js`   —— `window.__MES_GRAPH__ = {...}`，供 view.html 用
  `<script src>` 加载（file:// 下 fetch 会被浏览器拦，故不用 fetch）。

用法：
    python -m mes_ontology.export_graph --identifier CELL-LOT-2612-A02 --depth 2
"""

from __future__ import annotations

import argparse
import json
import os
import sys

# 兼容两种启动方式：`python -m mes_ontology.export_graph` 与 PyCharm 里直接 Run 本文件
if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mes_ontology import store

# 默认输出锚在项目根，不随当前工作目录漂移（否则在包目录里运行会生成 mes_ontology/web/）
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main() -> None:
    ap = argparse.ArgumentParser(description="导出关系图 JSON / JS")
    ap.add_argument("--identifier", default="CELL-LOT-2612-A02")
    ap.add_argument("--depth", type=int, default=2)
    ap.add_argument("--out", default=os.path.join(ROOT, "web", "graph.json"))
    a = ap.parse_args()

    data = store.graph_view(a.identifier, a.depth)
    if "error" in data:
        raise SystemExit(f"导出失败：{data}")

    out_dir = os.path.dirname(a.out) or "."
    os.makedirs(out_dir, exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    js_path = (
        a.out[: -len(".json")] + ".js" if a.out.endswith(".json") else a.out + ".js"
    )
    with open(js_path, "w", encoding="utf-8") as f:
        f.write("window.__MES_GRAPH__ = " + json.dumps(data, ensure_ascii=False) + ";\n")

    print(
        f"已导出 {data['node_count']} 节点 / {data['edge_count']} 边"
        f"（truncated={data['truncated']}）→ {a.out} , {js_path}"
    )


if __name__ == "__main__":
    main()
