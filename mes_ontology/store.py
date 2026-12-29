"""共享查询模块：DDL、SQL 骨架、结果整形、超时封装。

`server.py`（MCP 收口）与 `export_graph.py`（可视化导出）共用本模块，
避免两份 SQL 漂移。

连接策略（方案 §1/§4）：
- **每次查询新建同步连接**，不使用连接池 —— 定时器 `conn.cancel()` 与「连接归还池」
  存在跨线程竞态（查询已返回、连接已归还而 timer 未取消时，cancel 会打断另一线程）。
- **慢查询护栏 = `threading.Timer(timeout, conn.cancel)`**，`finally` 中
  `timer.cancel(); timer.join()`。不用 `anyio.fail_after`（mcp 同步工具跑在
  worker 线程，无事件循环，实测 `NoEventLoopError`）。
"""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Sequence

import psycopg

# --------------------------------------------------------------------------
# 命名空间与谓词常量
# --------------------------------------------------------------------------
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
RDFS = "http://www.w3.org/2000/01/rdf-schema#"
OWL = "http://www.w3.org/2002/07/owl#"
XSD = "http://www.w3.org/2001/XMLSchema#"
MES = "http://example.org/mes-battery#"

# bat2024 本体：从关系库物理 schema 推断出的**概念 schema**。
# 词汇在 urn:bat2024:onto:，物理映射（表/列/外键）在 urn:bat2024:phys:。
BAT2024_ONTO = "urn:bat2024:onto:"
BAT2024_PHYS = "urn:bat2024:phys:"

RDF_TYPE = RDF + "type"
P_NAME = MES + "name"
P_CODE = MES + "code"
P_LOT_NO = MES + "lotNo"
P_DERIVED = MES + "derivedFromLot"
P_CONSUMES = MES + "consumesLot"
P_PRODUCES = MES + "producesLot"
P_VALUE = MES + "value"
P_LOWER = MES + "lowerLimit"
P_UPPER = MES + "upperLimit"
P_HAS_PARAM = MES + "hasParameter"
P_IN_WO = MES + "inWorkOrder"

# 词汇节点（类 / 属性 / 数据类型）不进入图视图
VOCAB_NS = (MES, OWL, RDFS, RDF, XSD)
# SQL 侧同义过滤：mes# 词表 + 所有 w3.org 命名空间（owl/rdfs/rdf/xsd 都在其下）
VOCAB_LIKE = (MES + "%", "http://www.w3.org/%")

# --------------------------------------------------------------------------
# 限额
# --------------------------------------------------------------------------
DEFAULT_DSN = "host=127.0.0.1 port=5434 dbname=ontology user=ontology_ro password=ro-demo"
DEFAULT_DSN_BAT2024 = (
    "host=127.0.0.1 port=5434 dbname=ontology_bat2024 user=ontology_ro password=ro-demo"
)
DEFAULT_TIMEOUT = 3.0

# --- SPARQL 数据层（Ontop）：把同一份 PG 数据暴露成可做子类推理的知识图谱端点 ---
SPARQL_ENDPOINT = os.environ.get(
    "MES_SPARQL_ENDPOINT", "http://127.0.0.1:8080/sparql"
)
SPARQL_TIMEOUT = float(os.environ.get("MES_SPARQL_TIMEOUT", "10"))
SPARQL_ROW_LIMIT = 200

FIND_LIMIT = 50  # find_entities：按命中的三元组行计
NODE_LIMIT = 100  # graph_view 节点（d2 去重后 40、d3 72；60 会让 d2 就开始截断）
EDGE_LIMIT = 100  # graph_view 边（d2 过滤后 78、d3 160；40 会让 depth≥2 全部饱和、depth 失效）
NEIGHBOR_LIMIT = 200  # describe_entity 邻居
PROP_LIMIT = 200  # describe_entity 自身属性
SQL_ROW_LIMIT = 200  # readonly_sql 返回行
MAX_DEPTH = 3

# --------------------------------------------------------------------------
# DDL（loader 使用）
# --------------------------------------------------------------------------
DDL = """
CREATE TABLE IF NOT EXISTS triples (
    s          text NOT NULL,
    p          text NOT NULL,
    o          text NOT NULL,
    o_kind     text NOT NULL CHECK (o_kind IN ('uri', 'literal')),
    o_lang     text NOT NULL DEFAULT '',
    o_datatype text NOT NULL DEFAULT '',
    PRIMARY KEY (s, p, o, o_kind, o_lang, o_datatype)
);
CREATE INDEX IF NOT EXISTS triples_p_idx ON triples (p);
CREATE INDEX IF NOT EXISTS triples_o_idx ON triples (o);
"""


# --------------------------------------------------------------------------
# 数据源（数据库隔离）
# --------------------------------------------------------------------------
# 一个数据源 = **一个独立的 PostgreSQL 库 + 一份独立本体 + 一套独立命名空间**。
#
# 隔离是物理的，不是约定：不同库、不同只读授权、不同 DSN 环境变量。
# 查询必须显式带 `source`，没有「默认连到哪个库」的隐式继承 —— 想跨库就必须写出来。
#
# 为什么必须分库（不是分表、不是分前缀）：
# - bat2024 有 1766 类 / 7036 对象属性 / 52487 数据属性；
#   与 MES 演示本体（40 类 / 1073 条）混在一张 triples 表里，
#   `schema_overview` 会变成 1800 类，既撑爆 LLM 上下文，也让既有断言与 CI 全崩。
# - 一份库一份本体 = 一份事实来源；跨库 join 会被物理隔离挡住（好事：不会串味）。
#
# 新增数据源时：登记到 SOURCES，并给出独立的 DSN 环境变量 + 命名空间常量。
DEFAULT_SOURCE = "mes"


@dataclass(frozen=True)
class Source:
    key: str
    label: str
    dsn_env: str
    default_dsn: str
    namespace: str
    kind: str  # "ontology"（业务语义） | "schema"（关系库 schema 语义）


SOURCES: dict[str, Source] = {
    "mes": Source(
        key="mes",
        label="MES 演示本体（业务语义：批次/工单/工艺参数/检验项）",
        dsn_env="MES_DSN",
        default_dsn=DEFAULT_DSN,
        namespace=MES,
        kind="ontology",
    ),
    "bat2024": Source(
        key="bat2024",
        label="bat2024 关系库 schema 本体（表/列/外键语义）",
        dsn_env="BAT2024_DSN",
        default_dsn=DEFAULT_DSN_BAT2024,
        namespace=BAT2024_ONTO,
        kind="schema",
    ),
}


class UnknownSource(KeyError):
    """请求了未注册的数据源。"""


def resolve_source(source: str | None) -> Source:
    """按 key 取数据源；未注册就抛 UnknownSource（不静默回落到默认库）。"""
    key = (source or DEFAULT_SOURCE).strip()
    try:
        return SOURCES[key]
    except KeyError:
        raise UnknownSource(
            f"未知数据源 {key!r}；已注册：{', '.join(sorted(SOURCES))}"
        ) from None


def dsn_for(source: str | None = DEFAULT_SOURCE) -> str:
    """按数据源取 DSN（环境变量优先）。"""
    src = resolve_source(source)
    return os.environ.get(src.dsn_env, src.default_dsn)


def dsn() -> str:
    """MES 演示库 DSN（历史接口保留；等价于 dsn_for("mes")）。"""
    return dsn_for(DEFAULT_SOURCE)


# --------------------------------------------------------------------------
# 查询执行 + 超时护栏
# --------------------------------------------------------------------------
class QueryTimeout(RuntimeError):
    """查询被定时器 conn.cancel() 取消（sqlstate 57014）。"""


@dataclass
class Result:
    rows: list[tuple]
    columns: list[str]
    truncated: bool


def _fetch(cur, max_rows: int | None) -> tuple[list, bool]:
    if max_rows is None:
        return cur.fetchall(), False
    rows = cur.fetchmany(max_rows + 1)
    truncated = len(rows) > max_rows
    return (rows[:max_rows] if truncated else rows), truncated


