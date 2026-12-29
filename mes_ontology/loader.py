"""TTL → PostgreSQL 三元组表：建表 → 显式授权 → 幂等写入。

用法：
    python -m mes_ontology.loader                      # 默认读 ontology/mes-battery.ttl
    python -m mes_ontology.loader --reset              # 先 TRUNCATE 再灌（彻底同步）
    python -m mes_ontology.loader --no-validate        # 跳过 SHACL 校验

幂等语义是「只增不删」：TTL 里删改的三元组不会从 PG 消失，
彻底同步需 `--reset`（TRUNCATE）或重建卷。
"""

from __future__ import annotations

import argparse
import os
import sys

# 兼容两种启动方式：`python -m mes_ontology.loader` 与 PyCharm 里直接 Run 本文件
if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import psycopg
from rdflib import Graph, Literal

from mes_ontology.store import DDL

# 默认路径锚在项目根，不随当前工作目录漂移
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_ADMIN_DSN = (
    "host=127.0.0.1 port=5434 dbname=ontology user=postgres password=mes-demo"
)
DEFAULT_TTL = os.path.join(ROOT, "ontology", "mes-battery.ttl")
DEFAULT_SHAPES = os.path.join(ROOT, "ontology", "mes-battery-shapes.ttl")
READONLY_ROLE = "ontology_ro"


def admin_dsn() -> str:
    return os.environ.get("MES_ADMIN_DSN", DEFAULT_ADMIN_DSN)


def to_rows(g: Graph) -> list[tuple]:
    """三元组 → 行。None 必须归一为 ''（NOT NULL 列），且不得丢弃 lang/datatype。"""
    rows = []
    for s, p, o in g:
        if isinstance(o, Literal):
            rows.append(
                (
                    str(s),
                    str(p),
                    str(o),
                    "literal",
                    o.language or "",
                    str(o.datatype) if o.datatype else "",
                )
            )
        else:
            rows.append((str(s), str(p), str(o), "uri", "", ""))
    return rows


def validate(g: Graph, shapes_path: str) -> tuple[bool, str]:
    from pyshacl import validate as shacl_validate
    from rdflib import Graph as RdfGraph

    shapes = RdfGraph()
    shapes.parse(shapes_path, format="turtle")
    conforms, _results_graph, report = shacl_validate(
        g, shacl_graph=shapes, inference="none", advanced=True
    )
    return bool(conforms), report


def load(
    ttl_path: str = DEFAULT_TTL,
    dsn: str | None = None,
    *,
    reset: bool = False,
    shapes_path: str | None = DEFAULT_SHAPES,
) -> tuple[int, int]:
    """返回 `(ttl 三元组数, 灌库后表内行数)`。"""
    g = Graph()
    g.parse(ttl_path, format="turtle")

    if shapes_path:
        conforms, report = validate(g, shapes_path)
        if not conforms:
            raise SystemExit(f"SHACL 校验未通过，已中止灌库：\n{report}")

    rows = to_rows(g)
    with psycopg.connect(dsn or admin_dsn(), autocommit=True) as conn:
        conn.execute(DDL)
        if reset:
            conn.execute("TRUNCATE triples")
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO triples (s, p, o, o_kind, o_lang, o_datatype) "
                "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                rows,
            )
        # 显式授权是主路径（init 的 ALTER DEFAULT PRIVILEGES 只是兜底）
        try:
            conn.execute(f"GRANT SELECT ON triples TO {READONLY_ROLE}")
        except psycopg.errors.UndefinedObject:
            print(
                f"[warn] 角色 {READONLY_ROLE} 不存在，跳过授权；"
                "请确认 compose 的 init 脚本已执行",
                file=sys.stderr,
            )
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM triples")
            total = cur.fetchone()[0]
    return len(rows), total


def main() -> None:
    ap = argparse.ArgumentParser(description="把 TTL 本体灌入 PostgreSQL 三元组表")
    ap.add_argument("--ttl", default=DEFAULT_TTL)
    ap.add_argument("--shapes", default=DEFAULT_SHAPES)
    ap.add_argument("--no-validate", action="store_true")
    ap.add_argument("--reset", action="store_true", help="先 TRUNCATE 再灌（彻底同步）")
    ap.add_argument("--dsn", default=None, help="覆盖 MES_ADMIN_DSN")
    a = ap.parse_args()

    n_ttl, n_db = load(
        a.ttl,
        a.dsn,
        reset=a.reset,
        shapes_path=None if a.no_validate else a.shapes,
    )
    print(f"TTL 三元组：{n_ttl}；表内行数：{n_db}")


if __name__ == "__main__":
    main()
