"""运行留痕：把一轮的事件序列写成 JSON 文件。

落盘时机与内容：
- **主来源**是 `AgentEvent` 序列（与 SSE 推送同一串事件，页面上看到的就是存下来的）；
- SDK 的 tracing span 作为**补充**细节，写进同一份 JSON 的 `spans` 字段。

两者不构成「两份互相矛盾的事实来源」：事件序列是主叙事（谁问了什么、调了哪些工具、
结果是什么），span 只补充事件里没有的结构化细节（模型调用、usage 分布）。

关于 `set_trace_processors`：SDK 默认会把 span 上报到 **OpenAI 托管后端**，
而我们用的是 DeepSeek key → 必然 401（实测）。因此这里用 SDK 官方的**替换**语义
`set_trace_processors([...])` 把默认 exporter 整体换掉：401 消失，本地 processor 照常回调。
注意**不能**用 `set_tracing_disabled(True)` —— 那会让所有 processor 都收不到回调（实测）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agents.tracing import TracingProcessor

from .events import AgentEvent


class LocalSpanProcessor(TracingProcessor):
    """把 SDK 的 span 收进内存，供落盘时作为补充细节。

    用 SDK 官方抽象基类实现，而不是在 SDK 内部打补丁或自造一套 span 采集。

    并发说明：本项目是**本地单用户**工具，一次只跑一轮。
    因此用「取用前先清空」的方式避免跨轮混入，而不是引入全局注册表。
    """

    def __init__(self) -> None:
        self._spans: list[dict[str, Any]] = []

    # ---- TracingProcessor 的 6 个抽象方法 ----
    def on_trace_start(self, trace: Any) -> None:
        return None

    def on_trace_end(self, trace: Any) -> None:
        return None

    def on_span_start(self, span: Any) -> None:
        return None

    def on_span_end(self, span: Any) -> None:
        try:
            exported = span.export()
        except Exception:  # noqa: BLE001 — span 导出失败不应影响 Agent 运行
            return
        if exported:
            self._spans.append(exported)

    def shutdown(self) -> None:
        self._spans.clear()

    def force_flush(self) -> None:
        return None

    # ---- 本项目用的取用接口 ----
    def drain(self) -> list[dict[str, Any]]:
        """取走并清空已收集的 span。"""
        spans, self._spans = self._spans, []
        return spans


class TraceWriter:
    """把一轮运行的事件写成 `traces/<run_id>.json`。

    目录按需创建；写入是「先写临时文件再改名」的原子替换，
    避免进程中断留下半截 JSON。
    """

    def __init__(self, traces_dir: Path) -> None:
        self.traces_dir = traces_dir

    def path_for(self, run_id: str) -> Path:
        return self.traces_dir / f"{run_id}.json"

    def write(
        self,
        run_id: str,
        events: list[AgentEvent],
        answer: str = "",
        spans: list[dict[str, Any]] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> Path:
        self.traces_dir.mkdir(parents=True, exist_ok=True)
        target = self.path_for(run_id)
        payload = {
            "run_id": run_id,
            "answer": answer,
            "events": [event.to_dict() for event in events],
            "spans": spans or [],
            **(extra or {}),
        }
        tmp = target.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        tmp.replace(target)
        return target

    def list_runs(self) -> list[dict[str, Any]]:
        """列出已保存的运行（按修改时间倒序 —— 最新在前）。

        只读目录项 + 读每个文件的顶层摘要字段；文件正文不整份载入。
        """
        if not self.traces_dir.is_dir():
            return []
        runs: list[dict[str, Any]] = []
        for path in self.traces_dir.glob("*.json"):
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, json.JSONDecodeError):
                continue
            events = data.get("events") or []
            tool_calls = [
                e for e in events if e.get("type") == "tool_call"
            ]
            runs.append(
                {
                    "run_id": data.get("run_id") or path.stem,
                    "answer": data.get("answer", ""),
                    "event_count": len(events),
                    "tool_call_count": len(tool_calls),
                    "tools": [e.get("data", {}).get("tool", "") for e in tool_calls],
                    "_mtime": path.stat().st_mtime,
                }
            )
        runs.sort(key=lambda item: item["_mtime"], reverse=True)
        for item in runs:
            item.pop("_mtime", None)
        return runs

    def read_run(self, run_id: str) -> dict[str, Any] | None:
        path = self.path_for(run_id)
        if not path.is_file():
            return None
        try:
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, json.JSONDecodeError):
            return None