def run_query(
    sql: str,
    params: Sequence[Any] | None = None,
    *,
    timeout: float | None = None,
    max_rows: int | None = None,
    source: str = DEFAULT_SOURCE,
) -> Result:
    """执行一条只读 SQL。

    - `params is None` → 不带参数执行（psycopg3 此时支持多语句，逃生舱依赖这一点）；
    - `max_rows` 给定时用 `fetchmany(max_rows + 1)` 探测截断，返回 `truncated`；
    - `source` 决定连哪个库（见 SOURCES）；默认仍是 MES 演示库，既有调用不受影响。
    """
    t = DEFAULT_TIMEOUT if timeout is None else timeout
    conn = psycopg.connect(dsn_for(source), autocommit=True)
    timer = threading.Timer(t, conn.cancel)
    timer.start()
    try:
        with conn.cursor() as cur:
            # 第二道写防护（第一道是只读角色权限）
            cur.execute("SET default_transaction_read_only = on")
            if params is None:
                cur.execute(sql)
            else:
                cur.execute(sql, params)
            if cur.description is None:
                return Result([], [], False)
            cols = [d.name for d in cur.description]
            rows, truncated = _fetch(cur, max_rows)
        return Result([tuple(r) for r in rows], cols, truncated)
    except psycopg.errors.QueryCanceled as exc:
        raise QueryTimeout(f"查询超过 {t}s 被取消（sqlstate 57014）") from exc
    finally:
        timer.cancel()
        timer.join()
        try:
            conn.close()
        except Exception:  # 连接已在异常态，关闭失败不影响本次结果
            pass


def run_query_multi(
    sql: str,
    *,
    timeout: float | None = None,
    max_rows: int | None = None,
    source: str = DEFAULT_SOURCE,
) -> list[Result]:
    """逃生舱专用：多语句时返回**全部**结果集。

    psycopg3 在无参数多语句下只暴露**第一个**结果集（`SELECT 1; SELECT 2` 只会拿到
    `[[1]]`；`SET ...; SELECT ...` 因为首句无 description 而返回空）。若不迭代
    `nextset()`，后续结果集会被**静默丢弃**，Agent 可能据此得出错误结论。
    """
    t = DEFAULT_TIMEOUT if timeout is None else timeout
    conn = psycopg.connect(dsn_for(source), autocommit=True)
    timer = threading.Timer(t, conn.cancel)
    timer.start()
    try:
        sets: list[Result] = []
        with conn.cursor() as cur:
            cur.execute("SET default_transaction_read_only = on")
            cur.execute(sql)
            while True:
                if cur.description is not None:
                    cols = [d.name for d in cur.description]
                    rows, truncated = _fetch(cur, max_rows)
                    sets.append(Result([tuple(r) for r in rows], cols, truncated))
                if not cur.nextset():
                    break
        return sets
    except psycopg.errors.QueryCanceled as exc:
        raise QueryTimeout(f"查询超过 {t}s 被取消（sqlstate 57014）") from exc
    finally:
        timer.cancel()
        timer.join()
        try:
            conn.close()
        except Exception:
            pass


# --------------------------------------------------------------------------
# 整形工具
# --------------------------------------------------------------------------
def local(iri: str) -> str:
    """取 IRI 的本地名（`#` 或 `/` 之后的部分；`urn:` 取最后一段）。"""
    if iri.startswith("urn:"):
        return iri.rsplit(":", 1)[-1]
    return iri.rsplit("#", 1)[-1].rsplit("/", 1)[-1]


def is_vocab(iri: str) -> bool:
    return iri.startswith(VOCAB_NS)


# --------------------------------------------------------------------------
# 实体定位
# --------------------------------------------------------------------------
SQL_RESOLVE_BY_VALUE = """
    SELECT DISTINCT s FROM triples
    WHERE p IN (%s, %s, %s) AND o = %s
    ORDER BY s
    LIMIT 5
"""


def resolve_entity(identifier: str) -> tuple[str | None, dict | None]:
    """把 IRI 或 code / lotNo / name 的精确值解析为唯一实体 IRI。

    返回 `(iri, error)`，二者必有其一为 None。
    """
    ident = (identifier or "").strip()
    if not ident:
        return None, {"error": "empty_identifier", "message": "identifier 不能为空"}
    if "://" in ident:
        rows = run_query("SELECT s FROM triples WHERE s = %s LIMIT 1", (ident,)).rows
        if not rows:
            return None, {"error": "not_found", "message": f"未找到 IRI：{ident}"}
        return rows[0][0], None
    rows = run_query(SQL_RESOLVE_BY_VALUE, (P_CODE, P_LOT_NO, P_NAME, ident)).rows
    if not rows:
        return None, {
            "error": "not_found",
            "message": f"未找到标识符：{ident}（可用 find_entities 做模糊定位）",
        }
    if len(rows) > 1:
        return None, {
            "error": "ambiguous",
            "message": f"标识符 {ident} 命中多个实体，拒绝静默取第一条",
            "candidates": [r[0] for r in rows],
        }
    return rows[0][0], None


# --------------------------------------------------------------------------
# 1. schema_overview
# --------------------------------------------------------------------------
SQL_CLASSES = """
    SELECT DISTINCT c.s, lbl.o, parent.o
    FROM triples c
    JOIN triples ty ON ty.s = c.s AND ty.p = %s AND ty.o = %s
    LEFT JOIN triples lbl ON lbl.s = c.s AND lbl.p = %s
    LEFT JOIN triples parent ON parent.s = c.s AND parent.p = %s
    ORDER BY c.s
"""

SQL_PROPERTIES = """
    SELECT DISTINCT p.s, lbl.o, dom.o, rng.o
    FROM triples p
    JOIN triples ty ON ty.s = p.s AND ty.p = %s AND ty.o IN (%s, %s)
    LEFT JOIN triples lbl ON lbl.s = p.s AND lbl.p = %s
    LEFT JOIN triples dom ON dom.s = p.s AND dom.p = %s
    LEFT JOIN triples rng ON rng.s = p.s AND rng.p = %s
    ORDER BY p.s
"""


def schema_overview() -> dict:
    classes = run_query(
        SQL_CLASSES, (RDF_TYPE, OWL + "Class", RDFS + "label", RDFS + "subClassOf")
    ).rows
    props = run_query(
        SQL_PROPERTIES,
        (
            RDF_TYPE,
            OWL + "ObjectProperty",
            OWL + "DatatypeProperty",
            RDFS + "label",
            RDFS + "domain",
            RDFS + "range",
        ),
    ).rows
    return {
        "class_count": len(classes),
        "property_count": len(props),
        "classes": [
            {"iri": r[0], "name": local(r[0]), "label": r[1], "parent": r[2]}
            for r in classes
        ],
        "properties": [
            {
                "iri": r[0],
                "name": local(r[0]),
                "label": r[1],
                "domain": r[2],
                "range": r[3],
            }
            for r in props
        ],
    }


# --------------------------------------------------------------------------
# 2. find_entities
# --------------------------------------------------------------------------
SQL_FIND = """
    SELECT DISTINCT t.s, t.p, t.o
    FROM triples t
    WHERE t.p IN (%s, %s, %s) AND t.o ILIKE %s
    ORDER BY t.s, t.p, t.o
    LIMIT %s
"""

SQL_TYPES_OF = """
    SELECT DISTINCT s, o FROM triples WHERE p = %s AND s = ANY(%s)
"""


def find_entities(keyword: str, limit: int = FIND_LIMIT) -> dict:
    kw = (keyword or "").strip()
    if not kw:
        return {"error": "empty_keyword", "message": "keyword 不能为空"}
    limit = max(1, min(int(limit), 500))
    res = run_query(
        SQL_FIND, (P_NAME, P_CODE, P_LOT_NO, f"%{kw}%", limit + 1), max_rows=limit
    )

    ents: dict[str, dict] = {}
    for s, p, o in res.rows:
        e = ents.setdefault(s, {"iri": s, "name": None, "code": None, "lotNo": None})
        e[local(p)] = o

    iris = sorted(ents)
    types: dict[str, list[str]] = {}
    if iris:
        for s, o in run_query(SQL_TYPES_OF, (RDF_TYPE, iris)).rows:
            types.setdefault(s, []).append(local(o))

    return {
        "keyword": kw,
        "limit": limit,
        "limit_scope": "命中的三元组行数（一个实体通常占 1–3 行）",
        "matched_rows": len(res.rows),
        "entity_count": len(ents),
        "truncated": res.truncated,
        "entities": [{**e, "types": sorted(types.get(e["iri"], []))} for e in ents.values()],
    }


# --------------------------------------------------------------------------
# 3. describe_entity
# --------------------------------------------------------------------------
SQL_PROPS_OF = """
    SELECT p, o, o_kind, o_lang, o_datatype
    FROM triples WHERE s = %s
    ORDER BY p, o
    LIMIT %s
"""

