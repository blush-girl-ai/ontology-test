"""生成 Ontop 所需的 TBox 本体文件与原生映射（.obda）。

Ontop 是虚拟知识图谱（OBDA）引擎：SPARQL 由「本体（TBox）」+「映射」翻译成
SQL，直接下推到 PostgreSQL 执行 —— **数据不搬家、不落 RDF 副本**。

本脚本把 ontology/mes-battery.ttl 拆成两份产物：

  ontology-tbox.ttl   词汇部分（类 / 属性 / 子类关系 / domain / range / 标签）
                      → 作为 Ontop 的 --ontology，提供语义（可做子类与域值推理）
  mapping.obda        实例部分（ABox）的映射
                      → 作为 Ontop 的 --mapping，把 PG 的 triples 表翻译成 RDF

为什么必须拆开：PG 的 triples 表里既有词汇行（280 行）也有实例行（526 行）。
若映射全表、同时把整个 TTL 当本体，同一事实会出现两次（本体断言 + 映射行），
查询结果出现重复行。拆开后：词汇事实只来自本体文件，实例事实只来自 PG 表。

只依赖 TTL，不连数据库：映射由 TTL 的 ABox 推导，PG 侧靠 SQL 条件命中对应行。

格式选择的踩坑记录（Ontop 5.5.0 实测）
------------------------------------
1. R2RML 的 rr:columnName 不被 Ontop 的解析器支持（subjectMap 会被整块丢弃）；
   只有 rr:template 可用。
2. R2RML 的 rr:template 会被拆成「固定前缀 + 占位符」，前缀充当 IRI 基址。
   模板写成 "{o}"（空前缀）时，Ontop 退回默认基址 http://example.com/base/，
   把完整 IRI 编码成 "http://example.com/base/http%3A%2F%2F..." 这种废值。
   要修正就得按命名空间拆映射，并让 SQL 用函数截取本地名 —— 但
3. R2RML 的 SQL 视图里只要出现函数（replace / substr / split_part），
   Ontop 就无法判定项是 grounded 的（"The term was expected to be grounded"），
   整份映射直接加载失败。
   → R2RML + 纯列 + 固定前缀模板三者无法同时满足，除非额外在 PG 里建视图。
4. Ontop 原生映射（.obda）做的是 Turtle 文本级替换，完整 IRI 原样通过，
   不需要改数据库，因此这里选原生格式。
   代价：字面量是直接拼进 Turtle 模板的，若值里含 " \\ 换行 制表 会破坏语法。
   本脚本会在生成前做守卫检查，命中就报错（当前数据 382 条字面量均干净）。

用法（项目根目录执行）：
    .venv\\Scripts\\python.exe docker\\ontop\\generate_mapping.py
"""

from __future__ import annotations

import os
from collections import defaultdict

from rdflib import Graph, Literal, URIRef
from rdflib.namespace import OWL, RDF

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TTL = os.path.join(ROOT, "ontology", "mes-battery.ttl")
OUT_DIR = os.path.join(ROOT, "docker", "ontop")
TBOX_OUT = os.path.join(OUT_DIR, "ontology-tbox.ttl")
MAPPING_OUT = os.path.join(OUT_DIR, "mapping.obda")

# 在 TTL 里被声明为「词汇节点」的类型：这些节点的主体三元组属于 TBox
VOCAB_TYPES = {
    OWL.Class,
    OWL.ObjectProperty,
    OWL.DatatypeProperty,
    OWL.AnnotationProperty,
    RDF.Property,
    OWL.Ontology,
}

# 原生映射把字面量直接拼进 Turtle 模板，这些字符会破坏语法
UNSAFE_LITERAL_CHARS = ('"', "\\", "\n", "\r", "\t")

PREFIX_DECLARATION = """[PrefixDeclaration]
:\thttp://example.org/mes-battery#
rdf:\thttp://www.w3.org/1999/02/22-rdf-syntax-ns#
rdfs:\thttp://www.w3.org/2000/01/rdf-schema#
owl:\thttp://www.w3.org/2002/07/owl#
xsd:\thttp://www.w3.org/2001/XMLSchema#
"""

MAPPING_HEADER = """
[MappingDeclaration] @collection [[
"""


def split_tbox_abox(g: Graph) -> tuple[list, list, set]:
    """按主体是否为词汇节点，拆出 TBox / ABox。"""
    vocab_subjects = {s for s, p, o in g if o in VOCAB_TYPES}
    tbox = [(s, p, o) for s, p, o in g if s in vocab_subjects]
    abox = [(s, p, o) for s, p, o in g if s not in vocab_subjects]
    return tbox, abox, vocab_subjects


