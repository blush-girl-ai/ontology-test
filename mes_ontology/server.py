"""MCP 收口 Server（stdio）：14 个只读工具。

全部工具用 `@server.tool(structured_output=True)` + 返回注解 `-> dict`
（实测：裸 dict 默认无结构化输出；无返回注解 + True 会在注册期抛 InvalidSignature）。

统一 `-> dict` 会让 output_schema 退化为 `{"type":"object","additionalProperties":true}`，
等于放弃字段级契约 —— 本步接受该退化（README 已写明），后续可用 TypedDict 升级。

工具分两组，对应**两个物理隔离的 PostgreSQL 库**：

- 业务语义组（9 个）：读 MES 演示库（`ontology`）—— 批次/工单/工艺参数/检验项。
- schema 语义组（5 个）：读 bat2024 关系库 schema 本体（`ontology_bat2024`）——
  类=物理表、对象属性=外键、数据属性=字段；**不含业务数据**。

跨库查询不做：隔离是刻意的，串库会让 Agent 把两种语义混着答。
"""

from __future__ import annotations

import functools
import os
import sys
from typing import Any, Callable, Literal

# 兼容两种启动方式：`python -m mes_ontology.server` 与 PyCharm 里直接 Run 本文件
if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import psycopg
from mcp.server.mcpserver import MCPServer

from mes_ontology import store

server = MCPServer(name="mes-ontology", version="0.1.0")


def _guard(fn: Callable[..., dict]) -> Callable[..., dict]:
    """把异常转成可读的错误 dict，工具永不崩溃（T7）。"""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict:
        try:
            return fn(*args, **kwargs)
        except store.QueryTimeout as exc:
            return {"error": "timeout", "message": str(exc)}
        except psycopg.Error as exc:
            return {
                "error": "db_error",
                "sqlstate": getattr(exc, "sqlstate", None),
                "message": str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__,
            }
        except Exception as exc:  # 兜底：不让 MCP 传输层收到未处理异常
            return {"error": "internal_error", "message": f"{type(exc).__name__}: {exc}"}

    return wrapper


@server.tool(
    description=(
        "返回本体词表：全部类（含中文标签、父子关系）与全部属性（含定义域/值域）。"
        "提问前先调用它，了解有哪些概念可用。"
    ),
    structured_output=True,
)
@_guard
def schema_overview() -> dict:
    return store.schema_overview()


@server.tool(
    description=(
        "按名称/编码/批次号模糊定位实体（ILIKE）。返回 IRI、name、code、lotNo 与所属类。"
        "limit 作用于命中的三元组行数（一个实体通常占 1–3 行），超限返回 truncated=true。"
    ),
    structured_output=True,
)
@_guard
def find_entities(keyword: str, limit: int = store.FIND_LIMIT) -> dict:
    return store.find_entities(keyword, limit)


@server.tool(
    description=(
        "查看单个实体的全部属性与出边/入边邻居。identifier 可以是完整 IRI，"
        "也可以是 code / lotNo / name 的精确值；命中多个实体时返回 ambiguous 错误而不猜。"
    ),
    structured_output=True,
)
@_guard
def describe_entity(identifier: str) -> dict:
    return store.describe_entity(identifier)


@server.tool(
    description=(
        "批次追溯。direction=forward：给定产品批次，返回上游物料批次；"
        "direction=backward：给定物料批次，返回下游产品批次。"
        "两路并集（derivedFromLot 批次自述来源 + consumesLot 工单实际消耗），"
        "每行带 paths 标注来源路径；只走单路径会静默漏数据。"
    ),
    structured_output=True,
)
@_guard
def trace_lot(lot_code: str, direction: str = "forward") -> dict:
    return store.trace_lot(lot_code, direction)


@server.tool(
    description=(
        "检出工艺参数超差（实测值越出上下限）。可选用 work_order 按工单号过滤。"
        "结果已按 DISTINCT 去重。"
    ),
    structured_output=True,
)
@_guard
def out_of_spec_params(work_order: str | None = None) -> dict:
    return store.out_of_spec_params(work_order)


@server.tool(
    description=(
        "返回以某实体为中心、depth 跳以内的关系图（depth 0–3）。"
        "已过滤词汇节点与 rdf:type 边、丢弃孤立节点；超限返回 truncated=true。"
    ),
    structured_output=True,
)
@_guard
def graph_view(identifier: str, depth: int = 2) -> dict:
    return store.graph_view(identifier, depth)


@server.tool(
    description=(
        "只读 SQL 逃生舱：直接执行裸 SQL（不参数化，可多语句）。"
        "护栏只有三道：只读角色权限、REVOKE TEMP、以及 3 秒定时器取消。"
        "不承诺语句级限制，请优先使用上面 6 个模板工具。"
    ),
    structured_output=True,
)
@_guard
def readonly_sql(sql: str) -> dict:
    return store.readonly_sql(sql)


