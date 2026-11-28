"""Embedded WebUI backend for astrbot_plugin_st_preset.

Architecture:
- ``WebUIController`` encapsulates all pure-Python API logic (preset CRUD, entry
  toggle editing, compiler 3-segment preview, session/card management, cleaner &
  regex sandbox, runtime config updates, sampling param apply/restore).
- ``WebUIServer`` serves ``webui/index.html`` and ``/api/*`` using ``aiohttp.web``
  natively on AstrBot's asyncio loop (zero extra dependencies inside AstrBot),
  with a clean stdlib ``ThreadingHTTPServer`` fallback for offline testing or
  standalone CLI runs.
"""

from __future__ import annotations

import base64
import hmac
import json
import logging
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from ..core.cleaner import DEFAULT_EMPTY_FALLBACK, clean_response
from ..core.compiler import ANCHOR_CHAR_DESC, ANCHOR_CHAT_HISTORY, _select_prompt_order
from ..core.regexes import USING_REGEX_MODULE, RegexScript, compile_script
from ..core.store import safe_name

try:
    from aiohttp import web as aiohttp_web

    _AIOHTTP_AVAILABLE = True
except ImportError:  # pragma: no cover
    aiohttp_web = None  # type: ignore[assignment]
    _AIOHTTP_AVAILABLE = False

logger = logging.getLogger("astrbot_plugin_st_preset.webui")

_INDEX_HTML_PATH = Path(__file__).resolve().parent / "index.html"

_EDITABLE_CONFIG_KEYS: tuple[str, ...] = (
    "default_enabled",
    "default_preset",
    "default_char_name",
    "enable_preset_regex",
    "enable_history_denoise",
    "enable_response_clean",
    "empty_reply_fallback",
    "enable_synthetic_tool_transport",
    "extra_strip_tags",
    "extra_bypass_keywords",
)


