"""钩子入口守卫：静默请求识别与工具冲突检测（纯函数，可单测）。

设计目标（防冲突硬约束）：
- 后台静默请求（记忆总结、JSON 结构化提取等）不注入角色扮演外壳；
- 外部工具（MCP/搜索/画图等）零侵入：本插件不挂载合成函数时，永远放行。
"""

from __future__ import annotations

import re
from typing import Iterable, Optional

# 结构化提取任务的常见标记（出现在提示词开头附近即视为后台任务）
_STRUCTURED_MARKERS = (
    "输出必须是JSON",
    "以JSON格式输出",
    "JSON schema",
    "json schema",
    "extract the following fields",
    "summarize the conversation",
    "总结对话",
    "总结以上内容",
)


def looks_like_silent_task(prompt: str, system_prompt: str = "") -> bool:
    """启发式识别结构化提取/总结类后台请求。"""
    head = (prompt or "")[:600] + "\n" + (system_prompt or "")[:600]
    return any(marker in head for marker in _STRUCTURED_MARKERS)


def should_bypass(
    *,
    conversation_present: bool,
    prompt: str = "",
    system_prompt: str = "",
    skip_background: bool = True,
) -> bool:
    """返回 True 表示本插件应直接放行，不做任何注入。"""
    if skip_background and not conversation_present:
        # 无会话绑定的请求 = 插件后台发起（记忆/总结/日程等）
        return True
    if skip_background and looks_like_silent_task(prompt, system_prompt):
        return True
    return False


def tools_conflict_policy(
    existing_tool_names: Optional[Iterable[str]],
    synthetic_tool_names: Iterable[str] = (),
) -> str:
    """合成函数防截断功能（可选模块）的工具冲突策略。

    - "passthrough": 检测到外部工具挂载 -> 本插件合成函数不注入，
      保持 tool_choice 原样（默认 auto）；
    - "ok": 无冲突，可注入。
    响应解包阶段只消费名称完全匹配本插件合成函数的 tool_call，
    其他插件的 tool_call 一律原样放行。
    """
    existing = set(existing_tool_names or ())
    if existing & set(synthetic_tool_names):
        return "passthrough"
    if existing:
        return "passthrough"
    return "ok"
