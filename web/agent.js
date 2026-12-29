/* MES 本体 Agent 控制台前端。
 *
 * SSE 客户端用 vendor 的 @coderminer/fetch-event-source（MIT，微软官方库的维护分支）：
 * 它原生支持 POST + body + SSE 帧解析 + 断线重连，所以这里不手写任何帧切分或重连逻辑。
 * 注意浏览器原生 EventSource 只能 GET —— 那与「POST /api/chat」不可兼得。
 */

import { fetchEventSource } from "./vendor/fetch-event-source/fetch-event-source.js";
import { marked } from "./vendor/marked/marked.js";

const chatEl = document.getElementById("chat");
const sourceEl = document.getElementById("source");
const formEl = document.getElementById("ask-form");
const inputEl = document.getElementById("question");
const sendEl = document.getElementById("send");
const stateEl = document.getElementById("run-state");
const toolCountEl = document.getElementById("tool-count");
const elapsedEl = document.getElementById("elapsed");
const tokensEl = document.getElementById("tokens");
const timelineEl = document.getElementById("timeline");
const modelLabelEl = document.getElementById("model-label");

/** 本轮的状态。刻意用**结构化字段**而不是一堆布尔标志位。 */
const state = {
  running: false,
  toolCalls: 0,
  startedAt: 0,
  elapsedTimer: null,
  /** call_id -> 时间线条目元素，用于把 tool_call 与 tool_result 配对 */
  entries: new Map(),
  /** 当前轮的对话区元素 */
  answerEl: null,
  reasoningEl: null,
  text: "",
  renderPending: false,
};

function setRunState(label, kind) {
  stateEl.textContent = label;
  stateEl.className = "v" + (kind ? " " + kind : "");
}

/** 耗时显示的 UI 时钟。
 *  注意：它**不用于判断任务是否完成** —— 完成与否由 SSE 的 `run_end` 事件决定，
 *  这个定时器只是把已过去的毫秒数显示出来，run_end 到达时立即停掉。
 */
function startElapsedTimer() {
  stopElapsedTimer();
  state.elapsedTimer = setInterval(() => {
    elapsedEl.textContent = Math.round(performance.now() - state.startedAt) + " ms";
  }, 100);
}

function stopElapsedTimer() {
  if (state.elapsedTimer !== null) {
    clearInterval(state.elapsedTimer);
    state.elapsedTimer = null;
  }
}

function appendMessage(role, cls) {
  const wrap = document.createElement("div");
  wrap.className = "msg " + (cls || role);
  const roleEl = document.createElement("div");
  roleEl.className = "role";
  roleEl.textContent = role === "user" ? "你" : "Agent";
  const bodyEl = document.createElement("div");
  bodyEl.className = "body";
  wrap.appendChild(roleEl);
  wrap.appendChild(bodyEl);
  chatEl.appendChild(wrap);
  chatEl.scrollTop = chatEl.scrollHeight;
  return { wrap, bodyEl };
}

/** 把 markdown 渲染成 HTML 并消毒。

 * 回答里大量是数据表格，原始 markdown 管道符直接显示很难读。
 * 用 marked 渲染 + DOMPurify 消毒（回答内容来自模型与本体数据，
 * 本体值理论上可含 HTML，消毒是必要的）。
 */
function renderMarkdown(text) {
  const html = marked.parse(text || "");
  return DOMPurify.sanitize(html);
}

/** 流式渲染：增量到达时按帧重绘，避免每个 delta 都重排一次。 */
function scheduleRender() {
  if (state.renderPending) return;
  state.renderPending = true;
  requestAnimationFrame(() => {
    state.renderPending = false;
    if (state.answerEl) {
      state.answerEl.innerHTML = renderMarkdown(state.text);
      chatEl.scrollTop = chatEl.scrollHeight;
    }
  });
}

function addReasoning(text) {
  if (!state.reasoningEl) {
    const el = document.createElement("div");
    el.className = "reasoning";
    state.answerEl.parentNode.insertBefore(el, state.answerEl);
    state.reasoningEl = el;
  }
  state.reasoningEl.textContent += text;
  chatEl.scrollTop = chatEl.scrollHeight;
}

function addTimelineEntry(callId, tool) {
  const item = document.createElement("div");
  item.className = "tl-item";

  const head = document.createElement("div");
  head.className = "tl-head";
  const dot = document.createElement("span");
  dot.className = "tl-dot pending";
  const name = document.createElement("span");
  name.className = "tl-tool";
  name.textContent = tool || "(工具)";
  const time = document.createElement("span");
  time.className = "tl-time";
  time.textContent = "调用中…";
  head.appendChild(dot);
  head.appendChild(name);
  head.appendChild(time);
  head.addEventListener("click", () => item.classList.toggle("open"));

  const body = document.createElement("div");
  body.className = "tl-body";
  const argLabel = document.createElement("div");
  argLabel.className = "tl-label";
  argLabel.textContent = "入参";
  const argPre = document.createElement("pre");
  argPre.className = "io";
  const outLabel = document.createElement("div");
  outLabel.className = "tl-label";
  outLabel.textContent = "出参";
  const outPre = document.createElement("pre");
  outPre.className = "io";
  body.appendChild(argLabel);
  body.appendChild(argPre);
  body.appendChild(outLabel);
  body.appendChild(outPre);

  item.appendChild(head);
  item.appendChild(body);
  timelineEl.appendChild(item);

  const entry = { item, dot, time, argPre, outPre };
  state.entries.set(callId, entry);
  return entry;
}

