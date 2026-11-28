"""Session-level isolation, background task bypass guard, and external tool conflict detection."""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

SYNTHETIC_TOOL_NAME = "st_preset_emit_response"

# Heuristic patterns identifying background/silent/utility LLM calls (summarizers, memory
# extractors, MVU variable updaters, structured JSON schema tasks, title generators).
_DEFAULT_BYPASS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:json_object|response_format)\b", re.IGNORECASE),
    re.compile(r"\b(?:return|output|respond)\s+(?:only\s+)?(?:valid\s+)?json\b", re.IGNORECASE),
    re.compile(r"(?:只|仅|严格)(?:输出|返回|回复)\s*(?:合法的\s*)?JSON", re.IGNORECASE),
    re.compile(r"\b(?:summarize\s+the\s+(?:above|following)\s+conversation|conversation\s+summary\s+task)\b", re.IGNORECASE),
    re.compile(r"(?:请?总结以下对话|生成对话摘要|上下文压缩任务|历史对话压缩)", re.IGNORECASE),
    re.compile(r"\b(?:extract\s+memories\s+from\s+the\s+conversation|memory\s+extraction\s+task)\b", re.IGNORECASE),
    re.compile(r"(?:请?从以下对话中提取记忆|提取以下对话的关键事实)", re.IGNORECASE),
    re.compile(r"\b(?:mvu_update|update_variables|variable_update_task|generate\s+a\s+concise\s+title)\b", re.IGNORECASE),
)


# astrbot_plugin_private_companion (CompanionV2) 在其 provider 适配器中保留的
# custom_extra_body 键——出现任一键会让该插件启动校验失败
#（ValueError: custom provider parameters cannot override V2 routing, tools or output limits）
COMPANION_RESERVED_EXTRA_KEYS = frozenset({
    "model", "messages", "tools", "functions", "function_call", "tool_choice",
    "stream", "stream_options", "max_tokens", "max_completion_tokens",
    "max_output_tokens", "n", "response_format", "extra_body",
})


def filter_companion_reserved_keys(keys):
    """返回 (allowed, reserved) 两组键：allowed 可安全写入 custom_extra_body。"""
    allowed, reserved = [], []
    for k in keys or []:
        (reserved if str(k) in COMPANION_RESERVED_EXTRA_KEYS else allowed).append(str(k))
    return allowed, reserved


@dataclass
class SessionConfig:
    """Per-session (unified_msg_origin) enablement and preset binding."""

    enabled: bool = False
    preset_name: str = ""


