"""Agent 配置：密钥回退、模型、端点、路径。

密钥只从环境变量读，**绝不入库**。

关于回退链：**「变量存在」不等于「密钥有效」**。本机实测
`DEEPSEEK_API_KEY` 存在但已失效（401），有效的是 `AI_OPENAI_API_KEY`。
所以候选必须**逐个试认证**，由 `agent.py` 调 `models.list()` 验证，
谁先通过用谁 —— 只按"非空"挑会稳定挑中那个失效的。

DSN / SPARQL 端点**不在这里复述** —— `mes_ontology/store.py` 是唯一事实来源，
本模块只把 `os.environ` 原样传给 MCP 子进程，让 store.py 自己解析默认值。
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

# 密钥候选：按优先级排列，逐个试认证（见模块 docstring）。
API_KEY_VARS: tuple[str, ...] = (
    "AGENT_API_KEY",
    "AI_OPENAI_API_KEY",
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
)

DEFAULT_MODEL = "deepseek-flash"
DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
DEFAULT_MAX_TOKENS = 4096
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000

ROOT = Path(__file__).resolve().parent.parent


class ConfigError(RuntimeError):
    """配置不满足运行前提（缺密钥等）。启动时直接抛，不静默降级。"""


@dataclass(frozen=True)
class Config:
    """一次运行所需的全部配置。"""

    api_key: str
    model: str
    base_url: str
    max_tokens: int
    host: str
    port: int
    python_executable: str
    traces_dir: Path
    repo_root: Path


def api_key_candidates(env: dict[str, str] | None = None) -> list[tuple[str, str]]:
    """返回 (变量名, 值) 候选列表，按优先级排列，跳过空值。

    注意：这里**不判断有效性** —— 有效性由调用方用一次真实认证探测确认
    （「存在但已失效」是真实存在的坑，见模块 docstring）。
    """
    source = os.environ if env is None else env
    candidates: list[tuple[str, str]] = []
    for name in API_KEY_VARS:
        value = (source.get(name) or "").strip()
        if value:
            candidates.append((name, value))
    return candidates


def resolve_api_key(env: dict[str, str] | None = None) -> str:
    """取第一个**非空**候选。

    仅用于"必须先有个值"的场景（如测试脚本的前置检查）；
    真正的选键请走 `agent.py` 的认证探测。
    """
    candidates = api_key_candidates(env)
    if not candidates:
        raise ConfigError(_missing_key_message())
    return candidates[0][1]


def _missing_key_message() -> str:
    return (
        "未找到 DeepSeek API key。请设置以下环境变量之一后重试：\n"
        + "  " + "\n  ".join(API_KEY_VARS)
        + "\n\n例如（PowerShell）：\n"
        + "  $env:DEEPSEEK_API_KEY = 'sk-...'\n"
    )


def load(env: dict[str, str] | None = None) -> Config:
    """从环境变量装配配置。缺少硬性前提时抛 `ConfigError`。"""
    source = os.environ if env is None else env
    candidates = api_key_candidates(source)
    if not candidates:
        raise ConfigError(_missing_key_message())
    return Config(
        # 这里先放第一个候选；agent.py 会用认证探测换成真正可用的那个。
        api_key=candidates[0][1],
        model=(source.get("AGENT_MODEL") or DEFAULT_MODEL).strip(),
        base_url=(source.get("AGENT_BASE_URL") or DEFAULT_BASE_URL).strip(),
        max_tokens=int(source.get("AGENT_MAX_TOKENS") or DEFAULT_MAX_TOKENS),
        host=(source.get("AGENT_HOST") or DEFAULT_HOST).strip(),
        port=int(source.get("AGENT_PORT") or DEFAULT_PORT),
        python_executable=sys.executable,
        traces_dir=ROOT / "traces",
        repo_root=ROOT,
    )
