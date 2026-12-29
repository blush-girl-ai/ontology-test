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


def dsn() -> str:
    return os.environ.get("MES_DSN", DEFAULT_DSN)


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
) -> Result:
    """执行一条只读 SQL。

    - `params is None` → 不带参数执行（psycopg3 此时支持多语句，逃生舱依赖这一点）；
    - `max_rows` 给定时用 `fetchmany(max_rows + 1)` 探测截断，返回 `truncated`。
    """
    t = DEFAULT_TIMEOUT if timeout is None else timeout
    conn = psycopg.connect(dsn(), autocommit=True)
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
    sql: str, *, timeout: float | None = None, max_rows: int | None = None
) -> list[Result]:
    """逃生舱专用：多语句时返回**全部**结果集。

    psycopg3 在无参数多语句下只暴露**第一个**结果集（`SELECT 1; SELECT 2` 只会拿到
    `[[1]]`；`SET ...; SELECT ...` 因为首句无 description 而返回空）。若不迭代
    `nextset()`，后续结果集会被**静默丢弃**，Agent 可能据此得出错误结论。
    """
    t = DEFAULT_TIMEOUT if timeout is None else timeout
    conn = psycopg.connect(dsn(), autocommit=True)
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
    """取 IRI 的本地名（`#` 或 `/` 之后的部分）。"""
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
def readonly_sql(sql: str) -> dict:
    text = (sql or "").strip()
    if not text:
        return {"error": "empty_sql", "message": "sql 不能为空"}
    sets = run_query_multi(text, max_rows=SQL_ROW_LIMIT)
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
