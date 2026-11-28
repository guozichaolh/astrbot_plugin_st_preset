"""SillyTavern Chat Completion 预设（OpenAI preset）解析器。

兼容酒馆导出的预设 JSON：prompts / prompt_order /
extensions.regex_scripts / 采样参数等。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

# 酒馆默认角色的 prompt_order character_id（UI 中全局顺序）
DEFAULT_CHARACTER_ID = 100001

MARKER_CHAT_HISTORY = "chatHistory"
MARKER_DIALOGUE_EXAMPLES = "dialogueExamples"
KNOWN_MARKERS = {
    "chatHistory",
    "dialogueExamples",
    "charDescription",
    "charPersonality",
    "scenario",
    "personaDescription",
    "worldInfoBefore",
    "worldInfoAfter",
}


@dataclass
class PromptEntry:
    identifier: str
    name: str = ""
    role: str = "system"
    content: str = ""
    enabled: bool = False
    marker: bool = False
    system_prompt: bool = False
    injection_position: int = 0  # 0=相对(按顺序) 1=绝对(按深度插入聊天)
    injection_depth: int = 4
    injection_order: int = 100
    forbid_overrides: bool = False

    @classmethod
    def from_dict(cls, d: dict) -> "PromptEntry":
        return cls(
            identifier=str(d.get("identifier", "")),
            name=str(d.get("name", "")),
            role=str(d.get("role") or "system"),
            content=d.get("content") or "",
            enabled=bool(d.get("enabled", False)),
            marker=bool(d.get("marker", False)),
            system_prompt=bool(d.get("system_prompt", False)),
            injection_position=int(d.get("injection_position", 0) or 0),
            injection_depth=int(d.get("injection_depth", 4) or 0),
            injection_order=int(d.get("injection_order", 100) or 0),
            forbid_overrides=bool(d.get("forbid_overrides", False)),
        )


@dataclass
class RegexScript:
    name: str = ""
    find: str = ""
    replace: str = ""
    placement: List[int] = field(default_factory=lambda: [1, 2])
    disabled: bool = False
    markdown_only: bool = False  # 仅影响前端渲染 -> 对提示词无效果
    prompt_only: bool = False    # 仅影响发给模型的提示词
    min_depth: Optional[int] = None
    max_depth: Optional[int] = None

    @classmethod
    def from_dict(cls, d: dict) -> "RegexScript":
        return cls(
            name=str(d.get("scriptName", "")),
            find=str(d.get("findRegex", "")),
            replace=str(d.get("replaceString", "")),
            placement=[int(p) for p in (d.get("placement") or [])],
            disabled=bool(d.get("disabled", False)),
            markdown_only=bool(d.get("markdownOnly", False)),
            prompt_only=bool(d.get("promptOnly", False)),
            min_depth=d.get("minDepth"),
            max_depth=d.get("maxDepth"),
        )

    @property
    def affects_prompt(self) -> bool:
        # 酒馆语义：promptOnly=True 时只改提示词；两者都为 False 时
        # 修改消息本体（提示词也随之变化）；仅 markdownOnly=True 时不改提示词。
        return self.prompt_only or not self.markdown_only


@dataclass
class STPreset:
    name: str
    prompts: Dict[str, PromptEntry]
    order: List[str]  # 按序排列的启用条目 identifier
    sampling: Dict[str, float] = field(default_factory=dict)
    regex_scripts: List[RegexScript] = field(default_factory=list)
    regex_failed: List[str] = field(default_factory=list)
    personality_format: str = "{{personality}}"
    scenario_format: str = "{{scenario}}"
    wi_format: str = "{0}"
    impersonation_prompt: str = ""
    continue_nudge_prompt: str = ""
    new_chat_prompt: str = ""
    group_nudge_prompt: str = ""
    squash_system_messages: bool = False
    names_behavior: int = 0
    wrap_in_quotes: bool = False

    # ------------------------------------------------------------------
    @classmethod
    def from_dict(cls, d: dict, name: str = "preset") -> "STPreset":
        prompts: Dict[str, PromptEntry] = {}
        for p in d.get("prompts", []):
            entry = PromptEntry.from_dict(p)
            if entry.identifier:
                prompts[entry.identifier] = entry

        order: List[str] = []
        order_entries = d.get("prompt_order") or []
        chosen = None
        for cid in (DEFAULT_CHARACTER_ID, 100000):
            for po in order_entries:
                if int(po.get("character_id", -1)) == cid:
                    chosen = po
                    break
            if chosen is not None:
                break
        if chosen is None and order_entries:
            chosen = order_entries[-1]
        if chosen:
            for item in chosen.get("order", []):
                ident = item.get("identifier")
                if not ident:
                    continue
                enabled = bool(item.get("enabled", False))
                if enabled and ident in prompts:
                    order.append(ident)
        if not order:
            # 极少数预设没有 prompt_order：退化为文件顺序中 enabled 的条目
            order = [
                p.identifier for p in prompts.values()
                if p.enabled or p.marker
            ]

        sampling_keys = [
            "temperature", "frequency_penalty", "presence_penalty",
            "top_p", "top_k", "top_a", "min_p", "repetition_penalty",
            "openai_max_tokens", "openai_max_context", "seed",
            "reasoning_effort", "verbosity",
        ]
        sampling = {}
        for k in sampling_keys:
            if k in d and isinstance(d[k], (int, float)):
                sampling[k] = d[k]

        regex_scripts = [
            RegexScript.from_dict(s)
            for s in (d.get("extensions", {}) or {}).get("regex_scripts", [])
        ]
        # 延迟导入避免循环依赖；统计「适用但无法编译」的正则供诊断
        from .regexes import diagnose
        regex_failed = diagnose(regex_scripts)

        return cls(
            name=name,
            prompts=prompts,
            order=order,
            sampling=sampling,
            regex_scripts=regex_scripts,
            regex_failed=regex_failed,
            personality_format=d.get("personality_format", "{{personality}}"),
            scenario_format=d.get("scenario_format", "{{scenario}}"),
            wi_format=d.get("wi_format", "{0}"),
            impersonation_prompt=d.get("impersonation_prompt", ""),
            continue_nudge_prompt=d.get("continue_nudge_prompt", ""),
            new_chat_prompt=d.get("new_chat_prompt", ""),
            group_nudge_prompt=d.get("group_nudge_prompt", ""),
            squash_system_messages=bool(d.get("squash_system_messages", False)),
            names_behavior=int(d.get("names_behavior", 0) or 0),
            wrap_in_quotes=bool(d.get("wrap_in_quotes", False)),
        )

    @classmethod
    def load(cls, path: str, name: Optional[str] = None) -> "STPreset":
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return cls.from_dict(d, name=name or path.rsplit("/", 1)[-1].rsplit("\\", 1)[-1])

    # ------------------------------------------------------------------
    def summary(self) -> str:
        enabled = [self.prompts[i].name or i for i in self.order]
        lines = [
            f"预设: {self.name}",
            f"条目({len(enabled)}/{len(self.prompts)}): " + "、".join(enabled[:12]) + ("..." if len(enabled) > 12 else ""),
            f"采样参数: " + ", ".join(f"{k}={v}" for k, v in self.sampling.items()),
            f"正则脚本: {len(self.regex_scripts)} 条",
        ]
        return "\n".join(lines)
