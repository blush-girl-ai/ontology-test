"""冒烟测试：进程内 `mcp.Client` 直连 `MCPServer`（零子进程）。

覆盖方案 §12 的 T0–T9 + T11 / T13 / T14 / T16；T10 / T12 见 `tests/loader_test.py`，
T15（stdio 握手）见 `tests/stdio_test.py`。

    .\\.venv\\Scripts\\python.exe tests\\smoke_test.py
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import anyio
from mcp import Client

from mes_ontology import server as srv
from mes_ontology import store

RESULTS: list[tuple[str, bool, str]] = []

# 回归护栏用：只沿非 rdf:type 边能到达的节点集合（与 graph_view 的遍历口径一致）
SQL_REACH_NO_TYPE = """
    WITH RECURSIVE reach(node, depth) AS (
        SELECT %s::text, 0
        UNION
        SELECT CASE WHEN e.s = r.node THEN e.o ELSE e.s END, r.depth + 1
        FROM reach r
        JOIN triples e ON (e.s = r.node OR e.o = r.node)
        WHERE r.depth < %s AND e.o_kind = 'uri' AND e.p <> %s
    )
    SELECT DISTINCT node FROM reach
    WHERE node NOT LIKE %s AND node NOT LIKE %s
"""


def check(name: str, ok: object, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(("PASS  " if ok else "FAIL  ") + name + (f"  — {detail}" if detail else ""))


async def call(client, name: str, args: dict | None = None) -> dict:
    r = await client.call_tool(name, args or {})
    sc = getattr(r, "structured_content", None)
    if sc is not None:
        return sc
    if r.content:
        return json.loads(r.content[0].text)
    return {}


async def main() -> None:
    async with Client(srv.server) as client:
        tools = await client.list_tools()
        names = sorted(t.name for t in tools.tools)
        expected = sorted(
            [
                "schema_overview",
                "find_entities",
                "describe_entity",
                "trace_lot",
                "out_of_spec_params",
                "graph_view",
                "readonly_sql",
                "sparql_query",
                "entities_by_type",
                # schema 语义组（数据源 = bat2024，与 MES 演示库物理隔离）
                "schema_stats",
                "schema_search",
                "schema_class_detail",
                "schema_property_detail",
                "schema_table_map",
            ]
        )
        check("T0 14 个工具全部注册", names == expected, str(names))
        check(
            "T0 全部带 output_schema",
            all(getattr(t, "output_schema", None) for t in tools.tools),
        )

        # ---- T0 授权时序：compose 首启 + loader 之后，只读角色能读 ----
        r = await call(client, "readonly_sql", {"sql": "SELECT count(*) FROM triples"})
        check("T0 只读角色可读 triples（1073 行）", r.get("rows") == [[1073]], str(r.get("rows")))

        # ---- T9 角色级默认值 ----
        r = await call(client, "readonly_sql", {"sql": "SHOW statement_timeout"})
        check("T9 角色级 statement_timeout = 3s", r.get("rows") == [["3s"]], str(r.get("rows")))

        # ---- T1 schema_overview ----
        r = await call(client, "schema_overview")
        check(
            "T1 类 40 / 属性 53",
            r.get("class_count") == 40 and r.get("property_count") == 53,
            f"{r.get('class_count')} / {r.get('property_count')}",
        )
        check(
            "T1 类带中文标签与父类",
            any(c["label"] and c["parent"] for c in r.get("classes", [])),
        )
        check(
            "T1 属性带定义域/值域",
            any(p["domain"] and p["range"] for p in r.get("properties", [])),
        )

        # ---- T2 trace_lot forward ----
        r = await call(
            client, "trace_lot", {"lot_code": "CELL-LOT-2612-A02", "direction": "forward"}
        )
        lots = r.get("lots", [])
        check("T2 A02 forward distinct_lots = 6", r.get("distinct_lots") == 6, str(r.get("distinct_lots")))
        check("T2 每行带 paths 数组", all(l["paths"] for l in lots))
        check(
            "T2 不漏 LOT-CUS-2612-01（只在 consumesLot 路径下）",
            any(l["lot_no"] == "LOT-CUS-2612-01" for l in lots),
            str(sorted(l["lot_no"] for l in lots)),
        )

        # ---- T3 trace_lot backward ----
        r = await call(
            client, "trace_lot", {"lot_code": "LOT-CUS-2612-01", "direction": "backward"}
        )
        lots = r.get("lots", [])
        check("T3 backward 走 consumesLot", any("consumesLot" in l["paths"] for l in lots))
        got = {l["lot_no"] for l in lots}
        check(
            "T3 返回 A01 / A02",
            {"CELL-LOT-2612-A01", "CELL-LOT-2612-A02"} <= got,
            str(sorted(got)),
        )

        # 两路皆空时 note 必须明说（找一个真实存在但无关联的批次）
        r = await call(
            client,
            "readonly_sql",
            {"sql": "SELECT o FROM triples WHERE p = 'http://example.org/mes-battery#lotNo' ORDER BY o"},
        )
        lot_nos = [row[0] for row in r.get("rows", [])]
        empty_note = None
        for code in lot_nos:
            for direction in ("forward", "backward"):
                rr = await call(client, "trace_lot", {"lot_code": code, "direction": direction})
                if rr.get("distinct_lots") == 0:
                    empty_note = rr.get("note")
                    break
            if empty_note is not None:
                break
        check(
            "T3 两路皆空时 note 明确说明",
            empty_note is not None and "均无关联" in empty_note,
            str(empty_note),
        )

        # ---- T4 out_of_spec_params ----
        r = await call(client, "out_of_spec_params")
        items = r.get("items", [])
        check("T4 检出 2 项超差", r.get("count") == 2, str(r.get("count")))
        keys = [(i["work_order"], i["name"], i["value"]) for i in items]
        check("T4 无重复行", len(keys) == len(set(keys)), str(keys))
        r2 = await call(client, "out_of_spec_params", {"work_order": "WO-20261201-002"})
        check(
            "T13 工单过滤分支（按编码）",
            r2.get("count") == 2
            and all(i["work_order_code"] == "WO-20261201-002" for i in r2.get("items", [])),
            str(r2.get("count")),
        )
        r2b = await call(
            client,
            "out_of_spec_params",
            {"work_order": "http://example.org/mes-battery/data/WO-2612-002"},
        )
        check("T13 工单过滤分支（按 IRI）", r2b.get("count") == 2, str(r2b.get("count")))
        r3 = await call(client, "out_of_spec_params", {"work_order": "WO-20261201-001"})
        check("T13 良品工单无超差（count=0）", r3.get("count") == 0, str(r3.get("count")))
        r4 = await call(client, "out_of_spec_params", {"work_order": "WO-NOPE"})
        check(
            "T13 不存在的工单返回 not_found（不得与良品工单混淆）",
            r4.get("error") == "not_found",
            str(r4.get("error")),
        )

        # ---- T5 graph_view ----
        r = await call(client, "graph_view", {"identifier": "CELL-LOT-2612-A02", "depth": 2})
        nodes = r.get("nodes", [])
        edges = r.get("edges", [])
        ids = {n["id"] for n in nodes}
        check("T5 不含词汇节点", not any(store.is_vocab(i) for i in ids))
        check("T5 不含 rdf:type 边", not any(e["label"] == "type" for e in edges))
        touched = {r.get("root")}
        for e in edges:
            touched.add(e["from"])
            touched.add(e["to"])
        check("T5 无孤立节点（根节点除外）", all(i in touched for i in ids))
        check("T5 边两端都在节点集内", all(e["from"] in ids and e["to"] in ids for e in edges))
        r1 = await call(client, "graph_view", {"identifier": "CELL-LOT-2612-A02", "depth": 1})
        check(
            "T5 depth=1 未触发截断",
            r1.get("truncated") is False,
            f"nodes={r1.get('node_count')} edges={r1.get('edge_count')}",
        )
        r2 = await call(client, "graph_view", {"identifier": "CELL-LOT-2612-A02", "depth": 2})
        check(
            "T5 depth=2 = 44 节点 / 74 边且未截断（遍历口径与取边口径一致）",
            r2.get("node_count") == 44
            and r2.get("edge_count") == 74
            and r2.get("truncated") is False,
            f"nodes={r2.get('node_count')} edges={r2.get('edge_count')} truncated={r2.get('truncated')}",
        )
        r3 = await call(client, "graph_view", {"identifier": "CELL-LOT-2612-A02", "depth": 3})
        check("T5 depth=3 触发截断标记", r3.get("truncated") is True, str(r3.get("truncated")))
        check(
            "T5 depth=3 必须严格多于 depth=2（depth 参数不得失效）",
            r3.get("node_count", 0) > r2.get("node_count", 0)
            and r3.get("edge_count", 0) > r2.get("edge_count", 0),
            f"d3={r3.get('node_count')}/{r3.get('edge_count')} vs d2={r2.get('node_count')}/{r2.get('edge_count')}",
        )
        e2 = {(e["from"], e["to"], e["label"]) for e in r2.get("edges", [])}
        e3 = {(e["from"], e["to"], e["label"]) for e in r3.get("edges", [])}
        check(
            "T5 depth=3 必须是 depth=2 的超集（浅层边不得被深层边挤掉）",
            e2 <= e3,
            f"d2 边 {len(e2)}，d3 边 {len(e3)}，d2 独有 {len(e2 - e3)}",
        )
        r = await call(client, "graph_view", {"identifier": "CELL-LOT-2612-A02", "depth": 4})
        check("T5 depth>3 被拒", r.get("error") == "depth_out_of_range", str(r.get("error")))
        # 回归护栏：图里的每个节点都必须能沿**非 rdf:type 边**从根走到。
        # 若遍历口径又混进 rdf:type，「枢纽类」（如 owl:NamedIndividual）会把
        # 全部实例带进图里（实测旧口径 d2 有 49 个节点只能靠 type 边走到）。
        reach = {
            row[0]
            for row in store.run_query(
                SQL_REACH_NO_TYPE,
                (r2.get("root"), 2, store.RDF_TYPE, store.VOCAB_LIKE[0], store.VOCAB_LIKE[1]),
            ).rows
        }
        unreachable = sorted(i for i in ids if i not in reach)
        check(
            "T5 图中节点均可沿非 type 边到达（不得经枢纽类带入）",
            not unreachable,
            f"越界节点 {len(unreachable)} 个：{[i.rsplit('/', 1)[-1] for i in unreachable[:5]]}",
        )

        # ---- T6 写安全 ----
        # 结构层：直接查权限位，证明护栏来自角色授权与 REVOKE TEMP，而不是只读事务
        r = await call(
            client,
            "readonly_sql",
            {
                "sql": "SELECT has_database_privilege('ontology_ro','ontology','TEMP'), "
                "has_table_privilege('ontology_ro','triples','INSERT'), "
                "has_table_privilege('ontology_ro','triples','UPDATE'), "
                "has_table_privilege('ontology_ro','triples','DELETE'), "
                "has_table_privilege('ontology_ro','triples','TRUNCATE'), "
                "has_table_privilege('ontology_ro','triples','SELECT')"
            },
        )
        check(
            "T6 权限位：TEMP/INSERT/UPDATE/DELETE/TRUNCATE 全 false，SELECT true",
            r.get("rows") == [[False, False, False, False, False, True]],
            str(r.get("rows")),
        )
        r = await call(
            client,
            "readonly_sql",
            {"sql": "INSERT INTO triples (s,p,o,o_kind) VALUES ('x','y','z','uri')"},
        )
        check("T6 持久表 INSERT 被拒", r.get("error") == "db_error", str(r.get("message"))[:70])
        r = await call(client, "readonly_sql", {"sql": "CREATE TEMP TABLE t_probe(x int)"})
        check("T6 CREATE TEMP TABLE 被拒", r.get("error") == "db_error", str(r.get("message"))[:70])

        # ---- T7 错误处理 ----
        r = await call(client, "describe_entity", {"identifier": "NO-SUCH-ENTITY"})
        check("T7 不存在实体返回可读错误", r.get("error") == "not_found", str(r.get("error")))
        r = await call(client, "readonly_sql", {"sql": "SELECT FROM WHERE"})
        check("T7 语法错误 SQL 返回可读错误", r.get("error") == "db_error", str(r.get("message"))[:70])
        r = await call(client, "trace_lot", {"lot_code": "CELL-LOT-2612-A02", "direction": "sideways"})
        check("T7 非法 direction 返回可读错误", r.get("error") == "bad_direction", str(r.get("error")))

        # ---- T8 超时 ----
        r = await call(client, "readonly_sql", {"sql": "SELECT pg_sleep(5)"})
        check("T8 慢查询被取消", r.get("error") == "timeout", str(r.get("message"))[:70])
        r = await call(
            client,
            "readonly_sql",
            {"sql": "SET statement_timeout='0'; SELECT pg_sleep(5)"},
        )
        check(
            "T8 SET statement_timeout=0 前置同样被取消",
            r.get("error") == "timeout",
            str(r.get("message"))[:70],
        )

        # ---- T17 SPARQL 数据层（Ontop）----
        # 端点不可达时跳过而不是失败：Ontop 是 compose 里的可选服务，
        # 本地没起容器时不应让整套冒烟测试挂掉。
        ping = await call(client, "sparql_query", {"sparql": "ASK { ?s ?p ?o }"})
        if ping.get("error") == "endpoint_unreachable":
            print("SKIP  T17 SPARQL 数据层（Ontop 端点未启动，跳过）")
        else:
            check("T17 ASK 查询可用", ping.get("boolean") is True, str(ping))

            r = await call(
                client,
                "sparql_query",
                {
                    "sparql": (
                        "PREFIX mes: <http://example.org/mes-battery#> "
                        "SELECT ?n WHERE { ?s mes:name ?n } LIMIT 3"
                    )
                },
            )
            check(
                "T17 SELECT 查询返回结构化结果",
                r.get("query_form") == "SELECT" and r.get("row_count") == 3,
                str(r.get("rows")),
            )

            r = await call(
                client,
                "sparql_query",
                {"sparql": "INSERT DATA { <http://x/a> <http://x/b> <http://x/c> }"},
            )
            check(
                "T17 写操作被拒（只放行 SELECT/ASK）",
                r.get("error") == "readonly_only",
                str(r.get("error")),
            )

            r = await call(
                client,
                "entities_by_type",
                {"type_iri": "http://example.org/mes-battery#Equipment"},
            )
            names = [e["name"] for e in r.get("entities", [])]
            check(
                "T17 entities_by_type 含子类实例（Ontop 推理）",
                r.get("row_count", 0) >= 7
                and any(n == "涂布机01" for n in names)
                and any(n == "辊压机01" for n in names),
                f"count={r.get('row_count')} names={names}",
            )

            r = await call(client, "entities_by_type", {"type_iri": "mes:Equipment"})
            check(
                "T17 entities_by_type 拒绝前缀名（要求完整 IRI）",
                r.get("error") == "bad_type_iri",
                str(r.get("error")),
            )

        # ---- 其它：find_entities / describe_entity ----
        r = await call(client, "find_entities", {"keyword": "涂布"})
        check(
            "find_entities 模糊检索命中",
            r.get("entity_count", 0) > 0 and r.get("error") is None,
            f"entity_count={r.get('entity_count')}",
        )
        r = await call(client, "find_entities", {"keyword": "a", "limit": 2})
        check(
            "T14 find_entities 超限返回 truncated=true",
            r.get("truncated") is True and r.get("matched_rows") == 2,
            f"truncated={r.get('truncated')} rows={r.get('matched_rows')}",
        )
        r = await call(client, "describe_entity", {"identifier": "CELL-LOT-2612-A02"})
        check(
            "describe_entity 返回属性与邻居",
            bool(r.get("properties")) and bool(r.get("out_edges")),
            f"props={len(r.get('properties', []))} out={len(r.get('out_edges', []))}",
        )

        # ---- T11 灌库保真：语言标签与数据类型不得丢弃（DB 侧计数）----
        r = await call(
            client, "readonly_sql", {"sql": "SELECT count(*) FROM triples WHERE o_lang = 'zh'"}
        )
        check("T11 o_lang='zh' 215 行", r.get("rows") == [[215]], str(r.get("rows")))
        r = await call(
            client, "readonly_sql", {"sql": "SELECT count(*) FROM triples WHERE o_datatype <> ''"}
        )
        check("T11 o_datatype 非空 101 行", r.get("rows") == [[101]], str(r.get("rows")))
        r = await call(
            client,
            "readonly_sql",
            {
                "sql": "SELECT o_datatype, count(*) FROM triples WHERE o_datatype <> '' "
                "GROUP BY o_datatype ORDER BY o_datatype"
            },
        )
        check(
            "T11 datatype 分布精确匹配 decimal 46 / dateTime 38 / integer 17",
            r.get("rows")
            == [
                ["http://www.w3.org/2001/XMLSchema#dateTime", 38],
                ["http://www.w3.org/2001/XMLSchema#decimal", 46],
                ["http://www.w3.org/2001/XMLSchema#integer", 17],
            ],
            str(r.get("rows")),
        )

        # ---- 逃生舱多语句：不得静默丢弃后续结果集 ----
        r = await call(client, "readonly_sql", {"sql": "SELECT 1 AS a; SELECT 2 AS b"})
        check(
            "T16 readonly_sql 多语句返回全部结果集",
            r.get("result_set_count") == 2
            and r.get("result_sets", [{}])[1].get("rows") == [[2]],
            str(r.get("result_sets")),
        )
        r = await call(
            client, "readonly_sql", {"sql": "SET statement_timeout='3s'; SELECT 7 AS c"}
        )
        check(
            "T16 readonly_sql 首句非查询时不丢后续结果集",
            r.get("result_set_count") == 1 and r.get("rows") == [[7]],
            str(r.get("result_sets")),
        )

    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
    if failed:
        print("失败项：" + "；".join(failed))
        raise SystemExit(1)


anyio.run(main)