def subject_filter(vocab_subjects: set) -> str:
    """生成「排除词汇主体」的 SQL 条件，保证映射只覆盖实例行。

    命名空间按 '#' 或结尾 '/' 归并为 LIKE 模式；本体 IRI 自身（无 '#'、无尾斜杠）
    退化为精确匹配 —— 否则会连实例命名空间一起排除掉。
    """
    like_ns: set[str] = set()
    exact: set[str] = set()
    for s in vocab_subjects:
        u = str(s)
        if "#" in u:
            like_ns.add(u[: u.index("#") + 1])
        elif u.endswith("/"):
            like_ns.add(u)
        else:
            exact.add(u)

    parts = [f'"s" not like \'{ns}%\'' for ns in sorted(like_ns)]
    parts += [f'"s" <> \'{u}\'' for u in sorted(exact)]
    return " and ".join(parts)


def group_abox(abox: list) -> dict:
    """按 (谓词, 对象类型, 数据类型, 语言标记) 分组。"""
    groups: dict = defaultdict(list)
    for s, p, o in abox:
        if isinstance(o, Literal):
            kind = "literal"
            dt = str(o.datatype) if o.datatype else ""
            lang = o.language or ""
        else:
            kind, dt, lang = "uri", "", ""
        groups[(str(p), kind, dt, lang)].append((s, o))
    return groups


def check_literals(groups: dict) -> None:
    """原生映射按 Turtle 文本替换字面量，特殊字符会破坏语法 —— 命中就报错。"""
    bad: list[str] = []
    for (pred, kind, dt, lang), rows in groups.items():
        if kind != "literal":
            continue
        for s, o in rows:
            text = str(o)
            if any(c in text for c in UNSAFE_LITERAL_CHARS):
                bad.append(f"{pred} @ {s} -> {text!r}")
    if bad:
        preview = "\n".join(bad[:10])
        raise SystemExit(
            "字面量含有会破坏 Turtle 模板的字符（\" \\ 换行 制表），"
            "原生映射无法安全承载。\n"
            f"命中 {len(bad)} 处，前 10 条：\n{preview}\n"
            "处理方式：改用 R2RML 映射 + 在 PG 中建视图暴露本地名列（见模块 docstring）。"
        )


def object_term(kind: str, dt: str, lang: str) -> str:
    """对象项的 Turtle 写法。"""
    if kind == "uri":
        return "<{o}>"
    if lang:
        return "{o}@" + lang
    if dt:
        prefix = "xsd:" if dt.startswith("http://www.w3.org/2001/XMLSchema#") else "<"
        local = dt.rsplit("#", 1)[-1] if prefix == "xsd:" else dt
        return f"{{o}}^^{prefix}{local}"
    # 普通字面量在 RDF 1.1 中等价于 xsd:string
    return "{o}^^xsd:string"


def build_mapping(groups: dict, subj_filter: str) -> str:
    out = [PREFIX_DECLARATION, MAPPING_HEADER]
    for idx, (pred, kind, dt, lang) in enumerate(sorted(groups), start=1):
        conds = [f'"p" = \'{pred}\'', f'"o_kind" = \'{kind}\'']
        if kind == "literal":
            conds.append(f'"o_datatype" = \'{dt}\'')
            conds.append(f'"o_lang" = \'{lang}\'')

        sql = (
            'select "s", "o" from "triples" where '
            + " and ".join(conds)
            + " and "
            + subj_filter
        )

        count = len(groups[(pred, kind, dt, lang)])
        out.append(f"mappingId\tp{idx:03d}")
        out.append(f"target\t\t<{{s}}> <{pred}> {object_term(kind, dt, lang)} .")
        out.append(f"source\t\t{sql}")
        out.append("")
    out.append("]]\n")
    return "\n".join(out)


def main() -> None:
    g = Graph()
    g.parse(TTL, format="turtle")

    tbox, abox, vocab_subjects = split_tbox_abox(g)
    groups = group_abox(abox)
    check_literals(groups)
    subj_filter = subject_filter(vocab_subjects)

    os.makedirs(OUT_DIR, exist_ok=True)

    tg = Graph()
    for t in tbox:
        tg.add(t)
    tg.bind("mes", "http://example.org/mes-battery#")
    tg.bind("mesd", "http://example.org/mes-battery/data/")
    tg.serialize(destination=TBOX_OUT, format="turtle")

    with open(MAPPING_OUT, "w", encoding="utf-8") as fh:
        fh.write(build_mapping(groups, subj_filter))

    print(f"TBox triples : {len(tbox)}  ->  {TBOX_OUT}")
    print(f"ABox triples : {len(abox)}")
    print(f"Mappings     : {len(groups)}  ->  {MAPPING_OUT}")


if __name__ == "__main__":
    main()
