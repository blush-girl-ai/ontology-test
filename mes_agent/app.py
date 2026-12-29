"""MES 本体 Agent 的 Web 应用：HTTP 接口 + SSE 事件流 + 前端静态页。

路由：
- `GET  /`               前端页面（`web/agent.html`）
- `GET  /api/health`     健康检查 + 当前配置摘要（不含密钥）
- `GET  /api/tools`      Agent 实际可见的工具目录（来自 MCP `list_tools`）
- `POST /api/chat`       提问；响应是 SSE 流，逐条推送运行事件
- `GET  /api/traces`     历史运行列表
- `GET  /api/traces/{id}` 某次运行的完整 trace

关于 SSE 与前端：
服务端用 `sse-starlette` 的 `EventSourceResponse`（官方组件）；
前端用 vendor 的 `@coderminer/fetch-event-source`（支持 POST + body）。
两边都是现成组件，本模块只做路由装配与事件投递。
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from sse_starlette.sse import EventSourceResponse

from .agent import MesAgent, SOURCE_TOOLS
from .config import Config, ConfigError
from .events import AgentEvent
from .traces import TraceWriter

WEB_DIR = Path(__file__).resolve().parent.parent / "web"


def _sse_payload(event: AgentEvent) -> dict[str, str]:
    """把事件包成 SSE 帧。

    `data` 里放完整 JSON（含 type/seq/at_ms/data），前端按 `type` 分派。
    """
    return {"event": event.type, "data": event.to_json()}


def create_app(config: Config) -> Starlette:
    """装配应用。`config` 已在外部装配好（密钥缺失时上层直接报错）。"""
    agent = MesAgent(config)
    trace_writer = TraceWriter(config.traces_dir)

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        await agent.start()
        try:
            yield
        finally:
            await agent.stop()

    async def index(_request: Request) -> FileResponse:
        return FileResponse(WEB_DIR / "agent.html")

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "model": config.model,
                "base_url": config.base_url,
                "max_tokens": config.max_tokens,
                "tools_blocked": list(_blocked_tools()),
            }
        )

    async def tools(_request: Request) -> JSONResponse:
        source = _request.query_params.get("source")
        if source is not None and source not in SOURCE_TOOLS:
            return JSONResponse({"error": "unknown_source"}, status_code=400)
        return JSONResponse({"tools": await agent.list_tools(source)})

    async def chat(request: Request) -> EventSourceResponse:
        """提问并流式返回运行事件。

        问题在 **request body** 里（POST 语义），不进 URL、不进访问日志。
        """
        try:
            payload = await request.json()
        except (json.JSONDecodeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        source = payload.get("source", "mes")
        if source not in ("mes", "bat2024"):
            return EventSourceResponse(
                _error_stream("数据源只能为 mes 或 bat2024"), media_type="text/event-stream"
            )
        question = str(payload.get("question") or "").strip()
        if not question:
            return EventSourceResponse(
                _error_stream("问题不能为空"), media_type="text/event-stream"
            )

        async def event_stream() -> AsyncIterator[dict[str, str]]:
            events: list[AgentEvent] = []
            answer = ""
            run_id = ""
            persisted = False

            def persist() -> None:
                """把本轮运行落盘为 trace。幂等 —— 只写一次。

                实测 `run_end` 产出时 SDK span 已全部导出完毕（drain 后再取为 0），
                因此可以安全地在推 `run_end` 之前落盘。
                """
                nonlocal persisted
                if persisted or not run_id:
                    return
                persisted = True
                trace_writer.write(
                    run_id,
                    events,
                    answer=answer,
                    spans=agent.span_processor.drain(),
                )

            # 本地单用户工具：跑之前把上一轮残留的 span 清掉，避免跨轮混入。
            agent.span_processor.drain()
            try:
                async for event in agent.run(question, source):
                    events.append(event)
                    if event.type == "run_start":
                        run_id = str(event.data.get("run_id", ""))
                    elif event.type == "run_end":
                        answer = str(event.data.get("answer", ""))
                        # 先落盘再推 run_end：保证客户端收到 run_end 时 trace 已在盘上，
                        # 消除「刚结束就查 /api/traces 查不到本次运行」的竞态。
                        persist()
                    yield _sse_payload(event)
            except Exception as exc:  # noqa: BLE001 — 兜底：不让连接裸断
                error_event = AgentEvent(
                    type="error",
                    seq=len(events) + 1,
                    at_ms=0,
                    data={"message": f"{type(exc).__name__}: {exc}"},
                )
                events.append(error_event)  # 失败也要留痕进 trace
                yield _sse_payload(error_event)
            finally:
                persist()

        return EventSourceResponse(event_stream(), media_type="text/event-stream")

    async def traces_index(_request: Request) -> JSONResponse:
        return JSONResponse({"runs": trace_writer.list_runs()})

    async def traces_detail(request: Request) -> JSONResponse:
        run_id = request.path_params["run_id"]
        data = trace_writer.read_run(run_id)
        if data is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return JSONResponse(data)

    routes = [
        Route("/", index),
        Route("/api/health", health),
        Route("/api/tools", tools),
        Route("/api/chat", chat, methods=["POST"]),
        Route("/api/traces", traces_index),
        Route("/api/traces/{run_id}", traces_detail),
        Mount("/static", StaticFiles(directory=WEB_DIR), name="static"),
    ]

    return Starlette(routes=routes, lifespan=lifespan)


def _blocked_tools() -> tuple[str, ...]:
    from .agent import BLOCKED_TOOLS

    return BLOCKED_TOOLS


async def _error_stream(message: str) -> AsyncIterator[dict[str, str]]:
    yield {
        "event": "error",
        "data": json.dumps(
            {
                "type": "error",
                "seq": 1,
                "at_ms": 0,
                "data": {"message": message},
            },
            ensure_ascii=False,
        ),
    }


def main() -> None:
    """入口：`python -m mes_agent.app`"""
    import uvicorn

    from .config import load

    try:
        config = load()
    except ConfigError as exc:
        raise SystemExit(f"配置错误：\n{exc}") from exc

    print(f"MES 本体 Agent · 模型 {config.model} · http://{config.host}:{config.port}")
    uvicorn.run(
        create_app(config),
        host=config.host,
        port=config.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