@server.tool(
    description=(
        "SPARQL 只读查询（走 Ontop 端点，数据仍是 PG 里那一份，不复制）。"
        "只接受 SELECT / ASK。相对 SQL 通路的增量：能用本体词汇做**子类推理**，"
        "例如 `?s rdf:type <http://example.org/mes-battery#Equipment>` 会返回"
        "Coater / Roller 等子类的实例。"
    ),
    structured_output=True,
)
@_guard
def sparql_query(sparql: str) -> dict:
    return store.sparql_query(sparql)


@server.tool(
    description=(
        "按类查实例，**自动含子类实例**（Ontop 按本体推理）。"
        "type_iri 传完整 IRI，例如 http://example.org/mes-battery#Equipment。"
        "想查「所有设备」用它；手写 SQL 通路做不到这个语义。"
    ),
    structured_output=True,
)
@_guard
def entities_by_type(type_iri: str, limit: int = 50) -> dict:
    return store.entities_by_type(type_iri, limit)


# --------------------------------------------------------------------------
# schema 本体工具组（数据源 = bat2024，与 MES 演示库**物理隔离**）
# --------------------------------------------------------------------------
# 这组工具读的是**另一个 PostgreSQL 库**（ontology_bat2024）里的另一份本体：
# 从关系库物理 schema 推断出的概念 schema —— 类=物理表、对象属性=外键、数据属性=字段。
# 它**不含业务数据**（个体只有 10 个），所以没有「查实例」的工具，只有 schema 检索。
#
# 为什么单独一组而不是给 schema_overview 加个 source 参数：
# 两个库的语义完全不同（业务语义 vs schema 语义），返回结构也不一样
# （MES 返回 name/code/lotNo，schema 返回表名/列名/外键）。
# 混成一个工具会让 Agent 在两种语义间误选字段。
#
# source 参数一律显式保留：数据源是隔离边界，调用方必须知道自己在问哪个库。


@server.tool(
    description=(
        "**bat2024 关系库 schema 本体**的规模摘要（另一个库，与 MES 演示库隔离）。"
        "返回类/对象属性/数据属性/个体/物理表的数量、映射风格分布与所属库 schema。"
        "想知道「这份关系库 schema 有多大」先调它 —— 输出很小，不会撑爆上下文。"
    ),
    structured_output=True,
)
@_guard
def schema_stats(source: Literal["bat2024"] = "bat2024") -> dict:
    return store.schema_stats(source)


@server.tool(
    description=(
        "在 bat2024 schema 本体里按关键词检索类、属性和命名个体。"
        "关键词同时匹配中文标签、英文名、物理表名、字段名；"
        "kind 可取 class / object_property / datatype_property / individual / all。查车间、产线、工单类型实例用 individual，keyword 为空列出实例。"
        "例：查工序相关的表用 keyword='工序'，查某字段用 keyword='WIPORDERNO'。"
    ),
    structured_output=True,
)
@_guard
def schema_search(
    keyword: str, kind: str = "all", limit: int = 30, source: Literal["bat2024"] = "bat2024"
) -> dict:
    return store.schema_search(keyword, kind, limit, source)


@server.tool(
    description=(
        "查看 bat2024 schema 本体里一个**类**（= 一张物理表）的详情："
        "中文名、物理表名、所属库 schema、主键、字段清单与外键关系。"
        "iri 传完整 IRI，例如 urn:bat2024:onto:BatWipOrder（用 schema_search 拿）。"
        "宽表字段可达 900+（BAT_PD_PRODUCT1 有 965 列）：`column_count` 是**真实总数**，"
        "`columns` 是分页结果，返回里的 `next_offset` 就是下一页要传的 offset，"
        "翻页即可取全，不要因为看到一页就以为字段只有这么少。"
        "每个字段都带 `iri`，要查字段详情直接把它喂给 schema_property_detail，"
        "**不要自己拼 IRI**（拼错会返回 not_found）。"
    ),
    structured_output=True,
)
@_guard
def schema_class_detail(
    iri: str, source: Literal["bat2024"] = "bat2024", offset: int = 0, limit: int = 40
) -> dict:
    return store.schema_class_detail(iri, source, offset, limit)


@server.tool(
    description=(
        "查看 bat2024 schema 本体里一个**属性**（= 字段或外键关系）的详情："
        "所属表/目标表、字段名、类型、外键的起止列与观测基数（1:N / N:M）。"
        "iri 传完整 IRI，例如 urn:bat2024:onto:CrossDockLink_Uom。"
    ),
    structured_output=True,
)
@_guard
def schema_property_detail(iri: str, source: Literal["bat2024"] = "bat2024") -> dict:
    return store.schema_property_detail(iri, source)


@server.tool(
    description=(
        "按**物理表名**反查 bat2024 schema 本体：这张表对应哪个类、中文名是什么、"
        "主键是什么、它连着哪些表（出向外键）、哪些表连着它（入向外键）。"
        "做「关系库 → 本体」落库分析时的入口工具。"
    ),
    structured_output=True,
)
@_guard
def schema_table_map(keyword: str, limit: int = 10, source: Literal["bat2024"] = "bat2024") -> dict:
    return store.schema_table_map(keyword, limit, source)


if __name__ == "__main__":
    server.run(transport="stdio")