class SessionStateManager:
    """Persists per-session toggle & preset bindings to AstrBot's data directory."""

    def __init__(
        self,
        storage_path: Path,
        *,
        default_enabled: bool = False,
        default_preset: str = "",
    ) -> None:
        self.storage_path = Path(storage_path)
        self.default_enabled = bool(default_enabled)
        self.default_preset = str(default_preset or "").strip()
        self._sessions: dict[str, SessionConfig] = {}
        self._load()

    def _load(self) -> None:
        if not self.storage_path.exists():
            return
        try:
            with self.storage_path.open("r", encoding="utf-8") as fp:
                raw = json.load(fp)
            if not isinstance(raw, dict):
                return
            for umo, cfg in raw.items():
                if isinstance(umo, str) and isinstance(cfg, dict):
                    self._sessions[umo] = SessionConfig(
                        enabled=bool(cfg.get("enabled", self.default_enabled)),
                        preset_name=str(cfg.get("preset_name", "") or "").strip(),
                    )
        except Exception:
            # Corrupted state file must never crash host startup.
            self._sessions = {}

    def _save(self) -> None:
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.storage_path.with_suffix(".tmp")
        payload = {umo: asdict(cfg) for umo, cfg in self._sessions.items()}
        with tmp_path.open("w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)
        os.replace(tmp_path, self.storage_path)

    def get(self, umo: str) -> SessionConfig:
        """Return effective SessionConfig for a unified_msg_origin."""
        if umo in self._sessions:
            cfg = self._sessions[umo]
            return SessionConfig(
                enabled=cfg.enabled,
                preset_name=cfg.preset_name or self.default_preset,
            )
        return SessionConfig(
            enabled=self.default_enabled,
            preset_name=self.default_preset,
        )

    def list_all(self) -> dict[str, SessionConfig]:
        """Return a shallow copy of all explicitly stored per-session configs."""
        return {
            umo: SessionConfig(enabled=cfg.enabled, preset_name=cfg.preset_name)
            for umo, cfg in self._sessions.items()
        }

    def set_session(self, umo: str, *, enabled: bool, preset_name: str) -> SessionConfig:
        """Create or update both enabled and preset_name for a session atomically."""
        self._sessions[umo] = SessionConfig(
            enabled=bool(enabled),
            preset_name=str(preset_name or "").strip(),
        )
        self._save()
        return self.get(umo)

    def delete(self, umo: str) -> bool:
        """Remove a stored per-session override so it falls back to global defaults."""
        if umo in self._sessions:
            self._sessions.pop(umo, None)
            self._save()
            return True
        return False

    def set_enabled(self, umo: str, enabled: bool) -> SessionConfig:
        """Persist enabled state for a session."""
        current = self._sessions.get(
            umo,
            SessionConfig(enabled=self.default_enabled, preset_name=self.default_preset),
        )
        current.enabled = bool(enabled)
        self._sessions[umo] = current
        self._save()
        return self.get(umo)

    def toggle(self, umo: str) -> SessionConfig:
        """Toggle enabled state for a session and persist."""
        current = self.get(umo)
        return self.set_enabled(umo, not current.enabled)

    def set_preset(self, umo: str, preset_name: str, *, auto_enable: bool = False) -> SessionConfig:
        """Bind a preset name to a session and persist."""
        current = self._sessions.get(
            umo,
            SessionConfig(enabled=self.default_enabled, preset_name=self.default_preset),
        )
        current.preset_name = preset_name.strip()
        if auto_enable:
            current.enabled = True
        self._sessions[umo] = current
        self._save()
        return self.get(umo)


def _has_structured_output_schema(req: Any) -> bool:
    """Detect response_format / json_schema / response_mime_type constraints on req."""
    for attr in ("response_format", "json_schema", "response_schema", "structured_output"):
        val = getattr(req, attr, None)
        if val:
            return True

    # Check dict-like extra fields (e.g., extra_body, kwargs, model_extra, params).
    for container_attr in ("extra_body", "extra_kwargs", "kwargs", "params", "model_extra"):
        container = getattr(req, container_attr, None)
        if isinstance(container, dict):
            if container.get("response_format") or container.get("response_schema"):
                return True
            if container.get("json_schema"):
                return True
            mime = str(container.get("response_mime_type") or "").lower()
            if "json" in mime:
                return True
    return False


def should_bypass_request(
    event: Any,
    req: Any,
    *,
    extra_keywords: Iterable[str] | None = None,
) -> tuple[bool, str]:
    """Return (True, reason) if the LLM request is a background/silent/structured task."""
    if event is None or req is None:
        return True, "missing_event_or_request"

    umo = getattr(event, "unified_msg_origin", None)
    if not umo or not isinstance(umo, str):
        return True, "missing_unified_msg_origin"

    # Explicit internal/background flags used by some AstrBot plugins or runners.
    if getattr(event, "is_background", False) or getattr(req, "is_background", False):
        return True, "explicit_background_flag"

    if _has_structured_output_schema(req):
        return True, "structured_json_schema"

    sys_prompt = str(getattr(req, "system_prompt", "") or "")
    user_prompt = str(getattr(req, "prompt", "") or "")
    contexts = getattr(req, "contexts", None)

    if not user_prompt.strip() and not contexts:
        return True, "empty_prompt_and_contexts"

    # Scan system_prompt and short utility prompts for background task signatures.
    inspect_text = f"{sys_prompt}\n{user_prompt[:1500]}"

    for pattern in _DEFAULT_BYPASS_PATTERNS:
        if pattern.search(inspect_text):
            return True, f"background_signature:{pattern.pattern[:32]}"

    if extra_keywords:
        lower_text = inspect_text.lower()
        for kw in extra_keywords:
            kw_str = str(kw or "").strip().lower()
            if kw_str and kw_str in lower_text:
                return True, f"custom_bypass_keyword:{kw_str}"

    return False, ""


def _extract_tool_names(tool_container: Any) -> list[str]:
    """Extract registered tool names from AstrBot ToolSet, list, or dict safely."""
    if tool_container is None:
        return []

    names: list[str] = []

    # AstrBot ToolSet typically exposes .tools (list[FunctionTool]) or .func_list
    raw_items: Any = None
    for attr in ("tools", "func_list", "functions"):
        candidate = getattr(tool_container, attr, None)
        if candidate is not None:
            raw_items = candidate
            break

    if raw_items is None:
        raw_items = tool_container

    if isinstance(raw_items, dict):
        names.extend(str(k) for k in raw_items.keys())
    elif isinstance(raw_items, (list, tuple, set)):
        for item in raw_items:
            if isinstance(item, str):
                names.append(item)
            elif isinstance(item, dict):
                fn = item.get("function") if isinstance(item.get("function"), dict) else item
                name = fn.get("name")
                if name:
                    names.append(str(name))
            else:
                name = getattr(item, "name", None)
                if name:
                    names.append(str(name))
    return names


def has_external_tool_conflict(
    req: Any,
    *,
    synthetic_tool_name: str = SYNTHETIC_TOOL_NAME,
) -> tuple[bool, str]:
    """Detect whether req already carries external tools or locked tool_choice.

    If True, synthetic function-tool transport MUST bypass so MCP/search/image tools
    are never overwritten or intercepted.
    """
    # 1. Check locked tool_choice on req or extra_body.
    tool_choice = getattr(req, "tool_choice", None)
    if tool_choice not in (None, "", "auto"):
        return True, f"locked_tool_choice:{tool_choice}"

    extra_body = getattr(req, "extra_body", None)
    if isinstance(extra_body, dict):
        eb_choice = extra_body.get("tool_choice")
        if eb_choice not in (None, "", "auto"):
            return True, f"locked_extra_tool_choice:{eb_choice}"
        eb_tools = _extract_tool_names(extra_body.get("tools"))
        external_eb = [n for n in eb_tools if n != synthetic_tool_name]
        if external_eb:
            return True, f"external_extra_tools:{','.join(external_eb[:5])}"

    # 2. Check AstrBot's req.func_tool and req.tools.
    for attr in ("func_tool", "tools"):
        container = getattr(req, attr, None)
        if container is None:
            continue
        names = _extract_tool_names(container)
        external = [n for n in names if n != synthetic_tool_name]
        if external:
            return True, f"external_{attr}:{','.join(external[:5])}"
        # Fallback if ToolSet has non-zero len() even if names couldn't be introspected.
        try:
            if len(container) > 0 and not names:
                return True, f"opaque_external_{attr}"
        except TypeError:
            pass

    return False, ""
