"""MES 本体 Agent —— 基于既有本体层（TTL → PostgreSQL → MCP 收口 Server）的问答 Agent。

设计边界：
- **不重复实现本体查询**：数据访问全部经由既有 `mes_ontology.server` 的只读工具；
- **不新增写工具**：Agent 对数据层只读；
- **可观测**：每一步（推理、工具调用、工具结果、usage）都产出事件，既推给前端也落盘。
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.1.0"
