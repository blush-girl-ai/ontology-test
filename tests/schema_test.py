"""数据源隔离测试：MES 演示库 vs bat2024 schema 本体库。

要守住的**结构性**结论（模型被改坏时会红，而不是悄悄串库）：

1. **物理隔离**：两个数据源是两个库、两个 DSN、两个命名空间；不存在「默认连到哪库」。
2. **不静默回落**：请求未注册的数据源必须报错，不能悄悄连到默认库。
3. **语义不串**：MES 工具看到的是 40 个 MES 概念，不是 bat2024 的 1766 张表；
   bat2024 库里没有一条 MES 词汇。
4. **schema 本体的形状**：类=表、对象属性=外键、数据属性=字段，个体几乎为 0。
   关键计数用 **TTL 独立复算**交叉验证，不采信数据库自述。

依赖：
- MES 演示库（`ontology`）—— CI 里由 `python -m mes_ontology.loader` 灌好。
- bat2024 库（`ontology_bat2024`）—— **可选**：本地跑过
  `python -m mes_ontology.loader --ttl ontology/bat2024-ontology.ttl --dsn <新库 admin dsn> --no-validate`
  才有。缺库时相关断言整体跳过（不假装通过，也不误伤 CI）。

用法：
    .venv\\Scripts\\python.exe tests\\schema_test.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mes_ontology import store  # noqa: E402

BAT2024_TTL = ROOT / "ontology" / "bat2024-ontology.ttl"

EXPECTED_BAT2024 = {
    "triples": 446464,
    "classes": 1766,
    "object_properties": 7036,
    "relations": 5385,  # FOREIGN_KEY 5346 + JOIN_TABLE 39
    "primary_key_columns": 1651,  # 双标（ObjectProperty + DatatypeProperty）的主键列
    "datatype_properties": 52487,
    "individuals": 10,
}

RESULTS: list[tuple[str, bool, str]] = []
SKIPPED: list[str] = []


def check(name: str, ok: object, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(("PASS  " if ok else "FAIL  ") + name + (f"  — {detail}" if detail else ""))


def skip(name: str, why: str) -> None:
    SKIPPED.append(name)
    print(f"SKIP  {name}  — {why}")


def bat2024_available() -> bool:
    try:
        store.run_query("SELECT count(*) FROM triples", source="bat2024")
        return True
    except Exception as exc:  # 连不上就跳过，不让 CI 误红
        print(f"[info] bat2024 库不可用：{type(exc).__name__}: {exc}")
        return False


def ttl_counts(ttl_path: Path) -> dict | None:
    """用 rdflib 独立复算 TTL 的规模（不复用数据库里的任何数字）。"""
    try:
        from rdflib import Graph
        from rdflib.namespace import OWL, RDF
    except ImportError:
        return None
    if not ttl_path.exists():
        return None
    g = Graph()
    g.parse(str(ttl_path), format="turtle")
    classes = sum(1 for _ in g.subjects(RDF.type, OWL.Class))
    obj_props = sum(1 for _ in g.subjects(RDF.type, OWL.ObjectProperty))
    data_props = sum(1 for _ in g.subjects(RDF.type, OWL.DatatypeProperty))
    individuals = sum(1 for _ in g.subjects(RDF.type, OWL.NamedIndividual))
    return {
        "triples": len(g),
        "classes": classes,
        "object_properties": obj_props,
        "datatype_properties": data_props,
        "individuals": individuals,
    }


def main() -> int:
    print("== 1. 数据源注册表（隔离的结构性保证）==")
    check(
        "S19 注册了 mes 与 bat2024 两个数据源",
        set(store.SOURCES) == {"mes", "bat2024"},
        str(sorted(store.SOURCES)),
    )
    check(
        "S19 两个数据源指向不同数据库（DSN 不相同）",
        store.SOURCES["mes"].default_dsn != store.SOURCES["bat2024"].default_dsn,
    )
    check(
        "S19 两个数据源命名空间不相同",
        store.SOURCES["mes"].namespace != store.SOURCES["bat2024"].namespace,
    )
    check(
        "S19 两个数据源各有独立 DSN 环境变量",
        store.SOURCES["mes"].dsn_env != store.SOURCES["bat2024"].dsn_env,
        f"{store.SOURCES['mes'].dsn_env} / {store.SOURCES['bat2024'].dsn_env}",
    )

    print("\n== 2. 未注册数据源必须报错（不静默回落）==")
    bad = store.schema_stats("不存在的库")
    check(
        "S19 未知数据源返回 unknown_source",
        bad.get("error") == "unknown_source",
        str(bad.get("error")),
    )
    check(
        "S19 未知数据源错误里带可用列表",
        set(bad.get("available_sources", [])) == {"mes", "bat2024"},
    )

    print("\n== 3. MES 侧语义没有被 bat2024 污染 ==")
    mes_stats = store.schema_stats("mes")
    check(
        "S19 MES 库仍是 1073 条 / 40 类",
        mes_stats["triples"] == 1073 and mes_stats["class_count"] == 40,
        f"{mes_stats['triples']} 条 / {mes_stats['class_count']} 类",
    )
    check(
        "S19 MES 库不含 bat2024 命名空间",
        mes_stats["triples"] == 1073
        and store.run_query(
            "SELECT count(*) FROM triples WHERE s LIKE %s",
            (store.BAT2024_ONTO + "%",),
            source="mes",
        ).rows[0][0] == 0,
    )

    print("\n== 4. bat2024 库（缺失则整体跳过）==")
    if not bat2024_available():
        skip("S19 bat2024 库相关断言", "库未灌数据（可选依赖）")
    else:
        stats = store.schema_stats("bat2024")
        check(
            "S19 bat2024 库三元组数 = 446464",
            stats["triples"] == EXPECTED_BAT2024["triples"],
            str(stats["triples"]),
        )
        check(
            "S19 bat2024 库类 = 1766（= 物理表数）",
            stats["class_count"] == EXPECTED_BAT2024["classes"]
            and stats["table_count"] == EXPECTED_BAT2024["classes"],
            f"{stats['class_count']} 类 / {stats['table_count']} 表",
        )
        check(
            "S19 bat2024 库标为 ObjectProperty 的属性 = 7036",
            stats["object_property_count"] == EXPECTED_BAT2024["object_properties"],
            str(stats["object_property_count"]),
        )
        check(
            "S19 真正的外键关系 = 5385（FOREIGN_KEY + JOIN_TABLE）",
            stats["relation_count"] == EXPECTED_BAT2024["relations"],
            str(stats["relation_count"]),
        )
        check(
            "S19 差额 1651 个是同时双标的主键列（字段，不是关系）",
            stats["primary_key_column_count"] == EXPECTED_BAT2024["primary_key_columns"],
            str(stats["primary_key_column_count"]),
        )
        check(
            "S19 bat2024 库数据属性 = 52487（字段）",
            stats["datatype_property_count"]
            == EXPECTED_BAT2024["datatype_properties"],
            str(stats["datatype_property_count"]),
        )
        check(
            "S19 bat2024 库个体几乎为 0（不含业务数据）",
            stats["individual_count"] == EXPECTED_BAT2024["individuals"],
            str(stats["individual_count"]),
        )
        check(
            "S19 bat2024 库不含 MES 词汇（语义不串）",
            store.run_query(
                "SELECT count(*) FROM triples WHERE s LIKE %s",
                (store.MES + "%",),
                source="bat2024",
            ).rows[0][0] == 0,
        )

        counts = ttl_counts(BAT2024_TTL)
        if counts is None:
            skip("S19 TTL 独立复算", f"未找到 {BAT2024_TTL.name}")
        else:
            check(
                "S19 库内计数与 TTL 独立复算一致（三元组数）",
                counts["triples"] == stats["triples"],
                f"TTL {counts['triples']} vs DB {stats['triples']}",
            )
            check(
                "S19 库内计数与 TTL 独立复算一致（类/对象属性/数据属性/个体）",
                counts["classes"] == stats["class_count"]
                and counts["object_properties"] == stats["object_property_count"]
                and counts["datatype_properties"] == stats["datatype_property_count"]
                and counts["individuals"] == stats["individual_count"],
                f"TTL {counts}",
            )

        print("\n== 5. schema 检索 ==")
        individuals = store.schema_search("", kind="individual")
        check("命名个体完整返回", individuals["match_count"] == 10)
        shops = store.schema_search("武汉1工厂")
        check("通用搜索包括车间实例", shops["match_count"] == 4)
        line = store.schema_search("正极1号线", kind="individual")["matches"]
        check("产线编码与类型", len(line) == 1 and line[0]["name"] == "WH-P1-E101"
              and line[0]["classes"] == ["urn:bat2024:onto:WipLine"])
        hit = store.schema_search("检验", kind="class", limit=5)
        check(
            "S19 中文关键词能命中类",
            hit["match_count"] >= 1
            and all(m["kind"] == "class" for m in hit["matches"]),
            f"{hit['match_count']} 命中",
        )
        check(
            "S19 检索结果带中文标签与物理表名",
            all(m.get("label") and m.get("table") for m in hit["matches"]),
        )
        fk = store.schema_search("WIPORDERTYPE", kind="datatype_property", limit=5)
        check(
            "S19 按字段名能命中数据属性",
            fk["match_count"] >= 1,
            f"{fk['match_count']} 命中",
        )
        bad_kind = store.schema_search("x", kind="不存在的类型")
        check(
            "S19 非法 kind 被拒",
            bad_kind.get("error") == "bad_kind",
            str(bad_kind.get("error")),
        )

        print("\n== 6. schema 详情 ==")
        detail = store.schema_class_detail("urn:bat2024:onto:BatWipOrder")
        check(
            "S19 类详情给出物理表名与主键",
            detail.get("table") == "BAT_WIP_ORDER"
            and detail.get("primary_key") == ["ID"],
            f"{detail.get('table')} / {detail.get('primary_key')}",
        )
        check(
            "S19 类详情给出字段清单",
            detail.get("column_count", 0) > 0
            and all("column" in c and "type" in c for c in detail["columns"]),
            f"{detail.get('column_count')} 字段",
        )
        check(
            "S19 字段带 iri（模型不用自己拼 IRI）",
            all(c.get("iri") for c in detail["columns"]),
            f"{detail['columns'][0].get('iri') if detail['columns'] else None}",
        )
        check(
            "S19 column_count 是真实总数，不是本页条数",
            detail.get("column_count", 0) >= len(detail.get("columns", []))
            and detail.get("has_more_columns") is True
            and detail.get("next_offset") == len(detail.get("columns", [])),
            f"total={detail.get('column_count')} page={len(detail.get('columns', []))} "
            f"next={detail.get('next_offset')}",
        )
        check(
            "S19 类详情给出外键关系",
            detail.get("relation_count", 0) >= 1,
            f"{detail.get('relation_count')} 外键",
        )

        print("\n== 6b. 宽表分页（不重不漏） ==")
        wide = store.schema_class_detail("urn:bat2024:onto:BatPdProduct1")
        check(
            "S19 宽表 column_count 是 965（不是截断后的 61）",
            wide.get("column_count") == 965,
            f"{wide.get('column_count')}",
        )
        seen, off = [], 0
        while True:
            page = store.schema_class_detail(
                "urn:bat2024:onto:BatPdProduct1", offset=off, limit=200
            )
            seen += [c["column"] for c in page["columns"]]
            if not page.get("has_more_columns"):
                break
            off = page["next_offset"]
        check(
            "S19 分页翻完不重不漏（965 个字段）",
            len(seen) == len(set(seen)) == wide.get("column_count"),
            f"取到 {len(seen)}，去重 {len(set(seen))}",
        )
        not_a_class = store.schema_class_detail("urn:bat2024:onto:CrossDockLink_Uom")
        check(
            "S19 用类详情查属性会被拒（不是类）",
            not_a_class.get("error") == "not_a_class",
            str(not_a_class.get("error")),
        )
        prop = store.schema_property_detail("urn:bat2024:onto:CrossDockLink_Uom")
        check(
            "S19 属性详情给出外键起止列与目标表",
            prop.get("from_columns") == ["UOMCODE"]
            and prop.get("to_columns") == ["UOMCODE"]
            and prop.get("target_table") == "UOM",
            f"{prop.get('from_columns')} → {prop.get('to_columns')} @ {prop.get('target_table')}",
        )

        print("\n== 7. 关系库视角（表 ↔ 类 ↔ 外键）==")
        tmap = store.schema_table_map("BAT_WIP_ORDER", limit=5)
        check(
            "S19 按物理表名能反查到类",
            tmap["table_count"] >= 1
            and any(t["table"] == "BAT_WIP_ORDER" for t in tmap["tables"]),
            f"{tmap['table_count']} 张表",
        )
        wip = next((t for t in tmap["tables"] if t["table"] == "BAT_WIP_ORDER"), None)
        check(
            "S19 表反查给出中文名与主键",
            wip is not None
            and wip["class_label"] == "在制品工单"
            and wip["primary_key"] == ["ID"],
            f"{wip['class_label'] if wip else None}",
        )
        check(
            "S19 表反查的关系只含外键（不含字段）",
            wip is not None
            and all(
                r.get("target_table") is not None
                or r.get("mapping_style") is not None
                or r.get("join_table") is not None
                for r in wip["out_relations"]
            ),
            f"{len(wip['out_relations']) if wip else 0} 条出向关系",
        )

    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
    if SKIPPED:
        print(f"跳过 {len(SKIPPED)} 项（可选依赖缺失）：")
        for n in SKIPPED:
            print("  -", n)
    if failed:
        print("失败用例：")
        for n in failed:
            print("  -", n)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