SQL_NEIGHBORS = """
    SELECT 'out' AS dir, p, o, o_kind FROM triples WHERE s = %s
    UNION ALL
    SELECT 'in'  AS dir, p, s, 'uri'  FROM triples WHERE o = %s AND o_kind = 'uri'
    ORDER BY dir, p
    LIMIT %s
"""


def describe_entity(identifier: str) -> dict:
    iri, err = resolve_entity(identifier)
    if err:
        return err
    props = run_query(SQL_PROPS_OF, (iri, PROP_LIMIT + 1), max_rows=PROP_LIMIT)
    nb = run_query(SQL_NEIGHBORS, (iri, iri, NEIGHBOR_LIMIT + 1), max_rows=NEIGHBOR_LIMIT)
    return {
        "iri": iri,
        "properties": [
            {
                "p": r[0],
                "p_name": local(r[0]),
                "o": r[1],
                "o_kind": r[2],
                "lang": r[3] or None,
                "datatype": r[4] or None,
            }
            for r in props.rows
        ],
        "out_edges": [
            {"p": r[1], "p_name": local(r[1]), "to": r[2], "to_kind": r[3]}
            for r in nb.rows
            if r[0] == "out"
        ],
        "in_edges": [
            {"p": r[1], "p_name": local(r[1]), "from": r[2]}
            for r in nb.rows
            if r[0] == "in"
        ],
        "truncated": props.truncated or nb.truncated,
    }


# --------------------------------------------------------------------------
# 4. trace_lot（两路并集，缺一路径会静默漏数据）
# --------------------------------------------------------------------------
SQL_TRACE_FORWARD = """
    WITH target AS (
        SELECT s FROM triples WHERE p = %s AND o = %s LIMIT 1
    )
    SELECT DISTINCT lot.o AS iri, 'derivedFromLot' AS path
    FROM target t
    JOIN triples lot ON lot.s = t.s AND lot.p = %s
    UNION
    SELECT DISTINCT c.o AS iri, 'consumesLot' AS path
    FROM target t
    JOIN triples w ON w.o = t.s AND w.p = %s
    JOIN triples c ON c.s = w.s AND c.p = %s
    ORDER BY path, iri
"""

SQL_TRACE_BACKWARD = """
    WITH target AS (
        SELECT s FROM triples WHERE p = %s AND o = %s LIMIT 1
    )
    SELECT DISTINCT d.s AS iri, 'derivedFromLot' AS path
    FROM target t
    JOIN triples d ON d.p = %s AND d.o = t.s
    UNION
    SELECT DISTINCT pl.o AS iri, 'consumesLot' AS path
    FROM target t
    JOIN triples c ON c.p = %s AND c.o = t.s
    JOIN triples pl ON pl.s = c.s AND pl.p = %s
    ORDER BY path, iri
"""

SQL_LOT_META = """
    SELECT DISTINCT s, p, o FROM triples WHERE s = ANY(%s) AND p IN (%s, %s, %s)
"""

TRACE_NOTE = (
    "derivedFromLot = 批次自身声明的来源；consumesLot = 工单实际消耗的物料批次。"
    "两路取并集，只走单路径会静默漏数据。"
)


def trace_lot(lot_code: str, direction: str = "forward") -> dict:
    if direction not in ("forward", "backward"):
        return {
            "error": "bad_direction",
            "message": "direction 只能是 forward（产品批次→上游物料）或 backward（物料批次→下游产品）",
        }
    code = (lot_code or "").strip()
    if not code:
        return {"error": "empty_lot_code", "message": "lot_code 不能为空"}

    # lotNo 唯一性断言：SQL 骨架用 `target … LIMIT 1`，重复会静默漏数
    tgt = run_query(
        "SELECT DISTINCT s FROM triples WHERE p = %s AND o = %s ORDER BY s LIMIT 5",
        (P_LOT_NO, code),
    ).rows
    if not tgt:
        return {"error": "not_found", "message": f"未找到 lotNo = {code} 的批次"}
    if len(tgt) > 1:
        return {
            "error": "ambiguous_lotNo",
            "message": f"lotNo {code} 不唯一（命中 {len(tgt)} 个实体），拒绝静默取第一条",
            "candidates": [r[0] for r in tgt],
        }
    iri = tgt[0][0]

    if direction == "forward":
        rows = run_query(
            SQL_TRACE_FORWARD, (P_LOT_NO, code, P_DERIVED, P_PRODUCES, P_CONSUMES)
        ).rows
    else:
        rows = run_query(
            SQL_TRACE_BACKWARD, (P_LOT_NO, code, P_DERIVED, P_CONSUMES, P_PRODUCES)
        ).rows

    agg: dict[str, list[str]] = {}
    for lot_iri, path in rows:
        agg.setdefault(lot_iri, []).append(path)

    iris = sorted(agg)
    meta: dict[str, dict] = {}
    if iris:
        for s, p, o in run_query(SQL_LOT_META, (iris, P_LOT_NO, P_CODE, P_NAME)).rows:
            meta.setdefault(s, {})[local(p)] = o

    lots = []
    for i in iris:
        m = meta.get(i, {})
        lots.append(
            {
                "iri": i,
                "lot_no": m.get("lotNo"),
                "code": m.get("code"),
                "name": m.get("name"),
                "paths": sorted(set(agg[i])),
            }
        )

    return {
        "lot_code": code,
        "direction": direction,
        "target_iri": iri,
        "distinct_lots": len(lots),
        "lots": lots,
        "note": TRACE_NOTE if lots else "两路（derivedFromLot / consumesLot）均无关联批次",
    }


# --------------------------------------------------------------------------
# 5. out_of_spec_params
# --------------------------------------------------------------------------
SQL_OUT_OF_SPEC = """
    SELECT DISTINCT prm.s, wo.o, woc.o, nm.o, v.o, lo.o, up.o
    FROM triples prm
    JOIN triples v  ON v.s  = prm.s AND v.p  = %s
    JOIN triples lo ON lo.s = prm.s AND lo.p = %s
    JOIN triples up ON up.s = prm.s AND up.p = %s
    JOIN triples nm ON nm.s = prm.s AND nm.p = %s
    JOIN triples rec ON rec.p = %s AND rec.o = prm.s
    JOIN triples wo  ON wo.s = rec.s AND wo.p = %s
    LEFT JOIN triples woc ON woc.s = wo.o AND woc.p = %s
    WHERE (v.o::numeric < lo.o::numeric OR v.o::numeric > up.o::numeric)
    {extra}
    ORDER BY wo.o, nm.o
"""


def out_of_spec_params(work_order: str | None = None) -> dict:
    """`work_order` 可传工单 IRI 或工单编码（`inWorkOrder` 存的是 IRI，编码需再跳一次）。"""
    params: list[Any] = [
        P_VALUE,
        P_LOWER,
        P_UPPER,
        P_NAME,
        P_HAS_PARAM,
        P_IN_WO,
        P_CODE,
    ]
    extra = ""
    wo = (work_order or "").strip()
    if wo:
        # 先确认工单存在：否则「不存在的工单」与「良品工单（0 项超差）」都返回 count=0，
        # Agent 无法区分，会把「查不到」误读成「没有超差」。
        exists = run_query(
            "SELECT DISTINCT s FROM triples WHERE s = %s OR (p = %s AND o = %s) LIMIT 2",
            (wo, P_CODE, wo),
        ).rows
        if not exists:
            return {
                "error": "not_found",
                "message": f"未找到工单：{wo}（可传工单 IRI 或工单编码）",
            }
        extra = "AND (wo.o = %s OR woc.o = %s)"
        params.extend([wo, wo])
    rows = run_query(SQL_OUT_OF_SPEC.format(extra=extra), tuple(params)).rows
    items = [
        {
            "parameter": r[0],
            "work_order": r[1],
            "work_order_code": r[2],
            "name": r[3],
            "value": r[4],
            "lower_limit": r[5],
            "upper_limit": r[6],
        }
        for r in rows
    ]
    return {"work_order": wo or None, "count": len(items), "items": items}