function prettyJson(text) {
  if (!text) return "";
  try {
    return JSON.stringify(JSON.parse(text), null, 2);
  } catch {
    return text;
  }
}

/** 按事件类型分派 —— 不维护布尔状态树，状态由事件本身决定。 */
function handleEvent(evt) {
  const payload = JSON.parse(evt.data);
  const type = payload.type;
  const data = payload.data || {};

  switch (type) {
    case "run_start":
      state.toolCalls = 0;
      state.entries.clear();
      timelineEl.innerHTML = "";
      toolCountEl.textContent = "0";
      tokensEl.textContent = "—";
      state.startedAt = performance.now();
      startElapsedTimer();
      const badge = document.createElement("small");
      badge.textContent = "本轮数据源 · " + (data.source === "bat2024" ? "bat2024" : "MES 演示");
      timelineEl.appendChild(badge);
      setRunState("运行中", "running");
      break;

    case "reasoning":
      addReasoning(data.text || "");
      break;

    case "message_delta":
      state.text += data.text || "";
      scheduleRender();
      break;

    case "tool_call":
      state.toolCalls += 1;
      toolCountEl.textContent = String(state.toolCalls);
      setRunState("调用工具", "running");
      {
        const entry = addTimelineEntry(data.call_id, data.tool);
        entry.argPre.textContent = prettyJson(data.arguments);
      }
      break;

    case "tool_result": {
      const entry = state.entries.get(data.call_id);
      if (entry) {
        entry.dot.className = "tl-dot";
        entry.time.textContent =
          data.duration_ms !== null && data.duration_ms !== undefined
            ? data.duration_ms + " ms"
            : "完成";
        entry.outPre.textContent = data.output || "";
      }
      setRunState("生成中", "running");
      break;
    }

    case "usage":
      tokensEl.textContent = String(data.total_tokens ?? "—");
      break;

    case "run_end":
      stopElapsedTimer();
      elapsedEl.textContent = (data.duration_ms ?? 0) + " ms";
      // 最终答案以 run_end 为准（比逐帧拼接更完整）；为空则保留已拼接内容。
      if (data.answer) {
        state.text = data.answer;
        scheduleRender();
      }
      setRunState("已完成");
      break;

    case "error":
      stopElapsedTimer();
      setRunState("出错", "error");
      {
        const { bodyEl } = appendMessage("Agent", "error");
        bodyEl.textContent = data.message || "未知错误";
      }
      break;

    default:
      break;
  }
}

formEl.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const question = inputEl.value.trim();
  if (!question || state.running) return;

  inputEl.value = "";
  appendMessage("user", "user").bodyEl.textContent = question;
  const { bodyEl } = appendMessage("Agent", "");
  state.answerEl = bodyEl;
  state.reasoningEl = null;
  state.text = "";

  state.running = true;
  sourceEl.disabled = true;
  sendEl.disabled = true;

  try {
    await fetchEventSource("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question, source: sourceEl.value }),
      onmessage: (evt) => {
        if (evt.data) handleEvent(evt);
      },
      onerror: (err) => {
        throw err;
      },
    });
  } catch (err) {
    stopElapsedTimer();
    setRunState("出错", "error");
    const { bodyEl: errBody } = appendMessage("Agent", "error");
    errBody.textContent = "请求失败：" + (err && err.message ? err.message : String(err));
  } finally {
    state.running = false;
    sourceEl.disabled = false;
    sendEl.disabled = false;
    inputEl.focus();
  }
});

inputEl.addEventListener("keydown", (ev) => {
  if (ev.key === "Enter" && !ev.shiftKey) {
    ev.preventDefault();
    formEl.requestSubmit();
  }
});

/* 顶部展示当前模型与工具目录（工具名来自 MCP，不在前端硬编码）。 */
async function loadMeta(source) {
  try {
    const health = await (await fetch("/api/health")).json();
    modelLabelEl.textContent = health.model || "";
    const tools = await (await fetch("/api/tools?source=" + source)).json();
    if (state.running || sourceEl.value !== source || timelineEl.childElementCount) return;
    const names = (tools.tools || []).map((t) => t.name);
    const list = document.createElement("ul");
    list.className = "tool-list";
    for (const name of names) {
      const li = document.createElement("li");
      li.textContent = name;
      list.appendChild(li);
    }
    const label = document.createElement("div");
    label.className = "tl-label";
    label.textContent = "可用工具（" + names.length + "）";
    timelineEl.appendChild(label);
    timelineEl.appendChild(list);
  } catch {
    /* 元信息加载失败不影响主流程 */
  }
}

// 两套对话分别保留在当前页面，提交请求只发送本轮问题。
const chats = new Map();
let activeSource;
function switchSource() {
  const chat = document.getElementById("chat");
  if (activeSource) chats.set(activeSource, [...chat.childNodes]);
  activeSource = sourceEl.value;
  const hint = document.createElement("p");
  hint.className = "hint";
  hint.textContent = activeSource === "bat2024"
    ? "仅查询 bat2024 的结构与实例，未接入生产流水。试问「武汉1工厂有哪些车间？」"
    : "仅查询 MES 演示数据。试问「厂里有哪些设备？」";
  chat.replaceChildren(...(chats.get(activeSource) || [hint]));
  timelineEl.replaceChildren();
  toolCountEl.textContent = "0";
  tokensEl.textContent = elapsedEl.textContent = "—";
  setRunState("空闲");
  loadMeta(activeSource);
}
sourceEl.addEventListener("change", switchSource);
switchSource();
inputEl.focus();
