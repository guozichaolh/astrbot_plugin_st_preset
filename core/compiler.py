"""预设编译层门面（core/compiler.py）。

按 Spec 分层口径暴露统一入口：
- 两遍宏求值 + 排序解析 + 三段锚点切片，全部由本包子模块实现：
  - preset.py   预设 JSON 解析（prompt_order / prompts / regex_scripts / 采样参数）
  - macros.py   宏引擎（最内层优先迭代求值，支持嵌套 setvar/getvar）
  - builder.py  三段切片 / 深度注入 / 消息映射 / 哈希幂等守卫
  - regexes.py  预设自带正则脚本（promptOnly 语义，JS->Python 转换）
- compile_preset() 提供"JSON 文本 -> 编译后的三段结构"一步式接口。
"""

from __future__ import annotations

import json
from typing import Optional, Set

from .builder import (
    BuildOptions,
    BuildResult,
    PromptBuilder,
    RoleplayContext,
    msg_hash,
)
from .macros import MacroEngine
from .preset import DEFAULT_CHARACTER_ID, STPreset
from .regexes import PromptRegexEngine, USING_REGEX_MODULE

__all__ = [
    "compile_preset",
    "CompileOutput",
    "BuildOptions",
    "BuildResult",
    "PromptBuilder",
    "RoleplayContext",
    "MacroEngine",
    "STPreset",
    "PromptRegexEngine",
    "USING_REGEX_MODULE",
    "DEFAULT_CHARACTER_ID",
    "msg_hash",
]


class CompileOutput(BuildResult):
    """编译产物（三段语义视图）。

    - pre_persona   : charDescription 之前的破限骨架（并入 system_prompt 头部）
    - post_persona  : charDescription 之后、chatHistory 之前的衔接与规则
    - post_history  : chatHistory 之后的后置强化与思维链引导（注入请求末尾）
    长度统计见 pre_persona_len / post_persona_len / post_history_len。
    """


def compile_preset(
    preset: STPreset,
    ctx: RoleplayContext,
    options: Optional[BuildOptions] = None,
    existing_system_prompt: str = "",
    processed_hashes: Optional[Set[str]] = None,
) -> CompileOutput:
    """编译预设并按锚点切片，产出可直接装配进 ProviderRequest 的结果。

    非破坏性约定：ctx.history 中的原始 dict 不会被修改；
    existing_system_prompt（AstrBot 原生人格）按 charDescription 锚点融合。
    """
    builder = PromptBuilder(preset)
    result = builder.build(
        ctx,
        options,
        existing_system_prompt=existing_system_prompt,
        processed_hashes=processed_hashes,
    )
    out = CompileOutput(
        system_prompt=result.system_prompt,
        contexts=result.contexts,
        user_prompt=result.user_prompt,
        messages_debug=result.messages_debug,
        dropped_entries=result.dropped_entries,
        history_len=result.history_len,
        used_entries=result.used_entries,
        injected_depth=result.injected_depth,
        pre_persona_len=result.pre_persona_len,
        post_persona_len=result.post_persona_len,
        post_history_len=result.post_history_len,
    )
    return out


def parse_preset_json(raw: str, name: str) -> STPreset:
    """解析预设 JSON 文本；只读取数据字段，忽略并绝不执行任何脚本。"""
    return STPreset.from_dict(json.loads(raw), name=name)
