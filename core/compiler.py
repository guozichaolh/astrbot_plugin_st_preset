"""SillyTavern (.json) preset compiler with two-pass macro engine and 3-segment slicing.

Security note:
    This compiler strictly reads only ``prompts``, ``prompt_order``, the prompt-safe
    subset of ``extensions.regex_scripts`` (pure find/replace strings, never executed
    as JS) and numeric sampling fields. It completely ignores and NEVER evaluates
    ``extensions.SPreset``, ``extensions.tavern_helper``, ``xiaobai_ext``,
    ``scheduledTasks``, or any JS/HTML/LogUpload payloads.
"""

from __future__ import annotations

import json
import random
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .regexes import PromptRegexEngine, RegexScript, diagnose

# Proprietary control macros and ST structural tokens to strip in Pass 1.
_CATGODML_RE = re.compile(r"<<<\|catgodml\|[\s\S]*?>>>", re.IGNORECASE)
_ST_CONTROL_TOKENS_RE = re.compile(
    r"\{\{\s*trim\s*\}\}|<\|sep\|>|<\|merge\|>|<run_tool_replacement>",
    re.IGNORECASE,
)
_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")

# Dynamic runtime macros expanded in Pass 2.
_GETVAR_RE = re.compile(
    r"\{\{\s*(?:getvar|getglobalvar|xbgetvar)\s*::\s*([^{}]+?)\s*\}\}",
    re.IGNORECASE,
)
_RANDOM_RE = re.compile(r"\{\{\s*random\s*::\s*([^{}]+?)\s*\}\}", re.IGNORECASE)
_RANDOM_COMMA_RE = re.compile(r"\{\{\s*random\s*:\s*([^{}:]+?)\s*\}\}", re.IGNORECASE)
_CHAR_RE = re.compile(r"\{\{\s*char\s*\}\}", re.IGNORECASE)
_USER_RE = re.compile(r"\{\{\s*user\s*\}\}", re.IGNORECASE)
_LAST_MSG_RE = re.compile(
    r"\{\{\s*(?:lastUserMessage|lastMessage)\s*\}\}",
    re.IGNORECASE,
)
_NEWLINE_RE = re.compile(r"\{\{\s*newline\s*\}\}", re.IGNORECASE)
_PICK_DC_RE = re.compile(r"\{\{\s*pick\s*::\s*([^{}]+?)\s*\}\}", re.IGNORECASE)
_PICK_C_RE = re.compile(r"\{\{\s*pick\s*:\s*([^{}:]+?)\s*\}\}", re.IGNORECASE)
_ROLL_RE = re.compile(r"\{\{\s*roll\s*:\s*([^{}]+?)\s*\}\}", re.IGNORECASE)
_SIMPLE_RUNTIME_RE = re.compile(
    r"\{\{\s*(time|date|weekday|persona|lastCharMessage)\s*\}\}", re.IGNORECASE
)

# Anchor identifiers used for 3-segment slicing.
ANCHOR_CHAR_DESC = "charDescription"
ANCHOR_CHAT_HISTORY = "chatHistory"

# Standard ST placeholder markers whose own empty/placeholder body should not be injected verbatim.
_BUILTIN_MARKERS = frozenset(
    {
        "charDescription",
        "charPersonality",
        "scenario",
        "personaDescription",
        "worldInfoBefore",
        "worldInfoAfter",
        "dialogueExamples",
        "chatHistory",
    }
)


