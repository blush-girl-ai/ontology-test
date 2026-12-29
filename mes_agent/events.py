"""运行事件模型：把 SDK 的 `stream_events()` 翻译成前端与 trace 都用的统一事件。

事件是**唯一事实来源**：SSE 推送与 JSON 落盘消费的是同一串事件，
因此「页面上看到的」与「trace 里存的」天然一致。

事件类型（前端按 `type` 分派，不维护布尔状态树）：
    run_start / reasoning / message_delta / tool_call / tool_result / usage / run_end / error
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

EventType = Literal[
    "run_start",
    "reasoning",
    "message_delta",
    "tool_call",
    "tool_result",
    "usage",
    "run_end",
    "error",
]


@dataclass
class AgentEvent:
    """一条运行事件。

    `seq` 是本轮内的单调序号，前端据此保证渲染顺序；
    `at` 是毫秒时间戳（相对本轮开始的偏移），用于耗时展示。
    """

    type: EventType
    seq: int
    at_ms: int
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)


class EventBuffer:
    """本轮事件的顺序缓冲。

    同时服务两个消费者：SSE 推送与 trace 落盘。刻意**不做**无界保留——
    落盘后由 `drain()` 取走，内存里不留全集。
    """

    def __init__(self) -> None:
        self._events: list[AgentEvent] = []
        self._seq = 0

    def next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def append(self, event: AgentEvent) -> None:
        self._events.append(event)

    def __len__(self) -> int:
        return len(self._events)

    def __iter__(self):
        return iter(self._events)

    def drain(self) -> list[AgentEvent]:
        """取走并清空当前缓冲。"""
        events, self._events = self._events, []
        return events
