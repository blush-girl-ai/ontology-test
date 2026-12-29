"""T10 / T12：loader 幂等性与灌库保真（需要超级用户 DSN，会重灌数据）。

    .\\.venv\\Scripts\\python.exe tests\\loader_test.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import psycopg
from rdflib import Graph, Literal

from mes_ontology import loader

FAILURES: list[str] = []


def check(name: str, ok: object, detail: str = "") -> None:
    print(("PASS  " if ok else "FAIL  ") + name + (f"  — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(name)


def ttl_counts(path: str) -> tuple[int, int]:
    """TTL 侧带语言标签 / 带数据类型的字面量**出现次数**。"""
    g = Graph()
    g.parse(path, format="turtle")
    lang = sum(1 for _s, _p, o in g if isinstance(o, Literal) and o.language)
    dt = sum(1 for _s, _p, o in g if isinstance(o, Literal) and o.datatype)
    return lang, dt


def db_counts(dsn: str) -> tuple[int, int, int]:
    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM triples")
        total = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM triples WHERE o_lang <> ''")
        lang = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM triples WHERE o_datatype <> ''")
        dt = cur.fetchone()[0]
    return total, lang, dt


def main() -> None:
    dsn = loader.admin_dsn()
    ttl = loader.DEFAULT_TTL

    ttl_n, n1 = loader.load(ttl_path=ttl, dsn=dsn)
    check("T10 首次灌库 1073 行", ttl_n == 1073 and n1 == 1073, f"ttl={ttl_n} db={n1}")

    _ttl_n, n2 = loader.load(ttl_path=ttl, dsn=dsn)
    check("T10 重复灌库行数不增（ON CONFLICT DO NOTHING）", n2 == n1, f"db={n2}")

    _ttl_n, n3 = loader.load(ttl_path=ttl, dsn=dsn, reset=True)
    check("T10 --reset 后重灌行数一致", n3 == 1073, f"db={n3}")

    # T12 保真：行数不变不代表 lang/datatype 没被丢成 ''，必须单独比对
    t_lang, t_dt = ttl_counts(ttl)
    _total, d_lang, d_dt = db_counts(dsn)
    check(
        "T12 语言标签出现次数 TTL = DB",
        t_lang == d_lang,
        f"ttl={t_lang} db={d_lang}",
    )
    check(
        "T12 数据类型出现次数 TTL = DB",
        t_dt == d_dt,
        f"ttl={t_dt} db={d_dt}",
    )

    if FAILURES:
        raise SystemExit(1)
    print("\nT10 / T12 全部通过")


main()