@dataclass(frozen=True)
class CompiledPreset:
    """Rendered 3-segment preset ready for non-destructive AstrBot request injection."""

    name: str
    pre_persona: str
    post_persona: str
    post_history: str
    variables: dict[str, str] = field(default_factory=dict)
    character_id_used: int | None = None
    enabled_count: int = 0
    depth_injections: list[dict[str, Any]] = field(default_factory=list)
    sampling: dict[str, float] = field(default_factory=dict)
    regex_engine: PromptRegexEngine | None = None
    regex_diagnostics: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class PresetTemplate:
    """Pass-1 compiled preset template cached in memory for fast per-turn rendering."""

    name: str
    pre_persona_raw: str
    post_persona_raw: str
    post_history_raw: str
    variables: dict[str, str] = field(default_factory=dict)
    character_id_used: int | None = None
    enabled_count: int = 0
    depth_injections_raw: list[dict[str, Any]] = field(default_factory=list)
    sampling: dict[str, float] = field(default_factory=dict)
    regex_engine: PromptRegexEngine | None = None
    regex_diagnostics: list[str] = field(default_factory=list)

    def render(
        self,
        *,
        char_name: str = "Assistant",
        user_name: str = "User",
        last_user_message: str = "",
        persona: str = "",
        last_char_message: str = "",
        rng: random.Random | None = None,
    ) -> CompiledPreset:
        """Execute Pass-2 macro expansion with runtime session variables."""
        pre = _expand_pass2(
            self.pre_persona_raw,
            self.variables,
            char_name=char_name,
            user_name=user_name,
            last_user_message=last_user_message,
            persona=persona,
            last_char_message=last_char_message,
            rng=rng,
        )
        post = _expand_pass2(
            self.post_persona_raw,
            self.variables,
            char_name=char_name,
            user_name=user_name,
            last_user_message=last_user_message,
            persona=persona,
            last_char_message=last_char_message,
            rng=rng,
        )
        post_hist = _expand_pass2(
            self.post_history_raw,
            self.variables,
            char_name=char_name,
            user_name=user_name,
            last_user_message=last_user_message,
            persona=persona,
            last_char_message=last_char_message,
            rng=rng,
        )
        rendered_injections = []
        for inj in self.depth_injections_raw:
            rendered_injections.append({
                "role": inj["role"],
                "content": _expand_pass2(
                    inj["content"],
                    self.variables,
                    char_name=char_name,
                    user_name=user_name,
                    last_user_message=last_user_message,
                    persona=persona,
                    last_char_message=last_char_message,
                    rng=rng,
                ),
                "depth": inj["depth"],
                "order": inj["order"],
                "seq": inj["seq"],
            })
        return CompiledPreset(
            name=self.name,
            pre_persona=pre,
            post_persona=post,
            post_history=post_hist,
            variables=dict(self.variables),
            character_id_used=self.character_id_used,
            enabled_count=self.enabled_count,
            depth_injections=rendered_injections,
            sampling=dict(self.sampling),
            regex_engine=self.regex_engine,
            regex_diagnostics=list(self.regex_diagnostics),
        )


def _find_matching_double_brace(text: str, start_idx: int) -> int:
    """Return index right after matching '}}' for a '{{' starting at start_idx, or -1."""
    depth = 0
    i = start_idx
    n = len(text)
    while i < n - 1:
        two = text[i : i + 2]
        if two == "{{":
            depth += 1
            i += 2
            continue
        if two == "}}":
            depth -= 1
            i += 2
            if depth == 0:
                return i
            continue
        i += 1
    return -1


def _strip_comments_and_extract_setvars(text: str, variables: dict[str, str]) -> str:
    """Pass 1 scanner: strip {{// ...}}, execute {{setvar::k::v}} / {{addvar::k::v}}."""
    if not text:
        return ""

    # Strip proprietary catgodml directives and HTML comments first.
    cleaned = _CATGODML_RE.sub("", text)
    cleaned = _ST_CONTROL_TOKENS_RE.sub("", cleaned)

    out_parts: list[str] = []
    i = 0
    n = len(cleaned)

    while i < n:
        idx = cleaned.find("{{", i)
        if idx == -1:
            out_parts.append(cleaned[i:])
            break

        out_parts.append(cleaned[i:idx])
        end_idx = _find_matching_double_brace(cleaned, idx)
        if end_idx == -1:
            # Unclosed '{{': preserve rest verbatim without crashing.
            out_parts.append(cleaned[idx:])
            break

        inner = cleaned[idx + 2 : end_idx - 2]
        stripped_inner = inner.lstrip()

        # 1. SillyTavern comment macro: {{// ...}}
        if stripped_inner.startswith("//"):
            i = end_idx
            continue

        # 2. Variable mutation macros: {{setvar::key::value}}, {{setglobalvar::...}}, {{addvar::...}}
        lower_head = stripped_inner.lower()
        matched_cmd = None
        for cmd in ("setvar::", "setglobalvar::", "addvar::", "addglobalvar::"):
            if lower_head.startswith(cmd):
                matched_cmd = cmd[:-2]
                payload = stripped_inner[len(cmd) :]
                break

        if matched_cmd is not None:
            if "::" in payload:
                key_raw, val_raw = payload.split("::", 1)
                key = key_raw.strip()
                # Clean nested comments/control tokens inside the assigned value as well.
                val = _strip_comments_and_extract_setvars(val_raw, variables)
                if key:
                    if matched_cmd.startswith("add"):
                        prev = variables.get(key, "")
                        variables[key] = prev + val
                    else:
                        variables[key] = val
            i = end_idx
            continue

        # Keep non-Pass-1 macros (e.g., {{getvar::...}}, {{char}}, {{user}}, {{random::...}})
        out_parts.append(cleaned[idx:end_idx])
        i = end_idx

    result = "".join(out_parts)
    result = _HTML_COMMENT_RE.sub("", result)
    return _normalize_whitespace(result)


