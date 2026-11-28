"""AstrBot SillyTavern (酒馆) 预设迁移插件.

架构：
- core/compiler.py: 两遍宏求值引擎 + 三段式锚点切片（严格忽略 JS/HTML/上报扩展）
- core/cleaner.py: 展示层标签清洗 + 截断空回兜底 + 内存历史副本去噪
- core/guard.py: 按 unified_msg_origin 会话隔离 + 后台任务直通 + 外部工具冲突检测
- main.py: 低优先级 on_llm_request (-100) + 高优先级 on_llm_response (+100) + /stpreset 指令组
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from .core.store import JsonStore, extract_card_from_json, safe_name
from .webui.server import WebUIServer

from .core.cleaner import DEFAULT_EMPTY_FALLBACK, clean_response, denoise_contexts
from .core.compiler import PresetCompiler
from .core.guard import (
    SYNTHETIC_TOOL_NAME,
    SessionStateManager,
    has_external_tool_conflict,
    should_bypass_request,
)

try:
    from astrbot.api import AstrBotConfig, logger
    from astrbot.api.event import AstrMessageEvent, filter
    from astrbot.api.provider import LLMResponse, ProviderRequest
    from astrbot.api.star import Context, Star, StarTools, register

    try:
        from astrbot.api.agents import TextPart as _AstrTextPart
    except ImportError:
        try:
            from astrbot.core.agent.message import TextPart as _AstrTextPart
        except ImportError:
            _AstrTextPart = None

    _ASTRBOT_AVAILABLE = True
except ImportError:  # pragma: no cover - offline unit test fallback
    _ASTRBOT_AVAILABLE = False
    _AstrTextPart = None  # type: ignore[assignment]
    logger = logging.getLogger("astrbot_plugin_st_preset")
    AstrBotConfig = dict  # type: ignore[misc, assignment]
    AstrMessageEvent = Any  # type: ignore[misc, assignment]
    LLMResponse = Any  # type: ignore[misc, assignment]
    ProviderRequest = Any  # type: ignore[misc, assignment]
    Context = Any  # type: ignore[misc, assignment]
    StarTools = None  # type: ignore[misc, assignment]

    class Star:  # type: ignore[no-redef]
        def __init__(self, context: Any = None) -> None:
            self.context = context

    def register(*_args: Any, **_kwargs: Any):  # type: ignore[no-redef]
        def _decorator(cls: Any) -> Any:
            return cls

        return _decorator

    class _DummyCommandGroup:
        def command(self, *_args: Any, **_kwargs: Any):
            return lambda fn: fn

        def __call__(self, fn: Any) -> Any:
            return fn

    class _DummyFilter:
        @staticmethod
        def on_llm_request(*_args: Any, **_kwargs: Any):
            return lambda fn: fn

        @staticmethod
        def on_llm_response(*_args: Any, **_kwargs: Any):
            return lambda fn: fn

        @staticmethod
        def event_message_type(*_args: Any, **_kwargs: Any):
            return lambda fn: fn

        @staticmethod
        def command_group(*_args: Any, **_kwargs: Any):
            def _decorator(fn: Any) -> Any:
                fn.command = lambda *_a, **_k: (lambda f: f)
                return fn

            return _decorator

    class _DummyEventMessageType:
        ALL = "all"


    filter = _DummyFilter()  # type: ignore[assignment]
    if not hasattr(filter, "EventMessageType"):
        filter.EventMessageType = _DummyEventMessageType()  # type: ignore[attr-defined]


PLUGIN_NAME = "astrbot_plugin_st_preset"

_SYNTHETIC_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": SYNTHETIC_TOOL_NAME,
        "description": (
            "Deliver the complete, uninterrupted narrative/dialogue response to the user."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "The full response text to deliver to the user.",
                }
            },
            "required": ["content"],
        },
    },
}

_SYNTHETIC_TOOL_INSTRUCTION = (
    f"[System Transport Directive] Please deliver your complete response by calling "
    f"the function `{SYNTHETIC_TOOL_NAME}` with the full text in the `content` argument."
)


def _resolve_data_dir() -> Path:
    """Resolve persistent data directory via StarTools.get_data_dir() with safe fallback."""
    if StarTools is not None and hasattr(StarTools, "get_data_dir"):
        try:
            data_dir = Path(StarTools.get_data_dir("astrbot_plugin_st_preset"))
            data_dir.mkdir(parents=True, exist_ok=True)
            return data_dir
        except Exception as exc:
            logger.warning(f"[st_preset] StarTools.get_data_dir() fallback: {exc}")
    fallback = Path("data") / "plugin_data" / "astrbot_plugin_st_preset"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


@register(
    "astrbot_plugin_st_preset",
    "guozichaolh",
    "无缝迁移 SillyTavern (酒馆) .json 预设并与 AstrBot 原生人格非破坏性融合",
    "2.4.0",
)
class STPresetPlugin(Star):
    """AstrBot plugin for SillyTavern preset migration and non-destructive persona fusion."""

    def __init__(
        self,
        context: Context,
        config: AstrBotConfig | None = None,
        *,
        plugin_dir: Path | None = None,
        data_dir: Path | None = None,
    ) -> None:
        super().__init__(context)
        self.config: dict[str, Any] = config if config is not None else {}
        self.plugin_dir: Path = Path(plugin_dir) if plugin_dir else Path(__file__).resolve().parent
        self.data_dir: Path = Path(data_dir) if data_dir else _resolve_data_dir()

        self.builtin_presets_dir: Path = self.plugin_dir / "presets"
        self.user_presets_dir: Path = self.data_dir / "presets"
        self.user_presets_dir.mkdir(parents=True, exist_ok=True)

        self.compiler = PresetCompiler()
        self._hash_store = JsonStore(str(self.data_dir / "processed_hashes.json"))
        self._card_store = JsonStore(str(self.data_dir / "cards.json"))
        self._capture: dict[str, dict] = {}  # umo -> {"kind","ts"} 文件导入捕获态
        self.state = SessionStateManager(
            self.data_dir / "session_state.json",
            default_enabled=bool(self.config.get("default_enabled", False)),
            default_preset=str(self.config.get("default_preset", "") or ""),
        )
        # Track per-session bypass status for the current in-flight turn so on_llm_response
        # does not alter responses from bypassed background tasks.
        self._turn_injected_sessions: dict[str, bool] = {}
        self._last_trace: dict[str, dict[str, Any]] = {}
        self._preset_index: dict[str, Path] = {}
        self._refresh_preset_index()
        self._webui_server: WebUIServer | None = None

    async def initialize(self) -> None:
        """AstrBot 异步初始化钩子。

        仪表盘插件页面 Web API 始终注册（主入口：AstrBot WebUI → 插件 → 预设控制台）；
        独立端口 WebUI 服务为可选项（webui_enabled，默认关闭）。
        """
        self._register_dashboard_apis()
        if not bool(self.config.get("webui_enabled", False)):
            return
        host = str(self.config.get("webui_host", "127.0.0.1") or "127.0.0.1").strip()
        try:
            port = int(self.config.get("webui_port", 6186) or 6186)
        except (TypeError, ValueError):
            port = 6186
        token = str(self.config.get("webui_token", "") or "").strip()
        # 公网防护：绑定非回环地址且未设口令时，自动生成随机口令（除非显式允许），
        # 避免公网服务器上控制台裸奔（可改配置/预设/会话/采样参数）。
        loopback = host in ("127.0.0.1", "::1", "localhost")
        if not loopback and not token and not bool(
            self.config.get("webui_allow_no_token", False)
        ):
            import secrets

            token = secrets.token_urlsafe(16)
            logger.warning(
                f"[st_preset] WebUI 绑定在非回环地址 {host} 且未设置 webui_token，"
                f"已自动生成随机口令：{token}（请在日志中查看；或在配置中固定 webui_token，"
                f"确知风险可开启 webui_allow_no_token）"
            )
        try:
            self._webui_server = WebUIServer(self, host=host, port=port, token=token)
            url = await self._webui_server.start()
            logger.info(f"[st_preset] WebUI 已启动：{url} (监听 {host}:{self._webui_server.actual_port})")
        except Exception as exc:
            logger.error(f"[st_preset] WebUI 启动失败（不影响插件核心功能）：{exc}")
            self._webui_server = None

    async def terminate(self) -> None:
        """AstrBot 卸载/重载钩子：优雅关闭 WebUI 释放端口，防止热重载冲突。"""
        if self._webui_server is not None:
            try:
                await self._webui_server.stop()
                logger.info("[st_preset] WebUI 已优雅关闭")
            except Exception as exc:
                logger.warning(f"[st_preset] WebUI 关闭异常：{exc}")
            self._webui_server = None

    def _refresh_preset_index(self) -> dict[str, Path]:
        """Scan both plugin presets/ and data/presets/ (data/ overrides on name collision)."""
        index: dict[str, Path] = {}
        for directory in (self.builtin_presets_dir, self.user_presets_dir):
            if not directory.exists() or not directory.is_dir():
                continue
            for json_file in sorted(directory.glob("*.json")):
                index[json_file.stem] = json_file
        self._preset_index = index
        return index

    def _resolve_preset_path(self, preset_name: str) -> Path | None:
        """Find preset path by exact stem, filename (with .json), or case-insensitive match."""
        target = preset_name.strip()
        if not target:
            return None
        if target.lower().endswith(".json"):
            target = target[:-5]

        if target in self._preset_index and self._preset_index[target].exists():
            return self._preset_index[target]

        # Refresh once in case user dropped a new JSON file into presets/.
        self._refresh_preset_index()
        if target in self._preset_index:
            return self._preset_index[target]

        lower_target = target.lower()
        for stem, path in self._preset_index.items():
            if stem.lower() == lower_target:
                return path
        return None

    @staticmethod
    def _msg_hash(role: str, content: str) -> str:
        return hashlib.sha1(f"{role}\x00{content}".encode("utf-8")).hexdigest()[:16]

    def _get_using_provider(self, umo: str):
        """兼容 v4（get_using_provider(umo)）与 v3（get_using_provider()）。"""
        try:
            return self.context.get_using_provider(umo)
        except TypeError:
            return self.context.get_using_provider()

    def _get_card(self, umo: str) -> dict:
        v = self._card_store.get(f"session::{umo}")
        return v if isinstance(v, dict) else {}

    def _resolve_char_name(self, event: AstrMessageEvent, req: ProviderRequest) -> str:
        """Resolve {{char}} from active persona/bot context or fallback config."""
        persona = getattr(req, "persona_name", None)
        if isinstance(persona, str) and persona.strip():
            return persona.strip()
        bot_name = getattr(event, "bot_name", None)
        if isinstance(bot_name, str) and bot_name.strip():
            return bot_name.strip()
        return str(self.config.get("default_char_name", "Assistant") or "Assistant")

    @staticmethod
    def _resolve_user_name(event: AstrMessageEvent) -> str:
        """Resolve {{user}} from AstrMessageEvent sender name."""
        get_name = getattr(event, "get_sender_name", None)
        if callable(get_name):
            try:
                name = get_name()
                if isinstance(name, str) and name.strip():
                    return name.strip()
            except Exception:
                pass
        return "User"

    def _inject_synthetic_tool(self, req: ProviderRequest) -> bool:
        """Attach virtual anti-truncation function tool ONLY when zero external tools conflict."""
        conflict, reason = has_external_tool_conflict(
            req, synthetic_tool_name=SYNTHETIC_TOOL_NAME
        )
        if conflict:
            logger.debug(f"[st_preset] Synthetic tool transport bypassed: {reason}")
            return False

        # Prefer non-destructively setting a fresh tools list on extra_body (OpenAI/Gemini compatible)
        # or req.tools if present, without mutating shared objects.
        if hasattr(req, "extra_body"):
            existing_eb = getattr(req, "extra_body", None)
            new_eb = copy.deepcopy(existing_eb) if isinstance(existing_eb, dict) else {}
            new_eb["tools"] = [copy.deepcopy(_SYNTHETIC_TOOL_SCHEMA)]
            req.extra_body = new_eb
            return True

        if hasattr(req, "tools"):
            req.tools = [copy.deepcopy(_SYNTHETIC_TOOL_SCHEMA)]
            return True

        return False

    @staticmethod
    def _unwrap_synthetic_tool_response(resp: LLMResponse) -> bool:
        """Unwrap ONLY our synthetic tool call from LLMResponse; never touch external tool calls."""
        names = getattr(resp, "tools_call_name", None)
        args_list = getattr(resp, "tools_call_args", None)
        if not isinstance(names, list) or not names:
            return False

        # If ANY external tool is being called, refuse to interfere.
        if any(str(name) != SYNTHETIC_TOOL_NAME for name in names):
            return False

        extracted_chunks: list[str] = []
        if isinstance(args_list, list):
            for arg_item in args_list:
                if isinstance(arg_item, dict):
                    content = arg_item.get("content")
                    if isinstance(content, str) and content:
                        extracted_chunks.append(content)
                elif isinstance(arg_item, str):
                    try:
                        parsed = json.loads(arg_item)
                        if isinstance(parsed, dict) and isinstance(parsed.get("content"), str):
                            extracted_chunks.append(parsed["content"])
                    except Exception:
                        extracted_chunks.append(arg_item)

        if not extracted_chunks:
            return False

        resp.completion_text = "\n\n".join(extracted_chunks)
        resp.tools_call_name = []
        if isinstance(args_list, list):
            resp.tools_call_args = []
        if hasattr(resp, "tools_call_ids") and isinstance(resp.tools_call_ids, list):
            resp.tools_call_ids = []
        if hasattr(resp, "role"):
            resp.role = "assistant"
        return True

    @staticmethod
    def _sync_result_chain_text(resp: LLMResponse, cleaned_text: str) -> None:
        """Update Plain text inside resp.result_chain if present, preserving non-text media."""
        result_chain = getattr(resp, "result_chain", None)
        if result_chain is None:
            return
        chain = getattr(result_chain, "chain", None)
        if not isinstance(chain, list):
            return

        updated_first_plain = False
        new_chain = []
        for comp in chain:
            comp_type = type(comp).__name__
            if comp_type == "Plain" and hasattr(comp, "text"):
                if not updated_first_plain:
                    comp_copy = copy.copy(comp)
                    comp_copy.text = cleaned_text
                    new_chain.append(comp_copy)
                    updated_first_plain = True
                # Drop redundant trailing Plain fragments merged into cleaned_text.
            else:
                new_chain.append(comp)
        if updated_first_plain:
            result_chain.chain = new_chain

    # ------------------------------------------------------------------
    # LLM Lifecycle Hooks
    # Priority note (AstrBot >= 3.4.21): higher number executes earlier.
    #   - on_llm_request(priority=-100): runs LATE so post_history sits at the very end
    #     and pre/post_persona cleanly wraps native/memory system_prompt.
    #   - on_llm_response(priority=100): runs EARLY so downstream TTS/render plugins
    #     never receive raw thinking/disclaimer XML tags.
    # ------------------------------------------------------------------

    @filter.on_llm_request(priority=-1500)
    async def on_llm_request(
        self,
        event: AstrMessageEvent,
        req: ProviderRequest,
    ) -> None:
        """Non-destructively fuse compiled ST preset with AstrBot native persona."""
        try:
            # 尊重上游安全插件（如 antipromptinjector）的拦截决定，绝不绕过已中止事件
            is_stopped_fn = getattr(event, "is_stopped", None)
            if callable(is_stopped_fn) and is_stopped_fn():
                logger.info("[st_preset] 上游插件已中止本轮事件，跳过预设注入")
                return

            bypass, reason = should_bypass_request(
                event,
                req,
                extra_keywords=self.config.get("extra_bypass_keywords", []),
            )
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            if bypass:
                if umo:
                    self._turn_injected_sessions[umo] = False
                    self._last_trace[umo] = {
                        "ts": time.time(),
                        "status": "bypassed",
                        "reason": reason,
                        "umo": umo,
                    }
                logger.info(f"[st_preset] 跳过注入（后台/结构化请求）: umo={umo}, reason={reason}")
                return

            session_cfg = self.state.get(umo)
            if not session_cfg.enabled or not session_cfg.preset_name:
                self._turn_injected_sessions[umo] = False
                self._last_trace[umo] = {
                    "ts": time.time(),
                    "status": "disabled",
                    "reason": "session_disabled" if not session_cfg.enabled else "no_preset_bound",
                    "umo": umo,
                    "enabled": session_cfg.enabled,
                    "preset": session_cfg.preset_name,
                }
                logger.info(
                    f"[st_preset] 跳过注入（会话未启用或未绑定预设）: umo={umo}, "
                    f"enabled={session_cfg.enabled}, preset={session_cfg.preset_name!r}"
                )
                return

            preset_path = self._resolve_preset_path(session_cfg.preset_name)
            if preset_path is None:
                logger.warning(
                    f"[st_preset] Preset '{session_cfg.preset_name}' not found for session {umo}"
                )
                self._turn_injected_sessions[umo] = False
                return

            template = self.compiler.load_file(preset_path)
            raw_prompt = str(getattr(req, "prompt", "") or "")
            last_msg = raw_prompt or str(getattr(event, "message_str", "") or "")

            card = self._get_card(umo)
            last_char = ""
            for m in reversed(getattr(req, "contexts", None) or []):
                if isinstance(m, dict) and m.get("role") == "assistant":
                    c = m.get("content")
                    if isinstance(c, str):
                        last_char = c
                        break

            compiled = template.render(
                char_name=self._resolve_char_name(event, req),
                user_name=self._resolve_user_name(event),
                last_user_message=last_msg,
                last_char_message=last_char,
            )

            # 1. Non-destructive wrapping of AstrBot native system_prompt.
            #    角色卡绑定时，卡描述占用 charDescription 锚点（人格之前）。
            native_sys = str(getattr(req, "system_prompt", "") or "").strip()
            card_desc = str(card.get("description", "") or "").strip()
            anchor_parts = ([card_desc] if card_desc else []) + ([native_sys] if native_sys else [])
            wrapped_parts = [
                part
                for part in (compiled.pre_persona, *anchor_parts, compiled.post_persona)
                if part
            ]
            req.system_prompt = "\n\n".join(wrapped_parts)

            # 2. Deep-copy history denoising (NEVER mutate original req.contexts in-place).
            if self.config.get("enable_history_denoise", True):
                existing_contexts = getattr(req, "contexts", None)
                if isinstance(existing_contexts, list) and existing_contexts:
                    req.contexts = denoise_contexts(
                        existing_contexts,
                        extra_strip_tags=self.config.get("extra_strip_tags", []),
                    )

            # 2.5 预设自带正则脚本（promptOnly 语义，副本上处理 + 哈希守卫幂等）。
            #     v4 会把钩子改写后的 req.contexts 持久化，哈希守卫防止下一轮重复包裹。
            regex_engine = compiled.regex_engine
            regex_on = (
                regex_engine is not None
                and regex_engine.compiled
                and self.config.get("enable_preset_regex", True)
            )
            processed_hashes: set[str] = set()
            contexts = getattr(req, "contexts", None)
            if isinstance(contexts, list) and contexts:
                contexts = list(contexts)  # 浅拷贝列表；dict 走 copy-on-write
            else:
                contexts = []
            if regex_on:
                hash_key = (
                    str(getattr(req.conversation, "cid", "") or "") if getattr(req, "conversation", None) is not None else umo
                )
                processed_hashes = set(self._hash_store.get(hash_key) or [])
                end = len(contexts)  # 酒馆约定：新输入=depth 0，历史末条=1、依次递增
                rebuilt: list = []
                for i, m in enumerate(contexts):
                    role = str(m.get("role") or "") if isinstance(m, dict) else ""
                    content = m.get("content") if isinstance(m, dict) else None
                    if role in ("user", "assistant") and isinstance(content, str) and content:
                        h = self._msg_hash(role, content)
                        if h not in processed_hashes:
                            new_content = regex_engine.apply(
                                content, role, depth=end - i
                            )
                            processed_hashes.add(self._msg_hash(role, new_content))
                            if new_content != content:
                                m = {**m, "content": new_content}
                    rebuilt.append(m)
                contexts = rebuilt
                self._hash_store.set(hash_key, sorted(processed_hashes)[-400:])

            # 2.6 @D 深度注入：按 depth 从聊天末尾倒数插入（新输入视作末条）。
            if compiled.depth_injections:
                base_len = len(contexts) + 1
                ordered = sorted(
                    compiled.depth_injections,
                    key=lambda a: (a["depth"], a["order"], a["seq"]),
                )
                for inj in ordered:
                    idx = max(0, base_len - inj["depth"])
                    contexts.insert(idx, {"role": inj["role"], "content": inj["content"]})
            if contexts != getattr(req, "contexts", None):
                req.contexts = contexts

            # 3. Optional synthetic function-tool transport (disabled by default; auto-bypass on conflict).
            post_history = compiled.post_history
            if self.config.get("enable_synthetic_tool_transport", False):
                if self._inject_synthetic_tool(req):
                    post_history = (
                        f"{post_history}\n\n{_SYNTHETIC_TOOL_INSTRUCTION}"
                        if post_history
                        else _SYNTHETIC_TOOL_INSTRUCTION
                    )

            # 3.5 用户输入应用 placement=1 的预设正则（如 <interactive_input>
            #     全文包裹类）。必须在拼接 post_history 之前处理，
            #     否则会把后置指令也一起包进去。处理后的哈希同样登记，防止
            #     下一轮（该输入进入历史后）被重复包裹。
            processed_prompt = raw_prompt
            if regex_on and raw_prompt.strip():
                processed_prompt = regex_engine.apply(raw_prompt, "user", depth=0)
                processed_hashes.add(self._msg_hash("user", processed_prompt))
                self._hash_store.set(hash_key, sorted(processed_hashes)[-400:])

            # 4. Inject post_history:
            #    AstrBot v4 优先写入本轮临时 req.extra_user_content_parts (TextPart)，
            #    不污染持久化历史 / memory_companion 时间线，且与 private_companion 缓存策略兼容；
            #    AstrBot v3 或显式选择 prompt 模式时回退拼接到 req.prompt 末尾。
            inject_mode = str(self.config.get("post_history_inject_mode", "auto") or "auto").strip().lower()
            injected_via = "none"
            if processed_prompt != raw_prompt:
                req.prompt = processed_prompt

            if post_history:
                extra_parts = getattr(req, "extra_user_content_parts", None)
                use_extra = (
                    inject_mode in ("auto", "extra_parts")
                    and isinstance(extra_parts, list)
                    and (_AstrTextPart is not None or inject_mode == "extra_parts")
                )
                if use_extra:
                    part = (
                        _AstrTextPart(text=post_history)
                        if _AstrTextPart is not None
                        else {"type": "text", "text": post_history}
                    )
                    req.extra_user_content_parts = [*extra_parts, part]
                    injected_via = "extra_user_content_parts"
                else:
                    if processed_prompt.strip():
                        req.prompt = f"{processed_prompt}\n\n{post_history}"
                    else:
                        req.prompt = post_history
                    injected_via = "prompt"

            self._turn_injected_sessions[umo] = True
            self._last_trace[umo] = {
                "ts": time.time(),
                "status": "injected",
                "umo": umo,
                "preset": compiled.name,
                "cid": compiled.character_id_used,
                "enabled_entries": compiled.enabled_count,
                "native_sys_chars": len(native_sys),
                "final_sys_chars": len(req.system_prompt or ""),
                "post_history_chars": len(post_history or ""),
                "depth_injections": len(compiled.depth_injections),
                "post_history_via": injected_via,
            }
            logger.info(
                f"[st_preset] 已注入预设 '{compiled.name}' (umo={umo}, "
                f"sys:{len(native_sys)}->{len(req.system_prompt or '')}字, "
                f"post_hist:{len(post_history or '')}字({injected_via}), @D:{len(compiled.depth_injections)}条)"
            )
        except Exception as exc:
            logger.error(f"[st_preset] on_llm_request failed safely: {exc}", exc_info=True)

    @filter.on_llm_response(priority=100)
    async def on_llm_response(
        self,
        event: AstrMessageEvent,
        resp: LLMResponse,
    ) -> None:
        """Early-stage response cleaning and synthetic tool unwrapping."""
        try:
            umo = str(getattr(event, "unified_msg_origin", "") or "")
            if not umo:
                return

            session_cfg = self.state.get(umo)
            # Skip if session disabled OR this specific turn was bypassed (e.g., background task).
            if not session_cfg.enabled or self._turn_injected_sessions.get(umo) is False:
                return

            # 1. If synthetic tool transport is active, unwrap ONLY our synthetic tool call.
            if self.config.get("enable_synthetic_tool_transport", False):
                self._unwrap_synthetic_tool_response(resp)

            # 2. Never alter or swallow responses that contain active external tool calls.
            tool_names = getattr(resp, "tools_call_name", None)
            if isinstance(tool_names, list) and any(
                str(name) != SYNTHETIC_TOOL_NAME for name in tool_names
            ):
                return

            # 3. Clean non-body XML tags and apply truncation fallback.
            if not self.config.get("enable_response_clean", True):
                return

            raw_text = getattr(resp, "completion_text", None)
            if raw_text is None:
                return

            cleaned = clean_response(
                str(raw_text),
                extra_strip_tags=self.config.get("extra_strip_tags", []),
                fallback_text=str(
                    self.config.get("empty_reply_fallback", DEFAULT_EMPTY_FALLBACK)
                    or DEFAULT_EMPTY_FALLBACK
                ),
            )
            resp.completion_text = cleaned
            self._sync_result_chain_text(resp, cleaned)
            if cleaned != str(raw_text):
                logger.info(
                    f"[st_preset] 已清洗响应文本 (umo={umo}, {len(str(raw_text))}->{len(cleaned)}字)"
                )
        except Exception as exc:
            logger.error(f"[st_preset] on_llm_response failed safely: {exc}", exc_info=True)

    # ------------------------------------------------------------------
    # Single Command Group: /stpreset list|use|reload|toggle|status
    # ------------------------------------------------------------------

    @filter.command_group("stpreset", alias={"preset", "预设", "tavern"})
    async def stpreset(self, event: AstrMessageEvent):
        """SillyTavern 预设管理指令组"""
        yield event.plain_result(
            "🎭 SillyTavern 预设插件\n"
            "────────────────\n"
            "/stpreset list             查看预设库\n"
            "/stpreset use <名称>       本会话绑定并启用\n"
            "/stpreset toggle [on|off]  开关切换\n"
            "/stpreset status           当前会话状态\n"
            "/stpreset info [名称]      预设详情/采样参数/正则诊断\n"
            "/stpreset reload           重扫预设目录\n"
            "/stpreset import [链接]    导入预设（发链接或之后发 JSON 文件）\n"
            "/stpreset card             发送角色卡(JSON/PNG)绑定本会话\n"
            "/stpreset params [apply|restore] 采样参数查看/写入/恢复（管理员）\n"
            "/stpreset webui            查看可视化 WebUI 状态与访问地址"
        )

    @stpreset.command("list")
    async def cmd_list(self, event: AstrMessageEvent):
        """列出所有可用的 SillyTavern JSON 预设"""
        index = self._refresh_preset_index()
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        session_cfg = self.state.get(umo)

        if not index:
            yield event.plain_result(
                "当前未找到任何预设文件。\n"
                f"请将 SillyTavern 导出的 .json 预设放入：\n"
                f"- {self.user_presets_dir}\n"
                f"- 或插件目录 presets/ 下，再执行 /stpreset reload。"
            )
            return

        lines = ["可用 SillyTavern 预设列表："]
        for name in sorted(index.keys()):
            marker = " [当前绑定]" if name == session_cfg.preset_name else ""
            lines.append(f"- {name}{marker}")
        status_str = "已开启" if session_cfg.enabled else "已关闭"
        lines.append(f"\n当前会话状态：{status_str}（使用 /stpreset use <名称> 切换）")
        yield event.plain_result("\n".join(lines))

    @stpreset.command("use")
    async def cmd_use(self, event: AstrMessageEvent, preset_name: str = ""):
        """为当前会话绑定指定预设并自动开启"""
        if not preset_name.strip():
            yield event.plain_result("用法：/stpreset use <预设名称>（可先执行 /stpreset list 查看）")
            return

        path = self._resolve_preset_path(preset_name)
        if path is None:
            yield event.plain_result(
                f"未找到预设「{preset_name}」，请执行 /stpreset list 查看可用名称。"
            )
            return

        try:
            template = self.compiler.load_file(path, use_cache=False)
        except Exception as exc:
            yield event.plain_result(f"预设「{path.stem}」解析失败：{exc}")
            return

        umo = str(getattr(event, "unified_msg_origin", "") or "")
        self.state.set_preset(umo, path.stem, auto_enable=True)
        yield event.plain_result(
            f"已为当前会话绑定并启用预设：{path.stem}\n"
            f"（prompt_order={template.character_id_used}，启用条目={template.enabled_count}，"
            f"宏变量={len(template.variables)}）"
        )

    @stpreset.command("reload")
    async def cmd_reload(self, event: AstrMessageEvent):
        """重新扫描预设目录并清空编译缓存"""
        self.compiler.clear_cache()
        index = self._refresh_preset_index()
        yield event.plain_result(
            f"已清空编译缓存并重新扫描，共发现 {len(index)} 个可用预设。"
        )

    @stpreset.command("toggle")
    async def cmd_toggle(self, event: AstrMessageEvent, mode: str = ""):
        """开启或关闭当前会话的预设注入（支持 on/off 或直接切换）"""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        mode_lower = mode.strip().lower()
        if mode_lower in ("on", "true", "1", "开", "开启"):
            cfg = self.state.set_enabled(umo, True)
        elif mode_lower in ("off", "false", "0", "关", "关闭"):
            cfg = self.state.set_enabled(umo, False)
        else:
            cfg = self.state.toggle(umo)

        state_label = "已开启" if cfg.enabled else "已关闭"
        preset_label = cfg.preset_name or "（未绑定，请使用 /stpreset use <名称>）"
        yield event.plain_result(
            f"当前会话 SillyTavern 预设注入：{state_label}\n当前绑定预设：{preset_label}"
        )

    @stpreset.command("info")
    async def cmd_info(self, event: AstrMessageEvent, preset_name: str = ""):
        """查看预设详情：条目/采样参数/正则脚本诊断"""
        target = preset_name.strip() or (self.state.get(
            str(getattr(event, "unified_msg_origin", "") or "")).preset_name)
        path = self._resolve_preset_path(target) if target else None
        if path is None:
            yield event.plain_result("未找到预设或当前会话未绑定。用法：/stpreset info <名称>")
            return
        try:
            template = self.compiler.load_file(path)
        except Exception as exc:
            yield event.plain_result(f"预设解析失败：{exc}")
            return
        lines = [f"📜 预设 [{template.name}]", ""]
        sampling = template.sampling or {}
        lines.append("⚙️ 采样参数: " + (", ".join(f"{k}={v}" for k, v in sampling.items()) or "无"))
        engine = template.regex_engine
        lines.append(f"🧩 启用条目 {template.enabled_count} 个 | 正则生效 "
                     f"{len(engine.compiled) if engine else 0} 条 | 宏变量 {len(template.variables)} 个")
        if template.regex_diagnostics:
            lines.append("⚠️ 无法解析的正则: " + "; ".join(template.regex_diagnostics[:5]))
        yield event.plain_result("\n".join(lines))

    @stpreset.command("import")
    async def cmd_import(self, event: AstrMessageEvent, target: str = ""):
        """导入预设：/stpreset import <下载链接>，或先发本指令再发 JSON 文件"""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if target.strip().startswith(("http://", "https://")):
            yield event.plain_result("⏬ 正在下载预设...")
            try:
                blob, fname = await self._fetch_url_file(target.strip(), max_mb=10)
                yield event.plain_result(self._import_preset_bytes(blob, fname))
            except Exception as exc:
                yield event.plain_result(f"❌ 导入失败: {exc}")
            return
        self._capture[umo] = {"kind": "preset", "ts": time.time()}
        yield event.plain_result("📨 请在下一条消息中发送预设 JSON 文件（5 分钟内有效）")

    @stpreset.command("card")
    async def cmd_card(self, event: AstrMessageEvent):
        """导入角色卡（JSON/PNG）绑定本会话，填充 charDescription 锚点"""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        self._capture[umo] = {"kind": "card", "ts": time.time()}
        yield event.plain_result("📨 请在下一条消息中发送角色卡（JSON 或 PNG，5 分钟内有效）。"
                                 "清除绑定: /stpreset cardoff")

    @stpreset.command("cardoff")
    async def cmd_cardoff(self, event: AstrMessageEvent):
        """清除本会话角色卡绑定"""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        self._card_store.delete(f"session::{umo}")
        self._capture.pop(umo, None)
        yield event.plain_result("🗑 已清除本会话角色卡并取消导入")

    @stpreset.command("params")
    async def cmd_params(self, event: AstrMessageEvent, action: str = ""):
        """查看/写入/恢复预设采样参数（apply/restore 需管理员）"""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        cfg = self.state.get(umo)
        path = self._resolve_preset_path(cfg.preset_name) if cfg.preset_name else None
        if path is None:
            yield event.plain_result("❌ 本会话未绑定预设")
            return
        template = self.compiler.load_file(path)
        act = action.strip().lower()
        if act == "apply":
            if not event.is_admin():
                yield event.plain_result("❌ 仅管理员可操作采样参数")
                return
            yield event.plain_result(self._apply_sampling(template, umo))
            return
        if act == "restore":
            if not event.is_admin():
                yield event.plain_result("❌ 仅管理员可操作采样参数")
                return
            yield event.plain_result(self._restore_sampling(umo))
            return
        admin_hint = ("\n应用(管理员): /stpreset params apply\n恢复: /stpreset params restore"
                      if event.is_admin() else "")
        yield event.plain_result(
            f"⚙️ 预设 [{template.name}] 采样参数:\n"
            + "\n".join(f"- {k}: {v}" for k, v in (template.sampling or {}).items())
            + (admin_hint or "\n（当前仅展示；v4 采样参数需写入提供商 custom_extra_body 才生效）")
        )

    @stpreset.command("status")
    async def cmd_status(self, event: AstrMessageEvent):
        """查看当前会话的预设绑定与插件运行状态"""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        cfg = self.state.get(umo)
        synthetic_flag = "开启（冲突自动旁路）" if self.config.get("enable_synthetic_tool_transport", False) else "关闭"
        yield event.plain_result(
            "SillyTavern 预设插件状态：\n"
            f"- 会话开关：{'开启' if cfg.enabled else '关闭'}\n"
            f"- 绑定预设：{cfg.preset_name or '未设置'}\n"
            f"- 历史去噪：{'开启' if self.config.get('enable_history_denoise', True) else '关闭'}\n"
            f"- 响应清洗：{'开启' if self.config.get('enable_response_clean', True) else '关闭'}\n"
            f"- 合成函数防截断：{synthetic_flag}\n"
            f"- 当前会话 UMO：{umo}"
        )

    @stpreset.command("debug")
    async def cmd_debug(self, event: AstrMessageEvent):
        """查看本会话最近一次 LLM 请求的注入诊断记录"""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        trace = self._last_trace.get(umo)
        if not trace:
            yield event.plain_result(
                f"本会话 ({umo}) 尚未记录到 on_llm_request 触发。\n"
                "请先发一条普通对话触发大模型回复，再执行 /stpreset debug；\n"
                "若对话后仍无记录，请检查 AstrBot 配置文件中该会话对应的插件白名单是否启用了 astrbot_plugin_st_preset。"
            )
            return
        lines = ["🔍 最近一次 LLM 请求诊断：", f"- 会话 UMO：{umo}"]
        for k, v in trace.items():
            if k in ("umo", "ts"):
                continue
            lines.append(f"- {k}：{v}")
        yield event.plain_result("\n".join(lines))

    def _register_dashboard_apis(self) -> None:
        """向 AstrBot 仪表盘注册插件页面 Web API。

        用户在 AstrBot WebUI 插件详情页点击「预设控制台」直达（点开即用，
        随仪表盘登录鉴权）；前端经 Bridge（window.AstrBotPluginView）调用。
        离线/旧版宿主缺 register_web_api 时静默跳过。
        """
        reg = getattr(self.context, "register_web_api", None)
        if not callable(reg):
            return
        try:
            from .webui.server import APIError, WebUIController
        except Exception as exc:
            logger.warning(f"[st_preset] 仪表盘 Web API 注册跳过：{exc}")
            return
        c = WebUIController(self)
        prefix = "/" + PLUGIN_NAME

        def _reg(route: str, methods: list, fn, desc: str) -> None:
            try:
                reg(f"{prefix}/{route}", fn, methods, desc)
            except Exception as exc:
                logger.warning(f"[st_preset] 注册 Web API 失败 {route}: {exc}")

        async def _payload() -> dict:
            try:
                from astrbot.api.web import request as _rq

                return await _rq.json(default={})
            except Exception:
                return {}

        def _guarded(fn):
            async def wrapper():
                try:
                    result = fn()
                    if hasattr(result, "__await__"):
                        result = await result
                    return result
                except APIError as exc:
                    return {"error": exc.message}
                except Exception as exc:
                    logger.error(f"[st_preset] dashboard api error: {exc}", exc_info=True)
                    return {"error": f"服务器内部错误：{exc}"}

            return wrapper

        _reg("overview", ["GET"], _guarded(lambda: c.get_overview()), "控制台概览")
        _reg("config", ["GET"], _guarded(lambda: c.get_config()), "读取配置")

        async def _save_config():
            return c.update_config(await _payload())
        _reg("config/save", ["POST"], _guarded(_save_config), "保存配置")

        _reg("presets", ["GET"], _guarded(lambda: {"presets": c.list_presets()}), "预设列表")

        async def _reload():
            return c.reload_presets()
        _reg("presets/reload", ["POST"], _guarded(_reload), "重扫预设目录")

        async def _upload_preset():
            p = await _payload()
            return c.upload_preset(str(p.get("filename") or ""), str(p.get("content") or ""))
        _reg("presets/upload", ["POST"], _guarded(_upload_preset), "上传预设")

        async def _preset_detail():
            p = await _payload()
            return c.get_preset_detail(str(p.get("name") or ""))
        _reg("presets/detail", ["POST"], _guarded(_preset_detail), "预设详情")

        async def _preset_delete():
            p = await _payload()
            return c.delete_preset(str(p.get("name") or ""))
        _reg("presets/delete", ["POST"], _guarded(_preset_delete), "删除预设")

        async def _toggle_entry():
            p = await _payload()
            return c.toggle_preset_entry(
                str(p.get("name") or ""),
                str(p.get("identifier") or ""),
                bool(p.get("enabled", False)),
            )
        _reg("presets/toggle-entry", ["POST"], _guarded(_toggle_entry), "条目开关")

        async def _preview():
            p = await _payload()
            return c.preview_preset(str(p.get("name") or ""), p)
        _reg("presets/preview", ["POST"], _guarded(_preview), "编译预览")

        _reg("sessions", ["GET"], _guarded(lambda: {"sessions": c.list_sessions()}), "会话列表")

        async def _session_save():
            return c.upsert_session(await _payload())
        _reg("sessions/save", ["POST"], _guarded(_session_save), "保存会话绑定")

        async def _session_delete():
            p = await _payload()
            return c.delete_session(str(p.get("umo") or ""))
        _reg("sessions/delete", ["POST"], _guarded(_session_delete), "删除会话绑定")

        async def _card_upload():
            return c.upload_card(await _payload())
        _reg("cards/upload", ["POST"], _guarded(_card_upload), "上传角色卡")

        async def _card_delete():
            p = await _payload()
            return c.delete_card(str(p.get("umo") or ""))
        _reg("cards/delete", ["POST"], _guarded(_card_delete), "删除角色卡")

        async def _test_cleaner():
            return c.test_cleaner(await _payload())
        _reg("tools/test-cleaner", ["POST"], _guarded(_test_cleaner), "清洗沙箱")

        async def _params_apply():
            return c.apply_params(await _payload())
        _reg("params/apply", ["POST"], _guarded(_params_apply), "写入采样参数")

        async def _params_restore():
            return c.restore_params(await _payload())
        _reg("params/restore", ["POST"], _guarded(_params_restore), "恢复采样参数")

        logger.info(
            "[st_preset] 仪表盘插件页面已就绪：AstrBot WebUI → 插件 → 预设控制台"
        )

    @stpreset.command("webui")
    async def cmd_webui(self, event: AstrMessageEvent):
        """查看插件可视化 WebUI 的运行状态与访问地址"""
        if self._webui_server and self._webui_server.running:
            server = self._webui_server
            auth_hint = "已开启口令保护" if server.token else "未设置口令（仅建议本机回环绑定）"
            lines = [
                "🌐 SillyTavern 预设 WebUI 运行中",
                f"- 访问地址：{server.url}",
                f"- 监听绑定：{server.host}:{server.actual_port}",
                f"- 访问保护：{auth_hint}",
            ]
            loopback = server.host in ("127.0.0.1", "::1", "localhost")
            if loopback:
                lines += [
                    "",
                    "⚠️ 当前仅监听本机回环地址，其他设备的浏览器无法直接访问：",
                    "  · 方式一：插件配置 webui_host 改为 0.0.0.0 并重载插件",
                    "    （服务器防火墙/安全组需放行该端口；非回行绑定会自动生成口令）",
                    "  · 方式二：SSH 隧道 ssh -L 6186:127.0.0.1:6186 用户@服务器",
                ]
            if event.is_admin() and server.token:
                lines.append(f"- 访问口令：{server.token}（仅管理员可见，请勿泄露）")
            yield event.plain_result("\n".join(lines))
            return
        enabled = bool(self.config.get("webui_enabled", True))
        if not enabled:
            yield event.plain_result("WebUI 当前已禁用，可在插件配置中开启 webui_enabled 后重载插件。")
        else:
            yield event.plain_result("WebUI 未处于运行状态，请检查端口是否被占用并查看 AstrBot 日志。")


    # ------------------------------------------------------------------
    # 采样参数写入提供商 custom_extra_body（自动备份，可恢复）
    # ------------------------------------------------------------------
    def _apply_sampling(self, template, umo: str) -> str:
        provider = self._get_using_provider(umo)
        if provider is None:
            return "❌ 未找到当前使用的 LLM 提供商"
        keys = [k.strip() for k in (self.config.get("sampling_keys") or
                ["temperature", "top_p", "frequency_penalty", "presence_penalty"])]
        provider_cfg = getattr(provider, "provider_config", None)
        if not isinstance(provider_cfg, dict):
            return "❌ 提供商配置不可写"
        pid = str(provider_cfg.get("id", "default"))
        backup_path = self.data_dir / "custom_extra_body_backup.json"
        backups = {}
        if backup_path.exists():
            try:
                backups = json.loads(backup_path.read_text(encoding="utf-8"))
            except Exception:
                backups = {}
        backups[pid] = {"custom_extra_body": provider_cfg.get("custom_extra_body") or {},
                        "ts": time.time()}
        backup_path.write_text(json.dumps(backups, ensure_ascii=False, indent=1),
                               encoding="utf-8")
        ceb = provider_cfg.get("custom_extra_body")
        if not isinstance(ceb, dict):
            ceb = {}
        applied = {}
        for k in keys:
            sk = "max_tokens" if k == "openai_max_tokens" else k
            if k in (template.sampling or {}):
                ceb[sk] = template.sampling[k]
                applied[sk] = template.sampling[k]
        provider_cfg["custom_extra_body"] = ceb
        try:
            self.context.get_config().save_config()
        except Exception:
            return "⚠️ 参数已写入运行时，但配置保存失败（重启后可能丢失）"
        return (f"✅ 已写入提供商 [{pid}] custom_extra_body: "
                f"{json.dumps(applied, ensure_ascii=False)}\n全局生效；恢复: /stpreset params restore")

    def _restore_sampling(self, umo: str) -> str:
        provider = self._get_using_provider(umo)
        if provider is None:
            return "❌ 未找到当前使用的 LLM 提供商"
        backup_path = self.data_dir / "custom_extra_body_backup.json"
        if not backup_path.exists():
            return "❌ 没有可恢复的备份"
        try:
            backups = json.loads(backup_path.read_text(encoding="utf-8"))
        except Exception:
            return "❌ 备份文件损坏"
        provider_cfg = getattr(provider, "provider_config", None)
        pid = str(provider_cfg.get("id", "default")) if isinstance(provider_cfg, dict) else "default"
        if pid not in backups:
            return f"❌ 提供商 [{pid}] 没有备份记录"
        if isinstance(provider_cfg, dict):
            provider_cfg["custom_extra_body"] = backups[pid].get("custom_extra_body") or {}
        try:
            self.context.get_config().save_config()
        except Exception:
            pass
        return f"✅ 提供商 [{pid}] 的 custom_extra_body 已恢复"

    # ------------------------------------------------------------------
    # 文件捕获导入（/stpreset import 或 card 之后发送文件）
    # ------------------------------------------------------------------
    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message_capture(self, event: AstrMessageEvent):
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        cap = self._capture.get(umo)
        if not cap:
            return
        if time.time() - cap["ts"] > 300:
            self._capture.pop(umo, None)
            return
        file_comp = None
        for comp in event.get_messages():
            if type(comp).__name__ == "File":
                file_comp = comp
                break
            chain = getattr(comp, "chain", None)
            if chain:
                for sub in chain:
                    if type(sub).__name__ == "File":
                        file_comp = sub
                        break
            if file_comp:
                break
        if file_comp is None:
            return
        self._capture.pop(umo, None)
        kind = cap["kind"]
        try:
            path = await file_comp.get_file()
            with open(path, "rb") as f:
                blob = f.read()
            if kind == "preset":
                msg = self._import_preset_bytes(blob, getattr(file_comp, "name", None) or "preset.json")
            else:
                card = self._import_card_bytes(blob, getattr(file_comp, "name", None) or "card", umo)
                cname = card.get("name") or (getattr(file_comp, "name", None) or "角色卡")
                msg = f"✅ 角色卡 [{cname}] 已绑定至当前会话（清除绑定：/stpreset cardoff）"
            event.stop_event()
            yield event.plain_result(msg)
        except Exception as exc:
            yield event.plain_result(f"❌ 导入失败: {exc}")

    def _import_preset_bytes(self, blob: bytes, filename: str) -> str:
        if str(filename).lower().endswith((".zip", ".rar", ".7z")):
            raise ValueError("请发送解压后的 JSON 文件")
        raw = blob.decode("utf-8-sig")
        data = json.loads(raw)
        template = self.compiler.compile_dict(data, name=Path(filename).stem)
        name = safe_name(Path(filename).stem)
        path = self.user_presets_dir / (name + ".json")
        path.write_text(raw, encoding="utf-8")
        self._refresh_preset_index()
        diag = template.regex_diagnostics
        warn = f"\n⚠️ {len(diag)} 条正则无法解析: {'; '.join(diag[:3])}" if diag else ""
        return (f"✅ 预设 [{name}] 导入成功\n"
                f"条目 {template.enabled_count} 个 | 正则 "
                f"{len(template.regex_engine.compiled) if template.regex_engine else 0} 条生效{warn}\n"
                f"启用: /stpreset use {name}")

    def _import_card_bytes(self, blob: bytes, filename: str, umo: str) -> dict:
        card = None
        name_l = str(filename).lower()
        if name_l.endswith(".png") or blob[:8] == b"\x89PNG\r\n\x1a\n":
            card = self._card_from_png(blob)
        else:
            data = json.loads(blob.decode("utf-8-sig"))
            if isinstance(data, dict):
                card = extract_card_from_json(data)
        if not card or not card.get("description"):
            raise ValueError("未能从文件中解析出角色卡内容")
        self._card_store.set(f"session::{umo}", card)
        return card

    async def _fetch_url_file(self, url: str, max_mb: float = 10.0):
        import asyncio
        import urllib.request

        def _do():
            req = urllib.request.Request(
                url, headers={"User-Agent": "AstrBot-STPreset/2.1"})
            with urllib.request.urlopen(req, timeout=25) as r:
                blob = r.read(int(max_mb * 1024 * 1024) + 1)
            if len(blob) > max_mb * 1024 * 1024:
                raise ValueError("文件超过大小限制")
            fname = os.path.basename(url.split("?")[0]) or "download.json"
            return blob, fname

        return await asyncio.to_thread(_do)

    @staticmethod
    def _card_from_png(blob: bytes):
        """解析 PNG 角色卡（tEXt/zTXt chunk: chara=v2JSON(base64) / ccv3）。"""
        import base64
        import struct
        import zlib

        pos = 8
        result = None
        while pos + 8 <= len(blob):
            length = struct.unpack(">I", blob[pos:pos + 4])[0]
            ctype = blob[pos + 4:pos + 8]
            data = blob[pos + 8:pos + 8 + length]
            try:
                if ctype == b"tEXt":
                    key, _, val = data.partition(b"\x00")
                    key = key.decode("latin-1")
                    if key == "chara":
                        result = extract_card_from_json(
                            json.loads(base64.b64decode(val).decode("utf-8"))) or result
                    elif key == "ccv3":
                        js = json.loads(base64.b64decode(val).decode("utf-8"))
                        d = js.get("data") if isinstance(js.get("data"), dict) else js
                        base = result or {}
                        result = {
                            "name": str(d.get("name") or base.get("name", "")),
                            "description": str(d.get("description") or base.get("description", "")),
                            "personality": str(d.get("personality") or base.get("personality", "")),
                            "scenario": str(d.get("scenario") or base.get("scenario", "")),
                            "mes_example": str(d.get("mes_example") or base.get("mes_example", "")),
                            "first_mes": str(d.get("first_mes") or base.get("first_mes", "")),
                        }
                elif ctype == b"zTXt":
                    key, _, rest = data.partition(b"\x00")
                    key = key.decode("latin-1")
                    if key in ("chara", "ccv3"):
                        val = zlib.decompress(rest[1:]).decode("utf-8")
                        result = extract_card_from_json(
                            json.loads(base64.b64decode(val).decode("utf-8"))) or result
            except Exception:
                pass
            if ctype == b"IEND":
                break
            pos += 12 + length
        return result
