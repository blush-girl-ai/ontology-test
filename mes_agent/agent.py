"""Agent 组装与事件翻译。

职责边界（刻意收窄，避免变成"什么都自己写"）：
- **组装**：DeepSeek 客户端 + 既有 `mes_ontology.server`（MCP stdio）→ 一个 `Agent`。
  Agent 循环、工具调用、终止条件全部由 `openai-agents` SDK 承担。
- **翻译**：把 SDK 的 `stream_events()` 翻译成本项目的 `AgentEvent`。
  这是唯一"必须自写"的环节 —— SDK 不可能知道我们要展示什么。

关键实现依据（均为真机实测，非记忆）：
- `tool_call_item.raw_item` 是 `ResponseFunctionToolCall`，直接带
  `name` / `arguments` / `call_id`（**没有** `.function` 子对象）。
- `tool_call_output_item.raw_item` 是 dict，键为 `call_id` / `output` / `type`。
  两者按 `call_id` 配对，用来算工具耗时。
- usage 取 `result.context_wrapper.usage`（`result.usage` 是 `None`）。
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from agents import (
    Agent,
    Runner,
    set_default_openai_api,
    set_default_openai_client,
    set_trace_processors,
)
from agents.mcp import MCPServerStdio
from agents.mcp.util import ToolFilterStatic
from openai import AsyncOpenAI
from openai import AuthenticationError

from .config import API_KEY_VARS, Config, ConfigError, api_key_candidates
from .events import AgentEvent, EventBuffer
from .traces import LocalSpanProcessor

AGENT_NAME = "MES 本体助手"
AGENT_INSTRUCTIONS = (
    "你是 MES 新能源电池本体的知识助手。\n"
    "回答前必须先用工具查询本体数据，不要凭记忆或常识编造工厂、设备、批次、工单、工艺参数等具体数值。\n"
    "本体数据由 mes_ontology MCP Server 提供，覆盖工厂-车间-产线-工位-设备、工单-工序-工艺参数、"
    "物料批次-产品批次-检验-缺陷-告警三条主线。\n"
    "回答用简洁的中文，关键结论直接给出数值与单位；数据缺失时明说查不到，不要推测。\n"
    "每轮只允许查询指定数据源。MES 为演示数据，不能当成实际生产数据。"
    "bat2024 提供表结构和少量命名个体。查车间、产线和工单类型时先调用"
    " schema_search(kind='individual', keyword='')，按标签或编码核对。"
    "名称和编码不能证明上下级关系。没有接入生产流水，不能据此回答实际产量或推断为零。"
    "查 bat2024 表结构时：schema_class_detail 的 column_count 是**字段真实总数**，"
    "columns 是分页，返回里带 next_offset —— 还有字段就继续翻页，"
    "别看到一页就当成全部；字段详情用返回里的 iri 原样传给 schema_property_detail，"
    "不要自己拼 IRI。\n"
    "跨库不查询：题目问到哪边就用哪边的工具，拿不到就明说。"
)

# 对话面只暴露 12 个模板工具（14 个注册工具 - 2 个裸查询逃生舱）。
# readonly_sql / sparql_query 是裸查询逃生舱：放开后模型会自发调用，
# 而两路语义不等价（裸 SQL 查 mes:Equipment 得 0 条，Ontop 的 entities_by_type 得 7 条含子类），
# 会让同一问题出现两种口径。逃生舱保留给人工排障，不进对话面。
BLOCKED_TOOLS: tuple[str, ...] = ("readonly_sql", "sparql_query")

MAX_TOOL_RESULT_CHARS = 4000


@dataclass
class ToolCallState:
    """一次工具调用的在途状态。

    用 dataclass 承载**结构化字段**（而不是一堆散落的布尔标志位），
    避免布尔状态树：状态由 `call_id` 索引，配对靠字典查找。
    """

    call_id: str
    name: str
    arguments: str
    started_at: float = field(default_factory=time.perf_counter)


def _stringify(value: Any, limit: int = MAX_TOOL_RESULT_CHARS) -> str:
    """把任意工具输出压成可展示的字符串。

    工具结果通常是 `{'type':'text','text':'<json>'}`（SDK 包装），
    这里把内层 JSON 尝试解析后用缩进展示，便于前端展开阅读。
    """
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False, default=str)
    stripped = text.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            pass
        else:
            text = json.dumps(parsed, ensure_ascii=False, indent=2)
    if len(text) > limit:
        text = text[:limit] + f"\n…（已截断，原始长度 {len(text)} 字符）"
    return text


def _extract_text(value: Any) -> str:
    """从 SDK 的工具输出包装里取出正文。

    `use_structured_content=True` 时 output 是 dict；否则是 `{'type':'text','text':...}`。
    """
    if isinstance(value, dict):
        if value.get("type") == "text" and "text" in value:
            return str(value["text"])
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


BAT_TOOLS = frozenset({
    "schema_stats", "schema_search", "schema_class_detail",
    "schema_property_detail", "schema_table_map",
})
MES_TOOLS = frozenset({
    "schema_overview", "find_entities", "describe_entity", "trace_lot",
    "out_of_spec_params", "graph_view", "entities_by_type",
})


SOURCE_TOOLS = {"bat2024": BAT_TOOLS, "mes": MES_TOOLS}


def production_question(question: str) -> bool:
    return bool(re.search(r"产量|生产了?多少|生产数量|产出多少|产了多少", question)
                and not re.search(r"字段|表名|哪些表|表结构|SQL|怎么查|如何查", question, re.I))


def production_answer(question: str, matches: list[dict]) -> str:
    found = []
    for item in matches:
        label, code = item["label"] or "", item["name"]
        if (label and label in question) or code.lower() in question.lower():
            found.append(f"{label}（{code}）")
    prefix = "bat2024 中找到" + "、".join(found) + "。" if found else ""
    return (prefix + "当前 bat2024 本体未接入实际生产记录，无法统计所问时段的产量。"
            "需接入含产线标识、生产时间和电芯数量的 MES 记录。")


class MesAgent:
    """MES 本体 Agent：持有 MCP 连接、Agent 实例与一次运行的事件缓冲。"""

    def __init__(self, config: Config) -> None:
        self.config = config
        self._mcp: MCPServerStdio | None = None
        self._agent: Agent | None = None
        self.span_processor = LocalSpanProcessor()

    async def start(self) -> None:
        """建立 MCP 连接并准备 Agent。整个进程只做一次（连接可跨请求复用）。"""
        if self._agent is not None:
            return

        api_key = await self._pick_working_api_key()

        set_default_openai_api("chat_completions")
        set_default_openai_client(
            AsyncOpenAI(
                api_key=api_key,
                base_url=self.config.base_url,
                max_retries=1,
            )
        )

        # 关键：SDK 默认把 span 上报到 OpenAI 托管后端，用 DeepSeek key 必然 401。
        # 这里用官方「替换」语义把默认 exporter 换成本地 processor：
        # 401 消失，且 processor 仍能收到回调（用 set_tracing_disabled(True) 则收不到）。
        set_trace_processors([self.span_processor])

        # MCP 子进程只透传 os.environ：DSN / SPARQL 端点的默认值由 store.py 自己解析，
        # 本模块不复述那一份。
        self._mcp = MCPServerStdio(
            name="mes-ontology",
            params={
                "command": self.config.python_executable,
                "args": ["-m", "mes_ontology.server"],
                "cwd": str(self.config.repo_root),
                "env": dict(os.environ),
            },
            use_structured_content=True,
            tool_filter=ToolFilterStatic(blocked_tool_names=list(BLOCKED_TOOLS)),
        )
        await self._mcp.connect()

        self._agent = Agent(
            name=AGENT_NAME,
            model=self.config.model,
            instructions=AGENT_INSTRUCTIONS,
            mcp_servers=[self._mcp],
        )

    async def stop(self) -> None:
        if self._mcp is not None:
            await self._mcp.cleanup()
            self._mcp = None
        self._agent = None

    async def _pick_working_api_key(self) -> str:
        """逐个候选密钥做认证探测，返回第一个真正可用的。

        为什么必须探测：环境变量「存在」不等于密钥「有效」——
        本机 `DEEPSEEK_API_KEY` 存在但已失效（401），只按非空挑会稳定挑中它。

        探测用 `models.list()`：一次最轻量的带鉴权请求，失败即换下一个。
        """
        candidates = api_key_candidates()
        if not candidates:
            raise ConfigError(
                "未找到 DeepSeek API key。请设置以下环境变量之一："
                + "、".join(API_KEY_VARS)
            )

        failures: list[str] = []
        for name, key in candidates:
            probe = AsyncOpenAI(
                api_key=key, base_url=self.config.base_url, max_retries=0
            )
            try:
                await probe.models.list()
            except AuthenticationError:
                failures.append(f"{name}（401 无效）")
                continue
            except Exception as exc:  # noqa: BLE001 — 网络类错误不是"密钥无效"
                failures.append(f"{name}（{type(exc).__name__}: {exc}）")
                continue
            finally:
                await probe.close()
            if name != API_KEY_VARS[0]:
                print(f"[agent] 使用 {name} 作为 API key（前面的候选均不可用）")
            return key

        raise ConfigError(
            "所有候选 API key 都无法通过认证：\n  " + "\n  ".join(failures)
        )

    async def _function_tools(self) -> list[Any]:
        """列出 Agent 实际可见的工具（供前端展示工具目录）。

        工具名与描述的唯一来源是 MCP Server 的注册信息，不在前端硬编码。
        """
        if self._mcp is None:
            return []
        from agents.mcp.util import MCPUtil
        from agents.run_context import RunContextWrapper

        ctx = RunContextWrapper(context=None)
        return await MCPUtil.get_function_tools(
            server=self._mcp,
            convert_schemas_to_strict=False,
            run_context=ctx,
            agent=self._agent,
        )

    async def list_tools(self, source: str | None = None) -> list[dict[str, Any]]:
        tools = await self._function_tools()
        return [
            {
                "name": tool.name,
                "description": tool.description or "",
            }
            for tool in tools if source is None or tool.name in SOURCE_TOOLS[source]
        ]

    async def run(self, question: str, source: str = "mes") -> AsyncIterator[AgentEvent]:
        """跑一轮并逐条产出事件。

        事件同时被 SSE 与 trace 消费 —— 这里是「一个事实来源，两处投递」的关键点。
        """
        if self._agent is None:
            raise RuntimeError("Agent 尚未启动，请先 await agent.start()")

        if source not in ("mes", "bat2024"):
            raise ValueError("未知数据源")
        buffer = EventBuffer()
        started = time.perf_counter()
        run_id = _new_run_id()
        in_flight: dict[str, ToolCallState] = {}
        tool_count = 0

        yield self._emit(
            buffer,
            "run_start",
            {"run_id": run_id, "model": self.config.model, "question": question, "source": source},
            started=started,
        )

        try:
            if source == "bat2024" and production_question(question):
                # 当前快照只有实例标签，没有产量事实。直接核实实体，避免模型误报数值。
                args = {"kind": "individual", "keyword": "", "source": source}
                call = {"call_id": run_id, "tool": "schema_search"}
                yield self._emit(buffer, "tool_call", {**call, "arguments": json.dumps(args)}, started=started)
                result_data = await self._mcp.call_tool("schema_search", args)
                data = result_data.structured_content
                if result_data.is_error or not data or "matches" not in data:
                    raise RuntimeError("bat2024 实例查询失败，请检查数据库与 MCP 服务")
                elapsed = int((time.perf_counter() - started) * 1000)
                yield self._emit(buffer, "tool_result", {
                    **call, "output": _stringify(data), "duration_ms": elapsed,
                }, started=started)
                yield self._emit(buffer, "run_end", {
                    "run_id": run_id, "status": "ok", "tool_calls": 1,
                    "answer": production_answer(question, data["matches"]), "duration_ms": elapsed,
                }, started=started)
                return

            allowed = SOURCE_TOOLS[source]
            tools = [t for t in await self._function_tools() if t.name in allowed]
            if not tools:
                raise RuntimeError("所选数据源无可用工具")
            scoped = self._agent.clone(
                mcp_servers=[], tools=tools,
                instructions=AGENT_INSTRUCTIONS + f"本轮指定数据源为 {source}。",
            )
            result = Runner.run_streamed(scoped, question)
            async for sdk_event in result.stream_events():
                if sdk_event.type == "run_item_stream_event":
                    for translated in self._translate_item(
                        sdk_event.item, buffer, in_flight, started
                    ):
                        if translated is not None and translated.type == "tool_call":
                            tool_count += 1
                        yield translated

            usage = getattr(result.context_wrapper, "usage", None)
            if usage is not None:
                yield self._emit(
                    buffer,
                    "usage",
                    {
                        "input_tokens": usage.input_tokens,
                        "output_tokens": usage.output_tokens,
                        "total_tokens": usage.total_tokens,
                    },
                    started=started,
                )

            # 模型调完工具后**可能不产出任何文字**（实测 DeepSeek 中转会出现这种轮次）：
            # SDK 的 final_output 就是空串，于是回答、落盘 trace 的 answer 全是空的，
            # 用户在界面上只看到一片空白。
            # 这里不编造结论（编造比空更坏），只如实说明发生了什么，并指路到工具返回。
            answer = str(result.final_output or "").strip()
            if not answer:
                answer = (
                    f"（本轮模型未产出文字结论；已调用 {tool_count} 次本体查询，"
                    "查询结果见上方工具返回。）"
                )

            yield self._emit(
                buffer,
                "run_end",
                {
                    "run_id": run_id,
                    "status": "ok",
                    "answer": answer,
                    "tool_calls": tool_count,
                    "duration_ms": int((time.perf_counter() - started) * 1000),
                },
                started=started,
            )
        except Exception as exc:  # noqa: BLE001 — 任何失败都要变成可见的 error 事件
            yield self._emit(
                buffer,
                "error",
                {
                    "run_id": run_id,
                    "message": f"{type(exc).__name__}: {exc}",
                    "duration_ms": int((time.perf_counter() - started) * 1000),
                },
                started=started,
            )

    def _translate_item(
        self,
        item: Any,
        buffer: EventBuffer,
        in_flight: dict[str, ToolCallState],
        started: float,
    ) -> list[AgentEvent]:
        """把一个 SDK RunItem 翻译成 0..2 条事件。"""
        out: list[AgentEvent] = []

        if item.type == "tool_call_item":
            raw = item.raw_item
            call_id = getattr(raw, "call_id", None) or ""
            name = getattr(raw, "name", "") or ""
            arguments = getattr(raw, "arguments", "") or ""
            in_flight[call_id] = ToolCallState(
                call_id=call_id, name=name, arguments=arguments
            )
            out.append(
                self._emit(
                    buffer,
                    "tool_call",
                    {"call_id": call_id, "tool": name, "arguments": arguments},
                    started=started,
                )
            )

        elif item.type == "tool_call_output_item":
            raw = item.raw_item
            call_id = raw.get("call_id") if isinstance(raw, dict) else None
            call_id = call_id or ""
            state = in_flight.pop(call_id, None)
            payload = _extract_text(item.output)
            out.append(
                self._emit(
                    buffer,
                    "tool_result",
                    {
                        "call_id": call_id,
                        "tool": state.name if state else "",
                        "output": _stringify(payload),
                        "duration_ms": (
                            int((time.perf_counter() - state.started_at) * 1000)
                            if state
                            else None
                        ),
                    },
                    started=started,
                )
            )

        elif item.type == "message_output_item":
            raw = item.raw_item
            content = getattr(raw, "content", None) or []
            for part in content:
                text = getattr(part, "text", None)
                if text:
                    out.append(
                        self._emit(
                            buffer, "message_delta", {"text": text}, started=started
                        )
                    )

        return out

    @staticmethod
    def _emit(
        buffer: EventBuffer,
        event_type: str,
        data: dict[str, Any],
        started: float | None = None,
    ) -> AgentEvent:
        at_ms = int((time.perf_counter() - started) * 1000) if started else 0
        event = AgentEvent(
            type=event_type,  # type: ignore[arg-type]
            seq=buffer.next_seq(),
            at_ms=at_ms,
            data=data,
        )
        buffer.append(event)
        return event


def _new_run_id() -> str:
    """用 SDK 官方生成器，避免自己造 id 规则。"""
    from agents.tracing.util import gen_trace_id

    return gen_trace_id()
