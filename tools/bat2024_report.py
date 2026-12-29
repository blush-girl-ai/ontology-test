"""bat2024 关系库 schema 本体：汇报统计脚本（方案 A）。

把「老大给的那份 32MB 本体」变成一页可以直接进汇报材料的数字：
规模、分布、核心表、外键枢纽表、以及一张完整表结构样例。

设计约束（与仓库既有原则一致）：
- **SQL 只有一份**：统计口径全部走 `mes_ontology.store.run_query(source="bat2024")`，
  不在这里另写连接串与查询，避免和 MCP 工具产生第二份口径。
- **只读**：一律用只读角色 DSN（`ontology_ro`）+ `default_transaction_read_only`。
- **不改数据**：本脚本只读不写。

用法：
    .venv\\Scripts\\python.exe tools\\bat2024_report.py
    .venv\\Scripts\\python.exe tools\\bat2024_report.py --out docs\\bat2024-schema-report.md
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mes_ontology import store  # noqa: E402

SOURCE = "bat2024"

# 表名里出现这些词根的表，在 MES 语境下最值得关注（汇报时优先讲这几张）
KEYWORD_TABLE_PREFIXES = ("BAT_", "FLX_")


def q(sql: str, params: tuple = ()) -> list[tuple]:
    return store.run_query(sql, params, source=SOURCE).rows


def table_overview() -> list[dict]:
    """每张物理表一行：类 IRI、中文名、字段数、外键数、主键。

    字段/外键数按 `rdfs:domain` 统计（属性挂在类上是 domain 关系，
    不是 rdf:type），一次性 GROUP BY 全表算完，避免按类逐个查（1766 次太慢）。
    """
    prop_counts = {
        s: (n_cols, n_fk)
        for s, n_cols, n_fk in q(
            """
            SELECT dom.o,
                   count(*) FILTER (WHERE ty2.o = %s) AS n_cols,
                   count(*) FILTER (WHERE ty2.o = %s) AS n_fk
            FROM triples dom
            JOIN triples ty2 ON ty2.s = dom.s AND ty2.p = %s
            WHERE dom.p = %s
            GROUP BY dom.o
            """,
            (
                store.OWL + "DatatypeProperty",
                store.OWL + "ObjectProperty",
                store.RDF_TYPE,
                store.RDFS_DOMAIN,
            ),
        )
    }
    rows = q(
        """
        SELECT ty.s,
               l.o,
               tbl.o,
               pk.o
        FROM triples ty
        JOIN triples tbl ON tbl.s = ty.s AND tbl.p = %s
        LEFT JOIN triples l  ON l.s  = ty.s AND l.p  = %s
        LEFT JOIN triples pk ON pk.s = ty.s AND pk.p = %s
        WHERE ty.p = %s AND ty.o = %s
        ORDER BY ty.s
        """,
        (
            store.PHYS_TABLE_NAME,
            store.RDFS_LABEL,
            store.PHYS_PRIMARY_KEY,
            store.RDF_TYPE,
            store.OWL + "Class",
        ),
    )
    out = []
    for s, label, table, pk in rows:
        n_cols, n_fk = prop_counts.get(s, (0, 0))
        out.append(
            {
                "iri": s,
                "label": label,
                "table": table,
                "primary_key": store._json_list(pk) if pk else [],
                "columns": n_cols,
                "out_fk": n_fk,
            }
        )
    return out


def inbound_fk_counts() -> list[tuple[str, int]]:
    """被引用最多的表（外键指向它）= 关系库的「枢纽表」。

    按**表名**聚合：`phys:tableName` 同时挂在类和属性上，
    直接 join 会让同一张表出现多行（实测 ARCHIVE_ 重复 15 次）。
    """
    return q(
        """
        SELECT tbl.o AS table_name, count(DISTINCT r.s) AS n
        FROM triples r
        JOIN triples tbl ON tbl.o = r.o AND tbl.p = %s
        WHERE r.p = %s
        GROUP BY tbl.o
        ORDER BY n DESC
        LIMIT 20
        """,
        (store.PHYS_TABLE_NAME, store.PHYS_TO_TABLE_NAME),
    )


def prefix_distribution(tables: list[dict]) -> list[tuple[str, int]]:
    buckets: dict[str, int] = {}
    for t in tables:
        name = t["table"] or ""
        prefix = name.split("_")[0] if "_" in name else name
        buckets[prefix] = buckets.get(prefix, 0) + 1
    return sorted(buckets.items(), key=lambda kv: (-kv[1], kv[0]))


def render() -> str:
    stats = store.schema_stats(SOURCE)
    tables = table_overview()
    inbounds = inbound_fk_counts()
    prefixes = prefix_distribution(tables)

    lines: list[str] = []
    a = lines.append

    a("# bat2024 关系库 schema 本体 · 汇报统计")
    a("")
    a(f"- 数据源：`{SOURCE}`（独立 PostgreSQL 库，与 MES 演示库物理隔离）")
    a(f"- 命名空间：词汇 `{store.BAT2024_ONTO}` / 物理映射 `{store.BAT2024_PHYS}`")
    a(f"- 规模：**{stats['triples']:,} 三元组**，{stats['subjects']:,} 个主语")
    a("")
    a("## 1. 规模总览")
    a("")
    a("| 指标 | 数量 | 含义 |")
    a("| --- | ---: | --- |")
    a(f"| 类 | {stats['class_count']:,} | 物理表 |")
    a(f"| 标为 ObjectProperty 的属性 | {stats['object_property_count']:,} | 含 1,651 个双标主键列 |")
    a(f"| 真正的外键关系 | {stats['relation_count']:,} | FOREIGN_KEY + JOIN_TABLE |")
    a(f"| 数据属性 | {stats['datatype_property_count']:,} | 字段 |")
    a(f"| 个体 | {stats['individual_count']:,} | 几乎没有业务数据 |")
    a(f"| 物理表 | {stats['table_count']:,} | 去重后的表名 |")
    a(f"| 库内 schema | {stats['schema_count']:,} | {', '.join(s['schema'] for s in stats['classes_by_schema'])} |")
    a("")
    a("映射风格分布（`phys:mappingStyle`）：")
    a("")
    a("| 风格 | 数量 | 含义 |")
    a("| --- | ---: | --- |")
    style_desc = {
        "TABLE": "一张表 → 一个类",
        "FOREIGN_KEY": "直接外键 → 对象属性",
        "JOIN_TABLE": "中间表 → N:M 关系",
    }
    for style, n in stats["mapping_styles"].items():
        a(f"| {style} | {n:,} | {style_desc.get(style, '')} |")
    a("")
    a("> 结论：这份本体是**关系库物理 schema 的概念化**，"
      "不是业务数据本体。类=表、对象属性=外键、数据属性=字段，个体仅 10 个。")
    a("")
    a("> ⚠️ 源本体的一个建模细节：**1,651 个主键列同时被标成 ObjectProperty 与 "
      "DatatypeProperty**（有 `phys:columnName`，但没有 `phys:toTableName` / "
      "`mappingStyle`）。所以按 `rdf:type` 数对象属性会得到 "
      f"{stats['object_property_count']:,}，而真正的外键关系是 "
      f"{stats['relation_count']:,}（差 {stats['primary_key_column_count']:,}）。"
      "本项目的查询层按「字段优先」口径归类（`store._prop_kind`）。")
    a("")

    a("## 2. 表名前缀分布（体量最大的几个业务域）")
    a("")
    a("| 前缀 | 表数 |")
    a("| --- | ---: |")
    for prefix, n in prefixes[:12]:
        a(f"| {prefix}_* | {n:,} |")
    a("")

    a("## 3. 字段最多的表（宽表）")
    a("")
    a("| 物理表 | 中文名 | 字段数 | 出向外键 | 主键 |")
    a("| --- | --- | ---: | ---: | --- |")
    wide = sorted(tables, key=lambda t: (-t["columns"], t["table"] or ""))
    for t in wide[:15]:
        a(
            f"| `{t['table']}` | {t['label'] or ''} | {t['columns']} | {t['out_fk']} | "
            f"{', '.join(t['primary_key']) or '-'} |"
        )
    a("")

    a("## 4. 被引用最多的表（关系枢纽）")
    a("")
    a("| 物理表 | 入向外键数 |")
    a("| --- | ---: |")
    for table, n in inbounds[:15]:
        a(f"| `{table}` | {n} |")
    a("")

    a("## 5. 核心表样例：BAT_WIP_ORDER（在制品工单）")
    a("")
    sample_iri = None
    for t in tables:
        if t["table"] == "BAT_WIP_ORDER":
            sample_iri = t["iri"]
            break
    if sample_iri:
        detail = store.schema_class_detail(sample_iri, SOURCE)
        a(f"- 类 IRI：`{detail['iri']}`")
        a(f"- 中文名：{detail['label']}")
        a(f"- 物理表：`{detail['table']}`（库 `{detail['db_schema']}`）")
        a(f"- 主键：{', '.join(detail['primary_key']) or '-'}")
        a(f"- 字段数：{detail['column_count']}；外键关系：{detail['relation_count']}")
        a("")
        a("外键关系：")
        a("")
        a("| 属性 | 目标表 | 起止列 | 基数 |")
        a("| --- | --- | --- | --- |")
        for r in detail["relations"][:12]:
            cols = f"{', '.join(r['from_columns'])} → {', '.join(r['to_columns'])}"
            a(f"| `{r['name']}` | {r['target_table'] or '-'} | {cols} | {r['cardinality'] or '-'} |")
        a("")
        a("部分字段：")
        a("")
        a("| 字段 | 类型 |")
        a("| --- | --- |")
        for c in detail["columns"][:20]:
            a(f"| {c['column']} | {c['type'] or '-'} |")
        a("")

    a("## 6. 与 MES 演示本体的关系")
    a("")
    mes = store.schema_stats("mes")
    a("| 本体 | 库 | 语义 | 三元组 | 类 | 个体 |")
    a("| --- | --- | --- | ---: | ---: | ---: |")
    a(
        f"| MES 演示本体 | `ontology` | 业务语义（批次/工单/参数/检验） | {mes['triples']:,} | "
        f"{mes['class_count']} | {mes['individual_count']} |"
    )
    a(
        f"| bat2024 schema 本体 | `ontology_bat2024` | 物理结构语义（表/列/外键） | "
        f"{stats['triples']:,} | {stats['class_count']:,} | {stats['individual_count']} |"
    )
    a("")
    a("两者**不混表、不混查**：事实来源各自独立，"
      "需要把关系库 schema 对齐到 MES 业务语义时，在建模层做映射，不在查询层 join。")
    a("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="生成 bat2024 schema 本体汇报统计")
    ap.add_argument("--out", default=None, help="输出文件（默认打印到 stdout）")
    args = ap.parse_args()

    text = render()
    if args.out:
        out_path = Path(args.out)
        if not out_path.is_absolute():
            out_path = ROOT / out_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
        print(f"已写入：{out_path}（{len(text):,} 字符）")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
