"""酒馆预设 -> 提示词组装器。

忠实复刻 SillyTavern Chat Completion 预设的请求拼装逻辑：

1. 按 prompt_order 顺序遍历启用的条目；
2. 相对条目(injection_position=0)按原位置渲染为消息（宏处理后为空则丢弃，
   与酒馆一致——setvar 条目由此"隐形"）；
3. 绝对条目(injection_position=1)按 depth 从聊天末尾倒数插入历史；
4. chatHistory 标记处展开 [旧历史 -> 正则脚本 -> 深度注入 -> 新输入]；
5. 其他标记展开为角色卡/用户人设/世界书等；
6. 相邻同角色消息合并（酒馆发送时同样合并）；
7. 输出映射到 AstrBot ProviderRequest（v4 原生 runner 的消息序为
   [system(req.system_prompt), *req.contexts, user(req.prompt)]）：
   - system_prompt  = chatHistory 之前的全部内容（酒馆对 Gemini 亦如此处理）
   - contexts       = 历史 + 深度注入 + 历史之后的非 user 消息
   - prompt         = 新输入 + 历史之后的 user 消息（酒馆合并连续 user 消息）

v4 注意：钩子中对 req.contexts 的修改会被核心持久化为会话历史，因此
正则脚本采用"已处理内容哈希"守卫保证幂等（避免如 <interactive_input>
包裹类脚本在下一轮重复包裹）。
"""

from __future__ import annotations

import hashlib
import random
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set

from .macros import MacroEngine, finalize
from .preset import STPreset, MARKER_CHAT_HISTORY
from .regexes import PromptRegexEngine

CATGOD_MARKUP_RE = re.compile(r"<<<\|[^>]*>>>")


def msg_hash(role: str, content: str) -> str:
    return hashlib.sha1(f"{role}\x00{content}".encode("utf-8")).hexdigest()[:16]


@dataclass
class RoleplayContext:
    """本次请求可用的角色扮演数据。"""

    char_name: str = "Assistant"
    user_name: str = "User"
    char_description: str = ""
    char_personality: str = ""
    scenario: str = ""
    mes_example: str = ""
    persona_description: str = ""
    world_info_before: str = ""
    world_info_after: str = ""
    history: List[Dict[str, str]] = field(default_factory=list)  # [{"role","content"}]
    new_input: str = ""
    pick_salt: str = ""


@dataclass
class BuildOptions:
    strip_catgod_markup: bool = True
    existing_prompt_mode: str = "char_desc"  # char_desc | head | tail | persona_marker | off
    post_history_position: str = "context_last"  # context_last | in_prompt
    squash_system_messages: Optional[bool] = None  # None -> 用预设值
    assistant_prefill: str = ""


@dataclass
class BuildResult:
    system_prompt: str = ""
    contexts: List[Dict[str, str]] = field(default_factory=list)
    user_prompt: str = ""
    messages_debug: List[Dict[str, str]] = field(default_factory=list)
    dropped_entries: List[str] = field(default_factory=list)
    history_len: int = 0
    used_entries: int = 0
    injected_depth: int = 0
    pre_persona_len: int = 0    # charDescription 锚点之前的长度（调试）
    post_persona_len: int = 0   # 锚点 -> chatHistory 之间的长度（调试）
    post_history_len: int = 0   # chatHistory 之后的长度（调试）