# --------------------------------------------------------------------------
# 6. graph_view
# --------------------------------------------------------------------------
SQL_WALK = """
    WITH RECURSIVE walk(node, depth) AS (
        SELECT %s::text, 0
        UNION
        SELECT CASE WHEN e.s = w.node THEN e.o ELSE e.s END, w.depth + 1
        FROM walk w
        JOIN triples e ON (e.s = w.node OR e.o = w.node)
        WHERE w.depth < %s AND e.o_kind = 'uri' AND e.p <> %s
    )
"""
# 遍历口径与取边口径必须一致：**遍历只走最终会画出来的边**（不含 rdf:type）。
# 过去 walk 走 type 边、edges 不走，导致「枢纽类」爆炸：任一实例 → 某个类 → 该类全部实例
# （实例 rdf:type owl:NamedIndividual 时，owl:NamedIndividual 是所有个体共享的枢纽类，
#  两步即可走到全部个体）。表现是 depth 参数失效：d2 与 d3 节点/边数完全相同。
# 现在 d2 严格少于 d3（实测 CELL-LOT-2612-A02：d2 40/78、d3 72/160）。

SQL_GRAPH_NODES = (
    SQL_WALK
    + """
    SELECT node, min(depth) AS d FROM walk
    WHERE node NOT LIKE %s AND node NOT LIKE %s
    GROUP BY node ORDER BY d, node LIMIT %s
"""
)

SQL_GRAPH_EDGES = (
    SQL_WALK
    + """
    , nodes AS (SELECT node, min(depth) AS d FROM walk GROUP BY node)
    SELECT e.s, e.p, e.o
    FROM triples e
    JOIN nodes ns ON ns.node = e.s
    JOIN nodes no ON no.node = e.o
    WHERE e.o_kind = 'uri'
      AND e.p <> %s
      AND e.s NOT LIKE %s AND e.s NOT LIKE %s
      AND e.o NOT LIKE %s AND e.o NOT LIKE %s
    ORDER BY least(ns.d, no.d), greatest(ns.d, no.d), e.s, e.p, e.o
    LIMIT %s
"""
)

SQL_LABELS_OF = "SELECT DISTINCT s, o FROM triples WHERE p = %s AND s = ANY(%s)"


def graph_view(identifier: str, depth: int = 2) -> dict:
    try:
        d = int(depth)
    except (TypeError, ValueError):
        return {"error": "bad_depth", "message": "depth 必须是整数"}
    if d < 0 or d > MAX_DEPTH:
        return {
            "error": "depth_out_of_range",
            "message": f"depth 必须在 0–{MAX_DEPTH} 之间（实测 d3 已有 72 节点 / 160 边）",
        }
    iri, err = resolve_entity(identifier)
    if err:
        return err

    # 词汇节点与 rdf:type 边已在 SQL 侧过滤，LIMIT 预算等于「可见边」预算。
    # Python 侧保留同样的判断作为兜底（幂等，不应再改变结果）。
    nres = run_query(
        SQL_GRAPH_NODES,
        (iri, d, RDF_TYPE, VOCAB_LIKE[0], VOCAB_LIKE[1], NODE_LIMIT + 1),
        max_rows=NODE_LIMIT,
    )
    eres = run_query(
        SQL_GRAPH_EDGES,
        (
            iri,
            d,
            RDF_TYPE,
            RDF_TYPE,
            VOCAB_LIKE[0],
            VOCAB_LIKE[1],
            VOCAB_LIKE[0],
            VOCAB_LIKE[1],
            EDGE_LIMIT + 1,
        ),
        max_rows=EDGE_LIMIT,
    )

    nodes_raw = [r[0] for r in nres.rows]
    keep = {n for n in nodes_raw if not is_vocab(n)}
    edges = [
        (s, p, o)
        for s, p, o in eres.rows
        if p != RDF_TYPE and s in keep and o in keep
    ]
    # 「深图 ⊇ 浅图」的结构性保证（不要改坏）：
    # 节点按 min(depth) 升序、边按 (least, greatest) 升序，两者截断都取**前缀**。
    # 一条边出现在 depth=k 的图里，当且仅当它两端 min(depth) 都 ≤ k，即 greatest ≤ k；
    # 因此浅图的全部边必然排在深图独有边之前，节点同理（浅层节点先出）。
    # 所以即使 keep 来自被 NODE_LIMIT 截断的节点集，浅图的边也不会被深图的边挤掉。
    # 过滤 3：丢弃孤立节点（owl#Class 过滤后会变成孤立点）；根节点始终保留
    touched = {iri}
    for s, _p, o in edges:
        touched.add(s)
        touched.add(o)
    nodes = [n for n in nodes_raw if n in keep and n in touched]

    labels: dict[str, str] = {}
    if nodes:
        for s, o in run_query(SQL_LABELS_OF, (P_NAME, nodes)).rows:
            labels.setdefault(s, o)

    return {
        "root": iri,
        "depth": d,
        "node_count": len(nodes),
        "edge_count": len(edges),
        "truncated": nres.truncated or eres.truncated,
        "nodes": [
            {
                "id": n,
                "label": labels.get(n) or local(n),
                "is_root": n == iri,
            }
            for n in nodes
        ],
        "edges": [{"from": s, "to": o, "label": local(p)} for s, p, o in edges],
    }


# --------------------------------------------------------------------------
# 7. readonly_sql（逃生舱：不参数化、不做语句分类）
# --------------------------------------------------------------------------
def readonly_sql(sql: str, source: str = DEFAULT_SOURCE) -> dict:
    text = (sql or "").strip()
    if not text:
        return {"error": "empty_sql", "message": "sql 不能为空"}
    sets = run_query_multi(text, max_rows=SQL_ROW_LIMIT, source=source)
    if not sets:
        return {
            "columns": [],
            "row_count": 0,
            "truncated": False,
            "result_sets": [],
            "result_set_count": 0,
            "note": "未返回任何结果集（语句可能不是查询，例如 SET）",
        }
    first = sets[0]
    return {
        "columns": first.columns,
        "row_count": len(first.rows),
        "truncated": any(s.truncated for s in sets),
        "rows": [list(r) for r in first.rows],
        "result_set_count": len(sets),
        "result_sets": [
            {
                "columns": s.columns,
                "row_count": len(s.rows),
                "truncated": s.truncated,
                "rows": [list(r) for r in s.rows],
            }
            for s in sets
        ],
    }


# --------------------------------------------------------------------------
# 8. SPARQL 数据层（Ontop）
# --------------------------------------------------------------------------
# 为什么要这一层：SQL 通路是「手写谓词常量」的，Agent 查「所有设备」必须自己拼
# `type = Coater or type = Roller or ...`；Ontop 通路把本体当语义层，
# `?x a mes:Equipment` 就能查出全部子类实例（实测 7 个，含 Coater/Roller）。
# 两者读同一份 PG 数据 —— 不复制、不落 RDF 副本。

_SPARQL_READ_FORMS = ("SELECT", "ASK")
_SPARQL_WRITE_FORMS = (
    "INSERT",
    "DELETE",
    "LOAD",
    "CLEAR",
    "CREATE",
    "DROP",
    "COPY",
    "MOVE",
    "ADD",
)


def sparql_form(text: str) -> str:
    """取 SPARQL 的查询形式（SELECT / ASK / UPDATE / …）。

    逐字符扫描，**跳过** `<IRI>` 与 `"字符串"` 区域后再处理 `#` 注释——
    否则 `mes-battery#` 这种 IRI 里的 `#` 会被误当注释起点。
    不用正则，是为了不引入「语句分类正则」这一类容易写漏的判断。
    """
    i, n, kept = 0, len(text), []
    while i < n:
        ch = text[i]
        if ch == "<":
            j = text.find(">", i)
            i = (j + 1) if j != -1 else n
            continue
        if ch == '"':
            j = text.find('"', i + 1)
            i = (j + 1) if j != -1 else n
            continue
        if ch == "#":
            j = text.find("\n", i)
            i = (j + 1) if j != -1 else n
            continue
        kept.append(ch)
        i += 1
    for token in "".join(kept).split():
        up = token.upper()
        if up in _SPARQL_READ_FORMS or up in _SPARQL_WRITE_FORMS:
            return up
    return "UNKNOWN"


