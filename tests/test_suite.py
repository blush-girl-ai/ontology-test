"""pytest 包装层：把独立测试脚本当作子进程执行。

项目现有测试是**独立脚本**（各自 `anyio.run(main)` + 自带 check/汇总），
不是 pytest 风格的 `test_` 函数 —— 这是有意的设计：脚本能脱离 pytest 直接跑，
输出是给人看的逐条 PASS/FAIL 与「N/N 通过」。

CI 需要 pytest 的报告格式与失败定位，所以这里加一层**最薄的包装**：
不改动脚本本身，只用子进程执行并断言退出码；失败时把脚本输出原样带出来。

    .venv\\Scripts\\python.exe -m pytest tests/ -v

注意：三个脚本按顺序执行且顺序有意义 —— `loader_test.py` 会 TRUNCATE 后重灌数据，
必须排在读数据的 `smoke_test.py` / `stdio_test.py` 之后。

`ontology_test.py` 只读 TTL、不连数据库，因此排在最前面，不受灌库顺序影响。

`agent_test.py` 需要 DeepSeek key，CI 没有密钥时会自行打印 SKIP 并以 0 退出，
因此可以安全地纳入 CI（见该文件顶部的说明）。
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TESTS_DIR = os.path.join(ROOT, "tests")

SCRIPTS = [
    "ontology_test.py",
    "schema_test.py",
    "smoke_test.py",
    "stdio_test.py",
    "loader_test.py",
    "agent_test.py",
]


@pytest.mark.parametrize("script", SCRIPTS)
def test_script(script: str) -> None:
    path = os.path.join(TESTS_DIR, script)
    # 强制子进程用 UTF-8 输出：Windows 默认代码页是 cp936，
    # 否则中文用例名在管道里会被按 cp936 编码、按 utf-8 解码而变成乱码
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    proc = subprocess.run(
        [sys.executable, path],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=900,
    )
    out = proc.stdout or ""
    print(out)
    if proc.returncode != 0:
        print(proc.stderr or "", file=sys.stderr)
        tail = "\n".join(out.strip().splitlines()[-40:])
        pytest.fail(f"{script} 退出码 {proc.returncode}\n---- 脚本输出尾部 ----\n{tail}")