def _expand_pass2(
    text: str,
    variables: dict[str, str],
    *,
    char_name: str,
    user_name: str,
    last_user_message: str,
    persona: str = "",
    last_char_message: str = "",
    rng: random.Random | None = None,
) -> str:
    """Pass 2 macro expansion: {{getvar::k}}, {{random::...}}, {{char}}, {{user}}, {{lastUserMessage}}."""
    if not text:
        return ""

    result = text

    # Resolve {{getvar::key}} iteratively (bounded depth to prevent cycles).
    for _ in range(6):
        if "{{" not in result:
            break
        updated = _GETVAR_RE.sub(lambda m: variables.get(m.group(1).strip(), ""), result)
        if updated == result:
            break
        result = updated

    # Resolve random/pick/roll（兼容 {{random::a::b}} 与酒馆标准 {{random:a,b}} 两种写法）
    if "{{" in result:
        chooser = rng.choice if rng is not None else random.choice

        def _pick_random_dc(match: re.Match[str]) -> str:
            options = [opt.strip() for opt in match.group(1).split("::") if opt.strip()]
            return chooser(options) if options else ""

        def _pick_random_c(match: re.Match[str]) -> str:
            options = [opt.strip() for opt in match.group(1).split(",") if opt.strip()]
            return chooser(options) if options else ""

        def _pick_stable_dc(match: re.Match[str]) -> str:
            options = [opt.strip() for opt in match.group(1).split("::") if opt.strip()]
            # pick：同一文本在会话内保持稳定（以选项串为种子）
            return random.Random(arg_key).choice(options) if options else ""

        def _pick_stable_c(match: re.Match[str]) -> str:
            options = [opt.strip() for opt in match.group(1).split(",") if opt.strip()]
            arg_key = "pick:" + match.group(1)
            return random.Random(arg_key).choice(options) if options else ""

        def _roll(match: re.Match[str]) -> str:
            m2 = re.match(r"^\s*(\d*)d(\d+)([+-]\d+)?\s*$", match.group(1).strip())
            if not m2:
                return match.group(0)
            count = max(1, min(int(m2.group(1) or 1), 100))
            sides = int(m2.group(2))
            mod = int(m2.group(3) or 0)
            total = sum(random.randint(1, sides) for _ in range(count)) + mod
            return str(total)

        arg_key_holder: list[str] = []

        def _pick_stable_dc(match: re.Match[str]) -> str:
            options = [opt.strip() for opt in match.group(1).split("::") if opt.strip()]
            arg_key = "pick::" + match.group(1)
            return random.Random(arg_key).choice(options) if options else ""

        result = _RANDOM_RE.sub(_pick_random_dc, result)
        result = _RANDOM_COMMA_RE.sub(_pick_random_c, result)
        result = _PICK_DC_RE.sub(_pick_stable_dc, result)
        result = _PICK_C_RE.sub(_pick_stable_c, result)
        result = _ROLL_RE.sub(_roll, result)

    # 简单运行时宏：{{time}}/{{date}}/{{weekday}}/{{persona}}/{{lastCharMessage}}
    if "{{" in result:
        import datetime as _dt

        weekday_names = ["Monday", "Tuesday", "Wednesday", "Thursday",
                         "Friday", "Saturday", "Sunday"]
        now = _dt.datetime.now()
        runtime_values = {
            "time": now.strftime("%H:%M"),
            "date": now.strftime("%Y-%m-%d"),
            "weekday": weekday_names[now.weekday()],
            "persona": persona,
            "lastcharmessage": last_char_message,
        }
        result = _SIMPLE_RUNTIME_RE.sub(
            lambda m: runtime_values.get(m.group(1).lower(), m.group(0)), result
        )

    # Resolve runtime session variables.
    result = _CHAR_RE.sub(lambda _: char_name, result)
    result = _USER_RE.sub(lambda _: user_name, result)
    result = _LAST_MSG_RE.sub(lambda _: last_user_message, result)
    result = _NEWLINE_RE.sub("\n", result)

    # Final safety sweep for any leftover ST control tokens that came from expanded vars.
    result = _CATGODML_RE.sub("", result)
    result = _ST_CONTROL_TOKENS_RE.sub("", result)
    return _normalize_whitespace(result)