class APIError(Exception):
    """Structured HTTP API error with status code."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


class WebUIController:
    """Framework-agnostic controller backing all WebUI REST endpoints."""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    # ------------------------------------------------------------------
    # Overview & Config
    # ------------------------------------------------------------------

    def get_overview(self) -> dict[str, Any]:
        index = self.plugin._refresh_preset_index()
        sessions = self.plugin.state.list_all()
        active_sessions = sum(1 for cfg in sessions.values() if cfg.enabled)
        cards_raw = self.plugin._card_store.all()
        card_count = sum(
            1 for k, v in cards_raw.items() if k.startswith("session::") and isinstance(v, dict)
        )
        return {
            "version": "2.3.4",
            "preset_count": len(index),
            "session_count": len(sessions),
            "active_session_count": active_sessions,
            "card_count": card_count,
            "using_regex_module": USING_REGEX_MODULE,
            "user_presets_dir": str(self.plugin.user_presets_dir),
            "builtin_presets_dir": str(self.plugin.builtin_presets_dir),
            "config": self.get_config(),
        }

    def get_config(self) -> dict[str, Any]:
        cfg = self.plugin.config
        return {
            "default_enabled": bool(cfg.get("default_enabled", False)),
            "default_preset": str(cfg.get("default_preset", "") or ""),
            "default_char_name": str(cfg.get("default_char_name", "Assistant") or "Assistant"),
            "enable_preset_regex": bool(cfg.get("enable_preset_regex", True)),
            "enable_history_denoise": bool(cfg.get("enable_history_denoise", True)),
            "enable_response_clean": bool(cfg.get("enable_response_clean", True)),
            "empty_reply_fallback": str(
                cfg.get("empty_reply_fallback", DEFAULT_EMPTY_FALLBACK)
                or DEFAULT_EMPTY_FALLBACK
            ),
            "enable_synthetic_tool_transport": bool(
                cfg.get("enable_synthetic_tool_transport", False)
            ),
            "extra_strip_tags": list(cfg.get("extra_strip_tags") or []),
            "extra_bypass_keywords": list(cfg.get("extra_bypass_keywords") or []),
        }

    def update_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise APIError("配置数据必须是 JSON 对象")

        cfg = self.plugin.config
        for key in _EDITABLE_CONFIG_KEYS:
            if key not in payload:
                continue
            val = payload[key]
            if key in ("extra_strip_tags", "extra_bypass_keywords"):
                if isinstance(val, str):
                    val = [item.strip() for item in val.replace("，", ",").split(",") if item.strip()]
                elif isinstance(val, list):
                    val = [str(item).strip() for item in val if str(item).strip()]
                else:
                    raise APIError(f"字段 {key} 必须为列表或逗号分隔字符串")
            elif key in (
                "default_enabled",
                "enable_preset_regex",
                "enable_history_denoise",
                "enable_response_clean",
                "enable_synthetic_tool_transport",
            ):
                val = bool(val)
            else:
                val = str(val or "")
            cfg[key] = val

        # Sync defaults to SessionStateManager immediately.
        self.plugin.state.default_enabled = bool(cfg.get("default_enabled", False))
        self.plugin.state.default_preset = str(cfg.get("default_preset", "") or "").strip()

        saved_to_disk = False
        save_fn = getattr(cfg, "save_config", None)
        if callable(save_fn):
            try:
                save_fn()
                saved_to_disk = True
            except Exception as exc:
                logger.warning(f"[st_preset.webui] save_config() warning: {exc}")

        return {"config": self.get_config(), "saved_to_disk": saved_to_disk}

    # ------------------------------------------------------------------
    # Presets CRUD & Entry Toggle Editor
    # ------------------------------------------------------------------

    def _is_user_preset(self, path: Path) -> bool:
        try:
            path.resolve().relative_to(self.plugin.user_presets_dir.resolve())
            return True
        except ValueError:
            return False

    def list_presets(self) -> list[dict[str, Any]]:
        index = self.plugin._refresh_preset_index()
        items: list[dict[str, Any]] = []
        for name, path in sorted(index.items()):
            stat_size = path.stat().st_size if path.exists() else 0
            source = "user" if self._is_user_preset(path) else "builtin"
            entry: dict[str, Any] = {
                "name": name,
                "source": source,
                "size_bytes": stat_size,
                "parse_error": None,
            }
            try:
                tpl = self.plugin.compiler.load_file(path)
                entry.update(
                    {
                        "character_id": tpl.character_id_used,
                        "enabled_count": tpl.enabled_count,
                        "variables_count": len(tpl.variables),
                        "depth_injections_count": len(tpl.depth_injections_raw),
                        "regex_count": len(tpl.regex_engine.compiled) if tpl.regex_engine else 0,
                        "regex_diagnostics_count": len(tpl.regex_diagnostics),
                        "sampling": dict(tpl.sampling or {}),
                    }
                )
            except Exception as exc:
                entry["parse_error"] = str(exc)
            items.append(entry)
        return items

    def get_preset_detail(self, name: str) -> dict[str, Any]:
        path = self.plugin._resolve_preset_path(name)
        if path is None or not path.exists():
            raise APIError(f"未找到预设：{name}", status=404)

        raw_text = path.read_text(encoding="utf-8-sig")
        raw_data = json.loads(raw_text)
        tpl = self.plugin.compiler.load_file(path)

        prompts_by_id: dict[str, dict[str, Any]] = {
            str(p["identifier"]): p
            for p in (raw_data.get("prompts") or [])
            if isinstance(p, dict) and p.get("identifier") is not None
        }
        order_entries, cid_used = _select_prompt_order(raw_data)

        stage = "pre_persona"
        ordered_items: list[dict[str, Any]] = []
        for idx, item in enumerate(order_entries):
            if not isinstance(item, dict):
                continue
            ident = str(item.get("identifier") or "")
            if not ident:
                continue
            enabled = bool(item.get("enabled", False))
            pobj = prompts_by_id.get(ident) or {}
            content = str(pobj.get("content") or "") if isinstance(pobj.get("content"), str) else ""
            inj_pos = pobj.get("injection_position", 0)
            inj_depth = pobj.get("injection_depth", 0)

            segment = stage
            if ident == ANCHOR_CHAR_DESC:
                segment = "anchor_char"
                stage = "post_persona"
            elif ident == ANCHOR_CHAT_HISTORY:
                segment = "anchor_history"
                stage = "post_history"
            elif inj_pos == 1:
                segment = f"depth@{inj_depth}"

            ordered_items.append(
                {
                    "index": idx,
                    "identifier": ident,
                    "name": str(pobj.get("name") or ident),
                    "role": str(pobj.get("role") or "system"),
                    "enabled": enabled,
                    "marker": bool(pobj.get("marker", False))
                    or ident in (ANCHOR_CHAR_DESC, ANCHOR_CHAT_HISTORY),
                    "segment": segment,
                    "injection_position": inj_pos,
                    "injection_depth": inj_depth,
                    "content_length": len(content),
                    "content_preview": content[:400],
                }
            )

        # Extract regex script metadata safely (pure string inspection, never executes JS).
        ext = raw_data.get("extensions") if isinstance(raw_data.get("extensions"), dict) else {}
        raw_scripts = ext.get("regex_scripts") if isinstance(ext.get("regex_scripts"), list) else []
        regex_items: list[dict[str, Any]] = []
        for r in raw_scripts:
            if not isinstance(r, dict):
                continue
            rs = RegexScript.from_dict(r)
            compiled = compile_script(rs)
            regex_items.append(
                {
                    "name": rs.name or "(未命名)",
                    "placement": rs.placement,
                    "disabled": rs.disabled,
                    "prompt_only": rs.prompt_only,
                    "markdown_only": rs.markdown_only,
                    "affects_prompt": rs.affects_prompt,
                    "min_depth": rs.min_depth,
                    "max_depth": rs.max_depth,
                    "find": rs.find[:240],
                    "replace": rs.replace[:240],
                    "compiled_ok": compiled is not None,
                }
            )

        return {
            "name": path.stem,
            "source": "user" if self._is_user_preset(path) else "builtin",
            "size_bytes": path.stat().st_size,
            "character_id": cid_used,
            "enabled_count": tpl.enabled_count,
            "sampling": dict(tpl.sampling or {}),
            "variables": dict(tpl.variables or {}),
            "regex_scripts": regex_items,
            "regex_diagnostics": list(tpl.regex_diagnostics or []),
            "entries": ordered_items,
        }

    def upload_preset(self, filename: str, content_str: str) -> dict[str, Any]:
        if not filename or not content_str:
            raise APIError("请提供有效的文件名与 JSON 内容")
        msg = self.plugin._import_preset_bytes(content_str.encode("utf-8"), filename)
        stem = safe_name(Path(filename).stem)
        return {"name": stem, "message": msg}

    def delete_preset(self, name: str) -> dict[str, Any]:
        path = self.plugin._resolve_preset_path(name)
        if path is None or not path.exists():
            raise APIError(f"未找到预设：{name}", status=404)
        if not self._is_user_preset(path):
            raise APIError("内置只读预设不可删除，仅支持删除用户导入的预设", status=403)
        path.unlink()
        self.plugin.compiler.clear_cache()
        self.plugin._refresh_preset_index()
        return {"deleted": path.stem}

    def toggle_preset_entry(
        self, name: str, identifier: str, enabled: bool
    ) -> dict[str, Any]:
        """Toggle a single prompt_order entry's enabled flag (copy-on-write to user_presets_dir)."""
        path = self.plugin._resolve_preset_path(name)
        if path is None or not path.exists():
            raise APIError(f"未找到预设：{name}", status=404)
        if not identifier:
            raise APIError("缺少条目 identifier")

        raw_data = json.loads(path.read_text(encoding="utf-8-sig"))
        order_entries, cid_used = _select_prompt_order(raw_data)

        updated = False
        for item in order_entries:
            if isinstance(item, dict) and str(item.get("identifier") or "") == identifier:
                item["enabled"] = bool(enabled)
                updated = True
                break

        if not updated:
            raise APIError(f"预设中未找到条目：{identifier}", status=404)

        # Always write to user_presets_dir (copy-on-write if editing a builtin preset).
        target_path = self.plugin.user_presets_dir / f"{safe_name(path.stem)}.json"
        target_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(raw_data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(target_path)

        self.plugin.compiler.clear_cache()
        self.plugin._refresh_preset_index()
        tpl = self.plugin.compiler.load_file(target_path)
        return {
            "name": target_path.stem,
            "identifier": identifier,
            "enabled": bool(enabled),
            "character_id": cid_used,
            "enabled_count": tpl.enabled_count,
            "variables_count": len(tpl.variables),
        }

    def reload_presets(self) -> dict[str, Any]:
        self.plugin.compiler.clear_cache()
        index = self.plugin._refresh_preset_index()
        return {"count": len(index), "presets": sorted(index.keys())}

    def preview_preset(self, name: str, payload: dict[str, Any]) -> dict[str, Any]:
        path = self.plugin._resolve_preset_path(name)
        if path is None or not path.exists():
            raise APIError(f"未找到预设：{name}", status=404)

        char_name = str(payload.get("char_name") or "Assistant")
        user_name = str(payload.get("user_name") or "User")
        last_user_message = str(payload.get("last_user_message") or "你好，我们继续吧。")
        native_sys = str(payload.get("native_system_prompt") or "").strip()

        tpl = self.plugin.compiler.load_file(path)
        compiled = tpl.render(
            char_name=char_name,
            user_name=user_name,
            last_user_message=last_user_message,
        )
        wrapped_sys = "\n\n".join(
            p for p in (compiled.pre_persona, native_sys, compiled.post_persona) if p
        )
        return {
            "name": compiled.name,
            "character_id": compiled.character_id_used,
            "enabled_count": compiled.enabled_count,
            "pre_persona": compiled.pre_persona,
            "post_persona": compiled.post_persona,
            "post_history": compiled.post_history,
            "wrapped_system_prompt": wrapped_sys,
            "depth_injections": compiled.depth_injections,
            "stats": {
                "pre_chars": len(compiled.pre_persona),
                "post_chars": len(compiled.post_persona),
                "post_history_chars": len(compiled.post_history),
                "total_system_chars": len(wrapped_sys),
                "depth_injections_count": len(compiled.depth_injections),
            },
        }

    # ------------------------------------------------------------------
    # Sessions & Character Cards
    # ------------------------------------------------------------------

    def list_sessions(self) -> list[dict[str, Any]]:
        stored = self.plugin.state.list_all()
        cards_all = self.plugin._card_store.all()
        # Merge UMOs from both session_state and cards so bound cards are always visible.
        umos = set(stored.keys())
        for k in cards_all.keys():
            if k.startswith("session::"):
                umos.add(k[len("session::") :])

        rows: list[dict[str, Any]] = []
        for umo in sorted(umos):
            cfg = self.plugin.state.get(umo)
            card = self.plugin._get_card(umo)
            rows.append(
                {
                    "umo": umo,
                    "enabled": cfg.enabled,
                    "preset_name": cfg.preset_name,
                    "is_override": umo in stored,
                    "card": {
                        "name": card.get("name", ""),
                        "description_preview": str(card.get("description", ""))[:160],
                    }
                    if card
                    else None,
                }
            )
        return rows

    def upsert_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        umo = str(payload.get("umo") or "").strip()
        if not umo:
            raise APIError("请填写会话标识 (unified_msg_origin)")
        enabled = bool(payload.get("enabled", False))
        preset_name = str(payload.get("preset_name") or "").strip()
        if preset_name:
            path = self.plugin._resolve_preset_path(preset_name)
            if path is None:
                raise APIError(f"预设不存在：{preset_name}", status=404)
            preset_name = path.stem

        cfg = self.plugin.state.set_session(umo, enabled=enabled, preset_name=preset_name)
        return {"umo": umo, "enabled": cfg.enabled, "preset_name": cfg.preset_name}

    def delete_session(self, umo: str) -> dict[str, Any]:
        removed = self.plugin.state.delete(umo)
        return {"umo": umo, "deleted": removed}

    def upload_card(self, payload: dict[str, Any]) -> dict[str, Any]:
        umo = str(payload.get("umo") or "").strip()
        filename = str(payload.get("filename") or "card.json").strip()
        content_b64 = str(payload.get("content_base64") or "")
        if not umo:
            raise APIError("请指定要绑定的会话标识 (umo)")
        if not content_b64:
            raise APIError("缺少角色卡文件内容")
        try:
            blob = base64.b64decode(content_b64)
        except Exception as exc:
            raise APIError(f"Base64 解码失败：{exc}") from exc

        card = self.plugin._import_card_bytes(blob, filename, umo)
        return {"umo": umo, "card": card}

    def delete_card(self, umo: str) -> dict[str, Any]:
        self.plugin._card_store.delete(f"session::{umo}")
        return {"umo": umo, "deleted": True}

    # ------------------------------------------------------------------
    # Cleaner & Regex Sandbox
    # ------------------------------------------------------------------

    def test_cleaner(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_text = str(payload.get("text") or "")
        fallback = str(
            payload.get("fallback_text")
            or self.plugin.config.get("empty_reply_fallback")
            or DEFAULT_EMPTY_FALLBACK
        )
        extra_tags = payload.get("extra_strip_tags")
        if extra_tags is None:
            extra_tags = self.plugin.config.get("extra_strip_tags", [])

        cleaned = clean_response(
            raw_text,
            extra_strip_tags=extra_tags,
            fallback_text=fallback,
        )
        result: dict[str, Any] = {
            "raw_length": len(raw_text),
            "cleaned_length": len(cleaned),
            "fallback_triggered": cleaned == fallback and raw_text.strip() != fallback,
            "cleaned_text": cleaned,
        }

        preset_name = str(payload.get("preset_name") or "").strip()
        if preset_name:
            path = self.plugin._resolve_preset_path(preset_name)
            if path is None:
                raise APIError(f"未找到预设：{preset_name}", status=404)
            tpl = self.plugin.compiler.load_file(path)
            role = str(payload.get("role") or "user")
            try:
                depth = int(payload.get("depth", 0))
            except (TypeError, ValueError):
                depth = 0
            if tpl.regex_engine and tpl.regex_engine.compiled:
                regex_out = tpl.regex_engine.apply(raw_text, role, depth=depth)
            else:
                regex_out = raw_text
            result["regex_output"] = regex_out
            result["regex_changed"] = regex_out != raw_text
        return result

    # ------------------------------------------------------------------
    # Provider Sampling Params Apply / Restore
    # ------------------------------------------------------------------

    def apply_params(self, payload: dict[str, Any]) -> dict[str, Any]:
        preset_name = str(payload.get("preset_name") or "").strip()
        umo = str(payload.get("umo") or "").strip()
        path = self.plugin._resolve_preset_path(preset_name) if preset_name else None
        if path is None:
            raise APIError("请先选择一个有效预设", status=404)
        tpl = self.plugin.compiler.load_file(path)
        msg = self.plugin._apply_sampling(tpl, umo)
        return {"message": msg}

    def restore_params(self, payload: dict[str, Any]) -> dict[str, Any]:
        umo = str(payload.get("umo") or "").strip()
        msg = self.plugin._restore_sampling(umo)
        return {"message": msg}


class WebUIServer:
    """Async WebUI server using aiohttp.web (native in AstrBot) with stdlib fallback."""

    def __init__(
        self,
        plugin: Any,
        *,
        host: str = "127.0.0.1",
        port: int = 6186,
        token: str = "",
    ) -> None:
        self.plugin = plugin
        self.controller = WebUIController(plugin)
        self.host = str(host or "127.0.0.1").strip()
        self.port = int(port)
        self.token = str(token or "").strip()

        self._runner: Any = None
        self._site: Any = None
        self._stdlib_server: ThreadingHTTPServer | None = None
        self._stdlib_thread: threading.Thread | None = None
        self.actual_port: int = self.port
        self.running: bool = False

    @property
    def url(self) -> str:
        display_host = "127.0.0.1" if self.host in ("0.0.0.0", "::") else self.host
        return f"http://{display_host}:{self.actual_port}"

    def _is_authorized(self, headers: Any, query_token: str = "") -> bool:
        if not self.token:
            return True
        provided: list[str] = []
        auth = str(headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            provided.append(auth[7:].strip())
        x_token = str(headers.get("X-ST-Token") or "").strip()
        if x_token:
            provided.append(x_token)
        if query_token:
            provided.append(query_token)
        return any(hmac.compare_digest(p, self.token) for p in provided)

    def _dispatch_api(
        self,
        method: str,
        path: str,
        body_bytes: bytes,
        headers: Any,
        query_token: str = "",
    ) -> tuple[int, dict[str, Any]]:
        """Unified synchronous router shared by both aiohttp and stdlib backends."""
        clean_path = path.rstrip("/") or "/"

        if clean_path == "/api/auth/status" and method == "GET":
            return 200, {
                "auth_required": bool(self.token),
                "authenticated": self._is_authorized(headers, query_token),
            }

        if not self._is_authorized(headers, query_token):
            return 401, {"error": "未授权：请提供正确的 WebUI 访问口令"}

        payload: dict[str, Any] = {}
        if body_bytes:
            try:
                parsed = json.loads(body_bytes.decode("utf-8"))
                if isinstance(parsed, dict):
                    payload = parsed
            except Exception as exc:
                return 400, {"error": f"无效的 JSON 请求体：{exc}"}

        try:
            if clean_path == "/api/overview" and method == "GET":
                return 200, self.controller.get_overview()

            if clean_path == "/api/config":
                if method == "GET":
                    return 200, self.controller.get_config()
                if method == "POST":
                    return 200, self.controller.update_config(payload)

            if clean_path == "/api/presets" and method == "GET":
                return 200, {"presets": self.controller.list_presets()}

            if clean_path == "/api/presets/reload" and method == "POST":
                return 200, self.controller.reload_presets()

            if clean_path == "/api/presets/upload" and method == "POST":
                return 200, self.controller.upload_preset(
                    str(payload.get("filename") or ""),
                    str(payload.get("content") or ""),
                )

            if clean_path.startswith("/api/presets/"):
                rest = clean_path[len("/api/presets/") :]
                if rest.endswith("/toggle-entry") and method == "POST":
                    preset_name = unquote(rest[: -len("/toggle-entry")])
                    return 200, self.controller.toggle_preset_entry(
                        preset_name,
                        str(payload.get("identifier") or ""),
                        bool(payload.get("enabled", False)),
                    )
                if rest.endswith("/preview") and method == "POST":
                    preset_name = unquote(rest[: -len("/preview")])
                    return 200, self.controller.preview_preset(preset_name, payload)
                preset_name = unquote(rest)
                if method == "GET":
                    return 200, self.controller.get_preset_detail(preset_name)
                if method == "DELETE":
                    return 200, self.controller.delete_preset(preset_name)

            if clean_path == "/api/sessions":
                if method == "GET":
                    return 200, {"sessions": self.controller.list_sessions()}
                if method == "POST":
                    return 200, self.controller.upsert_session(payload)

            if clean_path.startswith("/api/sessions/") and method == "DELETE":
                umo = unquote(clean_path[len("/api/sessions/") :])
                return 200, self.controller.delete_session(umo)

            if clean_path == "/api/cards/upload" and method == "POST":
                return 200, self.controller.upload_card(payload)

            if clean_path.startswith("/api/cards/") and method == "DELETE":
                umo = unquote(clean_path[len("/api/cards/") :])
                return 200, self.controller.delete_card(umo)

            if clean_path == "/api/tools/test-cleaner" and method == "POST":
                return 200, self.controller.test_cleaner(payload)

            if clean_path == "/api/params/apply" and method == "POST":
                return 200, self.controller.apply_params(payload)

            if clean_path == "/api/params/restore" and method == "POST":
                return 200, self.controller.restore_params(payload)

            return 404, {"error": f"接口不存在：{method} {clean_path}"}
        except APIError as exc:
            return exc.status, {"error": exc.message}
        except Exception as exc:
            logger.error(f"[st_preset.webui] API error on {method} {clean_path}: {exc}", exc_info=True)
            return 500, {"error": f"服务器内部错误：{exc}"}

    @staticmethod
    def _read_index_html() -> bytes:
        return _INDEX_HTML_PATH.read_bytes()

    async def start(self) -> str:
        """Start the WebUI server asynchronously (prefers aiohttp.web, falls back to stdlib)."""
        if self.running:
            return self.url

        if _AIOHTTP_AVAILABLE and aiohttp_web is not None:
            app = aiohttp_web.Application(client_max_size=20 * 1024 * 1024)

            async def _handle_index(_request: Any) -> Any:
                return aiohttp_web.Response(
                    body=self._read_index_html(),
                    content_type="text/html",
                    charset="utf-8",
                )

            async def _handle_api(request: Any) -> Any:
                body = await request.read()
                q_token = str(request.query.get("token") or "")
                status, data = self._dispatch_api(
                    request.method,
                    request.path,
                    body,
                    request.headers,
                    q_token,
                )
                return aiohttp_web.Response(
                    status=status,
                    text=json.dumps(data, ensure_ascii=False),
                    content_type="application/json",
                    charset="utf-8",
                )

            app.router.add_get("/", _handle_index)
            app.router.add_route("*", "/api/{tail:.*}", _handle_api)

            self._runner = aiohttp_web.AppRunner(app, access_log=None)
            await self._runner.setup()
            self._site = aiohttp_web.TCPSite(self._runner, self.host, self.port)
            await self._site.start()
            # Retrieve bound port when port=0 is used in tests.
            sockets = getattr(self._site, "_server", None)
            if sockets and getattr(sockets, "sockets", None):
                self.actual_port = sockets.sockets[0].getsockname()[1]
            self.running = True
            return self.url

        # Stdlib ThreadingHTTPServer fallback when aiohttp is not installed.
        server_ref = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _handle_all(self) -> None:
                parsed = urlparse(self.path)
                if parsed.path in ("/", "/index.html") and self.command == "GET":
                    body = server_ref._read_index_html()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                content_len = int(self.headers.get("Content-Length") or 0)
                raw_body = self.rfile.read(content_len) if content_len > 0 else b""
                status, data = server_ref._dispatch_api(
                    self.command,
                    parsed.path,
                    raw_body,
                    self.headers,
                )
                encoded = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            do_GET = _handle_all
            do_POST = _handle_all
            do_DELETE = _handle_all
            do_PUT = _handle_all

        self._stdlib_server = ThreadingHTTPServer((self.host, self.port), _Handler)
        self.actual_port = self._stdlib_server.server_address[1]
        self._stdlib_thread = threading.Thread(
            target=self._stdlib_server.serve_forever,
            name="st_preset_webui",
            daemon=True,
        )
        self._stdlib_thread.start()
        self.running = True
        return self.url

    async def stop(self) -> None:
        """Gracefully shut down the WebUI server so plugin hot-reload never leaks ports."""
        if not self.running:
            return
        self.running = False
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception as exc:
                logger.warning(f"[st_preset.webui] aiohttp cleanup warning: {exc}")
            self._runner = None
            self._site = None
        if self._stdlib_server is not None:
            try:
                self._stdlib_server.shutdown()
                self._stdlib_server.server_close()
            except Exception:
                pass
            self._stdlib_server = None
            self._stdlib_thread = None
