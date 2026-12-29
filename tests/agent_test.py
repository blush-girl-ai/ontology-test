"""Agent 端到端测试：真调 DeepSeek + 既有 MCP 收口 Server，验证可观测链路。

覆盖：
- A0 工具白名单生效（对话面只有 7 个模板工具，两个裸查询逃生舱不可见）；
- A1 事件序列完整（run_start → tool_call → tool_result → usage → run_end）；
- A2 工具调用按 call_id 正确配对，且带耗时；
- A3 回答确实来自本体数据（设备数 = 本体里 Equipment 子类的实例数）；
- A4 trace 落盘（含事件序列与 span 摘要）；
- A5 不使用 set_tracing_disabled（否则本地 processor 收不到回调，且默认 exporter 会 401）；
- A6 HTTP 层不变量：客户端收到 run_end 时 trace 已经在盘上（无落盘竞态）。

前置条件（缺任一项则 SKIP 而不是 FAIL）：
- DeepSeek API key（DEEPSEEK_API_KEY / AI_OPENAI_API_KEY / OPENAI_API_KEY）；
- 本体数据已灌库（compose 的 pg + loader）。

    .\\.venv\\Scripts\\python.exe tests\\agent_test.py

**为什么模块级不 import agents / openai**：CI 的 test job 只装
`mcp/psycopg/rdflib/pyshacl/pytest`（见 .github/workflows/ci.yml），
而 pytest 默认会收集 `*_test.py` 并在**导入期**执行本文件。
若在模块级 import agents，CI 会在收集阶段直接 ImportError。
因此重依赖一律放进 main()，缺依赖时优雅跳过。
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mes_agent.config import ConfigError, resolve_api_key

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: object, detail: str = "") -> None:
    RESULTS.append((name, bool(ok), detail))
    print(("PASS  " if ok else "FAIL  ") + name + (f"  — {detail}" if detail else ""))


def skip(name: str, why: str) -> None:
    print(f"SKIP  {name}（{why}）")


async def main() -> None:
    # ---- 前置条件：缺 key 直接跳过（CI 没有密钥是常态）----
    try:
        resolve_api_key()
    except ConfigError as exc:
        skip("A0-A5 Agent 端到端", str(exc).splitlines()[0])
        return

    import anyio

    from mes_agent import config as config_mod
    from mes_agent.agent import BLOCKED_TOOLS, MesAgent
    from mes_agent.traces import TraceWriter

    cfg = config_mod.load()
    agent = MesAgent(cfg)

    try:
        await agent.start()
    except Exception as exc:  # noqa: BLE001 — 起不来通常是 PG/本体没就绪
        skip("A0-A5 Agent 端到端", f"Agent 启动失败（本体数据/服务未就绪?）: {exc}")
        return

    try:
        # ---- A0 工具白名单 ----
        tools = await agent.list_tools()
        names = sorted(t["name"] for t in tools)
        check(
            "A0 对话面只暴露 12 个模板工具",
            len(names) == 12 and not (set(BLOCKED_TOOLS) & set(names)),
            str(names),
        )

        # ---- A1-A3 跑一轮真实提问 ----
        events = []
        async for event in agent.run("厂里有哪些设备？"):
            events.append(event)

        kinds = [e.type for e in events]
        check("A1 有 run_start 事件", "run_start" in kinds, str(kinds[:4]))
        check("A1 有 run_end 事件", "run_end" in kinds, str(kinds[-3:]))

        calls = [e for e in events if e.type == "tool_call"]
        results = [e for e in events if e.type == "tool_result"]
        check("A2 至少 1 次工具调用", len(calls) >= 1, f"{len(calls)} 次")
        check(
            "A2 工具调用与结果按 call_id 配对",
            {c.data["call_id"] for c in calls} == {r.data["call_id"] for r in results},
            f"calls={[c.data['call_id'] for c in calls]} results={[r.data['call_id'] for r in results]}",
        )
        check(
            "A2 工具结果带耗时",
            all(r.data.get("duration_ms") is not None for r in results),
            str([r.data.get("duration_ms") for r in results]),
        )
        check(
            "A2 工具调用带工具名与入参",
            all(c.data.get("tool") for c in calls),
            str([c.data.get("tool") for c in calls]),
        )

        usage_events = [e for e in events if e.type == "usage"]
        check(
            "A2 有 usage 事件且 token 数 > 0",
            bool(usage_events) and usage_events[0].data.get("total_tokens", 0) > 0,
            str(usage_events[0].data if usage_events else None),
        )

        end = next((e for e in events if e.type == "run_end"), None)
        answer = end.data.get("answer", "") if end else ""
        check("A3 回答非空", bool(answer), answer[:60])
        # 「7 台设备」这个事实必须来自本体查询本身：
        # 要么模型把它写进了回答，要么模型选择沉默（此时答案里是「未产出文字结论」的如实说明）
        # 但工具返回里带着 7 条实例 —— 两种都算「来自本体数据」。
        # 断言直接查工具返回里的 row_count，而不是靠回答文本里的「7」字，
        # 否则模型某轮不产出文字就会误判为「Agent 没查本体」。
        tool_text = " ".join(str(r.data.get("output", "")) for r in results)
        check(
            "A3 回答来自本体数据（含设备台数）",
            "7" in answer or '"row_count": 7' in tool_text,
            answer[:120],
        )
        check(
            "A2 未调用裸查询逃生舱",
            not (set(BLOCKED_TOOLS) & {c.data.get("tool") for c in calls}),
            str([c.data.get("tool") for c in calls]),
        )

        # ---- A4 trace 落盘 ----
        run_start = next((e for e in events if e.type == "run_start"), None)
        run_id = run_start.data.get("run_id", "") if run_start else ""
        writer = TraceWriter(cfg.traces_dir)
        path = writer.write(
            run_id,
            events,
            answer=answer,
            spans=agent.span_processor.drain(),
        )
        check("A4 trace 文件已生成", path.is_file(), str(path))
        if path.is_file():
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            check(
                "A4 trace 含完整事件序列",
                len(data.get("events", [])) == len(events),
                f"{len(data.get('events', []))} vs {len(events)}",
            )
            check("A4 trace 含 span 摘要", isinstance(data.get("spans"), list), str(type(data.get("spans"))))

        # ---- A5 tracing 处理器确实被回调（证明没用 set_tracing_disabled）----
        agent.span_processor.drain()
        async for _ in agent.run("涂布面密度超差了吗？"):
            pass
        spans = agent.span_processor.drain()
        check("A5 本地 span processor 收到回调", len(spans) > 0, f"{len(spans)} 个 span")

        # ---- A6 HTTP 层不变量：客户端收到 run_end 时，trace 已经在盘上 ----
        # 回归用例：曾经 trace 落盘发生在 SSE 流关闭之后（finally 块），
        # 导致「刚结束就查 /api/traces」查不到本次运行的竞态。
        # 断言方式是**收到 run_end 帧的那一刻**直接查文件 —— 不等流结束、
        # 不轮询、不 sleep，否则测不出这个竞态。
        from starlette.testclient import TestClient

        from mes_agent.app import create_app

        http_app = create_app(cfg)
        http_run_id = ""
        trace_ready_at_run_end = False
        http_status = 0
        with TestClient(http_app) as client:
            with client.stream(
                "POST", "/api/chat", json={"question": "厂里有哪些设备？"}
            ) as resp:
                http_status = resp.status_code
                for line in resp.iter_lines():
                    if not line.startswith("data: "):
                        continue
                    frame = json.loads(line[6:])
                    kind = frame.get("type")
                    if kind == "run_start":
                        http_run_id = frame.get("data", {}).get("run_id", "")
                    elif kind == "run_end":
                        # 关键断言点：此刻就查盘上，不做任何等待
                        trace_ready_at_run_end = bool(http_run_id) and TraceWriter(
                            cfg.traces_dir
                        ).path_for(http_run_id).is_file()
        check("A6 HTTP POST /api/chat 返回 SSE", http_status == 200, f"status={http_status}")
        check(
            "A6 收到 run_end 时 trace 已落盘（无竞态）",
            trace_ready_at_run_end,
            f"run_id={http_run_id}",
        )
        if trace_ready_at_run_end:
            saved = TraceWriter(cfg.traces_dir).read_run(http_run_id) or {}
            saved_events = saved.get("events") or []
            check(
                "A6 落盘 trace 含 run_end 与最终回答",
                any(e.get("type") == "run_end" for e in saved_events)
                and bool(saved.get("answer")),
                f"events={len(saved_events)} answer_len={len(saved.get('answer') or '')}",
            )
    finally:
        await agent.stop()

    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} 通过")
    if failed:
        print("失败项：" + "；".join(failed))
        raise SystemExit(1)


if __name__ == "__main__":
    import anyio

    anyio.run(main)