def _normalize_whitespace(text: str) -> str:
    """Normalize line endings and collapse 3+ consecutive newlines."""
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _MULTI_NEWLINE_RE.sub("\n\n", text)
    return text.strip()


def _select_prompt_order(
    raw_data: dict[str, Any],
) -> tuple[list[dict[str, Any]], int | None]:
    """Select prompt_order preferring character_id 100001, then 100000, then first entry."""
    prompt_orders = raw_data.get("prompt_order")
    if isinstance(prompt_orders, list) and prompt_orders:
        by_cid: dict[int, list[dict[str, Any]]] = {}
        first_valid: tuple[list[dict[str, Any]], int | None] | None = None

        for entry in prompt_orders:
            if not isinstance(entry, dict):
                continue
            order = entry.get("order")
            if not isinstance(order, list):
                continue
            cid = entry.get("character_id")
            if first_valid is None:
                first_valid = (order, cid if isinstance(cid, int) else None)
            if isinstance(cid, int) and cid not in by_cid:
                by_cid[cid] = order

        for preferred_cid in (100001, 100000):
            if preferred_cid in by_cid:
                return by_cid[preferred_cid], preferred_cid

        if first_valid is not None:
            return first_valid

    # Fallback when prompt_order is absent: synthesize order from prompts list.
    prompts = raw_data.get("prompts")
    if isinstance(prompts, list):
        synthesized = [
            {
                "identifier": p.get("identifier"),
                "enabled": bool(p.get("enabled", True)),
            }
            for p in prompts
            if isinstance(p, dict) and p.get("identifier") is not None
        ]
        return synthesized, None

    return [], None


