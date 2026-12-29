"""本体一致性测试（TTL 层）：把「打印脚本」升级成**可断言、可进 CI** 的用例。

来源：工作区里原先那份未跟踪的 `tests/test_ontology.py`（硬编码 `D:\\desk\\study\\work\\test\\...`
绝对路径，入库会让 ubuntu CI 在收集期报错）。本文件是它的可移植 + 可断言版本：

改动点：
1. **路径可移植**：TTL 由仓库根推导（`Path(__file__).resolve().parents[1]`），也可用命令行参数覆盖；
   不再出现任何本机绝对路径。
2. **有守卫**：`main()` 只在 `__main__` 下执行 —— 即使有人把本文件误当成 pytest 模块收集，
   导入也只是定义函数，不会打印、不会执行、不会报错。
3. **从「打印」变成「断言」**：原来只是把结果 print 出来给人看；现在每条结论都有断言，
   模型被改坏时会**红**，而不是悄悄多出/少掉几个实例。
4. **独立复算**：单项结论不采信本体里写好的 `itemResult`，而是用「采集值 vs 标准上下限」
   在本脚本里**重新算一遍**再比对 —— 这样「结论写错了」也能被抓到。

用法：
    .\\.venv\\Scripts\\python.exe tests\\ontology_test.py
    .\\.venv\\Scripts\\python.exe tests\\ontology_test.py path/to/other.ttl
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from rdflib import Graph, Namespace, RDF

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TTL = ROOT / "ontology" / "mes-battery.ttl"

MES = Namespace("http://example.org/mes-battery#")
MESD = Namespace("http://example.org/mes-battery/data/")

EXPECTED_TRIPLES = 1073
EXPECTED_PARAMS = 12
EXPECTED_STANDARDS = 4
EXPECTED_ITEMS = 16

# 标准上下限（来自既有 12 条采集记录的 4 组互异规格；此处独立写一份，
# 用来交叉验证本体里的标准没被改歪）
EXPECTED_LIMITS = {
    "STD-COAT-DENSITY": (160.0, 170.0, "g/m2"),
    "STD-ROLL-THICK": (0.100, 0.110, "mm"),
    "STD-FILL-AMOUNT": (700.0, 740.0, "g"),
    "STD-FORM-CURRENT": (135.0, 145.0, "A"),
}

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: object, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(("PASS  " if ok else "FAIL  ") + name + (f"  — {detail}" if detail else ""))


def local(iri) -> str:
    return str(iri).rsplit("/", 1)[-1]


def load(ttl: str) -> Graph:
    g = Graph()
    g.parse(ttl, format="turtle")
    return g


def main(ttl: str = str(DEFAULT_TTL)) -> int:
    print(f"本体文件：{ttl}")
    g = load(ttl)

    # ---- 规模 ----
    check(f"T18 本体三元组数 = {EXPECTED_TRIPLES}", len(g) == EXPECTED_TRIPLES, str(len(g)))

    # ---- 工艺参数实例（原脚本的查询 1）----
    params = sorted(set(g.subjects(RDF.type, MES.ProcessParameter)), key=str)
    check(f"T18 工艺参数实例 = {EXPECTED_PARAMS}", len(params) == EXPECTED_PARAMS, str(len(params)))
    for p in params:
        print(f"        {local(p):14s} {g.value(p, MES.name)}")

    # ---- 超差参数（原脚本的查询 2）----
    out_of_spec = []
    for p in params:
        val = float(g.value(p, MES.value))
        lo = float(g.value(p, MES.lowerLimit))
        hi = float(g.value(p, MES.upperLimit))
        if val < lo or val > hi:
            out_of_spec.append((local(p), str(g.value(p, MES.name)), val, lo, hi))
    for row in out_of_spec:
        print(f"        超差 {row}")
    check("T18 超差工艺参数 = 2 项", len(out_of_spec) == 2, str(len(out_of_spec)))
    check(
        "T18 超差项为 A02 的面密度与辊压厚度",
        {r[0] for r in out_of_spec} == {"PRM-A02-COAT", "PRM-A02-ROLL"},
        str(sorted(r[0] for r in out_of_spec)),
    )

    # ---- 检验标准 ----
    stds = sorted(set(g.subjects(RDF.type, MES.InspectionStandard)), key=str)
    check(f"T18 检验标准实例 = {EXPECTED_STANDARDS}", len(stds) == EXPECTED_STANDARDS, str(len(stds)))
    for s in stds:
        code = local(s)
        lo = float(g.value(s, MES.lowerLimit))
        hi = float(g.value(s, MES.upperLimit))
        unit = str(g.value(s, MES.unit))
        exp = EXPECTED_LIMITS.get(code)
        check(
            f"T18 标准 {code} 的上下限/单位正确",
            exp is not None and (lo, hi, unit) == exp,
            f"{lo}~{hi} {unit}",
        )
        check(
            f"T18 标准 {code} 声明了适用产品与判定方式",
            g.value(s, MES.appliesToProduct) is not None
            and g.value(s, MES.judgementMethod) is not None,
        )

    # ---- 检验项（单件级判定）----
    items = sorted(set(g.subjects(RDF.type, MES.InspectionItem)), key=str)
    check(f"T18 检验项实例 = {EXPECTED_ITEMS}", len(items) == EXPECTED_ITEMS, str(len(items)))

    bad_links: list[str] = []
    mismatch: list[str] = []
    fail_items: list[str] = []
    for it in items:
        std = g.value(it, MES.judgedAgainst)
        prm = g.value(it, MES.measuredParameter)
        res = g.value(it, MES.itemResult)
        if std is None or prm is None or res is None:
            bad_links.append(local(it))
            continue
        if str(res) == "FAIL":
            fail_items.append(local(it))
        # 独立复算：采集值 vs 标准上下限
        val = float(g.value(prm, MES.value))
        lo = float(g.value(std, MES.lowerLimit))
        hi = float(g.value(std, MES.upperLimit))
        expect = "PASS" if lo <= val <= hi else "FAIL"
        if str(res) != expect:
            mismatch.append(f"{local(it)} 标 {res} 实为 {expect}（{val} vs {lo}~{hi}）")

    check("T18 每个检验项都有依据/实测来源/结论", not bad_links, str(bad_links))
    check(
        "T18 检验项结论与「采集值 vs 标准上下限」复算一致",
        not mismatch,
        str(mismatch),
    )
    check(
        "T18 不合格检验项恰为 A02 的面密度与厚度（首检+复检共 4 条）",
        set(fail_items)
        == {
            "ITM-A02-01-COAT",
            "ITM-A02-01-ROLL",
            "ITM-A02-02-COAT",
            "ITM-A02-02-ROLL",
        },
        str(sorted(fail_items)),
    )

    # ---- 检验单 -> 检验项 ----
    qis = sorted(set(g.subjects(RDF.type, MES.QualityInspection)), key=str)
    check("T18 检验单 = 4 张", len(qis) == 4, str(len(qis)))
    for qi in qis:
        its = list(g.objects(qi, MES.hasItem))
        check(
            f"T18 检验单 {local(qi)} 含 4 个检验项",
            len(its) == 4,
            str(sorted(local(x) for x in its)),
        )

    # ---- 不再残留检验单级的 inspectedAgainst（判定依据只在检验项上）----
    residual = list(g.triples((None, MES.inspectedAgainst, None)))
    check("T18 检验单级 inspectedAgainst 已清空（依据只在检验项）", not residual, str(len(residual)))

    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
    if failed:
        print("失败用例：")
        for n in failed:
            print("  -", n)
        return 1
    return 0


if __name__ == "__main__":
    argv = [a for a in sys.argv[1:] if not a.startswith("-")]
    ttl = argv[0] if argv else os.environ.get("MES_TTL", str(DEFAULT_TTL))
    raise SystemExit(main(ttl))