class PromptBuilder:
    def __init__(self, preset: STPreset):
        self.preset = preset
        self.regex_engine = PromptRegexEngine(preset.regex_scripts)

    # ------------------------------------------------------------------
    def build(
        self,
        ctx: RoleplayContext,
        options: BuildOptions | None = None,
        existing_system_prompt: str = "",
        processed_hashes: Optional[Set[str]] = None,
    ) -> BuildResult:
        options = options or BuildOptions()
        processed = processed_hashes if processed_hashes is not None else set()
        engine = MacroEngine(
            char_name=ctx.char_name,
            user_name=ctx.user_name,
            persona=ctx.persona_description,
            last_user_message=self._last_of(ctx.history, "user"),
            last_char_message=self._last_of(ctx.history, "assistant"),
            rng=random.Random(),
        )
        engine.pick_salt = ctx.pick_salt or self.preset.name

        def render(text: str) -> str:
            out = finalize(engine.render(text))
            if options.strip_catgod_markup:
                out = CATGOD_MARKUP_RE.sub("", out)
            return out

        existing = (existing_system_prompt or "").strip()
        mode = options.existing_prompt_mode
        use_existing = bool(existing) and mode in ("char_desc", "head", "tail", "persona_marker")
        persona_marker_filled = False

        pre: List[Dict[str, str]] = []       # chatHistory 之前
        post: List[Dict[str, str]] = []      # chatHistory 之后
        abs_injections: List[Dict] = []      # 绝对位置注入
        history_seen = False
        used = 0
        dropped: List[str] = []
        char_desc_anchor: Optional[int] = None  # charDescription 标记在 pre 中的插入点

        if mode == "head" and use_existing:
            pre.append({"role": "system", "content": existing})

        for ident in self.preset.order:
            entry = self.preset.prompts.get(ident)
            if entry is None:
                continue

            # ---- 标记条目 ----
            if entry.marker:
                if ident == MARKER_CHAT_HISTORY:
                    history_seen = True
                    used += 1
                    continue
                if ident == "charDescription" and char_desc_anchor is None:
                    char_desc_anchor = len(pre)
                content = self._marker_content(
                    ident, ctx, existing if mode == "persona_marker" else ""
                )
                content = render(content) if content else ""
                if ident == "personaDescription" and content.strip():
                    persona_marker_filled = True
                if content.strip():
                    (pre if not history_seen else post).append(
                        {"role": entry.role, "content": content}
                    )
                    used += 1
                else:
                    dropped.append(entry.name or ident)
                continue

            # ---- 绝对位置注入 ----
            if entry.injection_position == 1:
                content = render(entry.content)
                abs_injections.append({
                    "role": entry.role,
                    "content": content,
                    "depth": entry.injection_depth,
                    "order": entry.injection_order,
                    "seq": len(abs_injections),
                })
                used += 1
                continue

            # ---- 相对条目 ----
            content = render(entry.content)
            if not content.strip():
                dropped.append(entry.name or ident)
                continue
            bucket = pre if not history_seen else post
            bucket.append({"role": entry.role, "content": content})
            used += 1

        # 人格融合：char_desc 模式把原生 system_prompt 放在 charDescription
        # 标记的位置（pre_persona 与 post_persona 之间），复刻酒馆结构；
        # 预设没有该标记时退化为 head。persona_marker 模式标记未填充亦退化 head。
        if use_existing and mode == "char_desc":
            idx = char_desc_anchor if char_desc_anchor is not None else 0
            pre.insert(idx, {"role": "system", "content": existing})
        if use_existing and mode == "persona_marker" and not persona_marker_filled:
            pre.insert(0, {"role": "system", "content": existing})

        # ---- 组装历史区 ----
        history_seq, input_index = self._build_history(
            ctx, abs_injections, processed, options
        )

        # ---- 合并（调试视图）----
        messages_debug = pre + history_seq + post

        # ---- 映射到 ProviderRequest ----
        system_prompt = "\n\n".join(m["content"] for m in pre if m["content"].strip())
        if mode == "tail" and use_existing:
            system_prompt = (system_prompt + "\n\n" + existing).strip()

        contexts: List[Dict[str, str]] = []
        prompt_parts: List[str] = []
        for i, m in enumerate(history_seq):
            if i == input_index:
                continue
            contexts.append({"role": m["role"], "content": m["content"]})
        for m in post:
            in_prompt = (
                options.post_history_position == "in_prompt"
                and m["role"] in ("system", "user")
            )
            if in_prompt:
                prompt_parts.append(m["content"])
            else:
                contexts.append({"role": m["role"], "content": m["content"]})
        if input_index >= 0 and input_index < len(history_seq):
            prompt_parts.insert(0, history_seq[input_index]["content"])

        # 新输入后面的历史区消息映射完再补上 prefill
        prefill = (options.assistant_prefill or "").strip()
        if prefill:
            contexts.append({"role": "assistant", "content": prefill})

        # 合并相邻同角色（酒馆行为）
        contexts = self._merge_consecutive(contexts, options)

        return BuildResult(
            system_prompt=system_prompt,
            contexts=contexts,
            user_prompt="\n\n".join(p.strip() for p in prompt_parts if p.strip()),
            messages_debug=messages_debug,
            dropped_entries=dropped,
            history_len=len(history_seq),
            used_entries=used,
            injected_depth=len(abs_injections),
            pre_persona_len=sum(len(m["content"]) for m in pre[:char_desc_anchor or 0]),
            post_persona_len=sum(len(m["content"]) for m in pre[char_desc_anchor or 0:]),
            post_history_len=sum(len(m["content"]) for m in post),
        )

    # ------------------------------------------------------------------
    def _marker_content(self, ident: str, ctx: RoleplayContext,
                        persona_fallback: str) -> str:
        if ident == "charDescription":
            return ctx.char_description
        if ident == "charPersonality":
            if not ctx.char_personality:
                return ""
            return self.preset.personality_format.replace(
                "{{personality}}", ctx.char_personality)
        if ident == "scenario":
            if not ctx.scenario:
                return ""
            return self.preset.scenario_format.replace("{{scenario}}", ctx.scenario)
        if ident == "personaDescription":
            return ctx.persona_description or persona_fallback
        if ident == "dialogueExamples":
            return ctx.mes_example
        if ident == "worldInfoBefore":
            return self.preset.wi_format.replace("{0}", ctx.world_info_before) if ctx.world_info_before else ""
        if ident == "worldInfoAfter":
            return self.preset.wi_format.replace("{0}", ctx.world_info_after) if ctx.world_info_after else ""
        return ""

    # ------------------------------------------------------------------
    def _build_history(
        self,
        ctx: RoleplayContext,
        abs_injections: List[Dict],
        processed: Set[str],
        options: BuildOptions,
    ) -> tuple[List[Dict[str, str]], int]:
        """返回 (含注入与正则处理的历史序列, 新输入所在下标, 无输入时为 -1)。"""
        seq: List[Dict[str, str]] = []
        for m in ctx.history:
            role = m.get("role") or "user"
            content = m.get("content") or ""
            if not isinstance(content, str):
                content = self._content_to_text(content)
            seq.append({"role": role, "content": content})
        input_index = -1
        if ctx.new_input:
            seq.append({"role": "user", "content": ctx.new_input})
            input_index = len(seq) - 1
        if not seq:
            return seq, -1

        # 1) 深度注入：depth 从末尾倒数（新输入算最后一条）
        ordered = sorted(abs_injections, key=lambda a: (a["depth"], a["order"], a["seq"]))
        base_len = len(seq)
        for inj in ordered:
            depth = max(0, inj["depth"])
            idx = max(0, base_len - depth)
            seq.insert(idx, {"role": inj["role"], "content": inj["content"]})
            if input_index >= idx:
                input_index += 1

        # 2) 正则脚本（哈希守卫保证幂等；新输入总是应用并登记）
        for i, m in enumerate(seq):
            role = m["role"]
            if role not in ("user", "assistant") or not m["content"]:
                continue
            h = msg_hash(role, m["content"])
            if i != input_index and h in processed:
                continue
            depth = len(seq) - 1 - i
            m["content"] = self.regex_engine.apply(m["content"], role, depth)
            processed.add(msg_hash(role, m["content"]))

        return seq, input_index

    # ------------------------------------------------------------------
    @staticmethod
    def _content_to_text(content) -> str:
        """把 OpenAI 多模态 content 列表压成纯文本（图片等占位）。"""
        if isinstance(content, str):
            return content
        parts: List[str] = []
        if isinstance(content, list):
            for p in content:
                if not isinstance(p, dict):
                    parts.append(str(p))
                    continue
                t = p.get("type")
                if t == "text":
                    parts.append(str(p.get("text") or ""))
                elif t == "image_url":
                    parts.append("[图片]")
                elif t == "audio_url":
                    parts.append("[语音]")
                elif t == "think":
                    think = str(p.get("think") or "")
                    if think:
                        parts.append(f"<think>{think}</think>")
                else:
                    parts.append("")
        return "\n".join(x for x in parts if x)

    # ------------------------------------------------------------------
    def _merge_consecutive(self, messages: List[Dict[str, str]],
                           options: BuildOptions) -> List[Dict[str, str]]:
        merged: List[Dict[str, str]] = []
        for m in messages:
            role, content = m["role"], m["content"]
            if merged and merged[-1]["role"] == role:
                merged[-1]["content"] = (
                    merged[-1]["content"].rstrip() + "\n\n" + content.lstrip()
                )
            else:
                merged.append({"role": role, "content": content})
        squash = options.squash_system_messages
        if squash is None:
            squash = self.preset.squash_system_messages
        if squash:
            systems = [m for m in merged if m["role"] == "system"]
            if len(systems) > 1:
                joined = "\n\n".join(m["content"] for m in systems)
                out: List[Dict[str, str]] = []
                inserted = False
                for m in merged:
                    if m["role"] == "system":
                        if not inserted:
                            out.append({"role": "system", "content": joined})
                            inserted = True
                    else:
                        out.append(m)
                merged = out
        return merged

    # ------------------------------------------------------------------
    @staticmethod
    def _last_of(history: List[Dict[str, str]], role: str) -> str:
        for m in reversed(history):
            if m.get("role") == role:
                c = m.get("content")
                return c if isinstance(c, str) else PromptBuilder._content_to_text(c)
        return ""