class PresetCompiler:
    """Compiles and caches SillyTavern JSON presets safely without executing extensions."""

    def __init__(self) -> None:
        self._cache: dict[str, PresetTemplate] = {}

    def clear_cache(self) -> None:
        """Clear all cached compiled preset templates."""
        self._cache.clear()

    def compile_dict(
        self,
        raw_data: dict[str, Any],
        *,
        name: str = "unnamed_preset",
    ) -> PresetTemplate:
        """Compile a parsed SillyTavern preset dict into a Pass-1 PresetTemplate.

        Explicitly ignores ``extensions`` and ``xiaobai_ext`` keys for security.
        """
        if not isinstance(raw_data, dict):
            raise ValueError("Preset JSON root must be an object.")

        prompts_list = raw_data.get("prompts")
        if not isinstance(prompts_list, list):
            raise ValueError("Preset JSON is missing a valid 'prompts' list.")

        prompts_by_id: dict[str, dict[str, Any]] = {}
        for item in prompts_list:
            if isinstance(item, dict) and item.get("identifier") is not None:
                prompts_by_id[str(item["identifier"])] = item

        order_entries, cid_used = _select_prompt_order(raw_data)

        # 预设自带正则脚本：只读 find/replace 纯字符串，转换为 Python 正则执行
        extensions = raw_data.get("extensions")
        raw_scripts = (
            extensions.get("regex_scripts", [])
            if isinstance(extensions, dict)
            else []
        )
        scripts = [
            RegexScript.from_dict(s_obj)
            for s_obj in (raw_scripts or [])
            if isinstance(s_obj, dict)
        ]
        regex_engine = PromptRegexEngine(scripts)
        regex_diags = diagnose(scripts)

        # 采样参数（仅数值字段）
        _SAMPLING_KEYS = (
            "temperature", "frequency_penalty", "presence_penalty", "top_p",
            "top_k", "top_a", "min_p", "repetition_penalty",
            "openai_max_tokens", "seed", "reasoning_effort",
        )
        sampling = {
            k: raw_data[k]
            for k in _SAMPLING_KEYS
            if isinstance(raw_data.get(k), (int, float))
        }

        variables: dict[str, str] = {}
        pre_persona_parts: list[str] = []
        post_persona_parts: list[str] = []
        post_history_parts: list[str] = []
        depth_injections_raw: list[dict[str, Any]] = []

        # Segment state machine: 0=pre_persona, 1=post_persona, 2=post_history
        stage = 0
        enabled_count = 0

        for order_item in order_entries:
            if not isinstance(order_item, dict):
                continue
            identifier = str(order_item.get("identifier") or "")
            if not identifier:
                continue

            # Recognize structural slice anchors even if toggled off, so segment boundaries hold.
            if identifier == ANCHOR_CHAR_DESC:
                if stage < 1:
                    stage = 1
                continue
            if identifier == ANCHOR_CHAT_HISTORY:
                stage = 2
                continue

            if not order_item.get("enabled", False):
                continue

            prompt_obj = prompts_by_id.get(identifier)
            if not prompt_obj:
                continue

            enabled_count += 1

            # Skip empty built-in placeholder markers (worldInfoBefore, scenario, etc.)
            if prompt_obj.get("marker", False) and identifier in _BUILTIN_MARKERS:
                continue

            raw_content = prompt_obj.get("content")
            if not isinstance(raw_content, str) or not raw_content.strip():
                continue

            # Pass 1: strip comments/catgodml and sequentially collect {{setvar}}
            pass1_text = _strip_comments_and_extract_setvars(raw_content, variables)

            # @D 深度注入条目：不进入三段切片，按 depth 从聊天末尾倒数插入历史
            try:
                injection_position = int(prompt_obj.get("injection_position", 0) or 0)
            except (TypeError, ValueError):
                injection_position = 0
            if injection_position == 1:
                if pass1_text.strip():
                    try:
                        inj_depth = int(prompt_obj.get("injection_depth", 4) or 4)
                    except (TypeError, ValueError):
                        inj_depth = 4
                    try:
                        inj_order = int(prompt_obj.get("injection_order", 100) or 100)
                    except (TypeError, ValueError):
                        inj_order = 100
                    depth_injections_raw.append({
                        "role": str(prompt_obj.get("role") or "system"),
                        "content": pass1_text,
                        "depth": inj_depth,
                        "order": inj_order,
                        "seq": len(depth_injections_raw),
                    })
                continue

            if not pass1_text:
                continue

            if stage == 0:
                pre_persona_parts.append(pass1_text)
            elif stage == 1:
                post_persona_parts.append(pass1_text)
            else:
                post_history_parts.append(pass1_text)

        return PresetTemplate(
            name=name,
            pre_persona_raw="\n\n".join(pre_persona_parts),
            post_persona_raw="\n\n".join(post_persona_parts),
            post_history_raw="\n\n".join(post_history_parts),
            variables=variables,
            character_id_used=cid_used,
            enabled_count=enabled_count,
            depth_injections_raw=depth_injections_raw,
            sampling=sampling,
            regex_engine=regex_engine,
            regex_diagnostics=regex_diags,
        )

    def load_file(self, file_path: str | Path, *, use_cache: bool = True) -> PresetTemplate:
        """Load and Pass-1 compile a SillyTavern .json file from disk."""
        path = Path(file_path).resolve()
        cache_key = str(path)
        if use_cache and cache_key in self._cache:
            return self._cache[cache_key]

        with path.open("r", encoding="utf-8") as fp:
            raw_data = json.load(fp)

        template = self.compile_dict(raw_data, name=path.stem)
        if use_cache:
            self._cache[cache_key] = template
        return template


def compile_preset_dict(
    raw_data: dict[str, Any],
    *,
    name: str = "unnamed_preset",
    char_name: str = "Assistant",
    user_name: str = "User",
    last_user_message: str = "",
    persona: str = "",
    last_char_message: str = "",
    rng: random.Random | None = None,
) -> CompiledPreset:
    """Convenience helper: compile a preset dict and execute both macro passes."""
    compiler = PresetCompiler()
    template = compiler.compile_dict(raw_data, name=name)
    return template.render(
        char_name=char_name,
        user_name=user_name,
        last_user_message=last_user_message,
        persona=persona,
        last_char_message=last_char_message,
        rng=rng,
    )


def compile_preset_file(
    file_path: str | Path,
    *,
    char_name: str = "Assistant",
    user_name: str = "User",
    last_user_message: str = "",
    rng: random.Random | None = None,
) -> CompiledPreset:
    """Convenience helper: load a preset file and execute both macro passes."""
    compiler = PresetCompiler()
    template = compiler.load_file(file_path, use_cache=False)
    return template.render(
        char_name=char_name,
        user_name=user_name,
        last_user_message=last_user_message,
        rng=rng,
    )