def _sparql_http(query: str) -> dict:
    """打 Ontop SPARQL 端点。返回原始 JSON-LD 结果或错误 dict。"""
    url = SPARQL_ENDPOINT + "?" + urllib.parse.urlencode({"query": query})
    req = urllib.request.Request(
        url, headers={"Accept": "application/sparql-results+json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=SPARQL_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:400]
        return {"error": "sparql_error", "status": exc.code, "message": body}
    except urllib.error.URLError as exc:
        return {
            "error": "endpoint_unreachable",
            "message": f"{exc.reason}（端点 {SPARQL_ENDPOINT}；Ontop 容器是否在跑？）",
        }
    except json.JSONDecodeError as exc:
        return {"error": "sparql_error", "message": f"响应不是合法 JSON：{exc}"}
    except Exception as exc:
        return {"error": "sparql_error", "message": f"{type(exc).__name__}: {exc}"}


def sparql_query(sparql: str) -> dict:
    """只读 SPARQL 查询（仅 SELECT / ASK）。

    与 `readonly_sql` 同样的定位：逃生舱，不做语句级细粒度限制。
    护栏有三道：查询形式白名单（只放行 SELECT/ASK）、HTTP 超时、返回行数上限。
    """
    text = (sparql or "").strip()
    if not text:
        return {"error": "empty_sparql", "message": "sparql 不能为空"}
    form = sparql_form(text)
    if form not in _SPARQL_READ_FORMS:
        return {
            "error": "readonly_only",
            "message": f"只允许 SELECT / ASK 查询，收到 {form}",
        }
    payload = _sparql_http(text)
    if "error" in payload:
        return payload

    if "boolean" in payload:  # ASK
        return {
            "query_form": "ASK",
            "boolean": bool(payload["boolean"]),
            "row_count": 1,
            "truncated": False,
        }

    bindings = payload.get("results", {}).get("bindings", [])
    truncated = len(bindings) > SPARQL_ROW_LIMIT
    if truncated:
        bindings = bindings[:SPARQL_ROW_LIMIT]
    columns = list(bindings[0].keys()) if bindings else []
    rows = [[b.get(c, {}).get("value") for c in columns] for b in bindings]
    value_types = {
        c: (
            bindings[0][c].get("datatype")
            or ("rdf:langString" if bindings[0][c].get("xml:lang") else "xsd:string")
        )
        for c in columns
        if c in bindings[0]
    }
    return {
        "query_form": "SELECT",
        "columns": columns,
        "value_types": value_types,
        "row_count": len(rows),
        "truncated": truncated,
        "rows": rows,
    }


def entities_by_type(type_iri: str, limit: int = 50) -> dict:
    """按类查实例 —— **含子类推理**，这是 Ontop 通路相对 SQL 通路的核心增量。

    `type_iri` 必须是完整 IRI（端点不认前缀名，前缀名要在查询里自己 PREFIX）。
    """
    iri = (type_iri or "").strip()
    if not iri:
        return {"error": "empty_type_iri", "message": "type_iri 不能为空"}
    if not iri.startswith(("http://", "https://", "urn:")):
        return {
            "error": "bad_type_iri",
            "message": "type_iri 必须是完整 IRI，例如 http://example.org/mes-battery#Equipment",
        }
    limit = max(1, min(int(limit), 500))
    query = (
        "PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>\n"
        f"PREFIX mes: <{MES}>\n"
        "SELECT ?s ?name WHERE {\n"
        f"  ?s rdf:type <{iri}> .\n"
        "  OPTIONAL { ?s mes:name ?name }\n"
        f"}}\nLIMIT {limit + 1}"
    )
    res = sparql_query(query)
    if "error" in res:
        return res
    rows = res.get("rows", [])
    truncated = len(rows) > limit
    if truncated:
        rows = rows[:limit]
    return {
        "type_iri": iri,
        "limit": limit,
        "row_count": len(rows),
        "truncated": truncated,
        "note": "结果含子类实例（Ontop 按本体做推理），SQL 通路做不到这一点",
        "entities": [
            {"iri": r[0], "local_name": local(r[0]), "name": (r[1] if len(r) > 1 else None)}
            for r in rows
        ],
    }


# --------------------------------------------------------------------------
# 9. schema 本体查询层（bat2024：关系库物理 schema 的概念化）
# --------------------------------------------------------------------------
# 这份本体**不是业务数据**，而是「关系库 → 概念 schema」的映射：
#   类        = 一张物理表   （phys:tableName / phys:primaryKey / phys:schemaName）
#   对象属性  = 一条外键关系  （phys:fromColumns → phys:toColumns，
#                              mappingStyle = FOREIGN_KEY / JOIN_TABLE）
#   数据属性  = 一个字段      （phys:columnName，rdfs:range = xsd 类型）
#   个体      = 只有 10 个    → 这层**不做实例查询**，只做 schema 查询。
#
# 与 MES 演示库**物理隔离**（不同 PostgreSQL 库、不同 DSN、不同命名空间），
# 见 SOURCES。查询必须显式传 source —— 不会「顺手」落到另一个库上。

RDFS_LABEL = RDFS + "label"
RDFS_COMMENT = RDFS + "comment"
RDFS_DOMAIN = RDFS + "domain"
RDFS_RANGE = RDFS + "range"
SKOS_ALT_LABEL = "http://www.w3.org/2002/07/skos/core#altLabel"

PHYS_TABLE_NAME = BAT2024_PHYS + "tableName"
PHYS_COLUMN_NAME = BAT2024_PHYS + "columnName"
PHYS_SCHEMA_NAME = BAT2024_PHYS + "schemaName"
PHYS_PRIMARY_KEY = BAT2024_PHYS + "primaryKey"
PHYS_MAPPING_STYLE = BAT2024_PHYS + "mappingStyle"
PHYS_FROM_COLUMNS = BAT2024_PHYS + "fromColumns"
PHYS_TO_COLUMNS = BAT2024_PHYS + "toColumns"
PHYS_FROM_COLUMN_ORDER = BAT2024_PHYS + "fromColumnOrder"
PHYS_TO_COLUMN_ORDER = BAT2024_PHYS + "toColumnOrder"
PHYS_TO_TABLE_NAME = BAT2024_PHYS + "toTableName"
PHYS_OBSERVED_CARDINALITY = BAT2024_PHYS + "observedCardinality"
PHYS_JOIN_TABLE = BAT2024_PHYS + "joinTable"
PHYS_JOIN_FROM_COLUMNS = BAT2024_PHYS + "joinFromColumns"
PHYS_JOIN_TO_COLUMNS = BAT2024_PHYS + "joinToColumns"

SCHEMA_KIND_TYPES = {
    "class": OWL + "Class",
    "object_property": OWL + "ObjectProperty",
    "datatype_property": OWL + "DatatypeProperty",
}
SCHEMA_KIND_LABELS = {
    "individual": "命名个体",
    "class": "类（物理表）",
    "object_property": "对象属性（外键关系）",
    "datatype_property": "数据属性（字段）",
}
# 检索结果的类别优先级：类最上（回答「有哪些表」），字段最下（动辄上千条）。
SCHEMA_KIND_ORDER = {"individual": -1, "class": 0, "object_property": 1, "datatype_property": 2}
SCHEMA_KINDS = ("individual", "class", "object_property", "datatype_property")
SCHEMA_MAX_LIMIT = 200
# 单页默认回多少个字段（LLM 上下文预算）。字段多的表用 offset 翻页取全部，
# 所以「页大小」不再等于「这张表有多少字段」——早期版本把两者混为一谈，
# 结果 BAT_PD_PRODUCT1（真实 965 列）的 column_count 被报成 61。
SCHEMA_COLUMN_CAP = 40
SCHEMA_COLUMN_LIMIT_MAX = 500  # 单页字段上限：宽表一页取完更省事
SCHEMA_RELATION_CAP = 200  # 单张表最多回多少条外键关系（实测真实最大 39）
SCHEMA_CANDIDATE_CAP = 4000  # 关键词候选集上限，防止 ILIKE 命中上万行


def _kind_of_types(types: list[str]) -> str:
    """按 rdf:type 判定词表类别，**字段优先**。

    源本体里有 1,651 个属性同时被标成 ObjectProperty 与 DatatypeProperty
    （全是主键列：既有 phys:columnName，又没有 phys:toTableName / mappingStyle）。
    按 rdf:type 直接归类会把主键当成「外键关系」，凭空多出 1,651 条没有目标表的关系。
    所以规则是：标了 DatatypeProperty 就是字段，否则才是关系。
    """
    if OWL + "NamedIndividual" in types:
        return "individual"
    if SCHEMA_KIND_TYPES["class"] in types:
        return "class"
    if SCHEMA_KIND_TYPES["datatype_property"] in types:
        return "datatype_property"
    if SCHEMA_KIND_TYPES["object_property"] in types:
        return "object_property"
    return "unknown"


def _prop_kind(types: list[str]) -> str:
    """属性归类：字段（column）还是关系（relation）。"""
    kind = _kind_of_types(types)
    if kind == "datatype_property":
        return "column"
    if kind == "object_property":
        return "relation"
    return "unknown"


def _schema_source(source: str | None) -> tuple[Source | None, dict | None]:
    """校验数据源。返回 `(src, error)`，二者必有其一为 None。"""
    try:
        src = resolve_source(source)
    except UnknownSource as exc:
        return None, {
            "error": "unknown_source",
            "message": exc.args[0],
            "available_sources": sorted(SOURCES),
        }
    return src, None


def _json_list(raw: str | None) -> list:
    """把本体里存成 JSON 数组字面量的值解析成列表（解析失败就原样单元素返回）。"""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return [raw]
    return parsed if isinstance(parsed, list) else [parsed]


# --- 1. schema_stats：规模摘要（给 LLM 的第一眼，永远是小输出）---
SQL_SCHEMA_COUNTS = """
    SELECT
      (SELECT count(*) FROM triples)                              AS triples,
      (SELECT count(DISTINCT s) FROM triples)                      AS subjects,
      (SELECT count(*) FROM triples WHERE p = %s AND o = %s)       AS classes,
      (SELECT count(*) FROM triples WHERE p = %s AND o = %s)       AS object_properties,
      (SELECT count(*) FROM triples WHERE p = %s AND o = %s)       AS datatype_properties,
      (SELECT count(*) FROM triples WHERE p = %s AND o = %s)       AS individuals,
      (SELECT count(DISTINCT o) FROM triples WHERE p = %s)         AS tables,
      (SELECT count(DISTINCT o) FROM triples WHERE p = %s)         AS schemas
"""

SQL_SCHEMA_STYLE = """
    SELECT o, count(*) FROM triples WHERE p = %s GROUP BY o ORDER BY 2 DESC
"""

SQL_SCHEMA_BY_SCHEMA = """
    SELECT sc.o, count(*) FROM triples sc
    JOIN triples ty ON ty.s = sc.s AND ty.p = %s AND ty.o = %s
    WHERE sc.p = %s GROUP BY sc.o ORDER BY 2 DESC LIMIT %s
"""


def schema_stats(source: str = "bat2024") -> dict:
    """schema 本体的规模摘要：类/属性/表/外键各多少。

    只给计数与分布，**不吐全量清单** —— bat2024 有 1766 类 / 52487 数据属性，
    全量返回会直接撑爆 LLM 上下文。要清单用 `schema_search`。
    """
    src, err = _schema_source(source)
    if err:
        return err
    row = run_query(
        SQL_SCHEMA_COUNTS,
        (
            RDF_TYPE,
            OWL + "Class",
            RDF_TYPE,
            OWL + "ObjectProperty",
            RDF_TYPE,
            OWL + "DatatypeProperty",
            RDF_TYPE,
            OWL + "NamedIndividual",
            PHYS_TABLE_NAME,
            PHYS_SCHEMA_NAME,
        ),
        source=src.key,
    ).rows[0]
    styles = {
        o: n
        for o, n in run_query(
            SQL_SCHEMA_STYLE, (PHYS_MAPPING_STYLE,), source=src.key
        ).rows
    }
    by_schema = [
        {"schema": o, "classes": n}
        for o, n in run_query(
            SQL_SCHEMA_BY_SCHEMA,
            (RDF_TYPE, OWL + "Class", PHYS_SCHEMA_NAME, 20),
            source=src.key,
        ).rows
    ]
    relation_count = styles.get("FOREIGN_KEY", 0) + styles.get("JOIN_TABLE", 0)
    return {
        "source": src.key,
        "source_label": src.label,
        "source_kind": src.kind,
        "namespace": src.namespace,
        "triples": row[0],
        "subjects": row[1],
        "class_count": row[2],
        "object_property_count": row[3],
        "datatype_property_count": row[4],
        "individual_count": row[5],
        "table_count": row[6],
        "schema_count": row[7],
        "relation_count": relation_count,
        "primary_key_column_count": row[3] - relation_count,
        "mapping_styles": styles,
        "classes_by_schema": by_schema,
        "note": (
            "类=物理表、对象属性=外键关系、数据属性=字段；"
            "命名个体可用 individual 查询，当前 bat2024 无生产流水。"
            f"注意：{row[3] - relation_count} 个主键列被同时标成 ObjectProperty 与 "
            "DatatypeProperty（源本体如此），relation_count 才是真正的外键关系数。"
        ),
        "available_sources": sorted(SOURCES),
    }


# --- 2. schema_search：按关键词找类/属性（分页，小输出）---
# 先在谓词索引上做关键词过滤，再回表取详情：
# 直接对 triples 做 ILIKE + 多表 join 会扫 44.6 万行（实测 >3s，会被定时器取消）。
SQL_SCHEMA_CANDIDATES = """
    SELECT s FROM triples WHERE p = %s AND o ILIKE %s
    UNION
    SELECT s FROM triples WHERE p = %s AND o ILIKE %s
    UNION
    SELECT s FROM triples WHERE p = %s AND o ILIKE %s
    UNION
    SELECT s FROM triples WHERE p = %s AND o ILIKE %s
    UNION
    SELECT s FROM triples WHERE s LIKE %s AND s ILIKE %s
    LIMIT %s
"""

SQL_SCHEMA_CANDIDATE_DETAIL = """
    SELECT ty.s, ty.o, l.o, alt.o, cm.o, tbl.o
    FROM triples ty
    LEFT JOIN triples l   ON l.s   = ty.s AND l.p   = %s
    LEFT JOIN triples alt ON alt.s = ty.s AND alt.p = %s
    LEFT JOIN triples cm  ON cm.s  = ty.s AND cm.p  = %s
    LEFT JOIN triples tbl ON tbl.s = ty.s AND tbl.p = %s
    WHERE ty.p = %s AND ty.s = ANY(%s)
    ORDER BY ty.s
"""


def schema_search(
    keyword: str, kind: str = "all", limit: int = 30, source: str = "bat2024"
) -> dict:
    """按关键词搜索类/属性。

    kind ∈ individual | class | object_property | datatype_property | all。
    关键词同时匹配：中文 label、英文 altLabel、物理表名、字段名、IRI 本地名、注释。
    """
    src, err = _schema_source(source)
    if err:
        return err
    kw = (keyword or "").strip()
    kind = (kind or "all").strip()
    if not kw and kind != "individual":
        return {"error": "empty_keyword", "message": "keyword 不能为空"}
    if kind not in ("all",) + SCHEMA_KINDS:
        return {
            "error": "bad_kind",
            "message": f"kind 只能是 all / {' / '.join(SCHEMA_KINDS)}",
        }
    limit = max(1, min(int(limit), SCHEMA_MAX_LIMIT))
    like = f"%{kw}%"
    if kind == "individual":
        # 从命名个体出发，避免大量字段挤占候选集。
        cands = run_query(
            """SELECT DISTINCT i.s FROM triples i JOIN triples v ON v.s = i.s
               WHERE i.p = %s AND i.o = %s
                 AND (i.s ILIKE %s OR (v.p IN (%s, %s, %s) AND v.o ILIKE %s))
               ORDER BY i.s LIMIT %s""",
            (RDF_TYPE, OWL + "NamedIndividual", like, RDF_TYPE, RDFS_LABEL,
             RDFS_COMMENT, like, SCHEMA_CANDIDATE_CAP),
            source=src.key,
        ).rows
    else:
        cands = run_query(
            SQL_SCHEMA_CANDIDATES,
            (
                RDFS_LABEL,
                like,
                SKOS_ALT_LABEL,
                like,
                PHYS_TABLE_NAME,
                like,
                PHYS_COLUMN_NAME,
                like,
                src.namespace + "%",
                like,
                SCHEMA_CANDIDATE_CAP,
            ),
            source=src.key,
        ).rows
    if not cands:
        return {
            "source": src.key,
            "keyword": kw,
            "kind": kind,
            "match_count": 0,
            "matches": [],
            "note": "没有命中；可换用中文 label、英文名或物理表名再试。",
        }
    iris = [r[0] for r in cands]
    rows = run_query(
        SQL_SCHEMA_CANDIDATE_DETAIL,
        (RDFS_LABEL, SKOS_ALT_LABEL, RDFS_COMMENT, PHYS_TABLE_NAME, RDF_TYPE, iris),
        source=src.key,
    ).rows
    # 同一主体可能有多个 rdf:type（主键列同时是 ObjectProperty 与 DatatypeProperty），
    # 先按主体归并类型，再按「字段优先」定 kind，最后按请求的 kind 过滤。
    by_subject: dict[str, dict] = {}
    for s, o, label, alt, comment, table in rows:
        entry = by_subject.setdefault(
            s,
            {
                "types": [],
                "label": label,
                "alt_label": alt,
                "comment": comment,
                "table": table,
            },
        )
        entry["types"].append(o)
    out = []
    for s, e in by_subject.items():
        kind_key = _kind_of_types(e["types"])
        if kind_key == "unknown":
            continue
        if kind != "all" and kind_key != kind:
            continue
        out.append(
            {
                "iri": s,
                "name": local(s),
                "kind": kind_key,
                **({"classes": sorted(t for t in e["types"] if t.startswith(src.namespace))}
                   if kind_key == "individual" else {}),
                "kind_label": SCHEMA_KIND_LABELS.get(kind_key, kind_key),
                "label": e["label"],
                "alt_label": e["alt_label"],
                "comment": (e["comment"][:160] if e["comment"] else None),
                "table": e["table"],
            }
        )
    out.sort(key=lambda m: (m["iri"]))
    # 排序：先按类别（类 → 关系 → 字段），再按 IRI。
    # 否则 kind=all 时会被上万个字段属性淹没（实测「WIPORDER」命中 1354 个字段 vs 33 个类），
    # Agent 限 30 条就只看得到字段，看不到「有哪些表」。
    out.sort(key=lambda m: (SCHEMA_KIND_ORDER.get(m["kind"], 9), m["iri"]))
    return {
        "source": src.key,
        "keyword": kw,
        "kind": kind,
        "kind_label": SCHEMA_KIND_LABELS.get(kind, "全部"),
        "match_count": len(out),
        "truncated": len(out) > limit,
        "matches": out[:limit],
    }


# --- 3. schema_class_detail：一个类（= 一张物理表）的详情 ---
SQL_SCHEMA_SUBJECT = "SELECT p, o, o_kind FROM triples WHERE s = %s ORDER BY p, o"
# 不设 LIMIT：字段多的表有 900+ 个属性，截断会让 column_count 变成假数字，
# 还会把外键关系整个挤掉（列名按字母序排在关系前面）。
SQL_SCHEMA_DOMAIN_PROPS = (
    "SELECT DISTINCT s FROM triples WHERE p = %s AND o = %s ORDER BY s"
)
SQL_SCHEMA_PROP_TYPES = "SELECT s, o FROM triples WHERE s = ANY(%s) AND p = %s"
SQL_SCHEMA_PROP_FIELDS = """
    SELECT s, p, o FROM triples
    WHERE s = ANY(%s) AND p = ANY(%s)
    ORDER BY s, p
"""


def _subject_facts(iri: str, source: str) -> dict[str, list[str]]:
    facts: dict[str, list[str]] = {}
    for p, o, _kind in run_query(
        SQL_SCHEMA_SUBJECT, (iri,), source=source
    ).rows:
        facts.setdefault(p, []).append(o)
    return facts


def schema_class_detail(
    iri: str,
    source: str = "bat2024",
    offset: int = 0,
    limit: int = SCHEMA_COLUMN_CAP,
) -> dict:
    """一个类（物理表）的详情：中文名、物理表名、主键、字段与外键。

    字段可能非常多（最宽的 BAT_PD_PRODUCT1 有 965 列），所以约定：

    - `column_count` / `relation_count` 是**真实总数**，不是本次返回的条数；
    - `columns` 是**分页**结果：还有字段就用 `offset` 继续翻，
      返回里的 `next_offset` 直接给出下一次要传的 offset；
    - 每个字段都带 `iri`，可以原样喂给 schema_property_detail，不用自己拼。

    实测（2026-12，bat2024 库）：BAT_WIP_ORDER 51 字段 + 1 外键，
    BAT_PD_PRODUCT1 965 字段 + 0 外键。
    """
    src, err = _schema_source(source)
    if err:
        return err
    key = (iri or "").strip()
    if not key:
        return {"error": "empty_iri", "message": "iri 不能为空"}
    facts = _subject_facts(key, src.key)
    if not facts:
        return {"error": "not_found", "message": f"未找到 IRI：{key}"}
    if SCHEMA_KIND_TYPES["class"] not in facts.get(RDF_TYPE, []):
        return {
            "error": "not_a_class",
            "message": f"{key} 不是类（改用 schema_property_detail 查属性）",
            "types": [local(t) for t in facts.get(RDF_TYPE, [])],
        }

    prop_iris = [
        r[0]
        for r in run_query(
            SQL_SCHEMA_DOMAIN_PROPS, (RDFS_DOMAIN, key), source=src.key
        ).rows
    ]
    types_by_prop: dict[str, set[str]] = {}
    if prop_iris:
        for s, o in run_query(
            SQL_SCHEMA_PROP_TYPES, (prop_iris, RDF_TYPE), source=src.key
        ).rows:
            types_by_prop.setdefault(s, set()).add(o)

    # 字段优先口径（与 _kind_of_types 一致）：同时双标的主键列算字段；
    # 只标 ObjectProperty 的才是真外键关系。
    dt_type = SCHEMA_KIND_TYPES["datatype_property"]
    obj_type = SCHEMA_KIND_TYPES["object_property"]
    column_iris = [s for s in prop_iris if dt_type in types_by_prop.get(s, ())]
    relation_iris = [
        s
        for s in prop_iris
        if obj_type in types_by_prop.get(s, ())
        and dt_type not in types_by_prop.get(s, ())
    ]

    try:
        offset = max(0, int(offset))
    except (TypeError, ValueError):
        offset = 0
    try:
        limit = max(1, min(int(limit), SCHEMA_COLUMN_LIMIT_MAX))
    except (TypeError, ValueError):
        limit = SCHEMA_COLUMN_CAP
    page_iris = column_iris[offset : offset + limit]
    rel_page = relation_iris[:SCHEMA_RELATION_CAP]

    prop_facts: dict[str, dict[str, list[str]]] = {}
    wanted_iris = page_iris + rel_page
    if wanted_iris:
        wanted = [
            RDF_TYPE,
            RDFS_LABEL,
            RDFS_RANGE,
            PHYS_COLUMN_NAME,
            PHYS_MAPPING_STYLE,
            PHYS_TO_TABLE_NAME,
            PHYS_FROM_COLUMNS,
            PHYS_TO_COLUMNS,
            PHYS_OBSERVED_CARDINALITY,
            PHYS_JOIN_TABLE,
        ]
        for s, p, o in run_query(
            SQL_SCHEMA_PROP_FIELDS, (wanted_iris, wanted), source=src.key
        ).rows:
            prop_facts.setdefault(s, {}).setdefault(p, []).append(o)

    columns, relations = [], []
    for s, f in prop_facts.items():
        kind = _prop_kind(f.get(RDF_TYPE, []))
        if kind == "column":
            columns.append(
                {
                    "iri": s,
                    "column": (f.get(PHYS_COLUMN_NAME) or f.get(RDFS_LABEL) or [None])[0],
                    # 只给类型短名（xsd:integer），完整 IRI 对建模没有额外信息量
                    "type": local((f.get(RDFS_RANGE) or [""])[0]) or None,
                }
            )
        elif kind == "relation":
            relations.append(
                {
                    "iri": s,
                    "name": local(s),
                    "target": (f.get(RDFS_RANGE) or [None])[0],
                    "target_table": (f.get(PHYS_TO_TABLE_NAME) or [None])[0],
                    "mapping_style": (f.get(PHYS_MAPPING_STYLE) or [None])[0],
                    "from_columns": f.get(PHYS_FROM_COLUMNS, []),
                    "to_columns": f.get(PHYS_TO_COLUMNS, []),
                    "cardinality": (f.get(PHYS_OBSERVED_CARDINALITY) or [None])[0],
                    "join_table": (f.get(PHYS_JOIN_TABLE) or [None])[0],
                }
            )
    columns.sort(key=lambda c: (c["column"] or ""))
    has_more = offset + len(page_iris) < len(column_iris)
    return {
        "source": src.key,
        "iri": key,
        "name": local(key),
        "label": (facts.get(RDFS_LABEL) or [None])[0],
        "alt_label": (facts.get(SKOS_ALT_LABEL) or [None])[0],
        "comment": (facts.get(RDFS_COMMENT) or [None])[0],
        "table": (facts.get(PHYS_TABLE_NAME) or [None])[0],
        "db_schema": (facts.get(PHYS_SCHEMA_NAME) or [None])[0],
        "primary_key": _json_list((facts.get(PHYS_PRIMARY_KEY) or [None])[0]),
        # 真实总数
        "column_count": len(column_iris),
        "relation_count": len(relation_iris),
        # 分页
        "column_offset": offset,
        "column_page_size": limit,
        "columns": columns,
        "has_more_columns": has_more,
        "next_offset": offset + len(page_iris) if has_more else None,
        "columns_truncated": has_more,
        "relations": relations,
        "relations_truncated": len(relation_iris) > SCHEMA_RELATION_CAP,
        "truncated": len(relation_iris) > SCHEMA_RELATION_CAP,
    }


# --- 4. schema_property_detail：一个属性（字段 / 外键）的详情 ---
def schema_property_detail(iri: str, source: str = "bat2024") -> dict:
    """一个属性的详情：字段 → 所属表 / 外键 → 目标表。"""
    src, err = _schema_source(source)
    if err:
        return err
    key = (iri or "").strip()
    if not key:
        return {"error": "empty_iri", "message": "iri 不能为空"}
    facts = _subject_facts(key, src.key)
    if not facts:
        return {"error": "not_found", "message": f"未找到 IRI：{key}"}
    types = facts.get(RDF_TYPE, [])
    kind_key = next((k for k, v in SCHEMA_KIND_TYPES.items() if v in types), "unknown")
    domain = (facts.get(RDFS_DOMAIN) or [None])[0]
    rng = (facts.get(RDFS_RANGE) or [None])[0]

    def label_of(target: str | None) -> str | None:
        if not target:
            return None
        rows = run_query(
            "SELECT o FROM triples WHERE s = %s AND p = %s LIMIT 1",
            (target, RDFS_LABEL),
            source=src.key,
        ).rows
        return rows[0][0] if rows else None

    def table_of(target: str | None) -> str | None:
        if not target:
            return None
        rows = run_query(
            "SELECT o FROM triples WHERE s = %s AND p = %s LIMIT 1",
            (target, PHYS_TABLE_NAME),
            source=src.key,
        ).rows
        return rows[0][0] if rows else None

    return {
        "source": src.key,
        "iri": key,
        "name": local(key),
        "kind": kind_key,
        "kind_label": SCHEMA_KIND_LABELS.get(kind_key, kind_key),
        "label": (facts.get(RDFS_LABEL) or [None])[0],
        "comment": (facts.get(RDFS_COMMENT) or [None])[0],
        "domain": domain,
        "domain_label": label_of(domain),
        "domain_table": table_of(domain),
        "range": rng,
        "range_label": label_of(rng),
        "column": (facts.get(PHYS_COLUMN_NAME) or [None])[0],
        "table": (facts.get(PHYS_TABLE_NAME) or [None])[0],
        "db_schema": (facts.get(PHYS_SCHEMA_NAME) or [None])[0],
        "mapping_style": (facts.get(PHYS_MAPPING_STYLE) or [None])[0],
        "from_columns": facts.get(PHYS_FROM_COLUMNS, []),
        "to_columns": facts.get(PHYS_TO_COLUMNS, []),
        "from_column_order": _json_list((facts.get(PHYS_FROM_COLUMN_ORDER) or [None])[0]),
        "to_column_order": _json_list((facts.get(PHYS_TO_COLUMN_ORDER) or [None])[0]),
        "target_table": (facts.get(PHYS_TO_TABLE_NAME) or [None])[0],
        "cardinality": (facts.get(PHYS_OBSERVED_CARDINALITY) or [None])[0],
        "join_table": (facts.get(PHYS_JOIN_TABLE) or [None])[0],
        "join_from_columns": facts.get(PHYS_JOIN_FROM_COLUMNS, []),
        "join_to_columns": facts.get(PHYS_JOIN_TO_COLUMNS, []),
    }


# --- 5. schema_table_map：关系库视角（表 ↔ 类 ↔ 外键）---
SQL_SCHEMA_TABLE_CLASS = """
    SELECT ty.s, l.o
    FROM triples tbl
    JOIN triples ty ON ty.s = tbl.s AND ty.p = %s AND ty.o = %s
    LEFT JOIN triples l ON l.s = ty.s AND l.p = %s
    WHERE tbl.p = %s AND tbl.o ILIKE %s
    ORDER BY tbl.o
    LIMIT %s
"""

SQL_SCHEMA_TABLE_PROPS = """
    SELECT s, p, o FROM triples
    WHERE p = ANY(%s) AND o = %s
    ORDER BY s
"""

SQL_SCHEMA_TABLE_PROP_FIELDS = """
    SELECT s, p, o FROM triples
    WHERE s = ANY(%s) AND p = ANY(%s)
    ORDER BY s, p
"""


def schema_table_map(keyword: str, limit: int = 10, source: str = "bat2024") -> dict:
    """按物理表名反查类与外键关系：这张表是谁？它连着谁？谁连着它？

    这是面向「关系库 → 本体」落库分析的入口：给一个表名，
    拿到它在本体里的类、中文名、主键、字段数、出向与入向外键。
    """
    src, err = _schema_source(source)
    if err:
        return err
    kw = (keyword or "").strip()
    if not kw:
        return {"error": "empty_keyword", "message": "keyword 不能为空"}
    limit = max(1, min(int(limit), 50))
    rows = run_query(
        SQL_SCHEMA_TABLE_CLASS,
        (RDF_TYPE, OWL + "Class", RDFS_LABEL, PHYS_TABLE_NAME, f"%{kw}%", limit),
        source=src.key,
    ).rows
    tables = []
    for class_iri, class_label in rows:
        table_rows = run_query(
            "SELECT o FROM triples WHERE s = %s AND p = %s LIMIT 1",
            (class_iri, PHYS_TABLE_NAME),
            source=src.key,
        ).rows
        table = table_rows[0][0] if table_rows else None
        pk_rows = run_query(
            "SELECT o FROM triples WHERE s = %s AND p = %s LIMIT 1",
            (class_iri, PHYS_PRIMARY_KEY),
            source=src.key,
        ).rows
        pk = _json_list(pk_rows[0][0]) if pk_rows else []

        # 只看**对象属性**（外键 / join 表）；数据属性是字段，不是关系。
        prop_iris = [
            r[0]
            for r in run_query(
                SQL_SCHEMA_TABLE_PROPS,
                ([PHYS_TABLE_NAME, PHYS_JOIN_TABLE, PHYS_TO_TABLE_NAME], table or ""),
                source=src.key,
            ).rows
        ]
        out_rels, in_rels, join_rels = [], [], []
        if prop_iris:
            wanted = [
                RDF_TYPE,
                RDFS_LABEL,
                PHYS_TO_TABLE_NAME,
                PHYS_FROM_COLUMNS,
                PHYS_TO_COLUMNS,
                PHYS_OBSERVED_CARDINALITY,
                PHYS_MAPPING_STYLE,
                PHYS_JOIN_TABLE,
                PHYS_TABLE_NAME,
            ]
            facts: dict[str, dict[str, list[str]]] = {}
            for s, p, o in run_query(
                SQL_SCHEMA_TABLE_PROP_FIELDS, (prop_iris, wanted), source=src.key
            ).rows:
                facts.setdefault(s, {}).setdefault(p, []).append(o)
            for s, f in facts.items():
                if _prop_kind(f.get(RDF_TYPE, [])) != "relation":
                    continue  # 字段（数据属性）不是关系，跳过
                item = {
                    "property": s,
                    "name": local(s),
                    "target_table": (f.get(PHYS_TO_TABLE_NAME) or [None])[0],
                    "from_columns": f.get(PHYS_FROM_COLUMNS, []),
                    "to_columns": f.get(PHYS_TO_COLUMNS, []),
                    "cardinality": (f.get(PHYS_OBSERVED_CARDINALITY) or [None])[0],
                    "mapping_style": (f.get(PHYS_MAPPING_STYLE) or [None])[0],
                }
                if item["target_table"] == table:
                    in_rels.append(item)
                elif table in f.get(PHYS_JOIN_TABLE, []):
                    item["join_table"] = table
                    join_rels.append(item)
                else:
                    out_rels.append(item)
        tables.append(
            {
                "table": table,
                "class_iri": class_iri,
                "class_label": class_label,
                "primary_key": pk,
                "out_relation_count": len(out_rels),
                "in_relation_count": len(in_rels),
                "join_relation_count": len(join_rels),
                "out_relations": out_rels[:SCHEMA_RELATION_CAP],
                "in_relations": in_rels[:SCHEMA_RELATION_CAP],
                "join_relations": join_rels[:SCHEMA_RELATION_CAP],
            }
        )
    return {
        "source": src.key,
        "keyword": kw,
        "table_count": len(tables),
        "tables": tables,
    }
